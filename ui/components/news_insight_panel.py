"""新闻风险解读面板（声明式 V1）。

设计依据：``reviews/新闻风险解读方案.md`` §12（UI 状态机 + 默认交互）。

MVVM（CLAUDE.md §3.2 / docs/patterns/mvvm.md）：
- View = 声明式组件，只读不可变 ``NewsInsightState``（不可变快照，由父组件持有
  NewsInsightViewModel 并经 props 推送）+ command 回调；本组件不创建业务 VM，
  不持业务状态（事件展开仅用 ``use_state`` 临时 UI 态）。
- 只产出可读 label，禁止决策文案（"安全 / 可以买入 / 应卖出"）；无事件用
  ``None`` 表示未知（R21）；颜色不作为风险等级唯一表达。
- 状态提示 ``message``（``Message(key, params)``）渲染期 ``I18n.get(msg.key, **msg.params)``
  按当前 locale 翻译；``risk_level`` → 文本由本组件映射（非 i18n key）。
"""

from __future__ import annotations

from collections.abc import Callable

import flet as ft

from ui.i18n import I18n, get_observable_state
from ui.components.sentiment_bar import build_latest_sentiment_line
from ui.testing.anchor import anchored
from ui.testing.e2e_ids import EIDS
from ui.theme import AppColors, AppStyles
from ui.viewmodels.sentiment_index_types import SentimentIndexState
from ui.viewmodels.news_insight_types import (
    EvidenceItem,
    NewsInsightState,
    PHASE_ANALYZING,
    PHASE_DEGRADED,
    PHASE_EVIDENCE_READY,
    PHASE_ERROR,
    PHASE_LOADING_EVIDENCE,
    PHASE_READY,
    RiskEvent,
)

# --- 纯映射函数（可独立单测；不依赖具体控件） ---


def risk_level_label_key(level: str | None) -> str:
    """风险等级 → i18n key（None=未知，R21：不填充低风险）。"""
    if level in ("low", "medium", "high", "critical"):
        return f"news_insight_level_{level}"
    return "news_insight_level_unknown"


def severity_color(severity: str) -> str:
    """风险等级/事件严重度 → 颜色 token（颜色仅辅助，非唯一表达）。"""
    return {
        "critical": AppColors.ERROR,
        "high": AppColors.UP_RED,
        "medium": AppColors.WARNING,
    }.get(severity, AppColors.TEXT_SECONDARY)


def coverage_source_label_key(source: str) -> str:
    """来源类型 → i18n key（announcement / news / telegraph）。"""
    return f"news_insight_src_{source}"


def source_status_label_key(status: str) -> str:
    """来源状态 → i18n key（ok / db_error / fail）。"""
    if status == "ok":
        return "news_insight_coverage_ok"
    if status == "db_error":
        return "news_insight_coverage_db_error"
    return "news_insight_coverage_fail"


def dropped_reason_label_key(reason: str) -> str:
    """剔除原因代码 → i18n key；未知代码回退通用文案，不展示未受控原文。"""
    if reason == "no_valid_evidence_quote":
        return "news_insight_drop_reason_no_valid_evidence_quote"
    return "news_insight_drop_reason_unknown"


def events_dropped_warning_text(state: NewsInsightState) -> str:
    """剔除质量提示文案；未记录（None）/ 无剔除（0）返回空串。

    R21：None=未记录不渲染成「无剔除」；只有服务端明确记录 count>0 才提示。
    """
    count = state.events_dropped_count
    if not count or count <= 0:
        return ""
    labels: list[str] = []
    for reason in state.events_dropped_reasons:
        label = I18n.get(dropped_reason_label_key(reason))
        if label not in labels:
            labels.append(label)
    reasons_text = " · ".join(labels) if labels else I18n.get("news_insight_drop_reason_unknown")
    return I18n.get("news_insight_events_dropped_warning", count=count, reasons=reasons_text)


# --- 声明式组件 ---


def _build_coverage(coverage) -> ft.Control:
    """来源覆盖区块（§12 必须显示）。"""
    if not coverage:
        return ft.Container()
    rows = []
    for c in coverage:
        status_txt = I18n.get(source_status_label_key(c.status))
        meta = ""
        if c.fetched or c.adopted:
            meta = f" · {I18n.get('news_insight_coverage_fetched', count=c.fetched)}"
        rows.append(
            ft.Text(
                f"{I18n.get(coverage_source_label_key(c.source))}: {status_txt}{meta}",
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_SECONDARY,
            )
        )
    return ft.Column(rows, spacing=2)


def _build_evidence_list(evidence: tuple[EvidenceItem, ...]) -> ft.Control:
    """原始来源列表（§12 必显示：来源名/时间/正文摘录）。"""
    if not evidence:
        return ft.Container()
    items = []
    for item in evidence:
        title = item.title or item.quoteable_text
        source_part = item.source or item.source_kind or ""
        time_part = item.publish_time or ""
        head = " · ".join(p for p in (source_part, time_part) if p)
        quote = item.quoteable_text or ""
        items.append(
            ft.Container(
                content=ft.Column(
                    [
                        ft.Text(title or head, size=AppStyles.FONT_SIZE_BODY_SM, weight=ft.FontWeight.BOLD),
                        ft.Text(head, size=AppStyles.FONT_SIZE_CAPTION, color=AppColors.TEXT_SECONDARY),
                        ft.Text(
                            quote,
                            size=AppStyles.FONT_SIZE_BODY_SM,
                            color=AppColors.TEXT_SECONDARY,
                            selectable=True,
                        )
                        if quote
                        else ft.Container(),
                    ],
                    spacing=2,
                ),
                padding=8,
                bgcolor=AppColors.SURFACE_VARIANT,
                border_radius=6,
            )
        )
    return ft.Column(items, spacing=6)


def _build_evidence_region(state: NewsInsightState) -> ft.Control:
    """降级/错误态共用取证区：来源覆盖 + 原始证据列表（各渲染一次）。

    空覆盖/空证据返回空 ``Container``，保持明确空态、不虚构来源（R21）。
    """
    blocks: list[ft.Control] = []
    if state.coverage:
        blocks.append(_build_coverage(state.coverage))
    if state.evidence:
        blocks.append(
            ft.Text(I18n.get("news_insight_evidence_title"), size=AppStyles.FONT_SIZE_TITLE, weight=ft.FontWeight.BOLD)
        )
        blocks.append(_build_evidence_list(state.evidence))
    if not blocks:
        return ft.Container()
    return ft.Column(blocks, spacing=8)


def _build_event_card(event: RiskEvent, is_expanded: bool, on_toggle) -> ft.Control:
    """单条风险事件卡片（点击展开事实/影响推断/不确定性/来源引用）。"""
    color = severity_color(event.severity)
    header = ft.Row(
        [
            ft.Text("▲" if is_expanded else "▼", size=AppStyles.FONT_SIZE_CAPTION, color=AppColors.TEXT_SECONDARY),
            ft.Text(
                event.event_type or I18n.get("news_insight_event_title"),
                size=AppStyles.FONT_SIZE_BODY_SM,
                weight=ft.FontWeight.BOLD,
                color=color,
            ),
        ],
        spacing=6,
    )
    sections: list[ft.Control] = []
    if is_expanded:
        # 明细样式在首次构造 Text 时设置，不再外包 Text 施加样式（F14：禁止把控件塞进 Text.value）
        if event.fact:
            sections.append(
                ft.Text(
                    f"{I18n.get('news_insight_event_fact')}{event.fact}",
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    selectable=True,
                )
            )
        if event.impact_reasoning:
            sections.append(
                ft.Text(
                    f"{I18n.get('news_insight_event_impact')}{event.impact_reasoning}",
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    selectable=True,
                )
            )
        if event.uncertainty:
            sections.append(
                ft.Text(
                    f"{I18n.get('news_insight_event_uncertainty')}{event.uncertainty}",
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    selectable=True,
                )
            )
        if event.evidence_quotes:
            quote_rows = [
                ft.Text(
                    f"· {q.quote}",
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    color=AppColors.TEXT_SECONDARY,
                    selectable=True,
                )
                for q in event.evidence_quotes
            ]
            sections.append(
                ft.Column(
                    [ft.Text(I18n.get("news_insight_event_quotes"), size=AppStyles.FONT_SIZE_BODY_SM), *quote_rows],
                    spacing=2,
                )
            )
    return ft.Container(
        content=ft.Column([header, *sections], spacing=4),
        padding=8,
        bgcolor=AppColors.SURFACE_VARIANT,
        border_radius=6,
        on_click=on_toggle,
    )


def _exec_meta_summary(pairs: tuple[tuple[str, str], ...] | None) -> str:
    """执行元数据身份摘要（模型 · AI 状态 · 用量状态）；未记录返回空串（调用方渲染「未记录」）。"""
    if not pairs:
        return ""
    meta = dict(pairs)
    parts = (meta.get("actual_model"), meta.get("ai_status"), meta.get("usage_status"))
    return " · ".join(p for p in parts if p)


def _build_ready(
    state: NewsInsightState, event_cards: ft.Control, sentiment_state: SentimentIndexState | None = None
) -> ft.Control:
    """ready：风险等级 + 情绪指数行 + 窗口/时间/复用 + 覆盖 + 事件卡片 + 证据列表。"""
    level_txt = I18n.get(risk_level_label_key(state.risk_level))
    level_color = severity_color(state.risk_level)
    info_rows = [
        ft.Row(
            [
                anchored(
                    EIDS.NEWS_RISK.RISK_LEVEL,
                    ft.Text(
                        f"{I18n.get('news_insight_level_label')}: {level_txt}",
                        size=AppStyles.FONT_SIZE_LG,
                        weight=ft.FontWeight.BOLD,
                        color=level_color,
                    ),
                ),
            ]
        )
    ]
    # N5-3：近 7 日情绪指数行（分数与置信度=样本数；state 缺失/无数据不渲染）
    latest_sentiment = build_latest_sentiment_line(sentiment_state)
    if latest_sentiment is not None:
        info_rows.append(latest_sentiment)
    if state.window_label and state.window_label != "unknown":
        info_rows.append(
            ft.Text(
                f"{I18n.get('news_insight_window_label')}: {state.window_label}",
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_SECONDARY,
            )
        )
    # UIR-F05-003：生成时间缺失时显式「未记录」，不得以读取时刻冒充；读取时间只在复用场景展示。
    gen_time_text = state.analysis_time or I18n.get("news_insight_gen_time_unknown")
    info_rows.append(
        ft.Text(
            f"{I18n.get('news_insight_gen_time')}: {gen_time_text}",
            size=AppStyles.FONT_SIZE_BODY_SM,
            color=AppColors.TEXT_SECONDARY,
        )
    )
    # UIR-F05-002：执行元数据身份摘要；缺失时显式「未记录」，不得省略成「一切正常」（R21）。
    exec_summary = _exec_meta_summary(state.execution_metadata) or I18n.get("news_insight_exec_meta_unknown")
    info_rows.append(
        ft.Text(
            f"{I18n.get('news_insight_exec_meta')}: {exec_summary}",
            size=AppStyles.FONT_SIZE_BODY_SM,
            color=AppColors.TEXT_SECONDARY,
        )
    )
    if state.reused:
        info_rows.append(
            ft.Text(
                I18n.get("news_insight_reused_badge"),
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.PRIMARY,
            )
        )
        if state.cache_read_time:
            info_rows.append(
                ft.Text(
                    f"{I18n.get('news_insight_cache_read_time')}: {state.cache_read_time}",
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    color=AppColors.TEXT_SECONDARY,
                )
            )

    children: list[ft.Control] = [
        ft.Column(info_rows, spacing=4),
        anchored(EIDS.NEWS_RISK.COVERAGE, _build_coverage(state.coverage)),
    ]
    # D14-002：部分事件因引用校验被剔除时显式警示（count/reason，不展示未校验 fact/quote）。
    warning_text = events_dropped_warning_text(state)
    if warning_text:
        children.append(
            ft.Text(
                warning_text,
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.WARNING,
            )
        )
    if state.summary:
        children.append(
            ft.Column(
                [
                    ft.Text(
                        I18n.get("news_insight_summary"),
                        size=AppStyles.FONT_SIZE_BODY_SM,
                        weight=ft.FontWeight.BOLD,
                    ),
                    anchored(
                        EIDS.NEWS_RISK.SUMMARY,
                        ft.Text(
                            state.summary,
                            size=AppStyles.FONT_SIZE_BODY_SM,
                            color=AppColors.TEXT_SECONDARY,
                            selectable=True,
                        ),
                    ),
                ],
                spacing=2,
            )
        )
    # 无事件：用 None 表达"未知"（R21），不渲染绿色低风险
    if not state.events:
        children.append(
            anchored(
                EIDS.NEWS_RISK.EVENT_EMPTY,
                ft.Text(
                    I18n.get("news_insight_event_empty"),
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    color=AppColors.TEXT_SECONDARY,
                ),
            )
        )
    children.append(
        ft.Text(I18n.get("news_insight_event_title"), size=AppStyles.FONT_SIZE_TITLE, weight=ft.FontWeight.BOLD)
    )
    children.append(event_cards)
    children.append(
        ft.Text(I18n.get("news_insight_evidence_title"), size=AppStyles.FONT_SIZE_TITLE, weight=ft.FontWeight.BOLD)
    )
    children.append(_build_evidence_list(state.evidence))
    return ft.Column(children, spacing=8)


def _build_event_cards(state: NewsInsightState, expanded_idx: int, on_toggle) -> ft.Control:
    """风险事件卡片列（展开态由上层组件持有）。"""
    rows = [
        anchored(EIDS.NEWS_RISK.event_card(i), _build_event_card(ev, expanded_idx == i, on_toggle(i)))
        for i, ev in enumerate(state.events)
    ]
    return ft.Column(rows, spacing=6)


def _build_degraded_body(state: NewsInsightState, on_retry: Callable[[], None] | None) -> ft.Control:
    """degraded（仅证据降级）：提示消息 + 单个重试按钮 + 取证区。

    不自动重试付费调用、不新增生成按钮；取证区为空时不虚构来源。
    """
    rows: list[ft.Control] = []
    rows.append(ft.Text(_translate_message(state.message)))
    if on_retry is not None:
        rows.append(
            anchored(
                EIDS.NEWS_RISK.RETRY_BUTTON,
                ft.OutlinedButton(I18n.get("news_insight_retry_btn"), on_click=lambda _e: on_retry()),
            )
        )
    rows.append(_build_evidence_region(state))
    return ft.Column(rows, spacing=8)


def _build_evidence_phase_body(
    state: NewsInsightState,
    on_generate: Callable[[], None] | None,
    on_retry: Callable[[], None] | None,
) -> ft.Control:
    """evidence_ready / error / idle 共用：消息 + 重试（error）+ 取证/证据 + 生成（evidence_ready）。"""
    rows: list[ft.Control] = []
    if state.message is not None:
        msg = ft.Text(_translate_message(state.message), color=AppColors.TEXT_SECONDARY)
        rows.append(anchored(EIDS.NEWS_RISK.ERROR, msg) if state.phase == PHASE_ERROR else msg)
    if state.phase == PHASE_ERROR:
        if on_retry is not None:
            rows.append(
                anchored(
                    EIDS.NEWS_RISK.RETRY_BUTTON,
                    ft.OutlinedButton(I18n.get("news_insight_retry_btn"), on_click=lambda _e: on_retry()),
                )
            )
        rows.append(_build_evidence_region(state))
    else:
        # UIR-F05-001（残余）：evidence_ready（详情默认态）与 error/degraded 一致渲染
        # 来源覆盖 + 证据列表；空 coverage/evidence 时该区域为空容器，不虚构来源（R21）。
        rows.append(_build_evidence_region(state))
    if state.phase == PHASE_EVIDENCE_READY and on_generate is not None:
        rows.append(
            anchored(
                EIDS.NEWS_RISK.GENERATE_BUTTON,
                ft.FilledButton(I18n.get("news_insight_generate_btn"), on_click=lambda _e: on_generate()),
            )
        )
    return ft.Column(rows, spacing=8)


@ft.component
def NewsInsightPanel(
    news_state: NewsInsightState,
    sentiment_state: SentimentIndexState | None = None,
    news_on_generate: Callable[[], None] | None = None,
    news_on_retry: Callable[[], None] | None = None,
) -> ft.Container:  # pragma: no cover  # UI 组件闭包（hooks/事件处理器）不可无头单测
    """新闻风险解读面板（按 phase 渲染；不创建业务 VM）。"""
    ft.use_state(get_observable_state)
    # --- 主题订阅（Layer-2 业务色随主题切换自动重渲染）---
    ft.use_state(AppColors.get_observable_state)

    expanded_idx, set_expanded_idx = ft.use_state(-1)

    def _reset_expanded() -> None:
        set_expanded_idx(-1)

    ft.use_effect(_reset_expanded, dependencies=[news_state.ts_code])

    def _toggle_event(idx: int) -> Callable[[ft.ControlEvent], None]:
        def _handler(_e: ft.ControlEvent) -> None:
            set_expanded_idx(-1 if expanded_idx == idx else idx)

        return _handler

    # --- 按 phase 组装 body ---
    body: ft.Control
    phase = news_state.phase
    if phase == PHASE_LOADING_EVIDENCE:
        body = anchored(
            EIDS.NEWS_RISK.LOADING_EVIDENCE,
            ft.Column(
                [ft.ProgressRing(width=22, height=22), ft.Text(I18n.get("news_insight_loading_evidence"))],
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=8,
            ),
        )
    elif phase == PHASE_ANALYZING:
        body = anchored(
            EIDS.NEWS_RISK.ANALYZING,
            ft.Column(
                [ft.ProgressRing(width=22, height=22), ft.Text(I18n.get("news_insight_analyzing"))],
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=8,
            ),
        )
    elif phase == PHASE_READY:
        body = _build_ready(news_state, _build_event_cards(news_state, expanded_idx, _toggle_event), sentiment_state)
    elif phase == PHASE_DEGRADED:
        body = _build_degraded_body(news_state, news_on_retry)
    else:  # evidence_ready / error / idle
        body = _build_evidence_phase_body(news_state, news_on_generate, news_on_retry)

    return ft.Container(
        content=ft.Column(
            [
                ft.Row(
                    [
                        ft.Text(
                            I18n.get("news_insight_title"),
                            size=AppStyles.FONT_SIZE_HEADLINE,
                            weight=ft.FontWeight.BOLD,
                        )
                    ]
                ),
                ft.Text(
                    I18n.get("news_insight_disclaimer"),
                    size=AppStyles.FONT_SIZE_CAPTION,
                    color=AppColors.TEXT_SECONDARY,
                ),
                body,
            ],
            spacing=6,
        ),
        margin=ft.Margin.symmetric(vertical=8),
    )


def _translate_message(message) -> str | None:
    """把 Message(key, params) 翻译为当前 locale 字符串（locale 驱动渲染）。"""
    if message is None:
        return None
    return I18n.get(message.key, **message.params)
