# 标准开发工作流 (How-To)

> 来源：从 CONTRIBUTING.md 迁移

### 0. 从需求到实现的落点判定

新增业务功能或需求澄清，先读 [USER_REQUIREMENTS.md](../../requirements/USER_REQUIREMENTS.md) 确认需求（UN/FR）与证据强度，再按下表把需求落到既有流程：

| 需求形态 | 落点流程 |
|---------|---------|
| 新的选股 / 打分逻辑 | [3. 新增一个策略](#3-新增一个策略) |
| 新的数据表 / 数据源 / 同步 | [1. 新增一张数据表](#1-新增一张数据表) / [2. 新增一个 DAO](#2-新增一个-dao) / [5. 新增一个外部数据源](#5-新增一个外部数据源) |
| 新的后台编排 / 调度能力 | [11. 新增一个应用服务](#11-新增一个应用服务) |
| 新的界面 / 交互 | [4. 新增一个 UI 视图](#4-新增一个-ui-视图) |
| 仅澄清 / 修订需求（无实现落点） | 更新 [USER_REQUIREMENTS.md](../../requirements/USER_REQUIREMENTS.md) 及其「变更历史」，止于需求正本 |

新增 FR **进入实现交付时**在实现处留 `FR-XX-00N` 注释，并在 [USER_REQUIREMENTS.md](../../requirements/USER_REQUIREMENTS.md) 对应条目回填实现位置（参照既有 FR 条目在代码中的注释先例）；仅澄清/设计阶段按上表末行止于需求正本，不要求代码改动。

### 1. 新增一张数据表

1. 在 `data/persistence/models.py` 中添加 SQLAlchemy ORM 模型 (继承 `Base`)。
2. 在 `data/data_dictionary.py` 的 `TABLE_DEFINITIONS` 中注册：表名 → 同步配置、质量监控配置、依赖关系。
3. 运行 `python -m alembic revision --autogenerate -m "add xxx table"`，**人工检查** 生成的迁移文件。
4. 运行 `python -m alembic upgrade head` 验证。
5. 若需要 DAO 访问，参考[新增一个 DAO](#2-新增一个-dao)。

### 2. 新增一个 DAO

1. 在 `data/persistence/daos/` 下创建 `xxx_dao.py`，继承 `BaseDao`。
2. 实现读写方法，**只用** `_read_db_select` / `_save_upsert` / `chunked_in_query`，禁止裸 SQL 字符串拼接。
3. 在 `data/cache/cache_manager.py` 的 `CacheManager.__init__` 中显式实例化并赋值：`self.xxx_dao = XxxDao(self.engine)`（R13 pre-commit 只覆盖 `__init__` 实例化维度，pyright 也依赖此显式赋值推断类型）。engine 引用同步由 `sync_engines()` 按类型发现统一驱动，**不要**手工赋值 `.engine`。
4. 在 `tests/unit/` 下编写对应单测，使用 mock engine 隔离 DB（[测试编写模板：DAO 单测](../guides/testing.md#测试编写模板)）。

### 3. 新增一个策略

1. 在 `strategies/` 下创建 `xxx_strategy.py`。
2. 使用 `@register_strategy("key")` 装饰器注册；继承 `BaseStrategy` (普通) 或 `PolarsBaseStrategy` (向量化)。
3. 声明 `required_context_keys` / `required_tables` / `required_history_days`。
4. 若需访问 LLM，使用 `AIStrategyMixin` 混入；Prompt 添加到 `strategies/strategy_prompts.py`。继承 `PolarsBaseStrategy` 时已自带 AI 阶段（可通过 `enable_ai_analysis = False` 关闭）。
5. 在 `strategies/all_strategies.py` 的 `_import_all_strategies()` 中导入该模块以触发自动注册。
6. 在 `locales/` 添加 `strategy_xxx` / `strategy_xxx_desc` 等 i18n key。
7. 在 `tests/unit/` 下编写单测（[测试编写模板：策略单测](../guides/testing.md#测试编写模板)）。

### 4. 新增一个 UI 视图

1. 按 [docs/flet/README.md](../flet/README.md)「新增或修改 UI 视图」加载必读文档。
2. 在实现前完成 [ui-ux-best-practices.md](../flet/ui-ux-best-practices.md) 的页面任务与状态设计。
3. 实现后执行 [accessibility-baseline.md](../flet/accessibility-baseline.md) 和 UI/UX PR 评审清单。
4. 先确认 `ui.hooks.use_viewmodel` 是否已满足当前 ViewModel 消费需求；若未满足，先实现/扩展该 hook（见 [MVVM 表现层](../patterns/mvvm.md#mvvm-表现层)）。
5. 在 `ui/viewmodels/` 下创建对应 ViewModel：暴露不可变 state snapshot、commands、`subscribe(callback) -> unsub`，禁止 import Flet、禁止持有 Flet 控件、禁止调 `page.update()`/`control.update()`。
6. 在 `ui/views/` 下创建 `@ft.component` 声明式 View：只读取 state 渲染控件树，只在事件中调用 commands；禁止 `did_mount`/`will_unmount`/`self.update()`/`UserControl`/`PageRefMixin`（见 [V1 声明式 UI 开发规范](../flet/v1-api-constraints.md#v1-声明式-ui-开发规范)）。
7. i18n 文案由 VM 输出 key + params，View 按当前 locale 渲染；locale 变化作为 View 层声明式状态源触发重渲染（见 [V1 声明式 UI 开发规范](../flet/v1-api-constraints.md#v1-声明式-ui-开发规范) 中的 i18n 状态驱动规则）。
8. 响应式布局优先使用声明式 state / props / `ResponsiveRow`，禁止新增 `handle_resize` 鸭子分发式命令式代码。
9. 若需注册新标签页，再修改 `ui/app_layout.py`。
10. UI 事件中的同步 IO/CPU 密集任务必须通过 `ThreadPoolManager.run_async()` 提交，避免阻塞 Flet 主循环（对应 CLAUDE.md §3.1 R16）；`TaskManager.submit_task()` 是异步任务编排层，不替代线程池提交，协程内部的同步阻塞仍须经 `ThreadPoolManager.run_async()`。
11. UI 事件回调使用 `@log_ui_action` 装饰器埋点。
12. 按 [变更类型 → 最小验证子集](../../CONTRIBUTING.md#变更类型--最小验证子集) 运行 UI 相关验证。

### 5. 新增一个外部数据源

1. 在 `data/external/` 下创建客户端模块，封装第三方 SDK 或 HTTP API。
2. 使用 `utils/rate_limiter.py` 提供的限流器避免触发对方风控。
3. 网络错误必须用 `classify_error(e, context="general")` 分类，自动处理重试。
4. 方法挂 `@log_async_operation(threshold_ms=PerfThreshold.EXTERNAL_NETWORK)`。
5. 若需走代理，使用 `utils/proxy_manager.py`。

### 5.1 Tushare 集成工作流（简述）

新增/修改 Tushare API 接入时遵循以下工作流：

1. **客户端封装**：在 `data/external/tushare_client.py` 的 `TushareProApi` Protocol 中声明 API callable，并在对应 wrapper 方法中调用 `self._handle_api_call(...)` 统一限流/重试/熔断。
2. **积分档位映射**：若新 API 有积分要求，新增积分档位追加到 `utils/constants.py` 的 `TUSHARE_POINT_TIERS`，API↔档位映射追加到 `data/external/tushare_client.py` 的 `TushareClient._TIER_API_COVERAGE`。注意 `data/constants.py` 中的 `TUSHARE_POINT_TIERS` 仅为兼容再导出（`from utils.constants import TUSHARE_POINT_TIERS`），新增档位只改 `utils` 侧。定位原因：`utils` 为横切叶子层（[架构正文 §4.1](../architecture/overview.md#41-分层架构)），R1 契约禁止 `utils` 导入 `data`，故真相源置于 `utils.constants`。
3. **同步策略**：在 `data/sync/` 下对应 syncer 文件中实现 `ISyncStrategy.sync()`，通过 `SyncContext` 注入 `cancel_event`，分块调用 `TushareClient` wrapper。
4. **表注册**：在 `data/data_dictionary.py` 的 `TABLE_DEFINITIONS` 中注册新表（表名、同步配置、质量监控配置）。
5. **DAO 实现**：在 `data/persistence/daos/` 下创建对应 DAO，继承 `BaseDao`，使用 `_save_upsert()` 批量写入。
6. **质量门控**：`data/sync` 层作为同步入口不挂 `@require_quality`，质量门控由业务消费方（`strategies/`）按数据质量声明；质量评分评估机制详见文末 [data-sync.md 质量门控](../patterns/data-sync.md#质量门控c15) 链接。
7. **取消传播**：syncer 分块循环中检查 `cancel_event.is_set()`；真实取消异常必须原样向上传播（R2 红线，禁止吞没）。协作取消可经 `SyncResult.status=cancelled` 正常返回（统计结果不丢），由提交方适配器转为 `TaskCancelledError` 映射 `CANCELLED` 终态，不得算完成或伪装失败。
8. **错误处理**：`except asyncio.CancelledError: raise`；`TushareAPIPermissionError` 捕获后跳过对应 API；其他异常经 `classify_error()` 分类。
9. **测试**：在 `tests/unit/test_historical_sync.py` / `test_financial_sync.py` 等对应测试文件中补充用例，使用 mock TushareClient 隔离外部 API（[测试编写模板](../guides/testing.md#测试编写模板)）。

详细设计模式（限流/质量门控/错误处理/取消传播）见 [data-sync.md](../patterns/data-sync.md#tushare-syncer-设计模式)。

### 6. 新增与升级依赖

1. **编辑依赖配置**：
   - 编辑 `pyproject.toml`：
     - 运行时依赖加到 `[project] dependencies`
     - 开发依赖加到 `[project.optional-dependencies] dev`
     - 可选依赖加到 `[project.optional-dependencies] optional`
   - 若要升级已有依赖，可运行 `uv lock --upgrade` 更新锁文件。
2. **生成与编译 `requirements*.txt`**：
   - **自动化生成**：在 `git commit` 时，本地 pre-commit 钩子会自动运行 `uv pip compile` 重新编译所有的 `requirements*.txt`。
   - **手动即时生成（用于本地即时升级调试）**：若在 commit 前需要使升级或新依赖立即在本地生效，请手动编译：
     ```bash
     uv pip compile --universal --no-emit-index-url pyproject.toml -o requirements.txt
     uv pip compile --universal --no-emit-index-url --extra dev pyproject.toml -o requirements-dev.txt
     uv pip compile --universal --no-emit-index-url --extra optional pyproject.toml -o requirements-optional.txt
     ```
3. **本地安装新依赖**：在已激活的 `.venv` 内**按 CI 顺序逐份安装**（不要合并成一条命令）：
   ```bash
   uv pip install -r requirements.txt
   uv pip install -r requirements-optional.txt
   uv pip install -r requirements-dev.txt
   ```
   三份文件由三次独立的 `uv pip compile` 生成，同一依赖在不同文件里可能锁定不同版本（如 `starlette`），合并为单次解析会因版本互斥直接报 `unsatisfiable`；逐份安装与 CI 的安装顺序一致，后装入文件会覆盖先装入的同名包。
   `--system`（安装到系统 Python）仅用于 CI 或特殊环境，常规本地开发一律在 `.venv` 内安装。

### 7. 新增回测配置

1. 在 `strategies/backtest/config.py` 中定义回测参数 (`BacktestConfig`)。
2. 在 `strategies/backtest/adapter.py` 中适配待回测的策略。
3. 通过 `services/backtest_service.py` 的 `run_backtest()` 启动。
4. 结果通过 `BacktestDAO` 持久化，由 `ui/views/backtest_view.py` 展示。

### 8. 新增一个单例

1. 使用 `@register_singleton` 装饰器注册类（代码模板见[单例模式实现模板](../architecture/singleton-lifecycle.md#单例模式实现模板)）。
2. 实现 `_reset_singleton()` 类方法 (测试隔离必须)。
3. 实例创建必须受 `threading.Lock` 保护 (优先在 `__new__` 中持锁)。
4. 支持 `_initialized` 标志防止重复初始化。
5. 如需进程退出清理，实现 `_atexit_cleanup()` 类方法。
6. 在 [docs/architecture/singleton-lifecycle.md](../architecture/singleton-lifecycle.md) 的注册清单中补充新单例名称（该清单为唯一正本；[架构正文 §4.3](../architecture/overview.md#43-单例模式) 与 CLAUDE.md §4.3 摘要仅含登记指引，不复制清单）。
7. 在 `tests/unit/` 下编写单测；常规隔离由 `_reset_all_singletons` autouse fixture 自动处理，需精细控制单例初始化状态时使用 `singleton_state` 上下文管理器（[测试编写模板](../guides/testing.md#测试编写模板)）。

### 9. 内置 PostgreSQL 离线维护

> 适用场景：应用无法启动（数据目录损坏 / 启动失败 / 需要离线备份恢复）时，使用 sidecar CLI 进行离线维护。

#### 9.1 前置条件

- 应用必须完全退出（sidecar 会获取 PGDATA 锁，运行中无法维护）
- sidecar binary 位于 `sidecars/qtrading-pg-sidecar[.exe]`
- 数据目录默认在 `<app data>/postgres/16/data`（可通过 `AppConfig.embedded_pg_data_root` 自定义）
- **业务库名必填**：`dump` / `restore` / `maintenance-shell` 必须显式传 `--database <库名>`，取值须与 `AppConfig.embedded_pg_database` 一致（默认 `qtrading`）。D07-005 起 sidecar 不再提供默认库：静默回落会让自定义库部署的备份/恢复落到错误库。`status` / `doctor` / `stop` / `version` 不需要库名。
  - **升级**：升级前按当前配置库名 `dump`；**回退**：`restore` 必须带与备份时相同的库名；若升级改了 `embedded_pg_database`，先把配置改回备份库名再恢复（恢复到新库名不会被应用读取，只会造成“已回退”假象）。
  - **自定义库**：每条维护命令都带同一自定义库名，不要用 `qtrading`；跨库改名需经 `maintenance-shell` 的 psql 导入/导出，脚本不做重写。
  - 安装包维护脚本会额外拒绝维护库（`postgres` / `template0` / `template1`）与测试库（`test` / `test_*` / `*_test`），并给出用法提示；详见 `resources/maintenance/README-maintenance.md`「业务库名（必填）」。

#### 9.2 诊断（doctor）

```bash
sidecars/qtrading-pg-sidecar doctor --data-dir <数据目录>
```

输出 JSON（schema `qtrading.embedded_postgres.doctor.v1`），含 `initialized` / `pg_version` / `critical_files_missing` / `postgres_alive` / `state_file` / `issues` 等字段。

exit code 只有两种取值（doctor 是只读诊断，不获取维护锁）：
- `0`：诊断流程执行成功（诊断 JSON 已输出）。**不等同于「数据库健康」**——数据目录损坏、版本不匹配等问题也会以 0 退出，结论须解析 JSON。
- `2`：命令行参数错误，或诊断 JSON 输出失败。

诊断结论全部在输出 JSON 中，不以退出码表达：`postgres_alive` 反映 PostgreSQL 进程活性（PG 未运行不是错误，不影响退出码）；`issues` 数组承载问题清单，`severity: "error"` 表示按当前状态 `run` 必然失败，`"warning"` 表示可运行但需关注。

#### 9.3 备份（dump）

```bash
sidecars/qtrading-pg-sidecar dump --data-dir <数据目录> --database <库名> --output <备份文件路径>
```

输出 PostgreSQL custom format 备份文件，可用 `pg_restore` 工具恢复。

**停止失败按硬失败处理（D16-R01）**：离线备份会启动临时实例；备份完成后若临时实例无法被**证明**已停止（分级停止 smart/fast/kill 全部失败，crate 的 Drop 只是 best-effort、不作为停止依据），命令返回 exit 20。此时已完成的备份仍会原子改名为 `--output` 指定路径保留（不删除唯一备份成果），但命令**不报告成功**——残留 postgres 可能仍占用数据目录，请先确认并停止残留进程后再依赖该备份。
- **实例状态判定（D07-002）**：`postmaster.pid` 存在不等于可离线。仅当 PID 已不存在（可证明 stale）时，dump 才在维护锁内**重读**状态并清理 pid 文件、启动临时实例；以下情形返回 exit 50、**保留 `postmaster.pid`**、不启动第二实例：PID 仍存活但无法证明属于本 PGDATA（如 sidecar 崩溃后残留的孤儿 postgres）、`postmaster.pid` 端口缺失/为 `0`/非法、pid 文件存在但无法解析。在线备份前同样先校验 PID 归属与端口可信，端口不可信时**不回退**任何配置端口。
- **不覆盖旧备份**：最终输出文件已存在时 dump 拒绝执行（exit 30），请改用新的输出路径或自行移走旧文件。
- **并发与临时文件**：同一输出路径的并发 dump 由输出级排他锁互斥（冲突方 exit 30；不同输出可并行）；在线 dump 不占 PGDATA 维护锁。临时文件使用本次任务唯一的 `<output>.<pid>-<时间戳>.partial`，成功后原子改名为最终文件；失败/中断只清理或遗留本任务临时文件，不会删除其他任务的临时文件。

#### 9.4 恢复（restore）

```bash
sidecars/qtrading-pg-sidecar restore --data-dir <数据目录> --database <库名> --input <备份文件路径> [--target-data-dir <新数据目录>]
```

**重要**：sidecar 采用原子切换策略 — 先恢复到新目录再切换，全程不原地覆盖写入，避免恢复中途失败破坏原数据。按是否指定 `--target-data-dir` 分两种模式：

| 模式 | 行为 | 原数据目录去向 |
|------|------|---------------|
| **默认**（不指定 `--target-data-dir`） | 先恢复到数据目录同级的临时目录 `<数据目录名>.restore-<时间戳>`（initdb → 临时实例 → pg_restore → 健康检查），**全部成功后自动切换为当前数据目录**，并重置 state.json（status=stopped、清空 pid/port，避免残留旧实例状态误导 `status`）。临时目录以原子独占方式创建：同名目录已存在（时钟回拨、上次 exit 20 保留的恢复成果等）时追加 `-1`/`-2` 后缀，**绝不复用既有目录**。**无需手动切换，完成后直接启动应用即可** | 改名为 `<数据目录名>.bak-<时间戳>`，**保留为备份（原数据不被销毁）**，确认恢复无误后可自行清理 |
| **指定 `--target-data-dir <新目录>`** | 恢复到指定目录（目标目录已存在且非空时拒绝执行，不覆盖原则），**不切换当前数据目录**，state.json 不变。恢复成功后需自行让应用指向该目录（如调整 `AppConfig.embedded_pg_data_root`）；目标使用独立 `runtime/` 时 sidecar 会一并写入目标密码文件（见下方「目标布局与凭据」） | 完全不动 |

**目标布局与凭据（D16-F05）**：`--target-data-dir` 必须是应用可识别的布局，sidecar 按目标 runtime 归属处理凭据：

- **与源数据目录同级**（如 `<数据目录名>.restored`，与源共享同一 `runtime/`）→ 沿用源凭据，不额外写密码文件（兼容原有用法）。
- **独立应用布局** `<data root>/data`（应用布局 `<app data>/postgres/<major>/data`，例如 `.../postgres/16/data`）→ 恢复成功后由 sidecar 向该布局的 `runtime/password` **原子写入同一密码**（Unix 0600、Windows DPAPI，写入成功后才报告恢复完成；stdout 目标目录契约不变）。源密码文件不改动；写入失败返回 exit 16 并清理本次恢复目录，避免目标停留在「有数据但无凭据」的不可用状态。
- **其他布局**（目标目录名不是 `data`）、**目标位于源 PGDATA 内** → 入口拒绝并给出受支持路径（exit 2），不会创建任何目录。
- **目标数据目录本身是符号链接**（别名可指向任意位置）→ 入口拒绝（exit 2），不写入、不清理链接目标；已存在的目标目录必须是真实空目录，失败时只清本次写入的内容、保留目录本身。
- **目标已有无关凭据**（`runtime/password` 已存在且与本次密码不同或不可解密）→ exit 16 且**不覆盖**；目标 `runtime/` 或密码文件为符号链接同样拒绝（exit 16）；目标布局维护锁被其他进程占用 → exit 50，先停止使用该目录的进程后重试。

**活实例守卫（D16-F03）**：restore 获取维护锁后、任何 initdb/切换前会校验源 PGDATA 不存在仍在运行的实例（复用进程归属校验，含规范化路径、启动时刻与 OS 进程证据）。sidecar 崩溃/被 kill 后维护锁会被 OS 释放，但 postgres 可能仍活；此时 restore 返回 exit 50 并提示先执行 `stop --data-dir <数据目录>`，**不会自动杀进程、不会创建恢复目录或改动源目录**。默认模式切换前会再次校验，失败时已完成的 `.restore-*` 目录保留供人工处理。显式 `--target-data-dir` 模式同样要求源 PGDATA 无活实例。

**目标资源预检（D02-09）**：恢复目录申请成功后、`initdb` 之前，restore 对**实际写入 PGDATA 的目录**执行与 `run` 相同的资源预检（目录可写、磁盘剩余 ≥500MB、文件系统为本地日志式、非网盘同步路径、密码文件权限）。不通过按 exit 15 失败并清理本次申请的恢复目录（已存在的真实空目录只清空内容、保留目录本身）；显式 `--target-data-dir` 不再绕过该预检。

**失败边界**（恢复执行失败统一返回 exit 30；临时实例停止不可证明返回 exit 20 并保留恢复目录；维护锁冲突 exit 50、密码不可用 exit 16 等前置失败除外，见 9.6 错误分类）：

- initdb / pg_restore / **健康检查**任一步失败：恢复用的临时目录（默认模式为 `.restore-*`，指定目标模式为 `<新目录>`）自动清理，原数据目录不受影响；
- **临时实例停止失败（D16-R01）**：恢复数据写入完成但临时实例停止结果不可证明时，返回 exit 20，**禁止目录切换**，`.restore-*`（或指定 `--target-data-dir`）目录**保留**（可能仍被 postgres 使用，且是唯一恢复成果）；若恢复本身也失败，则返回原恢复失败码（如 exit 30），但同样保留该目录、不再自动清理；
- 默认模式切换阶段：旧目录改名 `.bak-*` 失败 → 报错退出，原目录与临时恢复目录均原地保留，需手动处理；新目录切换为当前目录失败 → 自动回滚改名（若回滚失败，原数据仍保留于 `.bak-*` 目录，需手动处理）；
- 恢复期间新旧数据并存（默认模式成功后 `.bak-*` 备份也会继续保留），请确保磁盘空间充足。

**凭证依赖**：restore 使用当前密码文件初始化新目录（保持凭据一致，见 9.8）——密码文件缺失或不可解密时 restore 无法进行（exit 16），请先按 9.9 凭证分流处理再恢复。显式目标的独立 runtime 凭据写入规则见上方「目标布局与凭据」。

#### 9.5 维护实例（maintenance-shell）

```bash
sidecars/qtrading-pg-sidecar maintenance-shell --data-dir <数据目录> --database <库名>
```

**交互式生命周期命令**：持维护锁启动临时维护实例（主实例/sidecar 运行中会拒绝，exit 50；数据目录未初始化 exit 40；其余退出码见 9.6），实例存活期间可用 psql 反复连接、执行多条命令，结束后 sidecar 优雅停止实例并退出。临时实例就绪后 **stdout 输出一行 JSON**（与 doctor/status 同为机器可解析协议）：`psql_path` 为内置 psql 可执行文件路径，`connection_string_redacted` 为脱敏连接串（形如 `postgresql://postgres:***@127.0.0.1:<随机端口>/<库名>`，库名取 `--database` 传入值，密码段固定 `***`，不输出明文密码）；连接提示、psql 命令行、密码文件位置与「按 Enter 结束」等交互信息一律走 stderr。**旧读者迁移**：本命令曾为「stdout 无输出」，依赖该旧行为的脚本须改为解析上述 JSON 字段。启动到结束的时序如下（与 sidecar 实现一致）：

1. **就绪后才输出连接信息**：随机分配端口启动临时实例，内部先以 psql `select 1` 探测就绪（探测窗口约 30 秒，失败 exit 12），探测通过后才向 stdout 输出上述单行 JSON，并向 stderr 打印提示——**输出出现时实例已可连接**；若 stdout 不可写（管道断裂等），sidecar 停止临时实例并以 exit 13 退出。
2. **提示全部走 stderr**：包含脱敏连接串（`postgresql://postgres:***@127.0.0.1:<port>/<库名>`，端口为本次随机分配，库名取 `--database`）、完整 psql 命令行、密码文件位置（密码不打印明文，密码文件保护方式见 9.8），以及「完成后按 Enter 结束」提示。
3. **交互使用**：按提示中的 psql 命令行连接实例，或使用 stdout JSON 中的 `psql_path` 与 `connection_string_redacted`；存活期间可执行多条命令（可多次启动 psql 会话）。
4. **结束（Enter / EOF）**：等待 stdin 出现换行（终端按 **Enter**）后结束；stdin 到达 **EOF**（管道写端关闭、重定向空输入等非交互场景）或读取错误时同样立即结束，避免永久挂起。随后临时实例被优雅停止——**sidecar 进程退出即实例已停止**；连接信息须在进程存活期间从 stdout 读取该行 JSON（进程退出后 stdout 已关闭，退出后再连接无效）。若分级停止无法**证明**实例已退出，sidecar 返回 exit 20 且**不打印「维护实例已停止」**（D16-R01）：此时不得视为维护成功，请先确认残留 postgres 后再重启应用。

#### 9.6 错误分类

退出码正本为 `sidecars/qtrading-pg-sidecar/src/exit_codes.rs`（编号 append-only，禁止复用）；下表按该文件常量逐项列出，修改 sidecar 退出码语义时须同步本表。「典型触发命令」指可能返回该码的命令，非穷尽执行路径。

| exit code | 常量 | 语义 | 典型触发命令 |
|-----------|------|------|-------------|
| 0 | `SUCCESS` | 进程执行成功；doctor 的诊断结论须看 JSON `issues` 字段，不等同数据库健康 | 全部命令 |
| 2 | `ARGUMENT_ERROR` | 命令行参数解析失败，或 stdout JSON 输出失败；显式恢复目标布局不受支持（目标名不是 `data`、目标位于源 PGDATA 内、目标是源 PGDATA 的祖先或与安装目录重叠）也返回此码 | 全部命令 / restore |
| 10 | `SETUP_FAILED` | 内置 PostgreSQL binaries 解压/安装失败（install dir 不完整） | run / dump / restore / maintenance-shell / reset-password |
| 11 | `INITDB_FAILED` | initdb 初始化数据目录失败 | run / restore |
| 12 | `START_FAILED` | postgres 实例启动失败（端口分配失败、启动超时、临时实例启动失败） | run / dump / restore / maintenance-shell |
| 13 | `HEALTH_CHECK_FAILED` | 启动后健康检查未通过；`maintenance-shell` 的 stdout JSON 输出失败（停止临时实例后失败退出） | run / maintenance-shell |
| 14 | `CREATE_DATABASE_FAILED` | 业务库创建失败 | run |
| 15 | `PREFLIGHT_FAILED` | 资源预检失败：磁盘空间不足 / 目录权限不足 / 文件系统不支持 / 网盘同步路径 / 密码文件权限过宽 | run / restore |
| 16 | `PASSWORD_FAILED` | 密码文件缺失/为空/不可解密（PGDATA 已存在）或认证不匹配（28P01）；显式恢复目标已有无关凭据、目标 runtime/密码文件不可用或写入失败亦返回此码 | run / dump / restore / maintenance-shell / reset-password |
| 20 | `STOP_FAILED` | 停止 postgres 失败（分级停止 smart/fast/kill 后进程仍存活）；或无法证明 `postmaster.pid` 中的 PID 属于本 PGDATA（拒绝发送信号并保留 PID 文件与诊断）；`run` 启动后无法建立可验证集群身份时同样以本码拒绝进入监督（不带着失明 PID 监督、不发送任何信号）；临时实例（dump 离线 / restore / maintenance-shell / reset-password）停止结果不可证明时按硬失败传播：不报告维护成功，restore 禁止切换并保留恢复目录，dump 保留已完成备份；PG 未运行时 stop 幂等成功返回 0 | stop / run / dump / restore / maintenance-shell / reset-password |
| 30 | `DUMP_RESTORE_FAILED` | 备份/恢复执行失败：备份文件不存在或损坏、版本不兼容、pg_dump/pg_restore 执行失败、恢复目录切换失败、dump 输出已存在或另一任务占用同一输出等 | dump / restore / reset-password |
| 40 | `DATA_DIR_ABNORMAL` | 数据目录状态异常：非空但无 PG_VERSION、主版本不匹配、pg_control/WAL 损坏嫌疑、关键文件缺失 | run / maintenance-shell / reset-password |
| 50 | `LOCK_CONFLICT` | 维护锁冲突（qTrading 或另一个维护进程正在使用该 PGDATA），或该 PGDATA 存在活实例（含 sidecar 崩溃后残留的孤儿 postgres，restore 前置校验复用此码；dump 的实例状态判定亦复用此码：活 PID 但归属/端口不可信、pid 文件无法解析时拒绝并保留 pid 文件）；显式恢复的目标布局维护锁被占用同样返回此码 | run / stop / dump / restore / maintenance-shell / reset-password |
| 60 | `POSTGRES_DIED` | 监督期间 postgres 意外退出（sidecar 不自动重启） | run |

> doctor 只返回 0/2 两种退出码（见 9.2），上表其余退出码不会由 doctor 返回。

#### 9.7 Python 服务封装

工程实现见 `services/embedded_pg_maintenance_service.py`（`EmbeddedPgMaintenanceService` 单例），4 个命令（`doctor` / `dump` / `restore` / `maintenance_shell`）通过 `ThreadPoolManager.run_async(TaskType.IO)` 提交同步 subprocess（`Popen` + `communicate()`）避免阻塞事件循环（R16）。设置页「数据库」标签底部的「离线维护工具」说明区块指向本章节。Python 包装内部的退出码→错误类型映射仅用于日志分级与用户提示，退出码语义正本以 sidecar 源码 `exit_codes.rs` 与各命令实际返回路径为准（见 9.6）。

doctor 的 Python 投影 `DoctorResult` 有意只镜像 UI/维护包装消费的字段（如 `data_dir` / `pg_version` / `postgres_alive` / `port` / `state_file` / `issues`），不是 sidecar `DoctorJson` 的全量镜像；完整诊断字段仍以 9.2 的 CLI JSON 为准。两者字段契约由 `scripts/check_doctor_schema.py` 守护（显式必需字段 + 允许忽略表，新增 Rust 字段须显式登记，`issues` 为必需故障渠道）。

注意：`maintenance_shell()` 包装**可以解析 sidecar stdout 的单行 JSON**，返回 `MaintenanceShellInfo`（`psql_path` / `connection_string_redacted`，密码段固定 `***`，见 9.5）；但**不能据此程序化连接存活实例**——包装以 `subprocess.Popen(...).communicate()` 等待 sidecar 进程退出，而 sidecar 在 Enter / stdin EOF 后即停止临时实例，因此调用返回时实例已停止（stdin 非交互时尤其如此），返回的连接信息只对应已停止的实例。JSON 解析失败抛出 `EmbeddedPgMaintenanceError`，异常消息中的 stdout 经 `DataSanitizer` 脱敏（R9）。交互式维护请直接运行 sidecar CLI 或维护脚本（见 9.5）；机器入口若需「启动实例并保持存活、由调用方连接」，须单独设计。

#### 9.8 密码文件与备份的安全要求

- **Windows**：`<app data>/postgres/16/runtime/password` 以 DPAPI 加密存储（文件内容为 `PGPW2:<hex blob>`），仅当前 Windows 用户可解密；复制到其他机器/账号后无法解密，应用将视为启动失败。
- **Unix**：`runtime/password` 使用 `0600` 权限（`password_file_perms_ok`）保护明文。
- **目录说明**：应用运行时数据目录 `<app data>/postgres/16/`（含 `runtime/`）与离线备份 `backups/` 目录不应放入云同步目录（OneDrive / iCloud / 网盘等）。Windows 上 DPAPI 密钥绑定本机+当前用户，云同步可能触发不一致副本、或让密钥在本机外的副本无法解密；备份文件本身未加密（见安全检视 F19），请勿将备份置于不受控的共享位置。

#### 9.9 凭证丢失与数据损坏的故障分流

> 适用场景：`run` / `dump` / `restore` / `maintenance-shell` 因密码文件问题返回 exit 16，或数据目录损坏（run 返回 exit 40 / doctor `issues` 报损坏嫌疑）时，按本节定位处理路径。命令细节见 9.2~9.6，密码文件保护方式见 9.8。

**保全前置条件**（执行任何重置/恢复操作前逐项确认）：

1. **应用完全退出**：维护命令均持维护锁，qTrading 或另一维护进程运行中返回 exit 50；存在活实例时先 `stop`（9.6）。
2. **先 doctor 定位再动手**：doctor 只读、不需要密码、不获取维护锁（9.2），以 JSON `issues` 字段区分「凭证问题」与「数据损坏」；诊断前不删除、不改名任何数据目录。
3. **确认恢复点**：恢复只能依赖既有备份文件（`<app data>/backups/` 下的 dump 文件，或自行指定过的输出路径）。**凭证已丢失时无法再执行 `dump` 补做备份**（dump 同样需要读取密码文件），请先确认既有备份存在再选择路径。
4. **不手动触碰数据目录**：`data`、`.bak-*`、`.restore-*` 目录是恢复与回退的资本；restore 默认模式会自动把原目录保留为 `.bak-*`（9.4），无需也不应提前手动改名。
5. **确认磁盘空间**：恢复期间新旧数据并存（9.4 失败边界）。
6. **不手工改认证**：不要手动编辑 `pg_hba.conf` 或手工构造密码文件；`reset-password` 已封装临时 trust + 自动恢复原文件的安全流程。

**四类场景分流**（现象与处理均与 sidecar 实现一致）：

| 场景 | 典型表现 | 定位手段 | 处理路径 |
|------|---------|---------|---------|
| 密码文件缺失 | run/dump/restore/maintenance-shell 返回 exit 16，stderr 提示「密码文件缺失（…）：若密码丢失请先走 reset-password 流程」 | doctor JSON `password_file_present: false` | 数据目录未初始化（`initialized: false`）：无需维护，直接启动应用会自动 initdb 并生成密码文件。已初始化：`issues` 无数据损坏项走 9.9.1 reset-password；有数据损坏项走 9.9.2 |
| 密码文件不可解密 | Windows 上密码文件存在（`password_file_present: true`）但上述命令仍 exit 16；常见于密码文件被复制到其他机器/Windows 账号（DPAPI 绑定本机+当前用户，9.8）或系统用户配置变更 | `password_file_present: true` 与 exit 16 组合（doctor 不校验可解密性） | 走 9.9.1 reset-password；成功后新密码文件覆盖旧文件，无需手动清理 |
| 密码不匹配 | run 启动后健康检查认证失败，stderr 提示「认证失败（密码与 cluster 不匹配…）：改回原 data_dir、走 reset-password、或改用外置模式」，exit 16（28P01） | stderr 提示 + exit 16 | 先确认 `--data-dir` 没有指错（提示中的「改回原 data_dir」即针对该情形）；确认无误后走 9.9.1 reset-password，使密码文件与数据库凭据重新一致 |
| 数据损坏 | run 返回 exit 40；doctor `issues` 报 pg_control/WAL 损坏嫌疑、`critical_files_missing` 非空、版本不匹配等 | doctor JSON `issues` | 走 9.9.2 数据损坏恢复路径 |

##### 9.9.1 重置密码（reset-password）

```bash
sidecars/qtrading-pg-sidecar reset-password --data-dir <数据目录> [--username <角色>]
```

> 维护脚本（`qtrading-db-maintenance.bat` / `.sh`）未路由该命令，须如上直接调用 sidecar binary 并显式传 `--data-dir`。

行为与前提（与 sidecar 实现一致）：

- **不需要旧密码**：临时将 `pg_hba.conf` 置为仅 `127.0.0.1` trust 启动临时实例执行 `ALTER USER <角色> PASSWORD`（`<角色>` 默认为 `postgres`），随后重写 `pg_hba.conf` 为 scram-sha-256；出错路径自动恢复原 `pg_hba.conf`。
- **自定义用户名**：`--username <角色>` 为可选参数，默认 `postgres`；自定义超级用户名的实例须传入与既有 PGDATA 超级用户一致的角色名（与 run 的 `--username` 相同），否则临时实例认证失败。改用户名需重建 cluster，reset-password 不会重命名角色。
- **不触碰业务数据**：只重置认证凭据；成功后生成新的随机密码写入密码文件（Windows DPAPI 加密 / Unix 0600，见 9.8），覆盖旧文件。完成后重启 qTrading 即可，随后可按 9.3 重新 `dump` 建立新恢复点。
- **前提**：数据目录已初始化（`PG_VERSION` 存在，否则 exit 40）；应用完全退出且无活实例（exit 50；残留 stale pid 自动清理，活实例须先 `stop`）。
- 其余退出码见 9.6：临时实例启动失败 / ALTER USER 失败 / 新密码文件写入失败 → exit 16；`pg_hba.conf` 重写失败 → exit 30。

##### 9.9.2 数据损坏的恢复路径

restore（9.4）依赖两个输入：**可读的密码文件**（初始化新目录、保持凭据一致）与**备份文件**，不依赖原数据目录能否启动。按以下顺序分流：

1. **密码文件可用** → 直接按 9.4 执行 restore（默认模式原子切换，原目录自动保留为 `.bak-*`）。
2. **密码文件缺失/不可解密，且原目录 `PG_VERSION` 仍存在** → 先走 9.9.1 reset-password（不动业务数据），成功后再按 9.4 restore。若 reset-password 因数据损坏失败（临时实例无法启动等），转入下一分支。
3. **密码文件不可用且无法 reset-password**（目录损坏至 `PG_VERSION` 缺失，或临时实例始终无法启动）→ **无受支持的自动路径**：restore 因读不到密码文件返回 exit 16，reset-password 因目录未初始化返回 exit 40。此时若存在同级的 `.bak-*` / `.restore-*` 目录，可作为最后手段手动处理（改回原路径前先确认其 `PG_VERSION` 与文件完整性，风险自担，建议联系维护者）；否则把损坏目录移出数据目录路径后由应用全新初始化，**库内数据不可恢复**。
4. **无任何恢复点**（既无备份文件，也无 `.bak-*` / `.restore-*` 目录）→ 数据不可恢复，只能移走损坏目录后全新初始化并重新同步数据。

> 数据完好而仅凭证丢失时（前三类场景），无需先恢复数据：reset-password 不动业务数据，重置成功后即可正常使用并重新备份。

#### 9.10 端到端连通性验证脚本

`scripts/verify_embedded_pg_connect.py` 为 Phase 0 一次性 spike，在临时工作目录验证四客户端（asyncpg / psycopg2 / SQLAlchemy sync / SQLAlchemy async）、Alembic `upgrade head` 与 bundled `pg_dump`/`pg_restore` roundtrip：

```bash
python -m scripts.verify_embedded_pg_connect --sidecar <sidecar> --work-dir <临时目录>
```

- 密码文件按 Windows DPAPI（`PGPW2:`）/ Unix 明文格式解析后再构造连接 URL（复用运行时 `read_embedded_password`），密文不会被当作明文密码；
- 非 Windows 平台若工作目录内已有 DPAPI 密文，脚本在启动 sidecar 前以格式/环境错误失败，且不修改该密码文件（避免 sidecar 按 Fresh data dir 覆盖凭据）；
- sidecar stdout（ready JSON 机器协议）显式按 UTF-8 解码，出现 U+FFFD 时明确失败；结果行中的密码经 `DataSanitizer` 脱敏。

### 10. 运行 embedded 模式真实 sidecar 测试

> 适用场景：验证内置 PostgreSQL（子进程启动）真实场景的端到端覆盖，包含真实 Rust sidecar binary + 真实 PostgreSQL 16。

#### 10.1 测试范围

| 测试文件 | 层级 | 覆盖内容 |
|---------|------|---------|
| `tests/integration/test_embedded_postgres_real_sidecar.py` | 集成 | 真实 sidecar 启动协议（ready JSON、password_file、sha256 校验、stop 释放进程、日志收集） |
| `tests/integration/test_embedded_pg_migration_regression.py` | 集成 | embedded PG 上 Alembic 完整迁移回归（upgrade head / downgrade base / upgrade head / check） |
| `tests/integration/test_embedded_pg_dao_rw.py` | 集成 | CacheManager + DAO 读写（StockDao / QuoteDao 批量 upsert、事务回滚） |
| `tests/integration/test_embedded_pg_bootstrap.py` | 集成 | `prepare_database_runtime()` embedded 路径启动协调 + 完整 bootstrap 流程 |
| `tests/e2e/test_onboarding_embedded_real.py` | E2E | 真实 sidecar 完整应用启动 + Onboarding UI 流程（Linux only，Windows skipif） |

所有测试标记 `@pytest.mark.embedded_real`，使用 `real_embedded_pg` session-scoped fixture 共享 sidecar 实例（避免每个测试重复 initdb）。

#### 10.2 本地运行前提

sidecar binary 三种来源（按 `tests/_sidecar_binary.py::find_sidecar_binary()` 定位顺序）：

1. **环境变量**（推荐）：`SIDECAR_BINARY_PATH` 指向 binary 绝对路径
2. **开发模式默认路径**：`sidecars/qtrading-pg-sidecar[.exe]`（cwd-relative）
3. **cargo build 产物**：`sidecars/qtrading-pg-sidecar/target/release/qtrading-pg-sidecar[.exe]`

**方式 A：从 GitHub Release 下载**（推荐，无需 Rust 工具链）

```bash
# 1. 查找最新 sidecar-v* release
gh release list --repo <your-repo> --limit 100 --exclude-drafts --exclude-pre-releases | grep "sidecar-v"

# 2. 下载对应平台 binary + sha256sums（以 Linux x86_64 为例）
gh release download <tag> --repo <your-repo> \
  --pattern qtrading-pg-sidecar-linux-x86_64 \
  --pattern sha256sums-x86_64-unknown-linux-gnu.txt \
  --dir sidecars/qtrading-pg-sidecar/target/release/

# 3. rename 为期望的 binary 名
mv sidecars/qtrading-pg-sidecar/target/release/qtrading-pg-sidecar-linux-x86_64 \
   sidecars/qtrading-pg-sidecar/target/release/qtrading-pg-sidecar

# 4. 设置环境变量（SHA256 从 sha256sums 文件提取）
export SIDECAR_BINARY_PATH=$(pwd)/sidecars/qtrading-pg-sidecar/target/release/qtrading-pg-sidecar
export SIDECAR_SHA256=$(awk '{print $1}' sidecars/qtrading-pg-sidecar/target/release/sha256sums-x86_64-unknown-linux-gnu.txt)
```

**方式 B：cargo build**（需要 Rust 工具链）

```bash
cd sidecars/qtrading-pg-sidecar
cargo build --release
# binary 位于 sidecars/qtrading-pg-sidecar/target/release/qtrading-pg-sidecar[.exe]
```

#### 10.3 运行命令

```bash
# 集成测试（串行 -n 1 避免 sidecar 实例并发竞争）
python -m pytest tests/integration/test_embedded_postgres_real_sidecar.py \
                 tests/integration/test_embedded_pg_migration_regression.py \
                 tests/integration/test_embedded_pg_dao_rw.py \
                 tests/integration/test_embedded_pg_bootstrap.py \
                 -v --tb=short -n 1

# E2E 测试（Linux only，Windows skipif）
python -m pytest tests/e2e/test_onboarding_embedded_real.py -v --tb=short
```

#### 10.4 skip 行为

sidecar binary 缺失时（三种来源均未找到），`real_sidecar_binary` fixture 触发 `pytest.skip("real sidecar binary not found")`，所有 `embedded_real` 测试自动 skip（不 fail）。这确保本地开发不强制依赖 sidecar binary。

#### 10.5 CI 集成

CI 通过 `.github/workflows/ci_cd.yml` 的 `embedded-tests` job 自动运行（Linux + Windows matrix）：
- 从源码 `cargo build --release` 编译 sidecar binary（不依赖外部 release，CI 自包含）
- 设置 `SIDECAR_BINARY_PATH` + `SIDECAR_SHA256` + `QTRADING_DATABASE_MODE=embedded` 环境变量
- 串行运行集成测试（`-n 1 -p no:randomly` 禁用并发与随机化，避免 session fixture 状态冲突）+ Linux E2E 测试
- `build-windows` job 依赖 `embedded-tests` 通过后才构建 release installer
- 其结果由聚合门禁 `CI Gate` 校验：main 分支的 required checks 为 `CI Gate` 与 `Docs Consistency Check`，`embedded-tests` 本身不是独立 required check，需在 branch protection 中手动配置（见 [ci-cd.md](./ci-cd.md)）

> sidecar binary 的 stable release 由独立的 `.github/workflows/sidecar.yml` release job 发布（推送 `sidecar-v*` tag 触发），用于 `build-windows` job 的 release installer 打包。`embedded-tests` job 用源码编译确保测试最新代码，与 release 流程职责分离。

---

### 11. 新增一个应用服务

新增/修改 `services/` 下的非 UI 应用服务（或跨层编排逻辑）时，按以下步骤执行（canonical 正本见 [application-service.md](../patterns/application-service.md)「路由（必读 / 条件触发 / 完成判定）」）：

1. **单例 vs 非单例判定**：读 [singleton-lifecycle.md](../architecture/singleton-lifecycle.md)「注册单例」与「非单例服务」两张表。持有全局共享状态 / 需跨调用点共享 / 是资源生命周期所有者 → `@register_singleton` + `_reset_singleton`（R15）；否则按需实例化 + 构造器注入（如 `BacktestService`）。改单例注册必须同步更新 singleton-lifecycle.md 表格。
2. **错误分类**：挂 `classify_error()` + `classify_severity()`（CONTRIBUTING「错误处理标准模式」）；`system` 级上抛、`recoverable`/`operational` 层内降级；涉及外部 IO 的方法挂 `@log_async_operation(threshold_ms=PerfThreshold.XXX)`。
3. **编排边界**：外部动作/定时触发用 `TaskManager.submit_task()`（协程内同步阻塞仍经 `ThreadPoolManager.run_async()`，R16）；周期性定时用 `SchedulerService`。
4. **取消与生命周期**：轮询/长生命周期任务的优雅停止须先核对 [exceptions.yml](../governance/exceptions.yml) EX-0017 的**具体登记范围及全部有效条件**（`paths` + `validity_criteria`，AND 语义见 ADR-0018 C15）；**新增轮询服务不能自动继承**该例外，须另按 R5 规则判断（确需偏离时依治理流程登记）；`asyncio.CancelledError` 必须 `raise`（R2）。
5. **单测**：按 CONTRIBUTING「变更类型 → 最小验证子集」配套（R19）；Service 单测模板见 [testing.md](./testing.md)。
6. **接线**：启动编排/调度注册按第 3 步边界接入（`app/` 层注入或 `SchedulerService.register_job`）。

---

### 12. 运行期排障

> 适用场景：应用可启动或可获取诊断产物，但出现崩溃、性能劣化、数据异常等运行期问题的定位。
> 开发期常见问题（单测状态污染 / Ruff / Pyright 等）的「现象 → 原因 → 排查点」正本见 [CONTRIBUTING.md 排查典型问题](../../CONTRIBUTING.md#排查典型问题)，本节以引用方式指向该正本，不再复制其条目。

#### 12.1 日志与崩溃产物位置

应用日志统一落在 `<app data>/logs/`（真相源为 `utils/logger.py` 的 `LOG_DIR = <USER_DATA_ROOT>/logs`）：

| 产物 | 位置 | 用途 |
|------|------|------|
| 全量日志 | `logs/app.log`（`RotatingFileHandler` 轮转） | 按时间线定位异常起点 |
| 错误日志 | `logs/error.log` | 只看 ERROR 及以上，快速收敛范围 |
| 最新日志 | `logs/latest.log` | 快速查看最近一轮运行 |
| 诊断包 | `logs/diagnostics_<时间戳>_<随机>.zip` | `SystemDiagnosticsCollector.export()` 生成，含 `diagnostics_summary.json` 与 `app.log`/`error.log` 末 500 行（经 `DataSanitizer` 脱敏） |

诊断包可从 设置 → 系统 → 导出诊断 触发（`ui/views/settings_tabs/system_tab.py`），或直接调用 `utils/diagnostics.py` 的 `SystemDiagnosticsCollector.export()`。

#### 12.2 性能劣化三步排查

按顺序执行，命中即停：

1. **看 `PerfThreshold` 告警**：慢操作由 `@log_async_operation` / `@track_performance()` 按 `utils/log_decorators.py::PerfThreshold` 档位触发告警；先在 `app.log` 捞出超阈值的操作名与耗时，确认劣化落在哪一层（DAO / 外部网络 / AI 推理）。
2. **`EXPLAIN` 定量**：若告警指向数据库（`base_dao` 的 `Slow Read`/`Slow Write`/`Slow UPSERT`），对涉及 SQL 执行 `EXPLAIN (ANALYZE, BUFFERS)`，核对是否缺索引 / 数据量过大 / N+1。
3. **核对覆盖率**：确认劣化路径是否被测试覆盖，用 `scripts/check_diff_coverage.py`（diff coverage ≥ 80%）与 `scripts/check_per_file_coverage.py`（单文件 ≥ 80%）定位未覆盖分支；未覆盖的高耗时路径优先补测，避免劣化无回归兜底。

#### 12.3 运行期「现象 → 原因 → 排查点」表

| 现象 | 可能原因 | 排查点 |
|------|---------|--------|
| 应用启动即崩 / 打不开 | PG 数据目录损坏或维护锁冲突 | 先跑离线诊断 `sidecars/qtrading-pg-sidecar doctor`（流程见本文档第 9 章），诊断结论看输出 JSON 的 `issues` 字段（doctor 退出码 0 不代表健康）；exit 40（数据目录异常）/ exit 50（维护锁冲突）是 `run`/`stop` 等命令的退出码 |
| 进程无栈静默退出 | 未捕获异常或原生扩展崩溃 | 查 `logs/error.log` 与 `logs/latest.log`；仍无线索则按 12.1 导出诊断包 |
| 界面卡死 | 主循环被同步 IO/CPU 阻塞 | 在 `app.log` 搜超 `PerfThreshold` 的告警；核对 UI 事件是否经 `ThreadPoolManager.run_async()` 提交（R16） |
| 数据库连接断开后操作持续失败 | PG 进程整体不可用，连接池无法自愈 | PG 恢复后重跑任务即经既有引擎 `pool_pre_ping`（默认开启）恢复连接，无需 `init_db()`；`init_db()` 仅做 schema 初始化且幂等，非空引擎不因 `init_db(force=True)` 重建引擎/连接池；需彻底重建时按顺序 `await CacheManager.close()` → `await CacheManager.init_db()`。不作后台自动重连；生命周期契约见 [data-sync.md](../patterns/data-sync.md) |

### 13. 获取新闻情绪模型产物（finbert-gguf-v* Release）

> 适用场景：首次启用本地新闻情绪打分（[ai-service.md](../patterns/ai-service.md)）需三个模型文件——编码器 `.gguf` 与分类头 `head.npz` 由 CI 微调产线（`.github/workflows/finbert-train.yml`）发布于 `finbert-gguf-v*` Release；`tokenizer.json` 不随 Release 分发，从 HF 基座仓库获取（基座名与固定 revision 见 Release note 的 lineage 段）。

```bash
# 1. 查找最新 finbert-gguf-v* release
gh release list --repo <your-repo> --limit 100 --exclude-drafts --exclude-pre-releases | grep "finbert-gguf-v"

# 2. 下载模型产物（finbert2-news-f16.gguf + head.npz + SHA256SUMS.txt）
gh release download <tag> --repo <your-repo> --dir ai_models --clobber

# 3. SHA256 完整性校验（三文件同目录，输出两个 OK）
cd ai_models && sha256sum -c SHA256SUMS.txt

# 4. tokenizer.json 从 HF 基座仓库下载（<revision> 替换为 Release note 登记的基座 revision）
curl -L -o tokenizer.json \
  "https://huggingface.co/valuesimplex-ai-lab/FinBERT2-base/resolve/<revision>/tokenizer.json"
```

下载完成后到 设置 → AI 大脑 → 模型管理，新建/编辑连接并选择 `gguf_sentiment` 适配器（编码模型/分类头/分词器三路径，手输 + 文件选择器）：表单保存仅校验三路径非空，**保存成功不等于模型可用**（保存只让配置生效，不触发模型校验）；首次加载/打分时才校验 GGUF 魔数、分类头结构与分词器文件——旧入口 `score_texts` 校验不过整体返回 `None`，统一连接入口 `score_for_connection` 返回 `ScoringOutcome(status="unavailable")` 并由 `gguf_sentiment_adapter` 转译为 `RuntimeError`（语义正本见 [ai-service.md](../patterns/ai-service.md)）；模型来源与合规由用户承担。

---

## 完成判定（canonical 入口）

- 改动类型对应本文件某章的完整执行（如「7. 新增回测配置」），产物可运行
- 内置 PG 维护（第 9 章）等操作已按章节步骤完成并校验结果

_最小验证命令：_ 按操作实际触达的层（`data/`/`ui/`/`services/` 等）运行 CONTRIBUTING「变更类型 → 最小验证子集」对应最小子集；文档改动 → `python scripts/check_docs_consistency.py`。
