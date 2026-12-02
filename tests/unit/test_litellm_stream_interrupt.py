"""D6-11（R21）回归：推理草稿不得顶替正文，断流不得静默伪装成功。

覆盖两条旧链流式消费路径：
- ``_chat_completion_litellm``（单连接直连流）
- ``_consume_router_stream``（Router failover 流，经 ``_chat_completion_with_failover`` 暴露）

契约：
1. 仅有 ``reasoning_content`` 而未产出正文时，``content`` 保持空（不得把推理
   草稿顶替为回答正文被下游 JSON 解析为正式评分）；
2. 流中途断连必须如实向上抛出失败（费用保持未知），不得返回截断的半截结果。
"""

from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from services.ai_service import AIService, AIServiceUnavailableError
from services.ai_service.litellm_client import LiteLLMClient

pytestmark = pytest.mark.unit

_FAILOVER_CONFIG = {"primary": "deepseek/deepseek-v4-flash", "fallbacks": ["qwen/qwen-max"]}


def _make_cloud_service() -> AIService:
    """构造云端可用状态的 AIService（单例由 conftest 自动重置隔离）。"""
    with patch("services.ai_service.ConfigHandler") as mock_ch:
        mock_ch.get_llm_config.return_value = {
            "api_key": "test-key",
            "provider": "deepseek",
            "base_url": "http://api.test.com",
            "model": "deepseek-v4-flash",
        }
        mock_ch.get_setting.return_value = False
        mock_ch.get_ai_max_concurrent_analysis.return_value = 5
        mock_ch.get_failover_config.return_value = dict(_FAILOVER_CONFIG)
        service = AIService()
    service._is_cloud_configured = True
    service._litellm_config = {
        "provider": "deepseek",
        "model": "deepseek-v4-flash",
        "api_key": "test-key",
        "base_url": "http://api.test.com",
    }
    return service


@contextmanager
def _router_env(service: AIService, router: Any):
    """为 Router failover 流测试搭建门控链放行 + 假 Router 环境。"""
    egress = AsyncMock()
    with ExitStack() as stack:
        stack.enter_context(patch("utils.config_handler.ConfigHandler.is_ai_local_only_mode", return_value=False))
        stack.enter_context(
            patch("utils.config_handler.ConfigHandler.get_failover_config", return_value=dict(_FAILOVER_CONFIG))
        )
        stack.enter_context(patch("services.ai_service._ensure_litellm_loaded", return_value=True))
        stack.enter_context(patch("services.ai_service._ensure_router_loaded", return_value=True))
        stack.enter_context(patch("services.ai_service._litellm_router", router))
        stack.enter_context(patch.object(LiteLLMClient, "_record_cloud_egress", egress))
        yield egress


def _router_chunk(content=None, reasoning=None, usage=None, model=None):
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content=content, reasoning_content=reasoning))],
        usage=usage,
        model=model,
    )


class TestChatCompletionLitellmStreamR21:
    """单连接直连流：仅 reasoning 不顶替正文 / 断流如实失败。"""

    @pytest.mark.asyncio
    async def test_reasoning_only_keeps_content_empty(self):
        service = _make_cloud_service()

        async def stream(**kwargs):
            delta = MagicMock(content=None, reasoning_content="deep thought")
            yield MagicMock(choices=[MagicMock(delta=delta)], usage=None)

        with (
            patch("services.ai_service.acompletion", return_value=stream()),
            patch("services.ai_service._check_reasoning_support", return_value=True),
            patch("utils.proxy_manager.ProxyManager.litellm_env_context"),
        ):
            result = await service._chat_completion_litellm(
                messages=[{"role": "user", "content": "hello"}],
                on_chunk=MagicMock(),
            )

        assert result["content"] == ""
        assert result["reasoning_content"] == "deep thought"

    @pytest.mark.asyncio
    async def test_stream_interrupt_raises_not_fake_success(self):
        service = _make_cloud_service()
        received: list[str] = []

        async def stream(**kwargs):
            # > 50 字符：断流前已经 on_chunk 公开（缓冲 flush）
            yield MagicMock(choices=[MagicMock(delta=MagicMock(content="Hello " * 20))])
            raise httpx.ReadTimeout("connection lost")

        with (
            patch("services.ai_service.acompletion", return_value=stream()),
            patch("services.ai_service._check_reasoning_support", return_value=False),
            patch("utils.proxy_manager.ProxyManager.litellm_env_context"),
        ):
            with pytest.raises(httpx.ReadTimeout) as exc_info:
                await service._chat_completion_litellm(
                    messages=[{"role": "user", "content": "hello"}],
                    on_chunk=lambda text, is_reasoning: received.append(text),
                )

        assert "connection lost" in str(exc_info.value)
        # 已公开分片保持公开，但调用以失败结束，不返回伪造成功的半截结果
        assert received


class TestRouterStreamR21:
    """Router failover 流：仅 reasoning 不顶替正文 / 断流如实失败。"""

    @pytest.mark.asyncio
    async def test_reasoning_only_keeps_content_empty(self):
        service = _make_cloud_service()
        router = MagicMock()

        async def stream():
            yield _router_chunk(content=None, reasoning="only reasoning text")

        router.acompletion = AsyncMock(return_value=stream())
        with _router_env(service, router):
            result = await service._chat_completion_with_failover(
                messages=[{"role": "user", "content": "test"}],
                on_chunk=lambda text, is_reasoning: None,
                json_mode=False,
            )

        assert result["content"] == ""
        assert result["reasoning_content"] == "only reasoning text"

    @pytest.mark.asyncio
    async def test_stream_interrupt_raises_not_fake_success(self):
        service = _make_cloud_service()
        router = MagicMock()

        async def stream():
            yield _router_chunk(content="partial", model="qwen/qwen-max")
            raise httpx.ReadTimeout("stream cut")

        router.acompletion = AsyncMock(return_value=stream())
        with _router_env(service, router):
            with pytest.raises(AIServiceUnavailableError) as exc_info:
                await service._chat_completion_with_failover(
                    messages=[{"role": "user", "content": "test"}],
                    on_chunk=lambda text, is_reasoning: None,
                    json_mode=False,
                )
        # 断流收敛为统一失败信号（真失败，而非返回截断的半截结果）
        assert "All LLM providers failed" in str(exc_info.value)
