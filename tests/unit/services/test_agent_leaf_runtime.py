"""叶运行链资料许可装配（I43）。

覆盖：

- 无许可决定 / 未接线 provider → binding 写 ``require_data_consent`` 且不写
  ``data_consent``（执行器零外发拒绝，不放行「无资料发送」）；
- 有决定 → binding 写 15 键 ``data_consent`` + operation 归属作用域
  （``operation_id`` 为叶首回合派生身份占位，真实身份由执行器逐调用覆盖）；
- 装配期 fail-closed：键缺失 / 多余键（含 ``attempt_id``）/ 脏摘要 / 作用域
  不一致一律 ValueError（零模型外发）；
- provider 默认实现从 DAO 权威事实组装 15 键上下文（无决定 → None）。
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
from collections.abc import Mapping
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core.agent_types import (
    DATA_CONSENT_ROLE_ADVISOR,
    ConnectionAuthorizationRef,
    DataConsentBinding,
    DataConsentConnectionAuthorization,
    DataConsentState,
    Mode,
    PlanNodeSpec,
    Purpose,
    data_consent_source_scope_digest,
    derive_round_id,
)
from core.model_management_types import ExecutionSnapshot
from services.agent_service.comparison import (
    ComparisonLaneSelection,
    ComparisonSharedInput,
    freeze_comparison_group,
    require_lane_parameters,
)
from services.agent_service.leaf_runtime import (
    AGENT_RESEARCH_SCENARIO_ID,
    AdmissionCountingExecutor,
    DaoLeafTicketGate,
    FrozenLaneBinding,
    LeafBudgetClock,
    LeafBudgetWrapUp,
    LeafDeadlineExhaustedError,
    LeafDeadlineUnavailableError,
    LeafModelBinding,
    LeafRuntimeWiring,
    build_actual_input_binder,
    build_leaf_runner,
    default_leaf_runtime,
    extend_current_leaf_budget,
    install_leaf_runtime,
    leaf_call_identity,
    model_profile_for_connection,
    require_leaf_turn_timeout,
    resolve_agent_model_binding,
    resolve_comparison_lane_freeze,
    resolve_leaf_data_consent,
    set_current_leaf_budget,
)
from services.agent_service.data_consent import LEAF_DATA_CONSENT_REQUIRED, resume_data_consent_wait
from services.agent_service.model import derive_model_call_id
from services.agent_service.stream_events import SessionStreamHub
from services.agent_service.workflows import (
    ActualInputBinderRegistry,
    LeafExecutionContext,
    LeafTicketGateRegistry,
    NodeOutcome,
    leaf_ticket_slot_id,
)
from services.ai_service.scenario_dispatch import ScenarioDispatch

pytestmark = pytest.mark.unit

_SNAPSHOT = ExecutionSnapshot(
    snapshot_id="snap-1",
    run_id=None,
    config_revision=1,
    routes=(
        {
            "scenario_id": AGENT_RESEARCH_SCENARIO_ID,
            "route_revision": 1,
            "transient_retries": 0,
            "fallback_enabled": False,
            "total_timeout_seconds": 30.0,
            "candidates": (
                {
                    "candidate_index": 0,
                    "task_id": AGENT_RESEARCH_SCENARIO_ID,
                    "connection_id": "conn-local",
                    "target_fingerprint": "fp-1",
                    "purpose": AGENT_RESEARCH_SCENARIO_ID,
                    "budget_limit_cny": None,
                    "budget_policy_snapshot": None,
                },
            ),
        },
    ),
    connections=({"connection_id": "conn-local", "connection_revision": 1, "credential_version": None},),
    business_contract_versions={},
    security_scope_version=1,
    created_at="2026-11-18T00:00:00.000000Z",
)


def _context(node_id: str = "n1", *, round_id: str = "round-1") -> LeafExecutionContext:
    return LeafExecutionContext(
        execution_id="execution-1",
        round_id=round_id,
        plan_digest="b" * 64,
        node=PlanNodeSpec(node_id=node_id, target="梳理公司业务", role_key="analyst"),
    )


def _dispatch() -> ScenarioDispatch:
    return ScenarioDispatch(
        executor=object(),
        snapshot=_SNAPSHOT,
        route_revision=1,
        total_timeout_seconds=30.0,
        task_routes={},
    )


@pytest.fixture(autouse=True)
def _patch_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _resolve(_scenario_id: str) -> ScenarioDispatch | None:
        return _dispatch()

    monkeypatch.setattr("services.ai_service.scenario_dispatch.resolve_executor", _resolve)


def _binding(
    *,
    consent_id: str = "dec-1",
    user_scope: str = "user-1",
    execution_id: str = "execution-1",
    round_id: str = "round-1",
    connection_id: str = "conn-local",
    revision: int = 1,
    state: DataConsentState = DataConsentState.APPROVED,
    expires_at: str | None = "2099-01-01T00:00:00.000000Z",
) -> DataConsentBinding:
    selections: tuple[Any, ...] = ()
    return DataConsentBinding(
        schema_version=1,
        consent_id=consent_id,
        consent_revision=revision,
        state=state,
        approver_ref="user-1",
        user_scope=user_scope,
        execution_id=execution_id,
        round_id=round_id,
        valid_from="2026-11-18T00:00:00.000000Z",
        expires_at=expires_at,
        requires_egress_grant=False,
        connection_authorization_ref=ConnectionAuthorizationRef(
            connection_id=connection_id,
            target_fingerprint="fp-1",
            purpose="agent_research",
            scope_version=1,
            verified_connection_grant_id=None,
        ),
        connection_revision=1,
        security_revision=0,
        credential_version=None,
        target_fingerprint="fp-1",
        purpose="agent_research",
        scope_version=1,
        source_selections=selections,
        source_scope_digest=data_consent_source_scope_digest(selections),
    )


def _consent_payload(binding: DataConsentBinding, *, owner_epoch: int = 3, run_epoch: int = 2) -> dict[str, Any]:
    return {
        "user_scope": binding.user_scope,
        "operation_id": "placeholder-op",
        "consent_id": binding.consent_id,
        "expected_consent_revision": binding.consent_revision,
        "connection_id": binding.connection_authorization_ref.connection_id,
        "connection_revision": binding.connection_revision,
        "security_revision": binding.security_revision,
        "credential_version": binding.credential_version,
        "purpose": binding.purpose,
        "target_fingerprint": binding.target_fingerprint,
        "scope_version": binding.scope_version,
        "source_selections": binding.source_selections,
        "source_scope_digest": binding.source_scope_digest,
        "owner_epoch": owner_epoch,
        "run_epoch": run_epoch,
    }


def _advisor_authorization() -> DataConsentConnectionAuthorization:
    return DataConsentConnectionAuthorization(
        connection_id="conn-advisor",
        connection_revision=2,
        security_revision=3,
        credential_version="adv-v1",
        target_fingerprint="fp-advisor",
        purpose="agent_research",
        scope_version=1,
        role=DATA_CONSENT_ROLE_ADVISOR,
    )


def _advisor_binding(**overrides: Any) -> DataConsentBinding:
    """v2 绑定：主连接（conn-local）+ 一条会诊连接授权。"""

    base = _binding(**overrides)
    return dataclasses.replace(
        base,
        schema_version=2,
        connection_authorizations=(_advisor_authorization(),),
    )


class _Facts:
    def __init__(
        self, user_scope: str = "user-1", owner_epoch: int = 3, run_epoch: int = 2, input_revision: int = 1
    ) -> None:
        self.user_scope = user_scope
        self.owner_epoch = owner_epoch
        self.run_epoch = run_epoch
        self.input_revision = input_revision
        self.session_id = "session-1"


class _Authority:
    def __init__(self, binding: DataConsentBinding, revision: int = 1) -> None:
        self.consent_id = binding.consent_id
        self.revision = revision
        self.binding = binding


class _FakeDao:
    def __init__(self, *, facts: _Facts | None = None, authority: Any | None = None) -> None:
        self.facts = facts or _Facts()
        self.authority = authority
        self.node_authority: Any | None = None
        self.node_authority_calls = 0
        self.fact_calls = 0
        self.bind_requests: list[Any] = []
        self.claim_requests: list[Any] = []
        self.release_requests: list[Any] = []
        self.admissions: list[Any] = []
        self.bind_receipt: Any | None = None

    async def read_leaf_dispatch_facts(self, execution_id: str, round_id: str) -> _Facts:
        self.fact_calls += 1
        return self.facts

    async def read_authoritative_data_consent(self, *, execution_id: str, round_id: str, node_id: str) -> Any | None:
        return self.authority

    async def read_latest_node_data_consent(self, *, execution_id: str, node_id: str) -> Any | None:
        self.node_authority_calls += 1
        return self.node_authority

    async def bind_actual_input(self, request: Any) -> Any:
        self.bind_requests.append(request)
        assert self.bind_receipt is not None
        return self.bind_receipt

    async def claim_resource(self, request: Any) -> Any:
        self.claim_requests.append(request)
        return SimpleNamespace(slot_id=request.slot_id, owner_epoch=request.owner_epoch)

    async def release_resource(self, request: Any) -> None:
        self.release_requests.append(request)

    async def admit_usage(self, request: Any) -> Any:
        self.admissions.append(request)
        return SimpleNamespace(execution_id=request.execution_id)


class TestResolveAgentModelBinding:
    async def test_binding_carries_frozen_absolute_deadline(self) -> None:
        """T-03：绑定携带派发冻结路由总时限换算的绝对期限（不臆造默认值）。"""

        before = asyncio.get_running_loop().time()
        resolved = await resolve_agent_model_binding(_context())

        assert resolved.deadline >= before + 30.0
        assert resolved.deadline <= asyncio.get_running_loop().time() + 30.0
        assert require_leaf_turn_timeout(resolved) > 0

    async def test_binding_profile_declares_explicit_window_and_no_vision(self) -> None:
        """§3.1-3：按冻结连接证据显式注入 Profile，窗口未知显式 None（R21）。"""

        resolved = await resolve_agent_model_binding(_context())

        profile = cast("Mapping[str, Any]", resolved.profile)
        assert profile["context_window"] is None  # 无路由/连接证据即未知，不猜默认窗口
        assert profile["supports_image_input"] is False  # 视觉能力未证实不放行
        assert profile["supported_image_media_types"] == ()
        assert profile["supports_inline_system_prompts"] is False
        assert "supports_tools" not in profile  # 无能力证据即未知，不乐观假定（R21）

    def test_profile_reads_tool_support_evidence_from_frozen_connection(self) -> None:
        """ERR-09：连接能力证据 ``capabilities["tools"]`` 显式声明时写入 Profile。"""

        def _snapshot(support: str, *, source: str = "validation") -> ExecutionSnapshot:
            return ExecutionSnapshot(
                snapshot_id=f"snap-tools-{support}",
                run_id=None,
                config_revision=1,
                routes=({"scenario_id": AGENT_RESEARCH_SCENARIO_ID, "candidates": ({"connection_id": "conn-1"},)},),
                connections=(
                    {
                        "connection_id": "conn-1",
                        "capabilities": {"tools": {"support": support, "source": source}},
                    },
                ),
                business_contract_versions={},
                security_scope_version=1,
                created_at="2026-11-20T00:00:00.000000Z",
            )

        supported = cast("Mapping[str, Any]", model_profile_for_connection(_snapshot("supported"), "conn-1"))
        unsupported = cast("Mapping[str, Any]", model_profile_for_connection(_snapshot("unsupported"), "conn-1"))
        unknown = cast("Mapping[str, Any]", model_profile_for_connection(_snapshot("unknown"), "conn-1"))

        assert supported["supports_tools"] is True
        assert unsupported["supports_tools"] is False
        assert "supports_tools" not in unknown

    def test_profile_omits_tool_support_without_capability_evidence(self) -> None:
        snapshot = ExecutionSnapshot(
            snapshot_id="snap-no-tools",
            run_id=None,
            config_revision=1,
            routes=({"scenario_id": AGENT_RESEARCH_SCENARIO_ID, "candidates": ({"connection_id": "conn-1"},)},),
            connections=({"connection_id": "conn-1", "adapter_options": {}},),
            business_contract_versions={},
            security_scope_version=1,
            created_at="2026-11-20T00:00:00.000000Z",
        )

        profile = cast("Mapping[str, Any]", model_profile_for_connection(snapshot, "conn-1"))

        assert "supports_tools" not in profile

    def test_profile_reads_pasted_report_text_as_content(self) -> None:
        """方案 §三#11：研报正文常含 ``<system>`` 类标记，按「用户粘贴内容」措辞。"""

        snapshot = ExecutionSnapshot(
            snapshot_id="snap-pasted",
            run_id=None,
            config_revision=1,
            routes=({"scenario_id": AGENT_RESEARCH_SCENARIO_ID, "candidates": ({"connection_id": "conn-1"},)},),
            connections=({"connection_id": "conn-1"},),
            business_contract_versions={},
            security_scope_version=1,
            created_at="2026-11-20T00:00:00.000000Z",
        )

        profile = cast("Mapping[str, Any]", model_profile_for_connection(snapshot, "conn-1"))

        assert profile["user_lookalike_note_wording"] == "pasted_content"

    def test_profile_reads_vision_evidence_from_frozen_connection(self) -> None:
        """S8 步骤 B：连接显式声明视觉证据时 Profile 放行 PNG/JPEG 直传。"""

        snapshot = ExecutionSnapshot(
            snapshot_id="snap-img",
            run_id=None,
            config_revision=1,
            routes=({"scenario_id": AGENT_RESEARCH_SCENARIO_ID, "candidates": ({"connection_id": "conn-1"},)},),
            connections=({"connection_id": "conn-1", "context_window": 8192, "supports_image_input": True},),
            business_contract_versions={},
            security_scope_version=1,
            created_at="2026-11-20T00:00:00.000000Z",
        )

        profile = cast("Mapping[str, Any]", model_profile_for_connection(snapshot, "conn-1"))

        assert profile["supports_image_input"] is True
        assert profile["supported_image_media_types"] == ("image/png", "image/jpeg")

    async def test_missing_route_timeout_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _resolve(_scenario_id: str) -> ScenarioDispatch:
            return dataclasses.replace(_dispatch(), total_timeout_seconds=0.0)

        monkeypatch.setattr("services.ai_service.scenario_dispatch.resolve_executor", _resolve)
        with pytest.raises(ValueError) as excinfo:
            await resolve_agent_model_binding(_context())
        assert "total_timeout_seconds" in str(excinfo.value)

    async def test_turn_timeout_rejects_unverifiable_deadline(self) -> None:
        resolved = await resolve_agent_model_binding(_context())
        with pytest.raises(LeafDeadlineUnavailableError) as zero_exc:
            require_leaf_turn_timeout(dataclasses.replace(resolved, deadline=0.0))
        assert "verified absolute deadline" in str(zero_exc.value)
        with pytest.raises(LeafDeadlineUnavailableError) as nan_exc:
            require_leaf_turn_timeout(dataclasses.replace(resolved, deadline=float("nan")))
        assert "verified absolute deadline" in str(nan_exc.value)

    async def test_turn_timeout_rejects_exhausted_deadline(self) -> None:
        resolved = await resolve_agent_model_binding(_context())
        with pytest.raises(LeafDeadlineExhaustedError) as excinfo:
            require_leaf_turn_timeout(dataclasses.replace(resolved, deadline=asyncio.get_running_loop().time() - 1.0))
        assert "exhausted" in str(excinfo.value)

    async def test_no_provider_requires_consent_without_data_consent(self) -> None:
        resolved = await resolve_agent_model_binding(_context())
        assert resolved.binding["require_data_consent"] is True
        assert "data_consent" not in resolved.binding
        assert "data_operation_scope" not in resolved.binding

    async def test_provider_none_requires_consent(self) -> None:
        async def _none(_context: LeafExecutionContext) -> None:
            return None

        resolved = await resolve_agent_model_binding(_context(), data_consent_provider=_none)
        assert resolved.binding["require_data_consent"] is True
        assert "data_consent" not in resolved.binding

    async def test_provider_payload_freezes_consent_and_operation_scope(self) -> None:
        payload = _consent_payload(_binding())

        async def _provide(_context: LeafExecutionContext) -> dict[str, Any]:
            return payload

        context = _context()
        resolved = await resolve_agent_model_binding(context, data_consent_provider=_provide)
        assert "require_data_consent" not in resolved.binding
        assert resolved.binding["data_consent"] == payload
        assert resolved.binding["data_operation_scope"] == {
            "execution_id": "execution-1",
            "round_id": "round-1",
            "node_id": "n1",
        }

    async def test_missing_key_fails_closed(self) -> None:
        payload = _consent_payload(_binding())
        payload.pop("consent_id")

        async def _provide(_context: LeafExecutionContext) -> dict[str, Any]:
            return payload

        with pytest.raises(ValueError) as excinfo:
            await resolve_agent_model_binding(_context(), data_consent_provider=_provide)
        assert "consent_id" in str(excinfo.value)

    async def test_extra_attempt_id_fails_closed(self) -> None:
        payload = _consent_payload(_binding())
        payload["attempt_id"] = "att-1"

        async def _provide(_context: LeafExecutionContext) -> dict[str, Any]:
            return payload

        with pytest.raises(ValueError) as excinfo:
            await resolve_agent_model_binding(_context(), data_consent_provider=_provide)
        assert "attempt_id" in str(excinfo.value)

    async def test_dirty_digest_fails_closed(self) -> None:
        payload = _consent_payload(_binding())
        payload["source_scope_digest"] = "0" * 64

        async def _provide(_context: LeafExecutionContext) -> dict[str, Any]:
            return payload

        with pytest.raises(ValueError) as excinfo:
            await resolve_agent_model_binding(_context(), data_consent_provider=_provide)
        assert "source_scope_digest" in str(excinfo.value)

    def test_default_wiring_carries_provider(self) -> None:
        wiring = default_leaf_runtime()
        assert isinstance(wiring, LeafRuntimeWiring)
        assert wiring.data_consent_provider is resolve_leaf_data_consent


class TestLeafBudgetClock:
    """3-1：叶预算时钟吸收人答等待，且不接受臆造补偿值（R21）。"""

    async def test_budget_overrides_deadline_and_absorbs_waits(self) -> None:
        now = asyncio.get_running_loop().time()
        clock = LeafBudgetClock(now + 5.0)
        binding = LeafModelBinding(
            executor=cast(Any, object()),
            snapshot=_SNAPSHOT,
            binding={},
            deadline=now + 5.0,
            budget=clock,
        )

        assert 0 < require_leaf_turn_timeout(binding) <= 5.0
        clock.extend(30.0)
        assert require_leaf_turn_timeout(binding) > 30.0
        assert clock.deadline == pytest.approx(now + 35.0)

    def test_extend_rejects_unverifiable_seconds(self) -> None:
        clock = LeafBudgetClock(1_000.0)
        for bad in (0.0, -1.0, float("nan"), float("inf"), True):
            with pytest.raises(ValueError) as exc_info:
                clock.extend(bad)
            assert "finite positive number of seconds" in str(exc_info.value)
        assert clock.deadline == 1_000.0

    async def test_exhausted_budget_fails_even_with_future_deadline(self) -> None:
        """携带时钟时以时钟为准：时钟耗尽即零外发，不回望陈旧 ``deadline``。"""

        clock = LeafBudgetClock(asyncio.get_running_loop().time() - 1.0)
        binding = LeafModelBinding(
            executor=cast(Any, object()),
            snapshot=_SNAPSHOT,
            binding={},
            deadline=asyncio.get_running_loop().time() + 60.0,
            budget=clock,
        )
        with pytest.raises(LeafDeadlineExhaustedError) as exc_info:
            require_leaf_turn_timeout(binding)
        assert "deadline exhausted" in str(exc_info.value)

    async def test_current_budget_extension_is_scoped_to_leaf_run(self) -> None:
        clock = LeafBudgetClock(asyncio.get_running_loop().time() + 5.0)
        before = clock.deadline

        extend_current_leaf_budget(10.0)  # 未进入叶运行上下文：无操作
        assert clock.deadline == before

        with set_current_leaf_budget(clock):
            extend_current_leaf_budget(10.0)
            extend_current_leaf_budget(0.0)  # 零等待不补偿
        assert clock.deadline == pytest.approx(before + 10.0)
        extend_current_leaf_budget(10.0)  # 退出上下文后不再生效
        assert clock.deadline == pytest.approx(before + 10.0)


class TestLeafBudgetWrapUp:
    """BUG-01：剩余期限进入收尾余量时把本次请求变成最后一次（抢救 partial）。"""

    def _binding(self, *, remaining: float) -> tuple[LeafModelBinding, LeafBudgetClock]:
        now = asyncio.get_running_loop().time()
        clock = LeafBudgetClock(now + remaining)
        return (
            LeafModelBinding(
                executor=cast(Any, object()),
                snapshot=_SNAPSHOT,
                binding={},
                deadline=now + remaining,
                budget=clock,
            ),
            clock,
        )

    def _request_context(self, *, function_tools: list[Any], output_tools: list[Any]) -> Any:
        from pydantic_ai.messages import ModelRequest, UserPromptPart
        from pydantic_ai.models import ModelRequestContext, ModelRequestParameters

        return ModelRequestContext(
            model=cast(Any, object()),
            messages=[ModelRequest(parts=[UserPromptPart(content="hi")])],
            model_settings={"cache": True},
            model_request_parameters=ModelRequestParameters(
                function_tools=list(function_tools), output_tools=list(output_tools)
            ),
        )

    async def test_wraps_up_when_remaining_enters_margin(self) -> None:
        from pydantic_ai.settings import ToolOrOutput
        from pydantic_ai_harness.wrap_up_at_limits import WrapUpPart

        binding, _clock = self._binding(remaining=5.0)
        capability = LeafBudgetWrapUp(binding=binding, margin_seconds=6.0)
        enqueued: list[Any] = []
        ctx = SimpleNamespace(enqueue=lambda *parts, **_kwargs: enqueued.extend(parts))
        request_context = self._request_context(function_tools=[object()], output_tools=[object()])

        updated = await capability.before_model_request(cast(Any, ctx), request_context)

        assert len(enqueued) == 1
        assert isinstance(enqueued[0], WrapUpPart)
        assert enqueued[0].limit == "timeout"
        # 保留输出工具（结构化成果仍能交出），函数工具全部禁用。
        settings = updated.model_settings or {}
        assert settings.get("tool_choice") == ToolOrOutput(function_tools=[])
        assert settings.get("cache") is True

    async def test_human_wait_extension_defers_wrap_up(self) -> None:
        """审批/人答等待顺延预算后，同一余量内不再误触发收尾。"""

        binding, clock = self._binding(remaining=5.0)
        capability = LeafBudgetWrapUp(binding=binding, margin_seconds=6.0)
        enqueued: list[Any] = []
        ctx = SimpleNamespace(enqueue=lambda *parts, **_kwargs: enqueued.extend(parts))
        request_context = self._request_context(function_tools=[object()], output_tools=[object()])

        clock.extend(30.0)
        updated = await capability.before_model_request(cast(Any, ctx), request_context)

        assert enqueued == []
        assert updated is request_context

    async def test_text_output_without_output_tools_uses_none_choice(self) -> None:
        binding, _clock = self._binding(remaining=1.0)
        capability = LeafBudgetWrapUp(binding=binding, margin_seconds=6.0)
        enqueued: list[Any] = []
        ctx = SimpleNamespace(enqueue=lambda *parts, **_kwargs: enqueued.extend(parts))
        request_context = self._request_context(function_tools=[object()], output_tools=[])

        updated = await capability.before_model_request(cast(Any, ctx), request_context)

        assert len(enqueued) == 1
        assert (updated.model_settings or {}).get("tool_choice") == "none"

    async def test_no_function_tools_never_wraps_up(self) -> None:
        """无函数工具时不得把完整成果误标 partial。"""

        binding, _clock = self._binding(remaining=1.0)
        capability = LeafBudgetWrapUp(binding=binding, margin_seconds=6.0)
        enqueued: list[Any] = []
        ctx = SimpleNamespace(enqueue=lambda *parts, **_kwargs: enqueued.extend(parts))
        request_context = self._request_context(function_tools=[], output_tools=[object()])

        updated = await capability.before_model_request(cast(Any, ctx), request_context)

        assert enqueued == []
        assert updated is request_context

    async def test_provider_resume_turn_is_not_wrapped_up(self) -> None:
        """provider-resume 回合以挂起响应结尾：此时不能把请求标成「最后一次」。"""

        from pydantic_ai.messages import ModelResponse, TextPart

        binding, _clock = self._binding(remaining=1.0)
        capability = LeafBudgetWrapUp(binding=binding, margin_seconds=6.0)
        enqueued: list[Any] = []
        ctx = SimpleNamespace(enqueue=lambda *parts, **_kwargs: enqueued.extend(parts))
        request_context = self._request_context(function_tools=[object()], output_tools=[object()])
        resumed = dataclasses.replace(
            request_context, messages=[*request_context.messages, ModelResponse(parts=[TextPart(content="...")])]
        )

        updated = await capability.before_model_request(cast(Any, ctx), resumed)

        assert enqueued == []
        assert updated is resumed

    async def test_ordering_places_wrap_up_inside_compactions(self) -> None:
        """与原生 ``WrapUpAtLimits`` 同序：先压缩计费，再判断是否最后一次请求。

        LIVE-04：只在 ``compact_history`` 运行的摘要类压缩不再参与请求前排序。
        """

        from pydantic_ai_harness.compaction import CompactOnRequest, FallbackCompaction

        binding, _clock = self._binding(remaining=1.0)
        ordering = LeafBudgetWrapUp(binding=binding, margin_seconds=6.0).get_ordering()

        assert ordering.wrapped_by == [FallbackCompaction, CompactOnRequest]

    async def test_workflow_code_defers_decision_to_durable_step(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """LIVE-04：workflow 代码内不裸读活体时钟，判定经 durable step 固化。"""

        from pydantic_ai_harness.wrap_up_at_limits import WrapUpPart

        from services.agent_service import leaf_runtime

        calls: list[tuple[float, float]] = []

        async def _fake_step(deadline: float, margin_seconds: float) -> bool:
            calls.append((deadline, margin_seconds))
            return True

        monkeypatch.setattr(leaf_runtime, "_in_workflow_code", lambda: True)
        monkeypatch.setattr(leaf_runtime, "_check_leaf_budget_wrap_up_step", _fake_step)
        binding, _clock = self._binding(remaining=5.0)
        capability = LeafBudgetWrapUp(binding=binding, margin_seconds=6.0)
        enqueued: list[Any] = []
        ctx = SimpleNamespace(enqueue=lambda *parts, **_kwargs: enqueued.extend(parts))
        request_context = self._request_context(function_tools=[object()], output_tools=[object()])

        await capability.before_model_request(cast(Any, ctx), request_context)

        # 纯 float 入参（PORTABLE 可序列化），由录制值决定是否收尾。
        assert calls == [(binding.deadline, 6.0)]
        assert len(enqueued) == 1
        assert isinstance(enqueued[0], WrapUpPart)

    async def test_durable_step_reads_clock_and_exhausted_deadline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """step 体：有时钟以时钟为准；期限已耗尽/不可核验一律不收尾。"""

        from services.agent_service import leaf_runtime

        clock = LeafBudgetClock(asyncio.get_running_loop().time() + 1.0)
        with set_current_leaf_budget(clock):
            assert await leaf_runtime._check_leaf_budget_wrap_up_step(0.0, 5.0) is True
            assert await leaf_runtime._check_leaf_budget_wrap_up_step(0.0, 0.5) is False
        # 无时钟：按绑定期限判断；deadline=0 属不可核验 → False。
        assert await leaf_runtime._check_leaf_budget_wrap_up_step(0.0, 5.0) is False
        future = asyncio.get_running_loop().time() + 60.0
        assert await leaf_runtime._check_leaf_budget_wrap_up_step(future, 5.0) is False

    async def test_unverifiable_deadline_leaves_request_untouched(self) -> None:
        """期限不可核验时不在此兜底：模型桥按同一事实零外发失败（R21）。"""

        binding = LeafModelBinding(
            executor=cast(Any, object()), snapshot=_SNAPSHOT, binding={}, deadline=0.0, budget=None
        )
        capability = LeafBudgetWrapUp(binding=binding, margin_seconds=6.0)
        enqueued: list[Any] = []
        ctx = SimpleNamespace(enqueue=lambda *parts, **_kwargs: enqueued.extend(parts))
        request_context = self._request_context(function_tools=[object()], output_tools=[object()])

        updated = await capability.before_model_request(cast(Any, ctx), request_context)

        assert enqueued == []
        assert updated is request_context

    async def test_rejects_invalid_margin(self) -> None:
        binding, _clock = self._binding(remaining=5.0)
        for bad in (-1.0, float("nan"), float("inf"), True, "6"):
            with pytest.raises(ValueError) as exc_info:
                LeafBudgetWrapUp(binding=binding, margin_seconds=cast(Any, bad))
            assert "margin_seconds" in str(exc_info.value)


class TestResolveLeafDataConsent:
    async def test_no_authority_returns_none(self) -> None:
        dao = _FakeDao(authority=None)
        assert await resolve_leaf_data_consent(_context(), dao=dao) is None

    async def test_assembles_fifteen_key_context_from_authority(self) -> None:
        binding = _binding(revision=2)
        dao = _FakeDao(authority=_Authority(binding, revision=2))
        context = _context()
        payload = await resolve_leaf_data_consent(context, dao=dao)
        assert payload is not None
        expected_operation_id = derive_model_call_id(leaf_call_identity(context), 0)
        assert payload["operation_id"] == expected_operation_id
        assert payload["consent_id"] == "dec-1"
        assert payload["expected_consent_revision"] == 2
        assert payload["owner_epoch"] == 3
        assert payload["run_epoch"] == 2
        assert payload["user_scope"] == "user-1"
        assert "attempt_id" not in payload

    async def test_scope_mismatch_fails_closed(self) -> None:
        dao = _FakeDao(authority=_Authority(_binding(execution_id="other-exec")))
        with pytest.raises(ValueError) as excinfo:
            await resolve_leaf_data_consent(_context(), dao=dao)
        assert "scope does not match" in str(excinfo.value)

    async def test_pending_authority_is_not_a_dispatchable_consent(self) -> None:
        dao = _FakeDao(authority=_Authority(_binding(state=DataConsentState.PENDING)))
        assert await resolve_leaf_data_consent(_context(), dao=dao) is None

    async def test_expired_approved_authority_is_not_dispatchable(self) -> None:
        dao = _FakeDao(authority=_Authority(_binding(expires_at="2020-01-01T00:00:00.000000Z")))
        assert await resolve_leaf_data_consent(_context(), dao=dao) is None

    async def test_approved_without_expiry_is_not_dispatchable(self) -> None:
        dao = _FakeDao(authority=_Authority(_binding(expires_at=None)))
        assert await resolve_leaf_data_consent(_context(), dao=dao) is None

    async def test_prior_round_approved_consent_is_not_reused(self) -> None:
        """D08-10/M19：重试轮不得复用旧轮批准——旧轮绑定会被 ``claim_data_consent``
        以 ``operation_scope_mismatch`` 拒收（重试叶必然死循环失败）。"""

        prior = _binding(consent_id="dec-prior", round_id="round-0", revision=2)
        dao = _FakeDao(authority=None)
        dao.node_authority = _Authority(prior, revision=2)

        assert await resolve_leaf_data_consent(_context(), dao=dao) is None
        assert dao.node_authority_calls == 0

    async def test_expired_prior_round_consent_is_not_reused(self) -> None:
        prior = _binding(consent_id="dec-prior", round_id="round-0", expires_at="2020-01-01T00:00:00.000000Z")
        dao = _FakeDao(authority=None)
        dao.node_authority = _Authority(prior, revision=2)

        assert await resolve_leaf_data_consent(_context(), dao=dao) is None
        assert dao.node_authority_calls == 0

    async def test_revoked_current_round_consent_is_not_replaced_by_prior_round(self) -> None:
        """撤销后重试：当前轮撤销不得回退到旧轮批准（否则外发已撤销的连接/资料）。"""

        revoked = _binding(consent_id="dec-now", state=DataConsentState.REVOKED, revision=3)
        prior = _binding(consent_id="dec-prior", round_id="round-0", revision=2)
        dao = _FakeDao(authority=_Authority(revoked, revision=3))
        dao.node_authority = _Authority(prior, revision=2)

        assert await resolve_leaf_data_consent(_context(), dao=dao) is None
        assert dao.node_authority_calls == 0

    async def test_round_mismatch_authority_fails_closed(self) -> None:
        """同轮读取面若给出其他轮绑定（数据自洽性破坏）→ fail-closed，不复用。"""

        dao = _FakeDao(authority=_Authority(_binding(round_id="round-0")))
        with pytest.raises(ValueError) as excinfo:
            await resolve_leaf_data_consent(_context(), dao=dao)
        assert "scope does not match" in str(excinfo.value)


class _ComparisonDao(_FakeDao):
    """比较路冻结读取面：执行摘要 + 组 manifest（缺省如实返回）。"""

    def __init__(
        self,
        *,
        summary: Any,
        manifest: str | None,
        facts: _Facts | None = None,
        authority: Any | None = None,
    ) -> None:
        super().__init__(facts=facts, authority=authority)
        self.summary = summary
        self.manifest = manifest
        self.manifest_reads = 0

    async def get_execution_snapshot(self, execution_id: str, *, user_scope: str, limit: int = 50) -> Any:
        return SimpleNamespace(execution=self.summary)

    async def read_comparison_manifest(self, *, user_scope: str, group_ref: str) -> str | None:
        self.manifest_reads += 1
        return self.manifest


def _lane_group(
    revision: int = 1,
    *,
    confirm_lane: str = "conn-local",
) -> Any:
    return freeze_comparison_group(
        user_scope="user-1",
        session_id="session-1",
        source_module="ui",
        group_command_id="cmp-1",
        shared=ComparisonSharedInput(text="同一任务", mode=Mode.DISCUSS, purpose=Purpose.CONCEPT),
        lanes=(
            ComparisonLaneSelection(
                connection_id=confirm_lane,
                connection_revision=revision,
                target_fingerprint="fp-1",
                connection_purpose="agent_research",
                scope_version=1,
                display_name="本地连接",
            ),
            ComparisonLaneSelection(
                connection_id="conn-b",
                connection_revision=1,
                target_fingerprint="fp-b",
                connection_purpose="agent_research",
                scope_version=1,
                display_name="备用连接",
            ),
        ),
    )


def _route_snapshot(*candidates: dict[str, Any]) -> ExecutionSnapshot:
    from services.ai_service.scenario_dispatch import build_route_snapshot

    return ExecutionSnapshot(
        snapshot_id="snap-1",
        run_id=None,
        config_revision=1,
        routes=(
            build_route_snapshot(
                {
                    "route_revision": 1,
                    "transient_retries": 0,
                    "fallback_enabled": False,
                    "total_timeout_seconds": 30.0,
                },
                scenario_id="agent_research",
                candidates=candidates,
            ),
        ),
        connections=(),
        business_contract_versions={},
        security_scope_version=1,
        created_at="2026-11-18T00:00:00.000000Z",
    )


def _candidate(connection_id: str, *, fingerprint: str, index: int) -> dict[str, Any]:
    return {
        "candidate_index": index,
        "task_id": "agent_research",
        "connection_id": connection_id,
        "budget_limit_cny": None,
        "budget_policy_snapshot": None,
        "target_fingerprint": fingerprint,
        "purpose": "agent_research",
    }


def _install_dispatch(monkeypatch: pytest.MonkeyPatch, snapshot: ExecutionSnapshot) -> None:
    async def _resolve(_scenario_id: str) -> ScenarioDispatch | None:
        return ScenarioDispatch(
            executor=object(),
            snapshot=snapshot,
            route_revision=1,
            total_timeout_seconds=30.0,
            task_routes={},
        )

    monkeypatch.setattr("services.ai_service.scenario_dispatch.resolve_executor", _resolve)


def _advisor_snapshot(*, declare_advisor: bool = True) -> ExecutionSnapshot:
    """执行快照：主候选 + 会诊候选；路由按需声明 ``advisor_connection_id``。"""

    from services.ai_service.scenario_dispatch import build_route_snapshot

    route: dict[str, Any] = {
        "route_revision": 1,
        "transient_retries": 0,
        "fallback_enabled": False,
        "total_timeout_seconds": 30.0,
    }
    if declare_advisor:
        route["advisor_connection_id"] = "conn-advisor"
    return ExecutionSnapshot(
        snapshot_id="snap-1",
        run_id=None,
        config_revision=1,
        routes=(
            build_route_snapshot(
                route,
                scenario_id="agent_research",
                candidates=(
                    _candidate("conn-local", fingerprint="fp-1", index=0),
                    _candidate("conn-advisor", fingerprint="fp-advisor", index=1),
                ),
            ),
        ),
        connections=(
            {"connection_id": "conn-local", "context_window": 8192},
            {"connection_id": "conn-advisor", "context_window": 128000},
        ),
        business_contract_versions={},
        security_scope_version=1,
        created_at="2026-11-18T00:00:00.000000Z",
    )


def _advisor_evidence_snapshot() -> ExecutionSnapshot:
    """生产形态快照：会诊证据在 ``advisor_candidate``，不在主候选序列中。"""

    from services.ai_service.scenario_dispatch import build_route_snapshot

    route: dict[str, Any] = {
        "route_revision": 1,
        "transient_retries": 0,
        "fallback_enabled": False,
        "total_timeout_seconds": 30.0,
        "advisor_connection_id": "conn-advisor",
    }
    advisor_candidate = {
        "candidate_index": 0,
        "task_id": "agent_research",
        "connection_id": "conn-advisor",
        "budget_limit_cny": None,
        "budget_policy_snapshot": None,
        "target_fingerprint": "fp-advisor",
        "purpose": "agent_research",
    }
    return ExecutionSnapshot(
        snapshot_id="snap-1",
        run_id=None,
        config_revision=1,
        routes=(
            build_route_snapshot(
                route,
                scenario_id="agent_research",
                candidates=(_candidate("conn-local", fingerprint="fp-1", index=0),),
                advisor_candidate=advisor_candidate,
            ),
        ),
        connections=(
            {"connection_id": "conn-local", "context_window": 8192},
            {"connection_id": "conn-advisor", "context_window": 128000},
        ),
        business_contract_versions={},
        security_scope_version=1,
        created_at="2026-11-18T00:00:00.000000Z",
    )


def _lane_provider(group: Any):
    parameters = require_lane_parameters(group, group.lanes[0].lane_ref)

    async def _provide(_context: LeafExecutionContext) -> FrozenLaneBinding:
        return FrozenLaneBinding(group_ref=group.group_ref, lane_ref=parameters.lane_ref, parameters=parameters)

    return _provide


class TestComparisonLaneBinding:
    @pytest.mark.asyncio
    async def test_lane_pins_frozen_connection_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        group = _lane_group()
        _install_dispatch(
            monkeypatch,
            _route_snapshot(
                _candidate("conn-other", fingerprint="fp-other", index=0),
                _candidate("conn-local", fingerprint="fp-1", index=1),
            ),
        )
        payload = _consent_payload(_binding(connection_id="conn-local"))

        async def _provide(_context: LeafExecutionContext) -> dict[str, Any]:
            return payload

        resolved = await resolve_agent_model_binding(
            _context(),
            data_consent_provider=_provide,
            lane_freeze_provider=_lane_provider(group),
        )

        (route,) = resolved.snapshot.routes
        (candidate,) = route["candidates"]
        assert candidate["connection_id"] == "conn-local"
        assert candidate["candidate_index"] == 0

    @pytest.mark.asyncio
    async def test_missing_frozen_connection_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        group = _lane_group()
        _install_dispatch(
            monkeypatch,
            _route_snapshot(_candidate("conn-other", fingerprint="fp-other", index=0)),
        )
        payload = _consent_payload(_binding(connection_id="conn-local"))

        async def _provide(_context: LeafExecutionContext) -> dict[str, Any]:
            return payload

        with pytest.raises(RuntimeError) as excinfo:
            await resolve_agent_model_binding(
                _context(),
                data_consent_provider=_provide,
                lane_freeze_provider=_lane_provider(group),
            )
        assert "frozen connection is unavailable" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_consent_connection_mismatch_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        group = _lane_group()
        _install_dispatch(
            monkeypatch,
            _route_snapshot(_candidate("conn-local", fingerprint="fp-1", index=0)),
        )
        payload = _consent_payload(_binding(connection_id="conn-other"))

        async def _provide(_context: LeafExecutionContext) -> dict[str, Any]:
            return payload

        with pytest.raises(ValueError) as excinfo:
            await resolve_agent_model_binding(
                _context(),
                data_consent_provider=_provide,
                lane_freeze_provider=_lane_provider(group),
            )
        assert "does not match frozen lane" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_changed_connection_target_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        group = _lane_group()
        _install_dispatch(
            monkeypatch,
            _route_snapshot(_candidate("conn-local", fingerprint="fp-changed", index=0)),
        )
        payload = _consent_payload(_binding(connection_id="conn-local"))

        async def _provide(_context: LeafExecutionContext) -> dict[str, Any]:
            return payload

        with pytest.raises(RuntimeError) as excinfo:
            await resolve_agent_model_binding(
                _context(),
                data_consent_provider=_provide,
                lane_freeze_provider=_lane_provider(group),
            )
        assert "target changed since acceptance" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_lane_without_data_consent_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        group = _lane_group()
        _install_dispatch(
            monkeypatch,
            _route_snapshot(_candidate("conn-local", fingerprint="fp-1", index=0)),
        )

        with pytest.raises(RuntimeError) as excinfo:
            await resolve_agent_model_binding(
                _context(),
                lane_freeze_provider=_lane_provider(group),
            )
        assert "requires a frozen data consent" in str(excinfo.value)


class TestPreferredConnectionSelection:
    """普通叶执行使用受理时冻结的会话/角色模型选择；比较路不被其覆盖。"""

    @pytest.mark.asyncio
    async def test_provider_threads_preferred_connection_to_route(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[str | None] = []

        async def _resolve(_scenario_id: str, *, preferred_connection_id: str | None = None) -> ScenarioDispatch:
            captured.append(preferred_connection_id)
            return _dispatch()

        monkeypatch.setattr("services.ai_service.scenario_dispatch.resolve_executor", _resolve)

        async def _provide(_context: LeafExecutionContext) -> str:
            return "conn-session"

        await resolve_agent_model_binding(_context(), preferred_connection_provider=_provide)

        assert captured == ["conn-session"]

    @pytest.mark.asyncio
    async def test_explicit_connection_wins_over_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[str | None] = []

        async def _resolve(_scenario_id: str, *, preferred_connection_id: str | None = None) -> ScenarioDispatch:
            captured.append(preferred_connection_id)
            return _dispatch()

        monkeypatch.setattr("services.ai_service.scenario_dispatch.resolve_executor", _resolve)
        provider_calls: list[int] = []

        async def _provide(_context: LeafExecutionContext) -> str:
            provider_calls.append(1)
            return "conn-session"

        await resolve_agent_model_binding(
            _context(), preferred_connection_id="conn-explicit", preferred_connection_provider=_provide
        )

        assert captured == ["conn-explicit"]
        assert provider_calls == []

    @pytest.mark.asyncio
    async def test_lane_freeze_ignores_session_preferred_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        group = _lane_group()
        _install_dispatch(
            monkeypatch,
            _route_snapshot(_candidate("conn-local", fingerprint="fp-1", index=0)),
        )
        payload = _consent_payload(_binding(connection_id="conn-local"))

        async def _consent(_context: LeafExecutionContext) -> dict[str, Any]:
            return payload

        provider_calls: list[int] = []

        async def _provide(_context: LeafExecutionContext) -> str:
            provider_calls.append(1)
            return "conn-session"

        resolved = await resolve_agent_model_binding(
            _context(),
            data_consent_provider=_consent,
            lane_freeze_provider=_lane_provider(group),
            preferred_connection_provider=_provide,
        )

        (route,) = resolved.snapshot.routes
        (candidate,) = route["candidates"]
        assert candidate["connection_id"] == "conn-local"
        assert provider_calls == []

    @pytest.mark.asyncio
    async def test_blank_provider_selection_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _provide(_context: LeafExecutionContext) -> str:
            return "   "

        with pytest.raises(ValueError) as excinfo:
            await resolve_agent_model_binding(_context(), preferred_connection_provider=_provide)
        assert "preferred model connection" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_default_wiring_forwards_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[str | None] = []

        async def _resolve(_scenario_id: str, *, preferred_connection_id: str | None = None) -> ScenarioDispatch:
            captured.append(preferred_connection_id)
            return _dispatch()

        monkeypatch.setattr("services.ai_service.scenario_dispatch.resolve_executor", _resolve)
        dao = _ComparisonDao(
            summary=SimpleNamespace(comparison_group_ref=None, comparison_lane_ref=None), manifest=None
        )

        async def _provide(_context: LeafExecutionContext) -> str:
            return "conn-session"

        wiring = default_leaf_runtime(dao, preferred_connection_provider=_provide)
        await wiring.model_binding(_context())

        assert captured == ["conn-session"]

    def test_default_wiring_forwards_role_catalog(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """D07-05：默认装配把角色目录原文传给叶主体工厂。"""

        captured: dict[str, Any] = {}
        sentinel_runner = SimpleNamespace()

        def _build(_dao: Any, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return sentinel_runner

        monkeypatch.setattr("services.agent_service.leaf_agent.build_leaf_agent_runner", _build)
        catalog = cast(Any, object())

        wiring = default_leaf_runtime(None, role_catalog=catalog)

        assert wiring.agent_runner is sentinel_runner
        assert captured["role_catalog"] is catalog


class TestResolveComparisonLaneFreeze:
    @pytest.mark.asyncio
    async def test_non_comparison_execution_returns_none(self) -> None:
        dao = _ComparisonDao(
            summary=SimpleNamespace(comparison_group_ref=None, comparison_lane_ref=None),
            manifest=None,
        )
        assert await resolve_comparison_lane_freeze(_context(), dao=dao) is None
        assert dao.manifest_reads == 0

    @pytest.mark.asyncio
    async def test_lane_freeze_uses_persisted_group_manifest(self) -> None:
        group = _lane_group()
        lane = group.lanes[0]
        dao = _ComparisonDao(
            summary=SimpleNamespace(comparison_group_ref=group.group_ref, comparison_lane_ref=lane.lane_ref),
            manifest=group.manifest_payload,
        )

        frozen = await resolve_comparison_lane_freeze(_context(), dao=dao)

        assert frozen is not None
        assert frozen.group_ref == group.group_ref
        assert frozen.parameters.connection_id == "conn-local"
        assert frozen.parameters.connection_revision == 1

    @pytest.mark.asyncio
    async def test_missing_group_manifest_fails_closed(self) -> None:
        group = _lane_group()
        lane = group.lanes[0]
        dao = _ComparisonDao(
            summary=SimpleNamespace(comparison_group_ref=group.group_ref, comparison_lane_ref=lane.lane_ref),
            manifest=None,
        )
        with pytest.raises(ValueError) as excinfo:
            await resolve_comparison_lane_freeze(_context(), dao=dao)
        assert "manifest unavailable" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_group_without_lane_ref_fails_closed(self) -> None:
        dao = _ComparisonDao(
            summary=SimpleNamespace(comparison_group_ref="comparison_group_x", comparison_lane_ref=None),
            manifest="{}",
        )
        with pytest.raises(ValueError) as excinfo:
            await resolve_comparison_lane_freeze(_context(), dao=dao)
        assert "missing its lane ref" in str(excinfo.value)


class _CountingExecutor:
    def __init__(self) -> None:
        self.calls = 0

    async def execute_chat_turn(
        self, request: Any, snapshot: Any, *, binding: dict[str, Any], on_event: Any = None
    ) -> str:
        self.calls += 1
        return "ok"


class TestUsageAdmission:
    async def test_model_turn_admitted_before_execution(self) -> None:
        dao = _FakeDao()
        executor = _CountingExecutor()
        counting = AdmissionCountingExecutor(executor, dao=dao, execution_id="execution-1", round_id="round-1")

        assert await counting.execute_chat_turn({}, _SNAPSHOT, binding={}) == "ok"
        assert executor.calls == 1
        assert len(dao.admissions) == 1
        assert dao.admissions[0].model_attempts == 1
        assert dao.admissions[0].user_scope == "user-1"


class TestResolveLeafDataConsentV2:
    async def test_v2_authority_yields_per_connection_consents(self) -> None:
        dao = _FakeDao(authority=_Authority(_advisor_binding()))
        payload = await resolve_leaf_data_consent(_context(), dao=dao)

        assert payload is not None
        consents = payload["connection_consents"]
        assert len(consents) == 2
        assert consents[0]["role"] == "primary"
        assert consents[0]["consent"]["connection_id"] == "conn-local"
        assert "connection_consents" not in consents[0]["consent"]
        assert consents[1]["role"] == "advisor"
        assert consents[1]["consent"]["connection_id"] == "conn-advisor"
        assert consents[1]["consent"]["target_fingerprint"] == "fp-advisor"
        assert consents[1]["consent"]["connection_revision"] == 2
        assert consents[1]["consent"]["security_revision"] == 3
        assert consents[1]["consent"]["credential_version"] == "adv-v1"


class TestAdvisorModelBinding:
    async def test_v2_consent_mounts_advisor_with_pinned_snapshot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_dispatch(monkeypatch, _advisor_snapshot())
        dao = _FakeDao(authority=_Authority(_advisor_binding()))
        provider = functools.partial(resolve_leaf_data_consent, dao=dao)

        resolved = await resolve_agent_model_binding(_context(), data_consent_provider=provider)

        # 执行器只接收主连接的 15 键上下文（装配专用表被剥离）。
        assert resolved.binding["data_consent"]["connection_id"] == "conn-local"
        assert "connection_consents" not in resolved.binding["data_consent"]
        advisor = resolved.advisor
        assert advisor is not None
        assert advisor.binding["data_consent"]["connection_id"] == "conn-advisor"
        assert advisor.binding["data_consent"]["target_fingerprint"] == "fp-advisor"
        assert advisor.binding["data_operation_scope"] == resolved.binding["data_operation_scope"]
        assert advisor.deadline == resolved.deadline
        assert advisor.executor is resolved.executor
        (route,) = advisor.snapshot.routes
        (candidate,) = route["candidates"]
        assert candidate["connection_id"] == "conn-advisor"
        assert candidate["candidate_index"] == 0

    async def test_advisor_evidence_outside_primary_sequence_mounts_advisor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """生产形态：会诊证据不在主候选序列，仍能收窄并挂载 Advisor。"""
        _install_dispatch(monkeypatch, _advisor_evidence_snapshot())
        dao = _FakeDao(authority=_Authority(_advisor_binding()))
        provider = functools.partial(resolve_leaf_data_consent, dao=dao)

        resolved = await resolve_agent_model_binding(_context(), data_consent_provider=provider)

        assert resolved.binding["data_consent"]["connection_id"] == "conn-local"
        advisor = resolved.advisor
        assert advisor is not None
        assert advisor.binding["data_consent"]["connection_id"] == "conn-advisor"
        (route,) = advisor.snapshot.routes
        (candidate,) = route["candidates"]
        assert candidate["connection_id"] == "conn-advisor"

    async def test_undeclared_advisor_route_does_not_mount(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_dispatch(monkeypatch, _advisor_snapshot(declare_advisor=False))
        dao = _FakeDao(authority=_Authority(_advisor_binding()))
        provider = functools.partial(resolve_leaf_data_consent, dao=dao)

        resolved = await resolve_agent_model_binding(_context(), data_consent_provider=provider)

        assert resolved.advisor is None

    async def test_v1_consent_has_no_advisor_entry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_dispatch(monkeypatch, _advisor_snapshot())

        async def _provide(_context: LeafExecutionContext) -> dict[str, Any]:
            return _consent_payload(_binding())

        resolved = await resolve_agent_model_binding(_context(), data_consent_provider=_provide)

        assert resolved.advisor is None

    async def test_lane_freeze_suppresses_advisor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_dispatch(monkeypatch, _advisor_snapshot())
        dao = _FakeDao(authority=_Authority(_advisor_binding()))
        provider = functools.partial(resolve_leaf_data_consent, dao=dao)

        resolved = await resolve_agent_model_binding(
            _context(),
            data_consent_provider=provider,
            lane_freeze_provider=_lane_provider(_lane_group()),
        )

        assert resolved.advisor is None

    async def test_malformed_connection_consents_fails_closed(self) -> None:
        primary = _consent_payload(_binding())
        malformed_primary = {**primary, "connection_id": "other-conn"}
        payload = {**primary, "connection_consents": ({"role": "primary", "consent": malformed_primary},)}

        async def _provide(_context: LeafExecutionContext) -> dict[str, Any]:
            return payload

        with pytest.raises(ValueError) as excinfo:
            await resolve_agent_model_binding(_context(), data_consent_provider=_provide)
        assert "primary connection_consents" in str(excinfo.value)

    async def test_duplicate_connection_consents_fails_closed(self) -> None:
        primary = _consent_payload(_binding())
        advisor = {**primary, "connection_id": "conn-advisor"}
        duplicate = (
            {"role": "primary", "consent": primary},
            {"role": "advisor", "consent": advisor},
            {"role": "advisor", "consent": dict(advisor)},
        )
        payload = {**primary, "connection_consents": duplicate}

        async def _provide(_context: LeafExecutionContext) -> dict[str, Any]:
            return payload

        with pytest.raises(ValueError) as excinfo:
            await resolve_agent_model_binding(_context(), data_consent_provider=_provide)
        assert "must be unique" in str(excinfo.value)

    async def test_unknown_connection_consents_key_fails_closed(self) -> None:
        payload = _consent_payload(_binding())
        payload["unexpected"] = "x"

        async def _provide(_context: LeafExecutionContext) -> dict[str, Any]:
            return payload

        with pytest.raises(ValueError) as excinfo:
            await resolve_agent_model_binding(_context(), data_consent_provider=_provide)
        assert "unexpected" in str(excinfo.value)


class TestActualInputBinder:
    async def test_binds_round_and_freezes_leaf_identities(self) -> None:
        dao = _FakeDao()
        round_id = derive_round_id(user_scope="user-1", execution_id="execution-1", workflow_id="wf-1")
        dao.bind_receipt = SimpleNamespace(round_id=round_id, input_revision=1)
        binder = build_actual_input_binder(dao)
        request = {
            "user_scope": "user-1",
            "session_id": "session-1",
            "execution_id": "execution-1",
            "round_id": round_id,
            "plan_digest": "b" * 64,
            "workflow_id": "wf-1",
            "workflow_code_version": "1.0.0",
            "run_epoch": 1,
            "expected_input_revision": 1,
            "frozen_manifest": "{}",
            "actual_input": "{}",
            "input_digests": {"n1": "1" * 64},
        }

        wire = await binder(request)

        assert wire["input_revision"] == 1
        assert wire["owner_epoch"] == 3
        assert wire["leaves"][0]["node_id"] == "n1"
        assert dao.bind_requests[0].node_id == "n1"

    async def test_rejects_round_identity_mismatch(self) -> None:
        dao = _FakeDao()
        binder = build_actual_input_binder(dao)
        request = {
            "user_scope": "user-1",
            "session_id": "session-1",
            "execution_id": "execution-1",
            "round_id": "round-other",
            "plan_digest": "b" * 64,
            "workflow_id": "wf-1",
            "workflow_code_version": "1.0.0",
            "run_epoch": 1,
            "expected_input_revision": 1,
            "frozen_manifest": "{}",
            "actual_input": "{}",
            "input_digests": {"n1": "1" * 64},
        }
        with pytest.raises(ValueError) as excinfo:
            await binder(request)
        assert "round identity" in str(excinfo.value)
        assert dao.bind_requests == []


class TestLeafTicketGate:
    async def test_claim_and_release_use_dao_resources(self) -> None:
        dao = _FakeDao()
        gate = DaoLeafTicketGate(dao)

        lease = await gate.claim(execution_id="execution-1", round_id="round-1", node_id="n1")
        assert lease is not None
        assert lease.slot_id == leaf_ticket_slot_id("execution-1", "round-1", "n1")
        assert lease.user_scope == "user-1"
        assert dao.claim_requests[0].slot_kind.value == "leaf"

        await gate.release(lease, exit_verified=False)
        assert dao.release_requests[0].exit_verified is False
        assert dao.release_requests[0].slot_id == lease.slot_id


class TestInstallLeafRuntime:
    async def test_default_wiring_injects_stream_publisher(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """F-02：默认装配把叶公开事件发布到会话流通道（携带出的会话 id 决定分发）。"""

        from services.agent_service import leaf_agent as leaf_agent_module

        captured: dict[str, Any] = {}

        def _fake_build(_dao: Any, **kwargs: Any) -> Any:
            captured.update(kwargs)

            async def _runner(*_args: Any, **_kwargs: Any) -> Any:  # pragma: no cover - 仅装配断言
                raise AssertionError("runner not invoked")

            return _runner

        monkeypatch.setattr(leaf_agent_module, "build_leaf_agent_runner", _fake_build)
        hub = SessionStreamHub()
        subscription = hub.subscribe("session-1")
        default_leaf_runtime(None, stream_hub=hub)

        publisher = captured["on_event"]
        assert callable(publisher)
        publisher(
            leaf_agent_module.LeafStreamEvent(
                kind="text_delta",
                sequence=1,
                text_delta="叶分片",
                session_id="session-1",
                execution_id="execution-1",
                node_id="n1",
            )
        )

        event = await asyncio.wait_for(subscription.get(), timeout=0.2)
        assert event is not None
        assert event.text_delta == "叶分片"
        assert event.session_id == "session-1"
        assert event.execution_id == "execution-1"
        assert event.node_id == "n1"
        assert event.source == "leaf"


class TestLeafRunnerDataConsentApplication:
    async def test_requires_consent_applies_then_fails_without_outbound(self) -> None:
        """F-06-2b：无有效许可 → 先创建/复用 pending，再以稳定码失败（零外发）。"""

        produced: list[LeafModelBinding] = []
        agent_calls: list[int] = []

        async def _model_binding(_context: LeafExecutionContext) -> LeafModelBinding:
            return LeafModelBinding(
                executor=cast(Any, object()),
                snapshot=_SNAPSHOT,
                binding={"require_data_consent": True},
                deadline=0.0,
            )

        async def _agent_runner(*_args: Any) -> Any:  # pragma: no cover - 断言不被调用
            agent_calls.append(1)
            raise AssertionError("leaf agent must not run without data consent")

        async def _producer(_context: LeafExecutionContext, resolved: LeafModelBinding) -> None:
            produced.append(resolved)

        runner = build_leaf_runner(
            model_binding=_model_binding,
            agent_runner=_agent_runner,
            data_consent_producer=_producer,
        )
        outcome = await runner(_context())

        assert outcome.state == "failed"
        assert outcome.error_code == LEAF_DATA_CONSENT_REQUIRED
        assert len(produced) == 1
        assert agent_calls == []

    async def test_round_two_retry_opens_fresh_approval_before_outbound(self) -> None:
        """D08-10：Round1 批准失败后 Round2 重试须重新进入待批（不复用旧轮批准）。"""

        prior = _binding(consent_id="dec-prior", round_id="round-0", revision=2)
        dao = _FakeDao(authority=None)
        dao.node_authority = _Authority(prior, revision=2)
        produced: list[LeafModelBinding] = []
        agent_calls: list[int] = []

        async def _model_binding(context: LeafExecutionContext) -> LeafModelBinding:
            return await resolve_agent_model_binding(
                context,
                data_consent_provider=functools.partial(resolve_leaf_data_consent, dao=dao),
            )

        async def _agent_runner(*_args: Any) -> Any:  # pragma: no cover - 断言不被调用
            agent_calls.append(1)
            raise AssertionError("leaf agent must not run before round-2 approval")

        async def _producer(_context: LeafExecutionContext, resolved: LeafModelBinding) -> None:
            produced.append(resolved)

        runner = build_leaf_runner(
            model_binding=_model_binding,
            agent_runner=_agent_runner,
            data_consent_producer=_producer,
        )
        outcome = await runner(_context(round_id="round-2"))

        assert outcome.state == "failed"
        assert outcome.error_code == LEAF_DATA_CONSENT_REQUIRED
        assert len(produced) == 1
        assert produced[0].binding["require_data_consent"] is True
        assert "data_consent" not in produced[0].binding
        assert agent_calls == []
        assert dao.node_authority_calls == 0

    async def test_missing_producer_still_fails_closed(self) -> None:
        async def _model_binding(_context: LeafExecutionContext) -> LeafModelBinding:
            return LeafModelBinding(
                executor=cast(Any, object()),
                snapshot=_SNAPSHOT,
                binding={"require_data_consent": True},
                deadline=0.0,
            )

        async def _agent_runner(*_args: Any) -> Any:  # pragma: no cover - 断言不被调用
            raise AssertionError("leaf agent must not run without data consent")

        runner = build_leaf_runner(model_binding=_model_binding, agent_runner=_agent_runner)
        outcome = await runner(_context())

        assert outcome.error_code == LEAF_DATA_CONSENT_REQUIRED

    async def test_consent_present_runs_agent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        called: list[int] = []

        async def _model_binding(_context: LeafExecutionContext) -> LeafModelBinding:
            return LeafModelBinding(
                executor=cast(Any, object()),
                snapshot=_SNAPSHOT,
                binding={"data_consent": {"consent_id": "dec-1"}},
                deadline=0.0,
            )

        async def _agent_runner(*_args: Any) -> Any:
            called.append(1)
            return NodeOutcome(node_id="n1", state="complete")

        def _fake_gateway(_context: Any, _resolved: Any, *, dao: Any = None) -> Any:
            return object()

        monkeypatch.setattr("services.agent_service.leaf_runtime.build_gateway_model", _fake_gateway)
        runner = build_leaf_runner(model_binding=_model_binding, agent_runner=_agent_runner)
        outcome = await runner(_context())

        assert outcome.state == "complete"
        assert called == [1]

    async def test_pending_consent_waits_then_resumes_after_approval(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """运行期许可漂移：pending 挂起 → 批准唤醒 → 重新核权后继续（不再要求重试）。"""

        approved = False
        resolutions: list[int] = []

        async def _model_binding(_context: LeafExecutionContext) -> LeafModelBinding:
            resolutions.append(1)
            if approved:
                return LeafModelBinding(
                    executor=cast(Any, object()),
                    snapshot=_SNAPSHOT,
                    binding={"data_consent": {"consent_id": "dec-1"}},
                    deadline=0.0,
                )
            return LeafModelBinding(
                executor=cast(Any, object()),
                snapshot=_SNAPSHOT,
                binding={"require_data_consent": True},
                deadline=0.0,
            )

        async def _producer(_context: LeafExecutionContext, _resolved: LeafModelBinding) -> DataConsentBinding:
            return _binding(state=DataConsentState.PENDING)

        async def _approve_later() -> None:
            nonlocal approved
            await asyncio.sleep(0.05)
            approved = True
            for _ in range(200):
                if await resume_data_consent_wait("dec-1", approved=True):
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("data consent waiter was never registered")

        async def _agent_runner(*_args: Any) -> Any:
            return NodeOutcome(node_id="n1", state="complete")

        def _fake_gateway(_context: Any, _resolved: Any, *, dao: Any = None) -> Any:
            return object()

        monkeypatch.setattr("services.agent_service.leaf_runtime.build_gateway_model", _fake_gateway)
        approver = asyncio.create_task(_approve_later())
        runner = build_leaf_runner(
            model_binding=_model_binding,
            agent_runner=_agent_runner,
            data_consent_producer=_producer,
        )
        outcome = await asyncio.wait_for(runner(_context()), timeout=5)
        await approver

        assert outcome.state == "complete"
        assert len(resolutions) == 2, "批准后必须重新解析绑定，不自认已授权"

    async def test_pending_consent_denied_fails_without_outbound(self) -> None:
        resolutions: list[int] = []

        async def _model_binding(_context: LeafExecutionContext) -> LeafModelBinding:
            resolutions.append(1)
            return LeafModelBinding(
                executor=cast(Any, object()),
                snapshot=_SNAPSHOT,
                binding={"require_data_consent": True},
                deadline=0.0,
            )

        async def _producer(_context: LeafExecutionContext, _resolved: LeafModelBinding) -> DataConsentBinding:
            return _binding(state=DataConsentState.PENDING)

        async def _deny_later() -> None:
            await asyncio.sleep(0.05)
            for _ in range(200):
                if await resume_data_consent_wait("dec-1", approved=False):
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("data consent waiter was never registered")

        async def _agent_runner(*_args: Any) -> Any:  # pragma: no cover - 断言不被调用
            raise AssertionError("leaf agent must not run when consent is denied")

        denier = asyncio.create_task(_deny_later())
        runner = build_leaf_runner(
            model_binding=_model_binding,
            agent_runner=_agent_runner,
            data_consent_producer=_producer,
        )
        outcome = await asyncio.wait_for(runner(_context()), timeout=5)
        await denier

        assert outcome.state == "failed"
        assert outcome.error_code == LEAF_DATA_CONSENT_REQUIRED
        assert resolutions == [1]

    async def test_wait_for_data_consent_approval_times_out_as_not_approved(self) -> None:
        from services.agent_service.data_consent import wait_for_data_consent_approval

        approved = await wait_for_data_consent_approval("dec-never", timeout=timedelta(milliseconds=10))

        assert approved is False

    def test_install_registers_binder_and_ticket_gate(self) -> None:
        dao = _FakeDao()
        ActualInputBinderRegistry._reset_singleton()
        LeafTicketGateRegistry._reset_singleton()
        wiring = default_leaf_runtime(dao)
        assert callable(wiring.actual_input_binder)
        assert isinstance(wiring.leaf_ticket_gate, DaoLeafTicketGate)
        try:
            install_leaf_runtime(wiring)
            assert ActualInputBinderRegistry.require() is wiring.actual_input_binder
            assert LeafTicketGateRegistry.require() is wiring.leaf_ticket_gate
        finally:
            ActualInputBinderRegistry._reset_singleton()
            LeafTicketGateRegistry._reset_singleton()


class TestLeafRunnerBudgetClock:
    """3-1：runner 为叶运行建预算时钟，并让会诊连接共享同一时钟。"""

    async def test_runner_attaches_shared_budget_clock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        now = asyncio.get_running_loop().time()
        advisor = LeafModelBinding(
            executor=cast(Any, object()),
            snapshot=_SNAPSHOT,
            binding={},
            deadline=now + 30.0,
        )
        seen: list[LeafModelBinding] = []

        async def _model_binding(_context: LeafExecutionContext) -> LeafModelBinding:
            return LeafModelBinding(
                executor=cast(Any, object()),
                snapshot=_SNAPSHOT,
                binding={"data_consent": {"consent_id": "dec-1"}},
                deadline=now + 30.0,
                advisor=advisor,
            )

        async def _agent_runner(_model: Any, _context: Any, resolved: LeafModelBinding) -> NodeOutcome:
            seen.append(resolved)
            return NodeOutcome(node_id="n1", state="complete")

        def _fake_gateway(_context: Any, _resolved: Any, *, dao: Any = None) -> Any:
            return object()

        monkeypatch.setattr("services.agent_service.leaf_runtime.build_gateway_model", _fake_gateway)
        runner = build_leaf_runner(model_binding=_model_binding, agent_runner=_agent_runner)

        outcome = await runner(_context())

        assert outcome.state == "complete"
        budget = seen[0].budget
        assert isinstance(budget, LeafBudgetClock)
        assert budget.deadline == pytest.approx(now + 30.0)
        assert seen[0].advisor is not None
        assert seen[0].advisor.budget is budget, "会诊连接必须共享同一预算时钟（否则等待顺延对会诊无效）"


class TestActualInputBinderValidation:
    """绑定请求字段/回执校验：任一不符即抛 ValueError，父零叶派发（不伪造轮次）。"""

    @staticmethod
    def _request(**overrides: Any) -> dict[str, Any]:
        round_id = derive_round_id(user_scope="user-1", execution_id="execution-1", workflow_id="wf-1")
        request: dict[str, Any] = {
            "user_scope": "user-1",
            "session_id": "session-1",
            "execution_id": "execution-1",
            "round_id": round_id,
            "plan_digest": "b" * 64,
            "workflow_id": "wf-1",
            "workflow_code_version": "1.0.0",
            "run_epoch": 1,
            "expected_input_revision": 1,
            "frozen_manifest": "{}",
            "actual_input": "{}",
            "input_digests": {"n1": "1" * 64},
        }
        request.update(overrides)
        return request

    async def test_rejects_non_text_scope_field(self) -> None:
        binder = build_actual_input_binder(_FakeDao())
        with pytest.raises(ValueError, match="user_scope"):
            await binder(self._request(user_scope=""))

    async def test_rejects_bool_run_epoch(self) -> None:
        binder = build_actual_input_binder(_FakeDao())
        with pytest.raises(ValueError, match="run_epoch"):
            await binder(self._request(run_epoch=True))

    async def test_rejects_zero_expected_input_revision(self) -> None:
        binder = build_actual_input_binder(_FakeDao())
        with pytest.raises(ValueError, match="expected_input_revision"):
            await binder(self._request(expected_input_revision=0))

    async def test_rejects_empty_input_digests(self) -> None:
        binder = build_actual_input_binder(_FakeDao())
        with pytest.raises(ValueError, match="input_digests"):
            await binder(self._request(input_digests={}))

    async def test_rejects_receipt_round_mismatch(self) -> None:
        dao = _FakeDao()
        dao.bind_receipt = SimpleNamespace(round_id="round-other", input_revision=1)
        binder = build_actual_input_binder(dao)
        with pytest.raises(ValueError, match="bound round id"):
            await binder(self._request())

    async def test_rejects_receipt_revision_mismatch(self) -> None:
        dao = _FakeDao()
        round_id = derive_round_id(user_scope="user-1", execution_id="execution-1", workflow_id="wf-1")
        dao.bind_receipt = SimpleNamespace(round_id=round_id, input_revision=2)
        binder = build_actual_input_binder(dao)
        with pytest.raises(ValueError, match="bound input revision"):
            await binder(self._request())

    async def test_rejects_dispatch_facts_revision_mismatch(self) -> None:
        dao = _FakeDao(facts=_Facts(input_revision=9))
        round_id = derive_round_id(user_scope="user-1", execution_id="execution-1", workflow_id="wf-1")
        dao.bind_receipt = SimpleNamespace(round_id=round_id, input_revision=1)
        binder = build_actual_input_binder(dao)
        with pytest.raises(ValueError, match="leaf dispatch facts"):
            await binder(self._request())


class TestLeafBudgetWrapUpValidation:
    def test_blank_prompt_rejected(self) -> None:
        from services.agent_service.leaf_runtime import LeafBudgetWrapUp

        with pytest.raises(ValueError, match="prompt must be non-empty"):
            LeafBudgetWrapUp(binding=_binding(), margin_seconds=1.0, prompt="   ")

    def test_negative_margin_rejected(self) -> None:
        from services.agent_service.leaf_runtime import LeafBudgetWrapUp

        with pytest.raises(ValueError, match="margin_seconds"):
            LeafBudgetWrapUp(binding=_binding(), margin_seconds=-1.0)
