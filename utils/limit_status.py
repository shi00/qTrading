"""A 股涨跌停幅度与涨跌停状态判定（业务语义唯一正本）。

本模块为横切叶子模块（``utils/``）：可被任意层引用，但自身不导入任何业务层。
集中承载两项业务语义，避免各处重复实现导致判定口径漂移：

- ``get_limit_pct``：按板块/风险警示制度推导涨跌停幅度（仅在交易所公布的逐日
  涨跌停价 ``stk_limit`` 不可用时作为降级近似）。
- ``classify_limit_status``：以交易所公布的涨跌停价判定「涨停 / 跌停」，是**优先**
  于幅度近似的事实判定入口（避免用百分比容差误标未封板股票）。
- ``is_at_limit_up`` / ``is_at_limit_down``：**单边**涨跌停判定（005-D05-04），供撮合层
  只持有单侧限价（或对侧缺失/占位）时使用——不因对侧未知而放弃本侧判定，未知一律
  返回 ``None``（R21：不猜）。

现行制度依据（截至 2026-09，以交易所现行规则为准）：

- 主板（``.SH`` / ``.SZ``，含原中小板）：一般股 ±10%；风险警示股（ST/*ST）±5%。
- 创业板（``300`` / ``301``）与科创板（``688`` / ``689``）：注册制下 ±20%；
  板块内的风险警示股涨跌幅与板块一致（同为 ±20%），**不**适用主板 5% 规则。
- 北交所（``.BJ``，含 ``8`` / ``4`` / ``920`` 开头）：±30%，ST 同为 ±30%。

**创业板制度有时点**（R24）：注册制自 2020-08-24（首批注册制创业板股票上市日）起施行，
此前创业板一般股 ±10%、风险警示股 ±5%；故 ``get_limit_pct`` 接受可选 ``trade_date``，
历史区间判定必须逐日传入（见下方 ``_CHINEXT_REGISTRATION_START``）。科创板自 2019-07-22
开板即 ±20%，无注册制前区间，不随交易日变化。

**无法判定时返回 ``None``**（R21：不猜），由调用方显式降级或标注缺失。
"""

from __future__ import annotations

import datetime
import math

from utils.time_utils import parse_date

# 价格判定容差（元）：按 A 股最小计价单位「分」计价（0.005 元 ≈ 半分）。
# 不得改为百分点口径（如原实现的 0.5 个百分点）——那会把「涨幅接近但未封板」
# 的股票误标为涨停，是本次修复的核心缺陷。
PRICE_TOLERANCE = 0.005


_SH_MAIN_PREFIXES = ("600", "601", "603", "605")
_SH_STAR_PREFIXES = ("688", "689")
_SZ_MAIN_PREFIXES = ("000", "001", "002", "003")
_SZ_CHINEXT_PREFIXES = ("300", "301")
_VALID_SUFFIXES = frozenset({"SH", "SZ", "BJ"})

# 创业板注册制生效时点：2020-08-24 为首批注册制创业板股票上市日，当日及以后创业板涨跌幅
# 由 ±10%（风险警示 ±5%）改为 ±20%（ST 与板块一致）。判定用 ``>=``，即当日即按新制。
_CHINEXT_REGISTRATION_START = datetime.date(2020, 8, 24)


def _as_trade_date(value) -> datetime.date | None:
    """将 ``trade_date`` 归一为 ``datetime.date``，无法解析时返回 ``None``。

    支持 ``datetime.date`` / ``datetime.datetime``（含 ``pd.Timestamp``）与 ``YYYYMMDD`` /
    ``YYYY-MM-DD`` 等字符串（解析复用 ``utils.time_utils.parse_date``）。解析失败或为空值
    （``None`` / ``pd.NaT``）时返回 ``None``，由调用方按「制度无法确定」处理，而不是按现行
    制度猜历史日期（R21）。
    """
    if value is None:
        return None
    if isinstance(value, datetime.datetime):  # 含 pd.Timestamp
        day = value.date()
    elif isinstance(value, datetime.date):
        day = value
    else:
        try:
            day = parse_date(value).date()
        except (TypeError, ValueError):
            return None
    # pd.NaT 满足 datetime.date 的 isinstance 但其 year 为 NaN（float），比较会抛 TypeError
    if not isinstance(day.year, int):
        return None
    return day


def get_limit_pct(ts_code: str, name: str = "", trade_date: datetime.date | str | None = None) -> float | None:
    """返回降级路径用的涨跌停幅度（百分比），无法判定时返回 ``None``。

    判定顺序（**板块分支优先于 ST 分支**，这是与原实现的关键差异）：

    1. 先校验代码形态：``<6 位数字>.<SH|SZ|BJ>``，否则 ``None``；
    2. 代码前缀必须与交易所后缀交叉匹配（R21：非法组合不猜）：
       - ``.SH``：``600/601/603/605`` 主板；``688/689`` 科创板；其余 ``None``；
       - ``.SZ``：``000/001/002/003`` 主板；``300/301`` 创业板；其余 ``None``；
       - ``.BJ``：``8`` / ``4`` 开头或 ``920`` 前缀；其余 ``None``；
    3. 科创板（注册制）→ ``20.0``（开板即注册制，不随交易日变化）；
    4. 创业板 → ``trade_date`` 缺失时按现行制度 ``20.0``（向后兼容）；给出 ``trade_date``
       时：``>= 2020-08-24`` → ``20.0``，早于该日按旧制（风险警示 ``5.0``，否则 ``10.0``），
       交易日无法解析 → ``None``（R21：不按现行制度猜历史日）；
    5. 北交所 → ``30.0``（ST 与板块一致）；
    6. 主板（含原中小板）→ 风险警示股 ``5.0``，否则 ``10.0``。

    Args:
        ts_code: 带交易所后缀的股票代码，如 ``600000.SH`` / ``300001.SZ`` / ``830001.BJ``。
        name: 股票名称（用于风险警示 ST/*ST 判定），可为空。
        trade_date: 被判定交易日（``datetime.date`` / ``YYYYMMDD`` / ``YYYY-MM-DD`` 字符串）。
            仅创业板制度随时点变化；**历史区间判定必须逐日传入**（R24：否则历史日按现行
            制度判幅即前视）。``None`` 表示不区分时点，保持既有调用方语义不变。

    Returns:
        涨跌停幅度（如 ``20.0`` 表示 ±20%），无法判定时为 ``None``。
    """
    code = (ts_code or "").strip().upper()
    if "." not in code:
        return None
    digits, suffix = code.split(".", 1)
    if len(digits) != 6 or not digits.isdigit() or suffix not in _VALID_SUFFIXES:
        return None

    is_risk_warning = "ST" in (name or "").upper()

    # 1. 北交所：8/4 开头或 920 前缀（ST 同为 30%）
    if suffix == "BJ":
        if digits.startswith(("8", "4")) or digits.startswith("920"):
            return 30.0
        return None
    # 2. 科创板（注册制，ST 同为 20%；开板即注册制，无按日判定分支）
    if suffix == "SH":
        if digits.startswith(_SH_STAR_PREFIXES):
            return 20.0
        if digits.startswith(_SH_MAIN_PREFIXES):
            return 5.0 if is_risk_warning else 10.0
        return None
    # 3. 创业板：2020-08-24 注册制起 ±20%（ST 同为 20%），此前旧制一般股 ±10%、风险警示 ±5%
    if digits.startswith(_SZ_CHINEXT_PREFIXES):
        if trade_date is None:
            return 20.0
        day = _as_trade_date(trade_date)
        if day is None:
            return None
        if day < _CHINEXT_REGISTRATION_START:
            return 5.0 if is_risk_warning else 10.0
        return 20.0
    # 4. 其余深市前缀 → 主板（含原中小板）
    if digits.startswith(_SZ_MAIN_PREFIXES):
        return 5.0 if is_risk_warning else 10.0
    return None


def classify_limit_status(close, up_limit, down_limit) -> str | None:
    """以交易所公布的涨跌停价判定涨跌停状态。

    Args:
        close: 当日收盘价。
        up_limit: 交易所公布的当日涨停价。
        down_limit: 交易所公布的当日跌停价。

    Returns:
        ``"up"``（涨停）、``"down"``（跌停），未触及涨跌停或无法判定时为 ``None``。

    容差说明：按最小计价单位「分」计价（``0.005`` 元），用于吸收浮点误差与价格
    四舍五入。**不得放宽为百分点口径**（原实现 ``day_limit - 0.5`` 会把主板涨
    9.6% 未封板的股票误标为涨停）。

    ``close <= 0`` 或 ``up_limit/down_limit <= 0``（停牌占位价 ``0``、异常负价 / 占位涨跌停价
    等）一律返回 ``None``：``close <= 0`` 会满足 ``close <= down_limit + 容差`` 被误判为跌停；
    ``up_limit/down_limit <= 0`` 会让任意正 ``close`` 满足 ``close >= up_limit - 容差`` 被误判
    为涨停。两者同属「无有效价格」而非「涨跌停」。
    """
    if close is None or up_limit is None or down_limit is None:
        return None
    try:
        c = float(close)
        u = float(up_limit)
        d = float(down_limit)
    except (TypeError, ValueError):
        return None
    if any(math.isnan(x) or math.isinf(x) for x in (c, u, d)):
        return None
    # 无效价守卫：收盘价与涨跌停价均须 > 0（停牌占位价 0 / 异常负价，含 up_limit=down_limit=0）
    if c <= 0 or u <= 0 or d <= 0:
        return None
    if c >= u - PRICE_TOLERANCE:
        return "up"
    if c <= d + PRICE_TOLERANCE:
        return "down"
    return None


def _coerce_price(value) -> float | None:
    """将价格入参归一为有限浮点；``None`` / ``bool`` / 非数值 / ``NaN`` / ``±inf`` 返回 ``None``。

    ``bool`` 虽可被 ``float()`` 接受（``True`` → ``1.0``），但价格字段出现布尔值只可能是
    脏数据，按「未知」处理（R21），不得当作 1 元价格参与涨跌停比较。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(price) or math.isinf(price):
        return None
    return price


def is_at_limit_up(price, up_limit) -> bool | None:
    """**单边**判定是否封涨停（005-D05-04）。

    与 :func:`classify_limit_status` 的区别：只要求本侧（``up_limit``）有效，不因跌停价
    缺失/占位而放弃涨停判定——撮合层只持有单侧限价的场景（DTO 缺列、单边 NULL）必须
    仍能拦截封板。

    Args:
        price: 待判定价格（撮合层为名义执行价 ``raw_open``）。
        up_limit: 交易所公布的当日涨停价。

    Returns:
        ``True`` 已封涨停、``False`` 明确未封涨停、``None`` 无法判定（未知）。

    ``price``/``up_limit`` 任一为 ``None``、非数值、``NaN``/``±inf`` 或 ``<= 0``（停牌占位价
    ``0``、负价 / 占位涨停价）时返回 ``None``：占位涨停价 ``0`` 会让任意正价满足
    ``price >= up_limit - 容差`` 被误判为涨停，属「无有效价格」而非「涨停」。
    """
    p = _coerce_price(price)
    u = _coerce_price(up_limit)
    if p is None or u is None or p <= 0 or u <= 0:
        return None
    return p >= u - PRICE_TOLERANCE


def is_at_limit_down(price, down_limit) -> bool | None:
    """**单边**判定是否封跌停（005-D05-04），语义与 :func:`is_at_limit_up` 对称。

    Returns:
        ``True`` 已封跌停、``False`` 明确未封跌停、``None`` 无法判定（未知）。

    占位跌停价 ``0``（或负值）会让任意正价满足 ``price <= down_limit + 容差`` 被误判为
    跌停，故与收盘价 ``<= 0`` 一样按未知处理。
    """
    p = _coerce_price(price)
    d = _coerce_price(down_limit)
    if p is None or d is None or p <= 0 or d <= 0:
        return None
    return p <= d + PRICE_TOLERANCE
