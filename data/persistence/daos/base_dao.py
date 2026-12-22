import asyncio
from contextlib import asynccontextmanager
import datetime
import logging
import re
import time
import typing
from decimal import Decimal

import numpy as np
import pandas as pd
import sqlalchemy as sa
from sqlalchemy import Date, DateTime
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import StatementError

from data.persistence import engine_provider
from data.persistence.models import Base
from data.persistence.write_quality import WriteQuality
from utils.df_normalize import normalize_decimal_columns
from utils.error_classifier import classify_error, log_classified
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.loop_local import get_loop_local
from utils.sanitizers import DataSanitizer
from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)


class EngineDisposedError(RuntimeError):
    """Raised when a DAO operation is attempted after the database engine has been disposed.

    This is a P0 data-safety guard: silently dropping writes or returning empty
    results on a disposed engine can cause data loss without any notification.
    Callers must catch this explicitly if they want graceful degradation.
    """


class DatabaseQueryError(RuntimeError):
    """Raised when a database query or write operation fails."""


class MaintenanceGenerationChangedError(RuntimeError):
    """超长批 UPSERT 检测到跨维护代际（D1-07）时抛出的受控中止异常。

    ``_save_upsert`` 在记录数超 ``_LONG_TX_ROW_THRESHOLD`` 时逐块独立事务；分块之间
    若发生清库重建（``clear_all_cache``）或停机（``close``），CacheManager 会递增维护
    代际并等待在途分块排空。本异常表示当前批次开始后代际已变化（或 DAO 引擎实例被
    替换），剩余分块被丢弃，避免把维护前准备的陈旧数据写入新库 / 与维护 DDL 抢写。

    已提交的分块保持（UPSERT 幂等），调用方按失败处理并整批重跑即可收敛；
    ``suppress_errors=True`` 时按写库异常语义返回 -1（结果未知），不静默返回成功行数。
    """


class MaintenanceBarrier:
    """维护代际（epoch）与在途写入排空计数（D1-07）。

    生命周期：CacheManager 进入维护窗口（``clear_all_cache`` / ``close``）时先
    ``clear`` 维护事件阻塞新写入，再调用 :meth:`bump_epoch` 递增代际，并
    ``await wait_drained()`` 等待已进入事务的长批分块写完；维护完成并 ``set``
    维护事件后，被阻塞的写入恢复，长批通过代际比较发现跨代际并中止。

    并发模型：本对象经 ``get_loop_local`` 按事件循环隔离（R11），所有计数读写都
    发生在同一事件循环线程内，且方法内部无 ``await``，因此天然原子，无需额外锁。
    多事件循环（如 web 多 session）各自持有独立实例，与 loop-local 维护事件一致。

    代际回绕：CPython ``int`` 为任意精度，不存在数值回绕；判定一律使用 ``==`` / ``!=``
    相等比较，不依赖大小有序。
    """

    __slots__ = ("_active", "_drained", "_epoch")

    def __init__(self) -> None:
        self._epoch = 0
        self._active = 0
        self._drained = asyncio.Event()  # R11_ALLOWED: 实例经 get_loop_local 按循环隔离，仅所属循环内使用
        self._drained.set()

    @property
    def epoch(self) -> int:
        """单调递增的维护代际；仅相等比较有意义。"""
        return self._epoch

    def bump_epoch(self) -> int:
        """递增维护代际（进入维护窗口时由 CacheManager 调用）。"""
        self._epoch += 1
        return self._epoch

    def begin_write(self) -> None:
        """登记一个已进入（或即将进入）单块事务的写入，阻止维护窗口提前排空。"""
        self._active += 1
        self._drained.clear()

    def end_write(self) -> None:
        """回收写入登记；必须与 :meth:`begin_write` 配对（在 finally 中调用）。"""
        if self._active > 0:
            self._active -= 1
        if self._active == 0:
            self._drained.set()

    async def wait_drained(self, timeout: float) -> bool:
        """等待在途写入排空。

        Returns:
            True 表示已排空；False 表示超过 ``timeout`` 仍有在途写入（调用方决定是
            继续维护还是中止；不在此处永久阻塞，避免维护与写入互相拖死）。
        """
        if self._active == 0:
            return True
        try:
            await asyncio.wait_for(self._drained.wait(), timeout=timeout)
        except TimeoutError:
            return False
        return True


_IN_CHUNK_SIZE = 500
_UPSERT_CHUNK_SIZE = 500
# review03-C2: 超过该行数时 _save_upsert 改为每块独立事务（UPSERT 幂等，重跑安全）
_LONG_TX_ROW_THRESHOLD = 20_000
# PRF-06: 匹配顶层 LIMIT 子句（排除子查询括号内的 LIMIT），避免重复追加语法错误
_HAS_TOP_LEVEL_LIMIT = re.compile(r"\bLIMIT\b(?![^()]*\))", re.IGNORECASE)


def _safe_db_error(exc: BaseException) -> str:
    """DB 异常安全摘要（R9 / D1-06）：类名 + SQLSTATE + 脱敏描述，剔除绑定参数段。

    所有对外的日志与异常消息都必须经本函数，禁止直接 ``str(e)`` / ``{e}``——
    SQLAlchemy 的 DBAPIError 字符串默认带完整的 ``[parameters: {...}]``。
    """
    return DataSanitizer.sanitize_db_error(exc)


def _db_error_traceback_allowed(exc: BaseException) -> bool:
    """是否允许在日志中附带原始 traceback（R9 / D1-06）。

    携带绑定参数的 DB 异常（``StatementError`` 及其子类如 ``DBAPIError``）一旦以
    ``exc_info=True`` 落盘，traceback 会原样渲染异常字符串中的参数块，故禁带；
    其余异常保留 traceback 以维持诊断价值。
    """
    return not isinstance(exc, StatementError)


def _build_df_normalized(rows, cols):
    """构造 DataFrame 并归一化 Decimal 列（DAT-10/11）。

    读取路径统一入口：``pd.DataFrame`` 构造 + ``normalize_decimal_columns``
    一次完成，供 CPU 线程池整体提交，避免两次往返。
    """
    df = pd.DataFrame(rows, columns=cols)
    return normalize_decimal_columns(df)


# D2-16: object 列中可能承载 Decimal / numpy 数值的 infer_dtype 取值。仅这些列参与非有限值判定，
# 避免对字符串/日期列做无谓转换（字符串字面量 "inf" 不是数值，不得被改写为 NULL）。
_NUMERIC_OBJECT_KINDS = frozenset({"decimal", "floating", "integer", "mixed", "mixed-integer", "mixed-integer-float"})


def _non_finite_mask(series: pd.Series) -> pd.Series:
    """返回「已存在但非有限数值」的行掩码（float / Decimal 的 ±inf，D2-16）。

    ``pd.notna`` 对 ``float('inf')`` / ``Decimal('Infinity')`` 返回 True，若原样送进
    有精度约束的 PG NUMERIC 会触发 numeric field overflow，使整批 UPSERT 回滚。
    普通 NaN / ``Decimal('NaN')`` 在 ``pd.notna`` 下即为 False（由既有 NULL 归一处理），
    不属于「已存在的非有限值」，因此不计入质量降级——避免把合法缺失误报为脏数据。
    """
    if pd.api.types.is_float_dtype(series.dtype):
        arr = series.to_numpy(dtype="float64", na_value=np.nan)
        return pd.Series(series.notna().to_numpy() & ~np.isfinite(arr), index=series.index)
    if series.dtype == object and pd.api.types.infer_dtype(series, skipna=True) in _NUMERIC_OBJECT_KINDS:
        numeric = typing.cast(pd.Series, pd.to_numeric(series, errors="coerce"))
        arr = numeric.to_numpy(dtype="float64", na_value=np.nan)
        return pd.Series(numeric.notna().to_numpy() & ~np.isfinite(arr), index=series.index)
    return pd.Series(False, index=series.index, dtype=bool)


def _normalize_records_frame(
    df_slice: pd.DataFrame,
    target_date_cols: list[str],
    target_datetime_cols: list[str],
) -> tuple[list[dict[str, typing.Any]], dict[str, dict[str, typing.Any]]]:
    """把 DataFrame 归一化为与目标表列型匹配的 records + 归一统计（PRF-03 / D2-16）。

    写入路径统一入口：供 batch upsert 的 CPU 线程池整体提交。
    单趟向量化归一：①日期 coerce → ②datetime64（各精度/时区）转为 Python 原生
    naive datetime 并去除 tz → ③整帧 ``astype(object).where(mask, None)``。
    数值列/字符串/NaT 的 NULL 归一由整帧③统一完成，不再逐列重复（删除冗余的逐列数值列归一阶段）。

    返回的统计按列登记：日期解析失败为 ``kind="date"``，数值 ±inf 为 ``kind="non_finite"``，
    由 ``_save_upsert`` 分别告警并合并计入 ``WriteQuality``（不得无声吞没）。
    """
    df_clean = df_slice.copy()

    # DAT-03: 统计日期列 coerce（无法解析被置 NULL）的告警样本，而非静默丢弃
    coerce_stats: dict[str, dict[str, typing.Any]] = {}

    for col in df_clean.columns:
        if col in target_date_cols or col in target_datetime_cols:
            converted = pd.to_datetime(df_clean[col], format="mixed", errors="coerce")
            bad_mask = converted.isna() & df_clean[col].notna()
            coerced = int(bad_mask.sum())
            if coerced > 0:
                coerce_stats[col] = {
                    "count": coerced,
                    "samples": df_clean.loc[bad_mask, col].head(3).tolist(),
                }
            df_clean[col] = converted.dt.date if col in target_date_cols else converted

    for col in df_clean.columns:
        # datetime64 列（含非 target 时间戳、各精度 ns/us/ms/s 及带时区列）转为 Python 原生 naive datetime 并去除 tz；
        # 数值/字符串/NaT 的 NULL 归一由下方整帧③统一完成（PRF-03：删除逐列数值列冗余归一）。
        if pd.api.types.is_datetime64_any_dtype(df_clean[col].dtype):
            df_clean[col] = pd.Series(
                [
                    v.replace(tzinfo=None) if v is not None and not pd.isna(v) else None
                    for v in df_clean[col].dt.to_pydatetime()
                ],
                index=df_clean.index,
                dtype=object,
            )

    # DAT-04 + PRF-03: 整帧单趟向量化归一 NA（str/numeric/NaT）→ None，替代逐单元格循环。
    # astype(object) 后再按 mask 填 None：None 在 object 列可稳定保存，
    # 不会被 str/float dtype 自动转回 NaN（`df_clean.where(notna, None)` 单独用会失败）。
    # D2-16: 数值列的 ±inf 在 notna 下仍为 True，mask 必须按「有限值」判定；否则直送 PG NUMERIC
    # 会因 numeric field overflow 使整批 UPSERT 回滚。非有限值归一为 NULL 的同时登记列级统计，
    # 由 _save_upsert 显式告警并计入 WriteQuality，不做无声降级。
    mask = df_clean.notna()
    for col in df_clean.columns:
        if col in target_date_cols or col in target_datetime_cols:
            continue
        series = typing.cast(pd.Series, df_clean[col])
        non_finite = _non_finite_mask(series)
        count = int(non_finite.sum())
        if count == 0:
            continue
        coerce_stats[col] = {
            "count": count,
            "samples": series.loc[non_finite.to_numpy()].head(3).tolist(),
            "kind": "non_finite",
        }
        mask[col] = mask[col].to_numpy() & ~non_finite.to_numpy()
    df_clean = df_clean.astype(object).where(mask, None)

    records = typing.cast(list[dict[str, typing.Any]], df_clean.to_dict(orient="records"))

    return records, coerce_stats


class BaseDao:
    _maintenance_event = None

    def _check_engine(self, context: str | None = None) -> None:
        """Check if the engine is initialized and not disposed.

        Args:
            context: 可选操作上下文（如 "read"/"write"/"upsert"），用于生成
                带操作语义的 EngineDisposedError 消息（保持与历史内联检查一致）。

        Raises:
            RuntimeError: If engine is not initialized.
            EngineDisposedError: If engine has been disposed.
        """
        if self.engine is None:
            raise RuntimeError(
                f"[{self.__class__.__name__}] Engine not initialized. Call CacheManager.init_db() first."
            )
        # review03-C11 Step2: disposed 状态查询从 CacheManager._instance 迁移到
        # engine_provider（解除 data/persistence → data/cache 反向运行时查询）。
        # DAT-02: is_disposed 基于"已释放引擎集合"判定——释放过即不可用，
        # 独立注入引擎（测试引擎）未被标记释放则不受影响。
        if engine_provider.is_disposed(self.engine):
            suffix = f", {context} rejected." if context else "."
            raise EngineDisposedError(
                f"[{self.__class__.__name__}] Engine disposed{suffix} Call CacheManager.init_db() to reinitialize."
            )

    async def _wait_maintenance_guard(self, context: str = "dao") -> None:
        """等待维护事件后重新检查引擎（DAT-01：消除 R5 守卫 TOCTOU）。

        ``await self._get_maintenance_event().wait()`` 之后引擎状态可能已变——
        维护/停机/模式切换期间 CacheManager 可能 dispose 引擎、重建引擎或清空
        DAO 引用。因此"检查到使用之间"若有 await，则必须在 await 之后再查一次
        ``_check_engine``，避免携带过期守卫结论在已释放引擎上执行操作。

        所有 DAO 执行出口（write/read/upsert/guarded_begin）统一经此方法等待
        + 复查，保证新增/复用路径自动获得守卫。
        """
        await self._get_maintenance_event().wait()
        self._check_engine(context=f"{context}:post-maintenance")

    async def _enter_write_gate(self, *, is_shared_conn: bool, context: str) -> None:
        """写入入口维护闸门：共享事务连接分支只复查引擎，**禁止**等待维护事件（D02-02）。

        共享连接（``conn is not None``）必然由外层事务持有者取得，``_guarded_begin(conn=None)``
        已等待维护事件并登记排空计数；内层再 ``await`` 维护事件会与 ``_enter_maintenance()``
        互等——维护方等外层次事务排空，外层次又卡在内层等待维护事件放行——只能靠
        ``_MAINTENANCE_DRAIN_TIMEOUT_SECONDS`` 超时解开，且超时后维护照常继续，等于互斥失效。
        """
        if is_shared_conn:
            self._check_engine(context=context)
            return
        await self._wait_maintenance_guard(context=context)

    async def _recheck_generation_after_prepare(
        self,
        *,
        table_name: str,
        barrier: MaintenanceBarrier,
        start_engine: typing.Any,
        start_epoch: int,
        is_shared_conn: bool,
    ) -> None:
        """``_prepare_records`` 线程池 await 之后、构造 SQL 之前重过维护闸门（D02-02）。

        线程池 await 是状态可变边界：期间可能发生清库重建（维护代际递增）或停机（引擎实例
        被替换），把维护前准备好的记录写进新库即「旧数据落新库」。共享连接分支只复查引擎
        （外层已等待并持屏障，重复等待会死锁，见 :meth:`_enter_write_gate`）。
        """
        if is_shared_conn:
            self._check_engine(context="upsert:post-prepare")
            return
        await self._wait_maintenance_guard(context="upsert:post-prepare")
        self._check_engine(context="upsert:post-prepare")
        if self.engine is not start_engine or barrier.epoch != start_epoch:
            raise MaintenanceGenerationChangedError(
                f"[{self.__class__.__name__}] UPSERT '{table_name}' aborted before write: maintenance window "
                f"changed DB generation (epoch {start_epoch} -> {barrier.epoch}) or engine instance; "
                f"batch discarded."
            )

    @asynccontextmanager
    async def _guarded_begin(self, conn: typing.Any = None):
        """Unified transaction/connection context manager with engine disposal guard.

        If an existing conn is provided, it yields it and does not start a new transaction.
        Otherwise, it starts an engine.begin() transaction.

        D02-02：自开事务（``conn is None``）在该事务生命周期内登记维护排空计数，使
        ``_enter_maintenance()`` 必须等本事务结束再 DROP SCHEMA / dispose 引擎；共享连接
        分支不登记（外层已登记，重复登记会让维护窗口等待到超时）。
        """
        self._check_engine()
        await self._wait_maintenance_guard(context="begin")

        if conn is not None:
            yield conn
            return

        # 登记与开事务之间不得有 await：否则维护窗口可在「等待放行」与「登记」之间插入。
        barrier = self._get_maintenance_barrier()
        barrier.begin_write()
        try:
            async with self.engine.begin() as tx_conn:
                yield tx_conn
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # P3-M5-ClassifyError-System-Gap: 用 classify_error 替代手写字符串匹配
            if classify_error(e, "db")["code"] == "interrupted":
                # R5：生命周期错误仍以 EngineDisposedError 传播；from None 断开携带
                # 绑定参数的原始异常链（R9 / D1-06），诊断要素保留在消息摘要中。
                raise EngineDisposedError(
                    f"[{self.__class__.__name__}] Engine disposed during guarded begin: {_safe_db_error(e)}"
                ) from None
            if isinstance(e, StatementError):
                raise DatabaseQueryError(
                    f"[{self.__class__.__name__}] Database error during guarded begin: {_safe_db_error(e)}"
                ) from None
            raise
        finally:
            barrier.end_write()

    @staticmethod
    async def _chunked_execute(
        db_fn,
        sql_template,
        values,
        *,
        chunk_size=_IN_CHUNK_SIZE,
        params_fn=None,
        start_idx=1,
        extra_params=None,
        conn: typing.Any = None,
        **db_kwargs,
    ) -> list[typing.Any]:
        """IN 子句分块执行的公共逻辑（ARCH-M5 / CQ-M4 代码去重）。

        处理：分块分割、占位符生成、SQL 模板调用，对每个分块调用
        ``db_fn(sql, params, **kwargs)`` 并收集返回值。

        返回类型为 ``list[Any]``（不同调用方 db_fn 返回类型各异，如 int /
        DataFrame）；若不标注，pyright 会把 ``gather(return_exceptions=True)``
        的结果推断为 ``list[Unknown | BaseException]``，污染调用方的类型检查。

        当 ``conn`` 显式传入时（共享事务连接场景），强制串行 for 循环执行分块：
        asyncpg 禁止单连接并发执行语句，并发会触发
        ``InterfaceError: another operation is in progress``
        （与 ``_save_upsert`` conn 分支同型）。

        Args:
            db_fn: async 函数 ``(sql, params, **kwargs) -> result``
            sql_template: 含 ``{placeholders}`` 标记的 SQL 字符串，或
                ``callable(placeholders, chunk_len[, start_idx]) -> sql_string``
            values: IN 子句的值列表
            chunk_size: 每块最大值数（默认 500）
            params_fn: ``callable(values_chunk) -> extra params list``，追加到值之后
            start_idx: 占位符起始索引（默认 1）
            extra_params: 前缀参数列表，前置到查询参数
            conn: 共享事务连接；非 None 时强制串行执行
            **db_kwargs: 透传给 db_fn 的额外关键字参数

        Returns:
            list：每个分块对应 db_fn 的返回值（保持顺序）。values 为空时返回 ``[]``。
        """
        if not values:
            return []

        extra_prefix = extra_params or []
        prefix_len = len(extra_prefix)
        actual_start_idx = start_idx if extra_params is None else prefix_len + 1

        import inspect

        template_takes_start_idx = False
        if callable(sql_template):
            try:
                sig = inspect.signature(sql_template)
                params_list = list(sig.parameters.values())
                pos_count = 0
                has_var_positional = False
                for p in params_list:
                    if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
                        pos_count += 1
                    elif p.kind == inspect.Parameter.VAR_POSITIONAL:
                        has_var_positional = True
                template_takes_start_idx = (pos_count >= 3) or has_var_positional
            except (ValueError, TypeError):
                template_takes_start_idx = False

        def _build_sql(chunk, chunk_start_idx):
            placeholders = ",".join([f"${chunk_start_idx + j}" for j in range(len(chunk))])
            extra_suffix = params_fn(chunk) if params_fn else []
            if callable(sql_template):
                if template_takes_start_idx:
                    sql = sql_template(placeholders, len(chunk), chunk_start_idx)
                else:
                    sql = sql_template(placeholders, len(chunk))
            else:
                sql = sql_template.format(placeholders=placeholders)
            return sql, extra_prefix + chunk + extra_suffix

        # Shared transaction connection: asyncpg forbids concurrent ops on a single
        # connection, so chunks must execute serially (mirrors _save_upsert conn branch).
        if conn is not None:
            results = []
            for i in range(0, len(values), chunk_size):
                chunk = values[i : i + chunk_size]
                sql, params = _build_sql(chunk, actual_start_idx)
                result = await db_fn(sql, params, conn=conn, **db_kwargs)
                results.append(result)
            return results

        # No shared conn: spawn chunks concurrently under a semaphore bounded by pool size.
        try:
            from utils.config_handler import ConfigHandler

            pool_size = ConfigHandler.get_db_connection_pool_size()
            max_concurrent = max(1, pool_size - 2)
        except Exception:
            max_concurrent = 8  # 默认并发数
        semaphore = asyncio.Semaphore(max_concurrent)

        async def _execute_chunk(chunk, chunk_start_idx):
            async with semaphore:
                sql, params = _build_sql(chunk, chunk_start_idx)
                return await db_fn(sql, params, **db_kwargs)

        chunk_tasks = []
        for i in range(0, len(values), chunk_size):
            chunk = values[i : i + chunk_size]
            chunk_tasks.append(_execute_chunk(chunk, actual_start_idx))

        # review03-C1: 读路径失败语义显式化（fail-fast）。
        # gather(return_exceptions=True) 使"块级异常"不再依赖隐式默认参数：
        #   1. 结果位置出现 CancelledError → 必须 raise（R2 红线，配合优雅停机）；
        #   2. 结果位置出现其他异常 → 抛 DatabaseQueryError 并丢弃部分结果，
        #      避免调用方拿到"看起来正常但缺块"的残缺数据集。
        results = await asyncio.gather(*chunk_tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, asyncio.CancelledError):
                raise r
            # R5 红线：引擎释放异常必须原样传播，不包装为 DatabaseQueryError，
            # 否则调用方"EngineDisposedError → 降级/重连"路径被类型检查绕过。
            if isinstance(r, EngineDisposedError):
                raise r
            if isinstance(r, BaseException):
                raise DatabaseQueryError(
                    f"[{BaseDao.__name__}] Chunked read failed; partial results discarded "
                    f"to avoid silent data loss: {_safe_db_error(r)}"
                ) from None
        return list(results)

    @staticmethod
    async def chunked_in_query(
        read_db_fn,
        sql_template,
        values,
        *,
        chunk_size=_IN_CHUNK_SIZE,
        params_fn=None,
        start_idx=1,
        extra_params=None,
        **read_db_kwargs,
    ):
        """
        Execute a SQL query with IN clause in chunks to avoid PostgreSQL parameter limit.

        Args:
            read_db_fn: async _read_db method (or equivalent)
            sql_template: SQL with {placeholders} marker or a callable(placeholders, chunk_len) -> sql_string
            values: list of values for the IN clause
            chunk_size: maximum items per IN clause (default 500)
            params_fn: callable(values_chunk) -> extra params list, appended after values
            start_idx: starting index for placeholders (default 1)
            extra_params: prefix parameters list to prepend to query arguments
            **read_db_kwargs: extra kwargs to pass to read_db_fn
                (review03-C1: suppress_errors 默认强制 False——块级读失败必须显式失败，
                而非被 _read_db 吞成空 DF 后过滤，否则部分块失败会静默返回残缺数据集)
        """
        # review03-C1: 读路径块失败显式化——禁止 _read_db 默认的 suppress_errors=True 吞错
        read_db_kwargs.setdefault("suppress_errors", False)
        results = await BaseDao._chunked_execute(
            read_db_fn,
            sql_template,
            values,
            chunk_size=chunk_size,
            params_fn=params_fn,
            start_idx=start_idx,
            extra_params=extra_params,
            **read_db_kwargs,
        )
        # review03-C1: 只收集 DataFrame 结果；BaseException 已被 _chunked_execute 显式排查
        all_results = [df for df in results if isinstance(df, pd.DataFrame) and not df.empty]
        if all_results:
            return pd.concat(all_results, ignore_index=True)
        return pd.DataFrame()

    @staticmethod
    async def chunked_in_write(
        write_db_fn,
        sql_template,
        values,
        *,
        chunk_size=_IN_CHUNK_SIZE,
        params_fn=None,
        start_idx=1,
        extra_params=None,
        conn: typing.Any = None,
        **write_db_kwargs,
    ) -> int:
        """
        Execute a write SQL with IN clause in chunks to avoid PostgreSQL parameter limit.

        Identical chunking logic to chunked_in_query but for write operations.

        Returns:
            各分块 ``write_db_fn`` 返回值中 ``int`` 的求和（非 ``int`` 返回值按 0 跳过）。
            当 ``write_db_fn`` 为 :meth:`_write_db`（成功时每块返回成功标志 1，
            ``suppress_errors`` 吞错时返回 -1）时，该值是成功分块数，**不是影响行数**；
            空 ``values`` 返回 0。任一分块抛出异常时整体抛出（不返回部分合计）。
            若调用方确实需要影响行数，分块函数须自行读取 ``result.rowcount`` 并显式
            区分「0 = 已执行但无行受影响 / -1 = 行数未知 / >=1 = 影响行数」；
            本方法只透传并累加各分块返回值。

        Args:
            write_db_fn: async _write_db method (or equivalent)
            sql_template: SQL with {placeholders} marker or a callable(placeholders, chunk_len) -> sql_string
            values: list of values for the IN clause
            chunk_size: maximum items per IN clause (default 500)
            params_fn: callable(values_chunk) -> extra params list, appended after values
            start_idx: starting index for placeholders (default 1)
            extra_params: prefix parameters list to prepend to query arguments
            conn: shared transaction connection; when not None, chunks run serially
            **write_db_kwargs: extra kwargs to pass to write_db_fn
        """
        results = await BaseDao._chunked_execute(
            write_db_fn,
            sql_template,
            values,
            chunk_size=chunk_size,
            params_fn=params_fn,
            start_idx=start_idx,
            extra_params=extra_params,
            conn=conn,
            **write_db_kwargs,
        )
        total = 0
        for result in results:
            if isinstance(result, int):
                total += result
        return total

    async def _batch_get_with_as_of_date(
        self,
        sql_fn: typing.Callable[[typing.Any], tuple[typing.Any, typing.Callable[[list], list] | None]],
        ts_codes: list[str],
        as_of_date: typing.Any,
        log_prefix: str,
        *,
        post_process: typing.Callable[[pd.DataFrame], pd.DataFrame] | None = None,
    ) -> pd.DataFrame:
        """批量查询模板：消除 13 个 get_*_batch 方法的双分支重复（P3-Duplicate-Batch-Get）。

        封装空入参早返、try/except 异常兜底、post_process 后处理三个共性步骤。
        sql_fn 由调用方提供闭包，按 as_of_date 是否为 None 返回对应的
        (sql_template, params_fn) 元组——双分支选择下沉到调用方闭包，
        模板只负责异常兜底与统一日志。

        异常处理策略（与原 13 方法保持一致）：
          - asyncio.CancelledError：raise（R2 红线）
          - EngineDisposedError：raise（R5 红线）
          - 其他 Exception：logger.warning + 返回空 DataFrame

        Args:
            sql_fn: ``callable(as_of_date) -> (sql_template, params_fn)``
                sql_template 为 str 或 callable(placeholders, chunk_len, start_idx) -> str；
                params_fn 为 ``callable(chunk) -> list`` 或 None。
            ts_codes: 股票代码列表，空时直接返回空 DataFrame。
            as_of_date: 截止日期，原样传给 sql_fn。
            log_prefix: 异常日志前缀（如 "Failed to get express batch"）。
            post_process: 可选后处理回调，对非空 DataFrame 调用并返回处理后的 DataFrame。

        Returns:
            pd.DataFrame，查询返回的 DataFrame；查询异常或返回 None 时返回空 DataFrame。
        """
        if not ts_codes:
            return pd.DataFrame()

        # DAT-26: as_of_date（调用方以 8 位 YYYYMMDD 串传入）在 DAO 边界显式归一化为
        # date 对象，避免 _convert_param_for_asyncpg 对所有 8 位纯数字串做隐式日期猜测。
        as_of_date = self._to_db_date(as_of_date)

        try:
            sql_template, params_fn = sql_fn(as_of_date)
            kwargs: dict[str, typing.Any] = {}
            if params_fn is not None:
                kwargs["params_fn"] = params_fn
            df = await self.chunked_in_query(
                self._read_db,
                sql_template,
                ts_codes,
                **kwargs,
            )
            if post_process is not None and df is not None and not df.empty:
                df = post_process(df)
            return df if df is not None else pd.DataFrame()
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except DatabaseQueryError as e:
            # review03-C1: 分块查询部分失败 → fail-fast 已整体放弃（不返回残缺数据）。
            # 语义升级为 error：调用方可区分"查询失败"与"无数据"（leader 通过日志审计）。
            logger.error(
                "[%s] %s | Chunked read failed, partial results discarded: %s",
                self.__class__.__name__,
                log_prefix,
                _safe_db_error(e),
            )
            return pd.DataFrame()
        except Exception as e:
            logger.warning(
                "[%s] %s: %s",
                self.__class__.__name__,
                log_prefix,
                _safe_db_error(e),
            )
            return pd.DataFrame()

    @classmethod
    def _get_maintenance_event(cls):
        import asyncio

        def _factory():
            evt = asyncio.Event()
            evt.set()
            return evt

        return get_loop_local("basedao_maint_event", _factory)

    @classmethod
    def _get_maintenance_barrier(cls) -> MaintenanceBarrier:
        """按事件循环获取维护代际/排空屏障（与 ``_get_maintenance_event`` 同域，R11）。"""
        return get_loop_local("basedao_maint_barrier", MaintenanceBarrier)

    def __init__(self, engine: typing.Any):
        self.engine = engine

    @staticmethod
    def _prepare_data_params(df: pd.DataFrame, cols: list, table_name: str | None = None):
        if df is None or df.empty:
            return None

        df = df.copy()

        # Ensure cols exist
        for col in cols:
            if col not in df.columns:
                df[col] = None

        if table_name:
            from data.persistence.models import Base
            from sqlalchemy import Date, DateTime

            table = Base.metadata.tables.get(table_name)
            if table is not None:
                target_date_cols = [c.name for c in table.columns if isinstance(c.type, Date)]
                target_datetime_cols = [c.name for c in table.columns if isinstance(c.type, DateTime)]
                for col in target_date_cols:
                    if col in df.columns:
                        try:
                            df[col] = pd.to_datetime(df[col], format="mixed", errors="coerce").dt.date
                        except (ValueError, TypeError) as e:
                            logger.debug("[BaseDao] Date conversion skipped for column '%s': %s", col, e)
                for col in target_datetime_cols:
                    if col in df.columns:
                        try:
                            df[col] = pd.to_datetime(df[col], format="mixed", errors="coerce")
                        except (ValueError, TypeError) as e:
                            logger.debug("[BaseDao] Datetime conversion skipped for column '%s': %s", col, e)

        df_clean = df[cols]

        # Helper to convert numpy types to native Python types for asyncpg
        def _to_native(val: typing.Any):
            if val is None:
                return None

            try:
                if pd.isna(val):
                    return None
            except (ValueError, TypeError):
                pass

            if isinstance(val, (np.int64, np.int32, np.int16, np.int8)):  # type: ignore[union-attr]
                return int(val)
            if isinstance(val, (np.float64, np.float32)):  # type: ignore[union-attr]
                return float(val)
            if isinstance(val, Decimal):
                return val
            if isinstance(val, (np.bool_)):
                return bool(val)
            if isinstance(val, pd.Timestamp):
                return val.to_pydatetime().replace(tzinfo=None)
            return val

        return [tuple(_to_native(v) for v in row) for row in df_clean.itertuples(index=False, name=None)]

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _write_db(
        self,
        sql: typing.Any,
        params: typing.Any = None,
        suppress_errors: bool = False,
        conn: typing.Any = None,
    ) -> int:
        """Execute a single SQL statement. For bulk operations, use _save_upsert.

        Returns:
            执行成功标志，不是影响行数：语句执行成功（含 0 行受影响）后固定返回 1，
            不读取 ``result.rowcount``。仅当 ``suppress_errors=True``、无共享事务
            连接且异常不属于引擎释放/停机类时，写库异常被吞并返回 -1（写入结果未知）；
            默认 ``suppress_errors=False``、共享连接（``conn is not None``）或引擎
            释放/停机类异常时，异常以 ``DatabaseQueryError`` / ``EngineDisposedError``
            传播，不返回值。需要影响行数的调用方应直接执行语句并读取
            ``result.rowcount``，不得把本方法的返回值当行数使用。
        """
        self._check_engine(context="write")

        # D02-02: 共享事务连接分支由外层事务持屏障，内层禁止再等待维护事件（防互等死锁）。
        is_shared_conn = conn is not None

        if params:
            params = tuple(
                self._convert_param_for_asyncpg(p) for p in params
            )  # RUF034/SIM: 参数恒为 tuple 或 list，统一转换

        await self._enter_write_gate(is_shared_conn=is_shared_conn, context="write")

        # Check if engine is disposed/closed
        try:
            if hasattr(self.engine, "sync_engine") and self.engine.sync_engine is None:
                raise EngineDisposedError(f"[{self.__class__.__name__}] Engine sync_engine is None, write rejected.")
        except EngineDisposedError:
            raise
        except Exception as e:
            logger.debug("[BaseDao] Engine sync_engine check skipped: %s", _safe_db_error(e))

        # P1-3: 共享事务连接（conn is not None）时，suppress_errors 必须忽略。
        # PostgreSQL 事务中发生错误后进入 "aborted" 状态，后续语句全部失败；
        # 若吞没异常，调用方无法感知事务损坏，可能 commit 部分写入导致数据不一致。
        # 调用方负责事务生命周期（如 _guarded_begin），异常必须传播以触发回滚。
        # 注意：else 分支使用 tx_conn 变量名，避免重新绑定 conn 导致异常分支误判。
        start_time = time.perf_counter()
        try:
            if is_shared_conn:
                await conn.exec_driver_sql(sql, params)
            else:
                # D02-02: 单语句事务同样登记排空计数——维护窗口不得在在途写事务上 DROP/重建。
                barrier = self._get_maintenance_barrier()
                barrier.begin_write()
                try:
                    async with self.engine.begin() as tx_conn:
                        await tx_conn.exec_driver_sql(sql, params)
                finally:
                    barrier.end_write()

            elapsed = (time.perf_counter() - start_time) * 1000
            if elapsed > PerfThreshold.DAO_WRITE_MS:
                logger.warning(
                    "[%s] Slow Write (%.1fms): %s...",
                    self.__class__.__name__,
                    elapsed,
                    sql[:200],
                )
            else:
                logger.debug(
                    "[%s] Write (%.1fms): %s...",
                    self.__class__.__name__,
                    elapsed,
                    sql[:200],
                )

            return 1
        except asyncio.CancelledError:
            logger.warning(
                "[%s] Write cancelled during shutdown.",
                self.__class__.__name__,
            )
            raise
        except Exception as e:
            elapsed = (time.perf_counter() - start_time) * 1000
            # P3-M5-ClassifyError-System-Gap: 用 classify_error 替代手写字符串匹配
            if classify_error(e, "db")["code"] == "interrupted":
                logger.warning(
                    "[%s] DB Closed during write (Shutdown): %s",
                    self.__class__.__name__,
                    _safe_db_error(e),
                )
                raise EngineDisposedError(
                    f"[{self.__class__.__name__}] Engine disposed during write, data not persisted: {_safe_db_error(e)}"
                ) from None

            # P1-3: 共享事务连接（is_shared_conn=True）时，suppress_errors 必须忽略。
            # PostgreSQL 事务中发生错误后进入 "aborted" 状态，后续语句全部失败；
            # 若吞没异常，调用方无法感知事务损坏，可能 commit 部分写入导致数据不一致。
            # 调用方负责事务生命周期（如 _guarded_begin），异常必须传播以触发回滚。
            if is_shared_conn:
                log_classified(
                    logger,
                    e,
                    "db",
                    "[BaseDao] Write Error on shared conn (%s: %s, %.1fms, suppress_errors ignored)\nSQL: %s...",
                    elapsed,
                    sql[:200],
                    exc_info=_db_error_traceback_allowed(e),
                )
                raise DatabaseQueryError(
                    f"[{self.__class__.__name__}] Database write failed on shared conn: {_safe_db_error(e)}"
                ) from None

            if suppress_errors:
                log_classified(
                    logger,
                    e,
                    "db",
                    "[BaseDao] Write Error (%s: %s, %.1fms, suppressed)",
                    elapsed,
                )
            else:
                log_classified(
                    logger,
                    e,
                    "db",
                    "[BaseDao] Write Error (%s: %s, %.1fms)\nSQL: %s...",
                    elapsed,
                    sql[:200],
                    exc_info=_db_error_traceback_allowed(e),
                )

            if not suppress_errors:
                raise DatabaseQueryError(
                    f"[{self.__class__.__name__}] Database write failed: {_safe_db_error(e)}"
                ) from None
            return -1

    @staticmethod
    def _quote_columns(columns: typing.Any):
        """Quote column names for safe use in SQL (handles reserved words like 'date', 'on').

        Doubles any embedded double-quote characters to prevent injection.
        All current callers pass hardcoded schema column names, but this
        defensive measure guards against future misuse.
        """
        return ",".join(['"' + c.replace('"', '""') + '"' for c in columns])

    @log_async_operation(threshold_ms=PerfThreshold.DAO_UPSERT_MS)
    async def _save_upsert(
        self,
        df: pd.DataFrame,
        table_name: str,
        columns: typing.Any,
        pk_columns: typing.Any,
        suppress_errors: bool = False,
        conn: typing.Any = None,
        conflict_columns: list[str] | None = None,
    ):
        """
        Generic helper for bulk UPSERT using PostgreSQL ON CONFLICT syntax.
        Leverages SQLAlchemy Core for robust type coercion from Pandas to asyncpg natively.

        conflict_columns: 自定义 ON CONFLICT 冲突键。默认 None 即使用 pk_columns；
        提供时以此为冲突键，且这些列在 DO UPDATE 的 set_ 中排除（与主键同权，防 EXCLUDED 改写冲突键）。

        Returns:
            实际落库行数（= 去重后行数，重复冲突键被 UPSERT 静默合并的行使之少于输入行数）。
            空表 / 表未注册 / 主键列缺失返回 0；suppress_errors=True 且写库异常时返回 -1。
            调用方（如 save_if_ok）据此与 fetched 对比做行数完整性校验，故此处不得返回提交行数。
        """
        if df is None or df.empty:
            return 0

        self._check_engine(context="upsert")

        # D02-02: 共享事务连接分支由外层事务持屏障，内层禁止再等待维护事件（防互等死锁）。
        is_shared_conn = conn is not None
        await self._enter_write_gate(is_shared_conn=is_shared_conn, context="upsert")

        # D1-07: 记录起始维护代际与引擎引用。超长批的分块事务之间的 await 是维护窗口
        # 可插入点——跨代际（清库重建 / 停机）后必须立即中止剩余分块，禁止陈旧数据写新库。
        barrier = self._get_maintenance_barrier()
        start_epoch = barrier.epoch
        start_engine = self.engine

        table = Base.metadata.tables.get(table_name)
        if table is None:
            logger.error(
                "[%s] Table %s not found in SQLAlchemy metadata.",
                self.__class__.__name__,
                table_name,
            )
            return 0

        has_updated_at = "updated_at" in table.columns

        missing_cols = [col for col in columns if col not in df.columns]
        if missing_cols:
            pk_missing = [col for col in missing_cols if col in pk_columns]
            if pk_missing:
                logger.error(
                    "[%s] Insert '%s': PK columns missing in dataframe, aborting: %s",
                    self.__class__.__name__,
                    table_name,
                    pk_missing,
                )
                return 0
            logger.warning(
                "[%s] Insert '%s': Missing columns in dataframe, filling with None: %s",
                self.__class__.__name__,
                table_name,
                missing_cols,
            )
            df = df.assign(**{col: None for col in missing_cols})

        df_slice = df[columns]

        # CRITICAL-02: 静默合并发生在 ON CONFLICT 的冲突键上，故去重计数必须以 conflict_key
        # 口径统计（conflict_columns 未提供时即 pk_columns），否则自定义冲突键场景会低估丢行数。
        conflict_key = conflict_columns if conflict_columns is not None else pk_columns

        # DAT-09: 通用防线——UPSERT 静默合并重复冲突键会导致丢行（明细表曾因此丢数据）。
        # 在此告警，仅提示不阻断：重复冲突键可能是 API 自身重复返回，也可能仍需扩大主键维度。
        # dup_lost 在任何分支都必须有值（无重复时为 0），供返回「实际落库行数」使用。
        dup_lost = 0
        duplicate_mask = df_slice.duplicated(subset=conflict_key, keep=False)
        dup_rows = int(duplicate_mask.sum())
        if dup_rows > 0:
            # CRITICAL-02: PostgreSQL 的 ON CONFLICT 视 NULL 互不相同（不合并），而 pandas
            # duplicated 视 NaN 相等；故「预计丢行数」只统计冲突键全非空的行，避免高估丢行、
            # 低报 saved 而误判 PARTIAL（NULL 冲突键的行在 PG 中各自独立落库）。
            keyed_rows = df_slice[df_slice[conflict_key].notna().all(axis=1)]
            dup_lost = int(len(keyed_rows) - keyed_rows.drop_duplicates(subset=conflict_key).shape[0])
            dup_samples = df_slice.loc[duplicate_mask, conflict_key].drop_duplicates().head(3).to_dict(orient="records")
            # NULL 主键不会静默合并：Postgres 主键 NOT NULL，将抛约束异常（显式失败），
            # 与"静默丢行"排障方向不同，需在文案中区分（review 730）。
            null_pk_rows = int(df_slice.loc[duplicate_mask, pk_columns].isna().any(axis=1).sum())
            if null_pk_rows:
                logger.warning(
                    "[%s] Insert '%s': %d/%d 行主键重复（其中 %d 行主键含 NULL，"
                    "将触发 NOT NULL 约束报错而非静默合并；其余将静默合并，预计丢 %d 行）。"
                    "样本主键：%s。若 API 按主键返回本就唯一，需扩大主键维度。",
                    self.__class__.__name__,
                    table_name,
                    dup_rows,
                    len(df_slice),
                    null_pk_rows,
                    dup_lost,
                    dup_samples,
                )
            else:
                logger.warning(
                    "[%s] Insert '%s': %d/%d 行主键重复（UPSERT 将静默合并，预计丢 %d 行）。"
                    "样本主键：%s。若 API 按主键返回本就唯一，需扩大主键维度。",
                    self.__class__.__name__,
                    table_name,
                    dup_rows,
                    len(df_slice),
                    dup_lost,
                    dup_samples,
                )

        target_date_cols = [c.name for c in table.columns if isinstance(c.type, Date)]
        target_datetime_cols = [c.name for c in table.columns if isinstance(c.type, DateTime)]

        # PRF-07/PRF-10：写库转换复用模块级 _normalize_records_frame（含 NULL 归一），
        # 此处以局部闭包携带列型集合，仅把 CPU 密集转换 offload 到线程池，避免阻塞事件循环（R16）。
        def _prepare_records(
            df_slice: pd.DataFrame,
        ) -> tuple[list[dict[str, typing.Any]], dict[str, dict[str, typing.Any]]]:
            return _normalize_records_frame(df_slice, target_date_cols, target_datetime_cols)

        records, coerce_stats = await ThreadPoolManager().run_async(TaskType.CPU, _prepare_records, df_slice)

        date_coerced = sum(s["count"] for s in coerce_stats.values() if s.get("kind", "date") == "date")
        non_finite_coerced = sum(s["count"] for s in coerce_stats.values() if s.get("kind") == "non_finite")
        total_coerced = date_coerced + non_finite_coerced
        if date_coerced > 0:
            logger.error(
                "[%s] Insert '%s': %d 行日期字段无法解析已置 NULL（%s）。"
                "上游日期格式异常，需恢复为 ISO 格式，避免静默错数据。",
                self.__class__.__name__,
                table_name,
                date_coerced,
                {k: v for k, v in coerce_stats.items() if v.get("kind", "date") == "date"},
            )
        if non_finite_coerced > 0:
            logger.error(
                "[%s] Insert '%s': %d 行数值字段为非有限值（±inf，含 Decimal Infinity）已置 NULL（%s）。"
                "该类值在 pd.notna 下为 True，直送 NUMERIC 会使整批 UPSERT 回滚；需修复上游取数/计算。",
                self.__class__.__name__,
                table_name,
                non_finite_coerced,
                {k: v for k, v in coerce_stats.items() if v.get("kind") == "non_finite"},
            )
        # DAT-01/D02-02: 线程池 await 是另一处状态可变边界——执行 SQL 前必须重过维护闸门、
        # 复查引擎并校验维护代际/引擎身份（跨代际抛 MaintenanceGenerationChangedError）。
        await self._recheck_generation_after_prepare(
            table_name=table_name,
            barrier=barrier,
            start_engine=start_engine,
            start_epoch=start_epoch,
            is_shared_conn=is_shared_conn,
        )

        stmt = pg_insert(table)
        update_exclude = set(pk_columns) | set(conflict_key)
        update_cols = [c for c in columns if c not in update_exclude and c != "created_at" and c not in missing_cols]

        if not update_cols:
            stmt = stmt.on_conflict_do_nothing(index_elements=conflict_key)
        else:
            null_protected = {c.name for c in table.columns if c.info.get("null_protected", False)}
            update_dict = {}
            for c in update_cols:
                excluded_val = getattr(stmt.excluded, c)
                if c in null_protected:
                    update_dict[c] = sa.func.coalesce(excluded_val, table.c[c])
                else:
                    update_dict[c] = excluded_val
            if has_updated_at:
                update_dict["updated_at"] = sa.func.now()
            stmt = stmt.on_conflict_do_update(
                index_elements=conflict_key,
                set_=update_dict,
            )

        # P1-3: 共享事务连接（conn is not None）时，suppress_errors 必须忽略。
        # PostgreSQL 事务中发生错误后进入 "aborted" 状态，后续语句全部失败；
        # 若吞没异常，调用方无法感知事务损坏，可能 commit 部分写入导致数据不一致。
        # 调用方负责事务生命周期（如 _guarded_begin），异常必须传播以触发回滚。
        # 注意：else 分支使用 tx_conn 变量名，避免重新绑定 conn 导致异常分支误判。
        start_time = time.perf_counter()
        try:
            total_written = 0

            if is_shared_conn:
                for i in range(0, len(records), _UPSERT_CHUNK_SIZE):
                    chunk = records[i : i + _UPSERT_CHUNK_SIZE]
                    await conn.execute(stmt, chunk)
                    total_written += len(chunk)
            else:
                if len(records) > _LONG_TX_ROW_THRESHOLD:
                    # review03-C2: 超大批量时每块独立事务（依赖 UPSERT 幂等性保证重跑安全）。
                    # 避免数十秒级长事务阻塞 vacuum/DDL、增大取消时回滚成本；
                    # 中段失败时前 N 块已提交，可在日志看到已提交行数后重跑收敛。
                    # D1-07: 分块之间是维护窗口可插入点——每块开事务前重新等待维护事件、
                    # 复查引擎并校验维护代际/引擎身份，跨代际立即中止（不抢写、不跨库写）。
                    # 排空计数登记与事务在同一 try/finally 内配对，取消/异常路径均回收。
                    for i in range(0, len(records), _UPSERT_CHUNK_SIZE):
                        chunk = records[i : i + _UPSERT_CHUNK_SIZE]
                        await self._wait_maintenance_guard(context="upsert:chunk")
                        self._check_engine(context="upsert:chunk")
                        if self.engine is not start_engine or barrier.epoch != start_epoch:
                            raise MaintenanceGenerationChangedError(
                                f"[{self.__class__.__name__}] UPSERT '{table_name}' aborted at chunk "
                                f"offset {i}/{len(records)}: maintenance window changed DB generation "
                                f"(epoch {start_epoch} -> {barrier.epoch}) or engine instance; remaining "
                                f"chunks discarded (committed {total_written} rows)."
                            )
                        barrier.begin_write()
                        try:
                            async with self.engine.begin() as tx_conn:
                                await tx_conn.execute(stmt, chunk)
                        finally:
                            barrier.end_write()
                        total_written += len(chunk)
                else:
                    # D02-02: 日常（<= _LONG_TX_ROW_THRESHOLD）UPSERT 同样登记排空计数，
                    # 否则维护窗口见 _active==0 直接 DROP SCHEMA / dispose，与本事务碰撞。
                    barrier.begin_write()
                    try:
                        async with self.engine.begin() as tx_conn:
                            for i in range(0, len(records), _UPSERT_CHUNK_SIZE):
                                chunk = records[i : i + _UPSERT_CHUNK_SIZE]
                                await tx_conn.execute(stmt, chunk)
                                total_written += len(chunk)
                    finally:
                        barrier.end_write()

            # DAT-03: 登记表级归一率（日期 coerce + 数值非有限值），供数据质量门控判定该表是否降级。
            # 仅在 SQL 执行成功后登记：record_write 为"最近一次写入"覆盖式语义，
            # 若在执行前登记，写入失败（含 suppress_errors 吞错路径）会用未落库的
            # 本次尝试覆盖上次成功统计——coerced=0 时会清除该表已有的降级信号，
            # coerced>0 时会对仍是上次干净数据的表误报降级。
            # NOTE(lazy): 共享事务连接（is_shared_conn）分支下 SQL 执行成功≠调用方
            # 事务最终 commit，极端回滚场景统计仍可能超前于落库事实. ceiling: 单次
            # 失败统计的 24h 过期窗口（WRITE_COERCE_MAX_AGE_SEC）自愈. upgrade: 出现
            # 依赖该统计做强一致裁决的消费方时，改为事务 commit 后登记.
            WriteQuality().record_write(table_name, rows=len(df), coerced_rows=total_coerced)

            elapsed = (time.perf_counter() - start_time) * 1000
            if elapsed > PerfThreshold.DAO_UPSERT_MS:
                logger.warning(
                    "[%s] Slow UPSERT (%.1fms, %s rows): %s",
                    self.__class__.__name__,
                    elapsed,
                    total_written,
                    table_name,
                )
            else:
                logger.debug(
                    "[%s] UPSERT (%.1fms, %s rows): %s",
                    self.__class__.__name__,
                    elapsed,
                    total_written,
                    table_name,
                )

            # CRITICAL-02: 返回「实际落库行数」= 去重后行数，而非提交行数。提交行数在存在
            # 重复冲突键时包含被 UPSERT 静默合并掉的行，会与上游 fetched 相等而使行数完整性
            # 校验恒不触发（save_if_ok 的 saved 直接取本返回值）。total_written 仅用于日志。
            persisted_rows = len(df_slice) - dup_lost
            return persisted_rows
        except asyncio.CancelledError:
            logger.warning(
                "[%s] UPSERT cancelled during shutdown: %s",
                self.__class__.__name__,
                table_name,
            )
            # CancelledError is a control flow signal, MUST strictly propagate it
            raise
        except EngineDisposedError:
            # R5: 引擎释放异常必须传播，不得被 suppress_errors 吞成 -1（结果未知会被
            # 调用方误当作可容忍失败），也不得伪装成 DatabaseQueryError 绕过重连/降级路径。
            raise
        except MaintenanceGenerationChangedError:
            # D1-07: 维护代际变更属受控中止信号（非 DB 错误），必须保留类型上抛，
            # 不得被 D1-06 的 DB 错误脱敏包装改写为 DatabaseQueryError；其消息仅含
            # 表名、分块偏移与代际，不含绑定参数（R9）。
            raise
        except Exception as e:
            elapsed = (time.perf_counter() - start_time) * 1000
            # P3-M5-ClassifyError-System-Gap: 用 classify_error 替代手写字符串匹配
            if classify_error(e, "db")["code"] == "interrupted":
                logger.warning(
                    "[%s] DB Closed during upsert (Shutdown): %s",
                    self.__class__.__name__,
                    _safe_db_error(e),
                )
                raise EngineDisposedError(
                    f"[{self.__class__.__name__}] Engine disposed during upsert, data not persisted: {_safe_db_error(e)}"
                ) from None

            # P1-3: 共享事务连接（is_shared_conn=True）时，suppress_errors 必须忽略。
            # PostgreSQL 事务中发生错误后进入 "aborted" 状态，后续语句全部失败；
            # 若吞没异常，调用方无法感知事务损坏，可能 commit 部分写入导致数据不一致。
            # 调用方负责事务生命周期（如 _guarded_begin），异常必须传播以触发回滚。
            if is_shared_conn:
                log_classified(
                    logger,
                    e,
                    "db",
                    "[BaseDao] UPSERT Error on shared conn (%s: %s, %.1fms, suppress_errors ignored) on %s",
                    elapsed,
                    table_name,
                    exc_info=_db_error_traceback_allowed(e),
                )
                raise DatabaseQueryError(
                    f"[{self.__class__.__name__}] Database write failed on shared conn: {_safe_db_error(e)}"
                ) from None

            if suppress_errors:
                log_classified(
                    logger,
                    e,
                    "db",
                    "[BaseDao] UPSERT Error (%s: %s, %.1fms, suppressed) on %s",
                    elapsed,
                    table_name,
                )
            else:
                log_classified(
                    logger,
                    e,
                    "db",
                    "[BaseDao] UPSERT Error (%s: %s, %.1fms) on %s",
                    elapsed,
                    table_name,
                    exc_info=_db_error_traceback_allowed(e),
                )
            if not suppress_errors:
                raise DatabaseQueryError(
                    f"[{self.__class__.__name__}] Database write failed: {_safe_db_error(e)}"
                ) from None
            return -1

    @staticmethod
    def _to_db_date(val) -> typing.Any:
        """DAT-26: 将日期形参显式规范化为 datetime.date，供 _read_db 绑定。

        调用方（实盘 data_processor、回测 data_provider、sync 流程等）以 8 位
        YYYYMMDD / 10 位 ISO 字符串或 date/datetime 对象传递日期参数。策略方在值
        同时被当作字符串 key（context、groupby 键）时无法全局改格式，只能在 DAO
        边界显式转成 date 对象，避免 _convert_param_for_asyncpg 对所有 8 位纯数字
        串做隐式日期猜测（DAT-26）。解析失败或非日期输入原样透传，交由 DB 报错。

        date/datetime 对象原样透传；ISO / 8 位串须经本方法在 DAO 边界显式归一
        （D03-F03 起通用绑定层 `_convert_param_for_asyncpg` 不再按外观识别日期）。
        """
        if val is None:
            return None
        if isinstance(val, datetime.datetime):
            return val.date()
        if isinstance(val, datetime.date):
            return val
        if isinstance(val, str):
            try:
                clean_val = val.strip()
                if len(clean_val) == 8 and clean_val.isdigit():
                    return datetime.date(int(clean_val[:4]), int(clean_val[4:6]), int(clean_val[6:8]))
                if (len(clean_val) == 10 and clean_val[4] in "-/" and clean_val[7] in "-/") or "T" in clean_val:
                    import pandas as pd

                    return pd.to_datetime(clean_val).date()
            except (ValueError, TypeError):
                logger.debug("[BaseDao] _to_db_date skipped for '%s'", val)
                return val
        return val

    @staticmethod
    def _convert_param_for_asyncpg(val: typing.Any):
        """绑定前参数转换入口：原样透传，不按字符串外观猜测类型（D03-F03）。

        SQL 列型只有调用方（并了解具体语句）才知道，通用绑定层无法也不应依据
        「看起来像日期」把合法文本（如新闻正文 "2026-04-29"）改写成 ``date``：
        那会把 TEXT 参数的类型契约破坏，且 ``date`` 与原文并不等价。

        契约：
        - 字符串一律原样透传；
        - ``date`` / ``datetime`` 等原生对象原样透传；
        - 已知 Date 列入口须在 DAO 边界用 ``_to_db_date`` 显式归一
          （8 位 YYYYMMDD / ISO / 斜杠形态 → ``datetime.date``）；
        - 已知 DateTime 列入口由调用方传入 ``datetime``（UTC-naive 经
          ``to_utc_for_db`` 的既有规范），本层不做截断（保留时分秒）。
        """
        return val

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _read_db(
        self, sql: typing.Any, params: typing.Any = None, *, suppress_errors: bool = True, max_rows: int | None = None
    ) -> pd.DataFrame:
        """Generic Read returning DataFrame (Offloaded CSV conversion)

        Args:
            sql: SQL query string
            params: Query parameters
            suppress_errors: If True (default), return empty DataFrame on error.
                Use suppress_errors=False for critical paths where "query failed"
                must not be confused with "no data".
            max_rows: Safety valve - if set, raises ValueError when result
                      exceeds this row count to prevent accidental full-table loads.
                      PRF-06: the constraint is pushed down to a top-level SQL LIMIT
                      (max_rows+1), so the DB short-circuits before full materialization.
        """
        if max_rows is not None and (not isinstance(max_rows, int) or max_rows < 0):
            raise ValueError(f"[{self.__class__.__name__}] max_rows must be a non-negative integer, got {max_rows!r}")

        self._check_engine(context="read")

        if params is not None and isinstance(params, list):
            params = tuple(params)

        if params:
            params = tuple(self._convert_param_for_asyncpg(p) for p in params)

        await self._wait_maintenance_guard(context="read")

        start_time = time.perf_counter()

        # PRF-06: max_rows 下推至 SQL 层 LIMIT——在 DB 侧截断至 max_rows+1 行，越界即拒绝，
        # 避免先 fetchall 物化全表后才检查（安全阀在内存峰值过后才生效）。LIMIT 数值为受控 int，无注入面。
        # 若原 SQL 顶层已含 LIMIT，则不重复追加以避免语法错误；追加时换行隔离单行注释。
        effective_sql = sql
        if max_rows is not None and not _HAS_TOP_LEVEL_LIMIT.search(sql):
            effective_sql = sql.rstrip().rstrip(";").rstrip() + f"\nLIMIT {max_rows + 1}"

        try:
            async with self.engine.connect() as conn:
                # Execute raw SQL directly via driver to support native $1, $2 placeholders
                result = await conn.exec_driver_sql(effective_sql, params or ())
                # Fetch all rows
                rows = result.fetchall()
                cols = list(result.keys())
        except asyncio.CancelledError:
            logger.warning(
                "[%s] Read cancelled during shutdown.",
                self.__class__.__name__,
            )
            raise
        except Exception as e:
            elapsed = (time.perf_counter() - start_time) * 1000

            # P3-M5-ClassifyError-System-Gap: 用 classify_error 替代手写字符串匹配
            # Suppress connection-related errors during shutdown
            if classify_error(e, "db")["code"] == "interrupted":
                logger.warning(
                    "[%s] DB Closed during read (Shutdown): %s",
                    self.__class__.__name__,
                    _safe_db_error(e),
                )
                raise EngineDisposedError(
                    f"[{self.__class__.__name__}] Engine disposed during read: {_safe_db_error(e)}"
                ) from None

            log_classified(
                logger,
                e,
                "db",
                "[BaseDao] Read Error (%s: %s, %.1fms)",
                elapsed,
            )
            if not suppress_errors:
                raise DatabaseQueryError(
                    f"[{self.__class__.__name__}] Database read failed: {_safe_db_error(e)}"
                ) from None
            return pd.DataFrame()

        if max_rows is not None and len(rows) > max_rows:
            raise ValueError(
                f"[{self.__class__.__name__}] Query returned {len(rows)} rows, "
                f"exceeding max_rows limit of {max_rows}. "
                "Add WHERE filters or increase max_rows."
            )

        # Offload DF creation + Decimal 归一化（DAT-10/11）
        df = await ThreadPoolManager().run_async(
            TaskType.CPU,
            _build_df_normalized,
            rows,
            cols,
        )

        elapsed = (time.perf_counter() - start_time) * 1000
        if elapsed > PerfThreshold.DAO_READ_MS:
            logger.warning(
                "[%s] Slow Read (%.1fms, %s rows): %s...",
                self.__class__.__name__,
                elapsed,
                len(df),
                sql[:200],
            )
        else:
            logger.debug(
                "[%s] Read (%.1fms, %s rows): %s...",
                self.__class__.__name__,
                elapsed,
                len(df),
                sql[:200],
            )

        return df

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _read_db_select(
        self,
        stmt: sa.Select | sa.CompoundSelect,
        *,
        suppress_errors: bool = True,
        max_rows: int | None = None,
    ) -> pd.DataFrame:
        """Execute a SQLAlchemy Core select statement and return DataFrame.

        This is the preferred way to build dynamic queries — it uses
        SQLAlchemy's identifier quoting and parameter binding, eliminating
        SQL injection risk from f-string interpolation.

        Args:
            suppress_errors: 失败时是否吞错返回空 DataFrame（默认吞）。
            max_rows: 安全阀（review03-C4）——结果行数超限时抛 ValueError，
                防止无 WHERE/LIMIT 的查询意外物化全表。检查位于 except 之外，
                不受 suppress_errors=True 影响。
        """
        if max_rows is not None and (not isinstance(max_rows, int) or max_rows < 0):
            raise ValueError(f"[{self.__class__.__name__}] max_rows must be a non-negative integer, got {max_rows!r}")

        self._check_engine(context="read")

        await self._wait_maintenance_guard(context="read")

        # PRF-06: max_rows 下推至 limit()——DB 侧截断至 max_rows+1 行，避免全量物化后才检查。
        # 仅当原语句无 limit 或原 limit 超过安全阀时才下推截断，保留更严格的业务 limit
        if max_rows is not None and hasattr(stmt, "limit"):
            existing_limit = getattr(stmt, "_limit", None)
            if existing_limit is None or (isinstance(existing_limit, int) and existing_limit > max_rows):
                stmt = stmt.limit(max_rows + 1)

        start_time = time.perf_counter()
        df: pd.DataFrame = pd.DataFrame()
        try:
            async with self.engine.connect() as conn:
                result = await conn.execute(stmt)
                rows = result.fetchall()
                cols = list(result.keys())

                # Offload DF creation + Decimal 归一化（DAT-10/11）
                df = await ThreadPoolManager().run_async(
                    TaskType.CPU,
                    _build_df_normalized,
                    rows,
                    cols,
                )

                elapsed = (time.perf_counter() - start_time) * 1000
                if elapsed > PerfThreshold.DAO_READ_MS:
                    logger.warning(
                        "[%s] Slow Read (%.1fms, %s rows): %s...",
                        self.__class__.__name__,
                        elapsed,
                        len(df),
                        str(stmt)[:200],
                    )
                else:
                    logger.debug(
                        "[%s] Read (%.1fms, %s rows): %s...",
                        self.__class__.__name__,
                        elapsed,
                        len(df),
                        str(stmt)[:200],
                    )
        except asyncio.CancelledError:
            logger.warning(
                "[%s] Read cancelled during shutdown.",
                self.__class__.__name__,
            )
            raise
        except Exception as e:
            elapsed = (time.perf_counter() - start_time) * 1000

            # P3-M5-ClassifyError-System-Gap: 用 classify_error 替代手写字符串匹配
            if classify_error(e, "db")["code"] == "interrupted":
                logger.warning(
                    "[%s] DB Closed during read (Shutdown): %s",
                    self.__class__.__name__,
                    _safe_db_error(e),
                )
                raise EngineDisposedError(
                    f"[{self.__class__.__name__}] Engine disposed during read: {_safe_db_error(e)}"
                ) from None

            log_classified(
                logger,
                e,
                "db",
                "[BaseDao] Read Error (%s: %s, %.1fms)",
                elapsed,
            )
            if not suppress_errors:
                raise DatabaseQueryError(
                    f"[{self.__class__.__name__}] Database read failed: {_safe_db_error(e)}"
                ) from None
            return pd.DataFrame()

        # review03-C4: max_rows 检查位于 except 之外——超限是编程/查询错误，
        # 不应被 suppress_errors=True 吞成"静默空结果"。
        if max_rows is not None and len(df) > max_rows:
            raise ValueError(
                f"[{self.__class__.__name__}] Query exceeded max_rows={max_rows} "
                f"(returned {len(df)} rows); refusing unbounded full-table materialization."
            )
        return df
