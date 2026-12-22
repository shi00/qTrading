"""数据浏览器（表浏览 + SQL 控制台）只读查询客户端。

SQL 控制台的越界直读防护分两层，**两层必须同时在位**：

1. **数据库角色最小权限（主防线，真正的安全边界）**：``execute_sql`` 使用**独立低权限
   LOGIN 角色** ``qtrading_explorer_ro`` 的专用连接，会话身份 ``session_user`` 即受限
   只读角色——单条 SELECT 内 ``set_config('role','none',true)`` 只会回到同一个受限角色，
   无法提权。该角色只对公开业务表有 ``SELECT``，``agent_*``（迁移 0048 的原始体/模型
   可见/公开导出三表示）与 ``app_state`` 无任何权限；``query_to_xml``／``table_to_xml``
   等执行器为 SECURITY INVOKER，受限角色下同样读不到受管表。

   **角色来源两选一**：
   - *自动开通（默认）*：首次需要执行裸 SQL 时，用应用自身（高权）连接在独立 async
     引擎上幂等执行 ``_PROVISION_ROLE_SQL``——随机口令（``secrets.token_urlsafe``，
     仅经事务级 GUC + ``format(%L)`` 进入 DDL，不落日志/文件）、建或收敛角色属性、
     ``CONNECT``/``USAGE``、``REVOKE ALL`` 后仅对非受管表逐表 ``GRANT SELECT``；口令
     存 keyring（``explorer_readonly_password``），只读连接 URL 由主连接派生。
     角色被外部误删/口令失效时自动重开通（轮转口令）；开通失败即 fail-closed。
   - *运维托管*：设 ``QTRADING_EXPLORER_READONLY_DATABASE_URL`` 或 keyring 项
     ``explorer_readonly_db_url``（完整 URL），此时不自动开通（适合外置生产 PG）。

   **fail-closed**：无法建立「``session_user`` 为 ``qtrading_explorer_ro``、非 SUPERUSER/
   BYPASSRLS、且对受管表无 SELECT」的连接时直接拒绝执行裸 SQL，绝不回退主库引擎。
   **不得**再用 ``SET LOCAL ROLE`` 充当边界：它不改变 ``session_user``，超级用户会话下
   单条 SELECT 只要 ``set_config('role','none',true)`` 就能提权回 ``session_user``。
   迁移新增表后，下一次「重开通」（角色删除/口令失效）才刷新授权清单；长期驻留会话
   期间新增的表对控制台不可见属于可接受的收紧（不泄露优于可用）。

2. **应用层前置校验（快失败提示，非安全边界）**：``validate_read_only_sql`` 拒绝
   多语句、非 SELECT、危险关键字、受管标识符（``agent_*``／``app_state``／
   ``pg_catalog``／``information_schema``／``pg_*``）与任意执行/文件/大对象/改角色函数
   （``query_to_*``、``table_to_*``、``lo_*``、``pg_*``、``dblink*``、``set_config``、
   ``current_setting``）。
   词法扫描遵循 PostgreSQL ``standard_conforming_strings = on`` 语义界定字面量
   （``'...'`` 内仅 ``''`` 转义、``E'...'`` 的 ``\\`` 转义、``$tag$...$tag$``、
   嵌套 ``/* */``、``--`` 行注释、``"..."`` 标识符）；字面量与注释外的分号若后接
   有效内容即按多语句拒绝。双引号标识符由词法器还原 ``""`` 转义后**以两侧补空格**
   写回扫描文本，故 ``FROM"agent_message"`` 这类「引号粘连」不会把 ``FROM`` 与标识符
   粘成 ``FROMagent_message`` 而击穿 ``\\b`` 边界黑名单。
   该检查**不完备**——``query_to_xml('SELECT ... FROM agent_message', ...)`` 把 SQL 藏在
   字符串常量里，词法上只是普通字面量；因此必须依赖第 1 层兜底。
"""

import asyncio
import contextlib
import datetime
import decimal
import logging
import re
import secrets
import threading
import typing

import pandas as pd
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from data.sync.base import safe_error
from utils.config.db import (
    get_explorer_readonly_db_url,
    get_explorer_readonly_password,
    save_explorer_readonly_password,
)
from utils.config_handler import ConfigHandler
from utils.db_utils import get_db_pool_config, to_sync_db_url
from utils.df_normalize import normalize_decimal_columns
from utils.sanitizers import DataSanitizer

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

# 数据浏览器专用只读 LOGIN 角色的会话名（D02-01）。execute_sql 用该角色的独立连接
# 建连，会话身份（session_user）必须是它；未配置专用连接或身份不符时 fail-closed。
_EXPLORER_ROLE = "qtrading_explorer_ro"

# fail-closed 提示（R9：不含连接串/凭据；给出可操作的配置入口，不泄露具体值）。
_SQL_CONSOLE_DISABLED_ERROR = (
    "Security Alert: SQL console is disabled because the dedicated read-only database role connection "
    "could not be established or failed validation (automatic provisioning needs CREATEROLE/ownership "
    "privileges on the application connection; alternatively set QTRADING_EXPLORER_READONLY_DATABASE_URL "
    "or keyring item 'explorer_readonly_db_url'. The connection must authenticate as role "
    "'qtrading_explorer_ro' without SUPERUSER/BYPASSRLS)."
)

# fail-closed 身份自检：session_user 必须是专用只读角色，且不具备 SUPERUSER/BYPASSRLS。
_ROLE_IDENTITY_CHECK_SQL = "SELECT session_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = session_user"

# fail-closed 权限自检：该角色不得对受管表（agent_* / app_state）持有 SELECT。
# 覆盖「误授予 PUBLIC / 手工 GRANT」一类绕过 DDL 清单的提权来源。
_ROLE_MANAGED_ACCESS_CHECK_SQL = (
    "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm') "
    "AND (left(c.relname, 6) = 'agent_' OR c.relname = 'app_state') "
    "AND has_table_privilege(current_user, c.oid, 'SELECT')"
)

# ---- 只读角色自动开通（D02-01 增量：默认内置 PG 也要能用控制台） -------------------
# 口令经「事务级 GUC」传入 DDL：``set_config`` 走绑定参数，DDL 内用 ``format(%L)``
# 引用，避免任何字符串拼接式 SQL（R4）。GUC 名带 ``.`` 前缀属 PostgreSQL 允许的
# 自定义选项，无需预先定义。
_PROVISION_PASSWORD_GUC = "qtrading.explorer_pw"
_SET_PROVISION_PASSWORD_SQL = "SELECT set_config('qtrading.explorer_pw', :pw, true)"

# 幂等开通 / 轮转：建角色（存在则收敛属性）→ 轮转口令 → CONNECT/USAGE → 收回全部
# 表/序列权限 → 逐表授予 SELECT，排除受管表（agent_* 与 _BLOCKED_TABLE_NAMES）。
# 受管表清单在 SQL 内以字面量呈现（DO 块无法绑定参数），由单测断言与
# _BLOCKED_TABLE_NAMES 保持同步；``%I`` 由服务端安全引用标识符，无注入面。
_PROVISION_ROLE_SQL = """DO $$
DECLARE
  provision_pw text := current_setting('qtrading.explorer_pw', true);
  tbl record;
BEGIN
  IF provision_pw IS NULL OR length(provision_pw) < 16 THEN
    RAISE EXCEPTION 'explorer role provisioning password missing';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'qtrading_explorer_ro') THEN
    ALTER ROLE qtrading_explorer_ro WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
  ELSE
    CREATE ROLE qtrading_explorer_ro LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
  END IF;
  EXECUTE format('ALTER ROLE qtrading_explorer_ro PASSWORD %L', provision_pw);
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO qtrading_explorer_ro', current_database());
  GRANT USAGE ON SCHEMA public TO qtrading_explorer_ro;
  REVOKE ALL ON ALL TABLES IN SCHEMA public FROM qtrading_explorer_ro;
  REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM qtrading_explorer_ro;
  FOR tbl IN
    SELECT tablename FROM pg_tables
    WHERE schemaname = 'public'
      AND tablename NOT LIKE 'agent\\_%'
      AND tablename <> 'app_state'
  LOOP
    EXECUTE format('GRANT SELECT ON TABLE public.%I TO qtrading_explorer_ro', tbl.tablename);
  END LOOP;
END $$;"""


async def _provision_readonly_role_async(password: str) -> None:
    """用应用自身（高权）连接在**独立 async 引擎**上执行幂等开通 DDL。

    独立引擎 + ``NullPool``：该协程运行在调用方线程自建的短生命周期事件循环里，
    不与 UI 主循环的 ``AsyncEngine`` 共享连接（asyncpg 连接绑定循环），用完即释放。
    """
    base_url = ConfigHandler.get_db_url()
    if not base_url:
        raise RuntimeError("database url is not configured")
    engine = create_async_engine(
        base_url,
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={"timeout": _CONNECT_TIMEOUT_SECONDS},
    )
    try:
        async with engine.begin() as conn:
            await conn.execute(sa.text(_SET_PROVISION_PASSWORD_SQL), {"pw": password})
            await conn.execute(sa.text(_PROVISION_ROLE_SQL))
    finally:
        await engine.dispose()


def _provision_readonly_role_blocking(password: str) -> None:
    """在调用线程内以 ``asyncio.run`` 执行开通 DDL（R16：调用方已在工作线程上）。"""
    asyncio.run(_provision_readonly_role_async(password))


# 系统域标识符（schema）：双引号形态（如 "pg_catalog"）同样禁止。
_BLOCKED_SCHEMA_IDENTIFIERS: frozenset[str] = frozenset({"pg_catalog", "information_schema"})

# 应用层前置校验（快失败提示，非安全边界；安全边界见模块 docstring 第 1 层）。
_BLOCKED_IDENTIFIER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bagent_\w*", re.IGNORECASE),  # Agent 受管表（迁移 0048 三表示）
    # 受管表名由 _BLOCKED_TABLE_NAMES 派生，避免两处清单漂移；\b 边界保证
    # schema 限定（public.app_state）与双引号形态（两侧补空格后）均命中，且不误伤
    # app_state_xxx 一类同前缀表名。
    re.compile(
        r"\b(?:" + "|".join(re.escape(name) for name in sorted(_BLOCKED_TABLE_NAMES)) + r")\b",
        re.IGNORECASE,
    ),
    # D02-01：系统目录/统计视图与 pg_* 函数一律拒绝（pg_catalog / pg_stat_activity /
    # pg_read_file / pg_sleep ...）。pg_ 前缀同时覆盖 schema 限定形态。
    re.compile(r"\bpg_\w*", re.IGNORECASE),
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
# set_config 可改写 role 等 GUC，绕过第 1 层角色隔离；current_setting 可探测
# is_superuser / role 等会话状态，为提权链提供判断（D02-01）。
_BLOCKED_FUNCTION_NAMES = frozenset({"set_config", "current_setting"})
_FUNCTION_CALL_PATTERN = re.compile(r"\b([a-z_][a-z0-9_$]*)\s*\(", re.IGNORECASE)
# U&"..." 可用 \005f 之类的转义拼出 agent_message，词法上与受管标识符不同名，故整体禁用。
# 拦截位置在 _scan_sql_literals 识别双引号标识符处（_UnicodeEscapeIdentifierError）：
# 该处持有原始 SQL 片段，比事后在「已还原标识符」的扫描文本上匹配更可靠。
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


class _UnicodeEscapeIdentifierError(_SqlLexError):
    """``U&"..."`` 形态的 Unicode 转义标识符（可用 ``\\005f`` 拼出受管表名，整体禁用）。

    单独成类以便调用方返回与普通词法错误不同的固定拒绝消息（保持既有
    ``Security Alert`` 语义，不弱化拦截）。
    """


def _is_unicode_escape_identifier(sql: str, quote_start: int) -> bool:
    """``quote_start`` 处的双引号是否属于 ``U&"..."`` 转义标识符（允许 ``&`` 与引号间空白）。"""
    i = quote_start - 1
    while i >= 0 and sql[i] in " \t\r\n":
        i -= 1
    return i >= 1 and sql[i] == "&" and sql[i - 1] in "Uu"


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


class _SqlLexScan(typing.NamedTuple):
    """词法扫描结果（D02-01）。

    - ``code``：注释与字符串/数值字面量抹为空格；双引号标识符**还原 ``""`` 转义后
      以两侧补空格**写回，避免 ``FROM"agent_message"`` 粘连成 ``FROMagent_message``
      击穿 ``\\b`` 边界黑名单。
    - ``keyword_code``：在 ``code`` 基础上再抹去双引号标识符，仅保留裸代码（用于危险
      关键字与多语句检查，避免字面量/标识符内的关键字造成误伤）。
    - ``quoted_identifiers``：词法器提取的双引号标识符内容（已还原 ``""``），供逐项
      核对受管标识符（不复用 ``code`` 的边界正则，形成第二重保险）。
    """

    code: str
    keyword_code: str
    quoted_identifiers: tuple[str, ...]


def _scan_sql_literals(sql: str) -> _SqlLexScan:
    """按 PostgreSQL 词法返回 :class:`_SqlLexScan`。

    字面量界定遵循 ``standard_conforming_strings = on``：``'...'`` 内仅 ``''`` 转义；
    ``E'...'`` 额外支持 ``\\`` 转义；``$tag$...$tag$`` 与嵌套 ``/* */`` 整体视为字面量/
    注释；行注释以 ``\\n`` 或 ``\\r`` 结束（与 PostgreSQL 词法一致）。
    """
    code_parts: list[str] = []
    keyword_parts: list[str] = []
    quoted_identifiers: list[str] = []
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
            if _is_unicode_escape_identifier(sql, i):
                raise _UnicodeEscapeIdentifierError("unicode-escaped identifier")
            end = _skip_quoted_identifier(sql, i)
            # D02-01：还原 ``""`` 转义并以两侧补空格写回 code（不得再用 code.replace('"', "")）
            identifier = sql[i + 1 : end - 1].replace('""', '"')
            quoted_identifiers.append(identifier)
            code_parts.append(" " + identifier + " ")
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
    return _SqlLexScan("".join(code_parts), "".join(keyword_parts), tuple(quoted_identifiers))


def _blocked_identifier_error(code: str) -> str | None:
    """在词法扫描后的 ``code`` 上匹配受管标识符/系统目录/pg_* 黑名单。"""
    for pattern in _BLOCKED_IDENTIFIER_PATTERNS:
        identifier = pattern.search(code)
        if identifier:
            return f"Security Alert: Access to managed identifier '{identifier.group(0)}' is not allowed."
    return None


def _blocked_quoted_identifier_error(quoted_identifiers: tuple[str, ...]) -> str | None:
    """逐个核对双引号标识符（词法器已还原 ``""`` 转义）。

    与 :func:`_blocked_identifier_error` 的边界正则互补：即便将来 ``code`` 的补空格
    策略被改动，``"agent_message"`` / ``"pg_read_file"`` / ``"app_state"`` 这类加引号
    形态仍会被本函数拒绝。
    """
    for identifier in quoted_identifiers:
        lowered = identifier.strip().lower()
        if not lowered:
            continue
        if (
            lowered.startswith(_AGENT_MANAGED_TABLE_PREFIX)
            or lowered.startswith("pg_")
            or lowered in _BLOCKED_TABLE_NAMES
            or lowered in _BLOCKED_SCHEMA_IDENTIFIERS
        ):
            return f"Security Alert: Access to managed identifier '{identifier}' is not allowed."
    return None


def validate_read_only_sql(sql_query: str) -> str | None:
    """SQL 控制台应用层前置校验：通过返回 None，否则返回错误消息。

    规则：单条语句 + 仅 SELECT（含 CTE）+ 无危险关键字 + 无受管表/系统目录标识符 +
    无任意执行/文件/大对象/改角色/会话探测函数。仅为快失败提示，安全边界见模块
    docstring 第 1 层（独立只读 LOGIN 角色连接）。
    """
    if not isinstance(sql_query, str) or not sql_query.strip():
        return "Empty query"
    try:
        scan = _scan_sql_literals(sql_query)
    except _UnicodeEscapeIdentifierError:
        return "Security Alert: Unicode-escaped identifiers are not allowed."
    except _SqlLexError as e:
        # F5-P2: R9 脱敏
        return f"SQL Parse Error: {safe_error(e)}"

    code = scan.code
    keyword_code = scan.keyword_code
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

    blocked = _blocked_identifier_error(code) or _blocked_quoted_identifier_error(scan.quoted_identifiers)
    if blocked is not None:
        return blocked

    for function_name in _FUNCTION_CALL_PATTERN.findall(code):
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

    Resource Lifecycle: 两个类级共享引擎（浏览/导出的主库引擎 ``_shared_engine`` 与
    SQL 控制台专用只读引擎 ``_shared_explorer_engine``）。ShutdownCoordinator 可经
    close_all() 在优雅停机时统一释放（View will_unmount 在应用退出时不会触发）。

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
    # SQL 控制台专用只读角色引擎（D02-01 安全边界）：与 _shared_engine 物理隔离，
    # 仅当配置了专用只读连接且身份自检通过时存在；None 表示 fail-closed。
    _shared_explorer_engine: sa.Engine | None = None
    _engine_lock = threading.Lock()

    @classmethod
    def close_all(cls) -> None:
        """关闭共享的同步引擎与 SQL 控制台只读引擎，供 ShutdownCoordinator 调用。

        幂等：多次调用安全。close_all() 后两个类级引擎均置 None，
        下次 _ensure_engine() / _ensure_explorer_engine() 会尝试重新创建。
        """
        with cls._engine_lock:
            # 去重：测试替身可能让两个类属性指向同一引擎，避免重复 dispose
            engines: dict[int, sa.Engine] = {}
            for engine in (cls._shared_engine, cls._shared_explorer_engine):
                if engine is not None:
                    engines.setdefault(id(engine), engine)
            for engine in engines.values():
                try:
                    engine.dispose()
                except Exception as e:
                    logger.warning("[DataExplorerQueryClient] close_all() failed: %s", safe_error(e))
            cls._shared_engine = None
            cls._shared_explorer_engine = None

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

    @classmethod
    def _ensure_explorer_engine(cls) -> sa.Engine | None:
        """惰性创建并自检 SQL 控制台专用只读引擎（D02-01 安全边界，fail-closed）。

        任何一步失败（开通 DDL 失败、建连失败、身份/权限自检不通过）均返回 ``None``，
        由调用方拒绝执行裸 SQL——**绝不回退** ``_shared_engine``（主库连接常为超级
        用户，单条 SELECT 内 ``set_config('role','none',true)`` 即可提权）。

        并发安全：整个解析 + 开通 + 自检在 ``_engine_lock``（threading.Lock）内完成，
        多线程/多协程首次同时触发只做一次初始化（不新增 asyncio 原语类属性，R11）。
        """
        if cls._shared_explorer_engine is not None:
            return cls._shared_explorer_engine

        with cls._engine_lock:
            if cls._shared_explorer_engine is not None:
                return cls._shared_explorer_engine
            engine = cls._build_explorer_engine()
            if engine is None:
                return None
            cls._shared_explorer_engine = engine
            return engine

    @classmethod
    def _build_explorer_engine(cls) -> sa.Engine | None:
        """解析连接来源并建连自检（调用方须持有 ``_engine_lock``）。"""
        # 1) 显式配置（环境变量 / keyring URL）：由运维托管，不做自动开通。
        explicit_url = cls._resolve_explicit_url()
        if explicit_url is not None:
            return cls._create_verified_engine(explicit_url)

        # 2) 已有自动开通口令：直连（避免每次启动都轮转口令）。
        password = get_explorer_readonly_password()
        if password:
            candidate = cls._readonly_url_from_password(password)
            if candidate is not None:
                engine = cls._create_verified_engine(candidate)
                if engine is not None:
                    return engine

        # 3) 首次开通 / 角色被外部误删后的恢复：随机口令 + 幂等 DDL + 重新建连自检。
        provisioned = cls._provision_readonly_role()
        if provisioned is None:
            return None
        candidate = cls._readonly_url_from_password(provisioned)
        if candidate is None:
            logger.error("[DataExplorerQueryClient] SQL console disabled: application DB url is not usable.")
            return None
        return cls._create_verified_engine(candidate)

    @staticmethod
    def _resolve_explicit_url() -> str | None:
        """读取运维显式配置的只读连接 URL（未配置返回 ``None``）。"""
        try:
            return get_explorer_readonly_db_url()
        except Exception as e:
            logger.error(
                "[DataExplorerQueryClient] read-only connection resolution failed: %s",
                safe_error(e),
            )
            return None

    @staticmethod
    def _readonly_url_from_password(password: str) -> str | None:
        """由应用主连接串派生只读角色连接 URL（host/port/db 复用，仅替换身份）。"""
        try:
            base_url = ConfigHandler.get_db_url()
        except Exception as e:
            logger.error("[DataExplorerQueryClient] application DB url lookup failed: %s", safe_error(e))
            return None
        if not base_url:
            return None
        try:
            url = sa.engine.url.make_url(base_url).set(username=_EXPLORER_ROLE, password=password)
            return url.render_as_string(hide_password=False)
        except Exception as e:
            # R9：异常消息可能回显连接串，统一脱敏
            logger.error("[DataExplorerQueryClient] read-only url derivation failed: %s", safe_error(e))
            return None

    @classmethod
    def _create_verified_engine(cls, readonly_url: str) -> sa.Engine | None:
        """给定只读连接串建引擎并自检；不通过则释放并返回 ``None``（fail-closed）。"""
        engine: sa.Engine | None = None
        try:
            engine = sa.create_engine(
                to_sync_db_url(readonly_url),
                echo=False,
                # R9：异常消息/日志不得回显连接串中的凭据与绑定参数
                hide_parameters=True,
                connect_args={"connect_timeout": _CONNECT_TIMEOUT_SECONDS},
                **get_db_pool_config(),
            )
            if not cls._verify_explorer_identity(engine):
                logger.error(
                    "[DataExplorerQueryClient] SQL console disabled: connection identity must be role '%s' "
                    "without SUPERUSER/BYPASSRLS and without SELECT on managed tables.",
                    _EXPLORER_ROLE,
                )
                engine.dispose()
                return None
        except Exception as e:
            if engine is not None:
                with contextlib.suppress(Exception):
                    engine.dispose()
            logger.error(
                "[DataExplorerQueryClient] SQL console read-only engine init failed: %s",
                safe_error(e),
            )
            return None
        return engine

    @staticmethod
    def _provision_readonly_role() -> str | None:
        """幂等开通/轮转专用只读角色，返回新口令（失败返回 ``None``）。

        口令由 ``secrets.token_urlsafe`` 随机生成，仅经 GUC 绑定参数进入 DDL，
        成功后存 keyring（R10：不硬编码、不落日志/文件；R9：注册到 DataSanitizer）。
        开通 DDL 走**独立 async 引擎**，由 ``asyncio.run`` 在当前（线程池）线程的
        短生命周期事件循环上执行，不阻塞 UI 事件循环（R16）。
        """
        password = secrets.token_urlsafe(32)
        DataSanitizer.register_secret(password, sensitive_slot=True)
        try:
            _provision_readonly_role_blocking(password)
        except Exception as e:
            logger.error("[DataExplorerQueryClient] read-only role provisioning failed: %s", safe_error(e))
            return None
        if not save_explorer_readonly_password(password):
            # 口令未持久化不影响本次会话，下次启动会重新开通（幂等）
            logger.warning(
                "[DataExplorerQueryClient] read-only role password could not be persisted to keyring; "
                "provisioning will repeat on next start."
            )
        return password

    @staticmethod
    def _verify_explorer_identity(engine: sa.Engine) -> bool:
        """校验连接身份与最小权限（fail-closed）。

        要求：``session_user`` 为 ``_EXPLORER_ROLE``、不具备 SUPERUSER/BYPASSRLS、
        且对受管表（``agent_*`` / ``app_state``）无 SELECT 权限。非 PostgreSQL 方言
        一律视为不通过（SQL 控制台仅支持 PostgreSQL）。
        """
        if engine.dialect.name != "postgresql":
            return False
        with engine.connect() as conn:
            row = conn.execute(sa.text(_ROLE_IDENTITY_CHECK_SQL)).fetchone()
            if row is None or row[0] != _EXPLORER_ROLE or bool(row[1]) or bool(row[2]):
                return False
            managed = conn.execute(sa.text(_ROLE_MANAGED_ACCESS_CHECK_SQL)).scalar()
            return managed == 0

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

        NOTE: This method intentionally accepts raw SQL (user's explicit intent).
        Defense layers (see module docstring):
        1. dedicated least-privilege read-only LOGIN role connection, whose
           ``session_user`` is ``qtrading_explorer_ro`` (security boundary; fail-closed
           when unconfigured or identity check fails);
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
        # 0. Application-layer pre-check (fast fail; R9 脱敏由 validator 内部处理)。
        #    先做纯字符串校验：非法 SQL 不必触碰连接配置/建连（也就无需读 keyring）。
        validation_error = validate_read_only_sql(sql_query)
        if validation_error is not None:
            return {"success": False, "data": None, "error": validation_error}

        # 1. 第 1 层（安全边界）：专用只读角色连接。未配置/身份不符 → fail-closed，
        #    绝不回退主库引擎（主库会话常为超级用户）。
        engine = self._ensure_explorer_engine()
        if engine is None:
            return {"success": False, "data": None, "error": _SQL_CONSOLE_DISABLED_ERROR}

        # 2. Execute with strictly Read-Only transaction and Memory Protection
        # P0-1: Use REPEATABLE READ + SET TRANSACTION READ ONLY instead of
        # AUTOCOMMIT.  AUTOCOMMIT is NOT read-only — it auto-commits every
        # statement, allowing writes to slip through if the keyword/lexer checks
        # are bypassed (e.g. SELECT ... INTO, COPY ... TO PROGRAM).
        try:
            with engine.connect() as conn:
                conn = conn.execution_options(isolation_level="REPEATABLE READ")
                with conn.begin():
                    conn.execute(sa.text("SET TRANSACTION READ ONLY"))
                    # C6: SET LOCAL 在事务内生效，超时后语句被服务端取消（resource 滥用防线）
                    # DAT-08: SET 不支持参数绑定，改用 set_config(..., true) 等价 SET LOCAL（仅当前事务生效；依赖下方显式事务块）
                    conn.execute(sa.text("SELECT set_config('statement_timeout', :v, true)"), {"v": _STATEMENT_TIMEOUT})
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
