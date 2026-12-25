import asyncio
import datetime
import functools
import logging
import re
import typing
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

import pandas as pd

from utils.correlation import ensure_correlation_id
from utils.error_classifier import (
    classify_error,
    classify_severity,
    get_error_message_key,
)
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.thread_pool import TaskType, ThreadPoolManager
from utils.time_utils import get_now

from data.persistence.data_explorer_query_client import DataExplorerQueryClient, FilterValidationError
from data.sync.base import safe_error  # F5-P3: R9 异常脱敏
from ui.viewmodels import Message
from ui.viewmodels._export_utils import _csv_bytes, _export_csv, _write_xlsx, _xlsx_bytes
from ui.viewmodels.observable_mixin import ObservableViewModelMixin

logger = logging.getLogger(__name__)

_NUMERIC_TYPE_PATTERN = re.compile(
    r"(INT|REAL|FLOAT|DOUBLE|NUMERIC|DECIMAL)",
    re.IGNORECASE,
)

# Phase 6.3 (FR-UX-006): Export row limit — exporting all data caps at this count
MAX_EXPORT_ROWS = 50000


@dataclass(frozen=True)
class TableRow:
    """表数据行 (L771: frozen dataclass). values 与 state.table_columns 按索引对齐."""

    values: tuple[Any, ...] = ()


@dataclass(frozen=True)
class SqlResultRow:
    """SQL 结果行 (L771: frozen dataclass). values 与 state.sql_result_columns 按索引对齐."""

    values: tuple[Any, ...] = ()


@dataclass(frozen=True)
class SqlErrorInfo:
    """SQL 执行错误 (D6: VM 不感知 locale, 存 i18n key + format_args + 脱敏原文).

    - ``message_key``/``format_args``: 由 get_error_message_key 产出, View 按当前 locale 翻译
    - ``raw_detail``: DB 原始错误(DataSanitizer 脱敏), View 折叠展示供排查
    - ``format_args``: 构造时复制并只读包装, 防止消费方原地修改旧快照绕过 _set_state (L771)
    """

    message_key: str
    format_args: Mapping[str, str] = field(default_factory=dict)
    raw_detail: str | None = None

    def __post_init__(self) -> None:
        # frozen 仅冻结属性引用; format_args 若直接持有可变 dict, 消费方可原地修改旧快照。
        # 复制后经 MappingProxyType 只读包装, 保留 Mapping 读取语义与 ** 展开兼容性。
        object.__setattr__(self, "format_args", MappingProxyType(dict(self.format_args)))


@dataclass(frozen=True)
class DataExplorerState:
    """DataExplorerViewModel 的不可变状态快照 (L771 合规).

    所有业务数据直接放入 state, 用 tuple[Row, ...] 替代 DataFrame/dict.
    View = f(state), 无 dual-track.
    """

    # Table Explorer State
    current_table: str = "stock_basic"
    current_page: int = 1
    page_size: int = 50
    total_rows: int = 0
    sort_col_index: int | None = None
    sort_asc: bool = True
    filter_col: str | None = None
    filter_op: str = "="
    filter_val: str = ""
    # D4: 过滤条件草稿 (View 输入中间态, 与已提交 filter_col/op/val 分离;
    #     点击查询时由 commit_filter() 提交, 消除 View 侧局部 use_state 双轨)
    filter_col_draft: str | None = None
    filter_op_draft: str = "="
    filter_val_draft: str = ""
    is_loading: bool = False
    tables_loaded: bool = False
    error_message: Message | None = None
    # 轻量集合状态(tuple/frozenset 替代 list/set)
    tables_list: tuple[str, ...] = ()
    table_columns: tuple[str, ...] = ()
    numeric_cols: frozenset[str] = frozenset()
    # 业务数据 (L771 合规: tuple[Row, ...], 直接暴露)
    table_rows: tuple[TableRow, ...] = ()
    # SQL Console State
    sql_is_executing: bool = False
    sql_success: bool = False
    sql_result_columns: tuple[str, ...] = ()
    sql_result_rows: tuple[SqlResultRow, ...] = ()
    # D6: SqlErrorInfo(key, params, raw_detail) — VM 不持有已翻译字符串
    sql_error: SqlErrorInfo | None = None
    # Phase 6.4 (FR-UX-006): 数据新鲜度 (daily_quotes 最新 trade_date + 滞后天数)
    data_latest_date: str = ""  # YYYY-MM-DD formatted, empty = not loaded
    data_lag_days: int = 0  # today - latest_date in days


class DataExplorerViewModel(ObservableViewModelMixin[DataExplorerState]):
    """ViewModel for DataExplorerView (MVVM-001 fix, 声明式形态).

    Holds all business state for both TableViewerTab and SQLConsoleTab.
    No Flet dependencies. All DB access goes through DataExplorerQueryClient
    dispatched to ThreadPoolManager.

    形态契约(CLAUDE.md §3.2 + CONTRIBUTING.md L771):
    - 全部业务状态(含 DataFrame/dict 派生数据)封装为 frozen `DataExplorerState`
      的 tuple[Row, ...] 字段;
    - View = f(state), 无 dual-track property 拉取/version 通知.
    """

    def __init__(
        self,
        db_manager: DataExplorerQueryClient | None = None,
        thread_pool: ThreadPoolManager | None = None,
    ):
        # NOTE(lazy): _db 声明为非 Optional 以避免 11 处 reportOptionalMemberAccess warning.
        #   dispose() 后 _db 被 cast 为 None，但调用方由 _disposed flag 守护，不会访问 _db.
        #   ceiling: dispose 后调用方若忘记检查 _disposed 直接访问 _db 会抛 AttributeError.
        #   upgrade: 改用 _get_db() helper 方法返回 DataExplorerQueryClient（内部 raise）.
        self._db: DataExplorerQueryClient = db_manager or DataExplorerQueryClient()
        self._tp = thread_pool or ThreadPoolManager()  # noqa: R16 - 持有注册单例引用（幂等工厂），线程池实例由统一生命周期管理

        # Internal state (frozen snapshot)
        self._state = DataExplorerState()
        # M-UI-16 复核: 切表代次。load_table_schema/query_data 在 await 前登记代次,
        # 回执只有代次仍匹配时才写回 state — 旧表（旧代次）晚到的 schema/数据不得覆盖新表
        # (修复 A→B→C 乱序返回导致「列头为旧表、单元格全 None」)。_loading_generation
        # 记录 is_loading 的持有代次, 使旧代次收尾不得清掉新代次的加载态。
        self._table_generation: int = 0
        self._loading_generation: int | None = None
        # D09-07: SQL 控制台请求代次。每次 execute_sql 取新代次, 只有最新代次可写回
        # state — 晚到的慢查询不得覆盖新查询结果。_sql_executing_generation 记录
        # sql_is_executing 的持有代次, 使先完成者不得提前复位后发查询的执行态。
        self._sql_generation: int = 0
        self._sql_executing_generation: int | None = None
        self._init_mixin_fields()

    def _set_state(self, **changes: Any) -> None:
        """Update state fields and notify subscribers.

        disposed guard: dispose 后阻止延迟完成的异步任务更新 state/subscriber
        (对齐 ScreenerViewModel, 见 screener_view_model.py). 与 Mixin._set_state
        disposed guard 冗余但不冲突，保留作为短路优化。
        """
        if self._disposed:
            return
        super()._set_state(**changes)

    def _invoke_single_subscriber(self, cb: Callable[[DataExplorerState], None], snap: DataExplorerState) -> None:
        """覆盖 per-cb 调用策略：DEVM-specific try/except + warning logging。

        不再 override 终态骨架 _notify()（避免跨线程修复被绕过，架构 P0-1 修复）。
        """
        try:
            cb(snap)
        except Exception as e:
            logger.warning("[DataExplorerVM] Subscriber error: %s", safe_error(e), exc_info=True)

    def dispose(self):
        """Release resources held by this ViewModel."""
        if self._disposed:
            return
        self._disposed = True
        # D09-07: 递增 SQL 代次并释放执行态所有权 — dispose 后迟到的查询回执代次必然
        # 失配, 既不写 state 也不复位执行态 (与 _set_state 的 disposed guard 双重防护)。
        self._sql_generation += 1
        self._sql_executing_generation = None
        # 直接赋值, 不通过 _set_state (避免触发 _notify 且避开 disposed guard).
        self._state = replace(
            self._state,
            tables_list=(),
            table_columns=(),
            numeric_cols=frozenset(),
            table_rows=(),
            tables_loaded=False,
            error_message=None,
            sql_is_executing=False,
            sql_success=False,
            sql_result_columns=(),
            sql_result_rows=(),
            sql_error=None,
        )
        if self._db is not None:
            self._db.close()
            self._db = typing.cast(DataExplorerQueryClient, None)
        # Mixin 统一清理：subscribers / loop / pending handle / deque
        super().dispose()

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def init_tables(self):
        """Load the list of all database tables."""
        ensure_correlation_id()
        if self._disposed:
            return []
        try:
            tables = await self._tp.run_async(TaskType.CPU, self._db.get_all_tables)
            if not tables:
                logger.warning("[DataExplorerVM] DB 无可用表或连接失败，不进入已加载态")
                # M-UI-16: 空表/连接失败须显式进入错误态 — get_all_tables 将连接失败吞为
                # []（data_explorer_query_client.get_all_tables except 分支），VM 仅凭空
                # 列表无法区分「空库」与「连接失败」，但两者用户均无法自救，须呈现
                # ErrorState(retry) 而非落到 View 兜底 loading 占位（否则永久转圈假象）。
                self._advance_table_generation_if_changed("")
                self._set_state(
                    tables_list=(),
                    tables_loaded=False,
                    current_table="",
                    error_message=Message("data_err_load_schema", {}),
                )
                return ()
            current_table = "stock_basic" if "stock_basic" in tables else tables[0]
            self._advance_table_generation_if_changed(current_table)
            self._set_state(
                tables_list=tuple(tables),
                tables_loaded=True,
                current_table=current_table,
            )
            return self._state.tables_list
        except asyncio.CancelledError:
            logger.warning("[DataExplorerVM] Cancelled during init_tables.")
            raise
        except Exception as e:
            error_info = classify_error(e, context="db")
            severity = classify_severity(e, context="db")
            if severity == "system":
                logger.critical(
                    "[DataExplorerVM] SYSTEM-LEVEL failure in init_tables: %s", safe_error(e), exc_info=True
                )
                raise
            elif severity == "recoverable":
                logger.warning(
                    "[DataExplorerVM] Recoverable error (%s) in init_tables: %s",
                    error_info["code"],
                    safe_error(e),
                    exc_info=True,
                )
            else:
                logger.error("[DataExplorerVM] Operational error in init_tables: %s", safe_error(e), exc_info=True)
            self._set_state(
                error_message=Message(
                    error_info.get("message_key", "common_err_unknown"),
                    error_info.get("format_args") or {},
                )
            )
            return []

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def load_data_freshness(self) -> None:
        """Load data freshness info from daily_quotes (Phase 6.4, FR-UX-006).

        Queries ``MAX(trade_date)`` from ``daily_quotes``, formats as YYYY-MM-DD,
        and computes lag days vs today. Updates ``state.data_latest_date`` and
        ``state.data_lag_days``. Non-fatal: failures log + leave state unchanged.
        """
        ensure_correlation_id()
        if self._disposed:
            return
        try:
            raw = await self._tp.run_async(TaskType.CPU, self._db.get_latest_trade_date)
            if not raw:
                self._set_state(data_latest_date="", data_lag_days=0)
                return
            # trade_date stored as YYYYMMDD string (8 digits) or int
            date_str = str(raw)
            if len(date_str) == 8 and date_str.isdigit():
                latest = datetime.datetime.strptime(date_str, "%Y%m%d").date()  # noqa: DTZ007  YYYYMMDD 业务日期字符串无时区语义
                formatted = latest.strftime("%Y-%m-%d")
            else:
                # Already YYYY-MM-DD or other format — use as-is
                formatted = date_str
                try:
                    latest = datetime.datetime.strptime(date_str[:10], "%Y-%m-%d").date()  # noqa: DTZ007  YYYY-MM-DD 业务日期字符串无时区语义
                except ValueError:
                    self._set_state(data_latest_date=date_str, data_lag_days=0)
                    return
            today = get_now().date()
            lag = max(0, (today - latest).days)
            self._set_state(data_latest_date=formatted, data_lag_days=lag)
        except asyncio.CancelledError:
            logger.warning("[DataExplorerVM] Cancelled during load_data_freshness.")
            raise
        except Exception as e:
            logger.warning("[DataExplorerVM] load_data_freshness failed (non-fatal): %s", safe_error(e), exc_info=True)

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def load_table_schema(self, table_name: str):
        """Load column schema for a given table."""
        ensure_correlation_id()
        if self._disposed:
            return []
        generation = self._table_generation
        try:
            schema = await self._tp.run_async(TaskType.CPU, self._db.get_table_schema, table_name)
            if generation != self._table_generation:
                # M-UI-16 复核: 旧代次 schema 不得写回 (否则新表沿用旧表列头 → 单元格全 None)
                logger.debug(
                    "[DataExplorerVM] Discard stale schema for table=%s (generation %d -> %d).",
                    table_name,
                    generation,
                    self._table_generation,
                )
                return schema
            new_columns = [col["name"] for col in schema]
            new_numeric = self._detect_numeric_cols(schema)
            self._set_state(
                table_columns=tuple(new_columns),
                numeric_cols=frozenset(new_numeric),
            )
            return schema
        except asyncio.CancelledError:
            logger.warning("[DataExplorerVM] Cancelled during load_table_schema.")
            raise
        except Exception as e:
            error_info = classify_error(e, context="db")
            severity = classify_severity(e, context="db")
            if severity == "system":
                logger.critical(
                    "[DataExplorerVM] SYSTEM-LEVEL failure in load_table_schema: %s", safe_error(e), exc_info=True
                )
                raise
            elif severity == "recoverable":
                logger.warning(
                    "[DataExplorerVM] Recoverable error (%s) in load_table_schema: %s",
                    error_info["code"],
                    safe_error(e),
                    exc_info=True,
                )
            else:
                logger.error(
                    "[DataExplorerVM] Operational error in load_table_schema: %s", safe_error(e), exc_info=True
                )
            if generation == self._table_generation:
                self._set_state(
                    error_message=Message(
                        error_info.get("message_key", "common_err_unknown"),
                        error_info.get("format_args") or {},
                    )
                )
            return []

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def query_data(
        self,
        table_name: str | None = None,
        page: int | None = None,
        filters: list | None = None,
        sort_col_name: str | None = None,
        sort_ascending: bool | None = None,
    ) -> pd.DataFrame:
        """Query table data with pagination, filters, and sorting.

        返回原始 DataFrame (供测试/export 场景), 同时将数据转换为
        ``tuple[TableRow, ...]`` 写入 ``state.table_rows`` (供 View 渲染).
        """
        ensure_correlation_id()
        if self._disposed:
            return pd.DataFrame()
        generation = self._table_generation
        # 同代次已有查询在途时拒绝重复请求; 旧代次仍持有 is_loading 时不得阻塞新代次
        # (否则切表后新表数据永不加载)。is_loading 由外部置位 (_loading_generation 为 None)
        # 时仍按在途处理, 保持既有并发守卫语义。
        if self._state.is_loading and self._loading_generation in (None, generation):
            return pd.DataFrame()

        self._loading_generation = generation
        self._set_state(is_loading=True)
        try:
            tbl = table_name or self._state.current_table
            pg = page if page is not None else self._state.current_page
            flt = filters if filters is not None else self._build_filters()
            sort = sort_col_name if sort_col_name is not None else self._resolve_sort_col_name()
            asc = sort_ascending if sort_ascending is not None else self._state.sort_asc

            count = await self._tp.run_async(
                TaskType.CPU,
                functools.partial(self._db.get_table_count, tbl, flt),
            )

            df = await self._tp.run_async(
                TaskType.CPU,
                functools.partial(self._db.query_table, tbl, pg, self._state.page_size, flt, sort, asc),
            )
            if generation != self._table_generation:
                # M-UI-16 复核: 旧代次数据不得写回 (切表后新表状态不可被旧表查询结果覆盖)
                logger.debug(
                    "[DataExplorerVM] Discard stale query result for table=%s (generation %d -> %d).",
                    tbl,
                    generation,
                    self._table_generation,
                )
                return df
            # 声明式: 数据写入 state.table_rows (L771 合规, tuple[Row, ...])
            # 重读 self._state 拿最新 snapshot 避免 await 期间竞态 (race safety)
            columns = self._state.table_columns
            changes: dict[str, Any] = {
                "total_rows": count,
                "table_rows": _df_to_table_rows(df, columns),
                # UIR-F13-002: 重试成功后清除上一次失败遗留的错误态
                "error_message": None,
            }
            if page is not None:
                changes["current_page"] = page
            self._set_state(**changes)
            return df
        except asyncio.CancelledError:
            logger.warning("[DataExplorerVM] Cancelled during query_data.")
            raise
        except FilterValidationError as e:
            # 非法筛选值（按反射列类型解析失败）：给出可读校验提示，不落到裸 DB 异常分类
            logger.warning("[DataExplorerVM] Invalid filter rejected before DB execution: %s", safe_error(e))
            if generation == self._table_generation:
                self._set_state(
                    error_message=Message("data_filter_invalid", {"detail": safe_error(e)}),
                    table_rows=(),
                    total_rows=0,
                )
            return pd.DataFrame()
        except Exception as e:
            error_info = classify_error(e, context="db")
            severity = classify_severity(e, context="db")
            if severity == "system":
                logger.critical("[DataExplorerVM] SYSTEM-LEVEL failure in query_data: %s", safe_error(e), exc_info=True)
                raise
            elif severity == "recoverable":
                logger.warning(
                    "[DataExplorerVM] Recoverable error (%s) in query_data: %s",
                    error_info["code"],
                    safe_error(e),
                    exc_info=True,
                )
            else:
                logger.error("[DataExplorerVM] Operational error in query_data: %s", safe_error(e), exc_info=True)
            if generation == self._table_generation:
                # UIR-F13-002: 计数成功但读行失败也整次失败（不写 total_rows），并清空旧结果 +
                # 发布可本地化错误，避免把「执行失败」渲染成「表无数据/筛选无结果」。
                self._set_state(
                    error_message=Message(
                        error_info.get("message_key", "common_err_unknown"),
                        error_info.get("format_args") or {},
                    ),
                    table_rows=(),
                    total_rows=0,
                )
            return pd.DataFrame()
        finally:
            # 仅持有 is_loading 的代次可清加载态, 避免旧代次收尾关闭新代次的 loading
            if self._loading_generation == generation:
                self._loading_generation = None
                self._set_state(is_loading=False)

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def query_count(
        self,
        table_name: str | None = None,
        filters: list | None = None,
    ):
        """Query total row count for a table."""
        ensure_correlation_id()
        if self._disposed:
            return 0
        try:
            tbl = table_name or self._state.current_table
            flt = filters if filters is not None else self._build_filters()
            count = await self._tp.run_async(
                TaskType.CPU,
                functools.partial(self._db.get_table_count, tbl, flt),
            )
            self._set_state(total_rows=count)
            return count
        except asyncio.CancelledError:
            logger.warning("[DataExplorerVM] Cancelled during query_count.")
            raise
        except FilterValidationError as e:
            # 非法筛选值：可读校验提示（同 query_data），不触库即返回 0
            logger.warning("[DataExplorerVM] Invalid filter rejected before DB execution: %s", safe_error(e))
            self._set_state(error_message=Message("data_filter_invalid", {"detail": safe_error(e)}))
            return 0
        except Exception as e:
            error_info = classify_error(e, context="db")
            severity = classify_severity(e, context="db")
            if severity == "system":
                logger.critical(
                    "[DataExplorerVM] SYSTEM-LEVEL failure in query_count: %s", safe_error(e), exc_info=True
                )
                raise
            elif severity == "recoverable":
                logger.warning(
                    "[DataExplorerVM] Recoverable error (%s) in query_count: %s",
                    error_info["code"],
                    safe_error(e),
                    exc_info=True,
                )
            else:
                logger.error("[DataExplorerVM] Operational error in query_count: %s", safe_error(e), exc_info=True)
            self._set_state(
                error_message=Message(
                    error_info.get("message_key", "common_err_unknown"),
                    error_info.get("format_args") or {},
                )
            )
            return 0

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def export_data(self, current_page_only: bool = True):
        """Export table data for CSV download.

        Raises:
            asyncio.CancelledError: 取消时传播 (R2)
            Exception: 读行失败时向上传播，由 View 提示「导出失败」。**不得返回空 DataFrame**
                冒充「无可导出数据」（UIR-F13-002：导出失败与合法空表是两种不同结论）。
                导出命令不改变表格区已有状态（失败仅由 View 的 toast 反馈）。
        """
        ensure_correlation_id()
        if self._disposed:
            return pd.DataFrame()
        try:
            tbl = self._state.current_table
            flt = self._build_filters()
            sort = self._resolve_sort_col_name()
            asc = self._state.sort_asc
            pg = self._state.current_page
            ps = self._state.page_size

            if not current_page_only:
                pg = 1
                ps = MAX_EXPORT_ROWS

            df = await self._tp.run_async(
                TaskType.CPU,
                functools.partial(self._db.query_table, tbl, pg, ps, flt, sort, asc),
            )
            return df
        except asyncio.CancelledError:
            logger.warning("[DataExplorerVM] Cancelled during export_data.")
            raise
        except Exception as e:
            error_info = classify_error(e, context="db")
            severity = classify_severity(e, context="db")
            if severity == "system":
                logger.critical(
                    "[DataExplorerVM] SYSTEM-LEVEL failure in export_data: %s", safe_error(e), exc_info=True
                )
                raise
            elif severity == "recoverable":
                logger.warning(
                    "[DataExplorerVM] Recoverable error (%s) in export_data: %s",
                    error_info["code"],
                    safe_error(e),
                    exc_info=True,
                )
            else:
                logger.error("[DataExplorerVM] Operational error in export_data: %s", safe_error(e), exc_info=True)
            # UIR-F13-002: 失败不得返回空 DataFrame（View 会误报「无可导出数据」），
            # 原样传播给 View 的导出错误提示；表格区状态保持不变。
            raise

    async def write_csv(self, df: pd.DataFrame, filepath: str) -> None:
        """将 DataFrame 写入 CSV 文件 (阻塞磁盘 IO, 下沉到 VM 以符合 MVVM 契约).

        列名与文本单元格做公式前缀中和（见 ``_export_utils``），经 ``TaskType.IO``
        线程池写盘（R16：磁盘 IO 与纯 CPU 序列化分池）。

        Args:
            df: 待写入的 DataFrame
            filepath: 目标文件路径

        Raises:
            asyncio.CancelledError: 取消时传播 (R2)
            Exception: 文件写入失败时传播, 由调用方处理 UI 反馈
        """
        await self._tp.run_async(TaskType.IO, _export_csv, df, filepath)

    async def write_excel(self, df: pd.DataFrame, filepath: str) -> None:
        """将 DataFrame 写入 Excel 文件 (阻塞磁盘 IO, 下沉到 VM 以符合 MVVM 契约).

        文本单元格显式写为字符串类型（列名同受保护，避免 ``openpyxl`` 按公式落盘），
        经 ``TaskType.IO`` 线程池写盘（R16）。

        Args:
            df: 待写入的 DataFrame
            filepath: 目标文件路径

        Raises:
            asyncio.CancelledError: 取消时传播 (R2)
            Exception: 文件写入失败时传播, 由调用方处理 UI 反馈
        """
        await self._tp.run_async(TaskType.IO, _write_xlsx, df, filepath)

    async def export_data_bytes(self, df: pd.DataFrame, format_: str) -> bytes:
        """将本次已取得的导出 DataFrame 序列化为浏览器下载所需 bytes (R16 线程池).

        Flet 1.1.0 ``FilePicker.save_file`` 在 Web 模式下缺少 ``src_bytes`` 会抛
        ValueError, 故由 VM 统一序列化后交给 View 传入; 桌面仍走 write_csv/write_excel.

        列名与文本单元格做公式前缀中和（CSV/XLSX 均同），纯内存序列化经
        ``TaskType.CPU`` 线程池提交，与磁盘落盘（IO 池）分池（R16）。

        Args:
            df: 本次导出已取得的 DataFrame
            format_: "csv" 或 "xlsx"

        Returns:
            序列化后的文件字节 (CSV 带 UTF-8 BOM, 与 write_csv 一致)

        Raises:
            asyncio.CancelledError: 取消时传播 (R2)
            Exception: 序列化失败时传播, 由 View 提示「导出失败」
        """
        if format_ == "csv":
            return await self._tp.run_async(TaskType.CPU, _csv_bytes, df)
        return await self._tp.run_async(TaskType.CPU, _xlsx_bytes, df)

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def execute_sql(self, sql: str) -> dict:
        """Execute a read-only SQL query from the SQL Console.

        返回原始 dict ``{success, data, error}`` (供测试/状态显示), 同时将结果
        转换为 ``sql_success``/``sql_result_columns``/``sql_result_rows``/``sql_error``
        写入 state (供 View 渲染).

        D09-07 并发/乱序隔离: 每次调用取新代次 (``_sql_generation``), 只有最新代次的
        回执可写 state —— 按钮禁用生效前的双击窗口或并发调用时, 晚返回的慢查询不得
        覆盖新查询结果; ``sql_is_executing`` 由 ``_sql_executing_generation`` 记录持有
        代次, 先完成者不得提前复位后发查询的执行态。返回值契约不变: 每次调用仍返回
        自己查询的原始 dict (即便其 state 写入已被更新的查询取代)。
        """
        ensure_correlation_id()
        if self._disposed:
            return {"success": False, "data": None, "error": "ViewModel disposed"}
        if not sql or not sql.strip():
            return {"success": False, "data": None, "error": "Empty query"}

        generation = self._sql_generation + 1
        self._sql_generation = generation
        self._sql_executing_generation = generation
        self._set_state(sql_is_executing=True)
        try:
            result = await self._tp.run_async(TaskType.CPU, self._db.execute_sql, sql)
            if generation != self._sql_generation:
                # D09-07: 旧代次回执 (含 dispose 后迟到) 不得写 state — 避免慢查询覆盖新结果
                logger.debug(
                    "[DataExplorerVM] Discard stale SQL result (generation %d -> %d).",
                    generation,
                    self._sql_generation,
                )
                return result
            # 声明式: 结果写入 state (L771 合规, tuple[Row, ...])
            state_fields = _sql_result_to_state_fields(result)
            # D6: DB 层直接返回的文本错误 (无 i18n key, 如 "Only SELECT allowed")
            # 统一包 SqlErrorInfo(_raw_msg_), 令 sql_error 字段保持单一类型 SqlErrorInfo.
            raw_err = state_fields.get("sql_error")
            if isinstance(raw_err, str):
                state_fields["sql_error"] = SqlErrorInfo("_raw_msg_", {"default": raw_err}, raw_detail=raw_err)
            self._set_state(**state_fields)
            return result
        except asyncio.CancelledError:
            logger.warning("[DataExplorerVM] Cancelled during execute_sql.")
            raise
        except Exception as e:
            error_info = classify_error(e, context="db")
            severity = classify_severity(e, context="db")
            if severity == "system":
                logger.critical(
                    "[DataExplorerVM] SYSTEM-LEVEL failure in execute_sql: %s", safe_error(e), exc_info=True
                )
                raise
            elif severity == "recoverable":
                logger.warning(
                    "[DataExplorerVM] Recoverable error (%s) in execute_sql: %s",
                    error_info["code"],
                    safe_error(e),
                    exc_info=True,
                )
            else:
                logger.error("[DataExplorerVM] Operational error in execute_sql: %s", safe_error(e), exc_info=True)
            # D6: VM 产出 SqlErrorInfo(key, params, raw_detail)，View 按 locale 翻译；原文脱敏后折叠展示
            msg = get_error_message_key(error_info)
            error_result = {
                "success": False,
                "data": None,
                "error": SqlErrorInfo(msg.key, msg.params, raw_detail=safe_error(e)),
            }
            # D09-07: 旧代次的失败回执同样不得改写新查询已写入的成功态
            if generation == self._sql_generation:
                self._set_state(**_sql_result_to_state_fields(error_result))
            return error_result
        finally:
            # D09-07: 仅持有执行态的代次可复位, 避免先完成者提前关闭后发查询的执行态
            # (否则后发查询在途时按钮已恢复可用)。
            if self._sql_executing_generation == generation:
                self._sql_executing_generation = None
                self._set_state(sql_is_executing=False)

    def get_table_alias(self, table_name: str) -> str:
        """获取表别名 (Task 5.1: 从 View 迁入, 内聚到 VM).

        View 通过本方法消费 ``MetaDataManager.get_table_alias``，不再直接 import
        ``data`` 业务对象 (CLAUDE.md §3.2 MVVM 契约)。
        """
        from data.persistence.metadata_manager import MetaDataManager

        return MetaDataManager.get_table_alias(table_name)

    def get_column_alias(self, table_name: str | None, col: str) -> str:
        """获取列别名 (Task 5.1: 从 View 迁入, 内聚到 VM).

        View 通过本方法消费 ``MetaDataManager.get_column_alias``，不再直接 import
        ``data`` 业务对象 (CLAUDE.md §3.2 MVVM 契约)。
        """
        from data.persistence.metadata_manager import MetaDataManager

        return MetaDataManager.get_column_alias(table_name, col)

    def set_filter(self, col: str, op: str, val: str):
        """Set the current filter parameters."""
        self._set_state(filter_col=col, filter_op=op, filter_val=val)

    # --- D4: 过滤草稿 (View 输入中间态) ---

    def set_filter_draft_col(self, col: str | None) -> None:
        """记录过滤列草稿 (None 表示跟随默认列)."""
        self._set_state(filter_col_draft=col)

    def set_filter_draft_op(self, op: str) -> None:
        """记录过滤操作符草稿."""
        self._set_state(filter_op_draft=op)

    def set_filter_draft_val(self, val: str) -> None:
        """记录过滤值草稿."""
        self._set_state(filter_val_draft=val)

    def commit_filter(self) -> None:
        """将过滤草稿提交为已生效过滤条件 (D4: 消除 View 双轨 state).

        过滤列草稿为 None 时回退到当前表第一列 (与原 View effective_filter_col 一致).
        """
        col = self._state.filter_col_draft or (self._state.table_columns[0] if self._state.table_columns else None)
        self._set_state(
            filter_col=col,
            filter_op=self._state.filter_op_draft,
            filter_val=self._state.filter_val_draft,
        )

    def clear_filter(self) -> None:
        """UX-07 (P2-02): 清除已生效与草稿过滤条件 (保留当前表选择).

        仅重置过滤相关字段, 不动分页/排序/当前表 — "保留当前表选择"
        且清除后重查询由 View 经 page.run_task 调度 query_data 完成
        (VM 命令同步仅改状态, 与 commit_filter 同模式).
        """
        self._set_state(
            filter_col=None,
            filter_op="=",
            filter_val="",
            filter_col_draft=None,
            filter_op_draft="=",
            filter_val_draft="",
        )

    def set_sort(self, col_index: int | None, ascending: bool):
        """Set the current sort column index and direction."""
        if col_index is not None and not isinstance(col_index, int):
            logger.warning(
                "[DataExplorerVM] set_sort received non-int col_index: %r, ignoring.",
                col_index,
            )
            return
        self._set_state(sort_col_index=col_index, sort_asc=ascending)

    def _advance_table_generation_if_changed(self, table_name: str) -> None:
        """当前表变化时推进切表代次, 使在途旧表回执失效 (M-UI-16 复核)。"""
        if table_name != self._state.current_table:
            self._table_generation += 1

    def set_table(self, table_name: str) -> None:
        """Set the current table name(View 调用,替代直接属性写入)。"""
        self._advance_table_generation_if_changed(table_name)
        self._set_state(current_table=table_name)

    def mark_tables_stale(self) -> None:
        """标记 tables 为 stale,强制下次 mount 时重新加载(broadcast 消息触发)。"""
        self._set_state(tables_loaded=False)

    def reset_table_state(self):
        """Reset pagination, sort, and filter state for a table switch.

        PR-478 修复: 同时清空 table_columns/numeric_cols/table_rows/total_rows,
        使切表后 TABLE_READY EID 能可靠地从「消失」翻转到「出现」(等待真实
        加载状态而非上一张表遗留状态). TABLE_DROPDOWN 的 on_change → _do_table_change
        调用本方法在 set_table 之后、load_table_schema 之前执行.
        """
        self._set_state(
            current_page=1,
            sort_col_index=None,
            sort_asc=True,
            filter_col=None,
            filter_op="=",
            filter_val="",
            filter_col_draft=None,
            filter_op_draft="=",
            filter_val_draft="",
            table_columns=(),
            numeric_cols=frozenset(),
            table_rows=(),
            total_rows=0,
            error_message=None,
        )

    def clear_error(self):
        """Clear the current error message."""
        self._set_state(error_message=None)

    def _resolve_sort_col_name(self) -> str | None:
        """Resolve sort column index to column name."""
        idx = self._state.sort_col_index
        cols = self._state.table_columns
        if isinstance(idx, int) and 0 <= idx < len(cols):
            return cols[idx]
        return None

    def _build_filters(self) -> list[tuple[str, str, str]]:
        """Build filter tuples from current filter state.

        日期值保持 ``YYYY-MM-DD``（与 DATE 列的 ``CAST(date AS TEXT)`` 表示一致）；
        不再按列名剥离连字符——列类型解析与非法值校验由查询客户端按反射类型完成。
        """
        if self._state.filter_val and self._state.filter_col:
            return [(self._state.filter_col, self._state.filter_op, self._state.filter_val)]
        return []

    @staticmethod
    def _detect_numeric_cols(schema: list[dict]) -> set[str]:
        """Detect numeric columns from schema info."""
        result: set[str] = set()
        for col_info in schema:
            col_type = col_info.get("type", "")
            if _NUMERIC_TYPE_PATTERN.search(col_type):
                result.add(col_info["name"])
        return result


# ============================================================================
# Module-level pure conversion functions (L771 合规: DataFrame/dict → tuple[Row, ...])
# ============================================================================


def _df_to_table_rows(df: pd.DataFrame, columns: tuple[str, ...]) -> tuple[TableRow, ...]:
    """DataFrame → tuple[TableRow, ...] (L771 合规).

    values 与 columns 按索引对齐; DataFrame 缺列时用 None 占位.
    """
    if df is None or df.empty or not columns:
        return ()
    # PRF-09: 避免 iterrows (每行构造 Series, 慢 ~17x); 列切片 + zip 批量构造, 缺列补 None
    col_map = {col: i for i, col in enumerate(df.columns)}
    arr = df.to_numpy(dtype=object)
    cols_data = [arr[:, col_map[c]] if c in col_map else [None] * len(df) for c in columns]
    return tuple(TableRow(values=v) for v in zip(*cols_data, strict=True))


def _sql_result_to_state_fields(result: dict) -> dict[str, Any]:
    """execute_sql 返回的 dict → DataExplorerState 字段 dict (供 _set_state 使用).

    将 ``{success, data, error}`` 转换为 ``sql_success``/``sql_result_columns``/
    ``sql_result_rows``/``sql_error`` 不可变字段.
    """
    success = bool(result.get("success", False))
    data = result.get("data")
    error = result.get("error")

    if data is None or (isinstance(data, pd.DataFrame) and data.empty):
        return {
            "sql_success": success,
            "sql_result_columns": (),
            "sql_result_rows": (),
            "sql_error": error,
        }

    # data 预期为 pd.DataFrame
    columns = tuple(str(col) for col in data.columns)
    # PRF-09: 避免 iterrows; itertuples(index=False, name=None) 列序与 data.columns 严格一致 (row 已为 tuple)
    rows = tuple(SqlResultRow(values=row) for row in data.itertuples(index=False, name=None))
    return {
        "sql_success": success,
        "sql_result_columns": columns,
        "sql_result_rows": rows,
        "sql_error": error,
    }
