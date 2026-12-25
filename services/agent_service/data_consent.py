"""叶执行前的资料许可申请生产者（F-06-2b）。

职责：叶执行装配发现「无有效资料许可」时，按冻结执行事实创建一条 **pending**
``data_consent`` 决定（主派发连接 + 已配置会诊连接），让用户在既有「待处理决定」
界面审批；本次执行零模型外发、以稳定码 ``data_consent_required`` 可重试失败。

事实来源（全部 fail-closed，不伪造、不默认授权）：

- 归属/会话：``AgentDao.read_leaf_dispatch_facts``（DB 权威值）；
- 资料来源：冻结 manifest 节点的 ``source_refs``，经
  ``AgentDao.read_data_consent_source_items`` 读取已准备表示；
- 连接事实：派发冻结快照 ``ExecutionSnapshot.routes`` 的候选证据 +
  :class:`~services.model_configuration_service.ModelConfigurationService` 新鲜快照
  （``connection_revision`` / ``security_revision`` / ``credential_version`` /
  规范化外发目标 / 用途 / 范围版本），冻结与新鲜不一致即拒绝（瞬态，可重试）；
- 有效期：pending 只落有界期限（30 分钟，覆盖审批 + 重试派发窗口），批准不延长。

幂等：同一 execution/round/node 已有 pending（未过期）或 approved（未过期）决定时
直接复用，不新建行；撤销/过期/期限不可核验后按既有决定身份确定性派生新决定 ID
（新决定独立起版，revision 从 1 起）。并发双创建以确定性 consent ID + 命令键收敛，
冲突后回读胜者（须经「可操作且覆盖本次冻结派发」复核，否则重抛原冲突异常）；
不引入任何绕过审批的放行路径。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from dbos import DBOS

from core.agent_types import (
    DATA_CONSENT_ROLE_ADVISOR,
    AgentErrorCode,
    AgentServiceError,
    CommandRef,
    ConnectionAuthorizationRef,
    DataConsentBinding,
    DataConsentCommand,
    DataConsentConnectionAuthorization,
    DataConsentSourceItem,
    DataConsentState,
    SourceVersionRef,
    data_consent_source_scope_digest,
    local_target_fingerprint,
    sha256_hex,
    stable_id,
)
from core.model_management_types import (
    ExecutionSnapshot,
    adapter_kind_requires_egress,
    normalize_egress_target,
)
from services.agent_service.answer_events import resolve_native_answer_event
from services.agent_service.workflows import LeafExecutionContext, leaf_workflow_id

logger = logging.getLogger(__name__)

#: pending 资料申请的有效期（决定只落 pending 且有界；批准不延长、不跨执行迁移）。
#: 覆盖「用户审批 + 既有重试新轮派发」的完整交互窗口；到期后按语义重新申请。
# NOTE(lazy): 资料许可申请期限取模块常量 30 分钟. ceiling: 未接入配置项或轮次时限联动. upgrade: 设计正本或配置项给出权威期限来源时改为读取。
DATA_CONSENT_PENDING_TTL: Final[timedelta] = timedelta(minutes=30)

#: 资料许可缺失的可识别、可重试失败码（与执行器零外发原因码同值）。
LEAF_DATA_CONSENT_REQUIRED: Final[str] = "data_consent_required"

#: 申请命令的来源模块（审计身份，不是批准主体）。
DATA_CONSENT_SOURCE_MODULE: Final[str] = "agent.leaf_runtime"

#: 允许发起 Agent 会话的资料连接适配器（其余 kind 无法承载叶对话，直接失败）。
_CHAT_ADAPTER_KINDS: Final[frozenset[str]] = frozenset({"litellm_chat", "gguf_chat"})


@dataclass(frozen=True, slots=True)
class ConnectionFacts:
    """单条实际外发连接的权威核权事实（申请与逐次核权共用同一组字段）。"""

    connection_id: str
    connection_revision: int
    security_revision: int
    credential_version: str | None
    target_fingerprint: str
    purpose: str
    adapter_kind: str

    @property
    def requires_egress_grant(self) -> bool:
        return adapter_kind_requires_egress(self.adapter_kind)


#: 连接事实解析端口：给定用户域、冻结快照与候选证据，返回权威连接事实；
#: 无法证明（连接缺失/已改版/无目标）返回 ``None`` 或抛错，调用方零许可。
ConnectionFactsResolver = Callable[[str, ExecutionSnapshot, Mapping[str, Any]], Awaitable[ConnectionFacts | None]]


def _new_config_service() -> Any:
    """``ModelConfigurationService`` 构造点（测试 monkeypatch 锚，与分派同口径）。"""

    from services.model_configuration_service import ModelConfigurationService

    return ModelConfigurationService()


def _require_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"data consent connection fact '{name}' must be non-empty text")
    return value


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"data consent connection fact '{name}' must be a positive int")
    return value


def _frozen_connection(snapshot: ExecutionSnapshot, connection_id: str) -> Mapping[str, Any] | None:
    for entry in snapshot.connections:
        if isinstance(entry, Mapping) and str(entry.get("connection_id")) == connection_id:
            return entry
    return None


async def resolve_connection_facts(
    user_scope: str, snapshot: ExecutionSnapshot, candidate: Mapping[str, Any]
) -> ConnectionFacts | None:
    """生产默认连接事实解析：冻结候选 + 新鲜配置快照交叉核对。

    仅当新鲜快照证明该连接仍存在、启用、与派发冻结版本/凭据一致，且目标可由
    权威算法复算时返回事实；任一项不成立返回 ``None``（调用方整体 fail-closed，
    不生成半套许可，不以默认值放行）。
    """

    connection_id = _require_text(candidate.get("connection_id"), "connection_id")
    frozen = _frozen_connection(snapshot, connection_id)
    if frozen is None:
        return None
    mm = await _new_config_service().get_snapshot()
    entry = next(
        (
            item
            for item in mm.connections
            if isinstance(item, Mapping) and str(item.get("connection_id")) == connection_id
        ),
        None,
    )
    if entry is None or not bool(entry.get("enabled", True)):
        return None
    adapter_kind = _require_text(entry.get("adapter_kind"), "adapter_kind")
    if adapter_kind not in _CHAT_ADAPTER_KINDS:
        return None
    connection_revision = _positive_int(entry.get("connection_revision"), "connection_revision")
    # 派发冻结证据必须与新鲜快照同版：同 ID 版本切换瞬间属瞬态，拒绝而非换连接。
    if _positive_int(frozen.get("connection_revision"), "frozen_connection_revision") != connection_revision:
        return None
    credential_version = entry.get("credential_version")
    if credential_version is not None:
        credential_version = _require_text(credential_version, "credential_version")
    if frozen.get("credential_version") != credential_version:
        return None
    if str(frozen.get("adapter_kind")) != adapter_kind:
        return None
    if int(mm.security_scope_version) != int(snapshot.security_scope_version):
        # 授权范围版本已变化：冻结申请不能代表当前授权域，交回调用方重试。
        return None
    purpose = _require_text(candidate.get("purpose"), "purpose")
    if adapter_kind_requires_egress(adapter_kind):
        fingerprint = normalize_egress_target(entry.get("api_base"))
        if not fingerprint:
            return None
        frozen_fingerprint = candidate.get("target_fingerprint")
        if frozen_fingerprint is not None and str(frozen_fingerprint) != fingerprint:
            return None
    else:
        # M21：设备内目标由 owner 按冻结连接重算，不信任自报字符串。
        fingerprint = local_target_fingerprint(user_scope, connection_id, connection_revision, adapter_kind)
        frozen_fingerprint = candidate.get("target_fingerprint")
        if frozen_fingerprint is not None and str(frozen_fingerprint) != fingerprint:
            return None
    return ConnectionFacts(
        connection_id=connection_id,
        connection_revision=connection_revision,
        security_revision=int(mm.security_revision),
        credential_version=credential_version,
        target_fingerprint=fingerprint,
        purpose=purpose,
        adapter_kind=adapter_kind,
    )


def _route(snapshot: ExecutionSnapshot, scenario_id: str) -> Mapping[str, Any] | None:
    for item in snapshot.routes:
        if isinstance(item, Mapping) and item.get("scenario_id") == scenario_id:
            return item
    return None


def _advisor_evidence(route: Mapping[str, Any], advisor_connection_id: str) -> Mapping[str, Any] | None:
    candidates = route.get("candidates") or ()
    for candidate in candidates:
        if isinstance(candidate, Mapping) and str(candidate.get("connection_id")) == advisor_connection_id:
            return candidate
    evidence = route.get("advisor_candidate")
    if isinstance(evidence, Mapping) and str(evidence.get("connection_id")) == advisor_connection_id:
        return evidence
    return None


def _advisor_covers_dispatch(
    route: Mapping[str, Any],
    *,
    snapshot: ExecutionSnapshot,
    approved: Mapping[str, Any] | None,
) -> bool:
    """会诊连接批准是否仍覆盖本次冻结派发（六项事实逐项核对，漂移/缺证据即 ``False``）。

    ``approved`` 为批准侧记录的会诊连接字段（``None`` = 无会诊条目）；路由未声明会诊
    连接时无需核对。路由声明了会诊但冻结候选不可证、冻结连接条目缺失，或
    ``connection_id`` / ``purpose`` / ``scope_version`` / ``target_fingerprint`` /
    ``connection_revision`` / ``credential_version`` 任一项分叉，一律返回 ``False``——
    不因 ``connection_id`` 未变就复用旧批准（改目标/改版本/轮换凭据后旧批准必须失效）。
    冻结条目未记录版本/凭据时按主连接同口径跳过该项（证据缺失不等于「未变化」，
    但保持与既有主连接判定一致，不额外收紧早期快照形态）。
    """

    advisor_connection_id = route.get("advisor_connection_id")
    if not isinstance(advisor_connection_id, str) or not advisor_connection_id:
        return True
    if approved is None or approved.get("connection_id") != advisor_connection_id:
        return False
    evidence = _advisor_evidence(route, advisor_connection_id)
    if evidence is None:
        return False
    if str(evidence.get("purpose")) != approved.get("purpose"):
        return False
    if approved.get("scope_version") != int(snapshot.security_scope_version):
        return False
    frozen_target = evidence.get("target_fingerprint")
    if frozen_target is not None and str(frozen_target) != approved.get("target_fingerprint"):
        return False
    frozen = _frozen_connection(snapshot, advisor_connection_id)
    if frozen is None:
        return False
    revision = frozen.get("connection_revision")
    if isinstance(revision, int) and not isinstance(revision, bool) and revision != approved.get("connection_revision"):
        return False
    # 凭据版本按主连接同口径核对：冻结条目记录了才比对（未记录不等于「未轮换」，
    # 但与既有主连接语义保持一致，避免对早期快照形态误拒合法许可）。
    return "credential_version" not in frozen or frozen.get("credential_version") == approved.get("credential_version")


def _wire_moment(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_wire_moment(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def is_data_consent_usable(binding: DataConsentBinding, moment: datetime) -> bool:
    """绑定在 ``moment`` 是否可直接用于外发核权（pending 不构成「已批准」）。

    - ``pending``：仅表示「可操作且未过期」（申请/复用判定），执行器仍会以
      ``state_not_approved`` 拒绝，**不得**作为有效许可派发；
    - ``approved``：必须带可核验且未过期的期限（期限未核定的批准会被执行器以
      ``expiry_unverified`` 拒绝）；
    - ``revoked`` / ``expired`` 终态一律不可用。
    """

    expires_at = _parse_wire_moment(binding.expires_at)
    if binding.state is DataConsentState.PENDING:
        return expires_at is None or expires_at > moment
    if binding.state is DataConsentState.APPROVED:
        return expires_at is not None and expires_at > moment
    return False


def _source_identity(item: DataConsentSourceItem) -> tuple[str, str, str, str]:
    return (item.source_kind.value, item.source_id, item.source_version, item.source_digest)


def consent_covers_dispatch(
    binding: DataConsentBinding,
    *,
    snapshot: ExecutionSnapshot,
    source_refs: Sequence[SourceVersionRef],
    scenario_id: str,
) -> bool:
    """既有许可是否仍覆盖本次冻结派发（事实逐项核对，drift 即视为无许可）。

    复用批准前必须证明「同一主连接 / 同一用途 / 同一范围版本 / 同一外发目标 /
    同一连接版本与凭据 / 同一会诊连接（含其用途/范围/目标/版本/凭据）/ 同一资料
    集合」；任一项分叉即返回 ``False``，由申请生产者按当前事实重新取批准——不回退
    旧批准、不默认放行。
    """

    route = _route(snapshot, scenario_id)
    if route is None:
        return False
    candidates = tuple(item for item in (route.get("candidates") or ()) if isinstance(item, Mapping))
    if not candidates:
        return False
    primary = candidates[0]
    ref = binding.connection_authorization_ref
    if str(primary.get("connection_id")) != ref.connection_id:
        return False
    if str(primary.get("purpose")) != binding.purpose:
        return False
    if int(snapshot.security_scope_version) != binding.scope_version:
        return False
    frozen_target = primary.get("target_fingerprint")
    if frozen_target is not None and str(frozen_target) != binding.target_fingerprint:
        return False
    frozen = _frozen_connection(snapshot, ref.connection_id)
    if frozen is not None:
        revision = frozen.get("connection_revision")
        if isinstance(revision, int) and not isinstance(revision, bool) and revision != binding.connection_revision:
            return False
        if "credential_version" in frozen and frozen.get("credential_version") != binding.credential_version:
            return False
    advisor_connection_id = route.get("advisor_connection_id")
    advisor_approved: Mapping[str, Any] | None = None
    if isinstance(advisor_connection_id, str) and advisor_connection_id:
        advisor_approved = next(
            (
                asdict(authorization)
                for authorization in binding.connection_authorizations
                if authorization.role == DATA_CONSENT_ROLE_ADVISOR
                and authorization.connection_id == advisor_connection_id
            ),
            None,
        )
    if not _advisor_covers_dispatch(route, snapshot=snapshot, approved=advisor_approved):
        return False
    approved_sources = {_source_identity(item) for item in binding.source_selections}
    wanted_sources = {
        (ref.source_kind.value, ref.source_id, ref.source_version, ref.source_digest) for ref in source_refs
    }
    return approved_sources == wanted_sources


def _usable(
    authority: Any,
    *,
    snapshot: ExecutionSnapshot,
    context: LeafExecutionContext,
    scenario_id: str,
    moment: datetime,
) -> bool:
    """既有决定是否可直接复用（可操作且仍覆盖本次冻结派发）。"""

    if authority is None:
        return False
    binding: DataConsentBinding = authority.binding
    return is_data_consent_usable(binding, moment) and consent_covers_dispatch(
        binding, snapshot=snapshot, source_refs=context.node.source_refs, scenario_id=scenario_id
    )


def consent_payload_covers_dispatch(
    raw: Mapping[str, Any],
    *,
    snapshot: ExecutionSnapshot,
    source_refs: Sequence[SourceVersionRef],
    scenario_id: str,
) -> bool:
    """装配期复核 15 键资料上下文是否仍覆盖本次冻结派发（同 :func:`consent_covers_dispatch`）。

    用于「跨轮复用已批准许可」：批准时的连接/用途/目标/版本/凭据（含会诊连接的
    六项事实）/资料集合必须与本次冻结事实逐项一致；不一致即视为无有效许可（装配侧
    改写 ``require_data_consent``，由申请生产者按当前事实重新取批准），不把陈旧批准
    带进外发。
    """

    route = _route(snapshot, scenario_id)
    if route is None:
        return False
    candidates = tuple(item for item in (route.get("candidates") or ()) if isinstance(item, Mapping))
    if not candidates:
        return False
    primary = candidates[0]
    connection_id = raw.get("connection_id")
    if not isinstance(connection_id, str) or connection_id != str(primary.get("connection_id")):
        return False
    if raw.get("purpose") != primary.get("purpose"):
        return False
    if raw.get("scope_version") != int(snapshot.security_scope_version):
        return False
    frozen_target = primary.get("target_fingerprint")
    if frozen_target is not None and str(frozen_target) != raw.get("target_fingerprint"):
        return False
    frozen = _frozen_connection(snapshot, connection_id)
    if frozen is not None:
        revision = frozen.get("connection_revision")
        if isinstance(revision, int) and not isinstance(revision, bool) and revision != raw.get("connection_revision"):
            return False
        if "credential_version" in frozen and frozen.get("credential_version") != raw.get("credential_version"):
            return False
    advisor_connection_id = route.get("advisor_connection_id")
    advisor_approved: Mapping[str, Any] | None = None
    if isinstance(advisor_connection_id, str) and advisor_connection_id:
        consents = raw.get("connection_consents") or ()
        advisor_approved = next(
            (
                item["consent"]
                for item in consents
                if isinstance(item, Mapping)
                and item.get("role") == DATA_CONSENT_ROLE_ADVISOR
                and isinstance(item.get("consent"), Mapping)
                and item["consent"].get("connection_id") == advisor_connection_id
            ),
            None,
        )
    if not _advisor_covers_dispatch(route, snapshot=snapshot, approved=advisor_approved):
        return False
    selections = raw.get("source_selections")
    if not isinstance(selections, tuple):
        return False
    approved_sources = {
        (item.source_kind.value, item.source_id, item.source_version, item.source_digest)
        for item in selections
        if isinstance(item, DataConsentSourceItem)
    }
    wanted_sources = {
        (ref.source_kind.value, ref.source_id, ref.source_version, ref.source_digest) for ref in source_refs
    }
    return approved_sources == wanted_sources


def _next_consent_id(user_scope: str, context: LeafExecutionContext, authority: Any) -> str:
    """确定性决定身份：首版按四元身份；终态后按既有决定身份 + 版本派生下一版。"""

    parts = [user_scope, context.execution_id, context.round_id, context.node.node_id]
    if authority is not None:
        parts.extend([str(authority.consent_id), str(int(authority.revision))])
    return stable_id("data_consent", parts)


def _build_binding(
    *,
    consent_id: str,
    facts: Any,
    context: LeafExecutionContext,
    primary: ConnectionFacts,
    advisor: ConnectionFacts | None,
    source_items: Sequence[DataConsentSourceItem],
    scope_version: int,
    moment: datetime,
) -> DataConsentBinding:
    authorizations: tuple[DataConsentConnectionAuthorization, ...] = ()
    if advisor is not None:
        authorizations = (
            DataConsentConnectionAuthorization(
                connection_id=advisor.connection_id,
                connection_revision=advisor.connection_revision,
                security_revision=advisor.security_revision,
                credential_version=advisor.credential_version,
                target_fingerprint=advisor.target_fingerprint,
                purpose=advisor.purpose,
                scope_version=scope_version,
                role=DATA_CONSENT_ROLE_ADVISOR,
            ),
        )
    selections = tuple(source_items)
    return DataConsentBinding(
        schema_version=2 if authorizations else 1,
        consent_id=consent_id,
        consent_revision=1,
        state=DataConsentState.PENDING,
        approver_ref=None,
        user_scope=facts.user_scope,
        execution_id=context.execution_id,
        round_id=context.round_id,
        valid_from=None,
        expires_at=_wire_moment(moment + DATA_CONSENT_PENDING_TTL),
        requires_egress_grant=primary.requires_egress_grant,
        connection_authorization_ref=ConnectionAuthorizationRef(
            connection_id=primary.connection_id,
            target_fingerprint=primary.target_fingerprint,
            purpose=primary.purpose,
            scope_version=scope_version,
            verified_connection_grant_id=None,
        ),
        connection_revision=primary.connection_revision,
        security_revision=primary.security_revision,
        credential_version=primary.credential_version,
        target_fingerprint=primary.target_fingerprint,
        purpose=primary.purpose,
        scope_version=scope_version,
        source_selections=selections,
        source_scope_digest=data_consent_source_scope_digest(selections),
        connection_authorizations=authorizations,
    )


async def ensure_pending_data_consent(
    context: LeafExecutionContext,
    *,
    snapshot: ExecutionSnapshot,
    dao: Any,
    scenario_id: str,
    connection_facts: ConnectionFactsResolver | None = None,
    now: datetime | None = None,
) -> DataConsentBinding:
    """确保本叶存在可操作的资料许可申请；返回复用的既有绑定或新建的 pending。

    Raises:
        ValueError: 路由候选 / 会诊证据 / 连接事实不可证（整体 fail-closed，
            零决定、零外发）；调用方按失败码收敛，不降级为无许可放行。
        AgentServiceError: DAO 冲突 / 存储失败原样传播（R2 取消同样传播）。
    """

    moment = now if now is not None else datetime.now(UTC)
    facts = await dao.read_leaf_dispatch_facts(context.execution_id, context.round_id)
    authority = await dao.read_authoritative_data_consent(
        execution_id=context.execution_id,
        round_id=context.round_id,
        node_id=context.node.node_id,
    )
    if _usable(authority, snapshot=snapshot, context=context, scenario_id=scenario_id, moment=moment):
        return authority.binding

    route = _route(snapshot, scenario_id)
    if route is None:
        raise ValueError("data consent route evidence unavailable (zero outbound)")
    candidates = tuple(item for item in (route.get("candidates") or ()) if isinstance(item, Mapping))
    if not candidates:
        raise ValueError("data consent primary candidate unavailable (zero outbound)")
    primary_candidate = candidates[0]
    resolver = connection_facts if connection_facts is not None else resolve_connection_facts
    primary = await resolver(facts.user_scope, snapshot, primary_candidate)
    if primary is None:
        raise ValueError("data consent primary connection facts unavailable (zero outbound)")

    advisor: ConnectionFacts | None = None
    advisor_connection_id = route.get("advisor_connection_id")
    if isinstance(advisor_connection_id, str) and advisor_connection_id:
        evidence = _advisor_evidence(route, advisor_connection_id)
        if evidence is None:
            # 路由声明了会诊但证据不可证：不生成缺会诊条目的半套许可。
            raise ValueError("data consent advisor candidate unavailable (zero outbound)")
        advisor = await resolver(facts.user_scope, snapshot, evidence)
        if advisor is None:
            raise ValueError("data consent advisor connection facts unavailable (zero outbound)")
        if advisor.connection_id == primary.connection_id:
            raise ValueError("data consent advisor connection must differ from primary (zero outbound)")

    source_items = await dao.read_data_consent_source_items(
        user_scope=facts.user_scope, refs=tuple(context.node.source_refs)
    )
    consent_id = _next_consent_id(facts.user_scope, context, authority)
    binding = _build_binding(
        consent_id=consent_id,
        facts=facts,
        context=context,
        primary=primary,
        advisor=advisor,
        source_items=source_items,
        scope_version=int(snapshot.security_scope_version),
        moment=moment,
    )
    command = DataConsentCommand(
        command=CommandRef(
            user_scope=facts.user_scope,
            source_module=DATA_CONSENT_SOURCE_MODULE,
            business_request_id=f"leaf_data_consent:{consent_id}",
            command_id=f"leaf_data_consent:{consent_id}",
            expected_revision=0,
        ),
        consent_id=consent_id,
        session_id=facts.session_id,
        execution_id=context.execution_id,
        round_id=context.round_id,
        node_id=context.node.node_id,
        binding=binding,
    )
    try:
        saved = await dao.save_data_consent_decision(command)
    except AgentServiceError as exc:
        if exc.code is not AgentErrorCode.INPUT_CONFLICT:
            raise
        winner = await dao.read_authoritative_data_consent(
            execution_id=context.execution_id,
            round_id=context.round_id,
            node_id=context.node.node_id,
        )
        if winner is None or not _usable(
            winner, snapshot=snapshot, context=context, scenario_id=scenario_id, moment=moment
        ):
            # 并发胜者必须仍可操作且覆盖本次冻结派发：已过期 / 已撤销 / 事实漂移的
            # 绑定不得当作「已有申请」返回（否则叶会持久等待一个不可能获批的决定）。
            raise
        return winner.binding
    logger.info(
        "[DataConsent] pending consent created (consent=%s execution=%s round=%s node=%s advisor=%s)",
        consent_id,
        context.execution_id,
        context.round_id,
        context.node.node_id,
        advisor is not None,
    )
    return saved


#: 资料许可持久等待的事件键命名空间（确定性派生：重放与跨进程答复都可复算）。
_CONSENT_WAIT_KEY_SEED: Final[str] = "data_consent_wait"

#: DBOS 外部事件主题前缀（与 pydantic-ai DBOS 引擎的答复发送同主题；升级时须核对）。
_EVENT_TOPIC_PREFIX: Final[str] = "pydantic_ai__external_event:"

#: 进程内回退等待（非 workflow 代码：装配 / 单测 / 旧在途）：事件键 → 该键下的全部等待 future。
#: 同一 ``consent_id`` 允许并存多个等待者（并发叶 / 重试 / 各自事件循环）：每个等待者只登记自己的
#: future，答复时逐个投递；任一等待者取消或超时只摘除自身，不波及其他等待者。
#: 所属循环已关闭的等待者无法从本地摘除（其协程随循环终止），该残留条目只在进程退出时回收；
#: 唤醒侧遇此类条目一律跳过并回落到持久令牌分支（不伪造唤醒）。
_in_process_waits: dict[str, set[asyncio.Future[bool]]] = {}

#: 等待者登记 / 摘除 / 桶回收的互斥锁：三者可能来自不同事件循环线程，「摘空即回收键」与
#: 「登记到同一键」必须原子，否则会登记进已被回收的孤儿桶（答复永久丢失）。只在纯内存字典
#: 操作范围内持有，不跨越 ``await`` 或任何 IO。
_in_process_waits_lock = threading.Lock()


def _register_in_process_wait(key: str, future: asyncio.Future[bool]) -> None:
    """登记单个等待 future（并发等待者各持一份，不得覆盖他人）。"""

    with _in_process_waits_lock:
        _in_process_waits.setdefault(key, set()).add(future)


def _unregister_in_process_wait(key: str, future: asyncio.Future[bool]) -> None:
    """摘除单个等待 future 并回收空桶（不得按事件键整桶删除，否则误删并发等待者）。"""

    with _in_process_waits_lock:
        waiters = _in_process_waits.get(key)
        if waiters is None:
            return
        waiters.discard(future)
        if not waiters:
            _in_process_waits.pop(key, None)


def _snapshot_in_process_waits(key: str) -> tuple[asyncio.Future[bool], ...]:
    """取该事件键下等待者的快照（迭代期间其他线程仍可能登记 / 摘除）。"""

    with _in_process_waits_lock:
        return tuple(_in_process_waits.get(key, ()))


def _settle_wait_future(future: asyncio.Future[bool], approved: bool) -> None:
    """在 future 所属循环内落定结果；已完成 / 已取消者保持原状（不抛 ``InvalidStateError``）。"""

    if not future.done():
        future.set_result(approved)


def _wake_wait_future(
    future: asyncio.Future[bool],
    approved: bool,
    current_loop: asyncio.AbstractEventLoop,
) -> bool:
    """唤醒单个等待 future，返回结果是否已投递到其所属事件循环。

    跨线程 / 跨循环一律经 future **所属** 循环的 ``call_soon_threadsafe`` 投递（R11：不得跨
    循环直接 ``set_result``）；所属循环已关闭时安全跳过并记 debug 日志（不抛、不伪造唤醒）。
    已落定 / 已取消的等待者（超时取消后尚未被 ``finally`` 摘除的窗口）同循环与跨循环一律
    按未投递返回，由调用方回落持久令牌通道（``Future.done()`` 为只读判定，异线程调用安全；
    真正的落定竞态仍由 :func:`_settle_wait_future` 兜住）。
    """

    if future.done():
        return False
    loop = future.get_loop()
    if loop is current_loop:
        _settle_wait_future(future, approved)
        return True
    if loop.is_closed():
        logger.debug("[DataConsent] in-process consent wait loop already closed; wake skipped")
        return False
    try:
        loop.call_soon_threadsafe(_settle_wait_future, future, approved)
    except RuntimeError:
        # 「判定未关闭」到「投递」之间循环被关闭：答复不落地，按未投递返回（不静默伪造唤醒）。
        logger.debug("[DataConsent] in-process consent wait loop closed before wake; wake skipped")
        return False
    return True


def data_consent_wait_key(consent_id: str) -> str:
    """资料许可等待的确定性事件键（32 位小写十六进制，与 DBOS 令牌键形态一致）。

    由 ``consent_id`` 确定性派生：workflow 重放与答复侧（另一进程）都能复算同一键，
    无需把令牌写进决定载荷；不同 ``consent_id``（含版本派生）不复用同一键。
    """

    if not isinstance(consent_id, str) or not consent_id:
        raise ValueError("consent_id must be non-empty text")
    return sha256_hex(f"{_CONSENT_WAIT_KEY_SEED}:{consent_id}")[:32]


def data_consent_wait_token(*, execution_id: str, round_id: str, node_id: str, consent_id: str) -> str:
    """资料许可持久等待令牌（叶 workflow 身份 + 确定性事件键；跨进程可复算）。"""

    workflow_id = leaf_workflow_id(execution_id=execution_id, round_id=round_id, node_id=node_id)
    return f"{workflow_id}:{data_consent_wait_key(consent_id)}"


def _in_workflow_code() -> bool:
    """当前是否 DBOS workflow 代码（与 pydantic-ai DBOS 引擎同判定，步骤内不算）。"""

    return DBOS.workflow_id is not None and DBOS.step_id is None


async def wait_for_data_consent_approval(
    consent_id: str,
    *,
    token: str | None = None,
    timeout: timedelta = DATA_CONSENT_PENDING_TTL,
) -> bool:
    """挂起等待本 consent 的人审批准/拒绝；返回是否获准（超时/停机取消为 ``False``）。

    - workflow 代码内且携带持久令牌：``DBOS.recv_async`` 等待——跨进程存活、不占模型
      计算；进程重启按既有「启动隔离 + 人工恢复」处置；
    - 其余（装配 / 单测 / 旧在途）：进程内 future 回退，随调用方进程生命周期。

    等待期间无模型外发；不写新事实（pending 决定已由 :func:`ensure_pending_data_consent`
    落库）。``CancelledError`` 原样传播（R2）。
    """

    if token is not None and _in_workflow_code():
        return await _wait_durable(consent_id, token, timeout)
    return await _wait_in_process(consent_id, timeout)


async def _wait_durable(consent_id: str, token: str, timeout: timedelta) -> bool:
    """workflow 代码内的持久等待：只认本 workflow 身份下的确定性事件键。"""

    key = data_consent_wait_key(consent_id)
    if token != f"{DBOS.workflow_id}:{key}":
        # 令牌与当前 workflow 身份不符：不拿他人的事件键等待（零放行、不伪造唤醒）。
        logger.warning("[DataConsent] data consent wait token does not match current workflow identity")
        return False
    seconds = timeout.total_seconds()
    if seconds <= 0:
        return False
    message: object = await DBOS.recv_async(f"{_EVENT_TOPIC_PREFIX}{key}", timeout_seconds=seconds)
    return _durable_approval(message)


def _durable_approval(message: object) -> bool:
    """解析外部事件消息：只认 ``{'payload': {'approve': true}}``（其余一律未获准）。"""

    if not isinstance(message, Mapping):
        return False
    payload = message.get("payload")
    if not isinstance(payload, Mapping):
        return False
    return payload.get("approve") is True


async def _wait_in_process(consent_id: str, timeout: timedelta) -> bool:
    """进程内回退等待（无跨进程持久化；仅供装配 / 单测 / 旧在途）。

    同一事件键下可并存多个等待者：本函数只登记 / 摘除自己的 future，等待超时按未获准返回；
    ``CancelledError`` 原样传播（R2），摘除由 ``finally`` 保证。
    """

    key = data_consent_wait_key(consent_id)
    future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    _register_in_process_wait(key, future)
    try:
        return await asyncio.wait_for(future, timeout.total_seconds())
    except TimeoutError:
        return False
    finally:
        _unregister_in_process_wait(key, future)


async def resume_data_consent_wait(consent_id: str, *, approved: bool, token: str | None = None) -> bool:
    """唤醒等待该许可的叶；返回值只表达「答复是否已被投递通道接受」。

    进程内回退等待优先就地唤醒：同一 ``consent_id`` 下的 **全部** 未完成等待者逐个投递
    （跨线程 / 跨循环经其所属事件循环，见 :func:`_wake_wait_future`）；没有任何等待者可投递
    （无等待者 / 已全部落定 / 所属循环已关闭）时，按持久令牌经引擎发送答复
    （:func:`~services.agent_service.answer_events.resolve_native_answer_event`，其返回值
    在持久分支只代表「消息已被引擎接受」，无法证明仍有等待者）。审批事实已由调用方先
    落库；唤醒只是「通知等待者重新核权」，不构成授权证据（R21）。
    """

    current_loop = asyncio.get_running_loop()
    woken = 0
    for future in _snapshot_in_process_waits(data_consent_wait_key(consent_id)):
        if _wake_wait_future(future, bool(approved), current_loop):
            woken += 1
    if woken:
        return True
    if token is None:
        return False
    return await resolve_native_answer_event(token, {"approve": bool(approved)})
