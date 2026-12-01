# pyright: reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import pytest

from core.i18n import I18n
from services.news_subscription_service import (
    NewsSubscriptionService,
    _coerce_ai_category_code,
)

pytestmark = pytest.mark.unit


def _make_svc(classify_impl):
    svc = object.__new__(NewsSubscriptionService)
    svc.ai_client = type("AIClient", (), {"classify_news": staticmethod(classify_impl)})()
    return svc


def _forbid_i18n(monkeypatch):
    """D5-07：服务层持久化标签的语言无关性守卫——任何 I18n.get 调用即失败。"""

    def _fail(*_args, **_kwargs):
        raise AssertionError("services 层不得为持久化标签调用 I18n.get")

    monkeypatch.setattr(I18n, "get", staticmethod(_fail))


@pytest.mark.asyncio
async def test_ai_success_persists_language_neutral_category_code(monkeypatch):
    """AI 分类成功时持久化语言无关分类码（不含本地化展示文本）。"""

    async def _fake_classify(_content):
        return {
            "emoji": "🥇",
            "category": "金融核心-贵金属",
            "category_L1": "finance",
            "category_L2": "precious_metals",
        }

    svc = _make_svc(_fake_classify)
    _forbid_i18n(monkeypatch)

    tag = await svc._generate_tags("紫金矿业发现金矿")

    assert tag == "🥇|finance.precious_metals"
    assert "金融核心" not in tag


@pytest.mark.asyncio
async def test_ai_success_without_emoji_uses_default_emoji(monkeypatch):
    async def _fake_classify(_content):
        return {"category": "金融核心", "category_L1": "finance", "category_L2": ""}

    svc = _make_svc(_fake_classify)
    _forbid_i18n(monkeypatch)

    assert await svc._generate_tags("银行板块走强") == "📰|finance"


@pytest.mark.asyncio
async def test_error_dict_is_not_treated_as_ai_success(monkeypatch):
    """旧链/新链失败字典（category=unknown + error）必须走规则回退。"""

    async def _fake_classify(_content):
        return {"category": "unknown", "sentiment": "neutral", "error": "all providers failed"}

    svc = _make_svc(_fake_classify)
    _forbid_i18n(monkeypatch)

    tag = await svc._generate_tags("央行发布新政策")

    assert tag == "🏛️|rule:finance.macro_policy"


@pytest.mark.asyncio
async def test_error_dict_without_rule_match_returns_empty(monkeypatch):
    """分类未完成且规则不命中时不得落库伪标签（R21）。"""

    async def _fake_classify(_content):
        return {"category": "unknown", "error": "timeout"}

    svc = _make_svc(_fake_classify)
    _forbid_i18n(monkeypatch)

    assert await svc._generate_tags("今天天气不错") == ""


@pytest.mark.asyncio
async def test_category_unknown_even_with_codes_is_incomplete(monkeypatch):
    """category 明确 unknown 时即使携带分类码也视为未完成。"""

    async def _fake_classify(_content):
        return {"category": "unknown", "category_L1": "finance", "category_L2": "a_stock"}

    svc = _make_svc(_fake_classify)
    _forbid_i18n(monkeypatch)

    assert await svc._generate_tags("CPI 数据超预期") == "📈|rule:macro_economy.macro_data"


@pytest.mark.asyncio
async def test_missing_category_key_is_incomplete(monkeypatch):
    async def _fake_classify(_content):
        return {"emoji": "📰"}

    svc = _make_svc(_fake_classify)
    _forbid_i18n(monkeypatch)

    assert await svc._generate_tags("美联储议息会议在即") == "🌍|rule:macro_economy.intl_macro"


@pytest.mark.asyncio
async def test_localized_category_without_codes_falls_back_to_rules(monkeypatch):
    """仅有本地化展示文本、无语言无关分类码时不得把该文本落库。"""

    async def _fake_classify(_content):
        return {"emoji": "📰", "category": "金融核心-贵金属"}

    svc = _make_svc(_fake_classify)
    _forbid_i18n(monkeypatch)

    assert await svc._generate_tags("证监会立案调查") == "🏛️|rule:finance.macro_policy"


@pytest.mark.asyncio
async def test_rule_based_policy(monkeypatch):
    async def _raise_ai(_content):
        raise RuntimeError("ai unavailable")

    svc = _make_svc(_raise_ai)
    _forbid_i18n(monkeypatch)

    assert await svc._generate_tags("央行发布新政策") == "🏛️|rule:finance.macro_policy"


@pytest.mark.asyncio
async def test_rule_based_global(monkeypatch):
    async def _raise_ai(_content):
        raise RuntimeError("ai unavailable")

    svc = _make_svc(_raise_ai)
    _forbid_i18n(monkeypatch)

    assert await svc._generate_tags("美联储议息会议在即") == "🌍|rule:macro_economy.intl_macro"


@pytest.mark.asyncio
async def test_rule_based_macro(monkeypatch):
    async def _raise_ai(_content):
        raise RuntimeError("ai unavailable")

    svc = _make_svc(_raise_ai)
    _forbid_i18n(monkeypatch)

    assert await svc._generate_tags("CPI数据超预期") == "📈|rule:macro_economy.macro_data"


@pytest.mark.asyncio
async def test_no_match_returns_empty(monkeypatch):
    async def _raise_ai(_content):
        raise RuntimeError("ai unavailable")

    svc = _make_svc(_raise_ai)
    _forbid_i18n(monkeypatch)

    assert await svc._generate_tags("今天天气不错") == ""


@pytest.mark.asyncio
async def test_explicit_none_ai_result_does_not_call_ai(monkeypatch):
    """S4 已调用无结果（显式 None）时直接规则回退，不重复请求 AI。"""
    calls = []

    async def _fake_classify(_content):
        calls.append(_content)
        return {"category": "finance", "category_L1": "finance"}

    svc = _make_svc(_fake_classify)
    _forbid_i18n(monkeypatch)

    tag = await svc._generate_tags("社融数据公布", ai_result=None)

    assert tag == "📈|rule:macro_economy.macro_data"
    assert calls == []


def test_coerce_category_code_from_raw_codes():
    assert (
        _coerce_ai_category_code(
            {"category": "金融核心-贵金属", "category_L1": "finance", "category_L2": "precious_metals"}
        )
        == "finance.precious_metals"
    )


def test_coerce_category_code_derives_l1_from_l2():
    assert _coerce_ai_category_code({"category": "宏观政策", "category_L1": "", "category_L2": "macro_policy"}) == (
        "finance.macro_policy"
    )


def test_coerce_category_code_corrects_misplaced_l2():
    assert _coerce_ai_category_code({"category": "宏观政策", "category_L1": "macro_policy", "category_L2": ""}) == (
        "finance.macro_policy"
    )


def test_coerce_category_code_rejects_incomplete_results():
    assert _coerce_ai_category_code(None) is None
    assert _coerce_ai_category_code({}) is None
    assert _coerce_ai_category_code({"category": "", "category_L1": "finance"}) is None
    assert _coerce_ai_category_code({"category": "unknown", "category_L1": "finance"}) is None
    assert _coerce_ai_category_code({"category": "finance", "error": "boom"}) is None
