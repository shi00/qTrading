# ADR-0019: 主回合工作日志与重置压缩（Work Log + Reset Compaction）

- 状态：已接受（Accepted）
- 日期：2026-12-09
- 决策人：架构维护者
- 关联：ADR-0016（智能体权限例外）、[docs/flet/README.md](../flet/README.md)（不涉及 UI）、`services/agent_service/capability_wiring.py`、`pydantic_ai_harness`（锁定版本见 `pyproject.toml`）

## 背景与问题（Context）

主回合（讨论 / 计划）在单个受治理回合内可能经历多轮模型请求与只读工具调用。现有压缩栈只在上下文窗口已知时挂载 `TieredCompaction([ClearToolResults(), SlidingWindowCompaction(receipts=True)])`：

- 最便宜的一级清空工具结果正文；
- 第二级滑窗裁剪历史（保留回执）。

两级都只做「减量」，历史被裁剪后模型无法再取回已读取的工具结果，只能重复调用工具；极端情况下（工具结果密集或单轮工具输出较大）滑窗仍不足以压到目标，回合可能继续逼近窗口上限。

上游 harness 提供两项正交能力：

- `WorkLog`：按会话记录每次工具调用及其完整结果（以及模型文本回复），并暴露 `search_work_log` / `read_work_log` 两个工具供模型按需取回；
- `ResetCompaction`：在触发条件成立时把历史清成「首个用户请求 + 公告 + 保留下标尾部」的小形态，并在原位置留下一条指向工作日志的公告（不调用模型、不做摘要）。

二者组合可在「清空历史」时用公告把模型指回日志，避免信息真正丢失。

## 决策（Decision）

### 1. 仅主回合启用，叶回合不启用

叶回合已有 `SummarizingCompaction`（结构化摘要）+ `SlidingWindowCompaction` 兜底，且工具结果已由 `ToolOutputLimits` + `LeafOverflowStore` 溢出承载；再叠加重置会削弱研究摘要的归因，故叶回合不挂载 `WorkLog` / `ResetCompaction`。

### 2. 仅上下文窗口已知时启用

与既有压缩分支保持同一前置条件：`resolve_leaf_context_windows(...)` 返回的窗口非 `None`。窗口未知时不挂 `WorkLog`、不挂 `ResetCompaction`——既遵循既有 fail-closed（不猜默认窗口，R21），也避免出现「有重置 tier 却无 `TieredCompaction` 触发器」的孤立能力。窗口未知路径的行为与现状完全一致。

### 3. `ResetCompaction` 只作为 `TieredCompaction` 的最后一级

`TieredCompaction` 按 cheap → expensive 依次执行并逐级重测 token：

| 顺序 | tier | 作用 |
|------|------|------|
| 1 | `ClearToolResults()` | 清空工具结果正文（最便宜） |
| 2 | `SlidingWindowCompaction(receipts=True)` | 滑窗裁剪历史，保留回执 |
| 3 | `ResetCompaction(work_log, keep_messages=2)` | 兜底：清空历史并按公告指向工作日志 |

`ResetCompaction` **不作为独立 capability 注册**。作为 tier 时 `TieredCompaction` 直接调用其 `compact()`，绕过其自身触发器；这样既不触发 `before_run` 对 `max_messages` / `max_tokens` / `max_fraction` 的必需校验（作为策略时不需要），也不会出现两个 `before_model_request` 重复触发。

### 4. `WorkLog` 以能力注册，日志实例与重置 tier 共享

`WorkLog(InMemoryWorkLogStore())` 作为主回合 capability 注册（id 为默认 `work_log`），记录工具结果与模型文本回复（`record_text=True`；`record_thinking=False`）。同一个 `WorkLog` 实例传给 `ResetCompaction`，确保公告指向的正是在写的日志。`InMemoryWorkLogStore.locate()` 返回 `None`，公告因此只说「工作日志」而不声称某个可打开的文件路径，不虚构持久化位置。

### 5. 日志生命周期 = 单个主回合

`build_main_turn_capabilities` 每次受治理回合调用一次，`InMemoryWorkLogStore` 随该回合新建、随回合结束被回收：

- 不跨回合、不落盘，进程重启或进入下一回合后日志即丢失（因此本 ADR 不声称「跨回合记忆」）；
- 内存占用以单个回合的记录量为上限，不随进程生命周期累积。

### 6. `keep_messages=2`

重置只保留最近两条消息（工具调用与其结果成对保留，最新消息总是保留），其余用户轮次文本按 `keep_user_prompts=True` 保留。取默认值 2 而非扩大尾部，是因为重置是最后兜底，保留越少越能保证压到目标；模型可从工作日志按需取回细节。

### 7. 失败与观测语义

- 重置仅在便宜两级仍超目标时执行；`ResetCompaction` 异常遵循 `TieredCompaction.skip_on`（默认跳过模型类异常，编程错误向上传播）；
- 不新增 `except asyncio.CancelledError` 分支，取消语义交给上层原样传播（R2）；
- 日志内容仅存于内存，不写入日志/异常消息，不引入新的明文字段输出（R9）；
- 不新增项目自有的观测指标，沿用 harness 既有的压缩 span 记录。

## 窄修订：`compact_history` 按原因分流（2026-12-10，ERR-02）

锁定版本新增 `InContextCompaction`（以会话自身模型与热缓存前缀生成「摘要 + 逐字引用」）后，主回合原先只挂 `TieredCompaction` 的装配对两类显式压缩请求无响应：用户手动「整理上下文 + 保留重点」（`reason='manual'`）会空转，`ContextWindowGate` 的阈值自救（`reason='threshold'`）与框架的 `context_overflow` 也无 `compact_history` 处理器可接，最终只能被窗口门拒绝外发。

本修订在不改变上述 §1–§7 决策的前提下补充装配（`build_compaction_capabilities(mode="main_turn")`）：

1. **自动原因零模型调用**：新增 `MainTurnResetCompactionBridge`，仅对 `manual` 之外的原因（`threshold` / `context_overflow` / `cache_expiry` / `model_requested` / `model_switch`）复用 `ResetCompaction(work_log, keep_messages=2)` 的重置语义（清空历史 + 指向同一工作日志的公告），压缩本身**不发起模型请求**；无安全切点时不伪造已压缩，压后仍超窗由 `ContextWindowGate` 终审拒绝。
2. **仅手动压缩引入一次模型调用**：`InContextCompaction` 只接 `manual`（桥先被询问并对其放行），使用会话自身受治理模型与已缓存前缀，成本限于「整理指令 + 记录」的新增 token；它不引入独立摘要模型、不脱离账本，也不改变 §1「叶回合不启用重置」与 §3「重置只作最后一级 tier」的既有结论。
3. **框架契约对齐**：`compact_history` 结果必须自带 `CompactionPart` 作为最新压缩边界，故桥把重置公告部件改写为 `CompactionPart`，保留的用户轮次与尾部工具对原样保留；能力顺序由 `CapabilityOrdering(wraps=[InContextCompaction])` 保证桥先于 `InContextCompaction`。

上述分流使 §7「零模型调用」的表述收窄为「**自动压缩**零模型调用」；用户主动整理上下文属于显式交互，接受一次在上下文内的低成本模型调用。

## 窄修订：升级 pydantic-ai 2.81.0 后桥退役（2026-12-14）

锁定版本升级到 `pydantic-ai 2.81.0` / `pydantic-ai-harness 0.81.0` 后，压缩契约发生两处破坏性变更：①「何时压缩」从策略上收，改由核心 `CompactionThreshold` 显式请求（策略不再自带触发参数）；②`InContextCompaction` 不再带 `automatic` 开关，`TieredCompaction` 也接受 `manual`。

据此撤掉 ERR-02 引入的 `MainTurnResetCompactionBridge`，装配改为：

1. `CompactionThreshold(tokens=target_tokens, capability=<reset>, fallback=False)`：阈值硬绑定重置策略，threshold 只走零模型路径；
2. `ManualInContextCompaction`（本项目适配器）：仅 `manual` 放行并以 `CapabilityOrdering(wraps=[TieredCompaction, ResetCompaction])` 先于零模型策略被询问，维持「手动压缩用会话自身模型 + 热缓存前缀」的结论；
3. `ResetCompaction(work_log, keep_messages=2)` 直接注册：`compact_history` 原生返回 `CompactionPart` 边界，桥内「公告部件改写」的框架契约对齐代码随之删除。

上方「备选方案」中否决「`ResetCompaction` 作为独立 capability 注册」的理由（需要额外触发参数、与 `TieredCompaction` 双重触发）在 2.81.0 已不成立：重置策略不再持有触发参数，阈值 scoped 到该实例、且主回合栈不再挂 `TieredCompaction`。§1–§7 的产品结论（自动零模型、手动一次在上下文调用、叶不启用重置）保持不变。

## 窄修订：恢复三级零模型阶梯（2026-12-28，升级 2.84.0 计划 LIVE-05a）

2.81.0 时期把主回合自动压缩收敛为「阈值直接绑定 `ResetCompaction`」。实测后果是：一旦越过阈值即整段清空对话，`ClearToolResults` / `SlidingWindowCompaction` 两级更便宜的回收手段不再参与，prompt cache 与近轮原文同时丢失。这与本 ADR §3「重置只作为最后一级 tier」的结论相悖，故恢复三级阶梯：

1. `CompactionThreshold(tokens=target_tokens, capability=<tiered>, fallback=False)`：阈值绑定整条阶梯，不挂摘要模型层；
2. `ManualInContextCompaction`（本项目适配器）：仍仅 `manual` 放行，先于阶梯被询问（会话自身模型 + 热缓存前缀）；
3. `TieredCompaction([ClearToolResults(), SlidingWindowCompaction(receipts=True), ResetCompaction(work_log, keep_messages=2)], target_tokens=...)` 注册为单一自动压缩能力：按 cheap → expensive 逐级重测 token，重置只在两级仍超目标时执行。

`ResetCompaction` 回到「不单独注册、只作 tier」的形态（其 `before_run` 的日志一致性校验因此不参与主回合启动路径，公告仍指向同一个已注册 `WorkLog`）。2.84.0 / harness 1.0.0 起同层再追加 `min_clear_fraction` 门槛（见计划 OPT-01），结论不变。§1–§7 的产品结论（自动零模型、手动一次在上下文调用、叶不启用重置）保持不变。

## 后果（Consequences）

- 主回合在极端上下文压力下可以「清空 + 指回日志」，减少因滑窗裁剪导致的重复工具调用与信息丢失。
- 窗口已知的主回合新增两个模型可见工具（`search_work_log` / `read_work_log`），属于检索自身记录，不构成新的研究取数动作，也未放开任何委派端口。
- 单回合内存峰值可能因记录完整工具结果而上升；主回合读工具的单次结果规模受既有调用链约束。
- 跨回合不可见：用户开启新回合时看不到上一回合的日志；若未来需要跨回合记忆，应通过组合根注入的记忆能力实现，而不是复用本日志。

## 备选方案（否决理由）

- **把 `ResetCompaction` 作为独立 capability 注册并设置 `max_fraction`**：需要额外触发参数，且 `before_run` 会校验 `WorkLog` 注册；与 `TieredCompaction` 形成双重触发与两套停止判据，难以保证只在最后兜底。否决。
- **使用 `FileWorkLogStore` 做跨回合持久化**：引入文件路径、磁盘 IO、清理与隐私边界，超出本期范围（升级触发见下）。否决。
- **叶回合同样启用**：与叶的摘要压缩语义冲突，且研究结果的归因依赖摘要而非原始历史。否决。
- **用 `SummarizingCompaction` 替代重置**：主回合摘要需要额外模型调用与提示词成本，且会改写而非清空历史；重置「零模型调用」更符合最后兜底定位。否决。

## 升级触发

- 若主回合出现单回合内存压力（记录量大）或需要跨回合检索历史，则切换 `FileWorkLogStore`（或组合根注入的持久存储），并补充清理生命周期（`discard` / `forget`）与隐私评审。
- 若上游 `ResetCompaction` / `WorkLog` 的构造契约（`work_log` 实例校验、tier 触发器语义）发生变更，以锁定版本源码为准复核本装配。
