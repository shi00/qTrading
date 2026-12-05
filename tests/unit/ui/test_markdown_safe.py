"""SEC-010: Tests for safe_open_url whitelist enforcement on ft.Markdown on_tap_link."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import webbrowser

from ui.components._markdown_safe import (
    ALLOWED_DOMAINS,
    _is_allowed_domain,
    _open_url_async,
    safe_open_url,
)
from utils.thread_pool import TaskType
import pytest


pytestmark = pytest.mark.unit


class TestAllowedDomains:
    def test_contains_expected_domains(self):
        assert "eastmoney.com" in ALLOWED_DOMAINS
        assert "sina.com.cn" in ALLOWED_DOMAINS
        assert "tushare.pro" in ALLOWED_DOMAINS


class TestIsAllowedDomain:
    def test_eastmoney_exact_match(self):
        assert _is_allowed_domain("https://eastmoney.com/stock") is True

    def test_eastmoney_subdomain(self):
        assert _is_allowed_domain("https://finance.eastmoney.com/stock") is True

    def test_sina_subdomain(self):
        assert _is_allowed_domain("https://finance.sina.com.cn/news") is True

    def test_tushare_pro(self):
        assert _is_allowed_domain("https://tushare.pro/document") is True

    def test_non_whitelisted_domain(self):
        assert _is_allowed_domain("https://evil.com/phish") is False

    def test_lookalike_domain_rejected(self):
        # noteastmoney.com should NOT match eastmoney.com
        assert _is_allowed_domain("https://noteastmoney.com") is False

    def test_suffix_lookalike_rejected(self):
        # "fakeeastmoney.com" does not end with ".eastmoney.com"
        assert _is_allowed_domain("https://fakeeastmoney.com") is False

    def test_invalid_url(self):
        assert _is_allowed_domain("not a url") is False

    def test_empty_url(self):
        assert _is_allowed_domain("") is False

    def test_no_hostname(self):
        assert _is_allowed_domain("/relative/path") is False

    def test_uppercase_hostname_matched(self):
        assert _is_allowed_domain("https://EASTMONEY.COM/stock") is True

    def test_http_scheme_allowed(self):
        assert _is_allowed_domain("http://sina.com.cn/news") is True

    def test_uppercase_scheme_allowed(self):
        assert _is_allowed_domain("HTTPS://SINA.COM.CN/news") is True

    def test_file_scheme_rejected(self):
        # 文件协议 + 白名单 hostname 不得放行
        assert _is_allowed_domain("file://sina.com.cn/share/payload") is False

    def test_javascript_scheme_rejected(self):
        assert _is_allowed_domain("javascript:alert(document.cookie)//sina.com.cn") is False

    def test_custom_scheme_rejected(self):
        assert _is_allowed_domain("custom-proto://sina.com.cn/payload") is False

    def test_ftp_scheme_rejected(self):
        assert _is_allowed_domain("ftp://sina.com.cn/file") is False

    def test_protocol_relative_url_rejected(self):
        assert _is_allowed_domain("//sina.com.cn/news") is False

    def test_userinfo_credentials_rejected(self):
        assert _is_allowed_domain("https://user:pass@sina.com.cn/news") is False

    def test_username_only_rejected(self):
        assert _is_allowed_domain("https://attacker@sina.com.cn/news") is False

    def test_trailing_dot_normalized(self):
        assert _is_allowed_domain("https://sina.com.cn./news") is True

    def test_trailing_dot_lookalike_rejected(self):
        assert _is_allowed_domain("https://sina.com.cn..evil.com/news") is False

    def test_empty_leading_label_rejected(self):
        assert _is_allowed_domain("https://.sina.com.cn/news") is False

    def test_subdomain_boundary_rejected(self):
        # eve.sina.com.cn 合法；sina.com.cn.evil.com 不合法
        assert _is_allowed_domain("https://eve.sina.com.cn/news") is True
        assert _is_allowed_domain("https://sina.com.cn.evil.com/news") is False

    def test_nul_control_char_rejected(self):
        assert _is_allowed_domain("https://sina.com.cn\x00.evil.com/news") is False

    def test_del_control_char_rejected(self):
        assert _is_allowed_domain("https://sina.com.cn\x7f.evil.com/news") is False

    def test_newline_injected_rejected(self):
        assert _is_allowed_domain("https://sina.com.cn\n.evil.com/news") is False

    def test_tab_injected_rejected(self):
        assert _is_allowed_domain("https://sina.com.cn\t.evil.com/news") is False

    def test_leading_whitespace_rejected(self):
        assert _is_allowed_domain(" https://sina.com.cn/news") is False

    def test_trailing_whitespace_rejected(self):
        assert _is_allowed_domain("https://sina.com.cn/news ") is False

    def test_unicode_nbsp_rejected(self):
        assert _is_allowed_domain("https://sina.com.cn\u00a0.evil.com/news") is False

    def test_empty_hostname_rejected(self):
        assert _is_allowed_domain("https:///news") is False

    def test_percent_encoded_host_rejected(self):
        assert _is_allowed_domain("https://%73ina.com.cn/news") is False


class TestSafeOpenUrl:
    def _make_event(self, url):
        page = MagicMock()
        e = MagicMock()
        e.data = url
        e.control.page = page
        e.page = page
        return e

    @pytest.mark.asyncio
    @patch("ui.components._markdown_safe.webbrowser.open")
    async def test_whitelisted_url_opened(self, mock_open):
        url = "https://finance.eastmoney.com/stock/000001"
        dispatched = []
        e = self._make_event(url)
        e.control.page.run_task.side_effect = lambda fn, *args: dispatched.append((fn, args))
        with patch("ui.components._markdown_safe.ThreadPoolManager") as mock_tp_cls:
            mock_tp = MagicMock()
            mock_tp_cls.return_value = mock_tp

            async def _run_now(_task_type, func, *args):
                func(*args)

            mock_tp.run_async = AsyncMock(side_effect=_run_now)
            safe_open_url(e)
            # R16: webbrowser.open 通过 page.run_task 调度 _open_url_async 异步执行
            mock_open.assert_not_called()
            e.control.page.run_task.assert_called_once_with(_open_url_async, url)
            assert len(dispatched) == 1
            submitted, args = dispatched[0]
            assert submitted is _open_url_async
            assert args == (url,)
            # 执行被调度的协程，验证仅经线程池触发一次浏览器打开
            await submitted(*args)
        mock_tp.run_async.assert_called_once_with(TaskType.IO, mock_open, url)
        mock_open.assert_called_once_with(url)

    @patch("ui.components._markdown_safe.webbrowser.open")
    def test_non_whitelisted_url_not_opened(self, mock_open):
        e = self._make_event("https://evil.com/phish")
        with patch("ui.components._markdown_safe.ThreadPoolManager") as mock_tp_cls:
            safe_open_url(e)
        mock_open.assert_not_called()
        e.control.page.run_task.assert_not_called()
        mock_tp_cls.assert_not_called()

    @patch("ui.components._markdown_safe.webbrowser.open")
    def test_empty_data_does_nothing(self, mock_open):
        e = MagicMock()
        e.data = ""
        safe_open_url(e)
        mock_open.assert_not_called()

    @patch("ui.components._markdown_safe.webbrowser.open")
    def test_missing_data_attr_does_nothing(self, mock_open):
        class EmptyEvent:
            pass

        safe_open_url(EmptyEvent())
        mock_open.assert_not_called()

    @patch("ui.components._markdown_safe.webbrowser.open")
    def test_all_three_whitelist_domains_opened(self, mock_open):
        for url in (
            "https://eastmoney.com/a",
            "https://sina.com.cn/b",
            "https://tushare.pro/c",
        ):
            mock_open.reset_mock()
            e = self._make_event(url)
            safe_open_url(e)
            # R16: webbrowser.open 通过 page.run_task 调度，不直接调用
            mock_open.assert_not_called()
            e.control.page.run_task.assert_called_once_with(_open_url_async, url)

    @patch("ui.components._markdown_safe.webbrowser.open")
    def test_file_scheme_with_whitelisted_host_not_opened(self, mock_open):
        e = self._make_event("file://sina.com.cn/share/payload")
        safe_open_url(e)
        assert mock_open.call_count == 0
        assert e.control.page.run_task.call_count == 0

    @patch("ui.components._markdown_safe.webbrowser.open")
    def test_userinfo_url_not_opened(self, mock_open):
        e = self._make_event("https://user:pass@sina.com.cn/news")
        safe_open_url(e)
        assert mock_open.call_count == 0
        assert e.control.page.run_task.call_count == 0

    @patch("ui.components._markdown_safe.webbrowser.open")
    def test_control_char_url_not_opened(self, mock_open):
        e = self._make_event("https://sina.com.cn\x00.evil.com/news")
        safe_open_url(e)
        assert mock_open.call_count == 0
        assert e.control.page.run_task.call_count == 0


class TestSafeOpenUrlToast:
    """SEC-010: 非白名单链接应 toast 提示"链接已拦截"。"""

    def _make_event_with_page(self, url):
        page = MagicMock()
        e = MagicMock()
        e.data = url
        e.control = MagicMock()
        e.control.page = page
        e.page = page
        return e

    @patch("ui.components._markdown_safe.webbrowser.open")
    def test_non_whitelisted_url_toast_uses_i18n_key(self, mock_open):
        """P3-25: toast 文案应经 I18n.get('markdown_link_blocked') 国际化。"""
        e = self._make_event_with_page("https://evil.com/phish")
        with (
            patch("ui.components._markdown_safe.ThreadPoolManager") as mock_tp_cls,
            patch("ui.components._markdown_safe.I18n") as mock_i18n,
        ):
            mock_i18n.get.return_value = "Link blocked"
            safe_open_url(e)
            mock_open.assert_not_called()
            e.control.page.run_task.assert_not_called()
            mock_tp_cls.assert_not_called()
            mock_i18n.get.assert_called_once_with("markdown_link_blocked")
            e.control.page.toast.show.assert_called_once_with("Link blocked", "error")

    @patch("ui.components._markdown_safe.webbrowser.open")
    def test_whitelisted_url_does_not_show_toast(self, mock_open):
        e = self._make_event_with_page("https://eastmoney.com/stock")
        safe_open_url(e)
        # R16: webbrowser.open 通过 page.run_task 调度，不直接调用
        mock_open.assert_not_called()
        e.control.page.run_task.assert_called_once_with(_open_url_async, "https://eastmoney.com/stock")
        # 白名单链接不应触发 toast
        assert not e.control.page.toast.show.called

    @patch("ui.components._markdown_safe.webbrowser.open")
    def test_non_whitelisted_url_without_page_falls_back_to_log(self, mock_open):
        e = MagicMock()
        e.data = "https://evil.com/phish"
        e.control = None
        e.page = None
        safe_open_url(e)
        mock_open.assert_not_called()

    @patch("ui.components._markdown_safe.webbrowser.open")
    def test_toast_exception_falls_back_to_log(self, mock_open):
        """toast 抛异常时降级为 logger.warning。"""
        e = self._make_event_with_page("https://evil.com/phish")
        e.control.page.toast.show.side_effect = RuntimeError("page closed")
        with (
            patch("ui.components._markdown_safe.ThreadPoolManager") as mock_tp_cls,
            patch("ui.components._markdown_safe.logger") as mock_logger,
        ):
            safe_open_url(e)
            mock_open.assert_not_called()
            e.control.page.run_task.assert_not_called()
            mock_tp_cls.assert_not_called()
            mock_logger.warning.assert_called()

    @patch("ui.components._markdown_safe.webbrowser.open")
    def test_whitelisted_url_without_page_falls_back_to_sync(self, mock_open):
        """R16: 白名单 URL 无 page 访问时降级为同步调用 + 警告日志。"""
        e = MagicMock()
        e.data = "https://eastmoney.com/stock"
        e.control = None
        e.page = None
        with patch("ui.components._markdown_safe.logger") as mock_logger:
            safe_open_url(e)
            mock_open.assert_called_once_with("https://eastmoney.com/stock")
            mock_logger.warning.assert_called()


class TestOpenUrlAsync:
    """R16: _open_url_async 通过 ThreadPoolManager offload webbrowser.open。"""

    @pytest.mark.asyncio
    async def test_uses_shared_url_launcher_when_page_context_available(self):
        """有渲染上下文 → 复用页面级 UrlLauncher（客户端打开，无同步阻塞 IO）。"""
        url = "https://eastmoney.com/stock"
        launcher = MagicMock()
        launcher.launch_url = AsyncMock(return_value=None)
        with (
            patch(
                "ui.components._markdown_safe.get_app_services",
                return_value=SimpleNamespace(url_launcher=launcher),
            ),
            patch("ui.components._markdown_safe.ThreadPoolManager") as mock_tp_cls,
        ):
            await _open_url_async(url)
        launcher.launch_url.assert_awaited_once_with(url)
        mock_tp_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_open_url_async_calls_webbrowser_via_threadpool(self):
        """_open_url_async 通过 ThreadPoolManager.run_async 调用 webbrowser.open。"""
        url = "https://eastmoney.com/stock"
        with patch("ui.components._markdown_safe.ThreadPoolManager") as mock_tp_cls:
            mock_tp = MagicMock()
            mock_tp_cls.return_value = mock_tp
            mock_tp.run_async = AsyncMock(return_value=None)
            await _open_url_async(url)
            mock_tp.run_async.assert_called_once_with(TaskType.IO, webbrowser.open, url)

    @pytest.mark.asyncio
    async def test_open_url_async_propagates_cancelled_error(self):
        """R2: _open_url_async 透传 asyncio.CancelledError。"""
        url = "https://eastmoney.com/stock"
        with patch("ui.components._markdown_safe.ThreadPoolManager") as mock_tp_cls:
            mock_tp = MagicMock()
            mock_tp_cls.return_value = mock_tp
            mock_tp.run_async = AsyncMock(side_effect=asyncio.CancelledError())
            with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 守卫：CancelledError 透传即契约，无附加状态可断言
                await _open_url_async(url)
