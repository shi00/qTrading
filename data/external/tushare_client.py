import asyncio
import datetime
import logging
import threading
import time
import typing
from collections.abc import Callable

import pandas as pd
import tushare as ts

from data.constants import TUSHARE_POINT_TIERS, attach_hsgt_column_units, attach_top_list_column_units
from data.external.tushare import CapabilityProbeService, TushareApiWrapper, TushareRateLimiter
from utils.config_handler import ConfigHandler
from utils.loop_local import get_loop_local
from utils.rate_limiter import TokenBucket
from utils.sanitizers import DataSanitizer
from utils.time_utils import get_now
from utils.log_decorators import PerfThreshold, track_performance

logger = logging.getLogger(__name__)


class TushareProApi(typing.Protocol):
    """Structural type for the tushare pro_api object (SDK lacks type stubs).

    Each attribute is a callable accepting keyword arguments and returning a DataFrame.
    Defining this Protocol eliminates # type: ignore[untyped] across 30+ API wrappers.
    """

    trade_cal: Callable[..., pd.DataFrame]
    stock_basic: Callable[..., pd.DataFrame]
    daily: Callable[..., pd.DataFrame]
    adj_factor: Callable[..., pd.DataFrame]
    daily_basic: Callable[..., pd.DataFrame]
    income: Callable[..., pd.DataFrame]
    cashflow: Callable[..., pd.DataFrame]
    balancesheet: Callable[..., pd.DataFrame]
    top_list: Callable[..., pd.DataFrame]
    top_inst: Callable[..., pd.DataFrame]
    hk_hold: Callable[..., pd.DataFrame]
    moneyflow: Callable[..., pd.DataFrame]
    block_trade: Callable[..., pd.DataFrame]
    fina_indicator: Callable[..., pd.DataFrame]
    disclosure_date: Callable[..., pd.DataFrame]
    concept: Callable[..., pd.DataFrame]
    concept_detail: Callable[..., pd.DataFrame]
    index_daily: Callable[..., pd.DataFrame]
    moneyflow_hsgt: Callable[..., pd.DataFrame]
    index_dailybasic: Callable[..., pd.DataFrame]
    limit_list_d: Callable[..., pd.DataFrame]
    suspend_d: Callable[..., pd.DataFrame]
    margin_detail: Callable[..., pd.DataFrame]
    fina_audit: Callable[..., pd.DataFrame]
    forecast: Callable[..., pd.DataFrame]
    fina_mainbz: Callable[..., pd.DataFrame]
    pledge_stat: Callable[..., pd.DataFrame]
    pledge_detail: Callable[..., pd.DataFrame]
    repurchase: Callable[..., pd.DataFrame]
    dividend: Callable[..., pd.DataFrame]
    shibor: Callable[..., pd.DataFrame]
    shibor_lpr: Callable[..., pd.DataFrame]
    express: Callable[..., pd.DataFrame]
    top10_holders: Callable[..., pd.DataFrame]
    index_weight: Callable[..., pd.DataFrame]
    stk_holdernumber: Callable[..., pd.DataFrame]
    cn_gdp: Callable[..., pd.DataFrame]
    stk_limit: Callable[..., pd.DataFrame]
    share_float: Callable[..., pd.DataFrame]
    stk_holdertrade: Callable[..., pd.DataFrame]
    # Phase 3F-1 §4.3.2：申万行业分类（全局快照，不加入 TABLE_TO_API_MAP）
    index_classify: Callable[..., pd.DataFrame]
    index_member_all: Callable[..., pd.DataFrame]


class TushareAPIPermissionError(Exception):
    """
    P1-26 fix: Structured exception for Tushare API permission errors.

    Raised when the user's Tushare account lacks permission to access
    a specific API endpoint. This error should be caught by sync strategies
    to skip unavailable APIs and update UI capability indicators.
    """

    def __init__(self, api_name: str, message: str):
        self.api_name = api_name
        # R9: Tushare 返回的权限错误 message 可能包含完整 URL（含 token=...）或裸 token。
        # 异常对象的 args/message/__str__ 三处统一在构造时脱敏，避免任何不经 safe_error()
        # 的日志路径（如 logger.error("...: %s", e) / repr(e) / traceback 打印）泄露明文。
        self.message = DataSanitizer.sanitize_error(message)
        super().__init__(f"Permission denied for API '{api_name}': {self.message}")

    def __str__(self) -> str:
        return f"TushareAPIPermissionError(api={self.api_name}, message={self.message})"


class TushareConfigError(Exception):
    """Raised when TushareClient is used without a valid token configured.

    P3-Tushare-Client-Lazy-Markers: replaces bare `raise Exception("Tushare Token not set")`
    in _get_pro() helper to provide a structured, catchable error with a friendly message.
    """

    def __init__(self, message: str = "Tushare Token not set. Please set your token in settings."):
        super().__init__(message)


PERMISSION_DENIED_KEYWORDS = (
    "权限",
    "积分不足",
    "未授权",
    "请求接口的权限",
    "no permission",
    "permission denied",
    "没有权限",
    "无权访问",
    # Tushare 网关对未授权接口的伪装报错（实际是权限不足，但消息不含"权限"字样）
    "请指定正确的接口名",
)

# Token 认证失败关键字：触发全局熔断，避免无效 token 下每个 API 独立重试刷屏。
# 注意：必须与 PERMISSION_DENIED_KEYWORDS 严格分离，避免"积分不足"等 per-API 错误误触发全局熔断。
TOKEN_INVALID_KEYWORDS = ("您的token不对",)


from utils.singleton_registry import register_singleton


# 模块级常量：asyncio 侧对同步网络调用施加的 wait_for 超时倍率（requests.post 的
# timeout 不覆盖 DNS 解析挂起等场景）。提升为模块级以让 UI 层 ViewModel 复用，
# 避免魔法数字 1.5 与 _handle_api_call 的 timeout 计算脱节。
_ASYNC_TIMEOUT_MULTIPLIER = 1.5


@register_singleton
class TushareClient:
    """
    Enhanced Tushare API client with timeout, retry, trade calendar support, and TokenBucket Rate Limiting.
    """

    pro: TushareProApi
    # P3-Tushare-Client-Lazy-Markers: pro 运行时可能为 None（token 未设置），但声明为
    # 非 Optional 以避免 40+ 处 reportOptionalMemberAccess warning。调用方应通过
    # _get_pro() helper 访问，helper 内部 raise TushareConfigError 提供友好错误。
    _instance = None
    _initialized = False
    _lock = threading.Lock()

    # Phase 2B §3.2.5：probe 专用桶配额（50/min 独立配额，避免被同步任务挤压）
    _PROBE_RATE_LIMIT_RPM = 50

    # Phase 2B §3.2.5：probe 互斥标志（单线程 asyncio 同步段内原子，避免档位切换/手动按钮/启动自动并发）
    _probe_in_progress: bool = False

    _COLUMN_RENAMES: typing.ClassVar[dict] = {
        "cn_cpi": {"month": "period", "nt_val": "cpi"},
        "cn_ppi": {"month": "period", "ppi_yoy": "ppi"},
        "cn_m": {"month": "period"},
        # Phase 2D §3.2.6：cn_gdp API 返回 quarter 列，重命名为 period 统一处理
        "cn_gdp": {"quarter": "period"},
        # DAT-09：share_float fields 已切官方 share_type；条目保留为兼容（未实测前
        # 若 API 实际返回 float_type，rename 幂等兜底，不会报错）
        "share_float": {"float_type": "share_type"},
        # R17（迁移 0015）：shibor API 返回 date/on/1w-1y（SQL 保留字/数字开头），
        # 重命名为 record_date/on_rate/week_1-week_2/month_1-month_3-month_6-month_9/year_1
        "shibor": {
            "date": "record_date",
            "on": "on_rate",
            "1w": "week_1",
            "2w": "week_2",
            "1m": "month_1",
            "3m": "month_3",
            "6m": "month_6",
            "9m": "month_9",
            "1y": "year_1",
        },
        # R17（迁移 0015）：shibor_lpr API 返回 date 列，重命名为 record_date（与 shibor 同表合并）
        "shibor_lpr": {"date": "record_date"},
        # R17（迁移 0015）：index_classify API 返回 level（SQL 保留字），重命名为 sw_level（与 ORM 列名对齐）
        "index_classify": {"level": "sw_level"},
    }

    _SLOW_API_OVERRIDES: typing.ClassVar[dict[str, float]] = {
        "top10_holders": 0.5,
        "stk_holdernumber": 0.5,
        "concept_detail": 0.3,
        "top_list": 0.5,
        "top_inst": 0.5,
        "moneyflow": 0.5,
        "moneyflow_hsgt": 0.5,
        "hk_hold": 0.5,
        "limit_list_d": 0.5,
        "margin_detail": 0.5,
        "fina_audit": 0.5,
        "fina_mainbz": 0.5,
        "repurchase": 0.5,
        "income": 0.3,
        "balancesheet": 0.3,
        "cashflow": 0.3,
        "fina_indicator": 0.3,
        "disclosure_date": 0.5,
        "forecast": 0.5,
        "stk_limit": 0.5,
    }

    # 积分档位 → 全局 req/min 预设。官方档位对照见 docs/积分挡位.PNG
    # 官方实际频次只有三档：120分=50/min，2000/3000分=200/min，5000分及以上=500/min
    # 5000+ 积分频次均为 500/min，差异在于数据权限（更多特色接口）
    _POINT_TIER_PRESETS: typing.ClassVar[dict[str, int]] = {
        "points_120": 50,
        "points_2000": 200,
        "points_5000": 500,
        "points_10000": 500,
        "points_15000": 500,
    }

    # 档位顺序值（用于 get_tier_apis 合并低档位 API 集合）
    _TIER_ORDER: typing.ClassVar[dict[str, int]] = {
        "points_120": 0,
        "points_2000": 1,
        "points_5000": 2,
        "points_10000": 3,
        "points_15000": 4,
    }

    # 档位 API 覆盖映射（层层包含，每档只列新增项，get_tier_apis 合并低档位）
    # 按设计文档 v1.10.0 §3.2.1 完整定义
    _TIER_API_COVERAGE: typing.ClassVar[dict[str, frozenset[str]]] = {
        "points_120": frozenset(
            {
                # 50/min 档位：基础元数据 + 日线 + shibor + shibor_lpr
                "trade_cal",
                "stock_basic",
                "daily",
                "daily_basic",
                "adj_factor",
                "index_daily",
                "index_dailybasic",
                "index_weight",
                "shibor",
                "shibor_lpr",
            }
        ),
        "points_2000": frozenset(
            {
                # 200/min 档位：+ 财务报表 + 股东 + 龙虎榜 + 概念 + 宏观 + 资金流 + 市场异动
                "income",
                "balancesheet",
                "cashflow",
                "fina_indicator",
                "fina_mainbz",
                "fina_audit",
                "forecast",
                "dividend",
                "repurchase",
                "stk_holdernumber",
                "top10_holders",
                "pledge_stat",
                "pledge_detail",
                "top_list",
                "top_inst",
                "concept",
                "concept_detail",
                "moneyflow",
                "moneyflow_hsgt",
                "hk_hold",
                "block_trade",
                "limit_list_d",
                "suspend_d",
                "margin_detail",
                "stk_holdertrade",
                "stk_limit",
                "express",
                "index_classify",
                "index_member_all",
                "cn_m",
                "cn_cpi",
                "cn_ppi",
                "cn_gdp",
                "stock_company",
                "stk_managers",
                "stk_surv",
                "stk_factor_pro",
                "top10_floatholders",  # 假设 points_2000 可访问（待 probe 验证）
                "disclosure_date",
            }
        ),
        "points_5000": frozenset(
            {
                # 500/min 档位：+ share_float（3000 积分）+ 无日上限
                "share_float",
            }
        ),
        "points_10000": frozenset(
            {
                # 常规 500/min + 特色 300/min（特色数据需独立购买）
                "cyq_perf",
                "forecast_eps",  # 需独立购买
            }
        ),
        "points_15000": frozenset(
            {
                # 常规 500/min，特色无上限（特色数据仍需独立购买才能访问）
                # NOTE(lazy): points_15000 当前与 points_10000 API 集相同（特色数据需独立购买）.
                #   ceiling: Tushare 暂无 15000 积分专属 API.
                #   upgrade: 当 Tushare 新增 15000 积分专属 API 时，在此追加。
            }
        ),
    }

    # 需独立购买的特色数据 API（即使积分足够也需单独付费）
    _INDEPENDENT_PURCHASE_APIS: typing.ClassVar[frozenset[str]] = frozenset(
        {
            "cyq_perf",  # 筹码分布
            "forecast_eps",  # 盈利预测
            "rating",  # 券商评级（"券商研报库"独立权限）
        }
    )

    TABLE_TO_API_MAP: typing.ClassVar[dict[str, str]] = {
        "moneyflow_hsgt": "moneyflow_hsgt",
        "northbound_holding": "hk_hold",
        "moneyflow_daily": "moneyflow",
        "top_list": "top_list",
        "top_inst": "top_inst",
        "limit_list": "limit_list_d",
        # D03-12：suspend_d 属受限接口（points_2000 档位）。此前未登记，被当作「基础数据表」
        # 无条件纳入有效同步表，低积分账户既不跳过同步也不豁免质量评分，持续拉低评分并重复重拉。
        "suspend_d": "suspend_d",
        "margin_daily": "margin_detail",
        "block_trade": "block_trade",
        "stk_limit": "stk_limit",
        "pledge_detail": "pledge_detail",
        "share_float": "share_float",
        "stk_holdertrade": "stk_holdertrade",
        "express": "express",
    }

    # 一致性断言：防止 dict 字面量 key 与 TUSHARE_POINT_TIERS 单一真相源漂移
    # 字面量 key 因 Python 语法限制无法引用常量，用 assert 兜底（§1.2 必须验证）
    assert set(_POINT_TIER_PRESETS.keys()) == set(TUSHARE_POINT_TIERS), "_POINT_TIER_PRESETS drift"
    assert set(_TIER_ORDER.keys()) == set(TUSHARE_POINT_TIERS), "_TIER_ORDER drift"
    assert set(_TIER_API_COVERAGE.keys()) == set(TUSHARE_POINT_TIERS), "_TIER_API_COVERAGE drift"

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    @classmethod
    def _reset_singleton(cls):
        """Reset singleton for testing only. NEVER call in production."""
        with cls._lock:
            if cls._instance is not None:
                if hasattr(cls._instance, "_bg_tasks"):
                    for t in cls._instance._bg_tasks:
                        t.cancel()
                    cls._instance._bg_tasks.clear()
                # 显式重置熔断标志，符合 _bg_tasks 显式清理风格（虽实例销毁后冗余，但防御性写法）
                if hasattr(cls._instance, "_token_invalid"):
                    cls._instance._token_invalid = False
                # 显式重置 probe 互斥标志，避免上一测试用例残留 True 导致下一测试 probe 被跳过
                if hasattr(cls._instance, "_probe_in_progress"):
                    cls._instance._probe_in_progress = False
                # 显式重置事件循环引用，避免上一测试用例残留旧 loop 导致下一测试 set_token 调度到已关闭 loop
                if hasattr(cls._instance, "_loop"):
                    cls._instance._loop = None
            cls._instance = None
            cls._initialized = False
            # 显式重置类属性，防止测试通过 TushareClient._probe_in_progress = True
            # 直接修改类属性后 _reset_singleton 未清理（R7 测试隔离）
            cls._probe_in_progress = False

    @classmethod
    def _atexit_cleanup(cls):
        """Cancel background tasks on process exit."""
        if cls._instance is not None and hasattr(cls._instance, "_bg_tasks"):
            for t in cls._instance._bg_tasks:
                t.cancel()
            cls._instance._bg_tasks.clear()

    def _resolve_rate_limit(self) -> int:
        """委托 TushareRateLimiter._resolve_rate_limit（保留显式签名）。"""
        self._ensure_subservices()
        return self._rate_limiter_svc._resolve_rate_limit()

    def reload_rate_limiters(self):
        """委托 TushareRateLimiter.reload_rate_limiters（保留显式签名）。"""
        self._ensure_subservices()
        return self._rate_limiter_svc.reload_rate_limiters()

    def _build_rate_limiters(self) -> tuple[TokenBucket | None, dict[str, TokenBucket], TokenBucket]:
        """委托 TushareRateLimiter._build_rate_limiters（保留显式签名）。"""
        self._ensure_subservices()
        return self._rate_limiter_svc._build_rate_limiters()

    def _build_probe_rate_limiter(self) -> TokenBucket:
        """委托 TushareRateLimiter._build_probe_rate_limiter（保留显式签名）。"""
        self._ensure_subservices()
        return self._rate_limiter_svc._build_probe_rate_limiter()

    def __init__(self, token: str | None = None, *, config=None, clock=None):
        # 捕获事件循环引用：若 __init__ 在 async 上下文中调用（如 bootstrap 流程），
        # 立即捕获 loop；后续工作线程的 set_token 才能通过 run_coroutine_threadsafe 调度。
        self._capture_loop()

        if self._initialized:
            if token and token != self.token:
                # 二次实例化时直接走 _set_token_core：set_token 是同步包装器，
                # 在 async 上下文（已有运行 loop）或无 loop 同步上下文中均会抛 RuntimeError，
                # 导致 bootstrap / scheduler_service → DataProcessor → refresh_token 链路回归。
                # _token_invalid 直接原子写（False）：__init__ 路径不与 _handle_api_call 并发。
                # 持 self._lock 调用（M11-F2）：_set_token_core 契约要求调用方持锁以保护
                # token / pro / 限流器引用的原子替换，避免与 set_token_async 并发时撕裂错配。
                with self._lock:
                    self._set_token_core(token)
                    self._token_invalid = False
            return

        with self._lock:
            if self._initialized:
                return

            self._config = config  # 若 None 则后续走 ConfigHandler
            self._clock = clock or time.monotonic  # 默认走 time.monotonic

            self._trade_cal_cache: set[str] = set()
            self._loaded_years: set[str] = set()
            self._calendar_lock = threading.Lock()

            self._capability_cache: dict[str, bool | None] = {}
            self._capability_cache_lock = threading.Lock()
            # token 代次：每次 _set_token_core 替换 token 时与缓存清空在同一锁内原子递增。
            # 在飞请求在入口快照本代次，写回 capability 结论时校验归属，避免旧 token 的
            # 延迟响应污染新 token 的共享缓存（NI-F03）。
            self._capability_generation: int = 0
            # 运行时负缓存时间戳（api -> get_now()）：区分单次调用报错（可 TTL 过期、
            # 不持久化）与 probe 权威负缓存（review09-24/05 MINOR-02）。
            # 语义与读写见 CapabilityProbeService.mark_api_unavailable / is_api_available。
            self._capability_runtime_marks: dict[str, datetime.datetime] = {}
            self._bg_tasks: set[asyncio.Task] = set()
            # 全局 token 熔断标志：token 失效时置 True，阻止后续 API 调用避免无效重试刷屏。
            # 由 set_token_async() 重置（经 _get_token_invalid_lock 保护），
            # _reset_singleton() 销毁实例时随实例回收。
            self._token_invalid: bool = False
            # 事件循环引用：__init__ 入口 _capture_loop() 已尝试捕获（async 上下文）；
            # 此处仅确保属性存在（同步上下文无运行 loop 时为 None）。
            if not hasattr(self, "_loop") or self._loop is None:
                self._loop = None
            # Phase 2A.1 §3.2.10：上次 probe 时间，由 persist/load_capabilities_to_app_state 维护
            self._last_probe_time: datetime.datetime | None = None

            self.token = token or self._get_token()
            self.timeout = self._get_tushare_timeout()
            self.max_retries = self._get_request_max_retries()

            self._rate_limiter, self._api_limiters, self._probe_rate_limiter = self._build_rate_limiters()

            if self.token:
                # 显式传 token，避免依赖 tushare SDK 全局状态（~/tk.csv 或环境变量）
                # tushare SDK has no type stubs; cast to Protocol for typed access
                self.pro = typing.cast(TushareProApi, ts.pro_api(token=self.token, timeout=self.timeout))
                logger.info(
                    "[API] Tushare Client initialized with timeout=%ss",
                    self.timeout,
                )
            else:
                self.pro = typing.cast(TushareProApi, None)

            self._ensure_subservices()
            self._initialized = True

    def _ensure_subservices(self) -> None:
        """确保子模块实例存在（兼容 object.__new__(TushareClient) 构造的测试替身）。"""
        if not hasattr(self, "_capability_runtime_marks"):
            # 兼容测试替身：仅设置了 _capability_cache 等旧属性，补齐运行时标记字典
            self._capability_runtime_marks = {}
        if not hasattr(self, "_capability_generation"):
            self._capability_generation = 0
        if not hasattr(self, "_rate_limiter_svc"):
            self._rate_limiter_svc = TushareRateLimiter(self)
            self._capability_probe = CapabilityProbeService(self)
            self._api_wrapper = TushareApiWrapper(self)

    def _get_token(self):
        if self._config is not None:
            return self._config.get_token()
        return ConfigHandler.get_token()

    def _get_pro(self) -> TushareProApi:
        """Return the TushareProApi instance, raising TushareConfigError if token not set.

        P3-Tushare-Client-Lazy-Markers: replaces direct `self.pro` access in call sites
        that need a friendly error when token is not configured. Direct field access
        `self.pro.xxx` would raise AttributeError instead of a structured, catchable error.

        Returns:
            The TushareProApi instance (non-None).

        Raises:
            TushareConfigError: If `self.pro` is None (token not set).
        """
        if not self.pro:
            raise TushareConfigError()
        return self.pro

    def _get_tushare_timeout(self):
        if self._config is not None:
            return self._config.get_tushare_timeout()
        return ConfigHandler.get_tushare_timeout()

    def _get_request_max_retries(self):
        if self._config is not None:
            return self._config.get_request_max_retries()
        return ConfigHandler.get_request_max_retries()

    def _get_tushare_point_tier(self):
        if self._config is not None:
            return self._config.get_tushare_point_tier()
        return ConfigHandler.get_tushare_point_tier()

    @property
    def is_token_invalid(self) -> bool:
        """Token 是否已失效（用户需重新 set_token 后才能恢复）。

        快照读取（无锁，依赖 bool 原子读写）；写入路径经 `_get_token_invalid_lock`
        串行化，最终一致性由 `_handle_api_call` 入口锁保证。
        """
        # 同步属性不能 await lock；此处为快照读取。
        # _token_invalid 是 bool（CPython 原子读写），异步路径写入经 loop-local
        # asyncio.Lock 串行化（_handle_api_call / set_token_async），此处快照读取不会撕裂。
        # 最终一致性由 _handle_api_call 入口的 token_invalid_lock 保证。
        return self._token_invalid

    def _get_token_invalid_lock(self) -> asyncio.Lock:
        """获取绑定到当前事件循环的 _token_invalid 保护锁（R11 强制）。

        禁止裸 asyncio.Lock 作为类属性（跨循环复用会死锁），必须通过 get_loop_local
        获取以绑定当前运行循环。factory 返回新 asyncio.Lock 实例。
        """
        return get_loop_local(
            "tushare_token_invalid_lock",
            asyncio.Lock,
        )

    def _capture_loop(self) -> None:
        """捕获当前运行的事件循环引用，供同步 set_token 调度使用。

        在 async 方法（set_token_async / _handle_api_call 等）入口调用，确保 _loop
        指向真正运行中的循环。无运行循环时静默跳过（_loop 保持 None）。

        也在 __init__ 入口调用：若 TushareClient() 在 async 上下文中实例化
        （如 app/bootstrap.py 的 _warmup_tushare_capabilities），可立即捕获事件循环，
        后续工作线程的 set_token 调用才能通过 run_coroutine_threadsafe 调度。
        """
        existing = getattr(self, "_loop", None)
        if existing is not None and existing.is_running():
            return
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            # 无运行循环（同步上下文调用），保持原值（None 或上次捕获的已关闭 loop）
            if not hasattr(self, "_loop"):
                self._loop = None

    def _set_token_core(self, token: str | None) -> None:
        """Token 替换核心逻辑（可被 __init__ 与 set_token_async 复用，同步安全）。

        职责：
        - 设置 self.token；
        - 重建 pro_api 引用（显式传 token，不写 tushare SDK 全局 ~/tk.csv）；
        - 重建 _rate_limiter / _api_limiters / _probe_rate_limiter；
        - 清空 _capability_cache 与 _capability_runtime_marks。

        不持 asyncio.Lock，不涉及 _token_invalid（由调用方负责重置）。
        调用方需自行持有 self._lock 以保护 rate_limiter 引用替换；两处 capability 缓存
        由本方法内部经 _capability_cache_lock 清空（与读写同锁）。
        """
        old_token = self.token
        self.token = token
        # 显式传 token，避免依赖 tushare SDK 全局状态
        self.pro = typing.cast(TushareProApi, ts.pro_api(token=token, timeout=self.timeout) if token else None)

        self._rate_limiter, self._api_limiters, self._probe_rate_limiter = self._build_rate_limiters()

        # 经 _capability_cache_lock 保护：与 is_api_available / mark_* 的读写在同一把锁下，
        # 避免 token 切换清缓存与并发读写竞争（两处缓存 + 运行时标记字典一并清空）。
        # 代次与清空原子递增：在飞请求写回时发现代次不一致即丢弃，避免旧 token 的
        # 延迟响应污染新 token 的共享缓存（NI-F03）。
        with self._capability_cache_lock:
            cache_size = len(self._capability_cache)
            self._capability_cache.clear()
            self._capability_runtime_marks.clear()
            self._capability_generation += 1

        logger.info(
            "[API] Token updated: %s -> %s. Cache cleared (%d entries).",
            DataSanitizer.sanitize_token(old_token or ""),
            DataSanitizer.sanitize_token(token or ""),
            cache_size,
        )

    async def set_token_async(self, token: str | None) -> bool:
        """
        Set token and clear capability cache (async, loop-local lock protected).

        _token_invalid 读写经 _get_token_invalid_lock() 串行化，避免旧协程在 set_token
        后将 _token_invalid 覆盖为 True（P3-Tushare-Token-Invalid-Race 修复）。

        Args:
            token: New Tushare API token

        Returns:
            True if caller should trigger capability probe (cache was cleared or empty).
            False if no action needed (token unchanged).

        Note:
            Async version. Sync callers from worker threads should use set_token()
            which schedules this coroutine via run_coroutine_threadsafe.
        """
        self._capture_loop()
        # 锁序（D03-06）：外层 loop-local asyncio.Lock、内层 threading.Lock。
        # 原实现"threading.Lock 临界区内 await asyncio.Lock"会在等待异步锁时让出事件循环
        # 却仍持有 self._lock；同循环上任何同步获取 self._lock 的路径（__init__ /
        # reload_rate_limiters）将阻塞事件循环线程，造成永久死锁。调换后等待异步锁期间
        # 不再持有 self._lock。api_wrapper 持 token_invalid_lock 期间不获取 self._lock，
        # 不存在反向锁序。
        lock = self._get_token_invalid_lock()
        async with lock:
            # token 字符串与 capability_cache 操作走 threading.Lock（与原 set_token 一致，
            # 保护 _capability_cache dict 与 rate_limiter 引用替换）。
            with self._lock:
                if token == self.token:
                    # 同 token 提交时也重置熔断标志：用户可能在 Tushare 官网修复了 token 权限但 token 字符串不变
                    if self._token_invalid:
                        self._token_invalid = False
                        logger.info("[API] Token breaker reset (same token resubmitted)")
                    logger.debug("[API] Token unchanged, skipping cache clear")
                    return False

                # 不同 token：替换 token、重建 pro_api、清空 cache（核心逻辑同步，可被 __init__ 复用）
                self._set_token_core(token)
                # 新 token 提交，重置熔断标志（与 _handle_api_call 写入路径互斥）
                self._token_invalid = False
                return True

    def set_token(self, token: str | None) -> bool:
        """
        Set token (sync wrapper): schedule set_token_async on event loop.

        Thread-safe: schedules the async version via run_coroutine_threadsafe and
        blocks until completion. Failure raises instead of silent fallback.

        Args:
            token: New Tushare API token

        Returns:
            True if caller should trigger capability probe (cache was cleared or empty).
            False if no action needed (token unchanged).

        Raises:
            RuntimeError: If called from within event loop thread (would deadlock) or
                no event loop is running (no _loop reference captured).

        Note:
            From async context, use 'await client.set_token_async(token)' instead.
            From worker threads (e.g., ThreadPoolManager tasks), this sync wrapper
            schedules the coroutine on the captured event loop and waits.
        """
        # 检测是否在事件循环线程中调用（run_coroutine_threadsafe + future.result() 会死锁）
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass  # 不在事件循环线程，可以安全等待 future
        else:
            raise RuntimeError(
                "set_token() cannot be called from within event loop thread; use 'await set_token_async()' instead"
            )

        # 检查是否有可用的运行中事件循环引用
        if self._loop is None or not self._loop.is_running():
            raise RuntimeError(
                "set_token() requires a running event loop; "
                "either call set_token_async() from async context or ensure event loop is running"
            )

        # 调度到事件循环执行，阻塞等待结果；失败时抛异常而非静默失败。
        # future.result() 加 30s 超时：避免事件循环阻塞或协程死锁时调用线程无限等待。
        future = asyncio.run_coroutine_threadsafe(self.set_token_async(token), self._loop)
        try:
            return future.result(timeout=30.0)
        except TimeoutError:
            future.cancel()
            logger.warning(
                "[API] set_token() timed out after 30s waiting for event loop; token=%s may not be updated",
                DataSanitizer.sanitize_token(token or ""),
            )
            raise

    def is_api_available(self, api_name: str) -> bool | None:
        """委托 CapabilityProbeService.is_api_available（保留显式签名）。"""
        self._ensure_subservices()
        return self._capability_probe.is_api_available(api_name)

    def mark_api_unavailable(
        self,
        api_name: str,
        *,
        runtime: bool = False,
        generation: int | None = None,
    ) -> bool:
        """委托 CapabilityProbeService.mark_api_unavailable（保留显式签名）。

        Args:
            api_name: API 名。
            runtime: True 表示负缓存来自单次运行时调用报错（可 TTL 过期、不持久化）；
                False（默认）为 probe 权威负缓存。详见
                ``CapabilityProbeService.mark_api_unavailable``。
            generation: 调用方入口快照的 token 代次；不一致时丢弃旧 token 的结论。
        """
        self._ensure_subservices()
        return self._capability_probe.mark_api_unavailable(api_name, runtime=runtime, generation=generation)

    def mark_api_available(self, api_name: str, *, generation: int | None = None) -> bool:
        """委托 CapabilityProbeService.mark_api_available（保留显式签名）。

        Args:
            generation: 调用方入口快照的 token 代次；不一致时丢弃旧 token 的成功结论。
        """
        self._ensure_subservices()
        return self._capability_probe.mark_api_available(api_name, generation=generation)

    def get_capability_generation(self) -> int:
        """委托 CapabilityProbeService.get_capability_generation（保留显式签名）。"""
        self._ensure_subservices()
        return self._capability_probe.get_capability_generation()

    def clear_capability_cache(self) -> None:
        """委托 CapabilityProbeService.clear_capability_cache（保留显式签名）。"""
        self._ensure_subservices()
        return self._capability_probe.clear_capability_cache()

    def get_capability_cache(self) -> dict[str, bool | None]:
        """委托 CapabilityProbeService.get_capability_cache（保留显式签名）。"""
        self._ensure_subservices()
        return self._capability_probe.get_capability_cache()

    def get_last_probe_time(self) -> datetime.datetime | None:
        """委托 CapabilityProbeService.get_last_probe_time（保留显式签名）。"""
        self._ensure_subservices()
        return self._capability_probe.get_last_probe_time()

    def get_tier_order(self, tier: str) -> int:
        """委托 CapabilityProbeService.get_tier_order（保留显式签名）。"""
        self._ensure_subservices()
        return self._capability_probe.get_tier_order(tier)

    def get_tier_apis(self, tier: str | None = None) -> frozenset[str]:
        """委托 CapabilityProbeService.get_tier_apis（保留显式签名）。"""
        self._ensure_subservices()
        return self._capability_probe.get_tier_apis(tier)

    def is_api_covered_by_tier(self, api_name: str, tier: str | None = None) -> bool:
        """委托 CapabilityProbeService.is_api_covered_by_tier（保留显式签名）。"""
        self._ensure_subservices()
        return self._capability_probe.is_api_covered_by_tier(api_name, tier)

    def is_independent_purchase(self, api_name: str) -> bool:
        """委托 CapabilityProbeService.is_independent_purchase（保留显式签名）。"""
        self._ensure_subservices()
        return self._capability_probe.is_independent_purchase(api_name)

    async def _persist_capability_safely(self) -> None:
        """委托 CapabilityProbeService._persist_capability_safely（保留显式签名）。"""
        self._ensure_subservices()
        await self._capability_probe._persist_capability_safely()

    def get_effective_synced_tables(self, all_tables: list[str]) -> list[str]:
        """委托 CapabilityProbeService.get_effective_synced_tables（保留显式签名）。"""
        self._ensure_subservices()
        return self._capability_probe.get_effective_synced_tables(all_tables)

    async def persist_capabilities_to_app_state(self) -> None:
        """委托 CapabilityProbeService.persist_capabilities_to_app_state（保留显式签名）。"""
        self._ensure_subservices()
        await self._capability_probe.persist_capabilities_to_app_state()

    async def load_capabilities_from_app_state(self) -> None:
        """委托 CapabilityProbeService.load_capabilities_from_app_state（保留显式签名）。"""
        self._ensure_subservices()
        await self._capability_probe.load_capabilities_from_app_state()

    async def probe_api_capabilities(
        self,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> dict[str, bool | None]:
        """委托 CapabilityProbeService.probe_api_capabilities（保留显式签名）。"""
        self._ensure_subservices()
        return await self._capability_probe.probe_api_capabilities(progress_callback)

    async def _handle_probe_call(self, api_name: str, func: typing.Callable, **params: typing.Any) -> None:
        """委托 CapabilityProbeService._handle_probe_call（保留显式签名）。"""
        self._ensure_subservices()
        await self._capability_probe._handle_probe_call(api_name, func, **params)

    async def _probe_one(
        self,
        semaphore: asyncio.Semaphore,
        api_name: str,
        params: dict,
    ) -> tuple[str, bool | None]:
        """委托 CapabilityProbeService._probe_one（保留显式签名）。"""
        self._ensure_subservices()
        return await self._capability_probe._probe_one(semaphore, api_name, params)

    async def _handle_api_call(self, func: typing.Callable, **kwargs: typing.Any):
        """委托 TushareApiWrapper._handle_api_call（保留显式签名）。"""
        self._ensure_subservices()
        return await self._api_wrapper._handle_api_call(func, **kwargs)

    async def _handle_api_call_paginated(self, func: typing.Callable, max_pages: int = 100, **kwargs: typing.Any):
        """委托 TushareApiWrapper._handle_api_call_paginated（保留显式签名）。"""
        self._ensure_subservices()
        return await self._api_wrapper._handle_api_call_paginated(func, max_pages, **kwargs)

    @track_performance(threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
    def get_trade_dates(self, start_date: datetime.date | str | None, end_date: datetime.date | str | None):
        """Get list of actual trading dates (includes holidays handling).
        NOTE: This is a SYNC method — must remain sync for APScheduler (non-asyncio thread).
        For async contexts, use get_trade_cal() instead."""
        # B11 修复：pro is None 时降级返回 []，与 is_trading_day 的降级契约一致
        if not self.pro:
            logger.warning("[API] get_trade_dates: Tushare Token not set, returning empty list")
            return []

        if isinstance(start_date, (datetime.date, datetime.datetime)):
            start_date = start_date.strftime("%Y%m%d")
        if isinstance(end_date, (datetime.date, datetime.datetime)):
            end_date = end_date.strftime("%Y%m%d")

        try:
            df = self.pro.trade_cal(
                exchange="SSE",
                start_date=start_date,
                end_date=end_date,
                is_open="1",
            )
            if df is not None and not df.empty:
                return df["cal_date"].tolist()
        except Exception as e:
            logger.warning("[API] get_trade_dates sync call failed: %s", DataSanitizer.sanitize_error(e))
        return []

    @track_performance(threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
    def is_trading_day(self, date_str: typing.Any = None) -> bool | None:
        """
        Check if a given date is a trading day with optimized caching.
        Strategy: Year-based lazy loading with Double-Checked Locking.

        Args:
            date_str: Date in YYYYMMDD format, or a native datetime.date object. If None, uses today.

        Returns:
            bool | None: True if trading day, False if holiday/weekend, None if
                offline fallback cannot determine the date (beyond trusted interval, D2-7).
        """
        if date_str is None:
            date_str = get_now().strftime("%Y%m%d")
        elif isinstance(date_str, (datetime.date, datetime.datetime)):
            date_str = date_str.strftime("%Y%m%d")
        elif not isinstance(date_str, str):
            date_str = str(date_str)

        year = date_str[:4]

        if year in self._loaded_years:
            return date_str in self._trade_cal_cache

        try:
            # 锁内仅做缓存检查（B2 修复：避免锁内网络调用阻塞其他线程）
            with self._calendar_lock:
                if year in self._loaded_years:
                    return date_str in self._trade_cal_cache

            logger.info("[Cache] Loading trading calendar for year %s...", year)

            start_date = f"{year}0101"
            end_date = f"{year}1231"

            if not self.pro:
                raise TushareConfigError()
            # 锁外执行网络调用（trade_cal 是同步 IO，不应持锁阻塞其他线程）
            df = self.pro.trade_cal(
                exchange="SSE",
                start_date=start_date,
                end_date=end_date,
                is_open="1",
            )

            # 锁内更新缓存并返回结果
            with self._calendar_lock:
                # 二次检查：网络调用期间其他线程可能已加载该年份
                if year in self._loaded_years:
                    return date_str in self._trade_cal_cache

                if df is not None and not df.empty:
                    dates = set(df["cal_date"].tolist())
                    self._trade_cal_cache.update(dates)
                    self._loaded_years.add(year)
                    logger.info(
                        "[Cache] Successfully loaded %s trading days for %s",
                        len(dates),
                        year,
                    )

                    return date_str in dates
                logger.warning(
                    "[Cache] Failed to load calendar for %s (Empty response)",
                    year,
                )
                # Do not mark as loaded so we retry next time, or logic below deals with it

        except Exception as e:
            logger.warning(
                "[API] Trade calendar cache load failed: %s, falling back to Offline Calendar",
                DataSanitizer.sanitize_error(e),
            )

        # 3. Fallback: Offline Calendar (pandas_market_calendars)
        try:
            from data.domain_services.offline_calendar import OfflineCalendar

            return OfflineCalendar.is_trading_day(date_str)
        except Exception as ex:
            logger.error("[API] Offline calendar check failed: %s", DataSanitizer.sanitize_error(ex))
            # Ultimate Fallback: Simple weekday check (Mon-Fri)
            try:
                dt = datetime.datetime.strptime(date_str, "%Y%m%d")  # noqa: DTZ007  交易日字符串无时区语义，仅取 weekday 判断
                is_weekday = dt.weekday() < 5
                if is_weekday:
                    logger.warning(
                        "[API] UNSAFE_FALLBACK: Assuming %s is trading day (weekday check). May be inaccurate for holidays!",
                        date_str,
                    )
                return is_weekday
            except (ValueError, TypeError):
                logger.warning("[API] Invalid date format '%s', defaulting to non-trading day", date_str)
                return False

    # ========== Policy-Driven AI Extensions ==========

    # Whitelist of allowed macro API names to prevent arbitrary API injection
    _MACRO_API_WHITELIST: typing.ClassVar[set] = {"cn_m", "cn_cpi", "cn_ppi", "cn_gdp"}

    async def get_trade_cal(
        self, start_date: str | None, end_date: str | None, exchange: str = "SSE", is_open: int | None = None
    ):
        """
        Get trade calendar.
        Note: This is the raw API wrapper. For is_trading_day checks, use is_trading_day()
        which implements optimized year-based caching.
        """
        if not self.pro:
            raise TushareConfigError()
        kwargs = dict(exchange=exchange, start_date=start_date, end_date=end_date)
        if is_open is not None:
            kwargs["is_open"] = str(is_open)
        return await self._handle_api_call(
            self.pro.trade_cal,
            **kwargs,
        )

    async def get_stock_basic(self, list_status: str = "L"):
        """
        Get basic list of stocks.

        Args:
            list_status: 上市状态过滤
                - "L": 仅上市中（默认，保持向后兼容）
                - "D": 仅退市
                - "": 全部（用于数据同步）

        Returns:
            DataFrame with columns: ts_code, symbol, name, area, industry,
                                list_date, delist_date, market, list_status
        """
        return await self._handle_api_call(
            self.pro.stock_basic,
            exchange="",
            list_status=list_status,
            fields="ts_code,symbol,name,area,industry,list_date,delist_date,market,list_status",
        )

    async def get_stock_basic_all(self):
        """Get all stocks (including delisted stocks) - for data sync"""
        return await self.get_stock_basic(list_status="")

    async def get_stock_list(self):
        """Alias for get_stock_basic"""
        return await self.get_stock_basic()

    async def get_namechange(self):
        """Get 股票名称变更历史（namechange）。

        DATA-04 L3：历史名称变更记录（含 ST/*ST 状态），供 stock_name_history 表
        as-of 还原。显式 fields 请求真实输出列 ts_code/name/start_date/end_date/
        ann_date/change_reason。

        注意（tushare issue #1858）：namechange 的入参 start_date/end_date 被映射到
        输出 ann_date 并触发隐式 NOT NULL 过滤，早期记录（ann_date 为 NULL）会被
        静默丢弃，故此处必须全量拉取（不传日期区间），避免 ST 历史缺失导致生存偏差。

        Returns:
            DataFrame，包含 ts_code/name/start_date/end_date/ann_date/change_reason。
            分页不完整时 ``df.attrs["truncated"] is True``，调用方须据此记 partial
            且不得推进 success 水位（D03-01）。
        """
        # D03-01：全市场历史更名/ST 记录远超单次调用上限，必须分页拉取；
        # 否则静默截断会让 as-of 名称/ST 还原缺失（R24）。
        return await self._handle_api_call_paginated(
            self.pro.namechange,  # type: ignore[reportAttributeAccessIssue]  # tushare 动态 API：TushareProApi stub 未声明所有接口
            fields="ts_code,name,start_date,end_date,ann_date,change_reason",
        )

    async def get_daily_quotes(
        self,
        trade_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        ts_code: str | None = None,
    ):
        """Get daily quotes with adj_factor joined"""
        # 1. Fetch Daily Quotes
        df_daily = await self._handle_api_call(
            self.pro.daily,
            ts_code=ts_code,
            start_date=start_date,
            end_date=end_date,
            trade_date=trade_date,
        )

        if df_daily is None or df_daily.empty:
            return df_daily

        # 2. Fetch Adj Factor
        # Tushare adj_factor API has same signature logic
        _adj_ctx = ts_code or trade_date or "batch"
        # D03-03（R21）：adj_factor 缺失是可重试的取数失败，不是「已尽力」。用显式标记把
        # 该事实传给调用方（data/sync/historical.py），由同步层判本日不可就绪并触发
        # Smart Retry / 断点续传重扫，而非把全 NULL 列当作同步成功。
        adj_factor_failed = False
        try:
            df_adj = await self._handle_api_call(
                self.pro.adj_factor,
                ts_code=ts_code,
                start_date=start_date,
                end_date=end_date,
                trade_date=trade_date,
            )

            if df_adj is None or df_adj.empty:
                # 数据为空：不 merge，保留 NULL，避免把"数据不完整"编码为因子=1
                adj_factor_failed = True
                logger.warning(
                    "[API] adj_factor data missing/incomplete (empty), adj_factor left NULL for %s", _adj_ctx
                )
            elif "trade_date" not in df_adj.columns or "ts_code" not in df_adj.columns:
                adj_factor_failed = True
                logger.warning(
                    "[API] adj_factor data missing/incomplete (missing trade_date/ts_code columns), "
                    "adj_factor left NULL for %s",
                    _adj_ctx,
                )
            else:
                # Merge logic
                # Tushare returns trade_date, ts_code, adj_factor
                if "adj_factor" not in df_adj.columns:
                    adj_factor_failed = True
                    logger.warning(
                        "[API] adj_factor data missing/incomplete (no adj_factor column), adj_factor left NULL for %s",
                        _adj_ctx,
                    )
                else:
                    df_daily = pd.merge(
                        df_daily,
                        df_adj[["ts_code", "trade_date", "adj_factor"]],
                        on=["ts_code", "trade_date"],
                        how="left",
                    )
        except TushareAPIPermissionError:
            # 权限不足由同步层按 skipped_permission 处理并暴露 capability 缺失；
            # 不得在此降级为「全 NULL + 成功」，否则会把无权限伪装成已同步（R21）。
            raise
        except Exception as e:
            adj_factor_failed = True
            logger.warning("[API] Failed to fetch adj_factor: %s", DataSanitizer.sanitize_error(e))

        # 保留 NULL：确保 adj_factor 列始终存在（值可为 NULL），不兜底 1.0
        if "adj_factor" not in df_daily.columns:
            df_daily["adj_factor"] = pd.Series(pd.NA, index=df_daily.index)
            adj_factor_failed = True
        else:
            n_nan = int(df_daily["adj_factor"].isna().sum())
            if n_nan > 0:
                logger.warning("[API] %d rows have no adj_factor match, left NULL for %s", n_nan, _adj_ctx)
                # 全表未匹配 = 键列/时点不匹配等取数失败形态，与「个别标的缺匹配」区分开。
                if n_nan == len(df_daily):
                    adj_factor_failed = True

        if adj_factor_failed:
            # pandas 的 merge 不传播 attrs，故必须在最终返回对象上标记（实测 pandas 3.x）。
            df_daily.attrs["adj_factor_failed"] = True

        return df_daily

    async def get_daily_basic(self, trade_date: str | None = None, ts_code: str | None = None):
        """Get daily basic indicators (PE, PB, Turnover, etc.)"""
        return await self._handle_api_call(
            self.pro.daily_basic,
            ts_code=ts_code,
            trade_date=trade_date,
            fields="ts_code,trade_date,pe,pe_ttm,pb,ps,ps_ttm,dv_ratio,dv_ttm,total_mv,circ_mv,total_share,float_share,free_share,turnover_rate,turnover_rate_f,volume_ratio",
        )

    async def get_income(
        self,
        period: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        ts_code: str | None = None,
        report_type: str | None = "1",
    ):
        """Get income statement data.

        D03-02: 默认只取合并报表（report_type="1"）。Tushare 对同一
        (ts_code, end_date, ann_date) 会同时返回 1（合并）/2（单季）/4（调整合并）/
        6（母公司）等多口径行，混合落库会污染营收、归母净利润等指标。
        显式传 ``report_type=None`` 时不过滤，保持向后兼容。
        """
        kwargs = {
            "period": period,
            "start_date": start_date,
            "end_date": end_date,
            "ts_code": ts_code,
        }
        if report_type is not None:
            kwargs["report_type"] = report_type
        return await self._handle_api_call(
            self.pro.income,
            **kwargs,
            fields=(
                "ts_code,end_date,ann_date,report_type,update_flag,n_income,revenue,"
                "operate_profit,total_revenue,n_income_attr_p"
            ),
        )

    async def get_cashflow(
        self,
        period: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        ts_code: str | None = None,
        report_type: str | None = "1",
    ):
        """Get cashflow statement data.

        D03-02: 默认只取合并报表（report_type="1"），显式传 None 时不过滤。
        fields 统一包含 report_type / update_flag，供去重时区分口径与更正版本。
        """
        kwargs = {
            "period": period,
            "start_date": start_date,
            "end_date": end_date,
            "ts_code": ts_code,
        }
        if report_type is not None:
            kwargs["report_type"] = report_type
        return await self._handle_api_call(
            self.pro.cashflow,
            **kwargs,
            fields=(
                "ts_code,ann_date,end_date,report_type,update_flag,n_cashflow_act,c_cashflow_return_pay,n_cashflow_inv"
            ),
        )

    async def get_balancesheet(
        self,
        period: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        ts_code: str | None = None,
        report_type: str | None = "1",
    ):
        """Get balance sheet data.

        D03-02: 默认只取合并报表（report_type="1"），显式传 None 时不过滤。
        fields 统一包含 report_type / update_flag，供去重时区分口径与更正版本。
        """
        kwargs = {
            "period": period,
            "start_date": start_date,
            "end_date": end_date,
            "ts_code": ts_code,
        }
        if report_type is not None:
            kwargs["report_type"] = report_type
        return await self._handle_api_call(
            self.pro.balancesheet,
            **kwargs,
            fields=(
                "ts_code,ann_date,end_date,report_type,update_flag,total_assets,total_liab,"
                "total_hldr_eqy_exc_min_int,goodwill,money_cap,accounts_receiv"
            ),
        )

    async def get_top_list(self, trade_date: str | None):
        """Dragon Tiger Board (LHB) data. top_list.net_amount is stored in yuan."""

        df = await self._handle_api_call(
            self.pro.top_list,
            trade_date=trade_date,
            fields="trade_date,ts_code,name,close,pct_change,turnover_rate,amount,l_sell,l_buy,l_amount,net_amount,net_rate,amount_rate,float_values,reason",
        )
        return attach_top_list_column_units(df)

    async def get_top_inst(self, trade_date: str | None):
        """LHB Institutional Seat Transaction Detail.

        Phase 2E §3.2.7：激活已封装 API，挂 @log_async_operation（由 _handle_api_call 提供）+ 显式 fields。
        """

        return await self._handle_api_call(
            self.pro.top_inst,
            trade_date=trade_date,
            fields="trade_date,ts_code,exalter,side,buy,buy_rate,sell,sell_rate,net_buy,reason",
        )

    async def get_stk_limit(self, trade_date: str | None):
        """Daily Limit Up/Down Price.

        Phase 2G §3.2：stk_limit 涨跌停价格（仅数据层，不注入 AI），
        挂 @log_async_operation（由 _handle_api_call 提供）+ 显式 fields。

        Note: Tushare API 返回字段名为 "limit"（SQL 保留字），DAO 层 save_stk_limit
        在写入数据库时重命名为 "limit_type"（R17）。
        """

        return await self._handle_api_call(
            self.pro.stk_limit,
            trade_date=trade_date,
            fields="ts_code,trade_date,pre_close,up_limit,down_limit,limit",
        )

    async def get_hk_hold(self, trade_date: str | None):
        """Northbound (HK->Connect) holdings"""

        return await self._handle_api_call(
            self.pro.hk_hold,
            trade_date=trade_date,
            fields="ts_code,trade_date,name,vol,ratio,exchange",
        )

    async def get_moneyflow(self, trade_date: str | None):
        """Individual stock money flow (Main force)"""

        return await self._handle_api_call(
            self.pro.moneyflow,
            trade_date=trade_date,
            fields="ts_code,trade_date,buy_sm_vol,buy_sm_amount,sell_sm_vol,sell_sm_amount,buy_md_vol,buy_md_amount,sell_md_vol,sell_md_amount,buy_lg_vol,buy_lg_amount,sell_lg_vol,sell_lg_amount,buy_elg_vol,buy_elg_amount,sell_elg_vol,sell_elg_amount,net_mf_vol,net_mf_amount",
        )

    async def get_block_trade(self, trade_date: str | None):
        """Block trade data"""

        return await self._handle_api_call(
            self.pro.block_trade,
            trade_date=trade_date,
            fields="ts_code,trade_date,price,vol,amount,buyer,seller",
        )

    async def get_fina_indicator(
        self,
        ts_code: str | None = None,
        period: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        """
        Get financial indicators (ROE, growth rates, etc.)
        Can query by:
        1. ts_code + start_date/end_date (Get history for one stock)
        2. period (Get all stocks for one quarter - Requires permissions)

        R003-D03-05: 显式请求 ``update_flag``（Tushare 官方输出参数，默认显示=N），
        与三表一致，使同 ``(ts_code, end_date, ann_date)`` 多行时下游去重能确定性保留
        更正版本，避免依赖上游行序。
        """
        return await self._handle_api_call(
            self.pro.fina_indicator,
            ts_code=ts_code,
            period=period,
            start_date=start_date,
            end_date=end_date,
            fields=(
                "ts_code,ann_date,end_date,update_flag,roe,roe_waa,roe_dt,netprofit_margin,"
                "grossprofit_margin,debt_to_assets,q_sales_yoy,q_profit_yoy,or_yoy,netprofit_yoy"
            ),
        )

    async def get_disclosure_date(self, date: str):
        """
        Get disclosure list for a specific date (Incremental Sync).
        Uses 'actual_date' to find reports released on this day.
        """
        return await self._handle_api_call(
            self.pro.disclosure_date,
            actual_date=date,
            fields="ts_code,ann_date,end_date,actual_date",
        )

    async def get_concept_list(self, src: str = "ts"):
        """Get all concept categories"""
        return await self._handle_api_call(self.pro.concept, src=src)

    async def get_concept_detail_by_id(self, concept_id: str):
        """
        Get all stocks in a specific concept group by concept ID.
        Unlike get_concept_detail(ts_code), this fetches members of a concept.
        """
        return await self._handle_api_call(
            self.pro.concept_detail,
            id=concept_id,
            fields="id,concept_name,ts_code",
        )

    async def get_concept_detail(self, ts_code: str | None):
        """
        Get concepts for a specific stock (e.g. Lithium, Sora, etc.)
        """
        return await self._handle_api_call(
            self.pro.concept_detail,
            ts_code=ts_code,
            fields="id,concept_name",
        )

    async def get_index_daily(
        self,
        ts_code: str | None = None,
        trade_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        """Get index daily data"""
        # Index Daily
        return await self._handle_api_call(
            self.pro.index_daily,
            ts_code=ts_code,
            trade_date=trade_date,
            start_date=start_date,
            end_date=end_date,
            fields="ts_code,trade_date,close,open,high,low,pre_close,change,pct_chg,vol,amount",
        )

    async def get_moneyflow_hsgt(self, trade_date: str | None = None):
        """Get Northbound (HSGT) money flow"""
        df = await self._handle_api_call(
            self.pro.moneyflow_hsgt,
            trade_date=trade_date,
            fields="trade_date,ggt_ss,ggt_sz,hgt,sgt,north_money,south_money",
        )
        if df is not None and not df.empty:
            df = attach_hsgt_column_units(df)
        return df

    async def get_index_dailybasic(self, trade_date: str | None = None, ts_code: str | None = None):
        """Get index daily indicators (PE, PB, etc.)"""
        return await self._handle_api_call(
            self.pro.index_dailybasic,
            trade_date=trade_date,
            ts_code=ts_code,
            fields="ts_code,trade_date,total_mv,float_mv,total_share,float_share,free_share,turnover_rate,turnover_rate_f,pe,pe_ttm,pb",
        )

    async def get_limit_list(self, trade_date: str | None = None):
        """Get daily limit up/down list

        Tushare API (limit_list_d) returns 18 fields (doc_id=298):
        - trade_date: 交易日期
        - ts_code: 股票代码
        - industry: 所属行业
        - name: 股票名称
        - close: 收盘价
        - pct_chg: 涨跌幅
        - amount: 成交额
        - limit_amount: 板上成交金额（仅跌停有）
        - float_mv: 流通市值
        - total_mv: 总市值
        - turnover_ratio: 换手率
        - fd_amount: 封单金额
        - first_time: 首次封板时间
        - last_time: 最后封板时间
        - open_times: 炸板次数（跌停为开板次数）
        - up_stat: 涨停统计（"N/T" 格式：T 天有 N 次涨停）
        - limit_times: 连板数
        - limit: D跌停 U涨停 Z炸板

        Note: amp/fc_ratio/fl_ratio/strth 属于旧 limit_list 接口，limit_list_d 不提供，已永久删除。
        """
        return await self._handle_api_call(
            self.pro.limit_list_d,
            trade_date=trade_date,
            fields="trade_date,ts_code,industry,name,close,pct_chg,amount,limit_amount,float_mv,total_mv,turnover_ratio,fd_amount,first_time,last_time,open_times,up_stat,limit_times,limit",
        )

    async def get_suspend_d(self, trade_date: str | None = None, ts_code: str | None = None):
        """Get daily suspension list"""
        return await self._handle_api_call(
            self.pro.suspend_d,
            trade_date=trade_date,
            ts_code=ts_code,
            suspend_type="S",
            fields="ts_code,trade_date,suspend_timing,suspend_type",
        )

    async def get_margin_detail(self, trade_date: str | None = None, ts_code: str | None = None):
        """Get individual stock margin detail"""

        return await self._handle_api_call(
            self.pro.margin_detail,
            trade_date=trade_date,
            ts_code=ts_code,
            fields="ts_code,trade_date,rzye,rqye,rzmre,rqyl,rzrqye",
        )

    async def get_fina_audit(
        self,
        ts_code: str | None,
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        """Get financial audit opinion"""
        return await self._handle_api_call(
            self.pro.fina_audit,
            ts_code=ts_code,
            start_date=start_date,
            end_date=end_date,
            fields="ts_code,end_date,ann_date,audit_result,audit_agency,audit_sign,audit_fees",
        )

    async def get_forecast(
        self,
        ts_code: str | None = None,
        period: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        ann_date: str | None = None,
    ):
        """Get performance forecast"""
        return await self._handle_api_call(
            self.pro.forecast,
            ts_code=ts_code,
            period=period,
            ann_date=ann_date,
            start_date=start_date,
            end_date=end_date,
            fields="ts_code,ann_date,end_date,type,p_change_min,p_change_max,net_profit_min,net_profit_max",
        )

    async def get_fina_mainbz(
        self,
        ts_code: str | None = None,
        period: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        """Get main business composition"""
        return await self._handle_api_call(
            self.pro.fina_mainbz,
            ts_code=ts_code,
            period=period,
            start_date=start_date,
            end_date=end_date,
            type="P",
            fields="ts_code,end_date,ann_date,bz_item,bz_sales,bz_profit,bz_cost,curr_type,update_flag",
        )

    async def get_pledge_stat(self, ts_code: str | None = None, end_date: str | None = None):
        """Get share pledge statistics"""
        return await self._handle_api_call_paginated(
            self.pro.pledge_stat,
            ts_code=ts_code,
            end_date=end_date,
            fields="ts_code,end_date,pledge_count,unrest_pledge,rest_pledge,total_share,pledge_ratio",
        )

    async def get_pledge_detail(
        self,
        ts_code: str | None = None,
        ann_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        """Get share pledge detail.

        Phase 3B §3.2：股权质押明细，挂 @log_async_operation（由 _handle_api_call 提供）
        + 显式 fields。与 pledge_stat（统计）互补，提供更细粒度的质押信息供 AI 分析。

        DAT-09：fields 改为官方契约 14 字段（doc_id=111）。
        输入参数 ts_code / ann_date / start_date / end_date（公告日期范围）。

        D03-06：全市场单日/区间明细可能超过官方单次上限（约 1000 行），改走分页；
        分页不完整时 ``df.attrs["truncated"] is True``，调用方须记失败且不推进水位。
        """
        return await self._handle_api_call_paginated(
            self.pro.pledge_detail,
            ts_code=ts_code,
            ann_date=ann_date,
            start_date=start_date,
            end_date=end_date,
            fields="ts_code,ann_date,holder_name,pledge_amount,start_date,end_date,is_release,release_date,pledgor,holding_amount,pledged_amount,p_total_ratio,h_total_ratio,is_buyback",
        )

    async def get_share_float(
        self,
        ts_code: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        """Get share float (unlock) data.

        Phase 3D §3.2：限售解禁，挂 @log_async_operation（由 _handle_api_call 提供）
        + 显式 fields。DAT-09：fields 改为官方契约（doc_id=160，含 holder_name/share_type）。

        D03-01：全市场区间查询可能超过单次上限，改走分页；分页不完整时
        ``df.attrs["truncated"] is True``，调用方须记失败且不推进 success 水位。
        """
        return await self._handle_api_call_paginated(
            self.pro.share_float,
            ts_code=ts_code,
            start_date=start_date,
            end_date=end_date,
            fields="ts_code,ann_date,float_date,float_share,float_ratio,holder_name,share_type",
        )

    async def get_stk_holdertrade(
        self,
        ts_code: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        """Get stk_holdertrade (shareholder trade) data.

        Phase 3E §3.2：股东增减持，挂 @log_async_operation（由 _handle_api_call 提供）
        + 显式 fields。返回产业资本（高管/公司）增减持行为数据。

        D03-01：全市场区间查询可能超过单次上限（官方约 3000 行），改走分页；
        分页不完整时 ``df.attrs["truncated"] is True``，调用方须记失败且不推进水位。
        """
        return await self._handle_api_call_paginated(
            self.pro.stk_holdertrade,
            ts_code=ts_code,
            start_date=start_date,
            end_date=end_date,
            fields="ts_code,ann_date,holder_name,holder_type,in_de,change_vol,change_ratio,after_share,after_ratio",
        )

    async def get_index_classify(self, level: str = "L1", src: str = "SW2021"):
        """Get 申万行业分类（index_classify）。

        Phase 3F-1 §4.3.2：申万行业分类（全局快照），挂 @log_async_operation（由 _handle_api_call 提供）
        + 显式 fields。申万行业不加入 TABLE_TO_API_MAP（不参与交易日快照权限裁剪）。

        Args:
            level: 行业级别（L1/L2/L3），默认 L1。
            src: 来源（SW2021 表示 2021 版申万行业分类）。

        Returns:
            DataFrame，包含 index_code/index_name/sw_level/industry_code/industry_name/parent_code/is_sw。
            （level 经 _COLUMN_RENAMES 重命名为 sw_level，R17 迁移 0015）
        """
        return await self._handle_api_call(
            self.pro.index_classify,
            level=level,
            src=src,
            fields="index_code,index_name,level,industry_code,industry_name,parent_code,is_sw",
        )

    async def get_index_member_all(self, l3_code: str | None = None):
        """Get 申万行业成分股（index_member_all）。

        Phase 3F-1 §4.3.2 + DATA-04 L2：申万行业成分股映射，挂 @log_async_operation（由 _handle_api_call 提供）
        + 显式 fields。申万行业不加入 TABLE_TO_API_MAP（不参与交易日快照权限裁剪）。

        DATA-04 L2：按真实输出字段（doc_id=335）请求 —— l1/l2/l3_code + l1/l2/l3_name +
        ts_code + name + in_date/out_date/is_new。旧实现请求了该接口不存在的
        index_code/sw_l1_code 等列（index_classify 口径），导致未正确落库且丢失时间维度。

        Args:
            l3_code: 三级行业代码（如 "850531.SI"）。None 时返回全市场成分股。

        Returns:
            DataFrame，包含 l1_code/l1_name/l2_code/l2_name/l3_code/l3_name/ts_code/name/in_date/out_date/is_new。
        """
        return await self._handle_api_call(
            self.pro.index_member_all,
            l3_code=l3_code,
            fields="l1_code,l1_name,l2_code,l2_name,l3_code,l3_name,ts_code,name,in_date,out_date,is_new",
        )

    async def get_repurchase(
        self,
        ts_code: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        ann_date: str | None = None,
    ):
        """Get share repurchase"""
        return await self._handle_api_call(
            self.pro.repurchase,
            ts_code=ts_code,
            ann_date=ann_date,
            start_date=start_date,
            end_date=end_date,
            fields="ts_code,ann_date,end_date,proc,exp_date,vol,amount,high_limit,low_limit",
        )

    async def get_dividend(
        self,
        ts_code: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        ann_date: str | None = None,
    ):
        """Get dividend history"""

        return await self._handle_api_call(
            self.pro.dividend,
            ts_code=ts_code,
            ann_date=ann_date,
            end_date=end_date,
            fields="ts_code,end_date,ann_date,div_proc,stk_div,stk_bo_rate,stk_co_rate,cash_div,cash_div_tax,record_date,ex_date",
        )

    async def get_shibor(self, start_date: str | None = None, end_date: str | None = None):
        """Get Shibor rates"""
        return await self._handle_api_call(
            self.pro.shibor,
            start_date=start_date,
            end_date=end_date,
            fields="date,on,1w,2w,1m,3m,6m,9m,1y",
        )

    async def get_shibor_lpr(self, start_date: str | None = None, end_date: str | None = None):
        """Get LPR (Loan Prime Rate) data.

        Phase 3G §4.3.4：shibor_lpr API 返回 1 年/5 年 LPR 数据，
        挂 @log_async_operation（由 _handle_api_call 提供）+ 显式 fields。
        LPR 与 shibor 同表存储（shibor_daily），按 date 主键合并。
        """
        return await self._handle_api_call(
            self.pro.shibor_lpr,
            start_date=start_date,
            end_date=end_date,
            fields="date,lpr_1y,lpr_5y",
        )

    async def get_express(
        self,
        ts_code: str | None = None,
        ann_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        """Get express (performance express) data.

        Phase 3G §4.3.4：业绩快报，挂 @log_async_operation（由 _handle_api_call 提供）
        + 显式 fields。早于正式财报 30-60 天公告，AI 可提前反应业绩拐点。
        按 ann_date 增量同步（参考 forecast 模式）。
        """
        return await self._handle_api_call(
            self.pro.express,
            ts_code=ts_code,
            ann_date=ann_date,
            start_date=start_date,
            end_date=end_date,
            fields="ts_code,end_date,ann_date,type,revenue,n_income,total_profit,yoy_sales,yoy_profit,yoy_dedu_np,deduct_profit",
        )

    async def get_top10_holders(
        self,
        ts_code: str | None = None,
        period: str | None = None,
        end_date: str | None = None,
        start_date: str | None = None,
        ann_date: str | None = None,
    ):
        """Get Top 10 Holders

        Args:
            ts_code: TS代码 (required by Tushare API for per-stock queries)
            period: 报告期 (e.g. '20251231'), typically the quarter-end date
        """
        return await self._handle_api_call(
            self.pro.top10_holders,
            ts_code=ts_code,
            period=period,
            ann_date=ann_date,
            start_date=start_date,
            end_date=end_date,
            fields="ts_code,ann_date,end_date,holder_name,hold_amount,hold_ratio,hold_float_ratio,hold_change,holder_type",
        )

    async def get_index_weight(
        self,
        index_code: str | None = None,
        trade_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        """Get Index Component Weights

        D03-01：多年窗口（如中证 1000 三年约 3.6 万行）超过单次上限；
        改走分页，否则倒序返回的最新数月会掩盖历史缺口（R24）。
        """
        return await self._handle_api_call_paginated(
            self.pro.index_weight,
            index_code=index_code,
            trade_date=trade_date,
            start_date=start_date,
            end_date=end_date,
            fields="index_code,con_code,trade_date,weight",
        )

    async def get_stk_holdernumber(
        self,
        ts_code: str | None = None,
        enddate: str | None = None,
        end_date: str | None = None,
        start_date: str | None = None,
        ann_date: str | None = None,
    ):
        """Get Stock Holder Number (Chip Concentration)

        Args:
            enddate: 截止日期/报告期 (e.g. '20251231'), distinct from end_date which is 公告结束日期
        """
        return await self._handle_api_call_paginated(
            self.pro.stk_holdernumber,
            ts_code=ts_code,
            ann_date=ann_date,
            enddate=enddate,
            end_date=end_date,
            start_date=start_date,
            fields="ts_code,end_date,ann_date,holder_num",
        )

    async def get_macro_data(self, api_name: str, start_m: str | None = None, end_m: str | None = None):
        if api_name not in self._MACRO_API_WHITELIST:
            logger.error("[API] Rejected macro API: %s (not in whitelist)", api_name)
            return None
        func = getattr(self.pro, api_name, None)
        if not func:
            logger.error("[API] Macro API not found: %s", api_name)
            return None
        # Defensive: ensure start_m/end_m are YYYYMM strings, not date objects.
        # _handle_api_call formats date/datetime as YYYYMMDD, but macro APIs expect YYYYMM.
        if isinstance(start_m, (datetime.date, datetime.datetime)):
            start_m = f"{start_m.year}{start_m.month:02d}"
        if isinstance(end_m, (datetime.date, datetime.datetime)):
            end_m = f"{end_m.year}{end_m.month:02d}"
        return await self._handle_api_call(func, start_m=start_m, end_m=end_m)

    async def get_cn_gdp(
        self,
        quarter: str | None = None,
        start_q: str | None = None,
        end_q: str | None = None,
    ):
        """Get China GDP data by quarter.

        Phase 2D §3.2.6 v1.10.0 P0-1：cn_gdp API 与 ``get_macro_data(api_name,
        start_m, end_m)`` 的 YYYYMM 参数 schema 不兼容，故新增专用 wrapper。

        D2-06：按官方文档（doc_id=227）对齐入参——cn_gdp 只接受 ``q`` /
        ``start_q`` / ``end_q``（无 ``quarter`` 参数）。传入不存在的 ``quarter``
        会被 Tushare 忽略并返回默认窗口，导致按季度取数静默失效。

        Args:
            quarter: 单季度，格式 "YYYYQN"（如 "2024Q4"），映射为官方 ``q``。
            start_q: 起始季度（含），映射为官方 ``start_q``。
            end_q: 结束季度（含），映射为官方 ``end_q``。

        Returns:
            DataFrame with columns: quarter (renamed to period by _COLUMN_RENAMES),
            gdp, gdp_yoy, pi, pi_yoy, si, si_yoy, ti, ti_yoy。
        """
        if self.pro is None:
            return None
        params: dict[str, typing.Any] = {}
        if quarter:
            params["q"] = quarter
        if start_q:
            params["start_q"] = start_q
        if end_q:
            params["end_q"] = end_q
        return await self._handle_api_call(
            self.pro.cn_gdp,
            fields="quarter,gdp,gdp_yoy,pi,pi_yoy,si,si_yoy,ti,ti_yoy",
            **params,
        )
