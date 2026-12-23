"""BacktestStrategyAdapter 单元测试"""
# pyright: reportArgumentType=false

import logging
from datetime import date

import pandas as pd
import polars as pl
import pytest

from core.i18n import Message
from strategies.backtest.adapter import BacktestRequiredDataError, BacktestStrategyAdapter
from strategies.base_strategy import BaseStrategy
from strategies.market import (
    BlockTradeStrategy,
    InstitutionalStrategy,
    NorthboundFlowStrategy,
    NorthboundHoldingStrategy,
)

pytestmark = pytest.mark.unit


class MockStrategy(BaseStrategy):
    """用于测试的 Mock 策略"""

    # 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
    # pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
    # 测试行为由测试用例本身验证。

    required_context_keys = ("screening_data",)
    required_tables = ("daily_quotes",)

    def __init__(self):
        super().__init__("mock_strategy", "Mock Strategy for Testing")

    async def filter(self, context):
        return pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "close": [10.0, 20.0],
            }
        )


class TestBacktestStrategyAdapter:
    @pytest.fixture
    def adapter(self) -> BacktestStrategyAdapter:
        return BacktestStrategyAdapter()

    @pytest.fixture
    def mock_strategy(self) -> MockStrategy:
        return MockStrategy()

    @pytest.mark.asyncio
    async def test_adapter_checks_dependencies(
        self,
        adapter: BacktestStrategyAdapter,
        mock_strategy: MockStrategy,
    ) -> None:
        context = {
            "trade_date": date(2024, 1, 1),
            "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
        }

        result = await adapter.generate_signal(
            strategy=mock_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert isinstance(result, pl.DataFrame)

    @pytest.mark.asyncio
    async def test_adapter_handles_unready_status(
        self,
        adapter: BacktestStrategyAdapter,
        mock_strategy: MockStrategy,
    ) -> None:
        context = {
            "trade_date": date(2024, 1, 1),
        }

        result = await adapter.generate_signal(
            strategy=mock_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert isinstance(result, pl.DataFrame)
        assert result.is_empty()

    @pytest.mark.asyncio
    async def test_adapter_handles_degraded_status(
        self,
        adapter: BacktestStrategyAdapter,
        mock_strategy: MockStrategy,
    ) -> None:
        context = {
            "trade_date": date(2024, 1, 1),
            "screening_data": pd.DataFrame(),
        }

        result = await adapter.generate_signal(
            strategy=mock_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert isinstance(result, pl.DataFrame)

    @pytest.mark.asyncio
    async def test_adapter_normalizes_output_schema(
        self,
        adapter: BacktestStrategyAdapter,
        mock_strategy: MockStrategy,
    ) -> None:
        context = {
            "trade_date": date(2024, 1, 1),
            "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
        }

        result = await adapter.generate_signal(
            strategy=mock_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        expected_columns = [
            "signal_date",
            "execution_date",
            "ts_code",
            "score",
            "signal_rank",
            "has_real_score",
            "reason",
        ]
        for col in expected_columns:
            assert col in result.columns

    @pytest.mark.asyncio
    async def test_adapter_handles_strategy_exception(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class FailingStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("failing_strategy", "Failing Strategy")

            async def filter(self, context):
                raise ValueError("Strategy failed")

        failing_strategy = FailingStrategy()
        context = {
            "trade_date": date(2024, 1, 1),
        }

        with pytest.raises(ValueError, match="Strategy failed"):
            await adapter.generate_signal(
                strategy=failing_strategy,
                context=context,
                signal_date=date(2024, 1, 1),
                execution_date=date(2024, 1, 2),
            )

    @pytest.mark.asyncio
    async def test_adapter_handles_empty_result(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class EmptyResultStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("empty_strategy", "Empty Result Strategy")

            async def filter(self, context):
                return pd.DataFrame()

        empty_strategy = EmptyResultStrategy()
        context = {
            "trade_date": date(2024, 1, 1),
        }

        result = await adapter.generate_signal(
            strategy=empty_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert isinstance(result, pl.DataFrame)
        assert result.is_empty()

    @pytest.mark.asyncio
    async def test_adapter_assigns_rank_by_order(
        self,
        adapter: BacktestStrategyAdapter,
        mock_strategy: MockStrategy,
    ) -> None:
        context = {
            "trade_date": date(2024, 1, 1),
            "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
        }

        result = await adapter.generate_signal(
            strategy=mock_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        if not result.is_empty() and "signal_rank" in result.columns:
            ranks = result["signal_rank"].to_list()
            assert len(set(ranks)) == len(ranks)

    @pytest.mark.asyncio
    async def test_adapter_with_polars_output(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class PolarsStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("polars_strategy", "Polars Strategy")

            async def filter(self, context):
                return pl.DataFrame(
                    {
                        "ts_code": ["000001.SZ", "000002.SZ"],
                        "close": [10.0, 20.0],
                    }
                )

        polars_strategy = PolarsStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=polars_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert isinstance(result, pl.DataFrame)
        assert len(result) == 2
        assert "ts_code" in result.columns
        assert result["ts_code"].to_list() == ["000001.SZ", "000002.SZ"]

    @pytest.mark.asyncio
    async def test_adapter_with_score_column(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class ScoreStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("score_strategy", "Score Strategy")

            async def filter(self, context):
                return pd.DataFrame(
                    {
                        "ts_code": ["000001.SZ", "000002.SZ"],
                        "score": [0.8, 0.6],
                    }
                )

        score_strategy = ScoreStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=score_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert "score" in result.columns
        scores = result["score"].to_list()
        assert scores == [0.8, 0.6]

    @pytest.mark.asyncio
    async def test_adapter_assigns_rank_by_score_desc(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        """M10-001/M10-002 契约：score 高的行应获得大 rank（rank 大=信号强）。

        策略返回未按 score 排序的 DataFrame，adapter 应按 score 降序排序后赋 rank，
        消除"策略返回 DataFrame 已排序"的隐式假设。
        """

        class UnsortedScoreStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("unsorted_score_strategy", "Unsorted Score Strategy")

            async def filter(self, context):
                # 故意打乱顺序：score 0.9 在中间，0.5 在最前，0.7 在最后
                return pd.DataFrame(
                    {
                        "ts_code": ["000003.SZ", "000001.SZ", "000002.SZ"],
                        "score": [0.5, 0.9, 0.7],
                    }
                )

        unsorted_strategy = UnsortedScoreStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=unsorted_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        # 按 score 降序后：000001.SZ(0.9) rank=3, 000002.SZ(0.7) rank=2, 000003.SZ(0.5) rank=1
        rank_by_code = {row["ts_code"]: row["signal_rank"] for row in result.to_dicts()}
        assert rank_by_code["000001.SZ"] == 3  # score 0.9 最高 → rank 3 最大
        assert rank_by_code["000002.SZ"] == 2  # score 0.7 中间 → rank 2
        assert rank_by_code["000003.SZ"] == 1  # score 0.5 最低 → rank 1 最小

    @pytest.mark.asyncio
    async def test_adapter_with_signal_score_column(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class SignalScoreStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("signal_score_strategy", "Signal Score Strategy")

            async def filter(self, context):
                return pd.DataFrame(
                    {
                        "ts_code": ["000001.SZ"],
                        "signal_score": [0.9],
                    }
                )

        signal_score_strategy = SignalScoreStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=signal_score_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert "score" in result.columns
        assert result["score"].to_list() == [0.9]

    @pytest.mark.asyncio
    async def test_adapter_with_reason_column(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class ReasonStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("reason_strategy", "Reason Strategy")

            async def filter(self, context):
                return pd.DataFrame(
                    {
                        "ts_code": ["000001.SZ"],
                        "reason": ["技术指标突破"],
                    }
                )

        reason_strategy = ReasonStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=reason_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert "reason" in result.columns
        assert result["reason"].to_list() == ["技术指标突破"]

    @pytest.mark.asyncio
    async def test_adapter_with_signal_reason_column(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class SignalReasonStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("signal_reason_strategy", "Signal Reason Strategy")

            async def filter(self, context):
                return pd.DataFrame(
                    {
                        "ts_code": ["000001.SZ"],
                        "signal_reason": ["基本面改善"],
                    }
                )

        signal_reason_strategy = SignalReasonStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=signal_reason_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert "reason" in result.columns
        assert result["reason"].to_list() == ["基本面改善"]

    @pytest.mark.asyncio
    async def test_adapter_with_note_column(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class NoteStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("note_strategy", "Note Strategy")

            async def filter(self, context):
                return pd.DataFrame(
                    {
                        "ts_code": ["000001.SZ"],
                        "note": ["备注信息"],
                    }
                )

        note_strategy = NoteStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=note_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert "reason" in result.columns
        assert result["reason"].to_list() == ["备注信息"]

    @pytest.mark.asyncio
    async def test_adapter_missing_ts_code_column(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class MissingTsCodeStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("missing_ts_code_strategy", "Missing TsCode Strategy")

            async def filter(self, context):
                return pd.DataFrame(
                    {
                        "close": [10.0],
                    }
                )

        missing_ts_code_strategy = MissingTsCodeStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=missing_ts_code_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert isinstance(result, pl.DataFrame)
        assert result.is_empty()

    @pytest.mark.asyncio
    async def test_adapter_missing_ts_code_polars(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class MissingTsCodePolarsStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("missing_ts_code_polars_strategy", "Missing TsCode Polars Strategy")

            async def filter(self, context):
                return pl.DataFrame(
                    {
                        "close": [10.0],
                    }
                )

        missing_ts_code_polars_strategy = MissingTsCodePolarsStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=missing_ts_code_polars_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert isinstance(result, pl.DataFrame)
        assert result.is_empty()

    @pytest.mark.asyncio
    async def test_adapter_unexpected_return_type(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class UnexpectedTypeStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("unexpected_type_strategy", "Unexpected Type Strategy")

            async def filter(self, context):
                return "not a dataframe"

        unexpected_type_strategy = UnexpectedTypeStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=unexpected_type_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert isinstance(result, pl.DataFrame)
        assert result.is_empty()

    @pytest.mark.asyncio
    async def test_adapter_none_return(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class NoneReturnStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("none_return_strategy", "None Return Strategy")

            async def filter(self, context):
                return None

        none_return_strategy = NoneReturnStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=none_return_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert isinstance(result, pl.DataFrame)
        assert result.is_empty()

    @pytest.mark.asyncio
    async def test_adapter_no_target_weight_column(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        """D4-7：信号 schema 不包含 target_weight（权重由 sizer 唯一计算，避免"看似权威实则被忽略"的死字段）。"""

        class MultiStockStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("multi_stock_strategy", "Multi Stock Strategy")

            async def filter(self, context):
                return pd.DataFrame(
                    {
                        "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    }
                )

        multi_stock_strategy = MultiStockStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=multi_stock_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        assert len(result) == 3
        assert "target_weight" not in result.columns

    @pytest.mark.asyncio
    async def test_adapter_rank_assignment(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        class RankTestStrategy(BaseStrategy):
            required_context_keys = ()

            def __init__(self):
                super().__init__("rank_test_strategy", "Rank Test Strategy")

            async def filter(self, context):
                return pd.DataFrame(
                    {
                        "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    }
                )

        rank_test_strategy = RankTestStrategy()
        context = {"trade_date": date(2024, 1, 1)}

        result = await adapter.generate_signal(
            strategy=rank_test_strategy,
            context=context,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result is not None
        ranks = result["signal_rank"].to_list()
        assert ranks == [3, 2, 1]

    def test_normalize_signal_output_direct(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "score": [0.5],
            }
        )

        result = adapter._normalize_signal_output(
            result_df,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert isinstance(result, pl.DataFrame)
        assert len(result) == 1
        assert result["signal_date"].to_list() == [date(2024, 1, 1)]
        assert result["execution_date"].to_list() == [date(2024, 1, 2)]

    def test_normalize_signal_output_empty_pandas(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        result_df = pd.DataFrame()

        result = adapter._normalize_signal_output(
            result_df,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert isinstance(result, pl.DataFrame)
        assert result.is_empty()

    def test_normalize_signal_output_none(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        result = adapter._normalize_signal_output(
            None,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert isinstance(result, pl.DataFrame)
        assert result.is_empty()

    def test_has_real_score_true_with_score_column(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        """BT-01：存在打分列时 has_real_score=True（IC 为独立打分的信息系数）。"""
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "score": [0.8, 0.6],
            }
        )

        result = adapter._normalize_signal_output(
            result_df,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result["has_real_score"].to_list() == [True, True]
        assert result["score"].to_list() == [0.8, 0.6]

    def test_has_real_score_false_without_score_column(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        """BT-01：无打分列（纯排序策略）时 has_real_score=False，IC 退化为「排序 IC」。

        signal_rank 仅表达策略自身排序偏好，不代表信号强度；score 强制为 None。
        """
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                # 仅按业务字段排序，无 score/signal_score/rank_score/ai_score
                "dv_ttm": [20.0, 10.0, 5.0],
            }
        )

        result = adapter._normalize_signal_output(
            result_df,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result["has_real_score"].to_list() == [False, False, False]
        assert result["score"].to_list() == [None, None, None]
        # rank 语义不变：仍表达策略排序偏好（rank 大 = 信号强）
        assert result["signal_rank"].to_list() == [3, 2, 1]

    def test_normalize_signal_output_drops_null_score(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        """D1-C2：空分数不参与排名，且空分标的不被建仓。

        策略返回 ai_score=[None, 90, 50] → 空分行应从输出剔除，
        且 signal_rank 最大者（最强信号）应为 ai_score=90 的标的。
        """
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "ai_score": [None, 90.0, 50.0],
            }
        )

        result = adapter._normalize_signal_output(
            result_df,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert len(result) == 2  # 空分行被剔除
        assert "000001.SZ" not in result["ts_code"].to_list()  # 空分标的建仓问题
        rank_by_code = {row["ts_code"]: row["signal_rank"] for row in result.to_dicts()}
        assert rank_by_code["000002.SZ"] == 2  # ai_score=90 最强 → 最大 rank
        assert rank_by_code["000003.SZ"] == 1  # ai_score=50 → rank=1

    def test_normalize_signal_output_all_null_returns_empty(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        """D1-C2：全部为空分数时返回空 DataFrame，而非任意排名。"""
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "ai_score": [None, None],
            }
        )

        result = adapter._normalize_signal_output(
            result_df,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert result.is_empty()

    def test_normalize_signal_output_passes_total_mv(
        self,
        adapter: BacktestStrategyAdapter,
    ) -> None:
        """D1-M2：策略输出带 total_mv 时透传到信号 schema，供市值加权 sizer 防前视。"""
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "score": [0.9, 0.8],
                "total_mv": [100.0, 200.0],
            }
        )

        result = adapter._normalize_signal_output(
            result_df,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

        assert len(result) == 2
        assert "total_mv" in result.columns
        # 与 ts_code 同序（score 降序：000001.SZ 先）
        assert result["total_mv"].to_list() == [100.0, 200.0]

    def test_polars_sort_desc_nulls_last_guard(self) -> None:
        """D1-C2 排序护栏：Polars sort 默认 nulls_last=False（null 排在降序最前）。

        若 Polars 未来变更默认行为使 null 排到最后，此测试会先红，
        提示需要同步调整 adapter 对空分数的处理。
        """
        s = pl.Series([None, 1.0]).sort(descending=True)
        assert s.to_list() == [None, 1.0]  # 当前默认:null 在降序最前
        s_last = pl.Series([None, 1.0]).sort(descending=True, nulls_last=True)
        assert s_last.to_list() == [1.0, None]  # 显式 nulls_last:null 在最后


class _EmptyResultStrategy(BaseStrategy):
    """返回空结果的策略替身；可按用例覆写 `_empty_reason` 与 warnings。"""

    required_context_keys = ("screening_data",)
    required_tables = ("daily_quotes",)

    def __init__(self, empty_reason: str | None = None):
        super().__init__("empty_result_strategy", "Empty Result Strategy")
        self._empty_reason = empty_reason

    async def filter(self, context):
        if self._empty_reason is not None:
            context["_empty_reason"] = self._empty_reason
            context["warnings"] = [Message("strategy_fundamental_data_missing", {"coverage": 0.1})]
        return pd.DataFrame()


class TestRequiredDataFailureChannel:
    """D12-001：必需数据失败/缺失不得折叠成正常空信号。"""

    @pytest.fixture
    def adapter(self) -> BacktestStrategyAdapter:
        return BacktestStrategyAdapter()

    @pytest.mark.asyncio
    async def test_legit_sparse_empty_does_not_raise(self, adapter: BacktestStrategyAdapter) -> None:
        """合法稀疏空日（如当日龙虎榜无数据）保持空信号，不升级为失败。"""
        strategy = _EmptyResultStrategy(empty_reason="no_match")
        context = {
            "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
            "_diagnostics": {
                "required_failures": {},
                "table_status": {"top_list": {"ready": True, "rows": 0}},
            },
        }

        result = await adapter.generate_signal(
            strategy=strategy,
            context=context,
            signal_date=date(2024, 1, 2),
            execution_date=date(2024, 1, 3),
        )

        assert isinstance(result, pl.DataFrame)
        assert result.is_empty()

    @pytest.mark.asyncio
    async def test_required_screening_query_failure_raises(self, adapter: BacktestStrategyAdapter) -> None:
        """DB 失败（必需行情表）→ 显式错误，含表名与原因。"""
        strategy = _EmptyResultStrategy()
        context = {
            "screening_data": None,
            "_diagnostics": {
                "required_failures": {"screening_data": "DB read failed: connection reset"},
                "table_status": {"screening_data": {"ready": False, "rows": 0}},
            },
        }

        with pytest.raises(BacktestRequiredDataError) as exc_info:
            await adapter.generate_signal(
                strategy=strategy,
                context=context,
                signal_date=date(2024, 1, 2),
                execution_date=date(2024, 1, 3),
            )

        message = str(exc_info.value)
        assert "screening_data" in message
        assert "daily_quotes" in message
        assert "connection reset" in message

    @pytest.mark.asyncio
    async def test_required_aux_table_failure_raises(self, adapter: BacktestStrategyAdapter) -> None:
        """策略声明的必需辅助表失败 → 显式错误（不因空表同形而被当作稀疏）。"""

        class TopListStrategy(_EmptyResultStrategy):
            required_context_keys = ("screening_data", "top_list")
            required_tables = ("daily_quotes", "top_list")

        strategy = TopListStrategy()
        context = {
            "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
            "top_list": pd.DataFrame(),
            "_diagnostics": {
                "required_failures": {},
                "table_status": {"top_list": {"ready": False, "rows": 0, "failed": True, "error": "read timeout"}},
            },
        }

        with pytest.raises(BacktestRequiredDataError, match="top_list"):
            await adapter.generate_signal(
                strategy=strategy,
                context=context,
                signal_date=date(2024, 1, 2),
                execution_date=date(2024, 1, 3),
            )

    @pytest.mark.asyncio
    async def test_optional_aux_table_failure_does_not_block_signal(self, adapter: BacktestStrategyAdapter) -> None:
        """策略未声明的可选表失败不阻断当日信号（由 provider 降级告警承载）。"""

        class BasicStrategy(BaseStrategy):
            required_context_keys = ("screening_data",)
            required_tables = ("daily_quotes",)

            def __init__(self):
                super().__init__("basic_strategy", "Basic Strategy")

            async def filter(self, context):
                return pd.DataFrame({"ts_code": ["000001.SZ"]})

        context = {
            "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
            "_diagnostics": {
                "required_failures": {},
                "table_status": {"top_list": {"ready": False, "rows": 0, "failed": True, "error": "read timeout"}},
            },
        }

        result = await adapter.generate_signal(
            strategy=BasicStrategy(),
            context=context,
            signal_date=date(2024, 1, 2),
            execution_date=date(2024, 1, 3),
        )

        assert len(result) == 1
        assert result["ts_code"].to_list() == ["000001.SZ"]

    @pytest.mark.asyncio
    async def test_daily_quotes_declaration_makes_screening_data_failure_required(
        self, adapter: BacktestStrategyAdapter
    ) -> None:
        """D04-08：仅声明 required_tables=("daily_quotes",) 时，行情取数失败仍属必需失败。

        provider 的 diagnostics 以 context key（screening_data）为身份，须经
        CONTEXT_KEY_TABLE_MAP 映射到 daily_quotes 后与 required_tables 比对。
        """

        class QuotesOnlyStrategy(BaseStrategy):
            required_context_keys = ("top_list",)
            required_tables = ("daily_quotes", "top_list")

            def __init__(self):
                super().__init__("quotes_only_strategy", "Quotes Only Strategy")

            async def filter(self, context):
                return pd.DataFrame({"ts_code": ["000001.SZ"]})

        context = {
            "top_list": pd.DataFrame({"ts_code": ["000001.SZ"]}),
            "_diagnostics": {
                "required_failures": {"screening_data": "DB read failed: connection reset"},
                "table_status": {},
            },
        }

        with pytest.raises(BacktestRequiredDataError) as exc_info:
            await adapter.generate_signal(
                strategy=QuotesOnlyStrategy(),
                context=context,
                signal_date=date(2024, 1, 2),
                execution_date=date(2024, 1, 3),
            )

        message = str(exc_info.value)
        assert "screening_data" in message
        assert "daily_quotes" in message

    @pytest.mark.parametrize(
        "strategy",
        [
            NorthboundHoldingStrategy(),
            NorthboundFlowStrategy(),
            InstitutionalStrategy(),
            BlockTradeStrategy(),
        ],
        ids=lambda s: s.name,
    )
    def test_market_strategies_treat_screening_data_failure_as_required(
        self, adapter: BacktestStrategyAdapter, strategy: BaseStrategy
    ) -> None:
        """D04-08：覆写 required_* 的市场策略不得把行情取数失败判为非必需（伪装 0 信号）。"""
        context = {
            "_diagnostics": {
                "required_failures": {"screening_data": "DB read failed: connection reset"},
                "table_status": {},
            },
        }

        failure = adapter._collect_required_data_failure(strategy, context)

        assert failure == "screening_data (daily_quotes): DB read failed: connection reset"

    @pytest.mark.parametrize(
        ("strategy", "aux_key", "expected"),
        [
            (
                NorthboundHoldingStrategy(),
                "northbound_data",
                "northbound_data (northbound_holding): read timeout",
            ),
            (InstitutionalStrategy(), "top_list", "top_list (top_list): read timeout"),
            (BlockTradeStrategy(), "block_trade", "block_trade (block_trade): read timeout"),
        ],
        ids=["northbound_holding", "institutional", "block_trade"],
    )
    def test_market_strategies_treat_own_aux_failure_as_required(
        self, adapter: BacktestStrategyAdapter, strategy: BaseStrategy, aux_key: str, expected: str
    ) -> None:
        """D04-08：补齐声明后，专属辅助表取数失败仍被判为必需失败（table_status 分支）。"""
        context = {
            "_diagnostics": {
                "required_failures": {},
                "table_status": {aux_key: {"ready": False, "rows": 0, "failed": True, "error": "read timeout"}},
            },
        }

        assert adapter._collect_required_data_failure(strategy, context) == expected

    @pytest.mark.asyncio
    async def test_fundamental_low_coverage_empty_raises(self, adapter: BacktestStrategyAdapter) -> None:
        """财报低覆盖守卫空返回 → 失败日，而非「无匹配」（保留原因与 warnings key）。"""
        strategy = _EmptyResultStrategy(empty_reason="fundamental_data_missing")
        context = {"screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]})}

        with pytest.raises(BacktestRequiredDataError) as exc_info:
            await adapter.generate_signal(
                strategy=strategy,
                context=context,
                signal_date=date(2024, 1, 2),
                execution_date=date(2024, 1, 3),
            )

        message = str(exc_info.value)
        assert "fundamental_data_missing" in message
        assert "strategy_fundamental_data_missing" in message

    @pytest.mark.asyncio
    async def test_no_match_empty_is_not_failure(self, adapter: BacktestStrategyAdapter) -> None:
        """正常无匹配空日不进入失败日通道。"""
        strategy = _EmptyResultStrategy(empty_reason="no_match")
        context = {"screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]})}

        result = await adapter.generate_signal(
            strategy=strategy,
            context=context,
            signal_date=date(2024, 1, 2),
            execution_date=date(2024, 1, 3),
        )

        assert result.is_empty()


class _MarketCapProbeStrategy(BaseStrategy):
    """返回最小信号，可选自带 total_mv，用于验证信号日市值补齐。"""

    required_context_keys = ("screening_data",)
    required_tables = ("daily_quotes",)

    def __init__(self, total_mv: list[float | None] | None = None):
        super().__init__("market_cap_probe", "Market Cap Probe")
        self._total_mv = total_mv

    async def filter(self, context):
        data: dict = {"ts_code": ["000001.SZ", "000002.SZ"]}
        if self._total_mv is not None:
            data["total_mv"] = self._total_mv
        return pd.DataFrame(data)


class TestSignalDateMarketCapEnrichment:
    """D4-07：市值加权时从信号日 screening_data 快照补齐 total_mv（PIT，非执行日）。"""

    @pytest.fixture
    def adapter(self) -> BacktestStrategyAdapter:
        return BacktestStrategyAdapter()

    @pytest.fixture
    def signal_date_snapshot(self) -> pd.DataFrame:
        # 信号日（T）daily_indicators 快照
        return pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"], "total_mv": [100.0, 200.0]})

    @pytest.mark.asyncio
    async def test_attaches_signal_date_total_mv_when_market_cap(
        self, adapter: BacktestStrategyAdapter, signal_date_snapshot: pd.DataFrame
    ) -> None:
        context = {"trade_date": date(2024, 1, 2), "screening_data": signal_date_snapshot}

        result = await adapter.generate_signal(
            strategy=_MarketCapProbeStrategy(),
            context=context,
            signal_date=date(2024, 1, 2),
            execution_date=date(2024, 1, 3),
            position_sizing="market_cap_weight",
        )

        assert "total_mv" in result.columns
        by_code = {row["ts_code"]: row["total_mv"] for row in result.iter_rows(named=True)}
        assert by_code == {"000001.SZ": 100.0, "000002.SZ": 200.0}

    @pytest.mark.asyncio
    async def test_does_not_attach_when_not_market_cap(
        self, adapter: BacktestStrategyAdapter, signal_date_snapshot: pd.DataFrame
    ) -> None:
        context = {"trade_date": date(2024, 1, 2), "screening_data": signal_date_snapshot}

        result = await adapter.generate_signal(
            strategy=_MarketCapProbeStrategy(),
            context=context,
            signal_date=date(2024, 1, 2),
            execution_date=date(2024, 1, 3),
            position_sizing="equal_weight",
        )

        assert "total_mv" not in result.columns

    @pytest.mark.asyncio
    async def test_missing_snapshot_column_leaves_total_mv_absent(self, adapter: BacktestStrategyAdapter) -> None:
        """信号日快照缺 total_mv 时不得伪造：保持缺列，交由 sizer 显式降级。"""
        context = {
            "trade_date": date(2024, 1, 2),
            "screening_data": pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"]}),
        }

        result = await adapter.generate_signal(
            strategy=_MarketCapProbeStrategy(),
            context=context,
            signal_date=date(2024, 1, 2),
            execution_date=date(2024, 1, 3),
            position_sizing="market_cap_weight",
        )

        assert "total_mv" not in result.columns

    @pytest.mark.asyncio
    async def test_fills_nulls_but_keeps_strategy_supplied_total_mv(
        self, adapter: BacktestStrategyAdapter, signal_date_snapshot: pd.DataFrame
    ) -> None:
        """策略已给出的非空 total_mv 不被覆盖，仅 null 由信号日快照补齐。"""
        context = {"trade_date": date(2024, 1, 2), "screening_data": signal_date_snapshot}

        result = await adapter.generate_signal(
            strategy=_MarketCapProbeStrategy(total_mv=[float("nan"), 999.0]),
            context=context,
            signal_date=date(2024, 1, 2),
            execution_date=date(2024, 1, 3),
            position_sizing="market_cap_weight",
        )

        by_code = {row["ts_code"]: row["total_mv"] for row in result.iter_rows(named=True)}
        assert by_code == {"000001.SZ": 100.0, "000002.SZ": 999.0}


class TestNonFiniteScoreFiltering:
    """005-D05-02：score 列须先统一为 Float64 并剔除非有限值，再参与排名。

    Polars 中 NaN 满足 ``is_not_null()``，且 ``sort(descending=True)`` 把 NaN 排在
    ``+inf`` 之前——未产出有效打分的标的会拿到最大 ``signal_rank``（rank 大 = 信号强），
    被优先建仓且在 ``RankWeightedSizer`` 中获得最大权重，等同把「无信息」伪装成
    「最强信号」（R21）。数字字符串亦须先转数值再排序，不可按字符串字典序排名。

    注意「值不可解析」与「类型不可转换」的区别：``strict=False`` 只把不可解析的值转为
    null，不放宽类型不可转换（Categorical / Enum 直接 cast Float64 会抛 ComputeError），
    故非数值且非 Boolean 的列先经 Utf8 中转；Boolean 可无损数值化，走直转。

    注：本文件用 ``pl.DataFrame`` 直接构造 NaN（pandas 的 NaN 经 ``pl.from_pandas``
    会转成 null，测不到本条缺陷）。``ts_code`` 去重与 ``total_mv`` 有限性由
    005-D05-09 承接，不在本类断言范围。
    """

    @pytest.fixture
    def adapter(self) -> BacktestStrategyAdapter:
        return BacktestStrategyAdapter()

    def _normalize(self, adapter: BacktestStrategyAdapter, result_df) -> pl.DataFrame:
        return adapter._normalize_signal_output(
            result_df,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

    def test_drops_nan_score_rows(self, adapter: BacktestStrategyAdapter) -> None:
        """NaN 不得被当作最强信号（当前排序会把 NaN 排在 +inf 之前）。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "score": [float("nan"), 1.0, 2.0],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000003.SZ", "000002.SZ"]
        assert result["score"].to_list() == [2.0, 1.0]
        assert result["signal_rank"].to_list() == [2, 1]

    def test_drops_positive_and_negative_infinity(self, adapter: BacktestStrategyAdapter) -> None:
        """±inf 不是有效打分：+inf 会伪造最大 rank，-inf 会伪造最弱信号并占用名额。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"],
                "score": [float("inf"), 1.0, float("-inf"), 2.0],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000004.SZ", "000002.SZ"]
        assert result["score"].to_list() == [2.0, 1.0]
        assert result["signal_rank"].to_list() == [2, 1]

    def test_coerces_numeric_strings_and_drops_unparsable(self, adapter: BacktestStrategyAdapter) -> None:
        """数字字符串按数值排序；不可解析字符串转 null 后剔除（不得按字典序排名）。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "score": ["0.9", "abc", "0.5"],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000001.SZ", "000003.SZ"]
        assert result["score"].to_list() == [0.9, 0.5]
        assert result["signal_rank"].to_list() == [2, 1]
        assert result.schema["score"] == pl.Float64

    def test_drops_utf8_nan_and_inf_literals(self, adapter: BacktestStrategyAdapter) -> None:
        """字符串形式的 "nan"/"inf"/"-inf" 经 cast 后同样属非有限值，必须剔除。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"],
                "score": ["nan", "inf", "-inf", "1.5"],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000004.SZ"]
        assert result["score"].to_list() == [1.5]
        assert result["signal_rank"].to_list() == [1]

    def test_all_non_finite_scores_return_empty(self, adapter: BacktestStrategyAdapter) -> None:
        """全部为非有限值时返回空信号，而非给任意标的排名。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "score": [float("nan"), float("inf"), float("-inf")],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result.is_empty()

    def test_ai_score_non_finite_is_not_ranked(self, adapter: BacktestStrategyAdapter) -> None:
        """ai_score 作为打分列时同样剔除 NaN，且 has_real_score 语义不变。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "ai_score": [float("nan"), 80.0],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000002.SZ"]
        assert result["score"].to_list() == [80.0]
        assert result["has_real_score"].to_list() == [True]
        assert result["signal_rank"].to_list() == [1]

    def test_rank_contiguous_and_score_strictly_descending(self, adapter: BacktestStrategyAdapter) -> None:
        """剔除后 rank 重编号为 1..N 连续，且最大 rank 对应最大有效打分。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ"],
                "score": [float("nan"), 0.3, float("inf"), -0.2, 0.1],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["score"].to_list() == [0.3, 0.1, -0.2]
        assert result["signal_rank"].to_list() == [3, 2, 1]
        assert result["ts_code"].to_list() == ["000002.SZ", "000005.SZ", "000004.SZ"]

    def test_total_mv_stays_aligned_after_finite_filter(self, adapter: BacktestStrategyAdapter) -> None:
        """剔除行后 total_mv 与 ts_code 仍逐行对齐（不得错位）。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "score": [float("nan"), 0.9, 0.5],
                "total_mv": [111.0, 222.0, 333.0],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000002.SZ", "000003.SZ"]
        assert result["total_mv"].to_list() == [222.0, 333.0]

    def test_categorical_score_column_is_coerced(self, adapter: BacktestStrategyAdapter) -> None:
        """Categorical 打分列不得抛 ComputeError，须经 Utf8 中转后按数值降序排名。

        Polars 中 ``Categorical -> Float64`` 直接 cast 抛
        ``ComputeError: cannot cast categorical types to Float64``——``strict=False``
        只放宽「值不可解析」，不放宽「类型不可转换」。真实来源：pandas 的
        ``category`` 列经 ``pl.from_pandas`` 会保留为 Categorical。
        """
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "score": ["0.5", "1.5", "1.0"],
            }
        ).with_columns(pl.col("score").cast(pl.Categorical))

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000002.SZ", "000003.SZ", "000001.SZ"]
        assert result["score"].to_list() == [1.5, 1.0, 0.5]
        assert result["signal_rank"].to_list() == [3, 2, 1]
        assert result.schema["score"] == pl.Float64

    def test_categorical_non_numeric_category_is_dropped(self, adapter: BacktestStrategyAdapter) -> None:
        """Categorical 中不可解析为数值的类别转 null 后被剔除，不抛异常。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "score": ["0.9", "abc", "0.5"],
            }
        ).with_columns(pl.col("score").cast(pl.Categorical))

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000001.SZ", "000003.SZ"]
        assert result["score"].to_list() == [0.9, 0.5]
        assert result["signal_rank"].to_list() == [2, 1]

    def test_boolean_score_column_is_numerized_not_dropped(self, adapter: BacktestStrategyAdapter) -> None:
        """Boolean 打分列按 True→1.0 / False→0.0 数值化后参与排名（不做 Utf8 中转）。

        ``Boolean -> Float64`` 可直接无损转换，故不走 Utf8 中转；若中转，
        ``"true"/"false"`` 无法解析为数值会全被剔除，属不必要的信号丢失。
        """
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "score": [False, True],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["score"].to_list() == [1.0, 0.0]
        assert result["ts_code"].to_list() == ["000002.SZ", "000001.SZ"]
        assert result["signal_rank"].to_list() == [2, 1]

    def test_no_score_column_keeps_all_rows(self, adapter: BacktestStrategyAdapter) -> None:
        """无打分列的退化路径不受影响：其他列含 NaN 不触发剔除，rank 仅表达排序偏好。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "dv_ttm": [20.0, float("nan"), 5.0],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000001.SZ", "000002.SZ", "000003.SZ"]
        assert result["signal_rank"].to_list() == [3, 2, 1]
        assert result["has_real_score"].to_list() == [False, False, False]


class TestSignalDeduplication:
    """005-D05-09：策略输出重复 ``ts_code`` 必须去重，同一标的只占一个持仓槽位。

    重复行来源：多因子并行产出、多来源合并、策略 join 未收敛。去重前的三重失真：
    ① ``portfolio._rebalance_diff`` 按 ``head(max_position_count)`` 截取，同一标的占多个
       槽位会挤掉其它标的；
    ② ``MarketCapWeightSizer`` 之后 ``portfolio`` 以 ``ts_code`` 为键做字典推导，弱信号行
       会覆写强信号行的权重；
    ③ ``engine._calc_ic_series`` 的 ``ic_sample_sizes`` 按行计数，重复行使 IC 被重复计权
       （同期 IC 的样本量虚增，``ic_median_n`` 随之失真）。

    去重必须在「剔除非有限分数 + 按分数降序排序」之后执行：``keep="first"`` 才等价于
    「保留最强信号」。
    """

    @pytest.fixture
    def adapter(self) -> BacktestStrategyAdapter:
        return BacktestStrategyAdapter()

    def _normalize(self, adapter: BacktestStrategyAdapter, result_df) -> pl.DataFrame:
        return adapter._normalize_signal_output(
            result_df,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

    def test_duplicate_ts_code_keeps_strongest_signal(self, adapter: BacktestStrategyAdapter) -> None:
        """同标的重复行只保留打分最高的一行，且其附属列（total_mv）同步保留。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000001.SZ"],
                "score": [0.9, 0.5, 0.2],
                "total_mv": [111.0, 222.0, 333.0],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000001.SZ", "000002.SZ"]
        assert result["score"].to_list() == [0.9, 0.5]
        assert result["total_mv"].to_list() == [111.0, 222.0]
        assert result["signal_rank"].to_list() == [2, 1]

    def test_duplicate_equal_scores_keep_first_occurrence(self, adapter: BacktestStrategyAdapter) -> None:
        """同分重复行保持策略原序中的首行（稳定去重，不因去重引入二次排序抖动）。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000001.SZ"],
                "score": [0.5, 0.5, 0.5],
                "total_mv": [111.0, 222.0, 333.0],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000001.SZ", "000002.SZ"]
        assert result["total_mv"].to_list() == [111.0, 222.0]
        assert result["signal_rank"].to_list() == [2, 1]

    def test_dedupe_runs_after_non_finite_filter(self, adapter: BacktestStrategyAdapter) -> None:
        """非有限分数先被剔除再按 ts_code 去重：标的不会因强行为 NaN 而整体消失。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ", "000002.SZ"],
                "score": [float("nan"), 0.7, 0.3],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000001.SZ", "000002.SZ"]
        assert result["score"].to_list() == [0.7, 0.3]
        assert result["signal_rank"].to_list() == [2, 1]

    def test_dedupe_keeps_descending_order_and_contiguous_ranks(self, adapter: BacktestStrategyAdapter) -> None:
        """去重后仍严格按分数降序、rank 为 1..N 连续（rank 大 = 信号强）。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000003.SZ", "000001.SZ", "000002.SZ", "000001.SZ", "000003.SZ"],
                "score": [0.4, 0.9, 0.6, 0.1, 0.2],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000001.SZ", "000002.SZ", "000003.SZ"]
        assert result["score"].to_list() == [0.9, 0.6, 0.4]
        assert result["signal_rank"].to_list() == [3, 2, 1]

    def test_deduped_rows_equal_unique_codes(self, adapter: BacktestStrategyAdapter) -> None:
        """去重后行数 = 唯一 ts_code 数：IC 样本数按行计数，不得因重复行虚增。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000001.SZ", "000003.SZ", "000002.SZ"],
                "score": [0.1, 0.2, 0.9, 0.3, 0.8],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result.height == 3
        assert result["ts_code"].is_unique().all()
        assert sorted(result["signal_rank"].to_list()) == [1, 2, 3]

    def test_duplicate_after_dedupe_leaves_single_row(self, adapter: BacktestStrategyAdapter) -> None:
        """去重后仅剩 1 行时 rank 为 1，不得残留第二槽位。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "score": [0.3, 0.1],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result.height == 1
        assert result["ts_code"].to_list() == ["000001.SZ"]
        assert result["score"].to_list() == [0.3]
        assert result["signal_rank"].to_list() == [1]

    def test_no_score_column_dedupes_by_original_order(self, adapter: BacktestStrategyAdapter) -> None:
        """无打分列时按策略原序 keep first（策略自身排序偏好即最优），rank 连续且 has_real_score=False。"""
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000001.SZ"],
                "dv_ttm": [20.0, 10.0, 5.0],
            }
        )

        result = self._normalize(adapter, result_df)

        assert result["ts_code"].to_list() == ["000001.SZ", "000002.SZ"]
        assert result["signal_rank"].to_list() == [2, 1]
        assert result["has_real_score"].to_list() == [False, False]


class TestSignalDeduplicationObservability:
    """005-D05-09（R2）：丢弃重复 ``ts_code`` 必须可观测——已去重的行数变化只落日志。

    去重本身是正确的（同一标的只能占一个持仓槽位），但它会静默改变候选集：策略侧
    「多因子并行 / 多来源合并未收敛」的数据质量缺陷若不留任何痕迹，AB 对比与 IC 归因
    都无从解释候选数为何变少。因此去重时须记录丢弃条数与前几个 ``ts_code``，
    且不得改变去重结果与排序（keep=strongest/first、maintain_order=True）。
    """

    @pytest.fixture
    def adapter(self) -> BacktestStrategyAdapter:
        return BacktestStrategyAdapter()

    def _normalize(self, adapter: BacktestStrategyAdapter, result_df) -> pl.DataFrame:
        return adapter._normalize_signal_output(
            result_df,
            signal_date=date(2024, 1, 1),
            execution_date=date(2024, 1, 2),
        )

    def test_duplicate_drop_logged_with_count_and_codes(
        self, adapter: BacktestStrategyAdapter, caplog: pytest.LogCaptureFixture
    ) -> None:
        result_df = pl.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000001.SZ", "000003.SZ", "000002.SZ"],
                "score": [0.9, 0.5, 0.2, 0.1, 0.05],
            }
        )

        with caplog.at_level(logging.WARNING, logger="strategies.backtest.adapter"):
            result = self._normalize(adapter, result_df)

        assert "Dropped 2 duplicate signal row(s)" in caplog.text
        assert "000001.SZ" in caplog.text
        assert "000002.SZ" in caplog.text
        # 去重结果与排序不受日志影响：仍保留最强信号、rank 连续降序
        assert result["ts_code"].to_list() == ["000001.SZ", "000002.SZ", "000003.SZ"]
        assert result["signal_rank"].to_list() == [3, 2, 1]

    def test_no_duplicate_leaves_no_dedupe_log(
        self, adapter: BacktestStrategyAdapter, caplog: pytest.LogCaptureFixture
    ) -> None:
        result_df = pl.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"], "score": [0.9, 0.5]})

        with caplog.at_level(logging.WARNING, logger="strategies.backtest.adapter"):
            self._normalize(adapter, result_df)

        assert "duplicate signal row" not in caplog.text

    def test_logged_codes_capped_at_first_five(
        self, adapter: BacktestStrategyAdapter, caplog: pytest.LogCaptureFixture
    ) -> None:
        """重复标的很多时日志只列前 5 个，避免告警文本膨胀。"""
        codes = [f"00000{i}.SZ" for i in range(1, 8)]
        result_df = pl.DataFrame(
            {
                "ts_code": codes + codes,
                "score": [float(10 - i) for i in range(7)] + [float(i) for i in range(7)],
            }
        )

        with caplog.at_level(logging.WARNING, logger="strategies.backtest.adapter"):
            self._normalize(adapter, result_df)

        assert "Dropped 7 duplicate signal row(s)" in caplog.text
        assert "000005.SZ" in caplog.text
        assert "000006.SZ" not in caplog.text


class TestSignalDateTotalMvFiniteness:
    """005-D05-09 / R21：total_mv 的 NaN/±inf 不是可用市值，补齐时必须落为 null。

    不使用 0 填充：0 是「测得为零」的业务合法值，用它冒充「未知」会让市值加权把该股
    排除在分母外而不留任何痕迹。落为 null 后由 ``MarketCapWeightSizer`` 显式兜底并披露。
    """

    @pytest.fixture
    def adapter(self) -> BacktestStrategyAdapter:
        return BacktestStrategyAdapter()

    def test_snapshot_positive_inf_becomes_null(self, adapter: BacktestStrategyAdapter) -> None:
        """信号日快照的 +inf 市值置 null（不得进入加权分母）。"""
        signal_df = pl.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"]})
        screening = pd.DataFrame(
            {"ts_code": ["000001.SZ", "000002.SZ"], "total_mv": [float("inf"), 200.0]},
        )

        result = adapter._attach_signal_date_total_mv(signal_df, {"screening_data": screening})

        assert result["total_mv"].to_list() == [None, 200.0]
        assert result.schema["total_mv"] == pl.Float64

    def test_snapshot_nan_and_negative_inf_become_null(self, adapter: BacktestStrategyAdapter) -> None:
        """快照侧 NaN 与 -inf 同样置 null。"""
        signal_df = pl.DataFrame({"ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"]})
        screening = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "total_mv": [float("nan"), float("-inf"), 300.0],
            }
        )

        result = adapter._attach_signal_date_total_mv(signal_df, {"screening_data": screening})

        assert result["total_mv"].to_list() == [None, None, 300.0]

    def test_strategy_non_finite_mv_replaced_by_snapshot(self, adapter: BacktestStrategyAdapter) -> None:
        """策略自带的非有限市值视为缺失，由信号日快照的真实市值补齐（同为 T 日口径，R24 无碍）。"""
        signal_df = pl.DataFrame({"ts_code": ["000001.SZ"], "total_mv": [float("inf")]})
        screening = pd.DataFrame({"ts_code": ["000001.SZ"], "total_mv": [500.0]})

        result = adapter._attach_signal_date_total_mv(signal_df, {"screening_data": screening})

        assert result["total_mv"].to_list() == [500.0]

    def test_non_finite_mv_without_snapshot_stays_null(self, adapter: BacktestStrategyAdapter) -> None:
        """无信号日快照可补时，策略自带的 -inf 市值同样置 null，不得原样透传给 sizer。"""
        signal_df = pl.DataFrame({"ts_code": ["000001.SZ"], "total_mv": [float("-inf")]})
        screening = pd.DataFrame({"ts_code": ["000001.SZ"]})

        result = adapter._attach_signal_date_total_mv(signal_df, {"screening_data": screening})

        assert result["total_mv"].to_list() == [None]
