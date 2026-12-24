# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
# 本文件含测试替身/mock 模式，统一局部禁用参数类型与 mock 属性访问告警（同 test_market_dao.py 范式）。

"""N5-2 情绪指数聚合服务单测：R24 交易日归属 / 加权聚合 / 盘中衰减 / 市场级互斥。

覆盖 Plans N5-2 DoD：
- 聚合：除零（conf 全 0）→ None；无新闻 → None（R21 不画 0）；n<3 标样本不足；
  来源权重生效；score/conf 缺失行不计入；
- 归属（R24）：盘中→当日、14:59→当日、15:00→次一交易日、周末/节假日→次一
  交易日、CST 00:30（UTC 前日 16:30 naive）→ CST 当日、日历不可得→丢弃；
- 衰减：Δt=4h 权重减半、as_of=None 不衰减、Δt<0（时钟偏移）剔除、历史桶不衰减；
  休市期（长假/周末）发布且归属当日的新闻自开盘起算衰减（D07-10）；
- 合法域与口径分离（D07-10 / 收尾）：score∉[-1,1] / conf∉[0,1] 或非有限值不计入指数、
  按日计入 invalid_count；字段缺失（None，尚未评分）计入 unscored_count，两者互不折算；
- 市场级：【市场】前缀单独聚合、与个股桶互斥；
- 写库链：scorer.model_tag + 落库载荷（见 test_news_subscription_service.py /
  test_market_dao.py 对应用例）。
"""

import dataclasses
import datetime
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from data.domain_services.trade_calendar_service import TradeCalendarService
from data.external.news_fetcher import _parse_news_time
from services.news_sentiment_index_service import (
    DailySentimentPoint,
    NewsCalendarWindowUncoveredError,
    NewsSentimentIndexService,
    aggregate_daily,
    assign_trade_day,
)
from utils.time_utils import to_utc_for_db

pytestmark = pytest.mark.unit

# 合成交易日历：10-09（周五）/ 10-12（周一）~ 10-15（周四）；10-10、10-11 为周末，
# 10-16 起不在日历内（模拟「日历不可得」窗口）。
TRADE_DAYS = [
    datetime.date(2026, 10, 9),
    datetime.date(2026, 10, 12),
    datetime.date(2026, 10, 13),
    datetime.date(2026, 10, 14),
    datetime.date(2026, 10, 15),
]


def _cst(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime.datetime:
    """CST aware 时刻。"""
    return datetime.datetime(y, m, d, hh, mm, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))


def _utc(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime.datetime:
    """UTC tz-naive 时刻（market_news.publish_time 口径）。"""
    return datetime.datetime(y, m, d, hh, mm)


def _row(publish_cst: datetime.datetime, score: float | None, conf: float | None, source_kind: str | None = "news"):
    return {
        "publish_time": to_utc_for_db(publish_cst),
        "sentiment_score": score,
        "sentiment_conf": conf,
        "source_kind": source_kind,
    }


# ---------------------------------------------------------------------------
# assign_trade_day（R24 归属）
# ---------------------------------------------------------------------------


class TestAssignTradeDay:
    def test_intraday_maps_same_day(self):
        assert assign_trade_day(_utc(2026, 10, 12, 2, 0), TRADE_DAYS) == datetime.date(2026, 10, 12)  # CST 10:00

    def test_1459_maps_same_day(self):
        assert assign_trade_day(_utc(2026, 10, 12, 6, 59), TRADE_DAYS) == datetime.date(2026, 10, 12)  # CST 14:59

    def test_1500_maps_next_trade_day(self):
        assert assign_trade_day(_utc(2026, 10, 12, 7, 0), TRADE_DAYS) == datetime.date(2026, 10, 13)  # CST 15:00

    def test_friday_1500_maps_next_monday(self):
        assert assign_trade_day(_utc(2026, 10, 9, 7, 0), TRADE_DAYS) == datetime.date(2026, 10, 12)

    def test_weekend_maps_next_trade_day(self):
        # 周六 10:00（CST）→ 周一
        assert assign_trade_day(_utc(2026, 10, 10, 2, 0), TRADE_DAYS) == datetime.date(2026, 10, 12)

    def test_cst_midnight_from_prev_day_utc(self):
        """跨时区：UTC 前日 16:30 naive = CST 当日 00:30 → 归属 CST 当日。"""
        assert assign_trade_day(_utc(2026, 10, 11, 16, 30), TRADE_DAYS) == datetime.date(2026, 10, 12)

    def test_beyond_calendar_returns_none(self):
        """日历不可得（10-16 起不在窗口内）→ None（丢弃不猜测）。"""
        assert assign_trade_day(_utc(2026, 10, 16, 2, 0), TRADE_DAYS) is None

    def test_none_input_returns_none(self):
        assert assign_trade_day(None, TRADE_DAYS) is None

    def test_empty_calendar_returns_none(self):
        assert assign_trade_day(_utc(2026, 10, 12, 2, 0), []) is None


# ---------------------------------------------------------------------------
# aggregate_daily（聚合 / 衰减 / 输出序列）
# ---------------------------------------------------------------------------


class TestAggregateDailyBasics:
    def test_weighted_mean_with_source_weights(self):
        """巨潮(1.5) +1 vs 快讯(0.8) -1（conf 均 1）→ S = 0.7/2.3。

        as_of 取次日（10-13）：10-12 为历史桶不衰减，纯验证加权公式
        （盘中衰减语义由 TestAggregateDailyDecay 单独覆盖）。
        """
        rows = [
            _row(_cst(2026, 10, 12, 9, 0), 1.0, 1.0, "announcement"),
            _row(_cst(2026, 10, 12, 10, 0), -1.0, 1.0, "telegraph"),
        ]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.index == pytest.approx(0.7 / 2.3)
        assert target.sample_count == 2
        assert target.sample_insufficient is True  # n=2 < 3（正/负覆盖见 sample_insufficient 专项用例）

    def test_all_zero_confidence_division_guard(self):
        """除零：conf 全 0 → 分母 0 → index=None（不做除零）。"""
        rows = [
            _row(_cst(2026, 10, 12, 9, 0), 1.0, 0.0, "news"),
            _row(_cst(2026, 10, 12, 10, 0), -1.0, 0.0, "news"),
        ]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 12, 14, 0), days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.index is None
        assert target.sample_count == 2

    def test_no_news_day_is_none_not_zero(self):
        """R21：无新闻交易日 index=None（不画成 0），n=0。"""
        points = aggregate_daily([], TRADE_DAYS, as_of=_cst(2026, 10, 12, 14, 0), days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.index is None
        assert target.sample_count == 0
        assert target.sample_insufficient is False

    def test_sample_insufficient_flag_below_three(self):
        # as_of 取次日：10-12 为历史桶不衰减，纯验证加权公式
        rows = [_row(_cst(2026, 10, 12, 9, 0), 0.5, 0.8, "news"), _row(_cst(2026, 10, 12, 10, 0), 0.3, 0.9, "news")]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.sample_count == 2
        assert target.sample_insufficient is True
        assert target.index == pytest.approx((0.5 * 0.8 + 0.3 * 0.9) / (0.8 + 0.9))

    def test_three_samples_not_insufficient(self):
        rows = [_row(_cst(2026, 10, 12, h, 0), 0.5, 0.8, "news") for h in (9, 10, 11)]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 12, 14, 0), days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.sample_insufficient is False

    def test_missing_score_row_not_counted(self):
        """R21：score/conf 缺失（None）行不计入聚合与条数。"""
        rows = [
            _row(_cst(2026, 10, 12, 9, 0), None, 0.8, "news"),
            _row(_cst(2026, 10, 12, 10, 0), 0.5, None, "news"),
            _row(_cst(2026, 10, 12, 11, 0), 0.4, 0.7, "news"),
        ]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 12, 14, 0), days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.sample_count == 1
        assert target.index == pytest.approx(0.4)
        assert target.sample_insufficient is True

    def test_unknown_source_kind_uses_default_weight(self):
        # as_of 取次日：10-12 为历史桶不衰减，纯验证等权反向 → 0
        rows = [
            _row(_cst(2026, 10, 12, 9, 0), 1.0, 1.0, "unknown_kind"),
            _row(_cst(2026, 10, 12, 10, 0), -1.0, 1.0, "unknown_kind"),
        ]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.index == pytest.approx(0.0)  # 等权反向 → 0

    def test_unassignable_rows_dropped(self):
        """日历不可得的行丢弃（不计入任何桶）。"""
        rows = [_row(_cst(2026, 10, 16, 9, 0), 1.0, 1.0, "news")]  # 10-16 起不在日历
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 12, 14, 0), days=7)
        assert all(p.sample_count == 0 for p in points)

    def test_empty_calendar_returns_empty(self):
        assert aggregate_daily([], [], as_of=_cst(2026, 10, 12, 14, 0)) == []


class TestAggregateDailyDecay:
    def test_half_life_decay_weights(self):
        """Δt=4h 权重减半：+1(新鲜) 与 -1(4h 前) → S = (1 - 0.5)/1.5 = 1/3。"""
        rows = [
            _row(_cst(2026, 10, 12, 14, 0), 1.0, 1.0, "news"),  # Δt=0
            _row(_cst(2026, 10, 12, 10, 0), -1.0, 1.0, "news"),  # Δt=4h → 0.5
        ]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 12, 14, 0), days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.index == pytest.approx(1.0 / 3.0)

    def test_no_decay_without_as_of(self):
        """as_of=None（历史模式）→ 不衰减：等权反向 → 0（若衰减则为 ≈0.0864）。"""
        rows = [
            _row(_cst(2026, 10, 12, 9, 0), 1.0, 1.0, "news"),
            _row(_cst(2026, 10, 12, 10, 0), -1.0, 1.0, "news"),
        ]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=None, days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.index == pytest.approx(0.0)

    def test_future_publish_dropped(self):
        """Δt<0（发布时刻晚于 as_of，时钟偏移）→ 剔除，且不进入任何窗口桶。"""
        rows = [_row(_cst(2026, 10, 12, 15, 30), 1.0, 1.0, "news")]  # 归属次一交易日 10-13
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 12, 10, 0), days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.sample_count == 0
        assert target.index is None
        # 该行归属 10-13：只断言 10-12 桶无法区分「仅过滤当日桶」的实现，
        # 必须同时断言未来桶未出现在输出（TP10-T01）。
        assert [p.trade_date for p in points] == [datetime.date(2026, 10, 9), datetime.date(2026, 10, 12)]

    @pytest.mark.parametrize("days", [1, 2, 7])
    def test_future_publish_dropped_from_all_buckets(self, days):
        """Δt<0 的新闻必须从全部时间窗口/桶剔除，而非仅当日桶（TP10-T01）。

        固定时钟 as_of=10-13 10:00 CST，同时包含过去（10-12）、今天（10-13 盘前）
        与未来行（同交易日发布晚 30 分钟 / 收盘后归次一日 / 次两日 / 日历外）。
        未来行统一 -1.0 分 + 巨潮公告权重 1.5，与允许行可区分：任一未来行混入都会
        改变对应桶的得分或计数，或让未来尾部桶出现在输出。
        """
        day09, day12, day13 = datetime.date(2026, 10, 9), datetime.date(2026, 10, 12), datetime.date(2026, 10, 13)
        rows = [
            _row(_cst(2026, 10, 12, 9, 0), 1.0, 1.0, "news"),
            _row(_cst(2026, 10, 12, 14, 0), -1.0, 1.0, "news"),
            _row(_cst(2026, 10, 13, 9, 0), 0.5, 1.0, "news"),
            _row(_cst(2026, 10, 13, 10, 30), -1.0, 1.0, "announcement"),  # 同交易日、发布晚于 as_of
            _row(_cst(2026, 10, 13, 15, 30), -1.0, 1.0, "announcement"),  # 收盘后归 10-14
            _row(_cst(2026, 10, 14, 9, 0), -1.0, 1.0, "announcement"),
            _row(_cst(2026, 10, 15, 9, 0), -1.0, 1.0, "announcement"),
            _row(_cst(2026, 10, 16, 9, 0), -1.0, 1.0, "announcement"),  # 日历外
        ]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=days)

        expected_counts = {day09: 0, day12: 2, day13: 1}
        expected_dates = [d for d in TRADE_DAYS if d <= day13][-days:]
        assert [p.trade_date for p in points] == expected_dates
        assert [p.sample_count for p in points] == [expected_counts[d] for d in expected_dates]
        assert sum(p.sample_count for p in points) == sum(expected_counts[d] for d in expected_dates)

        by_date = {p.trade_date: p for p in points}
        if day12 in by_date:
            assert by_date[day12].index == pytest.approx(0.0)
        assert by_date[day13].sample_count == 1
        assert by_date[day13].index == pytest.approx(0.5)

    def test_historical_bucket_no_decay(self):
        """历史桶不衰减：as_of=10-13，10-12 桶内等权反向两行 → 0（不随查询时刻漂移）。"""
        rows = [
            _row(_cst(2026, 10, 12, 9, 0), 1.0, 1.0, "news"),
            _row(_cst(2026, 10, 12, 10, 0), -1.0, 1.0, "news"),
        ]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.index == pytest.approx(0.0)


class TestAggregateDailyOutput:
    def test_history_window_and_fill(self):
        """days=2 → 输出最后 2 个 ≤ as_of 日的交易日（无数据日填 None）。"""
        points = aggregate_daily([], TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=2)
        assert [p.trade_date for p in points] == [datetime.date(2026, 10, 12), datetime.date(2026, 10, 13)]
        assert all(p.index is None for p in points)

    def test_future_bucket_appended(self):
        """收盘后新闻归属次一交易日：as_of=10-13 16:00 → 10-14 尾部桶有数据。"""
        rows = [_row(_cst(2026, 10, 13, 16, 0), 0.8, 0.9, "news")]  # ≥15:00 → 10-14
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 16, 0), days=7)
        assert points[-1].trade_date == datetime.date(2026, 10, 14)
        assert points[-1].sample_count == 1
        assert points[-1].index == pytest.approx(0.8)

    def test_post_close_news_not_in_publish_day_bucket(self):
        """R24：15:00 后发布的新闻不计入发布当日桶。"""
        rows = [_row(_cst(2026, 10, 12, 16, 0), 0.8, 0.9, "news")]  # → 10-13
        points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 12, 16, 0), days=7)
        day12 = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert day12.sample_count == 0
        future = [p for p in points if p.trade_date == datetime.date(2026, 10, 13)]
        assert len(future) == 1 and future[0].sample_count == 1

    def test_naive_as_of_interpreted_as_cst(self):
        rows = [_row(_cst(2026, 10, 12, 14, 0), 1.0, 1.0, "news")]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=datetime.datetime(2026, 10, 12, 14, 0), days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.sample_count == 1  # naive as_of 按 CST 解释 → 无未来剔除


class TestAggregateDailyAsOfTimezone:
    """D07-05（R24）：as_of 时区归一 —— aware 输入按 CST 交易日取锚点，naive 按 CST 解释。"""

    # UTC 2026-10-12 16:30 == CST 2026-10-13 00:30（跨日界）
    _AS_OF_UTC_ACROSS_BOUNDARY = datetime.datetime(2026, 10, 12, 16, 30, tzinfo=datetime.UTC)

    def test_utc_aware_as_of_anchors_on_cst_date(self):
        """UTC-aware as_of 跨日界：输出尾部交易日按 CST 日期（10-13），不得按 UTC 日期（10-12）。"""
        points = aggregate_daily([], TRADE_DAYS, as_of=self._AS_OF_UTC_ACROSS_BOUNDARY, days=7)
        assert points[-1].trade_date == datetime.date(2026, 10, 13)

    def test_utc_aware_as_of_excludes_later_cst_rows(self):
        """as_of（CST 00:30）之后发布的 CST 09:00 行必须剔除（防未来信息泄漏）。"""
        rows = [_row(_cst(2026, 10, 13, 9, 0), 1.0, 1.0, "news")]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=self._AS_OF_UTC_ACROSS_BOUNDARY, days=7)
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 13))
        assert target.sample_count == 0
        assert target.index is None

    def test_utc_aware_as_of_anchor_day_decay_applies(self):
        """锚点日按 CST 归属：CST 10-13 00:30 的 as_of 对 10-13 桶行做衰减（10-12 历史桶不衰减）。"""
        rows = [
            _row(_cst(2026, 10, 13, 0, 0), 1.0, 1.0, "news"),
            _row(_cst(2026, 10, 12, 9, 0), -1.0, 1.0, "news"),
        ]
        points = aggregate_daily(rows, TRADE_DAYS, as_of=self._AS_OF_UTC_ACROSS_BOUNDARY, days=7)
        by_date = {p.trade_date: p for p in points}
        assert by_date[datetime.date(2026, 10, 13)].sample_count == 1
        assert by_date[datetime.date(2026, 10, 12)].sample_count == 1
        assert by_date[datetime.date(2026, 10, 13)].index == pytest.approx(1.0)

    def test_day_precision_announcement_goes_next_trade_day(self):
        """D07-05：仅日期公告（publish_time = CST 收盘线保守标记）→ 归属次一交易日（不前视）。"""
        publish_utc = _parse_news_time("2026-10-12", day_only=True)
        assert assign_trade_day(publish_utc, TRADE_DAYS) == datetime.date(2026, 10, 13)


# ---------------------------------------------------------------------------
# NewsSentimentIndexService（mock DAO / 日历）
# ---------------------------------------------------------------------------


def _mk_df(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def _db_row(publish_cst: datetime.datetime, score: float | None, conf: float | None, **extra) -> dict:
    row = {
        "publish_time": to_utc_for_db(publish_cst),
        "sentiment_score": score,
        "sentiment_conf": conf,
        "source_kind": "news",
        "title": None,
        "content": "正文",
    }
    row.update(extra)
    return row


@pytest.fixture
def service():
    cache = MagicMock()
    calendar = MagicMock()
    calendar.get_trade_dates = AsyncMock(return_value=list(TRADE_DAYS))
    cache.market_dao.get_stock_name_frequency = AsyncMock(return_value={"贵州茅台": 1})
    svc = NewsSentimentIndexService(cache=cache, trade_calendar=calendar)
    return svc, cache.market_dao, calendar


class TestNewsSentimentIndexServiceSingleton:
    """R15/§4.3：@register_singleton 类必须真正返回同一实例（复用依赖句柄）。"""

    def test_constructions_return_same_instance(self):
        cache = MagicMock()
        calendar = MagicMock()
        s1 = NewsSentimentIndexService(cache=cache, trade_calendar=calendar)
        s2 = NewsSentimentIndexService(cache=cache, trade_calendar=calendar)
        assert s1 is s2


class TestNewsSentimentIndexService:
    @pytest.mark.asyncio
    async def test_stock_index_direct_and_telegraph_merge(self, service):
        svc, mdao, _ = service
        mdao.get_scored_stock_news = AsyncMock(
            return_value=_mk_df([_db_row(_cst(2026, 10, 12, 9, 0), 1.0, 1.0, source_kind="announcement")])
        )
        mdao.get_telegraph_news_for_stocks = AsyncMock(
            return_value=_mk_df(
                [
                    _db_row(
                        _cst(2026, 10, 12, 10, 0), -1.0, 1.0, source_kind="telegraph", content="贵州茅台获大额回购"
                    ),
                ]
            )
        )
        points = await svc.get_stock_daily_index("600519.SH", "贵州茅台", days=7, as_of=_cst(2026, 10, 13, 10, 0))
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.sample_count == 2
        # 巨潮 1.5 vs 快讯 0.8（conf 均 1）
        assert target.index == pytest.approx((1.5 - 0.8) / 2.3)
        mdao.get_scored_stock_news.assert_awaited_once()
        mdao.get_telegraph_news_for_stocks.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_market_prefix_excluded_from_stock_bucket(self, service):
        """【市场】前缀快讯即使命中个股名也不进个股桶（互斥）。"""
        svc, mdao, _ = service
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([]))
        mdao.get_telegraph_news_for_stocks = AsyncMock(
            return_value=_mk_df([_db_row(_cst(2026, 10, 12, 10, 0), 0.5, 1.0, content="【市场】贵州茅台领涨大盘")])
        )
        points = await svc.get_stock_daily_index("600519.SH", "贵州茅台", days=7, as_of=_cst(2026, 10, 13, 10, 0))
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.sample_count == 0
        assert target.index is None

    @pytest.mark.asyncio
    async def test_unmatched_telegraph_excluded(self, service):
        svc, mdao, _ = service
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([]))
        mdao.get_telegraph_news_for_stocks = AsyncMock(
            return_value=_mk_df([_db_row(_cst(2026, 10, 12, 10, 0), 0.5, 1.0, content="某 unrelated 内容")])
        )
        points = await svc.get_stock_daily_index("600519.SH", "贵州茅台", days=7, as_of=_cst(2026, 10, 13, 10, 0))
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.sample_count == 0

    @pytest.mark.asyncio
    async def test_market_index_only_market_prefix(self, service):
        """市场级：只聚合【市场】前缀快讯。"""
        svc, mdao, _ = service
        mdao.get_telegraph_news_in_window = AsyncMock(
            return_value=_mk_df(
                [
                    _db_row(_cst(2026, 10, 12, 10, 0), 0.6, 1.0, content="【市场】央行降准 0.5pct"),
                    _db_row(_cst(2026, 10, 12, 11, 0), 0.5, 1.0, content="个股利好新闻"),
                ]
            )
        )
        points = await svc.get_market_daily_index(days=7, as_of=_cst(2026, 10, 13, 10, 0))
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.sample_count == 1
        assert target.index == pytest.approx(0.6)
        mdao.get_telegraph_news_in_window.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_utc_aware_as_of_anchors_on_cst_trade_day(self, service):
        """D07-05：UTC-aware as_of 跨日界时，两个入口均按 CST 交易日取锚点（不得错位 1 天）。"""
        svc, mdao, _ = service
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([]))
        mdao.get_telegraph_news_for_stocks = AsyncMock(return_value=_mk_df([]))
        mdao.get_telegraph_news_in_window = AsyncMock(return_value=_mk_df([]))
        # UTC 2026-10-12 16:30 == CST 2026-10-13 00:30
        as_of_utc = datetime.datetime(2026, 10, 12, 16, 30, tzinfo=datetime.UTC)

        stock_points = await svc.get_stock_daily_index("600519.SH", "贵州茅台", days=5, as_of=as_of_utc)
        assert stock_points[-1].trade_date == datetime.date(2026, 10, 13)

        market_points = await svc.get_market_daily_index(days=5, as_of=as_of_utc)
        assert market_points[-1].trade_date == datetime.date(2026, 10, 13)

    @pytest.mark.asyncio
    async def test_calendar_unavailable_raises_explicitly(self, service):
        """RS-F03：日历不可用必须显式不可用，不得表示为「无新闻」/伪造 0。"""
        svc, mdao, calendar = service
        calendar.get_trade_dates = AsyncMock(return_value=[])
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([]))
        mdao.get_telegraph_news_in_window = AsyncMock(return_value=_mk_df([]))
        mdao.get_stock_name_frequency = AsyncMock(return_value={"贵州茅台": 1})
        mdao.get_telegraph_news_for_stocks = AsyncMock(return_value=_mk_df([]))
        with pytest.raises(NewsCalendarWindowUncoveredError) as stock_exc:
            await svc.get_stock_daily_index("600519.SH", None, days=7, as_of=_cst(2026, 10, 13, 10, 0))
        # 显式不可用：异常类型与语义信息均须成立，且调用在聚合前中断（不伪造指数）。
        assert isinstance(stock_exc.value, NewsCalendarWindowUncoveredError)
        assert "交易日历不可用" in str(stock_exc.value)
        with pytest.raises(NewsCalendarWindowUncoveredError) as market_exc:
            await svc.get_market_daily_index(days=7, as_of=_cst(2026, 10, 13, 10, 0))
        assert isinstance(market_exc.value, NewsCalendarWindowUncoveredError)
        assert "交易日历不可用" in str(market_exc.value)
        # 个股级 DAO 未被调用、市场级快讯未被取数 → 未进入聚合，未产生伪造 0 指数。
        mdao.get_scored_stock_news.assert_not_called()
        mdao.get_telegraph_news_for_stocks.assert_not_called()
        mdao.get_telegraph_news_in_window.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_invalid_args_return_empty(self, service):
        svc, mdao, _ = service
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([]))
        mdao.get_telegraph_news_in_window = AsyncMock(return_value=_mk_df([]))
        mdao.get_stock_name_frequency = AsyncMock(return_value={"贵州茅台": 1})
        mdao.get_telegraph_news_for_stocks = AsyncMock(return_value=_mk_df([]))
        assert await svc.get_stock_daily_index("", None, days=7) == []
        assert await svc.get_stock_daily_index("600519.SH", None, days=0) == []
        assert await svc.get_market_daily_index(days=0) == []
        mdao.get_scored_stock_news.assert_not_called()
        mdao.get_telegraph_news_in_window.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_none_sentiment_columns_treated_missing(self, service):
        """DB 三打分列为 NULL（未打分历史）→ 行不计入（R21）。"""
        svc, mdao, _ = service
        mdao.get_scored_stock_news = AsyncMock(
            return_value=_mk_df([_db_row(_cst(2026, 10, 12, 9, 0), None, None, source_kind="announcement")])
        )
        mdao.get_stock_name_frequency = AsyncMock(return_value={"贵州茅台": 1})
        mdao.get_telegraph_news_for_stocks = AsyncMock(return_value=_mk_df([]))
        points = await svc.get_stock_daily_index("600519.SH", None, days=7, as_of=_cst(2026, 10, 13, 10, 0))
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.sample_count == 0
        assert target.index is None


class TestTelegraphNameIndexAndTruncation:
    """D5-05：全市场重名简称只允许代码关联；命中硬上限须显式 truncated。"""

    @pytest.mark.asyncio
    async def test_duplicate_name_across_market_not_matched_by_name(self, service):
        svc, mdao, _ = service
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([]))
        mdao.get_stock_name_frequency = AsyncMock(return_value={"贵州茅台": 2})  # 全市场重名
        mdao.get_telegraph_news_for_stocks = AsyncMock(
            return_value=_mk_df([_db_row(_cst(2026, 10, 12, 10, 0), 0.5, 1.0, content="贵州茅台获大额回购")])
        )
        points = await svc.get_stock_daily_index("600519.SH", "贵州茅台", days=7, as_of=_cst(2026, 10, 13, 10, 0))
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.sample_count == 0

    @pytest.mark.asyncio
    async def test_duplicate_name_still_matched_by_explicit_code(self, service):
        svc, mdao, _ = service
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([]))
        mdao.get_stock_name_frequency = AsyncMock(return_value={"贵州茅台": 2})
        mdao.get_telegraph_news_for_stocks = AsyncMock(
            return_value=_mk_df([_db_row(_cst(2026, 10, 12, 10, 0), 0.5, 1.0, content="600519.SH 获大额回购")])
        )
        points = await svc.get_stock_daily_index("600519.SH", "贵州茅台", days=7, as_of=_cst(2026, 10, 13, 10, 0))
        target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
        assert target.sample_count == 1

    @pytest.mark.asyncio
    async def test_stock_points_mark_truncated_when_cap_hit(self, service):
        svc, mdao, _ = service
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([]))
        tele = _mk_df([_db_row(_cst(2026, 10, 12, 10, 0), 0.5, 1.0, content="600519.SH 获回购")])
        tele.attrs["truncated"] = True
        mdao.get_telegraph_news_for_stocks = AsyncMock(return_value=tele)
        points = await svc.get_stock_daily_index("600519.SH", "贵州茅台", days=7, as_of=_cst(2026, 10, 13, 10, 0))
        assert all(p.truncated for p in points)

    @pytest.mark.asyncio
    async def test_market_points_mark_truncated_when_cap_hit(self, service):
        svc, mdao, _ = service
        tele = _mk_df([_db_row(_cst(2026, 10, 12, 10, 0), 0.6, 1.0, content="【市场】央行降准")])
        tele.attrs["truncated"] = True
        mdao.get_telegraph_news_in_window = AsyncMock(return_value=tele)
        points = await svc.get_market_daily_index(days=7, as_of=_cst(2026, 10, 13, 10, 0))
        assert all(p.truncated for p in points)


def test_aggregate_daily_propagates_truncated_flag():
    points = aggregate_daily([], TRADE_DAYS, as_of=_cst(2026, 10, 12, 14, 0), days=2, truncated=True)
    assert points and all(p.truncated for p in points)


# ---------------------------------------------------------------------------
# RS-F03：日历尾段覆盖 × 新闻窗口联合验证
# ---------------------------------------------------------------------------

_AS_OF = _cst(2026, 11, 2, 16, 1)  # 周一收盘后：盘后新闻须归次一交易日
_HISTORY_TO_AS_OF = [
    datetime.date(2026, 10, 8),
    datetime.date(2026, 10, 9),
    datetime.date(2026, 10, 12),
    datetime.date(2026, 10, 13),
    datetime.date(2026, 10, 14),
    datetime.date(2026, 10, 15),
    datetime.date(2026, 10, 16),
    datetime.date(2026, 10, 19),
    datetime.date(2026, 10, 20),
    datetime.date(2026, 10, 21),
    datetime.date(2026, 10, 22),
    datetime.date(2026, 10, 23),
    datetime.date(2026, 10, 26),
    datetime.date(2026, 10, 27),
    datetime.date(2026, 10, 28),
    datetime.date(2026, 10, 29),
    datetime.date(2026, 10, 30),
    datetime.date(2026, 11, 2),
]
_TAIL_DATES = [datetime.date(2026, 11, d) for d in range(3, 23)]  # 覆盖 _FORWARD_CALENDAR_DAYS=20 的未来窗口


def _history_df() -> pd.DataFrame:
    """完整自然日历史（10-01 至 as_of，含周末/国庆休市行）。

    D10-002：日历完整性判据是「每个自然日都有行」，缺行即缺口；因此历史夹具必须
    包含 is_open=0 的休市行，否则会被判定为需要补数。
    """
    start = datetime.date(2026, 10, 1)
    end = datetime.date(2026, 11, 2)
    national_day = {datetime.date(2026, 10, d) for d in range(1, 8)}
    days = [start + datetime.timedelta(days=i) for i in range((end - start).days + 1)]
    return pd.DataFrame(
        {
            "cal_date": days,
            "is_open": [1 if (day.weekday() < 5 and day not in national_day) else 0 for day in days],
        }
    )


def _tail_df() -> pd.DataFrame:
    return pd.DataFrame({"cal_date": _TAIL_DATES, "is_open": [1 if d.weekday() < 5 else 0 for d in _TAIL_DATES]})


def _calendar_service(cache: MagicMock, db_df: pd.DataFrame, api_df: pd.DataFrame | None) -> TradeCalendarService:
    cache.stock_dao = MagicMock()
    cache.stock_dao.get_trade_cal = AsyncMock(return_value=db_df)
    cache.stock_dao.save_trade_cal = AsyncMock()
    api = MagicMock()
    api.get_trade_cal = AsyncMock(return_value=api_df)
    return TradeCalendarService(cache, api)


class TestCalendarTailCoverageIntegration:
    @pytest.mark.asyncio
    async def test_partial_db_tail_backfilled_post_close_news_enters_next_day(self):
        """DB 最大日=as_of 当天 → 补尾段后，16:01 的新闻进入次日桶而非被丢弃。"""
        cache = MagicMock()
        calendar = _calendar_service(cache, _history_df(), _tail_df())
        svc = NewsSentimentIndexService(cache=cache, trade_calendar=calendar)
        mdao = cache.market_dao
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([_db_row(_cst(2026, 11, 2, 16, 0), 0.8, 0.9)]))
        mdao.get_stock_name_frequency = AsyncMock(return_value={"贵州茅台": 1})
        mdao.get_telegraph_news_for_stocks = AsyncMock(return_value=_mk_df([]))

        points = await svc.get_stock_daily_index("600519.SH", "贵州茅台", days=7, as_of=_AS_OF)

        future = next(p for p in points if p.trade_date == datetime.date(2026, 11, 3))
        assert future.sample_count == 1
        assert future.index == pytest.approx(0.8)
        publish_day = next(p for p in points if p.trade_date == datetime.date(2026, 11, 2))
        assert publish_day.sample_count == 0  # 盘后新闻不强归当日
        calendar._api.get_trade_cal.assert_awaited_once()  # 触发尾段补齐

    @pytest.mark.asyncio
    async def test_future_calendar_covered_skips_backfill_and_keeps_result(self):
        """DB 原始日历已覆盖至 cal_end → 不触发补齐，盘后新闻仍进次日桶。"""
        cache = MagicMock()
        full_df = pd.concat([_history_df(), _tail_df()], ignore_index=True)
        calendar = _calendar_service(cache, full_df, _tail_df())
        svc = NewsSentimentIndexService(cache=cache, trade_calendar=calendar)
        mdao = cache.market_dao
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([_db_row(_cst(2026, 11, 2, 16, 0), 0.8, 0.9)]))
        mdao.get_stock_name_frequency = AsyncMock(return_value={"贵州茅台": 1})
        mdao.get_telegraph_news_for_stocks = AsyncMock(return_value=_mk_df([]))

        points = await svc.get_stock_daily_index("600519.SH", "贵州茅台", days=7, as_of=_AS_OF)

        assert next(p for p in points if p.trade_date == datetime.date(2026, 11, 3)).sample_count == 1
        calendar._api.get_trade_cal.assert_not_awaited()  # 未来已覆盖 → 不补齐

    @pytest.mark.asyncio
    async def test_uncovered_next_trade_day_degrades_explicitly(self):
        """日历止于 as_of 且无次一交易日 → 显式不可用，不查询新闻、不伪造 0 指数。"""
        cache = MagicMock()
        calendar = MagicMock()
        calendar.get_trade_dates = AsyncMock(return_value=list(_HISTORY_TO_AS_OF))
        svc = NewsSentimentIndexService(cache=cache, trade_calendar=calendar)
        mdao = cache.market_dao
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([_db_row(_cst(2026, 11, 2, 16, 0), 0.8, 0.9)]))
        mdao.get_stock_name_frequency = AsyncMock(return_value={"贵州茅台": 1})
        mdao.get_telegraph_news_for_stocks = AsyncMock(return_value=_mk_df([]))

        with pytest.raises(NewsCalendarWindowUncoveredError) as exc_info:
            await svc.get_stock_daily_index("600519.SH", "贵州茅台", days=7, as_of=_AS_OF)
        assert isinstance(exc_info.value, NewsCalendarWindowUncoveredError)
        assert "尾端" in str(exc_info.value)
        # 归属不可确定时在查询新闻前即中断：不查新闻、不聚合，避免伪造 0 指数。
        mdao.get_scored_stock_news.assert_not_awaited()
        mdao.get_telegraph_news_for_stocks.assert_not_called()


# ---------------------------------------------------------------------------
# D06-08：长假前收盘后的未来日历覆盖（_FORWARD_CALENDAR_DAYS）
# ---------------------------------------------------------------------------

_SPRING_FESTIVAL_TRADE_DAYS = [
    datetime.date(2026, 2, 10),
    datetime.date(2026, 2, 11),
    datetime.date(2026, 2, 12),
    datetime.date(2026, 2, 13),
    datetime.date(2026, 2, 24),  # 春节 11 个自然日连休后的首个交易日
    datetime.date(2026, 2, 25),
]


async def _trade_days_within(start: datetime.date, end: datetime.date) -> list[datetime.date]:
    """按请求窗口过滤合成交易日历（窗口未覆盖的日期不可见，模拟真实查询）。"""
    return [d for d in _SPRING_FESTIVAL_TRADE_DAYS if start <= d <= end]


class TestLongHolidayForwardWindow:
    @pytest.mark.asyncio
    async def test_post_close_before_spring_festival_resolves_next_trade_day(self):
        """D06-08：节前最后交易日收盘后，未来缓冲须覆盖节后首交易日（不抛不可用）。"""
        cache = MagicMock()
        calendar = MagicMock()
        calendar.get_trade_dates = AsyncMock(side_effect=_trade_days_within)
        svc = NewsSentimentIndexService(cache=cache, trade_calendar=calendar)
        mdao = cache.market_dao
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([]))
        mdao.get_stock_name_frequency = AsyncMock(return_value={"贵州茅台": 1})
        mdao.get_telegraph_news_for_stocks = AsyncMock(return_value=_mk_df([]))

        points = await svc.get_stock_daily_index("600519.SH", "贵州茅台", days=7, as_of=_cst(2026, 2, 13, 16, 0))

        assert points  # 未抛 NewsCalendarWindowUncoveredError
        cal_end = calendar.get_trade_dates.await_args.args[1]
        assert cal_end >= datetime.date(2026, 2, 24)
        assert points[-1].trade_date == datetime.date(2026, 2, 13)


# ---------------------------------------------------------------------------
# get_stock_day_news（N5-3：点击情绪柱展开当日新闻明细）
# ---------------------------------------------------------------------------


class TestGetStockDayNews:
    @pytest.mark.asyncio
    async def test_day_window_and_assignment_filter(self, service):
        """归属过滤：仅保留归属 trade_date 的行（含前一交易日 15:00 后），倒序返回。

        - 10-9 15:30（CST）→ 归 10-12 ✓；
        - 10-9 15:00 整（≥15:00 归次一交易日 = 10-12）✓；
        - 10-9 14:59 → 归 10-9 ✗（窗口外，即便 DAO 返回也被归属防线剔除）；
        - 10-12 盘中/14:59 → 10-12 ✓；
        - 10-12 15:00 整 → 归 10-13 ✗。
        """
        svc, mdao, _ = service
        mdao.get_scored_stock_news = AsyncMock(
            return_value=_mk_df(
                [
                    _db_row(_cst(2026, 10, 9, 15, 30), 0.8, 0.9),
                    _db_row(_cst(2026, 10, 9, 15, 0), 0.6, 0.9),
                    _db_row(_cst(2026, 10, 9, 14, 59), 0.1, 0.9),
                    _db_row(_cst(2026, 10, 12, 9, 0), 0.5, 0.8),
                    _db_row(_cst(2026, 10, 12, 14, 59), 0.3, 0.7),
                    _db_row(_cst(2026, 10, 12, 15, 0), 0.9, 0.9),
                ]
            )
        )
        mdao.get_stock_name_frequency = AsyncMock(return_value={"贵州茅台": 1})
        mdao.get_telegraph_news_for_stocks = AsyncMock(return_value=_mk_df([]))
        rows = await svc.get_stock_day_news("600519.SH", "贵州茅台", datetime.date(2026, 10, 12))
        assert [r["sentiment_score"] for r in rows] == [0.3, 0.5, 0.8, 0.6]  # publish_time 倒序
        # 取数窗口：[前一交易日 15:00, trade_date 15:00)（CST → UTC naive）
        kwargs = mdao.get_scored_stock_news.await_args.kwargs
        assert kwargs["start_time"] == to_utc_for_db(_cst(2026, 10, 9, 15, 0))
        assert kwargs["end_time"] == to_utc_for_db(_cst(2026, 10, 12, 15, 0))

    @pytest.mark.asyncio
    async def test_unscored_rows_kept_for_detail(self, service):
        """明细保留未打分行（R21：展示「-」，不在此层丢弃/填值）。"""
        svc, mdao, _ = service
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([_db_row(_cst(2026, 10, 12, 9, 0), None, None)]))
        mdao.get_stock_name_frequency = AsyncMock(return_value={"贵州茅台": 1})
        mdao.get_telegraph_news_for_stocks = AsyncMock(return_value=_mk_df([]))
        rows = await svc.get_stock_day_news("600519.SH", None, datetime.date(2026, 10, 12))
        assert len(rows) == 1
        assert rows[0]["sentiment_score"] is None
        assert rows[0]["sentiment_conf"] is None

    @pytest.mark.asyncio
    async def test_market_prefix_excluded(self, service):
        """【市场】前缀快讯即使命中个股名也不进个股日明细（与个股桶互斥）。"""
        svc, mdao, _ = service
        mdao.get_scored_stock_news = AsyncMock(return_value=_mk_df([]))
        mdao.get_telegraph_news_for_stocks = AsyncMock(
            return_value=_mk_df([_db_row(_cst(2026, 10, 12, 10, 0), 0.5, 1.0, content="【市场】贵州茅台领涨")])
        )
        assert await svc.get_stock_day_news("600519.SH", "贵州茅台", datetime.date(2026, 10, 12)) == []

    @pytest.mark.asyncio
    async def test_invalid_args_return_empty(self, service):
        svc, mdao, _ = service
        assert await svc.get_stock_day_news("", None, datetime.date(2026, 10, 12)) == []
        assert await svc.get_stock_day_news("600519.SH", None, None) == []
        mdao.get_scored_stock_news.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_prev_trade_day_returns_empty(self, service):
        """trade_date 为日历首个交易日（无前一交易日）→ 空明细。"""
        svc, mdao, calendar = service
        calendar.get_trade_dates = AsyncMock(return_value=[datetime.date(2026, 10, 12)])
        assert await svc.get_stock_day_news("600519.SH", None, datetime.date(2026, 10, 12)) == []
        mdao.get_scored_stock_news.assert_not_called()

    @pytest.mark.asyncio
    async def test_calendar_unavailable_returns_empty(self, service):
        svc, mdao, calendar = service
        calendar.get_trade_dates = AsyncMock(return_value=[])
        assert await svc.get_stock_day_news("600519.SH", None, datetime.date(2026, 10, 12)) == []
        mdao.get_scored_stock_news.assert_not_called()


# ---------------------------------------------------------------------------
# DailySentimentPoint 契约
# ---------------------------------------------------------------------------


def test_daily_point_is_frozen():
    point = DailySentimentPoint(
        trade_date=datetime.date(2026, 10, 12), index=None, sample_count=0, sample_insufficient=False
    )
    with pytest.raises(dataclasses.FrozenInstanceError) as exc_info:
        point.index = 0.5  # type: ignore[misc]  # [reason: 故意验证 frozen 契约]
    assert "index" in str(exc_info.value)  # 弱断言修复：验证异常指向被改字段


def test_model_tag_none_when_not_loaded():
    """scorer.model_tag：未加载/未配置 → None（R21 缺失不伪装；截断逻辑见
    test_news_subscription_service 的载荷用例）。"""
    from services.news_sentiment_scorer import NewsSentimentScorer

    assert NewsSentimentScorer().model_tag is None


# ---------------------------------------------------------------------------
# D5-03：未评分文档覆盖缺口（unscored_count）
# ---------------------------------------------------------------------------


def test_unscored_rows_counted_not_aggregated():
    """R21：不可用行不计入指数，按原因分日计数（缺失→unscored，异常→invalid）。"""
    rows = [
        _row(_cst(2026, 10, 12, 10, 0), None, None),
        _row(_cst(2026, 10, 12, 11, 0), 0.6, 0.8),
        _row(_cst(2026, 10, 12, 12, 0), float("nan"), 0.5),
    ]
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 12, 15, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
    assert target.sample_count == 1  # 只有有限 score/conf 行参与聚合
    assert target.unscored_count == 1  # 字段缺失：尚未评分
    assert target.invalid_count == 1  # NaN：异常模型输出，不并入未评分


def test_unscored_only_day_index_none_but_count_exposed():
    """有文档但全部未评分：index=None（不填 0），unscored_count 明确暴露（不伪装无新闻）。"""
    rows = [_row(_cst(2026, 10, 12, 10, 0), None, None)]
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 12, 15, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
    assert target.index is None
    assert target.unscored_count == 1


def test_future_unscored_rows_not_counted_when_as_of():
    """as_of 之后发布的未评分文档被剔除（防未来信息泄漏），不计入覆盖缺口。"""
    rows = [_row(_cst(2026, 10, 12, 16, 0), None, None)]  # 晚于 as_of 15:00
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 12, 15, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
    assert target.unscored_count == 0


def test_post_close_unscored_only_exposed_for_next_trade_day():
    """D06-08：收盘后仅未评分公告 → 次一交易日仍输出点位（R21：不伪装为无新闻）。

    该日不在 ``buckets``（无可用分数），若输出日期只取 ``buckets`` 会整点消失。
    """
    rows = [_row(_cst(2026, 10, 13, 16, 0), None, None, "announcement")]  # ≥15:00 → 10-14
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 16, 0), days=7)
    assert points[-1].trade_date == datetime.date(2026, 10, 14)
    assert points[-1].index is None
    assert points[-1].sample_count == 0
    assert points[-1].unscored_count == 1


# ---------------------------------------------------------------------------
# D07-10：score / conf 合法域校验（越界值不得进入分子分母）
# ---------------------------------------------------------------------------


def test_negative_conf_does_not_distort_index():
    """D07-10 复现：conf=-0.4 使分母 Σ(conf×w) 相消。

    修复前：Σ(score×conf×w)=0.6+0.4=1.0、Σ(conf×w)=0.6−0.4=0.2 → index=5.0（越界 5 倍）。
    修复后：该行不参与分子分母，指数仅由合法行给出且落在 [-1, 1]。
    """
    rows = [
        _row(_cst(2026, 10, 12, 9, 0), 1.0, 0.6),
        _row(_cst(2026, 10, 12, 10, 0), -1.0, -0.4),
    ]
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
    index = target.index
    assert index is not None
    assert target.sample_count == 1
    assert index == pytest.approx(1.0)
    assert -1.0 <= index <= 1.0
    assert target.unscored_count == 0
    assert target.invalid_count == 1  # 越界行如实暴露为「异常」，不静默丢弃也不并入未评分


@pytest.mark.parametrize(
    ("score", "conf"),
    [
        (1.5, 1.0),  # score 超上界
        (-1.2, 1.0),  # score 超下界
        (1.0, -0.4),  # conf 为负（分母相消/翻负）
        (1.0, 1.01),  # conf 超上界
        (float("inf"), 1.0),  # 非有限
        (1.0, float("nan")),  # 非有限
    ],
)
def test_out_of_range_values_excluded_and_counted(score, conf):
    """D07-10：越界/非有限值不计入聚合，按交易日计入 invalid_count（R21）。"""
    rows = [
        _row(_cst(2026, 10, 12, 9, 0), score, conf),
        _row(_cst(2026, 10, 12, 10, 0), 0.5, 1.0),
    ]
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
    assert target.sample_count == 1
    assert target.index == pytest.approx(0.5)
    assert target.invalid_count == 1
    assert target.unscored_count == 0


def test_out_of_range_only_day_is_none_not_zero():
    """全程越界：index=None（不填 0/不伪造中性），invalid_count 暴露覆盖缺口。"""
    rows = [_row(_cst(2026, 10, 12, 9, 0), 3.0, 1.0)]
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
    assert target.index is None
    assert target.sample_count == 0
    assert target.sample_insufficient is False
    assert target.invalid_count == 1
    assert target.unscored_count == 0


def test_zero_confidence_still_valid_domain():
    """conf=0 属合法域边界：仍参与 sample_count，分母 0 → index=None（不视为越界）。"""
    rows = [_row(_cst(2026, 10, 12, 9, 0), 0.8, 0.0)]
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
    assert target.sample_count == 1
    assert target.index is None
    assert target.unscored_count == 0
    assert target.invalid_count == 0  # conf=0 是合法边界，不是异常输出


# ---------------------------------------------------------------------------
# D07-10 收尾：未评分（字段缺失）与异常（非有限/越界）口径分离
# ---------------------------------------------------------------------------


def test_missing_fields_counted_as_unscored_only():
    """score/conf 任一为 None → 尚未评分（unscored），不计入 invalid。"""
    rows = [
        _row(_cst(2026, 10, 12, 9, 0), None, None),
        _row(_cst(2026, 10, 12, 10, 0), 0.6, None),
        _row(_cst(2026, 10, 12, 11, 0), None, 0.8),
    ]
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
    assert target.unscored_count == 3
    assert target.invalid_count == 0
    assert target.sample_count == 0
    assert target.index is None


@pytest.mark.parametrize(
    ("score", "conf"),
    [
        (float("nan"), 0.5),
        (float("inf"), 0.5),
        (float("-inf"), 0.5),
        (0.5, float("nan")),
        (1.5, 1.0),
        (0.5, 1.2),
    ],
)
def test_non_finite_or_out_of_range_counted_as_invalid_only(score, conf):
    """非有限/越界 → 异常模型输出（invalid），不得并入「未评分」（R21）。"""
    rows = [_row(_cst(2026, 10, 12, 9, 0), score, conf)]
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
    assert target.invalid_count == 1
    assert target.unscored_count == 0
    assert target.index is None


def test_mixed_unscored_and_invalid_same_day_kept_separate():
    """同日两类共存：各自计数，互不折算（禁止 invalid 折进 unscored 或反向）。"""
    rows = [
        _row(_cst(2026, 10, 12, 9, 0), None, None),
        _row(_cst(2026, 10, 12, 10, 0), 2.0, 1.0),
        _row(_cst(2026, 10, 12, 11, 0), 0.4, 0.9),
    ]
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 10, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
    assert target.unscored_count == 1
    assert target.invalid_count == 1
    assert target.sample_count == 1
    assert target.index == pytest.approx(0.4)


def test_post_close_invalid_only_exposed_for_next_trade_day():
    """收盘后仅有异常文档：次一交易日点位仍输出（不得因 index 缺失而整日消失）。"""
    rows = [_row(_cst(2026, 10, 13, 16, 0), 3.0, 1.0, "announcement")]  # ≥15:00 → 10-14
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 13, 16, 0), days=7)
    assert points[-1].trade_date == datetime.date(2026, 10, 14)
    assert points[-1].index is None
    assert points[-1].invalid_count == 1
    assert points[-1].unscored_count == 0


# ---------------------------------------------------------------------------
# D07-10：休市期发布、归属当日的新闻自开盘（09:30 CST）起算衰减
# ---------------------------------------------------------------------------


def test_pre_holiday_announcement_keeps_weight_on_first_trading_day():
    """长假前收盘后的利空公告，节后首日不得被自然衰减压至归零。

    2-13 16:00 发布 → 归属节后首个交易日 2-24（R24）；as_of=2-24 10:00。
    修复前：Δt=258h → 权重 1.5×0.5^64.5≈5.8e-20，指数被当日快讯拉成 +1.0；
    修复后：自 2-24 09:30 起算 → Δt=0.5h → 权重 1.5×0.5^0.125≈1.375，指数为负。
    """
    rows = [
        _row(_cst(2026, 2, 13, 16, 0), -1.0, 1.0, "announcement"),
        _row(_cst(2026, 2, 24, 10, 0), 1.0, 1.0, "telegraph"),
    ]
    points = aggregate_daily(rows, _SPRING_FESTIVAL_TRADE_DAYS, as_of=_cst(2026, 2, 24, 10, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 2, 24))
    ann_weight = 1.5 * 0.5 ** (0.5 / 4.0)  # 09:30 → 10:00
    tele_weight = 0.8  # Δt = 0
    index = target.index
    assert index is not None
    assert target.sample_count == 2
    assert index == pytest.approx((-ann_weight + tele_weight) / (ann_weight + tele_weight))
    assert index < 0.0  # 修复前为 +1.0（节前利空被抹平），符号即失真证据


def test_weekend_news_decays_from_next_trading_day_open():
    """周末（非交易日）新闻归属下周一：衰减自周一 09:30 起算，不跨周末累计 46h。"""
    rows = [
        _row(_cst(2026, 10, 9, 16, 0), 1.0, 1.0),  # 周五盘后 → 10-12
        _row(_cst(2026, 10, 12, 10, 0), -1.0, 1.0),  # Δt = 0
    ]
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 12, 10, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
    weekend_weight = 0.5 ** (0.5 / 4.0)  # 09:30 → 10:00
    assert target.index == pytest.approx((weekend_weight - 1.0) / (weekend_weight + 1.0))


def test_pre_open_as_of_does_not_inflate_weight():
    """as_of 早于开盘（08:00）：Δt 取下界 0，权重上界仍为来源权重（不被负 Δt 放大）。"""
    rows = [
        _row(_cst(2026, 10, 12, 7, 0), 1.0, 1.0),
        _row(_cst(2026, 10, 9, 16, 0), -1.0, 1.0, "announcement"),  # 周五盘后 → 10-12
    ]
    points = aggregate_daily(rows, TRADE_DAYS, as_of=_cst(2026, 10, 12, 8, 0), days=7)
    target = next(p for p in points if p.trade_date == datetime.date(2026, 10, 12))
    # 两行均锚定 09:30 → 无衰减：Σ(score×conf×w)=1.0−1.5、Σ(conf×w)=1.0+1.5
    index = target.index
    assert index is not None
    assert index == pytest.approx((1.0 - 1.5) / (1.0 + 1.5))
    assert -1.0 <= index <= 1.0
