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
