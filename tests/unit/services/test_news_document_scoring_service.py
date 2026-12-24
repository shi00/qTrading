"""NewsDocumentScoringService 单测（D5-03：个股公告/新闻异步打分与回填）。

覆盖：按唯一身份去重、成功回填四列 + 通知刷新、条目级非有限值不写、整体不可用
保持 NULL 且可重试（冷却）、取消传播（R2）、未启用不派生任务；另含单例双检锁并发
分支、停机排空/兜底取消、无运行循环与空输入等防御分支、回填结果无 ts_code /
零命中时跳过通知、监听器异步与取消传播。
D07-08 增补：EngineDisposedError 显式传播（R5）与终态观测、打分器解析失败冷却、
停机后 start() 复位提交准入。
"""

from __future__ import annotations

import asyncio
import datetime
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from data.persistence.daos.base_dao import EngineDisposedError
from services.news_document_scoring_service import (
    NewsDocumentScoringService,
    _document_identity,
    _finite_or_none,
)
from services.news_sentiment_scorer import NewsSentimentScorer
from utils.config_handler import ConfigHandler

pytestmark = pytest.mark.unit


def _doc(
    doc_id: int,
    *,
    ts_code: str = "000001.SZ",
    content_hash: str | None = None,
    title: str = "公告标题",
    content: str = "公告正文",
) -> dict:
    return {
        "id": doc_id,
        "ts_code": ts_code,
        "source_kind": "announcement",
        "title": title,
        "content": content,
        "publish_time": datetime.datetime(2026, 9, 10, 8, 0, 0),
        "content_hash": content_hash if content_hash is not None else f"h{doc_id}",
    }


class _FakeScorer:
    def __init__(self, results):
        self.results = results
        self.calls: list[list[str]] = []
        self.model_tag = "finbert-test"

    async def score_texts(self, texts):
        self.calls.append(list(texts))
        return self.results


def _factory(scorer):
    async def _make():
        return scorer

    return _make


def _make_service(*, enabled: bool = True, scorer=None, clock=None):
    return NewsDocumentScoringService(
        config_reader=lambda: {"enabled": enabled},
        scorer_factory=_factory(scorer),
        clock=clock,
    )


async def _drain(svc: NewsDocumentScoringService) -> None:
    tasks = list(svc._tasks)
    if tasks:
        await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_scores_backfills_and_notifies_listener():
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=2)
    scorer = _FakeScorer(
        [
            {"label": "利好", "score": 0.8, "confidence": 0.9},
            None,  # 条目级失败 → 不写分数（R21）
        ]
    )
    svc = _make_service(scorer=scorer)
    events: list[set[str]] = []
    svc.add_listener(lambda codes: events.append(set(codes)))

    submitted = await svc.submit([_doc(1), _doc(2)], market_dao=dao)
    assert submitted == 2
    await _drain(svc)

    dao.update_market_news_sentiment.assert_awaited_once()
    updates = dao.update_market_news_sentiment.await_args.args[0]
    assert len(updates) == 1
    assert updates[0] == {
        "id": 1,
        "sentiment": "Positive",
        "sentiment_score": pytest.approx(0.8),
        "sentiment_conf": pytest.approx(0.9),
        "sentiment_model": "finbert-test",
    }
    assert events == [{"000001.SZ"}]
    assert svc._inflight == set()  # 去重键在任务结束后释放


@pytest.mark.asyncio
async def test_duplicate_identity_in_flight_deduped():
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    scorer = _FakeScorer([{"label": "中性", "score": 0.0, "confidence": 0.5}])
    svc = _make_service(scorer=scorer)

    assert await svc.submit([_doc(1)], market_dao=dao) == 1
    # 任务尚未运行，同一身份在途 → 拦截
    assert await svc.submit([_doc(1)], market_dao=dao) == 0
    await _drain(svc)
    # 去重后仅打分一次，且文本为「标题 + 正文」（验证内容而非仅次数）
    assert scorer.calls == [["公告标题\n公告正文"]]
    dao.update_market_news_sentiment.assert_awaited_once()


@pytest.mark.asyncio
async def test_unavailable_keeps_unscored_and_allows_retry_after_cooldown():
    now = [100.0]
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    scorer = _FakeScorer(None)  # 整体不可用 → None
    svc = _make_service(scorer=scorer, clock=lambda: now[0])

    assert await svc.submit([_doc(1)], market_dao=dao) == 1
    await _drain(svc)
    dao.update_market_news_sentiment.assert_not_awaited()  # 模型未就绪不写分数
    assert svc._inflight == set()

    # 冷却期内不重复触发模型加载
    assert await svc.submit([_doc(1)], market_dao=dao) == 0
    # 冷却结束后下一次证据加载可重试
    now[0] += 61.0
    assert await svc.submit([_doc(1)], market_dao=dao) == 1
    await _drain(svc)


@pytest.mark.asyncio
async def test_non_finite_result_not_backfilled():
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    scorer = _FakeScorer([{"label": "中性", "score": float("nan"), "confidence": 0.5}])
    svc = _make_service(scorer=scorer)
    events: list[set[str]] = []
    svc.add_listener(lambda codes: events.append(set(codes)))

    assert await svc.submit([_doc(1)], market_dao=dao) == 1
    await _drain(svc)
    dao.update_market_news_sentiment.assert_not_awaited()
    assert events == []


@pytest.mark.asyncio
async def test_result_count_mismatch_skips_whole_batch():
    """D07-02：结果条数与提交条数不符 → 整批跳过回填（按位置 zip 会静默把 A 的
    分数写到 B 的文档上，R21），去重键释放以便下次证据加载重试。"""
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    scorer = _FakeScorer([{"label": "利好", "score": 0.8, "confidence": 0.9}])  # 1 条结果 / 2 篇文档
    svc = _make_service(scorer=scorer)
    events: list[set[str]] = []
    svc.add_listener(lambda codes: events.append(set(codes)))

    assert await svc.submit([_doc(1), _doc(2)], market_dao=dao) == 2
    await _drain(svc)

    dao.update_market_news_sentiment.assert_not_awaited()  # 不得部分/错位回填
    assert events == []
    assert svc._inflight == set()  # 可重试：去重键已释放


@pytest.mark.asyncio
async def test_disabled_does_not_spawn_task():
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    svc = _make_service(enabled=False, scorer=_FakeScorer([]))
    assert await svc.submit([_doc(1)], market_dao=dao) == 0
    assert svc._tasks == set()


@pytest.mark.asyncio
async def test_cancellation_propagates():
    """R2：取消必须传播，不得被兜底 except Exception 吞没。"""

    class _CancellingScorer:
        model_tag = None

        async def score_texts(self, texts):
            raise asyncio.CancelledError()

    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=0)
    svc = _make_service(scorer=_CancellingScorer())

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await svc._score_and_backfill([("h1|t", _doc(1))], dao)
    assert isinstance(exc_info.value, asyncio.CancelledError)  # 取消原样传播（R2）
    assert dao.update_market_news_sentiment.await_count == 0  # 取消后不得回填
    assert svc._inflight == set()  # 取消亦释放去重键


@pytest.mark.asyncio
async def test_listener_failure_does_not_break_backfill():
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    scorer = _FakeScorer([{"label": "利好", "score": 0.5, "confidence": 0.6}])
    svc = _make_service(scorer=scorer)

    def _boom(_codes):
        raise RuntimeError("listener down")

    svc.add_listener(_boom)
    assert await svc.submit([_doc(1)], market_dao=dao) == 1
    await _drain(svc)
    dao.update_market_news_sentiment.assert_awaited_once()


# --------------------------------------------------------------------------- #
# 纯函数与单例生命周期
# --------------------------------------------------------------------------- #
def test_finite_or_none_maps_invalid_values_to_none():
    """R21：None/bool/非数值/NaN/Inf 一律视为缺失（None），不得伪造成合法分数。"""
    assert _finite_or_none(None) is None
    assert _finite_or_none(True) is None
    assert _finite_or_none("not-a-number") is None
    assert _finite_or_none(float("nan")) is None
    assert _finite_or_none(float("inf")) is None
    assert _finite_or_none(0.25) == pytest.approx(0.25)


def test_document_identity_falls_back_to_id_and_returns_none():
    """唯一身份键：content_hash + publish_time 不完整时退化为 id:<id>；皆缺返回 None。"""
    assert _document_identity({"content_hash": "h", "publish_time": None, "id": 7}) == "id:7"
    assert _document_identity({"content_hash": "", "id": 8}) == "id:8"
    assert _document_identity({"id": 9}) == "id:9"
    assert _document_identity({}) is None


def test_second_construction_returns_initialized_singleton():
    """单例已初始化时二次构造直接返回原实例（113->118），且不得覆盖既有配置。"""
    reader = lambda: {"enabled": True}  # noqa: E731
    first = NewsDocumentScoringService(config_reader=reader, scorer_factory=_factory(_FakeScorer([])))
    second = NewsDocumentScoringService(config_reader=lambda: {"enabled": False})
    assert second is first
    assert NewsDocumentScoringService()._config_reader is reader


def test_new_returns_instance_created_concurrently(monkeypatch):
    """双检锁内层发现并发构造者已建实例时，返回该实例（115->118）。"""
    sentinel = NewsDocumentScoringService(config_reader=lambda: {"enabled": True})
    NewsDocumentScoringService._instance = None

    class _RacingLock:
        def __enter__(self):
            NewsDocumentScoringService._instance = sentinel
            return self

        def __exit__(self, *exc_info):
            return False

    monkeypatch.setattr(NewsDocumentScoringService, "_lock", _RacingLock())
    assert NewsDocumentScoringService() is sentinel


def test_init_skips_when_concurrently_initialized(monkeypatch):
    """双检锁内层发现并发初始化者已初始化时，不得再次覆盖配置（144->145）。"""
    inst = object.__new__(NewsDocumentScoringService)

    class _InitRacingLock:
        def __enter__(self):
            inst._initialized = True
            return self

        def __exit__(self, *exc_info):
            return False

    monkeypatch.setattr(NewsDocumentScoringService, "_lock", _InitRacingLock())
    NewsDocumentScoringService.__init__(inst)
    assert getattr(inst, "_config_reader", "missing") == "missing"
    assert getattr(inst, "_tasks", "missing") == "missing"


def test_add_and_remove_listener_handles_none_and_is_idempotent():
    """None 回调被忽略（161->exit），退订幂等且可重复（166）。"""
    svc = _make_service(scorer=_FakeScorer([]))
    svc.add_listener(None)
    assert svc._listeners == set()

    calls: list[set[str]] = []

    def _cb(codes):
        calls.append(set(codes))

    svc.add_listener(_cb)
    svc.add_listener(_cb)
    assert svc._listeners == {_cb}
    svc.remove_listener(_cb)
    svc.remove_listener(_cb)
    svc.remove_listener(None)
    assert svc._listeners == set()
    assert calls == []


# --------------------------------------------------------------------------- #
# 提交前置条件
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_enabled_flag_falls_back_to_config_and_fails_closed(monkeypatch):
    """无 config_reader 时读 ConfigHandler（177）；读取异常时按关闭处理（178-180）。"""
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    scorer = _FakeScorer([{"label": "利好", "score": 0.5, "confidence": 0.6}])
    svc = NewsDocumentScoringService(scorer_factory=_factory(scorer))

    monkeypatch.setattr(ConfigHandler, "get_typed", lambda *args, **kwargs: True)
    assert await svc.submit([_doc(1)], market_dao=dao) == 1
    await _drain(svc)
    dao.update_market_news_sentiment.assert_awaited_once()

    def _raise(*args, **kwargs):
        raise RuntimeError("config unreadable")

    monkeypatch.setattr(ConfigHandler, "get_typed", _raise)
    assert await svc.submit([_doc(2)], market_dao=dao) == 0
    assert svc._tasks == set()
    assert dao.update_market_news_sentiment.await_count == 1  # 配置不可读不得派生任务


@pytest.mark.asyncio
async def test_submit_ignores_empty_docs_none_dao_and_stopping():
    """空输入 / 无 DAO（195）与停机态（197）均不登记、不派生任务。"""
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    svc = _make_service(scorer=_FakeScorer([]))

    assert await svc.submit([], market_dao=dao) == 0
    assert await svc.submit([_doc(1)], market_dao=None) == 0
    svc._stopping = True
    assert await svc.submit([_doc(1)], market_dao=dao) == 0
    assert svc._tasks == set()
    assert svc._inflight == set()


@pytest.mark.asyncio
async def test_submit_without_running_loop_returns_zero():
    """无运行事件循环时安全跳过（205-207），不登记去重键。"""
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    svc = _make_service(scorer=_FakeScorer([]))

    original = asyncio.get_running_loop

    def _no_loop():
        raise RuntimeError("no running loop")

    asyncio.get_running_loop = _no_loop
    try:
        assert await svc.submit([_doc(1)], market_dao=dao) == 0
    finally:
        asyncio.get_running_loop = original
    assert svc._tasks == set()
    assert svc._inflight == set()


@pytest.mark.asyncio
async def test_submit_skips_docs_without_id_or_text():
    """无 id 或标题正文皆空的条目跳过（216），有效条目照常打分回填。"""
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    scorer = _FakeScorer([{"label": "利好", "score": 0.8, "confidence": 0.9}])
    svc = _make_service(scorer=scorer)

    no_id = _doc(5)
    no_id.pop("id")
    empty_text = _doc(6, title="", content="")
    valid = _doc(7)

    assert await svc.submit([no_id, empty_text, valid], market_dao=dao) == 1
    await _drain(svc)
    assert scorer.calls == [["公告标题\n公告正文"]]
    assert svc._inflight == set()


# --------------------------------------------------------------------------- #
# 打分器解析与回填边界
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_resolve_scorer_uses_default_singleton(monkeypatch):
    """未注入 scorer_factory 时回落到 NewsSentimentScorer 单例（233）。"""
    scorer = _FakeScorer([{"label": "利好", "score": 0.7, "confidence": 0.8}])
    monkeypatch.setattr(NewsSentimentScorer, "get_instance", AsyncMock(return_value=scorer))
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    svc = NewsDocumentScoringService(config_reader=lambda: {"enabled": True})

    assert await svc.submit([_doc(1)], market_dao=dao) == 1
    await _drain(svc)
    NewsSentimentScorer.get_instance.assert_awaited_once()
    dao.update_market_news_sentiment.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_ts_code_skips_notification():
    """回填命中但无可用 ts_code 时不通知订阅方（273->255、288->295）。"""
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    scorer = _FakeScorer([{"label": "利好", "score": 0.8, "confidence": 0.9}])
    svc = _make_service(scorer=scorer)
    events: list[set[str]] = []
    svc.add_listener(lambda codes: events.append(set(codes)))

    assert await svc.submit([_doc(1, ts_code="")], market_dao=dao) == 1
    await _drain(svc)
    dao.update_market_news_sentiment.assert_awaited_once()
    assert events == []


@pytest.mark.asyncio
async def test_zero_written_rows_skips_notification():
    """回填命中 0 行时不触发通知（288->295）。"""
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=0)
    scorer = _FakeScorer([{"label": "利好", "score": 0.8, "confidence": 0.9}])
    svc = _make_service(scorer=scorer)
    events: list[set[str]] = []
    svc.add_listener(lambda codes: events.append(set(codes)))

    assert await svc.submit([_doc(1)], market_dao=dao) == 1
    await _drain(svc)
    dao.update_market_news_sentiment.assert_awaited_once()
    assert events == []


@pytest.mark.asyncio
async def test_scorer_exception_releases_inflight_and_keeps_none():
    """打分异常被分类记录（292-293），不写分数且释放去重键（可重试）。"""

    class _ExplodingScorer:
        model_tag = None

        async def score_texts(self, texts):
            raise RuntimeError("model crashed")

    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    svc = _make_service(scorer=_ExplodingScorer())
    svc._inflight.add("h1|t")

    await svc._score_and_backfill([("h1|t", _doc(1))], dao)
    dao.update_market_news_sentiment.assert_not_awaited()
    assert svc._inflight == set()


# --------------------------------------------------------------------------- #
# 通知订阅
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_notify_noop_for_empty_codes_and_supports_async_listener():
    """空 ts_code 集合直接返回（310）；协程监听器被 await（315）。"""
    svc = _make_service(scorer=_FakeScorer([]))
    events: list[set[str]] = []

    async def _async_listener(codes):
        events.append(set(codes))

    svc.add_listener(_async_listener)
    await svc._notify(frozenset())
    assert events == []
    await svc._notify(frozenset({"000001.SZ"}))
    assert events == [{"000001.SZ"}]


@pytest.mark.asyncio
async def test_notify_propagates_listener_cancellation():
    """R2：监听器抛 CancelledError 必须原样传播（317），不得被包装或吞没。"""
    svc = _make_service(scorer=_FakeScorer([]))
    raised = asyncio.CancelledError("listener cancelled")

    def _cancel(_codes):
        raise raised

    svc.add_listener(_cancel)
    with pytest.raises(asyncio.CancelledError) as exc_info:
        await svc._notify(frozenset({"000001.SZ"}))
    assert exc_info.value is raised


# --------------------------------------------------------------------------- #
# 停机与兜底取消
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_cancel_tasks_sync_cancels_pending_and_keeps_done():
    """同步取消在途任务（328-329），已完成任务不再 cancel，任务集合清空。"""
    svc = _make_service(scorer=_FakeScorer([]))
    done_task = asyncio.create_task(asyncio.sleep(0))
    await done_task
    pending_task = asyncio.create_task(asyncio.sleep(60))
    svc._tasks.update({done_task, pending_task})

    svc._cancel_tasks_sync()
    assert svc._stopping is True
    assert svc._tasks == set()
    assert done_task.cancelled() is False
    with pytest.raises(asyncio.CancelledError) as exc_info:
        await pending_task
    assert isinstance(exc_info.value, asyncio.CancelledError)
    assert pending_task.cancelled() is True


@pytest.mark.asyncio
async def test_atexit_cleanup_cancels_instance_tasks():
    """atexit 兜底：无实例时安全空转（135），有实例时取消在途任务（136-137）。"""
    NewsDocumentScoringService._atexit_cleanup()
    svc = _make_service(scorer=_FakeScorer([]))
    task = asyncio.create_task(asyncio.sleep(60))
    svc._tasks.add(task)

    NewsDocumentScoringService._atexit_cleanup()
    assert svc._tasks == set()
    with pytest.raises(asyncio.CancelledError) as exc_info:
        await task
    assert isinstance(exc_info.value, asyncio.CancelledError)
    assert task.cancelled() is True


@pytest.mark.asyncio
async def test_stop_async_waits_for_task_completing_within_drain_window():
    """排空窗口内任务自然完成时不取消（343->345）。"""
    svc = _make_service(scorer=_FakeScorer([]))
    task = asyncio.create_task(asyncio.sleep(0))
    svc._tasks.add(task)

    await svc.stop_async(drain_timeout=5.0)
    assert task.done() is True
    assert task.cancelled() is False
    assert svc._tasks == set()


@pytest.mark.asyncio
async def test_stop_async_drains_then_cancels_pending_and_resets_state():
    """stop_async 无任务直接清理（337-349）；有任务则超时后取消并等待收敛（340-345）。"""
    svc = _make_service(scorer=_FakeScorer([]))

    await svc.stop_async()
    assert svc._stopping is True
    assert svc._tasks == set()

    def _cb(_codes):
        return None

    svc._listeners.add(_cb)
    svc._inflight.add("h1|t")
    svc._unavailable_until = 5.0
    done_task = asyncio.create_task(asyncio.sleep(0))
    await done_task
    pending_task = asyncio.create_task(asyncio.sleep(60))
    svc._tasks.update({done_task, pending_task})

    await svc.stop_async(drain_timeout=0.01)
    assert pending_task.cancelled() is True
    assert svc._tasks == set()
    assert svc._inflight == set()
    assert svc._listeners == set()
    assert svc._unavailable_until == 0.0


# --------------------------------------------------------------------------- #
# D07-08：引擎释放传播（R5）、解析失败冷却、停机复位
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_engine_disposed_propagates_instead_of_being_swallowed():
    """R5：回填写库撞已释放引擎必须传播 EngineDisposedError，不得落入通用失败分支。"""
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(side_effect=EngineDisposedError("engine disposed"))
    svc = _make_service(scorer=_FakeScorer([{"label": "利好", "score": 0.8, "confidence": 0.9}]))
    svc._inflight.add("h1|t")

    with pytest.raises(EngineDisposedError) as exc_info:
        await svc._score_and_backfill([("h1|t", _doc(1))], dao)
    assert "engine disposed" in str(exc_info.value)
    assert svc._inflight == set()  # 去重键仍在 finally 释放（可重试）


@pytest.mark.asyncio
async def test_background_task_engine_disposed_terminal_state_logged(caplog):
    """后台任务终态异常被显式观测（不留 asyncio「never retrieved」静默丢失）。"""
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(side_effect=EngineDisposedError("engine disposed"))
    svc = _make_service(scorer=_FakeScorer([{"label": "利好", "score": 0.8, "confidence": 0.9}]))

    with caplog.at_level(logging.WARNING, logger="services.news_document_scoring_service"):
        assert await svc.submit([_doc(1)], market_dao=dao) == 1
        tasks = list(svc._tasks)
        await asyncio.wait(tasks)
        await asyncio.sleep(0)  # 让 done callback 落位

    assert tasks and isinstance(tasks[0].exception(), EngineDisposedError)
    assert svc._tasks == set()
    assert any("engine disposed" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_scorer_resolution_failure_sets_cooldown_and_recovers():
    """解析失败按整体不可用处理：进入冷却，冷却结束可重试（R21 保持未评分）。"""
    now = [10.0]
    calls: list[int] = []

    async def _failing_factory():
        calls.append(1)
        raise RuntimeError("model spawn failed")

    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    svc = NewsDocumentScoringService(
        config_reader=lambda: {"enabled": True},
        scorer_factory=_failing_factory,
        clock=lambda: now[0],
    )

    assert await svc.submit([_doc(1)], market_dao=dao) == 1
    await _drain(svc)
    dao.update_market_news_sentiment.assert_not_awaited()
    assert svc._inflight == set()
    assert len(calls) == 1

    # 冷却期内不重复触发模型加载（否则每次证据加载都打爆一次 spawn）
    assert await svc.submit([_doc(2)], market_dao=dao) == 0
    assert len(calls) == 1

    now[0] += 61.0
    assert await svc.submit([_doc(2)], market_dao=dao) == 1
    await _drain(svc)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_start_resumes_admission_after_stop():
    """停机后显式 start() 复位提交准入（多会话共享单例不得永久锁死）。"""
    dao = MagicMock()
    dao.update_market_news_sentiment = AsyncMock(return_value=1)
    svc = _make_service(scorer=_FakeScorer([{"label": "利好", "score": 0.8, "confidence": 0.9}]))

    await svc.stop_async(drain_timeout=0.01)
    assert svc._stopping is True
    assert await svc.submit([_doc(1)], market_dao=dao) == 0

    svc.start()
    assert svc._stopping is False
    assert await svc.submit([_doc(1)], market_dao=dao) == 1
    await _drain(svc)
    dao.update_market_news_sentiment.assert_awaited_once()


def test_reset_singleton_clears_stopping_state():
    """R7：单例重置后停机标志一并清除，不留跨测试/跨会话的准入污染。"""
    svc = _make_service(scorer=_FakeScorer([]))
    svc._cancel_tasks_sync()
    assert svc._stopping is True

    NewsDocumentScoringService._reset_singleton()
    assert svc._stopping is False


@pytest.mark.asyncio
async def test_on_task_done_handles_cancelled_and_generic_failure():
    """终态观测：已取消任务不记异常；通用失败分类记录后仍移出在途集合。"""
    svc = _make_service(scorer=_FakeScorer([]))

    cancelled = asyncio.create_task(asyncio.sleep(60))
    svc._tasks.add(cancelled)
    cancelled.cancel()
    await asyncio.wait([cancelled])
    svc._on_task_done(cancelled)  # 已取消：直接返回，不取回异常
    assert svc._tasks == set()

    async def _boom():
        raise RuntimeError("background boom")

    failed = asyncio.create_task(_boom())
    svc._tasks.add(failed)
    await asyncio.wait([failed])
    svc._on_task_done(failed)  # 通用失败：分类记录，不重复抛出
    assert svc._tasks == set()
    assert isinstance(failed.exception(), RuntimeError)
