"""F-10：结构化输出关键枚举字段的 ``Literal`` 收紧单测。

strict json_schema 只能在解码阶段拦截非法枚举，因此字段 Literal 取值必须与运行期
单一事实源严格一致。本文件锁定两处绑定，防止模型字段与常量各自维护后漂移：

- ``StockAnalysisOutput.conclusion_label`` ↔ ``core.prompt_base.CONCLUSION_LABELS``；
- ``NewsTopicOutput`` / ``NewsBundledOutput.category_L1`` ↔
  ``utils.config_models.NEWS_CATEGORY_MAP`` 顶层键（``category_L2`` 保持 ``str``）。
"""

from __future__ import annotations

from typing import get_args

import pytest

from core.prompt_base import CONCLUSION_LABELS
from services.ai_service.news_classifier import (
    NewsBundledOutput,
    NewsCategoryL1,
    NewsTopicOutput,
)
from services.ai_service.output import ConclusionLabel, StockAnalysisOutput
from utils.config_models import NEWS_CATEGORY_MAP

pytestmark = pytest.mark.unit


def _schema_enum(model: type, field: str) -> list[str]:
    prop = model.model_json_schema()["properties"][field]
    return prop["enum"]


class TestConclusionLabelEnum:
    def test_literal_alias_matches_conclusion_labels(self):
        assert tuple(get_args(ConclusionLabel)) == CONCLUSION_LABELS

    def test_schema_enum_matches_conclusion_labels(self):
        assert _schema_enum(StockAnalysisOutput, "conclusion_label") == list(CONCLUSION_LABELS)


class TestNewsCategoryL1Enum:
    def test_literal_alias_matches_category_map_keys(self):
        assert tuple(get_args(NewsCategoryL1)) == tuple(NEWS_CATEGORY_MAP)

    @pytest.mark.parametrize("model", [NewsTopicOutput, NewsBundledOutput])
    def test_schema_enum_matches_category_map_keys(self, model):
        assert _schema_enum(model, "category_L1") == list(NEWS_CATEGORY_MAP)

    @pytest.mark.parametrize("model", [NewsTopicOutput, NewsBundledOutput])
    def test_category_l2_stays_plain_string(self, model):
        prop = model.model_json_schema()["properties"]["category_L2"]

        assert prop["type"] == "string"
        assert "enum" not in prop
