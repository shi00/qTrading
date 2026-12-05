"""研究工作台四视角 ViewModel / 投影单测（W-18）。

覆盖：
- 视角切换保留各视角现场（查询草稿 / 证据选中 / 结论备注）；
- 非法视角忽略、token 追加去重；
- 未接线 / 读取失败 / 空态三态显式区分；
- 概览 / 证据 / 结论 / 配置四视角投影字段。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from ui.viewmodels.research_observer_view_model import (
    BudgetEstimate,
    CostUsageView,
    ExecutionNodeView,
    ModelConnectionOption,
    PlanStepView,
    ResearchObserverState,
    RoleOption,
    SessionArtifactView,
    SkillOption,
)
from ui.viewmodels.research_workbench_view_model import (
    PERSPECTIVE_CONFIG,
    PERSPECTIVE_CONCLUSION,
    PERSPECTIVE_EVIDENCE,
    PERSPECTIVE_OVERVIEW,
    QUERY_COMMAND_INCOMPLETE,
    QUERY_COMMAND_MCP,
    QUERY_COMMAND_PLAN,
    QUERY_COMMAND_SKILL,
    QUERY_COMMAND_UNKNOWN,
    QUERY_INCOMPLETE_KEY,
    QUERY_MCP_EMPTY_KEY,
    QUERY_MCP_UNAVAILABLE_KEY,
    QUERY_NO_MATCH_KEY,
    QUERY_PLAN_EMPTY_KEY,
    QUERY_PLAN_PENDING_KEY,
    QUERY_SKILL_EMPTY_KEY,
    QUERY_SKILL_UNAVAILABLE_KEY,
    QUERY_UNKNOWN_KEY,
    QueryCandidate,
    ResearchWorkbenchState,
    ResearchWorkbenchViewModel,
    WorkbenchReference,
    build_all_perspective_views,
    build_perspective_view,
    build_query_candidates,
    build_query_palette,
    parse_workbench_query,
)

pytestmark = pytest.mark.unit


def _artifact() -> SessionArtifactView:
    return SessionArtifactView(
        artifact_id="a1",
        artifact_version=2,
        artifact_kind="report",
        execution_id="e1",
        round_id="r1",
        summary="银行息差承压",
        body_text=None,
        body_available=False,
        published_at="2026-11-24T10:00:00",
    )


def _execution() -> ExecutionNodeView:
    return ExecutionNodeView(
        execution_id="e1",
        parent_execution_id=None,
        display_state="done",
        goal_coverage="covered",
        model_attempt_count=2,
        tool_call_count=3,
        active_ms=1500,
        depth=0,
        has_children=False,
    )


def _rich_state() -> ResearchObserverState:
    return ResearchObserverState(
        available=True,
        session_id="s1",
        session_title="银行研究",
        last_updated_at="2026-11-24T10:00:00",
        pending_count=2,
        execution_nodes=(_execution(),),
        artifacts=(_artifact(),),
        last_answer_text="结论正文",
        last_answer_delivery_state="delivered",
        model_options=(
            ModelConnectionOption(
                connection_id="c1",
                display_name="主连接",
                model="m1",
                context_window=128000,
                position=1,
                effective=True,
                reject_key=None,
            ),
        ),
        role_options=(
            RoleOption(role_key="main", name_key="settings_ai_role_name_main", version="v1", reject_key=None),
        ),
        budget=BudgetEstimate(
            state="estimated",
            state_key="agent_research_budget_estimated",
            amount_cny=None,
            unit_key="unit_cny",
            basis_key=None,
            input_tokens=10,
            output_reserve_tokens=5,
            tokens_verified=True,
        ),
        usage_round=CostUsageView(
            state="known",
            state_key="agent_research_cost_known",
            known_cny=None,
            reserved_cny=None,
            unpriced_attempts=None,
            truncated=False,
            read_error=None,
        ),
    )


class TestPerspectiveStatePreserved:
    def test_switching_keeps_other_perspective_drafts(self) -> None:
        vm = ResearchWorkbenchViewModel()
        vm.set_overview_query("银行股")
        vm.select_evidence("e1")
        vm.set_conclusion_note("关注息差")

        vm.set_perspective(PERSPECTIVE_EVIDENCE)
        assert vm.state.perspective == PERSPECTIVE_EVIDENCE
        assert vm.state.overview_query == "银行股"
        assert vm.state.evidence_selected_id == "e1"
        assert vm.state.conclusion_note == "关注息差"

        vm.set_perspective(PERSPECTIVE_OVERVIEW)
        assert vm.state.perspective == PERSPECTIVE_OVERVIEW
        assert vm.state.overview_query == "银行股"
        assert vm.state.evidence_selected_id == "e1"

    def test_invalid_perspective_ignored(self) -> None:
        vm = ResearchWorkbenchViewModel()
        vm.set_perspective("nope")
        assert vm.state.perspective == PERSPECTIVE_OVERVIEW

    def test_insert_token_appends_once(self) -> None:
        vm = ResearchWorkbenchViewModel()
        vm.insert_query_token("/")
        vm.insert_query_token("/")
        assert vm.state.overview_query == "/"
        vm.insert_query_token("@")
        assert vm.state.overview_query == "/ @"
        vm.insert_query_token("")
        assert vm.state.overview_query == "/ @"

    def test_selection_clear(self) -> None:
        vm = ResearchWorkbenchViewModel()
        vm.select_evidence("e1")
        vm.select_evidence(None)
        assert vm.state.evidence_selected_id is None


class TestProjection:
    def test_unavailable_is_explicit_for_all_perspectives(self) -> None:
        state = ResearchObserverState(
            available=False,
            unavailable_reason_key="agent_research_source_unavailable",
            error_key="agent_research_refresh_failed",
        )

        views = build_all_perspective_views(state)

        assert {view.perspective for view in views} == {
            PERSPECTIVE_OVERVIEW,
            PERSPECTIVE_EVIDENCE,
            PERSPECTIVE_CONCLUSION,
            PERSPECTIVE_CONFIG,
        }
        assert all(view.unavailable_key == "agent_research_source_unavailable" for view in views)
        assert all(view.error_key == "agent_research_refresh_failed" for view in views)
        assert all(view.empty_key is None for view in views)

    def test_empty_state_distinguishes_from_unavailable(self) -> None:
        state = ResearchObserverState(available=True)

        overview = build_perspective_view(state, PERSPECTIVE_OVERVIEW)
        evidence = build_perspective_view(state, PERSPECTIVE_EVIDENCE)
        conclusion = build_perspective_view(state, PERSPECTIVE_CONCLUSION)

        assert overview.empty_key == "agent_workbench_empty_overview"
        assert evidence.empty_key == "agent_workbench_empty_evidence"
        assert conclusion.empty_key == "agent_workbench_empty_conclusion"
        assert overview.unavailable_key is None

    def test_overview_facts(self) -> None:
        view = build_perspective_view(_rich_state(), PERSPECTIVE_OVERVIEW)
        facts = {fact.label_key: fact for fact in view.facts}

        assert facts["agent_workbench_fact_session_title"].literal == "银行研究"
        assert facts["agent_workbench_fact_pending"].literal == "2"
        assert facts["agent_workbench_fact_messages"].literal == "0"
        assert facts["agent_workbench_fact_artifacts"].literal == "1"
        assert facts["agent_workbench_fact_executions"].literal == "1"
        assert view.empty_key is None

    def test_evidence_rows_and_selection(self) -> None:
        view = build_perspective_view(_rich_state(), PERSPECTIVE_EVIDENCE, selected_id="e1")

        assert [row.row_id for row in view.rows] == ["e1", "artifact:a1:2"]
        assert view.rows[0].selected is True
        assert view.rows[1].selected is False
        assert view.empty_key is None

    def test_conclusion_facts_and_rows(self) -> None:
        view = build_perspective_view(_rich_state(), PERSPECTIVE_CONCLUSION)
        facts = {fact.label_key: fact for fact in view.facts}

        assert facts["agent_workbench_fact_answer"].literal == "结论正文"
        assert facts["agent_workbench_fact_delivery"].literal == "delivered"
        assert len(view.rows) == 1
        assert view.empty_key is None

    def test_config_facts_use_runtime_values(self) -> None:
        state = replace(_rich_state(), model_selection="c1", role_selection="main")

        view = build_perspective_view(state, PERSPECTIVE_CONFIG)
        facts = {fact.label_key: fact for fact in view.facts}

        assert facts["agent_workbench_fact_model"].literal == "主连接"
        assert facts["agent_workbench_fact_role"].value_key == "settings_ai_role_name_main"
        assert facts["agent_workbench_fact_budget"].value_key == "agent_research_budget_estimated"
        assert facts["agent_workbench_fact_cost_round"].value_key == "agent_research_cost_known"
        assert view.empty_key is None, "有配置读数时不得再呈现空态文案"

    def test_config_empty_only_when_all_values_missing(self) -> None:
        view = build_perspective_view(ResearchObserverState(available=True), PERSPECTIVE_CONFIG)

        assert view.empty_key == "agent_workbench_empty_config"
        assert all(fact.missing for fact in view.facts)

    def test_unknown_perspective_falls_back_to_overview(self) -> None:
        view = build_perspective_view(_rich_state(), "nope")
        assert view.perspective == PERSPECTIVE_OVERVIEW

    def test_default_state_is_overview(self) -> None:
        assert ResearchWorkbenchState().perspective == PERSPECTIVE_OVERVIEW


def _query_state() -> ResearchObserverState:
    return ResearchObserverState(
        available=True,
        session_id="s1",
        session_title="银行研究",
        plan_steps=(
            PlanStepView(step_id="p1", content="校验息差数据", depends_on=("p0",)),
            PlanStepView(step_id="p2", content="生成结论", depends_on=()),
        ),
        plan_reference=("e1", 3),
        skill_scope_available=True,
        skill_options=(
            SkillOption(skill_id="fundamental", version="1.0", display_name="基本面分析"),
            SkillOption(skill_id="valuation", version="1.0", display_name="Valuation"),
        ),
        mcp_scope_available=True,
        mcp_scope_options=(("mcp:market", "行情服务"), ("mcp:news", "News Feed")),
        execution_nodes=(_execution(),),
        artifacts=(_artifact(),),
    )


class TestQueryParsing:
    def test_parse_known_commands_is_case_insensitive(self) -> None:
        assert parse_workbench_query("/plan 校验").command == QUERY_COMMAND_PLAN
        assert parse_workbench_query("/PLAN 校验").command == QUERY_COMMAND_PLAN
        assert parse_workbench_query("@skill 基本").command == QUERY_COMMAND_SKILL
        assert parse_workbench_query("@MCP 新闻").command == QUERY_COMMAND_MCP
        assert parse_workbench_query("/plan 银行 息差").term == "银行 息差"

    def test_parse_plain_text_and_middle_states(self) -> None:
        plain = parse_workbench_query("银行 息差")
        assert plain.command is None
        assert plain.term == "银行 息差"

        assert parse_workbench_query("").command is None
        assert parse_workbench_query("/").command == QUERY_COMMAND_INCOMPLETE
        assert parse_workbench_query("@").command == QUERY_COMMAND_INCOMPLETE
        unknown = parse_workbench_query("/unknown 词")
        assert unknown.command == QUERY_COMMAND_UNKNOWN
        assert unknown.unknown_token == "/unknown"


class TestQueryCandidates:
    def test_plan_candidates_carry_execution_target_and_filter(self) -> None:
        state = _query_state()

        candidates = build_query_candidates(state, parse_workbench_query("/plan 息差"))

        assert [item.candidate_id for item in candidates] == ["p1"]
        assert candidates[0].kind == QUERY_COMMAND_PLAN
        assert candidates[0].target_execution_id == "e1"
        assert candidates[0].subtitle == "p0"

    def test_skill_and_mcp_candidates_filter_case_insensitively(self) -> None:
        state = _query_state()

        skills = build_query_candidates(state, parse_workbench_query("@skill valuation"))
        assert [item.candidate_id for item in skills] == ["valuation@1.0"]

        mcp = build_query_candidates(state, parse_workbench_query("@mcp news"))
        assert [item.candidate_id for item in mcp] == ["mcp:news"]

    def test_palette_reports_unavailable_and_no_match_honestly(self) -> None:
        empty = ResearchObserverState(available=True)
        assert build_query_palette(empty, parse_workbench_query("/plan")).hint_key == QUERY_PLAN_EMPTY_KEY
        assert build_query_palette(empty, parse_workbench_query("@skill")).hint_key == QUERY_SKILL_UNAVAILABLE_KEY
        assert build_query_palette(empty, parse_workbench_query("@mcp")).hint_key == QUERY_MCP_UNAVAILABLE_KEY
        assert build_query_palette(empty, parse_workbench_query("/")).hint_key == QUERY_INCOMPLETE_KEY

        state = _query_state()
        assert build_query_palette(state, parse_workbench_query("/plan 不存在")).hint_key == QUERY_NO_MATCH_KEY
        assert build_query_palette(state, parse_workbench_query("@mcp 不存在")).hint_key == QUERY_NO_MATCH_KEY

        wired_mcp_empty = ResearchObserverState(available=True, mcp_scope_available=True)
        assert build_query_palette(wired_mcp_empty, parse_workbench_query("@mcp")).hint_key == QUERY_MCP_EMPTY_KEY
        wired_skill_empty = ResearchObserverState(available=True, skill_scope_available=True)
        assert build_query_palette(wired_skill_empty, parse_workbench_query("@skill")).hint_key == QUERY_SKILL_EMPTY_KEY
        assert build_query_palette(state, parse_workbench_query("/unknown")).hint_key == QUERY_UNKNOWN_KEY

        pending = ResearchObserverState(available=True, plan_pending=True)
        assert build_query_palette(pending, parse_workbench_query("/plan")).hint_key == QUERY_PLAN_PENDING_KEY
        failed = ResearchObserverState(available=True, plan_error_key="agent_research_plan_failed")
        assert build_query_palette(failed, parse_workbench_query("/plan")).hint_key == "agent_research_plan_failed"


class TestQuerySelection:
    def test_select_plan_navigates_to_evidence_and_selects_execution(self) -> None:
        vm = ResearchWorkbenchViewModel()
        candidate = QueryCandidate(
            kind=QUERY_COMMAND_PLAN,
            candidate_id="p1",
            label="校验息差数据",
            subtitle="p0",
            target_execution_id="e1",
        )

        vm.select_query_candidate(candidate)

        assert vm.state.overview_query == "/plan 校验息差数据"
        assert vm.state.perspective == PERSPECTIVE_EVIDENCE
        assert vm.state.evidence_selected_id == "e1"
        assert vm.state.query_reference == WorkbenchReference(
            kind=QUERY_COMMAND_PLAN,
            key="p1",
            label="校验息差数据",
            detail="p0",
        )

    def test_select_skill_and_mcp_switch_to_config_and_keep_reference(self) -> None:
        vm = ResearchWorkbenchViewModel()

        vm.select_query_candidate(
            QueryCandidate(kind=QUERY_COMMAND_SKILL, candidate_id="fundamental@1.0", label="基本面分析", subtitle="1.0")
        )
        assert vm.state.perspective == PERSPECTIVE_CONFIG
        assert vm.state.overview_query == "@skill 基本面分析"
        assert vm.state.query_reference is not None
        assert vm.state.query_reference.kind == QUERY_COMMAND_SKILL

        vm.select_query_candidate(QueryCandidate(kind=QUERY_COMMAND_MCP, candidate_id="mcp:news", label="News Feed"))
        assert vm.state.overview_query == "@mcp News Feed"
        assert vm.state.query_reference is not None
        assert vm.state.query_reference.key == "mcp:news"

    def test_manual_query_edit_clears_applied_reference(self) -> None:
        vm = ResearchWorkbenchViewModel()
        vm.select_query_candidate(QueryCandidate(kind=QUERY_COMMAND_MCP, candidate_id="mcp:news", label="News Feed"))

        vm.set_overview_query("@mcp News")

        assert vm.state.query_reference is None
        assert vm.state.overview_query == "@mcp News"

    def test_invalid_candidate_is_ignored(self) -> None:
        vm = ResearchWorkbenchViewModel()
        before = vm.state

        vm.select_query_candidate(QueryCandidate(kind="unknown", candidate_id="x", label="x"))
        vm.select_query_candidate(QueryCandidate(kind=QUERY_COMMAND_PLAN, candidate_id="", label="x"))
        vm.set_overview_query("")

        assert vm.state == before

    def test_plan_without_execution_reference_stays_on_current_view(self) -> None:
        vm = ResearchWorkbenchViewModel()

        vm.select_query_candidate(QueryCandidate(kind=QUERY_COMMAND_PLAN, candidate_id="p1", label="校验息差数据"))

        assert vm.state.perspective == PERSPECTIVE_OVERVIEW
        assert vm.state.query_reference is not None
        assert vm.state.evidence_selected_id is None

    def test_clear_query_reference_keeps_text(self) -> None:
        vm = ResearchWorkbenchViewModel()
        vm.select_query_candidate(QueryCandidate(kind=QUERY_COMMAND_MCP, candidate_id="mcp:news", label="News Feed"))

        vm.clear_query_reference()
        vm.clear_query_reference()

        assert vm.state.query_reference is None
        assert vm.state.overview_query == "@mcp News Feed"


class TestQueryFilterProjection:
    def test_plain_term_filters_facts_and_rows(self) -> None:
        state = _query_state()

        overview = build_perspective_view(state, PERSPECTIVE_OVERVIEW, query=parse_workbench_query("银行研究"))
        assert all(fact.literal == "银行研究" for fact in overview.facts)

        evidence = build_perspective_view(state, PERSPECTIVE_EVIDENCE, query=parse_workbench_query("银行"))
        assert [row.row_id for row in evidence.rows] == ["artifact:a1:2"]

    def test_no_match_is_explicit_not_empty_state(self) -> None:
        state = _query_state()

        view = build_perspective_view(state, PERSPECTIVE_EVIDENCE, query=parse_workbench_query("不存在"))

        assert view.rows == ()
        assert view.empty_key == QUERY_NO_MATCH_KEY

    def test_command_term_filters_candidates_but_not_data_rows(self) -> None:
        state = _query_state()

        evidence = build_perspective_view(
            state, PERSPECTIVE_EVIDENCE, query=parse_workbench_query("/plan 校验息差数据")
        )

        assert len(evidence.rows) == 2, "指令 term 只过滤候选，不得过滤导航目标数据"

    def test_reference_fact_visible_in_overview_and_config(self) -> None:
        state = _query_state()
        reference = WorkbenchReference(
            kind=QUERY_COMMAND_SKILL, key="fundamental@1.0", label="基本面分析", detail="1.0"
        )

        overview = build_perspective_view(
            state,
            PERSPECTIVE_OVERVIEW,
            query=parse_workbench_query("@skill 基本面分析"),
            reference=reference,
        )
        config = build_perspective_view(state, PERSPECTIVE_CONFIG, reference=reference)

        assert overview.facts[0].label_key == "agent_workbench_fact_skill_ref"
        assert overview.facts[0].literal == "基本面分析 (1.0)"
        assert config.facts[0].label_key == "agent_workbench_fact_skill_ref"

        plan_config = build_perspective_view(
            state,
            PERSPECTIVE_CONFIG,
            reference=WorkbenchReference(kind=QUERY_COMMAND_PLAN, key="p1", label="校验息差数据"),
        )
        assert plan_config.facts[0].label_key != "agent_workbench_fact_skill_ref"

    def test_all_perspective_views_accept_query_and_reference(self) -> None:
        state = _query_state()

        views = build_all_perspective_views(
            state,
            query=parse_workbench_query("银行"),
            reference=WorkbenchReference(kind=QUERY_COMMAND_MCP, key="mcp:news", label="News Feed"),
        )

        assert len(views) == 4
        config = next(view for view in views if view.perspective == PERSPECTIVE_CONFIG)
        assert config.facts[0].label_key == "agent_workbench_fact_mcp_ref"
