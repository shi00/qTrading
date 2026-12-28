"""ScreenerViewModel stream card 管理单元测试 (P1-3)。

测试 VM stream card 生命周期方法 (state-driven, 不依赖 Flet 渲染)。
"""

import asyncio
from collections.abc import Callable
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from services.task_manager import TaskManager, TaskStatus
from ui.agent_decision_arbiter import (
    REFUSAL_OWNER_CONFLICT,
    get_decision_arbiter,
)
from ui.viewmodels import Message
from ui.viewmodels.ai_stream_mixin import (
    _build_ai_failed_banner_message,
    _infer_unsaved_status_key,
)
from ui.viewmodels.screener_view_model import (
    ScreenerViewModel,
    StreamCard,
    _MAX_LOG_CARDS,
)

pytestmark = pytest.mark.unit


# --- Fixtures ---


@pytest.fixture
def vm():
    """ScreenerViewModel with mocked dependencies."""
    with (
        patch("ui.viewmodels.screener_view_model.DataProcessor") as mock_dp_cls,
        patch("ui.viewmodels.screener_view_model.StrategyManager"),
        patch("ui.viewmodels.screener_view_model.ReviewManager"),
    ):
        vm = ScreenerViewModel()
        # B11 懒构造: 构造期 data_processor 为 None, 此处显式注入 mock 实例,
        # 避免 _ensure_processor 触发真实构造 (R16)。测试行为与旧"构造期同步构造"一致。
        vm.data_processor = mock_dp_cls.return_value
        return vm


@pytest.fixture(autouse=True)
def _reset_decision_arbiter():
    """R2-I04: 统一仲裁器为进程内共享状态，测试前后清空（防跨用例许可残留）。"""

    get_decision_arbiter().reset()
    yield
    get_decision_arbiter().reset()


class TestExcludeStToggle:
    """DS-02 P2: set_exclude_st 命令更新 ScreenerState.exclude_st（默认 True 且幂等）。"""

    def test_default_true(self, vm):
        assert vm.state.exclude_st is True

    def test_set_false(self, vm):
        vm.set_exclude_st(False)
        assert vm.state.exclude_st is False

    def test_set_true(self, vm):
        vm.set_exclude_st(False)
        vm.set_exclude_st(True)
        assert vm.state.exclude_st is True

    def test_idempotent_same_value(self, vm):
        before = vm.state
        vm.set_exclude_st(False)
        vm.set_exclude_st(False)
        assert vm.state.exclude_st is False
        assert vm.state is not before  # _set_state 产生新快照


# --- StreamCard dataclass ---


class TestStreamCard:
    """StreamCard frozen dataclass 不可变性。"""

    def test_default_values(self):
        card = StreamCard(name="test")
        assert card.name == "test"
        assert card.reasoning == ""
        assert card.content == ""
        assert card.is_analyzing is False

    def test_frozen(self):
        card = StreamCard(name="test")
        with pytest.raises(AttributeError):
            card.name = "other"  # type: ignore[misc]


# --- start_stream_card ---


class TestStartStreamCard:
    """start_stream_card 创建卡片 + buffer。"""

    def test_creates_streaming_card(self, vm):
        vm.start_stream_card("贵州茅台", is_analyzing=False)
        assert len(vm.state.stream_cards) == 1
        card = vm.state.stream_cards[0]
        assert card.name == "贵州茅台"
        assert card.is_analyzing is False
        assert "贵州茅台" in vm._stream_buffers

    def test_creates_analyzing_card(self, vm):
        vm.start_stream_card("贵州茅台", is_analyzing=True)
        card = vm.state.stream_cards[0]
        assert card.is_analyzing is True

    def test_max_cards_truncation(self, vm):
        for i in range(_MAX_LOG_CARDS + 5):
            vm.start_stream_card(f"stock_{i}")
        assert len(vm.state.stream_cards) == _MAX_LOG_CARDS
        # 保留最后 _MAX_LOG_CARDS 张
        assert vm.state.stream_cards[0].name == "stock_5"
        assert vm.state.stream_cards[-1].name == f"stock_{_MAX_LOG_CARDS + 4}"


# --- append_stream_chunk + throttle ---


class TestAppendStreamChunk:
    """append_stream_chunk 累积 chunk + 节流 flush。"""

    def test_first_chunk_flushes_immediately(self, vm):
        vm.start_stream_card("test")
        vm.append_stream_chunk("test", "hello", is_reasoning=False)
        card = vm.state.stream_cards[0]
        assert card.content == "hello"

    def test_reasoning_chunk_accumulates(self, vm):
        vm.start_stream_card("test")
        vm.append_stream_chunk("test", "thinking...", is_reasoning=True)
        card = vm.state.stream_cards[0]
        assert card.reasoning == "thinking..."

    def test_throttled_chunks_pending(self, vm):
        """快速连续 chunk: 第一个 flush, 后续 pending。"""
        vm.start_stream_card("test")
        vm.append_stream_chunk("test", "a", is_reasoning=False)
        # 立即发送第二个 chunk (within throttle interval)
        vm.append_stream_chunk("test", "b", is_reasoning=False)
        # buffer 中已累积 "ab", 但 state 可能只 flush 了 "a"
        buf = vm._stream_buffers["test"]
        assert buf["content"] == "ab"
        assert buf["pending"] is True

    def test_nonexistent_card_ignored(self, vm):
        """不存在的卡片名忽略 chunk。"""
        vm.append_stream_chunk("nonexistent", "data", is_reasoning=False)
        assert len(vm.state.stream_cards) == 0


# --- finalize_stream_card ---


class TestFinalizeStreamCard:
    """finalize_stream_card 强制 flush pending。"""

    def test_flushes_pending(self, vm):
        vm.start_stream_card("test")
        vm.append_stream_chunk("test", "a", is_reasoning=False)
        vm.append_stream_chunk("test", "b", is_reasoning=False)  # pending
        vm.finalize_stream_card("test")
        card = vm.state.stream_cards[0]
        assert card.content == "ab"
        buf = vm._stream_buffers["test"]
        assert buf["pending"] is False

    def test_no_pending_noop(self, vm):
        vm.start_stream_card("test")
        # 无 chunk, 无 pending, finalize 不报错
        vm.finalize_stream_card("test")

    def test_finalize_clears_is_analyzing(self, vm):
        """finalize 后卡片 is_analyzing=False (流式内容已就绪)。"""
        vm.start_stream_card("test", is_analyzing=True)
        assert vm.state.stream_cards[0].is_analyzing is True
        vm.append_stream_chunk("test", "data", is_reasoning=False)
        vm.append_stream_chunk("test", "more", is_reasoning=False)  # pending
        vm.finalize_stream_card("test")
        assert vm.state.stream_cards[0].is_analyzing is False


# --- clear_stream_cards ---


class TestClearStreamCards:
    """clear_stream_cards 清空卡片 + buffer。"""

    def test_clears_cards_and_buffers(self, vm):
        vm.start_stream_card("a")
        vm.start_stream_card("b")
        assert len(vm.state.stream_cards) == 2
        assert len(vm._stream_buffers) == 2
        vm.clear_stream_cards()
        assert vm.state.stream_cards == ()
        assert len(vm._stream_buffers) == 0

    def test_clear_empty_noop(self, vm):
        vm.clear_stream_cards()
        assert vm.state.stream_cards == ()

    def test_clear_resets_truncated_flag(self, vm):
        """Task 8.4: clear_stream_cards 重置 stream_cards_truncated."""
        # 先触发截断
        for i in range(_MAX_LOG_CARDS + 1):
            vm.start_stream_card(f"stock_{i}")
        assert vm.state.stream_cards_truncated is True
        vm.clear_stream_cards()
        assert vm.state.stream_cards_truncated is False


# --- Task 8.4: stream_cards_truncated flag ---


class TestStreamCardsTruncated:
    """Task 8.4: 截断提示 flag 在超出 _MAX_LOG_CARDS 时置 True."""

    def test_truncated_false_when_below_max(self, vm):
        """未超出 _MAX_LOG_CARDS 时 truncated=False."""
        for i in range(_MAX_LOG_CARDS):
            vm.start_stream_card(f"stock_{i}")
        assert vm.state.stream_cards_truncated is False

    def test_truncated_true_when_exceeds_max(self, vm):
        """超出 _MAX_LOG_CARDS 时 truncated=True."""
        for i in range(_MAX_LOG_CARDS + 1):
            vm.start_stream_card(f"stock_{i}")
        assert vm.state.stream_cards_truncated is True

    def test_truncated_stays_true_after_more_cards(self, vm):
        """一旦截断, 继续添加卡片 truncated 保持 True."""
        for i in range(_MAX_LOG_CARDS + 5):
            vm.start_stream_card(f"stock_{i}")
        assert vm.state.stream_cards_truncated is True


# --- Adapter methods ---


class TestAdapters:
    """_on_stream_start_adapter / _on_card_start_adapter 适配 strategy 契约。"""

    def test_stream_start_adapter_returns_callable_with_final_flush(self, vm):
        on_chunk = vm._on_stream_start_adapter("test")
        assert callable(on_chunk)
        assert hasattr(on_chunk, "final_flush")
        assert len(vm.state.stream_cards) == 1
        assert vm.state.stream_cards[0].is_analyzing is False

    def test_stream_start_adapter_chunk_flow(self, vm):
        on_chunk = vm._on_stream_start_adapter("test")
        on_chunk("hello", is_reasoning=False)
        on_chunk(" world", is_reasoning=False)
        on_chunk.final_flush()
        card = vm.state.stream_cards[0]
        assert card.content == "hello world"

    def test_card_start_adapter_creates_analyzing_card(self, vm):
        vm._on_card_start_adapter("test")
        assert len(vm.state.stream_cards) == 1
        assert vm.state.stream_cards[0].is_analyzing is True


# --- Non-streaming concurrency placeholder (Task 3.1: AI 并发占位卡假死修复) ---


class TestNonStreamingConcurrencyPlaceholder:
    """Task 3.1: 非流式并发模式 (concurrency>1) 下占位卡状态闭环.

    复现路径: ai_mixin 在 concurrency>1 时调 ``on_card_start`` (VM:_on_card_start_adapter)
    创建 ``is_analyzing=True`` 占位卡; 单股分析完成后调 ``on_result`` (VM:_on_ai_result_stream)
    传入最终结果。修复前 _on_ai_result_stream 仅更新 logs/_ai_buffer, 占位卡永远停留在
    ``is_analyzing=True`` (假死)。修复后应命中占位卡并写入最终 reasoning/content.
    """

    def test_placeholder_card_finalized_on_result_stream(self, vm):
        """concurrency>1 路径: 结果到达后占位卡 is_analyzing=False 且含最终内容."""
        # 1. 模拟 ai_mixin 在 concurrency>1 时调 on_card_start 创建占位卡
        vm._on_card_start_adapter("贵州茅台")
        card = vm.state.stream_cards[0]
        assert card.is_analyzing is True
        assert card.reasoning == ""
        assert card.content == ""

        # 2. 模拟 ai_mixin 调 on_result 传入最终结果 (row_data 字段对齐 _build_result_row)
        vm._on_ai_result_stream(
            {
                "name": "贵州茅台",
                "ai_score": 75.0,
                "thinking": "技术面多头排列，量能放大",
                "ai_reason": "最终分析：建议关注",
            }
        )

        # 3. 断言占位卡已终结 (is_analyzing=False) 且写入最终 reasoning/content
        card = vm.state.stream_cards[0]
        assert card.is_analyzing is False, "占位卡未终结 (假死)"
        assert card.reasoning == "技术面多头排列，量能放大"
        assert card.content == "最终分析：建议关注"

    def test_placeholder_card_unknown_name_does_not_crash(self, vm):
        """结果 name 不匹配任何占位卡时不应崩溃 (边界)."""
        vm._on_card_start_adapter("贵州茅台")
        vm._on_ai_result_stream(
            {
                "name": "其他股票",
                "ai_score": 60.0,
                "thinking": "思考",
                "ai_reason": "分析",
            }
        )
        # 不匹配的占位卡不应被误更新
        card = vm.state.stream_cards[0]
        assert card.is_analyzing is True
        assert card.reasoning == ""

    def test_streaming_card_not_overwritten_by_result_stream(self, vm):
        """流式卡 (concurrency=1, is_analyzing=False) 不应被 _on_ai_result_stream 覆盖.

        流式卡的内容由 chunk 流式写入 + finalize_stream_card 终结; _on_ai_result_stream
        仅用于并发模式的占位卡终结, 不应破坏流式路径行为 (任务要求: 不破坏流式路径).
        """
        # 1. 模拟 concurrency=1 流式路径: on_stream_start 创建流式卡 (is_analyzing=False)
        on_chunk = vm._on_stream_start_adapter("贵州茅台")
        on_chunk("流式内容已写入", is_reasoning=False)
        on_chunk.final_flush()
        original_content = vm.state.stream_cards[0].content
        assert original_content == "流式内容已写入"

        # 2. 调 _on_ai_result_stream (流式路径也会被调用, 但不应覆盖流式卡内容)
        vm._on_ai_result_stream(
            {
                "name": "贵州茅台",
                "ai_score": 75.0,
                "thinking": "思考",
                "ai_reason": "最终分析",
            }
        )

        # 3. 流式卡内容不被覆盖 (流式路径行为不变)
        card = vm.state.stream_cards[0]
        assert card.is_analyzing is False
        assert card.content == original_content


# --- cancel_strategy (Task 3.2: 本页取消) ---


class TestCancelStrategy:
    """Task 3.2: cancel_strategy 命令 + _active_task_id 生命周期."""

    def test_active_task_id_initial_none(self, vm):
        """VM 初始化时 _active_task_id 为 None (无可取消任务)."""
        assert vm._active_task_id is None

    def test_cancel_strategy_noop_when_no_active_task(self, vm):
        """_active_task_id 为 None 时 cancel_strategy 不调用 TaskManager.cancel_task."""
        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm_cls:
            vm.cancel_strategy()
            mock_tm_cls.assert_not_called()

    def test_cancel_strategy_calls_cancel_task_with_correct_id(self, vm):
        """_active_task_id 不为 None 时 cancel_strategy 调用 TaskManager.cancel_task(id)."""
        vm._active_task_id = "task-abc-123"
        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm_cls:
            vm.cancel_strategy()
            mock_tm_cls.assert_called_once_with()
            mock_tm_cls.return_value.cancel_task.assert_called_once_with("task-abc-123")

    def test_cancel_strategy_idempotent_after_clear(self, vm):
        """cancel_strategy 后 _active_task_id 仍保留 (避免重复 cancel 已结束任务需手动清空)."""
        vm._active_task_id = "task-xyz"
        with patch("ui.viewmodels.ai_stream_mixin.TaskManager"):
            vm.cancel_strategy()
        # _active_task_id 不在 cancel_strategy 中清空 (由 _execute_screening finally 清空)
        # 防止 cancel_strategy 假设取消成功后清空, 实际取消异步完成
        assert vm._active_task_id == "task-xyz"


# --- F02: 重复选股提交与单一取消句柄所有权 ---


def _configure_strategy(vm) -> MagicMock:
    """为 vm 注入可用的 mock 策略 (run_strategy 前置判定通过)."""
    strat = MagicMock()
    strat.name_key = "strategy_test_name"
    vm.strategy_mgr.get_strategy = MagicMock(return_value=strat)
    return strat


def _terminal_task(task_id: str, status_name: str) -> MagicMock:
    """构造 TaskManager 快照中的终态任务替身."""
    task = MagicMock()
    task.id = task_id
    task.task_type = Message("task_type_ai_screening")
    task.status.name = status_name
    return task


class TestRunOwnership:
    """F02: 命令级入口去重/占用 + id-scoped 释放 + 终态订阅兜底释放。"""

    @pytest.mark.asyncio
    async def test_second_run_command_rejected_single_submission(self, vm):
        """同一 VM 连续调用两次命令，只提交一次，且首次提交后仍占用。"""
        _configure_strategy(vm)
        submit = MagicMock(return_value="task-1")
        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.submit_task = submit
            await vm.run_strategy("k", save_results=False)
            assert vm._active_task_id == "task-1"
            assert vm.state.loading is True

            await vm.run_strategy("k", save_results=False)

        assert submit.call_count == 1
        assert vm._active_task_id == "task-1"
        assert vm.state.loading is True
        assert vm.state.status_message.key == "screener_already_running"

    @pytest.mark.asyncio
    async def test_rejected_run_does_not_clear_results_or_stream(self, vm):
        """已有运行占用时，重复命令不得清空进度/结果/流卡片，也不提交新任务。"""
        _configure_strategy(vm)
        vm._full_results = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["X"]})
        vm.start_stream_card("card-a", is_analyzing=True)
        vm._active_task_id = "existing-run"  # 模拟已有运行占用
        cards_before = vm.state.stream_cards
        rows_before = vm.state.current_page_rows

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            await vm.run_strategy("k", save_results=False)
            mock_tm.return_value.submit_task.assert_not_called()

        assert vm.state.stream_cards == cards_before
        assert vm.state.current_page_rows == rows_before
        assert vm.state.status_message.key == "screener_already_running"

    @pytest.mark.asyncio
    async def test_unrelated_loading_does_not_block_run(self, vm):
        """无关加载（排序/历史加载亦用 state.loading）不得误拒正常运行命令。"""
        _configure_strategy(vm)
        vm._update_pagination(loading=True)  # 非运行路径的 loading

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.submit_task = MagicMock(return_value="t1")
            await vm.run_strategy("k", save_results=False)
            call_kwargs = mock_tm.return_value.submit_task.call_args.kwargs
            assert call_kwargs["unique_key"] == vm._run_unique_key
            assert callable(call_kwargs["coroutine_factory"])

        assert vm._active_task_id == "t1"

    @pytest.mark.asyncio
    async def test_submit_returns_none_releases_occupancy(self, vm):
        """submit 返回 None 时必须释放入口占用，避免永久 loading。"""
        _configure_strategy(vm)
        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.submit_task = MagicMock(return_value=None)
            await vm.run_strategy("k", save_results=False)

        assert vm._active_task_id is None
        assert vm.state.loading is False
        assert vm.state.status_message.key == "screener_task_rejected"

    @pytest.mark.asyncio
    async def test_submit_exception_releases_occupancy_and_propagates(self, vm):
        """submit 抛异常时必须释放占用并向上传播 (不吞没)。"""
        _configure_strategy(vm)
        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.submit_task = MagicMock(side_effect=RuntimeError("boom"))
            with pytest.raises(RuntimeError, match="boom"):
                await vm.run_strategy("k", save_results=False)

        assert vm._active_task_id is None
        assert vm.state.loading is False
        assert vm.state.status_message.key == "screener_exec_error"

    @pytest.mark.asyncio
    async def test_submit_passes_instance_scoped_unique_key(self, vm):
        """提交必带实例粒度 unique_key (第二保障去重)。"""
        _configure_strategy(vm)
        captured: dict = {}

        def _submit(name, task_type, coroutine_factory, cancellable=False, unique_key=None, **kwargs):
            captured["key"] = unique_key
            return "t1"

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.submit_task = _submit
            await vm.run_strategy("k", save_results=False)

        assert captured["key"] == vm._run_unique_key
        assert captured["key"].startswith("screener_run:")

    def test_run_unique_key_distinct_per_instance(self):
        """不同 VM 实例的 unique_key 必须不同 (不跨实例误合并)。"""
        with (
            patch("ui.viewmodels.screener_view_model.DataProcessor"),
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
        ):
            a = ScreenerViewModel()
            b = ScreenerViewModel()
        assert a._run_unique_key != b._run_unique_key

    def test_release_run_ignores_stale_task_id(self, vm):
        """旧任务的 finally 不得清空已被新任务占用的句柄与提交标记（id-scoped）。"""
        vm._active_task_id = "new-task"
        vm._strategy_submitted = True

        vm._release_run("old-task")
        assert vm._active_task_id == "new-task"
        assert vm._strategy_submitted is True

        vm._release_run("new-task")
        assert vm._active_task_id is None
        assert vm._strategy_submitted is False

    def test_terminal_notify_releases_when_coroutine_never_ran(self, vm):
        """协程体未执行 (排队期取消) 时，终态订阅兜底释放占用。"""
        vm._active_task_id = "t1"
        # VMS-F03: 运行入口先获取 loading owner；终态兜底仅释放仍属于本运行的 loading。
        vm._run_loading_owner = vm._begin_loading_operation()
        vm._set_state(loading=True)

        vm._on_tasks_updated([_terminal_task("t1", "CANCELLED")])

        assert vm._active_task_id is None
        assert vm.state.loading is False
        assert vm.state.status_message.key == "screener_cancelled"

    @pytest.mark.asyncio
    async def test_run_entry_acquires_loading_owner(self, vm):
        """VMS-F03: 运行入口显式获取 loading owner，并与共享 _loading_owner 一致。"""
        _configure_strategy(vm)
        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.submit_task = MagicMock(return_value="t1")
            await vm.run_strategy("k", save_results=False)

        assert vm._run_loading_owner is not None
        assert vm._loading_owner is vm._run_loading_owner
        assert vm.state.loading is True

    def test_terminal_notify_keeps_newer_operation_loading(self, vm):
        """VMS-F03: 旧运行终态兜底不得清排序/历史等后发操作接管的 loading。"""
        vm._active_task_id = "t1"
        vm._run_loading_owner = vm._begin_loading_operation()
        vm._set_state(loading=True)

        newer_owner = vm._begin_loading_operation()
        vm._set_state(loading=True)

        vm._on_tasks_updated([_terminal_task("t1", "CANCELLED")])

        assert vm._active_task_id is None
        assert vm._run_loading_owner is None
        assert vm._loading_owner is newer_owner
        assert vm.state.loading is True
        assert vm.state.status_message.key == "screener_cancelled"

    @pytest.mark.asyncio
    async def test_run_completion_does_not_clear_newer_history_loading(self, vm):
        """VMS-F03: 运行成功结束仅在仍持有 loading 时复位；B 历史加载接管后保持 True。"""
        import datetime as dt
        from unittest.mock import AsyncMock

        from services.task_manager import TaskManager

        run_entered = asyncio.Event()
        release_run = asyncio.Event()

        async def _slow_context(*args, **kwargs):
            run_entered.set()
            await release_run.wait()
            return {
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": dt.date(2026, 7, 29),
            }

        vm.strategy_mgr.get_strategy.return_value = _StubStrategy(pd.DataFrame({"ts_code": ["000001.SZ"]}))
        vm.data_processor.get_strategy_data = AsyncMock(side_effect=_slow_context)
        vm.review_mgr.save_results = AsyncMock(return_value=0)

        fut_b = asyncio.get_running_loop().create_future()
        df_b = pd.DataFrame({"ts_code": ["B.SZ"], "name": ["B"]})
        holder, _sync_submit = _build_sync_submit_task_holder()

        with (
            patch.object(TaskManager, "submit_task", side_effect=_sync_submit),
            patch.object(TaskManager, "update_progress"),
            patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM,
        ):
            cm = MagicMock()
            cm.screener_dao.get_history_records = MagicMock(return_value=fut_b)
            MockCM.return_value = cm

            await vm.run_strategy("test_strategy", save_results=False)
            await run_entered.wait()

            history_task = asyncio.create_task(
                vm.load_history_data("2026-05-16", run_id="runidBBB"),
            )
            await asyncio.sleep(0)
            assert vm.state.loading is True

            release_run.set()
            assert holder.task is not None
            await holder.task

            assert vm.state.loading is True
            assert vm._run_loading_owner is None

            fut_b.set_result(df_b)
            await history_task

        # 运行结果已推进数据集修订号 → B 按数据归属丢弃，但仍只复位自身 loading。
        assert vm.state.loading is False
        assert vm._full_results is not df_b
        assert list(vm._full_results["ts_code"]) == ["000001.SZ"]

    def test_terminal_notify_ignores_missing_id(self, vm):
        """快照中无该 ID 且 TaskManager 仍持有 unique_key 占位（尚未 enqueue）时不得误释放。"""
        vm._active_task_id = "t1"
        vm._strategy_submitted = True
        vm._update_pagination(loading=True, is_screening=True)
        vm._run_loading_owner = vm._begin_loading_operation()

        with patch.object(vm._tm, "is_unique_key_active", return_value=True) as mock_probe:
            vm._on_tasks_updated([_terminal_task("t2", "COMPLETED")])

        mock_probe.assert_called_once_with(vm._run_unique_key)
        assert vm._active_task_id == "t1"
        assert vm.state.loading is True
        assert vm.state.is_screening is True

    def test_cleared_task_releases_run_when_unique_key_gone(self, vm):
        """D09-06: 快照无该 ID 且占位已释放（取消 + clear_finished 双清）→ 兜底释放运行。"""
        vm._active_task_id = "t1"
        vm._strategy_submitted = True
        vm._run_loading_owner = vm._begin_loading_operation()
        vm._set_state(loading=True, is_screening=True)

        with patch.object(vm._tm, "is_unique_key_active", return_value=False):
            vm._on_tasks_updated([])

        assert vm._active_task_id is None
        assert vm._strategy_submitted is False
        assert vm.state.loading is False
        assert vm.state.is_screening is False
        assert vm.state.status_message.key == "screener_cancelled"

    @pytest.mark.asyncio
    async def test_resubscribe_after_cancel_and_clear_finished_releases_run(self, vm):
        """D09-06: 提交 → 退订 → 取消并 clear_finished → 重订阅，运行占用必须释放且可再运行。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        _configure_strategy(vm)
        vm.subscribe_task_manager()

        sem = asyncio.Semaphore(1)
        await sem.acquire()  # 占满信号量 → 任务停留 QUEUED，协程体不执行
        try:
            with patch.object(mgr, "_get_semaphore", return_value=sem):
                await vm.run_strategy("k", save_results=False)
                task_id = vm._active_task_id
                assert task_id is not None
                assert vm.state.is_screening is True

                # 切页退订（错过取消/清理的订阅通知）
                vm.unsubscribe_task_manager()
                vm.cancel_strategy()
                for _ in range(50):
                    await asyncio.sleep(0.01)
                    if mgr.get_task(task_id) is None or mgr.get_task(task_id).status == TaskStatus.CANCELLED:
                        break
                # 「清理已完成」把任务从 _tasks/_history 双清（不触达已退订的订阅者）
                with patch.object(mgr, "_schedule_coro", side_effect=lambda coro, *a, **kw: coro.close()):
                    mgr._clear_finished_impl()
                assert mgr.get_task(task_id) is None

                # 切回选股页重订阅：首次推送快照中已无该 ID
                vm.subscribe_task_manager()

                assert vm._active_task_id is None
                assert vm._strategy_submitted is False
                assert vm.state.loading is False
                assert vm.state.is_screening is False

                # 可再次提交运行（无永久卡死）
                await vm.run_strategy("k", save_results=False)
                assert vm._active_task_id is not None
                assert vm.state.is_screening is True
                vm.cancel_strategy()
                for _ in range(50):
                    await asyncio.sleep(0.01)
                    if vm._active_task_id is None:
                        break
        finally:
            sem.release()
            vm.unsubscribe_task_manager()

    def test_terminal_notify_resets_is_screening_when_loading_taken_over(self, vm):
        """D3-11/D09-06: 排序释放 loading 后运行终态仍须复位 is_screening（不得永挂运行态）。"""
        vm._active_task_id = "t1"
        vm._run_loading_owner = vm._begin_loading_operation()
        vm._set_state(loading=True, is_screening=True)
        # 排序操作接管并结束 loading，运行仍在进行（loading=False + is_screening=True）
        vm._set_state(**vm._release_loading_operation(vm._loading_owner))

        vm._on_tasks_updated([_terminal_task("t1", "COMPLETED")])

        assert vm._active_task_id is None
        assert vm.state.loading is False
        assert vm.state.is_screening is False

    def test_terminal_notify_retains_when_running(self, vm):
        """非终态 (RUNNING) 时保留句柄。"""
        vm._active_task_id = "t1"
        vm._on_tasks_updated([_terminal_task("t1", "RUNNING")])
        assert vm._active_task_id == "t1"

    @pytest.mark.asyncio
    async def test_resubmit_allowed_after_terminal(self, vm):
        """终态释放后可再次提交 (无永久锁死)。"""
        _configure_strategy(vm)
        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.submit_task = MagicMock(return_value="t1")
            await vm.run_strategy("k", save_results=False)
            assert vm._active_task_id == "t1"

            vm._on_tasks_updated([_terminal_task("t1", "COMPLETED")])
            assert vm._active_task_id is None

            mock_tm.return_value.submit_task = MagicMock(return_value="t2")
            await vm.run_strategy("k", save_results=False)

        assert vm._active_task_id == "t2"

    @pytest.mark.asyncio
    async def test_real_task_manager_cancel_before_coroutine_body_releases(self, vm):
        """真实 TaskManager: submit 返回 ID 后立刻取消 (协程体未执行)，占用被终态释放。"""
        mgr = TaskManager()
        mgr._loop = asyncio.get_running_loop()
        _configure_strategy(vm)
        vm.subscribe_task_manager()

        sem = asyncio.Semaphore(1)
        await sem.acquire()  # 占满信号量 → 任务停留 QUEUED，协程体不执行
        try:
            with patch.object(mgr, "_get_semaphore", return_value=sem):
                await vm.run_strategy("k", save_results=False)
                task_id = vm._active_task_id
                assert task_id is not None
                assert vm.state.loading is True

                # submit 返回 ID 后立刻取消
                vm.cancel_strategy()
                for _ in range(50):
                    await asyncio.sleep(0.01)
                    if vm._active_task_id is None:
                        break

            cancelled_task = mgr.get_task(task_id)
            assert cancelled_task is not None
            assert cancelled_task.status == TaskStatus.CANCELLED
            assert vm._active_task_id is None
            assert vm.state.loading is False
        finally:
            sem.release()
            vm.unsubscribe_task_manager()


# --- Task 3.3: save_results 失败分态 ---


class TestSaveResultsFailState:
    """Task 3.3: save_results 失败不再落入 screener_exec_error.

    失败时:
    - 结果集 (_full_results) 保留照常上屏
    - 状态栏提示 screener_done_unsaved (含 reason)
    - status_color 为 warning (非 error)
    """

    @pytest.fixture
    def vm_with_strategy(self, vm):
        """配置 vm + mock 策略 + 测试 context + save_results 抛异常."""
        import datetime as dt
        import pandas as pd
        from unittest.mock import AsyncMock

        # Mock 策略对象
        strategy = type("MockStrategy", (), {})()
        strategy.name_key = "strategy_test"
        strategy.filter = lambda ctx: pd.DataFrame(
            {"ts_code": ["000001.SZ", "000002.SZ"], "name": ["平安银行", "万科A"]},
        )
        vm.strategy_mgr.get_strategy.return_value = strategy

        # Mock data_processor.get_strategy_data 为 AsyncMock (await 返回 dict)
        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": dt.date(2026, 7, 29),
            },
        )

        # Mock save_results 抛 RuntimeError
        vm.review_mgr.save_results = AsyncMock(side_effect=RuntimeError("DB connection lost"))
        return vm

    @pytest.mark.asyncio
    async def test_save_results_fail_shows_unsaved_status(self, vm_with_strategy):
        """save_results raise 时状态为 screener_done_unsaved."""
        from services.task_manager import TaskManager

        holder, _sync_submit = _build_sync_submit_task_holder()
        with (
            patch.object(TaskManager, "submit_task", side_effect=_sync_submit),
            patch.object(TaskManager, "update_progress"),
        ):
            await vm_with_strategy.run_strategy("test_strategy")
            # 显式 await _execute_screening 完成
            assert holder.task is not None
            await holder.task

        state = vm_with_strategy.state
        assert state.status_message is not None
        assert state.status_message.key == "screener_done_unsaved"
        assert state.status_color == "warning"
        # reason 透传到 i18n params
        assert "DB connection lost" in state.status_message.params.get("reason", "")

    @pytest.mark.asyncio
    async def test_save_results_fail_retains_full_results(self, vm_with_strategy):
        """save_results 失败后 _full_results 保留 (照常上屏)."""
        from services.task_manager import TaskManager

        holder, _sync_submit = _build_sync_submit_task_holder()
        with (
            patch.object(TaskManager, "submit_task", side_effect=_sync_submit),
            patch.object(TaskManager, "update_progress"),
        ):
            await vm_with_strategy.run_strategy("test_strategy")
            assert holder.task is not None
            await holder.task

        # 结果集保留, 含 2 行测试数据
        assert vm_with_strategy._full_results is not None
        assert len(vm_with_strategy._full_results) == 2
        assert "ts_code" in vm_with_strategy._full_results.columns

    @pytest.mark.asyncio
    async def test_save_results_success_shows_saved_status(self, vm):
        """正常路径: save_results 成功时状态仍为 screener_done_saved (回归测试)."""
        import datetime as dt
        import pandas as pd
        from unittest.mock import AsyncMock

        from services.task_manager import TaskManager

        strategy = type("MockStrategy", (), {})()
        strategy.name_key = "strategy_test"
        strategy.filter = lambda ctx: pd.DataFrame({"ts_code": ["000001.SZ"]})
        vm.strategy_mgr.get_strategy.return_value = strategy
        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": dt.date(2026, 7, 29),
            },
        )
        # save_results 成功
        vm.review_mgr.save_results = AsyncMock(return_value=None)

        holder, _sync_submit = _build_sync_submit_task_holder()
        with (
            patch.object(TaskManager, "submit_task", side_effect=_sync_submit),
            patch.object(TaskManager, "update_progress"),
        ):
            await vm.run_strategy("test_strategy")
            assert holder.task is not None
            await holder.task

        state = vm.state
        assert state.status_message is not None
        assert state.status_message.key == "screener_done_saved"
        assert state.status_color == "success"


# --- CRITICAL-03: save_results 返回值消费与「未保存」归因 ---


class _TaskHolder:
    """承载 ``submit_task`` 同步调度出的 task，供测试显式 await（避免协程未等待告警）。"""

    task: asyncio.Task | None = None


def _build_sync_submit_task_holder() -> tuple[_TaskHolder, Callable[..., str]]:
    """``submit_task`` 同步调度 coro_factory，并经 holder 暴露 task 供后续 await。"""
    holder = _TaskHolder()

    def _sync_submit_task(*args, **kwargs):
        coro_factory = kwargs["coroutine_factory"]
        holder.task = asyncio.ensure_future(coro_factory(task_id="test-task-id"))
        return "test-task-id"

    return holder, _sync_submit_task


class _StubStrategy:
    """满足 ``_execute_screening`` 契约的最小策略桩（固定返回给定结果表）。"""

    def __init__(self, result_df: pd.DataFrame) -> None:
        self.name_key = "strategy_test"
        self.filter: Callable[[dict], pd.DataFrame] = lambda _ctx: result_df


async def _run_strategy_with_result(
    vm,
    *,
    result_df: pd.DataFrame,
    save_return: int = 0,
    save_results: bool = True,
) -> None:
    """驱动 ``run_strategy`` 走完 ``_execute_screening``（mock 策略 / TaskManager / save_results）。

    仅用于断言 ``state``；不返回任务结果。
    """
    import datetime as dt
    from unittest.mock import AsyncMock

    from services.task_manager import TaskManager

    vm.strategy_mgr.get_strategy.return_value = _StubStrategy(result_df)
    vm.data_processor.get_strategy_data = AsyncMock(
        return_value={
            "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
            "trade_date": dt.date(2026, 7, 29),
        },
    )
    vm.review_mgr.save_results = AsyncMock(return_value=save_return)

    holder, _sync_submit = _build_sync_submit_task_holder()
    with (
        patch.object(TaskManager, "submit_task", side_effect=_sync_submit),
        patch.object(TaskManager, "update_progress"),
    ):
        await vm.run_strategy("test_strategy", save_results=save_results)
        assert holder.task is not None
        await holder.task


class TestInferUnsavedStatusKey:
    """CRITICAL-03: ``_infer_unsaved_status_key`` 判据分支全覆盖（R19）。"""

    def test_missing_ts_code_column_returns_generic(self):
        df = pd.DataFrame({"ai_status": ["budget_exceeded"]})
        assert _infer_unsaved_status_key(df) == "screener_done_not_saved"

    def test_all_falsy_ts_code_returns_generic(self):
        """ts_code 全为 ``""`` / ``None`` / ``NaN``（无有效代码）时不得归因到 AI。"""
        df = pd.DataFrame({"ts_code": ["", None, float("nan")], "ai_status": ["failed"] * 3})
        assert _infer_unsaved_status_key(df) == "screener_done_not_saved"

    def test_nan_ts_code_does_not_mask_truthy_ts_code(self):
        """混入 ``NaN`` 时真值判定仍须识别出有效 ts_code（不得误用 ``astype(bool)``）。"""
        df = pd.DataFrame(
            {"ts_code": ["", None, float("nan"), "000001.SZ"], "ai_status": ["failed"] * 4},
        )
        assert _infer_unsaved_status_key(df) == "screener_done_not_saved_failed"

    def test_missing_ai_status_column_returns_generic(self):
        df = pd.DataFrame({"ts_code": ["000001.SZ"]})
        assert _infer_unsaved_status_key(df) == "screener_done_not_saved"

    def test_ai_status_with_missing_value_returns_generic(self):
        df = pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"], "ai_status": ["budget_exceeded", None]})
        assert _infer_unsaved_status_key(df) == "screener_done_not_saved"

    def test_budget_exceeded_returns_budget_key(self):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["budget_exceeded"]})
        assert _infer_unsaved_status_key(df) == "screener_done_not_saved_budget"

    def test_policy_not_acknowledged_returns_policy_key(self):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["policy_not_acknowledged"]})
        assert _infer_unsaved_status_key(df) == "screener_done_not_saved_policy"

    def test_failed_returns_failed_key(self):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["failed"]})
        assert _infer_unsaved_status_key(df) == "screener_done_not_saved_failed"

    def test_rejected_returns_none(self):
        """MINOR-03 后 rejected 行照常落库；全 rejected 且 ``saved == 0`` 在正常链路不会并存，返回 ``None`` 属防御性兜底，不得告警。"""
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["rejected"]})
        assert _infer_unsaved_status_key(df) is None

    def test_mixed_statuses_return_generic(self):
        df = pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"], "ai_status": ["rejected", "failed"]})
        assert _infer_unsaved_status_key(df) == "screener_done_not_saved"

    def test_budget_unpriced_prompt_returns_generic(self):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["budget_unpriced_prompt"]})
        assert _infer_unsaved_status_key(df) == "screener_done_not_saved"

    def test_analyzed_returns_generic(self):
        """analyzed 行本应落库；落 0 条说明原因不在 ai_status，须用通用 key。"""
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["analyzed"]})
        assert _infer_unsaved_status_key(df) == "screener_done_not_saved"

    def test_none_and_empty_return_generic(self):
        assert _infer_unsaved_status_key(None) == "screener_done_not_saved"
        assert _infer_unsaved_status_key(pd.DataFrame()) == "screener_done_not_saved"


class TestSaveResultsZeroStatus:
    """CRITICAL-03: save_results 落库 0 条时不得谎报「已保存」（D4-C1）。"""

    @pytest.mark.asyncio
    async def test_budget_exceeded_warns_and_not_saved_key(self, vm):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["budget_exceeded"]})
        await _run_strategy_with_result(vm, result_df=df, save_return=0)

        state = vm.state
        assert state.status_message is not None
        assert state.status_message.key == "screener_done_not_saved_budget"
        assert state.status_message.key != "screener_done_saved"
        assert state.status_color == "warning"

    @pytest.mark.asyncio
    async def test_policy_not_acknowledged_warns(self, vm):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["policy_not_acknowledged"]})
        await _run_strategy_with_result(vm, result_df=df, save_return=0)

        state = vm.state
        assert state.status_message is not None
        assert state.status_message.key == "screener_done_not_saved_policy"
        assert state.status_color == "warning"

    @pytest.mark.asyncio
    async def test_failed_warns(self, vm):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["failed"]})
        await _run_strategy_with_result(vm, result_df=df, save_return=0)

        state = vm.state
        assert state.status_message is not None
        assert state.status_message.key == "screener_done_not_saved_failed"
        assert state.status_color == "warning"

    @pytest.mark.asyncio
    async def test_rejected_uses_neutral_message_without_warning(self, vm):
        """全 reject 命中「落库 0 条」分支属防御性兜底（MINOR-03 后 rejected 行照常落库）：中立文案 + success，不告警。"""
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_status": ["rejected"]})
        await _run_strategy_with_result(vm, result_df=df, save_return=0)

        state = vm.state
        assert state.status_message is not None
        assert state.status_message.key == "screener_done"
        assert state.status_color == "success"

    @pytest.mark.asyncio
    async def test_mixed_statuses_use_generic_warning(self, vm):
        df = pd.DataFrame(
            {"ts_code": ["000001.SZ", "000002.SZ"], "ai_status": ["rejected", "failed"]},
        )
        await _run_strategy_with_result(vm, result_df=df, save_return=0)

        state = vm.state
        assert state.status_message is not None
        assert state.status_message.key == "screener_done_not_saved"
        assert state.status_color == "warning"

    @pytest.mark.asyncio
    async def test_missing_ai_status_column_uses_generic_warning(self, vm):
        df = pd.DataFrame({"ts_code": ["000001.SZ"]})
        await _run_strategy_with_result(vm, result_df=df, save_return=0)

        state = vm.state
        assert state.status_message is not None
        assert state.status_message.key == "screener_done_not_saved"
        assert state.status_color == "warning"

    @pytest.mark.asyncio
    async def test_save_results_false_uses_neutral_message(self, vm):
        """未请求落库 ≠ 落库失败：中立文案 + success，且不得落入「未保存」告警。"""
        df = pd.DataFrame({"ts_code": ["000001.SZ"]})
        await _run_strategy_with_result(vm, result_df=df, save_results=False)

        state = vm.state
        assert state.status_message is not None
        assert state.status_message.key == "screener_done"
        assert state.status_message.key != "screener_done_saved"
        assert state.status_color == "success"

    @pytest.mark.asyncio
    async def test_nonzero_saved_reports_count_and_saved(self, vm):
        """非 0 落库：如实同时给出总数与实际落库数（partial 亦不告警）。"""
        df = pd.DataFrame(
            {"ts_code": ["000001.SZ", "000002.SZ"], "ai_status": ["analyzed", "rejected"]},
        )
        await _run_strategy_with_result(vm, result_df=df, save_return=1)

        state = vm.state
        assert state.status_message is not None
        assert state.status_message.key == "screener_done_saved"
        assert state.status_message.params["count"] == 2
        assert state.status_message.params["saved"] == 1
        assert state.status_color == "success"


# --- Task 4.1: 筛选方案保存/载入/删除 (FR-UX-003) ---


class TestPresetManagement:
    """Task 4.1: 策略筛选方案预设管理 (FR-UX-003).

    覆盖 VM 的 4 个 preset 命令方法:
    - get_preset_names: 同步读预设名称列表
    - save_preset: 通过 ThreadPoolManager 提交 IO 写盘
    - load_preset: 同步读预设参数 (未命中返回空 dict)
    - delete_preset: 通过 ThreadPoolManager 提交 IO 删除 (返回 PresetDeleteOutcome)
    """

    def test_get_preset_names_returns_names_list(self, vm):
        """get_preset_names 返回已保存预设名称列表."""
        from utils.config_handler import ConfigHandler

        with patch.object(
            ConfigHandler,
            "get_strategy_presets",
            return_value={"保守型": {"pe": 15}, "激进型": {"pe": 5}},
        ):
            names = vm.get_preset_names("value_strategy")
        assert names == ["保守型", "激进型"]

    def test_get_preset_names_returns_empty_list_when_no_presets(self, vm):
        """无预设时返回空列表."""
        from utils.config_handler import ConfigHandler

        with patch.object(ConfigHandler, "get_strategy_presets", return_value={}):
            names = vm.get_preset_names("value_strategy")
        assert names == []

    @pytest.mark.asyncio
    async def test_save_preset_calls_save_strategy_preset_via_thread_pool(self, vm):
        """save_preset 通过 ThreadPoolManager 提交 IO 写盘并透传参数."""
        from unittest.mock import AsyncMock

        from utils.config_handler import ConfigHandler
        from utils.thread_pool import TaskType

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm = mock_tpm_cls.return_value
            mock_tpm.run_async = AsyncMock(return_value=True)

            assert await vm.save_preset("保守型", "value_strategy", {"pe": 15}) is True

        mock_tpm.run_async.assert_awaited_once_with(
            TaskType.IO,
            ConfigHandler.save_strategy_preset,
            "value_strategy",
            "保守型",
            {"pe": 15},
        )

    @pytest.mark.asyncio
    async def test_save_preset_returns_false_when_config_refuses_write(self, vm):
        """配置层拒写时如实返回 False（R21：调用方不得提示成功）。"""
        from unittest.mock import AsyncMock

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm_cls.return_value.run_async = AsyncMock(return_value=False)
            assert await vm.save_preset("保守型", "value_strategy", {"pe": 15}) is False

    def test_load_preset_returns_params_when_exists(self, vm):
        """load_preset 命中预设时返回参数 dict."""
        from utils.config_handler import ConfigHandler

        with patch.object(
            ConfigHandler,
            "get_strategy_presets",
            return_value={"保守型": {"pe": 15, "roe": 10}},
        ):
            params = vm.load_preset("保守型", "value_strategy")
        assert params == {"pe": 15, "roe": 10}

    def test_load_preset_returns_empty_dict_when_not_exists(self, vm):
        """load_preset 未命中预设时返回空 dict (不抛异常)."""
        from utils.config_handler import ConfigHandler

        with patch.object(
            ConfigHandler,
            "get_strategy_presets",
            return_value={"保守型": {"pe": 15}},
        ):
            params = vm.load_preset("不存在", "value_strategy")
        assert params == {}

    @pytest.mark.asyncio
    async def test_delete_preset_returns_deleted_when_existed(self, vm):
        """delete_preset 命中时返回 DELETED (ConfigHandler.delete_strategy_preset 透传)."""
        from unittest.mock import AsyncMock

        from utils.config_models import PresetDeleteOutcome

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm = mock_tpm_cls.return_value
            mock_tpm.run_async = AsyncMock(return_value=PresetDeleteOutcome.DELETED)

            result = await vm.delete_preset("保守型", "value_strategy")
        assert result is PresetDeleteOutcome.DELETED

    @pytest.mark.asyncio
    async def test_delete_preset_returns_not_found_when_not_existed(self, vm):
        """delete_preset 未命中时返回 NOT_FOUND（非写失败）."""
        from unittest.mock import AsyncMock

        from utils.config_models import PresetDeleteOutcome

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm = mock_tpm_cls.return_value
            mock_tpm.run_async = AsyncMock(return_value=PresetDeleteOutcome.NOT_FOUND)

            result = await vm.delete_preset("不存在", "value_strategy")
        assert result is PresetDeleteOutcome.NOT_FOUND

    @pytest.mark.asyncio
    async def test_delete_preset_returns_write_failed_when_storage_rejects(self, vm):
        """delete_preset 存储写入失败时返回 WRITE_FAILED（不得退化为 NOT_FOUND）."""
        from unittest.mock import AsyncMock

        from utils.config_models import PresetDeleteOutcome

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm = mock_tpm_cls.return_value
            mock_tpm.run_async = AsyncMock(return_value=PresetDeleteOutcome.WRITE_FAILED)

            result = await vm.delete_preset("保守型", "value_strategy")
        assert result is PresetDeleteOutcome.WRITE_FAILED

    # --- R2-I12: 方案名校验 / 重名确认计划 / 载入 / 刷新 ---

    def test_validate_preset_name(self, vm):
        """合法名返回 None；空/纯空白/超长/控制字符返回对应 i18n key."""
        from ui.viewmodels.screener_types import PRESET_NAME_MAX_LENGTH

        assert vm.validate_preset_name("保守型") is None
        assert vm.validate_preset_name("  ") == "screener_preset_err_empty"
        assert vm.validate_preset_name("x" * (PRESET_NAME_MAX_LENGTH + 1)) == "screener_preset_err_too_long"
        assert vm.validate_preset_name("bad\x00name") == "screener_preset_err_invalid"

    @pytest.mark.asyncio
    async def test_prepare_preset_save_reports_existing_params(self, vm):
        """重名 → exists=True 且回传旧参数（供 View 展示替换影响），不写盘."""
        from unittest.mock import AsyncMock

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm = mock_tpm_cls.return_value
            mock_tpm.run_async = AsyncMock(return_value={"保守型": {"pe": 15, "roe": 10}})

            plan = await vm.prepare_preset_save(" 保守型 ", "value_strategy")

        assert plan.error_key is None
        assert plan.exists is True
        assert dict(plan.existing_params) == {"pe": 15, "roe": 10}
        # prepare 只读（单次 get_strategy_presets 读），不得触发任何写盘命令
        mock_tpm.run_async.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_prepare_preset_save_returns_plan_for_new_name(self, vm):
        """新名称 → exists=False 且无旧参数."""
        from unittest.mock import AsyncMock

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm = mock_tpm_cls.return_value
            mock_tpm.run_async = AsyncMock(return_value={})

            plan = await vm.prepare_preset_save("新方案", "value_strategy")

        assert plan.exists is False
        assert dict(plan.existing_params) == {}
        assert plan.error_key is None

    @pytest.mark.asyncio
    async def test_prepare_preset_save_rejects_empty_name_without_io(self, vm):
        """空名在校验阶段直接返回 error_key，不触配置 IO."""
        from unittest.mock import AsyncMock

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm = mock_tpm_cls.return_value
            mock_tpm.run_async = AsyncMock(return_value={})

            plan = await vm.prepare_preset_save("   ", "value_strategy")

        assert plan.error_key == "screener_preset_err_empty"
        mock_tpm.run_async.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_refresh_presets_sets_sorted_names(self, vm):
        """refresh_presets 写入排序稳定的方案名元组到 state."""
        from unittest.mock import AsyncMock

        vm._set_state(selected_strategy="value_strategy")
        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm = mock_tpm_cls.return_value
            mock_tpm.run_async = AsyncMock(return_value={"b": {}, "a": {}})

            await vm.refresh_presets("value_strategy")

        assert vm.state.preset_names == ("a", "b")

    @pytest.mark.asyncio
    async def test_refresh_presets_discards_late_read_after_strategy_switch(self, vm):
        """N09: 旧策略的迟到回读不得覆盖切换后新策略的方案列表."""
        from unittest.mock import AsyncMock

        release = asyncio.Event()

        async def _slow_read(*_args, **_kwargs):
            await release.wait()
            return {"b_preset": {}}

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm_cls.return_value.run_async = AsyncMock(side_effect=_slow_read)
            vm._set_state(selected_strategy="b_strategy", preset_names=("b_old",))
            task = asyncio.create_task(vm.refresh_presets("b_strategy"))
            await asyncio.sleep(0)  # 让 B 的刷新先登记在途
            # 用户快速切换到 A，A 的刷新已完成并写入自己的方案列表
            vm._set_state(selected_strategy="a_strategy", preset_names=("a_preset",))
            release.set()
            await task

        assert vm.state.preset_names == ("a_preset",)

    @pytest.mark.asyncio
    async def test_refresh_presets_discards_older_same_strategy_read(self, vm):
        """N09: 同策略下先发起的迟到回读不得覆盖后发起刷新的结果."""
        from unittest.mock import AsyncMock

        release_first = asyncio.Event()
        call_count = 0

        async def _read(*_args, **_kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                await release_first.wait()
                return {"old": {}}
            return {"new": {}}

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm_cls.return_value.run_async = AsyncMock(side_effect=_read)
            vm._set_state(selected_strategy="value_strategy")
            first = asyncio.create_task(vm.refresh_presets("value_strategy"))
            await asyncio.sleep(0)
            second = asyncio.create_task(vm.refresh_presets("value_strategy"))
            await second
            release_first.set()
            await first

        assert vm.state.preset_names == ("new",)

    @pytest.mark.asyncio
    async def test_refresh_presets_clears_when_no_strategy(self, vm):
        """无选中策略 → 清空方案列表，不触配置 IO."""
        from unittest.mock import AsyncMock

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm = mock_tpm_cls.return_value
            mock_tpm.run_async = AsyncMock(return_value={"a": {}})

            await vm.refresh_presets(None)

        assert vm.state.preset_names == ()
        mock_tpm.run_async.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_apply_preset_merges_only_known_params(self, vm):
        """载入仅覆盖当前策略已知参数名；未知键忽略，草稿其余值保留."""
        from unittest.mock import AsyncMock

        vm.strategy_mgr.get_strategy_params.return_value = [{"name": "pe"}, {"name": "roe"}]
        vm._set_state(selected_strategy="value_strategy", strategy_params={"pe": 30, "other": "keep"})

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm = mock_tpm_cls.return_value
            mock_tpm.run_async = AsyncMock(return_value={"保守型": {"pe": 15, "removed_param": 1}})

            loaded = await vm.apply_preset("保守型", "value_strategy")

        assert loaded is True
        assert vm.state.strategy_params["pe"] == 15
        assert vm.state.strategy_params["other"] == "keep"
        assert "removed_param" not in vm.state.strategy_params
        # 载入不得触发选股/回测
        assert vm.state.loading is False

    @pytest.mark.asyncio
    async def test_apply_preset_returns_false_when_missing_or_switched(self, vm):
        """方案不存在或策略已切换 → False 且草稿不变."""
        from unittest.mock import AsyncMock

        vm.strategy_mgr.get_strategy_params.return_value = [{"name": "pe"}]
        vm._set_state(selected_strategy="momentum", strategy_params={"pe": 30})

        with patch("ui.viewmodels.strategy_meta_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm = mock_tpm_cls.return_value
            mock_tpm.run_async = AsyncMock(return_value={"保守型": {"pe": 15}})

            missing = await vm.apply_preset("不存在", "momentum")
            switched = await vm.apply_preset("保守型", "value_strategy")

        assert missing is False
        assert switched is False
        assert vm.state.strategy_params["pe"] == 30


# --- F1 module review fixes ---


class TestHistoryTreeOffsetProgression:
    """F1-A-1: load_history_tree offset 应按行数递增 (非 *5), has_more 与 DAO limit=30 对齐."""

    @pytest.mark.asyncio
    async def test_offset_progresses_by_row_count(self, vm):
        """append 路径下 offset = prev_offset + len(df), 非 *5."""
        import pandas as pd
        from unittest.mock import AsyncMock

        # 构造 30 行 (run_id, trade_date, strategy_name, cnt) DataFrame
        df_30 = pd.DataFrame(
            {
                "run_id": [f"run-{i}" for i in range(30)],
                "trade_date": ["20260801"] * 30,
                "strategy_name": ["test_strategy"] * 30,
                "cnt": [1] * 30,
            }
        )

        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as mock_cache_cls:
            mock_cache = mock_cache_cls.return_value
            mock_cache.screener_dao.get_history_tree = AsyncMock(return_value=df_30)

            # 第一次加载 (append=False, offset 从 0 开始)
            await vm.load_history_tree(append=False)
            assert vm.state.history_tree.offset == 30  # 0 + 30, 非 0 + 150
            assert vm.state.history_tree.has_more is True  # len(df)=30 >= 30

            # 第二次加载 (append=True, offset 应为 30 + 30 = 60, 非 30 + 150)
            await vm.load_history_tree(append=True)
            assert vm.state.history_tree.offset == 60  # 30 + 30, 非 30 + 150
            assert vm.state.history_tree.has_more is True

    @pytest.mark.asyncio
    async def test_has_more_false_when_less_than_limit(self, vm):
        """len(df) < 30 时 has_more=False."""
        import pandas as pd
        from unittest.mock import AsyncMock

        df_10 = pd.DataFrame(
            {
                "run_id": [f"run-{i}" for i in range(10)],
                "trade_date": ["20260801"] * 10,
                "strategy_name": ["test_strategy"] * 10,
                "cnt": [1] * 10,
            }
        )

        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as mock_cache_cls:
            mock_cache = mock_cache_cls.return_value
            mock_cache.screener_dao.get_history_tree = AsyncMock(return_value=df_10)

            await vm.load_history_tree(append=False)
            assert vm.state.history_tree.has_more is False  # len(df)=10 < 30
            assert vm.state.history_tree.offset == 10

    @pytest.mark.asyncio
    async def test_concurrent_load_more_does_not_duplicate_append(self, vm):
        """连点「加载更多」竞态回归: 并发 append 任务经 loop-local 锁串行化, 不得重复 append 同一页.

        修复前: 两任务均在锁外读旧 offset → 同页数据 append 两次 (历史树出现重复条目);
        修复后: 第二任务排队等待, 锁内重读最新 offset → 取下一页/正确衔接。
        """
        import pandas as pd
        from unittest.mock import AsyncMock

        df_page1 = pd.DataFrame(
            {
                "run_id": [f"run-{i}" for i in range(30)],
                "trade_date": ["20260801"] * 30,
                "strategy_name": ["test_strategy"] * 30,
                "cnt": [1] * 30,
            }
        )
        df_page2 = pd.DataFrame(
            {
                "run_id": [f"run-{i}" for i in range(30, 60)],
                "trade_date": ["20260802"] * 30,
                "strategy_name": ["test_strategy"] * 30,
                "cnt": [1] * 30,
            }
        )
        empty_df = df_page1.iloc[0:0]

        requested_offsets: list[int] = []

        async def _fake_get_history_tree(*, offset: int = 0):
            requested_offsets.append(offset)
            return {0: df_page1, 30: df_page2}.get(offset, empty_df)

        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as mock_cache_cls:
            mock_cache = mock_cache_cls.return_value
            mock_cache.screener_dao.get_history_tree = AsyncMock(side_effect=_fake_get_history_tree)

            # 初始加载 (append=False, offset: 0 → 30)
            await vm.load_history_tree(append=False)
            # 模拟连点: 并发两次 load_more
            await asyncio.gather(vm.load_history_tree(append=True), vm.load_history_tree(append=True))

        # 修复前第二个任务会再次以 offset=30 取数 (重复页); 修复后 offset 序列严格递增不重复
        assert requested_offsets == [0, 30, 60]
        # 合并行无重复 run_id (历史树不出现重复条目)
        all_run_ids = [r.run_id for row in vm.state.history_tree.rows for r in row.strategies]
        assert len(all_run_ids) == len(set(all_run_ids))
        assert vm.state.history_tree.offset == 60
        # 第二次 append 命中空页 → has_more=False
        assert vm.state.history_tree.has_more is False


class TestSaveResultsFailSanitization:
    """F1-A-2: save_results 失败时 reason 经 DataSanitizer.sanitize_error 脱敏."""

    @pytest.mark.asyncio
    async def test_save_results_fail_sanitizes_sensitive_token(self, vm):
        """含 password=secret 的异常消息应被脱敏为 password=***."""
        import datetime as dt
        import pandas as pd
        from unittest.mock import AsyncMock

        from services.task_manager import TaskManager

        strategy = type("MockStrategy", (), {})()
        strategy.name_key = "strategy_test"
        strategy.filter = lambda ctx: pd.DataFrame({"ts_code": ["000001.SZ"]})
        vm.strategy_mgr.get_strategy.return_value = strategy
        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": dt.date(2026, 7, 29),
            },
        )
        # save_results 抛出含敏感信息的异常
        vm.review_mgr.save_results = AsyncMock(
            side_effect=RuntimeError("DB connect failed: password=secret123 host=db.example.com")
        )

        holder = type("Holder", (), {"task": None})()

        def _sync_submit_task(*args, **kwargs):
            coro_factory = kwargs["coroutine_factory"]
            coro = coro_factory(task_id="test-task-id")
            holder.task = asyncio.ensure_future(coro)
            return "test-task-id"

        with (
            patch.object(TaskManager, "submit_task", side_effect=_sync_submit_task),
            patch.object(TaskManager, "update_progress"),
        ):
            await vm.run_strategy("test_strategy")
            assert holder.task is not None
            await holder.task

        state = vm.state
        assert state.status_message is not None
        assert state.status_message.key == "screener_done_unsaved"
        reason = state.status_message.params.get("reason", "")
        # 敏感值 secret123 必须被脱敏
        assert "secret123" not in reason
        assert "***" in reason


class TestSortDataErrorHandling:
    """F1-A-4: sort_data 失败时设置 status_message=screener_sort_failed."""

    @pytest.mark.asyncio
    async def test_sort_data_sets_error_status_on_failure(self, vm):
        """排序异常时 status_message.key == screener_sort_failed, status_color == error."""
        import pandas as pd
        from unittest.mock import AsyncMock

        # 准备 _full_results 使排序路径可达
        vm._full_results = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["test"]})

        with patch("ui.viewmodels.pagination_sorting_mixin.ThreadPoolManager") as mock_tpm_cls:
            mock_tpm = mock_tpm_cls.return_value
            mock_tpm.run_async = AsyncMock(side_effect=RuntimeError("sort crashed"))

            await vm.sort_data("name")

        state = vm.state
        assert state.loading is False
        assert state.status_message is not None
        assert state.status_message.key == "screener_sort_failed"
        assert state.status_color == "error"


class TestExecuteScreeningSanitization:
    """F1-A-8: _execute_screening 的 RuntimeError 消息经 DataSanitizer 脱敏."""

    @pytest.mark.asyncio
    async def test_runtime_error_sanitizes_sensitive_info(self, vm):
        """策略执行抛出含 password=secret 的异常, RuntimeError 消息应脱敏."""
        import datetime as dt
        import pandas as pd
        from unittest.mock import AsyncMock

        from services.task_manager import TaskManager

        strategy = type("MockStrategy", (), {})()
        strategy.name_key = "strategy_test"
        # 策略 filter 抛出含敏感信息的异常
        strategy.filter = lambda ctx: (_ for _ in ()).throw(RuntimeError("AI API error: Bearer sk-secret-key-123"))
        vm.strategy_mgr.get_strategy.return_value = strategy
        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": dt.date(2026, 7, 29),
            },
        )

        holder = type("Holder", (), {"task": None, "exc": None})()

        def _sync_submit_task(*args, **kwargs):
            coro_factory = kwargs["coroutine_factory"]
            coro = coro_factory(task_id="test-task-id")

            async def _wrap():
                try:
                    await coro
                except RuntimeError as e:
                    holder.exc = e

            holder.task = asyncio.ensure_future(_wrap())
            return "test-task-id"

        with (
            patch.object(TaskManager, "submit_task", side_effect=_sync_submit_task),
            patch.object(TaskManager, "update_progress"),
        ):
            await vm.run_strategy("test_strategy")
            assert holder.task is not None
            await holder.task

        # RuntimeError 消息中的敏感 token 应被脱敏
        assert holder.exc is not None
        msg = str(holder.exc)
        assert "sk-secret-key-123" not in msg
        assert "***" in msg


class TestColWidthsPersistence:
    """表格列宽读书写委托测试 (MINOR-09 item 3: View 经 VM 读写 ConfigHandler, 对齐 splitter 模式)。

    覆盖 get_col_widths/persist_col_widths 的代码路径, 含 R16 关键路径:
    同步签名包裹异步写盘, 避免 Flet 事件处理器阻塞。
    """

    def test_get_col_widths_delegates_to_config_handler(self):
        """get_col_widths 委托 ConfigHandler.get_typed 并归一化为 {str: int}。"""
        with (
            patch("ui.viewmodels.screener_view_model.DataProcessor"),
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
        ):
            vm = ScreenerViewModel()

        with patch(
            "utils.config_handler.ConfigHandler.get_typed",
            return_value={"ts_code": 250, "price": 100},
        ) as mock_get:
            result = vm.get_col_widths("vt_key")

        mock_get.assert_called_once_with("vt_key", dict, {})
        assert result == {"ts_code": 250, "price": 100}

    def test_get_col_widths_empty_returns_none(self):
        """无持久化值 (空 dict) → None (组件回退列定义默认宽度)。"""
        with (
            patch("ui.viewmodels.screener_view_model.DataProcessor"),
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
        ):
            vm = ScreenerViewModel()

        with patch("utils.config_handler.ConfigHandler.get_typed", return_value={}):
            assert vm.get_col_widths("vt_key") is None

    def test_get_col_widths_invalid_type_returns_none(self):
        """持久化值类型非法 (非数值) → None, 不抛。"""
        with (
            patch("ui.viewmodels.screener_view_model.DataProcessor"),
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
        ):
            vm = ScreenerViewModel()

        with patch("utils.config_handler.ConfigHandler.get_typed", return_value={"a": "not-a-number"}):
            assert vm.get_col_widths("vt_key") is None

    def test_persist_col_widths_no_running_loop_is_noop(self):
        """无 running loop 时静默跳过 (不抛)。"""
        with (
            patch("ui.viewmodels.screener_view_model.DataProcessor"),
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
        ):
            vm = ScreenerViewModel()

        with (
            patch("utils.config_handler.ConfigHandler.set_typed") as mock_set,
            patch("ui.viewmodels.screener_view_model.ThreadPoolManager") as mock_tpm_cls,
        ):
            vm.persist_col_widths("vt_key", {"ts_code": 250})

        mock_set.assert_not_called()
        mock_tpm_cls.assert_not_called()
        assert vm._background_tasks == set()

    def test_persist_col_widths_creates_background_task_and_writes(self):
        """有 running loop 时经 ThreadPoolManager 异步写盘 (R16 合规)。"""
        from unittest.mock import AsyncMock, MagicMock

        with (
            patch("ui.viewmodels.screener_view_model.DataProcessor"),
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
        ):
            vm = ScreenerViewModel()

        async def _run_test():
            with (
                patch("utils.config_handler.ConfigHandler.set_typed", return_value=True) as mock_set,
                patch("ui.viewmodels.screener_view_model.ThreadPoolManager") as mock_tpm_cls,
            ):
                mock_tpm = MagicMock()
                mock_tpm.run_async = AsyncMock(return_value=None)
                mock_tpm_cls.return_value = mock_tpm

                vm.persist_col_widths("vt_key", {"ts_code": 250})
                assert len(vm._background_tasks) == 1
                task = next(iter(vm._background_tasks))
                await task

                from utils.thread_pool import TaskType

                mock_tpm.run_async.assert_called_once_with(TaskType.IO, mock_set, "vt_key", {"ts_code": 250})

            assert vm._background_tasks == set()

        asyncio.run(_run_test())

    def test_persist_col_widths_propagates_cancelled_error(self):
        """CancelledError 应传播 (R2 红线), 不被通用 except 吞没。"""
        from unittest.mock import AsyncMock, MagicMock

        with (
            patch("ui.viewmodels.screener_view_model.DataProcessor"),
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
        ):
            vm = ScreenerViewModel()

        async def _run_test():
            with (
                patch("utils.config_handler.ConfigHandler.set_typed"),
                patch("ui.viewmodels.screener_view_model.ThreadPoolManager") as mock_tpm_cls,
            ):
                mock_tpm = MagicMock()
                mock_tpm.run_async = AsyncMock(side_effect=asyncio.CancelledError())
                mock_tpm_cls.return_value = mock_tpm

                vm.persist_col_widths("vt_key", {"ts_code": 250})
                done, _ = await asyncio.wait(vm._background_tasks, return_when=asyncio.ALL_COMPLETED)
                assert len(done) == 1
                assert done.pop().cancelled()

        asyncio.run(_run_test())


class TestLoadStrategyStats:
    """UX-05 load_strategy_stats() 解析与容错（R19，设计 v5 §6 VM state）。"""

    @pytest.fixture
    def stats_vm_with_dao(self):
        """ScreenerViewModel with mocked CacheManager DAO (history_mode_mixin).

        yield 保持 with 内 patch 在整个测试期间生效（return 会提前退出 with
        导致 patch 回退，从而误触真实 CacheManager 单例连接 DB）。
        """
        from unittest.mock import AsyncMock, MagicMock

        fake_dao = MagicMock()
        fake_dao.get_strategy_review_stats = AsyncMock(return_value=())
        fake_cache = MagicMock()
        fake_cache.screener_dao = fake_dao
        with (
            patch("ui.viewmodels.screener_view_model.DataProcessor"),
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
            patch(
                "ui.viewmodels.history_mode_mixin.CacheManager",
                MagicMock(return_value=fake_cache),
            ),
        ):
            vm = ScreenerViewModel()
            yield vm, fake_dao

    @pytest.mark.asyncio
    async def test_empty_df_safe_degrade_to_empty(self, stats_vm_with_dao):
        """空 DataFrame 不 raise, strategy_stats 降级为空元组。"""
        vm, fake_dao = stats_vm_with_dao
        fake_dao.get_strategy_review_stats.return_value = pd.DataFrame()
        await vm.load_strategy_stats()
        assert vm.state.strategy_stats == ()

    @pytest.mark.asyncio
    async def test_missing_column_safe_degrade_to_empty(self, stats_vm_with_dao):
        """缺列时安全降级为空元组, 不 raise。"""
        vm, fake_dao = stats_vm_with_dao
        # 仅含 strategy_name, 缺其余必需列 → 安全降级
        df = pd.DataFrame({"strategy_name": ["sA"]})
        fake_dao.get_strategy_review_stats.return_value = df
        await vm.load_strategy_stats()
        assert vm.state.strategy_stats == ()

    @pytest.mark.asyncio
    async def test_missing_trade_date_safe_degrade_to_empty(self, stats_vm_with_dao):
        """缺 trade_date（HAC 排序键）时安全降级, 不用未知行序伪装统计。"""
        vm, fake_dao = stats_vm_with_dao
        df = pd.DataFrame(
            {
                "strategy_name": ["sA"],
                "benchmark_code": ["sh000001"],
                "daily_cnt": [3],
                "t1_mean": [0.01],
                "t1_n": [1],
                "t5_mean": [0.02],
                "t5_n": [1],
                "alpha_mean": [0.005],
                "alpha_n": [1],
                "win_cnt": [1],
                "loss_cnt": [0],
            }
        )
        fake_dao.get_strategy_review_stats.return_value = df
        await vm.load_strategy_stats()
        assert vm.state.strategy_stats == ()

    @pytest.mark.asyncio
    async def test_valid_df_parses_rows(self, stats_vm_with_dao):
        """有效数据解析为 StrategyStatRow, 基准 NULL 组归入'基准未知'组。"""
        vm, fake_dao = stats_vm_with_dao
        df = pd.DataFrame(
            {
                "trade_date": pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03"]),
                "strategy_name": ["sA", "sA", "sA"],
                "benchmark_code": ["sh000001", "sh000001", None],
                "daily_cnt": [3, 5, 2],
                "t1_mean": [0.01, 0.02, 0.03],
                "t1_n": [1, 1, 1],
                "t5_mean": [0.02, 0.03, 0.04],
                "t5_n": [1, 1, 1],
                "alpha_mean": [0.005, 0.01, None],
                "alpha_n": [1, 1, 0],
                "win_cnt": [1, 2, 1],
                "loss_cnt": [0, 1, 0],
            }
        )
        fake_dao.get_strategy_review_stats.return_value = df
        await vm.load_strategy_stats()

        rows = vm.state.strategy_stats
        assert len(rows) == 2
        # 基准可比组在前 (alpha 有效), 基准未知组在后 (alpha n=0)
        known, unknown = rows
        assert known.strategy_name == "sA"
        assert known.benchmark_code == "sh000001"
        assert known.alpha.n == 2  # alpha 两日非 NULL
        assert known.win_n == 4  # 股票行 N 独立累计 (1+2+0+1)
        assert known.avg_daily_count == pytest.approx(4.0)
        assert unknown.benchmark_code is None
        assert unknown.alpha.n == 0  # 基准未知组 alpha 无有效样本
        assert unknown.t1.n == 1


class TestLoadAiAttribution:
    """BIZ-04 第二层 load_ai_attribution() 解析与容错（R19，ADR-0009）。"""

    @pytest.fixture
    def ai_attr_vm_with_dao(self):
        """ScreenerViewModel with mocked CacheManager DAO (history_mode_mixin)."""
        from unittest.mock import AsyncMock, MagicMock

        fake_dao = MagicMock()
        fake_dao.get_ai_attribution_stats = AsyncMock(return_value=())
        fake_cache = MagicMock()
        fake_cache.screener_dao = fake_dao
        with (
            patch("ui.viewmodels.screener_view_model.DataProcessor"),
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
            patch(
                "ui.viewmodels.history_mode_mixin.CacheManager",
                MagicMock(return_value=fake_cache),
            ),
        ):
            vm = ScreenerViewModel()
            yield vm, fake_dao

    @pytest.mark.asyncio
    async def test_empty_df_safe_degrade_to_empty(self, ai_attr_vm_with_dao):
        """空 DataFrame 不 raise, ai_attribution 降级为空元组。"""
        vm, fake_dao = ai_attr_vm_with_dao
        fake_dao.get_ai_attribution_stats.return_value = pd.DataFrame()
        await vm.load_ai_attribution()
        assert vm.state.ai_attribution == ()

    @pytest.mark.asyncio
    async def test_missing_column_safe_degrade_to_empty(self, ai_attr_vm_with_dao):
        """缺列时安全降级为空元组, 不 raise。"""
        vm, fake_dao = ai_attr_vm_with_dao
        df = pd.DataFrame({"strategy_name": ["sA"]})
        fake_dao.get_ai_attribution_stats.return_value = df
        await vm.load_ai_attribution()
        assert vm.state.ai_attribution == ()

    @pytest.mark.asyncio
    async def test_missing_trade_date_safe_degrade_to_empty(self, ai_attr_vm_with_dao):
        """缺 trade_date（HAC 排序键）时同样安全降级。"""
        vm, fake_dao = ai_attr_vm_with_dao
        df = pd.DataFrame(
            {
                "strategy_name": ["sA"],
                "benchmark_code": ["sh000001"],
                "has_ai": [True],
                "daily_cnt": [3],
                "t1_mean": [0.01],
                "t1_n": [1],
                "t5_mean": [0.02],
                "t5_n": [1],
                "alpha_mean": [0.005],
                "alpha_n": [1],
                "win_cnt": [1],
                "loss_cnt": [0],
            }
        )
        fake_dao.get_ai_attribution_stats.return_value = df
        await vm.load_ai_attribution()
        assert vm.state.ai_attribution == ()

    @pytest.mark.asyncio
    async def test_missing_has_ai_column_safe_degrade_to_empty(self, ai_attr_vm_with_dao):
        """缺 has_ai 分组列（区别于复盘统计列）时同样安全降级, 不 raise。"""
        vm, fake_dao = ai_attr_vm_with_dao
        df = pd.DataFrame(
            {
                "strategy_name": ["sA"],
                "benchmark_code": ["sh000001"],
                "daily_cnt": [3],
                "t1_mean": [0.01],
                "t5_mean": [0.02],
                "alpha_mean": [0.005],
                "win_cnt": [1],
                "loss_cnt": [0],
            }
        )
        fake_dao.get_ai_attribution_stats.return_value = df
        await vm.load_ai_attribution()
        assert vm.state.ai_attribution == ()

    @pytest.mark.asyncio
    async def test_valid_df_parses_ai_no_ai_rows(self, ai_attr_vm_with_dao):
        """有效数据解析为 AiAttributionRow, AI/无 AI 组按 has_ai 拆分。"""
        vm, fake_dao = ai_attr_vm_with_dao
        df = pd.DataFrame(
            {
                "trade_date": pd.to_datetime(["2026-01-01", "2026-01-02"]),
                "strategy_name": ["sA", "sA"],
                "benchmark_code": ["sh000001", "sh000001"],
                "has_ai": [True, False],
                "daily_cnt": [3, 5],
                "t1_mean": [0.01, 0.02],
                "t1_n": [1, 1],
                "t5_mean": [0.02, 0.03],
                "t5_n": [1, 1],
                "alpha_mean": [0.005, 0.01],
                "alpha_n": [1, 1],
                "win_cnt": [1, 2],
                "loss_cnt": [0, 1],
            }
        )
        fake_dao.get_ai_attribution_stats.return_value = df
        await vm.load_ai_attribution()

        rows = vm.state.ai_attribution
        assert len(rows) == 2
        ai_row, no_ai_row = rows  # AI 组在前
        assert ai_row.has_ai is True
        assert ai_row.alpha.n == 1
        assert ai_row.win_n == 1
        assert no_ai_row.has_ai is False
        assert no_ai_row.win_n == 3


class TestBuildAiFailedBannerMessage:
    """UX-02: 整批 AI failed 占比横幅 Message 产出 (报告 04 §1.1 / 05 §1.2)."""

    @staticmethod
    def _df(total: int, failed: int) -> pd.DataFrame:
        """构造 total 行、failed 行为 "failed"、其余为 "analyzed" 的批结果表."""
        return pd.DataFrame({"ai_status": ["analyzed"] * (total - failed) + ["failed"] * failed})

    def test_ratio_greater_than_threshold_emits_message(self):
        """4/10=0.40 > 0.30 → 产出横幅 Message."""
        msg = _build_ai_failed_banner_message(self._df(10, 4))
        assert msg == Message("screener_ai_failed_banner", {"count": 4})

    def test_ratio_exactly_threshold_no_message(self):
        """3/10=0.30, 未严格超过阈值 → None."""
        assert _build_ai_failed_banner_message(self._df(10, 3)) is None

    def test_ratio_below_threshold_no_message(self):
        """2/10=0.20 < 0.30 → None."""
        assert _build_ai_failed_banner_message(self._df(10, 2)) is None

    def test_no_failed_no_message(self):
        assert _build_ai_failed_banner_message(self._df(2, 0)) is None

    def test_missing_ai_status_column_no_message(self):
        """HISTORY 记录或 AI 未启用 (无 ai_status 列) → 不告警."""
        assert _build_ai_failed_banner_message(pd.DataFrame({"ts_code": ["600519.SH"]})) is None

    def test_empty_df_no_message(self):
        assert _build_ai_failed_banner_message(pd.DataFrame()) is None

    def test_none_input_no_message(self):
        assert _build_ai_failed_banner_message(None) is None

    def test_guard_blocked_statuses_no_failed_banner(self):
        """M2（review-pr1073）：护栏拒绝状态（unpriced/budget/policy）不得触发
        "AI 分析失败"横幅——它们不是分析失败，是"AI 有效但被护栏保守拒绝"。

        若误报为 failed 横幅，用户会把预算护栏/未确认误读为 AI 全挂。
        """
        large = pd.DataFrame({"ai_status": ["budget_unpriced_prompt"] * 10})
        assert _build_ai_failed_banner_message(large) is None
        assert _build_ai_failed_banner_message(pd.DataFrame({"ai_status": ["budget_exceeded"] * 10})) is None
        assert _build_ai_failed_banner_message(pd.DataFrame({"ai_status": ["policy_not_acknowledged"] * 10})) is None


class TestEgressAckBridge:
    """SEC-01 gap3：VM 侧运行时外发确认桥接（_request_egress_ack / resolve_ai_egress_ack）。

    验证：策略层经注入回调 await 的 Future 与 View 落地的 resolve 在同一 loop 内正确
    交互——state 写入/清空、确认/拒绝的返回值、未决 Future 悬挂防护。
    """

    @pytest.mark.asyncio
    async def test_agree_resolves_true_and_clears_state(self, vm):
        task = asyncio.create_task(vm._request_egress_ack("preview::duzeta", "deepseek"))
        # 让协程运行到 await future 处并写入 state
        await asyncio.sleep(0)
        assert vm.state.pending_egress_ack_preview == "preview::duzeta"
        assert vm.state.pending_egress_ack_provider == "deepseek"
        vm.resolve_ai_egress_ack(True)
        assert await task is True
        assert vm.state.pending_egress_ack_preview == ""

    @pytest.mark.asyncio
    async def test_decline_resolves_false_and_clears_state(self, vm):
        task = asyncio.create_task(vm._request_egress_ack("preview", "deepseek"))
        await asyncio.sleep(0)
        vm.resolve_ai_egress_ack(False)
        assert await task is False
        assert vm.state.pending_egress_ack_provider == ""

    @pytest.mark.asyncio
    async def test_resolve_with_no_pending_is_noop(self, vm):
        # 无待决确认时 resolve 不抛错（View 过期事件防护）
        vm.resolve_ai_egress_ack(True)
        assert vm.state.pending_egress_ack_preview == ""

    @pytest.mark.asyncio
    async def test_egress_ack_refused_when_research_decision_inflight(self, vm):
        """R2-I04：研究决定在途时旧外发确认 fail-closed，不弹第二份人工许可。"""
        arbiter = get_decision_arbiter()
        assert (
            arbiter.begin_submit(
                "research_observer", "d-1", execution_id="e-1", round_id="r-1", has_open_modal_dialog=False
            )
            is None
        )
        try:
            assert await vm._request_egress_ack("preview", "deepseek") is False
            assert vm.state.pending_egress_ack_preview == ""
        finally:
            arbiter.end_submit("research_observer")

    @pytest.mark.asyncio
    async def test_pending_egress_ack_blocks_research_decision_until_resolved(self, vm):
        """旧确认在途时统一决定被拒绝；结算后许可槽位释放。"""
        task = asyncio.create_task(vm._request_egress_ack("preview", "deepseek"))
        await asyncio.sleep(0)
        arbiter = get_decision_arbiter()
        assert (
            arbiter.begin_submit(
                "research_observer", "d-1", execution_id="e-1", round_id="r-1", has_open_modal_dialog=False
            )
            == REFUSAL_OWNER_CONFLICT
        )
        vm.resolve_ai_egress_ack(False)
        assert await task is False
        assert (
            arbiter.begin_submit(
                "research_observer", "d-1", execution_id="e-1", round_id="r-1", has_open_modal_dialog=False
            )
            is None
        )
        arbiter.end_submit("research_observer")


class TestDisposeSettlesPendingAckFutures:
    """D09-06: dispose 以 fail-closed(False) 结算挂起的运行期确认 Future。

    策略任务由全局 TaskManager 运行（不在 ``_background_tasks`` 内），dispose 仅
    释放仲裁槽位会让协程永远等待已销毁对话框的点击，持续占用 TaskManager 槽位。
    """

    @pytest.mark.asyncio
    async def test_dispose_settles_pending_egress_ack_and_releases_permit(self, vm):
        task = asyncio.create_task(vm._request_egress_ack("preview", "deepseek"))
        await asyncio.sleep(0)
        arbiter = get_decision_arbiter()
        assert arbiter.owner == vm._runtime_ack_owner("egress")

        vm.dispose()

        assert await asyncio.wait_for(task, timeout=1.0) is False
        assert vm._egress_ack_future is None
        assert arbiter.owner is None

    @pytest.mark.asyncio
    async def test_dispose_settles_pending_unpriced_ack_and_releases_permit(self, vm):
        task = asyncio.create_task(vm._request_unpriced_ack())
        await asyncio.sleep(0)
        arbiter = get_decision_arbiter()
        assert arbiter.owner == vm._runtime_ack_owner("unpriced")

        vm.dispose()

        assert await asyncio.wait_for(task, timeout=1.0) is False
        assert vm._unpriced_ack_future is None
        assert arbiter.owner is None

    @pytest.mark.asyncio
    async def test_ack_requests_after_dispose_fail_closed_without_arming(self, vm):
        """dispose 后再请求确认不得重新挂起（state/对话框均已销毁）。"""
        vm.dispose()

        assert await vm._request_egress_ack("preview", "deepseek") is False
        assert await vm._request_unpriced_ack() is False
        assert vm._egress_ack_future is None
        assert vm._unpriced_ack_future is None
        assert get_decision_arbiter().owner is None

    def test_settle_helper_keeps_already_done_future_result(self):
        """已结算 Future 不被 fail-closed 覆盖（dispose 与点击竞态先到为准）。"""
        from ui.viewmodels.ai_stream_mixin import _settle_ack_future_fail_closed

        loop = asyncio.new_event_loop()
        try:
            future = loop.create_future()
            future.set_result(True)
            _settle_ack_future_fail_closed(future)
            assert future.result() is True
        finally:
            loop.close()

    def test_settle_skips_non_future_and_closed_loop(self, vm):
        """非 Future 字段跳过；Future 所属 loop 已关闭时跳过（不投递、不结算）。"""
        vm._egress_ack_future = object()
        closed_loop = asyncio.new_event_loop()
        closed_future = closed_loop.create_future()
        closed_loop.close()
        vm._unpriced_ack_future = closed_future

        vm._settle_pending_runtime_ack_futures()

        assert vm._egress_ack_future is None
        assert vm._unpriced_ack_future is None
        assert closed_future.done() is False

    def test_settle_without_running_loop_dispatches_to_future_loop(self, vm):
        """无运行中 loop 时经 call_soon_threadsafe 投递到 Future 所属 loop 结算。"""
        other_loop = asyncio.new_event_loop()
        try:
            future = other_loop.create_future()
            vm._egress_ack_future = future

            vm._settle_pending_runtime_ack_futures()

            assert vm._egress_ack_future is None
            other_loop.run_until_complete(asyncio.sleep(0))
            assert future.done() is True
            assert future.result() is False
        finally:
            other_loop.close()

    def test_settle_skips_future_when_loop_unavailable(self, vm):
        """Future.get_loop() 抛 RuntimeError（loop 已不可用）时跳过结算。"""
        broken = MagicMock(spec=asyncio.Future)
        broken.done.return_value = False
        broken.get_loop.side_effect = RuntimeError("loop gone")
        vm._egress_ack_future = broken

        vm._settle_pending_runtime_ack_futures()

        assert vm._egress_ack_future is None


# --- UIR-F07-001: 运行配置在提交时刻冻结（提交后编辑不得影响已提交任务）---


async def _drive_run_with_edit_during_pause(vm, *, submitted: bool, edited_to: bool) -> tuple[list, dict, dict]:
    """提交 ``exclude_st=submitted`` 的筛选，在被 Event 暂停的数据准备期间把草稿改为
    ``edited_to``，返回 (两次数据获取收到的 exclude_st 列表, 策略收到的 context, save_results kwargs)。

    首次 ``get_strategy_data`` 返回空 dict 以触发 ``init_data`` 重试分支（覆盖两次调用）。
    """
    import datetime as dt
    from unittest.mock import AsyncMock

    from services.task_manager import TaskManager

    captured: dict = {}

    class _RecordingStrategy:
        name_key = "strategy_test"
        requires_fundamental_coverage = False

        def filter(self, ctx):
            captured["context"] = ctx
            return pd.DataFrame({"ts_code": ["S.SZ", "N.SZ"], "name": ["ST股", "正常股"]})

    vm.strategy_mgr.get_strategy.return_value = _RecordingStrategy()

    valid_ctx = {
        "screening_data": pd.DataFrame({"ts_code": ["S.SZ", "N.SZ"]}),
        "trade_date": dt.date(2026, 7, 29),
    }
    calls: list = []

    async def _get_strategy_data(*, exclude_st=True):
        calls.append(exclude_st)
        return {} if len(calls) == 1 else valid_ctx

    vm.data_processor.get_strategy_data = _get_strategy_data
    vm.data_processor.init_data = AsyncMock()

    save_kwargs: dict = {}

    async def _save(*args, **kwargs):
        save_kwargs.update(kwargs)
        return 2

    vm.review_mgr.save_results = _save

    # 用 Event 暂停懒初始化/数据准备，模拟「提交后、任务等待期间」用户编辑草稿。
    gate = asyncio.Event()

    async def _ensure():
        await gate.wait()
        return vm.data_processor

    vm._ensure_processor = _ensure

    holder, _sync_submit = _build_sync_submit_task_holder()
    with (
        patch.object(TaskManager, "submit_task", side_effect=_sync_submit),
        patch.object(TaskManager, "update_progress"),
    ):
        vm.set_exclude_st(submitted)
        await vm.run_strategy("test_strategy", exclude_st=vm.state.exclude_st)
        assert holder.task is not None
        await asyncio.sleep(0)  # 让 _execute_screening 运行至 gate.wait()
        vm.set_exclude_st(edited_to)  # 运行中编辑草稿
        gate.set()
        await holder.task

    return calls, captured["context"], save_kwargs


class TestRunConfigFrozenAtSubmit:
    """UIR-F07-001: 本次运行的 exclude_st 只在提交时确定，运行中编辑不影响已提交任务。"""

    @pytest.mark.asyncio
    async def test_false_submitted_true_edited_still_uses_false(self, vm):
        """提交 exclude_st=False，运行中改 True：数据准备/策略/快照仍全为 False，草稿保持 True。"""
        calls, context, save_kwargs = await _drive_run_with_edit_during_pause(vm, submitted=False, edited_to=True)
        # 两次数据获取（含 init_data 重试分支）均收到提交时刻的 False
        assert calls == [False, False]
        # 策略 context 与提交一致
        assert context["exclude_st"] is False
        # 本次运行快照以独立全局配置子对象记录冻结值
        assert save_kwargs["params_snapshot"]["global_config"] == {"exclude_st": False}
        # 运行中编辑只影响草稿，不影响已提交任务
        assert vm.state.exclude_st is True

    @pytest.mark.asyncio
    async def test_true_submitted_false_edited_still_uses_true(self, vm):
        """反方向：提交 exclude_st=True，运行中改 False：仍全为 True，草稿保持 False。"""
        calls, context, save_kwargs = await _drive_run_with_edit_during_pause(vm, submitted=True, edited_to=False)
        assert calls == [True, True]
        assert context["exclude_st"] is True
        assert save_kwargs["params_snapshot"]["global_config"] == {"exclude_st": True}
        assert vm.state.exclude_st is False

    @pytest.mark.asyncio
    async def test_new_run_after_edit_uses_new_value(self, vm):
        """冻结只作用于单次运行：编辑后新提交的任务才使用新值。"""
        calls_first, context_first, _ = await _drive_run_with_edit_during_pause(vm, submitted=False, edited_to=True)
        assert calls_first == [False, False]
        assert context_first["exclude_st"] is False

        # 释放上次运行占用（该测试未触发 TaskManager 终态订阅），再以新值提交
        vm._on_tasks_updated([])
        calls_second, context_second, save_second = await _drive_run_with_edit_during_pause(
            vm, submitted=True, edited_to=True
        )
        assert calls_second == [True, True]
        assert context_second["exclude_st"] is True
        assert save_second["params_snapshot"]["global_config"] == {"exclude_st": True}


class TestScreeningLifecycleAndBuffer:
    """D3-11: 运行生命周期独立于 loading、flush 尊重排序列、历史往返缓冲合并。"""

    @pytest.mark.asyncio
    async def test_run_start_sets_is_screening_and_finish_clears(self, vm):
        """运行入口置 is_screening=True；结束路径释放后复位 False。"""
        _configure_strategy(vm)
        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.submit_task = MagicMock(return_value="t1")
            await vm.run_strategy("k", save_results=False)

        assert vm.state.is_screening is True
        changes = vm._finish_run_loading(vm._run_loading_owner)
        assert changes["is_screening"] is False
        vm._set_state(**changes)
        assert vm.state.is_screening is False

    def test_sort_loading_release_does_not_clear_is_screening(self, vm):
        """排序/历史加载抢占并释放 loading 时，运行生命周期 is_screening 不受影响。"""
        vm._set_state(loading=True, is_screening=True)
        sort_token = vm._begin_loading_operation()
        vm._reset_loading_if_owner(sort_token)

        assert vm.state.loading is False
        assert vm.state.is_screening is True

    @pytest.mark.asyncio
    async def test_flush_respects_user_sort_column(self, vm):
        """已选排序列时，流式 flush 不得固定按 ai_score 重排回退用户排序。"""
        vm._full_results = pd.DataFrame({"name": ["A", "B"], "ai_score": [10.0, 20.0], "pct_chg": [5.0, 1.0]})
        vm._set_state(sort_column="pct_chg", sort_ascending=True)
        vm._ai_buffer.append({"name": "C", "ai_score": 99.0, "pct_chg": 0.5})

        await vm._flush_ai_buffer()

        assert list(vm._full_results["name"]) == ["C", "B", "A"]

    @pytest.mark.asyncio
    async def test_flush_defaults_to_ai_score_without_user_sort(self, vm):
        """未选排序列时保持原「ai_score 降序置顶」展示。"""
        vm._full_results = pd.DataFrame({"name": ["A"], "ai_score": [10.0]})
        vm._ai_buffer.append({"name": "B", "ai_score": 90.0})

        await vm._flush_ai_buffer()

        assert list(vm._full_results["name"]) == ["B", "A"]

    def test_switch_to_realtime_merges_inflight_and_discarded(self, vm):
        """切回实时合并快照缓冲 + HISTORY 期间在途缓冲 + 已 flush 的 discarded。"""
        vm._full_results = pd.DataFrame({"name": ["A"]})
        vm._ai_buffer = [{"ts_code": "000001.SZ", "name": "A", "ai_score": 1}]
        vm.switch_to_history()
        vm._ai_buffer.append({"ts_code": "000002.SZ", "name": "B", "ai_score": 2})
        vm._discarded_buffer.append({"ts_code": "000003.SZ", "name": "C", "ai_score": 3})

        vm.switch_to_realtime()

        assert [r["ts_code"] for r in vm._ai_buffer] == ["000001.SZ", "000003.SZ", "000002.SZ"]
        assert vm._discarded_buffer == []

    def test_switch_to_realtime_dedup_same_run_ts_code(self, vm):
        """同 (run_id, ts_code) 仅保留最新一行（幂等，不重复追加）。"""
        vm._full_results = pd.DataFrame({"name": ["A"]})
        vm._ai_buffer = [{"run_id": "r1", "ts_code": "000001.SZ", "ai_score": 1}]
        vm.switch_to_history()
        vm._ai_buffer.append({"run_id": "r1", "ts_code": "000001.SZ", "ai_score": 9})

        vm.switch_to_realtime()

        assert len(vm._ai_buffer) == 1
        assert vm._ai_buffer[0]["ai_score"] == 9
