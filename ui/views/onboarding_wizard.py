"""Onboarding Wizard — 声明式组件 (Phase F.1).

从命令式容器子类重写为 ``@ft.component`` 函数组件范式
(CLAUDE.md §3.2 MVVM, §3.3 声明式 UI).

变更要点:
- 旧命令式容器子类 → ``@ft.component def OnboardingWizard(on_complete)``
- OnboardingViewModel + DatabaseConfigPanelViewModel/TushareConfigPanelViewModel +
  ModelConnectionsViewModel/ModelRoutesViewModel 通过 ``use_viewmodel`` 实例化,
  hook 负责实例化 + dispose on unmount
- 消费已声明式 DatabaseConfigPanel/TushareConfigPanel (函数调用, vm props);
  模型阶段消费共用 ModelConnectionForm / ScenarioRouteEditor
- i18n/theme 通过 ``ft.use_state(*.get_observable_state)`` 自动重渲染
- 7 步状态机用 VM state.current_step 驱动条件渲染
- page 访问: ``ft.context.page`` (try/except 守卫), 不持有 page 引用
- 异步任务: ``page.run_task`` 调度; R2 CancelledError 不被 ``except Exception`` 捕获
- 移除命令式生命周期回调 / 手动刷新 / page 引用持有 / resize 级联 / 命令式 VM 绑定 / locale 重建

Steps (7 total):
0. Welcome - Configuration overview
1. Database Configuration (Required)
2. Token Configuration (Required)
3. Model & Scenario Configuration (Optional) — 连接信息 / 统计方式 / 场景与检查 三子步骤
4. Data Sync (Optional)
5. Schedule Setup (Optional)
6. Complete
"""

import asyncio
import logging
import typing
import uuid
from collections.abc import Awaitable, Callable

import flet as ft

from core.model_management_types import ModelConfigurationConflictError
from services.model_configuration_service import ModelConfigurationService
from ui.components.config_panels.database_config_panel import DatabaseConfigPanel
from ui.components.config_panels.model_connection_form import (
    ModelConnectionForm,
    render_message as _render_message,
)
from ui.components.config_panels.scenario_route_editor import ScenarioRouteEditor
from ui.components.config_panels.tushare_config_panel import TushareConfigPanel
from ui.components.flet_type_helpers import (
    get_control_value,
    safe_controls,
    safe_icon,
    safe_on_change,
    safe_on_click,
    safe_on_hover,
    safe_on_select,
)
from ui.components.safe_wrap_row import SafeWrapRow
from ui.hooks import use_viewmodel
from ui.i18n import I18n, get_observable_state
from ui.testing.anchor import anchored
from ui.testing.e2e_ids import EIDS
from ui.theme import AppColors, AppStyles
from ui.viewmodels import Message
from ui.viewmodels.database_config_panel_view_model import DatabaseConfigPanelViewModel
from ui.viewmodels.model_connections_view_model import ModelConnectionsViewModel
from ui.viewmodels.model_routes_view_model import ModelRoutesViewModel
from ui.viewmodels.onboarding_view_model import STEP_CONFIGS, OnboardingViewModel
from ui.viewmodels.tushare_config_panel_view_model import TushareConfigPanelViewModel
from utils.log_decorators import UILogger
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

DEFAULT_SYNC_YEARS = 3
DEFAULT_SYNC_DAYS = DEFAULT_SYNC_YEARS * 365


# ============================================================================
# Module-level pure helpers
# ============================================================================


def _get_page() -> ft.Page | None:
    """安全获取 ``ft.context.page``, 未在渲染上下文时返回 None。"""
    try:
        return ft.context.page
    except RuntimeError:
        return None


def _show_snack(msg: str, color: str) -> None:
    """通过 ``page.toast.show`` 显示提示 (``page.toast`` 由 application.py 启动时动态挂载).

    CLAUDE.md §3.2 声明式 UI: 禁用 ``page.show_dialog(ft.SnackBar)`` 命令式 API.
    """
    page = _get_page()
    if page is None:
        logger.debug("[OnboardingWizard] page not available for show_snack")
        return
    msg_type = "error" if color == AppColors.ERROR else "info"
    page.toast.show(msg, msg_type)  # type: ignore[attr-defined]  # [reason: page.toast 由 application.py 动态挂载, ft.Page 存根未声明]


async def _default_on_complete() -> None:
    """默认完成回调 (no-op)。"""
    pass


async def _persist_risk_ack(vm: OnboardingViewModel, checked: bool) -> None:
    """持久化欢迎步风险提示确认，失败时提示 (P-ONB-01)。

    消费 VM 命令的 bool 返回值：保存失败（ConfigHandler 返回 False 或 IO 异常）
    时 VM 已回读磁盘回滚 state，此处补充用户可感知的失败反馈，避免「勾选看似
    生效实则未保存」。模块级纯函数（依赖注入 vm）便于单测直调。
    """
    ok = await vm.update_risk_disclaimer_acknowledged(checked)
    if not ok:
        _show_snack(I18n.get("sys_snack_save_err"), AppColors.ERROR)


async def _commit_model_stage(
    connections_vm: ModelConnectionsViewModel,
    routes_vm: ModelRoutesViewModel,
    config_service: ModelConfigurationService,
) -> bool:
    """模型阶段「保存并继续」: 原子提交本阶段全部差异 (§11.6)。

    宿主合并两 VM 的草稿为**完整** ``model_management`` payload（含 schema_version /
    config_revision / usage_policy），单次经 ``config_service.save_draft``
    提交连接草稿与全部场景路由草稿，避免两次非原子写。子步骤「下一步」只导航（不提交）。
    迁移子域（migration_state / migration_transition）不入草稿 payload，由迁移
    专用命令独占、CAS 以磁盘现值回填（F07）。

    Returns:
        True 提交成功（committed）; False 冲突 / 失败 / 结果未知。
    Raises:
        asyncio.CancelledError: 取消时显式 raise (R2)。
    """
    # 仅当用户实际录入连接（草稿有名称）时做静态校验；空草稿表示本阶段无连接变更，
    # 不因「未填名称」阻断只配置场景路由的用户（§11.6「暂不配置 AI」语义邻近）。
    if connections_vm.state.draft.name.strip():
        errors = connections_vm.validate_draft()
        if errors:
            _show_snack(I18n.get("model_connection_validation_failed"), AppColors.ERROR)
            return False

    operation_id = str(uuid.uuid4())
    try:
        # 经 VM 公开入口重建完整 model_management payload（宿主不得触达 VM 私有成员）：
        # ``draft_connection_entry`` 内含凭据解析与单调 ``connection_revision``；
        # ``merged_connections`` 合并已提交连接与草稿 entry；``all_routes_payload``
        # 序列化本阶段全部场景草稿（§11.6 原子提交本阶段全部差异）。
        entry = await connections_vm.draft_connection_entry(operation_id)
        payload = routes_vm.build_payload(routes_vm.state.selected_scenario)
        payload["connections"] = connections_vm.merged_connections(entry)
        payload["scenario_routes"] = routes_vm.all_routes_payload()
        # F13 悬空校验：场景候选引用不在本阶段提交的连接集合（含草稿连接）→
        # 拦截保存（引用悬空会在执行期不可解析，R21 不把不可用伪装为可用）。
        known_ids = [str(c.get("connection_id")) for c in payload["connections"]]
        unresolved = routes_vm.unresolved_candidates(known_ids)
        if unresolved:
            logger.warning("[OnboardingWizard] Model stage has unresolved candidates: %s", unresolved)
            _show_snack(I18n.get("model_routes_unresolved_candidates"), AppColors.ERROR)
            return False
        outcome = await config_service.save_draft(payload, payload["config_revision"], operation_id)
    except asyncio.CancelledError:
        raise  # R2: 必须传播
    except ModelConfigurationConflictError:
        logger.warning("[OnboardingWizard] Model stage save conflict; keeping draft")
        _show_snack(I18n.get("model_connection_save_conflict"), AppColors.ERROR)
        return False
    except Exception as ex:
        logger.error(
            "[OnboardingWizard] Model stage save failed: %s",
            DataSanitizer.sanitize_error(ex),
            exc_info=True,
        )
        _show_snack(I18n.get("model_connection_save_failed"), AppColors.ERROR)
        return False

    if outcome.status != "committed":
        logger.warning("[OnboardingWizard] Model stage save status=%s", outcome.status)
        _show_snack(I18n.get("model_connection_save_failed"), AppColors.ERROR)
        return False

    # 提交成功后刷新两 VM 的已提交基线（防止返回本步时残留未保存徽标 / 陈旧行）。
    await connections_vm.load()
    await routes_vm.load()

    # F13：首次配置自动激活（pending 且零 legacy 用量时 begin → seal → activate）。
    # 「暂不用 AI」（无启用场景）静默返回 False 不告警；其余失败经 message 提示
    # （激活失败不阻断向导前进——路由草稿已保存，用户可回设置页处置）。
    activated = await routes_vm.activate_fresh_setup()
    if not activated and routes_vm.state.message is not None:
        _show_snack(_render_message(routes_vm.state.message), AppColors.WARNING)
    return True


async def _validate_database_embedded() -> bool:
    """Embedded 模式 database step 验证: always-true (P3-12).

    bootstrap.py 在 onboarding 之前已启动 sidecar, 走到 onboarding 说明已 ready。
    embedded 模式不验证表单字段 (R-A4: 通过 VM 切换行为, 不改 STEP_CONFIGS 索引)。
    """
    return True


def _resolve_database_validator(
    database_vm: DatabaseConfigPanelViewModel,
) -> Callable[[], Awaitable[bool]]:
    """按 database_vm.is_embedded_mode 切换 database step validator (P3-12).

    R-A4: 保留 STEP_CONFIGS[1] 索引不变, 通过 VM 切换 validate 行为。
    - embedded 模式 → _validate_database_embedded (always-true, 不验证表单)
    - external 模式 → database_vm.save_config (原行为: test+create+save)
    """
    if database_vm.is_embedded_mode:
        return _validate_database_embedded
    return database_vm.save_config


def _build_connections_message(msg: Message | None) -> ft.Control | None:
    """连接 VM 状态消息（F-08）：存在时渲染为文本，None/空串时不渲染。

    与设置页共用 ``render_message``（解析 ``*_key`` 嵌套参数），保证「一键导入
    LiteLLM 参考价」成功/失败在引导向导中同样有可见反馈。
    """
    text = _render_message(msg)
    if not text:
        return None
    return ft.Text(text, size=AppStyles.FONT_SIZE_BODY_SM, color=AppColors.TEXT_SECONDARY)


def _create_overview_card(
    icon: str | ft.IconData,
    color: str,
    title_key: str,
    desc_key: str,
    required: bool,
    is_hovered: bool,
    on_hover: Callable[[ft.ControlEvent], None],
) -> ft.Container:
    """创建概览卡片 (纯函数, hover 状态由参数注入)。"""
    required_text = I18n.get("wizard_required")
    optional_text = I18n.get("wizard_optional")

    if required:
        badge_bgcolor = ft.Colors.with_opacity(0.9, color)
        badge_text_color = AppColors.TEXT_ON_PRIMARY
        dot_color = AppColors.TEXT_ON_PRIMARY
    else:
        badge_bgcolor = ft.Colors.with_opacity(0.6, AppColors.TEXT_SECONDARY)
        badge_text_color = AppColors.TEXT_ON_PRIMARY
        dot_color = AppColors.TEXT_ON_PRIMARY

    badge = ft.Container(
        content=ft.Row(
            [
                ft.Container(
                    width=5,
                    height=5,
                    border_radius=3,
                    bgcolor=dot_color,
                ),
                ft.Text(
                    required_text if required else optional_text,
                    size=AppStyles.FONT_SIZE_CAPTION,
                    weight=ft.FontWeight.W_600,
                    color=badge_text_color,
                ),
            ],
            spacing=4,
            alignment=ft.MainAxisAlignment.CENTER,
        ),
        bgcolor=badge_bgcolor,
        border_radius=6,
        padding=ft.Padding.symmetric(horizontal=6, vertical=2),
    )

    icon_with_badge = ft.Stack(
        [
            ft.Container(
                content=ft.Icon(safe_icon(icon), size=AppStyles.ICON_SIZE_LG, color=color),
                width=52,
                height=52,
                border_radius=14,
                bgcolor=ft.Colors.with_opacity(0.12, color),
                alignment=ft.Alignment.CENTER,
            ),
            ft.Container(
                content=badge,
                top=-4,
                right=-4,
            ),
        ],
        width=64,
        height=60,
        clip_behavior=ft.ClipBehavior.NONE,
    )

    if is_hovered:
        border = ft.Border.all(1.5, ft.Colors.with_opacity(0.5, color))
        shadow = ft.BoxShadow(
            spread_radius=1,
            blur_radius=12,
            color=ft.Colors.with_opacity(0.2, color),
            offset=ft.Offset(0, 3),
        )
    else:
        border = ft.Border.all(1, ft.Colors.with_opacity(0.15, AppColors.PRIMARY))
        shadow = ft.BoxShadow(
            spread_radius=0,
            blur_radius=8,
            color=ft.Colors.with_opacity(0.1, AppColors.SHADOW),
            offset=ft.Offset(0, 2),
        )

    card_content = ft.Container(
        padding=AppStyles.SPACING_LG,
        border_radius=16,
        bgcolor=ft.Colors.with_opacity(0.7, AppColors.SURFACE),
        border=border,
        shadow=shadow,
        content=ft.Column(
            [
                icon_with_badge,
                ft.Container(height=10),
                ft.Text(
                    I18n.get(title_key),
                    size=AppStyles.FONT_SIZE_TITLE,
                    weight=ft.FontWeight.W_700,
                    color=AppColors.TEXT_PRIMARY,
                    text_align=ft.TextAlign.CENTER,
                ),
                ft.Container(height=4),
                ft.Text(
                    I18n.get(desc_key),
                    size=AppStyles.FONT_SIZE_BODY,
                    color=ft.Colors.with_opacity(0.85, AppColors.TEXT_SECONDARY),
                    text_align=ft.TextAlign.CENTER,
                ),
            ],
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=0,
        ),
        on_hover=safe_on_hover(on_hover),
        animate=ft.Animation(300, ft.AnimationCurve.EASE_IN_OUT),
    )

    return ft.Container(
        col={"sm": 6, "md": 4, "lg": 4},
        content=card_content,
    )


# ============================================================================
# D15: Onboarding 各 step 渲染函数 — 从 OnboardingWizard 巨型 if/elif 分支提取,
# 纯函数接收 props, 无闭包/状态, 降低条件分支深度 (报告 04 D15).
# ============================================================================


def _build_risk_ack_card(
    risk_acknowledged: bool,
    on_ack_change: Callable[[ft.ControlEvent], None] | None,
    on_label_click: Callable[[ft.ControlEvent], None] | None,
) -> ft.Container:
    """欢迎步投资风险提示 + 确认勾选卡片（UX-09 / MAJOR-01）。

    未勾选时向导「下一步」禁用（由 OnboardingWizard 导航区按 state.risk_acknowledged 计算）；
    勾选结果经 OnboardingViewModel 持久化到 ConfigHandler。

    长 label 在窄容器内无法换行会被截断，故沿用 llm_config_panel 既有模式：无视觉 label 的
    Checkbox（经 semantics_label 提供读屏名称，F08）+ 可点击的独立 Text（点击文字等价于切换勾选）。
    """
    checkbox = ft.Checkbox(
        value=risk_acknowledged,
        # F08: semantics_label 提供读屏名称且不改变布局（同 llm_config_panel 模式）。
        semantics_label=I18n.get("wizard_risk_ack_label"),
        on_change=safe_on_change(on_ack_change),
        active_color=AppColors.PRIMARY,
    )
    label_clickable = ft.GestureDetector(
        content=ft.Text(
            I18n.get("wizard_risk_ack_label"),
            size=AppStyles.FONT_SIZE_BODY_SM,
            color=AppColors.TEXT_PRIMARY,
        ),
        on_tap=safe_on_click(on_label_click),
        expand=True,
    )
    return ft.Container(
        content=ft.Column(
            [
                ft.Row(
                    [
                        ft.Icon(
                            ft.Icons.WARNING_AMBER_ROUNDED, color=AppColors.WARNING, size=AppStyles.FONT_SIZE_TITLE
                        ),
                        ft.Text(
                            I18n.get("wizard_risk_title"),
                            size=AppStyles.FONT_SIZE_TITLE,
                            weight=ft.FontWeight.W_600,
                            color=AppColors.TEXT_PRIMARY,
                        ),
                    ],
                    spacing=AppStyles.SPACING_SM,
                ),
                ft.Text(
                    I18n.get("wizard_risk_body"),
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    color=AppColors.TEXT_SECONDARY,
                    no_wrap=False,
                ),
                ft.Row(
                    [
                        anchored(EIDS.WIZARD.RISK_ACK, checkbox),
                        label_clickable,
                    ],
                    vertical_alignment=ft.CrossAxisAlignment.START,
                ),
            ],
            spacing=AppStyles.SPACING_SM,
        ),
        padding=AppStyles.SPACING_MD,
        border_radius=8,
        bgcolor=AppColors.SURFACE_VARIANT,
        border=ft.Border.all(1, AppColors.BORDER),
    )


def _build_welcome_step(
    on_language_select: Callable[[ft.ControlEvent], None],
    hovered_card: int,
    on_card_hover: Callable[[int], Callable[[ft.ControlEvent], None]],
    *,
    risk_acknowledged: bool = False,
    on_ack_change: Callable[[ft.ControlEvent], None] | None = None,
    on_label_click: Callable[[ft.ControlEvent], None] | None = None,
) -> ft.Control:
    """Step 0: Welcome 概览 (D15: 从 OnboardingWizard step==0 分支提取).

    D17: 下拉 value 直接读 get_observable_state().locale — 组件已订阅 observable,
    无需 View 第二份 locale 状态.
    """
    lang_label = I18n.get_language_label()
    lang_options = [ft.dropdown.Option(code, name) for code, name in I18n.get_language_options()]
    language_dropdown = ft.Dropdown(
        label=lang_label,
        tooltip=lang_label,
        value=get_observable_state().locale,
        width=AppStyles.calc_dropdown_width(lang_options, label=lang_label),
        text_size=AppStyles.FONT_SIZE_LG,
        border_radius=8,
        content_padding=AppStyles.SPACING_SM,
        options=lang_options,
        on_select=safe_on_select(on_language_select),
    )

    overview_cards_data = [
        (ft.Icons.STORAGE, AppColors.PRIMARY, "wizard_overview_db_title", "wizard_overview_db_desc", True, 0),
        (ft.Icons.KEY, AppColors.PRIMARY, "wizard_overview_token_title", "wizard_overview_token_desc", True, 1),
        # S5 §11.6: 原「云端 AI」「本地模型」两卡合并为「模型与场景配置」一卡（可选）。
        (
            ft.Icons.HUB,
            AppColors.ACCENT,
            "wizard_overview_model_title",
            "wizard_overview_model_desc",
            False,
            2,
        ),
        (
            ft.Icons.CLOUD_SYNC,
            AppColors.PRIMARY,
            "wizard_overview_sync_title",
            "wizard_overview_sync_desc",
            False,
            3,
        ),
        (
            ft.Icons.SCHEDULE,
            AppColors.ACCENT,
            "wizard_overview_schedule_title",
            "wizard_overview_schedule_desc",
            False,
            4,
        ),
    ]

    return ft.Column(
        safe_controls(
            [
                ft.Container(height=10),
                ft.Container(
                    content=language_dropdown,
                    alignment=ft.Alignment.CENTER,
                ),
                ft.Container(height=12),
                ft.ResponsiveRow(
                    safe_controls(
                        [
                            _create_overview_card(
                                icon=icon,
                                color=color,
                                title_key=title_key,
                                desc_key=desc_key,
                                required=required,
                                is_hovered=(hovered_card == idx),
                                on_hover=on_card_hover(idx),
                            )
                            for icon, color, title_key, desc_key, required, idx in overview_cards_data
                        ]
                    ),
                    spacing=20,
                    run_spacing=20,
                ),
                # UX-09 / MAJOR-01: 置于概览卡片之后, 避免把首屏概览内容挤出视口
                # (E2E 断言 wizard_overview_db_title 可见)。
                ft.Container(height=12),
                _build_risk_ack_card(risk_acknowledged, on_ack_change, on_label_click),
            ]
        ),
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _build_database_step(database_vm: DatabaseConfigPanelViewModel) -> ft.Control:
    """Step 1: Database 配置 (D15: 从 OnboardingWizard step==1 分支提取)."""
    return ft.Column(
        [
            ft.Icon(ft.Icons.STORAGE, size=AppStyles.ICON_SIZE_XXL, color=AppColors.PRIMARY),
            ft.Text(
                I18n.get("wizard_db_title"),
                size=AppStyles.FONT_SIZE_XL,
                weight=ft.FontWeight.W_500,
                color=AppColors.TEXT_PRIMARY,
            ),
            ft.Container(height=10),
            ft.Text(
                I18n.get("wizard_db_desc"),
                size=AppStyles.FONT_SIZE_LG,
                color=AppColors.TEXT_SECONDARY,
                text_align=ft.TextAlign.CENTER,
            ),
            ft.Container(height=20),
            DatabaseConfigPanel(
                vm=database_vm,
                compact=True,
                show_save_button=False,
                show_header=False,
                # UX-09 (P2-04): wizard 关闭 Enter 提交 — 避免首次配置触发网络验证卡流程
                enable_enter_submit=False,
            ),
        ],
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _build_token_step(tushare_vm: TushareConfigPanelViewModel) -> ft.Control:
    """Step 2: Token 配置 (D15: 从 OnboardingWizard step==2 分支提取)."""
    return ft.Column(
        [
            ft.Icon(ft.Icons.KEY, size=AppStyles.ICON_SIZE_XXL, color=AppColors.PRIMARY),
            ft.Text(
                I18n.get("wizard_step1_title"),
                size=AppStyles.FONT_SIZE_XL,
                weight=ft.FontWeight.W_500,
                color=AppColors.TEXT_PRIMARY,
            ),
            ft.Container(height=10),
            ft.Text(
                I18n.get("wizard_step1_desc"),
                size=AppStyles.FONT_SIZE_LG,
                color=AppColors.TEXT_SECONDARY,
                text_align=ft.TextAlign.CENTER,
            ),
            ft.Container(height=20),
            TushareConfigPanel(
                vm=tushare_vm,
                compact=True,
                show_save_button=False,
                show_register_link=True,
                enable_enter_submit=False,  # UX-09: wizard 关闭 Enter 提交
            ),
        ],
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
    )


_MODEL_SUBSTEP_KEYS: tuple[str, ...] = (
    "wizard_step_model_substep_1",
    "wizard_step_model_substep_2",
    "wizard_step_model_substep_3",
)


def _build_model_scenario_step(
    connections_vm: ModelConnectionsViewModel,
    routes_vm: ModelRoutesViewModel,
    substep: int,
) -> ft.Control:
    """Step 3: 模型与场景配置 (S5 §11.6 合并原「云端 AI」「本地模型」两步).

    三子步骤（子步骤号由宿主 View 本地 ``ft.use_state`` 承载）:
    ① 连接信息 ② 统计方式 → 共用 ``ModelConnectionForm``;
    ③ 场景与检查 → 共用 ``ScenarioRouteEditor``.
    向导隐藏组件内部保存按钮与字段 Enter 提交（``show_internal_save=False`` /
    ``enable_enter_submit=False``），由宿主显式「保存并继续」经 ``config_service.save_draft``
    原子提交本阶段全部差异；子步骤「下一步」只校验/导航。
    """
    substep_indicators = ft.Row(
        [
            anchored(
                EIDS.MODEL.substep(index),
                ft.Text(
                    f"{index}. {I18n.get(_MODEL_SUBSTEP_KEYS[index - 1])}",
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    weight=ft.FontWeight.W_600 if index == substep else ft.FontWeight.W_400,
                    color=AppColors.PRIMARY if index == substep else AppColors.TEXT_HINT,
                ),
            )
            for index in (1, 2, 3)
        ],
        alignment=ft.MainAxisAlignment.CENTER,
        spacing=AppStyles.SPACING_LG,
    )
    if substep >= 3:
        body = ScenarioRouteEditor(vm=routes_vm, egress_vm=connections_vm, compact=True)
    else:
        body = ModelConnectionForm(
            vm=connections_vm,
            editor_step=substep,
            compact=True,
            enable_enter_submit=False,  # UX-09: wizard 关闭 Enter 提交
            show_internal_save=False,  # §11.6: 向导隐藏组件内部保存按钮
        )
    body_content: ft.Control = body
    if substep < 3:
        # F-08：向导复用的 ModelConnectionForm 不渲染 state.message，此处补上
        # 「一键导入参考价」等操作的成功/失败反馈（设置页由其页头渲染，不重复）。
        message_control = _build_connections_message(connections_vm.state.message)
        if message_control is not None:
            body_content = ft.Column(
                [body, message_control],
                spacing=AppStyles.SPACING_SM,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            )
    return ft.Column(
        [
            ft.Icon(ft.Icons.HUB, size=AppStyles.ICON_SIZE_XXL, color=AppColors.PRIMARY),
            ft.Text(
                I18n.get("wizard_step_model_scenario"),
                size=AppStyles.FONT_SIZE_XL,
                weight=ft.FontWeight.W_500,
                color=AppColors.TEXT_PRIMARY,
            ),
            ft.Container(height=10),
            ft.Text(
                I18n.get("wizard_step_model_scenario_desc"),
                size=AppStyles.FONT_SIZE_LG,
                color=AppColors.TEXT_SECONDARY,
                text_align=ft.TextAlign.CENTER,
            ),
            ft.Container(height=10),
            substep_indicators,
            ft.Container(height=10),
            ft.Container(
                content=body_content,
                padding=AppStyles.SPACING_SM,
                border_radius=8,
                bgcolor=AppColors.SURFACE,
            ),
        ],
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _build_data_sync_step(
    init_history_years: int,
    sync_in_progress: bool,
    sync_progress: float | None,
    sync_progress_message: Message | None,
    on_quick_sync_click: Callable[[ft.ControlEvent], None],
    on_full_sync_click: Callable[[ft.ControlEvent], None],
    on_sync_later: Callable[[ft.ControlEvent], None],
    on_cancel_sync_click: Callable[[ft.ControlEvent], None],
) -> ft.Control:
    """Step 5: Data Sync (D15: 从 OnboardingWizard step==5 分支提取)."""
    years = init_history_years
    is_syncing = sync_in_progress
    return ft.Column(
        safe_controls(
            [
                ft.Icon(ft.Icons.CLOUD_DOWNLOAD, size=AppStyles.ICON_SIZE_XXL, color=AppColors.PRIMARY),
                ft.Text(
                    I18n.get("wizard_step3_title"),
                    size=AppStyles.FONT_SIZE_XL,
                    weight=ft.FontWeight.W_500,
                    color=AppColors.TEXT_PRIMARY,
                ),
                ft.Container(height=10),
                ft.Text(
                    I18n.get("wizard_step3_desc").format(years=years, hours=int(years * 1.5)),
                    size=AppStyles.FONT_SIZE_LG,
                    color=AppColors.TEXT_SECONDARY,
                    text_align=ft.TextAlign.CENTER,
                ),
                ft.Container(height=10),
                ft.Container(
                    content=ft.Column(
                        safe_controls(
                            [
                                ft.Icon(ft.Icons.WARNING, color=AppColors.WARNING, size=AppStyles.FONT_SIZE_HEADLINE),
                                ft.Text(
                                    I18n.get("wizard_sync_warning"),
                                    size=AppStyles.FONT_SIZE_BODY_SM,
                                    color=AppColors.WARNING,
                                    text_align=ft.TextAlign.CENTER,
                                ),
                            ]
                        ),
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    padding=AppStyles.SPACING_SM,
                    border_radius=8,
                    bgcolor=ft.Colors.with_opacity(0.1, AppColors.WARNING),
                ),
                ft.Container(height=20),
                SafeWrapRow(
                    safe_controls(
                        [
                            ft.Button(
                                content=I18n.get("wizard_sync_quick"),
                                icon=ft.Icons.FLASH_ON,
                                style=AppStyles.accent_button(),
                                on_click=safe_on_click(on_quick_sync_click),
                                disabled=is_syncing,
                            ),
                            ft.Button(
                                content=I18n.get("wizard_sync_full").format(years=DEFAULT_SYNC_YEARS),
                                icon=ft.Icons.CLOUD_SYNC,
                                style=AppStyles.primary_button(),
                                on_click=safe_on_click(on_full_sync_click),
                                disabled=is_syncing,
                            ),
                            ft.TextButton(
                                content=I18n.get("wizard_btn_sync_later"),
                                icon=ft.Icons.SCHEDULE,
                                on_click=safe_on_click(on_sync_later),
                                disabled=is_syncing,
                            ),
                            ft.Button(
                                content=I18n.get("wizard_btn_cancel"),
                                icon=ft.Icons.CANCEL,
                                color=AppColors.ERROR,
                                on_click=safe_on_click(on_cancel_sync_click),
                                visible=is_syncing,
                            ),
                        ]
                    ),
                    alignment=ft.MainAxisAlignment.CENTER,
                ),
                ft.Container(height=20),
                ft.ProgressBar(
                    width=AppStyles.CONTROL_WIDTH_LG,
                    value=sync_progress,
                    color=AppColors.ACCENT,
                    bgcolor=AppColors.BORDER,
                ),
                ft.Text(
                    _render_message(sync_progress_message) or I18n.get("wizard_status_ready"),
                    size=AppStyles.FONT_SIZE_BODY_SM,
                    color=AppColors.TEXT_SECONDARY,
                    text_align=ft.TextAlign.CENTER,
                ),
            ]
        ),
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _build_schedule_step(
    schedule_enabled: bool,
    on_schedule_enabled_change: Callable[[bool], None],
    schedule_time: str,
    on_schedule_time_change: Callable[[str], None],
    on_enter_next: Callable[[ft.ControlEvent], None] | None = None,
) -> ft.Control:
    """Step 6: Schedule (D15: 从 OnboardingWizard step==6 分支提取)."""
    return ft.Column(
        [
            ft.Icon(ft.Icons.SCHEDULE, size=AppStyles.ICON_SIZE_XXL, color=AppColors.PRIMARY),
            ft.Text(
                I18n.get("wizard_step4_title"),
                size=AppStyles.FONT_SIZE_XL,
                weight=ft.FontWeight.W_500,
                color=AppColors.TEXT_PRIMARY,
            ),
            ft.Container(height=10),
            ft.Text(
                I18n.get("wizard_step4_desc"),
                size=AppStyles.FONT_SIZE_LG,
                color=AppColors.TEXT_SECONDARY,
                text_align=ft.TextAlign.CENTER,
            ),
            ft.Container(height=20),
            ft.Row(
                [
                    ft.Checkbox(
                        label=I18n.get("wizard_schedule_label"),
                        value=bool(schedule_enabled),
                        active_color=AppColors.PRIMARY,
                        on_change=lambda e: on_schedule_enabled_change(bool(e.control.value)),
                    )
                ],
                alignment=ft.MainAxisAlignment.CENTER,
            ),
            ft.Container(height=15),
            ft.Row(
                [
                    ft.TextField(
                        label=I18n.get("wizard_schedule_time_label"),
                        value=schedule_time,
                        hint_text="HH:MM",
                        width=150,
                        text_align=ft.TextAlign.CENTER,
                        border=ft.OutlineInputBorder(side=ft.BorderSide(color=AppColors.PRIMARY)),
                        label_style=ft.TextStyle(color=AppColors.PRIMARY),
                        on_change=lambda e: on_schedule_time_change(e.control.value),
                        # UX-09 (P2-04): 单行时间输入 Enter 提交 = 下一步主动作
                        on_submit=safe_on_change(on_enter_next) if on_enter_next else None,
                    )
                ],
                alignment=ft.MainAxisAlignment.CENTER,
            ),
            ft.Text(
                I18n.get("wizard_schedule_note"),
                size=AppStyles.FONT_SIZE_BODY_SM,
                color=AppColors.TEXT_HINT,
                text_align=ft.TextAlign.CENTER,
            ),
        ],
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _build_complete_step() -> ft.Control:
    """Step 7: Complete (D15: 从 OnboardingWizard else 分支提取)."""
    return ft.Column(
        [
            ft.Icon(ft.Icons.CELEBRATION, size=AppStyles.ICON_SIZE_HERO, color=AppColors.SUCCESS),
            ft.Text(
                I18n.get("wizard_step5_title"),
                size=AppStyles.FONT_SIZE_DISPLAY,
                weight=ft.FontWeight.BOLD,
                color=AppColors.TEXT_PRIMARY,
            ),
            ft.Container(height=10),
            ft.Text(
                I18n.get("wizard_step5_desc"),
                size=AppStyles.FONT_SIZE_TITLE,
                color=AppColors.TEXT_SECONDARY,
                text_align=ft.TextAlign.CENTER,
            ),
        ],
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
    )


# ============================================================================
# OnboardingWizard
# ============================================================================


@ft.component
def OnboardingWizard(
    on_complete: Callable[[], Awaitable[None]] | None = None,
) -> ft.Container:
    """逐步引导配置向导 (声明式).

    CLAUDE.md §3.2 MVVM + §3.3 声明式 UI:
    - OnboardingViewModel + 4 个 config VM (DatabaseConfigPanelViewModel/TushareConfigPanelViewModel/
      ModelConnectionsViewModel/ModelRoutesViewModel) 通过 ``use_viewmodel(factory=)`` 内部模式实例化
    - 消费已声明式 DatabaseConfigPanel/TushareConfigPanel;
      模型阶段消费共用 ModelConnectionForm / ScenarioRouteEditor (三子步骤)
    - i18n/theme 通过 ``ft.use_state(*.get_observable_state)`` 自动重渲染
    - 7 步状态机用 VM state.current_step 驱动条件渲染
    - page 访问: ``ft.context.page`` (try/except 守卫), 不持有 page 引用
    - 异步任务: ``page.run_task`` 调度, R2 CancelledError 不被 ``except Exception`` 捕获

    Args:
        on_complete: 完成回调 (异步, 完成步骤触发)
    """
    # --- Subscribe to i18n + theme changes (auto-rerender) ---
    ft.use_state(get_observable_state)
    ft.use_state(AppColors.get_observable_state)

    # --- OnboardingViewModel (内部模式: hook 实例化 + dispose on unmount) ---
    state, onboarding_vm = use_viewmodel(factory=lambda: OnboardingViewModel())

    # --- 4 config VM (内部模式, hook 负责 dispose) ---
    # on_change 回调捕获 onboarding_vm (已通过 use_viewmodel 持久化, 稳定引用)
    _db_state, database_vm = use_viewmodel(
        factory=lambda: DatabaseConfigPanelViewModel(
            load_password=True,
            on_change=lambda: onboarding_vm.invalidate_step("database"),
        )
    )
    # UIV-ONB-01: Token 输入变更经 on_change 失效验证缓存，防止返回 Token 步
    # 修改输入后仍短路跳过重验（与 database 步 on_change 同型）。
    _tushare_state, tushare_vm = use_viewmodel(
        factory=lambda: TushareConfigPanelViewModel(
            show_internal_loading=False,
            on_change=lambda: onboarding_vm.invalidate_step("token"),
        )
    )
    # S5 §11.6: 模型阶段单一「模型与场景配置」步，宿主经共享的 ModelConfigurationService
    # 注入两个独立 VM（连接草稿 / 场景路由草稿）；「保存并继续」原子提交本阶段全部差异。
    # 共享 service 用 ft.use_state(callable) 惰性初始化一次（契约测试禁止 ref 缓存）。
    config_service = ft.use_state(lambda: ModelConfigurationService())[0]
    _conn_state, connections_vm = use_viewmodel(factory=lambda: ModelConnectionsViewModel(config_service))
    _routes_state, routes_vm = use_viewmodel(factory=lambda: ModelRoutesViewModel(config_service))

    # --- Pure UI state ---
    schedule_enabled, set_schedule_enabled = ft.use_state(True)
    schedule_time, set_schedule_time = ft.use_state(state.schedule_time)
    # S5 §11.6: 模型阶段的 3 子步骤号由宿主 View 本地 state 承载 (1 连接信息 / 2 统计方式 / 3 场景与检查)
    model_substep, set_model_substep = ft.use_state(1)
    # D17: locale 直接读 observable (已订阅 get_observable_state 自动重渲染),
    # 不再持有局部副本 (语言切换/校验失败均以 I18n 状态源为准, 消除 stale)
    hovered_card, set_hovered_card = ft.use_state(-1)

    # --- Bind panel methods to onboarding VM (每次渲染用最新闭包绑定, idempotent) ---
    onboarding_vm.bind(
        fn_validate_database=_resolve_database_validator(database_vm),
        fn_validate_token=tushare_vm.verify_token,
        # S5 §11.6: 模型阶段单一 validator — 宿主「保存并继续」经 _commit_model_stage 原子提交
        fn_validate_model_scenario=lambda: _commit_model_stage(connections_vm, routes_vm, config_service),
        fn_push_schedule_state=lambda: onboarding_vm.set_schedule_state(
            enabled=schedule_enabled,
            time_str=schedule_time,
        ),
        on_complete=on_complete or _default_on_complete,
    )

    # --- D09-08: 数据库/Tushare 配置挂载时异步加载 (R16: Keyring 读取不得同步阻塞主循环) ---
    def _load_config_vms() -> None:
        page = _get_page()
        if page is None:
            return
        page.run_task(database_vm.load_config)
        page.run_task(tushare_vm.load_config)

    ft.use_effect(_load_config_vms, dependencies=[])

    # --- S5 §11.6: 模型阶段两个独立 VM 挂载时加载已提交快照 (连接 / 场景路由草稿重建) ---
    def _load_model_vms_setup() -> None:
        page = _get_page()
        if page is None:
            return

        async def _do_load() -> None:
            await connections_vm.load()
            await routes_vm.load()

        page.run_task(_do_load)

    ft.use_effect(_load_model_vms_setup, dependencies=[])

    # --- F13: 向导阶段内草稿连接注入 ---
    # 模型阶段子步骤 3（场景与检查）时把连接草稿并入候选选择器（attach），
    # 离开该子步骤 / 草稿清空即清除注入（None），候选选择器恒可引用本阶段录入的连接。
    def _attach_wizard_draft_option() -> None:
        on_route_substep = STEP_CONFIGS[state.current_step].id == "model_scenario" and model_substep >= 3
        routes_vm.attach_in_wizard_option(connections_vm.wizard_draft_option() if on_route_substep else None)

    ft.use_effect(_attach_wizard_draft_option, dependencies=[state.current_step, model_substep, _conn_state])

    # --- Sync normalized schedule time from VM to UI input ---
    def _sync_normalized_time() -> None:
        if state.normalized_schedule_time and state.normalized_schedule_time != schedule_time:
            set_schedule_time(state.normalized_schedule_time)

    ft.use_effect(_sync_normalized_time, dependencies=[state.normalized_schedule_time])

    # --- Cleanup: cancel sync on unmount ---
    def _cleanup_setup() -> None:
        pass

    def _cleanup() -> None:
        page = _get_page()
        if page is None:
            return

        async def _do_cleanup() -> None:
            try:
                if onboarding_vm.sync_in_progress:
                    await onboarding_vm.cancel_sync()
            except Exception as exc:
                logger.debug(
                    "[OnboardingWizard] Cleanup cancel sync failed: %s",
                    DataSanitizer.sanitize_error(exc),
                    exc_info=True,
                )

        page.run_task(_do_cleanup)

    ft.use_effect(_cleanup_setup, dependencies=[], cleanup=_cleanup)

    # --- Async handlers ---
    async def _do_language_change(new_locale: str) -> None:
        """持久化 locale 并触发 I18n observable 重渲染。"""
        try:
            success = await onboarding_vm.save_language(new_locale)
            if not success:
                # D17: 失败时重设当前 locale —— set_locale 无条件通知 listeners 触发重渲染,
                # 下拉 value 从 observable 刷新回持久化前的旧值 (原 set_language_value 回滚语义)
                logger.warning("[OnboardingWizard] Failed to persist locale: %s", new_locale)
                I18n.set_locale(I18n.current_locale())
                return
            # I18n.set_locale 触发 observable → ft.use_state 自动重渲染
            I18n.set_locale(new_locale)
            page = _get_page()
            if page is not None and getattr(page, "locale_configuration", None):
                try:
                    normalized = I18n.current_locale()
                    parts = normalized.split("_")
                    lang = parts[0]
                    country = parts[1] if len(parts) > 1 else None
                    locale_config = typing.cast(ft.LocaleConfiguration, page.locale_configuration)
                    locale_config.current_locale = ft.Locale(lang, country)
                except Exception as ex:
                    logger.debug(
                        "[OnboardingWizard] Failed to update page locale configuration: %s",
                        DataSanitizer.sanitize_error(ex),
                        exc_info=True,
                    )
        except Exception as ex:
            logger.error("[OnboardingWizard] Language change failed: %s", DataSanitizer.sanitize_error(ex))
            _show_snack(I18n.get("sys_snack_save_err"), AppColors.ERROR)

    async def _next_step() -> None:
        UILogger.log_action("OnboardingWizard", "Click", f"next_step={state.current_step}")
        step_id = STEP_CONFIGS[state.current_step].id
        # S5 §11.6: 模型阶段子步骤「下一步」只校验/导航（返回保留草稿，不提交）；
        # 末子步骤(3)「保存并继续」才经 fn_validate_model_scenario 原子提交本阶段全部差异。
        if step_id == "model_scenario" and model_substep < 3:
            set_model_substep(model_substep + 1)
            return
        advanced = await onboarding_vm.next_step()
        # UIR-F02-001: 计划配置落盘失败时 VM 返回 False 并停留 schedule 步，须给用户可见反馈。
        if not advanced and step_id == "schedule":
            _show_snack(I18n.get("wizard_schedule_save_failed"), AppColors.ERROR)

    async def _prev_step() -> None:
        UILogger.log_action("OnboardingWizard", "Click", f"prev_step={state.current_step}")
        # S5 §11.6: 模型阶段「返回」先回退子步骤（保留草稿），首子步骤才回退上一步。
        if STEP_CONFIGS[state.current_step].id == "model_scenario" and model_substep > 1:
            set_model_substep(model_substep - 1)
            return
        await onboarding_vm.prev_step()

    async def _skip_step() -> None:
        UILogger.log_action("OnboardingWizard", "Click", f"skip_step={state.current_step}")
        # S5 §11.6: 「暂不配置 AI」丢弃本阶段未提交草稿，保留已提交连接与路由（不提交）。
        if STEP_CONFIGS[state.current_step].id == "model_scenario":
            connections_vm.start_add()
            await routes_vm.load()
            set_model_substep(1)
        await onboarding_vm.skip_step()

    async def _on_quick_sync() -> None:
        UILogger.log_action("OnboardingWizard", "Click", "btn_quick_sync")
        await onboarding_vm.start_sync(quick=True)

    async def _on_full_sync() -> None:
        UILogger.log_action("OnboardingWizard", "Click", "btn_full_sync")
        await onboarding_vm.start_sync(quick=False)

    async def _on_cancel_sync() -> None:
        UILogger.log_action("OnboardingWizard", "Click", "btn_cancel_sync")
        await onboarding_vm.cancel_sync()

    # --- Event handlers (sync wrappers → page.run_task) ---
    def _on_next(e: ft.ControlEvent) -> None:
        page = _get_page()
        if page is not None:
            page.run_task(_next_step)

    def _on_prev(e: ft.ControlEvent) -> None:
        page = _get_page()
        if page is not None:
            page.run_task(_prev_step)

    def _on_skip(e: ft.ControlEvent) -> None:
        page = _get_page()
        if page is not None:
            page.run_task(_skip_step)

    def _on_quick_sync_click(e: ft.ControlEvent) -> None:
        page = _get_page()
        if page is not None:
            page.run_task(_on_quick_sync)

    def _on_full_sync_click(e: ft.ControlEvent) -> None:
        page = _get_page()
        if page is not None:
            page.run_task(_on_full_sync)

    def _on_cancel_sync_click(e: ft.ControlEvent) -> None:
        page = _get_page()
        if page is not None:
            page.run_task(_on_cancel_sync)

    def _on_sync_later(e: ft.ControlEvent) -> None:
        page = _get_page()
        if page is not None:
            page.run_task(onboarding_vm.skip_sync)

    def _on_language_select(e: ft.ControlEvent) -> None:
        new_locale = get_control_value(e.control, ft.Dropdown)
        # D17: 不 set 局部值 — I18n.set_locale (async handler) 触发 observable 重渲染,
        # 下拉 value 读 observable locale 自动同步; 无需第二份状态.
        page = _get_page()
        if page is not None:
            page.run_task(_do_language_change, new_locale)

    # UIR-F02-003: 计划草稿变更即失效验证缓存（与 database 步同范式），确保完成页
    # 返回后修改开关/时间不会被「已验证」短路跳过落盘；未改值时缓存保持有效（幂等）。
    def _on_schedule_enabled_change(value: bool) -> None:
        set_schedule_enabled(value)
        onboarding_vm.invalidate_step("schedule")

    def _on_schedule_time_change(value: str) -> None:
        set_schedule_time(value)
        onboarding_vm.invalidate_step("schedule")

    def _on_card_hover(idx: int) -> Callable[[ft.ControlEvent], None]:
        def _hover(e: ft.ControlEvent) -> None:
            set_hovered_card(idx if e.data == "true" else -1)

        return _hover

    # UX-09 / MAJOR-01: 欢迎步风险提示确认（勾选结果经 VM 持久化到 ConfigHandler）。
    # P-ONB-01: 经 _persist_risk_ack 消费返回值，失败时 snack 反馈。
    def _on_risk_ack_change(e: ft.ControlEvent) -> None:
        checked = bool(get_control_value(e.control, ft.Checkbox)) if e.control else False
        page = _get_page()
        if page is not None:
            page.run_task(_persist_risk_ack, onboarding_vm, checked)

    def _on_risk_label_click(e: ft.ControlEvent) -> None:
        # 点击 label 等价于切换勾选：读 VM 实时状态取反（不用渲染闭包快照，
        # 避免连续点击时读到旧值导致取反失效）。
        page = _get_page()
        if page is not None:
            page.run_task(
                _persist_risk_ack,
                onboarding_vm,
                not onboarding_vm.state.risk_acknowledged,
            )

    # --- Step indicators (1~5 显示) ---
    show_indicators = 1 <= state.current_step <= 5
    step_names = [
        None,
        I18n.get("wizard_step_database"),
        I18n.get("wizard_step_label_token"),
        I18n.get("wizard_step_label_ai"),
        I18n.get("wizard_step_label_sync"),
        I18n.get("wizard_step_label_schedule"),
        None,
    ]
    current_step_name = step_names[state.current_step] or ""
    progress_percent = state.current_step / 5 if show_indicators else 0

    step_indicators = ft.Row(
        [
            ft.Column(
                [
                    ft.Text(
                        f"{current_step_name}  ({state.current_step}/5)",
                        size=AppStyles.FONT_SIZE_LG,
                        weight=ft.FontWeight.W_600,
                        color=AppColors.TEXT_PRIMARY,
                    ),
                    ft.Container(
                        content=ft.Stack(
                            [
                                ft.Container(
                                    width=200,
                                    height=4,
                                    bgcolor=AppColors.BORDER,
                                    border_radius=2,
                                ),
                                ft.Container(
                                    width=200 * progress_percent,
                                    height=4,
                                    bgcolor=AppColors.PRIMARY,
                                    border_radius=2,
                                ),
                            ],
                        ),
                        padding=ft.Padding.only(top=8),
                    ),
                ],
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=0,
            )
        ]
        if show_indicators
        else [],
        alignment=ft.MainAxisAlignment.CENTER,
        vertical_alignment=ft.CrossAxisAlignment.START,
        visible=show_indicators,
    )

    # --- Header (step 0, 6 显示) ---
    show_header = state.current_step in (0, 6)
    header_container = ft.Column(
        [
            ft.Text(
                I18n.get("wizard_welcome_title"),
                size=AppStyles.FONT_SIZE_DISPLAY,
                weight=ft.FontWeight.BOLD,
                color=AppColors.PRIMARY,
                text_align=ft.TextAlign.CENTER,
            ),
            ft.Text(
                I18n.get("wizard_welcome_desc_with_time"),
                size=AppStyles.FONT_SIZE_TITLE,
                color=AppColors.TEXT_SECONDARY,
                text_align=ft.TextAlign.CENTER,
            ),
        ],
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
        visible=show_header,
    )

    # --- Step content (条件渲染; D15: 各 step 拆为模块级纯函数, 扁平化分派) ---
    step = state.current_step

    if step == 0:
        step_content = _build_welcome_step(
            _on_language_select,
            hovered_card,
            _on_card_hover,
            risk_acknowledged=state.risk_acknowledged,
            on_ack_change=_on_risk_ack_change,
            on_label_click=_on_risk_label_click,
        )
    elif step == 1:
        step_content = _build_database_step(database_vm)
    elif step == 2:
        step_content = _build_token_step(tushare_vm)
    elif step == 3:
        step_content = _build_model_scenario_step(connections_vm, routes_vm, model_substep)
    elif step == 4:
        step_content = _build_data_sync_step(
            state.init_history_years,
            state.sync_in_progress,
            state.sync_progress,
            state.sync_progress_message,
            _on_quick_sync_click,
            _on_full_sync_click,
            _on_sync_later,
            _on_cancel_sync_click,
        )
    elif step == 5:
        step_content = _build_schedule_step(
            schedule_enabled,
            _on_schedule_enabled_change,
            schedule_time,
            _on_schedule_time_change,
            _on_next,  # UX-09: schedule 时间输入 Enter 提交 = 下一步
        )
    else:
        step_content = _build_complete_step()

    # --- Navigation buttons ---
    config = STEP_CONFIGS[state.current_step]
    nav_buttons: list[ft.Control] = []

    if config.show_prev:
        is_sync_step = config.id == "data_sync"
        nav_buttons.append(
            anchored(
                EIDS.WIZARD.PREV_BUTTON,
                ft.Button(
                    content=I18n.get("wizard_btn_prev"),
                    icon=ft.Icons.ARROW_BACK,
                    on_click=safe_on_click(_on_prev),
                    style=AppStyles.secondary_button(),
                    disabled=(state.sync_in_progress and is_sync_step) or state.validation_in_progress,
                ),
            )
        )
    else:
        nav_buttons.append(ft.Container())

    # S5 §11.6: 模型阶段末子步骤(3)「保存并继续」(原子提交)，前两子步骤「下一步」(仅导航)。
    # 末子步骤复用同一 nav 按钮，改用 MODEL.SAVE_AND_CONTINUE anchor 精确区分语义。
    if config.id == "model_scenario":
        next_text_key = "wizard_btn_save_and_continue" if model_substep >= 3 else "wizard_btn_next"
        next_eid = EIDS.MODEL.SAVE_AND_CONTINUE if model_substep >= 3 else EIDS.WIZARD.NEXT_BUTTON
    else:
        next_text_key = config.next_text_key
        next_eid = EIDS.WIZARD.NEXT_BUTTON

    if config.show_skip:
        nav_buttons.append(
            anchored(
                EIDS.WIZARD.SKIP_BUTTON,
                ft.TextButton(
                    content=I18n.get(config.skip_text_key),
                    on_click=safe_on_click(_on_skip),
                    disabled=state.validation_in_progress,
                ),
            )
        )

    if config.show_next:
        nav_buttons.append(
            anchored(
                next_eid,
                ft.Button(
                    content=I18n.get(next_text_key),
                    icon=getattr(ft.Icons, config.next_icon, ft.Icons.ARROW_FORWARD),
                    on_click=safe_on_click(_on_next),
                    style=AppStyles.primary_button(),
                    # UX-09 / MAJOR-01: 欢迎步未勾选风险提示确认时禁用「下一步」。
                    # UIR-F02-002: data_sync 步同步进行中禁用「下一步」（与「上一步」同口径），
                    # 防止手动换步后仍被迟到的同步结果推进。
                    disabled=state.validation_in_progress
                    or (config.id == "welcome" and not state.risk_acknowledged)
                    or (config.id == "data_sync" and state.sync_in_progress),
                ),
            )
        )

    navigation_bar = ft.Container(
        content=ft.Row(
            nav_buttons,
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        ),
        padding=ft.Padding.symmetric(horizontal=20, vertical=10),
        bgcolor=AppColors.BACKGROUND,
        border=ft.Border.only(top=ft.BorderSide(1, AppColors.BORDER)),
    )

    # --- Loading overlay ---
    show_overlay = state.validation_in_progress
    loading_overlay = ft.Container(
        content=ft.Column(
            [
                ft.ProgressRing(width=40, height=40, stroke_width=3),
                ft.Text(
                    I18n.get("wizard_validating"),
                    size=AppStyles.FONT_SIZE_LG,
                    color=AppColors.TEXT_PRIMARY,
                ),
            ],
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            alignment=ft.MainAxisAlignment.CENTER,
        ),
        bgcolor=ft.Colors.with_opacity(0.7, AppColors.BACKGROUND),
        visible=show_overlay,
        expand=True,
        alignment=ft.Alignment.CENTER,
        on_click=lambda e: None,
    )

    # --- Layout ---
    return ft.Container(
        expand=True,
        bgcolor=AppColors.BACKGROUND,
        content=ft.Stack(
            controls=[
                ft.Column(
                    controls=[
                        ft.Container(height=5),
                        header_container,
                        step_indicators,
                        ft.Divider(height=10, color=AppColors.TRANSPARENT),
                        ft.Container(
                            # key 随 step 变化强制重建子树, 规避 Flet 1.0.x 客户端
                            # 对 remove+replace 二次渲染差异的重合渲染回归
                            key=f"wizard_step_{state.current_step}",
                            content=ft.Column(
                                [step_content],
                                scroll=ft.ScrollMode.AUTO,
                                expand=True,
                            ),
                            expand=True,
                        ),
                        navigation_bar,
                    ],
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    expand=True,
                ),
                loading_overlay,
            ],
            expand=True,
        ),
    )
