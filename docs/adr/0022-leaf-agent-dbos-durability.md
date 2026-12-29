# ADR-0022: 叶 Agent 接入 DBOSDurability 与跨重启持久外部事件等待

- 状态：已接受（Accepted；3-1 / 3-2 / 3-3 已实施）
- 日期：2026-12-11
- 决策人：架构维护者
- 关联：`reviews/pydantic-ai upgrade2.80.md` §三#10 / §五 Phase 3、ADR-0017（版本单一来源）、ADR-0019（主回合重置压缩）、`services/agent_service/workflows.py`、`services/agent_service/leaf_runtime.py`、`services/agent_service/leaf_agent.py`、`services/agent_service/tool_runtime.py`、`services/agent_service/data_consent.py`、`services/agent_service/runtime.py`、`services/agent_service/recovery.py`

## 背景与问题（Context）

叶执行当前把**整轮 Agent 运行**放在单个 DBOS step `agent_leaf_execute` 内（`run_leaf_workflow` → `execute_leaf_step`）。三处人审等待——工具审批（`ToolRuntime._resolve_approval`）、叶内追问（harness `AskUser`）、资料许可（`wait_for_data_consent_approval`）——都通过 `pydantic_ai.external_events.wait_for_external_event` 在**进程内**挂起，并靠 `InFlightApprovalTokens` / `InFlightDataConsentWaits` 登记令牌，停机时 `fail_external_event` 快退。

已核实的锁定版本事实（`dbos 3.7.0` / `pydantic-ai 2.80.0` / `pydantic-ai-harness 0.80.0`，逐源码核验）：

1. 框架的 DBOS 等待器只在**工作流代码**中安装：`DBOSDurability.wrap_run` 以 `external_event_scope(DBOSExternalEventWaiter(self.name))` 包裹运行，判定条件为 `in_workflow_code() = DBOS.workflow_id is not None and DBOS.step_id is None`（`pydantic_ai/durable_exec/dbos/_utils.py`）。本项目 Agent 跑在 step 内 ⇒ 该条件恒为假，框架等待器**不会启用**，即使给 Agent 挂上 `DBOSDurability`。
2. `DBOSExternalEventWaiter.wait` 先生成一个 `uuid4().hex` 事件键（记录为 step），令牌为 `f"{workflow_id}:{event_key}"`，随后 `DBOS.recv_async("pydantic_ai__external_event:<key>", timeout_seconds=...)`；无超时按 100 年计。
3. 答复侧为 `pydantic_ai.durable_exec.dbos.resolve_external_event(token, payload, *, client: DBOSClient | None = None)` / `fail_external_event(...)`，内部以 `idempotency_key=topic` + `WorkflowSerializationFormat.PORTABLE` 发送，首个答复生效。
4. `HandleDeferredToolCalls` 的 `handle_deferred_tool_calls` 钩子中的等待被官方显式支持（`wait_for_external_event` 文档：钩子内等待会应用 `InFlightOnEnd`），`ask` 由等待器放进一个 DBOS step 执行。
5. 启动隔离已把 `SUSPENDED` 归入在途并取消（`services/agent_service/recovery.py` 的 `STARTUP_ACTIVE_STATUSES`），恢复仍需人工 `resume_workflows`；因此持久等待**不改变**重启后的恢复流程，只是让恢复从等待点继续，而不是重跑整轮模型。

当前崩溃语义（已具备，作为对照基线）：进程崩溃 → step 未落盘 → 恢复时 DBOS 重试 `agent_leaf_execute` → 整轮重跑；工具决定与叶追问在重放时**刷新 `resume_token`**（`agent_dao.save_tool_decision` 的 pending 分支、`save_leaf_question_decision`），资料许可按 `consent_id` 重新登记，故人答仍能唤醒。缺口是：重跑整轮模型/工具，成本与延迟高，且等待本身不跨进程存活。

## 决策（Decision）

**采纳方案 A：把叶 Agent 运行提升为 DBOS 工作流代码，挂载 `DBOSDurability`，使三处等待统一走框架的持久外部事件；退役两个进程内登记表。**

### D1. 运行位置与职责边界

- `run_leaf_workflow` 的工作流体负责：解码载荷 → 身份核验 → 叶组装与运行（含资料许可等待、模型回合、工具审批、追问）→ 终态事实。**Agent 运行不再包在 `execute_leaf_step` 内**；`execute_leaf_step` 仅为在途旧 workflow 的恢复保留（录制中已有该 step，重放按原名取记录输出）。
- **收窄方案（3-1 实施结论）**：不新增 `agent_leaf_plan` / 取数 step 拆分，叶运行整体在 workflow 代码执行。理由是既有写操作都**按身份幂等**（`save_research_result` 同身份同摘要零新版本、`save_tool_decision` / `save_leaf_question_decision` 的 pending 分支刷新 `resume_token`、`save_tool_result` 按 `operation_id` 覆盖），重放不产生新版本；仅模型请求 / MCP IO 由 `DBOSDurability` 记为 step，纯函数装配（配置读取、Profile / 能力装配）在 workflow 代码重算，不跨 step 传服务对象。
- 新增叶终态 step `agent_leaf_terminal`（稳定名），把 `NodeOutcome` wire 作为 step 输出落盘；父的 `_leaf_step_evidence` 优先读该 step、回退旧 `agent_leaf_execute`（只读兼容）。`AGENT_WORKFLOW_CODE_REVISION` 升 `"7"`，隔离升级前后的在途工作流。

### D2. 冻结时钟与预算

- 期限仍由派发侧冻结路由的 `total_timeout_seconds` 派生（`loop.time() + total`），**每次重放在 workflow 代码重新解析绑定即自然获得新预算**（`resolve_agent_model_binding` 在绑定解析时求值），无需把期限写成 step：step 名不含输入哈希、重放按名+序取记录输出、不校验输入，因此重算的期限值不同是安全的。
- 新增 `LeafBudgetClock`（`services/agent_service/leaf_runtime.py`）：在绝对期限上叠加**外部等待补偿**，`extend(elapsed)` 只放宽不缩短、拒绝非有限 / 非正数。工具审批与叶内追问的实测等待时长经模块级 `ContextVar`（`set_current_leaf_budget` / `extend_current_leaf_budget`）顺延预算，使期限只度量叶自身计算；资料许可等待发生在时钟创建之前，其时长天然不计入预算。
- **移除外层 `agent.run(timeout=...)`**，改为按模型请求的 `model_settings['timeout']`（`require_leaf_turn_timeout`，携带时钟时以时钟剩余为准）派生；`RunTimedOut → LEAF_DEADLINE_EXHAUSTED` 的映射保留。收尾余量（`_leaf_wrap_up_timeout_margin`）同样取时钟剩余。

### D3. 三处等待的统一语义

- **工具审批**：`ToolRuntime.handle_deferred_tool_calls` 在 `DBOSDurability.wrap_run` 作用域内，`wait_for_external_event` 走 `DBOSExternalEventWaiter`；`ask`（决定落库 + 准入计数）由等待器放进 step 执行一次，重放不再调用。进程内 `InFlightApprovalTokens` 与停机 `fail_all` 已在 3-2 删除。
- **叶内追问**：`AskUser` 的令牌答主不变（落库并返回 `None`），等待自动持久化；发令牌时按 TTL 顺延预算（保守上界，答复早到则少顺延）。答复解析已由 3-2 的 `answer_events.resolve_native_answer_event` 按令牌形态分流到 DBOS 令牌（T2 跨重启验证）。
- **资料许可**：等待发生在 `agent.run` 之前，**仍在 `DBOSDurability` 作用域之外**。3-2 以自建持久等待实现：令牌按「叶 workflow 身份 + `consent_id`」确定性派生（`<leaf_workflow_id>:<32hex>`，与 DBOS 外部事件键同构），workflow 重放与答复侧（另一进程）复算同一令牌，故**不写决定载荷、不新增表/列**；workflow 代码内用 `DBOS.recv_async("pydantic_ai__external_event:<key>", suspend=False)` 等待，非 workflow 代码（装配 / 单测 / 旧在途）退回进程内 future。答复经 `AnswerEventResolver` 端口按令牌形态分流（见 D4）。
- **答复解析端口**：工具审批 / 叶内追问的 `resume_token` 现为持久令牌；服务层 `_deliver_native_answer` 经 `answer_events.resolve_native_answer_event` 分流——持久令牌 → 引擎 `resolve_external_event`（DBOS 消息），旧进程内令牌 → pydantic-ai 进程内解析；引擎未运行 / 令牌非法 / workflow 不存在按「无等待者」收口（未唤醒），workflow 已终态时消息可能无消费者、按已交付容忍——两者都不把已消费答复改写为失败，也不把「消息已交引擎」谎报为「确有等待被唤醒」。

### D4. 退役进程内登记表

- 删除 `InFlightApprovalTokens`、`InFlightDataConsentWaits` 及组合根 `fail_all("runtime_closing")` 调用（**3-2 已执行**）；三处等待统一由持久执行承载。
- **关闭语义（3-2 决策）**：应用关闭门（`launched_workflows_in_flight`）要求 workflow 终态才释放引擎，而持久等待在 `DBOS.recv_async` 期间为 PENDING。故关闭前置改为**按原生事实取消在途 root+leaf**（`DBOSClient.cancel_workflows_async`，与启动隔离同一机制）：等待转为 CANCELLED 终态，关闭门随即就绪；CANCELLED 已属恢复清单内状态，下次启动按既有「启动隔离 + 人工恢复」复接。取消失败不伪造终态（关闭门继续如实阻断）。
- 保留「答复已消费但等待已超时 / workflow 已取消」的容忍分支：发送侧对 `UserError` / `DBOSException`（含 `DBOSNonExistentWorkflowError`）记警告并按已交付收口（与现状同义）。

### D5. 并发与重放确定性

- `handle_deferred_tool_calls` 对多个审批**按 `tool_call_id` 排序后顺序处理**（3-1 已实施）：并发 `wait_for_external_event` 会并发占用 DBOS step 位次，重放时位次可能漂移；顺序化以确定性换吞吐（审批天然串行呈现）。
- 事件流按**能力级绑定**（3-1 已实施）：`DBOSDurability(event_stream_handler=...)` 在构造时绑定，`agent.run` 不再传 run 级 handler；否则事件只能在每个模型请求结束后重放，UI 失去逐片流式。

### D6. 准入计数幂等

3-1 曾把 `ToolRuntime._resolve_approval` 的 `admit_usage` 移入等待器的 `ask` 单元（等待器保证 `ask` 记录一次、重放不再调用）。但 DBOS step 是**至少一次**：进程在「准入计数已提交、决定未提交」或「决定已提交、step 结果未落盘」时崩溃，恢复重跑 `ask` 仍会重复计数。

3-4 改为**单一事务的合并 DAO**：`AgentDao.admit_usage_and_save_tool_decision` 在同一个 `engine.begin()` 内先按 `(user_scope, decision_id)` 读既有决定——已存在即返回原事实且**零计数**（同一提交保证「有决定 ⇔ 已准入」）；不存在才在 guard → execution 锁序下做准入判定、计数，并写决定与 `prepared` operation。额度拒绝或并发插入冲突整体回滚，不残留计数。既有决定读取不持行锁，避免与 `claim_tool_dispatch`（guard → execution → 决定）形成反向锁序；并发重放由决定表唯一约束兜底。未进入人答的早期拒绝（参数非法 / 未知工具 / 来源禁用）仍不计数——它们没有产生待审批的工具调用入口。

## 分阶段实施

| 阶段 | 内容 | 产出 |
|---|---|---|
| **3-0 Spike（已完成，未改生产路径）** | 隔离 worktree 内用桩模型验证：① `DBOSDurability` 在注入引擎 + `run_migrations=False` + `listen_queues([])` 下可运行；② 钩子内等待生成 `workflow_id:key` 令牌并可解析；③ 杀掉进程后重放不重复调用模型；④ 事件流 handler 的绑定位置；⑤ 并发审批运行期行为 | 已完成，结果见上节；S1/S2/S3/S4/S5 全部通过（S4 需能力级绑定；S5 重放位次未验证，按 D5 顺序化） |
| **3-1 叶运行上提 + 持久执行（已完成）** | 叶运行从 `agent_leaf_execute` step 提升到 workflow 代码；挂载 `DBOSDurability`（能力级事件流）；移除 run 级 timeout，改按 `model_settings['timeout']` + `LeafBudgetClock` 吸收人答等待；新增 `agent_leaf_terminal` 终态 step 与证据读取优先级；审批按 `tool_call_id` 顺序处理并把准入计数移入 `ask`；`AGENT_WORKFLOW_CODE_REVISION` 升 `"6"` | 叶运行在 workflow 代码中，工具审批 / 追问等待跨进程持久；父 DAG/证据语义单测全绿 |
| **3-2 资料许可持久化与退役（已完成）** | 资料许可等待改为持久（令牌按 workflow 身份 + `consent_id` 确定性派生）+ `AnswerEventResolver` 端口分流；删除 `InFlightApprovalTokens` / `InFlightDataConsentWaits` 与停机快退，关闭前置改为取消在途 workflow | 三处等待全部持久；服务层答复链路单测 |
| **3-3 验收与门禁** | 真 PG + 真进程集成测试（见下 T1–T5）；ruff / pre-commit / pyright / 定向 pytest；`check_docs_consistency.py` | 验收证据、Plans.md 与 ADR 索引更新 |

## 3-0 Spike 验证结果（2026-12-11）

环境：`dbos 3.7.0` / `pydantic-ai 2.80.0` / `pydantic-ai-harness 0.80.0`；真实内置 PostgreSQL（sidecar）+ 真进程崩溃重启；桩模型为 `FunctionModel`，不触网。

| 编号 | 场景 | 结果 |
|---|---|---|
| S1 | `DBOSDurability` 在本项目宿主组装（注入 runtime 引擎、`run_migrations=False`、`listen_queues([])`）下运行 | 通过：workflow 正常启动与完成 |
| S2 | `HandleDeferredToolCalls` 钩子内 `wait_for_external_event` 生成 `workflow_id:<32hex>` 令牌，`resolve_external_event(token, {"approve": True})` 唤醒 | 通过：答复后 <1s 内通知行 `consumed=true`，workflow 转 SUCCESS，桩模型 2 次调用、受审工具恰好 1 次 |
| S3 | 等待中杀掉进程 → 新进程重新组装 → 取消 + `resume_workflows_async` → 重放 → 答复 | 通过：重放**未重新调用模型**（崩溃前 1 次，重放后仍 1 次），答复后补第 2 次模型调用并落 `done`，工具恰好 1 次 |
| S4 | 事件流 | 通过（需在能力构造时绑定）：`DBOSDurability(event_stream_handler=...)` 收到 4 条事件；**按运行传入 `event_stream_handler=` 的路径在 spike 中挂起**，对应 D5 的「构造时绑定」要求 |
| S5 | 一次钩子内两个并发审批等待（`asyncio.gather`） | 通过（运行期）：两个令牌均可解析、两个工具各执行一次；**重放下的 step 位次稳定性未验证**，故 D5 仍强制顺序化 |

关键结论（回填设计）：

1. **等待状态是 PENDING 而非 SUSPENDED**：框架 `DBOSExternalEventWaiter` 用 `recv_async(..., suspend=False)`；不占模型计算，但也不是「零线程」。
2. **重启不会自动恢复 PENDING workflow**：spike 中重新 launch 打印 `No workflows to recover`，必须显式取消 + `resume_workflows_async`（与生产「启动隔离 → 人工恢复」一致）；恢复后从等待点继续，不重跑模型回合。
3. **事件流必须能力级绑定**：按运行传入 `event_stream_handler` 会走 legacy 包装路径并在 spike 中挂起；3-1 必须改为 `DBOSDurability(event_stream_handler=...)`。
4. **答复侧客户端路径待定**：spike 用进程内 `resolve_external_event`（`DBOS.send_async`）验证；`DBOSClient`（`use_listen_notify=False`）的唤醒延迟未在最终脚本中单测，3-2 需用真 PG 验证「答复后 <1s 唤醒」，必要时答复侧加重试或改用进程内发送。
5. **并发等待运行期可用**，但重放位次风险未证伪；保持 D5 顺序化，3-1 以单测锁定「多审批按 `tool_call_id` 排序」。

### 3-1a 前置验证结果（2026-12-11）

同一「真 PG + 真进程崩溃重启」脚本验证三项前置：

| 项 | 结论 |
|---|---|
| 墙钟期限 + step 判定 | 通过：`leaf_plan` / `deadline_check_1` 各只执行 1 次；重启重放**不重新求值**墙钟；`resume_extra` 记录等待时长并延长期限后，`deadline_check_2` 在「原期限已过（TTL 6s，实际等待 11s）」时仍通过 |
| 钩子内 step | 通过：`before_model_request` 内 `DBOS.run_step_async("boundary_read")` 在每个模型请求前执行；两次模型请求共 2 次读，重启重放**未重复**执行（计数 2 而非 3+） |
| 自定义模型自动发现 | 通过：自定义 `Model` 子类（非 `FunctionModel`）被 `DBOSDurability` 自动发现，无需 `models=` 注册；重放未重新调用模型（2 次调用不变） |

**3-1a 新发现（3-1 已改）**：`agent.run(timeout=remaining)` 是**外层单一超时**，在等待开始前已启动，人类等待（本例 11s）会直接计入并可能先于期限判定触发 `RunTimedOut`；spike 未设外层 timeout 因而未暴露。3-1 已改为「按模型请求的 `model_settings['timeout']` + 工具级超时」，移除外层 run timeout，并以 `LeafBudgetClock` 吸收人答等待；`RunTimedOut → LEAF_DEADLINE_EXHAUSTED` 映射保留。



**其余静态审计发现的前置阻塞**：

- **外层 run timeout 仍计入人类等待**（3-1 已解决：移除外层 run timeout，改按请求超时 + 预算时钟）。
- **每模型请求的边界守卫读库**：`ResearchAdmissionGuard`（`services/agent_service/capability_wiring.py`）在 `before_model_request` 中 `read_boundary_source_keys`。3-1 未把该读改为 `DBOS.run_step_async`：重放会重复执行这次**只读**查询（无状态变更，判定仍按当次来源事实），列入 3-3 复核。
- **打包**（3-1 已补）：`AStockScreener.spec` 已补 `pydantic_ai.durable_exec.dbos`。
- **答复解析端口**：`DBOSClient`（`use_listen_notify=False`）的唤醒延迟未最终验证；3-2 需真 PG 断言「答复后 <1s 唤醒」，否则加答复侧重试或改用进程内发送。

## 3-1 实施结果（2026-12-11）

| 变更 | 位置 | 要点 |
|---|---|---|
| 叶运行上提 | `workflows.run_leaf_workflow` | workflow 代码内 `LeafRuntimeRegistry.require()(context)`；`execute_leaf_step` 仅保留旧在途兼容 |
| 终态证据 | `workflows.record_leaf_terminal` / `_leaf_step_evidence` | 新增 `agent_leaf_terminal` step；证据优先终态、回退旧执行 step |
| 持久执行能力 | `leaf_agent.run_leaf_agent` | `capabilities += DBOSDurability(event_stream_handler=...)`；`agent.run` 删除 `timeout=` 与 `event_stream_handler=` |
| 预算时钟 | `leaf_runtime.LeafBudgetClock` | 运行期 `ContextVar`；审批 / 追问等待按实测时长顺延；顾问连接共享同一时钟 |
| 数据许可 | `leaf_runtime.build_leaf_runner._run` | 时钟在许可等待之后创建（重新解析的期限已按此刻重算，不二次补偿） |
| 审批顺序化 | `tool_runtime.handle_deferred_tool_calls` | 按 `tool_call_id` 排序顺序处理；`admit_usage` 移入 `ask` 单元（3-4 进一步改为与决定落库同一事务，见 D6） |
| 版本与打包 | `app/agent_wiring.py` / `AStockScreener.spec` | 修订号 `"7"`（3-1 起 `"6"`，3-2 答复协议变更再升）；`pydantic_ai.durable_exec.dbos` 进 hiddenimports |

**3-1 未覆盖（留 3-2 / 3-3）**：

1. 资料许可等待仍为进程内（发生在 `DBOSDurability` 作用域外），未跨进程持久（3-2 已完成）；
2. `InFlightApprovalTokens` / `InFlightDataConsentWaits` 与停机 `fail_all` 未退役（答复分流前退役会让旧答复链路断链；3-2 已随分流同批退役）；
3. 答复解析仍走进程内 `resolve_external_event`，未接入 `AnswerEventResolver`（3-2 已完成）；
4. T1–T5 的真 PG + 真进程崩溃重启集成测试未执行（本轮只有单测）；
5. 每次重放都会重跑 workflow 代码里的读库（`attest`、权限/记忆读取等）：写入按身份幂等，但**边界事实摘要可能在重放时因来源状态变化而与录制不同**；该摘要只进入审批元数据，不参与工具派发准入（派发前仍按持久事实全量重核），故不构成越权，列入 3-3 的复核项。

## 3-2 实施结果（2026-12-11）

| 变更 | 位置 | 要点 |
|---|---|---|
| 答复事件分流端口 | `services/agent_service/answer_events.py` | `is_durable_event_token` + `resolve_native_answer_event`：持久令牌 → DBOS `resolve_external_event`；旧令牌 → 进程内解析；`UserError` / `DBOSException` 按无等待者收口 |
| 服务层答复链路 | `service.AgentService._deliver_native_answer` | 移除进程内 `resolve_external_event` 直调，改经分流端口（答复消费/交付语义不变） |
| 资料许可持久等待 | `data_consent.wait_for_data_consent_approval` / `resume_data_consent_wait` | 令牌 = 叶 workflow 身份 + `consent_id` 确定性 32hex 键；workflow 代码内 `DBOS.recv_async`（`suspend=False`），非 workflow 代码进程内 future 回退；只认 `{'payload': {'approve': true}}` |
| 许可令牌接线 | `leaf_runtime.build_leaf_runner._run` | 按 `context` 派生持久令牌传入等待；时钟仍在许可等待之后创建（等待不计入模型预算） |
| 决策中心唤醒 | `decision_center_view_model._resume_consent_wait` | 改为 `await` 并经持久令牌唤醒；无节点身份/未装配时无操作，不伪造唤醒 |
| 退役登记表 | `tool_runtime` / `data_consent` / `services/agent_service/__init__` | 删除 `InFlightApprovalTokens`、`InFlightDataConsentWaits`；审批等待的 `ask` 仍只登记决定与准入计数，不再登记进程内 token |
| 关闭前置 | `app/agent_wiring._cancel_in_flight_workflows` + `_LaunchedWorkflowLedger.in_flight_ids/cancel` | 替代 `fail_all("runtime_closing")`：`verify()` 后在途 root+leaf 调 `cancel_workflows_async(cancel_children=False)`（有界）；失败只告警、不伪造终态 |
| 版本与粒度 | `app/agent_wiring.AGENT_WORKFLOW_CODE_REVISION` | 升 `"7"`：答复/等待协议变更，隔离升级前后的在途工作流 |

**3-2 单测**：令牌形态分流（持久/进程内/无等待者）、资料许可确定性键与令牌、DBOS 消息只认 approve 载荷、令牌与 workflow 身份不符即零放行、`resume` 经端口路由、关闭前置取消在途（成功放行 / 取消失败继续阻断）、退役后引用清零。

## 3-3 实施结果（2026-12-11）

| 验收项 | 位置 | 结果 |
|---|---|---|
| 真进程崩溃宿主 | `tests/integration/_agent_durable_wait_host.py` | 组装运行时 → 派发 workflow → 到达等待点后 `os._exit(1)`；T1/T2 另落决定行、T4 以模型标记行数证明副作用已落盘；宿主与父测试共享同名 workflow 注册 |
| T1 工具审批跨重启 | `tests/integration/test_agent_durable_waits.py::TestDurableToolApproval` | 通过：崩溃前模型 1 次、工具 0 次；恢复重放到等待点（模型计数不变）→ 人答事务 → 答复唤醒 → SUCCESS；模型 2 次、工具恰好 1 次 |
| T2 叶内追问跨重启 | `TestDurableLeafQuestion` | 通过：生产 `build_leaf_ask_user` 令牌答主落库 → 重启恢复 → `resolve_native_answer_event` 唤醒 → SUCCESS；追问决定 1 行、模型 2 次、答复后未重复调用模型 |
| T3 资料许可跨重启 | `TestDurableDataConsent` | 通过：确定性令牌 + `DBOS.recv_async` → 重启恢复 → `resume_data_consent_wait` 唤醒；只产生 1 次 `consent:approved`，重复答复无第二次副作用 |
| T4 无等待控制组 | `TestDurableNoWaitControl` | 通过：模型 step 落盘后崩溃；恢复重放模型仍只 1 次、句柄取回原输出 `hello`，`resumed` 仅 1 次 |
| T5 证据链回归 | `TestLeafTerminalProjection` | 通过：SUCCESS 输出解码为 `ended`（`exit_verified=True`）；ERROR → `failed/leaf_workflow_error`；CANCELLED 无落盘 → `unknown/leaf_workflow_exit_unverified`（票据不放空）；`MAX_RECOVERY_ATTEMPTS_EXCEEDED` → `failed/leaf_workflow_recovery_exhausted` |

**实跑**：`python -m pytest tests/integration/test_agent_durable_waits.py -q` → **5 passed, 60.90s**（真实内置 PostgreSQL 16 sidecar + 真子进程硬崩溃，非模拟）。答复 → 终态以 `<10s` 断言（含批准后的模型回合）；「<1s 唤醒」的精确毫秒级证据已由 3-0 spike S2 给出（进程内 DBOS 消息，答复后 <1s `consumed=true`），本片不再重复毫秒断言以避免 CI 抖动。

### 3-3 门禁实跑

| 门禁 | 结果 |
|---|---|
| `ruff check .` / `ruff format --check .` | 通过（1530 files already formatted） |
| `pyright`（新增/改动源与集成测试） | 0 errors, 0 warnings |
| `pre-commit run --all-files` | 全部 hook 通过（含 Pyright / 弱断言扫描 / docs / 红线 / import-linter；期间修复 2 处新增弱断言为强断言） |
| `scripts/check_docs_consistency.py --check --scope all` | PASS（含 ADR 索引完整性） |
| 定向回归 | `test_agent_leaf_runtime` 65 passed；agent 相关 7 个单测文件 449 passed |
| `pyinstaller AStockScreener.spec` | Build complete（~9 分钟）；xref 含 `pydantic_ai.durable_exec.dbos` / `dbos` / `_agent` / `_durability` |
| 打包产物 `AStockScreener.exe --smoke-test` | exit=0，输出 `AStockScreener smoke check OK` |

## 3-4 残留风险修复（2026-12-11）

3-3 留下的两项残留已直接修复（未登记技术债）：

| 残留 | 位置 | 修复 |
|---|---|---|
| DBOS step 至少一次导致的准入重复计数 | `data/persistence/daos/agent_dao.py` / `services/agent_service/tool_runtime.py` | 新增 `admit_usage_and_save_tool_decision`：单事务内「先读既有决定（零计数短路）→ 准入判定与计数 → 写决定与 `prepared` operation」；`tool_runtime.ask` 改调合并方法。抽出 `_admit_usage_in_conn` / `_prepare_tool_decision` / `_read_existing_tool_decision` / `_save_tool_decision_in_conn` / `_insert_tool_decision` 共用，`admit_usage` / `save_tool_decision` 对外语义不变。无 schema 变更 |
| 压缩摘要子请求未 step 化 | `services/agent_service/capabilities.py` / `capability_wiring.py` | `build_summarizing_compaction` 新增 `summarization_capabilities` 透传（原 `OverflowCompactionBridge` 已在 2.81.0 升级中退役，溢出压缩由同一分层链承担）；叶压缩栈装配注入 `DBOSDurability(name="leaf_compaction_summary")`，使摘要 Agent 的模型请求成为同一 workflow 的 DBOS step。步骤名独立，避免与叶外层模型 step 冲突 |
| 步骤布局变更的在途隔离 | `app/agent_wiring.py` | `AGENT_WORKFLOW_CODE_REVISION` 升 `"8"`：叶 workflow 新增摘要模型 step，隔离升级前后在途工作流 |

**T6 验收（新增）**：`TestDurableCompactionSummary` —— 摘要写入 step 落盘后崩溃，恢复重放摘要模型仍只调用 1 次（marker `summary` 行数），workflow 代码重放 2 次、`resumed` 1 次。实跑：`pytest tests/integration/test_agent_durable_waits.py -q` → **6 passed, 64.29s**（含 T1–T5 回归）。单测：`test_agent_dao_tool_decision.py`（新决定计入 1 次工具调用、既有决定零计数零新行、额度拒绝两表均无写入）、`test_agent_capability_wiring.py`（分层压缩链的摘要层带 `DBOSDurability`；2.81.0 升级后溢出桥已退役，由同一分层链承担）与既有 tool runtime / capability 单测全部通过。

**实现要点（新发现的约束，供后续维护）**：

1. **T3 的 workflow ID 必须由 `leaf_workflow_id(...)` 派生**：`_wait_durable` 校验令牌与当前 `DBOS.workflow_id` 一致，自定义 ID 会被判为「非本叶身份」而零放行（测试已按生产派生规则构造）。
2. **宿主进程须使用 Selector 事件循环**：Windows 默认 Proactor 下 psycopg 异步连接直接拒绝；宿主模块导入时设置 `WindowsSelectorEventLoopPolicy`。
3. **DBOS 接管事件循环默认线程池**：`DBOS.destroy` 后 `asyncio.to_thread` 会撞上「cannot schedule new futures after shutdown」；测试在关闭运行时后复位默认执行器，避免污染共享 fixture。
4. **asyncpg 连接池不可跨 `asyncio.run` 复用**：种子事务与其引擎释放在同一事件循环内完成。
5. **workflow 体内普通写文件副作用重放会重复**（T4 的 `output` 标记 2 行）：验收断言以「step 内的副作用计数」（模型 / 工具）判定恰好一次，不以 workflow 代码副作用为准。
6. **压缩摘要 Agent 的模型请求不在叶 `DBOSDurability` step 内**：`SummarizingCompaction`（pydantic-ai-harness）在 `before_model_request` 内自建 `Agent(name='summarizing_compaction')` 并 `run()`，外层叶能力不会到达该摘要 Agent。**3-4 已修复**：经 `summarization_capabilities` 注入 `DBOSDurability(name="leaf_compaction_summary")`，摘要模型请求成为同一 workflow 的 step（分层压缩链与溢出桥同源装配）；T6 证明恢复重放不重复调用摘要模型。

### `ResearchAdmissionGuard` 重放只读查询复核

`DaoResearchBoundaryPolicyProvider.__call__` 在每次模型请求前 `read_boundary_source_keys(user_scope, execution_id)`：**纯只读**，不写任何事实，判定始终按当次来源状态（fail-closed），重放重复执行不改变结论、不产生重复副作用，且该查询不计入模型/工具副作用计数。**结论：维持现状，不 step 化**；升级触发：该读开始写入、或单次读成本进入热路径显著影响时，改为 `DBOS.run_step_async` 记录（注意届时需接受「重放取录制结果而非当次来源状态」的语义变化）。

## 3-5 可抢占 step 取消的证据链（2026-12-28）

**问题**：叶内模型回合以 `StepConfig(preemptible=True)` 登记（用户取消必须能立刻打断在途流式请求）。实测（真 DBOS 3.7.0 + 真 PG，`tests/integration/test_agent_leaf_cancel_evidence.py::TestPreemptibleCancelProbe`）：在途可抢占 step 被取消后**不写任何 step 行**，且取消后任何后续 step 都被拒绝（`DBOSWorkflowCancelledError`「Aborting function」）。因此「取消 → 无 `agent_leaf_terminal` 记录 → 父投影 `unknown` + `exit_verified=False`」会让父 DAG 票据**永久占用**（`unknown` 非终态，收敛循环永不结束）。

**决策**：新增叶启动证据 step `agent_leaf_started`（`record_leaf_started`，在叶运行之前登记，只解码核验载荷、不投影业务成果），父侧证据读取改为三值 `(已进入执行, 已有成果记录, 已落盘成果)`，取消态据此二分：

| 取消时的落盘事实 | 父投影 | 依据 |
|---|---|---|
| 有启动记录、无成果记录 | `failed` / `leaf_workflow_cancelled`，`exit_verified=True`（票据放空） | 取消语义保证可抢占 step 先被 cancel + await 才抛出；取消后 DBOS 拒绝任何后续 step，叶不可能再产出成果，故「无成果」即最终事实 |
| 无任何记录（启动隔离取消、从未执行） | `unknown` / `leaf_workflow_exit_unverified`，`exit_verified=False`（票据保持占用） | 无记录不能证明实际退出，不得报 `ended` 或放空树级额度（R21） |

**不变项**：未捕获 `CancelledError` 的传播路径不改写（R2）；`DBOSWorkflowCancelledError` 不在叶内被捕获后继续执行（取消后 DBOS 本身拒绝后续 step，捕获也无法收尾）；有落盘成果的取消/错误仍按真实成果投影（含 `partial`）。

**版本**：`AGENT_WORKFLOW_CODE_REVISION` 升 `"10"`——叶 workflow 步骤序列新增启动证据 step，须隔离升级前后的在途叶。

**验收**：`tests/integration/test_agent_leaf_cancel_evidence.py`（真 PG + 真 DBOS：探针两条 + 真实 `run_leaf_workflow` 取消收敛）；单测 `tests/unit/services/test_agent_workflows.py` 的启动证据/三值证据/取消二分投影用例。

## 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 工作流代码仍有隐藏非确定性（时钟、DB 读、MCP 目录、缓存键、事件流） | 重放错位/重复副作用 | 3-0 spike + step 化清单逐项审计；新增 workflow-side 确定性单测；不确定处一律 step 化，不用注释豁免 |
| 期限与人类等待预算 | 重放后立即超时、已批准任务失败 | 3-1a 已验证墙钟 epoch + step 判定 + 等待延长可行；3-1 移除外层 run timeout，改按请求/工具超时派生，并以重放单测锁定 |
| 冻结 step 名与证据链变更 | 在途工作流恢复失败或结论误报 | 新增 `agent_leaf_terminal`，旧 `agent_leaf_execute` 只读兼容；`AGENT_WORKFLOW_CODE_REVISION` 升版隔离；取消/错误路径按「无落盘 = 未核退出」处理（R04）；3-5 起以启动证据 step 区分「已进入执行但被取消（已核退出、票据放空）」与「从未执行（未知）」 |
| 并发审批 step 位次漂移 | 重放取到他人结果 | 审批顺序化（D5）；spike 验证 |
| 事件流 handler 兼容性 | 观察面丢失或重放错位 | 能力构造时绑定或显式禁用；不允许静默降级 |
| `admit_usage` 重复计数 | 额度与计费失真 | **3-4 已修复**：准入计数与决定/operation 落库合并为单事务（`admit_usage_and_save_tool_decision`），重放按 `decision_id` 命中既有决定即零计数；额度拒绝/并发冲突整体回滚，不残留计数（D6） |
| 资料许可令牌与既有 `consent_id` 索引冲突 | 唤醒不到等待者 | 3-2 已改为确定性派生（workflow 身份 + `consent_id`），等待侧校验令牌与当前 workflow 身份一致；答复按令牌形态分流；旧进程内令牌保留兼容分支直至旧在途清空 |
| 启动隔离取消 PENDING/SUSPENDED | 重启后不自动续跑（与现状一致） | 文档明确「人工恢复」；验收测试走「取消 + `resume_workflows`」路径 |

## 验收测试设计（可自动化）

1. **T1 工具审批跨重启**：叶执行至审批等待 → 工作流 PENDING；杀进程 → 重新组装 + launch → 启动隔离取消 → 人工恢复（`resume_workflows`）→ 工作流重放到等待点；答复令牌 → 工作流成功，工具**恰好执行一次**，桩模型调用计数跨重启不变。
2. **T2 叶内追问跨重启**：同上，答复经 `deliver_answer` 分流到 DBOS 令牌；断言追问决定消费一次、运行继续。
3. **T3 资料许可跨重启**：pending 许可 → 重启并恢复 → 批准 → 运行继续；断言许可只消费一次、零重复外发。
4. **T4 无等待控制组**：模型 step 落盘后杀进程；恢复重放不重复调用模型/工具（计数不变），终态与原执行一致。
5. **T5 证据链回归**：取消/工作流错误/恢复耗尽三种状态下，父对叶终态的投影与既有语义一致（有落盘按真实成果，无落盘报未知且票据不放空）。
6. **T6 压缩摘要子请求**：摘要 Agent 经 `summarization_capabilities` 注入 `DBOSDurability` 后，摘要模型请求成为 workflow step；摘要写入落盘后杀进程，恢复重放不重复调用摘要模型（计数不变）。

## 非目标（Non-goals）

- 不改变父研究 workflow 的一层 DAG 调度语义与票据额度闭环；
- 不引入 DBOS 自动恢复（仍以启动隔离 + 人工恢复为准）；
- 不改造主回合的等待与压缩链路（仅叶执行范围）；
- 不新增第二套应用镜像状态驱动调度（DBOS 仍是唯一持久执行推进器，语义不变）。

## 备选方案（否决理由）

- **方案 B：延迟请求 + 工作流级 `recv` 协议**（叶以 `DeferredToolRequests` 结束、下一 step 续跑）。可行且序列化负担小，但需要为三处等待分别改输出联合类型、历史续跑与答复协议，且 `AskUser` 需切到 `answerer=None` 的延迟模式；长期维护两套「暂停/续跑」语义，故不作为首选。
- **方案 C：保持进程内等待，仅补恢复集成测试**。零运行时风险，现有重放刷新令牌已能恢复；但等待本身不跨进程存活、每次恢复重跑整轮，不能满足 Phase 3 的「持久等待」目标，仅作为 3-0 spike 失败时的回退。

## 回滚

- 代码回滚即 revert 本方向 PR + 再次升版 `AGENT_WORKFLOW_CODE_REVISION`，旧在途按启动隔离取消、人工恢复；
- 数据面只新增 `agent_leaf_terminal` step 记录与（可能的）准入幂等键，不新增业务表；回滚后残留记录不被新代码读取。
