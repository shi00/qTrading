"""D6-12: Router model_list 透传 Azure api_version，且 fallback 独立解析自身配置。

覆盖两类缺陷：
1. primary/fallback 的 litellm_params 必须完整拷贝已解析的 api_version；
2. 跨供应商 Azure fallback 必须用自身 provider 配置解析独立 endpoint/api_version，
   不得套用 primary_config 后假装成 fallback 供应商；缺 api_version 视为配置错误。
"""

import pytest

from core.errors import AIConfigError
from services.ai_service.litellm_client import LiteLLMClient, build_router_model_list

pytestmark = pytest.mark.unit


def _azure_primary_config(api_version: str = "2024-02-01", resource: str = "primary-resource") -> dict:
    return {
        "provider": "azure",
        "model": "deploy-primary",
        "api_key": "sk-azure-primary",
        "azure_resource_name": resource,
        "api_version": api_version,
        "base_url": "",
    }


def _deepseek_primary_config() -> dict:
    return {
        "provider": "deepseek",
        "model": "deepseek-v4-flash",
        "api_key": "sk-primary-key",
        "base_url": "https://api.deepseek.com",
    }


class TestPrimaryApiVersionPassthrough:
    """primary 连接已解析的 api_version 必须原样进入 Router litellm_params。"""

    def test_primary_azure_api_version_copied(self):
        failover = {
            "primary": "azure/deploy-primary",
            "fallbacks": [],
            "primary_config": _azure_primary_config(api_version="2024-02-01"),
        }
        model_list, excluded = build_router_model_list(failover)

        assert excluded == []
        assert len(model_list) == 1
        params = model_list[0]["litellm_params"]
        assert params["model"] == "azure/deploy-primary"
        assert params["api_version"] == "2024-02-01"
        assert params["api_base"] == "https://primary-resource.openai.azure.com"

    def test_non_azure_primary_has_no_api_version_key(self):
        failover = {
            "primary": "deepseek/deepseek-v4-flash",
            "fallbacks": [],
            "primary_config": _deepseek_primary_config(),
        }
        model_list, _ = build_router_model_list(failover)

        assert "api_version" not in model_list[0]["litellm_params"]


class TestAzureFallbackIndependentConfig:
    """fallback 必须按自身 provider 配置独立解析 endpoint/凭据/api_version。"""

    def test_cross_provider_azure_fallback_uses_own_endpoint_and_version(self):
        failover = {
            "primary": "deepseek/deepseek-v4-flash",
            "fallbacks": ["azure/deploy-backup"],
            "primary_config": _deepseek_primary_config(),
        }
        creds = {
            "azure": {
                "api_key": "sk-azure-backup",
                "base_url": "https://backup-resource.openai.azure.com",
                "api_version": "2024-06-01",
            }
        }

        model_list, excluded = build_router_model_list(failover, failover_credentials=creds)

        assert excluded == []
        fb = model_list[1]["litellm_params"]
        # 独立凭据/终点，绝不复用 primary 的 key/base_url
        assert fb["api_key"] == "sk-azure-backup"
        assert fb["api_base"] == "https://backup-resource.openai.azure.com"
        assert fb["api_key"] != _deepseek_primary_config()["api_key"]
        # 独立 api_version 原样透传（旧实现被静默丢弃）
        assert fb["api_version"] == "2024-06-01"

    def test_azure_fallback_uses_resource_name_to_build_endpoint(self):
        failover = {
            "primary": "deepseek/deepseek-v4-flash",
            "fallbacks": ["azure/deploy-backup"],
            "primary_config": _deepseek_primary_config(),
        }
        creds = {
            "azure": {
                "api_key": "sk-azure-backup",
                "azure_resource_name": "backup-resource",
                "api_version": "2024-06-01",
            }
        }

        model_list, _ = build_router_model_list(failover, failover_credentials=creds)

        assert model_list[1]["litellm_params"]["api_base"] == "https://backup-resource.openai.azure.com"

    def test_missing_api_version_azure_fallback_excluded(self):
        failover = {
            "primary": "deepseek/deepseek-v4-flash",
            "fallbacks": ["azure/deploy-backup"],
            "primary_config": _deepseek_primary_config(),
        }
        # Azure 候选缺 api_version：配置错误，排除该项；不静默缺省、不连坐 primary
        creds = {"azure": {"api_key": "sk-azure-backup", "base_url": "https://x.openai.azure.com"}}

        model_list, excluded = build_router_model_list(failover, failover_credentials=creds)

        assert [m["model_name"] for m in model_list] == ["deepseek/deepseek-v4-flash"]
        assert excluded == ["azure/deploy-backup"]

    def test_same_provider_azure_fallback_keeps_resolved_version(self):
        failover = {
            "primary": "azure/deploy-primary",
            "fallbacks": ["azure/deploy-second"],
            "primary_config": _azure_primary_config(api_version="2025-01-01"),
        }

        model_list, excluded = build_router_model_list(failover)

        assert excluded == []
        fb = model_list[1]["litellm_params"]
        assert fb["model"] == "azure/deploy-second"
        assert fb["api_version"] == "2025-01-01"


class TestBuildLitellmParamsAzureOverride:
    """_build_litellm_params 对 Azure override 的独立解析与缺失即失败。"""

    def test_cross_provider_azure_override_resolves_own_endpoint(self):
        messages = [{"role": "user", "content": "test"}]
        creds = {
            "azure": {
                "api_key": "sk-azure",
                "base_url": "https://azure.openai.azure.com",
                "api_version": "2024-06-01",
            }
        }

        params = LiteLLMClient._build_litellm_params(
            _deepseek_primary_config(),
            messages,
            model_override="azure/deploy-backup",
            failover_credentials=creds,
        )

        assert params["model"] == "azure/deploy-backup"
        assert params["api_key"] == "sk-azure"
        assert params["api_base"] == "https://azure.openai.azure.com"
        assert params["api_version"] == "2024-06-01"

    def test_cross_provider_azure_override_missing_version_raises(self):
        messages = [{"role": "user", "content": "test"}]
        creds = {"azure": {"api_key": "sk-azure", "base_url": "https://azure.openai.azure.com"}}

        with pytest.raises(AIConfigError) as exc_info:
            LiteLLMClient._build_litellm_params(
                _deepseek_primary_config(),
                messages,
                model_override="azure/deploy-backup",
                failover_credentials=creds,
            )

        assert exc_info.value.to_error_info()["message_key"] == "ai_failover_missing_api_version"
