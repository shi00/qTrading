"""S4 news_classifier 新链分支单测（模型统一.md §8.1，s4_plan.md §2.1/§6.2）。

覆盖（bundled / dedicated / 旧链回退 / 失败语义）：
- 分派不可用 → 旧链（local/cloud failover 逐字节保留）；
- bundled 一次联合请求：主题+情绪均有效 / 主题有效情绪缺失（unavailable）/
  非法情绪值不转换（R21）/ 全候选失败（category=unknown 兼容字段）；
- validate_output 分别校验：主题无效抛 ModelOutputValidationError（Executor 切换）；
- dedicated：主题与情绪独立调用、主题失败不丢已成功情绪、情绪失败不重跑主题；
- 计量一次（bundled 单次 execute）；
- deadline = loop.time() + total_timeout_seconds。
"""

import asyncio
import json
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.model_management_types import (
    AdapterResponse,
    CandidateDecision,
    ModelOutputValidationError,
    NormalizedLLMUsage,
    ScenarioExecutionResult,
)
from services.ai_service import scenario_dispatch
from services.ai_service.news_classifier import (
    NEWS_TEXT_MAX_LEN,
    NewsBundledOutput,
    NewsClassifier,
    NewsLegacyOutput,
    NewsSentimentOutput,
    NewsTopicOutput,
    _validate_bundled_output,
    _validate_gguf_sentiment_output,
    _validate_sentiment_output,
)
from services.ai_service.scenario_executor import ScenarioOutput
from services.news_subscription_service import _coerce_ai_category_code
from utils.config_models import DEFAULT_NEWS_PROMPT

pytestmark = pytest.mark.unit

_SCENARIO_ID = "news_annotation"


@pytest.fixture(autouse=True)
def _reset_scheduling_provider():
    """测试隔离（R7 精神）：清理模块级调度服务 provider，避免跨文件状态泄漏。"""
    yield
    scenario_dispatch.set_scheduling_services_provider(None)


def _adapter_response(content: str | None) -> AdapterResponse:
    return AdapterResponse(
        content=content,
        usage=NormalizedLLMUsage(
            input_total_tokens=10,
            uncached_input_tokens=10,
            cache_read_tokens=None,
            cache_write_tokens=None,
            output_tokens=5,
        ),
        actual_model="glm-4-air",
        metadata={"connection_id": "conn-1", "connection_revision": 2},
    )


def _bundled_json(l1: str = "finance", l2: str = "precious_metals", sentiment: str | None = "Positive") -> str:
    obj: dict = {"category_L1": l1, "category_L2": l2}
    if sentiment is not None:
        obj["sentiment"] = sentiment
    return json.dumps(obj)


def _succeeded_result(content: str) -> ScenarioExecutionResult:
    return ScenarioExecutionResult(
        scenario_id=_SCENARIO_ID,
        invocation_id="inv-1",
        status="succeeded",
        outputs=(
            # F03：预制形态与 Executor 真实成功出口一致（ScenarioOutput，非裸对象）
            ScenarioOutput(
                output=json.loads(content),
                metadata={"actual_model": "glm-4-air", "connection_id": "conn-1", "connection_revision": 2},
            ),
        ),
        candidate_decisions=(
            CandidateDecision(
                task_id="topic",
                candidate_index=0,
                connection_id="conn-1",
                decision="succeeded",
                reason="ok",
            ),
        ),
        actual_usage=(
            NormalizedLLMUsage(
                input_total_tokens=10,
                uncached_input_tokens=10,
                cache_read_tokens=None,
                cache_write_tokens=None,
                output_tokens=5,
            ),
        ),
    )


def _failed_result() -> ScenarioExecutionResult:
    return ScenarioExecutionResult(
        scenario_id=_SCENARIO_ID,
        invocation_id="inv-1",
        status="failed",
        outputs=(),
        candidate_decisions=(
            CandidateDecision(
                task_id="topic",
                candidate_index=0,
                connection_id="conn-1",
                decision="failed",
                reason="upstream 5xx",
            ),
        ),
        actual_usage=(),
    )


def _dispatch(mode: str = "bundled", sentiment_candidates: list[str] | None = None) -> MagicMock:
    dispatch = MagicMock()
    dispatch.executor = MagicMock()
    dispatch.route_revision = 3
    dispatch.total_timeout_seconds = 45.0
    dispatch.task_routes = {
        "sentiment": {
            "mode": mode,
            "candidates": sentiment_candidates or ([] if mode == "bundled" else ["conn-9"]),
            "reuse_bundled_sentiment": True,
        }
    }
    return dispatch


def _patch_env(
    monkeypatch,
    dispatch: MagicMock | None,
    connections: tuple | None = None,
    *,
    transient_retries: int = 1,
    fallback_enabled: bool = True,
):
    """patch 分派环境：provider + config service。

    connections（F24）：可选覆盖快照连接定义——dedicated gguf 全链路用例需为
    情绪候选连接声明 adapter_kind="gguf_sentiment"（_sentiment_adapter_kind
    据此判定 sentiment_source）；默认保持原连接形态，存量用例不受影响。
    transient_retries / fallback_enabled（D13-001）：路由策略字段，分派侧共享
    构造要求必填；dedicated 子路由需与主路由同值（默认取 schema 默认 1 / True）。
    """

    svc = {"executor": dispatch.executor} if dispatch is not None else None
    scenario_dispatch.set_scheduling_services_provider(lambda: svc)
    config_service = MagicMock()
    # S6 D6：dispatch=None 分支会经 evaluate_legacy_admission 读同一快照，
    # 该分支语义是「调度服务未组装 + 迁移未开启 → 降级旧链」，故 pending；
    # dispatch 非 None 分支的快照由 resolve_executor 消费，须 active。
    config_service.get_snapshot = AsyncMock(
        return_value=MagicMock(
            snapshot_id="snap-1",
            config_revision=7,
            migration_state="active" if dispatch is not None else "pending",
            migration_transition=None,
            connections=connections if connections is not None else ({"connection_id": "conn-1"},),
            scenario_routes=(
                {
                    "scenario_id": _SCENARIO_ID,
                    "enabled": True,
                    "candidates": ["conn-1"],
                    "route_revision": 3,
                    "total_timeout_seconds": 45,
                    "transient_retries": transient_retries,
                    "fallback_enabled": fallback_enabled,
                    "task_routes": dispatch.task_routes if dispatch else {},
                },
            ),
            usage_policy={},
            security_revision=5,
            created_at="2026-10-16T00:00:00Z",
        )
    )
    monkeypatch.setattr(scenario_dispatch, "_new_config_service", lambda: config_service)
    monkeypatch.setattr(
        "services.ai_service.ConfigHandler.get_ai_news_prompt",
        staticmethod(lambda: "TOPIC_PROMPT"),
    )
    return dispatch


def _service() -> tuple[NewsClassifier, MagicMock]:
    svc = MagicMock()
    svc._chat_completion = AsyncMock(return_value={"category_L1": "finance", "category_L2": "monetary"})
    return NewsClassifier(svc), svc


# ---------------------------------------------------------------------------
# validate_output 分别校验（纯函数）
# ---------------------------------------------------------------------------


def test_validate_output_both_valid():
    out = _validate_bundled_output(_adapter_response(_bundled_json()))
    assert out.output["category_L1"] == "finance"
    assert out.output["sentiment"] == "Positive"
    assert out.metadata["actual_model"] == "glm-4-air"


def test_validate_output_topic_valid_sentiment_missing_kept():
    """主题有效 + 情绪缺失 → 保留主题输出，sentiment 规范化为 None（unavailable 不在 validate 层抛）。"""
    out = _validate_bundled_output(_adapter_response(_bundled_json(sentiment=None)))
    assert out.output["category_L1"] == "finance"
    assert out.output["sentiment"] is None


def test_validate_output_invalid_sentiment_normalized_none():
    """非法情绪值（小写 neutral 存量失败标记）不转换成合法 Neutral，归 None（R21）。"""
    out = _validate_bundled_output(_adapter_response(_bundled_json(sentiment="neutral")))
    assert out.output["sentiment"] is None


@pytest.mark.parametrize("content", [None, "not-json", '{"category_L1": "bogus_l1", "category_L2": "x"}'])
def test_validate_output_topic_invalid_raises(content):
    """主题 JSON 坏 / L1 白名单外 → ModelOutputValidationError（Executor 按失败切换）。"""
    with pytest.raises(ModelOutputValidationError) as excinfo:
        _validate_bundled_output(_adapter_response(content))
    # 强断言：三类拒绝（empty/invalid json/L1 白名单外）均以 "bundled output:" 前缀承载原因。
    assert str(excinfo.value).startswith("bundled output:")


# ---------------------------------------------------------------------------
# F24：GGUF 专用情绪协议校验（_validate_gguf_sentiment_output）
# ---------------------------------------------------------------------------


def _gguf_content(status: str = "success", results: list | None = None) -> str:
    """构造 gguf_sentiment adapter 的 content JSON（status/results 协议）。"""
    if results is None:
        results = [
            {
                "text_id": "0",
                "label": "利好",
                "probabilities": [0.1, 0.2, 0.7],
                "score": 0.6,
                "confidence": 0.7,
            }
        ]
    return json.dumps({"status": status, "results": results}, ensure_ascii=False)


def test_validate_gguf_output_positive_with_numbers():
    """利好 → Positive，score/conf/model 数值协议透传（F24 断裂 3 修复）。"""
    out = _validate_gguf_sentiment_output(_adapter_response(_gguf_content()))
    assert out.output == {
        "sentiment": "Positive",
        "sentiment_score": 0.6,
        "sentiment_conf": 0.7,
        "sentiment_model": "glm-4-air",
        "sentiment_status": "success",
    }
    assert out.metadata["actual_model"] == "glm-4-air"


def test_validate_gguf_output_neutral_zero_score_kept():
    """合法中性 / 零分保留：score=0.0 是业务合法值，不误报缺失（R21 反例）。"""
    out = _validate_gguf_sentiment_output(
        _adapter_response(
            _gguf_content(
                results=[
                    {"text_id": "0", "label": "中性", "probabilities": [0.2, 0.6, 0.2], "score": 0.0, "confidence": 0.6}
                ]
            )
        )
    )
    assert out.output["sentiment"] == "Neutral"
    assert out.output["sentiment_score"] == 0.0
    assert out.output["sentiment_conf"] == 0.6


def test_validate_gguf_output_partial_status_transparent():
    """partial 终态透传（部分失败不伪装成功），仍按 text_id=0 取条目。"""
    out = _validate_gguf_sentiment_output(
        _adapter_response(
            _gguf_content(
                status="partial",
                results=[
                    {
                        "text_id": "0",
                        "label": "利空",
                        "probabilities": [0.7, 0.2, 0.1],
                        "score": -0.6,
                        "confidence": 0.7,
                    }
                ],
            )
        )
    )
    assert out.output["sentiment"] == "Negative"
    assert out.output["sentiment_score"] == -0.6
    assert out.output["sentiment_status"] == "partial"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), "0.6", None, True])
def test_validate_gguf_output_bad_number_none_keeps_label(bad):
    """数值坏值（NaN/Inf/类型坏/缺失/bool）归 None，不因数值列坏而丢弃有效 label（R21）。"""
    out = _validate_gguf_sentiment_output(
        _adapter_response(
            _gguf_content(
                results=[
                    {"text_id": "0", "label": "利好", "probabilities": [0.1, 0.2, 0.7], "score": bad, "confidence": bad}
                ]
            )
        )
    )
    assert out.output["sentiment"] == "Positive"
    assert out.output["sentiment_score"] is None
    assert out.output["sentiment_conf"] is None


@pytest.mark.parametrize(
    "content",
    [
        None,
        "not-json",
        "[1, 2]",
        json.dumps({"status": "unavailable", "results": [{"text_id": "0", "label": "利好"}]}),
        json.dumps({"status": "success"}),
        json.dumps({"status": "success", "results": []}),
        json.dumps({"status": "success", "results": [{"text_id": "0", "label": "上涨", "score": 0.6}]}),
        json.dumps({"status": "success", "results": [{"text_id": "0", "score": 0.6}]}),
    ],
    ids=[
        "empty-content",
        "invalid-json",
        "non-dict-payload",
        "invalid-status",
        "results-missing",
        "results-empty",
        "unknown-label",
        "label-missing",
    ],
)
def test_validate_gguf_output_invalid_raises(content):
    """契约破坏（status/results/label 不合法）→ 抛错切候选，错误以 "sentiment output:" 前缀承载。"""
    with pytest.raises(ModelOutputValidationError) as excinfo:
        _validate_gguf_sentiment_output(_adapter_response(content))
    assert str(excinfo.value).startswith("sentiment output:")


def test_validate_sentiment_output_dual_protocol_routing():
    """双协议分流：LLM 顶层 sentiment 协议不经 GGUF 分支（results 键缺失即原逻辑）。"""
    out = _validate_sentiment_output(_adapter_response(json.dumps({"sentiment": "Negative"})))
    assert out.output == {"sentiment": "Negative"}


def test_validate_sentiment_output_results_key_no_text_id_zero_raises():
    """含 results 键即分流至 GGUF 校验器：顶层 sentiment 不构成兜底，text_id=0 缺失即抛错。"""
    content = json.dumps(
        {
            "status": "success",
            "sentiment": "Positive",
            "results": [{"text_id": "1", "label": "利空", "score": -0.6, "confidence": 0.7}],
        },
        ensure_ascii=False,
    )
    with pytest.raises(ModelOutputValidationError) as excinfo:
        _validate_sentiment_output(_adapter_response(content))
    assert str(excinfo.value) == "sentiment output: text_id=0 result missing"


def test_validate_gguf_output_non_dict_entry_raises():
    """results 含非对象条目且无 text_id=0 条目 → 抛错切候选（无任何兜底映射）。"""
    content = json.dumps({"status": "success", "results": [1, 2]})
    with pytest.raises(ModelOutputValidationError) as excinfo:
        _validate_gguf_sentiment_output(_adapter_response(content))
    assert str(excinfo.value) == "sentiment output: text_id=0 result missing"


@pytest.mark.parametrize(
    "results",
    [
        [{"text_id": "1", "label": "利空", "probabilities": [0.7, 0.2, 0.1], "score": -0.6, "confidence": 0.7}],
        [{"label": "利好", "probabilities": [0.1, 0.2, 0.7], "score": 0.6, "confidence": 0.7}],
        [{"text_id": 0, "label": "利好", "probabilities": [0.1, 0.2, 0.7], "score": 0.6, "confidence": 0.7}],
    ],
    ids=["other-text-id-only", "text-id-missing", "text-id-int-zero"],
)
def test_validate_gguf_output_without_text_id_zero_raises(results):
    """本请求 text_id=0 条目缺失（其他 ID / 缺 ID / 类型不符）→ 抛错，不把其他条目当本新闻情绪。"""
    with pytest.raises(ModelOutputValidationError) as excinfo:
        _validate_gguf_sentiment_output(_adapter_response(json.dumps({"status": "success", "results": results})))
    assert str(excinfo.value) == "sentiment output: text_id=0 result missing"


def test_validate_gguf_output_selects_text_id_zero():
    """多批次混排按 text_id=0 取本请求条目（单请求单文本契约），不取其他批次。"""
    content = json.dumps(
        {
            "status": "success",
            "results": [
                {"text_id": "1", "label": "利空", "probabilities": [0.7, 0.2, 0.1], "score": -0.6, "confidence": 0.7},
                {"text_id": "0", "label": "利好", "probabilities": [0.1, 0.2, 0.7], "score": 0.6, "confidence": 0.7},
            ],
        },
        ensure_ascii=False,
    )
    out = _validate_gguf_sentiment_output(_adapter_response(content))
    assert out.output["sentiment"] == "Positive"
    assert out.output["sentiment_score"] == 0.6


# ---------------------------------------------------------------------------
# classify_news 新链分支
# ---------------------------------------------------------------------------


async def test_dispatch_unavailable_falls_back_to_legacy(monkeypatch):
    _patch_env(monkeypatch, None)
    classifier, svc = _service()

    result = await classifier.classify_news("央行宣布降准")

    svc._chat_completion.assert_awaited_once()
    assert result["category_L1"] == "finance"
    # 旧链返回不带新链字段
    assert "sentiment_status" not in result


async def test_bundled_success_single_request(monkeypatch):
    dispatch = _patch_env(monkeypatch, _dispatch())
    classifier, svc = _service()
    dispatch.executor.execute = AsyncMock(return_value=_succeeded_result(_bundled_json()))

    result = await classifier.classify_news("央行宣布降准")

    # 计量一次：仅一次统一请求，旧链不触发
    dispatch.executor.execute.assert_awaited_once()
    svc._chat_completion.assert_not_awaited()

    request = dispatch.executor.execute.await_args.args[0]
    assert request.scenario_id == _SCENARIO_ID
    assert request.task_id == "topic"
    assert request.payload["json_mode"] is True
    # P1-3：bundled 联合输出携带结构化 schema。
    assert request.payload["response_schema"] is NewsBundledOutput
    assert "TOPIC_PROMPT" in request.payload["system_prompt"]
    assert request.payload["prompt"].startswith("央行宣布降准")
    # deadline = loop.time() + total_timeout_seconds
    assert request.deadline > asyncio.get_running_loop().time()

    assert result["category_L1"] == "finance"
    assert result["sentiment"] == "Positive"
    assert result["sentiment_status"] == "success"
    assert result["sentiment_source"] == "bundled"
    meta = result["execution_metadata"]
    assert meta["invocation_id"]
    assert meta["route_revision"] == 3
    assert meta["connection_id"] == "conn-1"
    assert meta["actual_model"] == "glm-4-air"
    assert meta["usage_status"] == "reported"


async def test_bundled_topic_ok_sentiment_unavailable(monkeypatch):
    dispatch = _patch_env(monkeypatch, _dispatch())
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(return_value=_succeeded_result(_bundled_json(sentiment=None)))

    result = await classifier.classify_news("央行宣布降准")

    assert result["category_L1"] == "finance"
    assert result["sentiment"] is None
    assert result["sentiment_status"] == "unavailable"
    assert result["sentiment_source"] == "bundled"


async def test_bundled_all_candidates_failed(monkeypatch):
    dispatch = _patch_env(monkeypatch, _dispatch())
    classifier, svc = _service()
    dispatch.executor.execute = AsyncMock(return_value=_failed_result())

    result = await classifier.classify_news("央行宣布降准")

    assert result["category"] == "unknown" or result.get("category_L1") is None
    assert result["sentiment"] is None
    assert result["sentiment_status"] == "unavailable"
    assert "error" in result


async def test_text_truncated_before_dispatch(monkeypatch):
    dispatch = _patch_env(monkeypatch, _dispatch())
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(return_value=_succeeded_result(_bundled_json()))

    await classifier.classify_news("x" * (NEWS_TEXT_MAX_LEN + 100))

    request = dispatch.executor.execute.await_args.args[0]
    assert len(request.payload["prompt"]) == NEWS_TEXT_MAX_LEN


# ---------------------------------------------------------------------------
# dedicated 模式
# ---------------------------------------------------------------------------


async def test_dedicated_topic_and_sentiment_both_success(monkeypatch):
    dispatch = _patch_env(monkeypatch, _dispatch(mode="dedicated"))
    classifier, _svc = _service()

    results = [
        _succeeded_result(_bundled_json(sentiment=None)),  # topic 请求（纯主题 prompt）
        ScenarioExecutionResult(
            scenario_id=_SCENARIO_ID,
            invocation_id="inv-2",
            status="succeeded",
            outputs=(ScenarioOutput(output={"sentiment": "Negative"}),),
            candidate_decisions=(
                CandidateDecision(
                    task_id="sentiment",
                    candidate_index=0,
                    connection_id="conn-9",
                    decision="succeeded",
                    reason="ok",
                ),
            ),
            actual_usage=(),
        ),
    ]
    dispatch.executor.execute = AsyncMock(side_effect=results)

    result = await classifier.classify_news("央行宣布降准")

    assert dispatch.executor.execute.await_count == 2
    topic_req, sentiment_req = [call.args[0] for call in dispatch.executor.execute.await_args_list]
    assert topic_req.task_id == "topic"
    assert sentiment_req.task_id == "sentiment"
    # P1-3：dedicated 主题 / 情绪子任务各携带对应 schema。
    assert topic_req.payload["response_schema"] is NewsTopicOutput
    assert sentiment_req.payload["response_schema"] is NewsSentimentOutput
    assert result["category_L1"] == "finance"
    assert result["sentiment"] == "Negative"
    assert result["sentiment_status"] == "success"
    assert result["sentiment_source"] == "dedicated:llm"
    assert result["execution_metadata"]["invocation_id"]


async def test_dedicated_topic_fail_sentiment_kept(monkeypatch):
    """主题失败不丢掉已成功情绪（§8.1 dedicated 独立语义）。"""
    dispatch = _patch_env(monkeypatch, _dispatch(mode="dedicated"))
    classifier, _svc = _service()

    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _failed_result(),
            ScenarioExecutionResult(
                scenario_id=_SCENARIO_ID,
                invocation_id="inv-2",
                status="succeeded",
                outputs=(ScenarioOutput(output={"sentiment": "Neutral"}),),
                candidate_decisions=(),
                actual_usage=(),
            ),
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert result["sentiment"] == "Neutral"
    assert result["sentiment_status"] == "success"
    assert result["sentiment_source"] == "dedicated:llm"
    assert result.get("category") == "unknown"


async def test_dedicated_sentiment_fail_topic_kept(monkeypatch):
    """情绪失败不重跑主题；主题结果保留，sentiment 缺失（R21）。"""
    dispatch = _patch_env(monkeypatch, _dispatch(mode="dedicated"))
    classifier, _svc = _service()

    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment=None)),
            _failed_result(),
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert dispatch.executor.execute.await_count == 2
    assert result["category_L1"] == "finance"
    assert result["sentiment"] is None
    assert result["sentiment_status"] == "unavailable"


async def test_bundled_sentiment_uuid_invocation_unique(monkeypatch):
    dispatch = _patch_env(monkeypatch, _dispatch())
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(return_value=_succeeded_result(_bundled_json()))

    r1 = await classifier.classify_news("第一条")
    r2 = await classifier.classify_news("第二条")

    assert r1["execution_metadata"]["invocation_id"] != r2["execution_metadata"]["invocation_id"]
    assert uuid.UUID(r1["execution_metadata"]["invocation_id"])  # hex 形态合法


# ---------------------------------------------------------------------------
# dedicated 修复回归（检视 D1/D2/D3）
# ---------------------------------------------------------------------------


async def test_dedicated_sentiment_uses_subroute_candidates(monkeypatch):
    """D1：sentiment 请求使用 task_routes.sentiment.candidates 独立子路由快照。"""
    dispatch = _patch_env(monkeypatch, _dispatch(mode="dedicated"))
    classifier, _svc = _service()

    results = [
        _succeeded_result(_bundled_json(sentiment=None)),
        ScenarioExecutionResult(
            scenario_id=_SCENARIO_ID,
            invocation_id="inv-2",
            status="succeeded",
            outputs=(ScenarioOutput(output={"sentiment": "Negative"}),),
            candidate_decisions=(),
            actual_usage=(),
        ),
    ]
    dispatch.executor.execute = AsyncMock(side_effect=results)

    await classifier.classify_news("央行宣布降准")

    topic_call, sentiment_call = dispatch.executor.execute.await_args_list
    sentiment_req, sentiment_snap = sentiment_call.args[0], sentiment_call.args[1]
    assert sentiment_req.task_id == "sentiment"
    route = sentiment_snap.routes[0]
    assert route["scenario_id"] == _SCENARIO_ID
    assert [c["connection_id"] for c in route["candidates"]] == ["conn-9"]
    assert route["candidates"][0]["task_id"] == "sentiment"
    # 子路由快照仅替换 routes，connections 与分派快照共享
    assert sentiment_snap.connections == topic_call.args[1].connections
    # 主题请求仍走分派快照原路由
    assert [c["connection_id"] for c in topic_call.args[1].routes[0]["candidates"]] == ["conn-1"]
    # F16：子快照候选继承主路由冻结的预算身份（同 dispatch 同政策）
    base_cand = topic_call.args[1].routes[0]["candidates"][0]
    sub_cand = route["candidates"][0]
    assert "budget_amount_cny" not in sub_cand
    assert sub_cand["budget_limit_cny"] == base_cand["budget_limit_cny"]
    assert sub_cand["budget_policy_snapshot"] == base_cand["budget_policy_snapshot"]


async def test_dedicated_sentiment_subroute_preserves_route_policy(monkeypatch):
    """D13-001：情绪子路由快照继承主路由冻结策略（0 重试 / 禁用备用），两路径同构。

    修复前子路由 dict 只带 scenario_id/route_revision/candidates，Executor 解包
    transient_retries / fallback_enabled 缺失即回退默认——用户策略静默失效。
    """
    dispatch = _patch_env(
        monkeypatch,
        _dispatch(mode="dedicated"),
        transient_retries=0,
        fallback_enabled=False,
    )
    classifier, _svc = _service()

    results = [
        _succeeded_result(_bundled_json(sentiment=None)),
        ScenarioExecutionResult(
            scenario_id=_SCENARIO_ID,
            invocation_id="inv-2",
            status="succeeded",
            outputs=(ScenarioOutput(output={"sentiment": "Negative"}),),
            candidate_decisions=(),
            actual_usage=(),
        ),
    ]
    dispatch.executor.execute = AsyncMock(side_effect=results)

    await classifier.classify_news("央行宣布降准")

    topic_snap = dispatch.executor.execute.await_args_list[0].args[1]
    sentiment_snap = dispatch.executor.execute.await_args_list[1].args[1]
    expected_fields = {
        "scenario_id",
        "route_revision",
        "candidates",
        "transient_retries",
        "fallback_enabled",
        "total_timeout_seconds",
    }
    for snap in (topic_snap, sentiment_snap):
        route = snap.routes[0]
        assert set(route) == expected_fields
        assert route["transient_retries"] == 0
        assert route["fallback_enabled"] is False
        assert route["total_timeout_seconds"] == 45.0
    # 主路由与情绪子路由策略一致（同一次请求同版冻结，不复用默认值）
    assert topic_snap.routes[0]["transient_retries"] == sentiment_snap.routes[0]["transient_retries"]
    assert topic_snap.routes[0]["fallback_enabled"] == sentiment_snap.routes[0]["fallback_enabled"]


async def test_dedicated_sentiment_candidates_carry_authorization_identity(monkeypatch):
    """F01 授权链身份：sentiment 子路由候选必须携带 purpose 与规范化外发目标。

    真实执行链 authorize_attempt 对空 purpose 无条件拒绝、外发候选空目标拒绝
    （SEC-01 契约）；候选缺失授权身份将使 dedicated 情绪子任务全候选失败。
    """
    dispatch = _patch_env(
        monkeypatch,
        _dispatch(mode="dedicated"),
        connections=(
            {"connection_id": "conn-9", "api_base": "https://Sentinel.Example.COM"},
            {"connection_id": "conn-local", "api_base": None},
        ),
    )
    assert dispatch is not None
    classifier, _svc = _service()

    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment=None)),
            ScenarioExecutionResult(
                scenario_id=_SCENARIO_ID,
                invocation_id="inv-2",
                status="succeeded",
                outputs=(ScenarioOutput(output={"sentiment": "Neutral"}),),
                candidate_decisions=(),
                actual_usage=(),
            ),
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert result["sentiment_source"] == "dedicated:llm"
    cand = dispatch.executor.execute.await_args_list[1].args[1].routes[0]["candidates"][0]
    assert cand["connection_id"] == "conn-9"
    # 授权身份两键齐备：用途域 + 规范化目标（混合大小写 api_base 归一，与主路由同构）
    assert cand["purpose"] == "news_annotation"
    assert cand["target_fingerprint"] == "https://sentinel.example.com:443"


async def test_no_sentiment_key_defaults_to_dedicated(monkeypatch):
    """D2：无 sentiment 键 → dedicated（方案 §2.1：bundled iff mode=="bundled"）。"""
    dispatch = _dispatch()
    dispatch.task_routes.clear()  # 原地清空：_patch_env 捕获的 route 字典与分派快照同源
    _patch_env(monkeypatch, dispatch)
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(
        side_effect=[_succeeded_result(_bundled_json(sentiment=None)), _failed_result()]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert dispatch.executor.execute.await_count == 2
    assert result["category_L1"] == "finance"
    assert result["sentiment"] is None
    assert result["sentiment_status"] == "unavailable"


async def test_dedicated_reuse_bundled_on_chain_unavailable(monkeypatch):
    """D3：专用链整体不可用 + 主题响应携带合法联合情绪 → reuse_bundled 显式降级。"""
    dispatch = _patch_env(monkeypatch, _dispatch(mode="dedicated"))
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment="Positive")),  # 主题响应携带合法联合情绪
            _failed_result(),  # sentiment 链整体不可用（upstream 5xx）
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert result["sentiment"] == "Positive"
    assert result["sentiment_status"] == "success"
    assert result["sentiment_source"] == "reuse_bundled"


@pytest.mark.parametrize("bundled_sentiment", ["Positive", None])
async def test_dedicated_reuse_disabled_by_config(monkeypatch, bundled_sentiment):
    """M27-01：显式 reuse_bundled_sentiment=False 禁止复用，即使联合情绪合法。"""
    dispatch = _dispatch(mode="dedicated")
    dispatch.task_routes["sentiment"]["reuse_bundled_sentiment"] = False
    _patch_env(monkeypatch, dispatch)
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment=bundled_sentiment)),
            _failed_result(),
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert dispatch.executor.execute.await_count == 2
    assert result["sentiment"] is None
    assert result["sentiment_status"] == "unavailable"
    assert result["sentiment_source"] == "dedicated:llm"


async def test_dedicated_reuse_defaults_true_when_config_key_missing(monkeypatch):
    """M27-01：旧快照缺键时保持默认 True（读兼容），既有降级复用不受影响。"""
    dispatch = _dispatch(mode="dedicated")
    dispatch.task_routes["sentiment"].pop("reuse_bundled_sentiment")
    _patch_env(monkeypatch, dispatch)
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment="Positive")),
            _failed_result(),
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert result["sentiment"] == "Positive"
    assert result["sentiment_status"] == "success"
    assert result["sentiment_source"] == "reuse_bundled"


@pytest.mark.parametrize("reuse_value", [0, 1, "true", None])
async def test_dedicated_reuse_requires_strict_bool(monkeypatch, reuse_value):
    """M27-01：非 bool 畸形值不得按 truthiness 放行（严格 is True）。"""
    dispatch = _dispatch(mode="dedicated")
    dispatch.task_routes["sentiment"]["reuse_bundled_sentiment"] = reuse_value
    _patch_env(monkeypatch, dispatch)
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment="Positive")),
            _failed_result(),
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert result["sentiment"] is None
    assert result["sentiment_status"] == "unavailable"
    assert result["sentiment_source"] == "dedicated:llm"


async def test_dedicated_reuse_disabled_does_not_override_sentiment_success(monkeypatch):
    """M27-01：开关仅约束降级复用，不得影响专用情绪成功分支。"""
    dispatch = _dispatch(mode="dedicated")
    dispatch.task_routes["sentiment"]["reuse_bundled_sentiment"] = False
    _patch_env(monkeypatch, dispatch)
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment=None)),
            ScenarioExecutionResult(
                scenario_id=_SCENARIO_ID,
                invocation_id="inv-2",
                status="succeeded",
                outputs=(ScenarioOutput(output={"sentiment": "Negative"}),),
                candidate_decisions=(),
                actual_usage=(),
            ),
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert result["sentiment"] == "Negative"
    assert result["sentiment_status"] == "success"
    assert result["sentiment_source"] == "dedicated:llm"


async def test_dedicated_reuse_disabled_invalid_output_no_reuse(monkeypatch):
    """M27-01：开关为 False 且 invalid_output 耗尽 → 仍保持缺失不回填（R21）。"""
    dispatch = _dispatch(mode="dedicated")
    dispatch.task_routes["sentiment"]["reuse_bundled_sentiment"] = False
    _patch_env(monkeypatch, dispatch)
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment="Positive")),
            ScenarioExecutionResult(
                scenario_id=_SCENARIO_ID,
                invocation_id="inv-2",
                status="failed",
                outputs=(),
                candidate_decisions=(
                    CandidateDecision(
                        task_id="sentiment",
                        candidate_index=0,
                        connection_id="conn-9",
                        decision="switched",
                        reason="output validation failed: ModelOutputValidationError",
                    ),
                ),
                actual_usage=(),
            ),
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert result["sentiment"] is None
    assert result["sentiment_status"] == "unavailable"
    assert result["sentiment_source"] == "dedicated:llm"


async def test_dedicated_reuse_disabled_topic_failure_no_reuse(monkeypatch):
    """M27-01：主题失败时无联合情绪可复用，开关为 False 保持缺失。"""
    dispatch = _dispatch(mode="dedicated")
    dispatch.task_routes["sentiment"]["reuse_bundled_sentiment"] = False
    _patch_env(monkeypatch, dispatch)
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(side_effect=[_failed_result(), _failed_result()])

    result = await classifier.classify_news("央行宣布降准")

    assert dispatch.executor.execute.await_count == 2
    assert result.get("category") == "unknown"
    assert result["sentiment"] is None
    assert result["sentiment_status"] == "unavailable"
    assert result["sentiment_source"] == "dedicated:llm"


async def test_dedicated_invalid_output_exhausted_no_reuse(monkeypatch):
    """D3：invalid_output 耗尽 → 保持缺失不回填（R21），即使主题响应有合法联合情绪。"""
    dispatch = _patch_env(monkeypatch, _dispatch(mode="dedicated"))
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment="Positive")),
            ScenarioExecutionResult(
                scenario_id=_SCENARIO_ID,
                invocation_id="inv-2",
                status="failed",
                outputs=(),
                candidate_decisions=(
                    CandidateDecision(
                        task_id="sentiment",
                        candidate_index=0,
                        connection_id="conn-9",
                        decision="switched",
                        reason="output validation failed: ModelOutputValidationError",
                    ),
                ),
                actual_usage=(),
            ),
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert result["sentiment"] is None
    assert result["sentiment_status"] == "unavailable"
    assert result["sentiment_source"] == "dedicated:llm"


async def test_dedicated_invalid_joint_sentiment_not_reused(monkeypatch):
    """R21：主题响应的非法情绪值（存量失败标记 neutral）不作复用来源。"""
    dispatch = _patch_env(monkeypatch, _dispatch(mode="dedicated"))
    classifier, _svc = _service()
    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment="neutral")),  # 非法值 → validator 归 None
            _failed_result(),
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert result["sentiment"] is None
    assert result["sentiment_status"] == "unavailable"


# ---------------------------------------------------------------------------
# F24：dedicated gguf_sentiment 全链路（断裂 2 payload 协议 + 数值透传）
# ---------------------------------------------------------------------------


async def test_dedicated_gguf_full_chain_numbers_passthrough(monkeypatch):
    """F24：dedicated gguf_sentiment 候选——payload texts 协议 + 五键数值透传 + gguf 溯源。

    断裂 2：sentiment 请求 payload 携带 texts: [text]（gguf_sentiment adapter
    校验该键；litellm_chat 候选忽略）；断裂 3/4：校验器产出的数值三列与
    sentiment_status 经 ScenarioOutput 透传到 classify_news 结果。
    """
    dispatch = _patch_env(
        monkeypatch,
        _dispatch(mode="dedicated"),
        connections=(
            {"connection_id": "conn-1"},
            {"connection_id": "conn-9", "adapter_kind": "gguf_sentiment"},
        ),
    )
    classifier, _svc = _service()

    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment=None)),  # topic 请求（纯主题 prompt）
            ScenarioExecutionResult(
                scenario_id=_SCENARIO_ID,
                invocation_id="inv-2",
                status="succeeded",
                outputs=(
                    ScenarioOutput(
                        output={
                            "sentiment": "Positive",
                            "sentiment_score": 0.6,
                            "sentiment_conf": 0.7,
                            "sentiment_model": "finbert2-base",
                            "sentiment_status": "success",
                        },
                        metadata={"actual_model": "finbert2-base"},
                    ),
                ),
                candidate_decisions=(
                    CandidateDecision(
                        task_id="sentiment",
                        candidate_index=0,
                        connection_id="conn-9",
                        decision="succeeded",
                        reason="ok",
                    ),
                ),
                actual_usage=(),
            ),
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert dispatch.executor.execute.await_count == 2
    sentiment_req = dispatch.executor.execute.await_args_list[1].args[0]
    # 断裂 2：payload texts 协议（gguf_sentiment adapter 校验入口）
    assert sentiment_req.payload["texts"] == ["央行宣布降准"]
    # 数值三列 + 状态 + 溯源透传（断裂 3/4）
    assert result["sentiment"] == "Positive"
    assert result["sentiment_score"] == 0.6
    assert result["sentiment_conf"] == 0.7
    assert result["sentiment_model"] == "finbert2-base"
    assert result["sentiment_status"] == "success"
    assert result["sentiment_source"] == "dedicated:gguf"


async def test_dedicated_gguf_partial_numbers_kept(monkeypatch):
    """F24：partial 状态下有效条目数值照常透传，状态不伪装 success（部分失败诚实呈现）。"""
    dispatch = _patch_env(
        monkeypatch,
        _dispatch(mode="dedicated"),
        connections=(
            {"connection_id": "conn-1"},
            {"connection_id": "conn-9", "adapter_kind": "gguf_sentiment"},
        ),
    )
    classifier, _svc = _service()

    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment=None)),
            ScenarioExecutionResult(
                scenario_id=_SCENARIO_ID,
                invocation_id="inv-2",
                status="succeeded",
                outputs=(
                    ScenarioOutput(
                        output={
                            "sentiment": "Neutral",
                            "sentiment_score": None,
                            "sentiment_conf": None,
                            "sentiment_model": "finbert2-base",
                            "sentiment_status": "partial",
                        },
                        metadata={"actual_model": "finbert2-base"},
                    ),
                ),
                candidate_decisions=(
                    CandidateDecision(
                        task_id="sentiment",
                        candidate_index=0,
                        connection_id="conn-9",
                        decision="succeeded",
                        reason="ok",
                    ),
                ),
                actual_usage=(),
            ),
        ]
    )

    result = await classifier.classify_news("央行宣布降准")

    assert result["sentiment"] == "Neutral"
    assert result["sentiment_score"] is None
    assert result["sentiment_conf"] is None
    assert result["sentiment_status"] == "partial"
    assert result["sentiment_source"] == "dedicated:gguf"


async def test_dedicated_sentiment_shares_frozen_deadline(monkeypatch):
    """F29：dedicated 情绪子任务与主题共享同一入口冻结绝对 deadline。

    原实现另起完整 ``total_timeout_seconds``——主题 + 情绪两子任务各得一份总额度
    时限；修复后情绪复用主题的冻结截止，总时限不翻倍。
    """
    dispatch = _patch_env(monkeypatch, _dispatch(mode="dedicated"))
    classifier, _svc = _service()

    dispatch.executor.execute = AsyncMock(
        side_effect=[
            _succeeded_result(_bundled_json(sentiment=None)),
            _failed_result(),
        ]
    )

    await classifier.classify_news("央行宣布降准")

    topic_call, sentiment_call = dispatch.executor.execute.await_args_list
    assert topic_call.args[0].task_id == "topic"
    assert sentiment_call.args[0].task_id == "sentiment"
    # 同一冻结绝对截止（单调时钟值，非各任务独立起算的超时秒数）
    assert sentiment_call.args[0].deadline == topic_call.args[0].deadline


# ---------------------------------------------------------------------------
# R2-07：旧链云端回退结构化输出契约（NewsLegacyOutput）
# ---------------------------------------------------------------------------


def _legacy_chat_side_effect(content: str):
    """旧链 mock：local 不可用 → cloud 返回给定 JSON 字符串。"""

    async def _chat(messages, **kwargs):
        if kwargs.get("provider") == "local":
            raise RuntimeError("local model not configured")
        return json.loads(content)

    return _chat


async def test_legacy_default_prompt_cloud_fallback_carries_schema(monkeypatch):
    """默认 prompt → 云端回退携带 NewsLegacyOutput（local 分支不携带）。"""
    _patch_env(monkeypatch, None)
    monkeypatch.setattr(
        "services.ai_service.ConfigHandler.get_ai_news_prompt",
        staticmethod(lambda: DEFAULT_NEWS_PROMPT),
    )
    classifier, svc = _service()
    svc._chat_completion = AsyncMock(
        side_effect=_legacy_chat_side_effect(
            '{"category_L1": "finance", "category_L2": "macro_policy", "sentiment": "Positive", "emoji": "🏦"}'
        )
    )

    result = await classifier.classify_news("央行宣布降准")

    local_call, cloud_call = svc._chat_completion.await_args_list
    assert "response_schema" not in local_call.kwargs
    assert cloud_call.kwargs["provider"] == "cloud"
    assert cloud_call.kwargs["purpose"] == "news"
    assert cloud_call.kwargs["response_schema"] is NewsLegacyOutput
    # emoji 不再被 strict schema 的 additionalProperties:false 挡掉
    assert result["emoji"] == "🏦"


async def test_legacy_custom_prompt_skips_schema(monkeypatch):
    """自定义 ai_news_prompt → 不下发定制 schema（输出字段未知，保持存量 json_object）。"""
    _patch_env(monkeypatch, None)  # get_ai_news_prompt 被 patch 为 "TOPIC_PROMPT"
    classifier, svc = _service()
    svc._chat_completion = AsyncMock(side_effect=_legacy_chat_side_effect('{"category_L1": "finance"}'))

    await classifier.classify_news("央行宣布降准")

    cloud_call = svc._chat_completion.await_args_list[-1]
    assert cloud_call.kwargs["provider"] == "cloud"
    assert cloud_call.kwargs["response_schema"] is None


def test_legacy_schema_declares_emoji_but_bundled_does_not():
    """陷阱锁定：默认 prompt 要求 emoji，NewsBundledOutput 无该键，旧链契约必须显式声明。"""
    assert "emoji" not in NewsBundledOutput.model_fields
    assert NewsLegacyOutput.model_fields["emoji"].default == "📰"
    assert "emoji" in NewsLegacyOutput.model_json_schema()["properties"]


# ---------------------------------------------------------------------------
# D5-07：分类失败字典与标签持久化守卫（服务层不得把失败字典当真值）
# ---------------------------------------------------------------------------


class TestClassificationCompletenessGuard:
    """news_classifier 失败出口（category=unknown + error）不得被当作 AI 成功。"""

    def test_scenario_failure_dict_is_not_complete(self):
        """新链全失败出口（_scenario_failure_result）不是可持久化的分类结果。"""
        failure = {
            "category": "unknown",
            "sentiment": None,
            "sentiment_status": "unavailable",
            "sentiment_source": "dedicated:llm",
            "error": "all candidates failed",
            "execution_metadata": {"invocation_id": "inv-1"},
        }
        assert _coerce_ai_category_code(failure) is None

    def test_legacy_chain_failure_dict_is_not_complete(self):
        """旧链全供应商失败返回 {"category": "unknown", "error": ...} → 未完成。"""
        assert _coerce_ai_category_code({"category": "unknown", "sentiment": "neutral", "error": "boom"}) is None

    def test_parsed_success_result_yields_language_neutral_code(self):
        """_parse_news_result 成功结果保留原始 L1/L2 码，可映射为语言无关标签码。"""
        parsed = {
            "category": "金融核心-贵金属",
            "category_L1": "finance",
            "category_L2": "precious_metals",
            "sentiment": "Positive",
            "emoji": "🥇",
        }
        assert _coerce_ai_category_code(parsed) == "finance.precious_metals"
