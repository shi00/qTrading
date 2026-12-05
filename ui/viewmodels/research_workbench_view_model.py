"""研究工作台四视角 ViewModel 与只读投影（W-18）。

设计边界：

- **纯视图状态归 VM**：当前视角、各视角的输入草稿（概览查询、证据选中、结论备注）
  与视角选择一起保存在不可变 state 中——视角切换只换渲染分支，草稿/选中不丢
  （「视角切换保留现场」）。
- **数据只读投影**：四视角事实来自既有 ``ResearchObserverState`` 快照，本模块只做
  纯函数投影，不派发研究、不写配置、不触发 IO。
- **空态与失败态显式**：数据未接线（``available=False``）、读取失败（``error_key``）
  与「有数据源但当前视角为空」分别用不同 key 表达，不用空表冒充「没问题」（R21）。

MVVM 契约：不 import flet、不感知 locale（只产出 i18n key）。
"""

from __future__ import annotations

from dataclasses import dataclass

from ui.viewmodels.observable_mixin import ObservableViewModelMixin
from ui.viewmodels.research_observer_view_model import ResearchObserverState

# --- 四视角 ---
PERSPECTIVE_OVERVIEW = "overview"
PERSPECTIVE_EVIDENCE = "evidence"
PERSPECTIVE_CONCLUSION = "conclusion"
PERSPECTIVE_CONFIG = "config"
PERSPECTIVE_ORDER: tuple[str, ...] = (
    PERSPECTIVE_OVERVIEW,
    PERSPECTIVE_EVIDENCE,
    PERSPECTIVE_CONCLUSION,
    PERSPECTIVE_CONFIG,
)
PERSPECTIVE_TITLE_KEYS: dict[str, str] = {
    PERSPECTIVE_OVERVIEW: "agent_workbench_tab_overview",
    PERSPECTIVE_EVIDENCE: "agent_workbench_tab_evidence",
    PERSPECTIVE_CONCLUSION: "agent_workbench_tab_conclusion",
    PERSPECTIVE_CONFIG: "agent_workbench_tab_config",
}
PERSPECTIVE_EMPTY_KEYS: dict[str, str] = {
    PERSPECTIVE_OVERVIEW: "agent_workbench_empty_overview",
    PERSPECTIVE_EVIDENCE: "agent_workbench_empty_evidence",
    PERSPECTIVE_CONCLUSION: "agent_workbench_empty_conclusion",
    PERSPECTIVE_CONFIG: "agent_workbench_empty_config",
}

VALUE_MISSING_KEY = "agent_workbench_value_missing"
#: 研究配置统一入口的位置提示（工作台配置视角只指路，不复制第二份配置值）。
CONFIG_ENTRY_HINT_KEY = "agent_workbench_config_entry_hint"

# --- 概览查询指令（`/plan` / `@skill` / `@mcp`） ---
QUERY_COMMAND_PLAN = "plan"
QUERY_COMMAND_SKILL = "skill"
QUERY_COMMAND_MCP = "mcp"
#: 仅有前缀、尚未输入指令名（菜单插入 `/` 或 `@` 后的中间态）。
QUERY_COMMAND_INCOMPLETE = "incomplete"
#: 前缀后是不可识别的指令名（如实提示可用指令，不静默当普通文本）。
QUERY_COMMAND_UNKNOWN = "unknown"

_QUERY_COMMAND_PREFIXES: dict[str, str] = {
    "/plan": QUERY_COMMAND_PLAN,
    "@skill": QUERY_COMMAND_SKILL,
    "@mcp": QUERY_COMMAND_MCP,
}
_QUERY_COMMAND_TOKENS: dict[str, str] = {
    QUERY_COMMAND_PLAN: "/plan",
    QUERY_COMMAND_SKILL: "@skill",
    QUERY_COMMAND_MCP: "@mcp",
}

QUERY_INCOMPLETE_KEY = "agent_workbench_query_command_incomplete"
QUERY_UNKNOWN_KEY = "agent_workbench_query_unknown_command"
QUERY_PLAN_EMPTY_KEY = "agent_workbench_query_plan_empty"
QUERY_PLAN_PENDING_KEY = "agent_workbench_query_plan_pending"
QUERY_SKILL_UNAVAILABLE_KEY = "agent_workbench_query_skill_unavailable"
QUERY_SKILL_EMPTY_KEY = "agent_workbench_query_skill_empty"
QUERY_MCP_UNAVAILABLE_KEY = "agent_workbench_query_mcp_unavailable"
QUERY_MCP_EMPTY_KEY = "agent_workbench_query_mcp_empty"
QUERY_NO_MATCH_KEY = "agent_workbench_query_no_match"
QUERY_CANDIDATES_TITLE_KEY = "agent_workbench_query_candidates_title"
QUERY_REFERENCE_SKILL_KEY = "agent_workbench_fact_skill_ref"
QUERY_REFERENCE_MCP_KEY = "agent_workbench_fact_mcp_ref"


@dataclass(frozen=True)
class WorkbenchQuery:
    """概览查询的解析结果。

    ``command`` 为 ``None`` 表示普通文本过滤；否则是 ``/plan``、``@skill``、
    ``@mcp`` 之一，或 ``incomplete`` / ``unknown`` 两个显式中间/错误态。
    ``term`` 是去掉指令前缀后的过滤词（普通文本时即原文）。
    """

    command: str | None = None
    term: str = ""
    raw: str = ""
    unknown_token: str | None = None


@dataclass(frozen=True)
class QueryCandidate:
    """查询候选项（来自真实数据：计划步骤 / 角色 Skill / MCP 目录）。

    ``target_execution_id`` 仅计划候选项携带：选中后导航到该执行的证据视角。
    """

    kind: str
    candidate_id: str
    label: str
    subtitle: str | None = None
    target_execution_id: str | None = None


@dataclass(frozen=True)
class QueryPalette:
    """候选项面板投影：候选列表 + 显式提示（无匹配/未接线/空目录）。"""

    candidates: tuple[QueryCandidate, ...] = ()
    hint_key: str | None = None


@dataclass(frozen=True)
class WorkbenchReference:
    """已应用的查询引用（Skill / MCP / 计划步骤），随 state 持久以支撑视角切换。"""

    kind: str
    key: str
    label: str
    detail: str | None = None


def parse_workbench_query(text: str) -> WorkbenchQuery:
    """解析概览查询：指令前缀大小写不敏感，中文过滤词原样保留。

    语法（首个空白分隔 token 为指令）：
    - ``/plan [term]`` → 计划步骤补全；
    - ``@skill [term]`` → 角色 Skill 补全；
    - ``@mcp [term]`` → MCP 服务补全；
    - 仅有 ``/`` 或 ``@`` → ``incomplete``（提示继续输入）；
    - 其他 ``/``/``@`` 开头 token → ``unknown``（提示可用指令）；
    - 其余 → 普通文本过滤。
    """

    raw = text or ""
    stripped = raw.strip()
    if not stripped:
        return WorkbenchQuery(raw=raw)

    first, _, rest = stripped.partition(" ")
    token = first.casefold()
    term = rest.strip()
    if token in _QUERY_COMMAND_PREFIXES:
        return WorkbenchQuery(command=_QUERY_COMMAND_PREFIXES[token], term=term, raw=raw)
    if stripped in {"/", "@"}:
        return WorkbenchQuery(command=QUERY_COMMAND_INCOMPLETE, raw=raw)
    if stripped[0] in {"/", "@"}:
        return WorkbenchQuery(
            command=QUERY_COMMAND_UNKNOWN,
            term=term,
            raw=raw,
            unknown_token=first,
        )
    return WorkbenchQuery(term=stripped, raw=raw)


def _matches(term: str, *values: str | None) -> bool:
    """大小写不敏感的子串匹配（ASCII 折叠；中文保持原样）。"""

    needle = term.strip().casefold()
    if not needle:
        return True
    return any(needle in value.casefold() for value in values if value)


def _literal(value: str | None) -> str | None:
    """非空文本才作为字面值；空串/None 视为未提供（R21，不填占位业务值）。"""
    return value if isinstance(value, str) and value.strip() else None


@dataclass(frozen=True)
class WorkbenchFact:
    """单条事实：``value_key``（i18n 值）或 ``literal``（原样值）二选一。"""

    label_key: str
    value_key: str | None = None
    literal: str | None = None

    @property
    def missing(self) -> bool:
        return self.value_key is None and self.literal is None


@dataclass(frozen=True)
class WorkbenchRow:
    """可点选的证据行（子任务节点 / 成果）。"""

    row_id: str
    title: str
    subtitle: str | None = None
    selected: bool = False


@dataclass(frozen=True)
class WorkbenchPerspectiveView:
    """单个视角的只读投影。

    ``unavailable_key`` / ``error_key`` / ``empty_key`` 三态互斥且显式：
    未接线、读取失败、确实为空，界面据此分别呈现，不混成一个空表。
    """

    perspective: str
    facts: tuple[WorkbenchFact, ...] = ()
    rows: tuple[WorkbenchRow, ...] = ()
    empty_key: str | None = None
    unavailable_key: str | None = None
    error_key: str | None = None


@dataclass(frozen=True)
class ResearchWorkbenchState:
    """工作台不可变 state snapshot（视角 + 各视角草稿 + 已应用的查询引用）。"""

    perspective: str = PERSPECTIVE_OVERVIEW
    overview_query: str = ""
    evidence_selected_id: str | None = None
    conclusion_note: str = ""
    query_reference: WorkbenchReference | None = None


class ResearchWorkbenchViewModel(ObservableViewModelMixin[ResearchWorkbenchState]):
    """四视角工作台的纯视图状态 VM（无 IO、无服务依赖）。"""

    def __init__(self) -> None:
        self._state = ResearchWorkbenchState()
        self._init_mixin_fields()

    # --- 视角切换：只改当前视角，其它视角草稿原样保留 ---
    def set_perspective(self, perspective: str) -> None:
        if perspective not in PERSPECTIVE_ORDER or perspective == self._state.perspective:
            return
        self._set_state(perspective=perspective)

    # --- 概览：查询草稿（`＋指令与引用` 菜单以 token 追加，不重复实现选择器） ---
    def set_overview_query(self, value: str) -> None:
        """更新查询草稿；手动改写即撤销已应用引用（避免过滤词与引用不一致）。"""

        if value == self._state.overview_query and self._state.query_reference is None:
            return
        self._set_state(overview_query=value, query_reference=None)

    def insert_query_token(self, token: str) -> None:
        """把菜单 token 追加到查询草稿（已存在时不重复追加）。"""
        if not token:
            return
        current = self._state.overview_query
        if current.endswith(token):
            return
        separator = "" if not current or current.endswith(" ") else " "
        self._set_state(overview_query=f"{current}{separator}{token}", query_reference=None)

    def select_query_candidate(self, candidate: QueryCandidate) -> None:
        """应用一个候选项：写入规范 token，并按类型过滤或导航。

        - 计划：切到「证据」视角并选中计划所属执行（真实导航）；
        - Skill / MCP：切到「配置」视角，把引用作为显式事实投影（作用于过滤）。
        """

        if not candidate.candidate_id:
            return
        token = _QUERY_COMMAND_TOKENS.get(candidate.kind)
        if token is None:
            return
        reference = WorkbenchReference(
            kind=candidate.kind,
            key=candidate.candidate_id,
            label=candidate.label,
            detail=candidate.subtitle,
        )
        query = f"{token} {candidate.label}".strip()
        if candidate.kind == QUERY_COMMAND_PLAN:
            if candidate.target_execution_id:
                self._set_state(
                    overview_query=query,
                    query_reference=reference,
                    perspective=PERSPECTIVE_EVIDENCE,
                    evidence_selected_id=candidate.target_execution_id,
                )
            else:
                # 计划步骤存在但无执行引用：仅应用过滤，不伪造导航目标。
                self._set_state(overview_query=query, query_reference=reference)
            return
        self._set_state(
            overview_query=query,
            query_reference=reference,
            perspective=PERSPECTIVE_CONFIG,
        )

    def clear_query_reference(self) -> None:
        """撤销已应用引用（保留查询文本，仅移除过滤作用域）。"""

        if self._state.query_reference is None:
            return
        self._set_state(query_reference=None)

    # --- 证据：选中的取证对象（切走后仍保留） ---
    def select_evidence(self, row_id: str | None) -> None:
        selected = row_id if row_id else None
        if selected == self._state.evidence_selected_id:
            return
        self._set_state(evidence_selected_id=selected)

    # --- 结论：备注草稿（切走后仍保留） ---
    def set_conclusion_note(self, value: str) -> None:
        self._set_state(conclusion_note=value)


# ---------------------------------------------------------------------------
# 候选与查询投影
# ---------------------------------------------------------------------------


def build_query_candidates(source: ResearchObserverState, query: WorkbenchQuery) -> tuple[QueryCandidate, ...]:
    """按指令返回真实候选项（计划步骤 / 角色 Skill / MCP 目录），并用 term 过滤。"""

    if query.command == QUERY_COMMAND_PLAN:
        execution_id = source.plan_reference[0] if source.plan_reference is not None else None
        return tuple(
            QueryCandidate(
                kind=QUERY_COMMAND_PLAN,
                candidate_id=step.step_id,
                label=step.content,
                subtitle=", ".join(step.depends_on) if step.depends_on else None,
                target_execution_id=execution_id,
            )
            for step in source.plan_steps
            if _matches(query.term, step.content, *step.depends_on)
        )
    if query.command == QUERY_COMMAND_SKILL:
        return tuple(
            QueryCandidate(
                kind=QUERY_COMMAND_SKILL,
                candidate_id=f"{option.skill_id}@{option.version}",
                label=option.display_name,
                subtitle=option.version,
            )
            for option in source.skill_options
            if _matches(query.term, option.display_name, option.skill_id, option.version)
        )
    if query.command == QUERY_COMMAND_MCP:
        return tuple(
            QueryCandidate(
                kind=QUERY_COMMAND_MCP,
                candidate_id=identity_key,
                label=label,
            )
            for identity_key, label in source.mcp_scope_options
            if _matches(query.term, label, identity_key)
        )
    return ()


def build_query_palette(source: ResearchObserverState, query: WorkbenchQuery) -> QueryPalette:
    """候选项面板投影；无匹配/未接线/空目录均有显式提示（不渲染空面板冒充可用）。"""

    if query.command is None:
        return QueryPalette()
    if query.command == QUERY_COMMAND_INCOMPLETE:
        return QueryPalette(hint_key=QUERY_INCOMPLETE_KEY)
    if query.command == QUERY_COMMAND_UNKNOWN:
        return QueryPalette(hint_key=QUERY_UNKNOWN_KEY)

    candidates = build_query_candidates(source, query)
    if candidates:
        return QueryPalette(candidates=candidates)

    if query.command == QUERY_COMMAND_PLAN:
        if source.plan_pending:
            return QueryPalette(hint_key=QUERY_PLAN_PENDING_KEY)
        if source.plan_error_key:
            return QueryPalette(hint_key=source.plan_error_key)
        if not source.plan_steps:
            return QueryPalette(hint_key=QUERY_PLAN_EMPTY_KEY)
        return QueryPalette(hint_key=QUERY_NO_MATCH_KEY)
    if query.command == QUERY_COMMAND_SKILL:
        if not source.skill_scope_available:
            return QueryPalette(hint_key=QUERY_SKILL_UNAVAILABLE_KEY)
        if not source.skill_options:
            return QueryPalette(hint_key=QUERY_SKILL_EMPTY_KEY)
        return QueryPalette(hint_key=QUERY_NO_MATCH_KEY)
    if not source.mcp_scope_available:
        return QueryPalette(hint_key=QUERY_MCP_UNAVAILABLE_KEY)
    if not source.mcp_scope_options:
        return QueryPalette(hint_key=QUERY_MCP_EMPTY_KEY)
    return QueryPalette(hint_key=QUERY_NO_MATCH_KEY)


def _reference_fact(reference: WorkbenchReference | None) -> WorkbenchFact | None:
    """已应用引用的事实投影（Skill / MCP 才出现在事实区；计划走导航）。"""

    if reference is None:
        return None
    if reference.kind == QUERY_COMMAND_SKILL:
        detail = f" ({reference.detail})" if reference.detail else ""
        return WorkbenchFact(QUERY_REFERENCE_SKILL_KEY, literal=f"{reference.label}{detail}")
    if reference.kind == QUERY_COMMAND_MCP:
        return WorkbenchFact(QUERY_REFERENCE_MCP_KEY, literal=reference.label)
    return None


def _filter_term(query: WorkbenchQuery) -> str:
    """指令的 term 只用于过滤候选；数据过滤仅由普通文本查询承担。

    选中 `/plan <步骤>` 后 query 文本为规范 token，若继续把步骤内容当数据过滤词，
    会把刚导航到的证据行全部过滤掉（伪过滤）。
    """

    return query.term if query.command is None else ""


def _filter_facts(facts: tuple[WorkbenchFact, ...], term: str) -> tuple[WorkbenchFact, ...]:
    """普通文本仅按字面值过滤事实（标签为 i18n key，VM 不感知 locale）。"""

    if not term.strip():
        return facts
    return tuple(fact for fact in facts if _matches(term, fact.literal))


def _filter_rows(rows: tuple[WorkbenchRow, ...], term: str) -> tuple[WorkbenchRow, ...]:
    """普通文本按行标题/副标题过滤（字面文本，大小写不敏感）。"""

    if not term.strip():
        return rows
    return tuple(row for row in rows if _matches(term, row.title, row.subtitle))


# ---------------------------------------------------------------------------
# 只读投影
# ---------------------------------------------------------------------------


def _unavailable_view(perspective: str, source: ResearchObserverState) -> WorkbenchPerspectiveView:
    return WorkbenchPerspectiveView(
        perspective=perspective,
        unavailable_key=source.unavailable_reason_key or "agent_workbench_unavailable",
        error_key=source.error_key,
    )


def _overview_view(
    source: ResearchObserverState,
    query: WorkbenchQuery,
    reference: WorkbenchReference | None,
) -> WorkbenchPerspectiveView:
    core_facts = (
        WorkbenchFact("agent_workbench_fact_session_title", literal=_literal(source.session_title)),
        WorkbenchFact("agent_workbench_fact_session_id", literal=_literal(source.session_id)),
        WorkbenchFact("agent_workbench_fact_updated", literal=_literal(source.last_updated_at)),
        WorkbenchFact("agent_workbench_fact_pending", literal=str(source.pending_count)),
        WorkbenchFact("agent_workbench_fact_messages", literal=str(len(source.messages))),
        WorkbenchFact("agent_workbench_fact_artifacts", literal=str(len(source.artifacts))),
        WorkbenchFact("agent_workbench_fact_executions", literal=str(len(source.execution_nodes))),
    )
    reference_fact = _reference_fact(reference)
    facts = (reference_fact, *core_facts) if reference_fact is not None else core_facts
    has_session_fact = any(fact.literal is not None for fact in core_facts[:3])
    has_content = has_session_fact or bool(source.messages) or bool(source.artifacts) or bool(source.execution_nodes)
    filtered = _filter_facts(facts, _filter_term(query))
    if _filter_term(query).strip() and not filtered:
        empty_key = QUERY_NO_MATCH_KEY
    elif has_content:
        empty_key = None
    else:
        empty_key = PERSPECTIVE_EMPTY_KEYS[PERSPECTIVE_OVERVIEW]
    return WorkbenchPerspectiveView(
        perspective=PERSPECTIVE_OVERVIEW,
        facts=filtered,
        empty_key=empty_key,
        error_key=source.error_key,
    )


def _evidence_view(
    source: ResearchObserverState,
    selected_id: str | None,
    query: WorkbenchQuery,
) -> WorkbenchPerspectiveView:
    rows: list[WorkbenchRow] = []
    for node in source.execution_nodes:
        rows.append(
            WorkbenchRow(
                row_id=node.execution_id,
                title=node.execution_id,
                subtitle=(
                    f"state={node.display_state} goal={node.goal_coverage} "
                    f"model={node.model_attempt_count} tool={node.tool_call_count} active_ms={node.active_ms}"
                ),
                selected=node.execution_id == selected_id,
            )
        )
    for artifact in source.artifacts:
        row_id = f"artifact:{artifact.artifact_id}:{artifact.artifact_version}"
        summary = _literal(artifact.summary)
        rows.append(
            WorkbenchRow(
                row_id=row_id,
                title=f"{artifact.artifact_kind} v{artifact.artifact_version}",
                subtitle=summary or artifact.execution_id,
                selected=row_id == selected_id,
            )
        )
    filtered = _filter_rows(tuple(rows), _filter_term(query))
    if _filter_term(query).strip() and rows and not filtered:
        empty_key = QUERY_NO_MATCH_KEY
    elif filtered:
        empty_key = None
    else:
        empty_key = PERSPECTIVE_EMPTY_KEYS[PERSPECTIVE_EVIDENCE]
    return WorkbenchPerspectiveView(
        perspective=PERSPECTIVE_EVIDENCE,
        rows=filtered,
        empty_key=empty_key,
        error_key=source.error_key,
    )


def _conclusion_view(
    source: ResearchObserverState,
    query: WorkbenchQuery,
) -> WorkbenchPerspectiveView:
    facts = (
        WorkbenchFact("agent_workbench_fact_answer", literal=_literal(source.last_answer_text)),
        WorkbenchFact("agent_workbench_fact_delivery", literal=_literal(source.last_answer_delivery_state)),
    )
    rows = tuple(
        WorkbenchRow(
            row_id=f"conclusion:{artifact.artifact_id}:{artifact.artifact_version}",
            title=artifact.summary or artifact.artifact_kind,
            subtitle=artifact.published_at,
        )
        for artifact in source.artifacts
        if _literal(artifact.summary) is not None
    )
    filtered_facts = _filter_facts(facts, _filter_term(query))
    filtered_rows = _filter_rows(rows, _filter_term(query))
    has_content = (bool(filtered_facts) and filtered_facts[0].literal is not None) or bool(filtered_rows)
    if _filter_term(query).strip() and not has_content:
        empty_key = QUERY_NO_MATCH_KEY
    elif has_content:
        empty_key = None
    else:
        empty_key = PERSPECTIVE_EMPTY_KEYS[PERSPECTIVE_CONCLUSION]
    return WorkbenchPerspectiveView(
        perspective=PERSPECTIVE_CONCLUSION,
        facts=filtered_facts,
        rows=filtered_rows,
        empty_key=empty_key,
        error_key=source.error_key,
    )


def _config_view(
    source: ResearchObserverState,
    reference: WorkbenchReference | None,
) -> WorkbenchPerspectiveView:
    model_choice = source.model_selection_frozen or source.model_selection
    model_option = source.model_option(model_choice) if model_choice else None
    role_choice = source.role_selection_frozen or source.role_selection
    role_option = source.role_option(role_choice) if role_choice else None

    budget_fact = (
        WorkbenchFact("agent_workbench_fact_budget", value_key=source.budget.state_key)
        if source.budget is not None
        else WorkbenchFact("agent_workbench_fact_budget")
    )
    round_fact = (
        WorkbenchFact("agent_workbench_fact_cost_round", value_key=source.usage_round.state_key)
        if source.usage_round is not None
        else WorkbenchFact("agent_workbench_fact_cost_round")
    )
    cumulative_fact = (
        WorkbenchFact("agent_workbench_fact_cost_cumulative", value_key=source.usage_cumulative.state_key)
        if source.usage_cumulative is not None
        else WorkbenchFact("agent_workbench_fact_cost_cumulative")
    )
    facts: tuple[WorkbenchFact, ...] = (
        WorkbenchFact(
            "agent_workbench_fact_model",
            literal=model_option.display_name if model_option is not None else _literal(model_choice),
        ),
        WorkbenchFact(
            "agent_workbench_fact_role",
            value_key=role_option.name_key if role_option is not None else None,
            literal=None if role_option is not None else _literal(role_choice),
        ),
        budget_fact,
        round_fact,
        cumulative_fact,
    )
    reference_fact = _reference_fact(reference)
    if reference_fact is not None:
        facts = (reference_fact, *facts)
    has_content = any(fact.missing is False for fact in facts)
    return WorkbenchPerspectiveView(
        perspective=PERSPECTIVE_CONFIG,
        facts=facts,
        empty_key=None if has_content else PERSPECTIVE_EMPTY_KEYS[PERSPECTIVE_CONFIG],
        error_key=source.error_key,
    )


def build_perspective_view(
    source: ResearchObserverState,
    perspective: str,
    *,
    selected_id: str | None = None,
    query: WorkbenchQuery | None = None,
    reference: WorkbenchReference | None = None,
) -> WorkbenchPerspectiveView:
    """按视角生成只读投影；未接线时四视角统一显式呈现「未接线原因 + 错误」。

    ``query`` 为概览查询（普通文本过滤或指令 term）；``reference`` 为已应用引用，
    在概览/配置视角以显式事实投影（Skill/MCP），计划引用则由 ViewModel 导航到证据。
    """
    resolved_query = query if query is not None else WorkbenchQuery()
    if perspective not in PERSPECTIVE_ORDER:
        perspective = PERSPECTIVE_OVERVIEW
    if not source.available:
        return _unavailable_view(perspective, source)
    if perspective == PERSPECTIVE_EVIDENCE:
        return _evidence_view(source, selected_id, resolved_query)
    if perspective == PERSPECTIVE_CONCLUSION:
        return _conclusion_view(source, resolved_query)
    if perspective == PERSPECTIVE_CONFIG:
        return _config_view(source, reference)
    return _overview_view(source, resolved_query, reference)


def build_all_perspective_views(
    source: ResearchObserverState,
    *,
    selected_id: str | None = None,
    query: WorkbenchQuery | None = None,
    reference: WorkbenchReference | None = None,
) -> tuple[WorkbenchPerspectiveView, ...]:
    """四视角一次性投影（供 View 以固定顺序渲染，不重复计算）。"""
    return tuple(
        build_perspective_view(
            source,
            perspective,
            selected_id=selected_id,
            query=query,
            reference=reference,
        )
        for perspective in PERSPECTIVE_ORDER
    )
