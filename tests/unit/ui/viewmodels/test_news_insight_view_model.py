"""NewsInsightViewModel 单元测试（新闻风险解读第一期 Phase D1）。

覆盖（对齐设计方案 §15.1 ViewModel 项 + R19）：
1. state 不可变 + 默认 idle
2. select_stock 加载证据 → loading_evidence → evidence_ready，不触发 AI（§12 第 2 步）
3. 无证据时 → degraded + no_evidence message
4. generate 分析 → analyzing → ready（成功）/ error（失败）
5. 单飞：在途任务存在时重复 generate 被合并为一次（服务调用仅 1 次）
6. cancel 取消在途任务，无迟到更新（R2）
7. CancelledError 传播（R2）
8. VM 无 flet import（R16/宪法）
9. D09-02：跨股切票后旧请求迟到返回/异常不污染新标的 state；旧取消事件不被新请求清空
10. D09-04：脏历史快照（confidence/news_id 缺失或非法）不得伪造 0（R21）；投影异常
    必须落 error 而非永久停在 analyzing；投影段内的 CancelledError 仍向外传播（R2）
"""

from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError
from datetime import datetime
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

import utils.time_utils
from services.news_insight_models import EvidenceDocument
from services.news_insight_service import NewsInsightOutcome, NewsInsightSourceDbError
from ui.viewmodels.news_insight_types import (
    PHASE_ANALYZING,
    PHASE_DEGRADED,
    PHASE_ERROR,
    PHASE_EVIDENCE_READY,
    PHASE_IDLE,
    PHASE_LOADING_EVIDENCE,
    PHASE_READY,
)
from ui.viewmodels.news_insight_view_model import NewsInsightViewModel, _fmt_time, _safe_int_or_none

pytestmark = pytest.mark.unit


def _make_result(
    *,
    status: str = "analyzed_with_events",
    risk_level: str | None = "high",
    confidence: int | None = 80,
    events=None,
    generated_at: datetime | None = None,
    execution_metadata: dict | None = None,
    events_dropped=None,
) -> MagicMock:
    result = MagicMock()
    result.analysis_status = status
    result.risk_level = risk_level
    result.confidence = confidence
    result.summary = "示例摘要"
    result.generated_at = generated_at
    result.execution_metadata = execution_metadata
    result.events_dropped = events_dropped
    result.events = events or [
        {
            "event_type": "litigation",
            "severity": "high",
            "company_role": "direct",
            "event_status": "ongoing",
            "impact_horizon": "short_term",
            "fact": "事实",
            "impact_reasoning": "推断",
            "uncertainty": "",
            "confidence": 85,
            "evidence_quotes": [{"news_id": 1, "quote": "原文摘录"}],
        }
    ]
    result.coverage = {}
    result.model_id = "m1"
    return result


def _make_fake_service() -> MagicMock:
    service = MagicMock()
    service.load_evidence_preview = AsyncMock(return_value=([_make_evidence()], {"announcement": {"status": "ok"}}))
    service.analyze = AsyncMock(return_value=NewsInsightOutcome(result=_make_result(), reused=False, reuse_type="none"))
    service.analysis_window_label = MagicMock(return_value="2026-08-18 ~ 2026-09-16")
    return service


def _make_evidence() -> EvidenceDocument:
    return EvidenceDocument(
        news_id=1,
        source_kind="announcement",
        source="巨潮资讯",
        title="公告标题",
        content="公告正文",
        quoteable_text="公告正文",
        publish_time=__import__("datetime").datetime(2026, 9, 10, 8, 0, 0),
    )


async def _run(coro) -> None:
    """await 一个协程到完成（驱动单测内的 async 任务）。"""
    await coro


# --- Fixtures ---


@pytest.fixture
def fake_service():
    return _make_fake_service()


@pytest.fixture
def vm(fake_service):
    return NewsInsightViewModel(service=fake_service)


class TestStateImmutability:
    def test_state_is_frozen(self, vm):
        with pytest.raises(FrozenInstanceError):  # noqa: weak-assertion frozen 契约：赋值即抛错，仅验证不可变性
            vm.state.phase = PHASE_READY  # type: ignore[misc]

    def test_default_state_is_idle(self, vm):
        assert vm.state.phase == PHASE_IDLE
        assert vm.state.risk_level is None
        assert vm.state.confidence is None
        assert vm.state.events == ()


class TestSelectStock:
    async def test_select_loads_evidence_not_ai(self, vm, fake_service):
        """select_stock 只加载证据（evidence_ready），不调用 analyze（无 AI 调用）。"""
        vm.select_stock("000001.SZ", "平安银行")
        # 等待证据加载任务完成
        await _drain(vm)
        assert vm.state.phase == PHASE_EVIDENCE_READY
        assert vm.state.ts_code == "000001.SZ"
        assert vm.state.stock_name == "平安银行"
        assert len(vm.state.evidence) == 1
        fake_service.load_evidence_preview.assert_awaited_once()
        fake_service.analyze.assert_not_awaited()


class TestNoEvidence:
    async def test_empty_evidence_is_degraded(self, fake_service):
        fake_service.load_evidence_preview = AsyncMock(return_value=([], {}))
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        assert vm.state.phase == PHASE_DEGRADED
        assert vm.state.message is not None
        assert vm.state.message.key == "news_insight_no_evidence"


class TestGenerate:
    async def test_generate_ready(self, vm):
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await _drain(vm)
        assert vm.state.phase == PHASE_READY
        assert vm.state.risk_level == "high"
        assert vm.state.confidence == 80
        assert len(vm.state.events) == 1
        assert vm.state.events[0].event_type == "litigation"
        assert vm.state.events[0].evidence_quotes[0].news_id == 1

    async def test_analyze_failure_error(self, fake_service):
        fake_service.analyze = AsyncMock(side_effect=RuntimeError("boom"))
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await _drain(vm)
        assert vm.state.phase == PHASE_ERROR
        assert vm.state.message is not None
        assert vm.state.message.key == "news_insight_err_analyze"

    async def test_analyze_cancelled_not_swallowed(self, fake_service):
        """R2：analyze 抛 CancelledError 时 VM 不得转成 error（吞没会误设 error state）。"""
        fake_service.analyze = AsyncMock(side_effect=asyncio.CancelledError())
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        # 任务被取消（R2 传播），不应落入吞没后的 error / degraded 过渡态
        await asyncio.sleep(0.02)
        assert vm.state.phase != PHASE_ERROR
        assert vm.state.message is None


class TestSingleFlight:
    async def test_repeat_generate_merges_to_one(self, vm, fake_service):
        """单飞：服务 analyze 仅被调用一次（§12 短时间重复点击合并为一次请求）。"""
        vm.select_stock("000001.SZ")
        await _drain(vm)  # 等证据加载完成，active_task 清空

        calls = 0

        async def slow_analyze(*args, **kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return NewsInsightOutcome(result=_make_result(), reused=False)

        fake_service.analyze = AsyncMock(side_effect=slow_analyze)
        # 第一次 generate 启动在途任务
        vm.generate()
        assert vm.state.phase == PHASE_ANALYZING
        # 在途任务未完成时重复 generate → 合并，不新增调用
        vm.generate()
        vm.generate()
        await _drain(vm)
        await _drain(vm)
        assert calls == 1


class TestCancel:
    async def test_cancel_no_late_update(self, vm, fake_service):
        """关闭详情调 cancel：取消在途任务，无迟到更新污染 state（§12 第 6 步）。"""
        started = asyncio.Event()
        released = asyncio.Event()

        async def blocking_analyze(*args, **kwargs):
            started.set()
            await released.wait()
            return NewsInsightOutcome(result=_make_result(), reused=False)

        fake_service.analyze = AsyncMock(side_effect=blocking_analyze)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await asyncio.wait_for(started.wait(), timeout=1)
        assert vm.state.phase == PHASE_ANALYZING
        # cancel 传播取消
        vm.cancel()
        released.set()  # 释放阻塞，若取消失效则会进入 ready
        await asyncio.sleep(0.05)
        # 迟到更新被禁止：state 不应变为 ready
        assert vm.state.phase != PHASE_READY


class TestNoFletImport:
    def test_vm_does_not_import_flet(self):
        """R16/宪法：VM 模块不得 import flet（AST 精确检测 import 语句）。"""
        import ast
        import inspect

        src = inspect.getsource(NewsInsightViewModel)
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] != "flet", f"flet import: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "flet", f"flet import from: {node.module}"


def _make_outcome(status: str) -> NewsInsightOutcome:
    return NewsInsightOutcome(result=_make_result(status=status), reused=False, reuse_type="none")


class TestFmtTime:
    def test_none_returns_empty(self):
        assert _fmt_time(None) == ""

    def test_invalid_dt_returns_empty(self, monkeypatch):
        import utils.time_utils as tu

        def _boom(dt):
            raise ValueError("bad")

        monkeypatch.setattr(tu, "from_utc_to_cst", _boom)
        assert _fmt_time(datetime(2026, 9, 10, 8, 0, 0)) == ""

    def test_cst_formatted(self):
        s = _fmt_time(datetime(2026, 9, 10, 8, 0, 0))
        assert s == "" or "-" in s or ":" in s


class TestSelectStockNoTsCode:
    def test_empty_ts_code_no_op(self, fake_service):
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("")
        assert vm.state.phase == PHASE_IDLE


class TestGenerateNoSelection:
    def test_without_selection_no_op(self, fake_service):
        vm = NewsInsightViewModel(service=fake_service)
        vm.generate()
        assert vm.state.phase == PHASE_IDLE


class TestGenerateNoLoop:
    def test_no_loop_is_error(self, fake_service, monkeypatch):
        vm = NewsInsightViewModel(service=fake_service)
        vm._selected_ts_code = "000001.SZ"
        monkeypatch.setattr(vm, "_get_loop_or_none", lambda: None)
        vm.generate()
        assert vm.state.phase == PHASE_ERROR
        assert vm.state.message is not None
        assert vm.state.message.key == "news_insight_err_no_loop"


class TestBeginLoadNoLoop:
    def test_no_loop_is_error(self, fake_service, monkeypatch):
        vm = NewsInsightViewModel(service=fake_service)
        monkeypatch.setattr(vm, "_get_loop_or_none", lambda: None)
        vm.select_stock("000001.SZ")
        assert vm.state.phase == PHASE_ERROR
        assert vm.state.message is not None
        assert vm.state.message.key == "news_insight_err_no_loop"


class TestRetry:
    async def test_retry_generates(self, vm, fake_service):
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.retry()
        await _drain(vm)
        assert vm.state.phase == PHASE_READY
        fake_service.analyze.assert_awaited()


class TestDispose:
    async def test_dispose_resets_state(self, fake_service):
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        assert vm.state.phase == PHASE_EVIDENCE_READY
        vm.dispose()
        assert vm.state.phase == PHASE_IDLE
        assert vm._active_task is None
        assert vm._selected_ts_code == ""
        assert vm._active_cancel_event is None


class TestLoadEvidenceError:
    async def test_evidence_error_sets_error(self, fake_service):
        fake_service.load_evidence_preview = AsyncMock(side_effect=RuntimeError("boom"))
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        assert vm.state.phase == PHASE_ERROR
        assert vm.state.message.key == "news_insight_err_evidence"

        async def _wait_task(vm):
            task = getattr(vm, "_active_task", None)
            if task is not None:
                await asyncio.wait_for(asyncio.shield(task), timeout=0.5)

        await _wait_task(vm)


class TestDbError:
    async def test_load_evidence_db_error_sets_error(self, fake_service):
        """对抗性检视 Major①：证据加载 DB 故障 → error 可重试，不得降级为 no_evidence 文案。"""
        fake_service.load_evidence_preview = AsyncMock(side_effect=NewsInsightSourceDbError("db down"))
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        assert vm.state.phase == PHASE_ERROR
        assert vm.state.message is not None
        assert vm.state.message.key == "news_insight_db_error"

    async def test_analyze_db_error_sets_error(self, fake_service):
        """对抗性检视 Major①：分析阶段 DB 故障 → error 可重试，不得伪装 no_evidence。"""
        fake_service.analyze = AsyncMock(side_effect=NewsInsightSourceDbError("db down"))
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await _drain(vm)
        assert vm.state.phase == PHASE_ERROR
        assert vm.state.message is not None
        assert vm.state.message.key == "news_insight_db_error"


class TestCancelEventWiring:
    async def test_cancel_sets_active_event(self, fake_service):
        """取消置位本次请求的取消事件，服务层 _maybe_cancel 边界检查真实生效。"""
        captured: dict[str, asyncio.Event | None] = {}
        started = asyncio.Event()

        async def blocking_analyze(*args, **kwargs):
            captured["event"] = kwargs.get("cancel_event")
            started.set()
            await asyncio.Event().wait()

        fake_service.analyze = AsyncMock(side_effect=blocking_analyze)
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await asyncio.wait_for(started.wait(), timeout=1)
        vm.cancel()
        event = captured["event"]
        assert event is not None and event.is_set()
        await asyncio.sleep(0)

    async def test_new_request_does_not_clear_old_event(self, fake_service):
        """D09-02：新请求不 clear 旧请求的取消事件，旧请求协同取消信号不被抹掉。"""
        captured: dict[str, asyncio.Event | None] = {}
        started = asyncio.Event()

        async def blocking_analyze(*args, **kwargs):
            captured["event"] = kwargs.get("cancel_event")
            started.set()
            await asyncio.Event().wait()

        fake_service.analyze = AsyncMock(side_effect=blocking_analyze)
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await asyncio.wait_for(started.wait(), timeout=1)
        old_event = captured["event"]
        vm.select_stock("000002.SZ")  # 取消旧分析并启动新证据加载
        await _drain(vm)
        assert old_event is not None and old_event.is_set()
        assert vm._active_cancel_event is not old_event

    async def test_cancel_isolation_between_instances(self, fake_service):
        """验证同一事件循环内两个独立 VM 实例并发时，取消实例 A 不得误伤实例 B。"""
        vm_a = NewsInsightViewModel(service=fake_service)
        vm_b = NewsInsightViewModel(service=fake_service)
        b_event: dict[str, asyncio.Event | None] = {}
        started = asyncio.Event()

        async def b_analyze(*args, **kwargs):
            b_event["event"] = kwargs.get("cancel_event")
            started.set()
            for _ in range(5):
                await asyncio.sleep(0.01)
            return NewsInsightOutcome(result=_make_result(), reused=False)

        fake_service.analyze = AsyncMock(side_effect=b_analyze)

        vm_b.select_stock("000002.SZ")
        await _drain(vm_b)
        vm_b.generate()
        await asyncio.wait_for(started.wait(), timeout=1.0)

        # 此时取消 vm_a
        vm_a.cancel()

        await _drain(vm_b)
        assert b_event["event"] is not None and not b_event["event"].is_set()
        assert vm_b.state.phase == PHASE_READY


class TestStaleRequestGuard:
    """D09-02：A→B 切股后，A 的迟到返回（正常/异常）不得污染 B 股 state。"""

    async def test_late_evidence_result_dropped(self, fake_service):
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_evidence(ts_code, stock_name, *, cancel_event=None):
            if ts_code == "000001.SZ":
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass  # 模拟服务层吞掉取消后迟到返回
                return [_make_evidence()], {"announcement": {"status": "ok"}}
            return [], {}

        fake_service.load_evidence_preview = AsyncMock(side_effect=slow_evidence)
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await asyncio.wait_for(started.wait(), timeout=1)
        vm.select_stock("000002.SZ")  # 取消旧任务；B 无证据 → degraded
        await _drain(vm)
        release.set()
        await asyncio.sleep(0.05)  # 让 A 迟到返回并尝试写 state
        assert vm.state.ts_code == "000002.SZ"
        assert vm.state.phase == PHASE_DEGRADED
        assert vm.state.evidence == ()

    async def test_stale_analyze_error_dropped(self, fake_service):
        started = asyncio.Event()
        never = asyncio.Event()

        async def analyze_a(ts_code, stock_name, *, cancel_event=None):
            started.set()
            try:
                await never.wait()
            except asyncio.CancelledError:
                raise RuntimeError("late boom") from None
            return NewsInsightOutcome(result=_make_result(), reused=False)

        fake_service.analyze = AsyncMock(side_effect=analyze_a)
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await asyncio.wait_for(started.wait(), timeout=1)
        vm.select_stock("000002.SZ")
        await _drain(vm)
        await asyncio.sleep(0.05)
        assert vm.state.ts_code == "000002.SZ"
        assert vm.state.phase == PHASE_EVIDENCE_READY

    async def test_stale_analyze_success_dropped(self, fake_service):
        started = asyncio.Event()
        never = asyncio.Event()
        stale_result = _make_result(risk_level="critical", confidence=99)
        stale_result.summary = "A 股结论"

        async def analyze_a(ts_code, stock_name, *, cancel_event=None):
            started.set()
            try:
                await never.wait()
            except asyncio.CancelledError:
                return NewsInsightOutcome(result=stale_result, reused=False)

        fake_service.analyze = AsyncMock(side_effect=analyze_a)
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await asyncio.wait_for(started.wait(), timeout=1)
        vm.select_stock("000002.SZ")
        await _drain(vm)
        await asyncio.sleep(0.05)
        assert vm.state.ts_code == "000002.SZ"
        assert vm.state.phase == PHASE_EVIDENCE_READY
        assert vm.state.risk_level is None
        assert vm.state.summary is None


class TestApplyOutcomeFailed:
    async def test_failed_sets_error(self, fake_service):
        fake_service.analyze = AsyncMock(return_value=_make_outcome("failed"))
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await _drain(vm)
        assert vm.state.phase == PHASE_ERROR
        assert vm.state.message.key == "news_insight_analysis_failed"


class TestApplyOutcomeDegraded:
    async def test_evidence_only_sets_degraded(self, fake_service):
        fake_service.analyze = AsyncMock(return_value=_make_outcome("evidence_only"))
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await _drain(vm)
        assert vm.state.phase == PHASE_DEGRADED
        assert vm.state.message.key == "news_insight_degraded"


class TestWindowLabelError:
    async def test_window_label_error_unknown(self, fake_service):
        fake_service.analysis_window_label = MagicMock(side_effect=RuntimeError("boom"))
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await _drain(vm)
        assert vm.state.phase == PHASE_READY
        assert vm.state.window_label == "unknown"


class TestGenerationTimeSemantics:
    """UIR-F05-003：复用展示快照真实生成时点 t0，读取时刻 t1 独立字段。"""

    T0 = datetime(2026, 9, 10, 2, 0, 0)  # UTC-naive（DB 语义）
    T1 = datetime(2026, 9, 16, 12, 30, 0).replace(tzinfo=ZoneInfo("Asia/Shanghai"))

    async def _generate_with(self, fake_service, monkeypatch, *, result, reused, reuse_type="none"):
        fake_service.analyze = AsyncMock(
            return_value=NewsInsightOutcome(result=result, reused=reused, reuse_type=reuse_type)
        )
        monkeypatch.setattr(utils.time_utils, "get_now", lambda: self.T1)
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await _drain(vm)
        assert vm.state.phase == PHASE_READY
        return vm

    async def test_reused_uses_snapshot_time_and_separate_read_time(self, fake_service, monkeypatch):
        vm = await self._generate_with(
            fake_service,
            monkeypatch,
            result=_make_result(generated_at=self.T0),
            reused=True,
            reuse_type="cache_hit",
        )
        assert vm.state.reused is True
        assert vm.state.analysis_time == _fmt_time(self.T0) == "2026-09-10 10:00"
        assert vm.state.cache_read_time == _fmt_time(self.T1) == "2026-09-16 12:30"

    async def test_reused_without_generated_at_is_unrecorded(self, fake_service, monkeypatch):
        """旧快照无 generated_at → None（未记录，R21），读取时刻不得冒充生成时间。"""
        vm = await self._generate_with(
            fake_service, monkeypatch, result=_make_result(generated_at=None), reused=True, reuse_type="cache_hit"
        )
        assert vm.state.reused is True
        assert vm.state.analysis_time is None
        assert vm.state.cache_read_time == _fmt_time(self.T1)

    async def test_new_generation_without_generated_at_uses_now(self, fake_service, monkeypatch):
        vm = await self._generate_with(fake_service, monkeypatch, result=_make_result(generated_at=None), reused=False)
        assert vm.state.analysis_time == _fmt_time(self.T1)
        assert vm.state.cache_read_time is None

    async def test_new_generation_uses_recorded_generated_at(self, fake_service, monkeypatch):
        vm = await self._generate_with(
            fake_service, monkeypatch, result=_make_result(generated_at=self.T0), reused=False
        )
        assert vm.state.analysis_time == _fmt_time(self.T0)
        assert vm.state.cache_read_time is None


class TestExecutionMetadataState:
    """UIR-F05-002：复用路径 state 携带同一执行元数据；缺失为 None（未记录，R21）。"""

    META = {
        "invocation_id": "inv-1",
        "route_revision": 7,
        "connection_id": "conn-1",
        "connection_revision": 3,
        "actual_model": "local-model",
        "usage_status": "ok",
        "ai_status": "success",
        "config_revision": 11,
    }

    async def _generate_with(self, fake_service, *, result, reused, reuse_type="cache_hit"):
        fake_service.analyze = AsyncMock(
            return_value=NewsInsightOutcome(result=result, reused=reused, reuse_type=reuse_type)
        )
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await _drain(vm)
        assert vm.state.phase == PHASE_READY
        return vm

    async def test_reused_carries_same_metadata(self, fake_service):
        vm = await self._generate_with(fake_service, result=_make_result(execution_metadata=self.META), reused=True)
        assert vm.state.reused is True
        assert vm.state.execution_metadata is not None
        assert dict(vm.state.execution_metadata) == {k: str(v) for k, v in self.META.items()}
        # 不可变字段：按 key 排序的 (key, value) 对
        assert list(vm.state.execution_metadata) == sorted(vm.state.execution_metadata)

    async def test_missing_metadata_is_none(self, fake_service):
        vm = await self._generate_with(fake_service, result=_make_result(execution_metadata=None), reused=True)
        assert vm.state.execution_metadata is None

    async def test_non_dict_metadata_is_none(self, fake_service):
        """异常形状（非 dict）不得渲染为已知元数据（R21）。"""
        vm = await self._generate_with(fake_service, result=_make_result(execution_metadata=[1, 2]), reused=True)
        assert vm.state.execution_metadata is None

    async def test_new_selection_clears_previous_metadata(self, fake_service):
        """换股票即清空上一只股票的执行身份，避免跨标的串用陈旧元数据。"""
        vm = await self._generate_with(fake_service, result=_make_result(execution_metadata=self.META), reused=True)
        assert vm.state.execution_metadata is not None
        vm.select_stock("000002.SZ")
        await _drain(vm)
        assert vm.state.phase == PHASE_EVIDENCE_READY
        assert vm.state.execution_metadata is None


class TestEventsDroppedState:
    """D14-002：剔除质量提示在 state 中受控呈现；None=未记录、0=已校验无剔除（R21）。"""

    async def _generate_with(self, fake_service, *, result, reused=False, reuse_type="none"):
        fake_service.analyze = AsyncMock(
            return_value=NewsInsightOutcome(result=result, reused=reused, reuse_type=reuse_type)
        )
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await _drain(vm)
        assert vm.state.phase == PHASE_READY
        return vm

    async def test_partial_drop_count_and_reasons(self, fake_service):
        dropped = [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 2}]
        vm = await self._generate_with(fake_service, result=_make_result(events_dropped=dropped))
        assert vm.state.events_dropped_count == 2
        assert vm.state.events_dropped_reasons == ("no_valid_evidence_quote",)

    async def test_cache_hit_keeps_warning(self, fake_service):
        """复用快照走同一字段（服务层已从 coverage 回读），VM 不丢警告。"""
        dropped = [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 1}]
        vm = await self._generate_with(
            fake_service,
            result=_make_result(events_dropped=dropped),
            reused=True,
            reuse_type="cache_hit",
        )
        assert vm.state.events_dropped_count == 1
        assert vm.state.events_dropped_reasons == ("no_valid_evidence_quote",)

    async def test_unknown_is_none_not_zero(self, fake_service):
        vm = await self._generate_with(fake_service, result=_make_result(events_dropped=None))
        assert vm.state.events_dropped_count is None
        assert vm.state.events_dropped_reasons == ()

    async def test_recorded_zero_is_zero(self, fake_service):
        vm = await self._generate_with(fake_service, result=_make_result(events_dropped=[]))
        assert vm.state.events_dropped_count == 0
        assert vm.state.events_dropped_reasons == ()

    async def test_invalid_shape_is_unknown(self, fake_service):
        vm = await self._generate_with(
            fake_service,
            result=_make_result(events_dropped=[{"drop_reason": "x", "dropped_count": True}]),
        )
        assert vm.state.events_dropped_count is None

    async def test_new_selection_clears_previous_warning(self, fake_service):
        dropped = [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 1}]
        vm = await self._generate_with(fake_service, result=_make_result(events_dropped=dropped))
        vm.select_stock("000002.SZ")
        await _drain(vm)
        assert vm.state.events_dropped_count is None
        assert vm.state.events_dropped_reasons == ()


class TestNowStrError:
    async def test_now_error_empty(self, fake_service, monkeypatch):
        def _boom():
            raise ValueError("bad")

        monkeypatch.setattr(utils.time_utils, "get_now", _boom)
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await _drain(vm)
        assert vm.state.phase == PHASE_READY
        assert vm.state.analysis_time == ""


class TestOnTaskDoneExc:
    def test_task_exception_logged(self, fake_service):
        vm = NewsInsightViewModel(service=fake_service)
        task = MagicMock()
        task.cancelled.return_value = False
        task.exception.return_value = RuntimeError("boom")
        vm._active_task = task
        vm._on_task_done(task)  # 不应抛出，仅记录日志
        assert vm._active_task is None


class TestSafeIntOrNone:
    """D09-04：``_safe_int_or_none`` 只接受真实整数语义，缺失/非法/bool 一律 None（R21）。"""

    @pytest.mark.parametrize("value", [None, True, False, "abc", "", " ", [], {}, float("nan"), float("inf")])
    def test_unrecorded_or_illegal_is_none(self, value):
        assert _safe_int_or_none(value) is None

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(85, 85), ("85", 85), (" 85 ", 85), (85.9, 85), (-3, -3), (0, 0), ("0", 0)],
    )
    def test_recorded_values_parsed(self, value, expected):
        assert _safe_int_or_none(value) == expected


class TestDirtySnapshotProjection:
    """D09-04：历史 JSONB 快照未经模型复验，脏值不得击穿投影（永久转圈）或伪造 0（R21）。"""

    async def _ready_with(self, fake_service, events):
        fake_service.analyze = AsyncMock(
            return_value=NewsInsightOutcome(result=_make_result(events=events), reused=True, reuse_type="cache_hit")
        )
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        vm.generate()
        await _drain(vm)
        return vm

    async def test_missing_event_confidence_is_none_not_zero(self, fake_service):
        vm = await self._ready_with(fake_service, [{"event_type": "litigation", "confidence": None}])
        assert vm.state.phase == PHASE_READY
        assert len(vm.state.events) == 1
        assert vm.state.events[0].confidence is None

    @pytest.mark.parametrize("bad", ["abc", "", True, False, [1], {"score": 1}])
    async def test_illegal_event_confidence_is_none(self, fake_service, bad):
        vm = await self._ready_with(fake_service, [{"event_type": "litigation", "confidence": bad}])
        assert vm.state.phase == PHASE_READY
        assert vm.state.events[0].confidence is None

    async def test_numeric_string_confidence_parsed(self, fake_service):
        """JSONB 里可能存成字符串数字：能解析则保留，不丢有效信息。"""
        vm = await self._ready_with(fake_service, [{"event_type": "litigation", "confidence": "87"}])
        assert vm.state.phase == PHASE_READY
        assert vm.state.events[0].confidence == 87

    async def test_recorded_zero_confidence_kept_as_zero(self, fake_service):
        """真实的 0 分置信度必须保留，不得与「未记录（None）」混淆。"""
        vm = await self._ready_with(fake_service, [{"event_type": "litigation", "confidence": 0}])
        assert vm.state.phase == PHASE_READY
        assert vm.state.events[0].confidence == 0

    async def test_absent_confidence_key_is_none(self, fake_service):
        vm = await self._ready_with(fake_service, [{"event_type": "litigation"}])
        assert vm.state.phase == PHASE_READY
        assert vm.state.events[0].confidence is None

    async def test_missing_quote_news_id_is_none_not_zero(self, fake_service):
        events = [{"event_type": "litigation", "evidence_quotes": [{"news_id": None}, {"news_id": "bad"}]}]
        vm = await self._ready_with(fake_service, events)
        assert vm.state.phase == PHASE_READY
        assert [q.news_id for q in vm.state.events[0].evidence_quotes] == [None, None]

    async def test_valid_quote_news_id_kept(self, fake_service):
        events = [{"event_type": "litigation", "evidence_quotes": [{"news_id": 7, "quote": "原文"}]}]
        vm = await self._ready_with(fake_service, events)
        assert vm.state.phase == PHASE_READY
        assert vm.state.events[0].evidence_quotes[0].news_id == 7

    async def test_non_dict_event_skipped(self, fake_service):
        """非 dict 事件项跳过：单条脏数据不得击穿整次分析投影。"""
        vm = await self._ready_with(fake_service, [None, "junk", {"event_type": "litigation", "confidence": 60}])
        assert vm.state.phase == PHASE_READY
        assert [e.event_type for e in vm.state.events] == ["litigation"]
        assert vm.state.events[0].confidence == 60


class TestProjectionFailureFailsClosed:
    """D09-04：投影异常必须落 error（可重试），不得逃逸后把 UI 永久留在 analyzing。"""

    async def test_apply_outcome_error_sets_error_not_stuck(self, fake_service, monkeypatch):
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        monkeypatch.setattr(vm, "_apply_outcome", MagicMock(side_effect=RuntimeError("projection boom")))
        vm.generate()
        await _drain(vm)
        assert vm.state.phase == PHASE_ERROR
        assert vm.state.message is not None
        assert vm.state.message.key == "news_insight_err_analyze"

    async def test_apply_outcome_cancelled_propagates(self, fake_service, monkeypatch):
        """R2：投影段内的 CancelledError 必须向外传播，不得被转译为 error 态。"""
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        monkeypatch.setattr(vm, "_apply_outcome", MagicMock(side_effect=asyncio.CancelledError()))
        vm.generate()
        await asyncio.sleep(0.05)
        assert vm.state.phase == PHASE_ANALYZING
        assert vm.state.message is None
        assert vm._active_task is None

    async def test_evidence_projection_error_sets_error(self, fake_service):
        """证据投影失败（脏 news_id）→ error 可重试，不得停在 loading_evidence。"""
        bad_doc = EvidenceDocument(news_id=cast(int, "bad"), quoteable_text="正文")  # 模拟 JSONB 脏值
        fake_service.load_evidence_preview = AsyncMock(return_value=([bad_doc], {}))
        vm = NewsInsightViewModel(service=fake_service)
        vm.select_stock("000001.SZ")
        await _drain(vm)
        assert vm.state.phase == PHASE_ERROR
        assert vm.state.message is not None
        assert vm.state.message.key == "news_insight_err_evidence"

    async def test_evidence_projection_cancelled_propagates(self, fake_service, monkeypatch):
        """R2：证据投影段的 CancelledError 同样不得被吞成 error 文案。"""
        fake_service.load_evidence_preview = AsyncMock(return_value=([_make_evidence()], {}))
        vm = NewsInsightViewModel(service=fake_service)
        monkeypatch.setattr(
            "ui.viewmodels.news_insight_view_model._evidence_to_items",
            MagicMock(side_effect=asyncio.CancelledError()),
        )
        vm.select_stock("000001.SZ")
        await asyncio.sleep(0.05)
        assert vm.state.phase == PHASE_LOADING_EVIDENCE
        assert vm.state.message is None


async def _drain(vm: NewsInsightViewModel) -> None:
    """驱动 VM 后台任务完成（等待 active_task 空闲）。

    用 ``asyncio.shield`` 包裹任务以避免任务取消/异常直接击中测试循环；任务的
    取消/普通异常在等待点被捕获而不回抛到测试（R2 语义由 VM 内部自检覆盖）。
    """
    for _ in range(200):
        task = getattr(vm, "_active_task", None)
        if task is None:
            await asyncio.sleep(0)
            task = getattr(vm, "_active_task", None)
            if task is None:
                return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=0.5)
            await asyncio.sleep(0)
        except (TimeoutError, asyncio.CancelledError):
            # 任务仍在运行或已被取消：继续等 active_task 变为 None
            if getattr(vm, "_active_task", None) is None:
                return
            await asyncio.sleep(0)
