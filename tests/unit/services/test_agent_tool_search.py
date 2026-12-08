"""A-5c 工具检索（中英混合）与延迟加载阈值。"""

from __future__ import annotations

from typing import Any

from pydantic_ai import Tool
from pydantic_ai.tools import ToolAnnotations, ToolDefinition

from services.agent_service.tool_search import (
    DEFER_TOOL_THRESHOLD,
    apply_deferred_tool_loading,
    zh_aware_tool_search,
)


def _definition(name: str, description: str) -> ToolDefinition:
    return ToolDefinition(name=name, description=description)


def test_english_queries_match_by_word_boundary() -> None:
    tools = [
        _definition("get_stock_price", "Return the latest price for a stock"),
        _definition("send_email", "Send an email message"),
    ]

    assert zh_aware_tool_search(None, ["stock price"], tools) == ["get_stock_price"]  # type: ignore[arg-type]
    assert zh_aware_tool_search(None, ["mail"], tools) == []  # type: ignore[arg-type]


def test_chinese_query_matches_description_by_substring_and_bigram() -> None:
    tools = [
        _definition("get_financials", "读取公司财务数据与报表"),
        _definition("get_news", "读取公司公告与新闻"),
    ]

    assert zh_aware_tool_search(None, ["财务数据"], tools) == ["get_financials"]  # type: ignore[arg-type]
    assert zh_aware_tool_search(None, ["公告"], tools) == ["get_news"]  # type: ignore[arg-type]


def test_chinese_bigram_bridges_partial_queries() -> None:
    tools = [_definition("get_financials", "返回公司财务数据")]

    # 仅 2 个字也能命中（默认 keywords_search 会因整段 token 失配）。
    assert zh_aware_tool_search(None, ["财务"], tools) == ["get_financials"]  # type: ignore[arg-type]


def test_ranking_prefers_name_hits_and_is_deterministic() -> None:
    tools = [
        _definition("a_tool", "stock analysis"),
        _definition("stock_tool", "generic analysis"),
        _definition("b_tool", "stock"),
    ]

    first = zh_aware_tool_search(None, ["stock"], tools)  # type: ignore[arg-type]
    second = zh_aware_tool_search(None, ["stock"], tools)  # type: ignore[arg-type]

    assert first == second
    assert first[0] == "stock_tool"
    assert set(first) == {"stock_tool", "a_tool", "b_tool"}


def test_empty_or_unmatched_query_returns_no_guess() -> None:
    tools = [_definition("get_stock", "stock data")]

    assert zh_aware_tool_search(None, [], tools) == []  # type: ignore[arg-type]
    assert zh_aware_tool_search(None, ["  "], tools) == []  # type: ignore[arg-type]
    assert zh_aware_tool_search(None, ["不存在的工具"], tools) == []  # type: ignore[arg-type]


def _tool(name: str, *, read_only: bool) -> Tool[Any]:
    from dataclasses import replace

    async def _fn(value: int) -> str:  # pragma: no cover - schema only
        return str(value)

    tool = Tool(_fn, name=name, description=name, takes_ctx=False)
    return replace(tool, annotations=ToolAnnotations(read_only=read_only))


def test_threshold_not_exceeded_keeps_all_tools_immediate() -> None:
    tools = [_tool(f"tool_{index:02d}", read_only=False) for index in range(DEFER_TOOL_THRESHOLD)]

    result, deferred = apply_deferred_tool_loading(tools)

    assert deferred is False
    assert result == tuple(tools)
    assert all(tool.defer_loading is False for tool in result)


def test_exceeding_threshold_defers_remainder_with_read_only_priority() -> None:
    tools = [_tool(f"tool_{index:02d}", read_only=False) for index in range(13)]
    tools.append(_tool("z_read_only", read_only=True))

    result, deferred = apply_deferred_tool_loading(tools, threshold=3)

    assert deferred is True
    # 保持原顺序，仅标记延迟；只读工具优先保留。
    assert [tool.name for tool in result] == [tool.name for tool in tools]
    kept = [tool.name for tool in result if tool.defer_loading is False]
    assert "z_read_only" in kept
    assert len(kept) == 3
    assert len([tool for tool in result if tool.defer_loading]) == 11


def test_already_deferred_tool_stays_deferred() -> None:
    from dataclasses import replace

    tools = [_tool(f"tool_{index:02d}", read_only=False) for index in range(4)]
    tools[0] = replace(tools[0], defer_loading=True)

    result, deferred = apply_deferred_tool_loading(tools, threshold=4)

    assert deferred is False
    assert result[0].defer_loading is True
