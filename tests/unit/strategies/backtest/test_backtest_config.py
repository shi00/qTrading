"""BacktestConfig 默认值测试"""
# pyright: reportArgumentType=false

import math
from datetime import date, datetime

import polars as pl
import pytest

from strategies.backtest.config import (
    BacktestConfig,
    BacktestResult,
    DataWarning,
    WarningCategory,
)


class TestBacktestConfigDefaults:
    def test_default_stamp_duty_rate_is_auto(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
        )
        assert config.stamp_duty_rate is None

    def test_explicit_stamp_duty_rate(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            stamp_duty_rate=1e-3,
        )
        assert config.stamp_duty_rate == 1e-3

    def test_stamp_duty_rate_zero(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            stamp_duty_rate=0.0,
        )
        assert config.stamp_duty_rate == 0.0

    def test_get_cost_config_stamps_duty_none(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
        )
        cost_config = config.get_cost_config()
        assert cost_config.stamp_duty_rate is None

    def test_get_cost_config_stamps_duty_explicit(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            stamp_duty_rate=5e-4,
        )
        cost_config = config.get_cost_config()
        assert cost_config.stamp_duty_rate == 5e-4

    def test_default_commission_rate(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
        )
        assert config.commission_rate == 3e-4

    def test_default_initial_capital(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
        )
        assert config.initial_capital == 1_000_000.0

    def test_default_preload_max_days(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
        )
        assert config.preload_max_days == 366

    def test_custom_preload_max_days(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            preload_max_days=730,
        )
        assert config.preload_max_days == 730


class TestBacktestConfigValidation:
    def test_validate_valid_config(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
        )
        errors = config.validate()
        assert len(errors) == 0

    def test_validate_invalid_date_range(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 12, 31),
            end_date=date(2023, 1, 1),
        )
        errors = config.validate()
        assert len(errors) == 1
        assert "start_date must be before end_date" in errors[0]

    def test_validate_negative_capital(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            initial_capital=-1000.0,
        )
        errors = config.validate()
        assert len(errors) == 1
        assert "initial_capital must be positive" in errors[0]

    def test_validate_non_finite_capital_rejected(self) -> None:
        """UX-05 对抗检视 MAJOR: inf/nan 必须被 validate 拦截 (<=0 无法排除非有限数)。"""
        for bad in (float("inf"), float("nan")):
            config = BacktestConfig(
                start_date=date(2023, 1, 1),
                end_date=date(2023, 12, 31),
                initial_capital=bad,
            )
            errors = config.validate()
            assert len(errors) == 1
            assert "initial_capital must be positive" in errors[0]

    def test_validate_negative_cost_params_rejected(self) -> None:
        """M18-F2: 负费率参数（commission_min/stamp_duty_rate/transfer_fee_rate/slippage_bps）
        必须在 validate() 拦截——负滑点/负印花税经 get_cost_config 透传后会造成
        买入返现、收益虚增等资金类计算失真。"""
        cases: list[tuple[str, dict]] = [
            ("commission_min must be non-negative", {"commission_min": -1.0}),
            ("stamp_duty_rate must be non-negative", {"stamp_duty_rate": -0.001}),
            ("transfer_fee_rate must be non-negative", {"transfer_fee_rate": -1e-5}),
            ("slippage_bps must be in [0, 10000]", {"slippage_bps": -5.0}),
        ]
        for expected_msg, kwargs in cases:
            config = BacktestConfig(
                start_date=date(2023, 1, 1),
                end_date=date(2023, 12, 31),
                **kwargs,
            )
            errors = config.validate()
            assert len(errors) == 1, f"kwargs={kwargs} 应只触发一条校验错误"
            assert expected_msg in errors[0]

    def test_validate_zero_cost_params_accepted(self) -> None:
        """零费率是合法配置（无摩擦回测），不得被负值校验误伤。"""
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            commission_min=0.0,
            stamp_duty_rate=0.0,
            transfer_fee_rate=0.0,
            slippage_bps=0.0,
        )
        assert config.validate() == []

    def test_validate_preload_max_days_zero(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            preload_max_days=0,
        )
        errors = config.validate()
        assert len(errors) == 1
        assert "preload_max_days must be at least 30" in errors[0]

    def test_validate_preload_max_days_below_minimum(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            preload_max_days=29,
        )
        errors = config.validate()
        assert len(errors) == 1
        assert "preload_max_days must be at least 30" in errors[0]

    def test_validate_preload_max_days_at_minimum(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            preload_max_days=30,
        )
        errors = config.validate()
        assert len(errors) == 0

    @pytest.mark.parametrize(
        ("field", "bad_value", "message"),
        [
            ("rebalance_freq", "quarterly", "rebalance_freq must be one of"),
            ("execution_price", "next_mid", "execution_price must be one of"),
            ("position_sizing", "volatility_weight", "position_sizing must be one of"),
            ("slippage_model", "linear", "slippage_model must be one of"),
        ],
    )
    def test_validate_invalid_enum_rejected(self, field: str, bad_value: str, message: str) -> None:
        """D4-10: 非法枚举不得下游静默回退默认分支，必须在校验阶段拒绝。"""
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            **{field: bad_value},
        )
        errors = config.validate()
        assert len(errors) == 1
        assert message in errors[0]

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("rebalance_freq", "daily"),
            ("rebalance_freq", "weekly"),
            ("rebalance_freq", "monthly"),
            ("rebalance_freq", "signal"),
            ("execution_price", "next_open"),
            ("execution_price", "next_close"),
            ("position_sizing", "equal_weight"),
            ("position_sizing", "market_cap_weight"),
            ("position_sizing", "rank_weighted"),
            ("slippage_model", "fixed_bps"),
            ("slippage_model", "volume_ratio"),
            ("slippage_model", "sqrt_volume"),
        ],
    )
    def test_validate_supported_enum_accepted(self, field: str, value: str) -> None:
        """D4-10: 受支持枚举全集必须通过校验（防止校验集合与 Literal 定义漂移）。"""
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            **{field: value},
        )
        assert config.validate() == []

    @pytest.mark.parametrize("bad_value", [2, 0, -1, 10.0, "10"])
    def test_validate_min_ic_sample_size_invalid_rejected(self, bad_value: object) -> None:
        """D4-10: min_ic_sample_size 必须为 int 且 >= 3（n<3 的秩相关是噪声）。"""
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            min_ic_sample_size=bad_value,
        )
        assert config.validate() == ["min_ic_sample_size must be an integer >= 3"]

    def test_validate_min_ic_sample_size_at_minimum_accepted(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            min_ic_sample_size=3,
        )
        assert config.validate() == []

    def test_validate_delist_recovery_rate_zero(self) -> None:
        """BT-02: delist_recovery_rate 必须 > 0。"""
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            delist_recovery_rate=0.0,
        )
        errors = config.validate()
        assert len(errors) == 1
        assert "delist_recovery_rate must be in (0, 1]" in errors[0]

    def test_validate_delist_recovery_rate_above_one(self) -> None:
        """BT-02: delist_recovery_rate 必须 <= 1。"""
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            delist_recovery_rate=1.5,
        )
        errors = config.validate()
        assert len(errors) == 1
        assert "delist_recovery_rate must be in (0, 1]" in errors[0]

    def test_validate_delist_recovery_rate_default_ok(self) -> None:
        """BT-02: 默认 0.3 落在 (0, 1]，应通过校验。"""
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
        )
        errors = config.validate()
        assert not any("delist_recovery_rate" in e for e in errors)


# BC-01: 参与回测计算的 float 字段与其 validate() 错误消息一一对应。
# NaN 参与大小比较恒为 False，正 inf 也能通过「非负」校验，故必须显式 finite 检查；
# finite 检查并入现有范围分支，保证同一字段只产出一条可定位错误。
_FLOAT_FIELD_ERRORS: list[tuple[str, str]] = [
    ("initial_capital", "initial_capital must be positive"),
    ("risk_free_rate", "risk_free_rate must be finite"),
    ("commission_rate", "commission_rate should be between 0 and 1%"),
    ("commission_min", "commission_min must be non-negative"),
    ("stamp_duty_rate", "stamp_duty_rate must be non-negative"),
    ("transfer_fee_rate", "transfer_fee_rate must be non-negative"),
    ("slippage_bps", "slippage_bps must be in [0, 10000]"),
    ("max_single_weight", "max_single_weight must be in (0, 1]"),
    ("delist_recovery_rate", "delist_recovery_rate must be in (0, 1]"),
    ("cash_reserve_pct", "cash_reserve_pct must be in [0, 1)"),
    ("min_rebalance_delta_pct", "min_rebalance_delta_pct must be in [0, 1)"),
]


def _config_with_float(field: str, value: float) -> BacktestConfig:
    return BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        **{field: value},
    )


class TestBacktestConfigFiniteValidation:
    """BC-01: float 字段的非有限值必须被拦截，且不与范围错误重复上报。"""

    @pytest.mark.parametrize(("field", "message"), _FLOAT_FIELD_ERRORS)
    @pytest.mark.parametrize(
        "bad",
        [float("nan"), float("inf"), float("-inf")],
        ids=["nan", "pos_inf", "neg_inf"],
    )
    def test_non_finite_rejected_with_exactly_one_error(self, field: str, message: str, bad: float) -> None:
        assert _config_with_float(field, bad).validate() == [message]

    @pytest.mark.parametrize(
        ("field", "message"),
        [
            ("initial_capital", "initial_capital must be positive"),
            ("max_single_weight", "max_single_weight must be in (0, 1]"),
            ("delist_recovery_rate", "delist_recovery_rate must be in (0, 1]"),
        ],
    )
    def test_zero_rejected_only_where_semantically_invalid(self, field: str, message: str) -> None:
        assert _config_with_float(field, 0.0).validate() == [message]

    def test_zero_accepted_for_non_negative_fields(self) -> None:
        """合法 0 政策不变：零费率/零预留/零再平衡阈值仍应通过。"""
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            commission_rate=0.0,
            commission_min=0.0,
            stamp_duty_rate=0.0,
            transfer_fee_rate=0.0,
            slippage_bps=0.0,
            cash_reserve_pct=0.0,
            min_rebalance_delta_pct=0.0,
        )
        assert config.validate() == []

    def test_risk_free_rate_zero_and_default_accepted(self) -> None:
        """risk_free_rate 允许 0（无风险利率为零是合法输入），默认 0.02 亦通过。"""
        assert _config_with_float("risk_free_rate", 0.0).validate() == []
        assert _config_with_float("risk_free_rate", 0.02).validate() == []

    def test_inclusive_bounds_accepted(self) -> None:
        config = BacktestConfig(
            start_date=date(2023, 1, 1),
            end_date=date(2023, 12, 31),
            initial_capital=1.0,
            commission_rate=0.01,
            commission_min=0.0,
            stamp_duty_rate=0.0,
            transfer_fee_rate=0.0,
            slippage_bps=0.0,
            max_single_weight=1.0,
            delist_recovery_rate=1.0,
            cash_reserve_pct=0.0,
            min_rebalance_delta_pct=0.0,
        )
        assert config.validate() == []

    @pytest.mark.parametrize(
        ("field", "value", "message"),
        [
            ("commission_rate", -1e-9, "commission_rate should be between 0 and 1%"),
            ("commission_rate", math.nextafter(0.01, math.inf), "commission_rate should be between 0 and 1%"),
            ("commission_min", -1e-9, "commission_min must be non-negative"),
            ("stamp_duty_rate", -1e-9, "stamp_duty_rate must be non-negative"),
            ("transfer_fee_rate", -1e-9, "transfer_fee_rate must be non-negative"),
            ("slippage_bps", -1e-9, "slippage_bps must be in [0, 10000]"),
            ("max_single_weight", math.nextafter(1.0, math.inf), "max_single_weight must be in (0, 1]"),
            ("delist_recovery_rate", math.nextafter(1.0, math.inf), "delist_recovery_rate must be in (0, 1]"),
            ("cash_reserve_pct", -1e-9, "cash_reserve_pct must be in [0, 1)"),
            ("cash_reserve_pct", 1.0, "cash_reserve_pct must be in [0, 1)"),
            ("min_rebalance_delta_pct", -1e-9, "min_rebalance_delta_pct must be in [0, 1)"),
            ("min_rebalance_delta_pct", 1.0, "min_rebalance_delta_pct must be in [0, 1)"),
        ],
    )
    def test_out_of_bounds_rejected_with_exactly_one_error(self, field: str, value: float, message: str) -> None:
        assert _config_with_float(field, value).validate() == [message]


class TestSlippageUpperBound:
    """D12-004: 滑点必须有合理上界，避免卖出调整价为非正后账务失真。"""

    def test_upper_bound_10000_accepted(self) -> None:
        assert _config_with_float("slippage_bps", 10_000.0).validate() == []

    @pytest.mark.parametrize("value", [10_000.0 + 1e-9, 10_001.0, 1e9])
    def test_above_upper_bound_rejected(self, value: float) -> None:
        assert _config_with_float("slippage_bps", value).validate() == ["slippage_bps must be in [0, 10000]"]

    def test_negative_rejected(self) -> None:
        assert _config_with_float("slippage_bps", -1.0).validate() == ["slippage_bps must be in [0, 10000]"]


def _make_result(**overrides) -> BacktestResult:
    """构造 BacktestResult 测试实例，支持覆盖部分字段。"""

    # 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
    # pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
    # 测试行为由测试用例本身验证。

    config = overrides.pop("config", None) or BacktestConfig(
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 31),
        initial_capital=1_000_000.0,
        execution_price="next_open",
        allow_limit_up_buy=False,
        allow_limit_down_sell=False,
        slippage_model="fixed_bps",
    )
    defaults = dict(
        config=config,
        strategy_name="test_strategy",
        params_snapshot={"param1": "value1"},
        nav_curve=pl.DataFrame({"trade_date": [date(2024, 1, 1)], "nav": [1_000_000.0]}),
        daily_returns=pl.Series([0.0]),
        benchmark_returns=pl.Series([0.0]),
        trades=pl.DataFrame(),
        positions=pl.DataFrame(),
        skipped_orders=pl.DataFrame(),
        metrics={"total_return": 0.01, "sharpe_ratio": 1.5},
        ic_series=pl.Series([0.02]),
        ic_dates=pl.Series(dtype=pl.Date),
        period_stats=pl.DataFrame(),
        data_warnings=(),
        failed_signal_dates=(),
        run_id="test_run_001",
        executed_at=datetime(2024, 1, 31, 12, 0, 0),
        duration_ms=1000,
    )
    defaults.update(overrides)
    return BacktestResult(**defaults)


class TestBacktestResultToPersistDict:
    """Task 6.10: BacktestResult.to_persist_dict() 持久化字典生成。"""

    def test_to_persist_dict_contains_all_required_fields(self) -> None:
        result = _make_result()
        d = result.to_persist_dict()
        expected_keys = {
            "run_id",
            "strategy_name",
            "params_snapshot",
            "start_date",
            "end_date",
            "initial_capital",
            "metrics",
            "nav_curve",
            "trades",
            "period_stats",
            "duration_ms",
            "execution_price",
            "allow_limit_up_buy",
            "allow_limit_down_sell",
            "slippage_model",
        }
        assert expected_keys.issubset(set(d.keys()))

    def test_to_persist_dict_excludes_app_version(self) -> None:
        """app_version 由调用方（BacktestService）补充，不应出现在结果字典中。"""
        result = _make_result()
        d = result.to_persist_dict()
        assert "app_version" not in d

    def test_to_persist_dict_flattens_config_fields(self) -> None:
        """config 中的字段应被平铺到顶层，而非嵌套在 config 子字典中。"""
        result = _make_result()
        d = result.to_persist_dict()
        assert d["start_date"] == result.config.start_date
        assert d["end_date"] == result.config.end_date
        assert d["initial_capital"] == result.config.initial_capital
        assert d["execution_price"] == result.config.execution_price
        assert d["allow_limit_up_buy"] == result.config.allow_limit_up_buy
        assert d["allow_limit_down_sell"] == result.config.allow_limit_down_sell
        assert d["slippage_model"] == result.config.slippage_model
        assert "config" not in d

    def test_to_persist_dict_references_result_attributes(self) -> None:
        """顶层结果字段应直接引用 BacktestResult 属性。"""
        result = _make_result()
        d = result.to_persist_dict()
        assert d["run_id"] == result.run_id
        assert d["strategy_name"] == result.strategy_name
        # D1-m3: params_snapshot 为并入 delist_recovery_rate 后的新 dict，不再与结果引用同一对象；
        # 保留原策略参数内容由 test_to_persist_dict_embeds_recovery_rate 覆盖。
        assert d["params_snapshot"]["param1"] == result.params_snapshot["param1"]
        assert d["metrics"] is result.metrics
        # 005-D05-11: nav_curve 落库载荷为附加 benchmark_return 列后的副本，不再同一对象；
        # 净值列内容一致性由 TestNavCurveBenchmarkPersistence 覆盖。
        assert d["nav_curve"]["nav"].to_list() == result.nav_curve["nav"].to_list()
        assert d["trades"] is result.trades
        assert d["period_stats"] is result.period_stats
        assert d["duration_ms"] == result.duration_ms

    def test_to_persist_dict_embeds_recovery_rate_in_params_snapshot(self) -> None:
        """D1-m3: delist_recovery_rate 并入 params_snapshot 落库（JSONB，免迁移），
        使历史回测可复现该退市回收率假设；原策略参数不被覆盖。"""
        result = _make_result(
            config=BacktestConfig(
                start_date=date(2024, 1, 1),
                end_date=date(2024, 1, 31),
                delist_recovery_rate=0.15,
            )
        )
        d = result.to_persist_dict()
        assert d["params_snapshot"]["delist_recovery_rate"] == 0.15
        assert d["params_snapshot"]["param1"] == "value1"

    def test_to_persist_dict_embeds_config_json(self) -> None:
        """BT-03: config_json 全量快照包含完整 BacktestConfig（含 date 等不可平铺字段）。"""
        result = _make_result()
        d = result.to_persist_dict()
        cfg = d["config_json"]
        assert cfg is not None
        assert cfg["start_date"] == result.config.start_date
        assert cfg["end_date"] == result.config.end_date
        assert cfg["initial_capital"] == result.config.initial_capital
        assert cfg["rebalance_freq"] == result.config.rebalance_freq
        assert cfg["benchmark_code"] == result.config.benchmark_code
        assert cfg["risk_free_rate"] == result.config.risk_free_rate

    def test_to_persist_dict_embeds_quality_json(self) -> None:
        """BT-03: quality_json 快照包含可信度元数据，供列表/详情区分干净与带警告回测。"""
        result = _make_result(
            data_warnings=("suspend_data_absent: ...",),
            failed_signal_dates=({"signal_date": "2024-01-02"},),
            delist_liquidation_count=2,
            delist_loss_amount=150.5,
            has_real_score=False,
            real_score_ratio=0.0,
        )
        d = result.to_persist_dict()
        q = d["quality_json"]
        assert q is not None
        assert q["data_warnings"] == ["suspend_data_absent: ..."]
        assert q["failed_signal_dates"] == [{"signal_date": "2024-01-02"}]
        assert q["skipped_order_count"] == 0
        assert q["delist_liquidation_count"] == 2
        assert q["delist_loss_amount"] == 150.5
        assert q["has_real_score"] is False
        # MINOR-02: 独立打分占比随可信度元数据落库。
        assert q["real_score_ratio"] == 0.0

    def test_to_persist_dict_quality_json_skipped_order_count(self) -> None:
        """BT-03: skipped_order_count 取 skipped_orders 行数（非空 DataFrame）。"""
        result = _make_result(
            skipped_orders=pl.DataFrame({"ts_code": ["000001.SZ"], "reason": ["up_limit"]}),
        )
        d = result.to_persist_dict()
        assert d["quality_json"]["skipped_order_count"] == 1

    def test_to_persist_dict_quality_json_extra_metrics(self) -> None:
        """D05-10: 6 项无独立列诊断指标必须随 quality_json 完整落库。"""
        result = _make_result(
            metrics={
                "avg_invested_pct": 0.65,
                "min_invested_pct": 0.3,
                "cash_drag_days": 12,
                "empty_signal_days": 3,
                "ic_valid_days": 20.0,
                "ic_median_n": 42.0,
            },
        )
        extra = result.to_persist_dict()["quality_json"]["extra_metrics"]
        assert extra == {
            "avg_invested_pct": 0.65,
            "min_invested_pct": 0.3,
            "cash_drag_days": 12,
            "empty_signal_days": 3,
            "ic_valid_days": 20.0,
            "ic_median_n": 42.0,
        }

    def test_to_persist_dict_extra_metrics_missing_keys_are_none(self) -> None:
        """D05-10 / R21: metrics 缺诊断指标时写 None，不得填 0 伪装「无闲置 / 无 IC」。"""
        result = _make_result()
        extra = result.to_persist_dict()["quality_json"]["extra_metrics"]
        assert set(extra) == {
            "avg_invested_pct",
            "min_invested_pct",
            "cash_drag_days",
            "empty_signal_days",
            "ic_valid_days",
            "ic_median_n",
        }
        assert all(value is None for value in extra.values())

    def test_to_persist_dict_quality_json_skipped_reason_counts(self) -> None:
        """D05-10: 跳单按 reason 聚合计数落库。"""
        result = _make_result(
            skipped_orders=pl.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "reason": ["up_limit", "up_limit", "suspended"],
                }
            ),
        )
        counts = result.to_persist_dict()["quality_json"]["skipped_reason_counts"]
        assert counts == {"up_limit": 2, "suspended": 1}

    def test_to_persist_dict_skipped_reason_counts_empty_is_empty_dict(self) -> None:
        """D05-10: 无跳单是「已知为空」，落空 dict 而非 None。"""
        counts = _make_result().to_persist_dict()["quality_json"]["skipped_reason_counts"]
        assert counts == {}

    def test_to_persist_dict_skipped_reason_counts_missing_reason_is_none(self) -> None:
        """D05-10 / R21: 有跳单但缺 reason 列时原因未知，写 None 而非 {}。"""
        result = _make_result(skipped_orders=pl.DataFrame({"ts_code": ["000001.SZ"]}))
        counts = result.to_persist_dict()["quality_json"]["skipped_reason_counts"]
        assert counts is None

    def test_to_persist_dict_excludes_no_persist_column_flatten_fields(self) -> None:
        """BT-09: to_persist_dict 不得含无落库列的平铺配置字段（历史死代码 on_empty_signal）。

        on_empty_signal 等配置已由 config_json（asdict 完整快照）承载；平铺键若保留，
        读代码者会误判「无信号处理方式可追溯」——实际 _save_upsert 按 ORM 列取列，
        多余键被静默忽略。此处断言无落库列名的平铺字段不存在，与 DAO/模型列一致。
        """
        result = _make_result()
        d = result.to_persist_dict()
        assert "on_empty_signal" not in d
        # config_json 仍承载完整配置（含 on_empty_signal），保证可复现性不被破坏
        assert d["config_json"]["on_empty_signal"] == result.config.on_empty_signal


def _dw(warning_type: str, category: str | None = None) -> DataWarning:
    """构造 DataWarning 辅助：默认不传 category，验证 __post_init__ 解析。"""
    kwargs: dict[str, object] = {
        "warning_type": warning_type,
        "start_date": "2024-01-01",
        "end_date": "2024-01-31",
        "affected_stock_count": 1,
        "error_message": "test",
    }
    if category is not None:
        kwargs["category"] = category
    return DataWarning(**kwargs)


class TestWarningCategory:
    """MAJOR-01: DataWarning.category 类型化 + WarningCategory.category_of 解析一正一邪。"""

    def test_datawarning_omits_category_resolves_from_map(self) -> None:
        """未显式传 category → __post_init__ 按 warning_type 解析（data_quality）。"""
        w = _dw("suspend_data_absent")
        assert w.category == "data_quality"

    def test_datawarning_explicit_category_overrides_map(self) -> None:
        """显式传 category → 以显式值为准（性能路径不升级级别）。"""
        w = _dw("preload_range_too_wide", category=WarningCategory.PERFORMANCE_PATH)
        assert w.category == "performance_path"

    def test_datawarning_unknown_type_falls_back_fail_closed(self) -> None:
        """未知 warning_type → 回退 data_quality（fail-closed，R21）。"""
        w = _dw("some_future_type")
        assert w.category == "data_quality"

    def test_category_of_parses_legacy_bracket_prefix(self) -> None:
        """历史落库字符串 '[range_quality_gaps] ...' → data_quality。"""
        assert WarningCategory.category_of("[range_quality_gaps] 区间缺口") == "data_quality"
        assert WarningCategory.category_of("[preload_range_too_wide] 超宽") == "performance_path"

    def test_category_of_parses_fail_closed_phrase_and_unknown_none(self) -> None:
        """无 [type] 前缀：真实异常关键词 fail-closed；旧撮合噪音 → None（非 unreliable）。"""
        assert WarningCategory.category_of("suspend_data_absent: 600001") == "data_quality"
        assert WarningCategory.category_of("600001 valued at last known price for 30 days") == "data_quality"
        assert WarningCategory.category_of("some legacy skip noise") is None

    def test_category_of_persist_failed_prefix_is_system(self) -> None:
        """D1: services 层追加的裸字符串 'persist_failed: ...' → system（前缀锚定）。

        payload 为任意异常文本，若含 benchmark / suspension 等 data_quality 关键词，
        也绝不能落入子串白名单被误判为 unreliable（否则产生新的误报）。
        """
        assert WarningCategory.category_of("persist_failed: db down") == "system"
        assert WarningCategory.category_of("persist_failed: null value in column benchmark_code") == "system"
        assert WarningCategory.category_of("persist_failed: 600001 suspension data") == "system"

    def test_category_of_structual_uses_field(self) -> None:
        """结构化 DataWarning → 直接用 .category 字段。"""
        assert WarningCategory.category_of(_dw("portfolio_wiped_out", category="termination")) == "termination"

    def test_delisting_asof_approximation_category_and_legacy_prefix(self) -> None:
        """R24: 当期近似 warning_type → asof_approximation（方法学声明，不升级级别）。

        兼容结构化 DataWarning 与经持久化 round-trip 的 '[delisting_asof_approximation] ...' 字符串。
        """
        assert _dw("delisting_asof_approximation").category == "asof_approximation"
        assert (
            WarningCategory.category_of("[delisting_asof_approximation] 2024-01-01-2024-12-31: 口径近似")
            == "asof_approximation"
        )

    def test_trade_dates_truncated_category_and_persist_round_trip(self) -> None:
        """M-STRAT-04: 交易日历缩窄告警 → data_quality（unreliable 链路）。

        兼容结构化 DataWarning 与经持久化 round-trip 的 '[trade_dates_truncated] ...'
        落库串（__str__ 序列化后 category_of 解析），保证告警的可信度元数据不因
        落库边界丢失（R21 BT-03：已知不可信不得伪装成无信息）。
        """
        assert _dw("trade_dates_truncated").category == "data_quality"
        assert WarningCategory.category_of(str(_dw("trade_dates_truncated"))) == "data_quality"

    def test_range_quality_unverified_category_and_persist_round_trip(self) -> None:
        """UIR-F11-005 / R21: 区间覆盖未核实 → data_quality（未知按不可信处理）。

        兼容结构化 DataWarning 与经持久化 round-trip 的 '[range_quality_coverage_unverified] ...'
        字符串：质量未知信号不得在落库边界丢失（R21 BT-03）。
        """
        assert _dw("range_quality_coverage_unverified").category == "data_quality"
        assert WarningCategory.category_of(str(_dw("range_quality_coverage_unverified"))) == "data_quality"
        # quality_json 落库：未知信号必须实际出现在持久化载荷中（不得在落库边界丢失）
        persisted = _make_result(data_warnings=(_dw("range_quality_coverage_unverified"),)).to_persist_dict()
        assert any(
            w.startswith("[range_quality_coverage_unverified]") for w in persisted["quality_json"]["data_warnings"]
        )

    def test_to_persist_serializes_datawarning_as_str(self) -> None:
        """to_persist_dict 对 DataWarning 统一按 str(w) 落库，保留 [type] 前缀。"""
        result = _make_result(data_warnings=(_dw("suspend_data_absent"),))
        d = result.to_persist_dict()
        assert d["quality_json"]["data_warnings"] == [
            "[suspend_data_absent] 2024-01-01-2024-01-31: 1 stocks affected. test"
        ]


# BC-02: 未知类别的 fail-closed 语义（R21）—— 未知 [type] 前缀 / 空值 / 未识别
# category 必须归入明确的 UNKNOWN_NOT_VERIFIED（data_usable=False），不得返回
# None（既不是「已知告警」也不是「无告警」，会被消费方静默降级）。
class TestWarningCategoryFailClosed:
    def test_unknown_bracket_prefix_is_fail_closed_not_none(self) -> None:
        """未知 [type]（含旧版本新增类别）不得返回 None 静默丢失类型。"""
        assert WarningCategory.UNKNOWN_NOT_VERIFIED == WarningCategory.DATA_QUALITY
        assert WarningCategory.category_of("[unknown] 未知类别") == WarningCategory.UNKNOWN_NOT_VERIFIED
        assert WarningCategory.category_of("[future_type_v99] 旧版本新增类别") == WarningCategory.UNKNOWN_NOT_VERIFIED

    @pytest.mark.parametrize("raw", ["", "   ", "\n\t "], ids=["empty", "spaces", "whitespace"])
    def test_empty_value_is_unknown_not_verified(self, raw: str) -> None:
        assert WarningCategory.category_of(raw) == WarningCategory.UNKNOWN_NOT_VERIFIED

    @pytest.mark.parametrize(
        "raw",
        ["[]", "[unterminated", "[] trailing", "[ ]"],
        ids=["empty_type", "unterminated", "empty_type_trailing", "blank_type"],
    )
    def test_malformed_bracket_is_unknown_not_verified(self, raw: str) -> None:
        assert WarningCategory.category_of(raw) == WarningCategory.UNKNOWN_NOT_VERIFIED

    def test_known_prefix_case_behavior_unchanged(self) -> None:
        """已知前缀大小写行为不变：精确小写命中已知类别，大小写不符按未知 fail-closed。"""
        assert WarningCategory.category_of("[suspend_data_absent] x") == "data_quality"
        assert WarningCategory.category_of("[SUSPEND_DATA_ABSENT] x") == WarningCategory.UNKNOWN_NOT_VERIFIED
        assert WarningCategory.category_of("[Suspend_Data_Absent] x") == WarningCategory.UNKNOWN_NOT_VERIFIED

    def test_unknown_category_string_or_int_fails_closed(self) -> None:
        """显式 category 为未知字符串 / 非字符串时按未核实处理，不保留非法值。"""
        assert _dw("suspend_data_absent", category="not_a_category").category == WarningCategory.UNKNOWN_NOT_VERIFIED
        assert _dw("suspend_data_absent", category="").category == WarningCategory.UNKNOWN_NOT_VERIFIED
        assert _dw("suspend_data_absent", category=123).category == WarningCategory.UNKNOWN_NOT_VERIFIED  # type: ignore[arg-type]  # 对抗性用例：运行期非法类型

    @pytest.mark.parametrize("warning_type", sorted(WarningCategory._TYPE_TO_CATEGORY))
    def test_known_persist_restore_round_trip(self, warning_type: str) -> None:
        """已知类别落库串（str(w)）恢复后 category 不变，不得在持久化边界丢失。"""
        warning = _dw(warning_type)
        assert WarningCategory.category_of(str(warning)) == warning.category

    def test_unknown_type_persist_restore_round_trip_keeps_type(self) -> None:
        """未知 warning_type 落库保留 [type] 前缀，恢复时 fail-closed 而非 None。"""
        warning = _dw("future_unknown_type")
        result = _make_result(data_warnings=(warning,)).to_persist_dict()
        persisted = result["quality_json"]["data_warnings"]
        assert persisted == [str(warning)]
        assert persisted[0].startswith("[future_unknown_type]")
        assert WarningCategory.category_of(persisted[0]) == WarningCategory.UNKNOWN_NOT_VERIFIED

    def test_value_with_newline_and_brackets_not_silently_lost(self) -> None:
        """error_message 含换行 / 中括号时，[type] 前缀仍决定类别，不得静默降级。"""
        warning = DataWarning(
            warning_type="suspend_data_absent",
            start_date="2024-01-01",
            end_date="2024-01-31",
            affected_stock_count=1,
            error_message="line1\n[not_a_type] line2 ] tail",
        )
        assert WarningCategory.category_of(str(warning)) == "data_quality"
        unknown = DataWarning(
            warning_type="future_unknown_type",
            start_date="2024-01-01",
            end_date="2024-01-31",
            affected_stock_count=1,
            error_message="line1\n[x] tail ]",
        )
        assert WarningCategory.category_of(str(unknown)) == WarningCategory.UNKNOWN_NOT_VERIFIED


class TestAuxTableFetchFailedCategory:
    """005-D05-05 / R21：辅助表逐日兜底失败 → data_quality（不再伪装成慢路径提示）。"""

    RAW = "[aux_table_fetch_failed] top_list: read timeout. Daily fetch failed; table unavailable."

    def test_bracket_prefix_maps_to_data_quality(self) -> None:
        assert WarningCategory.category_of(self.RAW) == WarningCategory.DATA_QUALITY
        assert WarningCategory._TYPE_TO_CATEGORY["aux_table_fetch_failed"] == WarningCategory.DATA_QUALITY

    def test_legacy_phrase_without_bracket_fails_closed_to_data_quality(self) -> None:
        """无括号历史/手工拼接串经关键词白名单兜底，不得落回 None（= 非 unreliable）。"""
        assert WarningCategory.category_of("aux_table_fetch_failed: top_list: read timeout") == (
            WarningCategory.DATA_QUALITY
        )

    def test_structured_warning_and_persisted_round_trip_keep_data_quality(self) -> None:
        warning = _dw("aux_table_fetch_failed")
        assert warning.category == WarningCategory.DATA_QUALITY

        persisted = _make_result(data_warnings=(warning,)).to_persist_dict()["quality_json"]["data_warnings"]
        assert persisted == [str(warning)]
        assert WarningCategory.category_of(persisted[0]) == WarningCategory.DATA_QUALITY

    def test_preload_stage_slow_path_warning_unchanged(self) -> None:
        assert WarningCategory.category_of("[range_preload_failed] 2024-01-02: slow") == (
            WarningCategory.PERFORMANCE_PATH
        )
        assert WarningCategory.category_of("range_preload_failed:top_list: x") == WarningCategory.PERFORMANCE_PATH


class TestBacktestResultCredibilityFlag:
    """005-D05-11：把「是否存在可信度告警」的判定从 data 层上移到策略层。

    列表页此前以「data_warnings 是否为空」判定，纯 performance_path（慢路径）
    提示也会被标成「带警告」，而详情页 `_assess_credibility` 判 ok —— 同一记录两种
    口径。本属性按 category 收敛到与详情页一致的 unreliable 判据。
    """

    def test_performance_path_only_is_not_credibility_warning(self) -> None:
        result = _make_result(data_warnings=(_dw("preload_range_too_wide"),))
        assert result.has_credibility_warnings is False
        assert result.to_persist_dict()["quality_json"]["has_credibility_warnings"] is False

    def test_data_quality_warning_is_credibility_warning(self) -> None:
        result = _make_result(data_warnings=(_dw("suspend_data_absent"),))
        assert result.has_credibility_warnings is True
        assert result.to_persist_dict()["quality_json"]["has_credibility_warnings"] is True

    def test_termination_warning_is_credibility_warning(self) -> None:
        result = _make_result(data_warnings=(_dw("portfolio_wiped_out"),))
        assert result.has_credibility_warnings is True

    def test_asof_approximation_is_not_credibility_warning(self) -> None:
        """R24 当期近似属方法学声明，与详情页一致：不升级可信度级别。"""
        result = _make_result(data_warnings=(_dw("delisting_asof_approximation"),))
        assert result.has_credibility_warnings is False

    def test_failed_signal_dates_alone_marks_credibility_warning(self) -> None:
        """data_warnings 为空但存在失败交易日 → 曲线有平坦段，必须判为带告警。"""
        result = _make_result(failed_signal_dates=({"date": "2024-01-02", "error": "db down"},))
        assert result.has_credibility_warnings is True
        assert result.to_persist_dict()["quality_json"]["has_credibility_warnings"] is True

    def test_legacy_noise_string_is_not_credibility_warning(self) -> None:
        """无 [type] 前缀的历史旧撮合噪音 → category None，与详情页一致不计入。"""
        result = _make_result(data_warnings=("some legacy skip noise",))
        assert result.has_credibility_warnings is False

    def test_mixed_warnings_follow_credibility_category(self) -> None:
        result = _make_result(data_warnings=(_dw("preload_range_too_wide"), _dw("range_quality_gaps")))
        assert result.has_credibility_warnings is True


class TestNavCurveBenchmarkPersistence:
    """005-D05-11：nav_curve 落库时附 benchmark_return 列（R21 BT-03 基线曲线不蒸发）。"""

    def test_nav_curve_carries_benchmark_return_column(self) -> None:
        result = _make_result(
            nav_curve=pl.DataFrame(
                {"trade_date": [date(2024, 1, 1), date(2024, 1, 2)], "nav": [1.0, 1.01]},
            ),
            benchmark_returns=pl.Series([0.001, 0.002]),
        )

        persisted = result.to_persist_dict()["nav_curve"]

        assert persisted["benchmark_return"].to_list() == [0.001, 0.002]
        assert persisted["nav"].to_list() == [1.0, 1.01]
        # 副本语义：结果对象自身的 nav_curve 不被就地改写
        assert "benchmark_return" not in result.nav_curve.columns

    def test_nav_curve_benchmark_null_values_preserved(self) -> None:
        """基准缺失日为 null（引擎 D1-M1），落库仍为 null，不得填 0.0。"""
        result = _make_result(
            nav_curve=pl.DataFrame(
                {"trade_date": [date(2024, 1, 1), date(2024, 1, 2)], "nav": [1.0, 1.01]},
            ),
            benchmark_returns=pl.Series([0.001, None], dtype=pl.Float64),
        )

        assert result.to_persist_dict()["nav_curve"]["benchmark_return"].to_list() == [0.001, None]

    def test_empty_nav_curve_not_extended(self) -> None:
        """取消/空结果：nav_curve 为空表时不得强行加列（无行可对齐）。"""
        result = _make_result(
            nav_curve=pl.DataFrame(),
            benchmark_returns=pl.Series([], dtype=pl.Float64),
        )

        persisted = result.to_persist_dict()["nav_curve"]

        assert persisted.is_empty()
        assert "benchmark_return" not in persisted.columns

    def test_length_mismatch_writes_null_column(self) -> None:
        """行数不一致时不得错位拼接，也不得静默丢列：写同高度全 null 列（未知）。"""
        result = _make_result(
            nav_curve=pl.DataFrame(
                {"trade_date": [date(2024, 1, 1), date(2024, 1, 2)], "nav": [1.0, 1.01]},
            ),
            benchmark_returns=pl.Series([0.001]),
        )

        assert result.to_persist_dict()["nav_curve"]["benchmark_return"].to_list() == [None, None]

    def test_non_series_benchmark_returns_writes_null_column(self) -> None:
        """契约外类型（非 Series，无法逐行对齐）同样按未知处理，不得抛错。"""
        result = _make_result(
            nav_curve=pl.DataFrame(
                {"trade_date": [date(2024, 1, 1), date(2024, 1, 2)], "nav": [1.0, 1.01]},
            ),
            benchmark_returns=pl.DataFrame(),
        )

        assert result.to_persist_dict()["nav_curve"]["benchmark_return"].to_list() == [None, None]

    def test_nav_curve_already_having_benchmark_column_is_untouched(self) -> None:
        """已带 benchmark_return 列的 nav_curve 不重复覆盖（幂等）。"""
        nav_curve = pl.DataFrame(
            {"trade_date": [date(2024, 1, 1)], "nav": [1.0], "benchmark_return": [0.5]},
        )
        result = _make_result(nav_curve=nav_curve, benchmark_returns=pl.Series([0.001]))

        assert result.to_persist_dict()["nav_curve"]["benchmark_return"].to_list() == [0.5]
