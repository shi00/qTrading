# pyright: reportArgumentType=false, reportOptionalSubscript=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）, Optional 下标访问。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import datetime
import inspect
import logging
import math
import pytest
from contextlib import ExitStack
from typing import cast, Any
from unittest.mock import patch, MagicMock, AsyncMock
import pandas as pd
import numpy as np
import sqlalchemy as sa
from decimal import Decimal
from sqlalchemy import Date
from sqlalchemy.exc import DBAPIError

from data.persistence.daos.base_dao import (
    BaseDao,
    EngineDisposedError,
    DatabaseQueryError,
    MaintenanceBarrier,
    MaintenanceGenerationChangedError,
    _build_df_normalized,
    _normalize_records_frame,
)
from data.persistence.write_quality import WriteQuality

pytestmark = pytest.mark.unit


def _setup_mock_engine_connect(mock_conn):
    mock_engine = MagicMock()
    mock_engine.connect.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_engine.connect.return_value.__aexit__ = AsyncMock(return_value=False)
    return mock_engine


def _setup_mock_engine_begin(mock_conn):
    mock_engine = MagicMock()
    mock_engine.begin.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    return mock_engine


class TestBaseDaoPrepareDataParams:
    """_prepare_data_params 转换行为覆盖（review07-G2：同类用例参数化合并，保留原断言强度）。"""

    @pytest.mark.parametrize(
        ("df", "expected"),
        [
            (None, None),
            (pd.DataFrame(), None),
            (pd.DataFrame({"col1": [1, 2, 3]}), [[1], [2], [3]]),
        ],
        ids=["none_df", "empty_df", "multiple_rows"],
    )
    def test_frame_shape_and_null(self, df, expected):
        result = BaseDao._prepare_data_params(df, ["col1"])
        if expected is None:
            assert result is None
        else:
            assert result is not None
            assert [list(r) for r in result] == expected

    def test_missing_cols_filled_with_none(self):
        df = pd.DataFrame({"col1": [1]})
        result = BaseDao._prepare_data_params(df, ["col1", "col2"])
        assert result is not None
        assert len(result) == 1
        assert result[0][1] is None

    @pytest.mark.parametrize(
        ("value", "expected_value", "expected_type"),
        [
            (np.int64(42), 42, int),
            (np.float64(3.14), 3.14, float),
            (np.bool_(True), True, bool),
        ],
        ids=["numpy_int", "numpy_float", "numpy_bool"],
    )
    def test_numpy_scalar_conversion(self, value, expected_value, expected_type):
        df = pd.DataFrame({"col1": [value]})
        result = BaseDao._prepare_data_params(df, ["col1"])
        assert result[0][0] == expected_value
        assert isinstance(result[0][0], expected_type)

    def test_nan_to_none(self):
        df = pd.DataFrame({"col1": [float("nan")]})
        result = BaseDao._prepare_data_params(df, ["col1"])
        assert result[0][0] is None

    def test_none_value_stays_none(self):
        df = pd.DataFrame({"col1": [None]})
        result = BaseDao._prepare_data_params(df, ["col1"])
        assert result[0][0] is None

    def test_timestamp_conversion(self):
        df = pd.DataFrame({"col1": [pd.Timestamp("2024-06-15")]})
        result = BaseDao._prepare_data_params(df, ["col1"])
        assert isinstance(result[0][0], datetime.datetime)

    def test_multiple_rows(self):
        df = pd.DataFrame({"col1": [1, 2, 3]})
        result = BaseDao._prepare_data_params(df, ["col1"])
        assert len(result) == 3


class TestBaseDaoQuoteColumns:
    def test_single_column(self):
        result = BaseDao._quote_columns(["col1"])
        assert result == '"col1"'

    def test_multiple_columns(self):
        result = BaseDao._quote_columns(["col1", "col2"])
        assert result == '"col1","col2"'

    def test_reserved_word(self):
        result = BaseDao._quote_columns(["date"])
        assert result == '"date"'

    def test_double_quote_in_column_name_escaped(self):
        result = BaseDao._quote_columns(['col"; DROP TABLE foo;--'])
        assert result == '"col""; DROP TABLE foo;--"'

    def test_normal_column_unaffected_by_escaping(self):
        result = BaseDao._quote_columns(["trade_date", "ts_code"])
        assert result == '"trade_date","ts_code"'


class TestBaseDaoInit:
    def test_engine_stored(self):
        engine = MagicMock()
        dao = BaseDao(engine)
        assert dao.engine is engine


class TestBaseDaoConvertParam:
    def test_none(self):
        dao = BaseDao(MagicMock())
        assert dao._convert_param_for_asyncpg(None) is None

    def test_string(self):
        dao = BaseDao(MagicMock())
        assert dao._convert_param_for_asyncpg("hello") == "hello"

    def test_int(self):
        dao = BaseDao(MagicMock())
        assert dao._convert_param_for_asyncpg(42) == 42

    def test_float(self):
        dao = BaseDao(MagicMock())
        assert dao._convert_param_for_asyncpg(3.14) == 3.14

    def test_date(self):
        import datetime

        dao = BaseDao(MagicMock())
        d = datetime.date(2024, 6, 15)
        result = dao._convert_param_for_asyncpg(d)
        assert result == d


class TestBaseDaoWriteDb:
    @pytest.mark.asyncio
    async def test_engine_none_raises(self):
        dao = BaseDao(None)
        with pytest.raises(RuntimeError, match="Engine not initialized"):
            await dao._write_db("SELECT 1")

    @pytest.mark.asyncio
    async def test_registers_drain_counter_for_own_transaction(self):
        """D02-02: 非共享连接单语句写入在事务存续期间必须登记排空计数。

        未登记时 ``_enter_maintenance()`` 见 ``_active == 0`` 直接 DROP SCHEMA / dispose
        引擎，与在途写事务碰撞（维护窗口与写入互斥失效）。
        """

        barrier = MaintenanceBarrier()
        drains: list[bool] = []

        class _BeginCM:
            async def __aenter__(self):
                # 事务存续期间：维护窗口不得判定为已排空
                drains.append(await barrier.wait_drained(0.01))
                return AsyncMock()

            async def __aexit__(self, *exc):
                return False

        mock_engine = MagicMock()
        mock_engine.begin = MagicMock(side_effect=lambda: _BeginCM())
        dao = BaseDao(mock_engine)

        with patch.object(BaseDao, "_get_maintenance_barrier", return_value=barrier):
            assert await dao._write_db("UPDATE t SET x = 1") == 1

        assert drains == [False], "事务存续期间必须处于在途状态"
        assert await barrier.wait_drained(0.01) is True, "事务结束后排空计数必须回收"

    @pytest.mark.asyncio
    async def test_shared_conn_does_not_wait_for_maintenance_event(self):
        """D02-02: 共享事务连接分支禁止等待维护事件（外层事务已持屏障，重复等待会互等死锁）。"""

        mock_conn = AsyncMock()
        dao = BaseDao(MagicMock())
        maint_event = asyncio.Event()
        maint_event.clear()  # 模拟维护窗口进行中

        with patch.object(BaseDao, "_get_maintenance_event", return_value=maint_event):
            # 若共享连接分支仍等待维护事件，这里会永久阻塞
            assert await asyncio.wait_for(dao._write_db("UPDATE t SET x = 1", conn=mock_conn), timeout=1.0) == 1

        mock_conn.exec_driver_sql.assert_awaited_once()


class TestBaseDaoMaintenanceEvent:
    @pytest.mark.asyncio
    async def test_get_maintenance_event(self):
        evt = BaseDao._get_maintenance_event()
        assert evt is not None


class TestBaseDaoConvertParamForAsyncpg:
    def test_none(self):
        assert BaseDao._convert_param_for_asyncpg(None) is None

    def test_yyyymmdd_string(self):
        # DAT-26: 8 位纯数字串不再被 _convert_param_for_asyncpg 猜测为日期，
        # 原样透传（调用方须在 DAO 边界用 _to_db_date 显式转换）。
        result = BaseDao._convert_param_for_asyncpg("20240615")
        assert result == "20240615"

    @pytest.mark.parametrize(
        "value",
        ["2026-04-29", "2026/04/29", "2026-04-29T08:30:00", "2024-06-15", "2024/06/15"],
    )
    def test_date_shaped_text_stays_str(self, value):
        """D03-F03: 通用绑定层不得按外观把合法文本改写成 date（TEXT 列契约）。"""
        assert BaseDao._convert_param_for_asyncpg(value) == value

    def test_datetime_object_preserves_time(self):
        """D03-F03: DateTime 入口传入 datetime 时原样透传，保留时分秒（不截断为 date）。"""
        dt = datetime.datetime(2026, 4, 29, 8, 30, 15)
        result = BaseDao._convert_param_for_asyncpg(dt)
        assert result == dt
        assert result.hour == 8 and result.minute == 30 and result.second == 15

    def test_non_date_string(self):
        result = BaseDao._convert_param_for_asyncpg("hello")
        assert result == "hello"

    def test_int_value(self):
        result = BaseDao._convert_param_for_asyncpg(42)
        assert result == 42

    def test_date_object(self):
        d = datetime.date(2024, 6, 15)
        result = BaseDao._convert_param_for_asyncpg(d)
        assert result == d

    def test_invalid_date_string(self):
        result = BaseDao._convert_param_for_asyncpg("99999999")
        assert result == "99999999"

    def test_short_digit_string(self):
        result = BaseDao._convert_param_for_asyncpg("1234567")
        assert result == "1234567"


class TestBaseDaoToDbDate:
    """DAT-26: _to_db_date 在 DAO 边界显式规范化日期形参。"""

    def test_none(self):
        assert BaseDao._to_db_date(None) is None

    def test_date_object_unchanged(self):
        d = datetime.date(2024, 6, 15)
        assert BaseDao._to_db_date(d) is d

    def test_datetime_to_date(self):
        dt = datetime.datetime(2024, 6, 15, 10, 30, 0)
        assert BaseDao._to_db_date(dt) == datetime.date(2024, 6, 15)

    def test_yyyymmdd_string(self):
        assert BaseDao._to_db_date("20240615") == datetime.date(2024, 6, 15)

    def test_iso_string(self):
        assert BaseDao._to_db_date("2024-06-15") == datetime.date(2024, 6, 15)

    def test_non_date_string_passthrough(self):
        assert BaseDao._to_db_date("hello") == "hello"

    def test_invalid_digits_passthrough(self):
        # 无法解析为合法日期时原样透传，交由 DB 报错，不静默猜测
        assert BaseDao._to_db_date("99999999") == "99999999"


class TestBaseDaoReadDb:
    @pytest.mark.asyncio
    async def test_engine_none_raises(self):
        dao = BaseDao(None)
        with pytest.raises(RuntimeError, match="Engine not initialized"):
            await dao._read_db("SELECT 1")

    @pytest.mark.asyncio
    async def test_read_success(self):
        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [(1, "test")]
        mock_result.keys.return_value = ["id", "name"]
        mock_conn.exec_driver_sql.return_value = mock_result
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = None
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=pd.DataFrame([(1, "test")], columns=["id", "name"]))
            result = await dao._read_db("SELECT * FROM t")
            assert isinstance(result, pd.DataFrame)

    @pytest.mark.asyncio
    async def test_read_db_uses_build_df_normalized(self):
        """DAT-10/11: _read_db 经 _build_df_normalized 构造 DataFrame（Decimal 归一化）。"""
        from decimal import Decimal

        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [(Decimal("1.5"), "000001")]
        mock_result.keys.return_value = ["price", "code"]
        mock_conn.exec_driver_sql.return_value = mock_result
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = None
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            normalized = _build_df_normalized([(Decimal("1.5"), "000001")], ["price", "code"])
            mock_tpm_instance.run_async = AsyncMock(return_value=normalized)
            result = await dao._read_db("SELECT * FROM t")
            # ThreadPoolManager.run_async 的第二参是 _build_df_normalized（首参为 TaskType.CPU）
            args, _kwargs = mock_tpm_instance.run_async.call_args
            assert args[1] is _build_df_normalized
            # 返回值已归一化：Decimal → float64
            assert result["price"].dtype == "float64"
            assert result["code"].dtype != "float64"

    def test_build_df_normalized_converts_decimal(self):
        """_build_df_normalized 将 Decimal 列归一化为 float64，字符串列不动。"""
        from decimal import Decimal

        df = _build_df_normalized(
            [(Decimal("10.5"), "000001"), (Decimal("20.25"), "000002")],
            ["price", "code"],
        )
        assert df["price"].dtype == "float64"
        assert df["price"].iloc[0] == 10.5
        assert pd.api.types.is_string_dtype(df["code"])


class TestSlowQueryThresholdConstants:
    """Q-P2-7 / review05-E18: Slow query thresholds should live in a single
    authoritative source (PerfThreshold), not hardcoded magic numbers or a
    parallel constant system in base_dao."""

    def test_dao_thresholds_defined_in_perf_threshold(self):
        from utils.log_decorators import PerfThreshold

        assert PerfThreshold.DAO_READ_MS == 500
        assert PerfThreshold.DAO_WRITE_MS == 2000
        assert PerfThreshold.DAO_UPSERT_MS == 20000

    def test_base_dao_no_parallel_threshold_constants(self):
        import data.persistence.daos.base_dao as base_dao_mod

        assert not hasattr(base_dao_mod, "_SLOW_READ_THRESHOLD_MS")
        assert not hasattr(base_dao_mod, "_SLOW_WRITE_THRESHOLD_MS")
        assert not hasattr(base_dao_mod, "_SLOW_UPSERT_THRESHOLD_MS")

    def test_base_dao_uses_perf_threshold_not_magic_number(self):
        import inspect

        from data.persistence.daos.base_dao import BaseDao

        for method_name in ("_write_db", "_read_db", "_save_upsert"):
            method = getattr(BaseDao, method_name)
            source = inspect.getsource(method)
            # 引用 PerfThreshold 而非硬编码魔法数 / 原模块级常量
            assert "PerfThreshold.DAO_" in source
            assert "if elapsed > 500" not in source
            assert "if elapsed > 2000" not in source
            assert "_SLOW_" not in source


class TestNullProtectedDefaultsFalse:
    """P0-1: Verify null_protected defaults to False — columns without explicit
    null_protected=True should use direct assignment, not COALESCE."""

    @pytest.mark.asyncio
    async def test_null_protected_default_false_uses_direct_assignment(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_pk = MagicMock()
        mock_col_pk.name = "id"
        mock_col_pk.info = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "col_a"
        mock_col_a.info = {}
        mock_table.columns = [mock_col_pk, mock_col_a]
        mock_table.c = {"id": mock_col_pk, "col_a": mock_col_a}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"id": 1, "col_a": "val"}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            await dao._save_upsert(
                pd.DataFrame({"id": [1], "col_a": ["val"]}),
                "test_table",
                ["id", "col_a"],
                ["id"],
                conn=mock_conn,
            )
            call_args = mock_stmt.on_conflict_do_update.call_args
            set_dict = call_args[1]["set_"]
            assert "col_a" in set_dict
            assert "coalesce" not in str(set_dict["col_a"]).lower()

    @pytest.mark.asyncio
    async def test_null_protected_true_uses_coalesce(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_pk = MagicMock()
        mock_col_pk.name = "id"
        mock_col_pk.info = {}
        mock_col_b = MagicMock()
        mock_col_b.name = "col_b"
        mock_col_b.info = {"null_protected": True}
        mock_table.columns = [mock_col_pk, mock_col_b]
        mock_table.c = {"id": mock_col_pk, "col_b": mock_col_b}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"id": 1, "col_b": "val"}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            await dao._save_upsert(
                pd.DataFrame({"id": [1], "col_b": ["val"]}),
                "test_table",
                ["id", "col_b"],
                ["id"],
                conn=mock_conn,
            )
            call_args = mock_stmt.on_conflict_do_update.call_args
            set_dict = call_args[1]["set_"]
            assert "col_b" in set_dict
            assert str(set_dict["col_b"]).startswith("coalesce(")


class TestExceptExceptionNarrowedEP11:
    """E-P1-1: Verify that 'except Exception: pass' patterns have been narrowed
    to specific exception types with debug logging."""

    def test_date_conversion_catches_value_type_error(self):
        # review07-G2：原 inspect.signature 断言已删除（焊死私有方法签名，重构即断）。
        # 改为行为级断言——Date 列经 _prepare_data_params 转换为 datetime.date，同输入可执行。
        import datetime as _dt

        import data.persistence.daos.base_dao as base_dao_mod

        df = pd.DataFrame({"trade_date": [pd.Timestamp("2024-06-15")]})
        result = base_dao_mod.BaseDao._prepare_data_params(df, ["trade_date"])
        # result 为 None 时下标访问抛 TypeError/IndexError，测试失败，等价于空结果检查
        assert isinstance(result[0][0], (_dt.date, _dt.datetime))

    @pytest.mark.asyncio
    async def test_write_db_engine_check_logs_debug(self):
        mock_engine = MagicMock()
        mock_engine.sync_engine = MagicMock()
        mock_engine.sync_engine.side_effect = RuntimeError("unexpected")
        mock_conn = AsyncMock()
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            result = await dao._write_db("INSERT INTO t VALUES ($1)", conn=mock_conn)
            assert result == 1


class TestMissingColsExcludedFromUpdate:
    """B-P1-8 supplement: Missing columns must be excluded from update_cols
    so that UPSERT ON CONFLICT DO UPDATE does not overwrite existing values with NULL."""

    @pytest.mark.asyncio
    async def test_missing_cols_excluded_from_update_dict(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_pk = MagicMock()
        mock_col_pk.name = "id"
        mock_col_pk.info = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "col_a"
        mock_col_a.info = {"null_protected": True}
        mock_col_b = MagicMock()
        mock_col_b.name = "col_b"
        mock_col_b.info = {"null_protected": True}
        mock_table.columns = [mock_col_pk, mock_col_a, mock_col_b]
        mock_table.c = {"id": mock_col_pk, "col_a": mock_col_a, "col_b": mock_col_b}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"id": 1, "col_a": "val"}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            await dao._save_upsert(
                pd.DataFrame({"id": [1], "col_a": ["val"]}),
                "test_table",
                ["id", "col_a", "col_b"],
                ["id"],
                conn=mock_conn,
            )
            call_args = mock_stmt.on_conflict_do_update.call_args
            set_dict = call_args[1]["set_"]
            assert "col_b" not in set_dict, "Missing col_b should be excluded from update_dict"
            assert "col_a" in set_dict

    # A3: _save_upsert 自定义冲突键（conflict_columns）。
    # 提供时冲突键列与主键同权，DO UPDATE 的 set_ 中排除，防 EXCLUDED 改写冲突键。
    @pytest.mark.asyncio
    async def test_conflict_columns_use_custom_key_and_exclude_from_set(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_pk = MagicMock()
        mock_col_pk.name = "id"
        mock_col_pk.info = {}
        mock_col_hash = MagicMock()
        mock_col_hash.name = "col_hash"
        mock_col_hash.info = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "col_a"
        mock_col_a.info = {}
        mock_table.columns = [mock_col_pk, mock_col_hash, mock_col_a]
        mock_table.c = {"id": mock_col_pk, "col_hash": mock_col_hash, "col_a": mock_col_a}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"id": 1, "col_hash": "h", "col_a": "v"}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            await dao._save_upsert(
                pd.DataFrame({"id": [1], "col_hash": ["h"], "col_a": ["v"]}),
                "test_table",
                ["id", "col_hash", "col_a"],
                ["id"],
                conn=mock_conn,
                conflict_columns=["col_hash"],
            )
            call_args = mock_stmt.on_conflict_do_update.call_args
            assert call_args[1]["index_elements"] == ["col_hash"]
            set_dict = call_args[1]["set_"]
            assert "col_a" in set_dict
            assert "col_hash" not in set_dict, "conflict key column must not be in set_"
            assert "id" not in set_dict, "pk column must not be in set_"

    @pytest.mark.asyncio
    async def test_default_none_keeps_pk_behavior(self):
        """A3: conflict_columns=None（默认）时行为不变——冲突键为 pk_columns，非主键列照常进入 set_。"""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_pk = MagicMock()
        mock_col_pk.name = "id"
        mock_col_pk.info = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "col_a"
        mock_col_a.info = {}
        mock_table.columns = [mock_col_pk, mock_col_a]
        mock_table.c = {"id": mock_col_pk, "col_a": mock_col_a}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"id": 1, "col_a": "v"}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            await dao._save_upsert(
                pd.DataFrame({"id": [1], "col_a": ["v"]}),
                "test_table",
                ["id", "col_a"],
                ["id"],
                conn=mock_conn,
            )
            call_args = mock_stmt.on_conflict_do_update.call_args
            assert call_args[1]["index_elements"] == ["id"]
            set_dict = call_args[1]["set_"]
            assert "col_a" in set_dict
            assert "id" not in set_dict

    @pytest.mark.asyncio
    async def test_read_with_params(self):
        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = []
        mock_result.keys.return_value = []
        mock_conn.exec_driver_sql.return_value = mock_result
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = None
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=pd.DataFrame())
            result = await dao._read_db("SELECT * FROM t WHERE id = $1", params=[1])
            assert isinstance(result, pd.DataFrame)

    @pytest.mark.asyncio
    async def test_read_error_returns_empty_df(self):
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = Exception("Read Error")
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            result = await dao._read_db("SELECT * FROM t", suppress_errors=True)
            assert isinstance(result, pd.DataFrame)
            assert result.empty

    @pytest.mark.asyncio
    async def test_read_no_suppress_raises(self):
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = Exception("Read Error")
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            with pytest.raises(DatabaseQueryError, match="Database read failed"):
                await dao._read_db("SELECT * FROM t", suppress_errors=False)

    @pytest.mark.asyncio
    async def test_read_default_suppress_errors_is_true(self):
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = Exception("Read Error")
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            result = await dao._read_db("SELECT * FROM t")
            assert isinstance(result, pd.DataFrame)
            assert result.empty


class TestBaseDaoSaveUpsert:
    @pytest.mark.asyncio
    async def test_engine_none_raises(self):
        dao = BaseDao(None)
        with pytest.raises(RuntimeError, match="Engine not initialized"):
            await dao._save_upsert(pd.DataFrame({"a": [1]}), "t", ["a"], ["a"])

    @pytest.mark.asyncio
    async def test_none_df(self):
        dao = BaseDao(MagicMock())
        result = await dao._save_upsert(None, "t", ["a"], ["a"])
        assert result == 0

    @pytest.mark.asyncio
    async def test_empty_df(self):
        dao = BaseDao(MagicMock())
        result = await dao._save_upsert(pd.DataFrame(), "t", ["a"], ["a"])
        assert result == 0

    @pytest.mark.asyncio
    async def test_table_not_found(self):
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
        ):
            mock_cm._instance = None
            mock_meta.tables = {}
            result = await dao._save_upsert(pd.DataFrame({"a": [1]}), "nonexistent", ["a"], ["a"])
            assert result == 0

    @pytest.mark.asyncio
    async def test_pk_missing_in_df(self):
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        mock_table = MagicMock()
        mock_table.columns = {}
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            result = await dao._save_upsert(pd.DataFrame({"a": [1]}), "test_table", ["a", "pk_col"], ["pk_col"])
            assert result == 0


class TestBaseDaoSaveUpsertDuplicatePk:
    """DAT-09: _save_upsert 通用防线——API 返回重复主键时告警，防止静默丢行被忽视。"""

    async def _run_save_upsert(
        self,
        dao,
        df,
        columns,
        pk_columns,
        mock_conn,
        conflict_columns=None,
    ):
        mock_table = MagicMock()
        mock_col_pk = MagicMock()
        mock_col_pk.name = pk_columns[0]
        mock_col_pk.info = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "col_a"
        mock_col_a.info = {}
        mock_table.columns = [mock_col_pk, mock_col_a]
        mock_table.c = {"id": mock_col_pk, "col_a": mock_col_a}
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"id": 1, "col_a": "val"}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            return await dao._save_upsert(
                df,
                "test_table",
                columns,
                pk_columns,
                conn=mock_conn,
                conflict_columns=conflict_columns,
            )

    @pytest.mark.asyncio
    async def test_duplicate_pk_logs_warning(self, caplog):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        dao = BaseDao(mock_engine)
        df = pd.DataFrame({"id": [1, 1, 2], "col_a": ["x", "y", "z"]})
        with caplog.at_level(logging.WARNING):
            await self._run_save_upsert(dao, df, ["id", "col_a"], ["id"], mock_conn)
        assert "主键重复" in caplog.text
        assert "test_table" in caplog.text

    @pytest.mark.asyncio
    async def test_duplicate_pk_with_null_logs_not_null_hint(self, caplog):
        """NULL 主键不会静默合并（NOT NULL 约束报错），告警文案应区分（review 730）。"""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        dao = BaseDao(mock_engine)
        df = pd.DataFrame({"id": [1, None, None], "col_a": ["x", "y", "z"]})
        with caplog.at_level(logging.WARNING):
            await self._run_save_upsert(dao, df, ["id", "col_a"], ["id"], mock_conn)
        assert "主键重复" in caplog.text
        assert "NOT NULL" in caplog.text

    @pytest.mark.asyncio
    async def test_unique_pk_no_warning(self, caplog):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        dao = BaseDao(mock_engine)
        df = pd.DataFrame({"id": [1, 2, 3], "col_a": ["x", "y", "z"]})
        with caplog.at_level(logging.WARNING):
            await self._run_save_upsert(dao, df, ["id", "col_a"], ["id"], mock_conn)
        assert "主键重复" not in caplog.text

    @pytest.mark.asyncio
    async def test_return_value_excludes_silently_merged_rows(self):
        """CRITICAL-02: 返回值须为实际落库行数（去重后），而非提交行数。

        1000 行输入、300 行主键重复 → 去重后 700 行；若返回提交行数 1000，
        上游 save_if_ok 的 saved 将恒等于 fetched，行数完整性校验永不触发。
        """
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        dao = BaseDao(mock_engine)
        dup_ids = list(range(700)) + list(range(300))  # 1000 行，700 个唯一主键
        df = pd.DataFrame({"id": dup_ids, "col_a": ["v"] * 1000})
        result = await self._run_save_upsert(dao, df, ["id", "col_a"], ["id"], mock_conn)
        assert result == 700

    @pytest.mark.asyncio
    async def test_return_value_equals_row_count_when_unique(self):
        """无重复冲突键时返回值等于输入行数（无丢行）。"""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        dao = BaseDao(mock_engine)
        df = pd.DataFrame({"id": [1, 2, 3, 4], "col_a": ["w", "x", "y", "z"]})
        result = await self._run_save_upsert(dao, df, ["id", "col_a"], ["id"], mock_conn)
        assert result == 4

    @pytest.mark.asyncio
    async def test_return_value_dedups_by_conflict_columns_not_pk(self):
        """CRITICAL-02: 去重口径须为 ON CONFLICT 冲突键，而非主键。

        pk_columns=['id'] 唯一（3 行），但 conflict_columns=['col_a'] 有两行同值 →
        实际落库 2 行；若按主键去重会误报 3 行，掩盖自定义冲突键场景的静默合并。
        """
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        dao = BaseDao(mock_engine)
        df = pd.DataFrame({"id": [1, 2, 3], "col_a": ["a", "a", "b"]})
        result = await self._run_save_upsert(
            dao,
            df,
            ["id", "col_a"],
            ["id"],
            mock_conn,
            conflict_columns=["col_a"],
        )
        assert result == 2


class TestBaseDaoWriteDbExtended:
    @pytest.mark.asyncio
    async def test_write_success_with_conn(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            result = await dao._write_db("INSERT INTO t VALUES ($1)", params=(1,), conn=mock_conn)
            mock_conn.exec_driver_sql.assert_called_once()
            assert result == 1

    @pytest.mark.asyncio
    async def test_write_success_without_conn(self):
        mock_conn = AsyncMock()
        mock_engine = _setup_mock_engine_begin(mock_conn)
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            result = await dao._write_db("INSERT INTO t VALUES ($1)", params=(1,))
            assert result == 1

    @pytest.mark.asyncio
    async def test_write_disposed_engine(self):
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        # review03-C11: 释放状态由 engine_provider 提供，替代旧 CacheManager._instance 模拟
        with patch("data.persistence.engine_provider.is_disposed", return_value=True):
            with pytest.raises(EngineDisposedError, match="Engine disposed"):
                await dao._write_db("INSERT INTO t VALUES ($1)")

    @pytest.mark.asyncio
    async def test_save_upsert_rechecks_engine_after_maintenance_wait(self):
        """DAT-01: 维护事件放行后若引擎已释放，_save_upsert 必须抛 EngineDisposedError。

        构造时序：入口检查通过 → 阻塞于维护事件 → 期间 mark_disposed(True) →
        放行事件 → 复查守卫必须抛出 EngineDisposedError，而非在已释放引擎上执行写入。
        """
        from data.persistence import engine_provider

        engine_provider.reset_engine_provider()
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        engine_provider.set_engine(mock_engine)

        evt = asyncio.Event()
        evt.clear()
        with patch.object(BaseDao, "_get_maintenance_event", return_value=evt):
            df = pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "symbol": ["000001"],
                    "name": ["PingAn"],
                    "area": ["Shenzhen"],
                    "industry": ["Bank"],
                    "market": ["Main"],
                    "list_date": ["19910403"],
                }
            )
            task = asyncio.create_task(
                dao._save_upsert(
                    df,
                    "stock_basic",
                    ["ts_code", "symbol", "name", "area", "industry", "market", "list_date"],
                    ["ts_code"],
                )
            )
            # 让任务停留在 maintenance event 等待处（await wait）
            await asyncio.sleep(0.05)
            assert not task.done()
            engine_provider.mark_disposed(True)
            evt.set()

        with pytest.raises(EngineDisposedError, match="post-maintenance"):
            await task

        mock_engine.begin.assert_not_called()
        engine_provider.reset_engine_provider()

    @pytest.mark.asyncio
    async def test_write_sync_engine_none(self):
        mock_engine = _setup_mock_engine_begin(AsyncMock())
        mock_engine.sync_engine = None
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            with pytest.raises(EngineDisposedError, match="sync_engine is None"):
                await dao._write_db("INSERT INTO t VALUES ($1)")

    @pytest.mark.asyncio
    async def test_write_error_suppressed(self):
        """P1-3: suppress_errors=True 仅在无共享事务连接（conn=None）时生效。

        共享事务连接（conn is not None）时，suppress_errors 被忽略以保护事务完整性。
        """
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = Exception("Write failed")
        mock_engine = _setup_mock_engine_begin(mock_conn)
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            result = await dao._write_db("INSERT INTO t VALUES ($1)", suppress_errors=True)
            assert result == -1

    @pytest.mark.asyncio
    async def test_write_error_with_conn_ignores_suppress_errors(self):
        """P1-3: 共享事务连接（conn is not None）时，suppress_errors=True 被忽略，异常必须传播。

        PostgreSQL 事务中发生错误后进入 aborted 状态，后续语句全部失败；
        若吞没异常，调用方无法感知事务损坏，可能 commit 部分写入导致数据不一致。
        """
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = Exception("Write failed")
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            with pytest.raises(DatabaseQueryError, match="shared conn"):
                await dao._write_db("INSERT INTO t VALUES ($1)", conn=mock_conn, suppress_errors=True)

    @pytest.mark.asyncio
    async def test_write_error_not_suppressed(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = Exception("Write failed")
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            with pytest.raises(DatabaseQueryError, match="Database write failed"):
                await dao._write_db("INSERT INTO t VALUES ($1)", conn=mock_conn, suppress_errors=False)

    @pytest.mark.asyncio
    async def test_write_cancelled_error_propagates(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = asyncio.CancelledError()
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            with pytest.raises(asyncio.CancelledError):
                await dao._write_db("INSERT INTO t VALUES ($1)", conn=mock_conn)

    @pytest.mark.asyncio
    async def test_write_connection_closed_during_shutdown(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = Exception("no active connection")
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            with pytest.raises(EngineDisposedError):
                await dao._write_db("INSERT INTO t VALUES ($1)", conn=mock_conn)

    @pytest.mark.asyncio
    async def test_write_params_as_tuple(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            result = await dao._write_db("INSERT INTO t VALUES ($1)", params=(1,), conn=mock_conn)
            assert result == 1

    @pytest.mark.asyncio
    async def test_write_default_suppress_errors_is_false(self):
        """E-P1-5: _write_db default suppress_errors should be False (raises on error)."""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = Exception("Write failed")
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            with pytest.raises(DatabaseQueryError, match="Database write failed"):
                await dao._write_db("INSERT INTO t VALUES ($1)", conn=mock_conn)

    @pytest.mark.asyncio
    async def test_write_no_params(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            result = await dao._write_db("DELETE FROM t", conn=mock_conn)
            assert result == 1


class TestShiborDailyReservedWordMapping:
    """DB-P1-9 / R17: Verify ShiborDaily model no longer uses SQL reserved words
    or digit-leading column names (migration 0015 renamed them).

    Pre-0015: date/on/key/value/level + 1w/2w/1m/3m/6m/9m/1y
    Post-0015: record_date/on_rate/week_1/week_2/month_1/month_3/month_6/month_9/year_1
    """

    def test_record_date_column_exists_and_is_date_type(self):
        from data.persistence.models import ShiborDaily

        col = ShiborDaily.__table__.c["record_date"]
        assert col.name == "record_date"
        assert isinstance(col.type, Date)

    def test_on_rate_column_exists_and_is_numeric_type(self):
        from sqlalchemy import Numeric
        from data.persistence.models import ShiborDaily

        col = ShiborDaily.__table__.c["on_rate"]
        assert col.name == "on_rate"
        assert isinstance(col.type, Numeric), f"on_rate should be Numeric, got {type(col.type).__name__}"

    def test_no_reserved_word_or_digit_leading_column_names(self):
        """R17: shibor_daily 表不得包含 SQL 保留字或数字开头的列名。"""
        from data.persistence.models import ShiborDaily

        # SQL 保留字黑名单（仅检查本项目历史问题列）
        reserved = {"date", "on", "key", "value", "level", "order", "group", "select", "from", "where"}
        for col in ShiborDaily.__table__.columns:
            assert col.name not in reserved, f"R17 violation: column '{col.name}' is a SQL reserved word"
            assert not col.name[0].isdigit(), f"R17 violation: column '{col.name}' starts with a digit"

    def test_attribute_names_match_column_names(self):
        """R17: 迁移 0015 后属性名与列名一致，无需 ORM name= 映射。"""
        from data.persistence.models import ShiborDaily

        mapper_cols = {c.key: c.name for c in ShiborDaily.__table__.columns}
        for attr_key, db_name in mapper_cols.items():
            assert attr_key == db_name, (
                f"R17 violation: attribute '{attr_key}' maps to column '{db_name}' (should be identical)"
            )


class TestNullProtectedFromMetadata:
    def test_financial_reports_null_protected_columns(self):
        from data.persistence.models import FinancialReports

        null_protected = {c.name for c in FinancialReports.__table__.columns if c.info.get("null_protected", False)}
        expected_subset = {
            "roe",
            "roe_dt",
            "grossprofit_margin",
            "netprofit_margin",
            "debt_to_assets",
            "total_assets",
            "total_liab",
            "total_hldr_eqy_exc_min_int",
            "total_revenue",
            "revenue",
            "n_income",
            "n_income_attr_p",
            "goodwill",
            "or_yoy",
            "netprofit_yoy",
            "n_cashflow_act",
        }
        assert expected_subset.issubset(null_protected)

    def test_non_null_protected_columns_excluded(self):
        from data.persistence.models import FinancialReports

        table = FinancialReports.__table__
        pk_columns = {"ts_code", "end_date"}
        update_cols = [c.name for c in table.columns if c.name not in pk_columns]
        null_protected_update = {
            c.name for c in table.columns if c.name in update_cols and c.info.get("null_protected", False)
        }
        assert len(null_protected_update) > 0
        for col_name in pk_columns:
            col = table.c[col_name]
            assert col.info.get("null_protected", False) is False

    def test_default_null_protected_is_false(self):
        from data.persistence.models import FinancialReports

        table = FinancialReports.__table__
        non_financial_cols = {
            "ts_code",
            "end_date",
            "ann_date",
            "report_type",
            "audit_result",
            "updated_at",
            "created_at",
        }
        for c in table.columns:
            if c.name not in non_financial_cols:
                assert c.info.get("null_protected", False) is True
            else:
                assert c.info.get("null_protected", False) is False

    def test_save_upsert_uses_metadata_null_protected(self):
        from data.persistence.models import FinancialReports

        table = FinancialReports.__table__
        null_protected = {c.name for c in table.columns if c.info.get("null_protected", False)}
        update_cols = [c.name for c in table.columns if c.name not in ("ts_code", "end_date")]
        for c in update_cols:
            if c in null_protected:
                col = table.c[c]
                assert col.info.get("null_protected", False) is True


class TestComputedColsFromMetadata:
    """Test that get_model_columns auto-excludes columns marked info={"computed": True}.

    Derived columns (e.g. holder_num_change) are calculated by SQL post-upsert,
    not provided by Tushare API. They must be excluded from upsert column lists
    to avoid: (1) misleading 'missing columns' warnings in BaseDao._save_upsert,
    (2) accidental overwriting of computed values with None on UPSERT conflict.

    Pattern mirrors null_protected metadata (see TestNullProtectedFromMetadata).
    """

    def test_stk_holdernumber_computed_cols_marked(self):
        from data.persistence.models import StkHoldernumber

        computed = {c.name for c in StkHoldernumber.__table__.columns if c.info.get("computed", False)}
        assert computed == {"holder_num_change", "holder_num_ratio"}

    def test_get_model_columns_excludes_computed(self):
        from data.persistence.models import StkHoldernumber, get_model_columns

        cols = set(get_model_columns(StkHoldernumber))
        assert "holder_num_change" not in cols, "computed col should be excluded from get_model_columns"
        assert "holder_num_ratio" not in cols, "computed col should be excluded from get_model_columns"
        assert "holder_num" in cols, "non-computed col should remain"
        assert "ts_code" in cols, "PK col should remain"

    def test_screening_history_computed_cols_marked(self):
        from data.persistence.models import ScreeningHistory

        computed = {c.name for c in ScreeningHistory.__table__.columns if c.info.get("computed", False)}
        assert computed == {
            "t1_price",
            "t1_pct",
            "t5_price",
            "t5_pct",
            "index_pct",
            "benchmark_code",  # D2-5: 复盘阶段写入的基准代码
            "alpha",
            "prediction_result",
        }

    def test_screening_history_get_model_columns_excludes_computed(self):
        from data.persistence.models import ScreeningHistory, get_model_columns

        cols = set(get_model_columns(ScreeningHistory))
        computed_cols = {
            "t1_price",
            "t1_pct",
            "t5_price",
            "t5_pct",
            "index_pct",
            "benchmark_code",
            "alpha",
            "prediction_result",
        }
        for c in computed_cols:
            assert c not in cols, f"computed col '{c}' should be excluded from get_model_columns"
        # review_status is NOT computed (explicitly set to PENDING at save time)
        assert "review_status" in cols, "review_status should remain (set at save time, not post-upsert)"
        assert "ai_score" in cols, "non-computed col should remain"
        assert "ts_code" in cols, "PK col should remain"


class TestGetModelColumnsExcludeSemantics:
    """get_model_columns 的 exclude 与默认时间戳排除必须取并集。

    回归：`save_pledge_stat` 只传 exclude={"ann_date"}，旧实现用调用方集合整体替换
    默认排除集，导致 updated_at/created_at 进入 upsert 列表，缺失时填 None，
    覆盖 server_default 使插入行时间戳为 NULL。
    """

    def test_explicit_exclude_unions_with_default_timestamps(self):
        from data.persistence.models import PledgeStat, get_model_columns

        cols = set(get_model_columns(PledgeStat, exclude={"ann_date"}))
        assert "ann_date" not in cols, "调用方 exclude 列必须被排除"
        assert "updated_at" not in cols, "默认排除的 updated_at 不应因显式 exclude 而回流"
        assert "created_at" not in cols, "默认排除的 created_at 不应因显式 exclude 而回流"
        assert "ts_code" in cols

    def test_empty_exclude_keeps_default_timestamps(self):
        from data.persistence.models import PledgeStat, get_model_columns

        cols = set(get_model_columns(PledgeStat, exclude=set()))
        assert "updated_at" not in cols
        assert "created_at" not in cols

    def test_explicit_exclude_can_exclude_extra_columns(self):
        from data.persistence.models import ScreeningHistory, get_model_columns

        cols = set(get_model_columns(ScreeningHistory, exclude={"id", "updated_at", "created_at"}))
        assert "id" not in cols
        assert "updated_at" not in cols
        assert "created_at" not in cols
        assert "run_id" in cols


class TestAiScoreColumnType:
    def test_ai_score_is_numeric(self):
        import sqlalchemy as sa
        from data.persistence.models import ScreeningHistory

        col = ScreeningHistory.__table__.c["ai_score"]
        assert isinstance(col.type, sa.Numeric), f"ai_score should be Numeric, got {type(col.type).__name__}"


class TestScreeningThinkingModelConstraints:
    def test_history_id_has_unique_constraint(self):
        from data.persistence.models import ScreeningThinking

        col = ScreeningThinking.__table__.c.history_id
        assert col.unique is True, "history_id should have UNIQUE constraint for UPSERT"

    def test_history_id_has_foreign_key(self):
        from data.persistence.models import ScreeningThinking

        fk = list(ScreeningThinking.__table__.c.history_id.foreign_keys)
        assert len(fk) == 1, "history_id should have a foreign key to screening_history.id"
        assert fk[0].target_fullname == "screening_history.id"

    def test_history_id_not_nullable(self):
        from data.persistence.models import ScreeningThinking

        col = ScreeningThinking.__table__.c.history_id
        assert col.nullable is False, "history_id should be NOT NULL"

    def test_no_duplicate_index_on_history_id(self):
        from data.persistence.models import ScreeningThinking

        explicit_indexes = [
            idx
            for idx in ScreeningThinking.__table__.indexes
            if list(idx.columns) == [ScreeningThinking.__table__.c.history_id]
        ]
        assert len(explicit_indexes) == 0, "history_id should not have a separate index (unique=True creates one)"


class TestChunkedInQuery:
    """DB-P1-5: Verify chunked_in_query properly splits large IN clauses."""

    @pytest.mark.asyncio
    async def test_empty_values_returns_empty_df(self):
        read_fn = AsyncMock()
        result = await BaseDao.chunked_in_query(read_fn, "SELECT * FROM t WHERE id IN ({placeholders})", [])
        assert result.empty
        read_fn.assert_not_called()

    @pytest.mark.asyncio
    async def test_small_list_single_query(self):
        read_fn = AsyncMock(return_value=pd.DataFrame({"id": ["A", "B"]}))
        result = await BaseDao.chunked_in_query(
            read_fn,
            "SELECT * FROM t WHERE id IN ({placeholders})",
            ["A", "B"],
            chunk_size=500,
        )
        assert len(result) == 2
        read_fn.assert_called_once()
        call_args = read_fn.call_args[0]
        sql = call_args[0]
        assert "$1" in sql and "$2" in sql

    @pytest.mark.asyncio
    async def test_large_list_splits_into_chunks(self):
        codes = [f"{i:06d}.SH" for i in range(1200)]
        chunk1_df = pd.DataFrame({"ts_code": codes[:500]})
        chunk2_df = pd.DataFrame({"ts_code": codes[500:1000]})
        chunk3_df = pd.DataFrame({"ts_code": codes[1000:]})
        read_fn = AsyncMock(side_effect=[chunk1_df, chunk2_df, chunk3_df])
        result = await BaseDao.chunked_in_query(
            read_fn,
            "SELECT * FROM t WHERE ts_code IN ({placeholders})",
            codes,
            chunk_size=500,
        )
        assert read_fn.call_count == 3
        assert len(result) == 1200

    @pytest.mark.asyncio
    async def test_none_result_treated_as_empty(self):
        read_fn = AsyncMock(return_value=None)
        result = await BaseDao.chunked_in_query(
            read_fn,
            "SELECT * FROM t WHERE id IN ({placeholders})",
            ["A"],
        )
        assert result.empty

    @pytest.mark.asyncio
    async def test_chunk_with_empty_result_skipped(self):
        codes = [f"{i:06d}.SH" for i in range(1000)]
        chunk1_df = pd.DataFrame({"ts_code": codes[:500]})
        read_fn = AsyncMock(side_effect=[chunk1_df, None, pd.DataFrame()])
        result = await BaseDao.chunked_in_query(
            read_fn,
            "SELECT * FROM t WHERE ts_code IN ({placeholders})",
            codes,
            chunk_size=500,
        )
        assert len(result) == 500

    @pytest.mark.asyncio
    async def test_params_fn_appended(self):
        read_fn = AsyncMock(return_value=pd.DataFrame({"id": ["A"]}))

        def params_fn(chunk):
            return ["extra_val"]

        await BaseDao.chunked_in_query(
            read_fn,
            "SELECT * FROM t WHERE id IN ({placeholders}) AND status = $2",
            ["A"],
            params_fn=params_fn,
        )
        call_params = read_fn.call_args[0][1]
        assert "extra_val" in call_params

    @pytest.mark.asyncio
    async def test_callable_sql_template_with_start_idx(self):
        read_fn = AsyncMock(return_value=pd.DataFrame({"id": ["A"]}))

        passed_start_idx = None

        def sql_template_3(placeholders, chunk_len, start_idx):
            nonlocal passed_start_idx
            passed_start_idx = start_idx
            return f"SELECT * FROM t WHERE id IN ({placeholders}) LIMIT ${start_idx + chunk_len}"

        await BaseDao.chunked_in_query(
            read_fn,
            sql_template_3,
            ["A"],
            extra_params=["prefix1"],
        )
        assert passed_start_idx == 2
        called_sql = read_fn.call_args[0][0]
        assert called_sql == "SELECT * FROM t WHERE id IN ($2) LIMIT $3"

        def sql_template_2(placeholders, chunk_len):
            return f"SELECT * FROM t WHERE id IN ({placeholders})"

        await BaseDao.chunked_in_query(
            read_fn,
            sql_template_2,
            ["A"],
            extra_params=["prefix1"],
        )

    @pytest.mark.asyncio
    async def test_boundary_exactly_chunk_size_single_query(self):
        """恰好 chunk_size 个值应只触发一次查询（边界值 500）。

        覆盖 base_dao.py:145 的 `if len(values) <= chunk_size:` 单查询路径。
        """
        values = [f"{i:06d}.SH" for i in range(500)]
        read_fn = AsyncMock(return_value=pd.DataFrame({"ts_code": values}))
        result = await BaseDao.chunked_in_query(
            read_fn,
            "SELECT * FROM t WHERE ts_code IN ({placeholders})",
            values,
            chunk_size=500,
        )
        assert read_fn.call_count == 1
        assert len(result) == 500

    @pytest.mark.asyncio
    async def test_boundary_one_over_chunk_size_two_queries(self):
        """chunk_size+1 个值应触发两次查询（边界值 501）。

        覆盖 base_dao.py:159 的 `for i in range(0, len(values), chunk_size):` 多块路径。
        """
        values = [f"{i:06d}.SH" for i in range(501)]
        chunk1_df = pd.DataFrame({"ts_code": values[:500]})
        chunk2_df = pd.DataFrame({"ts_code": values[500:]})
        read_fn = AsyncMock(side_effect=[chunk1_df, chunk2_df])
        result = await BaseDao.chunked_in_query(
            read_fn,
            "SELECT * FROM t WHERE ts_code IN ({placeholders})",
            values,
            chunk_size=500,
        )
        assert read_fn.call_count == 2
        assert len(result) == 501


class TestChunkedInWrite:
    """Verify chunked_in_write properly splits large IN clauses for write operations."""

    @pytest.mark.asyncio
    async def test_empty_values_returns_zero(self):
        write_fn = AsyncMock()
        result = await BaseDao.chunked_in_write(write_fn, "UPDATE t SET x=1 WHERE id IN ({placeholders})", [])
        assert result == 0
        write_fn.assert_not_called()

    @pytest.mark.asyncio
    async def test_small_list_single_write(self):
        write_fn = AsyncMock(return_value=2)
        result = await BaseDao.chunked_in_write(
            write_fn,
            "UPDATE t SET x=1 WHERE id IN ({placeholders})",
            ["A", "B"],
            chunk_size=500,
        )
        assert result == 2
        write_fn.assert_called_once()
        call_args = write_fn.call_args[0]
        sql = call_args[0]
        assert "$1" in sql and "$2" in sql

    @pytest.mark.asyncio
    async def test_large_list_splits_into_chunks(self):
        codes = [f"{i:06d}.SH" for i in range(1200)]
        write_fn = AsyncMock(side_effect=[500, 500, 200])
        result = await BaseDao.chunked_in_write(
            write_fn,
            "UPDATE t SET x=1 WHERE ts_code IN ({placeholders})",
            codes,
            chunk_size=500,
        )
        assert write_fn.call_count == 3
        assert result == 1200

    @pytest.mark.asyncio
    async def test_none_result_treated_as_zero(self):
        write_fn = AsyncMock(return_value=None)
        result = await BaseDao.chunked_in_write(
            write_fn,
            "UPDATE t SET x=1 WHERE id IN ({placeholders})",
            ["A"],
        )
        assert result == 0

    @pytest.mark.asyncio
    async def test_callable_sql_template(self):
        write_fn = AsyncMock(return_value=1)

        def sql_tpl(placeholders, chunk_len):
            return f"UPDATE t SET x=1 WHERE id IN ({placeholders}) AND cnt = ${chunk_len + 1}"

        await BaseDao.chunked_in_write(
            write_fn,
            sql_tpl,
            ["A", "B"],
        )
        sql = write_fn.call_args[0][0]
        assert "$3" in sql

    @pytest.mark.asyncio
    async def test_extra_params_and_params_fn(self):
        write_fn = AsyncMock(return_value=1)

        def params_fn(chunk):
            return ["extra_suffix"]

        await BaseDao.chunked_in_write(
            write_fn,
            "UPDATE t SET x=1 WHERE id IN ({placeholders}) AND status = $1",
            ["A"],
            extra_params=["status_val"],
            params_fn=params_fn,
        )
        call_params = write_fn.call_args[0][1]
        assert call_params[0] == "status_val"
        assert call_params[1] == "A"
        assert call_params[2] == "extra_suffix"

    @pytest.mark.asyncio
    async def test_write_db_kwargs_forwarded(self):
        write_fn = AsyncMock(return_value=1)
        await BaseDao.chunked_in_write(
            write_fn,
            "UPDATE t SET x=1 WHERE id IN ({placeholders})",
            ["A"],
            suppress_errors=True,
        )
        assert write_fn.call_args[1].get("suppress_errors") is True

    @pytest.mark.asyncio
    async def test_callable_sql_template_with_start_idx(self):
        write_fn = AsyncMock(return_value=1)

        passed_start_idx = None

        def sql_template_3(placeholders, chunk_len, start_idx):
            nonlocal passed_start_idx
            passed_start_idx = start_idx
            return f"UPDATE t SET x=1 WHERE id IN ({placeholders}) AND status = ${start_idx + chunk_len}"

        await BaseDao.chunked_in_write(
            write_fn,
            sql_template_3,
            ["A"],
            extra_params=["status_val"],
        )
        assert passed_start_idx == 2
        called_sql = write_fn.call_args[0][0]
        assert called_sql == "UPDATE t SET x=1 WHERE id IN ($2) AND status = $3"

        def sql_template_2(placeholders, chunk_len):
            return f"UPDATE t SET x=1 WHERE id IN ({placeholders})"

        await BaseDao.chunked_in_write(
            write_fn,
            sql_template_2,
            ["A"],
            extra_params=["status_val"],
        )


class TestWriteDbReturnContract:
    """D03-S01: _write_db 返回执行成功标志，不是影响行数。

    契约：语句执行成功返回 1（与 underlying rowcount 的 0/1/多行/未知无关）；
    仅 suppress_errors=True 且无共享事务连接时，异常被吞并返回 -1（结果未知）；
    其余情况异常传播。调用方不得把返回值当影响行数使用。
    """

    @pytest.mark.parametrize(
        "rowcount",
        [0, 1, 5, -1],
        ids=["zero_rows", "one_row", "many_rows", "unknown_rowcount"],
    )
    @pytest.mark.asyncio
    async def test_returns_success_flag_regardless_of_rowcount(self, rowcount):
        """底层 rowcount 为 0/1/多行/未知(-1) 时，成功执行始终返回 1。"""
        result = MagicMock()
        result.rowcount = rowcount
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql = AsyncMock(return_value=result)
        dao = BaseDao(MagicMock())

        assert await dao._write_db("UPDATE t SET x = 1 WHERE id = $1", params=(1,), conn=mock_conn) == 1
        mock_conn.exec_driver_sql.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_returns_success_flag_without_shared_conn(self):
        """无共享连接（engine.begin 分支）同样返回成功标志 1，即使 rowcount=0。"""
        result = MagicMock()
        result.rowcount = 0
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql = AsyncMock(return_value=result)
        dao = BaseDao(_setup_mock_engine_begin(mock_conn))

        assert await dao._write_db("DELETE FROM t WHERE id = $1", params=(1,)) == 1

    @pytest.mark.asyncio
    async def test_suppressed_error_returns_unknown_sentinel(self):
        """suppress_errors=True 吞错时返回 -1（写入结果未知），与成功标志 1 区分。"""
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = Exception("write failed")
        dao = BaseDao(_setup_mock_engine_begin(mock_conn))

        assert await dao._write_db("UPDATE t SET x = 1", suppress_errors=True) == -1


class TestChunkedInWriteReturnContract:
    """D03-S01: chunked_in_write 求和各分块返回值，不自动等同影响行数。"""

    @pytest.mark.asyncio
    async def test_success_flag_chunks_sum_to_chunk_count(self):
        """分块函数为 _write_db 时，合计等于成功分块数（每块返回 1），不是行数。"""
        write_fn = AsyncMock(return_value=1)
        values = ["A", "B", "C"]

        total = await BaseDao.chunked_in_write(
            write_fn,
            "UPDATE t SET x = 1 WHERE id IN ({placeholders})",
            values,
            chunk_size=1,
        )

        assert total == 3
        assert write_fn.await_count == 3

    @pytest.mark.asyncio
    async def test_zero_and_non_int_results_do_not_contribute(self):
        """0 影响行数与未知（非 int）返回值均为 0 贡献，多行返回值正常累加。"""
        write_fn = AsyncMock(side_effect=[0, None, 2])
        values = ["A", "B", "C"]

        total = await BaseDao.chunked_in_write(
            write_fn,
            "UPDATE t SET x = 1 WHERE id IN ({placeholders})",
            values,
            chunk_size=1,
        )

        assert total == 2


class TestBaseDaoSaveUpsertExtended:
    @pytest.mark.asyncio
    async def test_upsert_success_with_conn(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_table.c = {"a": mock_col_a}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"a": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            result = await dao._save_upsert(pd.DataFrame({"a": [1]}), "test_table", ["a"], ["a"], conn=mock_conn)
            assert result == 1

    @pytest.mark.asyncio
    async def test_upsert_no_update_cols(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_table.columns = {}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"a": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.on_conflict_do_nothing.return_value = mock_stmt
            result = await dao._save_upsert(pd.DataFrame({"a": [1]}), "test_table", ["a"], ["a"], conn=mock_conn)
            assert result == 1
            mock_stmt.on_conflict_do_nothing.assert_called_once()
            mock_stmt.on_conflict_do_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_upsert_missing_non_pk_cols_filled(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_col_b = MagicMock()
        mock_col_b.name = "b"
        mock_table.c = {"a": mock_col_a, "b": mock_col_b}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"a": 1, "b": None}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            result = await dao._save_upsert(
                pd.DataFrame({"a": [1]}),
                "test_table",
                ["a", "b"],
                ["a"],
                conn=mock_conn,
            )
            assert result == 1

    @pytest.mark.asyncio
    async def test_upsert_error_suppressed(self):
        """P1-3: suppress_errors=True 仅在无共享事务连接（conn=None）时生效。

        共享事务连接（conn is not None）时，suppress_errors 被忽略以保护事务完整性。
        """
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = Exception("Upsert failed")
        mock_engine = _setup_mock_engine_begin(mock_conn)
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_table.c = {"a": mock_col_a}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"a": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            result = await dao._save_upsert(
                pd.DataFrame({"a": [1]}),
                "test_table",
                ["a"],
                ["a"],
                suppress_errors=True,
            )
            assert result == -1

    @pytest.mark.asyncio
    async def test_upsert_error_not_suppressed_raises(self):
        """P1-3: suppress_errors=False 且无共享连接（conn=None）时，UPSERT 失败应记录日志后抛异常。

        覆盖 else 分支（suppress_errors=False 时的 log_classified + raise）。
        """
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = Exception("Upsert failed")
        mock_engine = _setup_mock_engine_begin(mock_conn)
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_table.c = {"a": mock_col_a}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"a": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            with pytest.raises(Exception, match="Upsert failed"):
                await dao._save_upsert(
                    pd.DataFrame({"a": [1]}),
                    "test_table",
                    ["a"],
                    ["a"],
                    suppress_errors=False,
                )

    @pytest.mark.asyncio
    async def test_upsert_error_with_conn_ignores_suppress_errors(self):
        """P1-3: 共享事务连接（conn is not None）时，suppress_errors=True 被忽略，异常必须传播。

        PostgreSQL 事务中发生错误后进入 aborted 状态，后续语句全部失败；
        若吞没异常，调用方无法感知事务损坏，可能 commit 部分写入导致数据不一致。
        """
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = Exception("Upsert failed")
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_table.c = {"a": mock_col_a}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"a": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            with pytest.raises(Exception, match="Upsert failed"):
                await dao._save_upsert(
                    pd.DataFrame({"a": [1]}),
                    "test_table",
                    ["a"],
                    ["a"],
                    suppress_errors=True,
                    conn=mock_conn,
                )

    @pytest.mark.asyncio
    async def test_upsert_cancelled_propagates(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = asyncio.CancelledError()
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_table.c = {"a": mock_col_a}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"a": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            with pytest.raises(asyncio.CancelledError):
                await dao._save_upsert(pd.DataFrame({"a": [1]}), "test_table", ["a"], ["a"], conn=mock_conn)

    @pytest.mark.asyncio
    async def test_upsert_connection_closed_during_shutdown(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = Exception("database is closed")
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_table.c = {"a": mock_col_a}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"a": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            with pytest.raises(EngineDisposedError):
                await dao._save_upsert(pd.DataFrame({"a": [1]}), "test_table", ["a"], ["a"], conn=mock_conn)

    @pytest.mark.asyncio
    async def test_upsert_default_suppress_errors_is_false(self):
        """E-P1-5: _save_upsert default suppress_errors should be False (raises on error)."""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = Exception("Upsert failed")
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_table.c = {"a": mock_col_a}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"a": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            with pytest.raises(Exception, match="Upsert failed"):
                await dao._save_upsert(pd.DataFrame({"a": [1]}), "test_table", ["a"], ["a"], conn=mock_conn)

    @pytest.mark.asyncio
    async def test_upsert_without_conn(self):
        mock_conn = AsyncMock()
        mock_engine = _setup_mock_engine_begin(mock_conn)
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_table.c = {"a": mock_col_a}
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"a": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            result = await dao._save_upsert(pd.DataFrame({"a": [1]}), "test_table", ["a"], ["a"])
            assert result == 1

    @pytest.mark.asyncio
    async def test_upsert_chunks_large_batch(self):
        mock_conn = AsyncMock()
        mock_engine = _setup_mock_engine_begin(mock_conn)
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_table.c = {"a": mock_col_a}
        dao = BaseDao(mock_engine)
        n_rows = 1200

        def mock_prepare_records(task_type, fn, df_slice, *_):
            return ([{"a": i} for i in range(len(df_slice))], {})

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=mock_prepare_records)
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.on_conflict_do_nothing.return_value = mock_stmt
            large_df = pd.DataFrame({"a": list(range(n_rows))})
            result = await dao._save_upsert(large_df, "test_table", ["a"], ["a"])
            assert result == n_rows
            execute_calls = mock_conn.execute.call_args_list
            assert len(execute_calls) == 3

    @pytest.mark.asyncio
    async def test_upsert_chunks_with_conn(self):
        mock_conn = AsyncMock()
        mock_engine = MagicMock()
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_table.c = {"a": mock_col_a}
        dao = BaseDao(mock_engine)
        n_rows = 700

        def mock_prepare_records(task_type, fn, df_slice, *_):
            return ([{"a": i} for i in range(len(df_slice))], {})

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=mock_prepare_records)
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.on_conflict_do_nothing.return_value = mock_stmt
            large_df = pd.DataFrame({"a": list(range(n_rows))})
            result = await dao._save_upsert(large_df, "test_table", ["a"], ["a"], conn=mock_conn)
            assert result == n_rows
            execute_calls = mock_conn.execute.call_args_list
            assert len(execute_calls) == 2


class TestBaseDaoReadDbExtended:
    @pytest.mark.asyncio
    async def test_read_disposed_engine(self):
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        # review03-C11: 释放状态由 engine_provider 提供，替代旧 CacheManager._instance 模拟
        with patch("data.persistence.engine_provider.is_disposed", return_value=True):
            with pytest.raises(EngineDisposedError, match="Engine disposed"):
                await dao._read_db("SELECT 1")

    @pytest.mark.asyncio
    async def test_read_cancelled_propagates(self):
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = asyncio.CancelledError()
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            with pytest.raises(asyncio.CancelledError):
                await dao._read_db("SELECT 1")

    @pytest.mark.asyncio
    async def test_read_connection_closed_during_shutdown(self):
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = Exception("no active connection")
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            with pytest.raises(EngineDisposedError):
                await dao._read_db("SELECT 1")

    @pytest.mark.asyncio
    async def test_read_params_as_list(self):
        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = []
        mock_result.keys.return_value = []
        mock_conn.exec_driver_sql.return_value = mock_result
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = None
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=pd.DataFrame())
            result = await dao._read_db("SELECT * FROM t WHERE id = $1", params=[1])
            assert isinstance(result, pd.DataFrame)


class TestBaseDaoPrepareDataParamsExtended:
    def test_with_table_name_date_conversion(self):
        mock_table = MagicMock()
        mock_date_col = MagicMock()
        mock_date_col.name = "trade_date"
        mock_date_col.type = MagicMock(spec=[])
        from sqlalchemy import Date

        mock_date_col.type = Date()
        mock_table.columns = [mock_date_col]

        df = pd.DataFrame({"trade_date": ["20240615"], "col1": [1]})
        with patch("data.persistence.models.Base.metadata") as mock_meta:
            mock_meta.tables = {"test_table": mock_table}
            result = BaseDao._prepare_data_params(df, ["trade_date", "col1"], table_name="test_table")
            assert len(result) >= 1

    def test_nat_to_none(self):
        df = pd.DataFrame({"col1": [pd.NaT]})
        result = BaseDao._prepare_data_params(df, ["col1"])
        assert result[0][0] is None

    def test_numpy_int32_conversion(self):
        df = pd.DataFrame({"col1": [np.int32(42)]})
        result = BaseDao._prepare_data_params(df, ["col1"])
        assert result[0][0] == 42
        assert isinstance(result[0][0], int)

    def test_numpy_float32_conversion(self):
        df = pd.DataFrame({"col1": [np.float32(3.14)]})
        result = BaseDao._prepare_data_params(df, ["col1"])
        assert isinstance(result[0][0], float)

    def test_regular_value_passthrough(self):
        df = pd.DataFrame({"col1": ["hello"]})
        result = BaseDao._prepare_data_params(df, ["col1"])
        assert result[0][0] == "hello"

    def test_string_dtype_no_error(self):
        df = pd.DataFrame({"code": ["000001", "000002"], "value": [1, 2]})
        df["code"] = df["code"].astype(pd.StringDtype())
        result = BaseDao._prepare_data_params(df, ["code", "value"])
        assert result is not None
        assert len(result) == 2
        assert result[0][0] == "000001"
        assert result[0][1] == 1

    def test_mixed_string_and_numeric_dtypes(self):
        df = pd.DataFrame(
            {
                "code": pd.array(["000001", "000002"], dtype=pd.StringDtype()),
                "price": np.float64(10.5),
                "volume": np.int64(1000),
            }
        )
        result = BaseDao._prepare_data_params(df, ["code", "price", "volume"])
        assert result is not None
        assert len(result) == 2
        assert result[0][0] == "000001"
        assert isinstance(result[0][1], float)
        assert isinstance(result[0][2], int)


class TestDecimalPreservation:
    """AUDIT5_02 §2.6: Decimal values should be preserved, not converted to float.

    asyncpg natively supports Decimal type. Converting to float loses precision
    for high-precision fields like adj_factor (Numeric(20,12)).
    """

    def test_decimal_preserved_not_converted_to_float(self):
        from decimal import Decimal

        df = pd.DataFrame({"col1": [Decimal("1.123456789012")]})
        result = BaseDao._prepare_data_params(df, ["col1"])
        assert result is not None
        assert isinstance(result[0][0], Decimal)
        assert result[0][0] == Decimal("1.123456789012")

    def test_decimal_high_precision_preserved(self):
        from decimal import Decimal

        df = pd.DataFrame(
            {
                "adj_factor": [Decimal("1.123456789012345678901234")],
            }
        )
        result = BaseDao._prepare_data_params(df, ["adj_factor"])
        assert result is not None
        assert isinstance(result[0][0], Decimal)
        assert result[0][0] == Decimal("1.123456789012345678901234")

    def test_decimal_with_multiple_rows(self):
        from decimal import Decimal

        df = pd.DataFrame(
            {
                "price": [Decimal("10.5"), Decimal("20.25"), Decimal("30.125")],
            }
        )
        result = BaseDao._prepare_data_params(df, ["price"])
        assert result is not None
        assert len(result) == 3
        for i, expected in enumerate([Decimal("10.5"), Decimal("20.25"), Decimal("30.125")]):
            assert isinstance(result[i][0], Decimal)
            assert result[i][0] == expected

    def test_decimal_none_preserved_as_none(self):
        from decimal import Decimal

        df = pd.DataFrame({"col1": [Decimal("1.5"), None, Decimal("3.5")]})
        result = BaseDao._prepare_data_params(df, ["col1"])
        assert result is not None
        assert len(result) == 3
        assert isinstance(result[0][0], Decimal)
        assert result[1][0] is None
        assert isinstance(result[2][0], Decimal)


class TestEngineDisposedErrorDBP01:
    @pytest.mark.asyncio
    async def test_write_db_disposed_raises_engine_disposed_error(self):
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        # review03-C11: 释放状态由 engine_provider 提供，替代旧 CacheManager._instance 模拟
        with patch("data.persistence.engine_provider.is_disposed", return_value=True):
            with pytest.raises(EngineDisposedError, match="Engine disposed, write rejected"):
                await dao._write_db("INSERT INTO t VALUES ($1)")

    @pytest.mark.asyncio
    async def test_read_db_disposed_raises_engine_disposed_error(self):
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        # review03-C11: 释放状态由 engine_provider 提供，替代旧 CacheManager._instance 模拟
        with patch("data.persistence.engine_provider.is_disposed", return_value=True):
            with pytest.raises(EngineDisposedError, match="Engine disposed, read rejected"):
                await dao._read_db("SELECT 1")

    @pytest.mark.asyncio
    async def test_read_db_select_disposed_raises_engine_disposed_error(self):
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        # review03-C11: 释放状态由 engine_provider 提供，替代旧 CacheManager._instance 模拟
        with patch("data.persistence.engine_provider.is_disposed", return_value=True):
            with pytest.raises(EngineDisposedError, match="Engine disposed, read rejected"):
                await dao._read_db_select(sa.select(1))

    @pytest.mark.asyncio
    async def test_save_upsert_disposed_raises_engine_disposed_error(self):
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        # review03-C11: 释放状态由 engine_provider 提供，替代旧 CacheManager._instance 模拟
        with patch("data.persistence.engine_provider.is_disposed", return_value=True):
            with pytest.raises(EngineDisposedError, match="Engine disposed, upsert rejected"):
                await dao._save_upsert(
                    pd.DataFrame({"a": [1]}),
                    "test_table",
                    ["a"],
                    ["a"],
                )

    @pytest.mark.asyncio
    async def test_write_db_sync_engine_none_raises_engine_disposed_error(self):
        mock_engine = MagicMock()
        mock_engine.sync_engine = None
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = None
            with pytest.raises(EngineDisposedError, match="sync_engine is None"):
                await dao._write_db("INSERT INTO t VALUES ($1)")

    def test_engine_disposed_error_is_runtime_error(self):
        assert issubclass(EngineDisposedError, RuntimeError)

    @pytest.mark.asyncio
    async def test_engine_disposed_error_catchable_by_caller(self):
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        caught = False
        # review03-C11: 释放状态由 engine_provider 提供，替代旧 CacheManager._instance 模拟
        with patch("data.persistence.engine_provider.is_disposed", return_value=True):
            try:
                await dao._write_db("INSERT INTO t VALUES ($1)")
            except EngineDisposedError:
                caught = True
        assert caught

    @pytest.mark.asyncio
    async def test_engine_disposed_error_catchable_as_runtime_error(self):
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        caught = False
        # review03-C11: 释放状态由 engine_provider 提供，替代旧 CacheManager._instance 模拟
        with patch("data.persistence.engine_provider.is_disposed", return_value=True):
            try:
                await dao._read_db("SELECT 1")
            except RuntimeError:
                caught = True
        assert caught

    @pytest.mark.asyncio
    async def test_write_not_disposed_works_normally(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            result = await dao._write_db("INSERT INTO t VALUES ($1)", params=(1,), conn=mock_conn)
            assert result == 1

    @pytest.mark.asyncio
    async def test_read_not_disposed_works_normally(self):
        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [(1, "test")]
        mock_result.keys.return_value = ["id", "name"]
        mock_conn.exec_driver_sql.return_value = mock_result
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=pd.DataFrame([(1, "test")], columns=["id", "name"]))
            result = await dao._read_db("SELECT * FROM t")
            assert isinstance(result, pd.DataFrame)


class TestPrepareRecordsNaNHandling:
    """Regression: _save_upsert's _prepare_records must convert all scalar NaN
    variants to None, while leaving non-scalar values (list/dict) untouched.

    Root cause: Tushare stock_basic returns NaN in VARCHAR columns (e.g. area),
    asyncpg rejects float('nan') for VARCHAR parameters.
    """

    @pytest.mark.asyncio
    async def test_float_nan_in_string_column_converted_to_none(self):
        """Core regression: float('nan') in object/string column → None."""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_pk = MagicMock()
        mock_col_pk.name = "ts_code"
        mock_col_pk.info = {}
        mock_col_area = MagicMock()
        mock_col_area.name = "area"
        mock_col_area.info = {}
        mock_table.columns = [mock_col_pk, mock_col_area]
        mock_table.c = {"ts_code": mock_col_pk, "area": mock_col_area}
        dao = BaseDao(mock_engine)

        captured_records = None

        async def capture_execute(stmt, chunk):
            nonlocal captured_records
            captured_records = chunk

        mock_conn.execute = capture_execute

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"stock_basic": mock_table}
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt

            df = pd.DataFrame(
                {
                    "ts_code": ["600166.SH", "600167.SH"],
                    "area": ["北京", float("nan")],
                }
            )
            await dao._save_upsert(df, "stock_basic", ["ts_code", "area"], ["ts_code"], conn=mock_conn)

        assert captured_records is not None
        assert captured_records[0]["area"] == "北京"
        assert captured_records[1]["area"] is None

    @pytest.mark.asyncio
    async def test_np_nan_converted_to_none(self):
        """np.nan in numeric column → None."""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_pk = MagicMock()
        mock_col_pk.name = "id"
        mock_col_pk.info = {}
        mock_col_val = MagicMock()
        mock_col_val.name = "value"
        mock_col_val.info = {}
        mock_table.columns = [mock_col_pk, mock_col_val]
        mock_table.c = {"id": mock_col_pk, "value": mock_col_val}
        dao = BaseDao(mock_engine)

        captured_records = None

        async def capture_execute(stmt, chunk):
            nonlocal captured_records
            captured_records = chunk

        mock_conn.execute = capture_execute

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt

            df = pd.DataFrame({"id": [1], "value": [np.nan]})
            await dao._save_upsert(df, "test_table", ["id", "value"], ["id"], conn=mock_conn)

        assert captured_records is not None
        assert captured_records[0]["value"] is None

    @pytest.mark.asyncio
    async def test_nat_converted_to_none(self):
        """pd.NaT in date column → None."""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_pk = MagicMock()
        mock_col_pk.name = "id"
        mock_col_pk.info = {}
        mock_col_dt = MagicMock()
        mock_col_dt.name = "dt"
        mock_col_dt.info = {}
        mock_table.columns = [mock_col_pk, mock_col_dt]
        mock_table.c = {"id": mock_col_pk, "dt": mock_col_dt}
        dao = BaseDao(mock_engine)

        captured_records = None

        async def capture_execute(stmt, chunk):
            nonlocal captured_records
            captured_records = chunk

        mock_conn.execute = capture_execute

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt

            df = pd.DataFrame({"id": [1], "dt": [pd.NaT]})
            await dao._save_upsert(df, "test_table", ["id", "dt"], ["id"], conn=mock_conn)

        assert captured_records is not None
        assert captured_records[0]["dt"] is None

    @pytest.mark.asyncio
    async def test_list_value_not_converted_to_none(self):
        """list/dict values (JSONB) must NOT be touched by NaN cleaning."""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_pk = MagicMock()
        mock_col_pk.name = "id"
        mock_col_pk.info = {}
        mock_col_data = MagicMock()
        mock_col_data.name = "data"
        mock_col_data.info = {}
        mock_table.columns = [mock_col_pk, mock_col_data]
        mock_table.c = {"id": mock_col_pk, "data": mock_col_data}
        dao = BaseDao(mock_engine)

        captured_records = None

        async def capture_execute(stmt, chunk):
            nonlocal captured_records
            captured_records = chunk

        mock_conn.execute = capture_execute

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt

            json_data = [{"key": "val"}, [1, 2, 3]]
            df = pd.DataFrame({"id": [1, 2], "data": json_data})
            await dao._save_upsert(df, "test_table", ["id", "data"], ["id"], conn=mock_conn)

        assert captured_records is not None
        assert captured_records[0]["data"] == {"key": "val"}
        assert captured_records[1]["data"] == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_mixed_nan_and_valid_values(self):
        """Mixed row: some NaN, some valid — only NaN becomes None."""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_pk = MagicMock()
        mock_col_pk.name = "id"
        mock_col_pk.info = {}
        mock_col_name = MagicMock()
        mock_col_name.name = "name"
        mock_col_name.info = {}
        mock_col_val = MagicMock()
        mock_col_val.name = "val"
        mock_col_val.info = {}
        mock_table.columns = [mock_col_pk, mock_col_name, mock_col_val]
        mock_table.c = {"id": mock_col_pk, "name": mock_col_name, "val": mock_col_val}
        dao = BaseDao(mock_engine)

        captured_records = None

        async def capture_execute(stmt, chunk):
            nonlocal captured_records
            captured_records = chunk

        mock_conn.execute = capture_execute

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt

            df = pd.DataFrame(
                {
                    "id": [1, 2, 3],
                    "name": ["valid", float("nan"), "also_valid"],
                    "val": [1.0, np.nan, 3.0],
                }
            )
            await dao._save_upsert(df, "test_table", ["id", "name", "val"], ["id"], conn=mock_conn)

        assert captured_records is not None
        assert captured_records[0]["name"] == "valid"
        assert captured_records[0]["val"] == 1.0
        assert captured_records[1]["name"] is None
        assert captured_records[1]["val"] is None
        assert captured_records[2]["name"] == "also_valid"
        assert captured_records[2]["val"] == 3.0


class TestGuardedBegin:
    """Direct unit tests for BaseDao._guarded_begin covering all execution paths."""

    @pytest.mark.asyncio
    async def test_normal_begin_yields_connection(self):
        """Path 1: Normal engine.begin() yields a transaction connection."""
        mock_tx_conn = AsyncMock()
        mock_engine = MagicMock()
        mock_engine.begin.return_value.__aenter__ = AsyncMock(return_value=mock_tx_conn)
        mock_engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        dao = BaseDao(mock_engine)

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            async with dao._guarded_begin() as conn:
                assert conn is mock_tx_conn

    @pytest.mark.asyncio
    async def test_conn_provided_yields_directly(self):
        """Path 2: When conn is provided, yield it without starting a new transaction."""
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        existing_conn = AsyncMock()

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            async with dao._guarded_begin(conn=existing_conn) as conn:
                assert conn is existing_conn
            # engine.begin should NOT be called when conn is provided
            mock_engine.begin.assert_not_called()

    @pytest.mark.asyncio
    async def test_engine_none_raises_runtime_error(self):
        """Path 3: _check_engine raises RuntimeError when engine is None."""
        dao = BaseDao(None)

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            with pytest.raises(RuntimeError, match="Engine not initialized"):
                async with dao._guarded_begin():
                    pass

    @pytest.mark.asyncio
    async def test_cache_manager_disposed_raises_engine_disposed_error(self):
        """Path 4: _check_engine raises EngineDisposedError when engine is disposed."""
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)

        # review03-C11: 释放状态由 engine_provider 提供，替代旧 CacheManager._instance 模拟
        with patch("data.persistence.engine_provider.is_disposed", return_value=True):
            with pytest.raises(EngineDisposedError, match="Engine disposed"):
                async with dao._guarded_begin():
                    pass

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        """Path 5: CancelledError must propagate (R2 red line)."""
        mock_engine = MagicMock()
        mock_engine.begin.return_value.__aenter__ = AsyncMock(side_effect=asyncio.CancelledError())
        mock_engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        dao = BaseDao(mock_engine)

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            with pytest.raises(asyncio.CancelledError):
                async with dao._guarded_begin():
                    pass

    @pytest.mark.asyncio
    async def test_connection_closed_error_converts_to_engine_disposed(self):
        """Path 6: Connection-closed errors are converted to EngineDisposedError."""
        mock_engine = MagicMock()
        mock_engine.begin.return_value.__aenter__ = AsyncMock(side_effect=Exception("no active connection"))
        mock_engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        dao = BaseDao(mock_engine)

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            with pytest.raises(EngineDisposedError, match="Engine disposed during guarded begin"):
                async with dao._guarded_begin():
                    pass

    @pytest.mark.asyncio
    async def test_database_closed_error_converts_to_engine_disposed(self):
        """Path 6 variant: 'database is closed' also converts to EngineDisposedError."""
        mock_engine = MagicMock()
        mock_engine.begin.return_value.__aenter__ = AsyncMock(side_effect=Exception("database is closed"))
        mock_engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        dao = BaseDao(mock_engine)

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            with pytest.raises(EngineDisposedError, match="Engine disposed during guarded begin"):
                async with dao._guarded_begin():
                    pass

    @pytest.mark.asyncio
    async def test_other_exception_propagates(self):
        """Path 7: Non-connection errors propagate unchanged."""
        mock_engine = MagicMock()
        mock_engine.begin.return_value.__aenter__ = AsyncMock(side_effect=ValueError("some other error"))
        mock_engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        dao = BaseDao(mock_engine)

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            with pytest.raises(ValueError, match="some other error"):
                async with dao._guarded_begin():
                    pass

    @pytest.mark.asyncio
    async def test_waits_for_maintenance_event(self):
        """Verify _guarded_begin waits for the maintenance event before proceeding."""
        mock_tx_conn = AsyncMock()
        mock_engine = MagicMock()
        mock_engine.begin.return_value.__aenter__ = AsyncMock(return_value=mock_tx_conn)
        mock_engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        dao = BaseDao(mock_engine)

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch.object(dao, "_get_maintenance_event") as mock_get_evt,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            mock_evt = AsyncMock()
            mock_evt.wait = AsyncMock()
            mock_get_evt.return_value = mock_evt

            async with dao._guarded_begin() as conn:
                assert conn is mock_tx_conn
            mock_evt.wait.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_registers_drain_counter_for_own_transaction(self):
        """D02-02: 自开事务（conn=None）在事务存续期间必须登记排空计数。"""

        barrier = MaintenanceBarrier()
        drains: list[bool] = []

        class _BeginCM:
            async def __aenter__(self):
                drains.append(await barrier.wait_drained(0.01))
                return AsyncMock()

            async def __aexit__(self, *exc):
                return False

        mock_engine = MagicMock()
        mock_engine.begin = MagicMock(side_effect=lambda: _BeginCM())
        dao = BaseDao(mock_engine)

        with patch.object(BaseDao, "_get_maintenance_barrier", return_value=barrier):
            async with dao._guarded_begin():
                pass

        assert drains == [False], "事务存续期间必须处于在途状态"
        assert await barrier.wait_drained(0.01) is True, "事务结束后排空计数必须回收"

    @pytest.mark.asyncio
    async def test_shared_conn_does_not_register_drain_counter(self):
        """D02-02: 共享连接分支不重复登记排空计数（外层事务已登记）。"""

        barrier = MaintenanceBarrier()
        mock_conn = AsyncMock()
        dao = BaseDao(MagicMock())

        with patch.object(BaseDao, "_get_maintenance_barrier", return_value=barrier):
            async with dao._guarded_begin(conn=mock_conn) as conn:
                assert conn is mock_conn
                assert await barrier.wait_drained(0.01) is True, "共享连接分支不得登记排空计数"

    @pytest.mark.asyncio
    async def test_conn_provided_skips_check_engine_when_engine_is_none(self):
        """When conn is provided but engine is None, _check_engine still runs first."""
        dao = BaseDao(None)

        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            # _check_engine should raise RuntimeError before reaching the conn passthrough
            with pytest.raises(RuntimeError, match="Engine not initialized"):
                async with dao._guarded_begin(conn=AsyncMock()):
                    pass


class TestBaseDaoReadDbSelect:
    """_read_db_select 的专项测试，覆盖 engine None/disposed/success/cancelled/suppress 分支。"""

    @pytest.mark.asyncio
    async def test_select_engine_none_raises(self):
        dao = BaseDao(None)
        with pytest.raises(RuntimeError, match="Engine not initialized"):
            await dao._read_db_select(sa.select(1))

    @pytest.mark.asyncio
    async def test_select_engine_disposed_raises(self):
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        # review03-C11: 释放状态由 engine_provider 提供，替代旧 CacheManager._instance 模拟
        with patch("data.persistence.engine_provider.is_disposed", return_value=True):
            with pytest.raises(EngineDisposedError):
                await dao._read_db_select(sa.select(1))

    @pytest.mark.asyncio
    async def test_select_read_success(self):
        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [(1, "test")]
        mock_result.keys.return_value = ["id", "name"]
        mock_conn.execute.return_value = mock_result
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=pd.DataFrame([(1, "test")], columns=["id", "name"]))
            result = await dao._read_db_select(sa.select(1))
            assert isinstance(result, pd.DataFrame)
            assert list(result.columns) == ["id", "name"]

    @pytest.mark.asyncio
    async def test_select_cancelled_error_propagates(self):
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = asyncio.CancelledError()
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            with pytest.raises(asyncio.CancelledError):
                await dao._read_db_select(sa.select(1))

    @pytest.mark.asyncio
    async def test_select_connection_error_raises_engine_disposed_when_suppressed(self):
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = Exception("no active connection")
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            with pytest.raises(EngineDisposedError):
                await dao._read_db_select(sa.select(1), suppress_errors=True)

    @pytest.mark.asyncio
    async def test_select_error_suppressed_returns_empty_df(self):
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = Exception("query error")
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            result = await dao._read_db_select(sa.select(1), suppress_errors=True)
            assert result.empty

    @pytest.mark.asyncio
    async def test_select_error_raises_when_not_suppressed(self):
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = Exception("query error")
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            with pytest.raises(Exception, match="query error"):
                await dao._read_db_select(sa.select(1), suppress_errors=False)


class TestBaseDaoReadDbMaxRowsAndParams:
    """_read_db 的 max_rows 限制与 list→tuple 参数转换。"""

    @pytest.mark.asyncio
    async def test_max_rows_exceeded_raises(self):
        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [(1,)] * 100
        mock_result.keys.return_value = ["id"]
        mock_conn.exec_driver_sql.return_value = mock_result
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with patch("data.cache.cache_manager.CacheManager") as mock_cm:
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            with pytest.raises(ValueError, match="exceeding max_rows limit"):
                await dao._read_db("SELECT 1", max_rows=10)

    @pytest.mark.asyncio
    async def test_max_rows_pushes_limit_to_sql(self):
        """PRF-06: max_rows 下推——原生 SQL 应追加顶层 LIMIT（DB 侧截断）。"""
        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = []
        mock_result.keys.return_value = []
        mock_conn.exec_driver_sql.return_value = mock_result
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            mock_tpm.return_value.run_async = AsyncMock(return_value=pd.DataFrame())
            await dao._read_db("SELECT id FROM t ORDER BY id", max_rows=10)
            got_sql = mock_conn.exec_driver_sql.call_args[0][0]
            assert got_sql == "SELECT id FROM t ORDER BY id\nLIMIT 11"

    @pytest.mark.asyncio
    async def test_max_rows_with_existing_limit_does_not_duplicate_limit(self):
        """PRF-06: 原生 SQL 已含 LIMIT 时，不得重复追加 LIMIT 导致语法错误。"""
        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = []
        mock_result.keys.return_value = []
        mock_conn.exec_driver_sql.return_value = mock_result
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            mock_tpm.return_value.run_async = AsyncMock(return_value=pd.DataFrame())
            await dao._read_db("SELECT id FROM t ORDER BY id LIMIT 20", max_rows=50)
            got_sql = mock_conn.exec_driver_sql.call_args[0][0]
            assert got_sql == "SELECT id FROM t ORDER BY id LIMIT 20"

    @pytest.mark.asyncio
    async def test_max_rows_with_trailing_comment_uses_newline(self):
        """PRF-06: 原生 SQL 尾随单行注释时，追加的 LIMIT 必须位于新行，避免被注释吞没。"""
        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = []
        mock_result.keys.return_value = []
        mock_conn.exec_driver_sql.return_value = mock_result
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            mock_tpm.return_value.run_async = AsyncMock(return_value=pd.DataFrame())
            await dao._read_db("SELECT id FROM t -- 按主键查询\n", max_rows=10)
            got_sql = mock_conn.exec_driver_sql.call_args[0][0]
            assert got_sql == "SELECT id FROM t -- 按主键查询\nLIMIT 11"

    @pytest.mark.asyncio
    async def test_max_rows_negative_raises_value_error(self):
        """PRF-06: 负数或非整数 max_rows 应立即抛出 ValueError。"""
        dao = BaseDao(MagicMock())
        with pytest.raises(ValueError, match="non-negative integer"):
            await dao._read_db("SELECT 1", max_rows=-1)

    @pytest.mark.asyncio
    async def test_list_params_converted_to_tuple(self):
        mock_conn = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = []
        mock_result.keys.return_value = []
        mock_conn.exec_driver_sql.return_value = mock_result
        mock_engine = _setup_mock_engine_connect(mock_conn)
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=pd.DataFrame())
            await dao._read_db("SELECT 1 WHERE id IN ($1)", params=[1, 2, 3])
            call_args = mock_conn.exec_driver_sql.call_args
            assert isinstance(call_args[0][1], tuple)


class TestBaseDaoPrepareDataParamsDateConversionError:
    """_prepare_data_params 在 table_name 模式下日期转换失败的容错分支。"""

    def test_with_table_name_date_conversion_error(self):
        from sqlalchemy import Date

        mock_table = MagicMock()
        mock_date_col = MagicMock()
        mock_date_col.name = "trade_date"
        mock_date_col.type = Date()
        mock_table.columns = [mock_date_col]

        with patch("data.persistence.models.Base.metadata") as mock_meta:
            mock_meta.tables = {"test_table": mock_table}
            df = pd.DataFrame({"trade_date": ["invalid_date"]})
            result = BaseDao._prepare_data_params(df, ["trade_date"], "test_table")
            assert len(result) >= 1


class TestChunkedInQueryMultipleChunks:
    """chunked_in_query 多分片动态生成场景，补充 TestChunkedInQuery 的覆盖。"""

    @pytest.mark.asyncio
    async def test_multiple_chunks_dynamic(self):
        call_count = 0

        async def mock_read_fn(sql, params, **kwargs):
            nonlocal call_count
            call_count += 1
            return pd.DataFrame({"id": [call_count * 2 - 1, call_count * 2]})

        result = await BaseDao.chunked_in_query(
            mock_read_fn,
            "SELECT * FROM t WHERE id IN ({placeholders})",
            list(range(1, 7)),
            chunk_size=2,
        )
        assert len(result) == 6
        assert call_count == 3


class TestChunkedExecute:
    """Task 6.11 (ARCH-M5 / CQ-M4): _chunked_execute 公共分块方法。"""

    @pytest.mark.asyncio
    async def test_empty_values_returns_empty_list(self):
        db_fn = AsyncMock()
        results = await BaseDao._chunked_execute(
            db_fn,
            "SELECT * FROM t WHERE id IN ({placeholders})",
            [],
        )
        assert results == []
        db_fn.assert_not_called()

    @pytest.mark.asyncio
    async def test_single_chunk_returns_one_result(self):
        db_fn = AsyncMock(return_value=pd.DataFrame({"id": ["A", "B"]}))
        results = await BaseDao._chunked_execute(
            db_fn,
            "SELECT * FROM t WHERE id IN ({placeholders})",
            ["A", "B"],
            chunk_size=500,
        )
        assert len(results) == 1
        assert len(results[0]) == 2
        db_fn.assert_called_once()
        sql = db_fn.call_args[0][0]
        assert "$1" in sql and "$2" in sql

    @pytest.mark.asyncio
    async def test_multiple_chunks_preserve_order(self):
        codes = [f"{i:06d}.SH" for i in range(6)]
        db_fn = AsyncMock(
            side_effect=[
                pd.DataFrame({"ts_code": codes[:2]}),
                pd.DataFrame({"ts_code": codes[2:4]}),
                pd.DataFrame({"ts_code": codes[4:]}),
            ]
        )
        results = await BaseDao._chunked_execute(
            db_fn,
            "SELECT * FROM t WHERE ts_code IN ({placeholders})",
            codes,
            chunk_size=2,
        )
        assert db_fn.call_count == 3
        assert len(results) == 3
        assert len(results[0]) == 2
        assert len(results[1]) == 2
        assert len(results[2]) == 2

    @pytest.mark.asyncio
    async def test_none_results_preserved_not_filtered(self):
        """_chunked_execute 不负责过滤，None 结果应原样保留在列表中。"""
        db_fn = AsyncMock(side_effect=[pd.DataFrame({"id": ["A"]}), None])
        results = await BaseDao._chunked_execute(
            db_fn,
            "SELECT * FROM t WHERE id IN ({placeholders})",
            ["A", "B"],
            chunk_size=1,
        )
        assert len(results) == 2
        assert results[0] is not None
        assert results[1] is None

    @pytest.mark.asyncio
    async def test_callable_sql_template_with_start_idx(self):
        db_fn = AsyncMock(return_value=pd.DataFrame({"id": ["A"]}))
        passed_start_idx = None

        def sql_template_3(placeholders, chunk_len, start_idx):
            nonlocal passed_start_idx
            passed_start_idx = start_idx
            return f"SELECT * FROM t WHERE id IN ({placeholders}) LIMIT ${start_idx + chunk_len}"

        await BaseDao._chunked_execute(
            db_fn,
            sql_template_3,
            ["A"],
            extra_params=["prefix1"],
        )
        assert passed_start_idx == 2
        called_sql = db_fn.call_args[0][0]
        assert called_sql == "SELECT * FROM t WHERE id IN ($2) LIMIT $3"

    @pytest.mark.asyncio
    async def test_extra_params_and_params_fn_assembled(self):
        db_fn = AsyncMock(return_value=pd.DataFrame({"id": ["A"]}))

        def params_fn(chunk):
            return ["extra_suffix"]

        await BaseDao._chunked_execute(
            db_fn,
            "UPDATE t SET x=1 WHERE id IN ({placeholders}) AND status = $1",
            ["A"],
            extra_params=["status_val"],
            params_fn=params_fn,
        )
        call_params = db_fn.call_args[0][1]
        assert call_params[0] == "status_val"
        assert call_params[1] == "A"
        assert call_params[2] == "extra_suffix"

    @pytest.mark.asyncio
    async def test_db_kwargs_forwarded(self):
        db_fn = AsyncMock(return_value=pd.DataFrame({"id": ["A"]}))
        await BaseDao._chunked_execute(
            db_fn,
            "SELECT * FROM t WHERE id IN ({placeholders})",
            ["A"],
            suppress_errors=True,
        )
        assert db_fn.call_args[1].get("suppress_errors") is True

    @pytest.mark.asyncio
    async def test_boundary_exactly_chunk_size_single_call(self):
        """恰好 chunk_size 个值应只触发一次调用。"""
        values = [f"{i:06d}.SH" for i in range(500)]
        db_fn = AsyncMock(return_value=pd.DataFrame({"ts_code": values}))
        results = await BaseDao._chunked_execute(
            db_fn,
            "SELECT * FROM t WHERE ts_code IN ({placeholders})",
            values,
            chunk_size=500,
        )
        assert db_fn.call_count == 1
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_boundary_one_over_chunk_size_two_calls(self):
        """chunk_size+1 个值应触发两次调用。"""
        values = [f"{i:06d}.SH" for i in range(501)]
        db_fn = AsyncMock(
            side_effect=[
                pd.DataFrame({"ts_code": values[:500]}),
                pd.DataFrame({"ts_code": values[500:]}),
            ]
        )
        await BaseDao._chunked_execute(
            db_fn,
            "SELECT * FROM t WHERE ts_code IN ({placeholders})",
            values,
            chunk_size=500,
        )
        assert db_fn.call_count == 2


class TestReadDbSelectMaxRows:
    """review03-C4: _read_db_select 的 max_rows 安全阀在 suppress_errors=True 下也必须抛错。"""

    def _mk(self, rows):
        mock_engine = MagicMock()
        dao = BaseDao(mock_engine)
        mock_conn = AsyncMock()  # AsyncMock：await conn.execute(...) → mock_result
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [(i,) for i in range(rows)]
        mock_result.keys.return_value = ["id"]
        mock_conn.execute.return_value = mock_result
        mock_engine.connect.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_engine.connect.return_value.__aexit__ = AsyncMock(return_value=False)
        event_mock = MagicMock()
        event_mock.wait = AsyncMock(return_value=None)
        dao._get_maintenance_event = MagicMock(return_value=event_mock)
        return dao, mock_engine

    @pytest.mark.asyncio
    async def test_max_rows_exceeded_raises_despite_suppress(self):
        """suppress_errors=True（默认）不能吞掉 max_rows 超限——超限是查询错误而非 IO 失败。"""
        dao, mock_engine = self._mk(5)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = None
            mock_tpm.return_value.run_async = AsyncMock(
                return_value=pd.DataFrame([(i,) for i in range(5)], columns=["id"])
            )
            with pytest.raises(ValueError, match="max_rows"):
                await dao._read_db_select(sa.select(sa.literal_column("1").label("id")), max_rows=3)

    @pytest.mark.asyncio
    async def test_within_max_rows_returns_df(self):
        dao, mock_engine = self._mk(1)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = None
            mock_tpm.return_value.run_async = AsyncMock(return_value=pd.DataFrame([(1,)], columns=["id"]))
            df = await dao._read_db_select(sa.select(sa.literal_column("1").label("id")), max_rows=10)
            assert len(df) == 1

    @pytest.mark.asyncio
    async def test_max_rows_pushes_limit_to_stmt(self):
        """PRF-06: max_rows 下推——传给 DB 的 stmt 应带 limit 子句（DB 侧截断）。"""
        dao, mock_engine = self._mk(1)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = None
            mock_tpm.return_value.run_async = AsyncMock(return_value=pd.DataFrame([(1,)], columns=["id"]))
            stmt_in = sa.select(sa.literal_column("1").label("id"))
            await dao._read_db_select(stmt_in, max_rows=10)
            mock_conn = mock_engine.connect.return_value.__aenter__.return_value
            passed = mock_conn.execute.call_args[0][0]
            assert passed._limit == 11, "max_rows=10 应下推为 limit(11)"

    @pytest.mark.asyncio
    async def test_read_db_select_preserves_smaller_limit(self):
        """PRF-06: 业务 stmt 自带更小 limit(5) 时，max_rows=100 不得放大为 101。"""
        dao, mock_engine = self._mk(1)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = None
            mock_tpm.return_value.run_async = AsyncMock(return_value=pd.DataFrame([(1,)], columns=["id"]))
            stmt_in = sa.select(sa.literal_column("1").label("id")).limit(5)
            await dao._read_db_select(stmt_in, max_rows=100)
            mock_conn = mock_engine.connect.return_value.__aenter__.return_value
            passed = mock_conn.execute.call_args[0][0]
            assert passed._limit == 5, f"更小的 limit(5) 被错误覆盖为 {passed._limit}"

    @pytest.mark.asyncio
    async def test_read_db_select_caps_larger_limit(self):
        """PRF-06: 业务 stmt limit(200) 大于 max_rows=100 时，应下推截断为 limit(101)。"""
        dao, mock_engine = self._mk(1)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
        ):
            mock_cm._instance = None
            mock_tpm.return_value.run_async = AsyncMock(return_value=pd.DataFrame([(1,)], columns=["id"]))
            stmt_in = sa.select(sa.literal_column("1").label("id")).limit(200)
            await dao._read_db_select(stmt_in, max_rows=100)
            mock_conn = mock_engine.connect.return_value.__aenter__.return_value
            passed = mock_conn.execute.call_args[0][0]
            assert passed._limit == 101, f"超限 limit(200) 未被截断为 101，实际为 {passed._limit}"

    @pytest.mark.asyncio
    async def test_read_db_select_negative_raises_value_error(self):
        """PRF-06: 负数 max_rows 在 _read_db_select 中应立即抛出 ValueError。"""
        dao, _ = self._mk(1)
        stmt_in = sa.select(sa.literal_column("1").label("id"))
        with pytest.raises(ValueError, match="non-negative integer"):
            await dao._read_db_select(stmt_in, max_rows=-5)


class TestSaveUpsertLongTx:
    """review03-C2: conn=None 且行数超阈值 → 每块独立事务（begin 次数 = 块数）。"""

    @pytest.mark.asyncio
    async def test_oversize_commits_per_chunk(self):
        from data.persistence.daos import base_dao as bd_mod

        begins: list[int] = []
        mock_engine = MagicMock()

        class _BeginCM:
            def __init__(self):
                self._conn = AsyncMock()

            async def __aenter__(self):
                begins.append(1)
                return self._conn

            async def __aexit__(self, *exc):
                return False

        mock_engine.begin = MagicMock(side_effect=lambda: _BeginCM())
        dao = bd_mod.BaseDao(mock_engine)
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col = MagicMock()
        mock_col.name = "id"
        mock_table.c = {"id": mock_col}

        df = pd.DataFrame({"id": list(range(1001)), "name": ["x"] * 1001})
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"id": i, "name": "x"} for i in range(1001)], {}))
            mock_stmt = MagicMock()
            mock_stmt.excluded = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.on_conflict_do_nothing.return_value = mock_stmt
            with patch.object(bd_mod, "_LONG_TX_ROW_THRESHOLD", 2):
                result = await dao._save_upsert(df, "test_table", ["id", "name"], ["id"])
        assert result == 1001
        # records=1001 → 3 chunks（500/500/1）；阈值=2 → 每块独立事务 → begin 3 次
        assert len(begins) == 3, f"期望 3 个独立事务（每块一个 begin），实际 {len(begins)}"

    @pytest.mark.asyncio
    async def test_normal_size_keeps_single_transaction(self):
        from data.persistence.daos import base_dao as bd_mod

        begins: list[int] = []
        mock_engine = MagicMock()

        class _BeginCM:
            def __init__(self):
                self._conn = AsyncMock()

            async def __aenter__(self):
                begins.append(1)
                return self._conn

            async def __aexit__(self, *exc):
                return False

        mock_engine.begin = MagicMock(side_effect=lambda: _BeginCM())
        dao = bd_mod.BaseDao(mock_engine)
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col = MagicMock()
        mock_col.name = "id"
        mock_table.c = {"id": mock_col}

        df = pd.DataFrame({"id": [1, 2], "name": ["x", "y"]})
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"id": 1, "name": "x"}, {"id": 2, "name": "y"}], {}))
            mock_stmt = MagicMock()
            mock_stmt.excluded = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.on_conflict_do_nothing.return_value = mock_stmt
            # 默认阈值 20000 → 2 行走单事务 → begin 1 次
            result = await dao._save_upsert(df, "test_table", ["id", "name"], ["id"])
        assert result == 2
        assert len(begins) == 1, f"期望 1 次单事务 begin，实际 {len(begins)}"


class TestChunkedReadFailFast:
    """review03-C1: 读路径 chunk 失败显式化（fail-fast，弃部分结果，不静默吞错）。"""

    async def _flaky_read(self, sql, params, **kwargs):
        self._flaky_calls += 1
        if self._flaky_calls == 2:
            raise ConnectionError("chunk timeout")
        return pd.DataFrame({"id": params})

    @pytest.mark.asyncio
    async def test_chunk_failure_raises_database_query_error(self):
        """第二块失败 → gather 收集异常 → _chunked_execute 抛 DatabaseQueryError（fail-fast）。"""
        self._flaky_calls = 0
        values = list(range(700))  # 2 chunks（500 + 200）

        with pytest.raises(DatabaseQueryError, match="partial results discarded"):
            await BaseDao._chunked_execute(
                self._flaky_read,
                "SELECT * FROM t WHERE id IN ({placeholders})",
                values,
                chunk_size=500,
            )

    @pytest.mark.asyncio
    async def test_batch_partial_failure_returns_empty_with_error_log(self, caplog):
        """13 个 get_*_batch 的兜底：部分块失败 → 整体空 + logger.error（不静默返回残缺数据）。"""
        import logging

        dao = BaseDao(MagicMock())
        dao._read_db = AsyncMock(side_effect=ConnectionError("deadlock"))

        with caplog.at_level(logging.ERROR, logger="data.persistence.daos.base_dao"):
            df = await dao._batch_get_with_as_of_date(
                lambda as_of: ("SELECT x FROM t WHERE id IN ({placeholders})", None),
                [str(i) for i in range(700)],
                None,
                "failfast_test",
            )
        assert df.empty
        assert any("Chunked read failed" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_outer_cancellation_propagates(self):
        """外层 task 取消 → gather 抛 CancelledError（R2：取消必须传播）。"""

        async def never(sql, params, **kwargs):
            await asyncio.sleep(10)

        task = asyncio.create_task(
            BaseDao._chunked_execute(
                never,
                "SELECT * FROM t WHERE id IN ({placeholders})",
                list(range(700)),
                chunk_size=500,
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_chunk_engine_disposed_propagates_original(self):
        """R5：并发路径块抛 EngineDisposedError 必须原样传播，不包装为 DatabaseQueryError。"""

        async def disposed(sql, params, **kwargs):
            raise EngineDisposedError("engine disposed")

        with pytest.raises(EngineDisposedError, match="engine disposed"):
            await BaseDao._chunked_execute(
                disposed,
                "SELECT * FROM t WHERE id IN ({placeholders})",
                list(range(700)),
                chunk_size=500,
            )


class TestChunkedExecuteParallel:
    """Task 5.1 (PERF-M1 / DATA-D5): Verify parallel chunked execution produces
    correct results and limits concurrency to avoid connection pool exhaustion."""

    @pytest.mark.asyncio
    async def test_parallel_results_match_serial_order(self):
        """Parallel execution must return results in the same order as chunks were created."""
        codes = [f"{i:06d}.SH" for i in range(6)]
        # Each chunk returns a DataFrame with its chunk index for verification
        call_order: list[int] = []

        async def mock_db_fn(sql, params, **kwargs):
            # Determine which chunk this is by checking the params
            chunk_idx = int(params[0].split(".")[0])
            call_order.append(chunk_idx)
            return pd.DataFrame({"ts_code": params, "chunk_idx": [chunk_idx] * len(params)})

        results = await BaseDao._chunked_execute(
            mock_db_fn,
            "SELECT * FROM t WHERE ts_code IN ({placeholders})",
            codes,
            chunk_size=2,
        )
        # Results must be in chunk order (0,2,4) regardless of execution order
        assert len(results) == 3
        df_results = cast(list[pd.DataFrame], results)  # _chunked_execute 返回 union（含失败异常），此处窄化
        assert df_results[0]["chunk_idx"].iloc[0] == 0
        assert df_results[1]["chunk_idx"].iloc[0] == 2
        assert df_results[2]["chunk_idx"].iloc[0] == 4

    @pytest.mark.asyncio
    async def test_parallel_semaphore_limits_concurrency(self):
        """Verify semaphore limits concurrency to avoid pool exhaustion."""
        import asyncio

        from unittest.mock import patch

        active_count = 0
        max_active = 0
        lock = asyncio.Lock()

        async def mock_db_fn(sql, params, **kwargs):
            nonlocal active_count, max_active
            async with lock:
                active_count += 1
                max_active = max(max_active, active_count)
            await asyncio.sleep(0.01)
            async with lock:
                active_count -= 1
            return pd.DataFrame({"id": params})

        # Mock pool_size=5, so max_concurrent should be 5-2=3
        with patch(
            "utils.config_handler.ConfigHandler.get_db_connection_pool_size",
            return_value=5,
        ):
            values = list(range(20))
            await BaseDao._chunked_execute(
                mock_db_fn,
                "SELECT * FROM t WHERE id IN ({placeholders})",
                values,
                chunk_size=2,
            )
        # max_concurrent = min(10, 5-2) = 3
        assert max_active <= 3, f"Concurrency exceeded semaphore limit, max_active={max_active}"

    @pytest.mark.asyncio
    async def test_parallel_empty_values_returns_empty_list(self):
        """Empty values should return empty list without calling db_fn."""
        db_fn = AsyncMock()
        results = await BaseDao._chunked_execute(
            db_fn,
            "SELECT * FROM t WHERE id IN ({placeholders})",
            [],
        )
        assert results == []
        db_fn.assert_not_called()

    @pytest.mark.asyncio
    async def test_parallel_single_chunk_no_semaphore_overhead(self):
        """Single chunk should still work correctly with parallel infrastructure."""
        db_fn = AsyncMock(return_value=pd.DataFrame({"id": ["A", "B"]}))
        results = await BaseDao._chunked_execute(
            db_fn,
            "SELECT * FROM t WHERE id IN ({placeholders})",
            ["A", "B"],
            chunk_size=500,
        )
        assert len(results) == 1
        assert len(results[0]) == 2
        db_fn.assert_called_once()

    @pytest.mark.asyncio
    async def test_parallel_chunked_in_query_concatenates_correctly(self):
        """chunked_in_query should correctly concatenate parallel chunk results."""
        codes = [f"{i:06d}.SH" for i in range(6)]

        async def mock_read_fn(sql, params, **kwargs):
            return pd.DataFrame({"ts_code": params})

        result = await BaseDao.chunked_in_query(
            mock_read_fn,
            "SELECT * FROM t WHERE ts_code IN ({placeholders})",
            codes,
            chunk_size=2,
        )
        assert len(result) == 6
        assert set(result["ts_code"]) == set(codes)

    @pytest.mark.asyncio
    async def test_parallel_chunked_in_write_sums_correctly(self):
        """chunked_in_write should correctly sum parallel chunk results."""
        codes = [f"{i:06d}.SH" for i in range(6)]

        async def mock_write_fn(sql, params, **kwargs):
            return len(params)

        result = await BaseDao.chunked_in_write(
            mock_write_fn,
            "UPDATE t SET x=1 WHERE ts_code IN ({placeholders})",
            codes,
            chunk_size=2,
        )
        assert result == 6


class TestBatchGetWithAsOfDate:
    """P3-Duplicate-Batch-Get: _batch_get_with_as_of_date 模板单测。

    覆盖 as_of_date 双分支 + 空入参 + 异常兜底(CancelledError/EngineDisposedError/Exception)。
    模板消除 13 个 get_*_batch 方法的双分支重复(as_of_date 是否为 None)。
    """

    @pytest.mark.asyncio
    async def test_batch_get_with_as_of_date_none(self):
        """as_of_date=None 分支：sql_fn 接收 None，返回的 SQL 与 params_fn 直传 chunked_in_query。"""
        dao = BaseDao(MagicMock())
        captured = {}

        def sql_fn(as_of_date):
            captured["as_of_date"] = as_of_date
            return ("SELECT * FROM t WHERE id IN ({placeholders})", None)

        async def mock_chunked_in_query(read_fn, sql_template, ts_codes, *, params_fn=None, **kwargs):
            captured["sql_template"] = sql_template
            captured["params_fn"] = params_fn
            return pd.DataFrame({"id": ["A", "B"]})

        with patch.object(dao, "chunked_in_query", side_effect=mock_chunked_in_query):
            result = await dao._batch_get_with_as_of_date(sql_fn, ["A", "B"], None, "test_log_prefix")

        assert captured["as_of_date"] is None
        assert captured["sql_template"] == "SELECT * FROM t WHERE id IN ({placeholders})"
        assert captured["params_fn"] is None
        assert list(result["id"]) == ["A", "B"]

    @pytest.mark.asyncio
    async def test_batch_get_with_as_of_date_value(self):
        """as_of_date=date(2024,1,1) 分支：sql_fn 接收 date，返回带 as_of_date 参数的 SQL 与 params_fn。"""
        import datetime

        dao = BaseDao(MagicMock())
        captured = {}
        expected_date = datetime.date(2024, 1, 1)

        def sql_fn(as_of_date):
            captured["as_of_date"] = as_of_date
            return (
                "SELECT * FROM t WHERE id IN ({placeholders}) AND d <= $2",
                lambda chunk: [as_of_date],
            )

        async def mock_chunked_in_query(read_fn, sql_template, ts_codes, *, params_fn=None, **kwargs):
            captured["sql_template"] = sql_template
            captured["params_fn"] = params_fn(["A"]) if params_fn else None
            return pd.DataFrame({"id": ["A"]})

        with patch.object(dao, "chunked_in_query", side_effect=mock_chunked_in_query):
            result = await dao._batch_get_with_as_of_date(sql_fn, ["A"], expected_date, "test_log_prefix")

        assert captured["as_of_date"] == expected_date
        assert captured["sql_template"] == "SELECT * FROM t WHERE id IN ({placeholders}) AND d <= $2"
        assert captured["params_fn"] == [expected_date]
        assert list(result["id"]) == ["A"]

    @pytest.mark.asyncio
    async def test_batch_get_empty_ts_codes(self):
        """空入参返回空 DataFrame，sql_fn 不被调用。"""
        dao = BaseDao(MagicMock())
        sql_fn_called = False

        def sql_fn(as_of_date):
            nonlocal sql_fn_called
            sql_fn_called = True
            return ("SELECT 1", None)

        with patch.object(dao, "chunked_in_query") as mock_chunked:
            result = await dao._batch_get_with_as_of_date(sql_fn, [], None, "test_log_prefix")

        assert result.empty
        assert not sql_fn_called
        mock_chunked.assert_not_called()

    @pytest.mark.asyncio
    async def test_batch_get_cancelled_error(self):
        """asyncio.CancelledError 必须原样 raise（R2 红线）。"""
        dao = BaseDao(MagicMock())

        def sql_fn(as_of_date):
            return ("SELECT 1", None)

        with patch.object(dao, "chunked_in_query", side_effect=asyncio.CancelledError()):
            with pytest.raises(asyncio.CancelledError):
                await dao._batch_get_with_as_of_date(sql_fn, ["A"], None, "test_log_prefix")

    @pytest.mark.asyncio
    async def test_batch_get_engine_disposed(self):
        """EngineDisposedError 必须原样 raise（R5 红线）。"""
        dao = BaseDao(MagicMock())

        def sql_fn(as_of_date):
            return ("SELECT 1", None)

        with patch.object(dao, "chunked_in_query", side_effect=EngineDisposedError("engine disposed")):
            with pytest.raises(EngineDisposedError, match="engine disposed"):
                await dao._batch_get_with_as_of_date(sql_fn, ["A"], None, "test_log_prefix")

    @pytest.mark.asyncio
    async def test_batch_get_generic_exception(self):
        """Exception 降级返回空 DataFrame + logger.warning。"""
        dao = BaseDao(MagicMock())

        def sql_fn(as_of_date):
            return ("SELECT 1", None)

        with (
            patch.object(dao, "chunked_in_query", side_effect=RuntimeError("db error")),
            patch("data.persistence.daos.base_dao.logger") as mock_logger,
        ):
            result = await dao._batch_get_with_as_of_date(sql_fn, ["A"], None, "test_log_prefix")

        assert result.empty
        # log_prefix 与异常脱敏后字符串进入 warning 调用
        call_args = mock_logger.warning.call_args
        assert call_args is not None
        assert call_args[0][0] == "[%s] %s: %s"
        assert call_args[0][1] == "BaseDao"
        assert call_args[0][2] == "test_log_prefix"

    @pytest.mark.asyncio
    async def test_batch_get_post_process_invoked(self):
        """post_process 回调在 chunked_in_query 返回非空 DataFrame 时被调用。"""
        dao = BaseDao(MagicMock())
        post_called = {"count": 0}

        def sql_fn(as_of_date):
            return ("SELECT * FROM t WHERE id IN ({placeholders})", None)

        async def mock_chunked_in_query(read_fn, sql_template, ts_codes, *, params_fn=None, **kwargs):
            return pd.DataFrame({"id": ["A"], "rn": [1]})

        def post_process(df):
            post_called["count"] += 1
            return df.drop(columns=["rn"])

        with patch.object(dao, "chunked_in_query", side_effect=mock_chunked_in_query):
            result = await dao._batch_get_with_as_of_date(
                sql_fn, ["A"], None, "test_log_prefix", post_process=post_process
            )

        assert post_called["count"] == 1
        assert "rn" not in result.columns
        assert list(result["id"]) == ["A"]

    @pytest.mark.asyncio
    async def test_batch_get_post_process_skipped_on_empty(self):
        """post_process 在 chunked_in_query 返回空 DataFrame 时不被调用。"""
        dao = BaseDao(MagicMock())
        post_called = {"count": 0}

        def sql_fn(as_of_date):
            return ("SELECT * FROM t WHERE id IN ({placeholders})", None)

        async def mock_chunked_in_query(read_fn, sql_template, ts_codes, *, params_fn=None, **kwargs):
            return pd.DataFrame()

        def post_process(df):
            post_called["count"] += 1
            return df

        with patch.object(dao, "chunked_in_query", side_effect=mock_chunked_in_query):
            result = await dao._batch_get_with_as_of_date(
                sql_fn, ["A"], None, "test_log_prefix", post_process=post_process
            )

        assert post_called["count"] == 0
        assert result.empty


class TestLogAsyncOperationCoverage:
    """Task 6.2 (P3-M5-LogAsyncOperation-Coverage): 验证 @log_async_operation
    装饰器挂载于 DAO 层核心方法，且慢操作触发 WARNING 告警。

    DoD: ① _read_db/_read_db_select/_write_db/_save_upsert 全挂载
         ② cache_manager.read_db 直接 SQL 路径挂载
         ④ 新增慢操作告警单测（mock perf_counter 让耗时 > threshold，验证 logger.warning 触发）
    """

    def test_write_db_has_log_async_operation_decorator(self):
        """DoD ①: _write_db 挂载 @log_async_operation 装饰器。"""
        source = inspect.getsource(BaseDao._write_db)
        assert "@log_async_operation" in source

    def test_save_upsert_has_log_async_operation_decorator(self):
        """DoD ①: _save_upsert 挂载 @log_async_operation 装饰器。"""
        source = inspect.getsource(BaseDao._save_upsert)
        assert "@log_async_operation" in source

    def test_read_db_has_log_async_operation_decorator(self):
        """DoD ①: _read_db 挂载 @log_async_operation 装饰器（已存在，回归保护）。"""
        source = inspect.getsource(BaseDao._read_db)
        assert "@log_async_operation" in source

    def test_read_db_select_has_log_async_operation_decorator(self):
        """DoD ①: _read_db_select 挂载 @log_async_operation 装饰器（已存在，回归保护）。"""
        source = inspect.getsource(BaseDao._read_db_select)
        assert "@log_async_operation" in source

    def test_cache_manager_read_db_has_log_async_operation_decorator(self):
        """DoD ②: cache_manager.read_db 直接 SQL 路径挂载 @log_async_operation。"""
        from data.cache.cache_manager import CacheManager

        source = inspect.getsource(CacheManager.read_db)
        assert "@log_async_operation" in source

    def test_base_dao_has_at_least_4_log_async_operation_decorators(self):
        """DoD ①: grep @log_async_operation 在 base_dao.py 命中 ≥4 处。"""
        import data.persistence.daos.base_dao as base_dao_mod

        source = inspect.getsource(base_dao_mod.BaseDao)
        count = source.count("@log_async_operation")
        assert count >= 4, f"Expected >=4 @log_async_operation decorators, got {count}"

    @pytest.mark.asyncio
    async def test_write_db_slow_operation_triggers_warning(self, caplog):
        """DoD ④: _write_db 慢操作（>200ms threshold）触发 @log_async_operation WARNING。"""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        dao = BaseDao(mock_engine)

        call_count = [0]

        def mock_perf_counter():
            call_count[0] += 1
            return (call_count[0] - 1) * 0.3

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("time.perf_counter", side_effect=mock_perf_counter),
        ):
            mock_cm._instance = None
            with caplog.at_level(logging.WARNING):
                result = await dao._write_db("INSERT INTO t VALUES ($1)", params=(1,), conn=mock_conn)
                assert result == 1
            slow_warnings = [r for r in caplog.records if "SLOW" in r.message and ">200ms" in r.message]
            assert len(slow_warnings) >= 1, (
                f"Expected @log_async_operation SLOW warning with '>200ms', "
                f"got records: {[r.message for r in caplog.records]}"
            )

    @pytest.mark.asyncio
    async def test_save_upsert_slow_operation_triggers_warning(self, caplog):
        """DoD ④: _save_upsert 慢操作（>DAO_UPSERT_MS threshold）触发 @log_async_operation WARNING。"""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_table.c = {"a": mock_col_a}
        dao = BaseDao(mock_engine)

        call_count = [0]

        def mock_perf_counter():
            call_count[0] += 1
            return (call_count[0] - 1) * 21.0

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
            patch("time.perf_counter", side_effect=mock_perf_counter),
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"a": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            with caplog.at_level(logging.WARNING):
                result = await dao._save_upsert(pd.DataFrame({"a": [1]}), "test_table", ["a"], ["a"], conn=mock_conn)
                assert result == 1
            slow_warnings = [r for r in caplog.records if "SLOW" in r.message and ">20000ms" in r.message]
            assert len(slow_warnings) >= 1, (
                f"Expected @log_async_operation SLOW warning with '>20000ms', "
                f"got records: {[r.message for r in caplog.records]}"
            )


class TestSaveUpsertCoerceGate:
    """DAT-03: _save_upsert 将日期列 coerce 样本登记到 WriteQuality，供健康门控降级。"""

    @pytest.mark.asyncio
    async def test_coerce_stats_recorded_and_logged(self, caplog):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_id = MagicMock()
        mock_col_id.name = "id"
        mock_col_id.info = {}
        mock_col_date = MagicMock()
        mock_col_date.name = "trade_date"
        mock_col_date.info = {}
        mock_col_date.type = Date()
        mock_table.columns = [mock_col_id, mock_col_date]
        mock_table.c = {"id": mock_col_id, "trade_date": mock_col_date}

        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            # 模拟 _prepare_records：2 行记录中 1 行日期字段 coerce 置 NULL
            mock_tpm_instance.run_async = AsyncMock(
                return_value=(
                    [{"id": 1, "trade_date": "2024-01-01"}],
                    {"trade_date": {"count": 1, "samples": ["2024-01-"]}},
                )
            )
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt

            with caplog.at_level(logging.ERROR, logger="data.persistence.daos.base_dao"):
                await dao._save_upsert(
                    pd.DataFrame({"id": [1], "trade_date": ["2024-01-01"]}),
                    "test_table",
                    ["id", "trade_date"],
                    ["id"],
                    conn=mock_conn,
                )

        # 1) 脏日期不再静默：触发 error 告警
        assert any("日期字段无法解析已置 NULL" in r.message for r in caplog.records)
        # 2) 表级 coerce 率已登记（rows=1, coerced=1 → ratio=1.0），驱动健康门控降级
        ratio = WriteQuality().get_coerce_ratio("test_table")
        assert ratio == pytest.approx(1.0)
        assert WriteQuality().is_degraded("test_table") is True

    @pytest.mark.asyncio
    async def test_clean_coerce_not_degraded(self):
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_id = MagicMock()
        mock_col_id.name = "id"
        mock_col_id.info = {}
        mock_table.columns = [mock_col_id]
        mock_table.c = {"id": mock_col_id}

        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            # 无 coerce：coerce_stats 为空
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"id": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt

            await dao._save_upsert(
                pd.DataFrame({"id": [1]}),
                "test_table",
                ["id"],
                ["id"],
                conn=mock_conn,
            )

        assert WriteQuality().get_coerce_ratio("test_table") == pytest.approx(0.0)
        assert WriteQuality().is_degraded("test_table") is False

    @pytest.mark.asyncio
    async def test_dirty_date_coerce_real_prepare(self, caplog):
        """DAT-03/04: 真实执行 _prepare_records，非法日期被 coerce 置 NULL 并登记告警。"""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_id = MagicMock()
        mock_col_id.name = "id"
        mock_col_id.info = {}
        mock_col_date = MagicMock()
        mock_col_date.name = "dt"
        mock_col_date.info = {}
        mock_col_date.type = Date()
        mock_table.columns = [mock_col_id, mock_col_date]
        mock_table.c = {"id": mock_col_id, "dt": mock_col_date}

        captured = None

        async def capture_execute(stmt, chunk):
            nonlocal captured
            captured = chunk

        mock_conn.execute = capture_execute
        dao = BaseDao(mock_engine)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt

            df = pd.DataFrame({"id": [1, 2], "dt": ["2024-01-01", "not-a-date"]})
            with caplog.at_level(logging.ERROR, logger="data.persistence.daos.base_dao"):
                await dao._save_upsert(df, "test_table", ["id", "dt"], ["id"], conn=mock_conn)

        # 脏日期被 coerce 置 NULL（非静默）
        assert captured is not None
        assert captured[1]["dt"] is None
        assert captured[0]["dt"] == datetime.date(2024, 1, 1)
        assert any("日期字段无法解析已置 NULL" in r.message for r in caplog.records)
        assert WriteQuality().is_degraded("test_table") is True

    @pytest.mark.asyncio
    async def test_failed_write_keeps_previous_coerce_stats(self):
        """写入失败不得以未落库的本次尝试覆盖上次成功统计（record_write 时序）。

        record_write 为「最近一次写入」覆盖式语义；若在 SQL 执行前登记，
        失败尝试（coerced=0）会清除该表已有的降级信号，健康门控在 24h 窗口内
        把「脏数据写入失败」误判为「最近写入干净」。修复后仅在执行成功路径登记。"""
        mock_engine = MagicMock()
        mock_conn = AsyncMock()
        mock_table = MagicMock()
        mock_col_id = MagicMock()
        mock_col_id.name = "id"
        mock_col_id.info = {}
        mock_table.columns = [mock_col_id]
        mock_table.c = {"id": mock_col_id}

        dao = BaseDao(mock_engine)
        # 预置上次成功写入的降级统计（rows=100, coerced=10 → ratio=0.1）
        WriteQuality().record_write("test_table", rows=100, coerced_rows=10)
        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
        ):
            mock_cm._instance = MagicMock()
            mock_cm._instance._disposed = False
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            # 本次尝试无 coerce（若被错误登记将覆盖为 ratio=0）
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"id": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt
            mock_conn.execute = AsyncMock(side_effect=RuntimeError("db down"))

            # 共享连接分支 suppress_errors 被忽略（P1-3），SQL 失败必须传播
            # （_save_upsert shared-conn 分支裸 raise 原始异常）
            with pytest.raises(RuntimeError, match="db down"):
                await dao._save_upsert(
                    pd.DataFrame({"id": [1]}),
                    "test_table",
                    ["id"],
                    ["id"],
                    conn=mock_conn,
                )

        # 上次成功统计未被失败尝试覆盖：降级信号保留
        assert WriteQuality().get_coerce_ratio("test_table") == pytest.approx(0.1)
        assert WriteQuality().is_degraded("test_table") is True


def _count_real_null(records: list[dict[str, Any]]) -> int:
    """统计真正的 NaN/NaT 残留（None 不为 NULL，不计入）。"""
    n = 0
    for rec in records:
        for v in rec.values():
            if v is None:
                continue
            if (isinstance(v, float) and math.isnan(v)) or v is pd.NaT:
                n += 1
    return n


class TestNormalizeRecordsFrame:
    """PRF-03: 提取的 _normalize_records_frame 单趟整帧归一化正确性。

    锁定「数值/字符串/NaT 的 NULL 统一由整帧 astype(object).where(notna, None)」
    与「仅删除逐列数值列冗余归一」后的输出等价性，覆盖报告强调的
    Decimal / pd.NA / 字符串字面量 "nan" 混入场景。
    """

    def test_numeric_nan_to_none_no_residual(self):
        df = pd.DataFrame(
            {
                "a_float": [1.0, np.nan, 3.0, None],
                "a_int": [1, 2, 3, 4],
                "a_bool": [True, False, True, np.nan],
            }
        )
        records, _ = _normalize_records_frame(df, [], [])
        assert records[1]["a_float"] is None
        assert records[3]["a_bool"] is None
        assert records[0]["a_float"] == 1.0
        assert _count_real_null(records) == 0

    def test_decimal_preserved(self):
        df = pd.DataFrame({"amt": pd.Series([Decimal("0.01"), None], dtype=object)})
        records, _ = _normalize_records_frame(df, [], [])
        assert records[0]["amt"] == Decimal("0.01")
        assert records[1]["amt"] is None

    def test_string_literal_nan_preserved(self):
        """字符串字面量 "nan" 不是 NaN，整帧归一后必须保留。"""
        df = pd.DataFrame({"code": ["nan", "ABC", np.nan]})
        records, _ = _normalize_records_frame(df, [], [])
        assert records[0]["code"] == "nan"
        assert records[1]["code"] == "ABC"
        assert records[2]["code"] is None

    def test_pd_na_to_none(self):
        df = pd.DataFrame({"note": [pd.NA, "x", None]})
        records, _ = _normalize_records_frame(df, [], [])
        assert records[0]["note"] is None
        assert records[1]["note"] == "x"
        assert records[2]["note"] is None

    def test_date_col_becomes_datetime_date(self):
        df = pd.DataFrame({"trade_date": ["2024-01-01", "not-a-date", "2024-01-03"]})
        records, coerce_stats = _normalize_records_frame(df, ["trade_date"], [])
        assert records[0]["trade_date"] == datetime.date(2024, 1, 1)
        assert records[2]["trade_date"] == datetime.date(2024, 1, 3)
        # 无法解析日期被 coerce 置 NULL，且登记告警样本
        assert records[1]["trade_date"] is None
        assert "trade_date" in coerce_stats
        assert coerce_stats["trade_date"]["count"] == 1

    def test_datetime_col_null_to_none(self):
        df = pd.DataFrame({"event_ts": pd.to_datetime(["2024-01-01 10:00", "2024-01-02 11:00", "2024-01-03 12:00"])})
        df.loc[2, "event_ts"] = pd.NaT
        records, _ = _normalize_records_frame(df, [], ["event_ts"])
        assert records[0]["event_ts"] is not None
        assert records[2]["event_ts"] is None
        assert _count_real_null(records) == 0

    def test_non_target_datetime64_ns_to_native_datetime(self):
        """非 target 的 datetime64[ns] 列仍需转 Python datetime 并去除 tz（该分支不可删）。"""
        df = pd.DataFrame({"ts": pd.to_datetime(["2024-01-01 10:00", "2024-01-01 11:00"]).astype("datetime64[ns]")})
        df.loc[1, "ts"] = pd.NaT
        records, _ = _normalize_records_frame(df, [], [])
        assert records[0]["ts"] == datetime.datetime(2024, 1, 1, 10, 0)
        assert records[1]["ts"] is None

    def test_combined_realistic_payload_no_residual(self):
        """报告强调的真实 DAO 载荷混入场景：全部 NA 归一为 None 且零真实残留。"""
        df = pd.DataFrame(
            {
                "trade_date": ["2024-01-01", "2024-01-02", "2024-01-03"],
                "event_ts": pd.to_datetime(["2024-01-01 10:00", "2024-01-02 11:00", "2024-01-03 12:00"]),
                "open": [np.nan, 1.5, 3.0],
                "volume": [1_000, np.nan, 3_000],
                "ts_code": ["nan", "000001.SZ", pd.NA],
                "fee": [Decimal("0.01"), Decimal("0.02"), Decimal("0.03")],
            }
        )
        df.loc[2, "event_ts"] = pd.NaT
        records, _ = _normalize_records_frame(df, ["trade_date"], ["event_ts"])
        assert len(records) == 3
        assert records[0]["open"] is None
        assert records[1]["volume"] is None
        assert records[0]["ts_code"] == "nan"  # 字符串字面量保留
        assert records[2]["ts_code"] is None  # pd.NA 归一为 None
        assert records[0]["trade_date"] == datetime.date(2024, 1, 1)
        assert records[2]["event_ts"] is None
        assert all(isinstance(r["fee"], Decimal) for r in records)
        assert _count_real_null(records) == 0

    def test_timezone_aware_datetime_converted_to_naive_datetime_and_nat_to_none(self):
        """PRF-03 补齐: 覆盖 PR 承诺的「时区 + NaT 混入」场景，验证 tz 剥离与多精度 datetime 原生转换。"""
        df = pd.DataFrame(
            {
                "ts_tz": pd.to_datetime(pd.Series(["2024-01-01 10:00:00+08:00", None])),
                "ts_us": pd.to_datetime(pd.Series(["2024-01-02 11:00:00", None])),  # pandas 2.0+ 默认 us 精度
            }
        )
        records, _ = _normalize_records_frame(df, [], [])
        # ts_tz 必须转换为 naive datetime.datetime，且 tzinfo 为 None
        assert type(records[0]["ts_tz"]) is datetime.datetime
        assert records[0]["ts_tz"].tzinfo is None
        assert records[0]["ts_tz"] == datetime.datetime(2024, 1, 1, 10, 0, 0)
        assert records[1]["ts_tz"] is None

        # ts_us 也必须转换为原生 datetime.datetime
        assert type(records[0]["ts_us"]) is datetime.datetime
        assert records[0]["ts_us"].tzinfo is None
        assert records[0]["ts_us"] == datetime.datetime(2024, 1, 2, 11, 0, 0)
        assert records[1]["ts_us"] is None

        assert _count_real_null(records) == 0

    def test_target_datetime_col_with_timezone_stripped_to_naive(self):
        """target_datetime_cols 若传入带时区时间戳/字符串，也应剥离时区转为 naive datetime。"""
        df = pd.DataFrame({"event_time": ["2024-01-01 10:00:00+08:00", None]})
        records, _ = _normalize_records_frame(df, [], ["event_time"])
        assert type(records[0]["event_time"]) is datetime.datetime
        assert records[0]["event_time"].tzinfo is None
        assert records[0]["event_time"] == datetime.datetime(2024, 1, 1, 10, 0, 0)
        assert records[1]["event_time"] is None
        assert _count_real_null(records) == 0

    def test_float_inf_normalized_to_none_and_counted_as_non_finite(self):
        """D2-16: ±inf 在 pd.notna 下为 True，必须按有限值判定归一为 None 并登记统计。"""
        df = pd.DataFrame({"close": [1.5, float("inf"), float("-inf"), np.nan]})
        records, stats = _normalize_records_frame(df, [], [])
        assert records[0]["close"] == 1.5
        assert records[1]["close"] is None
        assert records[2]["close"] is None
        assert records[3]["close"] is None  # 普通 NaN 由既有 NULL 归一处理
        assert stats == {"close": {"count": 2, "samples": [float("inf"), float("-inf")], "kind": "non_finite"}}
        assert _count_real_null(records) == 0

    def test_decimal_infinity_in_object_column_normalized(self):
        """D2-16: Decimal('Infinity') 混在 object 列中同样不得直送 NUMERIC。"""
        df = pd.DataFrame({"amount": pd.Series([Decimal("Infinity"), Decimal("-Infinity"), Decimal("1.5"), None])})
        records, stats = _normalize_records_frame(df, [], [])
        assert records[0]["amount"] is None
        assert records[1]["amount"] is None
        assert records[2]["amount"] == Decimal("1.5")
        assert records[3]["amount"] is None
        assert stats["amount"]["count"] == 2
        assert stats["amount"]["kind"] == "non_finite"

    def test_plain_nan_is_missing_not_non_finite(self):
        """D2-16: 合法缺失（float NaN / Decimal NaN）不得被误报为非有限值质量降级。"""
        df = pd.DataFrame(
            {
                "a": [np.nan, 1.0],
                "b": pd.Series([Decimal("NaN"), Decimal("2.5")], dtype=object),
            }
        )
        records, stats = _normalize_records_frame(df, [], [])
        assert records[0]["a"] is None
        assert records[0]["b"] is None
        assert stats == {}
        assert _count_real_null(records) == 0

    def test_string_literal_inf_not_treated_as_numeric_non_finite(self):
        """D2-16: 字符串列中的字面量 "inf" 不是数值，必须原样保留。"""
        df = pd.DataFrame({"note": ["inf", "normal", np.nan]})
        records, stats = _normalize_records_frame(df, [], [])
        assert records[0]["note"] == "inf"
        assert records[1]["note"] == "normal"
        assert records[2]["note"] is None
        assert stats == {}


class TestMaintenanceBarrier:
    """D1-07: 维护代际（epoch）与在途写入排空计数的契约。"""

    @pytest.mark.asyncio
    async def test_epoch_monotonic(self):
        barrier = MaintenanceBarrier()
        epoch_before = barrier.epoch
        assert barrier.bump_epoch() == epoch_before + 1
        assert barrier.bump_epoch() == epoch_before + 2
        assert barrier.epoch == epoch_before + 2

    @pytest.mark.asyncio
    async def test_wait_drained_blocks_until_last_writer_finishes(self):
        barrier = MaintenanceBarrier()
        barrier.begin_write()
        barrier.begin_write()
        drain_task = asyncio.create_task(barrier.wait_drained(1.0))
        await asyncio.sleep(0.01)
        assert not drain_task.done(), "仍有在途写入时不得判定排空"
        barrier.end_write()
        await asyncio.sleep(0.01)
        assert not drain_task.done(), "最后一个在途写入未结束前不得判定排空"
        barrier.end_write()
        assert await asyncio.wait_for(drain_task, timeout=1.0) is True

    @pytest.mark.asyncio
    async def test_wait_drained_times_out_without_leaking_counter(self):
        barrier = MaintenanceBarrier()
        barrier.begin_write()
        assert await barrier.wait_drained(0.01) is False, "超时须返回 False 而非永久阻塞"
        barrier.end_write()
        assert await barrier.wait_drained(0.01) is True
        # 多余的回收不得把计数变负或卡住排空判定
        barrier.end_write()
        assert await barrier.wait_drained(0.01) is True


class TestSaveUpsertMaintenanceEpoch:
    """D1-07: 超长批 UPSERT 的分块事务必须与维护窗口互斥。

    背景：``_save_upsert`` 在记录数超阈值时逐块独立事务；分块之间若发生清库
    重建或停机关闭引擎，剩余分块会把维护前准备的陈旧数据写入新库（或与维护
    期间 DDL 抢写）。修复后每块开事务前重新等待维护事件、复查引擎并校验维护
    代际/引擎身份，跨代际立即中止。
    """

    @staticmethod
    def _build_upsert_mocks(record_count: int):
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col = MagicMock()
        mock_col.name = "id"
        mock_table.c = {"id": mock_col}
        df = pd.DataFrame({"id": list(range(record_count)), "name": ["x"] * record_count})
        records = [{"id": i, "name": "x"} for i in range(record_count)]
        return df, mock_table, records

    @staticmethod
    def _enter_upsert_patches(mock_table, records, threshold: int = 2):
        from data.persistence.daos import base_dao as bd_mod

        mock_meta = MagicMock()
        mock_meta.tables = {"test_table": mock_table}
        mock_tpm_instance = MagicMock()
        mock_tpm_instance.run_async = AsyncMock(return_value=(records, {}))
        mock_stmt = MagicMock()
        mock_stmt.excluded = MagicMock()
        mock_stmt.on_conflict_do_nothing.return_value = mock_stmt
        return (
            patch.object(bd_mod, "_LONG_TX_ROW_THRESHOLD", threshold),
            patch("data.persistence.models.Base.metadata", mock_meta),
            patch("data.persistence.daos.base_dao.ThreadPoolManager", return_value=mock_tpm_instance),
            patch("data.persistence.daos.base_dao.pg_insert", return_value=mock_stmt),
        )

    @pytest.mark.asyncio
    async def test_epoch_change_aborts_remaining_chunks(self):
        """第一块提交后维护代际变化 → 后续分块不得再开事务，抛受控异常。"""
        from data.persistence.daos import base_dao as bd_mod

        barrier = MaintenanceBarrier()
        begins = 0

        class _BeginCM:
            async def __aenter__(self):
                nonlocal begins
                begins += 1
                if begins == 1:
                    # 模拟第一块提交后、下一块开始前进入维护窗口
                    barrier.bump_epoch()
                return AsyncMock()

            async def __aexit__(self, *exc):
                return False

        mock_engine = MagicMock()
        mock_engine.begin = MagicMock(side_effect=_BeginCM)
        dao = bd_mod.BaseDao(mock_engine)
        df, mock_table, records = self._build_upsert_mocks(1001)

        with ExitStack() as stack:
            stack.enter_context(patch.object(bd_mod.BaseDao, "_get_maintenance_barrier", return_value=barrier))
            for patch_ctx in self._enter_upsert_patches(mock_table, records):
                stack.enter_context(patch_ctx)
            with pytest.raises(MaintenanceGenerationChangedError, match="generation"):
                await dao._save_upsert(df, "test_table", ["id", "name"], ["id"])

        assert begins == 1, "跨代际后不得再开启后续分块事务"
        assert await barrier.wait_drained(0.1) is True, "中止后不得残留排空计数"

    @pytest.mark.asyncio
    async def test_chunk_waits_for_maintenance_window_before_aborting(self):
        """维护窗口期间后续分块不得抢写：必须先等待维护事件放行，再因代际变化中止。"""
        from data.persistence.daos import base_dao as bd_mod

        barrier = MaintenanceBarrier()
        maint_event = asyncio.Event()
        maint_event.set()
        loop = asyncio.get_running_loop()
        begins = 0
        maintenance_released_at: list[float] = []

        class _BeginCM:
            async def __aenter__(self):
                nonlocal begins
                begins += 1
                if begins == 1:
                    # 模拟维护窗口开启：阻塞新写入 + 递增代际，50ms 后放行
                    maint_event.clear()
                    barrier.bump_epoch()

                    async def _finish_maintenance():
                        await asyncio.sleep(0.05)
                        maintenance_released_at.append(loop.time())
                        maint_event.set()

                    asyncio.create_task(_finish_maintenance())
                return AsyncMock()

            async def __aexit__(self, *exc):
                return False

        mock_engine = MagicMock()
        mock_engine.begin = MagicMock(side_effect=_BeginCM)
        dao = bd_mod.BaseDao(mock_engine)
        df, mock_table, records = self._build_upsert_mocks(1001)

        with ExitStack() as stack:
            stack.enter_context(patch.object(bd_mod.BaseDao, "_get_maintenance_barrier", return_value=barrier))
            stack.enter_context(patch.object(bd_mod.BaseDao, "_get_maintenance_event", return_value=maint_event))
            for patch_ctx in self._enter_upsert_patches(mock_table, records):
                stack.enter_context(patch_ctx)
            with pytest.raises(MaintenanceGenerationChangedError) as exc_info:
                await dao._save_upsert(df, "test_table", ["id", "name"], ["id"])
            aborted_at = loop.time()

        message = str(exc_info.value)
        assert "epoch" in message and "remaining chunks discarded" in message

        assert begins == 1, "维护窗口期间不得开启新的分块事务（抢写）"
        assert maintenance_released_at, "维护窗口必须在放行前被观察到"
        assert aborted_at >= maintenance_released_at[0], "中止必须发生在维护放行之后"

    @pytest.mark.asyncio
    async def test_drain_counter_released_when_chunk_raises(self):
        """分块执行抛异常时排空计数必须回收，不得让维护窗口永久等待。"""
        from data.persistence.daos import base_dao as bd_mod

        barrier = MaintenanceBarrier()

        class _BeginCM:
            async def __aenter__(self):
                conn = AsyncMock()
                conn.execute = AsyncMock(side_effect=RuntimeError("chunk write failed"))
                return conn

            async def __aexit__(self, *exc):
                return False

        mock_engine = MagicMock()
        mock_engine.begin = MagicMock(side_effect=_BeginCM)
        dao = bd_mod.BaseDao(mock_engine)
        df, mock_table, records = self._build_upsert_mocks(1001)

        with ExitStack() as stack:
            stack.enter_context(patch.object(bd_mod.BaseDao, "_get_maintenance_barrier", return_value=barrier))
            for patch_ctx in self._enter_upsert_patches(mock_table, records):
                stack.enter_context(patch_ctx)
            with pytest.raises(RuntimeError, match="chunk write failed"):
                await dao._save_upsert(df, "test_table", ["id", "name"], ["id"])

        assert await barrier.wait_drained(0.1) is True, "异常路径不得泄漏排空计数"

    @pytest.mark.asyncio
    async def test_normal_size_registers_drain_counter_for_transaction(self):
        """D02-02: 日常批次（<= 阈值）在事务存续期间必须登记排空计数。

        旧行为（不登记）使 ``_enter_maintenance()`` 见 ``_active == 0`` 直接放行
        ``DROP SCHEMA`` / ``engine.dispose()``，与在途写事务碰撞。
        """
        from data.persistence.daos import base_dao as bd_mod

        barrier = MaintenanceBarrier()
        drains: list[bool] = []

        class _BeginCM:
            async def __aenter__(self):
                # 事务存续期间：维护窗口不得判定为已排空
                drains.append(await barrier.wait_drained(0.01))
                return AsyncMock()

            async def __aexit__(self, *exc):
                return False

        mock_engine = MagicMock()
        mock_engine.begin = MagicMock(side_effect=lambda: _BeginCM())
        dao = bd_mod.BaseDao(mock_engine)
        df, mock_table, records = self._build_upsert_mocks(2)

        with ExitStack() as stack:
            stack.enter_context(patch.object(bd_mod.BaseDao, "_get_maintenance_barrier", return_value=barrier))
            for patch_ctx in self._enter_upsert_patches(mock_table, records, threshold=20_000):
                stack.enter_context(patch_ctx)
            result = await dao._save_upsert(df, "test_table", ["id", "name"], ["id"])

        assert result == 2
        assert drains == [False], "事务存续期间必须处于在途状态（维护窗口须等待）"
        assert await barrier.wait_drained(0.01) is True, "事务结束后排空计数必须回收"

    @pytest.mark.asyncio
    async def test_generation_change_during_prepare_aborts_before_write(self):
        """D02-02: 日常批次在 ``_prepare_records`` 期间跨维护代际 → 构造 SQL 前中止。

        线程池 await 返回后若不复查代际，清库前准备的记录会直接落进新库。
        """
        from data.persistence.daos import base_dao as bd_mod

        barrier = MaintenanceBarrier()
        mock_engine = MagicMock()
        mock_engine.begin = MagicMock()
        dao = bd_mod.BaseDao(mock_engine)
        df, mock_table, records = self._build_upsert_mocks(1001)

        async def _prepare_then_maintenance(*_args, **_kwargs):
            # 模拟清库重建在 CPU 线程池转换期间发生
            barrier.bump_epoch()
            return records, {}

        mock_tpm_instance = MagicMock()
        mock_tpm_instance.run_async = AsyncMock(side_effect=_prepare_then_maintenance)
        mock_meta = MagicMock()
        mock_meta.tables = {"test_table": mock_table}
        mock_stmt = MagicMock()
        mock_stmt.excluded = MagicMock()
        mock_stmt.on_conflict_do_nothing.return_value = mock_stmt

        with (
            patch.object(bd_mod.BaseDao, "_get_maintenance_barrier", return_value=barrier),
            patch("data.persistence.models.Base.metadata", mock_meta),
            patch("data.persistence.daos.base_dao.ThreadPoolManager", return_value=mock_tpm_instance),
            patch("data.persistence.daos.base_dao.pg_insert", return_value=mock_stmt),
        ):
            with pytest.raises(MaintenanceGenerationChangedError, match="aborted before write"):
                await dao._save_upsert(df, "test_table", ["id", "name"], ["id"])

        mock_engine.begin.assert_not_called()
        assert await barrier.wait_drained(0.01) is True, "中止后不得残留排空计数"


class TestSharedConnMaintenanceNoDeadlock:
    """D02-02: ``_guarded_begin`` 内嵌 ``_save_upsert(conn=conn)`` 与并发维护窗口不得死锁。

    背景：共享事务连接分支若仍等待维护事件，维护方（等待外层次排空）与外层次（内层写
    卡在等待维护事件放行）互相等待，只能靠 drain 超时（30s）解开，且超时后维护照常
    继续——互斥实际失效。修复后共享连接分支只复查引擎、不等待维护事件。
    """

    @staticmethod
    def _build_patches(barrier, maint_event, tx_conn):
        from data.persistence.daos import base_dao as bd_mod

        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col = MagicMock()
        mock_col.name = "id"
        mock_table.c = {"id": mock_col}
        mock_meta = MagicMock()
        mock_meta.tables = {"test_table": mock_table}
        mock_stmt = MagicMock()
        mock_stmt.excluded = MagicMock()
        mock_stmt.on_conflict_do_nothing.return_value = mock_stmt
        mock_tpm_instance = MagicMock()
        mock_tpm_instance.run_async = AsyncMock(return_value=([{"id": 1, "name": "x"}], {}))

        class _BeginCM:
            async def __aenter__(self):
                return tx_conn

            async def __aexit__(self, *exc):
                return False

        mock_engine = MagicMock()
        mock_engine.begin = MagicMock(side_effect=lambda: _BeginCM())
        dao = bd_mod.BaseDao(mock_engine)

        return (
            dao,
            (
                patch.object(bd_mod.BaseDao, "_get_maintenance_barrier", return_value=barrier),
                patch.object(bd_mod.BaseDao, "_get_maintenance_event", return_value=maint_event),
                patch("data.persistence.models.Base.metadata", mock_meta),
                patch("data.persistence.daos.base_dao.ThreadPoolManager", return_value=mock_tpm_instance),
                patch("data.persistence.daos.base_dao.pg_insert", return_value=mock_stmt),
            ),
        )

    @pytest.mark.asyncio
    async def test_nested_upsert_not_blocked_by_concurrent_maintenance(self):
        from data.cache.cache_manager import CacheManager

        barrier = MaintenanceBarrier()
        maint_event = asyncio.Event()
        maint_event.set()
        tx_conn = AsyncMock()
        dao, patch_ctxs = self._build_patches(barrier, maint_event, tx_conn)

        # 用未初始化实例承载真实 _enter_maintenance / _exit_maintenance（仅需维护事件与屏障）
        maintenance_cm = CacheManager.__new__(CacheManager)
        worker_finished: list[float] = []
        maintenance_entered: list[float] = []
        loop = asyncio.get_running_loop()

        async def _worker():
            async with dao._guarded_begin() as conn:
                assert conn is tx_conn
                await asyncio.sleep(0.05)  # 让维护窗口在事务在途期间开启
                written = await dao._save_upsert(
                    pd.DataFrame({"id": [1], "name": ["x"]}),
                    "test_table",
                    ["id", "name"],
                    ["id"],
                    conn=conn,
                )
                assert written == 1
            worker_finished.append(loop.time())

        async def _maintenance():
            await asyncio.sleep(0.01)
            await maintenance_cm._enter_maintenance()
            maintenance_entered.append(loop.time())
            await maintenance_cm._exit_maintenance()

        with ExitStack() as stack:
            for patch_ctx in patch_ctxs:
                stack.enter_context(patch_ctx)
            worker_task = asyncio.create_task(_worker())
            maint_task = asyncio.create_task(_maintenance())
            # 5s 上限：若共享连接分支重新等待维护事件，这里会因 30s drain 超时而失败
            await asyncio.wait_for(asyncio.gather(worker_task, maint_task), timeout=5.0)

        assert worker_finished, "嵌套写必须完成（不得被维护窗口阻塞）"
        assert maintenance_entered, "维护窗口必须完成（不得与嵌套写互等）"
        assert maintenance_entered[0] >= worker_finished[0], "维护窗口必须在在途事务结束后再继续（互斥生效）"
        assert await barrier.wait_drained(0.05) is True, "结束后不得残留排空计数"


# D1-06 / R9：DB 异常绑定参数不得经日志 / traceback / 上抛异常泄露。
# 测试内凭据均为显式构造值，非真实密钥（R10）。
_TEST_BOUND_SECRET = "my-pin"
_TEST_DSN_PASSWORD = "fake-dsn-password"


class _FakePgError(Exception):
    """模拟 asyncpg 驱动异常（带 sqlstate 属性）。"""

    sqlstate: str

    def __init__(self, message: str, sqlstate: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


def _make_dbapi_error() -> DBAPIError:
    """构造携带短凭据与连接串的 DBAPIError（模拟 SQLAlchemy 对 asyncpg 的包装）。"""
    orig = _FakePgError(
        'duplicate key value violates unique constraint "app_state_pkey"; '
        f"dsn=postgresql+asyncpg://app_user:{_TEST_DSN_PASSWORD}@db.internal:5432/qtrading",
        "23505",
    )
    return DBAPIError(
        "INSERT INTO app_state (config_key, config_value) VALUES ($1, $2)",
        ("config_key", _TEST_BOUND_SECRET),
        orig,
    )


def _full_log_text(caplog) -> str:
    """渲染含 exc_info 的完整日志文本（record.getMessage 不含 traceback）。"""
    formatter = logging.Formatter("%(message)s")
    return "\n".join(formatter.format(record) for record in caplog.records)


class TestDbErrorRedaction:
    """D1-06 / R9：日志、traceback 与上抛异常均不得含绑定参数明文。"""

    @staticmethod
    def _assert_no_leak(text: str) -> None:
        assert _TEST_BOUND_SECRET not in text
        assert _TEST_DSN_PASSWORD not in text

    @pytest.mark.asyncio
    async def test_read_db_raises_sanitized_error_without_cause(self, caplog):
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = _make_dbapi_error()
        dao = BaseDao(_setup_mock_engine_connect(mock_conn))

        with caplog.at_level(logging.DEBUG):
            with pytest.raises(DatabaseQueryError) as exc_info:
                await dao._read_db("SELECT * FROM app_state", suppress_errors=False)

        message = str(exc_info.value)
        self._assert_no_leak(message)
        # 诊断要素保留：安全类名 + SQLSTATE
        assert "DBAPIError" in message
        assert "sqlstate=23505" in message
        # 原始异常链断开，调用方以 exc_info=True 记录也不会带出参数块
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__ is True
        self._assert_no_leak(_full_log_text(caplog))

    @pytest.mark.asyncio
    async def test_write_db_shared_conn_raises_sanitized_error(self, caplog):
        mock_conn = AsyncMock()
        mock_conn.exec_driver_sql.side_effect = _make_dbapi_error()
        dao = BaseDao(MagicMock())

        with caplog.at_level(logging.DEBUG):
            with pytest.raises(DatabaseQueryError) as exc_info:
                await dao._write_db(
                    "INSERT INTO app_state VALUES ($1, $2)",
                    params=("config_key", _TEST_BOUND_SECRET),
                    conn=mock_conn,
                )

        message = str(exc_info.value)
        self._assert_no_leak(message)
        assert "sqlstate=23505" in message
        assert exc_info.value.__cause__ is None
        self._assert_no_leak(_full_log_text(caplog))

    @pytest.mark.asyncio
    async def test_save_upsert_shared_conn_raises_sanitized_error(self, caplog):
        mock_conn = AsyncMock()
        mock_conn.execute.side_effect = _make_dbapi_error()
        mock_table = MagicMock()
        mock_table.columns = {}
        mock_col_a = MagicMock()
        mock_col_a.name = "a"
        mock_table.c = {"a": mock_col_a}
        dao = BaseDao(MagicMock())

        with (
            patch("data.cache.cache_manager.CacheManager") as mock_cm,
            patch("data.persistence.models.Base.metadata") as mock_meta,
            patch("data.persistence.daos.base_dao.ThreadPoolManager") as mock_tpm,
            patch("data.persistence.daos.base_dao.pg_insert") as mock_pg,
            caplog.at_level(logging.DEBUG),
        ):
            mock_cm._instance = None
            mock_meta.tables = {"test_table": mock_table}
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(return_value=([{"a": 1}], {}))
            mock_stmt = MagicMock()
            mock_pg.return_value = mock_stmt
            mock_stmt.excluded = MagicMock()
            mock_stmt.on_conflict_do_update.return_value = mock_stmt

            with pytest.raises(DatabaseQueryError) as exc_info:
                await dao._save_upsert(
                    pd.DataFrame({"a": [1]}),
                    "test_table",
                    ["a"],
                    ["a"],
                    conn=mock_conn,
                )

        message = str(exc_info.value)
        self._assert_no_leak(message)
        assert "sqlstate=23505" in message
        assert exc_info.value.__cause__ is None
        self._assert_no_leak(_full_log_text(caplog))

    @pytest.mark.asyncio
    async def test_chunked_execute_raises_sanitized_error(self):
        async def _failing_db_fn(sql, params, **kwargs):
            raise _make_dbapi_error()

        with pytest.raises(DatabaseQueryError) as exc_info:
            await BaseDao._chunked_execute(
                _failing_db_fn,
                "SELECT 1 WHERE id IN ({placeholders})",
                [1, 2],
            )

        message = str(exc_info.value)
        self._assert_no_leak(message)
        assert "sqlstate=23505" in message
        assert exc_info.value.__cause__ is None

    @pytest.mark.asyncio
    async def test_guarded_begin_raises_sanitized_error(self):
        engine = MagicMock()
        engine.begin.return_value.__aenter__ = AsyncMock(side_effect=_make_dbapi_error())
        engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        dao = BaseDao(engine)

        with pytest.raises(DatabaseQueryError) as exc_info:
            async with dao._guarded_begin():
                pass  # pragma: no cover - 建事务即失败

        self._assert_no_leak(str(exc_info.value))
        assert exc_info.value.__cause__ is None
