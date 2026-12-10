"""S3 模型兼容性服务单测（MM-06：参数 clamp 与能力校验；P2-3：能力剔除）。

覆盖：
- 本地 GGUF：max_length clamp 至 n_ctx - 8（防越界，模型统一.md §6.2）；
- 超时下限 clamp 至 1.0s；
- n_ctx 不足以承载推理时判不兼容（缺失不伪装为可用，R21 邻域）；
- 远程 litellm：支持 / 不支持 / 未知三态，能力查询结果缓存与异常降级，
  自定义部署与未加载 litellm 一律透传。
"""

import pytest

from services.ai_service.model_compatibility import ModelCompatibilityService

pytestmark = pytest.mark.unit


def _local_conn(**overrides):
    conn = {
        "connection_id": "conn-local",
        "connection_revision": 1,
        "adapter_kind": "gguf_chat",
        "provider": "local",
        "model": "models/finbert2-base-f16.gguf",
        "api_base": None,
        "adapter_options": {"n_ctx": 512, "max_length": 600, "timeout": 0.2, "n_threads": 4},
        "context_window": None,
        "concurrency_limit": 1,
        "credential_ref": None,
        "credential_version": None,
    }
    conn.update(overrides)
    return conn


def _remote_conn(**overrides):
    conn = {
        "connection_id": "conn-remote",
        "connection_revision": 3,
        "adapter_kind": "litellm_chat",
        "provider": "zhipu",
        "model": "glm-4-air",
        "api_base": None,
        "adapter_options": {"temperature": 0.2},
        "context_window": 8192,
        "concurrency_limit": 4,
        "credential_ref": "keyring:item",
        "credential_version": "v1",
    }
    conn.update(overrides)
    return conn


class _FakeLitellm:
    """能力查询替身：按目录键返回预设值（list / None / Exception）。"""

    def __init__(self, mapping: dict[str, object] | None = None) -> None:
        self.mapping = mapping or {}
        self.calls: list[str] = []

    def get_supported_openai_params(self, model: str):
        self.calls.append(model)
        value = self.mapping.get(model)
        if isinstance(value, Exception):
            raise value
        return value


class TestLocalClamp:
    def setup_method(self):
        self.svc = ModelCompatibilityService()

    def test_max_length_clamped_to_n_ctx_minus_8(self):
        decision = self.svc.resolve_execution_params(_local_conn())
        assert decision.compatible is True
        assert decision.resolved_options["max_length"] == 504  # 512 - 8

    def test_max_length_within_budget_unchanged(self):
        conn = _local_conn(adapter_options={"n_ctx": 512, "max_length": 128, "timeout": 2.0})
        decision = self.svc.resolve_execution_params(conn)
        assert decision.resolved_options["max_length"] == 128

    def test_timeout_clamped_to_minimum_1s(self):
        decision = self.svc.resolve_execution_params(_local_conn())
        assert decision.resolved_options["timeout"] == 1.0

    def test_timeout_above_minimum_unchanged(self):
        conn = _local_conn(adapter_options={"n_ctx": 512, "max_length": 128, "timeout": 3.5})
        decision = self.svc.resolve_execution_params(conn)
        assert decision.resolved_options["timeout"] == 3.5

    def test_n_ctx_too_small_marked_incompatible(self):
        conn = _local_conn(adapter_options={"n_ctx": 8, "max_length": 8, "timeout": 2.0})
        decision = self.svc.resolve_execution_params(conn)
        assert decision.compatible is False
        # n_ctx=8 == 保留值下限，必须给出精确归因（含实际值）而非泛化拒绝
        assert decision.reason is not None and "n_ctx" in decision.reason and "8" in decision.reason

    def test_missing_n_ctx_marked_incompatible(self):
        conn = _local_conn(adapter_options={"max_length": 128})
        decision = self.svc.resolve_execution_params(conn)
        assert decision.compatible is False

    def test_local_options_never_query_litellm(self):
        fake = _FakeLitellm()
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        svc.resolve_execution_params(_local_conn())
        assert fake.calls == []


class TestRemotePassthrough:
    def setup_method(self):
        self.fake = _FakeLitellm({"zai/glm-4-air": ["temperature", "max_tokens"]})
        self.svc = ModelCompatibilityService(litellm_getter=lambda: self.fake)

    def test_remote_options_passthrough_unchanged(self):
        decision = self.svc.resolve_execution_params(_remote_conn())
        assert decision.compatible is True
        assert decision.resolved_options == {"temperature": 0.2}

    def test_resolved_options_are_copies_not_aliases(self):
        conn = _local_conn()
        decision = self.svc.resolve_execution_params(conn)
        decision.resolved_options["max_length"] = 999
        assert conn["adapter_options"]["max_length"] == 600

    def test_remote_input_options_not_mutated(self):
        conn = _remote_conn(adapter_options={"temperature": 0.2, "response_format": {"type": "json_object"}})
        self.svc.resolve_execution_params(conn)
        assert conn["adapter_options"] == {"temperature": 0.2, "response_format": {"type": "json_object"}}


class TestRemoteCapabilityFiltering:
    def test_supported_option_kept(self):
        fake = _FakeLitellm({"zai/glm-4-air": ["temperature", "max_tokens"]})
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        decision = svc.resolve_execution_params(_remote_conn(adapter_options={"temperature": 0.2}))
        assert decision.resolved_options == {"temperature": 0.2}

    def test_unsupported_option_dropped(self):
        fake = _FakeLitellm({"dashscope/qwen-max": ["temperature", "max_tokens"]})
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        decision = svc.resolve_execution_params(
            _remote_conn(
                provider="qwen",
                model="qwen-max",
                adapter_options={"temperature": 0.2, "response_format": {"type": "json_object"}},
            )
        )
        assert decision.compatible is True
        assert decision.resolved_options == {"temperature": 0.2}

    def test_unknown_result_none_keeps_options(self):
        fake = _FakeLitellm({"zai/glm-4-air": None})
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        decision = svc.resolve_execution_params(
            _remote_conn(adapter_options={"temperature": 0.2, "reasoning_effort": "low"})
        )
        assert decision.resolved_options == {"temperature": 0.2, "reasoning_effort": "low"}

    def test_litellm_not_loaded_keeps_options(self):
        svc = ModelCompatibilityService(litellm_getter=lambda: None)
        decision = svc.resolve_execution_params(
            _remote_conn(adapter_options={"temperature": 0.2, "response_format": {"type": "json_object"}})
        )
        assert decision.resolved_options == {"temperature": 0.2, "response_format": {"type": "json_object"}}

    def test_query_exception_degrades_to_passthrough(self):
        fake = _FakeLitellm({"zai/glm-4-air": RuntimeError("boom")})
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        decision = svc.resolve_execution_params(
            _remote_conn(adapter_options={"temperature": 0.2, "response_format": {"type": "json_object"}})
        )
        assert decision.resolved_options == {"temperature": 0.2, "response_format": {"type": "json_object"}}

    def test_malformed_result_degrades_to_passthrough(self):
        fake = _FakeLitellm({"zai/glm-4-air": {"temperature": True}})
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        decision = svc.resolve_execution_params(
            _remote_conn(adapter_options={"temperature": 0.2, "response_format": {"type": "json_object"}})
        )
        assert decision.resolved_options == {"temperature": 0.2, "response_format": {"type": "json_object"}}

    @pytest.mark.parametrize("provider", ["azure", "custom"])
    def test_deployment_style_provider_never_queried(self, provider):
        fake = _FakeLitellm({})
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        decision = svc.resolve_execution_params(
            _remote_conn(
                provider=provider,
                model="my-deployment",
                adapter_options={"temperature": 0.2, "reasoning_effort": "high"},
            )
        )
        assert decision.resolved_options == {"temperature": 0.2, "reasoning_effort": "high"}
        assert fake.calls == []

    def test_non_capability_keys_never_dropped(self):
        fake = _FakeLitellm({"zai/glm-4-air": []})
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        options = {
            "timeout": 12.0,
            "api_version": "2025-04-01-preview",
            "enable_prompt_cache_key": True,
            "temperature": 0.2,
        }
        decision = svc.resolve_execution_params(_remote_conn(adapter_options=options))
        assert decision.resolved_options == {
            "timeout": 12.0,
            "api_version": "2025-04-01-preview",
            "enable_prompt_cache_key": True,
        }

    def test_empty_options_do_not_query(self):
        fake = _FakeLitellm({})
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        decision = svc.resolve_execution_params(_remote_conn(adapter_options={}))
        assert decision.resolved_options == {}
        assert fake.calls == []

    def test_missing_model_keeps_options(self):
        fake = _FakeLitellm({})
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        decision = svc.resolve_execution_params(_remote_conn(model="", adapter_options={"temperature": 0.2}))
        assert decision.resolved_options == {"temperature": 0.2}
        assert fake.calls == []

    def test_catalog_key_normalization(self):
        fake = _FakeLitellm(
            {
                "zai/glm-4-air": ["temperature"],
                "dashscope/qwen-max": ["temperature"],
                "gemini/gemini-2.5-pro": ["temperature"],
            }
        )
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        svc.resolve_execution_params(
            _remote_conn(provider="zhipu", model="glm-4-air", adapter_options={"temperature": 0.2})
        )
        svc.resolve_execution_params(
            _remote_conn(provider="qwen", model="qwen-max", adapter_options={"temperature": 0.2})
        )
        svc.resolve_execution_params(
            _remote_conn(provider="google", model="gemini-2.5-pro", adapter_options={"temperature": 0.2})
        )
        assert fake.calls == ["zai/glm-4-air", "dashscope/qwen-max", "gemini/gemini-2.5-pro"]

    def test_result_cached_per_catalog_model(self):
        fake = _FakeLitellm({"zai/glm-4-air": ["temperature"]})
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        conn = _remote_conn(adapter_options={"temperature": 0.2})
        svc.resolve_execution_params(conn)
        svc.resolve_execution_params(dict(conn))
        assert fake.calls == ["zai/glm-4-air"]

    def test_query_exception_not_cached(self):
        fake = _FakeLitellm({"zai/glm-4-air": RuntimeError("boom")})
        svc = ModelCompatibilityService(litellm_getter=lambda: fake)
        conn = _remote_conn(adapter_options={"temperature": 0.2})
        svc.resolve_execution_params(conn)
        svc.resolve_execution_params(dict(conn))
        # 异常不缓存：后续调用可重试恢复（仍透传，不伪造能力）
        assert fake.calls == ["zai/glm-4-air", "zai/glm-4-air"]
