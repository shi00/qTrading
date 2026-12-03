"""S3 用量落账 Recorder 单测（模型统一.md §10 / ADR-0014 §6.1）。

覆盖（方案 D6）：
- observe_usage 同步转移不可变数据、按 attempt_id 幂等；
- submit_terminal 正常落账 persisted=True；
- dao_provider 惰性解析：engine 未就绪 → persisted=False / DB_UNAVAILABLE（缺失不伪装）；
- 落账超时 5s → persisted=False（账本不可用降级，D5）；
- EngineDisposedError 传播为 persisted=False；
- 60s 窗口惰性扫描：submit_terminal 顺带关闭到期窗口；
- aclose 兜底 flush 且二次调用幂等。

覆盖（F20 结算失败保全 + 停机 flush）：
- 结算失败保留观察与终态记录（不再以「内存清空」为正确断言），账本恢复后重放移除；
- 重放走 DAO usage_revision 水位（usage_revision 不变），不与 F19 防双计语义冲突；
- 不可恢复错误（METADATA_INCOMPLETE / OWNER_LEASE_LOST = 已结算或旧修订）确认丢弃；
- 重放与 submit_terminal 分支对齐：仅可恢复错误重新入队，不可恢复错误出队并告警，
  退避指数截断至上限（不因 attempts 增长抛 OverflowError，D06-02）；
- 保留队列有界（溢出 FIFO 逐出最旧 + 告警），账本持续不可达时不立即重放；
- aclose 全量 flush：保留条目原始重放 / 无终态观察合成 cancelled 补交 / 全窗口收口；
- aclose flush 失败不抛且如实告警（R21），CancelledError 传播（R2）。

覆盖（S-UREC-01 aclose 取消重试语义：``_closed`` = flush/关闭完成）：
- 取消不置完成标记、不清缓冲（R2 传播），下次顺序 aclose 重试重放相同事实后清空
  （未结算观察合成路径 + 原始失败队列路径，已结算条目不重复写账）；
- 成功关闭后二次 aclose 幂等（无新增写账）；连续取消保留事实并每次明确告警。

覆盖（F33 迟到修订窗口：修订单调推进 + 窗口身份持久化 + 确认关闭才移除）：
- observe 修订接收（revision > 水位覆盖快照 + 推进水位），重复 / 乱序旧修订幂等忽略
  （R22：乱序写入最终值为最大值）；
- 结算 usage_revision 不再固定 1——按修订水位推进；无新修订的幂等重提交水位不变
  （F19 防双计兼容）；
- 窗口截止（usage_window_expires_at）由 Recorder 真实计算持久化（naive UTC，
  修复前 metadata 透传恒 None → DAO 关闭条件对 NULL 永不成立）；
- 窗口扫描改 DAO 批量收口：确认关闭才移除内存扫描项（失败保留下轮重试），
  未到期项保留（截止已持久化，跨重启由下次启动批量收口按期关闭）。

覆盖（S-UREC-02 修订水位生命周期回收）：
- 成功 aclose 的最终清理块随其余缓冲一并清空 ``_revision_watermarks``
  （多 attempt 修订推进后水位无残留）；取消路径水位保留不清（与事实缓冲
  同生命周期）；回收后旧响应重建观察的重提交以 revision=1 落账、由 DAO
  ``accounted_usage_revision`` 持久水位拒绝（Recorder 侧不残留内存条目）。
"""

import asyncio
import datetime
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.model_management_types import NormalizedLLMUsage, PersistenceOutcome
from services.ai_service.usage_recorder import (
    _RETRY_BACKOFF_BASE_S,
    _RETRY_BACKOFF_CAP_S,
    AttemptTerminalRecord,
    AttemptUsageObservation,
    ReservationOutcome,
    UsageRecorder,
)

pytestmark = pytest.mark.unit


def _usage() -> NormalizedLLMUsage:
    return NormalizedLLMUsage(
        input_total_tokens=120,
        uncached_input_tokens=100,
        cache_read_tokens=20,
        cache_write_tokens=None,
        output_tokens=15,
    )


def _revised_usage() -> NormalizedLLMUsage:
    """F33 修订后的用量快照（与 _usage() 可区分的 token 计数）。"""
    return NormalizedLLMUsage(
        input_total_tokens=200,
        uncached_input_tokens=180,
        cache_read_tokens=20,
        cache_write_tokens=None,
        output_tokens=30,
    )


def _observation(attempt_id: str = "att-1", usage_revision: int = 1) -> AttemptUsageObservation:
    return AttemptUsageObservation(
        attempt_id=attempt_id,
        invocation_id="inv-1",
        usage=_usage(),
        actual_model="glm-4-air",
        metadata={"connection_id": "conn-remote", "month": "202610"},
        usage_revision=usage_revision,
    )


def _revised_observation(attempt_id: str = "att-1", usage_revision: int = 2) -> AttemptUsageObservation:
    """F33 修订观察：用量快照与首次观察可区分。"""
    return AttemptUsageObservation(
        attempt_id=attempt_id,
        invocation_id="inv-1",
        usage=_revised_usage(),
        actual_model="glm-4-air",
        metadata={"connection_id": "conn-remote", "month": "202610"},
        usage_revision=usage_revision,
    )


def _terminal(attempt_id: str = "att-1", status: str = "succeeded") -> AttemptTerminalRecord:
    return AttemptTerminalRecord(
        attempt_id=attempt_id,
        invocation_id="inv-1",
        status=status,
        usage=_usage(),
        error_code=None if status == "succeeded" else "UPSTREAM_5XX",
        duration_ms=123.4,
    )


def _dao_mock() -> MagicMock:
    dao = MagicMock()
    dao.settle_attempt_usage = AsyncMock(return_value=True)
    dao.mark_dispatched = AsyncMock(return_value=True)
    dao.close_usage_window = AsyncMock(return_value=True)
    dao.close_expired_usage_windows = AsyncMock(return_value=1)
    return dao


class TestObserveUsage:
    def test_transfer_is_synchronous_and_idempotent_by_attempt_id(self):
        recorder = UsageRecorder(dao_provider=lambda: _dao_mock())
        recorder.observe_usage(_observation("att-1"))
        # 同 attempt_id 二次 observe 不追加（幂等）
        recorder.observe_usage(_observation("att-1"))
        recorder.observe_usage(_observation("att-2"))
        assert recorder.pending_observation_count() == 2

    def test_transfer_copies_mapping_not_alias(self):
        recorder = UsageRecorder(dao_provider=lambda: _dao_mock())
        obs = _observation()
        recorder.observe_usage(obs)
        stored = recorder.observed_usage("att-1")
        assert stored is not None
        # metadata 转移为不可变快照：观察后篡改原 mapping 不得影响已存快照
        obs.metadata["connection_id"] = "tampered"
        assert stored["connection_id"] == "conn-remote"
        assert stored["month"] == "202610"


class TestEnsureInvocation:
    """F16 父请求建立包装：DAO 成功 / 账本不可用 / 异常收敛为 PersistenceOutcome。"""

    @pytest.mark.asyncio
    async def test_ensure_invocation_persists(self):
        dao = _dao_mock()
        dao.create_invocation = AsyncMock(return_value=True)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        outcome = await recorder.ensure_invocation(
            invocation_id="inv-1",
            scenario_id="news_sentiment",
            trigger="manual",
            owner_session_id="owner-1",
            owner_epoch=1,
            owner_lease_expires_at="2026-10-23T00:15:00",
            budget_policy_snapshot={"monthly_cny_limit": "50.00"},
        )
        assert outcome == PersistenceOutcome(persisted=True, error_code=None)
        kwargs = dao.create_invocation.await_args.kwargs
        assert kwargs["invocation_id"] == "inv-1"
        assert kwargs["budget_policy_snapshot"] == {"monthly_cny_limit": "50.00"}
        assert kwargs["owner_session_id"] == "owner-1"

    @pytest.mark.asyncio
    async def test_ensure_invocation_forwards_business_run_id(self):
        """R2-I05：业务批次身份随父请求落库（按批次查回同一请求族的费用事实）。"""
        dao = _dao_mock()
        dao.create_invocation = AsyncMock(return_value=True)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        await recorder.ensure_invocation(
            invocation_id="stock_research_x",
            scenario_id="stock_analysis",
            trigger="manual",
            owner_session_id="owner-1",
            owner_epoch=1,
            owner_lease_expires_at="2026-10-23T00:15:00",
            budget_policy_snapshot=None,
            run_id="stock_batch_abc",
        )
        assert dao.create_invocation.await_args.kwargs["run_id"] == "stock_batch_abc"

    @pytest.mark.asyncio
    async def test_ensure_invocation_dao_unavailable(self):
        recorder = UsageRecorder(dao_provider=lambda: None)
        outcome = await recorder.ensure_invocation(
            invocation_id="inv-1",
            scenario_id="news_sentiment",
            trigger="manual",
            owner_session_id="owner-1",
            owner_epoch=1,
            owner_lease_expires_at="2026-10-23T00:15:00",
            budget_policy_snapshot=None,
        )
        assert outcome == PersistenceOutcome(persisted=False, error_code="DB_UNAVAILABLE")

    @pytest.mark.asyncio
    async def test_ensure_invocation_ledger_error_degrades(self):
        dao = _dao_mock()
        dao.create_invocation = AsyncMock(side_effect=RuntimeError("boom"))
        recorder = UsageRecorder(dao_provider=lambda: dao)
        outcome = await recorder.ensure_invocation(
            invocation_id="inv-1",
            scenario_id="news_sentiment",
            trigger="manual",
            owner_session_id="owner-1",
            owner_epoch=1,
            owner_lease_expires_at="2026-10-23T00:15:00",
            budget_policy_snapshot=None,
        )
        assert outcome == PersistenceOutcome(persisted=False, error_code="DB_SETTLE_TIMEOUT")


class TestTryReserve:
    """F16 预算预留包装：DAO 三态（预留成功 / 被拒 / 不可用）映射 ReservationOutcome。"""

    def _reserve_kwargs(self) -> dict:
        return dict(
            invocation_id="inv-1",
            scenario_id="news_sentiment",
            task_id="sentiment",
            trigger="manual",
            month="202610",
            reservation_id="res-1",
            attempt_id="att-1",
            candidate_index=0,
            retry_index=0,
            amount_cny="0.00",
            budget_limit_cny="50.00",
            budget_policy_snapshot={"monthly_cny_limit": "50.00"},
            owner_session_id="owner-1",
            owner_epoch=1,
            owner_lease_expires_at="2026-10-23T00:15:00",
        )

    @pytest.mark.asyncio
    async def test_try_reserve_success_carries_reservation(self):
        dao = _dao_mock()
        reservation = MagicMock()
        dao.try_reserve = AsyncMock(return_value=reservation)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        outcome = await recorder.try_reserve(**self._reserve_kwargs())
        assert outcome == ReservationOutcome(persisted=True, error_code=None, reservation=reservation)
        kwargs = dao.try_reserve.await_args.kwargs
        # 预留租约与 owner 租约同源（Executor 单一租约语义）
        assert kwargs["lease_expires_at"] == kwargs["owner_lease_expires_at"]
        assert kwargs["amount_cny"] == "0.00"
        assert kwargs["budget_limit_cny"] == "50.00"

    @pytest.mark.asyncio
    async def test_try_reserve_rejected_maps_to_reserve_rejected(self):
        """DAO 返回 None（余额不足 / owner 失权）→ persisted=True + RESERVE_REJECTED。"""
        dao = _dao_mock()
        dao.try_reserve = AsyncMock(return_value=None)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        outcome = await recorder.try_reserve(**self._reserve_kwargs())
        assert outcome == ReservationOutcome(persisted=True, error_code="RESERVE_REJECTED", reservation=None)

    @pytest.mark.asyncio
    async def test_try_reserve_dao_unavailable(self):
        recorder = UsageRecorder(dao_provider=lambda: None)
        outcome = await recorder.try_reserve(**self._reserve_kwargs())
        assert outcome == ReservationOutcome(persisted=False, error_code="DB_UNAVAILABLE", reservation=None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", ["50.00", "0.00", "-5.00", "NaN", "Infinity"])
    async def test_try_reserve_limit_with_unknown_amount_rejected_fail_closed(self, limit):
        """D13-005：限额已配置但金额未知（价格 / 用量不可估算）→ 拒绝预留。

        DAO 预算门仅在 amount/limit 双非 None 时判定，若放行等于无上限消耗；
        本层 fail-closed 且零 DB 副作用（不登记不占预算的 NULL 金额预留）。
        """
        dao = _dao_mock()
        dao.try_reserve = AsyncMock(return_value=MagicMock())
        recorder = UsageRecorder(dao_provider=lambda: dao)
        kwargs = self._reserve_kwargs()
        kwargs["amount_cny"] = None
        kwargs["budget_limit_cny"] = limit
        outcome = await recorder.try_reserve(**kwargs)
        assert outcome == ReservationOutcome(persisted=True, error_code="RESERVE_AMOUNT_UNKNOWN", reservation=None)
        dao.try_reserve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_try_reserve_zero_limit_with_known_amount_still_gated(self):
        """D13-005：金额已知时 0 限额仍交 DAO 预算门判定（0 不等于「未配置」）。"""
        dao = _dao_mock()
        dao.try_reserve = AsyncMock(return_value=None)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        kwargs = self._reserve_kwargs()
        kwargs["amount_cny"] = "0.10"
        kwargs["budget_limit_cny"] = "0.00"
        outcome = await recorder.try_reserve(**kwargs)
        assert outcome == ReservationOutcome(persisted=True, error_code="RESERVE_REJECTED", reservation=None)
        assert dao.try_reserve.await_args.kwargs["amount_cny"] == "0.10"
        assert dao.try_reserve.await_args.kwargs["budget_limit_cny"] == "0.00"

    @pytest.mark.asyncio
    async def test_try_reserve_usage_only_null_amount(self):
        """usage_only（amount/limit 均 None）同样透传 DAO（NULL 金额预留，不占预算）。"""
        dao = _dao_mock()
        dao.try_reserve = AsyncMock(return_value=MagicMock())
        recorder = UsageRecorder(dao_provider=lambda: dao)
        kwargs = self._reserve_kwargs()
        kwargs["amount_cny"] = None
        kwargs["budget_limit_cny"] = None
        kwargs["budget_policy_snapshot"] = None
        outcome = await recorder.try_reserve(**kwargs)
        assert outcome.persisted is True
        assert outcome.reservation is not None


class TestMarkDispatched:
    @pytest.mark.asyncio
    async def test_mark_dispatched_with_dao(self):
        dao = _dao_mock()
        dao.mark_dispatched = AsyncMock(return_value=True)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        outcome = await recorder.mark_dispatched(
            invocation_id="inv-1",
            reservation_id="res-1",
            owner_session_id="owner-1",
            owner_epoch=1,
        )
        assert outcome == PersistenceOutcome(persisted=True, error_code=None)

    @pytest.mark.asyncio
    async def test_mark_dispatched_dao_unavailable(self):
        recorder = UsageRecorder(dao_provider=lambda: None)
        outcome = await recorder.mark_dispatched(
            invocation_id="inv-1",
            reservation_id="res-1",
            owner_session_id="owner-1",
            owner_epoch=1,
        )
        assert outcome == PersistenceOutcome(persisted=False, error_code="DB_UNAVAILABLE")

    @pytest.mark.asyncio
    async def test_mark_dispatched_owner_lease_lost(self):
        """rowcount=0（失权）→ persisted=False + OWNER_LEASE_LOST，不伪装成功。"""
        dao = _dao_mock()
        dao.mark_dispatched = AsyncMock(return_value=False)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        outcome = await recorder.mark_dispatched(
            invocation_id="inv-1",
            reservation_id="res-1",
            owner_session_id="owner-1",
            owner_epoch=1,
        )
        assert outcome == PersistenceOutcome(persisted=False, error_code="OWNER_LEASE_LOST")


class TestBeginAttempt:
    @pytest.mark.asyncio
    async def test_begin_attempt_inserts_attempt_row(self):
        dao = _dao_mock()
        dao.insert_attempt = AsyncMock(return_value=True)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        outcome = await recorder.begin_attempt(
            attempt_id="att-1",
            invocation_id="inv-1",
            configured_model="glm-4-air",
            attempt_row={"task_id": "t", "candidate_index": 0},
        )
        assert outcome == PersistenceOutcome(persisted=True, error_code=None)
        dao.insert_attempt.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_begin_attempt_owner_gate_rejected_surfaces_false(self):
        """必需登记语义（DD SQ-02/F27）：owner 门拒绝（DAO False = 行未建立）如实
        呈现 persisted=False + OWNER_LEASE_LOST——不硬编码成功掩盖登记失败。"""
        dao = _dao_mock()
        dao.insert_attempt = AsyncMock(return_value=False)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        outcome = await recorder.begin_attempt(
            attempt_id="att-1",
            invocation_id="inv-1",
            configured_model="glm-4-air",
        )
        assert outcome == PersistenceOutcome(persisted=False, error_code="OWNER_LEASE_LOST")

    @pytest.mark.asyncio
    async def test_begin_attempt_unavailable_degrades(self):
        """必需登记语义：账本不可用 → persisted=False / DB_UNAVAILABLE，
        调用方必须零出站（不得降级为进程内继续执行）。"""
        recorder = UsageRecorder(dao_provider=lambda: None)
        outcome = await recorder.begin_attempt(
            attempt_id="att-1",
            invocation_id="inv-1",
            configured_model="glm-4-air",
        )
        assert outcome == PersistenceOutcome(persisted=False, error_code="DB_UNAVAILABLE")


class TestSubmitTerminal:
    @pytest.mark.asyncio
    async def test_persists_with_dao_available(self):
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        outcome = await recorder.submit_terminal(_terminal())
        assert outcome == PersistenceOutcome(persisted=True, error_code=None)
        dao.settle_attempt_usage.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_insert_if_missing_passes_through(self):
        """T-04：严格路径终态不得由结算补写 attempt 行——标志透传 DAO。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        record = AttemptTerminalRecord(
            attempt_id="att-1",
            invocation_id="inv-1",
            status="failed",
            usage=None,
            error_code="incompatible",
            duration_ms=1.0,
            reservation_id="res-1",
            metadata={"connection_id": "conn-remote", "month": "202610", "retry_index": 0},
            insert_if_missing=False,
        )
        outcome = await recorder.submit_terminal(record)
        assert outcome == PersistenceOutcome(persisted=True, error_code=None)
        assert dao.settle_attempt_usage.await_args.kwargs["insert_if_missing"] is False

    @pytest.mark.asyncio
    async def test_unavailable_when_dao_provider_returns_none(self):
        recorder = UsageRecorder(dao_provider=lambda: None)
        recorder.observe_usage(_observation("att-1"))
        outcome = await recorder.submit_terminal(_terminal())
        assert outcome == PersistenceOutcome(persisted=False, error_code="DB_UNAVAILABLE")

    @pytest.mark.asyncio
    async def test_engine_disposed_maps_to_persisted_false(self):
        from data.persistence.daos.base_dao import EngineDisposedError

        dao = _dao_mock()
        dao.settle_attempt_usage = AsyncMock(side_effect=EngineDisposedError("disposed"))
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        outcome = await recorder.submit_terminal(_terminal())
        assert outcome.persisted is False
        assert outcome.error_code == "DB_UNAVAILABLE"

    @pytest.mark.asyncio
    async def test_timeout_5s_maps_to_persisted_false(self):
        dao = _dao_mock()

        async def _hang(*args, **kwargs):
            await asyncio.sleep(30)

        dao.settle_attempt_usage = AsyncMock(side_effect=_hang)
        recorder = UsageRecorder(dao_provider=lambda: dao, settle_timeout_s=0.05)
        recorder.observe_usage(_observation("att-1"))
        outcome = await recorder.submit_terminal(_terminal())
        assert outcome.persisted is False
        assert outcome.error_code == "DB_SETTLE_TIMEOUT"

    @pytest.mark.asyncio
    async def test_usage_null_semantics_no_fabricated_zero(self):
        """usage=None（不可得）时落账记录 usage_status=unavailable，不填 0（R21）。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        # 观察期即无用量（适配器未返回 usage），终态也不可得 → unavailable
        obs = _observation("att-9")
        recorder.observe_usage(
            AttemptUsageObservation(
                attempt_id=obs.attempt_id,
                invocation_id=obs.invocation_id,
                usage=None,
                actual_model=obs.actual_model,
                metadata=obs.metadata,
            )
        )
        record = AttemptTerminalRecord(
            attempt_id="att-9",
            invocation_id="inv-1",
            status="succeeded",
            usage=None,
            error_code=None,
            duration_ms=10.0,
        )
        await recorder.submit_terminal(record)
        kwargs = dao.settle_attempt_usage.await_args.kwargs
        assert kwargs["usage_status"] == "unavailable"

    @pytest.mark.asyncio
    async def test_submit_without_observation_metadata_rejected(self):
        """observe 未先行（无 month 元数据）→ METADATA_INCOMPLETE，不进账本不误报 DB 超时。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        outcome = await recorder.submit_terminal(_terminal("att-no-obs"))
        assert outcome == PersistenceOutcome(persisted=False, error_code="METADATA_INCOMPLETE")
        dao.settle_attempt_usage.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_submit_without_observation_falls_back_to_record_metadata(self):
        """F18：无观察终态回退记录自带元数据——失败事实与预留收敛可达账本。

        适配器异常 / 授权失败路径没有 observe 先行，终态携带 month / retry_index
        等结算参数即可进账本（usage 缺失仍标 unavailable，R21 不伪装）。
        """
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        record = AttemptTerminalRecord(
            attempt_id="att-fail",
            invocation_id="inv-1",
            status="failed",
            usage=None,
            error_code="adapter error: RuntimeError",
            duration_ms=None,
            reservation_id="res-1",
            metadata={
                "connection_id": "conn-remote",
                "connection_revision": 1,
                "adapter_kind": "litellm_chat",
                "scenario_id": "news_sentiment",
                "task_id": "sentiment",
                "candidate_index": 0,
                "retry_index": 0,
                "security_revision": 1,
                "month": "202610",
            },
        )
        outcome = await recorder.submit_terminal(record)
        assert outcome == PersistenceOutcome(persisted=True, error_code=None)
        kwargs = dao.settle_attempt_usage.await_args.kwargs
        assert kwargs["status"] == "failed"
        assert kwargs["usage_status"] == "unavailable"  # R21：无用量不填 0
        assert kwargs["retry_index"] == 0
        assert kwargs["month"] == "202610"
        assert kwargs["reservation_id"] == "res-1"
        assert kwargs["cost_cny"] is None

    @pytest.mark.asyncio
    async def test_lazy_window_scan_closes_expired(self):
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao, window_seconds=0.0)
        recorder.observe_usage(_observation("att-1"))
        await recorder.submit_terminal(_terminal("att-1"))
        # window_seconds=0 → 立即到期；submit_terminal 顺带惰性批量收口应触发
        dao.close_expired_usage_windows.assert_awaited()


class TestSubmitTerminalCostCalculation:
    """F17：终态落账时点按 metadata 携带的计价冻结快照 × 真实 usage 计算成本。

    cost 与 usage 同源（record.usage 优先回退 obs.usage）；不可计价 → None
    （R21 禁止 0 伪装）；唯一合法零 = 价格事实为 0（免费）。
    """

    _PRICING_META = {
        "mode": "estimate_cost",
        "pricing_unit": "llm_tokens",
        "price_source": "user",
        "input_price_per_m": "2.00",
        "output_price_per_m": "8.00",
        "cache_read_price_per_m": "1.00",
        "cache_write_price_per_m": None,
        "encoder_price_per_m": None,
        "fx_to_cny": None,
        "price_effective_at": None,
    }

    def _observe_with_pricing(self, recorder: UsageRecorder, **pricing_overrides) -> None:
        metadata = {
            "connection_id": "conn-remote",
            "month": "202610",
            "pricing": {**self._PRICING_META, **pricing_overrides},
        }
        recorder.observe_usage(
            AttemptUsageObservation(
                attempt_id="att-1",
                invocation_id="inv-1",
                usage=_usage(),
                actual_model="glm-4-air",
                metadata=metadata,
            )
        )

    @pytest.mark.asyncio
    async def test_cost_computed_from_pricing_snapshot_and_usage(self):
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        self._observe_with_pricing(recorder)
        await recorder.submit_terminal(_terminal())
        kwargs = dao.settle_attempt_usage.await_args.kwargs
        # _usage(): uncached=100 / cache_read=20 / output=15（input_total 的缓存
        # 部分已单列，不重复计价）→ 100/1e6*2 + 20/1e6*1 + 15/1e6*8
        # = 0.0002 + 0.00002 + 0.00012 = 0.00034 → HALF_UP 4 位 = 0.0003
        assert kwargs["cost_cny"] == "0.0003"
        assert kwargs["usage_status"] == "reported"

    @pytest.mark.asyncio
    async def test_free_price_zero_is_known_zero_not_none(self):
        """价格事实为 0 → 已知零 "0.0000"（免费），非未知 None。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        self._observe_with_pricing(recorder, input_price_per_m="0", output_price_per_m="0", cache_read_price_per_m="0")
        await recorder.submit_terminal(_terminal())
        assert dao.settle_attempt_usage.await_args.kwargs["cost_cny"] == "0.0000"

    @pytest.mark.asyncio
    async def test_no_pricing_snapshot_yields_none_cost(self):
        """billing 缺失（无计价快照）→ cost None（未知，不伪装 0）。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        await recorder.submit_terminal(_terminal())
        assert dao.settle_attempt_usage.await_args.kwargs["cost_cny"] is None

    @pytest.mark.asyncio
    async def test_usage_only_mode_yields_none_cost(self):
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        self._observe_with_pricing(recorder, mode="usage_only")
        await recorder.submit_terminal(_terminal())
        assert dao.settle_attempt_usage.await_args.kwargs["cost_cny"] is None

    @pytest.mark.asyncio
    async def test_missing_price_yields_none_cost(self):
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        self._observe_with_pricing(recorder, output_price_per_m=None)
        await recorder.submit_terminal(_terminal())
        assert dao.settle_attempt_usage.await_args.kwargs["cost_cny"] is None

    @pytest.mark.asyncio
    async def test_encoder_pricing_uses_encoder_tokens_and_text_count(self):
        """F17：分类费用型按 encoder_input_tokens 计价，text_count 同源透传账本列。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        metadata = {
            "connection_id": "conn-sentiment",
            "month": "202610",
            "encoder_input_tokens": 100,
            "text_count": 2,
            "pricing": {
                **self._PRICING_META,
                "pricing_unit": "encoder_input_tokens",
                "encoder_price_per_m": "1.00",
                "input_price_per_m": None,
                "output_price_per_m": None,
                "cache_read_price_per_m": None,
            },
        }
        recorder.observe_usage(
            AttemptUsageObservation(
                attempt_id="att-1",
                invocation_id="inv-1",
                usage=_usage(),
                actual_model="local-model",
                metadata=metadata,
            )
        )
        await recorder.submit_terminal(_terminal())
        kwargs = dao.settle_attempt_usage.await_args.kwargs
        # 100 / 1e6 × 1.00 = 0.0001（4 位 HALF_UP）
        assert kwargs["cost_cny"] == "0.0001"
        assert kwargs["encoder_input_tokens"] == 100
        assert kwargs["text_count"] == 2

    @pytest.mark.asyncio
    async def test_encoder_pricing_settles_reported_tokens_not_estimate(self):
        """D13-009：结算按真实 encoder token（64），估算另标（200）不参与计费。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        metadata = {
            "connection_id": "conn-sentiment",
            "month": "202610",
            "encoder_input_tokens": 64,
            "encoder_input_tokens_estimate": 200,
            "text_count": 2,
            "pricing": {
                **self._PRICING_META,
                "pricing_unit": "encoder_input_tokens",
                "encoder_price_per_m": "1.00",
                "input_price_per_m": None,
                "output_price_per_m": None,
                "cache_read_price_per_m": None,
            },
        }
        recorder.observe_usage(
            AttemptUsageObservation(
                attempt_id="att-1",
                invocation_id="inv-1",
                usage=_usage(),
                actual_model="local-model",
                metadata=metadata,
            )
        )
        await recorder.submit_terminal(_terminal())
        kwargs = dao.settle_attempt_usage.await_args.kwargs
        # 64 / 1e6 × 1.00 = 0.000064 → 4 位 HALF_UP = 0.0001（估算 200 会得 0.0002）
        assert kwargs["cost_cny"] == "0.0001"
        assert kwargs["encoder_input_tokens"] == 64
        assert kwargs["text_count"] == 2

    @pytest.mark.asyncio
    async def test_encoder_pricing_without_token_evidence_yields_none_cost(self):
        """encoder 计价但无 encoder_input_tokens → None（未知不伪装为零成本，R21）。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        metadata = {
            "connection_id": "conn-sentiment",
            "month": "202610",
            "text_count": 2,
            "pricing": {
                **self._PRICING_META,
                "pricing_unit": "encoder_input_tokens",
                "encoder_price_per_m": "1.00",
            },
        }
        recorder.observe_usage(
            AttemptUsageObservation(
                attempt_id="att-1",
                invocation_id="inv-1",
                usage=_usage(),
                actual_model="local-model",
                metadata=metadata,
            )
        )
        await recorder.submit_terminal(_terminal())
        assert dao.settle_attempt_usage.await_args.kwargs["cost_cny"] is None

    @pytest.mark.asyncio
    async def test_failed_terminal_without_usage_yields_none_cost(self):
        """失败终态（record 与观察均无用量）→ cost None + unavailable（R21）。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(
            AttemptUsageObservation(
                attempt_id="att-fail",
                invocation_id="inv-1",
                usage=None,
                actual_model=None,
                metadata={"connection_id": "conn-remote", "month": "202610", "pricing": dict(self._PRICING_META)},
            )
        )
        record = AttemptTerminalRecord(
            attempt_id="att-fail",
            invocation_id="inv-1",
            status="failed",
            usage=None,
            error_code="UPSTREAM_5XX",
            duration_ms=1.0,
        )
        await recorder.submit_terminal(record)
        kwargs = dao.settle_attempt_usage.await_args.kwargs
        assert kwargs["cost_cny"] is None
        assert kwargs["usage_status"] == "unavailable"


class TestAclos:
    @pytest.mark.asyncio
    async def test_aclose_flushes_pending_and_idempotent(self):
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        await recorder.aclose()
        assert recorder.pending_observation_count() == 0
        # 二次 aclose 安全（幂等）
        await recorder.aclose()

    @pytest.mark.asyncio
    async def test_aclose_with_unavailable_dao_does_not_raise(self):
        recorder = UsageRecorder(dao_provider=lambda: None)
        recorder.observe_usage(_observation("att-1"))
        await recorder.aclose()
        assert recorder.pending_observation_count() == 0


class TestSubmitTerminalRetention:
    """F20：结算失败保全——可恢复失败保留观察与终态记录供重放，不再以
    「内存清空」为结算失败场景的正确断言；重试成功或确认不可恢复后才移除。"""

    @pytest.mark.asyncio
    async def test_recoverable_failure_retains_observation_for_replay(self):
        dao = _dao_mock()
        dao.settle_attempt_usage = AsyncMock(side_effect=RuntimeError("boom"))
        now = 0.0
        recorder = UsageRecorder(dao_provider=lambda: dao, clock=lambda: now)
        recorder.observe_usage(_observation("att-1"))
        outcome = await recorder.submit_terminal(_terminal("att-1"))
        assert outcome == PersistenceOutcome(persisted=False, error_code="DB_SETTLE_TIMEOUT")
        # 观察不丢弃（保留供恢复重放），且不做立即重试（账本大概率仍不可达）
        assert recorder.pending_observation_count() == 1
        assert dao.settle_attempt_usage.await_count == 1

    @pytest.mark.asyncio
    async def test_no_immediate_replay_while_ledger_down(self):
        dao = _dao_mock()
        dao.settle_attempt_usage = AsyncMock(side_effect=RuntimeError("boom"))
        now = 0.0
        recorder = UsageRecorder(dao_provider=lambda: dao, clock=lambda: now)
        recorder.observe_usage(_observation("att-1"))
        await recorder.submit_terminal(_terminal("att-1"))
        recorder.observe_usage(_observation("att-2"))
        await recorder.submit_terminal(_terminal("att-2"))
        # 账本持续不可达：两次提交各自失败，无重放叠加
        assert dao.settle_attempt_usage.await_count == 2

    @pytest.mark.asyncio
    async def test_replay_respects_backoff_window(self):
        dao = _dao_mock()
        dao.settle_attempt_usage = AsyncMock(side_effect=[RuntimeError("boom"), True])
        now = 0.0
        recorder = UsageRecorder(dao_provider=lambda: dao, clock=lambda: now)
        recorder.observe_usage(_observation("att-1"))
        assert (await recorder.submit_terminal(_terminal("att-1"))).persisted is False
        # 退避未到期（now 仍为 0）：新落账成功不触发未到期条目的重放
        recorder.observe_usage(_observation("att-2"))
        assert (await recorder.submit_terminal(_terminal("att-2"))).persisted is True
        assert dao.settle_attempt_usage.await_count == 2
        assert recorder.pending_observation_count() == 1

    @pytest.mark.asyncio
    async def test_retry_succeeds_after_ledger_recovery_and_evicts_entry(self):
        dao = _dao_mock()
        dao.settle_attempt_usage = AsyncMock(side_effect=[RuntimeError("boom"), True, True])
        now = 0.0
        recorder = UsageRecorder(dao_provider=lambda: dao, clock=lambda: now)
        recorder.observe_usage(_observation("att-1"))
        assert (await recorder.submit_terminal(_terminal("att-1"))).persisted is False
        now = _RETRY_BACKOFF_BASE_S  # 推进退避到期
        # 新终态成功落账 = 账本可达 → 顺带重放保留条目
        recorder.observe_usage(_observation("att-2"))
        assert (await recorder.submit_terminal(_terminal("att-2"))).persisted is True
        assert dao.settle_attempt_usage.await_count == 3
        replay_kwargs = dao.settle_attempt_usage.await_args_list[2].kwargs
        assert replay_kwargs["attempt_id"] == "att-1"
        assert replay_kwargs["status"] == "succeeded"
        # F19 防双计兼容：重放 usage_revision 不变（水位幂等由 DAO 兜底）
        assert replay_kwargs["usage_revision"] == 1
        assert recorder.pending_observation_count() == 0

    @pytest.mark.asyncio
    async def test_cancelled_settle_is_retained_and_replayed(self):
        """F19-003：落账被取消（清理预算掐断）时终态记录仍保留待重放，取消裸传播（R2）。

        修复前：取消在 ``_settle_record`` 处直穿 ``submit_terminal``，记录既不落账
        也不进 ``_pending_settle`` → attempt 行永久停留 dispatched（UI 恒显示运行中）。
        """
        dao = _dao_mock()
        started = asyncio.Event()
        settle_calls: list[dict[str, Any]] = []

        async def _settle(**kwargs):
            settle_calls.append(kwargs)
            if len(settle_calls) == 1:
                started.set()
                await asyncio.sleep(30)  # 首次落账挂起，模拟账本响应慢于清理预算
            return True

        dao.settle_attempt_usage = AsyncMock(side_effect=_settle)
        now = 0.0
        recorder = UsageRecorder(dao_provider=lambda: dao, clock=lambda: now)
        recorder.observe_usage(_observation("att-1"))
        cancelled_record = AttemptTerminalRecord(
            attempt_id="att-1",
            invocation_id="inv-1",
            status="cancelled",
            usage=None,
            error_code="CANCELLED",
            duration_ms=12.3,
        )
        task = asyncio.ensure_future(recorder.submit_terminal(cancelled_record))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 断言目标即异常类型本身（取消必须裸传播）
            await task
        # 终态事实不因取消丢失：保留待重放队列（不得直穿丢弃）
        assert recorder.pending_observation_count() == 1
        assert "att-1" in recorder._pending_settle
        # 账本恢复可达（下一次落账成功）→ 顺带重放；取消终态按原 revision 水位幂等落账
        now = _RETRY_BACKOFF_BASE_S
        recorder.observe_usage(_observation("att-2"))
        assert (await recorder.submit_terminal(_terminal("att-2"))).persisted is True
        assert [c["attempt_id"] for c in settle_calls] == ["att-1", "att-2", "att-1"]
        assert settle_calls[2]["status"] == "cancelled"
        assert settle_calls[2]["error_code"] == "CANCELLED"
        # F19 防双计兼容：重放 usage_revision 水位不变（幂等由 DAO 兜底）
        assert settle_calls[2]["usage_revision"] == 1
        assert recorder._pending_settle == {}

    @pytest.mark.asyncio
    async def test_duplicate_late_success_clears_retained_entry(self):
        """executor 幂等重提交同 attempt 终态成功 → 保留条目与观察一并清除。"""
        dao = _dao_mock()
        dao.settle_attempt_usage = AsyncMock(side_effect=[RuntimeError("boom"), True])
        now = 0.0
        recorder = UsageRecorder(dao_provider=lambda: dao, clock=lambda: now)
        recorder.observe_usage(_observation("att-1"))
        assert (await recorder.submit_terminal(_terminal("att-1"))).persisted is False
        now = 10.0
        assert (await recorder.submit_terminal(_terminal("att-1"))).persisted is True
        assert recorder.pending_observation_count() == 0
        # 队列已空：后续成功落账不产生额外重放调用
        now = 60.0
        recorder.observe_usage(_observation("att-2"))
        await recorder.submit_terminal(_terminal("att-2"))
        assert dao.settle_attempt_usage.await_count == 3

    @pytest.mark.asyncio
    async def test_unrecoverable_lease_lost_drops_observation(self):
        """OWNER_LEASE_LOST（DAO False = 旧修订或已结算 / 无背书拒绝）确认丢弃。"""
        dao = _dao_mock()
        dao.settle_attempt_usage = AsyncMock(return_value=False)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        outcome = await recorder.submit_terminal(_terminal("att-1"))
        assert outcome == PersistenceOutcome(persisted=False, error_code="OWNER_LEASE_LOST")
        assert recorder.pending_observation_count() == 0

    @pytest.mark.asyncio
    async def test_observation_without_month_metadata_dropped_not_retained(self):
        """METADATA_INCOMPLETE（观察缺归属月）重试无新事实来源 → 确认丢弃。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(
            AttemptUsageObservation(
                attempt_id="att-nomonth",
                invocation_id="inv-1",
                usage=_usage(),
                actual_model="glm-4-air",
                metadata={"connection_id": "conn-remote"},  # 缺 month
            )
        )
        outcome = await recorder.submit_terminal(_terminal("att-nomonth"))
        assert outcome == PersistenceOutcome(persisted=False, error_code="METADATA_INCOMPLETE")
        assert recorder.pending_observation_count() == 0

    @pytest.mark.asyncio
    async def test_replay_unrecoverable_outcome_drops_entry_without_retry(self, caplog):
        """D06-02：重放返回 OWNER_LEASE_LOST 时立即出队并告警，不再无限重排（防 64 槽饿死）。

        修复前 ``_drain_pending_settle`` 未比对 ``_RETAINABLE_ERROR_CODES``，不可恢复
        错误每次重放都无条件 ``_retain``，永久占槽并 FIFO 挤出可恢复记录。
        """
        dao = _dao_mock()
        dao.settle_attempt_usage = AsyncMock(side_effect=[RuntimeError("boom"), True, False, True])
        now = 0.0
        recorder = UsageRecorder(dao_provider=lambda: dao, clock=lambda: now)
        recorder.observe_usage(_observation("att-1"))
        assert (await recorder.submit_terminal(_terminal("att-1"))).persisted is False
        assert "att-1" in recorder._pending_settle
        # 退避到期 + 新落账成功 = 账本可达 → 顺带重放 att-1，重放返回 False（失权）
        now = _RETRY_BACKOFF_BASE_S
        with caplog.at_level(logging.WARNING):
            recorder.observe_usage(_observation("att-2"))
            assert (await recorder.submit_terminal(_terminal("att-2"))).persisted is True
        assert "att-1" not in recorder._pending_settle
        assert recorder.pending_observation_count() == 0
        assert "pending settle not recoverable" in caplog.text
        assert "OWNER_LEASE_LOST" in caplog.text
        # 后续成功落账不再重放该不可恢复条目
        now = 120.0
        recorder.observe_usage(_observation("att-3"))
        assert (await recorder.submit_terminal(_terminal("att-3"))).persisted is True
        attempted_ids = [call.kwargs["attempt_id"] for call in dao.settle_attempt_usage.await_args_list]
        assert attempted_ids == ["att-1", "att-2", "att-1", "att-3"]

    def test_retain_backoff_exponent_clamped_without_overflow(self):
        """D06-02：连续 _retain > 1030 次退避恒为上限 30s，不抛 OverflowError。

        修复前 ``2 ** (attempts - 1)`` 无上限，attempts 达 1025（2 ** 1024）时
        float 转换抛 ``OverflowError``，后续 ``submit_terminal`` 落账全部中断。
        """
        now = 0.0
        recorder = UsageRecorder(dao_provider=lambda: _dao_mock(), clock=lambda: now)
        record = _terminal("att-1")
        recorder._retain(record)
        assert recorder._pending_settle["att-1"].next_retry_at == now + _RETRY_BACKOFF_BASE_S
        for _ in range(1029):
            recorder._retain(record)
        pending = recorder._pending_settle["att-1"]
        assert pending.attempts == 1030
        assert pending.next_retry_at == now + _RETRY_BACKOFF_CAP_S


class TestPendingSettleQueueBounded:
    """F20：保留队列有界——溢出 FIFO 逐出最旧并如实告警（R21 不静默丢弃）。"""

    @pytest.mark.asyncio
    async def test_queue_overflow_evicts_oldest_with_warning(self, caplog):
        dao = _dao_mock()
        dao.settle_attempt_usage = AsyncMock(side_effect=[RuntimeError("boom")] * 3 + [True, True, True])
        now = 0.0
        recorder = UsageRecorder(dao_provider=lambda: dao, clock=lambda: now, max_pending_settle=2)
        with caplog.at_level(logging.WARNING):
            for i in range(3):
                aid = f"att-{i}"
                recorder.observe_usage(_observation(aid))
                await recorder.submit_terminal(_terminal(aid))
        # 队列上限 2：最早的 att-0 被逐出（观察一并清除），告警如实记录
        assert recorder.pending_observation_count() == 2
        assert "dropping oldest unresolved usage fact" in caplog.text
        # 账本恢复后仅重放保留的 att-1 / att-2，被逐出的 att-0 不再重放
        now = 60.0
        recorder.observe_usage(_observation("att-3"))
        assert (await recorder.submit_terminal(_terminal("att-3"))).persisted is True
        called_ids = [call.kwargs["attempt_id"] for call in dao.settle_attempt_usage.await_args_list]
        assert called_ids.count("att-0") == 1  # 仅首次失败调用，无重放
        assert called_ids.count("att-1") == 2  # 失败 + 重放成功
        assert called_ids.count("att-2") == 2
        assert dao.settle_attempt_usage.await_count == 6
        assert recorder.pending_observation_count() == 0


class TestAcloseFlushF20:
    """F20：aclose 停机前全量 flush——失败不吞没（R21），取消传播（R2）；
    取消不置完成标记，下次顺序 aclose 重试（S-UREC-01）。"""

    @pytest.mark.asyncio
    async def test_aclose_flushes_retained_queue_with_original_record(self):
        dao = _dao_mock()
        dao.settle_attempt_usage = AsyncMock(side_effect=[RuntimeError("boom"), True])
        now = 0.0
        recorder = UsageRecorder(dao_provider=lambda: dao, clock=lambda: now)
        recorder.observe_usage(_observation("att-1"))
        assert (await recorder.submit_terminal(_terminal("att-1"))).persisted is False
        await recorder.aclose()
        # 保留条目以原始终态记录重放（status=succeeded，非合成 cancelled）
        assert dao.settle_attempt_usage.await_count == 2
        replay_kwargs = dao.settle_attempt_usage.await_args_list[1].kwargs
        assert replay_kwargs["attempt_id"] == "att-1"
        assert replay_kwargs["status"] == "succeeded"
        assert recorder.pending_observation_count() == 0

    @pytest.mark.asyncio
    async def test_aclose_submits_unsettled_observation_as_cancelled(self):
        """从未提交终态的观察：停机合成 cancelled 终态补交（用量事实不丢，R21）。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        await recorder.aclose()
        dao.settle_attempt_usage.assert_awaited_once()
        kwargs = dao.settle_attempt_usage.await_args.kwargs
        assert kwargs["attempt_id"] == "att-1"
        assert kwargs["status"] == "cancelled"
        assert kwargs["usage_status"] == "reported"  # 用量已观察 = 消费事实
        assert kwargs["usage"] is not None
        assert kwargs["month"] == "202610"
        assert recorder.pending_observation_count() == 0

    @pytest.mark.asyncio
    async def test_aclose_skips_synthesized_settle_when_original_replay_failed(self):
        """原始终态记录重放失败时不覆盖为合成 cancelled（同 attempt 不二次结算）。"""
        dao = _dao_mock()
        dao.settle_attempt_usage = AsyncMock(side_effect=RuntimeError("boom"))
        now = 0.0
        recorder = UsageRecorder(dao_provider=lambda: dao, clock=lambda: now)
        recorder.observe_usage(_observation("att-1"))
        assert (await recorder.submit_terminal(_terminal("att-1"))).persisted is False
        await recorder.aclose()
        # 恰好两次：submit 首次失败 + ① 原始记录重放失败；② 不合成 cancelled 三次结算
        assert dao.settle_attempt_usage.await_count == 2
        assert all(call.kwargs["status"] == "succeeded" for call in dao.settle_attempt_usage.await_args_list)

    @pytest.mark.asyncio
    async def test_aclose_flush_failure_does_not_raise_and_warns(self, caplog):
        """停机 flush 失败：尽力而为，失败事实告警不吞没（R21），不抛账本异常。"""
        dao = _dao_mock()
        dao.settle_attempt_usage = AsyncMock(side_effect=RuntimeError("boom"))
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        with caplog.at_level(logging.WARNING):
            await recorder.aclose()  # 不抛
        assert "usage fact dropped at shutdown" in caplog.text
        assert recorder.pending_observation_count() == 0

    @pytest.mark.asyncio
    async def test_aclose_sweeps_windows_and_unexpired_persisted(self):
        """F33：停机批量收口到期窗口；未到期窗口截止已持久化，跨重启由下次
        启动的惰性批量收口按期关闭（不再滞留未关闭，也不强制提前关闭）。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao, window_seconds=3600.0)
        recorder.observe_usage(_observation("att-1"))
        await recorder.aclose()
        dao.close_expired_usage_windows.assert_awaited()

    @pytest.mark.asyncio
    async def test_aclose_cancelled_error_propagates(self):
        """R2：停机 flush 被 cleanup 预算取消时 CancelledError 传播，不吞没；
        取消不置完成标记、不清缓冲（S-UREC-01）——下次顺序 aclose 重试重放
        相同事实后清空。"""
        dao = _dao_mock()

        async def _cancel(*args, **kwargs):
            raise asyncio.CancelledError

        dao.settle_attempt_usage = AsyncMock(side_effect=_cancel)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await recorder.aclose()
        # R2 语义：精确断言取消类型传播不吞没；取消中断 flush，
        # 条目留存内存不静默销毁（可经下次停机 flush 重试）
        assert excinfo.type is asyncio.CancelledError
        assert recorder.pending_observation_count() == 1
        # S-UREC-01：取消不进入「关闭完成」状态（旧实现此处 _closed 已为 True，
        # 二次 aclose 走幂等分支静默清缓冲丢弃未结算事实）
        assert recorder._closed is False
        # 第二次 aclose（账本恢复）：重试 flush 重放相同事实后清空并置完成标记
        dao.settle_attempt_usage = AsyncMock(return_value=True)
        await recorder.aclose()
        assert dao.settle_attempt_usage.await_count == 1
        kwargs = dao.settle_attempt_usage.await_args.kwargs
        assert kwargs["attempt_id"] == "att-1"
        assert kwargs["status"] == "cancelled"
        assert recorder.pending_observation_count() == 0
        assert recorder._closed is True

    @pytest.mark.asyncio
    async def test_aclose_cancelled_then_retry_replays_retained_queue(self):
        """S-UREC-01 原始失败队列路径：flush 取消传播不置完成标记——下次 aclose
        重试仅重放未结算条目（已结算条目不重复写账，DAO revision 水位幂等兜底）。"""
        dao = _dao_mock()

        async def _cancel(*args, **kwargs):
            raise asyncio.CancelledError

        dao.settle_attempt_usage = AsyncMock(side_effect=_cancel)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        recorder.observe_usage(_observation("att-2"))
        # F19-003：submit_terminal 被取消同样保留原始终态事实（CancelledError 传播）
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await recorder.submit_terminal(_terminal("att-1"))
        assert excinfo.type is asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await recorder.submit_terminal(_terminal("att-2"))
        assert excinfo.type is asyncio.CancelledError
        # 第一次 aclose：att-1 重放成功、att-2 重放被取消 → 传播，att-2 保留
        dao.settle_attempt_usage = AsyncMock(side_effect=[True, asyncio.CancelledError()])
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await recorder.aclose()
        assert excinfo.type is asyncio.CancelledError
        assert "att-1" not in recorder._pending_settle
        assert "att-2" in recorder._pending_settle
        assert recorder.pending_observation_count() == 1
        assert recorder._closed is False
        # 第二次 aclose（账本恢复）：仅重放 att-2 原始终态记录后清空
        dao.settle_attempt_usage = AsyncMock(return_value=True)
        await recorder.aclose()
        assert dao.settle_attempt_usage.await_count == 1
        replay = dao.settle_attempt_usage.await_args.kwargs
        assert replay["attempt_id"] == "att-2"
        assert replay["status"] == "succeeded"  # 原始终态重放，非合成 cancelled
        assert len(recorder._pending_settle) == 0
        assert recorder.pending_observation_count() == 0
        assert recorder._closed is True

    @pytest.mark.asyncio
    async def test_aclose_consecutive_cancellations_retain_facts_and_warn(self, caplog):
        """S-UREC-01：连续取消——事实保留 + 每次明确告警（R21 不伪装已结算），
        完成标记不置位，每次取消的 aclose 均实际尝试结算而非跳过 flush。"""
        dao = _dao_mock()

        async def _cancel(*args, **kwargs):
            raise asyncio.CancelledError

        dao.settle_attempt_usage = AsyncMock(side_effect=_cancel)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        with caplog.at_level(logging.WARNING):
            with pytest.raises(asyncio.CancelledError) as excinfo:
                await recorder.aclose()
            assert excinfo.type is asyncio.CancelledError
            with pytest.raises(asyncio.CancelledError) as excinfo:
                await recorder.aclose()
            assert excinfo.type is asyncio.CancelledError
        assert recorder.pending_observation_count() == 1
        assert recorder._closed is False
        assert caplog.text.count("aclose flush cancelled") == 2
        assert dao.settle_attempt_usage.await_count == 2

    @pytest.mark.asyncio
    async def test_aclose_second_close_after_success_is_idempotent(self):
        """S-UREC-01：成功关闭后二次 aclose 幂等——不新增写账、不重复收口窗口。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        await recorder.aclose()
        assert dao.settle_attempt_usage.await_count == 1
        sweep_count = dao.close_expired_usage_windows.await_count
        await recorder.aclose()
        assert dao.settle_attempt_usage.await_count == 1
        assert dao.close_expired_usage_windows.await_count == sweep_count
        assert recorder.pending_observation_count() == 0
        assert recorder._closed is True


class TestRevisionAdvancement:
    """F33：窗口内迟到修订单调推进——observe 修订接收 / 结算 revision 水位 /
    重复与乱序幂等（R22 最终值为最大值）/ 幂等重提交水位不变（F19 兼容）。"""

    @pytest.mark.asyncio
    async def test_first_settle_uses_revision_one(self):
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        await recorder.submit_terminal(_terminal("att-1"))
        assert dao.settle_attempt_usage.await_args.kwargs["usage_revision"] == 1

    @pytest.mark.asyncio
    async def test_revision_observation_advances_settlement(self):
        """窗口内修订观察（revision > 水位）被接收：重提交以新水位 + 修订 usage 结算。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        await recorder.submit_terminal(_terminal("att-1"))
        recorder.observe_usage(_revised_observation("att-1", usage_revision=2))
        await recorder.submit_terminal(_terminal("att-1"))
        second = dao.settle_attempt_usage.await_args_list[1].kwargs
        assert second["usage_revision"] == 2
        # 修订快照权威（record 为修订前终态，其 usage 是旧事实）
        assert second["usage"] is not None
        assert second["usage"].input_total_tokens == 200

    @pytest.mark.asyncio
    async def test_duplicate_revision_ignored(self):
        """同 revision 重复观察幂等忽略：水位不重复推进（防双计前置守卫）。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        recorder.observe_usage(_revised_observation("att-1", usage_revision=2))
        recorder.observe_usage(_revised_observation("att-1", usage_revision=2))
        # 重复修订不产生重复条目：仅 1 份修订快照
        assert recorder.pending_observation_count() == 1
        await recorder.submit_terminal(_terminal("att-1"))
        assert dao.settle_attempt_usage.await_args.kwargs["usage_revision"] == 2

    @pytest.mark.asyncio
    async def test_out_of_order_revision_keeps_max(self):
        """R22：乱序修订（rev3 先到、rev2 后到）不回退——最终值为最大修订。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        await recorder.submit_terminal(_terminal("att-1"))
        recorder.observe_usage(_revised_observation("att-1", usage_revision=3))
        recorder.observe_usage(_revised_observation("att-1", usage_revision=2))
        # 快照保持 rev3 内容（乱序旧修订不覆盖最新事实）
        stored = recorder.observed_usage("att-1")
        assert stored is not None
        assert stored["usage"] is not None
        assert stored["usage"].input_total_tokens == 200
        await recorder.submit_terminal(_terminal("att-1"))
        revisions = [c.kwargs["usage_revision"] for c in dao.settle_attempt_usage.await_args_list]
        assert revisions == [1, 3]

    @pytest.mark.asyncio
    async def test_idempotent_resubmit_keeps_revision(self):
        """F19 防双计兼容：无新修订的幂等重提交水位不变（重放 revision 恒同）。

        重提交形态与 executor F18 一致：record 自带结算元数据（观察已随首次
        成功移除），结算走 record-only 回退路径，revision 取持久水位（仍 1）。
        """
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        await recorder.submit_terminal(_terminal("att-1"))
        replay_record = AttemptTerminalRecord(
            attempt_id="att-1",
            invocation_id="inv-1",
            status="succeeded",
            usage=_usage(),
            error_code=None,
            duration_ms=123.4,
            metadata={"connection_id": "conn-remote", "month": "202610"},
        )
        await recorder.submit_terminal(replay_record)
        revisions = [c.kwargs["usage_revision"] for c in dao.settle_attempt_usage.await_args_list]
        assert revisions == [1, 1]


class TestRecordOperationLedgerRefs:
    """T-06：operation 行原账本引用写回（失败不伪装为已写，R21）。"""

    @pytest.mark.asyncio
    async def test_persists_refs_through_ledger_dao(self):
        dao = _dao_mock()
        dao.record_operation_ledger_refs = AsyncMock(return_value=True)
        recorder = UsageRecorder(dao_provider=lambda: dao)

        outcome = await recorder.record_operation_ledger_refs(
            user_scope="user-1",
            operation_id="mc-1",
            invocation_id="mc-1",
            attempt_ids=("att-1",),
        )

        assert outcome.persisted is True
        assert outcome.error_code is None
        dao.record_operation_ledger_refs.assert_awaited_once_with(
            user_scope="user-1",
            operation_id="mc-1",
            invocation_id="mc-1",
            attempt_ids=("att-1",),
        )

    @pytest.mark.asyncio
    async def test_missing_operation_row_is_not_persisted(self):
        dao = _dao_mock()
        dao.record_operation_ledger_refs = AsyncMock(return_value=False)
        recorder = UsageRecorder(dao_provider=lambda: dao)

        outcome = await recorder.record_operation_ledger_refs(
            user_scope="user-1", operation_id="mc-missing", invocation_id="mc-missing"
        )

        assert outcome.persisted is False
        assert outcome.error_code == "OPERATION_ROW_MISSING"

    @pytest.mark.asyncio
    async def test_unavailable_ledger_is_not_persisted(self):
        recorder = UsageRecorder(dao_provider=lambda: None)

        outcome = await recorder.record_operation_ledger_refs(
            user_scope="user-1", operation_id="mc-1", invocation_id="mc-1"
        )

        assert outcome.persisted is False
        assert outcome.error_code == "DB_UNAVAILABLE"

    @pytest.mark.asyncio
    async def test_window_expires_at_persisted_naive_utc(self):
        """F33：窗口截止真实持久化（修复前 metadata 透传恒 None → 永久未关闭）。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        await recorder.submit_terminal(_terminal("att-1"))
        expires = dao.settle_attempt_usage.await_args.kwargs["usage_window_expires_at"]
        assert expires is not None
        assert isinstance(expires, datetime.datetime)
        assert expires.tzinfo is None  # naive UTC，与 DAO 侧 now() AT TIME ZONE 'UTC' 同域


class TestRevisionWatermarkReclaim:
    """S-UREC-02：修订水位生命周期回收——成功 aclose 最终清理块全量清空；
    取消路径保留（与事实缓冲同生命周期）；回收后旧响应重提交由 DAO 持久
    accounted 水位拒绝（内存不残留、不双计）。运行期逐窗口回收不在本次范围。"""

    @pytest.mark.asyncio
    async def test_aclose_clears_watermarks_after_multiple_attempts_settled(self):
        """多个不同 attempt 成功落账且修订推进水位后 aclose → 水位随其余缓冲清空。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        recorder.observe_usage(_revised_observation("att-1", usage_revision=3))
        recorder.observe_usage(_observation("att-2"))
        recorder.observe_usage(_observation("att-3"))
        for attempt_id in ("att-1", "att-2", "att-3"):
            assert (await recorder.submit_terminal(_terminal(attempt_id))).persisted is True
        assert recorder._revision_watermarks == {"att-1": 3, "att-2": 1, "att-3": 1}
        await recorder.aclose()
        assert recorder._revision_watermarks == {}
        assert recorder.pending_observation_count() == 0
        assert recorder._closed is True

    @pytest.mark.asyncio
    async def test_aclose_cancelled_keeps_watermarks(self):
        """取消路径水位保留：flush 被 CancelledError 打断时不清水位（清理块未到达），
        完成标记不置位，下次顺序 aclose 重试后随成功清理一并回收。"""
        dao = _dao_mock()

        async def _cancel(*args, **kwargs):
            raise asyncio.CancelledError

        dao.settle_attempt_usage = AsyncMock(side_effect=_cancel)
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        recorder.observe_usage(_revised_observation("att-1", usage_revision=2))
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await recorder.aclose()
        assert excinfo.type is asyncio.CancelledError
        # 水位随事实缓冲保留（若误清则旧修订重放将失去内存单调防线）
        assert recorder._revision_watermarks == {"att-1": 2}
        assert recorder._closed is False
        # 第二次 aclose（账本恢复）：重试 flush 后清理块回收水位
        dao.settle_attempt_usage = AsyncMock(return_value=True)
        await recorder.aclose()
        assert recorder._revision_watermarks == {}
        assert recorder._closed is True

    @pytest.mark.asyncio
    async def test_replay_after_reclaim_rejected_by_dao_watermark(self):
        """回收后旧响应重提交：内存水位已清，observe 重建观察并以 revision=1
        落账；防双计由 DAO accounted_usage_revision 持久水位拒绝（模拟返回 False）
        → Recorder 收敛 OWNER_LEASE_LOST 并丢弃观察，内存不残留。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-1"))
        assert (await recorder.submit_terminal(_terminal("att-1"))).persisted is True
        await recorder.aclose()
        assert recorder._revision_watermarks == {}
        # 旧响应迟到重放：观察重建（内存水位已回收，无法在 Recorder 侧拦截）
        recorder.observe_usage(_observation("att-1"))
        assert recorder.pending_observation_count() == 1
        # DAO 侧行已结算（accounted_revision >= 1）→ revision=1 不推进 → 返回 False
        dao.settle_attempt_usage = AsyncMock(return_value=False)
        outcome = await recorder.submit_terminal(_terminal("att-1"))
        assert outcome == PersistenceOutcome(persisted=False, error_code="OWNER_LEASE_LOST")
        submit_kwargs = dao.settle_attempt_usage.await_args.kwargs
        assert submit_kwargs["usage_revision"] == 1
        # 被拒后观察确认丢弃：内存不残留（水位/观察/窗口均不留旧响应条目）
        assert recorder.pending_observation_count() == 0
        assert "att-1" not in recorder._pending_settle


class TestUsageWindowScanF33:
    """F33：窗口扫描批量收口——确认关闭才移除扫描项；未到期项保留；
    重启后内存登记已失时由首次落账触发的批量收口恢复扫描。"""

    @pytest.mark.asyncio
    async def test_expired_window_removed_after_confirmed_close(self):
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao, window_seconds=0.0)
        recorder.observe_usage(_observation("att-1"))
        await recorder.submit_terminal(_terminal("att-1"))
        dao.close_expired_usage_windows.assert_awaited()
        # 确认关闭（SQL 成功）后内存扫描项移除
        assert recorder._windows == {}

    @pytest.mark.asyncio
    async def test_scan_failure_keeps_window_entry_for_retry(self):
        """收口失败不移除扫描项（修复前先 pop 后 close，失败即永久滞留未关闭）。"""
        dao = _dao_mock()
        dao.close_expired_usage_windows = AsyncMock(side_effect=RuntimeError("boom"))
        recorder = UsageRecorder(dao_provider=lambda: dao, window_seconds=0.0)
        recorder.observe_usage(_observation("att-1"))
        await recorder.submit_terminal(_terminal("att-1"))
        assert "att-1" in recorder._windows

    @pytest.mark.asyncio
    async def test_unexpired_window_kept_until_expiry(self):
        """保护期内窗口不提前关闭：内存项保留，截止已持久化跨重启按期收口。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao, window_seconds=3600.0)
        recorder.observe_usage(_observation("att-1"))
        await recorder.submit_terminal(_terminal("att-1"))
        assert "att-1" in recorder._windows

    @pytest.mark.asyncio
    async def test_restarted_recorder_recovers_pending_windows(self):
        """重启后恢复扫描：新实例（内存登记已失）首次落账即触发批量收口，
        DAO 层按持久化截止关闭全部到期未关闭行（含 NULL 历史行兜底）。"""
        dao = _dao_mock()
        recorder = UsageRecorder(dao_provider=lambda: dao)
        recorder.observe_usage(_observation("att-new"))
        await recorder.submit_terminal(_terminal("att-new"))
        dao.close_expired_usage_windows.assert_awaited_once()
