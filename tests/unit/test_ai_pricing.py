"""estimate_cost 纯函数单测（AI-01 litellm 化，T2）。

以 mock ``litellm.cost_per_token`` 锁定计价行为，避免断言锁死 litellm 真实价格表的
版本性变动（符合「不依赖具体费率数值」的稳健做法）；私有模型 id 已随 AI-01 移除，
测试统一使用 litellm 官方 key 形态与不可计价兜底覆盖。
"""

from datetime import date
import sys
from typing import cast
from unittest.mock import patch

import pytest

from services.ai_service.pricing import (
    PRICING_UPDATED,
    _USD_TO_CNY_RATE,
    estimate_cost,
    estimate_cost_usd,
)
from utils.time_utils import get_now


def test_usage_object_forwarded_for_cache_discount():
    """P1-1/C-4：usage_object 原样透传 cost_per_token（缓存折扣由其内部提取）。"""
    usage = object()
    with patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost:
        estimate_cost("deepseek/deepseek-chat", 1000, 100, usage_object=usage)

    mock_cost.assert_called_once_with(
        "deepseek/deepseek-chat",
        prompt_tokens=1000,
        completion_tokens=100,
        usage_object=usage,
    )


def test_known_model_with_provider_prefix():
    """provider/model → litellm 计价并乘汇率换算为人民币。"""
    # litellm 返回每 token 美元 (in, out)；换算后 round 6 位（D06-11：保住分以下余数）。
    with patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost:
        cost = cast(float, estimate_cost("deepseek/deepseek-chat", input_tokens=1_000_000, output_tokens=500_000))
    # 透传合同：模型原样、prompt/completion token 为未缩放的原始整数，且每次估算只计价一次。
    mock_cost.assert_called_once_with(
        "deepseek/deepseek-chat",
        prompt_tokens=1_000_000,
        completion_tokens=500_000,
    )
    assert cost > 0
    assert cost == round((0.00001 + 0.00002) * _USD_TO_CNY_RATE, 6)


def test_known_model_bare_id():
    """裸官方 model id 经品牌前缀补齐目录键（F-02：deepseek-chat → deepseek/deepseek-chat）。

    供应商（DeepSeek 官方 API）返回裸模型名；litellm ``cost_per_token`` 对裸名先
    判定厂商即抛 ``BadRequestError``，故必须归一为官方目录键再计价。
    """
    with patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost:
        cost = cast(float, estimate_cost("deepseek-chat", 500_000, 250_000))
    mock_cost.assert_called_once_with(
        "deepseek/deepseek-chat",
        prompt_tokens=500_000,
        completion_tokens=250_000,
    )
    assert cost == round((0.00001 + 0.00002) * _USD_TO_CNY_RATE, 6)


def test_bare_model_completed_by_provider_context():
    """F-02：裸模型名借连接 provider 上下文补全目录键后计价。"""
    cases = (
        ("deepseek-chat", "deepseek", "deepseek/deepseek-chat"),
        ("qwen-plus", "qwen", "dashscope/qwen-plus"),
        ("glm-4.5", "zhipu", "zai/glm-4.5"),
    )
    for model, provider, expected in cases:
        with patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost:
            cost = cast(float, estimate_cost_usd(model, 1000, 500, provider=provider))
        mock_cost.assert_called_once_with(
            expected,
            prompt_tokens=1000,
            completion_tokens=500,
        )
        assert cost == pytest.approx(0.00003)


def test_explicit_model_prefix_wins_over_provider_context():
    """F-02：模型自带 ``/`` 时尊重显式前缀，不被连接 provider 改写。"""
    with patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost:
        estimate_cost_usd("openai/gpt-4o", 100, 50, provider="qwen")
    mock_cost.assert_called_once_with(
        "openai/gpt-4o",
        prompt_tokens=100,
        completion_tokens=50,
    )


def test_custom_provider_does_not_prefix_model():
    """F-02：custom（自由文本）/azure（部署制）无 litellm 目录，不拼 provider 前缀。"""
    for provider in ("custom", "azure"):
        with patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost:
            estimate_cost_usd("gpt-4o", 100, 50, provider=provider)
        mock_cost.assert_called_once_with(
            "gpt-4o",
            prompt_tokens=100,
            completion_tokens=50,
        )


def _assert_positive(cost: float | None) -> None:
    """真实计价断言：可计价且为正数（None 即不可计价，F-02 回归）。"""
    assert cost is not None
    assert cost > 0


@pytest.fixture()
def real_litellm():
    """临时还原真实 litellm 模块（conftest 全局以 MagicMock 替换 sys.modules）。

    真实价格表用例不得被全局 mock 短路（否则 ``cost_per_token`` 返回值不可解包），
    测试后恢复 mock，避免污染其余用例。
    """
    import importlib

    mocked = sys.modules.get("litellm")
    sys.modules.pop("litellm", None)
    try:
        yield importlib.import_module("litellm")
    finally:
        if mocked is not None:
            sys.modules["litellm"] = mocked


class TestRealPricingForBareModelNames:
    """F-02：不 mock ``cost_per_token``，以 litellm 真实价格表验证裸名可计价。

    覆盖默认首选供应商 DeepSeek（``deepseek-chat`` / ``deepseek-reasoner``）与
    共享运行前缀（OpenAI 兼容端点）返回裸名的 qwen / zhipu 模型。
    """

    def test_deepseek_bare_names_priced_positive(self, real_litellm):
        _assert_positive(estimate_cost_usd("deepseek-chat", 1000, 500))
        _assert_positive(estimate_cost_usd("deepseek-reasoner", 1000, 500))

    def test_provider_context_bare_names_priced_positive(self, real_litellm):
        _assert_positive(estimate_cost_usd("qwen-plus", 1000, 500, provider="qwen"))
        _assert_positive(estimate_cost_usd("glm-4.5", 1000, 500, provider="zhipu"))

    def test_legacy_estimate_cost_bare_name_priced_positive(self, real_litellm):
        """旧链 ``_router_failover`` 同病：裸 actual_model 经 ``estimate_cost`` 可计价。"""
        _assert_positive(estimate_cost("deepseek-chat", 1000, 500))


def test_catalog_prefix_mapped_for_pricing():
    """qwen → dashscope：计价前仅改写为 litellm 官方目录前缀，token 原样透传。"""
    with patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost:
        cost = cast(float, estimate_cost("qwen/qwen-plus", 200_000, 100_000))
    mock_cost.assert_called_once_with(
        "dashscope/qwen-plus",
        prompt_tokens=200_000,
        completion_tokens=100_000,
    )
    assert cost == round((0.00001 + 0.00002) * _USD_TO_CNY_RATE, 6)


def test_shared_run_prefix_mapped_by_model_brand():
    """P0-3：openai 运行前缀下的国内模型按品牌回溯官方目录键，不按运行前缀计价。"""
    cases = (
        ("openai/qwen-plus", "dashscope/qwen-plus"),
        ("openai/glm-4.5", "zai/glm-4.5"),
        ("google/gemini-2.5-pro", "gemini/gemini-2.5-pro"),
    )
    for effective_model, expected in cases:
        with patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost:
            cost = cast(float, estimate_cost(effective_model, 100, 50))
        mock_cost.assert_called_once_with(
            expected,
            prompt_tokens=100,
            completion_tokens=50,
        )
        assert cost == round((0.00001 + 0.00002) * _USD_TO_CNY_RATE, 6)


def test_cached_prompt_tokens_passed_through_once():
    """缓存命中：prompt_tokens 已含缓存段（供应商口径），计价只透传原值一次，不重复/漏计。"""
    # prompt_tokens 含缓存命中段（如 400k cached），不得再叠加缓存 token 另计一次。
    with patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost:
        cost = cast(float, estimate_cost("deepseek/deepseek-chat", 1_000_000, 200_000))
    mock_cost.assert_called_once_with(
        "deepseek/deepseek-chat",
        prompt_tokens=1_000_000,
        completion_tokens=200_000,
    )
    assert cost == round((0.00001 + 0.00002) * _USD_TO_CNY_RATE, 6)


def test_unknown_model_returns_none():
    """模型不在价格表（cost_per_token 抛异常）→ None，不猜价格（R21）。"""
    with patch("litellm.cost_per_token", side_effect=Exception("model not in cost map")):
        assert estimate_cost("deepseek/deepseek-unknown", 100, 100) is None


def test_estimate_cost_usd_is_fx_free():
    """X-1：熔断通道取美元原值（不乘汇率）；总 prompt 原样透传 + 缓存段显式参数。"""
    with patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost:
        cost = cast(
            float,
            estimate_cost_usd(
                "deepseek/deepseek-chat",
                1000,
                100,
                cache_read_tokens=200,
                cache_write_tokens=100,
            ),
        )
    # prompt_tokens 必须传供应商口径的总量（含缓存段）：litellm 的 Usage 约定
    # prompt 已含缓存段并自行扣减未缓存部分；若先拆出未缓存段（700）再传缓存段，
    # litellm 会二次扣减（clamp 0），漏计未缓存输入 token（实测三口径对比）。
    mock_cost.assert_called_once_with(
        "deepseek/deepseek-chat",
        prompt_tokens=1000,
        completion_tokens=100,
        cache_read_input_tokens=200,
        cache_creation_input_tokens=100,
    )
    assert cost == pytest.approx(0.00003)


def test_estimate_cost_usd_unpriced_returns_none():
    """不可计价模型 → None（成本未知，熔断不把未知伪装为零，R21）。"""
    with patch("litellm.cost_per_token", side_effect=Exception("model not in cost map")):
        assert estimate_cost_usd("deepseek/deepseek-unknown", 100, 100) is None


def test_estimate_cost_usd_cache_exceeds_input_returns_none():
    """缓存 token 超过总 prompt（数据异常）→ None，异常数据不送进计价。"""
    with patch("litellm.cost_per_token") as mock_cost:
        assert estimate_cost_usd("deepseek/deepseek-chat", 100, 100, cache_read_tokens=200) is None
        mock_cost.assert_not_called()


def test_free_model_returns_zero_not_none():
    """免费模型（已计价、返 0.0）→ 返回 0.0 而非 None，属已计价，不算不可计。"""
    with patch("litellm.cost_per_token", return_value=(0.0, 0.0)) as mock_cost:
        assert estimate_cost("deepseek/deepseek-chat", 0, 0) == 0.0
    mock_cost.assert_called_once_with(
        "deepseek/deepseek-chat",
        prompt_tokens=0,
        completion_tokens=0,
    )


def test_negative_tokens_returns_none():
    """负 token 视为数据异常，返回 None（成本未知），不调用 litellm。"""
    with patch("litellm.cost_per_token") as m:
        assert estimate_cost("deepseek/deepseek-chat", -1, 100) is None
        assert estimate_cost("deepseek/deepseek-chat", 100, -1) is None
        m.assert_not_called()


def test_configured_rate_takes_precedence():
    """review-pr1073 M3：设置页配置的估算汇率优先于默认 7.2。"""
    with (
        patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost,
        patch("utils.config_handler.ConfigHandler.get_setting", return_value=7.5),
    ):
        cost = cast(float, estimate_cost("deepseek/deepseek-chat", 100, 100))
    mock_cost.assert_called_once_with(
        "deepseek/deepseek-chat",
        prompt_tokens=100,
        completion_tokens=100,
    )
    assert cost == round((0.00001 + 0.00002) * 7.5, 6)


def test_invalid_configured_rate_falls_back():
    """review-pr1073 M3：配置汇率非法（0/负/非数字/bool/非有限值）→ 回退默认 7.2（防展示失真）。"""
    from utils.config_handler import ConfigHandler

    for bad in (0, -1.0, "abc", None, True, False, float("inf"), float("-inf"), float("nan")):
        with (
            patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost,
            patch.object(ConfigHandler, "get_setting", return_value=bad),
        ):
            cost = cast(float, estimate_cost("deepseek/deepseek-chat", 100, 100))
        mock_cost.assert_called_once_with(
            "deepseek/deepseek-chat",
            prompt_tokens=100,
            completion_tokens=100,
        )
        assert cost == round((0.00001 + 0.00002) * _USD_TO_CNY_RATE, 6)


def test_non_finite_cost_returns_none():
    """D06-11：换算后成本非有限（inf/nan）→ None（成本未知），不把异常数值当可信成本。"""
    for bad_usd in ((float("inf"), 0.0), (0.0, float("nan"))):
        with patch("litellm.cost_per_token", return_value=bad_usd):
            assert estimate_cost("deepseek/deepseek-chat", 100, 100) is None


def test_negative_cost_returns_none():
    """D06-11：换算后成本为负（异常数值）→ None。"""
    with patch("litellm.cost_per_token", return_value=(-0.001, 0.0)):
        assert estimate_cost("deepseek/deepseek-chat", 100, 100) is None


def test_configuration_error_still_falls_back():
    """ConfigHandler 读取异常（如配置损坏）→ 回退默认，不阻断成本估算。"""
    with (
        patch("litellm.cost_per_token", return_value=(0.00001, 0.00002)) as mock_cost,
        patch("utils.config_handler.ConfigHandler.get_setting", side_effect=RuntimeError("config corrupt")),
    ):
        cost = cast(float, estimate_cost("deepseek/deepseek-chat", 100, 100))
    mock_cost.assert_called_once_with(
        "deepseek/deepseek-chat",
        prompt_tokens=100,
        completion_tokens=100,
    )
    assert cost == round((0.00001 + 0.00002) * _USD_TO_CNY_RATE, 6)


def test_usd_rate_note_lazy_complete():
    """汇率常量为 `# NOTE(lazy)` 标记，三要素齐全（量化 threshold 常量须可升级）。"""
    import inspect

    src = inspect.getsource(__import__("services.ai_service.pricing", fromlist=["x"]))
    # 以常量行为锚点，求得该行并断言含 ceiling/upgrade 三要素。
    line = next(ln for ln in src.splitlines() if "_USD_TO_CNY_RATE =" in ln)
    assert "ceiling" in line and "upgrade" in line


def test_pricing_updated_is_date():
    """价格时效性锚点是已过去的日期。"""
    assert isinstance(PRICING_UPDATED, date)
    assert get_now().date() >= PRICING_UPDATED


@pytest.mark.asyncio
async def test_event_loop_thread_without_litellm_returns_none(monkeypatch):
    """P0-6：事件循环线程内且 litellm 未加载时不同步导入，直接按不可计价降级（R21）。"""
    import sys

    monkeypatch.delitem(sys.modules, "litellm", raising=False)
    assert estimate_cost("openai/gpt-4o", 10, 5) is None
    assert "litellm" not in sys.modules


@pytest.mark.asyncio
async def test_partially_initialized_litellm_returns_none(monkeypatch):
    """P0-6：导入中的半初始化模块不得被判为可用（不进入计价异常分支）。"""
    import sys
    import types

    monkeypatch.setitem(sys.modules, "litellm", types.SimpleNamespace())
    with patch("services.ai_service.pricing.logger.debug") as mock_debug:
        assert estimate_cost("openai/gpt-4o", 10, 5) is None
    mock_debug.assert_not_called()
