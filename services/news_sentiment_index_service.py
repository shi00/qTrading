"""新闻情绪指数聚合服务（N5-2，提案 §10；输出仅展示，ADR-0008）。

单股/市场日度情绪指数：

    S = Σ(score_i × conf_i × w_src) / Σ(conf_i × w_src)

- 来源权重：巨潮公告 1.5 / 新浪个股 1.0 / 快讯 0.8（未知源 1.0）；
- 只统计 ``sentiment_score`` ∈ [-1, 1] 且 ``sentiment_conf`` ∈ [0, 1] 的新闻（非有限
  或越界一律不参与分子分母，R21）；不可用行按原因分桶（D07-10 收尾）：字段缺失
  （``None``，尚未完成打分）→ 按交易日计入 ``unscored_count``；非有限数值（NaN/±Inf）
  或越界（异常模型输出/脏数据）→ 计入 ``invalid_count``，两者互不折算；当日无可用新闻
  指数为 ``None``（R21，不画成 0）；分母 Σ(conf×w)=0（conf 全 0）→ ``None``；
- 交易日归属（R24 时点正确性）：先按发布时间 → 所属交易日（收盘后 / 非交易日
  归次一交易日，CST 15:00 收盘线），再按交易日聚合；禁止用自然日历日直接归组；
- 盘中实时：对「as_of 所属交易日」桶内行按 0.5^(Δt/4h) 衰减（Δt = as_of − 发布
  时刻，CST；发布早于当日开盘则从开盘起算，见 :data:`MARKET_OPEN`）；历史交易日桶
  不衰减（历史指数不随查询时间漂移）；
- 市场级：``【市场】`` 前缀新闻单独聚合，与个股桶互斥。

分层：services → data（CacheManager / TradeCalendarService / news_match）合法依赖；
输出仅用于展示（K 线情绪柱 / 洞察面板），选股/策略模块不得读取（N3-7 守护）。
"""

from __future__ import annotations

import datetime
import logging
import math
import threading
from collections import defaultdict
from dataclasses import dataclass

import pandas as pd

from data.cache.cache_manager import CacheManager
from data.domain_services.trade_calendar_service import TradeCalendarService
from data.news_match import match_news_to_stock
from utils.singleton_registry import register_singleton
from utils.time_utils import CST_TZ, from_utc_to_cst, get_now, to_utc_for_db

logger = logging.getLogger(__name__)

# 收盘线（CST）：15:00 及以后发布的新闻归次一交易日（R24，提案 §10）。
NEWS_DAY_CUTOFF = datetime.time(15, 0)

# 来源权重（提案 §10）：巨潮公告 1.5 / 新浪个股 1.0 / 快讯 0.8；
# 未知源（含存量 source_kind IS NULL 行）按 1.0 计。
SOURCE_WEIGHTS: dict[str, float] = {"announcement": 1.5, "news": 1.0, "telegraph": 0.8}
_UNKNOWN_SOURCE_WEIGHT = 1.0

# 盘中实时衰减半衰期（小时，提案 §10「约 4 小时」）。
HALF_LIFE_HOURS = 4.0

# 开盘线（CST 09:30 连续竞价开盘）：开盘前（含周末/长假休市期）发布且归属当日的新闻
# 在开盘时一次性进入当日情绪，衰减从该时刻起算，而非从发布时刻跨休市期累计
# （否则长假后 Δt 可达 240h+，0.5^(240/4)≈1e-18 使节前公告权重实质归零）。
MARKET_OPEN = datetime.time(9, 30)

# 情绪分 / 置信度合法域：scorer 产出 score = p(利好) − p(利空) ∈ [-1, 1]、
# confidence = max(p) ∈ [0, 1]；越界值进入分母 Σ(conf×w) 会相消（负 conf）或放大
# 指数（越界 score），一律排除并计入覆盖缺口（R21）。
SCORE_MIN, SCORE_MAX = -1.0, 1.0
CONF_MIN, CONF_MAX = 0.0, 1.0

# 「样本不足」阈值：当日参与聚合条数 < 3 时标记（提案 §10）。
MIN_SAMPLE_COUNT = 3

# 市场级（宏观/大盘）新闻前缀：单独聚合，与个股桶互斥（提案 §10）。
MARKET_SCOPE_PREFIX = "【市场】"

# 个股快讯匹配预筛上限 / 市场级快讯窗口读取上限。
_TELEGRAPH_LIMIT = 500
_MARKET_LIMIT = 1000

# 交易日历查询缓冲：向后多取 20 天（收盘后新闻归属次一交易日需未来日历；
# A 股春节连休可达 11 个自然日，10 天会在节前收盘后无法归属到节后首个交易日），
# 向前按 days×2+15 自然日取（覆盖长假 + 保证 days 个历史交易日）。
_FORWARD_CALENDAR_DAYS = 20


class NewsCalendarWindowUncoveredError(RuntimeError):
    """交易日历未覆盖新闻窗口可归属的下一交易日（RS-F03）。

    调用方必须显式呈现「暂不可用 / 降级」，不得把「未覆盖」当作「无新闻」，
    也不得为缺失交易日伪造 0 指数。
    """


@dataclass(frozen=True)
class DailySentimentPoint:
    """单交易日情绪指数点（R21：index=None 表示当日无可用新闻，不是 0）。

    ``truncated``（D5-05）：当日样本来自命中查询硬上限的快讯窗口，样本可能不完整；
    消费方须显式呈现"覆盖被截断"，不得按完整样本解读（R21：不伪装完整）。

    ``unscored_count``（D5-03 / D07-10）：当日归属但 ``sentiment_score`` /
    ``sentiment_conf`` **字段缺失**（``None``，尚未完成情绪打分的文档）的数量；聚合层
    已排除，消费方须如实呈现「有文档但未评分」，不得把缺失指数伪装成「无新闻」。

    ``invalid_count``（D07-10 收尾）：当日归属但情绪分/置信度**非有限**（NaN/±Inf）
    或**越界**（score ∉ [-1, 1]、conf ∉ [0, 1]）的文档数量——异常模型输出或脏数据，
    需人工/重算关注，与「尚未评分」不是同一口径，禁止互相折算。

    两类计数均不参与分子分母，``index=None`` 的判定与既有语义保持不变。
    """

    trade_date: datetime.date
    index: float | None
    sample_count: int
    sample_insufficient: bool
    truncated: bool = False
    unscored_count: int = 0
    invalid_count: int = 0


def _is_finite_number(value: object) -> bool:
    """有限数值判定（None/bool/NaN/Inf/非数值 → False，R21 缺失不计入）。"""
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))  # type: ignore[arg-type]  # 外层 try 已兜 TypeError，object→float 运行时安全
    except (TypeError, ValueError):
        return False


def _as_cst(moment: datetime.datetime) -> datetime.datetime:
    """统一为 CST aware（D07-05：as_of 时区归一，禁止按 UTC 日期取交易日）。

    - aware 输入按其自有时区换算到 CST（传入 UTC-aware as_of 时，交易日/窗口锚点必须
      取 CST 日期，否则跨日界会错位 1 天）；
    - naive 输入按项目既有约定归属 CST（``to_utc_for_db`` / ``from_utc_to_cst`` 的 naive
      语义即为 CST），**不得**静默当作 UTC——那会整体偏移 8 小时。
    """
    if moment.tzinfo is None:
        return moment.replace(tzinfo=CST_TZ)
    return moment.astimezone(CST_TZ)


def _validated_sentiment(score: object, conf: object) -> tuple[float, float] | None:
    """有限且在合法域内 → ``(score, conf)``；否则 ``None``（R21：不计入指数）。

    合法域 = score ∈ [-1, 1] 且 conf ∈ [0, 1]。负 conf 使分母 Σ(conf×w) 相消乃至
    为负，指数可越界/翻转符号；越界 score 直接放大指数。此类值只能来自脏数据或
    异常模型输出，按不可用处理并计入 ``invalid_count``（不静默丢弃、不填占位值）；
    字段缺失（``None``）由调用方另计 ``unscored_count``，两者不混同。
    """
    if not _is_finite_number(score) or not _is_finite_number(conf):
        return None
    score_f = float(score)  # type: ignore[arg-type]  # _is_finite_number 已确认 float() 可行，pyright 无法跨函数收窄
    conf_f = float(conf)  # type: ignore[arg-type]  # 同上
    if not (SCORE_MIN <= score_f <= SCORE_MAX and CONF_MIN <= conf_f <= CONF_MAX):
        return None
    return score_f, conf_f


def assign_trade_day(
    publish_time_utc_naive: datetime.datetime | None,
    trade_days: list[datetime.date] | tuple[datetime.date, ...] | set[datetime.date],
) -> datetime.date | None:
    """新闻发布时刻 → 所属交易日（R24 时点正确性，提案 §10；纯函数）。

    规则（CST 视角）：
    - < 15:00 且当日为交易日 → 当日；
    - ≥ 15:00 或当日非交易日（周末/节假日）→ 次一交易日；
    - 日历不可得（trade_days 未覆盖该日期及其后续）→ ``None``（调用方丢弃，不猜测）。

    Args:
        publish_time_utc_naive: 入库时点（UTC tz-naive，与 market_news.publish_time
            一致）；aware datetime 亦接受（按其自身时区换算）。
        trade_days: 升序交易日列表（含去重即可，函数内部排序去重），由调用方
            一次性取自 TradeCalendarService（DB → API → 离线兜底链）。
    """
    if publish_time_utc_naive is None:
        return None
    publish_cst = from_utc_to_cst(publish_time_utc_naive)
    if publish_cst is None:
        return None
    day = publish_cst.date()
    ordered = sorted(set(trade_days))
    if publish_cst.time() < NEWS_DAY_CUTOFF and day in set(ordered):
        return day
    return next((d for d in ordered if d > day), None)


def _decay_weight(
    publish_cst: datetime.datetime, as_of_cst: datetime.datetime, *, floor_cst: datetime.datetime
) -> float:
    """盘中实时衰减权重：0.5^(Δt / 半衰期)，Δt = as_of − max(发布, floor)（CST，小时）。

    ``floor_cst`` 为当日 :data:`MARKET_OPEN`：开盘前（含周末/长假休市期）发布、归属当日
    的新闻在开盘时同时进入当日情绪，按发布时刻起算会把休市时长计入 Δt（长假可达
    240h+，权重 ≈1e-18 实质归零），节后首日指数因此只剩当日盘中新闻而失真。Δt 取下界
    0（as_of 早于开盘时按无衰减计），权重上界仍为来源权重，不抬高任何来源。
    """
    delta_hours = max(0.0, (as_of_cst - max(publish_cst, floor_cst)).total_seconds() / 3600.0)
    return 0.5 ** (delta_hours / HALF_LIFE_HOURS)


def aggregate_daily(
    rows: list[dict],
    trade_days: list[datetime.date] | tuple[datetime.date, ...] | set[datetime.date],
    *,
    as_of: datetime.datetime | None = None,
    days: int = 7,
    truncated: bool = False,
) -> list[DailySentimentPoint]:
    """按交易日聚合日度情绪指数（提案 §10；纯函数，无 IO）。

    Args:
        rows: 每项含 ``publish_time``（UTC tz-naive datetime）、``sentiment_score``、
            ``sentiment_conf``、``source_kind``（可空）。
        trade_days: 覆盖查询窗口（含未来缓冲）的交易日列表。
        as_of: 实时锚点（aware 时区任意，统一换算到 CST；naive 按 CST 解释，见
            :func:`_as_cst`）。None = 历史模式
            （不衰减、不剔除未来行，输出取 trade_days 尾部 days 个）。
        days: 输出的历史交易日个数。

    聚合口径：
    - 只统计 score ∈ [-1, 1] 且 conf ∈ [0, 1] 的行（R21：不可用行不计入、不伪装）；
      不可用行按原因分桶（D07-10 收尾）：字段缺失（``None``，尚未打分）→
      ``unscored_count``；非有限/越界（异常模型输出）→ ``invalid_count``，两者
      互不折算、均如实暴露覆盖缺口；
    - S = Σ(score×conf×w)/Σ(conf×w)；n=0 或分母 ≤ 0（conf 全 0）→ index=None；
    - n < 3 标 ``sample_insufficient``（index 仍给出，展示层标注样本不足）；
    - 归属（R24）：:func:`assign_trade_day`；日历不可得的行丢弃（debug 记数）；
    - 衰减：仅 as_of 提供时，对 as_of 所属交易日桶内行乘 0.5^(Δt/4h)，Δt =
      as_of − max(发布, 当日 :data:`MARKET_OPEN`)（休市期信息在开盘时一次性计入
      当日，不跨休市期累计衰减）；发布时刻晚于 as_of 的行（时钟偏移）剔除；
      其余（历史）桶不衰减；
    - 输出 = 最后 days 个 ≤ as_of 日的交易日（无数据日填充 index=None）+
      归属到未来交易日且存在文档的尾部桶（收盘后新闻，含仅有未评分/异常文档的
      交易日，R21/R24）。
    """
    ordered = sorted(set(trade_days))
    if not ordered:
        return []

    as_of_cst: datetime.datetime | None = None
    anchor_day: datetime.date | None = None
    anchor_open_cst: datetime.datetime | None = None
    if as_of is not None:
        # D07-05：统一归一为 CST aware，as_of_date / anchor_day 才按 CST 交易日取（UTC-aware
        # 输入跨日界时旧实现用 UTC 日期，交易日错位 1 天）；naive 按 CST 解释（既有约定）。
        as_of_cst = _as_cst(as_of)
        anchor_day = assign_trade_day(to_utc_for_db(as_of_cst), ordered)
        if anchor_day is not None:
            anchor_open_cst = datetime.datetime.combine(anchor_day, MARKET_OPEN, tzinfo=CST_TZ)

    # 桶：trade_date -> [(score, conf, 有效权重)]；不可用行按原因分日计数
    # （D5-03 / D07-10 收尾：缺失 = 尚未评分，非有限/越界 = 异常模型输出，不混计）。
    buckets: dict[datetime.date, list[tuple[float, float, float]]] = defaultdict(list)
    unscored_counts: dict[datetime.date, int] = defaultdict(int)
    invalid_counts: dict[datetime.date, int] = defaultdict(int)
    dropped_unassigned = 0
    for row in rows:
        publish_utc = row.get("publish_time")
        publish_cst = from_utc_to_cst(publish_utc) if publish_utc is not None else None
        if publish_cst is None:
            dropped_unassigned += 1
            continue
        if as_of_cst is not None and publish_cst > as_of_cst:
            continue  # 发布时刻晚于 as_of（时钟偏移）→ 剔除，防未来信息泄漏
        assigned = assign_trade_day(publish_utc, ordered)
        if assigned is None:
            dropped_unassigned += 1
            continue
        score_raw = row.get("sentiment_score")
        conf_raw = row.get("sentiment_conf")
        sentiment = _validated_sentiment(score_raw, conf_raw)
        if sentiment is None:
            # R21：不计入指数，但按原因如实计入覆盖缺口（不静默丢弃、不填占位值）。
            if score_raw is None or conf_raw is None:
                unscored_counts[assigned] += 1  # 字段缺失：等待打分管线
            else:
                invalid_counts[assigned] += 1  # 非有限/越界：异常模型输出
            continue
        weight = SOURCE_WEIGHTS.get(row.get("source_kind") or "", _UNKNOWN_SOURCE_WEIGHT)
        if anchor_open_cst is not None and as_of_cst is not None and assigned == anchor_day:
            weight *= _decay_weight(publish_cst, as_of_cst, floor_cst=anchor_open_cst)
        buckets[assigned].append((sentiment[0], sentiment[1], weight))

    if dropped_unassigned:
        logger.debug(
            "[NewsSentimentIndex] %s rows dropped: trade day unassignable (calendar gap).",
            dropped_unassigned,
        )

    # 输出日期序列：历史（≤ as_of 日，含无数据日填 None）+ 未来尾部有文档的桶
    # （已评分桶 ∪ 仅未评分桶 ∪ 仅异常桶：盘后未评分/异常公告不得因 index 缺失而从
    # 结果中消失，R21）
    as_of_date = as_of_cst.date() if as_of_cst is not None else ordered[-1]
    history = [d for d in ordered if d <= as_of_date][-days:] if days > 0 else []
    future = sorted(d for d in ({*buckets} | {*unscored_counts} | {*invalid_counts}) if d > as_of_date)
    output_dates = list(dict.fromkeys(history + future))

    points: list[DailySentimentPoint] = []
    for day in output_dates:
        samples = buckets.get(day, [])
        n = len(samples)
        denom = sum(conf * w for _, conf, w in samples)
        index: float | None = None
        if n > 0 and denom > 0.0 and math.isfinite(denom):
            raw = sum(score * conf * w for score, conf, w in samples) / denom
            if math.isfinite(raw):
                index = raw
        points.append(
            DailySentimentPoint(
                trade_date=day,
                index=index,
                sample_count=n,
                sample_insufficient=index is not None and n < MIN_SAMPLE_COUNT,
                truncated=truncated,
                unscored_count=unscored_counts.get(day, 0),
                invalid_count=invalid_counts.get(day, 0),
            )
        )
    return points


def _is_market_scope_row(row: dict) -> bool:
    """``【市场】`` 前缀判定（提案 §10 市场级口径；content 去首部空白后前缀匹配）。"""
    content = row.get("content") or ""
    return content.lstrip().startswith(MARKET_SCOPE_PREFIX)


def _finite_or_none(value: object) -> float | None:
    """DataFrame 数值 → 有限 float 或 None（NaN/Inf/非数值 → None，R21）。"""
    if not _is_finite_number(value):
        return None
    return float(value)  # type: ignore[arg-type]  # _is_finite_number 已确认 float(value) 可行，pyright 无法跨函数收窄


def _df_to_scored_rows(df: pd.DataFrame | None) -> list[dict]:
    """DAO 返回的 market_news DataFrame → 聚合输入行（统一类型，NaT/NaN → None）。"""
    if df is None or df.empty:
        return []
    out: list[dict] = []
    for _, r in df.iterrows():
        publish_time = r.get("publish_time")
        if publish_time is not None and pd.isna(publish_time):
            publish_time = None
        title = r.get("title")
        content = r.get("content")
        if title is not None and pd.isna(title):
            title = None  # NaN 是 truthy，混入匹配文本会成为字面 "nan"
        if content is not None and pd.isna(content):
            content = None
        out.append(
            {
                "publish_time": publish_time,
                "sentiment_score": _finite_or_none(r.get("sentiment_score")),
                "sentiment_conf": _finite_or_none(r.get("sentiment_conf")),
                "source_kind": r.get("source_kind"),
                "title": title,
                "content": content,
            }
        )
    return out


@register_singleton
class NewsSentimentIndexService:
    """新闻情绪指数服务（N5-2）：个股/市场日度情绪指数（仅展示，ADR-0008）。

    无共享可变状态（每次查询独立取数 + 纯函数聚合），单例仅为复用依赖句柄。
    """

    _instance = None
    _initialized = False
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(
        self,
        cache: CacheManager | None = None,
        trade_calendar: TradeCalendarService | None = None,
    ):
        # CON-01: double-checked locking（同其他注册单例，初始化整体移入锁内）。
        if getattr(self, "_initialized", False):
            return
        with self._lock:
            if getattr(self, "_initialized", False):
                return
            self._cache = cache if cache is not None else CacheManager()
            self._calendar = trade_calendar
            self._initialized = True

    @classmethod
    def _reset_singleton(cls):
        """Reset singleton for testing only. NEVER call in production."""
        with cls._lock:
            cls._instance = None
            cls._initialized = False

    def _get_calendar(self) -> TradeCalendarService:
        """交易日历（DB → Tushare → 离线兜底链）；惰性构造，支持测试注入。"""
        if self._calendar is None:
            self._calendar = TradeCalendarService(self._cache)
        return self._calendar

    async def _load_window(
        self,
        now_cst: datetime.datetime,
        days: int,
    ) -> tuple[list[datetime.date], datetime.datetime | None, datetime.datetime | None]:
        """查询窗口：交易日列表（含未来缓冲）+ 新闻取数窗口（UTC naive 边界）。

        ``now_cst`` 入口统一归一为 CST aware（D07-05）：日历窗口日期、锚点交易日与取数
        上界均以 CST 交易日为准，传入 UTC-aware 时不得按其 UTC 日期切片。
        """
        now_cst = _as_cst(now_cst)
        calendar = self._get_calendar()
        cal_end = now_cst.date() + datetime.timedelta(days=_FORWARD_CALENDAR_DAYS)
        cal_start = now_cst.date() - datetime.timedelta(days=days * 2 + 15)
        trade_days = list(await calendar.get_trade_dates(cal_start, cal_end))
        if not trade_days:
            logger.warning("[NewsSentimentIndex] Trade calendar unavailable; sentiment index skipped.")
            raise NewsCalendarWindowUncoveredError("交易日历不可用：无法确定新闻窗口的交易日归属")

        # RS-F03：除「列表非空」外，还须确认日历覆盖到可归属的下一交易日。
        # 盘后（>=15:00）或休市日的新闻需要次一交易日；缺失时显式不可用，
        # 不能静默当作「暂无新闻」，也不得用 weekday 猜测或强归当日。
        anchor_day = assign_trade_day(to_utc_for_db(now_cst), trade_days)
        if anchor_day is None:
            logger.warning(
                "[NewsSentimentIndex] Trade calendar tail not covered: no assignable trade day "
                "at/after %s (window %s..%s); sentiment index unavailable.",
                now_cst,
                cal_start,
                cal_end,
            )
            raise NewsCalendarWindowUncoveredError("交易日历未覆盖新闻窗口尾端：无法确定可归属的下一交易日")

        start_utc = to_utc_for_db(datetime.datetime.combine(cal_start, datetime.time.min))
        end_utc = to_utc_for_db(now_cst)
        return trade_days, start_utc, end_utc

    async def get_stock_daily_index(
        self,
        ts_code: str,
        stock_name: str | None = None,
        days: int = 7,
        as_of: datetime.datetime | None = None,
    ) -> list[DailySentimentPoint]:
        """个股日度情绪指数（提案 §10；ts_code 直达公告/个股新闻 + 快讯精确匹配并入）。

        - 公告（announcement）/ 个股新闻（news）：``get_scored_stock_news`` 按
          ts_code 直达；
        - 快讯（telegraph）：``get_telegraph_news_for_stocks`` DB 侧预筛 +
          :func:`match_news_to_stock` 精确关联后并入；
        - ``【市场】`` 前缀新闻与个股桶互斥（单独进市场级，见
          :meth:`get_market_daily_index`）。
        """
        if not ts_code or days <= 0:
            return []
        # D07-05：as_of 统一归一为 CST aware（UTC-aware 输入不得按其 UTC 日期取交易日）
        now_cst = _as_cst(as_of) if as_of is not None else get_now()
        trade_days, start_utc, end_utc = await self._load_window(now_cst, days)
        if not trade_days:
            return []
        rows, truncated = await self._collect_stock_rows(str(ts_code), stock_name, start_utc, end_utc)
        if truncated:
            logger.warning(
                "[NewsSentimentIndex] telegraph window hit hard limit (%s) for %s; sample truncated.",
                _TELEGRAPH_LIMIT,
                ts_code,
            )
        return aggregate_daily(rows, trade_days, as_of=now_cst, days=days, truncated=truncated)

    async def _collect_stock_rows(
        self,
        ts_code: str,
        stock_name: str | None,
        start_utc: datetime.datetime | None,
        end_utc: datetime.datetime | None,
    ) -> tuple[list[dict], bool]:
        """汇总个股公告/新闻 + 精确关联后的快讯行；返回 ``(rows, truncated)``。

        D5-05：快讯查询在 SQL 侧排除 ``【市场】`` 前缀（避免先截断再内存过滤挤占个股样本），
        并按全市场名称频次索引判重（单候选池下重名简称只允许代码匹配）；命中硬上限时
        ``truncated=True`` 由上层透传，不把截断样本当完整（R21）。
        """
        mdao = self._cache.market_dao
        rows: list[dict] = []
        direct = await mdao.get_scored_stock_news(ts_code, start_time=start_utc, end_time=end_utc)
        for row in _df_to_scored_rows(direct):
            if _is_market_scope_row(row):
                continue  # 【市场】前缀与个股桶互斥（提案 §10）
            rows.append(row)
        tele = await mdao.get_telegraph_news_for_stocks(
            [ts_code],
            [stock_name] if stock_name else [],
            start_time=start_utc,
            end_time=end_utc,
            limit=_TELEGRAPH_LIMIT,
            exclude_content_prefix=MARKET_SCOPE_PREFIX,
            detect_truncation=True,
        )
        truncated = bool(getattr(tele, "attrs", {}).get("truncated", False))
        # 有简称时才需全市场频次索引判重（无简称则只能代码匹配）。
        name_freq = await mdao.get_stock_name_frequency() if stock_name else {}
        candidates = [{"ts_code": ts_code, "name": (stock_name or "").strip()}]
        for row in _df_to_scored_rows(tele):
            if _is_market_scope_row(row):
                continue
            text = " ".join(part for part in (row.get("title"), row.get("content")) if part)
            if match_news_to_stock(text, candidates, name_freq=name_freq):
                rows.append(row)
        return rows, truncated

    async def get_market_daily_index(
        self,
        days: int = 7,
        as_of: datetime.datetime | None = None,
    ) -> list[DailySentimentPoint]:
        """市场级（大盘）日度情绪指数：``【市场】`` 前缀快讯单独聚合（提案 §10）。"""
        if days <= 0:
            return []
        # D07-05：as_of 统一归一为 CST aware（UTC-aware 输入不得按其 UTC 日期取交易日）
        now_cst = _as_cst(as_of) if as_of is not None else get_now()
        trade_days, start_utc, end_utc = await self._load_window(now_cst, days)
        if not trade_days:
            return []
        tele = await self._cache.market_dao.get_telegraph_news_in_window(
            start_utc,
            end_utc,
            limit=_MARKET_LIMIT,
            content_prefix=MARKET_SCOPE_PREFIX,
            detect_truncation=True,
        )
        truncated = bool(getattr(tele, "attrs", {}).get("truncated", False))
        if truncated:
            logger.warning(
                "[NewsSentimentIndex] market telegraph window hit hard limit (%s); sample truncated.",
                _MARKET_LIMIT,
            )
        rows = [row for row in _df_to_scored_rows(tele) if _is_market_scope_row(row)]
        return aggregate_daily(rows, trade_days, as_of=now_cst, days=days, truncated=truncated)

    async def get_stock_day_news(
        self,
        ts_code: str,
        stock_name: str | None = None,
        trade_date: datetime.date | None = None,
    ) -> list[dict]:
        """某交易日的个股新闻明细（N5-3：点击情绪柱展开当日新闻及各自分数）。

        归属口径与 :func:`aggregate_daily` 一致（R24）：取数窗口 =
        [前一交易日 15:00 CST, trade_date 15:00 CST)（≥15:00 归次一交易日，
        前一交易日收盘后的新闻归属当日；窗口起点取交易日历的前一交易日，
        长假归属不漏），再经 :func:`assign_trade_day` 复核归属后过滤。

        - 未打分行（score/conf 为 NULL）保留返回，由展示层以「-」标注（R21，
          不在本层丢弃或填值；聚合层自会排除）；
        - ``【市场】`` 前缀快讯不进个股明细（与 :meth:`get_stock_daily_index`
          的个股桶互斥）；
        - 按 publish_time 倒序（最新在前）。
        """
        if not ts_code or trade_date is None:
            return []
        calendar = self._get_calendar()
        cal_start = trade_date - datetime.timedelta(days=30)
        cal_end = trade_date + datetime.timedelta(days=_FORWARD_CALENDAR_DAYS)
        trade_days = sorted(set(await calendar.get_trade_dates(cal_start, cal_end)))
        prev = max((d for d in trade_days if d < trade_date), default=None)
        if prev is None:
            return []
        start_utc = to_utc_for_db(datetime.datetime.combine(prev, NEWS_DAY_CUTOFF))
        end_utc = to_utc_for_db(datetime.datetime.combine(trade_date, NEWS_DAY_CUTOFF))
        rows, truncated = await self._collect_stock_rows(str(ts_code), stock_name, start_utc, end_utc)
        if truncated:
            logger.warning(
                "[NewsSentimentIndex] day-news telegraph window hit hard limit (%s) for %s; detail truncated.",
                _TELEGRAPH_LIMIT,
                ts_code,
            )
        day_rows = [r for r in rows if assign_trade_day(r.get("publish_time"), trade_days) == trade_date]
        day_rows.sort(key=lambda r: r.get("publish_time") or datetime.datetime.min, reverse=True)  # noqa: DTZ901  # 哨兵边界（None 置尾），排序键不参与时区运算，与 naive publish_time 同口径
        return day_rows
