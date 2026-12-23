"""S2 单连接执行 litellm 侧测试（ADR-0014 §6.1/§6.2）。

覆盖三块契约：
- ``normalize_litellm_usage``：MM-08 五字段用量归一化（OpenAI prompt_tokens 已含
  cached_tokens 不重复相加；Anthropic 协议 cache_creation/read 存在非 None 时 input 加回；
  缺失不默认 0；非负整数或 None）；
- ``resolve_credential``：credential_ref 三形态（keyring:/env:/None）→ 实际秘密，
  R9（异常消息不含秘密）与显式失败（未知 scheme / 缺失项）；
- ``LiteLLMClient.invoke_single_connection``：单连接 HTTP 调用、``num_retries=0``、
  无 Router、deadline 单调时钟预算、usage 归一化、CancelledError 传播（R2），
  以及受控端点断言实际出站次数（真实锁定 litellm，非 MagicMock）证明无 SDK 隐藏重试。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from services.ai_service import litellm_client as litellm_client_module
from services.ai_service.litellm_client import LiteLLMClient, aclose_strict_client_pool
from core.errors import AIProviderParamsRejectedError
from core.model_management_types import (
    AdapterResponse,
    AttemptContext,
    InferenceRequest,
    NormalizedLLMUsage,
    ResolvedConnection,
)
from services.ai_service.litellm_client import normalize_litellm_usage, resolve_credential
from tests.virtual_clock import VirtualClock
from utils.egress_audit import EgressAudit


@pytest.fixture(autouse=True)
def _ack_egress_and_isolate_audit(tmp_path):
    """SEC-01 门控（R06-D3 / D13-002）：本文件验证单连接 HTTP 行为，非门控本身，
    默认放行确认门控（许可绑定 / 缺失 / 跨 attempt / 目标不符 / 过期语义由
    test_r06_d23_unified_chain_egress.py 与 test_egress_ack.py 专项覆盖）。
    同时把 EgressAudit 落盘隔离到临时目录（R06-D2：统一链出口现已接审计账本，
    防止测试 dispatch 写入真实用户数据目录的 egress_audit.jsonl）。
    """
    EgressAudit._reset_singleton()
    EgressAudit._configure_for_tests(str(tmp_path / "egress_audit.jsonl"))
    with patch("services.ai_service.litellm_client.verify_egress_ack_permit"):
        yield


# ---------------------------------------------------------------------------
# 测试构造 helper
# ---------------------------------------------------------------------------
def _attempt_context() -> AttemptContext:
    return AttemptContext(
        owner_session_id="sess-1",
        owner_epoch=1,
        invocation_id="inv-1",
        attempt_id="att-1",
    )


def _connection(**overrides):
    from core.model_management_types import ResolvedConnection

    base = {
        "connection_id": "conn-1",
        "connection_revision": 1,
        "adapter_kind": "litellm_chat",
        "provider": "deepseek",
        "model": "deepseek-chat",
        "api_base": "https://api.deepseek.com",
        "adapter_options": {},
        "context_window": None,
        "concurrency_limit": 1,
        "credential_ref": None,
        "credential_version": None,
    }
    base.update(overrides)
    return ResolvedConnection(**base)


def _request(payload: dict | None = None, deadline: float | None = None) -> InferenceRequest:
    if deadline is None:
        deadline = asyncio.get_running_loop().time() + 60.0
    return InferenceRequest(
        scenario_id="stock_analysis",
        task_id="task-1",
        invocation_id="inv-1",
        payload=payload if payload is not None else {"prompt": "hello", "max_tokens": 128, "temperature": 0.2},
        deadline=deadline,
        run_id=None,
    )


def _fake_response(content: str = "ok", model: str = "deepseek/deepseek-chat", usage=None):
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    resp.model = model
    resp.usage = usage
    return resp


@pytest.fixture()
def real_litellm():
    """受控端点测试需要真实锁定 litellm（判定证据要求，非 MagicMock）。

    conftest 在 pytest_configure 阶段把 ``sys.modules["litellm"]`` 替换为 mock，
    并经会话级 fixture 把 ``services.ai_service.litellm/acompletion`` 指向 mock；
    本 fixture 临时还原真实模块属性与 sys.modules 项，测试后恢复 mock 状态。
    """
    import importlib

    import services.ai_service as ai_service

    saved_attrs = (ai_service.litellm, ai_service.acompletion, ai_service.LITELLM_AVAILABLE)
    saved_module = sys.modules.get("litellm")

    mocked = sys.modules.pop("litellm", None)
    try:
        real = importlib.import_module("litellm")
        ai_service.litellm = real
        ai_service.acompletion = real.acompletion
        ai_service.LITELLM_AVAILABLE = True
        yield real
    finally:
        if mocked is not None:
            sys.modules["litellm"] = mocked
        elif saved_module is not None:
            sys.modules["litellm"] = saved_module
        ai_service.litellm, ai_service.acompletion, ai_service.LITELLM_AVAILABLE = saved_attrs


# ---------------------------------------------------------------------------
# normalize_litellm_usage（MM-08）
# ---------------------------------------------------------------------------
class TestNormalizeLitellmUsage:
    def test_none_returns_none(self):
        assert normalize_litellm_usage(None) is None

    def test_openai_plain(self):
        usage = normalize_litellm_usage({"prompt_tokens": 100, "completion_tokens": 20})
        assert usage == NormalizedLLMUsage(
            input_total_tokens=100,
            uncached_input_tokens=100,
            cache_read_tokens=None,
            cache_write_tokens=None,
            output_tokens=20,
        )

    def test_openai_with_cached_tokens_not_double_added(self):
        """OpenAI 协议 prompt_tokens 已含 cached_tokens → 不重复相加（MM-08）。"""
        usage = normalize_litellm_usage(
            {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "prompt_tokens_details": {"cached_tokens": 30},
            }
        )
        assert usage is not None
        assert usage.input_total_tokens == 100
        assert usage.uncached_input_tokens == 70
        assert usage.cache_read_tokens == 30
        assert usage.cache_write_tokens is None
        assert usage.output_tokens == 20

    def test_litellm_normalized_anthropic_not_double_counted(self):
        """P0-1：LiteLLM 归一化后的 prompt_tokens 已含缓存两段，不得再加回。

        真实语义见 ``test_real_anthropic_calculate_usage_not_double_counted``：原始
        ``{input:200, creation:1000, read:5000}`` 经 LiteLLM 归一化为
        ``prompt_tokens=6200``、``text_tokens=200``。
        """
        usage = normalize_litellm_usage(
            {
                "prompt_tokens": 6200,
                "completion_tokens": 50,
                "cache_creation_input_tokens": 1000,
                "cache_read_input_tokens": 5000,
                "prompt_tokens_details": {
                    "text_tokens": 200,
                    "cached_tokens": 5000,
                    "cache_creation_tokens": 1000,
                    "cache_write_tokens": 1000,
                },
            }
        )
        assert usage is not None
        assert usage.input_total_tokens == 6200
        assert usage.uncached_input_tokens == 200
        assert usage.cache_read_tokens == 5000
        assert usage.cache_write_tokens == 1000
        assert usage.output_tokens == 50

    def test_litellm_normalized_anthropic_derives_uncached_without_text_tokens(self):
        """prompt_tokens 无 text_tokens 明细时按差额推导 uncached（仍不二次相加）。"""
        usage = normalize_litellm_usage(
            {
                "prompt_tokens": 6200,
                "completion_tokens": 50,
                "cache_creation_input_tokens": 1000,
                "cache_read_input_tokens": 5000,
            }
        )
        assert usage is not None
        assert usage.input_total_tokens == 6200
        assert usage.uncached_input_tokens == 200
        assert usage.cache_read_tokens == 5000
        assert usage.cache_write_tokens == 1000

    def test_raw_anthropic_payload_adds_back_caches(self):
        """裸 Anthropic 载荷（无 prompt_tokens、仅 input_tokens）才做加法归并。"""
        usage = normalize_litellm_usage(
            {
                "input_tokens": 200,
                "completion_tokens": 50,
                "cache_creation_input_tokens": 1000,
                "cache_read_input_tokens": 5000,
            }
        )
        assert usage is not None
        assert usage.input_total_tokens == 6200
        assert usage.uncached_input_tokens == 200
        assert usage.cache_read_tokens == 5000
        assert usage.cache_write_tokens == 1000

    def test_real_anthropic_calculate_usage_not_double_counted(self):
        """真实 LiteLLM 库回归：``AnthropicConfig.calculate_usage`` 输出经归一化后锁死五字段。"""
        from litellm.llms.anthropic.chat.transformation import AnthropicConfig

        raw = {
            "input_tokens": 200,
            "cache_creation_input_tokens": 1000,
            "cache_read_input_tokens": 5000,
            "output_tokens": 50,
        }
        normalized = AnthropicConfig().calculate_usage(usage_object=raw, reasoning_content=None)
        usage = normalize_litellm_usage(normalized)
        assert usage is not None
        assert usage.input_total_tokens == 6200
        assert usage.uncached_input_tokens == 200
        assert usage.cache_read_tokens == 5000
        assert usage.cache_write_tokens == 1000
        assert usage.output_tokens == 50

    def test_no_usable_fields_returns_none(self):
        """全部业务字段缺失/无效 → None（缺失不默认 0，R21 同源语义）。"""
        assert normalize_litellm_usage({"foo": 1}) is None
        assert normalize_litellm_usage({"prompt_tokens": True}) is None  # bool 排除
        assert normalize_litellm_usage({"prompt_tokens": 100.5}) is None  # 非整数拒绝

    def test_partial_fields_kept(self):
        usage = normalize_litellm_usage({"prompt_tokens": 100})
        assert usage is not None
        assert usage.input_total_tokens == 100
        assert usage.uncached_input_tokens == 100
        assert usage.cache_read_tokens is None
        assert usage.output_tokens is None

    def test_negative_clamped_to_zero(self):
        usage = normalize_litellm_usage({"prompt_tokens": -5, "completion_tokens": 3})
        assert usage is not None
        assert usage.input_total_tokens == 0
        assert usage.uncached_input_tokens == 0
        assert usage.output_tokens == 3

    def test_attribute_access_carrier(self):
        usage = normalize_litellm_usage(
            SimpleNamespace(prompt_tokens=100, completion_tokens=20, prompt_tokens_details=None)
        )
        assert usage is not None
        assert usage.input_total_tokens == 100
        assert usage.output_tokens == 20


# ---------------------------------------------------------------------------
# resolve_credential（credential_ref 三形态）
# ---------------------------------------------------------------------------
class TestResolveCredential:
    def test_none_ref_returns_none(self):
        assert resolve_credential(None) is None

    def test_env_ref_resolved(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("QTR_TEST_CRED", "sk-test-env")
        assert resolve_credential("env:QTR_TEST_CRED") == "sk-test-env"

    def test_env_missing_raises(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("QTR_TEST_MISSING", raising=False)
        with pytest.raises(ValueError, match="QTR_TEST_MISSING"):
            resolve_credential("env:QTR_TEST_MISSING")

    def test_keyring_ref_resolved(self, monkeypatch: pytest.MonkeyPatch):
        import utils.config_handler as cfg

        captured: dict = {}

        def fake_get_password(service: str, item: str):
            captured["service"], captured["item"] = service, item
            return "sk-from-keyring"

        monkeypatch.setattr(cfg.keyring, "get_password", fake_get_password)
        assert resolve_credential("keyring:model-connection-abc") == "sk-from-keyring"
        assert captured["service"] == cfg.KEYRING_SERVICE_NAME
        assert captured["item"] == "model-connection-abc"

    def test_keyring_missing_raises(self, monkeypatch: pytest.MonkeyPatch):
        import utils.config_handler as cfg

        monkeypatch.setattr(cfg.keyring, "get_password", lambda service, item: None)
        with pytest.raises(ValueError, match="model-connection-none"):
            resolve_credential("keyring:model-connection-none")

    def test_unknown_scheme_raises(self):
        with pytest.raises(ValueError, match="scheme"):
            resolve_credential("file:///etc/passwd")

    def test_malformed_ref_raises(self):
        with pytest.raises(ValueError, match="empty variable name"):
            resolve_credential("env:")


# ---------------------------------------------------------------------------
# invoke_single_connection（单连接契约）
# ---------------------------------------------------------------------------
class TestInvokeSingleConnection:
    def _invoke(self, client: LiteLLMClient, request: InferenceRequest, connection):
        return client.invoke_single_connection(request, connection, request.deadline, _attempt_context())

    async def test_rejects_non_litellm_adapter_kind(self):
        client = LiteLLMClient(MagicMock())
        with patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac:
            with pytest.raises(ValueError, match="adapter_kind"):
                await self._invoke(client, _request(), _connection(adapter_kind="gguf_sentiment"))
        mock_ac.assert_not_awaited()

    async def test_litellm_unavailable_raises(self):
        client = LiteLLMClient(MagicMock())
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=False),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            with pytest.raises(RuntimeError, match="LiteLLM"):
                await self._invoke(client, _request(), _connection())
        mock_ac.assert_not_awaited()

    async def test_deadline_exhausted_zero_outbound(self):
        client = LiteLLMClient(MagicMock())
        loop = asyncio.get_running_loop()
        request = _request(deadline=loop.time() - 1.0)
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            with pytest.raises(TimeoutError) as exc_info:
                await client.invoke_single_connection(request, _connection(), request.deadline, _attempt_context())
        assert type(exc_info.value) is TimeoutError
        mock_ac.assert_not_awaited()

    async def test_num_retries_zero_and_timeout_budget(self):
        """S2 核心契约：num_retries=0（无 SDK 隐藏重试）；timeout 受 deadline 预算裁剪。"""
        client = LiteLLMClient(MagicMock())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 45.0
        request = _request(deadline=deadline)
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            await client.invoke_single_connection(request, _connection(), deadline, _attempt_context())

        kwargs = mock_ac.await_args.kwargs
        assert kwargs["num_retries"] == 0
        timeout = kwargs["timeout"]
        assert isinstance(timeout, httpx.Timeout)
        # 预算 = min(DEFAULT_CLOUD_TIMEOUT=30, deadline−now≈45) → 30
        assert timeout.read is not None and timeout.read <= 30.0
        assert timeout.connect == 5.0

    async def test_remaining_budget_clamps_timeout(self):
        client = LiteLLMClient(MagicMock())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 0.8
        request = _request(deadline=deadline)
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            await client.invoke_single_connection(request, _connection(), deadline, _attempt_context())

        timeout = mock_ac.await_args.kwargs["timeout"]
        assert timeout.read <= 0.8

    async def test_model_prefix_and_api_base(self):
        client = LiteLLMClient(MagicMock())
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            await self._invoke(client, _request(), _connection())

        kwargs = mock_ac.await_args.kwargs
        assert kwargs["model"] == "deepseek/deepseek-chat"
        assert kwargs["api_base"] == "https://api.deepseek.com"

    async def test_unknown_provider_falls_back_openai_prefix(self):
        client = LiteLLMClient(MagicMock())
        conn = _connection(provider="custom-self-hosted", model="research-model", api_base="http://127.0.0.1:8000/v1")
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            await self._invoke(client, _request(), conn)

        kwargs = mock_ac.await_args.kwargs
        assert kwargs["model"] == "openai/research-model"
        assert kwargs["api_base"] == "http://127.0.0.1:8000/v1"

    async def test_payload_keys_built_into_messages_and_params(self):
        client = LiteLLMClient(MagicMock())
        payload = {"prompt": "user text", "max_tokens": 128, "temperature": 0.2, "system_prompt": "be terse"}
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            await self._invoke(client, _request(payload=payload), _connection())

        kwargs = mock_ac.await_args.kwargs
        assert kwargs["messages"] == [
            {"role": "system", "content": "be terse"},
            {"role": "user", "content": "user text"},
        ]
        assert kwargs["max_tokens"] == 128
        assert kwargs["temperature"] == 0.2

    async def test_content_usage_actual_model(self):
        client = LiteLLMClient(MagicMock())
        usage = {"prompt_tokens": 100, "completion_tokens": 20}
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response(content="answer", model="deepseek/deepseek-chat", usage=usage)
            response = await self._invoke(client, _request(), _connection())

        assert isinstance(response, AdapterResponse)
        assert response.content == "answer"
        assert response.actual_model == "deepseek/deepseek-chat"
        assert response.usage is not None
        assert response.usage.input_total_tokens == 100
        assert response.usage.output_tokens == 20
        # 供应商未上报思考明细 → None（R21，不填 0）。
        assert response.usage.reasoning_tokens is None

    async def test_content_usage_reasoning_tokens(self):
        """2.81.0：``completion_tokens_details.reasoning_tokens`` 归一化为思考 token。"""

        client = LiteLLMClient(MagicMock())
        usage = {
            "prompt_tokens": 100,
            "completion_tokens": 40,
            "completion_tokens_details": {"reasoning_tokens": 24},
        }
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response(content="answer", usage=usage)
            response = await self._invoke(client, _request(), _connection())

        assert response.usage is not None
        assert response.content == "answer"
        assert response.usage.input_total_tokens == 100
        assert response.usage.output_tokens == 40
        assert response.usage.reasoning_tokens == 24

    async def test_non_stream_reasoning_content_into_metadata(self):
        """F-07：非流分支提取 ``message.reasoning_content`` 落入 adapter_metadata。"""
        client = LiteLLMClient(MagicMock())
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            fake = _fake_response(content="answer")
            fake.choices[0].message.reasoning_content = "thought"
            mock_ac.return_value = fake
            response = await self._invoke(client, _request(), _connection())

        assert response.content == "answer"
        assert response.metadata["reasoning_content"] == "thought"

    async def test_non_stream_missing_reasoning_content_omits_key(self):
        """R21：无 reasoning_content 时不写键（不以空串伪装思考摘要）。"""
        client = LiteLLMClient(MagicMock())
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            fake = _fake_response(content="answer")
            fake.choices[0].message.reasoning_content = None
            mock_ac.return_value = fake
            response = await self._invoke(client, _request(), _connection())

        assert "reasoning_content" not in response.metadata

    async def test_credential_env_resolved_into_api_key(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("QTR_INVOKE_KEY", "sk-invoke")
        client = LiteLLMClient(MagicMock())
        # env: 形态凭据无版本化租约语义（F06：version 必须为 None）
        conn = _connection(credential_ref="env:QTR_INVOKE_KEY", credential_version=None)
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            await self._invoke(client, _request(), conn)

        assert mock_ac.await_args.kwargs["api_key"] == "sk-invoke"

    async def test_credential_none_omits_api_key(self):
        client = LiteLLMClient(MagicMock())
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            await self._invoke(client, _request(), _connection(credential_ref=None))

        assert "api_key" not in mock_ac.await_args.kwargs

    async def test_cancelled_error_propagates(self):
        """R2：acompletion 抛 CancelledError 必须传播，不得包装。"""
        client = LiteLLMClient(MagicMock())
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.side_effect = asyncio.CancelledError()
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await self._invoke(client, _request(), _connection())
        assert type(exc_info.value) is asyncio.CancelledError  # R2 传播纯度：非子类包装


# ---------------------------------------------------------------------------
# M17：Agent 出口单候选钉定（禁跨部署 fallback / 禁部署级 auto_router）
# ---------------------------------------------------------------------------
class TestFixedCandidateEgressM17:
    """Agent 出口每请求候选可核：跨部署 fallback / 部署级 auto_router 零出站拒绝。

    复核结论（M17）：两个 Agent 出口（``invoke_single_connection`` /
    ``invoke_chat_connection``）直调 ``litellm.acompletion``、不经 Router；但 litellm
    在请求未传 fallbacks 时读取全局 ``litellm.model_fallbacks`` 并静默改发其它部署
    （失败即换模型，Router 式 fallback 还可能非流式重发截断已产出流式内容），部署级
    ``auto_router/`` 亦会在部署内部再路由——两者都让「单连接单路径 / 固定候选」
    声明不成立。修复为命中即零出站拒绝，且不改全局配置（旧链 Router 部署级
    fallback 行为保持不变）。
    """

    @staticmethod
    def _chat_request():
        from core.model_management_types import ChatMessage, ChatTurnRequest, TextContentPart

        return ChatTurnRequest(
            model_call_id="mc-m17",
            messages=(ChatMessage(role="user", content_parts=(TextContentPart(text="hi"),)),),
            instructions=(),
            tools=(),
            output_schema=None,
            frozen_params={},
            max_output_tokens=16,
            deadline=asyncio.get_running_loop().time() + 60.0,
            output_tools=(),
        )

    async def test_single_connection_rejects_global_cross_deployment_fallbacks(self):
        """全局 ``litellm.model_fallbacks`` 非空 → 拒绝且零出站（无换模型重发/截断）。"""
        client = LiteLLMClient(MagicMock())
        request = _request()
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.litellm", SimpleNamespace(model_fallbacks=["openai/gpt-4o"])),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            with pytest.raises(ValueError, match="cross-deployment fallbacks"):
                await client.invoke_single_connection(request, _connection(), request.deadline, _attempt_context())
        mock_ac.assert_not_awaited()

    async def test_chat_connection_rejects_global_cross_deployment_fallbacks(self):
        """聊天回合出口同判：跨部署 fallback 命中即拒绝（不静默换模型续写/截断）。"""
        client = LiteLLMClient(MagicMock())
        request = self._chat_request()
        with (
            patch("services.ai_service.litellm_client.is_egress_acknowledged", return_value=True),
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.litellm", SimpleNamespace(model_fallbacks=["openai/gpt-4o"])),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            with pytest.raises(ValueError, match="cross-deployment fallbacks"):
                await client.invoke_chat_connection(
                    request, _connection(), request.deadline, _attempt_context(), stream=True
                )
        mock_ac.assert_not_awaited()

    async def test_rejects_deployment_auto_router_model(self):
        """部署级 ``auto_router/...`` 模型在部署内部再路由 → 拒绝且零出站。"""
        client = LiteLLMClient(MagicMock())
        request = _request()
        conn = _connection(model="auto_router/complexity_router")
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.litellm", SimpleNamespace(model_fallbacks=None)),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            with pytest.raises(ValueError, match="auto_router"):
                await client.invoke_single_connection(request, conn, request.deadline, _attempt_context())
        mock_ac.assert_not_awaited()

    async def test_candidate_fixed_and_router_not_used(self):
        """候选即连接声明、不经 Router、无 per-request fallback 注入（固定可核）。"""
        client = LiteLLMClient(MagicMock())
        request = _request()
        router_loader = MagicMock()
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.litellm", SimpleNamespace(model_fallbacks=None)),
            patch("services.ai_service._ensure_router_loaded", router_loader),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            await client.invoke_single_connection(request, _connection(), request.deadline, _attempt_context())

        router_loader.assert_not_called()
        kwargs = mock_ac.await_args.kwargs
        assert kwargs["model"] == "deepseek/deepseek-chat"
        assert kwargs["num_retries"] == 0
        assert "fallbacks" not in kwargs

    def test_legacy_router_deployment_fallbacks_unchanged(self):
        """旧链 Router 部署级 fallback 构造不被 M17 守卫改变（全局 fallback 也不拦截）。"""
        from services.ai_service.litellm_client import _ensure_router_loaded

        captured: dict = {}

        def router_ctor(**kwargs):
            captured.update(kwargs)
            return "ROUTER_INSTANCE"

        litellm_mock = MagicMock()
        litellm_mock.Router.side_effect = router_ctor
        litellm_mock.model_fallbacks = ["openai/gpt-4o"]
        failover_config = {
            "primary": "deepseek/deepseek-chat",
            "fallbacks": ["openai/gpt-4"],
            "primary_config": {
                "provider": "deepseek",
                "model": "deepseek-chat",
                "api_key": "sk-primary-key",
                "base_url": "https://api.deepseek.com",
            },
        }
        with (
            patch("services.ai_service._router_import_attempted", False),
            patch("services.ai_service._litellm_router", None),
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("utils.config_handler.ConfigHandler.get_failover_config", return_value=failover_config),
            patch("services.ai_service.litellm", litellm_mock),
        ):
            assert _ensure_router_loaded({"openai": {"api_key": "sk-openai", "base_url": "https://api.openai.com/v1"}})

        assert captured["fallbacks"] == [{"deepseek/deepseek-chat": ["openai/gpt-4"]}]
        assert captured["context_window_fallbacks"] == [{"deepseek/deepseek-chat": ["openai/gpt-4"]}]


# ---------------------------------------------------------------------------
# 受控端点：真实锁定 litellm 断言实际出站次数（判定证据）
# ---------------------------------------------------------------------------
class TestSingleConnectionNoHiddenRetry:
    """500 端点 + 真实 litellm：断言恰好 1 次出站（num_retries=0 无隐藏重试/备用）。"""

    async def test_server_error_outbound_once(self, monkeypatch: pytest.MonkeyPatch, real_litellm):
        pytest.importorskip("litellm")
        monkeypatch.setenv("QTR_NO_RETRY_KEY", "sk-test-local-endpoint")
        # 代理环境隔离：受控端点必须直连（litellm_env_context 亦会清代理，双保险）
        for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(var, raising=False)

        request_count = 0

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            nonlocal request_count
            request_count += 1
            await reader.read(65536)
            body = json.dumps({"error": {"message": "boom", "type": "server_error", "code": None}}).encode()
            writer.write(
                b"HTTP/1.1 500 Internal Server Error\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n" + body
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        conn = _connection(
            provider="openai",
            model="research-model",
            api_base=f"http://127.0.0.1:{port}/v1",
            credential_ref="env:QTR_NO_RETRY_KEY",
        )
        client = LiteLLMClient(MagicMock())
        request = _request(deadline=asyncio.get_running_loop().time() + 30.0)
        try:
            with pytest.raises(Exception) as excinfo:
                await asyncio.wait_for(
                    client.invoke_single_connection(request, conn, request.deadline, _attempt_context()),
                    timeout=25.0,
                )
            # CancelledError 之外的异常即服务端 500 传播（openai SDK APIStatusError 系）
            assert not isinstance(excinfo.value, asyncio.CancelledError)
        finally:
            server.close()
            await server.wait_closed()

        assert request_count == 1, f"expected exactly 1 outbound request, got {request_count}"

    async def test_success_response_returns_content(self, monkeypatch: pytest.MonkeyPatch, real_litellm):
        """受控端点 200 正常路径：content/usage/actual_model 全链路提取。"""
        pytest.importorskip("litellm")
        monkeypatch.setenv("QTR_NO_RETRY_KEY", "sk-test-local-endpoint")
        for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(var, raising=False)

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            await reader.read(65536)
            body = json.dumps(
                {
                    "id": "chatcmpl-test",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "research-model",
                    "choices": [
                        {"index": 0, "message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 1, "total_tokens": 12},
                }
            ).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n" + body
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        conn = _connection(
            provider="openai",
            model="research-model",
            api_base=f"http://127.0.0.1:{port}/v1",
            credential_ref="env:QTR_NO_RETRY_KEY",
        )
        client = LiteLLMClient(MagicMock())
        request = _request(deadline=asyncio.get_running_loop().time() + 30.0)
        try:
            response = await asyncio.wait_for(
                client.invoke_single_connection(request, conn, request.deadline, _attempt_context()),
                timeout=25.0,
            )
        finally:
            server.close()
            await server.wait_closed()

        assert response.content == "pong"
        assert response.usage is not None
        assert response.usage.input_total_tokens == 11
        assert response.usage.output_tokens == 1

    def test_no_proxy_env_leak_of_secret_in_errors(self, monkeypatch: pytest.MonkeyPatch):
        """R9：keyring 解析失败的异常消息不得含秘密本身（仅含项名）。"""
        import utils.config_handler as cfg

        def exploding_get_password(service: str, item: str):
            raise RuntimeError("keyring backend locked (secret=sk-super-secret-value)")

        monkeypatch.setattr(cfg.keyring, "get_password", exploding_get_password)
        with pytest.raises(RuntimeError) as excinfo:
            resolve_credential("keyring:model-connection-leak")
        assert "sk-super-secret-value" not in str(excinfo.value)
        assert os.environ.get("QTR_NO_RETRY_KEY") != "sk-test-local-endpoint"


# ---------------------------------------------------------------------------
# M20：严格出站（禁删参 / 禁隐式重发）
# ---------------------------------------------------------------------------
class TestStrictNoDropNoResend:
    """锁定 SDK 的 422 删参重发分支必须在 Agent 出口不可达（M20）。

    证据口径：真实锁定 litellm + 受控端点（返回 FastAPI 形态 422，报错参数名在
    ``detail[*].loc`` 中，正是 SDK 删参重发分支的触发条件），断言出站恰 1 次、
    首包参数原样、错误含 attempt 身份，且全局 ``litellm.drop_params`` 未被切换。
    """

    async def test_422_refused_without_hidden_resend(self, monkeypatch: pytest.MonkeyPatch, real_litellm):
        monkeypatch.setenv("QTR_STRICT_422_KEY", "sk-test-local-endpoint")
        for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(var, raising=False)
        # 还原运行时全局（_ensure_litellm_loaded 首次加载时置 True，旧链依赖该兜底）
        real_litellm.drop_params = True

        request_count = 0
        bodies: list[bytes] = []

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            nonlocal request_count
            request_count += 1
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.decode("latin-1").split("\r\n"):
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1].strip())
            bodies.append(await reader.readexactly(length) if length else b"")
            detail = json.dumps({"detail": [{"loc": ["body", "max_tokens"], "msg": "extra fields not permitted"}]})
            body = json.dumps(
                {"error": {"message": detail, "type": "invalid_request_error", "param": None, "code": None}}
            ).encode()
            writer.write(
                b"HTTP/1.1 422 Unprocessable Entity\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n" + body
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        conn = _connection(
            provider="openai",
            model="research-model",
            api_base=f"http://127.0.0.1:{port}/v1",
            credential_ref="env:QTR_STRICT_422_KEY",
        )
        client = LiteLLMClient(MagicMock())
        request = _request(deadline=asyncio.get_running_loop().time() + 30.0)
        try:
            with pytest.raises(AIProviderParamsRejectedError) as excinfo:
                await asyncio.wait_for(
                    client.invoke_single_connection(request, conn, request.deadline, _attempt_context()),
                    timeout=25.0,
                )
        finally:
            server.close()
            await server.wait_closed()

        # 出站一次：SDK 的删参重发（同 attempt 第二次 send）未发生
        assert request_count == 1, f"expected exactly 1 outbound request, got {request_count}"
        # 首包参数原样：未删参（max_tokens / temperature / messages 均按请求发送）
        sent = json.loads(bodies[0])
        assert sent["model"] == "research-model"
        assert sent["max_tokens"] == 128
        assert sent["temperature"] == pytest.approx(0.2)
        assert sent["messages"][-1]["content"] == "hello"
        # 原 attempt 可核：错误身份携带 attempt / invocation
        assert "att-1" in str(excinfo.value)
        assert "inv-1" in str(excinfo.value)
        # 旧链不回退：全局 drop_params 未在本次调用中被临时切换
        assert real_litellm.drop_params is True

    async def test_openai_family_injects_strict_client(self, monkeypatch: pytest.MonkeyPatch):
        """OpenAI 系连接按调用注入独立 client（禁删参策略的作用点）。"""
        monkeypatch.setenv("QTR_STRICT_INJECT_KEY", "sk-inject")
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            conn = _connection(
                provider="openai",
                model="research-model",
                api_base="https://api.example.com/v1",
                credential_ref="env:QTR_STRICT_INJECT_KEY",
            )
            request = _request()
            try:
                await LiteLLMClient(MagicMock()).invoke_single_connection(
                    request, conn, request.deadline, _attempt_context()
                )
            finally:
                await aclose_strict_client_pool()

        kwargs = mock_ac.await_args.kwargs
        assert kwargs["client"] is not None
        assert kwargs["drop_params"] is False
        assert kwargs["num_retries"] == 0

    async def test_native_provider_keeps_default_call_shape(self, monkeypatch: pytest.MonkeyPatch):
        """原生 SDK provider（anthropic）无 422 删参分支，不注入 client（行为不变）。"""
        monkeypatch.setenv("QTR_STRICT_NATIVE_KEY", "sk-native")
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            conn = _connection(
                provider="anthropic",
                model="claude-3-5-sonnet",
                api_base="https://api.anthropic.com",
                credential_ref="env:QTR_STRICT_NATIVE_KEY",
            )
            request = _request()
            await LiteLLMClient(MagicMock()).invoke_single_connection(
                request, conn, request.deadline, _attempt_context()
            )

        kwargs = mock_ac.await_args.kwargs
        assert "client" not in kwargs
        assert kwargs["drop_params"] is False


# ---------------------------------------------------------------------------
# N04：注入 client 关闭失败不得丢弃已获响应与报告用量
# ---------------------------------------------------------------------------
def _injected_client(close_side_effect: BaseException) -> SimpleNamespace:
    return SimpleNamespace(close=AsyncMock(side_effect=close_side_effect))


def _openai_conn() -> ResolvedConnection:
    return _connection(
        provider="openai",
        model="research-model",
        api_base="https://api.example.com/v1",
        credential_ref="env:QTR_STRICT_CLOSE_KEY",
    )


class TestInjectedClientCloseFailureN04:
    """N04：提供方已返回有效非流响应及报告用量后，收尾关闭失败只降级。

    关闭（注入的严格守卫 client）在响应解析 / 用量归一化之后执行；失败不得
    改写结果与用量，收尾状态单列（``metadata["cleanup_status"]``），
    ``asyncio.CancelledError`` 仍传播（R2）。
    """

    async def test_close_failure_keeps_response_and_reported_usage(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("QTR_STRICT_CLOSE_KEY", "sk-close")
        usage = SimpleNamespace(prompt_tokens=11, completion_tokens=1, total_tokens=12)
        fake_client = _injected_client(RuntimeError("close boom"))
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
            patch("services.ai_service.litellm_client._build_strict_guard_client", return_value=fake_client),
        ):
            mock_ac.return_value = _fake_response(content="kept", usage=usage)
            request = _request()
            result = await LiteLLMClient(MagicMock()).invoke_single_connection(
                request, _openai_conn(), request.deadline, _attempt_context()
            )

        assert fake_client.close.await_count == 1
        # 结果与提供方报告用量原样保留（不被收尾异常吞掉）
        assert result.content == "kept"
        assert result.usage is not None
        assert result.usage.input_total_tokens == 11
        assert result.usage.output_tokens == 1
        # 收尾状态单列，不进主结果语义（成功仍成功）
        assert result.metadata["cleanup_status"] == "close_failed"
        # 审计按模型结果记 sent，而非 failed
        records = EgressAudit().recent(1)
        assert records and records[0]["status"] == "sent"

    async def test_close_timeout_keeps_response(self, monkeypatch: pytest.MonkeyPatch):
        """关停挂起（超时）同样不得丢弃结果：按清理预算有界收尾。"""
        import services.ai_service.litellm_client as litellm_client_module

        monkeypatch.setenv("QTR_STRICT_CLOSE_KEY", "sk-close")
        monkeypatch.setattr(litellm_client_module, "_STREAM_CLOSE_GRACE_S", 0.01)

        async def _hang() -> None:
            await asyncio.sleep(10.0)

        fake_client = SimpleNamespace(close=AsyncMock(side_effect=_hang))
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
            patch("services.ai_service.litellm_client._build_strict_guard_client", return_value=fake_client),
        ):
            mock_ac.return_value = _fake_response(content="kept")
            request = _request()
            result = await LiteLLMClient(MagicMock()).invoke_single_connection(
                request, _openai_conn(), request.deadline, _attempt_context()
            )

        assert result.content == "kept"
        assert result.metadata["cleanup_status"] == "close_failed"

    async def test_close_cancelled_still_propagates(self, monkeypatch: pytest.MonkeyPatch):
        """R2：关闭阶段收到取消必须传播，不得降级为「已成功返回」。"""
        monkeypatch.setenv("QTR_STRICT_CLOSE_KEY", "sk-close")
        fake_client = _injected_client(asyncio.CancelledError())
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
            patch("services.ai_service.litellm_client._build_strict_guard_client", return_value=fake_client),
        ):
            mock_ac.return_value = _fake_response(content="kept")
            request = _request()
            with pytest.raises(asyncio.CancelledError) as excinfo:
                await LiteLLMClient(MagicMock()).invoke_single_connection(
                    request, _openai_conn(), request.deadline, _attempt_context()
                )

        # 取消来自收尾关闭（已进入关闭且未被降级吞没），审计按取消单列
        assert excinfo.value.args == ()
        assert fake_client.close.call_count == 1
        records = EgressAudit().recent(1)
        assert records and records[0]["status"] == "cancelled"

    async def test_close_failure_does_not_mask_original_adapter_error(self, monkeypatch: pytest.MonkeyPatch):
        """关闭失败不得覆盖本次尝试的真实失败原因。"""
        monkeypatch.setenv("QTR_STRICT_CLOSE_KEY", "sk-close")
        fake_client = _injected_client(RuntimeError("close boom"))
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
            patch("services.ai_service.litellm_client._build_strict_guard_client", return_value=fake_client),
        ):
            mock_ac.side_effect = RuntimeError("upstream boom")
            request = _request()
            with pytest.raises(RuntimeError, match="upstream boom"):
                await LiteLLMClient(MagicMock()).invoke_single_connection(
                    request, _openai_conn(), request.deadline, _attempt_context()
                )


# ---------------------------------------------------------------------------
# invoke_single_connection 解析租约一致性（F06）
# ---------------------------------------------------------------------------
class TestInvokeCredentialLease:
    """F06：版本化凭据的 credential_ref 必须由 credential_version 派生，否则零出站拒绝。

    闭环「许可校验的版本 == 实际解析目标」：许可侧绑定实际执行版本（F06），
    出站侧校验 ref 与该版本同源（keyring:model-connection-{version}，
    与 ModelConfigurationService.prepare_credential_version 生成形态一致）。
    """

    async def test_lease_mismatch_refuses_outbound(self):
        """ref 与 version 不同源（数据损坏 / ref 被偷换）→ ValueError，零 keyring 读、零出站。"""
        client = LiteLLMClient(MagicMock())
        conn = _connection(credential_ref="keyring:item", credential_version="v1")
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            with pytest.raises(ValueError) as exc_info:
                await client.invoke_single_connection(_request(), conn, _request().deadline, _attempt_context())
        assert "Credential ref does not match versioned lease" in str(exc_info.value)
        assert "v1" in str(exc_info.value)
        mock_ac.assert_not_awaited()

    async def test_lease_match_resolves_and_dispatches(self):
        """ref 与 version 同源（keyring:model-connection-{version}）→ 正常解析出站。"""
        import utils.config_handler as cfg

        cfg.keyring.set_password(cfg.KEYRING_SERVICE_NAME, "model-connection-v1", "sk-lease-test")
        client = LiteLLMClient(MagicMock())
        conn = _connection(credential_ref="keyring:model-connection-v1", credential_version="v1")
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            response = await client.invoke_single_connection(_request(), conn, _request().deadline, _attempt_context())

        assert response.content == "ok"
        assert mock_ac.await_args.kwargs["api_key"] == "sk-lease-test"

    async def test_version_none_skips_lease_check(self):
        """version=None（ref 缺失 / env: / 旧手工项）无租约语义，不触发一致性校验。"""
        import utils.config_handler as cfg

        cfg.keyring.set_password(cfg.KEYRING_SERVICE_NAME, "legacy-item", "sk-legacy-test")
        client = LiteLLMClient(MagicMock())
        conn = _connection(credential_ref="keyring:legacy-item", credential_version=None)
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            await client.invoke_single_connection(_request(), conn, _request().deadline, _attempt_context())

        assert mock_ac.await_args.kwargs["api_key"] == "sk-legacy-test"


# ---------------------------------------------------------------------------
# F29：凭据解析（同步 keyring offload）后的出站前 deadline 重核
# ---------------------------------------------------------------------------
class TestF29DeadlineRecheckAfterCredential:
    """凭据解析耗时不受 deadline 预算约束——出站前重核剩余预算并重新裁剪 httpx 超时。

    回归证据：慢凭据（解析耗时超过剩余预算）不得触发新出站（零出站）；
    凭据解析真实消耗预算后，httpx 总超时须按解析后剩余重新裁剪（禁止沿用
    解析前的 stale 预算）。
    """

    def _mock_thread_pool(self, resolve_side_effect):
        """替身 ThreadPoolManager：run_async 直接执行慢凭据解析协程。"""
        mock_tpm = MagicMock()

        async def _run_async(_task_type, fn, *args, **kwargs):
            await resolve_side_effect()
            return fn(*args, **kwargs)

        mock_tpm.return_value.run_async = AsyncMock(side_effect=_run_async)
        return mock_tpm

    async def test_credential_resolution_exhausts_deadline_zero_outbound(self):
        """慢凭据耗尽剩余预算 → TimeoutError，零出站（零审计，与 dispatch 前检查一致）。"""
        client = LiteLLMClient(MagicMock())
        # 虚拟时钟：deadline 与实际耗时解耦，避免 CI 抖动（GC/调度停顿）误触 dispatch 前快速失败
        clock = VirtualClock(start=1000.0)
        deadline = clock.now() + 0.05
        request = _request(deadline=deadline)

        async def _slow_keyring():
            clock.advance(0.2)  # 解析耗时超过剩余预算（0.2 > 0.05）

        with (
            patch("time.monotonic", clock.now),
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.litellm_client.ThreadPoolManager", new=self._mock_thread_pool(_slow_keyring)),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            with pytest.raises(TimeoutError) as exc_info:
                await client.invoke_single_connection(request, _connection(), request.deadline, _attempt_context())
        assert type(exc_info.value) is TimeoutError
        mock_ac.assert_not_awaited()

    async def test_credential_resolution_reclamps_http_timeout(self):
        """凭据解析真实消耗预算后，httpx 总超时按解析后剩余重新裁剪。"""
        client = LiteLLMClient(MagicMock())
        # 虚拟时钟：deadline 与实际耗时解耦，避免 CI 抖动（GC/调度停顿）使结果不稳定
        clock = VirtualClock(start=1000.0)
        deadline = clock.now() + 0.6
        request = _request(deadline=deadline)

        async def _keyring_with_cost():
            clock.advance(0.2)  # 解析消耗 0.2s 预算

        with (
            patch("time.monotonic", clock.now),
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch(
                "services.ai_service.litellm_client.ThreadPoolManager", new=self._mock_thread_pool(_keyring_with_cost)
            ),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            await client.invoke_single_connection(request, _connection(), request.deadline, _attempt_context())

        timeout = mock_ac.await_args.kwargs["timeout"]
        assert isinstance(timeout, httpx.Timeout)
        # 解析前 stale 预算 = 0.6；解析消耗 0.2s 后重裁剪 → read == 0.4（确定值，非近似上限）
        assert timeout.read is not None and timeout.read == pytest.approx(0.4)


# ---------------------------------------------------------------------------
# 旧链 LiteLLMClient.test_connection（D6-03）：本地模式禁令 / SEC-01 / 外发审计
# ---------------------------------------------------------------------------
class TestLegacyTestConnectionEgress:
    """D6-03：旧链测试出口不得绕过本地模式禁令与外发知情确认，且全路径写审计。"""

    @staticmethod
    def _patch_gates(monkeypatch: pytest.MonkeyPatch, *, local_only: bool, acknowledged: bool) -> None:
        monkeypatch.setattr("utils.config_handler.ConfigHandler.is_ai_local_only_mode", lambda: local_only)
        monkeypatch.setattr(
            "utils.config_handler.ConfigHandler.is_ai_external_acknowledged",
            lambda provider=None, scope_version=None: acknowledged,
        )

    async def test_local_only_mode_refuses_without_request(self, monkeypatch: pytest.MonkeyPatch):
        self._patch_gates(monkeypatch, local_only=True, acknowledged=True)
        with patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac:
            result = await LiteLLMClient.test_connection(
                provider="deepseek", model="deepseek-chat", base_url="https://api.test.com", api_key="sk-test"
            )
        assert result == {"success": False, "message": "llm_test_local_only_blocked"}
        mock_ac.assert_not_awaited()
        assert EgressAudit().recent(5) == []

    async def test_unacknowledged_provider_refuses_without_request(self, monkeypatch: pytest.MonkeyPatch):
        self._patch_gates(monkeypatch, local_only=False, acknowledged=False)
        with patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac:
            result = await LiteLLMClient.test_connection(
                provider="deepseek", model="deepseek-chat", base_url="https://api.test.com", api_key="sk-test"
            )
        assert result == {"success": False, "message": "ai_external_acknowledgment_prompt"}
        mock_ac.assert_not_awaited()
        assert EgressAudit().recent(5) == []

    async def test_success_records_sent_audit(self, monkeypatch: pytest.MonkeyPatch):
        self._patch_gates(monkeypatch, local_only=False, acknowledged=True)
        response = SimpleNamespace(usage=None, model="deepseek/deepseek-chat")
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock, return_value=response),
            patch("services.ai_service._check_reasoning_support", return_value=False),
            patch("utils.proxy_manager.ProxyManager.litellm_env_context"),
        ):
            result = await LiteLLMClient.test_connection(
                provider="deepseek", model="deepseek-chat", base_url="https://api.test.com", api_key="sk-test"
            )
        assert result["success"] is True
        records = EgressAudit().recent(1)
        assert records and records[0]["status"] == "sent"
        assert records[0]["destination"] == "llm:deepseek/deepseek-chat"
        assert records[0]["destination_host"] == "api.test.com"
        assert records[0]["category"] == "verify"

    async def test_failure_records_failed_audit_with_category(self, monkeypatch: pytest.MonkeyPatch):
        self._patch_gates(monkeypatch, local_only=False, acknowledged=True)
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock, side_effect=RuntimeError("conn fail")),
            patch("services.ai_service._check_reasoning_support", return_value=False),
            patch("utils.proxy_manager.ProxyManager.litellm_env_context"),
        ):
            result = await LiteLLMClient.test_connection(
                provider="deepseek", model="deepseek-chat", base_url="https://api.test.com", api_key="sk-test"
            )
        assert result["success"] is False
        records = EgressAudit().recent(1)
        assert records and records[0]["status"] == "failed"
        assert records[0]["error_category"]

    async def test_cancel_records_audit_then_raises(self, monkeypatch: pytest.MonkeyPatch):
        """R2：取消先写 cancelled 审计再原样传播。"""
        self._patch_gates(monkeypatch, local_only=False, acknowledged=True)
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock, side_effect=asyncio.CancelledError),
            patch("services.ai_service._check_reasoning_support", return_value=False),
            patch("utils.proxy_manager.ProxyManager.litellm_env_context"),
        ):
            with pytest.raises(asyncio.CancelledError) as excinfo:
                await LiteLLMClient.test_connection(
                    provider="deepseek", model="deepseek-chat", base_url="https://api.test.com", api_key="sk-test"
                )
        assert excinfo.type is asyncio.CancelledError
        records = EgressAudit().recent(1)
        assert records and records[0]["status"] == "cancelled"


# ---------------------------------------------------------------------------
# P0-7：strict 客户端池化 / 端点解析 / ContextVar 守卫
# ---------------------------------------------------------------------------
def _pooled_chat_completion_body() -> bytes:
    return json.dumps(
        {
            "id": "chatcmpl-pool",
            "object": "chat.completion",
            "created": 0,
            "model": "research-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }
    ).encode()


class TestStrictClientPooling:
    """P0-7：strict 新链复用同一 client/连接（池键不含动态 timeout）。"""

    async def test_reuses_single_tcp_connection_across_deadlines(self, monkeypatch: pytest.MonkeyPatch, real_litellm):
        """连续 5 次不同 deadline 复用同一 TCP 源端口（真实 litellm + 受控端点）。"""
        pytest.importorskip("litellm")
        monkeypatch.setenv("QTR_STRICT_POOL_KEY", "sk-pool")
        for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(var, raising=False)

        client_ports: list[int] = []

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            peer = writer.get_extra_info("peername")
            try:
                while True:
                    head = await reader.readuntil(b"\r\n\r\n")
                    length = 0
                    for line in head.decode("latin-1").split("\r\n"):
                        if line.lower().startswith("content-length:"):
                            length = int(line.split(":", 1)[1].strip())
                    if length:
                        await reader.readexactly(length)
                    client_ports.append(peer[1])
                    body = _pooled_chat_completion_body()
                    writer.write(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                        b"Connection: keep-alive\r\n\r\n" + body
                    )
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionResetError):
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        conn = _connection(
            provider="openai",
            model="research-model",
            api_base=f"http://127.0.0.1:{port}/v1",
            credential_ref="env:QTR_STRICT_POOL_KEY",
        )
        client = LiteLLMClient(MagicMock())
        try:
            for remaining_s in (30.0, 20.0, 10.0, 5.0, 3.0):
                request = _request(deadline=asyncio.get_running_loop().time() + remaining_s)
                response = await asyncio.wait_for(
                    client.invoke_single_connection(request, conn, request.deadline, _attempt_context()),
                    timeout=25.0,
                )
                assert response.content == "pong"
        finally:
            await aclose_strict_client_pool()
            server.close()
            await server.wait_closed()

        assert len(client_ports) == 5
        assert len(set(client_ports)) == 1, f"expected one reused TCP connection, got source ports {client_ports}"

    async def test_guard_contextvar_is_task_local(self):
        """422 守卫按请求绑定：共享 client 并发时互不串扰（P0-7）。"""
        guard_422 = litellm_client_module._StrictNoDropResendGuard()
        guard_200 = litellm_client_module._StrictNoDropResendGuard()

        def _response(status: int) -> httpx.Response:
            return httpx.Response(status, request=httpx.Request("POST", "https://example.test/v1/chat/completions"))

        async def _run(guard, status: int) -> None:
            token = litellm_client_module._STRICT_GUARD_CONTEXT.set(guard)
            try:
                await litellm_client_module._strict_response_guard_hook(_response(status))
            except litellm_client_module._StrictParamRefusal:
                pass
            finally:
                litellm_client_module._STRICT_GUARD_CONTEXT.reset(token)

        await asyncio.gather(_run(guard_422, 422), _run(guard_200, 200))

        assert guard_422.rejected_status == 422
        assert guard_200.rejected_status is None


class TestStrictEndpointResolution:
    """P0-7：空 api_base 的供应商差异（openai 默认 /v1；azure/custom 零出站）。"""

    async def test_openai_empty_api_base_uses_sdk_default_v1(self):
        """openai 留空 api_base 传 base_url=None（SDK 默认 /v1，防 /chat/completions 404）。"""
        target = litellm_client_module._strict_client_target(
            provider="openai", litellm_model="openai/gpt-4o", api_base=None, api_key="sk-x"
        )
        assert target == (None, "api.openai.com")

        client = litellm_client_module._build_strict_guard_client(
            provider="openai",
            litellm_model="openai/gpt-4o",
            api_base=None,
            api_key="sk-x",
            api_version=None,
            timeout=litellm_client_module._STRICT_CLIENT_TIMEOUT,
        )
        assert client is not None
        try:
            assert str(client.base_url).rstrip("/") == "https://api.openai.com/v1"
        finally:
            await client.close()

    @pytest.mark.parametrize("provider", ["deepseek", "qwen", "zhipu", "moonshot", "minimax"])
    def test_domestic_providers_fall_back_to_project_endpoint(self, provider: str):
        from utils.llm_providers import LLM_PROVIDERS

        target = litellm_client_module._strict_client_target(
            provider=provider, litellm_model="openai/model", api_base=None, api_key="sk-x"
        )
        assert target is not None
        assert target[0] == LLM_PROVIDERS[provider]["base_url"]
        assert target[1]

    def test_missing_project_default_endpoint_fails_closed(self, monkeypatch: pytest.MonkeyPatch):
        """目录缺默认端点时不得回落 SDK 默认 OpenAI 域（检视建议 #1，fail-closed）。"""
        from utils.llm_providers import LLM_PROVIDERS

        monkeypatch.setitem(LLM_PROVIDERS, "deepseek", {**LLM_PROVIDERS["deepseek"], "base_url": ""})

        assert (
            litellm_client_module._strict_client_target(
                provider="deepseek", litellm_model="openai/model", api_base=None, api_key="sk-x"
            )
            is None
        )

    @pytest.mark.parametrize(("provider", "litellm_model"), [("azure", "azure/model"), ("custom", "openai/model")])
    def test_providers_without_default_endpoint_are_not_injected(self, provider: str, litellm_model: str):
        assert (
            litellm_client_module._strict_client_target(
                provider=provider, litellm_model=litellm_model, api_base=None, api_key="sk-x"
            )
            is None
        )

    @pytest.mark.parametrize("provider", ["azure", "custom"])
    async def test_empty_api_base_refuses_before_outbound(self, monkeypatch: pytest.MonkeyPatch, provider: str):
        """azure / custom 留空 api_base → 零出站拒绝（不构造请求、不解析凭据）。"""
        monkeypatch.setenv("QTR_STRICT_MISSING_BASE_KEY", "sk-x")
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
            patch("services.ai_service.litellm_client.resolve_credential") as mock_cred,
        ):
            conn = _connection(
                provider=provider,
                model="model",
                api_base=None,
                credential_ref="env:QTR_STRICT_MISSING_BASE_KEY",
            )
            request = _request()
            with pytest.raises(ValueError, match="non-empty api_base"):
                await LiteLLMClient(MagicMock()).invoke_single_connection(
                    request, conn, request.deadline, _attempt_context()
                )

        mock_ac.assert_not_awaited()
        mock_cred.assert_not_called()


class TestStrictClientOrganizationPassthrough:
    """D06-06：``organization`` 已进入池键，构造 client 时必须同源透传。

    否则不同 organization 会共用一个丢弃了 organization 的 SDK client（池键区分槽位
    但槽内参数不一致）。空 / 空白 organization 不得下传：``organization=None`` 会让
    SDK 回落 ``OPENAI_ORG_ID`` 环境变量，与连接配置不一致。
    """

    @staticmethod
    def _build(**overrides: Any):
        kwargs: dict[str, Any] = {
            "provider": "openai",
            "litellm_model": "openai/gpt-4o",
            "api_base": "https://api.example.com/v1",
            "api_key": "sk-x",
            "api_version": None,
            "timeout": litellm_client_module._STRICT_CLIENT_TIMEOUT,
        }
        kwargs.update(overrides)
        return litellm_client_module._build_strict_guard_client(**kwargs)

    def test_organization_forwarded_to_async_openai(self):
        with patch("openai.AsyncOpenAI") as mock_sdk:
            self._build(organization="org-acme")

        assert mock_sdk.call_args.kwargs["organization"] == "org-acme"

    @pytest.mark.parametrize("organization", [None, "", "   "])
    def test_blank_organization_not_forwarded(self, organization: str | None):
        with patch("openai.AsyncOpenAI") as mock_sdk:
            self._build(organization=organization)

        assert "organization" not in mock_sdk.call_args.kwargs

    def test_azure_branch_keeps_organization_out_of_sdk_kwargs(self):
        """Azure 以 endpoint / deployment 寻址：池键分槽但不向 SDK 传 organization。"""
        with patch("openai.AsyncAzureOpenAI") as mock_sdk:
            self._build(
                provider="azure",
                litellm_model="azure/gpt-4o",
                api_base="https://res.openai.azure.com",
                api_version="2024-02-01",
                organization="org-acme",
            )

        assert "organization" not in mock_sdk.call_args.kwargs

    async def test_dispatch_forwards_organization_to_patched_factory(self):
        """patch 路径（N04 降级）：逐 attempt 构造时同样收到 organization。"""
        request_params = {
            "api_base": "https://api.example.com/v1",
            "api_key": "sk-x",
            "timeout": litellm_client_module._STRICT_CLIENT_TIMEOUT,
            "organization": "org-acme",
        }
        fake_client = SimpleNamespace(close=AsyncMock())
        with patch.object(litellm_client_module, "_build_strict_guard_client", return_value=fake_client) as factory:
            async with litellm_client_module._strict_egress_dispatch(
                request_params, provider="openai", litellm_model="openai/gpt-4o", api_version=None
            ) as guard:
                assert request_params["client"] is fake_client
                assert guard.rejected_status is None

        assert factory.call_args.kwargs["organization"] == "org-acme"

    async def test_pooled_client_matches_pool_key_organization(self):
        """池化路径：真实 client 的 organization 与池键槽位同源，不共用一个丢弃组织的 client。"""
        request_params = {
            "api_base": "https://api.example.com/v1",
            "api_key": "sk-x",
            "timeout": litellm_client_module._STRICT_CLIENT_TIMEOUT,
            "organization": "org-acme",
        }
        litellm_client_module.reset_strict_client_pool()
        try:
            async with litellm_client_module._strict_egress_dispatch(
                request_params, provider="openai", litellm_model="openai/gpt-4o", api_version=None
            ):
                client = request_params["client"]
                assert client.organization == "org-acme"

            keys = list(litellm_client_module._get_strict_client_pool()._clients)
            assert keys and keys[0][-1] == "org-acme"
        finally:
            await aclose_strict_client_pool()
            litellm_client_module.reset_strict_client_pool()


class TestPromptCachingP11:
    """P1-1：统一链 System Prompt 缓存断点与 prompt_cache_key 供应商收敛。"""

    def test_cached_usage_yields_real_discount(self, real_litellm):
        """真实 litellm 价格表下，缓存命中读 token 必须产生非零折扣（P1-1/C-4）。"""
        from litellm.types.utils import Usage

        from services.ai_service.pricing import estimate_cost

        base_cost = estimate_cost("openai/gpt-4o", 1000, 100)
        if base_cost is None:  # 价格表缺该模型时跳过（不把不可计价伪装成通过）
            pytest.skip("litellm price table lacks openai/gpt-4o")

        usage = Usage(
            prompt_tokens=1000,
            completion_tokens=100,
            total_tokens=1100,
            prompt_tokens_details={"cached_tokens": 800},
        )
        cached_cost = estimate_cost("openai/gpt-4o", 1000, 100, usage_object=usage)

        if cached_cost is None:
            pytest.fail("cached usage must be priced (None means unpriced)")
        assert cached_cost < base_cost

    async def test_long_system_prompt_injects_system_cache_point(self):
        payload = {"system_prompt": "规则" * 2000, "prompt": "分析"}
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
            patch("services.ai_service.litellm_client._check_prompt_caching_support", return_value=True),
            patch("services.ai_service.litellm_client._estimate_tokens", return_value=2000),
        ):
            mock_ac.return_value = _fake_response()
            request = _request(payload=payload)
            await LiteLLMClient(MagicMock()).invoke_single_connection(
                request,
                _connection(provider="anthropic", model="claude-sonnet-4-5", api_base="https://api.anthropic.com"),
                request.deadline,
                _attempt_context(),
            )

        assert mock_ac.await_args.kwargs["cache_control_injection_points"] == [
            {"location": "message", "role": "system"}
        ]

    async def test_short_system_prompt_skips_cache_point(self):
        payload = {"system_prompt": "be terse", "prompt": "分析"}
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
            patch("services.ai_service.litellm_client._check_prompt_caching_support", return_value=True),
            patch("services.ai_service.litellm_client._estimate_tokens", return_value=10),
        ):
            mock_ac.return_value = _fake_response()
            request = _request(payload=payload)
            await LiteLLMClient(MagicMock()).invoke_single_connection(
                request,
                _connection(provider="anthropic", model="claude-sonnet-4-5", api_base="https://api.anthropic.com"),
                request.deadline,
                _attempt_context(),
            )

        assert "cache_control_injection_points" not in mock_ac.await_args.kwargs

    async def test_auto_cache_provider_skips_cache_point(self):
        """OpenAI 为自动缓存，不接受 cache_control_injection_points（长 prompt 亦然）。"""
        payload = {"system_prompt": "规则" * 2000, "prompt": "分析"}
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
            patch("services.ai_service.litellm_client._check_prompt_caching_support", return_value=True),
            patch("services.ai_service.litellm_client._estimate_tokens", return_value=2000),
        ):
            mock_ac.return_value = _fake_response()
            request = _request(payload=payload)
            await LiteLLMClient(MagicMock()).invoke_single_connection(
                request,
                _connection(provider="openai", model="gpt-4o", api_base=None),
                request.deadline,
                _attempt_context(),
            )

        assert "cache_control_injection_points" not in mock_ac.await_args.kwargs

    @pytest.mark.parametrize(
        ("provider", "model", "api_base", "adapter_options"),
        [
            ("openai", "gpt-4o", None, {}),
            ("openai", "gpt-4o", "https://api.openai.com/v1", {}),
            ("openai", "gpt-4o", "https://proxy.example.com/v1", {"enable_prompt_cache_key": True}),
        ],
    )
    async def test_prompt_cache_key_allowed_for_official_openai(
        self, provider: str, model: str, api_base: str | None, adapter_options: dict
    ):
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            request = _request()
            await LiteLLMClient(MagicMock()).invoke_single_connection(
                request,
                _connection(provider=provider, model=model, api_base=api_base, adapter_options=adapter_options),
                request.deadline,
                _attempt_context(),
            )

        key = mock_ac.await_args.kwargs["prompt_cache_key"]
        assert key.startswith("qtrading:")
        assert 3 <= len(key) <= 64

    async def _capture_openai_prompt_cache_key(self, payload: dict) -> str:
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            request = _request(payload=payload)
            await LiteLLMClient(MagicMock()).invoke_single_connection(
                request,
                _connection(provider="openai", model="gpt-4o", api_base=None),
                request.deadline,
                _attempt_context(),
            )
        return mock_ac.await_args.kwargs["prompt_cache_key"]

    async def test_prompt_cache_key_stable_across_user_prompts(self):
        """F-03：同 System Prompt、不同个股 user prompt → 同一缓存路由键（批量选股复用）。"""

        system_prompt = "统一选股规则：按质量/估值/资金面打分。"
        stock_a = {"system_prompt": system_prompt, "prompt": "分析股票 600519 贵州茅台"}
        stock_b = {"system_prompt": system_prompt, "prompt": "分析股票 000001 平安银行"}

        key_a = await self._capture_openai_prompt_cache_key(stock_a)
        key_b = await self._capture_openai_prompt_cache_key(stock_b)

        assert key_a == key_b
        assert key_a.startswith("qtrading:stock_analysis:")

    async def test_prompt_cache_key_differs_for_different_system_prompts(self):
        """F-03：System Prompt 不同 → 缓存路由键必须不同（不误并桶）。"""

        key_a = await self._capture_openai_prompt_cache_key({"system_prompt": "规则 A", "prompt": "分析"})
        key_b = await self._capture_openai_prompt_cache_key({"system_prompt": "规则 B", "prompt": "分析"})

        assert key_a != key_b
        assert key_a.startswith("qtrading:stock_analysis:")
        assert key_b.startswith("qtrading:stock_analysis:")

    @pytest.mark.parametrize(
        ("provider", "model", "api_base"),
        [
            ("deepseek", "deepseek-chat", "https://api.deepseek.com"),
            ("qwen", "qwen-max", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
            ("zhipu", "glm-4", "https://open.bigmodel.cn/api/paas/v4"),
            ("moonshot", "moonshot-v1-8k", "https://api.moonshot.cn/v1"),
            ("minimax", "abab6.5s-chat", "https://api.minimax.chat/v1"),
            ("anthropic", "claude-sonnet-4-5", "https://api.anthropic.com"),
            ("google", "gemini-2.5-pro", "https://generativelanguage.googleapis.com"),
            ("custom", "gpt-4o", "https://proxy.example.com/v1"),
        ],
    )
    async def test_prompt_cache_key_never_sent_to_non_official_providers(
        self, provider: str, model: str, api_base: str
    ):
        """drop_params=False 下向非官方供应商发送 prompt_cache_key 会 400/422（P1-1）。"""
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = _fake_response()
            request = _request()
            await LiteLLMClient(MagicMock()).invoke_single_connection(
                request,
                _connection(provider=provider, model=model, api_base=api_base),
                request.deadline,
                _attempt_context(),
            )

        assert "prompt_cache_key" not in mock_ac.await_args.kwargs
        assert mock_ac.await_args.kwargs["drop_params"] is False


class TestResponseSchemaP13:
    """P1-3：payload["response_schema"] 支持模型下传、不支持回退 json_object。"""

    async def test_supported_model_receives_pydantic_schema(self):
        from pydantic import BaseModel

        class _Schema(BaseModel):
            value: str

        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
            patch("services.ai_service.litellm_client._check_response_schema_support", return_value=True),
        ):
            mock_ac.return_value = _fake_response()
            request = _request(payload={"system_prompt": "s", "prompt": "p", "response_schema": _Schema})
            await LiteLLMClient(MagicMock()).invoke_single_connection(
                request, _connection(), request.deadline, _attempt_context()
            )

        assert mock_ac.await_args.kwargs["response_format"] is _Schema

    async def test_unsupported_model_falls_back_to_json_object(self):
        from pydantic import BaseModel

        class _Schema(BaseModel):
            value: str

        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
            patch("services.ai_service.litellm_client._check_response_schema_support", return_value=False),
        ):
            mock_ac.return_value = _fake_response()
            request = _request(payload={"system_prompt": "s", "prompt": "p", "response_schema": _Schema})
            await LiteLLMClient(MagicMock()).invoke_single_connection(
                request, _connection(), request.deadline, _attempt_context()
            )

        assert mock_ac.await_args.kwargs["response_format"] == {"type": "json_object"}

    async def test_capability_check_receives_catalog_model(self):
        """F-04：能力查询按（连接原始 provider, 裸模型名）解析目录键，而非路由前缀。

        qwen 的运行前缀是共享的 ``openai``（litellm_model=``openai/qwq-32b``），仅凭
        拼好的路由串无法回溯 ``dashscope/qwq-32b``；必须把 catalog_model 传给能力查询。
        """
        from pydantic import BaseModel

        class _Schema(BaseModel):
            value: str

        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
            patch("services.ai_service.litellm_client._check_response_schema_support", return_value=True) as mock_check,
        ):
            mock_ac.return_value = _fake_response()
            request = _request(payload={"system_prompt": "s", "prompt": "p", "response_schema": _Schema})
            await LiteLLMClient(MagicMock()).invoke_single_connection(
                request,
                _connection(
                    provider="qwen",
                    model="qwq-32b",
                    api_base="https://dashscope.aliyuncs.com/compatible-mode/v1",
                ),
                request.deadline,
                _attempt_context(),
            )

        mock_check.assert_called_once_with("dashscope/qwq-32b")
        assert mock_ac.await_args.kwargs["model"] == "openai/qwq-32b"

    async def test_non_basemodel_schema_rejected_before_outbound(self):
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            request = _request(payload={"system_prompt": "s", "prompt": "p", "response_schema": {"type": "object"}})
            with pytest.raises(ValueError, match="response_schema"):
                await LiteLLMClient(MagicMock()).invoke_single_connection(
                    request, _connection(), request.deadline, _attempt_context()
                )

        mock_ac.assert_not_awaited()

    def test_business_schemas_convert_to_strict_json_schema(self, real_litellm):
        """六个业务 schema 均可被 litellm 转为 strict json_schema（无 anyOf 数组陷阱）。"""
        from litellm.llms.base_llm.base_utils import type_to_response_format_param

        from services.ai_service.news_classifier import (
            NewsBundledOutput,
            NewsLegacyOutput,
            NewsSentimentOutput,
            NewsTopicOutput,
        )
        from services.ai_service.news_risk import RiskOutput
        from services.ai_service.output import StockAnalysisOutput

        for schema in (
            StockAnalysisOutput,
            NewsTopicOutput,
            NewsBundledOutput,
            NewsLegacyOutput,
            NewsSentimentOutput,
            RiskOutput,
        ):
            response_format = type_to_response_format_param(schema)
            assert response_format["json_schema"]["strict"] is True

        stock_schema = type_to_response_format_param(StockAnalysisOutput)["json_schema"]["schema"]
        assert stock_schema["properties"]["uncertainty_factors"]["type"] == "array"

        # R2-07：旧链默认 prompt 要求 emoji，strict 转换后该键必须可被模型返回
        # （additionalProperties:false 下未声明键会被供应商侧拒绝）。
        legacy_schema = type_to_response_format_param(NewsLegacyOutput)["json_schema"]["schema"]
        assert legacy_schema["additionalProperties"] is False
        assert "emoji" in legacy_schema["properties"]
        assert "emoji" in legacy_schema["required"]


class TestStrictClientPoolEviction:
    """检视建议 #2：release 后收敛临时超界，停机等待在途关闭任务。"""

    async def test_release_evicts_overflow_when_all_were_busy(self):
        pool = litellm_client_module._StrictClientPool(maxsize=1)
        closed: list[str] = []

        def _factory(label: str):
            fake = MagicMock()

            async def _close():
                closed.append(label)

            fake.close = _close
            return fake

        pool.acquire(("a",), lambda: _factory("a"))
        pool.acquire(("b",), lambda: _factory("b"))
        assert len(pool._clients) == 2  # 全部在用：允许临时超界

        pool.release(("a",))
        assert len(pool._clients) == 1  # 释放后立即收敛回上界

        await pool.aclose_all()
        assert sorted(closed) == ["a", "b"]


class TestStrictClientPoolReloadInvalidation:
    """F-11：配置热重载释放旧凭证连接，空闲立即关闭、在途 release 后关闭。"""

    async def test_invalidate_idle_closes_idle_and_defers_busy(self):
        pool = litellm_client_module._StrictClientPool()
        closed: list[str] = []

        def _factory(label: str):
            fake = MagicMock()

            async def _close():
                closed.append(label)

            fake.close = _close
            return fake

        pool.acquire(("idle",), lambda: _factory("idle"))
        pool.release(("idle",))
        pool.acquire(("busy",), lambda: _factory("busy"))

        pool.invalidate_idle()

        assert ("idle",) not in pool._clients
        assert ("busy",) in pool._clients
        assert ("busy",) in pool._stale_keys
        # 空闲 client 的关闭任务已调度；在途 client 不被打断。
        await asyncio.gather(*tuple(pool._close_tasks))
        assert closed == ["idle"]

        pool.release(("busy",))
        assert ("busy",) not in pool._clients
        assert ("busy",) not in pool._stale_keys
        await asyncio.gather(*tuple(pool._close_tasks))
        assert closed == ["idle", "busy"]

    async def test_acquire_after_invalidate_clears_stale_mark(self):
        pool = litellm_client_module._StrictClientPool()
        clients: list[MagicMock] = []

        def _factory():
            fake = MagicMock()
            fake.close = AsyncMock()
            clients.append(fake)
            return fake

        pool.acquire(("reused",), _factory)
        pool.invalidate_idle()
        assert ("reused",) in pool._stale_keys

        # 同键重新启用：撤销过期标记，避免后续 release 关掉新在途请求的 client。
        pool.acquire(("reused",), _factory)
        assert ("reused",) not in pool._stale_keys
        pool.release(("reused",))
        pool.release(("reused",))
        clients[0].close.assert_not_called()
        await pool.aclose_all()

    def test_invalidate_without_running_loop_is_noop(self):
        from services.ai_service.litellm_client import invalidate_strict_client_pool

        assert invalidate_strict_client_pool() is False


# ---------------------------------------------------------------------------
# P1-4：统一单链流式（on_chunk）与 reasoning_content
# ---------------------------------------------------------------------------
class _FakeAsyncStream:
    """可控异步流替身：按序产出 chunk，耗尽后按需抛出异常，记录关闭事实。"""

    def __init__(self, chunks, *, model: str | None = "deepseek/deepseek-chat", error: Exception | None = None):
        self._chunks = list(chunks)
        self._index = 0
        self.model = model
        self.closed = False
        self._error = error

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._index < len(self._chunks):
            chunk = self._chunks[self._index]
            self._index += 1
            return chunk
        if self._error is not None:
            raise self._error
        raise StopAsyncIteration

    async def aclose(self):
        self.closed = True


def _stream_chunk(
    *,
    content: str | None = None,
    reasoning: str | None = None,
    refusal: str | None = None,
    finish: str | None = None,
    usage: Any = None,
    model: str | None = None,
):
    delta = SimpleNamespace(content=content, reasoning_content=reasoning, refusal=refusal)
    chunk = SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)], usage=usage)
    if model is not None:
        chunk.model = model
    return chunk


class TestInvokeSingleConnectionStreaming:
    """P1-4：``on_chunk`` 走真流；reasoning 落 metadata；拒绝/断流语义与旧链一致。"""

    async def _invoke(self, stream: _FakeAsyncStream, payload: dict | None = None, on_chunk=None):
        client = LiteLLMClient(MagicMock())
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service.acompletion", new_callable=AsyncMock) as mock_ac,
        ):
            mock_ac.return_value = stream
            response = await client.invoke_single_connection(
                _request(payload),
                _connection(),
                asyncio.get_running_loop().time() + 30.0,
                _attempt_context(),
                on_chunk=on_chunk,
            )
        return response, mock_ac

    @pytest.mark.asyncio
    async def test_streaming_forwards_content_and_reasoning(self):
        stream = _FakeAsyncStream(
            [
                _stream_chunk(content="hello", reasoning="think"),
                _stream_chunk(finish="stop"),
                # 典型供应商 usage 终块：choices 为空，仅承载用量
                SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=100, completion_tokens=10)),
            ]
        )
        seen: list[tuple[str, bool]] = []
        response, mock_ac = await self._invoke(stream, {"prompt": "hello"}, lambda t, r: seen.append((t, r)))

        assert ("hello", False) in seen
        assert ("think", True) in seen
        assert response.content == "hello"
        # reasoning_content 落 metadata（统一出口不再丢失思考摘要）
        assert response.metadata["reasoning_content"] == "think"
        assert response.usage is not None and response.usage.input_total_tokens == 100
        assert response.usage.output_tokens == 10
        # 真流参数：stream_options 请求 usage；stream=True 由消费函数显式传入
        call_kwargs = mock_ac.await_args.kwargs
        assert call_kwargs["stream"] is True
        assert call_kwargs["stream_options"] == {"include_usage": True}
        assert stream.closed is True

    @pytest.mark.asyncio
    async def test_streaming_reasoning_only_not_masqueraded_as_content(self):
        """P1-4/R21：只有 reasoning 时正文保持空，不把思考冒充为业务输出。"""
        stream = _FakeAsyncStream([_stream_chunk(reasoning="think"), _stream_chunk(finish="stop")])
        response, _ = await self._invoke(stream, {"prompt": "hello"}, lambda t, r: None)

        assert response.content == ""
        assert response.metadata["reasoning_content"] == "think"

    @pytest.mark.asyncio
    async def test_streaming_refusal_raises_terminal_error(self):
        from core.errors import AIContentRefusedError

        stream = _FakeAsyncStream([_stream_chunk(content="partial", refusal="blocked", finish="content_filter")])
        with pytest.raises(AIContentRefusedError) as exc_info:
            await self._invoke(stream, {"prompt": "hello"}, lambda t, r: None)
        assert "streaming response" in str(exc_info.value)
        assert stream.closed is True

    @pytest.mark.asyncio
    async def test_streaming_interruption_strict_json_raises(self):
        stream = _FakeAsyncStream([_stream_chunk(content="hello")], error=httpx.ReadError("cut"))
        seen: list[str] = []
        with pytest.raises(httpx.ReadError) as exc_info:
            await self._invoke(stream, {"prompt": "hello", "json_mode": True}, lambda t, r: seen.append(t))
        assert "cut" in str(exc_info.value)
        assert seen == ["hello"]
        assert stream.closed is True

    @pytest.mark.asyncio
    async def test_streaming_interruption_non_json_returns_partial(self):
        stream = _FakeAsyncStream([_stream_chunk(content="hello")], error=httpx.ReadError("cut"))
        response, _ = await self._invoke(stream, {"prompt": "hello"}, lambda t, r: None)
        assert response.content == "hello"
        assert response.usage is None
        assert stream.closed is True

    @pytest.mark.asyncio
    async def test_streaming_actual_model_collected_from_chunk(self):
        """F-07：stream 容器无 ``.model`` 时，逐 chunk 兜底采集生效模型。"""
        stream = _FakeAsyncStream(
            [_stream_chunk(content="hi", model="proxy/served-model"), _stream_chunk(finish="stop")],
            model=None,
        )
        response, _ = await self._invoke(stream, {"prompt": "hello"}, lambda t, r: None)

        assert response.actual_model == "proxy/served-model"
        assert stream.closed is True

    @pytest.mark.asyncio
    async def test_streaming_strict_json_missing_finish_reason_raises(self):
        """F-07/R21：strict JSON 下流结束但无 ``finish_reason`` = 截断流，不得当有效输出。"""
        from core.model_management_types import ModelOutputValidationError

        stream = _FakeAsyncStream([_stream_chunk(content='{"score": 80}')])
        seen: list[str] = []
        with pytest.raises(ModelOutputValidationError) as exc_info:
            await self._invoke(stream, {"prompt": "hello", "json_mode": True}, lambda t, r: seen.append(t))
        assert "finish_reason" in str(exc_info.value)
        # 已收到的分片先交付（exposure 语义），随后才按截断失败
        assert seen == ['{"score": 80}']
        assert stream.closed is True

    @pytest.mark.asyncio
    async def test_streaming_non_strict_missing_finish_reason_returns_partial(self):
        """非 strict 路径保持既有 partial 语义（仅 strict JSON 拦截截断流）。"""
        stream = _FakeAsyncStream([_stream_chunk(content="partial")])
        response, _ = await self._invoke(stream, {"prompt": "hello"}, lambda t, r: None)

        assert response.content == "partial"
        assert stream.closed is True
