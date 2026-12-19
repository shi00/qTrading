"""C-1 研究成果引用核验：来源闭包、归一化原文、状态聚合与单位告警。"""

from __future__ import annotations

from typing import Any

import pytest

from services.agent_service.leaf_output import LeafEvidenceCitation, LeafResearchReport
from services.agent_service.research_verification import (
    EvidenceCollector,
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
