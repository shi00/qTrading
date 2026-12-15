"""研究观察层端到端旅程与关键 UI 场景。

覆盖：公共区研究入口展开/收起（非模态、不卸载业务页）、首问输入区的可见
可达性、中文输入不误发送且不丢字、展开状态下跨页导航不破坏业务控件、收起后
回到原业务现场并保留首问草稿、运行未就绪/未接线时如实标注（不呈现空白）。

模型调用计数与人工许可「至多一次提交」的精确断言在单测层完成，E2E 只验证
用户可见行为，不依赖真实模型、MCP 或网络。
"""

import pytest

from core.i18n import I18n
from tests.e2e.pages import HomePage, ResearchPanelPage, ScreenerPage
from tests.e2e.timeouts import TIMEOUTS

pytestmark = [pytest.mark.timeout(180), pytest.mark.e2e, pytest.mark.timeout_e2e_standard]

_FIRST_QUESTION_TEXT = "分析新能源汽车行业的景气度与竞争格局"


async def _require_composer(panel: ResearchPanelPage) -> None:
    """断言运行时主体可用（不可用即失败：E2E 已就地补齐运行库/角色，就绪是真实资源事实）。"""
    assert await panel.is_body_available(), "研究运行时未就绪：首问 Composer 输入区必须可达"


async def test_research_panel_opens_and_states_runtime_availability(research_page):
    """研究入口可达，且面板明确呈现可用主体或唯一不可用原因（不呈现空白）。"""
    panel = ResearchPanelPage(research_page)

    await panel.open()
    await research_page.expect_text(I18n.get("agent_research_title"), timeout_ms=TIMEOUTS.TITLE)

    available = await panel.is_body_available()
    not_wired = await research_page.has_text(I18n.get("agent_research_not_wired"))
    not_ready = await research_page.has_text(I18n.get("agent_research_not_ready"))
    state_count = sum([available, not_wired, not_ready])
    assert state_count == 1, (
        "研究面板必须恰好呈现一种状态：可用主体或唯一不可用原因"
        f"（available={available}, not_wired={not_wired}, not_ready={not_ready}）"
    )

    if available:
        # 会话区明示：有会话时渲染会话下拉标签，无会话时渲染「暂无可观察的研究会话」。
        await panel.expect_session_area_state(timeout_ms=TIMEOUTS.TITLE)
    else:
        reason = I18n.get("agent_research_not_wired") if not_wired else I18n.get("agent_research_not_ready")
        await research_page.expect_text(reason, timeout_ms=TIMEOUTS.TITLE)


async def test_first_question_entry_exposes_composer_and_send_action(research_page):
    """可用状态下首问输入区、发送动作与会话列表同时可达。"""
    panel = ResearchPanelPage(research_page)
    await panel.open()
    await _require_composer(panel)

    assert await panel.is_body_available(), "首问 Composer 输入区必须可达"
    await research_page.expect_text(I18n.get("agent_research_composer_label"), timeout_ms=TIMEOUTS.TITLE)
    await research_page.expect_text(I18n.get("agent_research_send"), timeout_ms=TIMEOUTS.TITLE)

    no_session = await research_page.has_text(I18n.get("agent_research_no_session"))
    has_session_title = await research_page.has_text("会话：")
    assert no_session != has_session_title, (
        "会话区必须明确呈现「暂无可观察的研究会话」或当前会话标题之一"
        f"（no_session={no_session}, has_session_title={has_session_title}）"
    )


async def test_chinese_first_question_is_kept_without_auto_send(research_page):
    """中文输入保留完整文本且不触发发送（发送中文案与直答区均不出现）。"""
    panel = ResearchPanelPage(research_page)
    await panel.open()
    await _require_composer(panel)

    await panel.fill_first_question(_FIRST_QUESTION_TEXT)
    await panel.expect_composer_value(_FIRST_QUESTION_TEXT, timeout_ms=TIMEOUTS.TITLE)

    sending = await research_page.has_text(I18n.get("agent_research_sending"))
    answer_preview = await research_page.has_text(I18n.get("agent_research_answer_preview"))
    assert sending is False, "仅输入中文不应进入提交中状态"
    assert answer_preview is False, "仅输入中文不应产生直答结果"


async def test_navigation_keeps_panel_and_business_controls_available(research_page):
    """面板展开时跨页导航不报错；业务导航按设计收起观察层，之后仍可再次展开（非模态）。"""
    panel = ResearchPanelPage(research_page)
    home = HomePage(research_page)
    screener = ScreenerPage(research_page)

    await screener.open()
    await screener.expect_run_button()
    await panel.open()

    await panel.app.goto("nav_market")
    await home.expect_title(timeout_ms=TIMEOUTS.TITLE)
    await home.expect_kpi_sh(timeout_ms=TIMEOUTS.TITLE)

    # 业务导航（含当前业务项）只收起观察层，不停止研究、不清草稿；收起后可再次展开。
    await panel.expect_closed(timeout_ms=TIMEOUTS.TITLE)
    await panel.open()
    await panel.expect_open()


async def test_closing_panel_returns_to_business_page_and_keeps_draft(research_page):
    """收起面板回到原业务现场，重新展开后首问草稿仍在（返回现场不丢字）。"""
    panel = ResearchPanelPage(research_page)
    screener = ScreenerPage(research_page)

    await screener.open()
    await screener.expect_run_button()
    await panel.open()
    await _require_composer(panel)

    await panel.fill_first_question(_FIRST_QUESTION_TEXT)
    await panel.expect_composer_value(_FIRST_QUESTION_TEXT, timeout_ms=TIMEOUTS.TITLE)

    await panel.close()
    await screener.expect_run_button()

    await panel.open()
    await panel.expect_composer_value(_FIRST_QUESTION_TEXT, timeout_ms=TIMEOUTS.TITLE)
