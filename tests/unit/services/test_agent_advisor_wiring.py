"""C2 快慢模型会诊接线：仅按快照显式声明挂载，事实不可证即零外发。

- 路由未声明 / 声明为空 / 连接不在快照 → 不挂载；
- 未提供治理内模型 → 不挂载（不拿叶自身模型冒充第二个模型）；
- 整数预算 < 1 → 不挂载；声明完整 → 一个 ``Advisor``（本地回退、携带历史）。
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from pydantic_ai_harness.advisor import Advisor

from core.model_management_types import ExecutionSnapshot
from services.agent_service.advisor_wiring import (
    ADVISOR_CAPABILITY_ID,
    ADVISOR_ROUTE_KEY,
    build_advisor,
    resolve_advisor_connection,
)
from services.agent_service.model import GatewayModel

pytestmark = pytest.mark.unit


def _snapshot(*, advisor_connection_id: Any = None, connections: tuple[Any, ...] | None = None) -> ExecutionSnapshot:
    route: dict[str, Any] = {"scenario_id": "agent_research", "candidates": ({"connection_id": "conn-1"},)}
    if advisor_connection_id is not None:
        route[ADVISOR_ROUTE_KEY] = advisor_connection_id
    return ExecutionSnapshot(
        snapshot_id="snap-1",
        run_id=None,
        config_revision=1,
        routes=(route,),
        connections=connections
        if connections is not None
        else (
            {"connection_id": "conn-1", "context_window": 8192},
            {"connection_id": "conn-2", "context_window": 200_000},
        ),
        business_contract_versions={},
        security_scope_version=1,
        created_at="2026-11-20T00:00:00.000000Z",
    )


def _model() -> GatewayModel:
    return GatewayModel(
        cast(Any, object()),
        {},
        _snapshot(),
        tool_schema_version="v1",
        call_identity="leaf-1",
    )


def test_caching_flag_is_forwarded() -> None:
    """OPT-04：会诊连接冻结的缓存开关交给 ``Advisor(caching=...)``（True 归一化为默认 5m）。"""

    enabled = build_advisor(
        _snapshot(advisor_connection_id="conn-2"),
        scenario_id="agent_research",
        advisor_model=_model(),
        caching=True,
    )
    assert len(enabled) == 1
    assert enabled[0].caching == "5m"

    disabled = build_advisor(
        _snapshot(advisor_connection_id="conn-2"),
        scenario_id="agent_research",
        advisor_model=_model(),
        caching=False,
    )
    assert len(disabled) == 1
    assert disabled[0].caching is False


def test_caching_defaults_to_none_when_unspecified() -> None:
    advisors = build_advisor(
        _snapshot(advisor_connection_id="conn-2"), scenario_id="agent_research", advisor_model=_model()
    )

    assert len(advisors) == 1
    assert advisors[0].caching is None


class TestResolveAdvisorConnection:
    def test_undeclared_route_key_is_none(self) -> None:
        assert resolve_advisor_connection(_snapshot(), scenario_id="agent_research") is None

    def test_blank_or_non_text_is_none(self) -> None:
        assert resolve_advisor_connection(_snapshot(advisor_connection_id=""), scenario_id="agent_research") is None
        assert resolve_advisor_connection(_snapshot(advisor_connection_id=1), scenario_id="agent_research") is None

    def test_unknown_connection_is_none(self) -> None:
        snapshot = _snapshot(advisor_connection_id="conn-9")

        assert resolve_advisor_connection(snapshot, scenario_id="agent_research") is None

    def test_declared_connection_is_returned(self) -> None:
        snapshot = _snapshot(advisor_connection_id="conn-2")

        assert resolve_advisor_connection(snapshot, scenario_id="agent_research") == "conn-2"

    def test_unknown_scenario_is_none(self) -> None:
        """场景不在快照路由内（含空场景 id）：无法证明会诊连接，返回 None。"""

        snapshot = _snapshot(advisor_connection_id="conn-2")

        assert resolve_advisor_connection(snapshot, scenario_id="other_scenario") is None
        assert resolve_advisor_connection(snapshot, scenario_id="") is None


class TestBuildAdvisor:
    def test_no_model_is_zero_outbound(self) -> None:
        snapshot = _snapshot(advisor_connection_id="conn-2")

        assert build_advisor(snapshot, scenario_id="agent_research", advisor_model=None) == ()

    def test_undeclared_connection_is_zero_outbound(self) -> None:
        assert build_advisor(_snapshot(), scenario_id="agent_research", advisor_model=_model()) == ()

    def test_zero_budget_is_zero_outbound(self) -> None:
        snapshot = _snapshot(advisor_connection_id="conn-2")

        assert build_advisor(snapshot, scenario_id="agent_research", advisor_model=_model(), max_uses=0) == ()

    def test_declared_connection_builds_local_advisor(self) -> None:
        snapshot = _snapshot(advisor_connection_id="conn-2")

        capabilities = build_advisor(snapshot, scenario_id="agent_research", advisor_model=_model(), max_uses=5)

        assert len(capabilities) == 1
        advisor = capabilities[0]
        assert isinstance(advisor, Advisor)
        assert advisor.id == ADVISOR_CAPABILITY_ID
        assert advisor.forward_history is True
        assert advisor.max_uses == 5
