"""角色能力上限策略与委派校验端口：缺失即空集、越界派发原样拒绝。"""

from __future__ import annotations

import pytest

from core.agent_types import (
    MCPServiceIdentity,
    RoleMCPAssignment,
    RoleMCPServiceBinding,
    RoleSkillAssignment,
    SkillVersionRef,
    decode_role_definition,
)
from services.agent_service.roles import RolePolicy, derive_role_policy

pytestmark = pytest.mark.unit


def _wire(**overrides: object) -> dict[str, object]:
    wire: dict[str, object] = {
        "schema_version": 1,
        "role_id": "risk_reviewer",
        "display_name": "风险复核",
        "base": "sub",
        "status": "active",
        "role_version": "r1",
        "prompt_body": "只核对风险。",
        "model_connection_id": None,
        "capability_mode": "explicit",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "updated_by": "tester",
    }
    wire.update(overrides)
    return wire


def test_derive_role_policy_uses_skill_refs_and_mcp_digest() -> None:
    definition = decode_role_definition(_wire())
    skills = RoleSkillAssignment(
        role_id="risk_reviewer",
        role_version="r1",
        enabled=(SkillVersionRef(skill_id="checklist", version=3),),
        defaults=(),
    )
    mcp_identity = MCPServiceIdentity(service_id="market", config_version=2)
    mcp = RoleMCPAssignment(
        role_id="risk_reviewer",
        role_version="r1",
        available=(RoleMCPServiceBinding(identity=mcp_identity),),
    )

    policy = derive_role_policy(definition, skills=skills, mcp=mcp)

    assert policy == RolePolicy(
        role_id="risk_reviewer",
        role_version="r1",
        allowed_skills=frozenset({"skill:checklist@3"}),
        allowed_mcp=frozenset({f"mcp_scope:{mcp_identity.stable_key()}"}),
        model_connection_id=None,
    )


def test_derive_role_policy_without_assignments_is_empty() -> None:
    policy = derive_role_policy(decode_role_definition(_wire()), skills=None, mcp=None)

    assert policy.allowed_skills == frozenset()
    assert policy.allowed_mcp == frozenset()
    assert policy.model_connection_id is None


def test_derive_role_policy_preserves_model_connection_id() -> None:
    definition = decode_role_definition(_wire(model_connection_id="conn-reasoning"))

    policy = derive_role_policy(definition, skills=None, mcp=None)

    assert policy.model_connection_id == "conn-reasoning"


def test_stale_role_version_assignments_are_empty() -> None:
    """旧版本分配不再生效：按空集计入，不沿用旧权限（设计 §4.3）。"""

    definition = decode_role_definition(_wire(role_version="r2"))
    skills = RoleSkillAssignment(
        role_id="risk_reviewer",
        role_version="r1",
        enabled=(SkillVersionRef(skill_id="checklist", version=3),),
        defaults=(),
    )
    mcp = RoleMCPAssignment(
        role_id="risk_reviewer",
        role_version="r1",
        available=(RoleMCPServiceBinding(identity=MCPServiceIdentity(service_id="market", config_version=2)),),
    )

    policy = derive_role_policy(definition, skills=skills, mcp=mcp)

    assert policy.allowed_skills == frozenset()
    assert policy.allowed_mcp == frozenset()


def test_cross_role_assignments_are_empty() -> None:
    """跨角色分配同样不生效（不因 role_id 相同前缀而误用）。"""

    definition = decode_role_definition(_wire(role_id="risk_reviewer"))
    skills = RoleSkillAssignment(
        role_id="other_role",
        role_version="r1",
        enabled=(SkillVersionRef(skill_id="checklist", version=3),),
        defaults=(),
    )
    mcp = RoleMCPAssignment(
        role_id="other_role",
        role_version="r1",
        available=(RoleMCPServiceBinding(identity=MCPServiceIdentity(service_id="market", config_version=2)),),
    )

    policy = derive_role_policy(definition, skills=skills, mcp=mcp)

    assert policy.allowed_skills == frozenset()
    assert policy.allowed_mcp == frozenset()
