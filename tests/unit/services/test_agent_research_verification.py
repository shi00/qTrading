"""C-1 研究成果引用核验：来源闭包、归一化原文、状态聚合与单位告警。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, cast

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, StatePart, TextPart, ToolCallPart, ToolReturnPart

from services.agent_service.leaf_output import LeafEvidenceCitation, LeafResearchReport
from services.agent_service.research_verification import (
    EvidenceCollector,
    ResearchEvidenceStateCapability,
    ResearchVerification,
    compute_verification_fields,
    record_tool_evidence,
)


def _report(*citations: tuple[str, str], object_rows: list[dict[str, Any]] | None = None) -> LeafResearchReport:
    return LeafResearchReport(
        summary="结论",
        key_points=["要点"],
        body_markdown="正文",
        object_rows=object_rows or [],
        citations=[LeafEvidenceCitation(source_id=source_id, excerpt=excerpt) for source_id, excerpt in citations],
        goal_met="full",
    )


def _verifier(
    bodies: dict[str, str] | None = None,
    *,
    allowed: tuple[str, ...] = ("source:one",),
    evidence: EvidenceCollector | None = None,
) -> ResearchVerification:
    async def _load(source_id: str) -> str | None:
        return (bodies or {}).get(source_id)

    return ResearchVerification(
        allowed_source_ids=frozenset(allowed),
        evidence=evidence or EvidenceCollector(),
        source_text=_load,
    )


async def test_all_citations_verified_is_program_verified() -> None:
    verifier = _verifier({"source:one": "公司净利润为 12.5 亿元，同比增长 8%。"})

    outcome = await verifier.evaluate(_report(("source:one", "净利润为 12.5 亿元")))

    assert outcome.fields.verification_state == "program_verified"
    assert outcome.fields.source_available_state == "ready"
    assert outcome.retryable_problems == ()


async def test_mcp_evidence_citation_is_verified() -> None:
    """ERR-06：MCP 工具结果登记证据后，引用该 evidence_id 不再被误判「捏造来源」。"""

    collector = EvidenceCollector()
    collector.record("mcp:svc-1:search:op-1", '{"title":"新闻","url":"https://example.com"}')
    verifier = _verifier(evidence=collector)

    outcome = await verifier.evaluate(_report(("mcp:svc-1:search:op-1", "新闻")))

    assert outcome.fields.verification_state == "program_verified"
    assert outcome.retryable_problems == ()


async def test_unknown_source_is_retryable_not_faked() -> None:
    verifier = _verifier({"source:one": "正文"})

    outcome = await verifier.evaluate(_report(("source:missing", "正文")))

    assert outcome.fields.verification_state == "unverified"
    assert outcome.retryable_problems == ("citations[0]:source_not_in_context",)
    guard = verifier.guardrail()
    result = await guard.guard(  # type: ignore[union-attr]
        LeafResearchReport(
            summary="s",
            key_points=[],
            body_markdown="b",
            citations=[LeafEvidenceCitation(source_id="source:missing", excerpt="正文")],
        ),
    )
    assert result.action == "retry"


async def test_partial_verified_when_some_citations_unresolved() -> None:
    verifier = _verifier({"source:one": "营收 10 亿元"})

    outcome = await verifier.evaluate(_report(("source:one", "营收 10 亿元"), ("source:missing", "x")))

    assert outcome.fields.verification_state == "partial_verified"
    assert outcome.fields.verified == 1 and outcome.fields.total == 2


async def test_excerpt_normalization_matches_fullwidth_and_whitespace() -> None:
    verifier = _verifier({"source:one": "净利润为１２．５亿元"})

    outcome = await verifier.evaluate(_report(("source:one", "净利润为 12.5 亿元")))

    assert outcome.fields.verification_state == "program_verified"


async def test_missing_excerpt_is_warning_not_retryable() -> None:
    """原文缺失属于表达问题，重试无法确定性修复：记 warning、不触发重试。"""
    verifier = _verifier({"source:one": "正文"})

    outcome = await verifier.evaluate(_report(("source:one", "")))

    assert outcome.retryable_problems == ()
    assert outcome.fields.verification_state == "unverified"
    assert outcome.fields.data_warnings == ("citations[0]:excerpt_missing",)


async def test_excerpt_not_found_records_partial_and_warning() -> None:
    """转述/抽取差异按方案 C-1 记录通过率与提醒，不把整叶重试到失败。"""
    verifier = _verifier({"source:one": "正文没有这句话"})

    outcome = await verifier.evaluate(_report(("source:one", "另一句话")))

    assert outcome.retryable_problems == ()
    assert outcome.fields.verification_state == "unverified"
    assert outcome.fields.data_warnings == ("citations[0]:excerpt_not_found",)


async def test_excerpt_mismatch_with_one_hit_is_partial_verified() -> None:
    verifier = _verifier({"source:one": "营收 10 亿元"})

    outcome = await verifier.evaluate(_report(("source:one", "营收 10 亿元"), ("source:one", "没有这句话")))

    assert outcome.retryable_problems == ()
    assert outcome.fields.verification_state == "partial_verified"
    assert outcome.fields.data_warnings == ("citations[1]:excerpt_not_found",)


async def test_unavailable_source_is_not_reported_as_verified() -> None:
    verifier = _verifier(bodies={})

    outcome = await verifier.evaluate(_report(("source:one", "正文")))

    assert outcome.fields.verification_state == "unverified"
    assert outcome.fields.source_available_state == "unavailable"
    # 正文不可得是「无法核验」，不是模型可修复的错误，不触发无意义重试。
    assert outcome.retryable_problems == ()
    assert outcome.fields.data_warnings == ("citations[0]:source_unavailable",)


async def test_tool_evidence_citation_is_verified() -> None:
    evidence = EvidenceCollector()
    evidence.record("tool:read_scoped_stock_overview:600519.SH:2026-01-05", '{"close":1500}')
    verifier = _verifier(evidence=evidence)

    outcome = await verifier.evaluate(_report(("tool:read_scoped_stock_overview:600519.SH:2026-01-05", "1500")))

    assert outcome.fields.verification_state == "program_verified"


async def test_naked_amount_without_unit_is_data_warning_only() -> None:
    verifier = _verifier({"source:one": "正文"})

    outcome = await verifier.evaluate(
        _report(
            ("source:one", "正文"),
            object_rows=[
                {"total_mv": 19000.0, "pe": 30.0},
                {"total_mv": 19000.0, "total_mv_unit": "万元", "roe": 15.0},
            ],
        )
    )

    assert outcome.fields.data_warnings == ("object_rows[0].total_mv:missing_unit",)
    assert outcome.fields.verification_state == "program_verified"


def test_zero_citations_is_unverified_and_unknown_source_state() -> None:
    fields = compute_verification_fields(verified=0, total=0, source_unavailable=False, data_warnings=())

    assert fields.verification_state == "unverified"
    assert fields.source_available_state == "unknown"


async def test_guardrail_allows_non_report_output() -> None:
    """非研究成果（如主对话文本）不参与引用核验，直接放行。"""

    guard = _verifier({"source:one": "正文"}).guardrail()

    result = await guard.guard({"text": "普通输出"})  # type: ignore[arg-type]  # [reason: 用例显式喂入非 LeafResearchReport 输出，验证护栏跳过]

    assert result.action == "allow"


async def test_guardrail_allows_verified_report() -> None:
    guard = _verifier({"source:one": "公司净利润为 12.5 亿元"}).guardrail()

    result = await guard.guard(_report(("source:one", "净利润为 12.5 亿元")))  # type: ignore[arg-type]  # [reason: harness 护栏按 (output) 单参签名调用]

    assert result.action == "allow"


class _Ctx:
    def __init__(self, deps: object) -> None:
        self.deps = deps


class TestRecordToolEvidence:
    """工具证据登记只对 ``state=ok`` 且带 ``evidence_id`` 的 JSON 生效。"""

    def test_ok_payload_with_evidence_id_is_recorded(self) -> None:
        collector = EvidenceCollector()
        ctx = _Ctx(type("Deps", (), {"evidence": collector})())

        record_tool_evidence(ctx, '{"state":"ok","evidence_id":"tool:op-1","close":1500}')

        assert collector.items == {"tool:op-1": '{"state":"ok","evidence_id":"tool:op-1","close":1500}'}

    def test_non_ok_state_is_ignored(self) -> None:
        collector = EvidenceCollector()
        ctx = _Ctx(type("Deps", (), {"evidence": collector})())

        record_tool_evidence(ctx, '{"state":"error","evidence_id":"tool:op-1"}')

        assert collector.items == {}

    def test_non_json_payload_is_ignored(self) -> None:
        collector = EvidenceCollector()
        ctx = _Ctx(type("Deps", (), {"evidence": collector})())

        record_tool_evidence(ctx, "not-json")

        assert collector.items == {}

    def test_missing_evidence_id_is_ignored(self) -> None:
        collector = EvidenceCollector()
        ctx = _Ctx(type("Deps", (), {"evidence": collector})())

        record_tool_evidence(ctx, '{"state":"ok"}')

        assert collector.items == {}

    def test_context_without_collector_is_ignored(self) -> None:
        record_tool_evidence(_Ctx(object()), '{"state":"ok","evidence_id":"tool:op-1"}')
        record_tool_evidence(_Ctx(type("Deps", (), {"evidence": "not-a-collector"})()), '{"state":"ok"}')


class _StateCtx:
    """``get_state(ctx)`` 所需的最小运行上下文（deps + 持久历史）。"""

    def __init__(self, deps: Any, messages: Sequence[Any] = ()) -> None:
        self.deps = deps
        self.messages = list(messages)


def _tool_return(content: str) -> ModelRequest:
    return ModelRequest(parts=[ToolReturnPart(tool_name="probe", content=content, tool_call_id="c1")])


def _registry(value: Any) -> dict[str, Any]:
    return value["citable_evidence_registry"]


def _state_value(part: StatePart) -> Any:
    """``StatePart`` 的当前值：字符串内容按 JSON 解析，结构化内容读 ``value``。"""

    content = part.content
    return json.loads(content) if isinstance(content, str) else content.value


class TestResearchEvidenceStateCapability:
    """OPT-02：可引用 ID 白名单跨压缩不丢，且重放可从历史确定性重建。"""

    def test_history_rebuild_matches_memory_and_skips_failed_results(self) -> None:
        capability = ResearchEvidenceStateCapability(
            allowed_source_ids=frozenset({"source:two", "source:one"}), evidence=EvidenceCollector()
        )
        ctx = cast(
            Any,
            _StateCtx(
                object(),
                (
                    _tool_return('{"state":"ok","evidence_id":"tool:a","value":1}'),
                    # MCP 证据封装：不带 state 键。
                    _tool_return('{"evidence_id":"mcp:svc:search:op-1","result":[1,2]}'),
                    _tool_return('{"state":"error","evidence_id":"tool:failed"}'),
                    _tool_return("not-json"),
                ),
            ),
        )

        state = capability.get_state(ctx)

        assert _registry(state)["frozen_source_ids"] == ["source:one", "source:two"]
        assert _registry(state)["tool_evidence_ids"] == ["mcp:svc:search:op-1", "tool:a"]

    def test_empty_memory_replay_rebuilds_same_registry(self) -> None:
        """DBOS 重放跳过工具体（内存为空）时，历史重建结果与原始运行一致。"""

        collector = EvidenceCollector()
        collector.record("tool:a", '{"state":"ok","evidence_id":"tool:a","value":1}')
        history = (_tool_return('{"state":"ok","evidence_id":"tool:a","value":1}'),)
        original = ResearchEvidenceStateCapability(allowed_source_ids=frozenset({"source:one"}), evidence=collector)
        replay = ResearchEvidenceStateCapability(
            allowed_source_ids=frozenset({"source:one"}), evidence=EvidenceCollector()
        )

        assert replay.get_state(cast(Any, _StateCtx(object(), history))) == original.get_state(
            cast(Any, _StateCtx(object(), history))
        )

    def test_unchanged_value_stays_equal_and_new_evidence_extends_it(self) -> None:
        collector = EvidenceCollector()
        collector.record("tool:a", '{"state":"ok","evidence_id":"tool:a"}')
        capability = ResearchEvidenceStateCapability(allowed_source_ids=frozenset(), evidence=collector)
        ctx = cast(Any, _StateCtx(object()))

        first = capability.get_state(ctx)
        assert capability.get_state(ctx) == first
        collector.record("tool:b", '{"state":"ok","evidence_id":"tool:b"}')

        second = capability.get_state(ctx)
        assert _registry(first)["tool_evidence_ids"] == ["tool:a"]
        assert _registry(second)["tool_evidence_ids"] == ["tool:a", "tool:b"]

    def test_memory_survives_compacted_history(self) -> None:
        """压缩丢弃早期工具返回后，内存收集器仍让 ID 留在白名单里（框架全量重申）。"""

        collector = EvidenceCollector()
        collector.record("tool:a", '{"state":"ok","evidence_id":"tool:a"}')
        capability = ResearchEvidenceStateCapability(allowed_source_ids=frozenset({"source:one"}), evidence=collector)

        state = capability.get_state(cast(Any, _StateCtx(object(), ())))

        assert _registry(state)["tool_evidence_ids"] == ["tool:a"]

    def test_deps_collector_takes_precedence(self) -> None:
        """``ctx.deps.evidence`` 与本能力同源实例时以其为准（运行中不读陈旧快照）。"""

        held = EvidenceCollector()
        runtime = EvidenceCollector()
        runtime.record("tool:runtime", '{"state":"ok","evidence_id":"tool:runtime"}')
        capability = ResearchEvidenceStateCapability(allowed_source_ids=frozenset(), evidence=held)

        state = capability.get_state(cast(Any, _StateCtx(type("Deps", (), {"evidence": runtime})())))

        assert _registry(state)["tool_evidence_ids"] == ["tool:runtime"]

    def test_state_reaches_real_agent_and_unchanged_step_adds_nothing(self) -> None:
        """真实 ``Agent``：工具证据出现后状态更新，值未变化的下一步零新增语句。"""

        from pydantic_ai import Agent
        from pydantic_ai.models.function import AgentInfo, FunctionModel

        payload = '{"state":"ok","evidence_id":"tool:a","value":1}'

        def probe(key: str) -> str:
            assert key == "a"
            return payload

        def respond(messages: list[Any], _info: AgentInfo) -> ModelResponse:
            calls = [
                part for message in messages for part in getattr(message, "parts", ()) if isinstance(part, ToolCallPart)
            ]
            if len(calls) < 2:
                return ModelResponse(
                    parts=[ToolCallPart(tool_name="probe", args={"key": "a"}, tool_call_id=f"c{len(calls) + 1}")]
                )
            return ModelResponse(parts=[TextPart("完成")])

        capability = ResearchEvidenceStateCapability(
            allowed_source_ids=frozenset({"source:one"}), evidence=EvidenceCollector()
        )
        agent: Agent[Any, str] = Agent(
            FunctionModel(respond), output_type=str, tools=[probe], capabilities=[capability]
        )

        result = agent.run_sync("查一下")

        states = [
            part
            for message in result.all_messages()
            for part in getattr(message, "parts", ())
            if isinstance(part, StatePart)
        ]
        # 首请求空白名单一条 + 工具证据出现后一条；第三次请求值未变化，不再新增。
        assert len(states) == 2
        assert {part.key for part in states} == {"citable_evidence_registry"}
        assert _state_value(states[0]) == {"frozen_source_ids": ["source:one"], "tool_evidence_ids": []}
        assert _state_value(states[-1]) == {
            "frozen_source_ids": ["source:one"],
            "tool_evidence_ids": ["tool:a"],
        }
