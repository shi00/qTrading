"""S3 ScenarioExecutor 单测（模型统一.md §6.2 / ADR-0014 §6.1，方案 D7）。

覆盖：
- 单候选成功链路：authorize → mark_dispatched → 适配器 → validate → succeeded；
- 首候选失败切换第二候选（candidate_decisions 含 switched）；
- 全候选失败 → status=failed；
- 冷却中候选 skipped（30s 冷却，loop-local，R11）；
- validate_output 失败按失败表格切换；
- 同候选重试：默认 1 次（首次 + 1 重试 = 2 次调用）、上限 2 次；
- CancelledError 始终传播（R2），不包装为失败；
- F19 取消边界受限清理：取消时提交 cancelled 终态（不停留 dispatched）——
  外发已开始不携带预留 ID（R21 收费未知不记 settled），外发未开始携带预留
  token（F23 背书 + settled）；在途终态幂等重提交；清理失败 / 超时不阻断传播；
- F19 归属元数据派发时点固化（month 冻结，不事后重算）；
- F34 落账元数据：task_id 用请求真实子任务标识（非分派器 scene ID 占位）、
  终态携带真实尝试耗时（预留 / attempt 行 / 元数据同源）；
- deadline 耗尽停止遍历；
- 有限额费用型在 mark_dispatched persisted=False 时禁止派发（D5）；
- 并发上限：同连接 concurrency_limit=1 时并发 execute 串行；上限热更新即时生效；
- F26 连接资格门控：禁用 / 已确认不支持任务的连接派发前淘汰（零调用 +
  rejected + 原因），unknown / 证据缺失不门控；
- F16 父请求与预算预留：invocation 先于候选遍历建立；逐候选 try_reserve →
  mark_dispatched → authorize → begin_attempt 顺序；费用型预留被拒 / 账本
  不可用零出站；usage_only 降级；预留 ID 贯穿 attempt_row / 终态。
- 必需登记失败 0 出站（DD SQ-02/F27）：begin_attempt persisted=False →
  adapter 零调用 + failed 终态（活跃预留 F23 背书收敛）+ halt 候选遍历，
  usage_only 同样零出站（NULL 金额预留已登记时同样背书补记）。
"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import dataclasses

import pytest

from core.errors import AIContentRefusedError, AIProviderParamsRejectedError
from core.i18n import Message
from core.model_management_types import (
    AdapterResponse,
    AssistantToolCall,
    AttemptContext,
    ChatMessage,
    ChatTurnRequest,
    ExecutionSnapshot,
    FunctionToolSpec,
    ImageContentPart,
    InferenceRequest,
    NormalizedLLMUsage,
    ResolvedConnection,
    TextContentPart,
    ValidatedBusinessOutput,
)
from core.model_management_types import PersistenceOutcome
from services.ai_service.connection_pricing import ConnectionPricing
from services.ai_service.scenario_executor import (
    ScenarioExecutor,
    ScenarioOutput,
    _CANCEL_CLEANUP_MARGIN_S,
    _CANCEL_CLEANUP_TIMEOUT_S,
    _LOOP_STATE_KEY,
    _LoopState,
    _chat_estimation_payload,
    _classify_adapter_failure,
    _estimate_reservation_amount,
    _parse_retry_after_seconds,
    _adapter_failure_reason,
)
from services.ai_service.usage_recorder import _DEFAULT_SETTLE_TIMEOUT_S, ReservationOutcome, UsageRecorder
from utils.loop_local import get_loop_local

pytestmark = pytest.mark.unit


def _remote_conn(connection_id: str = "conn-remote", concurrency: int = 4) -> ResolvedConnection:
    return ResolvedConnection(
        connection_id=connection_id,
        connection_revision=1,
        adapter_kind="litellm_chat",
        provider="zhipu",
        model="glm-4-air",
        api_base=None,
        adapter_options={"temperature": 0.2},
        context_window=8192,
        concurrency_limit=concurrency,
        credential_ref="keyring:item",
        credential_version="v1",
    )


def _candidate(index: int, connection_id: str, task_id: str = "sentiment") -> dict:
    return {
        "candidate_index": index,
        "task_id": task_id,
        "connection_id": connection_id,
        "target_fingerprint": "fp-1",
        "purpose": "sentiment",
    }


def _snapshot(candidates: tuple[dict, ...], connections: tuple[ResolvedConnection | dict, ...]) -> ExecutionSnapshot:
    # 快照 connections 契约为 mapping（S2 快照形态），经 asdict 模拟生产序列化形态；
    # F26：允许直接传入携带资格证据（enabled / capabilities）的原始 mapping。
    serialized = tuple(dataclasses.asdict(c) if isinstance(c, ResolvedConnection) else dict(c) for c in connections)
    return ExecutionSnapshot(
        snapshot_id="snap-1",
        run_id=None,
        config_revision=5,
        routes=(
            {
                "scenario_id": "news_sentiment",
                "route_revision": 1,
                "candidates": candidates,
            },
        ),
        connections=serialized,
        business_contract_versions={"sentiment": "v1"},
        security_scope_version=1,
        created_at="2026-10-16T00:00:00Z",
    )


# TP16-F01：默认截止必须相对当前事件循环单调时钟构造（不得硬编码绝对秒数）——
# 宿主单调时钟原点 ≥ 硬编码值（如 uptime 超过约 11.6 天）时，正常成功 / 取消
# 用例会在 adapter.invoke 前被判 deadline exhausted。30s 预算覆盖重试与取消清理。
_REQUEST_DEADLINE_BUDGET_S = 30.0


def _request(deadline: float | None = None) -> InferenceRequest:
    if deadline is None:
        deadline = asyncio.get_running_loop().time() + _REQUEST_DEADLINE_BUDGET_S
    return InferenceRequest(
        scenario_id="news_sentiment",
        task_id="sentiment",
        invocation_id="inv-1",
        # litellm 请求 payload 契约键（system_prompt / prompt）：F19 预留金额估算取此
        payload={"system_prompt": "系统提示", "prompt": "测试新闻"},
        deadline=deadline,
    )


def _adapter_ok(content: str = "ok", usage: NormalizedLLMUsage | None = None) -> MagicMock:
    adapter = MagicMock()
    adapter.invoke = AsyncMock(
        return_value=AdapterResponse(
            content=content,
            usage=usage
            or NormalizedLLMUsage(
                input_total_tokens=10,
                uncached_input_tokens=10,
                cache_read_tokens=None,
                cache_write_tokens=None,
                output_tokens=5,
            ),
            actual_model="glm-4-air",
            metadata={},
        )
    )
    return adapter


def _adapter_fail_then_ok(failures: int) -> MagicMock:
    adapter = MagicMock()
    calls = {"n": 0}

    async def _invoke(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= failures:
            # F27：瞬态替身须命中瞬态分类（TimeoutError → classify_error 应重试），
            # 否则新分类下 RuntimeError 落入「不重试可切换」破坏重试语义用例。
            raise TimeoutError("upstream timed out")
        return AdapterResponse(
            content="ok",
            usage=None,
            actual_model="glm-4-air",
            metadata={},
        )

    adapter.invoke = AsyncMock(side_effect=_invoke)
    adapter._invoke_calls = calls
    return adapter


def _recorder_mock(persisted: bool = True) -> MagicMock:
    recorder = MagicMock()
    recorder.observe_usage = MagicMock()
    recorder.ensure_invocation = AsyncMock(
        return_value=PersistenceOutcome(persisted=persisted, error_code=None if persisted else "DB_UNAVAILABLE")
    )
    recorder.try_reserve = AsyncMock(
        return_value=ReservationOutcome(
            persisted=persisted,
            error_code=None if persisted else "DB_UNAVAILABLE",
            reservation=MagicMock() if persisted else None,
        )
    )
    recorder.mark_dispatched = AsyncMock(
        return_value=PersistenceOutcome(persisted=persisted, error_code=None if persisted else "DB_UNAVAILABLE")
    )
    recorder.begin_attempt = AsyncMock(
        return_value=PersistenceOutcome(persisted=persisted, error_code=None if persisted else "DB_UNAVAILABLE")
    )
    recorder.submit_terminal = AsyncMock(
        return_value=PersistenceOutcome(persisted=persisted, error_code=None if persisted else "DB_UNAVAILABLE")
    )
    return recorder


def _fee_candidate(index: int, connection_id: str, task_id: str = "sentiment") -> dict:
    """费用型候选（F16）：dispatch 冻结的限额 / 政策快照（单次金额由执行侧估算，F19）。"""
    return dict(
        _candidate(index, connection_id, task_id),
        budget_limit_cny="50.00",
        budget_policy_snapshot={"monthly_cny_limit": "50.00"},
    )


def _priced_conn(connection_id: str = "conn-remote", concurrency: int = 4) -> dict:
    """带用户计价的远程连接快照（estimate_cost / llm_tokens，F19 预留金额估算）。"""
    conn = dataclasses.asdict(_remote_conn(connection_id, concurrency))
    conn["billing"] = {
        "mode": "estimate_cost",
        "pricing_unit": "llm_tokens",
        "price_source": "user",
        "input_price_per_m": "2.00",
        "output_price_per_m": "8.00",
        "fx_to_cny": "7.2",
    }
    return conn


def _executor(adapter, recorder, *, validate=None, **overrides) -> ScenarioExecutor:
    config_service = MagicMock()
    config_service.authorize_attempt = AsyncMock(
        return_value=MagicMock(attempt_id="att-x", connection_id="conn-remote", security_revision=1, granted_at="t")
    )
    compatibility = MagicMock()
    compatibility.resolve_execution_params = MagicMock(
        return_value=MagicMock(compatible=True, reason=None, resolved_options={"temperature": 0.2})
    )
    kwargs = {
        "config_service": config_service,
        "recorder": recorder,
        "compatibility": compatibility,
        "adapters": {"litellm_chat": adapter},
        "retry_attempts": 1,
        "retry_max_attempts": 2,
        "cooldown_seconds": 30.0,
    }
    kwargs.update(overrides)
    return ScenarioExecutor(**kwargs)


def _validator_ok(response) -> ValidatedBusinessOutput:
    return ValidatedBusinessOutput(output={"label": "中性"}, metadata={})


class TestHappyPath:
    @pytest.mark.asyncio
    async def test_single_candidate_success(self):
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "succeeded"
        assert len(result.outputs) == 1
        # F03：成功出口唯一生产形态为 ScenarioOutput（Mapping 兼容 + 属性协议）
        first = result.outputs[0]
        assert isinstance(first, ScenarioOutput)
        assert first.output == {"label": "中性"}
        assert dict(first) == {"output": {"label": "中性"}, "metadata": first.metadata}
        # Mapping 视图仅两键：未知键显式 KeyError（不伪装缺失，R21 邻域语义）
        with pytest.raises(KeyError) as exc_info:
            first["unknown_key"]
        assert exc_info.value.args[0] == "unknown_key"
        # F03：程序生成溯源保留（模型身份 / 连接身份 / 许可安全修订），模型输出不可伪造
        assert first.metadata["actual_model"] == "glm-4-air"
        assert first.metadata["connection_id"] == "conn-remote"
        assert first.metadata["configured_model"] == "glm-4-air"
        assert first.metadata["scenario_id"] == "news_sentiment"
        assert first.metadata["security_revision"] == 1
        config_service = executor._config_service
        config_service.authorize_attempt.assert_awaited_once()
        # F06：许可请求绑定快照冻结的实际执行凭据版本（非磁盘现值）
        # F01：目标 / 用途取候选携带的分派授权身份；远程连接要求 egress grant
        authorize_args = config_service.authorize_attempt.await_args.args
        assert authorize_args[0] == "conn-remote"
        assert authorize_args[1] == "fp-1"
        assert authorize_args[2] == "sentiment"
        assert authorize_args[4] == "v1"
        assert config_service.authorize_attempt.await_args.kwargs["requires_egress_grant"] is True
        # observe 在适配器返回后被同步转移（D6）：校验观察内容归属性与用量来源
        assert recorder.observe_usage.call_count == 1
        obs_arg = recorder.observe_usage.call_args.args[0]
        assert obs_arg.invocation_id == "inv-1"
        assert obs_arg.usage is not None and obs_arg.usage.input_total_tokens == 10

    @pytest.mark.asyncio
    async def test_success_output_merges_validator_metadata_and_provenance(self):
        """F03：校验器 metadata（模型身份等）不丢，Executor 程序溯源为权威（同键覆盖）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        validator = MagicMock(
            return_value=ValidatedBusinessOutput(
                output={"label": "利好"}, metadata={"actual_model": "glm-4-air", "adapter_extra": "x"}
            )
        )
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), validator
        )
        first = result.outputs[0]
        assert isinstance(first, ScenarioOutput)
        # 校验器独有键保留；Executor 溯源键存在；重叠键（actual_model）同源一致
        assert first.metadata["adapter_extra"] == "x"
        assert first.metadata["actual_model"] == "glm-4-air"
        assert first.metadata["connection_id"] == "conn-remote"
        assert "security_revision" in first.metadata
        assert "run_id" in first.metadata

    @pytest.mark.asyncio
    async def test_local_connection_skips_egress_grant_requirement(self):
        """F01：本地 gguf 连接不外发，authorize 按真实执行位置声明免 egress grant。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(
            adapter, recorder, validate=_validator_ok, adapters={"litellm_chat": adapter, "gguf_chat": adapter}
        )
        local_conn = replace(_remote_conn("conn-local"), adapter_kind="gguf_chat")
        result = await executor.execute(
            _request(),
            _snapshot((_candidate(0, "conn-local"),), (local_conn,)),
            _validator_ok,
        )
        assert result.status == "succeeded"
        kwargs = executor._config_service.authorize_attempt.await_args.kwargs
        assert kwargs["requires_egress_grant"] is False

    @pytest.mark.asyncio
    async def test_observation_security_revision_from_permit(self):
        """F01：落账 security_revision 取许可线性化点修订，不再混用快照 scope 版本。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        executor._config_service.authorize_attempt = AsyncMock(
            return_value=MagicMock(attempt_id="att-x", security_revision=41, granted_at="t")
        )
        await executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok)
        obs_arg = recorder.observe_usage.call_args.args[0]
        assert obs_arg.metadata["security_revision"] == 41

    @pytest.mark.asyncio
    async def test_billing_frozen_into_metadata_pricing_snapshot(self):
        """F17：快照连接 billing 计价块在连接解析点冻结进 metadata（不再丢弃），
        观察与成功输出同源携带（mode / 单位 / 来源 / 单价串 / 汇率 / 生效时点）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        billing = {
            "mode": "estimate_cost",
            "pricing_unit": "llm_tokens",
            "price_source": "user",
            "input_price_per_m": "2.00",
            "output_price_per_m": "8.00",
            "cache_read_price_per_m": "1.00",
            "cache_write_price_per_m": None,
            "encoder_price_per_m": None,
            "fx_to_cny": "7.2",
            "price_effective_at": "2026-10-01",
        }
        raw_conn = dict(dataclasses.asdict(_remote_conn()))
        raw_conn["billing"] = billing
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (raw_conn,)), _validator_ok
        )
        assert result.status == "succeeded"
        expected = {
            "mode": "estimate_cost",
            "pricing_unit": "llm_tokens",
            "price_source": "user",
            "input_price_per_m": "2.00",
            "output_price_per_m": "8.00",
            "cache_read_price_per_m": "1.00",
            "fx_to_cny": "7.2",
            "price_effective_at": "2026-10-01",
        }
        obs_arg = recorder.observe_usage.call_args.args[0]
        pricing_meta = obs_arg.metadata["pricing"]
        assert pricing_meta is not None
        for key, value in expected.items():
            assert pricing_meta[key] == value, key
        first_output = result.outputs[0]
        assert isinstance(first_output, ScenarioOutput)
        assert first_output.metadata["pricing"] == pricing_meta

    @pytest.mark.asyncio
    async def test_billing_missing_yields_none_pricing_not_usage_only(self):
        """F17 / R21：billing 缺失 → pricing None（未知语义），不伪装 usage_only。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        await executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok)
        obs_arg = recorder.observe_usage.call_args.args[0]
        assert obs_arg.metadata["pricing"] is None

    @pytest.mark.asyncio
    async def test_billing_malformed_degrades_to_none_pricing(self):
        """F17 / R21：billing 畸形（非 mapping）→ pricing None（未知），不伪装免费。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        raw_conn = dict(dataclasses.asdict(_remote_conn()))
        raw_conn["billing"] = "junk"
        await executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (raw_conn,)), _validator_ok)
        obs_arg = recorder.observe_usage.call_args.args[0]
        assert obs_arg.metadata["pricing"] is None

    @pytest.mark.asyncio
    async def test_encoder_pricing_settles_reported_tokens_not_estimate(self, monkeypatch):
        """D13-009：encoder 结算用适配器报告的真实 token，payload 估算仅另标。

        估算 200 / 真实 64（截断后完成块）→ 落账元数据 encoder_input_tokens=64
        （DAO 成本按 64），encoder_input_tokens_estimate=200 只留痕不参与结算。
        """
        monkeypatch.setattr(
            "services.ai_service.scenario_executor._estimate_tokens",
            lambda text, model=None: {"新闻一": 100, "新闻二": 100}.get(text, 0),
        )
        usage = NormalizedLLMUsage(
            input_total_tokens=64,
            uncached_input_tokens=64,
            cache_read_tokens=None,
            cache_write_tokens=None,
            output_tokens=None,
        )
        adapter = _adapter_ok(usage=usage)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, adapters={"gguf_sentiment": adapter})
        connection = replace(_remote_conn("conn-sentiment"), adapter_kind="gguf_sentiment")
        raw_conn = dataclasses.asdict(connection)
        raw_conn["billing"] = {
            "mode": "estimate_cost",
            "pricing_unit": "encoder_input_tokens",
            "price_source": "user",
            "encoder_price_per_m": "1.00",
            "fx_to_cny": None,
        }
        request = replace(
            _request(),
            payload={"system_prompt": "系统提示", "prompt": "测试新闻", "texts": ["新闻一", "新闻二"]},
        )
        result = await executor.execute(
            request,
            _snapshot((_candidate(0, "conn-sentiment"),), (raw_conn,)),
            _validator_ok,
        )
        assert result.status == "succeeded"
        obs_arg = recorder.observe_usage.call_args.args[0]
        assert obs_arg.metadata["text_count"] == 2
        assert obs_arg.metadata["encoder_input_tokens"] == 64
        assert obs_arg.metadata["encoder_input_tokens_estimate"] == 200
        # 终态落账记录同源携带真实 token（结算侧成本计算与账本列依赖）
        terminal = recorder.submit_terminal.call_args.args[0]
        assert terminal.metadata["encoder_input_tokens"] == 64
        assert terminal.metadata["encoder_input_tokens_estimate"] == 200
        output = result.outputs[0]
        assert isinstance(output, ScenarioOutput)
        assert output.metadata["encoder_input_tokens"] == 64

    @pytest.mark.asyncio
    async def test_encoder_pricing_unreported_usage_keeps_tokens_unknown(self, monkeypatch):
        """D13-009 / R21：适配器未报告用量 → 不写 encoder_input_tokens（不得以估算顶替）。"""
        monkeypatch.setattr(
            "services.ai_service.scenario_executor._estimate_tokens",
            lambda text, model=None: {"新闻一": 100, "新闻二": 100}.get(text, 0),
        )
        adapter = MagicMock()
        adapter.invoke = AsyncMock(
            return_value=AdapterResponse(
                content="ok",
                usage=None,
                actual_model="finbert2-base",
                metadata={"status": "success"},
            )
        )
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, adapters={"gguf_sentiment": adapter})
        connection = replace(_remote_conn("conn-sentiment"), adapter_kind="gguf_sentiment")
        raw_conn = dataclasses.asdict(connection)
        raw_conn["billing"] = {
            "mode": "estimate_cost",
            "pricing_unit": "encoder_input_tokens",
            "price_source": "user",
            "encoder_price_per_m": "1.00",
            "fx_to_cny": None,
        }
        request = replace(
            _request(),
            payload={"system_prompt": "系统提示", "prompt": "测试新闻", "texts": ["新闻一", "新闻二"]},
        )
        result = await executor.execute(
            request,
            _snapshot((_candidate(0, "conn-sentiment"),), (raw_conn,)),
            _validator_ok,
        )
        assert result.status == "succeeded"
        obs_arg = recorder.observe_usage.call_args.args[0]
        assert "encoder_input_tokens" not in obs_arg.metadata
        assert obs_arg.metadata["encoder_input_tokens_estimate"] == 200
        terminal = recorder.submit_terminal.call_args.args[0]
        assert "encoder_input_tokens" not in terminal.metadata

    @pytest.mark.asyncio
    async def test_authorize_failure_rejects_candidate(self):
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        executor._config_service.authorize_attempt = AsyncMock(side_effect=PermissionError("revoked"))
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "failed"
        adapter.invoke.assert_not_awaited()
        decisions = result.candidate_decisions
        assert any(d.decision == "rejected" for d in decisions)


class TestN04CleanupStatusSingleColumn:
    """N04：适配器收尾（注入 SDK client 关闭）失败只降级，成功结果与用量照常入账。

    适配器已返回响应 + 报告用量后，关闭失败以 ``cleanup_status`` 单列进 attempt
    元数据；attempt 终态仍为 succeeded，用量观察照常发生（不伪装成失败/未知）。
    """

    @pytest.mark.asyncio
    async def test_cleanup_failure_keeps_usage_and_succeeded_terminal(self):
        usage = NormalizedLLMUsage(
            input_total_tokens=10,
            uncached_input_tokens=10,
            cache_read_tokens=None,
            cache_write_tokens=None,
            output_tokens=5,
        )
        adapter = MagicMock()
        adapter.invoke = AsyncMock(
            return_value=AdapterResponse(
                content="ok",
                usage=usage,
                actual_model="glm-4-air",
                metadata={"cleanup_status": "close_failed"},
            )
        )
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )

        assert result.status == "succeeded"
        # 结果与报告用量不因收尾失败丢失
        assert recorder.observe_usage.call_count == 1
        obs_arg = recorder.observe_usage.call_args.args[0]
        assert obs_arg.usage == usage
        assert obs_arg.metadata["cleanup_status"] == "close_failed"
        # 终态仍为 succeeded；收尾状态单列在元数据（不覆盖主状态）
        terminal = recorder.submit_terminal.call_args.args[0]
        assert terminal.status == "succeeded"
        assert terminal.usage == usage
        assert terminal.metadata["cleanup_status"] == "close_failed"


class TestFailover:
    @pytest.mark.asyncio
    async def test_switch_to_second_candidate_on_failure(self):
        adapter_fail = _adapter_fail_then_ok(failures=99)  # 永远失败
        adapter_ok = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(
            adapter_fail,
            recorder,
            validate=_validator_ok,
            adapters={"litellm_chat": adapter_fail, "gguf_chat": adapter_ok},
        )
        local_conn = replace(_remote_conn("conn-local"), adapter_kind="gguf_chat")
        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-remote"), _candidate(1, "conn-local")),
                (_remote_conn(), local_conn),
            ),
            _validator_ok,
        )
        assert result.status == "succeeded"
        assert any(d.decision == "switched" for d in result.candidate_decisions)

    @pytest.mark.asyncio
    async def test_all_candidates_failed(self):
        adapter = _adapter_fail_then_ok(failures=99)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)),
            _validator_ok,
        )
        assert result.status == "failed"

    @pytest.mark.asyncio
    async def test_validate_output_failure_switches_candidate(self):
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)

        def _validate_fail(response) -> ValidatedBusinessOutput:
            from core.model_management_types import ModelOutputValidationError

            raise ModelOutputValidationError("bad json")

        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-remote"), _candidate(1, "conn-b")),
                (_remote_conn(), _remote_conn("conn-b")),
            ),
            _validate_fail,
        )
        assert result.status == "failed" or result.status == "partial"
        decisions = [d for d in result.candidate_decisions if d.decision != "attempted"]
        assert any("output" in d.reason or d.decision == "switched" for d in decisions)

    @pytest.mark.asyncio
    async def test_retry_default_one_within_candidate(self):
        adapter = _adapter_fail_then_ok(failures=1)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "succeeded"
        assert adapter._invoke_calls["n"] == 2  # 首次 + 默认 1 次重试

    @pytest.mark.asyncio
    async def test_retry_upper_bound_two(self):
        adapter = _adapter_fail_then_ok(failures=99)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, retry_attempts=2)
        await executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok)
        assert adapter._invoke_calls["n"] == 3  # 首次 + 2 次重试


class TestGuards:
    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        adapter = MagicMock()

        async def _cancel(*args, **kwargs):
            raise asyncio.CancelledError()

        adapter.invoke = AsyncMock(side_effect=_cancel)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 断言目标即异常类型本身（取消必须裸传播不被包装为失败）
            await executor.execute(
                _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
            )
        # F19：取消边界受限清理提交 cancelled 终态（非 failed，不吞取消）——
        # attempt 不再永久停留 dispatched（可区分超时 / 取消 / 失败 / 仍运行）
        recorder.submit_terminal.assert_awaited_once()
        record = recorder.submit_terminal.await_args.args[0]
        assert record.status == "cancelled"
        assert record.error_code == "CANCELLED"
        # R21：用量缺失标 unavailable 语义（usage=None，不填 0 伪装）
        assert record.usage is None
        assert record.actual_model is None
        # F19③：终态携带派发时点固化的审计元数据（归属月 / retry_index / 连接身份）
        assert record.metadata["month"]
        assert record.metadata["retry_index"] == 0
        assert record.metadata["connection_id"] == "conn-remote"
        assert record.metadata["task_id"] == "sentiment"

    @pytest.mark.asyncio
    async def test_cancel_after_outbound_carries_no_reservation(self):
        """F19② 收费未知收敛：外发已开始（适配器调用中取消）→ 无法证明是否已被
        上游消费 → cancelled 终态不携带预留 ID（R21 禁止记 settled 伪装费用确定），
        预留经 F23 租约到期自愈 held_unconfirmed（「结果未知」占用，人工处置）。"""
        adapter = MagicMock()

        async def _cancel(*args, **kwargs):
            raise asyncio.CancelledError()

        adapter.invoke = AsyncMock(side_effect=_cancel)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2
            await executor.execute(
                _request(), _snapshot((_fee_candidate(0, "conn-remote"),), (_priced_conn(),)), _validator_ok
            )
        record = recorder.submit_terminal.await_args.args[0]
        assert record.status == "cancelled"
        assert record.reservation_id is None

    @pytest.mark.asyncio
    async def test_cancel_before_outbound_carries_reservation_token(self):
        """F19②：外发未开始（authorize 中取消）→ 零消费可证 → cancelled 终态携带
        预留 token（F23 背书补记缺失 attempt 行 + 预留同事务 settled，费用确定为
        零口径），取消仍裸传播（R2）。"""
        adapter = _adapter_ok()

        async def _cancel(*args, **kwargs):
            raise asyncio.CancelledError()

        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        executor._config_service.authorize_attempt = AsyncMock(side_effect=_cancel)
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2
            await executor.execute(
                _request(), _snapshot((_fee_candidate(0, "conn-remote"),), (_priced_conn(),)), _validator_ok
            )
        recorder.submit_terminal.assert_awaited_once()
        record = recorder.submit_terminal.await_args.args[0]
        assert record.status == "cancelled"
        # 外发未开始 → 携带预留 token（可证零消费，settled 语义合法）
        assert record.reservation_id is not None
        # 派发时点固化的审计元数据贯穿取消终态
        assert record.metadata["retry_index"] == 0

    @pytest.mark.asyncio
    async def test_cancel_during_failed_terminal_resubmits_pending(self):
        """F19：取消打断在途终态提交 → 取消边界幂等重提交同一记录
        （DAO revision 水位保证已提交场景不双计），取消仍裸传播（R2）。"""
        adapter = MagicMock()
        submit_calls: list[Any] = []

        async def _fail_invoke(*args, **kwargs):
            raise RuntimeError("upstream 5xx")

        async def _submit_first_cancel_then_persist(record):
            submit_calls.append(record)
            if len(submit_calls) == 1:
                raise asyncio.CancelledError()  # 模拟取消打断失败终态提交
            return PersistenceOutcome(persisted=True, error_code=None)

        adapter.invoke = AsyncMock(side_effect=_fail_invoke)
        recorder = _recorder_mock()
        recorder.submit_terminal = AsyncMock(side_effect=_submit_first_cancel_then_persist)
        executor = _executor(adapter, recorder, validate=_validator_ok)
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2
            await executor.execute(
                _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
            )
        # 首次提交被取消打断 + 清理幂等重提交同一记录
        assert recorder.submit_terminal.await_count == 2
        assert submit_calls[0] is submit_calls[1]
        assert submit_calls[1].status == "failed"
        assert submit_calls[1].reservation_id is not None

    @pytest.mark.asyncio
    async def test_cancel_cleanup_failure_does_not_block_propagation(self):
        """F19：清理提交失败（账本异常）仅降级日志，CancelledError 仍裸传播（R2）。"""
        adapter = MagicMock()

        async def _cancel(*args, **kwargs):
            raise asyncio.CancelledError()

        adapter.invoke = AsyncMock(side_effect=_cancel)
        recorder = _recorder_mock()
        recorder.submit_terminal = AsyncMock(side_effect=RuntimeError("ledger exploded"))
        executor = _executor(adapter, recorder, validate=_validator_ok)
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2
            await executor.execute(
                _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
            )

    @pytest.mark.asyncio
    async def test_cancel_cleanup_timeout_does_not_block_propagation(self):
        """F19：清理提交超时（受限清理预算耗尽）不阻断取消传播（R2）。"""
        adapter = MagicMock()

        async def _cancel(*args, **kwargs):
            raise asyncio.CancelledError()

        async def _slow_submit(*args, **kwargs):
            await asyncio.sleep(5.0)

        adapter.invoke = AsyncMock(side_effect=_cancel)
        recorder = _recorder_mock()
        recorder.submit_terminal = AsyncMock(side_effect=_slow_submit)
        executor = _executor(adapter, recorder, validate=_validator_ok)
        # F19-003：清理预算由 recorder 落账超时推导，故显式注入极小预算模拟预算耗尽
        with patch.object(executor, "_cancel_cleanup_timeout_s", 0.05):
            with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 断言目标即异常类型本身（取消必须裸传播）
                await executor.execute(
                    _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
                )

    def test_cancel_cleanup_budget_covers_recorder_settle_timeout(self):
        """F19-003：清理预算 ≥ 落账内部超时 + 余量（取消路径不得先掐断落账）。"""
        executor = _executor(_adapter_ok(), UsageRecorder(dao_provider=lambda: None))
        assert executor._cancel_cleanup_timeout_s == pytest.approx(_DEFAULT_SETTLE_TIMEOUT_S + _CANCEL_CLEANUP_MARGIN_S)

    def test_cancel_cleanup_budget_falls_back_without_numeric_settle_timeout(self):
        """recorder 未暴露数值超时（mock / 旧形态）→ 回落常量预算，不臆造数值（R21）。"""
        executor = _executor(_adapter_ok(), _recorder_mock())
        assert executor._cancel_cleanup_timeout_s == pytest.approx(_CANCEL_CLEANUP_TIMEOUT_S)

    @pytest.mark.asyncio
    async def test_cancel_after_concluded_terminal_skips_cleanup(self):
        """F19：终态已落账后退避期取消 → 无需收敛（不再提交终态），裸传播（R2）。"""
        adapter = MagicMock()

        async def _fail_invoke(*args, **kwargs):
            raise TimeoutError("upstream timed out")  # 瞬态：进入退避期后取消

        adapter.invoke = AsyncMock(side_effect=_fail_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        # 首次失败终态已即时落账（F18），退避 sleep 期间任务取消 → concluded=True
        task = asyncio.ensure_future(
            executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok)
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2
            await task
        # 首次失败终态一次 + 清理不追加（concluded 跳过）
        assert recorder.submit_terminal.await_count == 1

    @pytest.mark.asyncio
    async def test_terminal_metadata_month_frozen_at_dispatch(self):
        """F19③ 归属元数据派发时点固化：month 取 execute 起点冻结值贯穿观察与
        终态，不依赖事后重算（月界不漂移，与预留归属月同源）。"""
        fixed_now = datetime(2026, 1, 31, 15, 59, 0, tzinfo=UTC)  # CST 2026-01-31 23:59
        fake_datetime = MagicMock()
        fake_datetime.now.return_value = fixed_now
        adapter = _adapter_fail_then_ok(failures=99)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        with patch("services.ai_service.scenario_executor.datetime", fake_datetime):
            result = await executor.execute(
                _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
            )
        assert result.status == "failed"
        # 两次尝试（retry_index 0/1）的失败终态归属月均为派发时点冻结值
        months = [call.args[0].metadata["month"] for call in recorder.submit_terminal.await_args_list]
        assert months == ["202601", "202601"]
        retry_indices = [call.args[0].metadata["retry_index"] for call in recorder.submit_terminal.await_args_list]
        assert retry_indices == [0, 1]

    @pytest.mark.asyncio
    async def test_deadline_exhaustion_stops(self):
        adapter = _adapter_fail_then_ok(failures=99)
        recorder = _recorder_mock()
        loop = asyncio.get_running_loop()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(deadline=loop.time() - 1.0),
            _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)),
            _validator_ok,
        )
        assert result.status == "failed"
        adapter.invoke.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cooldown_skips_candidate(self):
        adapter = _adapter_fail_then_ok(failures=99)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        # 第一轮把 conn-remote 打入冷却
        await executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok)
        # 第二轮：同连接仍在冷却 → skipped，不再 invoke
        adapter2_calls = adapter._invoke_calls["n"]
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "failed"
        assert adapter._invoke_calls["n"] == adapter2_calls
        decisions = result.candidate_decisions
        assert any(d.decision == "skipped" and "cooldown" in d.reason for d in decisions)

    @pytest.mark.asyncio
    async def test_budget_dispatch_forbidden_when_persistence_lost(self):
        """D5：费用型在预留成功后 mark_dispatched persisted=False 时禁止派发（零出站）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        recorder.mark_dispatched = AsyncMock(
            return_value=PersistenceOutcome(persisted=False, error_code="DB_UNAVAILABLE")
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot((_fee_candidate(0, "conn-remote"),), (_priced_conn(),)),
            _validator_ok,
        )
        adapter.invoke.assert_not_awaited()
        assert result.status == "failed"
        decision = result.candidate_decisions[0]
        assert decision.decision == "rejected"
        assert "budget dispatch forbidden" in decision.reason

    @pytest.mark.asyncio
    async def test_usage_only_registration_lost_keeps_legacy_degradation(self):
        """T-04（旧业务兼容）：旧直推链 usage_only 无预留、无账本副作用可收敛——
        ``begin_attempt`` 未确认时维持 M08 之前的进程内降级派发；共有的必需登记
        强制门不得把新闻等旧链的 usage_only 语义改成零出站（费用型预留仍
        fail-closed，见下）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock(persisted=False)
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        # 降级派发：外发照常（该次无 attempt 行，账本不可用即费用事实不可达）
        adapter.invoke.assert_awaited_once()
        assert result.status == "succeeded"
        terminal = recorder.submit_terminal.await_args.args[0]
        assert terminal.insert_if_missing is True  # 旧直推链保持既有补记语义

    @pytest.mark.asyncio
    async def test_fee_registration_lost_zero_egress(self):
        """费用型预留已派发而 ``begin_attempt`` 未确认：零出站并中断遍历。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        recorder.begin_attempt = AsyncMock(
            return_value=PersistenceOutcome(persisted=False, error_code="DB_UNAVAILABLE")
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_fee_candidate(0, "conn-remote"),), (_priced_conn(),)), _validator_ok
        )
        adapter.invoke.assert_not_awaited()
        assert result.status == "failed"
        decision = result.candidate_decisions[0]
        assert decision.decision == "rejected"
        assert "attempt registration unavailable" in decision.reason

    @pytest.mark.asyncio
    async def test_concurrency_limit_serializes_same_connection(self):
        adapter = MagicMock()
        inflight = {"n": 0, "max": 0}

        async def _invoke(*args, **kwargs):
            inflight["n"] += 1
            inflight["max"] = max(inflight["max"], inflight["n"])
            await asyncio.sleep(0.01)
            inflight["n"] -= 1
            return AdapterResponse(content="ok", usage=None, actual_model="m", metadata={})

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        conn = _remote_conn(concurrency=1)
        await asyncio.gather(
            executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (conn,)), _validator_ok),
            executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (conn,)), _validator_ok),
        )
        assert inflight["max"] == 1

    def test_semaphore_cache_reused_when_limit_unchanged(self):
        """D06-10：上限未变时复用同一信号量（不给排队者换对象），变化才替换同一键。"""
        state = _LoopState()
        first = state.semaphore_for("conn-remote", 2)
        assert state.semaphore_for("conn-remote", 2) is first
        replaced = state.semaphore_for("conn-remote", 3)
        assert replaced is not first
        assert state.semaphore_for("conn-remote", 3) is replaced
        # 原地替换同一键，不堆积旧键
        assert set(state.semaphores) == {"conn-remote"}

    @pytest.mark.asyncio
    async def test_concurrency_limit_hot_update_takes_effect(self):
        """D06-10：同连接 concurrency_limit 热更新后，下一次遍历即时按新上限限流。"""
        adapter = MagicMock()
        inflight = {"n": 0, "max": 0}

        async def _invoke(*args, **kwargs):
            inflight["n"] += 1
            inflight["max"] = max(inflight["max"], inflight["n"])
            await asyncio.sleep(0.01)
            inflight["n"] -= 1
            return AdapterResponse(content="ok", usage=None, actual_model="m", metadata={})

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)

        async def _two_concurrent_executes(conn: ResolvedConnection) -> None:
            await asyncio.gather(
                executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (conn,)), _validator_ok),
                executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (conn,)), _validator_ok),
            )

        # 阶段 1：上限 2 → 两路并发（建立旧缓存）
        await _two_concurrent_executes(_remote_conn(concurrency=2))
        assert inflight["max"] == 2
        inflight["max"] = 0

        # 阶段 2：热改为上限 1 → 立即串行（不复用旧上限信号量）
        await _two_concurrent_executes(_remote_conn(concurrency=1))
        assert inflight["max"] == 1


class TestExecutionOrder:
    """方案 §6.2 步骤 3/4 固定执行序：许可 → 派发绑定 → 逐次授权 → 建 attempt 行 → 执行。"""

    @pytest.mark.asyncio
    async def test_mark_dispatched_precedes_authorize(self):
        """mark_dispatched（绑定派发身份）先于逐次 authorize_attempt。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        order: list[str] = []

        async def _track_mark(*args, **kwargs):
            order.append("mark_dispatched")
            return PersistenceOutcome(persisted=True, error_code=None)

        async def _track_authorize(*args, **kwargs):
            order.append("authorize_attempt")
            return MagicMock(attempt_id="att-x", security_revision=1, granted_at="t")

        async def _track_begin(*args, **kwargs):
            order.append("begin_attempt")
            return PersistenceOutcome(persisted=True, error_code=None)

        recorder.mark_dispatched = AsyncMock(side_effect=_track_mark)
        recorder.begin_attempt = AsyncMock(side_effect=_track_begin)
        executor = _executor(adapter, recorder, validate=_validator_ok)
        executor._config_service.authorize_attempt = AsyncMock(side_effect=_track_authorize)
        await executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok)
        assert order.index("mark_dispatched") < order.index("authorize_attempt") < order.index("begin_attempt")

    @pytest.mark.asyncio
    async def test_begin_attempt_precedes_adapter_invoke(self):
        """实际尝试记录建立于真正进入适配器执行之前（§6.2 步骤 4）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        order: list[str] = []

        async def _track_begin(*args, **kwargs):
            order.append("begin_attempt")
            return PersistenceOutcome(persisted=True, error_code=None)

        async def _invoke(*args, **kwargs):
            order.append("invoke")
            return AdapterResponse(content="ok", usage=None, actual_model="m", metadata={})

        recorder.begin_attempt = AsyncMock(side_effect=_track_begin)
        adapter.invoke = AsyncMock(side_effect=_invoke)
        executor = _executor(adapter, recorder, validate=_validator_ok)
        await executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok)
        assert order == ["begin_attempt", "invoke"]

    @pytest.mark.asyncio
    async def test_failed_candidate_submits_terminal(self):
        """失败候选收敛错误提交终态（§6.2 步骤 5）：适配器重试耗尽 → submit_terminal(failed)。"""
        adapter = _adapter_always_fail()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "failed"
        terminal_call = recorder.submit_terminal.await_args
        assert terminal_call is not None
        record = terminal_call.args[0]
        assert record.status == "failed"
        assert record.usage is None
        assert record.error_code is not None


def _adapter_always_fail() -> MagicMock:
    adapter = MagicMock()

    async def _invoke(*args, **kwargs):
        raise TimeoutError("upstream timed out")  # 瞬态：重试耗尽路径用例依赖可重试分类

    adapter.invoke = AsyncMock(side_effect=_invoke)
    return adapter


def _raw_connection(
    connection_id: str = "conn-remote",
    *,
    enabled: bool = True,
    capabilities: dict | None = None,
) -> dict:
    """F26：携带资格证据的快照连接 mapping（S2 生产序列化形态 + 资格字段）。"""
    raw = dataclasses.asdict(_remote_conn(connection_id))
    raw["enabled"] = enabled
    if capabilities is not None:
        raw["capabilities"] = capabilities
    return raw


class TestEligibilityGate:
    """F26 连接资格门控：派发前按冻结快照证据淘汰禁用 / 已确认不支持任务的连接。

    回归基线（检视 P03）：在放行许可替身（authorize 全放行）下，真实 Executor
    不得调用 disabled+unsupported 连接。
    """

    @pytest.mark.asyncio
    async def test_disabled_connection_not_dispatched(self):
        """禁用连接零调用：不授权、不绑定派发身份、不执行，决策记录 rejected + 原因。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot((_candidate(0, "conn-remote"),), (_raw_connection(enabled=False),)),
            _validator_ok,
        )
        adapter.invoke.assert_not_awaited()
        executor._config_service.authorize_attempt.assert_not_awaited()
        recorder.mark_dispatched.assert_not_awaited()
        assert result.status == "failed"
        assert not result.outputs
        assert len(result.candidate_decisions) == 1
        decision = result.candidate_decisions[0]
        assert decision.decision == "rejected"
        assert decision.reason == "connection disabled in snapshot"
        assert decision.connection_id == "conn-remote"

    @pytest.mark.asyncio
    async def test_unsupported_task_not_dispatched(self):
        """已确认不支持该任务的连接零调用，原因随决策记录（R21 不静默）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-remote"),),
                (_raw_connection(capabilities={"sentiment": {"support": "unsupported", "source": "validation"}}),),
            ),
            _validator_ok,
        )
        adapter.invoke.assert_not_awaited()
        recorder.mark_dispatched.assert_not_awaited()
        assert result.status == "failed"
        decision = result.candidate_decisions[0]
        assert decision.decision == "rejected"
        assert decision.reason == "connection unsupported for task sentiment"

    @pytest.mark.asyncio
    async def test_unknown_capability_still_dispatched(self):
        """unknown 状态不门控（既有确认政策）：连接照常派发执行成功。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-remote"),),
                (_raw_connection(capabilities={"sentiment": {"support": "unknown", "source": "user_declaration"}}),),
            ),
            _validator_ok,
        )
        adapter.invoke.assert_awaited_once()
        assert result.status == "succeeded"

    @pytest.mark.asyncio
    async def test_other_task_unsupported_does_not_gate(self):
        """任务能力按请求任务核对：其他任务 unsupported 不影响本任务派发。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-remote"),),
                (_raw_connection(capabilities={"analysis": {"support": "unsupported"}}),),
            ),
            _validator_ok,
        )
        adapter.invoke.assert_awaited_once()
        assert result.status == "succeeded"

    @pytest.mark.asyncio
    async def test_json_schema_capability_does_not_gate(self):
        """S5-2：新增 ``json_schema`` 能力证据键不被当作任务证据，也不改变其他能力门控。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-remote"),),
                (
                    _raw_connection(
                        capabilities={
                            "stream": {"support": "supported", "source": "validation"},
                            "tools": {"support": "supported", "source": "validation"},
                            "json_schema": {"support": "unsupported", "source": "catalog"},
                        }
                    ),
                ),
            ),
            _validator_ok,
        )
        adapter.invoke.assert_awaited_once()
        assert result.status == "succeeded"

    @pytest.mark.asyncio
    async def test_malformed_capability_evidence_ignored(self):
        """畸形证据（非 Mapping 证据 / 缺 support 键）按无证据处理，不门控不伪装。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-remote"),),
                (_raw_connection(capabilities={"sentiment": "unsupported", "topic": {"source": "validation"}}),),
            ),
            _validator_ok,
        )
        adapter.invoke.assert_awaited_once()
        assert result.status == "succeeded"

    @pytest.mark.asyncio
    async def test_ineligible_first_candidate_switches_to_next(self):
        """首候选禁用被拒后切换下一候选：rejected 与 succeeded 决策并存。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-disabled"), _candidate(1, "conn-remote")),
                (_raw_connection("conn-disabled", enabled=False), _raw_connection()),
            ),
            _validator_ok,
        )
        assert result.status == "succeeded"
        decisions = result.candidate_decisions
        assert [d.decision for d in decisions] == ["rejected", "succeeded"]
        assert decisions[0].reason == "connection disabled in snapshot"

    @pytest.mark.asyncio
    async def test_connection_without_evidence_fields_unchanged(self):
        """无资格字段的连接（存量快照形态）行为不变：enabled 缺键按启用不门控。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        adapter.invoke.assert_awaited_once()
        assert result.status == "succeeded"


class TestInvocationAndReservation:
    """F16 父请求建立与逐实际尝试原子预留：调用面、顺序、预算门零出站、身份贯穿。"""

    @pytest.mark.asyncio
    async def test_invocation_established_first_with_owner_identity(self):
        """invocation 先于候选遍历建立（零尝试请求亦可查），owner 身份齐传。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        await executor.execute(
            _request(),
            _snapshot((_fee_candidate(0, "conn-remote"),), (_priced_conn(),)),
            _validator_ok,
        )
        recorder.ensure_invocation.assert_awaited_once()
        kwargs = recorder.ensure_invocation.await_args.kwargs
        assert kwargs["invocation_id"] == "inv-1"
        assert kwargs["scenario_id"] == "news_sentiment"
        assert kwargs["trigger"] == "manual"
        # F23 fencing 身份齐传：owner 会话非空、epoch 正数、租约为未来时刻
        assert kwargs["owner_session_id"]
        assert kwargs["owner_epoch"] >= 1
        assert kwargs["owner_lease_expires_at"] is not None
        # 预算政策快照取候选冻结值（dispatch 冻结语义）
        assert kwargs["budget_policy_snapshot"] == {"monthly_cny_limit": "50.00"}
        # 顺序：ensure_invocation 先于首个候选的 try_reserve
        calls = [c[0] for c in recorder.mock_calls]
        assert calls.index("ensure_invocation") < calls.index("try_reserve")

    @pytest.mark.asyncio
    async def test_invocation_carries_business_run_id(self):
        """R2-I05：业务批次身份（股票研究请求 operation_id）随父请求落库。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        await executor.execute(
            replace(_request(), run_id="stock_batch_abc"),
            _snapshot((_fee_candidate(0, "conn-remote"),), (_priced_conn(),)),
            _validator_ok,
        )
        assert recorder.ensure_invocation.await_args.kwargs["run_id"] == "stock_batch_abc"

    @pytest.mark.asyncio
    async def test_invocation_established_with_empty_candidates(self):
        """零候选请求同样建立父请求（失败也有记录，R21），无预留发生。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(_request(), _snapshot((), (_remote_conn(),)), _validator_ok)
        assert result.status == "failed"
        recorder.ensure_invocation.assert_awaited_once()
        assert recorder.ensure_invocation.await_args.kwargs["budget_policy_snapshot"] is None
        recorder.try_reserve.assert_not_awaited()
        adapter.invoke.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reserve_precedes_dispatch_binding_with_owner(self):
        """try_reserve → mark_dispatched 顺序；派发绑定携带预留 ID 与 owner 齐传（F23 强门）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        await executor.execute(
            _request(),
            _snapshot((_fee_candidate(0, "conn-remote"),), (_priced_conn(),)),
            _validator_ok,
        )
        calls = [c[0] for c in recorder.mock_calls]
        assert calls.index("try_reserve") < calls.index("mark_dispatched")
        reserve_kwargs = recorder.try_reserve.await_args.kwargs
        assert reserve_kwargs["invocation_id"] == "inv-1"
        # F19：单次金额由执行侧按计价快照 + payload 估算（非 dispatch 伪造的 0）
        assert reserve_kwargs["amount_cny"] is not None
        assert Decimal(reserve_kwargs["amount_cny"]) > 0
        assert reserve_kwargs["budget_limit_cny"] == "50.00"
        assert reserve_kwargs["owner_session_id"]
        assert reserve_kwargs["owner_epoch"] >= 1
        dispatch_kwargs = recorder.mark_dispatched.await_args.kwargs
        assert dispatch_kwargs["reservation_id"] is not None
        assert dispatch_kwargs["owner_session_id"] == reserve_kwargs["owner_session_id"]
        assert dispatch_kwargs["owner_epoch"] == reserve_kwargs["owner_epoch"]

    @pytest.mark.asyncio
    async def test_fee_reserve_rejected_zero_egress(self):
        """费用型预留被拒（余额不足 / owner 失权）→ rejected + break，零出站。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        recorder.try_reserve = AsyncMock(
            return_value=ReservationOutcome(persisted=True, error_code="RESERVE_REJECTED", reservation=None)
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_fee_candidate(0, "conn-remote"), _candidate(1, "conn-b")), (_priced_conn(), _remote_conn("conn-b"))
            ),
            _validator_ok,
        )
        adapter.invoke.assert_not_awaited()
        recorder.mark_dispatched.assert_not_awaited()
        recorder.begin_attempt.assert_not_awaited()
        recorder.try_reserve.assert_awaited_once()
        assert result.status == "failed"
        decision = result.candidate_decisions[0]
        assert decision.decision == "rejected"
        assert "budget reserve rejected" in decision.reason
        assert "RESERVE_REJECTED" in decision.reason

    @pytest.mark.asyncio
    async def test_fee_reserve_db_unavailable_zero_egress(self):
        """费用型账本不可用（try_reserve persisted=False）→ rejected + break，零出站。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        recorder.try_reserve = AsyncMock(
            return_value=ReservationOutcome(persisted=False, error_code="DB_UNAVAILABLE", reservation=None)
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot((_fee_candidate(0, "conn-remote"),), (_priced_conn(),)),
            _validator_ok,
        )
        adapter.invoke.assert_not_awaited()
        recorder.mark_dispatched.assert_not_awaited()
        assert result.status == "failed"
        assert "budget reserve rejected: DB_UNAVAILABLE" in result.candidate_decisions[0].reason

    @pytest.mark.asyncio
    async def test_begin_attempt_registration_failure_fee_zero_egress_halts(self):
        """必需登记失败（DD SQ-02/F27）：begin_attempt persisted=False → 费用型
        零出站 + failed 终态（活跃预留 F23 背书收敛 settled）+ halt 候选遍历。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        recorder.begin_attempt = AsyncMock(
            return_value=PersistenceOutcome(persisted=False, error_code="DB_UNAVAILABLE")
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_fee_candidate(0, "conn-remote"), _candidate(1, "conn-b")), (_priced_conn(), _remote_conn("conn-b"))
            ),
            _validator_ok,
        )
        adapter.invoke.assert_not_awaited()
        # 失败终态提交一次（活跃预留背书补记 + 转换 settled，不留悬挂占用）
        recorder.submit_terminal.assert_awaited_once()
        terminal = recorder.submit_terminal.await_args.args[0]
        assert terminal.status == "failed"
        assert terminal.reservation_id is not None
        # invocation 级事实：第二候选不再尝试（halt）
        recorder.begin_attempt.assert_awaited_once()
        assert result.status == "failed"
        decision = result.candidate_decisions[0]
        assert decision.decision == "rejected"
        assert "attempt registration unavailable: DB_UNAVAILABLE" in decision.reason

    @pytest.mark.asyncio
    async def test_fee_candidate_unknown_price_zero_egress_fail_closed(self):
        """D13-005：限额已配置但价格未知（billing 缺失）→ fail-closed 拒绝，零出站。

        修复前该候选估算金额 None → usage_only 放行，DAO 预算门（双非 None 才判定）
        完全失效，形成无上限消耗。
        """
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot((_fee_candidate(0, "conn-remote"),), (_remote_conn(),)),
            _validator_ok,
        )
        assert result.status == "failed"
        decision = result.candidate_decisions[0]
        assert decision.decision == "rejected"
        assert "budget amount unestimable" in decision.reason
        assert "fail-closed" in decision.reason
        # 零出站 / 零预留 / 零派发 / 零授权
        adapter.invoke.assert_not_awaited()
        recorder.try_reserve.assert_not_awaited()
        recorder.mark_dispatched.assert_not_awaited()
        executor._config_service.authorize_attempt.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fee_candidate_usage_only_mode_zero_egress_fail_closed(self):
        """D13-005：限额 + 显式 usage_only 计价模式（价格未知）同样 fail-closed。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        raw_conn = dict(dataclasses.asdict(_remote_conn()))
        raw_conn["billing"] = {"mode": "usage_only", "pricing_unit": "llm_tokens"}
        result = await executor.execute(
            _request(),
            _snapshot((_fee_candidate(0, "conn-remote"),), (raw_conn,)),
            _validator_ok,
        )
        assert result.status == "failed"
        assert "budget amount unestimable" in result.candidate_decisions[0].reason
        adapter.invoke.assert_not_awaited()
        recorder.try_reserve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fee_candidate_unknown_price_falls_over_to_priced_candidate(self):
        """D13-005：未知价格候选拒绝不阻断遍历——切换下一计价可估算候选成功。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_fee_candidate(0, "conn-a"), _fee_candidate(1, "conn-b")),
                (_remote_conn("conn-a"), _priced_conn("conn-b")),
            ),
            _validator_ok,
        )
        assert result.status == "succeeded"
        adapter.invoke.assert_awaited_once()
        decisions = result.candidate_decisions
        assert decisions[0].decision == "rejected"
        assert "budget amount unestimable" in decisions[0].reason
        assert decisions[1].decision == "succeeded"
        # 仅计价可估算候选发生预留（未知价格候选零预留副作用）
        assert recorder.try_reserve.await_count == 1

    @pytest.mark.asyncio
    async def test_fee_candidate_zero_limit_with_known_price_goes_to_budget_gate(self):
        """D13-005：0 限额不是「未配置」——金额已知仍走 DAO 预算门（拒绝 → 零出站）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        recorder.try_reserve = AsyncMock(
            return_value=ReservationOutcome(persisted=True, error_code="RESERVE_REJECTED", reservation=None)
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        cand = dict(_fee_candidate(0, "conn-remote"), budget_limit_cny="0.00")
        result = await executor.execute(_request(), _snapshot((cand,), (_priced_conn(),)), _validator_ok)
        adapter.invoke.assert_not_awaited()
        reserve_kwargs = recorder.try_reserve.await_args.kwargs
        assert reserve_kwargs["budget_limit_cny"] == "0.00"
        assert Decimal(reserve_kwargs["amount_cny"]) > 0
        assert result.status == "failed"
        assert "budget reserve rejected" in result.candidate_decisions[0].reason

    @pytest.mark.asyncio
    async def test_begin_attempt_registration_failure_usage_only_zero_egress(self):
        """必需登记失败：usage_only 同样零出站——不得降级进程内继续执行；
        NULL 金额预留已登记时经活跃预留 F23 背书补记失败终态收敛。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        recorder.begin_attempt = AsyncMock(
            return_value=PersistenceOutcome(persisted=False, error_code="DB_UNAVAILABLE")
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        adapter.invoke.assert_not_awaited()
        # NULL 金额预留已登记 → 失败终态经活跃预留背书补记（F23）
        recorder.submit_terminal.assert_awaited_once()
        terminal = recorder.submit_terminal.await_args.args[0]
        assert terminal.status == "failed"
        assert terminal.reservation_id is not None
        assert result.status == "failed"
        decision = result.candidate_decisions[0]
        assert decision.decision == "rejected"
        assert "attempt registration unavailable: DB_UNAVAILABLE" in decision.reason

    @pytest.mark.asyncio
    async def test_empty_provider_preparation_failure_releases_reservation(self):
        """D6-02：自定义兼容连接 ``provider=""`` 使 bind_egress_ack_permit 抛
        ValueError——出站前准备异常按零成本失败收敛：failed 终态携带预留 ID
        （结算 settled），适配器零调用、attempt 未 begin，不留 held_unconfirmed。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        empty_provider = replace(_remote_conn(), provider="")
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (empty_provider,)), _validator_ok
        )
        adapter.invoke.assert_not_awaited()
        recorder.begin_attempt.assert_not_awaited()
        recorder.submit_terminal.assert_awaited_once()
        terminal = recorder.submit_terminal.await_args.args[0]
        assert terminal.status == "failed"
        assert terminal.reservation_id is not None
        assert result.status == "failed"
        decision = result.candidate_decisions[0]
        assert decision.decision == "failed"
        assert "pre-outbound preparation failed: ValueError" in decision.reason

    @pytest.mark.asyncio
    async def test_outbound_unconfirmed_keeps_reservation(self):
        """D6-02 边界：已出站且结果未知（无公开分片的瞬态失败）不得按零成本释放——
        failed 终态不带预留 ID（预留留 dispatched，租约到期转 held_unconfirmed）。"""
        adapter = MagicMock()
        adapter.invoke_chat = AsyncMock(side_effect=TimeoutError("upstream timed out"))
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder)
        connection = dict(
            dataclasses.asdict(_remote_conn()),
            enabled=True,
            capabilities={"stream": {"support": "supported", "source": "validation", "connection_revision": 1}},
        )
        request = ChatTurnRequest(
            model_call_id="mc-d602",
            messages=(ChatMessage(role="user", content_parts=(TextContentPart(text="研究问题"),)),),
            instructions=("系统提示",),
            tools=(),
            output_schema=None,
            frozen_params={},
            max_output_tokens=256,
            deadline=asyncio.get_running_loop().time() + _REQUEST_DEADLINE_BUDGET_S,
        )
        outcome = await executor.execute_chat_turn(
            request,
            _snapshot((_candidate(0, "conn-remote"),), (connection,)),
            binding={"scenario_id": "news_sentiment", "task_id": "sentiment"},
        )
        adapter.invoke_chat.assert_awaited_once()
        assert outcome.status == "failed"
        assert outcome.error_code == "OUTBOUND_UNCONFIRMED"
        recorder.submit_terminal.assert_awaited_once()
        terminal = recorder.submit_terminal.await_args.args[0]
        assert terminal.status == "cancelled"
        assert terminal.reservation_id is None

    @pytest.mark.asyncio
    async def test_usage_only_degrades_when_reserve_unavailable(self):
        """usage_only 预留不可用 → 降级进程内派发身份（reservation_id=None）执行成功。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        recorder.try_reserve = AsyncMock(
            return_value=ReservationOutcome(persisted=False, error_code="DB_UNAVAILABLE", reservation=None)
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        adapter.invoke.assert_awaited_once()
        assert result.status == "succeeded"
        # 降级派发：mark_dispatched 以 None 预留 + owner 齐传
        dispatch_kwargs = recorder.mark_dispatched.await_args.kwargs
        assert dispatch_kwargs["reservation_id"] is None
        assert dispatch_kwargs["owner_session_id"]

    @pytest.mark.asyncio
    async def test_usage_only_dispatch_unknown_legacy_degrades(self):
        """M08：旧直推链 usage_only 派发绑定未确认仍维持既有降级（不套用 Agent 严格策略）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        recorder.mark_dispatched = AsyncMock(
            return_value=PersistenceOutcome(persisted=False, error_code="DB_UNAVAILABLE")
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "succeeded"
        adapter.invoke.assert_awaited_once()
        recorder.begin_attempt.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reservation_id_flows_through_attempt_row_and_terminal(self):
        """费用型成功链路：预留 ID 贯穿 mark_dispatched → attempt_row → 终态（F22/F23）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot((_fee_candidate(0, "conn-remote"),), (_priced_conn(),)),
            _validator_ok,
        )
        assert result.status == "succeeded"
        dispatched_id = recorder.mark_dispatched.await_args.kwargs["reservation_id"]
        assert dispatched_id is not None
        attempt_row = recorder.begin_attempt.await_args.kwargs["attempt_row"]
        assert attempt_row["reservation_id"] == dispatched_id
        # begin_attempt owner 齐传（F23 强门语义）
        assert recorder.begin_attempt.await_args.kwargs["owner_session_id"]
        assert recorder.begin_attempt.await_args.kwargs["owner_epoch"] >= 1
        terminal_record = recorder.submit_terminal.await_args.args[0]
        assert terminal_record.reservation_id == dispatched_id

    @pytest.mark.asyncio
    async def test_degraded_dispatch_terminal_carries_no_reservation(self):
        """usage_only 预留不可用降级派发：终态 / attempt_row 预留 ID 为 None（无预留不伪装，R21）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        recorder.try_reserve = AsyncMock(
            return_value=ReservationOutcome(persisted=False, error_code="DB_UNAVAILABLE", reservation=None)
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "succeeded"
        terminal_record = recorder.submit_terminal.await_args.args[0]
        assert terminal_record.reservation_id is None
        attempt_row = recorder.begin_attempt.await_args.kwargs["attempt_row"]
        assert attempt_row["reservation_id"] is None

    @pytest.mark.asyncio
    async def test_usage_only_reservation_id_flows_through_terminal(self):
        """usage_only 预留成功（NULL 金额预留）：预留 ID 同样贯穿终态（全链路可追溯）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "succeeded"
        dispatched_id = recorder.mark_dispatched.await_args.kwargs["reservation_id"]
        assert dispatched_id is not None
        terminal_record = recorder.submit_terminal.await_args.args[0]
        assert terminal_record.reservation_id == dispatched_id

    @pytest.mark.asyncio
    async def test_authorize_failure_with_reservation_converges_via_terminal(self):
        """预留绑定后 authorize 失败：提交 failed 终态携带预留 ID（F23 背书收敛，不留悬挂）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        executor._config_service.authorize_attempt = AsyncMock(side_effect=PermissionError("revoked"))
        result = await executor.execute(
            _request(),
            _snapshot((_fee_candidate(0, "conn-remote"),), (_priced_conn(),)),
            _validator_ok,
        )
        assert result.status == "failed"
        recorder.mark_dispatched.assert_awaited_once()
        dispatched_id = recorder.mark_dispatched.await_args.kwargs["reservation_id"]
        assert dispatched_id is not None
        recorder.submit_terminal.assert_awaited_once()
        terminal_record = recorder.submit_terminal.await_args.args[0]
        assert terminal_record.status == "failed"
        assert terminal_record.reservation_id == dispatched_id
        adapter.invoke.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_authorize_failure_after_degraded_dispatch_no_terminal(self):
        """usage_only 降级派发（无预留）authorize 失败：无 attempt 行不补记，零副作用。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        recorder.try_reserve = AsyncMock(
            return_value=ReservationOutcome(persisted=False, error_code="DB_UNAVAILABLE", reservation=None)
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        executor._config_service.authorize_attempt = AsyncMock(side_effect=PermissionError("revoked"))
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "failed"
        recorder.submit_terminal.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_authorize_failure_usage_only_with_reservation_converges(self):
        """usage_only 预留成功后 authorize 失败：同样经活跃预留背书终态收敛（F23）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        executor._config_service.authorize_attempt = AsyncMock(side_effect=PermissionError("revoked"))
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "failed"
        recorder.submit_terminal.assert_awaited_once()
        terminal_record = recorder.submit_terminal.await_args.args[0]
        assert terminal_record.reservation_id is not None

    @pytest.mark.asyncio
    async def test_adapter_kind_mismatch_rejected_before_reserve(self):
        """连接 adapter_kind 无适配器：rejected 决策且零预留 / 零派发。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, adapters={"gguf_chat": adapter})
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        adapter.invoke.assert_not_awaited()
        recorder.try_reserve.assert_not_awaited()
        recorder.mark_dispatched.assert_not_awaited()
        assert result.status == "failed"
        decision = result.candidate_decisions[0]
        assert decision.decision == "rejected"
        assert decision.reason == "no adapter for kind litellm_chat"


def _local_conn(connection_id: str = "conn-local") -> dict:
    """R01-D1：设备内本地 kind（gguf_chat）快照连接 mapping（不外发，免 grant）。"""
    raw = dataclasses.asdict(_remote_conn(connection_id))
    raw["adapter_kind"] = "gguf_chat"
    raw["provider"] = "local"
    raw["api_base"] = None
    return raw


class TestLocalOnlyGate:
    """R01-D1 local-only 政策门控：仅本地模式下需外发候选（adapter_kind_requires_egress）
    派发前拒绝（零授权 / 零派发 / 零外发），本地 kind（gguf_*）照常执行；
    local_only=False 行为与现状完全一致；配置切换下一次 execute 即时生效。
    """

    @pytest.mark.asyncio
    async def test_local_only_rejects_egress_candidate(self):
        """local_only=True：litellm_chat 候选零调用（不授权 / 不派发 / 不执行），
        决策记录 rejected + policy 原因（R21 不静默）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, local_only_mode_reader=lambda: True)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        adapter.invoke.assert_not_awaited()
        executor._config_service.authorize_attempt.assert_not_awaited()
        recorder.mark_dispatched.assert_not_awaited()
        assert result.status == "failed"
        assert not result.outputs
        assert len(result.candidate_decisions) == 1
        decision = result.candidate_decisions[0]
        assert decision.decision == "rejected"
        assert "policy" in decision.reason
        assert decision.connection_id == "conn-remote"

    @pytest.mark.asyncio
    async def test_local_only_egress_rejected_then_local_kind_succeeds(self):
        """local_only=True：混合候选下 litellm_chat 被拒后 gguf_chat 照常走完授权链
        （本地 kind 免 grant 语义保留，F01），rejected 与 succeeded 决策并存。"""
        remote_adapter = _adapter_ok()
        local_adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(
            remote_adapter,
            recorder,
            validate=_validator_ok,
            adapters={"litellm_chat": remote_adapter, "gguf_chat": local_adapter},
            local_only_mode_reader=lambda: True,
        )
        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-remote"), _candidate(1, "conn-local")),
                (_remote_conn(), _local_conn()),
            ),
            _validator_ok,
        )
        remote_adapter.invoke.assert_not_awaited()
        local_adapter.invoke.assert_awaited_once()
        assert result.status == "succeeded"
        decisions = result.candidate_decisions
        assert [d.decision for d in decisions] == ["rejected", "succeeded"]
        assert "policy" in decisions[0].reason
        # F01：本地 kind 不要求 egress grant（禁外发经候选层淘汰实现，非 grant 语义）
        authorize_kwargs = executor._config_service.authorize_attempt.await_args.kwargs
        assert authorize_kwargs["requires_egress_grant"] is False

    @pytest.mark.asyncio
    async def test_local_only_false_zero_regression(self):
        """local_only=False：litellm_chat 候选照常授权并执行成功（零回归）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, local_only_mode_reader=lambda: False)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        adapter.invoke.assert_awaited_once()
        assert result.status == "succeeded"
        authorize_kwargs = executor._config_service.authorize_attempt.await_args.kwargs
        assert authorize_kwargs["requires_egress_grant"] is True

    @pytest.mark.asyncio
    async def test_local_only_config_switch_takes_effect_next_execute(self):
        """配置切换即时生效：同 executor 两次 execute 之间政策翻转，第二次按新值判定。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        reader_state = {"local_only": True}
        executor = _executor(
            adapter, recorder, validate=_validator_ok, local_only_mode_reader=lambda: reader_state["local_only"]
        )
        snapshot = _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),))
        request = _request()

        first = await executor.execute(request, snapshot, _validator_ok)
        assert first.status == "failed"
        adapter.invoke.assert_not_awaited()

        reader_state["local_only"] = False
        second = await executor.execute(request, snapshot, _validator_ok)
        assert second.status == "succeeded"
        adapter.invoke.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_default_reader_reads_config_without_caching(self):
        """默认读取器经 ConfigHandler 新鲜读（R01-D1）：每次调用即时反映配置值。"""
        from services.ai_service.scenario_executor import _default_local_only_mode_reader

        with patch("utils.config_handler.ConfigHandler.is_ai_local_only_mode", return_value=True):
            assert _default_local_only_mode_reader() is True
        with patch("utils.config_handler.ConfigHandler.is_ai_local_only_mode", return_value=False):
            assert _default_local_only_mode_reader() is False


class TestPerAttemptIdentity:
    """F18 逐真实尝试独立身份：外部重试 = 新 attempt / reservation + retry_index
    递增；持久化重放沿用该次身份（DAO 幂等承载，不在本层）。

    P05 缺陷回归基线：超时→成功应有两条事实——调用 2 次、attempt 2 条、
    retry_indices=[0, 1]（修复前：唯一 attempt、retry_index 恒 0、冲突忽略
    吞掉第二次调用事实）。
    """

    @pytest.mark.asyncio
    async def test_retry_generates_per_attempt_identity(self):
        """超时→成功：两次真实调用各自独立 attempt/reservation，retry_index=[0,1]。"""
        adapter = _adapter_fail_then_ok(failures=1)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "succeeded"
        assert adapter._invoke_calls["n"] == 2

        # 两次真实尝试：独立 attempt_id（不共用），retry_index 逐尝试递增（R22 序）
        begin_calls = recorder.begin_attempt.await_args_list
        assert len(begin_calls) == 2
        attempt_ids = [call.kwargs["attempt_id"] for call in begin_calls]
        assert attempt_ids[0] != attempt_ids[1]
        assert [call.kwargs["attempt_row"]["retry_index"] for call in begin_calls] == [0, 1]

        # 逐真实尝试独立预留： reservation_id 唯一且 retry_index 同步递增
        reserve_calls = recorder.try_reserve.await_args_list
        assert len(reserve_calls) == 2
        reservation_ids = [call.kwargs["reservation_id"] for call in reserve_calls]
        assert len(set(reservation_ids)) == 2
        assert [call.kwargs["retry_index"] for call in reserve_calls] == [0, 1]
        assert [call.kwargs["attempt_id"] for call in reserve_calls] == attempt_ids
        assert len({call.kwargs["reservation_id"] for call in recorder.mark_dispatched.await_args_list}) == 2

        # 终态逐尝试独立：首条 failed（该次预留绑定），末条 succeeded（该次预留绑定）
        terminal_calls = recorder.submit_terminal.await_args_list
        assert len(terminal_calls) == 2
        first_record, second_record = (call.args[0] for call in terminal_calls)
        assert first_record.status == "failed"
        assert first_record.attempt_id == attempt_ids[0]
        assert first_record.reservation_id == reservation_ids[0]
        assert second_record.status == "succeeded"
        assert second_record.attempt_id == attempt_ids[1]
        assert second_record.reservation_id == reservation_ids[1]

    @pytest.mark.asyncio
    async def test_failed_attempt_terminal_carries_metadata_for_ledger(self):
        """失败尝试终态自带落账元数据（归属月 / retry_index），预留收敛可达账本。"""
        adapter = _adapter_fail_then_ok(failures=1)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        await executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok)
        first_record = recorder.submit_terminal.await_args_list[0].args[0]
        assert first_record.status == "failed"
        assert first_record.usage is None
        assert "adapter error" in first_record.error_code
        # 无观察（适配器异常）终态必须自带元数据：否则被 METADATA_INCOMPLETE
        # 阻断，该次失败事实与预留 settled 转换不可达账本
        assert first_record.metadata is not None
        assert first_record.metadata["month"]
        assert first_record.metadata["retry_index"] == 0
        assert first_record.metadata["scenario_id"] == "news_sentiment"
        assert first_record.metadata["connection_id"] == "conn-remote"
        assert first_record.metadata["actual_model"] is None  # R21：未知不伪装

    @pytest.mark.asyncio
    async def test_success_retry_observation_metadata_retry_index(self):
        """成功尝试的用量观察元数据携带该次 retry_index（终态计费按次归属）。"""
        adapter = _adapter_fail_then_ok(failures=1)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        await executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok)
        observations = [call.args[0] for call in recorder.observe_usage.call_args_list]
        assert len(observations) == 1
        assert observations[0].metadata["retry_index"] == 1
        # attempt 行同源携带该次 retry_index（两次尝试 [0, 1]，成功者为第二次）
        begin_rows = [call.kwargs["attempt_row"] for call in recorder.begin_attempt.await_args_list]
        assert [row["retry_index"] for row in begin_rows] == [0, 1]

    @pytest.mark.asyncio
    async def test_fee_reserve_rejected_on_retry_halts_candidates(self):
        """重试轮预留被拒（预算/owner invocation 级事实）→ 中断整个候选遍历。"""
        adapter = _adapter_always_fail()
        recorder = _recorder_mock()
        recorder.try_reserve = AsyncMock(
            side_effect=[
                ReservationOutcome(persisted=True, error_code=None, reservation=MagicMock()),
                ReservationOutcome(persisted=True, error_code="RESERVE_REJECTED", reservation=None),
            ]
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_fee_candidate(0, "conn-remote"), _candidate(1, "conn-b")), (_priced_conn(), _remote_conn("conn-b"))
            ),
            _validator_ok,
        )
        assert result.status == "failed"
        # 首尝试已出站失败，重试轮预留被拒即中断：第二候选零预留零派发
        assert recorder.try_reserve.await_count == 2
        recorder.mark_dispatched.assert_awaited_once()
        adapter.invoke.assert_awaited_once()
        decisions = result.candidate_decisions
        assert len(decisions) == 1
        assert decisions[0].decision == "rejected"
        assert "budget reserve rejected" in decisions[0].reason
        # 首尝试失败事实即时收敛（该次预留结算），无悬挂
        assert recorder.submit_terminal.await_count == 1
        assert recorder.submit_terminal.await_args.args[0].status == "failed"

    @pytest.mark.asyncio
    async def test_fee_dispatch_forbidden_halts_second_candidate(self):
        """派发绑定失权（费用型）中断整个候选遍历：第二候选零预留。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        recorder.mark_dispatched = AsyncMock(
            return_value=PersistenceOutcome(persisted=False, error_code="DB_UNAVAILABLE")
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_fee_candidate(0, "conn-remote"), _candidate(1, "conn-b")), (_priced_conn(), _remote_conn("conn-b"))
            ),
            _validator_ok,
        )
        assert result.status == "failed"
        recorder.try_reserve.assert_awaited_once()
        adapter.invoke.assert_not_awaited()
        assert len(result.candidate_decisions) == 1
        assert "budget dispatch forbidden" in result.candidate_decisions[0].reason

    @pytest.mark.asyncio
    async def test_deadline_mid_retry_leaves_no_pending_reservation(self):
        """重试轮前 deadline 耗尽：不建立新预留，首尝试失败事实已即时收敛。"""
        adapter = MagicMock()
        clock_state = {"t": 0.0}

        async def _invoke(*args, **kwargs):
            clock_state["t"] = 1_000_000.0  # 本次真实调用后 deadline 耗尽
            raise RuntimeError("upstream timeout")

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, clock=lambda: clock_state["t"])
        result = await executor.execute(
            _request(deadline=1_000_000.0),
            _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)),
            _validator_ok,
        )
        assert result.status == "failed"
        # 候选决策原因 = 停止重试的真实原因（deadline 耗尽，与既有语义一致）
        assert result.candidate_decisions[0].reason == "deadline exhausted"
        # 仅首尝试建立事实：一次调用、一次预留、一次 begin、一次失败终态；
        # 重试轮 deadline 检查先于新预留创建，无未结算悬挂
        adapter.invoke.assert_awaited_once()
        recorder.try_reserve.assert_awaited_once()
        recorder.begin_attempt.assert_awaited_once()
        recorder.submit_terminal.assert_awaited_once()
        failed_record = recorder.submit_terminal.await_args.args[0]
        assert failed_record.status == "failed"
        assert "adapter error" in failed_record.error_code  # 失败事实即时收敛，不被顶替

    @pytest.mark.asyncio
    async def test_incompatible_attempt_settles_its_reservation(self):
        """兼容失败（authorize 后、begin 前）即时提交 failed 终态结算该次预留。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        executor._compatibility.resolve_execution_params = MagicMock(
            return_value=MagicMock(compatible=False, reason="unsupported param", resolved_options={})
        )
        result = await executor.execute(
            _request(), _snapshot((_fee_candidate(0, "conn-remote"),), (_priced_conn(),)), _validator_ok
        )
        assert result.status == "failed"
        adapter.invoke.assert_not_awaited()
        recorder.begin_attempt.assert_not_awaited()
        # 该次尝试已预留 / 派发，失败终态经活跃预留背书收敛（F23），不留悬挂
        terminal_record = recorder.submit_terminal.await_args.args[0]
        assert terminal_record.status == "failed"
        assert "incompatible" in terminal_record.error_code
        assert terminal_record.reservation_id == recorder.mark_dispatched.await_args.kwargs["reservation_id"]
        assert terminal_record.metadata is not None
        assert terminal_record.metadata["month"]
        # P2-3：兼容解析需携带 provider/model，能力判定才能归一为 litellm 目录键
        compat_connection = executor._compatibility.resolve_execution_params.call_args.args[0]
        assert compat_connection["provider"] == "zhipu"
        assert compat_connection["model"] == "glm-4-air"

    @pytest.mark.asyncio
    async def test_usage_only_retry_reserve_recovery(self):
        """usage_only 首尝试预留降级后，重试轮可重新预留（逐尝试独立降级判定）。"""
        adapter = _adapter_fail_then_ok(failures=1)
        recorder = _recorder_mock()
        recorder.try_reserve = AsyncMock(
            side_effect=[
                ReservationOutcome(persisted=False, error_code="DB_UNAVAILABLE", reservation=None),
                ReservationOutcome(persisted=True, error_code=None, reservation=MagicMock()),
            ]
        )
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "succeeded"
        assert adapter._invoke_calls["n"] == 2
        # 首尝试进程内降级派发（预留 None），重试轮预留恢复成功并贯穿终态
        dispatch_ids = [call.kwargs["reservation_id"] for call in recorder.mark_dispatched.await_args_list]
        assert dispatch_ids[0] is None
        assert dispatch_ids[1] is not None
        terminal_records = [call.args[0] for call in recorder.submit_terminal.await_args_list]
        assert terminal_records[0].reservation_id is None
        assert terminal_records[1].reservation_id == dispatch_ids[1]


class TestF34TaskIdAndDuration:
    """F34：落账 task_id 用请求的真实子任务标识（非分派器 scene ID 占位）；
    终态携带真实尝试耗时（尝试起点 → 终态构造），不再恒 None。"""

    @pytest.mark.asyncio
    async def test_terminal_metadata_task_id_uses_request_task_not_scene_id(self):
        """候选携带 task_id="news_sentiment"（分派器 scene ID 占位，scenario_dispatch
        以 scenario_id 填充），request.task_id="sentiment"（真实子任务标识）——
        终态元数据 / 预留 / attempt 行三处同源取 request.task_id。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        # 显式构造 scene ID ≠ task_id 的候选（生产形态：dispatch 冻结 task_id=scenario_id）
        cand = dict(_candidate(0, "conn-remote"), task_id="news_sentiment")
        await executor.execute(_request(), _snapshot((cand,), (_remote_conn(),)), _validator_ok)
        record = recorder.submit_terminal.await_args.args[0]
        assert record.metadata["task_id"] == "sentiment"
        assert record.metadata["task_id"] != "news_sentiment"  # scene ID 占位不落账
        assert recorder.try_reserve.await_args.kwargs["task_id"] == "sentiment"
        assert recorder.begin_attempt.await_args.kwargs["attempt_row"]["task_id"] == "sentiment"

    @pytest.mark.asyncio
    async def test_reserve_month_same_source_as_terminal_metadata(self):
        """归属月同源核对（F19 剩余缺口收口）：预留 month 与终态元数据 month
        同取 execute 起点冻结值（调度入口与尝试入口口径一致）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        await executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok)
        reserve_month = recorder.try_reserve.await_args.kwargs["month"]
        terminal = recorder.submit_terminal.await_args.args[0]
        assert terminal.metadata["month"] == reserve_month
        assert reserve_month  # 冻结值非空（YYYYMM 由 execute 入口生成）

    @pytest.mark.asyncio
    async def test_success_terminal_carries_real_duration(self):
        """成功终态 duration_ms 为真实耗时（> 0，非恒 None）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        await executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok)
        record = recorder.submit_terminal.await_args.args[0]
        assert record.duration_ms is not None
        assert record.duration_ms > 0

    @pytest.mark.asyncio
    async def test_failed_terminal_carries_real_duration(self):
        """失败终态（适配器异常）同样携带真实耗时；重试轮独立计时。"""
        adapter = _adapter_fail_then_ok(failures=1)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        await executor.execute(_request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok)
        records = [call.args[0] for call in recorder.submit_terminal.await_args_list]
        assert records[0].status == "failed"
        assert records[0].duration_ms is not None and records[0].duration_ms > 0
        assert records[1].status == "succeeded"
        assert records[1].duration_ms is not None and records[1].duration_ms > 0

    @pytest.mark.asyncio
    async def test_cancelled_terminal_carries_real_duration(self):
        """取消终态（F19 受限清理新建记录）携带取消时点的真实耗时。"""
        adapter = MagicMock()

        async def _cancel(*args, **kwargs):
            raise asyncio.CancelledError()

        adapter.invoke = AsyncMock(side_effect=_cancel)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2
            await executor.execute(
                _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
            )
        record = recorder.submit_terminal.await_args.args[0]
        assert record.status == "cancelled"
        assert record.duration_ms is not None and record.duration_ms > 0


# ====================================================================
# F27 适配器异常四类分类 / 退避契约 / 路由策略
# ====================================================================


def _snapshot_with_route(route: dict, connections: tuple[ResolvedConnection | dict, ...]) -> ExecutionSnapshot:
    """F27：自定义路由条目（可携带策略键）的快照构造（其余契约同 _snapshot）。"""
    serialized = tuple(dataclasses.asdict(c) if isinstance(c, ResolvedConnection) else dict(c) for c in connections)
    return ExecutionSnapshot(
        snapshot_id="snap-1",
        run_id=None,
        config_revision=5,
        routes=(route,),
        connections=serialized,
        business_contract_versions={"sentiment": "v1"},
        security_scope_version=1,
        created_at="2026-10-16T00:00:00Z",
    )


def _route(candidates: tuple[dict, ...], **policy: Any) -> dict:
    route: dict[str, Any] = {"scenario_id": "news_sentiment", "route_revision": 1, "candidates": candidates}
    route.update(policy)
    return route


class TestF27FailureClassification:
    """F27 分类判据正本可测试性（映射表语义，不散落 if-else）与四类处置端到端。"""

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            pytest.param(
                AIContentRefusedError(Message("llm_err_content_policy")),
                "content_refused",
                id="refusal-error-terminal",
            ),
            pytest.param(TimeoutError("upstream timed out"), "transient", id="timeout-transient"),
            pytest.param(ConnectionError("connection reset"), "transient", id="network-transient"),
            pytest.param(
                RuntimeError("request rejected: content policy violation"),
                "content_refused",
                id="sdk-content-policy-terminal",
            ),
            pytest.param(
                RuntimeError("insufficient_quota: billing hard limit"),
                "no_retry_switchable",
                id="quota-no-retry",
            ),
            pytest.param(RuntimeError("opaque provider failure"), "no_retry_switchable", id="unknown-conservative"),
        ],
    )
    def test_classification_mapping(self, error: Exception, expected: str):
        assert _classify_adapter_failure(error) == expected

    @pytest.mark.asyncio
    async def test_content_refused_is_terminal_no_retry_no_fallback(self):
        """终止类：内容安全拒绝 → 单次调用即策略终态（不重试、不换候选绕过）。"""
        adapter = MagicMock()

        async def _invoke(*args, **kwargs):
            raise AIContentRefusedError(Message("llm_err_content_policy"), detail="provider refusal")

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot_with_route(
                _route((_candidate(0, "conn-remote"), _candidate(1, "conn-remote-2"))),
                (_remote_conn(), _remote_conn("conn-remote-2")),
            ),
            _validator_ok,
        )
        # invoke 仅 1 次 = 不重试 + 第二候选不遍历（同一适配器替身承载两候选）
        adapter.invoke.assert_awaited_once()
        assert result.status == "failed"
        assert result.outputs == ()
        # 策略终态决策：rejected + 稳定错误码（消费端按 CONTENT_REFUSED 映射）
        assert len(result.candidate_decisions) == 1
        decision = result.candidate_decisions[0]
        assert decision.decision == "rejected"
        assert decision.reason == "CONTENT_REFUSED"
        # 失败事实即时收敛（该次尝试 failed 终态，错误码为稳定码）
        terminal_call = recorder.submit_terminal.await_args
        assert terminal_call is not None
        assert terminal_call.args[0].status == "failed"
        assert terminal_call.args[0].error_code == "CONTENT_REFUSED"
        # D06-06：拒绝终态携带真实耗时（尝试起点 → 终态构造，非恒 None）
        assert terminal_call.args[0].duration_ms is not None
        assert terminal_call.args[0].duration_ms > 0

    @pytest.mark.asyncio
    async def test_content_policy_code_via_classifier_halts_too(self):
        """SDK 层内容策略异常（classify_error code=content_policy）同属终止类。"""
        adapter = MagicMock()

        async def _invoke(*args, **kwargs):
            raise RuntimeError("request rejected: content policy violation")

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        adapter.invoke.assert_awaited_once()
        assert result.candidate_decisions[0].reason == "CONTENT_REFUSED"

    @pytest.mark.asyncio
    async def test_params_rejected_stable_code_across_ledger_diagnosis_and_receipt(self):
        """N20：严格出口 HTTP 422 参数被拒 → 账本终态 / 用户诊断 / 业务回执同源稳定码。

        三处消费同一脱敏码 ``provider_params_rejected``（与适配器外发审计
        error_category 一致），不以异常类名代替；不放宽重试（同连接单次出站）。
        """
        adapter = MagicMock()

        async def _invoke(*args, **kwargs):
            raise AIProviderParamsRejectedError(detail="Provider rejected request parameters with HTTP 422")

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)),
            _validator_ok,
        )
        # 不放宽重试：参数被拒不重试同一连接（单次出站）
        adapter.invoke.assert_awaited_once()
        assert result.status == "failed"
        # 候选终态（模型管理明细 / 业务回执消费同一 reason）
        decision = result.candidate_decisions[0]
        assert decision.reason == "provider_params_rejected"
        # 业务回执（新闻分类失败原因由候选终态 reason 拼装）同源稳定码
        assert "; ".join(d.reason for d in result.candidate_decisions) == "provider_params_rejected"
        # 账本终态错误码同源
        terminal_call = recorder.submit_terminal.await_args
        assert terminal_call.args[0].status == "failed"
        assert terminal_call.args[0].error_code == "provider_params_rejected"
        # R9：稳定码不含异常类名，也不含原始提供方正文
        assert "AIProviderParamsRejectedError" not in decision.reason

    @pytest.mark.asyncio
    async def test_no_retry_switchable_moves_to_next_candidate(self):
        """不重试可切换类（未知异常保守不重试）→ 首候选单次失败即切换第二候选。"""
        adapter = MagicMock()
        calls: list[str] = []

        async def _invoke(_req, conn, _deadline, _ctx):
            calls.append(conn.connection_id)
            if conn.connection_id == "conn-remote":
                raise RuntimeError("opaque provider failure")
            return AdapterResponse(content="ok", usage=None, actual_model="glm-4-air", metadata={})

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-remote"), _candidate(1, "conn-remote-2")),
                (_remote_conn(), _remote_conn("conn-remote-2")),
            ),
            _validator_ok,
        )
        assert result.status == "succeeded"
        # 首候选仅 1 次调用（不重试），随后切换第二候选
        assert calls == ["conn-remote", "conn-remote-2"]

    @pytest.mark.asyncio
    async def test_transient_exhausted_then_switches_candidate(self):
        """瞬态类重试预算耗尽（默认 1 重试 = 2 次调用）→ 结束本候选并切换。"""
        adapter = MagicMock()
        calls: list[str] = []

        async def _invoke(_req, conn, _deadline, _ctx):
            calls.append(conn.connection_id)
            if conn.connection_id == "conn-remote":
                raise TimeoutError("upstream timed out")
            return AdapterResponse(content="ok", usage=None, actual_model="glm-4-air", metadata={})

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        with patch("services.ai_service.scenario_executor.asyncio.sleep", new=AsyncMock()):
            result = await executor.execute(
                _request(),
                _snapshot(
                    (_candidate(0, "conn-remote"), _candidate(1, "conn-remote-2")),
                    (_remote_conn(), _remote_conn("conn-remote-2")),
                ),
                _validator_ok,
            )
        assert result.status == "succeeded"
        assert calls.count("conn-remote") == 2  # 首尝试 + 1 重试（瞬态预算耗尽）
        assert calls[-1] == "conn-remote-2"


class TestF27BackoffContract:
    """F27 退避契约：Retry-After 尊重（不截断为基线）+ 上限保护 + 基线指数 + deadline clamp。"""

    @staticmethod
    def _err(retry_after: Any) -> TimeoutError:
        err = TimeoutError("upstream timed out")
        if retry_after is not None:
            err.retry_after = retry_after
        return err

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("retry_after", "retry_index", "now", "deadline", "expected"),
        [
            pytest.param(5, 0, 0.0, 1_000_000.0, 5.0, id="respect-retry-after-over-base"),
            pytest.param(9999, 0, 0.0, 1_000_000.0, 60.0, id="cap-malicious-value"),
            pytest.param(60.0, 0, 0.0, 1_000_000.0, 60.0, id="cap-boundary-inclusive"),
            pytest.param("2.5", 0, 0.0, 1_000_000.0, 2.5, id="numeric-string-honored"),
            pytest.param("Wed, 21 Oct 2099 07:28:00 GMT", 0, 0.0, 1_000_000.0, 60.0, id="http-date-honored-capped"),
            pytest.param(0, 0, 0.0, 1_000_000.0, 1.0, id="non-positive-falls-back"),
            pytest.param(True, 0, 0.0, 1_000_000.0, 1.0, id="bool-rejected"),
            pytest.param(None, 1, 0.0, 1_000_000.0, 2.0, id="exponential-base-retry-index-1"),
            pytest.param(None, 5, 0.0, 1_000_000.0, 2.0, id="exponential-base-capped-at-2"),
            pytest.param(60, 0, 999_997.0, 1_000_000.0, 3.0, id="clamped-to-remaining-deadline"),
        ],
    )
    async def test_backoff_sleep_duration(
        self, retry_after: Any, retry_index: int, now: float, deadline: float, expected: float
    ):
        executor = _executor(_adapter_ok(), _recorder_mock(), validate=_validator_ok)
        with patch("services.ai_service.scenario_executor.asyncio.sleep", new=AsyncMock()) as fake_sleep:
            await executor._backoff(
                self._err(retry_after), _request(deadline=deadline), lambda: now, retry_index=retry_index
            )
        fake_sleep.assert_awaited_once_with(expected)

    @pytest.mark.asyncio
    async def test_retry_after_from_real_rate_limit_response_headers(self):
        """P0-4：真实 litellm RateLimitError 的退避头在 response.headers（retry_after 恒 None）。"""
        import httpx
        from litellm.exceptions import RateLimitError

        response = httpx.Response(
            429,
            headers={"Retry-After": "12"},
            request=httpx.Request("POST", "https://example.test"),
        )
        err = RateLimitError("rate limited", llm_provider="openai", model="gpt-4o", response=response)
        executor = _executor(_adapter_ok(), _recorder_mock(), validate=_validator_ok)
        with patch("services.ai_service.scenario_executor.asyncio.sleep", new=AsyncMock()) as fake_sleep:
            await executor._backoff(err, _request(deadline=1_000_000.0), lambda: 0.0)
        fake_sleep.assert_awaited_once_with(12.0)

    @pytest.mark.asyncio
    async def test_retry_after_from_error_headers_case_insensitive(self):
        """P0-4：error.headers 兜底且头名大小写无关。"""

        class _HeaderError(Exception):
            headers = {"RETRY-AFTER": "7"}

        executor = _executor(_adapter_ok(), _recorder_mock(), validate=_validator_ok)
        with patch("services.ai_service.scenario_executor.asyncio.sleep", new=AsyncMock()) as fake_sleep:
            await executor._backoff(_HeaderError("429"), _request(deadline=1_000_000.0), lambda: 0.0)
        fake_sleep.assert_awaited_once_with(7.0)

    def test_parse_retry_after_http_date(self):
        """P0-4：RFC 7231 HTTP-date 解析为相对当前墙钟的正秒数。"""
        from datetime import UTC, datetime

        target = datetime(2099, 10, 21, 7, 28, 0, tzinfo=UTC)
        assert (
            _parse_retry_after_seconds(target.strftime("%a, %d %b %Y %H:%M:%S GMT"), now_wall=target.timestamp() - 30)
            == 30.0
        )
        assert _parse_retry_after_seconds("Wed, 21 Oct 2099 07:28:00 GMT", now_wall=target.timestamp() + 1) is None


class TestF27RoutePolicy:
    """F27 路由冻结快照策略消费：零重试 / 禁备用生效；键缺失 / 非法回退默认（R21）。"""

    @pytest.mark.asyncio
    async def test_zero_transient_retries_policy(self):
        """路由保存零重试策略（transient_retries=0）：瞬态失败也不重试（仅 1 次调用）。"""
        adapter = _adapter_fail_then_ok(failures=1)  # 首次瞬态失败、第二次本可成功
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot_with_route(_route((_candidate(0, "conn-remote"),), transient_retries=0), (_remote_conn(),)),
            _validator_ok,
        )
        # 默认策略应为 2 次调用（首尝试 + 1 重试）；零重试生效 → 1 次
        assert adapter._invoke_calls["n"] == 1
        assert result.status == "failed"

    @pytest.mark.asyncio
    async def test_fallback_disabled_dispatches_first_only_on_failure(self):
        """禁备用策略：首候选失败耗尽后不切换，其余候选显式 skipped（不静默，R21）。"""
        adapter = MagicMock()

        async def _invoke(_req, conn, _deadline, _ctx):
            raise TimeoutError("upstream timed out")

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        with patch("services.ai_service.scenario_executor.asyncio.sleep", new=AsyncMock()):
            result = await executor.execute(
                _request(),
                _snapshot_with_route(
                    _route(
                        (_candidate(0, "conn-remote"), _candidate(1, "conn-remote-2")),
                        fallback_enabled=False,
                    ),
                    (_remote_conn(), _remote_conn("conn-remote-2")),
                ),
                _validator_ok,
            )
        calls = [call.args[1].connection_id for call in adapter.invoke.await_args_list]
        assert calls == ["conn-remote", "conn-remote"]  # 只遍历首候选（默认重试预算）
        assert result.status == "failed"
        skipped = [d for d in result.candidate_decisions if d.decision == "skipped"]
        assert len(skipped) == 1
        assert skipped[0].candidate_index == 1
        assert skipped[0].connection_id == "conn-remote-2"
        assert skipped[0].reason == "fallback disabled by route policy"

    @pytest.mark.asyncio
    async def test_fallback_disabled_skips_remaining_on_success(self):
        """禁备用策略：首候选成功也须显式 skipped 其余候选（成功 return 点同样追加）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot_with_route(
                _route(
                    (_candidate(0, "conn-remote"), _candidate(1, "conn-remote-2")),
                    fallback_enabled=False,
                ),
                (_remote_conn(), _remote_conn("conn-remote-2")),
            ),
            _validator_ok,
        )
        assert result.status == "succeeded"
        assert len(result.candidate_decisions) == 2
        assert result.candidate_decisions[0].decision == "succeeded"
        assert result.candidate_decisions[1].decision == "skipped"
        assert result.candidate_decisions[1].reason == "fallback disabled by route policy"

    @pytest.mark.asyncio
    async def test_invalid_route_keys_fall_back_to_defaults(self):
        """非法路由策略键（非 int / 非 bool）：回退构造默认，不伪装策略生效（R21）。"""
        adapter = _adapter_fail_then_ok(failures=1)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot_with_route(
                _route((_candidate(0, "conn-remote"),), transient_retries="2", fallback_enabled="no"),
                (_remote_conn(),),
            ),
            _validator_ok,
        )
        # 默认策略：首次失败 + 1 重试成功（非法键值未被消费为策略）
        assert adapter._invoke_calls["n"] == 2
        assert result.status == "succeeded"


class TestF29DeadlineEnforcement:
    """F29 deadline 全程覆盖：排队等待受请求级冻结绝对 deadline 约束。

    语义基线：``request.deadline`` 为入口冻结的单调绝对截止；连接并发许可的
    排队等待同样消耗该预算——超时候选记 skipped 并收敛整个候选遍历（排队不得
    无限等待，过期后不得再做新准备启动出站）。
    """

    @pytest.mark.asyncio
    async def test_queued_permit_exceeds_deadline_skips_candidate(self):
        """许可排队超时：skipped + 原因记录，零预留零适配器调用，许可不泄漏。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        fake_now = 1000.0
        executor = _executor(adapter, recorder, validate=_validator_ok, clock=lambda: fake_now)
        # 预占同连接并发许可（loop-local state，R11）：Executor 排队将阻塞至 deadline 耗尽
        state = get_loop_local(_LOOP_STATE_KEY, _LoopState)
        permit = asyncio.Semaphore(1)
        await permit.acquire()
        state.semaphores["conn-remote"] = (1, permit)
        request = _request(deadline=fake_now + 0.05)

        result = await executor.execute(
            request, _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(concurrency=1),)), _validator_ok
        )

        assert result.status == "failed"
        assert len(result.candidate_decisions) == 1
        assert result.candidate_decisions[0].decision == "skipped"
        assert result.candidate_decisions[0].reason == "deadline exhausted waiting for connection permit"
        # 零副作用：未预留、未派发、未执行适配器（过期后不得新出站）
        recorder.try_reserve.assert_not_awaited()
        adapter.invoke.assert_not_awaited()
        # 许可未被排队者获得（wait_for 超时不泄漏 acquire）
        assert permit.locked() is True

    @pytest.mark.asyncio
    async def test_queued_permit_timeout_breaks_remaining_candidates(self):
        """许可排队超时收敛整个遍历（break）：后续候选不再产生决策。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        fake_now = 1000.0
        executor = _executor(adapter, recorder, validate=_validator_ok, clock=lambda: fake_now)
        state = get_loop_local(_LOOP_STATE_KEY, _LoopState)
        permit = asyncio.Semaphore(1)
        await permit.acquire()
        state.semaphores["conn-remote"] = (1, permit)
        request = _request(deadline=fake_now + 0.05)

        result = await executor.execute(
            request,
            _snapshot(
                (_candidate(0, "conn-remote"), _candidate(1, "conn-remote")),
                (_remote_conn(concurrency=1),),
            ),
            _validator_ok,
        )

        # break 语义：仅首个候选有决策（continue 会使第二候选重复排队并再记 skipped）
        assert len(result.candidate_decisions) == 1
        assert result.candidate_decisions[0].decision == "skipped"

    @pytest.mark.asyncio
    async def test_permit_wait_with_budget_executes_and_releases(self):
        """预算充足时排队正常通过：执行成功且许可释放（finally 语义，不泄漏）。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, clock=lambda: 1000.0)
        state = get_loop_local(_LOOP_STATE_KEY, _LoopState)
        permit = asyncio.Semaphore(1)
        state.semaphores["conn-remote"] = (1, permit)

        result = await executor.execute(
            _request(deadline=1030.0),
            _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(concurrency=1),)),
            _validator_ok,
        )

        assert result.status == "succeeded"
        assert permit.locked() is False


class TestF01DeadlineClockOriginIndependence:
    """TP16-F01：请求截止必须相对当前单调时钟构造，不得依赖宿主时钟原点。

    helper ``_request`` 默认截止取 ``asyncio.get_running_loop().time() + 预算``；
    ScenarioExecutor.execute 默认同样取 ``loop.time``。若 helper 硬编码绝对秒数，
    宿主单调时钟原点 ≥ 该值（uptime 超过约 11.6 天）时，成功 / 取消用例会在
    adapter.invoke 前被判 deadline exhausted（假失败 / 绕过取消注入点）。
    """

    @pytest.mark.asyncio
    async def test_default_request_deadline_tracks_loop_origin(self, monkeypatch):
        """helper 默认截止随循环时钟原点平移（大原点下不得沿用硬编码绝对值）。"""
        loop = asyncio.get_running_loop()
        real_time = loop.time
        origin = 2_000_000.0
        monkeypatch.setattr(loop, "time", lambda: real_time() + origin)

        now = loop.time()
        request = _request()

        assert now > 1_000_000.0  # 大原点下旧硬编码 deadline 必然已过期
        assert request.deadline == pytest.approx(now + _REQUEST_DEADLINE_BUDGET_S, abs=0.5)

    @pytest.mark.asyncio
    async def test_default_request_succeeds_at_large_loop_origin(self, monkeypatch):
        """端到端：helper 默认截止与未注入 clock 的 executor 共用同一循环时钟。"""
        loop = asyncio.get_running_loop()
        real_time = loop.time
        origin = 2_000_000.0
        monkeypatch.setattr(loop, "time", lambda: real_time() + origin)

        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )

        assert result.status == "succeeded"
        adapter.invoke.assert_awaited_once()
        terminal = recorder.submit_terminal.await_args.args[0]
        assert terminal.status == "succeeded"

    @pytest.mark.asyncio
    async def test_success_identical_at_zero_and_large_fake_clock_origin(self):
        """假时钟原点平移：now=0 与 now=200 万下 now+30 的成功结果一致且各调用一次。"""
        outcomes: list[tuple[str, dict[str, Any]]] = []
        for origin in (0.0, 2_000_000.0):
            adapter = _adapter_ok()
            recorder = _recorder_mock()
            executor = _executor(adapter, recorder, validate=_validator_ok, clock=lambda origin=origin: origin)
            result = await executor.execute(
                _request(deadline=origin + 30.0),
                _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)),
                _validator_ok,
            )
            assert result.status == "succeeded"
            adapter.invoke.assert_awaited_once()
            output = result.outputs[0]
            assert isinstance(output, ScenarioOutput)
            outcomes.append((result.status, dict(output.output)))

        assert outcomes[0] == outcomes[1]
        assert outcomes[0] == ("succeeded", {"label": "中性"})

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates_at_large_fake_clock_origin(self):
        """大原点下适配器 await 后抛 CancelledError：原样传播 + 终态 cancelled。"""
        origin = 2_000_000.0
        adapter = MagicMock()

        async def _cancel(*args, **kwargs):
            raise asyncio.CancelledError()

        adapter.invoke = AsyncMock(side_effect=_cancel)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, clock=lambda: origin)

        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 断言目标即异常类型本身（取消必须裸传播不被包装为失败）
            await executor.execute(
                _request(deadline=origin + 30.0),
                _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)),
                _validator_ok,
            )

        adapter.invoke.assert_awaited_once()
        recorder.submit_terminal.assert_awaited_once()
        record = recorder.submit_terminal.await_args.args[0]
        assert record.status == "cancelled"
        assert record.error_code == "CANCELLED"

    @pytest.mark.asyncio
    async def test_explicit_past_deadline_still_exhausts_at_large_origin(self):
        """大原点下显式 now-1 仍按 deadline exhausted 跳过，零预留零适配器调用。"""
        origin = 2_000_000.0
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, clock=lambda: origin)

        result = await executor.execute(
            _request(deadline=origin - 1.0),
            _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)),
            _validator_ok,
        )

        assert result.status == "failed"
        assert len(result.candidate_decisions) == 1
        decision = result.candidate_decisions[0]
        assert decision.decision == "skipped"
        assert decision.reason == "deadline exhausted"
        adapter.invoke.assert_not_awaited()
        recorder.try_reserve.assert_not_awaited()


class TestReservationAmountEstimation:
    """F19：预留金额按连接计价快照 + 请求 payload 估算（未知不以 0 占位，R21）。"""

    def _pricing(self, **overrides: Any) -> ConnectionPricing:
        kwargs: dict[str, Any] = {
            "mode": "estimate_cost",
            "pricing_unit": "llm_tokens",
            "price_source": "user",
            "input_price_per_m": Decimal("2.00"),
            "output_price_per_m": Decimal("8.00"),
            "cache_read_price_per_m": None,
            "cache_write_price_per_m": None,
            "encoder_price_per_m": None,
            "fx_to_cny": Decimal("7.2"),
            "price_effective_at": None,
        }
        kwargs.update(overrides)
        return ConnectionPricing(**kwargs)

    def test_llm_tokens_uses_declared_max_tokens(self, monkeypatch):
        """声明 max_tokens → 输出按声明值预留；金额 = Decimal 4 位半进（CNY）。"""
        monkeypatch.setattr(
            "services.ai_service.scenario_executor._estimate_tokens",
            lambda text, model=None: {"系统提示": 200, "测试新闻": 800}.get(text, 0),
        )
        amount = _estimate_reservation_amount(
            self._pricing(),
            {"system_prompt": "系统提示", "prompt": "测试新闻", "max_tokens": 500},
            model="glm-4-air",
        )
        assert amount == "0.0432"

    def test_llm_tokens_reserves_output_constant_when_max_tokens_absent(self, monkeypatch):
        """未声明 max_tokens → 输出按 OUTPUT_RESERVE_TOKENS 保守预留（不低估）。"""
        monkeypatch.setattr(
            "services.ai_service.scenario_executor._estimate_tokens",
            lambda text, model=None: {"系统提示": 200, "测试新闻": 800}.get(text, 0),
        )
        amount = _estimate_reservation_amount(
            self._pricing(), {"system_prompt": "系统提示", "prompt": "测试新闻"}, model="glm-4-air"
        )
        assert amount == "0.2448"

    def test_encoder_pricing_estimates_from_texts(self, monkeypatch):
        """encoder_input_tokens 计量：按 payload texts 逐条估算求和后计价。"""
        monkeypatch.setattr(
            "services.ai_service.scenario_executor._estimate_tokens",
            lambda text, model=None: 300 if text in {"新闻一", "新闻二"} else 0,
        )
        pricing = self._pricing(pricing_unit="encoder_input_tokens", encoder_price_per_m=Decimal("1.00"))
        amount = _estimate_reservation_amount(pricing, {"texts": ["新闻一", "新闻二"]}, model="local")
        assert amount == "0.0043"

    def test_unknown_pricing_or_policy_returns_none(self):
        """计价缺失 / 非 estimate_cost → None（usage_only 语义，不伪装 0 成本）。"""
        assert _estimate_reservation_amount(None, {"prompt": "x"}, model="m") is None
        assert _estimate_reservation_amount(self._pricing(mode="usage_only"), {"prompt": "x"}, model="m") is None

    def test_missing_usage_evidence_returns_none(self):
        """payload 无可估算用量（空 payload / 无 texts）→ None（不臆造金额）。"""
        assert _estimate_reservation_amount(self._pricing(), {}, model="m") is None
        encoder = self._pricing(pricing_unit="encoder_input_tokens", encoder_price_per_m=Decimal("1.00"))
        assert _estimate_reservation_amount(encoder, {"prompt": "x"}, model="m") is None

    def test_llm_tokens_counts_schema_and_tool_call_arguments(self, monkeypatch):
        """M09：正文不变仅扩大 tools schema / 历史工具参数 → 估算随之增大。"""
        monkeypatch.setattr(
            "services.ai_service.scenario_executor._estimate_tokens",
            lambda text, model=None: len(text or ""),
        )
        body = {"system_prompt": "系统提示", "prompt": "研究问题", "max_tokens": 100}
        tight = {
            **body,
            "tool_calls_text": "search:{}",
            "tools_schema": '{"name": "search"}',
            "output_schema": '{"type": "object"}',
        }
        wide = {
            **body,
            "tool_calls_text": 'search:{"query": "' + "q" * 400 + '"}',
            "tools_schema": '{"name": "search", "description": "' + "d" * 400 + '"}',
            "output_schema": '{"type": "object", "properties": {"score": {"type": "number"}}}',
        }
        tight_amount = _estimate_reservation_amount(self._pricing(), tight, model="m")
        wide_amount = _estimate_reservation_amount(self._pricing(), wide, model="m")
        assert tight_amount is not None and wide_amount is not None
        assert Decimal(wide_amount) > Decimal(tight_amount)

    def test_unestimable_projection_returns_none(self, monkeypatch):
        """M09 / R21：投影标记不可估（图片等无计费语义输入）→ 不产生数值。"""
        monkeypatch.setattr(
            "services.ai_service.scenario_executor._estimate_tokens",
            lambda text, model=None: len(text or ""),
        )
        payload = {"system_prompt": "系统提示", "prompt": "研究问题", "unestimable_input": True}
        assert _estimate_reservation_amount(self._pricing(), payload, model="m") is None

    def test_chat_estimation_payload_covers_full_projection(self):
        """M09：chat 投影字段齐全——正文 + 历史工具参数 + tools/output_tools
        schema + output schema + max_output_tokens。"""
        request = ChatTurnRequest(
            model_call_id="mc-m09",
            messages=(
                ChatMessage(role="user", content_parts=(TextContentPart(text="研究问题"),)),
                ChatMessage(
                    role="assistant",
                    content_parts=(),
                    assistant_tool_calls=(AssistantToolCall(call_id="c1", name="search", arguments_json='{"q": "x"}'),),
                ),
                ChatMessage(role="tool", content_parts=(TextContentPart(text="工具结果"),), tool_call_id="c1"),
            ),
            instructions=("系统提示",),
            tools=(
                FunctionToolSpec(
                    name="search", description="检索", json_schema={"type": "object"}, schema_version="v1"
                ),
            ),
            output_schema={"type": "object", "properties": {"score": {"type": "number"}}},
            frozen_params={},
            max_output_tokens=256,
            deadline=0.0,
            output_tools=(
                FunctionToolSpec(
                    name="final",
                    description="结构 final",
                    json_schema={"type": "object"},
                    schema_version="v1",
                    output_tool=True,
                ),
            ),
        )
        payload = _chat_estimation_payload(request)
        assert payload["system_prompt"] == "系统提示"
        assert payload["prompt"] == "研究问题\n工具结果"
        assert "search" in payload["tool_calls_text"] and '{"q": "x"}' in payload["tool_calls_text"]
        assert "检索" in payload["tools_schema"]
        assert "final" in payload["output_tools_schema"]
        assert "score" in payload["output_schema"]
        assert payload["max_tokens"] == 256
        assert "unestimable_input" not in payload

    def test_chat_estimation_payload_counts_image_tokens(self):
        """S8 步骤 B：内联图片按字节保守折算 token 参与预留（不再不可估）。"""
        request = ChatTurnRequest(
            model_call_id="mc-m09-img",
            messages=(
                ChatMessage(
                    role="user",
                    content_parts=(
                        ImageContentPart(mime="image/png", binary_ref="data:image/png;base64," + "A" * 4096),
                    ),
                ),
            ),
            instructions=(),
            tools=(),
            output_schema=None,
            frozen_params={},
            max_output_tokens=None,
            deadline=0.0,
        )
        payload = _chat_estimation_payload(request)
        assert payload["image_tokens"] >= 85
        assert "unestimable_input" not in payload
        assert _estimate_reservation_amount(self._pricing(), payload, model="m") is not None


class TestC12TenacityRetryContract:
    """C12（ADR-0018 承接 / ADR-0014 §1 重试路线）：同候选瞬态重试由 Tenacity
    ``AsyncRetrying`` 承接，参数契约与原自管实现逐项等价（次数 / 指数退避 /
    Retry-After 取大 / deadline clamp / 逐次授权计量）；内容拒绝不重试不换模型。
    """

    @staticmethod
    def _err(retry_after: Any) -> TimeoutError:
        err = TimeoutError("upstream timed out")
        if retry_after is not None:
            err.retry_after = retry_after
        return err

    @pytest.mark.asyncio
    async def test_retry_path_uses_tenacity_async_retrying(self, monkeypatch):
        """RED（C12）：重试路径经 AsyncRetrying 承接，构造契约锁定原语义。

        - ``stop`` 次数 = 首次 + retry_attempts（默认 1 → 2）；
        - ``reraise=True``：次数耗尽重抛原异常（外层转 failed，reason 不回归）；
        - ``wait`` / ``retry`` 为注入的退避 / 瞬态判定策略。
        """
        import services.ai_service.scenario_executor as se_module

        constructed: dict[str, Any] = {}
        real_cls = getattr(se_module, "AsyncRetrying", None)
        if real_cls is None:
            pytest.fail("C12: scenario_executor 未从 tenacity 导入 AsyncRetrying（重试仍为自管实现）")

        class _SpyAsyncRetrying(real_cls):
            def __init__(self, *args: Any, **kwargs: Any):
                constructed.update(kwargs)
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(se_module, "AsyncRetrying", _SpyAsyncRetrying)
        adapter = _adapter_fail_then_ok(failures=1)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "succeeded"
        assert adapter._invoke_calls["n"] == 2  # 重试确实发生（spy 未改变行为）
        assert constructed.get("reraise") is True
        stop = constructed.get("stop")
        assert stop is not None and stop.max_attempt_number == 2
        assert callable(constructed.get("wait"))
        assert callable(constructed.get("retry"))

    @pytest.mark.asyncio
    async def test_retry_wait_sequence_exponential_backoff(self):
        """端到端退避序列不回归：2 次瞬态失败 → sleep [1.0, 2.0]（指数 + 封顶）。"""
        adapter = _adapter_always_fail()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, retry_attempts=2, retry_max_attempts=2)
        with patch("services.ai_service.scenario_executor.asyncio.sleep", new=AsyncMock()) as fake_sleep:
            result = await executor.execute(
                _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
            )
        assert result.status == "failed"
        assert adapter.invoke.await_count == 3  # 首次 + 2 重试（上限形态）
        assert [call.args[0] for call in fake_sleep.await_args_list] == [1.0, 2.0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("retry_after", "expected"),
        [
            pytest.param(5, 5.0, id="respect-retry-after"),
            pytest.param(9999, 60.0, id="cap-malicious-value"),
            pytest.param("2.5", 2.5, id="numeric-string"),
        ],
    )
    async def test_retry_after_in_retry_path(self, retry_after: Any, expected: float):
        """端到端 Retry-After 取大 + 上限保护（修复 429 等待失真的契约不回归）。"""
        adapter = MagicMock()
        calls = {"n": 0}

        async def _invoke(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise self._err(retry_after)
            return AdapterResponse(content="ok", usage=None, actual_model="glm-4-air", metadata={})

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        # 预算充足（120s）：隔离 Retry-After 上限保护语义，不受 deadline clamp 干扰
        with patch("services.ai_service.scenario_executor.asyncio.sleep", new=AsyncMock()) as fake_sleep:
            result = await executor.execute(
                _request(deadline=asyncio.get_running_loop().time() + 120.0),
                _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)),
                _validator_ok,
            )
        assert result.status == "succeeded"
        assert [call.args[0] for call in fake_sleep.await_args_list] == [expected]

    @pytest.mark.asyncio
    async def test_backoff_clamped_to_remaining_deadline_in_retry_path(self):
        """端到端 deadline clamp：剩余预算 3s < Retry-After 60s → sleep 3.0。"""
        adapter = MagicMock()
        calls = {"n": 0}
        fake_now = {"t": 0.0}

        async def _invoke(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                fake_now["t"] = 999_997.0  # 首次失败后推进时钟：剩余 deadline 3s
                raise self._err(60)
            return AdapterResponse(content="ok", usage=None, actual_model="glm-4-air", metadata={})

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, clock=lambda: fake_now["t"])
        with patch("services.ai_service.scenario_executor.asyncio.sleep", new=AsyncMock()) as fake_sleep:
            result = await executor.execute(
                _request(deadline=1_000_000.0),
                _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)),
                _validator_ok,
            )
        assert result.status == "succeeded"
        assert [call.args[0] for call in fake_sleep.await_args_list] == [3.0]

    @pytest.mark.asyncio
    async def test_deadline_exhausted_between_attempts_stops_retries(self):
        """逐尝试 deadline 检查（C12 原语义）：第二次尝试前耗尽 → 恰好 1 次调用。"""
        adapter = MagicMock()
        calls = {"n": 0}
        fake_now = {"t": 0.0}

        async def _invoke(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                fake_now["t"] = 1_000_000.0  # 耗尽剩余 deadline
                raise self._err(None)
            return AdapterResponse(content="ok", usage=None, actual_model="glm-4-air", metadata={})

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok, clock=lambda: fake_now["t"])
        with patch("services.ai_service.scenario_executor.asyncio.sleep", new=AsyncMock()):
            result = await executor.execute(
                _request(deadline=1_000_000.0),
                _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)),
                _validator_ok,
            )
        assert result.status == "failed"
        assert calls["n"] == 1  # deadline 耗尽后不再启动新尝试（不越 deadline 出站）
        recorder.submit_terminal.assert_awaited_once()  # 唯一失败尝试即时收敛

    @pytest.mark.asyncio
    async def test_content_refused_no_retry_no_model_switch(self):
        """内容拒绝（C12/AC11）：不重试不换候选，策略终态 + halt（禁止规避）。"""
        adapter = MagicMock()

        async def _invoke(*_args, **_kwargs):
            raise AIContentRefusedError(Message("llm_err_content_policy"), detail="provider refusal")

        adapter.invoke = AsyncMock(side_effect=_invoke)
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-remote"), _candidate(1, "conn-remote-2")),
                (_remote_conn(), _remote_conn("conn-remote-2")),
            ),
            _validator_ok,
        )
        assert result.status == "failed"
        adapter.invoke.assert_awaited_once()  # 不重试
        decisions = result.candidate_decisions
        assert len(decisions) == 1  # 不换候选（halt 中断遍历）
        assert decisions[0].decision == "rejected"
        assert "CONTENT_REFUSED" in decisions[0].reason
        terminal = recorder.submit_terminal.await_args.args[0]
        assert terminal.status == "failed"
        assert terminal.error_code == "CONTENT_REFUSED"


class TestEntryProtocolSeparation:
    """检视 M01：新旧入口协议分别校验——聊天适配器只实现 ``invoke_chat`` 也可注册，
    旧入口派发前淘汰（零预留），不出现执行期 AttributeError。"""

    def test_chat_only_adapter_registers_without_legacy_invoke(self):
        class _ChatOnlyAdapter:
            async def invoke_chat(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover - 形状对象
                raise NotImplementedError

        _executor(_ChatOnlyAdapter(), _recorder_mock())  # 不抛 TypeError

    @pytest.mark.asyncio
    async def test_chat_only_adapter_rejected_by_legacy_entry_before_reserve(self):
        class _ChatOnlyAdapter:
            invoked_chat = False

            async def invoke_chat(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover - 旧入口不触达
                type(self).invoked_chat = True
                raise AssertionError("chat adapter must not be invoked by legacy entry")

        recorder = _recorder_mock()
        executor = _executor(_ChatOnlyAdapter(), recorder, validate=_validator_ok)
        result = await executor.execute(
            _request(), _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)), _validator_ok
        )
        assert result.status == "failed"
        assert len(result.candidate_decisions) == 1
        assert "no legacy invoke adapter" in result.candidate_decisions[0].reason
        assert _ChatOnlyAdapter.invoked_chat is False
        recorder.try_reserve.assert_not_awaited()  # 零预留副作用


class TestAdapterFailureReasonStableCodes:
    """P0-4：适配器失败原因码对非 AppError 的参数拒绝同样稳定（桥层可转译）。"""

    def test_litellm_unsupported_params_surfaces_provider_params_rejected(self):
        from litellm.exceptions import UnsupportedParamsError

        err = UnsupportedParamsError("unsupported", llm_provider="openai", model="m")
        assert _adapter_failure_reason(err) == "provider_params_rejected"

    def test_litellm_unprocessable_entity_surfaces_provider_params_rejected(self):
        """独立 422 分支（非 BadRequestError 子类）同样输出参数拒绝稳定码。"""
        import httpx
        from litellm.exceptions import UnprocessableEntityError

        response = httpx.Response(422, request=httpx.Request("POST", "https://example.test"))
        err = UnprocessableEntityError("unprocessable", model="m", llm_provider="openai", response=response)
        assert _adapter_failure_reason(err) == "provider_params_rejected"

    def test_litellm_bad_request_not_misclassified_as_params_rejected(self):
        """纯 400 不被误归为 provider_params_rejected（保留既有 generic 表述）。"""
        import httpx
        from litellm.exceptions import BadRequestError

        response = httpx.Response(400, request=httpx.Request("POST", "https://example.test"))
        err = BadRequestError("bad request", model="m", llm_provider="openai", response=response)
        assert _adapter_failure_reason(err) == "adapter error: BadRequestError"
        assert _adapter_failure_reason(err) != "provider_params_rejected"

    def test_app_error_stable_code_preserved(self):
        from core.errors import AIProviderParamsRejectedError

        assert _adapter_failure_reason(AIProviderParamsRejectedError("detail")) == "provider_params_rejected"

    def test_unknown_exception_keeps_type_name(self):
        assert _adapter_failure_reason(ValueError("boom")) == "adapter error: ValueError"


# ---------------------------------------------------------------------------
# P1-4：旧链单 prompt 入口的 on_chunk 透传与防拼串保护
# ---------------------------------------------------------------------------
def _streaming_adapter(pieces: list[str], *, fail_after: Exception | None = None) -> Any:
    """声明 on_chunk 的适配器替身：先逐片回调，再按需失败或返回成功。"""

    adapter = MagicMock()
    calls = {"n": 0}

    async def _invoke(request, connection, deadline, attempt_context, *, on_chunk=None):
        calls["n"] += 1
        for piece in pieces:
            if on_chunk is not None:
                on_chunk(piece, False)
        if fail_after is not None:
            raise fail_after
        return AdapterResponse(
            content="".join(pieces),
            usage=None,
            actual_model="glm-4-air",
            metadata={},
        )

    adapter.invoke = _invoke
    adapter._invoke_calls = calls
    return adapter


class TestLegacyOnChunk:
    @pytest.mark.asyncio
    async def test_on_chunk_forwarded_to_supporting_adapter(self):
        adapter = _streaming_adapter(["实时", "分片"])
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder)
        seen: list[tuple[str, bool]] = []
        result = await executor.execute(
            _request(),
            _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)),
            _validator_ok,
            on_chunk=lambda text, reasoning: seen.append((text, reasoning)),
        )
        assert result.status == "succeeded"
        assert seen == [("实时", False), ("分片", False)]
        assert adapter._invoke_calls["n"] == 1

    @pytest.mark.asyncio
    async def test_non_streaming_adapter_ignores_on_chunk(self):
        """未声明 on_chunk 的适配器（GGUF / 测试替身）保持既有调用形态，零破坏。"""
        adapter = _adapter_ok()
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder)
        result = await executor.execute(
            _request(),
            _snapshot((_candidate(0, "conn-remote"),), (_remote_conn(),)),
            _validator_ok,
            on_chunk=lambda text, reasoning: None,
        )
        assert result.status == "succeeded"
        adapter.invoke.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_failure_after_emission_stops_retry_and_fallback(self):
        """已输出分片后失败：不重试（1 次调用）且不换候选（第二连接零调用）。"""
        adapter = _streaming_adapter(["已输出"], fail_after=TimeoutError("upstream cut"))
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder)
        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-a"), _candidate(1, "conn-b")),
                (_remote_conn("conn-a"), _remote_conn("conn-b")),
            ),
            _validator_ok,
            on_chunk=lambda text, reasoning: None,
        )
        assert result.status == "failed"
        assert adapter._invoke_calls["n"] == 1
        assert len(result.candidate_decisions) == 1
        assert "stream failed after public fragments" in result.candidate_decisions[0].reason

    @pytest.mark.asyncio
    async def test_output_validation_failure_after_emission_stops_fallback(self):
        """已输出分片后输出非法：不得切换候选拼出第二段文本。"""
        adapter = _streaming_adapter(["半段"])
        recorder = _recorder_mock()
        executor = _executor(adapter, recorder)

        def _validator_raise(response):
            raise ValueError("invalid output")

        result = await executor.execute(
            _request(),
            _snapshot(
                (_candidate(0, "conn-a"), _candidate(1, "conn-b")),
                (_remote_conn("conn-a"), _remote_conn("conn-b")),
            ),
            _validator_raise,
            on_chunk=lambda text, reasoning: None,
        )
        assert result.status == "failed"
        assert adapter._invoke_calls["n"] == 1
        assert len(result.candidate_decisions) == 1
        assert "output validation failed" in result.candidate_decisions[0].reason
