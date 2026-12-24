"""news_feed — 声明式组件 (Phase B.2).

从命令式容器子类重写为 ``@ft.component`` 函数组件范式
(CLAUDE.md §3.2 MVVM, §3.3 声明式 UI).

变更要点:
- 旧命令式容器子类 → ``@ft.component def NewsFeed(news_rows, ...)``
- 移除所有命令式 API（批量替换/前插/后插/标签更新/locale 刷新/theme 刷新/手动刷新）
- i18n/theme 通过 ``ft.use_state(*.get_observable_state)`` 订阅自动重渲染
- 状态驱动渲染: news_rows/has_more 由消费方通过 props 推送触发重渲染
  (增量更新在声明式下由消费方推送完整 list，组件直接渲染)
- 情感着色由入库 ``market_news.sentiment`` 决定（``_sentiment_style`` 纯函数）；
  缺失/未知一律中性不着色（R21：不做本地关键词猜测）
- content→id 映射不再必要（声明式下 tag 更新由消费方推送新 news_rows 触发重渲染）
- L771 合规: news_rows: tuple[NewsRow, ...] 替代 DataFrame
- 时间显示: 今日 → ``HH:MM``；非今日 → ``MM-DD HH:MM``；换日插入日期分隔条
  (``_build_news_controls``，``today`` 由 ``utils.time_utils.get_now()`` 注入)
"""

import datetime
import re
from collections.abc import Callable

import flet as ft

from ui.components.flet_type_helpers import safe_on_click
from ui.hooks import use_viewmodel
from ui.i18n import I18n, get_observable_state
from ui.theme import AppColors, AppStyles
from ui.viewmodels.business_research_view_model import OBJECT_KIND_NEWS
from ui.viewmodels.home_view_model import NewsRow, NewsWindowCoverage
from ui.viewmodels.multi_subject_research_view_model import (
    MISSING_REASON_IDENTITY,
    MultiSubjectResearchState,
    MultiSubjectResearchViewModel,
    SubjectCandidate,
)
from ui.components.multi_subject_research_panel import MultiSubjectResearchPanel
from utils.config_models import NEWS_CATEGORY_MAP
from utils.time_utils import from_utc_to_cst, get_now

# 情感着色数据源：入库 ``market_news.sentiment``（见 ``NewsRow.sentiment``），
# 由 ``_sentiment_style`` 归一后决定颜色；缺失/未知一律中性（R21：不做关键词猜测）。

# data 层返回业务 code (如 "no_title"), View 层维护 code → i18n key 映射,
# 在渲染时按当前 locale 翻译 (CLAUDE.md §3.2 i18n 状态驱动；data 层不感知 locale).
NEWS_TITLE_CODE_TO_I18N_KEY: dict[str, str] = {"no_title": "news_no_title"}

# A 股股票代码「强标记」正则 (UX-09 MINOR-03 / M27-08): 仅匹配带交易所前缀 (SH/SZ/BJ)
# 或被括号包裹的 6 位数字 (如 SZ000001 / （600519） / （SH600519）), 不匹配孤立 6 位数字——
# 裸数字易把金额/数量 (如「募资 600000 万元」「成交 300750 手」) 当股票代码, 且这些数值
# 本身可能恰好是合法代码, 故必须依赖强标记 + 有效代码集合双重校验 (见 _extract_stock_codes)。
# 保留交易所前缀捕获组 (M27-08): 「上证指数 SH000001」中 000001 是沪市指数,
# 000001.SZ 才是平安银行; 丢掉交易所会伪造出「查看个股(000001)」错误链接。
_STOCK_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<prefix>SH|SZ|BJ)(?P<prefixed_code>\d{6})(?!\d)"
    r"|[（(]\s*(?:(?P<bracket_prefix>SH|SZ|BJ)\s*)?(?P<bracket_code>\d{6})\s*[）)]",
    re.IGNORECASE,
)


def _sentiment_style(sentiment: str | None) -> str:
    """将入库 sentiment 值归一为着色风格 token: ``positive`` / ``negative`` / ``neutral``.

    - 大小写不敏感（DB 存在 ``Positive``/``positive`` 混用）；
    - ``None`` / 空白 / 未知取值 → ``neutral``（R21：缺失不伪装、不做本地关键词猜测）。

    仅识别入库写入方（``news_classifier``）产出的 ``Positive`` / ``Negative``，
    其余（含 ``Neutral``）一律中性不着色。
    """
    if not sentiment:
        return "neutral"
    key = sentiment.strip().lower()
    if key == "positive":
        return "positive"
    if key == "negative":
        return "negative"
    return "neutral"


# D5-07：标签持久化格式 `<emoji>|<category_code>`（services 层产出，语言无关）。
# 渲染层按当前 locale 翻译分类码；规则回退码带 `rule:` 前缀（仅溯源，不影响展示）。
_NEWS_TAG_SEPARATOR = "|"
_NEWS_TAG_RULE_PREFIX = "rule:"
_L2_TO_L1: dict[str, str] = {
    l2_code: l1_code for l1_code, l2_codes in NEWS_CATEGORY_MAP.items() for l2_code in l2_codes
}

# 存量数据兼容（冻结别名，不随 locale 文案漂移）：旧实现把本地化展示文本写进
# tags，新实现只写分类码；以下表把历史中文/英文标签映射回语言无关分类码/标签键。
_LEGACY_TAG_KEY_BY_TOKEN: dict[str, str] = {
    "policy": "tag_policy",
    "政策": "tag_policy",
    "global": "tag_global",
    "外盘": "tag_global",
    "macro": "tag_macro",
    "宏观": "tag_macro",
    "stock": "tag_stock",
    "个股": "tag_stock",
    "market": "tag_market",
    "市场": "tag_market",
    "international": "tag_international",
    "国际": "tag_international",
    "intl": "tag_international",
}
_LEGACY_L1_DISPLAY_TO_CODE: dict[str, str] = {
    "金融核心": "finance",
    "Finance": "finance",
    "宏观经济": "macro_economy",
    "Macro Economy": "macro_economy",
    "国际地缘": "geopolitics",
    "Geopolitics": "geopolitics",
    "行业产业": "industry",
    "Industry": "industry",
    "其他人文": "other",
    "Other": "other",
}
_LEGACY_L2_DISPLAY_TO_CODE: dict[str, str] = {
    "A股市场": "finance.a_stock",
    "A-Share Market": "finance.a_stock",
    "港美股": "finance.hk_us",
    "HK & US Markets": "finance.hk_us",
    "期货市场": "finance.futures",
    "Futures": "finance.futures",
    "贵金属": "finance.precious_metals",
    "Precious Metals": "finance.precious_metals",
    "外汇市场": "finance.forex",
    "Forex": "finance.forex",
    "宏观政策": "finance.macro_policy",
    "Macro Policy": "finance.macro_policy",
    "宏观数据": "macro_economy.macro_data",
    "Macro Data": "macro_economy.macro_data",
    "财政政策": "macro_economy.fiscal_policy",
    "Fiscal Policy": "macro_economy.fiscal_policy",
    "国际宏观": "macro_economy.intl_macro",
    "Intl Macro": "macro_economy.intl_macro",
    "冲突与博弈": "geopolitics.conflict",
    "Conflict & Game": "geopolitics.conflict",
    "能源格局": "geopolitics.energy",
    "Energy Landscape": "geopolitics.energy",
    "科技板块": "industry.tech",
    "Tech Sector": "industry.tech",
    "消费板块": "industry.consumer",
    "Consumer Sector": "industry.consumer",
    "能源板块": "industry.energy_sector",
    "Energy Sector": "industry.energy_sector",
    "金融板块": "industry.financial_sector",
    "Financial Sector": "industry.financial_sector",
    "民生": "other.livelihood",
    "Livelihood": "other.livelihood",
    "娱乐": "other.entertainment",
    "Entertainment": "other.entertainment",
}
_LEGACY_TAG_KEY_CASEFOLD: dict[str, str] = {k.casefold(): v for k, v in _LEGACY_TAG_KEY_BY_TOKEN.items()}
_LEGACY_L1_CASEFOLD: dict[str, str] = {k.casefold(): v for k, v in _LEGACY_L1_DISPLAY_TO_CODE.items()}
_LEGACY_L2_CASEFOLD: dict[str, str] = {k.casefold(): v for k, v in _LEGACY_L2_DISPLAY_TO_CODE.items()}

# 旧实现把分类失败的伪标签数值/兜底文案直接落库（如 ``unknown`` / ``News`` / ``资讯``）。
# 这些值不携带任何分类信息，按 R21 视为缺失，渲染时抑制而不是继续展示。
_LEGACY_PSEUDO_TAGS: frozenset[str] = frozenset({"unknown", "news", "资讯"})


def _translate_tag(raw_tag: str) -> str:
    """Translate stored tag to the current locale at render time.

    新格式 ``<emoji>|<code>`` 按分类码翻译；存量本地化文本（含旧模板包裹形式）
    经冻结别名表映射回分类码后重译，历史数据不改写。未知标签原样返回。
    """
    if not raw_tag:
        return ""
    tags = [t.strip() for t in raw_tag.split(",") if t.strip()]
    translated_parts = [rendered for t in tags if (rendered := _render_tag_token(t))]
    return ",".join(translated_parts)


def _render_tag_token(token: str) -> str:
    if _NEWS_TAG_SEPARATOR in token:
        emoji, _, spec = token.partition(_NEWS_TAG_SEPARATOR)
        code = spec.strip()
        if code.startswith(_NEWS_TAG_RULE_PREFIX):
            code = code[len(_NEWS_TAG_RULE_PREFIX) :]
        translated = _translate_category_code(code)
        return _format_news_tag(emoji.strip(), translated) if translated else token

    inner = _strip_tag_delimiters(token)
    if inner.casefold() in _LEGACY_PSEUDO_TAGS:
        return ""
    tag_key = _LEGACY_TAG_KEY_CASEFOLD.get(inner.casefold())
    if tag_key is not None:
        return I18n.get(tag_key)

    # 旧模板串：`<emoji> <本地化分类>`（emoji 与分类之间以空白分隔）
    head, sep, tail = inner.partition(" ")
    if sep:
        tail = tail.strip()
        if tail.casefold() in _LEGACY_PSEUDO_TAGS:
            return ""
        tail_key = _LEGACY_TAG_KEY_CASEFOLD.get(tail.casefold())
        if tail_key is not None:
            return _format_news_tag(head.strip(), I18n.get(tail_key))
        code = _legacy_category_code(tail)
        translated = _translate_category_code(code) if code else ""
        if translated:
            return _format_news_tag(head.strip(), translated)

    code = _legacy_category_code(inner)
    translated = _translate_category_code(code) if code else ""
    if translated:
        # 带旧模板括号的历史串补回本地化模板；纯分类文本只做翻译
        return _format_news_tag("", translated) if inner != token else translated
    return token


def _strip_tag_delimiters(token: str) -> str:
    if len(token) >= 2 and ((token[0] == "【" and token[-1] == "】") or (token[0] == "[" and token[-1] == "]")):
        return token[1:-1].strip()
    return token


def _legacy_category_code(text: str) -> str | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    direct = _LEGACY_L1_CASEFOLD.get(cleaned.casefold())
    if direct is not None:
        return direct
    for l1_display, l1_code in _LEGACY_L1_DISPLAY_TO_CODE.items():
        prefix = f"{l1_display}-"
        if cleaned.casefold().startswith(prefix.casefold()):
            remainder = cleaned[len(prefix) :].strip()
            return _LEGACY_L2_CASEFOLD.get(remainder.casefold(), l1_code)
    return _LEGACY_L2_CASEFOLD.get(cleaned.casefold())


def _translate_category_code(code: str) -> str:
    l1_code, _, l2_code = code.partition(".")
    if l1_code in NEWS_CATEGORY_MAP:
        translated_l1 = I18n.get(f"news_l1_{l1_code}", default=l1_code)
        if not l2_code:
            return translated_l1
        if l2_code in NEWS_CATEGORY_MAP[l1_code]:
            return f"{translated_l1}-{I18n.get(f'news_l2_{l2_code}', default=l2_code)}"
        # 归属不一致（如旧映射把 macro_policy 记到 macro_economy）：以 L2 的实际归属为准。
        owner = _L2_TO_L1.get(l2_code)
        if owner is not None:
            translated_owner = I18n.get(f"news_l1_{owner}", default=owner)
            return f"{translated_owner}-{I18n.get(f'news_l2_{l2_code}', default=l2_code)}"
        return translated_l1
    if code and code in _L2_TO_L1:
        return I18n.get(f"news_l2_{code}", default=code)
    return ""


def _format_news_tag(emoji: str, category: str) -> str:
    """按当前 locale 组装标签；emoji 缺失（空串）时退化为纯分类文本模板。

    emoji 仅来自持久化数据（新格式 ``<emoji>|<code>`` 或存量标签），源码不提供
    兜底 emoji（P2-7：UI 源码禁止 emoji/dingbat 字面量）。
    """
    emoji = emoji.strip()
    if emoji:
        return I18n.get("news_tag_format", emoji=emoji, category=category)
    return I18n.get("news_tag_format_text_only", category=category)


def _translate_title_code(code: str) -> str:
    """Translate title business code to localized string.

    data 层返回业务 code (如 "no_title"), View 层维护 code → i18n key 映射,
    在渲染时按当前 locale 翻译 (CLAUDE.md §3.2 i18n 状态驱动；data 层不感知 locale).
    """
    if not code:
        return ""
    i18n_key = NEWS_TITLE_CODE_TO_I18N_KEY.get(code)
    if i18n_key is None:
        return ""
    return I18n.get(i18n_key)


def _news_display_name(row: NewsRow) -> str:
    """资讯在多选列表中的展示名（截断正文；无正文时用稳定 id，不伪造标题）。"""

    content = row.content or ""
    display = content if len(content) <= 40 else f"{content[:40]}…"
    if display:
        return display
    return f"news {row.news_id}" if row.news_id is not None else ""


def _build_multi_subject_candidates(news_rows: tuple[NewsRow, ...]) -> tuple[SubjectCandidate, ...]:
    """把资讯行冻结为多选候选（纯函数）：同一 news_id 去重，无稳定 id 的行不可选。"""

    candidates: list[SubjectCandidate] = []
    seen: set[str] = set()
    for row in news_rows:
        display = _news_display_name(row)
        if row.news_id is None:
            if display:
                candidates.append(
                    SubjectCandidate(
                        object_kind=OBJECT_KIND_NEWS,
                        object_id="",
                        display_name=display,
                        missing_reason=MISSING_REASON_IDENTITY,
                    )
                )
            continue
        news_id = str(row.news_id)
        key = f"{OBJECT_KIND_NEWS}:{news_id}"
        if key in seen:
            continue
        seen.add(key)
        candidates.append(
            SubjectCandidate(object_kind=OBJECT_KIND_NEWS, object_id=news_id, display_name=display or news_id)
        )
    return tuple(candidates)


def _build_news_multi_research_controls(
    state: MultiSubjectResearchState,
    *,
    on_open: Callable[[], None],
    on_toggle: Callable[[str], None],
    on_select_all: Callable[[], None],
    on_clear: Callable[[], None],
    on_submit: Callable[[], None],
    on_close: Callable[[], None],
) -> list[ft.Control]:
    """资讯多选入口按钮 + 对照面板（未接线研究入口时由调用方跳过）。"""

    controls: list[ft.Control] = [
        ft.Row(
            [
                ft.OutlinedButton(
                    content=ft.Text(I18n.get("agent_multi_subject_open"), size=AppStyles.FONT_SIZE_BODY_SM),
                    icon=ft.Icons.CHECKLIST,
                    on_click=safe_on_click(on_open),
                )
            ],
            alignment=ft.MainAxisAlignment.END,
        )
    ]
    if state.open:
        controls.insert(
            0,
            MultiSubjectResearchPanel(
                state=state,
                on_toggle=on_toggle,
                on_select_all=on_select_all,
                on_clear=on_clear,
                on_submit=on_submit,
                on_close=on_close,
            ),
        )
    return controls


def _extract_stock_codes(
    content: str,
    valid_codes: frozenset[str] | None = None,
    *,
    valid_stock_ts_codes: frozenset[str] | None = None,
) -> list[str]:
    """从新闻内容提取被强标记指向的 A 股股票代码 (6 位, 按出现顺序去重).

    UX-09 MINOR-03: 仅认可「带 SH/SZ/BJ 前缀」或「被括号包裹」的 6 位数字。
    孤立 6 位数字不再匹配: 金额/数量 (如「募资 600000 万元」「成交 300750 手」) 与股票
    代码同形, 且这些数值本身可能恰好是合法代码, 仅靠正则或代码集合都无法区分, 故以
    强标记为准, 从源头杜绝误链接 (R21 精神: 宁可少链接也不伪造可信引用)。

    M27-08: 带交易所前缀的引用保留交易所身份后再校验——
    「上证指数 SH000001」的 ``000001.SH`` 是指数, 不能借裸 ``000001`` 冒充平安银行
    (``000001.SZ``)。因此:

    - 带前缀 (含括号内带前缀, 如 ``（SH600519）``) 的候选必须以 ``CODE.EXCHANGE``
      落在 ``valid_stock_ts_codes`` (``stock_basic`` 完整股票身份集合) 内才展示;
      未提供该集合时一律不展示 (宁少链接不伪造)。
    - 括号内无交易所 (如 ``（600519）``) 维持既有 ``valid_codes`` (6 位 symbol) 校验。

    正文含多只股票时返回多个代码 (按出现顺序), 供渲染多个「查看个股」链接。
    返回值为 6 位 symbol (不含交易所), 与深链 ``screener:<code>`` 协议一致。

    Args:
        content: 新闻正文。
        valid_codes: 有效 6 位股票代码集合 (源自 ``stock_basic``); 为空/None 时
            括号内无交易所的候选一律不收录——DB 未就绪或加载失败时降级为不生成
            链接, 而非生成未经校验的链接。
        valid_stock_ts_codes: 有效完整股票身份集合 (``CODE.EXCHANGE``, 源自
            ``stock_basic``); 为空/None 时带交易所前缀的候选一律不收录。

    Returns:
        校验通过且去重后的代码列表 (可能为空)。
    """
    if not content:
        return []
    valid = valid_codes or frozenset()
    valid_ts = valid_stock_ts_codes or frozenset()
    codes: list[str] = []
    seen: set[str] = set()
    for m in _STOCK_CODE_RE.finditer(content):
        code = m.group("prefixed_code") or m.group("bracket_code")
        if not code:
            continue
        prefix = m.group("prefix") or m.group("bracket_prefix")
        if prefix is not None:
            # M27-08: 带交易所身份 → 必须命中完整股票身份集合, 不得回落裸 symbol 校验
            if f"{code}.{prefix.upper()}" not in valid_ts:
                continue
        elif code not in valid:
            continue
        if code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


# 时间/日期缺失时的 i18n 键（R21: 不以看似合法的时分伪装缺失）
NEWS_TIME_UNKNOWN_KEY = "news_time_unknown"
NEWS_DATE_TODAY_KEY = "news_date_today"


def _parse_publish_time(time_str: str) -> datetime.datetime | None:
    """解析 publish_time 字符串为 CST datetime；缺失/无法解析返回 None。

    兼容 DB 返回的 ``YYYY-MM-DD HH:MM:SS``（含 pandas.Timestamp 字符串化）
    与 ISO ``T`` 分隔形态。``market_news.publish_time`` 为 **UTC tz-naive** 列
    （入库前经 ``to_utc_for_db``，UIR-F04-005），故无时区字面值按 UTC 解释后
    转 CST，保证展示时刻与日期分组不早 8 小时；aware 输入按其自身时区换算。
    """
    if not time_str:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(time_str)
    except (ValueError, TypeError):
        return None
    return from_utc_to_cst(parsed)


def _format_news_time(time_str: str, today: datetime.date) -> str:
    """格式化新闻发布时间显示。

    今日 → ``HH:MM``；非今日 → ``MM-DD HH:MM``；
    缺失/无法解析 → i18n ``news_time_unknown``（R21: 不以合法时分伪装缺失）。
    """
    dt = _parse_publish_time(time_str)
    if dt is None:
        return I18n.get(NEWS_TIME_UNKNOWN_KEY)
    if dt.date() == today:
        return dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")


def _format_date_group_label(date_obj: datetime.date, today: datetime.date) -> str:
    """日期分隔条标签：今日 → i18n ``news_date_today``；同年 → ``MM-DD``；跨年 → ``YYYY-MM-DD``。

    跨年时补全年份，避免不同年份的 ``MM-DD`` 视觉歧义。
    """
    if date_obj == today:
        return I18n.get(NEWS_DATE_TODAY_KEY)
    if date_obj.year == today.year:
        return date_obj.strftime("%m-%d")
    return date_obj.strftime("%Y-%m-%d")


def _build_date_separator(date_obj: datetime.date, today: datetime.date) -> ft.Control:
    """构建日期分隔条（换日时出现）。"""
    return ft.Container(
        key=f"news-date-{date_obj.isoformat()}",
        content=ft.Row(
            [
                ft.Container(expand=True, height=1, bgcolor=AppColors.DIVIDER),
                ft.Text(
                    _format_date_group_label(date_obj, today),
                    color=AppColors.TEXT_HINT,
                    size=AppStyles.FONT_SIZE_CAPTION,
                ),
                ft.Container(expand=True, height=1, bgcolor=AppColors.DIVIDER),
            ],
            alignment=ft.MainAxisAlignment.CENTER,
        ),
        padding=ft.Padding.symmetric(vertical=2),
    )


def _news_row_key(row: NewsRow) -> str:
    """资讯行的稳定业务键（列表 diff 用）：优先入库 ``news_id``，缺失时用复合键。

    实时推送项尚未回读 DB 时 ``news_id`` 为 None，此时用 ``(publish_time, content)``
    复合键——与 HomeViewModel 无 id 行的幂等合并身份一致，避免位置下标导致顶部前插
    后所有已有项 key 变化而全量 patch。
    """
    if row.news_id is not None:
        return f"news_{row.news_id}"
    return f"news_fb_{row.publish_time}_{hash(row.content)}"


def _build_news_item(
    row: NewsRow,
    item_key: str,
    on_view_stock: Callable[[str], None] | None = None,
    today: datetime.date | None = None,
    valid_stock_codes: frozenset[str] | None = None,
    *,
    valid_stock_ts_codes: frozenset[str] | None = None,
    on_start_research: Callable[[NewsRow], None] | None = None,
) -> ft.Container:
    """Build a single news item container (pure function).

    Receives a NewsRow + stable ``item_key``, no state dependency.
    ``today`` 用于判定"今日/非今日"显示格式；缺省取 ``get_now().date()``
    （测试应显式注入固定日期，与生产取日期同源）。
    ``valid_stock_codes`` 为有效 6 位股票代码集合 (stock_basic)，用于校验括号内
    无交易所的「查看个股」链接候选 (UX-09 MINOR-03)。
    ``valid_stock_ts_codes`` 为完整股票身份集合 (``CODE.EXCHANGE``, stock_basic)，
    用于校验带交易所前缀的候选 (M27-08)；为空时带前缀候选不生成链接。
    """
    if today is None:
        today = get_now().date()

    raw_tag = row.tags
    translated_tag = _translate_tag(raw_tag)

    content = row.content

    sentiment = _sentiment_style(row.sentiment)
    if sentiment == "positive":
        bg_color = ft.Colors.with_opacity(0.1, AppColors.UP_RED)
    elif sentiment == "negative":
        bg_color = ft.Colors.with_opacity(0.1, AppColors.DOWN_GREEN)
    else:
        bg_color = AppColors.TRANSPARENT

    # 标签行: translated_tag + AI生成 badge (if applicable) + 时间 + 查看个股 link
    tag_row_controls: list[ft.Control] = []
    if translated_tag:
        tag_row_controls.append(
            ft.Text(
                translated_tag,
                color=AppColors.ACCENT,
                weight=ft.FontWeight.BOLD,
                size=AppStyles.FONT_SIZE_BODY_SM,
            )
        )
    if row.is_ai_tagged:
        tag_row_controls.append(
            ft.Container(
                content=ft.Text(
                    I18n.get("ai_generated_tag"),
                    size=AppStyles.FONT_SIZE_CAPTION,
                    color=AppColors.TEXT_ON_PRIMARY,
                ),
                bgcolor=AppColors.ACCENT,
                border_radius=4,
                padding=ft.Padding.symmetric(horizontal=4, vertical=1),
            )
        )
    tag_row_controls.append(ft.Container(expand=True))
    tag_row_controls.append(
        ft.Text(
            _format_news_time(row.publish_time, today),
            color=AppColors.TEXT_SECONDARY,
            size=AppStyles.FONT_SIZE_BODY_SM,
        )
    )
    if on_start_research is not None:
        # R2-I06: 所选资讯 → 准备研究草稿；无稳定 news_id 时不可发起（不伪造对象身份）
        tag_row_controls.append(
            ft.TextButton(
                content=I18n.get("agent_research_start"),
                icon=ft.Icons.SCIENCE_OUTLINED,
                on_click=safe_on_click(lambda _e, r=row: on_start_research(r)),
                disabled=row.news_id is None,
                tooltip=I18n.get("agent_research_start_hint"),
                height=28,
            )
        )

    # 查看个股 link (仅当内容含经校验的股票引用且提供回调时显示; 可含多只)
    stock_codes = _extract_stock_codes(
        content,
        valid_stock_codes,
        valid_stock_ts_codes=valid_stock_ts_codes,
    )
    content_controls: list[ft.Control] = [
        ft.Text(content, size=AppStyles.FONT_SIZE_LG, color=AppColors.TEXT_PRIMARY),
    ]
    if on_view_stock is not None:
        for stock_code in stock_codes:
            content_controls.append(
                ft.TextButton(
                    content=f"{I18n.get('news_view_stock')} ({stock_code})",
                    on_click=safe_on_click(lambda _e, c=stock_code: on_view_stock(c)),
                    style=ft.ButtonStyle(color=AppColors.PRIMARY),
                    height=28,
                )
            )

    return ft.Container(
        key=item_key,
        content=ft.Column(
            [
                ft.Row(tag_row_controls, alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                *content_controls,
            ],
        ),
        padding=10,
        bgcolor=bg_color,
        border=ft.Border.only(bottom=ft.BorderSide(1, AppColors.DIVIDER)),
    )


def _build_news_controls(
    news_rows: tuple[NewsRow, ...],
    today: datetime.date,
    on_view_stock: Callable[[str], None] | None = None,
    valid_stock_codes: frozenset[str] | None = None,
    *,
    valid_stock_ts_codes: frozenset[str] | None = None,
    on_start_research: Callable[[NewsRow], None] | None = None,
) -> list[ft.Control]:
    """构建新闻列表控件，换日时插入日期分隔条（纯函数，``today`` 注入便于测试）。

    按 ``news_rows`` 顺序遍历：某行日期与上一已渲染日期组不同时插入分隔条；
    同一日期多条目仅一条分隔条；日期缺失/无法解析的行不触发分组变化（R21）。
    ``valid_stock_codes`` / ``valid_stock_ts_codes`` 透传给 ``_build_news_item``
    以校验「查看个股」链接候选。
    """
    controls: list[ft.Control] = []
    current_date: datetime.date | None = None
    for row in news_rows:
        parsed = _parse_publish_time(row.publish_time)
        row_date = parsed.date() if parsed is not None else None
        if row_date is not None and row_date != current_date:
            controls.append(_build_date_separator(row_date, today))
            current_date = row_date
        controls.append(
            _build_news_item(
                row,
                _news_row_key(row),
                on_view_stock=on_view_stock,
                today=today,
                valid_stock_codes=valid_stock_codes,
                valid_stock_ts_codes=valid_stock_ts_codes,
                on_start_research=on_start_research,
            )
        )
    return controls


def _coverage_span_text(missing_before: str | None, oldest_covered: str | None, *, key: str) -> str | None:
    """格式化缺口区间文本；任一端未知返回 ``None``（R21：不臆造缺失边界）。"""
    if missing_before and oldest_covered:
        return I18n.get(key, missing_before=missing_before, oldest_covered=oldest_covered)
    return None


def _build_news_coverage_notice(coverage: NewsWindowCoverage | None) -> ft.Control | None:
    """构建快讯窗口覆盖提示（R21：未知/缺口必须可见，已确认完整覆盖不占位）。

    纯函数，仅依赖传入的覆盖状态与当前 locale：
    - ``truncated is None`` → 「未知」提示，禁止呈现为正常（R21）；
    - ``truncated is True`` → 截断缺口警告 + 已知区间；
    - ``unrecoverable_gaps`` 非空 → 永久缺失区间提示（与 truncated 独立，
      水位越过缺口后 truncated 会回到 False，但这些区间消息永远缺失）；
    - ``truncated is False`` 且无缺口 → 返回 ``None``（正常态不渲染）。
    ``coverage=None`` 表示调用方未提供覆盖信息，同样不渲染。
    """
    if coverage is None:
        return None
    lines: list[ft.Control] = []
    is_warning = False
    if coverage.truncated is None:
        lines.append(
            ft.Text(
                I18n.get("news_window_coverage_unknown"),
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_SECONDARY,
            )
        )
    elif coverage.truncated:
        is_warning = True
        lines.append(
            ft.Text(
                I18n.get("news_window_coverage_truncated"),
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.WARNING,
            )
        )
        span = _coverage_span_text(
            coverage.missing_before,
            coverage.oldest_covered,
            key="news_window_coverage_gap_span",
        )
        if span:
            lines.append(ft.Text(span, size=AppStyles.FONT_SIZE_CAPTION, color=AppColors.TEXT_SECONDARY))
    if coverage.unrecoverable_gaps:
        is_warning = True
        lines.append(
            ft.Text(
                I18n.get("news_window_coverage_unrecoverable", count=str(len(coverage.unrecoverable_gaps))),
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.WARNING,
            )
        )
        for gap in coverage.unrecoverable_gaps:
            span = _coverage_span_text(
                gap.missing_before,
                gap.oldest_covered,
                key="news_window_coverage_unrecoverable_span",
            )
            if span:
                lines.append(ft.Text(span, size=AppStyles.FONT_SIZE_CAPTION, color=AppColors.TEXT_SECONDARY))
    if not lines:
        return None
    accent = AppColors.WARNING if is_warning else AppColors.INFO
    icon = ft.Icons.WARNING_AMBER_ROUNDED if is_warning else ft.Icons.INFO_OUTLINE
    return ft.Container(
        content=ft.Row(
            [
                ft.Icon(icon, color=accent, size=AppStyles.FONT_SIZE_TITLE),
                ft.Column(lines, spacing=2, expand=True),
            ],
            spacing=8,
        ),
        bgcolor=ft.Colors.with_opacity(0.12, accent),
        border=ft.Border.all(1, ft.Colors.with_opacity(0.4, accent)),
        border_radius=8,
        padding=10,
    )


def _build_load_more_button(
    is_loading_more: bool,
    on_load_more_click: Callable[[], None] | None,
) -> ft.Container:
    """构建「加载更多」按钮容器（纯函数）。

    ``on_load_more_click`` 为**无参**业务回调（回调不得接收/依赖 Flet ControlEvent），
    直接接线为 ``on_click``：Flet 按 handler 参数个数分发（0 参不传事件），故无参回调
    不会被注入控件事件（M12-028）。

    ``is_loading_more=True`` 时按钮置灰禁用并切换为加载中文案, 为用户提供忙碌反馈
    (对齐 ScreenerView run_disabled 惯例); VM 侧 is_loading_more 早返守卫仍保留为兜底。
    """
    return ft.Container(
        content=ft.Button(
            content=ft.Text(
                I18n.get("news_loading_more") if is_loading_more else I18n.get("news_load_more"),
                color=AppColors.TEXT_ON_PRIMARY,
            ),
            style=ft.ButtonStyle(
                bgcolor={ft.ControlState.DEFAULT: AppColors.PRIMARY},
                shape=ft.RoundedRectangleBorder(radius=8),
            ),
            on_click=on_load_more_click,
            disabled=is_loading_more,
            height=40,
            width=AppStyles.CONTROL_WIDTH_SM,
        ),
        alignment=ft.Alignment.CENTER,
        padding=ft.Padding.only(top=10, bottom=10),
    )


@ft.component
def NewsFeed(
    news_rows: tuple[NewsRow, ...] = (),
    has_more: bool = False,
    on_load_more_click: Callable[[], None] | None = None,
    on_view_stock: Callable[[str], None] | None = None,
    valid_stock_codes: frozenset[str] | None = None,
    is_loading_more: bool = False,
    *,
    valid_stock_ts_codes: frozenset[str] | None = None,
    on_start_research: Callable[[NewsRow], None] | None = None,
    coverage: NewsWindowCoverage | None = None,
) -> ft.Container:
    """News feed component (declarative).

    CLAUDE.md §3.2 MVVM + §3.3 声明式 UI:
    - news_rows/has_more 由消费方通过 props 推送触发重渲染
      (替代旧批量替换/前插/后插命令式 API)
    - tag 更新由消费方推送新 news_rows props 触发重渲染
      (替代旧标签更新命令式 API)
    - i18n/theme 通过 ``ft.use_state(*.get_observable_state)`` 订阅自动重渲染
      (替代旧 locale/theme 刷新命令式 API)
    - L771 合规: news_rows: tuple[NewsRow, ...] 替代 DataFrame

    Args:
        news_rows: 新闻行数据 tuple (NewsRow frozen dataclass),
                   空时显示空状态
        has_more: 是否显示"加载更多"按钮
        on_load_more_click: "加载更多"按钮点击回调 — **无参**业务命令 (不接收
                   Flet ControlEvent, 由消费方直接绑定 VM command, M12-028)
        on_view_stock: "查看个股"点击回调, 接收股票代码 (Task 8.1)
        valid_stock_codes: 有效 6 位股票代码集合 (stock_basic, 经 ViewModel 获取),
                   用于校验括号内无交易所的「查看个股」链接候选 (UX-09 MINOR-03)
        is_loading_more: "加载更多"请求进行中 — 按钮置灰禁用并显示加载中文案,
                   为用户提供忙碌反馈 (对齐 ScreenerView run_disabled 惯例)
        valid_stock_ts_codes: 完整股票身份集合 (``CODE.EXCHANGE``, stock_basic),
                   用于校验带交易所前缀的「查看个股」链接候选 (M27-08); 由宿主
                   (HomeView 经 HomeState) 传入; 为空时不生成带前缀链接
                   (宁少链接不伪造)。未传入时仅括号内无交易所的引用仍按
                   ``valid_stock_codes`` 展示。
        coverage: 快讯窗口覆盖状态（D5-02/D07-01, R21 可信度元数据）。
                   ``truncated=None`` 呈现为「未知」，不得当作完整覆盖；
                   缺口（含不可恢复区间）必须可见。``None`` 表示未提供覆盖信息。
    """
    # Subscribe to i18n + theme changes (triggers auto-rerender)
    ft.use_state(get_observable_state)
    ft.use_state(AppColors.get_observable_state)
    # 资讯多选 → 多标的研究（去重/上限/逐标的对照，见 VM 文档）。
    multi_state, multi_vm = use_viewmodel(factory=lambda: MultiSubjectResearchViewModel())

    def _open_multi_research(_e: ft.ControlEvent | None = None) -> None:
        multi_vm.open_candidates(_build_multi_subject_candidates(news_rows))

    def _prepare_news_subject(key: str) -> bool:
        """把选中的资讯交给既有单对象入口；找不到准确对象时如实返回 False。"""

        if on_start_research is None:
            return False
        prefix = f"{OBJECT_KIND_NEWS}:"
        if not key.startswith(prefix):
            return False
        news_id = key[len(prefix) :]
        row = next((item for item in news_rows if str(item.news_id) == news_id), None)
        if row is None:
            return False
        on_start_research(row)
        return True

    style = AppStyles.card()
    # R21：覆盖提示必须与新闻列表共存——空列表时同样要告诉用户「缺失不等于无事件」。
    coverage_notice = _build_news_coverage_notice(coverage)

    # --- Empty state ---
    if not news_rows:
        empty_state = ft.Container(
            content=ft.Column(
                [
                    ft.Icon(
                        ft.Icons.ARTICLE_OUTLINED,
                        size=AppStyles.ICON_SIZE_XL,
                        color=AppColors.TEXT_SECONDARY,
                    ),
                    ft.Text(
                        I18n.get("home_news_empty"),
                        color=AppColors.TEXT_HINT,
                    ),
                ],
                alignment=ft.MainAxisAlignment.CENTER,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            alignment=ft.Alignment.CENTER,
            padding=ft.Padding.symmetric(vertical=32),
        )
        return ft.Container(
            content=ft.Column(
                controls=[coverage_notice, empty_state] if coverage_notice is not None else [empty_state],
                spacing=10,
                # 拉伸子项宽度：空状态卡原先直接作外层 Container 内容会铺满宽度，
                # 套一层 Column 后须显式拉伸，否则空状态缩到内容宽并靠左。
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            ),
            bgcolor=style.get("bgcolor"),
            border_radius=style.get("border_radius"),
            border=style.get("border"),
            padding=10,
        )

    # --- Build news items (含换日日期分隔条) ---
    today = get_now().date()
    controls: list[ft.Control] = _build_news_controls(
        news_rows,
        today,
        on_view_stock=on_view_stock,
        valid_stock_codes=valid_stock_codes,
        valid_stock_ts_codes=valid_stock_ts_codes,
        on_start_research=on_start_research,
    )
    # 资讯多选入口 + 对照面板（只在已接线研究入口时出现）。
    if on_start_research is not None:
        controls[0:0] = _build_news_multi_research_controls(
            multi_state,
            on_open=_open_multi_research,
            on_toggle=multi_vm.toggle,
            on_select_all=multi_vm.select_all,
            on_clear=multi_vm.clear,
            on_submit=lambda: multi_vm.submit(_prepare_news_subject),
            on_close=multi_vm.close,
        )

    # 覆盖提示置顶：缺口/未知必须先于条目被看到（R21）。
    if coverage_notice is not None:
        controls.insert(0, coverage_notice)

    # --- Load more button (is_loading_more 时置灰 + 加载中文案, 提供忙碌反馈) ---
    if has_more:
        controls.append(_build_load_more_button(is_loading_more, on_load_more_click))

    # --- News list ---
    return ft.Container(
        content=ft.Column(
            controls=controls,
            spacing=10,
        ),
        bgcolor=style.get("bgcolor"),
        border_radius=style.get("border_radius"),
        border=style.get("border"),
        padding=10,
    )
