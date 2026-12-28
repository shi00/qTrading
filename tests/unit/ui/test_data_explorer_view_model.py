"""Unit tests for DataExplorerViewModel — 声明式形态(frozen state + tuple[Row, ...])。

VM 改造后(CLAUDE.md §3.2 + CONTRIBUTING.md L771):
- 全部业务状态封装为 frozen `DataExplorerState`(tuple/frozenset 替代 list/set);
- 大体积数据(DataFrame/dict 派生)转换为 tuple[TableRow, ...]/tuple[SqlResultRow, ...]
  直接放入 state, 无 dual-track property 拉取/version 通知.
"""

import asyncio
import csv
import functools
import inspect
import io
from dataclasses import replace
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest
from openpyxl import load_workbook

from data.persistence.data_explorer_query_client import DataExplorerQueryClient, FilterValidationError
from ui.viewmodels import Message
from ui.viewmodels._export_utils import _csv_bytes, _xlsx_bytes
from ui.viewmodels.data_explorer_view_model import (
    DataExplorerState,
    DataExplorerViewModel,
    SqlErrorInfo,
    SqlResultRow,
    TableRow,
    _df_to_table_rows,
    _sql_result_to_state_fields,
)
from utils.thread_pool import TaskType, ThreadPoolManager
from utils.time_utils import get_now

pytestmark = pytest.mark.unit

# --- Fixtures ---


@pytest.fixture
def mock_db():
    db = MagicMock()
    db.get_all_tables = MagicMock(return_value=["daily_quotes", "stock_basic"])
    db.get_table_schema = MagicMock(return_value=[])
    db.get_table_count = MagicMock(return_value=0)
    db.query_table = MagicMock(return_value=pd.DataFrame())
    db.execute_sql = MagicMock(return_value={"success": True, "data": pd.DataFrame(), "error": None})
    db.close = MagicMock()
    return db


@pytest.fixture
def mock_tp(mock_db):
    """ThreadPoolManager mock that actually delegates to mock_db methods."""
    tp = MagicMock()

    async def _run_async(task_type, func, *args, **kwargs):
        # Handle functools.partial by calling it directly
        if isinstance(func, functools.partial):
            return func()
        # Handle direct method calls with args
        if inspect.iscoroutinefunction(func):
            return await func(*args, **kwargs)
        return func(*args, **kwargs)

    tp.run_async = AsyncMock(side_effect=_run_async)
    return tp


@pytest.fixture
def vm(mock_db, mock_tp):
    return DataExplorerViewModel(db_manager=mock_db, thread_pool=mock_tp)


# --- Test Classes ---


class TestInit:
    def test_default_dependencies_created(self):
        """When no args passed, ViewModel creates default DataExplorerQueryClient and ThreadPoolManager."""
        vm = DataExplorerViewModel()
        assert isinstance(vm._db, DataExplorerQueryClient)
        assert isinstance(vm._tp, ThreadPoolManager)

    def test_constructor_injection(self, mock_db, mock_tp):
        vm = DataExplorerViewModel(db_manager=mock_db, thread_pool=mock_tp)
        assert vm._db is mock_db
        assert vm._tp is mock_tp

    def test_initial_state(self, vm):
        """frozen state 初始快照断言。"""
        s = vm.state
        assert isinstance(s, DataExplorerState)
        assert s.current_table == "stock_basic"
        assert s.current_page == 1
        assert s.page_size == 50
        assert s.total_rows == 0
        assert s.table_columns == ()
        assert s.numeric_cols == frozenset()
        assert s.sort_col_index is None
        assert s.sort_asc is True
        assert s.filter_col is None
        assert s.filter_op == "="
        assert s.filter_val == ""
        assert s.is_loading is False
        assert s.tables_list == ()
        assert s.tables_loaded is False
        assert s.error_message is None
        assert s.sql_is_executing is False
        # 声明式: 业务数据直接放入 state (tuple[Row, ...])
        assert s.table_rows == ()
        assert s.sql_success is False
        assert s.sql_result_columns == ()
        assert s.sql_result_rows == ()
        assert s.sql_error is None


class TestSubscribe:
    def test_subscribe_returns_unsubscribe_and_removes_callback(self, vm):
        """subscribe 返回 unsubscribe 函数,调用后移除回调。"""
        received: list[DataExplorerState] = []
        unsubscribe = vm.subscribe(lambda s: received.append(s))
        assert callable(unsubscribe)

        vm._set_state(current_page=3)
        assert len(received) == 1
        assert received[0].current_page == 3

        unsubscribe()
        vm._set_state(current_page=5)
        assert len(received) == 1  # 不再接收通知

    def test_notify_swallows_subscriber_exceptions(self, vm):
        """_notify 捕获订阅者异常,不影响其他订阅者。"""
        received: list[DataExplorerState] = []
        vm.subscribe(lambda s: (_ for _ in ()).throw(RuntimeError("boom")))  # type: ignore[func-returns-value]
        vm.subscribe(lambda s: received.append(s))
        vm._set_state(current_page=2)
        assert len(received) == 1


class TestDispose:
    def test_dispose_clears_state(self, vm):
        vm._set_state(
            tables_list=("t1",),
            table_columns=("col1",),
            error_message=Message("err"),
            table_rows=(TableRow(values=(1,)),),
            sql_success=True,
            sql_result_columns=("a",),
            sql_result_rows=(SqlResultRow(values=(1,)),),
            sql_error=SqlErrorInfo("_raw_msg_", {"default": "boom"}, raw_detail="boom"),
        )
        vm.dispose()
        assert vm.state.tables_list == ()
        assert vm.state.table_columns == ()
        assert vm.state.error_message is None
        assert vm.state.table_rows == ()
        assert vm.state.sql_success is False
        assert vm.state.sql_result_columns == ()
        assert vm.state.sql_result_rows == ()
        assert vm.state.sql_error is None

    def test_dispose_releases_db_reference(self, vm, mock_db):
        vm.dispose()
        mock_db.close.assert_called_once()
        assert vm._db is None
        assert vm._disposed is True

    def test_dispose_idempotent(self, vm, mock_db):
        vm.dispose()
        mock_db.close.assert_called_once()
        vm.dispose()  # Second call should be a no-op
        mock_db.close.assert_called_once()  # Still only one close call

    async def test_init_tables_after_dispose_returns_empty(self, vm):
        vm.dispose()
        result = await vm.init_tables()
        assert result == []

    async def test_load_table_schema_after_dispose_returns_empty(self, vm):
        vm.dispose()
        result = await vm.load_table_schema("stock_basic")
        assert result == []

    async def test_query_count_after_dispose_returns_zero(self, vm):
        vm.dispose()
        result = await vm.query_count()
        assert result == 0

    async def test_query_data_after_dispose_returns_empty(self, vm):
        vm.dispose()
        result = await vm.query_data()
        assert result.empty

    async def test_execute_sql_after_dispose_returns_error(self, vm):
        vm.dispose()
        result = await vm.execute_sql("SELECT 1")
        assert result["success"] is False

    async def test_export_data_after_dispose_returns_empty_df(self, vm):
        vm.dispose()
        result = await vm.export_data()
        assert result.empty


class TestInitTables:
    async def test_success_populates_tables_list(self, vm, mock_db):
        mock_db.get_all_tables.return_value = ["daily_quotes", "stock_basic"]
        result = await vm.init_tables()
        assert result == ("daily_quotes", "stock_basic")
        assert vm.state.tables_list == ("daily_quotes", "stock_basic")
        assert vm.state.tables_loaded is True

    async def test_success_selects_stock_basic_default(self, vm, mock_db):
        mock_db.get_all_tables.return_value = ["daily_quotes", "stock_basic"]
        await vm.init_tables()
        assert vm.state.current_table == "stock_basic"

    async def test_no_stock_basic_selects_first(self, vm, mock_db):
        mock_db.get_all_tables.return_value = ["alpha_table", "beta_table"]
        await vm.init_tables()
        assert vm.state.current_table == "alpha_table"

    async def test_empty_tables_sets_current_table_empty(self, vm, mock_db):
        mock_db.get_all_tables.return_value = []
        await vm.init_tables()
        assert vm.state.current_table == ""
        assert vm.state.tables_list == ()
        # 空表/连接失败时不进入"已加载"状态，避免下游误用已加载表进行后续操作
        assert vm.state.tables_loaded is False
        # M-UI-16: 空表/连接失败须显式进入错误态（View 呈现 ErrorState+retry），
        # 禁止落到兜底 loading 占位导致 UI 永久转圈假象
        assert vm.state.error_message is not None


class TestInitTablesErrors:
    async def test_db_error_sets_error_message(self, vm, mock_db):
        mock_db.get_all_tables.side_effect = RuntimeError("DB connection failed")
        await vm.init_tables()
        assert vm.state.error_message is not None
        # error_message 为 Message(key, params)，VM 不感知 locale

    async def test_cancelled_error_propagates(self, vm, mock_db):
        mock_db.get_all_tables.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await vm.init_tables()


class TestLoadSchema:
    async def test_success_updates_columns_and_numeric(self, vm, mock_db):
        schema = [
            {"name": "ts_code", "type": "TEXT"},
            {"name": "close", "type": "FLOAT"},
        ]
        mock_db.get_table_schema.return_value = schema
        result = await vm.load_table_schema("stock_basic")
        assert result == schema
        assert vm.state.table_columns == ("ts_code", "close")
        assert "close" in vm.state.numeric_cols
        assert "ts_code" not in vm.state.numeric_cols

    async def test_atomic_update_on_partial_schema(self, vm, mock_db):
        """If schema fetch returns partial data, columns and numeric_cols update atomically."""
        vm._set_state(table_columns=("old_col",), numeric_cols=frozenset({"old_col"}))
        schema = [{"name": "new_col", "type": "INTEGER"}]
        mock_db.get_table_schema.return_value = schema
        await vm.load_table_schema("stock_basic")
        assert vm.state.table_columns == ("new_col",)
        assert vm.state.numeric_cols == frozenset({"new_col"})

    async def test_empty_schema(self, vm, mock_db):
        mock_db.get_table_schema.return_value = []
        await vm.load_table_schema("stock_basic")
        assert vm.state.table_columns == ()
        assert vm.state.numeric_cols == frozenset()

    async def test_all_numeric_types_detected(self, vm, mock_db):
        schema = [
            {"name": "c_int", "type": "INTEGER"},
            {"name": "c_real", "type": "REAL"},
            {"name": "c_float", "type": "FLOAT"},
            {"name": "c_double", "type": "DOUBLE PRECISION"},
            {"name": "c_numeric", "type": "NUMERIC(10,2)"},
            {"name": "c_decimal", "type": "DECIMAL(10,2)"},
        ]
        mock_db.get_table_schema.return_value = schema
        await vm.load_table_schema("stock_basic")
        assert vm.state.numeric_cols == frozenset(
            {
                "c_int",
                "c_real",
                "c_float",
                "c_double",
                "c_numeric",
                "c_decimal",
            }
        )

    async def test_db_error_sets_error_message(self, vm, mock_db):
        mock_db.get_table_schema.side_effect = RuntimeError("Schema error")
        await vm.load_table_schema("stock_basic")
        assert vm.state.error_message is not None
        # error_message 为 Message(key, params)，VM 不感知 locale


class TestLoadSchemaCancelled:
    async def test_cancelled_error_propagates(self, vm, mock_db):
        mock_db.get_table_schema.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await vm.load_table_schema("stock_basic")


class TestQueryData:
    async def test_basic_query_updates_state(self, vm, mock_db):
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "close": [10.5]})
        mock_db.query_table.return_value = df
        mock_db.get_table_count.return_value = 100
        vm._set_state(table_columns=("ts_code", "close"))
        result = await vm.query_data()
        assert len(result) == 1
        assert vm.state.total_rows == 100
        assert vm.state.is_loading is False
        # 声明式: table_rows 已写入 state (tuple[Row, ...])
        assert len(vm.state.table_rows) == 1
        assert vm.state.table_rows[0].values[0] == "000001.SZ"

    async def test_with_filter_override(self, vm, mock_db):
        df = pd.DataFrame({"ts_code": ["000001.SZ"]})
        mock_db.query_table.return_value = df
        mock_db.get_table_count.return_value = 1
        await vm.query_data(filters=[("ts_code", "=", "000001.SZ")])
        call_args = mock_db.query_table.call_args
        assert call_args[1].get("filters") == [("ts_code", "=", "000001.SZ")] or call_args[0][3] == [
            ("ts_code", "=", "000001.SZ")
        ]

    async def test_with_sort_override(self, vm, mock_db):
        mock_db.query_table.return_value = pd.DataFrame()
        mock_db.get_table_count.return_value = 0
        await vm.query_data(sort_col_name="close", sort_ascending=False)
        # query_table is called via functools.partial, verify it was called
        mock_db.query_table.assert_called_once()
        call_args = mock_db.query_table.call_args
        # functools.partial passes args positionally: (table, page, page_size, filters, sort_col, sort_asc)
        assert call_args[0][4] == "close"  # sort_col_name
        assert call_args[0][5] is False  # sort_ascending

    async def test_with_page_override(self, vm, mock_db):
        mock_db.query_table.return_value = pd.DataFrame()
        mock_db.get_table_count.return_value = 0
        await vm.query_data(page=3)
        call_args = mock_db.query_table.call_args
        assert call_args[1].get("page") == 3 or call_args[0][1] == 3
        # current_page 应更新为 3
        assert vm.state.current_page == 3

    async def test_empty_result(self, vm, mock_db):
        mock_db.query_table.return_value = pd.DataFrame()
        mock_db.get_table_count.return_value = 0
        result = await vm.query_data()
        assert result.empty
        assert vm.state.total_rows == 0
        assert vm.state.table_rows == ()

    async def test_total_rows_updated(self, vm, mock_db):
        mock_db.query_table.return_value = pd.DataFrame({"a": [1, 2]})
        mock_db.get_table_count.return_value = 42
        await vm.query_data()
        assert vm.state.total_rows == 42

    async def test_concurrent_guard_preserves_state(self, vm, mock_db):
        """is_loading=True 时 query_data 提前返回空 DataFrame, 不触达 DB, state 保留."""
        preset_rows = (TableRow(values=("existing",)),)
        vm._set_state(is_loading=True, table_rows=preset_rows, table_columns=("existing",))
        result = await vm.query_data()
        assert result.empty
        mock_db.query_table.assert_not_called()
        assert vm.state.table_rows == preset_rows

    async def test_cancelled_error_propagates(self, vm, mock_db):
        mock_db.query_table.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await vm.query_data()


class TestQueryCount:
    async def test_basic_count(self, vm, mock_db):
        mock_db.get_table_count.return_value = 500
        result = await vm.query_count()
        assert result == 500

    async def test_with_filter(self, vm, mock_db):
        mock_db.get_table_count.return_value = 10
        result = await vm.query_count(filters=[("ts_code", "=", "000001.SZ")])
        assert result == 10
        call_args = mock_db.get_table_count.call_args
        assert call_args[1].get("filters") == [("ts_code", "=", "000001.SZ")] or call_args[0][1] == [
            ("ts_code", "=", "000001.SZ")
        ]


class TestQueryCountCancelled:
    async def test_cancelled_error_propagates(self, vm, mock_db):
        mock_db.get_table_count.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await vm.query_count()


class TestExportData:
    async def test_current_page_export(self, vm, mock_db):
        df = pd.DataFrame({"a": range(50)})
        mock_db.query_table.return_value = df
        mock_db.get_table_count.return_value = 50
        result = await vm.export_data(current_page_only=True)
        assert len(result) == 50

    async def test_all_data_export_uses_large_page_size(self, vm, mock_db):
        mock_db.get_table_count.return_value = 200
        mock_db.query_table.return_value = pd.DataFrame({"a": range(200)})
        await vm.export_data(current_page_only=False)
        # Should call query_table with a large page_size to get all data
        call_args = mock_db.query_table.call_args
        page_size_used = call_args[1].get("page_size", call_args[0][2] if len(call_args[0]) > 2 else None)
        assert page_size_used is not None and page_size_used > 50

    async def test_with_filter_and_sort(self, vm, mock_db):
        vm.set_filter("ts_code", "=", "000001.SZ")
        vm.set_sort(0, True)
        vm._set_state(table_columns=("ts_code", "close"))
        mock_db.query_table.return_value = pd.DataFrame({"ts_code": ["000001.SZ"]})
        mock_db.get_table_count.return_value = 1
        result = await vm.export_data()
        assert len(result) == 1

    async def test_cancelled_error_propagates(self, vm, mock_db):
        mock_db.query_table.side_effect = asyncio.CancelledError()
        vm._set_state(is_loading=False)
        with pytest.raises(asyncio.CancelledError):
            await vm.export_data()


class TestExecuteSQL:
    async def test_select_success(self, vm, mock_db):
        expected = {"success": True, "data": pd.DataFrame({"a": [1]}), "error": None}
        mock_db.execute_sql.return_value = expected
        result = await vm.execute_sql("SELECT * FROM stock_basic LIMIT 1")
        assert result["success"] is True
        assert vm.state.sql_is_executing is False
        # 声明式: sql_result_* 已写入 state (tuple[Row, ...])
        assert vm.state.sql_success is True
        assert vm.state.sql_result_columns == ("a",)
        assert len(vm.state.sql_result_rows) == 1
        assert vm.state.sql_result_rows[0].values == (1,)
        assert vm.state.sql_error is None

    async def test_error_result(self, vm, mock_db):
        expected = {"success": False, "data": None, "error": "Only SELECT allowed"}
        mock_db.execute_sql.return_value = expected
        result = await vm.execute_sql("DROP TABLE stock_basic")
        assert result["success"] is False
        # D6: DB 层文本错误统一包 SqlErrorInfo(_raw_msg_) 写入 state.sql_error
        assert vm.state.sql_success is False
        assert isinstance(vm.state.sql_error, SqlErrorInfo)
        assert vm.state.sql_error.message_key == "_raw_msg_"
        assert vm.state.sql_error.format_args.get("default") == "Only SELECT allowed"
        assert vm.state.sql_result_rows == ()

    async def test_exception_handling(self, vm, mock_db):
        mock_db.execute_sql.side_effect = RuntimeError("Connection lost")
        result = await vm.execute_sql("SELECT 1")
        assert result["success"] is False
        assert result["error"] is not None
        # get_error_message returns i18n translated message, not raw error string
        assert vm.state.sql_is_executing is False
        # 声明式: 异常也写入 state (error dict 转换)
        assert vm.state.sql_success is False
        assert vm.state.sql_error is not None

    async def test_empty_sql_returns_error(self, vm):
        result = await vm.execute_sql("")
        assert result["success"] is False
        assert result["error"] is not None
        # 空 SQL 提前返回, 不触达 _set_state (state 保持初始值)
        assert vm.state.sql_success is False
        assert vm.state.sql_result_rows == ()

    async def test_cancelled_error_propagates(self, vm, mock_db):
        mock_db.execute_sql.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await vm.execute_sql("SELECT 1")


class TestSqlErrorInfoImmutability:
    """M35-03: SqlErrorInfo.format_args 必须是构造时复制 + 只读映射 (L771 不可变快照)."""

    def test_format_args_snapshot_isolated_from_source_mapping(self):
        source = {"default": "boom"}
        info = SqlErrorInfo("_raw_msg_", source, raw_detail="boom")

        source["default"] = "hacked"
        source["extra"] = "x"

        assert dict(info.format_args) == {"default": "boom"}

    def test_format_args_rejects_in_place_mutation(self):
        info = SqlErrorInfo("_raw_msg_", {"default": "boom"})

        mutable_view: Any = info.format_args
        with pytest.raises(TypeError) as set_exc:
            mutable_view["default"] = "hacked"
        assert "does not support item assignment" in str(set_exc.value)

        with pytest.raises(TypeError) as del_exc:
            del mutable_view["default"]
        assert "does not support item deletion" in str(del_exc.value)

        assert dict(info.format_args) == {"default": "boom"}

    def test_default_format_args_is_read_only(self):
        info = SqlErrorInfo("common_err_unknown")

        mutable_view: Any = info.format_args
        with pytest.raises(TypeError) as exc_info:
            mutable_view["k"] = "v"
        assert "does not support item assignment" in str(exc_info.value)

        assert isinstance(info.format_args, MappingProxyType)
        assert dict(info.format_args) == {}

    def test_format_args_supports_mapping_protocol_and_expansion(self):
        info = SqlErrorInfo("_raw_msg_", {"default": "boom"})

        assert dict(info.format_args) == {"default": "boom"}
        assert {**info.format_args} == {"default": "boom"}
        assert info.format_args.get("default") == "boom"
        assert "default" in info.format_args
        assert list(info.format_args) == ["default"]

    def test_replace_preserves_read_only_format_args(self):
        info = SqlErrorInfo("_raw_msg_", {"default": "boom"})
        cloned = replace(info, raw_detail="detail")

        assert cloned.raw_detail == "detail"
        assert isinstance(cloned.format_args, MappingProxyType)
        assert dict(cloned.format_args) == {"default": "boom"}
        mutable_view: Any = cloned.format_args
        with pytest.raises(TypeError) as exc_info:
            mutable_view["default"] = "hacked"
        assert "does not support item assignment" in str(exc_info.value)

    def test_not_hashable_so_never_used_as_set_or_dict_key(self):
        """含 mapping 字段的 frozen dataclass 不可哈希；本用例锁定无消费方误用 hash/set/dict key。"""
        with pytest.raises(TypeError) as exc_info:
            hash(SqlErrorInfo("_raw_msg_", {"default": "boom"}))
        assert "unhashable" in str(exc_info.value)

    async def test_execute_sql_raw_error_format_args_is_read_only_snapshot(self, vm, mock_db):
        mock_db.execute_sql.return_value = {"success": False, "data": None, "error": "Only SELECT allowed"}
        await vm.execute_sql("DROP TABLE stock_basic")

        err = vm.state.sql_error
        assert isinstance(err, SqlErrorInfo)
        assert err.message_key == "_raw_msg_"
        assert err.raw_detail == "Only SELECT allowed"
        assert dict(err.format_args) == {"default": "Only SELECT allowed"}
        mutable_view: Any = err.format_args
        with pytest.raises(TypeError) as exc_info:
            mutable_view["default"] = "tampered"
        assert "does not support item assignment" in str(exc_info.value)
        assert dict(err.format_args) == {"default": "Only SELECT allowed"}

    async def test_old_snapshot_error_stays_immutable_after_new_execution(self, vm, mock_db):
        mock_db.execute_sql.return_value = {"success": False, "data": None, "error": "boom"}
        await vm.execute_sql("SELECT * FROM missing")
        old_snapshot = vm.state

        mock_db.execute_sql.return_value = {"success": True, "data": pd.DataFrame({"a": [1]}), "error": None}
        await vm.execute_sql("SELECT 1")

        old_error = old_snapshot.sql_error
        assert isinstance(old_error, SqlErrorInfo)
        assert old_error.message_key == "_raw_msg_"
        assert old_error.raw_detail == "boom"
        assert dict(old_error.format_args) == {"default": "boom"}
        mutable_view: Any = old_error.format_args
        with pytest.raises(TypeError) as exc_info:
            mutable_view["default"] = "tampered"
        assert "does not support item assignment" in str(exc_info.value)
        assert dict(old_error.format_args) == {"default": "boom"}

    async def test_exception_path_format_args_is_read_only(self, vm, mock_db):
        mock_db.execute_sql.side_effect = RuntimeError("Connection lost")
        await vm.execute_sql("SELECT 1")

        err = vm.state.sql_error
        assert isinstance(err, SqlErrorInfo)
        assert err.message_key == "db_err_refused"
        assert err.raw_detail == "Connection lost"
        assert isinstance(err.format_args, MappingProxyType)
        assert dict(err.format_args) == {}
        mutable_view: Any = err.format_args
        with pytest.raises(TypeError) as exc_info:
            mutable_view["injected"] = "x"
        assert "does not support item assignment" in str(exc_info.value)


class TestStateManagement:
    def test_set_filter(self, vm):
        vm.set_filter("ts_code", "LIKE", "000001")
        assert vm.state.filter_col == "ts_code"
        assert vm.state.filter_op == "LIKE"
        assert vm.state.filter_val == "000001"

    def test_set_filter_draft(self, vm):
        """D4: 草稿 setter 只更新草稿字段, 不动已提交过滤条件."""
        vm.set_filter("ts_code", "=", "000001.SZ")
        vm.set_filter_draft_col("close")
        vm.set_filter_draft_op(">")
        vm.set_filter_draft_val("10.5")
        assert vm.state.filter_col_draft == "close"
        assert vm.state.filter_op_draft == ">"
        assert vm.state.filter_val_draft == "10.5"
        # 已提交条件不受草稿影响 (双轨分离是 D4 修复目标)
        assert vm.state.filter_col == "ts_code"
        assert vm.state.filter_op == "="
        assert vm.state.filter_val == "000001.SZ"

    def test_commit_filter_applies_draft(self, vm):
        """D4: commit_filter 将草稿提交为已生效条件."""
        vm._set_state(table_columns=("ts_code", "close"))
        vm.set_filter_draft_col("close")
        vm.set_filter_draft_op(">")
        vm.set_filter_draft_val("10.5")
        vm.commit_filter()
        assert vm.state.filter_col == "close"
        assert vm.state.filter_op == ">"
        assert vm.state.filter_val == "10.5"

    def test_commit_filter_falls_back_to_first_column(self, vm):
        """D4: 草稿列 None 时回退到表第一列 (与原 View effective_filter_col 一致)."""
        vm._set_state(table_columns=("ts_code", "close"))
        vm.set_filter_draft_val("000001")
        vm.commit_filter()
        assert vm.state.filter_col == "ts_code"
        assert vm.state.filter_val == "000001"

    def test_commit_filter_without_columns_leaves_none(self, vm):
        """D4: 无表列时 commit_filter 不会误用 None/空列."""
        vm._set_state(table_columns=())
        vm.set_filter_draft_val("x")
        vm.commit_filter()
        assert vm.state.filter_col is None
        assert vm.state.filter_val == "x"

    def test_set_sort(self, vm):
        vm._set_state(table_columns=("ts_code", "close"))
        vm.set_sort(1, False)
        assert vm.state.sort_col_index == 1
        assert vm.state.sort_asc is False

    def test_set_sort_toggle_direction(self, vm):
        vm._set_state(table_columns=("ts_code", "close"))
        vm.set_sort(1, True)
        assert vm.state.sort_col_index == 1
        assert vm.state.sort_asc is True
        # Toggle direction on same column
        vm.set_sort(1, False)
        assert vm.state.sort_asc is False

    def test_set_sort_type_guard_ignores_non_int(self, vm):
        vm._set_state(table_columns=("ts_code", "close"), sort_col_index=0, sort_asc=True)
        vm.set_sort("not_an_int", True)
        # Should not change sort state
        assert vm.state.sort_col_index == 0
        assert vm.state.sort_asc is True

    def test_reset_table_state(self, vm):
        vm._set_state(
            current_page=5,
            sort_col_index=2,
            sort_asc=False,
            filter_col="close",
            filter_op=">",
            filter_val="10",
            filter_col_draft="close",
            filter_op_draft=">",
            filter_val_draft="10",
            error_message=Message("some error"),
        )
        vm.reset_table_state()
        assert vm.state.current_page == 1
        assert vm.state.sort_col_index is None
        assert vm.state.sort_asc is True
        assert vm.state.filter_col is None
        assert vm.state.filter_op == "="
        assert vm.state.filter_val == ""
        # D4: 草稿随切表一并重置
        assert vm.state.filter_col_draft is None
        assert vm.state.filter_op_draft == "="
        assert vm.state.filter_val_draft == ""
        assert vm.state.error_message is None

    def test_clear_error(self, vm):
        vm._set_state(error_message=Message("Something went wrong"))
        vm.clear_error()
        assert vm.state.error_message is None

    def test_clear_filter_resets_committed_and_draft(self, vm):
        """UX-07: clear_filter 重置已提交 + 草稿全部过滤字段."""
        vm._set_state(
            filter_col="close",
            filter_op=">",
            filter_val="10",
            filter_col_draft="close",
            filter_op_draft=">",
            filter_val_draft="10",
        )
        vm.clear_filter()
        assert vm.state.filter_col is None
        assert vm.state.filter_op == "="
        assert vm.state.filter_val == ""
        assert vm.state.filter_col_draft is None
        assert vm.state.filter_op_draft == "="
        assert vm.state.filter_val_draft == ""

    def test_clear_filter_preserves_table_and_pagination(self, vm):
        """UX-07: 保留当前表选择 — 不动 current_table/分页/排序."""
        vm._set_state(
            current_table="daily_quotes",
            current_page=3,
            page_size=50,
            sort_col_index=2,
            sort_asc=False,
            filter_val_draft="10",
        )
        vm.clear_filter()
        assert vm.state.current_table == "daily_quotes"
        assert vm.state.current_page == 3
        assert vm.state.page_size == 50
        assert vm.state.sort_col_index == 2
        assert vm.state.sort_asc is False
        assert vm.state.filter_val == ""

    def test_clear_filter_idempotent(self, vm):
        """UX-07: 空状态 clear 不抛且状态不变."""
        before = vm.state
        vm.clear_filter()
        assert vm.state == before

    def test_clear_filter_single_notification(self, vm):
        """UX-07: clear 仅触发一次订阅通知 (Mixin._set_state 单次)."""
        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))
        vm._set_state(filter_val_draft="10")
        snapshots.clear()
        vm.clear_filter()
        assert len(snapshots) == 1
        assert snapshots[0].filter_val == ""

    def test_set_table(self, vm):
        """set_table 替代直接属性写入(供 View 调用)。"""
        vm.set_table("daily_quotes")
        assert vm.state.current_table == "daily_quotes"

    def test_mark_tables_stale(self, vm):
        """mark_tables_stale 标记 tables_loaded=False(broadcast 消息触发)。"""
        vm._set_state(tables_loaded=True)
        vm.mark_tables_stale()
        assert vm.state.tables_loaded is False


class TestResolveSortCol:
    def test_valid_index(self, vm):
        vm._set_state(table_columns=("ts_code", "close", "open"), sort_col_index=1)
        result = vm._resolve_sort_col_name()
        assert result == "close"

    def test_none_index(self, vm):
        vm._set_state(table_columns=("ts_code", "close"), sort_col_index=None)
        result = vm._resolve_sort_col_name()
        assert result is None

    def test_out_of_range_index(self, vm):
        vm._set_state(table_columns=("ts_code", "close"), sort_col_index=5)
        result = vm._resolve_sort_col_name()
        assert result is None

    def test_empty_columns(self, vm):
        vm._set_state(table_columns=(), sort_col_index=0)
        result = vm._resolve_sort_col_name()
        assert result is None


class TestBuildFilters:
    def test_no_filter_returns_empty(self, vm):
        result = vm._build_filters()
        assert result == []

    def test_equal_filter(self, vm):
        vm._set_state(filter_col="ts_code", filter_op="=", filter_val="000001.SZ")
        result = vm._build_filters()
        assert result == [("ts_code", "=", "000001.SZ")]

    def test_like_filter(self, vm):
        vm._set_state(filter_col="ts_code", filter_op="LIKE", filter_val="000001")
        result = vm._build_filters()
        assert result == [("ts_code", "LIKE", "000001")]

    def test_range_filter_greater(self, vm):
        vm._set_state(filter_col="close", filter_op=">", filter_val="10.5")
        result = vm._build_filters()
        assert result == [("close", ">", "10.5")]

    def test_date_column_keeps_iso_format(self, vm):
        """D2-13: 日期列不再把 2025-01-15 剥成 20250115（与 DATE 列表示冲突）。"""
        vm._set_state(filter_col="trade_date", filter_op="=", filter_val="2025-01-15")
        result = vm._build_filters()
        assert result == [("trade_date", "=", "2025-01-15")]

    def test_non_date_column_no_conversion(self, vm):
        vm._set_state(filter_col="ts_code", filter_op="=", filter_val="000001.SZ")
        result = vm._build_filters()
        assert result == [("ts_code", "=", "000001.SZ")]

    def test_date_column_non_standard_format_no_conversion(self, vm):
        vm._set_state(filter_col="trade_date", filter_op="=", filter_val="not-a-date")
        result = vm._build_filters()
        # Non-standard format should still produce a filter (no crash)
        assert len(result) == 1


class TestFilterValidationFeedback:
    """D2-13: 非法筛选值给出可读校验提示，不落到裸 DB 异常分类。"""

    async def test_query_data_invalid_filter_sets_readable_error(self, vm, mock_db):
        vm._set_state(
            table_columns=("trade_date",),
            table_rows=(TableRow(values=("stale",)),),
            total_rows=99,
        )
        mock_db.get_table_count.side_effect = FilterValidationError(
            "Invalid filter value 'not-a-date' for column 'trade_date' (DATE), expected a YYYY-MM-DD date."
        )

        result = await vm.query_data()

        assert result.empty
        assert vm.state.error_message is not None
        assert vm.state.error_message.key == "data_filter_invalid"
        assert "trade_date" in vm.state.error_message.params["detail"]
        assert vm.state.total_rows == 0
        assert vm.state.table_rows == ()
        assert vm.state.is_loading is False

    async def test_query_count_invalid_filter_sets_readable_error(self, vm, mock_db):
        mock_db.get_table_count.side_effect = FilterValidationError(
            "Invalid filter value 'abc' for column 'close' (BIGINT), expected an integer."
        )

        result = await vm.query_count()

        assert result == 0
        assert vm.state.error_message is not None
        assert vm.state.error_message.key == "data_filter_invalid"

    async def test_export_data_invalid_filter_propagates(self, vm, mock_db):
        """导出失败不得返回空 DataFrame 冒充「无可导出数据」。"""
        mock_db.query_table.side_effect = FilterValidationError(
            "Invalid filter value 'abc' for column 'close' (BIGINT), expected an integer."
        )
        with pytest.raises(FilterValidationError, match="Invalid filter value"):
            await vm.export_data()


class TestNumericDetection:
    def test_int_real_float_detected(self, vm):
        schema = [
            {"name": "c_int", "type": "INTEGER"},
            {"name": "c_real", "type": "REAL"},
            {"name": "c_float", "type": "FLOAT"},
        ]
        result = vm._detect_numeric_cols(schema)
        assert result == {"c_int", "c_real", "c_float"}

    def test_double_numeric_decimal_detected(self, vm):
        schema = [
            {"name": "c_double", "type": "DOUBLE PRECISION"},
            {"name": "c_numeric", "type": "NUMERIC(10,2)"},
            {"name": "c_decimal", "type": "DECIMAL(10,2)"},
        ]
        result = vm._detect_numeric_cols(schema)
        assert result == {"c_double", "c_numeric", "c_decimal"}

    def test_text_varchar_excluded(self, vm):
        schema = [
            {"name": "c_text", "type": "TEXT"},
            {"name": "c_varchar", "type": "VARCHAR(50)"},
            {"name": "c_char", "type": "CHAR(10)"},
        ]
        result = vm._detect_numeric_cols(schema)
        assert result == set()

    def test_case_insensitive_type(self, vm):
        schema = [
            {"name": "c1", "type": "integer"},
            {"name": "c2", "type": "Float"},
            {"name": "c3", "type": "real"},
        ]
        result = vm._detect_numeric_cols(schema)
        assert result == {"c1", "c2", "c3"}


class TestUnsubscribeEdgeCase:
    def test_unsubscribe_when_already_removed_is_noop(self, vm):
        """对已移除的回调再次调用 unsubscribe 应安全无操作(分支 114->exit)。"""

        def cb(_s):
            pass

        unsubscribe = vm.subscribe(cb)
        unsubscribe()
        unsubscribe()  # 第二次调用,callback 已不在列表,不应抛异常


class TestDisposeEdgeCase:
    def test_dispose_when_db_already_none(self, vm):
        """dispose 时 _db 为 None 应安全跳过 close(分支 144->147)。"""
        vm._db = None
        vm.dispose()
        assert vm._disposed is True


class TestDisposedGuard:
    """disposed guard: _set_state/_notify 在 dispose 后不应修改 state 或调用 subscribers."""

    def test_set_state_after_dispose_is_noop(self, vm):
        """disposed 后 _set_state 不应修改 state."""
        vm.dispose()
        original_state = vm.state
        vm._set_state(tables_list=("should_not_appear",), current_page=99)
        assert vm.state == original_state

    def test_notify_after_dispose_is_noop(self, vm):
        """disposed 后 _notify 不应调用 subscribers."""
        received: list[DataExplorerState] = []
        vm.subscribe(lambda s: received.append(s))
        vm.dispose()
        vm._notify()
        assert received == []

    def test_dispose_does_not_notify_subscribers(self, vm):
        """dispose 中重置 state 不应触发 subscriber 回调 (不应通过 _set_state 触发 _notify)."""
        received: list[DataExplorerState] = []
        vm.subscribe(lambda s: received.append(s))
        vm.dispose()
        assert received == []

    def test_set_state_before_dispose_works_normally(self, vm):
        """disposed guard 不应影响 dispose 前的正常调用."""
        received: list[DataExplorerState] = []
        vm.subscribe(lambda s: received.append(s))
        vm._set_state(current_page=5)
        assert vm.state.current_page == 5
        assert len(received) == 1
        assert received[0].current_page == 5


class TestInitTablesSeverity:
    async def test_operational_error_sets_error_message(self, vm, mock_db):
        """operational 严重度异常(未知错误)设置 error_message,返回空列表。"""
        mock_db.get_all_tables.side_effect = RuntimeError("unknown boom")
        result = await vm.init_tables()
        assert result == []
        assert vm.state.error_message is not None

    async def test_system_error_propagates(self, vm, mock_db):
        """system 严重度异常(PermissionError)必须抛出,不被吞没。"""
        mock_db.get_all_tables.side_effect = PermissionError("denied")
        with pytest.raises(PermissionError):
            await vm.init_tables()


class TestLoadSchemaSeverity:
    async def test_recoverable_error_sets_error_message(self, vm, mock_db):
        """recoverable 严重度异常(timeout)设置 error_message,返回空列表。"""
        mock_db.get_table_schema.side_effect = RuntimeError("query timeout")
        result = await vm.load_table_schema("stock_basic")
        assert result == []
        assert vm.state.error_message is not None

    async def test_system_error_propagates(self, vm, mock_db):
        """system 严重度异常(PermissionError)必须抛出。"""
        mock_db.get_table_schema.side_effect = PermissionError("denied")
        with pytest.raises(PermissionError):
            await vm.load_table_schema("stock_basic")


class TestQueryDataSeverity:
    async def test_operational_error_sets_error_message(self, vm, mock_db):
        """operational 严重度异常设置 error_message,返回当前数据,finally 重置 is_loading。"""
        mock_db.get_table_count.side_effect = RuntimeError("unknown boom")
        result = await vm.query_data()
        assert result.empty
        assert vm.state.error_message is not None
        assert vm.state.is_loading is False

    async def test_recoverable_error_sets_error_message(self, vm, mock_db):
        """recoverable 严重度异常(timeout)设置 error_message,返回当前数据。"""
        mock_db.get_table_count.side_effect = RuntimeError("query timeout")
        result = await vm.query_data()
        assert result.empty
        assert vm.state.error_message is not None
        assert vm.state.is_loading is False

    async def test_system_error_propagates(self, vm, mock_db):
        """system 严重度异常(PermissionError)必须抛出,finally 仍重置 is_loading。"""
        mock_db.get_table_count.side_effect = PermissionError("denied")
        with pytest.raises(PermissionError):
            await vm.query_data()
        assert vm.state.is_loading is False


class TestQueryDataFailureComposition:
    """UIR-F13-002: 计数与读行一次性提交, 失败整次失败且不把旧结果/0 行当成功。"""

    async def test_count_ok_but_rows_fail_fails_whole_query(self, vm, mock_db):
        """count=10 成功但读行失败: 不写 total_rows=10, 清空旧行并发布可本地化错误。"""
        vm._set_state(
            table_columns=("ts_code",),
            table_rows=(TableRow(values=("stale",)),),
            total_rows=99,
        )
        mock_db.get_table_count.return_value = 10
        mock_db.query_table.side_effect = RuntimeError("query timeout")

        result = await vm.query_data()

        assert result.empty
        assert vm.state.total_rows == 0  # 不得把 10 行当作已加载成功
        assert vm.state.table_rows == ()  # 旧结果不得留在「失败」态
        assert vm.state.error_message is not None
        assert vm.state.error_message.key == "db_err_timeout"
        assert vm.state.is_loading is False

    async def test_count_failure_fails_whole_query_without_reading_rows(self, vm, mock_db):
        """计数失败即整次失败: 不再读行, 清空旧结果并发布错误。"""
        vm._set_state(
            table_columns=("ts_code",),
            table_rows=(TableRow(values=("stale",)),),
            total_rows=99,
        )
        mock_db.get_table_count.side_effect = RuntimeError("permission denied for table stock_basic")
        result = await vm.query_data()

        assert result.empty
        mock_db.query_table.assert_not_called()
        assert vm.state.error_message is not None
        assert vm.state.table_rows == ()  # 旧结果不得留在「失败」态
        assert vm.state.total_rows == 0

    async def test_empty_table_is_success_not_error(self, vm, mock_db):
        """合法空表 (count=0, 空 DataFrame) 保持成功语义, 不产生错误态。"""
        vm._set_state(table_columns=("ts_code",), error_message=Message("db_err_timeout", {}))
        mock_db.get_table_count.return_value = 0
        mock_db.query_table.return_value = pd.DataFrame()

        result = await vm.query_data()

        assert result.empty
        assert vm.state.total_rows == 0
        assert vm.state.table_rows == ()
        assert vm.state.error_message is None  # 成功查询清除了旧错误

    async def test_retry_success_clears_error_and_replaces_rows(self, vm, mock_db):
        """重试成功: 清除旧错误并写入新结果。"""
        vm._set_state(error_message=Message("db_err_timeout", {}), table_rows=())
        mock_db.get_table_count.return_value = 1
        mock_db.query_table.return_value = pd.DataFrame({"ts_code": ["000001.SZ"]})
        vm._set_state(table_columns=("ts_code",))

        result = await vm.query_data()

        assert len(result) == 1
        assert vm.state.error_message is None
        assert vm.state.total_rows == 1
        assert vm.state.table_rows[0].values == ("000001.SZ",)


class TestQueryCountSeverity:
    async def test_operational_error_returns_zero(self, vm, mock_db):
        """operational 严重度异常返回 0 并设置 error_message。"""
        mock_db.get_table_count.side_effect = RuntimeError("unknown boom")
        result = await vm.query_count()
        assert result == 0
        assert vm.state.error_message is not None

    async def test_recoverable_error_returns_zero(self, vm, mock_db):
        """recoverable 严重度异常(timeout)返回 0 并设置 error_message。"""
        mock_db.get_table_count.side_effect = RuntimeError("query timeout")
        result = await vm.query_count()
        assert result == 0
        assert vm.state.error_message is not None

    async def test_system_error_propagates(self, vm, mock_db):
        """system 严重度异常(PermissionError)必须抛出。"""
        mock_db.get_table_count.side_effect = PermissionError("denied")
        with pytest.raises(PermissionError):
            await vm.query_count()


class TestExportDataSeverity:
    async def test_operational_error_propagates(self, vm, mock_db):
        """UIR-F13-002: operational 异常必须向上传播, 不得返回空 DataFrame 冒充「无可导出数据」。"""
        mock_db.query_table.side_effect = RuntimeError("unknown boom")
        with pytest.raises(RuntimeError, match="unknown boom"):
            await vm.export_data()
        # 导出命令不改变表格区状态 (失败由 View toast 反馈)
        assert vm.state.error_message is None

    async def test_recoverable_error_propagates(self, vm, mock_db):
        """UIR-F13-002: recoverable 异常(timeout)同样向上传播。"""
        mock_db.query_table.side_effect = RuntimeError("query timeout")
        with pytest.raises(RuntimeError, match="query timeout"):
            await vm.export_data()
        assert vm.state.error_message is None

    async def test_system_error_propagates(self, vm, mock_db):
        """system 严重度异常(PermissionError)必须抛出。"""
        mock_db.query_table.side_effect = PermissionError("denied")
        with pytest.raises(PermissionError):
            await vm.export_data()


class TestExecuteSQLSeverity:
    async def test_operational_error_returns_error_dict(self, vm, mock_db):
        """operational 严重度异常返回 error dict,写入 state.sql_error,finally 重置 sql_is_executing。"""
        mock_db.execute_sql.side_effect = RuntimeError("unknown boom")
        result = await vm.execute_sql("SELECT 1")
        assert result["success"] is False
        assert result["error"] is not None
        assert vm.state.sql_is_executing is False
        # 声明式: error 写入 state (L771 合规)
        assert vm.state.sql_success is False
        assert vm.state.sql_error is not None

    async def test_system_error_propagates(self, vm, mock_db):
        """system 严重度异常(PermissionError)必须抛出,finally 仍重置 sql_is_executing。"""
        mock_db.execute_sql.side_effect = PermissionError("denied")
        with pytest.raises(PermissionError):
            await vm.execute_sql("SELECT 1")
        assert vm.state.sql_is_executing is False


class _GatedDB:
    """可控完成顺序的假 DB: 按表名 gate 挂起 schema/count, 用于模拟乱序返回。"""

    def __init__(self) -> None:
        self.schema_gates: dict[str, asyncio.Event] = {}
        self.count_gates: dict[str, asyncio.Event] = {}
        self.closed = False

    async def get_table_schema(self, table_name: str):
        gate = self.schema_gates.get(table_name)
        if gate is not None:
            await gate.wait()
        return [{"name": f"{table_name}_col", "type": "TEXT"}]

    async def get_table_count(self, tbl, filters):
        gate = self.count_gates.get(tbl)
        if gate is not None:
            await gate.wait()
        return 1

    async def query_table(self, tbl, page, page_size, filters, sort, asc):
        return pd.DataFrame({f"{tbl}_col": [tbl]})

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def gated_db():
    return _GatedDB()


@pytest.fixture
def gated_tp():
    """ThreadPoolManager mock: 真跑 async 假 DB, 便于用 Event 控制完成顺序。"""
    tp = MagicMock()

    async def _run_async(task_type, func, *args, **kwargs):
        result = func() if isinstance(func, functools.partial) else func(*args, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result

    tp.run_async = AsyncMock(side_effect=_run_async)
    return tp


class TestTableGenerationGuard:
    """M-UI-16 复核: 切表代次 — 旧表晚到的 schema/数据不得覆盖新表状态."""

    async def test_stale_schema_does_not_overwrite_new_table_columns(self, gated_db, gated_tp):
        """A→B 乱序返回: A 的 schema 晚于 B 返回时不得覆盖 B 的列头."""
        vm = DataExplorerViewModel(db_manager=gated_db, thread_pool=gated_tp)
        gated_db.schema_gates["stock_basic"] = asyncio.Event()
        gated_db.schema_gates["daily_quotes"] = asyncio.Event()

        stale = asyncio.create_task(vm.load_table_schema("stock_basic"))
        await asyncio.sleep(0)
        vm.set_table("daily_quotes")
        fresh = asyncio.create_task(vm.load_table_schema("daily_quotes"))
        await asyncio.sleep(0)

        # 新表先返回, 旧表后返回
        gated_db.schema_gates["daily_quotes"].set()
        await asyncio.sleep(0)
        gated_db.schema_gates["stock_basic"].set()
        await asyncio.gather(stale, fresh)

        assert vm.state.current_table == "daily_quotes"
        assert vm.state.table_columns == ("daily_quotes_col",)

    async def test_stale_schema_error_does_not_pollute_new_table(self, gated_db, gated_tp):
        """旧代次 schema 失败不得在新表上留下 error_message."""
        vm = DataExplorerViewModel(db_manager=gated_db, thread_pool=gated_tp)
        gate = asyncio.Event()
        original_schema = gated_db.get_table_schema

        async def _conditional_schema(table_name: str):
            # 仅旧表挂起后失败, 新表正常返回 — 否则新表也会被 gate 阻塞而死锁
            if table_name == "stock_basic":
                await gate.wait()
                raise RuntimeError("stale schema boom")
            return await original_schema(table_name)

        gated_db.get_table_schema = _conditional_schema  # type: ignore[method-assign]  # 假 DB 局部替换以模拟旧代次失败

        stale = asyncio.create_task(vm.load_table_schema("stock_basic"))
        await asyncio.sleep(0)
        vm.set_table("daily_quotes")
        await vm.load_table_schema("daily_quotes")
        gate.set()
        await stale

        assert vm.state.table_columns == ("daily_quotes_col",)
        assert vm.state.error_message is None

    async def test_stale_query_result_not_written_after_switch(self, gated_db, gated_tp):
        """A 的查询在切到 B 后返回: 不得把 A 的数据写进 B 的状态."""
        vm = DataExplorerViewModel(db_manager=gated_db, thread_pool=gated_tp)
        await vm.load_table_schema("stock_basic")
        gated_db.count_gates["stock_basic"] = asyncio.Event()

        stale = asyncio.create_task(vm.query_data())
        await asyncio.sleep(0)
        vm.set_table("daily_quotes")
        vm.reset_table_state()
        await vm.load_table_schema("daily_quotes")
        await vm.query_data()

        gated_db.count_gates["stock_basic"].set()
        await stale

        assert vm.state.current_table == "daily_quotes"
        assert vm.state.table_columns == ("daily_quotes_col",)
        assert [row.values for row in vm.state.table_rows] == [("daily_quotes",)]

    async def test_new_generation_query_not_blocked_by_stale_loading(self, gated_db, gated_tp):
        """旧代次仍持有 is_loading 时, 切表后的新代次查询不得被静默丢弃."""
        vm = DataExplorerViewModel(db_manager=gated_db, thread_pool=gated_tp)
        gated_db.count_gates["stock_basic"] = asyncio.Event()

        stale = asyncio.create_task(vm.query_data())
        await asyncio.sleep(0)
        assert vm.state.is_loading is True

        vm.set_table("daily_quotes")
        await vm.load_table_schema("daily_quotes")
        df = await vm.query_data()

        assert not df.empty
        assert [row.values for row in vm.state.table_rows] == [("daily_quotes",)]

        gated_db.count_gates["stock_basic"].set()
        await stale
        assert vm.state.is_loading is False
        assert [row.values for row in vm.state.table_rows] == [("daily_quotes",)]

    async def test_stale_query_does_not_clear_new_generation_loading(self, gated_db, gated_tp):
        """旧代次查询收尾不得关闭新代次查询的 is_loading."""
        vm = DataExplorerViewModel(db_manager=gated_db, thread_pool=gated_tp)
        gated_db.count_gates["stock_basic"] = asyncio.Event()
        gated_db.count_gates["daily_quotes"] = asyncio.Event()

        stale = asyncio.create_task(vm.query_data())
        await asyncio.sleep(0)
        vm.set_table("daily_quotes")
        await vm.load_table_schema("daily_quotes")
        fresh = asyncio.create_task(vm.query_data())
        await asyncio.sleep(0)
        assert vm.state.is_loading is True

        gated_db.count_gates["stock_basic"].set()
        await stale
        assert vm.state.is_loading is True

        gated_db.count_gates["daily_quotes"].set()
        await fresh
        assert vm.state.is_loading is False


class _GatedSqlDB:
    """可控完成顺序的假 DB: execute_sql 按 SQL 文本 gate 挂起, 用于模拟乱序返回。"""

    def __init__(self) -> None:
        self.gates: dict[str, asyncio.Event] = {}
        self.results: dict[str, Any] = {}
        self.closed = False

    async def execute_sql(self, sql: str):
        gate = self.gates.get(sql)
        if gate is not None:
            await gate.wait()
        result = self.results.get(sql)
        if isinstance(result, BaseException):
            raise result
        if result is None:
            return {"success": True, "data": pd.DataFrame(), "error": None}
        return result

    def close(self) -> None:
        self.closed = True


class TestSqlGenerationGuard:
    """D09-07: SQL 控制台并发/乱序回执 — 仅最新代次可写回 state 与执行态."""

    async def test_stale_slow_query_does_not_overwrite_newer_result(self, gated_tp):
        """慢查询 A 晚于 B 返回: 不得覆盖 B 的结果 (返回值仍是 A 自己的结果)."""
        db = _GatedSqlDB()
        db.gates["SELECT slow"] = asyncio.Event()
        db.results["SELECT slow"] = {"success": True, "data": pd.DataFrame({"slow": [1]}), "error": None}
        db.results["SELECT fast"] = {"success": True, "data": pd.DataFrame({"fast": [1, 2]}), "error": None}
        vm = DataExplorerViewModel(db_manager=db, thread_pool=gated_tp)

        slow = asyncio.create_task(vm.execute_sql("SELECT slow"))
        await asyncio.sleep(0)
        fast_result = await vm.execute_sql("SELECT fast")
        assert vm.state.sql_result_columns == ("fast",)

        db.gates["SELECT slow"].set()
        slow_result = await slow

        assert fast_result["success"] is True
        assert slow_result["success"] is True  # 返回值契约不变: 调用方仍拿到自己查询的结果
        assert vm.state.sql_success is True
        assert vm.state.sql_result_columns == ("fast",)
        assert [row.values for row in vm.state.sql_result_rows] == [(1,), (2,)]

    async def test_first_finisher_does_not_reset_executing_flag(self, gated_tp):
        """先完成者不得提前复位 sql_is_executing: B 仍在途为 True, B 结束后为 False."""
        db = _GatedSqlDB()
        db.gates["SELECT a"] = asyncio.Event()
        db.gates["SELECT b"] = asyncio.Event()
        db.results["SELECT a"] = {"success": True, "data": pd.DataFrame({"a": [1]}), "error": None}
        db.results["SELECT b"] = {"success": True, "data": pd.DataFrame({"b": [2]}), "error": None}
        vm = DataExplorerViewModel(db_manager=db, thread_pool=gated_tp)

        first = asyncio.create_task(vm.execute_sql("SELECT a"))
        await asyncio.sleep(0)
        second = asyncio.create_task(vm.execute_sql("SELECT b"))
        await asyncio.sleep(0)
        assert vm.state.sql_is_executing is True

        db.gates["SELECT a"].set()  # 先发者先完成
        await first
        assert vm.state.sql_is_executing is True  # 后发查询仍在途, 不得提前复位

        db.gates["SELECT b"].set()
        await second
        assert vm.state.sql_is_executing is False
        assert vm.state.sql_result_columns == ("b",)

    async def test_late_result_after_dispose_does_not_write_state(self, gated_tp):
        """dispose 后迟到的回执不得写 state (返回值契约不变)."""
        db = _GatedSqlDB()
        db.gates["SELECT late"] = asyncio.Event()
        db.results["SELECT late"] = {"success": True, "data": pd.DataFrame({"late": [1]}), "error": None}
        vm = DataExplorerViewModel(db_manager=db, thread_pool=gated_tp)

        task = asyncio.create_task(vm.execute_sql("SELECT late"))
        await asyncio.sleep(0)
        vm.dispose()
        db.gates["SELECT late"].set()
        result = await task

        assert result["success"] is True
        assert vm.state.sql_success is False
        assert vm.state.sql_result_columns == ()
        assert vm.state.sql_result_rows == ()
        assert vm.state.sql_is_executing is False

    async def test_stale_error_result_does_not_clobber_newer_success(self, gated_tp):
        """旧代次的失败回执不得把新查询的成功态改成错误态."""
        db = _GatedSqlDB()
        db.gates["SELECT boom"] = asyncio.Event()
        db.results["SELECT boom"] = RuntimeError("stale boom")
        db.results["SELECT ok"] = {"success": True, "data": pd.DataFrame({"ok": [1]}), "error": None}
        vm = DataExplorerViewModel(db_manager=db, thread_pool=gated_tp)

        stale = asyncio.create_task(vm.execute_sql("SELECT boom"))
        await asyncio.sleep(0)
        await vm.execute_sql("SELECT ok")
        db.gates["SELECT boom"].set()
        stale_result = await stale

        assert stale_result["success"] is False
        assert stale_result["error"] is not None
        assert vm.state.sql_success is True
        assert vm.state.sql_error is None
        assert vm.state.sql_result_columns == ("ok",)
        assert vm.state.sql_is_executing is False

    async def test_single_query_contract_unchanged(self, vm, mock_db):
        """单次查询契约不回归: 返回 {success,data,error} 原样透传且执行态复位."""
        expected = {"success": True, "data": pd.DataFrame({"a": [1]}), "error": None}
        mock_db.execute_sql.return_value = expected

        result = await vm.execute_sql("SELECT 1")

        assert set(result) == {"success", "data", "error"}
        assert result is expected
        assert vm.state.sql_is_executing is False
        assert vm.state.sql_success is True
        assert vm.state.sql_result_columns == ("a",)


class TestWriteCsv:
    async def test_write_csv_neutralizes_text_and_uses_io_pool(self, vm, mock_tp, tmp_path):
        """write_csv: 公式前缀文本加 '，数值保持数值字面量，落盘走 IO 线程池 (R16)."""
        df = pd.DataFrame({"note": ["=CMD|' /C calc'!A0", "+1+1", "@SUM(A1)", "正常", -1.5]})
        filepath = str(tmp_path / "data.csv")
        await vm.write_csv(df, filepath)
        assert mock_tp.run_async.call_args[0][0] is TaskType.IO
        with open(filepath, encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        assert rows[0] == ["note"]
        assert [row[0] for row in rows[1:]] == [
            "'=CMD|' /C calc'!A0",
            "'+1+1",
            "'@SUM(A1)",
            "正常",
            "-1.5",
        ]

    async def test_cancelled_error_propagates(self, vm, mock_tp):
        """R2: CancelledError 必须重新 raise, 不可吞没."""
        mock_tp.run_async = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await vm.write_csv(pd.DataFrame({"A": [1]}), "/tmp/test.csv")


class TestWriteExcel:
    async def test_write_excel_writes_text_cells_as_strings_and_uses_io_pool(self, vm, mock_tp, tmp_path):
        """write_excel: 文本单元格 data_type='s' 且 number_format='@'，落盘走 IO 线程池 (R16)."""
        df = pd.DataFrame({"ai_reason": ["=SUM(A1)", "-1+1", "正常"], "pct_chg": [-1.5, 2.0, -0.25]})
        filepath = str(tmp_path / "data.xlsx")
        await vm.write_excel(df, filepath)
        assert mock_tp.run_async.call_args[0][0] is TaskType.IO
        sheet = load_workbook(filepath).worksheets[0]
        assert sheet["A2"].value == "=SUM(A1)"
        assert sheet["A2"].data_type == "s"  # 不被推断为公式
        assert sheet["A2"].number_format == "@"
        assert sheet["B2"].value == -1.5
        assert sheet["B2"].data_type == "n"  # 真实负值保持数值
        assert [cell.coordinate for row in sheet.iter_rows() for cell in row if cell.data_type == "f"] == []

    async def test_cancelled_error_propagates(self, vm, mock_tp):
        """R2: CancelledError 必须重新 raise, 不可吞没."""
        mock_tp.run_async = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await vm.write_excel(pd.DataFrame({"A": [1]}), "/tmp/test.xlsx")

    async def test_success_returns_none(self, vm, mock_tp, tmp_path):
        """成功路径返回 None, 与 write_csv 一致."""
        result = await vm.write_excel(pd.DataFrame({"A": [1]}), str(tmp_path / "test.xlsx"))
        assert result is None


class TestExportDataBytes:
    """export_data_bytes: Web FilePicker src_bytes 序列化 (ADD-UI-001, R16)."""

    async def test_csv_returns_utf8_sig_bytes_and_neutralizes_text(self, vm, mock_tp):
        """CSV: CPU 线程池序列化，返回带 UTF-8 BOM 的 bytes，公式前缀已中和."""
        df = pd.DataFrame({"name": ["=SUM(A1)", "中文"], "value": [-1.5, 2.0]})
        result = await vm.export_data_bytes(df, "csv")
        assert result.startswith(b"\xef\xbb\xbf")
        rows = list(csv.reader(io.StringIO(result.decode("utf-8-sig"), newline="")))
        assert rows[0] == ["name", "value"]
        assert rows[1] == ["'=SUM(A1)", "-1.5"]
        assert rows[2] == ["中文", "2.0"]
        call_args = mock_tp.run_async.call_args
        assert call_args[0][0] is TaskType.CPU
        assert call_args[0][1] is _csv_bytes

    async def test_xlsx_returns_zip_bytes_with_string_text_cells(self, vm, mock_tp):
        """Excel: CPU 线程池序列化，返回 ZIP magic 开头的 xlsx bytes，文本单元格为字符串."""
        df = pd.DataFrame({"text": ["=SUM(A1)"], "num": [2]})
        result = await vm.export_data_bytes(df, "xlsx")
        assert result[:2] == b"PK"
        sheet = load_workbook(io.BytesIO(result)).worksheets[0]
        assert sheet["A2"].value == "=SUM(A1)"
        assert sheet["A2"].data_type == "s"
        assert sheet["B2"].value == 2
        call_args = mock_tp.run_async.call_args
        assert call_args[0][0] is TaskType.CPU
        assert call_args[0][1] is _xlsx_bytes

    async def test_serialization_error_propagates(self, vm, mock_tp):
        """序列化失败必须传播, 由 View 提示导出失败 (不得静默返回空 bytes)."""
        mock_tp.run_async = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            await vm.export_data_bytes(pd.DataFrame({"A": [1]}), "csv")

    async def test_cancelled_error_propagates(self, vm, mock_tp):
        """R2: CancelledError 必须重新 raise, 不可吞没."""
        mock_tp.run_async = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await vm.export_data_bytes(pd.DataFrame({"A": [1]}), "csv")


class TestLoadDataFreshness:
    """Phase 6.4 FR-UX-006: load_data_freshness 分支覆盖。"""

    async def test_disposed_returns_none(self, vm):
        """dispose 后调用直接 return, state 不变(data_latest_date 仍 "")。"""
        vm.dispose()
        await vm.load_data_freshness()
        assert vm.state.data_latest_date == ""
        assert vm.state.data_lag_days == 0

    async def test_raw_empty_sets_empty_state(self, vm, mock_db):
        """raw 为 None/空字符串: 设置 data_latest_date="" 且 data_lag_days=0。"""
        mock_db.get_latest_trade_date.return_value = None
        await vm.load_data_freshness()
        assert vm.state.data_latest_date == ""
        assert vm.state.data_lag_days == 0

    async def test_raw_yyyymmdd_8digits(self, vm, mock_db):
        """raw="20250728"(8位数字): 格式化 2025-07-28 + 计算 lag。"""
        import datetime as _dt

        latest_fixed = _dt.date(2025, 7, 28)
        expected_lag = max(0, (get_now().date() - latest_fixed).days)

        mock_db.get_latest_trade_date.return_value = "20250728"
        await vm.load_data_freshness()
        assert vm.state.data_latest_date == "2025-07-28"
        assert vm.state.data_lag_days == expected_lag

    async def test_raw_already_yyyy_mm_dd(self, vm, mock_db):
        """raw="2025-07-28"(已格式化): 走 else 分支 + 计算 lag。"""
        import datetime as _dt

        latest_fixed = _dt.date(2025, 7, 28)
        expected_lag = max(0, (get_now().date() - latest_fixed).days)

        mock_db.get_latest_trade_date.return_value = "2025-07-28"
        await vm.load_data_freshness()
        assert vm.state.data_latest_date == "2025-07-28"
        assert vm.state.data_lag_days == expected_lag

    async def test_raw_invalid_format_catches_valueerror(self, vm, mock_db):
        """raw 非日期格式: strptime ValueError -> state 保留原始字符串, lag=0。"""
        mock_db.get_latest_trade_date.return_value = "not_a_date_2025"
        await vm.load_data_freshness()
        assert vm.state.data_latest_date == "not_a_date_2025"
        assert vm.state.data_lag_days == 0

    async def test_cancelled_error_propagates(self, vm, mock_db):
        """R2: CancelledError 必须重新 raise, 不可吞没。"""
        mock_db.get_latest_trade_date.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await vm.load_data_freshness()

    async def test_exception_just_logs_no_raise(self, vm, mock_db):
        """非致命异常: 仅记录日志, 不抛异常, state 保持默认。"""
        mock_db.get_latest_trade_date.side_effect = RuntimeError("boom")
        await vm.load_data_freshness()
        assert vm.state.data_latest_date == ""
        assert vm.state.data_lag_days == 0


class TestDfToTableRowsVectorized:
    """PRF-09: _df_to_table_rows 由 iterrows 改写为 to_numpy 后保持等价输出。"""

    def test_columns_key_equals_df_columns(self) -> None:
        df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
        rows = _df_to_table_rows(df, ("a", "b"))
        assert [r.values for r in rows] == [(1, "x"), (2, "y")]

    def test_missing_column_pads_none(self) -> None:
        """columns 含 df 没有的列时, 该列补 None (保持 row.get 缺列语义)。"""
        df = pd.DataFrame({"a": [1]})
        rows = _df_to_table_rows(df, ("a", "b"))
        assert [r.values for r in rows] == [(1, None)]

    def test_column_order_follows_columns(self) -> None:
        """输出列序按 columns 而非 df 内部顺序。"""
        df = pd.DataFrame({"a": [1], "b": [2]})
        rows = _df_to_table_rows(df, ("b", "a"))
        assert [r.values for r in rows] == [(2, 1)]

    def test_null_and_date_cells_preserved(self) -> None:
        """NaN / datetime / NaT 单元格保持原值透传 (不塌缩为 None 时保持 object 语义)。"""
        import datetime as _dt

        df = pd.DataFrame({"d": [_dt.date(2025, 1, 1), None], "v": [1.5, float("nan")]})
        rows = _df_to_table_rows(df, ("d", "v"))
        assert rows[0].values == (_dt.date(2025, 1, 1), 1.5)
        assert rows[1].values[0] is None
        assert isinstance(rows[1].values[1], float) and pd.isna(rows[1].values[1])

    def test_nullable_pandas_na_and_nat_handling(self) -> None:
        """ExtensionArray (<NA>/NaT) 与多种缺失值透传保持一致。"""
        df = pd.DataFrame(
            {
                "int_na": pd.Series([1, None], dtype="Int64"),
                "str_na": pd.Series(["hello", None], dtype="string"),
            }
        )
        rows = _df_to_table_rows(df, ("int_na", "str_na"))
        assert len(rows) == 2
        assert rows[0].values == (1, "hello")
        assert pd.isna(rows[1].values[0]) and pd.isna(rows[1].values[1])


class TestSqlResultToStateFieldsVectorized:
    """PRF-09: _sql_result_to_state_fields 由 iterrows 改写为 itertuples 后保持等价输出。"""

    def test_rows_match_data_iteration(self) -> None:
        data = pd.DataFrame({"c1": [1, 2], "c2": ["a", "b"]})
        fields = _sql_result_to_state_fields({"success": True, "data": data, "error": None})
        assert fields["sql_result_columns"] == ("c1", "c2")
        assert [r.values for r in fields["sql_result_rows"]] == [(1, "a"), (2, "b")]

    def test_empty_data_returns_empty_rows(self) -> None:
        """空 DataFrame 走空分支: columns/rows 均返回空 (与 iterrows 版本一致)。"""
        data = pd.DataFrame(columns=["c1", "c2"])
        fields = _sql_result_to_state_fields({"success": True, "data": data, "error": None})
        assert fields["sql_result_columns"] == ()
        assert fields["sql_result_rows"] == ()

    def test_none_data_returns_empty(self) -> None:
        fields = _sql_result_to_state_fields({"success": False, "data": None, "error": "err"})
        assert fields["sql_result_columns"] == ()
        assert fields["sql_result_rows"] == ()
        assert fields["sql_error"] == "err"
