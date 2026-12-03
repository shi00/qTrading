"""WatchlistViewModel 单元测试 (FR-UX-004, Task 4.2).

测试 VM state/commands，不依赖 Flet 渲染。
覆盖:
1. State frozen + 默认值
2. load_watchlist() 调用 cache.get_watchlist 并更新 state
3. add_to_watchlist() 调用 cache.add_to_watchlist 并刷新
4. remove_from_watchlist() 调用 cache.remove_from_watchlist 并刷新
5. is_in_watchlist() 返回 bool
6. 错误处理: CancelledError 传播 (R2) / 普通异常转为 Message
7. VM 只产出 Message (i18n key)，不调 I18n.get
"""

from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from services.stock_detail_service import StockQuote
from ui.viewmodels import Message
from ui.viewmodels.watchlist_view_model import (
    StockSearchRow,
    WatchlistMutationResult,
    WatchlistRow,
    WatchlistViewModel,
    _df_to_stock_search_rows,
    _df_to_watchlist_rows,
    _merge_quotes,
)

pytestmark = pytest.mark.unit


# --- Fixtures ---


@pytest.fixture
def mock_cache():
    """Mock CacheManager（避免单例污染）。"""
    cache = MagicMock()
    cache.get_watchlist = AsyncMock(return_value=pd.DataFrame())
    cache.add_to_watchlist = AsyncMock(return_value=1)
    cache.add_to_watchlist_checked = AsyncMock(return_value=1)
    cache.remove_from_watchlist = AsyncMock(return_value=1)
    cache.is_in_watchlist = AsyncMock(return_value=False)
    cache.search_stocks = AsyncMock(return_value=pd.DataFrame())
    # R2-I13：重复关注/改备注前按 ts_code 读取已有备注。
    cache.get_watchlist_note = AsyncMock(return_value=None)
    # UX-09 MAJOR-04：StockDetailService 经 CacheManager 代理批量取行情/详情。
    cache.get_latest_quotes_bulk = AsyncMock(return_value=pd.DataFrame())
    cache.get_latest_ai_reviews_bulk = AsyncMock(return_value=pd.DataFrame())
    cache.get_latest_indicators_bulk = AsyncMock(return_value=pd.DataFrame())
    cache.get_latest_financials_bulk = AsyncMock(return_value=pd.DataFrame())
    cache.get_stock_basic_bulk = AsyncMock(return_value=pd.DataFrame())
    cache.get_recent_quotes = AsyncMock(return_value=pd.DataFrame())
    # D04-09：StockDetailService 合并前查询申万映射，mock 需返回 awaitable。
    cache.get_sw_l2_mapping = AsyncMock(return_value={})
    return cache


@pytest.fixture
def vm(mock_cache):
    return WatchlistViewModel(cache=mock_cache)


def _make_watchlist_df() -> pd.DataFrame:
    """构造一个包含 2 行的 watchlist DataFrame。"""
    return pd.DataFrame(
        {
            "ts_code": ["000001.SZ", "600000.SH"],
            "stock_name": ["平安银行", "浦发银行"],
            "added_at": ["2026-07-29 10:00:00", "2026-07-28 09:00:00"],
            "note": ["测试备注", None],
        }
    )


# --- State immutability ---


class TestStateImmutability:
    def test_state_is_frozen(self, vm):
        with pytest.raises(FrozenInstanceError, match="cannot assign to field"):
            vm.state.is_loading = True  # type: ignore[misc]

    def test_default_state(self, vm):
        assert vm.state.watchlist_rows == ()
        assert vm.state.is_loading is False
        assert vm.state.load_error is None
        assert vm.state.load_error_detail is None


# --- load_watchlist ---


class TestLoadWatchlist:
    @pytest.mark.asyncio
    async def test_load_watchlist_updates_state(self, vm, mock_cache):
        mock_cache.get_watchlist.return_value = _make_watchlist_df()
        await vm.load_watchlist()
        assert len(vm.state.watchlist_rows) == 2
        row0 = vm.state.watchlist_rows[0]
        assert row0.ts_code == "000001.SZ"
        assert row0.stock_name == "平安银行"
        assert row0.note == "测试备注"
        assert vm.state.is_loading is False
        assert vm.state.load_error is None

    @pytest.mark.asyncio
    async def test_load_watchlist_empty_df(self, vm, mock_cache):
        mock_cache.get_watchlist.return_value = pd.DataFrame()
        await vm.load_watchlist()
        assert vm.state.watchlist_rows == ()
        assert vm.state.is_loading is False

    @pytest.mark.asyncio
    async def test_load_watchlist_sets_loading_during_fetch(self, vm, mock_cache):
        """加载中 is_loading=True，完成后 False。"""
        states_during: list[bool] = []

        async def _capture_loading(*args, **kwargs):
            states_during.append(vm.state.is_loading)
            return _make_watchlist_df()

        mock_cache.get_watchlist.side_effect = _capture_loading
        await vm.load_watchlist()
        assert states_during == [True]
        assert vm.state.is_loading is False

    @pytest.mark.asyncio
    async def test_load_watchlist_propagates_cancelled_error(self, vm, mock_cache):
        import asyncio

        mock_cache.get_watchlist.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion CancelledError 传播契约：raises 即验证，VM 不得吞没取消信号
            await vm.load_watchlist()
        assert vm.state.is_loading is False

    @pytest.mark.asyncio
    async def test_load_watchlist_sets_error_message_on_exception(self, vm, mock_cache):
        mock_cache.get_watchlist.side_effect = RuntimeError("db error")
        await vm.load_watchlist()
        assert vm.state.load_error is not None
        assert isinstance(vm.state.load_error, Message)
        assert vm.state.is_loading is False

    @pytest.mark.asyncio
    async def test_load_watchlist_sets_error_detail_on_exception(self, vm, mock_cache):
        """Task 11.4: 失败时设置 load_error_detail (已脱敏)."""
        mock_cache.get_watchlist.side_effect = RuntimeError("db error at /home/user/secret/path")
        await vm.load_watchlist()
        assert vm.state.load_error_detail is not None
        # 路径应被脱敏 (DataSanitizer 将文件路径替换为 <PATH>)
        assert "/home/user/secret/path" not in vm.state.load_error_detail
        assert "<PATH>" in vm.state.load_error_detail

    @pytest.mark.asyncio
    async def test_load_watchlist_clears_error_detail_on_success(self, vm, mock_cache):
        """Task 11.4: 成功后 load_error_detail=None (即使之前有错误)."""
        # 先制造一次失败
        mock_cache.get_watchlist.side_effect = RuntimeError("first error")
        await vm.load_watchlist()
        assert vm.state.load_error_detail is not None
        # 再成功
        mock_cache.get_watchlist.side_effect = None
        mock_cache.get_watchlist.return_value = _make_watchlist_df()
        await vm.load_watchlist()
        assert vm.state.load_error_detail is None
        assert vm.state.load_error is None


# --- add_to_watchlist ---


class TestAddToWatchlist:
    @pytest.mark.asyncio
    async def test_add_to_watchlist_calls_cache_and_refreshes(self, vm, mock_cache):
        mock_cache.get_watchlist.return_value = _make_watchlist_df()
        await vm.add_to_watchlist("000001.SZ", "平安银行", note="备注")
        mock_cache.add_to_watchlist.assert_awaited_once_with("000001.SZ", "平安银行", "备注")
        # add 后应刷新 watchlist
        mock_cache.get_watchlist.assert_awaited()

    @pytest.mark.asyncio
    async def test_add_to_watchlist_without_note(self, vm, mock_cache):
        await vm.add_to_watchlist("600000.SH", "浦发银行")
        mock_cache.add_to_watchlist.assert_awaited_once_with("600000.SH", "浦发银行", None)

    @pytest.mark.asyncio
    async def test_add_to_watchlist_propagates_cancelled_error(self, vm, mock_cache):
        import asyncio

        mock_cache.add_to_watchlist.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion CancelledError 传播契约：raises 即验证，VM 不得吞没取消信号
            await vm.add_to_watchlist("000001.SZ", "平安银行")


class TestAddToWatchlistChecked:
    """R2-I13 / R21: 写路径按原备注 CAS，并发变化返回 conflict 且不刷新。"""

    @pytest.mark.asyncio
    async def test_checked_add_passes_expected_note_and_refreshes(self, vm, mock_cache):
        mock_cache.get_watchlist.return_value = _make_watchlist_df()
        result = await vm.add_to_watchlist_checked("000001.SZ", "平安银行", "新备注", expected_note="旧备注")
        assert result.status == "applied"
        mock_cache.add_to_watchlist_checked.assert_awaited_once_with(
            "000001.SZ", "平安银行", "新备注", expected_note="旧备注"
        )
        mock_cache.get_watchlist.assert_awaited()

    @pytest.mark.asyncio
    async def test_checked_add_conflict_does_not_refresh_or_claim_success(self, vm, mock_cache):
        from data.persistence.daos.watchlist_dao import WatchlistNoteConflictError

        mock_cache.add_to_watchlist_checked.side_effect = WatchlistNoteConflictError("000001.SZ")
        result = await vm.add_to_watchlist_checked("000001.SZ", "平安银行", "新备注", expected_note="旧备注")
        assert result.status == "conflict"
        assert result.message is not None and result.message.key == "watchlist_note_conflict"
        mock_cache.get_watchlist.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_checked_add_write_failure_returns_failed_without_refresh(self, vm, mock_cache):
        """起点写入失败（DAO 整体回滚后抛错）→ VM 返回 failed 且不刷新（D5-04：不伪装成功）。"""
        mock_cache.add_to_watchlist_checked.side_effect = RuntimeError("pin boom")
        result = await vm.add_to_watchlist_checked("000001.SZ", "平安银行", "新备注", expected_note="旧备注")
        assert result.status == "failed"
        assert isinstance(result.message, Message)
        mock_cache.get_watchlist.assert_not_awaited()
        assert vm.state.load_error is None

    @pytest.mark.asyncio
    async def test_checked_add_propagates_cancelled_error(self, vm, mock_cache):
        mock_cache.add_to_watchlist_checked.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion CancelledError 传播契约：raises 即验证
            await vm.add_to_watchlist_checked("000001.SZ", "平安银行", "备注", expected_note="")


# --- remove_from_watchlist ---


class TestRemoveFromWatchlist:
    @pytest.mark.asyncio
    async def test_remove_calls_cache_and_refreshes(self, vm, mock_cache):
        mock_cache.get_watchlist.return_value = pd.DataFrame()
        await vm.remove_from_watchlist("000001.SZ")
        mock_cache.remove_from_watchlist.assert_awaited_once_with("000001.SZ")
        mock_cache.get_watchlist.assert_awaited()

    @pytest.mark.asyncio
    async def test_remove_propagates_cancelled_error(self, vm, mock_cache):
        import asyncio

        mock_cache.remove_from_watchlist.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion CancelledError 传播契约：raises 即验证，VM 不得吞没取消信号
            await vm.remove_from_watchlist("000001.SZ")


# --- is_in_watchlist ---


class TestIsInWatchlist:
    @pytest.mark.asyncio
    async def test_is_in_watchlist_returns_bool(self, vm, mock_cache):
        mock_cache.is_in_watchlist.return_value = True
        result = await vm.is_in_watchlist("000001.SZ")
        assert result is True
        mock_cache.is_in_watchlist.assert_awaited_once_with("000001.SZ")

    @pytest.mark.asyncio
    async def test_is_in_watchlist_false(self, vm, mock_cache):
        mock_cache.is_in_watchlist.return_value = False
        result = await vm.is_in_watchlist("999999.SZ")
        assert result is False


# --- WatchlistRow ---


class TestWatchlistRow:
    def test_row_is_frozen(self):
        row = WatchlistRow(ts_code="000001.SZ", stock_name="平安银行", added_at="2026-07-29", note="")
        with pytest.raises(FrozenInstanceError):  # noqa: weak-assertion frozen 契约：赋值即抛错，仅验证不可变性
            row.ts_code = "999999.SZ"  # type: ignore[misc]


# --- _df_to_watchlist_rows (纯函数, 含 None 边界) ---


class TestDfToWatchlistRows:
    """_df_to_watchlist_rows 纯函数测试（含 None / empty / 缺列 边界）。"""

    def test_none_df_returns_empty_tuple(self):
        assert _df_to_watchlist_rows(None) == ()

    def test_empty_df_returns_empty_tuple(self):
        assert _df_to_watchlist_rows(pd.DataFrame()) == ()

    def test_normal_df_returns_rows(self):
        df = _make_watchlist_df()
        rows = _df_to_watchlist_rows(df)
        assert len(rows) == 2
        assert rows[0].ts_code == "000001.SZ"
        assert rows[0].stock_name == "平安银行"
        assert rows[0].note == "测试备注"
        # note=None → "" (L136 三元保护)
        assert rows[1].note == ""

    def test_missing_columns_returns_defaults(self):
        df = pd.DataFrame([{"ts_code": "000001.SZ"}])  # 缺 stock_name/added_at/note
        rows = _df_to_watchlist_rows(df)
        assert len(rows) == 1
        assert rows[0].ts_code == "000001.SZ"
        assert rows[0].stock_name == ""
        assert rows[0].added_at == ""
        assert rows[0].note == ""


# --- search_stocks (issue #433 添加关注搜索) ---


def _make_stock_search_df() -> pd.DataFrame:
    """构造含 2 行 stock_basic 搜索结果 DataFrame。"""
    return pd.DataFrame(
        {
            "ts_code": ["000001.SZ", "600000.SH"],
            "name": ["平安银行", "浦发银行"],
        }
    )


class TestSearchStocks:
    @pytest.mark.asyncio
    async def test_search_stocks_calls_cache_and_updates_state(self, vm, mock_cache):
        mock_cache.search_stocks.return_value = _make_stock_search_df()
        await vm.search_stocks("平安")
        mock_cache.search_stocks.assert_awaited_once_with("平安")
        assert len(vm.state.search_results) == 2
        assert vm.state.search_results[0].ts_code == "000001.SZ"
        assert vm.state.search_results[0].name == "平安银行"
        assert vm.state.search_keyword == "平安"
        assert vm.state.is_searching is False
        assert vm.state.search_error is None

    @pytest.mark.asyncio
    async def test_search_stocks_strips_keyword(self, vm, mock_cache):
        await vm.search_stocks("  平安  ")
        mock_cache.search_stocks.assert_awaited_once_with("平安")

    @pytest.mark.asyncio
    async def test_search_stocks_empty_keyword_skips_query(self, vm, mock_cache):
        """空/全空白关键词不发起查询，仅清空结果。"""
        await vm.search_stocks("   ")
        mock_cache.search_stocks.assert_not_awaited()
        assert vm.state.search_results == ()
        assert vm.state.search_keyword == ""
        assert vm.state.is_searching is False

    @pytest.mark.asyncio
    async def test_search_stocks_propagates_cancelled_error(self, vm, mock_cache):
        import asyncio

        mock_cache.search_stocks.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion CancelledError 传播契约：raises 即验证，VM 不得吞没取消信号
            await vm.search_stocks("平安")
        assert vm.state.is_searching is False

    @pytest.mark.asyncio
    async def test_search_stocks_sets_search_error_on_exception(self, vm, mock_cache):
        """搜索失败写入 search_error，不影响列表 load_error（独立错误通道）。"""
        mock_cache.search_stocks.side_effect = RuntimeError("db error")
        await vm.search_stocks("平安")
        assert vm.state.search_error is not None
        assert isinstance(vm.state.search_error, Message)
        assert vm.state.is_searching is False
        assert vm.state.load_error is None

    @pytest.mark.asyncio
    async def test_search_stocks_sets_search_error_on_database_query_error(self, vm, mock_cache):
        """UIR-F06-002: DAO 抛 DatabaseQueryError 时走既有 search_error 通道。

        与「真实无匹配结果」（空 DataFrame → 空候选、无错误）必须可区分：
        查询故障不得被呈现为「无结果」。
        """
        from data.persistence.daos.base_dao import DatabaseQueryError

        mock_cache.search_stocks.side_effect = DatabaseQueryError("Database read failed: db down")
        await vm.search_stocks("平安")
        assert vm.state.search_error is not None
        assert isinstance(vm.state.search_error, Message)
        assert vm.state.search_results == ()
        assert vm.state.is_searching is False
        assert vm.state.load_error is None


# --- clear_search ---


class TestClearSearch:
    @pytest.mark.asyncio
    async def test_clear_search_resets_search_state(self, vm, mock_cache):
        mock_cache.search_stocks.return_value = _make_stock_search_df()
        await vm.search_stocks("平安")
        assert vm.state.search_results  # 先确认有搜索结果
        await vm.clear_search()
        assert vm.state.search_results == ()
        assert vm.state.search_keyword == ""
        assert vm.state.is_searching is False
        assert vm.state.search_error is None


# --- StockSearchRow ---


class TestStockSearchRow:
    def test_row_is_frozen(self):
        row = StockSearchRow(ts_code="000001.SZ", name="平安银行")
        with pytest.raises(FrozenInstanceError):  # noqa: weak-assertion frozen 契约：赋值即抛错，仅验证不可变性
            row.ts_code = "999999.SZ"  # type: ignore[misc]


# --- _df_to_stock_search_rows (纯函数) ---


class TestDfToStockSearchRows:
    """_df_to_stock_search_rows 纯函数测试（含 None / empty / 缺列 边界）。"""

    def test_none_df_returns_empty_tuple(self):
        assert _df_to_stock_search_rows(None) == ()

    def test_empty_df_returns_empty_tuple(self):
        assert _df_to_stock_search_rows(pd.DataFrame()) == ()

    def test_normal_df_returns_rows(self):
        rows = _df_to_stock_search_rows(_make_stock_search_df())
        assert len(rows) == 2
        assert rows[0].ts_code == "000001.SZ"
        assert rows[0].name == "平安银行"

    def test_missing_columns_returns_defaults(self):
        df = pd.DataFrame([{"ts_code": "000001.SZ"}])  # 缺 name
        rows = _df_to_stock_search_rows(df)
        assert len(rows) == 1
        assert rows[0].ts_code == "000001.SZ"
        assert rows[0].name == ""


# --- _merge_quotes (UX-09 MAJOR-04 纯函数) ---


class TestMergeQuotes:
    """_merge_quotes 把行情快照合并进关注行，缺失保持 None（R21）。"""

    def test_merge_sets_quote_fields(self):
        rows = (WatchlistRow(ts_code="000001.SZ", stock_name="平安银行"),)
        quotes = {"000001.SZ": StockQuote(latest_close=12.34, pct_chg=1.5, ai_score=85.0)}
        merged = _merge_quotes(rows, quotes)
        assert merged[0].latest_close == 12.34
        assert merged[0].pct_chg == 1.5
        assert merged[0].ai_score == 85.0

    def test_merge_missing_quote_keeps_none(self):
        rows = (WatchlistRow(ts_code="999999.SZ", stock_name="无行情"),)
        merged = _merge_quotes(rows, {})
        assert merged[0].latest_close is None
        assert merged[0].pct_chg is None
        assert merged[0].ai_score is None

    def test_merge_partial_quote_keeps_missing_none(self):
        """有行情价但无 AI 评分时，ai_score 仍为 None（不得填 0）。"""
        rows = (WatchlistRow(ts_code="000001.SZ", stock_name="平安银行"),)
        quotes = {"000001.SZ": StockQuote(latest_close=12.34, pct_chg=-0.8, ai_score=None)}
        merged = _merge_quotes(rows, quotes)
        assert merged[0].latest_close == 12.34
        assert merged[0].pct_chg == -0.8
        assert merged[0].ai_score is None

    def test_merge_preserves_row_order_and_other_fields(self):
        rows = (
            WatchlistRow(ts_code="000001.SZ", stock_name="平安银行", added_at="2026-07-29", note="A"),
            WatchlistRow(ts_code="600000.SH", stock_name="浦发银行", added_at="2026-07-28", note="B"),
        )
        merged = _merge_quotes(rows, {"600000.SH": StockQuote(latest_close=9.9)})
        assert [r.ts_code for r in merged] == ["000001.SZ", "600000.SH"]
        assert merged[0].note == "A"
        assert merged[1].note == "B"
        assert merged[1].latest_close == 9.9

    def test_merge_empty_rows_returns_empty(self):
        assert _merge_quotes((), {"000001.SZ": StockQuote(latest_close=1.0)}) == ()


# --- load_watchlist 行情合并（UX-09 MAJOR-04） ---


class TestLoadWatchlistQuotes:
    @pytest.mark.asyncio
    async def test_load_watchlist_merges_quotes(self, vm, mock_cache):
        mock_cache.get_watchlist.return_value = _make_watchlist_df()
        mock_cache.get_latest_quotes_bulk.return_value = pd.DataFrame(
            [{"ts_code": "000001.SZ", "close": 12.34, "pct_chg": 1.5}]
        )
        mock_cache.get_latest_ai_reviews_bulk.return_value = pd.DataFrame([{"ts_code": "000001.SZ", "ai_score": 85}])
        await vm.load_watchlist()
        row0 = vm.state.watchlist_rows[0]
        assert row0.latest_close == 12.34
        assert row0.pct_chg == 1.5
        assert row0.ai_score == 85.0
        # 第二行无行情 → 全部 None（R21，不得填 0）
        row1 = vm.state.watchlist_rows[1]
        assert row1.latest_close is None
        assert row1.pct_chg is None
        assert row1.ai_score is None
        mock_cache.get_latest_quotes_bulk.assert_awaited_once_with(["000001.SZ", "600000.SH"])

    @pytest.mark.asyncio
    async def test_load_watchlist_quote_failure_degrades_not_breaks(self, vm, mock_cache):
        """行情查询失败 → 列表仍加载，行情列降级为 None（显示「—」）。"""
        mock_cache.get_watchlist.return_value = _make_watchlist_df()
        mock_cache.get_latest_quotes_bulk.side_effect = RuntimeError("db error")
        await vm.load_watchlist()
        assert len(vm.state.watchlist_rows) == 2
        assert vm.state.watchlist_rows[0].latest_close is None
        assert vm.state.load_error is None
        assert vm.state.is_loading is False


# --- open_stock_detail / close_stock_detail (UX-09 MAJOR-04) ---


def _make_detail_df() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "ts_code": "000001.SZ",
                "close": 12.34,
                "pct_chg": 1.5,
                "pe_ttm": 8.1,
                "roe": 10.2,
                "name": "平安银行",
                "industry": "银行",
                "ai_score": 85,
            }
        ]
    )


class TestOpenStockDetail:
    @pytest.mark.asyncio
    async def test_open_stock_detail_sets_detail_state(self, vm, mock_cache):
        mock_cache.get_latest_quotes_bulk.return_value = _make_detail_df()
        mock_cache.get_stock_basic_bulk.return_value = _make_detail_df()
        result = await vm.open_stock_detail("000001.SZ")
        assert result == "opened"
        assert vm.state.detail_stock_data is not None
        assert vm.state.detail_stock_data["ts_code"] == "000001.SZ"
        assert vm.state.detail_stock_data["name"] == "平安银行"

    @pytest.mark.asyncio
    async def test_open_stock_detail_falls_back_name_when_only_quotes_hit(self, vm, mock_cache):
        """部分源命中（仅行情、无 basic）仍可打开，name 回退 ts_code（服务层兜底）。"""
        mock_cache.get_latest_quotes_bulk.return_value = pd.DataFrame([{"ts_code": "600519.SH", "close": 1700.0}])
        result = await vm.open_stock_detail("600519.SH")
        assert result == "opened"
        assert vm.state.detail_stock_data is not None
        assert vm.state.detail_stock_data["ts_code"] == "600519.SH"
        assert vm.state.detail_stock_data["name"] == "600519.SH"

    @pytest.mark.asyncio
    async def test_open_stock_detail_missing_stock_returns_failed(self, vm, mock_cache):
        """D5-06: 五个源均无该标的记录 → failed（空壳成功不得伪装成打开成功）。"""
        result = await vm.open_stock_detail("600519.SH")
        assert result == "failed"
        assert vm.state.detail_stock_data is None

    @pytest.mark.asyncio
    async def test_open_stock_detail_empty_code_returns_failed(self, vm, mock_cache):
        assert await vm.open_stock_detail("") == "failed"
        assert await vm.open_stock_detail("   ") == "failed"
        assert vm.state.detail_stock_data is None

    @pytest.mark.asyncio
    async def test_open_stock_detail_service_failure_returns_failed(self, vm, mock_cache):
        mock_cache.get_latest_quotes_bulk.side_effect = RuntimeError("db error")
        result = await vm.open_stock_detail("000001.SZ")
        assert result == "failed"
        assert vm.state.detail_stock_data is None
        # 不得污染列表错误通道
        assert vm.state.load_error is None

    @pytest.mark.asyncio
    async def test_open_stock_detail_propagates_cancelled_error(self, vm, mock_cache):
        import asyncio

        mock_cache.get_latest_quotes_bulk.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion CancelledError 传播契约：raises 即验证，VM 不得吞没取消信号
            await vm.open_stock_detail("000001.SZ")


class TestCloseStockDetail:
    def test_close_clears_detail_state(self, mock_cache):
        vm = WatchlistViewModel(cache=mock_cache)
        assert vm.state.detail_stock_data is None
        vm._set_state(detail_stock_data={"ts_code": "000001.SZ"})
        vm.close_stock_detail()
        assert vm.state.detail_stock_data is None

    def test_default_detail_state_is_none(self, vm):
        assert vm.state.detail_stock_data is None


# --- UIR-F10-002: open_stock_detail 请求代次隔离（乱序响应/关闭回填不得改写详情） ---


class TestOpenStockDetailGenerationIsolation:
    """UIR-F10-002：仅最新且未关闭的详情请求可写 detail_stock_data（打开弹窗）。"""

    @pytest.mark.asyncio
    async def test_stale_success_does_not_override_newer(self, vm, mock_cache):
        """Given A 闩锁、B 立即成功；When 先开 B 再放 A；Then state 代码仍 B。"""
        started_a = asyncio.Event()
        gate_a = asyncio.Event()

        async def _load(code: str, fallback_name: str = "") -> dict:
            if code == "A":
                started_a.set()
                await gate_a.wait()
                return {"ts_code": "A", "name": "股票A"}
            return {"ts_code": "B", "name": "股票B"}

        vm.detail_service.load_stock_detail = AsyncMock(side_effect=_load)

        task_a = asyncio.create_task(vm.open_stock_detail("A"))
        await started_a.wait()
        assert await vm.open_stock_detail("B") == "opened"
        assert vm.state.detail_stock_data is not None
        assert vm.state.detail_stock_data["ts_code"] == "B"

        gate_a.set()
        assert await task_a == "superseded"  # 迟到 A 被取代，不得覆盖 B
        assert vm.state.detail_stock_data is not None
        assert vm.state.detail_stock_data["ts_code"] == "B"

    @pytest.mark.asyncio
    async def test_close_discards_stale_success(self, vm, mock_cache):
        """Given 关闭 B（在途 A）后放 A；Then state 仍 None（不重开弹窗）。"""
        started_a = asyncio.Event()
        gate_a = asyncio.Event()

        async def _load(code: str, fallback_name: str = "") -> dict:
            started_a.set()
            await gate_a.wait()
            return {"ts_code": code, "name": "X"}

        vm.detail_service.load_stock_detail = AsyncMock(side_effect=_load)

        task_a = asyncio.create_task(vm.open_stock_detail("A"))
        await started_a.wait()
        vm.close_stock_detail()
        gate_a.set()
        assert await task_a == "superseded"
        assert vm.state.detail_stock_data is None

    @pytest.mark.asyncio
    async def test_stale_failure_returns_superseded_and_keeps_newer(self, vm, mock_cache):
        """Given 旧 A 错误；Then 返回 superseded（不触发当前失败提示），state 仍 B。"""
        started_a = asyncio.Event()
        gate_a = asyncio.Event()

        async def _load(code: str, fallback_name: str = "") -> dict:
            if code == "A":
                started_a.set()
                await gate_a.wait()
                raise RuntimeError("stale db error at /home/user/secret")
            return {"ts_code": "B", "name": "股票B"}

        vm.detail_service.load_stock_detail = AsyncMock(side_effect=_load)

        task_a = asyncio.create_task(vm.open_stock_detail("A"))
        await started_a.wait()
        assert await vm.open_stock_detail("B") == "opened"
        gate_a.set()
        assert await task_a == "superseded"
        assert vm.state.detail_stock_data is not None
        assert vm.state.detail_stock_data["ts_code"] == "B"

    @pytest.mark.asyncio
    async def test_current_failure_returns_failed(self, vm, mock_cache):
        """当前代次请求取数失败 → failed（调用方提示失败），不写 state。"""
        vm.detail_service.load_stock_detail = AsyncMock(side_effect=RuntimeError("db error"))
        assert await vm.open_stock_detail("000001.SZ") == "failed"
        assert vm.state.detail_stock_data is None

    @pytest.mark.asyncio
    async def test_same_code_newer_request_supersedes_earlier(self, vm, mock_cache):
        """A/B 同码：后发请求为当前代次，先发迟到请求被取代（不覆盖新结果）。"""
        started_first = asyncio.Event()
        gate_first = asyncio.Event()
        calls = 0

        async def _load(code: str, fallback_name: str = "") -> dict:
            nonlocal calls
            calls += 1
            if calls == 1:
                started_first.set()
                await gate_first.wait()
            return {"ts_code": code, "name": "股票"}

        vm.detail_service.load_stock_detail = AsyncMock(side_effect=_load)

        first = asyncio.create_task(vm.open_stock_detail("000001.SZ"))
        await started_first.wait()
        assert await vm.open_stock_detail("000001.SZ") == "opened"
        gate_first.set()
        assert await first == "superseded"
        assert vm.state.detail_stock_data is not None
        assert vm.state.detail_stock_data["ts_code"] == "000001.SZ"

    @pytest.mark.asyncio
    async def test_dispose_invalidates_in_flight_detail(self, vm, mock_cache):
        """dispose 推进详情代次：在途响应不再提交/重开弹窗。"""
        started_a = asyncio.Event()
        gate_a = asyncio.Event()

        async def _load(code: str, fallback_name: str = "") -> dict:
            started_a.set()
            await gate_a.wait()
            return {"ts_code": code, "name": "X"}

        vm.detail_service.load_stock_detail = AsyncMock(side_effect=_load)

        task_a = asyncio.create_task(vm.open_stock_detail("A"))
        await started_a.wait()
        vm.dispose()
        gate_a.set()
        assert await task_a == "superseded"
        assert vm.state.detail_stock_data is None

    @pytest.mark.asyncio
    async def test_reopen_after_close_works(self, vm, mock_cache):
        """关闭后再重新打开：新请求为当前代次，正常写入（不被关闭代次永久阻断）。"""
        vm.detail_service.load_stock_detail = AsyncMock(return_value={"ts_code": "000001.SZ", "name": "平安银行"})
        assert await vm.open_stock_detail("000001.SZ") == "opened"
        vm.close_stock_detail()
        assert vm.state.detail_stock_data is None
        assert await vm.open_stock_detail("000001.SZ") == "opened"
        assert vm.state.detail_stock_data is not None
        assert vm.state.detail_stock_data["ts_code"] == "000001.SZ"


# --- F01: load_watchlist 返回值语义（成功/空表=True，异常=False） ---


class TestLoadWatchlistReturnValue:
    @pytest.mark.asyncio
    async def test_success_returns_true(self, vm, mock_cache):
        mock_cache.get_watchlist.return_value = _make_watchlist_df()
        assert await vm.load_watchlist() is True

    @pytest.mark.asyncio
    async def test_empty_table_returns_true(self, vm, mock_cache):
        """成功加载空表也算成功（True），不得与失败混淆（R21）。"""
        mock_cache.get_watchlist.return_value = pd.DataFrame()
        assert await vm.load_watchlist() is True

    @pytest.mark.asyncio
    async def test_exception_returns_false(self, vm, mock_cache):
        mock_cache.get_watchlist.side_effect = RuntimeError("db error")
        assert await vm.load_watchlist() is False


# --- F01: add_to_watchlist 结果契约（写失败不刷新、不伪装成功） ---


class TestAddMutationResult:
    @pytest.mark.asyncio
    async def test_success_returns_applied(self, vm, mock_cache):
        result = await vm.add_to_watchlist("000001.SZ", "平安银行")
        assert result == WatchlistMutationResult("applied")
        mock_cache.get_watchlist.assert_awaited()

    @pytest.mark.asyncio
    async def test_write_failure_returns_failed_without_refresh(self, vm, mock_cache):
        mock_cache.add_to_watchlist.side_effect = RuntimeError("db error at /home/user/secret")
        result = await vm.add_to_watchlist("000001.SZ", "平安银行")
        assert result.status == "failed"
        assert isinstance(result.message, Message)
        # 写失败不得刷新列表（避免把未落库的空列表当成成功）
        mock_cache.get_watchlist.assert_not_awaited()
        # 不得污染列表 error 通道（否则空列表会被 ErrorState 整体替换）
        assert vm.state.load_error is None
        assert vm.state.is_loading is False
        # message 仅含 i18n key / 安全参数，不含原始 DB 异常串（R9）
        assert "secret" not in str(result.message.params)

    @pytest.mark.asyncio
    async def test_refresh_failure_returns_applied_refresh_failed(self, vm, mock_cache):
        """写入成功但刷新失败 → applied_refresh_failed（数据已落库，需提示手动刷新）。"""
        mock_cache.get_watchlist.side_effect = RuntimeError("db error")
        result = await vm.add_to_watchlist("000001.SZ", "平安银行")
        assert result.status == "applied_refresh_failed"
        assert result.message is None


# --- F01: remove_from_watchlist 结果契约 ---


class TestRemoveMutationResult:
    @pytest.mark.asyncio
    async def test_success_returns_applied(self, vm, mock_cache):
        result = await vm.remove_from_watchlist("000001.SZ")
        assert result == WatchlistMutationResult("applied")
        mock_cache.get_watchlist.assert_awaited()

    @pytest.mark.asyncio
    async def test_write_failure_returns_failed_without_refresh(self, vm, mock_cache):
        mock_cache.remove_from_watchlist.side_effect = RuntimeError("db error")
        result = await vm.remove_from_watchlist("000001.SZ")
        assert result.status == "failed"
        assert isinstance(result.message, Message)
        mock_cache.get_watchlist.assert_not_awaited()
        assert vm.state.load_error is None

    @pytest.mark.asyncio
    async def test_refresh_failure_returns_applied_refresh_failed(self, vm, mock_cache):
        mock_cache.get_watchlist.side_effect = RuntimeError("db error")
        result = await vm.remove_from_watchlist("000001.SZ")
        assert result.status == "applied_refresh_failed"
        assert result.message is None


# --- F03: search_stocks 请求代次隔离（乱序响应/关闭回填不得覆盖新结果） ---


class TestSearchGenerationIsolation:
    @pytest.mark.asyncio
    async def test_new_search_clears_previous_results_and_sets_loading(self, vm, mock_cache):
        mock_cache.search_stocks.return_value = _make_stock_search_df()
        await vm.search_stocks("旧")
        assert vm.state.search_results

        started = asyncio.Event()
        gate = asyncio.Event()

        async def _slow(keyword: str) -> pd.DataFrame:
            started.set()
            await gate.wait()
            return _make_stock_search_df()

        mock_cache.search_stocks.side_effect = _slow
        task = asyncio.create_task(vm.search_stocks("新"))
        await started.wait()
        # 新请求发起时立即清空旧候选并置 loading（不等待旧响应）
        assert vm.state.search_results == ()
        assert vm.state.search_keyword == "新"
        assert vm.state.is_searching is True
        gate.set()
        await task

    @pytest.mark.asyncio
    async def test_duplicate_in_flight_keyword_is_ignored(self, vm, mock_cache):
        started = asyncio.Event()
        gate = asyncio.Event()

        async def _slow(keyword: str) -> pd.DataFrame:
            started.set()
            await gate.wait()
            return _make_stock_search_df()

        mock_cache.search_stocks.side_effect = _slow
        task = asyncio.create_task(vm.search_stocks("平安"))
        await started.wait()
        # 同一 keyword 且仍在查询中 → 忽略重复请求，不再发起查询
        await vm.search_stocks("平安")
        assert mock_cache.search_stocks.await_count == 1
        gate.set()
        await task

    @pytest.mark.asyncio
    async def test_stale_response_does_not_overwrite_newer(self, vm, mock_cache):
        df_a = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["旧结果"]})
        df_b = pd.DataFrame({"ts_code": ["600000.SH"], "name": ["新结果"]})
        started_a = asyncio.Event()
        gate_a = asyncio.Event()

        async def _search(keyword: str) -> pd.DataFrame:
            if keyword == "A":
                started_a.set()
                await gate_a.wait()
                return df_a
            return df_b

        mock_cache.search_stocks.side_effect = _search
        task_a = asyncio.create_task(vm.search_stocks("A"))
        await started_a.wait()
        task_b = asyncio.create_task(vm.search_stocks("B"))
        await task_b
        assert vm.state.search_keyword == "B"
        assert vm.state.search_results[0].name == "新结果"
        # 释放旧请求，其迟到响应不得覆盖新结果
        gate_a.set()
        await task_a
        assert vm.state.search_keyword == "B"
        assert vm.state.search_results[0].name == "新结果"
        assert vm.state.is_searching is False

    @pytest.mark.asyncio
    async def test_stale_failure_does_not_overwrite_newer_error_channel(self, vm, mock_cache):
        started_a = asyncio.Event()
        gate_a = asyncio.Event()
        df_b = pd.DataFrame({"ts_code": ["600000.SH"], "name": ["新结果"]})

        async def _search(keyword: str) -> pd.DataFrame:
            if keyword == "A":
                started_a.set()
                await gate_a.wait()
                raise RuntimeError("stale failure")
            return df_b

        mock_cache.search_stocks.side_effect = _search
        task_a = asyncio.create_task(vm.search_stocks("A"))
        await started_a.wait()
        task_b = asyncio.create_task(vm.search_stocks("B"))
        await task_b
        gate_a.set()
        await task_a
        # 旧请求失败不得写入新请求的 error 通道 / loading
        assert vm.state.search_error is None
        assert vm.state.is_searching is False
        assert vm.state.search_results[0].name == "新结果"

    @pytest.mark.asyncio
    async def test_stale_cancel_does_not_clear_newer_loading(self, vm, mock_cache):
        started_a = asyncio.Event()
        gate_a = asyncio.Event()
        started_b = asyncio.Event()
        gate_b = asyncio.Event()

        async def _search(keyword: str) -> pd.DataFrame:
            if keyword == "A":
                started_a.set()
                await gate_a.wait()
                return pd.DataFrame()
            started_b.set()
            await gate_b.wait()
            return pd.DataFrame()

        mock_cache.search_stocks.side_effect = _search
        task_a = asyncio.create_task(vm.search_stocks("A"))
        await started_a.wait()
        task_b = asyncio.create_task(vm.search_stocks("B"))
        await started_b.wait()
        assert vm.state.is_searching is True
        task_a.cancel()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion CancelledError 传播契约：raises 即验证，VM 不得吞没取消信号
            await task_a
        # A 取消不得清除 B 的 loading
        assert vm.state.is_searching is True
        gate_b.set()
        await task_b

    @pytest.mark.asyncio
    async def test_clear_search_invalidates_in_flight(self, vm, mock_cache):
        started_a = asyncio.Event()
        gate_a = asyncio.Event()

        async def _search(keyword: str) -> pd.DataFrame:
            started_a.set()
            await gate_a.wait()
            return _make_stock_search_df()

        mock_cache.search_stocks.side_effect = _search
        task_a = asyncio.create_task(vm.search_stocks("A"))
        await started_a.wait()
        await vm.clear_search()
        gate_a.set()
        await task_a
        # 关闭对话框（clear_search）后，在途响应被代次隔离丢弃
        assert vm.state.search_results == ()
        assert vm.state.search_keyword == ""
        assert vm.state.is_searching is False

    @pytest.mark.asyncio
    async def test_dispose_invalidates_in_flight(self, vm, mock_cache):
        started_a = asyncio.Event()
        gate_a = asyncio.Event()

        async def _search(keyword: str) -> pd.DataFrame:
            started_a.set()
            await gate_a.wait()
            return _make_stock_search_df()

        mock_cache.search_stocks.side_effect = _search
        task_a = asyncio.create_task(vm.search_stocks("A"))
        await started_a.wait()
        vm.dispose()
        gate_a.set()
        await task_a
        # dispose 后旧响应不得回填候选结果
        assert vm.state.search_results == ()


# --- UIR-F06-001: load_watchlist 请求代次隔离 ---


def _watchlist_df(codes: list[tuple[str, str]]) -> pd.DataFrame:
    """按 (ts_code, stock_name) 列表构造关注列表 DataFrame（空列表返回空表）。"""
    return pd.DataFrame(
        {
            "ts_code": [c[0] for c in codes],
            "stock_name": [c[1] for c in codes],
            "added_at": ["2026-07-29 10:00:00"] * len(codes),
            "note": [""] * len(codes),
        }
    )


class TestLoadGenerationIsolation:
    """UIR-F06-001：仅当前列表请求可提交 rows/error/loading。"""

    @pytest.mark.asyncio
    async def test_stale_load_does_not_override_mutation_refresh(self, vm, mock_cache):
        """a) 旧 load 被闩锁挂住 → 添加 B 完成新 load → 放行旧 load，rows 保持 [A, B]。"""
        rows_db: list[tuple[str, str]] = [("000001.SZ", "平安银行")]
        started = asyncio.Event()
        gate = asyncio.Event()
        calls = 0

        async def _get_watchlist() -> pd.DataFrame:
            nonlocal calls
            calls += 1
            if calls == 1:
                snapshot = list(rows_db)  # 旧请求读取时的快照（此时尚无 B）
                started.set()
                await gate.wait()
                return _watchlist_df(snapshot)
            return _watchlist_df(list(rows_db))

        async def _add(ts_code: str, stock_name: str, note: str | None = None) -> int:
            rows_db.append((ts_code, stock_name))
            return 1

        mock_cache.get_watchlist.side_effect = _get_watchlist
        mock_cache.add_to_watchlist.side_effect = _add

        stale_task = asyncio.create_task(vm.load_watchlist())
        await started.wait()
        result = await vm.add_to_watchlist("600000.SH", "浦发银行")
        assert result.status == "applied"
        assert [r.ts_code for r in vm.state.watchlist_rows] == ["000001.SZ", "600000.SH"]

        gate.set()
        assert await stale_task is False  # 旧代次被取代，未提交任何 state
        assert [r.ts_code for r in vm.state.watchlist_rows] == ["000001.SZ", "600000.SH"]
        assert vm.state.load_error is None
        assert vm.state.is_loading is False

    @pytest.mark.asyncio
    async def test_stale_failure_does_not_override_newer_success(self, vm, mock_cache):
        """b) 旧 load 失败晚到 → 不覆盖新 load 的成功结果与 error 通道。"""
        started = asyncio.Event()
        gate = asyncio.Event()
        calls = 0

        async def _get_watchlist() -> pd.DataFrame:
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await gate.wait()
                raise RuntimeError("stale db error at /home/user/secret")
            return _make_watchlist_df()

        mock_cache.get_watchlist.side_effect = _get_watchlist
        stale_task = asyncio.create_task(vm.load_watchlist())
        await started.wait()
        assert await vm.load_watchlist() is True
        assert len(vm.state.watchlist_rows) == 2

        gate.set()
        assert await stale_task is False
        assert vm.state.load_error is None
        assert vm.state.load_error_detail is None
        assert len(vm.state.watchlist_rows) == 2
        assert vm.state.is_loading is False

    @pytest.mark.asyncio
    async def test_stale_cancel_does_not_clear_newer_loading(self, vm, mock_cache):
        """c) 旧请求取消 → 不清除新请求 loading，且 CancelledError 继续传播（R2）。"""
        old_started = asyncio.Event()
        old_gate = asyncio.Event()
        new_started = asyncio.Event()
        new_gate = asyncio.Event()
        calls = 0

        async def _get_watchlist() -> pd.DataFrame:
            nonlocal calls
            calls += 1
            if calls == 1:
                old_started.set()
                await old_gate.wait()
                return pd.DataFrame()
            new_started.set()
            await new_gate.wait()
            return _make_watchlist_df()

        mock_cache.get_watchlist.side_effect = _get_watchlist
        stale_task = asyncio.create_task(vm.load_watchlist())
        await old_started.wait()
        newer_task = asyncio.create_task(vm.load_watchlist())
        await new_started.wait()
        assert vm.state.is_loading is True

        stale_task.cancel()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion CancelledError 传播契约：raises 即验证，VM 不得吞没取消信号
            await stale_task
        assert vm.state.is_loading is True  # 旧取消不得清除新请求的 loading

        new_gate.set()
        assert await newer_task is True
        assert vm.state.is_loading is False

    @pytest.mark.asyncio
    async def test_stale_snapshot_does_not_resurrect_removed_row(self, vm, mock_cache):
        """d) remove 完成新刷新后，旧快照不得复活已删除行。"""
        rows_db: list[tuple[str, str]] = [("000001.SZ", "平安银行"), ("600000.SH", "浦发银行")]
        started = asyncio.Event()
        gate = asyncio.Event()
        calls = 0

        async def _get_watchlist() -> pd.DataFrame:
            nonlocal calls
            calls += 1
            if calls == 1:
                snapshot = list(rows_db)
                started.set()
                await gate.wait()
                return _watchlist_df(snapshot)
            return _watchlist_df(list(rows_db))

        async def _remove(ts_code: str) -> int:
            rows_db[:] = [r for r in rows_db if r[0] != ts_code]
            return 1

        mock_cache.get_watchlist.side_effect = _get_watchlist
        mock_cache.remove_from_watchlist.side_effect = _remove

        stale_task = asyncio.create_task(vm.load_watchlist())
        await started.wait()
        result = await vm.remove_from_watchlist("000001.SZ")
        assert result.status == "applied"
        assert [r.ts_code for r in vm.state.watchlist_rows] == ["600000.SH"]

        gate.set()
        assert await stale_task is False
        assert [r.ts_code for r in vm.state.watchlist_rows] == ["600000.SH"]
        assert vm.state.load_error is None
        assert vm.state.is_loading is False

    @pytest.mark.asyncio
    async def test_dispose_invalidates_in_flight_load(self, vm, mock_cache):
        """e) dispose 后旧响应不得回填。"""
        mock_cache.get_watchlist.return_value = _watchlist_df([("000001.SZ", "平安银行")])
        assert await vm.load_watchlist() is True
        rows_before = vm.state.watchlist_rows

        started = asyncio.Event()
        gate = asyncio.Event()
        calls = 0

        async def _get_watchlist() -> pd.DataFrame:
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await gate.wait()
                return _watchlist_df([("600519.SH", "贵州茅台")])
            return _watchlist_df([("000001.SZ", "平安银行")])

        # 首次加载已用 return_value 完成；在途加载改用 side_effect 闩锁。
        mock_cache.get_watchlist.side_effect = _get_watchlist

        inflight = asyncio.create_task(vm.load_watchlist())
        await started.wait()
        vm.dispose()
        gate.set()
        assert await inflight is False  # dispose 推进代次，旧响应不再提交
        assert vm.state.watchlist_rows == rows_before


class TestLoadExistingNote:
    """R2-I13: 按 ts_code 读取已有备注（重复关注/改备注前的影响告知）。"""

    @pytest.mark.asyncio
    async def test_loads_existing_note(self, vm, mock_cache):
        mock_cache.get_watchlist_note.return_value = "旧备注"
        await vm.load_existing_note("000001.SZ")
        info = vm.state.existing_note
        assert info.status == "loaded"
        assert info.ts_code == "000001.SZ"
        assert info.note == "旧备注"
        mock_cache.get_watchlist_note.assert_awaited_once_with("000001.SZ")

    @pytest.mark.asyncio
    async def test_not_watched_yields_loaded_empty_note(self, vm, mock_cache):
        """未关注（None）→ loaded + 空备注（无旧内容可替换，无需二次确认）。"""
        mock_cache.get_watchlist_note.return_value = None
        await vm.load_existing_note("000001.SZ")
        assert vm.state.existing_note.status == "loaded"
        assert vm.state.existing_note.ts_code == "000001.SZ"
        assert vm.state.existing_note.note == ""

    @pytest.mark.asyncio
    async def test_blank_code_is_ignored(self, vm, mock_cache):
        await vm.load_existing_note("   ")
        mock_cache.get_watchlist_note.assert_not_awaited()
        assert vm.state.existing_note.status == "idle"

    @pytest.mark.asyncio
    async def test_read_failure_marks_failed_without_error_channel(self, vm, mock_cache):
        """读取失败 → failed；不得伪装成「无旧备注」（R21）。"""
        mock_cache.get_watchlist_note.side_effect = RuntimeError("db error")
        await vm.load_existing_note("000001.SZ")
        info = vm.state.existing_note
        assert info.status == "failed"
        assert info.ts_code == "000001.SZ"
        assert info.note == ""
        # 失败不得污染列表 error 通道（避免整页被 ErrorState 替换）
        assert vm.state.load_error is None

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates_and_clears_loading(self, vm, mock_cache):
        mock_cache.get_watchlist_note.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion CancelledError 传播契约：raises 即验证，VM 不得吞没取消信号
            await vm.load_existing_note("000001.SZ")
        assert vm.state.existing_note.status != "loading"

    @pytest.mark.asyncio
    async def test_stale_response_does_not_override_newer_stock(self, vm, mock_cache):
        """快速切换选中股票：旧股票的迟到响应不得覆盖新股票的备注。"""
        started_a = asyncio.Event()
        gate_a = asyncio.Event()

        async def _get_note(ts_code: str) -> str | None:
            if ts_code == "000001.SZ":
                started_a.set()
                await gate_a.wait()
                return "旧股备注"
            return "新股备注"

        mock_cache.get_watchlist_note.side_effect = _get_note
        task_a = asyncio.create_task(vm.load_existing_note("000001.SZ"))
        await started_a.wait()
        await vm.load_existing_note("600000.SH")
        assert vm.state.existing_note.ts_code == "600000.SH"
        gate_a.set()
        await task_a
        assert vm.state.existing_note.ts_code == "600000.SH"
        assert vm.state.existing_note.note == "新股备注"
        assert vm.state.existing_note.status == "loaded"

    @pytest.mark.asyncio
    async def test_clear_search_resets_existing_note(self, vm, mock_cache):
        mock_cache.get_watchlist_note.return_value = "旧备注"
        await vm.load_existing_note("000001.SZ")
        await vm.clear_search()
        assert vm.state.existing_note.status == "idle"
        assert vm.state.existing_note.ts_code == ""

    @pytest.mark.asyncio
    async def test_dispose_invalidates_in_flight_note(self, vm, mock_cache):
        started = asyncio.Event()
        gate = asyncio.Event()

        async def _get_note(ts_code: str) -> str | None:
            started.set()
            await gate.wait()
            return "旧备注"

        mock_cache.get_watchlist_note.side_effect = _get_note
        inflight = asyncio.create_task(vm.load_existing_note("000001.SZ"))
        await started.wait()
        vm.dispose()
        gate.set()
        await inflight
        # 迟到响应不得回填旧备注（dispose 后 state 已无消费方，只要求不写入内容）
        assert vm.state.existing_note.status != "loaded"
        assert vm.state.existing_note.note == ""

    @pytest.mark.asyncio
    async def test_clear_search_discards_in_flight_note(self, vm, mock_cache):
        """关闭对话框（clear_search）后在途读取不得回填旧备注。"""
        started = asyncio.Event()
        gate = asyncio.Event()

        async def _get_note(ts_code: str) -> str | None:
            started.set()
            await gate.wait()
            return "旧备注"

        mock_cache.get_watchlist_note.side_effect = _get_note
        inflight = asyncio.create_task(vm.load_existing_note("000001.SZ"))
        await started.wait()
        await vm.clear_search()
        gate.set()
        await inflight
        assert vm.state.existing_note.status == "idle"
        assert vm.state.existing_note.note == ""
