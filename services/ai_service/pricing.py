"""LLM 云端调用货币成本估算（AI-01 litellm 化）。

对 token 计量（``token_budget.py``）补一层价格映射，把「调用次数 / token 数」
换算成「货币成本」。设计约定：**未知模型返回 None 而非强猜** —— 不猜价格，由 UI 显示
「成本未知」，符合 R21「缺失值伪装」红线（不把「不可计量」伪装成「零成本」）。

价格基准（AI-01 全 litellm 化，用户拍板 2026-09-20）：
- 全部成本估算依托 ``litellm.cost_per_token``，删除自维护 ``MODEL_PRICING`` 手写价格表
  与手写公式，不造轮子。
- 币种：litellm 内置价格表为美元，本模块统一乘 ``_USD_TO_CNY_RATE`` 汇率换算为人民币（元）
  展示，符合国内用户直觉。
- 模型 id 统一对齐 litellm 官方 key：官方 key 在 litellm 价格表天然有价，无需注册私有价；
  用户可见模型清单也以 litellm 官方目录为权威源（见 ``utils/llm_providers`` 3.1c）。
- 免费模型：litellm 对已定价免费模型返回 ``(0.0, 0.0)``（非抛异常），本模块返回 ``0.0`` 而非
  ``None``，由上层用 ``cost is not None`` 区分「计量为 0（免费）」与「不可计量（None）」。
- 不可计价模型（不在 litellm 价格表）：``cost_per_token`` 抛异常 → 本模块返回 ``None``，
  由上层按「不可计价」计数。

litellm 为惰性加载（避免 UI 主循环 import 阻塞，与 ``litellm_client`` 一致）：本模块内
``import litellm`` 均在函数体内执行，不做模块顶层 import。
"""

from __future__ import annotations

import logging
import math
from datetime import date
from typing import Any

from utils.litellm_readiness import litellm_unavailable_in_event_loop

logger = logging.getLogger(__name__)

# 价格变动时更新此日期，便于审计价格时效性。
PRICING_UPDATED = date(2026, 9, 14)

# 汇率默认值：litellm 内置价格表为美元，换算为人民币展示。
# 估算汇率，不实时拉取（review-pr1073 M3：升为可配置项，设置页可覆盖并标注"估算汇率"）。
_USD_TO_CNY_RATE = 7.2  # NOTE(lazy): 估算汇率默认值，不实时拉取. ceiling: 无（用户可经设置页 ai_usd_to_cny_rate 覆盖）. upgrade: 引入实时汇率时删除默认常量

# 设置页可配置的汇率 key（ConfigHandler 通用设置域，与 ai_cost_limit_cny 同款动态 key）。
_USD_TO_CNY_RATE_KEY = "ai_usd_to_cny_rate"


def get_usd_to_cny_rate() -> float:
    """读取换算汇率：设置页配置优先，缺省/非法回退默认 7.2（正数才采纳）。"""
    try:
        from utils.config_handler import ConfigHandler  # lazy-import: services 可依赖 utils

        rate = ConfigHandler.get_setting(_USD_TO_CNY_RATE_KEY)
        # D06-11：bool 是 int 子类（True > 0 会产出错误汇率 1.0），非有限值（inf/nan）
        # 会透传为 inf 成本；二者均视为非法配置，回退默认汇率。
        if not isinstance(rate, bool) and isinstance(rate, (int, float)) and math.isfinite(rate) and rate > 0:
            return float(rate)
    except Exception as e:
        # 配置读取/校验失败回退默认汇率（降级不阻断成本估算）；日志记录异常类型（R2 AST
        # 扫描要求 except 非空——此处捕获的是同步配置 IO 的通用异常，非 CancelledError 路径）。
        logger.debug("[pricing] fallback to default usd rate, exception_type=%s", type(e).__name__)
    return _USD_TO_CNY_RATE


def _in_event_loop_thread_without_litellm() -> bool:
    """是否处于运行中的事件循环线程且 ``litellm.cost_per_token`` 尚未就绪（P0-6）。

    就绪判据统一由 ``utils.litellm_readiness`` 提供（含 ``__spec__._initializing``
    半初始化防护，R2-08）；返回 True 时直接返回「不可计价」（``None``，R21 不伪装为
    零成本），真正的加载由异步云出口经线程池完成。
    """
    return litellm_unavailable_in_event_loop("cost_per_token")


def _pricing_model_id(effective_model: str, provider: str | None) -> str:
    """计价目录键：显式前缀优先，裸模型名借连接 provider 上下文补全（F-02）。

    - ``effective_model`` 自带 ``/``（如 ``deepseek/deepseek-chat``）：尊重其显式
      前缀，仅做品牌/目录键归一（``openai/qwen-max`` → ``dashscope/qwen-max``）；
    - 裸模型名（如 DeepSeek 官方 API 返回的 ``deepseek-chat``）+ 已知项目
      ``provider``：借 provider 补全（``deepseek-chat`` + ``deepseek`` →
      ``deepseek/deepseek-chat``、``qwen-plus`` + ``qwen`` → ``dashscope/qwen-plus``）；
    - ``custom`` / ``azure`` 无 litellm 目录（自由文本 / 部署制）：不拼 provider
      前缀，按裸模型名/品牌归一，避免造出 ``custom/gpt-4o`` 这类不可计价键。
    """
    from utils.llm_providers import LLM_PROVIDERS, resolve_catalog_model_id

    model = (effective_model or "").strip()
    if not model:
        return ""
    if provider and "/" not in model:
        conf = LLM_PROVIDERS.get(provider)
        if conf is not None and not conf.get("custom") and not conf.get("azure_config"):
            return resolve_catalog_model_id(provider, model)
    return resolve_catalog_model_id(model)


def estimate_cost_usd(
    effective_model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    provider: str | None = None,
) -> float | None:
    """估算一次 LLM 调用的美元成本（不乘汇率，供 SDK ``UsageLimits`` 熔断）。

    X-1：pydantic-ai ``fill_response_cost`` 用 genai-prices 按 ``model_name`` 查价，
    项目的运行前缀模型名（如 ``deepseek/deepseek-chat``）不在其目录 → cost 恒
    ``None``，``UsageLimits(cost_limit=...)`` 只告警不熔断。此处用 litellm 价格表
    （AI-01 唯一计价源）直接给出美元成本，由桥层回填 ``usage.cost``。

    缓存口径：``input_tokens`` 为供应商口径的总 prompt（含缓存段），**原样**作为
    ``prompt_tokens`` 透传（litellm 的 ``Usage`` 约定 prompt 已含缓存段，未缓存段
    由 ``cache_read/creation`` 明细自行扣减）；缓存读写经显式参数按折扣计价。
    若这里传入 ``input_tokens - cache_read - cache_write``，litellm 会再次从已扣减
    的值里减缓存段（clamp 0），导致未缓存输入段整段漏计（OpenAI 口径下约 1/3 少计，
    Anthropic 口径少计未缓存文本段）。

    ``provider`` 为命中连接的 provider 上下文（F-02，可选）：显式带 ``/`` 的模型名
    优先尊重其自身前缀，裸模型名（DeepSeek 官方 API 返回的 ``deepseek-chat``）借
    provider 补全目录键，避免 ``cost_per_token`` 对裸名抛 ``BadRequestError`` 而使
    成本恒 ``None``（X-1 成本熔断静默失效）。

    Returns:
        美元成本。不可计价（未入表 / litellm 未加载）/ 负数值 / 缓存 token 超过
        总 prompt 时返回 None（成本未知，不伪装零成本，R21）；免费模型返回 0.0。
    """
    if input_tokens < 0 or output_tokens < 0:
        return None
    if cache_read_tokens < 0 or cache_write_tokens < 0:
        return None
    if cache_read_tokens + cache_write_tokens > input_tokens:
        return None
    if _in_event_loop_thread_without_litellm():
        return None

    # P0-3 / F-02：与 estimate_cost 同口径回溯 litellm 官方目录键；裸模型名经
    # provider 上下文补全（deepseek-chat + deepseek → deepseek/deepseek-chat）。
    effective_model = _pricing_model_id(effective_model, provider)

    try:
        import litellm  # type: ignore[import-untyped]  # 惰性加载，避免 UI 主循环 import 阻塞（R16）

        kwargs: dict[str, int] = {}
        if cache_read_tokens:
            kwargs["cache_read_input_tokens"] = cache_read_tokens
        if cache_write_tokens:
            kwargs["cache_creation_input_tokens"] = cache_write_tokens
        in_usd, out_usd = litellm.cost_per_token(
            effective_model,
            prompt_tokens=input_tokens,
            completion_tokens=output_tokens,
            **kwargs,
        )
    except Exception as e:
        # 模型不在 litellm 价格表 / litellm 不可用 → 成本未知（R21 不伪装为零）。
        logger.debug(
            "[pricing] estimate_cost_usd unpriced model=%s exception_type=%s",
            effective_model,
            type(e).__name__,
        )
        return None

    cost = in_usd + out_usd
    if not math.isfinite(cost) or cost < 0:
        return None
    return cost


def estimate_cost(
    effective_model: str,
    input_tokens: int,
    output_tokens: int,
    usage_object: Any | None = None,
    *,
    provider: str | None = None,
) -> float | None:
    """估算一次 LLM 调用的货币成本（元），全量依托 litellm 计价。

    模型 id 需为 litellm 官方 key（可为 ``"provider/model"`` 亦可为裸 model id，
    ``litellm.cost_per_token`` 原生支持 provider 前缀逐级剥匹配）。

    Args:
        effective_model: 生效模型标识，即 litellm 官方 key（如 ``"deepseek/deepseek-chat"``）。
        input_tokens: prompt 侧 token 数。
        output_tokens: completion 侧 token 数。
        usage_object: 原始 LiteLLM ``Usage`` 对象（可选，P1-1）。传入后
            ``cost_per_token`` 从中提取缓存读/写 token 并应用缓存折扣价；不得改为
            直接传 ``cache_read_input_tokens`` kwarg——Anthropic 风格载荷会触发
            ``cost_calculator`` 的二次累加（C-4）。``input_tokens`` 仍须为调用方
            已归一的 prompt 侧总量（Anthropic 风格由 litellm 内部加回缓存段）。
        provider: 命中连接的 provider 上下文（F-02，可选）。裸模型名（DeepSeek
            官方 API 返回的 ``deepseek-chat`` 等）借此补全目录键；显式带 ``/`` 的
            模型名优先尊重其自身前缀。

    Returns:
        估算成本（元）。模型不在 litellm 价格表（cost_per_token 抛异常）、token 数为负，
        或换算后成本为非有限/负值时返回 None（不猜价格，成本未知）；免费模型返回 0.0
        （非 None，属已计价）。返回值恒为 ``float``（不可改 Decimal：上层以
        ``isinstance(cost, (int, float))`` 区分已计价/不可计价），精度保留 6 位小数
        （D06-11：4 位小数会把 0.0001 元级的单次调用归零）——不足 1 分的余数由调用方
        按「元」累加后经 ``AIUsageTracker.add_cost_cny`` 跨次进位落账。

    Raises:
        无。纯函数，非 None 返回时调用方可直接使用。
    """
    if input_tokens < 0 or output_tokens < 0:
        return None
    if _in_event_loop_thread_without_litellm():
        return None

    # AI-01 §3.1c-review #1 / P0-3 / F-02：计价键回溯。effective_model 形如
    # ``<provider>/<model>``（provider 为项目 provider_id 或运行前缀），但对 qwen 等
    # provider，litellm ``cost_per_token`` 不认 ``qwen/`` 前缀（探针实测抛
    # BadRequestError）。统一经 ``_pricing_model_id`` 归一为 litellm 官方目录键
    # （qwen→dashscope、zhipu→zai、google→gemini），裸模型名再由 provider 补全。
    effective_model = _pricing_model_id(effective_model, provider)

    cost_kwargs: dict[str, Any] = {
        "prompt_tokens": input_tokens,
        "completion_tokens": output_tokens,
    }
    if usage_object is not None:
        cost_kwargs["usage_object"] = usage_object

    try:
        # Mi5（review-pr1073）：惰性 import 移入 try 内部——litellm 不可用时同样按
        # 不可计价降级 None（与 cost_per_token 抛错同语义），不向上抛，保持 R21 兜底一致。
        import litellm  # type: ignore[import-untyped]  # 惰性加载，避免 UI 主循环 import 阻塞（R16）

        in_usd, out_usd = litellm.cost_per_token(
            effective_model,
            **cost_kwargs,
        )
    except Exception as e:
        # 模型不在 litellm 价格表 / litellm 不可用 → 抛异常。控制流分支：返回 None，
        # 由上层按「不可计价」计数（R21：不把「不可计量」伪装成「零成本」）。
        # Mi1（review-pr1073）：debug 级记录具体模型与异常类型，供诊断"哪些模型无法计价"。
        logger.debug(
            "[pricing] estimate_cost unpriced model=%s exception_type=%s",
            effective_model,
            type(e).__name__,
        )
        return None

    cost = (in_usd + out_usd) * get_usd_to_cny_rate()
    # D06-11：非有限/负成本属异常数值，返回 None（成本未知），不把异常透出为可信成本。
    if not math.isfinite(cost) or cost < 0:
        return None
    # D06-11：6 位小数（0.0001 分粒度）——原 4 位会把低价模型单次调用舍成 0，
    # 使「已计量」被伪装为「零成本」；分以下余数由 add_cost_cny 跨次进位。
    return round(cost, 6)
