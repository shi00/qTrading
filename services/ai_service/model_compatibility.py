"""模型执行参数兼容性服务（S3，模型统一.md §6.2，MM-06）。

职责：把快照中的连接定义解析为适配器可安全执行的参数——
- 本地 GGUF：``max_length`` clamp 至 ``n_ctx - 8``（防 llama 上下文越界）；
  ``timeout`` 下限 clamp 至 1.0s；``n_ctx`` 缺失或不足（<= 8）判不兼容；
- 远程 litellm：参数原样透传（不做能力剔除，理由见下）。

**为何不做「按 litellm 能力表剔除 adapter_options」**（R2-02）：

1. ``adapter_options`` 不是生成参数入口。``litellm_client`` 从它只读取
   ``timeout`` / ``api_version`` / ``enable_prompt_cache_key`` 三个非能力项；
   真正出站的生成参数分别来自 ``InferenceRequest.payload``（temperature /
   max_tokens / response_format）、``ChatTurnRequest.frozen_params`` /
   ``thinking_policy`` 与 Executor 生成的 ``response_format`` 契约。在此处剔除
   对真实请求零影响（生产链路空转）。
2. 能力表是 litellm 目录的静态投影，与端点实际能力不等价，剔除即误删真实
   能力（锁定版实测：``zai/glm-4.5`` 仅列 10 项，缺 ``seed`` /
   ``parallel_tool_calls`` 等，而 Zhipu 兼容端点实际可用）。
3. 未知模型没有「不支持」语义：``get_supported_openai_params`` 对未映射模型
   返回 32 项 OpenAI 默认列表而非 ``None``（实测 ``openai/nonexistent-xyz``），
   按列表剔除等于把「未知」当成「支持」；``get_model_info`` 虽能判定已知性
   （未映射抛 ``ModelNotMappedError``），但既然不做剔除，该判定没有消费者。
4. 显式参数被供应商拒绝必须诚实暴露（``drop_params=False`` + 422 严格守卫），
   不得静默丢参；此约束对连接级显式配置同样成立。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# llama 推理保留 token（BOS/系统开销）；max_length 上限 = n_ctx - 保留值
_CONTEXT_RESERVE_TOKENS = 8
# 适配器超时下限（秒）：低于该值视为配置错误，clamp 而非拒绝
_MIN_TIMEOUT_S = 1.0

_LOCAL_ADAPTER_KINDS = ("gguf_chat", "gguf_sentiment")


@dataclass(frozen=True, slots=True)
class CompatibilityDecision:
    """兼容性判定：缺失/不足不伪装为可用（R21 邻域语义）。"""

    compatible: bool
    reason: str | None
    resolved_options: dict[str, Any]


class ModelCompatibilityService:
    """连接参数兼容性解析（DI 注入 ScenarioExecutor；无状态，可安全共享）。"""

    def resolve_execution_params(self, connection: dict[str, Any]) -> CompatibilityDecision:
        """按 adapter_kind 解析执行参数：本地 GGUF 做 clamp，远程原样透传。"""
        adapter_kind = str(connection.get("adapter_kind", ""))
        raw_options = dict(connection.get("adapter_options") or {})

        if adapter_kind in _LOCAL_ADAPTER_KINDS:
            return self._resolve_local(raw_options)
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
