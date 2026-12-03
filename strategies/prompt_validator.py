"""
Prompt 数据声明校验器

用于确保 System Prompt 中声明的数据与实际注入的数据一致。

职责边界：本模块仅校验数据声明一致性（Prompt 声明的数据源是否真实可用），
不负责 LLM 响应内容的安全校验。LLM 响应自由文本字段的长度限制与控制字符
清理见 ``services/ai_service.validate_ai_analysis_response``。
"""

import datetime
import random
import typing
import logging
from contextvars import ContextVar
from dataclasses import dataclass

import pandas as pd

from utils.error_classifier import classify_error, classify_severity
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

# 财务声明批次标记：同一批次内共享一次 stock_basic 抽样与一次批量财报查询。
FINANCIAL_BATCH = "financial"
_FALLBACK_PROBE_CODE = "000001.SZ"


@dataclass
class DataDeclaration:
    """数据声明项"""

    name: str
    prompt_claim: str
    injector: typing.Callable[[], typing.Awaitable[bool]]
    status: str = "unknown"
    batch_group: str = ""


@dataclass
class _FinancialSnapshot:
    """批次内共享的财务样本快照"""

    codes: list[str]
    reports: typing.Any
    available: bool = True


_financial_snapshot: ContextVar["_FinancialSnapshot | None"] = ContextVar(
    "prompt_validator_financial_snapshot", default=None
)


def _select_sample_codes(stock_basic: typing.Any) -> list[str]:
    """从 stock_basic 抽取共享样本：剔除退市/非上市状态，优先上市满 1 年。"""
    if stock_basic is None or stock_basic.empty or "ts_code" not in stock_basic.columns:
        return [_FALLBACK_PROBE_CODE]

    candidates = stock_basic
    if "list_status" in candidates.columns:
        active = candidates[candidates["list_status"] == "L"]
        if active.empty:
            return [_FALLBACK_PROBE_CODE]
        candidates = active

    if "list_date" in candidates.columns:
        cutoff = pd.Timestamp(datetime.datetime.now(datetime.UTC).date()) - pd.Timedelta(days=365)
        list_dates = pd.to_datetime(candidates["list_date"], errors="coerce")
        seasoned = candidates[list_dates.notna() & (list_dates <= cutoff)]
        if not seasoned.empty:
            candidates = seasoned

    codes = [str(code) for code in candidates["ts_code"].dropna().tolist() if str(code).strip()]
    if not codes:
        return [_FALLBACK_PROBE_CODE]
    return random.sample(codes, min(5, len(codes)))


async def _build_financial_snapshot() -> _FinancialSnapshot:
    """构建批次共享快照：1 次全表抽样 + 1 次批量多期财报查询。"""
    from data.cache.cache_manager import CacheManager

    cache = CacheManager()
    stock_basic = await cache.stock_dao.get_stock_basic()
    codes = _select_sample_codes(stock_basic)
    reports = await cache.get_financial_reports_history_batch(codes, periods=8)
    return _FinancialSnapshot(codes=codes, reports=reports)


async def _get_financial_snapshot() -> _FinancialSnapshot:
    snapshot = _financial_snapshot.get()
    if snapshot is not None:
        return snapshot
    return await _build_financial_snapshot()


def _snapshot_has_field(snapshot: _FinancialSnapshot, field: str, require_non_null: bool) -> bool:
    """按单股多数通过（>=ceil(n/2)）判定字段可用性。"""
    if not snapshot.available:
        return False

    by_code: dict[str, typing.Any] = {}
    reports = snapshot.reports
    if reports is not None and not reports.empty and "ts_code" in reports.columns:
        by_code = {str(code): rows for code, rows in reports.groupby("ts_code")}

    passed = 0
    for code in snapshot.codes:
        rows = by_code.get(code)
        if rows is None or rows.empty or field not in rows.columns:
            continue
        if require_non_null and rows[field].isna().all():
            continue
        passed += 1

    threshold = (len(snapshot.codes) + 1) // 2
    return passed >= threshold


async def validate_prompt_declarations(
    declarations: list[DataDeclaration],
) -> dict[str, bool]:
    """
    校验所有数据声明是否与实际注入一致。

    Returns:
        {declaration_name: is_valid}
    """
    if not any(decl.batch_group == FINANCIAL_BATCH for decl in declarations):
        return await _validate_declarations(declarations)

    try:
        snapshot = await _build_financial_snapshot()
    except Exception as e:
        logger.debug(
            "[PromptValidator] Financial snapshot build failed: %s",
            DataSanitizer.sanitize_error(e),
        )
        snapshot = _FinancialSnapshot(codes=[], reports=None, available=False)

    token = _financial_snapshot.set(snapshot)
    try:
        return await _validate_declarations(declarations)
    finally:
        _financial_snapshot.reset(token)


async def _validate_declarations(
    declarations: list[DataDeclaration],
) -> dict[str, bool]:
    results = {}
    for decl in declarations:
        try:
            has_data = await decl.injector()
            results[decl.name] = has_data
            decl.status = "available" if has_data else "missing"
        # NOTE(lazy): 数据声明校验容错（单声明失败不阻塞其他声明校验）.
        #   ceiling: 单声明 injector 抛异常，标记为 error 状态继续校验其他声明.
        #   upgrade: ≥3 个声明连续失败时，升级为 fail-fast 提前终止校验并告警.
        except Exception as e:
            results[decl.name] = False
            decl.status = f"error: {DataSanitizer.sanitize_error(e)}"
            severity = classify_severity(e)
            error_info = classify_error(e, context="general")
            log_level = logger.error if severity == "system" else logger.warning
            log_level(
                "[PromptValidator] Declaration %s check failed: %s (code=%s)",
                decl.name,
                DataSanitizer.sanitize_error(e),
                error_info.get("code", "unknown"),
            )
    return results


def generate_declaration_report(declarations: list[DataDeclaration]) -> str:
    """生成声明状态报告"""
    lines = ["# Prompt 数据声明状态报告\n"]
    lines.append("| 声明项 | Prompt 描述 | 实际状态 |")
    lines.append("|--------|-------------|----------|")

    for decl in declarations:
        status_icon = "✅" if decl.status == "available" else "❌"
        lines.append(f"| {decl.name} | {decl.prompt_claim} | {status_icon} {decl.status} |")

    return "\n".join(lines)


async def check_multi_period_data(field: str) -> bool:
    """
    检查多期财务数据是否可用。

    使用共享样本池（剔除退市/次新）与批次内单次批量财报查询，
    抽样 5 只股票，多数（>=3）通过即判定为 available。
    """
    try:
        snapshot = await _get_financial_snapshot()
        return _snapshot_has_field(snapshot, field, require_non_null=True)
    # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出字段 populous 校验异常. upgrade: 策略层重构时统一走 classify_error.
    except Exception as e:
        logger.debug("[PromptValidator] check_multi_period_data failed: %s", DataSanitizer.sanitize_error(e))
        return False


async def check_field_exists(field: str) -> bool:
    """
    检查指定字段是否存在于财务数据中。

    与多期校验共享同一批次样本快照，避免重复全表查询与 N+1 单股查询。
    """
    try:
        snapshot = await _get_financial_snapshot()
        return _snapshot_has_field(snapshot, field, require_non_null=False)
    # NOTE(lazy): except Exception 保留(已合理日志). ceiling: 该 try 块抛出字段存在性校验异常. upgrade: 策略层重构时统一走 classify_error.
    except Exception as e:
        logger.debug("[PromptValidator] check_field_exists failed: %s", DataSanitizer.sanitize_error(e))
        return False


async def check_table_has_data(table_name: str) -> bool:
    """检查指定表是否有数据"""
    from data.cache.cache_manager import CacheManager

    cache = CacheManager()
    return await cache.check_table_has_data(table_name)


_DECLARATIONS: list[DataDeclaration] = []
_declarations_initialized = False


def get_declarations() -> list[DataDeclaration]:
    """懒加载数据声明列表，避免 import 时触发 ORM/缓存依赖"""
    global _DECLARATIONS, _declarations_initialized
    if not _declarations_initialized:
        _DECLARATIONS = _init_declarations()
        _declarations_initialized = True
    return _DECLARATIONS


def _init_declarations() -> list[DataDeclaration]:
    """初始化数据声明列表"""
    from data.persistence.models import (
        BlockTrade,
        DailyIndicators,
        Dividend,
        FinaAudit,
        FinaMainbz,
        FinancialReports,
        MacroEconomy,
        MarketNews,
        MoneyflowDaily,
        NorthboundHolding,
        PledgeStat,
        ShiborDaily,
        StkHoldernumber,
        Top10Holders,
        TopList,
    )

    return [
        DataDeclaration(
            name="multi_period_roe",
            prompt_claim="近8季度ROE趋势",
            injector=lambda: check_multi_period_data("roe"),
            batch_group=FINANCIAL_BATCH,
        ),
        DataDeclaration(
            name="multi_period_gross_margin",
            prompt_claim="近8季度毛利率趋势",
            injector=lambda: check_multi_period_data("grossprofit_margin"),
            batch_group=FINANCIAL_BATCH,
        ),
        DataDeclaration(
            name="multi_period_revenue_yoy",
            prompt_claim="近8季度营收增速趋势",
            injector=lambda: check_multi_period_data("or_yoy"),
            batch_group=FINANCIAL_BATCH,
        ),
        DataDeclaration(
            name="multi_period_profit_yoy",
            prompt_claim="近8季度净利润增速趋势",
            injector=lambda: check_multi_period_data("netprofit_yoy"),
            batch_group=FINANCIAL_BATCH,
        ),
        DataDeclaration(
            name="cashflow_vs_profit",
            prompt_claim="经营现金流与净利润对比",
            injector=lambda: check_field_exists("n_cashflow_act"),
            batch_group=FINANCIAL_BATCH,
        ),
        DataDeclaration(
            name="goodwill_ratio",
            prompt_claim="商誉占总资产比例",
            injector=lambda: check_field_exists("goodwill"),
            batch_group=FINANCIAL_BATCH,
        ),
        DataDeclaration(
            name="total_assets",
            prompt_claim="总资产规模",
            injector=lambda: check_field_exists("total_assets"),
            batch_group=FINANCIAL_BATCH,
        ),
        DataDeclaration(
            name="debt_ratio",
            prompt_claim="负债率趋势",
            injector=lambda: check_multi_period_data("debt_to_assets"),
            batch_group=FINANCIAL_BATCH,
        ),
        DataDeclaration(
            name="audit_opinion",
            prompt_claim="审计意见",
            injector=lambda: check_table_has_data(FinaAudit.__tablename__),
        ),
        DataDeclaration(
            name="dividend_history",
            prompt_claim="分红记录",
            injector=lambda: check_table_has_data(Dividend.__tablename__),
        ),
        DataDeclaration(
            name="pledge_ratio",
            prompt_claim="质押比例",
            injector=lambda: check_table_has_data(PledgeStat.__tablename__),
        ),
        DataDeclaration(
            name="valuation_metrics",
            prompt_claim="估值指标(PE/PB/股息率)",
            injector=lambda: check_table_has_data(DailyIndicators.__tablename__),
        ),
        DataDeclaration(
            name="macro_economy",
            prompt_claim="宏观经济指标",
            injector=lambda: check_table_has_data(MacroEconomy.__tablename__),
        ),
        DataDeclaration(
            name="shibor_rates",
            prompt_claim="Shibor利率",
            injector=lambda: check_table_has_data(ShiborDaily.__tablename__),
        ),
        DataDeclaration(
            name="top10_holders",
            prompt_claim="前十大股东",
            injector=lambda: check_table_has_data(Top10Holders.__tablename__),
        ),
        DataDeclaration(
            name="holder_number",
            prompt_claim="股东人数",
            injector=lambda: check_table_has_data(StkHoldernumber.__tablename__),
        ),
        DataDeclaration(
            name="main_business",
            prompt_claim="主营业务构成",
            injector=lambda: check_table_has_data(FinaMainbz.__tablename__),
        ),
        DataDeclaration(
            name="recent_news",
            prompt_claim="近期新闻",
            injector=lambda: check_table_has_data(MarketNews.__tablename__),
        ),
        DataDeclaration(
            name="financial_reports",
            prompt_claim="财务报表数据",
            injector=lambda: check_table_has_data(FinancialReports.__tablename__),
        ),
        DataDeclaration(
            name="northbound_holding",
            prompt_claim="北向资金持仓",
            injector=lambda: check_table_has_data(NorthboundHolding.__tablename__),
        ),
        DataDeclaration(
            name="top_list",
            prompt_claim="龙虎榜数据",
            injector=lambda: check_table_has_data(TopList.__tablename__),
        ),
        DataDeclaration(
            name="block_trade",
            prompt_claim="大宗交易记录",
            injector=lambda: check_table_has_data(BlockTrade.__tablename__),
        ),
        DataDeclaration(
            name="moneyflow",
            prompt_claim="资金流向数据",
            injector=lambda: check_table_has_data(MoneyflowDaily.__tablename__),
        ),
        DataDeclaration(
            name="monetary_capital",
            prompt_claim="货币资金余额",
            injector=lambda: check_field_exists("money_cap"),
            batch_group=FINANCIAL_BATCH,
        ),
        DataDeclaration(
            name="accounts_receivable",
            prompt_claim="应收账款规模",
            injector=lambda: check_field_exists("accounts_receiv"),
            batch_group=FINANCIAL_BATCH,
        ),
    ]
