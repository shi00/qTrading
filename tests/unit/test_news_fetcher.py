import asyncio
import datetime
import json
import logging

import pytest
from unittest.mock import patch, MagicMock, AsyncMock
import pandas as pd

from data.external import news_fetcher as nf_mod
from data.external.news_fetcher import (
    NewsFetcher,
    _run_with_python_string_storage,
    _log_with_severity,
    _ensure_dataframe,
    _US_MOVES_CACHE,
    _SINA_CONSECUTIVE_EMPTY,
    _SINA_CONSECUTIVE_FAILURES,
    _SINA_EMPTY_THRESHOLD,
    _SINA_FAILURE_ERROR_INTERVAL,
)
from utils.time_utils import CST_TZ, to_utc_for_db
import httpx


def _wire_http_get(mock_client, mock_response):
    """B16: requests.get -> httpx.AsyncClient mock 适配。

    mock_client 是 patch("httpx.AsyncClient") 的类 mock；AsyncClient(...) 构造返回
    mock_client.return_value（实例）。async with 需要实例的 __aenter__ 返回自身，
    get 为 AsyncMock 返回 mock_response。
    """
    instance = mock_client.return_value
    instance.__aenter__ = AsyncMock(return_value=instance)
    instance.__aexit__ = AsyncMock(return_value=False)
    instance.get = AsyncMock(return_value=mock_response)
    return mock_response


_US_MOVES_JSONP_TEXT = (
    'IO({"data": ['
    '{"name": "NVDA", "cname": "英伟达", "price": "135.2", "diff": "3.2", "chg": "2.45"}, '
    '{"name": "TSLA", "cname": "特斯拉", "price": "200.0", "diff": "-2.0", "chg": "-1.0"}]});'
)
_US_MOVES_EXPECTED = "NVDA: 2.45%, TSLA: -1.0%"


def _us_moves_response() -> MagicMock:
    """新浪美股 JSONP 响应 mock（供 get_us_major_moves 的 AsyncClient 路径断言解析结果）。"""
    resp = MagicMock()
    resp.text = _US_MOVES_JSONP_TEXT
    return resp


def _us_moves_response_from_rows(rows: list[dict]) -> MagicMock:
    """按 rows 构造新浪美股 JSONP 响应 mock（缺键行即真实响应缺 chg 的情形）。"""
    resp = MagicMock()
    resp.text = f"IO({json.dumps({'data': rows})});"
    return resp


def _concept_jsonp_text(rows: list[tuple[str, str]]) -> str:
    """构造新浪 newFLJK.php 概念板块 JSONP 响应文本（B2 直连 HTTPS 后的解析输入）。

    rows: [(板块, 涨跌幅字符串), ...]。每行按新浪 13 列结构拼装：
    label,板块,公司家数,平均价格,涨跌额,涨跌幅,总成交量,总成交额,股票代码,
    个股-涨跌幅,个股-当前价,个股-涨跌额,股票名称。
    注意：与真实响应一致，JSONP 尾部无分号（json.loads(text[find("{") :]) 直接解析）。
    """
    items = []
    for i, (name, change) in enumerate(rows):
        fields = [
            f"gn_{i}",
            name,
            "50",
            "10.0",
            "0.1",
            change,
            "1000000",
            "5000000",
            "000001",
            "1.0",
            "10.0",
            "0.1",
            "股票A",
        ]
        items.append(f'"gn_{i}":"{",".join(fields)}"')
    return "var arr={" + ",".join(items) + "}"


# N3-4 patch 目标：news_fetcher 经模块属性调用新浪层，patch 模块属性即可隔离网络。
_SINA_FETCH_SYNC = "data.external.news_sources.sina_stock.fetch_page_sync"
_SINA_7X24_FETCH = "data.external.news_sources.sina_7x24.fetch_page"
_SINA_7X24_PARSE = "data.external.news_sources.sina_7x24.parse_feed_payload"
_S7X24_FALLBACK = "data.external.news_fetcher._fetch_sina_7x24_fallback"
# D03-10：合法空 feed 包络（区别于 HTTP 200 拦截页 / 错误 JSON），供成功路径用例复用。
_S7X24_VALID_PAYLOAD = {"result": {"data": {"feed": {"list": []}}}}


def _sina_html_row(date_s: str, time_s: str, url: str, title: str) -> str:
    """构造符合 sina_stock.LIST_ROW_RE 的一行新闻 HTML（与真实页面行格式一致）。"""
    return f"&nbsp;&nbsp;&nbsp;&nbsp;{date_s}&nbsp;{time_s}&nbsp;&nbsp;<a target='_blank' href='{url}'>{title}</a> <br>"


def _sina_html(rows: list[tuple[str, str, str, str]]) -> str:
    """把 (日期, 时间, URL, 标题) 行列表拼为完整 HTML（含 datelist 包络，供 mock fetch_page_sync 返回）。"""
    return '<div class="datelist"><ul>' + "".join(_sina_html_row(*row) for row in rows) + "</ul></div>"


pytestmark = [pytest.mark.unit, pytest.mark.no_auto_mock]


@pytest.fixture(autouse=True)
def clean_global_caches():
    _US_MOVES_CACHE.clear()
    _SINA_CONSECUTIVE_EMPTY.clear()
    _SINA_CONSECUTIVE_EMPTY["concept"] = 0
    _SINA_CONSECUTIVE_EMPTY["us_api"] = 0
    _SINA_CONSECUTIVE_FAILURES["concept"] = 0
    # 重置 CLS / 新浪 7x24 熔断器状态，防止测试间状态泄漏（N3-4 新增 7x24）
    nf_mod._CLS_CONSECUTIVE_FAILURES = 0
    nf_mod._CLS_CIRCUIT_OPENED_AT = 0.0
    nf_mod._CLS_HALF_OPEN_IN_FLIGHT = False
    nf_mod._S7X24_CONSECUTIVE_FAILURES = 0
    nf_mod._S7X24_CIRCUIT_OPENED_AT = 0.0
    nf_mod._S7X24_HALF_OPEN_IN_FLIGHT = False
    yield
    _US_MOVES_CACHE.clear()
    _SINA_CONSECUTIVE_EMPTY.clear()
    _SINA_CONSECUTIVE_EMPTY["concept"] = 0
    _SINA_CONSECUTIVE_EMPTY["us_api"] = 0
    _SINA_CONSECUTIVE_FAILURES["concept"] = 0
    nf_mod._CLS_CONSECUTIVE_FAILURES = 0
    nf_mod._CLS_CIRCUIT_OPENED_AT = 0.0
    nf_mod._CLS_HALF_OPEN_IN_FLIGHT = False
    nf_mod._S7X24_CONSECUTIVE_FAILURES = 0
    nf_mod._S7X24_CIRCUIT_OPENED_AT = 0.0
    nf_mod._S7X24_HALF_OPEN_IN_FLIGHT = False


@pytest.fixture(autouse=True)
def _mock_akshare_shared_limiter():
    """review08-B4：mock 共享限速器。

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
    """N3-5：把巨潮官方公告层钉为「不可用」，本文件既有断言继续覆盖 akshare 回退层（D07-05）。

    官方层行为（按个股过滤 / 分页 / 毫秒精度 / 降级）由
    ``tests/unit/test_news_fetcher_documents.py::TestCninfoAnnouncementLayer`` 覆盖。
    """
    monkeypatch.setattr("data.external.news_fetcher._fetch_cninfo_announcements", lambda *args, **kwargs: None)


class TestRunWithPythonStringStorage:
    def test_returns_fetcher_result(self):
        assert _run_with_python_string_storage(lambda: 42) == 42

    def test_restores_string_storage(self):
        original = pd.options.mode.string_storage
        _run_with_python_string_storage(lambda: None)
        assert pd.options.mode.string_storage == original

    def test_restores_on_exception(self):
        original = pd.options.mode.string_storage

        def bad_fetcher():
            raise ValueError("test")

        with pytest.raises(ValueError):
            _run_with_python_string_storage(bad_fetcher)
        assert pd.options.mode.string_storage == original


class TestGetStockNews:
    @pytest.mark.asyncio
    async def test_empty_ts_code(self):
        result = await NewsFetcher.get_stock_news("")
        assert result == []

    @pytest.mark.asyncio
    async def test_none_ts_code(self):
        result = await NewsFetcher.get_stock_news(None)
        assert result == []

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch(
        "data.external.news_fetcher._run_with_python_string_storage",
        side_effect=lambda f: f(),
    )
    @patch("data.external.news_fetcher._get_akshare")
    async def test_cninfo_success(self, mock_get_ak, mock_run, mock_tpm):
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        df_cninfo = pd.DataFrame(
            {
                "代码": ["000001"],
                "简称": ["平安银行"],
                "公告标题": ["2024年半年度报告"],
                "公告时间": ["2024-08-30"],
                "公告链接": ["http://example.com"],
            }
        )
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = df_cninfo

        future = MagicMock()
        future.result.return_value = [
            {
                "title": "2024年半年度报告",
                "publish_time": "2024-08-30 00:00:00",
                "source": "巨潮公告",
            }
        ]
        mock_tpm_instance.run_async = AsyncMock(return_value=future)

        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=lambda coro, *a, **kw: [coro.close(), []][1],
        ) as mock_wait:
            mock_wait.return_value = [
                {
                    "title": "2024年半年度报告",
                    "publish_time": "2024-08-30 00:00:00",
                    "source": "巨潮公告",
                }
            ]
            result = await NewsFetcher.get_stock_news("000001.SZ", limit=5)
            assert isinstance(result, list)

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    async def test_timeout(self, mock_tpm):
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(return_value=MagicMock())

        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=lambda coro, *a, **kw: [
                coro.close(),
                (_ for _ in ()).throw(TimeoutError()),
            ][1],
        ):
            result = await NewsFetcher.get_stock_news("000001.SZ")
            assert result == []

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    async def test_asyncio_timeout_error(self, mock_tpm):
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(return_value=MagicMock())

        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=lambda coro, *a, **kw: [
                coro.close(),
                (_ for _ in ()).throw(TimeoutError()),
            ][1],
        ):
            result = await NewsFetcher.get_stock_news("000001.SZ")
            assert result == []

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    async def test_dispatch_error(self, mock_tpm):
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(side_effect=Exception("dispatch error"))

        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=lambda coro, *a, **kw: [
                coro.close(),
                (_ for _ in ()).throw(Exception("dispatch error")),
            ][1],
        ):
            result = await NewsFetcher.get_stock_news("000001.SZ")
            assert result == []

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch(
        "data.external.news_fetcher._run_with_python_string_storage",
        side_effect=lambda f: f(),
    )
    @patch("data.external.news_fetcher._get_akshare")
    async def test_cninfo_fails_news_layer_fallback(self, mock_get_ak, mock_run, mock_tpm):
        """N3-4：巨潮层失败 → 新浪个股新闻层回退（wait_for mock 不执行内核，仅验证降级路径）。"""
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        mock_ak.stock_zh_a_disclosure_report_cninfo.side_effect = Exception("cninfo error")

        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance

        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=lambda coro, *a, **kw: [coro.close(), []][1],
        ) as mock_wait:
            mock_wait.return_value = [
                {
                    "title": "银行股上涨",
                    "publish_time": "2024-06-14 10:00:00",
                    "source": "sina_stock",
                }
            ]
            result = await NewsFetcher.get_stock_news("000001.SZ")
            assert isinstance(result, list)

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch(
        "data.external.news_fetcher._run_with_python_string_storage",
        side_effect=lambda f: f(),
    )
    @patch("data.external.news_fetcher._get_akshare")
    async def test_both_fail_returns_empty(self, mock_get_ak, mock_run, mock_tpm):
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        mock_ak.stock_zh_a_disclosure_report_cninfo.side_effect = Exception("cninfo error")
        mock_ak.stock_news_em.side_effect = Exception("em error")

        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance

        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=lambda coro, *a, **kw: [coro.close(), []][1],
        ) as mock_wait:
            mock_wait.return_value = []
            result = await NewsFetcher.get_stock_news("000001.SZ")
            assert result == []

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._run_with_python_string_storage")
    async def test_outer_exception(self, mock_run, mock_tpm):
        mock_run.side_effect = Exception("fatal error")
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance

        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=lambda coro, *a, **kw: [coro.close(), []][1],
        ) as mock_wait:
            mock_wait.return_value = []
            result = await NewsFetcher.get_stock_news("000001.SZ")
            assert result == []


class TestGetStockNewsThreadLeakMonitor:
    """data-P1-1a: 验证 get_stock_news timeout 时记录线程泄漏监控告警。

    根因：asyncio.wait_for 超时仅取消 asyncio.Future 的 await，底层
    ThreadPoolManager IO 线程中的 _fetch 无法被强制取消，会持续占用
    IO 池槽位直至自然返回。多次超时累积可能耗尽 IO 线程池 max_workers。
    """

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    async def test_timeout_logs_thread_leak_warning(self, mock_tpm, caplog):
        """timeout 触发时必须记录 'uncancelable' 关键字的警告日志。"""
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(return_value=MagicMock())

        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=lambda coro, *a, **kw: [
                coro.close(),
                (_ for _ in ()).throw(TimeoutError()),
            ][1],
        ):
            with caplog.at_level(logging.WARNING, logger="data.external.news_fetcher"):
                result = await NewsFetcher.get_stock_news("000001.SZ")

        assert result == []
        thread_leak_logs = [
            r for r in caplog.records if "uncancelable" in r.getMessage() and r.levelno == logging.WARNING
        ]
        assert len(thread_leak_logs) == 1, f"应记录 1 条线程泄漏警告，实际: {len(thread_leak_logs)}"


class TestGetLatestGlobalNews:
    """测试 get_latest_global_news —— 直连 CLS API + 熔断器。"""

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_success_with_data(self, mock_get, mock_tpm):
        """成功获取数据，ctime 秒级时间戳正确转换。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": {
                "roll_data": [
                    {"title": "重大新闻1", "content": "内容1", "ctime": 1718330400},
                    {"title": "重大新闻2", "content": "内容2", "ctime": 1718326800},
                ]
            }
        }
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        result = await NewsFetcher.get_latest_global_news(limit=5)
        assert isinstance(result, list)
        assert len(result) == 2
        assert result[0]["title"] == "重大新闻1"
        assert result[0]["time"] == "2024-06-14 10:00:00"

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_success_with_millisecond_ctime(self, mock_get, mock_tpm):
        """ctime 毫秒级时间戳自动检测并除以 1000。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": {
                "roll_data": [
                    {"title": "毫秒新闻", "content": "", "ctime": 1718330400000},
                ]
            }
        }
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        result = await NewsFetcher.get_latest_global_news(limit=5)
        assert len(result) == 1
        assert result[0]["time"] == "2024-06-14 10:00:00"

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_missing_ctime_is_skipped_with_warning(self, mock_get, mock_tpm, caplog):
        """ctime 缺失 → 条目被排除并告警，不得伪造成当前事件（NI-F01）。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": {
                "roll_data": [
                    {"title": "无时间戳", "content": "内容"},
                ]
            }
        }
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        with caplog.at_level(logging.WARNING, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_latest_global_news(limit=5)
        assert result == []
        assert any("missing or invalid publish time" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_success_with_invalid_ctime(self, mock_get, mock_tpm, caplog):
        """ctime 非法值时条目被排除并告警，不得回退 get_now()。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": {
                "roll_data": [
                    {"title": "非法时间", "content": "", "ctime": "not-a-number"},
                ]
            }
        }
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        with caplog.at_level(logging.WARNING, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_latest_global_news(limit=5)
        assert result == []
        assert any("missing or invalid publish time" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_mixed_items_only_valid_time_kept(self, mock_get, mock_tpm, caplog):
        """混合批次：仅保留时间可用的条目，缺失时间条目不进入结果集。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": {
                "roll_data": [
                    {"title": "有效时间", "content": "A", "ctime": 1718330400},
                    {"title": "缺失时间", "content": "B"},
                ]
            }
        }
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        with caplog.at_level(logging.WARNING, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_latest_global_news(limit=5)
        assert [d["title"] for d in result] == ["有效时间"]
        assert any("missing or invalid publish time" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_title_fallback_to_content(self, mock_get, mock_tpm):
        """title 缺失时回退到 content。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": {
                "roll_data": [
                    {"content": "内容作为标题", "ctime": 1718330400},
                ]
            }
        }
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        result = await NewsFetcher.get_latest_global_news(limit=5)
        assert result[0]["title"] == "内容作为标题"

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_empty_title_and_content_returns_no_title_code(self, mock_get, mock_tpm):
        """title 和 content 均空时返回业务 code "no_title"（data 层不感知 locale）。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": {
                "roll_data": [
                    {"title": "", "content": "", "ctime": 1718330400},
                ]
            }
        }
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        result = await NewsFetcher.get_latest_global_news(limit=5)
        assert result[0]["title"] == ""
        assert result[0]["title_code"] == "no_title"

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_empty_roll_data(self, mock_get, mock_tpm):
        """roll_data 为空列表时返回空列表。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {"data": {"roll_data": []}}
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        result = await NewsFetcher.get_latest_global_news()
        assert result == []

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_missing_data_structure(self, mock_get, mock_tpm):
        """返回 JSON 缺少 data/roll_data 键时返回空列表。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {"unexpected": "structure"}
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        result = await NewsFetcher.get_latest_global_news()
        assert result == []

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_runtime_error_does_not_trigger_circuit_breaker(self, mock_get):
        """RuntimeError（基础设施错误）不递增熔断计数。"""
        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = RuntimeError("no pool")

        result = await NewsFetcher.get_latest_global_news()
        assert result == []
        assert nf_mod._CLS_CONSECUTIVE_FAILURES == 0

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_httpx_connect_error_increments_circuit_breaker(self, mock_get, mock_tpm):
        """httpx 网络异常递增熔断计数（B16 迁移后 requests 已不在契约内）。"""
        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = httpx.ConnectError("network down")

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        result = await NewsFetcher.get_latest_global_news()
        assert result == []
        assert nf_mod._CLS_CONSECUTIVE_FAILURES == 1

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_http_error_increments_circuit_breaker(self, mock_get, mock_tpm):
        """HTTP 4xx/5xx 递增熔断计数。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "403 Forbidden",
            request=httpx.Request("GET", "https://example.com"),
            response=httpx.Response(403),
        )
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        result = await NewsFetcher.get_latest_global_news()
        assert result == []
        assert nf_mod._CLS_CONSECUTIVE_FAILURES == 1

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_limit_truncates_results(self, mock_get, mock_tpm):
        """limit 参数截断结果数量。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": {"roll_data": [{"title": f"新闻{i}", "content": "", "ctime": 1718330400 + i} for i in range(10)]}
        }
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        result = await NewsFetcher.get_latest_global_news(limit=3)
        assert len(result) == 3

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_sorted_desc_by_time(self, mock_get, mock_tpm):
        """结果按时间降序排列。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": {
                "roll_data": [
                    {"title": "旧新闻", "content": "", "ctime": 1718326800},
                    {"title": "新新闻", "content": "", "ctime": 1718330400},
                ]
            }
        }
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        result = await NewsFetcher.get_latest_global_news()
        assert result[0]["title"] == "新新闻"
        assert result[1]["title"] == "旧新闻"


class TestGetUsMajorMoves:
    @pytest.mark.asyncio
    async def test_cached_result(self):
        _US_MOVES_CACHE["result"] = "NVDA: 2.5%, TSLA: -1.2%"
        result = await NewsFetcher.get_us_major_moves()
        assert result == "NVDA: 2.5%, TSLA: -1.2%"

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_success_with_data(self, mock_get, mock_tpm):
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = 'IO({"data": [{"name": "NVDA", "cname": "英伟达", "price": "135.2", "diff": "3.2", "chg": "2.45"}, {"name": "TSLA", "cname": "特斯拉", "price": "200.0", "diff": "-2.0", "chg": "-1.0"}]});'
        _wire_http_get(mock_get, mock_resp)
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(
            return_value=[
                {
                    "name": "NVDA",
                    "cname": "英伟达",
                    "price": "135.2",
                    "diff": "3.2",
                    "chg": "2.45",
                },
                {
                    "name": "TSLA",
                    "cname": "特斯拉",
                    "price": "200.0",
                    "diff": "-2.0",
                    "chg": "-1.0",
                },
            ]
        )

        result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)
        assert "NVDA" in result

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_all_retries_fail(self, mock_get):
        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = Exception("network error")

        with patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock):
            result = await NewsFetcher.get_us_major_moves()
            assert isinstance(result, str)
            assert "unavailable" in result or "error" in result.lower()

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_error_summary_sanitized(self, mock_get):
        """R9：失败摘要经返回值进入 UI/AI 上下文，须脱敏异常文本中的凭证 / token。"""
        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = Exception(
            "proxy http://user:s3cr3t@127.0.0.1:7890 failed, token=abcd1234efgh"
        )

        with patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock):
            result = await NewsFetcher.get_us_major_moves()

        assert "unavailable" in result
        assert "s3cr3t" not in result
        assert "abcd1234efgh" not in result

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_jsonp_parse_failure(self, mock_get, mock_tpm):
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = "invalid response without jsonp"
        _wire_http_get(mock_get, mock_resp)
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(return_value=[])

        # 包络缺失 → 每次返回 None 触发退避重试（D07-11），单测用 AsyncMock 跳过等待。
        with patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock):
            result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_high_pct_movers(self, mock_get, mock_tpm):
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = (
            'IO({"data": [{"name": "UNKNOWN", "cname": "未知", "price": "10.0", "diff": "0.5", "chg": "5.0"}]});'
        )
        _wire_http_get(mock_get, mock_resp)
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(
            return_value=[
                {
                    "name": "UNKNOWN",
                    "cname": "未知",
                    "price": "10.0",
                    "diff": "0.5",
                    "chg": "5.0",
                },
            ]
        )

        result = await NewsFetcher.get_us_major_moves()
        assert "UNKNOWN" in result

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_no_giants_fallback(self, mock_get, mock_tpm):
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = 'IO({"data": [{"name": "SMALL1", "cname": "小公司1", "price": "1.0", "diff": "0.01", "chg": "0.5"}, {"name": "SMALL2", "cname": "小公司2", "price": "2.0", "diff": "0.02", "chg": "0.3"}, {"name": "SMALL3", "cname": "小公司3", "price": "3.0", "diff": "0.03", "chg": "0.1"}, {"name": "SMALL4", "cname": "小公司4", "price": "4.0", "diff": "0.04", "chg": "0.2"}, {"name": "SMALL5", "cname": "小公司5", "price": "5.0", "diff": "0.05", "chg": "0.4"}]});'
        _wire_http_get(mock_get, mock_resp)
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(
            return_value=[
                {"name": "SMALL1", "cname": "小公司1", "chg": "0.5"},
                {"name": "SMALL2", "cname": "小公司2", "chg": "0.3"},
                {"name": "SMALL3", "cname": "小公司3", "chg": "0.1"},
                {"name": "SMALL4", "cname": "小公司4", "chg": "0.2"},
                {"name": "SMALL5", "cname": "小公司5", "chg": "0.4"},
            ]
        )

        result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_invalid_chg_value(self, mock_get, mock_tpm):
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = (
            'IO({"data": [{"name": "NVDA", "cname": "英伟达", "price": "135.2", "diff": "3.2", "chg": "invalid"}]});'
        )
        _wire_http_get(mock_get, mock_resp)
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(
            return_value=[
                {
                    "name": "NVDA",
                    "cname": "英伟达",
                    "price": "135.2",
                    "diff": "3.2",
                    "chg": "invalid",
                },
            ]
        )

        result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_json_decode_error(self, mock_get, mock_tpm):
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = "IO(not valid json);"
        _wire_http_get(mock_get, mock_resp)
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(return_value=[])

        # 解析失败每次返回 None 触发退避重试（D07-11），单测用 AsyncMock 跳过等待。
        with patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock):
            result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_exception_in_processing(self, mock_get, mock_tpm):
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = 'IO({"data": [{"name": "NVDA"}]});'
        _wire_http_get(mock_get, mock_resp)
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(return_value=[{"name": "NVDA"}])

        result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)


class TestGetUsMajorMovesRetryRobustness:
    """D03-10：HTTP 5xx / 非法 JSONP 必须重试；合法空列表不重试。"""

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_http_500_retries_three_times(self, mock_client):
        """HTTP 500 经 raise_for_status 抛错 → MAX_RETRIES=3 次重试，最终返回不可用。"""
        mock_resp = MagicMock()
        mock_resp.text = 'IO({"data": []});'  # 文本本身合法：未走 raise_for_status 时会被误当成空数据
        request = httpx.Request("GET", "https://stock.finance.sina.com.cn/usstock/api/jsonp.php/IO/x")
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "500", request=request, response=httpx.Response(500, request=request)
        )
        _wire_http_get(mock_client, mock_resp)

        with patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock):
            result = await NewsFetcher.get_us_major_moves()

        assert "unavailable" in result
        assert mock_client.return_value.get.await_count == 3
        assert mock_resp.raise_for_status.call_count == 3

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_invalid_jsonp_structure_retries_three_times(self, mock_client):
        """JSONP 包络缺失 → 返回 None 触发重试，不得伪装成合法空数据。"""
        mock_resp = MagicMock()
        mock_resp.text = "no jsonp structure here"
        _wire_http_get(mock_client, mock_resp)

        with patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock):
            result = await NewsFetcher.get_us_major_moves()

        assert "unavailable" in result
        assert mock_client.return_value.get.await_count == 3

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_legal_empty_list_does_not_retry(self, mock_client):
        """合法空列表是成功响应（不重试），仅按现有契约返回不可用文案。"""
        mock_resp = MagicMock()
        mock_resp.text = 'IO({"data": []});'
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_us_major_moves()

        assert "unavailable" in result
        assert mock_client.return_value.get.await_count == 1


class TestUsMajorMovesUnknownChange:
    """AI-02（R21）：涨跌幅缺失/非法不得伪装 0%，真 0 必须保留。"""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("row", "expected"),
        [
            ({"name": "NVDA", "cname": "英伟达"}, "NVDA: 未知"),  # 缺 chg 键
            ({"name": "NVDA", "cname": "英伟达", "chg": None}, "NVDA: 未知"),
            ({"name": "NVDA", "cname": "英伟达", "chg": ""}, "NVDA: 未知"),
            ({"name": "NVDA", "cname": "英伟达", "chg": "   "}, "NVDA: 未知"),
            ({"name": "NVDA", "cname": "英伟达", "chg": "invalid"}, "NVDA: 未知"),
            ({"name": "NVDA", "cname": "英伟达", "chg": "nan"}, "NVDA: 未知"),
            ({"name": "NVDA", "cname": "英伟达", "chg": "NaN"}, "NVDA: 未知"),
            ({"name": "NVDA", "cname": "英伟达", "chg": "inf"}, "NVDA: 未知"),
            ({"name": "NVDA", "cname": "英伟达", "chg": "-inf"}, "NVDA: 未知"),
            ({"name": "NVDA", "cname": "英伟达", "chg": "1e400"}, "NVDA: 未知"),
            ({"name": "NVDA", "cname": "英伟达", "chg": True}, "NVDA: 未知"),
            ({"name": "NVDA", "cname": "英伟达", "chg": 0}, "NVDA: 0.0%"),  # 真 0 保留
            ({"name": "NVDA", "cname": "英伟达", "chg": "0.0"}, "NVDA: 0.0%"),
            ({"name": "NVDA", "cname": "英伟达", "chg": "2.45"}, "NVDA: 2.45%"),
            ({"name": "NVDA", "cname": "英伟达", "chg": -1.0}, "NVDA: -1.0%"),
            ({"name": "NVDA", "cname": "英伟达", "chg": 5}, "NVDA: 5.0%"),
        ],
    )
    @patch("httpx.AsyncClient")
    async def test_key_ticker_chg_matrix(self, mock_client, row, expected):
        _wire_http_get(mock_client, _us_moves_response_from_rows([row]))

        result = await NewsFetcher.get_us_major_moves()

        assert result == expected
        # 任何输入都不得把未知写成 0 / nan / inf
        if expected == "NVDA: 未知":
            assert "0.0%" not in result
            assert "nan" not in result.lower()
            assert "inf" not in result.lower()

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_unknown_result_cached_and_not_refetched(self, mock_client):
        _wire_http_get(mock_client, _us_moves_response_from_rows([{"name": "NVDA", "cname": "英伟达"}]))

        first = await NewsFetcher.get_us_major_moves()
        assert first == "NVDA: 未知"
        assert _US_MOVES_CACHE["result"] == "NVDA: 未知"

        second = await NewsFetcher.get_us_major_moves()
        assert second == "NVDA: 未知"
        mock_client.return_value.get.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_non_key_ticker_kept_only_when_known_and_above_threshold(self, mock_client):
        rows = [
            {"name": "BIGUP", "cname": "大涨", "chg": "5.0"},
            {"name": "BIGBAD", "cname": "坏值", "chg": "nan"},
            {"name": "SMALL", "cname": "小涨", "chg": "0.5"},
            {"name": "FLAT", "cname": "平盘", "chg": "0"},
        ]
        _wire_http_get(mock_client, _us_moves_response_from_rows(rows))

        result = await NewsFetcher.get_us_major_moves()

        # 非重点仅 |涨跌幅|>3 且数值已知者进入；未知/小幅值不改写为 0
        assert result == "BIGUP: 5.0%"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_fallback_skips_unknown_but_keeps_true_zero(self, mock_client):
        rows = [
            {"name": "SMALL1", "cname": "小公司1"},
            {"name": "SMALL2", "cname": "小公司2", "chg": "0.3"},
            {"name": "SMALL3", "cname": "小公司3", "chg": None},
            {"name": "SMALL4", "cname": "小公司4", "chg": "-0.2"},
            {"name": "SMALL5", "cname": "小公司5", "chg": "0"},
        ]
        _wire_http_get(mock_client, _us_moves_response_from_rows(rows))

        result = await NewsFetcher.get_us_major_moves()

        assert result == "SMALL2: 0.3%, SMALL4: -0.2%, SMALL5: 0.0%"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_fallback_all_unknown_returns_empty_and_caches_empty(self, mock_client):
        rows = [{"name": "SMALL1", "cname": "小公司1"}, {"name": "SMALL2", "cname": "小公司2", "chg": "bad"}]
        _wire_http_get(mock_client, _us_moves_response_from_rows(rows))

        first = await NewsFetcher.get_us_major_moves()
        second = await NewsFetcher.get_us_major_moves()

        assert first == ""
        assert second == ""
        assert _US_MOVES_CACHE["result"] == ""
        mock_client.return_value.get.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_historical_as_of_writes_no_cache(self, mock_client):
        _wire_http_get(mock_client, _us_moves_response_from_rows([{"name": "NVDA", "cname": "英伟达"}]))

        result = await NewsFetcher.get_us_major_moves(as_of=datetime.date(2024, 1, 1))

        assert result == ""
        assert "result" not in _US_MOVES_CACHE
        mock_client.return_value.get.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_none_result_retries_with_exponential_backoff(self, mock_client):
        """D07-11 E：``_fetch()`` 返回 None（包络缺失/结构非法）须与 except 分支同口径退避重试。"""
        mock_resp = MagicMock()
        mock_resp.text = "no jsonp structure here"
        _wire_http_get(mock_client, mock_resp)

        with patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            result = await NewsFetcher.get_us_major_moves()

        assert mock_client.return_value.get.await_count == 3  # 重试上限不变
        assert [call.args[0] for call in mock_sleep.await_args_list] == [1.0, 2.0]  # 末次失败后不再等待
        assert "unavailable" in result
        assert "result" not in _US_MOVES_CACHE  # 失败结果不入 TTL 缓存（与既有契约一致）

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_dirty_non_dict_element_skipped_not_whole_batch(self, mock_client, caplog):
        """D07-11 E：单条非 dict 脏元素只跳过自身并计数告警，不得整批报废为 "Global data error."。"""
        mock_resp = MagicMock()
        mock_resp.text = 'IO({"data": ["dirty", {"name": "NVDA", "cname": "英伟达", "chg": "2.45"}, null]});'
        _wire_http_get(mock_client, mock_resp)

        with caplog.at_level(logging.WARNING, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_us_major_moves()

        assert result == "NVDA: 2.45%"
        assert "Global data error." not in result
        assert any("Skipped 2 malformed" in record.getMessage() for record in caplog.records), (
            "脏元素跳过必须保留计数告警，不得静默掩盖结构性故障"
        )

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_dirty_element_in_fallback_top_movers_skipped(self, mock_client):
        """D07-11 E：重点 ticker 缺失走 top-N 兜底时，脏元素同样跳过而非报废整批。"""
        mock_resp = MagicMock()
        mock_resp.text = 'IO({"data": ["dirty", {"name": "SMALL", "cname": "小公司", "chg": "0.5"}, 42]});'
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_us_major_moves()

        assert result == "SMALL: 0.5%"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_all_dirty_elements_return_empty_and_cache_empty(self, mock_client):
        """D07-11 E：整批脏元素 → 空摘要（空串）照常写入 TTL 缓存，避免重复请求外部源。"""
        mock_resp = MagicMock()
        mock_resp.text = 'IO({"data": ["dirty", null, 42]});'
        _wire_http_get(mock_client, mock_resp)

        first = await NewsFetcher.get_us_major_moves()
        second = await NewsFetcher.get_us_major_moves()

        assert first == ""
        assert second == ""
        assert _US_MOVES_CACHE["result"] == ""
        mock_client.return_value.get.assert_awaited_once()


class TestGetHotConcepts:
    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_success_sorted_and_colored(self, mock_client):
        """成功解析（13 列 JSONP）：涨跌幅降序 + 红/绿颜色映射 + 限量。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text([("新能源", "3.1"), ("人工智能", "5.2"), ("芯片", "-2.5")])
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=3)
        assert isinstance(result, list)
        assert len(result) == 3
        assert result[0]["name"] == "人工智能"
        assert result[0]["change"] == "5.20%"
        assert result[0]["color"] == "red"
        assert result[1]["name"] == "新能源"
        assert result[1]["color"] == "red"
        assert result[2]["name"] == "芯片"
        assert result[2]["color"] == "green"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_limit_truncates_top_n(self, mock_client):
        """limit 限量取涨跌幅 top-N。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text([(f"概念{i}", str(i)) for i in range(5, 0, -1)])
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=3)
        assert len(result) == 3
        assert result[0]["name"] == "概念5"
        assert result[2]["name"] == "概念3"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_empty_jsonp_returns_empty(self, mock_client):
        """空 JSON 对象 → 空数据语义（empty 计数递增，返回 []）。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = "var arr={}"
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts()
        assert result == []
        assert _SINA_CONSECUTIVE_EMPTY["concept"] == 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_none_json_returns_empty(self, mock_client):
        """json.loads 返回 None（响应异常）→ 数据源故障语义（failures 递增，返回 []）。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text([("概念1", "1.0")])
        _wire_http_get(mock_client, mock_resp)
        with patch("data.external.news_fetcher.json.loads", return_value=None):
            result = await NewsFetcher.get_hot_concepts()
        assert result == []
        assert _SINA_CONSECUTIVE_FAILURES["concept"] == 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_json_decode_error_returns_empty(self, mock_client):
        """响应无 '{' 前缀 / JSON 解析失败 → failures 递增，返回 []。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = "not a jsonp response"
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts()
        assert result == []
        assert _SINA_CONSECUTIVE_FAILURES["concept"] == 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_zero_change_is_grey(self, mock_client):
        """0.0 是合法涨跌幅 → 保留为 0.00% / grey（不得被 truthiness 丢弃）。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text([("概念1", "0.0")])
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=1)
        assert result[0]["change"] == "0.00%"
        assert result[0]["color"] == "grey"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_zero_change_preserved_in_ranking(self, mock_client):
        """真实零值保留在有限数排名中，按降序位于正负值之间。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text([("上涨", "2.0"), ("平盘", "0.0"), ("下跌", "-1.0")])
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=3)
        assert [r["name"] for r in result] == ["上涨", "平盘", "下跌"]
        assert result[1]["change"] == "0.00%"
        assert result[1]["color"] == "grey"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_non_finite_changes_are_excluded(self, mock_client):
        """NaN / ±inf 不是合法涨跌幅 → 整行排除，不得伪装为 0.00% / grey。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text(
            [("NaN概念", "nan"), ("正无穷概念", "inf"), ("负无穷概念", "-inf"), ("有效概念", "2.5")]
        )
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=8)
        assert [r["name"] for r in result] == ["有效概念"]
        assert result[0]["change"] == "2.50%"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_invalid_change_values_are_excluded(self, mock_client):
        """N/A / 空串 / 非数字 → 跳过整行，不产出伪平盘。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text(
            [("N/A概念", "N/A"), ("空串概念", ""), ("非法概念", "invalid"), ("有效概念", "-1.2")]
        )
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=8)
        assert [r["name"] for r in result] == ["有效概念"]
        assert result[0]["change"] == "-1.20%"
        assert result[0]["color"] == "green"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_invalid_rows_do_not_occupy_limit(self, mock_client):
        """非法行先排除再 limit：不得挤占有效排名名额。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text(
            [("NaN概念", "nan"), ("有效一", "3.0"), ("无穷概念", "inf"), ("有效二", "1.0")]
        )
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=2)
        assert [r["name"] for r in result] == ["有效一", "有效二"]
        assert [r["change"] for r in result] == ["3.00%", "1.00%"]

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_all_invalid_changes_return_empty(self, mock_client):
        """全部涨跌幅非法 → 空列表（empty 计数递增），而非伪零列表。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text(
            [("NaN概念", "nan"), ("无穷概念", "inf"), ("N/A概念", "N/A"), ("空串概念", "")]
        )
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=8)
        assert result == []
        assert _SINA_CONSECUTIVE_EMPTY["concept"] == 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_empty_name_skipped(self, mock_client):
        """板块名为空时跳过该行。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text([("", "1.0"), ("概念2", "2.0")])
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=3)
        assert len(result) == 1
        assert result[0]["name"] == "概念2"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_short_fields_row_skipped(self, mock_client):
        """列数不足（新浪列序漂移防御）→ 跳过该行，返回 []（empty 计数递增）。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = 'var arr={"gn_0":"gn_0,测试板块,50,10.0,0.1"}'
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=8)
        assert result == []
        assert _SINA_CONSECUTIVE_EMPTY["concept"] == 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_sina_exception_returns_empty(self, mock_client):
        """httpx 网络异常 → failures 递增，返回 []。"""
        _wire_http_get(mock_client, MagicMock())
        mock_client.return_value.get.side_effect = httpx.ConnectError("sina error")

        result = await NewsFetcher.get_hot_concepts()
        assert result == []
        assert _SINA_CONSECUTIVE_FAILURES["concept"] == 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_httpx_timeout_returns_empty(self, mock_client):
        """httpx 超时（TimeoutException）→ failures 递增，返回 []。"""
        _wire_http_get(mock_client, MagicMock())
        mock_client.return_value.get.side_effect = httpx.TimeoutException("timeout")

        result = await NewsFetcher.get_hot_concepts()
        assert result == []
        assert _SINA_CONSECUTIVE_FAILURES["concept"] == 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_general_exception_returns_empty(self, mock_client):
        """任意异常 → failures 递增，返回 []。"""
        _wire_http_get(mock_client, MagicMock())
        mock_client.return_value.get.side_effect = RuntimeError("general error")

        result = await NewsFetcher.get_hot_concepts()
        assert result == []
        assert _SINA_CONSECUTIVE_FAILURES["concept"] == 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_http_error_returns_empty(self, mock_client):
        """HTTP 4xx/5xx → failures 递增，返回 []。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "403 Forbidden",
            request=MagicMock(),
            response=MagicMock(),
        )
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts()
        assert result == []
        assert _SINA_CONSECUTIVE_FAILURES["concept"] == 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_cancelled_error_propagates(self, mock_client):
        """CancelledError must always propagate (R2: graceful shutdown)."""
        _wire_http_get(mock_client, MagicMock())
        mock_client.return_value.get.side_effect = asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await NewsFetcher.get_hot_concepts()


class TestNewsFetcherGetLatestGlobalNews:
    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_get_latest_global_news(self, mock_get, mock_tpm):
        """基本冒烟测试：返回 list 类型。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {"data": {"roll_data": []}}
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        result = await NewsFetcher.get_latest_global_news()
        assert isinstance(result, list)


class TestNewsFetcherGetStockNews:
    @pytest.mark.asyncio
    async def test_empty_ts_code(self):
        result = await NewsFetcher.get_stock_news("")
        assert result == []

    @pytest.mark.asyncio
    async def test_none_ts_code(self):
        result = await NewsFetcher.get_stock_news(None)
        assert result == []


class TestNewsFetcherGetUsMajorMoves:
    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_get_us_major_moves_returns_list_or_str(self, mock_client):
        """对外契约：实时抓取路径经 httpx.AsyncClient 取数，解析结果为 str 且内容确定。"""
        _wire_http_get(mock_client, _us_moves_response())
        base_time = datetime.datetime(2026, 1, 2, 10, 0, 0).replace(tzinfo=CST_TZ)
        with patch("data.external.news_fetcher.get_now", return_value=base_time):
            result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)
        assert result == _US_MOVES_EXPECTED
        mock_client.return_value.get.assert_awaited_once()


class TestUsMajorMovesLookAheadGuard:
    @pytest.mark.asyncio
    async def test_historical_date_returns_empty(self):
        past_date = datetime.date(2024, 1, 1)
        result = await NewsFetcher.get_us_major_moves(as_of=past_date)
        assert result == ""

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_none_as_of_fetches_normally(self, mock_client):
        """as_of=None → 走实时抓取分支，经生产实际依赖 httpx.AsyncClient 取数并解析。"""
        _wire_http_get(mock_client, _us_moves_response())
        base_time = datetime.datetime(2026, 1, 2, 10, 0, 0).replace(tzinfo=CST_TZ)
        with patch("data.external.news_fetcher.get_now", return_value=base_time):
            result = await NewsFetcher.get_us_major_moves(as_of=None)
        assert result == _US_MOVES_EXPECTED

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_today_as_of_fetches_normally(self, mock_client):
        """as_of=当前 CST 日期 → 不短路，经 AsyncClient 返回解析后的美股行情。"""
        base_time = datetime.datetime(2026, 1, 2, 10, 0, 0).replace(tzinfo=CST_TZ)
        _wire_http_get(mock_client, _us_moves_response())
        with patch("data.external.news_fetcher.get_now", return_value=base_time):
            result = await NewsFetcher.get_us_major_moves(as_of=base_time.date())
        assert result == _US_MOVES_EXPECTED

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_datetime_as_of_converted_to_date(self, mock_client):
        """as_of 为同一自然日的 datetime → 转 date 后仍走实时抓取分支。"""
        today_dt = datetime.datetime(2026, 1, 2, 0, 15, 0).replace(tzinfo=CST_TZ)
        base_time = datetime.datetime(2026, 1, 2, 10, 0, 0).replace(tzinfo=CST_TZ)
        _wire_http_get(mock_client, _us_moves_response())
        with patch("data.external.news_fetcher.get_now", return_value=base_time):
            result = await NewsFetcher.get_us_major_moves(as_of=today_dt)
        assert result == _US_MOVES_EXPECTED

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_cst_date_boundary_uses_china_timezone(self, mock_client):
        """CST 凌晨（UTC 仍为前一日）时，当前日期判定必须用 CST 日期而非 UTC/系统本地日期。"""
        base_time = datetime.datetime(2026, 1, 2, 0, 30, 0).replace(tzinfo=CST_TZ)
        _wire_http_get(mock_client, _us_moves_response())
        with patch("data.external.news_fetcher.get_now", return_value=base_time):
            # UTC 日期（前一日）必须被 look-ahead 防护短路，不得拉取实时行情
            assert await NewsFetcher.get_us_major_moves(as_of=datetime.date(2026, 1, 1)) == ""
            # CST 日期即当前日期 → 正常获取
            assert await NewsFetcher.get_us_major_moves(as_of=datetime.date(2026, 1, 2)) == _US_MOVES_EXPECTED

    @pytest.mark.asyncio
    async def test_historical_datetime_returns_empty(self):
        past_dt = datetime.datetime(2024, 1, 1, 12, 0, 0)
        result = await NewsFetcher.get_us_major_moves(as_of=past_dt)
        assert result == ""


class TestLookAheadGuard:
    """get_stock_news / get_latest_global_news 的 as_of look-ahead 防护（与 TestUsMajorMovesLookAheadGuard 对齐）。"""

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_get_latest_global_news_historical_as_of_short_circuits(self, mock_get):
        """历史 as_of → 不发起任何网络请求直接返回 []（短路发生在 CLS 调用前）。"""
        base_time = datetime.datetime(2024, 6, 14, 10, 0, 0).replace(tzinfo=CST_TZ)
        historical = base_time.date() - datetime.timedelta(days=1)
        with patch("data.external.news_fetcher.get_now", return_value=base_time):
            result = await NewsFetcher.get_latest_global_news(as_of=historical)
        assert result == []
        mock_get.assert_not_called()

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    async def test_get_stock_news_historical_as_of_short_circuits(self, mock_tpm):
        """历史 as_of → 不提交线程池任务直接返回 []（短路发生在 IO 调度前）。"""
        base_time = datetime.datetime(2024, 6, 14, 10, 0, 0).replace(tzinfo=CST_TZ)
        historical = base_time.date() - datetime.timedelta(days=1)
        with patch("data.external.news_fetcher.get_now", return_value=base_time):
            result = await NewsFetcher.get_stock_news("000001.SZ", as_of=historical)
        assert result == []
        mock_tpm.assert_not_called()


class TestGetHotConceptsTimeout:
    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_httpx_timeout_returns_empty(self, mock_client):
        """httpx 超时（TimeoutException）→ 返回空列表。"""
        _wire_http_get(mock_client, MagicMock())
        mock_client.return_value.get.side_effect = httpx.TimeoutException("timeout")

        result = await NewsFetcher.get_hot_concepts(limit=3)
        assert result == []

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_wait_for_timeout_returns_empty(self, mock_client):
        """外层 asyncio.wait_for 超时（内置 TimeoutError）→ 返回空列表 + failures 递增。"""
        _wire_http_get(mock_client, MagicMock())
        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=lambda coro, *a, **kw: [
                coro.close(),
                (_ for _ in ()).throw(TimeoutError("timeout")),
            ][1],
        ):
            result = await NewsFetcher.get_hot_concepts(limit=3)
        assert result == []
        assert _SINA_CONSECUTIVE_FAILURES["concept"] == 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_within_timeout_succeeds(self, mock_client):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text([("AI", "3.0"), ("芯片", "-1.5")])
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=3)
        assert isinstance(result, list)
        assert len(result) == 2
        assert result[0]["color"] == "red"
        assert result[1]["color"] == "green"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_zero_change_is_grey(self, mock_client):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text([("平盘板块", "0.0")])
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=3)
        assert len(result) == 1
        assert result[0]["color"] == "grey"


class TestSinaConsecutiveEmptyAlert:
    def test_threshold_defined(self):
        assert _SINA_EMPTY_THRESHOLD >= 2

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_concept_empty_increments_counter(self, mock_client):
        """空数据（空 JSON 对象）应递增 empty 计数并返回 []。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = "var arr={}"
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=3)
        assert result == []
        assert _SINA_CONSECUTIVE_EMPTY["concept"] == 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_concept_success_resets_counter(self, mock_client):
        _SINA_CONSECUTIVE_EMPTY["concept"] = 5
        _SINA_CONSECUTIVE_FAILURES["concept"] = 2
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp_text([("AI", "3.0")])
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=3)
        assert len(result) == 1
        assert _SINA_CONSECUTIVE_EMPTY["concept"] == 0
        assert _SINA_CONSECUTIVE_FAILURES["concept"] == 0


class TestGetStockNewsDirectExecution:
    """Tests that exercise the _fetch/_fetch_locked inner functions directly."""

    @pytest.mark.asyncio
    @patch(_SINA_FETCH_SYNC, return_value="")
    @patch("data.external.news_fetcher._get_akshare")
    async def test_cninfo_direct_success(self, mock_get_ak, mock_sina_fetch):
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        df_cninfo = pd.DataFrame(
            {
                "代码": ["000001"],
                "简称": ["平安银行"],
                "公告标题": ["2024年半年度报告"],
                "公告时间": ["2024-08-30"],
                "公告链接": ["http://example.com"],
            }
        )
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = df_cninfo

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_stock_news("000001.SZ", limit=5)
        assert isinstance(result, list)
        assert len(result) >= 1
        assert result[0]["source"] == "巨潮公告"
        # review08-D1 / D07-05：时间口径统一为 UTC naive datetime（公告 "2024-08-30" 仅日期
        # → CST 收盘线 15:00 保守标记 → 当日 07:00 UTC naive；R24 禁止回填 00:00）
        assert result[0]["publish_time"] == to_utc_for_db(datetime.datetime(2024, 8, 30, 15, 0, 0))
        assert result[0]["publish_time"].tzinfo is None

    @pytest.mark.asyncio
    @patch(_SINA_FETCH_SYNC)
    @patch("data.external.news_fetcher._get_akshare")
    async def test_cninfo_empty_sina_fallback_direct(self, mock_get_ak, mock_sina_fetch):
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = pd.DataFrame()
        # N3-4：巨潮层为空 → 公告优先语义下回退新浪个股新闻层
        mock_sina_fetch.return_value = _sina_html(
            [("2024-06-14", "10:00", "https://finance.sina.com.cn/stock/n1", "银行股上涨")]
        )

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_stock_news("000001.SZ", limit=5)
        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0]["source"] == "sina_stock"
        assert result[0]["title"] == "银行股上涨"
        # N3-4：新浪行内时间无秒补 :00，CST 10:00 → UTC naive 02:00
        assert result[0]["publish_time"] == to_utc_for_db(datetime.datetime(2024, 6, 14, 10, 0, 0))
        assert result[0]["publish_time"].tzinfo is None

    @pytest.mark.asyncio
    @patch(_SINA_FETCH_SYNC, side_effect=Exception("sina error"))
    @patch("data.external.news_fetcher._get_akshare")
    async def test_both_layers_fail_direct(self, mock_get_ak, mock_sina_fetch):
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        mock_ak.stock_zh_a_disclosure_report_cninfo.side_effect = Exception("cninfo error")

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_stock_news("000001.SZ")
        assert result == []

    @pytest.mark.asyncio
    @patch(_SINA_FETCH_SYNC, return_value="")
    @patch("data.external.news_fetcher._get_akshare")
    async def test_cninfo_no_title_col_returns_empty(self, mock_get_ak, mock_sina_fetch):
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        df_cninfo = pd.DataFrame({"col_a": [1], "col_b": [2]})
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = df_cninfo
        # 新浪层空 HTML → 无新闻行

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_stock_news("000001.SZ")
        assert result == []

    @pytest.mark.asyncio
    @patch(_SINA_FETCH_SYNC, return_value="")
    @patch("data.external.news_fetcher._get_akshare")
    async def test_cninfo_positional_fallback_columns(self, mock_get_ak, mock_sina_fetch):
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        df_cninfo = pd.DataFrame(
            {
                "代码": ["000001"],
                "简称": ["平安银行"],
                "col2": ["公告标题fallback"],
                "col3": ["2024-08-30"],
            }
        )
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = df_cninfo

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_stock_news("000001.SZ", limit=5)
        assert isinstance(result, list)
        assert len(result) >= 1

    @pytest.mark.asyncio
    @patch(_SINA_FETCH_SYNC)
    @patch("data.external.news_fetcher._get_akshare")
    async def test_sina_news_time_caliber(self, mock_get_ak, mock_sina_fetch):
        """N3-4：巨潮层失败 → 新浪个股新闻层 + 无秒时间口径（CST 10:00 → UTC naive 02:00）。"""
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        mock_ak.stock_zh_a_disclosure_report_cninfo.side_effect = Exception("cninfo error")
        mock_sina_fetch.return_value = _sina_html(
            [("2024-06-14", "10:00", "https://finance.sina.com.cn/stock/n2", "详细内容作为标题")]
        )

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_stock_news("000001.SZ", limit=5)
        assert isinstance(result, list)
        assert result[0]["title"] == "详细内容作为标题"
        assert result[0]["source"] == "sina_stock"
        assert result[0]["publish_time"] == to_utc_for_db(datetime.datetime(2024, 6, 14, 10, 0, 0))
        assert result[0]["publish_time"].tzinfo is None


class TestSharedRateLimiter:
    """review08-B4/-FIND-03：NewsFetcher 的 akshare 调用经模块级共享限速器。

    显式替换 autouse mock（_mock_akshare_shared_limiter），断言 consume 调用；
    令牌由公开方法在 pandas 全局锁外一次性预留。N3-4 起 news 层为新浪 httpx 直连
    （不接 akshare 限速器），仅巨潮 akshare 层 1 个令牌。
    """

    @pytest.mark.asyncio
    @patch(_SINA_FETCH_SYNC, return_value="")
    @patch("data.external.news_fetcher._get_akshare")
    async def test_stock_news_reserves_limiter_for_cninfo_layer(self, mock_get_ak, mock_sina_fetch):
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = pd.DataFrame(
            {
                "代码": ["000001"],
                "简称": ["平安银行"],
                "公告标题": ["2024年半年度报告"],
                "公告时间": ["2024-08-30"],
                "公告链接": ["http://example.com"],
            }
        )

        mock_limiter = MagicMock()
        mock_limiter.consume = MagicMock()

        with (
            patch("data.external.news_fetcher.get_akshare_rate_limiter", return_value=mock_limiter),
            patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm,
        ):
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_stock_news("000001.SZ", limit=5)

        assert isinstance(result, list)
        assert len(result) >= 1
        # N3-4：仅巨潮 akshare 层预留 1 个令牌（新浪层 httpx 直连，不接限速器）
        mock_limiter.consume.assert_called_once_with(1)

    @pytest.mark.asyncio
    @patch(_SINA_FETCH_SYNC, return_value="")
    @patch("data.external.news_fetcher._get_akshare")
    async def test_documents_reserves_limiter_for_cninfo_layer(self, mock_get_ak, mock_sina_fetch):
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = pd.DataFrame()

        mock_limiter = MagicMock()
        mock_limiter.consume = MagicMock()

        with (
            patch("data.external.news_fetcher.get_akshare_rate_limiter", return_value=mock_limiter),
            patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm,
        ):
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            await NewsFetcher.get_stock_news_documents("000001.SZ", window_days=30, limit=50)

        # 与 get_stock_news 对称：仅巨潮层 1 个令牌
        mock_limiter.consume.assert_called_once_with(1)


class TestNewsTimeCaliberConsistency:
    """review08-D1：同一源数据下两个公开方法产出同一时间口径（UTC naive datetime），消除 8h 偏差隐患。"""

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    async def test_same_source_same_time_caliber(self, mock_tpm):
        today = datetime.date.today()
        ann_date = today - datetime.timedelta(days=1)
        cninfo = pd.DataFrame(
            {
                "代码": ["000001"],
                "简称": ["平安银行"],
                "公告标题": ["2024年半年度报告"],
                "公告时间": [ann_date.strftime("%Y-%m-%d")],
                "公告链接": ["http://cninfo/1"],
            }
        )
        # D5-08：取「当前前 5 分钟」构造新浪行，避免被窗口上界（now_utc）剔除
        news_dt = datetime.datetime.now() - datetime.timedelta(minutes=5)
        sina_html = _sina_html(
            [(news_dt.strftime("%Y-%m-%d"), news_dt.strftime("%H:%M"), "http://sina/1", "银行股上涨")]
        )
        # D07-05：仅日期公告 → CST 收盘线 15:00 保守标记（两公开方法同口径；R24 禁止 00:00）
        expected_ann = to_utc_for_db(datetime.datetime.combine(ann_date, datetime.time(15, 0)))
        expected_news = to_utc_for_db(datetime.datetime.strptime(news_dt.strftime("%Y-%m-%d %H:%M"), "%Y-%m-%d %H:%M"))

        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

        with (
            patch("data.external.news_fetcher._get_akshare") as mock_get_ak,
            patch(_SINA_FETCH_SYNC, return_value=sina_html),
        ):
            mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
            mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = cninfo

            news = await NewsFetcher.get_stock_news("000001.SZ", limit=5)
            documents = await NewsFetcher.get_stock_news_documents("000001.SZ", window_days=30, limit=50)

        # get_stock_news：公告优先 → 公告文档；publish_time 与 documents 同为 UTC naive datetime
        assert news[0]["source"] == "巨潮公告"
        assert news[0]["publish_time"] == expected_ann
        assert news[0]["publish_time"].tzinfo is None

        # documents：两源合并，各自 publish_time 与 get_stock_news 同口径等值
        ann_doc = next(d for d in documents["docs"] if d["source_kind"] == "announcement")
        news_doc = next(d for d in documents["docs"] if d["source_kind"] == "news")
        assert ann_doc["publish_time"] == expected_ann
        assert news_doc["publish_time"] == expected_news
        assert ann_doc["publish_time"].tzinfo is None
        assert news_doc["publish_time"].tzinfo is None
        assert news_doc["url"] == "http://sina/1"
        assert news_doc["content"] == ""  # 新浪列表页无正文，空串为合法缺失表示


class TestGetLatestGlobalNewsDirectExecution:
    """通过 ThreadPoolManager side_effect 直接执行 _fetch_cls 的测试。"""

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_direct_success_ctime_seconds(self, mock_get):
        """秒级 ctime 直接执行成功。"""
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": {
                "roll_data": [
                    {"title": "直接执行", "content": "内容", "ctime": 1718330400},
                ]
            }
        }
        _wire_http_get(mock_get, mock_resp)

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_latest_global_news(limit=1)
        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0]["title"] == "直接执行"
        assert result[0]["time"] == "2024-06-14 10:00:00"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_direct_success_ctime_milliseconds(self, mock_get):
        """毫秒级 ctime 自动检测并转换。"""
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": {
                "roll_data": [
                    {"title": "毫秒", "content": "", "ctime": 1718330400000},
                ]
            }
        }
        _wire_http_get(mock_get, mock_resp)

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_latest_global_news(limit=1)
        assert len(result) == 1
        assert result[0]["time"] == "2024-06-14 10:00:00"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_direct_missing_data_key(self, mock_get):
        """返回 JSON 缺少 data 键时返回空列表。"""
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"no_data": True}
        _wire_http_get(mock_get, mock_resp)

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_latest_global_news(limit=1)
        assert result == []


class TestGetUsMajorMovesDirectExecution:
    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_sina_fetch_direct_success(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = 'IO({"data": [{"name": "NVDA", "cname": "英伟达", "price": "135.2", "diff": "3.2", "chg": "2.45"}, {"name": "TSLA", "cname": "特斯拉", "price": "200.0", "diff": "-2.0", "chg": "-1.0"}]});'
        _wire_http_get(mock_get, mock_resp)

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)
        assert "NVDA" in result

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_sina_empty_data_warning(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = 'IO({"data": []});'
        _wire_http_get(mock_get, mock_resp)

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)
        assert _SINA_CONSECUTIVE_EMPTY["us_api"] >= 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_sina_json_decode_error(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = "IO(not valid json);"
        _wire_http_get(mock_get, mock_resp)

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            # 解析失败每次返回 None 触发退避重试（D07-11），单测用 AsyncMock 跳过等待。
            with patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock):
                result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_sina_invalid_jsonp_structure(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = "no jsonp structure here"
        _wire_http_get(mock_get, mock_resp)

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            # 包络缺失每次返回 None 触发退避重试（D07-11），单测用 AsyncMock 跳过等待。
            with patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock):
                result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_sina_consecutive_empty_threshold_error(self, mock_get):
        _SINA_CONSECUTIVE_EMPTY["us_api"] = _SINA_EMPTY_THRESHOLD - 1
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = 'IO({"data": []});'
        _wire_http_get(mock_get, mock_resp)

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)
        assert _SINA_CONSECUTIVE_EMPTY["us_api"] >= _SINA_EMPTY_THRESHOLD

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_sina_consecutive_empty_threshold_logs_warning(self, mock_get, caplog):
        """Empty-data degradation threshold must log WARNING, not ERROR (CLAUDE.md §5.4)."""
        _SINA_CONSECUTIVE_EMPTY["us_api"] = _SINA_EMPTY_THRESHOLD - 1
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = 'IO({"data": []});'
        _wire_http_get(mock_get, mock_resp)

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
                result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)
        assert _SINA_CONSECUTIVE_EMPTY["us_api"] >= _SINA_EMPTY_THRESHOLD
        degraded_records = [
            r
            for r in caplog.records
            if "Sina US API returned empty data" in r.getMessage() and "Data source may be degraded" in r.getMessage()
        ]
        assert degraded_records, "Expected a degraded data-source log record"
        assert all(r.levelno == logging.WARNING for r in degraded_records)
        assert not any(r.levelno == logging.ERROR for r in degraded_records)

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_us_moves_processing_exception(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = 'IO({"data": [{"name": "NVDA"}]});'
        _wire_http_get(mock_get, mock_resp)

        with patch("data.external.news_fetcher.ThreadPoolManager") as mock_tpm:
            mock_tpm_instance = MagicMock()
            mock_tpm.return_value = mock_tpm_instance
            mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

            # 解析异常触发重试退避（1s/2s），单测用 AsyncMock 跳过等待。
            with (
                patch(
                    "data.external.news_fetcher.json.loads",
                    side_effect=Exception("parse error"),
                ),
                patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock),
            ):
                result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)


class TestGetHotConceptsDirectExecution:
    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_sina_concept_exception_returns_empty(self, mock_client):
        """httpx 网络异常 → failures 递增，返回 []。"""
        _wire_http_get(mock_client, MagicMock())
        mock_client.return_value.get.side_effect = httpx.ConnectError("sina error")

        result = await NewsFetcher.get_hot_concepts(limit=3)
        assert result == []
        assert _SINA_CONSECUTIVE_FAILURES["concept"] == 1

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_concept_consecutive_empty_threshold(self, mock_client):
        _SINA_CONSECUTIVE_EMPTY["concept"] = _SINA_EMPTY_THRESHOLD - 1
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = "var arr={}"
        _wire_http_get(mock_client, mock_resp)

        result = await NewsFetcher.get_hot_concepts(limit=3)
        assert result == []
        assert _SINA_CONSECUTIVE_EMPTY["concept"] >= _SINA_EMPTY_THRESHOLD

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_concept_consecutive_empty_threshold_logs_warning(self, mock_client, caplog):
        """Empty-data degradation threshold must log WARNING, not ERROR (CLAUDE.md §5.4)."""
        _SINA_CONSECUTIVE_EMPTY["concept"] = _SINA_EMPTY_THRESHOLD - 1
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = "var arr={}"
        _wire_http_get(mock_client, mock_resp)

        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_hot_concepts(limit=3)
        assert result == []
        assert _SINA_CONSECUTIVE_EMPTY["concept"] >= _SINA_EMPTY_THRESHOLD
        degraded_records = [
            r
            for r in caplog.records
            if "Concept boards data empty" in r.getMessage() and "Data source may be degraded" in r.getMessage()
        ]
        assert degraded_records, "Expected a degraded data-source log record"
        assert all(r.levelno == logging.WARNING for r in degraded_records)
        assert not any(r.levelno == logging.ERROR for r in degraded_records)


class TestEnsureDataframe:
    """Tests for the _ensure_dataframe() helper that normalizes akshare return values."""

    def test_none_input(self):
        from data.external.news_fetcher import _ensure_dataframe

        result = _ensure_dataframe(None, source="test")
        assert result is None

    def test_dataframe_input(self):
        from data.external.news_fetcher import _ensure_dataframe

        df = pd.DataFrame({"a": [1]})
        result = _ensure_dataframe(df, source="test")
        assert result is df

    def test_list_of_dicts_input(self):
        from data.external.news_fetcher import _ensure_dataframe

        data = [{"a": 1}, {"a": 2}]
        result = _ensure_dataframe(data, source="test")
        assert isinstance(result, pd.DataFrame)
        assert len(result) == 2
        assert list(result["a"]) == [1, 2]

    def test_empty_list_input(self):
        from data.external.news_fetcher import _ensure_dataframe

        result = _ensure_dataframe([], source="test")
        assert isinstance(result, pd.DataFrame)
        assert result.empty

    def test_unexpected_type_input(self):
        from data.external.news_fetcher import _ensure_dataframe

        result = _ensure_dataframe(42, source="test")
        assert result is None


class TestCLSCircuitBreaker:
    """测试 CLS 熔断器的开启、半开探活与恢复逻辑（D07-04：冷却计时用单调时钟）。"""

    @pytest.mark.asyncio
    @patch(_S7X24_FALLBACK, new_callable=AsyncMock, return_value=[])
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_circuit_opens_after_threshold(self, mock_get, mock_tpm, mock_s7_fallback):
        """连续 3 次失败后熔断器开启（7x24 回退已隔离，仅验证 CLS 计数）。"""
        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = httpx.ConnectError("network down")
        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        with patch("data.external.news_fetcher._monotonic", return_value=1000.0):
            for _ in range(3):
                res = await NewsFetcher.get_latest_global_news()
                assert res == []
            assert nf_mod._CLS_CONSECUTIVE_FAILURES == 3
            assert nf_mod._CLS_CIRCUIT_OPENED_AT == 1000.0

    @pytest.mark.asyncio
    @patch(_S7X24_FALLBACK, new_callable=AsyncMock, return_value=[])
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_circuit_fast_fails_when_open(self, mock_get, mock_tpm, mock_s7_fallback):
        """熔断开启期间直接返回空列表，不发起 CLS 网络调用（N3-4：7x24 回退已隔离）。"""
        nf_mod._CLS_CONSECUTIVE_FAILURES = 3
        nf_mod._CLS_CIRCUIT_OPENED_AT = 1000.0

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        with patch("data.external.news_fetcher._monotonic", return_value=1030.0):
            res = await NewsFetcher.get_latest_global_news()
            assert res == []
            mock_get.assert_not_called()

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_circuit_half_open_recovery(self, mock_get, mock_tpm):
        """冷却期过后半开探活成功，熔断器关闭恢复。"""
        nf_mod._CLS_CONSECUTIVE_FAILURES = 3
        nf_mod._CLS_CIRCUIT_OPENED_AT = 1000.0

        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": {"roll_data": [{"title": "探活成功", "content": "", "ctime": 1718330400}]}
        }
        _wire_http_get(mock_get, mock_resp)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        with patch("data.external.news_fetcher._monotonic", return_value=1061.0):
            res = await NewsFetcher.get_latest_global_news()
            assert len(res) == 1
            assert res[0]["title"] == "探活成功"
            assert nf_mod._CLS_CONSECUTIVE_FAILURES == 0

    @pytest.mark.asyncio
    @patch(_S7X24_FALLBACK, new_callable=AsyncMock, return_value=[])
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_circuit_half_open_failure_resets_cooldown(self, mock_get, mock_tpm, mock_s7_fallback):
        """半开探活失败时重置冷却计时器，下一个 60s 窗口重新计时（7x24 回退已隔离）。"""
        nf_mod._CLS_CONSECUTIVE_FAILURES = 3
        nf_mod._CLS_CIRCUIT_OPENED_AT = 1000.0

        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = httpx.ConnectError("still down")

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        with patch("data.external.news_fetcher._monotonic", return_value=1061.0):
            res = await NewsFetcher.get_latest_global_news()
            assert res == []
            assert nf_mod._CLS_CONSECUTIVE_FAILURES == 4
            assert nf_mod._CLS_CIRCUIT_OPENED_AT == 1061.0

        # 探活失败后 30s 内应快速失败
        mock_get.reset_mock()
        with patch("data.external.news_fetcher._monotonic", return_value=1091.0):
            res = await NewsFetcher.get_latest_global_news()
            assert res == []
            mock_get.assert_not_called()

        # 探活失败后 61s 应再次进入半开
        mock_get.reset_mock()
        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = httpx.ConnectError("still down")
        with patch("data.external.news_fetcher._monotonic", return_value=1122.0):
            res = await NewsFetcher.get_latest_global_news()
            assert res == []
            mock_get.assert_called_once()

    @pytest.mark.asyncio
    @patch(_S7X24_FALLBACK, new_callable=AsyncMock, return_value=[])
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_risk_control_null_data_opens_circuit(self, mock_get, mock_tpm, mock_s7_fallback):
        """D07-03：风控 JSON {"data": null} 属包络非法，连续 3 次必须打开熔断器。

        修复前计数在结构校验前被清零，每轮先 0 后 1，永远达不到阈值 3，熔断器形同失效。
        """
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {"data": None}
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        base_time = datetime.datetime(2024, 6, 14, 10, 0, 0).replace(tzinfo=CST_TZ)
        with (
            patch("data.external.news_fetcher.get_now", return_value=base_time),
            patch("data.external.news_fetcher._monotonic", return_value=1000.0),
        ):
            for _ in range(3):
                res = await NewsFetcher.get_latest_global_news()
                assert res == []
            assert nf_mod._CLS_CONSECUTIVE_FAILURES == 3
            # D07-04：熔断计时改用单调时钟，不再取挂钟时间戳
            assert nf_mod._CLS_CIRCUIT_OPENED_AT == 1000.0

        # 熔断开启后 30s 内必须快速失败：不再发起 CLS 请求
        mock_get.return_value.get.reset_mock()
        with (
            patch("data.external.news_fetcher.get_now", return_value=base_time + datetime.timedelta(seconds=30)),
            patch("data.external.news_fetcher._monotonic", return_value=1030.0),
        ):
            res = await NewsFetcher.get_latest_global_news()
            assert res == []
            assert mock_get.return_value.get.call_count == 0

    @pytest.mark.asyncio
    @patch(_S7X24_FALLBACK, new_callable=AsyncMock, return_value=[])
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_risk_control_empty_data_dict_opens_circuit(self, mock_get, mock_tpm, mock_s7_fallback):
        """D07-03：风控 JSON {"errno": 1001, "data": {}} 缺 roll_data，连续 3 次必须打开熔断器。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {"errno": 1001, "data": {}}
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        base_time = datetime.datetime(2024, 6, 14, 10, 0, 0).replace(tzinfo=CST_TZ)
        with (
            patch("data.external.news_fetcher.get_now", return_value=base_time),
            patch("data.external.news_fetcher._monotonic", return_value=2000.0),
        ):
            for _ in range(3):
                res = await NewsFetcher.get_latest_global_news()
                assert res == []
            assert nf_mod._CLS_CONSECUTIVE_FAILURES == 3
            # D07-04：熔断计时改用单调时钟，不再取挂钟时间戳
            assert nf_mod._CLS_CIRCUIT_OPENED_AT == 2000.0

    @pytest.mark.asyncio
    @patch(_S7X24_FALLBACK, new_callable=AsyncMock, return_value=[])
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_valid_empty_roll_data_keeps_circuit_closed(self, mock_get, mock_tpm, mock_s7_fallback):
        """D07-03 反向边界：{"data": {"roll_data": []}} 是真实合法空 feed，不得计入失败。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {"data": {"roll_data": []}}
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        for _ in range(3):
            res = await NewsFetcher.get_latest_global_news()
            assert res == []
        assert nf_mod._CLS_CONSECUTIVE_FAILURES == 0
        assert nf_mod._CLS_CIRCUIT_OPENED_AT == 0.0


class TestCLSExpectedEnvelope:
    """D07-03：CLS 响应包络判定（区分真实合法空 feed 与风控 / schema 漂移）。"""

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            [],
            "<html>risk control</html>",
            {},
            {"unexpected": "structure"},
            {"data": None},
            {"data": []},
            {"data": "null"},
            {"errno": 1001, "data": {}},
            {"data": {"roll_data": None}},
            {"data": {"roll_data": {}}},
        ],
    )
    def test_rejects_missing_or_wrong_type_envelope(self, payload):
        assert nf_mod._cls_has_expected_envelope(payload) is False

    @pytest.mark.parametrize(
        "payload",
        [
            {"data": {"roll_data": []}},
            {"data": {"roll_data": [{"title": "标题", "content": "", "ctime": 1718330400}]}},
        ],
    )
    def test_accepts_list_roll_data(self, payload):
        assert nf_mod._cls_has_expected_envelope(payload) is True


class TestCLSCircuitHalfOpenSingleProbe:
    """D07-04：冷却到期只放行 1 个半开探针（防惊群），占坑在成功/失败/取消后必定释放。"""

    @staticmethod
    def _blocking_get(client: MagicMock, calls: list[int], started: asyncio.Event, release: asyncio.Event):
        """把客户端 get 换成「记录调用并阻塞至 release」的探针替身（回归时超时失败，不挂死）。"""
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"data": {"roll_data": [{"title": "探针", "content": "", "ctime": 1718330400}]}}

        async def _get(*_args, **_kwargs):
            calls.append(1)
            started.set()
            await asyncio.wait_for(release.wait(), timeout=5.0)
            return resp

        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.get = _get
        return client

    @pytest.mark.asyncio
    @patch(_S7X24_FALLBACK, new_callable=AsyncMock, return_value=[])
    @patch("httpx.AsyncClient")
    async def test_concurrent_requests_send_single_probe(self, mock_client, mock_s7_fallback):
        """冷却到期瞬间两个并发请求：只有 1 个探针打上游，另一个快速失败走回退源。"""
        nf_mod._CLS_CONSECUTIVE_FAILURES = 3
        nf_mod._CLS_CIRCUIT_OPENED_AT = 1000.0
        calls: list[int] = []
        started = asyncio.Event()
        release = asyncio.Event()
        self._blocking_get(mock_client.return_value, calls, started, release)

        with patch("data.external.news_fetcher._monotonic", return_value=1061.0):
            probe_task = asyncio.create_task(NewsFetcher.get_latest_global_news())
            await asyncio.wait_for(started.wait(), timeout=5.0)  # 探针已在飞
            second = await asyncio.wait_for(NewsFetcher.get_latest_global_news(), timeout=5.0)
            release.set()
            first = await asyncio.wait_for(probe_task, timeout=5.0)

        assert len(calls) == 1, "同一冷却周期只允许 1 个探针打上游（惊群回归）"
        assert [d["title"] for d in first] == ["探针"]
        assert second == []
        assert nf_mod._CLS_CONSECUTIVE_FAILURES == 0
        assert nf_mod._CLS_HALF_OPEN_IN_FLIGHT is False

    @pytest.mark.asyncio
    @patch(_S7X24_FALLBACK, new_callable=AsyncMock, return_value=[])
    @patch("httpx.AsyncClient")
    async def test_probe_failure_releases_slot_for_next_cycle(self, mock_client, mock_s7_fallback):
        """探针失败后占坑立即释放，下一个冷却周期可再次探活（不会永久半开）。"""
        nf_mod._CLS_CONSECUTIVE_FAILURES = 3
        nf_mod._CLS_CIRCUIT_OPENED_AT = 1000.0
        client = mock_client.return_value
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.get = AsyncMock(side_effect=httpx.ConnectError("still down"))

        with patch("data.external.news_fetcher._monotonic", return_value=1061.0):
            assert await NewsFetcher.get_latest_global_news() == []

        assert nf_mod._CLS_CONSECUTIVE_FAILURES == 4
        assert nf_mod._CLS_CIRCUIT_OPENED_AT == 1061.0  # 冷却自探活失败时刻重新计时
        assert nf_mod._CLS_HALF_OPEN_IN_FLIGHT is False

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {"data": {"roll_data": [{"title": "再次探活", "content": "", "ctime": 1718330400}]}}
        client.get = AsyncMock(return_value=ok_resp)
        with patch("data.external.news_fetcher._monotonic", return_value=1122.0):
            assert [d["title"] for d in await NewsFetcher.get_latest_global_news()] == ["再次探活"]

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_probe_cancellation_releases_slot(self, mock_client):
        """探针被取消（CancelledError）时占坑仍释放，且异常向外传播（R2）。"""
        nf_mod._CLS_CONSECUTIVE_FAILURES = 3
        nf_mod._CLS_CIRCUIT_OPENED_AT = 1000.0
        client = mock_client.return_value
        started = asyncio.Event()

        async def _hanging_get(*_args, **_kwargs):
            started.set()
            await asyncio.Event().wait()  # 永不完成，等待被取消

        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.get = _hanging_get

        with patch("data.external.news_fetcher._monotonic", return_value=1061.0):
            task = asyncio.create_task(NewsFetcher.get_latest_global_news())
            await asyncio.wait_for(started.wait(), timeout=5.0)
            assert nf_mod._CLS_HALF_OPEN_IN_FLIGHT is True
            task.cancel("d07-04 probe cancel")
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await task
            assert str(exc_info.value) == "d07-04 probe cancel"  # 取消原因原样传播（R2 不吞没）

        assert nf_mod._CLS_HALF_OPEN_IN_FLIGHT is False

    @pytest.mark.asyncio
    @patch(_S7X24_FALLBACK, new_callable=AsyncMock, return_value=[])
    @patch("httpx.AsyncClient")
    async def test_cooldown_ignores_wall_clock_skew(self, mock_client, mock_s7_fallback):
        """D07-04：冷却窗口只由单调时钟推进，挂钟前后校时既不放行也不拉长冷却。"""
        nf_mod._CLS_CONSECUTIVE_FAILURES = 3
        nf_mod._CLS_CIRCUIT_OPENED_AT = 1000.0
        client = mock_client.return_value
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.get = AsyncMock(side_effect=httpx.ConnectError("down"))

        # 挂钟前拨 10 年（真实冷却未结束）→ 仍必须快速失败，不发请求
        with (
            patch("data.external.news_fetcher._monotonic", return_value=1030.0),
            patch("data.external.news_fetcher.get_now", return_value=datetime.datetime(2036, 1, 1, tzinfo=CST_TZ)),
        ):
            assert await NewsFetcher.get_latest_global_news() == []
        client.get.assert_not_called()

        # 挂钟回拨到 2000 年（真实冷却已结束）→ 必须放行探活
        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {"data": {"roll_data": [{"title": "探活", "content": "", "ctime": 1718330400}]}}
        client.get = AsyncMock(return_value=ok_resp)
        with (
            patch("data.external.news_fetcher._monotonic", return_value=1061.0),
            patch("data.external.news_fetcher.get_now", return_value=datetime.datetime(2000, 1, 1, tzinfo=CST_TZ)),
        ):
            assert [d["title"] for d in await NewsFetcher.get_latest_global_news()] == ["探活"]
        client.get.assert_awaited_once()


def _s7x24_docs(rows: list[tuple[str, datetime.datetime | None]]) -> list[dict]:
    """构造 sina_7x24.parse_feed_payload 产出的文档（publish_time 为 UTC tz-naive datetime）。"""
    return [
        {
            "source": "sina_7x24",
            "source_id": f"zhibo-{i}",
            "text": text,
            "publish_time": pub,
            "tags": [],
            "source_url": "",
            "stocks": [],
        }
        for i, (text, pub) in enumerate(rows)
    ]


class TestSina7x24Fallback:
    """N3-4：新浪 7x24 回退（_fetch_sina_7x24_fallback）——映射契约 / 熔断 / 时间口径 / R2。"""

    @pytest.mark.asyncio
    @patch(_SINA_7X24_PARSE)
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock)
    async def test_success_maps_source_time_and_title_code(self, mock_fetch, mock_parse):
        """成功映射：title/content 同 rich_text、time 为 CST 文本、source=sina_7x24、计数清零。"""
        nf_mod._S7X24_CONSECUTIVE_FAILURES = 2
        mock_fetch.return_value = _S7X24_VALID_PAYLOAD
        # 2024-06-14 02:00 UTC == CST 10:00；时间降序排列（与 CLS 主源一致）
        utc = datetime.datetime(2024, 6, 14, 2, 0, 0)
        mock_parse.return_value = (
            _s7x24_docs([("旧快讯", utc - datetime.timedelta(hours=1)), ("新快讯", utc)]),
            {},
        )
        result = await nf_mod._fetch_sina_7x24_fallback(limit=5)
        assert [d["title"] for d in result] == ["新快讯", "旧快讯"]
        assert all(d["source"] == "sina_7x24" for d in result)
        assert result[0]["title_code"] == ""
        assert result[0]["content"] == "新快讯"
        assert result[0]["time"] == "2024-06-14 10:00:00"
        assert nf_mod._S7X24_CONSECUTIVE_FAILURES == 0

    @pytest.mark.asyncio
    @patch(_SINA_7X24_PARSE)
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock)
    async def test_empty_text_maps_no_title_code(self, mock_fetch, mock_parse):
        """rich_text 为空 → title_code 业务码 "no_title"（data 层不感知 locale）。"""
        mock_fetch.return_value = _S7X24_VALID_PAYLOAD
        utc = datetime.datetime(2024, 6, 14, 2, 0, 0)
        mock_parse.return_value = (_s7x24_docs([("", utc)]), {})
        result = await nf_mod._fetch_sina_7x24_fallback(limit=5)
        assert result[0]["title"] == ""
        assert result[0]["title_code"] == "no_title"

    @pytest.mark.asyncio
    @patch(_SINA_7X24_PARSE)
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock)
    async def test_publish_time_none_is_skipped_with_warning(self, mock_fetch, mock_parse, caplog):
        """publish_time 缺失 → 条目排除并告警，不得伪造成当前时间（NI-F01）。"""
        mock_fetch.return_value = _S7X24_VALID_PAYLOAD
        mock_parse.return_value = (_s7x24_docs([("无时间戳", None)]), {})
        with caplog.at_level(logging.WARNING, logger="data.external.news_fetcher"):
            result = await nf_mod._fetch_sina_7x24_fallback(limit=5)
        assert result == []
        assert any("missing or invalid publish time" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    @patch(_SINA_7X24_PARSE)
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock)
    async def test_mixed_missing_time_only_valid_kept_and_source_id_passthrough(self, mock_fetch, mock_parse, caplog):
        """混合批次：仅保留时间可用条目，并透传稳定 source_id（不参与当前 hash 身份）。"""
        mock_fetch.return_value = _S7X24_VALID_PAYLOAD
        utc = datetime.datetime(2024, 6, 14, 2, 0, 0)
        mock_parse.return_value = (_s7x24_docs([("坏时间", None), ("好时间", utc)]), {})
        with caplog.at_level(logging.WARNING, logger="data.external.news_fetcher"):
            result = await nf_mod._fetch_sina_7x24_fallback(limit=5)
        assert [d["title"] for d in result] == ["好时间"]
        assert result[0]["source_id"] == "zhibo-1"
        assert any("missing or invalid publish time" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    @patch(_SINA_7X24_PARSE)
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock)
    async def test_limit_truncates(self, mock_fetch, mock_parse):
        mock_fetch.return_value = _S7X24_VALID_PAYLOAD
        utc = datetime.datetime(2024, 6, 14, 2, 0, 0)
        mock_parse.return_value = (_s7x24_docs([(f"新闻{i}", utc) for i in range(10)]), {})
        result = await nf_mod._fetch_sina_7x24_fallback(limit=3)
        assert len(result) == 3

    @pytest.mark.asyncio
    @patch(_SINA_7X24_PARSE)
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock)
    async def test_invalid_envelope_increments_failure_count(self, mock_fetch, mock_parse):
        """D03-10：HTTP 200 拦截页（缺 result.data.feed 包络）走异常路径，失败计数递增不归零。"""
        nf_mod._S7X24_CONSECUTIVE_FAILURES = 2
        mock_fetch.return_value = {"result": {"data": {}}}  # 缺 feed 层：拦截页 / 错误 JSON
        mock_parse.return_value = ([], {})

        result = await nf_mod._fetch_sina_7x24_fallback(limit=5)

        assert result == []
        assert nf_mod._S7X24_CONSECUTIVE_FAILURES == 3
        mock_parse.assert_not_called()

    @pytest.mark.asyncio
    @patch(_SINA_7X24_PARSE)
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock)
    async def test_legal_empty_envelope_resets_failure_count(self, mock_fetch, mock_parse):
        """D03-10：合法空 feed（区间内真实无快讯）仍清零失败计数，不误触发熔断。"""
        nf_mod._S7X24_CONSECUTIVE_FAILURES = 2
        mock_fetch.return_value = _S7X24_VALID_PAYLOAD
        mock_parse.return_value = ([], {})

        assert await nf_mod._fetch_sina_7x24_fallback(limit=5) == []
        assert nf_mod._S7X24_CONSECUTIVE_FAILURES == 0

    @pytest.mark.asyncio
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock, side_effect=Exception("sina 7x24 down"))
    async def test_circuit_opens_after_threshold(self, mock_fetch):
        """连续 3 次失败 → 熔断器开启（独立于 CLS 计数）。"""
        with patch("data.external.news_fetcher._monotonic", return_value=1000.0):
            for _ in range(3):
                assert await nf_mod._fetch_sina_7x24_fallback() == []
        assert nf_mod._S7X24_CONSECUTIVE_FAILURES == 3
        assert nf_mod._S7X24_CIRCUIT_OPENED_AT == 1000.0

    @pytest.mark.asyncio
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock)
    async def test_circuit_fast_fails_when_open(self, mock_fetch):
        """熔断开启冷却期内快速失败，不发起网络调用。"""
        nf_mod._S7X24_CONSECUTIVE_FAILURES = 3
        nf_mod._S7X24_CIRCUIT_OPENED_AT = 1000.0
        with patch("data.external.news_fetcher._monotonic", return_value=1030.0):
            result = await nf_mod._fetch_sina_7x24_fallback()
        assert result == []
        mock_fetch.assert_not_called()

    @pytest.mark.asyncio
    @patch(_SINA_7X24_PARSE)
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock)
    async def test_circuit_half_open_recovery(self, mock_fetch, mock_parse):
        """冷却期过后半开探活成功 → 熔断器闭合、计数清零。"""
        nf_mod._S7X24_CONSECUTIVE_FAILURES = 3
        nf_mod._S7X24_CIRCUIT_OPENED_AT = 1000.0
        mock_fetch.return_value = _S7X24_VALID_PAYLOAD
        utc = datetime.datetime(2024, 6, 14, 2, 0, 0)
        mock_parse.return_value = (_s7x24_docs([("探活成功", utc)]), {})

        with patch("data.external.news_fetcher._monotonic", return_value=1061.0):
            result = await nf_mod._fetch_sina_7x24_fallback(limit=1)
        assert len(result) == 1
        assert result[0]["title"] == "探活成功"
        assert nf_mod._S7X24_CONSECUTIVE_FAILURES == 0

    @pytest.mark.asyncio
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock, side_effect=Exception("still down"))
    async def test_circuit_half_open_failure_resets_cooldown(self, mock_fetch):
        """半开探活失败 → 计数继续累加 + 冷却计时器重置（CLS 同款）。"""
        nf_mod._S7X24_CONSECUTIVE_FAILURES = 3
        nf_mod._S7X24_CIRCUIT_OPENED_AT = 1000.0

        with patch("data.external.news_fetcher._monotonic", return_value=1061.0):
            assert await nf_mod._fetch_sina_7x24_fallback() == []
        assert nf_mod._S7X24_CONSECUTIVE_FAILURES == 4
        assert nf_mod._S7X24_CIRCUIT_OPENED_AT == 1061.0

    @pytest.mark.asyncio
    @patch(_SINA_7X24_PARSE, return_value=([], {}))
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock)
    async def test_half_open_concurrent_fallback_sends_single_probe(self, mock_fetch, mock_parse):
        """D07-04：冷却到期瞬间两个并发回退请求，只有 1 个探针打上游。"""
        nf_mod._S7X24_CONSECUTIVE_FAILURES = 3
        nf_mod._S7X24_CIRCUIT_OPENED_AT = 1000.0
        calls: list[int] = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def _blocking_fetch(*_args, **_kwargs):
            calls.append(1)
            started.set()
            await asyncio.wait_for(release.wait(), timeout=5.0)
            return _S7X24_VALID_PAYLOAD

        mock_fetch.side_effect = _blocking_fetch

        with patch("data.external.news_fetcher._monotonic", return_value=1061.0):
            probe_task = asyncio.create_task(nf_mod._fetch_sina_7x24_fallback(limit=5))
            await asyncio.wait_for(started.wait(), timeout=5.0)  # 探针已在飞
            second = await asyncio.wait_for(nf_mod._fetch_sina_7x24_fallback(limit=5), timeout=5.0)
            release.set()
            await asyncio.wait_for(probe_task, timeout=5.0)

        assert len(calls) == 1, "同一冷却周期只允许 1 个探针打上游（惊群回归）"
        assert second == []
        assert nf_mod._S7X24_CONSECUTIVE_FAILURES == 0
        assert nf_mod._S7X24_HALF_OPEN_IN_FLIGHT is False

    @pytest.mark.asyncio
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock, side_effect=asyncio.CancelledError())
    async def test_cancelled_error_propagates(self, mock_fetch):
        """CancelledError 不被 except Exception 捕获（R2：优雅停机）。"""
        with pytest.raises(asyncio.CancelledError):
            await nf_mod._fetch_sina_7x24_fallback()


class TestGlobalNewsHistoryPaging:
    """D5-02：``get_latest_global_news(page>1)`` 走新浪 7x24 分页；默认 page=1 行为不变。"""

    @pytest.mark.asyncio
    async def test_page_gt_one_delegates_to_sina_7x24_page(self):
        """page>1 委托新浪 7x24 feed 指定页（CLS 缓存端点不支持分页）。"""
        items = [{"content": "历史快讯", "time": "2024-01-01 09:00:00"}]
        with patch(_S7X24_FALLBACK, AsyncMock(return_value=items)) as fallback_mock:
            result = await NewsFetcher.get_latest_global_news(limit=5, page=3)
        assert result == items
        fallback_mock.assert_awaited_once_with(5, page=3)

    @pytest.mark.asyncio
    async def test_page_gt_one_respects_as_of_guard(self):
        """历史 as_of 的 look-ahead 保护优先于分页补拉。"""
        with patch(_S7X24_FALLBACK, AsyncMock(return_value=[{"content": "x"}])) as fallback_mock:
            result = await NewsFetcher.get_latest_global_news(limit=5, page=2, as_of=datetime.date(2000, 1, 1))
        assert result == []
        fallback_mock.assert_not_awaited()

    @pytest.mark.asyncio
    @patch(_SINA_7X24_PARSE)
    @patch(_SINA_7X24_FETCH, new_callable=AsyncMock)
    async def test_fallback_passes_page_to_feed_request(self, mock_fetch, mock_parse):
        """分页参数透传到源 feed 请求（page_size 与 limit 一致）。"""
        nf_mod._S7X24_CONSECUTIVE_FAILURES = 0
        mock_fetch.return_value = _S7X24_VALID_PAYLOAD
        utc = datetime.datetime(2024, 6, 14, 2, 0, 0)
        mock_parse.return_value = (_s7x24_docs([("历史页", utc)]), {})
        result = await nf_mod._fetch_sina_7x24_fallback(limit=5, page=4)
        assert [d["title"] for d in result] == ["历史页"]
        assert mock_fetch.await_args.kwargs["page"] == 4
        assert mock_fetch.await_args.kwargs["page_size"] == 5


class TestLogWithSeverity:
    """直接测试 _log_with_severity helper：system→ERROR, recoverable→WARNING, operational→INFO。"""

    def test_system_level_logs_error(self, caplog):
        """system 级异常（PermissionError）→ logger.error。"""
        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            _log_with_severity(PermissionError("denied"), "test message")
        code_records = [r for r in caplog.records if "[code=" in r.getMessage()]
        assert code_records
        assert all(r.levelno == logging.ERROR for r in code_records)
        assert "permission" in code_records[0].getMessage()

    def test_recoverable_level_logs_warning(self, caplog):
        """recoverable 级异常（TimeoutError with 'timeout'）→ logger.warning。"""
        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            _log_with_severity(TimeoutError("operation timeout"), "test message")
        code_records = [r for r in caplog.records if "[code=" in r.getMessage()]
        assert code_records
        assert all(r.levelno == logging.WARNING for r in code_records)
        assert "timeout" in code_records[0].getMessage()

    def test_operational_level_logs_info(self, caplog):
        """operational 级异常（ValueError）→ logger.info。"""
        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            _log_with_severity(ValueError("bad value"), "test message")
        code_records = [r for r in caplog.records if "[code=" in r.getMessage()]
        assert code_records
        assert all(r.levelno == logging.INFO for r in code_records)
        assert "unknown" in code_records[0].getMessage()

    def test_log_message_contains_code_marker(self, caplog):
        """日志消息必须包含 [code=...] 标记。"""
        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            _log_with_severity(Exception("connection refused"), "prefix %s", "arg")
        # classify_error 可能先记录 classify 内部 debug，需按 [code=] 过滤出真正日志。
        code_records = [r for r in caplog.records if "[code=" in r.getMessage()]
        assert code_records
        msg = code_records[0].getMessage()
        assert "prefix arg" in msg
        # general context: "connection" in error_str → code="network"
        assert "network" in msg

    def test_exc_info_passed_through(self, caplog):
        """exc_info=True 时日志记录应包含异常信息。"""
        try:
            raise RuntimeError("boom")
        except RuntimeError as e:
            with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
                _log_with_severity(e, "msg", exc_info=True)
        assert any(r.exc_info is not None for r in caplog.records)


class TestClassifyErrorIntegration:
    """验证每个 except 路径都接入了 _log_with_severity（日志含 [code=] 标记）。"""

    @pytest.mark.asyncio
    async def test_ensure_dataframe_conversion_failure_logs_code(self, caplog):
        """路径 1: _ensure_dataframe except Exception — 转换失败日志含 [code=]。"""
        original_df = pd.DataFrame

        class FailingDF(original_df):
            def __init__(self, *args, **kwargs):
                if args and isinstance(args[0], list) and args[0]:
                    raise Exception("convert error")
                super().__init__(*args, **kwargs)

        with patch.object(pd, "DataFrame", FailingDF):
            with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
                result = _ensure_dataframe([{"a": 1}], source="test")
        assert result is None
        code_records = [r for r in caplog.records if "[code=" in r.getMessage()]
        assert code_records, "Expected [code=...] in log"

    @pytest.mark.asyncio
    @patch(_SINA_FETCH_SYNC, return_value="")
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._run_with_python_string_storage", side_effect=lambda f: f())
    @patch("data.external.news_fetcher._get_akshare")
    async def test_cninfo_failure_logs_code(self, mock_get_ak, mock_run, mock_tpm, mock_sina_fetch, caplog):
        """路径 3: get_stock_news except Exception (CNINFO) — 失败日志含 [code=]。"""
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        mock_ak.stock_zh_a_disclosure_report_cninfo.side_effect = Exception("cninfo connection error")

        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_stock_news("000001.SZ")
        assert result == []
        code_records = [r for r in caplog.records if "[code=" in r.getMessage()]
        assert code_records, "Expected [code=...] in log"

    @pytest.mark.asyncio
    @patch(_SINA_FETCH_SYNC, side_effect=Exception("sina error"))
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._run_with_python_string_storage", side_effect=lambda f: f())
    @patch("data.external.news_fetcher._get_akshare")
    async def test_sina_failure_logs_code(self, mock_get_ak, mock_run, mock_tpm, mock_sina_fetch, caplog):
        """路径 4: get_stock_news except Exception (新浪个股层) — 失败日志含 [code=]。"""
        mock_ak = mock_get_ak.return_value  # review08-B5: 惰性导入缝（_get_akshare）→ akshare 模块 mock
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = pd.DataFrame()

        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_stock_news("000001.SZ")
        assert result == []
        code_records = [
            r for r in caplog.records if "[code=" in r.getMessage() and "Sina stock news failed" in r.getMessage()
        ]
        assert code_records, "Expected [code=...] in Sina stock news failure log"

    @pytest.mark.asyncio
    @patch(_SINA_FETCH_SYNC, return_value="")
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._run_with_python_string_storage")
    @patch("data.external.news_fetcher._get_akshare")
    async def test_fatal_error_logs_code(self, mock_get_ak, mock_run, mock_tpm, mock_sina_fetch, caplog):
        """路径 5: get_stock_news except Exception (Fatal) — 致命错误日志含 [code=]。"""
        mock_run.side_effect = Exception("fatal error")
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        # run_async 实际调用 _fetch()，触发 _run_with_python_string_storage side_effect
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

        # wait_for 实际 await coro，让 _fetch 执行并触发 fatal error 日志
        async def _real_wait_for(coro, *a, **kw):
            return await coro

        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=_real_wait_for,
        ):
            with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
                result = await NewsFetcher.get_stock_news("000001.SZ")
        assert result == []
        code_records = [r for r in caplog.records if "[code=" in r.getMessage()]
        assert code_records, "Expected [code=...] in log"

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    async def test_timeout_logs_code(self, mock_tpm, caplog):
        """路径 6: get_stock_news except TimeoutError — 超时日志含 [code=]。"""
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(return_value=MagicMock())

        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=lambda coro, *a, **kw: [
                coro.close(),
                (_ for _ in ()).throw(TimeoutError("timeout")),
            ][1],
        ):
            with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
                result = await NewsFetcher.get_stock_news("000001.SZ")
        assert result == []
        code_records = [r for r in caplog.records if "[code=" in r.getMessage()]
        assert code_records, "Expected [code=...] in log"

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    async def test_dispatch_error_logs_code(self, mock_tpm, caplog):
        """路径 7: get_stock_news except Exception (dispatching) — 调度错误日志含 [code=]。"""
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(side_effect=Exception("dispatch error"))

        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=lambda coro, *a, **kw: [
                coro.close(),
                (_ for _ in ()).throw(Exception("dispatch error")),
            ][1],
        ):
            with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
                result = await NewsFetcher.get_stock_news("000001.SZ")
        assert result == []
        code_records = [r for r in caplog.records if "[code=" in r.getMessage()]
        assert code_records, "Expected [code=...] in log"

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_timestamp_conversion_failure_logs_code(self, mock_get, mock_tpm, caplog):
        """路径 8: get_latest_global_news except Exception (Timestamp) — 转换失败日志含 [code=]。"""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": {
                "roll_data": [
                    {"title": "测试", "content": "", "ctime": "not-a-number"},
                ]
            }
        }
        _wire_http_get(mock_get, mock_response)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_latest_global_news(limit=5)
        assert result == []  # NI-F01：转换失败条目被排除，不再回退 get_now()
        code_records = [r for r in caplog.records if "[code=" in r.getMessage() and "Timestamp" in r.getMessage()]
        assert code_records, "Expected [code=...] in Timestamp conversion log"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_runtime_error_logs_code_and_returns_empty(self, mock_get, caplog):
        """路径 9: get_latest_global_news except RuntimeError — 降级返回 []，日志含 [code=]。"""
        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = RuntimeError("no pool")

        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_latest_global_news()
        assert result == []  # 降级语义不变
        code_records = [r for r in caplog.records if "[code=" in r.getMessage() and "infrastructure" in r.getMessage()]
        assert code_records, "Expected [code=...] in infrastructure error log"

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_cls_failure_logs_code_and_warning_level(self, mock_get, mock_tpm, caplog):
        """路径 10: get_latest_global_news except Exception (CLS) — 连接错误日志含 [code=]，recoverable→WARNING。"""
        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = httpx.ConnectError("network down")

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_tpm.return_value = mock_manager

        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_latest_global_news()
        assert result == []
        code_records = [
            r for r in caplog.records if "[code=" in r.getMessage() and "CLS API request failed" in r.getMessage()
        ]
        assert code_records, "Expected [code=...] in CLS failure log"
        # ConnectionError → recoverable → WARNING
        assert all(r.levelno == logging.WARNING for r in code_records)

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_json_decode_failure_logs_code(self, mock_get, mock_tpm, caplog):
        """路径 11: get_us_major_moves except json.JSONDecodeError — 解析失败日志含 [code=]。"""
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = "IO(not valid json);"
        _wire_http_get(mock_get, mock_resp)
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            # 解析失败每次返回 None 触发退避重试（D07-11），单测用 AsyncMock 跳过等待。
            with patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock):
                result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)
        code_records = [r for r in caplog.records if "[code=" in r.getMessage() and "decode JSON" in r.getMessage()]
        assert code_records, "Expected [code=...] in JSON decode error log"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_us_api_attempt_failure_logs_code(self, mock_get, caplog):
        """路径 12: get_us_major_moves except Exception (attempt) — 重试失败日志含 [code=]。"""
        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = Exception("attempt connection error")

        with patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock):
            with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
                result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)
        code_records = [r for r in caplog.records if "[code=" in r.getMessage() and "US API attempt" in r.getMessage()]
        assert code_records, "Expected [code=...] in US API attempt failure log"

    @pytest.mark.asyncio
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    async def test_us_moves_fetching_error_logs_code(self, mock_get, mock_tpm, caplog):
        """路径 13: get_us_major_moves retry except Exception — json.loads 抛异常时重试日志含 [code=]。"""
        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.text = 'IO({"data": [{"name": "NVDA"}]});'
        _wire_http_get(mock_get, mock_resp)
        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

        with patch(
            "data.external.news_fetcher.json.loads",
            side_effect=Exception("fetch error"),
        ):
            with patch("data.external.news_fetcher.asyncio.sleep", new_callable=AsyncMock):
                with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
                    result = await NewsFetcher.get_us_major_moves()
        assert isinstance(result, str)
        assert "error" in result.lower()
        code_records = [r for r in caplog.records if "[code=" in r.getMessage() and "US API attempt" in r.getMessage()]
        assert code_records, "Expected [code=...] in US moves fetching error log"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_hot_concepts_timeout_logs_code(self, mock_client, caplog):
        """路径 14: get_hot_concepts except TimeoutError — 超时日志含 [code=]。"""
        _wire_http_get(mock_client, MagicMock())
        with patch(
            "data.external.news_fetcher.asyncio.wait_for",
            side_effect=lambda coro, *a, **kw: [
                coro.close(),
                (_ for _ in ()).throw(TimeoutError("timeout")),
            ][1],
        ):
            with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
                result = await NewsFetcher.get_hot_concepts()
        assert result == []
        code_records = [r for r in caplog.records if "[code=" in r.getMessage() and "timed out" in r.getMessage()]
        assert code_records, "Expected [code=...] in hot concepts timeout log"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_hot_concepts_exception_logs_code(self, mock_client, caplog):
        """路径 15: get_hot_concepts except Exception — 失败日志含 [code=]。"""
        _wire_http_get(mock_client, MagicMock())
        mock_client.return_value.get.side_effect = httpx.ConnectError("concept error")

        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_hot_concepts()
        assert result == []
        code_records = [
            r for r in caplog.records if "[code=" in r.getMessage() and "Hot concepts fetch failed" in r.getMessage()
        ]
        assert code_records, "Expected [code=...] in hot concepts failure log"


class TestHttpxProxyKwargs:
    """review08-B2 复核：三处 httpx 调用点按 NO_PROXY 语义注入 host-aware 代理 kwargs。"""

    @pytest.mark.asyncio
    @patch(_S7X24_FALLBACK, new_callable=AsyncMock, return_value=[])
    @patch("httpx.AsyncClient")
    async def test_cls_uses_cls_host(self, mock_client, mock_s7_fallback):
        """CLS 电报：host 判定用 www.cls.cn，且 kwargs 透传给 AsyncClient（7x24 回退已隔离）。"""
        _wire_http_get(mock_client, MagicMock())
        with patch(
            "utils.proxy_manager.ProxyManager.get_httpx_proxy_kwargs",
            return_value={"trust_env": False},
        ) as mock_kwargs:
            await NewsFetcher.get_latest_global_news()
        mock_kwargs.assert_called_once_with("www.cls.cn")
        assert mock_client.call_args.kwargs.get("trust_env") is False

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_us_moves_uses_sina_host(self, mock_client):
        """新浪美股行情：host 判定用 stock.finance.sina.com.cn，kwargs 透传。"""
        mock_resp = MagicMock()
        # 合法 dict JSONP（data 为空列表）：避免结构非法触发重试，保持单次调用。
        mock_resp.text = 'IO({"data": []});'
        _wire_http_get(mock_client, mock_resp)
        with patch(
            "utils.proxy_manager.ProxyManager.get_httpx_proxy_kwargs",
            return_value={"proxy": "http://proxy:8080"},
        ) as mock_kwargs:
            await NewsFetcher.get_us_major_moves()
        mock_kwargs.assert_called_once_with("stock.finance.sina.com.cn")
        assert mock_client.call_args.kwargs.get("proxy") == "http://proxy:8080"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_hot_concepts_uses_sina_host(self, mock_client):
        """概念热度：host 判定用 money.finance.sina.com.cn，kwargs 透传。"""
        mock_resp = MagicMock()
        mock_resp.text = _concept_jsonp_text([("锂电池", "3.5")])
        _wire_http_get(mock_client, mock_resp)
        with patch(
            "utils.proxy_manager.ProxyManager.get_httpx_proxy_kwargs",
            return_value={"trust_env": False},
        ) as mock_kwargs:
            await NewsFetcher.get_hot_concepts()
        mock_kwargs.assert_called_once_with("money.finance.sina.com.cn")
        assert mock_client.call_args.kwargs.get("trust_env") is False

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_hot_concepts_failure_escalation_message(self, mock_client, caplog):
        """失败计数达告警间隔（_SINA_FAILURE_ERROR_INTERVAL 整数倍）→ 升级分支含降级提示。"""
        _wire_http_get(mock_client, MagicMock())
        mock_client.return_value.get.side_effect = httpx.ConnectError("concept error")
        _SINA_CONSECUTIVE_FAILURES["concept"] = _SINA_FAILURE_ERROR_INTERVAL - 1

        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_hot_concepts()

        assert result == []
        messages = [r.getMessage() for r in caplog.records if "Hot concepts fetch failed" in r.getMessage()]
        assert messages, "应记录失败日志"
        assert all("Data source may be degraded" in msg for msg in messages), "达间隔的失败日志应含降级提示后缀"

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_hot_concepts_failure_plain_message_not_escalated(self, mock_client, caplog):
        """未达告警间隔 → 普通分支不含降级提示（证明升级分支确实被区分）。"""
        _wire_http_get(mock_client, MagicMock())
        mock_client.return_value.get.side_effect = httpx.ConnectError("concept error")
        _SINA_CONSECUTIVE_FAILURES["concept"] = 0

        with caplog.at_level(logging.DEBUG, logger="data.external.news_fetcher"):
            result = await NewsFetcher.get_hot_concepts()

        assert result == []
        messages = [r.getMessage() for r in caplog.records if "Hot concepts fetch failed" in r.getMessage()]
        assert messages, "应记录失败日志"
        assert all("Data source may be degraded" not in msg for msg in messages), "未达间隔不应带降级提示后缀"

    @pytest.mark.asyncio
    @patch(_SINA_FETCH_SYNC, return_value="")
    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("data.external.news_fetcher._get_akshare")
    async def test_cninfo_market_param_is_hushenjing(self, mock_get_ak, mock_tpm, mock_sina_fetch):
        """review08-B3 复核：巨潮公告调用固定传 market="沪深京"。"""
        mock_ak = mock_get_ak.return_value
        mock_ak.stock_zh_a_disclosure_report_cninfo.return_value = pd.DataFrame()

        mock_tpm_instance = MagicMock()
        mock_tpm.return_value = mock_tpm_instance
        mock_tpm_instance.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())

        await NewsFetcher.get_stock_news("000001.SZ")

        assert mock_ak.stock_zh_a_disclosure_report_cninfo.call_args.kwargs["market"] == "沪深京"


class TestDegradationSemantics:
    """验证降级语义：except 块仍返回空列表/空字符串，不 raise（DoD ④）。"""

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_runtime_error_returns_empty_list(self, mock_get):
        """RuntimeError 时 get_latest_global_news 仍返回 []（不 raise）。"""
        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = RuntimeError("infra down")

        result = await NewsFetcher.get_latest_global_news()
        assert result == []

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_connection_error_returns_empty_list(self, mock_get):
        """ConnectionError 时 get_latest_global_news 仍返回 []（不 raise）。"""
        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = ConnectionError("network down")

        result = await NewsFetcher.get_latest_global_news()
        assert result == []

    @pytest.mark.asyncio
    @patch("httpx.AsyncClient")
    async def test_system_error_does_not_propagate(self, mock_get):
        """即使 system 级异常（MemoryError）也被降级为返回 []，不 raise。"""
        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = MemoryError("oom")

        result = await NewsFetcher.get_latest_global_news()
        assert result == []
