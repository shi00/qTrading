"""模型执行参数兼容性服务（S3，模型统一.md §6.2，MM-06；P2-3）。

职责：把快照中的连接定义解析为适配器可安全执行的参数——
- 本地 GGUF：``max_length`` clamp 至 ``n_ctx - 8``（防 llama 上下文越界）；
  ``timeout`` 下限 clamp 至 1.0s；``n_ctx`` 缺失或不足（<= 8）判不兼容；
- 远程 litellm：参数原样透传；当 litellm 已加载且模型能力可判定时，按
  ``litellm.get_supported_openai_params`` 剔除连接上配置了、但该模型不支持的
  生成参数（首次出站前防呆，减少 400 试错）。未知模型 / 自定义部署 / 无法判定
  一律保持原样透传，不伪造能力（R21 邻域语义）。

唯一外部依赖是「已加载的 litellm 模块」：本模块不在事件循环内触发
``import litellm``（R16），调用方也不依赖其返回值改变兼容结论。
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# llama 推理保留 token（BOS/系统开销）；max_length 上限 = n_ctx - 保留值
_CONTEXT_RESERVE_TOKENS = 8
# 适配器超时下限（秒）：低于该值视为配置错误，clamp 而非拒绝
_MIN_TIMEOUT_S = 1.0

_LOCAL_ADAPTER_KINDS = ("gguf_chat", "gguf_sentiment")
_REMOTE_ADAPTER_KIND = "litellm_chat"

# 部署制供应商：model 为用户自定义部署名，litellm 无法据名判定能力，
# 一律按「未知」透传，避免误删真实支持的参数。
_DEPLOYMENT_STYLE_PROVIDERS = frozenset({"azure", "custom"})

# 可剔除的生成参数白名单：仅这些 OpenAI 聊天请求参数在「能力可判定且不支持」时
# 移除。传输/运行时键（timeout / api_version / api_base / api_key / headers）与
# 项目自有键（enable_prompt_cache_key 等）永不剔除——它们不是模型能力项；
# max_tokens / max_completion_tokens 涉及输出预算与记账语义，也不在剔除范围。
_PRUNABLE_OPTION_KEYS = frozenset(
    {
        "temperature",
        "top_p",
        "n",
        "stop",
        "presence_penalty",
        "frequency_penalty",
        "logit_bias",
        "logprobs",
        "top_logprobs",
        "seed",
        "response_format",
        "parallel_tool_calls",
        "reasoning_effort",
        "thinking",
        "modalities",
        "prediction",
        "service_tier",
    }
)


def _loaded_litellm() -> Any | None:
    """返回已加载且可用的 litellm 模块；未加载时返回 None（不触发 import）。"""
    module = sys.modules.get("litellm")
    if module is not None and callable(getattr(module, "get_supported_openai_params", None)):
        return module
    return None


def _catalog_model_id(provider: str, model: str) -> str:
    """把（provider, model）归一为 litellm 官方目录键（与计价/分词查询键同源）。"""
    from utils.llm_providers import resolve_catalog_model_id

    if "/" in model:
        return resolve_catalog_model_id(model)
    if provider:
        return resolve_catalog_model_id(provider, model)
    return resolve_catalog_model_id(model)


@dataclass(frozen=True, slots=True)
class CompatibilityDecision:
    """兼容性判定：缺失/不足不伪装为可用（R21 邻域语义）。"""

    compatible: bool
    reason: str | None
    resolved_options: dict[str, Any]


class ModelCompatibilityService:
    """连接参数兼容性解析（DI 注入 ScenarioExecutor）。

    能力查询结果按 litellm 目录键缓存在实例内；litellm 未加载时不缓存，
    以便加载完成后重算。
    """

    def __init__(self, litellm_getter: Callable[[], Any | None] | None = None) -> None:
        self._litellm_getter = litellm_getter or _loaded_litellm
        self._supported_params_cache: dict[str, frozenset[str] | None] = {}

    def resolve_execution_params(self, connection: dict[str, Any]) -> CompatibilityDecision:
        """按 adapter_kind 解析执行参数；本地 GGUF 做 clamp，远程按能力剔除。"""
        adapter_kind = str(connection.get("adapter_kind", ""))
        raw_options = dict(connection.get("adapter_options") or {})

        if adapter_kind in _LOCAL_ADAPTER_KINDS:
            return self._resolve_local(raw_options)
        if adapter_kind == _REMOTE_ADAPTER_KIND:
            self._drop_unsupported_options(connection, raw_options)
        return CompatibilityDecision(compatible=True, reason=None, resolved_options=raw_options)

    @staticmethod
    def _resolve_local(raw_options: dict[str, Any]) -> CompatibilityDecision:
        n_ctx = raw_options.get("n_ctx")
        if not isinstance(n_ctx, int) or n_ctx <= _CONTEXT_RESERVE_TOKENS:
            return CompatibilityDecision(
                compatible=False,
                reason=f"n_ctx 缺失或不足（{n_ctx!r}），无法安全执行本地推理",
                resolved_options={},
            )

        max_length = raw_options.get("max_length")
        if isinstance(max_length, int):
            raw_options["max_length"] = min(max_length, n_ctx - _CONTEXT_RESERVE_TOKENS)

        timeout = raw_options.get("timeout")
        if isinstance(timeout, (int, float)) and timeout < _MIN_TIMEOUT_S:
            raw_options["timeout"] = _MIN_TIMEOUT_S

        return CompatibilityDecision(compatible=True, reason=None, resolved_options=raw_options)

    def _drop_unsupported_options(self, connection: dict[str, Any], raw_options: dict[str, Any]) -> None:
        """就地剔除能力可判定且模型不支持的生成参数；未知一律保持原样。"""
        if not raw_options or not any(key in _PRUNABLE_OPTION_KEYS for key in raw_options):
            return
        model = connection.get("model")
        if not isinstance(model, str) or not model.strip():
            return
        provider = connection.get("provider")
        provider_id = provider.strip() if isinstance(provider, str) else ""
        if provider_id in _DEPLOYMENT_STYLE_PROVIDERS:
            return

        supported = self._supported_openai_params(provider_id, model.strip())
        if supported is None:
            return
        dropped = [key for key in raw_options if key in _PRUNABLE_OPTION_KEYS and key not in supported]
        for key in dropped:
            raw_options.pop(key, None)
        if dropped:
            logger.debug(
                "[ModelCompatibility] dropped unsupported options %s for model %s",
                sorted(dropped),
                model,
            )

    def _supported_openai_params(self, provider: str, model: str) -> frozenset[str] | None:
        """返回模型支持的 OpenAI 参数集合；未加载/未映射/异常返回 None。"""
        catalog_model = _catalog_model_id(provider, model)
        if not catalog_model:
            return None
        if catalog_model in self._supported_params_cache:
            return self._supported_params_cache[catalog_model]

        module = self._litellm_getter()
        if module is None:
            # 未加载不缓存：后台预热完成后同一实例可重算。
            return None
        try:
            result = module.get_supported_openai_params(model=catalog_model)
        except Exception as exc:
            # 能力查询失败仅降级为透传，不阻断出站；异常不缓存，后续可重试恢复。
            logger.debug("[ModelCompatibility] get_supported_openai_params failed for %s: %s", catalog_model, exc)
            return None
        if not isinstance(result, (list, tuple)):
            # None（未映射）或意外形态：保持未知，不伪造支持。
            self._supported_params_cache[catalog_model] = None
            return None
        supported = frozenset(item for item in result if isinstance(item, str))
        self._supported_params_cache[catalog_model] = supported
        return supported
