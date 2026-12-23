"""回测数据提供器

复刻 DataProcessor.prepare_screening_context() 的历史版本逻辑，
为回测引擎提供完整的策略上下文。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import TYPE_CHECKING, Any

import pandas as pd

from utils.log_decorators import PerfThreshold, log_async_operation
from utils.sanitizers import DataSanitizer
from data.persistence.quality_gate import QualityTier
from data.persistence.daos.screener_dao import _MAX_SCREENING_RANGE_ROWS

# D3-M4: 区间预载行数护栏随真实规模自适应。
# 固定护栏与 A 股扩容后的真实行数（2026 约 5400 存活 × 244 交易日 ≈ 132 万）过于接近，
# 默认 preload_max_days=366 会在 2~3 年内稳定超限并静默降级；故按 count_expected_rows 放大，
# 并对畸形区间（join 爆炸/参数错误）保留绝对上限，避免护栏随错误规模无限膨胀。
_SCREENING_ROWS_SAFETY_FACTOR = 1.5
_SCREENING_MAX_RANGE_ROWS = 5_000_000

# UIR-F11-005 / R21: 区间覆盖**未核实**（日历或轻量覆盖查询失败）的告警前缀。
# 与「无缺口」（无告警）、「真实缺口」（[range_quality_gaps]）、「取消」（抛出）严格区分：
# 未知状态经本信号显式告知，不得因「没查到缺口」而被渲染为「区间无缺口」。
_RANGE_QUALITY_UNVERIFIED_TYPE = "range_quality_coverage_unverified"

if TYPE_CHECKING:
    from data.cache.cache_manager import CacheManager
    from data.data_processor import DataProcessor
    from strategies.utils import StrategyContext

logger = logging.getLogger(__name__)

# UIR-F11-001: 默认回测路径（未注入 data_processor）必须具备的最小历史数据能力。
# 缺失时在引擎运行前明确拒绝，避免策略在历史窗口取数前抛 AttributeError、
# 或（fail_fast=False 时）被吞成「无信号」（R21：能力缺失不得伪装成无匹配）。
_REQUIRED_HISTORY_CAPABILITIES = ("cache", "trade_calendar")


def _tradable_mask(series: pd.Series) -> tuple[pd.Series, int]:
    """005-D05-12：把 ``is_tradable`` 归一为无缺失的布尔掩码（bool/object/float/nullable 混型安全）。

    ``is_tradable`` 由 screener_dao 以 ``CASE WHEN suspend_d 命中 THEN FALSE ELSE TRUE``
    产出，正常路径恒为布尔；非标准构造路径（外部导入 / 测试替身 / 缺 JOIN）可能带入
    ``None`` / ``NaN`` / object 或 float dtype——直接 ``~column`` 会抛 TypeError，用带 NA
    的掩码索引会抛 ``ValueError: Cannot mask with non-boolean array containing NA``。

    空值语义：该口径下「无值」等价于「未命中停牌表」→ 可交易，与
    ``VectorBacktestEngine._enrich_suspend_status`` 的 ``fill_null(True)`` 同源，故按 True
    处理（保留在票池，不静默丢票），并回传缺失行数供调用方留痕。

    Returns:
        (布尔掩码, 缺失值行数)
    """
    boolean_mask = series.astype("boolean")
    missing = int(boolean_mask.isna().sum())
    return boolean_mask.fillna(True).astype(bool), missing


class HistoryDataContext:
    """默认回测路径的最小历史数据上下文（替代实盘 DataProcessor 的数据访问面）。

    仅暴露策略在历史回放中需要的两项只读能力：

    - ``cache``：本地 DAO 访问（行情/辅助表等）；
    - ``trade_calendar``：``TradeCalendarService(cache, None)``（DB + 离线日历两级，
      不引入 live API），由引擎/策略按信号日回溯历史窗口。

    刻意不提供实盘快照与质量等级语义：区间质量门控由 ``_BacktestQualityProxy`` 承担，
    快照类策略也不会被迫走实盘 ``DataProcessor``（UIR-F11-001）。
    """

    def __init__(self, cache: CacheManager, trade_calendar: Any):
        self.cache = cache
        self.trade_calendar = trade_calendar


def _build_history_context(cache: CacheManager, trade_calendar: Any = None) -> HistoryDataContext:
    """为未注入 data_processor 的回测路径构造无网络的历史数据上下文。

    ``TradeCalendarService.__init__`` 仅做依赖注入（无 I/O），故可在 provider 构造期
    安全创建；日历查询本身按需访问本地 DB 与离线日历。
    """
    if trade_calendar is None:
        from data.domain_services.trade_calendar_service import TradeCalendarService

        trade_calendar = TradeCalendarService(cache, None)
    return HistoryDataContext(cache, trade_calendar)


class _BacktestQualityProxy:
    """回测场景下的 DataProcessor 质量代理。

    双职责：
    1. 覆写质量门控字段 `_quality_tier` / `_scan_missing_dates`，让门控评估
       "回测区间"而非"实盘最新数据"（D3-M2）。`_quality_tier` 恒为区间可用数据的
       质量等级（无缺口日为 GOLD）——区间缺口**不降级 tier**（D3-M2 残留修复）：
       缺口日由 build_context 返回空 screening_data → 策略空输出（无信号），
       若聚合降级 BRONZE 会在 `_check_tier` 逐日消费时把整个区间的每一天都拦截。
       `_scan_missing_dates` 以 frozenset 承载缺口日，供 quality_gate._check_tier
       的连续窗口契约消费（D2-9）与 range_quality_gaps 警告展示。
    2. 其余属性/方法经 `__getattr__` 委托给注入的 delegate，保证策略访问
       `context["data_processor"]` 的数据能力不被破坏。delegate 由 provider 装配：
       显式注入时为真实 DataProcessor，未注入时为 `HistoryDataContext`
       （cache + trade_calendar，UIR-F11-001）。

    仅当直接构造且 `delegate=None`（纯质量字段代理）时退化为无数据能力，
    该形态只用于单测断言，生产路径恒有 delegate。

    BT-03 MAJOR-02：区间缺口评估已从 preload_range 拆出为 `evaluate_range_quality`，
    由 preload_range 在**所有路径**（成功预载 / 宽区间跳过 / 预载失败逐日降级）统一调用，
    不再受 preload_max_days 性能护栏约束——宽区间回测亦能识别区间缺口。
    """

    def __init__(
        self,
        delegate: DataProcessor | HistoryDataContext | None = None,
        tier: QualityTier = QualityTier.GOLD,
        missing_dates: frozenset[str] = frozenset(),
    ):
        self._delegate = delegate
        self._quality_tier = int(tier)
        self._scan_missing_dates = missing_dates
        # 对抗检视 A：显式覆写 `_health_cache`，避免 `_check_tier` 在 BRONZE 降级时经
        # `__getattr__` 转发到实盘 delegate，把"实盘最新数据落后天数(lag_days)"误作回测
        # 区间归因——回测归因应仅由上方 `_scan_missing_dates` 报告的区间缺失交易日承载。
        self._health_cache: dict | None = None
        # DS-03: 显式覆写 per-table 等级表为 None，避免 `_check_tier` 经 `__getattr__`
        # 转发到实盘 delegate 的逐表等级——回测信任本代理固定的 `_quality_tier` 定值
        # （GOLD），不依实盘 per-table 质量判级（None ⇒ 非 dict ⇒ 门控回退全局）。
        self._quality_tier_by_table: dict[str, int] | None = None

    def __getattr__(self, name: str) -> Any:
        # 仅当普通实例属性不存在时被调用：委托给 provider 装配的 delegate
        # （真实 processor 或默认最小历史上下文），保持策略的数据访问能力（非质量字段）。
        if self._delegate is not None:
            return getattr(self._delegate, name)
        raise AttributeError(name)


class BacktestDataProvider:
    """
    按交易日提供与 DataProcessor.prepare_screening_context() 等价的历史 context。

    关键设计：
    1. 复刻 DataProcessor.prepare_screening_context() 的完整逻辑
    2. 包含 screening_data, fundamental_screening_data, 辅助表
    3. 设置 is_backtest=True 以触发 AI 的 as-of 安全模式
    4. 可选 disable_ai=True 完全关闭 AI 分析
    """

    def __init__(
        self,
        cache: CacheManager,
        data_processor: DataProcessor | None = None,
        preload_max_days: int = 366,
        trade_calendar: Any = None,
    ):
        self.cache = cache
        self.data_processor = data_processor
        # UIR-F11-001: 未注入 data_processor 的默认路径（UI/独立回测）不再退化为
        # 「无数据能力代理」——以 cache + TradeCalendarService(cache, None) 组装最小
        # 历史上下文，保证 oversold 等依赖 cache/trade_calendar 的可选策略可运行。
        # 显式注入 data_processor 时保持原样（完整数据能力由调用方负责）。
        self._history_context = (
            data_processor if data_processor is not None else _build_history_context(cache, trade_calendar)
        )
        # D3-M2: 恒创建回测区间质量代理，不再因注入 data_processor 而置 None。
        # delegate: 有注入时为真实 processor，无注入时为上述最小历史上下文。
        # preload_range 成功后按区间缺口写入 `_scan_missing_dates`
        # （等级恒 GOLD，缺口不降级，见 preload_range 注释）。
        self._quality_proxy = _BacktestQualityProxy(delegate=self._history_context)
        self._preloaded: dict | None = None
        self.preload_max_days = preload_max_days
        # D3-M4: 本次回测区间预载的降级警告（区间超限 / 范围预载失败 / 护栏超限），
        # 由 engine 在组装 BacktestResult.data_warnings 时并入，让「走了慢路径」在 UI 可见。
        self._range_preload_warnings: list[str] = []
        # D12-001：逐表失败身份。必需表（screening_data / fundamental_screening_data）取数
        # 失败必须与「合法为空」区分：错误文本经本 dict 记入 context["_diagnostics"]
        # ["required_failures"]，由 BacktestStrategyAdapter 转成显式错误（既有失败日通道），
        # 不再被折叠成正常空信号（R21）。按 build_context 调用逐日重置，避免跨日残留。
        self._required_fetch_errors: dict[str, str] = {}
        # D12-001：可选辅助表逐日取数失败只发一次降级告警（去重，避免逐日刷屏）。
        self._aux_failure_warned: set[str] = set()
        # R24 当期近似：回测票池的退市整理期排除口径（is_delisting，见
        # screener_dao._delisting_flag_expr）在区间回放时以**当前**名称/delist_date 快照
        # 参与历史计算，name-history 缺覆盖时可能前视。此处记录本次回测是否在票池内实际
        # 出现过退市标记标的（任一 signal_date 的 screening_data 存在 is_delisting=True）：
        # 仅在近似「已生效」时由 engine 产出 delisting_asof_approximation 告警并在结果中
        # 标注（R24「显式声明并在结果中标注」）。
        self._saw_delisting_flagged = False
        # D12-002 / R21+R24：回测票池的 ST 判定（is_st，见 screener_dao._st_columns_sql）在
        # name-history 无 as-of 覆盖行时为 NULL（未知），不再回退当前名称冒充历史取值。
        # 此处记录本次回测是否出现过「名称来源=当前快照」的行（st_name_source=
        # 'current_snapshot'）：即历史 ST 状态**未知**、无法按 as-of 判定的标的确实存在，
        # 由 engine 在结果中显式声明「历史 ST 判定为当期近似」（R24）。
        self._saw_st_name_fallback = False
        # 005-D05-12：is_tradable 缺失值（None/NaN）累计行数。缺失按「未命中停牌表=
        # 可交易」处理并首次告警留痕，避免「未知」被静默当作可交易或被静默丢票。
        self._unknown_tradable_rows = 0

    @property
    def history_context(self) -> Any:
        """策略可见的历史数据上下文（显式注入的 processor 或默认 cache/calendar 上下文）。"""
        return self._history_context

    @property
    def range_preload_warnings(self) -> list[str]:
        """本次回测区间预载的降级警告（D3-M4），供 engine 并入 BacktestResult.data_warnings。"""
        return self._range_preload_warnings

    @property
    def delisting_flag_seen(self) -> bool:
        """本次回测票池内是否实际出现过退市整理期标记标的（R24 当期近似是否生效）。

        为 True 时 engine 产出 ``delisting_asof_approximation`` 告警，让「退市排除口径为
        当期近似（可能前视）」在回测结果中可见；全程无退市标记标的时为 False，不产生噪音。
        """
        return self._saw_delisting_flagged

    @property
    def st_name_fallback_seen(self) -> bool:
        """本次回测票池内是否存在 as-of ST 状态未知（名称回退当前快照）的标的（D12-002）。

        为 True 时 engine 产出 ``st_asof_approximation`` 告警，让「历史 ST 判定为当期近似
        （name-history 缺覆盖）」在回测结果中可见；全程 name-history 覆盖完整时为 False，
        不产生噪音。
        """
        return self._saw_st_name_fallback

    def validate_history_capabilities(self) -> None:
        """运行前校验历史数据上下文具备策略所需的最小能力（UIR-F11-001）。

        默认路径的上下文恒含 ``cache`` / ``trade_calendar``；显式注入不完整
        processor（缺少其一）时在此明确拒绝，避免策略在历史窗口取数前抛
        AttributeError 或在 ``fail_fast=False`` 下被吞成「无信号」（R21）。
        """
        missing = [
            name for name in _REQUIRED_HISTORY_CAPABILITIES if getattr(self._history_context, name, None) is None
        ]
        if missing:
            raise ValueError(
                "Backtest data context lacks required history capabilities: "
                + ", ".join(missing)
                + ". Inject a complete DataProcessor (cache + trade_calendar), or leave "
                "data_processor=None to use the built-in cache/calendar history context."
            )

    @log_async_operation(threshold_ms=PerfThreshold.DB_BULK_IO)
    async def preload_range(self, start_date: date, end_date: date):
        """一次性预取整个回测区间的各类数据到内存中，提升回测速度"""
        # R24：每次回测（区间预载入口）重置退市标记观测，避免跨多次运行残留旧状态。
        self._saw_delisting_flagged = False
        # D12-002：同上，重置「历史 ST 状态未知」观测。
        self._saw_st_name_fallback = False
        # 每次预载重置区间质量代理与降级警告列表，避免跨多次 preload_range 调用累积旧状态
        # （含区间超限早退路径：无论是否预载，本次评测都以全新状态开始，不残留上次区间判定）。
        self._range_preload_warnings = []
        self._aux_failure_warned = set()
        self._required_fetch_errors = {}
        # 005-D05-12：按回测区间重置 is_tradable 缺失计数，避免 provider 复用时跨回测累计。
        self._unknown_tradable_rows = 0
        self._quality_proxy = _BacktestQualityProxy(delegate=self._history_context)
        # 兼容处理输入参数类型并转为 date 对象
        from datetime import datetime

        def to_date_obj(d):
            if isinstance(d, datetime):
                return d.date()
            if isinstance(d, date):
                return d
            if isinstance(d, str):
                clean_d = d.replace("-", "").strip()
                return datetime.strptime(clean_d, "%Y%m%d").date()  # noqa: DTZ007  归一化后的 YYYYMMDD 业务日期字符串无时区语义
            return d

        try:
            start_date_obj = to_date_obj(start_date)
            end_date_obj = to_date_obj(end_date)
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出数据预加载异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            logger.error(
                "[BacktestDataProvider] Invalid date format for preloading: %s", DataSanitizer.sanitize_error(e)
            )
            self._preloaded = None
            return

        # 增加区间保护，限制最长预加载天数（默认 366，可通过 preload_max_days 配置），
        # 防止大范围数据加载导致 OOM/DB 过载
        days_limit = self.preload_max_days
        if (end_date_obj - start_date_obj).days > days_limit:
            logger.warning(
                "[BacktestDataProvider] Preload range too wide (%s days > %s). "
                "Skipping range preloading to prevent OOM/DB overload. Fallback to daily query.",
                (end_date_obj - start_date_obj).days,
                days_limit,
            )
            # D3-M4: 降级必须可见，写入本 provider 供 engine 并入 BacktestResult.data_warnings
            self._range_preload_warnings.append(
                f"preload_range_too_wide: preload_max_days={days_limit}, "
                f"requested={(end_date_obj - start_date_obj).days} days. Fallback to daily query."
            )
            self._preloaded = None
            # BT-03 MAJOR-02: 跳过预载不等于放弃缺口评估——以轻量 DISTINCT 覆盖查询
            # （与预载 OOM 护栏解耦）独立评估区间缺口，避免宽区间回测静默无缺口告警。
            await self.evaluate_range_quality(start_date_obj, end_date_obj)
            return

        start_str = self._normalize_trade_date(start_date_obj)
        end_str = self._normalize_trade_date(end_date_obj)

        logger.info("[BacktestDataProvider] Preloading range %s to %s...", start_str, end_str)

        # D3-M4: 按区间真实规模计算自适应护栏，传给 screening DAO。
        # 固定护栏与 A 股扩容后的真实行数过近会静默触发降级；count_expected_rows 失败（返回 1，
        # 见 stock_dao）时护栏退化回固定常量，行为与现状一致且安全。
        # 注意：不再预置 expected_rows=1（CodeQL CWE-563 冗余赋值告警），成功路径取下限保护、
        # 异常路径在 except 兜底为 1，使用点前的所有路径均已赋值。
        try:
            expected_rows = await self.cache.stock_dao.count_expected_rows(start_date_obj, end_date_obj) or 1
        except asyncio.CancelledError:
            raise
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出预期行数估算异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            logger.warning(
                "[BacktestDataProvider] Failed to estimate range rows, use default guard: %s",
                DataSanitizer.sanitize_error(e),
            )
            expected_rows = 1
        screening_guard_rows = min(
            max(_MAX_SCREENING_RANGE_ROWS, int(expected_rows * _SCREENING_ROWS_SAFETY_FACTOR)),
            _SCREENING_MAX_RANGE_ROWS,
        )

        self._preloaded = {}

        try:
            # 并行查询所有数据
            results = await asyncio.gather(
                self.cache.screener_dao.get_fundamental_screening_data_range(
                    start_str, end_str, max_rows=screening_guard_rows
                ),
                self.cache.quote_dao.get_northbound_range(start_str, end_str, suppress_errors=False),
                self.cache.market_dao.get_moneyflow_hsgt_range(start_str, end_str, suppress_errors=False),
                self.cache.quote_dao.get_moneyflow_range(start_str, end_str, suppress_errors=False),
                self.cache.quote_dao.get_top_list_range(start_str, end_str, suppress_errors=False),
                self.cache.quote_dao.get_block_trade_range(start_str, end_str, suppress_errors=False),
                return_exceptions=True,
            )
            # DS-05: screening_data 由 fundamental_screening_data 派生（同模板唯差
            # close 条件，SQL 层 close IS NOT NULL ↔ notna() 等价），不再单独跑第二遍
            # 几乎相同的全市场 JOIN（原 gather 双份 150 万行上限 → 收敛为一份）。
            # 派生在 result 异常时原样保留异常，由下方循环统一降级处理。
            # 因 R1（strategies 不得 import data 层）内联同源逻辑，勿单独变更一侧。
            fund_first = results[0]
            if isinstance(fund_first, BaseException) or fund_first is None or fund_first.empty:
                screening_res = fund_first
            elif "close" in fund_first.columns:
                screening_res = fund_first[fund_first["close"].notna()].reset_index(drop=True)
            else:
                screening_res = fund_first
            results = [fund_first, screening_res, *results[1:]]

            keys = [
                "fundamental_screening_data",
                "screening_data",
                "northbound_data",
                "northbound_flow_data",
                "moneyflow_data",
                "top_list",
                "block_trade",
            ]

            for key, res in zip(keys, results, strict=True):
                if isinstance(res, BaseException):
                    if isinstance(res, asyncio.CancelledError):
                        raise res
                    # R9: 异常对象可能携带 Token / 连接串 / PII，日志（普通 message 不经
                    # _SanitizingFormatter 清洗）与降级警告复用同一脱敏文本。
                    sanitized_error = DataSanitizer.sanitize_error(str(res))
                    logger.warning(
                        "[BacktestDataProvider] Range preload failed for %s: %s. Fallback to daily query.",
                        key,
                        sanitized_error,
                    )
                    # D3-M4: 降级必须可见（含护栏超限抛出的 ValueError）
                    self._range_preload_warnings.append(
                        f"range_preload_failed:{key}: {sanitized_error}. Fallback to daily query."
                    )
                    self._preloaded[key] = None
                elif res is not None and not res.empty:
                    df_copy = res.copy()
                    if "trade_date" in df_copy.columns:
                        # 向量化转换并格式化为 YYYYMMDD
                        trade_dates_dt = pd.to_datetime(df_copy["trade_date"], errors="coerce")
                        df_copy["trade_date_str"] = trade_dates_dt.dt.strftime("%Y%m%d").fillna("")
                        # 过滤掉无效或空的交易日期
                        df_copy = df_copy[df_copy["trade_date_str"] != ""].copy()
                        # 按 trade_date_str 进行 groupby 并存储为字典
                        self._preloaded[key] = {date_str: grp for date_str, grp in df_copy.groupby("trade_date_str")}
                    else:
                        self._preloaded[key] = df_copy

                    rows = len(res)
                    logger.info("[BacktestDataProvider] Preloaded %s: %s rows", key, rows)
                else:
                    self._preloaded[key] = {}

            # BT-03 MAJOR-02: 区间缺口评估已拆出为 evaluate_range_quality，成功预载路径
            # 直接以 screening_data 实际覆盖日期键作为 covered（空 dict=全区间缺口亦覆盖）；
            # 非 dict（预载失败为 None）时传 None，交由该方法走轻量覆盖查询。
            screen_pre = self._preloaded.get("screening_data")
            covered_dates = set(screen_pre.keys()) if isinstance(screen_pre, dict) else None
            await self.evaluate_range_quality(start_date_obj, end_date_obj, covered_dates=covered_dates)
        except asyncio.CancelledError:
            raise
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出数据预加载异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            logger.error(
                "[BacktestDataProvider] Failed to preload range: %s", DataSanitizer.sanitize_error(e), exc_info=True
            )
            # D3-M4: 整体预载失败同样可见，供 UI 提示本次回测走了逐日慢路径
            self._range_preload_warnings.append(
                f"range_preload_error: {DataSanitizer.sanitize_error(e)}. Fallback to daily query."
            )
            self._preloaded = None
            # BT-03 MAJOR-02: 整体预载失败（逐日降级）仍以轻量覆盖查询评估区间缺口，
            # 保证失败区间不因未预载而完全丧失缺口可见性。
            await self.evaluate_range_quality(start_date_obj, end_date_obj)

    def clear_preloaded(self) -> None:
        """释放区间预载缓存。

        D05-13：预载数据仅在信号生成阶段（build_context 取数）被消费，此后撮合/绩效
        不再读取；不再需要时立即置空，避免百万行缓存与全区间 quotes/positions 同驻
        内存直至引擎实例回收。
        """
        self._preloaded = None

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def evaluate_range_quality(
        self,
        start_date: date,
        end_date: date,
        *,
        covered_dates: set[str] | None = None,
    ) -> None:
        """评估区间内 screening_data 覆盖的交易日，生成区间缺口告警（BT-03 MAJOR-02）。

        与 preload_range 解耦：在**所有路径**（成功预载 / 宽区间跳过预载 / 整体预载失败）
        统一执行一次「区间全市场交易日全集 − 实际覆盖交易日」求差并写入区间缺口告警，
        使宽区间回测（超过 preload_max_days 而跳过预载）同样能识别区间缺口，不再静默。

        - ``covered_dates``：screening_data 实际覆盖的日期键集合（"YYYYMMDD"）。为 None 时
          退化为一次轻量 ``SELECT DISTINCT trade_date``（daily_quotes），以 O(交易日数) 量级
          独立评估覆盖，与 preload_range 的 OOM 护栏解耦。
        - 交易日历按自然日核对覆盖（D10-002）：区间内存在无法判定开/休的自然日时，
          期望交易日全集本身不完整，写入 ``[range_quality_coverage_unverified]`` 告警
          （R21）后返回，不得把残缺全集与行情覆盖同集误判为「无缺口」。
        - 交易日历查询失败 / 轻量覆盖查询失败时保持默认 GOLD 代理，并写入
          ``[range_quality_coverage_unverified]`` 告警（R21 fail-closed）：覆盖状态**未知**，
          既不得伪装成「无缺口」，也不得伪造成「有缺口」；该信号经 engine 并入
          ``BacktestResult.data_warnings`` → ``quality_json`` → UI 横幅，供用户识别
          「区间质量未核」。``CancelledError`` 仍直接传播，不产生该信号（取消≠未知）。
        - 区间缺口只写入 ``_scan_missing_dates`` 与 ``[range_quality_gaps]`` 告警，恒 GOLD
          （D3-M2 残留修复：聚合降级会把「区间有缺口」放大为「整个区间每天都被拦截」）。
        """
        start_str = self._normalize_trade_date(start_date)
        end_str = self._normalize_trade_date(end_date)

        # 005-D05-12：优先复用注入的交易日历（``BacktestDataProvider(trade_calendar=...)``
        # 或 history_context.trade_calendar），不再无条件自建第二套日历服务——注入方
        # （测试/调用方/生产 processor）可控，且避免同一次回测存在两条日历通路。
        calendar = getattr(self._history_context, "trade_calendar", None)

        from data.domain_services.trade_calendar_service import TradeCalendarService

        try:
            if calendar is None:
                calendar = TradeCalendarService(self.cache, None)
            coverage = await calendar.get_trade_dates_with_coverage(start_date, end_date)
            expected_dates = {d.strftime("%Y%m%d") for d in coverage.dates}
        except asyncio.CancelledError:
            raise
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出交易日历查询异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            logger.warning(
                "[BacktestDataProvider] Range quality evaluation calendar lookup failed, "
                "keep default GOLD quality proxy.",
                exc_info=True,
            )
            # UIR-F11-005 / R21: 日历不可用 → 无法求出期望交易日全集，覆盖状态未知。
            # 未知必须显式可见，不得因「没算出缺口」而被渲染为「区间无缺口」。
            self._range_preload_warnings.append(
                f"[{_RANGE_QUALITY_UNVERIFIED_TYPE}] {start_str}-{end_str}: "
                f"交易日历查询失败（{DataSanitizer.sanitize_error(e)}），无法核对区间覆盖；"
                "区间缺口状态未知（未核实）。"
            )
            return

        if not coverage.complete:
            # D10-002 / R21: 区间内仍有自然日无法判定开/休（日历内部或缺尾端），
            # 期望交易日全集残缺，缺口求差不可信 → 显式标注覆盖未核实。
            unresolved = len(coverage.unresolved_days)
            detail = f"（{unresolved} 个自然日无法判定）" if unresolved else ""
            self._range_preload_warnings.append(
                f"[{_RANGE_QUALITY_UNVERIFIED_TYPE}] {start_str}-{end_str}: "
                f"交易日历自然日覆盖未核实{detail}，区间缺口状态未知（未核实）。"
            )
            return

        if covered_dates is None:
            try:
                covered = await self.cache.quote_dao.get_quote_trade_dates(start_date, end_date)
                covered_dates = {self._to_trade_date_key(d) for d in covered}
            except asyncio.CancelledError:
                raise
            # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出轻量覆盖查询异常. upgrade: 策略层重构时统一走 classify_error.
            except Exception as e:
                logger.warning(
                    "[BacktestDataProvider] Range quality coverage lookup failed, keep default GOLD quality proxy.",
                    exc_info=True,
                )
                # UIR-F11-005 / R21: 覆盖查询失败 → 逐日读取虽可继续，但区间是否有缺口
                # 无从得知；必须随结果/quality_json/UI 横幅保留该「质量未知」信号。
                self._range_preload_warnings.append(
                    f"[{_RANGE_QUALITY_UNVERIFIED_TYPE}] {start_str}-{end_str}: "
                    f"区间覆盖查询失败（{DataSanitizer.sanitize_error(e)}），screening_data 覆盖未核实；"
                    "区间缺口状态未知（未核实）。"
                )
                return

        missing = frozenset(sorted(expected_dates - covered_dates))
        self._quality_proxy = _BacktestQualityProxy(
            delegate=self._history_context,
            tier=QualityTier.GOLD,
            missing_dates=missing,
        )
        if missing:
            # 格式对齐 DataWarning.__str__（[type] start-end: ...），含缺失数量与占比、
            # 前 5 个缺失日（超长截断防撑爆）。
            missing_sorted = sorted(missing)
            sample = ",".join(missing_sorted[:5]) + ("..." if len(missing_sorted) > 5 else "")
            self._range_preload_warnings.append(
                f"[range_quality_gaps] {start_str}-{end_str}: {len(missing)} of {len(expected_dates)} "
                f"trade date(s) missing in screening_data: {sample}"
            )
        logger.info(
            "[BacktestDataProvider] Range quality: %s missing trade date(s) in screening_data → tier %s",
            len(missing),
            QualityTier(self._quality_proxy._quality_tier).name,
        )

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def build_context(
        self,
        trade_date: date,
        *,
        disable_ai: bool = True,
    ) -> StrategyContext:
        """
        构建历史策略上下文。

        必须包含以下字段（与 DataProcessor.prepare_screening_context() 一致）：
        - screening_data: 当日行情数据（已过滤停牌股）
        - fundamental_screening_data: 当日基本面数据
        - trade_date: 交易日期
        - is_backtest: True（触发 AI as-of 模式）
        - _disable_ai: 可选，完全关闭 AI
        - northbound_data, moneyflow_data, top_list, block_trade: 辅助表
        - _diagnostics: 依赖状态追踪

        注意：不能只传 trade_date 和 params，会导致策略依赖检查失败。
        """
        context = await self._build_historical_screening_context(trade_date)
        context["trade_date"] = self._normalize_trade_date(trade_date)
        context["is_backtest"] = True
        if disable_ai:
            context["_disable_ai"] = True
        # 注入 data_processor 以通过质量门控检查
        # PolarsBaseStrategy.filter() 读取 context["data_processor"] 进行 _check_tier，
        # 缺少此键在 STRICT_QUALITY_GATE=true 下会抛 QualityGateError
        # D3-M2: 质量门控口径 = 回测区间数据质量（_quality_proxy，等级恒为区间可用数据的
        # GOLD；区间缺口不降级，缺口日由空 screening_data 自然空输出，缺口信息由
        # `_scan_missing_dates` 承载），不复用实盘最新数据等级（data_processor._quality_tier）——
        # 那会双向错配：实盘落后误杀历史回测、实盘完好漏放区间缺口。代理 __getattr__
        # 委托持有真实 processor，策略对 context processor 的数据访问能力保持可用。
        context["data_processor"] = self._quality_proxy
        return context

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _build_historical_screening_context(
        self,
        trade_date: date,
    ) -> StrategyContext:
        """
        复刻 DataProcessor.prepare_screening_context() 的历史版本。

        步骤：
        1. 获取当日 screening_data（行情）
        2. 获取当日 fundamental_screening_data（基本面）
        3. 过滤停牌股（is_tradable=True）
        4. 加载辅助表（northbound, moneyflow, top_list, block_trade）
        5. 设置 _diagnostics 用于依赖状态追踪
        """
        context: StrategyContext = {}
        diagnostics = {
            "quality_tier": None,
            "trade_date": None,
            "base_complete": False,
            "strategy_ready": False,
            "table_status": {},
            # D12-001 / R21：必需表「取数失败」身份（≠ 合法为空）。由 adapter 转成
            # 显式错误，进入 engine 既有 failed_signal_dates / fail_fast 通道。
            "required_failures": {},
        }
        # 逐日重置上一次 build_context 的失败记录，避免跨日残留（同一 provider 实例复用）。
        self._required_fetch_errors = {}

        trade_date_str = self._normalize_trade_date(trade_date)
        preloaded = getattr(self, "_preloaded", None)

        # 1. 获取当日 screening_data
        if preloaded and "screening_data" in preloaded and preloaded["screening_data"] is not None:
            screening_data = preloaded["screening_data"].get(trade_date_str, pd.DataFrame())
        else:
            screening_data = await self._get_screening_data(trade_date_str)
            self._record_required_failure(diagnostics, "screening_data", screening_data)

        # R24 当期近似：票池内出现退市整理期标记标的（is_delisting=True）时置位，供 engine
        # 在回测结果中标注「退市排除口径为当期近似，name-history 缺覆盖时可能前视」。
        # 在 is_tradable 过滤**之前**检测——退市标记由 SQL 层按 as_of 口径对当日票池全量计算
        # （无论标的是否停牌），故应在原始票池上判定口径是否生效；逐日检测（区间预载与逐日
        # 降级两条路径均经本方法），仅在近似实际生效时告警。
        if (
            screening_data is not None
            and not screening_data.empty
            and "is_delisting" in screening_data.columns
            and bool(screening_data["is_delisting"].astype("boolean").fillna(False).any())
        ):
            self._saw_delisting_flagged = True

        # D12-002 / R21+R24：票池内出现「ST 判定名称来源=当前快照」（st_name_source=
        # 'current_snapshot'）的行，说明该标的 as-of 名称无 name-history 覆盖、历史 ST 状态
        # **未知**——SQL 已返回 is_st=NULL（不得当作非 ST，也不得用当前名称冒充历史取值）。
        # 同样在 is_tradable 过滤前检测：口径生效与标的是否停牌无关；逐日检测（区间预载与
        # 逐日降级两条路径均经本方法）保证单日/预载一致。
        if (
            screening_data is not None
            and not screening_data.empty
            and "st_name_source" in screening_data.columns
            and bool(screening_data["st_name_source"].astype("string").fillna("").eq("current_snapshot").any())
        ):
            self._saw_st_name_fallback = True

        if screening_data is not None and not screening_data.empty and "is_tradable" in screening_data.columns:
            # 005-D05-12：布尔安全过滤（None/NaN/object/float 混型不再抛 TypeError；
            # 缺失按「未命中停牌表=可交易」处理并留痕，不静默丢票）。
            tradable_mask, unknown_tradable = _tradable_mask(screening_data["is_tradable"])
            suspended_count = int((~tradable_mask).sum())
            screening_data = screening_data[tradable_mask].copy()
            if suspended_count > 0:
                diagnostics["suspended_filtered"] = suspended_count
            self._record_unknown_tradable(unknown_tradable)
        elif screening_data is not None and not screening_data.empty and "is_tradable" not in screening_data.columns:
            logger.warning(
                "[BacktestDataProvider] is_tradable column missing from screening_data; "
                "suspended stocks will NOT be filtered"
            )

        context["screening_data"] = screening_data
        diagnostics["trade_date"] = trade_date_str

        base_complete = screening_data is not None and not screening_data.empty
        diagnostics["base_complete"] = base_complete

        # 2. 获取当日 fundamental_screening_data
        if (
            preloaded
            and "fundamental_screening_data" in preloaded
            and preloaded["fundamental_screening_data"] is not None
        ):
            fundamental_data = preloaded["fundamental_screening_data"].get(trade_date_str, pd.DataFrame())
        else:
            fundamental_data = await self._get_fundamental_screening_data(trade_date_str)
            self._record_required_failure(diagnostics, "fundamental_screening_data", fundamental_data)

        if fundamental_data is not None and not fundamental_data.empty:
            if "is_tradable" in fundamental_data.columns:
                # 005-D05-12：同 screening_data 的布尔安全过滤，避免空值/浮点 dtype 崩溃。
                tradable_mask, unknown_tradable = _tradable_mask(fundamental_data["is_tradable"])
                fundamental_data = fundamental_data[tradable_mask].copy()
                self._record_unknown_tradable(unknown_tradable)
            context["fundamental_screening_data"] = fundamental_data
            diagnostics["table_status"]["fundamental_screening_data"] = {
                "ready": not fundamental_data.empty,
                "rows": len(fundamental_data),
            }
        else:
            diagnostics["table_status"]["fundamental_screening_data"] = {"ready": False, "rows": 0}

        diagnostics["table_status"]["screening_data"] = {
            "ready": base_complete,
            "rows": len(screening_data) if screening_data is not None else 0,
        }

        # 3. 加载辅助表
        auxiliary_tables = {
            "northbound_data": self.cache.quote_dao.get_northbound,
            "northbound_flow_data": self.cache.market_dao.get_moneyflow_hsgt,
            "moneyflow_data": self.cache.quote_dao.get_moneyflow,
            "top_list": self.cache.quote_dao.get_top_list,
            "block_trade": self.cache.quote_dao.get_block_trade,
        }

        all_aux_ready = True
        for key, fetch_func in auxiliary_tables.items():
            try:
                if preloaded and key in preloaded and preloaded[key] is not None:
                    data = preloaded[key].get(trade_date_str, pd.DataFrame())
                else:
                    # D12-001 / R21：回测路径要求取数失败传播，不得被 BaseDao 默认
                    # suppress_errors=True 吞成空表——「DB 失败」与「合法稀疏空日」必须可区分。
                    data = await fetch_func(trade_date=trade_date_str, suppress_errors=False)

                if data is not None:
                    context[key] = data
                    is_empty = hasattr(data, "empty") and data.empty
                    diagnostics["table_status"][key] = {"ready": True, "rows": len(data) if not is_empty else 0}
                else:
                    diagnostics["table_status"][key] = {"ready": False, "rows": 0, "failed": True}
                    all_aux_ready = False
                    self._record_aux_failure(key, "data unavailable (query returned None)")
            # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出历史筛选上下文构建异常. upgrade: 策略层重构时统一走 classify_error.
            except Exception as e:
                sanitized_msg = DataSanitizer.sanitize_error(e)
                logger.warning("[BacktestDataProvider] Failed to fetch %s: %s", key, sanitized_msg)
                diagnostics["table_status"][key] = {
                    "ready": False,
                    "rows": 0,
                    "error": sanitized_msg,
                    "failed": True,
                }
                all_aux_ready = False
                self._record_aux_failure(key, sanitized_msg)

        diagnostics["strategy_ready"] = base_complete and all_aux_ready
        context["_diagnostics"] = diagnostics

        return context

    def _record_required_failure(self, diagnostics: dict, key: str, data: pd.DataFrame | None) -> None:
        """D12-001 / R21：记录必需表取数失败身份（仅失败，不含合法为空）。

        ``data is None`` 表示查询抛错（错误文本由 ``_get_*`` 写入
        ``_required_fetch_errors``）或返回 None——两者都不等于「当日无数据」，
        必须保留为失败，交由 adapter 产出显式错误而非空信号。
        """
        error = self._required_fetch_errors.get(key)
        if error is None and data is None:
            error = "data unavailable (query returned None)"
        if error is not None:
            diagnostics["required_failures"][key] = error

    def _record_aux_failure(self, key: str, error: str) -> None:
        """D12-001：可选辅助表取数失败并入既有降级告警通道（逐表去重）。

        失败 ≠ 合法稀疏空日：空表不进入本方法，故不会把龙虎榜等低频表的正常空值
        升级为质量告警。告警经 ``range_preload_warnings`` 由 engine 并入
        ``BacktestResult.data_warnings``，保留表名与原因。

        005-D05-05 / R21：本路径意味着「区间预载失败后逐日兜底查询也失败」，该辅助表
        整段不可用、本次回测缺失该维度数据，属**已知不可信**。故使用
        ``[aux_table_fetch_failed]`` 前缀（归 data_quality → UI 判 unreliable），不再
        复用 ``range_preload_failed``（预载阶段慢路径，仅提示），否则该缺陷会被渲染为
        「无问题」（R21 BT-03）。
        """
        if key in self._aux_failure_warned:
            return
        self._aux_failure_warned.add(key)
        self._range_preload_warnings.append(
            f"[aux_table_fetch_failed] {key}: {error}. Daily fetch failed; table unavailable."
        )

    def _record_unknown_tradable(self, missing: int) -> None:
        """005-D05-12：``is_tradable`` 缺失行留痕（首次命中告警，避免逐日刷屏）。

        缺失值按「未命中停牌表 = 可交易」处理（不据此剔除标的），但必须可见——该列在
        正常 SQL 口径下恒为布尔，出现缺失说明数据构造路径偏离标准口径，需人工核查。
        逐日累计总行数，供同一回测区间的事后核对。
        """
        if missing <= 0:
            return
        if self._unknown_tradable_rows == 0:
            logger.warning(
                "[BacktestDataProvider] is_tradable 含 %d 个缺失值（None/NaN），"
                "已按「未命中停牌表=可交易」处理（不据此剔除标的）；请核查该列数据构造路径。",
                missing,
            )
        self._unknown_tradable_rows += missing

    @property
    def unknown_tradable_rows(self) -> int:
        """005-D05-12 / R21：本次回测区间内 ``is_tradable`` 缺失（None/NA）的累计行数。

        缺失按「未命中停牌表=可交易」放行属已知不可信信号；engine 据此产出结果级
        ``tradable_flag_unknown`` 告警，确保该信号在持久化边界不丢失（BT-03）。
        """
        return self._unknown_tradable_rows

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _get_screening_data(self, trade_date: str) -> pd.DataFrame | None:
        """
        获取当日 screening_data（行情数据）。

        使用 ScreenerDao.get_screening_data() 标准 SQL，确保：
        1. 包含 turnover_rate, pe_ttm, pb, total_mv 等完整字段
        2. 按 as_of 时点 PIT 存活判定过滤（stock_alive_condition：退市日晚于 as_of 的股票
           在 as_of 时可见，避免生存者偏差；DAT-01）
        3. 过滤当时未上市股票 (list_date <= trade_date)
        4. 包含 is_tradable 字段（来自 suspend_d 表）
        5. 财报数据满足 ann_date <= trade_date 约束

        这与 DataProcessor.prepare_screening_context() 的实盘路径完全一致。
        """
        try:
            if self.data_processor is not None:
                return await self.data_processor.get_screening_data(trade_date)
            return await self.cache.screener_dao.get_screening_data(trade_date)
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出筛选数据获取异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            sanitized_msg = DataSanitizer.sanitize_error(e)
            logger.warning(
                "[BacktestDataProvider] Failed to get screening_data for %s: %s",
                trade_date,
                sanitized_msg,
            )
            # D12-001 / R21：保留失败原因，供 _build_historical_screening_context
            # 写入 required_failures（失败不得折叠成空表）。
            self._required_fetch_errors["screening_data"] = sanitized_msg
            return None

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def _get_fundamental_screening_data(self, trade_date: str) -> pd.DataFrame | None:
        """
        获取当日 fundamental_screening_data（基本面数据）。

        使用 ScreenerDao.get_fundamental_screening_data() 标准 SQL，确保：
        1. 包含 roe, or_yoy, netprofit_yoy, grossprofit_margin, debt_to_assets 等字段
        2. 财报数据满足 ann_date <= trade_date 约束（防止未来函数）
        3. 使用 ROW_NUMBER() 窗口函数获取最新一期财报

        这与 DataProcessor.prepare_screening_context() 的实盘路径完全一致。
        """
        try:
            if self.data_processor is not None:
                return await self.data_processor.get_fundamental_screening_data(trade_date)
            return await self.cache.screener_dao.get_fundamental_screening_data(trade_date)
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出基本面筛选数据获取异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            sanitized_msg = DataSanitizer.sanitize_error(e)
            logger.warning(
                "[BacktestDataProvider] Failed to get fundamental_data for %s: %s",
                trade_date,
                sanitized_msg,
            )
            self._required_fetch_errors["fundamental_screening_data"] = sanitized_msg
            return None

    @staticmethod
    def _normalize_trade_date(value: date | str) -> str:
        if isinstance(value, date):
            return value.strftime("%Y%m%d")
        if isinstance(value, str):
            return value
        return str(value)

    @staticmethod
    def _to_trade_date_key(value: date | str) -> str:
        """将 trade_date 值归一化为 "YYYYMMDD" 键（轻量覆盖查询返回 date/Timestamp/str 混型）。"""
        if isinstance(value, str):
            return value.replace("-", "").strip()
        return value.strftime("%Y%m%d")

    @log_async_operation(threshold_ms=PerfThreshold.DB_SINGLE_QUERY)
    async def get_stock_meta(self) -> dict[str, dict]:
        """BT-002: 加载 stock_basic 元数据，包含 delist_date 字段。

        用于 PortfolioSimulator 区分退市与临时停牌：
        - delist_date 非空且 exec_date >= delist_date → 退市，按最后已知价清算
        - delist_date 为空或 exec_date < delist_date → 临时停牌，保留持仓

        Returns:
            {ts_code: {"delist_date": date | None}}
        """
        try:
            stock_basic_df = await self.cache.stock_dao.get_stock_basic()
        # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出股票元数据获取异常. upgrade: 策略层重构时统一走 classify_error.
        except Exception as e:
            logger.warning(
                "[BacktestDataProvider] Failed to load stock_basic for stock_meta: %s", DataSanitizer.sanitize_error(e)
            )
            return {}

        if stock_basic_df is None or stock_basic_df.empty:
            return {}

        meta: dict[str, dict] = {}
        for row in stock_basic_df.itertuples(index=False):
            ts_code = getattr(row, "ts_code", None)
            if ts_code is None:
                continue
            delist_date = getattr(row, "delist_date", None)
            # pandas 可能返回 Timestamp/NaT/None，统一转换为 date | None
            if delist_date is None or pd.isna(delist_date):
                delist_date = None
            elif hasattr(delist_date, "date"):
                delist_date = delist_date.date()
            meta[ts_code] = {"delist_date": delist_date}
        return meta
