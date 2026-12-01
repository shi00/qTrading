import asyncio
import csv
import datetime
import io
import logging
import os
import tempfile
from collections.abc import Callable
from types import MappingProxyType
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
from openpyxl import load_workbook

from core.i18n import Message
from strategies.attribution import ATTRIBUTION_COLUMN
from ui.components.datatable2_table import next_sort_state
from ui.viewmodels.screener_view_model import (
    RealtimeSnapshot,
    ScreenerViewModel,
    StrategyDepRow,
    TASK_NAME_PREFIX,
)
from utils.thread_pool import TaskType

pytestmark = pytest.mark.unit


@pytest.fixture
def vm():
    model = ScreenerViewModel()
    model.data_processor = AsyncMock()
    model.strategy_mgr = MagicMock()
    model.review_mgr = AsyncMock()
    return model


def _row_vals(rows, col: str) -> list:
    """提取 current_page_rows 中每个 ScreenerRow 的指定列值 (改写 get_current_page_data)."""
    return [r.values[col] for r in rows]


class TestScreenerViewModelConstants:
    def test_task_name_prefix(self):
        assert TASK_NAME_PREFIX == "strategy_screening"


class TestScreenerViewModelInit:
    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_initial_state(self, mock_dp, mock_sm, mock_rm):
        vm = ScreenerViewModel()
        assert vm._full_results is None
        assert vm.state.page_no == 1
        assert vm.state.page_size == 50
        assert vm.state.total_pages == 0
        assert vm.state.total_items == 0
        assert vm.state.sort_column is None
        assert vm.state.sort_ascending is True

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_initial_mode_realtime(self, mock_dp, mock_sm, mock_rm):
        vm = ScreenerViewModel()
        assert vm.state.mode == "REALTIME"

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_ai_buffer_empty(self, mock_dp, mock_sm, mock_rm):
        vm = ScreenerViewModel()
        assert len(vm._ai_buffer) == 0

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_state_defaults(self, mock_dp, mock_sm, mock_rm):
        """VM 不再有回调属性；state 字段覆盖原回调承载的 UI 状态。"""
        vm = ScreenerViewModel()
        assert vm.state.loading is False
        assert vm.state.status_message is None
        assert vm.state.status_color == ""
        assert vm.state.logs == ()
        assert vm.state.task_unlocked is False
        assert vm.state.current_page_rows == ()


class TestScreenerViewModelSortState:
    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_sort_column_default_none(self, mock_dp, mock_sm, mock_rm):
        vm = ScreenerViewModel()
        assert vm.state.sort_column is None

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_sort_ascending_default_true(self, mock_dp, mock_sm, mock_rm):
        vm = ScreenerViewModel()
        assert vm.state.sort_ascending is True


class TestScreenerViewModelAiUpdateInterval:
    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_interval_value(self, mock_dp, mock_sm, mock_rm):
        vm = ScreenerViewModel()
        assert vm.AI_UPDATE_INTERVAL == 0.5


class TestScreenerViewModelExcludeSt:
    """SC-01: exclude_st 状态默认开启，set_exclude_st 幂等切换。"""

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_exclude_st_default_true(self, mock_dp, mock_sm, mock_rm):
        """SC-01 建议 3: 排除风险警示股为行业默认，UI 开关默认开启。"""
        vm = ScreenerViewModel()
        assert vm.state.exclude_st is True

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_set_exclude_st_toggles_state(self, mock_dp, mock_sm, mock_rm):
        vm = ScreenerViewModel()
        vm.set_exclude_st(False)
        assert vm.state.exclude_st is False
        vm.set_exclude_st(True)
        assert vm.state.exclude_st is True

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_set_exclude_st_idempotent_skips_notify(self, mock_dp, mock_sm, mock_rm):
        """同值重复调用不触发 _set_state（幂等，避免无意义重渲染）。"""
        vm = ScreenerViewModel()
        vm._notify = MagicMock()
        vm.set_exclude_st(True)
        vm._notify.assert_not_called()


class TestSortDirectionConsistency:
    @pytest.mark.asyncio
    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    async def test_sort_data_accepts_ascending_param(self, mock_dp, mock_sm, mock_rm):
        vm = ScreenerViewModel()
        vm._full_results = pd.DataFrame({"A": [3, 1, 2], "B": [1, 2, 3]})
        vm._set_state(sort_column="A", sort_ascending=True)

        with patch("ui.viewmodels.pagination_sorting_mixin.ThreadPoolManager") as mock_tpm:
            mock_tpm.return_value.run_async = AsyncMock(side_effect=lambda t, f, *a, **k: f(*a, **k))
            await vm.sort_data("A", ascending=False)

        assert vm.state.sort_ascending is False

    @pytest.mark.asyncio
    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    async def test_sort_data_ascending_default_toggles(self, mock_dp, mock_sm, mock_rm):
        vm = ScreenerViewModel()
        vm._full_results = pd.DataFrame({"A": [3, 1, 2], "B": [1, 2, 3]})
        vm._set_state(sort_column="A", sort_ascending=True)

        with patch("ui.viewmodels.pagination_sorting_mixin.ThreadPoolManager") as mock_tpm:
            mock_tpm.return_value.run_async = AsyncMock(side_effect=lambda t, f, *a, **k: f(*a, **k))
            await vm.sort_data("A")

        assert vm.state.sort_ascending is False

    @pytest.mark.asyncio
    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    async def test_vm_new_column_defaults_ascending(self, mock_dp, mock_sm, mock_rm):
        vm = ScreenerViewModel()
        vm._full_results = pd.DataFrame({"A": [3, 1, 2], "B": [1, 2, 3]})
        vm._set_state(sort_column="A", sort_ascending=False)

        with patch("ui.viewmodels.pagination_sorting_mixin.ThreadPoolManager") as mock_tpm:
            mock_tpm.return_value.run_async = AsyncMock(side_effect=lambda t, f, *a, **k: f(*a, **k))
            await vm.sort_data("B")

        assert vm.state.sort_ascending is True

    def test_paginated_table_new_column_defaults_ascending(self):
        # PaginatedTable 已声明式重写 (Phase B.3), 排序逻辑抽为纯函数 next_sort_state
        new_col, new_asc = next_sort_state("A", False, "B")
        assert new_col == "B"
        assert new_asc is True

    @pytest.mark.asyncio
    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    async def test_sort_data_atomic_frame_no_stale_intermediate(self, mock_dp, mock_sm, mock_rm):
        """第 3 轮对抗检视: sort_data 单帧原子化 — 消除「loading=False + 旧未排序切片」中间帧."""
        vm = ScreenerViewModel()
        vm._full_results = pd.DataFrame({"A": [3, 1, 2], "B": [1, 2, 3]})
        vm._update_pagination()
        assert _row_vals(vm.state.current_page_rows, "A") == [3, 1, 2]

        snapshots = []
        vm.subscribe(lambda s: snapshots.append(s))

        with patch("ui.viewmodels.pagination_sorting_mixin.ThreadPoolManager") as mock_tpm:
            mock_tpm.return_value.run_async = AsyncMock(side_effect=lambda t, f, *a, **k: f(*a, **k))
            await vm.sort_data("A", ascending=True)

        # 必须恰好 2 帧: 帧 0 进入 loading=True, 帧 1 原子产出排序结果 + loading=False
        assert len(snapshots) == 2
        assert snapshots[0].loading is True
        assert snapshots[1].loading is False
        assert snapshots[1].sort_column == "A"
        assert snapshots[1].sort_ascending is True
        assert snapshots[1].page_no == 1
        assert _row_vals(snapshots[1].current_page_rows, "A") == [1, 2, 3]


class TestScreenerViewModelDispose:
    def test_dispose_clears_large_references_and_state(self, vm):
        vm._full_results = pd.DataFrame({"ts_code": ["000001.SZ"]})
        vm._ai_buffer = [{"ts_code": "000001.SZ"}]
        vm._realtime_snapshot = RealtimeSnapshot(
            full_results=vm._full_results,
            page_no=vm.state.page_no,
            sort_column=None,
            sort_ascending=True,
            ai_buffer=[],
            stream_cards=(),
            stream_buffers={},
        )

        vm.dispose()

        assert vm._full_results is None
        assert vm._ai_buffer == []
        assert vm._realtime_snapshot is None
        # State reset to defaults
        assert vm.state.loading is False
        assert vm.state.page_no == 1
        assert vm.state.mode == "REALTIME"
        assert vm.state.logs == ()
        # R.2.6.2/R.2.6.3: 新增字段也需重置到默认值
        assert vm.state.strategy_desc is None
        assert vm.state.strategy_desc_color == "default"
        assert vm.state.status_message is None

    def test_dispose_clears_stream_buffers(self, vm):
        """P1-3: dispose 必须清空 _stream_buffers 防止资源泄漏。"""
        vm.start_stream_card("stock_1")
        assert len(vm._stream_buffers) == 1
        vm.dispose()
        assert len(vm._stream_buffers) == 0


class TestScreenerViewModelDisposeBackgroundTasks:
    """Task 4.2: dispose 后台任务清理 (done_callback + _disposed flag).

    覆盖 5 个 DoD:
    1. dispose 后延迟完成的任务不调用 subscriber
    2. 任务取消后最终从集合移除 (引用保留至 done callback)
    3. 后台任务异常被记录且无 'Task exception was never retrieved'
    4. CancelledError 继续传播 (R2)
    5. 反复 mount/unmount 不增长后台任务集合
    """

    def test_dispose_blocks_set_state_and_subscriber_calls(self, vm):
        """DoD #1: dispose 后 _set_state 不更新 state 也不调用 subscriber."""
        calls: list = []
        vm.subscribe(lambda s: calls.append(s))
        vm.dispose()
        # 模拟 dispose 后仍有 subscriber 被加入 (race / 防御)
        vm._subscribers.append(lambda s: calls.append("post-dispose"))
        original = vm.state
        vm._set_state(loading=True)
        assert vm.state == original  # state 未变
        assert calls == []  # subscriber 未被调用

    def test_dispose_clears_discarded_buffer(self, vm):
        """dispose 清空 _discarded_buffer 内存缓存."""
        vm._discarded_buffer = [{"item": 1}, {"item": 2}]
        vm.dispose()
        assert vm._discarded_buffer == []

    def test_max_log_cards_exports(self):
        """验证 MAX_LOG_CARDS 与 _MAX_LOG_CARDS 正常导出且对齐."""
        from ui.viewmodels.screener_types import MAX_LOG_CARDS, _MAX_LOG_CARDS
        from ui.viewmodels.screener_view_model import (
            MAX_LOG_CARDS as VM_MAX_LOG_CARDS,
            _MAX_LOG_CARDS as VM_UNDERSCORE_MAX_LOG_CARDS,
        )

        assert MAX_LOG_CARDS == 10
        assert _MAX_LOG_CARDS == 10
        assert VM_MAX_LOG_CARDS == 10
        assert VM_UNDERSCORE_MAX_LOG_CARDS == 10

    @pytest.mark.asyncio
    async def test_dispose_retains_task_reference_until_done_callback(self, vm):
        """DoD #2: dispose 取消任务但保留引用至 done callback 完成 (不立即 clear)."""

        async def long_running():
            await asyncio.sleep(10)

        loop = asyncio.get_running_loop()
        task = loop.create_task(long_running())
        vm._background_tasks.add(task)
        task.add_done_callback(vm._on_background_task_done)
        vm.dispose()
        # 立即检查: 任务已取消但引用仍保留 (未 clear)
        assert task in vm._background_tasks
        await asyncio.sleep(0.05)  # 让 cancel 传播 + done callback 触发
        assert task.cancelled()
        assert task not in vm._background_tasks  # done callback 移除

    @pytest.mark.asyncio
    async def test_background_task_exception_logged_and_retrieved(self, vm, caplog):
        """DoD #3: 后台任务异常被记录且 exception() 已读取 (无 'never retrieved')."""

        async def failing():
            raise RuntimeError("boom")

        loop = asyncio.get_running_loop()
        task = loop.create_task(failing())
        vm._background_tasks.add(task)
        task.add_done_callback(vm._on_background_task_done)
        with caplog.at_level(logging.ERROR):
            await asyncio.sleep(0.05)
        assert task.done()
        assert task not in vm._background_tasks  # done callback 移除
        assert any("boom" in r.message for r in caplog.records)
        # exception 已被读取 (不会触发 'Task exception was never retrieved')
        assert task.exception() is not None

    @pytest.mark.asyncio
    async def test_cancelled_task_not_logged_as_error(self, vm, caplog):
        """DoD #4: CancelledError 继续传播, 不被记录为 error (R2)."""

        async def long_running():
            await asyncio.sleep(10)

        loop = asyncio.get_running_loop()
        task = loop.create_task(long_running())
        vm._background_tasks.add(task)
        task.add_done_callback(vm._on_background_task_done)
        task.cancel()
        with caplog.at_level(logging.ERROR):
            await asyncio.sleep(0.05)
        assert task.cancelled()
        assert task not in vm._background_tasks  # done callback 移除
        # CancelledError 不被记录为 error
        assert not any(r.levelno >= logging.ERROR for r in caplog.records)

    @pytest.mark.asyncio
    async def test_repeated_mount_unmount_no_task_growth(self, vm):
        """DoD #5: 反复 mount/unmount 不增长后台任务集合."""

        async def long_running():
            await asyncio.sleep(10)

        for _ in range(3):
            loop = asyncio.get_running_loop()
            task = loop.create_task(long_running())
            vm._background_tasks.add(task)
            task.add_done_callback(vm._on_background_task_done)
            vm.dispose()
            await asyncio.sleep(0.05)  # 让 cancel + done callback 完成
            assert len(vm._background_tasks) == 0


class TestScreenerViewModelPagination:
    def test_pagination(self, vm):
        df = pd.DataFrame({"A": range(100)})
        vm._full_results = df
        vm._update_pagination()

        assert vm.state.total_items == 100
        assert vm.state.total_pages == 2

        assert vm.state.page_no == 1
        rows = vm.state.current_page_rows
        assert len(rows) == 50
        assert rows[0].values["A"] == 0

        vm.change_page(1)
        assert vm.state.page_no == 2
        rows = vm.state.current_page_rows
        assert len(rows) == 50
        assert rows[0].values["A"] == 50

        vm.change_page(1)
        assert vm.state.page_no == 2  # already at last page


class TestScreenerViewModelStockFilter:
    """UX-04 (P2-01): 股票代码过滤 — VM 层 ts_code 子串匹配 + 分页联动.

    覆盖: set_stock_filter 状态更新/幂等/分页重算、current_page_rows
    过滤切片、子串/大小写/字面量(regex=False)匹配语义、列缺失/空串跳过、
    尾随空格原值存储+匹配 strip、has_export_data 解耦。
    """

    _DF = pd.DataFrame(
        {
            "ts_code": ["000001.SZ", "600000.SH", "000002.SZ"],
            "name": ["平安银行", "浦发银行", "万科A"],
        }
    )

    def test_set_stock_filter_updates_state_and_pagination(self, vm):
        vm._full_results = self._DF.copy()
        vm._update_pagination()
        assert vm.state.total_items == 3
        assert vm.state.current_page_rows != ()

        vm.set_stock_filter("000001")

        assert vm.state.stock_filter == "000001"
        assert vm.state.page_no == 1
        assert vm.state.total_items == 1
        assert vm.state.total_pages == 1
        assert _row_vals(vm.state.current_page_rows, "ts_code") == ["000001.SZ"]

    def test_set_stock_filter_idempotent(self, vm):
        vm._full_results = self._DF.copy()
        notified = []
        vm.subscribe(lambda s: notified.append(s))
        vm.set_stock_filter("000001")
        # C2b H1 单帧原子 (M-1 修复): filter + 切片 + 分页元数据同一帧产出 → 1 次 notify
        assert len(notified) == 1

        vm.set_stock_filter("000001")  # 相同值: 幂等短路, 不触发额外 notify

        assert len(notified) == 1

    def test_get_current_page_rows_filtered(self, vm):
        vm._full_results = self._DF.copy()
        vm.set_stock_filter("000001")

        assert _row_vals(vm.state.current_page_rows, "ts_code") == ["000001.SZ"]

    def test_filter_partial_code_substring(self, vm):
        vm._full_results = self._DF.copy()
        vm.set_stock_filter("0002")  # 尾部子串 (非前缀): 000002.SZ 索引 2-5 命中

        assert _row_vals(vm.state.current_page_rows, "ts_code") == ["000002.SZ"]

    def test_filter_case_insensitive(self, vm):
        vm._full_results = self._DF.copy()
        vm.set_stock_filter("sz")

        assert set(_row_vals(vm.state.current_page_rows, "ts_code")) == {"000001.SZ", "000002.SZ"}

    def test_filter_regex_literal(self, vm):
        # 字面量匹配: "." 不作正则通配, "000001XSZ" 不应命中 "000001.SZ"
        vm._full_results = pd.DataFrame({"ts_code": ["000001.SZ", "000001XSZ"]})
        vm.set_stock_filter("000001.SZ")

        assert _row_vals(vm.state.current_page_rows, "ts_code") == ["000001.SZ"]

    def test_filter_missing_ts_code_column_noop(self, vm):
        vm._full_results = pd.DataFrame({"A": [1, 2, 3]})
        vm.set_stock_filter("000001")

        assert vm.state.total_items == 3
        assert len(vm.state.current_page_rows) == 3

    def test_filter_empty_string_noop(self, vm):
        vm._full_results = self._DF.copy()
        vm.set_stock_filter("000001")
        vm.set_stock_filter("")  # 清空过滤: 恢复全量

        assert vm.state.total_items == 3
        assert len(vm.state.current_page_rows) == 3

    def test_filter_no_match_empty_page(self, vm):
        vm._full_results = self._DF.copy()
        vm.set_stock_filter("999999")

        assert vm.state.total_items == 0
        assert vm.state.total_pages == 0
        assert vm.state.current_page_rows == ()

    def test_filter_with_trailing_space_still_matches(self, vm):
        vm._full_results = self._DF.copy()
        vm.set_stock_filter("000001 ")  # 原值含尾随空格 (受控 TextField 光标保护)

        assert vm.state.stock_filter == "000001 "  # 存储不 strip

        assert _row_vals(vm.state.current_page_rows, "ts_code") == ["000001.SZ"]  # 匹配时 strip

    def test_update_pagination_respects_filter(self, vm):
        vm._full_results = self._DF.copy()
        vm.set_stock_filter("sz")
        assert vm.state.total_items == 2

        vm.change_page_size(1)

        assert vm.state.total_pages == 2  # 分页基于过滤后行数重算

    def test_has_export_data_property(self, vm):
        vm._full_results = self._DF.copy()
        vm.set_stock_filter("999999")  # 过滤无匹配

        assert vm.state.total_items == 0
        assert vm.has_export_data is True  # 全量判据: 与过滤显示解耦

        vm._full_results = None
        assert vm.has_export_data is False


class TestExportReentryGuard:
    """P-SCREENER-01: 导出连点守卫 — try_begin_export 幂等互斥 + end_export 复位."""

    def test_try_begin_export_mutual_exclusion(self, vm):
        assert vm.try_begin_export() is True  # 首次置位成功
        assert vm.state.is_exporting is True
        assert vm.try_begin_export() is False  # 未复位前重入被拒 (连点守卫)

    def test_end_export_resets_and_reallows(self, vm):
        vm.try_begin_export()
        vm.end_export()
        assert vm.state.is_exporting is False
        assert vm.try_begin_export() is True  # 复位后可再次进入

    @pytest.mark.asyncio
    async def test_execute_export_rejects_concurrent_reentry(self, vm, monkeypatch):
        """连点竞态回归: 并发两次导出仅执行一次导出体, 且结束后标志复位."""
        from ui.views import screener_view as sv

        impl_calls = 0

        async def _fake_impl(_vm, _fp, _page, _fmt):
            nonlocal impl_calls
            impl_calls += 1
            await asyncio.sleep(0.01)  # 模拟 CPU 序列化耗时窗口

        monkeypatch.setattr(sv, "_export_impl", _fake_impl)
        vm._full_results = pd.DataFrame({"ts_code": ["000001.SZ"]})

        await asyncio.gather(
            sv._execute_screener_export(vm, None, None, "csv"),
            sv._execute_screener_export(vm, None, None, "csv"),
        )

        assert impl_calls == 1  # 第二次连点被守卫拒绝
        assert vm.state.is_exporting is False  # finally 复位无残留

    @pytest.mark.asyncio
    async def test_execute_export_resets_on_error(self, vm, monkeypatch):
        """导出体抛异常: finally 复位标志, 异常传播不吞没."""
        from ui.views import screener_view as sv

        async def _boom(_vm, _fp, _page, _fmt):
            raise RuntimeError("boom")

        monkeypatch.setattr(sv, "_export_impl", _boom)
        vm._full_results = pd.DataFrame({"ts_code": ["000001.SZ"]})

        with pytest.raises(RuntimeError, match="boom"):
            await sv._execute_screener_export(vm, None, None, "csv")

        assert vm.state.is_exporting is False

    @pytest.mark.asyncio
    async def test_execute_export_cancelled_propagates(self, vm, monkeypatch):
        """R2: 取消经 finally 复位后继续传播, 不吞没."""
        from ui.views import screener_view as sv

        async def _cancel(_vm, _fp, _page, _fmt):
            raise asyncio.CancelledError()

        monkeypatch.setattr(sv, "_export_impl", _cancel)
        vm._full_results = pd.DataFrame({"ts_code": ["000001.SZ"]})

        with pytest.raises(asyncio.CancelledError):
            await sv._execute_screener_export(vm, None, None, "csv")

        assert vm.state.is_exporting is False


class TestScreenerViewModelSorting:
    @pytest.mark.asyncio
    async def test_sorting(self, vm):
        df = pd.DataFrame({"A": [3, 1, 2], "B": ["c", "a", "b"]})
        vm._full_results = df

        await vm.sort_data("A")
        assert vm.state.sort_column == "A"
        assert vm.state.sort_ascending
        assert vm._full_results.iloc[0]["A"] == 1

        await vm.sort_data("A")
        assert not vm.state.sort_ascending
        assert vm._full_results.iloc[0]["A"] == 3

    @pytest.mark.asyncio
    async def test_concurrent_sorts_final_state_matches_last_click(self, vm):
        """连点竞态回归 (P-SCREENER-02): 并发两次排序经 loop-local 锁串行化,
        最终状态恒等于最后一次点击的排序意图 (表头指示与实际排序一致).
        """
        df = pd.DataFrame({"A": [3, 1, 2], "B": [30, 10, 20]})
        vm._full_results = df

        # 模拟快速连点两个列头: 先点 A 升序, 再点 B 降序
        await asyncio.gather(vm.sort_data("A", True), vm.sort_data("B", False))

        # 修复后: 第二次点击 (列 B 降序) 排队后基于最新数据执行, 最终状态一致
        assert vm.state.sort_column == "B"
        assert vm.state.sort_ascending is False
        assert list(vm._full_results["B"]) == [30, 20, 10]
        assert vm.state.loading is False


class TestScreenerViewModelAIStreaming:
    @pytest.mark.asyncio
    async def test_ai_streaming_buffer(self, vm):
        vm._full_results = pd.DataFrame(columns=["name", "ai_score"])
        vm._main_loop = asyncio.get_running_loop()

        row1 = {"name": "S1", "ai_score": 90}
        row2 = {"name": "S2", "ai_score": 80}

        vm._on_ai_result_stream(row1)
        vm._on_ai_result_stream(row2)

        assert len(vm._ai_buffer) == 2
        # Logs appended to state (replaces on_log callback)
        assert len(vm.state.logs) == 2
        assert vm.state.logs[0].name == "S1"
        assert vm.state.logs[1].name == "S2"

        await vm._flush_ai_buffer()

        assert len(vm._ai_buffer) == 0
        assert len(vm._full_results) == 2
        assert vm._full_results.iloc[0]["name"] == "S1"

    @pytest.mark.asyncio
    async def test_flush_ai_buffer_missing_ai_reason_column(self, vm):
        """AI 结果只返回 ai_score 而无 ai_reason 时，flush 不应抛 KeyError，并补齐空 ai_reason 列。"""
        vm._full_results = pd.DataFrame(columns=["name", "ai_score"])
        vm._main_loop = asyncio.get_running_loop()

        vm._on_ai_result_stream({"name": "S1", "ai_score": 90})

        await vm._flush_ai_buffer()

        assert "ai_reason" in vm._full_results.columns
        assert len(vm._full_results) == 1
        assert vm._full_results.iloc[0]["ai_reason"] == ""
        assert vm._full_results.iloc[0]["ai_score"] == 90

    @pytest.mark.asyncio
    async def test_flush_ai_buffer_with_both_ai_columns(self, vm):
        """ai_score 与 ai_reason 同时存在时，flush 正常工作且保留 ai_reason 原值。"""
        vm._full_results = pd.DataFrame(columns=["name", "ai_score", "ai_reason"])
        vm._main_loop = asyncio.get_running_loop()

        vm._on_ai_result_stream({"name": "S1", "ai_score": 90, "ai_reason": "good"})
        vm._on_ai_result_stream({"name": "S2", "ai_score": 80, "ai_reason": "ok"})

        await vm._flush_ai_buffer()

        assert len(vm._full_results) == 2
        assert vm._full_results.iloc[0]["name"] == "S1"
        assert vm._full_results.iloc[0]["ai_reason"] == "good"
        assert vm._full_results.iloc[1]["ai_reason"] == "ok"

    @pytest.mark.asyncio
    async def test_flush_ai_buffer_atomic_pagination_frame(self, vm):
        """B12 反陈旧守卫 (VM 侧, 第 2 轮对抗检视 H-1): _flush_ai_buffer 单帧原子.

        逐帧订阅快照断言: 任一内容帧中 total_items 与 current_page_rows 切片长度
        不得互相陈旧 (内容先落, 分页/切片同帧产出).
        """
        vm._full_results = pd.DataFrame(columns=["name", "ai_score"])
        vm._main_loop = asyncio.get_running_loop()

        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))
        vm._on_ai_result_stream({"name": "S1", "ai_score": 90})

        await vm._flush_ai_buffer()

        # 逐帧原子: 内容出现后, 该帧即携带一致的 total_items 与切片 (单页: 长度相等)
        pagination_frames = [s for s in snapshots if s.total_items > 0]
        assert pagination_frames, "flush 后应至少存在一帧携带分页元数据"
        for s in pagination_frames:
            assert s.total_items == len(s.current_page_rows) == 1
        # 最终帧即一致帧 (无「total 已更新但切片陈旧」的后续帧)
        assert snapshots[-1].total_items == 1
        assert len(snapshots[-1].current_page_rows) == 1

    @pytest.mark.asyncio
    async def test_flush_concurrent_with_sort_no_batch_loss(self, vm):
        """M-UI-05: flush 与 sort_data 并发不丢流式批次 (丢失更新回归).

        修复前: flush 对 _full_results 的「concat → 写回 → 排序 → 写回」与 sort_data
        的「排序 → 写回」不互斥, 并发交错时旧数据的排序写回覆盖本批 AI 结果行,
        UI 永久缺行。修复后: 两写点经 screener_vm_results_lock 互斥, 行数守恒。
        """
        vm._full_results = pd.DataFrame({"name": ["A1", "A2"], "ai_score": [50.0, 40.0], "other": [1, 2]})
        vm._main_loop = asyncio.get_running_loop()

        # 直接注 buffer, 绕开 _on_ai_result_stream 的自动 flush 调度 (聚焦 sort 交错面)
        vm._ai_buffer.append({"name": "S1", "ai_score": 90.0})

        await asyncio.gather(vm._flush_ai_buffer(), vm.sort_data("other", True))

        assert set(vm._full_results["name"]) == {"A1", "A2", "S1"}, "并发排序不得丢失流式批次行"


class TestScreenerViewModelExport:
    def test_get_export_data_none_when_empty(self, vm):
        vm._full_results = None
        assert vm.get_export_data() is None

    def test_get_export_data_none_when_empty_df(self, vm):
        vm._full_results = pd.DataFrame()
        assert vm.get_export_data() is None

    def test_get_export_data_returns_df(self, vm):
        vm._full_results = pd.DataFrame({"A": [1, 2, 3]})
        result = vm.get_export_data()
        assert result is not None
        assert len(result) == 3

    @pytest.mark.asyncio
    async def test_export_results_no_data(self, vm, tmp_path):
        vm._full_results = None
        path, error = await vm.export_results(str(tmp_path / "test.csv"))
        assert path is None
        assert error == "No data to export"

    @pytest.mark.asyncio
    async def test_export_results_success(self, vm):
        vm._full_results = pd.DataFrame({"A": [1, 2, 3]})
        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = os.path.join(tmpdir, "test_export.csv")
            with patch("ui.viewmodels.export_mixin.ThreadPoolManager") as mock_tm:
                mock_tm.return_value.run_async = AsyncMock(
                    side_effect=lambda tt, func, *args, **kwargs: func(*args, **kwargs),
                )
                path, error = await vm.export_results(filepath)
                assert path == filepath
                assert error is None
                # D3-12: 磁盘落盘走 IO 池 (纯内存序列化才用 CPU 池)
                assert mock_tm.return_value.run_async.call_args.args[0] == TaskType.IO

    @pytest.mark.asyncio
    async def test_export_results_excel_no_data(self, vm, tmp_path):
        vm._full_results = None
        path, error = await vm.export_results_excel(str(tmp_path / "test.xlsx"))
        assert path is None
        assert error == "No data to export"

    @pytest.mark.asyncio
    async def test_export_results_excel_success(self, vm, tmp_path):
        vm._full_results = pd.DataFrame({"A": [1, 2, 3]})
        filepath = str(tmp_path / "test_export.xlsx")
        with patch("ui.viewmodels.export_mixin.ThreadPoolManager") as mock_tm:
            mock_tm.return_value.run_async = AsyncMock(
                side_effect=lambda tt, func, *args, **kwargs: func(*args, **kwargs),
            )
            path, error = await vm.export_results_excel(filepath)
            assert path == filepath
            assert error is None
            call_args = mock_tm.return_value.run_async.call_args
            assert call_args.args[0] == TaskType.IO  # D3-12: 磁盘落盘走 IO 池
            assert call_args.args[3] == filepath
        assert load_workbook(filepath).worksheets[0].cell(row=2, column=1).value == 1

    @pytest.mark.asyncio
    async def test_export_results_excel_exception_returns_sanitized_error(self, vm):
        """R9: to_excel 抛异常时返回 (None, sanitized_error)，不泄露 str(e).

        DataSanitizer.sanitize_error 对普通 RuntimeError 字符串不替换 (只清除路径/凭证),
        所以这里 patch sanitize_error 返回固定字符串, 验证 error 来自 sanitize_error 而非 str(e).
        """
        vm._full_results = pd.DataFrame({"A": [1, 2, 3]})
        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = os.path.join(tmpdir, "test_export.xlsx")
            with (
                patch("ui.viewmodels.export_mixin.ThreadPoolManager") as mock_tm,
                patch(
                    "ui.viewmodels.export_mixin.DataSanitizer.sanitize_error",
                    return_value="<sanitized>",
                ) as mock_sanitize,
            ):
                boom = RuntimeError("boom boom")
                mock_tm.return_value.run_async = AsyncMock(side_effect=boom)
                path, error = await vm.export_results_excel(filepath)
                assert path is None
                assert error == "<sanitized>"  # R9: 来自 sanitize_error 而非 str(e)
                # export_mixin 自身 logger.error + return 各调一次；logger 的 traceback
                # 格式化还会在日志 handler 线程内再调一次（入参为 traceback 文本，
                # 次数随日志级别/队列时序变化），故不断言精确次数。
                assert mock_sanitize.call_count >= 2
                assert any(call.args[0] is boom for call in mock_sanitize.call_args_list)

    @pytest.mark.asyncio
    async def test_export_results_bytes_no_data(self, vm):
        """DoD: _full_results 为 None 时返回 (None, 'No data to export')."""
        vm._full_results = None
        result, error = await vm.export_results_bytes("csv")
        assert result is None
        assert error == "No data to export"

    @pytest.mark.asyncio
    async def test_export_results_bytes_empty_df(self, vm):
        """DoD: _full_results 为空 DataFrame 时返回 (None, 'No data to export')."""
        vm._full_results = pd.DataFrame()
        result, error = await vm.export_results_bytes("csv")
        assert result is None
        assert error == "No data to export"

    @pytest.mark.asyncio
    async def test_export_results_bytes_csv_success(self, vm):
        """DoD: format_='csv' 时通过 ThreadPoolManager offload to_csv, 返回 utf-8-sig bytes."""
        vm._full_results = pd.DataFrame({"A": [1, 2, 3]})
        with patch("ui.viewmodels.export_mixin.ThreadPoolManager") as mock_tm:
            mock_tm.return_value.run_async = AsyncMock(
                side_effect=lambda tt, func, *args, **kwargs: func(*args, **kwargs),
            )
            result, error = await vm.export_results_bytes("csv")
            assert error is None
            assert result is not None
            # 验证 ThreadPoolManager 调用参数: 纯内存序列化仍走 CPU 池
            assert mock_tm.return_value.run_async.call_args.args[0] == TaskType.CPU
        assert result.decode("utf-8-sig").splitlines() == ["A", "1", "2", "3"]

    @pytest.mark.asyncio
    async def test_export_results_bytes_xlsx_success(self, vm):
        """DoD: format_='xlsx' 时通过 ThreadPoolManager offload 序列化, 返回 xlsx bytes."""
        vm._full_results = pd.DataFrame({"A": [1, 2, 3]})
        with patch("ui.viewmodels.export_mixin.ThreadPoolManager") as mock_tm:
            mock_tm.return_value.run_async = AsyncMock(
                side_effect=lambda tt, func, *args, **kwargs: func(*args, **kwargs),
            )
            result, error = await vm.export_results_bytes("xlsx")
            assert error is None
            assert result is not None
            # xlsx 文件以 PK\x03\x04 开头 (ZIP magic)
            assert result[:2] == b"PK"
            # 验证 ThreadPoolManager 调用参数: 纯内存序列化仍走 CPU 池
            assert mock_tm.return_value.run_async.call_args.args[0] == TaskType.CPU

    @pytest.mark.asyncio
    async def test_export_results_bytes_exception_returns_sanitized_error(self, vm):
        """R9: to_csv/to_excel 抛异常时返回 (None, sanitized_error)，不泄露 str(e).

        DataSanitizer.sanitize_error 对普通 RuntimeError 字符串不替换 (只清除路径/凭证),
        所以这里 patch sanitize_error 返回固定字符串, 验证 error 来自 sanitize_error 而非 str(e).
        """
        vm._full_results = pd.DataFrame({"A": [1, 2, 3]})
        with (
            patch("ui.viewmodels.export_mixin.ThreadPoolManager") as mock_tm,
            patch(
                "ui.viewmodels.export_mixin.DataSanitizer.sanitize_error",
                return_value="<sanitized>",
            ) as mock_sanitize,
        ):
            boom = RuntimeError("secret boom")
            mock_tm.return_value.run_async = AsyncMock(side_effect=boom)
            result, error = await vm.export_results_bytes("csv")
            assert result is None
            assert error == "<sanitized>"  # R9: 来自 sanitize_error 而非 str(e)
            # export_mixin 自身 logger.error + return 各调一次；logger 的 traceback
            # 格式化还会在日志 handler 线程内再调一次（入参为 traceback 文本，
            # 次数随日志级别/队列时序变化），故不断言精确次数。
            assert mock_sanitize.call_count >= 2
            assert any(call.args[0] is boom for call in mock_sanitize.call_args_list)


class TestExportFormulaInjectionSafety:
    """D3-12: 导出公式注入中和（CSV 文本前缀 / XLSX 显式字符串类型），真实数值保持不变。"""

    @staticmethod
    def _run_inline(mock_tm) -> None:
        mock_tm.return_value.run_async = AsyncMock(
            side_effect=lambda tt, func, *args, **kwargs: func(*args, **kwargs),
        )

    @staticmethod
    def _dangerous_frame() -> pd.DataFrame:
        return pd.DataFrame(
            {
                "ai_reason": ["=1+1", "+1", "-1+1", "@SUM(A1)", " safe", "\t=1", "正常"],
                "pct_chg": [-1.5, -2.5, 0.0, 1.25, -0.5, 3.0, -4.0],
            }
        )

    @pytest.mark.asyncio
    async def test_csv_file_neutralizes_text_and_keeps_negative_numbers(self, vm, tmp_path):
        vm._full_results = self._dangerous_frame()
        filepath = str(tmp_path / "screener.csv")
        with patch("ui.viewmodels.export_mixin.ThreadPoolManager") as mock_tm:
            self._run_inline(mock_tm)
            path, error = await vm.export_results(filepath)
            assert path == filepath
            assert error is None
            assert mock_tm.return_value.run_async.call_args.args[0] == TaskType.IO
        with open(filepath, encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        assert rows[0] == ["ai_reason", "pct_chg"]
        assert [row[0] for row in rows[1:]] == [
            "'=1+1",
            "'+1",
            "'-1+1",
            "'@SUM(A1)",
            "' safe",
            "'\t=1",
            "正常",
        ]
        # 真实数值负值保持数值字面量（无文本前缀）
        assert rows[1][1] == "-1.5"
        # 导出不得改写宿主 VM 的全量结果
        assert vm._full_results["ai_reason"].tolist()[0] == "=1+1"

    @pytest.mark.asyncio
    async def test_csv_bytes_neutralizes_text_and_keeps_negative_numbers(self, vm):
        vm._full_results = self._dangerous_frame()
        with patch("ui.viewmodels.export_mixin.ThreadPoolManager") as mock_tm:
            self._run_inline(mock_tm)
            result, error = await vm.export_results_bytes("csv")
            assert error is None
            assert result is not None
            assert mock_tm.return_value.run_async.call_args.args[0] == TaskType.CPU
        assert result.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM 契约不变
        rows = list(csv.reader(io.StringIO(result.decode("utf-8-sig"), newline="")))
        assert rows[1][0] == "'=1+1"
        assert rows[1][1] == "-1.5"

    @pytest.mark.asyncio
    async def test_xlsx_file_writes_text_cells_as_strings(self, vm, tmp_path):
        vm._full_results = pd.DataFrame(
            {"ai_reason": ["=SUM(A1)", "-1+1", "正常"], "pct_chg": [-1.5, 2.0, -0.25]},
        )
        filepath = str(tmp_path / "screener.xlsx")
        with patch("ui.viewmodels.export_mixin.ThreadPoolManager") as mock_tm:
            self._run_inline(mock_tm)
            path, error = await vm.export_results_excel(filepath)
            assert path == filepath
            assert error is None
            assert mock_tm.return_value.run_async.call_args.args[0] == TaskType.IO
        sheet = load_workbook(filepath).worksheets[0]
        assert sheet["A2"].value == "=SUM(A1)"
        assert sheet["A2"].data_type == "s"  # 不被推断为公式
        assert sheet["A2"].number_format == "@"
        assert sheet["B2"].value == -1.5
        assert sheet["B2"].data_type == "n"  # 真实负值保持数值
        assert [cell.coordinate for row in sheet.iter_rows() for cell in row if cell.data_type == "f"] == []

    @pytest.mark.asyncio
    async def test_xlsx_bytes_writes_text_cells_as_strings(self, vm):
        vm._full_results = pd.DataFrame({"ai_reason": ["=SUM(A1)"], "pct_chg": [-1.5]})
        with patch("ui.viewmodels.export_mixin.ThreadPoolManager") as mock_tm:
            self._run_inline(mock_tm)
            result, error = await vm.export_results_bytes("xlsx")
            assert error is None
            assert result is not None
            assert mock_tm.return_value.run_async.call_args.args[0] == TaskType.CPU
        sheet = load_workbook(io.BytesIO(result)).worksheets[0]
        assert sheet["A2"].value == "=SUM(A1)"
        assert sheet["A2"].data_type == "s"
        assert sheet["B2"].value == -1.5

    @pytest.mark.asyncio
    async def test_csv_neutralizes_column_names(self, vm, tmp_path):
        vm._full_results = pd.DataFrame({"=evil": ["ok"]})
        filepath = str(tmp_path / "screener.csv")
        with patch("ui.viewmodels.export_mixin.ThreadPoolManager") as mock_tm:
            self._run_inline(mock_tm)
            await vm.export_results(filepath)
        with open(filepath, encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        assert rows[0] == ["'=evil"]


class TestScreenerViewModelRunStrategy:
    @pytest.mark.asyncio
    async def test_run_strategy_passes_trade_date_to_save_results(self, vm):
        analysis_date = datetime.date(2024, 12, 27)
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["平安银行"],
                "close": [10.5],
                "pct_chg": [2.5],
                "ai_score": [85],
                "ai_reason": ["test"],
                "thinking": ["test"],
            }
        )

        mock_strategy = MagicMock()
        mock_strategy.name = "test_strategy"
        mock_strategy.filter = AsyncMock(return_value=result_df)
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)

        test_params = {"rsi_threshold": 30, "volume_ratio": 2.0}
        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": analysis_date,
            }
        )

        submitted_coro = []

        def mock_submit_task(
            name,
            task_type,
            coroutine_factory,
            cancellable=False,
            unique_key=None,
            **kwargs,
        ):
            submitted_coro.append(coroutine_factory(task_id="test_task_id"))
            return "test_task_id"

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.update_progress = MagicMock()
            mock_tm.return_value.submit_task = mock_submit_task
            await vm.run_strategy("test_strategy", save_results=True, params=test_params)

        for coro in submitted_coro:
            await coro

        vm.review_mgr.save_results.assert_called_once()
        call_kwargs = vm.review_mgr.save_results.call_args
        passed_trade_date = call_kwargs.kwargs.get("trade_date")
        assert passed_trade_date == analysis_date
        passed_run_id = call_kwargs.kwargs.get("run_id")
        assert passed_run_id is not None
        assert len(passed_run_id) == 16
        passed_params = call_kwargs.kwargs.get("params_snapshot")
        # UIR-F07-001: params_snapshot 契约扩展为「策略参数 + 提交时刻冻结的全局筛选配置子对象」。
        # 原意图（策略参数完整透传：rsi_threshold/volume_ratio 等）保留；新增显式校验
        # global_config.exclude_st。本用例未显式传 exclude_st，故为 run_strategy 默认冻结值 True。
        assert passed_params == {**test_params, "global_config": {"exclude_st": True}}

    @pytest.mark.asyncio
    async def test_run_strategy_reuses_batch_identity_as_run_id(self, vm):
        """F34/AC23：实时保存沿用批次预存身份（stock_batch_ + 32 hex，44 字符）。

        批次身份由 AIStrategyMixin 在 filter(context) 内写入 ``_ai_operation_id``；
        保存必须原样透传（与 ai_invocation.run_id 同源），不得截断成 16 字符。
        """
        analysis_date = datetime.date(2024, 12, 27)
        batch_run_id = "stock_batch_" + "b" * 32
        assert len(batch_run_id) == 44
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["平安银行"],
                "close": [10.5],
                "pct_chg": [2.5],
                "ai_score": [85],
                "ai_reason": ["test"],
                "thinking": ["test"],
            }
        )

        mock_strategy = MagicMock()
        mock_strategy.name = "test_strategy"
        mock_strategy.name_key = "strategy_value_name"

        async def _filter(context):
            context["_ai_operation_id"] = batch_run_id
            return result_df

        mock_strategy.filter = _filter
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)
        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": analysis_date,
            }
        )

        submitted_coro = []

        def mock_submit_task(
            name,
            task_type,
            coroutine_factory,
            cancellable=False,
            unique_key=None,
            **kwargs,
        ):
            submitted_coro.append(coroutine_factory(task_id="test_task_id"))
            return "test_task_id"

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.update_progress = MagicMock()
            mock_tm.return_value.submit_task = mock_submit_task
            await vm.run_strategy("test_strategy", save_results=True)

        for coro in submitted_coro:
            await coro

        vm.review_mgr.save_results.assert_called_once()
        passed_run_id = vm.review_mgr.save_results.call_args.kwargs.get("run_id")
        assert passed_run_id == batch_run_id

    @pytest.mark.asyncio
    async def test_save_results_stores_i18n_key(self, vm):
        """R.3.1: save_results 应存储 strategy.name_key (i18n key) 而非 I18n.get(name_key) 翻译字符串。

        验证 strategy_name 参数为 i18n key (如 "strategy_value_name")，
        非 locale-dependent 翻译值 (如 "价值投资")。
        """
        analysis_date = datetime.date(2024, 12, 27)
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["平安银行"],
                "close": [10.5],
                "pct_chg": [2.5],
                "ai_score": [85],
                "ai_reason": ["test"],
                "thinking": ["test"],
            }
        )

        mock_strategy = MagicMock()
        mock_strategy.name_key = "strategy_value_name"  # i18n key, 非翻译字符串
        mock_strategy.filter = AsyncMock(return_value=result_df)
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)

        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": analysis_date,
            }
        )

        submitted_coro = []

        def mock_submit_task(
            name,
            task_type,
            coroutine_factory,
            cancellable=False,
            unique_key=None,
            **kwargs,
        ):
            submitted_coro.append(coroutine_factory(task_id="test_task_id"))
            return "test_task_id"

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.update_progress = MagicMock()
            mock_tm.return_value.submit_task = mock_submit_task
            await vm.run_strategy("test_strategy", save_results=True)

        for coro in submitted_coro:
            await coro

        vm.review_mgr.save_results.assert_called_once()
        call_args = vm.review_mgr.save_results.call_args
        # 第一个位置参数应为 i18n key (strategy.name_key), 非翻译字符串
        stored_strategy_name = call_args.args[0]
        assert stored_strategy_name == "strategy_value_name"
        # 不应等于翻译值 (防御性断言)
        assert stored_strategy_name != "价值投资"

    @pytest.mark.asyncio
    async def test_run_strategy_raises_when_trade_date_missing_before_save(self, vm):
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["平安银行"],
                "close": [10.5],
                "pct_chg": [2.5],
            }
        )

        mock_strategy = MagicMock()
        mock_strategy.name = "test_strategy"
        mock_strategy.filter = AsyncMock(return_value=result_df)
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)
        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
            }
        )

        submitted_coro = []

        def mock_submit_task(
            name,
            task_type,
            coroutine_factory,
            cancellable=False,
            unique_key=None,
            **kwargs,
        ):
            submitted_coro.append(coroutine_factory(task_id="test_task_id"))
            return "test_task_id"

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.update_progress = MagicMock()
            mock_tm.return_value.submit_task = mock_submit_task
            await vm.run_strategy("test_strategy", save_results=True)

        assert len(submitted_coro) == 1
        with pytest.raises(RuntimeError):
            await submitted_coro[0]
        vm.review_mgr.save_results.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_strategy_reports_degraded_context_status(self, vm):
        """策略降级运行时，state 中间快照应包含 orange 降级状态。"""
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["平安银行"],
                "close": [10.5],
                "pct_chg": [2.5],
            }
        )

        mock_strategy = MagicMock()
        mock_strategy.name = "test_strategy"
        mock_strategy.filter = AsyncMock(return_value=result_df)
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)

        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": datetime.date(2024, 12, 31),
                "_diagnostics": {
                    "strategy_ready": False,
                    "table_status": {
                        "northbound_data": {"ready": False, "rows": 0},
                        "moneyflow_data": {"ready": True, "rows": 1},
                    },
                },
            }
        )

        # Subscribe to capture intermediate state snapshots (degraded status is
        # overwritten by success status after strategy completes).
        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))

        submitted_coro = []

        def mock_submit_task(
            name,
            task_type,
            coroutine_factory,
            cancellable=False,
            unique_key=None,
            **kwargs,
        ):
            submitted_coro.append(coroutine_factory(task_id="test_task_id"))
            return "test_task_id"

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.update_progress = MagicMock()
            mock_tm.return_value.submit_task = mock_submit_task
            await vm.run_strategy("test_strategy", save_results=False)

        assert len(submitted_coro) == 1
        await submitted_coro[0]

        # At some point, degraded status (orange) was set
        degraded = [s for s in snapshots if s.status_color == "warning" and s.status_message]
        assert len(degraded) >= 1

    @pytest.mark.asyncio
    async def test_run_strategy_failure_reverts_loading_and_shows_error(self, vm):
        """策略执行失败时，state.loading 恢复为 False 且 status_color 为 red。"""
        mock_strategy = MagicMock()
        mock_strategy.name = "test_strategy"
        mock_strategy.name_key = "test_strategy_name"
        mock_strategy.filter = AsyncMock(side_effect=RuntimeError("strategy crashed"))
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)

        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": datetime.date(2024, 12, 31),
            }
        )

        submitted_coro = []

        def mock_submit_task(
            name,
            task_type,
            coroutine_factory,
            cancellable=False,
            unique_key=None,
            **kwargs,
        ):
            submitted_coro.append(coroutine_factory(task_id="test_task_id"))
            return "test_task_id"

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.update_progress = MagicMock()
            mock_tm.return_value.submit_task = mock_submit_task
            await vm.run_strategy("test_strategy")

        assert len(submitted_coro) == 1
        with pytest.raises(RuntimeError, match="Strategy execution crashed"):
            await submitted_coro[0]

        # Final state: loading reverted, error status set
        assert vm.state.loading is False
        assert vm.state.status_color == "error"

    @pytest.mark.asyncio
    async def test_run_strategy_cancellation_cleans_up_state(self, vm):
        """策略执行取消时，state.loading 恢复为 False 且 status_color 为 orange。"""
        mock_strategy = MagicMock()
        mock_strategy.name = "test_strategy"
        mock_strategy.name_key = "test_strategy_name"
        mock_strategy.filter = AsyncMock(side_effect=asyncio.CancelledError())
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)

        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": datetime.date(2024, 12, 31),
            }
        )

        submitted_coro = []

        def mock_submit_task(
            name,
            task_type,
            coroutine_factory,
            cancellable=False,
            unique_key=None,
            **kwargs,
        ):
            submitted_coro.append(coroutine_factory(task_id="test_task_id"))
            return "test_task_id"

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.update_progress = MagicMock()
            mock_tm.return_value.submit_task = mock_submit_task
            await vm.run_strategy("test_strategy")

        assert len(submitted_coro) == 1
        with pytest.raises(asyncio.CancelledError):
            await submitted_coro[0]

        # Final state: loading reverted, cancellation status set
        assert vm.state.loading is False
        assert vm.state.status_color == "warning"


class TestRunStrategyExcludeStInjection:
    """SC-01: run_strategy 将 exclude_st 注入策略 context（UI 开关 → 策略基类）。"""

    @pytest.mark.asyncio
    async def test_exclude_st_injected_into_context(self, vm):
        """run_strategy(exclude_st=...) 必须写入 context["exclude_st"]，策略基类据此过滤。"""
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["平安银行"],
                "close": [10.5],
                "pct_chg": [2.5],
                "ai_score": [85],
                "ai_reason": ["test"],
                "thinking": ["test"],
            }
        )
        mock_strategy = MagicMock()
        mock_strategy.name = "test_strategy"
        mock_strategy.name_key = "test_strategy_name"
        mock_strategy.filter = AsyncMock(return_value=result_df)
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)
        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": datetime.date(2024, 12, 31),
            }
        )

        submitted_coro = []

        def mock_submit_task(name, task_type, coroutine_factory, cancellable=False, unique_key=None, **kwargs):
            submitted_coro.append(coroutine_factory(task_id="test_task_id"))
            return "test_task_id"

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.update_progress = MagicMock()
            mock_tm.return_value.submit_task = mock_submit_task
            await vm.run_strategy("test_strategy", save_results=False, exclude_st=False)

        assert len(submitted_coro) == 1
        await submitted_coro[0]

        captured_context = mock_strategy.filter.call_args.args[0]
        assert captured_context["exclude_st"] is False

    @pytest.mark.asyncio
    async def test_exclude_st_default_true(self, vm):
        """缺省调用 run_strategy 时 context["exclude_st"] 为 True（与状态默认一致）。"""
        result_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["平安银行"],
                "close": [10.5],
                "pct_chg": [2.5],
                "ai_score": [85],
                "ai_reason": ["test"],
                "thinking": ["test"],
            }
        )
        mock_strategy = MagicMock()
        mock_strategy.name = "test_strategy"
        mock_strategy.name_key = "test_strategy_name"
        mock_strategy.filter = AsyncMock(return_value=result_df)
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)
        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": datetime.date(2024, 12, 31),
            }
        )

        submitted_coro = []

        def mock_submit_task(name, task_type, coroutine_factory, cancellable=False, unique_key=None, **kwargs):
            submitted_coro.append(coroutine_factory(task_id="test_task_id"))
            return "test_task_id"

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.update_progress = MagicMock()
            mock_tm.return_value.submit_task = mock_submit_task
            await vm.run_strategy("test_strategy", save_results=False)

        await submitted_coro[0]

        captured_context = mock_strategy.filter.call_args.args[0]
        assert captured_context["exclude_st"] is True


class TestSortHelper:
    def test_sorts_ascending(self):
        df = pd.DataFrame({"A": [3, 1, 2]})
        result = ScreenerViewModel._sort_helper(df, "A", True)
        assert list(result["A"]) == [1, 2, 3]

    def test_sorts_descending(self):
        df = pd.DataFrame({"A": [3, 1, 2]})
        result = ScreenerViewModel._sort_helper(df, "A", False)
        assert list(result["A"]) == [3, 2, 1]

    def test_returns_original_on_key_error(self):
        df = pd.DataFrame({"A": [3, 1, 2]})
        result = ScreenerViewModel._sort_helper(df, "Z", True)
        assert result.equals(df)

    def test_sorts_with_identity_dict_column_present(self):
        """N13: 结果集含调用身份字典列时, 按业务列排序不受影响, 身份随行移动不被消费."""
        df = pd.DataFrame(
            {
                "ai_score": [10.0, 30.0, 20.0],
                "stock_agent_call": [{"call_id": "a"}, {"call_id": "b"}, {"call_id": "c"}],
            }
        )
        result = ScreenerViewModel._sort_helper(df, "ai_score", False)
        assert list(result["ai_score"]) == [30.0, 20.0, 10.0]
        assert list(result["stock_agent_call"]) == [{"call_id": "b"}, {"call_id": "c"}, {"call_id": "a"}]


class TestUpdatePagination:
    def test_calculates_total_items(self, vm):
        vm._full_results = pd.DataFrame({"A": range(75)})
        vm._update_pagination()
        assert vm.state.total_items == 75

    def test_calculates_total_pages(self, vm):
        vm._full_results = pd.DataFrame({"A": range(75)})
        vm._update_pagination()
        assert vm.state.total_pages == 2

    def test_exact_page_boundary(self, vm):
        vm._full_results = pd.DataFrame({"A": range(100)})
        vm._update_pagination()
        assert vm.state.total_pages == 2

    def test_none_results(self, vm):
        vm._full_results = None
        vm._update_pagination()
        assert vm.state.total_items == 0
        assert vm.state.total_pages == 0


def _ai_results_df(recommended: int, excluded: int, failed: int) -> pd.DataFrame:
    """构造含 ai_status 的结果集 (MAJOR-06 分组计数用例; 行序即分组顺序)。"""
    statuses = ["analyzed"] * recommended + ["rejected"] * excluded + ["failed"] * failed
    return pd.DataFrame(
        {
            "ts_code": [f"{i:06d}.SZ" for i in range(len(statuses))],
            "ai_status": statuses,
        }
    )


class TestAiSectionCounts:
    """MAJOR-06 (review 09-24): 分组先于分页 —— 页签计数取全量分组条数, 分页在组内进行。"""

    def test_section_counts_are_full_results_not_current_page(self, vm):
        """DoD: 120 行 / 每页 50 条 → 第 1 页「推荐」计数为**全量** 81, 而非页内 50。"""
        vm._full_results = _ai_results_df(recommended=81, excluded=20, failed=19)
        vm._set_state(page_size=50)
        vm._update_pagination(page_no=1)

        assert vm.state.ai_section_counts == (81, 20, 19)
        assert vm.state.ai_active_section == "recommended"
        assert len(vm.state.current_page_rows) == 50
        assert {row.values["ai_status"] for row in vm.state.current_page_rows} == {"analyzed"}

    def test_section_counts_stable_across_pages(self, vm):
        """翻页不改变页签计数口径; 组内分页: 推荐 81 条 → 2 页, 第 2 页 31 条。"""
        vm._full_results = _ai_results_df(81, 20, 19)
        vm._set_state(page_size=50)
        vm._update_pagination(page_no=2)

        assert vm.state.ai_section_counts == (81, 20, 19)
        assert vm.state.total_pages == 2
        assert len(vm.state.current_page_rows) == 31
        assert {row.values["ai_status"] for row in vm.state.current_page_rows} == {"analyzed"}

    def test_counts_sum_equals_full_result_size(self, vm):
        vm._full_results = _ai_results_df(81, 20, 19)
        vm._update_pagination()

        assert sum(vm.state.ai_section_counts) == 120

    def test_default_falls_back_to_first_non_empty_section(self, vm):
        """默认「推荐」为空时不呈现空表, 回落首个非空分组 (excluded)。"""
        vm._full_results = _ai_results_df(0, 5, 0)
        vm._update_pagination()

        assert vm.state.ai_active_section == "excluded"
        assert vm.state.total_items == 5
        assert {row.values["ai_status"] for row in vm.state.current_page_rows} == {"rejected"}

    def test_select_ai_section_reslices_within_group(self, vm):
        """页签切换回到该分组第 1 页, 分页元数据随之描述该分组 (组内分页)。"""
        vm._full_results = _ai_results_df(81, 20, 19)
        vm._set_state(page_size=50)
        vm._update_pagination(page_no=2)

        vm.select_ai_section("failed")

        assert vm.state.ai_active_section == "failed"
        assert vm.state.page_no == 1
        assert vm.state.total_items == 19
        assert vm.state.total_pages == 1
        assert {row.values["ai_status"] for row in vm.state.current_page_rows} == {"failed"}
        # 计数口径不因切换分组而变化 (仍是全量)
        assert vm.state.ai_section_counts == (81, 20, 19)

    def test_select_ai_section_is_idempotent_and_rejects_unknown(self, vm):
        vm._full_results = _ai_results_df(81, 20, 19)
        vm._update_pagination()
        before = vm.state.current_page_rows

        vm.select_ai_section("recommended")  # 已是活动分组 → no-op
        vm.select_ai_section("does-not-exist")  # 非法取值 → no-op

        assert vm.state.ai_active_section == "recommended"
        assert vm.state.current_page_rows is before

    def test_section_counts_follow_stock_filter(self, vm):
        """筛选后计数仍为「筛选后全量」, 与过滤同帧收敛 (非当前页长度)。"""
        vm._full_results = _ai_results_df(81, 20, 19)

        vm.set_stock_filter("00000")  # 前缀命中前 10 行 (全为 analyzed)

        assert vm.state.ai_section_counts == (10, 0, 0)
        assert vm.state.total_items == 10

    def test_no_row_loss_across_sections(self, vm):
        """分组先于分页后, 三分桶之和仍恒等于当前页切片 (零丢失契约不变)。"""
        vm._full_results = _ai_results_df(81, 20, 19)
        vm._set_state(page_size=50)

        for page, expected_rows in ((1, 50), (2, 31)):
            vm._update_pagination(page_no=page)
            buckets = len(vm.state.ai_recommended_rows) + len(vm.state.ai_excluded_rows) + len(vm.state.ai_failed_rows)
            assert len(vm.state.current_page_rows) == expected_rows
            assert buckets == expected_rows

    def test_non_ai_results_keep_single_table_semantics(self, vm):
        """无 ai_status 列时不分区分页, total_items 仍为全量条数 (UX-02 回归)。"""
        vm._full_results = pd.DataFrame({"A": range(75)})
        vm._update_pagination()

        assert vm.state.show_ai_sections is False
        assert vm.state.ai_section_counts == (0, 0, 0)
        assert vm.state.total_items == 75
        assert len(vm.state.current_page_rows) == 50

    def test_page_info_template_exposes_total_items(self, vm):
        """DoD: screener_page_info 含总条数 (中英键集一致由 i18n 门禁守护)。"""
        from ui.i18n import I18n

        vm._full_results = _ai_results_df(81, 20, 19)
        vm._update_pagination()

        text = I18n.get("screener_page_info").format(
            current=vm.state.page_no, total=vm.state.total_pages, count=vm.state.total_items
        )
        assert "81" in text


class TestCurrentPageRows:
    """current_page_rows 切片契约 (C2b 消除双轨制)."""

    def test_returns_first_page_rows(self, vm):
        vm._full_results = pd.DataFrame({"A": range(100)})
        vm._set_state(page_no=1, page_size=50)
        vm._update_pagination()
        rows = vm.state.current_page_rows
        assert len(rows) == 50
        assert rows[0].values["A"] == 0

    def test_second_page(self, vm):
        vm._full_results = pd.DataFrame({"A": range(100)})
        vm._set_state(page_no=2, page_size=50)
        vm._update_pagination()
        rows = vm.state.current_page_rows
        assert len(rows) == 50
        assert rows[0].values["A"] == 50

    def test_none_returns_empty(self, vm):
        vm._full_results = None
        vm._update_pagination()
        assert vm.state.current_page_rows == ()

    def test_empty_df_returns_empty(self, vm):
        vm._full_results = pd.DataFrame()
        vm._update_pagination()
        assert vm.state.current_page_rows == ()

    def test_rows_are_frozen_and_read_only(self, vm):
        vm._full_results = pd.DataFrame({"A": [1, 2]})
        vm._update_pagination()
        rows = vm.state.current_page_rows
        with pytest.raises(TypeError, match="does not support item assignment"):
            rows[0].values["A"] = 999  # MappingProxyType 只读
        # 赋值被拒绝后原值不变 (强断言: 非仅"抛异常", 还验证不可变语义)
        assert rows[0].values["A"] == 1

    def test_nested_attribution_and_params_snapshot_are_deep_frozen(self, vm):
        """D16-008: 公开行的嵌套归因/参数快照不可写, 修改源字典不影响旧行."""
        attribution = {
            "conditions": [
                {"column": "pe_ttm", "operator": "between", "threshold": [5.0, 20.0], "actual": 6.5},
            ],
            "rank": {"field": "dv_ttm", "ascending": False, "value": 3.5, "position": 1, "total": 10},
        }
        params = {"roe_min": 15.0, "global_config": {"exclude_st": True}, "tags": ["a", "b"]}
        vm._full_results = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "params_snapshot": [params],
                ATTRIBUTION_COLUMN: [attribution],
            }
        )
        vm._update_pagination()
        row = vm.state.current_page_rows[0]

        attr = row.values[ATTRIBUTION_COLUMN]
        assert isinstance(attr, MappingProxyType)
        assert isinstance(attr["conditions"], tuple)
        condition = attr["conditions"][0]
        assert isinstance(condition, MappingProxyType)
        assert condition["threshold"] == (5.0, 20.0)
        with pytest.raises(TypeError, match="does not support item assignment"):
            condition["operator"] = "gt"  # type: ignore[index]  # 冻结映射写入应被拒绝 (运行时 TypeError)
        assert condition["operator"] == "between"

        snapshot = row.values["params_snapshot"]
        assert isinstance(snapshot, MappingProxyType)
        assert isinstance(snapshot["global_config"], MappingProxyType)
        assert isinstance(snapshot["tags"], tuple)
        with pytest.raises(TypeError, match="does not support item assignment"):
            snapshot["global_config"]["exclude_st"] = False  # type: ignore[index]  # 嵌套冻结映射写入应被拒绝
        assert snapshot["global_config"]["exclude_st"] is True
        with pytest.raises(TypeError, match="does not support item assignment"):
            snapshot["tags"][0] = "c"  # type: ignore[index]  # tuple 不可写
        assert snapshot["tags"] == ("a", "b")

        # 源 DAO/DataFrame 字典就地改写不得穿透到已产出的公开行 (深复制)
        attribution["rank"]["total"] = 999
        params["global_config"]["exclude_st"] = False
        params["tags"].append("c")
        assert row.values[ATTRIBUTION_COLUMN]["rank"]["total"] == 10
        assert row.values["params_snapshot"]["global_config"]["exclude_st"] is True
        assert row.values["params_snapshot"]["tags"] == ("a", "b")

    def test_deep_frozen_slice_reuses_reference(self, vm):
        """D16-008: 嵌套冻结后内容等价时仍复用切片引用 (View memo 命中不受影响)."""
        vm._full_results = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "params_snapshot": [{"global_config": {"exclude_st": True}}],
            }
        )
        vm._update_pagination()
        ref1 = vm.state.current_page_rows
        vm._update_pagination()
        assert vm.state.current_page_rows is ref1

    def test_deep_freeze_keeps_none_and_original_values(self, vm):
        """D16-008: 深冻结保持 None/标量原值, 不为缺失值回退或填充."""
        vm._full_results = pd.DataFrame({"ts_code": ["000001.SZ"], "params_snapshot": [None], "ai_score": [None]})
        vm._update_pagination()
        row = vm.state.current_page_rows[0]
        assert row.values["params_snapshot"] is None
        assert row.values["ai_score"] is None
        assert row.values["ts_code"] == "000001.SZ"

    def test_unchanged_slice_reuses_reference(self, vm):
        """C2b: 内容未变 (如流式页满后仅 total_* 增长) 复用引用, 供 View 格式化 memo 命中."""
        vm._full_results = pd.DataFrame({"A": [1, 2], "B": [3, 4]})
        vm._update_pagination()
        ref1 = vm.state.current_page_rows
        # 相同切片再次 _update_pagination → 引用应复用 (内容未变)
        vm._update_pagination()
        assert vm.state.current_page_rows is ref1

    def test_content_change_new_reference(self, vm):
        """C2b: 切片内容变化 → 新引用 (View 须重格式化)."""
        vm._full_results = pd.DataFrame({"A": [1, 2], "B": [3, 4]})
        vm._update_pagination()
        ref1 = vm.state.current_page_rows
        vm._full_results = pd.DataFrame({"A": [1, 2, 3, 4, 5], "B": [3, 4, 5, 6, 7]})
        vm._update_pagination()
        assert vm.state.current_page_rows is not ref1
        assert len(vm.state.current_page_rows) == 5

    def test_empty_to_restore_must_new_reference(self, vm):
        """B12 反陈旧守卫 (VM 侧, H-1): 空数据 → 恢复同内容必须新引用.

        空态清空切片后恢复与旧内容**值相同**的行: 若复用空态前的旧引用,
        View memo 会以引用同一性命中而跳过重格式化 (陈旧命中);
        故空→恢复必重建引用 (View memo 因引用变化而失效重建).
        """
        vm._full_results = pd.DataFrame({"A": [1, 2]})
        vm._update_pagination()
        ref1 = vm.state.current_page_rows

        vm._full_results = pd.DataFrame()  # 空数据 → 空切片
        vm._update_pagination()
        assert vm.state.current_page_rows == ()

        vm._full_results = pd.DataFrame({"A": [1, 2]})  # 恢复同内容
        vm._update_pagination()
        assert vm.state.current_page_rows is not ref1  # 新引用 (View memo 必重建)
        assert _row_vals(vm.state.current_page_rows, "A") == [1, 2]

    def test_default_values_is_read_only_mapping(self):
        """第 3 轮对抗检视: ScreenerRow 默认构造也是只读映射, 保证类型不可变契约."""
        from ui.viewmodels.screener_view_model import ScreenerRow

        row = ScreenerRow()
        assert isinstance(row.values, MappingProxyType)
        with pytest.raises(TypeError) as exc_info:
            row.values["any"] = 1  # type: ignore[index]  # mappingproxy 只读, 赋值抛 TypeError (预期)
        assert "does not support item assignment" in str(exc_info.value)
        assert row.values == {}, "写入被拒且内容保持不变"

    def test_row_equality_handles_nan(self):
        """第 3 轮对抗检视: ScreenerRow 支持包含 float('nan') 的等价性判定."""
        from ui.viewmodels.screener_view_model import ScreenerRow

        r1 = ScreenerRow(values=MappingProxyType({"pe": float("nan"), "code": "000001"}))
        r2 = ScreenerRow(values=MappingProxyType({"pe": float("nan"), "code": "000001"}))
        r3 = ScreenerRow(values=MappingProxyType({"pe": 10.5, "code": "000001"}))

        assert r1 == r2
        assert hash(r1) == hash(r2)
        assert r1 != r3

    def test_unchanged_slice_with_nan_reuses_reference(self, vm):
        """第 3 轮对抗检视: 真实 A 股数据常含 NaN (亏损/无分红), 切片内容未变时仍应复用引用命中 memo."""
        vm._full_results = pd.DataFrame({"ts_code": ["000001.SZ"], "pe_ttm": [float("nan")]})
        vm._update_pagination()
        ref1 = vm.state.current_page_rows

        # 再次更新 (切片内容等价, 仅追加其他页数据)
        vm._full_results = pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ"], "pe_ttm": [float("nan"), 15.0]})
        vm._update_pagination(page_size=1)
        assert vm.state.current_page_rows is ref1


class TestChangePage:
    def test_increment_within_bounds(self, vm):
        vm._full_results = pd.DataFrame({"A": range(100)})
        vm._update_pagination()
        vm._set_state(page_no=1)
        vm.change_page(1)
        assert vm.state.page_no == 2

    def test_decrement_within_bounds(self, vm):
        vm._full_results = pd.DataFrame({"A": range(100)})
        vm._update_pagination()
        vm._set_state(page_no=2)
        vm.change_page(-1)
        assert vm.state.page_no == 1

    def test_does_not_go_below_one(self, vm):
        vm._full_results = pd.DataFrame({"A": range(100)})
        vm._update_pagination()
        vm._set_state(page_no=1)
        vm.change_page(-1)
        assert vm.state.page_no == 1

    def test_does_not_exceed_total_pages(self, vm):
        vm._full_results = pd.DataFrame({"A": range(100)})
        vm._update_pagination()
        vm._set_state(page_no=2)
        vm.change_page(1)
        assert vm.state.page_no == 2

    def test_notifies_subscribers(self, vm):
        """change_page 通过 _set_state 通知订阅者（替代原 on_update 回调）。"""
        vm._full_results = pd.DataFrame({"A": range(100)})
        vm._update_pagination()
        vm._set_state(page_no=1)

        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))
        vm.change_page(1)

        assert len(snapshots) >= 1
        assert snapshots[-1].page_no == 2


class TestChangePageSize:
    def test_updates_page_size(self, vm):
        vm._full_results = pd.DataFrame({"A": range(100)})
        vm._update_pagination()
        vm.change_page_size(25)
        assert vm.state.page_size == 25

    def test_resets_to_page_one(self, vm):
        vm._full_results = pd.DataFrame({"A": range(100)})
        vm._update_pagination()
        vm._set_state(page_no=2)
        vm.change_page_size(25)
        assert vm.state.page_no == 1

    def test_ignores_non_positive(self, vm):
        vm._set_state(page_size=50)
        vm.change_page_size(0)
        assert vm.state.page_size == 50

    def test_ignores_negative(self, vm):
        vm._set_state(page_size=50)
        vm.change_page_size(-10)
        assert vm.state.page_size == 50

    def test_ignores_same_size(self, vm):
        vm._full_results = pd.DataFrame({"A": range(100)})
        vm._update_pagination()
        vm._set_state(page_no=2)
        vm.change_page_size(50)
        assert vm.state.page_no == 2

    def test_notifies_subscribers(self, vm):
        """change_page_size 通过 _notify 通知订阅者（替代原 on_update 回调）。"""
        vm._full_results = pd.DataFrame({"A": range(100)})
        vm._update_pagination()

        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))
        vm.change_page_size(25)

        assert len(snapshots) >= 1
        assert snapshots[-1].page_size == 25


class TestSwitchToHistory:
    def test_snapshots_state(self, vm):
        vm._full_results = pd.DataFrame({"A": [1, 2]})
        vm._set_state(page_no=3, sort_column="A", sort_ascending=False)
        vm._ai_buffer = [{"x": 1}]
        vm.switch_to_history()
        assert vm._realtime_snapshot is not None
        assert vm._realtime_snapshot.page_no == 3
        assert vm._realtime_snapshot.sort_column == "A"
        assert vm._realtime_snapshot.sort_ascending is False
        assert vm._realtime_snapshot.ai_buffer == [{"x": 1}]

    def test_snapshots_stream_cards_and_buffers(self, vm):
        """P1-3: switch_to_history 必须快照 stream_cards 和 stream_buffers。"""
        vm.start_stream_card("stock_1")
        vm.switch_to_history()
        assert vm._realtime_snapshot is not None
        assert vm._realtime_snapshot.stream_cards != ()
        assert len(vm._realtime_snapshot.stream_cards) == 1
        assert vm._realtime_snapshot.stream_cards[0].name == "stock_1"
        assert len(vm._realtime_snapshot.stream_buffers) == 1

    def test_clears_stream_cards_and_buffers_on_switch(self, vm):
        """P1-3: switch_to_history 后 state.stream_cards 和 _stream_buffers 必须清空。"""
        vm.start_stream_card("stock_1")
        vm.switch_to_history()
        assert vm.state.stream_cards == ()
        assert len(vm._stream_buffers) == 0

    def test_clears_results(self, vm):
        vm._full_results = pd.DataFrame({"A": [1]})
        vm.switch_to_history()
        assert vm._full_results is None

    def test_resets_page_and_sort(self, vm):
        vm._set_state(page_no=5, sort_column="B", sort_ascending=False)
        vm.switch_to_history()
        assert vm.state.page_no == 1
        assert vm.state.sort_column is None
        assert vm.state.sort_ascending is True

    def test_changes_mode(self, vm):
        vm.switch_to_history()
        assert vm.state.mode == "HISTORY"

    def test_noop_if_already_history(self, vm):
        vm._set_state(mode="HISTORY")
        vm._full_results = pd.DataFrame({"A": [1]})
        vm.switch_to_history()
        assert isinstance(vm._full_results, pd.DataFrame) and not vm._full_results.empty


class TestSwitchToRealtime:
    def test_restores_snapshot(self, vm):
        # UX-04: 150 行 (page_size=50) 使 page_no=3 合法 — 快照恢复语义验证
        vm._full_results = pd.DataFrame({"A": range(150)})
        vm._set_state(page_no=3, sort_column="A", sort_ascending=False)
        vm._ai_buffer = [{"x": 1}]
        vm.switch_to_history()
        vm.switch_to_realtime()
        assert vm.state.page_no == 3
        assert vm.state.sort_column == "A"
        assert vm.state.sort_ascending is False

    def test_restores_snapshot_clamps_page_no_after_filter_shrink(self, vm):
        """UX-04 对抗检视 MINOR-1 回归: HISTORY 中修改过滤后切回, 快照页码必须 clamp.

        攻击路径: REALTIME 150 行翻到第 3 页 → switch_to_history 快照 page_no=3 →
        HISTORY 中设置 stock_filter → switch_to_realtime 恢复全量数据但过滤生效,
        total_pages 缩小 → 未 clamp 时 page_no=3 越界 (空表格 + "第 3 页/共 1 页").
        """
        vm._full_results = pd.DataFrame({"ts_code": [f"{i:06d}.SZ" for i in range(150)]})
        vm._set_state(page_no=3)
        vm.switch_to_history()

        vm.set_stock_filter("000001")  # HISTORY 中过滤: 150 行 → 1 行

        vm.switch_to_realtime()
        assert vm.state.page_no == 1  # clamp 到过滤后合法范围
        assert vm.state.total_pages == 1
        assert vm.state.total_items == 1

    def test_restores_stream_cards_and_buffers(self, vm):
        """P1-3: switch_to_realtime 必须恢复 stream_cards 和 _stream_buffers。"""
        vm.start_stream_card("stock_1")
        vm.switch_to_history()
        vm.switch_to_realtime()
        assert len(vm.state.stream_cards) == 1
        assert vm.state.stream_cards[0].name == "stock_1"
        assert len(vm._stream_buffers) == 1

    def test_clears_snapshot(self, vm):
        vm._full_results = pd.DataFrame({"A": [1]})
        vm.switch_to_history()
        vm.switch_to_realtime()
        assert vm._realtime_snapshot is None

    def test_changes_mode(self, vm):
        vm.switch_to_history()
        vm.switch_to_realtime()
        assert vm.state.mode == "REALTIME"

    def test_merges_discarded_buffer(self, vm):
        vm._full_results = pd.DataFrame({"A": [1]})
        vm._ai_buffer = []
        vm.switch_to_history()
        vm._discarded_buffer = [{"y": 2}]
        vm.switch_to_realtime()
        assert {"y": 2} in vm._ai_buffer

    def test_noop_if_already_realtime(self, vm):
        """REALTIME 模式下 switch_to_realtime 不通知订阅者。"""
        vm._set_state(mode="REALTIME")
        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))
        vm.switch_to_realtime()
        assert len(snapshots) == 0

    def test_notifies_subscribers(self, vm):
        """从 HISTORY 切回 REALTIME 时通知订阅者（替代原 on_update 回调）。"""
        vm._full_results = pd.DataFrame({"A": [1]})
        vm.switch_to_history()

        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))
        vm.switch_to_realtime()

        assert len(snapshots) >= 1
        assert snapshots[-1].mode == "REALTIME"

    def test_restore_frame_atomic_no_history_content(self, vm):
        """H-1 (第 2 轮对抗检视): switch_to_realtime 单帧原子恢复.

        攻击路径: REALTIME 150 行第 3 页 → HISTORY (表格清空) → 切回 REALTIME。
        订阅快照断言: 仅 1 帧, 该帧 mode=REALTIME 且切片为恢复内容;
        不存在「mode=REALTIME + HISTORY 旧切片」或「新分页元数据 + 旧切片」中间帧。
        """
        vm._full_results = pd.DataFrame({"A": range(150)})
        vm._set_state(page_no=3)
        vm.switch_to_history()
        # HISTORY 切换单帧: mode + 空切片 + 分页归零 同帧, 表格已清空
        assert vm.state.mode == "HISTORY"
        assert vm.state.current_page_rows == ()
        assert vm.state.total_items == 0

        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))
        vm.switch_to_realtime()

        assert len(snapshots) == 1  # 单帧原子 (M-1 修复: 无中间帧)
        final = snapshots[0]
        assert final.mode == "REALTIME"
        assert final.total_items == 150
        assert len(final.current_page_rows) == 50  # 恢复第 3 页切片
        assert final.current_page_rows[0].values["A"] == 100  # 第 3 页首行
        assert final.page_no == 3


class TestLoadHistoryData:
    """load_history_data 状态原子性 (第 2 轮对抗检视 H-1: 原无任何测试).

    锁定「loading=False 与分页元数据/切片同帧原子产出」, 无「loading=False + 旧表格」陈旧帧。
    """

    def _patch_cache(self, df, side_effect=None):
        """mock CacheManager.screener_dao.get_history_records."""
        mock_records = AsyncMock(return_value=df)
        if side_effect is not None:
            mock_records.side_effect = side_effect
        return patch(
            "ui.viewmodels.history_mode_mixin.CacheManager",
            return_value=MagicMock(screener_dao=MagicMock(get_history_records=mock_records)),
        )

    @pytest.mark.asyncio
    async def test_loads_results_atomic_frame(self, vm):
        """单帧原子: loading=False 与分页/切片同帧; 帧1=loading=True, 帧2=最终一致帧."""
        df = pd.DataFrame({"ts_code": [f"{i:06d}.SZ" for i in range(100)], "ai_score": range(100)})
        with self._patch_cache(df):
            snapshots: list = []
            vm.subscribe(lambda s: snapshots.append(s))
            await vm.load_history_data("20260906")

        assert snapshots[0].loading is True  # 进入 loading
        final = snapshots[-1]
        assert final.loading is False
        assert final.total_items == 100
        assert len(final.current_page_rows) == 50
        assert final.page_no == 1
        assert final.sort_column == "ai_score"
        assert final.sort_ascending is False
        # 原子性: 仅 2 帧, 最终帧即为分页帧, 无「loading=False + 旧分页/旧切片」中间帧
        assert len(snapshots) == 2

    @pytest.mark.asyncio
    async def test_load_empty_results(self, vm):
        with self._patch_cache(pd.DataFrame()):
            await vm.load_history_data("20260906")

        assert vm.state.loading is False
        assert vm.state.total_items == 0
        assert vm.state.total_pages == 0
        assert vm.state.current_page_rows == ()

    @pytest.mark.asyncio
    async def test_load_no_ai_score_sort_column_none(self, vm):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"]})
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert vm.state.sort_column is None
        assert vm.state.total_items == 1

    @pytest.mark.asyncio
    async def test_load_exception_resets_loading_and_propagates(self, vm):
        with self._patch_cache(None, side_effect=RuntimeError("db down")):
            with pytest.raises(RuntimeError, match="db down"):
                await vm.load_history_data("20260906")

        assert vm.state.loading is False  # 异常路径仍复位 loading

    @pytest.mark.asyncio
    async def test_failure_keeps_last_committed_identity(self, vm):
        """ADD-UI-002: B 请求失败时, 标签/行/分页/警告仍完整归属上一次成功结果 A。"""
        df_a = pd.DataFrame(
            {
                "ts_code": ["A.SZ"],
                "ai_score": [1.0],
                "exec_warnings": ['[{"key": "warn_a"}]'],
            }
        )
        records = AsyncMock(side_effect=[df_a, RuntimeError("db down")])
        with patch(
            "ui.viewmodels.history_mode_mixin.CacheManager",
            return_value=MagicMock(screener_dao=MagicMock(get_history_records=records)),
        ):
            await vm.load_history_data("20260906", run_id="runA")
            before = vm.state
            assert before.status_message is not None
            assert before.current_page_rows and before.current_page_rows[0].values["ts_code"] == "A.SZ"
            assert before.warnings, "前置条件: A 必须带有自身警告"
            with pytest.raises(RuntimeError, match="db down"):
                await vm.load_history_data("20260907", run_id="runB")

        assert vm.state.loading is False
        assert vm.state.status_message == before.status_message, "失败后标签必须保持 A, 不得标 B"
        assert [r.values["ts_code"] for r in vm.state.current_page_rows] == ["A.SZ"]
        assert vm.state.warnings == before.warnings
        assert (vm.state.page_no, vm.state.total_items) == (before.page_no, before.total_items)

    @pytest.mark.asyncio
    async def test_cancelled_load_keeps_last_committed_identity(self, vm):
        """ADD-UI-002/R2: B 请求取消时保持 A 身份, 并继续传播 CancelledError。"""
        df_a = pd.DataFrame({"ts_code": ["A.SZ"], "ai_score": [1.0], "exec_warnings": [[]]})
        records = AsyncMock(side_effect=[df_a, asyncio.CancelledError()])
        with patch(
            "ui.viewmodels.history_mode_mixin.CacheManager",
            return_value=MagicMock(screener_dao=MagicMock(get_history_records=records)),
        ):
            await vm.load_history_data("20260906", run_id="runA")
            before = vm.state
            with pytest.raises(asyncio.CancelledError):
                await vm.load_history_data("20260907", run_id="runB")

        assert vm.state.loading is False
        assert vm.state.status_message == before.status_message
        assert [r.values["ts_code"] for r in vm.state.current_page_rows] == ["A.SZ"]
        assert vm.state.warnings == before.warnings

    @pytest.mark.asyncio
    async def test_empty_success_date_commits_its_own_identity(self, vm):
        """ADD-UI-002: 区间外日期成功返回空集时, 全帧切换为 B+空表, 不残留 A 行。"""
        df_a = pd.DataFrame({"ts_code": ["A.SZ"], "ai_score": [1.0], "exec_warnings": [[]]})
        records = AsyncMock(side_effect=[df_a, pd.DataFrame()])
        with patch(
            "ui.viewmodels.history_mode_mixin.CacheManager",
            return_value=MagicMock(screener_dao=MagicMock(get_history_records=records)),
        ):
            await vm.load_history_data("20260906", run_id="runA")
            await vm.load_history_data("19900101", run_id="runB")

        assert vm.state.status_message is not None
        assert vm.state.status_message.params["label"] == "#runB"
        assert vm.state.current_page_rows == ()
        assert vm.state.total_items == 0

    @pytest.mark.asyncio
    async def test_load_discarded_when_mode_switched_during_await(self, vm):
        """M-UI-05: DAO await 期间用户切回 REALTIME, 迟到的历史写回必须丢弃 (丢失更新回归).

        修复前: load_history_data 在 DAO await 后无条件写 _full_results, 用户切回实时态
        后迟到的历史数据覆盖 switch_to_realtime 刚恢复的实时快照 (历史数据污染实时表格)。
        修复后: mode guard 检测加载前后 mode 不一致即丢弃并复位 loading。
        """
        history_df = pd.DataFrame({"ts_code": ["000001.SZ", "600000.SH"], "ai_score": [1.0, 2.0]})
        vm._full_results = pd.DataFrame({"ts_code": ["300750.SZ"], "ai_score": [9.0]})

        def _dao_during_mode_switch(*args, **kwargs):
            vm.switch_to_realtime()  # 模拟 DAO await 期间用户切回实时态
            return history_df

        with self._patch_cache(history_df, side_effect=_dao_during_mode_switch):
            vm.switch_to_history()  # 生产路径: 先切 HISTORY 再加载
            await vm.load_history_data("20260906")

        assert set(vm._full_results["ts_code"]) == {"300750.SZ"}, "迟到的历史写回不得污染实时数据"
        assert vm.state.loading is False

    @pytest.mark.asyncio
    async def test_load_concurrent_with_sort_keeps_history_rows(self, vm):
        """M-UI-05: load_history_data 与 sort_data 并发不丢历史行 (丢失更新回归).

        修复前: sort_data 的旧数据排序写回若落在 load 的「DAO await → 写回」之后,
        会覆盖刚载入的历史数据 (历史行永久丢失)。
        修复后: 同锁互斥, 任一完成序下历史行守恒 (sort 先到则因空表 early-return,
        load 写回; load 先到则 sort 锁内基于最新历史数据排序)。
        """
        history_df = pd.DataFrame({"ts_code": ["000001.SZ", "600000.SH"], "ai_score": [1.0, 2.0]})
        with self._patch_cache(history_df):
            await asyncio.gather(vm.load_history_data("20260906"), vm.sort_data("ai_score", True))

        assert set(vm._full_results["ts_code"]) == {"000001.SZ", "600000.SH"}, "并发排序不得丢失历史行"


class TestLoadHistoryExecWarningsRestore:
    """CRITICAL-02 (R21/BT-03)：历史回看必须还原执行期 warnings，不得把「已知不可信」
    伪装成「无警告」（原先固定在 ``load_history_data`` 内写死 ``warnings=()``）。

    语义区分（R21）：
    - 非空数组 → 还原为该组 Message；
    - 空数组 ``[]`` → 空元组（「已记录且无警告」）；
    - NULL / 列缺失（存量记录，或历史路径未落该列）→ 「未记录执行上下文」哨兵，非空。
    """

    def _patch_cache(self, df):
        """mock CacheManager.screener_dao.get_history_records."""
        mock_records = AsyncMock(return_value=df)
        return patch(
            "ui.viewmodels.history_mode_mixin.CacheManager",
            return_value=MagicMock(screener_dao=MagicMock(get_history_records=mock_records)),
        )

    @pytest.mark.asyncio
    async def test_load_restores_exec_warnings(self, vm):
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "ai_score": [80],
                "exec_warnings": [
                    [
                        {"key": "strategy_param_auto_adjusted", "params": {"min": 1.0, "adjusted_max": 9.0}},
                        {"key": "strategy_ai_risk_check_skipped", "params": {}},
                    ]
                ],
            }
        )
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert [m.key for m in vm.state.warnings] == [
            "strategy_param_auto_adjusted",
            "strategy_ai_risk_check_skipped",
        ]
        assert vm.state.warnings[0].params == {"min": 1.0, "adjusted_max": 9.0}

    @pytest.mark.asyncio
    async def test_load_null_exec_warnings_marks_unrecorded(self, vm):
        """列值为 NULL → 「未记录」哨兵（非空），不得渲染成「无警告」的空 warnings。"""
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_score": [80], "exec_warnings": [None]})
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        # 断言是 1 元素哨兵元组（非空），与空元组的「无警告」语义不同
        assert vm.state.warnings == (Message("screener_history_exec_context_unrecorded"),)

    @pytest.mark.asyncio
    async def test_load_missing_exec_warnings_column_marks_unrecorded(self, vm):
        """列缺失（存量记录）同样走「未记录」分支。"""
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_score": [80]})
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert vm.state.warnings == (Message("screener_history_exec_context_unrecorded"),)

    @pytest.mark.asyncio
    async def test_load_empty_exec_warnings_is_no_warning(self, vm):
        """空数组 = 「已记录且无警告」→ 空元组，与 NULL 的「未记录」区分。"""
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_score": [80], "exec_warnings": [[]]})
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert vm.state.warnings == ()

    def test_restore_exec_warnings_helper_empty_df(self, vm):
        """空 df（无记录可展示）→ 空元组，不产生误导性「未记录」横幅。"""
        assert ScreenerViewModel._restore_exec_warnings(pd.DataFrame()) == ()
        assert ScreenerViewModel._restore_exec_warnings(None) == ()

    # --- UIR-F09-003：全部策略合并多 run 时按运行来源聚合执行警告（R21） ---

    @pytest.mark.asyncio
    async def test_all_strategies_aggregates_every_run_warning(self, vm):
        """GWT 1: 同日两 run，首行 [] 不得清空横幅，后续 run 的警告必须保留。"""
        df = pd.DataFrame(
            {
                "run_id": ["runA", "runB"],
                "trade_date": ["20260906", "20260906"],
                "strategy_name": ["s1", "s2"],
                "ai_score": [90, 80],
                "exec_warnings": [[], [{"key": "strategy_ai_risk_check_skipped", "params": {}}]],
            }
        )
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert [m.key for m in vm.state.warnings] == ["strategy_ai_risk_check_skipped"]

    @pytest.mark.asyncio
    async def test_all_strategies_row_order_equivalent(self, vm):
        """GWT 2: 交换行序结果等价（集合不变）。"""

        def _df(order):
            values = {"runA": [], "runB": [{"key": "strategy_ai_risk_check_skipped", "params": {}}]}
            return pd.DataFrame(
                {
                    "run_id": order,
                    "trade_date": ["20260906"] * len(order),
                    "strategy_name": ["s"] * len(order),
                    "ai_score": [1] * len(order),
                    "exec_warnings": [values[r] for r in order],
                }
            )

        with self._patch_cache(_df(["runA", "runB"])):
            await vm.load_history_data("20260906")
        keys_ab = {m.key for m in vm.state.warnings}
        with self._patch_cache(_df(["runB", "runA"])):
            await vm.load_history_data("20260906")
        keys_ba = {m.key for m in vm.state.warnings}

        assert keys_ab == keys_ba == {"strategy_ai_risk_check_skipped"}

    @pytest.mark.asyncio
    async def test_all_strategies_empty_plus_null_marks_unrecorded(self, vm):
        """GWT 3: 一个 run 为 []（已记录无警告）另一个为 NULL → 必须有「未记录」哨兵。"""
        df = pd.DataFrame(
            {
                "run_id": ["runA", "runB"],
                "trade_date": ["20260906", "20260906"],
                "strategy_name": ["s1", "s2"],
                "ai_score": [90, 80],
                "exec_warnings": [[], None],
            }
        )
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert vm.state.warnings == (Message("screener_history_exec_context_unrecorded"),)

    @pytest.mark.asyncio
    async def test_same_run_repeated_warning_shown_once(self, vm):
        """GWT 4: 同一 run 的 100 行相同警告只显示一次（同 run 重复行不刷屏）。"""
        warning = [{"key": "strategy_ai_risk_check_skipped", "params": {}}]
        df = pd.DataFrame(
            {
                "run_id": ["runX"] * 100,
                "trade_date": ["20260906"] * 100,
                "strategy_name": ["s"] * 100,
                "ai_score": list(range(100)),
                "exec_warnings": [warning for _ in range(100)],
            }
        )
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert [m.key for m in vm.state.warnings] == ["strategy_ai_risk_check_skipped"]

    @pytest.mark.asyncio
    async def test_different_runs_same_warning_retain_identity(self, vm):
        """不同 run 的相同警告保留 run 标识（不跨来源合并）。"""
        warning = [{"key": "strategy_ai_risk_check_skipped", "params": {}}]
        df = pd.DataFrame(
            {
                "run_id": ["runA", "runB"],
                "trade_date": ["20260906", "20260906"],
                "strategy_name": ["s1", "s2"],
                "ai_score": [90, 80],
                "exec_warnings": [warning, list(warning)],
            }
        )
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert [m.key for m in vm.state.warnings] == [
            "strategy_ai_risk_check_skipped",
            "strategy_ai_risk_check_skipped",
        ]

    @pytest.mark.asyncio
    async def test_same_run_inconsistent_is_conservative_union(self, vm):
        """同 run 既记录又缺失 → 保守并集：保留已知警告 + 保留「未记录」哨兵。"""
        df = pd.DataFrame(
            {
                "run_id": ["runA", "runA"],
                "trade_date": ["20260906", "20260906"],
                "strategy_name": ["s", "s"],
                "ai_score": [90, 80],
                "exec_warnings": [[{"key": "strategy_ai_risk_check_skipped", "params": {}}], None],
            }
        )
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert vm.state.warnings == (
            Message("strategy_ai_risk_check_skipped"),
            Message("screener_history_exec_context_unrecorded"),
        )

    @pytest.mark.asyncio
    async def test_invalid_json_exec_warnings_marks_unrecorded(self, vm):
        """非法 JSON 按「未知」处理，不得丢弃为「干净」（R21）。"""
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_score": [80], "exec_warnings": ["{not-json"]})
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert vm.state.warnings == (Message("screener_history_exec_context_unrecorded"),)

    # --- D16-009：合法数组内成员损坏不得洗成「已记录且无警告」 ---

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", [[None], [{"params": {}}], ["not-a-member"], [{"key": ""}]])
    async def test_all_corrupt_members_mark_corrupted(self, vm, raw):
        """数组可解析但成员全坏 → 损坏哨兵，必须与 ``[]``（无警告）区分。"""
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ai_score": [80], "exec_warnings": [raw]})
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert vm.state.warnings == (Message("screener_history_exec_context_corrupted"),)

    @pytest.mark.asyncio
    async def test_mixed_members_keep_valid_warning_and_mark_corrupted(self, vm):
        """混合合法/非法成员：保留已知警告，同时追加损坏提示（不只报其中一种）。"""
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "ai_score": [80],
                "exec_warnings": [[{"key": "strategy_ai_risk_check_skipped", "params": {}}, None]],
            }
        )
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert vm.state.warnings == (
            Message("strategy_ai_risk_check_skipped"),
            Message("screener_history_exec_context_corrupted"),
        )

    @pytest.mark.asyncio
    async def test_damaged_params_keep_warning_and_mark_corrupted(self, vm):
        """params 类型损坏：保留可识别 warning key + 合法成员的完整 params，并标记损坏。"""
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "ai_score": [80],
                "exec_warnings": [
                    [
                        {"key": "strategy_ai_risk_check_skipped", "params": "oops"},
                        {"key": "strategy_param_auto_adjusted", "params": {"min": 1.0, "adjusted_max": 9.0}},
                    ]
                ],
            }
        )
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert vm.state.warnings == (
            Message("strategy_ai_risk_check_skipped"),
            Message("strategy_param_auto_adjusted", {"min": 1.0, "adjusted_max": 9.0}),
            Message("screener_history_exec_context_corrupted"),
        )

    @pytest.mark.asyncio
    async def test_corrupt_run_union_keeps_other_run_warning(self, vm):
        """跨 run 并集：一个 run 损坏、另一个 run 有合法警告 → 两者都保留，不互相覆盖。"""
        df = pd.DataFrame(
            {
                "run_id": ["runA", "runB"],
                "trade_date": ["20260906", "20260906"],
                "strategy_name": ["s1", "s2"],
                "ai_score": [90, 80],
                "exec_warnings": [[{"key": "strategy_ai_risk_check_skipped", "params": {}}], [None]],
            }
        )
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert vm.state.warnings == (
            Message("strategy_ai_risk_check_skipped"),
            Message("screener_history_exec_context_corrupted"),
        )

    @pytest.mark.asyncio
    async def test_same_run_repeated_corruption_shown_once(self, vm):
        """同一 run 的 100 行相同损坏只显示一次损坏哨兵（同 run 去重）。"""
        df = pd.DataFrame(
            {
                "run_id": ["runX"] * 100,
                "trade_date": ["20260906"] * 100,
                "strategy_name": ["s"] * 100,
                "ai_score": list(range(100)),
                "exec_warnings": [[None] for _ in range(100)],
            }
        )
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert vm.state.warnings == (Message("screener_history_exec_context_corrupted"),)

    @pytest.mark.asyncio
    async def test_json_string_member_corruption_marks_corrupted(self, vm):
        """raw SQL 路径的 JSON 字符串：可整体解析但含坏成员时同样标记损坏。"""
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "ai_score": [80],
                "exec_warnings": ['[{"key": "strategy_ai_risk_check_skipped", "params": {}}, null]'],
            }
        )
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        assert vm.state.warnings == (
            Message("strategy_ai_risk_check_skipped"),
            Message("screener_history_exec_context_corrupted"),
        )

    @pytest.mark.asyncio
    async def test_missing_run_id_uses_date_strategy_sentinel_group(self, vm):
        """旧记录缺 run_id → 以 (trade_date, strategy_name) 哨兵组聚合（不伪造精确 run 来源）。"""
        warning = [{"key": "strategy_ai_risk_check_skipped", "params": {}}]
        df = pd.DataFrame(
            {
                "trade_date": ["20260906", "20260906", "20260907"],
                "strategy_name": ["s1", "s1", "s2"],
                "ai_score": [90, 80, 70],
                "exec_warnings": [warning, list(warning), None],
            }
        )
        with self._patch_cache(df):
            await vm.load_history_data("20260906")

        # 前两行同组去重为 1；第三行（缺 run_id 但 date/strategy 不同）为 NULL → 未记录哨兵。
        assert vm.state.warnings == (
            Message("strategy_ai_risk_check_skipped"),
            Message("screener_history_exec_context_unrecorded"),
        )


class TestGetExportData:
    def test_returns_none_for_none_results(self, vm):
        vm._full_results = None
        assert vm.get_export_data() is None

    def test_returns_none_for_empty_df(self, vm):
        vm._full_results = pd.DataFrame()
        assert vm.get_export_data() is None

    def test_returns_dataframe(self, vm):
        vm._full_results = pd.DataFrame({"A": [1, 2]})
        result = vm.get_export_data()
        assert result is not None
        assert len(result) == 2


class TestExportResultsEmpty:
    @pytest.mark.asyncio
    async def test_returns_none_and_message_for_none(self, vm):
        vm._full_results = None
        path, msg = await vm.export_results("/tmp/test.csv")
        assert path is None
        assert msg == "No data to export"

    @pytest.mark.asyncio
    async def test_returns_none_and_message_for_empty(self, vm):
        vm._full_results = pd.DataFrame()
        path, msg = await vm.export_results("/tmp/test.csv")
        assert path is None
        assert msg == "No data to export"


class TestTaskManagerSubscription:
    """Tests for TaskManager subscribe/unsubscribe moved from View to ViewModel."""

    @patch("ui.viewmodels.screener_view_model.TaskManager")
    def test_subscribe_task_manager(self, mock_tm_cls, vm):
        vm.subscribe_task_manager()
        mock_tm_cls.return_value.subscribe.assert_called_once_with(vm._on_tasks_updated)

    @patch("ui.viewmodels.screener_view_model.TaskManager")
    def test_unsubscribe_task_manager(self, mock_tm_cls, vm):
        vm.unsubscribe_task_manager()
        mock_tm_cls.return_value.unsubscribe.assert_called_once_with(vm._on_tasks_updated)

    def test_on_tasks_updated_triggers_unlock_when_no_running_tasks(self, vm):
        """策略任务完成时，state.task_unlocked 设为 True（替代原 on_task_unlock 回调）。"""
        vm._strategy_submitted = True
        vm._on_tasks_updated([])
        assert vm.state.task_unlocked is True
        assert vm._strategy_submitted is False

    def test_on_tasks_updated_no_unlock_when_tasks_running(self, vm):
        vm._strategy_submitted = True
        mock_task = MagicMock()
        mock_task.task_type = Message("task_type_ai_screening")
        mock_task.status.name = "RUNNING"
        vm._on_tasks_updated([mock_task])
        assert vm.state.task_unlocked is False
        assert vm._strategy_submitted is True

    def test_on_tasks_updated_no_unlock_without_submission(self, vm):
        vm._strategy_submitted = False
        vm._on_tasks_updated([])
        assert vm.state.task_unlocked is False

    def test_on_tasks_updated_no_unlock_when_queued(self, vm):
        vm._strategy_submitted = True
        mock_task = MagicMock()
        mock_task.task_type = Message("task_type_ai_screening")
        mock_task.status.name = "QUEUED"
        vm._on_tasks_updated([mock_task])
        assert vm.state.task_unlocked is False

    def test_on_tasks_updated_unlocks_when_task_completed(self, vm):
        vm._strategy_submitted = True
        mock_task = MagicMock()
        mock_task.task_type = Message("task_type_ai_screening")
        mock_task.status.name = "COMPLETED"
        vm._on_tasks_updated([mock_task])
        assert vm.state.task_unlocked is True
        assert vm._strategy_submitted is False

    def test_on_tasks_updated_ignores_non_strategy_tasks(self, vm):
        vm._strategy_submitted = True
        mock_task = MagicMock()
        mock_task.task_type = Message("task_type_other")
        mock_task.status.name = "RUNNING"
        vm._on_tasks_updated([mock_task])
        # Non-strategy task doesn't block unlock
        assert vm.state.task_unlocked is True

    @patch("ui.viewmodels.screener_view_model.TaskManager")
    def test_dispose_unsubscribes(self, mock_tm_cls, vm):
        vm.dispose()
        mock_tm_cls.return_value.unsubscribe.assert_called_once_with(vm._on_tasks_updated)

    def test_strategy_submitted_flag_initially_false(self, vm):
        assert vm._strategy_submitted is False

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_task_unlocked_initially_false(self, mock_dp, mock_sm, mock_rm):
        """VM 不再有 on_task_unlock 回调；state.task_unlocked 默认为 False。"""
        vm = ScreenerViewModel()
        assert vm.state.task_unlocked is False


# ============================================================================
# R.2.1: select_strategy command + _compute_tier_hint 内聚到 VM
# ============================================================================


class TestScreenerViewModelSelectStrategy:
    """R.2.1: select_strategy command — 选中策略 + 计算 tier_hint 内聚到 VM。"""

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_select_strategy_updates_state(self, mock_dp, mock_sm, mock_rm):
        """select_strategy(key) 更新 state.selected_strategy + state.tier_hint。"""
        vm = ScreenerViewModel()
        with patch.object(ScreenerViewModel, "_compute_tier_hint", return_value=None):
            vm.select_strategy("momentum_breakout")
        assert vm.state.selected_strategy == "momentum_breakout"
        assert vm.state.tier_hint is None

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_select_strategy_none_clears_state(self, mock_dp, mock_sm, mock_rm):
        """select_strategy(None) 清空 selected_strategy + tier_hint。"""
        vm = ScreenerViewModel()
        vm._set_state(selected_strategy="old_key", tier_hint="sys_strategy_tier_hint")
        with patch.object(ScreenerViewModel, "_compute_tier_hint", return_value=None):
            vm.select_strategy(None)
        assert vm.state.selected_strategy is None
        assert vm.state.tier_hint is None

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_select_strategy_with_tier_hint(self, mock_dp, mock_sm, mock_rm):
        """select_strategy(key) 档位不足时 tier_hint 为 i18n key（非翻译值，§3.2）。"""
        vm = ScreenerViewModel()
        with patch.object(ScreenerViewModel, "_compute_tier_hint", return_value="sys_strategy_tier_hint"):
            vm.select_strategy("ai_llm_v")
        assert vm.state.selected_strategy == "ai_llm_v"
        assert vm.state.tier_hint == "sys_strategy_tier_hint"

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_select_strategy_notifies_subscribers(self, mock_dp, mock_sm, mock_rm):
        """select_strategy 必须通知订阅者（state 变化传播）。"""
        vm = ScreenerViewModel()
        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))
        with patch.object(ScreenerViewModel, "_compute_tier_hint", return_value=None):
            vm.select_strategy("momentum_breakout")
        assert len(snapshots) == 1
        assert snapshots[0].selected_strategy == "momentum_breakout"
        assert snapshots[0].tier_hint is None


class TestScreenerViewModelLoadStrategies:
    """R.2.6.1: load_strategies command — 加载策略列表到 state (业务状态迁入 VM)."""

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_load_strategies_updates_state(self, mock_dp, mock_sm, mock_rm):
        """load_strategies() 成功时更新 state.strategies_with_dep + state.strategies_loaded=True."""
        vm = ScreenerViewModel()
        mock_strategy = MagicMock()
        mock_strategy.name_key = "strategy_value_name"
        mock_strategy.supports_ai = False  # AI-05: value 值策略不触发 AI 分析
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)
        mock_strategies = {"value": {"name": "价值策略", "missing_apis": []}}
        vm.strategy_mgr.get_all_with_dependencies = MagicMock(return_value=mock_strategies)

        vm.load_strategies()

        assert vm.state.strategies_loaded is True
        # D10: dict 收敛为不可变 StrategyDepRow 行 (name → name_key raw i18n key)
        assert vm.state.strategies_with_dep == (
            StrategyDepRow(key="value", name_key="strategy_value_name", supports_ai=False),
        )

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_load_strategies_notifies_subscribers(self, mock_dp, mock_sm, mock_rm):
        """load_strategies() 必须通知订阅者 (state 变化传播)."""
        vm = ScreenerViewModel()
        vm.strategy_mgr.get_all_with_dependencies = MagicMock(return_value={})
        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))

        vm.load_strategies()

        assert len(snapshots) == 1
        assert snapshots[0].strategies_loaded is True

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_load_strategies_failure_sets_error_status(self, mock_dp, mock_sm, mock_rm):
        """load_strategies() 失败时设置 status_message=Message('screener_load_failed') + status_color='error'."""
        vm = ScreenerViewModel()
        vm.strategy_mgr.get_all_with_dependencies = MagicMock(side_effect=RuntimeError("DB error"))

        vm.load_strategies()

        assert vm.state.strategies_loaded is False
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "screener_load_failed"
        assert vm.state.status_color == "error"


class TestScreenerViewModelUpdateStrategyDesc:
    """R.2.6.2: update_strategy_desc command — 更新策略描述+颜色到 state (业务状态迁入 VM).

    VM 不感知 AppColors (§3.2), state.strategy_desc_color 产出语义标识符
    ("default"/"warning"), View 渲染时映射到 AppColors.
    state.strategy_desc 为 Message (desc_key + params), View 渲染时翻译.
    """

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_update_strategy_desc_none_clears_state(self, mock_dp, mock_sm, mock_rm):
        """update_strategy_desc(None) 清空 desc + color=default."""
        vm = ScreenerViewModel()
        vm.update_strategy_desc(None)
        assert vm.state.strategy_desc is None
        assert vm.state.strategy_desc_color == "default"

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_update_strategy_desc_with_strategy_obj_uses_dynamic_description(self, mock_dp, mock_sm, mock_rm):
        """update_strategy_desc(key) 当 strategy_obj 存在时调 get_dynamic_description(defaults)."""
        from core.i18n import Message

        vm = ScreenerViewModel()
        mock_strategy = MagicMock()
        mock_strategy.get_parameters.return_value = [{"name": "rsi", "default": 30}]
        expected_msg = Message("strategy_rsi_desc", {"threshold": 30})
        mock_strategy.get_dynamic_description.return_value = expected_msg
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)
        vm.strategy_mgr.get_all_with_dependencies = MagicMock(return_value={})

        vm.update_strategy_desc("rsi_strategy")

        mock_strategy.get_dynamic_description.assert_called_once_with({"rsi": 30})
        assert vm.state.strategy_desc == expected_msg
        assert vm.state.strategy_desc_color == "default"

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_update_strategy_desc_with_missing_apis_sets_warning_color(self, mock_dp, mock_sm, mock_rm):
        """update_strategy_desc(key) 当 dep_info.missing_apis 非空时 color='warning' + params 追加 missing_apis."""
        from core.i18n import Message

        vm = ScreenerViewModel()
        mock_strategy = MagicMock()
        mock_strategy.get_parameters.return_value = []
        mock_strategy.get_dynamic_description.return_value = Message("strategy_value_desc", {})
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)
        vm.strategy_mgr.get_all_with_dependencies = MagicMock(return_value={"value": {"missing_apis": ["daily_basic"]}})

        vm.update_strategy_desc("value")

        # strategy_desc 为 Message, params 含 missing_apis 字段 (逗号分隔字符串)
        assert vm.state.strategy_desc is not None
        assert vm.state.strategy_desc.key == "strategy_value_desc"
        assert vm.state.strategy_desc.params["missing_apis"] == "daily_basic"
        assert vm.state.strategy_desc_color == "warning"

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_update_strategy_desc_with_params_uses_provided_params(self, mock_dp, mock_sm, mock_rm):
        """update_strategy_desc(key, params=...) 用提供的 params 而非默认参数调 get_dynamic_description."""
        from core.i18n import Message

        vm = ScreenerViewModel()
        mock_strategy = MagicMock()
        mock_strategy.get_parameters.return_value = [{"name": "rsi", "default": 30}]
        expected_msg = Message("strategy_rsi_desc", {"threshold": 15})
        mock_strategy.get_dynamic_description.return_value = expected_msg
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)
        vm.strategy_mgr.get_all_with_dependencies = MagicMock(return_value={})

        vm.update_strategy_desc("rsi_strategy", params={"rsi": 15})

        mock_strategy.get_dynamic_description.assert_called_once_with({"rsi": 15})
        assert vm.state.strategy_desc == expected_msg

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_update_strategy_desc_fallback_to_get_strategy_desc_when_no_obj(self, mock_dp, mock_sm, mock_rm):
        """update_strategy_desc(key) 当 strategy_obj 不存在时回退到 vm.get_strategy_desc(key)."""
        from core.i18n import Message

        vm = ScreenerViewModel()
        vm.strategy_mgr.get_strategy = MagicMock(return_value=None)
        vm.strategy_mgr.get_all_with_dependencies = MagicMock(return_value={})
        fallback_msg = Message("strategy_unknown_desc", {})
        vm.get_strategy_desc = MagicMock(return_value=fallback_msg)

        vm.update_strategy_desc("unknown")

        vm.get_strategy_desc.assert_called_once_with("unknown")
        assert vm.state.strategy_desc == fallback_msg
        assert vm.state.strategy_desc_color == "default"

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_update_strategy_desc_notifies_subscribers(self, mock_dp, mock_sm, mock_rm):
        """update_strategy_desc() 必须通知订阅者 (state 变化传播)."""
        vm = ScreenerViewModel()
        vm.strategy_mgr.get_all_with_dependencies = MagicMock(return_value={})
        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))

        vm.update_strategy_desc(None)

        assert len(snapshots) == 1
        assert snapshots[0].strategy_desc is None

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_update_strategy_desc_exception_resets_to_default(self, mock_dp, mock_sm, mock_rm):
        """update_strategy_desc() 异常时降级为空 desc + default color (G2 M2: 防护 slider 高频场景)."""
        vm = ScreenerViewModel()
        vm.strategy_mgr.get_strategy = MagicMock(side_effect=RuntimeError("DB error"))

        vm.update_strategy_desc("broken_strategy")

        assert vm.state.strategy_desc is None
        assert vm.state.strategy_desc_color == "default"


class TestScreenerViewModelStrategyParams:
    """D3: 策略参数草稿下沉 VM — init/set/reset 三命令与不可变快照契约."""

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_init_strategy_params_sets_defaults(self, mock_dp, mock_sm, mock_rm):
        """init_strategy_params: 非 ai 参数用定义 default, 保证草稿同步 selected_strategy."""
        vm = ScreenerViewModel()
        vm.get_strategy_params = MagicMock(
            return_value=[
                {"name": "top_n", "default": 50},
                {"name": "ai_system_prompt", "default": ""},
            ]
        )
        vm.get_base_prompt = MagicMock(return_value="base prompt text")

        vm.init_strategy_params("value")

        assert vm.state.strategy_params == {"top_n": 50, "ai_system_prompt": "base prompt text"}

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_init_strategy_params_ai_prompt_falls_back_to_default(self, mock_dp, mock_sm, mock_rm):
        """init_strategy_params: base_prompt 为空时 ai_system_prompt 回退到 default."""
        vm = ScreenerViewModel()
        vm.get_strategy_params = MagicMock(
            return_value=[
                {"name": "ai_system_prompt", "default": "fallback"},
            ]
        )
        vm.get_base_prompt = MagicMock(return_value="")

        vm.init_strategy_params("value")

        assert vm.state.strategy_params == {"ai_system_prompt": "fallback"}

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_set_strategy_param_updates_immutable_snapshot(self, mock_dp, mock_sm, mock_rm):
        """set_strategy_param: 更新生成新 dict, 旧引用不受影响 (不可变快照)."""
        vm = ScreenerViewModel()
        vm._set_state(strategy_params={"top_n": 50, "pe": 10})
        original = vm.state.strategy_params
        # M12-017 根因护栏: _set_state 直接注入可变 dict 时, 必须经 MappingProxyType 冻结
        assert type(vm.state.strategy_params) is MappingProxyType

        vm.set_strategy_param("top_n", 100)

        assert vm.state.strategy_params == {"top_n": 100, "pe": 10}
        assert original == {"top_n": 50, "pe": 10}  # 旧快照未被原地修改

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_reset_strategy_params_clears_draft(self, mock_dp, mock_sm, mock_rm):
        """reset_strategy_params: 取消选中策略时清空草稿."""
        vm = ScreenerViewModel()
        vm._set_state(strategy_params={"top_n": 50})

        vm.reset_strategy_params()

        assert vm.state.strategy_params == {}

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_get_strategy_params_injects_ai_prompt_in_advanced_group(self, mock_dp, mock_sm, mock_rm):
        """get_strategy_params: 自动注入 ai_system_prompt 且必须归入 advanced 分组 (折叠防视口塌陷)."""
        mock_sm.return_value.get_strategy_params.return_value = [
            {"name": "param1", "type": "number", "default": 10},
        ]
        vm = ScreenerViewModel()
        params = vm.get_strategy_params("dummy_strategy")
        ai_params = [p for p in params if p.get("name") == "ai_system_prompt"]
        assert len(ai_params) == 1
        assert ai_params[0]["group"] == "advanced"
        assert ai_params[0]["type"] == "textarea"


class TestScreenerViewModelSetHistoryViewingStatus:
    """R.2.6.3: set_history_viewing_status command — 历史查看状态迁入 VM state.

    VM 接收 raw strategy_name (i18n key) + run_id, 构造 Message 存入 state.
    VM 不感知 locale (§3.2), View 渲染时翻译 label_key 后缀 params.
    """

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_set_history_viewing_status_with_run_id(self, mock_dp, mock_sm, mock_rm):
        """run_id 非空 → label='#run_id[:8]' (locale-independent, 直接存入 params)."""
        vm = ScreenerViewModel()
        vm.set_history_viewing_status("2024-12-27", run_id="abc12345def")
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "screener_history_viewing"
        assert vm.state.status_message.params == {"date": "2024-12-27", "label": "#abc12345"}
        assert vm.state.status_color == "info"

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_set_history_viewing_status_with_strategy_name(self, mock_dp, mock_sm, mock_rm):
        """strategy_name 非空 → label_key=strategy_name (View 渲染时翻译)."""
        vm = ScreenerViewModel()
        vm.set_history_viewing_status("2024-12-27", strategy_name="strategy_value_name")
        assert vm.state.status_message is not None
        assert vm.state.status_message.params == {"date": "2024-12-27", "label_key": "strategy_value_name"}

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_set_history_viewing_status_all_strategies(self, mock_dp, mock_sm, mock_rm):
        """strategy_name=None, run_id=None → label_key='screener_all_strategies'."""
        vm = ScreenerViewModel()
        vm.set_history_viewing_status("2024-12-27")
        assert vm.state.status_message is not None
        assert vm.state.status_message.params == {"date": "2024-12-27", "label_key": "screener_all_strategies"}

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_set_history_viewing_status_notifies_subscribers(self, mock_dp, mock_sm, mock_rm):
        """set_history_viewing_status() 必须通知订阅者 (state 变化传播)."""
        vm = ScreenerViewModel()
        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))
        vm.set_history_viewing_status("2024-12-27", strategy_name="strategy_value_name")
        assert len(snapshots) == 1
        assert snapshots[0].status_message is not None
        assert snapshots[0].status_message.key == "screener_history_viewing"


class TestScreenerViewModelComputeTierHint:
    """R.2.1: _compute_tier_hint 覆盖 None / 已知策略 / 未知策略 3 路径。

    返回 i18n key（非翻译值），符合 §3.2 "VM 只产出 i18n key"。
    """

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_compute_tier_hint_none_strategy(self, mock_dp, mock_sm, mock_rm):
        """路径1: selected_strategy=None → 返回 None。"""
        vm = ScreenerViewModel()
        assert vm._compute_tier_hint(None) is None

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_compute_tier_hint_tier_sufficient(self, mock_dp, mock_sm, mock_rm):
        """路径2: 已知策略 + 当前档位 >= 最低档位 → 返回 None。"""
        vm = ScreenerViewModel()
        with (
            patch("utils.config_handler.ConfigHandler.get_tushare_point_tier", return_value="points_5000"),
            patch("services.ai_service.get_strategy_min_tier", return_value="points_120"),
            patch("data.external.tushare_client.TushareClient") as mock_client_cls,
        ):
            mock_client = mock_client_cls.return_value
            mock_client.get_tier_order.side_effect = lambda tier: {"points_120": 0, "points_5000": 2}.get(tier, 0)
            result = vm._compute_tier_hint("momentum_breakout")
        assert result is None

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_compute_tier_hint_tier_insufficient(self, mock_dp, mock_sm, mock_rm):
        """路径3: 已知策略 + 当前档位 < 最低档位 → 返回 i18n key。"""
        vm = ScreenerViewModel()
        with (
            patch("utils.config_handler.ConfigHandler.get_tushare_point_tier", return_value="points_120"),
            patch("services.ai_service.get_strategy_min_tier", return_value="points_5000"),
            patch("data.external.tushare_client.TushareClient") as mock_client_cls,
        ):
            mock_client = mock_client_cls.return_value
            mock_client.get_tier_order.side_effect = lambda tier: {"points_120": 0, "points_5000": 2}.get(tier, 0)
            result = vm._compute_tier_hint("ai_llm_v")
        assert result == "sys_strategy_tier_hint"

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_compute_tier_hint_unknown_strategy_defaults_points_120(self, mock_dp, mock_sm, mock_rm):
        """未知策略: get_strategy_min_tier 真实默认 points_120, 当前档位 >= points_120 → 返回 None。

        不 mock get_strategy_min_tier，让真实默认回退路径运行（_STRATEGY_MIN_TIER.get(key, "points_120")）。
        """
        vm = ScreenerViewModel()
        with (
            patch("utils.config_handler.ConfigHandler.get_tushare_point_tier", return_value="points_120"),
            patch("data.external.tushare_client.TushareClient") as mock_client_cls,
        ):
            mock_client = mock_client_cls.return_value
            mock_client.get_tier_order.side_effect = lambda tier: {"points_120": 0}.get(tier, 0)
            result = vm._compute_tier_hint("unknown_strategy")
        assert result is None

    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    def test_compute_tier_hint_exception_returns_none(self, mock_dp, mock_sm, mock_rm):
        """路径4: 内部异常时安全返回 None (不传播, 安全降级)。

        ConfigHandler.get_tushare_point_tier 抛 RuntimeError 时, _compute_tier_hint
        应捕获异常并返回 None, 而非传播异常 (保持 View 渲染不中断)。
        """
        vm = ScreenerViewModel()
        with patch(
            "utils.config_handler.ConfigHandler.get_tushare_point_tier",
            side_effect=RuntimeError("boom"),
        ):
            result = vm._compute_tier_hint("value")
        assert result is None


# ============================================================================
# R.2.3: Message.params 不含翻译字符串 (§3.2 VM 只产出 i18n key)
# ============================================================================


class TestScreenerViewModelMessageParamsPurity:
    """R.2.3: Message.params 不含翻译字符串 (§3.2 VM 只产出 i18n key).

    VM 不应在 Message.params 中调用 I18n.get 产生翻译字符串;
    应传递 i18n key (如 name_key), 由 View 渲染时翻译为当前 locale.
    避免 VM 持有翻译字符串导致 locale 切换后 state 残留旧 locale 翻译.
    """

    @pytest.mark.asyncio
    async def test_run_strategy_status_message_uses_name_key(self, vm):
        """R.2.3: run_strategy 启动时 status_message.params 应含 name_key (i18n key),
        不含 name (翻译字符串).

        触发 run_strategy 后立即检查 state.status_message:
        - params["name_key"] == strategy.name_key (raw i18n key)
        - "name" not in params (无翻译字符串)

        注意: submit_task 被 mock 故意不执行 coroutine, 仅验证 submit_task 前同步设置的
        status_message (line 460-471), 不进入 _execute_screening 实际执行路径.
        """
        mock_strategy = MagicMock()
        mock_strategy.name = "test_strategy"
        mock_strategy.name_key = "test_strategy_name_key"
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strategy)
        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": datetime.date(2024, 12, 31),
            }
        )

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.update_progress = MagicMock()
            mock_tm.return_value.submit_task = MagicMock(return_value="test_task_id")
            await vm.run_strategy("test_strategy", save_results=False)

        msg = vm.state.status_message
        assert msg is not None
        assert msg.key == "screener_running_strategy"
        assert "name_key" in msg.params, "params 必须含 name_key (i18n key, R.2.3)"
        assert msg.params["name_key"] == "test_strategy_name_key"
        assert "name" not in msg.params, "params 不应含 name (翻译字符串, §3.2)"

    @pytest.mark.asyncio
    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    async def test_run_strategy_initial_atomic_frame(self, mock_dp, mock_sm, mock_rm):
        """第 3 轮对抗检视: run_strategy 初始重置单帧原子化 — 消除「loading=False + 空切片」闪烁帧."""
        vm = ScreenerViewModel()
        vm._full_results = pd.DataFrame({"A": [1, 2]})
        vm._update_pagination()
        assert len(vm.state.current_page_rows) == 2

        mock_strat = MagicMock()
        mock_strat.name_key = "test_strat"
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strat)

        snapshots = []
        vm.subscribe(lambda s: snapshots.append(s))

        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.submit_task = MagicMock(return_value="test_task_id")
            await vm.run_strategy("test_strat", save_results=False)

        # 帧 0: clear_stream_cards (旧数据还在); 帧 1: loading=True 且清空表格原子落入同一帧
        # 绝不存在 loading=False 且 current_page_rows=() 的中间闪烁帧
        assert len(snapshots) == 2
        assert snapshots[0].loading is False
        assert len(snapshots[0].current_page_rows) == 2
        assert snapshots[1].loading is True
        assert snapshots[1].current_page_rows == ()
        assert not any(s.loading is False and s.current_page_rows == () for s in snapshots)

    @pytest.mark.asyncio
    @patch("ui.viewmodels.screener_view_model.ReviewManager")
    @patch("ui.viewmodels.screener_view_model.StrategyManager")
    @patch("ui.viewmodels.screener_view_model.DataProcessor")
    async def test_run_strategy_screening_empty_results_atomic_frame(self, mock_dp, mock_sm, mock_rm):
        """第 3 轮对抗检视: run_strategy 筛选空结果单帧原子退出."""
        vm = ScreenerViewModel()
        vm._full_results = pd.DataFrame({"A": [1, 2]})
        vm._update_pagination()
        assert len(vm.state.current_page_rows) == 2

        mock_strat = MagicMock()
        mock_strat.name_key = "test_strat"
        mock_strat.filter = AsyncMock(return_value=pd.DataFrame())
        vm.strategy_mgr.get_strategy = MagicMock(return_value=mock_strat)

        vm.data_processor = MagicMock()
        vm.data_processor.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"ts_code": ["000001.SZ"]}),
                "trade_date": datetime.date(2024, 12, 31),
            }
        )

        submitted_coros = []

        def mock_submit(name=None, coroutine_factory: Callable | None = None, **kwargs):
            assert coroutine_factory is not None, "submit_task 必须携带 coroutine_factory"
            submitted_coros.append(coroutine_factory(task_id="test_task_id"))
            return "test_task_id"

        snapshots = []
        with patch("ui.viewmodels.ai_stream_mixin.TaskManager") as mock_tm:
            mock_tm.return_value.submit_task = mock_submit
            mock_tm.return_value.update_progress = MagicMock()
            await vm.run_strategy("test_strat", save_results=False)

        vm.subscribe(lambda s: snapshots.append(s))
        for coro in submitted_coros:
            await coro

        # 空结果退出时必须单帧原子通知: loading=False, current_page_rows=(), 状态为 screener_no_results
        assert len(snapshots) == 1
        assert snapshots[0].loading is False
        assert snapshots[0].current_page_rows == ()
        assert snapshots[0].status_message.key == "screener_no_results"

    def test_no_i18n_get_in_message_params(self):
        """R.2.3 契约守护: VM 源码中 Message(...) 调用不应在 params 中包含 I18n.get(...) 调用.

        Regex 扫描源码确认 §3.2 契约: VM 只产出 (key, params),
        params 中不应有 I18n.get(...) 翻译调用.

        局限性说明: 本 regex 仅检测 ``Message(... I18n.get(...) ...)`` 字面量内联调用模式,
        无法检测变量赋值后传入场景 (如 ``name = I18n.get("x"); Message("k", {"name": name})``).
        完整守护依赖代码评审; 本测试作为快速回归门禁, 覆盖当前 VM 中所有 11 处 Message 调用模式.
        """
        import re
        from pathlib import Path

        from ui.viewmodels import screener_view_model as mod

        src = Path(mod.__file__).read_text(encoding="utf-8")
        # 多行匹配 Message(... I18n.get(...) ...) 字面量内联调用模式
        pattern = r"Message\([^)]*I18n\.get\([^)]*\)[^)]*\)"
        matches = re.findall(pattern, src, re.DOTALL)
        assert not matches, f"VM 在 Message.params 中调用了 I18n.get (违反 §3.2 VM 只产出 i18n key): {matches}"
