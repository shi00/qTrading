"""Composer 切片 VM（F-12b）：首问输入、资料区、MCP/模型/角色/Skill 与预算提示。

字段归属见 ``COMPOSER_FIELDS``；命令直接写组合根聚合 state（单一写入口）。
F-07 预算重算防抖任务由本 VM 独占持有，``dispose()`` 级联取消（R2）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, cast

from ui.viewmodels.research_observer_slice_base import ResearchObserverSliceViewModel
from utils.thread_pool import TaskType, ThreadPoolManager
from ui.viewmodels.research_observer_view_model import (
    BUDGET_DEBOUNCE_SECONDS,
    COMPOSER_MODES,
    MATERIALS_UNAVAILABLE_EMPTY,
    MATERIALS_UNAVAILABLE_NO_TARGET,
    MATERIALS_UNAVAILABLE_NOT_WIRED,
    MATERIALS_UNAVAILABLE_TARGET_REVISION,
    MATERIAL_TRANSFER_ERROR_KEYS,
    MATERIAL_MAX_ITEMS,
    SESSION_MODEL_SOURCE_DEFAULT,
    SESSION_MODEL_SOURCE_ROLE,
    SESSION_MODEL_SOURCE_SESSION,
    SESSION_MODEL_UNAVAILABLE_KEY,
    UNAVAILABLE_NOT_WIRED,
    MaterialCandidate,
    ModelConnectionOption,
    Mode,
    RejectedMaterialView,
    RoleOption,
    SkillOption,
    _business_research_preparer,
    _material_from_candidate,
    _materials_command_id,
    _research_connections,
    _to_service_material,
    build_model_connection_options,
    build_role_options,
    estimate_budget,
)


class ComposerViewModel(ResearchObserverSliceViewModel):
    """首问/资料/模型/角色/Skill/预算切片（F-07 防抖任务本 VM 持有）。"""

    def __init__(self, shell: Any, owned: Iterable[str]) -> None:
        super().__init__(shell, owned)
        #: 连接定义快照（预算估算读计费子域；不缓存秘密，仅含展示/计价字段）。
        self._connection_rows: dict[str, Mapping[str, Any]] = {}
        #: 目录身份映射（identity_key → 服务身份）；范围选择提交时据此还原强类型身份。
        self._mcp_identities: dict[str, Any] = {}
        #: 预算估算票据：文本变化期间的旧估算结果不得覆盖新估算。
        self._budget_ticket = 0
        #: F-07 预算重算防抖任务：仅保留最新一次，新输入取消未到期任务。
        self._budget_debounce_task: asyncio.Task[Any] | None = None

    # -- 首问输入 ----------------------------------------------------------

    def set_composer_text(self, text: str) -> None:
        """记录首问正文（纯状态；收起观察层不清稿）。"""

        self._set_state(composer_text=text)

    def set_composer_mode(self, mode: str) -> None:
        """记录用户选择的模式（只接受三值；未知值不改写当前模式）。"""

        if mode in COMPOSER_MODES:
            self._set_state(composer_mode=mode)

    def set_composer_compact(self, enabled: bool) -> None:
        """记录本轮发送前是否整理上下文（仅本轮生效）。"""

        self._set_state(composer_compact_next=bool(enabled))

    def set_composer_compact_focus(self, text: str) -> None:
        """记录整理上下文时可选的保留重点（空串等价于未指定）。"""

        self._set_state(composer_compact_focus=text if isinstance(text, str) else "")

    async def prepare_draft_send(self, session_id: str, draft_revision: int) -> None:
        """把会话草稿载入发送区（正文/模式/已冻结资料引用）；不发送、不派发。

        读取失败/稿版不符/已清理/已转移/空稿一律如实报 key，不把空正文或旧资料
        当作可发送内容（R21）；载入后用户点「发送」才真正受理。
        """

        if self._state.composer_pending:
            return
        await self._shell.load_draft(session_id, draft_revision)
        draft = self._shell.state.session_draft
        if (
            draft is None
            or draft.draft_revision != draft_revision
            or draft.session_id != session_id
            or draft.cleaned
            or draft.transferred
            or draft.is_empty
            or draft.text is None
        ):
            self._set_state(composer_error_key="agent_research_draft_send_unavailable")
            return
        mode = draft.mode if draft.mode in COMPOSER_MODES else self._state.composer_mode
        self._set_state(
            composer_text=draft.text,
            composer_mode=mode,
            composer_source_refs=draft.source_refs,
            composer_source_draft_revision=draft.draft_revision,
            composer_error_key=None,
        )

    # -- 研究资料：添加资料 / 已读未读 / 限额 / 并入或转移 ----------

    def attach_materials(self, candidates: Sequence[MaterialCandidate]) -> None:
        """逐件接收候选资料并判定已读状态；超限/非法如实拒绝并保留原因码（R21）。"""

        accepted = list(self._state.materials)
        rejected = list(self._state.rejected_materials)
        seen = {material.key for material in accepted}
        for candidate in candidates:
            material, reason = _material_from_candidate(candidate)
            if material is None:
                rejected.append(
                    RejectedMaterialView(candidate.display_name, candidate.kind, reason or "material_kind_invalid")
                )
                continue
            if len(accepted) >= MATERIAL_MAX_ITEMS:
                rejected.append(RejectedMaterialView(material.display_name, material.kind, "material_count_exceeded"))
                continue
            if material.key in seen:
                rejected.append(RejectedMaterialView(material.display_name, material.kind, "material_duplicate"))
                continue
            accepted.append(material)
            seen.add(material.key)
        self._set_state(
            materials=tuple(accepted),
            rejected_materials=tuple(rejected[-MATERIAL_MAX_ITEMS * 2 :]),
            materials_error_key=None,
            materials_error_code=None,
            materials_notice_key=None,
            materials_transfer_notice_key=None,
            materials_transfer_error_key=None,
            materials_transfer_error_code=None,
        )

    def remove_material(self, key: str) -> None:
        """移除一件已接收资料（不补位；名额按剩余件数重新计算）。"""

        self._set_state(
            materials=tuple(material for material in self._state.materials if material.key != key),
            materials_notice_key=None,
            materials_transfer_notice_key=None,
        )

    def select_materials_target(self, session_id: str | None) -> None:
        """选择目标会话（仅接受当前有效会话；不存在则不写入，避免看似可选）。"""

        if session_id is None:
            self._set_state(materials_target_session_id=None)
            return
        if any(item.session_id == session_id for item in self._state.material_target_options()):
            self._set_state(materials_target_session_id=session_id)

    async def add_materials_to_existing_session(self) -> None:
        """把已选资料并入目标会话的既有草稿（只保存，不发送）。"""

        await self._submit_materials_transfer(transfer=False)

    async def transfer_draft_to_target(self) -> None:
        """把资料包作为草稿转移到目标（空稿）会话（只保存，不发送）。"""

        await self._submit_materials_transfer(transfer=True)

    async def _submit_materials_transfer(self, *, transfer: bool) -> None:
        """并入/转移共用入口：能力/目标/清单/版本前置检查，失败一律如实报码。"""

        state = self._state
        if state.materials_transfer_pending:
            return
        if not state.materials_transfer_available:
            self._set_state(
                materials_transfer_error_key=state.materials_transfer_unavailable_key,
                materials_transfer_error_code="not_wired",
            )
            return
        target = state.material_target()
        if target is None:
            self._set_state(
                materials_transfer_error_key=MATERIALS_UNAVAILABLE_NO_TARGET,
                materials_transfer_error_code="target_session_missing",
            )
            return
        if not state.materials:
            self._set_state(
                materials_transfer_error_key=MATERIALS_UNAVAILABLE_EMPTY,
                materials_transfer_error_code="material_empty",
            )
            return
        if target.revision is None or target.revision < 1:
            self._set_state(
                materials_transfer_error_key=MATERIALS_UNAVAILABLE_TARGET_REVISION,
                materials_transfer_error_code="target_revision_unknown",
            )
            return
        if self._service is None:
            self._set_state(
                materials_transfer_error_key=MATERIALS_UNAVAILABLE_NOT_WIRED,
                materials_transfer_error_code="not_wired",
            )
            return
        materials = tuple(_to_service_material(material) for material in state.materials)
        target_revision = target.revision
        command_id = _materials_command_id(target.session_id, target_revision, state.materials)
        self._set_state(
            materials_transfer_pending=True,
            materials_transfer_error_key=None,
            materials_transfer_error_code=None,
            materials_transfer_notice_key=None,
        )
        try:
            preparer = _business_research_preparer(self._service)
            if transfer:
                transferred = await preparer.transfer_draft(
                    user_scope=self._user_scope,
                    target_session_id=target.session_id,
                    materials=materials,
                    command_id=command_id,
                    target_draft_revision=target_revision,
                )
                revision = transferred.target_revision
            else:
                merged = await preparer.add_materials_to_session(
                    user_scope=self._user_scope,
                    target_session_id=target.session_id,
                    materials=materials,
                    command_id=command_id,
                )
                revision = merged.draft_revision
        except asyncio.CancelledError:
            self._set_state(materials_transfer_pending=False)
            raise
        except Exception as exc:
            code = str(getattr(exc, "code", type(exc).__name__))
            self._set_state(
                materials_transfer_pending=False,
                materials_transfer_error_code=code,
                materials_transfer_error_key=MATERIAL_TRANSFER_ERROR_KEYS.get(
                    code, "agent_research_materials_error_unknown"
                ),
            )
            return
        self._set_state(
            materials_transfer_pending=False,
            materials=(),
            rejected_materials=(),
            materials_transfer_error_key=None,
            materials_transfer_error_code=None,
            materials_transfer_notice_key=(
                "agent_research_materials_notice_transferred" if transfer else "agent_research_materials_notice_added"
            ),
            materials_transfer_notice_params=(
                ("name", target.title or target.session_id),
                ("revision", str(revision)),
            ),
        )
        await self._shell.load_sessions()
        if target.session_id == state.session_id:
            await self._refresh(target.session_id)

    # -- 研究侧 MCP 范围（J25） --------------------------------------------

    def cancel_preflight(self) -> None:
        """取消本次外发确认（保留正文与资料，不发送）。"""

        self._set_state(
            preflight_pending=False,
            preflight_materials=(),
            preflight_error_key=None,
            preflight_error_code=None,
        )

    async def confirm_preflight_and_send(self) -> None:
        """确认本次外发并按当前资料发送首问（一键，但仍逐派发新鲜核权）。

        - 确认只覆盖本次发送；资料并入会话草稿后携带其冻结 ``source_refs`` 受理，
          真正的逐派发资料许可仍由执行期决定创建并逐次核权（ADR-0016），不落跨轮
          总许可；
        - 确认后资料已变化（增删）即拒绝，不把「已确认范围」外发成别的范围（R21）；
        - 无当前会话/资料并入失败如实报原因，资料与正文保留，可重试。
        """

        state = self._state
        if not state.preflight_pending or state.composer_pending:
            return
        if state.materials != state.preflight_materials:
            self._set_state(
                preflight_pending=False,
                preflight_materials=(),
                composer_error_key="agent_research_preflight_stale",
            )
            return
        session_id = self._shell.state.session_id
        if session_id is None:
            self._set_state(
                preflight_pending=False,
                composer_error_key="agent_research_preflight_no_session",
            )
            return
        if self._service is None or not state.materials_transfer_available:
            self._set_state(preflight_error_key=state.materials_transfer_unavailable_key)
            return
        materials = tuple(_to_service_material(material) for material in state.materials)
        command_id = _materials_command_id(session_id, self._shell.state.session_draft_revision, state.materials)
        self._set_state(preflight_error_key=None, preflight_error_code=None)
        try:
            preparer = _business_research_preparer(self._service)
            merged = await preparer.add_materials_to_session(
                user_scope=self._user_scope,
                target_session_id=session_id,
                materials=materials,
                command_id=command_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = str(getattr(exc, "code", type(exc).__name__))
            self._set_state(
                preflight_error_key=MATERIAL_TRANSFER_ERROR_KEYS.get(code, "agent_research_preflight_merge_failed"),
                preflight_error_code=code,
            )
            return
        revision = merged.draft_revision
        self._set_state(materials=(), rejected_materials=())
        self._shell.apply_state(session_draft_revision=revision)
        await self._shell.load_draft(session_id, revision)
        draft = self._shell.state.session_draft
        if draft is None or draft.draft_revision != revision:
            self._set_state(
                preflight_pending=False,
                preflight_materials=(),
                composer_error_key="agent_research_preflight_stale",
            )
            return
        self._set_state(
            preflight_pending=False,
            preflight_materials=(),
            composer_source_refs=draft.source_refs,
            composer_source_draft_revision=draft.draft_revision,
        )
        await self.send_first_question()

    async def load_mcp_scope(self) -> None:
        """读取可选的 MCP 服务目录；目录未接线保持不可用，读取失败如实报错。"""

        catalog = self._mcp_catalog
        if catalog is None:
            return
        try:
            configs = await catalog.list_services()
        except asyncio.CancelledError:
            raise
        except Exception:
            self._set_state(mcp_scope_error_key="agent_research_mcp_scope_error")
            return
        self._mcp_identities = {config.identity.stable_key(): config.identity for config in configs}
        options = tuple((config.identity.stable_key(), config.display_name) for config in configs)
        selected = tuple(key for key in self._state.mcp_scope_selected if key in self._mcp_identities)
        self._set_state(
            mcp_scope_options=options,
            mcp_scope_selected=selected,
            mcp_scope_error_key=None,
        )

    def toggle_mcp_scope(self, identity_key: str) -> None:
        """勾选/取消本次允许的 MCP 服务（只接受目录内服务；空选择=不使用 MCP）。"""

        if identity_key not in self._mcp_identities and not any(
            key == identity_key for key, _label in self._state.mcp_scope_options
        ):
            return
        selected = set(self._state.mcp_scope_selected)
        if identity_key in selected:
            selected.discard(identity_key)
        else:
            selected.add(identity_key)
        self._set_state(mcp_scope_selected=tuple(sorted(selected)))

    # -- 研究侧模型/角色选择（F16/F27/J23） --------------------------------

    async def load_model_selection(self) -> None:
        """读取研究场景候选连接与角色选项（只读；目录缺失/失败如实报 key）。"""

        role_options, role_catalog_error = await self._load_role_options()
        current_role = self._state.role_selection
        role_selection = current_role
        if role_selection is None or self._role_option(role_options, role_selection) is None:
            role_selection = next((option.role_key for option in role_options if option.eligible), None)
        if role_selection != current_role:
            # 角色变化即作废旧角色的 Skill 授权视图与手选（不把上一角色能力带入）。
            self._set_state(
                skill_scope_available=False,
                skill_scope_error_key=None,
                skill_options=(),
                skill_selection=(),
            )
        catalog = self._model_catalog
        if catalog is None:
            self._set_state(
                role_options=role_options,
                role_selection=role_selection,
                role_selection_error_key=None,
                role_catalog_error_key=role_catalog_error,
                model_selection_available=False,
                model_selection_explicit=False,
            )
            return
        try:
            snapshot = await catalog.get_snapshot()
        except asyncio.CancelledError:
            raise
        except Exception:
            self._set_state(
                role_options=role_options,
                role_selection=role_selection,
                role_selection_error_key=None,
                role_catalog_error_key=role_catalog_error,
                model_selection_error_key="agent_research_model_selection_error",
                model_selection_explicit=False,
            )
            return
        options = build_model_connection_options(snapshot)
        self._connection_rows = _research_connections(snapshot)
        current_model = self._state.model_selection
        model_selection = current_model if self._option(options, current_model) is not None else None
        if model_selection is None:
            model_selection = next((option.connection_id for option in options if option.eligible), None)
        self._set_state(
            model_selection=model_selection,
            model_selection_explicit=False,
            model_selection_available=True,
            model_options=options,
            model_selection_error_key=None if options else "agent_research_model_selection_route_unavailable",
            role_options=role_options,
            role_selection=role_selection,
            role_selection_error_key=None,
            role_catalog_error_key=role_catalog_error,
        )
        # 角色选择落定后，若尚无会话级选择，来源标签可能从默认升级为「角色继承」。
        if self._state.session_model_connection_id is None:
            self._set_state(session_model_source_key=self._derive_session_model_source(None))

    async def _load_role_options(self) -> tuple[tuple[RoleOption, ...], str | None]:
        """预置角色 + 自定义角色目录的活跃角色；目录失败如实报 key（不冒充无自定义角色）。"""

        options: list[RoleOption] = list(build_role_options())
        catalog = self._role_catalog
        if catalog is None:
            return tuple(options), None
        try:
            active = await catalog.list_active()
        except asyncio.CancelledError:
            raise
        except Exception:
            # 目录失败不得静默丢自定义角色：保留既有选项（含已选角色），只报 key。
            merged: dict[str, RoleOption] = {option.role_key: option for option in build_role_options()}
            for existing in self._state.role_options:
                merged.setdefault(existing.role_key, existing)
            return tuple(merged.values()), "agent_research_role_catalog_error"
        seen = {option.role_key for option in options}
        for definition in active:
            role_id = getattr(definition, "role_id", None)
            if not isinstance(role_id, str) or not role_id or role_id in seen:
                continue
            version = getattr(definition, "role_version", None)
            display_name = getattr(definition, "display_name", None)
            options.append(
                RoleOption(
                    role_key=role_id,
                    name_key="agent_research_role_name_unknown",
                    version=version if isinstance(version, str) and version.strip() else None,
                    reject_key=None
                    if isinstance(version, str) and version.strip()
                    else "agent_research_role_selection_version_missing",
                    display_name=display_name if isinstance(display_name, str) and display_name.strip() else None,
                )
            )
            seen.add(role_id)
        return tuple(options), None

    async def load_role_skill_scope(self) -> None:
        """按当前角色读取已授权的 Skill 版本（``RoleSkillAssignment.enabled``）。"""

        option = self._role_option(self._state.role_options, self._state.role_selection)
        reader = getattr(self._service, "read_role_skill_assignment", None)
        if option is None or option.version is None or not callable(reader):
            self._set_state(
                skill_scope_available=False,
                skill_scope_error_key=None,
                skill_options=(),
                skill_selection=(),
            )
            return
        read_assignment = cast(Callable[..., Awaitable[Any]], reader)
        try:
            assignment = await read_assignment(
                user_scope=self._user_scope,
                role_id=option.role_key,
                role_version=option.version,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            self._set_state(
                skill_scope_available=False,
                skill_scope_error_key="agent_research_skill_scope_error",
                skill_options=(),
                skill_selection=(),
            )
            return
        enabled = tuple(getattr(assignment, "enabled", ()) or ())
        options = tuple(
            SkillOption(
                skill_id=ref.skill_id,
                version=str(ref.version),
                display_name=ref.skill_id,
            )
            for ref in enabled
            if isinstance(getattr(ref, "skill_id", None), str) and getattr(ref, "skill_id", "")
        )
        allowed = {option.key for option in options}
        selected = tuple(key for key in self._state.skill_selection if key in allowed)
        self._set_state(
            skill_scope_available=True,
            skill_scope_error_key=None,
            skill_options=options,
            skill_selection=selected,
        )

    def toggle_deep_review(self) -> None:
        """切换本次首问的深度复核开关（纯状态；随首问冻结进 manifest）。"""

        if self._state.composer_pending:
            return
        self._set_state(deep_review_enabled=not self._state.deep_review_enabled)

    def toggle_role_skill(self, skill_id: str, version: str) -> None:
        """勾选/取消本次允许的 Skill：只接受当前角色已授权选项（不越权手选）。"""

        key = (skill_id, str(version))
        if not any(option.key == key for option in self._state.skill_options):
            self._set_state(skill_scope_error_key="agent_research_skill_selection_unknown")
            return
        selected = set(self._state.skill_selection)
        if key in selected:
            selected.discard(key)
        else:
            selected.add(key)
        self._set_state(skill_selection=tuple(sorted(selected)), skill_scope_error_key=None)

    async def _role_capability_bounds(self) -> tuple[frozenset[str] | None, frozenset[str] | None, str | None]:
        """解析当前角色的授权上限（``skill:<id>@<ver>`` / MCP ``stable_key``）。"""

        option = self._role_option(self._state.role_options, self._state.role_selection)
        if option is None or option.version is None:
            return None, None, None
        skills: frozenset[str] | None = None
        reader = getattr(self._service, "read_role_skill_assignment", None)
        if callable(reader):
            read_assignment = cast(Callable[..., Awaitable[Any]], reader)
            try:
                assignment = await read_assignment(
                    user_scope=self._user_scope,
                    role_id=option.role_key,
                    role_version=option.version,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                return None, None, "agent_research_skill_scope_error"
            enabled = tuple(getattr(assignment, "enabled", ()) or ())
            skills = frozenset(f"skill:{ref.skill_id}@{ref.version}" for ref in enabled)
        mcp: frozenset[str] | None = None
        lister = getattr(self._mcp_catalog, "list_role_assignments", None) if self._mcp_catalog is not None else None
        if callable(lister):
            list_assignments = cast(Callable[..., Awaitable[Any]], lister)
            try:
                assignments = await list_assignments()
            except asyncio.CancelledError:
                raise
            except Exception:
                return skills, None, "agent_research_mcp_scope_error"
            matched = next(
                (
                    item
                    for item in assignments
                    if getattr(item, "role_id", None) == option.role_key
                    and getattr(item, "role_version", None) == option.version
                ),
                None,
            )
            mcp = frozenset(binding.identity.stable_key() for binding in (getattr(matched, "available", ()) or ()))
        return skills, mcp, None

    @staticmethod
    def _option(options: Sequence[ModelConnectionOption], connection_id: str | None) -> ModelConnectionOption | None:
        for option in options:
            if option.connection_id == connection_id:
                return option
        return None

    @staticmethod
    def _role_option(options: Sequence[RoleOption], role_key: str | None) -> RoleOption | None:
        for option in options:
            if option.role_key == role_key:
                return option
        return None

    async def select_model_connection(self, connection_id: str) -> None:
        """选择模型连接：仅接受研究场景路由候选且已启用；非法选择显式拒绝。"""

        option = self._option(self._state.model_options, connection_id)
        if option is None:
            self._set_state(model_selection_error_key="agent_research_model_selection_unknown")
            return
        if option.reject_key is not None:
            self._set_state(model_selection_error_key=option.reject_key)
            return
        self._set_state(
            model_selection=connection_id,
            model_selection_explicit=True,
            model_selection_error_key=None,
        )
        await self.refresh_budget_hint(debounce=False)

    async def select_session_model(self, connection_id: str) -> None:
        """选择本会话使用的模型连接（写入会话键，对新回合生效）。"""

        option = self._option(self._state.model_options, connection_id)
        if option is None:
            # 与「存储未接线」区分：未知/已删除连接用候选拒绝原因。
            self._set_state(session_model_error_key="agent_research_model_selection_unknown")
            return
        if option.reject_key is not None:
            self._set_state(session_model_error_key=option.reject_key)
            return
        store = self._session_models
        session_id = self._shell.state.session_id
        if store is None or session_id is None:
            self._set_state(session_model_error_key=SESSION_MODEL_UNAVAILABLE_KEY)
            return
        try:
            await store.write(session_id, connection_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._set_state(session_model_error_key=SESSION_MODEL_UNAVAILABLE_KEY)
            return
        self._set_state(
            session_model_connection_id=connection_id,
            session_model_source_key=SESSION_MODEL_SOURCE_SESSION,
            session_model_error_key=None,
        )

    async def clear_session_model(self) -> None:
        """清除会话级模型选择（回到角色/路由默认继承）；失败显式报错。"""

        store = self._session_models
        session_id = self._shell.state.session_id
        if store is None or session_id is None:
            self._set_state(session_model_error_key=SESSION_MODEL_UNAVAILABLE_KEY)
            return
        try:
            await store.clear(session_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._set_state(session_model_error_key=SESSION_MODEL_UNAVAILABLE_KEY)
            return
        self._set_state(
            session_model_connection_id=None,
            session_model_source_key=self._derive_session_model_source(None),
            session_model_error_key=None,
        )

    async def load_session_model(self, session_id: str) -> None:
        """读取会话级模型选择（有值即会话来源，无值按角色/默认来源）。"""

        store = self._session_models
        target = (session_id or "").strip()
        if store is None or not target:
            self._set_state(
                session_model_connection_id=None,
                session_model_source_key=self._derive_session_model_source(None),
                session_model_error_key=None,
            )
            return
        try:
            connection_id = await store.read(target)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._set_state(session_model_error_key=SESSION_MODEL_UNAVAILABLE_KEY)
            return
        if connection_id is None:
            self._set_state(
                session_model_connection_id=None,
                session_model_source_key=self._derive_session_model_source(None),
                session_model_error_key=None,
            )
            return
        self._set_state(
            session_model_connection_id=connection_id,
            session_model_source_key=SESSION_MODEL_SOURCE_SESSION,
            session_model_error_key=None,
        )

    def _derive_session_model_source(self, connection_id: str | None) -> str:
        """按「会话键 → 角色覆盖 → 路由默认」推导来源标签（VM 只产出 key）。"""

        if connection_id is not None:
            return SESSION_MODEL_SOURCE_SESSION
        resolver = self._role_model_resolver
        role_key = self._state.role_selection
        if resolver is not None and role_key is not None:
            resolved = resolver(role_key)
            if isinstance(resolved, str) and resolved.strip():
                return SESSION_MODEL_SOURCE_ROLE
        return SESSION_MODEL_SOURCE_DEFAULT

    def select_role(self, role_key: str) -> None:
        """选择研究角色：未知/子角色/版本缺失显式拒绝，不静默替换为默认角色。"""

        option = self._role_option(self._state.role_options, role_key)
        if option is None:
            self._set_state(role_selection_error_key="agent_research_role_selection_unknown")
            return
        if option.reject_key is not None:
            self._set_state(role_selection_error_key=option.reject_key)
            return
        self._set_state(
            role_selection=role_key,
            role_selection_error_key=None,
            # 切角色即作废旧角色的 Skill 授权视图与手选，避免把上一角色能力带入新角色。
            skill_scope_available=False,
            skill_scope_error_key=None,
            skill_options=(),
            skill_selection=(),
        )

    def _selected_connection(self) -> Mapping[str, Any] | None:
        """当前选择的连接定义（未选择/目录未载入 → None，不猜候选）。"""

        connection_id = self._state.model_selection
        if connection_id is None:
            return None
        return self._connection_rows.get(connection_id)

    async def refresh_budget_hint(self, *, debounce: bool = True) -> None:
        """发送前预算提示：按当前选择与正文估算（token 计数经 CPU 池，R16）。"""

        self._budget_ticket += 1
        ticket = self._budget_ticket
        current = asyncio.current_task()
        previous = self._budget_debounce_task
        # 显式重算不占用防抖位，仅作废可能到期的旧防抖任务。
        self._budget_debounce_task = current if debounce else None
        if previous is not None and previous is not current and not previous.done():
            previous.cancel()
        # 估算任务登记为 cancellable：本 VM dispose 时一并取消（F40）。
        if current is not None:
            self._track_inflight_cancellable()
        if debounce:
            try:
                await asyncio.sleep(BUDGET_DEBOUNCE_SECONDS)
            except asyncio.CancelledError:
                if self._budget_debounce_task is current:
                    self._budget_debounce_task = None
                raise  # R2: 取消必须传播
            if self._budget_debounce_task is current:
                self._budget_debounce_task = None
        if self.disposed:
            return
        if self._model_catalog is None:
            estimate = None
        else:
            estimate = await ThreadPoolManager().run_async(
                TaskType.CPU,
                estimate_budget,
                text=self._state.composer_text,
                connection=self._selected_connection(),
                token_counter=self._token_counter,
            )
            if ticket != self._budget_ticket:
                return
        if estimate == self._state.budget:
            return
        self._set_state(budget=estimate)

    # -- 首问发送 / 已审计划（F01/F21） ------------------------------------

    async def send_first_question(self) -> None:
        """发送首问：经注入的受理端口创建会话/受理（讨论/计划零派发属预期）。"""

        intake = self._intake
        if intake is None or not self._state.composer_available:
            self._set_state(composer_error_key=self._state.unavailable_reason_key or UNAVAILABLE_NOT_WIRED)
            return
        text = self._state.composer_text.strip()
        if not text:
            self._set_state(composer_error_key="agent_research_empty_draft")
            return
        mode = Mode(self._state.composer_mode)
        role_refs: tuple[tuple[str, str], ...] = ()
        role_key = self._state.role_selection
        if role_key is not None:
            role_option = self._role_option(self._state.role_options, role_key)
            if role_option is None or role_option.reject_key is not None or role_option.version is None:
                self._set_state(
                    composer_error_key=role_option.reject_key
                    if role_option is not None and role_option.reject_key is not None
                    else "agent_research_role_selection_unknown"
                )
                return
            role_refs = ((role_key, role_option.version),)
        if self._state.composer_pending:
            return
        if self._state.materials:
            # 携带本地资料：先就地确认本次外发范围（不静默发送、不落跨轮总许可）。
            self._set_state(
                preflight_pending=True,
                preflight_materials=self._state.materials,
                preflight_error_key=None,
                composer_error_key=None,
            )
            return
        source_refs = self._state.composer_source_refs
        prepared_revision = self._state.composer_source_draft_revision
        if prepared_revision is not None and prepared_revision != self._shell.state.session_draft_revision:
            # 载入草稿后稿版已被推进：旧资料范围不再代表当前草稿，拒绝静默沿用。
            self._set_state(composer_error_key="agent_research_draft_send_stale")
            return
        self._track_inflight_cancellable()
        # 先置 pending 再等待授权读取：避免两个并发首问在读取窗口内重复受理（重入保护）。
        self._set_state(
            composer_pending=True,
            composer_error_key=None,
            last_dispatch_reason=None,
            stream_tool_name=None,
        )
        # F-02：新会话在受理内才会生成 id；先订阅全会话，仅采纳主回合事件完成对接。
        self._shell.stream.start_stream_watch(self._shell.state.session_id)
        skill_refs: tuple[tuple[str, str], ...] = ()
        selection: tuple[Any, ...] = ()
        try:
            # 冻结能力 = 用户显式手选 ∩ 角色自身授权（默认能力不自动授予，R21）。
            allowed_skills, allowed_mcp, bounds_error = await self._role_capability_bounds()
            if bounds_error is not None:
                if mode is Mode.EXECUTE:
                    self._set_state(composer_pending=False, composer_error_key=bounds_error)
                    return
                # 讨论/计划零研究：授权未知时不携带任何外部能力，也不阻断直答/计划。
                allowed_skills = allowed_mcp = frozenset()
            skill_refs = self._state.skill_selection
            if allowed_skills is not None:
                skill_refs = tuple(ref for ref in skill_refs if f"skill:{ref[0]}@{ref[1]}" in allowed_skills)
            selection = tuple(
                self._mcp_identities[key] for key in self._state.mcp_scope_selected if key in self._mcp_identities
            )
            if allowed_mcp is not None:
                selection = tuple(identity for identity in selection if identity.stable_key() in allowed_mcp)
            # 会话键优先；新会话仅当用户**显式**选择过模型才写键（自动默认不写，
            # 读失败时也不覆盖已存键，如实保持继承）。
            preferred = self._state.session_model_connection_id
            if (
                preferred is None
                and self._state.model_selection_explicit
                and self._state.session_model_error_key is None
            ):
                preferred = self._state.model_selection
            result = await intake.start_question(
                text,
                mode=mode,
                session_id=self._shell.state.session_id,
                expected_revision=(
                    self._shell.state.session_draft_revision if self._shell.state.session_id is not None else 0
                ),
                role_prompt_refs=role_refs,
                skill_refs=skill_refs,
                mcp_selection=selection,
                deep_review=self._state.deep_review_enabled,
                model_connection_id=preferred,
                source_refs=source_refs,
                compact=self._state.composer_compact_next,
                compact_focus=(
                    self._state.composer_compact_focus.strip() or None if self._state.composer_compact_next else None
                ),
            )
        except asyncio.CancelledError:
            self._set_state(composer_pending=False)
            raise
        except Exception as e:
            self._set_state(composer_pending=False, composer_error_key=self._error_code(e))
            return
        # F-02：新会话 id 已生成并落库；改为精确会话订阅（后续叶流按该 id 分发）。
        returned_session_id = getattr(result, "session_id", None)
        if isinstance(returned_session_id, str) and returned_session_id:
            self._shell.stream.start_stream_watch(returned_session_id)
        main_turn = getattr(result, "main_turn", None)
        changes: dict[str, Any] = {
            "composer_pending": False,
            "composer_text": "",
            # 草稿资料已随受理冻结：发送区不再保留，避免下一问沿用旧资料范围。
            "composer_source_refs": (),
            "composer_source_draft_revision": None,
            # 整理上下文已随本轮消费：不复用到下一问（避免用户未察觉的静默压缩）。
            "composer_compact_next": False,
            "composer_compact_focus": "",
            # 选择随首问冻结（同会话内展示冻结值，不被后续点选静默改写）。
            "model_selection_frozen": self._state.model_selection,
            "role_selection_frozen": self._state.role_selection,
            "skill_selection_frozen": skill_refs,
            "deep_review_frozen": self._state.deep_review_enabled,
        }
        if main_turn is None:
            changes["last_dispatch_reason"] = self._dispatch_reason(result)
        else:
            loop_outcome = getattr(main_turn, "outcome", None)
            result = getattr(loop_outcome, "result", None)
            if result is not None:
                answer = getattr(result, "body_text", "")
            else:
                # 讨论直答不产出轮绑定成果：取循环已确认落库的答复文本；其余无答复
                # 终态（澄清/计划）该字段为 None，结论区保持空，不伪造（R21）。
                answer = getattr(loop_outcome, "discussion_answer_text", "")
            changes["last_answer_text"] = answer if isinstance(answer, str) else ""
            changes["last_dispatch_reason"] = None
            reference = getattr(main_turn, "plan_reference", None)
            if reference is not None:
                changes["plan_reference"] = (reference.execution_id, reference.plan_revision)
        self._set_state(**changes)
        reference = changes.get("plan_reference")
        if isinstance(reference, tuple) and len(reference) == 2:
            # 计划已保存：按界面呈现的版本读回步骤，避免与可执行计划错版。
            await self._shell.load_plan_preview(reference[0], reference[1])
        if self._service is not None and self._shell.state.available:
            await self._refresh()
        await self.refresh_budget_hint(debounce=False)

    async def start_confirmed_plan(self) -> None:
        """开始已审计划：按界面呈现的计划版发起新执行意图（新意图排队）。"""

        intake = self._intake
        if intake is None or not self._state.composer_available:
            self._set_state(composer_error_key=self._state.unavailable_reason_key or UNAVAILABLE_NOT_WIRED)
            return
        reference = self._shell.state.plan_reference
        session_id = self._shell.state.session_id
        if reference is None:
            self._set_state(composer_error_key="agent_research_plan_missing")
            return
        if session_id is None:
            self._set_state(composer_error_key="agent_research_no_session")
            return
        if self._state.composer_pending:
            return
        self._track_inflight_cancellable()
        self._set_state(composer_pending=True, composer_error_key=None, last_dispatch_reason=None)
        try:
            from services.agent_service.main_turn import PlanReference

            result = await intake.start_plan(
                PlanReference(execution_id=reference[0], plan_revision=reference[1]),
                session_id=session_id,
                expected_revision=self._shell.state.session_draft_revision,
            )
        except asyncio.CancelledError:
            self._set_state(composer_pending=False)
            raise
        except Exception as e:
            self._set_state(composer_pending=False, composer_error_key=self._error_code(e))
            return
        self._set_state(composer_pending=False, last_dispatch_reason=self._dispatch_reason(result))
        # 已成功投递即消费本次计划引用，避免重复点击排队同一计划版（失败保留可重试）。
        dispatch = getattr(result, "dispatch", None)
        if dispatch is not None and getattr(dispatch, "submitted", False):
            self._set_state(plan_reference=None)
