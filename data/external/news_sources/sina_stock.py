"""新浪个股新闻（vCB_AllNewsStock）解析内核与抓取（N1-2）。

数据源
------
``GET https://vip.stock.finance.sina.com.cn/corp/go.php/vCB_AllNewsStock/symbol/{sh600519}.phtml``
HTML，**GB18030 编码**（实测响应 charset 声明 ``gbk``，属 GB18030 子集），每页 40 条，
实测 2026-10-08 约 1.7 s。分页参数 ``Page``（``?Page=2`` 实测 200 / 40 条）。

列表结构（实测）
----------------
``<div class="datelist"><ul>`` 内每行形如::

    &nbsp;&nbsp;&nbsp;&nbsp;2026-10-08&nbsp;18:03&nbsp;&nbsp;<a target='_blank' href='URL'>标题</a> <br>

新闻行 ``href`` 用**单引号**；页面其余导航链接用双引号（实测 161 处），故规格正则
（仅匹配单引号 ``href='...'``）天然只命中新闻行，无需额外限定 ``datelist`` 区块。

时间口径
--------
行内时间 ``YYYY-MM-DD HH:MM`` **无秒**，换算前须补 ``:00`` 至 19 位（规格 §3.1），否则
按 16 位长度直接交解析会丢失时间。与 ``data/external/news_fetcher.py::_parse_news_time``
口径对齐：无时区文本按 CST 归属后转 **UTC tz-naive** 入库（:func:`parse_publish_time`）。

去重键
------
URL（规格 §3.3）。同页/跨页重复条目按 URL 去重（:func:`parse_news_list` 负责页内去重，
跨页由调用方按 ``source_id`` 汇总）。

边界说明
--------
- 本模块**不 import** ``data.external.news_fetcher``：既避免 ``news_sources`` ↔
  ``news_fetcher`` 循环导入，也为链 D（N3-4 修改 ``news_fetcher.py``）与本模块文件
  不相交留出并发空间；时间解析就地实现（口径一致，由单测与 ``_parse_news_time`` 对齐）。
- 关联标的：新浪个股页按代码抓取，标的由请求方已知；:func:`parse_news_list` 可传入
  ``symbol``（``sh``/``sz``/``bj`` + 6 位）并复用同包
  :func:`data.external.news_sources.sina_7x24.map_symbol_to_ts_code` 得到 ``ts_code``。
- 清洗（去 HTML 标签 / 模板语、近重复去重）由语料库任务 N1-4 承担，本模块只做结构解析与
  字段归一；标题的 HTML 实体反转义（``&quot;`` / ``&amp;`` 等，单次 unescape）在
  :func:`parse_news_list` 内完成，避免实体原样入库 / 进 Prompt（D5-08）。
"""

import datetime
import re
from html import unescape
from typing import Any

import httpx

from data.external.news_sources.sina_7x24 import map_symbol_to_ts_code
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.proxy_manager import ProxyManager
from utils.time_utils import to_utc_for_db

SOURCE_NAME = "sina_stock"
SINA_STOCK_BASE_URL = "https://vip.stock.finance.sina.com.cn/corp/go.php/vCB_AllNewsStock/symbol"
SINA_STOCK_HOST = "vip.stock.finance.sina.com.cn"
SINA_STOCK_REFERER = "https://vip.stock.finance.sina.com.cn/"
FETCH_TIMEOUT_SECONDS = 10.0
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
PAGE_SIZE = 40
NEWS_ENCODING = "gb18030"

# ts_code 交易所后缀（Tushare 大写后缀 → 新浪小写前缀；与 sina_7x24._EXCHANGE_SUFFIX 互逆）
_EXCHANGE_PREFIX = {"sh": "sh", "sz": "sz", "bj": "bj"}
# 新浪个股代码正向白名单：小写交易所前缀 + 恰好 6 位数字（与 sina_7x24._CN_SYMBOL_RE 同口径）。
# ``symbol`` 会被直接拼入请求路径，故必须先校验：任意 ``../`` / ``?`` / ``&`` / 反斜杠片段
# 都会构成路径穿越或任意路径注入（D07-11）。
_SYMBOL_RE = re.compile(r"^(?:sh|sz|bj)\d{6}$")

# 规格 §3.1 列表行正则：无秒时间 + 单引号 href（页面导航链接为双引号，天然不命中）
LIST_ROW_RE = re.compile(r"(\d{4}-\d{2}-\d{2})&nbsp;(\d{2}:\d{2})&nbsp;&nbsp;<a[^>]*href='([^']+)'[^>]*>([^<]+)</a>")
# 列表容器标记（实测 ``<div class="datelist"><ul>``）；真实空页保留容器，拦截页不含
LIST_ENVELOPE_MARKER = 'class="datelist"'


def ts_code_to_symbol(ts_code: object) -> str | None:
    """Tushare ``ts_code``（``600519.SH``）→ 新浪个股 symbol（``sh600519``）。

    与 :func:`sina_7x24.map_symbol_to_ts_code` 互逆：仅接受 6 位数字代码 + ``SH``/``SZ``/``BJ``
    （大小写不敏感）后缀；其余（指数 ts_code 语义由调用方自行判断、无后缀、非数字）返回 ``None``。
    """
    if not isinstance(ts_code, str):
        return None
    code, _, suffix = ts_code.strip().rpartition(".")
    prefix = _EXCHANGE_PREFIX.get(suffix.strip().lower())
    if prefix is None or len(code) != 6 or not code.isdigit():
        return None
    return f"{prefix}{code}"


def build_url(symbol: str, page: int = 1) -> str:
    """构造个股新闻列表页 URL。

    - ``page == 1``：规格 §3.1 的干净 URL（``.../symbol/{symbol}.phtml``）；
    - ``page > 1``：追加实测确认的分页参数（``?Page={page}``）。

    ``symbol`` 会原样拼入请求路径，故先按 :data:`_SYMBOL_RE` 正向白名单校验（大小写与首尾空白
    归一后须为 ``sh``/``sz``/``bj`` + 6 位数字），再以小写形态拼接，避免调用方传入
    ``../../etc`` 之类的路径片段造成路径穿越 / 任意路径注入（D07-11）。

    Raises:
        ValueError: ``symbol`` 非 ``sh``/``sz``/``bj`` + 6 位数字形态（含路径片段、参数注入、
            非法前缀）；调用方失败即失败，不得静默拼出异常 URL。
    """
    normalized = symbol.strip().lower() if isinstance(symbol, str) else ""
    if not _SYMBOL_RE.match(normalized):
        # 非法代码本身不含凭证，仅回显前 32 字符以免异常消息被超长入参撑爆
        raise ValueError(f"Invalid Sina stock symbol: {normalized[:32]!r}")
    base = f"{SINA_STOCK_BASE_URL}/{normalized}.phtml"
    return base if page <= 1 else f"{base}?Page={page}"


def build_client_kwargs() -> dict[str, Any]:
    """构造 ``httpx`` 客户端 kwargs：按 NO_PROXY 语义注入代理 + 常规 UA / Referer / timeout。"""
    kwargs: dict[str, Any] = dict(ProxyManager.get_httpx_proxy_kwargs(SINA_STOCK_HOST))
    kwargs["timeout"] = FETCH_TIMEOUT_SECONDS
    kwargs["headers"] = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": SINA_STOCK_REFERER,
    }
    return kwargs


def decode_html(content: bytes | str) -> str:
    """把响应体解码为文本（GB18030；非法字节用替换符兜底，不抛异常）。

    新浪个股页实测 charset 声明 ``gbk``，GB18030 为其超集，统一按 GB18030 解码。
    """
    if isinstance(content, str):
        return content
    return content.decode(NEWS_ENCODING, errors="replace")


def parse_publish_time(raw: object) -> datetime.datetime | None:
    """行内时间（``YYYY-MM-DD HH:MM``，北京时间，**无秒**）→ UTC tz-naive。

    无秒时先补 ``:00`` 至 19 位再解析（规格 §3.1）；口径与
    ``news_fetcher._parse_news_time`` 一致：无时区文本按 CST 归属后转 UTC、去 tzinfo。
    长度不在 19~23 位或格式不符返回 ``None``（调用方按缺失时间处理）。
    """
    text = str(raw).strip() if raw is not None else ""
    if len(text) == 16:  # YYYY-MM-DD HH:MM（无秒）
        text = f"{text}:00"
    if len(text) < 19 or len(text) > 23:
        return None
    try:
        parsed = datetime.datetime.strptime(text, "%Y-%m-%d %H:%M:%S")  # noqa: DTZ007  行内时间为 CST 本地时间文本，无时区字面量
    except ValueError:
        return None
    return to_utc_for_db(parsed)


def parse_news_list(html: object, *, symbol: str | None = None) -> list[dict[str, Any]]:
    """解析列表页 HTML 为归一化文档列表（按 URL 去重、保留首次出现顺序）。

    归一化 schema::

        {
            "source": "sina_stock",
            "source_id": str,               # 去重键（规格 §3.3）= URL
            "text": str,                    # 标题（HTML 实体单次反转义）
            "publish_time": datetime | None,  # UTC tz-naive
            "source_url": str,
            "symbol": str | None,           # 请求所用的新浪代码（如 sh600519）
            "ts_code": str | None,          # 由 symbol 映射（不可映射为 None）
        }

    ``symbol`` 为本次抓取所用的新浪代码（标的由请求方已知）；缺省时 ``symbol``/``ts_code``
    为 ``None``（调用方自行补关联）。
    """
    if not isinstance(html, str) or not html:
        return []
    ts_code = map_symbol_to_ts_code(symbol) if symbol else None
    seen: set[str] = set()
    docs: list[dict[str, Any]] = []
    for date_part, time_part, url, title in LIST_ROW_RE.findall(html):
        source_url = url.strip()
        if not source_url or source_url in seen:
            continue
        seen.add(source_url)
        docs.append(
            {
                "source": SOURCE_NAME,
                "source_id": source_url,
                "text": unescape(title).strip(),
                "publish_time": parse_publish_time(f"{date_part} {time_part}"),
                "source_url": source_url,
                "symbol": symbol,
                "ts_code": ts_code,
            }
        )
    return docs


def has_expected_envelope(html: object) -> bool:
    """是否为该源必需的 envelope：HTML 含列表容器 ``class="datelist"``。

    真实空页仍保留该容器（``<ul></ul>``）；登录 / 拦截页、错误页与 wrong-type 响应不含它，
    返回 ``False``，调用方据此判为解析失败而非空结果。
    """
    return isinstance(html, str) and LIST_ENVELOPE_MARKER in html


@log_async_operation(operation_name="sina_stock_fetch_page", threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
async def fetch_page(
    client: httpx.AsyncClient,
    symbol: str,
    page: int = 1,
) -> str:
    """请求单页个股新闻列表并返回 **GB18030 解码后**的 HTML 文本。

    仅发请求 + 解码，不解析（解析交给 :func:`parse_news_list`）；异常向上抛，由调用方决定
    限速 / 熔断 / 降级。httpx async-native，可被外层 ``asyncio.wait_for`` 取消。
    """
    response = await client.get(build_url(symbol, page))
    response.raise_for_status()
    return decode_html(response.content)


def fetch_page_sync(symbol: str, page: int = 1) -> str:
    """**同步**请求单页个股新闻列表并返回解码后的 HTML 文本（N3-4 在线内核专用）。

    供 ``news_fetcher._fetch_stock_news_core`` 同步内核（IO 线程池线程执行）调用：
    必须保持纯同步、**不得**套 ``@log_async_operation`` 等 async 装饰器（R16 语义：
    同步阻塞段在线程池中执行，不进事件循环）。与 :func:`fetch_page` 共用
    :func:`build_client_kwargs`（代理 / UA / Referer / timeout）与 :func:`decode_html`。
    """
    with httpx.Client(**build_client_kwargs()) as client:
        response = client.get(build_url(symbol, page))
        response.raise_for_status()
        return decode_html(response.content)
