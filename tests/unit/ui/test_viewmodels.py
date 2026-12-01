import asyncio
from dataclasses import replace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from ui.viewmodels.home_view_model import HomeViewModel
from ui.viewmodels.screener_view_model import RealtimeSnapshot, ScreenerViewModel

pytestmark = pytest.mark.unit


@pytest.fixture
def mock_processor():
    with patch("ui.viewmodels.home_view_model.DataProcessor") as cls:
        instance = MagicMock()
        instance.init_data = AsyncMock()
        cls.return_value = instance
        yield instance


@pytest.fixture
def mock_news_service():
    with patch("ui.viewmodels.home_view_model.NewsSubscriptionService") as cls:
        instance = MagicMock()
        cls.return_value = instance
        yield instance


@pytest.fixture
def mock_market_service():
    with patch("ui.viewmodels.home_view_model.MarketDataService") as cls:
        instance = MagicMock()
        instance.get_cached_data.return_value = None
        cls.return_value = instance
        yield instance


@pytest.fixture
def home_vm(mock_processor, mock_news_service, mock_market_service):
    return HomeViewModel()


class TestHomeViewModelInit:
    def test_init_registers_listeners(self, home_vm, mock_news_service, mock_market_service):
        home_vm.init()
        mock_news_service.add_listener.assert_called_once_with(home_vm._on_news_service_update)
        mock_market_service.add_listener.assert_called_once_with(home_vm._on_market_service_update)


class TestHomeViewModelDispose:
    def test_dispose_removes_listeners(self, home_vm, mock_news_service, mock_market_service):
        home_vm.dispose()
        mock_news_service.remove_listener.assert_called_once_with(home_vm._on_news_service_update)
        mock_market_service.remove_listener.assert_called_once_with(home_vm._on_market_service_update)

    def test_dispose_handles_exceptions(self, home_vm, mock_news_service):
        mock_news_service.remove_listener.side_effect = RuntimeError("boom")
        home_vm.dispose()
        mock_news_service.remove_listener.assert_called_once()


class TestHomeViewModelSubscriberErrorSanitization:
    """覆盖 _invoke_single_subscriber except 块 (PR 466 L129): 异常隔离 + R9 脱敏."""

    def test_subscriber_exception_is_sanitized_and_isolated(self, home_vm, caplog):
        """L129: subscriber 抛异常时, DataSanitizer.sanitize_error 脱敏 + 不中断其他 subscriber.

        与 test_dispose_handles_exceptions (L146) 同类: 验证 except 块中
        DataSanitizer.sanitize_error(e) 被调用, 敏感信息不泄露到日志。
        """
        import logging

        good_calls: list = []

        def bad_cb(s):
            raise RuntimeError("token=secret123 boom")

        def good_cb(s):
            good_calls.append(s)

        home_vm.subscribe(bad_cb)
        home_vm.subscribe(good_cb)

        with caplog.at_level(logging.WARNING, logger="ui.viewmodels.home_view_model"):
            home_vm._set_state(is_loading=True)

        # 异常隔离: good_cb 仍被调用
        assert len(good_calls) == 1
        assert good_calls[0].is_loading is True

        # R9 脱敏: warning 已记录, 原始敏感值不出现, 脱敏占位符出现
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert "[HomeVM] Subscriber error" in msg
        assert "secret123" not in msg
        assert "token=***" in msg


class TestHomeViewModelServiceHandlers:
    async def test_on_news_service_update_new_item(self, home_vm):
        from services.news_subscription_service import NewsUpdateType
        from ui.viewmodels.home_view_model import NewsRow

        snapshots: list = []
        home_vm.subscribe(lambda s: snapshots.append(s))

        with patch("ui.viewmodels.home_view_model._news_item_to_row") as mock_to_row:
            mock_to_row.return_value = NewsRow(content="test")
            await home_vm._on_news_service_update(NewsUpdateType.NEW_ITEM, [{"content": "test"}])

        assert len(home_vm.state.news_rows) == 1
        assert any(len(s.news_rows) == 1 for s in snapshots)

    async def test_on_news_service_update_without_subscribers(self, home_vm):
        from services.news_subscription_service import NewsUpdateType
        from ui.viewmodels.home_view_model import NewsRow

        with patch("ui.viewmodels.home_view_model._news_item_to_row") as mock_to_row:
            mock_to_row.return_value = NewsRow(content="test")
            await home_vm._on_news_service_update(NewsUpdateType.NEW_ITEM, [{"content": "test"}])

        assert len(home_vm.state.news_rows) == 1

    def test_on_market_service_update_emits_state(self, home_vm, mock_market_service):
        mock_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 10000.0, "flow": "inflow", "trade_date": "2024-03-21"},
            "hot_concepts": [{"name": "AI", "change": "+5%", "color": "red"}],
            "date": "2024-03-21",
            "stale": False,
        }
        mock_market_service.get_cached_data.return_value = mock_data

        snapshots: list = []
        home_vm.subscribe(lambda s: snapshots.append(s))
        home_vm._on_market_service_update()

        assert len(home_vm.state.market_indices) == 1
        # D5-09: 北向原始净额与流向枚举原样进入 state（渲染层再按 locale 换算）
        assert home_vm.state.market_hsgt.north_money == 10000.0
        assert home_vm.state.market_hsgt.flow == "inflow"
        assert any(len(s.market_indices) == 1 for s in snapshots)

    def test_on_market_service_update_without_subscribers(self, home_vm, mock_market_service):
        mock_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 10000.0, "flow": "inflow", "trade_date": "2024-03-21"},
            "hot_concepts": [],
            "date": "2024-03-21",
            "stale": False,
        }
        mock_market_service.get_cached_data.return_value = mock_data

        home_vm._on_market_service_update()

        assert len(home_vm.state.market_indices) == 1


class TestHomeViewModelInitData:
    async def test_init_data_calls_processor(self, home_vm, mock_processor):
        await home_vm.init_data()
        mock_processor.init_data.assert_awaited_once()


class TestHomeViewModelLoadMarketData:
    async def test_returns_cached_data_immediately(self, home_vm, mock_market_service):
        fake_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 10000.0, "flow": "inflow", "trade_date": "2024-03-21"},
            "hot_concepts": [],
            "date": "2024-03-21",
            "stale": False,
        }
        mock_market_service.get_cached_data.return_value = fake_data
        result = await home_vm.load_market_data()
        assert result is fake_data
        assert len(home_vm.state.market_indices) == 1

    async def test_retries_until_data(self, home_vm, mock_market_service):
        fake_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 10000.0, "flow": "inflow", "trade_date": "2024-03-21"},
            "hot_concepts": [],
            "date": "2024-03-21",
            "stale": False,
        }
        mock_market_service.get_cached_data.side_effect = [None, None, fake_data]
        with patch("ui.viewmodels.home_view_model.asyncio.sleep", new_callable=AsyncMock):
            result = await home_vm.load_market_data()
        assert result is fake_data

    async def test_returns_none_when_no_data(self, home_vm, mock_market_service):
        mock_market_service.get_cached_data.return_value = None
        with patch("ui.viewmodels.home_view_model.asyncio.sleep", new_callable=AsyncMock):
            result = await home_vm.load_market_data()
        assert result is None


class TestHomeViewModelGetCachedMarketData:
    async def test_returns_data(self, home_vm, mock_market_service):
        fake_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 10000.0, "flow": "inflow", "trade_date": "2024-03-21"},
            "hot_concepts": [],
            "date": "2024-03-21",
            "stale": False,
        }
        mock_market_service.get_cached_data.return_value = fake_data
        result = await home_vm.get_cached_market_data()
        assert result is fake_data
        assert len(home_vm.state.market_indices) == 1

    async def test_returns_none(self, home_vm, mock_market_service):
        mock_market_service.get_cached_data.return_value = None
        result = await home_vm.get_cached_market_data()
        assert result is None


class TestHomeViewModelRefreshNews:
    async def test_resets_page_and_increments_generation(self, home_vm, mock_processor):
        """refresh_news 递增 generation; 空数据时重置 news_page=0."""
        home_vm._load_generation = 5
        home_vm._set_state(news_page=3)
        with patch.object(home_vm, "_fetch_news_batch", new_callable=AsyncMock, return_value=pd.DataFrame()):
            await home_vm.refresh_news()
        assert home_vm.state.news_page == 0
        assert home_vm._load_generation == 6

    async def test_preserves_state_when_fetch_fails(self, home_vm, mock_processor):
        """batch 为 None (获取失败) 时保留当前 state, 不丢失已有数据."""
        home_vm._load_generation = 5
        home_vm._set_state(news_page=3)
        with patch.object(home_vm, "_fetch_news_batch", new_callable=AsyncMock, return_value=None):
            await home_vm.refresh_news()
        assert home_vm.state.news_page == 3
        assert home_vm._load_generation == 6


class TestHomeViewModelLoadNextPage:
    async def test_returns_none_when_loading(self, home_vm):
        home_vm._set_state(is_loading_more=True)
        result, has_more = await home_vm.load_next_page()
        assert result is None

    async def test_returns_none_when_no_more(self, home_vm):
        home_vm._set_state(is_loading_more=False, has_more_news=False)
        result, has_more = await home_vm.load_next_page()
        assert result is None

    async def test_aborts_on_generation_change(self, home_vm, mock_processor):
        home_vm._set_state(is_loading_more=False, has_more_news=True)
        home_vm._load_generation = 1

        async def _bump_gen(page, cursor=None):
            home_vm._load_generation = 99

        with patch.object(home_vm, "_fetch_news_batch", side_effect=_bump_gen):
            result, has_more = await home_vm.load_next_page()
        assert result is None
        assert has_more is False

    async def test_succeeds_with_data(self, home_vm, mock_processor):
        from ui.viewmodels.home_view_model import NewsRow

        home_vm._set_state(
            is_loading_more=False,
            has_more_news=True,
            news_rows=(NewsRow(content="old"),),
        )
        home_vm.PAGE_SIZE = 20
        batch = pd.DataFrame({"content": [f"news_{i}" for i in range(20)]})
        with patch.object(home_vm, "_fetch_news_batch", new_callable=AsyncMock, return_value=batch):
            result, has_more = await home_vm.load_next_page()
        assert result is batch
        assert has_more is True
        assert home_vm.state.news_page == 1
        assert home_vm.state.is_loading_more is False
        assert len(home_vm.state.news_rows) == 21


class TestHomeViewModelFetchNewsBatch:
    """B11: _fetch_news_batch 经 _ensure_processor 获取 processor (R16) 的真实路径."""

    @pytest.mark.asyncio
    async def test_success_fetches_via_processor_cache(self, home_vm, mock_processor):
        """成功路径: _ensure_processor 返回实例后调 processor.cache.market_dao.get_market_news."""
        home_vm.processor = mock_processor  # 模拟已构造 (B11 懒构造)
        mock_processor.cache.market_dao.get_market_news = AsyncMock(return_value=pd.DataFrame({"c": ["x"]}))
        batch = await home_vm._fetch_news_batch(1)
        mock_processor.cache.market_dao.get_market_news.assert_awaited_once_with(
            limit=home_vm.PAGE_SIZE, offset=20, suppress_errors=False
        )
        assert batch is not None

    @pytest.mark.asyncio
    async def test_error_propagates(self, home_vm, mock_processor):
        """VMD-F02: 异常路径记录日志并上抛 (不得折成 None/空页, 不吞没 CancelledError)."""
        home_vm.processor = mock_processor  # 模拟已构造 (B11 懒构造)
        mock_processor.cache.market_dao.get_market_news = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            await home_vm._fetch_news_batch(0)

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self, home_vm, mock_processor):
        """R2: CancelledError 必须传播, 不被 except Exception 吞没."""
        home_vm.processor = mock_processor  # 模拟已构造 (B11 懒构造)
        mock_processor.cache.market_dao.get_market_news = AsyncMock(side_effect=asyncio.CancelledError)
        with pytest.raises(asyncio.CancelledError):
            await home_vm._fetch_news_batch(0)


class TestHomeViewModelClearState:
    def test_clear_state_resets_all(self, home_vm):
        from ui.viewmodels.home_view_model import MarketIndexRow, NewsRow

        home_vm._set_state(
            has_more_news=True,
            news_page=5,
            news_rows=(NewsRow(content="test"),),
            market_indices=(MarketIndexRow(value="3000"),),
        )
        home_vm.clear_state()
        assert home_vm.state.has_more_news is False
        assert home_vm.state.news_page == 0
        assert home_vm.state.news_rows == ()
        assert home_vm.state.market_indices == ()


class TestHomeViewModelProcessorLazy:
    """B11: _ensure_processor 懒构造（IO 线程池 offload, R16）。"""

    @pytest.mark.asyncio
    async def test_ensure_processor_lazy_constructs(self):
        """processor 为 None 时首次调用经 IO 线程池构造 DataProcessor（双检+loop-local 锁）。"""
        with (
            patch("ui.viewmodels.home_view_model.DataProcessor") as cls,
            patch("ui.viewmodels.home_view_model.ThreadPoolManager") as mock_tp,
        ):
            mock_instance = MagicMock()
            cls.return_value = mock_instance
            tp_instance = MagicMock()
            tp_instance.run_async = AsyncMock(return_value=mock_instance)
            mock_tp.return_value = tp_instance

            vm = HomeViewModel()
            assert vm.processor is None

            dp = await vm._ensure_processor()

        assert dp is mock_instance
        assert vm.processor is mock_instance
        tp_instance.run_async.assert_awaited_once_with(ANY, cls)

    @pytest.mark.asyncio
    async def test_ensure_processor_returns_existing_instance(self):
        """已构造后再次调用直接返回现有实例，不重复经线程池构造（双检第二层）。"""
        with patch("ui.viewmodels.home_view_model.DataProcessor") as cls:
            mock_instance = MagicMock()
            cls.return_value = mock_instance

            vm = HomeViewModel()
            vm.processor = mock_instance  # 模拟已构造（含测试注入）

            dp = await vm._ensure_processor()

        assert dp is mock_instance
        cls.assert_not_called()


# ============================================================================
# ScreenerViewModel tests (state-based, §3.0.1 paradigm)
# ============================================================================


@pytest.fixture
def mock_dp():
    with patch("ui.viewmodels.screener_view_model.DataProcessor") as cls:
        instance = MagicMock()
        cls.return_value = instance
        yield instance


@pytest.fixture
def mock_sm():
    with patch("ui.viewmodels.screener_view_model.StrategyManager") as cls:
        instance = MagicMock()
        cls.return_value = instance
        yield instance


@pytest.fixture
def mock_rm():
    with patch("ui.viewmodels.screener_view_model.ReviewManager") as cls:
        instance = MagicMock()
        cls.return_value = instance
        yield instance


@pytest.fixture
def mock_tm():
    with (
        patch("ui.viewmodels.ai_stream_mixin.TaskManager") as cls,
        patch("ui.viewmodels.screener_view_model.TaskManager", cls),
    ):
        instance = MagicMock()
        instance.submit_task.return_value = "task-1"
        cls.return_value = instance
        yield instance


@pytest.fixture
def screener_vm(mock_dp, mock_sm, mock_rm, mock_tm):
    vm = ScreenerViewModel()
    # B11 懒构造: 构造期 data_processor 为 None, 此处显式注入 mock_dp 模拟 DI,
    # 避免 _ensure_processor 触发真实构造 (R16)。测试行为与旧"构造期同步构造"一致。
    vm.data_processor = mock_dp
    return vm


class TestScreenerViewModelProcessorLazy:
    """B11: _ensure_processor 懒构造（IO 线程池 offload, R16）。"""

    @pytest.mark.asyncio
    async def test_ensure_processor_lazy_constructs(self):
        """data_processor 为 None 时首次调用经 IO 线程池构造 DataProcessor（双检+loop-local 锁）。"""
        with (
            patch("ui.viewmodels.screener_view_model.DataProcessor") as cls,
            patch("ui.viewmodels.screener_view_model.ThreadPoolManager") as mock_tp,
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
            patch("ui.viewmodels.screener_view_model.TaskManager"),
        ):
            mock_instance = MagicMock()
            cls.return_value = mock_instance
            tp_instance = MagicMock()
            tp_instance.run_async = AsyncMock(return_value=mock_instance)
            mock_tp.return_value = tp_instance

            vm = ScreenerViewModel()
            assert vm.data_processor is None

            dp = await vm._ensure_processor()

        assert dp is mock_instance
        assert vm.data_processor is mock_instance
        tp_instance.run_async.assert_awaited_once_with(ANY, cls)

    @pytest.mark.asyncio
    async def test_ensure_processor_returns_existing_instance(self):
        """已构造后再次调用直接返回现有实例，不重复经线程池构造（双检第二层）。"""
        with (
            patch("ui.viewmodels.screener_view_model.DataProcessor") as cls,
            patch("ui.viewmodels.screener_view_model.StrategyManager"),
            patch("ui.viewmodels.screener_view_model.ReviewManager"),
            patch("ui.viewmodels.screener_view_model.TaskManager"),
        ):
            mock_instance = MagicMock()
            cls.return_value = mock_instance

            vm = ScreenerViewModel()
            vm.data_processor = mock_instance  # 模拟已构造（含测试注入）

            dp = await vm._ensure_processor()

        assert dp is mock_instance
        cls.assert_not_called()


class TestScreenerViewModelDispose:
    def test_dispose_clears_state_and_internal_refs(self, screener_vm):
        screener_vm._main_loop = MagicMock()
        screener_vm._full_results = pd.DataFrame({"a": [1]})
        screener_vm._ai_buffer = [{"x": 1}]
        screener_vm._realtime_snapshot = RealtimeSnapshot(
            full_results=pd.DataFrame(),
            page_no=1,
            sort_column=None,
            sort_ascending=True,
            ai_buffer=[],
            stream_cards=(),
            stream_buffers={},
        )
        screener_vm.dispose()
        assert screener_vm._main_loop is None
        assert screener_vm._full_results is None
        assert screener_vm._ai_buffer == []
        assert screener_vm._realtime_snapshot is None
        # State reset to defaults
        assert screener_vm.state.loading is False
        assert screener_vm.state.mode == "REALTIME"
        assert screener_vm.state.logs == ()


class TestScreenerViewModelSortData:
    async def test_toggles_ascending(self, screener_vm):
        screener_vm._full_results = pd.DataFrame({"a": [3, 1, 2]})
        screener_vm._set_state(sort_column="a", sort_ascending=True)
        with patch("ui.viewmodels.pagination_sorting_mixin.ThreadPoolManager") as tp_cls:
            tp_instance = MagicMock()
            tp_instance.run_async = AsyncMock(return_value=pd.DataFrame({"a": [3, 2, 1]}))
            tp_cls.return_value = tp_instance
            await screener_vm.sort_data("a")
        assert screener_vm.state.sort_ascending is False

    async def test_noop_on_empty(self, screener_vm):
        screener_vm._full_results = None
        snapshots: list = []
        screener_vm.subscribe(lambda s: snapshots.append(s))
        await screener_vm.sort_data("a")
        # No state changes (noop before setting loading)
        assert len(snapshots) == 0

    async def test_sorts_data(self, screener_vm):
        screener_vm._full_results = pd.DataFrame({"a": [3, 1, 2]})
        with patch("ui.viewmodels.pagination_sorting_mixin.ThreadPoolManager") as tp_cls:
            tp_instance = MagicMock()
            sorted_df = pd.DataFrame({"a": [1, 2, 3]})
            tp_instance.run_async = AsyncMock(return_value=sorted_df)
            tp_cls.return_value = tp_instance
            await screener_vm.sort_data("a", ascending=True)
        assert screener_vm.state.sort_ascending is True
        assert screener_vm.state.page_no == 1


class TestScreenerViewModelSortHelper:
    def test_ascending(self):
        df = pd.DataFrame({"a": [3, 1, 2]})
        result = ScreenerViewModel._sort_helper(df, "a", True)
        assert list(result["a"]) == [1, 2, 3]

    def test_missing_column_returns_original(self):
        df = pd.DataFrame({"a": [3, 1, 2]})
        result = ScreenerViewModel._sort_helper(df, "z", True)
        assert list(result["a"]) == [3, 1, 2]


class TestScreenerViewModelChangePage:
    def test_valid_page(self, screener_vm):
        screener_vm._full_results = pd.DataFrame({"a": range(100)})
        screener_vm._update_pagination()  # 3 页 (100/50)
        screener_vm.change_page(1)
        assert screener_vm.state.page_no == 2

    def test_out_of_range(self, screener_vm):
        screener_vm._full_results = pd.DataFrame({"a": range(100)})
        screener_vm._update_pagination()
        screener_vm._set_state(page_no=2)
        screener_vm.change_page(1)  # 2+1=3 == total_pages(2) → 越界拒换
        assert screener_vm.state.page_no == 2


class TestScreenerViewModelChangePageSize:
    def test_updates_size(self, screener_vm):
        screener_vm._full_results = pd.DataFrame({"a": range(100)})
        screener_vm._update_pagination()
        screener_vm.change_page_size(25)
        assert screener_vm.state.page_size == 25
        assert screener_vm.state.page_no == 1

    def test_same_size_noop(self, screener_vm):
        screener_vm._set_state(page_size=50)
        snapshots: list = []
        screener_vm.subscribe(lambda s: snapshots.append(s))
        screener_vm.change_page_size(50)
        assert screener_vm.state.page_size == 50
        assert len(snapshots) == 0


class TestScreenerViewModelGetCurrentPageData:
    def test_returns_correct_slice(self, screener_vm):
        """current_page_rows 锁定当前页切片 (C2b 消除双轨制, View 只读 state 快照)."""
        screener_vm._full_results = pd.DataFrame({"a": range(10)})
        screener_vm._set_state(page_no=1, page_size=3)
        screener_vm._update_pagination()
        result = screener_vm.state.current_page_rows
        assert [r.values["a"] for r in result] == [0, 1, 2]

    def test_empty_when_none(self, screener_vm):
        screener_vm._full_results = None
        screener_vm._update_pagination()
        assert screener_vm.state.current_page_rows == ()


class TestScreenerViewModelSplitPageByAiStatus:
    """D7-3: 当前页切片按 ai_status 拆分三分区 (零丢失兜底)."""

    def _rows(self, statuses):
        from ui.viewmodels.screener_types import ScreenerRow

        return tuple(ScreenerRow(values={"ts_code": f"x{i}", "ai_status": st}) for i, st in enumerate(statuses))

    def test_analyzed_rejected_and_fallback(self, screener_vm):
        rows = self._rows(["analyzed", "rejected", "failed", "skipped", "analyzed", None])
        rec, exc, fail = ScreenerViewModel._split_page_rows_by_ai_status(rows)
        assert [r.values["ts_code"] for r in rec] == ["x0", "x4"]
        assert [r.values["ts_code"] for r in exc] == ["x1"]
        # failed/skipped/缺失 一律归入 failed → 行零丢失
        assert [r.values["ts_code"] for r in fail] == ["x2", "x3", "x5"]
        assert len(rec) + len(exc) + len(fail) == len(rows)

    def test_guard_blocked_statuses_go_to_failed_zone(self, screener_vm):
        """M2（review-pr1073）：护栏拒绝状态与"AI 分析失败"同落 failed 分区，行为须锁定。

        budget_unpriced_prompt / budget_exceeded / policy_not_acknowledged 是"AI 有效但被护栏
        拒绝"（非 analyzed/rejected）。它们与 failed 同区呈现（零丢失契约），**但不得**被
        _build_ai_failed_banner_message 误报为"AI 分析失败"横幅（另见 test_screener_view_model）。
        """
        rows = self._rows(["budget_unpriced_prompt", "budget_exceeded", "policy_not_acknowledged", "analyzed"])
        rec, exc, fail = ScreenerViewModel._split_page_rows_by_ai_status(rows)
        assert [r.values["ts_code"] for r in rec] == ["x3"]
        assert exc == ()
        assert [r.values["ts_code"] for r in fail] == ["x0", "x1", "x2"]
        assert len(rec) + len(exc) + len(fail) == len(rows)

    def test_empty_input(self, screener_vm):
        rec, exc, fail = ScreenerViewModel._split_page_rows_by_ai_status(())
        assert rec == () and exc == () and fail == ()

    def test_all_rejected(self, screener_vm):
        rows = self._rows(["rejected", "rejected"])
        rec, exc, fail = ScreenerViewModel._split_page_rows_by_ai_status(rows)
        assert rec == () and exc == rows and fail == ()


class TestScreenerViewModelShowAiSections:
    """UX-02: 结果是否含 AI 三态分区能力 (filtered 含 ai_status 列) 驱动单表/三分区渲染.

    非AI策略 (enable_ai_analysis=False) 返回无 ai_status 列的候选表, 若仍按三分区
    渲染会把成功的数学筛选全部归入 failed 分区, 误标「分析失败」(05-explainability-ux
    UX-02; D7-3 三分区的非AI策略回归)。
    """

    def test_true_when_ai_status_column_present(self, screener_vm):
        """AI 策略结果含 ai_status 列 → show_ai_sections=True, 三分区渲染。"""
        screener_vm._full_results = pd.DataFrame({"ts_code": ["x0", "x1"], "ai_status": ["analyzed", "rejected"]})
        screener_vm._update_pagination()
        assert screener_vm.state.show_ai_sections is True

    def test_false_without_ai_status_column(self, screener_vm):
        """非AI策略结果无 ai_status 列 → show_ai_sections=False, 单表渲染。"""
        screener_vm._full_results = pd.DataFrame({"ts_code": ["x0", "x1"]})
        screener_vm._update_pagination()
        assert screener_vm.state.show_ai_sections is False

    def test_false_on_empty(self, screener_vm):
        """空结果无 AI 分区能力。"""
        screener_vm._full_results = pd.DataFrame()
        screener_vm._update_pagination()
        assert screener_vm.state.show_ai_sections is False

    def test_false_when_full_results_none(self, screener_vm):
        """无结果 (None) 时默认 False。"""
        screener_vm._full_results = None
        screener_vm._update_pagination()
        assert screener_vm.state.show_ai_sections is False

    def test_history_mode_single_table(self, screener_vm):
        """HISTORY 记录无 ai_status 列 → show_ai_sections=False (View 走单表)。"""
        screener_vm._full_results = pd.DataFrame({"a": [1]})
        screener_vm._update_pagination()
        screener_vm.switch_to_history()
        screener_vm._full_results = pd.DataFrame({"a": [1, 2]})
        screener_vm._update_pagination()
        assert screener_vm.state.mode == "HISTORY"
        assert screener_vm.state.show_ai_sections is False


class TestScreenerViewModelSwitchToHistory:
    def test_snapshots_state(self, screener_vm):
        df = pd.DataFrame({"a": [1]})
        screener_vm._full_results = df
        screener_vm._set_state(page_no=3, sort_column="a", sort_ascending=False)
        screener_vm._ai_buffer = [{"x": 1}]
        screener_vm.switch_to_history()
        assert screener_vm.state.mode == "HISTORY"
        assert screener_vm._realtime_snapshot is not None
        assert screener_vm._realtime_snapshot.full_results is df
        assert screener_vm._realtime_snapshot.page_no == 3
        assert screener_vm._full_results is None
        assert screener_vm.state.page_no == 1

    def test_idempotent(self, screener_vm):
        screener_vm._set_state(mode="HISTORY")
        screener_vm._realtime_snapshot = None
        screener_vm.switch_to_history()
        assert screener_vm._realtime_snapshot is None


class TestScreenerViewModelSwitchToRealtime:
    def test_restores_snapshot(self, screener_vm):
        # UX-04: 150 行 (page_size=50) 使 page_no=3 合法 — 快照恢复语义验证,
        # 与 tests/unit/test_screener_view_model.py 同构 (页码 clamp 后不允许越界)
        df = pd.DataFrame({"a": range(150)})
        screener_vm._set_state(mode="HISTORY")
        screener_vm._realtime_snapshot = RealtimeSnapshot(
            full_results=df,
            page_no=3,
            sort_column="a",
            sort_ascending=False,
            ai_buffer=[{"x": 1}],
            stream_cards=(),
            stream_buffers={},
        )
        screener_vm.switch_to_realtime()
        assert screener_vm.state.mode == "REALTIME"
        assert screener_vm._full_results is df
        assert screener_vm.state.page_no == 3
        assert screener_vm._realtime_snapshot is None

    def test_merges_discarded_buffer(self, screener_vm):
        screener_vm._set_state(mode="HISTORY")
        screener_vm._realtime_snapshot = RealtimeSnapshot(
            full_results=None,
            page_no=1,
            sort_column=None,
            sort_ascending=True,
            ai_buffer=[],
            stream_cards=(),
            stream_buffers={},
        )
        screener_vm._discarded_buffer = [{"y": 2}, {"y": 3}]
        screener_vm.switch_to_realtime()
        assert screener_vm._ai_buffer == [{"y": 2}, {"y": 3}]
        assert screener_vm._discarded_buffer == []

    def test_idempotent(self, screener_vm):
        screener_vm._set_state(mode="REALTIME")
        screener_vm.switch_to_realtime()
        assert screener_vm.state.mode == "REALTIME"


class TestScreenerViewModelGetExportData:
    def test_returns_df(self, screener_vm):
        df = pd.DataFrame({"a": [1, 2]})
        screener_vm._full_results = df
        assert screener_vm.get_export_data() is df

    def test_returns_none_when_empty(self, screener_vm):
        screener_vm._full_results = pd.DataFrame()
        assert screener_vm.get_export_data() is None

    def test_returns_none_when_none(self, screener_vm):
        screener_vm._full_results = None
        assert screener_vm.get_export_data() is None


class TestScreenerViewModelGetStrategies:
    async def test_delegates_to_strategy_mgr(self, screener_vm, mock_sm):
        mock_sm.get_all_names.return_value = {"s1": "Strategy 1"}
        result = await screener_vm.get_strategies()
        mock_sm.get_all_names.assert_called_once()
        assert result == {"s1": "Strategy 1"}


class TestScreenerViewModelGetStrategyParams:
    def test_injects_ai_system_prompt(self, screener_vm, mock_sm):
        mock_sm.get_strategy_params.return_value = [{"name": "threshold", "type": "float"}]
        result = screener_vm.get_strategy_params("s1")
        assert any(p["name"] == "ai_system_prompt" for p in result)
        mock_sm.get_strategy_params.assert_called_once_with("s1")

    def test_no_duplicate_ai_system_prompt(self, screener_vm, mock_sm):
        mock_sm.get_strategy_params.return_value = [
            {"name": "ai_system_prompt", "type": "textarea", "default": "custom"}
        ]
        result = screener_vm.get_strategy_params("s1")
        count = sum(1 for p in result if p["name"] == "ai_system_prompt")
        assert count == 1


class TestScreenerViewModelOnAiResultStream:
    def test_buffers_and_appends_log(self, screener_vm):
        """_on_ai_result_stream 将日志追加到 state.logs（替代 on_log 回调）。"""
        screener_vm._last_ai_update = 0
        screener_vm._flush_pending = False
        screener_vm._flush_ai_buffer = MagicMock()
        mock_loop = MagicMock()
        with patch.object(asyncio, "get_running_loop", return_value=mock_loop):
            row = {"name": "TestStock", "ai_score": 85, "thinking": "good"}
            screener_vm._on_ai_result_stream(row)
        assert len(screener_vm._ai_buffer) == 1
        assert len(screener_vm.state.logs) == 1
        assert screener_vm.state.logs[0].name == "TestStock"
        assert screener_vm.state.logs[0].score == 85
        assert screener_vm.state.logs[0].thinking == "good"

    def test_noop_on_empty_data(self, screener_vm):
        screener_vm._on_ai_result_stream(None)
        assert screener_vm._ai_buffer == []
        assert len(screener_vm.state.logs) == 0

    def test_noop_on_empty_dict(self, screener_vm):
        screener_vm._on_ai_result_stream({})
        assert screener_vm._ai_buffer == []
        assert len(screener_vm.state.logs) == 0


class TestScreenerViewModelRunStrategy:
    async def test_with_not_found_strategy(self, screener_vm, mock_sm):
        """策略不存在时，state.status_color 设为 error（替代 on_status 回调）。"""
        mock_sm.get_strategy.return_value = None
        await screener_vm.run_strategy("nonexistent")
        mock_sm.get_strategy.assert_called_once_with("nonexistent")
        assert screener_vm.state.status_color == "error"
        assert screener_vm.state.status_message is not None
        assert screener_vm.state.status_message.key == "screener_strategy_not_found"


class TestScreenerViewModelRunStrategyExecution:
    @pytest.fixture(autouse=True)
    def _setup(self, screener_vm, mock_sm, mock_dp, mock_rm, mock_tm):
        self.vm = screener_vm
        self.mock_sm = mock_sm
        self.mock_dp = mock_dp
        self.mock_rm = mock_rm
        self.mock_rm.save_results = AsyncMock()
        self.mock_tm = mock_tm

    def _make_strategy(self, name_key="strategy_name", is_async=True):
        strategy = MagicMock()
        strategy.name_key = name_key
        if is_async:
            strategy.filter = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["test"]}))
        else:
            strategy.filter = MagicMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["test"]}))
        return strategy

    # Capture the coroutine_factory that run_strategy submits to TaskManager,
    # then execute it manually to test the inner _execute_screening logic.
    async def _capture_and_execute(self, strategy_key, save_results=True, params=None, strategy=None):
        if strategy is None:
            strategy = self._make_strategy()
        self.mock_sm.get_strategy.return_value = strategy

        captured_factory = None

        def capture_factory(**kwargs):
            nonlocal captured_factory
            captured_factory = kwargs.get("coroutine_factory")
            return "task-123"

        self.mock_tm.submit_task = MagicMock(side_effect=capture_factory)
        self.mock_tm.update_progress = MagicMock()

        await self.vm.run_strategy(strategy_key, save_results=save_results, params=params)

        assert captured_factory is not None
        return captured_factory

    async def test_execute_screening_success_with_results(self):
        strategy = self._make_strategy()
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)

        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": [1]}),
                "trade_date": "2026-05-16",
            }
        )
        self.mock_rm.save_results = AsyncMock()

        await captured_factory(task_id="task-123")

        assert self.vm._full_results is not None
        assert len(self.vm._full_results) > 0
        self.mock_rm.save_results.assert_awaited_once()

    async def test_execute_screening_success_no_save(self):
        strategy = self._make_strategy()
        captured_factory = await self._capture_and_execute("momentum", save_results=False, strategy=strategy)

        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": [1]}),
                "trade_date": "2026-05-16",
            }
        )

        await captured_factory(task_id="task-123")

        assert self.vm._full_results is not None
        self.mock_rm.save_results.assert_not_called()

    async def test_execute_screening_no_screening_data(self):
        strategy = self._make_strategy()
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)

        self.mock_dp.get_strategy_data = AsyncMock(return_value=None)
        self.mock_dp.init_data = AsyncMock()
        self.mock_dp.get_strategy_data = AsyncMock(return_value=None)

        with pytest.raises(RuntimeError, match="Strategy execution crashed"):
            await captured_factory(task_id="task-123")

    async def test_execute_screening_empty_screening_data(self):
        strategy = self._make_strategy()
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)

        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={"screening_data": pd.DataFrame(), "trade_date": "2026-05-16"}
        )

        with pytest.raises(RuntimeError, match="Strategy execution crashed"):
            await captured_factory(task_id="task-123")

    async def test_execute_screening_cancelled_error(self):
        strategy = self._make_strategy()
        strategy.filter = AsyncMock(side_effect=asyncio.CancelledError())
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)

        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": [1]}),
                "trade_date": "2026-05-16",
            }
        )

        with pytest.raises(asyncio.CancelledError):
            await captured_factory(task_id="task-123")

    async def test_execute_screening_quality_gate_error(self):
        from data.persistence.quality_gate import QualityGateError

        strategy = self._make_strategy()
        strategy.filter = AsyncMock(side_effect=QualityGateError("data quality too low"))
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)

        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": [1]}),
                "trade_date": "2026-05-16",
            }
        )

        result = await captured_factory(task_id="task-123")

        assert result is not None

    async def test_execute_screening_generic_exception(self):
        strategy = self._make_strategy()
        strategy.filter = AsyncMock(side_effect=ValueError("something broke"))
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)

        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": [1]}),
                "trade_date": "2026-05-16",
            }
        )

        with pytest.raises(RuntimeError, match="Strategy execution crashed"):
            await captured_factory(task_id="task-123")

    async def test_execute_screening_empty_results(self):
        strategy = self._make_strategy()
        strategy.filter = AsyncMock(return_value=pd.DataFrame())
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)

        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": [1]}),
                "trade_date": "2026-05-16",
            }
        )

        await captured_factory(task_id="task-123")

        assert isinstance(self.vm._full_results, pd.DataFrame)
        assert self.vm._full_results.empty

    async def test_execute_screening_none_results(self):
        strategy = self._make_strategy()
        strategy.filter = AsyncMock(return_value=None)
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)

        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": [1]}),
                "trade_date": "2026-05-16",
            }
        )

        await captured_factory(task_id="task-123")

        assert isinstance(self.vm._full_results, pd.DataFrame)
        assert self.vm._full_results.empty

    async def test_execute_screening_in_history_mode_updates_snapshot_only(self):
        """UIR-F09-002 GWT#3：实时任务在 HISTORY 完成 → 历史表不变，快照更新，切回无重复流行。"""
        strategy = self._make_strategy()
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)
        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": [1]}),
                "trade_date": "2026-05-16",
            }
        )
        self.mock_rm.save_results = AsyncMock()

        # 进入 HISTORY 并放置「历史可见表」
        self.vm._full_results = pd.DataFrame({"ts_code": ["PRE.SZ"], "name": ["pre"]})
        self.vm.switch_to_history()
        history_df = pd.DataFrame({"ts_code": ["H.SZ"], "name": ["history"]})
        self.vm._full_results = history_df
        self.vm._update_pagination(page_no=1)
        assert self.vm.state.mode == "HISTORY"

        await captured_factory(task_id="task-123")

        # 历史可见表未被运行结果覆盖
        assert self.vm._full_results is history_df
        assert self.vm._realtime_snapshot is not None
        run_df = self.vm._realtime_snapshot.full_results
        assert run_df is not None
        assert len(run_df) == 1
        # 快照 ai_buffer 被清空，防切回后 flush 造成重复行
        assert self.vm._realtime_snapshot.ai_buffer == []
        assert self.vm._ai_buffer == []
        assert self.vm._discarded_buffer == []

        # 切回实时消费运行结果，且无重复流行
        self.vm.switch_to_realtime()
        assert self.vm._full_results is run_df
        assert len(self.vm._full_results) == 1

    async def test_history_empty_result_snapshot_restores_nomatch_diagnostics(self):
        """VMS-F02: HISTORY 完成空结果 → 快照同步保存本轮 warnings/empty_message，切回恢复。"""
        from core.i18n import Message

        strategy = self._make_strategy()
        strategy.requires_fundamental_coverage = False
        strategy.filter = AsyncMock(return_value=pd.DataFrame())
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)
        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": range(100)}),
                "trade_date": "2026-05-16",
            }
        )
        self.mock_rm.save_results = AsyncMock()

        # 实时态旧诊断：切 HISTORY 时写入快照
        self.vm._full_results = pd.DataFrame({"ts_code": ["PRE.SZ"], "name": ["pre"]})
        self.vm._update_pagination(
            warnings=(Message("warn_old"),),
            empty_message=Message("screener_nomatch", {"total": 5}),
        )
        self.vm.switch_to_history()

        # 历史可见行 / 标签 / 警告
        history_df = pd.DataFrame({"ts_code": ["H.SZ"], "name": ["history"]})
        hist_msg = Message("screener_history_viewing", {"date": "2026-05-16"})
        self.vm._full_results = history_df
        self.vm._update_pagination(
            page_no=1,
            warnings=(hist_msg,),
            status_message=hist_msg,
            status_color="info",
            empty_message=None,
        )
        assert self.vm.state.mode == "HISTORY"

        # 后台运行在 HISTORY 完成（合成空结果：候选 100 → screener_nomatch(total=100)）
        await captured_factory(task_id="task-123")

        # 历史可见行 / 警告 / 空态不被本次实时结果污染
        assert self.vm._full_results is history_df
        assert [row.values["name"] for row in self.vm.state.current_page_rows] == ["history"]
        assert self.vm.state.warnings == (hist_msg,)
        assert self.vm.state.empty_message is None

        # 快照与本次结果同源：空表 + 本轮空态原因 + 无警告 + 新数据集从第 1 页开始
        snap = self.vm._realtime_snapshot
        assert snap is not None
        assert snap.full_results is not None
        assert snap.full_results.empty
        assert snap.page_no == 1
        assert snap.warnings == ()
        assert snap.empty_message is not None
        assert snap.empty_message.key == "screener_nomatch"
        assert snap.empty_message.params == {"total": 100}

        self.vm.switch_to_realtime()

        # 恢复空表与本轮「未找到匹配」原因，不显示默认无数据上下文
        assert self.vm.state.mode == "REALTIME"
        assert self.vm._full_results is snap.full_results
        assert self.vm._full_results.empty
        assert self.vm.state.current_page_rows == ()
        assert self.vm.state.total_items == 0
        assert self.vm.state.warnings == ()
        assert self.vm.state.empty_message is not None
        assert self.vm.state.empty_message.key == "screener_nomatch"
        assert self.vm.state.empty_message.params == {"total": 100}

    async def test_history_result_snapshot_restores_new_warnings(self):
        """VMS-F02: 旧快照无警告 → HISTORY 完成带警告结果 → 切回显示本轮警告并保留排序资格。"""
        from core.i18n import Message

        strategy = self._make_strategy()
        strategy.requires_fundamental_coverage = False
        run_df = pd.DataFrame({"ts_code": ["RUN.SZ"], "name": ["run"]})
        strategy.filter = AsyncMock(return_value=run_df)
        dep_msg = Message("screener_dep_degraded")
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)
        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": range(100)}),
                "trade_date": "2026-05-16",
                "warnings": [dep_msg],
            }
        )
        self.mock_rm.save_results = AsyncMock()

        # 旧实时态：已有结果/排序，无警告无空态
        self.vm._full_results = pd.DataFrame({"ts_code": ["RT.SZ"], "name": ["rt"]})
        self.vm._update_pagination(page_no=1, sort_column="name", sort_ascending=False)
        self.vm.switch_to_history()
        assert self.vm._realtime_snapshot is not None
        assert self.vm._realtime_snapshot.warnings == ()
        assert self.vm._realtime_snapshot.empty_message is None

        # 历史可见警告
        hist_msg = Message("screener_history_viewing", {"date": "2026-05-16"})
        self.vm._full_results = pd.DataFrame({"ts_code": ["H.SZ"], "name": ["history"]})
        self.vm._update_pagination(warnings=(hist_msg,), status_message=hist_msg, status_color="info")

        await captured_factory(task_id="task-123")

        # 历史可见警告不被本轮实时结果污染
        assert self.vm.state.warnings == (hist_msg,)
        snap = self.vm._realtime_snapshot
        assert snap is not None
        assert snap.full_results is run_df
        assert snap.page_no == 1
        assert snap.sort_column == "name"
        assert snap.sort_ascending is False
        assert snap.empty_message is None
        assert dep_msg in snap.warnings
        assert any(m.key == "screener_param_impact" for m in snap.warnings)

        # 保存参数完整：权威结果表、trade_date、全局筛选配置与执行期 warnings
        self.mock_rm.save_results.assert_awaited_once()
        assert self.mock_rm.save_results.await_args.args[1] is run_df
        save_kwargs = self.mock_rm.save_results.await_args.kwargs
        assert save_kwargs["trade_date"] == "2026-05-16"
        assert save_kwargs["params_snapshot"]["global_config"]["exclude_st"] is True
        assert save_kwargs["exec_warnings"] == [dep_msg]

        self.vm.switch_to_realtime()

        # 恢复本轮警告；页码/排序资格与标签保持快照语义
        assert self.vm._full_results is run_df
        assert self.vm.state.warnings == snap.warnings
        assert self.vm.state.empty_message is None
        assert self.vm.state.page_no == 1
        assert self.vm.state.sort_column == "name"
        assert self.vm.state.sort_ascending is False
        assert [row.values["name"] for row in self.vm.state.current_page_rows] == ["run"]

    async def test_history_result_snapshot_clears_stale_warnings(self):
        """VMS-F02: 旧快照有警告/空态 → HISTORY 完成无警告结果 → 切回清除旧诊断。"""
        from core.i18n import Message

        strategy = self._make_strategy()
        strategy.requires_fundamental_coverage = False
        run_df = pd.DataFrame({"ts_code": ["RUN.SZ"], "name": ["run"]})
        strategy.filter = AsyncMock(return_value=run_df)
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)
        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": [1]}),
                "trade_date": "2026-05-16",
            }
        )
        self.mock_rm.save_results = AsyncMock()
        stale_msg = Message("warn_stale")

        self.vm._full_results = pd.DataFrame({"ts_code": ["RT.SZ"], "name": ["rt"]})
        self.vm._update_pagination(
            warnings=(stale_msg,),
            empty_message=Message("screener_nomatch", {"total": 7}),
        )
        self.vm.switch_to_history()
        assert self.vm._realtime_snapshot is not None
        assert self.vm._realtime_snapshot.warnings == (stale_msg,)
        assert self.vm._realtime_snapshot.empty_message is not None

        self.vm._full_results = pd.DataFrame({"ts_code": ["H.SZ"], "name": ["history"]})
        self.vm._update_pagination(warnings=(), empty_message=None)

        await captured_factory(task_id="task-123")

        snap = self.vm._realtime_snapshot
        assert snap is not None
        assert snap.full_results is run_df
        assert snap.warnings == ()
        assert snap.empty_message is None

        self.vm.switch_to_realtime()

        # 旧警告/旧空态不得贴到本轮正常结果上
        assert self.vm._full_results is run_df
        assert self.vm.state.warnings == ()
        assert self.vm.state.empty_message is None

    async def test_execute_screening_sync_filter(self):
        strategy = self._make_strategy(is_async=False)
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)

        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": [1]}),
                "trade_date": "2026-05-16",
            }
        )

        with patch("ui.viewmodels.ai_stream_mixin.ThreadPoolManager") as MockTP:
            tp_instance = MagicMock()
            tp_instance.run_async = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["test"]}))
            MockTP.return_value = tp_instance
            await captured_factory(task_id="task-123")

        assert self.vm._full_results is not None
        assert len(self.vm._full_results) > 0

    async def test_execute_screening_with_diagnostics_degraded(self):
        strategy = self._make_strategy()
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)

        self.mock_dp.get_strategy_data = AsyncMock(
            return_value={
                "screening_data": pd.DataFrame({"a": [1]}),
                "trade_date": "2026-05-16",
                "_diagnostics": {
                    "strategy_ready": False,
                    "table_status": {
                        "table_a": {"ready": False},
                        "table_b": {"ready": True},
                    },
                },
            }
        )

        await captured_factory(task_id="task-123")

        assert self.vm._full_results is not None

    async def test_execute_screening_retries_on_empty_context(self):
        strategy = self._make_strategy()
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)

        call_count = 0

        async def _get_data(*, exclude_st: bool = True):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return None
            return {
                "screening_data": pd.DataFrame({"a": [1]}),
                "trade_date": "2026-05-16",
            }

        self.mock_dp.get_strategy_data = _get_data
        self.mock_dp.init_data = AsyncMock()

        await captured_factory(task_id="task-123")

        assert call_count == 2
        self.mock_dp.init_data.assert_awaited_once()

    async def test_run_strategy_task_rejected(self):
        """TaskManager 拒绝任务时，state.loading 为 False 且 status_color 为 warning。"""
        strategy = self._make_strategy()
        self.mock_sm.get_strategy.return_value = strategy
        self.mock_tm.submit_task.return_value = None

        await self.vm.run_strategy("momentum")

        assert self.vm.state.loading is False
        assert self.vm.state.status_color == "warning"

    async def test_run_strategy_resets_state(self):
        strategy = self._make_strategy()
        self.mock_sm.get_strategy.return_value = strategy

        self.vm._full_results = pd.DataFrame({"a": [1]})
        self.vm._set_state(page_no=5)
        self.vm._ai_buffer = [{"x": 1}]

        await self.vm.run_strategy("momentum")

        assert self.vm._full_results is None
        assert self.vm.state.page_no == 1
        assert self.vm._ai_buffer == []

    async def test_execute_screening_missing_trade_date(self):
        strategy = self._make_strategy()
        captured_factory = await self._capture_and_execute("momentum", strategy=strategy)

        self.mock_dp.get_strategy_data = AsyncMock(return_value={"screening_data": pd.DataFrame({"a": [1]})})

        with pytest.raises(RuntimeError, match="Strategy execution crashed"):
            await captured_factory(task_id="task-123")


class TestScreenerViewModelFlushAiBuffer:
    async def test_flush_with_data_realtime_no_existing_results(self, screener_vm):
        screener_vm._ai_buffer = [{"name": "Stock1", "ai_score": 85}]
        screener_vm._flush_pending = True

        await screener_vm._flush_ai_buffer()

        assert screener_vm._full_results is not None
        assert len(screener_vm._full_results) == 1
        assert screener_vm._ai_buffer == []
        assert screener_vm._flush_pending is False

    async def test_flush_with_data_realtime_existing_results(self, screener_vm):
        screener_vm._full_results = pd.DataFrame({"name": ["Stock0"], "ai_score": [70]})
        screener_vm._ai_buffer = [{"name": "Stock1", "ai_score": 85}]
        screener_vm._flush_pending = True

        with patch("ui.viewmodels.ai_stream_mixin.ThreadPoolManager") as MockTP:
            tp_instance = MagicMock()
            tp_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *args, **kwargs: fn(*args, **kwargs))
            MockTP.return_value = tp_instance
            await screener_vm._flush_ai_buffer()

        assert len(screener_vm._full_results) == 2
        assert screener_vm._flush_pending is False

    async def test_flush_history_mode_saves_to_discarded_buffer(self, screener_vm):
        screener_vm._set_state(mode="HISTORY")
        screener_vm._ai_buffer = [{"name": "Stock1", "ai_score": 85}]
        screener_vm._flush_pending = True

        await screener_vm._flush_ai_buffer()

        assert len(screener_vm._discarded_buffer) == 1
        assert screener_vm._ai_buffer == []
        assert screener_vm._flush_pending is False

    async def test_flush_empty_buffer(self, screener_vm):
        screener_vm._ai_buffer = []
        screener_vm._flush_pending = True

        await screener_vm._flush_ai_buffer()

        assert screener_vm._flush_pending is False

    async def test_flush_with_ai_score_sorts_and_reorders_columns(self, screener_vm):
        screener_vm._full_results = pd.DataFrame(
            {"name": ["Stock0"], "ai_score": [70], "ai_reason": ["ok"], "other": [1]}
        )
        screener_vm._ai_buffer = [{"name": "Stock1", "ai_score": 95, "ai_reason": "great", "other": 2}]
        screener_vm._flush_pending = True

        with patch("ui.viewmodels.ai_stream_mixin.ThreadPoolManager") as MockTP:
            tp_instance = MagicMock()
            tp_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *args, **kwargs: fn(*args, **kwargs))
            MockTP.return_value = tp_instance
            await screener_vm._flush_ai_buffer()

        cols = list(screener_vm._full_results.columns)
        assert cols.index("ai_score") < cols.index("other")

    async def test_flush_exception_resets_pending_flag(self, screener_vm):
        screener_vm._ai_buffer = [{"name": "Stock1"}]
        screener_vm._flush_pending = True

        with patch(
            "ui.viewmodels.screener_view_model.pd.DataFrame",
            side_effect=Exception("boom"),
        ):
            await screener_vm._flush_ai_buffer()

        assert screener_vm._flush_pending is False


class TestScreenerViewModelFlushDatasetOwnership:
    """VMS-F01: 最终权威提交与在途 flush 的数据集所有权回归。"""

    @staticmethod
    def _patch_paused_thread_pool(entered: asyncio.Event, release: asyncio.Event):
        """首个 CPU 任务挂起在 barrier，后续 CPU 任务直接同步执行。"""
        state = {"paused": False}

        async def _run_async(task_type, fn, *args, **kwargs):
            if not state["paused"]:
                state["paused"] = True
                entered.set()
                await release.wait()
            return fn(*args, **kwargs)

        mock_tp = MagicMock()
        mock_tp.run_async = AsyncMock(side_effect=_run_async)
        patcher = patch("ui.viewmodels.ai_stream_mixin.ThreadPoolManager", return_value=mock_tp)
        return patcher

    async def test_final_commit_not_overwritten_by_inflight_flush(self, screener_vm):
        """在途 flush 已换出旧批次时，最终权威 F 仍完整上屏（C 不丢、A/B 不重复）。"""
        entered = asyncio.Event()
        release = asyncio.Event()

        screener_vm._full_results = pd.DataFrame({"name": ["A"], "ai_score": [10.0]})
        screener_vm._update_pagination()
        screener_vm._ai_buffer = [{"name": "A", "ai_score": 10.0}]
        screener_vm._flush_pending = True

        with self._patch_paused_thread_pool(entered, release):
            flush_task = asyncio.create_task(screener_vm._flush_ai_buffer())
            await entered.wait()
            # flush 已换出 [A]，此后 B 抵达缓冲；本次运行最终以权威 F=[A,B,C] 收尾。
            screener_vm._ai_buffer.append({"name": "B", "ai_score": 20.0})
            final_df = pd.DataFrame({"name": ["A", "B", "C"], "ai_score": [10.0, 20.0, 30.0]})
            commit_task = asyncio.create_task(screener_vm._commit_realtime_results_in_lock(final_df, warnings=()))
            # 与 flush 共用结果锁：最终提交必须排在已持锁的在途 flush 之后。
            await asyncio.sleep(0)
            assert not commit_task.done()

            release.set()
            await flush_task
            await commit_task

        assert screener_vm._full_results is final_df
        assert set(screener_vm._full_results["name"]) == {"A", "B", "C"}
        assert [row.values["name"] for row in screener_vm.state.current_page_rows] == [
            "A",
            "B",
            "C",
        ]
        assert screener_vm.state.total_items == 3
        assert screener_vm._ai_buffer == []
        assert screener_vm._discarded_buffer == []

    async def test_history_commit_survives_inflight_flush_and_restores_authoritative_result(self, screener_vm):
        """flush 挂起时切 HISTORY：历史可见表/标签/警告不被旧批次覆盖，切回实时恢复权威结果。"""
        from core.i18n import Message

        entered = asyncio.Event()
        release = asyncio.Event()
        hist_msg = Message("screener_nomatch", {"total": 0})

        snapshot_df = pd.DataFrame({"name": ["RT"], "ai_score": [10.0]})
        screener_vm._full_results = snapshot_df
        screener_vm._update_pagination()
        screener_vm._ai_buffer = [{"name": "RT_LATE", "ai_score": 20.0}]
        screener_vm._flush_pending = True

        with self._patch_paused_thread_pool(entered, release):
            flush_task = asyncio.create_task(screener_vm._flush_ai_buffer())
            await entered.wait()

            screener_vm.switch_to_history()
            # 历史表的有效提交（生产路径 load_history_data 会排队等同一把锁）。
            history_df = pd.DataFrame({"name": ["H"], "ai_score": [30.0]})
            screener_vm._full_results = history_df
            screener_vm._update_pagination(
                page_no=1,
                warnings=(hist_msg,),
                status_message=hist_msg,
                status_color="info",
            )

            # 运行在 HISTORY 中完成：权威结果写入实时快照（锁内排队，flush 释放后执行）。
            final_df = pd.DataFrame({"name": ["F"], "ai_score": [40.0]})
            commit_task = asyncio.create_task(screener_vm._commit_realtime_results_in_lock(final_df))
            await asyncio.sleep(0)
            assert not commit_task.done()

            release.set()
            await flush_task
            await commit_task

        assert screener_vm._full_results is history_df
        assert [row.values["name"] for row in screener_vm.state.current_page_rows] == ["H"]
        assert screener_vm.state.warnings == (hist_msg,)
        assert screener_vm.state.status_message == hist_msg
        assert screener_vm.state.status_color == "info"
        assert screener_vm._discarded_buffer == []

        screener_vm.switch_to_realtime()

        assert screener_vm._full_results is final_df
        assert [row.values["name"] for row in screener_vm.state.current_page_rows] == ["F"]
        assert screener_vm._ai_buffer == []
        assert screener_vm._discarded_buffer == []

    async def test_mode_roundtrip_requeues_inflight_batch_without_duplicate(self, screener_vm):
        """HISTORY→REALTIME 往返后，在途批次归还缓冲并按最新数据重算，无重复行。"""
        entered = asyncio.Event()
        release = asyncio.Event()

        screener_vm._full_results = pd.DataFrame({"name": ["BASE"], "ai_score": [10.0]})
        screener_vm._update_pagination()
        screener_vm._ai_buffer = [{"name": "LATE", "ai_score": 20.0}]
        screener_vm._flush_pending = True

        with self._patch_paused_thread_pool(entered, release):
            flush_task = asyncio.create_task(screener_vm._flush_ai_buffer())
            await entered.wait()
            screener_vm.switch_to_history()
            screener_vm.switch_to_realtime()
            release.set()
            await flush_task
            # 归还批次后应在 finally 中安排一次基于最新数据的重算。
            for _ in range(10):
                if not screener_vm._flush_pending and not screener_vm._ai_buffer:
                    break
                await asyncio.sleep(0)

        assert screener_vm._full_results is not None
        assert sorted(screener_vm._full_results["name"]) == ["BASE", "LATE"]
        assert len(screener_vm._full_results) == 2
        assert screener_vm._ai_buffer == []

    async def test_sequential_flushes_keep_sorted_no_duplicates(self, screener_vm):
        """无交错普通批次连续 flush：按 ai_score 降序，行不重复。"""
        batches = [
            {"name": "Low", "ai_score": 30.0},
            {"name": "High", "ai_score": 90.0},
            {"name": "Mid", "ai_score": 60.0},
        ]

        with patch("ui.viewmodels.ai_stream_mixin.ThreadPoolManager") as MockTP:
            tp_instance = MagicMock()
            tp_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *args, **kwargs: fn(*args, **kwargs))
            MockTP.return_value = tp_instance
            for batch in batches:
                screener_vm._ai_buffer = [batch]
                screener_vm._flush_pending = True
                await screener_vm._flush_ai_buffer()

        assert [row.values["name"] for row in screener_vm.state.current_page_rows] == [
            "High",
            "Mid",
            "Low",
        ]
        assert screener_vm.state.total_items == 3
        assert screener_vm._ai_buffer == []


class TestScreenerViewModelLoadHistoryTree:
    async def test_with_data(self, screener_vm):
        df = pd.DataFrame(
            {
                "trade_date": ["2026-05-16", "2026-05-16", "2026-05-15"],
                "run_id": ["r1", "r2", "r3"],
                "strategy_name": ["momentum", "value", "momentum"],
                "cnt": [5, 3, 7],
            }
        )
        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM:
            cm_instance = MagicMock()
            cm_instance.screener_dao.get_history_tree = AsyncMock(return_value=df)
            MockCM.return_value = cm_instance
            await screener_vm.load_history_tree()

        rows = screener_vm.state.history_tree.rows
        assert len(rows) == 2
        row_0516 = next(r for r in rows if r.d_key == "2026-05-16")
        assert row_0516.total_cnt == 8
        assert len(row_0516.strategies) == 2
        assert row_0516.strategies[0].run_id == "r1"
        assert row_0516.strategies[0].strategy_name == "momentum"
        row_0515 = next(r for r in rows if r.d_key == "2026-05-15")
        assert row_0515.total_cnt == 7
        assert len(row_0515.strategies) == 1
        assert row_0515.strategies[0].run_id == "r3"
        # offset = 0 + len(df) = 3, has_more = len(df) >= 30 is False
        assert screener_vm.state.history_tree.offset == 3
        assert screener_vm.state.history_tree.has_more is False

    async def test_with_empty_data(self, screener_vm):
        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM:
            cm_instance = MagicMock()
            cm_instance.screener_dao.get_history_tree = AsyncMock(return_value=pd.DataFrame())
            MockCM.return_value = cm_instance
            await screener_vm.load_history_tree()

        assert screener_vm.state.history_tree.rows == ()
        assert screener_vm.state.history_tree.offset == 0
        assert screener_vm.state.history_tree.has_more is False

    async def test_with_none_data(self, screener_vm):
        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM:
            cm_instance = MagicMock()
            cm_instance.screener_dao.get_history_tree = AsyncMock(return_value=None)
            MockCM.return_value = cm_instance
            await screener_vm.load_history_tree()

        assert screener_vm.state.history_tree.rows == ()
        assert screener_vm.state.history_tree.offset == 0
        assert screener_vm.state.history_tree.has_more is False

    async def test_with_append_uses_state_offset(self, screener_vm):
        # 预设 offset=10 模拟已加载过一页; append=True 时 VM 应将其透传到 cache
        screener_vm._set_state(history_tree=replace(screener_vm.state.history_tree, offset=10))
        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM:
            cm_instance = MagicMock()
            cm_instance.screener_dao.get_history_tree = AsyncMock(return_value=None)
            MockCM.return_value = cm_instance
            await screener_vm.load_history_tree(append=True)

        cm_instance.screener_dao.get_history_tree.assert_awaited_once_with(offset=10)


class TestScreenerViewModelLoadHistoryData:
    async def test_with_data_and_ai_score(self, screener_vm):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"], "ai_score": [85]})

        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM:
            cm_instance = MagicMock()
            cm_instance.screener_dao.get_history_records = AsyncMock(return_value=df)
            MockCM.return_value = cm_instance
            await screener_vm.load_history_data("2026-05-16")

        assert screener_vm._full_results is not None
        assert screener_vm.state.sort_column == "ai_score"
        assert screener_vm.state.sort_ascending is False
        assert screener_vm.state.page_no == 1

    async def test_with_data_no_ai_score(self, screener_vm):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"]})
        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM:
            cm_instance = MagicMock()
            cm_instance.screener_dao.get_history_records = AsyncMock(return_value=df)
            MockCM.return_value = cm_instance
            await screener_vm.load_history_data("2026-05-16")

        assert screener_vm.state.sort_column is None

    async def test_with_empty_data(self, screener_vm):
        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM:
            cm_instance = MagicMock()
            cm_instance.screener_dao.get_history_records = AsyncMock(return_value=pd.DataFrame())
            MockCM.return_value = cm_instance
            await screener_vm.load_history_data("2026-05-16")

        assert isinstance(screener_vm._full_results, pd.DataFrame)
        assert screener_vm._full_results.empty
        assert screener_vm.state.sort_column is None

    async def test_with_none_data(self, screener_vm):
        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM:
            cm_instance = MagicMock()
            cm_instance.screener_dao.get_history_records = AsyncMock(return_value=None)
            MockCM.return_value = cm_instance
            await screener_vm.load_history_data("2026-05-16")

        assert isinstance(screener_vm._full_results, pd.DataFrame)
        assert screener_vm._full_results.empty

    async def test_with_strategy_name_and_run_id(self, screener_vm):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["Test"]})
        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM:
            cm_instance = MagicMock()
            cm_instance.screener_dao.get_history_records = AsyncMock(return_value=df)
            MockCM.return_value = cm_instance
            await screener_vm.load_history_data("2026-05-16", strategy_name="momentum", run_id="r1")

        cm_instance.screener_dao.get_history_records.assert_awaited_once_with("2026-05-16", "momentum", "r1")


class TestScreenerViewModelResultOwnership:
    """UIR-F09-002: 历史/实时结果所有权 —— 请求代次 + 数据集修订号守卫。

    目标不变量：``(mode, dataset_owner, request_generation)`` 一致才可提交可见数据；
    过期响应不得覆盖更新的历史请求结果，也不得覆盖切回实时后恢复的快照。
    """

    async def test_out_of_order_history_responses_keep_latest(self, screener_vm):
        """Given A/B 两个可控请求，When B 先回 B1、A 后回 A1，Then 数据/标签/warnings 都保持 B。"""
        df_a = pd.DataFrame({"ts_code": ["A.SZ"], "name": ["A"], "exec_warnings": ['[{"key": "warn_a"}]']})
        df_b = pd.DataFrame({"ts_code": ["B.SZ"], "name": ["B"], "exec_warnings": ['[{"key": "warn_b"}]']})
        loop = asyncio.get_running_loop()
        fut_a = loop.create_future()
        fut_b = loop.create_future()
        pending = iter([fut_a, fut_b])

        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM:
            cm = MagicMock()
            cm.screener_dao.get_history_records = MagicMock(side_effect=lambda *a, **k: next(pending))
            MockCM.return_value = cm

            task_a = asyncio.create_task(screener_vm.load_history_data("2026-05-16", run_id="runidAAA"))
            await asyncio.sleep(0)
            task_b = asyncio.create_task(screener_vm.load_history_data("2026-05-16", run_id="runidBBB"))
            await asyncio.sleep(0)

            fut_b.set_result(df_b)  # B 先返回
            for _ in range(5):
                await asyncio.sleep(0)
            fut_a.set_result(df_a)  # A 后返回（应被丢弃）
            await task_a
            await task_b

        assert screener_vm._full_results is df_b
        assert screener_vm.state.loading is False
        assert screener_vm._loading_owner is None
        assert screener_vm.state.status_message.params["label"] == "#runidBBB"
        assert any(m.key == "warn_b" for m in screener_vm.state.warnings)
        assert all(m.key != "warn_a" for m in screener_vm.state.warnings)

    async def test_late_history_response_after_realtime_switch_is_discarded(self, screener_vm):
        """Given A pending，When 切实时恢复 R 再释放 A，Then 表/导出仍 R，且 loading 复位。"""
        df_r = pd.DataFrame({"ts_code": ["R.SZ"], "name": ["R"]})
        screener_vm._full_results = df_r
        screener_vm.switch_to_history()  # 快照 R，进入 HISTORY

        fut_a = asyncio.get_running_loop().create_future()
        with patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM:
            cm = MagicMock()
            cm.screener_dao.get_history_records = MagicMock(return_value=fut_a)
            MockCM.return_value = cm

            task_a = asyncio.create_task(screener_vm.load_history_data("2026-05-16", run_id="runidAAA"))
            await asyncio.sleep(0)
            screener_vm.switch_to_realtime()  # 恢复 R
            assert screener_vm._full_results is df_r

            fut_a.set_result(pd.DataFrame({"ts_code": ["X.SZ"], "name": ["X"]}))
            await task_a

        assert screener_vm._full_results is df_r
        assert screener_vm.get_export_data() is df_r
        assert screener_vm.state.loading is False

    async def test_sort_writeback_discarded_when_dataset_replaced(self, screener_vm):
        """Given 排序 await 期间数据集被整体替换（修订号推进），Then 过期排序结果不写回。"""
        screener_vm._full_results = pd.DataFrame({"a": [3, 1, 2]})
        screener_vm._update_pagination()

        started = asyncio.Event()
        release = asyncio.Event()

        async def _slow_sort(*args, **kwargs):
            started.set()
            await release.wait()
            return pd.DataFrame({"a": [1, 2, 3]})

        with patch("ui.viewmodels.pagination_sorting_mixin.ThreadPoolManager") as MockTP:
            MockTP.return_value.run_async = _slow_sort
            task = asyncio.create_task(screener_vm.sort_data("a", ascending=True))
            await started.wait()
            # 模拟绕过锁的写者（运行完成 / 模式切换）：整体替换数据集并推进修订号
            new_df = pd.DataFrame({"a": [9, 8, 7]})
            screener_vm._full_results = new_df
            screener_vm._dataset_revision += 1
            release.set()
            await task

        assert screener_vm._full_results is new_df
        assert screener_vm.state.loading is False


class TestScreenerViewModelLoadingOwnership:
    """VMS-F03: loading 操作所有权 —— 旧代次不得写旧 rows/标签/警告，也不得清新操作 loading。"""

    @staticmethod
    def _paused_sort(entered: asyncio.Event, release: asyncio.Event, result_df: pd.DataFrame):
        """返回首个 CPU 排序挂起在 barrier 的 ThreadPoolManager patch。"""

        async def _run_async(task_type, fn, *args, **kwargs):
            entered.set()
            await release.wait()
            return result_df

        mock_tp = MagicMock()
        mock_tp.run_async = _run_async
        return patch("ui.viewmodels.pagination_sorting_mixin.ThreadPoolManager", return_value=mock_tp)

    async def test_old_sort_keeps_new_history_loading_until_history_finishes(self, screener_vm):
        """S 排序挂起 → B 历史加载接管 → 放行 S：B 加载期 loading 保持 True，完成后归 B。"""
        screener_vm.switch_to_history()
        df_a = pd.DataFrame({"ts_code": ["A.SZ"], "name": ["A"], "ai_score": [1.0]})
        screener_vm._full_results = df_a
        screener_vm._update_pagination()

        entered = asyncio.Event()
        release = asyncio.Event()
        fut_b = asyncio.get_running_loop().create_future()
        df_b = pd.DataFrame(
            {
                "ts_code": ["B.SZ"],
                "name": ["B"],
                "ai_score": [2.0],
                "exec_warnings": ['[{"key": "warn_b"}]'],
            },
        )

        with (
            self._paused_sort(entered, release, pd.DataFrame(df_a)),
            patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM,
        ):
            cm = MagicMock()
            cm.screener_dao.get_history_records = MagicMock(return_value=fut_b)
            MockCM.return_value = cm

            sort_task = asyncio.create_task(screener_vm.sort_data("ai_score", ascending=True))
            await entered.wait()

            history_task = asyncio.create_task(
                screener_vm.load_history_data("2026-05-16", run_id="runidBBB"),
            )
            await asyncio.sleep(0)
            assert screener_vm.state.loading is True

            release.set()
            await sort_task
            # 旧排序不写回旧 rows，也不清 B 的 loading
            assert screener_vm.state.loading is True
            assert screener_vm._full_results is df_a

            fut_b.set_result(df_b)
            await history_task

        assert screener_vm.state.loading is False
        assert screener_vm._full_results is df_b
        assert [row.values["name"] for row in screener_vm.state.current_page_rows] == ["B"]
        assert screener_vm.state.status_message.params["label"] == "#runidBBB"
        assert any(m.key == "warn_b" for m in screener_vm.state.warnings)
        assert screener_vm._loading_owner is None

    async def test_old_sort_discarded_after_mode_switch_and_new_history(self, screener_vm):
        """S 挂起 → mode 切换推进 revision + B 历史加载 → 放行 S：S 不写旧数据、不清 B loading。"""
        screener_vm._full_results = pd.DataFrame({"ts_code": ["R.SZ"], "name": ["R"], "ai_score": [9.0]})
        screener_vm.switch_to_history()
        screener_vm._full_results = pd.DataFrame({"ts_code": ["A.SZ"], "name": ["A"], "ai_score": [1.0]})
        screener_vm._update_pagination()

        entered = asyncio.Event()
        release = asyncio.Event()
        fut_b = asyncio.get_running_loop().create_future()
        df_b = pd.DataFrame({"ts_code": ["B.SZ"], "name": ["B"], "ai_score": [2.0]})

        with (
            self._paused_sort(entered, release, pd.DataFrame({"ts_code": ["A.SZ"], "name": ["A"], "ai_score": [1.0]})),
            patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM,
        ):
            cm = MagicMock()
            cm.screener_dao.get_history_records = MagicMock(return_value=fut_b)
            MockCM.return_value = cm

            sort_task = asyncio.create_task(screener_vm.sort_data("ai_score", ascending=True))
            await entered.wait()

            screener_vm.switch_to_realtime()
            screener_vm.switch_to_history()
            history_task = asyncio.create_task(
                screener_vm.load_history_data("2026-05-16", run_id="runidBBB"),
            )
            await asyncio.sleep(0)
            assert screener_vm.state.loading is True

            release.set()
            await sort_task
            # 数据集修订号已变 → 旧排序整体丢弃，且不得清 B loading
            assert screener_vm.state.loading is True
            assert screener_vm._full_results is None

            fut_b.set_result(df_b)
            await history_task

        assert screener_vm.state.loading is False
        assert screener_vm._full_results is df_b
        assert [row.values["name"] for row in screener_vm.state.current_page_rows] == ["B"]

    async def test_old_sort_failure_keeps_successor_loading_and_old_rows(self, screener_vm):
        """S 排序异常且 B 已接管：保留旧顺序，不写 sort_failed 状态，不清 B loading。"""
        screener_vm.switch_to_history()
        df_a = pd.DataFrame({"ts_code": ["A.SZ"], "name": ["A"], "ai_score": [1.0]})
        screener_vm._full_results = df_a
        screener_vm._update_pagination()
        status_before = screener_vm.state.status_message

        entered = asyncio.Event()
        release = asyncio.Event()
        fut_b = asyncio.get_running_loop().create_future()
        df_b = pd.DataFrame({"ts_code": ["B.SZ"], "name": ["B"], "ai_score": [2.0]})

        async def _failing_sort(*args, **kwargs):
            entered.set()
            await release.wait()
            raise RuntimeError("sort boom")

        mock_tp = MagicMock()
        mock_tp.run_async = _failing_sort

        with (
            patch("ui.viewmodels.pagination_sorting_mixin.ThreadPoolManager", return_value=mock_tp),
            patch("ui.viewmodels.history_mode_mixin.CacheManager") as MockCM,
        ):
            cm = MagicMock()
            cm.screener_dao.get_history_records = MagicMock(return_value=fut_b)
            MockCM.return_value = cm

            sort_task = asyncio.create_task(screener_vm.sort_data("ai_score", ascending=True))
            await entered.wait()

            history_task = asyncio.create_task(
                screener_vm.load_history_data("2026-05-16", run_id="runidBBB"),
            )
            await asyncio.sleep(0)
            assert screener_vm.state.loading is True

            release.set()
            await sort_task
            assert screener_vm.state.loading is True
            assert screener_vm._full_results is df_a
            assert screener_vm.state.status_message == status_before

            fut_b.set_result(df_b)
            await history_task

        assert screener_vm.state.loading is False
        assert screener_vm._full_results is df_b


class TestScreenerViewModelExportResults:
    async def test_successful_export(self, screener_vm):
        screener_vm._full_results = pd.DataFrame({"a": [1, 2], "b": [3, 4]})

        with patch("ui.viewmodels.export_mixin.ThreadPoolManager") as MockTP:
            tp_instance = MagicMock()
            tp_instance.run_async = AsyncMock(return_value=None)
            MockTP.return_value = tp_instance
            filepath, error = await screener_vm.export_results("/tmp/test.csv")

        assert filepath == "/tmp/test.csv"
        assert error is None

    async def test_export_no_data(self, screener_vm):
        screener_vm._full_results = None
        filepath, error = await screener_vm.export_results("/tmp/test.csv")
        assert filepath is None
        assert error == "No data to export"

    async def test_export_empty_dataframe(self, screener_vm):
        screener_vm._full_results = pd.DataFrame()
        filepath, error = await screener_vm.export_results("/tmp/test.csv")
        assert filepath is None
        assert error == "No data to export"

    async def test_export_exception(self, screener_vm):
        screener_vm._full_results = pd.DataFrame({"a": [1]})

        with patch("ui.viewmodels.export_mixin.ThreadPoolManager") as MockTP:
            tp_instance = MagicMock()
            tp_instance.run_async = AsyncMock(side_effect=PermissionError("denied"))
            MockTP.return_value = tp_instance
            filepath, error = await screener_vm.export_results("/tmp/test.csv")

        assert filepath is None
        assert "denied" in error


class TestScreenerViewModelGetStrategyDesc:
    def test_with_valid_strategy(self, screener_vm, mock_sm):
        """get_strategy_desc 返回 Message (desc_key + params), VM 不感知 locale (§3.2)."""
        from core.i18n import Message

        mock_strategy = MagicMock()
        mock_strategy.desc_key = "strategy_desc_key"
        mock_sm.get_strategy.return_value = mock_strategy

        result = screener_vm.get_strategy_desc("momentum")

        assert isinstance(result, Message)
        assert result.key == "strategy_desc_key"
        assert result.params == {}
        mock_sm.get_strategy.assert_called_once_with("momentum")

    def test_with_no_strategy(self, screener_vm, mock_sm):
        """get_strategy_desc 策略不存在时返回 None."""
        mock_sm.get_strategy.return_value = None
        result = screener_vm.get_strategy_desc("nonexistent")
        assert result is None


class TestScreenerViewModelOnAiProgress:
    def test_updates_state_status(self, screener_vm):
        """_on_ai_progress 更新 state.status_message/status_color（替代 on_status 回调）。"""
        screener_vm._on_ai_progress(5, 10, "analyzing")

        assert screener_vm.state.status_color == "info"
        assert screener_vm.state.status_message is not None
        assert screener_vm.state.status_message.key == "screener_ai_analyzing"
        assert screener_vm.state.status_message.params == {"done": 5, "total": 10, "msg": "analyzing"}


class TestScreenerViewModelOnAiResultStreamFlush:
    def test_flush_via_main_loop_fallback(self, screener_vm):
        """无 running loop 时，通过 _main_loop fallback 调度 flush（loop.create_task）。

        新 Mixin._get_loop_or_none 有 isinstance(loop, AbstractEventLoop) 守卫，
        需用 spec=AbstractEventLoop 的 mock 通过；调度机制从 run_coroutine_threadsafe
        改为 loop.create_task（Mixin 统一 lazy getter，架构 P1-2）。
        """
        screener_vm._last_ai_update = 0
        screener_vm._flush_pending = False
        # spec=AbstractEventLoop 使 isinstance 守卫通过（Mixin._get_loop_or_none 防御）
        screener_vm._main_loop = MagicMock(spec=asyncio.AbstractEventLoop)
        screener_vm._main_loop.is_running.return_value = True
        screener_vm._flush_ai_buffer = MagicMock()

        with patch.object(asyncio, "get_running_loop", side_effect=RuntimeError("no loop")):
            row = {"name": "TestStock", "ai_score": 85, "thinking": "good"}
            screener_vm._on_ai_result_stream(row)

        # 新机制：通过 loop.create_task(_flush_ai_buffer()) 调度（不再用 run_coroutine_threadsafe）
        # 强断言：验证传入的是 _flush_ai_buffer() 返回的 coroutine（mock 替身即 return_value）
        screener_vm._main_loop.create_task.assert_called_once_with(screener_vm._flush_ai_buffer.return_value)
        assert len(screener_vm._ai_buffer) == 1
        # Log still appended to state
        assert len(screener_vm.state.logs) == 1

    def test_flush_no_loop_available(self, screener_vm):
        """无可用 loop 时，flush_pending 重置为 False，但日志仍追加到 state。"""
        screener_vm._last_ai_update = 0
        screener_vm._flush_pending = False
        screener_vm._main_loop = None

        with patch.object(asyncio, "get_running_loop", side_effect=RuntimeError("no loop")):
            row = {"name": "TestStock", "ai_score": 85, "thinking": "good"}
            screener_vm._on_ai_result_stream(row)

        assert screener_vm._flush_pending is False
        assert len(screener_vm._ai_buffer) == 1
        assert len(screener_vm.state.logs) == 1

    def test_flush_already_pending_skips_scheduling(self, screener_vm):
        """flush_pending 为 True 时，跳过调度但日志仍追加到 state。"""
        screener_vm._last_ai_update = 0
        screener_vm._flush_pending = True

        with patch.object(asyncio, "get_running_loop") as mock_get_loop:
            row = {"name": "TestStock", "ai_score": 85, "thinking": "good"}
            screener_vm._on_ai_result_stream(row)

        mock_get_loop.assert_not_called()
        assert len(screener_vm._ai_buffer) == 1
        assert len(screener_vm.state.logs) == 1


# ============================================================================
# Message dataclass 测试 — VM state 中的 i18n 消息字段契约
# ============================================================================


from ui.viewmodels import Message  # noqa: E402


class TestMessageDataclass:
    """Message dataclass 契约测试：验证 i18n 消息字段的不变式。

    Message 是 VM state 中的 i18n 消息载体（方案 §3.1）：
    - VM 只产出 (key, params)，不感知 locale
    - View 渲染时调 I18n.get(msg.key, **msg.params)
    """

    def test_key_only_uses_default_empty_params(self) -> None:
        """仅 key：params 默认为空 dict（非 None）。"""
        msg = Message(key="screener_load_failed")

        assert msg.key == "screener_load_failed"
        assert msg.params == {}
        assert isinstance(msg.params, dict)

    def test_key_with_params(self) -> None:
        """key + params：完整字段。"""
        msg = Message(key="strategy_missing_apis", params={"api": "daily"})

        assert msg.key == "strategy_missing_apis"
        assert msg.params == {"api": "daily"}

    def test_default_params_not_shared_across_instances(self) -> None:
        """default_factory 保证每个 Message 的 params 是独立 dict。"""
        msg1 = Message(key="a")
        msg2 = Message(key="b")

        msg1.params["x"] = 1

        assert msg2.params == {}  # msg2.params 不受 msg1 修改影响

    def test_frozen_raises_on_attribute_assignment(self) -> None:
        """frozen=True：直接赋值抛 FrozenInstanceError。"""
        from dataclasses import FrozenInstanceError

        msg = Message(key="x")

        with pytest.raises(FrozenInstanceError):
            msg.key = "y"  # type: ignore[misc]

    def test_frozen_raises_on_params_reassignment(self) -> None:
        """frozen=True：params 字段不可重新赋值。"""
        from dataclasses import FrozenInstanceError

        msg = Message(key="x")

        with pytest.raises(FrozenInstanceError):
            msg.params = {"new": 1}  # type: ignore[misc]

    def test_equality_same_key_and_params(self) -> None:
        """相同 key + params 的两个 Message 相等。"""
        msg1 = Message(key="x", params={"a": 1})
        msg2 = Message(key="x", params={"a": 1})

        assert msg1 == msg2

    def test_inequality_different_key(self) -> None:
        """不同 key 的 Message 不等。"""
        msg1 = Message(key="x")
        msg2 = Message(key="y")

        assert msg1 != msg2

    def test_inequality_different_params(self) -> None:
        """相同 key 但不同 params 的 Message 不等。"""
        msg1 = Message(key="x", params={"a": 1})
        msg2 = Message(key="x", params={"a": 2})

        assert msg1 != msg2

    def test_params_accepts_arbitrary_value_types(self) -> None:
        """params 值可为任意类型（str/int/list/dict）。"""
        msg = Message(
            key="x",
            params={"name": "策略A", "count": 10, "tags": ["a", "b"], "meta": {"k": "v"}},
        )

        assert msg.params["name"] == "策略A"
        assert msg.params["count"] == 10
        assert msg.params["tags"] == ["a", "b"]
        assert msg.params["meta"] == {"k": "v"}

    def test_i18n_get_unpacks_params(self) -> None:
        """View 消费：I18n.get(msg.key, **msg.params) 解包 params。

        验证 Message 契约与 I18n.get(key, **params) 调用模式兼容。
        """
        from core.i18n import I18n

        msg = Message(key="home_northbound")
        # I18n.get(msg.key, **msg.params) 应不抛异常
        result = I18n.get(msg.key, **msg.params)
        assert isinstance(result, str)
        assert len(result) > 0
