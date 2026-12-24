# pyright: reportArgumentType=false
# 本文件含 mock/monkey-patch 模式，pyright 无法验证替身类兼容性；局部禁用告警。

import datetime
import logging
import time

import numpy as np
import pytest
import pandas as pd
from unittest.mock import patch, MagicMock, AsyncMock

import data.external.news_fetcher as nf_mod
from data.external.news_fetcher import NewsFetcher, _cell_str, _parse_news_time
from data.news_match import dedupe_documents
from utils.time_utils import CST_TZ, to_utc_for_db

pytestmark = [pytest.mark.unit, pytest.mark.no_auto_mock]

# N3-4 patch 目标与 HTML 构造（与 test_news_fetcher.py 同款）
_SINA_FETCH_SYNC = "data.external.news_sources.sina_stock.fetch_page_sync"
# N3-5：巨潮官方公告层的接缝（默认钉为「不可用」，让既有断言继续覆盖 akshare 回退层语义）
_CNINFO_LAYER = "data.external.news_fetcher._fetch_cninfo_announcements"
_CNINFO_OPEN_CLIENT = "data.external.news_fetcher._open_cninfo_client"
_CNINFO_FETCH_PAGE_SYNC = "data.external.news_sources.cninfo.fetch_page_sync"
_CNINFO_FETCH_ORG_ID_SYNC = "data.external.news_sources.cninfo.fetch_org_id_sync"
_DATELIST_OPEN = '<div class="datelist"><ul>'
_DATELIST_CLOSE = "</ul></div>"


def _sina_html_row(date_s: str, time_s: str, url: str, title: str) -> str:
    """构造符合 sina_stock.LIST_ROW_RE 的一行新闻 HTML（与真实页面行格式一致）。"""
    return f"&nbsp;&nbsp;&nbsp;&nbsp;{date_s}&nbsp;{time_s}&nbsp;&nbsp;<a target='_blank' href='{url}'>{title}</a> <br>"


def _sina_html(rows: list[tuple[str, str, str, str]]) -> str:
    """把 (日期, 时间, URL, 标题) 行列表拼为完整 HTML（含列表容器包络，供 mock fetch_page_sync 返回）。"""
    return _DATELIST_OPEN + "".join(_sina_html_row(*row) for row in rows) + _DATELIST_CLOSE


def _recent_row(minutes_ago: int, url: str, title: str) -> tuple[str, str, str, str]:
    """构造「当前时刻前 N 分钟」的合法行，避免被窗口上界过滤剔除（D5-08）。"""
    dt = datetime.datetime.now() - datetime.timedelta(minutes=minutes_ago)
    return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M"), url, title


@pytest.fixture(autouse=True)
def _mock_akshare_shared_limiter():
    """review08-B4：mock 共享限速器（与 test_news_fetcher.py 一致）。

    既有测试用 ThreadPoolManager side_effect 在事件循环线程直接执行 _fetch，
    而 TokenBucket.consume() 检测到 running loop 会抛 RuntimeError（生产环境
    _fetch_stock_news_core 在 IO 线程池线程执行、无 running loop，不会触发）。
    统一 mock 掉共享限速器使既有测试不受影响；限速行为由 TestSharedRateLimiter
    单独断言。
    """
    mock_limiter = MagicMock()
    mock_limiter.consume = MagicMock()
    with patch("data.external.news_fetcher.get_akshare_rate_limiter", return_value=mock_limiter):
        yield


@pytest.fixture(autouse=True)
def _disable_cninfo_announcement_layer(monkeypatch):
    """N3-5：把巨潮官方公告层钉为「不可用」，既有断言继续覆盖 akshare 回退层（D07-05）语义。

    官方层自身行为由 ``TestCninfoAnnouncementLayer`` 覆盖（该类覆盖本 fixture 以使用真实实现）。
    """
    monkeypatch.setattr(_CNINFO_LAYER, lambda *args, **kwargs: None)


# ---------- D03-07：巨潮公告单元格清洗（NaN/None 不得字符串化为 "nan"/"None"） ----------
class TestCellStr:
    def test_missing_column_returns_empty(self):
        row = pd.Series({"公告标题": "标题"})
        assert _cell_str(row, None) == ""
        assert _cell_str(row, "不存在的列") == ""

    def test_none_and_nan_return_empty(self):
        row = pd.Series({"公告链接": None, "公告标题": float("nan")})
        assert _cell_str(row, "公告链接") == ""
        assert _cell_str(row, "公告标题") == ""

    def test_normal_value_stripped(self):
        row = pd.Series({"公告链接": "  http://cninfo/a  "})
        assert _cell_str(row, "公告链接") == "http://cninfo/a"


# ---------- _parse_news_time 时间口径 ----------
class TestParseNewsTime:
    def test_full_datetime_cst_to_utc_naive(self):
        dt = _parse_news_time("2024-06-15 10:00:00")
        expected = to_utc_for_db(datetime.datetime(2024, 6, 15, 10, 0, 0))
        assert dt == expected
        assert dt.tzinfo is None  # DB 存 UTC naive

    def test_day_only_uses_close_line_marker(self):
        # D07-05（R24）：仅日期不得回填 00:00（会把盘后公告前视归入披露当日盘中情绪桶），
        # 改为 CST 收盘线 15:00 的保守标记 → 归属恒为次一交易日（方向安全）。
        dt = _parse_news_time("2024-08-30", day_only=True)
        assert dt == to_utc_for_db(datetime.datetime(2024, 8, 30, 15, 0, 0))

    def test_day_only_without_flag_is_none(self):
        # 非 day_only 且只给日期（不含时间）→ 无法解析 → None
        assert _parse_news_time("2024-08-30") is None

    def test_day_only_with_existing_time_not_appended(self):
        # review08-D1 复核护栏：已含时间的输入原样解析，不再追加 00:00:00
        dt = _parse_news_time("2024-08-30 09:00:00", day_only=True)
        assert dt == to_utc_for_db(datetime.datetime(2024, 8, 30, 9, 0, 0))

    def test_empty_returns_none(self):
        assert _parse_news_time("") is None
        assert _parse_news_time(None, day_only=True) is None

    def test_bad_format_returns_none(self):
        assert _parse_news_time("not-a-time") is None

    def test_millisecond_suffix_parsed_to_utc_naive(self):
        # D03-10：带毫秒后缀不得整条丢弃；截取秒级前缀后按 CST → UTC 转换。
        dt = _parse_news_time("2026-04-01 09:30:00.123")
        assert dt == datetime.datetime(2026, 4, 1, 1, 30, 0)  # noqa: DTZ001 - UTC naive 期望值
        assert dt is not None and dt.tzinfo is None

    @pytest.mark.parametrize(
        "raw",
        ["2026-04-01 09:30:00.", "2026-04-01 09:30:00.1234", "2026-04-01T09:30:00", "2026-04-01 09:30:00.abc"],
    )
    def test_malformed_suffix_returns_none(self, raw):
        assert _parse_news_time(raw) is None


# ---------- get_stock_news_documents 合并双源 ----------
class TestGetStockNewsDocuments:
    @pytest.mark.asyncio
    async def test_empty_ts_code(self):
        result = await NewsFetcher.get_stock_news_documents("")
        assert result["docs"] == []
        assert result["coverage"] == {}

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._run_with_python_string_storage", side_effect=lambda f: f())
    @patch(_SINA_FETCH_SYNC)
    @patch("data.external.news_fetcher._get_akshare")
    async def test_merges_both_sources(self, mock_get_ak, mock_sina_fetch, mock_run, mock_tpm):
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        today = datetime.date.today()
        diff = datetime.timedelta(days=1)
        cninfo = pd.DataFrame(
            {
                "代码": ["600519"],
                "简称": ["贵州茅台"],
                "公告标题": ["2024年半年度报告"],
                "公告时间": [(today - diff).strftime("%Y-%m-%d")],
                "公告链接": ["http://cninfo/a"],
            }
        )
        # N3-4：news 层为新浪个股列表页（content 恒空串，列表页无正文）
        news_row = _recent_row(5, "http://sina/1", "银行股上涨")
        mock_sina_fetch.return_value = _sina_html([news_row])
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = cninfo

        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        # run_async 直接执行传入闭包，wait_for await 同一 coroutine 得到 (docs, coverage)
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda task_type, fn, *a, **k: fn() or (None, None))

        # 真实 wait_for 直接 await run_async 返回的 coroutine
        result = await NewsFetcher.get_stock_news_documents("600519.SH", window_days=30, limit=50)

        c = result["coverage"]
        assert c["announcement"] == "ok"
        assert c["news"] == "ok"
        kinds = sorted({d["source_kind"] for d in result["docs"]})
        assert kinds == ["announcement", "news"]
        ann = next(d for d in result["docs"] if d["source_kind"] == "announcement")
        nws = next(d for d in result["docs"] if d["source_kind"] == "news")
        assert ann["title"] == "2024年半年度报告"
        assert ann["url"] == "http://cninfo/a"
        assert ann["content"] == ""
        assert ann["publish_time"].tzinfo is None
        # review08-D1 / D07-05：公告仅日期（CST）→ 补收盘线 15:00 作保守标记后转 UTC naive
        # （前日 23:00 UTC naive），与 get_stock_news 同口径；time_precision 显式标注 day。
        assert ann["publish_time"] == to_utc_for_db(datetime.datetime.combine(today - diff, datetime.time(15, 0)))
        assert ann["time_precision"] == "day"
        assert nws["time_precision"] == "timestamp"
        assert nws["url"] == "http://sina/1"
        assert nws["content"] == ""
        # N3-4：新浪行内时间无秒补 :00（CST）→ UTC naive；D5-08 取「当前前 5 分钟」避免窗口上界剔除
        assert nws["publish_time"] == to_utc_for_db(
            datetime.datetime.strptime(f"{news_row[0]} {news_row[1]}", "%Y-%m-%d %H:%M")
        )

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._run_with_python_string_storage", side_effect=lambda f: f())
    @patch(_SINA_FETCH_SYNC)
    @patch("data.external.news_fetcher._get_akshare")
    async def test_limits_after_window_filter(self, mock_get_ak, mock_sina_fetch, mock_run, mock_tpm):
        """排序降序 + 窗口过滤后限量。"""
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        # N3-4：新浪层三行（列表页按时间降序给出），合并后仍按 publish_time 降序取前 2；
        # D5-08 用「当前前 N 分钟」构造，避免被窗口上界（now_utc）剔除
        mock_sina_fetch.return_value = _sina_html(
            [
                _recent_row(5, "http://e/1", "t1"),
                _recent_row(15, "http://e/2", "t2"),
                _recent_row(25, "http://e/3", "t3"),
            ]
        )
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = pd.DataFrame(
            {"公告标题": [], "公告时间": [], "公告链接": []}
        )

        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda task_type, fn, *a, **k: fn() or (None, None))

        result = await NewsFetcher.get_stock_news_documents("000001.SZ", window_days=30, limit=2)
        titles = [d["title"] for d in result["docs"]]
        assert len(titles) == 2
        assert titles == ["t1", "t2"]  # 降序取前 2

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._run_with_python_string_storage", side_effect=lambda f: f())
    @patch(_SINA_FETCH_SYNC)
    @patch("data.external.news_fetcher._get_akshare")
    async def test_cninfo_fail_still_returns_sina_with_coverage(self, mock_get_ak, mock_sina_fetch, mock_run, mock_tpm):
        """N3-4：巨潮层失败仍返回新浪个股新闻 + coverage 状态正确。"""
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        mock_ak.stock_zh_a_disclosure_report_cninfo.side_effect = Exception("cninfo down")
        now_dt = datetime.datetime.now()
        mock_sina_fetch.return_value = _sina_html(
            [
                (
                    now_dt.strftime("%Y-%m-%d"),
                    now_dt.strftime("%H:%M"),
                    "http://sina/1",
                    "新浪消息",
                )
            ]
        )
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda task_type, fn, *a, **k: fn() or (None, None))

        result = await NewsFetcher.get_stock_news_documents("000001.SZ")
        assert result["coverage"]["announcement"] == "fail"
        assert result["coverage"]["news"] == "ok"
        assert [d["source_kind"] for d in result["docs"]] == ["news"]

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._run_with_python_string_storage", side_effect=lambda f: f())
    @patch(_SINA_FETCH_SYNC)
    @patch("data.external.news_fetcher._get_akshare")
    async def test_missing_cninfo_url_stays_none_and_dedup_keeps_all(
        self, mock_get_ak, mock_sina_fetch, mock_run, mock_tpm
    ):
        """D03-07：缺失「公告链接」清洗为 None，不同公告不再按 URL 误去重。"""
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        diff = datetime.timedelta(days=1)
        cninfo = pd.DataFrame(
            {
                "代码": ["600519", "600519"],
                "简称": ["贵州茅台", "贵州茅台"],
                "公告标题": ["公告甲", "公告乙"],
                "公告时间": [(datetime.date.today() - diff).strftime("%Y-%m-%d")] * 2,
                # 缺失链接：NaN 与 None 均不得字符串化为 "nan"/"None"
                "公告链接": [np.nan, None],
            }
        )
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = cninfo
        mock_sina_fetch.return_value = _sina_html([])
        _run_tpm_inline(mock_tpm)

        result = await NewsFetcher.get_stock_news_documents("600519.SH", window_days=30, limit=50)

        ann_docs = [d for d in result["docs"] if d["source_kind"] == "announcement"]
        assert len(ann_docs) == 2
        assert all(d["url"] is None for d in ann_docs)
        kept, dropped = dedupe_documents(result["docs"])
        assert {d["title"] for d in kept} == {"公告甲", "公告乙"}
        assert dropped == []

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._get_akshare")
    async def test_timeout_returns_empty(self, mock_get_ak, mock_tpm):
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(return_value=MagicMock())

        def _raise_timeout(coro, *args, **kwargs):
            # 被替换的 wait_for 不会 await 传入的 coroutine，必须显式 close，
            # 否则 GC 期报 RuntimeWarning: coroutine ... was never awaited。
            coro.close()
            raise TimeoutError()

        with patch("data.external.news_fetcher.asyncio.wait_for", side_effect=_raise_timeout):
            result = await NewsFetcher.get_stock_news_documents("000001.SZ")
        assert result["docs"] == []
        assert result["coverage"] == {}


# ---------- D5-08：coverage 合法空表语义与窗口过滤 ----------
def _run_tpm_inline(mock_tpm) -> None:
    """让 ThreadPoolManager.run_async 在事件循环线程直接执行内核闭包（既有测试同款）。"""
    mock_tpm_instance = MagicMock()
    mock_tpm.return_value = mock_tpm_instance
    mock_tpm_instance.run_async = AsyncMock(side_effect=lambda task_type, fn, *a, **k: fn() or (None, None))


class TestCoverageSemantics:
    """D5-08：区间内真实无事件 ≠ 采集源故障（R21），拦截页 ≠ 合法空表。"""

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._run_with_python_string_storage", side_effect=lambda f: f())
    @patch(_SINA_FETCH_SYNC)
    @patch("data.external.news_fetcher._get_akshare")
    async def test_legit_empty_sources_mark_coverage_ok(self, mock_get_ak, mock_sina_fetch, mock_run, mock_tpm):
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        # 巨潮合法返回 0 条公告；新浪返回保留 datelist 包络的合法空列表
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = pd.DataFrame(
            {"公告标题": [], "公告时间": [], "公告链接": []}
        )
        mock_sina_fetch.return_value = _sina_html([])
        _run_tpm_inline(mock_tpm)

        result = await NewsFetcher.get_stock_news_documents("600519.SH", window_days=30, limit=50)

        assert result["coverage"] == {"announcement": "ok", "news": "ok"}
        assert result["docs"] == []

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._run_with_python_string_storage", side_effect=lambda f: f())
    @patch(_SINA_FETCH_SYNC)
    @patch("data.external.news_fetcher._get_akshare")
    async def test_sina_missing_envelope_marks_news_fail(self, mock_get_ak, mock_sina_fetch, mock_run, mock_tpm):
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = pd.DataFrame()
        # 无 datelist 包络的登录/拦截页：不得当作合法空表（禁止把异常吞成 ok）
        mock_sina_fetch.return_value = "<html><body>请登录后查看</body></html>"
        _run_tpm_inline(mock_tpm)

        result = await NewsFetcher.get_stock_news_documents("600519.SH")

        assert result["coverage"] == {"announcement": "ok", "news": "fail"}
        assert result["docs"] == []

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._fetch_stock_news_core")
    async def test_drops_missing_and_future_publish_time(self, mock_core, mock_tpm, caplog):
        """抓取层剔除 publish_time is None / 晚于窗口上界的条目并汇总告警（D5-08）。"""
        now_naive_utc = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        future = now_naive_utc + datetime.timedelta(days=1)
        past = now_naive_utc - datetime.timedelta(days=1)
        news_docs = [
            {
                "title": "缺时间",
                "publish_time": None,
                "url": "http://e/none",
                "content": "",
                "source_label": "sina_stock",
            },
            {
                "title": "未来时间",
                "publish_time": future,
                "url": "http://e/future",
                "content": "",
                "source_label": "sina_stock",
            },
            {
                "title": "窗口内",
                "publish_time": past,
                "url": "http://e/ok",
                "content": "",
                "source_label": "sina_stock",
            },
        ]
        mock_core.return_value = ([], news_docs, {"announcement": "ok", "news": "ok"})
        _run_tpm_inline(mock_tpm)

        with caplog.at_level(logging.WARNING, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_stock_news_documents("000001.SZ", window_days=30, limit=50)

        assert [d["title"] for d in result["docs"]] == ["窗口内"]
        assert result["coverage"]["news"] == "ok"
        assert any(
            "Dropped 1 documents with missing publish_time and 1 beyond window upper bound for 000001.SZ"
            in r.getMessage()
            for r in caplog.records
        )


class TestDayPrecisionWindowBound:
    """D07-05（R24）：仅日期公告的窗口上界按 CST 日期比较，不得误杀当日公告。"""

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._fetch_stock_news_core")
    async def test_today_announcement_kept_before_close(self, mock_core, mock_tpm):
        """10:00 CST 抓取：当日（15:00 标记）公告保留；次日公告仍按上界剔除。"""
        now_cst = datetime.datetime(2026, 10, 12, 10, 0, tzinfo=CST_TZ)
        today = now_cst.date()

        def _ann(title: str, day: datetime.date) -> dict:
            return {
                "title": title,
                "publish_time": to_utc_for_db(datetime.datetime.combine(day, datetime.time(15, 0))),
                "time_precision": "day",
                "url": f"http://cninfo/{title}",
                "content": "",
                "source_label": "巨潮公告",
            }

        mock_core.return_value = (
            [_ann("今日公告", today), _ann("次日公告", today + datetime.timedelta(days=1))],
            [],
            {"announcement": "ok", "news": "ok"},
        )
        _run_tpm_inline(mock_tpm)

        with patch("data.external.news_fetcher.get_now", return_value=now_cst):
            result = await NewsFetcher.get_stock_news_documents("000001.SZ", window_days=30, limit=50)

        assert [d["title"] for d in result["docs"]] == ["今日公告"]
        assert result["docs"][0]["time_precision"] == "day"
        assert result["coverage"]["announcement"] == "ok"

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._fetch_stock_news_core")
    async def test_day_precision_outside_window_dropped(self, mock_core, mock_tpm):
        """超出窗口下界（now - window_days）的 day 精度条目仍被剔除。"""
        now_cst = datetime.datetime(2026, 10, 12, 10, 0, tzinfo=CST_TZ)
        old_day = now_cst.date() - datetime.timedelta(days=90)
        mock_core.return_value = (
            [
                {
                    "title": "过期公告",
                    "publish_time": to_utc_for_db(datetime.datetime.combine(old_day, datetime.time(15, 0))),
                    "time_precision": "day",
                    "url": "",
                    "content": "",
                    "source_label": "巨潮公告",
                }
            ],
            [],
            {"announcement": "ok", "news": "ok"},
        )
        _run_tpm_inline(mock_tpm)

        with patch("data.external.news_fetcher.get_now", return_value=now_cst):
            result = await NewsFetcher.get_stock_news_documents("000001.SZ", window_days=30, limit=50)

        assert result["docs"] == []


# ---------- N3-5：巨潮官方公告层（毫秒精度，按个股过滤 + 分页 + 降级） ----------
_ORG_ID = "9900045234"


class _FakeCninfoClient:
    """满足 ``with _open_cninfo_client() as client`` 的最简同步客户端替身。"""

    def __enter__(self) -> "_FakeCninfoClient":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False


def _recent_ms(minutes_ago: int = 30) -> tuple[int, datetime.datetime]:
    """构造「当前时刻前 N 分钟」的毫秒时间戳 + 其对应的 UTC tz-naive 期望值。"""
    moment = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=minutes_ago)
    milliseconds = int(moment.timestamp() * 1000)
    expected = datetime.datetime.fromtimestamp(milliseconds / 1000.0, tz=datetime.UTC).replace(tzinfo=None)
    return milliseconds, expected


def _announcement(
    announcement_id: str,
    *,
    sec_code: str = "300638",
    milliseconds: int | None = None,
    title: str = "关于获得药品注册证书的公告",
    adjunct: str = "/finalpage/2026-09-28/1225586203.PDF",
) -> dict:
    return {
        "announcementId": announcement_id,
        "secCode": sec_code,
        "secName": "广和通",
        "announcementTitle": title,
        "announcementTime": milliseconds,
        "adjunctUrl": adjunct,
        "pageColumn": "SZCY",
    }


def _page(announcements: list[dict], *, total: int = 1, has_more: bool = False, total_pages: int = 1) -> dict:
    return {
        "announcements": announcements,
        "totalRecordNum": total,
        "totalAnnouncement": total,
        "hasMore": has_more,
        "totalpages": total_pages,
    }


class TestCninfoAnnouncementLayer:
    """巨潮官方公告层：按个股过滤、毫秒精度标注、分页边界与失败降级（N3-5 / R24 / R21）。"""

    @pytest.fixture(autouse=True)
    def _disable_cninfo_announcement_layer(self):
        """覆盖模块级同名 autouse：本类直接测试官方层真实实现（不钉为不可用）。"""
        yield

    def test_per_stock_filter_and_exact_precision(self):
        """按个股过滤参数正确；``announcementTime`` 毫秒 → 精确时刻 + ``time_precision="timestamp"``。"""
        milliseconds, expected = _recent_ms()
        payload = _page([_announcement("1225586203", milliseconds=milliseconds)])
        fetch_page = MagicMock(return_value=payload)

        with (
            patch(_CNINFO_OPEN_CLIENT, return_value=_FakeCninfoClient()),
            patch(_CNINFO_FETCH_ORG_ID_SYNC, return_value=_ORG_ID),
            patch(_CNINFO_FETCH_PAGE_SYNC, fetch_page),
        ):
            docs = nf_mod._fetch_cninfo_announcements("300638", "300638.SZ")

        assert docs is not None
        assert len(docs) == 1
        doc = docs[0]
        # 毫秒时间戳 = 精确时刻：不得标注为 day（R21：精度不得伪装，也不得降级标注）
        assert doc["time_precision"] == "timestamp"
        assert doc["publish_time"] == expected
        assert doc["publish_time"].tzinfo is None
        assert doc["source_label"] == "巨潮公告"
        assert doc["url"] == "https://static.cninfo.com.cn/finalpage/2026-09-28/1225586203.PDF"

        # 请求形态：按个股过滤（stock=代码,orgId）+ 沪深京板块列 + 回看窗口
        args, kwargs = fetch_page.call_args
        assert args[1] == "szse"
        assert kwargs["stock"] == f"300638,{_ORG_ID}"
        assert kwargs["page_num"] == 1

    def test_announcement_of_other_stock_is_dropped(self):
        """防御性：按个股过滤后仍出现他股条目时不得错误归属到当前标的（R24）。"""
        milliseconds, _ = _recent_ms()
        payload = _page([_announcement("1", sec_code="000001", milliseconds=milliseconds)])

        with (
            patch(_CNINFO_OPEN_CLIENT, return_value=_FakeCninfoClient()),
            patch(_CNINFO_FETCH_ORG_ID_SYNC, return_value=_ORG_ID),
            patch(_CNINFO_FETCH_PAGE_SYNC, MagicMock(return_value=payload)),
        ):
            docs = nf_mod._fetch_cninfo_announcements("300638", "300638.SZ")

        assert docs == []

    def test_paginates_until_has_more_false(self):
        """分页：``hasMore=True`` 时继续翻页，``hasMore=False`` 立即停止。"""
        first_ms, _ = _recent_ms(10)
        second_ms, _ = _recent_ms(20)
        pages = [
            _page([_announcement("1", milliseconds=first_ms)], total=2, has_more=True, total_pages=2),
            _page([_announcement("2", milliseconds=second_ms)], total=2, has_more=False, total_pages=2),
        ]
        fetch_page = MagicMock(side_effect=pages)

        with (
            patch(_CNINFO_OPEN_CLIENT, return_value=_FakeCninfoClient()),
            patch(_CNINFO_FETCH_ORG_ID_SYNC, return_value=_ORG_ID),
            patch(_CNINFO_FETCH_PAGE_SYNC, fetch_page),
        ):
            docs = nf_mod._fetch_cninfo_announcements("300638", "300638.SZ")

        assert fetch_page.call_count == 2
        assert [call.kwargs["page_num"] for call in fetch_page.call_args_list] == [1, 2]
        assert docs is not None
        assert len(docs) == 2
        # 时间降序（最新在前）
        assert docs[0]["publish_time"] >= docs[1]["publish_time"]

    def test_truncates_at_max_pages_with_warning(self, caplog):
        """分页上限：触顶且上游仍有更多时显式告警（不静默截断成「无公告」）。"""
        milliseconds, _ = _recent_ms()
        payload = _page([_announcement("1", milliseconds=milliseconds)], total=999, has_more=True, total_pages=34)
        fetch_page = MagicMock(return_value=payload)

        with (
            patch(_CNINFO_OPEN_CLIENT, return_value=_FakeCninfoClient()),
            patch(_CNINFO_FETCH_ORG_ID_SYNC, return_value=_ORG_ID),
            patch(_CNINFO_FETCH_PAGE_SYNC, fetch_page),
            caplog.at_level(logging.WARNING, logger="data.external.news_fetcher"),
        ):
            docs = nf_mod._fetch_cninfo_announcements("300638", "300638.SZ")

        assert fetch_page.call_count == nf_mod._CNINFO_ANNOUNCEMENT_MAX_PAGES
        assert docs is not None and len(docs) == nf_mod._CNINFO_ANNOUNCEMENT_MAX_PAGES
        assert any("truncated at" in record.getMessage() for record in caplog.records)

    def test_budget_exhaustion_stops_pagination_with_warning(self, caplog):
        """时间预算耗尽：停止翻页并告警（避免单只股票耗尽 IO 池槽位）。"""
        milliseconds, _ = _recent_ms()
        payload = _page([_announcement("1", milliseconds=milliseconds)], total=999, has_more=True, total_pages=34)
        fetch_page = MagicMock(return_value=payload)
        with (
            patch(_CNINFO_OPEN_CLIENT, return_value=_FakeCninfoClient()),
            patch(_CNINFO_FETCH_ORG_ID_SYNC, return_value=_ORG_ID),
            patch(_CNINFO_FETCH_PAGE_SYNC, fetch_page),
            patch.object(nf_mod, "_CNINFO_ANNOUNCEMENT_BUDGET_SECONDS", -1.0),
            caplog.at_level(logging.WARNING, logger="data.external.news_fetcher"),
        ):
            nf_mod._fetch_cninfo_announcements("300638", "300638.SZ")

        assert fetch_page.call_count == 1
        assert any("truncated at" in record.getMessage() for record in caplog.records)

    def test_unexpected_envelope_returns_none(self):
        """响应结构漂移（缺 envelope）→ 返回 None 交由 akshare 回退层（不得当作「无公告」）。"""
        with (
            patch(_CNINFO_OPEN_CLIENT, return_value=_FakeCninfoClient()),
            patch(_CNINFO_FETCH_ORG_ID_SYNC, return_value=_ORG_ID),
            patch(_CNINFO_FETCH_PAGE_SYNC, MagicMock(return_value={"unexpected": "login-page"})),
        ):
            assert nf_mod._fetch_cninfo_announcements("300638", "300638.SZ") is None

    def test_transport_error_returns_none(self):
        """网络/HTTP 异常 → 返回 None（不抛出、不伪装成空结果）。"""
        with (
            patch(_CNINFO_OPEN_CLIENT, return_value=_FakeCninfoClient()),
            patch(_CNINFO_FETCH_ORG_ID_SYNC, return_value=_ORG_ID),
            patch(_CNINFO_FETCH_PAGE_SYNC, MagicMock(side_effect=RuntimeError("net down"))),
        ):
            assert nf_mod._fetch_cninfo_announcements("300638", "300638.SZ") is None

    def test_missing_org_id_returns_none(self):
        """股票列表取不到 orgId（非沪深京 / 退市 / 列表漂移）→ 返回 None 回落 akshare 层。"""
        fetch_page = MagicMock()
        with (
            patch(_CNINFO_OPEN_CLIENT, return_value=_FakeCninfoClient()),
            patch(_CNINFO_FETCH_ORG_ID_SYNC, return_value=None),
            patch(_CNINFO_FETCH_PAGE_SYNC, fetch_page),
        ):
            assert nf_mod._fetch_cninfo_announcements("300638", "300638.SZ") is None
        fetch_page.assert_not_called()

    def test_valid_empty_payload_returns_empty_list(self):
        """合法空结果（查询成功但区间内无公告）→ 空列表而非 None（D5-08 / R21）。"""
        with (
            patch(_CNINFO_OPEN_CLIENT, return_value=_FakeCninfoClient()),
            patch(_CNINFO_FETCH_ORG_ID_SYNC, return_value=_ORG_ID),
            patch(_CNINFO_FETCH_PAGE_SYNC, MagicMock(return_value=_page([], total=0, has_more=False))),
        ):
            assert nf_mod._fetch_cninfo_announcements("300638", "300638.SZ") == []

    def test_missing_announcement_time_keeps_none_and_is_not_faked(self, caplog):
        """``announcementTime`` 缺失 → ``publish_time=None``（R21：不得回填收盘线/当前时刻）。"""
        payload = _page([_announcement("1", milliseconds=None)])
        with (
            patch(_CNINFO_OPEN_CLIENT, return_value=_FakeCninfoClient()),
            patch(_CNINFO_FETCH_ORG_ID_SYNC, return_value=_ORG_ID),
            patch(_CNINFO_FETCH_PAGE_SYNC, MagicMock(return_value=payload)),
            caplog.at_level(logging.WARNING, logger="data.external.news_fetcher"),
        ):
            docs = nf_mod._fetch_cninfo_announcements("300638", "300638.SZ")

        assert docs is not None
        assert len(docs) == 1
        assert docs[0]["publish_time"] is None

    def test_non_millisecond_timestamp_dropped_as_implausible(self, caplog):
        """上游把毫秒漂移成秒时时间落在 1970 年 → 按异常剔除并告警（不得带错误时刻入库，R24）。"""
        seconds_value = int(time.time())  # 若被当作毫秒解析 → 1970-01-21 附近
        payload = _page([_announcement("1", milliseconds=seconds_value)])
        with (
            patch(_CNINFO_OPEN_CLIENT, return_value=_FakeCninfoClient()),
            patch(_CNINFO_FETCH_ORG_ID_SYNC, return_value=_ORG_ID),
            patch(_CNINFO_FETCH_PAGE_SYNC, MagicMock(return_value=payload)),
            caplog.at_level(logging.WARNING, logger="data.external.news_fetcher"),
        ):
            docs = nf_mod._fetch_cninfo_announcements("300638", "300638.SZ")

        assert docs == []
        assert any("implausible announcementTime" in record.getMessage() for record in caplog.records)

    def test_has_next_page_falls_back_to_total_pages(self):
        """``hasMore`` 缺失时用 ``totalpages`` 兜底判定是否有下一页（结构漂移下不丢页）。"""
        assert nf_mod._has_next_page({"has_more": None, "total_pages": 3}, 1) is True
        assert nf_mod._has_next_page({"has_more": False, "total_pages": 3}, 2) is False
        assert nf_mod._has_next_page({}, 1) is False

    def test_akshare_layer_returns_fail_when_result_is_none(self):
        """回退层：akshare 返回非 DataFrame/列表（``_ensure_dataframe`` → None）判 fail，不吞成 ok。"""
        with (
            patch("data.external.news_fetcher._get_akshare") as mock_get_ak,
            patch("data.external.news_fetcher._run_with_python_string_storage", side_effect=lambda f: f()),
        ):
            mock_get_ak.return_value.stock_zh_a_disclosure_report_cninfo.return_value = None
            assert nf_mod._fetch_akshare_announcements("300638", "300638.SZ") == ([], "fail")

    def test_open_cninfo_client_uses_short_timeout_and_form_headers(self):
        """同步客户端复用巨潮 UA/Referer 头并使用 5s 短超时（在外层 wait_for 15s 之内）。"""
        client = nf_mod._open_cninfo_client()
        try:
            assert client.timeout.read == nf_mod._CNINFO_ANNOUNCEMENT_TIMEOUT_SECONDS
            assert client.headers["X-Requested-With"] == "XMLHttpRequest"
            assert client.headers["Content-Type"].startswith("application/x-www-form-urlencoded")
        finally:
            client.close()

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch(_SINA_FETCH_SYNC, return_value='<div class="datelist"><ul></ul></div>')
    @patch("data.external.news_fetcher._get_akshare")
    async def test_official_layer_wins_and_akshare_not_called(self, mock_get_ak, mock_sina_fetch, mock_tpm):
        """官方层成功（含空）即定案：不调用 akshare；毫秒精度随 docs 透传到 documents 口径。"""
        milliseconds, expected = _recent_ms()
        _run_tpm_inline(mock_tpm)
        with (
            patch(_CNINFO_OPEN_CLIENT, return_value=_FakeCninfoClient()),
            patch(_CNINFO_FETCH_ORG_ID_SYNC, return_value=_ORG_ID),
            patch(
                _CNINFO_FETCH_PAGE_SYNC, MagicMock(return_value=_page([_announcement("1", milliseconds=milliseconds)]))
            ),
        ):
            result = await NewsFetcher.get_stock_news_documents("300638.SZ", window_days=30, limit=50)

        assert result["coverage"] == {"announcement": "ok", "news": "ok"}
        ann = next(d for d in result["docs"] if d["source_kind"] == "announcement")
        assert ann["time_precision"] == "timestamp"
        assert ann["publish_time"] == expected
        assert ann["url"] == "https://static.cninfo.com.cn/finalpage/2026-09-28/1225586203.PDF"
        mock_get_ak.return_value.stock_zh_a_disclosure_report_cninfo.assert_not_called()
