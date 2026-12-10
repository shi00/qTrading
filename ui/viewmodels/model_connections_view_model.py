"""ModelConnectionsViewModel — 「模型连接」页 ViewModel（S5 双入口，reviews/模型统一.md §11.1 / §11.3）。

职责（§11.2 状态所有权）：连接草稿、字段命令、静态检查与显式单次测试。
- 不可变 state snapshot（ModelConnectionsState frozen dataclass，容器一律 tuple）
- commands 即实例方法（View 经 use_viewmodel 消费，VM 不持有 View 引用）
- VM 不 import flet、不感知 locale：message 为 Message(key)（i18n key + 参数）
- 凭据仅经 ``ModelConfigurationService``（S1）读写，VM 不直接触 ConfigHandler / keyring
- 同步 IO 已由服务层 ``ThreadPoolManager`` offload（R16），VM 不再重复包装

关键语义（§11.3）：
- 三步创建（①连接信息 ②统计方式 ③检查并保存）前后切换保留输入
- 编辑直接展开相同字段分组；凭据不回显，留空 ≠ 显式清除
- 地址不擅自改 host / 端口 ``/v1``（原样透传）
- 静态保存不要求联网；保存新连接后进入详情、零引用反馈、不自动加入任务
- 三态保存：committed / not_committed / commit_unknown（commit_unknown 可读盘恢复）
- 保存取消按提交阶段恢复（F31）：写前取消可证明未提交、恢复 idle 可重试；写后取消
  结果未知、登记 commit_unknown 回执身份可查；回执身份（operation_id + 发起时草稿
  generation）于首个 await 前登记，旧回执不作用于重置后的新草稿
- 草稿编辑版本（F02）：普通字段编辑单调递增 ``_draft_edit_revision``，与草稿身份
  generation 分离；保存回执仅在提交时的编辑版本仍为当前时才清理 dirty / 关闭编辑器，
  等待期间的编辑保留为未保存草稿（仅刷新已提交快照）
- 保存 CAS 基线：``config_revision`` 于首个 await 前捕获并贯穿 payload 与
  ``save_draft`` 的 expected_revision；准备期间已提交修订漂移按冲突拒绝，禁止以新
  基线提交旧草稿覆盖他人已提交配置
- 单次测试回执身份（MC-03）：operation_id 于首个 await 前登记，成功 / 失败结果仅在
  操作身份、草稿代与编辑版本均仍为发起时值时才写入 state；执行字段真实变化即让结果
  失效回 idle（同值重写不失效），旧测试不得覆盖新草稿 / 新测试的状态与消息
- 刷新代次（D16-003）：刷新发起即取得代次，快照 / 引用计数 / 用量 / 行全部保存在
  局部；末次 await 后核对代次、修订单调性与 disposed，获准时在同一同步段原子提交
  raw 元数据与公开 state——乱序完成的旧刷新整体丢弃，展示与 CAS 基线不随旧快照回退

R2：所有含 await 的方法显式 ``except asyncio.CancelledError: raise``。
"""

from __future__ import annotations

import asyncio
import copy
import logging
import math
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Final, Literal, cast

from core.model_management_types import (
    CHAT_THINKING_EFFORTS,
    IMAGE_MIME_TYPES,
    AdapterResponse,
    AttemptContext,
    ChatMessage,
    ChatTurnRequest,
    ConfigurationSaveOutcome,
    FunctionToolSpec,
    InferenceAdapter,
    InferenceRequest,
    ModelConfigurationConflictError,
    ModelManagementSnapshot,
    ResolvedConnection,
    TextContentPart,
    adapter_kind_requires_egress,
    normalize_egress_target,
)
from services.model_configuration_service import ModelConfigurationService
from ui.viewmodels import Message
from ui.viewmodels.observable_mixin import ObservableViewModelMixin
from utils.config_models import model_management_payload_fingerprint
from utils.egress_ack import EGRESS_ACK_PERMIT_TTL_S, bind_egress_ack_permit
from utils.error_classifier import classify_error, get_error_message_key
from utils.llm_providers import (
    LLM_PROVIDERS,
    get_cached_litellm_projection,
    get_catalog_model_context,
    get_catalog_model_pricing,
    get_enabled_provider_ids,
    get_litellm_models_by_provider,
    supports_json_schema,
)
from utils.sanitizers import DataSanitizer
from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)

# --- 适配器类型（与 utils.config_models.ADAPTER_KINDS 对齐） ---
ADAPTER_LITELLM = "litellm_chat"
ADAPTER_GGUF_CHAT = "gguf_chat"
ADAPTER_GGUF_SENTIMENT = "gguf_sentiment"

# --- 保存状态机（三态 + 过渡 / 失败态） ---
SAVE_IDLE = "idle"
SAVE_SAVING = "saving"
SAVE_COMMITTED = "committed"
SAVE_NOT_COMMITTED = "not_committed"
SAVE_COMMIT_UNKNOWN = "commit_unknown"
SAVE_CONFLICT = "conflict"
SAVE_ERROR = "error"

# --- 单次测试状态机 ---
TEST_IDLE = "idle"
TEST_RUNNING = "running"
TEST_SUCCESS = "success"
TEST_FAILED = "failed"

_TEST_SCENARIO_ID = "synthetic_test"
_TEST_TASK_ID = "model_connection_test"
_TEST_TIMEOUT_S = 30.0

# 单次测试适配器 kind 域（与 utils.config_models.ADAPTER_KINDS 对齐；校验失败的
# kind 不会到达此处——_validate_draft 已限定同域）
_ADAPTER_KINDS: Final[tuple[str, ...]] = (ADAPTER_LITELLM, ADAPTER_GGUF_CHAT, ADAPTER_GGUF_SENTIMENT)

# F15：单次测试的固定合成探针（可审计：常量正文、不含任何用户输入——连接身份经
# ResolvedConnection 传递而非请求正文）。gguf_sentiment 适配器协议强制
# texts: list[str]，空 payload 必然 ValueError（连接不可测）；chat 双适配器
# 对空 payload 虽有默认合成正文，但统一最小探针以规避空 user 正文被部分
# 云 provider 拒绝的风险。
_TEST_PROBE_PROMPT: Final[str] = "ping"
_TEST_PROBE_PAYLOADS: Final[dict[str, dict[str, Any]]] = {
    ADAPTER_LITELLM: {"prompt": _TEST_PROBE_PROMPT},
    ADAPTER_GGUF_CHAT: {"prompt": _TEST_PROBE_PROMPT},
    ADAPTER_GGUF_SENTIMENT: {"texts": [_TEST_PROBE_PROMPT]},
}

# §3.1：「执行、凭据、能力或计费改变时单调递增；仅改显示名不改变推理指纹」。
# 修订指纹只取影响执行 / 凭据 / 能力的字段（+ billing 受管子键），排除显示名与
# billing 中本表单不管理的书签字段（price_source / 缓存价 / 汇率 / 生效信息）。
_REVISION_FINGERPRINT_FIELDS: Final[tuple[str, ...]] = (
    "enabled",
    "adapter_kind",
    "provider",
    "model",
    "api_base",
    "credential_ref",
    "credential_version",
    "adapter_options",
    "context_window",
    "concurrency_limit",
    "thinking",
    "supports_image_input",
    "supports_image_media_types",
)
_BILLING_FINGERPRINT_FIELDS: Final[tuple[str, ...]] = (
    "mode",
    "pricing_unit",
    "input_price_per_m",
    "output_price_per_m",
    "encoder_price_per_m",
)

# F32：分类费用型计量单位（编码器输入 token 计价，与 model_connection_form.py 同判据）
_PRICE_UNIT_ENCODER: Final[str] = "encoder_input_tokens"
# F32：GGUF 连接的显式 n_ctx 默认（与 local_model_manager worker fallback 对齐）；
# 落入 adapter_options 使兼容服务不再因缺失 n_ctx 拒绝合法本地配置。
_DEFAULT_GGUF_N_CTX: Final[int] = 4096
# F32：连接超时下限（秒）：落盘前 clamp（litellm/worker 侧负值或过小超时不可执行）
_MIN_TIMEOUT_SECONDS: Final[float] = 1.0

# F-13：能力探针降级——首次 ``stream+tools`` 探针被供应商以「请求参数不被接受」
# 拒绝时，追加一次无 tools 的纯流式探针（同一 deadline 预算内，最多两次）。仅该
# 分类触发重试；网络 / 超时 / 认证等失败仍整体失败且不写回能力证据（R21）。
_CAPABILITY_PARAMS_REJECTION_CODES: Final[frozenset[str]] = frozenset({"provider_params_rejected", "bad_request"})


def _is_provider_params_rejection(ex: Exception) -> bool:
    """首次探针失败是否属「供应商拒绝请求参数」（F-13 降级探针触发条件）。

    覆盖严格出站 422 的 ``AIProviderParamsRejectedError``（code
    ``provider_params_rejected``）与 LiteLLM ``UnsupportedParamsError`` /
    ``UnprocessableEntityError`` / ``BadRequestError``；网络、超时、认证等失败
    不在其内，必须整体失败（不得因工具不支持而否定流式能力，也不得反向伪装）。
    """
    return str(classify_error(ex, context="llm").get("code") or "") in _CAPABILITY_PARAMS_REJECTION_CODES


def _revision_fingerprint(connection: Mapping[str, Any]) -> dict[str, Any]:
    """连接的修订指纹（§3.1）：只含影响执行 / 凭据 / 能力的字段与受管计费子键。"""
    fingerprint: dict[str, Any] = {key: connection.get(key) for key in _REVISION_FINGERPRINT_FIELDS}
    billing = connection.get("billing")
    if isinstance(billing, Mapping):
        fingerprint["billing"] = {key: billing.get(key) for key in _BILLING_FINGERPRINT_FIELDS}
    else:
        fingerprint["billing"] = billing
    return fingerprint


def _is_encoder_priced(draft: ModelConnectionDraft) -> bool:
    """分类费用型判据：编码器 kind 或显式选择编码器计量单位（与表单显示一致）。"""
    return draft.adapter_kind == ADAPTER_GGUF_SENTIMENT or draft.billing_unit == _PRICE_UNIT_ENCODER


def _format_timeout_text(value: Any) -> str:
    """``adapter_options["timeout"]`` → 草稿显示文本（整数值去尾；非法/缺失 → 空串，R21 不伪装）。"""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return ""
    number = float(value)
    return str(int(number)) if number.is_integer() else str(number)


def _format_tristate(value: Any) -> str:
    """``bool | None`` → 草稿三态文本（``None`` 保持未声明，不伪装为 false）。"""
    if value is True:
        return "true"
    if value is False:
        return "false"
    return ""


def _format_media_types(value: Any) -> str:
    """MIME 列表 → 逗号分隔文本（非列表/空 → 空串，R21 不伪装）。"""
    if not isinstance(value, list | tuple):
        return ""
    return ",".join(str(item).strip() for item in value if str(item).strip())


def _parse_tristate_text(value: str) -> bool | None:
    """草稿三态文本 → ``bool | None``；空串/非法保持 ``None``（未声明）。"""
    return {"true": True, "false": False}.get((value or "").strip().lower())


def _parse_media_types_text(value: str) -> list[str] | None:
    """逗号分隔 MIME 文本 → 列表；空 → ``None``（未声明）。"""
    parts = [part.strip() for part in (value or "").split(",") if part.strip()]
    return parts or None


def _load_catalog_pricing(provider_id: str, model_id: str) -> dict[str, str | None] | None:
    """线程池任务：目录参考价 + 设置页汇率（P1-2a「一键导入 LiteLLM 参考价」）。

    litellm 惰性 import 与 ConfigHandler 读取均为同步阻塞段，统一经
    ``ThreadPoolManager`` offload 调用本函数（R16）；模型无价 → ``None``（R21）。
    """
    from services.ai_service.pricing import get_usd_to_cny_rate

    prices = get_catalog_model_pricing(provider_id, model_id)
    if prices is None:
        return None
    return {**prices, "fx_to_cny": str(get_usd_to_cny_rate())}


# ---------------------------------------------------------------------------
# 行 / 摘要 / 草稿 记录（frozen，本文件内自定义，不建跨文件共享模块）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BillingSummary:
    """连接计量摘要（§11.1 行「计量」列）。"""

    mode: str  # usage_only / estimate_cost
    pricing_unit: str  # llm_tokens / encoder_input_tokens
    price_display: str | None = None  # estimate_cost 时输入价，usage_only 为 None


@dataclass(frozen=True, slots=True)
class ConnectionRow:
    """连接列表行（紧凑表格，稳定创建顺序）。"""

    connection_id: str
    name: str
    model: str
    adapter_kind: str
    status: str  # enabled / disabled
    enabled: bool
    billing: BillingSummary
    credential_ref: str | None
    scenario_ref_count: int  # 引用该连接的场景数（零引用反馈）


@dataclass(frozen=True, slots=True)
class ConnectionsSummary:
    """页头紧凑摘要（§11.1）：未知费用与未统计数独立字段，缺失用 None（R21）。"""

    executable_scenarios: int = 0
    configs_needing_attention: int = 0
    known_cost_cny: str | None = None
    unknown_cost_count: int | None = None
    unpriced_count: int | None = None


@dataclass(frozen=True, slots=True)
class UsageCostSummary:
    """用量费用摘要（由宿主注入的 usage loader 提供，非本 VM 持久域）。"""

    known_cost_cny: str | None = None
    unknown_cost_count: int | None = None
    unpriced_count: int | None = None


@dataclass(frozen=True, slots=True)
class ModelConnectionDraft:
    """连接草稿字段组（创建向导与编辑共用同一分组）。

    ``connection_id`` 在新草稿创建时即生成稳定标识（默认工厂而非空串）：向导「保存
    并继续」成功后仅刷新已提交基线、不清草稿，若返回本步再次保存，同一 ``connection_id``
    经 ``merged_connections`` 覆盖而非追加，避免重复连接；编辑既有连接时由
    ``_draft_from_raw`` 填入真实 id。
    """

    connection_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    name: str = ""
    adapter_kind: str = ADAPTER_LITELLM
    enabled: bool = True
    provider: str = ""
    model: str = ""
    api_base: str = ""
    billing_mode: str = "usage_only"
    billing_unit: str = "llm_tokens"
    input_price_per_m: str = ""
    output_price_per_m: str = ""
    encoder_price_per_m: str = ""
    # 高级计费（P1-2a）：缓存读写单价 + 汇率（"litellm_catalog" = 目录一键导入）
    cache_read_price_per_m: str = ""
    cache_write_price_per_m: str = ""
    fx_to_cny: str = ""
    price_source: str = ""
    timeout_seconds: str = ""
    concurrency_limit: str = "1"
    context_window: str = ""
    # Azure 部署 API 版本（仅 azure 供应商渲染并落 adapter_options）
    api_version: str = ""
    # 高级能力（P0-5）：空串 = 未声明（R21，不猜默认）；thinking_summary /
    # supports_image_input 取 "true"/"false" 三态文本，落盘时转 bool | None。
    thinking_effort: str = ""
    thinking_summary: str = ""
    supports_image_input: str = ""
    supports_image_media_types: str = ""
    # 凭据：编辑时不回显已存凭据；credential_api_key 留空 = 保持，credential_cleared = 显式清除
    credential_ref: str | None = None
    credential_version: str | None = None
    credential_api_key: str = ""
    credential_cleared: bool = False
    # gguf 文件路径（按 adapter_kind 条件字段）
    dialog_model_path: str = ""
    encoder_model_path: str = ""
    head_path: str = ""
    tokenizer_path: str = ""
    connection_revision: int = 1


@dataclass(frozen=True)
class ModelConnectionsState:
    """ModelConnectionsViewModel 的不可变 state snapshot。"""

    connections: tuple[ConnectionRow, ...] = ()
    summary: ConnectionsSummary = ConnectionsSummary()
    search_query: str = ""
    status_filter: str = "all"  # all / enabled / disabled
    selected_connection_id: str | None = None
    editor_open: bool = False
    editor_step: int = 1  # 1..3
    draft: ModelConnectionDraft = field(default_factory=ModelConnectionDraft)
    validation_errors: tuple[str, ...] = ()
    config_revision: int = 0
    save_state: str = SAVE_IDLE
    test_state: str = TEST_IDLE
    commit_unknown_pending: bool = False
    dirty: bool = False
    message: Message | None = None
    # P1-2b：已保存连接能力实测（stream + tools）在途标记（按钮禁用 / 防重入）
    capability_validating: bool = False
    # P1-2a：目录投影（供应商下拉 + 模型目录选择器）；首帧只读缓存，加载经线程池
    provider_ids: tuple[str, ...] = ()
    catalog_models: tuple[tuple[str, int], ...] = ()
    catalog_loading: bool = False
    catalog_loaded: bool = False


class ModelConnectionsViewModel(ObservableViewModelMixin[ModelConnectionsState]):
    """「模型连接」页 ViewModel（连接草稿 / 字段命令 / 静态检查 / 显式测试）。

    构造 DI：``ModelConfigurationService``（非单例可注入 mock）、可选 usage loader
    （提供本月费用三字段）、可选 ``synthetic_adapters``（单次测试适配器表，宿主
    注入组合根同一组装——不经业务 Executor 授权通道，F15）。
    """

    def __init__(
        self,
        service: ModelConfigurationService | None = None,
        *,
        usage_summary_loader: Callable[[], Awaitable[UsageCostSummary]] | None = None,
        synthetic_adapters: Mapping[str, InferenceAdapter] | None = None,
    ) -> None:
        self._service = service if service is not None else ModelConfigurationService()
        self._usage_summary_loader = usage_summary_loader
        self._synthetic_adapters = synthetic_adapters
        self._raw_connections: tuple[Mapping[str, Any], ...] = ()
        # 原始快照元数据（用于重建 CAS payload：save_draft 期望完整 model_management
        # 域，非单连接 dict；见 _build_payload）
        self._raw_routes: tuple[Mapping[str, Any], ...] = ()
        self._usage_policy: Mapping[str, Any] = {}
        # 目标级外发授权（§4.3）：授权摘要事实源；常规草稿路径不可写，仅安全命令刷新
        self._raw_grants: tuple[Mapping[str, Any], ...] = ()
        # 当前授权范围世代（F01，grant.scope_version 同域）：grants_for 按「目标 +
        # scope_version」双条件筛选，不展示旧世代 grant（R07/T2）
        self._security_scope_version: int = 1
        self._ref_counts: dict[str, int] = {}
        self._pending_operation_id: str | None = None
        # F31：回执身份绑定的草稿代（登记时快照），供回执消费方校验草稿是否已重置
        self._pending_operation_generation: int | None = None
        # F31：草稿代——start_add / edit 重置草稿时递增，旧保存回执不得作用于新草稿
        self._draft_generation: int = 0
        # F02：草稿编辑版本——普通字段真实变化时单调递增（与草稿代分离），保存回执
        # 据此判定等待期间是否产生了新的未保存草稿 B
        self._draft_edit_revision: int = 0
        # F02：回执身份绑定的编辑版本（登记时快照），供 committed 回执判定内容是否仍当前
        self._pending_operation_edit_revision: int | None = None
        # D16-003：刷新代次——刷新发起即递增，末次 await 后仅最新代次可提交快照，
        # 旧刷新（含注入用量 loader 晚返回）不得回退行 / raw 元数据 / CAS 基线
        self._refresh_generation: int = 0
        # 回执身份的操作种类：草稿保存与安全命令（授权 / 撤销）共用恢复槽位，仅凭
        # id / 草稿代 / 编辑版本无法区分；回执恢复据此避免把安全命令的提交当成草稿已保存
        self._pending_operation_kind: Literal["draft", "egress"] | None = None
        self._state = ModelConnectionsState()
        self._init_mixin_fields()
        # P1-2a：目录投影私有快照——首帧只读缓存（不触发 litellm 惰性 import，R16），
        # 异步加载完成后以线程池返回的投影为准。
        self._catalog_projection: dict[str, list[dict]] | None = get_cached_litellm_projection()
        self._sync_catalog_state()
        # MC-03：单次测试的在途操作身份（私有，不进入 state / schema）。测试结果仅在
        # 该身份仍是当前测试、且草稿代与编辑版本未漂移时才写入 state
        self._active_test_operation_id: str | None = None

    # ------------------------------------------------------------------
    # 查询 / 选择命令
    # ------------------------------------------------------------------

    def set_search(self, query: str) -> None:
        self._set_state(search_query=query or "")

    def set_status_filter(self, status_filter: str) -> None:
        self._set_state(status_filter=status_filter or "all")

    def visible_connections(self) -> tuple[ConnectionRow, ...]:
        """按当前搜索 / 状态过滤返回可见行（纯函数，不触 IO）。"""
        query = self._state.search_query.strip().lower()
        status = self._state.status_filter
        rows: list[ConnectionRow] = []
        for row in self._state.connections:
            if status != "all" and row.status != status:
                continue
            if query and query not in row.name.lower() and query not in row.model.lower():
                continue
            rows.append(row)
        return tuple(rows)

    # ------------------------------------------------------------------
    # 编辑器命令（三步创建 / 编辑展开同一分组）
    # ------------------------------------------------------------------

    def start_add(self) -> None:
        """空状态一次点击添加：进入三步创建第一步，刷新草稿。"""
        # F31：草稿重置即换代，在途旧保存的回执不得作用于新草稿
        self._draft_generation += 1
        # MC-03：草稿重置同样让在途旧测试结果失效
        self._active_test_operation_id = None
        self._set_state(
            editor_open=True,
            editor_step=1,
            selected_connection_id=None,
            draft=ModelConnectionDraft(),
            validation_errors=(),
            dirty=False,
            save_state=SAVE_IDLE,
            test_state=TEST_IDLE,
            commit_unknown_pending=False,
        )

    def edit(self, connection_id: str) -> None:
        """编辑已有连接：直接展开相同字段分组，不走创建向导。"""
        raw = next((c for c in self._raw_connections if str(c.get("connection_id")) == connection_id), None)
        if raw is None:
            self._set_state(message=Message("model_connection_not_found"))
            return
        # F31：草稿重置即换代，在途旧保存的回执不得作用于新草稿
        self._draft_generation += 1
        # MC-03：草稿重置同样让在途旧测试结果失效
        self._active_test_operation_id = None
        self._set_state(
            editor_open=True,
            editor_step=1,
            selected_connection_id=connection_id,
            draft=self._draft_from_raw(raw),
            validation_errors=(),
            dirty=False,
            save_state=SAVE_IDLE,
            test_state=TEST_IDLE,
            commit_unknown_pending=False,
        )

    def set_editor_step(self, step: int) -> None:
        """切换创建步骤（1..3），前后切换保留 draft 输入。"""
        self._set_state(editor_step=max(1, min(3, int(step))))

    # ------------------------------------------------------------------
    # 目录投影（P1-2a）：供应商下拉 + 模型目录选择 + 参考价导入
    # ------------------------------------------------------------------

    def _sync_catalog_state(self) -> None:
        """按当前草稿 provider 刷新供应商下拉与模型目录候选（纯内存，不触 IO）。"""
        projection = self._catalog_projection
        if projection is None:
            projection = get_cached_litellm_projection()
        provider_ids = tuple(get_enabled_provider_ids())
        draft_provider = self._state.draft.provider.strip()
        # 存量配置的供应商即使目录为空也保留，避免已配置连接回显被吞。
        if draft_provider and draft_provider not in provider_ids:
            provider_ids = (draft_provider, *provider_ids)
        models: tuple[tuple[str, int], ...] = ()
        if projection and draft_provider:
            models = tuple(
                (str(entry.get("id", "")), int(entry.get("context") or 0))
                for entry in projection.get(draft_provider, ())
                if entry.get("id")
            )
        self._set_state(provider_ids=provider_ids, catalog_models=models)

    async def ensure_catalog_loaded(self) -> bool:
        """加载 litellm 官方目录投影（首帧只读缓存；未加载则经 CPU 线程池 offload）。

        目录首次调用会触发 ``import litellm``（十秒级），严禁在 UI 主循环同步执行
        （R16）。只读操作，页面卸载时可安全取消。
        """
        if self._state.catalog_loaded:
            return True
        if self._state.catalog_loading:
            return False
        self._track_inflight_cancellable()
        projection = get_cached_litellm_projection()
        if projection is None:
            self._set_state(catalog_loading=True)
            try:
                projection = await ThreadPoolManager().run_async(TaskType.CPU, get_litellm_models_by_provider)
            except asyncio.CancelledError:
                self._set_state(catalog_loading=False)
                raise  # R2
            except Exception as ex:
                logger.warning(
                    "[ModelConnectionsVM] load litellm catalog failed: %s",
                    DataSanitizer.sanitize_error(ex),
                )
                projection = None
        if projection is not None:
            self._catalog_projection = projection
        self._set_state(catalog_loading=False, catalog_loaded=projection is not None)
        self._sync_catalog_state()
        return self._state.catalog_loaded

    async def select_catalog_model(self, model_id: str) -> None:
        """目录选择模型：写回 ``model`` 并预填 ``context_window``（缺失不填，R21）。

        投影已缓存时 context 直接取自目录（纯内存）；缺失时经线程池回退
        ``litellm.get_model_info``。等待期间草稿模型/供应商已变化则丢弃预填结果。
        """
        model = (model_id or "").strip()
        if not model:
            return
        provider = self._state.draft.provider.strip()
        self._update_draft(model=model)
        context = next((ctx for mid, ctx in self._state.catalog_models if mid == model), 0)
        if context <= 0:
            self._track_inflight_cancellable()
            try:
                context = await ThreadPoolManager().run_async(TaskType.CPU, get_catalog_model_context, provider, model)
            except asyncio.CancelledError:
                raise  # R2
            except Exception as ex:
                logger.debug(
                    "[ModelConnectionsVM] resolve catalog context failed: %s",
                    DataSanitizer.sanitize_error(ex),
                )
                context = 0
        current = self._state.draft
        if context > 0 and current.model == model and current.provider.strip() == provider:
            self._update_draft(context_window=str(context))

    async def import_catalog_pricing(self) -> bool:
        """一键导入 LiteLLM 参考价（输入/输出/缓存读写 + 设置页汇率）。

        导入即选择按量估算费用（显式用户动作，非系统默认）；``price_source`` 标注
        ``litellm_catalog``。模型无目录价格 → 不修改草稿并提示（R21 不伪装 0 价）。
        """
        draft = self._state.draft
        provider = draft.provider.strip()
        model = draft.model.strip()
        if not provider or not model:
            self._set_state(message=Message("model_connection_pricing_requires_model"))
            return False
        self._track_inflight_cancellable()
        try:
            pricing = await ThreadPoolManager().run_async(TaskType.CPU, _load_catalog_pricing, provider, model)
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.warning(
                "[ModelConnectionsVM] import catalog pricing failed: %s",
                DataSanitizer.sanitize_error(ex),
            )
            pricing = None
        if pricing is None:
            self._set_state(message=Message("model_connection_pricing_unavailable"))
            return False
        current = self._state.draft
        if current.provider.strip() != provider or current.model.strip() != model:
            return False  # 草稿已切换，不把旧模型价格填入新模型
        self._update_draft(
            billing_mode="estimate_cost",
            billing_unit="llm_tokens",
            input_price_per_m=pricing.get("input_price_per_m") or "",
            output_price_per_m=pricing.get("output_price_per_m") or "",
            cache_read_price_per_m=pricing.get("cache_read_price_per_m") or "",
            cache_write_price_per_m=pricing.get("cache_write_price_per_m") or "",
            fx_to_cny=pricing.get("fx_to_cny") or "",
            price_source="litellm_catalog",
        )
        self._set_state(message=Message("model_connection_pricing_imported"))
        return True

    # ------------------------------------------------------------------
    # 字段更新命令（按 adapter_kind 条件字段；下拉 / 开关 / 互斥 / 数字输入）
    # ------------------------------------------------------------------

    def _update_draft(self, **changes: Any) -> None:
        # F02：仅真实字段变化递增编辑版本；无变化的重覆写不产生新版本
        new_draft = replace(self._state.draft, **changes)
        if new_draft == self._state.draft:
            self._set_state(draft=new_draft, dirty=True, validation_errors=())
            return
        self._draft_edit_revision += 1
        # MC-03：执行字段真实变化即让在途 / 已完成的测试结果失效（旧结论不再对应当前
        # 配置）；同值重写不失效，避免输入框重复回填清掉刚得到的测试结论
        self._active_test_operation_id = None
        self._set_state(
            draft=new_draft,
            dirty=True,
            validation_errors=(),
            test_state=TEST_IDLE,
            message=None,
        )

    def update_adapter_kind(self, adapter_kind: str) -> None:
        self._update_draft(adapter_kind=adapter_kind)

    def update_enabled(self, enabled: bool) -> None:
        self._update_draft(enabled=bool(enabled))

    def update_name(self, value: str) -> None:
        self._update_draft(name=value or "")

    def update_provider(self, value: str) -> None:
        """切换供应商；已知供应商且地址为空时预填默认端点（仍可原样修改，§11.3）。"""
        provider = (value or "").strip()
        changes: dict[str, Any] = {"provider": provider}
        conf = LLM_PROVIDERS.get(provider)
        # openai 目录 base_url 无 ``/v1``（仅供 host 判定），显式填入会被原样用于
        # SDK 而打到 ``/chat/completions`` 404；留空即走 SDK 默认 ``.../v1``（P0-7）。
        if conf is not None and provider != "openai" and not self._state.draft.api_base.strip():
            default_base = str(conf.get("base_url") or "")
            if default_base:
                changes["api_base"] = default_base
        self._update_draft(**changes)
        self._sync_catalog_state()

    def update_model(self, value: str) -> None:
        self._update_draft(model=value or "")

    def update_api_base(self, value: str) -> None:
        # §11.3：地址不擅自改 host / 端口 / /v1，原样保存
        self._update_draft(api_base=value or "")

    def update_billing_mode(self, mode: str) -> None:
        self._update_draft(billing_mode=mode)

    def update_billing_unit(self, unit: str) -> None:
        self._update_draft(billing_unit=unit)

    def update_credential(self, value: str) -> None:
        """录入新凭据（留空 = 保持已存凭据，不视为清除）。"""
        self._update_draft(credential_api_key=value or "", credential_cleared=False)

    def update_credential_cleared(self, cleared: bool) -> None:
        """显式清除凭据（与留空严格分开）。"""
        self._update_draft(credential_cleared=bool(cleared))

    def update_timeout_seconds(self, value: str) -> None:
        self._update_draft(timeout_seconds=value or "")

    def update_concurrency_limit(self, value: str) -> None:
        self._update_draft(concurrency_limit=value or "")

    def update_context_window(self, value: str) -> None:
        self._update_draft(context_window=value or "")

    def update_thinking_effort(self, value: str) -> None:
        self._update_draft(thinking_effort=value or "")

    def update_thinking_summary(self, value: str) -> None:
        self._update_draft(thinking_summary=value or "")

    def update_supports_image_input(self, value: str) -> None:
        self._update_draft(supports_image_input=value or "")

    def update_image_media_types(self, value: str) -> None:
        self._update_draft(supports_image_media_types=value or "")

    def update_input_price(self, value: str) -> None:
        # 手工改价后目录来源标注失效（R21 不把手工价标成目录价）
        self._update_draft(input_price_per_m=value or "", price_source="")

    def update_output_price(self, value: str) -> None:
        self._update_draft(output_price_per_m=value or "", price_source="")

    def update_encoder_price(self, value: str) -> None:
        self._update_draft(encoder_price_per_m=value or "", price_source="")

    def update_cache_read_price(self, value: str) -> None:
        self._update_draft(cache_read_price_per_m=value or "", price_source="")

    def update_cache_write_price(self, value: str) -> None:
        self._update_draft(cache_write_price_per_m=value or "", price_source="")

    def update_fx_to_cny(self, value: str) -> None:
        self._update_draft(fx_to_cny=value or "")

    def update_api_version(self, value: str) -> None:
        self._update_draft(api_version=value or "")

    def update_dialog_model_path(self, value: str) -> None:
        self._update_draft(dialog_model_path=value or "")

    def update_encoder_model_path(self, value: str) -> None:
        self._update_draft(encoder_model_path=value or "")

    def update_head_path(self, value: str) -> None:
        self._update_draft(head_path=value or "")

    def update_tokenizer_path(self, value: str) -> None:
        self._update_draft(tokenizer_path=value or "")

    # ------------------------------------------------------------------
    # 加载
    # ------------------------------------------------------------------

    async def load(self) -> None:
        """新鲜读取已提交配置快照并映射为行 / 摘要（§11.1）。"""
        self._track_inflight_cancellable()  # F40：只读加载，页面卸载可安全取消
        try:
            await self._refresh_snapshot()
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.error(
                "[ModelConnectionsVM] load snapshot failed: %s",
                DataSanitizer.sanitize_error(ex),
                exc_info=True,
            )
            self._set_state(message=Message("model_connections_load_failed"))

    async def _refresh_snapshot(self) -> bool:
        """读取已提交快照并在最新刷新代次下原子提交（D16-003）。

        刷新发起即取得代次，快照 / 引用计数 / 用量 / 行全部保存在局部；末次 await
        后核对代次、修订单调性与 disposed，获准时在同一同步段更新 raw 元数据与公开
        state。旧刷新（A）晚于新刷新（B）完成时整体丢弃——行 / raw routes / grants /
        ref counts / CAS 修订均保持 B，禁止旧快照回退展示或混代。

        Returns:
            ``True`` 表示本次快照已采纳；``False`` 表示已被更新的刷新取代、修订过期
            或 VM 已 dispose（未写任何状态，不伪装成功，R21）。
        """
        self._refresh_generation += 1
        generation = self._refresh_generation
        snapshot = await self._service.get_snapshot()
        ref_counts = self._count_refs(snapshot)
        usage = UsageCostSummary()
        if self._usage_summary_loader is not None:
            usage = await self._usage_summary_loader()
        if self.disposed or generation != self._refresh_generation:
            return False  # 更新的刷新已发起 / 已完成：丢弃本次过期快照
        if snapshot.config_revision < self._state.config_revision:
            return False  # 陈旧快照：不回退已前移的 CAS 基线（R22 单调性）
        # 同一同步段提交（其间无 await）：raw 元数据与公开 state 必须来自同一快照
        self._raw_connections = snapshot.connections
        self._raw_routes = snapshot.scenario_routes
        self._usage_policy = snapshot.usage_policy
        self._raw_grants = snapshot.security_grants
        self._security_scope_version = snapshot.security_scope_version
        self._ref_counts = ref_counts
        rows = tuple(self._row_from_raw(c) for c in snapshot.connections)
        self._set_state(
            connections=rows,
            summary=self._summary_from_snapshot(snapshot, usage),
            config_revision=snapshot.config_revision,
        )
        return True

    @staticmethod
    def _count_refs(snapshot: ModelManagementSnapshot) -> dict[str, int]:
        """按场景去重统计连接引用数（文案口径「被 N 个场景引用」，D16-007）。

        同一场景内先并集主候选与子任务（sentiment）候选，再逐场景累计：同一连接
        在同一场景承担多个任务只计一个场景；零引用连接不进入结果（取默认 0）。
        """
        scene_refs: dict[str, set[str]] = {}
        for route in snapshot.scenario_routes:
            refs = scene_refs.setdefault(str(route.get("scenario_id") or ""), set())
            for cid in route.get("candidates") or []:
                refs.add(str(cid))
            for sub in (route.get("task_routes") or {}).values():
                for cid in (sub or {}).get("candidates") or []:
                    refs.add(str(cid))
        counts: dict[str, int] = {}
        for scene_cids in scene_refs.values():
            for cid in scene_cids:
                counts[cid] = counts.get(cid, 0) + 1
        return counts

    def _row_from_raw(self, raw: Mapping[str, Any]) -> ConnectionRow:
        billing_raw = raw.get("billing") or {}
        enabled = bool(raw.get("enabled", True))
        cid = str(raw.get("connection_id", ""))
        return ConnectionRow(
            connection_id=cid,
            name=str(raw.get("name", "")),
            model=str(raw.get("model", "")),
            adapter_kind=str(raw.get("adapter_kind", "")),
            status="enabled" if enabled else "disabled",
            enabled=enabled,
            billing=BillingSummary(
                mode=str(billing_raw.get("mode", "")),
                pricing_unit=str(billing_raw.get("pricing_unit", "")),
                price_display=self._billing_price_display(billing_raw),
            ),
            credential_ref=raw.get("credential_ref"),
            scenario_ref_count=self._ref_counts.get(cid, 0),
        )

    @staticmethod
    def _billing_price_display(billing_raw: Mapping[str, Any]) -> str | None:
        if billing_raw.get("mode") != "estimate_cost":
            return None
        price = billing_raw.get("input_price_per_m")
        return str(price) if price is not None else None

    @staticmethod
    def _summary_from_snapshot(snapshot: ModelManagementSnapshot, usage: UsageCostSummary) -> ConnectionsSummary:
        executable = sum(1 for r in snapshot.scenario_routes if r.get("enabled") and (r.get("candidates") or []))
        needs = 0
        for conn in snapshot.connections:
            caps = conn.get("capabilities") or {}
            unknown = any(
                isinstance(evidence, Mapping) and evidence.get("support") == "unknown" for evidence in caps.values()
            )
            if not bool(conn.get("enabled", True)) or not caps or unknown:
                needs += 1
        return ConnectionsSummary(
            executable_scenarios=executable,
            configs_needing_attention=needs,
            known_cost_cny=usage.known_cost_cny,
            unknown_cost_count=usage.unknown_cost_count,
            unpriced_count=usage.unpriced_count,
        )

    def _draft_from_raw(self, raw: Mapping[str, Any]) -> ModelConnectionDraft:
        billing = raw.get("billing") or {}
        adapter_options = raw.get("adapter_options") or {}
        thinking_raw = raw.get("thinking")
        thinking = thinking_raw if isinstance(thinking_raw, Mapping) else {}
        return ModelConnectionDraft(
            connection_id=str(raw.get("connection_id", "")),
            name=str(raw.get("name", "")),
            adapter_kind=str(raw.get("adapter_kind", ADAPTER_LITELLM)),
            enabled=bool(raw.get("enabled", True)),
            provider=str(raw.get("provider", "") or ""),
            model=str(raw.get("model", "") or ""),
            api_base=str(raw.get("api_base", "") or ""),
            billing_mode=str(billing.get("mode", "usage_only")),
            billing_unit=str(billing.get("pricing_unit", "llm_tokens")),
            input_price_per_m=str(billing.get("input_price_per_m") or ""),
            output_price_per_m=str(billing.get("output_price_per_m") or ""),
            encoder_price_per_m=str(billing.get("encoder_price_per_m") or ""),
            cache_read_price_per_m=str(billing.get("cache_read_price_per_m") or ""),
            cache_write_price_per_m=str(billing.get("cache_write_price_per_m") or ""),
            fx_to_cny=str(billing.get("fx_to_cny") or ""),
            price_source=str(billing.get("price_source") or ""),
            context_window=str(raw.get("context_window") or ""),
            api_version=str(adapter_options.get("api_version") or ""),
            concurrency_limit=str(raw.get("concurrency_limit", 1)),
            thinking_effort=str(thinking.get("effort") or ""),
            thinking_summary=_format_tristate(thinking.get("summary")),
            supports_image_input=_format_tristate(raw.get("supports_image_input")),
            supports_image_media_types=_format_media_types(raw.get("supports_image_media_types")),
            credential_ref=raw.get("credential_ref"),
            credential_version=raw.get("credential_version"),
            credential_api_key="",  # 凭据不回显
            credential_cleared=False,
            dialog_model_path=str(adapter_options.get("dialog_model_path") or ""),
            encoder_model_path=str(adapter_options.get("encoder_model_path") or ""),
            head_path=str(adapter_options.get("head_path") or ""),
            tokenizer_path=str(adapter_options.get("tokenizer_path") or ""),
            timeout_seconds=_format_timeout_text(adapter_options.get("timeout")),
            connection_revision=max(1, int(raw.get("connection_revision") or 1)),
        )

    # ------------------------------------------------------------------
    # 静态校验（不要求联网 / 推理通过）
    # ------------------------------------------------------------------

    def _validate_draft(self) -> tuple[str, ...]:
        draft = self._state.draft
        errors: list[str] = []
        if not draft.name.strip():
            errors.append("model_connection_error_name_required")
        if draft.adapter_kind not in (ADAPTER_LITELLM, ADAPTER_GGUF_CHAT, ADAPTER_GGUF_SENTIMENT):
            errors.append("model_connection_error_adapter_invalid")
        elif draft.adapter_kind == ADAPTER_LITELLM:
            if not draft.model.strip():
                errors.append("model_connection_error_model_required")
            # D6-02：云端出站许可绑定要求非空 provider（空 provider 在派发准备阶段
            # 必抛 ValueError），创建 / 编辑即拦截，不允许保存后再失败。
            if not draft.provider.strip():
                errors.append("model_connection_error_provider_required")
            elif draft.provider.strip() in ("azure", "custom") and not draft.api_base.strip():
                # P0-7：azure（部署制）/ custom（无默认端点）留空 api_base 无法出站
                # （运行期零出站拒绝），创建 / 编辑即拦截。
                errors.append("model_connection_error_api_base_required")
        elif draft.adapter_kind == ADAPTER_GGUF_CHAT:
            if not draft.dialog_model_path.strip():
                errors.append("model_connection_error_dialog_required")
        else:
            paths = (draft.encoder_model_path, draft.head_path, draft.tokenizer_path)
            if not all(p.strip() for p in paths):
                errors.append("model_connection_error_gguf_paths_required")
        if draft.billing_mode == "estimate_cost":
            # F32：按计量单位判定必填单价（与表单显示同判据）：分类费用型只填 encoder 单价
            if _is_encoder_priced(draft):
                if not draft.encoder_price_per_m.strip():
                    errors.append("model_connection_error_price_required")
            elif not draft.input_price_per_m.strip():
                errors.append("model_connection_error_price_required")
        effort = draft.thinking_effort.strip()
        if effort and effort not in CHAT_THINKING_EFFORTS:
            errors.append("model_connection_error_thinking_effort_invalid")
        for mime in (draft.supports_image_media_types or "").split(","):
            text = mime.strip()
            if text and text not in IMAGE_MIME_TYPES:
                errors.append("model_connection_error_image_media_invalid")
                break
        return tuple(errors)

    # ------------------------------------------------------------------
    # 草稿 → 连接 payload
    # ------------------------------------------------------------------

    async def _resolve_credential(
        self, draft: ModelConnectionDraft, operation_id: str, *, temporary: bool = False
    ) -> tuple[str | None, str | None]:
        """草稿凭据解析；``temporary=True`` 时新填密钥登记为可清理的临时版本（D6-03）。"""
        api_key = (draft.credential_api_key or "").strip()
        if api_key:
            if temporary:
                return await self._service.prepare_credential_version(operation_id, api_key, temporary=True)
            return await self._service.prepare_credential_version(operation_id, api_key)
        if draft.credential_cleared:
            return None, None
        return draft.credential_ref, draft.credential_version

    def _next_connection_revision(self, connection_payload: Mapping[str, Any]) -> int:
        """计算本次保存应写入的 ``connection_revision``（§3.1 单调递增）。

        新连接从 1 起；既有连接仅当修订指纹（执行 / 凭据 / 能力 / 受管计费）变化时
        ``+1``，仅改显示名等非指纹字段保持现值——否则 §11.4 的风险确认会被无关编辑
        反复作废。
        """
        cid = str(connection_payload.get("connection_id", ""))
        raw = next((c for c in self._raw_connections if str(c.get("connection_id")) == cid), None)
        if raw is None:
            return 1
        current = max(1, int(raw.get("connection_revision") or 1))
        merged = {**dict(raw), **dict(connection_payload)}
        if _revision_fingerprint(merged) == _revision_fingerprint(raw):
            return current
        return current + 1

    def _raw_connection(self, connection_id: str) -> Mapping[str, Any] | None:
        """按 id 取已提交连接（草稿不含磁盘上的未建模嵌套键，合并需以其为基线）。"""
        if not connection_id:
            return None
        return next((c for c in self._raw_connections if str(c.get("connection_id")) == connection_id), None)

    def _draft_to_connection_payload(
        self,
        draft: ModelConnectionDraft,
        credential_ref: str | None,
        credential_version: str | None,
    ) -> dict[str, Any]:
        """草稿 → 连接 payload（普通保存 / 向导 / 单次测试同源）。

        D16-002：同一 ``adapter_kind`` 编辑时以磁盘既有 ``adapter_options`` /
        ``billing`` 为基线，只覆盖本表单受管键——草稿未建模的运行参数
        （n_threads / n_gpu_layers / api_version 等）与计价元数据
        （fx_to_cny / 缓存单价等）原样保留；kind 或计量方式变化时不用旧基线，
        显式移除不适用键（不恢复旧模型路径 / 旧计费元数据）。凭据语义不变：
        ``credential_ref`` 只来自草稿（新填 / 保留 / 显式清除），不经基线合并恢复。
        """
        raw = self._raw_connection(draft.connection_id)
        same_kind = raw is not None and str(raw.get("adapter_kind", "")) == draft.adapter_kind
        baseline_options = raw.get("adapter_options") if same_kind and raw is not None else None
        # 深拷贝：payload 与快照不得共享可变嵌套对象（后续写入不得污染已提交快照）
        adapter_options: dict[str, Any] = (
            copy.deepcopy(dict(baseline_options)) if isinstance(baseline_options, Mapping) else {}
        )
        if draft.adapter_kind == ADAPTER_GGUF_CHAT:
            provider, api_base, model = "", None, draft.model.strip() or draft.dialog_model_path.strip()
            credential_ref, credential_version = None, None
            adapter_options["dialog_model_path"] = draft.dialog_model_path.strip()
        elif draft.adapter_kind == ADAPTER_GGUF_SENTIMENT:
            provider, api_base, model = "", None, draft.model.strip() or draft.encoder_model_path.strip()
            credential_ref, credential_version = None, None
            adapter_options["encoder_model_path"] = draft.encoder_model_path.strip()
            adapter_options["head_path"] = draft.head_path.strip()
            adapter_options["tokenizer_path"] = draft.tokenizer_path.strip()
        else:
            provider, api_base, model = draft.provider.strip(), draft.api_base.strip() or None, draft.model.strip()
            # Azure 部署需 api_version；其余供应商不消费该键，但同 kind 编辑时作为
            # 未建模运行参数保留（D16-002：不把磁盘既有值删掉）。
            api_version = draft.api_version.strip()
            if provider == "azure" and api_version:
                adapter_options["api_version"] = api_version
        timeout = self._to_float_or_none(draft.timeout_seconds)
        if timeout is not None:
            adapter_options["timeout"] = timeout
        else:
            # 表单受管键：清空即移除，基线残留的旧 timeout 不得复活
            adapter_options.pop("timeout", None)
        if draft.adapter_kind in (ADAPTER_GGUF_CHAT, ADAPTER_GGUF_SENTIMENT):
            # F32：n_ctx 显式化落盘（磁盘已有合法值保留，缺失补默认），兼容服务不再因缺失拒绝
            adapter_options["n_ctx"] = self._resolve_gguf_n_ctx(draft.connection_id)
        return {
            "connection_id": draft.connection_id or str(uuid.uuid4()),
            "name": draft.name.strip(),
            "enabled": draft.enabled,
            "adapter_kind": draft.adapter_kind,
            "provider": provider,
            "model": model,
            "api_base": api_base,
            "credential_ref": credential_ref,
            "credential_version": credential_version,
            "adapter_options": adapter_options,
            "context_window": self._to_int_or_none(draft.context_window),
            "concurrency_limit": self._to_int_or_none(draft.concurrency_limit) or 1,
            "thinking": self._thinking_payload(draft),
            "supports_image_input": _parse_tristate_text(draft.supports_image_input),
            "supports_image_media_types": _parse_media_types_text(draft.supports_image_media_types),
            "billing": self._billing_payload(draft, raw.get("billing") if same_kind and raw is not None else None),
            "connection_revision": max(1, int(draft.connection_revision or 1)),
        }

    @staticmethod
    def _thinking_payload(draft: ModelConnectionDraft) -> dict[str, Any] | None:
        """草稿 → ``thinking``（P0-5）：全空 = ``None``（未声明，不启用 Thinking）。"""
        effort = draft.thinking_effort.strip()
        summary = _parse_tristate_text(draft.thinking_summary)
        if not effort and summary is None:
            return None
        payload: dict[str, Any] = {}
        if effort:
            payload["effort"] = effort
        if summary is not None:
            payload["summary"] = summary
        return payload

    @staticmethod
    def _billing_payload(draft: ModelConnectionDraft, baseline: Mapping[str, Any] | None = None) -> dict[str, Any]:
        managed = ModelConnectionsViewModel._managed_billing(draft)
        # 计量方式不变（mode + 有效 pricing_unit 相同）才以磁盘为基线保留未建模键；
        # 变化时旧汇率 / 缓存单价不再适用，显式丢弃（不恢复旧计费元数据）。
        if not isinstance(baseline, Mapping):
            return managed
        if baseline.get("mode") != managed["mode"] or baseline.get("pricing_unit") != managed["pricing_unit"]:
            return managed
        merged = copy.deepcopy(dict(baseline))
        merged.update(managed)
        return merged

    @staticmethod
    def _managed_billing(draft: ModelConnectionDraft) -> dict[str, Any]:
        if draft.billing_mode == "estimate_cost":
            if _is_encoder_priced(draft):
                # F32：分类费用型（encoder 计量）——pricing_unit 与表单可见单价一致，缺失用 None（R21）
                return {
                    "mode": "estimate_cost",
                    "pricing_unit": _PRICE_UNIT_ENCODER,
                    "input_price_per_m": None,
                    "output_price_per_m": None,
                    "encoder_price_per_m": draft.encoder_price_per_m.strip() or None,
                }
            managed: dict[str, Any] = {
                "mode": "estimate_cost",
                "pricing_unit": draft.billing_unit,
                "input_price_per_m": draft.input_price_per_m.strip() or None,
                "output_price_per_m": draft.output_price_per_m.strip() or None,
                "encoder_price_per_m": None,
            }
            # 缓存单价 / 汇率仅 litellm_chat 受管（目录导入或手工填写）；gguf 切换后
            # 不携带旧连接的计费元数据。
            if draft.adapter_kind == ADAPTER_LITELLM:
                managed["price_source"] = draft.price_source.strip() or None
                managed["cache_read_price_per_m"] = draft.cache_read_price_per_m.strip() or None
                managed["cache_write_price_per_m"] = draft.cache_write_price_per_m.strip() or None
                managed["fx_to_cny"] = draft.fx_to_cny.strip() or None
            return managed
        return {"mode": "usage_only", "pricing_unit": draft.billing_unit}

    def _build_payload(self, connection_payload: Mapping[str, Any], config_revision: int) -> dict[str, Any]:
        """重建完整 ``model_management`` CAS payload（§5.1）。

        ``save_draft`` 期望完整 model_management 域（connections / scenario_routes /
        usage_policy / schema_version），故把当前连接草稿合并进已提交连接的
        ``connections`` 列表（同 ``connection_id`` 覆盖、否则追加），其余域沿快照
        已提交值；``security_state`` 由 ConfigHandler CAS 以磁盘现值保留（草稿不能
        改安全状态，§5.3）；迁移子域（migration_state / migration_transition）同样
        不入草稿 payload，由迁移专用命令独占、CAS 以磁盘现值回填（F07）。

        ``config_revision`` 由调用方传入保存发起时捕获的 CAS 基线（与 ``save_draft``
        的 expected_revision 同值），不读等待期可能已漂移的 state。
        """
        cid = str(connection_payload.get("connection_id", ""))
        connections = [dict(c) for c in self._raw_connections]
        for index, existing in enumerate(connections):
            if str(existing.get("connection_id")) == cid:
                merged = dict(existing)
                merged.update(connection_payload)
                connections[index] = merged
                break
        else:
            connections.append(dict(connection_payload))
        return {
            "schema_version": 1,
            "config_revision": config_revision,
            "connections": connections,
            "scenario_routes": [dict(r) for r in self._raw_routes],
            "usage_policy": dict(self._usage_policy),
        }

    @staticmethod
    def _to_int_or_none(value: str) -> int | None:
        text = (value or "").strip()
        if not text:
            return None
        try:
            return int(text)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _to_float_or_none(value: str) -> float | None:
        """超时秒数解析：空/非法/非有限（inf/nan 会破坏严格 JSON 往返）→ None（不伪装，R21）；不足下限 clamp 至 1.0s。"""
        text = (value or "").strip()
        if not text:
            return None
        try:
            number = float(text)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        return max(number, _MIN_TIMEOUT_SECONDS)

    def _resolve_gguf_n_ctx(self, connection_id: str) -> int:
        """GGUF ``n_ctx``：磁盘已有合法值保留（读取重开保真），缺失时显式默认落盘（可审计）。"""
        raw = next((c for c in self._raw_connections if str(c.get("connection_id")) == connection_id), None)
        n_ctx = ((raw or {}).get("adapter_options") or {}).get("n_ctx")
        if isinstance(n_ctx, int) and not isinstance(n_ctx, bool) and n_ctx > 0:
            return n_ctx
        return _DEFAULT_GGUF_N_CTX

    # ------------------------------------------------------------------
    # 保存（三态）
    # ------------------------------------------------------------------

    def _release_pending_save_identity(self, operation_id: str) -> None:
        """释放保存回执身份（F31）：仅当槽位仍归属本操作，避免误清后继保存的身份。"""
        if self._pending_operation_id == operation_id:
            self._pending_operation_id = None
            self._pending_operation_generation = None
            self._pending_operation_edit_revision = None
            self._pending_operation_kind = None

    def _claim_pending_save_identity(self, operation_id: str, generation: int, edit_revision: int) -> None:
        """登记保存回执身份（F31/F02）：槽位未被后继操作持有时才写入（后写者优先）。"""
        if self._pending_operation_id in (None, operation_id):
            self._pending_operation_id = operation_id
            self._pending_operation_generation = generation
            self._pending_operation_edit_revision = edit_revision
            self._pending_operation_kind = "draft"

    def _restore_save_after_cancel(
        self, committing: bool, operation_id: str, op_generation: int, op_edit_revision: int
    ) -> None:
        """取消后先恢复保存态与回执身份再传播取消（调用方随后必须 raise，R2）。

        - 写已发出（committing）：取消只中断等待方、不停止落盘线程，结果未知 →
          按 F11 语义保留 commit_unknown 回执身份（按 operation_id 查回执，不臆造结果）；
        - 写未发出：可证明未提交 → 释放身份并恢复 idle 允许再次保存；
        - 草稿已重置（generation 变化）：save_state 归重置命令所有，不回写。
        """
        if committing:
            self._claim_pending_save_identity(operation_id, op_generation, op_edit_revision)
            if self._pending_operation_id != operation_id:
                return  # 槽位已被后继保存持有，本操作的未知结果让位（后写者优先）
            if op_generation == self._draft_generation:
                self._set_state(
                    save_state=SAVE_COMMIT_UNKNOWN,
                    commit_unknown_pending=True,
                    message=Message("model_connection_save_commit_unknown"),
                )
            else:
                # 未知结果作用于重置后的新草稿上下文：仅挂旗标与消息，不覆盖重置后状态机
                self._set_state(
                    commit_unknown_pending=True,
                    message=Message("model_connection_save_commit_unknown"),
                )
            return
        self._release_pending_save_identity(operation_id)
        if op_generation == self._draft_generation:
            self._set_state(save_state=SAVE_IDLE)

    async def save(self) -> bool:
        """提交草稿（CAS）：三态处理 + revision 冲突保留草稿 + commit_unknown 读盘恢复入口。

        F31：operation_id 于首个 await 前登记为回执身份；取消按提交阶段区分——写前
        取消恢复 idle 可重试，写后取消进入 commit_unknown 可查回执；回执绑定发起时的
        草稿 generation，重置后的新草稿不被旧回执覆盖。

        CAS 基线：``config_revision`` 与草稿 A 同在首个 await 前捕获，payload 与
        ``save_draft`` 的 expected_revision 一律使用该捕获值；凭据准备返回后若已提交
        修订已漂移，按冲突拒绝（不写盘、保留草稿），禁止以新基线提交旧草稿。
        """
        if self._state.save_state == SAVE_SAVING:
            return False
        self._track_inflight_cancellable()  # F40：凭据准备阶段可安全取消
        errors = self._validate_draft()
        if errors:
            self._set_state(
                validation_errors=errors,
                save_state=SAVE_ERROR,
                message=Message("model_connection_validation_failed"),
            )
            return False

        operation_id = str(uuid.uuid4())
        # F31/F02：首个 await 前同时捕获草稿身份代、编辑版本与草稿 A，作为回执判定基线
        draft = self._state.draft
        op_generation = self._draft_generation
        op_edit_revision = self._draft_edit_revision
        # CAS 基线同样在首个 await 前捕获：等待期间若有其它保存提交并刷新了已提交
        # 修订，旧草稿不得以新基线提交（否则静默覆盖对方已提交配置）
        expected_revision = self._state.config_revision
        # F31：await 前登记操作身份（新保存取代旧槽位），取消后仍可按 id 查回执
        self._pending_operation_id = operation_id
        self._pending_operation_generation = op_generation
        self._pending_operation_edit_revision = op_edit_revision
        self._pending_operation_kind = "draft"
        self._set_state(save_state=SAVE_SAVING, validation_errors=(), commit_unknown_pending=False)
        committing = False
        try:
            credential_ref, credential_version = await self._resolve_credential(draft, operation_id)
            if self._state.config_revision != expected_revision:
                # 准备期间已提交修订漂移：按冲突处理（保留草稿、不写盘）。状态修订已随
                # 刷新更新，用户重新发起保存即使用新基线；需刷新路由等元数据时先 rebase
                raise ModelConfigurationConflictError(expected_revision, self._state.config_revision)
            connection_payload = self._draft_to_connection_payload(draft, credential_ref, credential_version)
            connection_payload["connection_revision"] = self._next_connection_revision(connection_payload)
            payload = self._build_payload(connection_payload, expected_revision)
            # F40：进入提交阶段——dispose 不再取消本任务（写可能经线程池最终落库，
            # 取消后宣称未提交即掩盖事实；CancelledError 传播不写任何状态，磁盘为 SSOT）。
            self._mark_inflight_committing()
            committing = True  # F31：此后取消属「写已发出、结果未知」（与登记阶段间无暂停点）
            outcome = await self._service.save_draft(payload, expected_revision, operation_id)
        except asyncio.CancelledError:
            self._restore_save_after_cancel(committing, operation_id, op_generation, op_edit_revision)
            raise  # R2
        except ModelConfigurationConflictError:
            self._release_pending_save_identity(operation_id)
            if op_generation == self._draft_generation:
                # 冲突：保留草稿，不覆盖磁盘旧配置
                self._set_state(save_state=SAVE_CONFLICT, message=Message("model_connection_save_conflict"))
            return False
        except Exception as ex:
            self._release_pending_save_identity(operation_id)
            logger.error(
                "[ModelConnectionsVM] save failed: %s",
                DataSanitizer.sanitize_error(ex),
                exc_info=True,
            )
            if op_generation == self._draft_generation:
                self._set_state(save_state=SAVE_ERROR, message=Message("model_connection_save_failed"))
            return False

        return await self._absorb_save_outcome(
            outcome, operation_id, connection_payload, op_generation, op_edit_revision
        )

    async def _absorb_save_outcome(
        self,
        outcome: ConfigurationSaveOutcome,
        operation_id: str,
        payload: Mapping[str, Any],
        op_generation: int,
        op_edit_revision: int,
    ) -> bool:
        """吸收保存回执（F31/F02：绑定发起时的草稿代与编辑版本）。

        仅当草稿代与编辑版本均仍为提交时值，才认定「当前草稿已保存」（清理 dirty、
        关闭编辑器）；等待期间产生草稿 B 时保留 B、dirty 与编辑器，只刷新已提交 A 的
        快照，禁止把 B 标为已保存。
        """
        generation_current = op_generation == self._draft_generation
        content_current = generation_current and op_edit_revision == self._draft_edit_revision
        if outcome.status == "committed":
            self._release_pending_save_identity(operation_id)
            if content_current:
                connection_id = str(payload.get("connection_id", ""))
                # §11.3：保存新连接后进入详情；零引用反馈「配置场景 / 保留未分配」，不自动加入任务
                if self._ref_counts.get(connection_id, 0) == 0:
                    message = Message("model_connection_saved_unassigned")
                else:
                    message = Message("model_connection_saved")
                self._set_state(
                    save_state=SAVE_COMMITTED,
                    commit_unknown_pending=False,
                    dirty=False,
                    editor_open=False,
                    selected_connection_id=connection_id,
                    validation_errors=(),
                    message=message,
                )
            elif generation_current:
                # A 已提交但等待期间出现 B：保留 B / dirty / 编辑器，不显示「已保存」；
                # 仅把过渡态恢复 idle 供用户继续保存 B（磁盘快照由下方 refresh 更新）
                self._set_state(
                    save_state=SAVE_IDLE,
                    commit_unknown_pending=False,
                    dirty=True,
                    editor_open=True,
                    message=None,
                )
            # 磁盘可能已变化：刷新快照维持行 / CAS 基线新鲜；状态先于 refresh 应用，
            # refresh 期间的取消 / 草稿重置不再被旧回执的状态写入覆盖
            await self._safe_refresh_snapshot()
            return content_current
        if outcome.status == "commit_unknown":
            self._claim_pending_save_identity(operation_id, op_generation, op_edit_revision)
            if self._pending_operation_id == operation_id:
                if generation_current:
                    self._set_state(
                        save_state=SAVE_COMMIT_UNKNOWN,
                        commit_unknown_pending=True,
                        message=Message("model_connection_save_commit_unknown"),
                    )
                else:
                    self._set_state(
                        commit_unknown_pending=True,
                        message=Message("model_connection_save_commit_unknown"),
                    )
            return False
        self._release_pending_save_identity(operation_id)
        if generation_current:
            self._set_state(save_state=SAVE_NOT_COMMITTED, message=Message("model_connection_save_not_committed"))
        return False

    async def resolve_commit_unknown(self) -> bool:
        """回执恢复：按相同锁顺序重读磁盘确认提交结果（§5.1）。

        F31/F02：回执身份绑定登记时的草稿代与编辑版本——草稿已重置时仅确认磁盘结果
        并清旗标；同一草稿在等待期间被编辑时，确认 A 已提交但不清理 B 的 dirty /
        不关闭编辑器。F03：等待期间槽位被后继保存 B 接管时，A 的回执只确认磁盘结果，
        不得清除 B 的公开恢复旗标 / 消息 / save_state / dirty。
        """
        if not self._state.commit_unknown_pending or self._pending_operation_id is None:
            return False
        # F31：await 前捕获身份快照，避免在途期间被后继保存改写槽位后误用
        resolved_operation_id = self._pending_operation_id
        pending_generation = self._pending_operation_generation
        pending_edit_revision = self._pending_operation_edit_revision
        pending_kind = self._pending_operation_kind
        self._track_inflight_cancellable()  # F40：回执恢复只读确认，可安全取消
        try:
            outcome = await self._service.resolve_save_outcome(resolved_operation_id)
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.error(
                "[ModelConnectionsVM] resolve outcome failed: %s",
                DataSanitizer.sanitize_error(ex),
                exc_info=True,
            )
            # F31：槽位仍归属该操作时才回写状态，避免覆盖后继保存的在途状态
            if self._pending_operation_id == resolved_operation_id:
                if pending_generation == self._draft_generation:
                    self._set_state(save_state=SAVE_ERROR, message=Message("model_connection_save_failed"))
                else:
                    self._set_state(message=Message("model_connection_save_failed"))
            return False

        # F31：await 期间槽位可能已被后继保存接管（新保存会清旗标并取代身份），
        # 非属主时仅确认磁盘结果，不回写任何状态机字段
        still_owner = self._pending_operation_id == resolved_operation_id
        if outcome.status == "committed":
            if not still_owner:
                # F03：槽位已属后继保存 B——A 的回执只确认磁盘结果，不清 B 的恢复旗标、
                # 不覆盖 B 的消息、不改 B 的 save_state / dirty（B 仍按自身回执恢复）
                await self._safe_refresh_snapshot()
                return True
            if pending_kind == "egress":
                # 安全命令（授权 / 撤销）共用恢复槽位：其提交只证明授权状态已更新，
                # 不代表草稿已提交——仅清恢复旗标并回到 idle，不触碰 draft / dirty / 编辑器
                self._release_pending_save_identity(resolved_operation_id)
                self._set_state(
                    save_state=SAVE_IDLE,
                    commit_unknown_pending=False,
                    message=Message("model_connection_egress_updated"),
                )
                await self._safe_refresh_snapshot()
                return True
            generation_current = pending_generation is not None and pending_generation == self._draft_generation
            content_current = generation_current and pending_edit_revision == self._draft_edit_revision
            self._release_pending_save_identity(resolved_operation_id)
            if content_current:
                self._set_state(
                    save_state=SAVE_COMMITTED,
                    commit_unknown_pending=False,
                    dirty=False,
                    message=Message("model_connection_saved"),
                )
            elif generation_current:
                # 同一草稿的 A 已确认提交，但等待期间出现 B：保留 B / dirty / 编辑器，
                # 仅结束未知态，不把 B 标为已保存（磁盘快照由下方 refresh 更新）
                self._set_state(
                    save_state=SAVE_IDLE,
                    commit_unknown_pending=False,
                    dirty=True,
                    editor_open=True,
                    message=None,
                )
            else:
                # F03：同属主但草稿已换代（start_add / edit 重置）——仅清 A 自己的未知旗标；
                # 新草稿的 save_state / dirty 归重置命令所有，不在此覆盖
                self._set_state(commit_unknown_pending=False, message=Message("model_connection_saved"))
            # 状态先于 refresh 应用：refresh 期间取消 / 草稿重置不再悬挂恢复态
            await self._safe_refresh_snapshot()
            return True
        # 仍未确认：保持可恢复；槽位被后继保存接管时不再回写（后写者优先）
        if self._pending_operation_id == resolved_operation_id:
            if pending_generation == self._draft_generation:
                self._set_state(
                    save_state=SAVE_COMMIT_UNKNOWN,
                    commit_unknown_pending=True,
                    message=Message("model_connection_save_commit_unknown"),
                )
            else:
                self._set_state(
                    commit_unknown_pending=True,
                    message=Message("model_connection_save_commit_unknown"),
                )
        return False

    async def _safe_refresh_snapshot(self) -> None:
        try:
            await self._refresh_snapshot()
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.error(
                "[ModelConnectionsVM] refresh snapshot failed: %s",
                DataSanitizer.sanitize_error(ex),
                exc_info=True,
            )

    async def rebase_snapshot(self) -> bool:
        """重基到最新已提交快照（F30：就地重基，保留连接草稿）。

        触发方：宿主协调 effect（场景域提交后）与面板手动刷新入口。
        ``_refresh_snapshot`` 天然保留 draft / editor / validation_errors / dirty
        （只更新 raw 元数据与行 / 摘要 / CAS revision），并在成功后把冲突态就地
        恢复为 idle（新基线下重试保存即可）；SAVE_ERROR 不清——其含验证失败语义，
        草稿未变时错误提示仍真实（R21）。核心作用：场景保存提交后刷新
        ``_raw_routes``，防止下次连接保存以陈旧路由回退路由修订（F30）。

        D16-003：仅当本次快照被采纳（最新刷新代次、修订未过期、VM 未 dispose）才
        返回 ``True`` 并复位冲突态；被更新的刷新取代时如实返回 ``False``，不把旧
        刷新丢弃伪装成新鲜重基成功（R21）。

        Returns:
            ``True`` 表示已按本次快照完成重基；``False`` 表示读快照失败、快照已被
            更新的刷新取代 / 已过期，或 VM 已 dispose（未写任何状态）。
        """
        self._track_inflight_cancellable()  # F40：只读刷新，页面卸载可安全取消
        try:
            adopted = await self._refresh_snapshot()
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.error(
                "[ModelConnectionsVM] rebase snapshot failed: %s",
                DataSanitizer.sanitize_error(ex),
                exc_info=True,
            )
            return False
        if not adopted:
            return False
        if self._state.save_state == SAVE_CONFLICT:
            # 冲突已由新基线解决：恢复 idle 允许就地重试（草稿保留）
            self._set_state(save_state=SAVE_IDLE, message=None)
        return True

    # ------------------------------------------------------------------
    # 单次测试（未保存连接）：专用测试上下文一次性消费 consent，直连适配器
    # ------------------------------------------------------------------

    async def test(self) -> bool:
        """未保存连接的单次测试：不提交连接 / 场景 / 业务授权，不写 security_state。

        F15 专用测试上下文：单次测试许可（consent）由服务一次性消费——绑定目标 +
        草稿身份（含新填临时凭据），不经业务 Executor 授权通道（业务 grant 不落盘，
        业务调用不能借用）；合成请求为固定探针正文（无用户正文），校验走
        AdapterResponse 统一协议。

        MC-03：结果（含失败）仅在操作身份仍为当前测试、且草稿代与编辑版本未漂移时
        写入 state；否则返回 False 且不触碰 state（旧测试不得覆盖新草稿 / 新测试）。
        MC-04：取消同样按该身份门控复位 idle（终态不留 running），同一草稿可重试。

        D6-03（SEC-01）：合成测试不以「一次点击」替代外发知情确认——外发型连接须先
        校验该 provider 已确认，再签发绑定唯一 invocation / 目标 / 短 TTL 的一次性
        ``EgressAckPermit``；临时待测密钥在结束后幂等清除，不残留孤儿 keyring 项。
        """
        if self._state.test_state == TEST_RUNNING:
            return False
        self._track_inflight_cancellable()  # F40：单次测试无持久化语义，页面卸载可安全取消
        errors = self._validate_draft()
        if errors:
            self._set_state(
                validation_errors=errors,
                test_state=TEST_FAILED,
                message=Message("model_connection_validation_failed"),
            )
            return False
        if not self._synthetic_adapters:
            self._set_state(test_state=TEST_FAILED, message=Message("model_connection_test_unavailable"))
            return False

        # MC-03：测试回执身份（与保存路径 F31/F02 同一原则）——operation_id 于首个
        # await 前登记并复用（凭据租约 / 合成上下文 / 结果门控同一身份）；成功 / 失败
        # 结果仅在操作仍是当前测试、且草稿代与编辑版本均未漂移时才写入 state
        draft = self._state.draft
        requires_egress = adapter_kind_requires_egress(draft.adapter_kind)
        # SEC-01（D6-03）：单次点击不是「外发知情确认」通道——不得用 SyntheticTestConsent
        # 替代对该连接 provider 的既有确认。预检置于凭据写入 / 合成上下文 / 适配器之前
        # （零外发、零 keyring 写）；未确认即诚实失败并引导用户先确认外发政策。
        if requires_egress and not self._service.is_egress_acknowledged(draft.provider.strip()):
            self._set_state(
                test_state=TEST_FAILED,
                message=Message("ai_external_acknowledgment_prompt"),
            )
            return False
        # D6-03：未保存草稿新填的待测密钥为临时凭据，测试结束（成功/失败/取消）即清理
        temporary_credential = bool((draft.credential_api_key or "").strip())
        operation_id = str(uuid.uuid4())
        op_generation = self._draft_generation
        op_edit_revision = self._draft_edit_revision
        self._active_test_operation_id = operation_id
        self._set_state(test_state=TEST_RUNNING, validation_errors=(), message=Message("model_connection_test_running"))

        def result_is_current() -> bool:
            return (
                self._active_test_operation_id == operation_id
                and self._draft_generation == op_generation
                and self._draft_edit_revision == op_edit_revision
            )

        try:
            # 新填凭据参与测试（临时版本化 keyring 项——适配器唯一认可的凭据通道，
            # R10 认可存储；测试不提交配置，结束即经服务幂等清除，见 finally）；
            # 留空保持已存凭据，显式清除则无凭据执行
            credential_ref, credential_version = await self._resolve_credential(
                draft, operation_id, temporary=temporary_credential
            )
            connection_payload = self._draft_to_connection_payload(draft, credential_ref, credential_version)
            ctx = await self._service.begin_synthetic_test(
                connection_payload, task_id=_TEST_TASK_ID, credential_version=credential_version
            )
            target_fingerprint = self._target_fingerprint(draft)
            consent = self._service.create_synthetic_test_consent(
                ctx, target_fingerprint=target_fingerprint, deadline=self._deadline()
            )
            # 一次性消费：绑定目标 + 草稿（全 payload 指纹含凭据）；重放 / 换目标 /
            # 换草稿即拒。create 与消费之间无 await，出示事实即登记事实（无漂移窗口）。
            self._service.consume_synthetic_test_consent(
                consent, draft_connection=connection_payload, target_fingerprint=target_fingerprint
            )
            adapter = self._synthetic_adapters.get(connection_payload["adapter_kind"])
            if adapter is None:
                raise LookupError(f"no synthetic adapter for kind {connection_payload['adapter_kind']!r}")
            resolved_connection = self._resolved_test_connection(connection_payload)
            request = InferenceRequest(
                scenario_id=_TEST_SCENARIO_ID,
                task_id=ctx.task_id,
                invocation_id=ctx.invocation_id,
                payload=dict(
                    _TEST_PROBE_PAYLOADS.get(connection_payload["adapter_kind"], {})
                ),  # 固定合成探针（无用户正文）
                deadline=consent.deadline,
            )
            # D6-03：为本次合成测试签发一次性外发确认许可——绑定唯一 attempt /
            # invocation（服务生成的测试 invocation_id）、连接 / provider / 模型 /
            # 规范化目标与短 TTL；适配器出站前现场复查用户确认，禁止跨测试复用。
            attempt_context = AttemptContext(
                owner_session_id=f"synthetic-test:{ctx.test_operation_id}",
                owner_epoch=0,
                invocation_id=ctx.invocation_id,
                attempt_id=uuid.uuid4().hex,
            )
            if requires_egress:
                attempt_context = replace(
                    attempt_context,
                    egress_permit=bind_egress_ack_permit(
                        attempt_context=attempt_context,
                        resolved_connection=resolved_connection,
                        now=asyncio.get_running_loop().time(),
                        deadline=consent.deadline,
                        ttl_seconds=min(_TEST_TIMEOUT_S, EGRESS_ACK_PERMIT_TTL_S),
                    ),
                )
            started = asyncio.get_running_loop().time()
            response = await adapter.invoke(
                request,
                resolved_connection,
                consent.deadline,
                attempt_context,
            )
            # 统一协议校验：单次测试消费 AdapterResponse 本体（无业务输出契约，
            # 不复现校验器返回类型与消费者读取字段的错位——F15）
            succeeded = isinstance(response, AdapterResponse)
            if not result_is_current():
                # 旧测试迟到：草稿 / 测试已换代，结果不再对应当前配置，不写 state
                return False
            if succeeded:
                usage = response.usage
                draft_now = self._state.draft
                message = Message(
                    "model_connection_test_success",
                    {
                        "latency_ms": int((asyncio.get_running_loop().time() - started) * 1000),
                        # 供应商回写实际模型名（网关别名 / 快照路由）；缺失回退声明模型
                        "actual_model": response.actual_model or draft_now.model.strip() or "-",
                        "input_tokens": usage.input_total_tokens if usage is not None else "-",
                        "output_tokens": usage.output_tokens if usage is not None else "-",
                        **self._capability_preview_params(draft_now),
                    },
                )
            else:
                message = Message("model_connection_test_failed")
            self._set_state(test_state=TEST_SUCCESS if succeeded else TEST_FAILED, message=message)
            return succeeded
        except asyncio.CancelledError:
            # R2：取消必须传播。MC-04：取消也是本次测试的终态——身份仍归属本操作时
            # 复位 idle 并清空消息，使同一草稿可再次测试（不标记失败、不伪造错误消息，
            # R21）；身份已被后继测试 B 接管时不改写 B 的 running 状态
            if result_is_current():
                self._set_state(test_state=TEST_IDLE, message=None)
            raise
        except Exception as ex:
            logger.error(
                "[ModelConnectionsVM] synthetic test failed: %s",
                DataSanitizer.sanitize_error(ex),
                exc_info=True,
            )
            if not result_is_current():
                return False
            self._set_state(
                test_state=TEST_FAILED,
                message=get_error_message_key(classify_error(ex, context="llm")),
            )
            return False
        finally:
            # 只释放自己的身份，不得清掉后继测试 B 的登记（B 已接管槽位）
            self._release_active_test_identity(operation_id)
            if temporary_credential:
                # D6-03：无论成功 / 失败 / 取消都幂等清除临时 keyring 项（服务等待
                # 在途写入完成后删除，覆盖取消后迟到写入的孤儿密钥竞态）
                await self._discard_temporary_credential(operation_id)

    async def _discard_temporary_credential(self, operation_id: str) -> None:
        """清理单次测试临时凭据（失败仅降级，不改变测试终态；R2 取消传播）。"""
        try:
            await self._service.discard_prepared_credential(operation_id)
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.warning(
                "[ModelConnectionsVM] discard temporary credential failed: %s",
                DataSanitizer.sanitize_error(ex),
            )

    def _release_active_test_identity(self, operation_id: str) -> None:
        """释放单次测试身份（MC-03）：仅当槽位仍归属本操作时清空。"""
        if self._active_test_operation_id == operation_id:
            self._active_test_operation_id = None

    @staticmethod
    def _deadline() -> float:
        return asyncio.get_running_loop().time() + _TEST_TIMEOUT_S

    @staticmethod
    def _target_fingerprint(draft: ModelConnectionDraft) -> str:
        return model_management_payload_fingerprint(
            {
                "adapter_kind": draft.adapter_kind,
                "provider": draft.provider.strip(),
                "model": draft.model.strip(),
                "api_base": draft.api_base.strip(),
            }
        )

    @staticmethod
    def _capability_preview_params(draft: ModelConnectionDraft) -> dict[str, str]:
        """静态能力预览（声明值，非实测）：产出 i18n key 参数，由 View 按 locale 翻译。"""
        thinking_on = bool(draft.thinking_effort.strip()) or draft.thinking_summary.strip().lower() in (
            "true",
            "1",
            "on",
        )
        vision = draft.supports_image_input.strip().lower()
        vision_key = (
            "model_connection_option_on"
            if vision in ("true", "1", "on")
            else "model_connection_option_off"
            if vision in ("false", "0", "off")
            else "model_connection_option_unset"
        )
        return {
            "thinking_key": "model_connection_option_on" if thinking_on else "model_connection_option_off",
            "vision_key": vision_key,
        }

    @staticmethod
    def _resolved_test_connection(payload: Mapping[str, Any]) -> ResolvedConnection:
        """草稿连接 payload → ResolvedConnection（测试直连适配器，不经业务候选循环）。

        payload 由本 VM 刚构建、形状已知，直接构造而非复用业务解析器的宽松容错。
        """
        kind = str(payload.get("adapter_kind", ""))
        if kind not in _ADAPTER_KINDS:
            raise ValueError(f"unsupported adapter kind: {kind!r}")
        return ResolvedConnection(
            connection_id=str(payload.get("connection_id", "")),
            connection_revision=max(1, int(payload.get("connection_revision") or 1)),
            adapter_kind=cast("Literal['litellm_chat', 'gguf_chat', 'gguf_sentiment']", kind),
            provider=str(payload.get("provider") or ""),
            model=str(payload.get("model") or ""),
            api_base=payload.get("api_base") or None,
            adapter_options=MappingProxyType(dict(payload.get("adapter_options") or {})),
            context_window=payload.get("context_window"),
            concurrency_limit=int(payload.get("concurrency_limit") or 1),
            credential_ref=payload.get("credential_ref"),
            credential_version=payload.get("credential_version"),
        )

    # ------------------------------------------------------------------
    # 外发授权摘要查询（§4.3：设置与向导「场景检查区」共用，组件不触私有成员）
    # ------------------------------------------------------------------

    def connection_target(self, connection_id: str) -> str | None:
        """连接的规范化外发目标（§4.3）。

        ``None`` 是诚实表示（R21），两种语义由 :meth:`connection_requires_egress`
        区分：本地适配器（gguf，无 ``api_base``）不外发，合法不渲染授权操作；
        egress 适配器 ``api_base`` 空 / 非法时目标非法，摘要须显式标注而非伪装为
        本地（R07/T2）。连接不存在同样返回 ``None``（臆造目标即伪造授权身份）。
        """
        raw = next((c for c in self._raw_connections if str(c.get("connection_id")) == connection_id), None)
        if raw is None:
            return None
        return normalize_egress_target(raw.get("api_base"))

    def connection_requires_egress(self, connection_id: str) -> bool:
        """连接的 adapter_kind 是否产生网络外发（core 正本 ``adapter_kind_requires_egress``）。

        fail-closed：连接不存在（未知身份）或 adapter_kind 未登记本地豁免清单
        一律 ``True``；本地 kind（``gguf_*``）``False``。授权摘要据此区分「合法
        本地（不外发）」与「egress kind 目标非法」，空目标不得一律伪装为本地
        （R07/T2，R21）。按当前快照连接即时计算，adapter_kind / connection_target
        变更后重渲染即联动。
        """
        raw = next((c for c in self._raw_connections if str(c.get("connection_id")) == connection_id), None)
        if raw is None:
            return True
        return adapter_kind_requires_egress(str(raw.get("adapter_kind", "")))

    def grants_for(self, connection_id: str, purpose: str) -> tuple[Mapping[str, Any], ...]:
        """该连接在指定用途下当前有效的 grant（未撤销），供授权摘要展示（§4.3）。

        按「当前规范化外发目标 + 当前授权范围世代（scope_version）」双条件筛选
        （R07/T2），与运行链路授权匹配同构（authorize_attempt 严格匹配
        ``target_fingerprint`` 与 ``scope_version``）：不属于当前目标或旧世代的
        grant 不展示。无有效规范化目标（本地 / 目标非法）返回空 tuple——诚实表示
        「无有效授权」，不伪装（R21）。
        """
        current_target = self.connection_target(connection_id)
        if current_target is None:
            return ()
        return tuple(
            g
            for g in self._raw_grants
            if str(g.get("connection_id")) == connection_id
            and g.get("purpose") == purpose
            and g.get("target_fingerprint") == current_target
            and g.get("scope_version") == self._security_scope_version
            and not g.get("revoked_at")
        )

    # ------------------------------------------------------------------
    # 向导原子提交的公开入口（§11.6：宿主不得触达 VM 私有成员）
    # ------------------------------------------------------------------

    def validate_draft(self) -> tuple[str, ...]:
        """当前连接草稿的静态校验结果（公开，供向导子步骤校验；不要求联网）。"""
        return self._validate_draft()

    async def draft_connection_entry(self, operation_id: str) -> dict[str, Any] | None:
        """把当前草稿转为连接 payload（含凭据解析与单调 ``connection_revision``）。

        Returns:
            ``None`` 表示草稿名称为空（本阶段无连接变更）；否则完整的连接 payload。
        """
        draft = self._state.draft
        if not draft.name.strip():
            return None
        credential_ref, credential_version = await self._resolve_credential(draft, operation_id)
        entry = self._draft_to_connection_payload(draft, credential_ref, credential_version)
        entry["connection_revision"] = self._next_connection_revision(entry)
        return entry

    def merged_connections(self, entry: Mapping[str, Any] | None) -> list[dict[str, Any]]:
        """已提交连接与草稿 entry 的合并列表（同 id 覆盖、否则追加；§11.6）。"""
        merged = [dict(c) for c in self._raw_connections]
        if entry is None:
            return merged
        connection_id = str(entry.get("connection_id", ""))
        for index, existing in enumerate(merged):
            if str(existing.get("connection_id")) == connection_id:
                merged[index] = dict(entry)
                return merged
        merged.append(dict(entry))
        return merged

    def wizard_draft_option(self) -> dict[str, Any] | None:
        """当前草稿的候选选择器注入形态（F13，纯内存无 IO）。

        草稿名称为空 → ``None``（本子步骤无可注入连接）；``capabilities`` 留空
        （草稿未经验证，选择器按 unknown 展示，不臆造支持态）。``connection_id``
        与 ``draft_connection_entry`` 同源（草稿稳定 id），注入后被引用的候选在
        提交时不会悬空。
        """
        draft = self._state.draft
        if not draft.name.strip():
            return None
        payload = self._draft_to_connection_payload(draft, None, None)
        return {
            "connection_id": str(payload["connection_id"]),
            "name": str(payload["name"]),
            "adapter_kind": str(payload["adapter_kind"]),
            "provider": str(payload["provider"]),
            "model": str(payload["model"]),
            "enabled": bool(payload["enabled"]),
            "billing": payload["billing"],
            "connection_revision": int(payload["connection_revision"]),
        }

    # ------------------------------------------------------------------
    # 外发授权命令（安全子域，§4.3）
    # ------------------------------------------------------------------

    async def grant_egress(
        self,
        connection_id: str,
        target_fingerprint: str,
        purpose: str,
        scope_version: int | None = None,
    ) -> bool:
        """目标级外发授权（§4.3）。

        F23-001：``scope_version`` 缺省取当前快照的 ``security_scope_version``
        （与 ``grants_for`` / ``authorize_attempt`` 同一世代口径），不再硬编码 1——
        否则新世代（scope>1）下签发的 grant 既不在摘要中展示、也无法在逐次许可
        匹配，合法授权形同未授予（R21）。
        """
        effective_scope_version = self._security_scope_version if scope_version is None else scope_version
        operation_id = str(uuid.uuid4())
        self._track_inflight_cancellable()  # F40：授权请求发起前可安全取消
        try:
            self._mark_inflight_committing()
            outcome = await self._service.grant_egress(
                connection_id,
                target_fingerprint,
                purpose,
                effective_scope_version,
                self._state.config_revision,
                operation_id,
            )
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.error(
                "[ModelConnectionsVM] grant egress failed: %s",
                DataSanitizer.sanitize_error(ex),
                exc_info=True,
            )
            self._set_state(message=Message("model_connection_egress_failed"))
            return False
        return await self._absorb_egress_outcome(outcome, operation_id)

    async def revoke_egress(self, grant_id: str) -> bool:
        operation_id = str(uuid.uuid4())
        self._track_inflight_cancellable()  # F40：撤销请求发起前可安全取消
        try:
            self._mark_inflight_committing()
            outcome = await self._service.revoke_egress(grant_id, self._state.config_revision, operation_id)
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.error(
                "[ModelConnectionsVM] revoke egress failed: %s",
                DataSanitizer.sanitize_error(ex),
                exc_info=True,
            )
            self._set_state(message=Message("model_connection_egress_failed"))
            return False
        return await self._absorb_egress_outcome(outcome, operation_id)

    async def _absorb_egress_outcome(self, outcome: ConfigurationSaveOutcome, operation_id: str) -> bool:
        if outcome.status == "committed":
            await self._safe_refresh_snapshot()
            self._set_state(message=Message("model_connection_egress_updated"))
            return True
        if outcome.status == "commit_unknown":
            # F31：共享回执身份槽位同步登记草稿代与操作种类（安全命令的提交不代表草稿已保存），
            # 供 resolve 门控校验
            self._pending_operation_id = operation_id
            self._pending_operation_generation = self._draft_generation
            self._pending_operation_edit_revision = self._draft_edit_revision
            self._pending_operation_kind = "egress"
            self._set_state(
                save_state=SAVE_COMMIT_UNKNOWN,
                commit_unknown_pending=True,
                message=Message("model_connection_save_commit_unknown"),
            )
            return False
        self._set_state(message=Message("model_connection_egress_failed"))
        return False

    # ------------------------------------------------------------------
    # 已保存连接能力实测（P1-2b：stream + tools → CAS 写回 capabilities）
    # ------------------------------------------------------------------

    async def validate_capabilities(self) -> bool:
        """对已保存且无未保存修改的连接做 stream + tools 真实探针并写回证据。

        §11.3 / F15：未保存草稿测试绝不写盘；本命令只作用于已提交连接且要求
        ``dirty == False``。探针使用已提交连接（既有凭据），经同一外发确认许可
        （SEC-01；未确认即诚实失败、零外发）。通过后以新鲜快照为 CAS 基线写回
        ``capabilities["stream"]`` / ``capabilities["tools"]``
        （``source="validation"``、``connection_revision=`` 已提交修订）与
        ``last_validation``；``_REVISION_FINGERPRINT_FIELDS`` 不含 capabilities，
        ``connection_revision`` 不因此漂移，直接解锁 ``ToolOutput(LeafResearchReport)``。

        F-13 降级探针：首次 ``stream+tools`` 探针被供应商以「请求参数不被接受」
        拒绝（``provider_params_rejected`` / ``bad_request``）时，在同一 deadline
        预算内追加一次无 tools 的纯流式探针——成功则写回
        ``stream=supported`` + ``tools=unsupported`` 并提示用户（不适用于需要
        工具的 Agent 场景）；其余失败（网络 / 超时 / 认证等）仍整体失败且不写回。

        S5-2：严格结构化输出（``json_schema``）证据来自 litellm 官方目录的零外发
        静态查询（``supports_json_schema``），写回独立的 ``capabilities["json_schema"]``
        并标记 ``source="catalog"``，与本次实测得到的 ``source="validation"`` 区分；
        目录无法判定（未知）时不写回、不伪造（R21）。
        """
        if self._state.capability_validating:
            return False
        connection_id = self._state.selected_connection_id
        if not connection_id or self._state.dirty:
            self._set_state(message=Message("model_connection_validation_requires_saved"))
            return False
        self._track_inflight_cancellable()
        # F-13：在首个 await 之前置位在途标记（同步段内原子）——并发 / 重复点击
        # 不会各自外发一次探针；所有返回路径经 finally 复位。
        self._set_state(capability_validating=True)
        try:
            try:
                snapshot = await self._service.get_snapshot()
            except asyncio.CancelledError:
                raise  # R2
            except Exception as ex:
                logger.warning(
                    "[ModelConnectionsVM] capability validation snapshot failed: %s",
                    DataSanitizer.sanitize_error(ex),
                )
                self._set_state(message=get_error_message_key(classify_error(ex, context="llm")))
                return False
            raw = next((c for c in snapshot.connections if str(c.get("connection_id")) == connection_id), None)
            if raw is None or str(raw.get("adapter_kind")) != ADAPTER_LITELLM:
                self._set_state(message=Message("model_connection_validation_unsupported"))
                return False
            adapter = self._synthetic_adapters.get(ADAPTER_LITELLM) if self._synthetic_adapters else None
            invoke_chat_obj = getattr(adapter, "invoke_chat", None)
            if not callable(invoke_chat_obj):
                self._set_state(message=Message("model_connection_validation_unsupported"))
                return False
            invoke_chat = cast("Callable[..., Awaitable[Any]]", invoke_chat_obj)
            provider = str(raw.get("provider") or "")
            if adapter_kind_requires_egress(ADAPTER_LITELLM) and not self._service.is_egress_acknowledged(provider):
                self._set_state(message=Message("ai_external_acknowledgment_prompt"))
                return False

            self._set_state(message=Message("model_connection_validation_running"))
            request = ChatTurnRequest(
                model_call_id=str(uuid.uuid4()),
                messages=(ChatMessage(role="user", content_parts=(TextContentPart(text=_TEST_PROBE_PROMPT),)),),
                instructions=(),
                # 极简工具 schema：只验证供应商接受 tools 且流式回合完整，不要求实际调用
                tools=(
                    FunctionToolSpec(
                        name="qtrading_probe",
                        description="Connectivity probe; no side effects.",
                        json_schema={"type": "object", "properties": {}, "additionalProperties": False},
                        schema_version="1",
                    ),
                ),
                output_schema=None,
                frozen_params={},
                max_output_tokens=128,
                deadline=self._deadline(),
                tool_choice="auto",
            )
            resolved_connection = self._resolved_test_connection(raw)
            try:
                response, latency_ms = await self._invoke_capability_probe(
                    invoke_chat, request, resolved_connection, connection_id
                )
                tools_supported = True
            except asyncio.CancelledError:
                raise  # R2
            except Exception as ex:
                if not _is_provider_params_rejection(ex):
                    raise
                # F-13：工具不支持不得连带否定流式能力；追加纯 stream 探针（复用
                # 同一 deadline 预算，总外发次数上限 2，不重试同一请求）。
                logger.info("[ModelConnectionsVM] tools probe rejected by provider params; retrying stream-only probe")
                stream_only_request = replace(
                    request,
                    model_call_id=str(uuid.uuid4()),
                    tools=(),
                    tool_choice=None,
                )
                response, latency_ms = await self._invoke_capability_probe(
                    invoke_chat, stream_only_request, resolved_connection, connection_id
                )
                tools_supported = False
            if getattr(response, "transport_state", "unknown") != "ok":
                self._set_state(message=Message("model_connection_validation_incomplete"))
                return False
            # S5-2：严格结构化输出（json_schema）静态能力证据。零外发、零计费，只查
            # litellm 官方目录；目录不可判定 → 不写回（R21）。惰性 import 可能耗时，
            # 经 CPU 线程池执行（R16）；查询失败只降级为「未知」，不影响本次实测结果。
            try:
                json_schema_support = await ThreadPoolManager().run_async(
                    TaskType.CPU, supports_json_schema, provider, str(raw.get("model") or "")
                )
            except asyncio.CancelledError:
                raise  # R2
            except Exception as ex:
                logger.debug(
                    "[ModelConnectionsVM] json_schema catalog probe failed: %s",
                    DataSanitizer.sanitize_error(ex),
                )
                json_schema_support = None
            usage = response.usage if response.usage_observed else None
            revision = max(1, int(raw.get("connection_revision") or 1))
            checked_at = datetime.now(UTC).isoformat()
            evidence = {
                "support": "supported",
                "source": "validation",
                "connection_revision": revision,
                "checked_at": checked_at,
            }
            capabilities = {
                str(key): dict(value) if isinstance(value, Mapping) else value
                for key, value in (raw.get("capabilities") or {}).items()
            }
            capabilities["stream"] = dict(evidence)
            capabilities["tools"] = {**evidence, "support": "supported" if tools_supported else "unsupported"}
            if json_schema_support is not None:
                capabilities["json_schema"] = {
                    **evidence,
                    "source": "catalog",
                    "support": "supported" if json_schema_support else "unsupported",
                }
            last_validation = {
                "checked_at": checked_at,
                "probe": "stream+tools" if tools_supported else "stream",
                "connection_revision": revision,
                "actual_model": response.actual_model,
                "latency_ms": latency_ms,
                "input_tokens": usage.input_total_tokens if usage is not None else None,
                "output_tokens": usage.output_tokens if usage is not None else None,
            }
            updated = {**dict(raw), "capabilities": capabilities, "last_validation": last_validation}
            payload = {
                "schema_version": 1,
                "config_revision": snapshot.config_revision,
                "connections": [
                    updated if str(c.get("connection_id")) == connection_id else dict(c) for c in snapshot.connections
                ],
                "scenario_routes": [dict(r) for r in snapshot.scenario_routes],
                "usage_policy": dict(snapshot.usage_policy),
            }
            outcome = await self._service.save_draft(payload, snapshot.config_revision, str(uuid.uuid4()))
            if outcome.status != "committed":
                self._set_state(message=Message("model_connection_validation_conflict"))
                return False
            await self._refresh_snapshot()
            message_key = (
                "model_connection_validation_success" if tools_supported else "model_connection_validation_partial"
            )
            self._set_state(
                message=Message(
                    message_key,
                    {
                        "latency_ms": latency_ms,
                        "actual_model": response.actual_model or str(raw.get("model") or "-"),
                    },
                )
            )
            return True
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.warning(
                "[ModelConnectionsVM] capability validation failed: %s",
                DataSanitizer.sanitize_error(ex),
            )
            self._set_state(message=get_error_message_key(classify_error(ex, context="llm")))
            return False
        finally:
            self._set_state(capability_validating=False)

    @staticmethod
    async def _invoke_capability_probe(
        invoke_chat: Callable[..., Awaitable[Any]],
        request: ChatTurnRequest,
        resolved_connection: ResolvedConnection,
        connection_id: str,
    ) -> tuple[Any, int]:
        """执行一次能力探针并返回 ``(response, latency_ms)``（F-13：最多两次）。

        每次探针使用独立 attempt / invocation 身份与外发许可，deadline 由调用方
        预先写入 ``request``（降级探针复用同一预算，总外发次数上限 2）。
        """
        attempt_context = AttemptContext(
            owner_session_id=f"capability-validation:{connection_id}",
            owner_epoch=0,
            invocation_id=str(uuid.uuid4()),
            attempt_id=uuid.uuid4().hex,
        )
        attempt_context = replace(
            attempt_context,
            egress_permit=bind_egress_ack_permit(
                attempt_context=attempt_context,
                resolved_connection=resolved_connection,
                now=asyncio.get_running_loop().time(),
                deadline=request.deadline,
                ttl_seconds=min(_TEST_TIMEOUT_S, EGRESS_ACK_PERMIT_TTL_S),
            ),
        )
        started = asyncio.get_running_loop().time()
        response = await invoke_chat(
            request,
            resolved_connection,
            request.deadline,
            attempt_context,
            stream=True,
        )
        return response, int((asyncio.get_running_loop().time() - started) * 1000)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def dispose(self) -> None:
        """清理敏感草稿（凭据 / gguf 路径不残留内存），随后执行可观察协议关闭。

        F40：基类 dispose 会取消 cancellable 在途任务（单次测试 / 加载 / 凭据准备），
        committing 任务（已进入提交的保存 / 授权）放行自然完成——取消后宣称未提交
        会掩盖线程池写最终落库的事实；回执恢复（commit_unknown）已清，恢复线索以
        磁盘 SSOT 为准，下次进入页面 load() 重读。
        """
        self._state = replace(
            self._state,
            draft=ModelConnectionDraft(),
            editor_open=False,
            selected_connection_id=None,
            commit_unknown_pending=False,
            test_state=TEST_IDLE,
        )
        # MC-03：在途测试结果不得在卸载后写入 / 通知
        self._active_test_operation_id = None
        self._pending_operation_id = None
        self._pending_operation_generation = None
        self._pending_operation_edit_revision = None
        self._pending_operation_kind = None
        super().dispose()
