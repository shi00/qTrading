"""C2 快慢模型会诊装配（原生 ``Advisor``）。

装配规则（全部 fail-closed，不伪造第二个模型）：

- **仅在执行快照显式声明会诊连接时挂载**：场景路由的 ``advisor_connection_id``
  必须非空且命中同一快照的 ``connections``；
- **模型必须是治理边界内的 ``GatewayModel``**：调用方按同一 ``ScenarioExecutor``
  与同一账本构造后注入；``None`` 表示无法证明，不挂载（不回退到叶自身模型冒充
  第二个模型）；
- **预算拒绝零外发**：整数 ``max_uses < 1`` 直接不挂载；可调用预算由调用方在
  每次请求求值（原生 ``Advisor`` 对 <1 只回限制文本，不再发起会诊调用）。

本 PR **不启用生产挂载**：快照尚无会诊连接字段的写入方，按计划只提供接线与
单测，避免虚构配置。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final

from pydantic_ai.settings import CacheSetting
from pydantic_ai.tools import RunContext
from pydantic_ai_harness.advisor import Advisor

from core.model_management_types import ExecutionSnapshot
from services.agent_service.model import GatewayModel

__all__ = [
    "ADVISOR_CAPABILITY_ID",
    "ADVISOR_ROUTE_KEY",
    "build_advisor",
    "resolve_advisor_connection",
]

#: 场景路由中声明「独立会诊连接」的键（缺省即不挂载）。
ADVISOR_ROUTE_KEY: Final[str] = "advisor_connection_id"
#: 会诊能力 id（同一 Agent 只挂一个会诊能力，便于合并与追溯）。
ADVISOR_CAPABILITY_ID: Final[str] = "c2_advisor"


def _route(snapshot: ExecutionSnapshot, scenario_id: str) -> Mapping[str, Any] | None:
    if not isinstance(scenario_id, str) or not scenario_id:
        return None
    return next(
        (item for item in snapshot.routes if isinstance(item, Mapping) and item.get("scenario_id") == scenario_id),
        None,
    )


def resolve_advisor_connection(snapshot: ExecutionSnapshot, *, scenario_id: str) -> str | None:
    """解析会诊连接 id；未声明 / 空 / 不在快照连接表内 → ``None``（不猜测）。"""

    route = _route(snapshot, scenario_id)
    if route is None:
        return None
    raw = route.get(ADVISOR_ROUTE_KEY)
    if not isinstance(raw, str) or not raw:
        return None
    connections: Sequence[Any] = snapshot.connections
    if not any(isinstance(item, Mapping) and item.get("connection_id") == raw for item in connections):
        return None
    return raw


def build_advisor(
    snapshot: ExecutionSnapshot,
    *,
    scenario_id: str,
    advisor_model: GatewayModel | None,
    max_uses: int | Callable[[RunContext[Any]], int] | None = None,
    caching: CacheSetting | None = None,
) -> tuple[Advisor[Any], ...]:
    """按快照声明装配会诊能力；任一事实不可证即空元组（零外发）。

    ``caching`` 为 2.81.0 新增的会诊模型提示缓存开关（OPT-04）：``True`` 只增不删、
    ``False`` 只删不增、``None`` 交给供应商默认。由调用方按会诊连接冻结的
    ``adapter_options`` 解析后传入，缺省不猜测。
    """

    if advisor_model is None:
        return ()
    if resolve_advisor_connection(snapshot, scenario_id=scenario_id) is None:
        return ()
    if isinstance(max_uses, int) and not isinstance(max_uses, bool) and max_uses < 1:
        return ()
    return (
        Advisor(
            advisor_model,
            native=False,
            local=True,
            forward_history=True,
            max_uses=max_uses,
            caching=caching,
            id=ADVISOR_CAPABILITY_ID,
        ),
    )
