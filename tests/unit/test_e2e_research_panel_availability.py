"""``ResearchPanelPage.is_body_available`` 两态竞速单测（P0-4 40s 盲等回归）。

契约：
1. 可用态（发送动作 / 首问输入区）渲染即返回 ``True``；
2. 不可用态（未接线 / 未就绪）渲染即返回 ``False``，**不得**空耗满
   ``TIMEOUTS.TITLE``（CI 倍率 2.0 下约 40s）；
3. 三态全无时仍等满超时返回 ``False``（门禁强度不变，交由调用方断言）。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from core.i18n import I18n
from tests.e2e.pages import ResearchPanelPage

pytestmark = pytest.mark.unit


def _make_panel(visible_texts: set[str], *, timeout_ms: int = 80) -> tuple[ResearchPanelPage, AsyncMock]:
    """构造注入 stub 的 ResearchPanelPage。

    ``has_text`` 以当前可见文案集合判定（模拟 Flet 语义树实时状态）；
    ``_tm`` 收到固定超时（毫秒）以便在单测中快速走到截止时间分支。
    """
    fp = MagicMock()
    fp.page = MagicMock()
    fp.page.wait_for_timeout = AsyncMock()
    has_text = AsyncMock(side_effect=lambda text: text in visible_texts)
    fp.has_text = has_text
    fp._tm = MagicMock(return_value=timeout_ms)
    return ResearchPanelPage(fp), has_text


async def test_available_state_returns_true() -> None:
    panel, _ = _make_panel({I18n.get("agent_research_send")})

    assert await panel.is_body_available() is True


async def test_composer_label_alone_marks_available() -> None:
    panel, _ = _make_panel({I18n.get("agent_research_composer_label")})

    assert await panel.is_body_available() is True


@pytest.mark.parametrize("reason_key", ["agent_research_not_wired", "agent_research_not_ready"])
async def test_unavailable_state_returns_false_without_waiting_full_timeout(reason_key: str) -> None:
    panel, _ = _make_panel({I18n.get(reason_key)})

    assert await panel.is_body_available() is False
    # 命中不可用态即刻返回：不应进入任何一轮轮询等待
    panel.page.page.wait_for_timeout.assert_not_awaited()


async def test_no_state_returns_false_after_deadline_and_polls() -> None:
    panel, has_text = _make_panel(set(), timeout_ms=120)

    assert await panel.is_body_available() is False
    # 三态全无：仍需轮询到截止时间（门禁强度不变的证据）
    assert panel.page.page.wait_for_timeout.await_count > 0
    # 每轮同时探测正/负两态（发送 + 首问 + 两个原因）
    assert has_text.await_count >= 4
