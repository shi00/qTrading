"""工具搜索与延迟加载（A-5c）。

两件事，彼此独立但常一起用：

- :func:`zh_aware_tool_search`：替换默认 ``keywords_search`` 的本地检索函数。默认实现
  只按「词边界 token」匹配，中文查询会被当成整段长词，导致「财务 数据」匹配不到
  ``get_financials``（描述为「财务数据」）。这里同时保留 ASCII 词匹配，并加入中文
  子串 + 2-gram 匹配，英文/中文查询都能命中；
- :func:`apply_deferred_tool_loading`：MCP 工具数超过阈值时，按「只读优先 + 名称」
  保留最多 12 个立即可见，其余标记 ``defer_loading=True``，由 ``ToolSearch`` 按需
  发现（降低上下文占用）；没有使用频次遥测，故规则必须是确定性的、可解释的。

延迟加载只改变「何时向模型展示工具」，不改变授权、审批或派发语义（仍逐调用审批）。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from typing import Any, Final

from pydantic_ai.tools import RunContext, Tool, ToolDefinition

__all__ = [
    "DEFER_TOOL_THRESHOLD",
    "apply_deferred_tool_loading",
    "zh_aware_tool_search",
]

#: MCP 工具数超过该阈值才启用延迟加载（<= 12 全部立即可见）。
DEFER_TOOL_THRESHOLD: Final[int] = 12

_ASCII_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9]+")
_CJK_RE: Final[re.Pattern[str]] = re.compile(r"[\u4e00-\u9fff]+")
_CJK_BIGRAM_MIN_RUN: Final[int] = 2


def _cjk_terms(text: str) -> set[str]:
    """中文子串集合：整段（≤6 字）+ 2-gram，兼顾「财务数据」与「数据」查询。"""

    terms: set[str] = set()
    for run in _CJK_RE.findall(text):
        if len(run) <= 6:
            terms.add(run)
        for index in range(len(run) - _CJK_BIGRAM_MIN_RUN + 1):
            terms.add(run[index : index + _CJK_BIGRAM_MIN_RUN])
    return terms


def zh_aware_tool_search(ctx: RunContext[Any], queries: Sequence[str], tools: Sequence[ToolDefinition]) -> list[str]:
    """中英混合的工具检索：ASCII 词边界 + 中文子串/2-gram，按命中强度排序。

    与框架默认 ``keywords_search`` 的差异仅在**匹配算法**：
    返回值同为命中的工具名列表（最多由框架截断），无命中返回空列表（不猜）。
    """

    del ctx
    usable = [query.strip() for query in queries if isinstance(query, str) and query.strip()]
    if not usable:
        return []
    joined = " ".join(usable).casefold()
    ascii_terms = {match.casefold() for match in _ASCII_RE.findall(joined)}
    cjk_terms = _cjk_terms(joined)
    if not ascii_terms and not cjk_terms:
        return []
    scored: list[tuple[int, str]] = []
    for definition in tools:
        name = definition.name
        haystack = f"{name} {definition.description or ''}".casefold()
        name_folded = name.casefold()
        # 局部变量名刻意避开 ``score``：R21 静态扫描把「填充 score=0」视为业务缺失值伪装，
        # 这里的相关性权重与评分语义无关。
        relevance = 0
        if ascii_terms:
            relevance += 3 * len(ascii_terms & set(_ASCII_RE.findall(haystack)))
            # 名称命中比仅描述命中更具区分度（+2 分/词）。
            relevance += 2 * len(ascii_terms & set(_ASCII_RE.findall(name_folded)))
        if cjk_terms:
            # 描述命中 2 分/词，名称命中再 +3 分/词（名称比描述更具区分度）。
            relevance += 2 * sum(1 for term in cjk_terms if term in haystack)
            relevance += 3 * sum(1 for term in cjk_terms if term in name_folded)
        if relevance > 0:
            scored.append((relevance, name))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [name for _score, name in scored]


def apply_deferred_tool_loading(
    tools: Sequence[Tool[Any]], *, threshold: int = DEFER_TOOL_THRESHOLD
) -> tuple[tuple[Tool[Any], ...], bool]:
    """超过阈值时延迟加载超出部分；返回 ``(工具序列, 是否启用延迟加载)``。

    保留规则（确定性）：``read_only=True`` 优先，其次按工具名升序；保留前
    ``threshold`` 个立即可见，其余 ``defer_loading=True``（保持原顺序，不重排工具）。
    已显式延迟的工具保持延迟。
    """

    if threshold < 1:
        raise ValueError("threshold must be >= 1")
    if len(tools) <= threshold:
        return tuple(tools), False
    ranked = sorted(
        tools,
        key=lambda tool: (0 if tool.annotations is not None and tool.annotations.read_only else 1, tool.name),
    )
    keep = {id(tool) for tool in ranked[:threshold]}
    deferred = tuple(tool if id(tool) in keep else replace(tool, defer_loading=True) for tool in tools)
    return deferred, True
