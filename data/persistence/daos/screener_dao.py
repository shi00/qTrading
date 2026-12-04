import datetime
import functools
import logging
import typing

import pandas as pd
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import distinct_on

from data.constants import (
    REVIEW_STATUS_COMPLETED,
    REVIEW_STATUS_EXPIRED,
    REVIEW_STATUS_PENDING,
    REVIEW_STATUS_T1_DONE,
    REVIEW_TERMINAL_STATUSES,
)
from data.persistence.models import Base, ScreeningHistory, get_model_columns
from data.sync.base import safe_error
from utils.log_decorators import PerfThreshold, log_async_operation

from .base_dao import BaseDao, EngineDisposedError
from .stock_dao import stock_alive_condition

logger = logging.getLogger(__name__)

# DAT-10: 区间预载日线选股查询的行数护栏，防止大区间一次性拉取致 OOM。
# 超出后由 _read_db 抛 ValueError，BacktestDataProvider.preload_range 捕获并降级逐日查询。
_MAX_SCREENING_RANGE_ROWS = 1_500_000


def _derive_screening_from_fundamental(fund: pd.DataFrame | None) -> pd.DataFrame | None:
    """DS-05: 由 require_close=False 全集派生 require_close=True 子集（screening ⊂ fundamental）。

    get_screening_data*/get_fundamental_screening_data* 共享同一 SQL 模板，唯一差异是
    ``q.close IS NOT NULL`` WHERE 条件。SQL 层该判定与 pandas ``close.notna()`` 等价，
    故两遍几乎相同的全市场 JOIN 收敛为一遍 + 内存过滤。缺 close 列（防御路径，真实模板恒含）
    时原样返回，避免对旧列形状/测试替身做出不可预期裁剪。
    """
    if fund is None or fund.empty or "close" not in fund.columns:
        return fund
    return fund[fund["close"].notna()].reset_index(drop=True)


# UX-05: 复盘聚合统计的历史窗口（天）。get_history_tree 与 get_strategy_review_stats 共用，
# 消除魔术字符串漂移（四审 L1/m1/m2）。值拼接进 SQL 的 INTERVAL，为受控模块常量、非用户输入，
# 无注入面（review03-C7 约束的是用户输入可变点）。
REVIEW_STATS_WINDOW_DAYS = 180

# _LEARNING_CONTEXT_BASE_SQL removed - refactored to SQLAlchemy Core


def _build_learning_snapshot(
    t: sa.Table,
    *,
    as_of: datetime.date | None = None,
    strategy_name: str | None = None,
) -> sa.Subquery:
    """D03-F04: 学习样本与总体统计共用的「最近研究快照」关系（唯一正本）。

    append-only 下同 ``(trade_date, strategy_name, ts_code)`` 可有多 run。本关系先按
    ADR-0010 的「取最近一次运行」口径去重（DISTINCT ON 三键 + ``id DESC``；id 单调递增
    即最近一次运行），消费方再在**快照之外**叠加 WIN/LOSS 标签或聚合。标签过滤若放在
    DISTINCT ON 之前，会让同键旧 WIN 在新 LOSS 运行后仍被单独取出（旧标签复活）。

    资格过滤（COMPLETED + ``t5_pct`` + ``alpha`` + ``ai_score``）保留在快照关系内，与既有
    few-shot 资格口径一致：最新 run 未完成或无 AI 评分时回退到该键**最近一个合格快照**。
    ADR-0010 未规定「最新未完成即整键剔除」，故不额外创设该行为（样本与统计同口径）。

    ``as_of`` / ``strategy_name`` 是去重键组成部分（trade_date、strategy_name），
    放在 DISTINCT ON 之前与之后等价；两者收敛在此处，保证样本与统计共用同一范围。
    """
    stmt = sa.select(
        t.c.id,
        t.c.ts_code,
        t.c.name,
        t.c.industry,
        t.c.pe_ttm,
        t.c.alpha,
        t.c.t5_pct,
        t.c.index_pct,
        t.c.ai_score,
        t.c.benchmark_code,
        t.c.trade_date,
        t.c.strategy_name,
        # 快照需携带标签列供统计按 WIN/LOSS 计数（样本查询在快照外过滤标签）。
        t.c.prediction_result,
        # D3-01：携带 AI 状态用于在快照**之外**隔离否决行（过滤须先取最近运行，
        # 若在去重前过滤会让同键旧推荐在新否决后复活）。
        t.c.ai_status,
        t.c.conclusion_label,
    ).where(
        t.c.alpha.isnot(None),
        t.c.t5_pct.isnot(None),
        t.c.review_status == REVIEW_STATUS_COMPLETED,
        # BIZ-01: 学习样例仅含 AI 评分过的记录（纯数学策略记录同样满足
        # prediction_result+alpha 过滤，但无 ai_score，须显式排除避免污染 few-shot）。
        t.c.ai_score.isnot(None),
    )
    if strategy_name is not None:
        stmt = stmt.where(t.c.strategy_name == strategy_name)
    if as_of is not None:
        stmt = stmt.where(t.c.trade_date < as_of)
    return (
        stmt.ext(distinct_on(t.c.trade_date, t.c.strategy_name, t.c.ts_code))
        .order_by(t.c.trade_date, t.c.strategy_name, t.c.ts_code, t.c.id.desc())
        .subquery("latest_learning")
    )


def _recommended_scope(c: typing.Any) -> sa.ColumnElement[bool]:
    """推荐（非否决）行作用域谓词——必须在「最近运行」快照**之外**施加（D3-01）。

    - 新数据：``ai_status == 'rejected'`` 为 AI 明确否决；
    - 旧数据：``ai_status IS NULL AND conclusion_label == 'reject'``（MINOR-03 语义兜底）；
    - ``ai_status IS NULL`` 且结论非 ``reject``（含存量 ``ai_score=0`` 歧义行）不强行归类，
      保持原口径（R21）。

    使用 ``IS [NOT] DISTINCT FROM`` 而非裸等值：裸等值在 NULL 上产生三值逻辑，会把
    「未记录状态」的历史行整行丢弃；本谓词对 NULL 输入确定返回 True（保留）。
    过滤一律放在 DISTINCT ON 之后：若前移，同键旧推荐会在新一次否决后「复活」。
    """
    return sa.and_(
        c.ai_status.is_distinct_from("rejected"),
        sa.or_(c.ai_status.is_not(None), c.conclusion_label.is_distinct_from("reject")),
    )


# review09-24-dim01-major01: 退市整理期识别的自然日窗口。退市整理期约 15 个交易日
# （约 21 自然日），留节假日余量故取 30；值拼接进 SQL 的 INTERVAL，为受控模块常量、
# 非用户输入，无注入面（与 REVIEW_STATS_WINDOW_DAYS 同模式）。
# NOTE(lazy): delist_date 窗口分支复用同步快照字段，未验证其回填时点. ceiling: 若 Tushare
# 仅在 list_status='D' 时回填 delist_date，则退市整理期（状态仍为 L）该分支恒假，机制退化为
# 纯名称匹配；本机无可用 PG，无法构造数据探针实测该口径. upgrade: 拿到可用 PG 后补数据探针，
# 或经 Tushare 口径确认后调整（届时按结果决定收敛到名称项/改用公告日期维度表）.
_DELISTING_LOOKAHEAD_DAYS = 30


def _delisting_flag_expr(as_of: str) -> str:
    """退市整理期/已公告退市派生列表达式（唯一正本，单日与区间模板共用）。

    - delist_date 项（结构化，优先依赖）：b.delist_date 非空且落在 (as_of, as_of + N 天]
      窗口内 → 已公告退市（stock_alive_condition 已保证存活行满足 delist_date > as_of
      或为 NULL）。
    - 名称项（兜底近似）：as-of 生效名称含「退」→ 退市整理期标识。名称虽经 name-history
      LATERAL JOIN 按 as-of 还原，但无历史覆盖行时 COALESCE 回退**当前**名称。
    - R21：delist_date 尚未回填时不得把「未知」当作「未退市」；两分支均为确定性
      表达式（True/False），缺失信息优先由结构化 delist_date 承载，名称项兜底。

    R24 时点正确性（报告模式，显式声明为「当期近似」）：区间回放（回测）以历史交易日
    为 as_of，但本表达式两个数据源均取自**当期快照**——① 名称项回退的 ``b.name`` 为
    stock_basic 的**当前**名称；② delist_date 项的 ``b.delist_date`` 为 stock_basic 的
    **当前**退市日。当某标的 name-history 无 as_of 覆盖行（回退当前名称）时，其当前名称
    若含「退」，会在**全部历史日期**被判 is_delisting 而整体移出回测票池，可能造成
    前视/幸存者偏差；delist_date 亦以当前快照参与历史区间计算。该口径受 name-history
    覆盖度影响，属**已知近似**，不得宣称无前视偏差。按 R24「显式声明并在结果中标注」，
    此近似必须在同一口径生效的回测结果中可见标注（由回测数据提供器检测票池内退市标记
    并产生 ``delisting_asof_approximation`` 告警，经回测结果 caveat 呈现）。实盘路径
    as_of=today，当期快照即 as-of 取值，无前视，不属近似。

    Args:
        as_of: 时点参数占位符（"$5" / "cal.cal_date"）——必须为代码受控常量，
               禁止传入任何用户输入（R4 纵深防御）。
    """
    return (
        "CASE WHEN UPPER(COALESCE(nh.name, b.name)) LIKE '%退%'"
        f" OR (b.delist_date IS NOT NULL AND b.delist_date > {as_of}"
        f" AND b.delist_date <= {as_of} + INTERVAL '{_DELISTING_LOOKAHEAD_DAYS} days')"
        " THEN TRUE ELSE FALSE END"
    )


def _st_columns_sql() -> str:
    """ST 判定派生列（唯一正本，单日与区间模板共用；D12-002）。

    - ``is_st``：**三态**。仅当 name-history 命中 as-of 名称时取 TRUE/FALSE；无覆盖行
      （``nh.name IS NULL``）时为 NULL（**未知**），不得回退当前名称后冒充 as-of 取值
      （R21：未知既不是「非 ST」也不是「ST」）。
    - ``st_name_source``：该行 ST 判定所依据的名称来源（``history`` / ``current_snapshot``），
      把「历史覆盖 / 回退当前快照」透出给消费方，禁止把 fallback 当成时点已知。
    - ``is_st_current_snapshot``：仅由 ``stock_basic.name``（当前快照）派生的名称标记。
      只允许在**实盘** as_of=当前快照（无前视）时由 ``DataProcessor`` 用它补齐 ``is_st``；
      历史回放（回测）不得使用，否则即 R24 禁止的「当前快照参与历史计算」。
    """
    return (
        "CASE WHEN nh.name IS NOT NULL THEN (UPPER(nh.name) LIKE '%ST%') ELSE NULL END AS is_st,\n"
        "                     CASE WHEN nh.name IS NOT NULL THEN 'history' ELSE 'current_snapshot' END"
        " AS st_name_source,\n"
        "                     CASE WHEN b.name IS NOT NULL THEN (UPPER(b.name) LIKE '%ST%') ELSE NULL END"
        " AS is_st_current_snapshot"
    )


# review03-C7: 单日/区间选股 SQL 静态模板。__CLOSE_COND__、__STOCK_ALIVE_CONDITION__、
# __ST_COLUMNS__ 与 __DELISTING_FLAG__ 为唯一可变点，分别由
# _build_screening_sql/_build_screening_sql_range 按 require_close 布尔与 PIT 时点（DAT-01）
# 替换为模块受控片段（无用户输入），避免 f-string 拼 SQL 模式。
# __STOCK_ALIVE_CONDITION__ 必须经 stock_alive_condition() 渲染（唯一正本），禁止内联复制。
# __DELISTING_FLAG__ 必须经 _delisting_flag_expr() 渲染（唯一正本），禁止内联复制。
# __ST_COLUMNS__ 必须经 _st_columns_sql() 渲染（唯一正本），禁止内联复制。
# DS-02（ST 时点还原链路）：name 列经 name-history LATERAL JOIN 按 as-of 时点还原历史名称
# （无历史记录时 COALESCE 回退当前名称 stock_basic.name，防空表把全市场误判为非 ST）；
# 新增派生列 is_st（三态，见 _st_columns_sql：历史命中取 UPPER(name) LIKE '%ST%'，覆盖缺为
# NULL 未知；覆盖 *ST/S*ST，其 ST 名称匹配方式与 utils.limit_status.get_limit_pct 的 ST
# 识别一致），供数据层行过滤排除风险警示股（P2）。
# 注意：is_st 是**全板块**的名称标记，不等价于 get_limit_pct 的涨跌停幅度——后者 ST→5% 仅限
# 主板（.SH/.SZ），创业板/科创板 ST 仍为 20%、北交所 ST 为 30%；限幅判定须经 get_limit_pct
# 按板块区分，禁止以 is_st 直接推涨跌停幅度（as-of 名称涨跌停判定走 StockNameHistoryDao）。
# D12-002（历史 ST 未知口径）：无 name-history 覆盖行时 is_st 为 NULL（未知），不得回退当前
# 名称的布尔值——否则「当前 ST、历史非 ST」的标的会在全部历史日期被排除（反向同理），且结果
# 无任何近似声明。st_name_source 把来源透出给 data_provider，由 engine 在历史回放结果中显式
# 标注当期近似（R24）；实盘 as_of=当前快照，DataProcessor 以 is_st_current_snapshot 补齐 is_st，
# 实盘口径不变。
# 新增派生列 is_delisting（名称含「退」或 delist_date 落在 as-of 后 N 天窗口内），供数据层
# 行过滤排除退市整理期股票（选股池可推荐性）；与 stock_alive_condition 的「数据可见性」
# 判定分离——退市整理期内确有行情（可见），但不适合推荐（不可推荐），两语义不得混用。
# as-of 参数复用既有 $5（单日版，恒等于 trade_date）与 cal.cal_date（区间版），不新增参数位。
_SCREENING_SQL_TEMPLATE = """
              SELECT b.ts_code,
                     COALESCE(nh.name, b.name) AS name,
                     __ST_COLUMNS__,
                     __DELISTING_FLAG__ AS is_delisting,
                     m.l2_name AS industry_sw_l2,
                     b.industry AS industry_tushare,
                     b.list_date,
                     b.list_status,
                     q.trade_date,
                     q.close,
                     q.pct_chg,
                     q.vol,
                     q.amount,
                     i.pe_ttm,
                     i.pb,
                     i.ps_ttm,
                     i.dv_ttm,
                     i.total_mv,
                     i.circ_mv,
                     i.turnover_rate,
                     f.roe,
                     f.grossprofit_margin,
                     f.debt_to_assets,
                     f.or_yoy,
                     f.netprofit_yoy,
                     f.n_income,
                     f.fin_end_date,
                     f_prev.gpm_prev,
                     CASE WHEN s.ts_code IS NOT NULL THEN FALSE ELSE TRUE END AS is_tradable
               FROM stock_basic b
                        LEFT JOIN daily_quotes q ON b.ts_code = q.ts_code AND q.trade_date = $1
                        LEFT JOIN daily_indicators i ON b.ts_code = i.ts_code AND i.trade_date = $2
                        LEFT JOIN (SELECT f_inner.ts_code,
                                          f_inner.roe,
                                          f_inner.grossprofit_margin,
                                          f_inner.debt_to_assets,
                                          f_inner.or_yoy,
                                          f_inner.netprofit_yoy,
                                          f_inner.n_income,
                                          f_inner.end_date AS fin_end_date  -- CRIT-01: 最新报告期透出，供累计口径年化与期间可见性
                                   FROM (SELECT ts_code,
                                                roe,
                                                grossprofit_margin,
                                                debt_to_assets,
                                                or_yoy,
                                                netprofit_yoy,
                                                n_income,
                                                end_date,
                                                ROW_NUMBER() OVER (
                                                    PARTITION BY ts_code
                                                    ORDER BY end_date DESC, ann_date DESC  -- DAT-03: 最新一期财报口径 end_date DESC, ann_date DESC
                                                ) AS rn
                                         FROM financial_reports
                                         WHERE ann_date IS NOT NULL AND ann_date <= $3) f_inner
                                   WHERE f_inner.rn = 1) f
                                  ON b.ts_code = f.ts_code
                        LEFT JOIN (SELECT f2.ts_code,
                                          f2.grossprofit_margin AS gpm_prev
                                   FROM (SELECT fr.ts_code,
                                                fr.grossprofit_margin,
                                                fr.end_date,
                                                MAX(fr.end_date) OVER (
                                                    PARTITION BY fr.ts_code
                                                ) AS latest_end_date,
                                                ROW_NUMBER() OVER (
                                                    PARTITION BY fr.ts_code, fr.end_date
                                                    ORDER BY fr.ann_date DESC
                                                ) AS rn_period
                                         FROM financial_reports fr
                                         WHERE fr.ann_date IS NOT NULL AND fr.ann_date <= $3) f2
                                   -- SC-03: gpm_prev 取「上年同期」（end_date 月日相同、年份 -1），
                                   -- 与最新期同口径可比；旧口径取 rn 次新期会在最新期为一季报时
                                   -- 拿上年年报毛利率作比较（跨期不可比，DAT-09）。
                                   WHERE f2.rn_period = 1
                                     AND f2.end_date = (f2.latest_end_date - INTERVAL '1 year')::date) f_prev
                                  ON b.ts_code = f_prev.ts_code
                        LEFT JOIN LATERAL (
                            SELECT l2_name
                            FROM sw_industry_member
                            WHERE ts_code = b.ts_code
                              AND in_date <= $5
                              AND (out_date IS NULL OR out_date > $5)
                              AND l2_name IS NOT NULL AND l2_name <> ''
                            ORDER BY l2_code  -- DATA-04 L2: 按 as-of 时点（$5）过滤，取该时点有效行的最小 l2_code，防 LIMIT 1 随执行计划漂移
                            LIMIT 1
                        ) m ON TRUE
                        LEFT JOIN LATERAL (
                            SELECT name
                            FROM stock_name_history
                            WHERE ts_code = b.ts_code
                              AND start_date <= $5
                              AND (end_date IS NULL OR end_date > $5)
                            ORDER BY start_date DESC
                            LIMIT 1
                        ) nh ON TRUE
                        LEFT JOIN suspend_d s ON b.ts_code = s.ts_code AND s.trade_date = $6
                                                  -- D05-11: 只认停牌（S）行，复牌（R）行不得把可交易日误标停牌；
                                                  -- suspend_type 为空的旧库/外部导入行保守按停牌处理。
                                                  AND (s.suspend_type IS NULL OR s.suspend_type = 'S')
               WHERE __CLOSE_COND__b.list_date <= $4
                 AND __STOCK_ALIVE_CONDITION__
              """


_SCREENING_SQL_RANGE_TEMPLATE = """
              SELECT b.ts_code,
                     COALESCE(nh.name, b.name) AS name,
                     __ST_COLUMNS__,
                     __DELISTING_FLAG__ AS is_delisting,
                     m.l2_name AS industry_sw_l2,
                     b.industry AS industry_tushare,
                     b.list_date,
                     b.list_status,
                     cal.cal_date AS trade_date,
                     q.close,
                     q.pct_chg,
                     q.vol,
                     q.amount,
                     i.pe_ttm,
                     i.pb,
                     i.ps_ttm,
                     i.dv_ttm,
                     i.total_mv,
                     i.circ_mv,
                     i.turnover_rate,
                     f.roe,
                     f.grossprofit_margin,
                     f.debt_to_assets,
                     f.or_yoy,
                     f.netprofit_yoy,
                     f.n_income,
                     f.fin_end_date,
                     f_prev.gpm_prev,
                     CASE WHEN s.ts_code IS NOT NULL THEN FALSE ELSE TRUE END AS is_tradable
               FROM (
                   SELECT cal_date
                   FROM trade_cal
                   WHERE is_open = 1
                     AND cal_date >= $1
                     AND cal_date <= $2
               ) cal
                        CROSS JOIN stock_basic b
                        LEFT JOIN daily_quotes q ON b.ts_code = q.ts_code AND q.trade_date = cal.cal_date
                        LEFT JOIN daily_indicators i ON b.ts_code = i.ts_code AND i.trade_date = cal.cal_date
                        LEFT JOIN LATERAL (
                            SELECT f_inner.roe,
                                   f_inner.grossprofit_margin,
                                   f_inner.debt_to_assets,
                                   f_inner.or_yoy,
                                   f_inner.netprofit_yoy,
                                   f_inner.n_income,
                                   f_inner.end_date AS fin_end_date  -- CRIT-01: 最新报告期透出，供累计口径年化与期间可见性
                            FROM financial_reports f_inner
                            WHERE f_inner.ts_code = b.ts_code
                              AND f_inner.ann_date IS NOT NULL
                              AND f_inner.ann_date <= cal.cal_date
                            ORDER BY f_inner.end_date DESC, f_inner.ann_date DESC  -- DAT-03: 最新一期财报口径 end_date DESC, ann_date DESC
                            LIMIT 1
                        ) f ON TRUE
                        LEFT JOIN LATERAL (
                            SELECT g.grossprofit_margin AS gpm_prev
                            FROM (
                                SELECT f2.grossprofit_margin,
                                       f2.end_date,
                                       MAX(f2.end_date) OVER () AS latest_end_date
                                FROM (
                                    SELECT fr.grossprofit_margin,
                                           fr.end_date,
                                           ROW_NUMBER() OVER (
                                               PARTITION BY fr.end_date
                                               ORDER BY fr.ann_date DESC
                                           ) AS rn_period
                                    FROM financial_reports fr
                                    WHERE fr.ts_code = b.ts_code
                                      AND fr.ann_date IS NOT NULL
                                      AND fr.ann_date <= cal.cal_date
                                ) f2
                                WHERE f2.rn_period = 1
                            ) g
                            -- SC-03: 同单日模板，gpm_prev 取「上年同期」保证跨期可比（DAT-09）
                            WHERE g.end_date = (g.latest_end_date - INTERVAL '1 year')::date
                        ) f_prev ON TRUE
                        LEFT JOIN LATERAL (
                            SELECT l2_name
                            FROM sw_industry_member
                            WHERE ts_code = b.ts_code
                              AND in_date <= cal.cal_date
                              AND (out_date IS NULL OR out_date > cal.cal_date)
                              AND l2_name IS NOT NULL AND l2_name <> ''
                            ORDER BY l2_code  -- DATA-04 L2: 按 as-of 时点（cal.cal_date）过滤，取该时点有效行的最小 l2_code，防 LIMIT 1 随执行计划漂移
                            LIMIT 1
                        ) m ON TRUE
                        LEFT JOIN LATERAL (
                            SELECT name
                            FROM stock_name_history
                            WHERE ts_code = b.ts_code
                              AND start_date <= cal.cal_date
                              AND (end_date IS NULL OR end_date > cal.cal_date)
                            ORDER BY start_date DESC  -- SC-01: as-of 名称还原（DATA-04 L3），消除当前名称快照的前视偏差
                            LIMIT 1
                        ) nh ON TRUE
                        LEFT JOIN suspend_d s ON b.ts_code = s.ts_code AND s.trade_date = cal.cal_date
                                                  -- D05-11: 同单日模板，只认停牌（S）行。
                                                  AND (s.suspend_type IS NULL OR s.suspend_type = 'S')
               WHERE __CLOSE_COND__b.list_date <= cal.cal_date
                 AND __STOCK_ALIVE_CONDITION__
              """


class ScreenerDao(BaseDao):
    @functools.cached_property
    def SH_BASE_COLS(self):
        # SH_BASE_COLS/SH_FULL_COLS 为历史遗留的列名常量，保留供外部引用与
        # integration 测试断言（review03-C7：消除 f-string 拼 SQL 模式）。
        # 简单查询已迁移到 SQLAlchemy Core（_read_db_select），见 _base_cols()。
        cols = [
            c.name
            for c in ScreeningHistory.__table__.columns
            if c.name not in {"updated_at", "created_at", "params_snapshot"}
        ]
        return ", ".join("sh." + c for c in cols)

    @functools.cached_property
    def SH_FULL_COLS(self):
        return self.SH_BASE_COLS + ", st.thinking, sh.params_snapshot"

    @staticmethod
    def _base_cols() -> list:
        """ScreeningHistory 基础列（排除审计列），供 SQLAlchemy Core SELECT 使用。"""
        return [
            c
            for c in ScreeningHistory.__table__.columns
            if c.name not in {"updated_at", "created_at", "params_snapshot"}
        ]

    # --- Screening History ---

    async def get_screening_history(self, strategy_name: str | None = None, limit: int | None = 100):
        t = ScreeningHistory.__table__
        stmt = sa.select(*self._base_cols()).select_from(t)
        if strategy_name:
            stmt = stmt.where(t.c.strategy_name == strategy_name)
        stmt = stmt.order_by(t.c.trade_date.desc()).limit(limit)
        return await self._read_db_select(stmt)

    async def get_history_tree(self, offset: int = 0, limit: int | None = 30):
        effective_limit = limit or 30
        # RV-03: append-only 语义下同 (trade_date, strategy_name) 可含多次运行（不同 run_id），
        # 历史树按 (trade_date, strategy_name, run_id) 聚合——「今天跑了 3 次」分别可见可开。
        # COUNT(*) 为该 run 的股票数；展示代表值取 MAX(id)（id 单调递增 = 最近一次命中，
        # run_id 为随机 hex 字典序不能代表时间序，对抗检视 Major-1）。
        # 点击按 trade_date+strategy_name+id 载入（load_history_records 已支持 run_id 过滤）。
        sql = f"""
            SELECT trade_date, strategy_name, run_id, COUNT(*) as cnt, MAX(id) as latest_id
            FROM screening_history
            WHERE trade_date >= CURRENT_DATE - INTERVAL '{REVIEW_STATS_WINDOW_DAYS} days'
            GROUP BY trade_date, strategy_name, run_id
            ORDER BY trade_date DESC, latest_id DESC
            LIMIT $1 OFFSET $2
        """
        return await self._read_db(
            sql,
            (effective_limit, offset),
        )

    async def get_history_records(
        self,
        trade_date: str | datetime.date | None,
        strategy_name: str | None = None,
        run_id: str | None = None,
    ):
        sh = ScreeningHistory.__table__
        st = Base.metadata.tables["screening_thinking"]
        stmt = (
            sa.select(*self._base_cols(), st.c.thinking, sh.c.params_snapshot)
            .select_from(sh)
            .join(st, sh.c.id == st.c.history_id, isouter=True)
        )
        if run_id:
            stmt = stmt.where(sh.c.run_id == run_id)
        else:
            # SC-F1: trade_date 为 DATE 列，调用方（history_mode_mixin）传 ISO/YYYYMMDD
            # 字符串；须在 DAO 边界经 _to_db_date 归一为 date 对象绑定（DAT-26），否则
            # asyncpg 拒绝字符串绑定、错误被 _read_db_select 默认吞成空历史。
            stmt = stmt.where(sh.c.trade_date == self._to_db_date(trade_date))
            if strategy_name:
                stmt = stmt.where(sh.c.strategy_name == strategy_name)
        # BIZ-01: 无 AI 记录 ai_score 为 NULL，Postgres DESC 默认 NULLS FIRST 会把
        # 无分数记录顶到历史视图最前；显式 NULLS LAST 保持「有 AI 分数记录优先」语义。
        stmt = stmt.order_by(sh.c.ai_score.desc().nulls_last())
        return await self._read_db_select(stmt)

    async def get_latest_ai_reviews_bulk(self, ts_codes: list[str]) -> pd.DataFrame:
        """批量取多只股票最近一次落库的 AI 评分与理由（DISTINCT ON id DESC，UX-09 MAJOR-04）。

        取「最近一次 AI 评分」而非全场次聚合：screening_history 为 append-only，
        id 单调递增即最近写入。仅返回 ai_score 非 NULL 的行——无 AI 记录的代码由
        调用方以 None 表达（R21：不得把「没有 AI 评分」渲染成 0 分）。
        """
        if not ts_codes:
            return pd.DataFrame()
        sql_template = (
            "SELECT DISTINCT ON (ts_code) ts_code, ai_score, ai_reason "
            "FROM screening_history WHERE ts_code IN ({placeholders}) AND ai_score IS NOT NULL "
            "ORDER BY ts_code, id DESC"
        )
        return await self.chunked_in_query(self._read_db, sql_template, list(ts_codes))

    async def get_strategy_review_stats(self) -> pd.DataFrame:
        """按 (strategy_name, benchmark_code, trade_date) 返回复盘日组合聚合统计（UX-05）。

        口径（设计 v5 + RV-03）：
        - **最新运行口径（RV-03 显式决策）**：同 (trade_date, strategy_name, ts_code) 取
          **最近一次运行**（DISTINCT ON 3 键 ORDER BY ... id DESC，id 单调递增 = 最近；
          run_id 为随机 hex 字典序不能代表时间序，故弃用 run_id DESC）。append-only
          语义下每 4 键组（含 run_id）是一行，DISTINCT 从死逻辑变真逻辑，消除被淘汰
          股票行/多次运行加权残留。
        - 指标独立 N：t1_pct / t5_pct / alpha 各以非 NULL 股票独立聚类求日组合均值与有效
          样本数（AVG/COUNT 自动忽略 NULL，四审 M4）。
        - 胜率：prediction_result 为 WIN/LOSS 的逐股计数（样例单位=股票行，跨日由消费端累计，
          与日序列 N 独立，四审 M2）。
        - NULL 基准：benchmark_code 为 NULL 的历史行自成一组（UI 归入「基准未知」组）。
        - D3-01 否决隔离：AI 明确否决（``ai_status='rejected'``，旧行
          ``conclusion_label='reject'``）的行在「最近运行」去重**之后**排除，不计入推荐
          持仓的胜率/收益；去重前过滤会让同键旧推荐在新否决后复活。
        - 窗口：近 REVIEW_STATS_WINDOW_DAYS 天，与 get_history_tree 共用常量。
        全 SQLAlchemy Core（参数化 window_days），无 SQL 注入（R4）。
        """
        sh = ScreeningHistory.__table__
        latest = (
            sa.select(
                sh.c.id,
                sh.c.trade_date,
                sh.c.strategy_name,
                sh.c.ts_code,
                sh.c.benchmark_code,
                sh.c.t1_pct,
                sh.c.t5_pct,
                sh.c.alpha,
                sh.c.prediction_result,
                # D3-01：否决行隔离所需的 AI 状态列（过滤在快照之外）。
                sh.c.ai_status,
                sh.c.conclusion_label,
            )
            .where(
                sh.c.trade_date
                >= sa.func.current_date() - sa.bindparam("window_days", REVIEW_STATS_WINDOW_DAYS, type_=sa.INTEGER)
            )
            # RV-03: DISTINCT ON (trade_date, strategy_name, ts_code) ORDER BY ... id DESC
            # （id 单调 = 最近一次运行；DISTINCT ON 要求 ORDER BY 列在 select list，故含 id）
            .ext(distinct_on(sh.c.trade_date, sh.c.strategy_name, sh.c.ts_code))
            .order_by(sh.c.trade_date, sh.c.strategy_name, sh.c.ts_code, sh.c.id.desc())
            .subquery("latest_review_stats")
        )
        stmt = (
            sa.select(
                latest.c.trade_date,
                latest.c.strategy_name,
                latest.c.benchmark_code,
                sa.func.count().label("daily_cnt"),
                sa.func.avg(latest.c.t1_pct).label("t1_mean"),
                sa.func.count(latest.c.t1_pct).label("t1_n"),
                sa.func.avg(latest.c.t5_pct).label("t5_mean"),
                sa.func.count(latest.c.t5_pct).label("t5_n"),
                sa.func.avg(latest.c.alpha).label("alpha_mean"),
                sa.func.count(latest.c.alpha).label("alpha_n"),
                sa.func.count().filter(latest.c.prediction_result == "WIN").label("win_cnt"),
                sa.func.count().filter(latest.c.prediction_result == "LOSS").label("loss_cnt"),
            )
            .select_from(latest)
            .where(_recommended_scope(latest.c))
            .group_by(latest.c.trade_date, latest.c.strategy_name, latest.c.benchmark_code)
            .order_by(latest.c.strategy_name, latest.c.benchmark_code, latest.c.trade_date)
        )
        return await self._read_db_select(stmt)

    async def get_ai_attribution_stats(self) -> pd.DataFrame:
        """按 (strategy_name, benchmark_code, has_ai, trade_date) 返回 AI 归因日组合聚合（BIZ-04 第二层）。

        口径与 ``get_strategy_review_stats`` 对齐（设计 v5 + RV-03）：
        - **最新运行口径（RV-03）**：同 (trade_date, strategy_name, ts_code) 取最近一次
          运行（DISTINCT ON ... ORDER BY ... id DESC，id 单调 = 最近；弃用 run_id DESC）。
        - has_ai 分组：``ai_score IS NOT NULL`` 视为「历史上真实发生的 AI 判断」组
          （AI 启用且产生结论），NULL 为无 AI 组。代理口径局限见 ADR-0009（无 AI 组可能
          混入「AI 启用但失败/未确认」记录；组间差异含自选择偏差，相关非因果）。
        - 指标独立 N：t1_pct / t5_pct / alpha 各以非 NULL 股票独立聚类求日组合均值与有效
          样本数（AVG/COUNT 自动忽略 NULL）。
        - 胜率：prediction_result 为 WIN/LOSS 的逐股计数。
        - D3-01 否决隔离：AI 明确否决的行在「最近运行」去重**之后**排除，不进入 AI 组
          （否则否决 0 分会拉低 AI 选股组 Alpha/胜率）；``has_ai`` 仍按 ``ai_score IS NOT
          NULL`` 定义，只在推荐行上计算。
        - 窗口：近 REVIEW_STATS_WINDOW_DAYS 天。
        全 SQLAlchemy Core（参数化 window_days），无 SQL 注入（R4）。
        """
        sh = ScreeningHistory.__table__
        latest = (
            sa.select(
                sh.c.id,
                sh.c.trade_date,
                sh.c.strategy_name,
                sh.c.ts_code,
                sh.c.benchmark_code,
                sh.c.ai_score,
                sh.c.t1_pct,
                sh.c.t5_pct,
                sh.c.alpha,
                sh.c.prediction_result,
                # D3-01：否决行隔离所需的 AI 状态列（has_ai 分组只在推荐行上计算）。
                sh.c.ai_status,
                sh.c.conclusion_label,
            )
            .where(
                sh.c.trade_date
                >= sa.func.current_date() - sa.bindparam("window_days", REVIEW_STATS_WINDOW_DAYS, type_=sa.INTEGER)
            )
            # RV-03: DISTINCT ON ... ORDER BY ... id DESC（id 单调 = 最近一次运行；
            # DISTINCT ON 要求 ORDER BY 列在 select list，故含 id）
            .ext(distinct_on(sh.c.trade_date, sh.c.strategy_name, sh.c.ts_code))
            .order_by(sh.c.trade_date, sh.c.strategy_name, sh.c.ts_code, sh.c.id.desc())
            .subquery("latest_ai_attribution")
        )
        has_ai = latest.c.ai_score.isnot(None).label("has_ai")
        stmt = (
            sa.select(
                latest.c.trade_date,
                latest.c.strategy_name,
                latest.c.benchmark_code,
                has_ai,
                sa.func.count().label("daily_cnt"),
                sa.func.avg(latest.c.t1_pct).label("t1_mean"),
                sa.func.count(latest.c.t1_pct).label("t1_n"),
                sa.func.avg(latest.c.t5_pct).label("t5_mean"),
                sa.func.count(latest.c.t5_pct).label("t5_n"),
                sa.func.avg(latest.c.alpha).label("alpha_mean"),
                sa.func.count(latest.c.alpha).label("alpha_n"),
                sa.func.count().filter(latest.c.prediction_result == "WIN").label("win_cnt"),
                sa.func.count().filter(latest.c.prediction_result == "LOSS").label("loss_cnt"),
            )
            .select_from(latest)
            .where(_recommended_scope(latest.c))
            .group_by(latest.c.trade_date, latest.c.strategy_name, latest.c.benchmark_code, has_ai)
            .order_by(latest.c.strategy_name, latest.c.benchmark_code, has_ai, latest.c.trade_date)
        )
        return await self._read_db_select(stmt)

    async def get_pending_reviews(self):
        t = ScreeningHistory.__table__
        stmt = (
            sa.select(*self._base_cols())
            .select_from(t)
            .where(
                sa.or_(
                    t.c.review_status.in_([REVIEW_STATUS_PENDING, REVIEW_STATUS_T1_DONE]),
                    t.c.review_status.is_(None),
                ),
                t.c.trade_date >= sa.func.current_date() - sa.text("INTERVAL '90 days'"),
            )
            .order_by(t.c.created_at.desc())
            .limit(500)
        )
        df = await self._read_db_select(stmt)
        if df is None or df.empty:
            return []
        return df.to_dict("records")

    # --- Data fetch for logic: 日期形参在 DAO 边界显式转为 date（DAT-26） ---
    # 调用方（data_processor/data_provider）以 8 位 YYYYMMDD 字符串作为 context key，
    # 不能改其格式；只在 DAO 边界经 BaseDao._to_db_date 显式转成 date 对象供 _read_db 绑定。

    # --- Internal: Resolve latest trade date from DB (Defense in Depth) ---
    async def _get_latest_closed_trade_date(self) -> datetime.date | None:
        """返回最近已收盘交易日（date 对象）。DAT-26: 直接返回 date，不再 str()。"""
        df = await self._read_db("SELECT MAX(trade_date) as max_td FROM daily_quotes")
        if df is not None and not df.empty:
            val = df["max_td"].iloc[0]
            if val is not None and not (isinstance(val, float) and val != val):
                return typing.cast(datetime.date, val)
        return None

    # --- Screening Data Fetch for Logic ---
    def _build_screening_sql(self, *, require_close: bool = True) -> str:
        # review03-C7: SQL 模板为模块级静态常量，__CLOSE_COND__ 仅由 require_close
        # 布尔决定两种受控片段（空串 / "q.close IS NOT NULL...\nAND "），无用户输入，
        # 避免 f-string 拼 SQL 模式（列名亦来自 ORM 元数据，非拼接点）。
        # DAT-01: __STOCK_ALIVE_CONDITION__ 由 stock_alive_condition() 唯一正本渲染。
        close_clause = "q.close IS NOT NULL\n                 AND " if require_close else ""
        sql = _SCREENING_SQL_TEMPLATE.replace("__CLOSE_COND__", close_clause)
        sql = sql.replace("__STOCK_ALIVE_CONDITION__", stock_alive_condition(alias="b.", as_of="$5"))
        # review09-24-dim01-major01: is_delisting 派生列经 _delisting_flag_expr 唯一正本渲染，
        # as-of 复用既有 $5（恒等于 trade_date），不新增参数位。
        sql = sql.replace("__DELISTING_FLAG__", _delisting_flag_expr("$5"))
        # D12-002: is_st 三态 + 名称来源列经 _st_columns_sql 唯一正本渲染（无用户输入）。
        return sql.replace("__ST_COLUMNS__", _st_columns_sql())

    async def get_screening_data(self, trade_date: str | datetime.date | None = None):
        # DS-05: screening ⊂ fundamental（同模板唯差 close 条件），由全集内存派生，
        # 收敛两遍几乎相同的全市场 JOIN 为一遍。origin 的 suppression/错误传播语义
        # 由 get_fundamental_screening_data 继承（suppress_errors=False 同源）。
        return _derive_screening_from_fundamental(await self.get_fundamental_screening_data(trade_date))

    async def get_fundamental_screening_data(self, trade_date: str | datetime.date | None = None):
        if not trade_date:
            trade_date = await self._get_latest_closed_trade_date()
        if not trade_date:
            logger.warning("[ScreenerDao] No trade_date available for fundamental screening data query")
            return pd.DataFrame()
        sql = self._build_screening_sql(require_close=False)
        td = self._to_db_date(trade_date)
        return await self._read_db(sql, (td,) * 6, suppress_errors=False)

    def _build_screening_sql_range(self, *, require_close: bool = True) -> str:
        # review03-C7: 同 _build_screening_sql，__CLOSE_COND__ 仅由 require_close
        # 布尔决定两种受控片段，避免 f-string 拼 SQL 模式。
        # DAT-01: __STOCK_ALIVE_CONDITION__ 由 stock_alive_condition() 唯一正本渲染。
        close_clause = "q.close IS NOT NULL AND " if require_close else ""
        sql = _SCREENING_SQL_RANGE_TEMPLATE.replace("__CLOSE_COND__", close_clause)
        sql = sql.replace(
            "__STOCK_ALIVE_CONDITION__",
            stock_alive_condition(alias="b.", as_of="cal.cal_date"),
        )
        # review09-24-dim01-major01: is_delisting 派生列 as-of 用 cal.cal_date（逐交易日 PIT），
        # 与 name-history 财务等 LATERAL 子查询同模式，不得复用单日版 $5。
        sql = sql.replace("__DELISTING_FLAG__", _delisting_flag_expr("cal.cal_date"))
        # D12-002: is_st 三态 + 名称来源列（与单日版同一正本，as-of 由 LATERAL 条件承载）。
        return sql.replace("__ST_COLUMNS__", _st_columns_sql())

    async def get_screening_data_range(self, start_date: str, end_date: str, max_rows: int | None = None):
        # DS-05: 同 get_screening_data，由区间全集派生，消除 preload_range 双份 150 万行
        # 内存峰值与 DB 两遍 JOIN。护栏 max_rows 应用于全集查询（较松那份，行数更多），
        # 超限仍由 _read_db 抛 ValueError 驱动降级逐日——护栏语义变化见 PR 说明。
        return _derive_screening_from_fundamental(
            await self.get_fundamental_screening_data_range(start_date, end_date, max_rows=max_rows)
        )

    async def get_fundamental_screening_data_range(self, start_date: str, end_date: str, max_rows: int | None = None):
        """区间全集预载（max_rows 护栏下推 SQL LIMIT）。

        ``suppress_errors=False``：与单日版 ``get_fundamental_screening_data`` 同口径
        （R21）——DB 读取失败必须传播，不得吞成空 DataFrame 让回测把「查询失败」
        伪装成「区间无数据」（调用方 ``BacktestDataProvider`` 以
        ``gather(return_exceptions=True)`` 收集异常并显式降级逐日查询）。
        """
        sql = self._build_screening_sql_range(require_close=False)
        return await self._read_db(
            sql,
            (self._to_db_date(start_date), self._to_db_date(end_date)),
            max_rows=max_rows if max_rows is not None else _MAX_SCREENING_RANGE_ROWS,
            suppress_errors=False,
        )

    # --- Review Manager Methods ---

    async def get_pending_predictions(self, date_threshold: str | datetime.date):
        """Get predictions that have no result yet since the date_threshold.

        BIZ-01: 不再以 ``ai_score > 0`` 过滤——纯数学策略（enable_ai_analysis=False）
        与无 AI 用户的记录没有 ai_score 列（落库为 NULL），此前被永久排除在复盘池外。
        AI 学习样例（get_learning_context）已单独用 prediction_result + alpha + ai_score
        过滤，不会被非 AI 记录污染。
        """
        sql = """
            SELECT id, trade_date, ts_code, ai_score, ai_reason
            FROM screening_history
            WHERE trade_date >= $1
              AND (review_status IN ($2, $3) OR review_status IS NULL)
            ORDER BY trade_date DESC
        """
        # D03-F03: screening_history.trade_date 为 DATE 列，通用绑定层不再按外观猜测
        # 日期，故在 DAO 边界显式归一（ISO / 8 位 YYYYMMDD 串 → datetime.date）。
        df = await self._read_db(
            sql,
            (self._to_db_date(date_threshold), REVIEW_STATUS_PENDING, REVIEW_STATUS_T1_DONE),
        )
        return df if df is not None else pd.DataFrame()

    async def expire_stale_pending(self, lookback_trade_days: int = 60) -> int:
        """RV-11: 常驻过期清扫——把超窗且从未完成 T+1 的 PENDING/NULL 记录置 EXPIRED。

        语义与迁移 0026 逐字对齐（防口径漂移）：以 ``trade_cal`` 锚定最近
        ``lookback_trade_days`` 个交易日（OFFSET :lookback 取第 N 个交易日前的
        日期），清理 ``review_status IN (PENDING, NULL)`` 且 ``t1_pct IS NULL``
        且 ``trade_date`` 早于该锚点的记录。T1_DONE（已过 T+1）不动——T+5 回填
        通道继续兜底。D3-10: T1_DONE 中长期无法定稿（停牌/退市/行情缺口）的记录
        由 ``ReviewManager.backfill_horizon_returns`` 经 ``mark_review_terminal``
        转入终态，本方法不处理。迁移 0026 负责存量的一次性清理，本方法负责迁移后的增量
        清理，防止僵尸 PENDING 无限累积挤占 ``get_pending_reviews`` 的 LIMIT 500
        配额。返回清理行数。

        外部 DB 失败按说明日志记录并返回 0（幂等，次日重试）；引擎 disposed 由
        ``_guarded_begin`` + EngineDisposedError 上抛（R5）。SQLAlchemy Core
        参数化（R4，无字符串拼接）。
        """
        self._check_engine(context="write")
        t = ScreeningHistory.__table__
        tc = Base.metadata.tables["trade_cal"]  # RV-11: 复用元数据表对象（无 ORM 类，走 metadata）
        # 60 个交易日前锚点：取最近第 lookback_trade_days 个交易日（含）之后的首个
        # 更早日期。OFFSET lookback-1 表示跳过最近 lookback-1 个交易日，取第
        # lookback 个交易日——与 0026 的 OFFSET $1 语义一致（历史上用常量 60-1=59）。
        anchor_subq = (
            sa.select(tc.c.cal_date)
            .where(
                tc.c.is_open == 1,
                tc.c.cal_date <= sa.func.current_date(),
            )
            .order_by(tc.c.cal_date.desc())
            .offset(lookback_trade_days - 1)
            .limit(1)
            .scalar_subquery()
        )
        stmt = (
            sa.update(t)
            .values(review_status=REVIEW_STATUS_EXPIRED)
            .where(
                sa.or_(t.c.review_status == REVIEW_STATUS_PENDING, t.c.review_status.is_(None)),
                t.c.t1_pct.is_(None),
                t.c.trade_date < anchor_subq,
            )
        )
        try:
            async with self._guarded_begin() as tx_conn:
                result = await tx_conn.execute(stmt)
                count = result.rowcount
        except EngineDisposedError:
            raise
        except Exception as exc:
            logger.warning(
                "[ScreenerDao] Stale pending expiry failed (%s), retry next run",
                safe_error(exc),
            )
            return 0
        if count:
            logger.warning(
                "[ScreenerDao] Expired %d stale pending review records (RV-11 stale cleanup).",
                count,
            )
        return count

    async def get_unfilled_horizon_predictions(self, limit: int = 2000) -> list[dict]:
        """D2-4: 返回已过 T+1、但 T+5 仍未回填的复盘记录（id, ts_code, trade_date）。

        限定 ``review_status='T1_DONE'``：只回填"已过 T+1"的记录，避免把 pending
        （T+1 未做）提前置 COMPLETED 而从 ``get_pending_predictions`` 池中掉出、
        导致 T+1 永久缺失。按 trade_date 升序先补最旧（优先修复 AI 学习样本），
        LIMIT 封顶单次工作量，超出的次日继续，天然覆盖全部历史。
        T+{horizon} 成熟度（t0 + horizon 是否落在最新行情内）由调用方
        ``ReviewManager.backfill_horizon_returns`` 判定，故本方法不重复过滤。

        D3-10: 无法定稿的记录由调用方经 ``mark_review_terminal`` 转入
        SUSPENDED_AT_T5 / DELISTED / STALE_UNRESOLVED 终态后自动退出本候选池，
        不再以 ``ORDER BY trade_date ASC LIMIT`` 永久占据头部配额。
        """
        t = ScreeningHistory.__table__
        stmt = (
            sa.select(t.c.id, t.c.ts_code, t.c.trade_date)
            .select_from(t)
            .where(
                t.c.review_status == REVIEW_STATUS_T1_DONE,
                t.c.t5_pct.is_(None),
            )
            .order_by(t.c.trade_date.asc())
            .limit(limit)
        )
        df = await self._read_db_select(stmt)
        return df.to_dict("records") if df is not None and not df.empty else []

    async def get_unfilled_t1_predictions(self, limit: int = 2000) -> list[dict]:
        """BIZ-03: 返回仍缺 T+1 的 PENDING/NULL 记录（id, ts_code, trade_date）。

        与 ``get_unfilled_horizon_predictions`` 对称：``run_review`` 的 10 交易日
        窗口只覆盖近期，长期未启动应用产生的 PENDING 记录由本通道兜底，避免
        T+1 永久缺失。限定 ``review_status IN (PENDING, NULL)`` 且 ``t1_pct IS NULL``；
        T+1 成熟度（t0 + 1 是否落在最新行情内）由调用方
        ``ReviewManager.backfill_t1_returns`` 判定，故本方法不重复过滤。
        按 trade_date 升序先补最旧（优先修复 AI 学习样本），LIMIT 封顶单次工作量，
        超出的次日继续，天然覆盖全部历史。
        """
        t = ScreeningHistory.__table__
        stmt = (
            sa.select(t.c.id, t.c.ts_code, t.c.trade_date)
            .select_from(t)
            .where(
                sa.or_(t.c.review_status == REVIEW_STATUS_PENDING, t.c.review_status.is_(None)),
                t.c.t1_pct.is_(None),
            )
            .order_by(t.c.trade_date.asc())
            .limit(limit)
        )
        df = await self._read_db_select(stmt)
        return df.to_dict("records") if df is not None and not df.empty else []

    async def get_unlabeled_predictions(self, limit: int = 2000) -> list[dict]:
        """RV-04: 返回「数值已齐、标签未定稿」的复盘记录（id, ts_code, trade_date, t5_pct）。

        限定 ``review_status='T1_DONE'`` 且 ``t5_pct IS NOT NULL`` 且 ``alpha IS NULL``：
        基准缺失时数值-only 解耦写入（RV-04）与 #1097 迁移重置的历史行均落入本通道，
        由 ``ReviewManager.backfill_horizon_returns`` 补定稿标签。与
        ``get_unfilled_horizon_predictions``（A 类缺数值）分池独立 LIMIT，
        防止历史 B 类堆积挤占 A 类候选（对抗检视：合并池会按 trade_date asc
        让老记录排满 LIMIT 饿死新记录）。
        """
        t = ScreeningHistory.__table__
        stmt = (
            sa.select(t.c.id, t.c.ts_code, t.c.trade_date, t.c.t5_pct)
            .select_from(t)
            .where(
                t.c.review_status == REVIEW_STATUS_T1_DONE,
                t.c.t5_pct.isnot(None),
                t.c.alpha.is_(None),
            )
            .order_by(t.c.trade_date.asc())
            .limit(limit)
        )
        df = await self._read_db_select(stmt)
        return df.to_dict("records") if df is not None and not df.empty else []

    @log_async_operation(
        operation_name="ScreenerDao.finalize_prediction_label",
        threshold_ms=PerfThreshold.DB_SINGLE_QUERY,
    )
    async def finalize_prediction_label(
        self,
        record_id: int,
        *,
        label: str,
        index_pct: float,
        benchmark_code: str,
        alpha: float,
        conn: typing.Any = None,
    ):
        """RV-04: 幂等定稿单条记录的复盘标签并推进 review_status 为 COMPLETED。

        WHERE 带 ``alpha IS NULL`` 守卫 → 已定稿标签（含并发方先写）不会被覆盖；
        数值列（t5_pct 等）不在写入集，与 backfill_t5_prediction 的数值通道互补：
        数值回填（WHERE t5_pct IS NULL）与标签定稿（WHERE alpha IS NULL）各自幂等。
        """
        self._check_engine()
        table = Base.metadata.tables.get("screening_history")
        if table is None:
            logger.error("[ScreenerDao] Table screening_history not found in SQLAlchemy metadata.")
            return

        values: dict[str, typing.Any] = {
            "prediction_result": label,
            "index_pct": index_pct,
            "benchmark_code": benchmark_code,
            "alpha": alpha,
            "review_status": REVIEW_STATUS_COMPLETED,
        }
        stmt = sa.update(table).where(table.c.id == record_id, table.c.alpha.is_(None)).values(**values)

        # DAT-01: 维护事件放行后复查引擎，防范 conn 路径 TOCTOU
        await self._wait_maintenance_guard(context="finalize_prediction_label")
        if conn is not None:
            await conn.execute(stmt)
        else:
            try:
                async with self._guarded_begin() as tx_conn:
                    await tx_conn.execute(stmt)
            except EngineDisposedError:
                raise
            except Exception as e:
                logger.warning("[ScreenerDao] Failed to finalize label for record %s: %s", record_id, safe_error(e))

    @log_async_operation(
        operation_name="ScreenerDao.backfill_t5_prediction",
        threshold_ms=PerfThreshold.DB_SINGLE_QUERY,
    )
    async def backfill_t5_prediction(
        self,
        record_id: int,
        t5_pct: float,
        t5_price: float | None,
        *,
        label: str | None = None,
        index_pct: float | None = None,
        benchmark_code: str | None = None,
        alpha: float | None = None,
        conn: typing.Any = None,
    ):
        """D2-4: 幂等回填单条记录的 T+5 并按标签成熟度推进 review_status。

        WHERE 带 ``t5_pct IS NULL`` → 与 ``run_review`` 同批并行也不会重复/覆盖已填值。

        D4-M4: 新增可选 label/index_pct/benchmark_code/alpha，供 backfill_horizon_returns
        在 T+5 成熟回填时同步定稿 T+5 窗口标签（run_review 在 T+5 未成熟时仅打 DRAW 占位）。
        均为 None 时保持 D2-4 既有纯数值回填语义，不覆盖既有列。

        RV-04: label 为 None（基准缺失的数值-only 解耦写入）时 status 停留 ``T1_DONE``
        而非 COMPLETED——标签未定稿的记录须留在补标签通道（get_unlabeled_predictions）
        的候选池内，且不进入学习/统计消费方（均要求 alpha IS NOT NULL）。
        """
        self._check_engine()
        table = Base.metadata.tables.get("screening_history")
        if table is None:
            logger.error("[ScreenerDao] Table screening_history not found in SQLAlchemy metadata.")
            return

        values_: dict[str, typing.Any] = {
            "t5_pct": t5_pct,
            "t5_price": t5_price,
            "review_status": REVIEW_STATUS_COMPLETED if label is not None else REVIEW_STATUS_T1_DONE,
        }
        if label is not None:
            values_["prediction_result"] = label
        if index_pct is not None:
            values_["index_pct"] = index_pct
        if benchmark_code is not None:
            values_["benchmark_code"] = benchmark_code
        if alpha is not None:
            values_["alpha"] = alpha

        stmt = sa.update(table).where(table.c.id == record_id, table.c.t5_pct.is_(None)).values(**values_)

        # DAT-01: 维护事件放行后复查引擎，防范 conn 路径 TOCTOU
        await self._wait_maintenance_guard(context="backfill_t5_prediction")
        if conn is not None:
            await conn.execute(stmt)
        else:
            try:
                async with self._guarded_begin() as tx_conn:
                    await tx_conn.execute(stmt)
            except EngineDisposedError:
                raise
            except Exception as e:
                logger.warning("[ScreenerDao] Failed to backfill T+5 for record %s: %s", record_id, safe_error(e))

    @log_async_operation(
        operation_name="ScreenerDao.mark_review_terminal",
        threshold_ms=PerfThreshold.DB_SINGLE_QUERY,
    )
    async def mark_review_terminal(
        self,
        record_id: int,
        status: str,
        *,
        conn: typing.Any = None,
        clear_numeric: bool = False,
    ):
        """D3-10: 把无法定稿 T+5 的 T1_DONE 记录转入终态（默认只改状态）。

        - 允许状态：``REVIEW_TERMINAL_STATUSES``（SUSPENDED_AT_T5 / DELISTED /
          STALE_UNRESOLVED），非法值直接 ``ValueError``（边界校验，避免拼写漂移）。
        - WHERE 限定 ``T1_DONE`` 且「缺 T+5 数值 或 数值已齐但 alpha 未定稿」：
          不会触碰 COMPLETED；并发方先写入时会退化为 0 行更新（幂等）。
        - ``clear_numeric=True``：B 类记录被停牌证据推翻时，一并清空已知不可信的
          t5_pct/t5_price/alpha/index_pct，避免无状态过滤的统计聚合继续计入（R21）。
        - R21 存量清理：历史占位 ``prediction_result='DRAW'`` 且 ``alpha IS NULL``
          （T+5 从未定稿）转终态时同步置 NULL；已定稿 DRAW（alpha 非空）不受影响。
        """
        self._check_engine()
        if status not in REVIEW_TERMINAL_STATUSES:
            raise ValueError(f"[ScreenerDao] invalid terminal review status: {status!r}")
        table = Base.metadata.tables.get("screening_history")
        if table is None:
            logger.error("[ScreenerDao] Table screening_history not found in SQLAlchemy metadata.")
            return

        values: dict[str, typing.Any] = {
            "review_status": status,
            "prediction_result": sa.case(
                (
                    sa.and_(table.c.prediction_result == "DRAW", table.c.alpha.is_(None)),
                    sa.null(),
                ),
                else_=table.c.prediction_result,
            ),
        }
        if clear_numeric:
            # D3-10: B 类（数值已落库）若被停牌证据推翻，已知不可信的 T+5 数值必须清空，
            # 否则 get_strategy_review_stats 无状态过滤的 AVG/COUNT 会继续污染均值（R21）。
            values.update({"t5_pct": None, "t5_price": None, "alpha": None, "index_pct": None})
        stmt = (
            sa.update(table)
            .where(
                table.c.id == record_id,
                table.c.review_status == REVIEW_STATUS_T1_DONE,
                sa.or_(
                    table.c.t5_pct.is_(None),
                    sa.and_(table.c.t5_pct.isnot(None), table.c.alpha.is_(None)),
                ),
            )
            .values(**values)
        )

        # DAT-01: 维护事件放行后复查引擎，防范 conn 路径 TOCTOU
        await self._wait_maintenance_guard(context="mark_review_terminal")
        if conn is not None:
            await conn.execute(stmt)
        else:
            try:
                async with self._guarded_begin() as tx_conn:
                    await tx_conn.execute(stmt)
            except EngineDisposedError:
                raise
            except Exception as e:
                logger.warning(
                    "[ScreenerDao] Failed to mark review terminal for record %s: %s",
                    record_id,
                    safe_error(e),
                )

    async def get_learning_context(
        self,
        limit: int = 3,
        is_win: bool = True,
        as_of: datetime.date | datetime.datetime | None = None,
        strategy_name: str | None = None,
    ):
        """Return top WIN/LOSS samples for few-shot learning.

        ``strategy_name`` 非空时只取同策略样本：不同策略的选股逻辑与持有周期假设不同，
        跨策略 few-shot 会让模型学到错误的「特征 → 收益」映射（BIZ-01 排除纯数学记录
        是同一动机的策略维度延伸）。

        D4-M5 维护契约：下方 WHERE 的 ``review_status == REVIEW_STATUS_COMPLETED`` +
        ``t5_pct.isnot(None)`` 过滤保证样本的 T+5 复盘窗口已成熟、标签已定稿。调用方
        ``AIStrategyMixin.resolve_learning_cutoff`` 传入的 ``as_of`` 是**按交易日历 T+5
        成熟性计算的排他 cutoff**（样本 T+5 实际收盘日严格早于决策日）；日历覆盖不足以
        证明成熟性时调用方关闭历史学习注入，不退化到自然日偏移（D3-07 / R24）。

        D4-M3 修复：返回列改为**事后可观察事实**——``id``（供调用方记录注入样本 ID）、
        板块 ``industry``、T0 估值 ``pe_ttm``、与 alpha 同窗口的 ``t5_pct``、同期基准收益
        ``index_pct``。**不再返回 ``ai_reason``**（T0 事前理由注入 few-shot 会造成自我强化，
        且 AI-03 自由文本注入通道随之关闭）。ORDER BY 次键由 ``t1_pct`` 改为 ``t5_pct``，
        与 alpha 同窗口，避免收益口径混排。

        D03-F04：资格过滤与「最近一次运行」去重统一由 :func:`_build_learning_snapshot`
        承载，**WIN/LOSS 标签过滤放在快照之外**。若标签先于去重施加，同键旧 WIN 会在新
        LOSS 运行后仍被单独取出（旧标签复活），与总体统计口径分叉。

        D3-01：AI 明确否决的行在快照之外经 :func:`_recommended_scope` 排除——否决股
        （如被排雷后暴跌）不得作为「AI 选股失败样本」注入 few-shot，反向污染模型判断。
        """
        label = "WIN" if is_win else "LOSS"
        t = Base.metadata.tables["screening_history"]
        order_dir = sa.desc if is_win else sa.asc
        if as_of is not None and isinstance(as_of, datetime.datetime):
            as_of = as_of.date()
        # RV-03/D03-F04: append-only 下同日同股多 run 会重复取样——先按
        # (trade_date, strategy_name, ts_code) 去重取**最近一次运行**，再按标签取极值样本，
        # 避免同名样本重复挤占 few-shot 多样性，也避免旧标签在新运行后复活。
        latest = _build_learning_snapshot(t, as_of=as_of, strategy_name=strategy_name)
        stmt = sa.select(
            latest.c.id,
            latest.c.ts_code,
            latest.c.name,
            latest.c.industry,
            latest.c.pe_ttm,
            latest.c.alpha,
            latest.c.t5_pct,
            latest.c.index_pct,
            latest.c.ai_score,
            latest.c.benchmark_code,
        ).where(latest.c.prediction_result == label, _recommended_scope(latest.c))
        # D4-M3: 次键与 alpha 同为 T+5 窗口，避免「T+5 超额 + T+1 单日」口径混排。
        stmt = stmt.order_by(order_dir(latest.c.alpha), order_dir(latest.c.t5_pct)).limit(limit)
        df = await self._read_db_select(stmt)
        return df if df is not None else pd.DataFrame()

    async def get_learning_context_stats(
        self,
        as_of: datetime.date | datetime.datetime | None = None,
        strategy_name: str | None = None,
    ):
        """返回 few-shot 学习样本的总体统计（BIZ/D4-M3 偏差二兜底）。

        极值样本（top WIN + top LOSS）不代表分布全貌；把样本总数、alpha 中位数与胜率
        一并注入 prompt，让模型知道 top 样本是尾部而非默认表现，避免高估自身识别
        极端机会的能力并难以校准置信度。

        D03-F04：统计与 :meth:`get_learning_context` 共用 :func:`_build_learning_snapshot`
        的「最近研究快照」关系与资格过滤，``total`` 计独立研究键而非重跑次数——否则同键
        30 次重跑会让 ``total`` 虚高穿透 ``REVIEW_MIN_SAMPLE`` 门槛。

        D3-01：AI 明确否决的行在快照之外排除（与样本查询同一谓词），总体胜率/Alpha
        不把否决股计入推荐表现。
        """
        t = Base.metadata.tables["screening_history"]
        if as_of is not None and isinstance(as_of, datetime.datetime):
            as_of = as_of.date()
        # 与样本查询同一关系：先按三键取最近一次运行，再对快照做 COUNT / 胜负 / 均值 / 中位数。
        latest = _build_learning_snapshot(t, as_of=as_of, strategy_name=strategy_name)
        stmt = (
            sa.select(
                sa.func.count().label("total"),
                sa.func.count().filter(latest.c.prediction_result == "WIN").label("win_cnt"),
                sa.func.count().filter(latest.c.prediction_result == "LOSS").label("loss_cnt"),
                sa.func.avg(latest.c.alpha).label("alpha_mean"),
                sa.func.percentile_cont(0.5).within_group(latest.c.alpha).label("alpha_median"),
            )
            .select_from(latest)
            .where(_recommended_scope(latest.c))
        )
        df = await self._read_db_select(stmt)
        if df is None or df.empty:
            return None
        row = df.iloc[0]
        return {
            "total": int(row["total"]),
            "win_cnt": int(row["win_cnt"] or 0),
            "loss_cnt": int(row["loss_cnt"] or 0),
            "alpha_mean": row["alpha_mean"],
            "alpha_median": row["alpha_median"],
        }

    @log_async_operation(
        operation_name="ScreenerDao.update_prediction_result",
        threshold_ms=PerfThreshold.DB_SINGLE_QUERY,
    )
    async def update_prediction_result(
        self,
        record_id: int,
        pct: float,
        label: str | None,
        *,
        t1_price: float | None = None,
        t5_pct: float | None = None,
        t5_price: float | None = None,
        index_pct: float | None = None,
        benchmark_code: str | None = None,
        alpha: float | None = None,
        review_status: str | None = None,
        conn: typing.Any = None,
        guard_t1: bool = False,
    ):
        """Update review metrics and advance review_status according to available horizons.

        ``guard_t1``：T+1 幂等守卫。为 True 时 UPDATE 的 WHERE 追加 ``t1_pct IS NULL``，
        与 T+5 回填 ``backfill_t5_prediction`` 的 ``t5_pct IS NULL`` 语义对称，避免同时写入方
        （run_review 窗内新写）把 stale T+1 回填已填/正在填的值重复覆盖。
        默认 False：run_review 会对 T1_DONE 记录二次调用以补 T+5，此时 t1_pct 已非 NULL，
        必须允许覆盖，故仅 stale T+1 回填路径（``ReviewManager.backfill_t1_returns``）启用守卫。
        RV-04: ``label=None`` 表示标签未定稿（基准缺失的数值-only 解耦写入），
        prediction_result 置 NULL（R21 缺失值语义），调用方须显式传 review_status。
        """
        self._check_engine()
        effective_status = review_status
        if effective_status is None:
            effective_status = REVIEW_STATUS_COMPLETED if t5_pct is not None else REVIEW_STATUS_T1_DONE

        table = Base.metadata.tables.get("screening_history")
        if table is None:
            logger.error("[ScreenerDao] Table screening_history not found in SQLAlchemy metadata.")
            return

        values: dict[str, typing.Any] = {
            "t1_pct": pct,
            "prediction_result": label,
            "t1_price": t1_price,
            "t5_pct": t5_pct,
            "t5_price": t5_price,
            "index_pct": index_pct,
            "alpha": alpha,
            "review_status": effective_status,
        }
        # D2-5：基准仅在本复盘拉取到响应对齐的 index_pct 后写入；None 表示调用方无基准上下文
        # （如 T+5 回填），保持既有值不动，避免用 NULL 覆写已落库的基准。
        if benchmark_code is not None:
            values["benchmark_code"] = benchmark_code

        stmt = sa.update(table).where(table.c.id == record_id).values(**values)
        if guard_t1:
            # BIZ-03 幂等守卫：仅 stale T+1 回填启用，防止把已填/正在填的 t1_pct 重复覆盖。
            stmt = stmt.where(table.c.t1_pct.is_(None))

        # DAT-01: 与 base_dao 一致，维护事件放行后复查引擎，防范 conn 路径 TOCTOU
        # （conn 由裸 engine.begin() 提供，无 _guarded_begin 守卫，须在此复查）
        await self._wait_maintenance_guard(context="update_prediction_result")
        if conn is not None:
            await conn.execute(stmt)
        else:
            try:
                async with self._guarded_begin() as tx_conn:
                    await tx_conn.execute(stmt)
            except EngineDisposedError:
                raise
            except Exception as e:
                logger.warning("[ScreenerDao] Failed to update prediction result: %s", safe_error(e))

    async def save_screening_results(self, records: list[dict | tuple] | None) -> int:
        """批量 UPSERT 筛选结果，返回 ``_save_upsert`` 的实际落库行数。

        D05-001: 批内同 4 键预去重会减少实际写入行数，调用方（夜间任务/UI）据此
        发「已保存 N 条」并推进完成标记，故不得回退为输入条数。空输入返回 0；
        写库异常原样上抛，调用方不得拿到条数而误判成功。
        """
        if not records:
            return 0

        # computed 列（t1_price, alpha, prediction_result 等）由 get_model_columns 自动排除。
        # D03-F05: review_status 同样排除——首次插入由模型 server_default='PENDING' 生成；
        # 同四键重放时它不在 _save_upsert 的 ON CONFLICT DO UPDATE 集合中，保留已推进的
        # 复盘进度（T1_DONE/COMPLETED/UNTRADABLE/EXPIRED），不再被打回 PENDING。
        all_cols = get_model_columns(
            ScreeningHistory,
            exclude={"id", "updated_at", "created_at", "review_status"},
        )
        # tuple 输入沿用模型全列位置契约（含 review_status），再仅取写入列：
        # 排除 review_status 后不得让历史调用方的 tuple 发生列错位。
        tuple_cols = get_model_columns(
            ScreeningHistory,
            exclude={"id", "updated_at", "created_at"},
        )

        enriched_records = []
        thinking_records = []
        for r in records:
            if isinstance(r, dict):
                row = dict(r)
            else:
                row = dict(zip(tuple_cols, r, strict=False))
            thinking_text = row.pop("thinking", "")
            # RV-03: append-only 语义——新写入成为独立研究记录（唯一键含 run_id）。
            # run_id 每次运行唯一，同一 (trade_date, strategy_name, ts_code, run_id)
            # 的重复写入（重试）经 4 键 upsert 幂等；不同 run 各自独立成行。
            # D03-F05: review_status 不写入（见上），重放不得重置既有复盘状态。
            enriched_records.append(tuple(row.get(c) for c in all_cols))
            if thinking_text:
                # D02-09: thinking 记录须携带与主表一致的完整 4 键，反查 history_id 时才不会
                # 被同 run_id 下的其他策略/交易日记录覆盖；trade_date 在 DAO 边界归一为 date。
                thinking_records.append(
                    {
                        "trade_date": self._to_db_date(row.get("trade_date")),
                        "strategy_name": row.get("strategy_name"),
                        "ts_code": row.get("ts_code"),
                        "run_id": row.get("run_id"),
                        "thinking": str(thinking_text),
                    }
                )

        df = pd.DataFrame(enriched_records, columns=all_cols)

        # RV-03: append-only 唯一键 (trade_date, strategy_name, ts_code, run_id)。
        # 批内按 4 主键预去重（keep="last" 保留最新），避免批内同 key 触发重复告警；
        # 跨批/并发冲突交由 ON CONFLICT DO UPDATE 串行化处理。
        _pk = ["trade_date", "strategy_name", "ts_code", "run_id"]
        df = df.drop_duplicates(subset=_pk, keep="last")

        # D02-09: thinking 与主表同 4 键预去重（keep="last"），否则主表合并重复键后
        # 可能出现多条 thinking 争抢同一 history_id（后者覆盖前者）。
        if thinking_records:
            deduped_thinking: dict[tuple, dict] = {}
            for rec in thinking_records:
                key = (rec["trade_date"], rec["strategy_name"], rec["ts_code"], rec["run_id"])
                deduped_thinking[key] = rec
            thinking_records = list(deduped_thinking.values())

        # D02-09: 主表 upsert、反查 ID、写思考表收敛到同一事务。反查必须复用同一 conn：
        # _read_db 另起连接在 READ COMMITTED 下读不到本事务未提交的主表行。
        async with self._guarded_begin() as conn:
            saved = await self._save_upsert(
                df=df,
                table_name="screening_history",
                columns=all_cols,
                pk_columns=_pk,
                conn=conn,
            )

            if thinking_records:
                await self._save_thinking(thinking_records, conn)

        return saved

    async def _save_thinking(self, thinking_records: list[dict], conn: typing.Any):
        """D02-09: 在同一事务连接上按 4 键反查 history_id 并写 screening_thinking。

        thinking_records 须携带完整 (trade_date, strategy_name, ts_code, run_id) 四键；
        仅按 (run_id, ts_code) 反查会在同 run_id 多策略/多交易日时错挂 history_id。
        """
        if not thinking_records:
            return
        ids_sql = "SELECT id, trade_date, strategy_name, ts_code, run_id FROM screening_history WHERE run_id = ANY($1)"
        run_ids = list({r["run_id"] for r in thinking_records})
        result = await conn.exec_driver_sql(ids_sql, (run_ids,))
        id_rows = result.fetchall()
        if not id_rows:
            return
        id_cols = list(result.keys())
        lookup = {}
        for id_row in id_rows:
            row = dict(zip(id_cols, id_row, strict=True))
            key = (row["trade_date"], row["strategy_name"], row["ts_code"], row["run_id"])
            lookup[key] = row["id"]

        rows = []
        unmatched = 0
        for rec in thinking_records:
            key = (rec["trade_date"], rec["strategy_name"], rec["ts_code"], rec["run_id"])
            history_id = lookup.get(key)
            if history_id:
                rows.append((history_id, rec["thinking"]))
            else:
                unmatched += 1
        if unmatched:
            logger.warning(
                "[ScreenerDao] %d 条 thinking 未能按四键匹配 screening_history，已跳过",
                unmatched,
            )
        if not rows:
            return
        df = pd.DataFrame(rows, columns=["history_id", "thinking"])
        await self._save_upsert(
            df=df,
            table_name="screening_thinking",
            columns=["history_id", "thinking"],
            pk_columns=["history_id"],
            conn=conn,
        )
