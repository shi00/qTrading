"""
SQLAlchemy ORM models for A-Stock Screener.
These models represent the database schema previously defined in schema.sql.
"""

from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Double,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import declarative_base
from sqlalchemy.schema import MetaData


# Naming convention for Alembic migrations
# Ensures consistent constraint naming across environments
naming_convention = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata = MetaData(naming_convention=naming_convention)
Base = declarative_base(metadata=metadata)


class StockBasic(Base):
    __tablename__ = "stock_basic"
    ts_code = Column(String, primary_key=True)
    symbol = Column(String)
    name = Column(String)
    area = Column(String)
    industry = Column(String)
    market = Column(String)
    list_date = Column(Date)
    list_status = Column(String)
    delist_date = Column(Date, nullable=True)  # 退市日期
    __table_args__ = (CheckConstraint("ts_code ~ '^[0-9]{6}\\.[A-Z]{2}$'", name="valid_ts_code_format"),)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class StockConcepts(Base):
    __tablename__ = "stock_concepts"
    ts_code = Column(String, primary_key=True)
    concept_name = Column(String)
    concept_id = Column(String, primary_key=True, index=True)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class DailyQuotes(Base):
    __tablename__ = "daily_quotes"
    ts_code = Column(String, primary_key=True)
    trade_date = Column(Date, primary_key=True)
    open = Column(Numeric(12, 4))
    high = Column(Numeric(12, 4))
    low = Column(Numeric(12, 4))
    close = Column(Numeric(12, 4))
    pre_close = Column(Numeric(12, 4))
    change = Column(Numeric(12, 4))
    pct_chg = Column(Numeric(8, 4))
    # 量纲精度（R20）：Tushare daily（doc_id=27）的 vol 为 float「手」（1 手 = 100 股，
    # 见 data.constants.DAILY_QUOTES_VOL_UNIT），bigint 会把小数手取整失真。
    vol = Column(Numeric(20, 4))
    amount = Column(Numeric(20, 4))
    adj_factor = Column(Numeric(20, 12), info={"null_protected": True})
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))

    __table_args__ = (Index("ix_daily_quotes_date_code", "trade_date", "ts_code"),)


class DailyIndicators(Base):
    __tablename__ = "daily_indicators"
    ts_code = Column(String, primary_key=True)
    trade_date = Column(Date, primary_key=True)
    pe = Column(Numeric(12, 4))
    pe_ttm = Column(Numeric(12, 4))
    pb = Column(Numeric(12, 4))
    ps = Column(Numeric(12, 4))
    ps_ttm = Column(Numeric(12, 4))
    dv_ratio = Column(Numeric(12, 4))
    dv_ttm = Column(Numeric(12, 4))
    total_mv = Column(Numeric(20, 4))
    circ_mv = Column(Numeric(20, 4))
    # D03-12：Tushare daily_basic 的股本列为 float「万股」。BigInteger 会把小数部分截断
    # （< 1 万股直接变 0），故与 total_mv/circ_mv 同精度。
    total_share = Column(Numeric(20, 4))
    float_share = Column(Numeric(20, 4))
    free_share = Column(Numeric(20, 4))
    turnover_rate = Column(Numeric(12, 4))
    turnover_rate_f = Column(Numeric(12, 4))
    volume_ratio = Column(Numeric(12, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))

    __table_args__ = (Index("ix_daily_indicators_date_code", "trade_date", "ts_code"),)


class MoneyflowDaily(Base):
    __tablename__ = "moneyflow_daily"
    ts_code = Column(String, primary_key=True)
    trade_date = Column(Date, primary_key=True)
    # 量纲精度（R20）：Tushare moneyflow（doc_id=170）的 9 个小/中/大/特大单
    # 买量卖量与净流入量均为「手」，与 amount（万元）同表同精度。
    buy_sm_vol = Column(Numeric(20, 4))
    buy_sm_amount = Column(Numeric(20, 4))
    sell_sm_vol = Column(Numeric(20, 4))
    sell_sm_amount = Column(Numeric(20, 4))
    buy_md_vol = Column(Numeric(20, 4))
    buy_md_amount = Column(Numeric(20, 4))
    sell_md_vol = Column(Numeric(20, 4))
    sell_md_amount = Column(Numeric(20, 4))
    buy_lg_vol = Column(Numeric(20, 4))
    buy_lg_amount = Column(Numeric(20, 4))
    sell_lg_vol = Column(Numeric(20, 4))
    sell_lg_amount = Column(Numeric(20, 4))
    buy_elg_vol = Column(Numeric(20, 4))
    buy_elg_amount = Column(Numeric(20, 4))
    sell_elg_vol = Column(Numeric(20, 4))
    sell_elg_amount = Column(Numeric(20, 4))
    net_mf_vol = Column(Numeric(20, 4))
    net_mf_amount = Column(Numeric(20, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))

    __table_args__ = (Index("ix_moneyflow_daily_date_code", "trade_date", "ts_code"),)


class NorthboundHolding(Base):
    """港资持股比例 & 持股变动 (source: hk_hold & hk_hold_detail).

    NOTE: This model stores *holding ratio* data, NOT net capital flow.
    For northbound money flow (净流入), use `moneyflow_hsgt` via TushareClient.
    """

    __tablename__ = "northbound_holding"
    ts_code = Column(String, primary_key=True)
    trade_date = Column(Date, primary_key=True, index=True)
    name = Column(String)
    # 保持 bigint：Tushare hk_hold（沪深港股通持股明细）官方字段为 vol「持股数量(股)」，
    # 数据类型 int（非「手」、无小数手语义），与 daily_quotes.vol 的量纲不同。
    vol = Column(BigInteger)
    ratio = Column(Numeric(12, 4))
    exchange = Column(String)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class TopList(Base):
    __tablename__ = "top_list"
    trade_date = Column(Date, primary_key=True)
    ts_code = Column(String, primary_key=True, index=True)
    reason = Column(String, primary_key=True)
    name = Column(String)
    close = Column(Numeric(12, 4))
    pct_change = Column(Numeric(8, 4), info={"i18n": "col_pct_change"})  # 表内覆盖 COMMON 的 col_pct_chg（OSS-01）
    turnover_rate = Column(Numeric(12, 4))
    amount = Column(Numeric(20, 4))
    l_sell = Column(Numeric(20, 4))
    l_buy = Column(Numeric(20, 4))
    l_amount = Column(Numeric(20, 4))
    net_amount = Column(Numeric(20, 4))
    net_rate = Column(Numeric(12, 4))
    amount_rate = Column(Numeric(12, 4))
    float_values = Column(Numeric(20, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class TopInst(Base):
    """龙虎榜机构席位交易明细（Phase 2E top_inst 已封装 API 激活）。

    DAT-09：重写为官方契约字段（doc_id=107），主键容纳逐席位明细。
    同一股票同一交易日可能因多个上榜理由（reason）分别上榜，同一营业部
    （exalter）会在各 reason 分组下重复出现且 side 相同，故 reason 必须
    参与主键，否则 UPSERT 静默合并丢行（review 730-C1）。
    """

    __tablename__ = "top_inst"
    ts_code = Column(String, primary_key=True)
    trade_date = Column(Date, primary_key=True, index=True)
    exalter = Column(String, primary_key=True)
    side = Column(String(2), primary_key=True)
    reason = Column(String, primary_key=True)
    buy = Column(Numeric(20, 4))
    buy_rate = Column(Numeric(12, 4))
    sell = Column(Numeric(20, 4))
    sell_rate = Column(Numeric(12, 4))
    net_buy = Column(Numeric(20, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class StkLimit(Base):
    """每日涨跌停价格（Phase 2G stk_limit 涨跌停价格，仅数据层，不注入 AI）。"""

    __tablename__ = "stk_limit"
    ts_code = Column(String, primary_key=True)
    trade_date = Column(Date, primary_key=True, index=True)
    pre_close = Column(Numeric(12, 4))
    up_limit = Column(Numeric(12, 4))
    down_limit = Column(Numeric(12, 4))
    # R17: limit 是 SQL 保留字，数据库列名映射为 limit_type
    limit = Column(String, name="limit_type")
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class SyncStatus(Base):
    __tablename__ = "sync_status"
    table_name = Column(String, primary_key=True)
    last_sync_date = Column(Date)
    last_data_date = Column(Date)
    record_count = Column(Integer)
    status = Column(String)
    last_result_status = Column(String)
    error_message = Column(String)
    error_count = Column(Integer, default=0)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class ScreeningHistory(Base):
    __tablename__ = "screening_history"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    # F34/AC23：run_id 承载批次入口稳定身份。实时 AI 选股 / 夜间预测复用
    # ``stock_batch_<32 hex>``（44 字符），并与 ``ai_invocation.run_id`` 同值用于
    # 费用链回查；16 字符列宽会令 PostgreSQL 拒写（value too long）。扩到 64 保留
    # 头寸且不截断既有 16 字符记录（截断会造成 run_id 碰撞，破坏 append-only 唯一键）。
    run_id = Column(String(64), nullable=False)
    trade_date = Column(Date, nullable=False)
    strategy_name = Column(String, nullable=False)
    ts_code = Column(String, nullable=False)
    name = Column(String)
    close = Column(Numeric(12, 4))
    pct_chg = Column(Numeric(8, 4))
    industry = Column(String)
    # 量纲精度（R20）：选股快照的 vol 派生自 daily_quotes.vol（同一 Tushare 来源，
    # 单位「手」，见 review_manager 落库时按 float 透传），故与源列同精度，
    # 否则同一字段会存在两种精度并在快照写入处继续取整。
    vol = Column(Numeric(20, 4))
    amount = Column(Numeric(20, 4))
    turnover_rate = Column(Numeric(12, 4))
    pe_ttm = Column(Numeric(12, 4))
    pb = Column(Numeric(12, 4))
    ps_ttm = Column(Numeric(12, 4))
    dv_ttm = Column(Numeric(12, 4))
    total_mv = Column(Numeric(20, 4))
    circ_mv = Column(Numeric(20, 4))
    roe = Column(Numeric(12, 4))
    grossprofit_margin = Column(Numeric(12, 4))
    debt_to_assets = Column(Numeric(12, 4))
    or_yoy = Column(Numeric(12, 4))
    netprofit_yoy = Column(Numeric(12, 4))
    # info={"computed": True} 标记派生列：由 update_prediction_result 异步 UPDATE 回填
    # （T+1/T+5 行情、alpha 计算、预测分类），不由 save_screening_results 写入。
    # get_model_columns 自动排除，避免 _save_upsert 触发 "Missing columns" 误报警告，
    # 并防止 UPSERT 冲突时用 None 覆盖已回填的值。
    t1_price = Column(Numeric(12, 4), info={"computed": True})
    t1_pct = Column(Numeric(8, 4), info={"computed": True})
    t5_price = Column(Numeric(12, 4), info={"computed": True})
    t5_pct = Column(Numeric(8, 4), info={"computed": True})
    index_pct = Column(Numeric(8, 4), info={"computed": True})
    # D2-5：本次复盘实际使用的基准指数代码（Alpha 比较对象，与 index_pct/alpha 同批落库）。
    # computed=True：由 update_prediction_result 在复盘阶段写入，不由 save_screening_results 产生，
    # 避免 UPSERT 冲突时用 NULL 覆盖已落库的基准（存量历史行 benchmark_code 为 NULL，表示基准未知）。
    benchmark_code = Column(String(20), info={"computed": True})
    alpha = Column(Numeric(12, 4), info={"computed": True})
    ai_score = Column(Numeric(12, 4))
    ai_reason = Column(String)
    # MAJOR-01（输出契约统一）：模型结论枚举（strong_buy/watchlist/uncertain/reject）正交落库，
    # 与 ai_score 并存使「模型明确否决」等定性结论在历史回看时不丢失。NULL 表示未记录结论
    # （failed/未打分或存量历史行），区别于业务上合法的具体标签（R21）。非 computed：由
    # save_screening_results 随 AI 分析结果写入。
    conclusion_label = Column(String(20))
    prediction_result = Column(String, info={"computed": True})
    review_status = Column(String, server_default="PENDING")
    params_snapshot = Column(JSONB)
    # CRITICAL-02 (R21/BT-03)：策略执行期可信度元数据随结果落库，避免历史回看把
    # 「已知不可信」渲染成「无信息」。``exec_warnings`` = 执行期 warnings 通道
    # （Message key/params 序列化为 ``[{"key":.., "params":..}]``，空数组代表
    # 「已记录且无警告」，SQL NULL 代表「该次筛选未记录执行上下文」）；
    # ``filter_attribution`` = 每行归因（策略结果 ``_filter_attribution`` 列解析为 dict）。
    # none_as_null=True：JSONB 默认把 Python None 编码为 JSON 'null'（非 SQL NULL），
    # 会使 _save_upsert 的 null_protected coalesce 保护失效（coalesce('null', old)
    # 仍返回 'null'）。声明 none_as_null 令空数组 ``[]`` 与非空 dict 正常落库、
    # 「缺失」为 SQL NULL，使 coalesce(EXCLUDED, table) 正确保留既有值。
    exec_warnings = Column(JSONB(none_as_null=True), info={"null_protected": True})
    filter_attribution = Column(JSONB(none_as_null=True), info={"null_protected": True})
    # S4 统一场景链（s4_plan §3.3）：AI 深度分析 execution_metadata 通道（JSONB），
    # 8 键程序字段 {invocation_id, route_revision, connection_id, connection_revision,
    # actual_model, usage_status, ai_status, config_revision}；NULL 表示旧链/未记录，
    # 不伪装。null_protected + none_as_null 同 exec_warnings 先例。
    execution_metadata = Column(JSONB(none_as_null=True), info={"null_protected": True})
    # D06-R02：大宗交易聚合快照（block_amount_wan 万元 / block_vol_wanshare 万股）。
    # 仅大宗策略结果携带该两列；非大宗策略缺列写 NULL（R21，不从 amount/vol 反推）。
    # null_protected：save_results 每行都会写这两个 key（缺列为 None），同键重放时
    # 若不加保护，UPSERT 的 EXCLUDED 会把已落库的大宗值覆盖为 NULL；coalesce 保留旧值。
    # 追加在业务列末尾，保持既有 tuple 位置契约不被中间插入破坏。
    block_amount_wan = Column(Numeric(20, 4), info={"null_protected": True})
    block_vol_wanshare = Column(Numeric(20, 4), info={"null_protected": True})
    # D3-01：AI 结论状态显式落库（analyzed / rejected），用于区分「AI 推荐」与「AI 明确
    # 否决」。NULL = 未记录（旧调用方/存量行），不冒充具体状态（R21）；统计与学习分桶
    # 据此隔离否决行，旧行以 conclusion_label='reject' 兜底。追加在业务列末尾，保持既有
    # tuple 位置契约不被中间插入破坏。
    ai_status = Column(String(20))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))

    __table_args__ = (
        # RV-03: 研究记录本质是「某次运行的当时判断」，天然 append-only——唯一键改
        # (trade_date, strategy_name, ts_code, run_id)（由 LIFE-03 的 3 键覆盖语义演进）。
        # 同一天多次参数运行各自独立成行（params_snapshot/ai_reason/thinking 不互相覆盖），
        # 统计口径取最近一次运行（DISTINCT ON ... ORDER BY id DESC，见 screener_dao）。
        UniqueConstraint(
            "trade_date",
            "strategy_name",
            "ts_code",
            "run_id",
            name="uq_screening_history_dat_strategy_code_run",
        ),
        Index("idx_sh_date_strategy", "trade_date", "strategy_name"),
        Index("idx_sh_date_code", "trade_date", "ts_code"),
        Index("idx_sh_prediction_result", "prediction_result", postgresql_where=text("prediction_result IS NOT NULL")),
        Index(
            "idx_sh_pending",
            "review_status",
            postgresql_where=text("review_status IN ('PENDING', 'T1_DONE') OR (review_status IS NULL)"),
        ),
        Index(
            "idx_sh_params_gin",
            "params_snapshot",
            postgresql_using="gin",
            postgresql_ops={"params_snapshot": "jsonb_path_ops"},
        ),
    )


class ScreeningThinking(Base):
    __tablename__ = "screening_thinking"
    id = Column(Integer, primary_key=True, autoincrement=True)
    history_id = Column(
        BigInteger,
        ForeignKey("screening_history.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    thinking = Column(String)
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class BlockTrade(Base):
    __tablename__ = "block_trade"
    ts_code = Column(String, primary_key=True)
    trade_date = Column(Date, primary_key=True)
    price = Column(Numeric(12, 4))
    # D03-12：block_trade.vol 为 float「万股」；BigInteger 截断小数（9.49 → 9，0.85 → 0）。
    vol = Column(Numeric(20, 4))
    amount = Column(Numeric(20, 4))
    buyer = Column(String, primary_key=True)
    seller = Column(String, primary_key=True)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class MarketNews(Base):
    __tablename__ = "market_news"
    id = Column(Integer, primary_key=True, autoincrement=True)
    content = Column(String)
    content_hash = Column(String(64), nullable=False)
    # D02-05：tags / category_l1 / category_l2 / sentiment 为「后续打分/分类补写」字段。
    # 批量 UPSERT（save_market_news_batch）重复写入同键行时，实时抓取文档缺失这些字段
    # （None）不得覆盖既有已打分/已分类结果——null_protected 使 ON CONFLICT 更新分支使用
    # COALESCE(EXCLUDED.col, table.col)，与单条 save_market_news 的 COALESCE 语义一致。
    # 需要显式清空时走 save_market_news / update_market_news_analysis 的专用分支，不经批量路径。
    tags = Column(String, info={"null_protected": True})
    publish_time = Column(DateTime(timezone=False), nullable=False)
    source = Column(String)
    # 新闻风险解读（Phase A）新增可空字段
    ts_code = Column(String)
    title = Column(String)
    url = Column(String)
    source_kind = Column(String(32))
    category_l1 = Column(String(32), info={"null_protected": True})
    category_l2 = Column(String(64), info={"null_protected": True})
    sentiment = Column(String(16), info={"null_protected": True})
    # 新闻情绪打分（新闻达标模型 M5 Phase 5）新增可空字段：未打分历史保持 NULL（R21）
    sentiment_score = Column(Double)
    sentiment_conf = Column(Double)
    sentiment_model = Column(String(32))
    # S4 统一场景链（s4_plan §3.2）：新闻分类 analysis_metadata 通道（JSONB）。
    # 内容：输入摘要（content_hash/长度）、分析时间、schema 版本、invocation_id、
    # 任务成功状态、最近尝试状态、connection_revision、来源信息、三文件摘要及概率；
    # **不存 prompt / 完整响应**（R9/R10）。null_protected：同冲突键重复保存时
    # None 不得覆盖既有值；none_as_null=True 保证 coalesce(EXCLUDED, table) 生效。
    analysis_metadata = Column(JSONB(none_as_null=True), info={"null_protected": True})
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))

    __table_args__ = (
        UniqueConstraint("content_hash", "publish_time", name="uq_market_news_hash_time"),
        Index("idx_market_news_pub_source", "publish_time", "source"),
        Index("idx_market_news_ts_code", "ts_code"),
        # 首页来源过滤：source_kind = 'telegraph' OR IS NULL
        Index("idx_market_news_source_kind_pub_time", "source_kind", "publish_time"),
    )


class NewsRiskBrief(Base):
    """新闻风险解读快照（新闻风险解读第一期 Phase C，见设计方案 §7.2）。

    保存一次「股票 + 30 天证据集合」的结构化分析结果。复合主键
    ``(ts_code, input_hash)`` 无自增 id；``input_hash`` 已包含 Prompt/schema 版本
    与 provider/model 配置指纹，可唯一标识同一次分析输入。

    写入语义（§7.2）：可空结果列（risk_level / confidence / summary / events /
    evidence_news_ids / coverage / model_id 等）声明 ``null_protected``，避免新写入
    的 ``NULL`` 覆盖既有非空结果（失败不得覆盖成功快照）。``analysis_status`` 不声明
    该标记，始终由 EXCLUDED 值更新以表达最新一次状态。
    """

    __tablename__ = "news_risk_brief"

    ts_code = Column(String, primary_key=True)
    input_hash = Column(String(64), primary_key=True)
    window_start = Column(DateTime(timezone=False), nullable=False)
    window_end = Column(DateTime(timezone=False), nullable=False)
    analysis_status = Column(String(24), nullable=False)
    risk_level = Column(String(16), info={"null_protected": True})
    confidence = Column(Integer, info={"null_protected": True})
    summary = Column(String, info={"null_protected": True})
    # none_as_null=True：SQLAlchemy JSONB 默认把 Python None 编码为 JSON 'null'（非 SQL NULL），
    # 会使 _save_upsert 的 null_protected coalesce 保护失效（coalesce('null', old) 仍返回 'null'）。
    # 这些列语义上"缺失"应为 SQL NULL，故声明 none_as_null，令 coalesce(EXCLUDED, table) 正确保留旧值。
    events = Column(JSONB(none_as_null=True), info={"null_protected": True})
    evidence_news_ids = Column(JSONB(none_as_null=True), info={"null_protected": True})
    coverage = Column(JSONB(none_as_null=True), info={"null_protected": True})
    model_id = Column(String, info={"null_protected": True})
    analysis_profile = Column(String(64), nullable=False)
    prompt_version = Column(String(32), nullable=False)
    # UIR-F05-003：程序生成时点（UTC-naive，服务侧写入）。历史行保持 NULL（未记录 ≠ 当前时刻，R21）。
    # 不声明 null_protected：成功刷新必须更新生成时点；failed 写入被条件 upsert 的 WHERE 拦截
    # （既有成功快照不被覆盖），仅当既有行也是 failed 时才刷新本次尝试时点，语义正确。
    generated_at = Column(DateTime(timezone=False), nullable=True)
    # UIR-F05-002：S4 统一场景链程序构造的执行元数据（8 键白名单，服务层受控写入）。
    # NULL 表示旧链/历史行未记录（R21，不伪装成「无异常」）。**不声明 null_protected**：
    # 本列描述「当前存储的这一次分析」的身份，成功刷新必须随之覆盖；旧链成功写入的 None
    # 必须清空既有场景链值，避免快照展示与本次分析不符的陈旧身份（与 screening_history
    # 的 append-only 行语义不同：同一复合主键行会被成功刷新）。none_as_null=True 令 None
    # 落为 SQL NULL 而非 JSON 'null'，与读取侧 None=未记录 的语义一致。
    # info.i18n：显式登记列标签（col_execution_metadata 已由 screening_history 使用），
    # 满足数据字典派生态「新增翻译须显式登记」契约（test_data_dictionary_derivation）。
    execution_metadata = Column(JSONB(none_as_null=True), info={"i18n": "col_execution_metadata"})
    created_at = Column(DateTime(timezone=False), server_default=text("now()"), nullable=False)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"), nullable=False)

    __table_args__ = (
        # §11：子集例外需按 (ts_code, window_start, window_end, created_at) 查最近成功快照
        Index(
            "idx_news_risk_brief_ts_code_window_created",
            "ts_code",
            "window_start",
            "window_end",
            "created_at",
        ),
    )


class TradeCal(Base):
    __tablename__ = "trade_cal"
    cal_date = Column(Date, primary_key=True)
    exchange = Column(String)
    is_open = Column(Integer)
    pretrade_date = Column(Date)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class FinancialReports(Base):
    __tablename__ = "financial_reports"
    ts_code = Column(String, primary_key=True)
    end_date = Column(Date, primary_key=True, index=True)
    # DATA-05: 主键加入 ann_date，保留同一报告期的多版本（财报更正/追溯调整），
    # PIT（ann_date <= as_of）才能还原历史公告日的可见值。
    ann_date = Column(Date, primary_key=True, index=True)
    report_type = Column(String)
    total_revenue = Column(Numeric(20, 4), info={"null_protected": True})
    revenue = Column(Numeric(20, 4), info={"null_protected": True})
    n_income = Column(Numeric(20, 4), info={"null_protected": True})
    n_income_attr_p = Column(Numeric(20, 4), info={"null_protected": True})
    total_assets = Column(Numeric(20, 4), info={"null_protected": True})
    total_liab = Column(Numeric(20, 4), info={"null_protected": True})
    total_hldr_eqy_exc_min_int = Column(Numeric(20, 4), info={"null_protected": True})
    roe = Column(Numeric(12, 4), info={"null_protected": True})
    roe_dt = Column(Numeric(12, 4), info={"null_protected": True})
    grossprofit_margin = Column(Numeric(12, 4), info={"null_protected": True})
    netprofit_margin = Column(Numeric(12, 4), info={"null_protected": True})
    debt_to_assets = Column(Numeric(12, 4), info={"null_protected": True})
    or_yoy = Column(Numeric(12, 4), info={"null_protected": True})
    netprofit_yoy = Column(Numeric(12, 4), info={"null_protected": True})
    goodwill = Column(Numeric(20, 4), info={"null_protected": True})
    audit_result = Column(String)
    n_cashflow_act = Column(Numeric(20, 4), info={"null_protected": True})
    money_cap = Column(Numeric(20, 4), info={"null_protected": True})
    accounts_receiv = Column(Numeric(20, 4), info={"null_protected": True})
    __table_args__ = (
        Index("ix_financial_reports_ts_code_ann_date", "ts_code", "ann_date"),
        # ann_date 单列索引由列级 index=True 生成（ix_financial_reports_ann_date），不再在 __table_args__ 重复声明。
    )
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class IndexDaily(Base):
    __tablename__ = "index_daily"
    __table_args__ = (Index("idx_index_daily_date_code", "trade_date", "ts_code"),)
    ts_code = Column(String, primary_key=True)
    trade_date = Column(Date, primary_key=True)
    close = Column(Numeric(12, 4))
    open = Column(Numeric(12, 4))
    high = Column(Numeric(12, 4))
    low = Column(Numeric(12, 4))
    pre_close = Column(Numeric(12, 4))
    change = Column(Numeric(12, 4))
    pct_chg = Column(Numeric(8, 4))
    # 量纲精度（R20）：Tushare index_daily（doc_id=95）的 vol 为 float「手」
    # （成交额 amount 为「千元」），bigint 会把小数手取整失真。
    vol = Column(Numeric(20, 4))
    amount = Column(Numeric(20, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class IndexDailyBasic(Base):
    __tablename__ = "index_dailybasic"
    ts_code = Column(String, primary_key=True)
    trade_date = Column(Date, primary_key=True)
    total_mv = Column(Numeric(20, 4))
    float_mv = Column(Numeric(20, 4))
    # D03-12：index_dailybasic 的股本列为 float；BigInteger 截断小数部分。
    total_share = Column(Numeric(20, 4))
    float_share = Column(Numeric(20, 4))
    free_share = Column(Numeric(20, 4))
    turnover_rate = Column(Numeric(12, 4))
    turnover_rate_f = Column(Numeric(12, 4))
    pe = Column(Numeric(12, 4))
    pe_ttm = Column(Numeric(12, 4))
    pb = Column(Numeric(12, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class MarginDaily(Base):
    __tablename__ = "margin_daily"
    ts_code = Column(String, primary_key=True)
    trade_date = Column(Date, primary_key=True, index=True)
    rzye = Column(Numeric(20, 4))
    rqye = Column(Numeric(20, 4))
    rzmre = Column(Numeric(20, 4))
    rqyl = Column(Numeric(20, 4))
    rzrqye = Column(Numeric(20, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class SuspendD(Base):
    __tablename__ = "suspend_d"
    ts_code = Column(String, primary_key=True)
    trade_date = Column(Date, primary_key=True, index=True)
    suspend_timing = Column(String)
    suspend_type = Column(String, info={"i18n": "col_suspend_type_name"})  # 非 col_<列名> 例外（OSS-01）
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class LimitList(Base):
    __tablename__ = "limit_list"
    trade_date = Column(Date, primary_key=True)
    ts_code = Column(String, primary_key=True, index=True)
    name = Column(String)
    close = Column(Numeric(12, 4))
    pct_chg = Column(Numeric(8, 4))
    fd_amount = Column(Numeric(20, 4))
    first_time = Column(String)
    last_time = Column(String)
    open_times = Column(Integer)
    limit = Column(String, name="limit_type")  # R17: limit 是 SQL 保留字，数据库列名映射为 limit_type
    # limit_list_d 接口完整字段补全（2026-06-27），原 10 字段扩展为 18 字段
    industry = Column(String)
    amount = Column(Numeric(20, 4))
    limit_amount = Column(Numeric(20, 4))
    float_mv = Column(Numeric(20, 4))
    total_mv = Column(Numeric(20, 4))
    turnover_ratio = Column(Numeric(12, 4))
    up_stat = Column(String)
    limit_times = Column(Integer)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class FinaForecast(Base):
    __tablename__ = "fina_forecast"
    ts_code = Column(String, primary_key=True)
    end_date = Column(Date, primary_key=True)
    ann_date = Column(Date, primary_key=True, index=True)
    type = Column(String)
    p_change_min = Column(Numeric(12, 4))
    p_change_max = Column(Numeric(12, 4))
    net_profit_min = Column(Numeric(20, 4))
    net_profit_max = Column(Numeric(20, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class FinaMainbz(Base):
    __tablename__ = "fina_mainbz"
    ts_code = Column(String, primary_key=True)
    end_date = Column(Date, primary_key=True, index=True)
    ann_date = Column(Date)
    bz_item = Column(String, primary_key=True)
    bz_sales = Column(Numeric(20, 4))
    bz_profit = Column(Numeric(20, 4))
    bz_cost = Column(Numeric(20, 4))
    curr_type = Column(String)
    update_flag = Column(String)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class PledgeStat(Base):
    __tablename__ = "pledge_stat"
    ts_code = Column(String, primary_key=True)
    end_date = Column(Date, primary_key=True)
    ann_date = Column(Date)
    pledge_count = Column(Integer)
    unrest_pledge = Column(Numeric(20, 4))
    rest_pledge = Column(Numeric(20, 4))
    total_share = Column(Numeric(20, 4))
    pledge_ratio = Column(Numeric(12, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class PledgeDetail(Base):
    """股权质押明细（Phase 3B，与 pledge_stat 互补，提供更细粒度的质押信息供 AI 分析）。

    DAT-09：重写为官方契约字段（doc_id=111），主键 (ts_code, ann_date, holder_name,
    start_date, pledge_amount) 容纳同日多笔质押（含金额维度，同键完全重复仅去重不丢数据）。
    """

    __tablename__ = "pledge_detail"
    ts_code = Column(String, primary_key=True)
    ann_date = Column(Date, primary_key=True, index=True)
    holder_name = Column(String(100), primary_key=True)
    start_date = Column(Date, primary_key=True, index=True)
    pledge_amount = Column(Numeric(20, 4), primary_key=True)
    end_date = Column(Date)
    is_release = Column(String(2))
    release_date = Column(Date)
    pledgor = Column(String(100))
    holding_amount = Column(Numeric(20, 4))
    pledged_amount = Column(Numeric(20, 4))
    p_total_ratio = Column(Numeric(12, 4))
    h_total_ratio = Column(Numeric(12, 4))
    is_buyback = Column(String(2))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class ShareFloat(Base):
    """限售解禁（Phase 3D，限售股解禁数据，供 AI 分析解禁压力与减持风险）。

    DAT-09：主键加 holder_name 维度，容纳同日多股东解禁（doc_id=160）。
    """

    __tablename__ = "share_float"
    ts_code = Column(String, primary_key=True)
    ann_date = Column(Date, index=True)
    float_date = Column(Date, primary_key=True, index=True)
    float_share = Column(Numeric(20, 4))
    float_ratio = Column(Numeric(8, 4))
    holder_name = Column(String(100), primary_key=True)
    share_type = Column(String(50))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class StkHoldertrade(Base):
    """股东增减持（Phase 3E，产业资本信号，供 AI 分析高管/公司层面增减持行为）。"""

    __tablename__ = "stk_holdertrade"
    ts_code = Column(String, primary_key=True)
    ann_date = Column(Date, primary_key=True, index=True)
    holder_name = Column(String(100), primary_key=True)
    holder_type = Column(String(2))
    in_de = Column(String(2), primary_key=True)
    change_vol = Column(Numeric(20, 4))
    change_ratio = Column(Numeric(8, 4))
    after_share = Column(Numeric(20, 4))
    after_ratio = Column(Numeric(8, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class SwIndustryClassify(Base):
    """申万行业分类（Phase 3F-1，全局快照，月度更新，对应 Tushare index_classify 接口）。"""

    # R17：原列名 level 为 SQL 保留字；迁移 0015 后属性名 sw_level 与列名一致。
    __tablename__ = "sw_industry_classify"
    index_code = Column(String, primary_key=True)
    sw_level = Column(
        String(2), primary_key=True, index=True, info={"i18n": "col_level"}
    )  # 非 col_<列名> 例外（OSS-01）
    index_name = Column(String)
    industry_code = Column(String, index=True)
    industry_name = Column(String)
    parent_code = Column(String)
    is_sw = Column(String(1))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class SwIndustryMember(Base):
    """申万行业成分股映射（DATA-04 L2，对应 Tushare index_member_all 接口）。

    DATA-04 L2 按 ``index_member_all`` 真实输出字段重建：旧 schema 请求了该接口
    不存在的 ``index_code`` / ``sw_l1_code..sw_l3_name`` 列（仅 ``index_classify`` 输出
    该口径），导致旧同步未正确落库且丢失行业进出时间维度，历史回测引用当前成分
    引入前视偏差。现按 l1/l2/l3_code + in_date/out_date 保留全历史纳入/剔除区间，
    支持 as-of 查询（out_date IS NULL 为当前有效）。

    供 AI 行业景气度分析与 screener 查询时计算 industry_sw_l2（DAT-08③）。
    """

    __tablename__ = "sw_industry_member"
    ts_code = Column(String, primary_key=True)  # 成分股票代码
    l3_code = Column(String, primary_key=True)  # 所属申万三级行业代码（如 850531.SI）
    in_date = Column(Date, primary_key=True)  # 纳入该三级行业日期（同股票同行业可多次进出）
    l1_code = Column(String)
    l1_name = Column(String)
    l2_code = Column(String, index=True)
    l2_name = Column(String)
    l3_name = Column(String)
    name = Column(String)  # 成分股票名称（API 返回当前快照）
    out_date = Column(Date)  # 剔除日期，NULL=当前有效
    is_new = Column(String(1))  # 是否最新 Y/N
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class StockNameHistory(Base):
    """股票名称变更历史（DATA-04 L3，对应 Tushare namechange 接口）。

    A 股 ST/*ST 等特别处理状态体现在股票名称上，而 ``stock_basic.name`` 仅保留当前快照。
    DATA-04 L3 引入本表记录每股历次名称生效区间（start_date/end_date），支持 as-of
    查询（start_date <= as_of AND (end_date IS NULL OR end_date > as_of)）还原历史时点
    ST 状态，消除回测引用当前名称引入的前视偏差。

    主键 (ts_code, start_date)：每股每个名称生效起始日唯一；pending 记录 end_date 为 NULL
    （当前生效）。change_reason 为 Tushare 变更原因文本（如 ST/*ST/撤销ST/改名）。
    """

    __tablename__ = "stock_name_history"
    ts_code = Column(String, primary_key=True)  # TS 代码
    start_date = Column(Date, primary_key=True)  # 名称生效开始日期
    name = Column(String)  # 该区间证券名称（含 ST/*ST 前缀）
    end_date = Column(Date)  # 名称生效结束日期，NULL=当前生效
    ann_date = Column(Date)  # 公告日期
    change_reason = Column(String)  # 变更原因
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class Repurchase(Base):
    __tablename__ = "repurchase"
    ts_code = Column(String, primary_key=True)
    ann_date = Column(Date, primary_key=True, index=True)
    end_date = Column(Date)
    proc = Column(String)
    exp_date = Column(Date)
    # 保持 bigint：Tushare repurchase（股票回购）的 vol 为「回购数量」，单位「股」、
    # 股数为整数语义（非「手」），不存在小数手截断问题。
    vol = Column(BigInteger)
    amount = Column(Numeric(20, 4))
    high_limit = Column(Numeric(12, 4))
    low_limit = Column(Numeric(12, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class Dividend(Base):
    __tablename__ = "dividend"
    ts_code = Column(String, primary_key=True)
    end_date = Column(Date, primary_key=True)
    ann_date = Column(Date, primary_key=True, index=True)
    div_proc = Column(String)
    stk_div = Column(Numeric(12, 4))
    stk_bo_rate = Column(Numeric(12, 4))
    stk_co_rate = Column(Numeric(12, 4))
    cash_div = Column(Numeric(12, 4))
    cash_div_tax = Column(Numeric(12, 4))
    record_date = Column(Date)
    ex_date = Column(Date)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class StockSyncStatus(Base):
    __tablename__ = "stock_sync_status"
    ts_code = Column(String, primary_key=True)
    step4_completed_at = Column(DateTime(timezone=False))
    sync_version = Column(Integer, server_default=text("1"), default=1)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class SyncEmptyDay(Base):
    """稀疏表"已核实合法为空"的交易日登记（review09-24 dim05 MAJOR-03）。

    PK ``(table_name, trade_date)``。仅在同步侧确认该表该日**成功 fetch 且结果为空**
    （``result_status == SYNC_RESULT_EMPTY``，排除抓取/落库失败与无权限跳过）时写入，
    供质量评分把"已尝试且合法为空"与"从未尝试的真实缺口"区分开，避免 dense 表已完整
    仍因个别稀疏空表反复重同步。区别于旧实现的"已尝试水位"（存于 ``app_state`` 键
    ``sync_attempted_upto:<table>`` 的单点高水位）：此表按 (表, 日) 精确登记。
    """

    __tablename__ = "sync_empty_days"
    table_name = Column(String, primary_key=True)
    trade_date = Column(Date, primary_key=True)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class FinaAudit(Base):
    __tablename__ = "fina_audit"
    ts_code = Column(String, primary_key=True)
    end_date = Column(Date, primary_key=True)
    ann_date = Column(Date)
    audit_result = Column(String)
    audit_sign = Column(String)
    audit_fees = Column(Numeric(20, 4))
    audit_agency = Column(String)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class MacroEconomy(Base):
    __tablename__ = "macro_economy"
    period = Column(Date, primary_key=True, info={"i18n": "col_end_date"})  # 非 col_<列名> 例外（OSS-01）
    publish_date = Column(Date, index=True)
    # R003-D03-01：月度指标错峰发布（CPI/PPI 次月 9-12 日、M2 次月 10-15 日），同步侧按
    # m2/cpi/ppi 各自水位取数后 how="outer" 合并，滞后指标所在月的行在合并结果里是 NaN。
    # 全额列声明 null_protected，使 UPSERT 更新分支走 coalesce(EXCLUDED, table)：本轮未取到的
    # 指标不再把既有非空值抹成 NULL（R21/R22）。info 不进入 DDL，无需 Alembic 迁移。
    m2 = Column(Numeric(20, 4), info={"null_protected": True})
    m2_yoy = Column(Numeric(12, 4), info={"null_protected": True})
    m1 = Column(Numeric(20, 4), info={"null_protected": True})
    m1_yoy = Column(Numeric(12, 4), info={"null_protected": True})
    m0 = Column(Numeric(20, 4), info={"null_protected": True})
    m0_yoy = Column(Numeric(12, 4), info={"null_protected": True})
    cpi = Column(Numeric(12, 4), info={"null_protected": True})
    ppi = Column(Numeric(12, 4), info={"null_protected": True})
    # Phase 2D §3.2.6：cn_gdp 全链路补全（8 个 GDP 字段）
    gdp = Column(Numeric(20, 4), info={"null_protected": True})
    gdp_yoy = Column(Numeric(12, 4), info={"null_protected": True})
    pi = Column(Numeric(20, 4), info={"null_protected": True})
    pi_yoy = Column(Numeric(12, 4), info={"null_protected": True})
    si = Column(Numeric(20, 4), info={"null_protected": True})
    si_yoy = Column(Numeric(12, 4), info={"null_protected": True})
    ti = Column(Numeric(20, 4), info={"null_protected": True})
    ti_yoy = Column(Numeric(12, 4), info={"null_protected": True})
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))


class ShiborDaily(Base):
    # R17：原列名 date/on 为 SQL 保留字，1w-1y 数字开头；迁移 0015 后属性名与列名一致。
    __tablename__ = "shibor_daily"
    record_date = Column(Date, primary_key=True, info={"i18n": "col_trade_date"})  # 非 col_<列名> 例外（OSS-01）
    on_rate = Column(Numeric(12, 4), info={"i18n": "col_on"})  # 非 col_<列名> 例外（OSS-01）
    week_1 = Column(Numeric(12, 4), info={"i18n": "col_1w"})  # 非 col_<列名> 例外（OSS-01）
    week_2 = Column(Numeric(12, 4), info={"i18n": "col_2w"})  # 非 col_<列名> 例外（OSS-01）
    month_1 = Column(Numeric(12, 4), info={"i18n": "col_1m"})  # 非 col_<列名> 例外（OSS-01）
    month_3 = Column(Numeric(12, 4), info={"i18n": "col_3m"})  # 非 col_<列名> 例外（OSS-01）
    month_6 = Column(Numeric(12, 4), info={"i18n": "col_6m"})  # 非 col_<列名> 例外（OSS-01）
    month_9 = Column(Numeric(12, 4), info={"i18n": "col_9m"})  # 非 col_<列名> 例外（OSS-01）
    year_1 = Column(Numeric(12, 4), info={"i18n": "col_1y"})  # 非 col_<列名> 例外（OSS-01）
    # Phase 3G §4.3.4：LPR 数据（shibor_lpr API 返回，与 shibor 同表按 record_date 合并）
    lpr_1y = Column(Numeric(12, 4))
    lpr_5y = Column(Numeric(12, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class Express(Base):
    """业绩快报（Phase 3G §4.3.4）。

    Tushare ``express`` API 返回，早于正式财报 30-60 天公告，
    AI 可提前反应业绩拐点。表名 ``express`` 非SQL保留字，但注释说明语义（R17）。
    """

    __tablename__ = "express"
    ts_code = Column(String, primary_key=True)
    end_date = Column(Date, primary_key=True)
    ann_date = Column(Date, primary_key=True, index=True)
    type = Column(String)
    revenue = Column(Numeric(20, 4))
    n_income = Column(Numeric(20, 4))
    total_profit = Column(Numeric(20, 4))
    yoy_sales = Column(Numeric(12, 4))
    yoy_profit = Column(Numeric(12, 4))
    yoy_dedu_np = Column(Numeric(12, 4))
    deduct_profit = Column(Numeric(20, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class StkHoldernumber(Base):
    __tablename__ = "stk_holdernumber"
    ts_code = Column(String, primary_key=True)
    end_date = Column(Date, primary_key=True, index=True)
    ann_date = Column(Date)
    holder_num = Column(BigInteger)
    # info={"computed": True} 标记派生列：由 _calculate_holder_changes 的 SQL LAG() 计算，
    # 不由 Tushare API 提供。get_model_columns 自动排除，避免 _save_upsert 触发
    # "Missing columns" 误报警告，并防止 UPSERT 冲突时用 None 覆盖已计算的值。
    holder_num_change = Column(BigInteger, info={"computed": True})
    holder_num_ratio = Column(Numeric(12, 4), info={"computed": True})
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class Top10Holders(Base):
    __tablename__ = "top10_holders"
    ts_code = Column(String, primary_key=True)
    end_date = Column(Date, primary_key=True)
    ann_date = Column(Date)
    holder_name = Column(String, primary_key=True, index=True, nullable=False)
    hold_amount = Column(BigInteger)
    hold_ratio = Column(Numeric(12, 4))
    hold_float_ratio = Column(Numeric(12, 4))
    hold_change = Column(BigInteger)
    holder_type = Column(String)
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class IndexWeight(Base):
    __tablename__ = "index_weight"
    index_code = Column(String, primary_key=True)
    con_code = Column(String, primary_key=True, info={"i18n": "col_ts_code"})  # 非 col_<列名> 例外（OSS-01）
    trade_date = Column(Date, primary_key=True, index=True)
    weight = Column(Numeric(12, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class MoneyflowHsgt(Base):
    __tablename__ = "moneyflow_hsgt"
    trade_date = Column(Date, primary_key=True)
    ggt_ss = Column(Numeric(20, 4))
    ggt_sz = Column(Numeric(20, 4))
    hgt = Column(Numeric(20, 4), info={"i18n": "col_hgt_north_money"})  # 非 col_<列名> 例外（OSS-01）
    sgt = Column(Numeric(20, 4), info={"i18n": "col_sgt_north_money"})  # 非 col_<列名> 例外（OSS-01）
    north_money = Column(Numeric(20, 4))
    south_money = Column(Numeric(20, 4))
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"))
    created_at = Column(DateTime(timezone=False), server_default=text("now()"))


class TaskHistory(Base):
    __tablename__ = "task_history"
    id = Column(String, primary_key=True)
    name = Column(String, nullable=False)
    task_type = Column(String, nullable=False)
    status = Column(String, nullable=False)
    progress = Column(Numeric(5, 2), server_default=text("0"), default=0)
    description = Column(String)
    error = Column(String)
    result = Column(String)
    created_at = Column(DateTime(timezone=False), server_default=text("now()"), nullable=False, index=True)
    started_at = Column(DateTime(timezone=False))
    completed_at = Column(DateTime(timezone=False))

    # LIFE-01: 崩溃后重试信息。unique_key 供重推去重复用；factory_key + retry_kwargs
    # 供重启后回填可重建工厂。
    unique_key = Column(String, nullable=True)
    factory_key = Column(String, nullable=True)
    retry_kwargs = Column(String, nullable=True)

    # LIFE-02: 持久化单调序号，配合 INSERT ... ON CONFLICT ... WHERE persist_seq < EXCLUDED
    # 守卫，使乱序到达的旧快照不会覆盖更新的终态写入。default 0 兼容存量行。
    persist_seq = Column(Integer, server_default="0", nullable=False, default=0)

    __table_args__ = (
        Index("idx_task_history_status_created", "status", "created_at"),
        Index("idx_task_history_completed", "completed_at"),
    )


class AppState(Base):
    # R17：原列名 key/value 为 SQL 保留字；迁移 0015 后属性名与列名一致。
    __tablename__ = "app_state"

    config_key = Column(String, primary_key=True, info={"i18n": "col_key"})  # 非 col_<列名> 例外（OSS-01）
    config_value = Column(String, nullable=False, info={"i18n": "col_value"})  # 非 col_<列名> 例外（OSS-01）
    updated_at = Column(DateTime(timezone=False), server_default=text("now()"), onupdate=text("now()"))


class BacktestResultModel(Base):
    __tablename__ = "backtest_results"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    run_id = Column(String(16), unique=True, nullable=False)
    strategy_name = Column(String, nullable=False)
    params_snapshot = Column(JSONB)

    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    initial_capital = Column(Numeric(20, 4))

    total_return = Column(Numeric(12, 6))
    annualized_return = Column(Numeric(12, 6))
    sharpe_ratio = Column(Numeric(12, 6))
    max_drawdown = Column(Numeric(12, 6))
    calmar_ratio = Column(Numeric(12, 6))
    ic_mean = Column(Numeric(12, 6))
    ic_ir = Column(Numeric(12, 6))
    win_rate = Column(Numeric(8, 4))
    profit_factor = Column(Numeric(12, 6))
    total_trades = Column(Integer)
    volatility = Column(Numeric(12, 6))
    information_ratio = Column(Numeric(12, 6))
    tracking_error = Column(Numeric(12, 6))

    nav_curve_json = Column(JSONB)
    trades_json = Column(JSONB)
    period_stats_json = Column(JSONB)

    execution_price = Column(String(20))
    allow_limit_up_buy = Column(Boolean)
    allow_limit_down_sell = Column(Boolean)
    slippage_model = Column(String(20))
    app_version = Column(String(32))

    # BT-03: 可信度元数据与完整配置快照（JSONB，一次容纳，避免每加一种告警就迁移）。
    quality_json = Column(JSONB)
    config_json = Column(JSONB)

    # 历史 ``executed_at`` 为 timestamp without time zone（会话时区的墙钟，绝对时刻不可证）。
    # P1-04：新增 ``executed_at_utc`` 持久化可验证的绝对执行时点（timestamptz）；
    # 存量行保持 NULL = 时区不可证（未知，不回填、不按 UTC 猜测，R21/R24），
    # 新行由 DB ``now()`` 写入绝对时刻（不受客户端会话时区影响）。
    executed_at = Column(DateTime(timezone=False), server_default=text("now()"))
    executed_at_utc = Column(DateTime(timezone=True), server_default=text("now()"))
    duration_ms = Column(Integer)

    __table_args__ = (
        Index("ix_backtest_results_strategy", "strategy_name"),
        Index("ix_backtest_results_date", "executed_at"),
    )


class Watchlist(Base):
    """关注列表（FR-UX-004, Task 4.2 / RV-05）。

    用户从选股结果/详情对话框加入关注的股票，按 ts_code 唯一去重（upsert）。
    note 字段存用户备注（R17: note 非 SQL 保留字，安全）。
    added_trade_date/added_price 为加入时的观察起点（RV-05）：加入关注时一次性
    写入（IS NULL 守卫，之后只读），让「关注以来收益」成为确定计算。added_price
    存复权基准乘积 ``close × adj_factor``（复权因子是乘子，与
    utils/qfq.py:qfq_ratio_expr 及 review_manager._qfq_return_pct 的乘积口径一致）：
    消费方按 ``(close_t × adj_t) / added_price − 1`` 计算复权收益；adj 缺失/为 0
    时 price 为 NULL（R21 不伪造，避免与未来复权价不可比）。列宽 Numeric(24, 6)
    用于容纳乘积量级（daily_quotes.adj_factor 为 Numeric(20, 12)，脏因子可使乘积
    远超价格量级），见 alembic 0044。
    """

    __tablename__ = "watchlist"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    ts_code = Column(String, nullable=False, unique=True)
    stock_name = Column(String)
    added_at = Column(DateTime(timezone=False), server_default=text("now()"))
    note = Column(String)
    added_trade_date = Column(Date)
    added_price = Column(Numeric(24, 6))


class AiInvocation(Base):
    """统一模型调度调用记录（S3，ADR-0014 §9.2/§10）。

    三表账本之首：一次场景调用的预算与归属事实源。``reservations`` JSONB 为
    预算持久事实源（§9.2，追加唯一 reservation_id）；owner 三元组
    (owner_session_id, owner_epoch, owner_lease_expires_at) 支撑跨暂停恢复（§9.2）。
    无 FK 约束（D1）：与 ai_attempt 逻辑关联，避免锁级联；锁序
    「advisory 月锁 → invocation FOR UPDATE → attempt → 月汇总」。
    """

    __tablename__ = "ai_invocation"

    invocation_id = Column(String, primary_key=True)
    scenario_id = Column(String, nullable=False)
    trigger = Column(String, nullable=False)
    run_id = Column(String)
    budget_policy_snapshot = Column(JSONB(none_as_null=True))
    reservations = Column(JSONB(none_as_null=True), nullable=False, server_default=text("'[]'::jsonb"))
    candidate_decisions = Column(JSONB(none_as_null=True), server_default=text("'[]'::jsonb"))
    owner_session_id = Column(String, nullable=False)
    owner_epoch = Column(Integer, nullable=False)
    owner_lease_expires_at = Column(DateTime(timezone=False), nullable=False)
    test_operation_id = Column(String)
    draft_fingerprint = Column(String)
    created_at = Column(DateTime(timezone=False), server_default=text("(now() AT TIME ZONE 'UTC')"), nullable=False)
    updated_at = Column(DateTime(timezone=False), server_default=text("(now() AT TIME ZONE 'UTC')"), nullable=False)

    __table_args__ = (
        Index("idx_ai_invocation_owner_lease", "owner_session_id", "owner_lease_expires_at"),
        Index("idx_ai_invocation_scenario_created", "scenario_id", "created_at"),
    )


class AiAttempt(Base):
    """单次尝试账目（S3，ADR-0014 §6.1/§10）。

    五字段用量归一化（§9.1）+ encoder_input_tokens/text_count（本地 GGUF 侧）；
    ``usage_status`` ∈ reported|estimated|unavailable（缺失不伪装，R21）；
    金额 NUMERIC(24,8) 十进制字符串口径（§10）；迟到差额按
    usage_revision/accounted_usage_revision 幂等整体推进（revision 为 R22 水位语义）。
    """

    __tablename__ = "ai_attempt"

    attempt_id = Column(String, primary_key=True)
    invocation_id = Column(String, nullable=False)
    task_id = Column(String, nullable=False)
    candidate_index = Column(Integer, nullable=False)
    retry_index = Column(Integer, nullable=False)
    # 连接快照（§10）：写账时冻结，不随配置后续修订漂移
    connection_id = Column(String, nullable=False)
    connection_revision = Column(Integer, nullable=False)
    adapter_kind = Column(String, nullable=False)
    configured_model = Column(String, nullable=False)
    actual_model = Column(String)
    security_revision = Column(Integer, nullable=False)
    reservation_id = Column(String)
    status = Column(String, nullable=False)
    error_code = Column(String)
    # 显式登记 i18n（S3）：locales 已有 col_duration_ms（公共语义），按
    # TestNoPhantomDerivedTranslations 契约新增列须走显式通道，禁止静默派生
    duration_ms = Column(Double, info={"i18n": "col_duration_ms"})
    input_total_tokens = Column(Integer)
    uncached_input_tokens = Column(Integer)
    cache_read_tokens = Column(Integer)
    cache_write_tokens = Column(Integer)
    output_tokens = Column(Integer)
    encoder_input_tokens = Column(Integer)
    text_count = Column(Integer)
    usage_status = Column(String, nullable=False, server_default=text("'unavailable'"))
    usage_revision = Column(Integer, nullable=False, server_default=text("0"))
    accounted_usage_revision = Column(Integer, nullable=False, server_default=text("0"))
    usage_fingerprint = Column(String)
    usage_window_expires_at = Column(DateTime(timezone=False))
    usage_window_closed_at = Column(DateTime(timezone=False))
    cost_cny = Column(Numeric(24, 8))
    created_at = Column(DateTime(timezone=False), server_default=text("(now() AT TIME ZONE 'UTC')"), nullable=False)
    updated_at = Column(DateTime(timezone=False), server_default=text("(now() AT TIME ZONE 'UTC')"), nullable=False)

    __table_args__ = (
        Index("idx_ai_attempt_invocation", "invocation_id"),
        Index("idx_ai_attempt_connection_created", "connection_id", "created_at"),
        Index("idx_ai_attempt_window_expiry", "usage_window_expires_at"),
    )


class AiUsageMonthly(Base):
    """月度用量汇总（S3，ADR-0014 §10）：两 scope（scenario/connection）不相加。

    主键 (month, aggregation_scope, grouping_key)；month 为 Asia/Shanghai 归属月。
    ``last_usage_revision`` 为 R22 水位（GREATEST 单调），金额按差额累加。
    """

    __tablename__ = "ai_usage_monthly"

    month = Column(String(6), primary_key=True)
    aggregation_scope = Column(String(16), primary_key=True)
    grouping_key = Column(String, primary_key=True)
    scenario_id = Column(String)
    trigger = Column(String)
    task_id = Column(String)
    connection_id = Column(String)
    invocation_count = Column(Integer, nullable=False, server_default=text("0"))
    attempt_count = Column(Integer, nullable=False, server_default=text("0"))
    succeeded_count = Column(Integer, nullable=False, server_default=text("0"))
    cost_cny = Column(Numeric(24, 8), nullable=False, server_default=text("0"))
    last_usage_revision = Column(Integer, nullable=False, server_default=text("0"))
    created_at = Column(DateTime(timezone=False), server_default=text("(now() AT TIME ZONE 'UTC')"), nullable=False)
    updated_at = Column(DateTime(timezone=False), server_default=text("(now() AT TIME ZONE 'UTC')"), nullable=False)


# ---------------------------------------------------------------------------
# Agent 运行时应用表（任务 C-01；物理契约正本 = Agent 详细设计 §9.2—§9.11）
#
# 建表原则（§9.1）：全部 session/execution/round 引用设 FK RESTRICT；复合 FK 携
# user_scope（§9.2「凡引用表可跨用户域」）；ID 列 TEXT、digest 列 CHAR(64)、
# 状态 TEXT+CHECK 枚举；时间列 TIMESTAMPTZ（设计正本 §9.2，与既有 ai_* 表的
# timezone=False 惯例不同——新表按设计正本）。密钥/连接URL/Flet对象/Engine/
# 隐藏推理不落任何 Agent 表（§9.1.4）。
#
# 待冻结枚举说明（不臆造合同）：delivery_state / consumption_state / io_state /
# payload_kind / command_kind / decision_kind / marker_kind / relation_kind /
# native_state / stop_reason / source_available_state / cleanup phase 的 wire
# 值未在设计 §4.4/§5.1 冻结，本版仅 TEXT NOT NULL 不加值域 CHECK，待 C-02/C-03
# 在 core/agent_types.py 冻结枚举后补 CHECK。
# ---------------------------------------------------------------------------


def _agent_common_columns() -> tuple[Column[Any], ...]:
    """§9.2 共用列：每表独立实例（不可跨表共享 Column 对象）。"""

    return (
        Column("user_scope", Text, nullable=False),
        Column("schema_version", SmallInteger, nullable=False, server_default=text("1")),
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
        Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
        Column("revision", BigInteger, nullable=False, server_default=text("1")),
    )


def _agent_common_checks() -> tuple[CheckConstraint, CheckConstraint]:
    """§9.2 共用 CHECK：结构版只接受已支持版本（当前 1）；revision 起点 1。

    显式名不带表前缀，由 metadata naming convention 渲染为
    ``ck_<table>_<name>``（与 ck_stock_basic_valid_ts_code_format 同惯例）。
    """

    return (
        CheckConstraint("schema_version = 1", name="schema_version"),
        CheckConstraint("revision >= 1", name="revision"),
    )


#: 建表顺序（无 use_alter FK 依赖序，供迁移与测试断言使用）。
AGENT_RUNTIME_TABLE_ORDER: tuple[str, ...] = (
    "agent_session",
    "agent_execution",
    "agent_asset_version",
    "agent_round",
    "agent_message",
    "agent_artifact",
    "agent_command",
    "agent_operation",
    "agent_decision",
    "agent_body_payload",
    "agent_source_link",
    "agent_resource_slot",
    "agent_read_mark",
    "agent_cleanup_job",
)


class AgentSession(Base):
    """研究会话（§9.3）：目录元数据/草稿 CAS/聊天分支来源；不迁 workflow/批准。

    draft_transfer_ref 指向原转移 fence 命令（循环 FK 延后创建，RESTRICT）；
    draft_payload 清理后置 NULL，无凭据/有效批准/额外源副本；cleaned_at 表示
    正文清理完成、保不可复活身份。索引：目录序 (user_scope, pinned DESC,
    updated_at DESC, session_id) 与归档筛选。
    """

    __tablename__ = "agent_session"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    session_id = Column(Text, primary_key=True)
    title = Column(Text, nullable=False)
    title_user_set = Column(Boolean, nullable=False, server_default=text("false"))
    pinned = Column(Boolean, nullable=False, server_default=text("false"))
    archived = Column(Boolean, nullable=False, server_default=text("false"))
    draft_revision = Column(BigInteger, nullable=False, server_default=text("1"))
    draft_payload = Column(JSONB(none_as_null=True))
    draft_transfer_ref = Column(Text)
    causal_head_ref = Column(Text)
    source_module = Column(Text)
    origin_ref = Column(Text)
    parent_session_id = Column(Text)
    branch_metadata = Column(JSONB(none_as_null=True))
    event_seq = Column(BigInteger, nullable=False, server_default=text("0"))
    cleaned_at = Column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("user_scope", "session_id", name="agent_session_user_scope_session_id"),
        ForeignKeyConstraint(
            ["user_scope", "parent_session_id"],
            ["agent_session.user_scope", "agent_session.session_id"],
            ondelete="RESTRICT",
            name="fk_agent_session_parent",
        ),
        ForeignKeyConstraint(
            ["user_scope", "draft_transfer_ref"],
            ["agent_command.user_scope", "agent_command.command_record_id"],
            ondelete="RESTRICT",
            use_alter=True,
            name="fk_agent_session_draft_transfer",
        ),
        CheckConstraint("draft_revision >= 1", name="draft_revision"),
        CheckConstraint("event_seq >= 0", name="event_seq"),
        *_agent_common_checks(),
        Index(
            "idx_agent_session_directory",
            "user_scope",
            text("pinned DESC"),
            text("updated_at DESC"),
            "session_id",
        ),
        Index("idx_agent_session_archived", "user_scope", "archived"),
    )


class AgentExecution(Base):
    """研究执行（§9.4）：root/leaf/comparison_lane 三类稳定身份；一层主子。

    根意图键 (user_scope, source_module, business_request_id) 在根/比较路上
    部分唯一；叶必须为 NULL（由父输入引用）。current_round_id 循环 FK 延后创建
    （不级联删）。累计计数跨轮不清零；active_ms 有未关闭区间时仅为下界。
    """

    __tablename__ = "agent_execution"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    execution_id = Column(Text, primary_key=True)
    session_id = Column(Text, nullable=False)
    execution_kind = Column(Text, nullable=False)
    source_module = Column(Text)
    business_request_id = Column(Text)
    intent_digest = Column(CHAR(64))
    parent_execution_id = Column(Text)
    node_id = Column(Text, nullable=False)
    comparison_group_ref = Column(Text)
    comparison_lane_ref = Column(Text)
    current_round_id = Column(Text)
    display_state = Column(Text, nullable=False)
    goal_coverage = Column(Text, nullable=False)
    owner_epoch = Column(BigInteger, nullable=False, server_default=text("1"))
    dispatch_closed = Column(Boolean, nullable=False, server_default=text("false"))
    deletion_fenced = Column(Boolean, nullable=False, server_default=text("false"))
    model_attempt_count = Column(BigInteger, nullable=False, server_default=text("0"))
    tool_call_count = Column(BigInteger, nullable=False, server_default=text("0"))
    active_ms = Column(BigInteger, nullable=False, server_default=text("0"))
    event_seq = Column(BigInteger, nullable=False, server_default=text("0"))
    last_verified_at = Column(DateTime(timezone=True))
    ended_at = Column(DateTime(timezone=True))
    unknown_refs = Column(JSONB(none_as_null=True))
    __table_args__ = (
        UniqueConstraint("user_scope", "execution_id", name="agent_execution_user_scope_execution_id"),
        ForeignKeyConstraint(
            ["user_scope", "session_id"],
            ["agent_session.user_scope", "agent_session.session_id"],
            ondelete="RESTRICT",
            name="fk_agent_execution_session",
        ),
        ForeignKeyConstraint(
            ["user_scope", "parent_execution_id"],
            ["agent_execution.user_scope", "agent_execution.execution_id"],
            ondelete="RESTRICT",
            name="fk_agent_execution_parent",
        ),
        ForeignKeyConstraint(
            ["user_scope", "current_round_id"],
            ["agent_round.user_scope", "agent_round.round_id"],
            ondelete="RESTRICT",
            use_alter=True,
            name="fk_agent_execution_current_round",
        ),
        CheckConstraint("execution_kind IN ('root', 'leaf', 'comparison_lane')", name="kind"),
        CheckConstraint(
            "display_state IN ("
            "'queued','running','waiting_dependency','waiting_user','pausing','paused',"
            "'ending','unknown','ended','failed','complete','partial','planned','withdrawn',"
            "'closed_unknown')",
            name="display_state",
        ),
        CheckConstraint("goal_coverage IN ('full', 'partial', 'none', 'unknown')", name="goal_coverage"),
        CheckConstraint(
            "(execution_kind = 'leaf' AND source_module IS NULL AND business_request_id IS NULL) "
            "OR (execution_kind IN ('root', 'comparison_lane') "
            "AND source_module IS NOT NULL AND business_request_id IS NOT NULL)",
            name="intent_keys",
        ),
        CheckConstraint(
            "parent_execution_id IS NULL OR parent_execution_id <> execution_id",
            name="no_self_parent",
        ),
        CheckConstraint(
            "model_attempt_count >= 0 AND tool_call_count >= 0 AND active_ms >= 0",
            name="counters_nonneg",
        ),
        CheckConstraint("event_seq >= 0", name="event_seq"),
        *_agent_common_checks(),
        Index(
            "idx_agent_execution_intent_key",
            "user_scope",
            "source_module",
            "business_request_id",
            unique=True,
            postgresql_where=text("execution_kind IN ('root', 'comparison_lane')"),
        ),
        Index(
            "idx_agent_execution_parent_node",
            "parent_execution_id",
            "node_id",
            unique=True,
            postgresql_where=text("parent_execution_id IS NOT NULL"),
        ),
        Index("idx_agent_execution_session_recent", "session_id", text("updated_at DESC")),
        Index("idx_agent_execution_display_owner", "display_state", "owner_epoch"),
        Index("idx_agent_execution_parent", "parent_execution_id"),
        Index("idx_agent_execution_comparison_group", "comparison_group_ref"),
    )


class AgentAssetVersion(Base):
    """受管资产版本（§9.10）：source/skill/role/prompt 等冻结快照，非第二设置库。

    body_text/body_ref 互斥；普通草稿只存引用，已选内容表示在此受管。获准清理
    后 display_name 换固定 tombstone、digest 换 tombstone 摘要、私人 origin 清除。
    """

    __tablename__ = "agent_asset_version"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    asset_id = Column(Text, primary_key=True)
    asset_version = Column(Text, primary_key=True)
    asset_kind = Column(Text, nullable=False)
    display_name = Column(Text, nullable=False)
    digest = Column(CHAR(64), nullable=False)
    origin_ref = Column(Text)
    metadata_payload = Column(JSONB(none_as_null=True))
    body_text = Column(Text)
    body_ref = Column(Text)
    read_state = Column(Text, nullable=False)
    verification_state = Column(Text, nullable=False)
    available_at = Column(DateTime(timezone=True))
    disabled_at = Column(DateTime(timezone=True))
    cleaned_at = Column(DateTime(timezone=True))
    disabled_revision = Column(BigInteger, nullable=False, server_default=text("0"))
    tombstoned = Column(Boolean, nullable=False, server_default=text("false"))
    __table_args__ = (
        UniqueConstraint("user_scope", "asset_id", "asset_version", name="agent_asset_version_user_scope_version"),
        ForeignKeyConstraint(
            ["user_scope", "body_ref"],
            ["agent_body_payload.user_scope", "agent_body_payload.body_ref"],
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
            name="fk_agent_asset_version_body",
        ),
        CheckConstraint(
            "asset_kind IN ('source', 'skill', 'role', 'prompt', 'mcp_schema', "
            "'plan', 'comparison_manifest', 'summary')",
            name="kind",
        ),
        CheckConstraint(
            "read_state IN ('unread', 'ready', 'partial', 'unavailable', 'disabled', 'unknown')",
            name="read_state",
        ),
        CheckConstraint(
            "verification_state IN ('program_verified', 'partial_verified', 'human_verified', "
            "'unverified', 'unknown', 'source_unavailable')",
            name="verification_state",
        ),
        CheckConstraint("body_text IS NULL OR body_ref IS NULL", name="body_exclusive"),
        CheckConstraint("disabled_revision >= 0", name="disabled_revision"),
        *_agent_common_checks(),
        Index("idx_agent_asset_version_disabled", "tombstoned", postgresql_where=text("tombstoned")),
        Index("idx_agent_asset_version_asset", "asset_id"),
    )


class AgentRound(Base):
    """研究轮次（§9.5）：每新轮新身份，每轮独立 workflow；不能更新旧轮覆盖历史。

    同一 execution 仅一有效运行轮（active_round 部分唯一）；plan_asset 复合 FK
    到 asset_version（plan 提案版本）。goal_coverage 初值 unknown；final_saved /
    convergence_confirmed 分别判断（工具成功/报告写完/计划 completed 不单独证明
    目标完成）。
    """

    __tablename__ = "agent_round"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    round_id = Column(Text, primary_key=True)
    execution_id = Column(Text, nullable=False)
    round_number = Column(BigInteger, nullable=False)
    workflow_id = Column(Text, nullable=False)
    workflow_code_version = Column(Text, nullable=False)
    run_epoch = Column(BigInteger, nullable=False)
    previous_round_id = Column(Text)
    input_revision = Column(BigInteger, nullable=False)
    plan_revision = Column(BigInteger, nullable=False)
    frozen_manifest = Column(JSONB(none_as_null=True))
    actual_input = Column(JSONB(none_as_null=True))
    frozen_digest = Column(CHAR(64))
    actual_digest = Column(CHAR(64))
    plan_asset_id = Column(Text)
    plan_asset_version = Column(Text)
    model_binding = Column(JSONB(none_as_null=True))
    native_state = Column(Text)
    stop_reason = Column(Text)
    goal_coverage = Column(Text, nullable=False, server_default=text("'unknown'"))
    final_saved = Column(Boolean, nullable=False, server_default=text("false"))
    convergence_confirmed = Column(Boolean, nullable=False, server_default=text("false"))
    active_round = Column(Boolean, nullable=False, server_default=text("false"))
    last_verified_at = Column(DateTime(timezone=True))
    ended_at = Column(DateTime(timezone=True))
    sdk_history_ref = Column(Text)
    __table_args__ = (
        UniqueConstraint("user_scope", "round_id", name="agent_round_user_scope_round_id"),
        UniqueConstraint("execution_id", "round_number", name="agent_round_execution_round_number"),
        UniqueConstraint("workflow_id", name="agent_round_workflow_id"),
        ForeignKeyConstraint(
            ["user_scope", "execution_id"],
            ["agent_execution.user_scope", "agent_execution.execution_id"],
            ondelete="RESTRICT",
            name="fk_agent_round_execution",
        ),
        ForeignKeyConstraint(
            ["user_scope", "previous_round_id"],
            ["agent_round.user_scope", "agent_round.round_id"],
            ondelete="RESTRICT",
            name="fk_agent_round_previous",
        ),
        ForeignKeyConstraint(
            ["user_scope", "plan_asset_id", "plan_asset_version"],
            ["agent_asset_version.user_scope", "agent_asset_version.asset_id", "agent_asset_version.asset_version"],
            ondelete="RESTRICT",
            name="fk_agent_round_plan_asset",
        ),
        CheckConstraint("round_number >= 1", name="number"),
        CheckConstraint("input_revision >= 1 AND plan_revision >= 1", name="revisions"),
        CheckConstraint("goal_coverage IN ('full', 'partial', 'none', 'unknown')", name="goal_coverage"),
        CheckConstraint(
            "previous_round_id IS NULL OR previous_round_id <> round_id",
            name="no_self_previous",
        ),
        CheckConstraint("(plan_asset_id IS NULL) = (plan_asset_version IS NULL)", name="plan_asset_pair"),
        *_agent_common_checks(),
        Index("idx_agent_round_active", "execution_id", unique=True, postgresql_where=text("active_round")),
    )


class AgentMessage(Base):
    """公开消息与可靠事件统一存储（§9.6）：不另建第二事件推进器。

    event_id 由准确 execution/round/node/原生事件 ID 规范组合生成；
    UNIQUE(session_id, event_id) 去重。纯 session 事件 execution/round/seq 可空，
    执行事件必须同时有。body_text/body_ref 互斥（body_ref 复合 FK 携 user_scope
    到 agent_body_payload，循环 FK 可延迟）。search_text 仅可读公开文本，清理时
    同步删除；GIN 表达式索引覆盖完整已保存公开正文（含尾词）。
    """

    __tablename__ = "agent_message"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    message_id = Column(Text, primary_key=True)
    session_id = Column(Text, nullable=False)
    execution_id = Column(Text)
    round_id = Column(Text)
    node_id = Column(Text)
    event_id = Column(Text, nullable=False)
    session_seq = Column(BigInteger, nullable=False)
    execution_seq = Column(BigInteger)
    event_kind = Column(Text, nullable=False)
    payload_kind = Column(Text, nullable=False)
    subject_id = Column(Text, nullable=False)
    subject_revision = Column(BigInteger, nullable=False)
    role = Column(Text)
    role_id = Column(Text)
    role_version = Column(Text)
    body_text = Column(Text)
    body_ref = Column(Text)
    #: 三表示分列（I76）：``body_text`` 为原值；``model_text`` 为模型可见投影；
    #: ``search_text`` 为公开导出/索引投影。模型与导出读取必须各用其投影，不得把
    #: 原值直接当投影；``body_untrusted`` 记录来源（True=外部不可信已中和，
    #: False=用户自述，NULL=旧行未记录，不臆断为可信）。
    model_text = Column(Text)
    body_untrusted = Column(Boolean)
    payload = Column(JSONB(none_as_null=True))
    input_revision = Column(BigInteger)
    occurred_at = Column(DateTime(timezone=True), nullable=False)
    committed_at = Column(DateTime(timezone=True), nullable=False)
    native_fact_ref = Column(Text)
    tool_call_id = Column(Text)
    search_text = Column(Text)
    __table_args__ = (
        UniqueConstraint("user_scope", "message_id", name="agent_message_user_scope_message_id"),
        UniqueConstraint("session_id", "event_id", name="agent_message_session_event"),
        UniqueConstraint("session_id", "session_seq", name="agent_message_session_seq"),
        ForeignKeyConstraint(
            ["user_scope", "session_id"],
            ["agent_session.user_scope", "agent_session.session_id"],
            ondelete="RESTRICT",
            name="fk_agent_message_session",
        ),
        ForeignKeyConstraint(
            ["user_scope", "execution_id"],
            ["agent_execution.user_scope", "agent_execution.execution_id"],
            ondelete="RESTRICT",
            name="fk_agent_message_execution",
        ),
        ForeignKeyConstraint(
            ["user_scope", "round_id"],
            ["agent_round.user_scope", "agent_round.round_id"],
            ondelete="RESTRICT",
            name="fk_agent_message_round",
        ),
        ForeignKeyConstraint(
            ["user_scope", "body_ref"],
            ["agent_body_payload.user_scope", "agent_body_payload.body_ref"],
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
            name="fk_agent_message_body",
        ),
        CheckConstraint(
            "event_kind IN ("
            "'session_changed','draft_saved','execution_accepted','input_bound',"
            "'execution_changed','node_changed','public_message_saved','source_read_saved',"
            "'source_disabled','tool_call_recorded','tool_result_saved','decision_required',"
            "'command_changed','artifact_saved','usage_changed','read_mark_saved',"
            "'cleanup_changed')",
            name="event_kind",
        ),
        CheckConstraint(
            "(execution_id IS NULL AND round_id IS NULL) OR (execution_id IS NOT NULL AND round_id IS NOT NULL)",
            name="execution_round_pair",
        ),
        CheckConstraint("(execution_id IS NULL) = (execution_seq IS NULL)", name="execution_seq_pair"),
        CheckConstraint("body_text IS NULL OR body_ref IS NULL", name="body_exclusive"),
        CheckConstraint(
            "role IS NULL OR role IN ('user', 'assistant', 'tool', 'public_status')",
            name="role",
        ),
        CheckConstraint("subject_revision >= 1", name="subject_revision"),
        CheckConstraint("session_seq >= 0", name="session_seq_nonneg"),
        CheckConstraint("input_revision IS NULL OR input_revision >= 1", name="input_revision"),
        *_agent_common_checks(),
        Index(
            "idx_agent_message_execution_seq",
            "execution_id",
            "execution_seq",
            unique=True,
            postgresql_where=text("execution_id IS NOT NULL"),
        ),
        Index("idx_agent_message_round", "round_id"),
        Index("idx_agent_message_node", "node_id"),
        Index(
            "idx_agent_message_search",
            text("to_tsvector('simple', search_text)"),
            postgresql_using="gin",
            postgresql_where=text("search_text IS NOT NULL"),
        ),
        # 2.81.0 历史召回下推（SearchableHistorySource）：命中扫描与上下文窗口都按
        # (用户域, 会话, 序号) 取公开投影行；部分索引只覆盖可召回语料。
        Index(
            "idx_agent_message_history_public",
            "user_scope",
            "session_id",
            "session_seq",
            postgresql_where=text("event_kind = 'public_message_saved' AND search_text IS NOT NULL"),
        ),
    )


class AgentArtifact(Base):
    """成果与计划版本（§9.7）：复合 PK 不原位覆盖；最终成功先保证完整 result 保存。

    result_payload 为 ResearchResult 结构/限制/证据及正文定位，不重复存 body；
    读取组合 body_text/body_ref 重建完整 ResearchResult。result_digest 活动期为
    原规范结果摘要，获准清理后换固定 tombstone 摘要（不因 NOT NULL 保旧正文 digest）。
    """

    __tablename__ = "agent_artifact"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    artifact_id = Column(Text, primary_key=True)
    artifact_version = Column(BigInteger, primary_key=True)
    session_id = Column(Text, nullable=False)
    execution_id = Column(Text, nullable=False)
    round_id = Column(Text, nullable=False)
    artifact_kind = Column(Text, nullable=False)
    input_revision = Column(BigInteger, nullable=False)
    actual_input_digest = Column(CHAR(64), nullable=False)
    actual_model_ref = Column(Text, nullable=False)
    summary = Column(Text)
    body_text = Column(Text)
    body_ref = Column(Text)
    result_payload = Column(JSONB(none_as_null=True))
    result_digest = Column(CHAR(64), nullable=False)
    source_available_state = Column(Text, nullable=False)
    published_at = Column(DateTime(timezone=True))
    cleaned_at = Column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("user_scope", "artifact_id", "artifact_version", name="agent_artifact_user_scope_version"),
        ForeignKeyConstraint(
            ["user_scope", "session_id"],
            ["agent_session.user_scope", "agent_session.session_id"],
            ondelete="RESTRICT",
            name="fk_agent_artifact_session",
        ),
        ForeignKeyConstraint(
            ["user_scope", "execution_id"],
            ["agent_execution.user_scope", "agent_execution.execution_id"],
            ondelete="RESTRICT",
            name="fk_agent_artifact_execution",
        ),
        ForeignKeyConstraint(
            ["user_scope", "round_id"],
            ["agent_round.user_scope", "agent_round.round_id"],
            ondelete="RESTRICT",
            name="fk_agent_artifact_round",
        ),
        ForeignKeyConstraint(
            ["user_scope", "body_ref"],
            ["agent_body_payload.user_scope", "agent_body_payload.body_ref"],
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
            name="fk_agent_artifact_body",
        ),
        CheckConstraint("artifact_version >= 1", name="version"),
        CheckConstraint("input_revision >= 1", name="input_revision"),
        CheckConstraint(
            "artifact_kind IN ('plan', 'explanation', 'comparison', 'candidate', "
            "'news', 'backtest', 'period', 'stock_final')",
            name="kind",
        ),
        CheckConstraint("body_text IS NULL OR body_ref IS NULL", name="body_exclusive"),
        *_agent_common_checks(),
        Index("idx_agent_artifact_session_recent", "session_id", text("published_at DESC")),
        Index("idx_agent_artifact_execution", "execution_id"),
        Index("idx_agent_artifact_round", "round_id"),
        Index("idx_agent_artifact_kind", "artifact_kind"),
    )


class AgentCommand(Base):
    """命令与草稿转移 fence（§9.8）：保存/投递/消费三态分列，不共用 success 布尔。

    command_record_id 按 §3.2 由用户域/规范准确 target_id/client_command_id 确定；
    UNIQUE(user_scope, target_id, client_command_id) 承载受理幂等。transfer_id 在
    用户域唯一；transfer_source_claimed=true 的源键部分唯一（claim 与原阶段同事务
    保存，含保护后冲突/unknown）。
    """

    __tablename__ = "agent_command"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    command_record_id = Column(Text, primary_key=True)
    client_command_id = Column(Text, nullable=False)
    target_id = Column(Text, nullable=False)
    command_kind = Column(Text, nullable=False)
    session_id = Column(Text)
    execution_id = Column(Text)
    round_id = Column(Text)
    expected_revision = Column(BigInteger, nullable=False)
    input_revision = Column(BigInteger)
    input_digest = Column(CHAR(64), nullable=False)
    request_payload = Column(JSONB(none_as_null=True))
    commit_state = Column(Text, nullable=False)
    delivery_state = Column(Text, nullable=False)
    consumption_state = Column(Text, nullable=False)
    receipt_payload = Column(JSONB(none_as_null=True))
    error_code = Column(Text)
    native_destination_ref = Column(Text)
    idempotency_key = Column(Text)
    consumed_at = Column(DateTime(timezone=True))
    verified_at = Column(DateTime(timezone=True))
    transfer_id = Column(Text)
    transfer_phase = Column(Text)
    sendable_owner = Column(Text)
    transfer_source_kind = Column(Text)
    transfer_source_id = Column(Text)
    transfer_source_revision = Column(BigInteger)
    transfer_source_claimed = Column(Boolean, nullable=False, server_default=text("false"))
    __table_args__ = (
        UniqueConstraint("user_scope", "command_record_id", name="agent_command_user_scope_command_record_id"),
        UniqueConstraint("user_scope", "target_id", "client_command_id", name="agent_command_user_target_client"),
        ForeignKeyConstraint(
            ["user_scope", "session_id"],
            ["agent_session.user_scope", "agent_session.session_id"],
            ondelete="RESTRICT",
            name="fk_agent_command_session",
        ),
        ForeignKeyConstraint(
            ["user_scope", "execution_id"],
            ["agent_execution.user_scope", "agent_execution.execution_id"],
            ondelete="RESTRICT",
            name="fk_agent_command_execution",
        ),
        ForeignKeyConstraint(
            ["user_scope", "round_id"],
            ["agent_round.user_scope", "agent_round.round_id"],
            ondelete="RESTRICT",
            name="fk_agent_command_round",
        ),
        CheckConstraint(
            "commit_state IN ('committed', 'not_committed', 'commit_unknown')",
            name="commit_state",
        ),
        CheckConstraint(
            "transfer_phase IS NULL OR transfer_phase IN ('prepared', 'target_installed', "
            "'completed', 'conflict', 'not_committed', 'unknown')",
            name="transfer_phase",
        ),
        CheckConstraint(
            "sendable_owner IS NULL OR sendable_owner IN ('source', 'target', 'none')",
            name="sendable_owner",
        ),
        CheckConstraint("input_revision IS NULL OR input_revision >= 1", name="input_revision"),
        *_agent_common_checks(),
        Index("idx_agent_command_delivery", "delivery_state"),
        Index(
            "idx_agent_command_transfer_source_claimed",
            "user_scope",
            "transfer_source_kind",
            "transfer_source_id",
            "transfer_source_revision",
            unique=True,
            postgresql_where=text("transfer_source_claimed"),
        ),
        Index(
            "idx_agent_command_transfer_id",
            "user_scope",
            "transfer_id",
            unique=True,
            postgresql_where=text("transfer_id IS NOT NULL"),
        ),
    )


class AgentOperation(Base):
    """操作事实（§9.9）：phase/effect/io_state 三独立维度；unknown 不等于失败或成功。

    模型 attempt 信息只经 invocation_id/attempt_refs 关联原账本（ADR-0014），
    不重复写费用。文件交付完整合同在 delivery_manifest，无另建 delivery 表。
    """

    __tablename__ = "agent_operation"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    operation_id = Column(Text, primary_key=True)
    session_id = Column(Text)
    execution_id = Column(Text)
    round_id = Column(Text)
    workflow_id = Column(Text)
    step_id = Column(Text)
    call_kind = Column(Text)
    ordinal = Column(BigInteger)
    sdk_run_id = Column(Text)
    model_call_id = Column(Text)
    tool_call_id = Column(Text)
    invocation_id = Column(Text)
    attempt_refs = Column(JSONB(none_as_null=True))
    owner_epoch = Column(BigInteger, nullable=False)
    run_epoch = Column(BigInteger, nullable=False)
    phase = Column(Text, nullable=False)
    effect_state = Column(Text, nullable=False)
    io_state = Column(Text, nullable=False)
    grant_id = Column(Text)
    grant_revision = Column(BigInteger)
    parameter_digest = Column(CHAR(64))
    request_ref = Column(Text)
    result_ref = Column(Text)
    result_payload = Column(JSONB(none_as_null=True))
    worker_refs = Column(JSONB(none_as_null=True))
    deadline_at = Column(DateTime(timezone=True))
    dispatched_at = Column(DateTime(timezone=True))
    exited_at = Column(DateTime(timezone=True))
    verified_at = Column(DateTime(timezone=True))
    active_ms = Column(BigInteger, nullable=False, server_default=text("0"))
    elapsed_ms = Column(BigInteger, nullable=False, server_default=text("0"))
    error_code = Column(Text)
    error_category = Column(Text)
    delivery_manifest = Column(JSONB(none_as_null=True))
    artifact_id = Column(Text)
    artifact_version = Column(BigInteger)
    data_consent_claims = Column(JSONB(none_as_null=True))
    __table_args__ = (
        UniqueConstraint("user_scope", "operation_id", name="agent_operation_user_scope_operation_id"),
        UniqueConstraint(
            "workflow_id",
            "step_id",
            "call_kind",
            "ordinal",
            name="agent_operation_workflow_step_call_ordinal",
        ),
        ForeignKeyConstraint(
            ["user_scope", "session_id"],
            ["agent_session.user_scope", "agent_session.session_id"],
            ondelete="RESTRICT",
            name="fk_agent_operation_session",
        ),
        ForeignKeyConstraint(
            ["user_scope", "execution_id"],
            ["agent_execution.user_scope", "agent_execution.execution_id"],
            ondelete="RESTRICT",
            name="fk_agent_operation_execution",
        ),
        ForeignKeyConstraint(
            ["user_scope", "round_id"],
            ["agent_round.user_scope", "agent_round.round_id"],
            ondelete="RESTRICT",
            name="fk_agent_operation_round",
        ),
        ForeignKeyConstraint(
            ["user_scope", "artifact_id", "artifact_version"],
            ["agent_artifact.user_scope", "agent_artifact.artifact_id", "agent_artifact.artifact_version"],
            ondelete="RESTRICT",
            name="fk_agent_operation_artifact",
        ),
        CheckConstraint(
            "phase IN ('prepared', 'dispatch_claimed', 'dispatched', 'result_saved', 'failed_confirmed', 'unknown')",
            name="phase",
        ),
        CheckConstraint(
            "effect_state IN ('not_dispatched', 'dispatched', 'confirmed', 'unknown')",
            name="effect_state",
        ),
        CheckConstraint("active_ms >= 0 AND elapsed_ms >= 0", name="elapsed_nonneg"),
        CheckConstraint("(artifact_id IS NULL) = (artifact_version IS NULL)", name="artifact_pair"),
        *_agent_common_checks(),
        Index(
            "idx_agent_operation_open",
            "phase",
            postgresql_where=text("phase IN ('prepared', 'dispatch_claimed', 'dispatched', 'unknown')"),
        ),
        Index("idx_agent_operation_workflow_step", "workflow_id", "step_id"),
        Index("idx_agent_operation_tool_call", "tool_call_id"),
        Index("idx_agent_operation_artifact", "artifact_id"),
        Index("idx_agent_operation_owner", "owner_epoch"),
    )


class AgentDecision(Base):
    """待处理决定与精确许可（§9.8）：不建第二授权库。

    准确工具许可经 grant_id/grant_revision/grant_state 承载；decision_kind=
    data_consent 时 data_consent_payload 保存 DataConsentBinding 结构版本 1
    （§9.8 R04 v1 编码），准确工具 grant 字段不挪作模型连接 grant。
    presentation_batch_seq 为可靠新问题批次，不由状态更新重新生成。
    """

    __tablename__ = "agent_decision"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    decision_id = Column(Text, primary_key=True)
    session_id = Column(Text, nullable=False)
    execution_id = Column(Text, nullable=False)
    # 派发前的澄清决定（decision_kind=user_choice）尚无轮次；其余种类仍必须带轮/节点。
    round_id = Column(Text)
    node_id = Column(Text)
    decision_kind = Column(Text, nullable=False)
    tool_call_id = Column(Text)
    question_payload = Column(JSONB(none_as_null=True))
    answer_schema = Column(JSONB(none_as_null=True))
    parameter_digest = Column(CHAR(64))
    source_scope_digest = Column(CHAR(64))
    service_ref = Column(Text)
    tool_ref = Column(Text)
    tool_schema_version = Column(Text)
    expires_at = Column(DateTime(timezone=True))
    answer_consumed_at = Column(DateTime(timezone=True))
    answer_command_id = Column(Text)
    grant_id = Column(Text)
    grant_revision = Column(BigInteger)
    grant_state = Column(Text)
    dispatch_operation_id = Column(Text)
    presentation_batch_seq = Column(BigInteger, nullable=False)
    data_consent_payload = Column(JSONB(none_as_null=True))
    __table_args__ = (
        UniqueConstraint("user_scope", "decision_id", name="agent_decision_user_scope_decision_id"),
        ForeignKeyConstraint(
            ["user_scope", "session_id"],
            ["agent_session.user_scope", "agent_session.session_id"],
            ondelete="RESTRICT",
            name="fk_agent_decision_session",
        ),
        ForeignKeyConstraint(
            ["user_scope", "execution_id"],
            ["agent_execution.user_scope", "agent_execution.execution_id"],
            ondelete="RESTRICT",
            name="fk_agent_decision_execution",
        ),
        ForeignKeyConstraint(
            ["user_scope", "round_id"],
            ["agent_round.user_scope", "agent_round.round_id"],
            ondelete="RESTRICT",
            name="fk_agent_decision_round",
        ),
        ForeignKeyConstraint(
            ["user_scope", "answer_command_id"],
            ["agent_command.user_scope", "agent_command.command_record_id"],
            ondelete="RESTRICT",
            name="fk_agent_decision_answer_command",
        ),
        ForeignKeyConstraint(
            ["user_scope", "dispatch_operation_id"],
            ["agent_operation.user_scope", "agent_operation.operation_id"],
            ondelete="RESTRICT",
            name="fk_agent_decision_dispatch_operation",
        ),
        *_agent_common_checks(),
        CheckConstraint(
            "decision_kind = 'user_choice' OR (round_id IS NOT NULL AND node_id IS NOT NULL)",
            name="clarification_round_required",
        ),
        Index("idx_agent_decision_execution", "execution_id"),
        Index("idx_agent_decision_round", "round_id"),
        Index("idx_agent_decision_grant", "grant_id"),
        Index("idx_agent_decision_expires", "expires_at"),
    )


class AgentBodyPayload(Base):
    """首版同库不可变正文（§9.10.1）：一行单块 BYTEA，不采用外部 blob。

    内容是对应公开/选定表示的准确 UTF-8 字节，保 Unicode/CRLF，不冒充上传原文件
    字节。owner 三元组唯一且不可换 owner；恰有一组 owner FK 非空且 owner 三元组
    与该 FK 列成对一致（``owner_identity`` CHECK）。owner 环引用
    （message/artifact/asset 的 body_ref 反向 FK）为 NO ACTION DEFERRABLE 在提交
    核定。byte_length 必须 = octet_length(payload_bytes)，SHA-256 由写入及读取核验。
    """

    __tablename__ = "agent_body_payload"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    body_ref = Column(Text, primary_key=True)
    owner_kind = Column(Text, nullable=False)
    owner_id = Column(Text, nullable=False)
    owner_version = Column(Text, nullable=False)
    message_id = Column(Text)
    artifact_id = Column(Text)
    artifact_version = Column(BigInteger)
    asset_id = Column(Text)
    asset_version = Column(Text)
    encoding = Column(Text, nullable=False)
    block_ordinal = Column(SmallInteger, nullable=False, server_default=text("0"))
    payload_bytes = Column(LargeBinary, nullable=False)
    byte_length = Column(BigInteger, nullable=False)
    payload_digest = Column(CHAR(64), nullable=False)
    __table_args__ = (
        UniqueConstraint("user_scope", "body_ref", name="agent_body_payload_user_scope_body_ref"),
        UniqueConstraint(
            "user_scope",
            "owner_kind",
            "owner_id",
            "owner_version",
            name="agent_body_payload_owner_tuple",
        ),
        ForeignKeyConstraint(
            ["user_scope", "message_id"],
            ["agent_message.user_scope", "agent_message.message_id"],
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
            name="fk_agent_body_payload_message",
        ),
        ForeignKeyConstraint(
            ["user_scope", "artifact_id", "artifact_version"],
            ["agent_artifact.user_scope", "agent_artifact.artifact_id", "agent_artifact.artifact_version"],
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
            name="fk_agent_body_payload_artifact",
        ),
        ForeignKeyConstraint(
            ["user_scope", "asset_id", "asset_version"],
            ["agent_asset_version.user_scope", "agent_asset_version.asset_id", "agent_asset_version.asset_version"],
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
            name="fk_agent_body_payload_asset",
        ),
        CheckConstraint("owner_kind IN ('message', 'artifact', 'asset')", name="owner_kind"),
        CheckConstraint("encoding = 'utf-8'", name="encoding"),
        CheckConstraint("block_ordinal = 0", name="block_ordinal"),
        CheckConstraint("byte_length >= 0", name="byte_length_nonneg"),
        CheckConstraint("byte_length = octet_length(payload_bytes)", name="byte_length_exact"),
        CheckConstraint(
            "(owner_kind = 'message' AND message_id IS NOT NULL AND artifact_id IS NULL AND asset_id IS NULL) "
            "OR (owner_kind = 'artifact' AND message_id IS NULL AND artifact_id IS NOT NULL AND asset_id IS NULL) "
            "OR (owner_kind = 'asset' AND message_id IS NULL AND artifact_id IS NULL AND asset_id IS NOT NULL)",
            name="owner_exclusive",
        ),
        CheckConstraint("(artifact_id IS NULL) = (artifact_version IS NULL)", name="artifact_pair"),
        CheckConstraint("(asset_id IS NULL) = (asset_version IS NULL)", name="asset_pair"),
        # R2-I32：owner 三元组必须与被选中的 owner 外键列成对一致（不能只比文字三元组）；
        # message 版本固定 "1"，artifact 版本按 BIGINT 的规范十进制字符串，asset 版本逐字相等。
        CheckConstraint(
            "(owner_kind = 'message' AND message_id = owner_id AND owner_version = '1') "
            "OR (owner_kind = 'artifact' AND artifact_id = owner_id "
            "AND artifact_version IS NOT NULL AND owner_version = artifact_version::text) "
            "OR (owner_kind = 'asset' AND asset_id = owner_id AND asset_version = owner_version)",
            name="owner_identity",
        ),
        *_agent_common_checks(),
    )


class AgentSourceLink(Base):
    """来源-消费者谱系边（§9.10）：禁用源及已知派生闭包的核边基础。

    consumer ∈ draft/execution/round/message/artifact/asset；CHECK 只验证本行
    类型/对应列 NULL 组合，目标存在性用复合 FK，跨表归属/版本匹配由服务在同事务
    锁下核定（不写含子查询的 CHECK）。数值 revision 按规范十进制字符串绑定。
    """

    __tablename__ = "agent_source_link"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    link_id = Column(Text, primary_key=True)
    source_id = Column(Text, nullable=False)
    source_version = Column(Text, nullable=False)
    consumer_kind = Column(Text, nullable=False)
    consumer_id = Column(Text, nullable=False)
    consumer_version = Column(Text, nullable=False)
    session_id = Column(Text)
    execution_id = Column(Text)
    round_id = Column(Text)
    message_id = Column(Text)
    artifact_id = Column(Text)
    artifact_version = Column(BigInteger)
    derived_asset_id = Column(Text)
    derived_asset_version = Column(Text)
    locator_payload = Column(JSONB(none_as_null=True))
    claim_ref = Column(Text)
    relation_kind = Column(Text, nullable=False)
    disabled_inherited = Column(Boolean, nullable=False, server_default=text("false"))
    __table_args__ = (
        UniqueConstraint("user_scope", "link_id", name="agent_source_link_user_scope_link_id"),
        UniqueConstraint(
            "source_id",
            "source_version",
            "consumer_kind",
            "consumer_id",
            "consumer_version",
            name="agent_source_link_source_consumer",
        ),
        ForeignKeyConstraint(
            ["user_scope", "source_id", "source_version"],
            ["agent_asset_version.user_scope", "agent_asset_version.asset_id", "agent_asset_version.asset_version"],
            ondelete="RESTRICT",
            name="fk_agent_source_link_source",
        ),
        ForeignKeyConstraint(
            ["user_scope", "session_id"],
            ["agent_session.user_scope", "agent_session.session_id"],
            ondelete="RESTRICT",
            name="fk_agent_source_link_session",
        ),
        ForeignKeyConstraint(
            ["user_scope", "execution_id"],
            ["agent_execution.user_scope", "agent_execution.execution_id"],
            ondelete="RESTRICT",
            name="fk_agent_source_link_execution",
        ),
        ForeignKeyConstraint(
            ["user_scope", "round_id"],
            ["agent_round.user_scope", "agent_round.round_id"],
            ondelete="RESTRICT",
            name="fk_agent_source_link_round",
        ),
        ForeignKeyConstraint(
            ["user_scope", "message_id"],
            ["agent_message.user_scope", "agent_message.message_id"],
            ondelete="RESTRICT",
            name="fk_agent_source_link_message",
        ),
        ForeignKeyConstraint(
            ["user_scope", "artifact_id", "artifact_version"],
            ["agent_artifact.user_scope", "agent_artifact.artifact_id", "agent_artifact.artifact_version"],
            ondelete="RESTRICT",
            name="fk_agent_source_link_artifact",
        ),
        ForeignKeyConstraint(
            ["user_scope", "derived_asset_id", "derived_asset_version"],
            ["agent_asset_version.user_scope", "agent_asset_version.asset_id", "agent_asset_version.asset_version"],
            ondelete="RESTRICT",
            name="fk_agent_source_link_derived",
        ),
        CheckConstraint(
            "consumer_kind IN ('draft', 'execution', 'round', 'message', 'artifact', 'asset')",
            name="consumer_kind",
        ),
        # §9.10：单条组合 CHECK 验证本行类型/对应列 NULL 组合（目标存在性用复合 FK；
        # 六个分支以 OR 组合，每行仅命中其 consumer_kind 分支）。
        CheckConstraint(
            "(consumer_kind = 'draft' AND session_id IS NOT NULL AND execution_id IS NULL "
            "AND round_id IS NULL AND message_id IS NULL AND artifact_id IS NULL AND derived_asset_id IS NULL) "
            "OR (consumer_kind = 'execution' AND session_id IS NULL AND execution_id IS NOT NULL "
            "AND round_id IS NULL AND message_id IS NULL AND artifact_id IS NULL AND derived_asset_id IS NULL) "
            "OR (consumer_kind = 'round' AND session_id IS NULL AND execution_id IS NULL "
            "AND round_id IS NOT NULL AND message_id IS NULL AND artifact_id IS NULL AND derived_asset_id IS NULL) "
            "OR (consumer_kind = 'message' AND session_id IS NULL AND execution_id IS NULL "
            "AND round_id IS NULL AND message_id IS NOT NULL AND artifact_id IS NULL AND derived_asset_id IS NULL) "
            "OR (consumer_kind = 'artifact' AND session_id IS NULL AND execution_id IS NULL "
            "AND round_id IS NULL AND message_id IS NULL AND artifact_id IS NOT NULL "
            "AND artifact_version IS NOT NULL AND derived_asset_id IS NULL) "
            "OR (consumer_kind = 'asset' AND session_id IS NULL AND execution_id IS NULL "
            "AND round_id IS NULL AND message_id IS NULL AND artifact_id IS NULL "
            "AND derived_asset_id IS NOT NULL AND derived_asset_version IS NOT NULL)",
            name="consumer_null_combination",
        ),
        CheckConstraint("(artifact_id IS NULL) = (artifact_version IS NULL)", name="artifact_pair"),
        # R2-I32：派生来源必须成对声明 id/version（禁止只给 version 的孤立派生边）。
        CheckConstraint("(derived_asset_id IS NULL) = (derived_asset_version IS NULL)", name="derived_asset_pair"),
        *_agent_common_checks(),
        Index("idx_agent_source_link_source", "source_id", "source_version"),
        Index("idx_agent_source_link_consumer", "consumer_kind", "consumer_id"),
        Index(
            "idx_agent_source_link_disabled",
            "disabled_inherited",
            postgresql_where=text("disabled_inherited"),
        ),
    )


class AgentResourceSlot(Base):
    """资源票据（§9.11）：预分配全局 2 总/4 叶与一个 global_guard。

    事务同时检查全局 2 总/4 叶与每会话 1 总/每总 3 叶（检视 D27），不靠数量缓存
    准入。release_verified 表示真实退出已确认；unknown 在途不放空（开放活动区间
    尾段未知不增剩余额度）。
    """

    __tablename__ = "agent_resource_slot"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    slot_id = Column(Text, primary_key=True)
    slot_kind = Column(Text, nullable=False)
    execution_id = Column(Text)
    node_id = Column(Text)
    round_id = Column(Text)
    owner_epoch = Column(BigInteger, nullable=False, server_default=text("0"))
    run_epoch = Column(BigInteger, nullable=False, server_default=text("0"))
    claimed_at = Column(DateTime(timezone=True))
    released_at = Column(DateTime(timezone=True))
    release_verified = Column(Boolean, nullable=False, server_default=text("false"))
    operation_refs = Column(JSONB(none_as_null=True))
    __table_args__ = (
        UniqueConstraint("user_scope", "slot_id", name="agent_resource_slot_user_scope_slot_id"),
        ForeignKeyConstraint(
            ["user_scope", "execution_id"],
            ["agent_execution.user_scope", "agent_execution.execution_id"],
            ondelete="RESTRICT",
            name="fk_agent_resource_slot_execution",
        ),
        ForeignKeyConstraint(
            ["user_scope", "round_id"],
            ["agent_round.user_scope", "agent_round.round_id"],
            ondelete="RESTRICT",
            name="fk_agent_resource_slot_round",
        ),
        CheckConstraint("slot_kind IN ('total', 'leaf', 'global_guard')", name="kind"),
        CheckConstraint(
            "(slot_kind = 'global_guard') = (execution_id IS NULL)",
            name="guard_unassigned",
        ),
        *_agent_common_checks(),
        Index(
            "idx_agent_resource_slot_open",
            "released_at",
            postgresql_where=text("released_at IS NULL"),
        ),
    )


class AgentReadMark(Base):
    """阅读水位标记（§9.11）：last/batch/postponed 三单调水位（R22 语义）。

    UNIQUE(user_scope, marker_kind, target_id)；当前待决定新批次在准确用户
    global marker 行锁下增加 batch_seq；稍后只更新 postponed_through_seq=GREATEST
    旧值/确认批次，同项状态变更不造新批次。read_targets 为精确已读消息/成果 ID
    （不含正文）。全局决定批次标记允许 session_id 为 NULL。
    """

    __tablename__ = "agent_read_mark"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    marker_id = Column(Text, primary_key=True)
    marker_kind = Column(Text, nullable=False)
    target_id = Column(Text, nullable=False)
    session_id = Column(Text)
    last_seq = Column(BigInteger, nullable=False, server_default=text("0"))
    batch_seq = Column(BigInteger, nullable=False, server_default=text("0"))
    postponed_through_seq = Column(BigInteger, nullable=False, server_default=text("0"))
    read_targets = Column(JSONB(none_as_null=True))
    __table_args__ = (
        UniqueConstraint("user_scope", "marker_id", name="agent_read_mark_user_scope_marker_id"),
        UniqueConstraint("user_scope", "marker_kind", "target_id", name="agent_read_mark_user_kind_target"),
        ForeignKeyConstraint(
            ["user_scope", "session_id"],
            ["agent_session.user_scope", "agent_session.session_id"],
            ondelete="RESTRICT",
            name="fk_agent_read_mark_session",
        ),
        CheckConstraint(
            "last_seq >= 0 AND batch_seq >= 0 AND postponed_through_seq >= 0",
            name="waternarks_nonneg",
        ),
        *_agent_common_checks(),
    )


class AgentCleanupJob(Base):
    """清理任务（§9.11）：固定集合及 fence；清理按核定集合处理，不用 LIKE 前缀。

    exact_identity_set 为固定 session/round/workflow/asset/body 集合（JSONB NOT
    NULL）；fence_committed 表示删除 fence 已提交（禁用与删除不能借恢复复活）。
    phase 的 wire 值待冻结，暂不加值域 CHECK。
    """

    __tablename__ = "agent_cleanup_job"
    user_scope, schema_version, created_at, updated_at, revision = _agent_common_columns()

    cleanup_job_id = Column(Text, primary_key=True)
    owner_ref = Column(Text, nullable=False)
    preview_digest = Column(CHAR(64), nullable=False)
    expected_revision = Column(BigInteger, nullable=False)
    exact_identity_set = Column(JSONB, nullable=False)
    content_manifest = Column(JSONB(none_as_null=True))
    phase = Column(Text, nullable=False)
    complete = Column(Boolean, nullable=False, server_default=text("false"))
    fence_committed = Column(Boolean, nullable=False, server_default=text("false"))
    verified_counts = Column(JSONB(none_as_null=True))
    error_category = Column(Text)
    sqlstate = Column(Text)
    verified_at = Column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("user_scope", "cleanup_job_id", name="agent_cleanup_job_user_scope_cleanup_job_id"),
        *_agent_common_checks(),
        Index("idx_agent_cleanup_job_phase", "phase"),
        Index("idx_agent_cleanup_job_owner", "owner_ref"),
    )


def get_model_columns(model_class: type, exclude: set[str] | None = None) -> list[str]:
    # 默认排除的时间戳列与调用方 exclude 取并集（而非整体替换）：仅传 exclude={"ann_date"}
    # 的 DAO（如 save_pledge_stat）曾把 updated_at/created_at 也写进 upsert 列表，
    # 缺失时填 None，覆盖 server_default 导致插入行时间戳为 NULL。
    excluded = {"updated_at", "created_at"} | (exclude or set())
    return [
        c.name for c in model_class.__table__.columns if c.name not in excluded and not c.info.get("computed", False)
    ]


def get_model_pk_columns(model_class: type) -> list[str]:
    return [c.name for c in model_class.__table__.primary_key.columns]
