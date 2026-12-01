"""ScreenerViewModel 历史模式与快照切换 mixin（C3-5 拆分）。

从 ``screener_view_model.py`` 按职责拆出：REALTIME/HISTORY 模式切换与 ``_realtime_snapshot``
保存/恢复（``switch_to_history``/``switch_to_realtime``）、历史树加载（``load_history_tree``/
``_build_history_tree_rows``/``_format_history_date``）、历史记录加载（``load_history_data``）、
历史查看状态（``set_history_viewing_status``）。

本 mixin 无独立状态，依赖宿主 VM 的共享成员（``_state``/``_full_results``/``_realtime_snapshot``/
``_stream_buffers``/``_discarded_buffer``/``_set_state`` 等）；跨 mixin 方法（如
``_update_pagination``）在组合实例上解析。``_state`` 以类级注解声明以满足类型检查。
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import math
from collections.abc import Callable
from dataclasses import replace
from functools import cached_property

import pandas as pd

from data.cache.cache_manager import CacheManager
from data.domain_services.review_stats_service import (
    compute_ai_attribution_stats,
    compute_strategy_review_stats,
)
from data.persistence.review_manager import deserialize_exec_warnings
from ui.viewmodels import Message
from ui.viewmodels.screener_types import (
    HistoryTreeRow,
    HistoryTreeState,
    RealtimeSnapshot,
    ScreenerState,
    StrategyRunRow,
)
from utils.loop_local import get_loop_local

logger = logging.getLogger(__name__)

# UX-05: 复盘聚合统计 DAO 产出所需的列（缺列时安全降级为空, 不 raise）。
# t1_n/t5_n/alpha_n 为 RV-10 每股有效样本数列（DAO SQL COUNT(*_pct) 恒产出，
# 见 screener_dao.get_strategy_review_stats），compute_* 消费，缺列即无法证明
# 覆盖率，按「已知不可信不伪装」降级为空（R21 变体）。
_REVIEW_STATS_REQUIRED_COLUMNS = frozenset(
    {
        "trade_date",
        "strategy_name",
        "benchmark_code",
        "daily_cnt",
        "t1_mean",
        "t1_n",
        "t5_mean",
        "t5_n",
        "alpha_mean",
        "alpha_n",
        "win_cnt",
        "loss_cnt",
    }
)

# BIZ-04 第二层: AI 归因 DAO 产出所需列 = 复盘统计列 + has_ai 分组列（同上安全降级）。
_AI_ATTRIBUTION_REQUIRED_COLUMNS = _REVIEW_STATS_REQUIRED_COLUMNS | frozenset({"has_ai"})


def _is_missing_scalar(value: object) -> bool:
    """标量缺失判定（``None`` 或 NaN）——用于区分「有 run_id」与「缺失」。"""
    return value is None or (isinstance(value, float) and math.isnan(value))


def _history_run_source(run_id: object, trade_date: object, strategy_name: object) -> tuple:
    """行级「运行来源」标识（UIR-F09-003），作为跨运行去重的分组键。

    - 优先真实 ``run_id``（``("run", run_id)``）；
    - 旧记录缺 run_id 时退回 ``(trade_date, strategy_name)`` 哨兵组（``("ds", .., ..)``）——
      不伪造精确运行来源；
    - 二者皆缺 → 单一 ``("unknown",)`` 组。

    来源标识使「不同源警告保留 run 标识」而「同 run 重复行不刷屏」（组内去重）。
    """
    if not _is_missing_scalar(run_id):
        return ("run", str(run_id))
    if not _is_missing_scalar(trade_date) or not _is_missing_scalar(strategy_name):
        td = "" if _is_missing_scalar(trade_date) else str(trade_date)
        sn = "" if _is_missing_scalar(strategy_name) else str(strategy_name)
        return ("ds", td, sn)
    return ("unknown",)


def _canonical_params_key(params: dict) -> str:
    """Message params 的规范化去重键（键序无关；非可 JSON 序列化值退化为 str）。"""
    try:
        return json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return repr(sorted(params.items(), key=lambda kv: str(kv[0])))


def _ai_buffer_row_key(row: dict) -> tuple[str, str]:
    """D3-11: 流式缓冲行的幂等去重键（批次 run_id + ts_code，缺失回落 name）。"""
    run_id = row.get("run_id")
    code = row.get("ts_code") or row.get("name")
    return (str(run_id) if run_id else "", str(code) if code else f"__row__{id(row)}")


def _merge_ai_buffers(*buffers: list[dict]) -> list[dict]:
    """D3-11: 合并多份流式缓冲并按 ``(run_id, ts_code)`` 幂等去重（后到行覆盖）。

    保持首次出现顺序；同一股票重复上报只保留最新一行，避免切回实时后重复追加。
    """
    merged: dict[tuple[str, str], dict] = {}
    for buf in buffers:
        for row in buf:
            merged[_ai_buffer_row_key(row)] = row
    return list(merged.values())


class HistoryModeMixin:
    """历史模式与快照切换职责（C3-5）。组合进 ``ScreenerViewModel``。"""

    _state: ScreenerState
    _full_results: pd.DataFrame | None
    _realtime_snapshot: RealtimeSnapshot | None
    _ai_buffer: list[dict]
    _stream_buffers: dict[str, dict]
    _discarded_buffer: list[dict]
    _set_state: Callable[..., None]
    _update_pagination: Callable[..., None]
    cancel_retry: Callable[[], None]
    # UIR-F09-002: 历史请求代次（仅由 load_history_data 发起时递增，仅用于判定「是否有更新的
    # 历史请求在途」即数据归属）/ 数据集修订号（模式切换或 _full_results 被整体替换时递增，
    # 用于判定历史响应 / 排序写回的数据集身份是否过期）/ 销毁标志（宿主 VM 共享）。
    _history_request_seq: int
    _dataset_revision: int
    _disposed: bool
    # VMS-F03: loading 操作所有权 token（与 _history_request_seq 职责分离；宿主 VM 共享）。
    _begin_loading_operation: Callable[[], object]
    _release_loading_operation: Callable[[object | None], dict[str, bool]]
    _reset_loading_if_owner: Callable[[object | None], None]
    # D3-11: 切回实时后调度一次按需 flush（AIStreamMixin 提供；无运行 loop 时 no-op）。
    _schedule_ai_flush: Callable[[], None]

    @cached_property
    def _cache(self) -> CacheManager:
        """缓存注册单例引用（M12-022），避免每次调用重复进入 CacheManager.__new__。

        单例为进程级资源、生命周期由 singleton registry 管理（VM dispose 不释放），
        故每实例仅惰性获取一次即可（惰性而非 ``__init__`` 构造，保持既有测试 patch 时点语义）。
        """
        return CacheManager()

    def switch_to_history(self):
        """Switch to HISTORY mode, snapshot current realtime state."""
        if self._state.mode == "HISTORY":
            return
        # UX-2.3: 切换到历史模式前若有正在进行的单股重试，取消并重置占位卡
        # 避免后台重试结束后无处回调、切回实时态时卡片永久停留在 is_analyzing
        self.cancel_retry()
        # UIR-F09-002: 推进数据集修订号 —— 使在途历史响应 / 排序写回判定为过期（数据集身份
        # 已变更，迟到响应不得写回 HISTORY 表）。注意：不推进 _history_request_seq，该序号
        # 仅标识「在途历史请求」，模式切换无更新请求，故迟到响应不应误判为「被新请求取代」。
        self._dataset_revision += 1
        # Snapshot realtime state
        self._realtime_snapshot = RealtimeSnapshot(
            full_results=self._full_results,
            page_no=self._state.page_no,
            sort_column=self._state.sort_column,
            sort_ascending=self._state.sort_ascending,
            ai_buffer=self._ai_buffer[:],
            stream_cards=self._state.stream_cards,
            stream_buffers=dict(self._stream_buffers),
            empty_message=self._state.empty_message,
            warnings=self._state.warnings,
        )
        # Clear for history data
        self._full_results = None
        self._ai_buffer = []
        self._stream_buffers.clear()
        # C2b H1: 经唯一 owner 单帧原子产出「HISTORY + 空表 + 分页归零」,
        # 避免「mode 未切换 + 空表」或「HISTORY + 旧 REALTIME 切片」陈旧中间帧 (M-1/H-1)。
        # UX-03: HISTORY 无实时筛选上下文, 显式清空态原因/业务警告,
        # 防止实时「无匹配/收窄」残留污染 HISTORY 空态与警告横幅 (快照中已有保存值)。
        self._update_pagination(
            page_no=1,
            mode="HISTORY",
            sort_column=None,
            sort_ascending=True,
            stream_cards=(),
            history_tree=HistoryTreeState(),
            empty_message=None,
            warnings=(),
        )
        logger.info("[ScreenerVM] Switched to HISTORY mode")

    def switch_to_realtime(self):
        """Switch back to REALTIME mode, restore snapshot."""
        if self._state.mode == "REALTIME":
            return
        # UIR-F09-002: 推进数据集修订号 —— 使在途历史响应 / 排序写回判定为过期，返回实时后
        # 历史迟到响应不得覆盖 switch_to_realtime 刚恢复的实时快照。同 switch_to_history，
        # 不推进 _history_request_seq（避免迟到响应误判为「被新请求取代」而不复位 loading）。
        self._dataset_revision += 1
        # Restore snapshot
        snap = self._realtime_snapshot
        if snap is not None:
            self._full_results = snap.full_results
            pn = snap.page_no
            sc = snap.sort_column
            sa = snap.sort_ascending
            stream_cards = snap.stream_cards
            self._stream_buffers = snap.stream_buffers
            self._realtime_snapshot = None
            # D3-11: 合并三份缓冲而非直接覆盖 —— 快照缓冲（切 HISTORY 前）、HISTORY 期间
            # 已 flush 的 discarded、以及 HISTORY 期间新抵达但尚未 flush 的行，按
            # (run_id, ts_code) 幂等去重，避免「切回实时」丢弃在途流式结果。
            self._ai_buffer = _merge_ai_buffers(snap.ai_buffer, self._discarded_buffer, self._ai_buffer)
            if self._discarded_buffer:
                logger.debug("[ScreenerVM] Merged %s discarded items back to ai_buffer", len(self._discarded_buffer))
                self._discarded_buffer = []
            # C2b H1: 恢复快照后经唯一 owner 单帧原子产出「REALTIME + 恢复内容 + 合法页码」,
            # 避免「mode=REALTIME + HISTORY 旧切片」陈旧中间帧 (M-1/H-1);
            # UX-04: 快照页码越界时 _update_pagination 已钳制到过滤后合法范围。
            # UX-03: 恢复空态原因/业务警告, 切回实时态时还原「无匹配/收窄」上下文。
            self._update_pagination(
                page_no=pn,
                mode="REALTIME",
                sort_column=sc,
                sort_ascending=sa,
                stream_cards=stream_cards,
                empty_message=snap.empty_message,
                warnings=snap.warnings,
            )
            # D3-11: 合并出的在途行立即回写恢复后的实时表（冷却窗口内也不会滞留到下一批）。
            if self._ai_buffer:
                self._schedule_ai_flush()
        else:
            self._set_state(mode="REALTIME")
        logger.info("[ScreenerVM] Switched to REALTIME mode")

    async def load_history_tree(self, append: bool = False) -> None:
        """加载历史树数据并更新 state.history_tree (Task 3.2: 不再返回 dict).

        Args:
            append: True 追加到现有 rows (load_more 路径); False 重置 rows (切换模式/初始加载).

        并发守卫: loop-local 锁串行化 (R11, 与基座 ``_ensure_processor`` 同模式)。
        连点「加载更多」时第二个任务排队等待, 锁内**重读**最新 offset 后再取数,
        消除「两任务读同一旧 offset → 同页重复 append」竞态; CancelledError 经
        ``async with`` 释放锁后正常传播 (R2)。
        """
        lock = get_loop_local("screener_vm_history_tree_lock", asyncio.Lock)
        async with lock:
            cache = self._cache
            offset = self._state.history_tree.offset if append else 0
            df = await cache.screener_dao.get_history_tree(offset=offset)
            if df is None or df.empty:
                if not append:
                    # 重置 rows (切换到 HISTORY 模式后无数据)
                    self._set_state(
                        history_tree=replace(
                            self._state.history_tree,
                            rows=(),
                            offset=0,
                            has_more=False,
                        )
                    )
                else:
                    # append 路径下无更多数据, 仅隐藏 load_more
                    self._set_state(history_tree=replace(self._state.history_tree, has_more=False))
                return

            new_rows = self._build_history_tree_rows(df)
            if append:
                merged_rows = self._state.history_tree.rows + new_rows
            else:
                merged_rows = new_rows
            self._set_state(
                history_tree=replace(
                    self._state.history_tree,
                    rows=merged_rows,
                    offset=offset + len(df),
                    has_more=len(df) >= 30,
                )
            )

    @staticmethod
    def _build_history_tree_rows(df: pd.DataFrame) -> tuple[HistoryTreeRow, ...]:
        """从 DataFrame 构建历史树行 (不依赖 I18n, 日期格式化内聚到 VM).

        策略名 strategy_name 为 raw key, View 渲染时调 translate_strategy_name 翻译 (§3.2).
        """
        # Group by trade_date -> {date: [{run_id, strategy_name, cnt}, ...]}
        # PRF-09: 避免 iterrows (每行构造 Series, 慢 ~17x); get_history_tree 列顺序为
        # trade_date/strategy_name/cnt/run_id, 下方按列名 col_map 取列索引, 与顺序无关
        if df is None or df.empty:
            return ()

        required = ("trade_date", "strategy_name", "run_id", "cnt")
        missing = [c for c in required if c not in df.columns]
        if missing:
            raise KeyError(f"Missing required history tree columns: {missing}")

        col_map = {col: i for i, col in enumerate(df.columns)}
        i_date = col_map["trade_date"]
        i_name = col_map["strategy_name"]
        i_run = col_map["run_id"]
        i_cnt = col_map["cnt"]

        arr = df.to_numpy(dtype=object)
        tree: dict[str, list[StrategyRunRow]] = {}
        for i in range(len(df)):
            date = str(arr[i, i_date])
            tree.setdefault(date, []).append(
                StrategyRunRow(
                    strategy_name=str(arr[i, i_name]),
                    run_id=str(arr[i, i_run]),
                    cnt=int(arr[i, i_cnt]),
                )
            )
        rows: list[HistoryTreeRow] = []
        for date_str, strategies in tree.items():
            display_date, d_key = HistoryModeMixin._format_history_date(date_str)
            total_cnt = sum(s.cnt for s in strategies)
            rows.append(
                HistoryTreeRow(
                    display_date=display_date,
                    d_key=d_key,
                    total_cnt=total_cnt,
                    strategies=tuple(strategies),
                )
            )
        return tuple(rows)

    @staticmethod
    def _format_history_date(date_str) -> tuple[str, str]:
        """格式化历史树日期: 返回 (display_date, internal_key).

        纯函数不依赖 I18n, 与 View 中同名函数保持一致行为 (Task 3.2 内聚到 VM).
        """
        if isinstance(date_str, (datetime.date, datetime.datetime)):
            display = date_str.strftime("%Y-%m-%d")
            key = display
        else:
            s = str(date_str)
            display = f"{s[:4]}-{s[4:6]}-{s[6:]}" if len(s) == 8 and s.isdigit() else s
            key = s
        return display, key

    async def load_history_data(self, trade_date: str, strategy_name: str | None = None, run_id: str | None = None):  # type: ignore[untyped]
        """Load historical screening records for a specific run_id, or fall back to trade_date/strategy_name.

        Task 3.2: VM 内聚 loading 管理 (View 不再 set_progress_visible).

        UIR-F09-002: 结果所有权 / 请求代次保护 —— 目标不变量「`(mode, dataset_owner,
        request_generation)` 一致才可提交可见数据」：
        1. 方法入口（任何 await 之前）同步递增 ``_history_request_seq``（仅标识「在途历史
           请求」，用于数据归属）并捕获本次起始 mode 与 ``_dataset_revision``
           （数据集身份）；mode switch（``switch_to_history`` / ``switch_to_realtime``）推进
           ``_dataset_revision``，使在途响应的数据集身份过期；
           同时获取独立的 loading owner token（VMS-F03），由 token 而非请求代次决定
           loading 归属；
        2. DAO await 于锁外执行（慢查询不阻塞排序 / 流式 flush）；仅「校验 + 写回」临界区
           纳入 ``screener_vm_results_lock``（与 ``sort_data`` / ``_flush_ai_buffer`` 同锁，
           R11），并在锁内二次核对，消除等待锁期间的竞态；
        3. await 返回后核对「是否有更新历史请求在途」/ 数据集修订号 / disposed，任一不符即
           判定过期响应，**不改任何可见状态**（数据 / 标签 / 警告 / 分页皆不动），杜绝「A 慢
           B 快 → A 迟到覆盖 B」与「历史迟到覆盖实时表」；
        4. 标签与成功数据**同帧提交**（`_update_pagination` 一次落 label + warnings + 切片），
           保证状态标签与可见数据一致。
        CancelledError / Exception / 过期判定路径均经 loading owner token 复位：仅当本次仍持有
        token 时复位（被更新操作接管时不得清其 loading；模式切换 / 数据集替换 / 销毁场景无
        更新操作接管，需复位避免 loading 卡死）。CancelledError 照常传播 (R2)。
        """
        # 1. 代次 / 身份 / loading owner 捕获（同步段，无 await，单线程事件循环内原子）
        self._history_request_seq += 1
        request_seq = self._history_request_seq
        mode_at_start = self._state.mode
        revision_at_start = self._dataset_revision
        loading_owner = self._begin_loading_operation()
        self._set_state(loading=True)
        try:
            cache = self._cache
            # 2. DAO await 于锁外执行
            df = await cache.screener_dao.get_history_records(trade_date, strategy_name, run_id)
        except asyncio.CancelledError:
            # VMS-F03: 仅自己仍持有 loading 时复位，避免清掉更新操作的 loading (R2 传播取消)
            self._reset_loading_if_owner(loading_owner)
            raise
        except Exception:
            self._reset_loading_if_owner(loading_owner)
            raise

        # 3. 过期判定：有更新的历史请求在途 / 数据集身份已变 / VM 已销毁 → 丢弃，不改任何可见状态
        superseded = request_seq != self._history_request_seq
        dataset_changed = revision_at_start != self._dataset_revision
        if superseded or dataset_changed or self._disposed:
            # VMS-F03: 仅当 loading 仍归本次操作时复位；被更新操作接管时不得清其 loading。
            self._reset_loading_if_owner(loading_owner)
            return

        lock = get_loop_local("screener_vm_results_lock", asyncio.Lock)
        async with lock:
            # 3b. 等待锁期间可能又发起新请求 / 切换模式 / 数据被整体替换 → 二次核对，过期即静默丢弃；
            # loading 复位同样只作用于本次仍持有的 token。
            if (
                request_seq != self._history_request_seq
                or self._state.mode != mode_at_start
                or revision_at_start != self._dataset_revision
            ):
                self._reset_loading_if_owner(loading_owner)
                return
            if df is not None and not df.empty:
                self._full_results = df
            else:
                self._full_results = pd.DataFrame()
            # 数据集身份已变更：推进修订号使在途排序写回判定为过期
            self._dataset_revision += 1
            if df is not None and not df.empty and "ai_score" in df.columns:
                sort_column = "ai_score"
            else:
                sort_column = None
            # CRITICAL-02 (R21/BT-03): 从落库记录还原执行期 warnings，替代原先的
            # ``warnings=()``——后者把「已知不可信」渲染成「无警告」。列为 NULL 的
            # 存量记录走「未记录执行上下文」哨兵分支（见 _restore_exec_warnings）。
            restored_warnings = self._restore_exec_warnings(df)
            # 4. C2b H1: 数据内容变更后经唯一 owner 单帧原子产出分页元数据 + 当前页切片 +
            # 查看状态标签, 避免「loading=False + 旧表格 + 旧 total」陈旧帧 (M-1) 与
            # 「新标签 + 旧数据」不一致。UX-03: 历史记录无实时收窄上下文, 防御性清空态原因。
            self._update_pagination(
                page_no=1,
                sort_column=sort_column,
                sort_ascending=False,
                empty_message=None,
                warnings=restored_warnings,
                status_message=self._history_viewing_message(trade_date, strategy_name, run_id),
                status_color="info",
                status_action_key=None,
                **self._release_loading_operation(loading_owner),
            )

    @staticmethod
    def _restore_exec_warnings(records_df: pd.DataFrame | None) -> tuple[Message, ...]:
        """从历史记录还原执行期 warnings（CRITICAL-02，R21/BT-03；UIR-F09-003 多运行聚合）。

        - 记录含 ``exec_warnings`` 列且存在非 NULL 值：还原为 Message 元组
          （空数组 → 该来源「已记录且无警告」，与 NULL「未记录」语义不同）；
        - **扫描全部行并按运行来源聚合**：来源优先真实 ``run_id``，旧记录退回
          ``(trade_date, strategy_name)`` 哨兵组（见 ``_history_run_source``）。任一被展示
          来源有已知 warning 或未知上下文，结果即不为空——不得因首行为 ``[]`` 提前终止
          而丢弃后续运行的警告（旧实现遇首个可反序列化值即 ``return``，会整体清空横幅）。
        - 去重：同来源内以规范化 ``key + params`` 去重（同 run 重复行不刷屏）；不同来源不去重
          （保留 run 标识）。
        - 任一来源上下文缺失（NULL / 非法 JSON / 非数组）→ 追加「未记录执行上下文」哨兵
          （已知不可信不得伪装成无警告）；同来源既有已记录又有缺失值时按保守并集处理并记诊断。
        - 数组本身合法但成员损坏（D16-009：非 dict / 缺 key / params 缺失或非 dict）→ 保留可
          还原的已知警告，并追加「执行警告记录损坏/不完整」哨兵一次；非空但全坏的数组不得洗成
          「已记录且无警告」。
        - 无记录（空 df）：返回空元组（无结果可展示，避免产生误导性横幅）。
        """
        if records_df is None or records_df.empty:
            return ()
        if "exec_warnings" not in records_df.columns:
            # 列缺失（存量记录，或历史路径未落该列）：全部行均无执行上下文。
            return (Message("screener_history_exec_context_unrecorded"),)

        warning_values = records_df["exec_warnings"].tolist()
        row_count = len(warning_values)
        run_ids = records_df["run_id"].tolist() if "run_id" in records_df.columns else [None] * row_count
        trade_dates = records_df["trade_date"].tolist() if "trade_date" in records_df.columns else [None] * row_count
        strategy_names = (
            records_df["strategy_name"].tolist() if "strategy_name" in records_df.columns else [None] * row_count
        )

        ordered: list[Message] = []
        seen: set[tuple] = set()
        recorded_sources: set[tuple] = set()
        unrecorded_sources: set[tuple] = set()
        corrupted_sources: set[tuple] = set()
        for idx, raw in enumerate(warning_values):
            source = _history_run_source(run_ids[idx], trade_dates[idx], strategy_names[idx])
            parsed = deserialize_exec_warnings(raw)
            if parsed is None:
                # NULL / 非法 JSON / 非数组：该来源上下文未知，不得丢弃为「干净」。
                unrecorded_sources.add(source)
                continue
            recorded_sources.add(source)
            if parsed.corrupted:
                # D16-009：数组合法但成员不可还原（含非空全坏），必须保留「损坏」提示。
                corrupted_sources.add(source)
            for msg in parsed.messages:
                dedup_key = (source, msg.key, _canonical_params_key(msg.params))
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                ordered.append(msg)

        inconsistent = recorded_sources & unrecorded_sources
        if inconsistent:
            # 同来源既记录又缺失：保守并集（保留已知警告 + 保留未记录哨兵）；仅记来源数量，
            # 不打印 run_id（避免无谓标识外泄，R9）。
            logger.warning(
                "[ScreenerVM] 存在 %d 个运行来源的 exec_warnings 记录/缺失不一致，按保守并集处理",
                len(inconsistent),
            )
        if corrupted_sources:
            logger.warning(
                "[ScreenerVM] 存在 %d 个运行来源的 exec_warnings 成员损坏，已标记为不完整",
                len(corrupted_sources),
            )
            ordered.append(Message("screener_history_exec_context_corrupted"))
        if unrecorded_sources:
            ordered.append(Message("screener_history_exec_context_unrecorded"))
        return tuple(ordered)

    async def load_strategy_stats(self) -> None:
        """加载复盘聚合统计到 state.strategy_stats (UX-05, T3).

        拉取 DAO 日级聚合后交给纯函数 ``compute_strategy_review_stats`` 换算为按
        (strategy_name, benchmark_code) 分组的统计行。空结果或缺列安全降级为空元组,
        不 raise。VM 仅持有 raw 统计（含 SampleGrade 枚举），不感知 locale；
        View 渲染时映射 i18n key (§3.2)。
        """
        cache = self._cache
        df = await cache.screener_dao.get_strategy_review_stats()
        if df is None or df.empty or not _REVIEW_STATS_REQUIRED_COLUMNS.issubset(df.columns):
            self._set_state(strategy_stats=())
            return
        self._set_state(strategy_stats=compute_strategy_review_stats(df))

    async def load_ai_attribution(self) -> None:
        """加载 AI 结论快照回放归因统计到 state.ai_attribution (BIZ-04 第二层).

        拉取 DAO 日级聚合后交给纯函数 ``compute_ai_attribution_stats`` 换算为按
        (strategy_name, benchmark_code, has_ai) 分组的归因行。空结果或缺列安全降级为
        空元组, 不 raise。VM 仅持有 raw 统计（含 SampleGrade 枚举），不感知 locale；
        View 渲染时映射 i18n key (§3.2)。
        """
        cache = self._cache
        df = await cache.screener_dao.get_ai_attribution_stats()
        if df is None or df.empty or not _AI_ATTRIBUTION_REQUIRED_COLUMNS.issubset(df.columns):
            self._set_state(ai_attribution=())
            return
        self._set_state(ai_attribution=compute_ai_attribution_stats(df))

    @staticmethod
    def _history_viewing_message(
        date_str: str,
        strategy_name: str | None = None,
        run_id: str | None = None,
    ) -> Message:
        """构造「历史查看」状态 Message (UIR-F09-002: 供 set_history_viewing_status 与
        load_history_data 同帧提交复用, 保证标签与成功数据一致).

        接收 raw ``strategy_name`` (i18n key) 和 ``run_id``; VM 不感知 locale (§3.2),
        View 渲染时通过 ``_render_status_message`` 翻译 ``label_key`` 后缀 params。
        """
        if run_id:
            params: dict = {"date": date_str, "label": f"#{run_id[:8]}"}
        elif strategy_name:
            params = {"date": date_str, "label_key": strategy_name}
        else:
            params = {"date": date_str, "label_key": "screener_all_strategies"}
        return Message("screener_history_viewing", params)

    def set_history_viewing_status(
        self,
        date_str: str,
        strategy_name: str | None = None,
        run_id: str | None = None,
    ) -> None:
        """设置历史查看状态到 state (R.2.6.3: 业务状态迁入 VM).

        接收 raw ``strategy_name`` (i18n key) 和 ``run_id``, 构造 Message 存入 state.
        VM 不感知 locale (§3.2), View 渲染时通过 ``_render_status_message`` 翻译
        ``label_key`` 后缀 params 为当前 locale 字符串.

        注：本方法仅设置「立即/乐观」标签；``load_history_data`` 成功提交时会以同一
        Message 与可见数据**同帧**再落一次 (UIR-F09-002)，过期响应不改标签。

        Args:
            date_str: 已格式化的日期字符串 (如 "2024-12-27")
            strategy_name: raw 策略名 i18n key (如 "strategy_oversold_name"), None 表示无策略
            run_id: 运行 ID, 优先于 strategy_name 显示 (locale-independent, 直接存入 label)
        """
        self._set_state(
            status_message=self._history_viewing_message(date_str, strategy_name, run_id),
            status_color="info",
            status_action_key=None,
        )
