"""A-5a 受控内置只读工具：注解、范围与时点约束、如实缺失语义。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

import services.agent_service.builtin_read_tools as builtin_read_tools_module
from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    Mode,
    ReadState,
    Selection,
    SourceKind,
    SourceLocator,
    SourceReadSummary,
    SourceVersionRef,
    VerificationState,
    to_wire_dict,
)
from data.persistence.daos.base_dao import EngineDisposedError
from services.agent_service.builtin_read_tools import (
    EXECUTE_ONLY_TOOL_NAMES,
    GENERAL_READ_TOOL_NAMES,
    MAX_READ_CHARS,
    BuiltinReadScope,
    DaoBuiltinReadProvider,
    _parse_as_of,
    _safe_scalar,
    _scoped_ts_codes,
    _ts_code,
    build_builtin_read_tools,
)

_DIGEST = "a" * 64


def _locator(source_id: str, version: str = "1") -> SourceLocator:
    return SourceLocator(
        locator_kind="source_range",
        origin_ref=SourceVersionRef(
            source_kind=SourceKind.BUSINESS_SNAPSHOT,
            source_id=source_id,
            source_version=version,
            source_digest=_DIGEST,
        ),
        selection=Selection(kind="all"),
    )


def _summary(
    source_id: str = "stock:600519.SH",
    *,
    read_state: ReadState = ReadState.READY,
    disabled_at: str | None = None,
    disabled_inherited: bool = False,
    tombstoned: bool = False,
    locator: SourceLocator | None = None,
) -> SourceReadSummary:
    return SourceReadSummary(
        link_id=f"link-{source_id}",
        source_id=source_id,
        source_version="1",
        source_kind=SourceKind.BUSINESS_SNAPSHOT.value,
        display_name=source_id,
        digest=_DIGEST,
        read_state=read_state,
        verification_state=VerificationState.PROGRAM_VERIFIED,
        consumer_kind="execution",
        consumer_id="exec-1",
        consumer_version="1",
        relation_kind="input",
        disabled_inherited=disabled_inherited,
        tombstoned=tombstoned,
        available_at="2026-01-01T00:00:00Z",
        disabled_at=disabled_at,
        locator_payload=to_wire_dict(locator or _locator(source_id)),
        claim_ref=None,
    )


class _FakeSourceDao:
    def __init__(self, summaries: tuple[SourceReadSummary, ...], body: str | None = "正文内容" * 2000) -> None:
        self.summaries = summaries
        self.body = body
        self.reads: list[Any] = []
        self.revisions: list[int | None] = []

    async def list_prepared_sources(
        self, *, user_scope: str, execution_id: str, input_revision: int | None = None
    ) -> tuple[SourceReadSummary, ...]:
        assert (user_scope, execution_id) == ("u1", "exec-1")
        self.revisions.append(input_revision)
        return self.summaries

    async def read_source(self, query: Any, *, user_scope: str) -> Any:
        self.reads.append((query, user_scope))
        return SimpleNamespace(
            body_text=self.body,
            read_state=ReadState.READY,
            verification=VerificationState.PROGRAM_VERIFIED,
            coverage="full",
            available=True,
            missing_reason=None,
        )


class _FakeStockDao:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def get_stock_basic_bulk(self, ts_codes: list[str]) -> pd.DataFrame:
        self.calls.append(ts_codes)
        return pd.DataFrame([{"ts_code": ts_codes[0], "name": "贵州茅台", "industry": "白酒"}])


class _FakeQuoteDao:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = (
            rows
            if rows is not None
            else [
                {"ts_code": "600519.SH", "trade_date": "2026-01-02", "close": 1500.0, "vol": 1000.0, "amount": 2000.0}
            ]
        )
        self.calls: list[dict[str, Any]] = []

    async def get_latest_daily_quote(self, ts_code: str, end_date: Any = None) -> pd.DataFrame:
        self.calls.append({"ts_code": ts_code, "end_date": end_date})
        return pd.DataFrame(self.rows)


class _FakeIndicatorDao:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = (
            rows
            if rows is not None
            else [{"ts_code": "600519.SH", "trade_date": "2026-01-02", "total_mv": 19000.0, "pe": 30.0}]
        )
        self.calls: list[dict[str, Any]] = []

    async def get_daily_indicators(self, **kwargs: Any) -> pd.DataFrame:
        self.calls.append(kwargs)
        return pd.DataFrame(self.rows)


class _FakeFinancialDao:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def get_financial_reports_history(
        self, ts_code: str, periods: int = 8, as_of_date: Any = None
    ) -> pd.DataFrame:
        self.calls.append({"ts_code": ts_code, "periods": periods, "as_of": as_of_date})
        rows = [
            {"ts_code": ts_code, "ann_date": "2025-10-30", "end_date": "2025-09-30", "total_revenue": 1.0},
            {"ts_code": ts_code, "ann_date": "2026-04-30", "end_date": "2026-03-31", "total_revenue": 2.0},
        ]
        if isinstance(as_of_date, date):
            rows = [row for row in rows if date.fromisoformat(row["ann_date"]) <= as_of_date]
        return pd.DataFrame(rows)


class _FakeNewsDao:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def get_scored_stock_news(self, ts_code: str, start_time: Any = None, end_time: Any = None) -> pd.DataFrame:
        self.calls.append({"ts_code": ts_code, "start": start_time, "end": end_time})
        return pd.DataFrame(
            [
                {"ts_code": ts_code, "publish_time": "2026-01-03 09:00:00", "title": "a"},
                {"ts_code": ts_code, "publish_time": "2026-01-04 09:00:00", "title": "b"},
            ]
        )


def _provider(
    summaries: tuple[SourceReadSummary, ...] | None = None,
    *,
    body: str | None = "正文内容" * 2000,
    quotes: list[dict[str, Any]] | None = None,
    indicators: list[dict[str, Any]] | None = None,
) -> tuple[DaoBuiltinReadProvider, _FakeSourceDao]:
    source_dao = _FakeSourceDao(summaries if summaries is not None else (_summary(),), body=body)
    return (
        DaoBuiltinReadProvider(
            dao=source_dao,
            stock_dao=_FakeStockDao(),
            quote_dao=_FakeQuoteDao(quotes),
            indicator_dao=_FakeIndicatorDao(indicators),
            financial_dao=_FakeFinancialDao(),
            news_dao=_FakeNewsDao(),
        ),
        source_dao,
    )


def _tool_map(provider: DaoBuiltinReadProvider, mode: Mode) -> dict[str, Any]:
    return {tool.name: tool for tool in build_builtin_read_tools(provider, mode=mode)}


def _payload(text: str) -> dict[str, Any]:
    parsed = json.loads(text)
    assert isinstance(parsed, dict)
    return parsed


def test_builtin_tools_are_read_only_and_scope_split() -> None:
    provider, _ = _provider()
    execute = _tool_map(provider, Mode.EXECUTE)
    discuss = _tool_map(provider, Mode.DISCUSS)

    assert set(execute) == set(GENERAL_READ_TOOL_NAMES) | set(EXECUTE_ONLY_TOOL_NAMES)
    assert set(discuss) == set(GENERAL_READ_TOOL_NAMES)
    for tool in execute.values():
        annotations = tool.annotations
        assert annotations is not None
        assert annotations.read_only is True
        assert annotations.idempotent is True
        assert annotations.open_world is False


async def test_list_prepared_sources_omits_body() -> None:
    provider, _ = _provider()
    result = _payload(await provider.list_prepared_sources(BuiltinReadScope("u1", "exec-1")))

    assert result["state"] == "ok"
    assert result["count"] == 1
    assert result["sources"][0]["source_id"] == "stock:600519.SH"
    assert "text" not in result["sources"][0]


async def test_read_prepared_source_slices_and_reports_more() -> None:
    provider, source_dao = _provider()
    text = await provider.read_prepared_source(
        BuiltinReadScope("u1", "exec-1"), source_id="stock:600519.SH", offset=10, limit=50
    )
    result = _payload(text)

    assert result["state"] == "ok"
    assert result["offset"] == 10
    assert result["limit"] == 50
    assert result["text"] == source_dao.body[10:60]
    assert result["has_more"] is True
    assert len(source_dao.reads) == 1


async def test_read_prepared_source_clamps_limit_to_context_guard() -> None:
    provider, _ = _provider()
    result = _payload(
        await provider.read_prepared_source(
            BuiltinReadScope("u1", "exec-1"), source_id="stock:600519.SH", offset=0, limit=10**6
        )
    )

    assert result["limit"] == MAX_READ_CHARS
    assert len(result["text"]) == MAX_READ_CHARS


async def test_read_prepared_source_denies_unregistered_or_disabled() -> None:
    provider, _ = _provider((_summary(), _summary("attachment:1", disabled_at="2026-01-02T00:00:00Z")))
    scope = BuiltinReadScope("u1", "exec-1")

    unknown = _payload(await provider.read_prepared_source(scope, source_id="attachment:404", offset=0, limit=10))
    disabled = _payload(await provider.read_prepared_source(scope, source_id="attachment:1", offset=0, limit=10))

    assert unknown == {"state": "denied", "reason": "source_not_in_context"}
    assert disabled == {"state": "unavailable", "reason": "source_disabled"}


async def test_scoped_tool_denies_ts_code_outside_registered_sources() -> None:
    provider, _ = _provider()
    scope = BuiltinReadScope("u1", "exec-1")

    result = _payload(await provider.read_scoped_stock_overview(scope, ts_code="000001.SZ", as_of="2026-01-05"))

    assert result == {"state": "denied", "reason": "ts_code_not_in_scope"}


async def test_scoped_tool_denies_empty_scope() -> None:
    provider, _ = _provider((_summary("attachment:1"),))
    scope = BuiltinReadScope("u1", "exec-1")

    result = _payload(await provider.read_scoped_financials(scope, ts_code="600519.SH", as_of="2026-01-05"))

    assert result == {"state": "denied", "reason": "stock_scope_empty"}


async def test_scoped_tool_requires_valid_as_of() -> None:
    provider, _ = _provider()
    scope = BuiltinReadScope("u1", "exec-1")

    result = _payload(await provider.read_scoped_stock_overview(scope, ts_code="600519.SH", as_of="2026-13-01"))

    assert result == {"state": "denied", "reason": "invalid_as_of"}


async def test_scoped_overview_returns_pit_bounds_and_units() -> None:
    provider, _ = _provider()
    overview = _payload(
        await provider.read_scoped_stock_overview(
            BuiltinReadScope("u1", "exec-1"), ts_code="600519.SH", as_of="2026-01-05"
        )
    )

    assert overview["state"] == "ok"
    assert overview["as_of"] == "2026-01-05"
    assert overview["data_as_of"] == "2026-01-02"
    assert overview["pit_basis"] == "trade_date<=as_of"
    assert overview["quote_units"]["vol"] == "手"
    assert overview["quote_units"]["amount"] == "千元"
    assert overview["indicator_units"]["total_mv"] == "万元"
    assert overview["static_profile_snapshot"] == "current"


async def test_scoped_overview_reports_missing_quote_as_unavailable() -> None:
    provider, _ = _provider(quotes=[])
    result = _payload(
        await provider.read_scoped_stock_overview(
            BuiltinReadScope("u1", "exec-1"), ts_code="600519.SH", as_of="2026-01-05"
        )
    )

    assert result == {"state": "unavailable", "reason": "no_quote_on_or_before_as_of"}


async def test_scoped_financials_returns_all_rows_bounded_by_ann_date() -> None:
    provider, _ = _provider()
    result = _payload(
        await provider.read_scoped_financials(BuiltinReadScope("u1", "exec-1"), ts_code="600519.SH", as_of="2026-01-05")
    )

    assert result["state"] == "ok"
    assert result["pit_basis"] == "ann_date<=as_of"
    assert result["data_as_of"] == "2025-10-30"
    assert result["units"]["total_revenue"] == "元"


async def test_scoped_news_bounds_window_by_as_of() -> None:
    provider, _ = _provider()
    news_dao = provider.news_dao
    assert isinstance(news_dao, _FakeNewsDao)
    result = _payload(
        await provider.read_scoped_news(BuiltinReadScope("u1", "exec-1"), ts_code="600519.SH", as_of="2026-01-05")
    )

    assert result["state"] == "ok"
    assert result["pit_basis"] == "publish_time<=as_of"
    # 晚于截止日的新闻不得出现（DAO 侧按 end_time 截断，这里同时校验窗口下界）。
    assert [item["publish_time"] for item in result["items"]] == ["2026-01-04 09:00:00", "2026-01-03 09:00:00"]
    assert news_dao.calls[0]["end"] == date(2026, 1, 5)
    assert news_dao.calls[0]["start"] == date(2026, 1, 5) - timedelta(days=30)


async def test_tool_without_scope_denies_without_dao_access() -> None:
    provider, source_dao = _provider()
    tools = _tool_map(provider, Mode.EXECUTE)

    result = _payload(await tools["list_prepared_sources"].function(SimpleNamespace(deps=None)))

    assert result == {"state": "denied", "reason": "scope_unavailable"}
    assert source_dao.reads == []


async def test_future_as_of_is_denied(monkeypatch: Any) -> None:
    """R24：截止日晚于决策日会取到未来数据，必须 fail-closed。"""
    monkeypatch.setattr(builtin_read_tools_module, "_decision_day", lambda: date(2026, 1, 5))
    provider, _ = _provider()

    result = _payload(
        await provider.read_scoped_stock_overview(
            BuiltinReadScope("u1", "exec-1"), ts_code="600519.SH", as_of="2026-01-06"
        )
    )

    assert result == {"state": "denied", "reason": "as_of_after_decision_day"}


async def test_disabled_inherited_source_is_reported_and_unreadable() -> None:
    """链路继承停用的来源不得展示为可用，也不得读取正文。"""
    provider, _ = _provider((_summary("attachment:1", disabled_inherited=True),))
    scope = BuiltinReadScope("u1", "exec-1")

    listed = _payload(await provider.list_prepared_sources(scope))
    read = _payload(await provider.read_prepared_source(scope, source_id="attachment:1", offset=0, limit=10))

    assert listed["sources"][0]["disabled"] is True
    assert read == {"state": "unavailable", "reason": "source_disabled"}


async def test_input_revision_is_passed_to_dao_and_read_query() -> None:
    """冻结输入修订必须透传，避免读到后续修订登记的来源。"""
    provider, source_dao = _provider()
    scope = BuiltinReadScope("u1", "exec-1", input_revision=3)

    await provider.list_prepared_sources(scope)
    await provider.read_prepared_source(scope, source_id="stock:600519.SH", offset=0, limit=10)

    assert source_dao.revisions == [3, 3]
    assert source_dao.reads[0][0].input_revision == 3


# --- 覆盖补充：归属归一、标量清洗与异常/不可用分支（R19） ---


class _ListRaisingSourceDao:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    async def list_prepared_sources(self, **kwargs: Any) -> Any:
        raise self.exc

    async def read_source(self, query: Any, *, user_scope: str) -> Any:
        raise AssertionError("not reached")


class _ReadRaisingSourceDao(_FakeSourceDao):
    def __init__(self, exc: BaseException) -> None:
        super().__init__((_summary(),))
        self.exc = exc

    async def read_source(self, query: Any, *, user_scope: str) -> Any:
        raise self.exc


class _RaisingReader:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    async def get_latest_daily_quote(self, ts_code: str, end_date: Any = None) -> Any:
        raise self.exc

    async def get_daily_indicators(self, **kwargs: Any) -> Any:
        raise self.exc

    async def get_financial_reports_history(self, *args: Any, **kwargs: Any) -> Any:
        raise self.exc

    async def get_scored_stock_news(self, *args: Any, **kwargs: Any) -> Any:
        raise self.exc


_SERVICE_ERROR = AgentServiceError(AgentErrorCode.CONFIG_UNAVAILABLE, "db down", "identity-1")
_FATAL_ERRORS = (EngineDisposedError("disposed"), asyncio.CancelledError())


def _replace_dao(provider: DaoBuiltinReadProvider, dao: Any) -> DaoBuiltinReadProvider:
    return replace(provider, dao=dao)


async def test_tool_denies_when_execution_id_missing() -> None:
    provider, source_dao = _provider()
    tools = _tool_map(provider, Mode.DISCUSS)

    result = _payload(
        await tools["list_prepared_sources"].function(
            SimpleNamespace(deps=SimpleNamespace(user_scope="u1", execution_id=""))
        )
    )

    assert result == {"state": "denied", "reason": "scope_unavailable"}
    assert source_dao.revisions == []


async def test_tool_normalizes_invalid_input_revision_to_none() -> None:
    provider, source_dao = _provider()
    tools = _tool_map(provider, Mode.DISCUSS)
    deps = SimpleNamespace(user_scope="u1", execution_id="exec-1", input_revision=True)

    await tools["list_prepared_sources"].function(SimpleNamespace(deps=deps))

    assert source_dao.revisions == [None]


async def test_tool_passes_valid_input_revision() -> None:
    provider, source_dao = _provider()
    tools = _tool_map(provider, Mode.DISCUSS)
    deps = SimpleNamespace(user_scope="u1", execution_id="exec-1", input_revision=3)

    await tools["list_prepared_sources"].function(SimpleNamespace(deps=deps))

    assert source_dao.revisions == [3]


def test_safe_scalar_normalizes_missing_and_native_values() -> None:
    class _Item:
        def item(self) -> int:
            return 7

    class _BrokenItem:
        def item(self) -> int:
            raise TypeError("no scalar")

    assert _safe_scalar(None) is None
    assert _safe_scalar(float("nan")) is None
    assert _safe_scalar(pd.NaT) is None
    # pd.isna(序列) 返回数组，真值判断抛错 → 按原值返回（不猜测）。
    assert _safe_scalar([1, 2]) == [1, 2]
    assert _safe_scalar(date(2026, 1, 2)) == "2026-01-02"
    assert _safe_scalar(_Item()) == 7
    broken = _BrokenItem()
    assert _safe_scalar(broken) is broken


def test_parse_as_of_and_ts_code_reject_invalid_shapes() -> None:
    assert _parse_as_of("   ") is None
    assert _ts_code(cast_any(None)) is None
    assert _ts_code("600519SH") is None
    assert _ts_code("600519.HK") is None


def cast_any(value: object) -> Any:
    return value


async def test_scoped_scope_skips_invalid_derived_ts_code() -> None:
    provider, _ = _provider((_summary("stock:60051"),))

    result = _payload(
        await provider.read_scoped_stock_overview(
            BuiltinReadScope("u1", "exec-1"), ts_code="600519.SH", as_of="2026-01-05"
        )
    )

    assert result == {"state": "denied", "reason": "stock_scope_empty"}


@pytest.mark.parametrize("exc", _FATAL_ERRORS)
async def test_list_and_read_propagate_fatal_errors(exc: BaseException) -> None:
    scope = BuiltinReadScope("u1", "exec-1")
    listing = _replace_dao(_provider()[0], _ListRaisingSourceDao(exc))
    reading = _replace_dao(_provider()[0], _ReadRaisingSourceDao(exc))

    with pytest.raises(type(exc)) as raised:
        await listing.list_prepared_sources(scope)
    assert raised.value is exc
    with pytest.raises(type(exc)) as raised:
        await listing.read_prepared_source(scope, source_id="stock:600519.SH", offset=0, limit=10)
    assert raised.value is exc
    with pytest.raises(type(exc)) as raised:
        await reading.read_prepared_source(scope, source_id="stock:600519.SH", offset=0, limit=10)
    assert raised.value is exc
    with pytest.raises(type(exc)) as raised:
        await listing.read_source_text(scope, "stock:600519.SH")
    assert raised.value is exc


async def test_list_and_read_map_service_error_to_unavailable() -> None:
    scope = BuiltinReadScope("u1", "exec-1")
    provider = _replace_dao(_provider()[0], _ListRaisingSourceDao(_SERVICE_ERROR))

    assert _payload(await provider.list_prepared_sources(scope)) == {
        "state": "unavailable",
        "reason": "CONFIG_UNAVAILABLE",
    }
    assert _payload(await provider.read_prepared_source(scope, source_id="stock:600519.SH", offset=0, limit=10)) == {
        "state": "unavailable",
        "reason": "CONFIG_UNAVAILABLE",
    }
    assert await provider.read_source_text(scope, "stock:600519.SH") is None


async def test_read_prepared_source_maps_read_service_error_to_unavailable() -> None:
    scope = BuiltinReadScope("u1", "exec-1")
    provider = _replace_dao(_provider()[0], _ReadRaisingSourceDao(_SERVICE_ERROR))

    result = _payload(await provider.read_prepared_source(scope, source_id="stock:600519.SH", offset=0, limit=10))

    assert result == {"state": "unavailable", "reason": "CONFIG_UNAVAILABLE"}


async def test_scoped_source_scope_errors_fail_closed() -> None:
    scope = BuiltinReadScope("u1", "exec-1")
    service_error = _replace_dao(_provider()[0], _ListRaisingSourceDao(_SERVICE_ERROR))

    for call in (
        service_error.read_scoped_stock_overview(scope, ts_code="600519.SH", as_of="2026-01-05"),
        service_error.read_scoped_financials(scope, ts_code="600519.SH", as_of="2026-01-05"),
        service_error.read_scoped_news(scope, ts_code="600519.SH", as_of="2026-01-05"),
    ):
        assert _payload(await call) == {"state": "unavailable", "reason": "CONFIG_UNAVAILABLE"}

    for exc in _FATAL_ERRORS:
        fatal = _replace_dao(_provider()[0], _ListRaisingSourceDao(exc))
        with pytest.raises(type(exc)) as raised:
            await fatal.read_scoped_stock_overview(scope, ts_code="600519.SH", as_of="2026-01-05")
        assert raised.value is exc


async def test_read_prepared_source_reports_unreadable_locator_states() -> None:
    scope = BuiltinReadScope("u1", "exec-1")
    pending, _ = _provider((_summary(read_state=ReadState.UNREAD),))
    missing = _replace_dao(_provider()[0], _FakeSourceDao((replace(_summary(), locator_payload=None),)))
    invalid = _replace_dao(_provider()[0], _FakeSourceDao((replace(_summary(), locator_payload="{not-json"),)))
    empty = _provider(body="   ")[0]

    assert _payload(await pending.read_prepared_source(scope, source_id="stock:600519.SH", offset=0, limit=10)) == {
        "state": "unavailable",
        "reason": "source_unread",
    }
    assert _payload(await missing.read_prepared_source(scope, source_id="stock:600519.SH", offset=0, limit=10)) == {
        "state": "unavailable",
        "reason": "locator_missing",
    }
    assert _payload(await invalid.read_prepared_source(scope, source_id="stock:600519.SH", offset=0, limit=10)) == {
        "state": "unavailable",
        "reason": "locator_invalid",
    }
    assert _payload(await empty.read_prepared_source(scope, source_id="stock:600519.SH", offset=0, limit=10)) == {
        "state": "unavailable",
        "reason": "representation_not_available",
    }


async def test_read_source_text_returns_body_only_when_fully_readable() -> None:
    scope = BuiltinReadScope("u1", "exec-1")
    provider, _ = _provider()

    assert await provider.read_source_text(scope, "stock:600519.SH") == "正文内容" * 2000
    assert await provider.read_source_text(scope, "attachment:404") is None

    for summary in (
        _summary(read_state=ReadState.UNREAD),
        _summary(disabled_at="2026-01-02T00:00:00Z"),
        _summary(disabled_inherited=True),
        _summary(tombstoned=True),
        replace(_summary(), locator_payload=None),
        replace(_summary(), locator_payload="{not-json"),
    ):
        unreadable = _replace_dao(provider, _FakeSourceDao((summary,)))
        assert await unreadable.read_source_text(scope, "stock:600519.SH") is None

    blank = _provider(body="   ")[0]
    assert await blank.read_source_text(scope, "stock:600519.SH") is None


async def test_read_source_text_read_failure_paths() -> None:
    scope = BuiltinReadScope("u1", "exec-1")

    for exc in _FATAL_ERRORS:
        with pytest.raises(type(exc)) as raised:
            await _replace_dao(_provider()[0], _ReadRaisingSourceDao(exc)).read_source_text(scope, "stock:600519.SH")
        assert raised.value is exc

    service_failed = _replace_dao(_provider()[0], _ReadRaisingSourceDao(_SERVICE_ERROR))
    assert await service_failed.read_source_text(scope, "stock:600519.SH") is None


async def test_scoped_tool_rejects_malformed_ts_code() -> None:
    provider, _ = _provider()

    result = _payload(
        await provider.read_scoped_stock_overview(
            BuiltinReadScope("u1", "exec-1"), ts_code="600519.HK", as_of="2026-01-05"
        )
    )

    assert result == {"state": "denied", "reason": "invalid_ts_code"}


@pytest.mark.parametrize("exc", (*_FATAL_ERRORS, _SERVICE_ERROR))
async def test_scoped_overview_fails_closed_on_market_reader_error(exc: BaseException) -> None:
    provider = replace(_provider()[0], quote_dao=_RaisingReader(exc))
    scope = BuiltinReadScope("u1", "exec-1")

    if isinstance(exc, AgentServiceError):
        result = _payload(await provider.read_scoped_stock_overview(scope, ts_code="600519.SH", as_of="2026-01-05"))
        assert result == {"state": "unavailable", "reason": "CONFIG_UNAVAILABLE"}
    else:
        with pytest.raises(type(exc)) as raised:
            await provider.read_scoped_stock_overview(scope, ts_code="600519.SH", as_of="2026-01-05")
        assert raised.value is exc


@pytest.mark.parametrize("exc", (*_FATAL_ERRORS, _SERVICE_ERROR))
async def test_scoped_financials_fail_closed_on_reader_error(exc: BaseException) -> None:
    provider = replace(_provider()[0], financial_dao=_RaisingReader(exc))
    scope = BuiltinReadScope("u1", "exec-1")

    if isinstance(exc, AgentServiceError):
        result = _payload(await provider.read_scoped_financials(scope, ts_code="600519.SH", as_of="2026-01-05"))
        assert result == {"state": "unavailable", "reason": "CONFIG_UNAVAILABLE"}
    else:
        with pytest.raises(type(exc)) as raised:
            await provider.read_scoped_financials(scope, ts_code="600519.SH", as_of="2026-01-05")
        assert raised.value is exc


async def test_scoped_financials_without_rows_is_unavailable() -> None:
    class _EmptyFinancials(_FakeFinancialDao):
        async def get_financial_reports_history(
            self, ts_code: str, periods: int = 8, as_of_date: Any = None
        ) -> pd.DataFrame:
            return pd.DataFrame()

    provider = replace(_provider()[0], financial_dao=_EmptyFinancials())

    result = _payload(
        await provider.read_scoped_financials(BuiltinReadScope("u1", "exec-1"), ts_code="600519.SH", as_of="2026-01-05")
    )

    assert result == {"state": "unavailable", "reason": "no_financials_on_or_before_as_of"}


@pytest.mark.parametrize("exc", (*_FATAL_ERRORS, _SERVICE_ERROR))
async def test_scoped_news_fail_closed_on_reader_error(exc: BaseException) -> None:
    provider = replace(_provider()[0], news_dao=_RaisingReader(exc))
    scope = BuiltinReadScope("u1", "exec-1")

    if isinstance(exc, AgentServiceError):
        result = _payload(await provider.read_scoped_news(scope, ts_code="600519.SH", as_of="2026-01-05"))
        assert result == {"state": "unavailable", "reason": "CONFIG_UNAVAILABLE"}
    else:
        with pytest.raises(type(exc)) as raised:
            await provider.read_scoped_news(scope, ts_code="600519.SH", as_of="2026-01-05")
        assert raised.value is exc


async def test_scoped_news_denies_before_reader_and_reports_empty_and_truncation() -> None:
    scope = BuiltinReadScope("u1", "exec-1")
    provider, _ = _provider()

    denied = _payload(await provider.read_scoped_news(scope, ts_code="000001.SZ", as_of="2026-01-05"))
    assert denied == {"state": "denied", "reason": "ts_code_not_in_scope"}

    class _EmptyNews(_FakeNewsDao):
        async def get_scored_stock_news(
            self, ts_code: str, start_time: Any = None, end_time: Any = None
        ) -> pd.DataFrame:
            return pd.DataFrame()

    class _LongNews(_FakeNewsDao):
        async def get_scored_stock_news(
            self, ts_code: str, start_time: Any = None, end_time: Any = None
        ) -> pd.DataFrame:
            return pd.DataFrame(
                [{"ts_code": ts_code, "publish_time": "2026-01-03 09:00:00", "title": "a", "content": "x" * 600}]
            )

    empty = _payload(
        await replace(provider, news_dao=_EmptyNews()).read_scoped_news(scope, ts_code="600519.SH", as_of="2026-01-05")
    )
    assert empty == {"state": "unavailable", "reason": "no_news_in_window"}

    long_news = _payload(
        await replace(provider, news_dao=_LongNews()).read_scoped_news(scope, ts_code="600519.SH", as_of="2026-01-05")
    )
    assert len(long_news["items"][0]["content"]) == 500
    assert long_news["items"][0]["content_truncated"] is True


# --- D08-05：已撤用 / 墓碑化标的必须移出按标读取范围（来源撤用绕过） ---

#: 撤用、墓碑与不可读状态的标的来源形态（都不构成本执行可读取的标的）。
_WITHDRAWN_SUMMARIES: tuple[SourceReadSummary, ...] = (
    _summary(tombstoned=True),
    _summary(disabled_at="2026-01-02T00:00:00Z"),
    _summary(disabled_inherited=True),
    _summary(read_state=ReadState.DISABLED),
    _summary(read_state=ReadState.UNREAD),
)


def test_scoped_ts_codes_keeps_only_readable_non_withdrawn_sources() -> None:
    summaries = (
        _summary(),
        _summary("stock:000001.SZ", read_state=ReadState.PARTIAL),
        _summary("stock:000002.SZ", tombstoned=True),
        _summary("stock:000004.SZ", disabled_at="2026-01-02T00:00:00Z"),
        _summary("stock:000005.SZ", disabled_inherited=True),
        _summary("stock:000006.SZ", read_state=ReadState.DISABLED),
        _summary("stock:000007.SZ", read_state=ReadState.UNREAD),
        _summary("attachment:1"),
    )

    assert _scoped_ts_codes(summaries) == frozenset({"600519.SH", "000001.SZ"})


@pytest.mark.parametrize("summary", _WITHDRAWN_SUMMARIES)
@pytest.mark.parametrize("tool_name", EXECUTE_ONLY_TOOL_NAMES)
async def test_scoped_tool_denies_withdrawn_stock_before_reading(summary: SourceReadSummary, tool_name: str) -> None:
    """撤用/墓碑/非可读标的不得留在 scope 内，拒绝发生在任何行情、财务、新闻读取之前。"""
    provider, _ = _provider((summary,))
    quote_dao, financial_dao, news_dao = provider.quote_dao, provider.financial_dao, provider.news_dao
    assert isinstance(quote_dao, _FakeQuoteDao)
    assert isinstance(financial_dao, _FakeFinancialDao)
    assert isinstance(news_dao, _FakeNewsDao)
    scope = BuiltinReadScope("u1", "exec-1")
    calls = {
        "read_scoped_stock_overview": provider.read_scoped_stock_overview,
        "read_scoped_financials": provider.read_scoped_financials,
        "read_scoped_news": provider.read_scoped_news,
    }

    result = _payload(await calls[tool_name](scope, ts_code="600519.SH", as_of="2026-01-05"))

    assert result == {"state": "denied", "reason": "stock_scope_empty"}
    assert (quote_dao.calls, financial_dao.calls, news_dao.calls) == ([], [], [])


async def test_scoped_scope_drops_withdrawn_stock_but_keeps_readable_neighbour() -> None:
    """过滤只剔除撤用标的，同一执行内其余可读标的仍在范围内。"""
    provider, _ = _provider((_summary(tombstoned=True), _summary("stock:000001.SZ")))
    scope = BuiltinReadScope("u1", "exec-1")

    withdrawn = _payload(await provider.read_scoped_stock_overview(scope, ts_code="600519.SH", as_of="2026-01-05"))
    readable = _payload(await provider.read_scoped_financials(scope, ts_code="000001.SZ", as_of="2026-01-05"))

    assert withdrawn == {"state": "denied", "reason": "ts_code_not_in_scope"}
    assert readable["state"] == "ok"


async def test_scoped_overview_queries_bounded_latest_quote_only() -> None:
    """D08-05：只取 ``trade_date <= as_of`` 的最新一行，不再全历史查询后取末行。"""
    provider, _ = _provider()
    quote_dao = provider.quote_dao
    assert isinstance(quote_dao, _FakeQuoteDao)

    result = _payload(
        await provider.read_scoped_stock_overview(
            BuiltinReadScope("u1", "exec-1"), ts_code="600519.SH", as_of="2026-01-05"
        )
    )

    assert result["state"] == "ok"
    # 唯一一次行情查询：携带 PIT 上界，且不含 start_date（没有全历史扫描面）。
    assert quote_dao.calls == [{"ts_code": "600519.SH", "end_date": date(2026, 1, 5)}]
