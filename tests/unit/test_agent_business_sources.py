"""E-01-5 回测严格读四分支：成功 / 不存在 / DB 失败 / disposed / 取消。"""

import asyncio
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from core.agent_types import AgentErrorCode, AgentServiceError, ReadState, SourceKind, VerificationState
from data.persistence.daos.base_dao import DatabaseQueryError, EngineDisposedError
from services.agent_service.business_sources import BusinessSnapshotRead, read_backtest_snapshot


class FakeReader:
    def __init__(self, *, row: dict | None = None, error: BaseException | None = None) -> None:
        self.row = row
        self.error = error
        self.calls: list[tuple[str, bool]] = []

    async def get_result(self, run_id: str, *, suppress_errors: bool = True) -> dict | None:
        self.calls.append((run_id, suppress_errors))
        if self.error is not None:
            raise self.error
        return self.row


def _row() -> dict:
    return {
        "run_id": "run-1",
        "strategy_name": "northbound",
        # backtest_results 的真实时间列是 executed_at（无 created_at）。
        "executed_at": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        "start_date": "2025-01-01",
        "end_date": "2025-12-31",
        "total_return": 0.123,
        "sharpe_ratio": float("nan"),
    }


class TestBacktestSnapshotRead:
    @pytest.mark.asyncio
    async def test_success_constructs_program_verified_source(self) -> None:
        reader = FakeReader(row=_row())
        result = await read_backtest_snapshot(reader, user_scope="u1", result_id="run-1")
        assert reader.calls == [("run-1", False)]
        assert result.read_state is ReadState.READY
        assert result.missing_reason is None
        assert result.source is not None
        source = result.source.source
        assert source.source_kind is SourceKind.BUSINESS_SNAPSHOT
        assert source.source_id == "backtest:run-1"
        assert len(source.digest) == 64
        assert source.available_at == "2026-01-02T03:04:05.000000Z"
        assert source.period == "2025-01-01/2025-12-31"
        assert result.source.verification is VerificationState.PROGRAM_VERIFIED

    @pytest.mark.asyncio
    async def test_missing_row_is_unavailable_not_ready(self) -> None:
        result = await read_backtest_snapshot(FakeReader(row=None), user_scope="u1", result_id="run-1")
        assert result == BusinessSnapshotRead(
            source=None, read_state=ReadState.UNAVAILABLE, missing_reason="result_not_found"
        )

    @pytest.mark.asyncio
    async def test_database_failure_is_persistence_unavailable(self) -> None:
        reader = FakeReader(error=DatabaseQueryError("db down"))
        with pytest.raises(AgentServiceError) as exc:
            await read_backtest_snapshot(reader, user_scope="u1", result_id="run-1")
        assert exc.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    @pytest.mark.asyncio
    async def test_disposed_engine_propagates(self) -> None:
        reader = FakeReader(error=EngineDisposedError("disposed"))
        raised = False
        try:
            await read_backtest_snapshot(reader, user_scope="u1", result_id="run-1")
        except EngineDisposedError as exc:
            raised = True
            assert type(exc) is EngineDisposedError
        assert raised is True
        assert reader.calls == [("run-1", False)]

    @pytest.mark.asyncio
    async def test_cancellation_is_never_swallowed(self) -> None:
        reader = FakeReader(error=asyncio.CancelledError())
        cancelled = False
        try:
            await read_backtest_snapshot(reader, user_scope="u1", result_id="run-1")
        except asyncio.CancelledError:
            cancelled = True
        assert cancelled is True

    @pytest.mark.asyncio
    async def test_cutoff_before_available_at_yields_no_source(self) -> None:
        result = await read_backtest_snapshot(
            FakeReader(row=_row()),
            user_scope="u1",
            result_id="run-1",
            cutoff="2026-01-01T00:00:00.000000Z",
        )
        assert result.source is None
        assert result.read_state is ReadState.UNAVAILABLE
        assert result.missing_reason == "available_after_cutoff"

    @pytest.mark.asyncio
    async def test_cutoff_after_available_at_keeps_source(self) -> None:
        result = await read_backtest_snapshot(
            FakeReader(row=_row()),
            user_scope="u1",
            result_id="run-1",
            cutoff="2026-02-01T00:00:00.000000Z",
        )
        assert result.source is not None
        assert result.source.source.source_id == "backtest:run-1"
        assert len(result.source.source.digest) == 64
        assert result.source.verification is VerificationState.PROGRAM_VERIFIED
        assert result.read_state is ReadState.READY

    @pytest.mark.asyncio
    async def test_cutoff_equal_to_available_at_is_unavailable(self) -> None:
        """R24：截止界为排他上界——恰在截止时点的披露不可见（与 _ensure_visible_at 对齐）。"""
        result = await read_backtest_snapshot(
            FakeReader(row=_row()),
            user_scope="u1",
            result_id="run-1",
            cutoff="2026-01-02T03:04:05.000000Z",
        )
        assert result.source is None
        assert result.read_state is ReadState.UNAVAILABLE
        assert result.missing_reason == "available_after_cutoff"

    @pytest.mark.asyncio
    async def test_cutoff_just_after_available_at_keeps_source(self) -> None:
        """紧邻正边界：可及时点严格早于截止界即可见。"""
        result = await read_backtest_snapshot(
            FakeReader(row=_row()),
            user_scope="u1",
            result_id="run-1",
            cutoff="2026-01-02T03:04:05.000001Z",
        )
        assert result.source is not None
        assert result.read_state is ReadState.READY
        assert result.missing_reason is None

    @pytest.mark.asyncio
    async def test_unknown_available_at_with_cutoff_is_not_mislabeled(self) -> None:
        # R21：时点未知 ≠ 晚于截止；必须给可审计的独立原因。
        row = _row()
        row.pop("executed_at")
        result = await read_backtest_snapshot(
            FakeReader(row=row),
            user_scope="u1",
            result_id="run-1",
            cutoff="2026-02-01T00:00:00.000000Z",
        )
        assert result.source is None
        assert result.read_state is ReadState.UNAVAILABLE
        assert result.missing_reason == "available_at_unknown"

    @pytest.mark.asyncio
    async def test_unknown_available_at_without_cutoff_stays_unknown(self) -> None:
        row = _row()
        row.pop("executed_at")
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert result.source is not None
        assert result.source.source.available_at is None
        assert result.read_state is ReadState.READY

    @pytest.mark.asyncio
    async def test_nat_available_at_is_unknown_not_an_exception(self) -> None:
        # N3：pandas NaT 是 datetime 实例；不得进入 astimezone 抛裸 ValueError。
        row = _row()
        row["executed_at"] = pd.NaT
        with_cutoff = await read_backtest_snapshot(
            FakeReader(row=row),
            user_scope="u1",
            result_id="run-1",
            cutoff="2026-02-01T00:00:00.000000Z",
        )
        assert with_cutoff.source is None
        assert with_cutoff.missing_reason == "available_at_unknown"
        without_cutoff = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert without_cutoff.source is not None
        assert without_cutoff.source.source.available_at is None

    @pytest.mark.asyncio
    async def test_naive_cutoff_rejected(self) -> None:
        with pytest.raises(AgentServiceError) as exc:
            await read_backtest_snapshot(
                FakeReader(row=_row()), user_scope="u1", result_id="run-1", cutoff="2026-02-01T00:00:00"
            )
        assert exc.value.code is AgentErrorCode.INPUT_INVALID

    @pytest.mark.asyncio
    async def test_naive_executed_at_is_zone_unknown_not_utc(self) -> None:
        """I64：无时区时间不得猜成 UTC；时区不可证时保留「未知」并给独立原因。"""
        row = _row()
        row["executed_at"] = datetime(2026, 1, 2, 3, 4, 5)
        without_cutoff = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        # P1-04：内容仍可读（受限读），但绝对时点保持 None，不补成 UTC。
        assert without_cutoff.source is not None
        assert without_cutoff.source.source.available_at is None
        assert without_cutoff.source.source.read_state is ReadState.UNKNOWN
        assert without_cutoff.read_state is ReadState.UNKNOWN
        assert without_cutoff.missing_reason == "available_at_zone_unknown"
        with_cutoff = await read_backtest_snapshot(
            FakeReader(row=row),
            user_scope="u1",
            result_id="run-1",
            cutoff="2026-02-01T00:00:00.000000Z",
        )
        # 给定截止界时时点未知不可放行；不得误报为「晚于截止」。
        assert with_cutoff.source is None
        assert with_cutoff.read_state is ReadState.UNAVAILABLE
        assert with_cutoff.missing_reason == "available_at_zone_unknown"

    @pytest.mark.asyncio
    async def test_pandas_naive_timestamp_is_zone_unknown(self) -> None:
        """生产 DAO 经 pandas 返回 naive Timestamp；同样不得补成 UTC。"""
        row = _row()
        row["executed_at"] = pd.Timestamp("2026-01-02 03:04:05")
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert result.source is not None
        assert result.source.source.available_at is None
        assert result.missing_reason == "available_at_zone_unknown"

    @pytest.mark.asyncio
    async def test_absolute_executed_at_utc_wins_over_legacy_naive_column(self) -> None:
        """P1-04：新列 executed_at_utc（timestamptz）优先于遗留 naive executed_at。"""
        row = _row()
        row["executed_at"] = datetime(2026, 1, 2, 3, 4, 5)
        row["executed_at_utc"] = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert result.read_state is ReadState.READY
        assert result.source is not None
        assert result.source.source.available_at == "2026-01-02T03:04:05.000000Z"
        assert result.source.source.read_state is ReadState.READY

    @pytest.mark.asyncio
    async def test_null_absolute_column_falls_back_to_legacy_naive_column(self) -> None:
        """存量行 executed_at_utc 为 NULL：仍按遗留列判定，不得当成「有绝对时点」。"""
        row = _row()
        row["executed_at_utc"] = None
        row["executed_at"] = datetime(2026, 1, 2, 3, 4, 5)
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert result.missing_reason == "available_at_zone_unknown"
        assert result.source is not None
        assert result.source.source.available_at is None

    @pytest.mark.asyncio
    async def test_absolute_timestamp_column_does_not_change_content_version(self) -> None:
        """新增绝对时点列不得改变内容版本摘要（否则升级后同一报告会重复建稿）。"""
        legacy_row = _row()
        with_absolute = dict(legacy_row)
        with_absolute["executed_at_utc"] = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        legacy = await read_backtest_snapshot(FakeReader(row=legacy_row), user_scope="u1", result_id="run-1")
        modern = await read_backtest_snapshot(FakeReader(row=with_absolute), user_scope="u1", result_id="run-1")
        assert legacy.source is not None and modern.source is not None
        assert legacy.source.source.digest == modern.source.source.digest

    @pytest.mark.asyncio
    async def test_date_only_value_is_not_padded_to_midnight(self) -> None:
        """纯日期不含时刻：不补 T00:00:00Z，按未知处理（设计正本「未知不补午夜」）。"""
        row = _row()
        row["executed_at"] = date(2026, 1, 2)
        result = await read_backtest_snapshot(
            FakeReader(row=row),
            user_scope="u1",
            result_id="run-1",
            cutoff="2026-02-01T00:00:00.000000Z",
        )
        assert result.source is None
        assert result.missing_reason == "available_at_unknown"

    @pytest.mark.asyncio
    async def test_aware_non_utc_timestamp_is_converted_to_utc(self) -> None:
        """自带偏移的时间按其时区换算为 UTC（不按本机时区近似）。"""
        row = _row()
        row["executed_at"] = datetime(2026, 1, 2, 11, 4, 5, tzinfo=timezone(timedelta(hours=8)))
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert result.source is not None
        assert result.source.source.available_at == "2026-01-02T03:04:05.000000Z"
        assert result.read_state is ReadState.READY


def _rich_row() -> dict:
    """带完整参数/指标/质量元数据的结果行（模拟 BT-03 起落库形态）。"""
    row = _row()
    row.update(
        {
            "annualized_return": 0.1,
            "max_drawdown": -0.2,
            "total_trades": 12,
            "app_version": "1.2.3",
            "duration_ms": 1234,
            "params_snapshot": {"lookback": 60, "top_k": 20, "delist_recovery_rate": 0.25},
            "config_json": {
                "initial_capital": 1000000.0,
                "price_adjustment": "qfq",
                "execution_price": "next_open",
                "rebalance_freq": "weekly",
                "delist_recovery_rate": 0.25,
            },
            "quality_json": {
                "data_warnings": [
                    "[range_quality_gaps] 2025-02-01-2025-02-03: 3 stocks affected. missing 2 trade days"
                ],
                "failed_signal_dates": [{"signal_date": "2025-03-01", "reason": "no candidates"}],
                "skipped_order_count": 2,
                "has_real_score": False,
                "real_score_ratio": 0.0,
            },
        }
    )
    return row


class TestBacktestSnapshotBody:
    """I75：按结果版本准备完整受管正文（参数/指标/告警/失败日/已知限制）。"""

    @pytest.mark.asyncio
    async def test_body_carries_params_metrics_warnings_and_failed_dates(self) -> None:
        result = await read_backtest_snapshot(FakeReader(row=_rich_row()), user_scope="u1", result_id="run-1")
        assert result.source is not None
        body = result.source.body_text
        assert body is not None
        assert body.startswith("# 回测结果 run-1")
        assert "策略参数 lookback：60" in body
        assert "策略参数 top_k：20" in body
        assert "复权口径：qfq" in body
        assert "成交价口径：next_open" in body
        assert "总收益（比例小数）：0.123" in body
        # NaN 不得渲染成 0 或「无」：显式未提供（R21）
        assert "夏普比率：未提供" in body
        assert "[range_quality_gaps]" in body
        assert "signal_date=2025-03-01" in body
        assert "reason=no candidates" in body
        assert "退市清算回收率假设：0.25" in body
        assert "DAT-08②" in body and "DAT-07" in body and "BT-05" in body
        assert "## 可用性说明" in body

    @pytest.mark.asyncio
    async def test_missing_quality_snapshot_is_unknown_not_clean(self) -> None:
        row = _rich_row()
        row.pop("quality_json")
        row.pop("config_json")
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert result.source is not None
        body = result.source.body_text or ""
        assert "质量快照：未提供" in body
        assert "失败日清单：未提供" in body
        assert "完整配置快照：未提供" in body
        assert "数据告警：无" not in body
        assert "失败日清单：无" not in body

    @pytest.mark.asyncio
    async def test_empty_warning_lists_are_explicit_no_warnings(self) -> None:
        row = _row()
        row["quality_json"] = {"data_warnings": [], "failed_signal_dates": []}
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert result.source is not None
        body = result.source.body_text or ""
        assert "数据告警：无（质量快照中为空列表）" in body
        assert "失败日清单：无（质量快照中为空列表）" in body

    @pytest.mark.asyncio
    async def test_body_is_deterministic_and_bound_to_result_version(self) -> None:
        first = await read_backtest_snapshot(FakeReader(row=_rich_row()), user_scope="u1", result_id="run-1")
        second = await read_backtest_snapshot(FakeReader(row=_rich_row()), user_scope="u1", result_id="run-1")
        assert first.source is not None and second.source is not None
        assert first.source.body_text == second.source.body_text
        assert first.source.body_text is not None
        assert f"结果版本（内容摘要前缀）：{first.source.source.digest[:12]}" in first.source.body_text

    @pytest.mark.asyncio
    async def test_unavailable_branch_has_no_body(self) -> None:
        result = await read_backtest_snapshot(FakeReader(row=None), user_scope="u1", result_id="run-1")
        assert result.source is None

    @pytest.mark.asyncio
    async def test_decimal_nan_metric_is_missing_not_a_value(self) -> None:
        # R21：数值列 NaN（Decimal）不得原样输出成「有效指标」。
        row = _row()
        row["sharpe_ratio"] = Decimal("NaN")
        row["calmar_ratio"] = Decimal("0.5")
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert result.source is not None
        body = result.source.body_text or ""
        assert "夏普比率：未提供" in body
        assert "卡玛比率：0.5" in body

    @pytest.mark.asyncio
    async def test_unknown_available_at_is_marked_unknown_in_body(self) -> None:
        row = _row()
        row.pop("executed_at")
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        body = (result.source.body_text or "") if result.source is not None else ""
        assert result.read_state is ReadState.READY
        assert "执行时点（UTC）：未知" in body


class TestBacktestSnapshotInputValidation:
    """输入/形态非法：显式错误分类，不构造可登记「已核验」来源（R21）。"""

    @pytest.mark.asyncio
    async def test_empty_result_id_rejected(self) -> None:
        with pytest.raises(AgentServiceError) as exc:
            await read_backtest_snapshot(FakeReader(row=_row()), user_scope="u1", result_id="")
        assert exc.value.code is AgentErrorCode.INPUT_INVALID

    @pytest.mark.asyncio
    async def test_non_mapping_row_rejected(self) -> None:
        reader = FakeReader()
        reader.row = ["not", "a", "row"]
        with pytest.raises(AgentServiceError) as exc:
            await read_backtest_snapshot(reader, user_scope="u1", result_id="run-1")
        assert exc.value.code is AgentErrorCode.PERSISTENCE_UNAVAILABLE

    @pytest.mark.asyncio
    async def test_invalid_cutoff_rejected(self) -> None:
        with pytest.raises(AgentServiceError) as exc:
            await read_backtest_snapshot(
                FakeReader(row=_row()), user_scope="u1", result_id="run-1", cutoff="not-a-timestamp"
            )
        assert exc.value.code is AgentErrorCode.INPUT_INVALID


class TestBacktestBodyDegradedMetadata:
    """正文缺失态：空参数快照 / 质量字段缺失或形态不可读均显式标注（R21）。"""

    @staticmethod
    async def _body(row: dict) -> str:
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert result.source is not None
        return result.source.body_text or ""

    @pytest.mark.asyncio
    async def test_period_missing_renders_not_provided(self) -> None:
        row = _row()
        row.pop("start_date")
        row.pop("end_date")
        body = await self._body(row)
        assert "区间：未提供" in body

    @pytest.mark.asyncio
    async def test_empty_params_snapshot_marked_empty(self) -> None:
        row = _row()
        row["params_snapshot"] = {}
        body = await self._body(row)
        assert "策略参数：未提供（参数快照为空）" in body

    @pytest.mark.asyncio
    async def test_missing_quality_fields_are_unknown_not_clean(self) -> None:
        row = _row()
        row["quality_json"] = {}
        body = await self._body(row)
        assert "数据告警：未提供（质量快照未含该字段，未知）" in body
        assert "失败日清单：未提供（质量快照未含该字段，未知）" in body

    @pytest.mark.asyncio
    async def test_malformed_quality_fields_marked_unreadable(self) -> None:
        row = _row()
        row["quality_json"] = {"data_warnings": "oops", "failed_signal_dates": "oops"}
        body = await self._body(row)
        assert "数据告警：未知（字段形态不可读）" in body
        assert "失败日清单：未知（字段形态不可读）" in body


class TestValueTextAndJsonSafe:
    """``_value_text`` / ``_json_safe`` 的非标量分支：日期、映射、numpy 标量。"""

    @pytest.mark.asyncio
    async def test_datetime_metric_rendered_isoformat(self) -> None:
        row = _row()
        row["total_return"] = datetime(2025, 1, 2, tzinfo=UTC)
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert result.read_state is ReadState.READY
        assert result.source is not None
        assert "总收益（比例小数）：2025-01-02T00:00:00+00:00" in (result.source.body_text or "")

    @pytest.mark.asyncio
    async def test_mapping_metric_rendered_as_sorted_json(self) -> None:
        row = _row()
        row["total_return"] = {"b": 2, "a": 1}
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert result.read_state is ReadState.READY
        assert result.source is not None
        assert '总收益（比例小数）：{"a": 1, "b": 2}' in (result.source.body_text or "")

    @pytest.mark.asyncio
    async def test_numpy_scalar_normalized_for_digest_and_body(self) -> None:
        row = _row()
        row["total_trades"] = np.int64(7)
        result = await read_backtest_snapshot(FakeReader(row=row), user_scope="u1", result_id="run-1")
        assert result.read_state is ReadState.READY
        assert result.source is not None
        assert "交易笔数：7" in (result.source.body_text or "")
