"""BacktestDAO 单元测试"""

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import polars as pl
import pytest

from data.persistence.daos.backtest_dao import BacktestDAO, _quality_has_warnings, _serialize_jsonb_value
from data.persistence.daos.base_dao import EngineDisposedError
from strategies.backtest.config import BacktestConfig, BacktestResult

pytestmark = pytest.mark.unit


@pytest.fixture
def mock_engine() -> MagicMock:
    return MagicMock()


@pytest.fixture
def dao(mock_engine: MagicMock) -> BacktestDAO:
    return BacktestDAO(mock_engine)


@pytest.fixture
def backtest_config() -> BacktestConfig:
    return BacktestConfig(
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 31),
        initial_capital=1_000_000.0,
    )


def _result_to_dict(result: BacktestResult) -> dict:
    return {
        "run_id": result.run_id,
        "strategy_name": result.strategy_name,
        "params_snapshot": result.params_snapshot,
        "config": result.config,
        "metrics": result.metrics,
        "nav_curve": result.nav_curve,
        "trades": result.trades,
        "period_stats": result.period_stats,
        "duration_ms": result.duration_ms,
    }


@pytest.fixture
def backtest_result(backtest_config: BacktestConfig) -> BacktestResult:
    return BacktestResult(
        config=backtest_config,
        strategy_name="test_strategy",
        params_snapshot={"param1": "value1"},
        nav_curve=pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 1), date(2024, 1, 2)],
                "nav": [1_000_000.0, 1_010_000.0],
            }
        ),
        daily_returns=pl.Series([0.0, 0.01]),
        benchmark_returns=pl.Series([0.0, 0.008]),
        trades=pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 2)],
                "ts_code": ["000001.SZ"],
                "action": ["buy"],
                "price": [10.0],
                "volume": [1000],
                "realized_pnl": [0.0],
            }
        ),
        positions=pl.DataFrame(
            {
                "trade_date": [date(2024, 1, 1), date(2024, 1, 2)],
                "total_value": [1_000_000.0, 1_010_000.0],
            }
        ),
        skipped_orders=pl.DataFrame(),
        metrics={
            "total_return": 0.01,
            "annualized_return": 0.12,
            "sharpe_ratio": 1.5,
            "max_drawdown": 0.05,
            "calmar_ratio": 2.4,
            "ic_mean": 0.03,
            "ic_ir": 0.5,
            "win_rate": 0.6,
            "profit_factor": 1.8,
            "total_trades": 10,
        },
        ic_series=pl.Series([0.02, 0.04]),
        period_stats=pl.DataFrame(
            {
                "year_month": ["2024-01"],
                "monthly_return": [0.01],
                "benchmark_return": [0.008],
                "excess_return": [0.002],
                "start_nav": [100.0],
                "end_nav": [101.0],
            }
        ),
        data_warnings=(),
        failed_signal_dates=(),
        run_id="test_run_001",
        executed_at=datetime(2024, 1, 31, 12, 0, 0),
        duration_ms=1000,
    )


@pytest.fixture
def empty_result(backtest_config: BacktestConfig) -> BacktestResult:
    return BacktestResult(
        config=backtest_config,
        strategy_name="empty_strategy",
        params_snapshot={},
        nav_curve=pl.DataFrame(),
        daily_returns=pl.Series(),
        benchmark_returns=pl.Series(),
        trades=pl.DataFrame(),
        positions=pl.DataFrame(),
        skipped_orders=pl.DataFrame(),
        metrics={},
        ic_series=pl.Series(),
        period_stats=pl.DataFrame(),
        data_warnings=(),
        failed_signal_dates=(),
        run_id="empty_run_001",
        executed_at=datetime(2024, 1, 31, 12, 0, 0),
        duration_ms=500,
    )


class TestBacktestDAO:
    @pytest.mark.asyncio
    async def test_save_result_success(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        dao._save_upsert = AsyncMock(return_value=1)

        result_id = await dao.save_result(_result_to_dict(backtest_result))

        assert result_id == 1
        dao._save_upsert.assert_called_once()
        call_args = dao._save_upsert.call_args
        assert call_args[0][1] == "backtest_results"

    @pytest.mark.asyncio
    async def test_save_result_with_empty_data(
        self,
        dao: BacktestDAO,
        empty_result: BacktestResult,
    ) -> None:
        dao._save_upsert = AsyncMock(return_value=1)

        result_id = await dao.save_result(_result_to_dict(empty_result))

        assert result_id == 1
        dao._save_upsert.assert_called_once()

    @pytest.mark.asyncio
    async def test_save_result_excludes_id_and_executed_at(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        """save_result 传给 _save_upsert 的 columns 不含 id / executed_at / executed_at_utc.

        否则 _save_upsert 会显式传 None 覆盖 DB 默认值 (NotNullViolation / 新记录退化为
        「时区不可证」)。executed_at_utc 由 DB now() 生成绝对时点（P1-04）。
        """
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(_result_to_dict(backtest_result))

        call_args = dao._save_upsert.call_args
        # 位置参数: (df, table_name, columns, pk_columns)
        columns = call_args[0][2]
        assert "id" not in columns, "id 列应由 DB autoincrement 生成, 不应出现在 INSERT 列表"
        assert "executed_at" not in columns, "executed_at 应由 DB server_default 生成, 不应被 None 覆盖"
        assert "executed_at_utc" not in columns, "executed_at_utc 应由 DB server_default 生成, 不得写 None"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("non_finite", [float("inf"), float("-inf"), float("nan")])
    async def test_save_result_normalizes_non_finite_profit_factor(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
        non_finite: float,
    ) -> None:
        """非有限 profit_factor（+inf/-inf/NaN）统一归一为 None，避免写入有限数值列失败。"""
        result_dict = _result_to_dict(backtest_result)
        metrics = dict(backtest_result.metrics)
        metrics["profit_factor"] = non_finite
        result_dict["metrics"] = metrics
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(result_dict)

        df_arg = dao._save_upsert.call_args.args[0]
        assert pd.isna(df_arg["profit_factor"].iloc[0])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("non_finite", [float("inf"), float("-inf"), float("nan")])
    async def test_save_result_normalizes_all_non_finite_metric_columns(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
        non_finite: float,
    ) -> None:
        """D4-01: 所有数值指标列（不止 profit_factor）的非有限值统一归一为 None。"""
        numeric_keys = (
            "total_return",
            "annualized_return",
            "sharpe_ratio",
            "max_drawdown",
            "calmar_ratio",
            "ic_mean",
            "ic_ir",
            "win_rate",
            "profit_factor",
            "volatility",
            "information_ratio",
            "tracking_error",
        )
        result_dict = _result_to_dict(backtest_result)
        result_dict["metrics"] = {**backtest_result.metrics, **dict.fromkeys(numeric_keys, non_finite)}
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(result_dict)

        df_arg = dao._save_upsert.call_args.args[0]
        for key in numeric_keys:
            assert pd.isna(df_arg[key].iloc[0]), f"{key} 未清洗为非有限值"

    @pytest.mark.asyncio
    async def test_save_result_cleans_non_finite_values_in_jsonb_payloads(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        """D4-01: JSONB 载荷（nav/trades/period_stats/config/quality/params）中的 NaN/±inf → None。"""
        result_dict = _result_to_dict(backtest_result)
        result_dict["nav_curve"] = pl.DataFrame({"trade_date": [date(2024, 1, 1)], "nav": [float("nan")]})
        result_dict["trades"] = pl.DataFrame(
            {"trade_date": [date(2024, 1, 2)], "ts_code": ["000001.SZ"], "price": [float("inf")]}
        )
        result_dict["period_stats"] = pl.DataFrame({"year_month": ["2024-01"], "monthly_return": [float("-inf")]})
        result_dict["config_json"] = {"nested": {"x": float("nan")}, "items": [float("inf")]}
        result_dict["quality_json"] = {"delist_loss_amount": float("nan")}
        result_dict["params_snapshot"] = {"threshold": float("inf"), "nested": [float("nan")]}
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(result_dict)

        record = dao._save_upsert.call_args[0][0].iloc[0]
        assert record["nav_curve_json"] == [{"trade_date": "2024-01-01", "nav": None}]
        assert record["trades_json"][0]["price"] is None
        assert record["period_stats_json"][0]["monthly_return"] is None
        assert record["config_json"] == {"nested": {"x": None}, "items": [None]}
        assert record["quality_json"] == {"delist_loss_amount": None}
        assert record["params_snapshot"] == {"threshold": None, "nested": [None]}

    @pytest.mark.asyncio
    async def test_get_result_found(self, dao: BacktestDAO) -> None:
        mock_df = pd.DataFrame(
            {
                "run_id": ["test_run_001"],
                "strategy_name": ["test_strategy"],
                "sharpe_ratio": [1.5],
            }
        )
        dao._read_db_select = AsyncMock(return_value=mock_df)

        result = await dao.get_result("test_run_001")

        assert result is not None
        assert result["run_id"] == "test_run_001"
        assert result["strategy_name"] == "test_strategy"

    @pytest.mark.asyncio
    async def test_get_result_not_found(self, dao: BacktestDAO) -> None:
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())

        result = await dao.get_result("nonexistent_run")

        assert result is None

    @pytest.mark.asyncio
    async def test_get_result_none_returned(self, dao: BacktestDAO) -> None:
        dao._read_db_select = AsyncMock(return_value=None)

        result = await dao.get_result("nonexistent_run")

        assert result is None

    @pytest.mark.asyncio
    async def test_list_results_no_filter(self, dao: BacktestDAO) -> None:
        mock_df = pd.DataFrame(
            {
                "run_id": ["run1", "run2"],
                "strategy_name": ["strategy1", "strategy2"],
                "start_date": [date(2024, 1, 1), date(2024, 2, 1)],
                "end_date": [date(2024, 1, 31), date(2024, 2, 28)],
                "sharpe_ratio": [1.5, 2.0],
                "max_drawdown": [0.05, 0.03],
                "executed_at": [datetime(2024, 1, 31), datetime(2024, 2, 28)],
            }
        )
        dao._read_db_select = AsyncMock(return_value=mock_df)

        results = await dao.list_results()

        assert len(results) == 2
        assert results[0]["run_id"] == "run1"
        assert results[1]["run_id"] == "run2"

    @pytest.mark.asyncio
    async def test_list_results_with_strategy_filter(self, dao: BacktestDAO) -> None:
        mock_df = pd.DataFrame(
            {
                "run_id": ["run1"],
                "strategy_name": ["test_strategy"],
                "start_date": [date(2024, 1, 1)],
                "end_date": [date(2024, 1, 31)],
                "sharpe_ratio": [1.5],
                "max_drawdown": [0.05],
                "executed_at": [datetime(2024, 1, 31)],
            }
        )
        dao._read_db_select = AsyncMock(return_value=mock_df)

        results = await dao.list_results(strategy_name="test_strategy")

        assert len(results) == 1
        assert results[0]["strategy_name"] == "test_strategy"

    @pytest.mark.asyncio
    async def test_list_results_empty(self, dao: BacktestDAO) -> None:
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())

        results = await dao.list_results()

        assert results == []

    @pytest.mark.asyncio
    async def test_list_results_none_returned(self, dao: BacktestDAO) -> None:
        dao._read_db_select = AsyncMock(return_value=None)

        results = await dao.list_results()

        assert results == []

    @pytest.mark.asyncio
    async def test_list_results_with_limit(self, dao: BacktestDAO) -> None:
        mock_df = pd.DataFrame(
            {
                "run_id": ["run1"],
                "strategy_name": ["strategy1"],
                "start_date": [date(2024, 1, 1)],
                "end_date": [date(2024, 1, 31)],
                "sharpe_ratio": [1.5],
                "max_drawdown": [0.05],
                "executed_at": [datetime(2024, 1, 31)],
            }
        )
        dao._read_db_select = AsyncMock(return_value=mock_df)

        results = await dao.list_results(limit=10)

        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_delete_result_success(self, dao: BacktestDAO) -> None:
        dao._check_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.execute = AsyncMock()
        mock_begin = AsyncMock()
        mock_begin.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_begin.__aexit__ = AsyncMock(return_value=False)
        dao.engine.begin = MagicMock(return_value=mock_begin)

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            success = await dao.delete_result("test_run_001")

        assert success is True
        mock_conn.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_result_failure(self, dao: BacktestDAO) -> None:
        dao._check_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.execute = AsyncMock(side_effect=Exception("DB error"))
        mock_begin = AsyncMock()
        mock_begin.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_begin.__aexit__ = AsyncMock(return_value=False)
        dao.engine.begin = MagicMock(return_value=mock_begin)

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            success = await dao.delete_result("test_run_001")

        assert success is False

    @pytest.mark.asyncio
    async def test_delete_result_engine_disposed(self, dao: BacktestDAO) -> None:
        """R5: _check_engine 抛 EngineDisposedError 时必须传播，不再转为 False。"""
        dao._check_engine = MagicMock(side_effect=EngineDisposedError("disposed"))

        with pytest.raises(EngineDisposedError):
            await dao.delete_result("test_run_001")

    @pytest.mark.asyncio
    async def test_delete_result_engine_disposed_during_delete(self, dao: BacktestDAO) -> None:
        """R5: _guarded_begin 抛 EngineDisposedError 时必须传播，不再转为 False。"""
        dao._check_engine = MagicMock()

        @asynccontextmanager
        async def mock_begin_disposed(conn=None):
            raise EngineDisposedError("disposed")
            yield  # pragma: no cover - unreachable, required for asynccontextmanager

        dao._guarded_begin = mock_begin_disposed

        with pytest.raises(EngineDisposedError):
            await dao.delete_result("test_run_001")

    @pytest.mark.asyncio
    async def test_delete_result_cancelled_error_propagates(self, dao: BacktestDAO) -> None:
        dao._check_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.execute = AsyncMock(side_effect=asyncio.CancelledError())
        mock_begin = AsyncMock()
        mock_begin.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_begin.__aexit__ = AsyncMock(return_value=False)
        dao.engine.begin = MagicMock(return_value=mock_begin)

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            with pytest.raises(asyncio.CancelledError):
                await dao.delete_result("test_run_001")

    @pytest.mark.asyncio
    async def test_delete_result_shutdown_connection_error(self, dao: BacktestDAO) -> None:
        """R5: _guarded_begin 把 'no active connection' 转为 EngineDisposedError，必须传播。"""
        dao._check_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.execute = AsyncMock(side_effect=Exception("no active connection"))
        mock_begin = AsyncMock()
        mock_begin.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_begin.__aexit__ = AsyncMock(return_value=False)
        dao.engine.begin = MagicMock(return_value=mock_begin)

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            with pytest.raises(EngineDisposedError):
                await dao.delete_result("test_run_001")

    @pytest.mark.asyncio
    async def test_delete_result_cache_manager_disposed(self, dao: BacktestDAO) -> None:
        """R5: 引擎 disposed 时 _check_engine 抛 EngineDisposedError，必须传播。"""
        # review03-C11: 释放状态由 engine_provider 提供，替代旧 CacheManager._instance 模拟
        with patch("data.persistence.engine_provider.is_disposed", return_value=True):
            with pytest.raises(EngineDisposedError):
                await dao.delete_result("test_run_001")

    @pytest.mark.asyncio
    async def test_delete_result_engine_not_initialized(self, dao: BacktestDAO) -> None:
        dao._check_engine = MagicMock(side_effect=RuntimeError("Engine not initialized"))

        with pytest.raises(RuntimeError, match="Engine not initialized"):
            await dao.delete_result("test_run_001")


class TestBacktestDAOJsonbSerialization:
    """JSONB date/datetime 序列化测试"""

    @pytest.mark.asyncio
    async def test_save_result_serializes_dates_and_datetimes(
        self,
        dao: BacktestDAO,
        backtest_config: BacktestConfig,
    ) -> None:
        """nav_curve 的 date 列与 trades 的 datetime 列应转为 ISO 字符串。"""
        dao._save_upsert = AsyncMock(return_value=1)

        result = {
            "run_id": "test_serialization",
            "strategy_name": "test_strategy",
            "config": backtest_config,
            "metrics": {},
            "nav_curve": pl.DataFrame(
                {
                    "trade_date": [date(2024, 1, 1), date(2024, 1, 2)],
                    "nav": [1_000_000.0, 1_010_000.0],
                }
            ),
            "trades": pl.DataFrame(
                {
                    "trade_time": [datetime(2024, 1, 1, 10, 30, 0)],
                    "ts_code": ["000001.SZ"],
                }
            ),
            "period_stats": pl.DataFrame(
                {
                    "period": ["2024-01"],
                    "return": [0.01],
                }
            ),
            "duration_ms": 100,
        }

        await dao.save_result(result)

        call_args = dao._save_upsert.call_args
        df = call_args[0][0]
        record = df.iloc[0]

        nav_curve_json = record["nav_curve_json"]
        assert len(nav_curve_json) == 2
        for row in nav_curve_json:
            assert isinstance(row["trade_date"], str)
        assert nav_curve_json[0]["trade_date"] == "2024-01-01"
        assert nav_curve_json[1]["trade_date"] == "2024-01-02"

        trades_json = record["trades_json"]
        assert len(trades_json) == 1
        assert isinstance(trades_json[0]["trade_time"], str)
        assert trades_json[0]["trade_time"] == "2024-01-01T10:30:00"

    @pytest.mark.asyncio
    async def test_save_result_serializes_config_and_quality_json(
        self,
        dao: BacktestDAO,
        backtest_config: BacktestConfig,
    ) -> None:
        """BT-03: config_json/quality_json 中嵌套的 date 应转为 ISO 字符串，可直接落 JSONB。"""
        dao._save_upsert = AsyncMock(return_value=1)

        result = {
            "run_id": "test_jsonb_meta",
            "strategy_name": "test_strategy",
            "config": backtest_config,
            "metrics": {},
            "duration_ms": 100,
            "config_json": {
                "start_date": date(2024, 1, 1),
                "end_date": date(2024, 1, 31),
                "initial_capital": 1_000_000.0,
            },
            "quality_json": {
                "data_warnings": ["suspend_data_absent: ..."],
                "failed_signal_dates": [{"signal_date": date(2024, 1, 2)}],
                "delist_loss_amount": 150.5,
                "has_real_score": True,
            },
        }

        await dao.save_result(result)

        call_args = dao._save_upsert.call_args
        df = call_args[0][0]
        record = df.iloc[0]

        assert record["config_json"]["start_date"] == "2024-01-01"
        assert record["config_json"]["end_date"] == "2024-01-31"
        assert record["quality_json"]["failed_signal_dates"][0]["signal_date"] == "2024-01-02"

    @pytest.mark.asyncio
    async def test_save_result_jsonb_meta_default_none(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        """BT-03: 旧 dict 无 config_json/quality_json 键时，DF 该列取 None 而非报错。"""
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(_result_to_dict(backtest_result))

        call_args = dao._save_upsert.call_args
        df = call_args[0][0]
        record = df.iloc[0]
        assert record["config_json"] is None
        assert record["quality_json"] is None

    @pytest.mark.asyncio
    async def test_list_results_has_warnings_true(self, dao: BacktestDAO) -> None:
        mock_df = pd.DataFrame(
            {
                "run_id": ["run1"],
                "strategy_name": ["strategy1"],
                "start_date": [date(2024, 1, 1)],
                "end_date": [date(2024, 1, 31)],
                "sharpe_ratio": [1.5],
                "max_drawdown": [0.05],
                "executed_at": [datetime(2024, 1, 31)],
                "quality_json": [{"data_warnings": ["suspend_data_absent: ..."]}],
            }
        )
        dao._read_db_select = AsyncMock(return_value=mock_df)

        results = await dao.list_results()

        assert len(results) == 1
        assert results[0]["has_warnings"] is True

    @pytest.mark.asyncio
    async def test_list_results_has_warnings_true_on_failed_signal_dates(
        self,
        dao: BacktestDAO,
    ) -> None:
        """BT-03: 仅 failed_signal_dates 非空也应判定 has_warnings=True（策略运行失败日视为不可靠）。"""
        mock_df = pd.DataFrame(
            {
                "run_id": ["run1"],
                "strategy_name": ["strategy1"],
                "start_date": [date(2024, 1, 1)],
                "end_date": [date(2024, 1, 31)],
                "sharpe_ratio": [1.5],
                "max_drawdown": [0.05],
                "executed_at": [datetime(2024, 1, 31)],
                "quality_json": [{"data_warnings": [], "failed_signal_dates": [{"signal_date": "2024-01-02"}]}],
            }
        )
        dao._read_db_select = AsyncMock(return_value=mock_df)

        results = await dao.list_results()

        assert len(results) == 1
        assert results[0]["has_warnings"] is True

    @pytest.mark.asyncio
    async def test_list_results_has_warnings_false_when_empty(self, dao: BacktestDAO) -> None:
        mock_df = pd.DataFrame(
            {
                "run_id": ["run1"],
                "strategy_name": ["strategy1"],
                "start_date": [date(2024, 1, 1)],
                "end_date": [date(2024, 1, 31)],
                "sharpe_ratio": [1.5],
                "max_drawdown": [0.05],
                "executed_at": [datetime(2024, 1, 31)],
                "quality_json": [{"data_warnings": []}],
            }
        )
        dao._read_db_select = AsyncMock(return_value=mock_df)

        results = await dao.list_results()

        assert len(results) == 1
        assert results[0]["has_warnings"] is False

    @pytest.mark.asyncio
    async def test_list_results_has_warnings_false_when_null(self, dao: BacktestDAO) -> None:
        """BT-03: 存量记录 quality_json 为 NULL → has_warnings=False（视为无警告）。"""
        mock_df = pd.DataFrame(
            {
                "run_id": ["run1"],
                "strategy_name": ["strategy1"],
                "start_date": [date(2024, 1, 1)],
                "end_date": [date(2024, 1, 31)],
                "sharpe_ratio": [1.5],
                "max_drawdown": [0.05],
                "executed_at": [datetime(2024, 1, 31)],
                "quality_json": [None],
            }
        )
        dao._read_db_select = AsyncMock(return_value=mock_df)

        results = await dao.list_results()

        assert results[0]["has_warnings"] is False

    @pytest.mark.parametrize("quality", [float("nan"), [], "broken", True, 0])
    @pytest.mark.asyncio
    async def test_list_results_has_warnings_false_when_quality_not_dict(
        self,
        dao: BacktestDAO,
        quality: object,
    ) -> None:
        """D05-10: 非 dict JSONB（NaN/list/str/bool）不得触发 AttributeError。"""
        mock_df = pd.DataFrame(
            {
                "run_id": ["run1"],
                "strategy_name": ["strategy1"],
                "start_date": [date(2024, 1, 1)],
                "end_date": [date(2024, 1, 31)],
                "sharpe_ratio": [1.5],
                "max_drawdown": [0.05],
                "executed_at": [datetime(2024, 1, 31)],
                "quality_json": [quality],
            }
        )
        dao._read_db_select = AsyncMock(return_value=mock_df)

        results = await dao.list_results()

        assert results[0]["has_warnings"] is False

    @pytest.mark.asyncio
    async def test_save_result_empty_data_unaffected(
        self,
        dao: BacktestDAO,
        empty_result: BacktestResult,
    ) -> None:
        """nav_curve/trades/period_stats 为空时 JSONB 列保持空列表。"""
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(_result_to_dict(empty_result))

        call_args = dao._save_upsert.call_args
        df = call_args[0][0]
        record = df.iloc[0]

        assert record["nav_curve_json"] == []
        assert record["trades_json"] == []
        assert record["period_stats_json"] == []

    @pytest.mark.asyncio
    async def test_save_result_none_data_unaffected(
        self,
        dao: BacktestDAO,
        backtest_config: BacktestConfig,
    ) -> None:
        """nav_curve/trades/period_stats 为 None 时 JSONB 列保持空列表。"""
        dao._save_upsert = AsyncMock(return_value=1)

        result = {
            "run_id": "test_none",
            "strategy_name": "test_strategy",
            "config": backtest_config,
            "metrics": {},
            "nav_curve": None,
            "trades": None,
            "period_stats": None,
            "duration_ms": 100,
        }

        await dao.save_result(result)

        call_args = dao._save_upsert.call_args
        df = call_args[0][0]
        record = df.iloc[0]

        assert record["nav_curve_json"] == []
        assert record["trades_json"] == []
        assert record["period_stats_json"] == []

    def test_serialize_jsonb_value_plain_data_unchanged(self) -> None:
        """int/float/str/None/bool 等基础类型应原样返回。"""
        assert _serialize_jsonb_value(1) == 1
        assert _serialize_jsonb_value(1.5) == 1.5
        assert _serialize_jsonb_value("str") == "str"
        assert _serialize_jsonb_value(None) is None
        assert _serialize_jsonb_value(True) is True

    def test_serialize_jsonb_value_cleans_non_finite_floats(self) -> None:
        """D4-01: JSONB 载荷中的 NaN/±inf 递归归一为 None（缺失，R21）。"""
        assert _serialize_jsonb_value(float("nan")) is None
        assert _serialize_jsonb_value(float("inf")) is None
        assert _serialize_jsonb_value(float("-inf")) is None
        assert _serialize_jsonb_value([1.0, float("-inf")]) == [1.0, None]
        assert _serialize_jsonb_value({"a": float("nan"), "nested": {"b": float("inf")}}) == {
            "a": None,
            "nested": {"b": None},
        }

    def test_serialize_jsonb_value_converts_date_and_datetime(self) -> None:
        """date 转为 'YYYY-MM-DD'，datetime 转为 ISO 8601 带时间。"""
        assert _serialize_jsonb_value(date(2024, 1, 1)) == "2024-01-01"
        assert _serialize_jsonb_value(datetime(2024, 1, 1, 12, 0, 0)) == "2024-01-01T12:00:00"

    def test_serialize_jsonb_value_recurses_nested_structures(self) -> None:
        """嵌套 dict/list 中的 date/datetime 应递归转换。"""
        value = {
            "date": date(2024, 1, 1),
            "datetime": datetime(2024, 1, 1, 12, 0, 0),
            "nested": {
                "list": [date(2024, 1, 2), {"inner": date(2024, 1, 3)}],
                "scalar": 42,
            },
        }

        result = _serialize_jsonb_value(value)

        assert result == {
            "date": "2024-01-01",
            "datetime": "2024-01-01T12:00:00",
            "nested": {
                "list": ["2024-01-02", {"inner": "2024-01-03"}],
                "scalar": 42,
            },
        }


class TestBacktestDAODataFingerprintBaseline:
    """BT-03 MINOR-03：上次运行数据指纹基线查询（缺基线返回 None，R21）。"""

    @pytest.mark.asyncio
    async def test_returns_fingerprint_from_quality_json(self, dao: BacktestDAO) -> None:
        dao._check_engine = MagicMock()
        fingerprint = {
            "daily_quotes_row_count": 100,
            "daily_quotes_max_updated_at": "2024-01-31T00:00:00",
            "financial_reports_max_ann_date": "2023-12-31",
        }
        dao._read_db_select = AsyncMock(
            return_value=pd.DataFrame({"quality_json": [{"data_fingerprint": fingerprint}]})
        )

        result = await dao.get_latest_data_fingerprint_for_range("strategy1", date(2024, 1, 1), date(2024, 1, 31))

        assert result == fingerprint

    @pytest.mark.asyncio
    async def test_returns_none_when_no_rows(self, dao: BacktestDAO) -> None:
        dao._check_engine = MagicMock()
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())

        assert await dao.get_latest_data_fingerprint_for_range("s", date(2024, 1, 1), date(2024, 1, 31)) is None

    @pytest.mark.asyncio
    async def test_returns_none_when_quality_json_null(self, dao: BacktestDAO) -> None:
        """存量记录 quality_json 为 NULL → 无基线（R21：未知不伪装为未变）。"""
        dao._check_engine = MagicMock()
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"quality_json": [None]}))

        assert await dao.get_latest_data_fingerprint_for_range("s", date(2024, 1, 1), date(2024, 1, 31)) is None

    @pytest.mark.asyncio
    async def test_returns_none_when_no_fingerprint_key(self, dao: BacktestDAO) -> None:
        dao._check_engine = MagicMock()
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"quality_json": [{"data_warnings": []}]}))

        assert await dao.get_latest_data_fingerprint_for_range("s", date(2024, 1, 1), date(2024, 1, 31)) is None

    @pytest.mark.asyncio
    async def test_returns_none_when_fingerprint_not_dict(self, dao: BacktestDAO) -> None:
        dao._check_engine = MagicMock()
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame({"quality_json": [{"data_fingerprint": "oops"}]}))

        assert await dao.get_latest_data_fingerprint_for_range("s", date(2024, 1, 1), date(2024, 1, 31)) is None

    @pytest.mark.asyncio
    async def test_query_failure_returns_none(self, dao: BacktestDAO) -> None:
        dao._check_engine = MagicMock()
        dao._read_db_select = AsyncMock(side_effect=Exception("db error"))

        assert await dao.get_latest_data_fingerprint_for_range("s", date(2024, 1, 1), date(2024, 1, 31)) is None

    @pytest.mark.asyncio
    async def test_propagates_engine_disposed_at_entry(self, dao: BacktestDAO) -> None:
        dao._check_engine = MagicMock(side_effect=EngineDisposedError("disposed"))

        with pytest.raises(EngineDisposedError, match="disposed"):
            await dao.get_latest_data_fingerprint_for_range("s", date(2024, 1, 1), date(2024, 1, 31))

    @pytest.mark.asyncio
    async def test_propagates_engine_disposed_during_read(self, dao: BacktestDAO) -> None:
        dao._check_engine = MagicMock()
        dao._read_db_select = AsyncMock(side_effect=EngineDisposedError("disposed"))

        with pytest.raises(EngineDisposedError):
            await dao.get_latest_data_fingerprint_for_range("s", date(2024, 1, 1), date(2024, 1, 31))

    @pytest.mark.asyncio
    async def test_propagates_cancelled_error(self, dao: BacktestDAO) -> None:
        """R2：asyncio.CancelledError 不得被吞。"""
        dao._check_engine = MagicMock()
        dao._read_db_select = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await dao.get_latest_data_fingerprint_for_range("s", date(2024, 1, 1), date(2024, 1, 31))

    @pytest.mark.asyncio
    async def test_exclude_run_id_adds_filter(self, dao: BacktestDAO) -> None:
        dao._check_engine = MagicMock()
        dao._read_db_select = AsyncMock(return_value=pd.DataFrame())

        await dao.get_latest_data_fingerprint_for_range(
            "s", date(2024, 1, 1), date(2024, 1, 31), exclude_run_id="run_x"
        )

        stmt = dao._read_db_select.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "run_x" in compiled


class TestFailedSignalDatePersistence:
    """D12-001 / BT-03：失败日的表/日/原因经落库→重载→列表标记完整保留。"""

    @pytest.mark.asyncio
    async def test_failed_signal_dates_roundtrip_preserves_table_date_reason(self, dao: BacktestDAO) -> None:
        dao._save_upsert = AsyncMock(return_value=1)
        failed_entry = {
            "date": date(2024, 1, 2),
            "error": "[BacktestAdapter] Required data unavailable: screening_data (daily_quotes): DB read failed",
        }
        await dao.save_result(
            {
                "run_id": "test_failed_days",
                "strategy_name": "test_strategy",
                "config": None,
                "metrics": {},
                "duration_ms": 10,
                "quality_json": {"data_warnings": [], "failed_signal_dates": [failed_entry]},
            }
        )

        saved_record = dao._save_upsert.call_args[0][0].iloc[0]
        saved_entry = saved_record["quality_json"]["failed_signal_dates"][0]
        assert saved_entry["date"] == "2024-01-02"
        assert "daily_quotes" in saved_entry["error"]
        assert "DB read failed" in saved_entry["error"]

        # 重载：列表摘要必须把该记录标为 has_warnings=True（不得在持久化边界丢失）。
        dao._read_db_select = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "run_id": ["test_failed_days"],
                    "strategy_name": ["test_strategy"],
                    "start_date": [date(2024, 1, 1)],
                    "end_date": [date(2024, 1, 31)],
                    "sharpe_ratio": [1.0],
                    "max_drawdown": [0.1],
                    "executed_at": [datetime(2024, 1, 31)],
                    "quality_json": [saved_record["quality_json"]],
                }
            )
        )
        results = await dao.list_results()
        assert results[0]["has_warnings"] is True


def _list_df(quality_json: object) -> pd.DataFrame:
    """构造 list_results 所需的单行结果集（005-D05-11 可信度口径用例共用）。"""
    return pd.DataFrame(
        {
            "run_id": ["run1"],
            "strategy_name": ["strategy1"],
            "start_date": [date(2024, 1, 1)],
            "end_date": [date(2024, 1, 31)],
            "sharpe_ratio": [1.5],
            "max_drawdown": [0.05],
            "executed_at": [datetime(2024, 1, 31)],
            "quality_json": [quality_json],
        }
    )


class TestBacktestDAOOverflowMetricGuard:
    """005-D05-11：有限但超出 Numeric 量程的指标置 None，原值随 quality_json 落库（R21）。

    列量程见 BacktestResultModel：指标列为 Numeric(12, 6)（整数位 6）、win_rate 为
    Numeric(8, 4)（整数位 4）。超限写入会抛 NumericValueOutOfRangeError 使整条
    UPSERT 失败，回测结果整体落库丢失。
    """

    @pytest.mark.asyncio
    async def test_overflow_metric_nulled_and_original_recorded(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        result_dict = _result_to_dict(backtest_result)
        result_dict["metrics"] = {**backtest_result.metrics, "profit_factor": 12_345_678.9}
        result_dict["quality_json"] = {"data_warnings": []}
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(result_dict)

        record = dao._save_upsert.call_args[0][0].iloc[0]
        assert pd.isna(record["profit_factor"])
        # 原值不得静默丢弃：溢出是「该指标不可用」的已知信号，必须可回溯
        assert record["quality_json"]["overflow_metrics"] == {"profit_factor": 12_345_678.9}
        assert record["sharpe_ratio"] == 1.5

    @pytest.mark.asyncio
    async def test_negative_overflow_metric_nulled(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        """量程按绝对值判定：负向超限同样会溢出。"""
        result_dict = _result_to_dict(backtest_result)
        result_dict["metrics"] = {**backtest_result.metrics, "calmar_ratio": -9_999_999.5}
        result_dict["quality_json"] = {"data_warnings": []}
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(result_dict)

        record = dao._save_upsert.call_args[0][0].iloc[0]
        assert pd.isna(record["calmar_ratio"])
        assert record["quality_json"]["overflow_metrics"] == {"calmar_ratio": -9_999_999.5}

    @pytest.mark.asyncio
    async def test_win_rate_uses_numeric_8_4_limit(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        """win_rate 列为 Numeric(8, 4)：上限 1e4（远低于指标列的 1e6）。"""
        result_dict = _result_to_dict(backtest_result)
        result_dict["metrics"] = {**backtest_result.metrics, "win_rate": 12_345.0}
        result_dict["quality_json"] = {"data_warnings": []}
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(result_dict)

        record = dao._save_upsert.call_args[0][0].iloc[0]
        assert pd.isna(record["win_rate"])
        assert record["quality_json"]["overflow_metrics"] == {"win_rate": 12_345.0}

    @pytest.mark.asyncio
    async def test_win_rate_within_numeric_8_4_kept(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        """win_rate 量程内的取值原样保留（1.5 虽业务上非法，但不属溢出，不得改写）。"""
        result_dict = _result_to_dict(backtest_result)
        result_dict["metrics"] = {**backtest_result.metrics, "win_rate": 1.5}
        result_dict["quality_json"] = {"data_warnings": []}
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(result_dict)

        record = dao._save_upsert.call_args[0][0].iloc[0]
        assert record["win_rate"] == 1.5
        assert "overflow_metrics" not in record["quality_json"]

    @pytest.mark.asyncio
    async def test_boundary_value_rounding_up_to_limit_is_nulled(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        """999999.9999996 按落库精度四舍五入后为 1000000.000000 → 仍溢出。"""
        result_dict = _result_to_dict(backtest_result)
        result_dict["metrics"] = {**backtest_result.metrics, "ic_ir": 999_999.9999996}
        result_dict["quality_json"] = {"data_warnings": []}
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(result_dict)

        record = dao._save_upsert.call_args[0][0].iloc[0]
        assert pd.isna(record["ic_ir"])
        assert record["quality_json"]["overflow_metrics"]["ic_ir"] == 999_999.9999996

    @pytest.mark.asyncio
    async def test_boundary_value_just_below_limit_kept(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        """999999.999999 四舍五入后仍 < 1e6 → 可写，不得误置 None。"""
        result_dict = _result_to_dict(backtest_result)
        result_dict["metrics"] = {**backtest_result.metrics, "ic_ir": 999_999.999999}
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(result_dict)

        record = dao._save_upsert.call_args[0][0].iloc[0]
        assert record["ic_ir"] == 999_999.999999

    @pytest.mark.asyncio
    async def test_caller_quality_json_not_mutated(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        """quality_json 为调用方对象，溢出记录必须写入新 dict，不得就地修改。"""
        caller_quality = {"data_warnings": []}
        result_dict = _result_to_dict(backtest_result)
        result_dict["metrics"] = {**backtest_result.metrics, "profit_factor": 5_000_000.0}
        result_dict["quality_json"] = caller_quality
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(result_dict)

        assert caller_quality == {"data_warnings": []}
        assert dao._save_upsert.call_args[0][0].iloc[0]["quality_json"]["overflow_metrics"] == {
            "profit_factor": 5_000_000.0
        }

    @pytest.mark.asyncio
    async def test_overflow_with_non_dict_quality_payload_preserved(self, dao: BacktestDAO) -> None:
        """quality_json 非 dict（存量脏数据）时仍不得丢溢出信号，原载荷也须保留。"""
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(
            {
                "run_id": "test_out_of_range",
                "strategy_name": "test_strategy",
                "config": None,
                "metrics": {"sharpe_ratio": 3_000_000.0},
                "duration_ms": 10,
                "quality_json": "broken",
            }
        )

        quality = dao._save_upsert.call_args[0][0].iloc[0]["quality_json"]
        assert quality["overflow_metrics"] == {"sharpe_ratio": 3_000_000.0}
        assert quality["unparsed_quality_json"] == "broken"

    @pytest.mark.asyncio
    async def test_no_overflow_leaves_quality_json_untouched(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        result_dict = _result_to_dict(backtest_result)
        result_dict["quality_json"] = {"data_warnings": []}
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(result_dict)

        assert dao._save_upsert.call_args[0][0].iloc[0]["quality_json"] == {"data_warnings": []}


class TestBacktestDAOQualityWarningsCredibilityKey:
    """005-D05-11：列表页优先采信策略层 has_credibility_warnings，缺失时回落旧判定。"""

    @pytest.mark.asyncio
    async def test_performance_path_only_is_not_warning(self, dao: BacktestDAO) -> None:
        """纯慢路径提示（performance_path）→ 与详情页 ok 口径一致，不算带警告。"""
        dao._read_db_select = AsyncMock(
            return_value=_list_df(
                {
                    "data_warnings": ["[preload_range_too_wide] 2024-01-01-2024-01-31: 超宽"],
                    "has_credibility_warnings": False,
                }
            )
        )

        results = await dao.list_results()

        assert results[0]["has_warnings"] is False

    @pytest.mark.asyncio
    async def test_credibility_key_true_wins_over_empty_warnings(self, dao: BacktestDAO) -> None:
        """失败交易日等信号可能不在 data_warnings 中，新键为 True 即判带警告。"""
        dao._read_db_select = AsyncMock(return_value=_list_df({"data_warnings": [], "has_credibility_warnings": True}))

        results = await dao.list_results()

        assert results[0]["has_warnings"] is True

    @pytest.mark.asyncio
    async def test_legacy_record_without_key_falls_back(self, dao: BacktestDAO) -> None:
        """存量记录无新键 → 回落 data_warnings/failed_signal_dates 旧判定（向后兼容）。"""
        dao._read_db_select = AsyncMock(
            return_value=_list_df({"data_warnings": ["[suspend_data_absent] x"], "failed_signal_dates": []})
        )

        results = await dao.list_results()

        assert results[0]["has_warnings"] is True

    @pytest.mark.asyncio
    async def test_non_bool_key_falls_back_to_legacy(self, dao: BacktestDAO) -> None:
        """新键非布尔（脏数据 1/0/字符串）不得被当作真值采信，回落旧判定。"""
        dao._read_db_select = AsyncMock(return_value=_list_df({"data_warnings": [], "has_credibility_warnings": 1}))

        results = await dao.list_results()

        assert results[0]["has_warnings"] is False


class TestNavCurveBenchmarkRoundTrip:
    """005-D05-11：基准曲线随 nav_curve_json 落库并可按行回读（R21 BT-03）。"""

    @pytest.mark.asyncio
    async def test_benchmark_return_persisted_with_nav_curve(
        self,
        dao: BacktestDAO,
        backtest_result: BacktestResult,
    ) -> None:
        dao._save_upsert = AsyncMock(return_value=1)

        await dao.save_result(backtest_result.to_persist_dict())

        rows = dao._save_upsert.call_args[0][0].iloc[0]["nav_curve_json"]
        assert [row["nav"] for row in rows] == [1_000_000.0, 1_010_000.0]
        assert [row["benchmark_return"] for row in rows] == [0.0, 0.008]

    def test_quality_has_warnings_prefers_credibility_key(self) -> None:
        """直接断言判定函数：新键优先，非布尔/缺失回落旧判定。"""
        assert _quality_has_warnings({"data_warnings": ["x"], "has_credibility_warnings": False}) is False
        assert _quality_has_warnings({"data_warnings": [], "has_credibility_warnings": True}) is True
        assert _quality_has_warnings({"data_warnings": ["x"]}) is True
        assert _quality_has_warnings({"has_credibility_warnings": "true"}) is False
