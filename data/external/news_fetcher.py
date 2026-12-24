"""个股新闻 / 公告 / 全球财经快讯 / 美股行情 / 概念热度抓取（NewsFetcher）。

数据源取舍（review08-A1 固化 + N3-4 更新，勿视为遗漏）：
- CLS 财联社电报（``get_latest_global_news`` 主源）与新浪美股行情（``get_us_major_moves``）
  由本模块手写 httpx 客户端直连，而非改用 akshare 同源接口（``stock_info_global_cls`` /
  ``stock_us_spot_em``）：akshare 为同步 requests 实现，提交线程池后无法被
  ``asyncio.wait_for`` 取消，会持续占用 IO 池槽位直至自然返回（B16 迁移动机）。
  代价：接口漂移与反爬策略由本项目自维护。
- 个股公告层（``_fetch_stock_news_core`` Layer 1）自 N3-5 起用**仓库自有巨潮公告内核**
  （``data/external/news_sources/cninfo``，按个股过滤 + 同步 ``httpx.Client`` 直连）取
  ``announcementTime`` 毫秒时间戳（D07-05 的 R24 时点精度根治：不再退化为纯日期）；
  ``ak.stock_zh_a_disclosure_report_cninfo`` 降级为**同日回退层**，仅在巨潮官方层失败 /
  无法按个股过滤时启用，其「仅日期 → CST 收盘线 15:00 + ``time_precision="day"``」语义不变。
- 个股新闻层（``_fetch_stock_news_core`` Layer 2）自 N3-4 起用**新浪个股列表页**
  （``data/external/news_sources/sina_stock``，同步 ``httpx.Client`` 直连）替换
  ``ak.stock_news_em``：东财源被用户约束排除；新浪层为 httpx 直连，不接 akshare 限速器，
  同步请求在 IO 线程池内核中执行、不套 async 装饰器（R16：阻塞段不进事件循环）。
- akshare 出站调用（仅剩 ``stock_zh_a_disclosure_report_cninfo`` 公告回退层）统一经
  模块级共享限速器（``data/external/akshare_rate_limiter``）限速后提交线程池执行，且仅在
  回退层真正发起调用时消耗令牌；新增 akshare 调用须同样接入（review08-B4）。
- ``get_latest_global_news`` 自 N3-4 起新增**新浪 7x24 回退**（``data/external/news_sources/sina_7x24``，
  ``httpx.AsyncClient`` async-native，可被外层 ``wait_for`` 取消）：CLS 成功且非空即返回，
  CLS 空数据 / 请求失败 / 熔断开启时回退新浪 7x24；回退源独立熔断计数（沿用 CLS 熔断模式）。
- 概念热度（``get_hot_concepts``）走 httpx 直连新浪 HTTPS 端点，不走 akshare
  ``stock_sector_spot``（其内部明文 HTTP 且无 timeout，review08-B2）。
- akshare 经 ``_get_akshare()`` 惰性导入（review08-B5，勿改回顶层 import）：顶层导入会抵消
  ``data/external/__init__.py`` 的惰性链；模块级 ``__getattr__`` 亦不可行（PEP 562 不服务于
  本模块函数内的全局名查找，实测退化为 NameError 并静默降级）。
"""

import asyncio
import datetime
import json
import logging
import math
import re
import threading
import time
from datetime import date, timedelta
from typing import Any, Literal

import pandas as pd
import httpx
from cachetools import TTLCache

from data.external.akshare_rate_limiter import get_akshare_rate_limiter
from data.external.news_sources import cninfo, sina_7x24, sina_stock
from utils.sanitizers import DataSanitizer
from utils.log_decorators import log_async_operation, PerfThreshold
from utils.thread_pool import TaskType, ThreadPoolManager
from utils.time_utils import CST_TZ, from_utc_to_cst, get_now, to_utc_for_db
from utils.error_classifier import classify_error, classify_severity

logger = logging.getLogger(__name__)


def _get_akshare() -> Any:
    """惰性导入 akshare（review08-B5，风格同 ``AkshareConceptClient._get_akshare``）。

    仅在真正发起抓取时导入，避免顶层 import 抵消 ``data/external/__init__.py`` 的惰性
    收益（触达新闻即加载 akshare 全依赖树）；内核在 IO 线程池中执行，导入开销不进事件
    循环。测试通过 ``patch("data.external.news_fetcher._get_akshare")`` 注入 mock 模块。
    """
    import akshare as ak  # local import: avoid startup-time hard dependency

    return ak


def _log_with_severity(
    e: Exception,
    msg: str,
    *args,
    context: str = "general",
    exc_info: bool = False,
) -> None:
    """按 classify_severity 选择日志级别；classify_error 提供 code 一并记入。

    降级语义由调用方保留（仍返回空列表/空字符串，不 raise）。
    """
    error_info = classify_error(e, context=context)
    severity = classify_severity(e, context=context)
    if severity == "system":
        log_fn = logger.error
    elif severity == "recoverable":
        log_fn = logger.warning
    else:  # operational
        log_fn = logger.info
    log_fn(f"{msg} [code=%s]", *args, error_info["code"], exc_info=exc_info)


_US_MOVES_CACHE: TTLCache = TTLCache(maxsize=1, ttl=300)
_US_MOVES_CACHE_LOCK = threading.Lock()  # Thread-safe lock for TTLCache access
_SINA_CONSECUTIVE_EMPTY = {"us_api": 0, "concept": 0}
_SINA_CONSECUTIVE_FAILURES = {"concept": 0}
_SINA_EMPTY_THRESHOLD = 3
_SINA_FAILURE_ERROR_INTERVAL = 3
_HOT_CONCEPTS_TIMEOUT_SECONDS = 15.0

# F5-P1: 保护 _SINA_CONSECUTIVE_EMPTY 和 _SINA_CONSECUTIVE_FAILURES 的并发读写。
# us_api 在 IO 线程池中访问，concept 在事件循环线程中访问，共享 dict 必须 同锁保护。
# 临界区无 IO（logger 调用移出锁外），无需超时。
_SINA_STATE_LOCK = threading.Lock()

# Lock for thread-safe mutation of pd.options.mode.string_storage
_pd_options_lock = threading.Lock()

# CLS circuit breaker state (separate from Sina counters above)
_CLS_CONSECUTIVE_FAILURES = 0
_CLS_FAILURE_THRESHOLD = 3
_CLS_CIRCUIT_OPENED_AT = 0.0
_CLS_CIRCUIT_COOLDOWN_SECONDS = 60.0

# F5-P1: 保护 _CLS_CONSECUTIVE_FAILURES / _CLS_CIRCUIT_OPENED_AT / 半开占坑标志的并发读写。
# 多个 get_latest_global_news 并发调用时，await 切换点间存在竞态，需锁保护
# 熔断器状态一致性（计数达阈值时熔断时间必须已设置）。临界区无 IO，无需超时。
_CLS_STATE_LOCK = threading.Lock()

# 新浪 7x24 回退源熔断状态（N3-4，沿用 CLS 熔断模式：阈值 3 次 → 冷却 60s → 半开探活）
_S7X24_CONSECUTIVE_FAILURES = 0
_S7X24_FAILURE_THRESHOLD = 3
_S7X24_CIRCUIT_OPENED_AT = 0.0
_S7X24_CIRCUIT_COOLDOWN_SECONDS = 60.0

# F5-P1 同款：保护 _S7X24_CONSECUTIVE_FAILURES / _S7X24_CIRCUIT_OPENED_AT / 半开占坑标志的并发读写；
# read-modify-write 同临界区完成，logger 一律移出锁外。临界区无 IO，无需超时。
_S7X24_STATE_LOCK = threading.Lock()

# D07-04：半开探针占坑标志。冷却到期瞬间多个并发请求会同时看到「已到期」，若无占坑则全部
# 穿透打上游（惊群）。占坑与判定必须在同一临界区内完成，探针在 finally 释放（成功/失败/
# CancelledError 均覆盖）。探针在网络层受 httpx 超时约束（CLS 5s / 7x24 FETCH_TIMEOUT_SECONDS），
# 不含无界等待；标志为进程内状态，不持久化，进程重启即复位。
_CLS_HALF_OPEN_IN_FLIGHT = False
_S7X24_HALF_OPEN_IN_FLIGHT = False

BreakerVerdict = Literal["allow", "probe", "fast_fail"]


def _monotonic() -> float:
    """熔断器冷却计时基准（秒）：单调时钟，不受系统挂钟 NTP 回拨/前拨影响。

    模块级别名便于单测按名 patch 确定性推进熔断时间（禁止用真实 sleep 熬测试）。
    """
    return time.monotonic()


def _decide_breaker_verdict(
    *,
    failures: int,
    opened_at: float,
    threshold: int,
    cooldown_seconds: float,
    now: float,
    probe_in_flight: bool,
) -> BreakerVerdict:
    """纯函数判定：``allow``（放行）/ ``probe``（半开单探针）/ ``fast_fail``（快速失败）。

    调用方必须在同一临界区内读取状态快照并完成探针占坑，否则并发请求会同时拿到 ``probe``。
    """
    if failures < threshold:
        return "allow"
    if now - opened_at < cooldown_seconds:
        return "fast_fail"
    # 冷却到期：同一冷却周期只放行 1 个探针，其余快速失败走回退源
    return "fast_fail" if probe_in_flight else "probe"


def _acquire_cls_request_slot() -> BreakerVerdict:
    """CLS 熔断门控：锁内原子判定 + 半开探针占坑；日志一律在锁外。"""
    global _CLS_HALF_OPEN_IN_FLIGHT
    with _CLS_STATE_LOCK:
        verdict = _decide_breaker_verdict(
            failures=_CLS_CONSECUTIVE_FAILURES,
            opened_at=_CLS_CIRCUIT_OPENED_AT,
            threshold=_CLS_FAILURE_THRESHOLD,
            cooldown_seconds=_CLS_CIRCUIT_COOLDOWN_SECONDS,
            now=_monotonic(),
            probe_in_flight=_CLS_HALF_OPEN_IN_FLIGHT,
        )
        if verdict == "probe":
            _CLS_HALF_OPEN_IN_FLIGHT = True

    if verdict == "probe":
        logger.info("[NewsFetcher] CLS circuit breaker is HALF-OPEN. Attempting probe request.")
    elif verdict == "fast_fail":
        logger.warning("[NewsFetcher] CLS circuit breaker is OPEN. Fast failing request.")
    return verdict


def _release_cls_probe_slot(verdict: BreakerVerdict) -> None:
    """释放 CLS 半开探针占坑；非探针调用不触碰状态（不得误清他人在飞标志）。"""
    global _CLS_HALF_OPEN_IN_FLIGHT
    if verdict != "probe":
        return
    with _CLS_STATE_LOCK:
        _CLS_HALF_OPEN_IN_FLIGHT = False


def _acquire_s7x24_request_slot() -> BreakerVerdict:
    """新浪 7x24 熔断门控：锁内原子判定 + 半开探针占坑；日志一律在锁外。"""
    global _S7X24_HALF_OPEN_IN_FLIGHT
    with _S7X24_STATE_LOCK:
        verdict = _decide_breaker_verdict(
            failures=_S7X24_CONSECUTIVE_FAILURES,
            opened_at=_S7X24_CIRCUIT_OPENED_AT,
            threshold=_S7X24_FAILURE_THRESHOLD,
            cooldown_seconds=_S7X24_CIRCUIT_COOLDOWN_SECONDS,
            now=_monotonic(),
            probe_in_flight=_S7X24_HALF_OPEN_IN_FLIGHT,
        )
        if verdict == "probe":
            _S7X24_HALF_OPEN_IN_FLIGHT = True

    if verdict == "probe":
        logger.info("[NewsFetcher] Sina 7x24 circuit breaker is HALF-OPEN. Attempting probe request.")
    elif verdict == "fast_fail":
        logger.warning("[NewsFetcher] Sina 7x24 circuit breaker is OPEN. Fast failing fallback request.")
    return verdict


def _release_s7x24_probe_slot(verdict: BreakerVerdict) -> None:
    """释放新浪 7x24 半开探针占坑；非探针调用不触碰状态。"""
    global _S7X24_HALF_OPEN_IN_FLIGHT
    if verdict != "probe":
        return
    with _S7X24_STATE_LOCK:
        _S7X24_HALF_OPEN_IN_FLIGHT = False


def _run_with_python_string_storage(fetcher):
    """Run AKShare calls under a single critical section for global pandas option safety."""
    # 限制锁获取最大超时时间为 10.0 秒，防止连环死锁
    acquired = _pd_options_lock.acquire(timeout=10.0)
    if not acquired:
        raise TimeoutError("[NewsFetcher] Could not acquire _pd_options_lock within 10s")
    try:
        old_storage = pd.options.mode.string_storage
        pd.options.mode.string_storage = "python"
        try:
            return fetcher()
        finally:
            pd.options.mode.string_storage = old_storage
    finally:
        _pd_options_lock.release()


def _ensure_dataframe(result, source: str = "") -> pd.DataFrame | None:
    """Normalize akshare return value to DataFrame or None.
    Some akshare APIs return list instead of DataFrame on certain versions/error paths.
    """
    if result is None:
        return None
    if isinstance(result, pd.DataFrame):
        return result
    if isinstance(result, list):
        if not result:
            return pd.DataFrame()
        try:
            return pd.DataFrame(result)
        except Exception as e:
            _log_with_severity(e, "[NewsFetcher] Failed to convert list to DataFrame from %s", source)
            return None
    logger.warning("[NewsFetcher] Unexpected return type from %s: %s", source, type(result).__name__)
    return None


# D03-10：允许可选的 1~3 位毫秒后缀（新浪部分源返回 `.000` 等），解析时截取前 19 位。
_NEWS_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(\.\d{1,3})?$")

# D07-05（R24）：仅日期（公告）的保守时间标记 —— CST 收盘线 15:00。
# 巨潮公告若上游只给日期（akshare 的「公告时间」在 pandas 格式化漂移 / 上游变更时退化为
# 纯日期），真实披露时刻未知：可能在盘中，也可能在盘后。若补 00:00（旧口径），
# services/news_sentiment_index_service.assign_trade_day 会把盘后重大公告前视归入
# 「披露当日盘中」情绪桶（全源最高权重 1.5），构成前视偏差。
# 取收盘线作标记的理由：归属恒为「次一交易日」，而任何真实披露时刻（含盘后）的归属
# 同样不早于次一交易日 → 方向安全（只会保守推迟，不会提前）。
DAY_ONLY_PUBLISH_TIME = datetime.time(15, 0)

# 时间精度标记值：`"day"` = 上游只给日期（publish_time 为收盘线保守标记）；
# `"timestamp"` = 上游给出具体时刻（精度不低于分钟）。
TIME_PRECISION_DAY = "day"
TIME_PRECISION_TIMESTAMP = "timestamp"

# N3-5：个股公告层（巨潮官方层 + akshare 回退层）采集上界。
# - 回看窗口与切换前 akshare 层一致（180 天，保证「近半年找不到公告」的语义不退化），两层共用；
# - 单页 30 条（上游实测默认值）；巨潮官方层最多翻 _CNINFO_ANNOUNCEMENT_MAX_PAGES 页 = 最近 90 条；
#   触顶且上游仍有更多时**显式告警**（不静默截断）；
# - 单请求 5s + 整层 10s 预算（外层 wait_for 为 15s，避免单只股票耗尽 IO 池槽位）。
_ANNOUNCEMENT_LOOKBACK_DAYS = 180
_CNINFO_ANNOUNCEMENT_MAX_PAGES = 3
_CNINFO_ANNOUNCEMENT_TIMEOUT_SECONDS = 5.0
_CNINFO_ANNOUNCEMENT_BUDGET_SECONDS = 10.0


def _is_day_precision(raw: str | None) -> bool:
    """公告时间原文是否只到日期（``YYYY-MM-DD``，<=10 字符）→ 时间精度为「日」。"""
    text = (raw or "").strip()
    return bool(text) and len(text) <= 10


def _parse_news_time(raw: str | None, *, day_only: bool = False) -> datetime.datetime | None:
    """把公历时间字符串解析为存库格式：CST 本地化后转 UTC tz-naive（参考 CLS 时间戳/DB 存储口径）。

    - day_only=True：仅日期（公告）补 CST 收盘线 15:00:00 作**保守标记**（D07-05，R24：
      披露时刻未知时不得回填 00:00 —— 那会把盘后公告前视归入披露当日盘中情绪桶）；
      已含时间的输入原样解析，不再追加（review08-D1 复核护栏：防上游 pandas 格式化行为
      漂移导致长度校验失败、时间全丢）。
    - 解析失败返回 None（调用方按缺失时间处理，不影响其余文档）。
    """
    raw_text = (raw or "").strip()
    if not raw_text:
        return None
    if day_only and len(raw_text) <= 10:
        text = f"{raw_text} {DAY_ONLY_PUBLISH_TIME.strftime('%H:%M:%S')}"
    else:
        text = raw_text
    # D03-10：先按正则校验整体格式（含可选毫秒），再截取秒级前缀解析；带毫秒不得整条丢弃。
    if not _NEWS_TIME_RE.match(text):
        return None
    try:
        parsed = datetime.datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")  # noqa: DTZ007  巨潮发布时间为 CST 本地时间文本，无时区字面量；下方 to_utc_for_db 按 CST 归属
    except ValueError:
        return None
    # 无 tz 的巨潮时间为 CST 本地时间 → 本地化后转 UTC naive 存库
    return to_utc_for_db(parsed)


def _parse_us_change_pct(raw: Any) -> float | None:
    """解析新浪美股涨跌幅（``chg``）；无法确认为真实数值时返回 None（R21 未知≠0）。

    缺键 / None / 空串 / 非数字 / NaN / ±Inf / 布尔 一律返回 None，由调用方显式表达
    未知；只有解析出的有限数值（含真 0.0）才返回 float，从而把「平盘」与「未知」分开。
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None
    try:
        pct = float(raw)
    except (ValueError, TypeError):
        return None
    return pct if math.isfinite(pct) else None


def _cell_str(row: pd.Series, col: str | None) -> str:
    """读取 DataFrame 单元格并清洗为字符串（D03-07，R21）。

    巨潮公告表可能含 NaN / None（如缺失的「公告链接」），直接 ``str()`` 会产出字面
    "nan"/"None"：这些值是非空真值，会被下游当作有效 URL，使不同公告在
    ``news_match.dedupe_documents`` 中因 URL 相同被误去重。此处统一语义：
    列缺失 / None / NaN → 空串，其余 ``strip()`` 后返回。
    """
    if not col:
        return ""
    val = row.get(col)
    if val is None or pd.isna(val):
        return ""
    return str(val).strip()


def _open_cninfo_client() -> httpx.Client:
    """构造巨潮官方公告层的**同步**客户端（IO 线程池内核使用，不套 async 装饰器，R16）。"""
    kwargs = cninfo.build_client_kwargs()
    kwargs["timeout"] = _CNINFO_ANNOUNCEMENT_TIMEOUT_SECONDS
    return httpx.Client(**kwargs)


def _to_announcement_doc(doc: dict, symbol: str) -> dict | None:
    """巨潮解析内核文档 → 内核内部 doc；``sec_code`` 与请求标的不符（防御性）返回 ``None``。

    ``publish_time`` 来自 ``announcementTime``（毫秒时间戳）→ UTC tz-naive **精确时刻**，故
    ``time_precision`` 恒为 ``"timestamp"``（与 D07-05 的 ``"day"`` 保守标记区分）；时间戳缺失时
    保持 ``None``（R21：不得回填收盘线或臆造时刻），由下游窗口过滤统一计数丢弃。
    """
    sec_code = doc.get("sec_code")
    if isinstance(sec_code, str) and sec_code and sec_code != symbol:
        return None
    return {
        "title": doc.get("text") or "",
        "publish_time": doc.get("publish_time"),
        "time_precision": TIME_PRECISION_TIMESTAMP,
        "url": doc.get("source_url") or "",
        "content": "",
        "source_label": "巨潮公告",
    }


def _has_next_page(page_info: dict, page_num: int) -> bool:
    """分页信息是否表示还有下一页（``hasMore`` 优先，缺失时用 ``totalpages`` 兜底）。"""
    has_more = page_info.get("has_more")
    if isinstance(has_more, bool):
        return has_more
    total_pages = page_info.get("total_pages")
    return isinstance(total_pages, int) and not isinstance(total_pages, bool) and page_num < total_pages


def _screen_announcement_docs(
    docs: list[dict], start_cst: datetime.date, now_cst: datetime.datetime
) -> tuple[list[dict], int]:
    """剔除时刻明显异常的条目（时间戳单位漂移 / 未来时间）并按时间降序排列。

    返回 ``(有效 doc 列表, 丢弃条数)``。``publish_time`` 为 ``None`` 的条目**保留**（缺失时间由
    下游窗口过滤统一计数处理，此处不得臆造时刻，R21）；只有落在回看窗口之外的**有值**时刻才算
    异常（如上游把毫秒漂移成秒 → 时间落在 1970 年附近），必须剔除而不是带着错误时刻流入 AI
    上下文 / 情绪桶（R24）。
    """
    lower = datetime.datetime.combine(start_cst, datetime.time(0, 0), tzinfo=CST_TZ).astimezone(datetime.UTC).replace(
        tzinfo=None
    ) - timedelta(days=1)
    upper = now_cst.astimezone(datetime.UTC).replace(tzinfo=None) + timedelta(days=1)
    kept: list[dict] = []
    dropped = 0
    for doc in docs:
        publish_time = doc["publish_time"]
        if publish_time is not None and (publish_time < lower or publish_time > upper):
            dropped += 1
            continue
        kept.append(doc)
    # 降序：缺失时间的条目排末尾（不参与时间比较，避免与 naive datetime 混比）
    timed = [doc for doc in kept if doc["publish_time"] is not None]
    untimed = [doc for doc in kept if doc["publish_time"] is None]
    timed.sort(key=lambda doc: doc["publish_time"], reverse=True)
    return timed + untimed, dropped


def _fetch_cninfo_announcements(symbol: str, ts_code: str, *, log_prefix: str = "") -> list[dict] | None:
    """巨潮官方公告层（毫秒精度，N3-5）：成功返回内部 doc 列表（**可为空** = 区间内真实无公告）。

    层不可用（网络失败 / 响应结构漂移 / 股票列表取不到 ``orgId`` / 无法按个股过滤）返回 ``None``，
    由调用方回落 akshare 日期精度层（D07-05 的兜底语义保持）。失败**不**伪装成「无公告」，
    合法空结果也**不**伪装成失败（D5-08，R21）。本函数为同步实现（IO 线程池内核，R16）。
    """
    now_cst = get_now()
    end_date = now_cst.strftime("%Y-%m-%d")
    start_cst = (now_cst - timedelta(days=_ANNOUNCEMENT_LOOKBACK_DAYS)).date()
    try:
        with _open_cninfo_client() as client:
            org_id = cninfo.fetch_org_id_sync(client, symbol)
            if org_id is None:
                logger.warning(
                    "[News] %sCNINFO stock list has no orgId for %s, falling back to akshare layer",
                    log_prefix,
                    ts_code,
                )
                return None
            stock_param = cninfo.build_stock_param(symbol, org_id)
            docs: list[dict] = []
            deadline = time.monotonic() + _CNINFO_ANNOUNCEMENT_BUDGET_SECONDS
            truncated = False
            for page_num in range(1, _CNINFO_ANNOUNCEMENT_MAX_PAGES + 1):
                payload = cninfo.fetch_page_sync(
                    client,
                    cninfo.DEFAULT_COLUMN,
                    start_cst,
                    end_date,
                    page_num=page_num,
                    stock=stock_param,
                )
                if not cninfo.has_expected_envelope(payload):
                    logger.warning(
                        "[News] %sCNINFO announcement payload missing expected envelope for %s (page %d), "
                        "falling back to akshare layer",
                        log_prefix,
                        ts_code,
                        page_num,
                    )
                    return None
                page_docs, page_info = cninfo.parse_announcement_payload(payload)
                for raw_doc in page_docs:
                    doc = _to_announcement_doc(raw_doc, symbol)
                    if doc is not None:
                        docs.append(doc)
                if not _has_next_page(page_info, page_num):
                    break
                if page_num >= _CNINFO_ANNOUNCEMENT_MAX_PAGES or time.monotonic() >= deadline:
                    truncated = True
                    break
            if truncated:
                logger.warning(
                    "[News] %sCNINFO announcements for %s truncated at %d page(s) (upstream still has more); "
                    "older entries are not fetched",
                    log_prefix,
                    ts_code,
                    _CNINFO_ANNOUNCEMENT_MAX_PAGES,
                )
            screened, dropped = _screen_announcement_docs(docs, start_cst, now_cst)
            if dropped:
                logger.warning(
                    "[News] %sDropped %d CNINFO announcement(s) for %s with implausible announcementTime "
                    "(outside the %d-day lookback window)",
                    log_prefix,
                    dropped,
                    ts_code,
                    _ANNOUNCEMENT_LOOKBACK_DAYS,
                )
            return screened
    except Exception as e:
        _log_with_severity(
            e,
            f"[News] {log_prefix}CNINFO announcement layer failed for %s: %s",
            ts_code,
            DataSanitizer.sanitize_error(e),
        )
        return None


def _fetch_akshare_announcements(symbol: str, ts_code: str, *, log_prefix: str = "") -> tuple[list[dict], str]:
    """akshare 巨潮公告**回退层**（仅日期精度，D07-05 兜底语义逐字保留）。

    返回 ``(docs, coverage)``：``coverage`` 为 ``"ok"``（成功，含合法空表）/ ``"fail"``。仅在巨潮
    官方层不可用时调用；限速令牌在此**按需**消耗（pandas 全局锁外，review08-B4-FIND-03）。
    """
    docs: list[dict] = []
    try:
        get_akshare_rate_limiter().consume(1)
        ak = _get_akshare()  # review08-B5: 惰性导入（内核在 IO 线程池中执行，不在启动路径）
        # B3：本调用仅面向 A 股，固定传 "沪深京"（akshare market 另支持 港股/三板/基金/债券/监管/预披露，
        # 非"仅支持该值"；本项目按业务范围固定 A 股口径）
        market = "沪深京"
        # Get last 6 months to ensure we find *something* (e.g. quarterly reports)
        end_date = get_now().strftime("%Y%m%d")
        start_date = (get_now() - timedelta(days=_ANNOUNCEMENT_LOOKBACK_DAYS)).strftime("%Y%m%d")

        # review08-B4-FIND-03 / N3-4：pandas string_storage workaround 收窄至 akshare 调用本身
        df_cninfo = _run_with_python_string_storage(
            lambda: _ensure_dataframe(
                ak.stock_zh_a_disclosure_report_cninfo(
                    symbol=symbol,
                    market=market,
                    start_date=start_date,
                    end_date=end_date,
                ),
                source="stock_zh_a_disclosure_report_cninfo",
            )
        )

        if df_cninfo is None:
            return docs, "fail"
        if df_cninfo.empty:
            # 合法空表：查询成功但区间内无公告 → 不是采集故障（D5-08，R21）
            return docs, "ok"
        # Column names may vary by akshare version or encoding.
        # Known structure: [代码, 简称, 公告标题, 公告时间, 公告链接]
        # We use name-based lookup with positional fallback.
        cols = list(df_cninfo.columns)
        title_col = "公告标题" if "公告标题" in cols else (cols[2] if len(cols) > 2 else None)
        time_col = "公告时间" if "公告时间" in cols else (cols[3] if len(cols) > 3 else None)
        url_col = "公告链接" if "公告链接" in cols else None
        if not title_col:
            return docs, "fail"
        for _, row in df_cninfo.iterrows():
            title = _cell_str(row, title_col)
            raw_date = _cell_str(row, time_col)
            docs.append(
                {
                    "title": title,
                    # 仅日期 → 补 CST 收盘线 15:00 作保守标记后转 UTC naive
                    # （D07-05，R24：披露时刻未知时不得回填 00:00）；含时间则原样解析
                    "publish_time": _parse_news_time(raw_date, day_only=True),
                    # D07-05：显式标注时间精度，供窗口过滤按 CST 日期比较上界
                    # （避免当日 15:00 前抓取把「今日公告」误判为未来条目剔除）
                    "time_precision": TIME_PRECISION_DAY if _is_day_precision(raw_date) else TIME_PRECISION_TIMESTAMP,
                    # 缺失链接清洗为空串 → get_stock_news_documents 统一转 None（D03-07）
                    "url": _cell_str(row, url_col),
                    "content": "",
                    "source_label": "巨潮公告",
                }
            )
        return docs, "ok"
    except Exception as e:
        _log_with_severity(
            e,
            f"[News] {log_prefix}CNINFO disclosure failed for %s: %s",
            ts_code,
            DataSanitizer.sanitize_error(e),
        )
        return docs, "fail"


def _fetch_stock_news_core(
    symbol: str,
    ts_code: str,
    *,
    log_prefix: str = "",
) -> tuple[list[dict], list[dict], dict[str, str]]:
    """一次抓取并归一化 CNINFO 公告 + 新浪个股新闻（review08-D1 共享内核，N3-5 更新）。

    返回 ``(announcement_docs, news_docs, coverage)``：
    - 公告层为**主备两段**：巨潮官方 API（``cninfo``，毫秒精度，``time_precision="timestamp"``）
      为主，失败时回落 akshare 巨潮日期精度层（``time_precision="day"`` 的 15:00 保守标记，
      D07-05/R24）；
    - 内部 doc 结构：``{"title", "publish_time"(UTC tz-naive datetime|None),
      "time_precision"("day"|"timestamp"), "url", "content", "source_label"}``；
      ``time_precision="day"`` 表示上游只给日期（``publish_time`` 为 CST 收盘线 15:00 的
      保守标记，D07-05/R24），``"timestamp"`` 表示上游给出具体时刻；
    - 不做 limit / 窗口过滤 / 空 title 过滤（由公开方法整形决定）；
    - 单层失败返回该层空列表 + coverage 对应 ``"fail"``；**合法空表**（公告层查询成功但 0 条 /
      新浪包络合法但 0 条新闻）置 ``"ok"``——「区间内真实无事件」不得伪装成采集故障（D5-08，R21）；
      新浪响应缺少 ``class="datelist"`` 包络（登录/拦截/错误页）则判 ``"fail"``，不吞成 ok；
    - 日志文本经 ``log_prefix``
      区分两个公开方法（``get_stock_news`` 传 ``""``，``get_stock_news_documents`` 传 ``"documents "``，
      与各自历史日志逐字一致）。
    - 本函数为**同步内核**（IO 线程池线程执行），不得套 async 装饰器（R16）。
    """
    announcement_docs: list[dict] = []
    news_docs: list[dict] = []
    coverage = {"announcement": "fail", "news": "fail"}

    # Layer 1: 巨潮公告（N3-5：官方 API 毫秒精度为主，akshare 日期精度层为同日回退）
    cninfo_docs = _fetch_cninfo_announcements(symbol, ts_code, log_prefix=log_prefix)
    if cninfo_docs is not None:
        announcement_docs = cninfo_docs
        # 官方层成功（含区间内真实 0 条）即定案：不再调用 akshare 回退层
        coverage["announcement"] = "ok"
    else:
        announcement_docs, coverage["announcement"] = _fetch_akshare_announcements(
            symbol, ts_code, log_prefix=log_prefix
        )

    # Layer 2: 新浪个股新闻列表页（news，N3-4 替换 ak.stock_news_em）
    try:
        symbol_sina = sina_stock.ts_code_to_symbol(ts_code)
        if symbol_sina is None:
            # 无法映射（如指数 ts_code / 非标准后缀）→ 该层按失败处理，不影响公告层
            logger.warning("[News] %sCannot map ts_code %s to Sina symbol, skipping news layer", log_prefix, ts_code)
        else:
            # 同步 httpx 直连（IO 线程池线程执行，R16）；解析复用 news_sources 内核：
            # 无秒时间补 :00 → UTC tz-naive（时间口径 §3.1，与 _parse_news_time 一致）
            html = sina_stock.fetch_page_sync(symbol_sina, page=1)
            # 合法空页保留列表容器 ``class="datelist"``；登录/拦截/错误页不含 →
            # 视为采集失败，而非「区间内无新闻」（D5-08，R21）
            if not sina_stock.has_expected_envelope(html):
                logger.warning(
                    "[News] %sSina stock page missing expected envelope for %s "
                    "(intercept/login page?), skipping news layer",
                    log_prefix,
                    ts_code,
                )
            else:
                parsed = sina_stock.parse_news_list(html, symbol=symbol_sina)
                # NOTE(lazy): content 置空串（列表页无正文，契约允许空串）. ceiling: 每条新闻一次
                # 详情页 HTTP 的在线成本不划算，详情正文仅离线语料增强（N2-1）.
                # upgrade: N5-2 情绪聚合需要正文级特征（标题+URL 不足）时，为 top-N 条目按需抓详情页.
                for doc in parsed:
                    news_docs.append(
                        {
                            "title": doc["text"],
                            "publish_time": doc["publish_time"],
                            # 新浪列表页行内时间精确到分钟（≥ 分钟级）→ 非 day 精度
                            "time_precision": TIME_PRECISION_TIMESTAMP,
                            "url": doc["source_url"],
                            "content": "",
                            "source_label": "sina_stock",
                        }
                    )
                # 包络合法即采集成功：0 条为「区间内真实无新闻」，保住与采集故障的区分（D5-08）
                coverage["news"] = "ok"
    except Exception as e:
        _log_with_severity(
            e,
            f"[News] {log_prefix}Sina stock news failed for %s: %s",
            ts_code,
            DataSanitizer.sanitize_error(e),
        )

    return announcement_docs, news_docs, coverage


async def _fetch_sina_7x24_fallback(limit: int | None = 20, page: int = 1) -> list[dict]:
    """新浪 7x24 回退源（N3-4）：CLS 空数据 / 失败 / 熔断时返回 7x24 快讯。

    - ``page`` 为源 feed 页码（D5-02：page>1 供历史方向补拉使用）；默认 1 行为不变。
    - async-native（``httpx.AsyncClient`` + ``sina_7x24.fetch_page``，内核自带
      ``@log_async_operation``），可被外层 ``asyncio.wait_for`` 取消；``CancelledError``
      不被 ``except Exception`` 捕获、直接传播（R2）。
    - 返回项契约与 CLS 主源一致：``{"title","title_code","content","time"}``，另带
      ``"source": "sina_7x24"`` 与稳定 ``"source_id"``（``CacheManager.normalize_news_item``
      尊重 item 内 source，落库不误标 CLS）；``time`` 为 CST ``YYYY-MM-DD HH:MM:SS`` 文本
      （与 CLS time_str 同口径，订阅服务按字符串比较水位线不受影响）。
    - **NI-F01**：``publish_time`` 缺失（解析失败）的条目被跳过并汇总告警，不得回退
      ``get_now()``——时间参与新闻身份/水位，伪造当前时间会让同一正文每轮重复落库/告警。
      全部条目不可用时返回空列表（不视为有效覆盖，也不触发额外的回退请求）。
    - 熔断沿用 CLS 模式（连续失败 3 次 → 冷却 60s → 半开探活），独立于 CLS 计数；
      **D07-04**：冷却计时用单调时钟，半开仅放行 1 个探针，其余请求快速失败。
    - **模块级函数**：``get_latest_global_news`` 按名调用，单测可 patch 隔离。
    """
    global _S7X24_CONSECUTIVE_FAILURES, _S7X24_CIRCUIT_OPENED_AT

    # 1. 熔断门控（F5-P1: 锁内原子判定；D07-04: 半开单探针占坑 + 单调时钟计时）
    verdict = _acquire_s7x24_request_slot()
    if verdict == "fast_fail":
        return []

    try:
        # B16 同款：httpx async-native 直连（build_client_kwargs 已按 NO_PROXY 语义注入代理）
        async with httpx.AsyncClient(**sina_7x24.build_client_kwargs()) as client:
            payload = await sina_7x24.fetch_page(
                client,
                page=page,
                page_size=limit if limit is not None else sina_7x24.DEFAULT_PAGE_SIZE,
            )
        # D03-10：HTTP 200 也可能是拦截页 / 错误 JSON；包络非法必须走异常路径递增失败计数，
        # 不得清零熔断器（合法空 feed 由 has_expected_envelope 判为 True，正常闭合）。
        if not sina_7x24.has_expected_envelope(payload):
            raise ValueError("Sina 7x24 response missing expected envelope")
        docs, _page_info = sina_7x24.parse_feed_payload(payload)

        # 请求成功，闭合熔断器并清空计数（F5-P1: 锁内重置，锁外记日志）
        with _S7X24_STATE_LOCK:
            was_open = _S7X24_CONSECUTIVE_FAILURES >= _S7X24_FAILURE_THRESHOLD
            _S7X24_CONSECUTIVE_FAILURES = 0
        if was_open:
            logger.info("[NewsFetcher] Sina 7x24 circuit breaker CLOSED (recovered).")

        news_list: list[dict] = []
        invalid_time_count = 0
        for doc in docs:
            text = doc["text"]
            # time：UTC naive → CST 文本（与 CLS time_str 同口径）。
            # NI-F01：缺失发布时间不得回退 now（会为同一正文每轮生成新身份并重复落库/告警），
            # 该条目跳过并显式告警；source_id 透传以便未来稳定身份契约（当前不参与 hash）。
            pub = doc["publish_time"]
            if pub is None:
                invalid_time_count += 1
                continue
            time_str = pub.replace(tzinfo=datetime.UTC).astimezone(CST_TZ).strftime("%Y-%m-%d %H:%M:%S")
            # 7x24 无独立标题：rich_text 同充 title/content（CLS 亦为 title 回退 content）
            news_list.append(
                {
                    "title": text,
                    "title_code": "" if text else "no_title",
                    "content": text,
                    "time": time_str,
                    "source": "sina_7x24",
                    "source_id": str(doc.get("source_id") or ""),
                }
            )

        if invalid_time_count:
            logger.warning(
                "[NewsFetcher] Sina 7x24 item(s) skipped: missing or invalid publish time "
                "(source=sina_7x24, skipped=%d, usable=%d); excluded items are not emitted as events.",
                invalid_time_count,
                len(news_list),
            )

        # 按时间降序排列（与 CLS 主源一致）
        news_list.sort(key=lambda x: x["time"], reverse=True)
        return news_list[:limit] if limit is not None else news_list

    except Exception as e:
        # 异常处理：递增连续失败计数并视情况触发熔断
        # F5-P1: 锁内完成 read-modify-write（递增+阈值判断+熔断时间设置），锁外记日志
        with _S7X24_STATE_LOCK:
            _S7X24_CONSECUTIVE_FAILURES += 1
            count = _S7X24_CONSECUTIVE_FAILURES
            if count >= _S7X24_FAILURE_THRESHOLD:
                _S7X24_CIRCUIT_OPENED_AT = _monotonic()
                is_threshold: bool | None = count == _S7X24_FAILURE_THRESHOLD
            else:
                is_threshold = None  # 未达阈值标志

        if is_threshold is True:
            _log_with_severity(
                e,
                "[NewsFetcher] Sina 7x24 fallback failed 3 consecutive times. Circuit breaker OPENED. Error: %s",
                DataSanitizer.sanitize_error(e),
            )
        elif is_threshold is False:
            # 半开探活失败：重置冷却计时器（CLS 同款）
            _log_with_severity(
                e,
                "[NewsFetcher] Sina 7x24 fallback failed in HALF-OPEN state. Cooldown reset. Error: %s",
                DataSanitizer.sanitize_error(e),
            )
        else:
            _log_with_severity(
                e,
                "[NewsFetcher] Sina 7x24 fallback request failed (%d/%d): %s",
                count,
                _S7X24_FAILURE_THRESHOLD,
                DataSanitizer.sanitize_error(e),
            )
        return []
    finally:
        # D07-04：探针成功/失败/取消（CancelledError 亦经 finally）都必须释放占坑，
        # 否则后续半开探测被永久拒绝。
        _release_s7x24_probe_slot(verdict)


def _cls_has_expected_envelope(payload: object) -> bool:
    """CLS telegraph 响应是否具备必需 envelope：``data.roll_data`` 必须是 ``list``。

    ``roll_data`` 为空数组属**真实合法空**（此刻无电报）；载荷非 dict、``data`` 缺失 /
    为 ``null`` / 非 dict、``roll_data`` 缺失或非 list（风控 JSON、schema 漂移、拦截页）
    返回 ``False``，调用方据此走失败计数路径，**不得清零熔断计数**。语义与
    ``sina_7x24.has_expected_envelope`` 一致（D03-10）。
    """
    if not isinstance(payload, dict):
        return False
    payload_data = payload.get("data")
    if not isinstance(payload_data, dict):
        return False
    return isinstance(payload_data.get("roll_data"), list)


class NewsFetcher:
    """
    Fetches news data using CNINFO official announcements (akshare fallback) and direct robust
    Sina/CLS clients. Replaces blocked EastMoney interfaces (N3-4: stock news layer switched to Sina;
    N3-5: announcement layer switched to the in-repo cninfo kernel).
    """

    @staticmethod
    @log_async_operation(
        operation_name="news_get_stock_news",
        threshold_ms=PerfThreshold.EXTERNAL_NETWORK,
    )
    async def get_stock_news(ts_code: str | None, limit: int | None = 5, as_of: date | None = None):
        """
        Fetch specific stock news using a dual-layer strategy:
        1. 巨潮公告 (cninfo 官方 API, N3-5) - Official exchange filings, 毫秒级 announcementTime；
           失败时回落 akshare ``stock_zh_a_disclosure_report_cninfo``（仅日期精度，D07-05 兜底语义）
        2. 新浪个股列表页 (sina_stock, N3-4) - Fallback to stock news list (Lower quality, more noise)

        akshare 回退层经 pyarrow string_storage workaround 保证 pandas 兼容；巨潮官方层与新浪层
        为同步 httpx 直连（IO 线程池内核执行，不套 async 装饰器）。

        as_of: When set to a historical date, returns empty list to prevent
        look-ahead bias in backtesting / AI context construction.
        """
        if as_of is not None and as_of != get_now().date():
            return []

        if not ts_code:
            return []

        # Extract symbol without suffix suffix for standard AKShare calls
        symbol = ts_code.split(".")[0]

        # Run the IO bound calls in the thread pool
        def _fetch():
            def _shape(doc: dict) -> dict:
                return {
                    "title": doc["title"],
                    "publish_time": doc["publish_time"],
                    "source": doc["source_label"],
                }

            try:
                # N3-5：akshare 限速令牌改由回退层按需消耗（官方层 httpx 直连不接限速器），
                # 避免官方层命中时白占全局 akshare 配额；consume() 仍在 IO 线程池线程执行、
                # 且位于 pandas 全局锁外（review08-B4-FIND-03）。
                announcement_docs, news_docs, _coverage = _fetch_stock_news_core(symbol, ts_code)
            except Exception as outer_e:
                _log_with_severity(
                    outer_e,
                    "[News] Fatal error fetching stock news for %s: %s",
                    ts_code,
                    DataSanitizer.sanitize_error(outer_e),
                )
                return []

            # 公告优先，新浪个股回退（与重构前一致：公告层有行即返回，否则用个股新闻层）
            source_docs = announcement_docs if announcement_docs else news_docs
            return [_shape(d) for d in source_docs[:limit]]

        try:
            # We use the IO Thread Pool with a 15-second timeout via asyncio.wait_for
            # to prevent hanging the AI pipeline if the APIs are slow/dead.
            future = ThreadPoolManager().run_async(TaskType.IO, _fetch)
            return await asyncio.wait_for(future, timeout=15.0)
        except TimeoutError as e:
            _log_with_severity(e, "[News] Timeout fetching news for %s", ts_code)
            # 监控告警：asyncio.wait_for 超时仅取消 asyncio.Future 的 await，
            # 底层 ThreadPoolManager IO 线程中的 _fetch（含 akshare 同步调用）
            # 无法被强制取消，会持续占用 IO 池槽位直至 _fetch 自然返回。
            # 多次超时累积可能耗尽 IO 线程池 max_workers，需关注线程池占用。
            logger.warning(
                "[News] Background IO task for %s may still be running after "
                "15s timeout (uncancelable in Python thread pool).",
                ts_code,
            )
            return []
        except Exception as e:
            _log_with_severity(
                e,
                "[News] Error dispatching news fetch task for %s: %s",
                ts_code,
                DataSanitizer.sanitize_error(e),
            )
            return []

    @staticmethod
    @log_async_operation(
        operation_name="news_get_stock_news_documents",
        threshold_ms=PerfThreshold.EXTERNAL_NETWORK,
    )
    async def get_stock_news_documents(
        ts_code: str,
        window_days: int = 30,
        limit: int = 50,
    ) -> dict:
        """合并个股新闻：巨潮公告 + 新浪个股新闻（非二选一回退，N3-5 公告层为官方 API 毫秒精度，
        失败时回落 akshare 日期精度层；news 层自 N3-4 起为新浪）。

        返回 ``{"docs": [...], "coverage": {"announcement": "ok"/"fail", "news": "ok"/"fail"}}``。
        每个 doc 含：ts_code / source_kind（announcement|news）/ title / publish_time（UTC tz-naive datetime，
        存库格式；公告仅日期时为 CST 收盘线 15:00 的保守标记，见 time_precision）/
        time_precision（``"day"`` = 上游只给日期；``"timestamp"`` = 精确时刻）/
        url（无则 None）/ content（可用正文或空串）。
        ``"ok"`` 表示该层采集成功（含「区间内 0 条」），``"fail"`` 表示采集失败（D5-08，R21）。

        解析顺序不依赖 ``head()``：收集两源 → 按 publish_time 降序 → 严格过滤到窗口
        ``[now - window_days, now]``（缺失 publish_time 或晚于窗口上界的异常条目被剔除，
        并汇总一个丢弃计数告警，保证 fetched 计数与 docs 列表一致）→ 再限量。
        ``time_precision="day"`` 的条目上界按 **CST 日期**比较（其 publish_time 是收盘线保守
        标记，若按时刻比较会把当日 15:00 前抓取的「今日公告」误判为未来条目剔除，D07-05）。
        单源失败仍返回另一源结果 + coverage 状态；asyncio.CancelledError 必须传播（R2）。
        as_of 历史回放（look-ahead 防护）由时间窗口本身承担，本接口不做单独 as_of 判断。
        """
        if not ts_code:
            return {"docs": [], "coverage": {}}

        symbol = ts_code.split(".")[0]

        def _fetch():
            docs: list[dict] = []
            coverage = {"announcement": "fail", "news": "fail"}

            try:
                # N3-5：同 get_stock_news，akshare 令牌改由公告回退层按需消耗（官方层 httpx 直连）。
                announcement_docs, news_docs, coverage = _fetch_stock_news_core(
                    symbol, ts_code, log_prefix="documents "
                )
            except Exception as outer_e:
                _log_with_severity(
                    outer_e,
                    "[News] Fatal error fetching stock news documents for %s: %s",
                    ts_code,
                    DataSanitizer.sanitize_error(outer_e),
                )
                # 外层异常（如 string_storage 锁超时）降级为空结果，与重构前闭包初始值一致
                announcement_docs, news_docs = [], []

            # 合并两源（公告在前、新闻在后，排序稳定性与重构前一致）；空 title 文档剔除（documents 口径）
            for src_kind, layer_docs in (("announcement", announcement_docs), ("news", news_docs)):
                for d in layer_docs:
                    title = d["title"]
                    if not title:
                        continue
                    docs.append(
                        {
                            "ts_code": ts_code,
                            "source_kind": src_kind,
                            "title": title,
                            "publish_time": d["publish_time"],
                            # D07-05：精度标记随行透传（窗口过滤按 CST 日期比较上界需要）
                            "time_precision": d.get("time_precision", TIME_PRECISION_TIMESTAMP),
                            "url": d["url"] or None,
                            "content": d["content"],
                        }
                    )

            # 收集两源 → 时间降序 → 窗口过滤 → 限量
            docs.sort(key=lambda d: d["publish_time"] or datetime.datetime.min, reverse=True)  # noqa: DTZ901  # 哨兵边界（None 置尾），排序键不参与时区运算，与 naive publish_time 同口径
            now_cst = get_now()
            now_utc = now_cst.astimezone(datetime.UTC).replace(tzinfo=None)
            now_cst_date = now_cst.date()
            cutoff = now_utc - timedelta(days=window_days)
            # 抓取层剔除异常条目（缺失 publish_time / 晚于窗口上界），保证 fetched 计数与
            # docs 列表一致（下游入库拒绝空时间）；仅汇总一个计数告警，不逐条打印
            windowed: list[dict] = []
            dropped_missing = 0
            dropped_future = 0
            for d in docs:
                publish_time = d["publish_time"]
                if publish_time is None:
                    dropped_missing += 1
                elif d.get("time_precision") == TIME_PRECISION_DAY:
                    # D07-05：day 精度条目的 publish_time 是当日 15:00 CST 保守标记，
                    # 上界按 CST 日期比较 —— 否则当日 15:00 前抓取会把自己刚抓到的
                    # 「今日公告」当成未来条目整批丢弃（误杀）。
                    publish_cst = from_utc_to_cst(publish_time)
                    if publish_cst is not None and publish_cst.date() > now_cst_date:
                        dropped_future += 1
                    elif publish_time >= cutoff:
                        windowed.append(d)
                elif publish_time > now_utc:
                    dropped_future += 1
                elif publish_time >= cutoff:
                    windowed.append(d)
            if dropped_missing or dropped_future:
                logger.warning(
                    "[News] Dropped %d documents with missing publish_time and %d beyond window upper bound for %s",
                    dropped_missing,
                    dropped_future,
                    ts_code,
                )
            return windowed[:limit], coverage

        try:
            future = ThreadPoolManager().run_async(TaskType.IO, _fetch)
            docs, coverage = await asyncio.wait_for(future, timeout=15.0)
            return {"docs": docs, "coverage": coverage}
        except TimeoutError as e:
            _log_with_severity(e, "[News] documents fetch timeout for %s", ts_code)
            logger.warning(
                "[News] Background IO task for %s may still be running after "
                "15s timeout (uncancelable in Python thread pool).",
                ts_code,
            )
            return {"docs": [], "coverage": {}}
        except Exception as e:
            _log_with_severity(
                e,
                "[News] Error dispatching news documents task for %s: %s",
                ts_code,
                DataSanitizer.sanitize_error(e),
            )
            return {"docs": [], "coverage": {}}

    @staticmethod
    @log_async_operation(
        operation_name="news_get_latest_global_news",
        threshold_ms=PerfThreshold.EXTERNAL_NETWORK,
    )
    async def get_latest_global_news(limit: int | None = 20, as_of: date | None = None, page: int = 1):
        """
        Get major financial news (CCTV / Major Portals)

        as_of: When set to a historical date, returns empty list to prevent
        look-ahead bias in backtesting / AI context construction.

        page: 页码（D5-02）。默认 1 = 现有行为（CLS 主源，失败回退新浪 7x24）。
        CLS telegraph 缓存端点不支持分页/游标，故 page>1 的历史方向补拉统一走
        新浪 7x24 feed（本函数既有回退源，条目契约一致，调用方按内容 hash 去重）。
        """
        # 保留原有的 look-ahead bias 保护逻辑
        if as_of is not None and as_of != get_now().date():
            return []

        # D5-02：历史方向补拉（受调用方页数上限约束，防外部源雪崩）。
        if page > 1:
            return await _fetch_sina_7x24_fallback(limit, page=page)

        global _CLS_CONSECUTIVE_FAILURES, _CLS_CIRCUIT_OPENED_AT

        # 1. 熔断门控（F5-P1: 锁内原子判定；D07-04: 半开单探针占坑 + 单调时钟计时）
        break_verdict = _acquire_cls_request_slot()
        if break_verdict == "fast_fail":
            # 熔断开启期间（冷却窗口内 / 半开探针在飞），快速失败 → 回退新浪 7x24（N3-4）
            return await _fetch_sina_7x24_fallback(limit)

        # 2. 直连请求函数 (移出全局锁，避免 akshare 挂起时死锁)
        async def _fetch_cls():
            url = "https://www.cls.cn/api/cache?name=telegraph"
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://www.cls.cn/telegraph",
            }
            # B16: requests → httpx.AsyncClient（async-native IO，可被外层 wait_for 取消）
            # B2 复核: 按 NO_PROXY 语义注入代理 kwargs（配了「直连域名」的国内域名需直连）
            from utils.proxy_manager import ProxyManager

            proxy_kwargs = ProxyManager.get_httpx_proxy_kwargs("www.cls.cn")
            async with httpx.AsyncClient(timeout=5.0, **proxy_kwargs) as client:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                return resp.json()

        try:
            # B16: httpx async-native，直接 await（无需线程池提交）
            data = await _fetch_cls()

            # D07-03：先做完整包络校验，只有包络合法才算「请求成功」。风控 JSON
            # （{"data": null} / {"errno": 1001, "data": {}}）若先清零计数再抛错，
            # 计数会呈 0→1→0→1 振荡，永远达不到 _CLS_FAILURE_THRESHOLD，熔断器失效。
            # D03-10 同款：包络非法走异常路径递增失败计数并回退新浪 7x24。
            if not _cls_has_expected_envelope(data):
                logger.warning("[NewsFetcher] CLS API response missing expected structure")
                raise ValueError("[NewsFetcher] CLS API response missing expected envelope: data.roll_data")

            # 请求成功，闭合熔断器并清空计数（F5-P1: 锁内重置，锁外记日志）
            with _CLS_STATE_LOCK:
                was_open = _CLS_CONSECUTIVE_FAILURES >= _CLS_FAILURE_THRESHOLD
                _CLS_CONSECUTIVE_FAILURES = 0

            if was_open:
                logger.info("[NewsFetcher] CLS circuit breaker CLOSED (recovered).")

            # 3. 解析已校验的 JSON（包络合法但为空 → 回退新浪 7x24，N3-4）
            roll_data = data["data"]["roll_data"]
            if not roll_data:
                return await _fetch_sina_7x24_fallback(limit)

            news_list = []
            invalid_time_count = 0

            for item in roll_data[:limit] if limit is not None else roll_data:
                if not isinstance(item, dict):
                    continue

                # 获取标题与内容（如果不存在 title 则回退至 content 截断）
                # data 层不感知 locale，title 为空时返回业务 code "no_title"，
                # 由 VM/View 层维护 code → i18n key 映射表在渲染时翻译。
                title = item.get("title") or item.get("content", "")
                title_str = str(title).strip()
                title_code = "no_title" if not title_str else ""

                content_str = str(item.get("content") or "").strip()

                # ctime 时间戳转换：自动检测毫秒/秒级。
                # NI-F01：缺失/非法时间不得伪造成当前事件（时间参与新闻身份与水位），
                # 该条目跳过并显式告警，避免同一正文每轮重建身份重复落库/告警。
                ctime = item.get("ctime")
                time_str = ""
                if ctime:
                    try:
                        ctime_val = float(ctime)
                        # 毫秒级时间戳检测：大于 1e12 视为毫秒
                        if ctime_val > 1e12:
                            ctime_val = ctime_val / 1000.0
                        dt = datetime.datetime.fromtimestamp(ctime_val, tz=CST_TZ)
                        time_str = dt.strftime("%Y-%m-%d %H:%M:%S")
                    except Exception as conversion_err:
                        _log_with_severity(
                            conversion_err,
                            "[NewsFetcher] Timestamp conversion failed; item will be excluded: %s",
                            DataSanitizer.sanitize_error(conversion_err),
                        )
                if not time_str:
                    invalid_time_count += 1
                    continue

                news_list.append(
                    {"title": title_str, "title_code": title_code, "content": content_str, "time": time_str}
                )

            if invalid_time_count:
                logger.warning(
                    "[NewsFetcher] CLS item(s) skipped: missing or invalid publish time "
                    "(source=cls, skipped=%d, usable=%d); excluded items are not emitted as events.",
                    invalid_time_count,
                    len(news_list),
                )

            # 按时间降序排列
            news_list.sort(key=lambda x: x["time"], reverse=True)
            return news_list

        except RuntimeError as infra_err:
            # 基础设施错误（如线程池未初始化）不应计入 CLS API 连续失败计数；
            # 回退源为 async-native（不依赖线程池），仍尝试新浪 7x24（N3-4）
            _log_with_severity(
                infra_err,
                "[NewsFetcher] CLS fetch skipped due to infrastructure error: %s",
                DataSanitizer.sanitize_error(infra_err),
            )
            return await _fetch_sina_7x24_fallback(limit)
        except Exception as e:
            # 异常处理，递增连续失败计数并视情况触发熔断
            # F5-P1: 锁内完成 read-modify-write（递增+阈值判断+熔断时间设置），锁外记日志
            with _CLS_STATE_LOCK:
                _CLS_CONSECUTIVE_FAILURES += 1
                count = _CLS_CONSECUTIVE_FAILURES
                if count >= _CLS_FAILURE_THRESHOLD:
                    _CLS_CIRCUIT_OPENED_AT = _monotonic()
                    is_threshold = count == _CLS_FAILURE_THRESHOLD
                else:
                    is_threshold = None  # 未达阈值标志

            if is_threshold is True:
                _log_with_severity(
                    e,
                    "[NewsFetcher] CLS API failed 3 consecutive times. Circuit breaker OPENED. Error: %s",
                    DataSanitizer.sanitize_error(e),
                )
            elif is_threshold is False:
                # 半开探活失败：重置冷却计时器，使下一个 60s 窗口从此刻重新计时
                _log_with_severity(
                    e,
                    "[NewsFetcher] CLS API failed in HALF-OPEN state. Cooldown reset. Error: %s",
                    DataSanitizer.sanitize_error(e),
                )
            else:
                _log_with_severity(
                    e,
                    "[NewsFetcher] CLS API request failed (%d/%d): %s",
                    count,
                    _CLS_FAILURE_THRESHOLD,
                    DataSanitizer.sanitize_error(e),
                )
            # CLS 失败 → 回退新浪 7x24（N3-4）
            return await _fetch_sina_7x24_fallback(limit)
        finally:
            # D07-04：探针成功/失败/取消（CancelledError 亦经 finally）都必须释放占坑，
            # 否则后续半开探测被永久拒绝。
            _release_cls_probe_slot(break_verdict)

    @staticmethod
    @log_async_operation(
        operation_name="news_get_us_major_moves",
        threshold_ms=PerfThreshold.EXTERNAL_NETWORK,
    )
    async def get_us_major_moves(as_of: date | None = None):
        """
        Fetch major US Tech giants performance (NVDA, TSLA, AAPL, MSFT, GOOGL, AMZN, META).
        Uses Sina Finance Custom Sort API (Verified Working).
        Cached for 5 minutes to avoid repeated external API calls.
        S2-4 fix: Added retry logic with exponential backoff.

        P0-4 fix: as_of parameter prevents look-ahead bias. When as_of is not
        today's date (i.e. historical replay), returns empty string instead of
        injecting real-time data into a past context.

        R21: ``chg`` 缺键/非法/非有限时，重点 ticker 显式标注「未知」、top5 回退不列入，
        不得以 0.0% 冒充平盘；真 0 保留为 0.0%。未知结果照常写入 TTL 缓存，避免同一
        未知状态重复请求外部源。
        """
        if as_of is not None:
            if isinstance(as_of, datetime.datetime):
                as_of = as_of.date()
            if as_of != get_now().date():
                logger.debug(
                    "[News] Skipping US major moves for historical date %s (look-ahead guard)",
                    as_of,
                )
                return ""

        with _US_MOVES_CACHE_LOCK:
            cached = _US_MOVES_CACHE.get("result")
            if cached is not None:
                return cached

        MAX_RETRIES = 3
        RETRY_DELAY = 1.0

        async def _fetch():
            # Direct call to Sina US API
            # SEC-006: Use HTTPS to prevent MITM tampering on the wire.
            url = "https://stock.finance.sina.com.cn/usstock/api/jsonp.php/IO/US_CategoryService.getList"
            params = {
                "page": "1",
                "num": "100",
                "sort": "mktcap",  # Sort by market cap to get giants
                "asc": "0",
                "market": "",
                "id": "",
            }
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
            }

            from utils.proxy_manager import ProxyManager

            # B16/B2 复核: 按 NO_PROXY 语义注入代理 kwargs（httpx 0.28 显式 proxy 时忽略 NO_PROXY）
            proxy_cfg = ProxyManager.get_httpx_proxy_kwargs("stock.finance.sina.com.cn")
            async with httpx.AsyncClient(timeout=10, **proxy_cfg) as client:
                resp = await client.get(url, params=params, headers=headers)
                # D03-10：HTTP 5xx/429 等必须抛错触发外层指数退避重试，不得当成空数据短路。
                resp.raise_for_status()
                content = resp.text

                start = content.find("(")
                end = content.rfind(")")
                if start != -1 and end != -1 and start < end:
                    json_str = content[start + 1 : end]
                    try:
                        data = json.loads(json_str)
                        # SEC-006: schema validation — reject unexpected structures
                        # that could result from MITM tampering on legacy HTTP.
                        if not isinstance(data, dict):
                            logger.warning("[News] Sina US API returned non-dict JSON, skipping")
                            # F5-P1: 锁内递增，锁外无 IO
                            with _SINA_STATE_LOCK:
                                _SINA_CONSECUTIVE_EMPTY["us_api"] += 1
                            # D03-10：结构非法返回 None（触发重试），区别于合法空列表。
                            return None
                        result = data.get("data", [])
                        if not isinstance(result, list):
                            logger.warning("[News] Sina US API 'data' field is not a list, skipping")
                            # F5-P1: 锁内递增
                            with _SINA_STATE_LOCK:
                                _SINA_CONSECUTIVE_EMPTY["us_api"] += 1
                            # D03-10：结构非法返回 None（触发重试）。
                            return None
                        if result:
                            # F5-P1: 锁内重置
                            with _SINA_STATE_LOCK:
                                _SINA_CONSECUTIVE_EMPTY["us_api"] = 0
                        else:
                            # F5-P1: read-modify-write 同临界区，logger 移出锁外
                            with _SINA_STATE_LOCK:
                                _SINA_CONSECUTIVE_EMPTY["us_api"] += 1
                                count = _SINA_CONSECUTIVE_EMPTY["us_api"]
                            if count >= _SINA_EMPTY_THRESHOLD:
                                logger.warning(
                                    "[News] Sina US API returned empty data %d consecutive times. Data source may be degraded.",
                                    count,
                                )
                            else:
                                logger.warning("[News] Sina US API returned empty data (consecutive: %d)", count)
                        return result
                    except json.JSONDecodeError as e:
                        # F5-P1: read-modify-write 同临界区，logger 移出锁外
                        with _SINA_STATE_LOCK:
                            _SINA_CONSECUTIVE_EMPTY["us_api"] += 1
                            count = _SINA_CONSECUTIVE_EMPTY["us_api"]
                        _log_with_severity(
                            e,
                            "[News] Failed to decode JSON from Sina US API (consecutive: %d)",
                            count,
                        )
                        # D03-10：JSONP 截断/解析失败返回 None（触发重试），不得伪装成空数据。
                        return None
            # F5-P1: read-modify-write 同临界区，logger 移出锁外
            with _SINA_STATE_LOCK:
                _SINA_CONSECUTIVE_EMPTY["us_api"] += 1
                count = _SINA_CONSECUTIVE_EMPTY["us_api"]
            log_fn = logger.error if count >= _SINA_EMPTY_THRESHOLD else logger.warning
            log_fn("[News] Sina US API JSONP structure invalid (consecutive: %d)", count)
            # D03-10：JSONP 包络缺失返回 None（触发重试）。
            return None

        data_list = None
        last_error = None
        for attempt in range(MAX_RETRIES):
            try:
                data_list = await _fetch()  # B16: httpx async-native，直接 await
            except Exception as e:
                last_error = e
                _log_with_severity(
                    e,
                    "[News] US API attempt %d/%d failed: %s",
                    attempt + 1,
                    MAX_RETRIES,
                    DataSanitizer.sanitize_error(e),
                )
            else:
                if data_list is not None:
                    break
            # D07-11：空返回 / 结构非法（_fetch 返回 None）与 except 分支同口径指数退避，
            # 避免零间隔重试风暴；最后一次失败后不再等待（CancelledError 不在此路径上等待）。
            if attempt < MAX_RETRIES - 1:
                await asyncio.sleep(RETRY_DELAY * (2**attempt))

        if not data_list:
            error_msg = f"Global data unavailable after {MAX_RETRIES} retries"
            if last_error:
                # R9：该消息经返回值进入 UI / AI 上下文，异常文本可能含代理凭证或 token，
                # 必须先经 DataSanitizer 脱敏（与本模块其他日志路径一致）。
                error_msg += f": {DataSanitizer.sanitize_error(last_error)}"
            return error_msg

        try:
            # Key mappings (Sina Names -> Ticker/English)
            key_tickers = [
                "NVDA",
                "TSLA",
                "AAPL",
                "MSFT",
                "GOOGL",
                "AMZN",
                "META",
                "AMD",
            ]

            summary = []
            # D07-11：单条非 dict 脏元素只跳过自身（并计数告警），不得让 AttributeError
            # 冒到外层 except 把整批结果报废成 "Global data error."。
            skipped_items = 0
            for item in data_list:
                if not isinstance(item, dict):
                    skipped_items += 1
                    continue
                # Sina structure: {name: "NVDA", cname: "英伟达", price: "135.2", diff: "3.2", chg: "2.45", ...}
                ticker = item.get("name", "")
                cname = item.get("cname", "")

                matched = False
                if ticker in key_tickers:
                    matched = True

                # R21：涨跌幅缺键/非法/非有限时不得以 0.0% 冒充平盘，pct=None 表示未知
                pct = _parse_us_change_pct(item.get("chg"))

                if matched:
                    display_name = ticker if ticker else cname
                    if pct is None:
                        # 重点 ticker 仍列出，但显式标注未知（不得伪造成 0%）
                        summary.append(f"{display_name}: 未知")
                    else:
                        summary.append(f"{display_name}: {pct}%")
                elif pct is not None and abs(pct) > 3.0:
                    display_name = ticker if ticker else cname
                    summary.append(f"{display_name}: {pct}%")

            # If no giants found (unlikely with mktcap sort), take top 3 movers
            if not summary and data_list:
                for item in data_list[:5]:
                    if not isinstance(item, dict):
                        continue
                    name = item.get("name", "Unknown")
                    pct = _parse_us_change_pct(item.get("chg"))
                    if pct is None:
                        # 未知涨跌幅不参与「异动」列表，避免以 0 或原始坏值入 Prompt
                        continue
                    summary.append(f"{name}: {pct}%")

            if skipped_items:
                # 结构性故障不得静默：保留计数告警（数据源 schema 漂移 / MITM 注入的可见信号）
                logger.warning(
                    "[News] Skipped %d malformed item(s) of %d in Sina US API data",
                    skipped_items,
                    len(data_list),
                )

            result = ", ".join(summary)
            with _US_MOVES_CACHE_LOCK:
                _US_MOVES_CACHE["result"] = result
            return result

        except Exception as e:
            _log_with_severity(
                e,
                "[News] Error fetching US moves: %s",
                DataSanitizer.sanitize_error(e),
            )
            return "Global data error."

    @staticmethod
    @log_async_operation(
        operation_name="news_get_hot_concepts",
        threshold_ms=PerfThreshold.EXTERNAL_NETWORK,
    )
    async def get_hot_concepts(limit: int | None = 8):
        """
        Get top performing concept boards.
        Uses Sina Finance (verified working, not blocked).
        B2: 直连 HTTPS 端点（httpx async-native），消除 akshare 内部明文 HTTP 与无 timeout
        问题（SEC-006：HTTPS 防 MITM 篡改，概念热度进入 AI 上下文）。解析与 akshare
        stock_sector_spot 内部一致：JSONP → dict → 逐条 value.split(",")，仅消费「板块」/
        「涨跌幅」两列；列序漂移由本项目独立承担（新浪端点结构变更时需同步跟进）。

        Returns:
            list[dict] on success. Empty list on failure or when source returns
            no data, so callers can safely use the result without try/except.
            Only asyncio.CancelledError is propagated for graceful shutdown.
        """

        async def _fetch() -> list[tuple[str, float]]:
            # B16/B2: httpx async-native IO（可被外层 wait_for 取消）；HTTPS 防 MITM
            # B2 复核: 按 NO_PROXY 语义注入代理 kwargs（httpx 0.28 显式 proxy 时忽略 NO_PROXY）
            from utils.proxy_manager import ProxyManager

            proxy_cfg = ProxyManager.get_httpx_proxy_kwargs("money.finance.sina.com.cn")
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            }
            async with httpx.AsyncClient(timeout=_HOT_CONCEPTS_TIMEOUT_SECONDS, **proxy_cfg) as client:
                resp = await client.get(
                    "https://money.finance.sina.com.cn/q/view/newFLJK.php",
                    params={"param": "class"},
                    headers=headers,
                )
                resp.raise_for_status()
                text = resp.text

            start = text.find("{")
            if start == -1:
                raise ValueError("[News] Hot concepts JSONP response missing '{' prefix")
            json_data = json.loads(text[start:])
            if not isinstance(json_data, dict):
                # 响应结构异常（含 JSON null / 非对象）视为数据源故障
                raise ValueError("[News] Hot concepts response is not a JSON object")
            rows: list[tuple[str, float]] = []
            for value in json_data.values():
                fields = value.split(",")
                # 列序: label,板块,公司家数,平均价格,涨跌额,涨跌幅,总成交量,总成交额,
                # 股票代码,个股-涨跌幅,个股-当前价,个股-涨跌额,股票名称
                if len(fields) < 6:
                    continue  # 新浪列序漂移防御：列数不足时跳过，不产出错误数据
                name = fields[1].strip()
                if not name:
                    continue
                try:
                    change_val = float(fields[5])
                except (ValueError, TypeError):
                    # 非法涨跌幅（N/A / 空串 / 非数字）不参与排名：不得先置 0 伪装成平盘（R21）
                    continue
                if not math.isfinite(change_val):
                    # NaN / ±inf 不是合法涨跌幅，整行排除后再排序与 limit，避免伪零挤占排名
                    continue
                rows.append((name, change_val))
            return rows

        try:
            rows = await asyncio.wait_for(_fetch(), timeout=_HOT_CONCEPTS_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            logger.warning("[News] Hot concepts fetch cancelled during shutdown.")
            raise
        except TimeoutError as e:
            # F5-P1: read-modify-write 同临界区，logger 移出锁外
            with _SINA_STATE_LOCK:
                _SINA_CONSECUTIVE_FAILURES["concept"] += 1
                count = _SINA_CONSECUTIVE_FAILURES["concept"]
            if count % _SINA_FAILURE_ERROR_INTERVAL == 0:
                _log_with_severity(
                    e,
                    "[News] Hot concepts fetch timed out (%.0fs). Consecutive failures: %d. Data source may be degraded.",
                    _HOT_CONCEPTS_TIMEOUT_SECONDS,
                    count,
                )
            else:
                _log_with_severity(
                    e,
                    "[News] Hot concepts fetch timed out (%.0fs). Consecutive failures: %d.",
                    _HOT_CONCEPTS_TIMEOUT_SECONDS,
                    count,
                )
            return []
        except Exception as e:
            # F5-P1: read-modify-write 同临界区，logger 移出锁外
            with _SINA_STATE_LOCK:
                _SINA_CONSECUTIVE_FAILURES["concept"] += 1
                count = _SINA_CONSECUTIVE_FAILURES["concept"]
            if count % _SINA_FAILURE_ERROR_INTERVAL == 0:
                # B2 复核: 升级分支文案与普通分支可区分（与 TimeoutError 分支同款降级后缀）
                _log_with_severity(
                    e,
                    "[News] Hot concepts fetch failed (%d consecutive). Data source may be degraded. Error: %s",
                    count,
                    DataSanitizer.sanitize_error(e),
                )
            else:
                _log_with_severity(
                    e,
                    "[News] Hot concepts fetch failed (%d consecutive). Error: %s",
                    count,
                    DataSanitizer.sanitize_error(e),
                )
            return []

        if not rows:
            # 解析成功但无有效条目 — treat as empty (与既有 df.empty 语义一致)
            # F5-P1: empty 递增 + failures 重置需同临界区（避免 failures 未重置时 empty 计数已递增）
            with _SINA_STATE_LOCK:
                _SINA_CONSECUTIVE_EMPTY["concept"] += 1
                _SINA_CONSECUTIVE_FAILURES["concept"] = 0
                count = _SINA_CONSECUTIVE_EMPTY["concept"]
            if count >= _SINA_EMPTY_THRESHOLD:
                logger.warning(
                    "[News] Concept boards data empty %d consecutive times. Data source may be degraded.",
                    count,
                )
            return []

        # F5-P1: 成功路径，两个计数器重置需同临界区
        with _SINA_STATE_LOCK:
            _SINA_CONSECUTIVE_EMPTY["concept"] = 0
            _SINA_CONSECUTIVE_FAILURES["concept"] = 0

        # 涨跌幅降序取 top-N（与既有 pandas sort_values(ascending=False) 语义一致）
        rows.sort(key=lambda item: item[1], reverse=True)

        results = []
        for name, change_val in rows[: limit if limit is not None else len(rows)]:
            change_str = f"{change_val:.2f}%"

            # Color: red=up, green=down, gray=flat
            if change_val > 0:
                color = "red"
            elif change_val < 0:
                color = "green"
            else:
                color = "grey"

            results.append({"name": name, "change": change_str, "color": color})

        return results
