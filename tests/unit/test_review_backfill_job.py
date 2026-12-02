# pyright: reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

"""services/scheduled_jobs/review_backfill 单元测试（D2-4 / BIZ-03 / RV-04）。

延迟回填 job：先 T+1（打标签依据），再 T+5（远期收益），返回合计回填描述。
backfill 本身幂等（只回填 t1_pct / t5_pct IS NULL），故 job 无需 idempotency 标记。
RV-04: job 经 TaskManager 提交（结果对用户可见），测试捕获 coroutine_factory
手动执行以验证回填顺序、结果描述与基准诊断拼接。
"""

import asyncio
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from core.i18n import I18n, Message
from data.persistence.daos.base_dao import DatabaseQueryError
from services.scheduled_jobs.review_backfill import build_review_backfill_job
from services.task_manager import EXCLUSIVE_GROUP_MARKET_SYNC

if TYPE_CHECKING:
    from utils.scheduler_service import SchedulerService

pytestmark = pytest.mark.unit


class _FakeSvc:
    """最小 SchedulerService 替身：承载 register_job 注入的 callable。"""

    def __init__(self) -> None:
        self.job: object = None
        # D11-S01: 记录被接纳的 task_id（job 提交后回调）。
        self.noted_tasks: list[tuple[str, str]] = []
        # D08-08: 失败原因登记/清除调用记录。
        self.failure_records: list[tuple[str, BaseException]] = []
        self.cleared: list[str] = []

    def register(self, job) -> None:
        self.job = job

    def note_submitted_task(self, job_id: str, task_id: str | None) -> None:
        if task_id:
            self.noted_tasks.append((job_id, task_id))

    def record_job_failure(self, job_id: str, exc: BaseException) -> None:
        self.failure_records.append((job_id, exc))

    def clear_job_failure(self, job_id: str) -> None:
        self.cleared.append(job_id)


def _make_mock_rm(
    t1_count: int = 7,
    t5_count: int = 42,
    diag: str | None = None,
    expired_count: int = 0,
    untradable_count: int = 0,
) -> MagicMock:
    mock_rm = MagicMock()
    mock_rm.backfill_t1_returns = AsyncMock(return_value=t1_count)
    mock_rm.backfill_horizon_returns = AsyncMock(return_value=t5_count)
    # RV-11: 常驻过期清扫挂接 job，mock 其返回清理条数（默认 0 = 无僵尸）。
    mock_rm.expire_stale_pending = AsyncMock(return_value=expired_count)
    mock_rm._benchmark_diag = diag
    # MAJOR-02: 不可成交计数（默认 0 = 无，镜像 ReviewManager 真实初始值，
    # 避免裸 MagicMock 自动属性为真值而误触发诊断拼接）。
    mock_rm._untradable_count = untradable_count
    return mock_rm


async def _submit_and_run(job, mock_tm_cls) -> str:
    """执行 job（提交任务）并模拟任务中心执行 coroutine_factory，返回结果字符串。

    同时锁定提交契约（unique_key / 不可取消 / 任务类型 / 行情同步互斥组），防止注册键
    漂移、误改为可取消（回填进行中取消会留下半完成状态）或丢失与行情同步的互斥约束。
    """
    with patch("services.scheduled_jobs.review_backfill.ConfigHandler") as mock_ch:
        mock_ch.is_auto_update_enabled.return_value = True
        await job(_FakeSvc())
    submit_kwargs = mock_tm_cls.return_value.submit_task.call_args.kwargs
    assert submit_kwargs["unique_key"] == "review_backfill"
    assert submit_kwargs["cancellable"] is False
    # D08-03: 回填读日更/补偿同步写入的行情表，必须入同组串行，避免读半成品快照。
    assert submit_kwargs["exclusive_group"] == EXCLUSIVE_GROUP_MARKET_SYNC
    # D8-05: 任务名/task_type 为 Message 结构化对象（非 I18n.get 预翻译文本），
    # 切换语言后任务中心可重译。
    assert submit_kwargs["task_type"] == Message("task_type_data_sync")
    assert submit_kwargs["name"].key == "sched_task_review_backfill"
    assert "date" in submit_kwargs["name"].params
    assert callable(submit_kwargs["coroutine_factory"])
    return await submit_kwargs["coroutine_factory"]("task-1")


class TestBuildReviewBackfillJob:
    @pytest.mark.asyncio
    async def test_job_calls_both_backfills_t1_first(self):
        """BIZ-03 顺序约束：T+1 先于 T+5（T+1 把 PENDING 推进 T1_DONE 后 T+5 通道才能取到）。
        RV-11: 过期清扫在两次回填之后（backfill 先试补数据，expire 后清仍未填的超窗 PENDING）。"""
        job = build_review_backfill_job()
        with (
            patch("services.scheduled_jobs.review_backfill.ReviewManager") as mock_rm_cls,
            patch("services.scheduled_jobs.review_backfill.TaskManager") as mock_tm_cls,
        ):
            mock_rm = _make_mock_rm()
            mock_rm_cls.return_value = mock_rm
            result = await _submit_and_run(job, mock_tm_cls)
        mock_rm.assert_has_calls(
            [
                call.backfill_t1_returns(),
                call.backfill_horizon_returns(),
                call.expire_stale_pending(),
            ]
        )
        assert "T+1 backfilled: 7" in result
        assert "T+5 backfilled: 42" in result

    @pytest.mark.asyncio
    async def test_job_result_includes_expired_count(self):
        """RV-11: 清理了僵尸 PENDING 时拼接清理条数（用户可见，对齐 RV-04 可见诊断原则）。"""
        job = build_review_backfill_job()
        with (
            patch("services.scheduled_jobs.review_backfill.ReviewManager") as mock_rm_cls,
            patch("services.scheduled_jobs.review_backfill.TaskManager") as mock_tm_cls,
        ):
            mock_rm = _make_mock_rm(expired_count=12)
            mock_rm_cls.return_value = mock_rm
            result = await _submit_and_run(job, mock_tm_cls)
        mock_rm.expire_stale_pending.assert_called_once_with()
        assert "stale expired: 12" in result

    @pytest.mark.asyncio
    async def test_job_omits_expired_suffix_when_zero(self):
        """RV-11: 无僵尸清理（count=0）时结果不含 "stale expired" 段，避免噪音。"""
        job = build_review_backfill_job()
        with (
            patch("services.scheduled_jobs.review_backfill.ReviewManager") as mock_rm_cls,
            patch("services.scheduled_jobs.review_backfill.TaskManager") as mock_tm_cls,
        ):
            mock_rm = _make_mock_rm(expired_count=0)
            mock_rm_cls.return_value = mock_rm
            result = await _submit_and_run(job, mock_tm_cls)
        assert "stale expired" not in result

    @pytest.mark.asyncio
    async def test_job_calls_backfill_and_returns_count(self):
        job = build_review_backfill_job()
        with (
            patch("services.scheduled_jobs.review_backfill.ReviewManager") as mock_rm_cls,
            patch("services.scheduled_jobs.review_backfill.TaskManager") as mock_tm_cls,
        ):
            mock_rm = _make_mock_rm(t1_count=3, t5_count=5)
            mock_rm_cls.return_value = mock_rm
            result = await _submit_and_run(job, mock_tm_cls)
        # 无参调用：assert_called_once_with() 验证恰好一次且零参数（强断言形式）
        mock_rm.backfill_t1_returns.assert_called_once_with()
        mock_rm.backfill_horizon_returns.assert_called_once_with()
        assert "T+1 backfilled: 3" in result
        assert "T+5 backfilled: 5" in result

    @pytest.mark.asyncio
    async def test_job_propagates_backfill_error(self):
        job = build_review_backfill_job()
        with (
            patch("services.scheduled_jobs.review_backfill.ReviewManager") as mock_rm_cls,
            patch("services.scheduled_jobs.review_backfill.TaskManager") as mock_tm_cls,
        ):
            mock_rm = MagicMock()
            mock_rm.backfill_t1_returns = AsyncMock(return_value=0)
            mock_rm.backfill_horizon_returns = AsyncMock(side_effect=RuntimeError("boom"))
            mock_rm.expire_stale_pending = AsyncMock(return_value=0)
            mock_rm._benchmark_diag = None
            mock_rm_cls.return_value = mock_rm
            with pytest.raises(RuntimeError, match="boom"):
                await _submit_and_run(job, mock_tm_cls)
        # 关键读失败后不得继续执行后续清理（失败事实必须上抛，不得伪装成功）。
        mock_rm.expire_stale_pending.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_job_propagates_t1_write_failure_instead_of_count(self):
        """DLP-RM-05: T+1 写库失败 → job 上抛，绝不把计划条数呈现为 "T+1 backfilled"。"""
        job = build_review_backfill_job()
        with (
            patch("services.scheduled_jobs.review_backfill.ReviewManager") as mock_rm_cls,
            patch("services.scheduled_jobs.review_backfill.TaskManager") as mock_tm_cls,
        ):
            mock_rm = MagicMock()
            mock_rm.backfill_t1_returns = AsyncMock(
                side_effect=RuntimeError("T+1 backfill failed for 2 of 2 record(s) after per-record fallback")
            )
            mock_rm.backfill_horizon_returns = AsyncMock(return_value=0)
            mock_rm.expire_stale_pending = AsyncMock(return_value=0)
            mock_rm._benchmark_diag = None
            mock_rm_cls.return_value = mock_rm
            with pytest.raises(RuntimeError, match="failed for 2 of 2"):
                await _submit_and_run(job, mock_tm_cls)
        mock_rm.backfill_horizon_returns.assert_not_awaited()
        mock_rm.expire_stale_pending.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_job_stops_after_t1_read_failure(self):
        """TP11-F02: T+1 关键行情读失败后，T+5 回填与过期清扫均不得被 await。"""
        job = build_review_backfill_job()
        with (
            patch("services.scheduled_jobs.review_backfill.ReviewManager") as mock_rm_cls,
            patch("services.scheduled_jobs.review_backfill.TaskManager") as mock_tm_cls,
        ):
            mock_rm = MagicMock()
            mock_rm.backfill_t1_returns = AsyncMock(side_effect=DatabaseQueryError("page read failed"))
            mock_rm.backfill_horizon_returns = AsyncMock(return_value=0)
            mock_rm.expire_stale_pending = AsyncMock(return_value=0)
            mock_rm._benchmark_diag = None
            mock_rm_cls.return_value = mock_rm
            with pytest.raises(DatabaseQueryError, match="page read failed") as exc_info:
                await _submit_and_run(job, mock_tm_cls)
        assert str(exc_info.value) == "page read failed"
        mock_rm.backfill_horizon_returns.assert_not_awaited()
        mock_rm.expire_stale_pending.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_job_result_includes_benchmark_diag(self):
        """RV-04: 基准降级/缺失诊断拼进任务结果（用户可见），不再只有日志 warning。"""
        job = build_review_backfill_job()
        with (
            patch("services.scheduled_jobs.review_backfill.ReviewManager") as mock_rm_cls,
            patch("services.scheduled_jobs.review_backfill.TaskManager") as mock_tm_cls,
        ):
            mock_rm = _make_mock_rm(diag="基准指数 000985.CSI 无数据，已降级使用 000300.SH")
            mock_rm_cls.return_value = mock_rm
            result = await _submit_and_run(job, mock_tm_cls)
        assert "000985.CSI" in result
        assert "000300.SH" in result

    @pytest.mark.asyncio
    async def test_job_result_includes_untradable_count(self):
        """MAJOR-02: 存在 T+1 一字涨停不可成交记录时，结果拼接未计入条数（用户可见）。"""
        job = build_review_backfill_job()
        with (
            patch("services.scheduled_jobs.review_backfill.ReviewManager") as mock_rm_cls,
            patch("services.scheduled_jobs.review_backfill.TaskManager") as mock_tm_cls,
        ):
            mock_rm = _make_mock_rm(untradable_count=5)
            mock_rm_cls.return_value = mock_rm
            result = await _submit_and_run(job, mock_tm_cls)
        assert I18n.get("review_untradable_skipped", count=5) in result

    @pytest.mark.asyncio
    async def test_job_result_omits_diag_when_normal(self):
        """基准正常（diag=None）时结果不含诊断段。"""
        job = build_review_backfill_job()
        with (
            patch("services.scheduled_jobs.review_backfill.ReviewManager") as mock_rm_cls,
            patch("services.scheduled_jobs.review_backfill.TaskManager") as mock_tm_cls,
        ):
            mock_rm = _make_mock_rm(diag=None)
            mock_rm_cls.return_value = mock_rm
            result = await _submit_and_run(job, mock_tm_cls)
        assert "—" not in result

    @pytest.mark.asyncio
    async def test_job_skips_submission_when_auto_update_disabled(self):
        """D08-03: 关闭自动更新时不提交回填任务，也不实例化 ReviewManager（不读陈旧/半成品快照）。"""
        job = build_review_backfill_job()
        svc = _FakeSvc()
        with (
            patch("services.scheduled_jobs.review_backfill.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.review_backfill.ReviewManager") as mock_rm_cls,
            patch("services.scheduled_jobs.review_backfill.TaskManager") as mock_tm_cls,
        ):
            mock_ch.is_auto_update_enabled.return_value = False
            await job(cast("SchedulerService", svc))
        mock_tm_cls.return_value.submit_task.assert_not_called()
        mock_rm_cls.assert_not_called()
        assert svc.noted_tasks == []

    @pytest.mark.asyncio
    async def test_job_submits_into_market_sync_group_when_enabled(self):
        """D08-03: 开启自动更新时提交照旧（unique_key/名称不变），并携带行情同步互斥组。"""
        job = build_review_backfill_job()
        with (
            patch("services.scheduled_jobs.review_backfill.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.review_backfill.ReviewManager") as mock_rm_cls,
            patch("services.scheduled_jobs.review_backfill.TaskManager") as mock_tm_cls,
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            mock_rm_cls.return_value = _make_mock_rm()
            result = await _submit_and_run(job, mock_tm_cls)
        submit_kwargs = mock_tm_cls.return_value.submit_task.call_args.kwargs
        assert submit_kwargs["unique_key"] == "review_backfill"
        assert submit_kwargs["exclusive_group"] == EXCLUSIVE_GROUP_MARKET_SYNC
        assert "T+1 backfilled" in result


class TestJobFailureRecordingWrapper:
    """D08-08: 回填 job 异步执行包装登记失败原因 / 成功清除，取消原样传播。"""

    @pytest.mark.asyncio
    async def test_factory_records_failure_on_exception(self):
        """用例 A：异步执行体抛普通异常 → 经包装登记失败原因。"""
        job = build_review_backfill_job()
        svc = _FakeSvc()
        mock_rm = _make_mock_rm()
        mock_rm.backfill_t1_returns = AsyncMock(side_effect=RuntimeError("db down"))
        mock_tm = MagicMock()
        with (
            patch("services.scheduled_jobs.review_backfill.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.review_backfill.ReviewManager", return_value=mock_rm),
            patch("services.scheduled_jobs.review_backfill.TaskManager", return_value=mock_tm),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            await job(cast("SchedulerService", svc))
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            with pytest.raises(RuntimeError, match="db down"):
                await factory("task-1")

        assert len(svc.failure_records) == 1
        assert svc.failure_records[0][0] == "review_backfill"
        assert "db down" in str(svc.failure_records[0][1])
        assert svc.cleared == []

    @pytest.mark.asyncio
    async def test_factory_clears_failure_on_success(self):
        """用例 B：任务成功 → 清除失败状态。"""
        job = build_review_backfill_job()
        svc = _FakeSvc()
        mock_tm = MagicMock()
        with (
            patch("services.scheduled_jobs.review_backfill.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.review_backfill.ReviewManager", return_value=_make_mock_rm()),
            patch("services.scheduled_jobs.review_backfill.TaskManager", return_value=mock_tm),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            await job(cast("SchedulerService", svc))
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            await factory("task-1")

        assert svc.cleared == ["review_backfill"]
        assert svc.failure_records == []

    @pytest.mark.asyncio
    async def test_factory_propagates_cancelled_error_without_recording(self):
        """用例 C：asyncio.CancelledError 原样传播且不计为失败（R2）。"""
        job = build_review_backfill_job()
        svc = _FakeSvc()
        mock_tm = MagicMock()
        with (
            patch("services.scheduled_jobs.review_backfill.ConfigHandler") as mock_ch,
            patch("services.scheduled_jobs.review_backfill.ReviewManager"),
            patch("services.scheduled_jobs.review_backfill.TaskManager", return_value=mock_tm),
            patch(
                "services.scheduled_jobs.review_backfill._review_backfill_logic",
                new=AsyncMock(side_effect=asyncio.CancelledError()),
            ),
        ):
            mock_ch.is_auto_update_enabled.return_value = True
            await job(cast("SchedulerService", svc))
            factory = mock_tm.submit_task.call_args.kwargs["coroutine_factory"]
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await factory("task-1")

        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert svc.failure_records == []
        assert svc.cleared == []
