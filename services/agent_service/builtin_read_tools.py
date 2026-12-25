"""受控内置 A 股只读工具（A-5a）。

本模块只提供**只读**工具，不新建权限库、不扩大研究边界：

- **通用只读**（讨论/计划/执行）：``list_prepared_sources`` /
  ``read_prepared_source``——只能读取本次执行已登记来源版本的已准备正文
  （``agent_source_link`` + ``agent_asset_version``），不扫用户目录、不读路径；
- **仅执行模式**：``read_scoped_stock_overview`` / ``read_scoped_financials`` /
  ``read_scoped_news``——标的集合来自本次执行已登记的业务来源（``stock:`` /
  ``screener_candidate:`` 对象），``as_of`` 为**必填**决策截止日；DAO 侧按
  ``trade_date <= as_of`` / ``ann_date <= as_of`` / ``publish_time <= as_of``
  截断（R24），绝不返回截止日之后的数据；
- **单位显式标注**（R20）：金额 / 市值 / 成交量等已知列随结果给出单位与口径，
  不在本模块做裸数值阈值比较；
- **缺失如实表达**（R21）：无数据、被禁用、正文未准备分别返回明确状态，不返回
  空表冒充「无风险」；质量等级无法在本层核定时显式标 ``unverified``。

工具全部声明 ``ToolAnnotations(read_only=True, idempotent=True,
open_world=False)``：只读且无外部副作用，因此不需要逐调用人工审批；但标的范围与
时点约束仍由提供者逐调用强制。
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Final, Protocol
from zoneinfo import ZoneInfo

import pandas as pd
from pydantic_ai import Tool
from pydantic_ai.tools import RunContext, ToolAnnotations

from core.agent_types import (
    AgentServiceError,
    Mode,
    ReadState,
    SourceRead,
    SourceReadQuery,
    SourceReadSummary,
    decode_source_locator,
)
from data.persistence.daos.base_dao import EngineDisposedError
from services.agent_service.research_verification import record_tool_evidence

__all__ = [
    "BUILTIN_READ_TOOL_NAMES",
    "EXECUTE_ONLY_TOOL_NAMES",
    "GENERAL_READ_TOOL_NAMES",
    "BuiltinReadScope",
    "DaoBuiltinReadProvider",
    "build_builtin_read_tools",
]

#: 讨论/计划/执行通用工具名（主回合只登记这一组）。
GENERAL_READ_TOOL_NAMES: Final[tuple[str, ...]] = ("list_prepared_sources", "read_prepared_source")
#: 仅执行模式工具名（标的范围 + PIT 截止日硬约束）。
EXECUTE_ONLY_TOOL_NAMES: Final[tuple[str, ...]] = (
    "read_scoped_stock_overview",
    "read_scoped_financials",
    "read_scoped_news",
)
BUILTIN_READ_TOOL_NAMES: Final[tuple[str, ...]] = (*GENERAL_READ_TOOL_NAMES, *EXECUTE_ONLY_TOOL_NAMES)

#: 单次读取正文的最大字符数（模型上下文保护；超出由调用方续读）。
MAX_READ_CHARS: Final[int] = 8_000
#: ``read_prepared_source`` 缺省读取长度。
DEFAULT_READ_CHARS: Final[int] = 4_000
#: 个股新闻窗口（天）与单次条数上限（近似「最近事件」，窗口在结果中显式标注）。
NEWS_WINDOW_DAYS: Final[int] = 30
MAX_NEWS_ITEMS: Final[int] = 20

#: 业务来源中被视为「股票标的」的对象类别（``source_id = "<kind>:<object_id>"``）。
_SCOPED_OBJECT_KINDS: Final[frozenset[str]] = frozenset({"stock", "screener_candidate"})

#: 已知列单位（Tushare 字段口径，仅标注不换算；R20）。日期/比例列不参与金额比较。
_QUOTE_UNITS: Final[Mapping[str, str]] = {
    "open": "元",
    "high": "元",
    "low": "元",
    "close": "元",
    "pre_close": "元",
    "change": "元",
    "pct_chg": "%",
    "vol": "手",
    "amount": "千元",
}
_INDICATOR_UNITS: Final[Mapping[str, str]] = {
    "total_mv": "万元",
    "circ_mv": "万元",
    "pe": "倍",
    "pe_ttm": "倍",
    "pb": "倍",
    "ps": "倍",
    "ps_ttm": "倍",
    "turnover_rate": "%",
    "turnover_rate_f": "%",
    "volume_ratio": "倍",
    "total_share": "万股",
    "float_share": "万股",
    "free_share": "万股",
}
_FINANCIAL_UNITS: Final[Mapping[str, str]] = {
    "total_revenue": "元",
    "revenue": "元",
    "n_income": "元",
    "n_income_attr_p": "元",
    "total_assets": "元",
    "total_liab": "元",
    "total_hldr_eqy_exc_min_int": "元",
    "goodwill": "元",
    "n_cashflow_act": "元",
    "money_cap": "元",
    "accounts_receiv": "元",
    "roe": "%",
    "roe_dt": "%",
    "grossprofit_margin": "%",
    "netprofit_margin": "%",
    "debt_to_assets": "%",
    "or_yoy": "%",
    "netprofit_yoy": "%",
}

_READ_ONLY_ANNOTATIONS: Final[ToolAnnotations] = ToolAnnotations(read_only=True, idempotent=True, open_world=False)


@dataclass(frozen=True, slots=True)
class BuiltinReadScope:
    """一次运行的工具归属作用域（作为 ``RunContext.deps`` 注入）。"""

    user_scope: str
    execution_id: str
    #: 冻结输入修订；非 None 时只读取该修订登记的来源（避免读到后续修订，R24 邻域）。
    input_revision: int | None = None


class _PreparedSourceDao(Protocol):
    async def list_prepared_sources(
        self, *, user_scope: str, execution_id: str, input_revision: int | None = None
    ) -> tuple[SourceReadSummary, ...]: ...

    async def read_source(self, query: SourceReadQuery, *, user_scope: str) -> SourceRead: ...


class _StockReader(Protocol):
    async def get_stock_basic_bulk(self, ts_codes: list[str]) -> Any: ...


class _QuoteReader(Protocol):
    async def get_latest_daily_quote(self, ts_code: str, end_date: date | str | None = None) -> Any: ...


class _IndicatorReader(Protocol):
    async def get_daily_indicators(
        self,
        *,
        ts_code: str,
        start_date: date | str | None = None,
        end_date: date | str | None = None,
        limit: int | None = None,
    ) -> Any: ...


class _FinancialReader(Protocol):
    async def get_financial_reports_history(self, ts_code: str, periods: int = 8, as_of_date: Any = None) -> Any: ...


class _NewsReader(Protocol):
    async def get_scored_stock_news(self, ts_code: str, start_time: Any = None, end_time: Any = None) -> Any: ...


def _scope_from_context(ctx: RunContext[Any]) -> BuiltinReadScope | None:
    """从 ``ctx.deps`` 读取归属事实；不可得即 `None`（调用方按拒绝处理）。"""

    deps = getattr(ctx, "deps", None)
    user_scope = getattr(deps, "user_scope", None)
    execution_id = getattr(deps, "execution_id", None)
    if not isinstance(user_scope, str) or not user_scope:
        return None
    if not isinstance(execution_id, str) or not execution_id:
        return None
    revision = getattr(deps, "input_revision", None)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        revision = None
    return BuiltinReadScope(user_scope=user_scope, execution_id=execution_id, input_revision=revision)


def _canonical(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _denied(reason: str) -> str:
    return _canonical({"state": "denied", "reason": reason})


def _unavailable(reason: str) -> str:
    return _canonical({"state": "unavailable", "reason": reason})


def _safe_scalar(value: Any) -> Any:
    """DataFrame 标量 → 规范 JSON 值；缺失/NaT 一律 ``None``（R21）。"""

    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, date):
        return value.isoformat()
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return item()
        except (TypeError, ValueError):
            return value
    return value


def _clean_row(row: Mapping[Any, Any]) -> dict[str, Any]:
    return {str(key): _safe_scalar(value) for key, value in row.items()}


def _rows(frame: Any) -> list[dict[str, Any]]:
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return []
    return [_clean_row(row) for row in frame.to_dict(orient="records")]


def _units_for(row: Mapping[Any, Any], units: Mapping[str, str]) -> dict[str, str]:
    return {column: unit for column, unit in units.items() if column in row}


def _parse_as_of(value: str) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _decision_day() -> date:
    """决策日上界：固定 Asia/Shanghai，不随进程本地时区漂移（R24）。"""

    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def _ts_code(value: str) -> str | None:
    """规范 A 股代码（大写、去空白）；形状不合法即 ``None``（不猜测）。"""

    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    if len(code) != 9 or code[6] != ".":
        return None
    if not code[:6].isdigit() or code[7:] not in {"SH", "SZ", "BJ"}:
        return None
    return code


def _is_withdrawn_source(summary: SourceReadSummary) -> bool:
    """来源是否已撤用：停用 / 继承停用 / 墓碑化 / 非可读状态。

    撤用来源的正文读取已被 ``read_prepared_source`` 拒绝，按标读取必须同样剔除，
    否则 3 个 ``read_scoped_*`` 会继续取已撤用股票的数据（D08-05 来源撤用绕过）。
    """

    return (
        summary.tombstoned
        or summary.disabled_at is not None
        or summary.disabled_inherited
        or summary.read_state not in (ReadState.READY, ReadState.PARTIAL)
    )


def _scoped_ts_codes(summaries: Sequence[SourceReadSummary]) -> frozenset[str]:
    """从已登记且未撤用的来源对象身份派生本执行标的集合（不扫全库、不读用户目录）。

    撤用来源（墓碑化 / 停用 / 继承停用 / 非 ``READY``-``PARTIAL``）不进入集合：全部
    来源均撤用时集合为空，调用方按 ``stock_scope_empty`` 拒绝，而非误报
    ``ts_code_not_in_scope`` 后继续读到已撤用数据。
    """

    codes: set[str] = set()
    for summary in summaries:
        if _is_withdrawn_source(summary):
            continue
        kind, separator, object_id = summary.source_id.partition(":")
        if not separator or kind not in _SCOPED_OBJECT_KINDS:
            continue
        code = _ts_code(object_id)
        if code is not None:
            codes.add(code)
    return frozenset(codes)


def _pick_body_slice(body: str, offset: int, limit: int) -> tuple[str, int, bool]:
    start = max(0, offset)
    size = min(max(1, limit), MAX_READ_CHARS)
    text = body[start : start + size]
    return text, len(body), start + len(text) < len(body)


@dataclass(frozen=True, slots=True)
class DaoBuiltinReadProvider:
    """生产提供者：复用 ``AgentDao`` 已准备来源 + 既有行情/财务/新闻 DAO 只读入口。"""

    dao: _PreparedSourceDao
    stock_dao: _StockReader
    quote_dao: _QuoteReader
    indicator_dao: _IndicatorReader
    financial_dao: _FinancialReader
    news_dao: _NewsReader

    async def _summaries(self, scope: BuiltinReadScope) -> tuple[SourceReadSummary, ...]:
        return await self.dao.list_prepared_sources(
            user_scope=scope.user_scope,
            execution_id=scope.execution_id,
            input_revision=scope.input_revision,
        )

    async def list_prepared_sources(self, scope: BuiltinReadScope) -> str:
        try:
            summaries = await self._summaries(scope)
        except EngineDisposedError:
            raise
        except asyncio.CancelledError:
            raise
        except AgentServiceError as exc:
            return _unavailable(exc.code.value)
        items = [
            {
                "source_id": summary.source_id,
                "source_version": summary.source_version,
                "source_kind": summary.source_kind,
                "display_name": summary.display_name,
                "read_state": summary.read_state.value,
                "disabled": summary.disabled_at is not None or summary.disabled_inherited,
                "tombstoned": summary.tombstoned,
                "available_at": summary.available_at,
            }
            for summary in summaries
        ]
        return _canonical({"state": "ok", "count": len(items), "sources": items})

    async def read_prepared_source(self, scope: BuiltinReadScope, *, source_id: str, offset: int, limit: int) -> str:
        try:
            summaries = await self._summaries(scope)
        except EngineDisposedError:
            raise
        except asyncio.CancelledError:
            raise
        except AgentServiceError as exc:
            return _unavailable(exc.code.value)
        summary = next((item for item in summaries if item.source_id == source_id), None)
        if summary is None:
            return _denied("source_not_in_context")
        if summary.tombstoned or summary.disabled_at is not None or summary.disabled_inherited:
            return _unavailable("source_disabled")
        if summary.read_state not in (ReadState.READY, ReadState.PARTIAL):
            return _unavailable(f"source_{summary.read_state.value}")
        if summary.locator_payload is None:
            return _unavailable("locator_missing")
        try:
            locator = decode_source_locator(summary.locator_payload, "$.locator")
        except Exception:
            return _unavailable("locator_invalid")
        query = SourceReadQuery(
            source_id=summary.source_id,
            version=summary.source_version,
            digest=summary.digest,
            locator=locator,
            execution_id=scope.execution_id,
            input_revision=scope.input_revision,
        )
        try:
            read = await self.dao.read_source(query, user_scope=scope.user_scope)
        except EngineDisposedError:
            raise
        except asyncio.CancelledError:
            raise
        except AgentServiceError as exc:
            return _unavailable(exc.code.value)
        if read.body_text is None or not read.body_text.strip():
            return _unavailable(read.missing_reason or "representation_not_available")
        body, total, has_more = _pick_body_slice(read.body_text, offset, limit)
        return _canonical(
            {
                "state": "ok",
                "source_id": summary.source_id,
                "source_version": summary.source_version,
                "source_kind": summary.source_kind,
                "read_state": read.read_state.value,
                "verification": read.verification.value,
                "available": read.available,
                "missing_reason": read.missing_reason,
                "coverage": read.coverage,
                "offset": max(0, offset),
                "limit": min(max(1, limit), MAX_READ_CHARS),
                "total_chars": total,
                "has_more": has_more,
                "text": body,
            }
        )

    async def read_source_text(self, scope: BuiltinReadScope, source_id: str) -> str | None:
        """读取已准备来源的完整正文（引用核验用）；不可得即 ``None``（不伪造空正文）。"""

        try:
            summaries = await self._summaries(scope)
        except EngineDisposedError:
            raise
        except asyncio.CancelledError:
            raise
        except AgentServiceError:
            return None
        summary = next((item for item in summaries if item.source_id == source_id), None)
        if summary is None or _is_withdrawn_source(summary) or summary.locator_payload is None:
            return None
        try:
            locator = decode_source_locator(summary.locator_payload, "$.locator")
        except Exception:
            return None
        try:
            read = await self.dao.read_source(
                SourceReadQuery(
                    source_id=summary.source_id,
                    version=summary.source_version,
                    digest=summary.digest,
                    locator=locator,
                    execution_id=scope.execution_id,
                    input_revision=scope.input_revision,
                ),
                user_scope=scope.user_scope,
            )
        except EngineDisposedError:
            raise
        except asyncio.CancelledError:
            raise
        except AgentServiceError:
            return None
        return read.body_text if read.body_text and read.body_text.strip() else None

    async def _require_scope(self, scope: BuiltinReadScope, ts_code: str, as_of: str) -> tuple[str, date] | str:
        code = _ts_code(ts_code)
        if code is None:
            return _denied("invalid_ts_code")
        cutoff = _parse_as_of(as_of)
        if cutoff is None:
            return _denied("invalid_as_of")
        if cutoff > _decision_day():
            # 未来截止日会取到决策日之后的数据；直接拒绝，不让 pit_basis 冒充合规（R24）。
            return _denied("as_of_after_decision_day")
        try:
            summaries = await self._summaries(scope)
        except EngineDisposedError:
            raise
        except asyncio.CancelledError:
            raise
        except AgentServiceError as exc:
            return _unavailable(exc.code.value)
        scoped = _scoped_ts_codes(summaries)
        if not scoped:
            return _denied("stock_scope_empty")
        if code not in scoped:
            return _denied("ts_code_not_in_scope")
        return code, cutoff

    async def read_scoped_stock_overview(self, scope: BuiltinReadScope, *, ts_code: str, as_of: str) -> str:
        resolved = await self._require_scope(scope, ts_code, as_of)
        if isinstance(resolved, str):
            return resolved
        code, cutoff = resolved
        try:
            basics = _rows(await self.stock_dao.get_stock_basic_bulk([code]))
            quotes = _rows(await self.quote_dao.get_latest_daily_quote(code, cutoff))
            indicators = _rows(
                await self.indicator_dao.get_daily_indicators(ts_code=code, start_date=None, end_date=cutoff, limit=1)
            )
        except EngineDisposedError:
            raise
        except asyncio.CancelledError:
            raise
        except AgentServiceError as exc:
            return _unavailable(exc.code.value)
        if not quotes:
            return _unavailable("no_quote_on_or_before_as_of")
        quote = quotes[0]
        indicator = indicators[0] if indicators else None
        data_as_of = quote.get("trade_date")
        return _canonical(
            {
                "state": "ok",
                "tool": "read_scoped_stock_overview",
                "evidence_id": f"tool:read_scoped_stock_overview:{code}:{cutoff.isoformat()}",
                "ts_code": code,
                "as_of": cutoff.isoformat(),
                "data_as_of": data_as_of,
                "pit_basis": "trade_date<=as_of",
                "quote": quote,
                "quote_units": _units_for(quote, _QUOTE_UNITS),
                "indicators": indicator,
                "indicator_units": _units_for(indicator or {}, _INDICATOR_UNITS),
                "static_profile": basics[0] if basics else None,
                "static_profile_snapshot": "current",
                "quality_state": "unverified",
                "warnings": [] if indicator is not None else ["daily_indicators_missing"],
            }
        )

    async def read_scoped_financials(self, scope: BuiltinReadScope, *, ts_code: str, as_of: str) -> str:
        resolved = await self._require_scope(scope, ts_code, as_of)
        if isinstance(resolved, str):
            return resolved
        code, cutoff = resolved
        try:
            rows = _rows(await self.financial_dao.get_financial_reports_history(code, periods=8, as_of_date=cutoff))
        except EngineDisposedError:
            raise
        except asyncio.CancelledError:
            raise
        except AgentServiceError as exc:
            return _unavailable(exc.code.value)
        if not rows:
            return _unavailable("no_financials_on_or_before_as_of")
        data_as_of = max((row.get("ann_date") or "" for row in rows), default="")
        return _canonical(
            {
                "state": "ok",
                "tool": "read_scoped_financials",
                "evidence_id": f"tool:read_scoped_financials:{code}:{cutoff.isoformat()}",
                "ts_code": code,
                "as_of": cutoff.isoformat(),
                "data_as_of": data_as_of or None,
                "pit_basis": "ann_date<=as_of",
                "periods": rows,
                "units": {
                    column: unit for column, unit in _FINANCIAL_UNITS.items() if any(column in row for row in rows)
                },
                "quality_state": "unverified",
            }
        )

    async def read_scoped_news(self, scope: BuiltinReadScope, *, ts_code: str, as_of: str) -> str:
        resolved = await self._require_scope(scope, ts_code, as_of)
        if isinstance(resolved, str):
            return resolved
        code, cutoff = resolved
        window_start = date.fromordinal(cutoff.toordinal() - NEWS_WINDOW_DAYS)
        try:
            frame = await self.news_dao.get_scored_stock_news(code, start_time=window_start, end_time=cutoff)
        except EngineDisposedError:
            raise
        except asyncio.CancelledError:
            raise
        except AgentServiceError as exc:
            return _unavailable(exc.code.value)
        rows = _rows(frame)
        if not rows:
            return _unavailable("no_news_in_window")
        rows.sort(key=lambda row: str(row.get("publish_time") or ""), reverse=True)
        items = rows[:MAX_NEWS_ITEMS]
        for item in items:
            content = item.get("content")
            if isinstance(content, str) and len(content) > 500:
                item["content"] = content[:500]
                item["content_truncated"] = True
        return _canonical(
            {
                "state": "ok",
                "tool": "read_scoped_news",
                "evidence_id": f"tool:read_scoped_news:{code}:{cutoff.isoformat()}",
                "ts_code": code,
                "as_of": cutoff.isoformat(),
                "data_as_of": items[0].get("publish_time"),
                "pit_basis": "publish_time<=as_of",
                "window_days": NEWS_WINDOW_DAYS,
                "returned": len(items),
                "truncated": len(rows) > len(items),
                "items": items,
                "quality_state": "unverified",
            }
        )


def build_builtin_read_tools(provider: DaoBuiltinReadProvider, *, mode: Mode) -> tuple[Tool[Any], ...]:
    """装配只读工具；执行模式额外提供「按标的 + PIT 截止日」三件套。"""

    async def list_prepared_sources(ctx: RunContext[Any]) -> str:
        scope = _scope_from_context(ctx)
        if scope is None:
            return _denied("scope_unavailable")
        result = await provider.list_prepared_sources(scope)
        record_tool_evidence(ctx, result)
        return result

    async def read_prepared_source(
        ctx: RunContext[Any], source_id: str, offset: int = 0, limit: int = DEFAULT_READ_CHARS
    ) -> str:
        scope = _scope_from_context(ctx)
        if scope is None:
            return _denied("scope_unavailable")
        result = await provider.read_prepared_source(scope, source_id=source_id, offset=offset, limit=limit)
        record_tool_evidence(ctx, result)
        return result

    async def read_scoped_stock_overview(ctx: RunContext[Any], ts_code: str, as_of: str) -> str:
        scope = _scope_from_context(ctx)
        if scope is None:
            return _denied("scope_unavailable")
        result = await provider.read_scoped_stock_overview(scope, ts_code=ts_code, as_of=as_of)
        record_tool_evidence(ctx, result)
        return result

    async def read_scoped_financials(ctx: RunContext[Any], ts_code: str, as_of: str) -> str:
        scope = _scope_from_context(ctx)
        if scope is None:
            return _denied("scope_unavailable")
        result = await provider.read_scoped_financials(scope, ts_code=ts_code, as_of=as_of)
        record_tool_evidence(ctx, result)
        return result

    async def read_scoped_news(ctx: RunContext[Any], ts_code: str, as_of: str) -> str:
        scope = _scope_from_context(ctx)
        if scope is None:
            return _denied("scope_unavailable")
        result = await provider.read_scoped_news(scope, ts_code=ts_code, as_of=as_of)
        record_tool_evidence(ctx, result)
        return result

    tools: list[Tool[Any]] = [
        Tool(
            list_prepared_sources,
            name="list_prepared_sources",
            description="列出本次研究已准备的资料来源（来源 ID、版本、类别与可读状态）。",
            annotations=_READ_ONLY_ANNOTATIONS,
            takes_ctx=True,
        ),
        Tool(
            read_prepared_source,
            name="read_prepared_source",
            description="读取本次研究已准备资料的正文切片（按字符偏移续读，不读取未登记来源）。",
            annotations=_READ_ONLY_ANNOTATIONS,
            takes_ctx=True,
        ),
    ]
    if mode is Mode.EXECUTE:
        tools.extend(
            [
                Tool(
                    read_scoped_stock_overview,
                    name="read_scoped_stock_overview",
                    description=(
                        "读取本次研究标的在决策截止日（as_of）当时可见的行情与每日指标；"
                        "只允许本次研究已登记的股票，数据不晚于 as_of。"
                    ),
                    annotations=_READ_ONLY_ANNOTATIONS,
                    takes_ctx=True,
                ),
                Tool(
                    read_scoped_financials,
                    name="read_scoped_financials",
                    description=(
                        "读取本次研究标的的财务报告（公告日不晚于 as_of，最多 8 期）；只允许本次研究已登记的股票。"
                    ),
                    annotations=_READ_ONLY_ANNOTATIONS,
                    takes_ctx=True,
                ),
                Tool(
                    read_scoped_news,
                    name="read_scoped_news",
                    description=(
                        "读取本次研究标的最近 30 天、发布时间不晚于 as_of 的个股公告/新闻；只允许本次研究已登记的股票。"
                    ),
                    annotations=_READ_ONLY_ANNOTATIONS,
                    takes_ctx=True,
                ),
            ]
        )
    return tuple(tools)
