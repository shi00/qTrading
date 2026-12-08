"""单次研究费用上限换算（C-2）。

设置页以人民币（元）配置「单次研究费用上限」；``pydantic_ai`` 的
``UsageLimits.cost_limit`` 以美元计价（``Decimal``），故本模块是唯一换算入口：

- 上限来源：``utils.config.llm.get_agent_research_cost_limit_cny()``（缺失/非法/非正值
  → ``None``，即不限制，不把「未配置」伪装成 0 元上限，R21）；
- 汇率来源：``services.ai_service.pricing.get_usd_to_cny_rate()``（与成本展示同一
  汇率，避免「上限按一套汇率、记账按另一套」的口径分裂）。

``WrapUpAtLimits`` 与 ``ReportRemainingBudget`` 会据此在逼近上限时让模型收尾，
已有成果按 ``partial`` 落库。
"""

from __future__ import annotations

import math
from decimal import Decimal

from services.ai_service.pricing import get_usd_to_cny_rate
from utils.config.llm import get_agent_research_cost_limit_cny

__all__ = ["research_cost_limit_usd"]


def research_cost_limit_usd() -> Decimal | None:
    """单次研究费用上限（美元，供 ``UsageLimits(cost_limit=...)``）；不限制返回 ``None``。"""

    limit_cny = get_agent_research_cost_limit_cny()
    if limit_cny is None:
        return None
    rate = get_usd_to_cny_rate()
    if not math.isfinite(rate) or rate <= 0:
        return None
    return Decimal(str(limit_cny)) / Decimal(str(rate))
