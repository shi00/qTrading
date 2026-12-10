"""ModelConnectionsViewModel 单元测试（S5 双入口「模型连接」页 ViewModel）。

Mock ``ModelConfigurationService``（DI 注入），不连真实 DB / keyring / 网络。
覆盖（R19）：
- state 冻结 + 容器 tuple + 默认值
- load() 映射快照为行 / 摘要（可执行场景数 / 需处理配置数 / 费用三独立字段）
- 搜索 / 状态过滤 / 三步骤创建（前后切换保留输入）/ 编辑展开相同字段分组
- save() 三态（committed / not_committed / commit_unknown）
- resolve_commit_unknown() 读盘恢复
- revision 冲突保留草稿
- 凭据留空 ≠ 显式清除（不回显已存凭据）
- adapter_kind 条件字段（litellm vs gguf）
- test() 单次测试（专用测试上下文：一次性消费 consent + 直连适配器，F15）
- dispose() 清敏感草稿
- R2 CancelledError 显式传播
- F02 保存回执按草稿编辑版本门控：等待期间编辑形成的 B 保留 dirty / 编辑器
- 保存 CAS 基线：准备期间已提交修订漂移按冲突拒绝、重基后新保存使用新基线、
  A/B 交错时旧草稿不覆盖 B 的已提交配置
"""

import asyncio
from dataclasses import FrozenInstanceError
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import ui.viewmodels.model_connections_view_model as vm_module

from core.model_management_types import (
    AdapterResponse,
    AttemptContext,
    ChatTurnRequest,
    ChatTurnResponse,
    ConfigurationSaveOutcome,
    InferenceRequest,
    ModelConfigurationConflictError,
    ModelManagementSnapshot,
    NormalizedLLMUsage,
    ResolvedConnection,
    SyntheticTestConsent,
    SyntheticTestContext,
    normalize_egress_target,
)
from core.errors import AIProviderParamsRejectedError
from services.ai_service.model_compatibility import ModelCompatibilityService
from ui.viewmodels.model_connections_view_model import (
    ModelConnectionsState,
    ModelConnectionsViewModel,
    UsageCostSummary,
)

pytestmark = pytest.mark.unit


# --- Builders ---


def _snapshot(
    revision: int = 1,
    connections: tuple[dict, ...] = (),
    scenario_routes: tuple[dict, ...] = (),
    security_grants: tuple[dict, ...] = (),
    security_scope_version: int = 1,
) -> ModelManagementSnapshot:
    return ModelManagementSnapshot(
        snapshot_id="snap-1",
        config_revision=revision,
        migration_state="active",
        connections=tuple(MappingProxyType(c) for c in connections),
        scenario_routes=tuple(MappingProxyType(r) for r in scenario_routes),
        usage_policy=MappingProxyType({}),
        security_revision=0,
        security_grants=tuple(MappingProxyType(g) for g in security_grants),
        security_scope_version=security_scope_version,
        created_at="2026-10-19T00:00:00+00:00",
    )


def _conn(
    connection_id: str = "c1",
    name: str = "Conn 1",
    model: str = "gpt-4o",
    adapter_kind: str = "litellm_chat",
    enabled: bool = True,
    provider: str = "openai",
    api_base: str | None = "https://api.openai.com/v1",
    credential_ref: str | None = "keyring:old",
    credential_version: str | None = "v-old",
    capabilities: dict | None = None,
) -> dict:
    return {
        "connection_id": connection_id,
        "name": name,
        "enabled": enabled,
        "adapter_kind": adapter_kind,
        "provider": provider,
        "model": model,
        "api_base": api_base,
        "credential_ref": credential_ref,
        "credential_version": credential_version,
        "adapter_options": {},
        "capabilities": capabilities or {},
        "context_window": 8192,
        "concurrency_limit": 2,
        "billing": {"mode": "usage_only", "pricing_unit": "llm_tokens"},
        "connection_revision": 1,
    }


def _route(
    scenario_id: str = "stock_analysis",
    enabled: bool = True,
    candidates: tuple[str, ...] = ("c1",),
    task_routes: dict | None = None,
) -> dict:
    route = {"scenario_id": scenario_id, "enabled": enabled, "candidates": list(candidates)}
    if task_routes is not None:
        route["task_routes"] = task_routes
    return route


def _make_service(snapshot: ModelManagementSnapshot | None = None) -> MagicMock:
    svc = MagicMock()
    svc.get_snapshot = AsyncMock(return_value=snapshot or _snapshot())
    svc.save_draft = AsyncMock(
        return_value=ConfigurationSaveOutcome(status="committed", current_revision=2, committed_revision=2)
    )
    svc.resolve_save_outcome = AsyncMock(return_value=ConfigurationSaveOutcome(status="committed", current_revision=2))
    svc.prepare_credential_version = AsyncMock(return_value=("keyring:new", "v-new"))
    svc.discard_prepared_credential = AsyncMock()
    svc.is_egress_acknowledged = MagicMock(return_value=True)
    svc.begin_synthetic_test = AsyncMock(
        return_value=SyntheticTestContext(
            test_operation_id="t1",
            invocation_id="i1",
            host_identity="host",
            draft_connection_id="c1",
            draft_connection_revision=1,
            draft_fingerprint="fp",
            task_id="model_connection_test",
            credential_version=None,
            config_revision=1,
        )
    )
    svc.create_synthetic_test_consent = MagicMock(
        return_value=SyntheticTestConsent(
            test_operation_id="t1",
            host_identity="host",
            target_fingerprint="tf",
            draft_fingerprint="fp",
            scope_version=1,
            # 无界期限：许可短 TTL 由被测代码按 _TEST_TIMEOUT_S 裁剪，测试不引入时钟耦合
            deadline=float("inf"),
        )
    )
    svc.consume_synthetic_test_consent = MagicMock(side_effect=lambda consent, **kwargs: consent)
    svc.grant_egress = AsyncMock(return_value=ConfigurationSaveOutcome(status="committed", current_revision=2))
    svc.revoke_egress = AsyncMock(return_value=ConfigurationSaveOutcome(status="committed", current_revision=2))
    return svc


def _make_vm(svc: MagicMock, **kwargs) -> ModelConnectionsViewModel:
    return ModelConnectionsViewModel(svc, **kwargs)


@pytest.fixture
def filled_litellm_draft(vm: ModelConnectionsViewModel) -> ModelConnectionsViewModel:
    vm.start_add()
    vm.update_name("New Conn")
    vm.update_model("gpt-4o")
    vm.update_provider("openai")
    vm.update_api_base("https://api.example.com/v1")
    return vm


@pytest.fixture
def vm() -> ModelConnectionsViewModel:
    return _make_vm(_make_service())


# --- State ---


class TestState:
    def test_initial_state_defaults(self, vm):
        st = vm.state
        assert st.connections == ()
        assert st.search_query == ""
        assert st.status_filter == "all"
        assert st.selected_connection_id is None
        assert st.editor_open is False
        assert st.editor_step == 1
        assert st.validation_errors == ()
        assert st.save_state == "idle"
        assert st.test_state == "idle"
        assert st.commit_unknown_pending is False
        assert st.dirty is False
        assert st.message is None

    def test_state_is_frozen_and_containers_are_tuple(self, vm):
        assert isinstance(vm.state, ModelConnectionsState)
        with pytest.raises(FrozenInstanceError) as exc_info:
            vm.state.search_query = "x"  # type: ignore[misc]
        assert "search_query" in str(exc_info.value)

    def test_summary_cost_fields_default_to_none(self, vm):
        assert vm.state.summary.known_cost_cny is None
        assert vm.state.summary.unknown_cost_count is None
        assert vm.state.summary.unpriced_count is None


# --- Load ---


class TestLoad:
    async def test_load_maps_connections_and_summary(self):
        svc = _make_service(
            _snapshot(
                revision=7,
                connections=(_conn(connection_id="c1"), _conn(connection_id="c2", name="Conn 2")),
                scenario_routes=(_route(), _route(scenario_id="news_risk", enabled=False, candidates=())),
            )
        )
        vm = _make_vm(svc)
        await vm.load()

        st = vm.state
        assert st.config_revision == 7
        assert len(st.connections) == 2
        assert st.connections[0].connection_id == "c1"
        assert st.connections[0].name == "Conn 1"
        assert st.connections[0].adapter_kind == "litellm_chat"
        assert st.connections[0].credential_ref == "keyring:old"
        assert st.connections[0].scenario_ref_count == 1
        assert st.summary.executable_scenarios == 1

    async def test_load_uses_injected_usage_loader(self):
        loader = AsyncMock(
            return_value=UsageCostSummary(known_cost_cny="12.50", unknown_cost_count=3, unpriced_count=2)
        )
        vm = _make_vm(
            _make_service(_snapshot(connections=(_conn(),), scenario_routes=(_route(),))), usage_summary_loader=loader
        )
        await vm.load()

        st = vm.state
        assert st.summary.known_cost_cny == "12.50"
        assert st.summary.unknown_cost_count == 3
        assert st.summary.unpriced_count == 2

    async def test_visible_connections_respects_search_and_filter(self):
        svc = _make_service(
            _snapshot(
                connections=(
                    _conn(connection_id="c1", name="Alpha"),
                    _conn(connection_id="c2", name="Beta", enabled=False),
                )
            )
        )
        vm = _make_vm(svc)
        await vm.load()

        assert len(vm.visible_connections()) == 2
        vm.set_search("alp")
        assert tuple(r.connection_id for r in vm.visible_connections()) == ("c1",)
        vm.set_search("")
        vm.set_status_filter("disabled")
        assert tuple(r.connection_id for r in vm.visible_connections()) == ("c2",)


# --- Scenario ref count (D16-007) ---


class TestScenarioRefCount:
    """引用数口径为「被 N 个场景引用」：场景内主/子任务并集，不重复累计。

    同一连接在同一场景承担主任务与 sentiment 子任务只计一个场景；跨场景逐场景
    累计；原始候选顺序与真实子任务引用不得被重排或删除。
    """

    async def test_same_scene_main_and_sentiment_counts_once(self):
        svc = _make_service(
            _snapshot(
                connections=(_conn("c1"),),
                scenario_routes=(
                    _route(
                        scenario_id="news_annotation",
                        candidates=("c1",),
                        task_routes={"sentiment": {"mode": "dedicated", "candidates": ["c1"]}},
                    ),
                ),
            )
        )
        vm = _make_vm(svc)
        await vm.load()

        assert vm.state.connections[0].scenario_ref_count == 1
        # 原始候选与真实 sentiment 子任务引用原样保留（不重排、不删除）
        assert vm._raw_routes[0]["candidates"] == ["c1"]  # noqa: SLF001
        assert vm._raw_routes[0]["task_routes"]["sentiment"]["candidates"] == ["c1"]  # noqa: SLF001

    async def test_two_scenes_count_two(self):
        svc = _make_service(
            _snapshot(
                connections=(_conn("c1"),),
                scenario_routes=(
                    _route(
                        scenario_id="news_annotation",
                        candidates=("c1",),
                        task_routes={"sentiment": {"mode": "dedicated", "candidates": ["c1"]}},
                    ),
                    _route(scenario_id="stock_analysis", candidates=("c1",)),
                ),
            )
        )
        vm = _make_vm(svc)
        await vm.load()

        assert vm.state.connections[0].scenario_ref_count == 2

    async def test_three_scenes_count_three(self):
        svc = _make_service(
            _snapshot(
                connections=(_conn("c1"),),
                scenario_routes=(
                    _route(
                        scenario_id="news_annotation",
                        candidates=("c1",),
                        task_routes={"sentiment": {"mode": "dedicated", "candidates": ["c1"]}},
                    ),
                    _route(scenario_id="stock_analysis", candidates=("c1",)),
                    _route(scenario_id="news_risk", candidates=("c1",)),
                ),
            )
        )
        vm = _make_vm(svc)
        await vm.load()

        assert vm.state.connections[0].scenario_ref_count == 3

    async def test_multi_candidate_scene_counts_each_connection_once(self):
        svc = _make_service(
            _snapshot(
                connections=(_conn("c1"), _conn("c2")),
                scenario_routes=(
                    _route(
                        scenario_id="news_annotation",
                        candidates=("c1", "c2"),
                        task_routes={"sentiment": {"mode": "dedicated", "candidates": ["c1"]}},
                    ),
                ),
            )
        )
        vm = _make_vm(svc)
        await vm.load()

        assert [r.scenario_ref_count for r in vm.state.connections] == [1, 1]

    async def test_unreferenced_connection_counts_zero(self):
        svc = _make_service(
            _snapshot(
                connections=(_conn("c1"), _conn("c9", name="Unused")),
                scenario_routes=(_route(scenario_id="stock_analysis", candidates=("c1",)),),
            )
        )
        vm = _make_vm(svc)
        await vm.load()

        rows = {r.connection_id: r.scenario_ref_count for r in vm.state.connections}
        assert rows == {"c1": 1, "c9": 0}

    async def test_bundled_and_dedicated_modes_share_same_count(self):
        counts: list[int] = []
        for mode in ("bundled", "dedicated"):
            svc = _make_service(
                _snapshot(
                    connections=(_conn("c1"),),
                    scenario_routes=(
                        _route(
                            scenario_id="news_annotation",
                            candidates=("c1",),
                            task_routes={"sentiment": {"mode": mode, "candidates": ["c1"]}},
                        ),
                    ),
                )
            )
            vm = _make_vm(svc)
            await vm.load()
            counts.append(vm.state.connections[0].scenario_ref_count)

        assert counts == [1, 1]


# --- Editor / steps ---


class TestEditor:
    def test_create_three_steps_preserve_input(self, vm):
        vm.start_add()
        assert vm.state.editor_open is True
        assert vm.state.editor_step == 1

        vm.update_name("Draft")
        vm.set_editor_step(2)
        vm.update_billing_mode("estimate_cost")
        vm.set_editor_step(3)
        vm.set_editor_step(1)

        assert vm.state.editor_step == 1
        assert vm.state.draft.name == "Draft"
        assert vm.state.draft.billing_mode == "estimate_cost"
        assert vm.state.dirty is True

    def test_set_editor_step_clamps(self, vm):
        vm.start_add()
        vm.set_editor_step(9)
        assert vm.state.editor_step == 3
        vm.set_editor_step(0)
        assert vm.state.editor_step == 1

    async def test_edit_expands_same_field_group(self):
        svc = _make_service(_snapshot(connections=(_conn(connection_id="c1", name="Existing"),)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")

        st = vm.state
        assert st.editor_open is True
        assert st.editor_step == 1
        assert st.selected_connection_id == "c1"
        assert st.draft.name == "Existing"
        assert st.draft.model == "gpt-4o"
        assert st.draft.credential_version == "v-old"
        # 凭据不回显
        assert st.draft.credential_api_key == ""


# --- Save three states ---


class TestSave:
    async def test_save_committed_enters_detail(self, vm, filled_litellm_draft):
        await vm.load()
        ok = await vm.save()

        assert ok is True
        st = vm.state
        assert st.save_state == "committed"
        assert st.editor_open is False
        assert st.dirty is False
        assert st.commit_unknown_pending is False

        payload, expected_revision, _operation_id = vm._service.save_draft.await_args.args  # noqa: SLF001
        assert expected_revision == 1
        # save_draft 期望完整 model_management 域，连接草稿合并在 connections 列表内
        assert payload["schema_version"] == 1
        new_conn = next(c for c in payload["connections"] if c["name"] == "New Conn")
        assert new_conn["connection_id"] == st.selected_connection_id
        assert st.message is not None

    async def test_save_payload_excludes_migration_subdomain(self, vm, filled_litellm_draft):
        """F07：迁移子域由 begin/seal/activate 专用命令独占，连接草稿 payload 不携带。"""
        await vm.load()
        await vm.save()

        payload, _revision, _op = vm._service.save_draft.await_args.args  # noqa: SLF001
        assert "migration_state" not in payload
        assert "migration_transition" not in payload

    async def test_save_appends_new_connection_and_preserves_other_domains(self):
        svc = _make_service(
            _snapshot(
                revision=5,
                connections=(_conn(connection_id="c1", name="Existing"),),
                scenario_routes=(_route(candidates=("c1",)),),
            )
        )
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Added")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        await vm.save()

        payload, _revision, _op = svc.save_draft.await_args.args  # noqa: SLF001
        ids = [c["connection_id"] for c in payload["connections"]]
        # 既有连接保留 + 新连接追加，不重复
        assert ids[0] == "c1"
        assert len(ids) == 2
        assert len(set(ids)) == 2
        # 其它已提交域原样带入
        assert payload["scenario_routes"][0]["candidates"] == ["c1"]
        assert payload["config_revision"] == 5

    async def test_save_edit_replaces_existing_connection_in_place(self):
        svc = _make_service(
            _snapshot(connections=(_conn(connection_id="c1", name="Existing"), _conn(connection_id="c2", name="Other")))
        )
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_name("Renamed")
        await vm.save()

        payload, _revision, _op = svc.save_draft.await_args.args  # noqa: SLF001
        ids = [c["connection_id"] for c in payload["connections"]]
        assert ids == ["c1", "c2"]
        renamed = next(c for c in payload["connections"] if c["connection_id"] == "c1")
        assert renamed["name"] == "Renamed"
        # 编辑保留磁盘能力证据等未在草稿内的字段（合并而非替换整条）
        assert "capabilities" in renamed

    async def test_save_not_committed_keeps_draft(self, vm, filled_litellm_draft):
        vm._service.save_draft.return_value = ConfigurationSaveOutcome(status="not_committed", current_revision=1)  # noqa: SLF001
        ok = await vm.save()

        assert ok is False
        st = vm.state
        assert st.save_state == "not_committed"
        assert st.editor_open is True
        assert st.draft.name == "New Conn"

    async def test_save_commit_unknown_flags_pending(self, vm, filled_litellm_draft):
        vm._service.save_draft.return_value = ConfigurationSaveOutcome(status="commit_unknown")  # noqa: SLF001
        ok = await vm.save()

        assert ok is False
        st = vm.state
        assert st.save_state == "commit_unknown"
        assert st.commit_unknown_pending is True
        assert st.draft.name == "New Conn"

    async def test_revision_conflict_keeps_draft_without_overwrite(self, vm, filled_litellm_draft):
        vm._service.save_draft.side_effect = ModelConfigurationConflictError(1, 2)  # noqa: SLF001
        ok = await vm.save()

        assert ok is False
        st = vm.state
        assert st.save_state == "conflict"
        assert st.draft.name == "New Conn"
        assert st.editor_open is True

    async def test_save_cancelled_error_propagates(self, vm, filled_litellm_draft):
        import asyncio

        vm._service.save_draft.side_effect = asyncio.CancelledError  # noqa: SLF001
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.save()
        assert exc_info.type is asyncio.CancelledError
        vm._service.save_draft.assert_awaited_once()  # noqa: SLF001


class TestSaveCasBaseline:
    """CAS 基线在首个 await 前捕获：准备期间漂移的旧草稿不得以新基线提交。"""

    async def test_baseline_drift_during_prepare_rejects_stale_draft(self, vm, filled_litellm_draft):
        await vm.load()
        vm.update_credential("sk-test-123")

        async def refresh_to_new_revision(operation_id, api_key):
            vm._service.get_snapshot.return_value = _snapshot(revision=2)  # noqa: SLF001
            await vm.rebase_snapshot()
            return "keyring:new", "v-new"

        vm._service.prepare_credential_version.side_effect = refresh_to_new_revision  # noqa: SLF001
        ok = await vm.save()

        assert ok is False
        vm._service.save_draft.assert_not_awaited()  # noqa: SLF001
        st = vm.state
        assert st.save_state == "conflict"
        assert st.config_revision == 2
        assert st.draft.name == "New Conn"
        assert st.editor_open is True
        assert st.commit_unknown_pending is False
        assert vm._pending_operation_id is None  # noqa: SLF001

    async def test_new_save_after_rebase_uses_new_baseline(self, vm, filled_litellm_draft):
        await vm.load()
        vm._service.get_snapshot.return_value = _snapshot(revision=7)  # noqa: SLF001
        assert await vm.rebase_snapshot() is True

        assert await vm.save() is True
        payload, expected_revision, _op = vm._service.save_draft.await_args.args  # noqa: SLF001
        assert expected_revision == 7
        assert payload["config_revision"] == 7

    async def test_other_save_during_prepare_is_not_overwritten(self):
        """A 准备凭据期间 B 重新编辑并保存提交：A 不得覆盖 B 的已提交配置。"""
        svc = _make_service(_snapshot(connections=(_conn(connection_id="c1", name="A Name"),)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_name("A Name")
        vm.update_credential("sk-test-123")
        other_save: dict[str, object] = {}

        async def prepare_while_other_saves(operation_id, api_key):
            vm._service.prepare_credential_version.side_effect = None  # noqa: SLF001
            vm.edit("c1")
            vm.update_name("B Name")
            vm._service.get_snapshot.return_value = _snapshot(  # noqa: SLF001
                revision=2, connections=(_conn(connection_id="c1", name="B Name"),)
            )
            other_save["ok"] = await vm.save()
            return "keyring:new", "v-new"

        vm._service.prepare_credential_version.side_effect = prepare_while_other_saves  # noqa: SLF001
        ok = await vm.save()

        assert ok is False
        assert other_save["ok"] is True
        # 仅 B 的那次保存到达服务层，且使用 B 发起时的基线
        vm._service.save_draft.assert_awaited_once()  # noqa: SLF001
        assert vm._service.save_draft.await_args.args[1] == 1  # noqa: SLF001
        st = vm.state
        # B 的已提交结果不被 A 的冲突回执覆盖
        assert st.save_state == "committed"
        assert st.draft.name == "B Name"
        assert st.editor_open is False
        assert vm._pending_operation_id is None  # noqa: SLF001


class TestResolveCommitUnknown:
    async def test_resolve_recovers_to_committed(self, vm, filled_litellm_draft):
        vm._service.save_draft.return_value = ConfigurationSaveOutcome(status="commit_unknown")  # noqa: SLF001
        await vm.save()
        assert vm.state.commit_unknown_pending is True

        vm._service.resolve_save_outcome.return_value = ConfigurationSaveOutcome(  # noqa: SLF001
            status="committed", current_revision=3
        )
        ok = await vm.resolve_commit_unknown()

        assert ok is True
        st = vm.state
        assert st.commit_unknown_pending is False
        assert st.save_state == "committed"
        assert st.dirty is False
        assert vm._pending_operation_kind is None  # noqa: SLF001
        vm._service.resolve_save_outcome.assert_awaited_once()  # noqa: SLF001

    async def test_resolve_still_unknown_keeps_pending(self, vm, filled_litellm_draft):
        vm._service.save_draft.return_value = ConfigurationSaveOutcome(status="commit_unknown")  # noqa: SLF001
        await vm.save()

        vm._service.resolve_save_outcome.return_value = ConfigurationSaveOutcome(status="commit_unknown")  # noqa: SLF001
        ok = await vm.resolve_commit_unknown()

        assert ok is False
        assert vm.state.commit_unknown_pending is True

    async def test_resolve_without_pending_is_noop(self, vm):
        ok = await vm.resolve_commit_unknown()
        assert ok is False
        vm._service.resolve_save_outcome.assert_not_awaited()  # noqa: SLF001


class TestSaveCancellationIdentity:
    """F31：保存取消丢失恢复身份 / 旧回执覆盖新草稿 的回归。"""

    async def test_save_cancelled_before_write_restores_idle_and_allows_resave(self, vm, filled_litellm_draft):
        """写前取消：可证明未提交 → 恢复 idle 可再次保存，不留 SAVING 悬挂态。"""
        import asyncio

        # 录入新凭据使保存首个 await 落在凭据准备阶段（写前窗口）
        vm.update_credential("sk-test-123")
        vm._service.prepare_credential_version.side_effect = asyncio.CancelledError  # noqa: SLF001
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.save()
        assert exc_info.type is asyncio.CancelledError

        st = vm.state
        assert st.save_state == "idle"
        assert st.commit_unknown_pending is False
        assert st.editor_open is True
        assert st.draft.name == "New Conn"
        assert st.dirty is True
        vm._service.save_draft.assert_not_awaited()  # noqa: SLF001
        assert vm._pending_operation_id is None  # noqa: SLF001

        # 恢复后可再次保存（不再被 SAVING guard 拒绝）
        vm._service.prepare_credential_version.side_effect = None  # noqa: SLF001
        assert await vm.save() is True
        assert vm.state.save_state == "committed"

    async def test_save_cancelled_after_write_registers_recoverable_receipt(self, vm, filled_litellm_draft):
        """写后取消：落盘线程不随等待取消而停止 → commit_unknown 可查回执并恢复。"""
        import asyncio

        vm._service.save_draft.side_effect = asyncio.CancelledError  # noqa: SLF001
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.save()
        assert exc_info.type is asyncio.CancelledError

        st = vm.state
        assert st.save_state == "commit_unknown"
        assert st.commit_unknown_pending is True
        operation_id = vm._service.save_draft.await_args.args[2]  # noqa: SLF001
        assert vm._pending_operation_id == operation_id  # noqa: SLF001

        # 按 operation_id 查回执恢复（F11 语义），不臆造「未提交」
        vm._service.resolve_save_outcome.return_value = ConfigurationSaveOutcome(  # noqa: SLF001
            status="committed", current_revision=3
        )
        assert await vm.resolve_commit_unknown() is True
        st = vm.state
        assert st.save_state == "committed"
        assert st.commit_unknown_pending is False
        assert st.dirty is False

    async def test_stale_committed_receipt_does_not_close_new_draft(self, vm, filled_litellm_draft):
        """保存期间新增草稿：旧 committed 回执不清 dirty / 不关闭新编辑器。"""
        snapshot_calls = {"count": 0}

        async def reset_then_commit(payload, expected_revision, operation_id):
            vm.start_add()  # 延迟提交期间新建草稿（换代）
            snapshot_calls["count"] = vm._service.get_snapshot.await_count  # noqa: SLF001
            return ConfigurationSaveOutcome(status="committed", current_revision=2, committed_revision=2)

        vm._service.save_draft = AsyncMock(side_effect=reset_then_commit)  # noqa: SLF001
        ok = await vm.save()

        assert ok is False
        st = vm.state
        # 旧回执未作用于重置后的新草稿
        assert st.editor_open is True
        assert st.save_state == "idle"
        assert st.selected_connection_id is None
        assert st.draft.name == ""
        assert st.dirty is False
        assert st.commit_unknown_pending is False
        # 磁盘已提交：仍刷新快照维持行 / CAS 基线新鲜
        assert vm._service.get_snapshot.await_count > snapshot_calls["count"]  # noqa: SLF001

    async def test_cancelled_committing_save_during_draft_reset_keeps_receipt_resolvable(
        self, vm, filled_litellm_draft
    ):
        """写后取消 + 保存期间新建草稿：身份保留可恢复，恢复不作用于新草稿。"""
        import asyncio

        async def reset_then_cancel(payload, expected_revision, operation_id):
            vm.start_add()
            raise asyncio.CancelledError

        vm._service.save_draft = AsyncMock(side_effect=reset_then_cancel)  # noqa: SLF001
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.save()
        assert exc_info.type is asyncio.CancelledError

        st = vm.state
        # save_state 归重置命令所有；未知结果以旗标 + 回执身份保留
        assert st.save_state == "idle"
        assert st.commit_unknown_pending is True
        save_call = vm._service.save_draft.await_args  # noqa: SLF001
        assert save_call is not None
        operation_id = save_call.args[2]
        assert vm._pending_operation_id == operation_id  # noqa: SLF001

        vm._service.resolve_save_outcome.return_value = ConfigurationSaveOutcome(  # noqa: SLF001
            status="committed", current_revision=3
        )
        assert await vm.resolve_commit_unknown() is True
        st = vm.state
        assert st.commit_unknown_pending is False
        # 门控：确认结果不清新草稿 dirty / 不改新草稿 save_state
        assert st.editor_open is True
        assert st.save_state == "idle"
        assert st.dirty is False

    async def test_stale_error_receipt_does_not_clobber_new_draft(self, vm, filled_litellm_draft):
        """保存期间新增草稿：旧保存的异常不把新草稿状态打成 SAVE_ERROR。"""
        import asyncio

        async def reset_then_fail(payload, expected_revision, operation_id):
            vm.start_add()
            raise RuntimeError("boom")

        vm._service.save_draft = AsyncMock(side_effect=reset_then_fail)  # noqa: SLF001
        ok = await vm.save()

        assert ok is False
        st = vm.state
        assert st.save_state == "idle"
        assert st.editor_open is True
        assert st.commit_unknown_pending is False

    async def test_stale_commit_unknown_receipt_keeps_receipt_resolvable(self, vm, filled_litellm_draft):
        """保存期间新增草稿 + 回执 commit_unknown：身份保留可查，状态机不覆盖新草稿。"""

        async def reset_then_unknown(payload, expected_revision, operation_id):
            vm.start_add()
            return ConfigurationSaveOutcome(status="commit_unknown")

        vm._service.save_draft = AsyncMock(side_effect=reset_then_unknown)  # noqa: SLF001
        ok = await vm.save()

        assert ok is False
        st = vm.state
        # 结果未知：回执身份保留（save_state 归重置命令所有，仅挂旗标）
        assert st.save_state == "idle"
        assert st.commit_unknown_pending is True
        assert st.editor_open is True
        save_call = vm._service.save_draft.await_args  # noqa: SLF001
        assert save_call is not None
        operation_id = save_call.args[2]
        assert vm._pending_operation_id == operation_id  # noqa: SLF001

        # 门控恢复：确认 committed 不清新草稿 dirty / 不改新草稿 save_state
        vm._service.resolve_save_outcome.return_value = ConfigurationSaveOutcome(  # noqa: SLF001
            status="committed", current_revision=3
        )
        assert await vm.resolve_commit_unknown() is True
        st = vm.state
        assert st.commit_unknown_pending is False
        assert st.editor_open is True
        assert st.save_state == "idle"

    async def test_stale_not_committed_receipt_does_not_touch_new_draft(self, vm, filled_litellm_draft):
        """保存期间新增草稿 + 回执 not_committed：可证明未提交，状态归重置命令。"""

        async def reset_then_not_committed(payload, expected_revision, operation_id):
            vm.start_add()
            return ConfigurationSaveOutcome(status="not_committed", current_revision=1)

        vm._service.save_draft = AsyncMock(side_effect=reset_then_not_committed)  # noqa: SLF001
        ok = await vm.save()

        assert ok is False
        st = vm.state
        assert st.save_state == "idle"
        assert st.editor_open is True
        assert st.commit_unknown_pending is False
        assert vm._pending_operation_id is None  # noqa: SLF001


class TestSaveEditRevision:
    """F02：保存等待期间的普通字段编辑形成 B，A 的 committed 回执不得清理 B。"""

    async def test_edits_during_save_keep_draft_and_editor(self, vm, filled_litellm_draft):
        await vm.load()
        started = asyncio.Event()
        release = asyncio.Event()

        async def wait_then_commit(payload, expected_revision, operation_id):
            started.set()
            await release.wait()
            return ConfigurationSaveOutcome(status="committed", current_revision=2, committed_revision=2)

        vm._service.save_draft = AsyncMock(side_effect=wait_then_commit)  # noqa: SLF001
        save_task = asyncio.create_task(vm.save())
        await asyncio.wait_for(started.wait(), timeout=5.0)

        # 保存等待期间普通字段编辑形成草稿 B
        vm.update_name("Edited During Save")
        vm.update_api_base("https://api.example.com/v2")
        vm.update_credential("draft-credential")
        release.set()
        ok = await save_task

        assert ok is False
        save_call = vm._service.save_draft.await_args  # noqa: SLF001
        assert save_call is not None
        payload, _revision, _operation_id = save_call.args
        saved = payload["connections"][0]
        # 服务实际提交的是草稿 A（编辑前的值），B 的凭据未参与本次提交
        assert saved["name"] == "New Conn"
        assert saved["api_base"] == "https://api.example.com/v1"
        assert saved["credential_ref"] is None
        vm._service.prepare_credential_version.assert_not_awaited()  # noqa: SLF001

        st = vm.state
        assert st.draft.name == "Edited During Save"
        assert st.draft.api_base == "https://api.example.com/v2"
        assert st.draft.credential_api_key == "draft-credential"
        assert st.dirty is True
        assert st.editor_open is True
        assert st.save_state == "idle"
        assert st.commit_unknown_pending is False

    async def test_no_edits_during_save_closes_editor_normally(self, vm, filled_litellm_draft):
        await vm.load()
        started = asyncio.Event()
        release = asyncio.Event()

        async def wait_then_commit(payload, expected_revision, operation_id):
            started.set()
            await release.wait()
            return ConfigurationSaveOutcome(status="committed", current_revision=2, committed_revision=2)

        vm._service.save_draft = AsyncMock(side_effect=wait_then_commit)  # noqa: SLF001
        save_task = asyncio.create_task(vm.save())
        await asyncio.wait_for(started.wait(), timeout=5.0)
        release.set()
        ok = await save_task

        assert ok is True
        st = vm.state
        assert st.save_state == "committed"
        assert st.dirty is False
        assert st.editor_open is False
        assert st.commit_unknown_pending is False

    async def test_resolve_committed_after_edit_keeps_dirty_and_editor(self, vm, filled_litellm_draft):
        await vm.load()
        vm._service.save_draft.return_value = ConfigurationSaveOutcome(status="commit_unknown")  # noqa: SLF001
        await vm.save()
        assert vm.state.commit_unknown_pending is True

        vm.update_name("Edited After Unknown")
        vm._service.resolve_save_outcome.return_value = ConfigurationSaveOutcome(  # noqa: SLF001
            status="committed", current_revision=3
        )
        ok = await vm.resolve_commit_unknown()

        assert ok is True
        st = vm.state
        assert st.commit_unknown_pending is False
        assert st.save_state == "idle"
        assert st.draft.name == "Edited After Unknown"
        assert st.dirty is True
        assert st.editor_open is True


class TestResolveOwnership:
    """F03：A 的回执恢复不得清除后继保存 B 的恢复态 / 消息 / save_state / dirty。"""

    async def test_committed_receipt_does_not_clear_successor_unknown_state(self, vm, filled_litellm_draft):
        await vm.load()
        vm._service.save_draft.return_value = ConfigurationSaveOutcome(status="commit_unknown")  # noqa: SLF001
        assert await vm.save() is False
        a_operation_id = vm._service.save_draft.await_args.args[2]  # noqa: SLF001
        assert vm.state.commit_unknown_pending is True

        resolve_started = asyncio.Event()
        release_a = asyncio.Event()

        async def resolve_by_operation(operation_id: str):
            if operation_id == a_operation_id:
                resolve_started.set()
                await release_a.wait()
            return ConfigurationSaveOutcome(status="committed", current_revision=3)

        vm._service.resolve_save_outcome = AsyncMock(side_effect=resolve_by_operation)  # noqa: SLF001
        resolve_task = asyncio.create_task(vm.resolve_commit_unknown())
        await asyncio.wait_for(resolve_started.wait(), timeout=5.0)

        # 双屏障：A 的 resolve 已挂起，B 保存接管槽位并返回 unknown
        vm._service.save_draft.return_value = ConfigurationSaveOutcome(status="commit_unknown")  # noqa: SLF001
        assert await vm.save() is False
        b_operation_id = vm._service.save_draft.await_args.args[2]  # noqa: SLF001
        assert b_operation_id != a_operation_id
        assert vm._pending_operation_id == b_operation_id  # noqa: SLF001
        b_message = vm.state.message
        assert b_message is not None
        assert b_message.key == "model_connection_save_commit_unknown"
        assert vm.state.commit_unknown_pending is True
        assert vm.state.save_state == "commit_unknown"

        # 放行 A 的 committed 回执：只确认 A 的磁盘结果，不得覆盖 B 的恢复态
        release_a.set()
        assert await resolve_task is True

        st = vm.state
        assert vm._pending_operation_id == b_operation_id  # noqa: SLF001
        assert st.commit_unknown_pending is True
        assert st.message == b_message
        assert st.save_state == "commit_unknown"
        assert st.dirty is True
        assert st.editor_open is True
        assert vm._service.resolve_save_outcome.await_args_list[0].args == (a_operation_id,)  # noqa: SLF001

        # B 自身的恢复入口仍可用，且按 B 的回执确认
        assert await vm.resolve_commit_unknown() is True
        assert vm._service.resolve_save_outcome.await_args_list[-1].args == (b_operation_id,)  # noqa: SLF001
        st = vm.state
        assert st.save_state == "committed"
        assert st.commit_unknown_pending is False
        assert st.dirty is False
        assert vm._pending_operation_id is None  # noqa: SLF001

    async def test_committed_receipt_with_new_generation_clears_own_flag_only(self, vm, filled_litellm_draft):
        """A 仍属主但草稿已换代：只清 A 自己的未知旗标，不清新草稿的 dirty。"""

        async def reset_then_cancel(payload, expected_revision, operation_id):
            vm.start_add()
            raise asyncio.CancelledError

        vm._service.save_draft = AsyncMock(side_effect=reset_then_cancel)  # noqa: SLF001
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.save()
        assert exc_info.type is asyncio.CancelledError

        save_call = vm._service.save_draft.await_args  # noqa: SLF001
        assert save_call is not None
        a_operation_id = save_call.args[2]
        assert vm._pending_operation_id == a_operation_id  # noqa: SLF001
        assert vm.state.commit_unknown_pending is True

        vm.update_name("Draft B")  # 新草稿上的未保存编辑
        assert vm.state.dirty is True

        vm._service.resolve_save_outcome.return_value = ConfigurationSaveOutcome(  # noqa: SLF001
            status="committed", current_revision=3
        )
        assert await vm.resolve_commit_unknown() is True

        st = vm.state
        assert st.commit_unknown_pending is False
        assert st.save_state == "idle"
        assert st.dirty is True
        assert st.editor_open is True
        assert st.draft.name == "Draft B"
        assert vm._pending_operation_id is None  # noqa: SLF001

    async def test_resolve_still_unknown_keeps_a_ownership_and_message(self, vm, filled_litellm_draft):
        vm._service.save_draft.return_value = ConfigurationSaveOutcome(status="commit_unknown")  # noqa: SLF001
        assert await vm.save() is False
        a_operation_id = vm._service.save_draft.await_args.args[2]  # noqa: SLF001

        vm._service.resolve_save_outcome.return_value = ConfigurationSaveOutcome(status="commit_unknown")  # noqa: SLF001
        assert await vm.resolve_commit_unknown() is False

        st = vm.state
        assert st.commit_unknown_pending is True
        assert st.save_state == "commit_unknown"
        assert st.message is not None
        assert st.message.key == "model_connection_save_commit_unknown"
        assert st.dirty is True
        assert vm._pending_operation_id == a_operation_id  # noqa: SLF001


# --- Credential semantics ---


class TestCredential:
    async def test_blank_credential_keeps_existing(self):
        svc = _make_service(_snapshot(connections=(_conn(connection_id="c1"),)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        assert vm.state.draft.credential_api_key == ""

        await vm.save()

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["credential_ref"] == "keyring:old"
        assert conn["credential_version"] == "v-old"
        svc.prepare_credential_version.assert_not_awaited()

    async def test_new_credential_prepares_version(self):
        svc = _make_service(_snapshot(connections=(_conn(connection_id="c1"),)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_credential("sk-new")

        await vm.save()

        svc.prepare_credential_version.assert_awaited_once()
        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["credential_ref"] == "keyring:new"
        assert conn["credential_version"] == "v-new"

    async def test_explicit_clear_is_distinct_from_blank(self):
        svc = _make_service(_snapshot(connections=(_conn(connection_id="c1"),)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_credential_cleared(True)

        await vm.save()

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["credential_ref"] is None
        assert conn["credential_version"] is None
        svc.prepare_credential_version.assert_not_awaited()


# --- Adapter kind conditional fields ---


class TestAdapterKindFields:
    async def test_litellm_payload_has_api_fields_and_not_gguf(self):
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Lite")
        vm.update_adapter_kind("litellm_chat")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_api_base("https://api.example.com/v1")

        await vm.save()

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["adapter_kind"] == "litellm_chat"
        assert conn["provider"] == "openai"
        assert conn["api_base"] == "https://api.example.com/v1"
        assert "encoder_model_path" not in conn["adapter_options"]
        assert "dialog_model_path" not in conn["adapter_options"]

    async def test_gguf_sentiment_payload_has_three_paths(self):
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Sentiment")
        vm.update_adapter_kind("gguf_sentiment")
        vm.update_encoder_model_path("enc.gguf")
        vm.update_head_path("head.npz")
        vm.update_tokenizer_path("tok.json")

        await vm.save()

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["adapter_kind"] == "gguf_sentiment"
        assert conn["provider"] == ""
        assert conn["api_base"] is None
        assert conn["credential_ref"] is None
        assert conn["adapter_options"]["encoder_model_path"] == "enc.gguf"
        assert conn["adapter_options"]["head_path"] == "head.npz"
        assert conn["adapter_options"]["tokenizer_path"] == "tok.json"

    def test_validation_rejects_missing_required_field(self, vm):
        vm.start_add()
        vm.update_adapter_kind("gguf_sentiment")
        # 未填 encoder / head / tokenizer
        errors = vm.validate_draft()
        assert errors  # 非空

    def test_validation_requires_provider_for_litellm(self, vm):
        """D6-02：litellm_chat 连接必须非空 provider（空 provider 在出站准备阶段
        必抛 ValueError），创建即拦截，不允许保存后才失败。"""
        vm.start_add()
        vm.update_name("Cloud")
        vm.update_model("gpt-4o")

        errors = vm.validate_draft()

        assert "model_connection_error_provider_required" in errors

    def test_validation_requires_api_base_for_azure_and_custom(self, vm):
        """P0-7：azure（部署制）/ custom（无默认端点）留空 api_base 无法出站。"""
        for provider in ("azure", "custom"):
            vm.start_add()
            vm.update_name("Cloud")
            vm.update_model("gpt-4o")
            vm.update_provider(provider)

            errors = vm.validate_draft()

            assert "model_connection_error_api_base_required" in errors

        vm.start_add()
        vm.update_name("Cloud")
        vm.update_model("gpt-4o")
        vm.update_provider("azure")
        vm.update_api_base("https://example.openai.azure.com")

        assert "model_connection_error_api_base_required" not in vm.validate_draft()

    async def test_validation_failure_blocks_save(self, vm):
        vm.start_add()
        ok = await vm.save()
        assert ok is False
        assert vm.state.validation_errors
        vm._service.save_draft.assert_not_awaited()  # noqa: SLF001


# --- 目录投影 / 参考价（P1-2a） ---


class _InlinePool:
    """ThreadPoolManager 替身：同线程直接执行（目录/价格加载不引入线程耦合）。"""

    async def run_async(self, task_type: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)


class TestCatalogAndPricing:
    """P1-2a：目录异步加载 / 供应商默认端点 / context 预填 / 参考价一键导入。"""

    @pytest.fixture
    def inline_pool(self, monkeypatch):
        monkeypatch.setattr(vm_module, "ThreadPoolManager", lambda: _InlinePool())

    async def test_ensure_catalog_loaded_offloads_and_fills_models(self, monkeypatch, inline_pool):
        vm = _make_vm(_make_service())
        monkeypatch.setattr(vm_module, "get_cached_litellm_projection", lambda: None)
        monkeypatch.setattr(
            vm_module,
            "get_litellm_models_by_provider",
            lambda: {"openai": [{"id": "gpt-4o", "context": 128000}]},
        )
        monkeypatch.setattr(vm_module, "get_enabled_provider_ids", lambda: ["openai", "azure", "custom"])

        vm.start_add()
        vm.update_provider("openai")
        assert await vm.ensure_catalog_loaded() is True

        assert vm.state.catalog_loaded is True
        assert vm.state.catalog_loading is False
        assert ("gpt-4o", 128000) in vm.state.catalog_models
        assert "openai" in vm.state.provider_ids

    async def test_ensure_catalog_loaded_second_call_no_reload(self, monkeypatch, inline_pool):
        vm = _make_vm(_make_service())
        calls: list[int] = []
        monkeypatch.setattr(vm_module, "get_cached_litellm_projection", lambda: None)
        monkeypatch.setattr(
            vm_module,
            "get_litellm_models_by_provider",
            lambda: (calls.append(1), {"openai": []})[1],
        )
        monkeypatch.setattr(vm_module, "get_enabled_provider_ids", lambda: ["openai"])

        assert await vm.ensure_catalog_loaded() is True
        assert await vm.ensure_catalog_loaded() is True
        assert calls == [1]

    def test_update_provider_prefills_default_base_url(self, vm):
        vm.start_add()
        vm.update_provider("deepseek")
        assert vm.state.draft.api_base == "https://api.deepseek.com"

    def test_update_provider_keeps_manual_api_base(self, vm):
        vm.start_add()
        vm.update_api_base("https://proxy.example.com/v1")
        vm.update_provider("deepseek")
        assert vm.state.draft.api_base == "https://proxy.example.com/v1"

    def test_update_provider_openai_leaves_api_base_blank(self, vm):
        # openai 目录 base_url 无 /v1，显式填入会让 SDK 打到 /chat/completions 404；
        # 留空走 SDK 默认 https://api.openai.com/v1（P0-7）。
        vm.start_add()
        vm.update_provider("openai")
        assert vm.state.draft.api_base == ""

    def test_update_provider_custom_does_not_prefill(self, vm):
        vm.start_add()
        vm.update_provider("custom")
        assert vm.state.draft.api_base == ""

    async def test_select_catalog_model_prefills_context(self, monkeypatch, inline_pool):
        vm = _make_vm(_make_service())
        monkeypatch.setattr(vm_module, "get_catalog_model_context", lambda provider, model: 200000)
        vm.start_add()
        vm.update_provider("qwen")

        await vm.select_catalog_model("qwen-max")

        assert vm.state.draft.model == "qwen-max"
        assert vm.state.draft.context_window == "200000"

    async def test_select_catalog_model_unknown_context_leaves_blank(self, monkeypatch, inline_pool):
        vm = _make_vm(_make_service())
        monkeypatch.setattr(vm_module, "get_catalog_model_context", lambda provider, model: 0)
        vm.start_add()
        vm.update_provider("qwen")

        await vm.select_catalog_model("custom-model")

        assert vm.state.draft.model == "custom-model"
        assert vm.state.draft.context_window == ""

    async def test_import_catalog_pricing_fills_managed_fields(self, monkeypatch, inline_pool):
        vm = _make_vm(_make_service())
        monkeypatch.setattr(
            vm_module,
            "_load_catalog_pricing",
            lambda provider, model: {
                "input_price_per_m": "1",
                "output_price_per_m": "2",
                "cache_read_price_per_m": "0.1",
                "cache_write_price_per_m": "1.25",
                "fx_to_cny": "7.2",
            },
        )
        vm.start_add()
        vm.update_provider("deepseek")
        vm.update_model("deepseek-chat")

        assert await vm.import_catalog_pricing() is True

        draft = vm.state.draft
        assert draft.billing_mode == "estimate_cost"
        assert (draft.input_price_per_m, draft.output_price_per_m) == ("1", "2")
        assert (draft.cache_read_price_per_m, draft.cache_write_price_per_m) == ("0.1", "1.25")
        assert draft.fx_to_cny == "7.2"
        assert draft.price_source == "litellm_catalog"
        assert vm.state.message is not None
        assert vm.state.message.key == "model_connection_pricing_imported"

    async def test_import_catalog_pricing_unavailable_keeps_draft(self, monkeypatch, inline_pool):
        vm = _make_vm(_make_service())
        monkeypatch.setattr(vm_module, "_load_catalog_pricing", lambda provider, model: None)
        vm.start_add()
        vm.update_provider("deepseek")
        vm.update_model("deepseek-chat")
        before = vm.state.draft

        assert await vm.import_catalog_pricing() is False

        assert vm.state.draft == before
        assert vm.state.message is not None
        assert vm.state.message.key == "model_connection_pricing_unavailable"

    async def test_import_catalog_pricing_writes_billing_payload(self, monkeypatch, inline_pool):
        svc = _make_service()
        vm = _make_vm(svc)
        monkeypatch.setattr(
            vm_module,
            "_load_catalog_pricing",
            lambda provider, model: {
                "input_price_per_m": "1",
                "output_price_per_m": "2",
                "cache_read_price_per_m": "0.1",
                "cache_write_price_per_m": "1.25",
                "fx_to_cny": "7.2",
            },
        )
        await vm.load()
        vm.start_add()
        vm.update_name("Priced")
        vm.update_provider("deepseek")
        vm.update_model("deepseek-chat")
        await vm.import_catalog_pricing()

        connection = vm._draft_to_connection_payload(vm.state.draft, None, None)

        billing = connection["billing"]
        assert billing["mode"] == "estimate_cost"
        assert billing["cache_read_price_per_m"] == "0.1"
        assert billing["cache_write_price_per_m"] == "1.25"
        assert billing["fx_to_cny"] == "7.2"
        assert billing["price_source"] == "litellm_catalog"


class TestApiVersionPayload:
    """P1-2a：Azure api_version 落 adapter_options；非 Azure 不残留。"""

    def test_azure_api_version_saved(self, vm):
        vm.start_add()
        vm.update_adapter_kind("litellm_chat")
        vm.update_provider("azure")
        vm.update_model("gpt-4o-deploy")
        vm.update_api_base("https://example.openai.azure.com")
        vm.update_api_version("2024-10-21")

        connection = vm._draft_to_connection_payload(vm.state.draft, None, None)

        assert connection["adapter_options"]["api_version"] == "2024-10-21"

    def test_non_azure_does_not_inject_api_version(self, vm):
        vm.start_add()
        vm.update_adapter_kind("litellm_chat")
        vm.update_provider("openai")
        vm.update_model("gpt-4o")
        vm.update_api_version("2024-10-21")

        connection = vm._draft_to_connection_payload(vm.state.draft, None, None)

        assert "api_version" not in connection["adapter_options"]


# --- Test (single synthetic test) ---


class _StubAdapter:
    """单次测试适配器替身（InferenceAdapter 协议）：记录入参并返回协议响应。"""

    def __init__(self, response: AdapterResponse | None = None, error: Exception | None = None) -> None:
        self.response = (
            response if response is not None else AdapterResponse(content="pong", usage=None, actual_model=None)
        )
        self.error = error
        self.requests: list[InferenceRequest] = []
        self.connections: list[ResolvedConnection] = []
        self.attempt_contexts: list[AttemptContext] = []

    async def invoke(
        self,
        request: InferenceRequest,
        resolved_connection: ResolvedConnection,
        deadline: float,
        attempt_context: AttemptContext,
    ) -> AdapterResponse:
        self.requests.append(request)
        self.connections.append(resolved_connection)
        self.attempt_contexts.append(attempt_context)
        if self.error is not None:
            raise self.error
        return self.response


class _GatedAdapter:
    """可暂停的适配器替身：每次 invoke 按序消费一个闸门（进入置位 / 释放继续）。

    ``errors`` 按调用序指定异常（None = 返回协议响应），用于构造「A 成功 / A 失败
    迟到」的交错场景。
    """

    def __init__(self, errors: list[Exception | None] | None = None) -> None:
        self._errors = list(errors or [])
        self._gates: list[tuple[asyncio.Event, asyncio.Event]] = []
        self.requests: list[InferenceRequest] = []

    def add_gate(self) -> tuple[asyncio.Event, asyncio.Event]:
        entered = asyncio.Event()
        release = asyncio.Event()
        self._gates.append((entered, release))
        return entered, release

    async def invoke(
        self,
        request: InferenceRequest,
        resolved_connection: ResolvedConnection,
        deadline: float,
        attempt_context: AttemptContext,
    ) -> AdapterResponse:
        index = len(self.requests)
        self.requests.append(request)
        entered, release = self._gates[index]
        entered.set()
        await release.wait()
        error = self._errors[index] if index < len(self._errors) else None
        if error is not None:
            raise error
        return AdapterResponse(content="pong", usage=None, actual_model=None)


class _LateResultAdapter:
    """模拟远端请求不可中止：取消投递后仍在放行时返回响应（仅测试替身，非生产适配器）。"""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def invoke(
        self,
        request: InferenceRequest,
        resolved_connection: ResolvedConnection,
        deadline: float,
        attempt_context: AttemptContext,
    ) -> AdapterResponse:
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            # 测试替身语义：远端请求已发出且不可撤回，放行后才返回（R2 约束生产代码，
            # 此处故意模拟无法中止的远端，用于验证 VM 对卸载后迟到结果的丢弃）
            await self.release.wait()
        return AdapterResponse(content="pong", usage=None, actual_model=None)


def _fill_litellm(
    vm: ModelConnectionsViewModel,
    model: str = "gpt-4o",
    api_base: str = "https://api.example.com/v1",
) -> ModelConnectionsViewModel:
    vm.start_add()
    vm.update_name("Probe")
    vm.update_model(model)
    vm.update_provider("openai")
    vm.update_api_base(api_base)
    return vm


class TestSyntheticTest:
    async def test_unsaved_draft_runs_dedicated_test_path(self):
        """未保存草稿可测：一次性消费 consent 后直连适配器；不落业务授权 / 不保存。"""
        svc = _make_service()
        adapter = _StubAdapter()
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        vm.start_add()
        vm.update_name("Probe")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_api_base("https://api.example.com/v1")

        ok = await vm.test()

        assert ok is True
        assert vm.state.test_state == "success"
        svc.begin_synthetic_test.assert_awaited_once()
        consent_call = svc.create_synthetic_test_consent.call_args
        assert consent_call.args[0] is svc.begin_synthetic_test.return_value
        assert set(consent_call.kwargs) == {"target_fingerprint", "deadline"}
        # 一次性消费：绑定事实（consent 对象 + 草稿 payload + 目标指纹）交给许可消费者
        consume_call = svc.consume_synthetic_test_consent.call_args
        assert consume_call.args[0] is svc.create_synthetic_test_consent.return_value
        assert consume_call.kwargs["target_fingerprint"] == consent_call.kwargs["target_fingerprint"]
        assert consume_call.kwargs["draft_connection"]["model"] == "gpt-4o"
        # 适配器直连：固定合成探针正文（常量 ping，无用户正文）
        assert len(adapter.requests) == 1
        assert adapter.requests[0].payload == {"prompt": "ping"}
        assert adapter.requests[0].scenario_id == "synthetic_test"
        assert adapter.requests[0].task_id == "model_connection_test"
        # 无隐式持久化授权：不保存连接、不写业务 grant
        svc.save_draft.assert_not_called()
        svc.grant_egress.assert_not_called()

    async def test_gguf_sentiment_probe_payload_satisfies_adapter_protocol(self):
        """gguf_sentiment 探针含 texts（适配器协议强制），空 payload 必然失败的反向回归。"""
        svc = _make_service()
        adapter = _StubAdapter()
        vm = _make_vm(svc, synthetic_adapters={"gguf_sentiment": adapter})
        vm.start_add()
        vm.update_name("Probe")
        vm.update_model("finbert-encoder")
        vm.update_adapter_kind("gguf_sentiment")
        # gguf_sentiment 静态校验强制三路径（encoder/head/tokenizer）
        vm.update_encoder_model_path("models/encoder.gguf")
        vm.update_head_path("models/head.onnx")
        vm.update_tokenizer_path("models/tokenizer.json")

        ok = await vm.test()

        assert ok is True
        assert len(adapter.requests) == 1
        assert adapter.requests[0].payload == {"texts": ["ping"]}

    def test_resolved_test_connection_rejects_unknown_kind(self):
        """kind 域外拒绝（防御：payload 由校验后草稿构建，正常流程不可达）。"""
        with pytest.raises(ValueError, match="unsupported adapter kind"):
            ModelConnectionsViewModel._resolved_test_connection({"adapter_kind": "bogus"})

    async def test_new_credential_participates_in_test(self):
        """新填 credential 参与测试（临时版本化凭据），不使用落库旧值。"""
        svc = _make_service()
        adapter = _StubAdapter()
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        vm.start_add()
        vm.update_name("Probe")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_credential("sk-live-key")

        ok = await vm.test()

        assert ok is True
        svc.prepare_credential_version.assert_awaited_once()
        assert svc.prepare_credential_version.call_args.args[1] == "sk-live-key"
        # D6-03：未保存草稿密钥登记为临时版本，测试结束即清理（不残留孤儿 keyring 项）
        assert svc.prepare_credential_version.call_args.kwargs["temporary"] is True
        assert svc.discard_prepared_credential.await_args.args[0] == svc.prepare_credential_version.call_args.args[0]
        # 版本化凭据进入测试上下文与实际执行连接
        assert svc.begin_synthetic_test.call_args.kwargs["credential_version"] == "v-new"
        resolved = adapter.connections[0]
        assert resolved.credential_ref == "keyring:new"
        assert resolved.credential_version == "v-new"

    async def test_egress_permit_bound_to_synthetic_attempt(self):
        """D6-03：外发型单次测试签发一次性许可，绑定本次 invocation / 连接 / 目标 / 短 TTL。"""
        svc = _make_service()
        adapter = _StubAdapter()
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        vm.start_add()
        vm.update_name("Probe")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_api_base("https://api.example.com/v1")

        ok = await vm.test()

        assert ok is True
        attempt_context = adapter.attempt_contexts[0]
        permit = attempt_context.egress_permit
        assert permit is not None
        assert permit.attempt_id == attempt_context.attempt_id
        assert permit.invocation_id == svc.begin_synthetic_test.return_value.invocation_id
        assert permit.owner_session_id == "synthetic-test:t1"
        assert permit.connection_id == adapter.connections[0].connection_id
        assert permit.provider == "openai"
        assert permit.model == "gpt-4o"
        assert permit.target_fingerprint == normalize_egress_target("https://api.example.com/v1")
        # 短 TTL：不得复用长效许可（实际还会被 attempt / invocation 身份拒绝）。
        # 浮点容差：issued_at 来自真实单调时钟，expires_at = issued_at + 30.0 的二进制
        # 表示可能使相减结果为 30.00000000000001（Windows 偶发），加 1e-6 容差避免误报。
        assert 0 < permit.expires_at - permit.issued_at <= 30.0 + 1e-6

    async def test_unacknowledged_provider_fails_before_any_egress(self):
        """SEC-01：未确认的 provider 不得借单次测试外发；凭据 / 适配器均不触达。"""
        svc = _make_service()
        svc.is_egress_acknowledged = MagicMock(return_value=False)
        adapter = _StubAdapter()
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        vm.start_add()
        vm.update_name("Probe")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_api_base("https://api.example.com/v1")
        vm.update_credential("sk-draft-key")

        ok = await vm.test()

        assert ok is False
        assert vm.state.test_state == "failed"
        assert vm.state.message is not None
        assert vm.state.message.key == "ai_external_acknowledgment_prompt"
        assert adapter.requests == []
        svc.prepare_credential_version.assert_not_awaited()
        svc.begin_synthetic_test.assert_not_awaited()

    async def test_gguf_test_skips_egress_permit(self):
        """本地适配器不外发：不签发许可、不要求外发知情确认。"""
        svc = _make_service()
        adapter = _StubAdapter()
        vm = _make_vm(svc, synthetic_adapters={"gguf_chat": adapter})
        vm.start_add()
        vm.update_name("Probe")
        vm.update_model("small.gguf")
        vm.update_adapter_kind("gguf_chat")
        vm.update_dialog_model_path("models/small.gguf")

        ok = await vm.test()

        assert ok is True
        assert adapter.attempt_contexts[0].egress_permit is None
        svc.is_egress_acknowledged.assert_not_called()

    async def test_temporary_credential_discarded_after_failure(self):
        """D6-03：测试失败同样清理临时密钥（finally 覆盖非取消异常路径）。"""
        svc = _make_service()
        adapter = _StubAdapter(error=RuntimeError("connection refused"))
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        vm.start_add()
        vm.update_name("Probe")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_credential("sk-draft-key")

        ok = await vm.test()

        assert ok is False
        svc.discard_prepared_credential.assert_awaited_once_with(svc.prepare_credential_version.call_args.args[0])

    async def test_temporary_credential_discarded_after_cancel(self):
        """D6-03：取消路径同样清理临时密钥（finally 幂等清除，覆盖迟到写入竞态）。"""
        svc = _make_service()
        adapter = _GatedAdapter()
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        _fill_litellm(vm)
        vm.update_credential("sk-draft-key")
        gate = adapter.add_gate()
        task = asyncio.create_task(vm.test())
        await asyncio.wait_for(gate[0].wait(), timeout=5)

        task.cancel()
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await task
        assert excinfo.type is asyncio.CancelledError

        svc.discard_prepared_credential.assert_awaited_once_with(svc.prepare_credential_version.call_args.args[0])

    async def test_blank_credential_uses_stored_version(self):
        """留空凭据：编辑既有连接时以已存版本参与测试，不重复创建 keyring 项。"""
        svc = _make_service(_snapshot(connections=(_conn(),)))
        adapter = _StubAdapter()
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        await vm.load()
        vm.edit("c1")

        ok = await vm.test()

        assert ok is True
        svc.prepare_credential_version.assert_not_awaited()
        resolved = adapter.connections[0]
        assert resolved.credential_ref == "keyring:old"
        assert resolved.credential_version == "v-old"

    async def test_consume_rejection_fails_test(self):
        """许可消费被拒（重放 / 绑定不符）→ 测试失败，不执行适配器。"""
        svc = _make_service()
        svc.consume_synthetic_test_consent = MagicMock(side_effect=PermissionError("单次测试许可无效或已消费"))
        adapter = _StubAdapter()
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        vm.start_add()
        vm.update_name("Probe")
        vm.update_model("gpt-4o")

        ok = await vm.test()

        assert ok is False
        assert vm.state.test_state == "failed"
        assert adapter.requests == []

    async def test_adapter_error_fails_test(self):
        """适配器执行异常 → 测试失败（不伪装成功，R21）。"""
        svc = _make_service()
        adapter = _StubAdapter(error=RuntimeError("connection refused"))
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        vm.start_add()
        vm.update_name("Probe")
        vm.update_model("gpt-4o")

        ok = await vm.test()

        assert ok is False
        assert vm.state.test_state == "failed"

    async def test_missing_adapter_kind_fails_test(self):
        """适配器表缺该 kind → 诚实失败（不伪装成功，R21）。"""
        svc = _make_service()
        adapter = _StubAdapter()
        vm = _make_vm(svc, synthetic_adapters={"gguf_chat": adapter})
        vm.start_add()
        vm.update_name("Probe")
        vm.update_model("gpt-4o")

        ok = await vm.test()

        assert ok is False
        assert vm.state.test_state == "failed"
        assert adapter.requests == []

    async def test_without_adapters_degrades(self, vm):
        vm.start_add()
        vm.update_name("Probe")
        vm.update_model("gpt-4o")
        ok = await vm.test()
        assert ok is False
        assert vm.state.test_state == "failed"

    async def test_cancelled_error_propagates(self):
        """R2：取消显式传播，不吞没；MC-04：取消即终态，复位 idle 不残留 running。"""
        svc = _make_service()
        svc.begin_synthetic_test = AsyncMock(side_effect=asyncio.CancelledError())
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": _StubAdapter()})
        vm.start_add()
        vm.update_name("Probe")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.test()
        assert isinstance(exc_info.value, asyncio.CancelledError)
        # MC-04：取消不复位则入口守卫永久拦住同一草稿重试
        assert vm.state.test_state == "idle"
        assert vm.state.message is None

    async def test_retry_after_cancel_succeeds(self):
        """取消后同一草稿可再次测试并成功（复位 idle 而非残留 running）。"""
        svc = _make_service()
        adapter = _GatedAdapter()
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        _fill_litellm(vm)
        gate = adapter.add_gate()
        task = asyncio.create_task(vm.test())
        await asyncio.wait_for(gate[0].wait(), timeout=5)
        assert vm.state.test_state == "running"

        task.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task.cancelled()
        assert vm.state.test_state == "idle"
        assert vm.state.message is None

        retry_gate = adapter.add_gate()
        retry = asyncio.create_task(vm.test())
        await asyncio.wait_for(retry_gate[0].wait(), timeout=5)
        retry_gate[1].set()
        assert await retry is True
        assert vm.state.test_state == "success"

    async def test_cancel_after_newer_test_takes_over_keeps_newer_state(self):
        """A 被取消时身份已被测试 B 接管：不得把 B 的 running 复位为 idle。"""
        svc = _make_service()
        adapter = _GatedAdapter()
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        _fill_litellm(vm, "gpt-4o", "https://a.example.com/v1")
        gate_a = adapter.add_gate()
        task_a = asyncio.create_task(vm.test())
        await asyncio.wait_for(gate_a[0].wait(), timeout=5)

        # A 挂起在适配器期间建立草稿 B 并启动 B 测试（B 接管 active 身份）
        _fill_litellm(vm, "gpt-4o-mini", "https://b.example.com/v1")
        gate_b = adapter.add_gate()
        task_b = asyncio.create_task(vm.test())
        await asyncio.wait_for(gate_b[0].wait(), timeout=5)
        assert vm.state.test_state == "running"

        task_a.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task_a
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task_a.cancelled()
        # B 的状态与消息不被 A 的取消改写
        assert vm.state.test_state == "running"
        message = vm.state.message
        assert message is not None
        assert message.key == "model_connection_test_running"

        gate_b[1].set()
        assert await task_b is True
        assert vm.state.test_state == "success"


# --- MC-03：单次测试结果绑定发起时的草稿身份 ---


class TestSyntheticTestIdentity:
    """单次测试回执身份：操作 ID + 草稿代 + 编辑版本三重门控。"""

    async def test_late_success_does_not_overwrite_newer_draft_test(self):
        """A 迟到成功不得改写草稿 B 的 running 状态与消息；B 只接受自己的回执。"""
        svc = _make_service()
        adapter = _GatedAdapter()
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        _fill_litellm(vm, "gpt-4o", "https://a.example.com/v1")
        gate_a = adapter.add_gate()
        task_a = asyncio.create_task(vm.test())
        await asyncio.wait_for(gate_a[0].wait(), timeout=5)

        # A 挂起在适配器期间建立草稿 B 并启动 B 测试
        _fill_litellm(vm, "gpt-4o-mini", "https://b.example.com/v1")
        gate_b = adapter.add_gate()
        task_b = asyncio.create_task(vm.test())
        await asyncio.wait_for(gate_b[0].wait(), timeout=5)
        assert vm.state.test_state == "running"

        gate_a[1].set()
        assert await task_a is False
        assert vm.state.test_state == "running"
        message = vm.state.message
        assert message is not None
        assert message.key == "model_connection_test_running"

        gate_b[1].set()
        assert await task_b is True
        assert vm.state.test_state == "success"
        message = vm.state.message
        assert message is not None
        assert message.key == "model_connection_test_success"
        # B 的回执只对应 B 自己的调用（A / B 各一次独立合成测试）
        assert len(adapter.requests) == 2

    async def test_late_failure_does_not_fail_newer_draft_test(self):
        """A 迟到失败不得把草稿 B 的 running 改写为 failed。"""
        svc = _make_service()
        adapter = _GatedAdapter(errors=[RuntimeError("connection refused"), None])
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        _fill_litellm(vm, "gpt-4o", "https://a.example.com/v1")
        gate_a = adapter.add_gate()
        task_a = asyncio.create_task(vm.test())
        await asyncio.wait_for(gate_a[0].wait(), timeout=5)

        _fill_litellm(vm, "gpt-4o-mini", "https://b.example.com/v1")
        gate_b = adapter.add_gate()
        task_b = asyncio.create_task(vm.test())
        await asyncio.wait_for(gate_b[0].wait(), timeout=5)

        gate_a[1].set()
        assert await task_a is False
        assert vm.state.test_state == "running"
        message = vm.state.message
        assert message is not None
        assert message.key == "model_connection_test_running"

        gate_b[1].set()
        assert await task_b is True
        assert vm.state.test_state == "success"

    async def test_field_edit_after_success_invalidates_result(self):
        """成功后再改执行字段：未测试的新配置不得继续显示 success。"""
        vm = _make_vm(_make_service(), synthetic_adapters={"litellm_chat": _StubAdapter()})
        _fill_litellm(vm)
        assert await vm.test() is True
        assert vm.state.test_state == "success"

        vm.update_api_base("https://other.example.com/v1")

        assert vm.state.test_state == "idle"
        assert vm.state.message is None

    async def test_field_edit_after_failure_clears_result(self):
        vm = _make_vm(
            _make_service(),
            synthetic_adapters={"litellm_chat": _StubAdapter(error=RuntimeError("boom"))},
        )
        _fill_litellm(vm)
        assert await vm.test() is False
        assert vm.state.test_state == "failed"

        vm.update_model("gpt-4o-mini")

        assert vm.state.test_state == "idle"
        assert vm.state.message is None

    async def test_same_value_rewrite_preserves_result(self):
        """同值字段重写（输入框重复回填）不失效，保留当前测试结论。"""
        vm = _make_vm(_make_service(), synthetic_adapters={"litellm_chat": _StubAdapter()})
        _fill_litellm(vm)
        assert await vm.test() is True

        vm.update_model("gpt-4o")

        assert vm.state.test_state == "success"
        message = vm.state.message
        assert message is not None
        assert message.key == "model_connection_test_success"

    async def test_disposed_late_result_is_not_published(self):
        """页面卸载后远端迟到返回：不写 state、不通知订阅者。"""
        svc = _make_service()
        adapter = _LateResultAdapter()
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        _fill_litellm(vm)
        delivered: list[ModelConnectionsState] = []
        vm.subscribe(delivered.append)

        task = asyncio.create_task(vm.test())
        await asyncio.wait_for(adapter.entered.wait(), timeout=5)
        vm.dispose()
        state_after_dispose = vm.state
        delivered_before_release = len(delivered)

        adapter.release.set()
        assert await task is False

        assert len(delivered) == delivered_before_release
        assert vm.state == state_after_dispose
        assert vm.state.test_state == "idle"


# --- Egress commands ---


class TestEgress:
    async def test_grant_egress_forwards_and_refreshes(self):
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        ok = await vm.grant_egress("c1", "target-fp", "stock_analysis")
        assert ok is True
        svc.grant_egress.assert_awaited_once()

    async def test_grant_egress_defaults_to_snapshot_scope_version(self):
        """F23-001：缺省 scope_version 取当前快照世代，不硬编码 1。"""
        svc = _make_service(_snapshot(connections=(_conn(),), security_scope_version=3))
        vm = _make_vm(svc)
        await vm.load()

        ok = await vm.grant_egress("c1", "target-fp", "stock_analysis")

        args = svc.grant_egress.await_args.args
        assert ok is True
        assert args[:5] == ("c1", "target-fp", "stock_analysis", 3, vm.state.config_revision)
        assert isinstance(args[5], str) and args[5]  # operation_id 非空

    async def test_grant_egress_explicit_scope_version_wins(self):
        """显式传入 scope_version 时按其值签发（受控迁移 / 历史世代场景）。"""
        svc = _make_service(_snapshot(connections=(_conn(),), security_scope_version=3))
        vm = _make_vm(svc)
        await vm.load()

        ok = await vm.grant_egress("c1", "target-fp", "stock_analysis", scope_version=2)

        assert ok is True
        assert svc.grant_egress.await_args.args[3] == 2

    async def test_revoke_egress_forwards(self):
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        ok = await vm.revoke_egress("g1")
        assert ok is True
        svc.revoke_egress.assert_awaited_once()


class TestEgressCommitUnknownReceipt:
    """MC-02：安全命令的未知回执恢复只清恢复旗标，不把未保存草稿标为已保存。"""

    @pytest.mark.parametrize("command", ["grant", "revoke"])
    async def test_committed_egress_receipt_keeps_dirty_draft(self, vm, filled_litellm_draft, command):
        unknown = ConfigurationSaveOutcome(status="commit_unknown")
        vm._service.grant_egress.return_value = unknown  # noqa: SLF001
        vm._service.revoke_egress.return_value = unknown  # noqa: SLF001
        before = vm.state.draft

        if command == "grant":
            assert await vm.grant_egress("c1", "target-fp", "stock_analysis") is False
        else:
            assert await vm.revoke_egress("g1") is False

        st = vm.state
        assert st.save_state == "commit_unknown"
        assert st.commit_unknown_pending is True
        assert vm._pending_operation_kind == "egress"  # noqa: SLF001

        vm._service.resolve_save_outcome.return_value = ConfigurationSaveOutcome(  # noqa: SLF001
            status="committed", current_revision=3
        )
        assert await vm.resolve_commit_unknown() is True

        st = vm.state
        assert st.save_state == "idle"
        assert st.commit_unknown_pending is False
        assert st.dirty is True
        assert st.editor_open is True
        assert st.draft == before
        assert st.message is not None and st.message.key == "model_connection_egress_updated"
        assert vm._pending_operation_id is None  # noqa: SLF001
        assert vm._pending_operation_kind is None  # noqa: SLF001

    async def test_committed_egress_receipt_without_draft_stays_idle(self, vm):
        """无草稿修改时恢复同样不伪造已保存态（dirty / 编辑器保持原样）。"""
        vm._service.grant_egress.return_value = ConfigurationSaveOutcome(status="commit_unknown")  # noqa: SLF001
        assert await vm.grant_egress("c1", "target-fp", "stock_analysis") is False

        vm._service.resolve_save_outcome.return_value = ConfigurationSaveOutcome(  # noqa: SLF001
            status="committed", current_revision=3
        )
        assert await vm.resolve_commit_unknown() is True

        st = vm.state
        assert st.save_state == "idle"
        assert st.commit_unknown_pending is False
        assert st.dirty is False
        assert st.editor_open is False


# --- Egress queries（§4.3 授权摘要查询） ---


def _grant(
    grant_id: str = "g1",
    connection_id: str = "c1",
    purpose: str = "stock_analysis",
    target_fingerprint: str = "https://api.openai.com:443/v1",
    scope_version: int = 1,
    confirmed_at: str = "2026-10-19T00:00:00+00:00",
    revoked_at: str | None = None,
) -> dict:
    return {
        "grant_id": grant_id,
        "connection_id": connection_id,
        "target_fingerprint": target_fingerprint,
        "purpose": purpose,
        "scope_version": scope_version,
        "confirmed_at": confirmed_at,
        "revoked_at": revoked_at,
    }


class TestEgressQueries:
    async def test_connection_target_normalizes_remote(self):
        svc = _make_service(_snapshot(connections=(_conn(connection_id="c1"),)))
        vm = _make_vm(svc)
        await vm.load()
        assert vm.connection_target("c1") == "https://api.openai.com:443/v1"

    async def test_connection_target_ipv6_literal_is_bracketed(self):
        """T1：VM 统一 import core 正本后，IPv6 字面量带方括号且跳过 IDNA。"""
        svc = _make_service(_snapshot(connections=(_conn(connection_id="c1", api_base="http://[::1]:8080/v1"),)))
        vm = _make_vm(svc)
        await vm.load()
        assert vm.connection_target("c1") == "http://[::1]:8080/v1"

    async def test_connection_target_local_adapter_is_none(self):
        svc = _make_service(
            _snapshot(connections=(_conn(connection_id="c1", adapter_kind="gguf_sentiment", api_base=None),))
        )
        vm = _make_vm(svc)
        await vm.load()
        assert vm.connection_target("c1") is None

    async def test_connection_target_unknown_id_is_none(self, vm):
        await vm.load()
        assert vm.connection_target("missing") is None

    async def test_grants_for_filters_purpose_and_revoked(self):
        svc = _make_service(
            _snapshot(
                connections=(_conn(connection_id="c1"), _conn(connection_id="c2")),
                security_grants=(
                    _grant(grant_id="g1", connection_id="c1", purpose="stock_analysis"),
                    _grant(grant_id="g2", connection_id="c1", purpose="news_risk"),
                    _grant(grant_id="g3", connection_id="c2", purpose="stock_analysis"),
                    _grant(
                        grant_id="g4",
                        connection_id="c1",
                        purpose="stock_analysis",
                        revoked_at="2026-10-19T01:00:00+00:00",
                    ),
                ),
            )
        )
        vm = _make_vm(svc)
        await vm.load()

        active = vm.grants_for("c1", "stock_analysis")
        assert tuple(g["grant_id"] for g in active) == ("g1",)
        assert vm.grants_for("c2", "news_risk") == ()
        assert tuple(g["grant_id"] for g in vm.grants_for("c1", "news_risk")) == ("g2",)

    async def test_grants_for_filters_mismatched_target(self):
        """R07/T2：授权摘要按当前规范化目标筛选——grant 不属于当前目标不展示。

        运行链路同构：grant.target_fingerprint 与 candidate.target_fingerprint
        均为 normalize_egress_target 规范化目标（authorize_attempt 严格匹配）。
        """
        svc = _make_service(
            _snapshot(
                connections=(
                    _conn(connection_id="c1", api_base="https://api.openai.com/v1"),
                    _conn(connection_id="c2", api_base="https://relay.example.com/v1"),
                ),
                security_grants=(
                    # c1 当前目标的有效 grant（展示）
                    _grant(grant_id="g1", connection_id="c1", purpose="stock_analysis"),
                    # c1 的旧目标 grant（api_base 改址前签发，不展示）
                    _grant(
                        grant_id="g2",
                        connection_id="c1",
                        purpose="stock_analysis",
                        target_fingerprint="https://old.example.com:443/v1",
                    ),
                    # 同连接但冒充 c2 目标的 grant（同 id / 同用途、目标失配，不展示）
                    _grant(
                        grant_id="g3",
                        connection_id="c1",
                        purpose="stock_analysis",
                        target_fingerprint="https://relay.example.com:443/v1",
                    ),
                ),
            )
        )
        vm = _make_vm(svc)
        await vm.load()

        assert tuple(g["grant_id"] for g in vm.grants_for("c1", "stock_analysis")) == ("g1",)

    async def test_grants_for_filters_stale_scope_version(self):
        """R07/T2：授权摘要按当前授权范围世代筛选——旧世代 grant 不展示。"""
        svc = _make_service(
            _snapshot(
                connections=(_conn(connection_id="c1"),),
                security_grants=(
                    # 当前世代（1）grant（展示）
                    _grant(grant_id="g1", connection_id="c1", purpose="stock_analysis", scope_version=1),
                    # 旧世代 grant（不展示）
                    _grant(grant_id="g2", connection_id="c1", purpose="stock_analysis", scope_version=0),
                    # 未来世代 grant（不展示）
                    _grant(grant_id="g3", connection_id="c1", purpose="stock_analysis", scope_version=2),
                    # 缺 scope_version 字段的旧数据（不展示，fail-closed）
                    {
                        "grant_id": "g4",
                        "connection_id": "c1",
                        "purpose": "stock_analysis",
                        "target_fingerprint": "https://api.openai.com:443/v1",
                        "confirmed_at": "2026-10-19T00:00:00+00:00",
                        "revoked_at": None,
                    },
                ),
            )
        )
        vm = _make_vm(svc)
        await vm.load()

        assert tuple(g["grant_id"] for g in vm.grants_for("c1", "stock_analysis")) == ("g1",)

    async def test_grants_for_follows_current_scope_generation(self):
        """快照 security_scope_version 轮转后，摘要随当前世代切换（联动）。"""
        svc = _make_service(
            _snapshot(
                connections=(_conn(connection_id="c1"),),
                security_grants=(_grant(grant_id="g1", connection_id="c1", purpose="stock_analysis", scope_version=2),),
                security_scope_version=2,
            )
        )
        vm = _make_vm(svc)
        await vm.load()
        assert tuple(g["grant_id"] for g in vm.grants_for("c1", "stock_analysis")) == ("g1",)

    async def test_grants_for_local_connection_returns_empty(self):
        """本地连接（无有效目标）返回空 tuple，诚实表示无有效授权（R21）。"""
        svc = _make_service(
            _snapshot(
                connections=(_conn(connection_id="c1", adapter_kind="gguf_chat", api_base=None),),
                security_grants=(_grant(grant_id="g1", connection_id="c1", purpose="stock_analysis"),),
            )
        )
        vm = _make_vm(svc)
        await vm.load()
        assert vm.grants_for("c1", "stock_analysis") == ()

    async def test_connection_requires_egress_by_adapter_kind(self):
        """R07/T2：本地 / egress 判定一律经 core 正本 adapter_kind_requires_egress。"""
        svc = _make_service(
            _snapshot(
                connections=(
                    _conn(connection_id="c1", adapter_kind="litellm_chat"),
                    _conn(connection_id="c2", adapter_kind="gguf_chat", api_base=None),
                    _conn(connection_id="c3", adapter_kind="gguf_sentiment", api_base=None),
                    _conn(connection_id="c4", adapter_kind="unknown_future_kind"),
                ),
            )
        )
        vm = _make_vm(svc)
        await vm.load()

        assert vm.connection_requires_egress("c1") is True
        assert vm.connection_requires_egress("c2") is False
        assert vm.connection_requires_egress("c3") is False
        # fail-closed：未知 kind（含新增未登记类型）要求 egress
        assert vm.connection_requires_egress("c4") is True
        # fail-closed：连接不存在（未知身份）不放宽
        assert vm.connection_requires_egress("missing") is True


# --- Draft entry / merge（§11.6 向导原子提交公开入口） ---


class TestDraftConnectionEntry:
    async def test_filled_draft_yields_entry_with_monotonic_revision(self):
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("New Conn")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_api_base("https://api.example.com/v1")
        vm.update_credential("sk-new")

        entry = await vm.draft_connection_entry("op-1")

        assert entry is not None
        assert entry["name"] == "New Conn"
        assert entry["model"] == "gpt-4o"
        assert entry["connection_revision"] == 1
        assert entry["credential_ref"] == "keyring:new"
        assert entry["credential_version"] == "v-new"
        svc.prepare_credential_version.assert_awaited_once_with("op-1", "sk-new")

    async def test_existing_connection_revision_increments(self):
        svc = _make_service(_snapshot(connections=(_conn(connection_id="c1"),)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_model("gpt-4o-mini")  # 执行指纹变化 → revision +1

        entry = await vm.draft_connection_entry("op-2")

        assert entry is not None
        assert entry["connection_id"] == "c1"
        assert entry["connection_revision"] == 2

    async def test_empty_name_yields_none(self, vm):
        await vm.load()
        vm.start_add()
        assert await vm.draft_connection_entry("op-1") is None

    async def test_draft_connection_id_stable_across_repeated_commits(self):
        """草稿连接标识在草稿生命周期内稳定：向导返回本步再次保存不追加重复连接。

        回归：向导「保存并继续」成功后仅刷新已提交基线、不清草稿；若草稿标识每次
        提交都新生成，再次保存会把同一连接追加成第二份。故草稿标识必须稳定，
        同一草稿经 ``merged_connections`` 覆盖而非追加。
        """
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("New Conn")
        vm.update_model("gpt-4o")

        first = await vm.draft_connection_entry("op-1")
        second = await vm.draft_connection_entry("op-1")

        assert first is not None and second is not None
        assert first["connection_id"]  # 非空稳定标识
        assert first["connection_id"] == second["connection_id"]
        # 模拟首次提交后已提交基线含该连接：再次保存应覆盖原行，不产生重复
        vm._raw_connections = (dict(first),)
        merged = vm.merged_connections(second)
        assert [c["connection_id"] for c in merged] == [first["connection_id"]]


class TestMergedConnections:
    async def test_entry_none_returns_copies_of_committed(self):
        svc = _make_service(_snapshot(connections=(_conn(connection_id="c1", name="Existing"),)))
        vm = _make_vm(svc)
        await vm.load()

        merged = vm.merged_connections(None)
        assert [c["connection_id"] for c in merged] == ["c1"]
        merged[0]["name"] = "Mutated"
        assert vm.merged_connections(None)[0]["name"] == "Existing"

    async def test_same_id_entry_overwrites_in_place(self):
        svc = _make_service(
            _snapshot(connections=(_conn(connection_id="c1", name="Old"), _conn(connection_id="c2", name="Other")))
        )
        vm = _make_vm(svc)
        await vm.load()

        merged = vm.merged_connections({"connection_id": "c1", "name": "Renamed"})
        assert [c["connection_id"] for c in merged] == ["c1", "c2"]
        assert merged[0] == {"connection_id": "c1", "name": "Renamed"}

    async def test_new_id_entry_appended(self):
        svc = _make_service(_snapshot(connections=(_conn(connection_id="c1", name="Old"),)))
        vm = _make_vm(svc)
        await vm.load()

        merged = vm.merged_connections({"connection_id": "c-new", "name": "Fresh"})
        assert [c["connection_id"] for c in merged] == ["c1", "c-new"]
        assert merged[-1] == {"connection_id": "c-new", "name": "Fresh"}


class TestWizardDraftOption:
    """F13：阶段内草稿注入形态（纯内存，供场景选择器 attach）。"""

    async def test_empty_name_returns_none(self, vm):
        await vm.load()
        vm.start_add()
        assert vm.wizard_draft_option() is None

    async def test_named_draft_returns_option_shape(self, vm):
        await vm.load()
        vm.start_add()
        vm.update_name("New Conn")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_api_base("https://api.example.com/v1")

        option = vm.wizard_draft_option()

        assert option is not None
        # 能力留空：草稿未经验证，选择器按 unknown 展示，不臆造支持态（R21）
        assert set(option.keys()) == {
            "connection_id",
            "name",
            "adapter_kind",
            "provider",
            "model",
            "enabled",
            "billing",
            "connection_revision",
        }
        assert option["name"] == "New Conn"
        assert option["adapter_kind"] == "litellm_chat"
        assert option["provider"] == "openai"
        assert option["model"] == "gpt-4o"
        assert option["enabled"] is True
        assert option["connection_revision"] == 1
        assert option["connection_id"]  # 稳定非空标识

    async def test_option_id_matches_draft_entry_id(self):
        """注入候选 id 与提交时的连接 id 同源，提交后候选不悬空。"""
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("New Conn")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_credential("sk-new")

        option = vm.wizard_draft_option()
        entry = await vm.draft_connection_entry("op-1")

        assert option is not None and entry is not None
        assert option["connection_id"] == entry["connection_id"]


# --- Dispose ---


class TestDispose:
    def test_dispose_clears_sensitive_draft(self, vm):
        vm.start_add()
        vm.update_name("Secret Conn")
        vm.update_credential("sk-secret")

        vm.dispose()

        st = vm.state
        assert st.draft.credential_api_key == ""
        assert st.editor_open is False
        assert st.selected_connection_id is None
        assert vm.disposed is True

    def test_dispose_resets_test_state(self, vm):
        """F40：单次测试挂起中被 dispose 后，test_state 不残留 TEST_RUNNING。"""
        vm.start_add()
        vm._set_state(test_state="running")

        vm.dispose()

        assert vm.state.test_state == "idle"


# --- F40：dispose 管理在途任务（cancellable 取消 / committing 放行） ---


class TestDisposeInflightTasks:
    """F40 回归：页面卸载（dispose）取消在途测试/加载任务；提交中的保存放行。"""

    @pytest.mark.asyncio
    async def test_dispose_cancels_inflight_test(self):
        """单次测试挂起在 begin_synthetic_test 时页面卸载 → 任务被取消（不再继续烧凭据）。"""
        import asyncio

        # test() 前置要求 synthetic_adapters 非 None（否则提前返回 TEST_FAILED），
        # 故直接构造带适配器表的 VM（默认 vm fixture 不注入适配器表）。
        vm = _make_vm(_make_service(), synthetic_adapters={"litellm_chat": _StubAdapter()})
        vm.start_add()
        vm.update_name("New Conn")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_api_base("https://api.example.com/v1")
        svc = vm._service
        gate = asyncio.Event()
        release = asyncio.Event()

        async def hang_on_gate(*args, **kwargs):
            gate.set()
            await release.wait()
            raise AssertionError("cancelled test must not reach executor result")

        svc.begin_synthetic_test = AsyncMock(side_effect=hang_on_gate)

        task = asyncio.create_task(vm.test())
        await gate.wait()  # 测试已挂起（登记完成）
        vm.dispose()

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task.cancelled()
        svc.begin_synthetic_test.assert_awaited_once()  # 确认挂起发生在测试入口而非提前返回

    @pytest.mark.asyncio
    async def test_dispose_leaves_committing_save_running(self, filled_litellm_draft):
        """保存已进入提交（save_draft 挂起中）页面卸载 → 不取消，写流程自然完成落库。"""
        import asyncio

        vm = filled_litellm_draft
        svc = vm._service
        gate = asyncio.Event()
        release = asyncio.Event()

        async def hang_on_save(*args, **kwargs):
            gate.set()
            await release.wait()
            return ConfigurationSaveOutcome(status="committed", current_revision=2, committed_revision=2)

        svc.save_draft = AsyncMock(side_effect=hang_on_save)

        task = asyncio.create_task(vm.save())
        await gate.wait()  # save_draft 已挂起（committing 阶段）
        vm.dispose()

        release.set()
        assert await task is True  # 未被取消，提交完成
        assert not task.cancelled()
        svc.save_draft.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_dispose_cancels_inflight_save_before_commit(self, filled_litellm_draft):
        """保存仍在凭据准备阶段（未进入提交）页面卸载 → 任务被取消（安全窗口）。"""
        import asyncio

        vm = filled_litellm_draft
        # prepare_credential_version 仅在凭据非空时被调用（_resolve_credential 分支），
        # 必须显式填入凭据才能挂起在 cancellable 阶段。
        vm.update_credential("sk-new-key")
        svc = vm._service
        gate = asyncio.Event()
        release = asyncio.Event()

        async def hang_on_credential(*args, **kwargs):
            gate.set()
            await release.wait()
            return ("keyring:new", "v-new")

        svc.prepare_credential_version = AsyncMock(side_effect=hang_on_credential)

        task = asyncio.create_task(vm.save())
        await gate.wait()  # 凭据准备挂起（cancellable 阶段）
        vm.dispose()

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task.cancelled()
        svc.save_draft.assert_not_awaited()  # 从未进入提交阶段


# --- F32：表单映射闭合（timeout / n_ctx / 按计量单位验价） ---


class TestFormPayloadClosure:
    async def test_minimal_gguf_chat_payload_passes_real_compatibility(self):
        """回归（P08 消除）：UI 必填最小 GGUF chat 即可执行——payload 带显式 n_ctx。

        仅填表单可见必填项（名称 + 对话模型路径），落盘 payload 必须被真实兼容
        函数（``ModelCompatibilityService.resolve_execution_params``）接受。
        """
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Local Chat")
        vm.update_adapter_kind("gguf_chat")
        vm.update_dialog_model_path("dialog.gguf")

        assert await vm.save() is True

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["adapter_options"]["n_ctx"] == 4096
        decision = ModelCompatibilityService().resolve_execution_params(conn)
        assert decision.compatible is True
        assert decision.reason is None

    async def test_minimal_gguf_sentiment_payload_passes_real_compatibility(self):
        """回归（P08 消除）：UI 必填最小 GGUF sentiment（三路径）同样通过真实兼容函数。"""
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Local Sentiment")
        vm.update_adapter_kind("gguf_sentiment")
        vm.update_encoder_model_path("enc.gguf")
        vm.update_head_path("head.npz")
        vm.update_tokenizer_path("tok.json")

        assert await vm.save() is True

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["adapter_options"]["n_ctx"] == 4096
        decision = ModelCompatibilityService().resolve_execution_params(conn)
        assert decision.compatible is True
        assert decision.reason is None

    async def test_existing_gguf_n_ctx_preserved_on_edit(self):
        """读取重开保真：磁盘已有合法 n_ctx（如手配 2048）编辑保存不被默认值覆盖。"""
        raw = _conn(connection_id="c1", adapter_kind="gguf_chat", api_base=None)
        raw["adapter_options"] = {"dialog_model_path": "dialog.gguf", "n_ctx": 2048}
        svc = _make_service(_snapshot(connections=(raw,)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")

        assert await vm.save() is True

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["adapter_options"]["n_ctx"] == 2048

    async def test_timeout_roundtrip_600_via_reload(self):
        """回归：timeout=600 保存 → 重载草稿仍为 600 → 再保存仍进入 adapter_options["timeout"]。"""
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Cloud")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_timeout_seconds("600")

        assert await vm.save() is True

        saved = dict(svc.save_draft.await_args.args[0]["connections"][0])
        assert saved["adapter_options"]["timeout"] == 600.0

        # 模拟磁盘回读重开（编辑既有连接）
        svc2 = _make_service(_snapshot(connections=(saved,)))
        vm2 = _make_vm(svc2)
        await vm2.load()
        vm2.edit(str(saved["connection_id"]))
        assert vm2.state.draft.timeout_seconds == "600"

        assert await vm2.save() is True
        reloaded = svc2.save_draft.await_args.args[0]["connections"][0]
        assert reloaded["adapter_options"]["timeout"] == 600.0

    async def test_timeout_blank_not_written(self):
        """R21：timeout 未填不伪装——adapter_options 不写入 timeout 键。"""
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Cloud")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")

        assert await vm.save() is True

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert "timeout" not in conn["adapter_options"]

    async def test_capability_fields_roundtrip(self):
        """P0-5：思考档位与图像能力字段保存 → 重载草稿 → 再保存保持一致。"""
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Cloud")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_thinking_effort("high")
        vm.update_thinking_summary("true")
        vm.update_supports_image_input("true")
        vm.update_image_media_types("image/png,image/jpeg")

        assert await vm.save() is True

        saved = dict(svc.save_draft.await_args.args[0]["connections"][0])
        assert saved["thinking"] == {"effort": "high", "summary": True}
        assert saved["supports_image_input"] is True
        assert saved["supports_image_media_types"] == ["image/png", "image/jpeg"]

        svc2 = _make_service(_snapshot(connections=(saved,)))
        vm2 = _make_vm(svc2)
        await vm2.load()
        vm2.edit(str(saved["connection_id"]))
        assert vm2.state.draft.thinking_effort == "high"
        assert vm2.state.draft.thinking_summary == "true"
        assert vm2.state.draft.supports_image_input == "true"
        assert vm2.state.draft.supports_image_media_types == "image/png,image/jpeg"

        assert await vm2.save() is True
        assert svc2.save_draft.await_args.args[0]["connections"][0]["thinking"] == {"effort": "high", "summary": True}

    async def test_capability_fields_unset_are_none(self):
        """R21：未声明不伪装——thinking / 图像能力落盘为 None，不填默认值。"""
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Cloud")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")

        assert await vm.save() is True

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["thinking"] is None
        assert conn["supports_image_input"] is None
        assert conn["supports_image_media_types"] is None

    async def test_thinking_change_increments_connection_revision(self):
        """思考档位属能力指纹：变更连接修订单调 +1。"""
        svc = _make_service(_snapshot(connections=(_conn(connection_id="c1"),)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_thinking_effort("high")

        entry = await vm.draft_connection_entry("op-3")

        assert entry is not None
        assert entry["connection_id"] == "c1"
        assert entry["connection_revision"] == 2

    async def test_display_name_only_keeps_connection_revision(self):
        """仅改显示名不影响指纹（思考字段加入后仍保持既有语义）。"""
        svc = _make_service(_snapshot(connections=(_conn(connection_id="c1"),)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_name("Renamed")

        entry = await vm.draft_connection_entry("op-4")

        assert entry is not None
        assert entry["name"] == "Renamed"
        assert entry["connection_revision"] == 1

    async def test_invalid_image_media_type_blocks_save(self):
        """P0-5：非白名单 MIME 在静态校验拦截，不进入落盘（不静默丢弃）。"""
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Cloud")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_image_media_types("image/webp")

        assert "model_connection_error_image_media_invalid" in vm.validate_draft()
        assert await vm.save() is False
        svc.save_draft.assert_not_awaited()

    async def test_timeout_clamped_to_min(self):
        """timeout 低于下限 clamp 至 1.0s（负值/零不可执行，落盘即有效值）。"""
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Cloud")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_timeout_seconds("0.2")

        assert await vm.save() is True

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["adapter_options"]["timeout"] == 1.0

    @pytest.mark.parametrize("raw", ["inf", "nan", "abc", "-"])
    async def test_timeout_non_finite_or_garbage_not_written(self, raw):
        """非有限/非法输入不落盘（不伪装，R21；inf/nan 会破坏严格 JSON 往返）。"""
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Cloud")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_timeout_seconds(raw)

        assert await vm.save() is True

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert "timeout" not in conn["adapter_options"]

    async def test_encoder_price_only_required_for_encoder_unit(self):
        """回归：分类费用型仅 encoder 单价可保存——不再要求 input 单价。"""
        svc = _make_service()
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_name("Local Sentiment")
        vm.update_adapter_kind("gguf_sentiment")
        vm.update_encoder_model_path("enc.gguf")
        vm.update_head_path("head.npz")
        vm.update_tokenizer_path("tok.json")
        vm.update_billing_mode("estimate_cost")
        vm.update_encoder_price("0.8")
        # 不填 input_price_per_m

        assert vm.validate_draft() == ()

        assert await vm.save() is True
        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["billing"]["pricing_unit"] == "encoder_input_tokens"
        assert conn["billing"]["encoder_price_per_m"] == "0.8"
        assert conn["billing"]["input_price_per_m"] is None

    async def test_encoder_price_missing_still_required(self):
        """分类费用型 estimate_cost 缺 encoder 单价仍拦截（不放松校验）。"""
        vm = _make_vm(_make_service())
        await vm.load()
        vm.start_add()
        vm.update_name("Local Sentiment")
        vm.update_adapter_kind("gguf_sentiment")
        vm.update_encoder_model_path("enc.gguf")
        vm.update_head_path("head.npz")
        vm.update_tokenizer_path("tok.json")
        vm.update_billing_mode("estimate_cost")

        errors = vm.validate_draft()
        assert "model_connection_error_price_required" in errors

    async def test_litellm_estimate_cost_requires_input_price(self):
        """llm_tokens 计量路径不回归：estimate_cost 缺 input 单价仍拦截。"""
        vm = _make_vm(_make_service())
        await vm.load()
        vm.start_add()
        vm.update_name("Cloud")
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        vm.update_billing_mode("estimate_cost")
        vm.update_output_price("2.0")  # 只填输出价

        errors = vm.validate_draft()
        assert "model_connection_error_price_required" in errors


# --- F30: 重基（rebase）---


class TestRebaseSnapshot:
    @pytest.mark.asyncio
    async def test_rebase_updates_baseline_and_keeps_draft(self):
        """场景域提交后重基：CAS revision 前移，编辑中的草稿逐字段保留（F30）。"""
        svc = _make_service(_snapshot(revision=1, connections=(_conn(),), scenario_routes=(_route(),)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_name("Renamed")  # 草稿分叉
        assert vm.state.dirty is True

        svc.get_snapshot = AsyncMock(
            return_value=_snapshot(
                revision=6,
                connections=(_conn(), _conn("c2", name="New Conn")),
                scenario_routes=(_route(),),
            )
        )
        ok = await vm.rebase_snapshot()

        assert ok is True
        # CAS 基线前移 + 行刷新（含新连接 c2）
        assert vm.state.config_revision == 6
        assert [r.connection_id for r in vm.state.connections] == ["c1", "c2"]
        # 草稿保留：编辑器开、dirty、改名不丢（F30 回归标准——无丢草稿）
        assert vm.state.editor_open is True
        assert vm.state.dirty is True
        assert vm.state.draft.name == "Renamed"

    @pytest.mark.asyncio
    async def test_rebase_resolves_conflict_to_idle(self):
        svc = _make_service(_snapshot(revision=1, connections=(_conn(),)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_name("Renamed")
        svc.save_draft = AsyncMock(side_effect=ModelConfigurationConflictError(5, 6))
        await vm.save()
        assert vm.state.save_state == "conflict"

        svc.get_snapshot = AsyncMock(return_value=_snapshot(revision=6, connections=(_conn(),)))
        ok = await vm.rebase_snapshot()

        assert ok is True
        assert vm.state.save_state == "idle"  # 冲突就地恢复（新基线可重试）
        assert vm.state.message is None
        assert vm.state.draft.name == "Renamed"  # 草稿保留

    @pytest.mark.asyncio
    async def test_rebase_keeps_validation_error_state(self):
        """SAVE_ERROR 含验证失败语义，重基不清（R21：错误提示仍真实）。"""
        svc = _make_service(_snapshot(revision=1, connections=(_conn(),)))
        vm = _make_vm(svc)
        await vm.load()
        vm.start_add()
        vm.update_billing_mode("estimate_cost")  # 缺单价 → 验证失败
        await vm.save()
        assert vm.state.save_state == "error"
        assert vm.state.validation_errors != ()

        svc.get_snapshot = AsyncMock(return_value=_snapshot(revision=6, connections=(_conn(),)))
        ok = await vm.rebase_snapshot()

        assert ok is True
        assert vm.state.save_state == "error"  # 不清验证失败态
        assert vm.state.validation_errors != ()

    @pytest.mark.asyncio
    async def test_rebase_failure_returns_false_and_keeps_state(self):
        svc = _make_service(_snapshot(revision=1, connections=(_conn(),)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        before = vm.state
        svc.get_snapshot = AsyncMock(side_effect=RuntimeError("boom"))

        ok = await vm.rebase_snapshot()

        assert ok is False  # 不伪装成功（R21）
        assert vm.state is before

    @pytest.mark.asyncio
    async def test_rebase_r2_cancelled_error_propagates(self):
        svc = _make_service(_snapshot(revision=1, connections=(_conn(),)))
        vm = _make_vm(svc)
        await vm.load()
        before = vm.state
        svc.get_snapshot = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.rebase_snapshot()
        assert isinstance(exc_info.value, asyncio.CancelledError)  # 显式断言取消类型
        assert svc.get_snapshot.await_count == 1  # 取消发生在读快照中（非入口短路）
        assert vm.state is before  # 取消未产生部分状态更新


# --- D16-003：刷新代次门控（乱序刷新不得回退展示与 CAS 基线）---


class TestRefreshGeneration:
    """刷新 A(r) 停在注入用量 loader 边界，B(r+1) 完成后释放 A：旧快照整体丢弃。"""

    async def test_slow_earlier_refresh_does_not_roll_back_newer_snapshot(self):
        gate = asyncio.Event()
        a_at_loader = asyncio.Event()
        usage_calls = 0

        async def loader() -> UsageCostSummary:
            nonlocal usage_calls
            usage_calls += 1
            if usage_calls == 1:
                a_at_loader.set()
                await gate.wait()  # A 停在真实注入 loader 边界
                return UsageCostSummary(known_cost_cny="1.00")
            return UsageCostSummary(known_cost_cny="2.00")

        grant_b = {
            "connection_id": "c2",
            "purpose": "model_call",
            "target_fingerprint": "https://b.example.com",
            "scope_version": 2,
            "revoked_at": None,
        }
        snap_a = _snapshot(
            revision=3,
            connections=(_conn("c1", name="A Conn"),),
            scenario_routes=(_route(candidates=("c1",)),),
        )
        snap_b = _snapshot(
            revision=4,
            connections=(_conn("c2", name="B Conn"),),
            scenario_routes=(_route(candidates=("c2",)),),
            security_grants=(grant_b,),
            security_scope_version=2,
        )
        svc = _make_service(snap_a)
        svc.get_snapshot = AsyncMock(side_effect=[snap_a, snap_b, snap_b])
        vm = _make_vm(svc, usage_summary_loader=loader)
        vm.start_add()
        vm.update_name("Kept Draft")

        task_a = asyncio.create_task(vm.rebase_snapshot())
        await a_at_loader.wait()  # A 已取得 r=3 且未提交任何状态
        assert await vm.rebase_snapshot() is True  # B 提交 r+1
        gate.set()
        assert await task_a is False  # 旧刷新如实返回未采纳

        st = vm.state
        assert st.config_revision == 4
        assert [r.connection_id for r in st.connections] == ["c2"]
        assert st.connections[0].name == "B Conn"
        assert st.summary.known_cost_cny == "2.00"
        assert st.draft.name == "Kept Draft"  # 草稿保留
        # raw 元数据与公开状态同代（均为 B）
        assert [str(c["connection_id"]) for c in vm._raw_connections] == ["c2"]  # noqa: SLF001
        assert [str(r["scenario_id"]) for r in vm._raw_routes] == ["stock_analysis"]  # noqa: SLF001
        assert [r["candidates"] for r in vm._raw_routes] == [["c2"]]  # noqa: SLF001
        assert [g["target_fingerprint"] for g in vm._raw_grants] == ["https://b.example.com"]  # noqa: SLF001
        assert vm._ref_counts == {"c2": 1}  # noqa: SLF001
        assert vm._security_scope_version == 2  # noqa: SLF001

        # 后续保存使用 B 的一致基线（修订 + routes 均不回退）
        vm.update_model("gpt-4o")
        vm.update_provider("openai")
        assert await vm.save() is True
        payload, expected_revision, _op = svc.save_draft.await_args.args
        assert expected_revision == 4
        assert payload["config_revision"] == 4
        assert [r["candidates"] for r in payload["scenario_routes"]] == [["c2"]]
        assert str(payload["connections"][0]["connection_id"]) == "c2"

    async def test_stale_revision_snapshot_is_not_adopted(self):
        """最新代次但修订更旧：不回退已前移的 CAS 基线（R22 单调性）。"""
        snap_new = _snapshot(revision=5, connections=(_conn("c1", name="New"),))
        snap_old = _snapshot(revision=3, connections=(_conn("c1", name="Old"),))
        svc = _make_service(snap_new)
        svc.get_snapshot = AsyncMock(side_effect=[snap_new, snap_old])
        vm = _make_vm(svc)
        await vm.load()
        before = vm.state

        assert await vm.rebase_snapshot() is False
        assert vm.state is before
        assert [str(c["name"]) for c in vm._raw_connections] == ["New"]  # noqa: SLF001

    async def test_usage_degradation_still_adopts_rows_with_unknown_cost(self):
        """用量查询失败降级（空摘要）：行照常采纳，费用保持未知而非伪零（R21）。"""

        async def degraded() -> UsageCostSummary:
            return UsageCostSummary()

        vm = _make_vm(_make_service(_snapshot(revision=2, connections=(_conn("c1"),))), usage_summary_loader=degraded)
        assert await vm.rebase_snapshot() is True
        st = vm.state
        assert st.config_revision == 2
        assert [r.connection_id for r in st.connections] == ["c1"]
        assert st.summary.known_cost_cny is None
        assert st.summary.unpriced_count is None

    async def test_usage_loader_failure_does_not_publish_partial_snapshot(self):
        """loader 抛错：不留下已写 raw / 部分公开状态，重基如实失败。"""

        async def failing() -> UsageCostSummary:
            raise RuntimeError("usage unavailable")

        vm = _make_vm(_make_service(_snapshot(revision=2, connections=(_conn("c1"),))), usage_summary_loader=failing)
        before = vm.state

        assert await vm.rebase_snapshot() is False
        assert vm.state is before
        assert vm._raw_connections == ()  # noqa: SLF001
        assert vm._ref_counts == {}  # noqa: SLF001

    async def test_dispose_while_refresh_in_flight_discards_result(self):
        """dispose 后完成的刷新不得写 raw / 公开 state。"""
        gate = asyncio.Event()
        at_loader = asyncio.Event()

        async def loader() -> UsageCostSummary:
            at_loader.set()
            await gate.wait()
            return UsageCostSummary(known_cost_cny="9.00")

        vm = _make_vm(
            _make_service(_snapshot(revision=2, connections=(_conn("c1", name="Late"),))), usage_summary_loader=loader
        )
        vm.start_add()
        refresh = asyncio.create_task(vm._refresh_snapshot())  # noqa: SLF001
        await at_loader.wait()
        vm.dispose()
        gate.set()

        assert await refresh is False
        assert vm.state.config_revision == 0
        assert vm.state.connections == ()
        assert vm._raw_connections == ()  # noqa: SLF001


# --- D16-002：编辑既有连接保留草稿未建模的嵌套配置 ---


class TestNestedConfigPreservation:
    """同一 adapter kind 编辑以磁盘 options / billing 为基线，只覆盖受管键。"""

    async def test_rename_only_preserves_unmodeled_options_and_billing(self):
        """只改名称：运行参数与计价元数据保持，修订不因丢键虚增。"""
        raw = _conn(connection_id="c1", name="Existing")
        raw["adapter_options"] = {
            "n_threads": 8,
            "n_gpu_layers": 12,
            "api_version": "2024-02-01",
            "timeout": 60,
        }
        raw["billing"] = {
            "mode": "estimate_cost",
            "pricing_unit": "llm_tokens",
            "input_price_per_m": "1.5",
            "output_price_per_m": "3",
            "cache_read_price_per_m": "0.15",
            "cache_write_price_per_m": "0.2",
            "fx_to_cny": "7.2",
            "price_source": "manual",
            "price_effective_at": "2026-01-01T00:00:00+00:00",
        }
        svc = _make_service(_snapshot(connections=(raw,)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_name("Renamed")

        assert await vm.save() is True

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["name"] == "Renamed"
        # 草稿未建模键原样保留（后续调用不回落默认线程 / GPU / API 版本）
        assert conn["adapter_options"]["n_threads"] == 8
        assert conn["adapter_options"]["n_gpu_layers"] == 12
        assert conn["adapter_options"]["api_version"] == "2024-02-01"
        assert conn["adapter_options"]["timeout"] == 60
        # 计价元数据保留（费用按原 fx / 缓存单价计算，不因重存变为不可计价）
        assert conn["billing"]["fx_to_cny"] == "7.2"
        assert conn["billing"]["cache_read_price_per_m"] == "0.15"
        assert conn["billing"]["cache_write_price_per_m"] == "0.2"
        assert conn["billing"]["price_source"] == "manual"
        assert conn["billing"]["price_effective_at"] == "2026-01-01T00:00:00+00:00"
        assert conn["billing"]["input_price_per_m"] == "1.5"
        # 仅改显示名不改变执行 / 计费指纹：修订不虚增
        assert conn["connection_revision"] == raw["connection_revision"]

    async def test_saved_nested_config_survives_reopen_and_resave(self):
        """保存 → 重开 → 再保存：未建模键仍在（消费方可继续读到原值）。"""
        raw = _conn(connection_id="c1", name="Existing")
        raw["adapter_options"] = {"n_threads": 8, "api_version": "2024-02-01"}
        raw["billing"] = {
            "mode": "estimate_cost",
            "pricing_unit": "llm_tokens",
            "input_price_per_m": "1.5",
            "output_price_per_m": "3",
            "fx_to_cny": "7.2",
        }
        svc = _make_service(_snapshot(connections=(raw,)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_name("Renamed")
        assert await vm.save() is True
        saved = dict(svc.save_draft.await_args.args[0]["connections"][0])

        svc2 = _make_service(_snapshot(connections=(saved,)))
        vm2 = _make_vm(svc2)
        await vm2.load()
        vm2.edit("c1")
        assert vm2.state.draft.timeout_seconds == ""
        vm2.update_name("Renamed Again")
        assert await vm2.save() is True

        reloaded = svc2.save_draft.await_args.args[0]["connections"][0]
        assert reloaded["adapter_options"]["n_threads"] == 8
        assert reloaded["adapter_options"]["api_version"] == "2024-02-01"
        assert reloaded["billing"]["fx_to_cny"] == "7.2"

    async def test_edit_gguf_preserves_runtime_options(self):
        """GGUF：n_threads / n_gpu_layers / n_batch / flash_attn 与 n_ctx 一并保真。"""
        raw = _conn(
            connection_id="c1",
            name="Local",
            adapter_kind="gguf_chat",
            provider="",
            api_base=None,
            credential_ref=None,
            credential_version=None,
        )
        raw["model"] = "dialog.gguf"
        raw["adapter_options"] = {
            "dialog_model_path": "dialog.gguf",
            "n_ctx": 2048,
            "n_threads": 8,
            "n_gpu_layers": 20,
            "n_batch": 512,
            "flash_attn": False,
        }
        svc = _make_service(_snapshot(connections=(raw,)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_name("Local Renamed")

        assert await vm.save() is True

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["adapter_options"]["n_threads"] == 8
        assert conn["adapter_options"]["n_gpu_layers"] == 20
        assert conn["adapter_options"]["n_batch"] == 512
        assert conn["adapter_options"]["flash_attn"] is False
        assert conn["adapter_options"]["n_ctx"] == 2048
        assert conn["connection_revision"] == raw["connection_revision"]

    async def test_switch_kind_drops_inapplicable_options_and_billing_metadata(self):
        """kind 变化：旧模型路径 / 旧 options 与旧计费元数据显式移除，不跨 kind 恢复。"""
        raw = _conn(connection_id="c1", name="Cloud")
        raw["adapter_options"] = {"api_version": "2024-02-01", "n_threads": 8}
        raw["billing"] = {
            "mode": "estimate_cost",
            "pricing_unit": "llm_tokens",
            "input_price_per_m": "1.5",
            "output_price_per_m": "3",
            "fx_to_cny": "7.2",
            "cache_read_price_per_m": "0.15",
        }
        svc = _make_service(_snapshot(connections=(raw,)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_adapter_kind("gguf_chat")
        vm.update_dialog_model_path("dialog.gguf")

        assert await vm.save() is True

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["adapter_options"]["dialog_model_path"] == "dialog.gguf"
        assert conn["adapter_options"]["n_ctx"] == 4096
        assert "api_version" not in conn["adapter_options"]
        assert "n_threads" not in conn["adapter_options"]
        assert "fx_to_cny" not in conn["billing"]
        assert "cache_read_price_per_m" not in conn["billing"]

    async def test_billing_unit_change_drops_old_pricing_metadata(self):
        """计量方式变化（llm_tokens → encoder）：旧汇率 / 缓存单价不恢复。"""
        raw = _conn(connection_id="c1", name="Existing")
        raw["billing"] = {
            "mode": "estimate_cost",
            "pricing_unit": "llm_tokens",
            "input_price_per_m": "1.5",
            "output_price_per_m": "3",
            "fx_to_cny": "7.2",
            "cache_read_price_per_m": "0.15",
        }
        svc = _make_service(_snapshot(connections=(raw,)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_billing_unit("encoder_input_tokens")
        vm.update_encoder_price("0.5")

        assert await vm.save() is True

        billing = svc.save_draft.await_args.args[0]["connections"][0]["billing"]
        assert billing["pricing_unit"] == "encoder_input_tokens"
        assert billing["encoder_price_per_m"] == "0.5"
        assert "fx_to_cny" not in billing
        assert "cache_read_price_per_m" not in billing

    async def test_zero_price_string_not_treated_as_missing(self):
        """价格 "0" 是合法字符串：保留，不因 `or` 语义被当作缺失。"""
        raw = _conn(connection_id="c1", name="Existing")
        raw["billing"] = {
            "mode": "estimate_cost",
            "pricing_unit": "llm_tokens",
            "input_price_per_m": "0",
            "output_price_per_m": "0",
            "fx_to_cny": "7.2",
        }
        svc = _make_service(_snapshot(connections=(raw,)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_name("Renamed")

        assert await vm.save() is True

        billing = svc.save_draft.await_args.args[0]["connections"][0]["billing"]
        assert billing["input_price_per_m"] == "0"
        assert billing["output_price_per_m"] == "0"
        assert billing["fx_to_cny"] == "7.2"

    async def test_explicit_credential_clear_not_restored(self):
        """显式清除凭据不被 options / billing 基线合并复活。"""
        raw = _conn(connection_id="c1", name="Existing")
        raw["adapter_options"] = {"n_threads": 8}
        svc = _make_service(_snapshot(connections=(raw,)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_credential_cleared(True)

        assert await vm.save() is True

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert conn["credential_ref"] is None
        assert conn["credential_version"] is None
        assert conn["adapter_options"]["n_threads"] == 8  # 凭据清除不牵连运行参数

    async def test_wizard_entry_uses_same_merged_nested_config(self):
        """draft_connection_entry 与普通保存同源：向导 entry 也保留未建模嵌套键。"""
        raw = _conn(connection_id="c1", name="Existing")
        raw["adapter_options"] = {"n_threads": 8, "api_version": "2024-02-01"}
        raw["billing"] = {
            "mode": "estimate_cost",
            "pricing_unit": "llm_tokens",
            "input_price_per_m": "1.5",
            "output_price_per_m": "3",
            "fx_to_cny": "7.2",
        }
        vm = _make_vm(_make_service(_snapshot(connections=(raw,))))
        await vm.load()
        vm.edit("c1")

        entry = await vm.draft_connection_entry("op-1")

        assert entry is not None
        assert entry["adapter_options"]["n_threads"] == 8
        assert entry["adapter_options"]["api_version"] == "2024-02-01"
        assert entry["billing"]["fx_to_cny"] == "7.2"
        merged = vm.merged_connections(entry)
        merged_conn = next(c for c in merged if c["connection_id"] == "c1")
        assert merged_conn["adapter_options"]["n_threads"] == 8

    async def test_cleared_timeout_removed_from_baseline(self):
        """表单受管键 timeout 清空即移除：基线旧值不得复活。"""
        raw = _conn(connection_id="c1", name="Existing")
        raw["adapter_options"] = {"timeout": 60, "n_threads": 8}
        svc = _make_service(_snapshot(connections=(raw,)))
        vm = _make_vm(svc)
        await vm.load()
        vm.edit("c1")
        vm.update_timeout_seconds("")

        assert await vm.save() is True

        conn = svc.save_draft.await_args.args[0]["connections"][0]
        assert "timeout" not in conn["adapter_options"]
        assert conn["adapter_options"]["n_threads"] == 8


# --- P1-2b：草稿测试精准报错 + 已保存连接能力实测 CAS 写回 ---


class _StubChatAdapter:
    """聊天适配器替身（ChatInferenceAdapter 协议）：记录 stream / tools 探针入参。"""

    def __init__(
        self,
        response: ChatTurnResponse | None = None,
        error: Exception | None = None,
        tools_error: Exception | None = None,
        errors: list[Exception] | None = None,
    ) -> None:
        self.response = response or _chat_response()
        self.error = error
        # F-13：仅当请求携带 tools 时抛错（模拟「支持流式但不支持工具」的端点）
        self.tools_error = tools_error
        # 按调用顺序消耗的异常序列（首次 tools 探针拒绝、降级探针再失败等）
        self.errors = list(errors) if errors else None
        self.requests: list[ChatTurnRequest] = []
        self.streams: list[bool] = []

    async def invoke_chat(
        self,
        request: ChatTurnRequest,
        resolved_connection: ResolvedConnection,
        deadline: float,
        attempt_context: AttemptContext,
        *,
        stream: bool = True,
        response_format: Any = None,
        on_event: Any = None,
    ) -> ChatTurnResponse:
        self.requests.append(request)
        self.streams.append(stream)
        if self.errors:
            raise self.errors.pop(0)
        if self.error is not None:
            raise self.error
        if request.tools and self.tools_error is not None:
            raise self.tools_error
        return self.response


def _usage(input_tokens: int = 5, output_tokens: int = 2) -> NormalizedLLMUsage:
    return NormalizedLLMUsage(
        input_total_tokens=input_tokens,
        uncached_input_tokens=input_tokens,
        cache_read_tokens=None,
        cache_write_tokens=None,
        output_tokens=output_tokens,
    )


def _chat_response(actual_model: str | None = "served-model") -> ChatTurnResponse:
    return ChatTurnResponse(
        text="pong",
        finish_reason="stop",
        actual_model=actual_model,
        usage_observed=True,
        usage=_usage(),
        transport_state="ok",
    )


class TestDraftTestDiagnostics:
    """草稿单次测试：失败精准定位（classify_error），成功展示运行指标（不写盘）。"""

    async def test_failure_reports_classified_message_key(self):
        svc = _make_service()
        adapter = _StubAdapter(error=TimeoutError("upstream timed out"))
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        _fill_litellm(vm)

        assert await vm.test() is False

        assert vm.state.test_state == "failed"
        assert vm.state.message is not None
        assert vm.state.message.key == "llm_err_timeout"
        svc.save_draft.assert_not_awaited()

    async def test_success_reports_latency_model_tokens_and_capabilities(self):
        svc = _make_service()
        adapter = _StubAdapter(
            response=AdapterResponse(
                content="pong", usage=_usage(input_tokens=7, output_tokens=3), actual_model="served-x"
            )
        )
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        _fill_litellm(vm)
        vm.update_thinking_effort("low")
        vm.update_supports_image_input("true")

        assert await vm.test() is True

        message = vm.state.message
        assert message is not None
        assert message.key == "model_connection_test_success"
        assert message.params["actual_model"] == "served-x"
        assert message.params["input_tokens"] == 7
        assert message.params["output_tokens"] == 3
        assert isinstance(message.params["latency_ms"], int)
        assert message.params["thinking_key"] == "model_connection_option_on"
        assert message.params["vision_key"] == "model_connection_option_on"
        svc.save_draft.assert_not_awaited()


class TestCapabilityValidation:
    """已保存且无未保存修改：stream+tools 真实探针通过后 CAS 写回 capabilities。"""

    @pytest.fixture(autouse=True)
    def _stub_json_schema_catalog(self, monkeypatch):
        """S5-2：静态能力查询默认不可判定（None），隔离 litellm 目录与测试机安装状态。"""
        monkeypatch.setattr(vm_module, "supports_json_schema", lambda *args, **kwargs: None)

    async def _saved_clean_vm(self, svc: MagicMock, adapter: _StubChatAdapter) -> ModelConnectionsViewModel:
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": adapter})
        await vm.load()
        vm.edit("c1")
        assert vm.state.dirty is False
        return vm

    async def test_requires_saved_connection(self, vm):
        adapter = _StubChatAdapter()
        assert await vm.validate_capabilities() is False
        assert vm.state.message is not None
        assert vm.state.message.key == "model_connection_validation_requires_saved"
        vm._service.save_draft.assert_not_awaited()  # noqa: SLF001
        assert adapter.requests == []

    async def test_rejects_dirty_draft(self):
        svc = _make_service(_snapshot(connections=(_conn(),)))
        adapter = _StubChatAdapter()
        vm = await self._saved_clean_vm(svc, adapter)
        vm.update_name("Edited")

        assert await vm.validate_capabilities() is False

        assert vm.state.message is not None
        assert vm.state.message.key == "model_connection_validation_requires_saved"
        svc.save_draft.assert_not_awaited()
        assert adapter.requests == []

    async def test_success_cas_writes_capabilities_without_revision_drift(self):
        svc = _make_service(_snapshot(revision=3, connections=(_conn(),)))
        adapter = _StubChatAdapter()
        vm = await self._saved_clean_vm(svc, adapter)

        assert await vm.validate_capabilities() is True

        payload, expected_revision, _operation_id = svc.save_draft.await_args.args
        assert expected_revision == 3
        connection = next(c for c in payload["connections"] if c["connection_id"] == "c1")
        capabilities = connection["capabilities"]
        assert capabilities["stream"]["support"] == "supported"
        assert capabilities["stream"]["source"] == "validation"
        assert capabilities["stream"]["connection_revision"] == 1
        assert capabilities["tools"]["support"] == "supported"
        assert capabilities["tools"]["connection_revision"] == 1
        assert connection["last_validation"]["actual_model"] == "served-model"
        assert connection["last_validation"]["probe"] == "stream+tools"
        # capabilities 不在修订指纹内：写回不递增 connection_revision
        assert connection["connection_revision"] == 1
        # 探针形状：真实流式 + 极简工具 schema
        assert adapter.streams == [True]
        request = adapter.requests[0]
        assert request.tool_choice == "auto"
        assert [tool.name for tool in request.tools] == ["qtrading_probe"]
        assert vm.state.message is not None
        assert vm.state.message.key == "model_connection_validation_success"

    async def test_tools_rejection_falls_back_to_stream_only_probe(self):
        """F-13：支持流式但不支持 tools 的端点 → stream=supported + tools=unsupported。"""
        svc = _make_service(_snapshot(revision=2, connections=(_conn(),)))
        adapter = _StubChatAdapter(tools_error=AIProviderParamsRejectedError("tools unsupported"))
        vm = await self._saved_clean_vm(svc, adapter)

        assert await vm.validate_capabilities() is True

        assert len(adapter.requests) == 2
        assert [tool.name for tool in adapter.requests[0].tools] == ["qtrading_probe"]
        assert adapter.requests[1].tools == ()
        assert adapter.requests[1].tool_choice is None
        payload, expected_revision, _operation_id = svc.save_draft.await_args.args
        assert expected_revision == 2
        connection = next(c for c in payload["connections"] if c["connection_id"] == "c1")
        capabilities = connection["capabilities"]
        assert capabilities["stream"]["support"] == "supported"
        assert capabilities["stream"]["source"] == "validation"
        assert capabilities["tools"]["support"] == "unsupported"
        assert capabilities["tools"]["source"] == "validation"
        assert connection["last_validation"]["probe"] == "stream"
        assert vm.state.message is not None
        assert vm.state.message.key == "model_connection_validation_partial"

    async def test_tools_rejection_then_stream_failure_not_written(self):
        """F-13：降级探针仍失败 → 整体失败且不写回（R21，不伪装有结果）。"""
        svc = _make_service(_snapshot(connections=(_conn(),)))
        adapter = _StubChatAdapter(errors=[AIProviderParamsRejectedError("tools unsupported"), TimeoutError("slow")])
        vm = await self._saved_clean_vm(svc, adapter)

        assert await vm.validate_capabilities() is False

        assert len(adapter.requests) == 2
        assert vm.state.message is not None
        assert vm.state.message.key == "llm_err_timeout"
        svc.save_draft.assert_not_awaited()

    async def test_probe_error_is_classified_and_not_written(self):
        """网络 / 超时失败不触发降级探针（仅参数拒绝才重试一次）。"""
        svc = _make_service(_snapshot(connections=(_conn(),)))
        adapter = _StubChatAdapter(error=TimeoutError("slow"))
        vm = await self._saved_clean_vm(svc, adapter)

        assert await vm.validate_capabilities() is False

        assert len(adapter.requests) == 1
        assert vm.state.message is not None
        assert vm.state.message.key == "llm_err_timeout"
        svc.save_draft.assert_not_awaited()

    async def test_cas_conflict_keeps_capabilities_unwritten(self):
        svc = _make_service(_snapshot(connections=(_conn(),)))
        svc.save_draft.return_value = ConfigurationSaveOutcome(status="not_committed", current_revision=2)
        adapter = _StubChatAdapter()
        vm = await self._saved_clean_vm(svc, adapter)

        assert await vm.validate_capabilities() is False

        assert vm.state.message is not None
        assert vm.state.message.key == "model_connection_validation_conflict"

    async def test_egress_not_acknowledged_blocks_probe(self):
        svc = _make_service(_snapshot(connections=(_conn(),)))
        svc.is_egress_acknowledged.return_value = False
        adapter = _StubChatAdapter()
        vm = await self._saved_clean_vm(svc, adapter)

        assert await vm.validate_capabilities() is False

        assert vm.state.message is not None
        assert vm.state.message.key == "ai_external_acknowledgment_prompt"
        assert adapter.requests == []
        svc.save_draft.assert_not_awaited()

    async def test_json_schema_catalog_supported_written(self, monkeypatch):
        """S5-2：目录判定支持 → 写回独立 json_schema 证据（source=catalog）。"""
        monkeypatch.setattr(vm_module, "supports_json_schema", lambda *args, **kwargs: True)
        svc = _make_service(_snapshot(revision=4, connections=(_conn(),)))
        adapter = _StubChatAdapter()
        vm = await self._saved_clean_vm(svc, adapter)

        assert await vm.validate_capabilities() is True

        payload, expected_revision, _operation_id = svc.save_draft.await_args.args
        assert expected_revision == 4
        connection = next(c for c in payload["connections"] if c["connection_id"] == "c1")
        evidence = connection["capabilities"]["json_schema"]
        assert evidence["support"] == "supported"
        assert evidence["source"] == "catalog"
        assert evidence["connection_revision"] == 1
        # 实测证据不被静态查询改写
        assert connection["capabilities"]["stream"]["source"] == "validation"
        assert connection["capabilities"]["tools"]["source"] == "validation"

    async def test_json_schema_catalog_unsupported_written(self, monkeypatch):
        """S5-2：目录已知模型但未声明支持 → unsupported（诚实降级证据）。"""
        monkeypatch.setattr(vm_module, "supports_json_schema", lambda *args, **kwargs: False)
        svc = _make_service(_snapshot(connections=(_conn(),)))
        adapter = _StubChatAdapter()
        vm = await self._saved_clean_vm(svc, adapter)

        assert await vm.validate_capabilities() is True

        payload, _expected_revision, _operation_id = svc.save_draft.await_args.args
        connection = next(c for c in payload["connections"] if c["connection_id"] == "c1")
        assert connection["capabilities"]["json_schema"]["support"] == "unsupported"
        assert connection["capabilities"]["json_schema"]["source"] == "catalog"
        assert connection["capabilities"]["stream"]["support"] == "supported"

    async def test_json_schema_catalog_unknown_not_written(self, monkeypatch):
        """S5-2/R21：目录不可判定 → 不写回 json_schema，实测证据仍正常写回。"""
        monkeypatch.setattr(vm_module, "supports_json_schema", lambda *args, **kwargs: None)
        svc = _make_service(_snapshot(connections=(_conn(),)))
        adapter = _StubChatAdapter()
        vm = await self._saved_clean_vm(svc, adapter)

        assert await vm.validate_capabilities() is True

        payload, _expected_revision, _operation_id = svc.save_draft.await_args.args
        connection = next(c for c in payload["connections"] if c["connection_id"] == "c1")
        assert "json_schema" not in connection["capabilities"]
        assert connection["capabilities"]["stream"]["support"] == "supported"
        assert connection["capabilities"]["tools"]["support"] == "supported"

    async def test_json_schema_catalog_probe_error_not_written(self, monkeypatch):
        """S5-2：静态查询异常只降级为未知，不得让本次实测整体失败。"""

        def _boom(*args, **kwargs):
            raise RuntimeError("catalog unavailable")

        monkeypatch.setattr(vm_module, "supports_json_schema", _boom)
        svc = _make_service(_snapshot(connections=(_conn(),)))
        adapter = _StubChatAdapter()
        vm = await self._saved_clean_vm(svc, adapter)

        assert await vm.validate_capabilities() is True

        payload, _expected_revision, _operation_id = svc.save_draft.await_args.args
        connection = next(c for c in payload["connections"] if c["connection_id"] == "c1")
        assert "json_schema" not in connection["capabilities"]
        assert connection["capabilities"]["stream"]["support"] == "supported"

    async def test_snapshot_failure_is_classified_and_releases_flag(self):
        """get_snapshot 非取消异常：按分类提示返回 False，且在途标记复位、零外发。"""
        svc = _make_service(_snapshot(connections=(_conn(),)))
        adapter = _StubChatAdapter()
        vm = await self._saved_clean_vm(svc, adapter)
        svc.get_snapshot.side_effect = ConnectionError("db down")

        assert await vm.validate_capabilities() is False

        assert vm.state.message is not None
        assert vm.state.message.key == "llm_err_network"
        assert vm.state.capability_validating is False
        assert adapter.requests == []
        svc.save_draft.assert_not_awaited()

    async def test_snapshot_cancellation_propagates(self):
        """R2：准备阶段被取消必须向上传播（不得被除 CancelledError 的分支吞没）。"""
        svc = _make_service(_snapshot(connections=(_conn(),)))
        vm = await self._saved_clean_vm(svc, _StubChatAdapter())
        svc.get_snapshot.side_effect = asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion 取消类异常无参数可断言，块外已断言标记复位与零写回
            await vm.validate_capabilities()

        assert vm.state.capability_validating is False
        svc.save_draft.assert_not_awaited()

    async def test_stale_selection_missing_from_snapshot_is_unsupported(self):
        """选中连接在最新快照中不存在：提示不支持，不写回、不探针。"""
        svc = _make_service(_snapshot(connections=(_conn(),)))
        adapter = _StubChatAdapter()
        vm = await self._saved_clean_vm(svc, adapter)
        svc.get_snapshot.return_value = _snapshot(connections=())

        assert await vm.validate_capabilities() is False

        assert vm.state.message is not None
        assert vm.state.message.key == "model_connection_validation_unsupported"
        assert adapter.requests == []
        svc.save_draft.assert_not_awaited()

    async def test_non_litellm_connection_is_unsupported(self):
        """adapter_kind 非 litellm：能力探针不可用，提示不支持且不写回。"""
        svc = _make_service(_snapshot(connections=(_conn(),)))
        adapter = _StubChatAdapter()
        vm = await self._saved_clean_vm(svc, adapter)
        svc.get_snapshot.return_value = _snapshot(connections=(_conn(adapter_kind="gguf_local"),))

        assert await vm.validate_capabilities() is False

        assert vm.state.message is not None
        assert vm.state.message.key == "model_connection_validation_unsupported"
        assert adapter.requests == []
        svc.save_draft.assert_not_awaited()

    async def test_adapter_without_invoke_chat_is_unsupported(self):
        """合成适配器缺少 invoke_chat：提示不支持，不写回。"""
        svc = _make_service(_snapshot(connections=(_conn(),)))
        vm = _make_vm(svc, synthetic_adapters={"litellm_chat": object()})
        await vm.load()
        vm.edit("c1")

        assert await vm.validate_capabilities() is False

        assert vm.state.message is not None
        assert vm.state.message.key == "model_connection_validation_unsupported"
        assert vm.state.capability_validating is False
        svc.save_draft.assert_not_awaited()

    async def test_probe_cancellation_propagates(self):
        """R2：探针被取消必须向上传播，且在途标记复位、不写回。"""
        svc = _make_service(_snapshot(connections=(_conn(),)))
        adapter = _StubChatAdapter(error=asyncio.CancelledError())
        vm = await self._saved_clean_vm(svc, adapter)

        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion 取消类异常无参数可断言，块外已断言探针次数与零写回
            await vm.validate_capabilities()

        assert len(adapter.requests) == 1
        assert vm.state.capability_validating is False
        svc.save_draft.assert_not_awaited()


class TestProviderParamsRejectionDetection:
    """F-13：降级探针触发条件的分类判定（参数拒绝 → True，其余失败 → False）。"""

    def test_strict_egress_app_error_is_rejection(self) -> None:
        assert vm_module._is_provider_params_rejection(AIProviderParamsRejectedError("http 422")) is True

    def test_timeout_is_not_rejection(self) -> None:
        assert vm_module._is_provider_params_rejection(TimeoutError("slow")) is False

    def test_litellm_unsupported_params_is_rejection(self) -> None:
        from litellm.exceptions import UnsupportedParamsError

        ex = UnsupportedParamsError(message="tools unsupported", llm_provider="openai", model="gpt-4o")
        assert vm_module._is_provider_params_rejection(ex) is True

    def test_litellm_bad_request_is_rejection(self) -> None:
        from litellm.exceptions import BadRequestError

        ex = BadRequestError(message="bad request", model="gpt-4o", llm_provider="openai")
        assert vm_module._is_provider_params_rejection(ex) is True
