"""
Centralized constants for data processing module.
"""

# Market Configuration
MARKET_CLOSE_HOUR = 16

# Health Check Thresholds
HEALTH_THRESHOLD_FINANCIAL_COVERAGE = 0.90  # Minimum acceptable (Yellow/Green boundary)
HEALTH_THRESHOLD_FINANCIAL_EXCELLENT = 0.98  # Excellent quality (Green)
HEALTH_THRESHOLD_MARKET_LAG_DAYS = 3
HEALTH_CHECK_DEFAULT_TIMEOUT = 30  # Seconds


# Depth & Breadth Health Check Constants
# Full-score baseline: dynamic based on configured history years
def get_health_depth_full_trade_days() -> int:
    """动态获取满分生命周期的交易日天数基线 (250天/年)"""
    from utils.config_handler import ConfigHandler

    return ConfigHandler.get_init_history_years() * 250


# Breadth: expected_rows already excludes IPO gaps; residual gap is suspension (~0.3%) + API blind spots (~1-3%)
HEALTH_THRESHOLD_BREADTH = 0.90
# UI color warning threshold for depth display (below this, show orange)
HEALTH_DEPTH_WARNING_RATIO = 0.30

# Quality Tier Assignment Thresholds (used by _assign_basic_tier fast-path)
TIER_QUOTE_FRESHNESS_DAYS = 5  # Max lag days for daily_quotes to qualify as SILVER
TIER_FINANCIAL_FRESHNESS_DAYS = 100  # Max lag days for financial_reports to qualify as GOLD
TIER_FUNDAMENTAL_LOW_THRESHOLD = (
    0.3  # Below this, fundamental fields insufficient for fundamental strategies (SILVER cap)
)
TIER_FUNDAMENTAL_HIGH_THRESHOLD = 0.7  # Above this, fundamental fields sufficient for GOLD qualification
TIER_FIN_FRESH_RATIO_GOLD = 0.9  # Financial fresh ratio for GOLD (without fin_lag_days)
TIER_FIN_FRESH_RATIO_NEUTRAL = 0.5  # Neutral financial fresh ratio (fast-path default)
TIER_FIN_FRESH_RATIO_MIN = 0.1  # Minimum financial fresh ratio for SILVER

# Financial Report Schema Columns (Unified for Income, Balance, Cashflow, Indicator)
FINANCIAL_REPORT_SCHEMA_COLS = [
    "ts_code",
    "end_date",
    "ann_date",
    "report_type",
    "total_revenue",
    "revenue",
    "n_income",
    "n_income_attr_p",
    "total_assets",
    "total_liab",
    "total_hldr_eqy_exc_min_int",
    "roe",
    "roe_dt",
    "grossprofit_margin",
    "netprofit_margin",
    "debt_to_assets",
    "or_yoy",
    "netprofit_yoy",
    "goodwill",
    "audit_result",
    "n_cashflow_act",  # 经营活动产生的现金流量净额
    "money_cap",  # 货币资金
    "accounts_receiv",  # 应收账款
]

# 单一基准正本（D2-5）：复盘 Alpha 与回测超额收益统一以此指数为比较基准。
# ReviewManager 与 BacktestConfig/backtest_view_model 缺省值共同读取，禁止各自硬编码。
# DS-01：默认基准改为 000300.SH——它已在 MAJOR_INDICES 内（写入/健康检查/期望行均覆盖），
# 且 Tushare index_daily 积分门槛低，保证开箱即有数据；中证全指 000985.CSI 需高积分，
# 仅作为可选配置项留给高积分用户（用户改写 benchmark_index 后由 indices_to_sync() 派生纳入同步）。
DEFAULT_BENCHMARK_INDEX = "000300.SH"

# Major Market Indices to Track
MAJOR_INDICES = [
    "000001.SH",  # Shanghai Composite
    "399001.SZ",  # Shenzhen Component
    "399006.SZ",  # ChiNext
    "000300.SH",  # CSI 300
    "000905.SH",  # CSI 500
    "000852.SH",  # CSI 1000
    "000688.SH",  # STAR 50
]

# SC-06: oversold 策略大盘环境上下文所需指数（唯一正本）。
# 必须是 MAJOR_INDICES 的子集：否则不会被同步，策略将静默缺失上下文
# （DS-01 已演示指数列表错配的后果）。中文名仅供 AI prompt 展示（有意中文，
# 不 i18n），与代码同源维护。
SENTIMENT_INDICES: tuple[str, ...] = ("000001.SH", "399001.SZ", "399006.SZ")
SENTIMENT_INDEX_NAMES: dict[str, str] = {
    "000001.SH": "上证指数",
    "399001.SZ": "深证成指",
    "399006.SZ": "创业板指",
}
assert set(SENTIMENT_INDICES) <= set(MAJOR_INDICES), "情绪指数必须在同步列表 MAJOR_INDICES 内"
assert set(SENTIMENT_INDEX_NAMES) == set(SENTIMENT_INDICES), "情绪指数中文名必须与代码一一对应"

# MAJOR-02（复盘基准按板块）：单一股指对创业板/科创板个股产生系统性风格偏差
# （把板块 beta 计为选股超额）。复盘超额收益按个股所属板块选择同板块基准：
# 创业板→创业板指、科创板→科创50；主板/其余沿用配置基准（默认沪深300）。
# 指数代码必须 ⊆ MAJOR_INDICES（否则不会被同步，复盘将静默无基准）。
BOARD_BENCHMARK_CHINEXT = "399006.SZ"  # 创业板指
BOARD_BENCHMARK_STAR = "000688.SH"  # 科创50
assert BOARD_BENCHMARK_CHINEXT in MAJOR_INDICES, "创业板指基准必须在 MAJOR_INDICES 内"
assert BOARD_BENCHMARK_STAR in MAJOR_INDICES, "科创50基准必须在 MAJOR_INDICES 内"


def board_benchmark_for(ts_code: str, default_index: str) -> str:
    """按股票代码所属板块返回复盘基准指数（MAJOR-02）。

    创业板（300/301 开头）→ 创业板指；科创板（688/689 开头，含 CDR）→ 科创50；
    其余（沪深主板/中小板/北交所等）沿用 ``default_index``（配置基准，默认沪深300）。
    替代此前对一批预测统一使用单一股指的口径，避免把板块 beta 计为选股超额。
    """
    code = str(ts_code)
    if code.startswith(("300", "301")):
        return BOARD_BENCHMARK_CHINEXT
    if code.startswith(("688", "689")):
        return BOARD_BENCHMARK_STAR
    return default_index


def indices_to_sync() -> list[str]:
    """index_daily 实际需同步的指数 = 监控列表 ∪ 当前配置的基准（DS-01 根因修复）。

    基准可被用户在设置页改写，故同步目标不能是静态常量，必须运行时派生；
    若只遍历 ``MAJOR_INDICES``，配置的基准不在其内时永远不会被同步/健康检查/期望
    行数覆盖（报告 DS-01）。结果去重保序，供以下三处统一消费：
    - ``data/sync/historical.py`` 的 ``fetch_indices``（index_daily 唯一写入路径）
    - ``data/mixins/health_mixin.py`` 的 DAT-13 index_daily 覆盖度检查
    - ``data/persistence/daos/quote_dao.py`` 的 index_daily 期望行数
    """
    from utils.config_handler import ConfigHandler  # lazy-import: 避免 data→utils 循环

    bench = ConfigHandler.get_config("benchmark_index", DEFAULT_BENCHMARK_INDEX)
    if not isinstance(bench, str) or not bench:
        bench = DEFAULT_BENCHMARK_INDEX
    return list(dict.fromkeys([*MAJOR_INDICES, bench]))


# DataFrame column unit metadata
DATAFRAME_ATTR_COLUMN_UNITS = "column_units"
DATAFRAME_ATTR_COLUMN_UNIT_SOURCES = "column_unit_sources"

SYNC_RESULT_HAS_DATA = "HAS_DATA"
SYNC_RESULT_EMPTY = "EMPTY"
SYNC_RESULT_FETCH_FAILED = "FETCH_FAILED"
SYNC_RESULT_SAVE_FAILED = "SAVE_FAILED"
SYNC_RESULT_SKIPPED_PERMISSION = "SKIPPED_PERMISSION"

CRITICAL_EMPTY_TABLES = {"daily_quotes", "daily_indicators"}

REVIEW_STATUS_PENDING = "PENDING"
REVIEW_STATUS_T1_DONE = "T1_DONE"
REVIEW_STATUS_COMPLETED = "COMPLETED"
# BIZ-01: 超回溯窗口的存量 PENDING 记录置为终态 EXPIRED（迁移 0026），
# 既不进入复盘池，也不被 T+1 回填通道处理（数据过旧、回填价值低）。
REVIEW_STATUS_EXPIRED = "EXPIRED"
# MAJOR-02: T+1 一字涨停（开盘价 ≥ 涨停价）个股无可成交价格，无法买入，
# 其标签不具可执行意义。置为终态 UNTRADABLE：既不进入任何待复盘候选池
# （PENDING/T1_DONE/NULL 过滤天然排除），也不被 UI 统计（仅计 COMPLETED）计入，
# 仅单独计数供用户知情，避免把「买不进的一字涨停」当作选股命中（方向性偏差）。
REVIEW_STATUS_UNTRADABLE = "UNTRADABLE"
# D3-10: T+5 固定窗口无法定稿的终态（R21：不得用复牌/顺延收益冒充 T+5 收益，
# 也不得让这类记录永久停留 T1_DONE 挤占回填队列的 LIMIT 头部）。
# - SUSPENDED_AT_T5：suspend_d 证实 T+5 当日停牌，固定窗口收盘价不可得；
# - DELISTED：T+5 当日或之前已退市（stock_basic.delist_date <= t5_date）；
# - STALE_UNRESOLVED：非停非退但行情缺口超过 REVIEW_STALE_UNRESOLVED_TRADE_DAYS，
#   终态但可逆（数据修复后可由迁移/人工重置回 T1_DONE）。
REVIEW_STATUS_SUSPENDED_AT_T5 = "SUSPENDED_AT_T5"
REVIEW_STATUS_DELISTED = "DELISTED"
REVIEW_STATUS_STALE_UNRESOLVED = "STALE_UNRESOLVED"
REVIEW_TERMINAL_STATUSES = (
    REVIEW_STATUS_SUSPENDED_AT_T5,
    REVIEW_STATUS_DELISTED,
    REVIEW_STATUS_STALE_UNRESOLVED,
)
# 与 expire_stale_pending 的默认回看窗口一致：超过该交易日数仍无法定稿即转终态。
REVIEW_STALE_UNRESOLVED_TRADE_DAYS = 60
TOP_LIST_NET_AMOUNT_UNIT = "yuan"
TOP_LIST_NET_AMOUNT_UNIT_SOURCE = {
    "provider": "tushare.top_list",
    "doc_url": "https://tushare.pro/document/2?doc_id=106",
    "doc_field": "net_amount",
    "doc_description": "龙虎榜净买入额（元）",
}
TOP_LIST_COLUMN_UNITS = {
    "net_amount": TOP_LIST_NET_AMOUNT_UNIT,
}
TOP_LIST_COLUMN_UNIT_SOURCES = {
    "net_amount": TOP_LIST_NET_AMOUNT_UNIT_SOURCE,
}


def attach_column_units(df, column_units: dict[str, str]):
    """Attach non-schema unit metadata to a DataFrame."""
    if df is None:
        return df

    existing = dict(df.attrs.get(DATAFRAME_ATTR_COLUMN_UNITS, {}))
    existing.update(column_units)
    df.attrs[DATAFRAME_ATTR_COLUMN_UNITS] = existing
    return df


def attach_column_unit_sources(df, column_unit_sources: dict[str, dict[str, str]]):
    """Attach upstream evidence for non-schema unit metadata to a DataFrame."""
    if df is None:
        return df

    existing = {
        column_name: dict(source)
        for column_name, source in df.attrs.get(DATAFRAME_ATTR_COLUMN_UNIT_SOURCES, {}).items()
    }
    for column_name, source in column_unit_sources.items():
        existing[column_name] = dict(source)
    df.attrs[DATAFRAME_ATTR_COLUMN_UNIT_SOURCES] = existing
    return df


def attach_top_list_column_units(df):
    """Declare known top_list units and their upstream documentation without changing schema."""
    df = attach_column_units(df, TOP_LIST_COLUMN_UNITS)
    return attach_column_unit_sources(df, TOP_LIST_COLUMN_UNIT_SOURCES)


# Tushare top_inst 官方契约（doc_id=107）：buy/sell/net_buy 单位为「元」。
# 严禁未经核实按万元标注（R20）。
TOP_INST_AMOUNT_UNIT = "yuan"
TOP_INST_AMOUNT_UNIT_SOURCE = {
    "provider": "tushare.top_inst",
    "doc_url": "https://tushare.pro/document/2?doc_id=107",
    "doc_field": "buy/sell/net_buy",
    "doc_description": "龙虎榜机构席位买入额/卖出额/净成交额（元）",
}
TOP_INST_COLUMN_UNITS = {
    "buy": TOP_INST_AMOUNT_UNIT,
    "sell": TOP_INST_AMOUNT_UNIT,
    "net_buy": TOP_INST_AMOUNT_UNIT,
}
TOP_INST_COLUMN_UNIT_SOURCES = {
    "buy": TOP_INST_AMOUNT_UNIT_SOURCE,
    "sell": TOP_INST_AMOUNT_UNIT_SOURCE,
    "net_buy": TOP_INST_AMOUNT_UNIT_SOURCE,
}


def attach_top_inst_column_units(df):
    """Declare known top_inst units and their upstream documentation without changing schema."""
    df = attach_column_units(df, TOP_INST_COLUMN_UNITS)
    return attach_column_unit_sources(df, TOP_INST_COLUMN_UNIT_SOURCES)


HSGT_NORTH_MONEY_UNIT = "million_cny"
HSGT_NORTH_MONEY_UNIT_SOURCE = {
    "provider": "tushare.moneyflow_hsgt",
    "doc_url": "https://tushare.pro/document/2?doc_id=47",
    "doc_field": "north_money",
    "doc_description": "北向资金（百万元）",
}
BLOCK_TRADE_AMOUNT_UNIT = "wan_cny"  # Tushare block_trade.amount 单位：成交金额（万元）
HSGT_COLUMN_UNITS = {
    "north_money": HSGT_NORTH_MONEY_UNIT,
}
HSGT_COLUMN_UNIT_SOURCES = {
    "north_money": HSGT_NORTH_MONEY_UNIT_SOURCE,
}


def attach_hsgt_column_units(df):
    """Declare known HSGT units and their upstream documentation without changing schema."""
    df = attach_column_units(df, HSGT_COLUMN_UNITS)
    return attach_column_unit_sources(df, HSGT_COLUMN_UNIT_SOURCES)


# Tushare daily_quotes.vol 单位为「手」（1 手 = 100 股）。
# 回测滑点模型（strategies/backtest/engine.py）需将 vol 换算为「股」后，
# 与订单股数（shares，单位「股」）计算参与率，否则 participation 被放大 100 倍（BT-06）。
DAILY_QUOTES_VOL_UNIT = "lot"
DAILY_QUOTES_VOL_UNIT_SOURCE = {
    "provider": "tushare.daily",
    "doc_url": "https://tushare.pro/document/2?doc_id=27",
    "doc_field": "vol",
    "doc_description": "成交量（手），1 手 = 100 股",
}
DAILY_QUOTES_COLUMN_UNITS = {
    "vol": DAILY_QUOTES_VOL_UNIT,
}
DAILY_QUOTES_COLUMN_UNIT_SOURCES = {
    "vol": DAILY_QUOTES_VOL_UNIT_SOURCE,
}


def attach_daily_quotes_column_units(df):
    """Declare known daily_quotes units and their upstream documentation without changing schema."""
    df = attach_column_units(df, DAILY_QUOTES_COLUMN_UNITS)
    return attach_column_unit_sources(df, DAILY_QUOTES_COLUMN_UNIT_SOURCES)


def get_column_unit(df, column_name: str, default: str | None = None) -> str | None:
    """Read unit metadata from a DataFrame."""
    if df is None:
        return default

    column_units = df.attrs.get(DATAFRAME_ATTR_COLUMN_UNITS, {})
    return column_units.get(column_name, default)


def get_column_unit_source(df, column_name: str, default: dict | None = None) -> dict | None:
    """Read upstream evidence for a column unit from a DataFrame."""
    if df is None:
        return default

    column_unit_sources = df.attrs.get(DATAFRAME_ATTR_COLUMN_UNIT_SOURCES, {})
    source = column_unit_sources.get(column_name)
    return dict(source) if isinstance(source, dict) else default


# Earnings Season Months (Q1, Q2, Q3, Q4 disclosure periods)
# Jan/Apr/Jul/Oct are the start of disclosure windows usually
EARNINGS_SEASON_MONTHS = [1, 4, 7, 10]

# Learning Context Safety Margins (prevents look-ahead bias)
SAFE_LIVE_LEARNING_OFFSET_DAYS = 10
SAFE_BACKTEST_LEARNING_OFFSET_DAYS = 15

# --- Unified Financial Tables Configuration (Single Source of Truth) ---

# Group A: Batch Sync (O(Time))
# Sparse events suitable for daily market-wide fetching via `ann_date`
FINANCIAL_BATCH_TABLES = {
    "fina_forecast": {
        "api": "get_forecast",
        "date_col": "ann_date",
        "key": ["ts_code", "end_date", "ann_date"],
        "desc": "业绩预告",
    },
    # Phase 3G §4.3.4：业绩快报（按 ann_date 增量，参考 forecast 模式）
    "express": {
        "api": "get_express",
        "date_col": "ann_date",
        "key": ["ts_code", "end_date", "ann_date"],
        "desc": "业绩快报",
    },
    "dividend": {
        "api": "get_dividend",
        "date_col": "ann_date",
        "key": ["ts_code", "ann_date"],
        "desc": "分红送转",
    },
    "repurchase": {
        "api": "get_repurchase",
        "date_col": "ann_date",
        "key": ["ts_code", "ann_date"],
        "desc": "股票回购",
    },
}

# Group B: Stock Sync (O(Stock))
# Specific reports suitable for per-stock fetching via `ts_code`
FINANCIAL_STOCK_TABLES = {
    "fina_mainbz": {
        "api": "get_fina_mainbz",
        "date_col": "end_date",
        "key": ["ts_code", "end_date"],
        "desc": "主营业务",
    },
    "fina_audit": {
        "api": "get_fina_audit",
        "date_col": "end_date",
        "key": ["ts_code", "end_date"],
        "desc": "审计意见",
    },
    "pledge_stat": {
        "api": "get_pledge_stat",
        "date_col": "end_date",
        "key": ["ts_code", "end_date"],
        "desc": "股权质押",
    },
}

# Group C: Core Data Tables (Essential for Analysis)
CORE_DATA_TABLES = {
    "financial_reports": {"desc": "财务报表(主表)"},
    "daily_indicators": {"desc": "每日指标(PE/PB)"},
    "moneyflow_daily": {"desc": "日资金流"},
    "margin_daily": {"desc": "融资融券"},
    "suspend_d": {"desc": "停复牌信息"},
}

# Group D: Step 5 AI Alpha Data (New Check)
AI_DATA_TABLES = {
    "stk_holdernumber": {"desc": "股东户数"},
    "top10_holders": {"desc": "前十大股东"},
    "macro_economy": {"desc": "宏观经济", "type": "global"},
    "shibor_daily": {"desc": "Shibor利率", "type": "global"},
    "moneyflow_hsgt": {"desc": "北向资金流", "type": "global"},
}

# Combined Dictionary for Health Check Iteration
HEALTH_CHECK_TABLES = {
    **FINANCIAL_BATCH_TABLES,
    **FINANCIAL_STOCK_TABLES,
    **CORE_DATA_TABLES,
    **AI_DATA_TABLES,
}

# UI Display Order (must cover ALL keys in HEALTH_CHECK_TABLES)
HEALTH_REPORT_ORDER = [
    # Core
    "daily_quotes",
    "financial_reports",
    "fina_forecast",
    "express",
    "daily_indicators",
    # Global (AI)
    "macro_economy",
    "shibor_daily",
    "moneyflow_hsgt",
    # Stock (AI)
    "stk_holdernumber",
    "top10_holders",
    # Market
    "moneyflow_daily",
    "margin_daily",
    "pledge_stat",
    "suspend_d",
    "dividend",
    "repurchase",
    # Financial Stock
    "fina_mainbz",
    "fina_audit",
]

# R22 水位键前缀白名单（D3-m1）：checkpoint/高水位语义的持久化状态键前缀集中登记于此。
# 语义：匹配这些前缀的 key 写入必须单调（优先 *_max/GREATEST 语义），禁止用 set_app_state
# 无条件覆盖写。新增水位键时在此登记前缀，并被 scripts/check_redlines.py 的 check_R22 守护。
# 本清单为唯一真相源，data/sync/historical.py 的 _WATERMARK_KEY_PREFIX 必须引用此项而非硬编码。
WATERMARK_KEY_PREFIXES: tuple[str, ...] = ("sync_attempted_upto", "sched_last_")

# Tushare 积分档位枚举（5 档，按积分升序）
# 单一真相源：所有引用此枚举的代码必须从此常量派生，禁止散落硬编码字符串。
# 注：tushare_client.py 中的 _POINT_TIER_PRESETS / _TIER_ORDER / _TIER_API_COVERAGE
# 因 Python dict 字面量语法限制无法直接引用此常量，改用 assert 一致性断言防漂移。
# 真相源位于 utils.constants（§4.1：utils 为横切关注点，data 可引用 utils）。
from utils.constants import TUSHARE_POINT_TIERS as TUSHARE_POINT_TIERS
