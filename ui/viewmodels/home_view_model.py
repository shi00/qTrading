import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

import pandas as pd

from data.data_processor import DataProcessor
from data.domain_services.market_data_service import MarketDataService
from services.news_subscription_service import NewsSubscriptionService
from ui.viewmodels import Message
from ui.viewmodels.observable_mixin import ObservableViewModelMixin
from utils.loop_local import get_loop_local
from utils.sanitizers import DataSanitizer
from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NewsRow:
    """新闻行数据 frozen dataclass (L771 合规: 行数据用 frozen dataclass).

    替代 dual-track 的 DataFrame 持有模式, 直接放入 state.
    """

    content: str = ""
    tags: str = ""
    source: str = ""
    publish_time: str = ""
    is_ai_tagged: bool = False
    # 入库 market_news.sentiment 原值（如 "Positive"/"Neutral"/"Negative"）；
    # 缺失/不可解析时为 None，由 View 渲染为中性样式（R21：不靠本地关键词猜测填充）。
    sentiment: str | None = None
    # UIR-F04-004: 稳定身份 market_news.id。实时推送项尚未回读 DB 时为 None，
    # 此时以 (publish_time, content) 复合键参与幂等合并（不同时间同正文是合法新闻）。
    news_id: int | None = None


@dataclass(frozen=True)
class NewsWindowGap:
    """D07-01: 一段「已越过但从未拉取」的快讯缺口区间（R21 可信度元数据）。

    区间语义：发布时间早于 ``oldest_covered`` 且晚于 ``missing_before`` 的消息
    从未被拉取，水位已越过它们——下游必须视为「已知缺失」而非「无事件」。
    任一端缺失时为 ``None``（不臆造边界，R21）。
    """

    missing_before: str | None = None
    oldest_covered: str | None = None


@dataclass(frozen=True)
class NewsWindowCoverage:
    """D5-02/D07-01: 实时快讯窗口覆盖状态快照（R21 可信度元数据）。

    ``truncated``:
      - ``None`` = 未知（新闻服务尚未完成首轮校验或已停止）——禁止渲染为
        「完整覆盖」（R21：未知不伪装正常）；
      - ``False`` = 最近一次轮询已与旧水位衔接（已确认连续）；
      - ``True`` = 当前存在未能补拉的截断缺口。
    ``unrecoverable_gaps`` 与 ``truncated`` 独立：缺口被判定不可恢复、水位越过
    之后 ``truncated`` 会回到 ``False``，但这些区间消息永久缺失，必须继续可见
    （BT-03：已知不可信信号不得在呈现边界丢失）。
    """

    truncated: bool | None = None
    oldest_covered: str | None = None
    missing_before: str | None = None
    unrecoverable_gaps: tuple[NewsWindowGap, ...] = ()


@dataclass(frozen=True)
class MarketIndexRow:
    """大盘指数行数据 (SH/SZ/CYB)."""

    name: str = ""
    value: str = "--"
    change: str = "--"
    color: str = ""
    # UIR-F03-002: 该行数据所属交易日 (as_of)。None = 无数据或日期未知 (R21: 不伪称)。
    as_of: str | None = None


@dataclass(frozen=True)
class HsgtRow:
    """北向资金行数据（D5-09: 原始值与语义枚举，语言无关）。

    VM 不感知 locale：金额换算与流向文案由 View 按当前 I18n locale 渲染。
    """

    # 北向净额，单位百万元（data.constants.HSGT_NORTH_MONEY_UNIT）。
    north_money: float | None = None
    # 语义流向："inflow" / "outflow" / "flat"；缺失为 None（R21: 不伪装流向）。
    flow: str | None = None
    # UIR-F03-002: 该行数据所属交易日 (as_of)。None = 无数据或日期未知 (R21: 不伪称)。
    as_of: str | None = None


# 未知涨跌幅哨兵：缺失 / None / 空串归一到该值，禁止伪装成 "0.00%"（R21）。
UNKNOWN_PCT_CHANGE = "--"


@dataclass(frozen=True)
class HotConceptRow:
    """热门概念行数据."""

    name: str = "--"
    change: str = UNKNOWN_PCT_CHANGE
    color: str = ""


@dataclass(frozen=True)
class HomeState:
    """HomeViewModel 的不可变状态快照 (L770/L771 合规).

    所有业务数据直接放入 state, 用 tuple[Row, ...] 替代 DataFrame/dict.
    View = f(state), 无 dual-track.
    """

    news_page: int = 0
    has_more_news: bool = False
    is_loading_more: bool = False
    # 业务数据 (tuple[Row, ...], 符合 L771)
    news_rows: tuple[NewsRow, ...] = ()
    # D5-02/D07-01: 快讯窗口覆盖状态（R21 可信度元数据）。默认 truncated=None
    # 表示「未知」，View 必须呈现为未知而非完整覆盖。
    news_window_coverage: NewsWindowCoverage = field(default_factory=NewsWindowCoverage)
    # 有效股票代码集合 (6 位 symbol, 源自 stock_basic), 供新闻「查看个股」链接
    # 校验 (UX-09 MINOR-03); 为空表示尚未加载或加载失败, 此时不生成任何链接。
    valid_stock_codes: frozenset[str] = frozenset()
    # 完整股票身份集合 (``CODE.EXCHANGE``, 源自同一 stock_basic 映射), 供新闻带
    # 交易所前缀的「查看个股」链接校验 (D18-005/M27-08); 为空表示尚未加载或加载
    # 失败, 此时带前缀候选不生成链接 (R21: 宁少链接不伪造)。
    valid_stock_ts_codes: frozenset[str] = frozenset()
    market_indices: tuple[MarketIndexRow, ...] = ()
    market_hsgt: HsgtRow = field(default_factory=HsgtRow)
    market_hot_concepts: tuple[HotConceptRow, ...] = ()
    market_date: str = "--"
    market_stale: bool = False
    # UIR-F03-002: 逐分量 as_of 交易日。None = 该分量无有效数据或日期未知
    # (旧缓存无该键同样归 None —— 不默认复制页头日期为已证实日期, R21)。
    market_indices_date: str | None = None
    market_hsgt_date: str | None = None
    # UIR-F03-002: 页头 i18n key (VM 派生, View 按 locale 渲染)。
    # 混合日期 → "market_data_mixed_dates"; stale 单一日期 → "market_data_cached_at";
    # 新数据 → "home_data_date"。
    market_header_key: str = "home_data_date"
    # P1-3 批次 2: 三态字段 (EmptyState/ErrorState/加载态)
    is_loading: bool = False
    has_market_data: bool = False
    has_news_data: bool = False
    load_error: Message | None = None


class HomeViewModel(ObservableViewModelMixin[HomeState]):
    """
    ViewModel for HomeView.
    Handles data fetching, state management, and service subscriptions.
    Follows "Supervising Controller" pattern.

    L771 合规: state 字段全部用 tuple[Row, ...] / frozen dataclass,
    VM 内部不持有 DataFrame/dict 作为业务状态 (移除 dual-track).
    """

    PAGE_SIZE = 20  # 常量,不放入 state

    def __init__(self):
        # 懒构造 DataProcessor：DataProcessor.__init__ 同步初始化 TushareClient
        # （为 40+ API 创建 rate_limiter，耗时 34s+），若在 __init__ 同步构造会阻塞
        # Flet 主线程（R16）。改为 _ensure_processor() 首次真正使用时经 IO 线程池异步
        # 构造。E2E 下 home_view._init_and_load 顶部早返（home_view.py L165-167）在
        # init_data 之前，不会触发懒构造；原 E2E_TESTING 特判已删除（懒构造天然兼容）。
        self.processor: DataProcessor | None = None
        # D17-001: init_data 成功标记。失败后允许重试重新初始化; 成功后刷新/重激活
        # 不重复 init_db + stock_basic 同步 (无谓外部网络调用)。
        self._data_ready = False

        # Internal state (frozen snapshot)
        self._state = HomeState()

        # 有效股票代码集合缓存 (UX-09 MINOR-03): None=未加载; 加载成功后缓存
        # (stock_basic 每日同步, 变更频率低), 避免每次刷新重复读库。
        # D18-005: 同一映射的完整 ts_code 集合与 symbol 集合同源缓存/同时写回,
        # 避免新闻带交易所前缀的合法引用因缺少宿主身份集合而无法生成链接。
        self._valid_stock_codes: frozenset[str] | None = None
        self._valid_stock_ts_codes: frozenset[str] | None = None

        # Concurrency Control (UIR-F04-003)
        # 两个独立代次: 新闻写回 (refresh/pagination) 与全量加载所有权
        # (is_loading/load_error)。后台 INITIAL 刷新会推进新闻代次但不持有
        # loading, 若共用一个代次会让进行中的 _load_data 收尾失效 (loading 卡 True)。
        self._load_generation = 0  # 新闻写回代次
        self._view_load_generation = 0  # 全量加载 (is_loading/load_error) 所有权代次
        # UIR-F04-004: 向后 keyset 游标 (publish_time, id)，由已成功写入的最旧 DB 行推进；
        # 失败/取消/代次失效均不推进，跨刷新由 refresh_news 重置。
        self._news_cursor: tuple[datetime, int] | None = None
        # VMD-F02: 标记当前 load_error 是否由新闻取数失败发布。新闻读取成功后只清除
        # 本标记拥有的错误，避免误清市场数据等其他加载错误（共享 load_error 通道）。
        self._news_error_published = False

        # Mixin 字段初始化（跨线程修复）
        self._init_mixin_fields()

    async def _ensure_processor(self) -> DataProcessor:
        """懒构造 DataProcessor（IO 线程池 offload），避免阻塞 UI 主线程 (R16)。

        双检 + loop-local 锁防并发双检竞态 (R11)：refresh_news 与 load_next_page 等
        异步方法可能交错触发构造。key 带 VM 前缀避免跨实例共享同一锁。
        """
        if self.processor is None:
            lock = get_loop_local("home_vm_processor_lock", asyncio.Lock)
            async with lock:
                if self.processor is None:
                    self.processor = await ThreadPoolManager().run_async(TaskType.IO, DataProcessor)
        return self.processor

    async def _ensure_valid_stock_codes(self) -> frozenset[str]:
        """加载有效股票代码集合 (6 位 symbol), 供新闻「查看个股」链接校验 (UX-09 MINOR-03).

        数据源复用 ``stock_dao.get_ts_code_map()`` (源自 ``stock_basic`` 落库的
        symbol→ts_code 映射)。惰性加载 + 实例级缓存 (stock_basic 每日同步, 集合变更
        频率低); async 原生 DB 访问, 不阻塞 UI 主线程 (R16)。

        D18-005: 同一次映射同时产出 ``valid_stock_codes`` (symbol) 与
        ``valid_stock_ts_codes`` (``CODE.EXCHANGE`` 完整身份), 两者在同一次
        ``_set_state`` 原子写回。带交易所前缀的新闻引用必须靠完整身份集合校验,
        否则合法的 ``SZ000001`` 无链接、``SH000001`` 指数又不得回落裸 symbol。

        DB 读取失败时不缓存失败结果 (下次刷新重试), 并返回空集合——链接降级为不展示,
        宁可少展示也不生成未经校验的错误链接 (R21 精神: 不伪造业务合法值)。
        """
        if self._valid_stock_codes is not None:
            return self._valid_stock_codes
        # NOTE(lazy): 代码集合按 VM 实例生命周期缓存, 不在 stock_basic 同步后主动失效.
        # ceiling: 应用运行期间新上市/退市股票可能带来链接缺失或多余 (代码集合未刷新).
        # upgrade: 当 stock_basic 同步具备完成事件/失效通知, 或用户报告链接缺失时, 改为监听同步完成刷新缓存.
        try:
            processor = await self._ensure_processor()
            code_map = await processor.cache.stock_dao.get_ts_code_map()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("[HomeVM] Error loading valid stock codes: %s", DataSanitizer.sanitize_error(e))
            logger.debug("[HomeVM] Error loading valid stock codes traceback", exc_info=True)
            return frozenset()
        self._valid_stock_codes = frozenset(code_map.keys()) if code_map else frozenset()
        # 同一映射的 values 即权威 ts_code; frozenset 天然去重, 不猜测/拼装交易所。
        self._valid_stock_ts_codes = frozenset(code_map.values()) if code_map else frozenset()
        self._set_state(
            valid_stock_codes=self._valid_stock_codes,
            valid_stock_ts_codes=self._valid_stock_ts_codes,
        )
        return self._valid_stock_codes

    def resolve_stock_ts_code(self, code: str) -> str | None:
        """把快讯「查看个股」候选解析为权威 ts_code（D5-06）。

        候选可能已是完整 ``CODE.EXCHANGE`` 或裸 6 位 symbol。身份集合源自
        ``stock_basic``（与新闻链接校验同源），只有**唯一命中**才返回权威
        ts_code；未加载/未命中/多义一律返回 ``None``，由调用方提示「未匹配标的」，
        绝不按代码段猜测交易所后缀（R21：不伪造身份）。

        Args:
            code: 新闻链接携带的代码（完整 ts_code 或裸 6 位 symbol）。

        Returns:
            规范大写的权威 ts_code；无法唯一确定时为 ``None``。
        """
        candidate = (code or "").strip().upper()
        if not candidate:
            return None
        valid = self._valid_stock_ts_codes
        if not valid:
            return None
        if "." in candidate:
            return candidate if candidate in valid else None
        if len(candidate) != 6 or not candidate.isdigit():
            return None
        matches = [ts_code for ts_code in valid if ts_code.startswith(f"{candidate}.")]
        if len(matches) != 1:
            return None
        return matches[0]

    def _invoke_single_subscriber(self, cb: Callable[[HomeState], None], snap: HomeState) -> None:
        """覆盖 per-cb 调用策略：HomeVM-specific try/except + warning logging。

        不再 override 终态骨架 _notify()（避免跨线程修复被绕过，架构 P0-1 修复）。
        """
        try:
            cb(snap)
        except Exception as e:
            logger.warning(
                "[HomeVM] Subscriber error: %s",
                DataSanitizer.sanitize_error(e),
                exc_info=True,
            )

    def init(self) -> None:
        """Initialize subscriptions (无回调参数,View 通过 subscribe 订阅 state)。

        D07-01: 注册新闻监听后立即主动拉取一次窗口覆盖状态——覆盖事件仅在状态
        翻转时下发（见 ``NewsSubscriptionService._update_news_window_coverage``），
        注册前发生的事件不会补发；不主动拉取会让 UI 把「未收到事件」误呈现为
        「完整覆盖」（R21）。``get_news_window_status`` 为纯内存读取，无 IO。
        """
        news_service = NewsSubscriptionService()
        news_service.add_listener(self._on_news_service_update)
        self._apply_news_window_status(news_service.get_news_window_status())
        MarketDataService().add_listener(self._on_market_service_update)

    def _apply_news_window_status(self, status: object) -> None:
        """把 ``get_news_window_status()`` 快照写入 state（仅真正变化时通知）。"""
        coverage = _news_window_coverage_from_status(status)
        if coverage != self._state.news_window_coverage:
            self._set_state(news_window_coverage=coverage)

    def stop(self) -> None:
        """Stop subscriptions (视图失活时经 use_effect cleanup 调用, 与 init() 配对).

        仅移除 News/MarketData service listener (保留 state/subscribers, 便于切回
        active 时经 init() 重新注册恢复)。幂等: News/MarketData 的 remove_listener
        均基于 set.remove + try/except KeyError, 重复调用安全 (无需额外订阅状态字段)。

        不替代 dispose(): dispose() 为组件真正卸载时调用, 额外清订阅者; stop() 仅退订
        service listener。HomeView 常驻 app_layout 的 ft.Stack 永不卸载, 失活时必须
        经本方法退订, 否则被新闻/行情 push 反复重渲染 (详见 Plans.md 根因)。

        UIR-F04-003: 失活后旧刷新的新闻结果永久无效, 故推进新闻代次; 不推进
        loading 所有权代次——在途 _load_data 仍需正常收尾 is_loading, 避免失活
        期间残留 loading=True (重激活时 _init_and_load 会重新 begin_load)。
        """
        self._load_generation += 1
        try:
            NewsSubscriptionService().remove_listener(self._on_news_service_update)
            MarketDataService().remove_listener(self._on_market_service_update)
        except Exception as e:
            logger.warning(
                "[HomeVM] Stop error: %s",
                DataSanitizer.sanitize_error(e),
                exc_info=True,
            )

    def dispose(self) -> None:
        """覆盖 dispose: 移除 service listener, 再清订阅者.

        UIR-F04-003: 推进两个代次, 使 dispose 后在途请求的新闻写回与
        loading/error 收尾全部失效 (notifier 已 disposed 时 _set_state 亦为 no-op)。
        """
        self._load_generation += 1
        self._view_load_generation += 1
        try:
            NewsSubscriptionService().remove_listener(self._on_news_service_update)
            MarketDataService().remove_listener(self._on_market_service_update)
        except Exception as e:
            logger.warning(
                "[HomeVM] Dispose error: %s",
                DataSanitizer.sanitize_error(e),
                exc_info=True,
            )
        super().dispose()

    @staticmethod
    def register_news_alert_listener(callback: Callable[[str], Awaitable[None]]) -> None:
        """注册新闻告警监听 (View 通过 VM 命令转发, 不直调 NewsSubscriptionService).

        参照 ``init`` 范例 (CLAUDE.md §3.2 MVVM): View 持有需要 page 访问的 toast 回调,
        通过本命令转发注册到 NewsSubscriptionService 的 alert listener 集合。

        P2-2: 改为 staticmethod 避免调用方临时实例化 HomeViewModel (startup_views.py
        启动期无业务状态需求, 仅需转发到 NewsSubscriptionService 单例)。
        callback 必须为 async, 服务端在事件循环线程 await 执行 UI 变更 (R16 跨线程修复)。
        """
        NewsSubscriptionService().add_listener(callback, is_alert=True)

    @staticmethod
    def unregister_news_alert_listener(callback: Callable[[str], Awaitable[None]]) -> None:
        """退订新闻告警监听 (与 register_news_alert_listener 配对)。"""
        NewsSubscriptionService().remove_listener(callback, is_alert=True)

    # --- Service Event Handlers ---

    async def _on_news_service_update(self, update_type=None, data=None):
        """NewsSubscriptionService listener (async, 在事件循环线程执行).

        NewsSubscriptionService._notify_listeners 支持 async listener
        (inspect.iscoroutinefunction 检测), 在事件循环线程 await 调用,
        可以直接调 await refresh_news() 处理 INITIAL 类型.

        竞态安全: tuple 不可变, _set_state 创建新 HomeState 实例.
        load_next_page 在 await 后重新读取 self._state.news_rows,
        获取最新快照, 不会丢失 NEW_ITEM 追加.

        UIR-F04-004: NEW_ITEM 按稳定身份幂等前插 (id 优先, 推送项无 id 时用
        (publish_time, content) 复合键), 重复推送不产生重复行.
        N07: 已入库推送项携带准确 DB id 时回填到同身份行, 使研究入口无需手刷即启用.
        """
        from services.news_subscription_service import NewsUpdateType

        if update_type == NewsUpdateType.NEW_ITEM and data:
            new_rows = tuple(_news_item_to_row(item) for item in data)
            if new_rows:
                current_rows = self._state.news_rows
                fresh_rows = _merge_news_rows(current_rows, new_rows)
                # N07: 推送项携带准确 DB id 时回填到既有同身份行（重复推送/分页命中的
                # 无 id 卡），使研究入口无需手刷即可用；同文异时按复合键各归各行。
                backfilled_rows = _backfill_news_ids(current_rows, new_rows)
                if fresh_rows:
                    # tuple 拼接 (同步, O(n), n 是当前新闻数量)
                    self._set_state(news_rows=fresh_rows + backfilled_rows)
                elif backfilled_rows != current_rows:
                    self._set_state(news_rows=backfilled_rows)
        elif update_type == NewsUpdateType.TAG_UPDATE and data:
            content = str(data.get("content", "") or "")
            tags = str(data.get("tags", "") or "")
            if content:
                publish_time = str(data.get("publish_time", "") or "")
                # UIR-F04-002：本次事件携带的规范化情绪；None = 本次分析无有效情绪
                # （DB 旧成功组保留），不得用它清空当前行（R21 缺失不伪装）。
                incoming_sentiment = _coerce_sentiment(data.get("sentiment"))
                if publish_time:
                    # 稳定身份 = (content, publish_time)，仅更新目标新闻行并重算衍生标记。
                    updated = tuple(
                        replace(
                            row,
                            tags=tags,
                            is_ai_tagged=_detect_ai_tagged(tags, row.source),
                            sentiment=incoming_sentiment if incoming_sentiment is not None else row.sentiment,
                        )
                        if row.content == content and row.publish_time == publish_time
                        else row
                        for row in self._state.news_rows
                    )
                else:
                    # 兼容旧「仅 content+tags」事件（无身份）：仅更新 tags 与衍生标记，
                    # 不猜测情绪（无法区分同正文不同时间的旧协议限制）。
                    updated = tuple(
                        replace(row, tags=tags, is_ai_tagged=_detect_ai_tagged(tags, row.source))
                        if row.content == content
                        else row
                        for row in self._state.news_rows
                    )
                if updated != self._state.news_rows:
                    self._set_state(news_rows=updated)
        elif update_type == NewsUpdateType.WINDOW_COVERAGE:
            # 事件 data 即 get_news_window_status() 快照（见服务端 D5-02）。
            # 缺失/脏值一律归「未知」而非「完整覆盖」（R21）。
            self._apply_news_window_status(data)
        elif update_type == NewsUpdateType.INITIAL:
            # INITIAL: 全量刷新 (async, 在事件循环线程执行)
            await self.refresh_news()

    def _on_market_service_update(self):
        """MarketDataService listener (sync, 在 IO 线程池执行).

        MarketDataService._notify_listeners 总是通过
        ThreadPoolManager().run_async(TaskType.IO, listener) 提交,
        不支持 async listener. 保持 sync 签名.

        竞态安全: get_cached_data 返回引用, _set_state 创建新 HomeState.
        与 load_market_data 并发时 last-write-wins (相同数据, 无不一致).
        """
        data = MarketDataService().get_cached_data()
        if data:
            self._set_state(**_market_data_to_state_fields(data), has_market_data=True)

    # --- Data Actions ---

    async def init_data(self):
        """Initialize data processor (幂等: 成功一次后跳过重复初始化).

        D17-001: 首页刷新/重试走统一入口 ``_init_and_load`` 时会再次调用本命令,
        成功后的重复调用不得重复执行 init_db / stock_basic 同步 (外部网络副作用)。
        失败时不置位, 允许重试; ``CancelledError`` 原样传播 (R2)。
        """
        if self._data_ready:
            return
        processor = await self._ensure_processor()
        await processor.init_data()
        self._data_ready = True

    async def load_market_data(self):
        """
        Fetch latest market data with retry logic.
        Updates state directly (无 dual-track).
        Returns: dict or None (保留返回值兼容测试, 但 View 不依赖返回值)
        """
        data = None
        for _ in range(5):
            data = MarketDataService().get_cached_data()
            if data:
                break
            try:
                await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                raise

        if data:
            self._set_state(**_market_data_to_state_fields(data), has_market_data=True)

        return data

    async def get_cached_market_data(self):
        """Get data immediately from service cache, update state."""
        data = MarketDataService().get_cached_data()
        if data:
            self._set_state(**_market_data_to_state_fields(data), has_market_data=True)
        return data

    def begin_load(self) -> tuple[int, int]:
        """开始一次全量加载, 在命令入口分配代次 (UIR-F04-003)。

        代次必须在「用户点击/挂载触发」时分配, 而不是在 ``refresh_news`` 的
        await 之后——否则 ``load_market_data`` 耗时差异会让后发起的请求拿到
        更旧代次, 导致旧数据覆盖新数据 (DAO 返回顺序 ≠ 用户意图顺序)。

        Returns:
            (view_generation, news_generation): View 在 finally 中把
            view_generation 传给 :meth:`end_load` 收尾 loading/error;
            news_generation 透传给 :meth:`refresh_news`, 由新闻写回校验。
        """
        self._view_load_generation += 1
        self._load_generation += 1
        # 新加载取代在途分页: 旧分页代次失效, 其 finally 不再清 is_loading_more
        self._news_error_published = False
        self._set_state(is_loading=True, load_error=None, is_loading_more=False)
        return self._view_load_generation, self._load_generation

    def end_load(self, view_generation: int, error: Message | None = None) -> None:
        """结束全量加载: 仅当前有效加载可写回 is_loading/load_error (UIR-F04-003)。

        旧请求 (被新加载/clear_state/dispose 推进代次) 的收尾为 no-op,
        既不清除新请求的 loading, 也不写入过期的错误。
        """
        if view_generation != self._view_load_generation:
            return
        self._set_state(is_loading=False, load_error=error)

    async def refresh_news(self, generation: int | None = None):
        """
        Full refresh of news (Page 0).
        Updates state.news_rows directly (无 dual-track).
        Returns: (DataFrame, has_more) — 保留返回值兼容测试

        Args:
            generation: ``begin_load`` 分配的新闻代次。为 None 时 (后台 INITIAL
                刷新/独立调用) 在入口自增并分配。所有 await 之后与写回之前
                校验代次, 晚到的旧结果直接丢弃 (UIR-F04-003)。
        """
        if generation is None:
            self._load_generation += 1  # Invalidate pending loads
            generation = self._load_generation
            # 旧分页代次已失效且不会再清 loading, 由本次刷新重置 (防卡死)
            self._set_state(is_loading_more=False)
        elif generation != self._load_generation:
            return None, False

        # UX-09 MINOR-03: 加载有效代码集合, 供新闻「查看个股」链接校验 (失败降级为空, 不阻断刷新)
        await self._ensure_valid_stock_codes()
        if generation != self._load_generation:
            return None, False
        try:
            batch = await self._fetch_news_batch(0)
        except asyncio.CancelledError:
            raise  # R2: 取消必须传播, 不得当作失败或空页处理
        except Exception:
            # VMD-F02: 取数失败不写回任何新闻状态, 旧行/游标/has_more 全部保留;
            # 仅当前代次发布可见、可重试的错误 Message（旧代次失败不得写过期错误）。
            if generation != self._load_generation:
                return None, False
            self._publish_news_load_error()
            return None, self._state.has_more_news
        if generation != self._load_generation:
            return None, False

        has_more = self._state.has_more_news
        if batch is None:
            # VMD-F02: 未知结果不得伪装成「无新闻」, 保留旧窗口并发布可见错误。
            self._publish_news_load_error()
            return None, has_more
        if batch.empty:
            # VMD-F02: 只有成功且合法空页 (确实无新闻) 才清空行/游标/分页资格。
            self._news_cursor = None
            self._clear_news_load_error()
            self._set_state(news_rows=(), news_page=0, has_more_news=False, has_news_data=False)
            has_more = False
        else:
            new_rows = _df_to_news_rows(batch)
            has_more = len(batch) >= self.PAGE_SIZE
            # UIR-F04-004: 跨刷新重置游标到新首页最旧行, 旧游标不得沿用
            self._news_cursor = _news_cursor_from_batch(batch)
            self._clear_news_load_error()
            self._set_state(
                news_rows=new_rows,
                news_page=0,
                has_more_news=has_more,
                has_news_data=True,
            )

        return batch, has_more

    async def load_next_page(self):
        """
        Load next page of news.
        Updates state.news_rows directly (无 dual-track).

        竞态安全: await 后重新读取 self._state.news_rows 获取最新快照,
        包含 await 期间 _on_news_service_update 可能追加的 NEW_ITEM.

        UIR-F04-004: 使用 (publish_time, id) 向后 keyset 游标而非 OFFSET，
        新头部插入不会使窗口位移；合并按稳定身份幂等去重。游标仅在成功写回
        后推进，失败/取消/代次失效均保持原游标，重试不跳项。

        Returns: (new_batch_df, has_more) or (None, 当前 has_more_news)。
        取数失败 (batch 为 None) 时保持 has_more_news 原值 (与 refresh_news 的
        None 语义一致): 单次 DB 抖动不永久关闭分页, 用户可重试加载更多。
        """
        if self._state.is_loading_more or not self._state.has_more_news:
            return None, self._state.has_more_news

        self._set_state(is_loading_more=True)
        current_gen = self._load_generation
        cursor = self._news_cursor

        try:
            next_page = self._state.news_page + 1
            try:
                new_batch = await self._fetch_news_batch(next_page, cursor)
            except asyncio.CancelledError:
                raise  # R2: 取消必须传播, 不得当作失败或末页处理
            except Exception:
                # VMD-F02: 分页取数失败 -> 保留旧行/游标/has_more, 发布可见错误。
                # 旧代次失败不得写过期错误, 也不得返回新状态的分页标志。
                # _fetch_news_batch 已记录脱敏日志。
                if current_gen != self._load_generation:
                    return None, False
                self._publish_news_load_error()
                return None, self._state.has_more_news

            # Check if generation changed (e.g. Refresh clicked while loading)
            if current_gen != self._load_generation:
                logger.info("[HomeVM] Load next page aborted due to generation change")
                return None, False

            if new_batch is None:
                # VMD-F02: 未知结果不得伪装成「已到末页」, 分页资格与游标保留。
                self._publish_news_load_error()
                return None, self._state.has_more_news

            if new_batch.empty:
                # VMD-F02: 只有成功且合法空页才终止分页。
                self._clear_news_load_error()
                self._set_state(has_more_news=False)
                return pd.DataFrame(), False

            new_rows = _df_to_news_rows(new_batch)
            # 关键: await 后重新读取 self._state.news_rows (最新快照)
            # 可能被 _on_news_service_update(NEW_ITEM) 追加过
            current_rows = self._state.news_rows
            batch_cursor = _news_cursor_from_batch(new_batch)
            if batch_cursor is not None:
                # 有稳定身份 (id) 才按身份幂等合并; 推送项若也落在本页窗口内不重复展示
                fresh_rows = _merge_news_rows(current_rows, new_rows)
                # N07: DB 行携带准确 id，回填此前推送的同身份无 id 行（分页去重不丢身份）
                current_rows = _backfill_news_ids(current_rows, new_rows)
                # 成功后推进游标到本页最旧 DB 行 (与是否有重复无关, 保证窗口向后)
                self._news_cursor = batch_cursor
            else:
                # 无 id 的旧数据/测试替身无法建立不变量, 保持原追加语义
                fresh_rows = new_rows
            self._clear_news_load_error()
            self._set_state(
                news_rows=current_rows + fresh_rows,
                news_page=next_page,
                has_more_news=len(new_batch) >= self.PAGE_SIZE,
            )
            return new_batch, len(new_batch) >= self.PAGE_SIZE

        finally:
            # UIR-F04-003: 只有所属请求可清 loading; 代次已失效的旧分页不得
            # 清除后继 (新刷新/新分页) 的所有权 loading。
            if current_gen == self._load_generation:
                self._set_state(is_loading_more=False)

    async def _fetch_news_batch(self, page, cursor: tuple[datetime, int] | None = None):
        """取一页快讯。

        UIR-F04-004: 传入 ``cursor=(publish_time, id)`` 时走向后 keyset 查询
        (offset=0)；无游标 (首页/旧数据无 id 列) 时保留 OFFSET 调用兼容。

        VMD-F02: 显式 ``suppress_errors=False`` 使用 DAO 严格失败语义 —— 成功返回
        DataFrame (可能合法为空)；失败抛异常，由调用方发布可见错误并保留旧窗口。
        禁止把读取故障折成空页/None（R21）。``CancelledError`` 原样传播（R2）。
        """
        try:
            processor = await self._ensure_processor()
            if cursor is not None:
                cursor_time, cursor_id = cursor
                return await processor.cache.market_dao.get_market_news(
                    limit=self.PAGE_SIZE,
                    offset=0,
                    cursor_publish_time=cursor_time,
                    cursor_id=cursor_id,
                    suppress_errors=False,
                )
            offset = page * self.PAGE_SIZE
            return await processor.cache.market_dao.get_market_news(
                limit=self.PAGE_SIZE,
                offset=offset,
                suppress_errors=False,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("[HomeVM] Error fetching news: %s", DataSanitizer.sanitize_error(e))
            logger.debug("[HomeVM] Error fetching news traceback", exc_info=True)
            raise

    def _publish_news_load_error(self) -> None:
        """发布可见、可重试的新闻读取错误（复用首页 ErrorState 通道）。"""
        self._news_error_published = True
        self._set_state(load_error=Message("home_load_failed_title"))

    def _clear_news_load_error(self) -> None:
        """仅清除本 VM 因新闻读取失败发布的错误，不误清其他加载错误。"""
        if self._news_error_published:
            self._news_error_published = False
            self._set_state(load_error=None)

    def clear_state(self):
        """Reset state (e.g. on cache clear).

        P1-3 批次 2: 扩展重置 is_loading_more (修复 bug: 原 clear_state 不重置导致卡在 True)
        + 新增的 is_loading/has_market_data/has_news_data/load_error 字段。

        UIR-F04-003: 清空后旧刷新/分页的结果与收尾永久失效, 故先推进两个代次。
        """
        self._load_generation += 1
        self._view_load_generation += 1
        # UIR-F04-004: 游标同步清空, 避免旧分页边界残留
        self._news_cursor = None
        self._news_error_published = False
        self._set_state(
            news_rows=(),
            # D5-02: 缓存清空后覆盖状态回到「未知」，不得沿用旧快照伪称完整（R21）
            news_window_coverage=NewsWindowCoverage(),
            news_page=0,
            has_more_news=False,
            is_loading_more=False,  # P1-3: 修复 bug (原 clear_state 不重置)
            market_indices=(),
            market_hsgt=HsgtRow(),
            market_hot_concepts=(),
            market_date="--",
            market_stale=False,
            market_indices_date=None,  # UIR-F03-002: 分量日期同步重置
            market_hsgt_date=None,
            market_header_key="home_data_date",
            # P1-3 批次 2: 新增 4 字段
            is_loading=False,
            has_market_data=False,
            has_news_data=False,
            load_error=None,
        )

    def set_load_error(self, message: Message | None) -> None:
        """设置/清除加载错误状态 (P1-3 批次 2)."""
        self._set_state(load_error=message)

    def set_loading(self, is_loading: bool) -> None:
        """设置加载状态 (P1-3 批次 2)."""
        self._set_state(is_loading=is_loading)


# ============================================================
# 纯转换函数 (DataFrame/dict → tuple[Row, ...])
# 模块级, 无副作用, 可独立测试
# ============================================================


def _detect_ai_tagged(tags: str, source: str) -> bool:
    """检测新闻是否被 AI 打标 (tags 含 AI_ 前缀或 source 标识 AI 来源).

    新闻经 LLM 分析后, tags 中可能出现 'AI_' 前缀标签; source 为 'AI' 时亦视为 AI 生成.
    """
    if not tags and not source:
        return False
    # 精确匹配: 仅 bare "AI" 标签或 "AI_" 前缀标签视为 AI 打标,
    # 避免 "AIRLINE"/"AIG" 等恰好以 AI 开头的普通标签误判.
    for t in (tags or "").split(","):
        t = t.strip().upper()
        if t == "AI" or t.startswith("AI_"):
            return True
    return (source or "").upper() == "AI"


def _coerce_sentiment(value: Any) -> str | None:
    """将来源 sentiment 规整为 ``str | None``（R21：不伪装缺失）.

    DB NULL 经 DataFrame 常表现为 ``NaN``（float），实时 item 可能无该键或为空串；
    非字符串/空白一律归一为 ``None``，交由 View 渲染中性样式。
    """
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _news_item_to_row(item: Any) -> NewsRow:
    """单个 news item (dict) → NewsRow.

    复用 CacheManager.normalize_news_item 保证字段一致
    (N3-5 起 normalize 透传 sentiment；此处仍从原始 item 读取，幂等).
    """
    from data.cache.cache_manager import CacheManager

    normalized = CacheManager.normalize_news_item(item, default_source="CLS")
    tags = str(normalized.get("tags", "") or "")
    source = str(normalized.get("source", "") or "")
    return NewsRow(
        content=str(normalized.get("content", "") or ""),
        tags=tags,
        source=source,
        publish_time=str(normalized.get("publish_time", "") or ""),
        is_ai_tagged=_detect_ai_tagged(tags, source),
        sentiment=_coerce_sentiment(item.get("sentiment")),
        # N07: 服务端落库后随推送携带准确 DB id（normalize 不含该键，故从原始 item 读取）；
        # 缺失即 None —— 卡片据此禁用研究入口（R21：不伪造对象身份）。
        news_id=_coerce_news_id(item.get("id")),
    )


def _coerce_news_id(value: Any) -> int | None:
    """规整 market_news.id 为 ``int | None``（缺失/NaN/不可解析 → None）。

    稳定身份缺失不得用 0 等业务合法值顶替（R21），由调用方退化到
    (publish_time, content) 复合键。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        if pd.isna(value):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _df_to_news_rows(df: pd.DataFrame | None) -> tuple[NewsRow, ...]:
    """DataFrame → tuple[NewsRow, ...] (L771 合规)."""
    if df is None or df.empty:
        return ()
    return tuple(
        NewsRow(
            content=str(row.get("content", "") or ""),
            tags=str(row.get("tags", "") or ""),
            source=str(row.get("source", "") or ""),
            publish_time=str(row.get("publish_time", "") or ""),
            is_ai_tagged=_detect_ai_tagged(str(row.get("tags", "") or ""), str(row.get("source", "") or "")),
            sentiment=_coerce_sentiment(row.get("sentiment")),
            news_id=_coerce_news_id(row.get("id")),
        )
        for row in df.to_dict("records")
    )


def _news_text_key(row: NewsRow) -> tuple[str, str] | None:
    """无 id 行的退化身份键；正文为空时无法建立身份，返回 None（不去重）。"""
    if not row.content:
        return None
    return (row.publish_time, row.content)


def _merge_news_rows(existing: tuple[NewsRow, ...], incoming: tuple[NewsRow, ...]) -> tuple[NewsRow, ...]:
    """按稳定身份返回 ``existing`` 中不存在的新行（UIR-F04-004 幂等合并）。

    身份优先 ``market_news.id``；实时推送项尚未回读 DB (id=None) 时退化为
    ``(publish_time, content)`` 复合键——不同时间同正文是合法新闻，故禁止
    仅按 content 去重。空正文行无法建立身份，按原样保留。
    """
    seen_ids = {row.news_id for row in existing if row.news_id is not None}
    seen_text = {key for row in existing if (key := _news_text_key(row)) is not None}
    fresh: list[NewsRow] = []
    for row in incoming:
        if row.news_id is not None and row.news_id in seen_ids:
            continue
        text_key = _news_text_key(row)
        if text_key is not None and text_key in seen_text:
            continue
        fresh.append(row)
        if row.news_id is not None:
            seen_ids.add(row.news_id)
        if text_key is not None:
            seen_text.add(text_key)
    return tuple(fresh)


def _backfill_news_ids(existing: tuple[NewsRow, ...], incoming: tuple[NewsRow, ...]) -> tuple[NewsRow, ...]:
    """给既有无 id 行回填上游携带的 ``market_news.id``（N07）。

    身份仅按 ``(publish_time, content)`` 复合键匹配：同正文不同时间是两条合法
    新闻，绝不互相串用 id（禁止仅按 content 回填）。已持 id 的行不覆盖——
    数据库身份优先于后续重复推送。
    """
    ids_by_key: dict[tuple[str, str], int] = {}
    for row in incoming:
        key = _news_text_key(row)
        if key is not None and row.news_id is not None:
            ids_by_key[key] = row.news_id
    if not ids_by_key:
        return existing
    updated: list[NewsRow] = []
    for row in existing:
        key = _news_text_key(row)
        if row.news_id is None and key is not None and key in ids_by_key:
            updated.append(replace(row, news_id=ids_by_key[key]))
        else:
            updated.append(row)
    return tuple(updated)


def _news_cursor_from_batch(df: pd.DataFrame | None) -> tuple[datetime, int] | None:
    """取批次最后一行（窗口最旧边界）的 ``(publish_time, id)`` 作为向后游标。

    批次按 ``publish_time DESC, id DESC`` 排序，最后一行即当前窗口最旧行。
    无 id 列（旧数据/测试替身）或时间不可解析时返回 None，调用方回退 OFFSET。
    """
    if df is None or df.empty:
        return None
    last = df.to_dict("records")[-1]
    news_id = _coerce_news_id(last.get("id"))
    if news_id is None:
        return None
    raw_time = last.get("publish_time")
    if raw_time is None or raw_time == "":
        return None
    try:
        parsed = pd.to_datetime(raw_time)
    except (TypeError, ValueError):
        return None
    if pd.isna(parsed):
        return None
    return parsed.to_pydatetime(), news_id


def _coerce_cst_text(value: Any) -> str | None:
    """规整快讯水位/缺口边界文本；非字符串或空白归 ``None``（R21：不臆造边界）。"""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _news_window_coverage_from_status(status: object) -> NewsWindowCoverage:
    """``NewsSubscriptionService.get_news_window_status()`` 快照 → 不可变状态。

    R21：``window_truncated`` 非 ``bool``（缺键 / None / 脏值 / 非 dict 输入）一律
    归 ``None``（未知），**禁止**复用 ``False`` 冒充「已确认完整覆盖」。
    缺口条目非 dict 时保留一条「边界未知」记录——缺口存在这一事实不得因字段
    不全而丢弃（BT-03：已知不可信信号不得在呈现边界丢失）。
    """
    if not isinstance(status, dict):
        return NewsWindowCoverage()
    truncated = status.get("window_truncated")
    raw_gaps = status.get("unrecoverable_gaps")
    gaps: list[NewsWindowGap] = []
    if isinstance(raw_gaps, (list, tuple)):
        for item in raw_gaps:
            if isinstance(item, dict):
                gaps.append(
                    NewsWindowGap(
                        missing_before=_coerce_cst_text(item.get("missing_before")),
                        oldest_covered=_coerce_cst_text(item.get("oldest_covered")),
                    )
                )
            else:
                gaps.append(NewsWindowGap())
    return NewsWindowCoverage(
        truncated=truncated if isinstance(truncated, bool) else None,
        oldest_covered=_coerce_cst_text(status.get("oldest_covered")),
        missing_before=_coerce_cst_text(status.get("missing_before")),
        unrecoverable_gaps=tuple(gaps),
    )


def _coerce_as_of(value: Any) -> str | None:
    """UIR-F03-002: 规整逐分量 as_of 日期。

    服务端契约: str (交易日) 或 None (无有效数据/未知)。非 str 脏值 (旧缓存
    或异常来源) 一律归 None —— 不猜日期、不复制页头日期冒充分量归属 (R21)。
    """
    return value if isinstance(value, str) and value else None


# D5-09: 北向资金流向语义枚举（语言无关），由数据层产出。
_HSGT_FLOWS = frozenset({"inflow", "outflow", "flat"})


def _coerce_optional_float(value: Any) -> float | None:
    """规整北向净额为有限 float 或 None（R21: 缺失/NaN/Inf 不得折叠为 0）。"""
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _coerce_hsgt_flow(value: Any) -> str | None:
    """规整北向流向枚举；未知脏值归 None（由渲染层按净额符号兜底）。"""
    return value if isinstance(value, str) and value in _HSGT_FLOWS else None


def _coerce_pct_change(value: Any) -> str:
    """涨跌幅展示值规整（R21：未知用哨兵，不伪装平盘）.

    上游 news_fetcher 仅对有限数值产出已格式化文本（如 ``"3.50%"`` / ``"0.00%"``）；
    缺键 / None / 空串 / 非字符串脏值一律归 ``UNKNOWN_PCT_CHANGE``，显式
    ``"0.00%"`` 属于真实平盘，原样保留。
    """
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return UNKNOWN_PCT_CHANGE


def _market_data_to_state_fields(data: dict) -> dict[str, Any]:
    """dict → HomeState 字段 dict (供 _set_state 使用).

    将 market_data dict 转换为 tuple[MarketIndexRow, ...] 等不可变字段.
    """
    indices = data.get("indices") or []
    indices_as_of = _coerce_as_of(data.get("indices_date"))
    market_indices = tuple(
        MarketIndexRow(
            name=str(idx.get("name", "")),
            value=str(idx.get("value", "--")),
            change=str(idx.get("change", "--")),
            color=str(idx.get("color", "")),
            as_of=indices_as_of,
        )
        for idx in indices
        if isinstance(idx, dict)
    )

    hsgt = data.get("hsgt") or {}
    hsgt_as_of = _coerce_as_of(data.get("hsgt_date"))
    market_hsgt = HsgtRow(
        north_money=_coerce_optional_float(hsgt.get("north_money")),
        flow=_coerce_hsgt_flow(hsgt.get("flow")),
        as_of=hsgt_as_of,
    )

    hot_concepts = data.get("hot_concepts") or []
    market_hot_concepts = tuple(
        HotConceptRow(
            name=str(item.get("name", "--")),
            change=_coerce_pct_change(item.get("change")),
            color=str(item.get("color", "")),
        )
        for item in hot_concepts
        if isinstance(item, dict)
    )

    market_stale = bool(data.get("stale", False))
    # UIR-F03-002: 页头 key 由 VM 派生。混合日期判定要求两分量 as_of 均已知
    # (str) 且不等 —— 任一分量未知 (None) 不判混合, 回退到 stale 单一日期文案,
    # 避免对缺失分量伪称"更早交易日" (R21)。
    if market_stale and indices_as_of and hsgt_as_of and indices_as_of != hsgt_as_of:
        header_key = "market_data_mixed_dates"
    elif market_stale:
        header_key = "market_data_cached_at"
    else:
        header_key = "home_data_date"

    # F03-002 残余: 页头日期派生自「实际成功取到数据的交易日」, 而非名义日。
    # 回退只向后 (as_of ∈ {D, D-1}), 取已知分量 as_of 中最新者; 仅在
    # 「单分量回退且另一分量无数据 (as_of None)」时与名义日不同, 消除页头标 D
    # 而成功卡实为 D-1 的自相矛盾 (R21 不伪称 / R24 时点口径与实际一致)。
    # 两分量 as_of 均未知 (旧缓存/全失败) 无从派生, 退回名义日 (不臆造)。
    known_as_of = [d for d in (indices_as_of, hsgt_as_of) if d]
    market_date = max(known_as_of) if known_as_of else str(data.get("date", "--"))

    return {
        "market_indices": market_indices,
        "market_hsgt": market_hsgt,
        "market_hot_concepts": market_hot_concepts,
        "market_date": market_date,
        "market_stale": market_stale,
        "market_indices_date": indices_as_of,
        "market_hsgt_date": hsgt_as_of,
        "market_header_key": header_key,
    }
