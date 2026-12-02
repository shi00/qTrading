"""SEC-010: Safe URL opening for ft.Markdown ``on_tap_link`` callbacks.

LLM 生成的 Markdown 内容可能包含任意链接，用户点击后若直接打开会带来
钓鱼/恶意站点风险。本模块提供 ``safe_open_url`` 作为 ``ft.Markdown``
的 ``on_tap_link`` 回调，仅放行金融数据相关的白名单域名。
"""

import logging
import webbrowser
from urllib.parse import urlparse

from ui.i18n import I18n
from utils.sanitizers import DataSanitizer
from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)

# 白名单域名：金融数据相关站点，hostname 以这些域名结尾（含子域名）即放行。
ALLOWED_DOMAINS: tuple[str, ...] = ("eastmoney.com", "sina.com.cn", "tushare.pro")

# 仅放行 http/https：file://、javascript: 及自定义本地协议可绕过 hostname 白名单唤起本机处理器。
ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})

# 拦截原因码：固定枚举、不含任何 URL 内容，供日志记录（R9：原始 URL 的
# path/query/userinfo 一律不得落盘）。
BLOCKED_INVALID = "blocked_invalid"
BLOCKED_SCHEME = "blocked_scheme"
BLOCKED_CREDENTIALS = "blocked_credentials"
BLOCKED_HOST = "blocked_host"
BLOCKED_DOMAIN = "blocked_domain"


def _classify_url(url: str) -> str | None:
    """判定 URL 是否放行：返回 ``None`` 表示放行，否则返回固定拦截原因码。

    放行判定顺序：字符串类型/非空 → 无控制字符与空白 → scheme 白名单 →
    无内嵌凭据（userinfo）→ hostname 非空 → 尾点归一化与标签完整性 →
    白名单精确/子域边界匹配。任一环节不通过即返回对应原因码。
    """
    if not isinstance(url, str) or not url:
        return BLOCKED_INVALID
    # urlparse 会静默丢弃部分控制字符（如 \t\r\n），必须在解析前拦截以免解析歧义
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return BLOCKED_INVALID
    try:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ALLOWED_SCHEMES:
            return BLOCKED_SCHEME
        if parsed.username is not None or parsed.password is not None:
            return BLOCKED_CREDENTIALS
        hostname = parsed.hostname
    except Exception as e:
        logger.debug("[MarkdownSafe] urlparse failed: %s", DataSanitizer.sanitize_error(e), exc_info=True)
        return BLOCKED_INVALID
    if not hostname:
        return BLOCKED_HOST
    hostname = hostname.lower().rstrip(".")
    # 拒绝空标签（前导/连续句点）等异常 hostname 形态
    if not hostname or any(not label for label in hostname.split(".")):
        return BLOCKED_HOST
    if hostname in ALLOWED_DOMAINS or any(hostname.endswith("." + allowed) for allowed in ALLOWED_DOMAINS):
        return None
    return BLOCKED_DOMAIN


def _is_allowed_domain(url: str) -> bool:
    """检查 URL 是否为 http/https 且 hostname 在白名单中（子域名也算）。"""
    return _classify_url(url) is None


def _show_blocked_toast(page) -> None:
    """在给定 page 上显示"链接已拦截"提示。

    CLAUDE.md §3.2 声明式 UI: 用 ``page.toast.show`` 替代 ``page.show_dialog(ft.SnackBar)``
    (``page.toast`` 由 application.py 启动时动态挂载).
    P3-25: 文案经 ``I18n.get("markdown_link_blocked")`` 国际化（en_US 下显示 "Link blocked"）。
    """
    page.toast.show(I18n.get("markdown_link_blocked"), "error")


def safe_open_url(e) -> None:
    """``ft.Markdown`` 的 ``on_tap_link`` 回调：仅打开白名单域名的链接。

    R16: ``webbrowser.open`` 是同步阻塞 IO，白名单 URL 通过 ``page.run_task``
    调度异步包装函数 ``_open_url_async``，由 ThreadPoolManager offload 到 IO 线程池。
    无 page 访问时降级为同步调用并 logger.warning（向后兼容，测试场景）。

    非白名单链接会通过 toast 提示"链接已拦截"；若事件对象无法访问
    page，降级为 ``logger.warning``。拦截日志只记录固定原因码（R9），
    不含原始 URL 的 path/query/userinfo。

    Args:
        e: flet ControlEvent，``e.data`` 为被点击的 URL 字符串。
    """
    url = getattr(e, "data", "") or ""
    if not url:
        return
    blocked_reason = _classify_url(url)
    if blocked_reason is not None:
        # 非白名单：优先弹窗提示，降级为日志
        # 项目约定通过 e.control.page 访问 page（见 backtest_config_panel.py）
        page = None
        control = getattr(e, "control", None)
        if control is not None:
            page = getattr(control, "page", None)
        if page is None:
            page = getattr(e, "page", None)
        if page is not None:
            try:
                _show_blocked_toast(page)
            except Exception as exc:
                logger.warning(
                    "[MarkdownSafe] Failed to show toast: %s", DataSanitizer.sanitize_error(exc), exc_info=True
                )
                logger.warning("[MarkdownSafe] Blocked non-whitelisted URL: reason=%s", blocked_reason)
        else:
            logger.warning("[MarkdownSafe] Blocked non-whitelisted URL: reason=%s", blocked_reason)
        return

    # 白名单 URL：通过 page.run_task 调度异步打开（R16 合规）
    page = None
    control = getattr(e, "control", None)
    if control is not None:
        page = getattr(control, "page", None)
    if page is None:
        page = getattr(e, "page", None)
    if page is not None:
        page.run_task(_open_url_async, url)
    else:
        # 无 page 访问（测试场景或异常时态）：降级为同步调用并警告
        logger.warning("[MarkdownSafe] page.run_task unavailable, fallback to sync webbrowser.open")
        webbrowser.open(url)


async def _open_url_async(url: str) -> None:
    """异步打开 URL（R16: webbrowser.open 通过 ThreadPoolManager offload）。

    由 ``safe_open_url`` 经 ``page.run_task`` 调度，在 IO 线程池执行
    ``webbrowser.open``，避免阻塞 Flet 主循环。

    Raises:
        asyncio.CancelledError: R2 透传（由 ``await`` 自动传播）
    """
    await ThreadPoolManager().run_async(TaskType.IO, webbrowser.open, url)
