# 配置管理、质量门控、性能监控

> 来源：从 CONTRIBUTING.md 迁移

> 宪法依据：CLAUDE.md §3.2（质量门控、`@log_async_operation` 强制）与 §1.2（最小实现与验证）；实现细则见本节。

### 配置管理

`ConfigHandler` 使用读写锁 (`rwlock.RWLockFair`) 保护并发访问。敏感信息优先使用 `keyring`，降级到 AES-GCM 加密文件 (`utils/security_utils.py`)。

**统一模型管理配置域（S1，[ADR-0014](../adr/0014-unified-model-scheduling.md) / 本地未入库设计稿 `reviews/模型统一.md` §5；该设计稿当前工作区已不存在，契约以本段与 ADR-0014 为准）**：`model_management` 域的保存与读取有独立契约，普通键的 `save_config` 不适用于该域：

- **锁顺序固定「跨进程文件锁 → RWLock」**（`utils/config/storage.py` `_config_file_lock`，filelock 锁文件 `CONFIG_FILE.lock`）：`save_config` / `ensure_defaults` / `compare_and_save_model_management` 全部走该顺序，锁内重读磁盘为基底，不用旧缓存整字典覆盖新内容；磁盘损坏时中止保存返回 `False`（`ensure_defaults` 同样中止补全/清理，保留损坏原件不重建默认，F10），不以空基底覆盖。已初始化安全子域结构损坏（F08 语义）在 `save_config`（基底与合并结果纵深拦截）/ `ensure_defaults` / `load_config` 缓存装载处同样拒绝，禁止经 Pydantic 默认值洗白为空安全态。
- **CAS 保存**：`compare_and_save_model_management(expected_revision, payload, operation_id, *, update_security_state=False)`——revision 不符返回 `revision_conflict`；成功时 `config_revision+1` 与 `last_config_commit` 回执（operation_id / committed_revision / 非敏感指纹 / 时间戳）随同一次 `os.replace` 落盘。结果明确前不自动重试、不轮换凭据、不回滚。
- **安全子域保护**：`update_security_state=False`（草稿路径）时 payload 的 `security_state` 被磁盘现值替换；安全子域只经 `ModelConfigurationService.grant_egress / revoke_egress / revoke_credential` 专用命令修改（`security_revision` 单调递增，安全命令同时递增 `config_revision`）。
- **新鲜读取**：`read_model_management_fresh()` 按相同锁顺序重读磁盘、校验后刷新缓存并返回深拷贝；磁盘损坏 / 校验失败抛 `ConfigFreshReadError`（禁止静默落默认）。快照创建与 `authorize_attempt` 必须用此入口，不走 `load_config()` 缓存命中路径。
- **服务层三态转译**：ConfigHandler 返回中性 `ModelManagementSaveResult`（五态），`services/model_configuration_service.py` 转译为 `ConfigurationSaveOutcome` 三态（committed / not_committed / commit_unknown，ADR-0014 §4）；回执丢失按相同锁顺序重读磁盘凭 operation_id 确认。F11：提交三态按阶段区分——写前故障为 not_committed（零写）；os.replace 成功后故障由 CAS 总异常分支按相同锁顺序读回凭回执裁决（匹配 → committed，无法证明 → commit_unknown），不得据异常推断未提交。
- **迁移确认流程（S6）**：`migration_transition` 域类型收紧为 `utils/config_models.py::MigrationTransitionConfig`（transition_id / owner_session_id / 单调 `transition_epoch` / phase / 租约过期时间 / 跨月 `legacy_seals`，旧数据 `None` 兼容）；`ModelConfigurationService.begin_migration`（pending→draining，同 owner 续租、异 owner 拒绝、过期接管均 epoch 单调）/ `seal_legacy`（draining→sealed，跨月 `legacy_seals` 同月同 seal_id 幂等、异 seal_id 拒绝）/ `activate`（sealed→`migration_state="active"`，transition 保留作审计）三命令全经 `compare_and_save_model_management` CAS 落盘。

### 数据质量门控

使用 `@require_quality(QualityTier.SILVER)` 确保只有数据质量达标才执行逻辑。质量分层: `CRITICAL(0)` → `BRONZE(1)` → `SILVER(2)` → `GOLD(3)`。`STRICT_QUALITY_GATE` 环境变量（默认开启）**不是全部门控总开关**，仅控制 processor 缺失分支的放行；`@require_quality` 装饰的方法经 `data/persistence/quality_gate.py` 的 `_check_tier` 依次判定，四场景行为如下：

- **E2E 模式**（`E2E_TESTING=true`，判定统一收口于 `utils/app_env.py` 的 `is_e2e_mode`；打包分发版恒为 False）：绕过全部门控直接放行，记 warning 留痕，与 `STRICT_QUALITY_GATE` 取值无关。
- **processor 缺失**（方法上下文中找不到 `data_processor`）：默认严格模式抛 `QualityGateError`；`STRICT_QUALITY_GATE=false` 时改记 error 日志并放行——这是该开关**唯一**的作用范围。
- **等级不足**（processor 存在且当前等级低于要求；未初始化按 `CRITICAL` 计，声明 `required_tables` 时取各表最小等级）：无论开关取值，一律抛 `QualityGateError` 拦截。`from_attr` 形式下策略类属性缺失同样直接抛，不受开关影响。
- **窗口缺口**（`require_continuous_window=True` 且等级达标后采样检测到缺失交易日）：无论开关取值，一律抛 `QualityGateError` 拦截；fast-path 未跑深扫描时不拦截（详见下文区间完整性门控）。

`STRICT_QUALITY_GATE=false` 属调试便利而非生产选项：非 E2E、非 DEBUG 模式下应用启动时会被 `app/bootstrap.py` 的启动校验以 `RuntimeError` 拒绝。

**区间完整性门控（`require_continuous_window=True`，D2-9）**：仅当策略声明逻辑需要**连续数据窗口**（如基于 MA/RSI 等滚动窗口指标、且窗口内任一天缺失都会使结果失真）时，在 `@require_quality` 上追加该参数。语义：等级达标后再做区间完整性检查——依据 `processor._scan_missing_dates`（`run_quality_scan` 采样的缺失交易日代理证据），若采样检测到任何缺失交易日，即便等级达标也抛 `QualityGateError` 拦截，防止「策略所需窗口恰好缺某天」仍放行。默认 `False`，不改变既有策略行为。定义见 `data/persistence/quality_gate.py`（`require_quality` 的 `require_continuous_window` 关键字参数）；真实引用点：`strategies/oversold_strategy.py` 的 `async def filter` 上 `@require_quality(QualityTier.SILVER, require_continuous_window=True)`（配合策略类属性 `required_tables = ("daily_quotes",)` 的 per-table 门控；`require_quality` 仅接受 `min_tier` / `from_attr` / `require_continuous_window`，不接收 `required_tables` 关键字参数）。向量化 `PolarsBaseStrategy` 走 `required_quality_tier` 类属性，不适用本参数。

**`data/sync/` 层豁免说明**：`data/sync/` 作为数据同步入口，负责从外部 API（Tushare / AKShare 等）拉取并写入原始数据，是质量门控的数据**来源**而非消费方；下游 `strategies/` 与 `services/` 强制通过 `@require_quality` / `required_quality_tier` 声明所需质量等级后再消费 `data/sync/` 产出的数据。因此 `data/sync/` 层不声明 `required_quality_tier`，避免数据生产者自我断言其产出质量造成职责混淆。

### 性能监控装饰器

`utils/log_decorators.py` 提供：

- `@log_async_operation(operation_name="fetch_data", threshold_ms=500)` — 异步操作日志 + 性能监控 + 自动脱敏
- `@track_performance(threshold_ms=PerfThreshold.EXTERNAL_NETWORK)` — 纯性能追踪 (轻量)
- `@log_ui_action(component_name="Settings", action_type="Click")` — UI 交互埋点
- `AsyncOperationLogger` — 复杂流程分段日志上下文管理器
- **取舍**: 同一函数只挂一个性能装饰器，优先选 `@log_async_operation` (功能更完整)。

**标准性能红线 (`PerfThreshold`)**: 具体数值见 `utils/log_decorators.py`，涵盖内存计算/DB单查询/外部网络/DB批量IO/AI推理/全局初始化六类场景。

### 线程池任务类型与计算适用判据 (CON-16)

`ThreadPoolManager` 提供 `TaskType.IO` 与 `TaskType.CPU`：
- `TaskType.IO`：网络、数据库、磁盘等阻塞 IO 操作（高并发，由连接池与背压预算硬钳制，见 `utils/config/db.py::get_max_io_workers()`）。
- `TaskType.CPU`：**仅适用于释放 Python GIL 的密集计算**（如 Polars 表达式、NumPy 数组计算、C 扩展等）。
- **纯 Python 密集循环**：纯 Python 循环在线程池内会产生严重 GIL 争抢，不仅无法利用多核，还会争抢事件循环线程导致 UI 卡顿。桌面应用模型下不引入多进程池（避免进程间序列化开销与打包复杂度）；**所有 CPU 密集型计算必须改用 Polars 向量化表达**。

**热重载语义（D7-2）**：线程池配置热重载（`ThreadPoolManager.reload_config`）**不取消在途排队工作**——旧池以 `cancel_futures=False` 关闭，已排队、尚未启动的工作在旧池内自然执行完，新提交走新池；只有停机路径（`ThreadPoolManager.shutdown()` 与 reload 中「swap 前检测到停机」的早退分支）才用 `cancel_futures=True` 取消排队工作，两条路径语义必须分离。原因：取消排队工作会经 `loop.run_in_executor` 的 Future 链接把等待它的协程一并取消（`CancelledError`，R2 上抛），使运行中的同步任务 / 夜间预测被误判为「用户取消」终止（检视报告 09-24 批次 §2 MAJOR-02；该报告本地未入库、当前工作区仅存 01~05，结论以本段与 `utils/thread_pool.py` 的 D7-2 注释为准）。

### 金额/数量列阈值比较（R20）

调整或新增涉及金额、数量列（`north_money` / `net_amount` / `amount` / `total_mv` / `circ_mv` / `vol`）的
阈值、筛选或比较时，必须经 `threshold_in_data_unit()`（`strategies/utils.py`）统一单位换算后再比较；
各列数据单位声明分散于 `data/constants.py`：`HSGT_COLUMN_UNITS`（`north_money` 百万）、
`TOP_LIST_COLUMN_UNITS`（`net_amount` 元）、`DAILY_QUOTES_COLUMN_UNITS`（`vol` 手）三个字典，
以及 `BLOCK_TRADE_AMOUNT_UNIT`（`amount` 万元）等单列常量；`total_mv` / `circ_mv` 未登记常量表，
由调用点 `declared_unit` 实参声明（现为 `wan_cny`）。并按需用
`get_column_unit()` / `get_column_unit_source()` 显式取单位。直接按字面数值比较会因单位差（如北向
资金以百万元计、龙虎榜净买入额以元计）产生量纲偏差，违反 R20（见 CLAUDE.md §3.1）。

> **操作指引**：修改配置项或调整性能相关阈值，入口见 [CLAUDE.md §1.8 决策树](../../CLAUDE.md#18-任务类型--必读文件-决策树)（「修改配置项 / 性能优化 / 阈值调整」均路由到本节）；完整新增策略/DAO 的落地流程见 [docs/guides/how-to.md](../guides/how-to.md)。

### 单文件覆盖率分层渐进棘轮（D37）

覆盖率阈值配置单一正本分布在两处，职责不同：**绝对阈值**在 `pyproject.toml` 的
`[tool.custom_coverage]`（`per_file_minimum` 默认 80、`per_file_minimum_by_path` 分层
`services/`·`strategies/`·`data/` ≥ 90、`ui/` ≥ 85、`enforce_layered = true`、`per_file_cap` /
`per_file_cap_by_path` 逐文件高水位封顶），**存量水位**在根目录 `coverage-file-floors.json`
（与 `coverage-baseline.json` 同层的独立文件，抬水位不改 `pyproject.toml`）。门禁脚本为
`scripts/check_per_file_coverage.py`。

- **新文件立即适用分层阈值**：没有过渡期，也没有「豁免清单」入口；`coverage-file-floors.json`
  只按**精确文件路径**登记存量条目。
- **判定优先级**：**放宽例外 > 过渡清单 > 分层阈值 + 高水位**。放宽例外即
  `per_file_minimum_by_path` 中阈值低于 `per_file_minimum` 的条目（当前为 5 个 Agent 服务层
  平台性覆盖来源，70%，带 `per_file_minimum_reevaluate_at` 复核期「豁免必带有效期」）；它已是
  该文件的唯一门禁，故**不得**再在过渡清单登记同一文件（配置层以 exit 2 拒绝双重登记）。
  过渡清单适用于「存量未达标、仍在收紧路上」的文件；分层阈值适用于其余全部文件，并对已达标
  文件叠加 `watermarks` 高水位。
- **逐文件高水位（v2 `watermarks`，稀疏存储）**：已达分层阈值的文件记录整数语句+分支口径
  水位（`denominator = num_statements + num_branches`、`missing = missing_lines +
  missing_branches`、`measured_bp = covered * 10000 // denominator`），判定为 OR 容忍
  （实测覆盖率不低于水位，或缺失数不多于水位）；按 50bp 整档抬升、余量 =
  `noise_margin_bp`（20bp）+ 一个整档（50bp）。余量必须叠加整档：分档取整会向下吞掉余量，
  只扣 20bp 时水位可能只比实测低 1 个覆盖单元（`10000 / 分母` bp），单次抖动即令水位高于
  真实可达值而被常驻门禁判红。封顶由
  `[tool.custom_coverage] per_file_cap`（默认 85）与 `per_file_cap_by_path`（`core/`/`strategies/`
  95、`data/`/`services/`/`utils/` 90、`ui/`/`app/` 85，最长前缀匹配）控制，**有效封顶 =
  `max(封顶, 硬底线)`**；封顶等于硬底线的目录（如 `services/` 90）不写占位条目。
- **水位单调**：条目值为实测百分比向下取整到整数基点（`82.61% → 8261`，生成与判定共用同一
  换算），CI 校验「实测 ≥ 水位」；`floors` 与 `watermarks` **只升不降**。下调必须在
  `coverage-file-floors.json` 的 `history` 新增
  `{"kind": "lower", "path", "from_bp", "to_bp", "reason", "approved_by"}` 审批条目，且
  `from_bp`/`to_bp` 必须与基准版本/新版本的区间一致。
- **重命名/移动**：`floors` 按「新文件」处理（路径变化后立即适用分层阈值，禁止借改名把文件搬到
  阈值更低的层），旧条目须同 PR 原子删除；`watermarks` 由 `--write-floors` 依据
  `baseline_commit` 做 `git diff -M50%` 自动迁键。改名锚的取值顺序：基准版本基线中的
  `baseline_commit` 非全 0 且是 HEAD 祖先时优先用它（覆盖「PR 的 `git mv` 已合入、自动写回 PR
  尚未合并」的窗口），否则回退 `RATCHET_GIT_BASE`（merge-base / push 的事件前提交）。锚点陈旧
  （squash/rebase 后不是 HEAD 祖先）或全 0 时只告警不阻断（避免修复 PR 被 base 侧旧锚点死锁），
  写回侧锚不可用时 `::warning::` 安全跳过迁键而不让 `git diff` 崩溃。本地 `--check` 可用环境变量
  `RATCHET_GIT_BASE=<merge-base>` 触发同一重命名继承。
- **过期条目必须回收**：实测达到分层阈值时 `floors` 条目即为僵尸，`--check` 输出 `[INFO]` 提示
  （不阻断），`--write-floors` 自动删除并（在封顶有余量时）转入 `watermarks`。
- **模式与退出码**：`--check`（默认，CI 阻断；`--files <p...>` 本地单文件快检）/
  `--report`（分层达标率 + 清单对账，不阻断）/ `--guard [--base <rev>，默认 origin/main]
  [--main-tip <rev>]`（schema、`enforce_layered` 必须为 true、僵尸条目、阈值/封顶/水位相对基准
  不回退、`floors` 不得新增、下调必须带审批；`--main-tip` 下抬升水位强制
  `source_tree_sha == HEAD` 源码树指纹）/ `--write-floors`（按实测抬升与回收，原子替换；必须提供
  `--coverage-meta` 并核验源码树/pyproject 指纹，失配安全跳过）。退出码 0 通过 / 1 门禁失败 /
  2 输入非法（清单缺失、schema 坏、rev 不可解析、采集故障即语句总数为 0）。
- **生成/抬升命令**（CI `coverage-ratchet-update` 自动执行，Linux）：
  `python scripts/check_per_file_coverage.py --write-floors --coverage-file coverage.json
  --coverage-meta coverage-snapshot-meta.json --expected-tree-sha <python-tree-sha>`；对账：`--report --coverage-file coverage.json`
  （每条输出「实测基点 vs 登记水位」，偏差应为 0）。新鲜度只看源码树 + pyproject 指纹：
  不传 `--expected-sha`（它只是 `baseline_commit` 审计锚），否则纯文档 PR 合入后 commit
  前进会让逐文件基线恒定跳过、与整体覆盖率写入分裂。

> 变更 `pyproject.toml` 分层阈值或 `coverage-file-floors.json` 时，最小验证为
> `python scripts/check_per_file_coverage.py --guard --base "$(git merge-base origin/main HEAD)" --main-tip origin/main`
> （`--base` 必须是本分支 merge-base；直接用 `origin/main` 会把「本地分支尚未同步主干」误判为
> 「本 PR 放宽」而假红）+
> `tests/unit/test_check_per_file_coverage.py` + `tests/unit/test_coverage_file_floors_guard.py` +
> `python scripts/check_docs_consistency.py`（若同改文档）。

### 高危压制与圈复杂度棘轮（S3）

- **`suppressions-baseline.json`**（仓库根，硬锁 0 新增）：冻结生产 7 目录 + `config.py`/`main.py` 的文件级
  `# ruff: noqa` / `# flake8: noqa`、行尾生效 `# noqa`（排除 `# noqa: R4/R16/R20/...` 红线豁免与
  `# noqa: weak-assertion`）、`pyproject.toml` 的 `[tool.ruff.lint.per-file-ignores]` 与
  `[tool.importlinter.contracts].ignore_imports`、`tests/` 中无理由 `# type: ignore[code]`。
  复合语句只取「语句头部签名」（`if cond: ...  # noqa` 的 body 改动不改变签名），签名不含行号，
  以 `规则|路径|kind|detail` 指纹冻结。新增压制即阻断。**行内豁免只有后两类不计入本基线**
  （判据：`scripts/check_redlines.py` 的 `_file_suppression_hits` + `_SPECIAL_NOQA_ITEM_RE`）：
  ① 普通 Ruff 规则 `# noqa: <code> <理由>`（如 `# noqa: E501`）——写理由**不**构成豁免，仍按行尾压制
  计入基线，新增即被 `--kind suppression --check`（常驻守卫）阻断；确需新增须
  `python scripts/check_redlines.py --kind suppression --write --allow-growth --reason "<理由>"`
  写入基线，并由 CODEOWNERS 审批该基线变更；
  ② 红线专用 `# noqa: R<n> <理由>`（如 `# noqa: R4 合法日志文案`）与弱断言专用
  `# noqa: weak-assertion <理由>`——不计入本基线，理由必填（缺理由由对应门禁单独报错）；
  ③ `# type: ignore[code]  # 理由`——由 `scripts/check_type_ignore_reason.py` 校验理由，
  仅 `tests/` 中无理由的 `# type: ignore[code]` 计入本基线。
  红线 / 弱断言豁免须单独成行：`# noqa: R4, E501` 这类混用会整行按普通压制计入基线。
- **`complexity-baseline.json`**（仓库根，先 `advisory`）：复用锁定版 Ruff
  `ruff check --isolated --select C901 --config lint.mccabe.max-complexity=15`，AST 定位
  `C901|<qualname>`（同类同名方法不冲突），只收录 >15 的函数；`--check` 拦截「新增超标函数」与
  「已超标函数继续膨胀」，`mode: advisory` 时只告警。写回对允许值取单调 `min(旧, 实测)`，
  观测 1–2 周后把 `mode` 改为 `enforce` 即完成切换（守卫与 `--check` 读同一字段）。
- **常驻守卫**：两者与红线冻结、弱断言、i18n 死键一同在 `coverage-ratchet-guard` 的 PR /
  merge_group / push main / dispatch 上执行；只改 JSON 基线的非代码 PR 不会触发
  `ci-checks-static` 的 pre-commit，必须由常驻 job 兜底。自动收缩由 `coverage-ratchet-update`
  消费 5 份静态快照完成（零重扫，写回 job 不安装 Ruff）。

> 变更任一静态基线或 `--kind` / `--i18n-*` 行为时，最小验证为
> `python scripts/check_redlines.py --guard --base "$(git merge-base origin/main HEAD)" --main-tip origin/main`
> （与 CI 同口径：`--base` 必须是本分支 merge-base，直接用 `origin/main` 会把「分支尚未同步主干」误判为放宽）+
> `python scripts/check_redlines.py --kind suppression --check` +
> `python scripts/check_redlines.py --kind complexity --advisory --check` +
> `python scripts/ratchet_common.py --i18n-check` +
> `tests/unit/test_redline_checks.py` + `tests/unit/test_ratchet_common.py` +
> `tests/unit/test_ci_meta_contract.py` + `tests/unit/test_coverage_report_workflow.py`。

---

## 完成判定（canonical 入口）

> 完成门按**实际触域**启用，不要求无关改动为过门而修改本文件其他章节（F10）。

- **安全 CAS / 模型管理配置域**（`model_management` / `migration_transition`）：按本文件「配置管理」契约逐项自检（锁顺序、CAS 回执、安全子域保护、新鲜读取、三态转译）；**普通配置项不适用**。
- **普通配置项**（非安全子域、无 CAS 语义）：确认走 `save_config` / `ensure_defaults` 既有路径，不要求改 CAS 或安全命令。
- **量纲相关常量**（金额 / 数量列单位映射）：仅当新增或修改 `total_mv` / `circ_mv` / `north_money` / `net_amount` / `amount` / `vol` 等列的单位声明时，才需同步 `data/constants.py` 单位事实源与本文档 R20 指针；纯开关 / 阈值 / 超时配置**不涉及**单位事实源。
- **质量门控**：仅当改动影响质量等级、`required_quality_tier` 或连续窗口声明时，才核 `@require_quality` 未被绕开。
- **性能监控与线程池**：仅当新增或修改外部 IO、长耗时操作或并发提交路径时，才对照 `@log_async_operation` / `@track_performance` 与线程池任务类型判据（CON-16）。

_最小验证命令：_ 改动 `data/`/`strategies/` → ruff + pyright + `tests/unit/` 对应用例；
        文档改动 → `python scripts/check_docs_consistency.py`。
