"""
Tests for NewsFetcher.

验证新闻获取功能，包括股票新闻、全球新闻、美股动态和热门概念。
"""

import asyncio


def _wire_http_get(mock_client, mock_response):
    """B16: requests.get -> httpx.AsyncClient mock 适配（httpx 0.28 async with）。

    mock_client 是 patch("httpx.AsyncClient") 的类 mock；AsyncClient(...) 构造返回
    mock_client.return_value（实例）。async with 需要实例的 __aenter__ 返回自身，
    get 为 AsyncMock 返回 mock_response。
    """
    instance = mock_client.return_value
    instance.__aenter__ = AsyncMock(return_value=instance)
    instance.__aexit__ = AsyncMock(return_value=False)
    instance.get = AsyncMock(return_value=mock_response)
    return mock_response


import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd

from data.external import news_fetcher as nf_mod
from data.external.news_fetcher import NewsFetcher, _run_with_python_string_storage
import httpx
import pytest


def _reset_news_fetcher_state() -> None:
    """复位 news_fetcher 模块级缓存/熔断计数到闭合基线（R7 测试状态隔离）。"""
    nf_mod._US_MOVES_CACHE.clear()
    nf_mod._SINA_CONSECUTIVE_EMPTY["us_api"] = 0
    nf_mod._SINA_CONSECUTIVE_EMPTY["concept"] = 0
    nf_mod._SINA_CONSECUTIVE_FAILURES["concept"] = 0
    nf_mod._CLS_CONSECUTIVE_FAILURES = 0
    nf_mod._CLS_CIRCUIT_OPENED_AT = 0.0
    nf_mod._CLS_HALF_OPEN_IN_FLIGHT = False
    nf_mod._S7X24_CONSECUTIVE_FAILURES = 0
    nf_mod._S7X24_CIRCUIT_OPENED_AT = 0.0
    nf_mod._S7X24_HALF_OPEN_IN_FLIGHT = False


@pytest.fixture(autouse=True)
def _reset_news_fetcher_module_state():
    """R7: 每个用例前后复位 CLS / 新浪 7x24 / Sina 计数与缓存，阻隔跨测试类污染。

    本文件自身不制造 CLS 熔断状态，但同 worker 内其他用例可能真实触发新闻抓取
    （如 test_news_subscription_service.py::TestPollLoop 未打桩 _fetch_and_notify，
    真实轮询失败会遗留 _CLS_CONSECUTIVE_FAILURES>=3 与 60s 冷却窗口）。随机顺序下
    本文件用例会误命中熔断：CI 表现为 test_get_global_news_success（0 != 2）与
    test_get_global_news_runtime_error（3 != 0）。此处复位保证每个用例从闭合基线开始，
    并在用例结束后清理本文件自身产生的计数，避免反向污染其他测试。
    """
    _reset_news_fetcher_state()
    yield
    _reset_news_fetcher_state()


# 分层归属：单组件（NewsFetcher）+ HTTP 边界 mock，无真实 DB/网络依赖 → 单元层
pytestmark = pytest.mark.unit


def _concept_jsonp(*rows: tuple[str, str]) -> str:
    """构造新浪概念板块 JSONP 响应文本（13 列结构，B2 httpx 直连后解析输入）。

    rows: [(板块, 涨跌幅字符串), ...]。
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


class TestGetStockNews(unittest.TestCase):
    """测试股票新闻获取"""

    def test_get_stock_news_empty_code(self):
        """空代码返回空列表"""

        async def run_test():
            result = await NewsFetcher.get_stock_news("")
            self.assertEqual(result, [])

        asyncio.run(run_test())

    def test_get_stock_news_none_code(self):
        """None 代码返回空列表"""

        async def run_test():
            result = await NewsFetcher.get_stock_news(None)
            self.assertEqual(result, [])

        asyncio.run(run_test())

    @patch("data.external.news_fetcher.ThreadPoolManager")
    def test_get_stock_news_cninfo_success(self, mock_pool):
        """巨潮公告成功"""
        mock_future = MagicMock()
        mock_future.result.return_value = [
            {
                "title": "业绩预告",
                "publish_time": "2024-03-15 00:00:00",
                "source": "巨潮公告",
            },
            {
                "title": "年报披露",
                "publish_time": "2024-03-10 00:00:00",
                "source": "巨潮公告",
            },
        ]

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(
            return_value=[
                {
                    "title": "业绩预告",
                    "publish_time": "2024-03-15 00:00:00",
                    "source": "巨潮公告",
                },
                {
                    "title": "年报披露",
                    "publish_time": "2024-03-10 00:00:00",
                    "source": "巨潮公告",
                },
            ]
        )
        mock_pool.return_value = mock_manager

        async def run_test():
            result = await NewsFetcher.get_stock_news("000001.SZ", limit=5)
            self.assertEqual(len(result), 2)
            self.assertEqual(result[0]["source"], "巨潮公告")

        asyncio.run(run_test())

    @patch("data.external.news_fetcher.ThreadPoolManager")
    def test_get_stock_news_timeout(self, mock_pool):
        """超时返回空列表"""
        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=TimeoutError())
        mock_pool.return_value = mock_manager

        async def run_test():
            result = await NewsFetcher.get_stock_news("000001.SZ", limit=5)
            self.assertEqual(result, [])

        asyncio.run(run_test())


class TestGetLatestGlobalNews(unittest.TestCase):
    """测试全球新闻获取（直连 CLS API）。"""

    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    def test_get_global_news_success(self, mock_get, mock_pool):
        """成功获取全球新闻"""
        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": {
                "roll_data": [
                    {
                        "title": "美联储加息",
                        "content": "美联储宣布加息25个基点",
                        "ctime": 1710469800,  # 2024-03-15 10:30:00 CST
                    },
                    {
                        "title": "经济数据公布",
                        "content": "最新经济数据出炉",
                        "ctime": 1710464400,  # 2024-03-15 09:00:00 CST
                    },
                ]
            }
        }
        _wire_http_get(mock_get, mock_resp)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_pool.return_value = mock_manager

        async def run_test():
            result = await NewsFetcher.get_latest_global_news(limit=20)
            self.assertEqual(len(result), 2)
            self.assertEqual(result[0]["title"], "美联储加息")
            self.assertEqual(result[0]["time"], "2024-03-15 10:30:00")

        asyncio.run(run_test())

    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    def test_get_global_news_empty(self, mock_get, mock_pool):
        """空 roll_data 返回空列表"""
        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"data": {"roll_data": []}}
        _wire_http_get(mock_get, mock_resp)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_pool.return_value = mock_manager

        async def run_test():
            result = await NewsFetcher.get_latest_global_news(limit=20)
            self.assertEqual(result, [])

        asyncio.run(run_test())

    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    def test_get_global_news_none_response(self, mock_get, mock_pool):
        """返回 None 时返回空列表"""
        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.status_code = 200
        mock_resp.json.return_value = None
        _wire_http_get(mock_get, mock_resp)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_pool.return_value = mock_manager

        async def run_test():
            result = await NewsFetcher.get_latest_global_news(limit=20)
            self.assertEqual(result, [])

        asyncio.run(run_test())

    @patch("httpx.AsyncClient")
    def test_get_global_news_runtime_error(self, mock_get):
        """RuntimeError 返回空列表且不触发熔断"""
        import data.external.news_fetcher as nf_mod

        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = RuntimeError("Pool error")

        async def run_test():
            result = await NewsFetcher.get_latest_global_news(limit=20)
            self.assertEqual(result, [])
            self.assertEqual(nf_mod._CLS_CONSECUTIVE_FAILURES, 0)

        asyncio.run(run_test())

    @patch("data.external.news_fetcher.ThreadPoolManager")
    @patch("httpx.AsyncClient")
    def test_get_global_news_missing_structure(self, mock_get, mock_pool):
        """返回 JSON 缺少 data 键时返回空列表"""
        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"unexpected": "structure"}
        _wire_http_get(mock_get, mock_resp)

        mock_manager = MagicMock()
        mock_manager.run_async = AsyncMock(side_effect=lambda tt, fn, *a, **kw: fn())
        mock_pool.return_value = mock_manager

        async def run_test():
            result = await NewsFetcher.get_latest_global_news(limit=20)
            self.assertEqual(result, [])

        asyncio.run(run_test())


class TestGetUSMajorMoves(unittest.TestCase):
    """测试美股动态获取"""

    @patch("httpx.AsyncClient")
    def test_get_us_moves_success(self, mock_get):
        """成功获取美股动态"""
        import data.external.news_fetcher as nf_mod

        nf_mod._US_MOVES_CACHE.clear()

        mock_resp = MagicMock()
        mock_resp.text = 'IO({"data": [{"name": "NVDA", "cname": "英伟达", "price": "100", "diff": "2.5", "chg": "2.5"}, {"name": "TSLA", "cname": "特斯拉", "price": "200", "diff": "-2.0", "chg": "-1.2"}]});'
        _wire_http_get(mock_get, mock_resp)

        async def run_test():
            result = await NewsFetcher.get_us_major_moves()
            self.assertIn("NVDA", result)

        asyncio.run(run_test())

    @patch("httpx.AsyncClient")
    def test_get_us_moves_empty(self, mock_get):
        """空数据返回默认消息"""
        import data.external.news_fetcher as nf_mod

        nf_mod._US_MOVES_CACHE.clear()

        mock_resp = MagicMock()
        mock_resp.text = 'IO({"data": []});'
        _wire_http_get(mock_get, mock_resp)

        async def run_test():
            result = await NewsFetcher.get_us_major_moves()
            self.assertIn("unavailable", result)

        asyncio.run(run_test())

    @patch("httpx.AsyncClient")
    def test_get_us_moves_none(self, mock_get):
        """None 数据返回默认消息"""
        import data.external.news_fetcher as nf_mod

        nf_mod._US_MOVES_CACHE.clear()

        # Sina JSONP 解析后 data 为空列表 -> 视为无数据
        mock_resp = MagicMock()
        mock_resp.text = 'IO({"data": []});'
        _wire_http_get(mock_get, mock_resp)

        async def run_test():
            result = await NewsFetcher.get_us_major_moves()
            self.assertIn("unavailable", result)

        asyncio.run(run_test())

    @patch("httpx.AsyncClient")
    def test_get_us_moves_error(self, mock_get):
        """错误返回错误消息"""
        import data.external.news_fetcher as nf_mod

        nf_mod._US_MOVES_CACHE.clear()

        _wire_http_get(mock_get, MagicMock())
        mock_get.return_value.get.side_effect = Exception("Network error")

        async def run_test():
            result = await NewsFetcher.get_us_major_moves()
            self.assertIn("unavailable", result)

        asyncio.run(run_test())


class TestGetHotConcepts(unittest.TestCase):
    """测试热门概念获取（B2：httpx 直连 HTTPS 新浪端点）"""

    @patch("httpx.AsyncClient")
    def test_get_hot_concepts_success(self, mock_client):
        """成功获取热门概念"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp(("人工智能", "3.5"), ("新能源", "2.1"), ("芯片", "-1.5"))
        _wire_http_get(mock_client, mock_resp)

        async def run_test():
            result = await NewsFetcher.get_hot_concepts(limit=8)
            self.assertEqual(len(result), 3)
            self.assertEqual(result[0]["name"], "人工智能")
            self.assertEqual(result[0]["color"], "red")

        asyncio.run(run_test())

    @patch("httpx.AsyncClient")
    def test_get_hot_concepts_with_green(self, mock_client):
        """下跌概念显示绿色"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp(("房地产", "-2.5"), ("银行", "-0.5"))
        _wire_http_get(mock_client, mock_resp)

        async def run_test():
            result = await NewsFetcher.get_hot_concepts(limit=8)
            self.assertEqual(result[0]["color"], "green")

        asyncio.run(run_test())

    @patch("httpx.AsyncClient")
    def test_get_hot_concepts_empty(self, mock_client):
        """空数据返回空列表"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = "var arr={}"
        _wire_http_get(mock_client, mock_resp)

        async def run_test():
            result = await NewsFetcher.get_hot_concepts(limit=8)
            self.assertEqual(result, [])

        asyncio.run(run_test())

    @patch("httpx.AsyncClient")
    def test_get_hot_concepts_none(self, mock_client):
        """响应异常（非对象 JSON）返回空列表"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = "var arr=[];"
        _wire_http_get(mock_client, mock_resp)

        async def run_test():
            result = await NewsFetcher.get_hot_concepts(limit=8)
            self.assertEqual(result, [])

        asyncio.run(run_test())

    @patch("httpx.AsyncClient")
    def test_get_hot_concepts_error(self, mock_client):
        """网络错误返回空列表"""
        _wire_http_get(mock_client, MagicMock())
        mock_client.return_value.get.side_effect = httpx.ConnectError("API error")

        async def run_test():
            result = await NewsFetcher.get_hot_concepts(limit=8)
            self.assertEqual(result, [])

        asyncio.run(run_test())


class TestNewsFetcherEdgeCases(unittest.TestCase):
    """测试边界条件"""

    @patch("httpx.AsyncClient")
    def test_concepts_with_nan_values(self, mock_client):
        """NaN 涨跌幅行被排除，不得伪装成 0.00% 平盘。"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = _concept_jsonp(("测试板块", "nan"))
        _wire_http_get(mock_client, mock_resp)

        async def run_test():
            result = await NewsFetcher.get_hot_concepts(limit=8)
            self.assertEqual(result, [])

        asyncio.run(run_test())

    @patch("httpx.AsyncClient")
    def test_concepts_missing_column(self, mock_client):
        """列数不足（新浪列序漂移防御）：跳过该行，返回空列表"""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(return_value=None)
        mock_resp.text = 'var arr={"gn_0":"gn_0,测试板块,50,10.0,0.1"}'
        _wire_http_get(mock_client, mock_resp)

        async def run_test():
            result = await NewsFetcher.get_hot_concepts(limit=8)
            self.assertEqual(result, [])

        asyncio.run(run_test())

    def test_run_with_python_string_storage_restores_global_option(self):
        """全局 pandas string_storage 应在调用后恢复。"""
        original = pd.options.mode.string_storage
        pd.options.mode.string_storage = "pyarrow"

        def _fetcher():
            self.assertEqual(pd.options.mode.string_storage, "python")
            return "ok"

        try:
            result = _run_with_python_string_storage(_fetcher)
            self.assertEqual(result, "ok")
            self.assertEqual(pd.options.mode.string_storage, "pyarrow")
        finally:
            pd.options.mode.string_storage = original


if __name__ == "__main__":
    unittest.main()
