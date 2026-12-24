"""首页快讯与个股的确定性直接关联 + 去重纯逻辑（B4）。

本模块位于 ``data/`` 层，只依赖标准库与 ``utils.time_utils``（横切时区常量），
不导入 services/strategies/ui（R1 分层）。
首期只做**高精度直接关联**：股票代码 / 公司全称 / 唯一简称；行业、产品、人物、
地域、供应链、宏观等推理型关联一律不命中（保持只报确定、不报推测）。

去重规则（§8.4）：URL 相同 / 标准化标题相同且发布时间接近（同源 10 分钟内，
公告同日算接近，同日按 **Asia/Shanghai 自然日** 判定）/ content_hash 相同 → 视为重复；
跨 source_kind 不互去重。
"""

import datetime
import re
from collections.abc import Mapping

from utils.time_utils import CST_TZ

# 完整股票代码 token：`SH600519` / `600519.SH` / `sh600519` 等；前后不得紧邻字母数字
_FULL_CODE_RE = re.compile(r"(?<![0-9A-Za-z])(?:[A-Za-z]{2}\d{6}|\d{6}\.[A-Za-z]{1,3})(?![0-9A-Za-z])")
# 裸 6 位数字 token：前后不得紧邻字母数字（排除被其他数字/字母拼入的部分）
_BARE_CODE_RE = re.compile(r"(?<![0-9A-Za-z])\d{6}(?![0-9A-Za-z])")
_HANZI_RE = re.compile(r"[\u4e00-\u9fff]")

# 同源标题去重时间窗（秒）：news 10 分钟内；announcement（同日算接近）单独处理
_NEWS_NEAR_WINDOW_SECONDS = 600
# 公司全称最短汉字数（>= 此值视为全称直接匹配）
_FULL_NAME_MIN_CN = 4
# 简称最短汉字数（>= 此值且候选池唯一时才直接匹配）
_SHORT_NAME_MIN_CN = 3

# 去重触发原因（dropped 项使用）
_REASON_URL_SAME = "url_same"
_REASON_HASH_SAME = "content_hash_same"
_REASON_TITLE_TIME = "title_time_similar"


def _cn_len(name: str) -> int:
    """汉字数统计（用于区分全称/简称长度）。"""
    return len(_HANZI_RE.findall(name or ""))


def _is_excluded_number(six: str) -> bool:
    """裸 6 位代码的排除段：年份/日期段（19xx/20xx）、纯重复数字、连续递增/递减。"""
    if six.startswith(("19", "20")):
        return True  # 年份/日期段，如 202403
    if len(set(six)) == 1:
        return True  # 连续重复，如 888888
    digits = [int(ch) for ch in six]
    return all(digits[i + 1] == digits[i] + 1 for i in range(5)) or all(
        digits[i + 1] == digits[i] - 1 for i in range(5)
    )


def _full_code_tokens(text: str) -> list[str]:
    """从文本提取完整股票代码 token（大小写统一）。"""
    return [t.upper() for t in _FULL_CODE_RE.findall(text or "")]


def _full_code_spans(text: str) -> list[tuple[int, int]]:
    """完整股票代码 token 在文本中占用的字符跨度 ``[start, end)``（按出现位置排序）。"""
    return [(m.start(), m.end()) for m in _FULL_CODE_RE.finditer(text or "")]


# A 股交易所后缀（沪/深/北）；缺后缀或未知后缀的候选不猜测交易所
_EXCHANGES = frozenset({"SH", "SZ", "BJ"})


def _ts_code_exchange(code: str) -> str | None:
    """从标准 ts_code 取交易所后缀（大写）；缺后缀或非 A 股交易所返回 None。"""
    _, sep, exchange = code.partition(".")
    if not sep:
        return None
    exchange = exchange.upper()
    return exchange if exchange in _EXCHANGES else None


# 裸 6 位数字的计量语境（UIR-F04-006 明文契约）：该数字是金额/数量而非股票代码。
# 「股」后接 票/价/权/东/份/息/本/改/市/民 属股票指代（如「600519股票」「600519股份减持」），
# 不算数量单位；单字「万/亿」后接汉字属构词而非单位（「600519，万科A」的「万科」、
# 「亿航」等），故要求非汉字后继，避免把股票简称/公司名吞成单位（D07-06）；
# 刻意不收「只/头/台/套/辆/个」等与常见字词连读的单字单位（如「600519只在主板上市」）。
_CN_AMOUNT_UNITS = (
    "亿元|千万元|百万元|万元|千元|元|"
    r"亿(?![\u4e00-\u9fff])|万(?![\u4e00-\u9fff])|"
    "亿股|万股|千股|万手|万吨|手|股(?![票价权东份息本改市民])|份|张|吨|公斤|千克|克|"
    "米|公里|平方米|平米|立方米|千瓦时|兆瓦|桶|箱|瓶|袋|件|笔|户|"
    "块钱|美元|港元|港币|欧元|日元|人民币"
)
_EN_AMOUNT_UNITS = r"yuan|rmb|cny|usd|hkd|eur|jpy|dollars?|shares?|lots?|tons?|kg|million|billion|thousand"
# 数字之后：可选小数尾数 + 可选空白/逗号/右引号 + 单位。
# 右括号与成对括注的收尾符（`)）】」』`）**不入**分隔符集：`(600519)亿元回购` 中右括号表示
# 「代码引用」已收束，其后的单位不属于该数字；否则「(600519)亿元回购」「(600519)股份减持」
# 「600519，万科A」中的代码会被误判为金额（D07-06）。
_AMOUNT_TAIL_RE = re.compile(
    rf"(?:\s*[.．]\d+)?[\s,，”’\"']*(?:{_CN_AMOUNT_UNITS}|(?:{_EN_AMOUNT_UNITS})\b)",
    re.IGNORECASE,
)
# 数字之前紧邻的货币符号/币种（如 ``$600519`` / ``人民币600519``）
_AMOUNT_PREFIX_RE = re.compile(
    r"(?:US\$|HK\$|RMB|CNY|USD|HKD|EUR|JPY|[¥￥$]|人民币|美元|港元|港币)\s*$",
    re.IGNORECASE,
)
# 数字后直接接小数位：是数值（如 ``600519.00``），不是股票代码
_DECIMAL_TAIL_RE = re.compile(r"[.．]\d+")


def _is_measurement_context(text: str, start: int, token: str) -> bool:
    """裸数字是否处于金额/数量计量语境（前后紧邻判定，单位清单见 ``_bare_code_tokens``）。"""
    end = start + len(token)
    if _AMOUNT_PREFIX_RE.search(text, 0, start):
        return True
    if _DECIMAL_TAIL_RE.match(text, end):
        return True
    return _AMOUNT_TAIL_RE.match(text, end) is not None


def _bare_code_tokens(text: str) -> set[str]:
    """从文本提取可作为股票代码证据的裸 6 位数字 token（逐 token 按位置判定）。

    拒绝紧邻的金额/数量计量语境（裸数字是数值，不是股票引用）：
      - 金额单位：元、千元、万元、百万元、千万元、亿元、亿、万、块钱、美元、港元、港币、
        欧元、日元、人民币、RMB、CNY、USD、HKD、EUR、JPY、yuan、dollar(s)、
        thousand、million、billion；
      - 数量单位：股、万股、亿股、千股、手、万手、份、张、吨、万吨、公斤、千克、克、
        米、公里、平方米、平米、立方米、千瓦时、兆瓦、桶、箱、瓶、袋、件、笔、户、
        share(s)、lot(s)、ton(s)、kg；
      - 前缀货币符号/币种：``$`` / ``¥`` / ``￥`` / ``US$`` / ``HK$`` / 人民币 / 美元 / 港元；
      - 数字与单位之间允许空白、逗号与右引号，并允许小数尾数（如 ``600519.00 元``）；
        右括号/书名号/角标不收（``(600519)亿元回购`` 中 600519 是被成对括号包裹的代码引用，
        其后的「亿元」属于外层结构，不再视为该数字的单位）；
      - 「股」后接 票/价/权/东/份/息/本/改/市/民 属股票指代（``600519股份减持`` 是代码引用），
        单字「万/亿」后接汉字属构词（``600519，万科A`` 中的「万」不是金额单位）；
      - 数字后直接接小数位（如 ``600519.00``）视为数值，即使后面没有单位；
      - 已被完整代码 token 占用的文本跨度（如 ``000001.SH`` 中的 ``000001``）不降格为裸码，
        避免把异交易所的完整代码误关联到同 6 位其他交易所候选（RS-F01）。

    逐 token 判定：同一文本出现多处同值数字时，只要有一处不在计量语境即保留；
    ``600519股票`` / ``600519股权`` 等股票指代保持兼容；本函数不删除既有合法裸代码支持。
    """
    src = text or ""
    full_spans = _full_code_spans(src)
    tokens: set[str] = set()
    for match in _BARE_CODE_RE.finditer(src):
        token = match.group()
        if any(match.start() < span_end and span_start < match.end() for span_start, span_end in full_spans):
            continue  # 该 span 属于完整代码 token，不再作为裸码证据
        if not _is_measurement_context(src, match.start(), token):
            tokens.add(token)
    return tokens


# 简称命中后的「延伸构词 / 媒体署名」排除表（D07-06）：紧跟这些词说明该 span 属于更长的
# 专名——另一法人主体（中国石油**化工** ≠ 中国石油、中国石油**集团** 是母公司）、
# 行业概念（中国银行**业**协会 ≠ 中国银行，但「业绩/业务」仍属本主体，用负向前瞻放行）
# 或媒体署名（东方财富**证券研究所** 署名的研报，报道对象另有其人）。命中即放弃该处
# 名称证据（按「宁漏勿错」，代码证据不受影响）。新增条目须附具体误命中样例。
_SHORT_NAME_EXTENSION_RE = re.compile(
    r"化工|石化|集团|控股|股份|业(?![绩务])|证券研究所|研究所|研究院|期货|保险|信托"
    r"|网|日报|晚报|周刊|财经|传媒|概念|板块|指数"
)

# 高歧义通用词/媒体简称（stock_basic.name 字面通用到无法区分所指）：强制仅代码匹配。
# 「机器人」（300024.SZ）是普通名词，「太平洋」（601099.SH）是地理/海域通名，
# 二者在任意语句中都可能指代非上市公司实体，名称证据一律不采信。
_SHORT_NAME_CODE_ONLY = frozenset({"机器人", "太平洋"})


def _has_clean_occurrence(text: str, name: str) -> bool:
    """简称是否在文本中存在「未紧跟延伸构词/媒体署名」的出现位置（逐出现位置判定）。

    与 :func:`_bare_code_tokens` 同型：同一简称多处出现时，只要有一处不被延伸构词覆盖即算
    名称证据（如「中国石油化工集团…中国石油发布公告」）。
    """
    start = text.find(name)
    while start != -1:
        if _SHORT_NAME_EXTENSION_RE.match(text, start + len(name)) is None:
            return True
        start = text.find(name, start + 1)
    return False


def _unique_ts_suffixes(candidates: list[dict]) -> dict[str, str]:
    """suffix6（纯 6 位）→ ts_code 映射，**仅保留候选池内唯一的 suffix**。

    A 股同一 6 位号段可在不同交易所对应不同证券（``000001.SZ`` 平安银行 与
    ``000001.SH`` 上证指数），裸码 ``000001`` 无法判定归属；冲突 suffix 不进映射，
    裸码因此不作为任何候选的证据（宁漏勿错）。同一 ts_code 重复出现不算冲突。
    """
    mapping: dict[str, str] = {}
    conflicting: set[str] = set()
    for c in candidates:
        code = (c.get("ts_code") or "").strip()
        suffix = code.split(".")[0]
        if not suffix:
            continue
        existing = mapping.get(suffix)
        if existing is None:
            mapping[suffix] = code
        elif existing.upper() != code.upper():
            conflicting.add(suffix)
    return {suffix: code for suffix, code in mapping.items() if suffix not in conflicting}


def match_news_to_stock(
    news_text: str | None,
    candidates: list[dict],
    *,
    name_freq: Mapping[str, int] | None = None,
) -> list[str]:
    """判定一条 market_news 文本是否直接关联到候选股，返回关联的 ts_code 列表。

    Args:
        news_text: 新闻标题/正文拼接文本。
        candidates: list[dict]，每项含 ``ts_code`` 与 ``name``（**股票简称**，可为空；
            ``stock_basic.name`` 口径），可选 ``full_name``（公司法定全称，当前 DB 无此列，
            缺省即不参与全称匹配）。
        name_freq: 权威全市场简称频次索引（``stock_basic`` 按 ``name`` 分组的计数映射）。
            提供时按全市场判定简称是否重名，避免"候选池只有单只股票"时把重名简称误判唯一；
            简称不在索引内视为无法确认唯一性，退化为仅代码匹配（保守，宁漏勿错）。
            ``None`` 时退化为仅按候选池内部频次判定（兼容既有调用方）。

    高精度规则（命中之一即关联）：
      1. 完整股票代码：``SH600519`` / ``600519.SH`` 等（大小写不敏感）；前缀形式
         须与候选 ts_code 的交易所一致，缺后缀/未知交易所的候选不猜测交易所；
      2. 裸 6 位：满足 ``(?<![0-9A-Za-z])\\d{6}(?![0-9A-Za-z])`` 且非日期段/连续数字，
         且落在候选股 ts_code 池；紧邻金额/数量单位的数值不是代码证据，被完整代码
         token 占用的跨度（如 ``000001.SH``）也不得降格为裸码（单位清单与位置判定契约
         见 :func:`_bare_code_tokens` 文档串）；
      3. 公司**全称**（``full_name`` 字段，>= 4 汉字）直接出现在文本——全称具有强区分度，
         允许无词边界子串匹配；
      4. **简称**（``name`` 字段，>= 3 汉字）必须在权威索引中唯一才匹配，且该简称在文本中的
         出现位置不得被「延伸构词/媒体署名」覆盖（如「中国石油化工」「中国银行业协会」
         「东方财富证券研究所」，见 :data:`_SHORT_NAME_EXTENSION_RE`）；列入
         :data:`_SHORT_NAME_CODE_ONLY` 的高歧义通用词（如「机器人」「太平洋」）只能靠代码
         关联。简称不再因长度 >= 4 而被当作全称做无边界子串匹配（D5-05：4 字简称如
         「中国石油」曾误命中「中国石油化工」类跨主体文本）；重名简称只能靠显式股票代码关联。
    """
    text = (news_text or "").strip()
    if not text:
        return []
    upper_text = text.upper()
    full_tokens = _full_code_tokens(upper_text)
    bare_tokens = _bare_code_tokens(text)
    suffix_to_code = _unique_ts_suffixes(candidates)

    # 候选池内部名称频次（name_freq 缺省时的兜底口径）
    local_name_count: dict[str, int] = {}
    for c in candidates:
        name = (c.get("name") or "").strip()
        if name:
            local_name_count[name] = local_name_count.get(name, 0) + 1

    def _name_is_unique(name: str) -> bool:
        if name_freq is not None:
            return int(name_freq.get(name, 0)) == 1
        return local_name_count.get(name, 0) == 1

    matched: list[str] = []
    matched_codes: set[str] = set()
    for c in candidates:
        code = (c.get("ts_code") or "").strip()
        if not code:
            continue
        suffix = code.split(".")[0]
        exchange = _ts_code_exchange(code)
        prefix_code = f"{exchange}{suffix}" if exchange else None
        matched_by: str | None = None

        # 1) 完整股票代码：规范后缀形式，或与候选同交易所的前缀形式（大小写已归一）
        if code.upper() in full_tokens or (prefix_code is not None and prefix_code in full_tokens):
            matched_by = "full_code"
        # 2) 裸 6 位（命中候选池 + 排除段）
        elif suffix in bare_tokens and suffix in suffix_to_code and not _is_excluded_number(suffix):
            matched_by = "bare_code"
        else:
            # 3) 公司全称：仅显式 full_name 字段，允许子串匹配
            full_name = (c.get("full_name") or "").strip()
            if full_name and _cn_len(full_name) >= _FULL_NAME_MIN_CN and full_name in text:
                matched_by = "full_name"
            # 4) 简称：必须全市场唯一且出现位置未被延伸构词/媒体署名覆盖
            else:
                name = (c.get("name") or "").strip()
                if (
                    name
                    and _cn_len(name) >= _SHORT_NAME_MIN_CN
                    and name not in _SHORT_NAME_CODE_ONLY
                    and _name_is_unique(name)
                    and _has_clean_occurrence(text, name)
                ):
                    matched_by = "unique_short_name"

        if matched_by and code not in matched_codes:
            matched_codes.add(code)
            matched.append(code)
    return matched


def _normalize_title(title: str | None) -> str:
    """标准化标题：去首尾空白、压缩内部空白、统一小写。"""
    return " ".join((title or "").split()).lower()


def _comparable_time(value: object) -> datetime.datetime | None:
    """归一为可比较的发布时间；``None`` / 非 datetime / NaT 返回 ``None``（视为未知，不配对）。"""
    if not isinstance(value, datetime.datetime):
        return None
    if value != value:  # NaT 是 datetime 子类但自比较不等
        return None
    return value


def _as_utc(value: datetime.datetime) -> datetime.datetime:
    """归一为 tz-aware UTC。

    naive 输入按项目存储约定视为 **UTC 墙钟**（各新闻源解析后经 ``to_utc_for_db`` 落库，
    见 docs/patterns/data-sync.md「时间口径」）；aware 输入按其时区换算。
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.UTC)
    return value.astimezone(datetime.UTC)


def _time_near(a: dict, b: dict) -> bool:
    """发布时间接近：announcement 按 Asia/Shanghai 自然日（同日算接近）；news 10 分钟内。

    ``publish_time`` 在数据层统一为 UTC tz-naive（``cninfo.parse_publish_time`` 等），
    直接比较 UTC 日期会把夜间公告（如 23:30 UTC = 次日 07:30 CST）错算到前一日，
    故公告「同日」须先折算 Asia/Shanghai 后再比日期；news 的秒级阈值比较亦先归一到
    tz-aware UTC，避免 aware/naive 混合相减报错。
    """
    pa = _comparable_time(a.get("publish_time"))
    pb = _comparable_time(b.get("publish_time"))
    if pa is None or pb is None:
        return False
    if a.get("source_kind") == "announcement" or b.get("source_kind") == "announcement":
        return _as_utc(pa).astimezone(CST_TZ).date() == _as_utc(pb).astimezone(CST_TZ).date()
    return abs((_as_utc(pa) - _as_utc(pb)).total_seconds()) <= _NEWS_NEAR_WINDOW_SECONDS


def _duplicate_reason(a: dict, b: dict) -> str | None:
    """判定 a、b 是否重复并给出原因；None 表示不重复。仅同 source_kind 比较。"""
    a_url = a.get("url")
    b_url = b.get("url")
    if a_url and b_url and a_url == b_url:
        return _REASON_URL_SAME
    a_hash = a.get("content_hash")
    b_hash = b.get("content_hash")
    if a_hash and b_hash and a_hash == b_hash:
        return _REASON_HASH_SAME
    if _normalize_title(a.get("title")) and _normalize_title(a.get("title")) == _normalize_title(b.get("title")):
        if _time_near(a, b):
            return _REASON_TITLE_TIME
    return None


def dedupe_documents(docs: list[dict]) -> tuple[list[dict], list[dict]]:
    """确定性去重（§8.4）。返回 ``(kept, dropped)``。

    - 仅在相同 ``source_kind`` 之间去重；跨 source_kind 不互去重。
    - 保留先出现的文档；重复文档附加 ``dedup_reason`` 原因后放入 dropped。
    """
    kept: list[dict] = []
    dropped: list[dict] = []
    for doc in docs:
        reason: str | None = None
        for kept_doc in kept:
            if kept_doc.get("source_kind") != doc.get("source_kind"):
                continue
            reason = _duplicate_reason(kept_doc, doc)
            if reason:
                break
        if reason:
            dropped.append({**doc, "dedup_reason": reason})
        else:
            kept.append(doc)
    return kept, dropped
