"""NewsDocumentScoringService 单测（D5-03：个股公告/新闻异步打分与回填）。

覆盖：按唯一身份去重、成功回填四列 + 通知刷新、条目级非有限值不写、整体不可用
保持 NULL 且可重试（冷却）、取消传播（R2）、未启用不派生任务。
"""

from __future__ import annotations

import asyncio
import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.news_document_scoring_service import NewsDocumentScoringService

pytestmark = pytest.mark.unit


def _doc(doc_id: int, *, ts_code: str = "000001.SZ", content_hash: str | None = None) -> dict:
    return {
        "id": doc_id,
        "ts_code": ts_code,
        "source_kind": "announcement",
        "title": "公告标题",
        "content": "公告正文",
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
