"""ModelRoutesViewModel — 场景配置路由草稿的 ViewModel（S5 §11.4）。

职责（reviews/模型统一.md §11.2 / §11.4）：
- 每场景独立草稿（``ScenarioRouteDraft``），切场景保留各自草稿并显示未保存数；
- 候选引用（有序）、添加 / 移除 / 上移 / 下移、撤销最后一次移动或移除；
- 只提交当前场景（不把其它未保存场景一起提交），经 ``ModelConfigurationService.save_draft``
  的 CAS 三态（committed / not_committed / commit_unknown）与 revision 冲突处置。

设计约束（CLAUDE.md §3.2 MVVM / docs/patterns/mvvm.md）：
- 不 import flet、不感知 locale；state 为 frozen dataclass + tuple 容器；
- 消息为 ``Message``（i18n key + 参数），View 渲染时按 locale 解析；
- 非单例 DI：``__init__`` 注入 ``ModelConfigurationService``（其内部对同步 IO 已经
  ``ThreadPoolManager`` offload，本 VM 不再重复包线程池）；
- R2：含 ``await`` 的方法 ``except asyncio.CancelledError: raise``，不被 e.g. Exception 吞没。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Final

from core.i18n import Message
from core.model_management_types import (
    ConfigurationSaveOutcome,
    MigrationTransitionError,
    ModelConfigurationConflictError,
    ModelManagementSnapshot,
    adapter_kind_requires_egress,
    normalize_egress_target,
)
from services.model_configuration_service import ModelConfigurationService
from ui.viewmodels.observable_mixin import ObservableViewModelMixin
from utils.config_models import SCENARIO_IDS

#: 场景默认总时限（产品默认，与 utils.config_models._default_scenario_routes 一致）。
_DEFAULT_TIMEOUTS: dict[str, int] = {"news_annotation": 45, "stock_analysis": 180, "news_risk": 90}

#: save_state 取值。
_SAVE_IDLE = "idle"
_SAVE_SAVING = "saving"
_SAVE_COMMITTED = "committed"
_SAVE_CONFLICT = "conflict"
_SAVE_ERROR = "error"
_SAVE_UNKNOWN = "commit_unknown"

#: F13 新闻场景情绪模式合法域（与 utils.config_models 情绪 schema 对齐）。
_SENTIMENT_MODES: tuple[str, str] = ("bundled", "dedicated")

#: 情绪子任务 id（能力证据查询口径，与 ai_service ``task_id="sentiment"`` 一致）。
_SENTIMENT_TASK_ID: Final[str] = "sentiment"

#: 情绪专用适配器 kind：本地专用情绪链，无需聊天能力证据（D6-08）。
_SENTIMENT_ADAPTER_KIND: Final[str] = "gguf_sentiment"

#: 兼容情绪子任务的聊天适配器 kind（LLM 文本情绪，需能力证据非 unsupported）。
_SENTIMENT_CHAT_ADAPTER_KINDS: Final[tuple[str, ...]] = ("litellm_chat", "gguf_chat")

#: 候选选择器编辑目标（主路由 / 独立情绪子路由，D6-08）。
_PICKER_TARGET_MAIN: Final[str] = "main"
_PICKER_TARGET_SENTIMENT: Final[str] = "sentiment"
_PICKER_TARGETS: Final[tuple[str, str]] = (_PICKER_TARGET_MAIN, _PICKER_TARGET_SENTIMENT)


@dataclass(frozen=True, slots=True)
class ScenarioRouteDraft:
    """单个场景的路由草稿（可编辑副本，与已提交快照分离）。

    候选为连接 id 的有序元组；空候选合法（空列表合法保存，§3.2）。
    F14：独立情绪候选与执行参数入模（覆盖全部可编辑任务字段，
    草稿↔payload 往返不再有损；committed 场景不经有损草稿往返重建）。
    """

    scenario_id: str
    enabled: bool = False
    candidates: tuple[str, ...] = ()
    total_timeout_seconds: int = 60
    transient_retries: int = 1
    fallback_enabled: bool = True
    route_revision: int = 1
    sentiment_mode: str = "bundled"
    reuse_bundled_sentiment: bool = True
    sentiment_candidates: tuple[str, ...] = ()
    #: 会诊连接（可选）：与主候选/子候选不同的独立模型；None = 不启用。
    advisor_connection_id: str | None = None
    # 只读映射：state 快照不得暴露可就地修改的可变容器（mvvm.md 契约）。
    execution_options: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """把构造时传入的可变映射规范化为只读视图（任意构造点均满足不可变契约）。"""
        if not isinstance(self.execution_options, MappingProxyType):
            object.__setattr__(self, "execution_options", MappingProxyType(dict(self.execution_options)))


@dataclass(frozen=True, slots=True)
class ConnectionOption:
    """候选选择器可选连接（含计量与能力，供 §11.4 选择器展示）。

    ``capabilities`` 为 (task_id, support_state) 元组，不兼容项据此标记而不隐藏。
    """

    connection_id: str
    name: str = ""
    adapter_kind: str = ""
    provider: str = ""
    model: str = ""
    enabled: bool = True
    billing_mode: str = ""
    billing_unit: str = ""
    connection_revision: int = 1
    capabilities: tuple[tuple[str, str], ...] = ()

    def capability_for(self, task_id: str) -> str:
        """返回该任务的能力状态（supported / unsupported / unknown），未知即 unknown。"""
        for tid, state in self.capabilities:
            if tid == task_id:
                return state
        return "unknown"


@dataclass(frozen=True)
class ModelRoutesState:
    """ModelRoutesViewModel 的不可变 state snapshot。"""

    routes: tuple[ScenarioRouteDraft, ...] = ()
    committed_routes: tuple[ScenarioRouteDraft, ...] = ()
    selected_scenario: str = SCENARIO_IDS[0]
    candidate_picker_open: bool = False
    #: 选择器编辑目标："main"（主路由候选）| "sentiment"（独立情绪子候选，D6-08）。
    candidate_picker_target: str = _PICKER_TARGET_MAIN
    available_connections: tuple[ConnectionOption, ...] = ()
    dirty_counts: tuple[tuple[str, int], ...] = ()
    undo_available: bool = False
    advanced_expanded: bool = False
    save_state: str = _SAVE_IDLE
    message: Message | None = None
    #: 本 VM 提交完成序号（F30）：仅 save committed 时递增，供宿主 effect 检测
    #: 「场景域已提交、连接 VM 需重基」（不用 config_revision——其在 not_committed /
    #: commit_unknown 回执下也会经 _absorb_revision 更新，会虚假触发重基）。
    commit_seq: int = 0
    # F13 激活编排（只读镜像快照迁移子域；写入经 service 专用命令独占，F07）：
    migration_state: str = "pending"
    migration_transition_phase: str | None = None
    activation_in_progress: bool = False


@dataclass(frozen=True, slots=True)
class _PendingUndo:
    """单级撤销记录：记录最近一次移动 / 移除以便逆操作回退（只改草稿）。"""

    scenario_id: str
    action: str  # "move_up" | "move_down" | "remove"
    connection_id: str
    index: int


def _draft_from_mapping(mapping: Mapping[str, Any]) -> ScenarioRouteDraft:
    """已提交场景路由 Mapping → 草稿（F14：全字段捕获，往返无损）。"""
    task_routes = mapping.get("task_routes") or {}
    sentiment = task_routes.get("sentiment") or {}
    raw_advisor = mapping.get("advisor_connection_id")
    advisor = str(raw_advisor) if isinstance(raw_advisor, str) and raw_advisor else None
    return ScenarioRouteDraft(
        scenario_id=str(mapping["scenario_id"]),
        enabled=bool(mapping.get("enabled", False)),
        candidates=tuple(str(c) for c in (mapping.get("candidates") or ())),
        total_timeout_seconds=int(mapping.get("total_timeout_seconds", 60)),
        transient_retries=int(mapping.get("transient_retries", 1)),
        fallback_enabled=bool(mapping.get("fallback_enabled", True)),
        route_revision=int(mapping.get("route_revision", 1)),
        sentiment_mode=str(sentiment.get("mode", "bundled")),
        reuse_bundled_sentiment=bool(sentiment.get("reuse_bundled_sentiment", True)),
        sentiment_candidates=tuple(str(c) for c in (sentiment.get("candidates") or ())),
        advisor_connection_id=advisor,
        execution_options=dict(mapping.get("execution_options") or {}),
    )


def _default_draft(scenario_id: str) -> ScenarioRouteDraft:
    return ScenarioRouteDraft(
        scenario_id=scenario_id,
        total_timeout_seconds=_DEFAULT_TIMEOUTS.get(scenario_id, 60),
    )


def _build_drafts(scenario_routes: tuple[Mapping[str, Any], ...]) -> tuple[ScenarioRouteDraft, ...]:
    """按固定场景顺序构建草稿（缺失场景补默认行，保证切场景恒有草稿）。"""
    by_id = {str(m["scenario_id"]): _draft_from_mapping(m) for m in scenario_routes}
    return tuple(by_id.get(sid) or _default_draft(sid) for sid in SCENARIO_IDS)


def _option_from_mapping(mapping: Mapping[str, Any]) -> ConnectionOption:
    billing = mapping.get("billing") or {}
    capabilities = mapping.get("capabilities") or {}
    return ConnectionOption(
        connection_id=str(mapping["connection_id"]),
        name=str(mapping.get("name", "")),
        adapter_kind=str(mapping.get("adapter_kind", "")),
        provider=str(mapping.get("provider", "")),
        model=str(mapping.get("model", "")),
        enabled=bool(mapping.get("enabled", True)),
        billing_mode=str(billing.get("mode", "")),
        billing_unit=str(billing.get("pricing_unit", "")),
        connection_revision=int(mapping.get("connection_revision", 1)),
        capabilities=tuple((str(k), str(v.get("support", "unknown"))) for k, v in capabilities.items()),
    )


def _pending_change_count(draft: tuple[str, ...], committed: tuple[str, ...]) -> int:
    """草稿相对已提交的未保存变更数。

    新增 / 移除按存在于单侧的候选项计数；仅顺序不同（集合一致）计 1。
    """
    if draft == committed:
        return 0
    added = [c for c in draft if c not in committed]
    removed = [c for c in committed if c not in draft]
    if not added and not removed:
        return 1
    return len(added) + len(removed)


def _route_change_count(draft: ScenarioRouteDraft, committed: ScenarioRouteDraft | None) -> int:
    """场景草稿未保存变更数：主候选 + 独立情绪子候选 + 会诊连接（均计入徽标）。"""
    if committed is None:
        committed_candidates: tuple[str, ...] = ()
        committed_sentiment: tuple[str, ...] = ()
        committed_advisor: str | None = None
    else:
        committed_candidates = committed.candidates
        committed_sentiment = committed.sentiment_candidates
        committed_advisor = committed.advisor_connection_id
    advisor_changed = 1 if draft.advisor_connection_id != committed_advisor else 0
    return (
        _pending_change_count(draft.candidates, committed_candidates)
        + _pending_change_count(draft.sentiment_candidates, committed_sentiment)
        + advisor_changed
    )


def _compute_dirty_counts(
    routes: tuple[ScenarioRouteDraft, ...],
    committed_routes: tuple[ScenarioRouteDraft, ...],
) -> tuple[tuple[str, int], ...]:
    committed_by_id = {r.scenario_id: r for r in committed_routes}
    return tuple((r.scenario_id, _route_change_count(r, committed_by_id.get(r.scenario_id))) for r in routes)


def _route_by_id(routes: tuple[ScenarioRouteDraft, ...], scenario_id: str) -> ScenarioRouteDraft | None:
    return next((r for r in routes if r.scenario_id == scenario_id), None)


def _replace_route(
    routes: tuple[ScenarioRouteDraft, ...],
    scenario_id: str,
    new_route: ScenarioRouteDraft,
) -> tuple[ScenarioRouteDraft, ...]:
    return tuple(new_route if r.scenario_id == scenario_id else r for r in routes)


def _route_to_payload(route: ScenarioRouteDraft) -> dict[str, Any]:
    """草稿 → 持久 schema 形态的 route dict（``ScenarioRouteConfig`` 字段）。

    F14：独立情绪候选与执行参数按草稿实值发出（不再强制情绪用主候选 / options={}）。
    """
    task_routes: dict[str, Any] = {}
    if route.scenario_id == "news_annotation":
        task_routes["sentiment"] = {
            "mode": route.sentiment_mode,
            "candidates": list(route.sentiment_candidates),
            "reuse_bundled_sentiment": route.reuse_bundled_sentiment,
        }
    return {
        "scenario_id": route.scenario_id,
        "enabled": route.enabled,
        "candidates": list(route.candidates),
        "execution_options": dict(route.execution_options),
        "total_timeout_seconds": route.total_timeout_seconds,
        "transient_retries": route.transient_retries,
        "fallback_enabled": route.fallback_enabled,
        "route_revision": route.route_revision,
        "task_routes": task_routes,
        "advisor_connection_id": route.advisor_connection_id,
    }


def _semantic_equal(a: ScenarioRouteDraft, b: ScenarioRouteDraft) -> bool:
    """除 route_revision 外的全部可编辑任务字段逐项比较（F14 revision 语义判据）。"""
    return (
        a.enabled == b.enabled
        and a.candidates == b.candidates
        and a.execution_options == b.execution_options
        and a.total_timeout_seconds == b.total_timeout_seconds
        and a.transient_retries == b.transient_retries
        and a.fallback_enabled == b.fallback_enabled
        and a.sentiment_mode == b.sentiment_mode
        and a.sentiment_candidates == b.sentiment_candidates
        and a.reuse_bundled_sentiment == b.reuse_bundled_sentiment
        and a.advisor_connection_id == b.advisor_connection_id
    )


def _semantic_route_for_save(route: ScenarioRouteDraft, committed: ScenarioRouteDraft | None) -> ScenarioRouteDraft:
    """语义相对已提交基线变化才递增 route_revision（F14）；无变化对齐基线不重复递增。

    无语义变化时 revision 取已提交基线值：草稿可能仍携带首次提交前的旧 revision
    （保存成功只回写 committed_routes），若原样写回会把 revision 回退，破坏单调性。
    """
    if committed is None:
        return route
    if _semantic_equal(route, committed):
        if route.route_revision == committed.route_revision:
            return route
        return replace(route, route_revision=committed.route_revision)
    return replace(route, route_revision=committed.route_revision + 1)


def _rebase_drafts(
    old_drafts: tuple[ScenarioRouteDraft, ...],
    old_committed: tuple[ScenarioRouteDraft, ...],
    new_committed: tuple[ScenarioRouteDraft, ...],
) -> tuple[ScenarioRouteDraft, ...]:
    """重基草稿（F30）：只前移基线，不覆盖用户正在编辑的分叉草稿。

    - 已分叉草稿（语义字段相对旧基线不等）逐字段保留，仅保持场景 id 对齐；
    - 未分叉草稿采用新基线行（含新 route_revision），避免基线前移后出现
      「内容等于新基线却仍标脏」的幻影 dirty；
    - 新基线缺失对应场景时（``new_committed`` 由 ``_build_drafts`` 生成、恒按
      SCENARIO_IDS 补默认行，此为防御性兜底）同样采用新基线行。
    """
    old_committed_by_id = {r.scenario_id: r for r in old_committed}
    new_committed_by_id = {r.scenario_id: r for r in new_committed}
    rebased: list[ScenarioRouteDraft] = []
    for draft in old_drafts:
        new_base = new_committed_by_id.get(draft.scenario_id)
        if new_base is None:
            rebased.append(draft)
            continue
        old_base = old_committed_by_id.get(draft.scenario_id)
        if old_base is not None and not _semantic_equal(draft, old_base):
            rebased.append(draft)  # 已分叉：保留用户草稿
        else:
            rebased.append(new_base)  # 未分叉：随新基线（消幻影 dirty）
    return tuple(rebased)


class ModelRoutesViewModel(ObservableViewModelMixin[ModelRoutesState]):
    """场景配置页签的 ViewModel（每场景独立草稿、候选引用、排序与撤销）。"""

    def __init__(self, service: ModelConfigurationService) -> None:
        self._service = service
        self._config_revision = 1
        self._undo: _PendingUndo | None = None
        # F13 向导阶段内草稿连接注入追踪：注入项 id + 被其覆盖的既有选项（清除时恢复，
        # 防止编辑已有连接场景下清除注入误删快照选项）。
        self._wizard_option_id: str | None = None
        self._wizard_option_shadow: ConnectionOption | None = None
        # 原始快照元数据（用于重建 CAS payload，不进 state）
        self._raw_connections: tuple[Mapping[str, Any], ...] = ()
        self._usage_policy: Mapping[str, Any] = {}
        # D6-08 保存门事实源：目标级外发授权与当前授权范围世代（只读，随快照刷新）。
        self._security_grants: tuple[Mapping[str, Any], ...] = ()
        self._security_scope_version: int = 1
        # F01：每场景草稿编辑版本（单调递增，不进入 state）。保存发起时冻结版本，
        # 回执只在版本未变时对齐草稿，避免把保存等待期间产生的草稿 B 吸收为基线。
        self._draft_versions: dict[str, int] = dict.fromkeys(SCENARIO_IDS, 0)
        self._state = ModelRoutesState()
        self._init_mixin_fields()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def current_draft(self) -> ScenarioRouteDraft | None:
        """当前选中场景的草稿。"""
        return _route_by_id(self._state.routes, self._state.selected_scenario)

    def can_move_up(self, connection_id: str) -> bool:
        """候选是否可上移（首行对应按钮禁用）。"""
        route = self.current_draft()
        if route is None or connection_id not in route.candidates:
            return False
        return route.candidates.index(connection_id) > 0

    def can_move_down(self, connection_id: str) -> bool:
        """候选是否可下移（末行对应按钮禁用）。"""
        route = self.current_draft()
        if route is None or connection_id not in route.candidates:
            return False
        return route.candidates.index(connection_id) < len(route.candidates) - 1

    def risk_confirmation_binding(
        self, connection_id: str, task_id: str, risk_code: str
    ) -> tuple[int, str, str] | None:
        """风险确认绑定键：连接当前 revision + task_id + risk_code（证据变化才需重新确认）。

        连接不存在返回 None（不臆造 revision）。
        """
        option = next((o for o in self._state.available_connections if o.connection_id == connection_id), None)
        if option is None:
            return None
        return (option.connection_revision, task_id, risk_code)

    # ------------------------------------------------------------------
    # 加载
    # ------------------------------------------------------------------

    async def load(self) -> None:
        """读取已提交快照，构建每场景草稿与候选选择器选项。

        陈旧快照（``config_revision`` 低于本 VM 已前移的基线）不回退现态：双读取
        屏障可能乱序返回，旧快照不得覆盖新基线（R22 单调性）。
        """
        try:
            snapshot: ModelManagementSnapshot = await self._service.get_snapshot()
        except asyncio.CancelledError:
            raise  # R2: 必须传播
        except Exception:
            self._set_state(save_state=_SAVE_ERROR, message=Message("model_routes_load_failed"))
            return
        if snapshot.config_revision < self._config_revision:
            return  # 陈旧快照：保留现态，不把已前移的 CAS 基线回退

        drafts = _build_drafts(snapshot.scenario_routes)
        options = tuple(_option_from_mapping(c) for c in snapshot.connections)
        self._config_revision = snapshot.config_revision
        self._raw_connections = snapshot.connections
        self._usage_policy = snapshot.usage_policy
        self._security_grants = snapshot.security_grants
        self._security_scope_version = snapshot.security_scope_version
        self._undo = None
        # F13：load 重建快照选项列表，阶段内注入一并失效（重置追踪，不留恢复阴影）
        self._wizard_option_id = None
        self._wizard_option_shadow = None
        transition = snapshot.migration_transition
        self._bump_all_draft_versions()  # 整表重载：在途保存不得把旧内容回写为新草稿
        self._set_state(
            routes=drafts,
            committed_routes=drafts,
            available_connections=options,
            dirty_counts=_compute_dirty_counts(drafts, drafts),
            undo_available=False,
            save_state=_SAVE_IDLE,
            message=None,
            migration_state=snapshot.migration_state,
            migration_transition_phase=(str(transition.get("phase")) if transition is not None else None),
            activation_in_progress=False,
        )

    async def rebase_snapshot(self) -> bool:
        """重基到最新已提交快照（F30：就地重基，保留未提交草稿）。

        触发方：宿主协调 effect（连接域提交后）与面板手动刷新入口。语义：
        - 只刷新 CAS 基线（``_config_revision`` / raw 元数据 / committed_routes）与
          候选选择器选项，不覆盖用户正在编辑的分叉草稿（``_rebase_drafts``）；
        - 冲突 / 失败态就地恢复（conflict / error → idle），commit_unknown 与 saving
          不动（F31 回执语义与在途提交不受重基干扰）；
        - 撤销记录清除（重基后撤销语义失效，非丢草稿）；
        - 向导阶段内草稿注入（``_wizard_option_id``）在选项重建后重新叠加，注入项
          不被快照刷新丢弃（见 ``_rebuild_options_with_wizard_overlay``）；
        - 陈旧快照（``config_revision`` 低于已前移基线）拒绝重基，不把 CAS 基线回退
          （双读取屏障可能乱序返回；R22 单调性）。

        Returns:
            ``True`` 表示重基成功；``False`` 表示读快照失败或快照已过期
            （不伪装成功，R21）。
        """
        self._track_inflight_cancellable()  # F40：只读刷新，页面卸载可安全取消
        try:
            snapshot: ModelManagementSnapshot = await self._service.get_snapshot()
        except asyncio.CancelledError:
            raise  # R2: 必须传播
        except Exception:
            return False
        if snapshot.config_revision < self._config_revision:
            return False  # 陈旧快照：保留现态，不回退已前移的基线

        new_committed = _build_drafts(snapshot.scenario_routes)
        rebased = _rebase_drafts(self._state.routes, self._state.committed_routes, new_committed)
        options = self._rebuild_options_with_wizard_overlay(snapshot.connections)
        self._config_revision = snapshot.config_revision
        self._raw_connections = snapshot.connections
        self._usage_policy = snapshot.usage_policy
        self._security_grants = snapshot.security_grants
        self._security_scope_version = snapshot.security_scope_version
        self._undo = None
        self._bump_all_draft_versions()  # 基线前移：在途保存视为已产生新版本（保守保留草稿）
        changes: dict[str, Any] = {
            "routes": rebased,
            "committed_routes": new_committed,
            "available_connections": options,
            "dirty_counts": _compute_dirty_counts(rebased, new_committed),
            "undo_available": False,
        }
        if self._state.save_state in (_SAVE_CONFLICT, _SAVE_ERROR):
            # 冲突 / 失败态已由新基线解决（重试即以新 revision 提交）；saving /
            # commit_unknown / committed 保留原状态机
            changes["save_state"] = _SAVE_IDLE
            changes["message"] = None
        self._set_state(**changes)
        return True

    # ------------------------------------------------------------------
    # 场景切换 / 选择器
    # ------------------------------------------------------------------

    def select_scenario(self, scenario_id: str) -> None:
        """切换场景：保留各自草稿与未保存计数，仅改变当前选中。

        选择器随场景切换关闭（选择器绑定当前场景草稿，跨场景保留会渲染错误
        目标列表）。
        """
        if scenario_id not in SCENARIO_IDS or scenario_id == self._state.selected_scenario:
            return
        self._set_state(selected_scenario=scenario_id, candidate_picker_open=False)

    def open_candidate_picker(self, target: str = _PICKER_TARGET_MAIN) -> None:
        """打开候选选择器；``target`` 指定编辑主路由还是独立情绪子路由（D6-08）。"""
        if target not in _PICKER_TARGETS:
            return
        self._set_state(candidate_picker_open=True, candidate_picker_target=target)

    def open_sentiment_candidate_picker(self) -> None:
        """打开独立情绪子候选选择器（仅 news_annotation 独立模式使用）。"""
        route = self.current_draft()
        if route is None or route.scenario_id != "news_annotation":
            return
        self.open_candidate_picker(_PICKER_TARGET_SENTIMENT)

    def close_candidate_picker(self) -> None:
        self._set_state(candidate_picker_open=False)

    # ------------------------------------------------------------------
    # 候选编辑
    # ------------------------------------------------------------------

    def add_candidate(self, connection_id: str) -> None:
        """确认选择追加末尾；已选连接禁用重复添加（不复制连接）。"""
        route = self.current_draft()
        if route is None or connection_id in route.candidates:
            return
        # 会诊连接不得与主候选为同一连接：追加为候选时自动清除已选的会诊连接。
        advisor = None if route.advisor_connection_id == connection_id else route.advisor_connection_id
        self._apply_route(replace(route, candidates=(*route.candidates, connection_id), advisor_connection_id=advisor))

    def remove_candidate(self, connection_id: str) -> None:
        """移除引用（不删除连接定义）；可撤销。"""
        route = self.current_draft()
        if route is None or connection_id not in route.candidates:
            return
        index = route.candidates.index(connection_id)
        self._undo = _PendingUndo(route.scenario_id, "remove", connection_id, index)
        new_candidates = route.candidates[:index] + route.candidates[index + 1 :]
        self._apply_current(route, new_candidates, undo_available=True)

    def move_up(self, connection_id: str) -> None:
        """上移候选；首行时对应按钮禁用（no-op）。"""
        route = self.current_draft()
        if route is None or connection_id not in route.candidates:
            return
        index = route.candidates.index(connection_id)
        if index == 0:
            return
        candidates = list(route.candidates)
        candidates[index - 1], candidates[index] = candidates[index], candidates[index - 1]
        self._undo = _PendingUndo(route.scenario_id, "move_up", connection_id, index)
        self._apply_current(route, tuple(candidates), undo_available=True)

    def move_down(self, connection_id: str) -> None:
        """下移候选；末行时对应按钮禁用（no-op）。"""
        route = self.current_draft()
        if route is None or connection_id not in route.candidates:
            return
        index = route.candidates.index(connection_id)
        if index >= len(route.candidates) - 1:
            return
        candidates = list(route.candidates)
        candidates[index + 1], candidates[index] = candidates[index], candidates[index + 1]
        self._undo = _PendingUndo(route.scenario_id, "move_down", connection_id, index)
        self._apply_current(route, tuple(candidates), undo_available=True)

    # ------------------------------------------------------------------
    # 独立情绪子候选编辑（D6-08：task_routes.sentiment.candidates）
    # ------------------------------------------------------------------

    def can_move_sentiment_up(self, connection_id: str) -> bool:
        """独立情绪候选是否可上移（首行对应按钮禁用）。"""
        route = self.current_draft()
        if route is None or connection_id not in route.sentiment_candidates:
            return False
        return route.sentiment_candidates.index(connection_id) > 0

    def can_move_sentiment_down(self, connection_id: str) -> bool:
        """独立情绪候选是否可下移（末行对应按钮禁用）。"""
        route = self.current_draft()
        if route is None or connection_id not in route.sentiment_candidates:
            return False
        return route.sentiment_candidates.index(connection_id) < len(route.sentiment_candidates) - 1

    def add_sentiment_candidate(self, connection_id: str) -> None:
        """追加独立情绪子候选（仅新闻场景；已选连接不重复添加）。"""
        route = self.current_draft()
        if route is None or route.scenario_id != "news_annotation":
            return
        if connection_id in route.sentiment_candidates:
            return
        # 会诊连接不得与子候选为同一连接：追加为子候选时自动清除已选的会诊连接。
        advisor = None if route.advisor_connection_id == connection_id else route.advisor_connection_id
        self._apply_route(
            replace(
                route, sentiment_candidates=(*route.sentiment_candidates, connection_id), advisor_connection_id=advisor
            )
        )

    def remove_sentiment_candidate(self, connection_id: str) -> None:
        """移除独立情绪子候选（不删除连接定义）。"""
        route = self.current_draft()
        if route is None or connection_id not in route.sentiment_candidates:
            return
        index = route.sentiment_candidates.index(connection_id)
        new_candidates = route.sentiment_candidates[:index] + route.sentiment_candidates[index + 1 :]
        self._apply_sentiment_current(route, new_candidates)

    def move_sentiment_up(self, connection_id: str) -> None:
        """上移独立情绪子候选；首行时 no-op。"""
        route = self.current_draft()
        if route is None or connection_id not in route.sentiment_candidates:
            return
        index = route.sentiment_candidates.index(connection_id)
        if index == 0:
            return
        candidates = list(route.sentiment_candidates)
        candidates[index - 1], candidates[index] = candidates[index], candidates[index - 1]
        self._apply_sentiment_current(route, tuple(candidates))

    def move_sentiment_down(self, connection_id: str) -> None:
        """下移独立情绪子候选；末行时 no-op。"""
        route = self.current_draft()
        if route is None or connection_id not in route.sentiment_candidates:
            return
        index = route.sentiment_candidates.index(connection_id)
        if index >= len(route.sentiment_candidates) - 1:
            return
        candidates = list(route.sentiment_candidates)
        candidates[index + 1], candidates[index] = candidates[index], candidates[index + 1]
        self._apply_sentiment_current(route, tuple(candidates))

    def undo_last_move(self) -> None:
        """撤销最后一次移动 / 移除（单级，只改草稿）；无记录即 no-op。"""
        if self._undo is None:
            return
        undo = self._undo
        self._undo = None
        route = _route_by_id(self._state.routes, undo.scenario_id)
        if route is None:
            self._set_state(undo_available=False)
            return
        candidates = list(route.candidates)
        if undo.action == "remove":
            if undo.connection_id not in candidates:
                index = min(undo.index, len(candidates))
                candidates.insert(index, undo.connection_id)
        elif undo.action == "move_up":
            # 逆操作：符号回头部方向
            if undo.connection_id in candidates:
                index = candidates.index(undo.connection_id)
                if index < len(candidates) - 1:
                    candidates[index], candidates[index + 1] = candidates[index + 1], candidates[index]
        elif undo.action == "move_down":
            if undo.connection_id in candidates:
                index = candidates.index(undo.connection_id)
                if index > 0:
                    candidates[index - 1], candidates[index] = candidates[index], candidates[index - 1]
        new_route = replace(route, candidates=tuple(candidates))
        new_routes = _replace_route(self._state.routes, undo.scenario_id, new_route)
        self._bump_draft_version(undo.scenario_id)
        self._set_state(
            routes=new_routes,
            dirty_counts=_compute_dirty_counts(new_routes, self._state.committed_routes),
            undo_available=False,
        )

    def toggle_advanced(self) -> None:
        self._set_state(advanced_expanded=not self._state.advanced_expanded)

    # ------------------------------------------------------------------
    # 场景启用 / 情绪模式（F13：草稿字段命令）
    # ------------------------------------------------------------------

    def set_route_enabled(self, enabled: bool) -> None:
        """切换当前场景草稿启用态（同步命令，R16 安全）。

        enabled 不进 dirty 计数（徽标只反映候选差异）；语义变化经
        ``_semantic_route_for_save`` 在保存时递增 route_revision 一并落盘。
        """
        route = self.current_draft()
        if route is None or route.enabled == enabled:
            return
        new_route = replace(route, enabled=enabled)
        new_routes = _replace_route(self._state.routes, route.scenario_id, new_route)
        self._bump_draft_version(route.scenario_id)
        self._set_state(
            routes=new_routes,
            dirty_counts=_compute_dirty_counts(new_routes, self._state.committed_routes),
        )

    def set_sentiment_mode(self, mode: str) -> None:
        """切换新闻场景情绪模式（bundled / dedicated）；非新闻场景或同值 no-op。"""
        route = self.current_draft()
        if route is None or route.scenario_id != "news_annotation":
            return
        if mode not in _SENTIMENT_MODES or mode == route.sentiment_mode:
            return
        new_route = replace(route, sentiment_mode=mode)
        new_routes = _replace_route(self._state.routes, route.scenario_id, new_route)
        self._bump_draft_version(route.scenario_id)
        self._set_state(
            routes=new_routes,
            dirty_counts=_compute_dirty_counts(new_routes, self._state.committed_routes),
        )

    def set_advisor_connection(self, connection_id: str | None) -> None:
        """设置会诊连接（``None`` = 不启用）；未知连接或与任何候选冲突时 no-op。

        会诊连接必须是与主候选/子候选不同的连接（同一连接无法提供「不同模型」，
        配置模型亦会拒绝）；草稿只做前端一致性保护，最终以配置校验为准。
        """
        route = self.current_draft()
        if route is None:
            return
        normalized = connection_id or None
        if normalized is not None:
            known = {option.connection_id for option in self._state.available_connections}
            if normalized not in known:
                return
            if normalized in route.candidates or normalized in route.sentiment_candidates:
                return
        if normalized == route.advisor_connection_id:
            return
        self._apply_route(replace(route, advisor_connection_id=normalized))

    # ------------------------------------------------------------------
    # 向导阶段内草稿连接注入 / 悬空校验（F13）
    # ------------------------------------------------------------------

    def attach_in_wizard_option(self, option: Mapping[str, Any] | None) -> None:
        """注入向导当前子步骤的草稿连接为候选选项（幂等；None 清除注入）。

        - 注入项仅进入 ``available_connections`` 供选择器引用，不影响已提交快照；
        - 同 id 覆盖既有选项形态（编辑已有连接时草稿与快照同 id），被覆盖的原选项
          记为 shadow，清除注入时恢复（防误删快照连接）；
        - ``option=None``：prior_id 为 None 时 no-op（尚未注入过）；否则恢复 shadow
          或移除注入项（子步骤切换 / 离开模型阶段即清除）；
        - ``load()`` 重建快照选项并重置注入追踪。
        """
        prior_id = self._wizard_option_id
        if option is None:
            if prior_id is None:
                return
            shadow = self._wizard_option_shadow
            self._wizard_option_id = None
            self._wizard_option_shadow = None
            if shadow is not None:
                options = tuple(
                    shadow if o.connection_id == shadow.connection_id else o for o in self._state.available_connections
                )
            else:
                options = tuple(o for o in self._state.available_connections if o.connection_id != prior_id)
            self._set_state(available_connections=options)
            return

        new_option = _option_from_mapping(dict(option))
        if prior_id is not None and new_option.connection_id == prior_id:
            # 同一注入的形态刷新（草稿字段编辑）：shadow 语义不变。注入项可能因
            # 选项曾被整体重建而缺失，此时重新追加（防御；重基保留注入见
            # _rebuild_options_with_wizard_overlay）
            self._set_state(available_connections=self._overlay_option(self._state.available_connections, new_option))
            return

        options = self._state.available_connections
        if prior_id is not None:
            # 切换注入项前先撤销上一次注入（恢复 shadow 或移除旧注入项）
            old_shadow = self._wizard_option_shadow
            if old_shadow is not None:
                options = tuple(old_shadow if o.connection_id == old_shadow.connection_id else o for o in options)
            else:
                options = tuple(o for o in options if o.connection_id != prior_id)
        shadow: ConnectionOption | None = None
        if any(o.connection_id == new_option.connection_id for o in options):
            shadow = next(o for o in options if o.connection_id == new_option.connection_id)
            options = tuple(new_option if o.connection_id == new_option.connection_id else o for o in options)
        else:
            options = (*options, new_option)
        self._wizard_option_id = new_option.connection_id
        self._wizard_option_shadow = shadow
        self._set_state(available_connections=options)

    def unresolved_candidates(self, known_connection_ids: Iterable[str]) -> tuple[str, ...]:
        """全部场景草稿候选（主候选 + 独立情绪候选）中不在已知连接集合的 id（悬空校验，保序去重）。

        覆盖全部场景（不区分 enabled）：禁用场景的悬空候选同样会在启用时阻断
        执行，保存前一律拦截；独立情绪候选随 ``task_routes.sentiment`` 一同序列化，
        悬空引用在切换 dedicated 模式时不可解析，同等拦截。
        """
        known = {str(c) for c in known_connection_ids}
        unresolved: list[str] = []
        for route in self._state.routes:
            for connection_id in (*route.candidates, *route.sentiment_candidates):
                if connection_id not in known and connection_id not in unresolved:
                    unresolved.append(connection_id)
        return tuple(unresolved)

    # ------------------------------------------------------------------
    # 保存（只提交当前场景）
    # ------------------------------------------------------------------

    async def save_current_scenario(self) -> None:
        """CAS 提交当前场景草稿；其它场景以已提交值入 payload，不提交其未保存草稿。

        F01：发起即冻结本次保存形态（A）、payload 与场景草稿版本；``await`` 期间
        ScenarioRouteEditor 的移除 / 排序 / 启用开关仍可编辑形成 B，回执成功时只能
        以冻结的 A 更新 ``committed_routes``，并在版本未变时才对草稿对齐 / 清 dirty。
        """
        if self._state.save_state == _SAVE_SAVING:
            return
        scenario_id = self._state.selected_scenario
        route = _route_by_id(self._state.routes, scenario_id)
        if route is None:
            return

        # 冻结发起时快照：A 的保存形态、payload、CAS 期望 revision 与本场景编辑版本。
        expected_revision = self._config_revision
        save_route = self._save_route_for(scenario_id)
        # D6-08 保存门：独立情绪模式必须先具备合格且已授权（外发）的情绪候选，
        # 否则落盘必然产出无候选可用的专用情绪链（R21 不把不可用伪装为可用）。
        gate_message = self._sentiment_gate_message(save_route)
        if gate_message is not None:
            self._set_state(save_state=_SAVE_ERROR, message=gate_message)
            return
        start_version = self._draft_version(scenario_id)
        payload = self._build_payload_with_route(scenario_id, save_route)

        self._set_state(save_state=_SAVE_SAVING, message=Message("model_routes_saving"))
        operation_id = str(uuid.uuid4())
        try:
            outcome = await self._service.save_draft(payload, expected_revision, operation_id)
        except asyncio.CancelledError:
            raise  # R2: 必须传播
        except ModelConfigurationConflictError:
            self._set_state(save_state=_SAVE_CONFLICT, message=Message("model_routes_save_conflict"))
            return
        except Exception:
            self._set_state(save_state=_SAVE_ERROR, message=Message("model_routes_save_failed"))
            return

        receipt_revision = (
            outcome.committed_revision if outcome.committed_revision is not None else outcome.current_revision
        )
        if outcome.status == "committed" and receipt_revision is not None and receipt_revision < self._config_revision:
            # 迟到回执（MR-001）：等待期间基线已被更新（重基 / 新回执）前移，本次提交内容
            # 已非最新基线——只结束 saving 并宣告已提交；不得以冻结的旧 A 覆盖 committed
            # 行、不得回退 revision、不得动草稿。宿主 effect 经 commit_seq 触发重基。
            self._set_state(
                save_state=_SAVE_COMMITTED,
                message=Message("model_routes_save_committed"),
                commit_seq=self._state.commit_seq + 1,
            )
            return

        self._absorb_revision(outcome)
        if outcome.status == "committed":
            # 基线只能由发起时冻结的 A 更新，禁止重读等待期间可能已变为 B 的当前草稿。
            committed = _replace_route(self._state.committed_routes, scenario_id, save_route)
            if self._draft_version(scenario_id) == start_version:
                # 无在途编辑：草稿仍为 A，对齐回写（含递增后的 revision）并清 dirty / undo。
                routes = _replace_route(self._state.routes, scenario_id, save_route)
                self._undo = None
                self._set_state(
                    routes=routes,
                    committed_routes=committed,
                    dirty_counts=_compute_dirty_counts(routes, committed),
                    undo_available=False,
                    save_state=_SAVE_COMMITTED,
                    message=Message("model_routes_save_committed"),
                    # F30：提交完成序号递增，宿主 effect 检测后重基连接 VM（刷新其 _raw_routes，
                    # 防止下次连接保存以陈旧路由回退本次修订）
                    commit_seq=self._state.commit_seq + 1,
                )
            else:
                # 在途编辑形成 B：保留 B 与撤销事实，仅前移基线并相对 A 重算 dirty。
                self._set_state(
                    committed_routes=committed,
                    dirty_counts=_compute_dirty_counts(self._state.routes, committed),
                    save_state=_SAVE_COMMITTED,
                    message=Message("model_routes_save_committed"),
                    commit_seq=self._state.commit_seq + 1,
                )
        elif outcome.status == "commit_unknown":
            self._set_state(save_state=_SAVE_UNKNOWN, message=Message("model_routes_save_unknown"))
        else:  # not_committed：旧配置仍有效，保留草稿
            self._set_state(save_state=_SAVE_ERROR, message=Message("model_routes_save_not_committed"))

    # ------------------------------------------------------------------
    # 首次配置一键激活（F13）
    # ------------------------------------------------------------------

    async def activate_fresh_setup(self) -> bool:
        """一键激活迁移（F13）：service begin → seal → activate 编排的 VM 门面。

        预检：已激活幂等返回 True；无启用场景（enabled 且有候选）为「暂不用 AI」
        合法静默分支——返回 False 且 **message=None**（不告警）。sealed 屏障态
        放行 service（编排断点续走 activate 自愈）；draining / 未知 phase 经
        service 异常映射为 blocked 提示。

        Returns:
            True 已激活；False 未激活（原因经 message 反馈，静默分支为 None）。

        Raises:
            asyncio.CancelledError: 取消时显式 raise（R2）。
        """
        if self._state.migration_state == "active":
            return True
        if not any(r.enabled and r.candidates for r in self._state.routes):
            self._set_state(message=None)
            return False

        self._set_state(
            activation_in_progress=True,
            message=Message("model_routes_activation_activating"),
        )
        try:
            outcome = await self._service.activate_fresh_setup(
                self._config_revision, str(uuid.uuid4()), str(uuid.uuid4())
            )
        except asyncio.CancelledError:
            raise  # R2: 必须传播
        except ModelConfigurationConflictError:
            self._set_state(
                activation_in_progress=False,
                message=Message("model_routes_activation_conflict"),
            )
            return False
        except MigrationTransitionError:
            self._set_state(
                activation_in_progress=False,
                message=Message("model_routes_activation_blocked_transition"),
            )
            return False
        except Exception:
            self._set_state(
                activation_in_progress=False,
                message=Message("model_routes_activation_failed"),
            )
            return False

        self._absorb_revision(outcome)
        if outcome.status == "committed":
            self._set_state(activation_in_progress=False)
            await self.load()  # 激活后刷新迁移子域镜像（migration_state → active）
            return True
        if outcome.status == "commit_unknown":
            self._set_state(
                activation_in_progress=False,
                message=Message("model_routes_save_unknown"),
            )
            return False
        self._set_state(
            activation_in_progress=False,
            message=Message("model_routes_save_not_committed"),
        )
        return False

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _bump_draft_version(self, scenario_id: str) -> None:
        """递增场景草稿编辑版本（F01：保存回执据此识别在途编辑）。"""
        self._draft_versions[scenario_id] = self._draft_versions.get(scenario_id, 0) + 1

    def _draft_version(self, scenario_id: str) -> int:
        """返回场景草稿编辑版本（仅本 VM 内单调比较）。"""
        return self._draft_versions.get(scenario_id, 0)

    def _bump_all_draft_versions(self) -> None:
        """整表重载 / 重基后推进全部场景版本（在途保存不得回写旧内容）。"""
        for scenario_id in SCENARIO_IDS:
            self._bump_draft_version(scenario_id)

    def _apply_route(self, new_route: ScenarioRouteDraft, *, undo_available: bool | None = None) -> None:
        """写入整行草稿（递增编辑版本并重算未保存计数）。"""
        new_routes = _replace_route(self._state.routes, new_route.scenario_id, new_route)
        self._bump_draft_version(new_route.scenario_id)
        changes: dict[str, Any] = {
            "routes": new_routes,
            "dirty_counts": _compute_dirty_counts(new_routes, self._state.committed_routes),
        }
        if undo_available is not None:
            changes["undo_available"] = undo_available
        self._set_state(**changes)

    def _apply_current(
        self,
        route: ScenarioRouteDraft,
        candidates: tuple[str, ...],
        *,
        undo_available: bool | None = None,
    ) -> None:
        new_route = replace(route, candidates=candidates)
        new_routes = _replace_route(self._state.routes, route.scenario_id, new_route)
        self._bump_draft_version(route.scenario_id)
        changes: dict[str, Any] = {
            "routes": new_routes,
            "dirty_counts": _compute_dirty_counts(new_routes, self._state.committed_routes),
        }
        if undo_available is not None:
            changes["undo_available"] = undo_available
        self._set_state(**changes)

    def _apply_sentiment_current(self, route: ScenarioRouteDraft, sentiment_candidates: tuple[str, ...]) -> None:
        """写入独立情绪子候选（只改草稿，递增编辑版本并重算未保存计数）。"""
        new_route = replace(route, sentiment_candidates=sentiment_candidates)
        new_routes = _replace_route(self._state.routes, route.scenario_id, new_route)
        self._bump_draft_version(route.scenario_id)
        self._set_state(
            routes=new_routes,
            dirty_counts=_compute_dirty_counts(new_routes, self._state.committed_routes),
        )

    @staticmethod
    def _overlay_option(
        options: tuple[ConnectionOption, ...], injected: ConnectionOption
    ) -> tuple[ConnectionOption, ...]:
        """把注入项叠加到选项列表：同 id 替换，否则追加（不产生重复 id）。"""
        if any(o.connection_id == injected.connection_id for o in options):
            return tuple(injected if o.connection_id == injected.connection_id else o for o in options)
        return (*options, injected)

    def _rebuild_options_with_wizard_overlay(
        self, connections: tuple[Mapping[str, Any], ...]
    ) -> tuple[ConnectionOption, ...]:
        """由快照重建选项列表，并重新叠加向导阶段内草稿注入（MR-003）。

        快照重建整体替换 ``available_connections``；若不重新叠加注入项，未提交的
        草稿连接会被丢弃，而 ``_wizard_option_id`` 仍指向它，后续同 id 形态刷新
        也无法追回（选择器不再提供当前草稿连接）。

        - 注入项取自重建前的 ``available_connections``（其形态即当前草稿形态）；
        - 同 id 快照项由注入项覆盖，快照缺失该 id 时追加到末尾（不重复）；
        - ``_wizard_option_shadow`` 跟随新快照同 id 项，清除注入时恢复最新 revision
          而非被替换前的旧快照项；新快照已无该 id 时置 None（清除即移除注入项）。
        """
        snapshot_options = tuple(_option_from_mapping(c) for c in connections)
        if self._wizard_option_id is None:
            return snapshot_options
        injected = next(
            (o for o in self._state.available_connections if o.connection_id == self._wizard_option_id),
            None,
        )
        self._wizard_option_shadow = next(
            (o for o in snapshot_options if o.connection_id == self._wizard_option_id), None
        )
        if injected is None:
            return snapshot_options
        return self._overlay_option(snapshot_options, injected)

    def _absorb_revision(self, outcome: ConfigurationSaveOutcome) -> None:
        """吸收回执 revision：只前移不回退（迟到回执不得回退已前移的 CAS 基线，R22）。"""
        new_revision = (
            outcome.committed_revision if outcome.committed_revision is not None else outcome.current_revision
        )
        if new_revision is not None and new_revision > self._config_revision:
            self._config_revision = new_revision

    def _sentiment_gate_message(self, route: ScenarioRouteDraft) -> Message | None:
        """独立情绪模式保存门（D6-08）：候选非空 + 适配器能力合格 + 远程已授权。

        - 仅 ``news_annotation`` 且 ``sentiment_mode == "dedicated"`` 生效；
        - 适配器资格：``gguf_sentiment`` 专用链，或 ``litellm_chat`` / ``gguf_chat``
          且该连接对 ``task_id="sentiment"`` 的能力证据非 ``unsupported``（证据缺失
          即 unknown，与 Executor 门控口径一致，不臆断禁用）；
        - 外发授权：需要外发的候选必须有当前目标 + 当前授权范围世代的有效 grant
          （与运行时 ``authorize_attempt`` 匹配口径同构）；本地 kind 不外发。

        Returns:
            ``None`` 表示通过；否则返回阻断保存的提示消息（不发起提交）。
        """
        if route.scenario_id != "news_annotation" or route.sentiment_mode != "dedicated":
            return None
        if not route.sentiment_candidates:
            return Message("model_routes_sentiment_requires_candidates")
        for connection_id in route.sentiment_candidates:
            option = next(
                (o for o in self._state.available_connections if o.connection_id == connection_id),
                None,
            )
            if option is None or not option.enabled:
                return Message("model_routes_sentiment_candidate_ineligible")
            if not self._sentiment_capable(option):
                return Message("model_routes_sentiment_candidate_ineligible")
            if self._sentiment_requires_egress(option) and not self._sentiment_has_egress_grant(connection_id):
                return Message("model_routes_sentiment_egress_required")
        return None

    @staticmethod
    def _sentiment_capable(option: ConnectionOption) -> bool:
        """连接是否可承载独立情绪子任务（D6-08 适配器能力资格）。"""
        if option.adapter_kind == _SENTIMENT_ADAPTER_KIND:
            return True
        if option.adapter_kind in _SENTIMENT_CHAT_ADAPTER_KINDS:
            return option.capability_for(_SENTIMENT_TASK_ID) != "unsupported"
        return False  # 未知 kind fail-closed（不臆断可用）

    @staticmethod
    def _sentiment_requires_egress(option: ConnectionOption) -> bool:
        """候选是否产生网络外发（未知 kind fail-closed 一律要求授权）。"""
        return adapter_kind_requires_egress(option.adapter_kind)

    def _sentiment_has_egress_grant(self, connection_id: str) -> bool:
        """该情绪候选是否持有当前目标 + 当前授权范围世代的有效外发授权。"""
        raw = next((c for c in self._raw_connections if str(c.get("connection_id")) == connection_id), None)
        if raw is None:
            return False
        target = normalize_egress_target(raw.get("api_base"))
        if target is None:
            return False
        return any(
            str(grant.get("connection_id")) == connection_id
            and grant.get("purpose") == "news_annotation"
            and grant.get("target_fingerprint") == target
            and grant.get("scope_version") == self._security_scope_version
            and not grant.get("revoked_at")
            for grant in self._security_grants
        )

    def _save_route_for(self, scenario_id: str) -> ScenarioRouteDraft:
        """当前场景草稿的「保存形态」：语义相对已提交基线变化时递增 route_revision。

        草稿不存在时回退已提交行（调用方保证场景存在，防御性兜底）。
        """
        draft = _route_by_id(self._state.routes, scenario_id)
        if draft is None:
            draft = _route_by_id(self._state.committed_routes, scenario_id)
        committed = _route_by_id(self._state.committed_routes, scenario_id)
        return _semantic_route_for_save(draft, committed) if draft is not None else _default_draft(scenario_id)

    def all_routes_payload(self) -> list[dict[str, Any]]:
        """全部场景草稿序列化（§11.6 向导原子提交本阶段全部差异）。

        F14：每行按语义变化递增 route_revision，未编辑场景保持原 revision。
        """
        committed = {r.scenario_id: r for r in self._state.committed_routes}
        return [
            _route_to_payload(_semantic_route_for_save(route, committed.get(route.scenario_id)))
            for route in self._state.routes
        ]

    def build_payload(self, scenario_id: str) -> dict[str, Any]:
        """重建 ``model_management`` payload：当前场景用草稿，其余用已提交值。

        迁移子域（migration_state / migration_transition）不入草稿 payload，
        由迁移专用命令独占、CAS 以磁盘现值回填（F07）。
        F14：其余场景经无损草稿模型序列化（独立情绪候选 / 执行参数保留），
        当前场景语义变化递增 route_revision。
        F01：保存流程经 ``_build_payload_with_route`` 传入发起时冻结的 A。
        """
        return self._build_payload_with_route(scenario_id, self._save_route_for(scenario_id))

    def _build_payload_with_route(self, scenario_id: str, save_route: ScenarioRouteDraft) -> dict[str, Any]:
        """以给定当前场景保存形态（A）构建 payload；保存发起与回执共用同一 A（F01）。"""
        committed = {r.scenario_id: r for r in self._state.committed_routes}
        routes: list[dict[str, Any]] = []
        for sid in SCENARIO_IDS:
            route = committed.get(sid)
            if route is None:
                continue
            routes.append(_route_to_payload(route))
        # 用冻结的当前场景保存形态覆盖对应行（只提交当前场景；F14 语义递增 revision）
        routes = [  # 保持 SCENARIO_IDS 稳定顺序
            _route_to_payload(save_route) if r["scenario_id"] == scenario_id else r for r in routes
        ]
        return {
            "schema_version": 1,
            "config_revision": self._config_revision,
            "connections": [dict(c) for c in self._raw_connections],
            "scenario_routes": routes,
            "usage_policy": dict(self._usage_policy),
        }
