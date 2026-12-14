"""S3 模型兼容性服务单测（MM-06：参数 clamp；R2-02：不做能力剔除）。

覆盖：
- 本地 GGUF：max_length clamp 至 n_ctx - 8（防越界，模型统一.md §6.2）；
- 超时下限 clamp 至 1.0s；
- n_ctx 不足以承载推理时判不兼容（缺失不伪装为可用，R21 邻域）；
- 远程 litellm：``adapter_options`` 原样透传——不按 litellm 能力表剔除生成参数
  （剔除对真实出站零影响，且存在误删真实能力 / 把未知当支持的假阳性，R2-02）。
"""

import sys
import types

import pytest

from services.ai_service import model_compatibility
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
        "model": "glm-4.5",
        "api_base": None,
        "adapter_options": {"temperature": 0.2},
        "context_window": 8192,
        "concurrency_limit": 4,
        "credential_ref": "keyring:item",
        "credential_version": "v1",
    }
    conn.update(overrides)
    return conn


class _RecordingLitellm(types.ModuleType):
    """伪造 litellm 模块：任何能力查询都被记录（用于证明兼容服务不再查询能力表）。"""

    def __init__(self) -> None:
        super().__init__("litellm")
        self.param_queries: list[str] = []
        self.info_queries: list[str] = []

    def get_supported_openai_params(self, model: str):
        self.param_queries.append(model)
        return ["max_tokens", "temperature"]

    def get_model_info(self, model: str):
        self.info_queries.append(model)
        return {"key": model}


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

    def test_non_numeric_timeout_not_clamped(self):
        conn = _local_conn(adapter_options={"n_ctx": 512, "max_length": 128, "timeout": "30"})
        decision = self.svc.resolve_execution_params(conn)
        assert decision.resolved_options["timeout"] == "30"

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

    def test_incompatible_decision_carries_no_options(self):
        conn = _local_conn(adapter_options={"n_ctx": 4, "max_length": 128})
        assert self.svc.resolve_execution_params(conn).resolved_options == {}

    @pytest.mark.parametrize("adapter_kind", ["gguf_chat", "gguf_sentiment"])
    def test_both_local_adapter_kinds_clamped(self, adapter_kind):
        conn = _local_conn(adapter_kind=adapter_kind)
        decision = self.svc.resolve_execution_params(conn)
        assert decision.resolved_options["max_length"] == 504

    def test_local_options_never_query_litellm(self, monkeypatch):
        fake = _RecordingLitellm()
        monkeypatch.setitem(sys.modules, "litellm", fake)
        self.svc.resolve_execution_params(_local_conn())
        assert fake.param_queries == []
        assert fake.info_queries == []


class TestRemotePassthrough:
    """R2-02：远程连接参数原样透传，不按能力表剔除。"""

    def setup_method(self):
        self.svc = ModelCompatibilityService()

    def test_sampling_and_contract_params_preserved(self, monkeypatch):
        """zai/glm-4.5 形态：response_format 与采样参数都不得被剔除。"""
        fake = _RecordingLitellm()
        monkeypatch.setitem(sys.modules, "litellm", fake)
        options = {
            "temperature": 0.3,
            "top_p": 0.9,
            "seed": 7,
            "parallel_tool_calls": True,
            "response_format": {"type": "json_object"},
        }
        decision = self.svc.resolve_execution_params(_remote_conn(model="glm-4.5", adapter_options=options))
        assert decision.compatible is True
        assert decision.reason is None
        assert decision.resolved_options == options

    def test_unknown_model_options_untouched(self, monkeypatch):
        """未知模型不得被当成「全支持」后剔除（litellm 对未映射模型返回默认全表）。"""
        fake = _RecordingLitellm()
        monkeypatch.setitem(sys.modules, "litellm", fake)
        options = {"temperature": 0.2, "seed": 1, "logprobs": True}
        decision = self.svc.resolve_execution_params(
            _remote_conn(provider="openai", model="nonexistent-xyz", adapter_options=options)
        )
        assert decision.resolved_options == options

    def test_capability_catalog_never_queried(self, monkeypatch):
        """兼容服务不再读取 litellm 能力/目录：没有「永不消费」的过滤可空转。"""
        fake = _RecordingLitellm()
        monkeypatch.setitem(sys.modules, "litellm", fake)
        self.svc.resolve_execution_params(_remote_conn(adapter_options={"temperature": 0.2, "seed": 3}))
        assert fake.param_queries == []
        assert fake.info_queries == []

    def test_dotted_and_prefixed_model_ids_untouched(self):
        for provider, model in (("zhipu", "zai/glm-4.5"), ("qwen", "qwen-max"), ("azure", "my-deploy")):
            options = {"temperature": 0.2, "api_version": "2025-04-01-preview"}
            decision = self.svc.resolve_execution_params(
                _remote_conn(provider=provider, model=model, adapter_options=options)
            )
            assert decision.resolved_options == options

    def test_deployment_style_provider_options_untouched(self):
        options = {"temperature": 0.2, "reasoning_effort": "high"}
        decision = self.svc.resolve_execution_params(
            _remote_conn(provider="custom", model="my-model", adapter_options=options)
        )
        assert decision.resolved_options == options

    def test_non_adapter_options_keys_never_leak(self):
        """只读 adapter_options：connection 上其它键（如 frozen_params）既不透出也不改写。"""
        conn = _remote_conn()
        conn["frozen_params"] = {"temperature": 0.2, "top_p": 0.5}
        decision = self.svc.resolve_execution_params(conn)
        assert decision.resolved_options == {"temperature": 0.2}
        assert conn["frozen_params"] == {"temperature": 0.2, "top_p": 0.5}

    def test_empty_adapter_options(self):
        assert self.svc.resolve_execution_params(_remote_conn(adapter_options={})).resolved_options == {}

    @pytest.mark.parametrize("empty", [None, {}])
    def test_missing_adapter_options(self, empty):
        assert self.svc.resolve_execution_params(_remote_conn(adapter_options=empty)).resolved_options == {}

    def test_resolved_options_are_copies_not_aliases(self):
        conn = _remote_conn(adapter_options={"temperature": 0.2})
        decision = self.svc.resolve_execution_params(conn)
        decision.resolved_options["temperature"] = 1.0
        assert conn["adapter_options"] == {"temperature": 0.2}

    def test_input_options_not_mutated(self):
        conn = _remote_conn(adapter_options={"temperature": 0.2, "response_format": {"type": "json_object"}})
        self.svc.resolve_execution_params(conn)
        assert conn["adapter_options"] == {"temperature": 0.2, "response_format": {"type": "json_object"}}

    def test_repeated_resolve_is_idempotent(self):
        conn = _remote_conn(adapter_options={"temperature": 0.2, "seed": 1})
        first = self.svc.resolve_execution_params(conn).resolved_options
        second = self.svc.resolve_execution_params(conn).resolved_options
        assert first == second == {"temperature": 0.2, "seed": 1}


class TestNoDeadCapabilityFilter:
    """R2-02 回归锁：不得再出现「永不消费」的生成参数剔除集合。"""

    def test_no_prunable_option_key_set(self):
        assert not hasattr(model_compatibility, "_PRUNABLE_OPTION_KEYS")

    def test_capability_pruning_helpers_removed(self):
        """能力剔除入口已移除：不得以任何形态复活「只剔除 adapter_options」的死过滤。"""
        assert not hasattr(ModelCompatibilityService, "_drop_unsupported_options")
        assert not hasattr(ModelCompatibilityService, "_supported_openai_params")
        assert not hasattr(model_compatibility, "_loaded_litellm")
