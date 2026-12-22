"""WatchlistDao 单元测试 (FR-UX-004, Task 4.2 / RV-05).

覆盖 add/remove/get/is_in 四个核心方法，验证：
- R4: asyncpg 原生查询用 $1 占位符（非 %s）
- R8: 批量写入用 _save_upsert
- R12/R13: 表与 DAO 已注册（由 pre-commit check_redlines.py 守护，本测试覆盖行为）
- RV-05: add 时固化观察起点（最近交易日 + 复权基准乘积 close × adj_factor），
  IS NULL 守卫只写一次；行情缺失保持 NULL（R21 不伪造）
- UIR-F09-005: 复权因子按乘子（乘积）口径，与 review_manager._qfq_return_pct 一致
"""
# pyright: reportArgumentType=false, reportAttributeAccessIssue=false

import datetime

import pandas as pd
import pytest
from unittest.mock import AsyncMock, MagicMock
from sqlalchemy.ext.asyncio import AsyncEngine

from data.persistence.daos.watchlist_dao import WatchlistDao
from data.persistence.review_manager import _qfq_return_pct

pytestmark = pytest.mark.unit


def _make_dao() -> WatchlistDao:
    """构造一个 mock engine 的 WatchlistDao，核心方法被 mock。"""
    dao = WatchlistDao(MagicMock(spec=AsyncEngine))
    dao._save_upsert = AsyncMock(return_value=1)
    dao._write_db = AsyncMock(return_value=1)
    dao._read_db_select = AsyncMock(return_value=pd.DataFrame())
    return dao


def _quote_df(trade_date: datetime.date, close: float | None, adj: float | None) -> pd.DataFrame:
    """构造 _latest_quote 查询的返回 df（单行最近行情）。"""
    return pd.DataFrame({"trade_date": [trade_date], "close": [close], "adj_factor": [adj]})


class TestAddToWatchlist:
    @pytest.mark.asyncio
    async def test_add_to_watchlist_builds_dataframe_and_upserts(self):
        """add_to_watchlist 构建 DataFrame 调用 _save_upsert，upsert by ts_code。"""
        dao = _make_dao()
        result = await dao.add_to_watchlist("000001.SZ", "平安银行", note="测试备注")
        assert result == 1
        dao._save_upsert.assert_awaited_once()
        call_args = dao._save_upsert.call_args
        # 第二个位置参数是表名
        assert call_args.args[1] == "watchlist"
        # 第一个参数是 df
        df_passed = call_args.args[0]
        assert "ts_code" in df_passed.columns
        assert "stock_name" in df_passed.columns
        assert "note" in df_passed.columns
        assert df_passed.iloc[0]["ts_code"] == "000001.SZ"
        assert df_passed.iloc[0]["stock_name"] == "平安银行"
        assert df_passed.iloc[0]["note"] == "测试备注"
        # pk_columns 必须包含 ts_code（upsert by ts_code）
        pk_columns = call_args.kwargs["pk_columns"]
        assert "ts_code" in pk_columns

    @pytest.mark.asyncio
    async def test_add_to_watchlist_without_note(self):
        """无 note 时 note 列为 None。"""
        dao = _make_dao()
        await dao.add_to_watchlist("600000.SH", "浦发银行")
        df_passed = dao._save_upsert.call_args.args[0]
        assert df_passed.iloc[0]["note"] is None


class TestAddToWatchlistObservationOrigin:
    """RV-05: add 时固化观察起点（只写一次守卫 + 复权乘积口径 + R21 不伪造）。"""

    @pytest.mark.asyncio
    async def test_add_pins_origin_when_quote_available(self):
        """行情可得：固化 (最近交易日, close × adj_factor 乘积)，UPDATE 带 COALESCE 守卫。"""
        dao = _make_dao()
        dao._read_db_select.return_value = _quote_df(datetime.date(2026, 9, 19), 10.0, 2.0)
        result = await dao.add_to_watchlist("000001.SZ", "平安银行")
        assert result == 1
        assert dao._write_db.await_count == 1
        sql = dao._write_db.call_args.args[0]
        assert "COALESCE(added_trade_date, $2)" in sql  # 只写一次守卫（已固化日期不覆盖）
        assert "COALESCE(added_price, $3)" in sql
        assert "added_trade_date IS NULL" in sql
        assert "$1" in sql and "$2" in sql and "$3" in sql  # R4 参数化
        params = dao._write_db.call_args.args[1]
        assert params[0] == "000001.SZ"
        assert params[1] == datetime.date(2026, 9, 19)
        assert params[2] == pytest.approx(20.0)  # 10.0 × 2.0（乘子口径，非倒数 5.0）

    @pytest.mark.asyncio
    async def test_added_price_matches_qfq_return_pct_product_caliber(self):
        """消费方用 (close_t × adj_t) / added_price − 1 与 _qfq_return_pct 数值一致。"""
        dao = _make_dao()
        dao._read_db_select.return_value = _quote_df(datetime.date(2026, 9, 19), 10.0, 2.0)
        await dao.add_to_watchlist("000001.SZ", "平安银行")
        added_price = dao._write_db.call_args.args[1][2]
        assert added_price == pytest.approx(20.0)
        tn_row = pd.Series({"close": 12.0, "adj_factor": 2.2})
        expected = _qfq_return_pct(tn_row, 10.0, 2.0, has_adj_factor=True)
        assert expected == pytest.approx((12.0 * 2.2) / added_price - 1.0)

    @pytest.mark.asyncio
    async def test_add_with_missing_adj_factor_pins_date_only(self):
        """adj_factor 缺失：交易日仍固化，价格 NULL（未复权价与未来复权口径不可比，R21）。"""
        dao = _make_dao()
        dao._read_db_select.return_value = _quote_df(datetime.date(2026, 9, 19), 10.0, None)
        await dao.add_to_watchlist("000001.SZ", "平安银行")
        assert dao._write_db.await_count == 1
        params = dao._write_db.call_args.args[1]
        assert params[1] == datetime.date(2026, 9, 19)
        assert params[2] is None

    @pytest.mark.parametrize("adj", [0.0, -2.0, float("nan"), float("inf")])
    @pytest.mark.asyncio
    async def test_add_with_invalid_adj_factor_pins_date_only(self, adj: float):
        """adj_factor 为 0/负/NaN/inf（脏数据）：不写乘积，价格 NULL（R21）。"""
        dao = _make_dao()
        dao._read_db_select.return_value = _quote_df(datetime.date(2026, 9, 19), 10.0, adj)
        await dao.add_to_watchlist("000001.SZ", "平安银行")
        assert dao._write_db.await_count == 1
        params = dao._write_db.call_args.args[1]
        assert params[1] == datetime.date(2026, 9, 19)
        assert params[2] is None

    @pytest.mark.parametrize("close", [None, float("nan"), 0.0, -5.0, float("inf")])
    @pytest.mark.asyncio
    async def test_add_with_invalid_close_pins_date_only(self, close: float | None):
        """close 缺失/为 0/负/NaN/inf：不写价格（0 或负值会被下游当作合法分母，R21）。"""
        dao = _make_dao()
        dao._read_db_select.return_value = _quote_df(datetime.date(2026, 9, 19), close, 2.0)
        await dao.add_to_watchlist("000001.SZ", "平安银行")
        assert dao._write_db.await_count == 1
        params = dao._write_db.call_args.args[1]
        assert params[1] == datetime.date(2026, 9, 19)
        assert params[2] is None

    @pytest.mark.asyncio
    async def test_add_large_product_is_not_clamped(self):
        """乘积可超旧 Numeric(12,6) 上限（1e6 量级），DAO 不裁剪、不伪造（列已宽化到 N(24,6)）。"""
        dao = _make_dao()
        dao._read_db_select.return_value = _quote_df(datetime.date(2026, 9, 19), 2600.0, 400.0)
        await dao.add_to_watchlist("600519.SH", "贵州茅台")
        params = dao._write_db.call_args.args[1]
        assert params[2] == pytest.approx(1_040_000.0)

    @pytest.mark.asyncio
    async def test_add_without_quote_skips_pin(self):
        """无行情记录（新上市未同步/已退市）：不执行固化 UPDATE，起点保持 NULL（R21）。"""
        dao = _make_dao()
        dao._read_db_select.return_value = pd.DataFrame()
        await dao.add_to_watchlist("301999.SZ", "新股")
        assert dao._write_db.await_count == 0
        dao._save_upsert.assert_awaited_once()  # 基础三列 upsert 语义不变

    @pytest.mark.asyncio
    async def test_add_quote_returns_first_row_as_latest(self):
        """_latest_quote 取查询结果首行（SQL 已按 trade_date desc limit 1，此处验证取行语义）。"""
        dao = _make_dao()
        dao._read_db_select.return_value = pd.DataFrame(
            {
                "trade_date": [datetime.date(2026, 9, 19), datetime.date(2026, 9, 18)],
                "close": [10.0, 9.0],
                "adj_factor": [2.0, 1.9],
            }
        )
        await dao.add_to_watchlist("000001.SZ", "平安银行")
        params = dao._write_db.call_args.args[1]
        assert params[1] == datetime.date(2026, 9, 19)
        assert params[2] == pytest.approx(20.0)

    @pytest.mark.parametrize("empty", [pd.DataFrame(), None])
    @pytest.mark.asyncio
    async def test_latest_quote_returns_none_without_rows(self, empty):
        """空表/读取无结果：_latest_quote 返回 None（不构造假的观察起点）。"""
        dao = _make_dao()
        dao._read_db_select.return_value = empty
        assert await dao._latest_quote("000001.SZ") is None


class TestRemoveFromWatchlist:
    @pytest.mark.asyncio
    async def test_remove_uses_dollar_placeholder(self):
        """R4: DELETE 语句用 $1 占位符，非 %s。"""
        dao = _make_dao()
        await dao.remove_from_watchlist("000001.SZ")
        dao._write_db.assert_awaited_once()
        sql = dao._write_db.call_args.args[0]
        assert "$1" in sql
        assert "%s" not in sql
        params = dao._write_db.call_args.args[1]
        assert params == ("000001.SZ",)


class TestGetWatchlist:
    @pytest.mark.asyncio
    async def test_get_watchlist_returns_dataframe(self):
        """get_watchlist 委托 _read_db_select 返回 DataFrame。"""
        dao = _make_dao()
        expected = pd.DataFrame(
            {"ts_code": ["000001.SZ"], "stock_name": ["平安银行"], "added_at": ["2026-07-29"], "note": [""]}
        )
        dao._read_db_select.return_value = expected
        result = await dao.get_watchlist()
        assert result is expected
        dao._read_db_select.assert_awaited_once()


class TestGetWatchlistNote:
    """R2-I13: 按股票身份读取已有备注（重复关注/改备注前的影响告知读取源）。"""

    @pytest.mark.asyncio
    async def test_returns_note_when_watched(self):
        """已关注：返回原备注原文，且读取不得吞错（suppress_errors=False）。"""
        dao = _make_dao()
        dao._read_db_select.return_value = pd.DataFrame({"note": ["旧备注"]})
        assert await dao.get_watchlist_note("000001.SZ") == "旧备注"
        dao._read_db_select.assert_awaited_once()
        assert dao._read_db_select.call_args.kwargs["suppress_errors"] is False

    @pytest.mark.asyncio
    async def test_returns_none_when_not_watched(self):
        """未关注：返回 None（区别于「已关注但备注为空」）。"""
        dao = _make_dao()
        dao._read_db_select.return_value = pd.DataFrame()
        assert await dao.get_watchlist_note("000001.SZ") is None

    @pytest.mark.parametrize("note", [None, float("nan")])
    @pytest.mark.asyncio
    async def test_returns_empty_string_when_note_missing(self, note):
        """已关注但备注为 NULL/NaN：返回空串（存在行 ≠ 未关注）。"""
        dao = _make_dao()
        dao._read_db_select.return_value = pd.DataFrame({"note": [note]})
        assert await dao.get_watchlist_note("000001.SZ") == ""

    @pytest.mark.asyncio
    async def test_read_failure_propagates(self):
        """读取失败必须传播，不得伪装成「无旧备注」（R21：否则会静默覆盖原备注）。"""
        from data.persistence.daos.base_dao import DatabaseQueryError

        dao = _make_dao()
        dao._read_db_select = AsyncMock(side_effect=DatabaseQueryError("read boom"))
        with pytest.raises(DatabaseQueryError, match="read boom"):
            await dao.get_watchlist_note("000001.SZ")


class TestIsInWatchlist:
    @pytest.mark.asyncio
    async def test_is_in_watchlist_true_when_exists(self):
        """存在记录时返回 True。"""
        dao = _make_dao()
        dao._read_db_select.return_value = pd.DataFrame({"ts_code": ["000001.SZ"]})
        assert await dao.is_in_watchlist("000001.SZ") is True

    @pytest.mark.asyncio
    async def test_is_in_watchlist_false_when_empty(self):
        """无记录时返回 False。"""
        dao = _make_dao()
        dao._read_db_select.return_value = pd.DataFrame()
        assert await dao.is_in_watchlist("000001.SZ") is False


class TestReadErrorsNotDisguisedAsEmpty:
    """R21: 读取失败不得伪装为「无关注记录 / 未关注」（与 StockDao.get_ts_code_map 同口径）。"""

    @pytest.mark.asyncio
    async def test_get_watchlist_requests_non_suppressed_read(self):
        dao = _make_dao()
        await dao.get_watchlist()
        assert dao._read_db_select.call_args.kwargs["suppress_errors"] is False

    @pytest.mark.asyncio
    async def test_is_in_watchlist_requests_non_suppressed_read(self):
        dao = _make_dao()
        await dao.is_in_watchlist("000001.SZ")
        assert dao._read_db_select.call_args.kwargs["suppress_errors"] is False

    @pytest.mark.asyncio
    async def test_read_failure_propagates(self):
        """DB 读取失败向调用方传播（不返回空列表 / False 伪装成功）。"""
        from data.persistence.daos.base_dao import DatabaseQueryError

        dao = _make_dao()
        dao._read_db_select = AsyncMock(side_effect=DatabaseQueryError("read boom"))
        with pytest.raises(DatabaseQueryError, match="read boom"):
            await dao.get_watchlist()
        with pytest.raises(DatabaseQueryError, match="read boom"):
            await dao.is_in_watchlist("000001.SZ")


class TestAddToWatchlistChecked:
    """R2-I13 / R21: 写入前原备注 CAS —— 并发变化拒写，绝不以成功收尾。"""

    @staticmethod
    def _dao_with_rowcounts(*rowcounts: int):
        import contextlib

        dao = _make_dao()
        dao._read_db_select.return_value = pd.DataFrame()
        conn = MagicMock()
        results = []
        for rowcount in rowcounts:
            result = MagicMock()
            result.rowcount = rowcount
            results.append(result)
        conn.exec_driver_sql = AsyncMock(side_effect=results)
        # 同事务连接读取行情：默认无最近行情（不触发起点固化），需固化的用例自行覆盖。
        no_row = MagicMock()
        no_row.first.return_value = None
        conn.execute = AsyncMock(return_value=no_row)

        @contextlib.asynccontextmanager
        async def _fake_begin(conn_arg=None):
            yield conn

        dao._guarded_begin = _fake_begin  # type: ignore[method-assign]  # 测试替身：隔离真实事务
        return dao, conn

    @pytest.mark.asyncio
    async def test_matching_note_updates_in_place(self):
        """原备注匹配：条件 UPDATE 命中即写入，不再尝试 INSERT。"""
        dao, conn = self._dao_with_rowcounts(1)
        assert await dao.add_to_watchlist_checked("000001.SZ", "平安银行", "新备注", expected_note="旧备注") == 1
        assert conn.exec_driver_sql.await_count == 1
        sql, params = conn.exec_driver_sql.call_args.args
        assert "$1" in sql and "$4" in sql and "%s" not in sql
        assert params == ("000001.SZ", "平安银行", "新备注", "旧备注")

    @pytest.mark.asyncio
    async def test_absent_row_inserts_on_first_add(self):
        """未关注（原备注空串）：UPDATE 0 行后按「不存在才插入」落库（ON CONFLICT 原子化）。"""
        dao, conn = self._dao_with_rowcounts(0, 1)
        assert await dao.add_to_watchlist_checked("600000.SH", "浦发银行", "备注", expected_note="") == 1
        assert conn.exec_driver_sql.await_count == 2
        insert_sql = conn.exec_driver_sql.call_args.args[0]
        # D02-06: NOT EXISTS 与 INSERT 之间存在唯一键竞态窗口 → 改用 ON CONFLICT DO NOTHING。
        assert "NOT EXISTS" not in insert_sql
        assert "ON CONFLICT (ts_code) DO NOTHING" in insert_sql
        assert insert_sql.startswith("INSERT INTO watchlist")

    @pytest.mark.asyncio
    async def test_concurrent_insert_conflict_raises_note_conflict_not_query_error(self):
        """并发首次关注：INSERT 命中 ON CONFLICT（rowcount 0）→ 冲突契约，不得抛 DatabaseQueryError。

        D02-06 回归：旧 ``SELECT ... WHERE NOT EXISTS`` 在 READ COMMITTED 下无法阻挡并发
        INSERT，撞 ``uq_watchlist_ts_code`` 抛 ``DatabaseQueryError``，UI 得到 failed 而非
        conflict。新口径下 0 行插入按 CAS 冲突处理（不静默当成功）。
        """
        from data.persistence.daos.watchlist_dao import WatchlistNoteConflictError

        dao, conn = self._dao_with_rowcounts(0, 0)
        with pytest.raises(WatchlistNoteConflictError) as exc_info:
            await dao.add_to_watchlist_checked("600000.SH", "浦发银行", "备注", expected_note="")
        assert exc_info.value.ts_code == "600000.SH"
        # 决定性证据：插入语句本身不再可能触发唯一约束异常（原子冲突消解，非异常映射）。
        insert_sql = conn.exec_driver_sql.call_args.args[0]
        assert "ON CONFLICT (ts_code) DO NOTHING" in insert_sql
        assert "NOT EXISTS" not in insert_sql
        assert conn.exec_driver_sql.await_count == 2
        # 未写成功 → 不固化起点、不落独立写事务。
        dao._write_db.assert_not_awaited()
        assert conn.execute.await_count == 0

    @pytest.mark.asyncio
    async def test_changed_note_raises_conflict_without_writing(self):
        """原备注已被并发修改（行仍在）：UPDATE 0 行且 expected 非空 → 直接抛冲突。"""
        from data.persistence.daos.watchlist_dao import WatchlistNoteConflictError

        dao, conn = self._dao_with_rowcounts(0, 0)
        with pytest.raises(WatchlistNoteConflictError) as exc_info:
            await dao.add_to_watchlist_checked("000001.SZ", "平安银行", "新备注", expected_note="旧备注")
        assert exc_info.value.ts_code == "000001.SZ"
        assert "changed since read" in str(exc_info.value)
        assert conn.exec_driver_sql.await_count == 1
        dao._write_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_deleted_row_with_non_empty_expected_note_is_not_resurrected(self):
        """删除竞态：用户编辑备注期间该行被删除，非空 expected_note 必须拒插（不复活已删记录）。"""
        from data.persistence.daos.watchlist_dao import WatchlistNoteConflictError

        dao, conn = self._dao_with_rowcounts(0, 1)
        with pytest.raises(WatchlistNoteConflictError) as exc_info:
            await dao.add_to_watchlist_checked("000001.SZ", "平安银行", "新备注", expected_note="旧备注")
        assert exc_info.value.ts_code == "000001.SZ"
        # 只有 CAS UPDATE 一次执行；即便 INSERT 能成功也不得尝试（否则复活已删记录）。
        assert conn.exec_driver_sql.await_count == 1
        assert conn.exec_driver_sql.call_args.args[0].startswith("UPDATE watchlist")
        dao._write_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_success_pins_origin_with_coalesce_guard(self):
        """CAS 成功后在**同一事务连接**固化观察起点（COALESCE 守卫，不覆盖已固化值）。"""
        dao, conn = self._dao_with_rowcounts(1, 1)
        quote_result = MagicMock()
        quote_result.first.return_value = (datetime.date(2026, 9, 19), 10.0, 2.0)
        conn.execute = AsyncMock(return_value=quote_result)
        await dao.add_to_watchlist_checked("000001.SZ", "平安银行", "备注", expected_note="旧备注")
        # 第一次 exec_driver_sql 是 CAS，第二次是起点固化——均在同一事务连接上。
        assert conn.exec_driver_sql.await_count == 2
        pin_sql, pin_params = conn.exec_driver_sql.call_args.args
        assert "COALESCE(added_trade_date, $2)" in pin_sql
        assert "COALESCE(added_price, $3)" in pin_sql
        assert "added_trade_date IS NULL" in pin_sql
        assert "$1" in pin_sql and "$2" in pin_sql and "$3" in pin_sql  # R4 参数化
        assert pin_params[0] == "000001.SZ"
        assert pin_params[1] == datetime.date(2026, 9, 19)
        assert pin_params[2] == pytest.approx(20.0)  # 10.0 × 2.0（乘子口径）
        # 旧实现的独立写事务不再使用（D5-04 原子化）。
        dao._write_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_same_day_missing_price_is_backfillable(self):
        """D02-06 回归：``added_price`` 曾因 ``(trade_date, NULL)`` 永久无法补填。

        新 SQL 允许「同日 + 价格缺失 + 本次价格可用」补填价格，日期保持不变；
        跨日不补（把最新日价格配到旧起点日期会制造口径错配）。
        """
        dao, conn = self._dao_with_rowcounts(1, 1)
        quote_result = MagicMock()
        quote_result.first.return_value = (datetime.date(2026, 9, 19), 10.0, 2.0)
        conn.execute = AsyncMock(return_value=quote_result)
        await dao.add_to_watchlist_checked("000001.SZ", "平安银行", "备注", expected_note="旧备注")
        pin_sql = conn.exec_driver_sql.call_args.args[0]
        # 补填条件：价格缺失 + 本次价格非空 + 交易日与已固化日期同日（日期不被移动）。
        assert "added_price IS NULL AND $3 IS NOT NULL AND added_trade_date = $2" in pin_sql
        assert "SET added_trade_date = $" not in pin_sql

    @pytest.mark.asyncio
    async def test_pin_without_price_keeps_price_null(self):
        """adj_factor 缺失（R21）：起点固化仍执行，但价格参数为 NULL，不伪造任何数值。"""
        dao, conn = self._dao_with_rowcounts(1, 1)
        quote_result = MagicMock()
        quote_result.first.return_value = (datetime.date(2026, 9, 19), 10.0, None)
        conn.execute = AsyncMock(return_value=quote_result)
        await dao.add_to_watchlist_checked("000001.SZ", "平安银行", "备注", expected_note="旧备注")
        pin_params = conn.exec_driver_sql.call_args.args[1]
        assert pin_params[1] == datetime.date(2026, 9, 19)
        assert pin_params[2] is None

    @pytest.mark.asyncio
    async def test_pin_failure_rolls_back_whole_transaction(self):
        """起点固化失败：与 CAS/插入同一事务 → 整体回滚，库中不留半写残留（D5-04）。"""
        import contextlib

        dao = _make_dao()
        conn = MagicMock()
        cas_result = MagicMock()
        cas_result.rowcount = 1
        conn.exec_driver_sql = AsyncMock(side_effect=[cas_result, RuntimeError("pin boom")])
        quote_result = MagicMock()
        quote_result.first.return_value = (datetime.date(2026, 9, 19), 10.0, 2.0)
        conn.execute = AsyncMock(return_value=quote_result)

        tx_state = {"committed": False, "rolled_back": False}

        @contextlib.asynccontextmanager
        async def _tx(conn_arg=None):
            try:
                yield conn
            except Exception:
                tx_state["rolled_back"] = True
                raise
            else:
                tx_state["committed"] = True

        dao._guarded_begin = _tx  # type: ignore[method-assign]  # 测试替身：捕获事务回滚
        with pytest.raises(RuntimeError, match="pin boom"):
            await dao.add_to_watchlist_checked("000001.SZ", "平安银行", "备注", expected_note="旧备注")
        # 单事务语义：起点写入失败使 CAS/插入一并回滚，UI 收到失败且库中无残留。
        assert tx_state["rolled_back"] is True
        assert tx_state["committed"] is False
        # 不再有事务提交之后的独立写（旧实现 _write_db 在 commit 之后，是残留根因）。
        dao._write_db.assert_not_awaited()
