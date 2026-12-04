"""数据浏览器（表浏览 + SQL 控制台）只读查询客户端。

SQL 控制台的越界直读防护分两层，**两层必须同时在位**：

1. **数据库角色最小权限（主防线，真正的安全边界）**：``execute_sql`` 在事务内
   ``SET LOCAL ROLE qtrading_explorer_ro``。该角色只对公开业务表有 ``SELECT``，
   ``agent_*``（迁移 0048 的原始体/模型可见/公开导出三表示）与 ``app_state`` 无任何
   权限；``query_to_xml``／``table_to_xml`` 等执行器为 SECURITY INVOKER，受限角色下
   同样读不到受管表。角色创建属部署职责（应用不在迁移/启动时建角色），DBA 一次性执行::

       CREATE ROLE qtrading_explorer_ro NOLOGIN;
       GRANT CONNECT ON DATABASE <database> TO qtrading_explorer_ro;
       GRANT USAGE ON SCHEMA public TO qtrading_explorer_ro;
       REVOKE ALL ON ALL TABLES IN SCHEMA public FROM qtrading_explorer_ro;
       DO $$
       DECLARE tbl text;
       BEGIN
         FOR tbl IN
           SELECT tablename FROM pg_tables
           WHERE schemaname = 'public'
             AND tablename NOT LIKE 'agent\\_%'
             AND tablename <> 'app_state'
         LOOP
           EXECUTE format('GRANT SELECT ON TABLE public.%I TO qtrading_explorer_ro', tbl);
         END LOOP;
       END $$;
       GRANT qtrading_explorer_ro TO <runtime_role>;  -- SET LOCAL ROLE 需成员资格

   每次迁移新增表后重跑「收回 + 逐表授予」块（默认权限会覆盖新表，故需重跑）。

2. **应用层前置校验（快失败提示，非安全边界）**：``validate_read_only_sql`` 拒绝
   多语句、非 SELECT、危险关键字、受管标识符（``agent_*``／``app_state``／
   ``pg_catalog``／``information_schema``）与任意执行/文件/大对象/改角色函数（``query_to_*``、
   ``table_to_*``、``lo_*``、``pg_*``、``dblink*``、``set_config``）。
   词法扫描遵循 PostgreSQL ``standard_conforming_strings = on`` 语义界定字面量
   （``'...'`` 内仅 ``''`` 转义、``E'...'`` 的 ``\\`` 转义、``$tag$...$tag$``、
   嵌套 ``/* */``、``--`` 行注释、``"..."`` 标识符）；字面量与注释外的分号若后接
   有效内容即按多语句拒绝。该检查**不完备**——``query_to_xml('SELECT ... FROM
   agent_message', ...)`` 把 SQL 藏在字符串常量里，词法上只是普通字面量；因此必须
   依赖第 1 层兜底。

角色不存在时第 1 层自动跳过（不破坏既有初始化），此时只剩应用层校验——这正是
应用层不能省、但也不能单独承担安全边界的原因。若角色已创建但运行时角色不是其成员，
``SET LOCAL ROLE`` 会失败并以脱敏错误返回（运行角色须按上方 GRANT 授权）。
"""

import contextlib
import datetime
import decimal
import logging
import re
import threading
import typing

import pandas as pd
import sqlalchemy as sa

from data.sync.base import safe_error
from utils.config_handler import ConfigHandler
from utils.db_utils import get_db_pool_config, to_sync_db_url
from utils.df_normalize import normalize_decimal_columns

logger = logging.getLogger(__name__)

# C6（review03）：会话级语句超时，防止用户手滑的重查询挂住连接（SELECT pg_sleep 等）。
# 不扩展关键字黑名单——statement_timeout 不关心 SQL 内容，只关心执行时长（报告 03 §2.2 C6）。
_STATEMENT_TIMEOUT = "10s"

# 连接建立超时（libpq connect_timeout，秒）。connect_timeout 只能在建连时设置，
# 故在 create_engine 的 connect_args 注入，覆盖反射/浏览/导出全部只读路径。
_CONNECT_TIMEOUT_SECONDS = 10

# N03：Agent 受管表（``agent_`` 前缀）不进入通用数据页目录。这些表存放原值/模型
# 可见/公开导出三表示（迁移 0048），公开表示只经 Agent 读取 API 提供；通用数据页
# 按目录反射返回原始全列会绕过该投影（如 ``agent_message.body_text`` 原值、
# ``model_text`` 模型可见），故浏览与导出共用的目录校验统一排除（fail closed）。
_AGENT_MANAGED_TABLE_PREFIX = "agent_"

# 其余受管表（精确表名）：``app_state`` 存放应用配置与断点续传水位线等内部状态
# （R22），不属于通用数据页。浏览/导出的目录校验与 SQL 控制台应用层校验统一按
# 本集合排除（fail closed）。目录名比对统一转小写，兼容以引号创建的大小写变体，
# 与校验器的大小写不敏感语义一致。
_BLOCKED_TABLE_NAMES: frozenset[str] = frozenset({"app_state"})

# 数据浏览器专用只读角色的会话名（D2-01）。角色由部署流程创建（见模块 docstring），
# 存在时 execute_sql 以 SET LOCAL ROLE 切到该角色；不存在时跳过，不破坏既有初始化。
_EXPLORER_ROLE = "qtrading_explorer_ro"

# 应用层前置校验（快失败提示，非安全边界；安全边界见模块 docstring 第 1 层）。
_BLOCKED_IDENTIFIER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bagent_\w*", re.IGNORECASE),  # Agent 受管表（迁移 0048 三表示）
    # 受管表名由 _BLOCKED_TABLE_NAMES 派生，避免两处清单漂移；\b 边界保证
    # schema 限定（public.app_state）与双引号形态（去引号后）均命中，且不误伤
    # app_state_xxx 一类同前缀表名。
    re.compile(
        r"\b(?:" + "|".join(re.escape(name) for name in sorted(_BLOCKED_TABLE_NAMES)) + r")\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bpg_catalog\b", re.IGNORECASE),  # 系统目录
    re.compile(r"\binformation_schema\b", re.IGNORECASE),  # 标准元数据视图
)
# 可执行任意 SQL / 读写服务器文件 / 切换会话角色的函数前缀（含 schema 限定形态）。
_BLOCKED_FUNCTION_PREFIXES = (
    "query_to_",  # query_to_xml：在字符串常量内执行任意 SQL
    "table_to_",  # table_to_xml：按表名读取整表
    "cursor_to_",
    "schema_to_",
    "database_to_",
    "lo_",  # 大对象 lo_import / lo_export
    "pg_",  # pg_read_file / pg_sleep / pg_terminate_backend ...
    "dblink",  # dblink / dblink_exec
)
# set_config 可改写 role 等 GUC，绕过第 1 层角色隔离。
_BLOCKED_FUNCTION_NAMES = frozenset({"set_config"})
_FUNCTION_CALL_PATTERN = re.compile(r"\b([a-z_][a-z0-9_$]*)\s*\(", re.IGNORECASE)
# U&"..." 可用 \005f 之类的转义拼出 agent_message，词法上与受管标识符不同名，故整体禁用。
_UNICODE_ESCAPE_IDENTIFIER_PATTERN = re.compile(r"\bu&\s*\"", re.IGNORECASE)
# 危险关键字：词边界匹配，防制表符/换行/注释分隔绕过（P0-2）。
# D02-01：补齐事务/会话控制与过程调用类语句，防止单条 SELECT 后的分号语句回切角色或提交只读事务。
_DANGEROUS_KEYWORD_PATTERN = re.compile(
    r"\b(DROP|DELETE|INSERT|UPDATE|ALTER|CREATE|TRUNCATE|EXECUTE|GRANT|REVOKE|INTO|COPY|"
    r"SET|RESET|COMMIT|ROLLBACK|BEGIN|START|SAVEPOINT|DO|CALL|DISCARD|LOAD|LOCK|"
    r"PREPARE|DEALLOCATE|LISTEN|NOTIFY|VACUUM|ANALYZE|CLUSTER|REINDEX|REFRESH|CHECKPOINT)\b",
    re.IGNORECASE,
)
# 语句首关键字（与词法剥离后的代码匹配，``WITH`` 保留以支持 CTE）。
_SQL_WORD_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
# 允许的只读语句首关键字：SELECT 与 WITH（CTE 最终仍须是 SELECT / 只读查询）。
_ALLOWED_STATEMENT_KEYWORDS = frozenset({"SELECT", "WITH"})
_DOLLAR_QUOTE_TAG_PATTERN = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")


class _SqlLexError(ValueError):
    """SQL 词法扫描失败（未闭合字符串/注释/标识符），由调用方按 fail-closed 拒绝。"""


def _is_identifier_char(ch: str) -> bool:
    """字符是否可为 PostgreSQL 未加引号标识符的一部分（含 ``$`` 与非 ASCII 字母数字）。

    ``E'...'`` 前缀与 ``$tag$`` dollar-quote 只有出现在 token 起始位置才生效；紧跟在
    标识符字符之后时应视为标识符内容（如 ``foo$bar$`` 是一个标识符），否则会把
    ``; DROP ...`` 之类的真实语句误吞进「字面量」。
    """
    return len(ch) == 1 and (ch.isalnum() or ch in "_$" or ord(ch) >= 0x80)


def _skip_single_quoted(sql: str, quote_start: int, *, backslash_escapes: bool) -> int:
    """返回单引号字符串结束后的下标；未闭合抛 :class:`_SqlLexError`。

    ``backslash_escapes`` 仅对 ``E'...'`` 为真（``\\`` 转义下一字符）；普通字符串按
    ``standard_conforming_strings = on`` 语义只认 ``''`` 转义。
    """
    i = quote_start + 1
    length = len(sql)
    while i < length:
        ch = sql[i]
        if backslash_escapes and ch == "\\":
            i += 2
            continue
        if ch == "'":
            if i + 1 < length and sql[i + 1] == "'":
                i += 2
                continue
            return i + 1
        i += 1
    raise _SqlLexError("unterminated string literal")


def _skip_quoted_identifier(sql: str, quote_start: int) -> int:
    """返回双引号标识符结束后的下标（``""`` 为转义）；未闭合抛 :class:`_SqlLexError`。"""
    i = quote_start + 1
    length = len(sql)
    while i < length:
        if sql[i] == '"':
            if i + 1 < length and sql[i + 1] == '"':
                i += 2
                continue
            return i + 1
        i += 1
    raise _SqlLexError("unterminated quoted identifier")


def _skip_block_comment(sql: str, comment_start: int) -> int:
    """返回 PostgreSQL 嵌套块注释结束后的下标；未闭合抛 :class:`_SqlLexError`。"""
    depth = 1
    i = comment_start + 2
    length = len(sql)
    while i < length and depth:
        if sql.startswith("/*", i):
            depth += 1
            i += 2
        elif sql.startswith("*/", i):
            depth -= 1
            i += 2
        else:
            i += 1
    if depth:
        raise _SqlLexError("unterminated block comment")
    return i


def _scan_sql_literals(sql: str) -> tuple[str, str]:
    """按 PostgreSQL 词法返回 ``(code, keyword_code)``。

    - ``code``：注释与字符串/数值字面量抹为空格，双引号标识符原样保留（用于受管标识符、
      执行/文件/改角色函数与 Unicode 标识符检查）。
    - ``keyword_code``：在 ``code`` 基础上再抹去双引号标识符，仅保留裸代码（用于危险
      关键字与多语句检查，避免字面量/标识符内的关键字造成误伤）。

    字面量界定遵循 ``standard_conforming_strings = on``：``'...'`` 内仅 ``''`` 转义；
    ``E'...'`` 额外支持 ``\\`` 转义；``$tag$...$tag$`` 与嵌套 ``/* */`` 整体视为字面量/
    注释；行注释以 ``\\n`` 或 ``\\r`` 结束（与 PostgreSQL 词法一致）。
    """
    code_parts: list[str] = []
    keyword_parts: list[str] = []
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if sql.startswith("--", i):
            end_of_line = length
            for terminator in ("\n", "\r"):
                position = sql.find(terminator, i + 2)
                if position != -1:
                    end_of_line = min(end_of_line, position)
            i = end_of_line
            code_parts.append(" ")
            keyword_parts.append(" ")
            continue
        if sql.startswith("/*", i):
            i = _skip_block_comment(sql, i)
            code_parts.append(" ")
            keyword_parts.append(" ")
            continue
        if ch == '"':
            end = _skip_quoted_identifier(sql, i)
            code_parts.append(sql[i:end])
            keyword_parts.append(" ")
            i = end
            continue
        if ch == "$":
            previous = sql[i - 1] if i > 0 else ""
            if not _is_identifier_char(previous):
                tag_match = _DOLLAR_QUOTE_TAG_PATTERN.match(sql, i)
                if tag_match is not None:
                    tag = tag_match.group(0)
                    closing = sql.find(tag, tag_match.end())
                    if closing == -1:
                        raise _SqlLexError("unterminated dollar-quoted string")
                    i = closing + len(tag)
                    code_parts.append(" ")
                    keyword_parts.append(" ")
                    continue
        if ch == "'":
            i = _skip_single_quoted(sql, i, backslash_escapes=False)
            code_parts.append(" ")
            keyword_parts.append(" ")
            continue
        if ch in "Ee" and i + 1 < length and sql[i + 1] == "'":
            previous = sql[i - 1] if i > 0 else ""
            if not _is_identifier_char(previous):
                i = _skip_single_quoted(sql, i + 1, backslash_escapes=True)
                code_parts.append(" ")
                keyword_parts.append(" ")
                continue
        code_parts.append(ch)
        keyword_parts.append(ch)
        i += 1
    return "".join(code_parts), "".join(keyword_parts)


def validate_read_only_sql(sql_query: str) -> str | None:
    """SQL 控制台应用层前置校验：通过返回 None，否则返回错误消息。

    规则：单条语句 + 仅 SELECT（含 CTE）+ 无危险关键字 + 无受管表/系统目录标识符 +
    无任意执行/文件/大对象/改角色函数。仅为快失败提示，安全边界见模块 docstring
    第 1 层（会话级只读低权限角色）。
    """
    if not isinstance(sql_query, str) or not sql_query.strip():
        return "Empty query"
    try:
        code, keyword_code = _scan_sql_literals(sql_query)
    except _SqlLexError as e:
        # F5-P2: R9 脱敏
        return f"SQL Parse Error: {safe_error(e)}"

    statements = [part for part in keyword_code.split(";") if part.strip()]
    if not statements:
        return "Empty query"
    if len(statements) > 1:
        return "Security Alert: Only a single SQL statement is allowed."

    first_word = _SQL_WORD_PATTERN.match(statements[0].strip())
    statement_type = first_word.group(0).upper() if first_word is not None else "UNKNOWN"
    if statement_type not in _ALLOWED_STATEMENT_KEYWORDS:
        return f"Security Alert: Only SELECT statements are allowed. Found: {statement_type}"

    keyword = _DANGEROUS_KEYWORD_PATTERN.search(keyword_code)
    if keyword:
        return f"Security Alert: Dangerous keyword '{keyword.group(1).upper()}' detected in query."

    if _UNICODE_ESCAPE_IDENTIFIER_PATTERN.search(code):
        return "Security Alert: Unicode-escaped identifiers are not allowed."
    code_without_quotes = code.replace('"', "")
    for pattern in _BLOCKED_IDENTIFIER_PATTERNS:
        identifier = pattern.search(code_without_quotes)
        if identifier:
            return f"Security Alert: Access to managed identifier '{identifier.group(0)}' is not allowed."

    for function_name in _FUNCTION_CALL_PATTERN.findall(code_without_quotes):
        lowered = function_name.lower()
        if lowered in _BLOCKED_FUNCTION_NAMES or lowered.startswith(_BLOCKED_FUNCTION_PREFIXES):
            return f"Security Alert: Function '{lowered}' is not allowed in the SQL console."
    return None


_OP_MAP = {
    "=": lambda c, v: c == v,
    ">": lambda c, v: c > v,
    "<": lambda c, v: c < v,
    ">=": lambda c, v: c >= v,
    "<=": lambda c, v: c <= v,
    "!=": lambda c, v: c != v,
}

# 反射列类型 → 比较参数解析规则。类型串来自 ``str(column.type)``（如 "BIGINT"、
# "NUMERIC(18, 4)"、"DATE"、"TIMESTAMP WITHOUT TIME ZONE"）。
_INTEGER_TYPE_PATTERN = re.compile(
    r"^(SMALLINT|INTEGER|BIGINT|INT2|INT4|INT8|SMALLSERIAL|SERIAL|BIGSERIAL)\b",
    re.IGNORECASE,
)
_NUMERIC_TYPE_PATTERN = re.compile(
    r"^(NUMERIC|DECIMAL|REAL|DOUBLE|FLOAT)\b",
    re.IGNORECASE,
)
_DATE_TYPE_PATTERN = re.compile(r"^(DATE|TIMESTAMP)\b", re.IGNORECASE)


class FilterValidationError(ValueError):
    """筛选值无法按反射列类型解析（应用层前置校验，非裸 DB 异常）。

    由 ``_coerce_comparison_value`` 在构造语句前抛出，调用方（ViewModel）据此
    给出可读校验提示，而不是把非法文本直接绑给 DATE/NUMERIC/BIGINT 列后
    收到 ``operator does not exist`` 一类的数据库原始错误。
    """


def _coerce_comparison_value(col_name: str, col_type: str, val: typing.Any) -> typing.Any:
    """按反射列类型把筛选文本解析为可比较的 Python 值。

    未知列类型 / 数组类型原样返回，保持既有「交给数据库比较」的行为。
    解析失败抛 :class:`FilterValidationError`。
    """
    text = str(val).strip()
    normalized = col_type.strip().upper()
    if not normalized or "[" in normalized:
        return val

    if _DATE_TYPE_PATTERN.match(normalized):
        expected = "an ISO timestamp" if normalized.startswith("TIMESTAMP") else "a YYYY-MM-DD date"
    elif _INTEGER_TYPE_PATTERN.match(normalized):
        expected = "an integer"
    elif _NUMERIC_TYPE_PATTERN.match(normalized):
        expected = "a number"
    else:
        return val

    try:
        if _DATE_TYPE_PATTERN.match(normalized):
            if normalized.startswith("TIMESTAMP"):
                return datetime.datetime.fromisoformat(text)
            return datetime.date.fromisoformat(text)
        if _INTEGER_TYPE_PATTERN.match(normalized):
            return int(text)
        return decimal.Decimal(text)
    except (ValueError, decimal.InvalidOperation) as e:
        raise FilterValidationError(
            f"Invalid filter value {text!r} for column '{col_name}' ({col_type}), expected {expected}."
        ) from e


class DataExplorerQueryClient:
    """
    Manages database interactions for the Data Explorer feature.
    Provides read-only access (with safety checks) to the PostgreSQL database.

    P0-3: All queries are built using SQLAlchemy Core to completely
    eliminate f-string SQL injection vectors.

    Lazy Initialization: Engine is created on first use, not in __init__.
    This allows the application to start without a configured database URL.

    Resource Lifecycle: A shared class-level engine is used across all
    instances. ShutdownCoordinator can close it via close_all() during
    graceful shutdown (View will_unmount is not triggered on app exit).

    单例管理说明（C-1 决策：维持现状，不注册 @register_singleton）：
    本类采用"共享引擎非单例"模式——__init__ 为空，每次实例化是新对象，
    但所有实例共用类级 _shared_engine。未注册到 singleton_registry 的原因：
    1. R15 触发条件要求 __new__ + _instance，本类不满足，非违规；
    2. 强加 @register_singleton 需引入 __new__ 单例样板，违反 YAGNI（§1.2）；
    3. 测试隔离由 tests/unit/conftest.py 的 _reset_data_explorer_shared_engine
       autouse fixture 覆盖（R7 已满足）；
    4. 同步引擎（sa.create_engine）与 CacheManager 的异步引擎完全隔离，
       各自独立 dispose，无跨引擎风险。
    属于"非注册单例"，与 ConfigHandler/ProxyManager 同类，详见
    docs/architecture/singleton-lifecycle.md。
    """

    # 类级别共享引擎：所有实例共用，受 _engine_lock 保护（双重检查锁定）
    _shared_engine: sa.Engine | None = None
    _engine_lock = threading.Lock()

    @classmethod
    def close_all(cls) -> None:
        """关闭共享的同步引擎，供 ShutdownCoordinator 调用。

        幂等：多次调用安全。close_all() 后 _shared_engine 置 None，
        下次 _ensure_engine() 会尝试重新创建（若 DB URL 可用）。
        """
        with cls._engine_lock:
            if cls._shared_engine is not None:
                try:
                    cls._shared_engine.dispose()
                except Exception as e:
                    logger.warning("[DataExplorerQueryClient] close_all() failed: %s", safe_error(e))
                cls._shared_engine = None

    def _ensure_engine(self):
        """
        Lazy initialization of the shared database engine (double-checked locking).
        Raises RuntimeError if database URL is not configured.

        close_all() 后 _shared_engine 为 None，本方法会尝试重新创建引擎
        （支持测试场景和正常重启）。若 DB URL 不可用则 raise RuntimeError，
        该异常在查询方法的 try 块外抛出，不会被 except Exception 吞没。
        """
        if DataExplorerQueryClient._shared_engine is not None:
            return

        with DataExplorerQueryClient._engine_lock:
            if DataExplorerQueryClient._shared_engine is None:
                db_url_async = ConfigHandler.get_db_url()
                if not db_url_async:
                    raise RuntimeError("Database URL is not configured. Please complete the onboarding wizard first.")

                db_url_sync = to_sync_db_url(db_url_async)
                pool_config = get_db_pool_config()

                DataExplorerQueryClient._shared_engine = sa.create_engine(
                    db_url_sync,
                    echo=False,
                    # R9：StatementError 等异常消息/日志不得回显绑定参数（筛选值可能含敏感信息）
                    hide_parameters=True,
                    connect_args={"connect_timeout": _CONNECT_TIMEOUT_SECONDS},
                    **pool_config,
                )

    @property
    def _engine(self) -> sa.Engine | None:
        """只读属性，返回类级别共享引擎。"""
        return DataExplorerQueryClient._shared_engine

    @contextlib.contextmanager
    def _read_only_connection(self) -> typing.Iterator[typing.Any]:
        """只读受限事务上下文（READ ONLY + statement_timeout）。

        connect_timeout 在引擎创建时经 ``connect_args`` 注入（libpq 级别，不能按事务
        设置）。``SET TRANSACTION READ ONLY`` / ``set_config`` 为 PostgreSQL 方言专属，
        非 PG 引擎（单元测试用 SQLite）跳过，避免不支持该语句导致误报。

        事务内统一先设置只读与超时，再做反射/计数/读行，5 万行导出同样受此约束。
        """
        engine = self._engine
        assert engine is not None
        with engine.connect() as conn:
            with conn.begin():
                if engine.dialect.name == "postgresql":
                    conn.execute(sa.text("SET TRANSACTION READ ONLY"))
                    # DAT-08: SET 不支持参数绑定，set_config(..., true) 等价 SET LOCAL
                    conn.execute(
                        sa.text("SELECT set_config('statement_timeout', :v, true)"),
                        {"v": _STATEMENT_TIMEOUT},
                    )
                yield conn

    def close(self):
        """实例级 close 为空操作。

        共享引擎的生命周期由 close_all() 统一管理。
        此方法仅保留接口兼容性，供 DataExplorerViewModel.dispose() 调用。
        """
        pass

    def get_all_tables(self):
        """
        Get a list of all tables in the database.

        受管表不纳入通用数据页目录：``agent_`` 前缀表的公开表示由 Agent 读取 API
        提供（三表示见迁移 0048），原始全列读取会把未公开表示（原值/模型可见）
        带进浏览与导出；``app_state``（应用配置/断点续传水位线）同属受管表。
        浏览（schema/rows）与导出共用本目录校验。
        Returns:
            list[str]: List of table names.
        """
        self._ensure_engine()
        try:
            assert self._engine is not None
            insp = sa.inspect(self._engine)
            return sorted(
                name
                for name in insp.get_table_names()
                if not name.startswith(_AGENT_MANAGED_TABLE_PREFIX) and name.lower() not in _BLOCKED_TABLE_NAMES
            )
        except Exception as e:
            logger.error("Error fetching tables: %s", safe_error(e))
            return []

    def get_table_schema(self, table_name: str, conn: typing.Any = None):
        """
        Get the schema (column names and types) for a specific table.

        Args:
            table_name: 表名（白名单校验在 conn 为 None 时执行）。
            conn: 可选，调用方已有的只读连接；单次查询内复用反射结果，避免重复反射
                （提供时视为调用方已完成表名白名单校验）。

        Returns:
            list[dict]: List of column info {'name': 'col_name', 'type': 'TEXT'}
        """
        self._ensure_engine()
        try:
            if conn is None:
                self._validate_table_name(table_name)
                with self._read_only_connection() as active_conn:
                    return self._read_table_columns(active_conn, table_name)
            return self._read_table_columns(conn, table_name)
        except Exception as e:
            logger.error("Error fetching schema for %s: %s", table_name, safe_error(e))
            return []

    @staticmethod
    def _read_table_columns(conn: typing.Any, table_name: str) -> list[dict]:
        """在给定连接（只读事务内）反射列名与类型串。"""
        insp = sa.inspect(conn)
        return [{"name": col_info["name"], "type": str(col_info["type"])} for col_info in insp.get_columns(table_name)]

    def get_table_count(self, table_name: str, filters: list | None = None):
        """
        Get total row count for a table, optionally with filters.

        Args:
            table_name (str): Name of the table.
            filters (list): List of filter tuples (column, operator, value).
                            Example: [('ts_code', '=', '000001.SZ')]

        Returns:
            int: 合法空表/无匹配过滤返回 0。

        Raises:
            ValueError: 表名不在库表白名单内。
            Exception: 计数查询执行失败（断连 / 无 SELECT 权限 / 列或参数不匹配等）原样向上
                传播，由调用方经 ``classify_error(context="db")`` 分类。**不得以 0 冒充
                「空表」**：0 行与执行失败对用户是两种完全不同的结论（UIR-F13-002）。
        """
        self._ensure_engine()
        try:
            self._validate_table_name(table_name)
            tbl = sa.table(table_name)
            stmt = sa.select(sa.func.count()).select_from(tbl)

            with self._read_only_connection() as conn:
                if filters:
                    schema_types = {
                        c["name"]: str(c.get("type") or "") for c in self.get_table_schema(table_name, conn=conn)
                    }
                    stmt = self._apply_filters(
                        stmt,
                        filters,
                        schema_cols=set(schema_types),
                        schema_types=schema_types,
                    )

                result = conn.execute(stmt)
                return result.scalar() or 0
        except Exception as e:
            logger.error("Error counting rows for %s: %s", table_name, safe_error(e))
            raise

    def get_latest_trade_date(self) -> str | None:
        """Get the latest trade_date from daily_quotes (Phase 6.4, FR-UX-006).

        Uses SQLAlchemy Core with hardcoded table/column names (no user input,
        R4 compliant). Returns trade_date as string (YYYYMMDD format) or None
        if table is empty / doesn't exist / query fails.
        """
        self._ensure_engine()
        try:
            # Hardcoded constants — no injection vector (R4 safe)
            allowed_tables = self.get_all_tables()
            if "daily_quotes" not in allowed_tables:
                return None
            tbl = sa.table("daily_quotes")
            stmt = sa.select(sa.func.max(sa.column("trade_date"))).select_from(tbl)
            with self._engine.connect() as conn:  # type: ignore[union-attr]
                result = conn.execute(stmt)
                val = result.scalar()
                if val is None:
                    return None
                return str(val)
        except Exception as e:
            logger.error("Error fetching latest trade_date: %s", safe_error(e))
            return None

    def _validate_table_name(self, table_name: str):
        """Ensure table name is valid and exists to prevent injection."""
        allowed_tables = self.get_all_tables()
        if table_name not in allowed_tables:
            raise ValueError(f"Invalid table name: {table_name}")

    @staticmethod
    def _apply_filters(
        stmt: typing.Any,
        filters: list | None,
        schema_cols: typing.Any = None,
        schema_types: typing.Mapping[str, str] | None = None,
    ):
        """Apply WHERE filters using SQLAlchemy Core operators (zero f-string).

        schema_cols: optional set of valid column names for whitelist validation.
        schema_types: optional reflected column type strings; comparison values are
            coerced/validated against the column type before binding.
        """
        if not filters:
            return stmt
        for col_name, op, val in filters:
            # Whitelist validation: reject columns not in schema (mirrors sort_col check)
            if schema_cols and col_name not in schema_cols:
                logger.warning(
                    "[DataExplorerQueryClient] Filter column '%s' not in schema, skipped.",
                    col_name,
                )
                continue
            if op not in _OP_MAP and op != "LIKE":
                continue  # Skip unsupported operator
            col_obj = sa.column(col_name)
            if op == "LIKE":
                # LIKE 统一按文本匹配：DATE/BIGINT/NUMERIC 列直接 LIKE 会触发
                # ``operator does not exist: date ~~ unknown``，故先 CAST 为字符串。
                if "%" not in str(val):
                    val = f"%{val}%"
                stmt = stmt.where(sa.cast(col_obj, sa.String).like(val))
                continue
            col_type = (schema_types or {}).get(col_name, "")
            stmt = stmt.where(_OP_MAP[op](col_obj, _coerce_comparison_value(col_name, col_type, val)))
        return stmt

    def query_table(
        self,
        table_name: str,
        page: typing.Any = 1,
        page_size: typing.Any = 50,
        filters: list | None = None,
        sort_col: typing.Any = None,
        sort_asc: typing.Any = True,
    ):
        """
        Query data from a table with pagination and filtering.
        All SQL is built via SQLAlchemy Core — zero f-string concatenation.

        Returns:
            pd.DataFrame: DataFrame containing the result rows (合法空表/无匹配过滤为空表)。

        Raises:
            ValueError: 表名不在库表白名单内。
            Exception: 读行查询执行失败（断连 / 无 SELECT 权限 / 列或参数不匹配等）原样向上
                传播，由调用方经 ``classify_error(context="db")`` 分类。**不得以空 DataFrame
                冒充「无数据」**：空结果与执行失败对用户是两种完全不同的结论（UIR-F13-002）。
        """
        self._ensure_engine()
        try:
            self._validate_table_name(table_name)

            offset = (page - 1) * page_size
            tbl = sa.table(table_name)
            stmt = sa.select(sa.text("*")).select_from(tbl)

            with self._read_only_connection() as conn:
                # 单次查询内只反射一次 schema，过滤/排序共用（避免重复反射与重复建连）
                schema_types = {
                    c["name"]: str(c.get("type") or "") for c in self.get_table_schema(table_name, conn=conn)
                }

                # 1. Apply Filters
                if filters:
                    stmt = self._apply_filters(
                        stmt,
                        filters,
                        schema_cols=set(schema_types),
                        schema_types=schema_types,
                    )

                # 2. Apply Sorting
                if sort_col:
                    # Validate sort_col exists in the table schema
                    if sort_col in schema_types:
                        col_obj = sa.column(sort_col)
                        stmt = stmt.order_by(
                            sa.asc(col_obj) if sort_asc else sa.desc(col_obj),
                        )
                elif table_name == "daily_quotes":
                    # Default sort for common tables
                    stmt = stmt.order_by(
                        sa.desc(sa.column("trade_date")),
                        sa.asc(sa.column("ts_code")),
                    )

                # 3. Apply Pagination
                stmt = stmt.limit(page_size).offset(offset)

                result = conn.execute(stmt)
                rows = result.fetchall()
                if not rows:
                    return pd.DataFrame()
                cols = list(result.keys())
                # DAT-10/11: Numeric 列 Decimal → float64 归一化（量小，同步执行）
                return normalize_decimal_columns(pd.DataFrame(rows, columns=cols))

        except Exception as e:
            logger.error("Error querying table %s: %s", table_name, safe_error(e))
            raise

    def execute_sql(self, sql_query: typing.Any):
        """
        Execute a raw SQL query from the SQL Console.
        Includes safety checks to prevent modification queries and memory exhaustion.

        NOTE: This method intentionally accepts raw SQL (user's explicit intent).
        Defense layers (see module docstring):
        1. session-scoped least-privilege role ``qtrading_explorer_ro`` (security boundary);
        2. app-layer validation (single statement, SELECT-only, managed identifiers/functions);
        3. SET TRANSACTION READ ONLY + statement_timeout.

        Returns:
            dict: {
                'success': bool,
                'data': pd.DataFrame or None,
                'error': str or None,
                'rows_affected': int (0 for select)
            }
        """
        # 0. Ensure engine is initialized
        try:
            self._ensure_engine()
        except RuntimeError as e:
            # F5-P2: R9 脱敏，避免异常消息含 DB 连接字符串等敏感信息流向 UI
            return {"success": False, "data": None, "error": safe_error(e)}

        # 1. Application-layer pre-check (fast fail; R9 脱敏由 validator 内部处理)
        validation_error = validate_read_only_sql(sql_query)
        if validation_error is not None:
            return {"success": False, "data": None, "error": validation_error}

        # 2. Execute with strictly Read-Only transaction and Memory Protection
        # P0-1: Use REPEATABLE READ + SET TRANSACTION READ ONLY instead of
        # AUTOCOMMIT.  AUTOCOMMIT is NOT read-only — it auto-commits every
        # statement, allowing writes to slip through if the keyword/lexer checks
        # are bypassed (e.g. SELECT ... INTO, COPY ... TO PROGRAM).
        conn = None
        try:
            with self._engine.connect() as conn:  # type: ignore[union-attr]
                conn = conn.execution_options(isolation_level="REPEATABLE READ")
                with conn.begin():
                    conn.execute(sa.text("SET TRANSACTION READ ONLY"))
                    # C6: SET LOCAL 在事务内生效，超时后语句被服务端取消（resource 滥用防线）
                    # DAT-08: SET 不支持参数绑定，改用 set_config(..., true) 等价 SET LOCAL（仅当前事务生效；依赖下方显式事务块）
                    conn.execute(sa.text("SELECT set_config('statement_timeout', :v, true)"), {"v": _STATEMENT_TIMEOUT})
                    # 第 1 层（安全边界）：切到只读低权限角色，隔离 agent_*/app_state 等受管表。
                    # 角色由部署流程创建；不存在时跳过以不破坏既有初始化（见模块 docstring）。
                    role_exists = conn.execute(
                        sa.text("SELECT 1 FROM pg_roles WHERE rolname = :role"),
                        {"role": _EXPLORER_ROLE},
                    ).fetchone()
                    if role_exists is not None:
                        # R4：角色名为冻结常量，不可内插，故用静态字面量（须与 _EXPLORER_ROLE 一致）
                        conn.execute(sa.text("SET LOCAL ROLE qtrading_explorer_ro"))
                    result = conn.execute(sa.text(sql_query))

                    # Protection: Fetch at most 2000 rows to prevent memory explosion (DoS)
                    MAX_FETCH = 2000

                    cols = list(result.keys())
                    rows = result.fetchmany(MAX_FETCH)

                    # DAT-10/11: Numeric 列 Decimal → float64 归一化（量 ≤ 2000，同步执行）
                    df = normalize_decimal_columns(pd.DataFrame(rows, columns=cols))

                    return {
                        "success": True,
                        "data": df,
                        "error": None
                        if len(rows) < MAX_FETCH
                        else f"Warning: Result truncated to {MAX_FETCH} rows for performance.",
                    }
        except Exception as e:
            # F5-P2: R9 脱敏，避免异常消息含 DB 连接字符串等敏感信息流向 UI
            return {"success": False, "data": None, "error": safe_error(e)}
