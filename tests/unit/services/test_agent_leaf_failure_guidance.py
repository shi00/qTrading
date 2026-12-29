"""叶片失败错误码 → i18n 处置文案键（OPT-04：错误码 + UI/i18n 处置文案）。

覆盖：

- 只有「用户可自行处置」的两类重试耗尽错误码入表，其余错误码 ``None``（不伪造引导）；
- 两类错误码均已登记进 ``__all__``（UI 侧按公开契约导入，不读私有符号）；
- 每个文案键在中英两套资源中都存在且非空，中英文案不同（不是漏译占位）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from services.agent_service import leaf_agent
from services.agent_service.leaf_agent import (
    LEAF_FAILURE_GUIDANCE_KEYS,
    LEAF_MODEL_FAILED,
    LEAF_OUTPUT_RETRIES_EXCEEDED,
    LEAF_TOOL_RETRIES_EXCEEDED,
    leaf_failure_guidance_key,
)

pytestmark = pytest.mark.unit

_LOCALES = Path(__file__).resolve().parents[3] / "locales"


def _strings(locale: str) -> dict[str, str]:
    raw = json.loads((_LOCALES / locale / "strings.json").read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return {key: value for key, value in raw.items() if isinstance(value, str)}


class TestFailureGuidanceMapping:
    def test_only_user_actionable_codes_are_mapped(self) -> None:
        assert LEAF_FAILURE_GUIDANCE_KEYS == {
            LEAF_TOOL_RETRIES_EXCEEDED: "agent_failure_tool_retries_exceeded",
            LEAF_OUTPUT_RETRIES_EXCEEDED: "agent_failure_output_retries_exceeded",
        }

    def test_lookup_returns_none_without_actionable_guidance(self) -> None:
        assert leaf_failure_guidance_key(None) is None
        assert leaf_failure_guidance_key(LEAF_MODEL_FAILED) is None
        assert leaf_failure_guidance_key("not_a_real_leaf_error") is None

    @pytest.mark.parametrize("code", sorted(LEAF_FAILURE_GUIDANCE_KEYS))
    def test_lookup_returns_mapped_key(self, code: str) -> None:
        assert leaf_failure_guidance_key(code) == LEAF_FAILURE_GUIDANCE_KEYS[code]

    @pytest.mark.parametrize(
        "name",
        [
            "LEAF_FAILURE_GUIDANCE_KEYS",
            "LEAF_OUTPUT_RETRIES_EXCEEDED",
            "LEAF_TOOL_RETRIES_EXCEEDED",
            "leaf_failure_guidance_key",
        ],
    )
    def test_contract_is_public(self, name: str) -> None:
        assert name in leaf_agent.__all__


class TestFailureGuidanceLocaleResources:
    @pytest.mark.parametrize("key", sorted(LEAF_FAILURE_GUIDANCE_KEYS.values()))
    def test_key_exists_in_both_locales(self, key: str) -> None:
        zh = _strings("zh_CN")
        en = _strings("en_US")
        assert zh.get(key), f"missing zh_CN text for {key}"
        assert en.get(key), f"missing en_US text for {key}"
        assert zh[key] != en[key], f"{key} looks untranslated"
