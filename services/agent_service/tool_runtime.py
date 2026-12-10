"""工具 runtime 装配：冻结目录 → 白名单 → 完整 schema 校验 → 授权/派发/结果落库。

职责边界：

- **只装配，不新建第二权限库**：许可仍走既有 ``AgentDao.claim_tool_dispatch``
  （经 :class:`~services.agent_service.tool_grants.DaoToolGrantPort`）；
- **派发仍走唯一调用门** :class:`~services.agent_service.mcp_tools.MCPToolDispatcher`
  （目录/审核范围/schema 漂移、参数摘要冻结、单一 deadline、UNKNOWN 不重试）；
- **决定先落库再 claim**：``save_tool_decision`` 写 ``agent_decision`` +
  ``agent_operation``，使派发认领有可核来源；无新鲜许可即零派发；
- **逐调用人答（P1-10）**：决定只落 ``pending`` + 有界有效期，只有本次答复被
  消费且为批准才激活 ``granted``；启连审核/目录勾选不构成逐调用批准，未答/
  拒答/过期一律零派发；
- **原生审批等待（P0 D7-01）**：``pending`` 后由原生
  ``HandleDeferredToolCalls`` 双参 handler 逐调用调用
  :func:`pydantic_ai.external_events.wait_for_external_event`（单轮多工具并行、
  各自独立 token），人工答复经 ``deliver_answer`` 调 ``resolve_external_event``
  唤醒；超时/拒批在 handler 内关单（``save_tool_result``）后返 ``ToolDenied``，
  绝不把待答伪装成 ``source_disabled``；``CancelledError`` 原样传播（R2）；
- **批准后经元数据交接**：handler 返回 ``DeferredToolResults.metadata[call_id]``
  携带 ``operation_id`` / ``boundary_digest``，真实工具函数从
  ``ctx.tool_call_metadata`` 读取后派发，保证调用门与授权核验同一 operation 与
  边界事实（不新造第二权限来源）；
- **恢复后全量重核与幂等防重发**：再次 claim 前由 DAO 在事务内重核有效期、
  执行轮次、参数/授权摘要、撤销状态与 ``agent_operation`` 尚未出站/未入终态
  （CAS）；已认领/已出站的重放只回明未知，不二次外发，也不把已知结果改写成
  失败（R21）；
- **精确错误语义**：超时未答 → ``approval_timeout``、用户明确拒绝 →
  ``permission_rejected``、已授后撤销 → ``permission_revoked``，不得混同为
  ``source_disabled``；
- **研究边界新鲜核定**（I43）：保存决定前读取来源事实并冻结摘要，派发前由调用门
  重新读取比对；已登记来源中存在禁用版本即零决定/零 claim/零派发；
- **结果如实落库**：``completed`` / ``failed`` / ``unknown`` 三态分别映射
  ``phase``/``effect_state``，未知不伪装成失败或成功（R21 / I15）。

生产组合根经 :func:`build_tool_runtime_factory` 接线：只认用户显式启连的单一服务，
未启连 / 无授权 / 目录漂移一律返回 ``None``（叶 Agent 零工具、零外发），
**不会隐式建连**。停机时由组合根对在途 token 调 ``fail_external_event`` 快退
（:class:`InFlightApprovalTokens`），不阻塞 ``DBOS.destroy()``。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Final, Protocol, cast

from jsonschema.exceptions import SchemaError
from jsonschema.validators import Draft202012Validator
from pydantic_ai import DeferredToolRequests, DeferredToolResults, Tool, ToolApproved, ToolDenied
from pydantic_ai.external_events import ExternalEventError, fail_external_event, wait_for_external_event
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import RunContext, ToolAnnotations

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    AgentValidationError,
    GrantRevisionRequest,
    MCPServiceIdentity,
    OperationGrantScope,
    SaveToolDecisionRequest,
    SaveToolResultRequest,
    ToolGrantFact,
    ToolGrantState,
    UsageAdmissionRequest,
    decode_json_doc,
    decode_mcp_service_identity,
    resolve_tool_allowlist,
    sha256_hex,
    stable_id,
)
from data.persistence.daos.base_dao import EngineDisposedError
from services.agent_service.mcp import MCPToolDescriptor, SharedMCPConnectionManager
from services.agent_service.mcp_jsonschema import JsonSchemaToolValidator
from services.agent_service.mcp_lifecycle import MCPServiceLifecycle
from services.agent_service.mcp_tools import (
    MCPToolDispatcher,
    ToolBoundaryPort,
    ToolCallOutcome,
    ToolCallRequest,
    ToolCallState,
    audit_scope_digest,
    canonical_arguments_digest,
)
from services.agent_service.research_verification import EvidenceCollector
from services.agent_service.tool_boundary import BoundarySourceReader, DaoToolBoundaryPort
from services.agent_service.tool_grants import DaoToolGrantPort
from utils.singleton_registry import register_singleton

logger = logging.getLogger(__name__)

__all__ = [
    "APPROVAL_TIMEOUT",
    "MAX_TOOL_ROUNDS",
    "PERMISSION_REJECTED",
    "PERMISSION_REVOKED",
    "InFlightApprovalTokens",
    "ToolDecisionDao",
    "ToolRunScope",
    "ToolRuntime",
    "ToolRuntimeFactory",
    "ToolRuntimeGroup",
    "ToolSpec",
    "build_runtime_tools",
    "build_tool_runtime",
    "build_tool_runtime_factory",
    "validate_tool_schema",
]

_JSON_SEPARATORS: Final[tuple[str, str]] = (",", ":")
_SCHEMA_PATH: Final[str] = "$.tool.schema"
_NAME_PATH: Final[str] = "$.tool.name"
_DESCRIPTION_PATH: Final[str] = "$.tool.description"
#: 原生审批等待在 pydantic-ai 历史中的稳定名（重放按名匹配）。
_APPROVAL_WAIT_NAME: Final[str] = "qtrading_tool_approval"
#: 工具轮次上限：与既有 ``LoopLimits.max_tool_calls`` 默认值一致，不新增产品数值。
MAX_TOOL_ROUNDS: Final[int] = 20
#: 单次工具许可的人答窗口（P1-10）：过期即不可回答/不可认领，必须重新发起调用。
#: 值为有界默认（不存在「无限期授权」）；调用方未给期限即拒绝（DAO 强制）。
_TOOL_DECISION_TTL: Final[timedelta] = timedelta(minutes=5)
#: 可折叠为「确定未派发」的调用门拒绝码；其余（审核/预算/引擎）继续传播。
_DENIED_CODES: Final[frozenset[AgentErrorCode]] = frozenset(
    {
        AgentErrorCode.POLICY_DENIED,
        AgentErrorCode.SOURCE_DISABLED,
        AgentErrorCode.INPUT_INVALID,
    }
)
#: 审批闭环的精确拒绝原因（D7-01；不得混同为 ``source_disabled``）。
APPROVAL_TIMEOUT: Final[str] = "approval_timeout"
PERMISSION_REJECTED: Final[str] = "permission_rejected"
PERMISSION_REVOKED: Final[str] = "permission_revoked"
#: 已入终态的 operation phase：重放不得覆盖已知结果/已知失败（R21）。
_TERMINAL_OPERATION_PHASES: Final[frozenset[str]] = frozenset({"result_saved", "failed_confirmed", "unknown"})


class _ApprovalShortCircuit(Exception):
    """决定保存后发现已授/已撤：无需等待本次答复，立即按持久事实收口。"""

    def __init__(self, state: ToolGrantState) -> None:
        super().__init__(state.value)
        self.state = state


@dataclass(frozen=True, slots=True)
class _PermissionState:
    """持久许可事实的解析结果（``denied_reason`` 为空且未出站才允许派发）。"""

    scope: OperationGrantScope | None
    denied_reason: str | None = None
    already_started: bool = False


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """一条待装工具的完整定义（名称 + 说明 + 完整 JSON Schema）。

    ``annotations`` 来自 MCP 服务端声明（只读/破坏性/幂等/开放世界）；``destructive``
    为其破坏性提示的显式派生，仅用于审批风险徽章，不改变授权集合。
    """

    name: str
    description: str
    json_schema: Mapping[str, Any]
    annotations: ToolAnnotations | None = None
    destructive: bool = False


def _require_text(value: object, path: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise AgentValidationError("invalid_tool_field", path)
    return value


def validate_tool_schema(spec: ToolSpec) -> None:
    """完整 schema 程序校验（D2）；失败抛 ``AgentValidationError``，不放行半截 schema。"""

    _require_text(spec.name, _NAME_PATH)
    _require_text(spec.description, _DESCRIPTION_PATH)
    schema = spec.json_schema
    if not isinstance(schema, Mapping):
        raise AgentValidationError("invalid_schema", _SCHEMA_PATH)
    try:
        Draft202012Validator.check_schema(dict(schema))
    except SchemaError as exc:
        raise AgentValidationError("invalid_schema", _SCHEMA_PATH) from exc
    if schema.get("type") != "object":
        raise AgentValidationError("invalid_schema", f"{_SCHEMA_PATH}.type")
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        raise AgentValidationError("invalid_schema", f"{_SCHEMA_PATH}.properties")
    if schema.get("additionalProperties") is not False:
        # 缺省/True 都允许额外字段，参数集合不闭合即无法与授权摘要绑定。
        raise AgentValidationError("invalid_schema", f"{_SCHEMA_PATH}.additionalProperties")


@dataclass(frozen=True, slots=True)
class ToolRunScope:
    """一次叶运行的工具归属作用域（决定/operation/结果全部绑定这组身份）。"""

    user_scope: str
    session_id: str
    execution_id: str
    round_id: str
    node_id: str


class ToolDecisionDao(Protocol):
    """工具 runtime 所需的最小 DAO 面（生产为 ``AgentDao``）。"""

    async def save_tool_decision(self, request: SaveToolDecisionRequest) -> ToolGrantFact: ...

    async def save_tool_result(self, request: SaveToolResultRequest) -> None: ...

    async def read_operation_grant_scope(self, *, operation_id: str) -> OperationGrantScope | None: ...

    async def claim_tool_dispatch(self, request: GrantRevisionRequest) -> ToolGrantFact: ...

    async def admit_usage(self, request: UsageAdmissionRequest) -> Any: ...


class ToolRuntimeDao(ToolDecisionDao, BoundarySourceReader, Protocol):
    """工具 runtime 工厂所需的完整 DAO 面：决定/结果/授权反查 + 研究边界来源事实。"""

    async def read_authoritative_manifest(self, *, user_scope: str, execution_id: str) -> str | None: ...


@dataclass(frozen=True, slots=True)
class _ApprovalDecision:
    """单个人工审批的解析结果：SDK 审批对象 + 批准时交接给真实工具的元数据。"""

    tool_call_id: str
    approval: bool | ToolApproved | ToolDenied
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ToolRuntime:
    """已装配的工具目录与原生审批/派发端口（实现 ``HandleDeferredToolCalls`` handler）。"""

    dispatcher: MCPToolDispatcher
    catalog: tuple[MCPToolDescriptor, ...]
    connection_generation: int
    identity: MCPServiceIdentity
    scope: ToolRunScope
    role_tools: tuple[str, ...]
    request_tools: tuple[str, ...]
    permission_tools: tuple[str, ...]
    service_tools: tuple[str, ...]
    audit_scope: tuple[str, ...]
    dao: ToolDecisionDao
    boundary: ToolBoundaryPort
    specs: tuple[ToolSpec, ...] = ()
    #: 单次审批等待上限（另受决定 ``expires_at`` 约束；生产取单次工具 deadline）。
    approval_timeout_s: float = _TOOL_DECISION_TTL.total_seconds()

    def build_tools(self) -> tuple[Tool[Any], ...]:
        """装真实执行工具（``requires_approval=True``）：批准后才派发。"""

        return build_runtime_tools(self.specs, self)

    async def handle_deferred_tool_calls(
        self, ctx: RunContext[Any], requests: DeferredToolRequests
    ) -> DeferredToolResults | None:
        """原生双参 handler：逐调用并行等待人工答复，返回 SDK 审批结果。

        在 run 内直接调用（不进入 durable unit），故可安全使用进程内
        ``wait_for_external_event``；``requests.calls``（外部执行型）本 PR 不注册，
        出现即不接管。``CancelledError`` 原样传播（R2）。
        """

        del ctx
        if requests.calls:
            return None
        if not requests.approvals:
            return None
        decisions = await asyncio.gather(
            *(
                self._resolve_approval(
                    tool_call_id=call.tool_call_id,
                    tool_name=call.tool_name,
                    arguments=dict(requests.validated_args.get(call.tool_call_id, {})),
                )
                for call in requests.approvals
            )
        )
        approvals: dict[str, bool | ToolApproved | ToolDenied] = {}
        metadata: dict[str, dict[str, Any]] = {}
        for decision in decisions:
            approvals[decision.tool_call_id] = decision.approval
            if decision.metadata is not None:
                metadata[decision.tool_call_id] = decision.metadata
        return DeferredToolResults(approvals=approvals, metadata=metadata)

    async def _resolve_approval(
        self, *, tool_call_id: str, tool_name: str, arguments: dict[str, Any]
    ) -> _ApprovalDecision:
        """决定落库 → 原生等待本次答复 → 批准/拒批/超时的精确结果（零派发）。"""

        operation_id = _operation_id(self.scope, tool_call_id)
        decision_id = _decision_id(self.scope, tool_call_id)
        # R2-I33：每次真实工具调用前先计数一次（被拒调用同样计数，零派发）。
        await self.dao.admit_usage(
            UsageAdmissionRequest(
                user_scope=self.scope.user_scope,
                execution_id=self.scope.execution_id,
                tool_calls=1,
            )
        )
        try:
            arguments_digest = canonical_arguments_digest(arguments)
        except (TypeError, ValueError, RecursionError):
            return _ApprovalDecision(tool_call_id, ToolDenied("invalid_arguments"))
        descriptor = next((item for item in self.catalog if item.name == tool_name), None)
        if descriptor is None:
            return _ApprovalDecision(tool_call_id, ToolDenied(AgentErrorCode.INPUT_INVALID.value))
        spec = next((item for item in self.specs if item.name == tool_name), None)
        # I43：保存决定前冻结研究边界事实。来源已禁用即零决定/零 claim/零派发；
        # 事实不可得（DAO 故障）原样传播，不以「读不到」当作「无禁用来源」。
        attestation = await self.boundary.attest()
        if attestation.blocked_reason is not None:
            return _ApprovalDecision(tool_call_id, ToolDenied(AgentErrorCode.SOURCE_DISABLED.value))

        tokens = InFlightApprovalTokens()
        token: str | None = None
        saved = False

        async def ask(event_token: str) -> None:
            nonlocal token, saved
            token = event_token
            tokens.add(event_token)
            fact = await self.dao.save_tool_decision(
                SaveToolDecisionRequest(
                    user_scope=self.scope.user_scope,
                    session_id=self.scope.session_id,
                    execution_id=self.scope.execution_id,
                    round_id=self.scope.round_id,
                    node_id=self.scope.node_id,
                    decision_id=decision_id,
                    operation_id=operation_id,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    parameter_digest=arguments_digest,
                    schema_digest=sha256_hex(descriptor.schema_json),
                    audit_scope_digest=audit_scope_digest(self.audit_scope),
                    question_payload=_question_payload(
                        self.identity,
                        tool_name,
                        arguments_digest,
                        attestation.digest,
                        resume_token=event_token,
                        annotations=None if spec is None or spec.annotations is None else spec.annotations,
                        destructive=spec is not None and spec.destructive,
                    ),
                    # P1-10：决定只落 pending 且有界有效期；本决定由本次人答激活，
                    # 启连审核/目录勾选不构成逐调用批准。
                    expires_at=_wire_moment(datetime.now(UTC) + _TOOL_DECISION_TTL),
                )
            )
            saved = True
            if fact.grant_state in (
                ToolGrantState.GRANTED,
                ToolGrantState.CLAIMED,
                ToolGrantState.REVOKED,
            ):
                # 恢复/重放：同一决定已授、已认领或已撤，不必再等本次答复。
                raise _ApprovalShortCircuit(fact.grant_state)

        try:
            try:
                payload = await wait_for_external_event(
                    name=_APPROVAL_WAIT_NAME,
                    ask=ask,
                    timeout=timedelta(seconds=max(0.001, self.approval_timeout_s)),
                )
            except _ApprovalShortCircuit as early:
                scope = await self.dao.read_operation_grant_scope(operation_id=operation_id)
                if early.state in (ToolGrantState.GRANTED, ToolGrantState.CLAIMED):
                    # CLAIMED = 已授且已认领（派发在途/已终态），重放按持久事实批准；
                    # 真实派发由调用门 CAS 拒绝并回明未知，绝不二次外发。
                    if early.state is ToolGrantState.GRANTED and _decision_expired(scope):
                        await self._record(
                            operation_id,
                            ToolCallState.FAILED,
                            {"state": "denied", "reason": APPROVAL_TIMEOUT},
                        )
                        return _ApprovalDecision(tool_call_id, ToolDenied(APPROVAL_TIMEOUT))
                    return _ApprovalDecision(
                        tool_call_id,
                        ToolApproved(),
                        {"operation_id": operation_id, "boundary_digest": attestation.digest},
                    )
                reason = _revocation_reason(scope)
                await self._record(operation_id, ToolCallState.FAILED, {"state": "denied", "reason": reason})
                return _ApprovalDecision(tool_call_id, ToolDenied(reason))
            except ExternalEventError:
                # 超时 / 停机快退 / 已重放：本次未获批准，按精确原因关单。
                if saved:
                    await self._record(
                        operation_id,
                        ToolCallState.FAILED,
                        {"state": "denied", "reason": APPROVAL_TIMEOUT},
                    )
                return _ApprovalDecision(tool_call_id, ToolDenied(APPROVAL_TIMEOUT))
            except asyncio.CancelledError:
                raise
            except EngineDisposedError:
                raise
            except AgentServiceError as exc:
                if exc.code in _DENIED_CODES:
                    # 保存决定即被拒（来源禁用/策略拒绝）：零决定、零派发。
                    return _ApprovalDecision(tool_call_id, ToolDenied(exc.code.value))
                raise
        finally:
            if token is not None:
                tokens.discard(token)

        approved, reason = _approval_answer(payload)
        if not approved:
            if saved:
                await self._record(operation_id, ToolCallState.FAILED, {"state": "denied", "reason": reason})
            return _ApprovalDecision(tool_call_id, ToolDenied(reason))
        # 批准事实已由 ``consume_answer`` 在人答事务内激活 granted；此处不把内存
        # payload 当授权证据，派发前调用门仍按持久事实全量重核（R21/D7-01）。
        return _ApprovalDecision(
            tool_call_id,
            ToolApproved(),
            {"operation_id": operation_id, "boundary_digest": attestation.digest},
        )

    async def execute_approved(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        tool_call_id: str,
        operation_id: str,
        boundary_digest: str,
    ) -> ToolCallOutcome:
        """真实工具函数入口：claim → 派发 → 结果落库（决定与等待已在 handler 完成）。"""

        if operation_id != _operation_id(self.scope, tool_call_id):
            # 元数据不得指向别的调用（防伪造交接）。
            return ToolCallOutcome(
                ToolCallState.FAILED,
                {"state": "denied", "reason": AgentErrorCode.INPUT_INVALID.value},
                operation_id,
            )
        try:
            arguments_digest = canonical_arguments_digest(arguments)
        except (TypeError, ValueError, RecursionError):
            return ToolCallOutcome(
                ToolCallState.FAILED,
                {"state": "failed", "error": "invalid_arguments"},
                operation_id,
            )
        descriptor = next((item for item in self.catalog if item.name == tool_name), None)
        if descriptor is None:
            return ToolCallOutcome(
                ToolCallState.FAILED,
                {"state": "denied", "reason": AgentErrorCode.INPUT_INVALID.value},
                operation_id,
            )
        request = ToolCallRequest(
            identity=self.identity,
            tool_name=tool_name,
            arguments=arguments,
            arguments_digest=arguments_digest,
            catalog=self.catalog,
            role_tools=self.role_tools,
            request_tools=self.request_tools,
            permission_tools=self.permission_tools,
            operation_id=operation_id,
            connection_generation=self.connection_generation,
            boundary_digest=boundary_digest,
        )
        try:
            outcome = await self.dispatcher.call(request)
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except AgentServiceError as exc:
            if exc.code in _DENIED_CODES:
                # claim 竞争/撤销/过期等由调用门折叠为拒绝码；按持久事实还原
                # 精确原因，不把许可问题混同为 source_disabled（R21）。
                refusal = await self._classify_dispatch_refusal(operation_id)
                if refusal is not None:
                    if refusal.already_started:
                        return await self._already_started(operation_id, refusal.scope)
                    if refusal.denied_reason is not None:
                        return await self._deny(operation_id, refusal.denied_reason, scope=refusal.scope)
                kicker = {"state": "denied", "reason": exc.code.value}
                await self._record(operation_id, ToolCallState.FAILED, kicker)
                return ToolCallOutcome(ToolCallState.FAILED, kicker, operation_id)
            if exc.code is AgentErrorCode.BUDGET_BLOCKED:
                # 结果族超限时调用已发生：结果不可用按 unknown 记录，不伪装确定失败。
                await self._record(operation_id, ToolCallState.UNKNOWN, {"state": "unknown"})
            raise
        await self._record(operation_id, outcome.state, outcome.result)
        return outcome

    async def _classify_dispatch_refusal(self, operation_id: str) -> _PermissionState | None:
        """claim 被拒后按持久事实还原原因；``None`` = 与许可状态无关的拒绝。"""

        scope = await self.dao.read_operation_grant_scope(operation_id=operation_id)
        if scope is None:
            return None
        if scope.grant_state is ToolGrantState.REVOKED:
            return _PermissionState(scope=scope, denied_reason=_revocation_reason(scope))
        if scope.grant_state is ToolGrantState.CLAIMED:
            return _PermissionState(scope=scope, already_started=True)
        if scope.grant_state is ToolGrantState.PENDING:
            return _PermissionState(scope=scope, denied_reason=APPROVAL_TIMEOUT)
        if scope.grant_state is ToolGrantState.GRANTED:
            if _decision_expired(scope):
                return _PermissionState(scope=scope, denied_reason=APPROVAL_TIMEOUT)
            if _operation_started(scope):
                return _PermissionState(scope=scope, already_started=True)
        return None

    async def _deny(self, operation_id: str, reason: str, *, scope: OperationGrantScope | None) -> ToolCallOutcome:
        payload = {"state": "denied", "reason": reason}
        if not _operation_terminal(scope):
            await self._record(operation_id, ToolCallState.FAILED, payload)
        return ToolCallOutcome(ToolCallState.FAILED, payload, operation_id)

    async def _already_started(self, operation_id: str, scope: OperationGrantScope | None) -> ToolCallOutcome:
        """已认领/已出站的重放：不二次外发，也不写/覆盖 operation 结果（R21）。

        认领可能属于仍在途的原执行者；此处回明未知，由原执行者落终态，避免并发
        重放把对方的 ``prepared``/``result_saved`` 改写成 ``unknown``。
        """

        return ToolCallOutcome(ToolCallState.UNKNOWN, None, operation_id)

    async def _record(self, operation_id: str, state: ToolCallState, payload: Any) -> None:
        """落库结果；保存未确认即明确失败，不发布成果。"""

        try:
            await self.dao.save_tool_result(
                SaveToolResultRequest(
                    user_scope=self.scope.user_scope,
                    operation_id=operation_id,
                    outcome_state=state.value,
                    result_payload=_canonical_text(payload) if payload is not None else None,
                    error_code=None if state is ToolCallState.COMPLETED else "tool_call_" + state.value,
                )
            )
        except asyncio.CancelledError:
            raise
        except EngineDisposedError:
            raise
        except Exception as exc:
            raise AgentServiceError(
                AgentErrorCode.OPERATION_UNKNOWN,
                "tool_result_not_saved",
                f"{self.scope.user_scope}/{operation_id}",
            ) from exc


#: 叶运行期构造工具 runtime 的工厂；``None`` = 本轮零工具（无 MCP 管理器）。
ToolRuntimeFactory = Callable[[ToolRunScope], Any]


def _wire_moment(moment: datetime) -> str:
    """UTC 微秒 Z 时刻文本（与 DAO wire 格式一致）。"""

    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_wire_moment(value: str | None) -> datetime | None:
    """解析 DAO wire 时刻；不可解析返回 ``None``（不得当作无限期，R21）。"""

    if value is None:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _operation_started(scope: OperationGrantScope) -> bool:
    """operation 是否可能已出站（phase/effect/io 任一离开初始态）。"""

    if scope.operation_phase is not None and scope.operation_phase != "prepared":
        return True
    if scope.effect_state is not None and scope.effect_state != "not_dispatched":
        return True
    return scope.io_state is not None and scope.io_state != "not_started"


def _operation_terminal(scope: OperationGrantScope | None) -> bool:
    """operation 是否已入终态（终态不得被重放覆盖，R21）。"""

    return scope is not None and scope.operation_phase in _TERMINAL_OPERATION_PHASES


def _decision_expired(scope: OperationGrantScope | None) -> bool:
    """决定有效期是否已过；不可解析按未过期处理（由 DAO 事务内再次拒绝，R21）。"""

    if scope is None:
        return False
    expires_at = _parse_wire_moment(scope.expires_at)
    return expires_at is not None and expires_at <= datetime.now(UTC)


def _revocation_reason(scope: OperationGrantScope | None) -> str:
    """撤销原因：仅 ``approval is False`` 才是用户明确拒绝，其余按已授后撤销。"""

    if scope is not None and scope.approval is False:
        return PERMISSION_REJECTED
    return PERMISSION_REVOKED


def _canonical_text(payload: Any) -> str:
    try:
        return json.dumps(payload, ensure_ascii=False, separators=_JSON_SEPARATORS, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise AgentServiceError(
            AgentErrorCode.INPUT_INVALID, "tool result is not canonical json", "tool_runtime"
        ) from exc


def _question_payload(
    identity: MCPServiceIdentity,
    tool_name: str,
    arguments_digest: str,
    boundary_digest: str,
    *,
    resume_token: str,
    annotations: ToolAnnotations | None = None,
    destructive: bool = False,
) -> str:
    """决定问题载荷（人可读 + 摘要）；不含参数原文，避免把调用细节写入问题文本。

    ``service_id`` / ``config_version`` 是持久化的「研究引用了该 MCP 配置版」证据：
    断开/更新共享配置前由 DAO 据此核对仍未终结的使用者（I59）。``boundary_digest``
    是授权时冻结的研究边界事实摘要（I43），派发前由调用门新鲜重核比对。
    ``resume_token`` 是原生审批等待的事件令牌：人答侧据此唤醒等待者，不写原文参数。
    ``annotations``/``risk`` 只承载服务端布尔提示（供审批卡风险徽章），不含自由文本。
    """

    payload: dict[str, Any] = {
        "question": f"是否允许本次调用工具 {tool_name}？",
        "tool_name": tool_name,
        "parameter_digest": arguments_digest,
        "boundary_digest": boundary_digest,
        "service_id": identity.service_id,
        "config_version": identity.config_version,
        "resume_token": resume_token,
        "risk": "destructive" if destructive else "standard",
    }
    if annotations is not None:
        payload["annotations"] = {
            key: value
            for key, value in (
                ("read_only", annotations.read_only),
                ("destructive", annotations.destructive),
                ("idempotent", annotations.idempotent),
                ("open_world", annotations.open_world),
            )
            if value is not None
        }
    return _canonical_text(payload)


def _approval_answer(payload: object) -> tuple[bool, str]:
    """解析 ``resolve_external_event`` 的答复载荷：``{"approve": bool}``。

    键名与保存决定时的 ``_TOOL_APPROVAL_ANSWER_SCHEMA`` / UI 答复载荷一致
    （``deliver_answer`` 原样转发已消费的答复命令载荷）；形状不明即按
    ``INPUT_INVALID`` 拒绝（不把无法解释的答复当批准，R21）。
    """

    if not isinstance(payload, Mapping):
        return False, AgentErrorCode.INPUT_INVALID.value
    approved = payload.get("approve")
    if not isinstance(approved, bool):
        return False, AgentErrorCode.INPUT_INVALID.value
    if approved:
        return True, ""
    reason = payload.get("reason")
    if isinstance(reason, str) and reason in {PERMISSION_REJECTED, APPROVAL_TIMEOUT, PERMISSION_REVOKED}:
        return False, reason
    return False, PERMISSION_REJECTED


def _tool_result_text(outcome: ToolCallOutcome) -> str:
    """把调用结果转成模型可读文本；未知/失败显式标注，不伪装成功。"""

    if outcome.state is ToolCallState.UNKNOWN:
        return _canonical_text({"state": "unknown", "operation_id": outcome.operation_id})
    if outcome.state is ToolCallState.FAILED:
        payload: dict[str, Any] = {"state": "failed", "operation_id": outcome.operation_id}
        if outcome.result:
            payload.update(outcome.result)
        return _canonical_text(payload)
    return _canonical_text(outcome.result if outcome.result is not None else {"state": "completed"})


def _evidence_wrapped_text(evidence_id: str, result: object) -> str:
    """``completed`` 结果的安全证据封装：登记 ``evidence_id`` 且不与外部键冲突。

    结果为映射且未占用 ``evidence_id`` 键时就地合并，否则外包为
    ``{"evidence_id": ..., "result": ...}``（list/str/None 等形态同样可引用）。
    """

    if isinstance(result, Mapping) and "evidence_id" not in result:
        payload: dict[str, Any] = {"evidence_id": evidence_id, **result}
    else:
        payload = {"evidence_id": evidence_id, "result": result}
    return _canonical_text(payload)


def _make_tool_fn(runtime: ToolRuntime, wire_name: str) -> Callable[..., Awaitable[str]]:
    async def _tool_fn(ctx: RunContext[Any], **kwargs: Any) -> str:
        metadata = ctx.tool_call_metadata
        if not isinstance(metadata, Mapping):
            return _canonical_text({"state": "failed", "error": "missing_call_metadata"})
        operation_id = metadata.get("operation_id")
        boundary_digest = metadata.get("boundary_digest")
        # 暴露名可能带服务命名空间前缀；派发/授权/审计一律用服务端原始工具名。
        tool_name = wire_name
        tool_call_id = ctx.tool_call_id
        if (
            not isinstance(operation_id, str)
            or not operation_id
            or not isinstance(boundary_digest, str)
            or not boundary_digest
            or not isinstance(tool_name, str)
            or not tool_name
            or not isinstance(tool_call_id, str)
            or not tool_call_id
        ):
            return _canonical_text({"state": "failed", "error": "missing_call_metadata"})
        outcome = await runtime.execute_approved(
            tool_name=tool_name,
            arguments=dict(kwargs),
            tool_call_id=tool_call_id,
            operation_id=operation_id,
            boundary_digest=boundary_digest,
        )
        if outcome.state is ToolCallState.UNKNOWN:
            # I15：后效未知的 operation 交叶终态汇总（不重试、不伪装失败/成功）。
            refs = getattr(ctx.deps, "unknown_operation_refs", None)
            if isinstance(refs, list) and outcome.operation_id and outcome.operation_id not in refs:
                refs.append(outcome.operation_id)
        if outcome.state is not ToolCallState.COMPLETED:
            return _tool_result_text(outcome)
        # MCP 工具结果同样登记为引用证据：否则模型诚实引用外部数据源会被
        # ResearchVerification 判为「捏造来源」反复打回（ERR-06）。
        evidence_id = f"mcp:{runtime.identity.service_id}:{wire_name}:{outcome.operation_id}"
        text = _evidence_wrapped_text(evidence_id, outcome.result)
        collector = getattr(getattr(ctx, "deps", None), "evidence", None)
        if isinstance(collector, EvidenceCollector):
            collector.record(evidence_id, text)
        return text

    return _tool_fn


def build_runtime_tools(
    specs: Sequence[ToolSpec], runtime: ToolRuntime, *, prefix: str | None = None
) -> tuple[Tool[Any], ...]:
    """把已校验的 spec 装成真实执行工具，并标记 ``requires_approval``。

    模型回合只产出审批请求（``DeferredToolRequests.approvals``），批准后 SDK 才
    调用真实函数并经 ``ctx.tool_call_metadata`` 交接 ``operation_id``/边界摘要；
    ``sequential=True`` 保证逐次授权与派发。``prefix`` 仅改暴露名（多服务隔离），
    派发仍用服务端原始工具名；注解与破坏性提示透传给审批卡。
    """

    tools: list[Tool[Any]] = []
    for spec in specs:
        tool = Tool.from_schema(
            _make_tool_fn(runtime, spec.name),
            name=f"{prefix}__{spec.name}" if prefix else spec.name,
            description=spec.description,
            json_schema=dict(spec.json_schema),
            takes_ctx=True,
            sequential=True,
        )
        tools.append(replace(tool, requires_approval=True, annotations=spec.annotations))
    return tuple(tools)


@register_singleton
class InFlightApprovalTokens:
    """进程内在途审批 token 登记（停机快退用，不承载授权事实）。

    原生 ``wait_for_external_event`` 没有「列出所有等待者」的 API，故由 handler
    在 ``ask`` 中登记、等待结束即移除；组合根停机时对剩余 token 调
    ``fail_external_event``，让等待方立即以 ``ExternalEventError`` 收口，
    不阻塞 ``DBOS.destroy()``。已超时/已重放的 token 失败会抛 ``UserError``，
    此处容忍（目标状态已达成）。
    """

    _instance: ClassVar[Any] = None
    _tokens: ClassVar[set[str]] = set()

    def add(self, token: str) -> None:
        type(self)._tokens.add(token)

    def discard(self, token: str) -> None:
        type(self)._tokens.discard(token)

    def pending(self) -> tuple[str, ...]:
        return tuple(sorted(type(self)._tokens))

    def fail_all(self, reason: str) -> tuple[str, ...]:
        """对全部在途 token 触发失败，返回已发出失败的 token（便于诊断/测试）。"""

        tokens = self.pending()
        for token in tokens:
            try:
                fail_external_event(token, reason)
            except Exception:
                # 已超时/已重放/未注册的 token 无需再处理（目标状态已达成）。
                continue
        type(self)._tokens.clear()
        return tokens

    @classmethod
    def _reset_singleton(cls) -> None:
        cls._instance = None
        cls._tokens.clear()


def _operation_id(scope: ToolRunScope, tool_call_id: str) -> str:
    return stable_id("tool_operation", [scope.user_scope, scope.execution_id, scope.round_id, tool_call_id])


def _decision_id(scope: ToolRunScope, tool_call_id: str) -> str:
    return stable_id("tool_decision", [scope.user_scope, scope.execution_id, scope.round_id, tool_call_id])


def _descriptor_schema(descriptor: MCPToolDescriptor) -> Mapping[str, Any] | None:
    try:
        schema = json.loads(descriptor.schema_json)
    except (TypeError, ValueError):
        logger.warning("[ToolRuntime] tool schema is not json; tool not installed")
        return None
    if not isinstance(schema, Mapping):
        logger.warning("[ToolRuntime] tool schema is not an object; tool not installed")
        return None
    return schema


def _tool_annotations_from_hints(hints: Mapping[str, Any] | None) -> ToolAnnotations | None:
    """MCP 布尔提示 → 原生 ``ToolAnnotations``；全缺省即 ``None``（不猜默认值）。"""

    if not isinstance(hints, Mapping):
        return None

    def _hint(key: str) -> bool | None:
        value = hints.get(key)
        return value if isinstance(value, bool) else None

    annotations = ToolAnnotations(
        read_only=_hint("readOnlyHint"),
        destructive=_hint("destructiveHint"),
        idempotent=_hint("idempotentHint"),
        open_world=_hint("openWorldHint"),
    )
    if all(
        item is None
        for item in (
            annotations.read_only,
            annotations.destructive,
            annotations.idempotent,
            annotations.open_world,
        )
    ):
        return None
    return annotations


def _specs_from_catalog(catalog: tuple[MCPToolDescriptor, ...], *, allowed: frozenset[str]) -> tuple[ToolSpec, ...]:
    """逐条校验；非法 schema 的工具不装（不降低校验、不补默认字段）。"""

    specs: list[ToolSpec] = []
    seen: set[str] = set()
    for descriptor in catalog:
        if descriptor.name not in allowed:
            continue
        if descriptor.name in seen:
            raise AgentValidationError("duplicate_tool_name", "$.mcp.catalog")
        seen.add(descriptor.name)
        schema = _descriptor_schema(descriptor)
        if schema is None:
            continue
        description = schema.get("description")
        annotations = _tool_annotations_from_hints(descriptor.annotations)
        spec = ToolSpec(
            name=descriptor.name,
            description=description
            if isinstance(description, str) and description.strip()
            else f"MCP tool {descriptor.name}",
            json_schema=schema,
            annotations=annotations,
            destructive=annotations is not None and annotations.destructive is True,
        )
        try:
            validate_tool_schema(spec)
        except AgentValidationError:
            logger.warning("[ToolRuntime] tool schema is incomplete; tool not installed: %s", descriptor.name)
            continue
        specs.append(spec)
    return tuple(specs)


def _manifest_mcp_selection(manifest_text: str) -> tuple[MCPServiceIdentity, ...]:
    """冻结 manifest → 显式 MCP 选择（缺失/空数组一律零选择，不猜全部允许）。"""

    decoded = decode_json_doc(manifest_text)
    if not isinstance(decoded, Mapping):
        return ()
    shared = decoded.get("shared")
    section: Mapping[str, Any] = shared if isinstance(shared, Mapping) else decoded
    raw = section.get("mcp_selection")
    if not isinstance(raw, list):
        return ()
    return tuple(
        decode_mcp_service_identity(item, f"$.manifest.mcp_selection[{index}]") for index, item in enumerate(raw)
    )


def _service_tool_prefix(identity: MCPServiceIdentity) -> str:
    """多服务暴露名命名空间：可读 slug + 身份稳定摘要（避免跨服务重名）。"""

    slug = "".join(ch if ch.isalnum() else "_" for ch in identity.service_id.strip().lower()).strip("_")[:20]
    return f"mcp_{slug or 'svc'}_{sha256_hex(identity.stable_key().encode('utf-8'))[:8]}"


@dataclass(frozen=True, slots=True)
class ToolRuntimeGroup:
    """多个已启连 MCP 服务的工具装配与审批路由（各自独立授权/边界/审计）。"""

    members: tuple[tuple[str, ToolRuntime], ...]

    def build_tools(self) -> tuple[Tool[Any], ...]:
        tools: list[Tool[Any]] = []
        for prefix, runtime in self.members:
            tools.extend(build_runtime_tools(runtime.specs, runtime, prefix=prefix))
        return tuple(tools)

    async def handle_deferred_tool_calls(
        self, ctx: RunContext[Any], requests: DeferredToolRequests
    ) -> DeferredToolResults | None:
        """按暴露名前缀把审批请求路由到所属服务；未知前缀按不可派发拒绝。"""

        if requests.calls or not requests.approvals:
            return None
        grouped: dict[str, list[ToolCallPart]] = {prefix: [] for prefix, _runtime in self.members}
        approvals: dict[str, bool | ToolApproved | ToolDenied] = {}
        for call in requests.approvals:
            target = next(
                ((prefix, runtime) for prefix, runtime in self.members if call.tool_name.startswith(f"{prefix}__")),
                None,
            )
            if target is None:
                approvals[call.tool_call_id] = ToolDenied(AgentErrorCode.INPUT_INVALID.value)
                continue
            prefix, _runtime = target
            grouped[prefix].append(replace(call, tool_name=call.tool_name[len(prefix) + 2 :]))
        batches: list[DeferredToolRequests] = []
        runtimes: list[ToolRuntime] = []
        for prefix, runtime in self.members:
            if not grouped[prefix]:
                continue
            runtimes.append(runtime)
            batches.append(
                DeferredToolRequests(
                    approvals=grouped[prefix],
                    validated_args={
                        call.tool_call_id: dict(requests.validated_args.get(call.tool_call_id, {}))
                        for call in grouped[prefix]
                    },
                )
            )
        results = await asyncio.gather(
            *(runtime.handle_deferred_tool_calls(ctx, batch) for runtime, batch in zip(runtimes, batches, strict=True))
        )
        calls: dict[str, Any] = {}
        metadata: dict[str, dict[str, Any]] = {}
        answered_by: dict[str, str] = {}
        for result in results:
            if result is None:
                continue
            approvals.update(result.approvals)
            metadata.update(result.metadata)
            calls.update(result.calls)
            answered_by.update(result.answered_by)
        return DeferredToolResults(approvals=approvals, metadata=metadata, calls=calls, answered_by=answered_by)


def build_tool_runtime_factory(*, dao: ToolRuntimeDao, lifecycle: MCPServiceLifecycle) -> ToolRuntimeFactory:
    """构造逐叶工具工厂：按**冻结 manifest 的 MCP 选择**并发装配（**绝不自动启连**）。

    - 读取本执行权威受理 manifest 的 ``mcp_selection``（服务身份集合，缺省零选择）；
    - 只装配其中「本进程显式启连 + 有授权 + 目录摘要未漂移」的服务；未连接/无授权
      /漂移的服务贡献零工具，不猜测、不自动建连；
    - 单服务保持原暴露名（兼容既有审批/事件）；多服务按 ``PrefixTools`` 语义加
      命名空间前缀，避免同名工具相互覆盖且审批可路由回各自授权域；
    - 审批唤醒仍由原生 ``wait_for_external_event`` 承担，人答侧 ``deliver_answer``
      调 ``resolve_external_event``；组合根不再需要进程内等待登记。
    """

    async def _factory(scope: ToolRunScope) -> ToolRuntime | ToolRuntimeGroup | None:
        manifest = await dao.read_authoritative_manifest(user_scope=scope.user_scope, execution_id=scope.execution_id)
        if manifest is None:
            return None
        selected = _manifest_mcp_selection(manifest)
        if not selected:
            return None
        members: list[tuple[str, ToolRuntime]] = []
        for identity in selected:
            if not lifecycle.is_connected(identity):
                continue
            sets = lifecycle.tool_sets(identity)
            if sets is None:
                continue
            members.append(
                (
                    _service_tool_prefix(identity),
                    build_tool_runtime(
                        dao=dao,
                        manager=lifecycle.manager,
                        identity=identity,
                        scope=scope,
                        role_tools=sets.role_tools,
                        request_tools=sets.request_tools,
                        permission_tools=sets.permission_tools,
                        boundary=DaoToolBoundaryPort(
                            dao=dao, user_scope=scope.user_scope, execution_id=scope.execution_id
                        ),
                    ),
                )
            )
        if not members:
            return None
        if len(members) == 1:
            return members[0][1]
        return ToolRuntimeGroup(tuple(members))

    return _factory


def _approval_timeout_ceiling(manager: SharedMCPConnectionManager, identity: MCPServiceIdentity) -> float:
    """审批等待上限：不超出单次工具 deadline，也不超出决定 TTL。"""

    ceiling = _TOOL_DECISION_TTL.total_seconds()
    deadline_reader = getattr(manager, "tool_deadline_s", None)
    if callable(deadline_reader):
        ceiling = min(ceiling, float(cast(float, deadline_reader(identity))))
    return max(0.0, ceiling)


def build_tool_runtime(
    *,
    dao: ToolDecisionDao,
    manager: SharedMCPConnectionManager,
    identity: MCPServiceIdentity,
    scope: ToolRunScope,
    role_tools: Iterable[str],
    request_tools: Iterable[str],
    permission_tools: Iterable[str],
    boundary: ToolBoundaryPort,
) -> ToolRuntime:
    """冻结目录 + 允许集 → 校验/装工具；空允许集返回零工具（合法形态）。"""

    catalog = manager.frozen_catalog(identity)
    service_tools = tuple(sorted(descriptor.name for descriptor in catalog))
    allowed = frozenset(
        resolve_tool_allowlist(
            service_tools=service_tools,
            role_tools=role_tools,
            request_tools=request_tools,
            permission_tools=permission_tools,
        )
    )
    specs = _specs_from_catalog(catalog, allowed=allowed)
    dispatcher = MCPToolDispatcher(
        manager=manager,
        validator=JsonSchemaToolValidator(),
        grants=DaoToolGrantPort(dao),
        boundary=boundary,
    )
    return ToolRuntime(
        dispatcher=dispatcher,
        catalog=catalog,
        connection_generation=manager.connection_generation(identity),
        identity=identity,
        scope=scope,
        role_tools=tuple(role_tools),
        request_tools=tuple(request_tools),
        permission_tools=tuple(permission_tools),
        service_tools=service_tools,
        audit_scope=manager.audit_tool_scope(identity),
        dao=dao,
        boundary=boundary,
        specs=specs,
        approval_timeout_s=_approval_timeout_ceiling(manager, identity),
    )
