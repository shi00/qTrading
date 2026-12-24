# pyright: reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import math
import multiprocessing
import queue
import threading
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from core.model_management_types import AttemptContext, ResolvedConnection
from services.news_sentiment_scorer import (
    _DEFAULT_MAX_LENGTH,
    _DEFAULT_N_CTX,
    _DEFAULT_N_THREADS,
    _DEFAULT_TIMEOUT_S,
    _EMBEDDING_DIM,
    _LABELS_REQUIRED,
    _NUM_CLASSES,
    _SCORE_CHUNK_SIZE,
    _SENTINEL,
    NewsSentimentScorer,
    _chunked,
    _EnsureAttempt,
    _scoring_worker,
    _validate_score_request,
    apply_head_and_score,
    load_head_npz,
    softmax,
)
from utils.thread_pool import TaskType

pytestmark = pytest.mark.unit

# Save real class references before any patching replaces them on the multiprocessing module
_RealProcess = multiprocessing.Process
_RealQueue = multiprocessing.Queue


# --------------------------------------------------------------------------- #
# 辅助构造
# --------------------------------------------------------------------------- #
def _config(enabled: bool = True, **overrides) -> dict:
    cfg = {
        "enabled": enabled,
        "model_path": "model.gguf",
        "head_path": "head.npz",
        "tokenizer_path": "tokenizer.json",
        "n_threads": 6,
        "max_length": 128,
        "timeout_s": 0.5,
    }
    cfg.update(overrides)
    return cfg


def _head(mode: str = "bert") -> dict:
    """构造合法 head dict（与 load_head_npz 返回结构一致）。"""
    rng = np.random.default_rng(7)
    cw = rng.standard_normal((3, _EMBEDDING_DIM)).astype(np.float32)
    cb = np.zeros(3, dtype=np.float32)
    head: dict = {"mode": mode, "labels": _LABELS_REQUIRED, "cw": cw, "cb": cb, "pre": None}
    if mode == "bert":
        pw = rng.standard_normal((_EMBEDDING_DIM, _EMBEDDING_DIM)).astype(np.float32)
        pb = np.zeros(_EMBEDDING_DIM, dtype=np.float32)
        head["pre"] = (pw, pb)
    return head


def _make_mgr(config: dict | None = None) -> NewsSentimentScorer:
    mgr = NewsSentimentScorer()
    mgr._config_reader = lambda: config if config is not None else _config()
    return mgr


def _write_npz(path, mode: str, *, cw_shape=(3, _EMBEDDING_DIM), labels=_LABELS_REQUIRED, nan=False) -> str:
    rng = np.random.default_rng(3)
    payload: dict = {
        "mode": np.array(mode),
        "labels": np.array(labels),
        "cw": rng.standard_normal(cw_shape).astype(np.float32),
        "cb": np.zeros(cw_shape[0], dtype=np.float32),
    }
    if nan:
        payload["cw"][0, 0] = np.nan
    if mode == "bert":
        payload["pw"] = rng.standard_normal((_EMBEDDING_DIM, _EMBEDDING_DIM)).astype(np.float32)
        payload["pb"] = np.zeros(_EMBEDDING_DIM, dtype=np.float32)
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savez(path, **payload)
    return str(path)


# --------------------------------------------------------------------------- #
# 纯函数
# --------------------------------------------------------------------------- #
class TestSoftmax:
    def test_rows_sum_to_one(self):
        probs = softmax(np.array([[1.0, 2.0, 3.0], [-5.0, 0.0, 5.0]], dtype=np.float32))
        assert np.allclose(probs.sum(axis=1), 1.0)

    def test_numerical_stability_large_logits(self):
        probs = softmax(np.array([[1000.0, 1001.0, 1002.0]], dtype=np.float32))
        assert np.all(np.isfinite(probs))
        assert probs[0].argmax() == 2


class TestLoadHeadNpz:
    def test_linear_mode_roundtrip(self, tmp_path):
        path = _write_npz(tmp_path / "head.npz", "linear")
        head = load_head_npz(path)
        assert head["mode"] == "linear"
        assert head["pre"] is None
        assert head["labels"] == _LABELS_REQUIRED
        assert head["cw"].shape == (3, _EMBEDDING_DIM)

    def test_bert_mode_roundtrip(self, tmp_path):
        path = _write_npz(tmp_path / "head.npz", "bert")
        head = load_head_npz(path)
        assert head["mode"] == "bert"
        assert head["pre"] is not None
        assert head["pre"][0].shape == (_EMBEDDING_DIM, _EMBEDDING_DIM)

    def test_invalid_mode_rejected(self, tmp_path):
        path = _write_npz(tmp_path / "head.npz", "rank")
        with pytest.raises(ValueError, match="mode"):
            load_head_npz(path)

    def test_bad_cw_shape_rejected(self, tmp_path):
        path = _write_npz(tmp_path / "head.npz", "linear", cw_shape=(3, 128))
        with pytest.raises(ValueError, match="形状不符"):
            load_head_npz(path)

    def test_wrong_labels_order_rejected(self, tmp_path):
        # 标签顺序漂移会翻转 score 符号，必须拒绝
        path = _write_npz(tmp_path / "head.npz", "linear", labels=("利好", "中性", "利空"))
        with pytest.raises(ValueError, match="labels"):
            load_head_npz(path)

    def test_short_labels_rejected(self, tmp_path):
        path = _write_npz(tmp_path / "head.npz", "linear", labels=("利空", "中性"))
        with pytest.raises(ValueError, match="labels"):
            load_head_npz(path)

    def test_nan_weights_rejected(self, tmp_path):
        path = _write_npz(tmp_path / "head.npz", "linear", nan=True)
        with pytest.raises(ValueError, match="非有限"):
            load_head_npz(path)

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(OSError) as exc_info:
            load_head_npz(str(tmp_path / "missing.npz"))
        assert "missing.npz" in str(exc_info.value)

    def test_npz_without_pickle_payload(self, tmp_path):
        # allow_pickle=False：普通数组 npz 正常加载；pickle 载体被拒绝由 numpy 保证
        path = _write_npz(tmp_path / "head.npz", "linear")
        assert load_head_npz(path)["cb"].shape == (3,)


class TestApplyHeadAndScore:
    def test_linear_numeric(self):
        rng = np.random.default_rng(42)
        feats = rng.standard_normal((4, _EMBEDDING_DIM)).astype(np.float32)
        cw = rng.standard_normal((3, _EMBEDDING_DIM)).astype(np.float32)
        cb = rng.standard_normal(3).astype(np.float32)
        head = {"mode": "linear", "labels": _LABELS_REQUIRED, "cw": cw, "cb": cb, "pre": None}

        out = apply_head_and_score(feats, head)
        expected = softmax(feats @ cw.T + cb)
        assert len(out) == 4
        for i, row in enumerate(out):
            assert row is not None
            assert row["label"] == _LABELS_REQUIRED[int(np.argmax(expected[i]))]
            assert row["score"] == pytest.approx(float(expected[i][2] - expected[i][0]), rel=1e-5)
            assert row["confidence"] == pytest.approx(float(expected[i].max()), rel=1e-5)
            assert len(row["probs"]) == 3
            assert -1.0 <= row["score"] <= 1.0

    def test_bert_branch_applies_tanh_pre(self):
        rng = np.random.default_rng(42)
        feats = rng.standard_normal((3, _EMBEDDING_DIM)).astype(np.float32)
        pw = rng.standard_normal((_EMBEDDING_DIM, _EMBEDDING_DIM)).astype(np.float32)
        pb = rng.standard_normal(_EMBEDDING_DIM).astype(np.float32)
        cw = rng.standard_normal((3, _EMBEDDING_DIM)).astype(np.float32)
        cb = rng.standard_normal(3).astype(np.float32)
        head = {"mode": "bert", "labels": _LABELS_REQUIRED, "cw": cw, "cb": cb, "pre": (pw, pb)}

        out = apply_head_and_score(feats, head)
        expected = softmax(np.tanh(feats @ pw.T + pb) @ cw.T + cb)
        for i, row in enumerate(out):
            assert row is not None
            assert row["label"] == _LABELS_REQUIRED[int(np.argmax(expected[i]))]
            assert row["score"] == pytest.approx(float(expected[i][2] - expected[i][0]), rel=1e-5)

    def test_nan_feature_row_returns_none(self):
        # R21: 非有限特征 → None，不回填中性；正常行仍产出完整结构
        feats = np.zeros((3, _EMBEDDING_DIM), dtype=np.float32)
        feats[1] = np.nan
        head = _head("linear")
        out = apply_head_and_score(feats, head)
        assert out[1] is None
        for row in (out[0], out[2]):
            assert row is not None
            assert row["label"] in _LABELS_REQUIRED
            assert 0.0 <= row["confidence"] <= 1.0
            assert -1.0 <= row["score"] <= 1.0
            assert len(row["probs"]) == _NUM_CLASSES

    def test_inf_feature_row_returns_none(self):
        # Inf 特征 → softmax 产生 NaN 概率 → None（R21）
        feats = np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)
        feats[0, 0] = np.inf
        out = apply_head_and_score(feats, _head("linear"))
        assert out == [None]

    @pytest.mark.parametrize("non_finite", [np.inf, -np.inf])
    def test_bert_non_finite_feature_row_returns_none(self, non_finite):
        # M27-05/R21：tanh 会把 ±Inf 饱和为 ±1 并产出有限概率，仅检查最终
        # 概率会漏判——构造 pw 使该行修复前返回「合法」标签/置信度/score。
        pw = np.zeros((_EMBEDDING_DIM, _EMBEDDING_DIM), dtype=np.float32)
        pw[:, 0] = 1.0
        head = _head("bert")
        head["pre"] = (pw, np.zeros(_EMBEDDING_DIM, dtype=np.float32))
        feats = np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)
        feats[0, 0] = non_finite
        assert apply_head_and_score(feats, head) == [None]

    def test_bert_mixed_rows_keep_alignment(self):
        # 非有限行 → None，正常行照常打分；结果等长且顺序保持不变
        pw = np.zeros((_EMBEDDING_DIM, _EMBEDDING_DIM), dtype=np.float32)
        pw[:, 0] = 1.0
        head = _head("bert")
        head["pre"] = (pw, np.zeros(_EMBEDDING_DIM, dtype=np.float32))
        feats = np.zeros((4, _EMBEDDING_DIM), dtype=np.float32)
        feats[1, 0] = np.inf
        feats[2, 0] = np.nan
        feats[3, 0] = -np.inf

        out = apply_head_and_score(feats, head)
        assert len(out) == 4
        assert out[1] is None and out[2] is None and out[3] is None
        assert out[0] is not None
        assert out[0]["label"] in _LABELS_REQUIRED
        assert 0.0 <= out[0]["confidence"] <= 1.0

    def test_bert_finite_features_overflowing_pre_activation_still_scored(self):
        # 有限性判据只看原始特征：有限输入即使 matmul 溢出为 ±Inf（tanh 饱和）
        # 也不得误判为缺失（缺失仅由原始特征非有限决定，R21）
        head = _head("bert")
        head["pre"] = (
            np.ones((_EMBEDDING_DIM, _EMBEDDING_DIM), dtype=np.float32),
            np.zeros(_EMBEDDING_DIM, dtype=np.float32),
        )
        feats = np.full((1, _EMBEDDING_DIM), 1e38, dtype=np.float32)
        with np.errstate(over="ignore"):
            out = apply_head_and_score(feats, head)
        assert len(out) == 1
        assert out[0] is not None
        assert out[0]["label"] in _LABELS_REQUIRED
        assert 0.0 <= out[0]["confidence"] <= 1.0

    def test_empty_batch(self):
        out = apply_head_and_score(np.zeros((0, _EMBEDDING_DIM), dtype=np.float32), _head())
        assert out == []

    def test_bad_feature_shape_raises(self):
        with pytest.raises(ValueError, match="特征形状"):
            apply_head_and_score(np.zeros((2, 128), dtype=np.float32), _head())


class TestValidateScoreRequest:
    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            (("score", 0, ["a"]), True),
            (("score", 12345, ["a", "b"]), True),
            (("score", 1, []), True),
            (("chat", 1, ["a"]), False),
            (("score", "1", ["a"]), False),
            (("score", True, ["a"]), False),  # bool 是 int 子类，须拒绝
            (("score", 1, "a"), False),
            (("score", 1, ["a", 2]), False),
            (("score", 1), False),
            (("score", 1, ["a"], "extra"), False),
            ("not-a-tuple", False),
            (None, False),
        ],
    )
    def test_protocol(self, payload, expected):
        assert _validate_score_request(payload) is expected


class TestChunked:
    def test_empty(self):
        assert _chunked([], 32) == []

    def test_exact_split(self):
        assert [len(c) for c in _chunked(["x"] * 70, 32)] == [32, 32, 6]

    def test_smaller_than_chunk(self):
        assert _chunked(["a", "b"], 32) == [["a", "b"]]


# --------------------------------------------------------------------------- #
# 管理单例：降级路径（R21）
# --------------------------------------------------------------------------- #
class TestScoreTextsGuardClauses:
    @pytest.mark.asyncio
    async def test_empty_input_returns_empty_list_even_if_disabled(self):
        mgr = _make_mgr(_config(enabled=False))
        assert await mgr.score_texts([]) == []

    @pytest.mark.asyncio
    async def test_not_enabled_returns_none(self):
        mgr = _make_mgr(_config(enabled=False))
        assert await mgr.score_texts(["利好公告"]) is None

    @pytest.mark.asyncio
    async def test_incomplete_paths_returns_none(self):
        mgr = _make_mgr(_config(head_path=""))
        assert await mgr.score_texts(["x"]) is None

    @pytest.mark.asyncio
    async def test_missing_optional_deps_returns_none(self):
        mgr = _make_mgr()
        with (
            patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", False),
            patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True),
        ):
            assert await mgr.score_texts(["x"]) is None

    @pytest.mark.asyncio
    async def test_invalid_model_file_returns_none(self):
        mgr = _make_mgr()
        with patch("services.news_sentiment_scorer._validate_model_file", return_value=False):
            assert await mgr.score_texts(["x"]) is None

    @pytest.mark.asyncio
    async def test_ensure_ready_failure_returns_none(self):
        mgr = _make_mgr()
        mgr._ensure_ready = AsyncMock(return_value=None)
        assert await mgr.score_texts(["x"]) is None

    @pytest.mark.asyncio
    async def test_chunk_failure_degrades_whole_batch(self):
        # 任一块失败 → 整体 None（调用方按「本次不可用」处理）
        mgr = _make_mgr()
        mgr._ensure_ready = AsyncMock(return_value=_head())

        async def fake_chunk(chunk, *, timeout_s, generation):
            if len(chunk) == 32:
                return None
            return (np.zeros((len(chunk), _EMBEDDING_DIM), dtype=np.float32), {})

        mgr._score_chunk = fake_chunk
        assert await mgr.score_texts(["x"] * 64) is None

    @pytest.mark.asyncio
    async def test_chunk_timeout_degrades_whole_batch(self):
        # 单块轮询预算耗尽（TimeoutError）→ legacy 入口整体 None，不向上抛
        mgr = _make_mgr()
        mgr._ensure_ready = AsyncMock(return_value=_head("linear"))
        mgr._score_chunk = AsyncMock(side_effect=TimeoutError())

        assert await mgr.score_texts(["x"]) is None
        assert mgr._score_chunk.await_count == 1


class TestScoreTextsBatchSplitting:
    @pytest.mark.asyncio
    async def test_chunks_and_result_alignment(self):
        mgr = _make_mgr()
        mgr._ensure_ready = AsyncMock(return_value=_head("linear"))
        calls: list[list[str]] = []

        async def fake_chunk(chunk, *, timeout_s, generation):
            calls.append(list(chunk))
            return (np.zeros((len(chunk), _EMBEDDING_DIM), dtype=np.float32), {})

        mgr._score_chunk = fake_chunk
        texts = [f"text-{i}" for i in range(70)]
        out = await mgr.score_texts(texts)

        assert [c for c in calls] == _chunked(texts, 32)
        assert out is not None and len(out) == 70
        assert all(row is not None for row in out)


class TestScoreTextsConcurrencySerialization:
    """R02 回归：并发 score_texts 经 loop-local 锁全程串行——共享队列的
    请求-响应段（_score_chunk）不得交错（交错即互吞响应的根因）。"""

    @pytest.mark.asyncio
    async def test_concurrent_score_texts_do_not_interleave(self):
        mgr = _make_mgr()
        mgr._ensure_ready = AsyncMock(return_value=_head("linear"))
        counters = {"active": 0, "max_active": 0}

        async def fake_chunk(chunk, *, timeout_s, generation):
            counters["active"] += 1
            counters["max_active"] = max(counters["max_active"], counters["active"])
            await asyncio.sleep(0.02)
            counters["active"] -= 1
            return (np.zeros((len(chunk), _EMBEDDING_DIM), dtype=np.float32), {})

        mgr._score_chunk = fake_chunk
        results = await asyncio.gather(
            mgr.score_texts(["a", "b"]),
            mgr.score_texts(["c", "d"]),
        )
        assert all(r is not None for r in results)
        first = results[0]
        assert first is not None
        assert all(row is not None for row in first)
        assert counters["max_active"] == 1, "并发 score_texts 在打分段交错——互吞响应回归"


# --------------------------------------------------------------------------- #
# 管理单例：单块请求与响应配对
# --------------------------------------------------------------------------- #
def _install_queues(mgr: NewsSentimentScorer, responses: list) -> tuple[MagicMock, MagicMock]:
    req_q = MagicMock(spec=queue.Queue)
    res_q = MagicMock(spec=queue.Queue)
    if responses:
        res_q.get_nowait.side_effect = responses
    mgr._request_queue = req_q
    mgr._result_queue = res_q
    return req_q, res_q


class TestScoreChunk:
    """S2 协议：请求 3-tuple ("score", rid, chunk)；响应 5-tuple ok 携带 generation。"""

    @pytest.mark.asyncio
    async def test_ok_response_returns_vectors(self):
        mgr = _make_mgr(_config(timeout_s=2.0))
        vec = np.zeros((2, _EMBEDDING_DIM), dtype=np.float32)
        req_q, res_q = _install_queues(mgr, [("ok", 0, 0, vec, {})])
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        out = await mgr._score_chunk(["a", "b"], timeout_s=2.0, generation=0)

        assert out is not None
        vectors, meta = out
        assert vectors is vec
        assert meta == {}
        # D07-09：put 超时受本次请求剩余预算约束（min(5s 上限, 剩余预算)），
        # 不再固定 5s；预算 2.0s 时超时须落在 (1.9, 2.0]。
        put_calls = req_q.put.call_args_list
        assert len(put_calls) == 1
        assert put_calls[0].args == (("score", 0, ["a", "b"]),)
        assert 1.9 < put_calls[0].kwargs["timeout"] <= 2.0

    @pytest.mark.asyncio
    async def test_mismatched_req_id_discarded_then_matched(self):
        # 响应配对：不匹配 req_id 的响应丢弃，继续等待自己的响应
        mgr = _make_mgr(_config(timeout_s=2.0))
        vec = np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)
        _install_queues(mgr, [("ok", 999, 0, vec, {}), ("ok", 0, 0, vec, {})])
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        out = await mgr._score_chunk(["a"], timeout_s=2.0, generation=0)
        assert out is not None and out[0] is vec

    @pytest.mark.asyncio
    async def test_worker_error_terminates_and_returns_none(self):
        mgr = _make_mgr(_config(timeout_s=2.0))
        _install_queues(mgr, [("error", 0, 0, "decode failed")])
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        with patch.object(mgr, "_shutdown_worker") as sw:
            out = await mgr._score_chunk(["a"], timeout_s=2.0, generation=0)
        assert out is None
        # D07-09：故障清理走 force 语义（worker 状态未知，避免持锁优雅停机 ~12s）
        sw.assert_called_once_with(force=True)
        assert mgr._worker_ready is False

    @pytest.mark.asyncio
    async def test_row_count_mismatch_terminates_worker_and_returns_none(self):
        # D07-02：worker 返回行数 < 请求条数 → 协议损坏，终止 worker 整体降级，
        # 不得把短向量交给下游按位置回填（R21 静默错位）。
        mgr = _make_mgr(_config(timeout_s=2.0))
        vec = np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)
        _install_queues(mgr, [("ok", 0, 0, vec, {})])
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        with patch.object(mgr, "_shutdown_worker") as sw:
            out = await mgr._score_chunk(["a", "b"], timeout_s=2.0, generation=0)
        assert out is None
        # D07-09：故障清理走 force 语义（worker 状态未知，避免持锁优雅停机 ~12s）
        sw.assert_called_once_with(force=True)
        assert mgr._worker_ready is False

    @pytest.mark.asyncio
    async def test_timeout_raises_and_quarantines(self):
        # S2 语义：轮询预算耗尽 → TimeoutError（worker quarantined + 异步清理），
        # 调用方（score_for_connection）决定 timeout/partial 降级。
        mgr = _make_mgr()
        _req_q, res_q = _install_queues(mgr, [])
        res_q.get_nowait.side_effect = queue.Empty
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._worker_ready = True  # 模拟先前已就绪的 worker

        with patch.object(mgr, "_shutdown_worker") as sw:
            with pytest.raises(TimeoutError) as exc_info:
                await mgr._score_chunk(["a"], timeout_s=0.05, generation=0)
        assert type(exc_info.value) is TimeoutError
        sw.assert_not_called()  # 同步 shutdown 不在此路径（异步清理任务负责）
        assert mgr._worker_state == "quarantined"
        assert mgr._worker_ready is True  # ready 标志不清（快路径由 quarantined 失效）
        # 收尾清理任务避免悬挂（同步取消，不 await）
        mgr._cancel_cleanup_task()

    @pytest.mark.asyncio
    async def test_put_timeout_follows_chunk_budget(self):
        # D07-09：put 超时 = min(5s 上限, 本次请求剩余预算)，短预算不得等满 5s
        mgr = _make_mgr(_config(timeout_s=2.0))
        vec = np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)
        req_q, _res_q = _install_queues(mgr, [("ok", 0, 0, vec, {})])
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        out = await mgr._score_chunk(["a"], timeout_s=0.4, generation=0)

        assert out is not None
        assert out[0] is vec
        put_timeout = req_q.put.call_args.kwargs["timeout"]
        assert 0.1 <= put_timeout <= 0.4, f"put 超时未受剩余预算约束: {put_timeout}"

    @pytest.mark.asyncio
    async def test_missing_queues_returns_none_without_touching_worker_state(self):
        # 队列未初始化（worker 未启动/已被 shutdown）→ 直接降级，不得标记 busy
        mgr = _make_mgr(_config(timeout_s=2.0))

        out = await mgr._score_chunk(["a"], timeout_s=2.0, generation=0)

        assert out is None
        assert mgr._worker_state == "stopped"
        assert mgr._worker_proc is None

    @pytest.mark.asyncio
    async def test_send_failure_force_shuts_down_and_returns_none(self):
        # D07-09：发送失败（队列损坏/已关闭）→ force 停机（不在生命周期锁内空等
        # sentinel + join），ready 标志清零并整体降级
        mgr = _make_mgr(_config(timeout_s=2.0))
        req_q, _res_q = _install_queues(mgr, [])
        req_q.put.side_effect = OSError("broken pipe")
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._worker_ready = True

        with patch.object(mgr, "_shutdown_worker") as sw:
            out = await mgr._score_chunk(["a"], timeout_s=2.0, generation=0)

        assert out is None
        sw.assert_called_once_with(force=True)
        assert mgr._worker_ready is False

    @pytest.mark.asyncio
    async def test_cancel_during_poll_quarantines_and_propagates(self):
        # R2 + M27-06：轮询阶段取消 → 隔离该代 + 原样传播（不 packaging 成其他异常）
        mgr = _make_mgr(_config(timeout_s=2.0))
        _install_queues(mgr, [])
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._poll_result = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await mgr._score_chunk(["a"], timeout_s=2.0, generation=0)

        assert type(exc_info.value) is asyncio.CancelledError
        assert mgr._quarantined_generations == {0}
        assert mgr._worker_state == "quarantined"
        mgr._cancel_cleanup_task()

    @pytest.mark.asyncio
    async def test_cancelled_error_quarantines_and_propagates(self):
        # R2：put 前取消 → 隔离 + 传播
        mgr = _make_mgr(_config(timeout_s=2.0))
        _install_queues(mgr, [])
        mgr._worker_proc = MagicMock(spec=_RealProcess)

        def cancelled_put(*args, **kwargs):
            # 生产代码将 put 包在 run_in_executor 中以同步方式调用，
            # 故替身须为同步函数直接抛 CancelledError（async 函数只会返回协程不抛）
            raise asyncio.CancelledError()

        with patch.object(mgr._request_queue, "put", side_effect=cancelled_put):
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await asyncio.wait_for(
                    mgr._score_chunk(["a"], timeout_s=2.0, generation=0),
                    timeout=2.0,
                )
        assert type(exc_info.value) is asyncio.CancelledError  # R2 传播纯度：非子类包装
        assert mgr._worker_state == "quarantined"
        mgr._cancel_cleanup_task()

    @pytest.mark.asyncio
    async def test_value_error_from_closed_queue_treated_as_empty(self):
        # C2：轮询中 ValueError（队列已关闭）与 Empty 同语义处理，不逃出轮询循环
        mgr = _make_mgr(_config(timeout_s=2.0))
        vec = np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)
        _req_q, res_q = _install_queues(mgr, [])
        res_q.get_nowait.side_effect = [ValueError("Queue is closed"), ("ok", 0, 0, vec, {})]
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        out = await mgr._score_chunk(["a"], timeout_s=2.0, generation=0)
        assert out is not None and out[0] is vec

    @pytest.mark.asyncio
    async def test_worker_crash_returns_none(self):
        mgr = _make_mgr(_config(timeout_s=2.0))
        _req_q, res_q = _install_queues(mgr, [])
        res_q.get_nowait.side_effect = queue.Empty
        proc = MagicMock(spec=_RealProcess)
        proc.is_alive.return_value = False
        proc.exitcode = -11
        mgr._worker_proc = proc

        with patch.object(mgr, "_shutdown_worker") as sw:
            out = await mgr._score_chunk(["a"], timeout_s=2.0, generation=0)
        assert out is None
        # D07-09：崩溃路径同样走 force（进程已退出时仅收尾队列，无额外损失）
        sw.assert_called_once_with(force=True)

    @pytest.mark.asyncio
    async def test_crash_with_matching_residual_response_returns_vectors(self):
        # 崩溃前最后一次残留响应恰含匹配向量 → 仍可用
        mgr = _make_mgr(_config(timeout_s=2.0))
        vec = np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)
        _req_q, res_q = _install_queues(mgr, [])
        res_q.get_nowait.side_effect = [queue.Empty, ("ok", 0, 0, vec, {})]
        proc = MagicMock(spec=_RealProcess)
        proc.is_alive.return_value = False
        mgr._worker_proc = proc

        out = await mgr._score_chunk(["a"], timeout_s=2.0, generation=0)
        assert out is not None and out[0] is vec

    @pytest.mark.asyncio
    async def test_stale_generation_response_discarded(self):
        # S2 generation 过滤：旧 worker 残留响应（gen 不匹配）丢弃后继续等待
        mgr = _make_mgr(_config(timeout_s=2.0))
        vec = np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)
        _install_queues(mgr, [("ok", 0, 7, vec, {}), ("ok", 0, 0, vec, {})])
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        out = await mgr._score_chunk(["a"], timeout_s=2.0, generation=0)
        assert out is not None and out[0] is vec


class TestConsumeResult:
    def test_ok_matching(self):
        vec = np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)
        mgr = _make_mgr()
        consumed = mgr._consume_result(0, ("ok", 0, 0, vec, {}), generation=0, expected_rows=1)
        assert consumed is not None and consumed[0] is vec

    def test_ok_row_count_mismatch_raises(self):
        # D07-02：行数不符 = worker 少返回行，若继续使用会让下游按位置回填错位
        # （R21），必须按协议损坏抛 _WorkerError（调用方终止 worker 整体降级）。
        from services.news_sentiment_scorer import _WorkerError

        vec = np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)
        mgr = _make_mgr()
        with pytest.raises(_WorkerError, match="row count mismatch"):
            mgr._consume_result(0, ("ok", 0, 0, vec, {}), generation=0, expected_rows=3)

    def test_ok_mismatched_returns_none(self):
        vec = np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)
        mgr = _make_mgr()
        assert mgr._consume_result(0, ("ok", 7, 0, vec, {}), generation=0, expected_rows=1) is None

    def test_ok_stale_generation_returns_none(self):
        # S2：generation 不匹配 → 丢弃（调用方继续轮询）
        vec = np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)
        mgr = _make_mgr()
        assert mgr._consume_result(0, ("ok", 0, 3, vec, {}), generation=0, expected_rows=1) is None

    def test_ok_malformed_raises(self):
        mgr = _make_mgr()
        from services.news_sentiment_scorer import _WorkerError

        with pytest.raises(_WorkerError, match="Malformed ok"):
            mgr._consume_result(
                0, ("ok", 0, 0, np.zeros((1, _EMBEDDING_DIM), dtype=np.float32)), generation=0, expected_rows=1
            )

    def test_ok_bad_vector_shape_raises(self):
        mgr = _make_mgr()
        from services.news_sentiment_scorer import _WorkerError

        with pytest.raises(_WorkerError, match="Malformed vectors"):
            mgr._consume_result(0, ("ok", 0, 0, np.zeros((1, 3), dtype=np.float32), {}), generation=0, expected_rows=1)

    def test_ok_bad_meta_raises(self):
        mgr = _make_mgr()
        from services.news_sentiment_scorer import _WorkerError

        with pytest.raises(_WorkerError, match="Malformed meta"):
            mgr._consume_result(
                0,
                ("ok", 0, 0, np.zeros((1, _EMBEDDING_DIM), dtype=np.float32), "not-a-mapping"),
                generation=0,
                expected_rows=1,
            )

    def test_error_matching_raises(self):
        from services.news_sentiment_scorer import _WorkerError

        mgr = _make_mgr()
        with pytest.raises(_WorkerError, match="boom"):
            mgr._consume_result(0, ("error", 0, 0, "boom"), generation=0, expected_rows=1)

    def test_error_invalid_req_raises(self):
        # worker 协议校验失败用 rid=-1 广播 → 视为请求级失败
        from services.news_sentiment_scorer import _WorkerError

        mgr = _make_mgr()
        with pytest.raises(_WorkerError, match="bad format"):
            mgr._consume_result(0, ("error", -1, 0, "bad format"), generation=0, expected_rows=1)

    def test_error_mismatched_returns_none(self):
        mgr = _make_mgr()
        assert mgr._consume_result(0, ("error", 9, 0, "boom"), generation=0, expected_rows=1) is None

    def test_error_stale_generation_returns_none(self):
        mgr = _make_mgr()
        assert mgr._consume_result(0, ("error", 0, 5, "boom"), generation=0, expected_rows=1) is None

    def test_shutdown_raises(self):
        from services.news_sentiment_scorer import _WorkerError

        mgr = _make_mgr()
        with pytest.raises(_WorkerError, match="shut down"):
            mgr._consume_result(0, ("shutdown", "ok", 0), generation=0, expected_rows=1)

    def test_shutdown_stale_generation_returns_none(self):
        mgr = _make_mgr()
        assert mgr._consume_result(0, ("shutdown", "ok", 9), generation=0, expected_rows=1) is None

    def test_unknown_status_raises(self):
        from services.news_sentiment_scorer import _WorkerError

        mgr = _make_mgr()
        with pytest.raises(_WorkerError, match="Unknown result status"):
            mgr._consume_result(0, ("weird",), generation=0, expected_rows=1)


# --------------------------------------------------------------------------- #
# 管理单例：worker 生命周期
# --------------------------------------------------------------------------- #
class TestEnsureWorkerImpl:
    def test_reuses_ready_worker_for_same_model(self):
        mgr = _make_mgr()
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._worker_ready = True
        mgr._model_path = "model.gguf"
        mgr._source_paths = ("model.gguf", "head.npz", "tokenizer.json")
        mgr._core_signature = (_DEFAULT_N_CTX, _DEFAULT_N_THREADS, _DEFAULT_MAX_LENGTH)
        # R06-D1: 文件不存在 → stat (0,0)，与初始指纹一致；显式声明复用前提
        mgr._worker_stat = mgr._stat_of("model.gguf", "tokenizer.json")

        assert mgr._ensure_worker_impl("model.gguf", "tokenizer.json", {}) is True

    def test_reuse_requires_worker_stat_match(self, tmp_path):
        # R06-D1: 同路径同签名但产物 stat 变化（热替换）→ 不得复用，必须 respawn
        model = tmp_path / "model.gguf"
        model.write_bytes(b"GGUF")
        tok = tmp_path / "tokenizer.json"
        tok.write_text("{}")
        mgr = _make_mgr()
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._worker_ready = True
        mgr._model_path = str(model)
        mgr._source_paths = (str(model), "head.npz", str(tok))
        mgr._core_signature = (_DEFAULT_N_CTX, _DEFAULT_N_THREADS, _DEFAULT_MAX_LENGTH)
        mgr._worker_stat = ((0.0, 0), (0.0, 0))  # 过期指纹

        with (
            patch.object(mgr, "_shutdown_worker_locked") as sw,
            patch("services.news_sentiment_scorer.multiprocessing.Process") as mock_proc_cls,
            patch("services.news_sentiment_scorer.multiprocessing.Queue"),
        ):
            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.is_alive.return_value = True
            mock_proc_cls.return_value = mock_proc

            assert mgr._ensure_worker_impl(str(model), str(tok), {}) is True
            sw.assert_called_once_with()

    def test_respawn_records_worker_stat(self, tmp_path):
        # R06-D1: respawn 后 _worker_stat 记录传入 model+tokenizer 的 (mtime, size)
        model = tmp_path / "model.gguf"
        model.write_bytes(b"GGUF")
        tok = tmp_path / "tokenizer.json"
        tok.write_text("{}")
        mgr = _make_mgr()
        with (
            patch.object(mgr, "_shutdown_worker_locked"),
            patch("services.news_sentiment_scorer.multiprocessing.Process") as mock_proc_cls,
            patch("services.news_sentiment_scorer.multiprocessing.Queue"),
        ):
            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.is_alive.return_value = True
            mock_proc_cls.return_value = mock_proc
            assert mgr._ensure_worker_impl(str(model), str(tok), {}) is True
        expected = mgr._stat_of(str(model), str(tok))
        assert mgr._worker_stat == expected
        assert expected != ((0, 0), (0, 0))  # 真实文件 stat 非零（防断言空转）

    def test_start_failure_closes_new_queues_and_keeps_state(self):
        """D07-09：``proc.start()`` 抛异常时新建的两枚队列必须关闭（否则 feeder
        线程/句柄泄漏），且队列/进程/签名/指纹全部保持「无 worker」状态。"""
        mgr = _make_mgr()
        # multiprocessing.Queue 是工厂函数而非类，spec=_RealQueue 会裁掉 close/join_thread
        req_q = MagicMock()
        res_q = MagicMock()
        with (
            patch.object(mgr, "_shutdown_worker_locked"),
            patch("services.news_sentiment_scorer.multiprocessing.Queue") as mock_queue_cls,
            patch("services.news_sentiment_scorer.multiprocessing.Process") as mock_proc_cls,
        ):
            mock_queue_cls.side_effect = [req_q, res_q]
            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.start.side_effect = OSError("spawn failed")
            mock_proc_cls.return_value = mock_proc

            with pytest.raises(OSError, match="spawn failed"):
                mgr._ensure_worker_impl("model.gguf", "tokenizer.json", {})

        req_q.close.assert_called_once_with()
        req_q.join_thread.assert_called_once_with()
        res_q.close.assert_called_once_with()
        res_q.join_thread.assert_called_once_with()
        assert mgr._request_queue is None
        assert mgr._result_queue is None
        assert mgr._worker_proc is None
        assert mgr._core_signature == (0, 0, 0)
        assert mgr._worker_stat == ((0, 0), (0, 0))
        # 代号已递增但该代无进程：无孤儿可认领，下次调用走完整 spawn 自愈
        assert mgr._worker_generation == 1

    def test_restarts_when_model_path_changed(self):
        mgr = _make_mgr()
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._worker_ready = True
        mgr._model_path = "old.gguf"

        with (
            patch.object(mgr, "_shutdown_worker_locked"),
            patch("services.news_sentiment_scorer.multiprocessing.Process") as mock_proc_cls,
            patch("services.news_sentiment_scorer.multiprocessing.Queue") as mock_queue_cls,
        ):
            mock_queue_cls.side_effect = [MagicMock(spec=_RealQueue), MagicMock(spec=_RealQueue)]
            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.is_alive.return_value = True
            mock_proc_cls.return_value = mock_proc

            assert mgr._ensure_worker_impl("new.gguf", "tokenizer.json", {}) is True
            mgr._shutdown_worker_locked.assert_called_once_with()
            args = (
                mock_proc_cls.call_args[1]["args"]
                if mock_proc_cls.call_args.kwargs.get("args")
                else mock_proc_cls.call_args[0][1]
            )
            assert args[0] == "new.gguf"
            assert args[1] == "tokenizer.json"

    def test_restarts_when_core_signature_changed(self):
        # S1 检视：n_threads / max_length 变更不重启则旧参数继续生效（模型已按
        # 旧参数构造），core_signature 参与短路条件后必须触发重启。
        mgr = _make_mgr()
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._worker_ready = True
        mgr._model_path = "model.gguf"
        mgr._source_paths = ("model.gguf", "head.npz", "tokenizer.json")
        mgr._core_signature = (_DEFAULT_N_CTX, 6, 128)

        with (
            patch.object(mgr, "_shutdown_worker_locked") as sw,
            patch("services.news_sentiment_scorer.multiprocessing.Process") as mock_proc_cls,
            patch("services.news_sentiment_scorer.multiprocessing.Queue") as mock_queue_cls,
        ):
            mock_queue_cls.side_effect = [MagicMock(spec=_RealQueue), MagicMock(spec=_RealQueue)]
            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.is_alive.return_value = True
            mock_proc_cls.return_value = mock_proc

            # 模型路径不变，仅核心参数变更 → 仍须重启
            assert mgr._ensure_worker_impl("model.gguf", "tokenizer.json", {"n_threads": 2, "max_length": 64}) is True
            sw.assert_called_once_with()
            assert mgr._core_signature == (_DEFAULT_N_CTX, 2, 64)

    def test_restarts_when_n_ctx_changed(self):
        # D06-09：连接快照 n_ctx 变更不重启则旧上下文窗口继续生效，
        # core_signature 含 n_ctx 后必须触发 respawn。
        mgr = _make_mgr()
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._worker_ready = True
        mgr._model_path = "model.gguf"
        mgr._source_paths = ("model.gguf", "head.npz", "tokenizer.json")
        mgr._worker_stat = mgr._stat_of("model.gguf", "tokenizer.json")
        mgr._core_signature = (_DEFAULT_N_CTX, _DEFAULT_N_THREADS, _DEFAULT_MAX_LENGTH)

        with (
            patch.object(mgr, "_shutdown_worker_locked") as sw,
            patch("services.news_sentiment_scorer.multiprocessing.Process") as mock_proc_cls,
            patch("services.news_sentiment_scorer.multiprocessing.Queue") as mock_queue_cls,
        ):
            mock_queue_cls.side_effect = [MagicMock(spec=_RealQueue), MagicMock(spec=_RealQueue)]
            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.is_alive.return_value = True
            mock_proc_cls.return_value = mock_proc

            core_config = {"n_ctx": 1024, "n_threads": _DEFAULT_N_THREADS, "max_length": _DEFAULT_MAX_LENGTH}
            assert mgr._ensure_worker_impl("model.gguf", "tokenizer.json", core_config) is True
            sw.assert_called_once_with()
            assert mgr._core_signature == (1024, _DEFAULT_N_THREADS, _DEFAULT_MAX_LENGTH)

    def test_restarts_when_tokenizer_path_changed(self):
        # D06-09：tokenizer 路径本身参与复用判定（路径不同但 stat 相同的产物
        # 不得被当作同一 worker 继续使用）。
        mgr = _make_mgr()
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._worker_ready = True
        mgr._model_path = "model.gguf"
        mgr._source_paths = ("model.gguf", "head.npz", "old_tokenizer.json")
        mgr._worker_stat = ((0, 0), (0, 0))
        mgr._core_signature = (_DEFAULT_N_CTX, _DEFAULT_N_THREADS, _DEFAULT_MAX_LENGTH)

        with (
            patch.object(mgr, "_shutdown_worker_locked") as sw,
            patch("services.news_sentiment_scorer.multiprocessing.Process") as mock_proc_cls,
            patch("services.news_sentiment_scorer.multiprocessing.Queue") as mock_queue_cls,
        ):
            mock_queue_cls.side_effect = [MagicMock(spec=_RealQueue), MagicMock(spec=_RealQueue)]
            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.is_alive.return_value = True
            mock_proc_cls.return_value = mock_proc

            assert mgr._ensure_worker_impl("model.gguf", "new_tokenizer.json", {}) is True
            sw.assert_called_once_with()


class TestAwaitWorkerReady:
    @pytest.mark.asyncio
    async def test_ready(self):
        mgr = _make_mgr()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.return_value = ("ready", "model.gguf", 0)
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        assert await mgr._await_worker_ready(timeout=1.0) is True
        assert mgr._worker_ready is True
        assert mgr._worker_state == "idle"

    @pytest.mark.asyncio
    async def test_load_error_returns_false(self):
        mgr = _make_mgr()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.return_value = ("error", "model load failed", 0)
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        with patch.object(mgr, "_shutdown_worker") as sw:
            assert await mgr._await_worker_ready(timeout=1.0) is False
        sw.assert_called_once_with()
        assert mgr._worker_ready is False

    @pytest.mark.asyncio
    async def test_crash_returns_false(self):
        mgr = _make_mgr()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.side_effect = queue.Empty
        proc = MagicMock(spec=_RealProcess)
        proc.is_alive.return_value = False
        proc.exitcode = -11
        mgr._worker_proc = proc

        with patch.object(mgr, "_shutdown_worker") as sw:
            assert await mgr._await_worker_ready(timeout=1.0) is False
        sw.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_no_result_queue_returns_false(self):
        mgr = _make_mgr()
        mgr._result_queue = None
        assert await mgr._await_worker_ready(timeout=1.0) is False

    @pytest.mark.asyncio
    async def test_timeout_returns_false(self):
        mgr = _make_mgr()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.side_effect = queue.Empty
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        with patch.object(mgr, "_shutdown_worker") as sw:
            assert await mgr._await_worker_ready(timeout=0.05) is False
        sw.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_value_error_from_closed_queue_treated_as_empty(self):
        # 对抗性检视 C2：close()+join_thread() 后 get_nowait 实测抛 ValueError
        # （非 Empty/OSError），未捕获会以未分类异常逃出轮询循环。
        mgr = _make_mgr()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.side_effect = ValueError("Queue is closed")
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        with patch.object(mgr, "_shutdown_worker") as sw:
            assert await mgr._await_worker_ready(timeout=0.05) is False
        sw.assert_called_once_with()


class TestShutdownWorker:
    def test_graceful_sends_sentinel(self):
        mgr = _make_mgr()
        req_q = MagicMock(spec=queue.Queue)
        proc = MagicMock(spec=_RealProcess)
        proc.is_alive.return_value = True
        mgr._request_queue = req_q
        mgr._worker_proc = proc
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._worker_ready = True

        mgr._shutdown_worker()

        req_q.put.assert_called_once_with(_SENTINEL, timeout=2.0)
        assert mgr._worker_proc is None
        assert mgr._worker_ready is False

    def test_graceful_terminates_if_join_times_out(self):
        mgr = _make_mgr()
        proc = MagicMock(spec=_RealProcess)
        proc.is_alive.side_effect = [True, True, False]
        mgr._request_queue = MagicMock(spec=queue.Queue)
        mgr._worker_proc = proc
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._worker_ready = True

        mgr._shutdown_worker()
        proc.terminate.assert_called_once_with()

    def test_graceful_kills_if_terminate_fails(self):
        mgr = _make_mgr()
        proc = MagicMock(spec=_RealProcess)
        proc.is_alive.side_effect = [True, True, True, False]
        mgr._request_queue = MagicMock(spec=queue.Queue)
        mgr._worker_proc = proc
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._worker_ready = True

        mgr._shutdown_worker()
        proc.kill.assert_called_once_with()

    def test_force_skips_sentinel(self):
        # N3-3 关机语义：force=True 直接 terminate（预算 1.5s + kill 0.5s）
        mgr = _make_mgr()
        req_q = MagicMock(spec=queue.Queue)
        proc = MagicMock(spec=_RealProcess)
        proc.is_alive.side_effect = [True, False]
        mgr._request_queue = req_q
        mgr._worker_proc = proc
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._worker_ready = True

        mgr._shutdown_worker(force=True)

        req_q.put.assert_not_called()
        proc.terminate.assert_called_once_with()
        proc.kill.assert_not_called()

    def test_force_kills_if_terminate_fails(self):
        mgr = _make_mgr()
        proc = MagicMock(spec=_RealProcess)
        proc.is_alive.side_effect = [True, True, False]
        mgr._request_queue = MagicMock(spec=queue.Queue)
        mgr._worker_proc = proc
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._worker_ready = True

        mgr._shutdown_worker(force=True)

        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()

    def test_noop_if_no_proc(self):
        mgr = _make_mgr()
        mgr._worker_proc = None
        mgr._request_queue = None
        mgr._result_queue = None
        mgr._shutdown_worker()
        assert mgr._worker_proc is None
        assert mgr._worker_ready is False


class TestUnloadModel:
    """N3-3：公开关机 API（utils.shutdown Step 5b 调用点）。"""

    def test_force_terminates_and_resets_load_state(self):
        mgr = _make_mgr()
        proc = MagicMock(spec=_RealProcess)
        proc.is_alive.side_effect = [True, False]
        mgr._request_queue = MagicMock(spec=queue.Queue)
        mgr._worker_proc = proc
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._worker_ready = True
        mgr._model_path = "model.gguf"
        mgr._paths_stat = ((1.0, 2), (3.0, 4))
        mgr._source_paths = ("model.gguf", "head.npz", "tokenizer.json")
        mgr._core_signature = (512, 6, 128)
        mgr._head = {"mode": "linear"}

        mgr.unload_model(force=True)

        proc.terminate.assert_called_once_with()
        proc.kill.assert_not_called()
        assert mgr._model_path == ""
        assert mgr._paths_stat == (0, 0)
        assert mgr._source_paths == ("", "", "")
        assert mgr._worker_stat == ((0, 0), (0, 0))
        assert mgr._core_signature == (0, 0, 0)
        assert mgr._head is None
        assert mgr._worker_proc is None
        assert mgr._worker_ready is False

    def test_soft_unload_sends_sentinel_and_resets_load_state(self):
        mgr = _make_mgr()
        req_q = MagicMock(spec=queue.Queue)
        proc = MagicMock(spec=_RealProcess)
        proc.is_alive.return_value = True
        mgr._request_queue = req_q
        mgr._worker_proc = proc
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._worker_ready = True
        mgr._model_path = "model.gguf"
        mgr._head = {"mode": "bert"}

        mgr.unload_model()

        req_q.put.assert_called_once_with(_SENTINEL, timeout=2.0)
        assert mgr._model_path == ""
        assert mgr._head is None
        assert mgr._worker_proc is None

    def test_unload_without_worker_is_noop_but_resets_state(self):
        mgr = _make_mgr()
        mgr._worker_proc = None
        mgr._request_queue = None
        mgr._result_queue = None
        mgr._model_path = "model.gguf"

        mgr.unload_model()

        assert mgr._model_path == ""
        assert mgr._worker_proc is None
        assert mgr._worker_ready is False

    def test_unload_resets_state_while_holding_worker_lock(self):
        """D06-11：shutdown 与加载元数据清空在 _worker_lock 内原子完成。"""
        mgr = _make_mgr()
        mgr._model_path = "model.gguf"
        mgr._paths_stat = ((1.0, 2), (3.0, 4))
        mgr._core_signature = (6, 128)
        mgr._head = {"mode": "linear"}
        observed: dict = {}

        def _fake_locked(*, force=False, generation=None):
            observed["locked"] = mgr._worker_lock.locked()
            observed["model_path_before_reset"] = mgr._model_path

        with patch.object(mgr, "_shutdown_worker_locked", side_effect=_fake_locked):
            mgr.unload_model()

        assert observed["locked"] is True
        assert observed["model_path_before_reset"] == "model.gguf"
        assert mgr._model_path == ""
        assert mgr._paths_stat == (0, 0)
        assert mgr._worker_stat == ((0, 0), (0, 0))
        assert mgr._core_signature == (0, 0, 0)
        assert mgr._head is None


# --------------------------------------------------------------------------- #
# 单例生命周期（R15 / R7）
# --------------------------------------------------------------------------- #
class TestSingletonLifecycle:
    @pytest.mark.asyncio
    async def test_get_instance_returns_same(self):
        a = await NewsSentimentScorer.get_instance()
        b = await NewsSentimentScorer.get_instance()
        assert a is b

    def test_atexit_cleanup_calls_shutdown(self):
        mgr = _make_mgr()
        with patch.object(mgr, "_shutdown_worker") as sw:
            NewsSentimentScorer._atexit_cleanup()
        sw.assert_called_once_with()

    def test_reset_singleton_clears_state(self):
        _make_mgr()
        NewsSentimentScorer._reset_singleton()
        assert NewsSentimentScorer._instance is None
        assert NewsSentimentScorer._initialized is False

    def test_reset_singleton_tolerates_shutdown_error(self):
        mgr = _make_mgr()
        with patch.object(mgr, "_shutdown_worker", side_effect=RuntimeError("boom")):
            NewsSentimentScorer._reset_singleton()  # 不应抛出
        assert NewsSentimentScorer._instance is None

    def test_worker_target_is_module_level_function(self):
        # spawn 子进程要求 target 可 pickle：模块级函数
        import inspect

        assert inspect.isfunction(_scoring_worker)
        assert _scoring_worker.__module__ == "services.news_sentiment_scorer"


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
class TestConfig:
    def test_read_config_defaults_do_not_raise(self):
        # 未配置任何键时返回全默认值（N3-6 接入设置页前的默认态）
        cfg = NewsSentimentScorer._read_config()
        assert cfg["enabled"] is False
        assert cfg["model_path"] == ""
        assert cfg["n_threads"] == 6
        assert cfg["max_length"] == 128
        assert cfg["timeout_s"] == 30.0

    def test_core_config_clamps(self):
        mgr = _make_mgr(_config(n_threads=0, max_length=-4))
        core = mgr._core_config()
        assert core["n_threads"] == 1
        assert core["max_length"] == 8

    def test_core_config_max_length_capped_by_n_ctx(self):
        # C4 检视：max_length 超过 n_ctx 容量会使 add_sequence 反复溢出 →
        # worker 崩溃杀重启循环，上限 clamp 至 _DEFAULT_N_CTX - 8。
        mgr = _make_mgr(_config(max_length=9999))
        assert mgr._core_config()["max_length"] == _DEFAULT_N_CTX - 8

    def test_resolve_timeout_clamps_to_minimum(self):
        # C3 检视：timeout_s ≤ 0 会使轮询立即到期退化为忙抖动，下限 clamp 至 1s
        assert _make_mgr(_config(timeout_s=0.0))._resolve_timeout() == 1.0
        assert _make_mgr(_config(timeout_s=-5.0))._resolve_timeout() == 1.0
        assert _make_mgr(_config(timeout_s=2.5))._resolve_timeout() == 2.5

    def test_resolve_timeout_rejects_non_finite_and_non_numeric(self):
        # D07-02：NaN 会让轮询 deadline 变 NaN（永不超时且持锁），±inf 同样永不
        # 超时；非数值串曾使 float() 抛 ValueError 逃出「除取消外不抛异常」契约。
        for bad in (float("nan"), float("inf"), float("-inf"), "bad", None, True, [1]):
            assert _make_mgr(_config(timeout_s=bad))._resolve_timeout() == _DEFAULT_TIMEOUT_S, bad
        # 数字串仍按有效值解析（不误伤配置里以字符串写入的超时）
        assert _make_mgr(_config(timeout_s="4.5"))._resolve_timeout() == 4.5


class TestScoreTextsConcurrency:
    @pytest.mark.asyncio
    async def test_concurrent_score_texts_serialize_on_loop_lock(self):
        # C1 检视：同 loop 并发 score_texts 共享一对队列，若不整程串行会互吞
        # 对方的响应（req_id 不匹配被丢弃 → 双双假超时降级）。锁覆盖 ensure +
        # chunk 循环全程，任一时刻至多一个 score_texts 处于请求-响应中。
        mgr = _make_mgr()
        mgr._ensure_ready = AsyncMock(return_value=_head("linear"))
        active = 0
        max_active = 0

        async def fake_chunk(chunk, *, timeout_s, generation):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.01)
            active -= 1
            return np.zeros((len(chunk), _EMBEDDING_DIM), dtype=np.float32), {}

        mgr._score_chunk = fake_chunk

        out = await asyncio.gather(mgr.score_texts(["a"]), mgr.score_texts(["b"]))
        assert max_active == 1
        assert all(r is not None and len(r) == 1 for r in out)


# --------------------------------------------------------------------------- #
# S2 统一单连接入口：§7.3 判定用例（「A 提交后取消，B 立即提交，A 迟到返回」）
# --------------------------------------------------------------------------- #
def _conn(tmp_path=None, **overrides) -> ResolvedConnection:
    defaults = dict(
        connection_id="conn-1",
        connection_revision=1,
        adapter_kind="gguf_sentiment",
        provider="local",
        model="C:/models/finbert.gguf",
        api_base=None,
        adapter_options={"head_path": "C:/models/head.npz", "tokenizer_path": "C:/models/tokenizer.json"},
        context_window=None,
        concurrency_limit=1,
        credential_ref=None,
        credential_version=None,
    )
    defaults.update(overrides)
    return ResolvedConnection(**defaults)


def _ctx(invocation_id: str = "inv-1") -> AttemptContext:
    return AttemptContext(
        owner_session_id="test-session", owner_epoch=1, invocation_id=invocation_id, attempt_id="att-1"
    )


class TestScoreForConnection:
    """统一单连接入口判定用例（Plans.md S2 DoD：四场景回归）。"""

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_cancel_then_immediate_submit_late_response_discarded(self):
        """场景①同模型不同输入：A 取消后 B 立即提交，A 迟到响应（rid=0）被
        rid 配对丢弃——B 的结果与用量只含 B 自己的输入，不发生数据串扰。"""
        mgr = _make_mgr()
        head = _head("linear")
        mgr._validate_input_files = lambda paths: True
        mgr._ensure_ready = AsyncMock(return_value=head)
        mgr._shutdown_worker = MagicMock()  # 清理任务 no-op，防 mock 队列被清空
        req_q, res_q = _install_queues(mgr, [])
        res_q.get_nowait.side_effect = queue.Empty
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 30.0
        conn = _conn()
        ctx = _ctx()

        dispatched_a = asyncio.Event()

        def _put(payload, timeout=None):
            dispatched_a.set()

        req_q.put.side_effect = _put
        task_a = asyncio.create_task(mgr.score_for_connection(["A-文本"], conn, deadline, ctx))
        await asyncio.wait_for(dispatched_a.wait(), timeout=2.0)
        task_a.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task_a
        assert type(exc_info.value) is asyncio.CancelledError
        assert mgr._worker_state == "quarantined"

        # B 立即提交：响应队列中 A 的迟到响应（rid=0）在前，B 的（rid=1）在后
        vec_a = np.full((1, _EMBEDDING_DIM), 2.0, dtype=np.float32)
        vec_b = np.full((1, _EMBEDDING_DIM), -2.0, dtype=np.float32)
        res_q.get_nowait.side_effect = [
            ("ok", 0, 0, vec_a, {"input_tokens": [11], "truncated": [True], "processed": 1}),
            ("ok", 1, 0, vec_b, {"input_tokens": [7], "truncated": [False], "processed": 1}),
        ]
        req_q.put.side_effect = None

        outcome = await asyncio.wait_for(mgr.score_for_connection(["B-文本"], conn, deadline, ctx), timeout=5.0)

        assert outcome.status == "success"
        # B 的结果与 vec_b 经 head 计算一致（非 A 的迟到向量）
        expected = apply_head_and_score(vec_b, head)
        assert len(outcome.results) == 1
        assert outcome.results[0].text_id == "0"
        assert outcome.results[0].label == expected[0]["label"]
        assert outcome.results[0].probabilities == tuple(expected[0]["probs"])
        assert outcome.results[0].score == pytest.approx(expected[0]["score"])
        # 用量与元数据只含 B 的 token（A 迟到 meta 的 11 tokens 未被聚合）
        assert outcome.usage is not None
        assert outcome.usage.input_total_tokens == 7
        assert outcome.usage.uncached_input_tokens == 7
        assert outcome.metadata is not None
        assert outcome.metadata["processed"] == 1
        assert outcome.metadata["input_tokens"] == (7,)
        assert outcome.metadata["truncated"] == (False,)
        # 请求出站顺序：A=rid 0，B=rid 1（计数器跨取消单调）
        assert [c.args[0] for c in req_q.put.call_args_list] == [("score", 0, ["A-文本"]), ("score", 1, ["B-文本"])]
        assert mgr._worker_state == "idle"
        mgr._cancel_cleanup_task()

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_partial_usage_counts_only_completed_chunks(self):
        """D13-009：partial 用量只累计已完成块的真实 token（未完成块不得回填）。"""
        mgr = _make_mgr()
        mgr._validate_input_files = lambda paths: True
        mgr._ensure_ready = AsyncMock(return_value=_head("linear"))
        calls = {"n": 0}

        async def fake_chunk(chunk, *, timeout_s, generation):
            calls["n"] += 1
            if calls["n"] == 1:
                vectors = np.zeros((len(chunk), _EMBEDDING_DIM), dtype=np.float32)
                meta = {
                    "input_tokens": [2] * len(chunk),
                    "truncated": [False] * len(chunk),
                    "processed": len(chunk),
                }
                return vectors, meta
            return None

        mgr._score_chunk = fake_chunk

        loop = asyncio.get_running_loop()
        texts = ["文本"] * (_SCORE_CHUNK_SIZE + 1)
        outcome = await mgr.score_for_connection(texts, _conn(), loop.time() + 30.0, _ctx())

        assert outcome.status == "partial"
        assert calls["n"] == 2
        assert len(outcome.results) == _SCORE_CHUNK_SIZE
        assert outcome.usage is not None
        assert outcome.usage.input_total_tokens == 2 * _SCORE_CHUNK_SIZE
        assert outcome.usage.uncached_input_tokens == 2 * _SCORE_CHUNK_SIZE
        assert outcome.metadata is not None
        assert outcome.metadata["processed"] == _SCORE_CHUNK_SIZE
        assert len(outcome.metadata["input_tokens"]) == _SCORE_CHUNK_SIZE

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_adapter_options_drive_core_config_and_chunk_budget(self):
        """D06-09：连接快照的 n_ctx / max_length / timeout 必须传入 worker 与块预算，
        不得回落硬编码默认值（512 / 30s）。"""
        mgr = _make_mgr()
        mgr._validate_input_files = lambda paths: True
        ensure = AsyncMock(return_value=_head("linear"))
        mgr._ensure_ready = ensure
        timeouts: list[float] = []

        async def fake_chunk(chunk, *, timeout_s, generation):
            timeouts.append(timeout_s)
            return np.zeros((len(chunk), _EMBEDDING_DIM), dtype=np.float32), {"processed": len(chunk)}

        mgr._score_chunk = fake_chunk
        conn = _conn(
            adapter_options={
                "head_path": "C:/models/head.npz",
                "tokenizer_path": "C:/models/tokenizer.json",
                "n_ctx": 1024,
                "max_length": 768,
                "timeout": 12.0,
            }
        )
        loop = asyncio.get_running_loop()
        outcome = await mgr.score_for_connection(["文本"], conn, loop.time() + 30.0, _ctx())

        assert outcome.status == "success"
        core_config = ensure.call_args.kwargs["core_config"]
        assert core_config["n_ctx"] == 1024
        assert core_config["max_length"] == 768
        assert len(timeouts) == 1
        assert 11.9 < timeouts[0] <= 12.0

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_non_finite_chunk_timeout_falls_back_to_finite_budget(self):
        """D07-02：连接快照 timeout 为 NaN/Inf/非数值/≤0 时块预算必须仍是有界
        有限正数——NaN 会让 _poll_result 的 deadline 变 NaN，轮询永不结束且
        全程持 _get_lock，服务被锁死。"""
        for bad in (float("nan"), float("inf"), "bad", 0, -3.0):
            mgr = _make_mgr()
            mgr._validate_input_files = lambda paths: True
            mgr._ensure_ready = AsyncMock(return_value=_head("linear"))
            timeouts: list[float] = []

            async def fake_chunk(chunk, *, timeout_s, generation, _sink=timeouts):
                _sink.append(timeout_s)
                return np.zeros((len(chunk), _EMBEDDING_DIM), dtype=np.float32), {"processed": len(chunk)}

            mgr._score_chunk = fake_chunk
            conn = _conn(
                adapter_options={
                    "head_path": "C:/models/head.npz",
                    "tokenizer_path": "C:/models/tokenizer.json",
                    "timeout": bad,
                }
            )
            loop = asyncio.get_running_loop()
            outcome = await mgr.score_for_connection(["文本"], conn, loop.time() + 30.0, _ctx())

            assert outcome.status == "success", bad
            assert len(timeouts) == 1, bad
            assert math.isfinite(timeouts[0]) and timeouts[0] > 29.0, (bad, timeouts)

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_non_finite_deadline_returns_timeout_without_scoring(self):
        """D07-02：deadline 非有限（NaN/Inf）→ 立即 timeout，不进入持锁轮询。"""
        for bad_deadline in (float("nan"), float("inf")):
            mgr = _make_mgr()
            ensure = AsyncMock(return_value=_head("linear"))
            mgr._ensure_ready = ensure
            mgr._score_chunk = AsyncMock(side_effect=AssertionError("must not dispatch"))

            outcome = await mgr.score_for_connection(["文本"], _conn(), bad_deadline, _ctx())

            assert outcome.status == "timeout", bad_deadline
            assert outcome.results == ()
            assert outcome.reason == "Deadline is not a finite monotonic timestamp."
            ensure.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_adapter_n_ctx_clamps_max_length(self):
        """D06-09：max_length 继续以连接 n_ctx - 8 为上限（防止上下文越界）。"""
        mgr = _make_mgr()
        mgr._validate_input_files = lambda paths: True
        ensure = AsyncMock(return_value=_head("linear"))
        mgr._ensure_ready = ensure
        mgr._score_chunk = AsyncMock(return_value=(np.zeros((1, _EMBEDDING_DIM), dtype=np.float32), {"processed": 1}))
        conn = _conn(
            adapter_options={
                "head_path": "C:/models/head.npz",
                "tokenizer_path": "C:/models/tokenizer.json",
                "n_ctx": 64,
                "max_length": 768,
            }
        )
        loop = asyncio.get_running_loop()
        await mgr.score_for_connection(["文本"], conn, loop.time() + 30.0, _ctx())

        core_config = ensure.call_args.kwargs["core_config"]
        assert core_config["n_ctx"] == 64
        assert core_config["max_length"] == 56

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_connection_switch_reloads_new_paths_and_head(self, tmp_path):
        """场景②跨连接三文件与 head 切换：conn1 取消后 conn2 提交，
        真实 _ensure_ready 按新三文件路径走完整重载链并换用新 head。"""
        model_a, model_b, head_a_path, head_b_path, tokenizer_a, tokenizer_b = _make_switch_files(tmp_path)
        mgr = _make_mgr()
        mgr._shutdown_worker = MagicMock()
        mgr._ensure_worker_impl = MagicMock(return_value=True)
        mgr._await_worker_ready = AsyncMock(return_value=True)
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 30.0
        ctx = _ctx()

        # conn1（linear head）：A 提交后取消
        conn1 = _conn(
            model=str(model_a),
            adapter_options={"head_path": str(head_a_path), "tokenizer_path": str(tokenizer_a)},
        )
        req_q, res_q = _install_queues(mgr, [])
        res_q.get_nowait.side_effect = queue.Empty
        dispatched = asyncio.Event()
        req_q.put.side_effect = lambda payload, timeout=None: dispatched.set()

        task_a = asyncio.create_task(mgr.score_for_connection(["A-文本"], conn1, deadline, ctx))
        await asyncio.wait_for(dispatched.wait(), timeout=2.0)
        task_a.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task_a
        assert type(exc_info.value) is asyncio.CancelledError
        assert mgr._worker_state == "quarantined"

        # conn2（bert head，三文件全不同）：B 立即提交
        conn2 = _conn(
            connection_id="conn-2",
            model=str(model_b),
            adapter_options={"head_path": str(head_b_path), "tokenizer_path": str(tokenizer_b)},
        )
        vec_b = np.full((1, _EMBEDDING_DIM), -2.0, dtype=np.float32)
        res_q.get_nowait.side_effect = [
            ("ok", 0, 0, np.zeros((1, _EMBEDDING_DIM), dtype=np.float32), {"processed": 1}),
            ("ok", 1, 0, vec_b, {"input_tokens": [7], "truncated": [False], "processed": 1}),
        ]
        req_q.put.side_effect = None

        outcome = await asyncio.wait_for(mgr.score_for_connection(["B-文本"], conn2, deadline, ctx), timeout=5.0)

        assert outcome.status == "success"
        # 切换证据：worker 已按 conn2 三文件重载，head 换为 conn2 的 bert head
        assert mgr._model_path == str(model_b)
        assert mgr._head is not None and mgr._head["mode"] == "bert"
        head_b = load_head_npz(str(head_b_path))
        expected = apply_head_and_score(vec_b, head_b)
        assert outcome.results[0].label == expected[0]["label"]
        assert outcome.results[0].score == pytest.approx(expected[0]["score"])
        assert outcome.usage is not None and outcome.usage.input_total_tokens == 7
        assert [c.args[0] for c in req_q.put.call_args_list] == [("score", 0, ["A-文本"]), ("score", 1, ["B-文本"])]
        mgr._cancel_cleanup_task()

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_startup_cancel_quarantines_and_propagates(self):
        """场景③启动取消：ready 等待阶段取消 → CancelledError 传播（R2），
        worker 隔离并 spawn 清理任务（隔离覆盖启动/ready 阶段）。"""
        mgr = _make_mgr()
        mgr._validate_input_files = lambda paths: True
        mgr._stat_of = lambda *args, **kwargs: (1, 1)
        mgr._shutdown_worker = MagicMock()
        mgr._ensure_worker_impl = MagicMock(return_value=True)
        mgr._await_worker_ready = AsyncMock(side_effect=asyncio.CancelledError())

        loop = asyncio.get_running_loop()
        with patch("services.news_sentiment_scorer.load_head_npz", return_value=_head("linear")):
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await mgr.score_for_connection(["x"], _conn(), loop.time() + 30.0, _ctx())

        assert type(exc_info.value) is asyncio.CancelledError
        assert mgr._worker_state == "quarantined"
        assert mgr._cleanup_task is not None
        assert mgr._cleanup_target_generation == 0
        mgr._cancel_cleanup_task()


class TestCancelIsolationScope:
    """D07-09：取消隔离只覆盖「真正触碰 worker 生命周期」的阶段。

    文件校验 / head 加载阶段的取消不改变 worker 状态，外层若再按「当前代号」
    隔离会误杀已就绪的空闲 worker（下次调用被迫完整 respawn，长尾抖动）。
    """

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_cancel_during_head_load_keeps_healthy_worker(self):
        mgr = _make_mgr()
        stat = ((2.0, 2), (2.0, 2), (2.0, 2))

        def _validate_input_files(paths):
            return True

        def _stat_of(*args, **kwargs):
            return stat

        mgr._validate_input_files = _validate_input_files
        mgr._stat_of = _stat_of
        mgr._shutdown_worker = MagicMock()
        # 健康空闲 worker：已 ready、同模型、仅 head 路径变化（需重载 head）
        mgr._worker_ready = True
        mgr._worker_state = "idle"
        mgr._model_path = "C:/models/finbert.gguf"
        mgr._source_paths = ("C:/models/finbert.gguf", "C:/models/old_head.npz", "C:/models/tokenizer.json")
        mgr._paths_stat = stat
        mgr._head = _head("linear")
        mgr._core_signature = (_DEFAULT_N_CTX, _DEFAULT_N_THREADS, _DEFAULT_MAX_LENGTH)
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        async def _run_async(task_type, fn, *args, **kwargs):
            name = getattr(fn, "__name__", "")
            if name == "_validate_input_files":
                return True
            if name == "_validate_and_stat_input_files":
                return stat
            if fn is load_head_npz:
                raise asyncio.CancelledError()  # head 重载期取消
            raise AssertionError(f"unexpected offload: {name}")

        with patch("services.news_sentiment_scorer.ThreadPoolManager") as mock_tpm:
            mock_tpm.return_value.run_async = _run_async
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await mgr.score_for_connection(["x"], _conn(), asyncio.get_running_loop().time() + 30.0, _ctx())

        assert type(exc_info.value) is asyncio.CancelledError  # R2 传播纯度
        assert mgr._quarantined_generations == set(), "head 加载期取消误杀健康 worker"
        assert mgr._worker_state == "idle"
        assert mgr._cleanup_task is None
        mgr._shutdown_worker.assert_not_called()


class TestEnsureReadyIoOffload:
    """D07-09：``_validate_input_files`` 与 ``_stat_of`` 合并为单次 IO 线程池调用，
    事件循环线程不得执行 ``Path.stat``（R16）。"""

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_validation_and_stat_run_once_in_worker_thread(self):
        mgr = _make_mgr()
        stat = ((1.0, 1), (1.0, 1), (1.0, 1))
        stat_threads: list[str] = []
        validate_calls: list[int] = []

        def _validate(paths):
            validate_calls.append(1)
            return True

        def _stat_of(*args):
            stat_threads.append(threading.current_thread().name)
            return stat

        mgr._validate_input_files = _validate
        mgr._stat_of = _stat_of
        paths = _hot_paths("model.gguf", "head.npz", "tokenizer.json")
        # 快路径命中所需状态（同模型/同三文件/同 stat/同签名）
        mgr._worker_ready = True
        mgr._worker_state = "idle"
        mgr._model_path = paths["model_path"]
        mgr._source_paths = (paths["model_path"], paths["head_path"], paths["tokenizer_path"])
        mgr._paths_stat = stat
        mgr._head = _head("linear")
        mgr._core_signature = (_DEFAULT_N_CTX, _DEFAULT_N_THREADS, _DEFAULT_MAX_LENGTH)

        offloads: list[str] = []

        async def _run_async(task_type, fn, *args, **kwargs):
            offloads.append(getattr(fn, "__name__", ""))
            assert task_type is TaskType.IO
            return await asyncio.to_thread(fn, *args, **kwargs)

        with patch("services.news_sentiment_scorer.ThreadPoolManager") as mock_tpm:
            mock_tpm.return_value.run_async = _run_async
            head = await mgr._ensure_ready(paths, core_config=mgr._core_config())

        assert head is mgr._head
        # 校验 + stat 合并为一次 offload（原先额外一次 offload + 事件循环线程 stat 3 次）
        assert offloads == ["_validate_and_stat_input_files"]
        assert validate_calls == [1]
        assert len(stat_threads) == 1
        assert stat_threads[0] != threading.current_thread().name, "Path.stat 仍落在事件循环线程"


class TestEnsureReadyFailurePaths:
    """``_ensure_ready`` 失败路径：启动失败 / ready 失败 / head 加载异常均降级 None，
    且不得发布「已加载」状态（模型路径 / head / 指纹）。"""

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_worker_start_failure_returns_none(self):
        mgr = _make_mgr()
        stat = ((1.0, 1), (1.0, 1), (1.0, 1))

        def _validate_input_files(paths):
            return True

        mgr._validate_input_files = _validate_input_files
        mgr._stat_of = lambda *args, **kwargs: stat
        mgr._ensure_worker_impl = MagicMock(return_value=False)
        paths = _hot_paths("model.gguf", "head.npz", "tokenizer.json")

        with (
            patch("services.news_sentiment_scorer.ThreadPoolManager") as mock_tpm,
            patch("services.news_sentiment_scorer.load_head_npz", return_value=_head("linear")),
        ):
            mock_tpm.return_value.run_async = _sync_run_async
            head = await mgr._ensure_ready(paths, core_config=mgr._core_config())

        assert head is None
        assert mgr._model_path == ""
        assert mgr._head is None
        assert mgr._paths_stat == (0, 0)

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_ready_wait_failure_returns_none(self):
        mgr = _make_mgr()
        stat = ((1.0, 1), (1.0, 1), (1.0, 1))

        def _validate_input_files(paths):
            return True

        mgr._validate_input_files = _validate_input_files
        mgr._stat_of = lambda *args, **kwargs: stat
        mgr._ensure_worker_impl = MagicMock(return_value=True)
        mgr._await_worker_ready = AsyncMock(return_value=False)
        paths = _hot_paths("model.gguf", "head.npz", "tokenizer.json")

        with (
            patch("services.news_sentiment_scorer.ThreadPoolManager") as mock_tpm,
            patch("services.news_sentiment_scorer.load_head_npz", return_value=_head("linear")),
        ):
            mock_tpm.return_value.run_async = _sync_run_async
            head = await mgr._ensure_ready(paths, core_config=mgr._core_config())

        assert head is None
        mgr._await_worker_ready.assert_awaited_once()
        assert mgr._head is None
        assert mgr._model_path == ""

    @pytest.mark.asyncio
    @patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True)
    @patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True)
    async def test_head_load_exception_degrades_to_none(self):
        mgr = _make_mgr()
        stat = ((1.0, 1), (1.0, 1), (1.0, 1))

        def _validate_input_files(paths):
            return True

        mgr._validate_input_files = _validate_input_files
        mgr._stat_of = lambda *args, **kwargs: stat
        paths = _hot_paths("model.gguf", "head.npz", "tokenizer.json")

        with (
            patch("services.news_sentiment_scorer.ThreadPoolManager") as mock_tpm,
            patch("services.news_sentiment_scorer.load_head_npz", side_effect=OSError("corrupt npz")),
        ):
            mock_tpm.return_value.run_async = _sync_run_async
            head = await mgr._ensure_ready(paths, core_config=mgr._core_config())

        assert head is None
        assert mgr._head is None
        assert mgr._model_path == ""


def _make_switch_files(tmp_path):
    """场景②的双连接三文件构造（model GGUF 魔数 + head npz + tokenizer 存在性）。"""
    model_a = tmp_path / "model_a.gguf"
    model_a.write_bytes(b"GGUFA" + b"payload")
    model_b = tmp_path / "model_b.gguf"
    model_b.write_bytes(b"GGUFB" + b"payload")
    head_a_path = tmp_path / "head_a.npz"
    _write_npz(head_a_path, "linear")
    head_b_path = tmp_path / "head_b.npz"
    _write_npz(head_b_path, "bert")
    tokenizer_a = tmp_path / "tokenizer_a.json"
    tokenizer_a.write_text("{}")
    tokenizer_b = tmp_path / "tokenizer_b.json"
    tokenizer_b.write_text("{}")
    return model_a, model_b, head_a_path, head_b_path, tokenizer_a, tokenizer_b


# --------------------------------------------------------------------------- #
# R06-D1 产物热替换场景（scorer 侧 F25 同型回归）
# --------------------------------------------------------------------------- #
def _make_hot_files(tmp_path):
    """热替换场景三文件（model GGUF 前缀过真实校验 + npz head + tokenizer）。"""
    model = tmp_path / "model.gguf"
    model.write_bytes(b"GGUF" + b"payload")
    head_path = tmp_path / "head.npz"
    _write_npz(head_path, "linear")
    tokenizer = tmp_path / "tokenizer.json"
    tokenizer.write_text("{}")
    return model, head_path, tokenizer


def _hot_paths(model, head_path, tokenizer) -> dict[str, str]:
    return {"model_path": str(model), "head_path": str(head_path), "tokenizer_path": str(tokenizer)}


@contextmanager
def _hot_swap_env(mgr: NewsSentimentScorer):
    """热替换场景公共环境：可选依赖旗标置位 + 线程池同步 offload +
    子进程替身（禁真实 llama.cpp 依赖，与既有测试同口径）。"""
    with (
        patch("services.news_sentiment_scorer._HAS_LLAMA_CPP", True),
        patch("services.news_sentiment_scorer._HAS_TOKENIZERS", True),
        patch("services.news_sentiment_scorer.ThreadPoolManager") as mock_tpm,
        patch("services.news_sentiment_scorer.multiprocessing.Process") as mock_proc_cls,
        patch("services.news_sentiment_scorer.multiprocessing.Queue") as mock_queue_cls,
    ):
        mock_tpm.return_value.run_async = _sync_run_async
        mock_proc = MagicMock(spec=_RealProcess)
        mock_proc.is_alive.return_value = True
        mock_proc_cls.return_value = mock_proc
        yield mock_proc_cls, mock_queue_cls


async def _sync_run_async(task_type: Any, fn, *args, **kwargs):
    """ThreadPoolManager.run_async 替身：同步执行 fn（单测内无需真实线程池）。"""
    return fn(*args, **kwargs)


def _install_ready_wait(mgr: NewsSentimentScorer) -> AsyncMock:
    """_await_worker_ready 替身：按真实成功语义置位 ready 状态并计数。"""
    wait = AsyncMock(return_value=True)

    async def _side_effect(*args, **kwargs):
        mgr._worker_ready = True
        mgr._worker_state = "idle"
        return True

    wait.side_effect = _side_effect
    return wait


class TestArtifactHotSwap:
    """R06-D1 产物热替换：不变量「复用 ⟹ 已 ready ⟹ 跳过等待；重启 ⟹ 等
    fresh ready」（与 LMM F25 守卫同型）。

    缺陷回归：复用判定不含产物 stat 时，产物热替换后复用 worker 却无条件等
    ready（worker 仅启动时投递一次 ready）→ 等满 ready_timeout → 误杀健康
    worker → 整批打分返回 None。
    """

    @pytest.mark.asyncio
    async def test_no_change_reuses_worker_and_skips_ready_wait(self, tmp_path):
        model, head_path, tokenizer = _make_hot_files(tmp_path)
        mgr = _make_mgr()
        with _hot_swap_env(mgr) as (mock_proc_cls, mock_queue_cls):
            with patch.object(mgr, "_await_worker_ready", _install_ready_wait(mgr)) as wait:
                head = await mgr._ensure_ready(_hot_paths(model, head_path, tokenizer), core_config=mgr._core_config())
            assert head is not None
            assert mock_proc_cls.call_count == 1
            assert wait.call_count == 1

            # 产物无替换：快路径直接命中（不 spawn / 不等待 / 不误杀健康 worker）
            with (
                patch.object(mgr, "_await_worker_ready", AsyncMock()) as aw2,
                patch.object(mgr, "_shutdown_worker") as sw,
            ):
                head2 = await mgr._ensure_ready(_hot_paths(model, head_path, tokenizer), core_config=mgr._core_config())
            assert head2 is not None
            aw2.assert_not_called()
            sw.assert_not_called()
            assert mock_proc_cls.call_count == 1

            # 快路径失效（head 引用丢失）但产物未变：_ensure_worker_impl 复用
            # （复用判定含 _worker_stat + _worker_ready）→ 跳过 ready 等待（修复核心：
            # 复用 worker 永不再发 ready，无条件等待必等满超时并误杀健康 worker）
            mgr._head = None
            with (
                patch.object(mgr, "_await_worker_ready", AsyncMock()) as aw3,
                patch.object(mgr, "_shutdown_worker") as sw3,
            ):
                head3 = await mgr._ensure_ready(_hot_paths(model, head_path, tokenizer), core_config=mgr._core_config())
            assert head3 is not None
            aw3.assert_not_called()
            sw3.assert_not_called()
            assert mock_proc_cls.call_count == 1

    @pytest.mark.asyncio
    async def test_head_only_change_reuses_worker_and_reloads_head(self, tmp_path):
        model, head_path, tokenizer = _make_hot_files(tmp_path)
        mgr = _make_mgr()
        with _hot_swap_env(mgr) as (mock_proc_cls, mock_queue_cls):
            with patch.object(mgr, "_await_worker_ready", _install_ready_wait(mgr)):
                head = await mgr._ensure_ready(_hot_paths(model, head_path, tokenizer), core_config=mgr._core_config())
            assert head is not None and head["mode"] == "linear"

            # head-only 热替换（linear→bert，尺寸必然变化）：复用 worker + 重载 head，
            # 不 respawn、不等 ready（head 为父进程产物，worker 不持有）
            _write_npz(head_path, "bert")
            with (
                patch.object(mgr, "_await_worker_ready", AsyncMock()) as aw2,
                patch.object(mgr, "_shutdown_worker") as sw,
            ):
                head2 = await mgr._ensure_ready(_hot_paths(model, head_path, tokenizer), core_config=mgr._core_config())
            assert head2 is not None and head2["mode"] == "bert"
            aw2.assert_not_called()
            sw.assert_not_called()
            assert mock_proc_cls.call_count == 1
            assert mgr._paths_stat == mgr._stat_of(str(model), str(head_path), str(tokenizer))

    @pytest.mark.asyncio
    async def test_head_path_change_invalidates_fast_path_even_with_same_stat(self, tmp_path):
        """D06-09：head 路径本身参与头复用判定——不同路径但 (mtime, size) 相同时，
        不得复用旧 head（仅比对 stat 会张冠李戴）。"""
        model, head_path, tokenizer = _make_hot_files(tmp_path)
        other_head = tmp_path / "other_head.npz"
        _write_npz(other_head, "bert")
        mgr = _make_mgr()
        with _hot_swap_env(mgr) as (mock_proc_cls, mock_queue_cls):
            with patch.object(mgr, "_await_worker_ready", _install_ready_wait(mgr)):
                assert (
                    await mgr._ensure_ready(_hot_paths(model, head_path, tokenizer), core_config=mgr._core_config())
                    is not None
                )
            # 模拟「三文件 stat 完全一致」：路径变化是唯一可区分信号
            mgr._stat_of = lambda *args, **kwargs: tuple((1.0, 1) for _ in args)
            mgr._paths_stat = ((1.0, 1), (1.0, 1), (1.0, 1))
            mgr._worker_stat = ((1.0, 1), (1.0, 1))
            with patch.object(mgr, "_await_worker_ready", AsyncMock()) as aw2:
                head2 = await mgr._ensure_ready(
                    _hot_paths(model, other_head, tokenizer), core_config=mgr._core_config()
                )
            assert head2 is not None and head2["mode"] == "bert"
            aw2.assert_not_called()
            assert mock_proc_cls.call_count == 1  # model/tokenizer 未变 → 复用 worker
            assert mgr._source_paths[1] == str(other_head)

    @pytest.mark.asyncio
    async def test_model_only_change_restarts_and_awaits_fresh_ready(self, tmp_path):
        model, head_path, tokenizer = _make_hot_files(tmp_path)
        mgr = _make_mgr()
        with _hot_swap_env(mgr) as (mock_proc_cls, mock_queue_cls):
            with patch.object(mgr, "_await_worker_ready", _install_ready_wait(mgr)):
                assert (
                    await mgr._ensure_ready(_hot_paths(model, head_path, tokenizer), core_config=mgr._core_config())
                    is not None
                )

            # model-only 热替换（追加字节改 size）：respawn + 等 fresh ready
            with model.open("ab") as f:
                f.write(b"-hot")
            with patch.object(mgr, "_await_worker_ready", _install_ready_wait(mgr)) as aw2:
                assert (
                    await mgr._ensure_ready(_hot_paths(model, head_path, tokenizer), core_config=mgr._core_config())
                    is not None
                )
            assert mock_proc_cls.call_count == 2
            assert aw2.call_count == 1
            assert mgr._worker_generation == 2  # 首次 spawn=1，产物替换 respawn=2

    @pytest.mark.asyncio
    async def test_tokenizer_only_change_restarts_and_awaits_fresh_ready(self, tmp_path):
        model, head_path, tokenizer = _make_hot_files(tmp_path)
        mgr = _make_mgr()
        with _hot_swap_env(mgr) as (mock_proc_cls, mock_queue_cls):
            with patch.object(mgr, "_await_worker_ready", _install_ready_wait(mgr)):
                assert (
                    await mgr._ensure_ready(_hot_paths(model, head_path, tokenizer), core_config=mgr._core_config())
                    is not None
                )

            # tokenizer-only 热替换：tokenizer 由 worker 持有 → respawn + 等 fresh ready
            with tokenizer.open("a", encoding="utf-8") as f:
                f.write(" ")
            with patch.object(mgr, "_await_worker_ready", _install_ready_wait(mgr)) as aw2:
                assert (
                    await mgr._ensure_ready(_hot_paths(model, head_path, tokenizer), core_config=mgr._core_config())
                    is not None
                )
            assert mock_proc_cls.call_count == 2
            assert aw2.call_count == 1
            assert mgr._worker_generation == 2  # 首次 spawn=1，产物替换 respawn=2

    @pytest.mark.asyncio
    async def test_score_texts_survives_head_hot_swap(self, tmp_path):
        """R06-D1 主回归（业务入口）：head 热替换后 score_texts 仍正常返回结果。
        修复前：复用 worker 等满 ready_timeout → 误杀健康 worker → 整批 None。"""
        model, head_path, tokenizer = _make_hot_files(tmp_path)
        # score_texts 经 _resolve_paths() 读配置取路径，须注入真实文件路径
        mgr = _make_mgr(_config(model_path=str(model), head_path=str(head_path), tokenizer_path=str(tokenizer)))

        async def fake_chunk(chunk, *, timeout_s, generation):
            return (np.zeros((len(chunk), _EMBEDDING_DIM), dtype=np.float32), {})

        mgr._score_chunk = fake_chunk
        with _hot_swap_env(mgr) as (mock_proc_cls, mock_queue_cls):
            with patch.object(mgr, "_await_worker_ready", _install_ready_wait(mgr)):
                out1 = await mgr.score_texts(["利好公告"])
            assert out1 is not None and all(row is not None for row in out1)
            assert mock_proc_cls.call_count == 1

            _write_npz(head_path, "bert")
            with patch.object(mgr, "_await_worker_ready", AsyncMock()) as aw2:
                out2 = await mgr.score_texts(["利好公告"])
            assert out2 is not None and all(row is not None for row in out2)
            aw2.assert_not_called()
            assert mock_proc_cls.call_count == 1  # head-only 不 respawn
            assert mgr.model_tag is not None


# --------------------------------------------------------------------------- #
# M27-06 隔离意图短锁（事件循环线程不得等待生命周期长锁）
# --------------------------------------------------------------------------- #
class TestQuarantineLockIsolation:
    """取消路径（``_quarantine_worker``）只取短锁登记意图；生命周期长锁只在
    IO 线程持有，事件循环线程绝不等待它。"""

    @pytest.mark.asyncio
    async def test_quarantine_worker_never_waits_for_lifecycle_lock(self):
        """IO 线程持 ``_worker_lock`` 执行数秒级清理时，取消路径必须立即返回。"""
        mgr = _make_mgr()
        mgr._shutdown_worker = MagicMock()
        release = threading.Event()

        def _hold_lifecycle_lock() -> None:
            with mgr._worker_lock:
                release.wait(5.0)

        holder = threading.Thread(target=_hold_lifecycle_lock, daemon=True)
        holder.start()
        loop = asyncio.get_running_loop()
        for _ in range(1000):
            if mgr._worker_lock.locked():
                break
            await asyncio.sleep(0.001)
        assert mgr._worker_lock.locked()

        start = loop.time()
        mgr._quarantine_worker(0)
        elapsed = loop.time() - start

        release.set()
        holder.join(5.0)
        assert elapsed < 0.5, f"_quarantine_worker 等待了生命周期锁: {elapsed:.2f}s"
        assert mgr._worker_state == "quarantined"
        assert 0 in mgr._quarantined_generations
        mgr._cancel_cleanup_task()

    def test_impl_reuse_blocked_by_quarantine_intent(self):
        """意图集合是权威：即使状态已被 shutdown 覆写，同一代也不得复用。"""
        mgr = _make_mgr()
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._worker_ready = True
        mgr._model_path = "model.gguf"
        mgr._source_paths = ("model.gguf", "head.npz", "tokenizer.json")
        mgr._core_signature = (_DEFAULT_N_CTX, _DEFAULT_N_THREADS, _DEFAULT_MAX_LENGTH)
        mgr._worker_stat = mgr._stat_of("model.gguf", "tokenizer.json")
        mgr._quarantined_generations.add(0)
        mgr._worker_state = "stopped"  # 模拟 shutdown 覆写后的状态

        with (
            patch.object(mgr, "_shutdown_worker_locked") as sw,
            patch("services.news_sentiment_scorer.multiprocessing.Process") as mock_proc_cls,
            patch("services.news_sentiment_scorer.multiprocessing.Queue") as mock_queue_cls,
        ):
            mock_queue_cls.side_effect = [MagicMock(spec=_RealQueue), MagicMock(spec=_RealQueue)]
            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.is_alive.return_value = True
            mock_proc_cls.return_value = mock_proc

            assert mgr._ensure_worker_impl("model.gguf", "tokenizer.json", {}) is True
            sw.assert_called_once_with()
            assert mgr._worker_generation == 1
            assert mgr._quarantined_generations == set()  # 旧代意图随 shutdown 作废

    def test_impl_aborts_spawn_when_cancelled_before_spawn(self):
        """取消已在 spawn 提交前登记：只完成旧代 shutdown，不再 spawn 孤儿 worker。"""
        mgr = _make_mgr()
        attempt = _EnsureAttempt()
        attempt.cancelled = True

        with (
            patch.object(mgr, "_shutdown_worker_locked"),
            patch("services.news_sentiment_scorer.multiprocessing.Process") as mock_proc_cls,
            patch("services.news_sentiment_scorer.multiprocessing.Queue") as mock_queue_cls,
        ):
            mock_queue_cls.side_effect = [MagicMock(spec=_RealQueue), MagicMock(spec=_RealQueue)]
            assert mgr._ensure_worker_impl("model.gguf", "tokenizer.json", {}, attempt) is False
            mock_proc_cls.assert_not_called()
        assert attempt.generation is None
        assert mgr._worker_generation == 1

    def test_impl_adopts_spawned_generation_when_cancel_lands_during_spawn(self):
        """取消在 spawn 提交期间到达：spawn 后代登记进意图集合，供清理任务认领。"""
        mgr = _make_mgr()
        attempt = _EnsureAttempt()

        with (
            patch.object(mgr, "_shutdown_worker_locked"),
            patch("services.news_sentiment_scorer.multiprocessing.Process") as mock_proc_cls,
            patch("services.news_sentiment_scorer.multiprocessing.Queue") as mock_queue_cls,
        ):
            mock_queue_cls.side_effect = [MagicMock(spec=_RealQueue), MagicMock(spec=_RealQueue)]
            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.is_alive.return_value = True
            mock_proc.start.side_effect = lambda: setattr(attempt, "cancelled", True)
            mock_proc_cls.return_value = mock_proc

            assert mgr._ensure_worker_impl("model.gguf", "tokenizer.json", {}, attempt) is True
        assert attempt.generation == 1
        assert mgr._quarantined_generations == {1}
        assert mgr._worker_state == "quarantined"

    def test_drain_current_generation_discards_intent_on_success(self):
        mgr = _make_mgr()
        mgr._worker_generation = 2
        mgr._quarantined_generations = {2}
        mgr._shutdown_worker = MagicMock()

        assert mgr._drain_quarantined_workers() == 0
        mgr._shutdown_worker.assert_called_once_with(force=True, generation=2)
        assert mgr._quarantined_generations == set()

    def test_drain_keeps_intent_when_cleanup_fails(self):
        """清理失败保留隔离意图（下次调用快路径失效、完整重载自愈）。"""
        mgr = _make_mgr()
        mgr._worker_generation = 2
        mgr._quarantined_generations = {2}
        mgr._shutdown_worker = MagicMock(side_effect=RuntimeError("kill failed"))

        assert mgr._drain_quarantined_workers() == 1
        assert mgr._quarantined_generations == {2}

    def test_drain_discards_stale_generation_without_shutdown(self):
        """意图代号 < 当前代：该代已在后续 spawn 前于生命周期锁内 shutdown，不得误杀。"""
        mgr = _make_mgr()
        mgr._worker_generation = 3
        mgr._quarantined_generations = {2}
        mgr._shutdown_worker = MagicMock()

        assert mgr._drain_quarantined_workers() == 0
        mgr._shutdown_worker.assert_not_called()
        assert mgr._quarantined_generations == set()

    @pytest.mark.asyncio
    async def test_ensure_ready_head_reuse_blocked_by_quarantine_intent(self):
        """头复用快路径同样检查隔离意图（状态被覆写为 stopped 也不得复用）。"""
        mgr = _make_mgr()
        head = _head("linear")
        paths = _hot_paths("model.gguf", "head.npz", "tokenizer.json")
        stat = ((1.0, 1), (1.0, 1), (1.0, 1))
        mgr._worker_generation = 1
        mgr._worker_ready = True
        mgr._worker_state = "stopped"
        mgr._model_path = paths["model_path"]
        mgr._paths_stat = stat
        mgr._source_paths = (paths["model_path"], paths["head_path"], paths["tokenizer_path"])
        mgr._head = head
        mgr._core_signature = (_DEFAULT_N_CTX, _DEFAULT_N_THREADS, _DEFAULT_MAX_LENGTH)
        mgr._stat_of = lambda *args, **kwargs: stat
        mgr._quarantined_generations.add(1)
        mgr._validate_input_files = lambda paths: True
        mgr._ensure_worker_impl = MagicMock(return_value=True)
        mgr._await_worker_ready = AsyncMock(return_value=True)

        with (
            patch("services.news_sentiment_scorer.ThreadPoolManager") as mock_tpm,
            patch("services.news_sentiment_scorer.load_head_npz", return_value=head),
        ):
            mock_tpm.return_value.run_async = _sync_run_async
            assert await mgr._ensure_ready(paths, core_config=mgr._core_config()) is head
        call = mgr._ensure_worker_impl.call_args
        assert call.args[0:3] == (paths["model_path"], paths["tokenizer_path"], mgr._core_config())
        assert isinstance(call.args[3], _EnsureAttempt)

    @pytest.mark.asyncio
    async def test_ensure_ready_cancel_quarantines_adopted_generation(self):
        """spawn 期间取消：按 ``_EnsureAttempt`` 收编的实际代号调度清理（非旧代号）。"""
        mgr = _make_mgr()
        head = _head("linear")
        paths = _hot_paths("model.gguf", "head.npz", "tokenizer.json")
        stat = ((1.0, 1), (1.0, 1), (1.0, 1))
        mgr._stat_of = lambda *args, **kwargs: stat
        mgr._worker_generation = 0
        mgr._shutdown_worker = MagicMock()
        mgr._validate_input_files = lambda paths: True

        async def _run_async(task_type, fn, *args, **kwargs):
            # D07-09：校验与 stat 合并为单次 offload（_validate_and_stat_input_files）；
            # 绑定方法每次属性访问都是新对象，按名称比对（不能用 is）。
            if getattr(fn, "__name__", "") == "_validate_and_stat_input_files":
                return stat
            if fn is load_head_npz:
                return head
            attempt = args[3]
            attempt.generation = 1  # 模拟 IO 线程已 spawn 新代
            raise asyncio.CancelledError()

        with patch("services.news_sentiment_scorer.ThreadPoolManager") as mock_tpm:
            mock_tpm.return_value.run_async = _run_async
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await mgr._ensure_ready(paths, core_config=mgr._core_config())

        assert type(exc_info.value) is asyncio.CancelledError
        # 隔离意图按「实际 spawn 的代号」登记（意图集合是权威，不依赖状态字段）
        assert 1 in mgr._quarantined_generations
        assert mgr._cleanup_target_generation == 1
        mgr._cancel_cleanup_task()


class TestProbeModuleAndAtexit:
    """可选依赖探测与退出清理：探测不加载模块，清理异常不得向 atexit 抛出。"""

    def test_probe_reuses_loaded_module(self):
        from services import news_sentiment_scorer as nss

        assert nss._probe_module("sys") is True

    def test_probe_honours_explicit_blocked_marker(self):
        from services import news_sentiment_scorer as nss

        with patch.dict(nss.sys.modules, {"__blocked_optional__": None}):
            assert nss._probe_module("__blocked_optional__") is False

    def test_probe_returns_false_when_find_spec_raises(self):
        from services import news_sentiment_scorer as nss

        with patch.object(nss.importlib.util, "find_spec", side_effect=ValueError("bad spec")):
            assert nss._probe_module("__definitely_missing_module__") is False

    def test_atexit_cleanup_swallows_shutdown_error(self):
        from services import news_sentiment_scorer as nss

        broken = MagicMock()
        broken._cancel_cleanup_task = MagicMock(side_effect=RuntimeError("boom"))
        with (
            patch.object(nss.NewsSentimentScorer, "_instance", broken),
            patch("services.news_sentiment_scorer.log_classified") as mock_log,
        ):
            nss.NewsSentimentScorer._atexit_cleanup()

        args = mock_log.call_args.args
        assert mock_log.call_count == 1
        assert isinstance(args[1], RuntimeError)
        assert args[2] == "general"
        assert "atexit shutdown" in args[3]


class TestAwaitWorkerReadyMalformedAndInputValidation:
    """形态不符的 worker 响应 fail-closed；输入文件校验缺件即拒绝（不静默降级）。"""

    @pytest.mark.asyncio
    async def test_malformed_result_fails_closed_and_shuts_down(self):
        mgr = _make_mgr()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.return_value = "garbage"
        mgr._shutdown_worker = MagicMock()

        with patch("services.news_sentiment_scorer.ThreadPoolManager") as mock_tp:
            mock_tp.return_value.run_async = AsyncMock()
            ok = await mgr._await_worker_ready(timeout=0.2)

        assert ok is False
        assert mgr._worker_ready is False
        mock_tp.return_value.run_async.assert_awaited()

    def test_validate_input_files_rejects_missing_tokenizer(self, tmp_path):
        from services.news_sentiment_scorer import NewsSentimentScorer

        model = tmp_path / "model.gguf"
        model.write_bytes(b"GGUF")

        with patch("services.news_sentiment_scorer._validate_model_file", return_value=True):
            ok = NewsSentimentScorer._validate_input_files(
                {"model_path": str(model), "tokenizer_path": str(tmp_path / "missing.json")}
            )

        assert ok is False
