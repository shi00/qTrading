# ADR-0020: 主回合会话历史底座（PostgresConversationStore + fork）

- 状态：已接受（Accepted，2026-12-11 维护者验收）
- 验收证据：主回合 `PostgresConversationStore` 接线与真实 PG 集成（`tests/integration/test_agent_conversation_store_pg.py`）通过；`fork` 冲突文案修正并补并发删用例（PR #2790）
- 日期：2026-12-09
- 决策人：架构维护者
- 关联：ADR-0019（工作日志与重置压缩）、ADR-0017（版本单一来源）、`services/agent_service/main_turn.py`、`services/agent_service/history_source.py`、`data/persistence/agent_memory_pool.py`、`data/persistence/daos/agent_dao.py`

## 背景与问题（Context）

主回合的多轮上下文目前由 `AgentDaoHistorySource.run_history` 从应用公开历史表重建，`MainTurnIntake` 读取后以 `message_history=` 传给模型。该投影有三个已知缺口：

1. **仅有消息文本**：`Conversation` 携带的跨回合 `usage`、`revision`、`deferred_tool_requests` 在重建中丢失，每回合的用量预算与暂停态无法延续；
2. **压缩回执不闭环**：主回合的 `TieredCompaction` / `ResetCompaction` 产生的裁剪状态不在持久层，进程重启后无法从一致的历史继续；
3. **手写投影面大**：`_freeze_history` 与 `AgentDaoHistorySource` 承担分支前缀、截断标记等手工语义，维护成本高、易与原生对话语义漂移。

锁定版本（`pyproject.toml`）已提供原生能力（已读源码核验）：

- `pydantic_ai.conversation.Conversation`：`messages` / `usage` / `conversation_id` / `revision` / `new_message_index` / `deferred_tool_requests`；
- `pydantic_ai.conversation_store.ConversationStore`：`load(conversation_id, limit=, scope=)`、`save(conversation|result, scope=)`、`fork(conversation_id, at=, from_entry=, new_conversation_id=, scope=)`、`branch(...)`；
- `pydantic_ai_harness.conversation_store.PostgresConversationStore(pool=... | connection=..., table=..., media_store=...)`：`connection=` 表示调用方持有连接，**所有调用运行在调用方已打开的事务内**（save/delete 走 savepoint）；
- 各入口接受 `conversation=`，运行结果的 `result.conversation` 可交回 `save`；`capture_run_conversation()` 可在异常路径取得已进行到的会话。

工程内已有同步 psycopg 引擎适配 harness 存储的先例：[agent_memory_pool.py](../../data/persistence/agent_memory_pool.py) 的 `PsycopgRawPoolAdapter`（`acquire()` → `execute/fetchval/fetchrow/fetch/transaction()`）。

## 决策（Decision）

### 1. 主回合消息连续性以 `PostgresConversationStore` 为正本

- `conversation_id` = 会话 `session_id`；`scope` = `user_scope`（用户域隔离）；
- 主回合读取用 `store.load(session_id, limit=...)`，把返回的 `Conversation` 以 `conversation=` 传入运行；
- 运行成功后 `store.save(result.conversation, scope=user_scope)` 落库；异常路径在策略允许时用 `capture_run_conversation()` 保存已到达的消息，避免整轮丢失。

### 2. 与 `AgentDao` 同事务

应用主库由 `CacheManager` 的 `AsyncEngine`（asyncpg）承载，`AgentDao` 的事务即该引擎的 `engine.begin()`。适配方式：

- 在 `data` 层新增会话存储适配器：在既有 `AsyncConnection` 上取底层 asyncpg 连接（`get_raw_connection().driver_connection` 的驱动连接），构造 `PostgresConversationStore(connection=..., table='step_persistence', media_store=None)`；
- 事务内顺序：写本回合公开会话事件（现有 `record_event` 语义）→ `store.save(...)`。两层写入随同一个 `engine.begin()` 一起提交或回滚；store 的 savepoint 保证 `ConversationConflict` 不污染外层事务；
- 驱动连接提取**只在一处**封装，附锁定版本守卫与集成测试；提取失败或协议不匹配即 fail-closed（`PERSISTENCE_UNAVAILABLE`），不降级为「内存成功」（R21）。

### 3. 旧会话采用一次性种子，不做有损回填

会话在 store 中**无记录**时，先按现有 `AgentDaoHistorySource` 读取公开历史，构造 `Conversation(messages=历史)` 作为种子；本回合运行后整体 `save`，此后该会话以 store 为正本。

- 种子只发生在「store 无记录」时，**不是双写**；不会出现两个可写来源；
- 旧公开历史表继续服务 UI 展示与 `ConversationSearch` 召回，**不迁移、不删除**（非目标）；
- 种子读取沿用现有分支/截断标记语义；无法映射到 `Conversation` 的标记按现有 fail-closed 处理，不静默丢弃（R21）。

### 4. 分支（fork）语义

会话分支读取改用 `store.fork(conversation_id, from_entry=..., at=..., new_conversation_id=..., scope=...)`：共享条目而非复制，原会话继续推进。旧 `cutoff_message_id` / `source_message_id` 映射到 `from_entry` / `at`；映射不成立时保持既有显式报错，不猜测。

公开消息 ID（`agent_message.message_id`）与原生条目 ID（保存时新铸 uuid7）没有天然对应，S3 用**会话记录 metadata** 承载二者映射（键 `public_message_entries`，harness 原生字段，不新建表）：

- 保存会话的同一事务内，按结构（而非正文匹配）登记本轮新增的用户提示条目与公开答复条目：用户提示取本次新增条目中第一条含 `UserPromptPart` 的请求，答复取最后一条含非空 `TextPart` 的响应；
- 受理消息 ID 由 `derive_accept_identity` 在受理时确定，随 `MainTurnRequest.prompt_message_id` 传到保存点；不新增跨层查询；
- `fork` 时按 `from_entry`（有截点）或源条目前一位的 `at`（无截点）派生，并把沿用条目在源记录中的映射继承到分支记录，供再次分支使用；
- 旧会话在 store 无记录或没有该映射时返回「不可 fork」，调用方按公开历史一次性种子回退（与 S2 语义一致）；不会用正文相似度猜测 fork 点（R21）。

同会话「修订/重答」保留公开历史读取：`store` 不表达同一会话的因果头切换，`fork` 只服务新建分支会话。压缩回执是 `CompactionReceiptPart` 消息，随会话消息一并保存/加载/共享，重启与 fork 后均可继续。

### 5. 表结构与迁移

- 用 Alembic 迁移预建 `step_persistence_conv_records / _conv_entries / _conv_messages / _conv_branches`（含外键与索引）；`table` 前缀沿用 `step_persistence`（与 harness step store 一致）；
- 在 `data/data_dictionary.py` 的 `TABLE_DEFINITIONS` 登记这些表（R12）；
- `media_store=None`：不建 media 表，大内容随消息 JSON 内联；若后续出现大媒体压力，按独立 ADR 再切 `PostgresMediaStore`；
- 迁移后 `PostgresConversationStore` 首用检测到表已存在，不再执行 DDL（其 `_ensure_schema` 以 `to_regclass` 全存在短路），运行角色因此无需 `CREATE` 权限。

### 6. 非目标（Non-goals）

- 不替换 UI 历史列表、`ConversationSearch` 召回与其公开历史表；
- 不改叶回合历史链路与 `SummarizingCompaction`；
- 不引入跨用户会话共享；`scope` 始终为用户域。

## 分阶段落地

| 阶段 | 内容 | 验收 |
|------|------|------|
| S1 | Alembic 迁移 + `TABLE_DEFINITIONS` + data 层 asyncpg 适配器（含单测与真实 PG 集成测试） | 表可 upgrade/downgrade；适配器事务回滚、`ConversationConflict` savepoint 语义通过 |
| S2 | 主回合读取改 `store.load` + 种子；运行改 `conversation=`；同事务保存 | 老会话首回合种子成功；新会话无记录返回空；保存失败整轮回滚并报 `PERSISTENCE_UNAVAILABLE` |
| S3 | 分支读取改 `store.fork`（公开消息→条目映射随会话记录 metadata 持久化）；压缩回执随会话持久化 | 分支读取与原语义一致；重启后历史与回执可继续 |
| S4 | 收口 `_freeze_history`：仅保留「种子读取」职责，删除重复投影；评估旧标记参数退役 | `_freeze_history` 行数与分支逻辑显著缩减；相关单测更新 |

## S4 收口结论（已落地）

- 原 `_freeze_history` 拆为两处最小投影：`_seed_history`（仅种子读取，不带任何截断标记）与 `_revision_history`（同会话修订的唯一标记读取点）；`_prepare_conversation` 的「未接线存储 / 新会话 / 修订 / load / fork / 播种」分支按早返回收口，播种与 fork 回退共用同一构造；
- **标记参数不退役**：同会话「修订/重答」需要在同一会话内切换因果头，会话存储没有该语义（`load` 会带上被编辑的消息，`fork` 只服务新建分支会话），`cutoff_message_id` / `source_message_id` 继续由公开历史端口承担；退役判据是会话存储提供同会话因果头切换能力；
- 分支会话不再经过公开历史的「分支前缀投影」：首回合由 `store.fork` 承接，仅当父会话无 store 记录或无映射时回退一次性种子（旧语义不变）。


## 后果（Consequences）

- 主回合跨重启获得一致会话（用量、修订、暂停态、压缩后历史），`_freeze_history` 收口为种子读取（`_seed_history`）与同会话修订读取（`_revision_history`）两处最小投影；
- 主库新增 4 张 harness 会话表与一次 Alembic 迁移；`AgentDao` 增加一个「事件 + 会话保存」同事务方法；
- 依赖 asyncpg 驱动连接的私有属性面（SQLAlchemy 适配层），以版本锁定 + 集中封装 + 集成测试约束；上游升级时优先复核该适配点；
- 种子路径保留对旧公开历史的只读依赖，退役判据：所有活跃会话均已有 store 记录且持续一个发布周期。

## 备选方案（否决理由）

- **另起 asyncpg 连接池（不同事务）**：无法满足「与 AgentDao 同事务」，会话保存与事件写入可能一半成功，否决。
- **仅用 `message_history=` 继续手写投影**：不解决用量/暂停态/回执闭环，且维护面不降，否决。
- **一次性把旧公开历史全量迁移为会话条目**：公开表只有文本投影，重建精确 `ModelMessage` 链有损，且迁移不可逆，否决（改用一次性种子）。
- **在同一事务里由 DAO 复制 SQL 写会话表**：重复实现 harness 分支/修订语义，易漂移，否决。

## 风险与缓解

1. **私有属性依赖**：`get_raw_connection` 的驱动连接提取集中一处并加运行时守卫；升级 SQLAlchemy/pydantic-ai 时以锁定版本源码复核并跑集成测试。
2. **种子时点一致性**：种子消息来自公开历史，属「当时已落库」文本，不带旧会话的 usage；在 ADR 与代码注释中如实声明，不虚构历史用量（R21 精神）。
3. **同事务失败语义**：任何一步失败整轮回滚并显式报错，不以内存文本冒充已保存（R21）；不得吞 `CancelledError`（R2）。
4. **SQL 与表名**：全部经参数化或常量 `text()` 承载，表名由固定前缀常量生成（R4/R17）。
