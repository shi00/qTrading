"""个股公告/新闻异步情绪打分与回填（D5-03）。

背景：``NewsInsightService`` 实时抓取的巨潮公告（``announcement``）与新浪个股新闻
（``news``）经 ``MarketDao.save_market_news_batch`` 落库后，``sentiment_score`` /
``sentiment_conf`` 为空——既不调用 ``NewsSentimentScorer`` 也不投递后台打分队列。
``NewsSentimentIndexService`` 聚合时按 R21 过滤非有限分数的行，导致有大量公告/个股
新闻的股票情绪指数缺失或被零星快讯主导。

本服务补齐这条链路：

- **按文档唯一身份去重**：以 ``(content_hash, publish_time)``（market_news 唯一键）
  为身份键，同批次/在途重复提交被同步拦截；条目失效（无 id / 无可用文本）跳过。
- **异步**：``submit`` 只登记去重键并派生后台任务，不阻塞证据加载；同一时刻的重复
  调用（详情面板重复打开）不会重复打分。
- **可重试**：整体不可用（模型未就绪/未配置/超时/worker 错误）时不回填、释放去重键，
  下一次证据加载自然重试；并对「服务不可用」施加短冷却，避免每次打开详情都触发
  模型加载。条目级失败（NaN/Inf）保持 ``None``，不写任何分数。
- **回填**：复用 ``MarketDao.update_market_news_sentiment`` 按 ``id`` 批量更新四列，
  冲突语义为「新值非 None 才覆盖」，重复打分幂等。
- **刷新**：回填成功后通知订阅方（情绪指数 ViewModel），触发当前股票指数重算。
- **停机**：``stop_async`` 在异步 engine 释放前端到端排空（关机编排在 app 层注册，
  R1：utils/core 不得 import services）；引擎已释放时 ``EngineDisposedError`` 显式
  传播（R5），不得与普通失败一同吞没而静默丢失回填写入；``start`` 为会话级复位入口
  （进程内多会话共享单例，停机后须显式恢复提交准入）。

R21：模型未就绪或打分失败时必须保持分数 ``None``（数据库不写 0 / 中性），由情绪面板
如实呈现「有文档但未评分」的占比，禁止伪装成已覆盖。

分层：services → data（MarketDao）/ services（NewsSentimentScorer）合法依赖；仅展示
用途（ADR-0008）。
"""

from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
import typing

from data.persistence.daos.base_dao import EngineDisposedError
from services.news_sentiment_scorer import NewsSentimentScorer
from utils.config_handler import ConfigHandler
from utils.error_classifier import log_classified
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.singleton_registry import register_singleton

logger = logging.getLogger(__name__)

# N3-5 契约：打分器中文 label → market_news.sentiment 入库 code。
# 与 news_subscription_service._SENTIMENT_LABEL_TO_CODE / news_classifier._GGUF_LABEL_TO_CODE
# 同值，唯一事实源为 scorer head.npz 标签序（_LABELS_REQUIRED）。
_SENTIMENT_LABEL_TO_CODE: typing.Final[dict[str, str]] = {
    "利好": "Positive",
    "中性": "Neutral",
    "利空": "Negative",
}

# 单条打分文本上限（标题 + 正文；公告正文可能极长，避免经多进程队列搬运整篇）。
_SCORING_TEXT_MAX_LEN: typing.Final[int] = 2000

# 「服务整体不可用」冷却窗口：避免每次打开详情都触发模型加载重试。
_UNAVAILABLE_COOLDOWN_S: typing.Final[float] = 60.0

# stop_async 默认等待后台打分任务收敛的上限。
_DRAIN_TIMEOUT_S: typing.Final[float] = 3.0

# 回填批次大小（单条 UPDATE ... FROM (VALUES ...) 的行数上限）。
_BACKFILL_CHUNK_SIZE: typing.Final[int] = 200


def _finite_or_none(value: typing.Any) -> float | None:
    """有限数值 → float；None/bool/NaN/Inf/非数值 → None（R21：缺失不伪装）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _document_identity(doc: typing.Mapping[str, typing.Any]) -> str | None:
    """文档唯一身份键：``(content_hash, publish_time)``；退化为 ``id:<id>``。

    与 ``market_news`` 唯一键 ``(content_hash, publish_time)`` 等价；两者都缺失时
    无法去重也无法回填，返回 None 由调用方跳过。
    """
    content_hash = doc.get("content_hash")
    publish_time = doc.get("publish_time")
    if isinstance(content_hash, str) and content_hash and publish_time is not None:
        return f"{content_hash}|{publish_time}"
    doc_id = doc.get("id")
    return f"id:{doc_id}" if doc_id is not None else None


def _scoring_text(doc: typing.Mapping[str, typing.Any]) -> str:
    """构造打分文本（标题 + 正文），超长截断；两者皆空返回空串。"""
    title = doc.get("title") or ""
    content = doc.get("content") or ""
    text = f"{title}\n{content}".strip()
    return text[:_SCORING_TEXT_MAX_LEN]


@register_singleton
class NewsDocumentScoringService:
    """个股公告/新闻异步打分与回填（注册单例：跨调用点共享去重表与后台任务集合）。

    无长生命周期轮询：``submit`` 每次派生有限生命周期的后台任务，任务结束即释放
    去重键。单例只为跨 ``NewsInsightService`` 实例共享「在途去重」与「不可用冷却」。
    """

    _instance: NewsDocumentScoringService | None = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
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
            if inst is not None:
                inst._cancel_tasks_sync()
                inst._inflight.clear()
                inst._listeners.clear()
                inst._unavailable_until = 0.0
                inst._stopping = False

    @classmethod
    def _atexit_cleanup(cls):
        """进程退出兜底：取消未完成的后台打分任务（不等待，避免阻塞 atexit）。"""
        inst = cls._instance
        if inst is not None:
            inst._cancel_tasks_sync()

    def __init__(self, *, config_reader=None, scorer_factory=None, clock=None) -> None:
        # CON-01：double-checked locking（同注册单例范式）。
        if getattr(self, "_initialized", False):
            return
        with self._lock:
            if getattr(self, "_initialized", False):
                return
            self._config_reader = config_reader
            self._scorer_factory = scorer_factory
            self._clock = clock or time.monotonic
            self._inflight: set[str] = set()
            self._tasks: set[asyncio.Task] = set()
            self._listeners: set[typing.Callable[[frozenset[str]], typing.Any]] = set()
            self._unavailable_until: float = 0.0
            self._stopping = False
            self._initialized = True

    # ------------------------------------------------------------------ #
    # 订阅（情绪指数刷新）
    # ------------------------------------------------------------------ #
    def add_listener(self, callback: typing.Callable[[frozenset[str]], typing.Any] | None) -> None:
        """订阅「回填成功」事件：回调参数为本次成功回填涉及的 ts_code 集合。"""
        if callback is not None:
            self._listeners.add(callback)

    def remove_listener(self, callback: typing.Callable[[frozenset[str]], typing.Any] | None) -> None:
        """退订（幂等）。"""
        self._listeners.discard(callback)

    # ------------------------------------------------------------------ #
    # 提交准入 / 不可用冷却（共享状态统一经 self._lock 读写）
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        """恢复提交准入（会话级复位入口）。

        ``stop_async`` / ``_cancel_tasks_sync`` 置位 ``_stopping`` 以拒绝新任务；进程内
        多会话共享单例时（Flet Web 每会话都会跑一次启动流程），新会话必须显式调用本
        方法复位，否则公告打分链路永久静默跳过（R21：不得把「已停机」伪装成「无文档
        需要评分」）。订阅方（情绪指数 ViewModel）在各自惰性订阅点重新注册监听器。
        """
        with self._lock:
            self._stopping = False

    def _mark_unavailable(self) -> None:
        """进入「服务整体不可用」冷却窗口（避免每次证据加载都触发模型加载重试）。"""
        with self._lock:
            self._unavailable_until = self._clock() + _UNAVAILABLE_COOLDOWN_S

    def _clear_unavailable(self) -> None:
        """清除冷却（打分成功或停机复位）。"""
        with self._lock:
            self._unavailable_until = 0.0

    def _admission_open(self) -> bool:
        """提交准入判定：未停机且不在不可用冷却期。"""
        with self._lock:
            return not self._stopping and self._clock() >= self._unavailable_until

    # ------------------------------------------------------------------ #
    # 提交
    # ------------------------------------------------------------------ #
    def _is_enabled(self) -> bool:
        """打分开关（未启用时直接跳过，不派生任务；与 scorer 配置同源）。"""
        reader = self._config_reader
        try:
            if reader is not None:
                return bool(reader().get("enabled"))
            return bool(ConfigHandler.get_typed("news_sentiment_enabled", bool, False))
        except Exception as e:
            log_classified(logger, e, "config", "[NewsScoring] read enabled flag failed (%s): %s")
            return False

    async def submit(
        self,
        docs: list[dict],
        *,
        market_dao: typing.Any,
    ) -> int:
        """登记未评分文档并派生后台打分任务；返回本次新登记（去重后）的条数。

        非阻塞：仅做去重登记 + ``create_task``。同一 ``(content_hash, publish_time)``
        在途期间重复提交返回 0。整体不可用冷却期内直接跳过（可重试语义由调用方
        下一次证据加载提供）。
        """
        if not docs or market_dao is None:
            return 0
        if not self._is_enabled():
            return 0
        if not self._admission_open():
            logger.debug("[NewsScoring] service stopping or scorer cooldown active, skip submission.")
            return 0
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("[NewsScoring] no running loop, skip submission.")
            return 0

        batch: list[tuple[str, dict]] = []
        with self._lock:
            for doc in docs:
                key = _document_identity(doc)
                if key is None or key in self._inflight:
                    continue
                if doc.get("id") is None or not _scoring_text(doc):
                    continue
                self._inflight.add(key)
                batch.append((key, dict(doc)))
        if not batch:
            return 0

        task = loop.create_task(self._score_and_backfill(batch, market_dao))
        # 在途任务集合与 _inflight 共用一把锁：停机路径（stop_async）在同一把锁内取
        # 快照，避免「任务已派生但尚未登记」的窗口被停机漏掉。
        with self._lock:
            self._tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return len(batch)

    def _on_task_done(self, task: asyncio.Task) -> None:
        """后台任务收敛：移出在途集合，并把终态异常显式记录（不吞没）。

        任务自身的异常已在其协程内终止（如 ``EngineDisposedError`` 按 R5 传播至此），
        此处只做终态观测：不取回异常会让 asyncio 在 GC 时输出
        「Task exception was never retrieved」，关机期静默丢回填的原因不可见。
        """
        with self._lock:
            self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if isinstance(exc, EngineDisposedError):
            logger.warning("[NewsScoring] engine disposed; document scoring backfill aborted (shutdown in progress).")
        elif isinstance(exc, Exception):
            log_classified(logger, exc, "general", "[NewsScoring] background scoring task failed (%s): %s")

    # ------------------------------------------------------------------ #
    # 打分 + 回填
    # ------------------------------------------------------------------ #
    async def _resolve_scorer(self):
        """解析打分器；解析失败按「整体不可用」降级（冷却 + 保持未评分，R21）。"""
        try:
            if self._scorer_factory is not None:
                return await self._scorer_factory()
            return await NewsSentimentScorer.get_instance()
        except asyncio.CancelledError:
            raise  # R2：取消必须传播
        except Exception as e:
            # 解析失败若不留冷却，每次证据加载都会重复拉起模型加载并抛同一异常。
            self._mark_unavailable()
            log_classified(logger, e, "general", "[NewsScoring] scorer resolution failed (%s): %s")
            return None

    @log_async_operation(operation_name="news_document_scoring", threshold_ms=PerfThreshold.AI_INFERENCE)
    async def _score_and_backfill(self, batch: list[tuple[str, dict]], market_dao: typing.Any) -> None:
        """对一批文档打分并按 id 回填；失败保持分数 None 并释放去重键（可重试）。"""
        keys = [key for key, _doc in batch]
        try:
            scorer = await self._resolve_scorer()
            if scorer is None:
                # 解析失败：冷却已在 _resolve_scorer 设置，本轮保持未评分（R21）。
                logger.warning(
                    "[NewsScoring] scorer unresolved; %d document(s) keep unscored (retry later).",
                    len(batch),
                )
                return
            texts = [_scoring_text(doc) for _key, doc in batch]
            results = await scorer.score_texts(texts)
            if results is None:
                # 整体不可用：不写分数（R21），进入冷却让后续加载稍后重试。
                self._mark_unavailable()
                logger.warning(
                    "[NewsScoring] sentiment scorer unavailable; %d document(s) keep unscored (retry later).",
                    len(batch),
                )
                return

            model_tag = getattr(scorer, "model_tag", None)
            if len(results) != len(batch):
                # D07-02：打分结果条数与提交条数不符时，按位置 zip 会静默错位
                # 回填（把 A 的分数写到 B 的文档上，R21）。整批跳过回填，保持
                # 分数缺失并释放去重键，等待下次证据加载重试；不得部分回填。
                logger.warning(
                    "[NewsScoring] scorer returned %d result(s) for %d document(s); skipping backfill for this batch.",
                    len(results),
                    len(batch),
                )
                return

            updates: list[dict] = []
            scored_codes: set[str] = set()
            for (_key, doc), result in zip(batch, results, strict=True):
                if not isinstance(result, dict):
                    continue
                score = _finite_or_none(result.get("score"))
                conf = _finite_or_none(result.get("confidence"))
                if score is None or conf is None:
                    continue  # R21：条目级失败不写分数
                label = result.get("label")
                updates.append(
                    {
                        "id": doc.get("id"),
                        "sentiment": _SENTIMENT_LABEL_TO_CODE.get(label) if isinstance(label, str) else None,
                        "sentiment_score": score,
                        "sentiment_conf": conf,
                        "sentiment_model": model_tag,
                    }
                )
                code = doc.get("ts_code")
                if isinstance(code, str) and code:
                    scored_codes.add(code)

            if not updates:
                logger.debug("[NewsScoring] no finite score in batch of %d; nothing backfilled.", len(batch))
                return

            written = await self._backfill(market_dao, updates)
            self._clear_unavailable()
            logger.info(
                "[NewsScoring] backfilled sentiment for %d/%d document(s) (model=%s).",
                written,
                len(batch),
                model_tag or "unknown",
            )
            if written > 0 and scored_codes:
                await self._notify(frozenset(scored_codes))
        except asyncio.CancelledError:
            raise  # R2：取消必须传播
        except EngineDisposedError:
            # R5：引擎已释放必须显式传播，不得落入下方通用分支——否则关机时回填写库
            # 撞已 dispose 引擎会被当作普通失败记录后静默丢失。终态由 _on_task_done 记录。
            raise
        except Exception as e:
            log_classified(logger, e, "general", "[NewsScoring] scoring batch failed (%s): %s")
        finally:
            with self._lock:
                for key in keys:
                    self._inflight.discard(key)

    async def _backfill(self, market_dao: typing.Any, updates: list[dict]) -> int:
        """分批回填（单批一条 UPDATE），返回实际命中行数。"""
        total = 0
        for start in range(0, len(updates), _BACKFILL_CHUNK_SIZE):
            chunk = updates[start : start + _BACKFILL_CHUNK_SIZE]
            total += await market_dao.update_market_news_sentiment(chunk)
        return total

    async def _notify(self, ts_codes: frozenset[str]) -> None:
        """通知订阅方刷新（同步/异步回调均支持；回调失败不影响打分结果）。"""
        if not ts_codes:
            return
        for listener in list(self._listeners):
            try:
                result = listener(ts_codes)
                if asyncio.iscoroutine(result):
                    await result
            except asyncio.CancelledError:
                raise  # R2
            except Exception as e:
                log_classified(logger, e, "general", "[NewsScoring] listener failed (%s): %s")

    # ------------------------------------------------------------------ #
    # 停机
    # ------------------------------------------------------------------ #
    def _cancel_tasks_sync(self) -> None:
        """同步取消全部在途任务（单例重置 / atexit 兜底）。

        刻意不取 ``self._lock``：``_reset_singleton`` 已在持锁状态下调用本方法
        （``threading.Lock`` 不可重入，二次取锁即死锁）。
        """
        self._stopping = True
        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()

    async def stop_async(self, drain_timeout: float = _DRAIN_TIMEOUT_S) -> None:
        """停止：给在途打分任务一个有限排空窗口，再取消并等待退出。

        ``CancelledError`` 由外层取消时原样传播（R2）；任务自身被主动取消时合理吞没。
        停机后 ``_stopping`` 保持置位（关机期不得再接纳新任务），复用须显式 ``start()``。
        """
        with self._lock:
            self._stopping = True
            tasks = [task for task in self._tasks if not task.done()]
        # 锁内不得 await（threading.Lock 会阻塞事件循环线程），排空与取消都在锁外。
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=drain_timeout)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=drain_timeout)
        with self._lock:
            self._tasks.clear()
            self._inflight.clear()
            self._listeners.clear()
            self._unavailable_until = 0.0
        logger.info("[NewsScoring] stopped background document scoring.")
