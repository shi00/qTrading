"""叶边界生产装配（I65）：窗口解析 + 执行模式空工具集 + 宿主已接线事实。

- 窗口缺省取 ``agent_research`` 首候选连接的 ``context_window``；传入真实授权连接
  时取该连接，并把其余候选窗口一并交给边界取最严者；路由/候选/连接/窗口任一缺失或
  非法 → ``None``（由能力拒绝放行，不猜默认窗口，R21）；
- 窗口未知时 ``evaluate_research_boundary`` 明确返回 ``window_unknown``；
- 叶边界为模型输出预留 ``OUTPUT_RESERVE_TOKENS``（输入+预留与窗口比较）；
- ``BOUNDARY_HOST_WIRED`` 如实为 ``True``（生产消费方 = ``leaf_agent``）。
"""

from __future__ import annotations

import warnings
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic_ai.models.test import TestModel

from core.agent_types import Mode
from core.model_management_types import ExecutionSnapshot
from services.agent_service.capabilities import ResearchAdmissionGuard, evaluate_research_boundary
from services.agent_service.capability_wiring import (
    BOUNDARY_HOST_WIRED,
    build_agent_resilience_capabilities,
    build_compaction_capabilities,
    build_leaf_boundary,
    build_leaf_request_capabilities,
    build_main_turn_capabilities,
    resolve_leaf_context_window,
    resolve_leaf_context_windows,
    resolve_leaf_image_profile,
    resolve_leaf_thinking_policy,
    resolve_leaf_tokenizer_model,
    resolve_prompt_cache_settings,
)
from services.agent_service.leaf_agent import LeafAgentDeps
from services.ai_service.token_budget import OUTPUT_RESERVE_TOKENS

pytestmark = pytest.mark.unit

#: C8 容错护栏的装配位（顺序固定，紧随 C5 ``ToolOutputLimits`` 之后）。
_RESILIENCE_CAPABILITY_NAMES: tuple[str, ...] = (
    "RepairToolArguments",
    "ReportToolErrors",
    "ToolBudgets",
    "DetectLoops",
    "WrapUpAtLimits",
    "ReportRemainingBudget",
    "AnnounceCurrentTime",
    "LabelCrossModelHistory",
    "WarnOnCacheBusts",
)


class TestResilienceWrapUp:
    """K-U02：主回合不按期限提前收尾（截断计划不得当完整落库），叶保留提前收尾。"""

    def test_leaf_wraps_up_before_timeout(self) -> None:
        from pydantic_ai_harness.wrap_up_at_limits import WrapUpAtLimits

        wrap_up = next(item for item in build_agent_resilience_capabilities() if isinstance(item, WrapUpAtLimits))

        assert wrap_up.timeout_margin == 0.0

    def test_main_turn_disables_time_based_wrap_up(self) -> None:
        from pydantic_ai_harness.wrap_up_at_limits import WrapUpAtLimits

        wrap_up = next(
            item
            for item in build_agent_resilience_capabilities(wrap_up_before_timeout=False)
            if isinstance(item, WrapUpAtLimits)
        )

        assert wrap_up.timeout_margin is None

    def test_leaf_wrap_up_margin_comes_from_binding_deadline(self) -> None:
        # ERR-11e：叶按绑定剩余期限给出收尾余量（不固定 0），主回合不适用。
        from pydantic_ai_harness.wrap_up_at_limits import WrapUpAtLimits

        wrap_up = next(
            item
            for item in build_agent_resilience_capabilities(wrap_up_timeout_margin=6.0)
            if isinstance(item, WrapUpAtLimits)
        )

        assert wrap_up.timeout_margin == 6.0


def _snapshot(
    *,
    routes: tuple[Any, ...] | None = None,
    connections: tuple[Any, ...] | None = None,
) -> ExecutionSnapshot:
    return ExecutionSnapshot(
        snapshot_id="snap-1",
        run_id=None,
        config_revision=1,
        routes=routes
        if routes is not None
        else ({"scenario_id": "agent_research", "candidates": ({"connection_id": "conn-1"},)},),
        connections=connections if connections is not None else ({"connection_id": "conn-1", "context_window": 8192},),
        business_contract_versions={},
        security_scope_version=1,
        created_at="2026-11-20T00:00:00.000000Z",
    )


class _Dao:
    def __init__(self) -> None:
        self.calls = 0

    async def read_boundary_source_keys(self, *, user_scope: str, execution_id: str) -> Any:
        self.calls += 1
        return frozenset(), frozenset()


def _deps() -> LeafAgentDeps:
    return LeafAgentDeps(
        user_scope="user-1",
        execution_id="execution-1",
        session_id="session-1",
        round_id="round-1",
        node_id="n1",
    )


class TestResolveLeafContextWindow:
    def test_first_candidate_connection_window(self) -> None:
        assert resolve_leaf_context_window(_snapshot(), scenario_id="agent_research") == 8192

    def test_route_missing_returns_none(self) -> None:
        assert resolve_leaf_context_window(_snapshot(routes=()), scenario_id="agent_research") is None

    def test_connection_missing_returns_none(self) -> None:
        assert resolve_leaf_context_window(_snapshot(connections=()), scenario_id="agent_research") is None

    def test_window_unknown_returns_none(self) -> None:
        snapshot = _snapshot(connections=({"connection_id": "conn-1", "context_window": None},))
        assert resolve_leaf_context_window(snapshot, scenario_id="agent_research") is None

    def test_blank_scenario_id_returns_none(self) -> None:
        assert resolve_leaf_context_window(_snapshot(), scenario_id="") is None


class TestResolvePromptCacheSettings:
    """ERR-05：提示缓存默认无条件开启，连接级 ``disable_prompt_cache`` 显式关闭。"""

    def test_default_enables_cache(self) -> None:
        assert resolve_prompt_cache_settings(_snapshot(), scenario_id="agent_research") == {"cache": True}

    def test_unknown_route_still_enables_cache(self) -> None:
        # 缓存开关不依赖窗口事实：路由缺失不猜窗口，但缓存默认仍生效。
        assert resolve_prompt_cache_settings(_snapshot(routes=()), scenario_id="agent_research") == {"cache": True}

    def test_connection_level_disable_turns_cache_off(self) -> None:
        snapshot = _snapshot(
            connections=({"connection_id": "conn-1", "adapter_options": {"disable_prompt_cache": True}},)
        )

        assert resolve_prompt_cache_settings(snapshot, scenario_id="agent_research") == {}

    def test_explicit_connection_selects_its_switch(self) -> None:
        snapshot = _snapshot(
            routes=(
                {
                    "scenario_id": "agent_research",
                    "candidates": ({"connection_id": "conn-1"}, {"connection_id": "conn-2"}),
                },
            ),
            connections=(
                {"connection_id": "conn-1"},
                {"connection_id": "conn-2", "adapter_options": {"disable_prompt_cache": True}},
            ),
        )

        assert resolve_prompt_cache_settings(snapshot, scenario_id="agent_research", connection_id="conn-2") == {}

    def test_static_settings_carry_no_credential_headers(self) -> None:
        """OPT-06：静态 ``model_settings`` 禁带鉴权头。

        2.84.0 会把持久运行静态设置里的 ``Authorization`` / ``*-key`` / ``*-token`` /
        ``*-secret`` 连同每个模型请求一起记入 durable 历史（R9/R10），并发出
        ``PydanticAIDeprecationWarning``（``UserWarning`` 子类，**不会**被本仓库
        ``error::DeprecationWarning`` 升级为失败），故必须用硬断言守住：静态设置里
        一旦出现凭据头即测试失败，动态租户头只能经 ``resolve_model_settings`` 注入。
        """

        from pydantic_ai._request_settings import credential_header_names, warn_recorded_credential_headers
        from pydantic_ai._warnings import PydanticAIDeprecationWarning

        settings = resolve_prompt_cache_settings(_snapshot(), scenario_id="agent_research")
        assert credential_header_names(cast(Any, settings)) == []
        # 无凭据头时同一判据不告警（不制造假红灯）。
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            warn_recorded_credential_headers(cast(Any, settings))

        # 守护有效性反向证据：静态设置若带上凭据头，判据确实会告警。
        with pytest.warns(PydanticAIDeprecationWarning):
            warn_recorded_credential_headers(cast(Any, {"extra_headers": {"Authorization": "Bearer redacted"}}))


class TestResolveLeafContextWindows:
    def test_authorized_connection_window_with_other_candidates(self) -> None:
        snapshot = _snapshot(
            routes=(
                {
                    "scenario_id": "agent_research",
                    "candidates": ({"connection_id": "conn-1"}, {"connection_id": "conn-2"}),
                },
            ),
            connections=(
                {"connection_id": "conn-1", "context_window": 65_536},
                {"connection_id": "conn-2", "context_window": 8192},
            ),
        )

        window, others = resolve_leaf_context_windows(snapshot, scenario_id="agent_research", connection_id="conn-2")

        assert window == 8192
        assert others == (65_536,)

    def test_authorized_connection_outside_route_is_unknown(self) -> None:
        window, others = resolve_leaf_context_windows(
            _snapshot(), scenario_id="agent_research", connection_id="conn-other"
        )

        assert window is None
        assert others == ()

    async def test_boundary_reserves_output_tokens(self) -> None:
        dao = _Dao()
        boundary = build_leaf_boundary(dao, snapshot=_snapshot(), scenario_id="agent_research")

        policy = await boundary.policy_provider(cast(Any, SimpleNamespace(deps=_deps())))
        assert policy.output_reserve_tokens == OUTPUT_RESERVE_TOKENS
        allowed = 8192 - OUTPUT_RESERVE_TOKENS
        assert evaluate_research_boundary(policy, measured_input_tokens=allowed) is None
        assert evaluate_research_boundary(policy, measured_input_tokens=allowed + 1) == "context_window_exceeded"


class TestResolveLeafTokenizerModel:
    def test_first_candidate_connection_model(self) -> None:
        snapshot = _snapshot(
            connections=({"connection_id": "conn-1", "context_window": 8192, "provider": "openai", "model": "gpt-4o"},)
        )

        assert resolve_leaf_tokenizer_model(snapshot, scenario_id="agent_research") == "openai/gpt-4o"

    def test_authorized_connection_model_selected(self) -> None:
        snapshot = _snapshot(
            routes=(
                {
                    "scenario_id": "agent_research",
                    "candidates": ({"connection_id": "conn-1"}, {"connection_id": "conn-2"}),
                },
            ),
            connections=(
                {"connection_id": "conn-1", "context_window": 65_536, "provider": "openai", "model": "gpt-4o"},
                {"connection_id": "conn-2", "context_window": 8192, "provider": "deepseek", "model": "deepseek-chat"},
            ),
        )

        assert (
            resolve_leaf_tokenizer_model(snapshot, scenario_id="agent_research", connection_id="conn-2")
            == "deepseek/deepseek-chat"
        )

    def test_model_without_provider_used_as_is(self) -> None:
        snapshot = _snapshot(connections=({"connection_id": "conn-1", "context_window": 8192, "model": "gpt-4o"},))

        assert resolve_leaf_tokenizer_model(snapshot, scenario_id="agent_research") == "gpt-4o"

    def test_missing_model_is_unknown(self) -> None:
        assert resolve_leaf_tokenizer_model(_snapshot(), scenario_id="agent_research") is None
        blank = _snapshot(connections=({"connection_id": "conn-1", "context_window": 8192, "model": ""},))
        assert resolve_leaf_tokenizer_model(blank, scenario_id="agent_research") is None

    def test_connection_outside_route_is_unknown(self) -> None:
        assert (
            resolve_leaf_tokenizer_model(
                _snapshot(connections=({"connection_id": "conn-1", "context_window": 8192, "model": "gpt-4o"},)),
                scenario_id="agent_research",
                connection_id="conn-other",
            )
            is None
        )

    def test_blank_scenario_is_unknown(self) -> None:
        assert resolve_leaf_tokenizer_model(_snapshot(), scenario_id="") is None


class TestBuildLeafBoundary:
    async def test_unknown_window_policy_is_denied(self) -> None:
        dao = _Dao()
        boundary = build_leaf_boundary(
            dao,
            snapshot=_snapshot(connections=()),
            scenario_id="agent_research",
        )

        assert isinstance(boundary, ResearchAdmissionGuard)
        policy = await boundary.policy_provider(cast(Any, SimpleNamespace(deps=_deps())))
        assert policy.mode is Mode.EXECUTE
        assert policy.allowed_tool_names == frozenset()
        assert policy.context_window_tokens is None
        assert evaluate_research_boundary(policy, measured_input_tokens=10) == "window_unknown"

    async def test_known_window_policy_allows_under_limit(self) -> None:
        dao = _Dao()
        boundary = build_leaf_boundary(dao, snapshot=_snapshot(), scenario_id="agent_research")

        policy = await boundary.policy_provider(cast(Any, SimpleNamespace(deps=_deps())))
        assert policy.context_window_tokens == 8192
        assert evaluate_research_boundary(policy, measured_input_tokens=10) is None
        assert dao.calls == 1

    async def test_policy_carries_frozen_connection_model(self) -> None:
        dao = _Dao()
        snapshot = _snapshot(
            connections=(
                {"connection_id": "conn-1", "context_window": 8192, "provider": "deepseek", "model": "deepseek-chat"},
            )
        )
        boundary = build_leaf_boundary(dao, snapshot=snapshot, scenario_id="agent_research")

        policy = await boundary.policy_provider(cast(Any, SimpleNamespace(deps=_deps())))
        # 计数按冻结连接实际模型，而非叶模型桥的固定别名。
        assert policy.tokenizer_model == "deepseek/deepseek-chat"

    def test_boundary_host_is_wired(self) -> None:
        assert BOUNDARY_HOST_WIRED is True


class TestBuildLeafRequestCapabilities:
    """S3：严格按 2.77.0 钩子序装配原生能力（窗口未知不猜默认窗口）。"""

    def test_known_window_assembles_full_native_stack(self) -> None:
        from pydantic_ai.models.test import TestModel

        capabilities = build_leaf_request_capabilities(
            _Dao(), snapshot=_snapshot(), scenario_id="agent_research", model=TestModel()
        )
        names = [type(capability).__name__ for capability in capabilities]

        assert names[0] == "ResearchAdmissionGuard"
        assert "PrepareTools" in names
        assert "PruneToolResults" in names
        assert {
            "FileUnderstanding",
            "TieredCompaction",
            "ClampOversizedMessages",
            "CompactOnRequest",
            "CompactionThreshold",
            "ManualInContextCompaction",
            "ContextWindowGate",
        } <= set(names)

    def test_tool_output_limits_uses_bounded_leaf_store(self) -> None:
        """C5：溢出仓为单叶有界内存实现，阈值 / 预览 / 截断回落均显式。"""

        from pydantic_ai.models.test import TestModel
        from pydantic_ai_harness.tool_output_limits import Spill, ToolOutputLimits, Truncate

        from services.agent_service.overflow_store import LeafOverflowStore

        capabilities = build_leaf_request_capabilities(
            _Dao(), snapshot=_snapshot(), scenario_id="agent_research", model=TestModel()
        )
        limits = next(capability for capability in capabilities if isinstance(capability, ToolOutputLimits))

        assert isinstance(limits.store, LeafOverflowStore)
        assert len(limits.bands) == 1
        band = limits.bands[0]
        assert band.over == 8192
        assert isinstance(band.action, Spill)
        assert band.action.preview_chars == 8000
        assert isinstance(band.action.then, Truncate)

    def test_unknown_window_skips_compaction_and_window_gate(self) -> None:
        from pydantic_ai.models.test import TestModel

        capabilities = build_leaf_request_capabilities(
            _Dao(), snapshot=_snapshot(connections=()), scenario_id="agent_research", model=TestModel()
        )

        assert [type(capability).__name__ for capability in capabilities] == [
            "ResearchAdmissionGuard",
            "PrepareTools",
            "PruneToolResults",
            "ToolOutputLimits",
            "ConvertFiles",
            *_RESILIENCE_CAPABILITY_NAMES,
        ]

    def test_capabilities_sort_to_declared_hook_order(self) -> None:
        """按 SDK 实际排序校验钩子序（不仅断言 get_ordering 字段）。"""
        from pydantic_ai.capabilities._ordering import sort_capabilities
        from pydantic_ai.models.test import TestModel

        capabilities = build_leaf_request_capabilities(
            _Dao(), snapshot=_snapshot(), scenario_id="agent_research", model=TestModel()
        )

        names = [type(capability).__name__ for capability in sort_capabilities(list(capabilities))]

        assert names[0] == "ResearchAdmissionGuard"
        # 手动压缩必须先于分层链被询问（ERR-02：会话自身模型 + 热缓存前缀）。
        assert names.index("ManualInContextCompaction") < names.index("TieredCompaction")
        assert "OverflowCompactionBridge" not in names
        assert names.index("FileUnderstanding") < names.index("ContextWindowGate")

    def test_upstream_free_gains_sit_on_live_paths(self) -> None:
        """上游免费增益回归：四项修复必须落在我们真实装配的压缩路径上。

        这些增益是上游 2.82.0/2.84.0 的零成本修复，本仓不写包装类，但必须证明
        对应策略确实在我们挂载的阶梯里（否则收益不生效）：
        #2 ``DeduplicateFileReads`` 非字符串键安全忽略、#1/#4
        ``SummarizingCompaction`` 增量保留用户需求与最新系统提示、#3
        ``InContextCompaction`` 提前计入 token 限额（``ManualInContextCompaction`` 为其子类）。
        """
        from pydantic_ai.models.test import TestModel
        from pydantic_ai_harness.compaction import (
            DeduplicateFileReads,
            FallbackCompaction,
            InContextCompaction,
            SummarizingCompaction,
        )

        from services.agent_service.capability_wiring import ManualInContextCompaction

        capabilities = build_leaf_request_capabilities(
            _Dao(), snapshot=_snapshot(), scenario_id="agent_research", model=TestModel()
        )
        tiered = cast(Any, next(c for c in capabilities if type(c).__name__ == "TieredCompaction"))
        tiers = tuple(tiered.tiers)

        assert any(isinstance(tier, DeduplicateFileReads) for tier in tiers)
        fallback = next(tier for tier in tiers if isinstance(tier, FallbackCompaction))
        assert any(isinstance(strategy, SummarizingCompaction) for strategy in fallback.fallback_chain)
        manual = next(c for c in capabilities if isinstance(c, ManualInContextCompaction))
        assert isinstance(manual, InContextCompaction)

    def test_custom_research_summary_config_reaches_compaction(self) -> None:
        from pydantic_ai.models.test import TestModel

        from services.agent_service.capabilities import SummaryRequestWindowGuard

        prompt = "自定义摘要模板\n\n<messages>\n{messages}\n</messages>"
        capabilities = build_leaf_request_capabilities(
            _Dao(),
            snapshot=_snapshot(),
            scenario_id="agent_research",
            model=TestModel(),
            summary_keep_messages=9,
            summary_prompt=prompt,
        )
        tiered = cast(
            Any, next(capability for capability in capabilities if type(capability).__name__ == "TieredCompaction")
        )
        fallback = cast(Any, next(tier for tier in tiered.tiers if type(tier).__name__ == "FallbackCompaction"))
        summarizer = cast(
            Any,
            next(
                strategy for strategy in fallback.fallback_chain if type(strategy).__name__ == "SummarizingCompaction"
            ),
        )

        assert summarizer.summary_prompt == prompt
        assert summarizer.keep_messages == 9
        guards = [item for item in summarizer.summarization_capabilities if isinstance(item, SummaryRequestWindowGuard)]
        assert len(guards) == 1
        assert guards[0].window_tokens == 8192

    def test_leaf_summary_requests_are_durable_steps(self) -> None:
        """ADR-0022：摘要 Agent 独立运行，必须显式注入 DBOSDurability 才成为 durable step。

        外层叶能力不会到达摘要 Agent；分层压缩链的摘要层必须带持久执行能力，
        崩溃重放才读已记录摘要而非重复调用摘要模型。
        """

        from pydantic_ai.durable_exec.dbos import DBOSDurability
        from pydantic_ai.models.test import TestModel

        capabilities = build_leaf_request_capabilities(
            _Dao(), snapshot=_snapshot(), scenario_id="agent_research", model=TestModel()
        )
        tiered = cast(
            Any, next(capability for capability in capabilities if type(capability).__name__ == "TieredCompaction")
        )
        fallback = cast(Any, next(tier for tier in tiered.tiers if type(tier).__name__ == "FallbackCompaction"))
        summarizer = cast(
            Any,
            next(
                strategy for strategy in fallback.fallback_chain if type(strategy).__name__ == "SummarizingCompaction"
            ),
        )

        chain_durable = [item for item in summarizer.summarization_capabilities if isinstance(item, DBOSDurability)]
        assert len(chain_durable) == 1
        assert chain_durable[0].name == "leaf_compaction_summary"
        # OPT-02：摘要模型 step 可抢占（恢复时直接重做，不重复计费旧调用）。
        assert chain_durable[0]._model_step_config == {"preemptible": True}  # pyright: ignore[reportPrivateUsage]  # 只读取装配事实

    def test_summarizing_tier_falls_back_to_sliding_window(self) -> None:
        """C-3：摘要层失败（fallback_on）时降级滑窗，不裸抛炸毁整轮。"""
        from pydantic_ai.models.test import TestModel

        capabilities = build_leaf_request_capabilities(
            _Dao(), snapshot=_snapshot(), scenario_id="agent_research", model=TestModel()
        )
        tiered = cast(
            Any, next(capability for capability in capabilities if type(capability).__name__ == "TieredCompaction")
        )

        assert [type(tier).__name__ for tier in tiered.tiers] == [
            "DeduplicateFileReads",
            "ClearToolResults",
            "FallbackCompaction",
        ]
        assert [type(strategy).__name__ for strategy in tiered.tiers[-1].fallback_chain] == [
            "SummarizingCompaction",
            "SlidingWindowCompaction",
        ]
        # ERR-07：2.80.0 摘要请求提前计入 WrapUpAtLimits，预算将尽会抛
        # UsageLimitExceeded；默认三元组不含它，必须显式加入才会降级滑窗。
        from pydantic_ai.exceptions import UsageLimitExceeded

        assert UsageLimitExceeded in tiered.tiers[-1].fallback_on

    def test_compact_on_request_uses_fallback_chain(self) -> None:
        """C-3：模型主动请求压缩时同样经兜底链，摘要失败降级滑窗。

        2.81.0 起 ``CompactOnRequest`` 不再持有压缩策略（构造位置参数已移除），
        它只负责发出 ``model_requested`` 压缩请求；真正的压缩链仍是叶栈内唯一的
        四级 ``TieredCompaction``（其末级为摘要→滑窗兜底）。
        """
        from pydantic_ai_harness.compaction import CompactOnRequest, TieredCompaction
        from pydantic_ai.models.test import TestModel

        capabilities = build_leaf_request_capabilities(
            _Dao(), snapshot=_snapshot(), scenario_id="agent_research", model=TestModel()
        )
        on_request = next(capability for capability in capabilities if type(capability).__name__ == "CompactOnRequest")
        assert isinstance(on_request, CompactOnRequest)
        assert not hasattr(on_request, "strategy")

        tiered = next(capability for capability in capabilities if isinstance(capability, TieredCompaction))
        fallback = tiered.tiers[-1]
        assert [type(strategy).__name__ for strategy in fallback.fallback_chain] == [
            "SummarizingCompaction",
            "SlidingWindowCompaction",
        ]

    def test_leaf_compaction_keeps_sliding_window_fallback(self) -> None:
        """K-S03：摘要层失败须回退到滑窗（``FallbackCompaction`` 兜底链）。"""

        from pydantic_ai.exceptions import UnexpectedModelBehavior
        from pydantic_ai.models.test import TestModel

        capabilities = build_leaf_request_capabilities(
            _Dao(), snapshot=_snapshot(), scenario_id="agent_research", model=TestModel()
        )
        tiered = cast(
            Any, next(capability for capability in capabilities if type(capability).__name__ == "TieredCompaction")
        )
        fallback = cast(Any, next(tier for tier in tiered.tiers if type(tier).__name__ == "FallbackCompaction"))
        strategy_names = [type(strategy).__name__ for strategy in fallback.fallback_chain]

        assert strategy_names.index("SummarizingCompaction") < strategy_names.index("SlidingWindowCompaction")
        assert UnexpectedModelBehavior in fallback.fallback_on

    def test_invalid_custom_prompt_falls_back_to_default(self) -> None:
        from pydantic_ai.models.test import TestModel

        from core.prompt_base import RESEARCH_SUMMARY_PROMPT_DEFAULT

        capabilities = build_leaf_request_capabilities(
            _Dao(),
            snapshot=_snapshot(),
            scenario_id="agent_research",
            model=TestModel(),
            summary_prompt="missing placeholder",
        )
        tiered = cast(
            Any, next(capability for capability in capabilities if type(capability).__name__ == "TieredCompaction")
        )
        fallback = cast(Any, next(tier for tier in tiered.tiers if type(tier).__name__ == "FallbackCompaction"))
        summarizer = cast(
            Any,
            next(
                strategy for strategy in fallback.fallback_chain if type(strategy).__name__ == "SummarizingCompaction"
            ),
        )

        assert summarizer.summary_prompt == RESEARCH_SUMMARY_PROMPT_DEFAULT

    def test_summary_disabled_keeps_only_file_understanding_and_gate(self) -> None:
        from pydantic_ai.models.test import TestModel

        capabilities = build_leaf_request_capabilities(
            _Dao(),
            snapshot=_snapshot(),
            scenario_id="agent_research",
            model=TestModel(),
            summary_enabled=False,
        )

        assert [type(capability).__name__ for capability in capabilities] == [
            "ResearchAdmissionGuard",
            "PrepareTools",
            "PruneToolResults",
            "ToolOutputLimits",
            "ConvertFiles",
            *_RESILIENCE_CAPABILITY_NAMES,
            "FileUnderstanding",
            "ContextWindowGate",
        ]

    def test_thinking_policy_attaches_native_thinking(self) -> None:
        from pydantic_ai.capabilities import Thinking
        from pydantic_ai.models.test import TestModel

        capabilities = build_leaf_request_capabilities(
            _Dao(),
            snapshot=_snapshot(),
            scenario_id="agent_research",
            model=TestModel(),
            thinking_policy={"effort": "high", "summary": True},
        )
        thinking = next(item for item in capabilities if isinstance(item, Thinking))
        assert thinking.effort == "high"
        assert thinking.summary is True

    def test_no_thinking_policy_attaches_no_thinking(self) -> None:
        from pydantic_ai.capabilities import Thinking
        from pydantic_ai.models.test import TestModel
        from pydantic_ai_harness.adaptive_reasoning import AdaptiveReasoning

        capabilities = build_leaf_request_capabilities(
            _Dao(), snapshot=_snapshot(), scenario_id="agent_research", model=TestModel()
        )
        assert not any(isinstance(item, Thinking) for item in capabilities)
        assert not any(isinstance(item, AdaptiveReasoning) for item in capabilities)

    def test_thinking_policy_attaches_adaptive_reasoning_after_thinking(self) -> None:
        """方案 §三#3：连接声明思考时挂逐请求档位，且排在 ``Thinking`` 之后（覆盖固定档位）。"""

        from pydantic_ai_harness.adaptive_reasoning import AdaptiveReasoning

        capabilities = build_leaf_request_capabilities(
            _Dao(),
            snapshot=_snapshot(),
            scenario_id="agent_research",
            model=TestModel(),
            thinking_policy={"effort": "high", "summary": True},
        )

        adaptive = [item for item in capabilities if isinstance(item, AdaptiveReasoning)]
        assert len(adaptive) == 1
        assert adaptive[0].deliberate == "high"
        assert adaptive[0].routine == "low"
        names = [type(item).__name__ for item in capabilities]
        assert names.index("AdaptiveReasoning") > names.index("Thinking")

    def test_main_turn_thinking_policy_attaches_adaptive_reasoning(self) -> None:
        """主回合同源装配：思考策略来自冻结连接的 ``thinking`` 字段。"""

        from pydantic_ai_harness.adaptive_reasoning import AdaptiveReasoning

        snapshot = _snapshot(
            connections=(
                {
                    "connection_id": "conn-1",
                    "context_window": 8192,
                    "thinking": {"effort": "high", "summary": True},
                },
            )
        )
        capabilities = build_main_turn_capabilities(snapshot, scenario_id="agent_research", model=TestModel())

        adaptive = [item for item in capabilities if isinstance(item, AdaptiveReasoning)]
        assert len(adaptive) == 1
        assert adaptive[0].deliberate == "high"
        assert adaptive[0].routine == "low"


class TestAdaptiveReasoningComposition:
    """AdaptiveReasoning 只输出 ``thinking``：动态档位与 ``Thinking(thinking_summary=True)`` 叠加。"""

    @staticmethod
    def _settings_for(messages: list[Any]) -> dict[str, Any]:
        from pydantic_ai_harness.adaptive_reasoning import AdaptiveReasoning

        resolve = AdaptiveReasoning(deliberate="high", routine="low").get_model_settings()
        assert resolve is not None
        return cast(dict[str, Any], resolve(SimpleNamespace(messages=messages)))

    def test_new_user_prompt_uses_deliberate_effort(self) -> None:
        from pydantic_ai.messages import ModelRequest, UserPromptPart

        start = self._settings_for([ModelRequest(parts=[UserPromptPart("开始研究")])])
        assert start["thinking"] == "high"
        # 不携带 thinking_summary，合并时不会覆盖 Thinking 挂载的摘要开关。
        assert "thinking_summary" not in start

    def test_successful_tool_result_uses_routine_effort(self) -> None:
        from pydantic_ai.messages import ModelRequest, ToolReturnPart

        settings = self._settings_for(
            [ModelRequest(parts=[ToolReturnPart(tool_name="read_file", content="ok", tool_call_id="c1")])]
        )
        assert settings["thinking"] == "low"
        assert "thinking_summary" not in settings

    def test_failed_tool_result_keeps_deliberate_effort(self) -> None:
        from pydantic_ai.messages import ModelRequest, ToolReturnPart

        settings = self._settings_for(
            [
                ModelRequest(
                    parts=[ToolReturnPart(tool_name="read_file", content="boom", tool_call_id="c1", outcome="failed")]
                )
            ]
        )
        assert settings["thinking"] == "high"


class TestConvertFilesCapability:
    """ConvertFiles：模型不支持的栅格图片逐请求转码，且排在 FileUnderstanding 之前。"""

    def test_leaf_stack_includes_convert_files(self) -> None:
        from pydantic_ai.models.test import TestModel
        from pydantic_ai_harness.convert_files import ConvertFiles

        capabilities = build_leaf_request_capabilities(
            _Dao(), snapshot=_snapshot(), scenario_id="agent_research", model=TestModel()
        )

        assert sum(isinstance(capability, ConvertFiles) for capability in capabilities) == 1

    def test_convert_files_sorts_before_file_understanding(self) -> None:
        from pydantic_ai.capabilities._ordering import sort_capabilities
        from pydantic_ai.models.test import TestModel

        capabilities = build_leaf_request_capabilities(
            _Dao(), snapshot=_snapshot(), scenario_id="agent_research", model=TestModel()
        )
        names = [type(capability).__name__ for capability in sort_capabilities(list(capabilities))]

        # 转换须先于文件理解：可转换的图片不被替换成文本描述。
        assert names.index("ConvertFiles") < names.index("FileUnderstanding")

    def test_main_turn_stack_includes_convert_files(self) -> None:
        from pydantic_ai_harness.convert_files import ConvertFiles

        capabilities = build_main_turn_capabilities(_snapshot(), scenario_id="agent_research", model=TestModel())

        assert sum(isinstance(capability, ConvertFiles) for capability in capabilities) == 1

    def test_converts_unsupported_image_before_model_request(self) -> None:
        """端到端：只读 PNG 的模型收到 BMP 时，请求携带转换后的 PNG（历史保留原图）。"""
        import io

        from PIL import Image
        from pydantic_ai import Agent, BinaryContent
        from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, UserPromptPart
        from pydantic_ai.models.function import AgentInfo, FunctionModel
        from pydantic_ai.profiles import ModelProfile
        from pydantic_ai_harness.convert_files import ConvertFiles

        seen: list[str] = []

        def respond(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            part = messages[0].parts[-1]
            assert isinstance(part, UserPromptPart) and not isinstance(part.content, str)
            image = part.content[1]
            assert isinstance(image, BinaryContent)
            seen.append(image.media_type)
            return ModelResponse(parts=[TextPart("ok")])

        model = FunctionModel(respond, profile=ModelProfile(supported_image_media_types=frozenset({"image/png"})))
        agent: Agent[object, str] = Agent(model, capabilities=[ConvertFiles()])
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8), "red").save(buffer, format="BMP")

        agent.run_sync(["describe", BinaryContent(buffer.getvalue(), media_type="image/bmp")])

        assert seen == ["image/png"]


class TestResolveLeafThinkingPolicy:
    """C6：思考档位仅来自已冻结连接的显式证据，非法/缺失不猜默认档位（R21）。"""

    def test_missing_thinking_key_is_none(self) -> None:
        assert resolve_leaf_thinking_policy(_snapshot(), scenario_id="agent_research") is None

    def test_valid_policy_is_returned(self) -> None:
        snapshot = _snapshot(
            connections=(
                {"connection_id": "conn-1", "context_window": 8192, "thinking": {"effort": "medium", "summary": False}},
            )
        )
        assert resolve_leaf_thinking_policy(snapshot, scenario_id="agent_research") == {
            "effort": "medium",
            "summary": False,
        }

    def test_unknown_keys_are_rejected(self) -> None:
        snapshot = _snapshot(
            connections=({"connection_id": "conn-1", "context_window": 8192, "thinking": {"budget": 1024}},)
        )
        assert resolve_leaf_thinking_policy(snapshot, scenario_id="agent_research") is None

    def test_unsupported_effort_is_rejected(self) -> None:
        snapshot = _snapshot(
            connections=({"connection_id": "conn-1", "context_window": 8192, "thinking": {"effort": "ultra"}},)
        )
        assert resolve_leaf_thinking_policy(snapshot, scenario_id="agent_research") is None

    def test_non_bool_summary_is_rejected(self) -> None:
        snapshot = _snapshot(
            connections=({"connection_id": "conn-1", "context_window": 8192, "thinking": {"summary": "yes"}},)
        )
        assert resolve_leaf_thinking_policy(snapshot, scenario_id="agent_research") is None

    def test_authorized_connection_outside_route_is_none(self) -> None:
        snapshot = _snapshot(
            connections=({"connection_id": "conn-2", "context_window": 8192, "thinking": {"effort": "low"}},)
        )
        assert resolve_leaf_thinking_policy(snapshot, scenario_id="agent_research", connection_id="conn-2") is None


class TestResolveLeafImageProfile:
    """S8 步骤 B：视觉直传仅在冻结连接显式声明证据时放行（R21 未证实不放行）。"""

    def test_missing_evidence_is_not_supported(self) -> None:
        assert resolve_leaf_image_profile(_snapshot(), scenario_id="agent_research") == (False, ())

    def test_non_true_flag_is_not_supported(self) -> None:
        snapshot = _snapshot(
            connections=({"connection_id": "conn-1", "context_window": 8192, "supports_image_input": "yes"},)
        )
        assert resolve_leaf_image_profile(snapshot, scenario_id="agent_research") == (False, ())

    def test_true_flag_defaults_to_png_jpeg_whitelist(self) -> None:
        snapshot = _snapshot(
            connections=({"connection_id": "conn-1", "context_window": 8192, "supports_image_input": True},)
        )
        assert resolve_leaf_image_profile(snapshot, scenario_id="agent_research") == (
            True,
            ("image/png", "image/jpeg"),
        )

    def test_declared_media_types_are_intersected_with_whitelist(self) -> None:
        snapshot = _snapshot(
            connections=(
                {
                    "connection_id": "conn-1",
                    "context_window": 8192,
                    "supports_image_input": True,
                    "supports_image_media_types": ["image/png", "image/webp"],
                },
            )
        )
        assert resolve_leaf_image_profile(snapshot, scenario_id="agent_research") == (True, ("image/png",))


class TestBuildMainTurnCapabilities:
    """ADR-0019：窗口已知时工作日志 + 重置压缩最后一级；窗口未知不挂（R21）。"""

    def test_known_window_attaches_work_log_and_reset_tier(self) -> None:
        from pydantic_ai_harness.compaction import ResetCompaction, TieredCompaction
        from pydantic_ai_harness.work_log import InMemoryWorkLogStore, WorkLog

        capabilities = build_main_turn_capabilities(_snapshot(), scenario_id="agent_research", model=TestModel())

        work_logs = [item for item in capabilities if isinstance(item, WorkLog)]
        assert len(work_logs) == 1
        work_log = work_logs[0]
        # 单回合内存日志：不落盘、不虚构检索路径；回复入日志、思考默认不入。
        assert isinstance(work_log.store, InMemoryWorkLogStore)
        assert work_log.id == "work_log"
        assert work_log.record_text is True
        assert work_log.record_thinking is False

        # ADR-0019 §3：重置只作三级阶梯的最后一级 tier，不单独注册。
        assert not any(isinstance(item, ResetCompaction) for item in capabilities)
        tiered = next(item for item in capabilities if isinstance(item, TieredCompaction))
        assert [type(tier).__name__ for tier in tiered.tiers] == [
            "ClearToolResults",
            "SlidingWindowCompaction",
            "ResetCompaction",
        ]
        reset = tiered.tiers[-1]
        assert isinstance(reset, ResetCompaction)
        # 公告必须指向同一个已注册日志实例，否则会指向没人写入的日志。
        assert reset.work_log is work_log
        assert reset.keep_messages == 2

    def test_unknown_window_skips_work_log_and_reset(self) -> None:
        from pydantic_ai_harness.compaction import InContextCompaction, ResetCompaction, TieredCompaction
        from pydantic_ai_harness.work_log import WorkLog

        capabilities = build_main_turn_capabilities(
            _snapshot(connections=()), scenario_id="agent_research", model=TestModel()
        )

        assert not any(isinstance(item, WorkLog) for item in capabilities)
        assert not any(
            isinstance(item, (TieredCompaction, ResetCompaction, InContextCompaction)) for item in capabilities
        )

    def test_known_window_attaches_compaction_dispatch(self) -> None:
        from pydantic_ai.capabilities import CompactionThreshold
        from pydantic_ai_harness.compaction import InContextCompaction, TieredCompaction

        capabilities = build_main_turn_capabilities(_snapshot(), scenario_id="agent_research", model=TestModel())

        # ADR-0019 §3：阈值显式挂载并绑定三级阶梯；手动压缩走 ManualInContextCompaction。
        thresholds = [item for item in capabilities if isinstance(item, CompactionThreshold)]
        assert len(thresholds) == 1
        assert isinstance(thresholds[0].capability, TieredCompaction)
        assert thresholds[0].fallback is False
        assert sum(isinstance(item, InContextCompaction) for item in capabilities) == 1

    def test_file_understanding_uses_bound_model(self) -> None:
        """ERR-11a：主回合能力栈按已绑定模型挂 FileUnderstanding（先建模型再建栈）。"""
        from pydantic_ai.capabilities import FileUnderstanding

        model = TestModel()
        capabilities = build_main_turn_capabilities(_snapshot(), scenario_id="agent_research", model=model)

        understandings = [item for item in capabilities if isinstance(item, FileUnderstanding)]
        assert len(understandings) == 1
        assert understandings[0].fallback_subagent_model is model


class TestMainTurnCompactionDispatch:
    """ERR-02：主回合 ``compact_history`` 按 reason 分流（自动零模型重置 / 手动原生在上下文压缩）。"""

    @staticmethod
    def _stack(target_tokens: int = 100_000) -> tuple[Any, tuple[Any, ...]]:
        from pydantic_ai_harness.work_log import InMemoryWorkLogStore, WorkLog

        work_log = WorkLog(InMemoryWorkLogStore())
        return work_log, build_compaction_capabilities(mode="main_turn", target_tokens=target_tokens, work_log=work_log)

    @staticmethod
    def _history() -> list[Any]:
        from pydantic_ai.messages import ModelRequest, ModelResponse, SystemPromptPart, TextPart, UserPromptPart

        return [
            ModelRequest(parts=[SystemPromptPart("系统指令"), UserPromptPart("第一轮问题")]),
            ModelResponse(parts=[TextPart("第一轮回答")]),
            ModelRequest(parts=[UserPromptPart("第二轮问题")]),
        ]

    def test_clear_tier_requires_quarter_of_history(self) -> None:
        """OPT-01：主回合三级阶梯与叶分层链的首级清空都要求回收 ≥25% 历史。"""
        from pydantic_ai_harness.compaction import ClearToolResults, TieredCompaction

        _, main_stack = self._stack()
        main_tiered = next(item for item in main_stack if isinstance(item, TieredCompaction))
        assert isinstance(main_tiered.tiers[0], ClearToolResults)
        assert main_tiered.tiers[0].min_clear_fraction == 0.25

        leaf_stack = build_compaction_capabilities(
            mode="leaf",
            target_tokens=100_000,
            summary_keep_messages=2,
            summary_kwargs={
                "summary_prompt": "summarize {messages}",
                "instructions": "be terse",
                "summary_window_tokens": 4096,
                "summary_output_reserve_tokens": OUTPUT_RESERVE_TOKENS,
                "tokenizer_model": None,
                "supports_image_input": False,
            },
        )
        leaf_tiered = next(item for item in leaf_stack if isinstance(item, TieredCompaction))
        assert isinstance(leaf_tiered.tiers[1], ClearToolResults)
        assert leaf_tiered.tiers[1].min_clear_fraction == 0.25

    def test_threshold_clear_declines_when_reclaim_below_fraction(self) -> None:
        """OPT-01 行为面：可回收量不足 25% 时首级清空拒绝，阶梯升级到后续层级。"""
        from pydantic_ai import Agent, CompactionOptions
        from pydantic_ai.messages import (
            ModelRequest,
            ModelResponse,
            SystemPromptPart,
            TextPart,
            ToolCallPart,
            ToolReturnPart,
            UserPromptPart,
        )
        from pydantic_ai.models.function import AgentInfo, FunctionModel

        work_log, stack = self._stack(target_tokens=1)
        seen: list[list[Any]] = []

        def respond(messages: list[Any], _info: AgentInfo) -> ModelResponse:
            seen.append(list(messages))
            return ModelResponse(parts=[TextPart("ok")])

        history = [
            ModelRequest(parts=[SystemPromptPart("系统指令"), UserPromptPart("查一下")]),
            ModelResponse(parts=[ToolCallPart(tool_name="probe", args={}, tool_call_id="c1")]),
            ModelRequest(parts=[ToolReturnPart(tool_name="probe", content="ok", tool_call_id="c1")]),
            # 主体是正文而非工具结果 → 清空旧工具结果只能回收极小比例。
            ModelResponse(parts=[TextPart("长篇正文" * 400)]),
            ModelRequest(parts=[UserPromptPart("继续")]),
        ]
        agent: Agent[Any, str] = Agent(FunctionModel(respond), capabilities=[work_log, *stack])
        result = agent.run_sync("本轮问题", message_history=history, compact=CompactionOptions(reason="threshold"))

        assert [record.handler for record in result.compactions] == ["tiered"]
        # 回收不足 25%：首级清空拒绝（不是 clear），由更贵层级接住。
        assert "clear" not in result.compactions[0].metadata["tiers"]

    def test_threshold_compaction_resets_without_model_call(self) -> None:
        from pydantic_ai import Agent, CompactionOptions
        from pydantic_ai.messages import CompactionPart, ModelResponse, TextPart
        from pydantic_ai.models.function import AgentInfo, FunctionModel

        # 目标极小，保证阶梯一路升级到最后的重置层（阶梯按 cheap→expensive 逐级重测）。
        work_log, stack = self._stack(target_tokens=1)
        seen: list[list[Any]] = []

        def respond(messages: list[Any], _info: AgentInfo) -> ModelResponse:
            seen.append(list(messages))
            return ModelResponse(parts=[TextPart("ok")])

        agent: Agent[Any, str] = Agent(FunctionModel(respond), capabilities=[work_log, *stack])
        result = agent.run_sync(
            "本轮问题", message_history=self._history(), compact=CompactionOptions(reason="threshold")
        )

        # 零模型调用：只有真实回答一次请求，压缩本身不产生模型请求。
        assert len(seen) == 1
        records = result.compactions
        assert [record.handler for record in records] == ["tiered"]
        # 阶梯内部实际跑到重置层（历史无工具结果可清、不足滑窗门槛）。
        assert records[0].metadata["tiers"] == ["reset"]
        sent_parts = [part for message in seen[0] for part in getattr(message, "parts", ())]
        assert any(isinstance(part, CompactionPart) for part in sent_parts)
        # 系统提示保留在最前（框架契约：standing system prompt 必须在压缩边界之前）。
        first = seen[0][0]
        assert getattr(first.parts[0], "content", None) == "系统指令"

    def test_manual_compaction_uses_in_context_model(self) -> None:
        from pydantic_ai import Agent
        from pydantic_ai.messages import CompactionPart, ModelResponse, TextPart
        from pydantic_ai.models.function import AgentInfo, FunctionModel

        work_log, stack = self._stack()
        calls: list[list[Any]] = []

        def respond(messages: list[Any], _info: AgentInfo) -> ModelResponse:
            calls.append(list(messages))
            text = str(getattr(messages[-1].parts[-1], "content", ""))
            if "<compaction>" in text or "compaction record" in text:
                return ModelResponse(
                    parts=[TextPart("<compaction>\n<summary>此前在讨论选股条件。</summary>\n</compaction>")]
                )
            return ModelResponse(parts=[TextPart("ok")])

        agent: Agent[Any, str] = Agent(FunctionModel(respond), capabilities=[work_log, *stack])
        result = agent.run_sync("本轮问题", message_history=self._history(), compact=True)

        # 手动压缩走原生在上下文压缩：先一次压缩请求，再一次真实回答。
        assert len(calls) == 2
        assert [record.handler for record in result.compactions] == ["in_context"]
        summary_parts = [
            part for message in calls[1] for part in getattr(message, "parts", ()) if isinstance(part, CompactionPart)
        ]
        assert summary_parts and "选股条件" in str(summary_parts[0].content)


class TestBuildCompactionCapabilities:
    """C-3.1：压缩栈唯一装配入口按 ``mode`` 产出与既有 builder 等价的栈。"""

    @staticmethod
    def _work_log() -> Any:
        from pydantic_ai_harness.work_log import InMemoryWorkLogStore, WorkLog

        return WorkLog(InMemoryWorkLogStore())

    @staticmethod
    def _leaf_summary_kwargs() -> dict[str, Any]:
        return {
            "summary_prompt": "summarize {messages}",
            "instructions": "be terse",
            "summary_window_tokens": 4096,
            "summary_output_reserve_tokens": OUTPUT_RESERVE_TOKENS,
            "tokenizer_model": None,
            "supports_image_input": False,
        }

    def test_main_turn_tiers_and_compaction_dispatch(self) -> None:
        from pydantic_ai.capabilities import CompactionThreshold
        from pydantic_ai_harness.compaction import InContextCompaction, ResetCompaction, TieredCompaction

        work_log = self._work_log()
        capabilities = build_compaction_capabilities(mode="main_turn", target_tokens=1000, work_log=work_log)

        # ADR-0019 §3：显式阈值（绑定三级阶梯）+ 仅手动压缩的在上下文压缩 + 阶梯本身。
        assert [type(capability).__name__ for capability in capabilities] == [
            "CompactionThreshold",
            "ManualInContextCompaction",
            "TieredCompaction",
        ]
        threshold = capabilities[0]
        assert isinstance(threshold, CompactionThreshold)
        assert threshold.tokens == 1000
        assert threshold.capability is capabilities[2]
        assert threshold.fallback is False
        manual = capabilities[1]
        assert isinstance(manual, InContextCompaction)
        tiered = capabilities[2]
        assert isinstance(tiered, TieredCompaction)
        assert [type(tier).__name__ for tier in tiered.tiers] == [
            "ClearToolResults",
            "SlidingWindowCompaction",
            "ResetCompaction",
        ]
        reset = tiered.tiers[-1]
        assert isinstance(reset, ResetCompaction)
        # 公告必须指向同一个已注册日志实例，否则会指向没人写入的日志。
        assert reset.work_log is work_log
        assert reset.keep_messages == 2

    def test_leaf_wraps_summary_and_keeps_fallback(self) -> None:
        from pydantic_ai_harness.compaction import ClampOversizedMessages, CompactOnRequest, TieredCompaction

        capabilities = build_compaction_capabilities(
            mode="leaf",
            target_tokens=1000,
            summary_keep_messages=6,
            summary_kwargs=self._leaf_summary_kwargs(),
        )

        tiered = next(item for item in capabilities if isinstance(item, TieredCompaction))
        assert [type(tier).__name__ for tier in tiered.tiers] == [
            "DeduplicateFileReads",
            "ClearToolResults",
            "FallbackCompaction",
        ]
        fallback = tiered.tiers[-1]
        assert [type(strategy).__name__ for strategy in fallback.fallback_chain] == [
            "SummarizingCompaction",
            "SlidingWindowCompaction",
        ]
        assert sum(isinstance(item, ClampOversizedMessages) for item in capabilities) == 1
        on_request = next(item for item in capabilities if isinstance(item, CompactOnRequest))
        # 2.81.0：策略不再挂在 CompactOnRequest 上（触发与压缩已解耦）。
        assert not hasattr(on_request, "strategy")
        # 2.81.0：context_overflow 落到同一分层链，手写溢出桥已退役。
        names = [type(item).__name__ for item in capabilities]
        assert "OverflowCompactionBridge" not in names
        assert names.count("ManualInContextCompaction") == 1
        manual = next(item for item in capabilities if type(item).__name__ == "ManualInContextCompaction")
        assert TieredCompaction in manual.get_ordering().wraps

    def test_main_turn_matches_builder_stack(self) -> None:
        from pydantic_ai.capabilities import CompactionThreshold
        from pydantic_ai_harness.compaction import ResetCompaction, TieredCompaction
        from pydantic_ai_harness.work_log import WorkLog

        built = build_main_turn_capabilities(_snapshot(), scenario_id="agent_research", model=TestModel())
        built_tiered = next(item for item in built if isinstance(item, TieredCompaction))
        built_reset = built_tiered.tiers[-1]
        work_log = next(item for item in built if isinstance(item, WorkLog))

        factory_capabilities = build_compaction_capabilities(mode="main_turn", target_tokens=1000, work_log=work_log)
        factory_tiered = next(item for item in factory_capabilities if isinstance(item, TieredCompaction))
        factory_reset = factory_tiered.tiers[-1]

        # 装配点与工厂同源：阶梯形态与重置参数一致，且阈值都 scoped 到该阶梯实例。
        assert isinstance(built_reset, ResetCompaction)
        assert type(factory_reset) is type(built_reset)
        assert factory_reset.keep_messages == built_reset.keep_messages
        assert factory_reset.work_log is built_reset.work_log
        assert [type(tier).__name__ for tier in factory_tiered.tiers] == [
            type(tier).__name__ for tier in built_tiered.tiers
        ]
        factory_threshold = next(item for item in factory_capabilities if isinstance(item, CompactionThreshold))
        assert factory_threshold.capability is factory_tiered

    @pytest.mark.parametrize("bad", [True, False, 0, -1, 1.5, "10", None])
    def test_bad_target_tokens_rejected(self, bad: Any) -> None:
        with pytest.raises(ValueError) as excinfo:
            build_compaction_capabilities(mode="main_turn", target_tokens=cast(Any, bad), work_log=self._work_log())
        assert "target_tokens must be an int >= 1" in str(excinfo.value)

    def test_main_turn_requires_work_log(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            build_compaction_capabilities(mode="main_turn", target_tokens=100)
        assert "requires a WorkLog" in str(excinfo.value)

    def test_leaf_requires_summary_kwargs(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            build_compaction_capabilities(mode="leaf", target_tokens=100)
        assert "requires summary_kwargs" in str(excinfo.value)

    @pytest.mark.parametrize("bad_keep", [True, -1, 1.0, "6"])
    def test_leaf_bad_keep_messages_rejected(self, bad_keep: Any) -> None:
        with pytest.raises(ValueError) as excinfo:
            build_compaction_capabilities(
                mode="leaf",
                target_tokens=100,
                summary_keep_messages=cast(Any, bad_keep),
                summary_kwargs=self._leaf_summary_kwargs(),
            )
        assert "summary_keep_messages must be an int >= 0" in str(excinfo.value)

    def test_unknown_mode_rejected(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            build_compaction_capabilities(mode=cast(Any, "bogus"), target_tokens=100, work_log=self._work_log())
        assert "unknown compaction mode" in str(excinfo.value)


class TestNoToolCapabilityStacks:
    """LIVE-01：``supports_tools=False`` 时主回合/叶均零函数工具（BRK-02）。"""

    def test_main_turn_without_tools_runs_real_agent(self) -> None:
        from pydantic_ai import Agent
        from pydantic_ai.messages import ModelResponse, TextPart
        from pydantic_ai.models.function import AgentInfo, FunctionModel
        from pydantic_ai.profiles import ModelProfile

        def respond(_messages: list[Any], _info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[TextPart("ok")])

        model = FunctionModel(respond, profile=ModelProfile(supports_tools=False, context_window=32768))
        capabilities = build_main_turn_capabilities(
            _snapshot(), scenario_id="agent_research", model=model, supports_tools=False
        )

        names = [type(capability).__name__ for capability in capabilities]
        # 讨论模式纯对话降级：工作日志（search/read_work_log）与重置公告均不挂。
        assert "WorkLog" not in names
        assert "ResetCompaction" not in names
        assert "TieredCompaction" not in names
        # 真实装配并出站一次：若仍注册函数工具，SDK 会抛 ModelFeatureUnsupportedError。
        agent: Agent[Any, str] = Agent(model, output_type=str, capabilities=list(capabilities), defer_model_check=True)
        assert agent.run_sync("在吗").output == "ok"

    def test_compaction_without_tools_keeps_only_sliding_window(self) -> None:
        from pydantic_ai_harness.compaction import SlidingWindowCompaction

        capabilities = build_compaction_capabilities(mode="main_turn", target_tokens=1000, supports_tools=False)

        assert [type(capability).__name__ for capability in capabilities] == [
            "CompactionThreshold",
            "ManualInContextCompaction",
            "SlidingWindowCompaction",
        ]
        assert isinstance(capabilities[-1], SlidingWindowCompaction)


class TestFileReadKey:
    """ERR-08：``DeduplicateFileReads`` 覆盖全部内置只读业务工具。"""

    @staticmethod
    def _call(name: str, **args: Any) -> Any:
        from pydantic_ai.messages import ToolCallPart

        from services.agent_service.capability_wiring import _file_read_key

        return _file_read_key(ToolCallPart(tool_name=name, args=args, tool_call_id="call-1"))

    def test_list_prepared_sources_is_deduplicated(self) -> None:
        assert self._call("list_prepared_sources") == "list_prepared_sources"

    def test_read_prepared_source_key_includes_slice(self) -> None:
        assert (
            self._call("read_prepared_source", source_id="src-1", offset=100, limit=500)
            == "read_prepared_source:src-1:100:500"
        )
        assert self._call("read_prepared_source", source_id="src-1") == "read_prepared_source:src-1:0:4000"

    def test_read_prepared_source_key_matches_tool_clamping(self) -> None:
        # 键必须与工具真实切片一致：offset=max(0,offset)、limit=min(max(1,limit), MAX_READ_CHARS)。
        assert self._call("read_prepared_source", source_id="s", offset=-5) == "read_prepared_source:s:0:4000"
        assert self._call("read_prepared_source", source_id="s", limit=0) == "read_prepared_source:s:0:1"
        assert self._call("read_prepared_source", source_id="s", limit=20000) == "read_prepared_source:s:0:8000"

    @pytest.mark.parametrize(
        "tool_name",
        ["read_scoped_stock_overview", "read_scoped_financials", "read_scoped_news"],
    )
    def test_scoped_tools_key_on_ts_code_and_as_of(self, tool_name: str) -> None:
        assert self._call(tool_name, ts_code="600519.SH", as_of="2026-12-09") == (f"{tool_name}:600519.SH:2026-12-09")

    @pytest.mark.parametrize(
        ("tool_name", "args"),
        [
            ("read_prepared_source", {}),
            ("read_prepared_source", {"source_id": 1}),
            ("read_prepared_source", {"source_id": "s", "offset": "10"}),
            ("read_prepared_source", {"source_id": "s", "limit": True}),
            ("read_scoped_news", {"ts_code": "600519.SH"}),
            ("read_scoped_news", {"ts_code": "", "as_of": "2026-12-09"}),
            ("read_scoped_news", {"ts_code": "600519.SH", "as_of": None}),
        ],
    )
    def test_missing_or_malformed_args_return_none(self, tool_name: str, args: dict[str, Any]) -> None:
        assert self._call(tool_name, **args) is None

    def test_unrecognized_tool_is_not_deduplicated(self) -> None:
        assert self._call("submit_research_report", summary="x") is None
