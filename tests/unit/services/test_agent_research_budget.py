"""C-2 单次研究费用上限（元 → 美元）换算单测。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from services.agent_service import research_budget as budget_module

pytestmark = pytest.mark.unit


def test_unset_limit_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """未配置上限 → None（不限制），不换算成 0。"""
    monkeypatch.setattr(budget_module, "get_agent_research_cost_limit_cny", lambda: None)

    assert budget_module.research_cost_limit_usd() is None


def test_converts_cny_to_usd_with_configured_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(budget_module, "get_agent_research_cost_limit_cny", lambda: 7.2)
    monkeypatch.setattr(budget_module, "get_usd_to_cny_rate", lambda: 7.2)

    limit = budget_module.research_cost_limit_usd()

    assert limit == Decimal("1")


def test_fractional_limit_keeps_decimal_precision(monkeypatch: pytest.MonkeyPatch) -> None:
    """cost_limit 是 Decimal，换算不得退化为 float（WrapUpAtLimits 直接比较 Decimal）。"""
    monkeypatch.setattr(budget_module, "get_agent_research_cost_limit_cny", lambda: 2.0)
    monkeypatch.setattr(budget_module, "get_usd_to_cny_rate", lambda: 7.2)

    limit = budget_module.research_cost_limit_usd()

    assert isinstance(limit, Decimal)
    assert limit == Decimal("2") / Decimal("7.2")


@pytest.mark.parametrize("rate", [0.0, -1.0, float("inf"), float("nan")])
def test_invalid_rate_returns_none(monkeypatch: pytest.MonkeyPatch, rate: float) -> None:
    """汇率不可用时宁可不设上限，也不按非法汇率换算出错误天花板。"""
    monkeypatch.setattr(budget_module, "get_agent_research_cost_limit_cny", lambda: 2.0)
    monkeypatch.setattr(budget_module, "get_usd_to_cny_rate", lambda: rate)

    assert budget_module.research_cost_limit_usd() is None
