"""D3-10: ReviewManager 终态证据/批量写库辅助方法直接单测。

与 ``test_review_manager.py`` 的 autouse 桩互补：该模块默认把
``_latest_market_trade_date`` / ``_load_stock_lifecycle`` / ``_prefetch_suspend_flags``
替换为桩，以便既有数值/标签用例不受新增证据链影响；本文件不走这些桩，
直接覆盖真实实现（含异常降级与 R2/R5 传播语义），确保 diff-coverage 门禁
覆盖 D3-10 新增代码。
"""

import asyncio
import datetime

import pandas as pd
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from data.constants import (
    REVIEW_STATUS_DELISTED,
    REVIEW_STATUS_STALE_UNRESOLVED,
    REVIEW_STATUS_SUSPENDED_AT_T5,
)
from data.persistence.review_manager import ReviewManager
from data.persistence.daos.base_dao import EngineDisposedError


class _BeginCM:
    """模拟 ``engine.begin()`` 异步上下文管理器，可按需在进入时抛错。"""

    def __init__(self, fail: BaseException | None = None):
        self._fail = fail
        self.conn = AsyncMock()

    async def __aenter__(self):
        if self._fail is not None:
            raise self._fail
        return self.conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _make_rm(mock_cm):
    mock_cache = MagicMock()
    mock_cm.return_value = mock_cache

    def _guarded_begin(*args, **kwargs):
        """D02-03: 桥接 BaseDao._guarded_begin 到 engine 替身（MagicMock DAO 无真实守卫）。"""
        if mock_cache.engine is None:
            raise RuntimeError("[ScreenerDao] Engine not initialized. Call CacheManager.init_db() first.")
        return mock_cache.engine.begin(*args, **kwargs)

    mock_cache.screener_dao._guarded_begin = _guarded_begin
    rm = ReviewManager()
    rm.cache = mock_cache
    return rm, mock_cache


class TestLatestMarketTradeDate:
    """D3-10: 全市场最新行情日（超期阈值基准）。"""

    @pytest.mark.asyncio
    @patch("data.persistence.review_manager.TushareClient")
    @patch("data.persistence.review_manager.CacheManager")
    async def test_returns_normalized_date(self, mock_cm, mock_tc):
        rm, cache = _make_rm(mock_cm)
        cache.quote_dao.get_latest_trade_date = AsyncMock(return_value="20240614")
        assert await rm._latest_market_trade_date() == datetime.date(2024, 6, 14)

    @pytest.mark.asyncio
    @patch("data.persistence.review_manager.TushareClient")
    @patch("data.persistence.review_manager.CacheManager")
    async def test_returns_none_when_unavailable(self, mock_cm, mock_tc):
        rm, cache = _make_rm(mock_cm)
        cache.quote_dao.get_latest_trade_date = AsyncMock(return_value=None)
        assert await rm._latest_market_trade_date() is None


class TestLoadStockLifecycle:
    """D3-10: stock_basic 生命周期字段解析（未知不伪造，非法日期告警）。"""

    @pytest.mark.asyncio
    @patch("data.persistence.review_manager.TushareClient")
    @patch("data.persistence.review_manager.CacheManager")
    async def test_parses_valid_and_missing_delist_date(self, mock_cm, mock_tc):
        rm, cache = _make_rm(mock_cm)
        cache.stock_dao.get_stock_basic_bulk = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ"],
                    "list_status": ["L", "D"],
                    "delist_date": [None, datetime.date(2024, 6, 20)],
                }
            )
        )
        lifecycle = await rm._load_stock_lifecycle(["000001.SZ", "000002.SZ"])
        assert lifecycle == {
            "000001.SZ": ("L", None),
            "000002.SZ": ("D", datetime.date(2024, 6, 20)),
        }

    @pytest.mark.asyncio
    @patch("data.persistence.review_manager.TushareClient")
    @patch("data.persistence.review_manager.CacheManager")
    async def test_invalid_delist_date_treated_as_unknown(self, mock_cm, mock_tc, caplog):
        rm, cache = _make_rm(mock_cm)
        cache.stock_dao.get_stock_basic_bulk = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000003.SZ"],
                    "list_status": ["D"],
                    "delist_date": [object()],
                }
            )
        )
        with caplog.at_level("WARNING", logger="data.persistence.review_manager"):
            lifecycle = await rm._load_stock_lifecycle(["000003.SZ"])
        assert lifecycle == {"000003.SZ": ("D", None)}
        assert "Invalid delist_date" in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [None, pd.DataFrame(), pd.DataFrame({"name": ["x"]})],
        ids=["none", "empty", "missing-ts-code"],
    )
    @patch("data.persistence.review_manager.TushareClient")
    @patch("data.persistence.review_manager.CacheManager")
    async def test_unusable_payload_returns_empty_map(self, mock_cm, mock_tc, payload):
        rm, cache = _make_rm(mock_cm)
        cache.stock_dao.get_stock_basic_bulk = AsyncMock(return_value=payload)
        assert await rm._load_stock_lifecycle(["000001.SZ"]) == {}


class TestBatchMarkTerminal:
    """D3-10: 单事务批量转终态 + 逐条降级；R2/R5 传播不改写。"""

    _UPDATES = [
        {"record_id": 1, "review_status": REVIEW_STATUS_SUSPENDED_AT_T5},
        {"record_id": 2, "review_status": REVIEW_STATUS_DELISTED, "clear_numeric": True},
    ]

    @pytest.mark.asyncio
    @patch("data.persistence.review_manager.TushareClient")
    @patch("data.persistence.review_manager.CacheManager")
    async def test_engine_missing_raises(self, mock_cm, mock_tc):
        rm, cache = _make_rm(mock_cm)
        cache.engine = None
        with pytest.raises(RuntimeError, match="after per-record fallback"):
            await rm._batch_mark_terminal(self._UPDATES)

    @pytest.mark.asyncio
    @patch("data.persistence.review_manager.TushareClient")
    @patch("data.persistence.review_manager.CacheManager")
    async def test_single_transaction_marks_all(self, mock_cm, mock_tc):
        rm, cache = _make_rm(mock_cm)
        cm = _BeginCM()
        cache.engine.begin = MagicMock(return_value=cm)
        dao = cache.screener_dao
        dao.mark_review_terminal = AsyncMock()
        await rm._batch_mark_terminal(self._UPDATES)
        assert dao.mark_review_terminal.await_count == 2
        first = dao.mark_review_terminal.await_args_list[0]
        assert first.args[0] == 1
        assert first.args[1] == REVIEW_STATUS_SUSPENDED_AT_T5
        assert first.kwargs["conn"] is cm.conn
        assert first.kwargs["clear_numeric"] is False
        second = dao.mark_review_terminal.await_args_list[1]
        assert second.kwargs["clear_numeric"] is True

    @staticmethod
    def _begin_sequence(failures: dict[int, BaseException]):
        counter = {"n": 0}

        def _begin():
            counter["n"] += 1
            return _BeginCM(failures.get(counter["n"]))

        return _begin

    @pytest.mark.asyncio
    @patch("data.persistence.review_manager.TushareClient")
    @patch("data.persistence.review_manager.CacheManager")
    async def test_batch_failure_falls_back_per_record(self, mock_cm, mock_tc):
        rm, cache = _make_rm(mock_cm)
        # 第 1 次（批事务）失败，随后两条逐条事务成功。
        cache.engine.begin = MagicMock(side_effect=self._begin_sequence({1: RuntimeError("batch failed")}))
        dao = cache.screener_dao
        dao.mark_review_terminal = AsyncMock()
        await rm._batch_mark_terminal(self._UPDATES)
        assert dao.mark_review_terminal.await_count == 2

    @pytest.mark.asyncio
    @patch("data.persistence.review_manager.TushareClient")
    @patch("data.persistence.review_manager.CacheManager")
    async def test_partial_fallback_failure_raises_aggregate(self, mock_cm, mock_tc):
        rm, cache = _make_rm(mock_cm)
        # 批事务失败 + 第 2 条逐条也失败 → 聚合 RuntimeError。
        cache.engine.begin = MagicMock(
            side_effect=self._begin_sequence({1: RuntimeError("batch failed"), 2: RuntimeError("record failed")})
        )
        cache.screener_dao.mark_review_terminal = AsyncMock()
        with pytest.raises(RuntimeError, match="Terminal marking failed for 1 of 2"):
            await rm._batch_mark_terminal(self._UPDATES)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc",
        [EngineDisposedError("engine disposed"), asyncio.CancelledError()],
        ids=["engine-disposed", "cancelled"],
    )
    @patch("data.persistence.review_manager.TushareClient")
    @patch("data.persistence.review_manager.CacheManager")
    async def test_r2_r5_propagate_without_fallback(self, mock_cm, mock_tc, exc):
        rm, cache = _make_rm(mock_cm)
        cache.engine.begin = MagicMock(side_effect=self._begin_sequence({1: exc}))
        cache.screener_dao.mark_review_terminal = AsyncMock()
        with pytest.raises(type(exc)) as excinfo:  # noqa: weak-assertion 异常类型由 pytest.raises 精确断言，且下方额外断言未降级执行
            await rm._batch_mark_terminal(self._UPDATES)
        assert isinstance(excinfo.value, type(exc))
        cache.screener_dao.mark_review_terminal.assert_not_awaited()
