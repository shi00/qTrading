"""F-01 回归：组合根 ``_LiteLLMChatAdapter.invoke`` 透传 ``on_chunk``（P1-4 统一链流式）。

缺陷背景：``ScenarioExecutor._legacy_invoke`` 经 ``inspect.signature`` 判定适配器是否
声明 ``on_chunk``（``_accepts_on_chunk``）；生产组合根
``app.bootstrap._LiteLLMChatAdapter.invoke`` 曾漏该形参，使单股分析流式在真实运行态
被静默降级为非流式（零告警）。本文件锁定组合根签名契约与透传行为。
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bootstrap import _LiteLLMChatAdapter
from core.model_management_types import AdapterResponse
from services.ai_service.litellm_client import LiteLLMChatAdapter
from services.ai_service.scenario_executor import _accepts_on_chunk

pytestmark = pytest.mark.unit


def _chunk_callback(text: str, is_reasoning: bool) -> None:  # pragma: no cover - 仅身份透传
    pass


def _response() -> AdapterResponse:
    return AdapterResponse(content="ok", usage=None, actual_model="glm-4-air", metadata={})


class TestCompositionRootSignature:
    """组合根 ``invoke`` 必须被 ``_accepts_on_chunk`` 判定为支持流式。"""

    def test_scenario_executor_detects_on_chunk_on_composition_root(self) -> None:
        # 根因回归：判定为 True 才不会被 _legacy_invoke 静默降级为非流式。
        assert _accepts_on_chunk(_LiteLLMChatAdapter().invoke) is True

    def test_underlying_adapter_declares_on_chunk(self) -> None:
        # 组合根无条件透传 on_chunk 的前提：底层适配器仍声明该形参（底层漂移即 fail-loud）。
        assert _accepts_on_chunk(LiteLLMChatAdapter.invoke) is True

    def test_on_chunk_is_keyword_only_with_none_default(self) -> None:
        parameter = inspect.signature(_LiteLLMChatAdapter.invoke).parameters["on_chunk"]
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
        assert parameter.default is None


class TestOnChunkPassThrough:
    """``on_chunk`` 原样到达底层 ``LiteLLMChatAdapter.invoke``（不经真实 AIService/keyring）。"""

    @pytest.mark.asyncio
    async def test_on_chunk_reaches_underlying_adapter_by_identity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        expected = _response()
        fake = SimpleNamespace(invoke=AsyncMock(return_value=expected))
        monkeypatch.setattr(_LiteLLMChatAdapter, "_adapter", lambda _self: fake)

        request = MagicMock()
        connection = MagicMock()
        context = MagicMock()

        result = await _LiteLLMChatAdapter().invoke(request, connection, 1_000.0, context, on_chunk=_chunk_callback)

        assert result is expected
        fake.invoke.assert_awaited_once_with(request, connection, 1_000.0, context, on_chunk=_chunk_callback)

    @pytest.mark.asyncio
    async def test_missing_on_chunk_forwards_none_without_conditional_drop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        expected = _response()
        fake = SimpleNamespace(invoke=AsyncMock(return_value=expected))
        monkeypatch.setattr(_LiteLLMChatAdapter, "_adapter", lambda _self: fake)

        request = MagicMock()
        connection = MagicMock()
        context = MagicMock()

        result = await _LiteLLMChatAdapter().invoke(request, connection, 1_000.0, context)

        assert result is expected
        # 调用形态与底层签名一致（显式 on_chunk=None），不做条件性丢弃。
        fake.invoke.assert_awaited_once_with(request, connection, 1_000.0, context, on_chunk=None)
