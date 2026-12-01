"""ScreenerViewModel UX-2.3 单股重试机制单元测试。

覆盖：
1. _on_card_error: 失败卡片标记 error 状态
2. retry_single_stock: 防抖/策略一致性/无 context/成功/异常/CancelledError/无 retry_single
3. schedule_retry: 重试中跳过/无 loop 跳过/正常创建 task
4. select_strategy 在重试中：取消重试任务 + 清空上下文
5. D16-001: 重试结果就地替换既有行（失败/否决/重复行收敛/取消与切策略隔离）

测试范式参考 test_screener_view_model.py (vm fixture + patch 依赖)。
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from ui.viewmodels.screener_view_model import ScreenerViewModel, StreamCard

pytestmark = pytest.mark.unit


# --- Fixtures ---


@pytest.fixture
def vm():
    """ScreenerViewModel with mocked dependencies."""
    with (
        patch("ui.viewmodels.screener_view_model.DataProcessor"),
        patch("ui.viewmodels.screener_view_model.StrategyManager"),
        patch("ui.viewmodels.screener_view_model.ReviewManager"),
    ):
        return ScreenerViewModel()


def _make_analyzing_card(name: str = "贵州茅台") -> StreamCard:
    """构造 is_analyzing=True 的占位卡。"""
    return StreamCard(name=name, is_analyzing=True)


def _make_error_card(name: str = "贵州茅台", error: str = "timeout") -> StreamCard:
    """构造 error 状态的卡片。"""
    return StreamCard(name=name, error=error, is_analyzing=False)


# ============================================================================
# 1. _on_card_error
# ============================================================================


class TestOnCardError:
    """_on_card_error: 失败卡片标记 error 状态，is_analyzing=False。"""

    def test_marks_analyzing_card_as_error(self, vm):
        """is_analyzing=True 的卡片 → error=传入消息, is_analyzing=False。"""
        vm._set_state(stream_cards=(_make_analyzing_card("贵州茅台"),))
        vm._on_card_error("贵州茅台", "LLM timeout")
        card = vm.state.stream_cards[0]
        assert card.error == "LLM timeout"
        assert card.is_analyzing is False

    def test_does_not_touch_non_analyzing_card(self, vm):
        """is_analyzing=False 的卡片 → 不变（避免覆盖已完成卡片）。"""
        card = StreamCard(name="贵州茅台", content="已有结果", is_analyzing=False)
        vm._set_state(stream_cards=(card,))
        vm._on_card_error("贵州茅台", "err")
        # 不变
        assert vm.state.stream_cards[0].error is None
        assert vm.state.stream_cards[0].content == "已有结果"

    def test_missing_card_is_noop(self, vm):
        """目标卡片不存在 → 不抛异常，state 不变。"""
        vm._set_state(stream_cards=(_make_analyzing_card("其他股票"),))
        vm._on_card_error("不存在", "err")
        assert len(vm.state.stream_cards) == 1
        assert vm.state.stream_cards[0].name == "其他股票"


# ============================================================================
# 2. retry_single_stock
# ============================================================================


class TestRetrySingleStock:
    """retry_single_stock: 防抖/策略一致性/无 context/成功/异常/CancelledError。"""

    def test_debounce_rejects_when_already_retrying(self, vm):
        """_retrying=True → 直接返回，不调用策略。"""
        vm._retrying = True
        vm._last_ai_context = {"on_result": lambda r: None}
        vm._last_strategy_key = "strategy_x"
        vm._set_state(selected_strategy="strategy_x")

        # 不应抛异常，不应调用策略
        asyncio.run(vm.retry_single_stock("贵州茅台"))
        # 验证没有创建任何卡片变更
        assert vm._retrying is True

    def test_strategy_mismatch_shows_warning(self, vm):
        """_last_strategy_key != state.selected_strategy → warning 状态。"""
        vm._retrying = False
        vm._last_ai_context = {"on_result": lambda r: None}
        vm._last_strategy_key = "old_strategy"
        vm._set_state(selected_strategy="new_strategy")

        asyncio.run(vm.retry_single_stock("贵州茅台"))
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "ai_retry_strategy_changed"
        assert vm.state.status_color == "warning"
        # 没有进入重试状态
        assert vm._retrying is False
        assert vm.state.is_retrying is False

    def test_no_last_ai_context_returns_early(self, vm):
        """_last_ai_context=None → 直接返回，不进入重试。"""
        vm._retrying = False
        vm._last_ai_context = None
        vm._last_strategy_key = "strategy_x"
        vm._set_state(selected_strategy="strategy_x")

        asyncio.run(vm.retry_single_stock("贵州茅台"))
        assert vm._retrying is False
        assert vm.state.is_retrying is False

    def test_success_calls_strategy_retry_single(self, vm):
        """成功路径：调用 strategy.retry_single(name, context)。"""
        # 准备 state：一张失败卡片
        vm._set_state(
            stream_cards=(_make_error_card("贵州茅台", "timeout"),),
            selected_strategy="strategy_x",
        )
        vm._last_ai_context = {"on_result": lambda r: None}
        vm._last_strategy_key = "strategy_x"

        # 用真实 async 函数 + 调用记录，避免 AsyncMock 产生未 await 的 coroutine
        call_records: list[tuple] = []

        async def _record_retry_single(*args, **kwargs):
            call_records.append((args, kwargs))

        strategy = MagicMock()
        strategy.retry_single = _record_retry_single
        strategy.has_retry_single = True  # hasattr 检查
        vm.strategy_mgr.get_strategy.return_value = strategy

        asyncio.run(vm.retry_single_stock("贵州茅台"))

        # 验证策略被调用
        assert len(call_records) == 1
        args, kwargs = call_records[0]
        assert args[0] == "贵州茅台"
        # retry_context 含 strategy_key 透传
        assert args[1]["strategy_key"] == "strategy_x"
        # _task_id=None 不关联 TaskManager
        assert args[1]["_task_id"] is None
        # 重试状态已清理
        assert vm._retrying is False
        assert vm.state.is_retrying is False
        # 失败卡片已转为重试中占位卡（error=None, is_analyzing=True）
        card = vm.state.stream_cards[0]
        assert card.error is None
        assert card.is_analyzing is True

    def test_strategy_exception_shows_error_status(self, vm):
        """A-1: 策略抛异常 → 卡片恢复 error 状态 + status_bar error，重试状态清理。"""
        vm._set_state(
            stream_cards=(_make_error_card("贵州茅台", "old error"),),
            selected_strategy="strategy_x",
        )
        vm._last_ai_context = {"on_result": lambda r: None}
        vm._last_strategy_key = "strategy_x"

        # 用真实 async 函数代替 AsyncMock(side_effect=Exception)，避免
        # AsyncMock 异常路径产生未 await 的 coroutine (RuntimeWarning)
        async def _raise_runtime(*args, **kwargs):
            raise RuntimeError("network down")

        strategy = MagicMock()
        strategy.retry_single = _raise_runtime
        vm.strategy_mgr.get_strategy.return_value = strategy

        asyncio.run(vm.retry_single_stock("贵州茅台"))

        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "ai_retry_failed"
        assert vm.state.status_color == "error"
        assert vm._retrying is False
        assert vm.state.is_retrying is False
        # A-1: 卡片应恢复为 error 状态（非 is_analyzing=True 假死）
        card = vm.state.stream_cards[0]
        assert card.is_analyzing is False
        assert card.error is not None  # 异常消息经 DataSanitizer 脱敏后写入

    def test_cancelled_error_propagates_r2(self, vm):
        """R2: CancelledError 必须重新抛出，不被吞没。"""
        vm._set_state(
            stream_cards=(_make_error_card("贵州茅台"),),
            selected_strategy="strategy_x",
        )
        vm._last_ai_context = {"on_result": lambda r: None}
        vm._last_strategy_key = "strategy_x"

        # 用真实 async 函数代替 AsyncMock(side_effect=CancelledError)，避免
        # AsyncMock 异常路径产生未 await 的 coroutine (RuntimeWarning)
        async def _raise_cancelled(*args, **kwargs):
            raise asyncio.CancelledError()

        strategy = MagicMock()
        strategy.retry_single = _raise_cancelled
        vm.strategy_mgr.get_strategy.return_value = strategy

        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion state cleanup verified below
            asyncio.run(vm.retry_single_stock("贵州茅台"))

        # finally 仍清理重试状态
        assert vm._retrying is False
        assert vm.state.is_retrying is False

    def test_strategy_without_retry_single_keeps_error_card(self, vm):
        """R1-6: 策略无 retry_single 方法 → 卡片保持 error 状态，不转为 analyzing。"""
        vm._set_state(
            stream_cards=(_make_error_card("贵州茅台"),),
            selected_strategy="strategy_x",
        )
        vm._last_ai_context = {"on_result": lambda r: None}
        vm._last_strategy_key = "strategy_x"

        # 策略对象没有 retry_single 属性
        strategy = MagicMock(spec=[])
        vm.strategy_mgr.get_strategy.return_value = strategy

        asyncio.run(vm.retry_single_stock("贵州茅台"))

        assert vm._retrying is False
        assert vm.state.is_retrying is False
        # R1-6: 卡片保持 error 状态（未被转为 is_analyzing=True）
        card = vm.state.stream_cards[0]
        assert card.is_analyzing is False
        assert card.error == "timeout"


# ============================================================================
# 3. schedule_retry
# ============================================================================


class TestScheduleRetry:
    """schedule_retry: 同步签名，内部 loop.create_task 提交。"""

    def test_retrying_skips_scheduling(self, vm):
        """_retrying=True → 直接返回，不创建 task。"""
        vm._retrying = True
        loop = MagicMock(spec=asyncio.AbstractEventLoop)
        vm._main_loop = loop

        vm.schedule_retry("贵州茅台")

        loop.create_task.assert_not_called()
        assert len(vm._background_tasks) == 0

    def test_no_loop_skips_scheduling(self, vm):
        """无事件循环 → 静默返回（测试环境/disposed）。"""
        vm._retrying = False
        vm._main_loop = None

        vm.schedule_retry("贵州茅台")

        assert len(vm._background_tasks) == 0

    def test_disposed_skips_scheduling(self, vm):
        """_disposed=True → _get_loop_or_none 返回 None，静默跳过。"""
        vm._retrying = False
        vm._disposed = True
        loop = MagicMock(spec=asyncio.AbstractEventLoop)
        loop.is_running.return_value = True
        vm._main_loop = loop

        vm.schedule_retry("贵州茅台")

        assert len(vm._background_tasks) == 0

    def test_normal_scheduling_creates_task(self, vm):
        """正常路径：创建 task 加入 _background_tasks。

        用 mock loop 避免 _get_loop_or_none 的 is_running() 检查（新创建的
        事件循环 is_running() 返回 False 会被判定为不可用）。
        schedule_retry 内部调用 retry_single_stock(name) 产生 coroutine 传给
        loop.create_task；loop 是 mock 不会真正调度，需手动 close(coroutine)
        避免 "coroutine never awaited" RuntimeWarning。
        """
        vm._retrying = False

        mock_task = MagicMock(spec=asyncio.Task)

        def _create_task_and_close_coro(coro):
            coro.close()  # 避免未 await 的 coroutine 警告
            return mock_task

        mock_loop = MagicMock(spec=asyncio.AbstractEventLoop)
        mock_loop.create_task.side_effect = _create_task_and_close_coro

        with patch.object(vm, "_get_loop_or_none", return_value=mock_loop):
            vm.schedule_retry("贵州茅台")

        mock_loop.create_task.assert_called_once()  # noqa: weak-assertion coroutine closed in side_effect, args unverifiable
        assert mock_task in vm._background_tasks
        # done_callback 已注册（验证回调函数为 _on_background_task_done）
        mock_task.add_done_callback.assert_called_once_with(vm._on_background_task_done)


# ============================================================================
# 4. select_strategy 在重试中
# ============================================================================


class TestSelectStrategyDuringRetry:
    """重试中切换策略：取消重试任务 + 清空上下文。"""

    def test_cancels_retry_task_on_strategy_switch(self, vm):
        """_retrying=True 时切换策略 → 仅取消重试 task（_retry_task），清空上下文。"""
        vm._retrying = True
        vm._last_ai_context = {"on_result": lambda r: None}
        vm._last_strategy_key = "old_strategy"

        # Mock 一个进行中的重试 task
        retry_task = MagicMock(spec=asyncio.Task)
        retry_task.done.return_value = False
        vm._retry_task = retry_task

        vm.select_strategy("new_strategy")

        retry_task.cancel.assert_called_once()  # noqa: weak-assertion cancel() takes no args, strongest assertion
        assert vm._retrying is False
        assert vm._last_ai_context is None
        assert vm._last_strategy_key is None
        assert vm.state.is_retrying is False
        assert vm.state.selected_strategy == "new_strategy"

    def test_strategy_switch_cancels_retry_terminates_placeholder_card(self, vm):
        """P1-1: 重试中切换策略取消重试 task 后，占位卡被终结为 error 态（否则 is_analyzing 假死）。"""
        vm._retrying = True
        vm._retrying_name = "贵州茅台"
        vm._retrying_prev_error = "原始错误"
        vm._last_ai_context = {"on_result": lambda r: None}
        vm._last_strategy_key = "old_strategy"

        retry_task = MagicMock(spec=asyncio.Task)
        retry_task.done.return_value = False
        vm._retry_task = retry_task

        # 占位卡处于 is_analyzing=True（重试中）
        vm._set_state(stream_cards=(_make_analyzing_card("贵州茅台"),))

        vm.select_strategy("new_strategy")

        retry_task.cancel.assert_called_once()  # noqa: weak-assertion cancel() 无参数，确认被精确调用一次即可
        card = vm.state.stream_cards[0]
        assert card.name == "贵州茅台"
        assert card.is_analyzing is False  # 不再假死
        assert card.error == "原始错误"  # 还原为原始错误文案（VM 不感知 locale）
        assert vm._retrying_name is None
        assert vm.state.selected_strategy == "new_strategy"

    def test_only_cancels_retry_task_not_other_background_tasks(self, vm):
        """_retrying=True 时切换策略 → 不触碰其它后台任务（P0-2 范围收敛）。"""
        vm._retrying = True
        vm._last_ai_context = {"on_result": lambda r: None}
        vm._last_strategy_key = "old_strategy"

        # 重试 task + 一个无关后台任务（如 persist_splitter_width）
        retry_task = MagicMock(spec=asyncio.Task)
        retry_task.done.return_value = False
        vm._retry_task = retry_task
        other_task = MagicMock(spec=asyncio.Task)
        other_task.done.return_value = False
        vm._background_tasks.add(other_task)

        vm.select_strategy("new_strategy")

        retry_task.cancel.assert_called_once()  # noqa: weak-assertion cancel() 无参数，确认被精确调用一次即可
        other_task.cancel.assert_not_called()  # 无关后台任务不被取消
        assert vm._retry_task is None

    def test_no_cancel_when_not_retrying(self, vm):
        """_retrying=False 时切换策略 → 不触碰 _retry_task / 其它后台任务。"""
        vm._retrying = False
        task = MagicMock(spec=asyncio.Task)
        vm._retry_task = task
        vm._background_tasks.add(task)

        vm.select_strategy("new_strategy")

        task.cancel.assert_not_called()
        assert vm.state.selected_strategy == "new_strategy"

    def test_dispose_clears_retry_state(self, vm):
        """dispose 清空 _last_ai_context / _last_strategy_key / _retrying (P2-2)。"""
        vm._retrying = True
        vm._last_ai_context = {"on_result": lambda r: None}
        vm._last_strategy_key = "strategy_x"

        vm.dispose()

        assert vm._retrying is False
        assert vm._last_ai_context is None
        assert vm._last_strategy_key is None


class TestCancelRetry:
    """cancel_retry 独立取消重试并恢复状态。"""

    def test_cancel_retry_noop_when_not_retrying(self, vm):
        vm._retrying = False
        vm.cancel_retry()
        assert vm._retrying is False

    def test_cancel_retry_cancels_task_and_resets_card(self, vm):
        vm._retrying = True
        vm._retrying_name = "贵州茅台"
        vm._retrying_prev_error = "网络超时"
        task = MagicMock(spec=asyncio.Task)
        task.done.return_value = False
        vm._retry_task = task
        vm._set_state(stream_cards=(_make_analyzing_card("贵州茅台"),), is_retrying=True)

        vm.cancel_retry()

        task.cancel.assert_called_once_with()
        assert vm._retry_task is None
        assert vm._retrying is False
        assert vm._retrying_name is None
        assert vm.state.is_retrying is False
        card = vm.state.stream_cards[0]
        assert card.is_analyzing is False
        assert card.error == "网络超时"


class TestSwitchToHistoryDuringRetry:
    """switch_to_history 触发时取消重试任务，避免切回后卡片假死。"""

    def test_switch_to_history_cancels_ongoing_retry(self, vm):
        vm._retrying = True
        vm._retrying_name = "贵州茅台"
        vm._retrying_prev_error = "超时"
        task = MagicMock(spec=asyncio.Task)
        task.done.return_value = False
        vm._retry_task = task
        vm._set_state(stream_cards=(_make_analyzing_card("贵州茅台"),), is_retrying=True)

        vm.switch_to_history()

        task.cancel.assert_called_once_with()
        assert vm._retry_task is None
        assert vm._retrying is False
        assert vm.state.mode == "HISTORY"


# ============================================================================
# 5. D16-001: 重试结果就地替换既有行
# ============================================================================


def _result_row(
    ts_code: str,
    name: str,
    ai_status: str,
    ai_score: float | None,
    ai_reason: str = "",
) -> dict:
    """构造结果表行（含 AI 结论列，与 _build_result_row 输出同构）。"""
    return {
        "ts_code": ts_code,
        "name": name,
        "ai_status": ai_status,
        "ai_score": ai_score,
        "ai_reason": ai_reason,
        "thinking": "",
    }


def _prepare_retry_table(vm, rows: list[dict], name: str = "平安银行") -> None:
    """构造含 A 成功 / B 失败的权威结果表 + B 的失败卡片与重试上下文。"""
    vm._full_results = pd.DataFrame(rows)
    vm._update_pagination()
    vm._set_state(stream_cards=(_make_error_card(name, "timeout"),), selected_strategy="strategy_x")
    vm._last_ai_context = {"on_result": lambda r: None, "on_card_error": vm._on_card_error}
    vm._last_strategy_key = "strategy_x"


def _install_retry(vm, retry_impl) -> None:
    strategy = MagicMock()
    strategy.retry_single = retry_impl
    vm.strategy_mgr.get_strategy.return_value = strategy


class TestRetryResultRowReplacement:
    """D16-001: 重试结果就地替换原失败行；失败保留原行；迟到结果不改新表。"""

    @staticmethod
    def _base_rows() -> list[dict]:
        return [
            _result_row("600519.SH", "贵州茅台", "analyzed", 90.0),
            _result_row("000001.SZ", "平安银行", "failed", None),
        ]

    def test_success_replaces_failed_row_immediately(self, vm):
        """成功重试：原失败行被替换（非追加），失败-1/推荐+1，单次回调立即可见。"""
        _prepare_retry_table(vm, self._base_rows())
        retry_row = _result_row("000001.SZ", "平安银行", "analyzed", 77.0, "重试成功")

        async def _retry(_name, context):
            context["on_result"](retry_row)

        _install_retry(vm, _retry)
        asyncio.run(vm.retry_single_stock("平安银行"))

        df = vm._full_results
        assert df is not None
        assert len(df) == 2  # 原失败行被替换，而非 concat 追加
        assert df["ts_code"].is_unique
        bank = df.loc[df["ts_code"] == "000001.SZ"].iloc[0]
        assert bank["ai_status"] == "analyzed"
        assert float(bank["ai_score"]) == 77.0
        # 失败数 -1、推荐分区 +1；单次回调立即可见（不经批量缓冲/节流窗口）
        assert vm.state.ai_section_counts == (2, 0, 0)
        assert vm._ai_buffer == []
        card = vm.state.stream_cards[0]
        assert card.is_analyzing is False
        assert card.error is None
        assert "重试成功" in card.content
        # 导出与结果表同源，无重复行
        export_df = vm.get_export_data()
        assert export_df is not None
        assert len(export_df) == 2

    def test_rejected_result_moves_row_to_excluded(self, vm):
        """被否决：原失败行替换为 rejected，失败-1/排除+1，仍仅一行。"""
        _prepare_retry_table(vm, self._base_rows())
        retry_row = _result_row("000001.SZ", "平安银行", "rejected", 0.0, "明确否决")

        async def _retry(_name, context):
            context["on_result"](retry_row)

        _install_retry(vm, _retry)
        asyncio.run(vm.retry_single_stock("平安银行"))

        df = vm._full_results
        assert df is not None
        assert len(df) == 2
        bank = df.loc[df["ts_code"] == "000001.SZ"].iloc[0]
        assert bank["ai_status"] == "rejected"
        assert vm.state.ai_section_counts == (1, 1, 0)

    def test_failed_retry_keeps_original_row(self, vm):
        """重试仍失败：不产生结果行，原失败行与失败计数保持不变。"""
        _prepare_retry_table(vm, self._base_rows())

        async def _retry(_name, context):
            context["on_card_error"]("平安银行", "仍然失败")

        _install_retry(vm, _retry)
        asyncio.run(vm.retry_single_stock("平安银行"))

        df = vm._full_results
        assert df is not None
        assert len(df) == 2
        bank = df.loc[df["ts_code"] == "000001.SZ"].iloc[0]
        assert bank["ai_status"] == "failed"
        assert pd.isna(bank["ai_score"])
        assert vm.state.ai_section_counts == (1, 0, 1)
        card = vm.state.stream_cards[0]
        assert card.is_analyzing is False
        assert card.error == "仍然失败"

    def test_duplicate_rows_for_same_stock_collapse_to_one(self, vm):
        """旧缺陷已写入同股重复行时，重试成功后将重复行收敛为一行。"""
        rows = [
            _result_row("600519.SH", "贵州茅台", "analyzed", 90.0),
            _result_row("000001.SZ", "平安银行", "failed", None),
            _result_row("000001.SZ", "平安银行", "failed", None),  # 旧缺陷遗留
        ]
        _prepare_retry_table(vm, rows)
        retry_row = _result_row("000001.SZ", "平安银行", "analyzed", 66.0, "重试成功")

        async def _retry(_name, context):
            context["on_result"](retry_row)

        _install_retry(vm, _retry)
        asyncio.run(vm.retry_single_stock("平安银行"))

        df = vm._full_results
        assert df is not None
        assert len(df) == 2
        assert df["ts_code"].is_unique
        assert vm.state.ai_section_counts == (2, 0, 0)

    def test_cancel_retry_does_not_modify_table(self, vm):
        """取消重试：迟到结果不得修改结果表，卡片还原为原始错误态。"""
        _prepare_retry_table(vm, self._base_rows())
        retry_row = _result_row("000001.SZ", "平安银行", "analyzed", 77.0)

        async def _retry(_name, context):
            context["on_result"](retry_row)
            vm.cancel_retry()

        _install_retry(vm, _retry)
        asyncio.run(vm.retry_single_stock("平安银行"))

        df = vm._full_results
        assert df is not None
        assert len(df) == 2
        assert df.loc[df["ts_code"] == "000001.SZ"].iloc[0]["ai_status"] == "failed"
        assert vm.state.ai_section_counts == (1, 0, 1)
        assert vm.state.stream_cards[0].error == "timeout"

    def test_strategy_switch_during_retry_does_not_modify_new_table(self, vm):
        """切策略：重试上下文已清空，迟到结果不得修改结果表。"""
        _prepare_retry_table(vm, self._base_rows())
        retry_row = _result_row("000001.SZ", "平安银行", "analyzed", 77.0)

        async def _retry(_name, context):
            context["on_result"](retry_row)
            vm.select_strategy("other_strategy")

        _install_retry(vm, _retry)
        asyncio.run(vm.retry_single_stock("平安银行"))

        df = vm._full_results
        assert df is not None
        assert len(df) == 2
        assert df.loc[df["ts_code"] == "000001.SZ"].iloc[0]["ai_status"] == "failed"
        assert vm._last_strategy_key is None
        assert vm.state.selected_strategy == "other_strategy"

    def test_late_result_ignored_after_dataset_replaced(self, vm):
        """新运行已整体替换数据集（修订号推进）：旧重试不得改写新表。"""
        _prepare_retry_table(vm, self._base_rows())
        retry_row = _result_row("000001.SZ", "平安银行", "analyzed", 77.0)

        async def _retry(_name, context):
            context["on_result"](retry_row)
            # 模拟新运行的权威提交：整体替换结果表并推进数据集修订号
            vm._full_results = pd.DataFrame([_result_row("300750.SZ", "宁德时代", "analyzed", 85.0)])
            vm._dataset_revision += 1

        _install_retry(vm, _retry)
        asyncio.run(vm.retry_single_stock("平安银行"))

        df = vm._full_results
        assert df is not None
        assert len(df) == 1
        assert df.iloc[0]["ts_code"] == "300750.SZ"


# ============================================================================
# 6. D3-11: 重试成功以原批次身份幂等补写 screening_history
# ============================================================================


def _persist_meta(**overrides) -> dict:
    """构造原批次落库身份冻结元数据（默认「已落库、开启持久化、策略一致」）。"""
    meta = {
        "strategy_key": "strategy_x",
        "save_enabled": True,
        "persisted": True,
        "run_id": "run-1",
        "trade_date": "20260101",
        "params_snapshot": {"p": 1},
        "exec_warnings": None,
        "learning_meta": None,
    }
    meta.update(overrides)
    return meta


class TestRetryBackfillPersist:
    """D3-11: 重试行真实替换到表内 + 原批次已落库时，以同 run_id 补写该行。"""

    _BASE_ROWS = [
        _result_row("600519.SH", "贵州茅台", "analyzed", 90.0),
        _result_row("000001.SZ", "平安银行", "failed", None),
    ]

    @staticmethod
    def _run_retry(vm, retry_row: dict) -> None:
        _prepare_retry_table(vm, TestRetryBackfillPersist._BASE_ROWS)

        async def _retry(_name, context):
            context["on_result"](retry_row)

        _install_retry(vm, _retry)
        vm.strategy_mgr.get_strategy.return_value.name_key = "strategy_test_name"
        asyncio.run(vm.retry_single_stock("平安银行"))

    def test_backfills_with_frozen_identity(self, vm):
        """同 run_id / trade_date / 策略名补写，且 df 仅含该重试行。"""
        vm._last_run_persist = _persist_meta()
        vm.review_mgr.save_results = AsyncMock(return_value=1)
        retry_row = _result_row("000001.SZ", "平安银行", "analyzed", 77.0, "重试成功")

        self._run_retry(vm, retry_row)

        vm.review_mgr.save_results.assert_awaited_once()
        call = vm.review_mgr.save_results.await_args_list[-1]
        assert call.args[0] == "strategy_test_name"
        assert call.kwargs["run_id"] == "run-1"
        assert call.kwargs["trade_date"] == "20260101"
        assert call.kwargs["params_snapshot"] == {"p": 1}
        assert list(call.args[1]["ts_code"]) == ["000001.SZ"]
        assert float(call.args[1]["ai_score"].iloc[0]) == 77.0

    def test_backfill_carries_learning_meta_column(self, vm):
        """原批次学习元数据随补写保留（BT-03：不丢可信度元数据）。"""
        vm._last_run_persist = _persist_meta(learning_meta={"samples": 3})
        vm.review_mgr.save_results = AsyncMock(return_value=1)
        retry_row = _result_row("000001.SZ", "平安银行", "analyzed", 77.0)

        self._run_retry(vm, retry_row)

        vm.review_mgr.save_results.assert_awaited_once()
        call = vm.review_mgr.save_results.await_args_list[-1]
        assert call.args[1]["learning_context_meta"].iloc[0] == {"samples": 3}

    def test_backfill_failure_does_not_break_retry(self, vm):
        """补写落库异常仅告警：重试结果仍在表内，不反转成功语义。"""
        vm._last_run_persist = _persist_meta()
        vm.review_mgr.save_results = AsyncMock(side_effect=RuntimeError("db down"))
        retry_row = _result_row("000001.SZ", "平安银行", "analyzed", 77.0)

        self._run_retry(vm, retry_row)

        df = vm._full_results
        assert isinstance(df, pd.DataFrame)
        assert df.loc[df["ts_code"] == "000001.SZ"].iloc[0]["ai_status"] == "analyzed"
        vm.review_mgr.save_results.assert_awaited_once()

    @pytest.mark.parametrize(
        "overrides",
        [
            {"persisted": False},
            {"save_enabled": False},
            {"strategy_key": "other_strategy"},
            {"trade_date": None},
            {"run_id": None},
        ],
    )
    def test_skips_when_precondition_not_met(self, vm, overrides):
        """未落库 / 未开持久化 / 策略不一致 / 身份缺失时不得补写。"""
        vm._last_run_persist = _persist_meta(**overrides)
        vm.review_mgr.save_results = AsyncMock(return_value=1)
        retry_row = _result_row("000001.SZ", "平安银行", "analyzed", 77.0)

        self._run_retry(vm, retry_row)

        vm.review_mgr.save_results.assert_not_awaited()

    def test_uses_identity_snapshot_when_meta_replaced_during_retry(self, vm):
        """重试 await 期间新运行替换落库元数据时，仍以原批次 run_id 补写。"""
        _prepare_retry_table(vm, self._BASE_ROWS)
        vm._last_run_persist = _persist_meta(run_id="run-old")
        vm.review_mgr.save_results = AsyncMock(return_value=1)
        retry_row = _result_row("000001.SZ", "平安银行", "analyzed", 77.0)

        async def _retry(_name, context):
            vm._last_run_persist = _persist_meta(run_id="run-new")
            context["on_result"](retry_row)

        _install_retry(vm, _retry)
        vm.strategy_mgr.get_strategy.return_value.name_key = "strategy_test_name"
        asyncio.run(vm.retry_single_stock("平安银行"))

        vm.review_mgr.save_results.assert_awaited_once()
        call = vm.review_mgr.save_results.await_args_list[-1]
        assert call.kwargs["run_id"] == "run-old"
