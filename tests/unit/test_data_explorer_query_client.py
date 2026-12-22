# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）, Optional 成员访问（mock 返回 None）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import datetime
import decimal
import threading
import time

import pytest
from unittest.mock import patch, MagicMock, AsyncMock
import pandas as pd
import sqlalchemy as sa
from sqlalchemy import create_engine as _real_create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import operators

from data.persistence.data_explorer_query_client import (
    DataExplorerQueryClient,
    FilterValidationError,
    validate_read_only_sql,
)

pytestmark = pytest.mark.unit


def _make_dm():
    """创建带 mock 引擎的 DataExplorerQueryClient 实例。

    注意：_engine 是只读 property，返回类级别 _shared_engine。
    必须设置 DataExplorerQueryClient._shared_engine 而非实例属性。
    方言设为 postgresql，使只读事务守卫（SET TRANSACTION READ ONLY）在替身上执行。

    D02-01：SQL 控制台改用独立只读引擎 ``_shared_explorer_engine``；此处让两者指向同一
    替身，使「浏览路径」与「控制台路径」的连接断言都落在同一个 mock 上（身份自检由
    ``TestSqlConsoleReadOnlyRoleBoundary`` 单独覆盖）。
    """
    DataExplorerQueryClient._shared_engine = MagicMock()
    DataExplorerQueryClient._shared_engine.dialect.name = "postgresql"
    DataExplorerQueryClient._shared_explorer_engine = DataExplorerQueryClient._shared_engine
    return DataExplorerQueryClient()


def _compile_sql(stmt: sa.Select) -> str:
    """以固定 PostgreSQL 方言编译语句，避免 SQL 文本断言受默认方言影响。"""
    return " ".join(str(stmt.compile(dialect=postgresql.dialect())).split())


def _where_expressions(stmt: sa.Select) -> list:
    """返回 WHERE 子句中的谓词列表；无 WHERE 时返回空列表。"""
    whereclause = stmt.whereclause
    if whereclause is None:
        return []
    clauses = getattr(whereclause, "clauses", None)
    return list(clauses) if clauses is not None else [whereclause]


def _assert_filter_predicate(predicate, column: str, operator, value) -> None:
    """断言单个谓词的字段、操作符与参数化绑定值（不依赖数据库方言）。"""
    assert isinstance(predicate, sa.sql.elements.BinaryExpression)
    assert predicate.left.name == column
    assert predicate.operator is operator
    # 过滤值必须以绑定参数出现而非 SQL 字面量（R4：SQL 参数化）
    assert isinstance(predicate.right, sa.sql.elements.BindParameter)
    assert predicate.right.value == value


def _assert_like_predicate(predicate, column: str, value) -> None:
    """LIKE 谓词必须对列 CAST 为字符串后参数化绑定（DATE/BIGINT/NUMERIC 亦可 LIKE）。"""
    assert isinstance(predicate, sa.sql.elements.BinaryExpression)
    assert predicate.operator is operators.like_op
    assert isinstance(predicate.left, sa.sql.expression.Cast)
    assert predicate.left.clause.name == column
    assert isinstance(predicate.right, sa.sql.elements.BindParameter)
    assert predicate.right.value == value


def _data_statements(executed: list) -> list:
    """剔除只读事务前置语句（SET / set_config），保留真正的数据查询语句。"""
    return [stmt for stmt in executed if "SET TRANSACTION" not in str(stmt) and "set_config" not in str(stmt)]


class TestDataExplorerQueryClientInit:
    def test_init(self):
        dm = DataExplorerQueryClient()
        assert dm._engine is None  # _shared_engine 为 None


class TestEnsureEngine:
    @patch("data.persistence.data_explorer_query_client.ConfigHandler")
    def test_no_db_url(self, mock_ch):
        mock_ch.get_db_url.return_value = None
        dm = DataExplorerQueryClient()
        with pytest.raises(RuntimeError, match="not configured"):
            dm._ensure_engine()

    @patch("data.persistence.data_explorer_query_client.ConfigHandler")
    def test_empty_string_db_url(self, mock_ch):
        """get_db_url() 返回空字符串（非 None）也应抛 RuntimeError"""
        mock_ch.get_db_url.return_value = ""
        dm = DataExplorerQueryClient()
        with pytest.raises(RuntimeError, match="not configured"):
            dm._ensure_engine()

    @patch("data.persistence.data_explorer_query_client.get_db_pool_config")
    @patch("data.persistence.data_explorer_query_client.sa.create_engine")
    @patch("data.persistence.data_explorer_query_client.ConfigHandler")
    def test_success(self, mock_ch, mock_create, mock_pool_config):
        mock_ch.get_db_url.return_value = "postgresql+asyncpg://user:pass@host/db"
        mock_pool_config.return_value = {
            "pool_size": 10,
            "max_overflow": 5,
            "pool_timeout": 30,
            "pool_recycle": 1800,
            "pool_pre_ping": True,
        }
        mock_create.return_value = MagicMock()
        dm = DataExplorerQueryClient()
        dm._ensure_engine()
        # Verify sync URL is used (asyncpg driver stripped)
        mock_create.assert_called_once()
        call_url = mock_create.call_args[0][0]
        assert "+asyncpg" not in call_url
        # D2-13: 连接建立超时经 connect_args 注入（libpq connect_timeout）
        assert mock_create.call_args.kwargs["connect_args"]["connect_timeout"] > 0

    @patch("data.persistence.data_explorer_query_client.get_db_pool_config")
    @patch("data.persistence.data_explorer_query_client.sa.create_engine")
    @patch("data.persistence.data_explorer_query_client.ConfigHandler")
    def test_hide_parameters_enabled(self, mock_ch, mock_create, mock_pool_config):
        """D02-02 / R9：同步引擎必须隐藏绑定参数，异常消息不得回显筛选值。"""
        mock_ch.get_db_url.return_value = "postgresql+asyncpg://user:pass@host/db"
        mock_pool_config.return_value = {}

        def _fake_create(_url, **kwargs):
            # 用真实 Engine 承接生产参数，断言可观测的公共属性而非 mock 内部状态
            return _real_create_engine("sqlite://", hide_parameters=kwargs["hide_parameters"])

        mock_create.side_effect = _fake_create
        dm = DataExplorerQueryClient()
        dm._ensure_engine()
        assert dm._engine.hide_parameters is True

    def test_already_initialized(self):
        dm = _make_dm()
        old_engine = dm._engine
        dm._ensure_engine()
        assert dm._engine is old_engine


class TestClose:
    def test_close_is_noop_does_not_dispose_shared_engine(self):
        """close() 是空操作，不释放共享引擎（由 close_all 统一管理）。"""
        dm = _make_dm()
        engine = dm._engine
        dm.close()
        # 引擎仍然存在
        assert dm._engine is engine

    def test_close_no_engine(self):
        """无引擎时 close() 不抛异常。"""
        dm = DataExplorerQueryClient()
        dm.close()  # 不应抛异常


class TestCloseAll:
    """验证 DataExplorerQueryClient.close_all() 关闭共享引擎。"""

    def teardown_method(self):
        DataExplorerQueryClient.close_all()

    def test_close_all_disposes_shared_engine(self):
        """close_all() 应 dispose 共享引擎并置为 None。"""
        dm = _make_dm()
        engine = DataExplorerQueryClient._shared_engine

        DataExplorerQueryClient.close_all()

        engine.dispose.assert_called_once()  # type: ignore[union-attr]
        assert DataExplorerQueryClient._shared_engine is None
        assert dm._engine is None  # property 返回 None

    def test_close_all_idempotent(self):
        """close_all() 幂等：多次调用不抛异常。"""
        _make_dm()
        DataExplorerQueryClient.close_all()
        DataExplorerQueryClient.close_all()  # 第二次调用不抛异常
        assert DataExplorerQueryClient._shared_engine is None

    def test_close_all_no_engine(self):
        """无引擎时 close_all() 不抛异常。"""
        DataExplorerQueryClient.close_all()  # 不应抛异常
        assert DataExplorerQueryClient._shared_engine is None

    def test_close_all_disposes_explorer_engine(self):
        """D02-01: close_all() 同时释放 SQL 控制台专用只读引擎。"""
        browse_engine = MagicMock()
        explorer_engine = MagicMock()
        DataExplorerQueryClient._shared_engine = browse_engine
        DataExplorerQueryClient._shared_explorer_engine = explorer_engine

        DataExplorerQueryClient.close_all()

        browse_engine.dispose.assert_called_once_with()
        explorer_engine.dispose.assert_called_once_with()
        assert DataExplorerQueryClient._shared_engine is None
        assert DataExplorerQueryClient._shared_explorer_engine is None


class TestGetAllTables:
    def test_success(self):
        dm = _make_dm()
        mock_insp = MagicMock()
        mock_insp.get_table_names.return_value = ["stock_basic", "daily_quotes"]
        with patch("data.persistence.data_explorer_query_client.sa.inspect", return_value=mock_insp):
            result = dm.get_all_tables()
            assert result == ["daily_quotes", "stock_basic"]

    def test_exception(self):
        dm = _make_dm()
        with patch(
            "data.persistence.data_explorer_query_client.sa.inspect",
            side_effect=Exception("error"),
        ):
            result = dm.get_all_tables()
            assert result == []


class TestGetTableSchema:
    def test_success(self):
        dm = _make_dm()
        mock_insp = MagicMock()
        mock_insp.get_columns.return_value = [
            {"name": "ts_code", "type": sa.String()},
            {"name": "trade_date", "type": sa.String()},
        ]
        with (
            patch.object(dm, "_validate_table_name"),
            patch("data.persistence.data_explorer_query_client.sa.inspect", return_value=mock_insp),
        ):
            result = dm.get_table_schema("stock_basic")
            assert len(result) == 2
            assert result[0]["name"] == "ts_code"

    def test_invalid_table(self):
        dm = _make_dm()
        with patch.object(dm, "_validate_table_name", side_effect=ValueError("Invalid")):
            result = dm.get_table_schema("invalid")
            assert result == []

    def test_exception(self):
        dm = _make_dm()
        with (
            patch.object(dm, "_validate_table_name"),
            patch(
                "data.persistence.data_explorer_query_client.sa.inspect",
                side_effect=Exception("error"),
            ),
        ):
            result = dm.get_table_schema("stock_basic")
            assert result == []


class TestGetTableCount:
    def test_success(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar.return_value = 100
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "ts_code"}]),
        ):
            result = dm.get_table_count("stock_basic")
            assert result == 100

    def test_with_filters(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar.return_value = 50
        executed: list = []

        def _record(stmt, *args, **kwargs):
            executed.append(stmt)
            return mock_result

        mock_conn.execute.side_effect = _record
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "ts_code"}]),
        ):
            result = dm.get_table_count("stock_basic", filters=[("ts_code", "=", "000001.SZ")])
            assert result == 50
            data_statements = _data_statements(executed)
            assert len(data_statements) == 1
            [predicate] = _where_expressions(data_statements[0])
            _assert_filter_predicate(predicate, "ts_code", operators.eq, "000001.SZ")
            assert "WHERE ts_code = %(" in _compile_sql(data_statements[0])

    def test_exception(self):
        """UIR-F13-002: 执行失败必须传播，不得 return 0 冒充空表。"""
        dm = _make_dm()
        with patch.object(dm, "_validate_table_name", side_effect=Exception("error")):
            with pytest.raises(Exception, match="error"):
                dm.get_table_count("invalid")

    def test_execute_failure_propagates(self):
        """已建 engine 后的执行错误（无 SELECT 权限/断连）原样传播而非返回 0。"""
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_conn.execute.side_effect = RuntimeError("permission denied for table stock_basic")
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with patch.object(dm, "_validate_table_name"):
            with pytest.raises(RuntimeError, match="permission denied"):
                dm.get_table_count("stock_basic")

    def test_empty_table_returns_zero(self):
        """合法空表（COUNT 返回 0/None）仍返回 0。"""
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar.return_value = None
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with patch.object(dm, "_validate_table_name"):
            assert dm.get_table_count("stock_basic") == 0


class TestValidateTableName:
    def test_valid(self):
        dm = _make_dm()
        with patch.object(dm, "get_all_tables", return_value=["stock_basic", "daily_quotes"]):
            dm._validate_table_name("stock_basic")

    def test_invalid(self):
        dm = _make_dm()
        with patch.object(dm, "get_all_tables", return_value=["stock_basic"]):
            with pytest.raises(ValueError, match="Invalid"):
                dm._validate_table_name("nonexistent")

    def test_sql_injection_drop_table(self):
        dm = _make_dm()
        with patch.object(dm, "get_all_tables", return_value=["stock_basic"]):
            with pytest.raises(ValueError, match="Invalid"):
                dm._validate_table_name("stock_basic; DROP TABLE stock_basic;--")

    def test_sql_injection_union(self):
        dm = _make_dm()
        with patch.object(dm, "get_all_tables", return_value=["stock_basic"]):
            with pytest.raises(ValueError, match="Invalid"):
                dm._validate_table_name("stock_basic UNION SELECT * FROM users--")

    def test_empty_string(self):
        dm = _make_dm()
        with patch.object(dm, "get_all_tables", return_value=["stock_basic"]):
            with pytest.raises(ValueError, match="Invalid"):
                dm._validate_table_name("")

    def test_whitespace_only(self):
        dm = _make_dm()
        with patch.object(dm, "get_all_tables", return_value=["stock_basic"]):
            with pytest.raises(ValueError, match="Invalid"):
                dm._validate_table_name("   ")

    def test_semicolon_injection(self):
        dm = _make_dm()
        with patch.object(dm, "get_all_tables", return_value=["stock_basic"]):
            with pytest.raises(ValueError, match="Invalid"):
                dm._validate_table_name(";")

    def test_comment_injection(self):
        dm = _make_dm()
        with patch.object(dm, "get_all_tables", return_value=["stock_basic"]):
            with pytest.raises(ValueError, match="Invalid"):
                dm._validate_table_name("--")

    def test_case_sensitive_rejection(self):
        dm = _make_dm()
        with patch.object(dm, "get_all_tables", return_value=["stock_basic"]):
            with pytest.raises(ValueError, match="Invalid"):
                dm._validate_table_name("STOCK_BASIC")

    def test_partial_name_rejection(self):
        dm = _make_dm()
        with patch.object(dm, "get_all_tables", return_value=["stock_basic"]):
            with pytest.raises(ValueError, match="Invalid"):
                dm._validate_table_name("stock")


class TestApplyFilters:
    def test_no_filters(self):
        stmt = sa.select(sa.text("*"))
        result = DataExplorerQueryClient._apply_filters(stmt, None)
        assert result is stmt

    def test_empty_filters(self):
        stmt = sa.select(sa.text("*"))
        result = DataExplorerQueryClient._apply_filters(stmt, [])
        assert result is stmt

    def test_with_eq_filter(self):
        stmt = sa.select(sa.text("*"))
        result = DataExplorerQueryClient._apply_filters(stmt, [("ts_code", "=", "000001.SZ")])
        assert isinstance(result, sa.Select)
        [predicate] = _where_expressions(result)
        _assert_filter_predicate(predicate, "ts_code", operators.eq, "000001.SZ")
        assert "WHERE ts_code = %(" in _compile_sql(result)

    def test_with_like_filter(self):
        stmt = sa.select(sa.text("*"))
        result = DataExplorerQueryClient._apply_filters(stmt, [("name", "LIKE", "银行")])
        assert isinstance(result, sa.Select)
        [predicate] = _where_expressions(result)
        # 无通配符的 LIKE 输入应自动包裹 %...%，并对列做字符串 CAST
        _assert_like_predicate(predicate, "name", "%银行%")
        assert "CAST(name AS VARCHAR) LIKE %(" in _compile_sql(result)

    def test_with_like_already_has_wildcard(self):
        stmt = sa.select(sa.text("*"))
        result = DataExplorerQueryClient._apply_filters(stmt, [("name", "LIKE", "%银行%")])
        assert isinstance(result, sa.Select)
        [predicate] = _where_expressions(result)
        # 已含通配符的 LIKE 输入不得被二次包裹
        _assert_like_predicate(predicate, "name", "%银行%")
        assert "CAST(name AS VARCHAR) LIKE %(" in _compile_sql(result)

    def test_like_on_date_and_numeric_columns_is_cast(self):
        """DATE/BIGINT/NUMERIC 列 LIKE 必须先 CAST 为字符串（否则 PG 报 date ~~ unknown）。"""
        for col_type in ("DATE", "BIGINT", "NUMERIC(18, 4)"):
            stmt = sa.select(sa.text("*"))
            result = DataExplorerQueryClient._apply_filters(
                stmt,
                [("col", "LIKE", "2026")],
                schema_cols={"col"},
                schema_types={"col": col_type},
            )
            [predicate] = _where_expressions(result)
            _assert_like_predicate(predicate, "col", "%2026%")
            assert "CAST(col AS VARCHAR) LIKE %(" in _compile_sql(result)

    def test_multiple_filters_are_all_applied(self):
        stmt = sa.select(sa.text("*"))
        result = DataExplorerQueryClient._apply_filters(
            stmt,
            [("ts_code", "=", "000001.SZ"), ("name", "LIKE", "银行")],
            schema_cols={"ts_code", "name"},
        )
        assert isinstance(result, sa.Select)
        predicates = _where_expressions(result)
        assert len(predicates) == 2
        _assert_filter_predicate(predicates[0], "ts_code", operators.eq, "000001.SZ")
        _assert_like_predicate(predicates[1], "name", "%银行%")
        compiled = _compile_sql(result)
        assert "WHERE ts_code = %(" in compiled
        assert "AND CAST(name AS VARCHAR) LIKE %(" in compiled

    def test_unsupported_operator(self):
        stmt = sa.select(sa.text("*"))
        result = DataExplorerQueryClient._apply_filters(stmt, [("col", "XOR", "val")])
        assert result is stmt

    def test_schema_col_whitelist(self):
        stmt = sa.select(sa.text("*"))
        result = DataExplorerQueryClient._apply_filters(stmt, [("invalid_col", "=", "val")], schema_cols={"ts_code"})
        assert result is stmt

    def test_schema_col_allowed(self):
        stmt = sa.select(sa.text("*"))
        result = DataExplorerQueryClient._apply_filters(stmt, [("ts_code", "=", "000001.SZ")], schema_cols={"ts_code"})
        assert isinstance(result, sa.Select)
        [predicate] = _where_expressions(result)
        _assert_filter_predicate(predicate, "ts_code", operators.eq, "000001.SZ")

    def test_all_operators(self):
        operator_map = {
            ">": (operators.gt, ">"),
            "<": (operators.lt, "<"),
            ">=": (operators.ge, ">="),
            "<=": (operators.le, "<="),
            "!=": (operators.ne, "!="),
        }
        for op, (expected_operator, sql_operator) in operator_map.items():
            stmt = sa.select(sa.text("*"))
            result = DataExplorerQueryClient._apply_filters(stmt, [("col", op, "val")], schema_cols={"col"})
            assert isinstance(result, sa.Select)
            [predicate] = _where_expressions(result)
            _assert_filter_predicate(predicate, "col", expected_operator, "val")
            assert f"WHERE col {sql_operator} %(" in _compile_sql(result)


class TestFilterTypeValidation:
    """D2-13: 比较操作符按反射列类型解析参数，非法值前置拒绝（不抛裸 DB 异常）。"""

    @staticmethod
    def _apply(col_type: str, op: str, value):
        stmt = sa.select(sa.text("*"))
        result = DataExplorerQueryClient._apply_filters(
            stmt,
            [("trade_date", op, value)],
            schema_cols={"trade_date"},
            schema_types={"trade_date": col_type},
        )
        [predicate] = _where_expressions(result)
        return result, predicate

    def test_date_column_parses_iso_value(self):
        _, predicate = self._apply("DATE", "=", "2026-03-21")
        _assert_filter_predicate(predicate, "trade_date", operators.eq, datetime.date(2026, 3, 21))

    def test_date_column_does_not_strip_dashes(self):
        """BUG 回归：2026-03-21 不得被剥成 20260321（与 DATE 列表示冲突）。"""
        result, predicate = self._apply("DATE", "=", "2026-03-21")
        assert predicate.right.value == datetime.date(2026, 3, 21)
        assert "20260321" not in _compile_sql(result)

    def test_date_column_accepts_yyyymmdd(self):
        _, predicate = self._apply("DATE", ">=", "20260321")
        assert predicate.right.value == datetime.date(2026, 3, 21)

    def test_timestamp_column_parses_iso(self):
        _, predicate = self._apply("TIMESTAMP WITHOUT TIME ZONE", "<", "2026-03-21T10:30:00")
        assert predicate.right.value == datetime.datetime(2026, 3, 21, 10, 30)

    def test_bigint_column_parses_integer(self):
        _, predicate = self._apply("BIGINT", ">", "123")
        _assert_filter_predicate(predicate, "trade_date", operators.gt, 123)

    def test_numeric_column_parses_decimal(self):
        _, predicate = self._apply("NUMERIC(18, 4)", "<=", "10.50")
        _assert_filter_predicate(predicate, "trade_date", operators.le, decimal.Decimal("10.50"))

    def test_text_column_value_passed_through(self):
        _, predicate = self._apply("TEXT", "=", "2026-03-21")
        _assert_filter_predicate(predicate, "trade_date", operators.eq, "2026-03-21")

    def test_array_type_not_coerced(self):
        _, predicate = self._apply("INTEGER[]", "=", "{1,2}")
        _assert_filter_predicate(predicate, "trade_date", operators.eq, "{1,2}")

    @pytest.mark.parametrize(
        ("col_type", "value"),
        [
            ("DATE", "2026/03/21"),
            ("DATE", "not-a-date"),
            ("BIGINT", "10.5"),
            ("BIGINT", "abc"),
            ("NUMERIC(18, 4)", "abc"),
        ],
    )
    def test_invalid_value_raises_readable_validation_error(self, col_type, value):
        stmt = sa.select(sa.text("*"))
        with pytest.raises(FilterValidationError) as exc_info:
            DataExplorerQueryClient._apply_filters(
                stmt,
                [("trade_date", ">", value)],
                schema_cols={"trade_date"},
                schema_types={"trade_date": col_type},
            )
        message = str(exc_info.value)
        assert "Invalid filter value" in message
        assert "trade_date" in message
        assert value in message


class TestReadOnlyGuards:
    """D2-13: 反射/计数/读行（含 5 万行导出）统一包裹只读受限事务。"""

    @staticmethod
    def _install_recording_conn(dm, result):
        conn = MagicMock()
        executed: list = []

        def _record(statement, *args, **kwargs):
            executed.append(statement)
            return result

        conn.execute.side_effect = _record
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        return executed

    def test_get_table_count_sets_read_only_and_timeout(self):
        dm = _make_dm()
        result = MagicMock()
        result.scalar.return_value = 7
        executed = self._install_recording_conn(dm, result)
        with patch.object(dm, "_validate_table_name"):
            assert dm.get_table_count("stock_basic") == 7

        texts = [str(statement) for statement in executed]
        assert texts[0] == "SET TRANSACTION READ ONLY"
        assert "set_config('statement_timeout', :v, true)" in texts[1]
        assert "count(" in texts[-1].lower()

    def test_query_table_sets_read_only_and_timeout(self):
        dm = _make_dm()
        result = MagicMock()
        result.fetchall.return_value = [("x",)]
        result.keys.return_value = ["c"]
        executed = self._install_recording_conn(dm, result)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "c", "type": "TEXT"}]),
        ):
            dm.query_table("stock_basic")

        texts = [str(statement) for statement in executed]
        assert texts[0] == "SET TRANSACTION READ ONLY"
        assert "set_config('statement_timeout', :v, true)" in texts[1]
        assert "SELECT" in texts[-1].upper()

    def test_export_page_size_query_uses_read_only_transaction(self):
        """5 万行导出（page_size=MAX_EXPORT_ROWS）同样走只读受限事务。"""
        dm = _make_dm()
        result = MagicMock()
        result.fetchall.return_value = [("x",)]
        result.keys.return_value = ["c"]
        executed = self._install_recording_conn(dm, result)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "c", "type": "TEXT"}]),
        ):
            dm.query_table("stock_basic", page=1, page_size=50000)

        texts = [str(statement) for statement in executed]
        assert texts[0] == "SET TRANSACTION READ ONLY"
        assert "set_config('statement_timeout', :v, true)" in texts[1]
        assert "LIMIT" in texts[-1].upper()

    def test_schema_reflected_once_per_query(self):
        """单次查询内复用反射 schema（过滤 + 排序不再重复反射）。"""
        dm = _make_dm()
        result = MagicMock()
        result.fetchall.return_value = []
        self._install_recording_conn(dm, result)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "c", "type": "TEXT"}]) as schema_mock,
        ):
            dm.query_table("stock_basic", filters=[("c", "LIKE", "x")], sort_col="c")

        assert schema_mock.call_count == 1
        assert schema_mock.call_args.args[0] == "stock_basic"


class TestQueryTable:
    def test_success(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [("000001.SZ",)]
        mock_result.keys.return_value = ["ts_code"]
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "ts_code"}]),
        ):
            result = dm.query_table("stock_basic")
            assert isinstance(result, pd.DataFrame)

    def test_empty_result(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = []
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "ts_code"}]),
        ):
            result = dm.query_table("stock_basic")
            assert result.empty

    def test_decimal_normalized(self):
        """DAT-10/11: query_table 对 Numeric 列 Decimal → float64 归一化。"""
        from decimal import Decimal

        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [(Decimal("10.5"), "000001.SZ")]
        mock_result.keys.return_value = ["price", "ts_code"]
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "ts_code"}]),
        ):
            result = dm.query_table("stock_basic")
            assert result["price"].dtype == "float64"
            assert result["price"].iloc[0] == 10.5
            assert pd.api.types.is_string_dtype(result["ts_code"])

    def test_with_sort(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [("000001.SZ",)]
        mock_result.keys.return_value = ["ts_code"]
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "ts_code"}]),
        ):
            result = dm.query_table("stock_basic", sort_col="ts_code", sort_asc=True)
            assert isinstance(result, pd.DataFrame)

    def test_with_invalid_sort_col(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [("000001.SZ",)]
        mock_result.keys.return_value = ["ts_code"]
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "ts_code"}]),
        ):
            result = dm.query_table("stock_basic", sort_col="invalid_col")
            assert isinstance(result, pd.DataFrame)

    def test_daily_quotes_default_sort(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [("000001.SZ",)]
        mock_result.keys.return_value = ["ts_code"]
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "ts_code"}]),
        ):
            result = dm.query_table("daily_quotes")
            assert isinstance(result, pd.DataFrame)

    def test_with_filters(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [("000001.SZ",)]
        mock_result.keys.return_value = ["ts_code"]
        executed: list = []

        def _record(stmt, *args, **kwargs):
            executed.append(stmt)
            return mock_result

        mock_conn.execute.side_effect = _record
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "ts_code"}]),
        ):
            result = dm.query_table("stock_basic", filters=[("ts_code", "=", "000001.SZ")])
            assert isinstance(result, pd.DataFrame)
            data_statements = _data_statements(executed)
            assert len(data_statements) == 1
            [predicate] = _where_expressions(data_statements[0])
            _assert_filter_predicate(predicate, "ts_code", operators.eq, "000001.SZ")
            assert "WHERE ts_code = %(" in _compile_sql(data_statements[0])

    def test_exception(self):
        """UIR-F13-002: 执行失败必须传播，不得返回空 DataFrame 冒充无数据。"""
        dm = _make_dm()
        with patch.object(dm, "_validate_table_name", side_effect=Exception("error")):
            with pytest.raises(Exception, match="error"):
                dm.query_table("invalid")

    def test_fetch_failure_propagates(self):
        """读行失败（列/参数不匹配等）原样传播而非返回空 DataFrame。"""
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_conn.execute.side_effect = RuntimeError("column does not exist")
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with (
            patch.object(dm, "_validate_table_name"),
            patch.object(dm, "get_table_schema", return_value=[{"name": "ts_code"}]),
        ):
            with pytest.raises(RuntimeError, match="does not exist"):
                dm.query_table("stock_basic")


class TestExecuteSql:
    def test_no_readonly_role_configured_fails_closed(self):
        """D02-01: 自动开通风失败（且无显式 URL）→ fail-closed 拒绝裸 SQL，不回退主库引擎。"""
        dm = DataExplorerQueryClient()
        with (
            patch(
                "data.persistence.data_explorer_query_client.get_explorer_readonly_db_url",
                return_value=None,
            ),
            patch(
                "data.persistence.data_explorer_query_client.get_explorer_readonly_password",
                return_value=None,
            ),
            patch.object(DataExplorerQueryClient, "_provision_readonly_role", return_value=None),
        ):
            result = dm.execute_sql("SELECT 1")
        assert result["success"] is False
        assert result["data"] is None
        assert "SQL console is disabled" in result["error"]
        # fail-closed 不创建任何控制台引擎（既不连主库也不连半配置的只读库）
        assert DataExplorerQueryClient._shared_explorer_engine is None

    def test_empty_query(self):
        dm = _make_dm()
        result = dm.execute_sql("")
        assert result["success"] is False
        assert "Empty" in result["error"]

    def test_non_select_statement(self):
        dm = _make_dm()
        result = dm.execute_sql("DELETE FROM stock_basic")
        assert result["success"] is False
        assert "SELECT" in result["error"]

    def test_dangerous_keyword(self):
        dm = _make_dm()
        result = dm.execute_sql("DROP TABLE stock_basic")
        assert result["success"] is False
        assert "Security" in result["error"]

    def test_select_success(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.keys.return_value = ["ts_code"]
        mock_result.fetchmany.return_value = [("000001.SZ",)]
        mock_conn.execution_options.return_value = mock_conn
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        result = dm.execute_sql("SELECT * FROM stock_basic")
        assert result["success"] is True
        assert isinstance(result["data"], pd.DataFrame)

    def test_select_decimal_normalized(self):
        """DAT-10/11: execute_sql 对 Numeric 列 Decimal → float64 归一化。"""
        from decimal import Decimal

        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.keys.return_value = ["price"]
        mock_result.fetchmany.return_value = [(Decimal("10.5"),), (Decimal("20.25"),)]
        mock_conn.execution_options.return_value = mock_conn
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        result = dm.execute_sql("SELECT * FROM stock_basic")
        assert result["success"] is True
        assert result["data"]["price"].dtype == "float64"
        assert result["data"]["price"].iloc[0] == 10.5

    def test_statement_timeout_set(self):
        """C6: execute_sql 必须设置会话级 statement_timeout，防止重查询挂住连接。"""
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.keys.return_value = ["ts_code"]
        mock_result.fetchmany.return_value = [("000001.SZ",)]
        executed: list = []

        def _record(sql, *args, **kwargs):
            executed.append(sql)
            return mock_result

        mock_conn.execution_options.return_value = mock_conn
        mock_conn.execute.side_effect = _record
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)

        result = dm.execute_sql("SELECT * FROM stock_basic")
        assert result["success"] is True
        sql_texts = [str(s) for s in executed]
        assert any("SET TRANSACTION READ ONLY" in t for t in sql_texts)
        # DAT-08: SET 不支持参数绑定，改用 set_config(..., true) 等价 SET LOCAL（仅当前事务生效）
        assert any("set_config('statement_timeout', :v, true)" in t for t in sql_texts)
        # 用户查询在 set_config 之后执行（语序校验）
        assert sql_texts.index([t for t in sql_texts if "SELECT * FROM stock_basic" in t][0]) > sql_texts.index(
            [t for t in sql_texts if "set_config('statement_timeout', :v, true)" in t][0]
        )

    def test_select_truncated(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.keys.return_value = ["ts_code"]
        mock_result.fetchmany.return_value = [("000001.SZ",)] * 2000
        mock_conn.execution_options.return_value = mock_conn
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        result = dm.execute_sql("SELECT * FROM stock_basic")
        assert result["success"] is True
        assert "truncated" in result["error"].lower()

    def test_unterminated_literal_rejected(self):
        """D02-01: 未闭合字符串在词法扫描阶段 fail-closed 拒绝，且不触库。"""
        dm = _make_dm()
        result = dm.execute_sql("SELECT 'unterminated")
        assert result["success"] is False
        assert "Parse" in result["error"]
        dm._engine.connect.assert_not_called()

    def test_unterminated_block_comment_rejected(self):
        dm = _make_dm()
        result = dm.execute_sql("SELECT 1 /* unterminated")
        assert result["success"] is False
        assert "Parse" in result["error"]
        dm._engine.connect.assert_not_called()

    def test_execution_error(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_conn.execution_options.return_value = mock_conn
        mock_conn.execute.side_effect = Exception("exec error")
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        result = dm.execute_sql("SELECT * FROM nonexistent")
        assert result["success"] is False

    def test_insert_blocked(self):
        dm = _make_dm()
        result = dm.execute_sql("INSERT INTO stock_basic VALUES (1)")
        assert result["success"] is False

    def test_update_blocked(self):
        dm = _make_dm()
        result = dm.execute_sql("UPDATE stock_basic SET name='x'")
        assert result["success"] is False

    def test_alter_blocked(self):
        dm = _make_dm()
        result = dm.execute_sql("ALTER TABLE stock_basic ADD col INT")
        assert result["success"] is False

    def test_create_blocked(self):
        dm = _make_dm()
        result = dm.execute_sql("CREATE TABLE test (id INT)")
        assert result["success"] is False

    def test_truncate_blocked(self):
        dm = _make_dm()
        result = dm.execute_sql("TRUNCATE TABLE stock_basic")
        assert result["success"] is False

    def test_execute_blocked(self):
        dm = _make_dm()
        result = dm.execute_sql("EXECUTE sp_test")
        assert result["success"] is False

    def test_grant_blocked(self):
        dm = _make_dm()
        result = dm.execute_sql("GRANT ALL ON stock_basic TO user")
        assert result["success"] is False

    def test_revoke_blocked(self):
        dm = _make_dm()
        result = dm.execute_sql("REVOKE ALL ON stock_basic FROM user")
        assert result["success"] is False

    def test_read_only_transaction_enforced(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.keys.return_value = ["col"]
        mock_result.fetchmany.return_value = [(1,)]
        mock_conn.execution_options.return_value = mock_conn
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)

        result = dm.execute_sql("SELECT 1")
        assert result["success"] is True

        mock_conn.execution_options.assert_called_once_with(isolation_level="REPEATABLE READ")

        execute_calls = mock_conn.execute.call_args_list
        assert len(execute_calls) >= 2
        first_sql = str(execute_calls[0][0][0])
        assert "READ ONLY" in first_sql.upper()

    def test_read_only_transaction_rejects_db_side_write(self):
        """P1-2: READ ONLY 事务作为第二道防线，拦截绕过关键字检查的写入。

        使用不含任何危险关键字的 SELECT 查询模拟 DB 端拒绝写入
        （如触发器导致的隐式写入被 READ ONLY 拦截）。
        """
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_conn.execution_options.return_value = mock_conn
        mock_conn.execute.side_effect = Exception("cannot execute INSERT in a read-only transaction")
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)

        result = dm.execute_sql("SELECT * FROM stock_basic WHERE ts_code = '000001.SZ'")
        assert result["success"] is False
        assert "read-only" in result["error"].lower()

    def test_select_into_blocked_by_keyword(self):
        """P1-2: SELECT...INTO 被关键字检查拦截（第一道防线）。

        SELECT INTO 在 PostgreSQL 中创建新表，属于 DDL 操作。
        语句首关键字仍是 SELECT，因此危险关键字检查是唯一的第一道防线。
        """
        dm = _make_dm()
        result = dm.execute_sql("SELECT * INTO temp_table FROM stock_basic")
        assert result["success"] is False
        assert "INTO" in result["error"]

    def test_copy_blocked(self):
        """P1-2: COPY 被安全检查拦截（语句首关键字或危险关键字检查）。

        COPY TO/FROM 可访问文件系统，是 PostgreSQL 特有的高危操作。
        语句首关键字 COPY 不在只读白名单内，在第一步即被拦截；
        关键字检查作为 defense-in-depth，防止首关键字误判。
        """
        dm = _make_dm()
        result = dm.execute_sql("COPY stock_basic TO '/tmp/data.csv'")
        assert result["success"] is False

    def test_dangerous_keyword_tab_bypass_blocked(self):
        dm = _make_dm()
        result = dm.execute_sql("DROP\tstock_basic")
        assert result["success"] is False
        assert "DROP" in result["error"]

    def test_dangerous_keyword_newline_bypass_blocked(self):
        dm = _make_dm()
        result = dm.execute_sql("DELETE\nFROM stock_basic")
        assert result["success"] is False
        assert "DELETE" in result["error"]

    def test_dangerous_keyword_comment_bypass_blocked(self):
        dm = _make_dm()
        result = dm.execute_sql("ALTER(--comment)stock_basic ADD col INT")
        assert result["success"] is False

    def test_dangerous_keyword_case_insensitive(self):
        dm = _make_dm()
        result = dm.execute_sql("drop table stock_basic")
        assert result["success"] is False
        assert "DROP" in result["error"]

    def test_safe_word_not_blocked(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.keys.return_value = ["col"]
        mock_result.fetchmany.return_value = [(1,)]
        mock_conn.execution_options.return_value = mock_conn
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        result = dm.execute_sql("SELECT * FROM stock_basic WHERE name = 'updated record'")
        assert result["success"] is True


class TestExecuteSqlManagedTableIsolation:
    """D2-01: SQL 控制台不得越界直读 Agent 受管表（迁移 0048 三表示）。

    应用层前置校验只是快失败提示；真正的安全边界是**独立只读 LOGIN 角色连接**
    （其 session_user 即受限角色，见 data_explorer_query_client 模块 docstring）。
    此处验证提示层，并断言控制台绝不使用 ``SET LOCAL ROLE`` 充当边界。
    """

    @staticmethod
    def _setup_conn(dm):
        """装配成功路径连接替身；返回 (mock_conn, executed_sql_texts)。"""
        mock_conn = MagicMock()
        mock_conn.execution_options.return_value = mock_conn
        data_result = MagicMock()
        data_result.keys.return_value = ["ts_code"]
        data_result.fetchmany.return_value = [("000001.SZ",)]
        executed: list[str] = []

        def _execute(statement, *args, **kwargs):
            executed.append(str(statement))
            return data_result

        mock_conn.execute.side_effect = _execute
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        return mock_conn, executed

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM agent_message",
            "select * from AGENT_MESSAGE",
            'SELECT * FROM "agent_message"',
            "SELECT * FROM public.agent_message",
            'SELECT * FROM public."AGENT_MESSAGE"',
            "SELECT * FROM pg_catalog.pg_class",
            "SELECT * FROM information_schema.tables",
            "SELECT * FROM stock_basic WHERE ts_code IN (SELECT ts_code FROM agent_message)",
            "WITH x AS (SELECT * FROM agent_message) SELECT * FROM x",
            "SELECT * FROM (TABLE agent_message) t",
            "SELECT query_to_xml('SELECT * FROM agent_message', true, true, '')",
            "SELECT table_to_xml('agent_message', true, false, '')",
            "SELECT \"pg_read_file\"('/etc/passwd')",
            "SELECT pg_read_file('/etc/passwd')",
            "SELECT lo_export(1, '/tmp/x')",
            "SELECT dblink_exec('host=x', 'SELECT 1')",
            "SELECT set_config('role', 'postgres', true)",
            'SELECT * FROM U&"agent\\005fmessage"',
            "SELECT 1; SELECT * FROM agent_message",
        ],
    )
    def test_rejects_agent_and_dangerous_queries(self, sql):
        """受管表/系统目录/任意执行函数/多语句/改角色一律前置拒绝，且不触库。"""
        dm = _make_dm()
        result = dm.execute_sql(sql)
        assert result["success"] is False
        assert result["data"] is None
        assert result["error"].startswith("Security Alert")
        dm._engine.connect.assert_not_called()

    def test_string_literal_mention_is_not_blocked(self):
        """字面量里出现 agent_ 只是文本，不构成越界读取（避免误伤）。"""
        dm = _make_dm()
        _, executed = self._setup_conn(dm)

        result = dm.execute_sql("SELECT * FROM stock_basic WHERE note = 'agent_message'")

        assert result["success"] is True
        assert any("SELECT * FROM stock_basic" in sql_text for sql_text in executed)

    def test_console_connects_with_dedicated_readonly_engine(self):
        """控制台查询只走专用只读引擎，且不再依赖 SET LOCAL ROLE 切角色。"""
        dm = _make_dm()
        _, executed = self._setup_conn(dm)

        result = dm.execute_sql("SELECT * FROM stock_basic")

        assert result["success"] is True
        assert any(text == "SELECT * FROM stock_basic" for text in executed)
        assert not any("SET LOCAL ROLE" in text for text in executed)
        # 只读事务与语句超时仍保留（defense-in-depth）
        assert executed[0] == "SET TRANSACTION READ ONLY"
        assert "set_config('statement_timeout', :v, true)" in executed[1]


class TestAppStateManagedTableIsolation:
    """D02-02: app_state 属受管表，目录与 SQL 控制台统一隔离。"""

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM app_state",
            "select * from APP_STATE",
            "SELECT * FROM App_State",
            'SELECT * FROM "app_state"',
            'SELECT * FROM "APP_STATE"',
            "SELECT * FROM public.app_state",
            'SELECT * FROM public."App_State"',
            'SELECT * FROM "public"."app_state"',
            "SELECT * FROM stock_basic WHERE ts_code IN (SELECT config_key FROM app_state)",
            "WITH x AS (SELECT * FROM app_state) SELECT * FROM x",
            "SELECT * FROM (TABLE app_state) t",
        ],
    )
    def test_validator_rejects_app_state_variants(self, sql):
        """大小写、双引号、schema 限定与嵌套引用形态一律前置拒绝。"""
        error = validate_read_only_sql(sql)
        assert isinstance(error, str)
        assert error.startswith("Security Alert")
        assert "app_state" in error.lower()

    def test_execute_sql_rejects_app_state_without_touching_db(self):
        dm = _make_dm()
        result = dm.execute_sql("SELECT * FROM app_state")
        assert result["success"] is False
        assert result["data"] is None
        assert result["error"].startswith("Security Alert")
        dm._engine.connect.assert_not_called()

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM stock_basic WHERE note = 'app_state'",
            "SELECT 'app_state' AS label",
            "SELECT 1 -- app_state",
            "SELECT 1 /* app_state */",
        ],
    )
    def test_literal_and_comment_mentions_not_blocked(self, sql):
        """字面量/注释里的 app_state 只是文本，不构成越界读取（避免误伤）。"""
        assert validate_read_only_sql(sql) is None

    def test_similar_table_name_not_blocked(self):
        """同前缀表名不是受管表本身，词边界匹配不得误伤。"""
        assert validate_read_only_sql("SELECT * FROM app_state_archive") is None

    def test_catalog_excludes_app_state(self):
        """数据页目录（浏览/导出共用）不得列出 app_state。"""
        dm = _make_dm()
        mock_insp = MagicMock()
        mock_insp.get_table_names.return_value = [
            "stock_basic",
            "app_state",
            "APP_STATE",
            "app_state_archive",
            "agent_message",
        ]
        with patch("data.persistence.data_explorer_query_client.sa.inspect", return_value=mock_insp):
            assert dm.get_all_tables() == ["app_state_archive", "stock_basic"]


class TestValidateReadOnlySqlLexer:
    """D02-01: 按 PostgreSQL 词法（standard_conforming_strings=on）阻断 \\' 失同步与多语句逃逸。"""

    @pytest.mark.parametrize(
        "sql",
        [
            r"SELECT 'a\' || (SELECT count(*) FROM agent_message) || 'b'",
            r"SELECT 'a\' || set_config('role', 'none', true) || 'b'",
            r"SELECT 'a\' || pg_read_file('PG_VERSION') || 'b'",
            r"SELECT 'a\'; RESET ROLE; SELECT * FROM agent_message; --'",
            r"SELECT 'a\'; COMMIT; BEGIN; DO $$ BEGIN PERFORM pg_sleep(1); END $$; --'",
        ],
    )
    def test_backslash_quote_payloads_rejected(self, sql):
        error = validate_read_only_sql(sql)
        assert isinstance(error, str)
        assert error.startswith("Security Alert")

    @pytest.mark.parametrize(
        "sql",
        [
            # E'...' 中 \\ 为字面反斜杠，其后的 ' 才是真正的收尾引号
            r"SELECT E'a\\'; RESET ROLE; SELECT * FROM agent_message; --'",
            r"SELECT E'a\\'; COMMIT; BEGIN; --'",
            "SELECT $$abc$$; RESET ROLE; --",
            "SELECT $tag$abc$tag$; COMMIT; --",
            # 嵌套块注释必须完整闭合，注释后的分号语句才是真实语句
            "SELECT 1 /* /* nested */ */; ROLLBACK; --",
            # 标识符允许内嵌 $（foo$bar$ 是一个标识符），不得误当 dollar-quote 吞掉后续语句
            "SELECT 1 AS foo$bar$; RESET ROLE; --",
            "SELECT 1 AS foo$$; COMMIT; --",
            # PostgreSQL 标识符允许任意非 ASCII 字节，非字母数字的非 ASCII 字符后同样不能开 dollar-quote
            "SELECT 1 AS a\u00b7$bar$; RESET ROLE; --",
        ],
    )
    def test_escaped_and_quoted_literal_variants_rejected(self, sql):
        error = validate_read_only_sql(sql)
        assert isinstance(error, str)
        assert error.startswith("Security Alert")

    def test_line_comment_ends_at_carriage_return(self):
        """PostgreSQL 行注释以 \\n 或 \\r 结束；\\r 后的分号语句必须按多语句拒绝。"""
        error = validate_read_only_sql("SELECT 1 --\r; DROP TABLE stock_basic;")
        assert isinstance(error, str)
        assert error.startswith("Security Alert")

    @pytest.mark.parametrize("sql", ['SELECT "unterminated', "SELECT $tag$unterminated"])
    def test_unterminated_constructs_fail_closed(self, sql):
        error = validate_read_only_sql(sql)
        assert isinstance(error, str)
        assert "Parse" in error

    @pytest.mark.parametrize(
        "sql",
        [
            "SET ROLE postgres",
            "RESET ROLE",
            "COMMIT",
            "ROLLBACK",
            "BEGIN",
            "START TRANSACTION",
            "SAVEPOINT s1",
            "DO $$ BEGIN END $$",
            "CALL p()",
            "DISCARD ALL",
            "LOCK TABLE stock_basic",
            "PREPARE p AS SELECT 1",
            "DEALLOCATE p",
            "LISTEN chan",
            "NOTIFY chan",
            "VACUUM stock_basic",
            "ANALYZE stock_basic",
            "CLUSTER stock_basic",
            "REINDEX TABLE stock_basic",
            "REFRESH MATERIALIZED VIEW mv",
            "CHECKPOINT",
        ],
    )
    def test_extended_dangerous_statements_rejected(self, sql):
        error = validate_read_only_sql(sql)
        assert isinstance(error, str)
        assert error.startswith("Security Alert")

    @pytest.mark.parametrize(
        "sql",
        [
            r"SELECT 'a\' AS x",
            "SELECT 'a''b' AS x",
            r"SELECT E'a\'b' AS x",
            "SELECT $$a;b$$ AS x",
            "SELECT $tag$a;b$tag$ AS x",
            "SELECT foo$bar$ FROM stock_basic",
            "SELECT 1 /* /* nested */ */",
            "SELECT 1 /* /* DROP TABLE stock_basic */ */",
            "SELECT 1 -- DROP TABLE stock_basic",
            "SELECT 'DROP TABLE stock_basic' AS x",
            "SELECT 'SET ROLE postgres' AS x",
            'SELECT 1 AS "a;b"',
            "SELECT 1;",
            "SELECT 1;;",
            "WITH x AS (SELECT 1) SELECT * FROM x",
        ],
    )
    def test_legal_read_only_queries_pass(self, sql):
        """字面量/注释/标识符内的分号与关键字不得误伤合法单条 SELECT。"""
        assert validate_read_only_sql(sql) is None


class TestDatabaseConfigServiceSQLInjection:
    @pytest.mark.asyncio
    async def test_create_database_rejects_invalid_name_semicolon(self):
        from data.persistence.db_config_service import DatabaseConfigService

        with patch("data.persistence.db_config_service.asyncpg.connect") as mock_connect:
            mock_conn = AsyncMock()
            mock_conn.execute = AsyncMock()
            mock_conn.close = AsyncMock()
            mock_connect.return_value = mock_conn
            ok, msg = await DatabaseConfigService.create_database(
                "localhost", 5432, "user", "pass", "test; DROP TABLE stock_basic"
            )
            assert ok is False
            assert "test; DROP TABLE stock_basic" in msg

    @pytest.mark.asyncio
    async def test_create_database_rejects_invalid_name_dash(self):
        from data.persistence.db_config_service import DatabaseConfigService

        with patch("data.persistence.db_config_service.asyncpg.connect") as mock_connect:
            mock_conn = AsyncMock()
            mock_conn.execute = AsyncMock()
            mock_conn.close = AsyncMock()
            mock_connect.return_value = mock_conn
            ok, msg = await DatabaseConfigService.create_database("localhost", 5432, "user", "pass", "test-db")
            assert ok is False
            assert "test-db" in msg

    @pytest.mark.asyncio
    async def test_create_database_rejects_invalid_name_space(self):
        from data.persistence.db_config_service import DatabaseConfigService

        with patch("data.persistence.db_config_service.asyncpg.connect") as mock_connect:
            mock_conn = AsyncMock()
            mock_conn.execute = AsyncMock()
            mock_conn.close = AsyncMock()
            mock_connect.return_value = mock_conn
            ok, msg = await DatabaseConfigService.create_database("localhost", 5432, "user", "pass", "test db")
            assert ok is False
            assert "test db" in msg

    @pytest.mark.asyncio
    async def test_create_database_rejects_invalid_name_starts_with_digit(self):
        from data.persistence.db_config_service import DatabaseConfigService

        with patch("data.persistence.db_config_service.asyncpg.connect") as mock_connect:
            mock_conn = AsyncMock()
            mock_conn.execute = AsyncMock()
            mock_conn.close = AsyncMock()
            mock_connect.return_value = mock_conn
            ok, msg = await DatabaseConfigService.create_database("localhost", 5432, "user", "pass", "1test")
            assert ok is False
            assert "1test" in msg

    @pytest.mark.asyncio
    async def test_create_database_accepts_valid_name(self):
        from data.persistence.db_config_service import DatabaseConfigService

        with patch("data.persistence.db_config_service.asyncpg.connect") as mock_connect:
            mock_conn = AsyncMock()
            mock_conn.execute = AsyncMock()
            mock_conn.close = AsyncMock()
            mock_connect.return_value = mock_conn
            ok, msg = await DatabaseConfigService.create_database("localhost", 5432, "user", "pass", "astock")
            assert ok is True

    @pytest.mark.asyncio
    async def test_create_database_accepts_underscore_name(self):
        from data.persistence.db_config_service import DatabaseConfigService

        with patch("data.persistence.db_config_service.asyncpg.connect") as mock_connect:
            mock_conn = AsyncMock()
            mock_conn.execute = AsyncMock()
            mock_conn.close = AsyncMock()
            mock_connect.return_value = mock_conn
            ok, msg = await DatabaseConfigService.create_database("localhost", 5432, "user", "pass", "my_database_v2")
            assert ok is True


class TestGetLatestTradeDate:
    def test_table_not_exists_returns_none(self):
        dm = _make_dm()
        with patch.object(dm, "get_all_tables", return_value=["stock_basic"]):
            result = dm.get_latest_trade_date()
            assert result is None

    def test_empty_result_returns_none(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar.return_value = None
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with patch.object(dm, "get_all_tables", return_value=["stock_basic", "daily_quotes"]):
            result = dm.get_latest_trade_date()
            assert result is None

    def test_valid_yyyymmdd_string(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar.return_value = "20250728"
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with patch.object(dm, "get_all_tables", return_value=["stock_basic", "daily_quotes"]):
            result = dm.get_latest_trade_date()
            assert result == "20250728"

    def test_valid_integer_date(self):
        dm = _make_dm()
        mock_conn = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar.return_value = 20250728
        mock_conn.execute.return_value = mock_result
        dm._engine.connect.return_value.__enter__ = MagicMock(return_value=mock_conn)
        dm._engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        with patch.object(dm, "get_all_tables", return_value=["stock_basic", "daily_quotes"]):
            result = dm.get_latest_trade_date()
            assert result == "20250728"

    def test_exception_returns_none(self):
        dm = _make_dm()
        with patch(
            "data.persistence.data_explorer_query_client.sa.inspect",
            side_effect=Exception("boom"),
        ):
            result = dm.get_latest_trade_date()
            assert result is None


class TestSqlConsoleReadOnlyRoleBoundary:
    """D02-01: 安全边界落在数据库层——控制台必须用专用只读 LOGIN 角色建连。

    未配置专用连接、或连接身份不是 ``qtrading_explorer_ro``（含 SUPERUSER /
    BYPASSRLS）时 fail-closed 拒绝裸 SQL；不得回退主库连接、不得依赖
    ``SET LOCAL ROLE``（它不改变 ``session_user``，单条 SELECT 内
    ``set_config('role','none',true)`` 即可提权回超级用户）。
    """

    _URL_PATCH = "data.persistence.data_explorer_query_client.get_explorer_readonly_db_url"
    _PASSWORD_PATCH = "data.persistence.data_explorer_query_client.get_explorer_readonly_password"

    @staticmethod
    def _fake_engine(identity_row, managed_select_count=0):
        """构造 create_engine 替身：身份自检返回 identity_row，受管表权限自检返回计数。"""
        engine = MagicMock()
        engine.dialect.name = "postgresql"
        conn = MagicMock()
        identity_result = MagicMock()
        identity_result.fetchone.return_value = identity_row
        managed_result = MagicMock()
        managed_result.scalar.return_value = managed_select_count
        conn.execute.side_effect = lambda stmt, *a, **k: (
            managed_result if "has_table_privilege" in str(stmt) else identity_result
        )
        engine.connect.return_value.__enter__ = MagicMock(return_value=conn)
        engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        return engine

    def test_provisioning_failure_returns_none(self):
        DataExplorerQueryClient._shared_explorer_engine = None
        with (
            patch(self._URL_PATCH, return_value=None),
            patch(self._PASSWORD_PATCH, return_value=None),
            patch.object(DataExplorerQueryClient, "_provision_readonly_role", return_value=None) as provision,
        ):
            assert DataExplorerQueryClient._ensure_explorer_engine() is None
        provision.assert_called_once_with()
        assert DataExplorerQueryClient._shared_explorer_engine is None

    def test_accepts_dedicated_readonly_role(self):
        engine = self._fake_engine(("qtrading_explorer_ro", False, False))
        with (
            patch(self._URL_PATCH, return_value="postgresql://qtrading_explorer_ro:pw@localhost:5432/astock"),
            patch("data.persistence.data_explorer_query_client.sa.create_engine", return_value=engine) as create,
        ):
            assert DataExplorerQueryClient._ensure_explorer_engine() is engine
            # R10/R9: 只读连接 URL 不得硬编码；口令由配置提供，且同步驱动被规范化
            assert "+asyncpg" not in create.call_args[0][0]
            assert create.call_args.kwargs["hide_parameters"] is True
        engine.dispose.assert_not_called()

    @pytest.mark.parametrize(
        "identity_row,managed_select_count",
        [
            (("postgres", False, False), 0),  # 身份不符：主库账号（可读 agent_*）
            (("qtrading_explorer_ro", True, False), 0),  # 超级用户
            (("qtrading_explorer_ro", False, True), 0),  # BYPASSRLS
            (None, 0),  # 角色不存在 / 查询无行
            (("qtrading_explorer_ro", False, False), 1),  # 受管表被授权（如 PUBLIC GRANT）
        ],
    )
    def test_rejects_non_least_privilege_identity(self, identity_row, managed_select_count):
        engine = self._fake_engine(identity_row, managed_select_count)
        with (
            patch(self._URL_PATCH, return_value="postgresql://someone:pw@localhost:5432/astock"),
            patch("data.persistence.data_explorer_query_client.sa.create_engine", return_value=engine),
        ):
            assert DataExplorerQueryClient._ensure_explorer_engine() is None
        # 校验不通过必须立即释放引擎，且不缓存为可用控制台引擎
        engine.dispose.assert_called_once_with()
        assert DataExplorerQueryClient._shared_explorer_engine is None

    def test_rejects_non_postgresql_dialect(self):
        engine = self._fake_engine(("qtrading_explorer_ro", False, False))
        engine.dialect.name = "sqlite"
        with (
            patch(self._URL_PATCH, return_value="sqlite://"),
            patch("data.persistence.data_explorer_query_client.sa.create_engine", return_value=engine),
        ):
            assert DataExplorerQueryClient._ensure_explorer_engine() is None
        engine.dispose.assert_called_once_with()

    def test_engine_creation_failure_fails_closed(self):
        with (
            patch(self._URL_PATCH, return_value="postgresql://someone:pw@localhost:5432/astock"),
            patch(
                "data.persistence.data_explorer_query_client.sa.create_engine",
                side_effect=RuntimeError("connection refused"),
            ),
        ):
            assert DataExplorerQueryClient._ensure_explorer_engine() is None
        assert DataExplorerQueryClient._shared_explorer_engine is None

    def test_explicit_url_resolution_failure_falls_back_to_provisioning(self):
        """显式 URL 读取异常不致命：降级到自动开通路径（仍做身份/权限自检）。"""
        engine = self._fake_engine(("qtrading_explorer_ro", False, False))
        with (
            patch(self._URL_PATCH, side_effect=RuntimeError("keyring unavailable")),
            patch(self._PASSWORD_PATCH, return_value=None),
            patch.object(DataExplorerQueryClient, "_provision_readonly_role", return_value="pw") as provision,
            patch(
                "data.persistence.data_explorer_query_client.ConfigHandler.get_db_url",
                return_value="postgresql+asyncpg://app:pw@localhost:5432/astock",
            ),
            patch("data.persistence.data_explorer_query_client.sa.create_engine", return_value=engine),
        ):
            assert DataExplorerQueryClient._ensure_explorer_engine() is engine
        provision.assert_called_once_with()

    def test_execute_sql_reports_actionable_error_without_secrets(self):
        dm = DataExplorerQueryClient()
        with (
            patch(self._URL_PATCH, return_value=None),
            patch(self._PASSWORD_PATCH, return_value=None),
            patch.object(DataExplorerQueryClient, "_provision_readonly_role", return_value=None),
        ):
            result = dm.execute_sql("SELECT 1")
        assert result["success"] is False
        assert "QTRADING_EXPLORER_READONLY_DATABASE_URL" in result["error"]
        # R9: 错误消息不得包含连接串/口令形态的内容
        assert "://" not in result["error"]


class TestReadOnlyRoleAutoProvision:
    """D02-01 增量：默认（内置 PG）模式下自动开通只读角色，保留 fail-closed。

    首次执行裸 SQL 时用应用自身高权连接幂等开通 ``qtrading_explorer_ro``（随机口令 +
    最小授权），口令存 keyring、连接 URL 由主连接派生；任何一步失败即拒绝裸 SQL。
    """

    _URL_PATCH = "data.persistence.data_explorer_query_client.get_explorer_readonly_db_url"
    _PASSWORD_PATCH = "data.persistence.data_explorer_query_client.get_explorer_readonly_password"
    _APP_URL_PATCH = "data.persistence.data_explorer_query_client.ConfigHandler.get_db_url"
    _CREATE_PATCH = "data.persistence.data_explorer_query_client.sa.create_engine"
    _PROVISION_PATCH = "data.persistence.data_explorer_query_client._provision_readonly_role_blocking"

    @staticmethod
    def _verified_engine():
        engine = MagicMock()
        engine.dialect.name = "postgresql"
        conn = MagicMock()
        identity_result = MagicMock()
        identity_result.fetchone.return_value = ("qtrading_explorer_ro", False, False)
        managed_result = MagicMock()
        managed_result.scalar.return_value = 0
        conn.execute.side_effect = lambda stmt, *a, **k: (
            managed_result if "has_table_privilege" in str(stmt) else identity_result
        )
        engine.connect.return_value.__enter__ = MagicMock(return_value=conn)
        engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        return engine

    def test_provisioning_ddl_excludes_managed_tables(self):
        """DDL 只逐表授予非受管表，且受管清单与 _BLOCKED_TABLE_NAMES 保持同步。"""
        from data.persistence.data_explorer_query_client import (
            _BLOCKED_TABLE_NAMES,
            _PROVISION_ROLE_SQL,
            _ROLE_MANAGED_ACCESS_CHECK_SQL,
        )

        assert "GRANT SELECT ON ALL TABLES" not in _PROVISION_ROLE_SQL
        assert "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM qtrading_explorer_ro" in _PROVISION_ROLE_SQL
        assert "agent\\_%" in _PROVISION_ROLE_SQL
        for name in _BLOCKED_TABLE_NAMES:
            assert name in _PROVISION_ROLE_SQL
            assert name in _ROLE_MANAGED_ACCESS_CHECK_SQL
        # R4：口令只能经 GUC 绑定参数进入 DDL，不得拼接进 SQL 文本
        assert "provision_pw" in _PROVISION_ROLE_SQL
        assert ":pw" not in _PROVISION_ROLE_SQL

    def test_provision_generates_random_password_and_persists(self):
        """随机口令（不复用常量）→ 执行 DDL → 存 keyring；返回同一口令。"""
        with (
            patch(self._PROVISION_PATCH) as provision_ddl,
            patch(
                "data.persistence.data_explorer_query_client.save_explorer_readonly_password",
                return_value=True,
            ) as save,
        ):
            first = DataExplorerQueryClient._provision_readonly_role()
            second = DataExplorerQueryClient._provision_readonly_role()

        assert first is not None and len(first) >= 32
        assert first != second  # 每次开通风转新口令
        assert provision_ddl.call_count == 2
        assert provision_ddl.call_args[0][0] == second
        save.assert_called_with(second)
        assert save.call_count == 2

    def test_provisioning_failure_returns_none_and_skips_keyring(self):
        with (
            patch(self._PROVISION_PATCH, side_effect=RuntimeError("permission denied")),
            patch(
                "data.persistence.data_explorer_query_client.save_explorer_readonly_password",
            ) as save,
        ):
            assert DataExplorerQueryClient._provision_readonly_role() is None
        save.assert_not_called()

    def test_first_use_provisions_then_builds_verified_engine(self):
        engine = self._verified_engine()
        with (
            patch(self._URL_PATCH, return_value=None),
            patch(self._PASSWORD_PATCH, return_value=None),
            patch.object(
                DataExplorerQueryClient, "_provision_readonly_role", return_value="provisioned-pw"
            ) as provision,
            patch(self._APP_URL_PATCH, return_value="postgresql+asyncpg://app:pw@localhost:5432/astock"),
            patch(self._CREATE_PATCH, return_value=engine) as create,
        ):
            assert DataExplorerQueryClient._ensure_explorer_engine() is engine
        provision.assert_called_once_with()
        # 只读 URL 由主连接派生：仅替换身份，host/port/db 复用
        readonly_url = create.call_args[0][0]
        assert "qtrading_explorer_ro" in readonly_url
        assert "localhost:5432/astock" in readonly_url
        assert "+asyncpg" not in readonly_url

    def test_existing_password_skips_provisioning(self):
        engine = self._verified_engine()
        with (
            patch(self._URL_PATCH, return_value=None),
            patch(self._PASSWORD_PATCH, return_value="stored-pw"),
            patch.object(DataExplorerQueryClient, "_provision_readonly_role") as provision,
            patch(self._APP_URL_PATCH, return_value="postgresql+asyncpg://app:pw@localhost:5432/astock"),
            patch(self._CREATE_PATCH, return_value=engine),
        ):
            assert DataExplorerQueryClient._ensure_explorer_engine() is engine
        provision.assert_not_called()

    def test_dropped_role_recovers_by_reprovisioning(self):
        """角色被外部误删（旧口令连不上/自检失败）→ 重新开通并轮转口令。"""
        dropped = MagicMock()
        dropped.dialect.name = "postgresql"
        conn = MagicMock()
        conn.execute.side_effect = RuntimeError("role does not exist")
        dropped.connect.return_value.__enter__ = MagicMock(return_value=conn)
        dropped.connect.return_value.__exit__ = MagicMock(return_value=False)
        engine = self._verified_engine()

        with (
            patch(self._URL_PATCH, return_value=None),
            patch(self._PASSWORD_PATCH, return_value="stale-pw"),
            patch.object(DataExplorerQueryClient, "_provision_readonly_role", return_value="fresh-pw") as provision,
            patch(self._APP_URL_PATCH, return_value="postgresql+asyncpg://app:pw@localhost:5432/astock"),
            patch(self._CREATE_PATCH, side_effect=[dropped, engine]) as create,
        ):
            assert DataExplorerQueryClient._ensure_explorer_engine() is engine

        provision.assert_called_once_with()
        dropped.dispose.assert_called_once_with()
        assert "fresh-pw" in create.call_args_list[1][0][0]
        assert "stale-pw" in create.call_args_list[0][0][0]

    def test_concurrent_first_use_provisions_only_once(self):
        """多线程首次同时触发（对应多协程并发）只做一次开通，且共享同一引擎。"""
        engine = self._verified_engine()
        calls = []

        def _slow_provision(_cls=None):
            calls.append(1)
            time.sleep(0.05)
            return "pw-once"

        results: list[object] = []
        barrier = threading.Barrier(4)

        def _worker():
            barrier.wait()
            results.append(DataExplorerQueryClient._ensure_explorer_engine())

        with (
            patch(self._URL_PATCH, return_value=None),
            patch(self._PASSWORD_PATCH, return_value=None),
            patch.object(DataExplorerQueryClient, "_provision_readonly_role", side_effect=_slow_provision),
            patch(self._APP_URL_PATCH, return_value="postgresql+asyncpg://app:pw@localhost:5432/astock"),
            patch(self._CREATE_PATCH, return_value=engine) as create,
        ):
            threads = [threading.Thread(target=_worker) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

        assert len(calls) == 1
        assert len(results) == 4
        assert all(result is engine for result in results)
        assert create.call_count == 1


class TestSqlConsoleQuotedIdentifierBypass:
    """D02-01: 双引号「粘连」形态不得击穿词边界黑名单。

    修复前 ``code.replace('"', "")`` 会把 ``FROM"agent_message"`` 粘成
    ``FROMagent_message``、``WHEN"set_config"(`` 粘成 ``WHENset_config(``，
    使 ``\\b`` 边界正则全部失效。
    """

    @pytest.mark.parametrize(
        "sql",
        [
            # 1) 双引号紧贴 FROM（无空白）
            'SELECT * FROM"agent_message"',
            'SELECT*FROM"agent_message"',
            'SELECT * FROM"AGENT_MESSAGE"',
            # 2) 双引号函数名紧跟 WHEN
            "SELECT CASE WHEN\"set_config\"('role','none',true)<>'' THEN 1 END",
            "SELECT \"set_config\"('role','none',true)",
            # 3) 会话状态探测
            "SELECT current_setting('is_superuser')",
            "SELECT \"current_setting\"('role')",
            # 4) pg_* 系统视图/函数
            "SELECT * FROM pg_stat_activity",
            "SELECT * FROM pg_catalog.pg_class",
            "SELECT pg_read_file('/etc/passwd')",
            "SELECT \"pg_read_file\"('PG_VERSION')",
            # 5) U&" 转义标识符（既有拦截不得削弱，含引号形态与空白变体）
            'SELECT * FROM U&"agent\\005fmessage"',
            'SELECT * FROM U& "agent\\005fmessage"',
        ],
    )
    def test_payloads_rejected(self, sql):
        error = validate_read_only_sql(sql)
        assert isinstance(error, str)
        assert error.startswith("Security Alert")

    @pytest.mark.parametrize(
        "sql",
        [
            'SELECT * FROM"agent_message"',
            "SELECT CASE WHEN\"set_config\"('role','none',true)<>'' THEN 1 END",
            "SELECT current_setting('is_superuser')",
            "SELECT * FROM pg_stat_activity",
            'SELECT * FROM U&"agent\\005fmessage"',
        ],
    )
    def test_execute_sql_rejects_without_touching_db(self, sql):
        dm = _make_dm()
        result = dm.execute_sql(sql)
        assert result["success"] is False
        assert result["data"] is None
        assert result["error"].startswith("Security Alert")
        dm._engine.connect.assert_not_called()

    @pytest.mark.parametrize(
        "sql",
        [
            'SELECT 1 AS "a;b"',
            'SELECT * FROM "stock_basic"',
            'SELECT name AS "alias" FROM stock_basic',
            "SELECT * FROM stock_basic WHERE name = '\"agent_message\"'",
        ],
    )
    def test_legitimate_quoted_identifiers_pass(self, sql):
        """合法双引号标识符/字面量不得误伤（补空格只影响边界匹配，不改语义判定）。"""
        assert validate_read_only_sql(sql) is None
