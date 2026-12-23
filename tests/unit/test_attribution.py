"""UX-04 选股结果结构化归因 —— 单元测试 (R19 配套).

覆盖新增业务逻辑:
- ``strategies.attribution`` 数据契约: fnum 归一 / JSON 序列化往返 / 非法降级 / 运算符校验。
- ``polars_base._build_attributions``: 候选池序位 (策略输出序, base 不二次重排)、total 语义与归因列写入。
- ``strategies.fundamental`` / ``strategies.market`` 各策略 ``build_attribution`` 条件与 rank 生成。
- ``vm _decode_cell`` 归因列 JSON 解码与安全降级。
"""

# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
# 本文件含替身类/重解析 (attribution_from_json 返回 Optional / dict 型 StrategyContext / pandas zip),
# pyright 无法验证替身与生产类型兼容性, 与 test_market_strategy.py 同约定局部禁用相关告警。

import json
from typing import cast

import pandas as pd
import polars as pl
import pytest

from strategies.attribution import (
    ATTRIBUTION_COLUMN,
    FilterAttribution,
    FilterCondition,
    RankAttribution,
    attribution_from_json,
    attribution_to_json,
    condition_to_expr,
    fnum,
)
from strategies.fundamental import CashFlowStrategy, DividendStrategy, GrowthStrategy, ValueStrategy
from strategies.market import VolumeBreakoutStrategy
from strategies.polars_base import _build_attributions
from ui.viewmodels.pagination_sorting_mixin import _decode_cell

pytestmark = pytest.mark.unit


# ============================================================================
# strategies.attribution — 数据契约
# ============================================================================


class TestFnum:
    def test_normal_number(self):
        assert fnum(3.5) == 3.5
        assert fnum("2.0") == 2.0

    def test_nan_and_inf_normalized_to_none(self):
        assert fnum(float("nan")) is None
        assert fnum(float("inf")) is None
        assert fnum(float("-inf")) is None

    def test_none_and_invalid_to_none(self):
        assert fnum(None) is None
        assert fnum("abc") is None


class TestFilterConditionValidation:
    def test_between_requires_tuple(self):
        with pytest.raises(ValueError, match="between 运算符") as exc_info:
            FilterCondition("pe", "between", 5.0, 3.0)
        assert "二元组" in str(exc_info.value)

    def test_single_op_rejects_tuple(self):
        with pytest.raises(ValueError, match="单值") as exc_info:
            FilterCondition("pe", "gt", (1.0, 2.0), 3.0)
        assert "gt 运算符" in str(exc_info.value)

    def test_unsupported_operator(self):
        with pytest.raises(ValueError, match="unsupported operator") as exc_info:
            FilterCondition("pe", "==", 5.0, 3.0)
        assert "==" in str(exc_info.value)

    def test_valid_between_ok(self):
        c = FilterCondition("pe", "between", (1.0, 2.0), 1.5)
        assert c.threshold == (1.0, 2.0)


class TestAttributionSerialization:
    def test_to_json_none_returns_none(self):
        assert attribution_to_json(None) is None

    def test_roundtrip_json_string(self):
        attr = FilterAttribution(
            conditions=(FilterCondition("pe_ttm", "between", (5.0, 20.0), 6.5),),
            rank=RankAttribution(field="dv_ttm", value=3.5, position=1, total=10),
        )
        raw = attribution_to_json(attr)
        assert isinstance(raw, str)
        back = attribution_from_json(raw)
        assert back == attr
        assert back is not None
        assert back.rank is not None
        assert back.rank.position == 1
        assert back.rank.total == 10

    def test_from_json_accepts_dict(self):
        attr = FilterAttribution(
            conditions=(FilterCondition("pv", "gt", 0.0, 1.5),),
            rank=RankAttribution(field="pe", value=8.0, position=2, total=5),
        )
        data = json.loads(attribution_to_json(attr))
        assert attribution_from_json(data) == attr

    def test_from_json_invalid_returns_none(self):
        assert attribution_from_json(None) is None
        assert attribution_from_json("") is None
        assert attribution_from_json("not-json") is None
        assert attribution_from_json("[1,2,3]") is None  # 非 dict 顶层
        assert attribution_from_json("{}") is not None  # 空 dict → 空归因

    def test_from_json_rank_none(self):
        attr = FilterAttribution(conditions=(FilterCondition("pe", "gt", 0.0, 1.0),))
        back = cast(FilterAttribution, attribution_from_json(attribution_to_json(attr)))
        assert back.rank is None
        assert back.conditions[0].column == "pe"

    def test_from_frozen_mapping_with_tuple_threshold(self):
        """D16-008: 冻结后的 Mapping/tuple 阈值仍可反序列化 (不回退为 gt 0.0 假条件)."""
        from types import MappingProxyType

        raw = MappingProxyType(
            {
                "conditions": (
                    MappingProxyType(
                        {"column": "pe_ttm", "operator": "between", "threshold": (5.0, 20.0), "actual": 6.5}
                    ),
                ),
                "rank": MappingProxyType(
                    {"field": "dv_ttm", "ascending": False, "value": 3.5, "position": 1, "total": 10}
                ),
            }
        )
        back = cast(FilterAttribution, attribution_from_json(raw))
        assert back.conditions[0].operator == "between"
        assert back.conditions[0].threshold == (5.0, 20.0)
        assert back.rank is not None
        assert back.rank.field == "dv_ttm"
        assert back.rank.position == 1
        assert back.rank.total == 10

    def test_from_plain_dict_accepts_tuple_threshold(self):
        """D16-008: 普通 dict 直供二元 tuple 阈值亦应被接受."""
        back = cast(
            FilterAttribution,
            attribution_from_json(
                {"conditions": [{"column": "pe", "operator": "between", "threshold": (1.0, 2.0)}], "rank": None}
            ),
        )
        assert back.conditions[0].threshold == (1.0, 2.0)


class TestAttributionStrictParse:
    """D11-002: 畸形归因不得合成 ``gt 0.0`` 假条件/伪通过标，且任何输入不得抛异常。"""

    @staticmethod
    def _parse(conditions: object, rank: object = None) -> FilterAttribution | None:
        return attribution_from_json({"conditions": conditions, "rank": rank})

    def test_missing_threshold_dropped(self):
        attr = self._parse([{"column": "pe", "operator": "gt"}])
        assert attr is not None and attr.conditions == ()

    def test_unknown_operator_dropped(self):
        attr = self._parse([{"column": "pe", "operator": "==", "threshold": 5.0}])
        assert attr is not None and attr.conditions == ()

    @pytest.mark.parametrize("threshold", [float("nan"), float("inf"), float("-inf"), True, "5", None])
    def test_non_finite_or_non_numeric_threshold_dropped(self, threshold):
        attr = self._parse([{"column": "pe", "operator": "gt", "threshold": threshold}])
        assert attr is not None and attr.conditions == ()

    def test_nan_and_infinity_json_tokens_dropped(self):
        # json.loads 默认接受 NaN/Infinity 字面量，同样不得视为合法阈值。
        for token in ("NaN", "Infinity", "-Infinity"):
            raw = f'{{"conditions":[{{"column":"pe","operator":"gt","threshold":{token}}}],"rank":null}}'
            attr = attribution_from_json(raw)
            assert attr is not None and attr.conditions == ()

    @pytest.mark.parametrize(
        "threshold",
        [
            [1.0],
            [1.0, 2.0, 3.0],
            [],
            [None, 1.0],
            [1.0, None],
            ["1", "2"],
            (1.0, float("nan")),
            (5.0, 1.0),
        ],
    )
    def test_bad_between_threshold_dropped(self, threshold):
        attr = self._parse([{"column": "pe", "operator": "between", "threshold": threshold}])
        assert attr is not None and attr.conditions == ()

    @pytest.mark.parametrize("conditions", [None, 3, "bad", {"column": "pe"}, [None], [1], [None, 1]])
    def test_malformed_conditions_never_raise(self, conditions):
        attr = self._parse(conditions)
        if isinstance(conditions, (list, tuple)):
            assert attr is not None
            assert attr.conditions == ()
        else:
            # 容器本身形态损坏 → 整体拒绝，View 跳过。
            assert attr is None

    def test_invalid_condition_dropped_valid_condition_kept(self):
        attr = self._parse(
            [
                None,
                {"column": "pe", "operator": "gt", "threshold": 5.0, "actual": 6.0},
                1,
                {"column": "pb", "operator": "bogus", "threshold": 1.0},
            ]
        )
        assert attr is not None
        assert len(attr.conditions) == 1
        assert attr.conditions[0] == FilterCondition("pe", "gt", 5.0, 6.0)

    @pytest.mark.parametrize(
        "rank",
        [
            {"field": "pe", "position": "1", "total": 10},
            {"field": "pe", "position": 0, "total": 10},
            {"field": "pe", "position": 1, "total": 0},
            {"field": "pe", "position": 11, "total": 10},
            {"field": "", "position": 1, "total": 10},
            {"field": 1, "position": 1, "total": 10},
            {"field": "pe", "ascending": 0, "position": 1, "total": 10},
            {"field": "pe", "value": float("nan"), "position": 1, "total": 10},
            {"field": "pe", "value": "1.0", "position": 1, "total": 10},
            {"field": "pe", "position": True, "total": 10},
        ],
    )
    def test_bad_rank_dropped_conditions_kept(self, rank):
        attr = self._parse([{"column": "pe", "operator": "gt", "threshold": 0.0}], rank)
        assert attr is not None
        assert attr.rank is None
        assert len(attr.conditions) == 1

    def test_zero_threshold_and_valid_rank_roundtrip(self):
        """真实 0 阈值/0 排名值不得被当作缺失剔除（区别于 R21 的伪造 0）。"""
        attr = FilterAttribution(
            conditions=(
                FilterCondition("pe", "gt", 0.0, 0.0),
                FilterCondition("pb", "between", (0.0, 2.0), 0.0),
            ),
            rank=RankAttribution(field="pe", value=0.0, position=1, total=1),
        )
        raw = attribution_to_json(attr)
        assert raw is not None and attribution_from_json(raw) == attr

    def test_legacy_bad_json_yields_no_conditions(self):
        """历史坏 JSON（未知 operator）：解析后无条件，View 依既有「空条件跳过」不渲染通过标。"""
        raw = '{"conditions":[{"column":"pe","operator":"==","threshold":5}],"rank":null}'
        attr = attribution_from_json(raw)
        assert attr is not None and attr.conditions == ()


# ============================================================================
# polars_base._build_attributions — 候选池序位与列写入
# ============================================================================


def _make_rank_strategy(rank_field: str, ascending: bool):
    class _FakeStrategy:
        attribution_enabled = True

        def build_attribution(self, row: dict, total: int, context=None) -> FilterAttribution:
            return FilterAttribution(
                conditions=(FilterCondition("pe", "gt", 0.0, fnum(row.get("pe"))),),
                rank=RankAttribution(field=rank_field, value=fnum(row.get(rank_field)), ascending=ascending),
            )

    return _FakeStrategy()


class TestBuildAttributions:
    def _df(self, values) -> pd.DataFrame:
        codes = [f"00000{i}.SZ" for i in range(len(values))]
        return pd.DataFrame({"ts_code": codes, "pe": values, "dv": values})

    def test_position_follows_candidate_pool_order(self):
        # MINOR-01: 序位 = 候选池行序 (策略自身排序即展示序), base 不得按 rank.value 二次重排。
        df = self._df([3.0, 1.0, 2.0])
        out = _build_attributions(_make_rank_strategy("pe", ascending=False), df, total=3, context={})
        ranks = [attribution_from_json(x).rank for x in out[ATTRIBUTION_COLUMN]]
        assert [r.position for r in ranks] == [1, 2, 3]
        # rank.value 仍如实携带该行字段值 (旧实现按值重排会得到 position [1, 3, 2])
        assert [r.value for r in ranks] == [3.0, 1.0, 2.0]

    def test_position_keeps_row_order_with_none_value(self):
        # 缺值行保持其在候选池中的真实序位, 不被 sentinel 重排到末位。
        df = self._df([3.0, None, 1.0])
        out = _build_attributions(_make_rank_strategy("pe", ascending=True), df, total=3, context={})
        ranks = [attribution_from_json(x).rank for x in out[ATTRIBUTION_COLUMN]]
        assert [r.position for r in ranks] == [1, 2, 3]
        assert ranks[1].value is None
        assert all(r.ascending for r in ranks)

    def test_total_is_candidate_pool(self):
        df = self._df([5.0, 4.0, 3.0])
        out = _build_attributions(_make_rank_strategy("pe", ascending=False), df, total=100, context={})
        ranks = [attribution_from_json(x).rank for x in out[ATTRIBUTION_COLUMN]]
        assert all(r.total == 100 for r in ranks)

    def test_build_attribution_none_row_writes_none(self):
        # strategy 对某行返回 None (不生成归因), 该行列值应为空
        class _NoneStrat:
            def build_attribution(self, row, total, context):
                return None

        df = self._df([1.0, 2.0])
        out = _build_attributions(_NoneStrat(), df, total=2, context={})
        assert bool(out[ATTRIBUTION_COLUMN].isna().all())


# ============================================================================
# 各策略 build_attribution — 条件与 rank 生成 (R20: 阈值须为数据单位)
# ============================================================================


class TestStrategyBuildAttribution:
    def test_value_strategy_conditions_and_rank(self):
        s = ValueStrategy()
        row = {"pe_ttm": 8.0, "pb": 1.2, "dv_ttm": 3.5}
        attr = s.build_attribution(row, total_candidates=50, context={"params": {}})
        assert attr is not None
        # D04-10: pb 下界开区间（0 属脏数据）拆为 gt 0.0 + leq pb_max，故共 4 条条件
        assert len(attr.conditions) == 4
        assert attr.conditions[0].column == "pe_ttm"
        assert attr.conditions[0].operator == "between"
        assert attr.conditions[0].actual == 8.0
        assert attr.rank is not None
        assert attr.rank.field == "dv_ttm"
        assert attr.rank.total == 50

    def test_growth_strategy_rank_field_roe_annualized(self):
        """CRIT-01: 归因排名基于年化 ROE 列（与 _filter_logic 排序字段同列）。"""
        s = GrowthStrategy()
        attr = s.build_attribution(
            {"or_yoy": 30.0, "netprofit_yoy": 40.0, "roe": 18.0, "roe_annualized": 18.0},
            total_candidates=10,
            context={"params": {}},
        )
        assert attr is not None
        assert attr.rank is not None
        assert attr.rank.field == "roe_annualized"
        assert attr.rank.value == 18.0
        assert any(c.column == "or_yoy" for c in attr.conditions)
        assert any(c.column == "roe_annualized" for c in attr.conditions)

    def test_dividend_strategy_rank_field_dv(self):
        s = DividendStrategy()
        attr = cast(FilterAttribution, s.build_attribution({"dv_ttm": 5.0}, total_candidates=7, context={"params": {}}))
        rank = cast(RankAttribution, attr.rank)
        assert rank.field == "dv_ttm"
        assert rank.value == 5.0

    def test_dividend_attribution_includes_roe_and_or_yoy(self):
        """D04-12: SC-02 假高息防护（roe>0 / or_yoy>-20）实际生效，归因须补齐。"""
        s = DividendStrategy()
        attr = cast(
            FilterAttribution,
            s.build_attribution(
                {"dv_ttm": 5.0, "roe": 12.0, "or_yoy": 3.0}, total_candidates=10, context={"params": {}}
            ),
        )
        by_col = {c.column: c for c in attr.conditions}
        assert set(by_col) == {"dv_ttm", "roe", "or_yoy"}
        assert by_col["roe"].threshold == 0.0
        assert by_col["roe"].actual == 12.0
        assert by_col["or_yoy"].threshold == -20.0
        assert by_col["or_yoy"].actual == 3.0

    def test_dividend_attribution_skips_null_guard_conditions(self):
        """D04-12: null 放行（R21 精神）行不渲染「ROE > 0」通过的误导条件。"""
        s = DividendStrategy()
        attr = cast(
            FilterAttribution,
            s.build_attribution(
                {"dv_ttm": 5.0, "roe": None, "or_yoy": None}, total_candidates=10, context={"params": {}}
            ),
        )
        assert [c.column for c in attr.conditions] == ["dv_ttm"]

    def test_volume_breakout_uses_effective_thresholds(self):
        s = VolumeBreakoutStrategy()
        context = {"params": {}}
        attr_pre = s.build_attribution({"pct_chg": 8.0, "turnover_rate": 5.0}, total_candidates=20, context=context)
        assert attr_pre is not None
        cond_pct = next(c for c in attr_pre.conditions if c.column == "pct_chg")
        assert cond_pct.operator == "between"
        assert cond_pct.threshold == (2.0, 7.0)  # 默认参数

        # 自动调整后的生效阈值须被采用 (二次检视 Ma4)
        context2 = {"params": {}, "_vol_break_thresholds": (3.0, 5.0, 4.0)}
        attr = s.build_attribution({"pct_chg": 4.0, "turnover_rate": 6.0}, total_candidates=20, context=context2)
        assert attr is not None
        cond_pct2 = next(c for c in attr.conditions if c.column == "pct_chg")
        assert cond_pct2.threshold == (3.0, 5.0)


# ============================================================================
# SC-07 空集归因 — FilterCondition → Polars 表达式 / 基类逐条件回溯
# ============================================================================


class TestConditionToExpr:
    def test_gt_geq_lt_leq(self):
        import polars as pl

        df = pl.DataFrame({"v": [1.0, 5.0, 10.0]})
        assert df.filter(condition_to_expr(FilterCondition("v", "gt", 4.0))).height == 2
        assert df.filter(condition_to_expr(FilterCondition("v", "geq", 5.0))).height == 2
        assert df.filter(condition_to_expr(FilterCondition("v", "lt", 5.0))).height == 1
        assert df.filter(condition_to_expr(FilterCondition("v", "leq", 5.0))).height == 2

    def test_between(self):
        df = pl.DataFrame({"v": [1.0, 5.0, 10.0]})
        assert df.filter(condition_to_expr(FilterCondition("v", "between", (2.0, 8.0)))).height == 1


class TestEmptyDiagnose:
    """SC-07: 空集时基类逐条件回溯，定位把候选池砍到 0 的条件。"""

    def test_growth_declared_conditions_reflect_params(self):
        s = GrowthStrategy()
        conds = s.declared_conditions({"params": {"revenue_growth_min": 100, "profit_growth_min": 200, "roe_min": 50}})
        assert {c.column for c in conds} == {"or_yoy", "netprofit_yoy", "roe_annualized"}
        assert conds[0].threshold == 100.0
        assert conds[1].threshold == 200.0
        assert conds[2].threshold == 50.0

    def test_empty_batch_returns_excluding_condition_message(self):
        """三滑块全拉满 → 候选池空，roe 条件最先砍到 0 → 只报告该条件。"""
        s = GrowthStrategy()
        df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "or_yoy": [30.0, 10.0],
                "netprofit_yoy": [40.0, 5.0],
                "roe": [25.0, 8.0],
                # SC-03: _filter_logic 的 with_columns 引用毛利率列（增长质量存疑判据）
                "grossprofit_margin": [35.0, 30.0],
                "gpm_prev": [30.0, 32.0],
                "n_income": [1000.0, 500.0],
            }
        )
        # CRIT-01: 诊断在 base_lf 上求值派生列，需先经 _preprocess_lf 注入 roe_annualized
        # （生产路径由 polars_base._convert_and_filter 注入；直调诊断须构造同形 base_lf）。
        base_lf = s._preprocess_lf(df.lazy(), {"params": {}})
        result_lf = s._filter_logic(base_lf, {"params": {}})
        # 默认参数（rev=20/profit=25/roe=15）下 roe=8 的 000002 被剔除，仍有 000001 → 非空
        assert result_lf.collect().height == 1
        # 拉满参数 → roe=50 全剔除 → 空集
        result_lf_full = s._filter_logic(base_lf, {"params": {"roe_min": 50}})
        assert result_lf_full.collect().height == 0
        msgs = s._diagnose_empty_batch(base_lf, result_lf_full, {"params": {"roe_min": 50}})
        assert len(msgs) == 1
        assert msgs[0].key == "strategy_condition_excludes_all"
        # 逐条件回溯：or_yoy>20 / netprofit_yoy>25 均剩 1 只（000001），年化 roe>50 全剔除 → 报告该条件
        assert msgs[0].params["column"] == "roe_annualized"
        assert msgs[0].params["total"] == 2

    def test_attribution_disabled_returns_empty(self):
        """attribution_enabled=False 的策略不启用空集诊断（如 LargePE 未置 True）。"""
        from strategies.fundamental import LargePEStrategy

        s = LargePEStrategy()
        df = pl.DataFrame({"total_mv": [1.0], "pe_ttm": [5.0]})
        msgs = s._diagnose_empty_batch(df.lazy(), df.lazy(), {"params": {}})
        assert msgs == []

    def test_value_declared_conditions_reflect_params(self):
        """D04-12: ValueStrategy 声明全部参数条件（与 _filter_logic 一致）。"""
        s = ValueStrategy()
        conds = s.declared_conditions({"params": {"pe_min": 8, "pe_max": 12, "pb_max": 2, "dv_min": 3}})
        assert {c.column for c in conds} == {"pe_ttm", "pb", "dv_ttm"}
        assert conds[0].threshold == (8.0, 12.0)
        # D04-10: pb 过滤用 is_between(0, pb_max, closed="right")，归因拆为 gt 0.0 + leq pb_max
        assert [(c.column, c.operator, c.threshold) for c in conds[1:3]] == [
            ("pb", "gt", 0.0),
            ("pb", "leq", 2.0),
        ]
        assert conds[3].threshold == 3.0

    def test_value_empty_batch_diagnoses_dividend_condition(self):
        """D04-12: 空集时定位把候选池砍到 0 的条件。"""
        s = ValueStrategy()
        df = pl.DataFrame({"pe_ttm": [8.0, 10.0], "pb": [1.0, 2.0], "dv_ttm": [3.0, 4.0]})
        msgs = s._diagnose_empty_batch(df.lazy(), df.lazy(), {"params": {"dv_min": 100}})
        assert len(msgs) == 1
        assert msgs[0].key == "strategy_condition_excludes_all"
        assert msgs[0].params["column"] == "dv_ttm"

    def test_dividend_declared_conditions_reflect_params(self):
        """D04-12: DividendStrategy 声明股息率与 SC-02 假高息防护条件。"""
        s = DividendStrategy()
        conds = s.declared_conditions({"params": {"dv_min": 6}})
        assert {c.column for c in conds} == {"dv_ttm", "roe", "or_yoy"}
        assert conds[0].threshold == 6.0
        assert conds[1].threshold == 0.0
        assert conds[2].threshold == -20.0

    def test_dividend_empty_batch_diagnoses_yield_condition(self):
        """D04-12: 高股息策略空集时产出 strategy_condition_excludes_all 告警。"""
        s = DividendStrategy()
        df = pl.DataFrame({"dv_ttm": [5.0, 6.0], "roe": [10.0, 12.0], "or_yoy": [5.0, 8.0]})
        msgs = s._diagnose_empty_batch(df.lazy(), df.lazy(), {"params": {"dv_min": 100}})
        assert len(msgs) == 1
        assert msgs[0].key == "strategy_condition_excludes_all"
        assert msgs[0].params["column"] == "dv_ttm"

    def test_cashflow_declared_conditions_reflect_params(self):
        """D04-12: CashFlowStrategy 声明负债率与年化 ROE 条件。"""
        s = CashFlowStrategy()
        conds = s.declared_conditions({"params": {"debt_max": 40, "roe_min": 12}})
        assert {c.column for c in conds} == {"debt_to_assets", "roe_annualized"}
        assert conds[0].threshold == 40.0
        assert conds[1].threshold == 12.0

    def test_cashflow_empty_batch_diagnoses_debt_condition(self):
        """D04-12: 现金流策略空集时（年化 ROE 列经 _preprocess_lf 注入）产出告警。"""
        s = CashFlowStrategy()
        df = pl.DataFrame({"debt_to_assets": [30.0, 40.0], "roe": [15.0, 20.0]})
        base_lf = s._preprocess_lf(df.lazy(), {"params": {}})
        msgs = s._diagnose_empty_batch(base_lf, base_lf, {"params": {"debt_max": 10}})
        assert len(msgs) == 1
        assert msgs[0].key == "strategy_condition_excludes_all"
        assert msgs[0].params["column"] == "debt_to_assets"


# ============================================================================
# VM _decode_cell — 归因列 JSON 解码与安全降级
# ============================================================================


class TestDecodeCell:
    def test_attribution_column_json_parsed(self):
        raw = json.dumps({"conditions": [], "rank": None})
        assert _decode_cell(ATTRIBUTION_COLUMN, raw) == {"conditions": [], "rank": None}

    def test_attribution_column_already_dict_passthrough(self):
        d = {"conditions": []}
        assert _decode_cell(ATTRIBUTION_COLUMN, d) is d

    def test_attribution_column_invalid_json_returns_none(self):
        assert _decode_cell(ATTRIBUTION_COLUMN, "not-json") is None
        assert _decode_cell(ATTRIBUTION_COLUMN, None) is None

    def test_other_columns_passthrough(self):
        assert _decode_cell("pe_ttm", 6.5) == 6.5
        assert _decode_cell("ts_code", "000001.SZ") == "000001.SZ"

    def test_history_attribution_column_json_parsed(self):
        """D3-09: 历史落库列 filter_attribution 的 JSON 串同样解码。"""
        raw = json.dumps({"conditions": [], "rank": None})
        assert _decode_cell("filter_attribution", raw) == {"conditions": [], "rank": None}

    def test_history_attribution_column_invalid_json_returns_none(self):
        """D3-09: 历史列非法 JSON/缺失同样安全降级为 None。"""
        assert _decode_cell("filter_attribution", "not-json") is None
        assert _decode_cell("filter_attribution", None) is None
