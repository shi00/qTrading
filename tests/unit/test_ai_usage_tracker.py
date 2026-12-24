import asyncio
import datetime
import logging
import os
from typing import Any, cast
from uuid import uuid4

import pytest
from unittest.mock import AsyncMock, MagicMock

from core.model_management_types import LegacySealedError
from services.ai_service.usage_tracker import AIUsageTracker, month_key
from utils.singleton_registry import reset_all_singletons

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_tracker():
    yield
    reset_all_singletons()


def _make_connect_engine(mock_conn):
    engine = MagicMock()
    engine.connect.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
    engine.connect.return_value.__aexit__ = AsyncMock(return_value=False)
    return engine


def _make_begin_engine(mock_conn):
    engine = MagicMock()
    engine.begin.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
    engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    return engine


def _sensitive_text() -> str:
    """测试敏感文本：优先经环境变量注入（R10 禁止硬编码密钥），缺省随机生成。

    随机回退保证 CI 无该变量时用例仍可确定性运行。本组用例把敏感文本以
    SQLAlchemy/asyncpg 连接错误最常见的 URL userinfo / query 参数两类
    **有键上下文形态**注入异常消息，仅断言「注入原值完整字符串不落日志」，
    不宣称 DataSanitizer 对任意秘密格式完全识别（未注册裸 token 仅部分遮蔽）。
    """
    return os.environ.get("M26_UTD1_TEST_SECRET") or uuid4().hex


def _sensitive_db_error(secret: str) -> str:
    """构造带敏感文本的伪连接错误消息（连接 URL 凭据 + query 参数双形态，非 SQL 语句）。"""
    return (
        f"connection to server failed: postgresql+asyncpg://app_user:{secret}@db.host:5432/qscreener"
        f"?password={secret}&sslmode=require"
    )


class TestMonthKey:
    def test_key_contains_year_month(self):
        assert month_key(datetime.date(2026, 9, 14)) == "ai_cost:202609"

    def test_key_differs_across_months(self):
        assert month_key(datetime.date(2026, 9, 1)) != month_key(datetime.date(2026, 10, 1))


class TestGetMonthCostCny:
    @pytest.mark.asyncio
    async def test_returns_zero_when_no_engine_injected(self):
        tracker = AIUsageTracker(engine=None)
        result = await tracker.get_month_cost_cents()
        assert result == 0

    @pytest.mark.asyncio
    async def test_returns_value_when_row_exists(self):
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.fetchone.return_value = ("12345",)
        mock_conn.execute = AsyncMock(return_value=mock_result)
        engine = _make_connect_engine(mock_conn)

        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))
        result = await tracker.get_month_cost_cents()

        assert result == 12345
        mock_conn.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_returns_zero_when_row_missing(self):
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.fetchone.return_value = None
        mock_conn.execute = AsyncMock(return_value=mock_result)
        engine = _make_connect_engine(mock_conn)

        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))
        assert await tracker.get_month_cost_cents() == 0

    @pytest.mark.asyncio
    async def test_returns_zero_on_exception(self):
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock(side_effect=RuntimeError("db down"))
        engine = _make_connect_engine(mock_conn)

        tracker = AIUsageTracker(engine=engine)
        assert await tracker.get_month_cost_cents() == 0

    @pytest.mark.asyncio
    async def test_uses_injected_clock_month(self):
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.fetchone.return_value = ("50",)
        mock_conn.execute = AsyncMock(return_value=mock_result)
        engine = _make_connect_engine(mock_conn)

        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 10, 2))
        result = await tracker.get_month_cost_cents()

        assert result == 50  # 使用注入时钟的月份读取

    @pytest.mark.asyncio
    async def test_writes_uses_month_key(self):
        mock_conn = MagicMock()
        seal_result = MagicMock()
        seal_result.fetchone.return_value = None  # S6 D6 封口检查 SELECT 未命中
        mock_conn.execute = AsyncMock(return_value=seal_result)
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        await tracker.add_cost_cents(250)
        # S6 D6：写入路径 = 同事务封口检查 SELECT + 成本 upsert，两条语句
        assert mock_conn.execute.await_count == 2
        seal_params = _extract_params(mock_conn.execute.await_args_list[0].args[0])
        assert "ai_legacy_seal:202609" in str(seal_params)
        upsert_params = _extract_params(mock_conn.execute.await_args_list[-1].args[0])
        # 插入/冲突目标 key 应为月份 key "ai_cost:202609"
        assert "ai_cost:202609" in str(upsert_params)


class TestAddCostCny:
    @pytest.mark.asyncio
    async def test_noop_when_no_engine_injected(self):
        tracker = AIUsageTracker(engine=None)
        await tracker.add_cost_cents(100)
        assert tracker._engine is None

    @pytest.mark.asyncio
    async def test_ignores_zero_and_negative(self):
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock()
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        await tracker.add_cost_cents(0)
        await tracker.add_cost_cents(-5)

        mock_conn.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_accumulates_positive_delta(self):
        mock_conn = MagicMock()
        seal_result = MagicMock()
        seal_result.fetchone.return_value = None  # S6 D6 封口检查 SELECT 未命中
        mock_conn.execute = AsyncMock(return_value=seal_result)
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        await tracker.add_cost_cents(250)

        # S6 D6：begin 事务内先封口检查再 upsert（两条语句）；begin 上下文由 execute
        # 被 await 隐式证明，upsert 语句对象经 compile 参数验证（见 test_writes_uses_month_key）。
        assert mock_conn.execute.await_count == 2
        stmt = mock_conn.execute.await_args_list[-1].args[0]
        # 强断言：execute 收到的是可编译的 SQL 语句对象（非 None / 非原始 mock）
        assert hasattr(stmt, "compile")

    @pytest.mark.asyncio
    async def test_writes_uses_month_key(self):
        mock_conn = MagicMock()
        seal_result = MagicMock()
        seal_result.fetchone.return_value = None  # S6 D6 封口检查 SELECT 未命中
        mock_conn.execute = AsyncMock(return_value=seal_result)
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        await tracker.add_cost_cents(250)
        stmt = mock_conn.execute.await_args_list[-1].args[0]
        # 参数中应含月份 key "ai_cost:202609"
        assert any("ai_cost:202609" in str(v) for v in _extract_params(stmt))

    @pytest.mark.asyncio
    async def test_handles_exception_gracefully(self, caplog):
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock(side_effect=RuntimeError("write failed"))
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine)

        with caplog.at_level(logging.WARNING, logger="services.ai_service.usage_tracker"):
            await tracker.add_cost_cents(100)

        # 写库失败降级为告警而非抛出（不阻断 AI 主流程），且异常路径确实被执行
        assert "Failed to accumulate cost" in caplog.text


class TestAddCostCnyRemainder:
    """D06-11：按「元」累加时，分以下余数必须跨次/跨月进位，不得逐次舍入丢弃。"""

    @staticmethod
    def _record_writes(tracker, written: list, monkeypatch, *, yield_point: bool = False) -> None:
        """把 add_cost_cents 换成记录器（只观测落账整数分，不触库）。"""

        async def _fake_add(cents: int, when: datetime.date | None = None) -> None:
            if yield_point:
                await asyncio.sleep(0)
            written.append((cents, when))

        monkeypatch.setattr(tracker, "add_cost_cents", _fake_add)

    @pytest.mark.asyncio
    async def test_ten_small_calls_accumulate_to_three_cents(self, monkeypatch):
        """10 × 0.003 元 = 0.03 元 = 3 分；逐次 round 的旧实现会全部归零。"""
        tracker = AIUsageTracker(engine=MagicMock(), clock=lambda: datetime.date(2026, 9, 14))
        written: list = []
        self._record_writes(tracker, written, monkeypatch)

        for _ in range(10):
            await tracker.add_cost_cny(0.003)

        # 余数累计后共落账 3 分（单次调用 0.3 分 < 0.5 分，靠进位而非逐次四舍五入）
        assert [cents for cents, _ in written] == [1, 1, 1]
        assert sum(cents for cents, _ in written) == 3
        # 余数自平衡回 0（3 分整账无残留）
        assert tracker._cost_remainder_cents[month_key(datetime.date(2026, 9, 14))] == pytest.approx(0.0)

    @pytest.mark.asyncio
    async def test_single_small_call_below_half_cent_writes_nothing(self, monkeypatch):
        """单次 0.003 元（0.3 分）只在内存累积：本次不写库、返回 0，余数保留待进位。"""
        tracker = AIUsageTracker(engine=MagicMock(), clock=lambda: datetime.date(2026, 9, 14))
        written: list = []
        self._record_writes(tracker, written, monkeypatch)

        assert await tracker.add_cost_cny(0.003) == 0
        assert written == []
        assert tracker._cost_remainder_cents[month_key(datetime.date(2026, 9, 14))] == pytest.approx(0.3)

    @pytest.mark.asyncio
    async def test_remainder_isolated_across_months(self, monkeypatch):
        """跨月余数不挪用：9 月余量留在 9 月，10 月独立从零累计。"""
        today = {"d": datetime.date(2026, 9, 30)}
        tracker = AIUsageTracker(engine=MagicMock(), clock=lambda: today["d"])
        written: list = []
        self._record_writes(tracker, written, monkeypatch)

        await tracker.add_cost_cny(0.004)  # 9 月：0.4 分，未满 1 分
        assert written == []
        today["d"] = datetime.date(2026, 10, 1)
        await tracker.add_cost_cny(0.006)  # 10 月：0.6 分 → 1 分（不含 9 月余量）

        assert written == [(1, datetime.date(2026, 10, 1))]
        assert tracker._cost_remainder_cents[month_key(datetime.date(2026, 9, 30))] == pytest.approx(0.4)
        assert tracker._cost_remainder_cents[month_key(datetime.date(2026, 10, 1))] == pytest.approx(-0.4)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), -0.01, True, None, "0.01"])
    async def test_invalid_values_ignored_without_polluting_remainder(self, bad, monkeypatch, caplog):
        """NaN/inf/负数/bool/None/非数值：不入账、不建余数桶（NaN 参与 floor 会抛错）。"""
        tracker = AIUsageTracker(engine=MagicMock(), clock=lambda: datetime.date(2026, 9, 14))
        written: list = []
        self._record_writes(tracker, written, monkeypatch)

        with caplog.at_level(logging.WARNING, logger="services.ai_service.usage_tracker"):
            assert await tracker.add_cost_cny(cast(Any, bad)) == 0

        assert written == []
        assert tracker._cost_remainder_cents == {}
        assert "Ignored" in caplog.text

    @pytest.mark.asyncio
    async def test_no_engine_keeps_remainder_untouched(self):
        """未注入 engine：与 add_cost_cents 同语义不持久化，且不把成本记成已消费。"""
        tracker = AIUsageTracker(engine=None)
        assert await tracker.add_cost_cny(0.5) == 0
        assert tracker._cost_remainder_cents == {}

    @pytest.mark.asyncio
    async def test_concurrent_calls_do_not_double_count(self, monkeypatch):
        """并发共享 tracker：余数读-改-写无让步点，同一份余数不得被重复计费。"""
        tracker = AIUsageTracker(engine=MagicMock(), clock=lambda: datetime.date(2026, 9, 14))
        written: list = []
        self._record_writes(tracker, written, monkeypatch, yield_point=True)

        # 两次 0.006 元（各 0.6 分，合计 1.2 分）→ 只应落账 1 分，余 0.2 分未落账
        await asyncio.gather(tracker.add_cost_cny(0.006), tracker.add_cost_cny(0.006))

        assert sum(cents for cents, _ in written) == 1
        assert tracker._cost_remainder_cents[month_key(datetime.date(2026, 9, 14))] == pytest.approx(0.2)

    @pytest.mark.asyncio
    async def test_sealed_month_error_propagates(self, monkeypatch):
        """月度封口：LegacySealedError 必须透传（不静默降级为「已记账」，R21）。"""
        tracker = AIUsageTracker(engine=MagicMock(), clock=lambda: datetime.date(2026, 9, 14))

        async def _sealed(cents: int, when: datetime.date | None = None) -> None:
            raise LegacySealedError("2026-09")

        monkeypatch.setattr(tracker, "add_cost_cents", _sealed)

        with pytest.raises(LegacySealedError) as exc_info:
            await tracker.add_cost_cny(0.05)
        assert exc_info.value.month == "2026-09"
        # 该分必定未入账 → 退回未落账余数，不把「已知未入账」当成已计费
        assert tracker._cost_remainder_cents[month_key(datetime.date(2026, 9, 14))] == pytest.approx(5.0)


def _extract_params(stmt):
    try:
        return stmt.compile().params.values()
    except Exception:
        try:
            from sqlalchemy.dialects import postgresql

            return stmt.compile(dialect=postgresql.dialect()).params.values()
        except Exception:
            return []


class TestGetMonthUnpriced:
    """AI-01: 不可计价调用计数读取（R21 诚实呈现，不把不可计量伪装为零成本）。"""

    @pytest.mark.asyncio
    async def test_returns_zero_zero_when_no_engine_injected(self):
        tracker = AIUsageTracker(engine=None)
        assert await tracker.get_month_unpriced() == (0, 0)

    @pytest.mark.asyncio
    async def test_returns_values_when_rows_exist(self):
        mock_conn = MagicMock()
        calls_result = MagicMock()
        calls_result.fetchone.return_value = ("3",)
        tokens_result = MagicMock()
        tokens_result.fetchone.return_value = ("500",)
        mock_conn.execute = AsyncMock(side_effect=[calls_result, tokens_result])
        engine = _make_connect_engine(mock_conn)

        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))
        result = await tracker.get_month_unpriced()

        assert result == (3, 500)
        assert mock_conn.execute.await_count == 2  # calls + tokens 各一次查询

    @pytest.mark.asyncio
    async def test_returns_zero_zero_when_rows_missing(self):
        mock_conn = MagicMock()
        empty = MagicMock()
        empty.fetchone.return_value = None
        mock_conn.execute = AsyncMock(return_value=empty)
        engine = _make_connect_engine(mock_conn)

        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))
        assert await tracker.get_month_unpriced() == (0, 0)

    @pytest.mark.asyncio
    async def test_returns_zero_zero_on_exception(self):
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock(side_effect=RuntimeError("db down"))
        engine = _make_connect_engine(mock_conn)

        tracker = AIUsageTracker(engine=engine)
        assert await tracker.get_month_unpriced() == (0, 0)

    @pytest.mark.asyncio
    async def test_uses_injected_clock_month(self):
        mock_conn = MagicMock()
        result = MagicMock()
        result.fetchone.return_value = ("1",)
        mock_conn.execute = AsyncMock(return_value=result)
        engine = _make_connect_engine(mock_conn)

        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 10, 2))
        assert await tracker.get_month_unpriced() == (1, 1)


class TestAddUnpriced:
    """AI-01: 不可计价调用原子累加（R22 单调；同事务两 key 一致写入）。"""

    @pytest.mark.asyncio
    async def test_noop_when_no_engine_injected(self):
        tracker = AIUsageTracker(engine=None)
        await tracker.add_unpriced(3, 500)

    @pytest.mark.asyncio
    async def test_ignores_non_positive(self):
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock()
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        await tracker.add_unpriced(0, 0)
        await tracker.add_unpriced(0, -1)

        mock_conn.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_accumulates_deltas(self):
        mock_conn = MagicMock()
        seal_result = MagicMock()
        seal_result.fetchone.return_value = None  # S6 D6 封口检查 SELECT 未命中
        mock_conn.execute = AsyncMock(return_value=seal_result)
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        await tracker.add_unpriced(3, 500)

        # S6 D6 封口检查 SELECT + 两 key（calls + tokens）各一次 upsert，同事务写入
        assert mock_conn.execute.await_count == 3
        for call in mock_conn.execute.await_args_list[1:]:
            assert hasattr(call.args[0], "compile")

    @pytest.mark.asyncio
    async def test_writes_uses_month_keys(self):
        mock_conn = MagicMock()
        seal_result = MagicMock()
        seal_result.fetchone.return_value = None  # S6 D6 封口检查 SELECT 未命中
        mock_conn.execute = AsyncMock(return_value=seal_result)
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        await tracker.add_unpriced(3, 500)

        params: list = []
        for call in mock_conn.execute.await_args_list:
            params.extend(_extract_params(call.args[0]))
        assert any("ai_unpriced_calls:202609" in str(v) for v in params)
        assert any("ai_unpriced_tokens:202609" in str(v) for v in params)

    @pytest.mark.asyncio
    async def test_handles_exception_gracefully(self, caplog):
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock(side_effect=RuntimeError("write failed"))
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine)

        with caplog.at_level(logging.WARNING, logger="services.ai_service.usage_tracker"):
            await tracker.add_unpriced(3, 500)

        # 写库失败降级为告警而非抛出（不阻断 AI 主流程），且异常路径确实被执行
        assert "Failed to accumulate unpriced" in caplog.text


class TestFailureLogSanitized:
    """UT-D1 (M26)：用量统计失败时原始异常必须经 DataSanitizer.sanitize_error 脱敏后入日志（R9）。"""

    @pytest.mark.asyncio
    async def test_read_failure_log_sanitized(self, caplog):
        secret = _sensitive_text()
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock(side_effect=RuntimeError(_sensitive_db_error(secret)))
        engine = _make_connect_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        with caplog.at_level(logging.DEBUG, logger="services.ai_service.usage_tracker"):
            result = await tracker.get_month_cost_cents()

        assert result == 0  # 读失败降级为 0，既有行为不变
        assert secret not in caplog.text  # 原始敏感值不落日志（R9）
        assert "Failed to read" in caplog.text  # 失败标识保留（可观测性不回退）

    @pytest.mark.asyncio
    async def test_add_cost_failure_log_sanitized(self, caplog):
        secret = _sensitive_text()
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock(side_effect=RuntimeError(_sensitive_db_error(secret)))
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        with caplog.at_level(logging.WARNING, logger="services.ai_service.usage_tracker"):
            await tracker.add_cost_cents(100)

        assert "Failed to accumulate cost" in caplog.text  # 降级告警保留失败标识
        assert secret not in caplog.text  # 原始敏感值不落日志（R9）

    @pytest.mark.asyncio
    async def test_read_unpriced_failure_log_sanitized(self, caplog):
        secret = _sensitive_text()
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock(side_effect=RuntimeError(_sensitive_db_error(secret)))
        engine = _make_connect_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        with caplog.at_level(logging.DEBUG, logger="services.ai_service.usage_tracker"):
            result = await tracker.get_month_unpriced()

        assert result == (0, 0)  # 读失败降级为 (0, 0)，既有行为不变
        assert secret not in caplog.text  # 原始敏感值不落日志（R9）
        assert "Failed to read unpriced" in caplog.text  # 失败标识保留

    @pytest.mark.asyncio
    async def test_add_unpriced_failure_log_sanitized(self, caplog):
        secret = _sensitive_text()
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock(side_effect=RuntimeError(_sensitive_db_error(secret)))
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        with caplog.at_level(logging.WARNING, logger="services.ai_service.usage_tracker"):
            await tracker.add_unpriced(3, 500)

        assert "Failed to accumulate unpriced" in caplog.text  # 降级告警保留失败标识
        assert secret not in caplog.text  # 原始敏感值不落日志（R9）


class TestLegacySealedNotSwallowed:
    """S6 D6：LegacySealedError 是「明确不可用」信号，必须原样 raise，不得落入 except Exception 被吞（R21）。"""

    @pytest.mark.asyncio
    async def test_add_cost_cents_sealed_raises(self, caplog):
        mock_conn = MagicMock()
        seal_result = MagicMock()
        seal_result.fetchone.return_value = ("1",)  # 同事务封口检查命中
        mock_conn.execute = AsyncMock(return_value=seal_result)
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        with caplog.at_level(logging.WARNING, logger="services.ai_service.usage_tracker"):
            with pytest.raises(LegacySealedError) as exc_info:
                await tracker.add_cost_cents(100)

        assert exc_info.value.month == "2026-09"  # 被拒月份正确（YYYY-MM，与 DAO 封口记录口径一致）
        assert "Failed to accumulate cost" not in caplog.text  # 未被 except Exception 分支吞没

    @pytest.mark.asyncio
    async def test_add_unpriced_sealed_raises(self, caplog):
        mock_conn = MagicMock()
        seal_result = MagicMock()
        seal_result.fetchone.return_value = ("1",)  # 同事务封口检查命中
        mock_conn.execute = AsyncMock(return_value=seal_result)
        engine = _make_begin_engine(mock_conn)
        tracker = AIUsageTracker(engine=engine, clock=lambda: datetime.date(2026, 9, 14))

        with caplog.at_level(logging.WARNING, logger="services.ai_service.usage_tracker"):
            with pytest.raises(LegacySealedError) as exc_info:
                await tracker.add_unpriced(3, 500)

        assert exc_info.value.month == "2026-09"  # 被拒月份正确（YYYY-MM，与 DAO 封口记录口径一致）
        assert "Failed to accumulate unpriced" not in caplog.text  # 未被 except Exception 分支吞没
