# 测试规范

> 来源：从 CONTRIBUTING.md 迁移

> 宪法依据：CLAUDE.md §3.1 R7（测试状态污染红线）与 §1.2（最小实现与验证）；实现细则以本节为准。

### 测试架构

分为 `unit/` (单元测试, 纯逻辑隔离), `integration/` (集成测试, 依赖 PostgreSQL), `e2e/` (端到端测试)。Flutter Web CanvasKit 渲染行为与 E2E 避坑指南详见 [`docs/flet/canvaskit-rendering-e2e-guide.md`](../flet/canvaskit-rendering-e2e-guide.md)。

测试 marker 清单见 [`pyproject.toml`](../../pyproject.toml) 的 `[tool.pytest.ini_options].markers`（含 `unit` / `integration` / `e2e` / `slow` / `network` / `database` / `migration` / `ai` / `no_auto_mock` / `mutates_config` / `no_db` 等）。本文档不手工维护子集，以 `pyproject.toml` 为单一事实源。

### 测试资产地图

> 仓库测试资产规模约 **530 个 `.py`**（`tests/` 递归计数，不含 `__init__.py` 及 conftest/fixture/builders 等辅助文件；数字为时点快照、随开发增长漂移，以实测为准）。本节是测试资产的可发现索引：先查"去哪个目录、按什么关键词、用什么 fixture"，再着手写，避免重复造轮子（§3.2 复用优先）。entry-level 运行命令见「marker → 运行命令」表；E2E / embedded 完整前置见 [how-to.md「10. 运行 embedded 模式真实 sidecar 测试」](../guides/how-to.md#10-运行-embedded-模式真实-sidecar-测试)。

#### 测试目录 → 覆盖对象 → 如何定位

| 测试目录（glob） | 覆盖对象 | 如何定位（关键词 / glob） | 新增用例入该目录的条件 |
|---|---|---|---|
| `tests/unit/test_*.py`（顶层，约 240 个文件） | 各层纯逻辑单测 + **治理/文档门禁**（见下） | `tests/unit/test_<主题>.py`；按类名如 `test_no_cancelled_error_swallow.py`（R2）/ `test_no_class_attr_asyncio_primitives.py`（R11）/ `test_architecture_boundaries.py`（R1）/ `test_redline_checks.py` / `test_data_dictionary_alignment.py`（R12）/ `test_cache_manager_dao_registry.py`（R13）/ `test_r8_enforcement.py`（R8）/ `test_i18n_*.py` | 不依赖真实 DB / 外部服务，用 mock 隔离即归此域；工程门禁 / 脚本类变更的配套测试默认放此，但文档静态解析 / 生成 / 结构 / 示例类测试归 `tests/docs/`（见「测试域归属」） |
| `tests/unit/strategies/` | 策略类（`strategies/`） | `strategies/`、`backtest/` 等子目录 | 单测断言 `required_quality_tier` + `_filter_logic`（Polars 夹具） |
| `tests/unit/data/` + `persistence/` + `daos/` + `data/domain_services/` + `data/persistence/daos/` | `data/` 层：DAO / 数据清洗 / 域服务 | `tests/unit/data/**`、`tests/unit/daos/**`、`tests/unit/persistence/**` | 用 mock engine / mock TushareClient 隔离真实 IO（sync/DAO 顶层单测如 `test_holder_sync.py` 亦在此域） |
| `tests/unit/services/` + `ai_service/` | `services/` 层：应用服务 / AI 服务 / 编排 | `tests/unit/services/**`、`services/ai_service/` | 服务单测；涉及 is_refresh 生命周期 / 轮询编排 |
| `tests/unit/ui/`（含 `viewmodels/` / `views/` / `components/`） | `ui/` 层：ViewModel / 视图 / 组件 | `tests/unit/ui/**` | ViewModel 状态快照 + subscribe 断言；`MockFletPage` 页面替身与 `component_renderer` 渲染上下文按需使用 |
| `tests/unit/utils/`、`tests/unit/scripts/` | `utils/` 横切 + `scripts/` 工程工具 | 按被测模块名 `tests/unit/utils/*` | utils / 工程脚本逻辑 |
| `tests/builders/` | 测试数据构建器（`stock_data.py`） | `tests/builders/*.py` | 跨文件共享的最小真实数据集构造（stock_basic / trade_cal / daily_quotes） |
| `tests/integration/`（约 70 个文件） | DAO / 服务 / 模型 / schema（真实 `test_astock` PostgreSQL） | `tests/integration/*.py`；`fixtures/mvd_data.py`；`tests/integration/_db_config.py` | 需真实 DB / schema 的行为验证（标记 `integration`） |
| `tests/e2e/`（+`fixtures/fake_sidecar.py`） | Flet UI 端到端 / embedded 启动 / onboarding 流程 | `tests/e2e/*.py` | 端到端真实运行（标记 `e2e`），依赖 E2E 环境（见下） |

#### 测试域归属（docs 组 vs 应用环境）

> 完成门按测试的**依赖域**归属，不按「是否门禁」一刀切；隔离合同见 [`tests/docs/pytest.ini`](../../tests/docs/pytest.ini) 与 [`tests/docs/test_isolation.py`](../../tests/docs/test_isolation.py)。

| 测试内容 | 归属 | 判据 |
|---|---|---|
| 文档静态解析 / 受控生成 / 文档结构校验（标题 / 链接 / 索引）/ canonical 示例（否定式 API 检查） | `tests/docs/`（docs 组） | 只依赖 Markdown 文本、YAML 作者源与仓库结构，不导入业务模块；由独立 docs 配置收集 |
| 真实应用符号导入、Flet API 字段、业务夹具合同 | `tests/unit/` 顶层（应用环境） | 需要真实 import 或 `MockFletPage` 等夹具；保留 `_reset_all_singletons` autouse fixture（R7） |

- **归 `tests/docs/`**：`test_consistency.py`（文档一致性）· `test_parse.py` · `test_generate.py` · `test_canonical_examples.py` 等；新增静态解析 / 生成 / 结构 / 示例类用例放此，不得引入业务 import（隔离负例由 `test_isolation.py` 静态 + 运行时双重守护）。
- **留应用环境（`tests/unit/` 顶层）**：`test_docs_consistency.py`（应用符号合同 + 旧入口转发）· `test_docs_template_symbols.py`（模板代码块真实 import 可落地性）· `test_docs_accessibility_baseline_api.py`（Flet API 字段）· `test_redline_checks.py`（红线检查）· `test_architecture_boundaries.py`（R1 分层）· `test_import_linter_config.py`（import-linter 契约）· `test_no_cancelled_error_swallow.py`（R2）· `test_no_class_attr_asyncio_primitives.py`（R11）· `test_check_diff_coverage.py` · `test_check_per_file_coverage.py` · `test_check_staged_weak_assertions.py` · `test_scan_weak_assertions.py` · `test_run_pyright_changed.py`。**不得**为了让用例进 docs 组而把真实符号或 Flet API 断言降级为文本 / 正则测试。
- **旧节点仅转发**：迁移后的 `tests/unit/` 旧文件只保留模块级 re-export，同一用例不得在新旧两处各存实现；同一 job 只能选新实现或旧转发之一，显式混选由 `tests/docs/conftest.py` 的收集钩子拒绝（守卫：`tests/docs/test_no_double_collection.py`）。
- **运行方式**：docs 组 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -c tests/docs/pytest.ini --confcutdir=tests/docs tests/docs -q`；应用环境按 `tests/unit/` 常规命令。

#### conftest 层级与 autouse fixture

| 文件 | 作用域 | 关键 fixture / hook |
|---|---|---|
| `tests/conftest.py` | session | `pytest_asyncio_loop_factories()`（Windows SelectorEventLoop）、`singleton_state` 上下文管理器、`mock_external_services` autouse（mock `NewsFetcher`/`ReviewManager`）、`isolate_config_file`、keyring/litellm 全局 mock、`pytest_configure` 早期拦截 |
| `tests/unit/conftest.py` | unit | **`_reset_all_singletons` autouse**（R7 单例隔离）、`_isolate_egress_audit_disk` 等 10 个 autouse 状态重置 fixture |
| `tests/unit/ui/conftest.py` | unit-ui | 单例/状态隔离 fixture + `MockFletPage` 页面替身（无 `Control.page`/`update()` 兼容桩） |
| `tests/integration/conftest.py` | integration | `_isolate_tushare_token_file`、`function_engine` 等；session 级 DB 环境搭建 |
| `tests/e2e/conftest.py` | e2e | session 级真 sidecar 启动 fixture（`real_sidecar_binary_e2e` / `flet_app` / `embedded_wizard_app` 等） |

#### marker → 运行命令

> marker 清单单一事实源为 `pyproject.toml` `[tool.pytest.ini_options].markers`（`unit` / `integration` / `e2e` / `slow` / `network` / `database` / `migration` / `ai` / `no_auto_mock` / `mutates_config` / `no_db` / `embedded_real` / `meta` / `xdist_group` / `timeout_e2e_*`）。以下为常用运行入口。

| 关注域 | 运行命令 |
|---|---|
| 单元测试 | `python -m pytest tests/unit/ -n auto -v --tb=short` |
| 集成测试 | `python -m pytest tests/integration/ -n auto -v --tb=short`（需可创建 `test_*` 库的 PostgreSQL，见 CONTRIBUTING.md「数据库设置」） |
| E2E 本地跑 | 根目录 `python run_e2e_local.py`（绕过 PowerShell ExecutionPolicy，自动设 sidecar/artifact/env 变量） |
| embedded 真实 sidecar 集成/E2E | 见 [how-to.md「10. 运行 embedded 模式真实 sidecar 测试」](../guides/how-to.md#10-运行-embedded-模式真实-sidecar-测试)（前提、命令、skip 行为/CI 均在该节，不复制） |

#### 测试质量治理工具

| 工具 | 用途 | 入口 |
|---|---|---|
| flaky 处置 | 重复跑 pytest 对比多轮结果，定位 flaky nodeid | `python scripts/detect_flaky.py --path tests/unit/ --runs 10 --parallel 4 --reruns 2`；如需仅复跑上次失败用例追加 `--lf`；如需排除某个不应每轮重复的慢测试追加 `--deselect <nodeid>` |
| 弱断言治理 | 扫描弱断言（裸布尔 / pass / Mock 弱断言等），baseline 增量阻断 | CI：`python scripts/scan_weak_assertions.py --base tests/weak_assertion_baseline.json`（baseline 条目数只降不升，`--update-baseline` 开发态覆盖）；pre-commit：`scripts/check_staged_weak_assertions.py`（仅阻断新增）；行内白名单 `# noqa: weak-assertion <reason>` |
| 弱断言棘轮（常驻） | 跨版本只减不增 + 自动收缩 + 改名继承 | `scan_weak_assertions.py --guard --base tests/weak_assertion_baseline.json --baseline-ref <rev> --require-baseline-ref [--main-tip origin/main]`（不扫描、不写盘；跨版本只减不增须与基准版本比对，而 CI 的 `pre-commit run --all-files` 显式 `SKIP` 该增量 hook，故必须在常驻 `coverage-ratchet-guard` job 独立执行）；`--shrink-baseline --snapshot <静态快照> --expected-tree-sha` 按实测配额单调 min 收缩并推进 `baseline_commit`（新鲜度只看源码树 + pyproject 指纹，`--expected-sha` 仅作锚点覆盖）；`git mv tests/...` 由 `-M50%` 改名继承（本地比较到 index） |
| i18n 死键棘轮 | 死键只减不增、旧死键复用时自动回收 | `python scripts/ratchet_common.py --i18n-check`（实时实测，baseline 外新死键即失败）/ `--i18n-guard --base <rev> [--main-tip]`（常驻守卫）/ `--i18n-shrink --snapshot ...`（写回 job）；扫描口径 `collect_unreferenced_i18n_keys` 与 `test_i18n_keys_completeness.py` 共用，测试不再硬编码 `_BASELINE_CEILING` |

### 测试编写规则

- **单例隔离**: 单元测试（`tests/unit/`）由 `tests/unit/conftest.py` 的 `_reset_all_singletons` autouse fixture 自动重置所有注册单例。集成测试和 e2e 测试不自动重置单例，需手动管理。需精细控制单例初始化状态时（如测试 `__init__` 重复初始化防护），可使用 `singleton_state` 上下文管理器：

  ```python
  from tests.conftest import singleton_state

  with singleton_state(TaskManager, extra_attrs=["_initialized"]):
      mgr = TaskManager()
      # 测试逻辑...
  # 自动恢复原始单例状态
  ```

- **外部服务 Mock**: 单元测试由 `mock_external_services` autouse fixture 自动 mock 外部网络调用 (`NewsFetcher`/`ReviewManager`)。测试自身模块需跳过 mock 时，在文件顶部声明 `pytestmark = pytest.mark.no_auto_mock`。

- **Mock 规范**: `keyring` 和 `litellm` 在 `tests/conftest.py` 中全局 mock (session 别，`pytest_configure` 早期拦截)，每个测试后清理状态。
- **异步测试**: 使用 `pytest-asyncio`，`asyncio_mode = "auto"` 自动处理 (`async def test_xxx()` 即可)。
- **事件循环 scope**（事实源 [`pyproject.toml`](../../pyproject.toml) `[tool.pytest.ini_options]`）：
  - **unit test**：`asyncio_default_test_loop_scope = "function"`（每个测试独立循环，隔离单例/loop-local 状态，避免测试间污染）
  - **integration / e2e**：在 `tests/integration/conftest.py` 等处通过 `@pytest_asyncio.fixture(scope="session", loop_scope="session")` 显式 override，复用 session 级事件循环以降低启动开销
  - Windows 事件循环通过 `tests/conftest.py::pytest_asyncio_loop_factories()` hook 返回 `asyncio.SelectorEventLoop`，与原 `WindowsSelectorEventLoopPolicy` 等价（hook 替换了 pytest-asyncio 已废弃的 `event_loop_policy` fixture）
- **配置隔离**: 测试使用临时配置文件 (`tempfile.mkdtemp`)，通过 `pytest_configure` 在 import 之前重写 `utils.config_handler.CONFIG_FILE`。
- **DB 隔离**: 集成测试默认使用 `test_astock_<run-id>_<worker>`（run-id 由 controller 生成并经 `TEST_DB_RUN_ID` 传给 xdist worker），该库为本次 run 独占，允许首次 clean slate 与会话结束清理；显式 `TEST_DB_NAME` 视为外部共享目标，默认只创建不删除，需 `TEST_DB_ALLOW_REBUILD=1` 才允许重建。CI 通过 service container 启动 PostgreSQL 16，模拟最低兼容外置环境；生产内置 sidecar 的精确版本以 `pyproject.toml` 的 `[tool.qtrading.sidecar].postgresql_version` 为准，通过 `TEST_DB_*` 环境变量配置。
- **`embedded_real` 独占库重置**（真实 sidecar PG）：纯 `public` DAO / 业务状态用例用 `dao_embedded_pg` fixture（`url` 指向同一 sidecar 实例上的独占库 `test_embedded_dao[_<worker>]`），session 内只跑一次 `alembic upgrade head`，用例级重置调用 `tests/integration/_dao_reset.py` 的 `truncate_dao_tables()`（单条 `TRUNCATE ... RESTART IDENTITY CASCADE`）。**不要**在这些文件里再写 `DROP SCHEMA public CASCADE` + 全量迁移：那是 O(用例数) 的 DDL 成本（曾是 `ci-checks-embedded` 的主要瓶颈）。DBOS 多 schema / DDL 迁移专项与 sidecar 生命周期用例仍用 `real_embedded_pg`（默认库）并保留独立重建，两者物理隔离。

### E2E 超时预算（单一口径）

E2E 的墙钟预算由三层组成，任一层的数值都必须从同一来源派生，**测试文件里不得手写超时数值**：

| 层 | 承载点 | 取值来源 | 缩放 |
|---|---|---|---|
| 整例预算（per-test marker） | `pytest.mark.timeout(..., func_only=True)`（由 `tests/e2e/conftest.py` 的 `pytest_collection_modifyitems` 注入） | `tests/e2e/timeouts.py::PER_TEST_BUDGET_MS[kind]`（含 `OVERRIDES`） | × `E2E_TIMEOUT_MULTIPLIER`（CI 与 `run_e2e_local.py` 均为 2.0；`slow` 用例取 `max(·, 2.5)`） |
| 步骤预算 | `FletPage._tm()` / `AnchorPage._tm()` | `TIMEOUTS.*` | 同上 |
| Playwright 隐式默认 | `BrowserContext.set_default_timeout()` | `TIMEOUTS.PW_DEFAULT`（30s，等于 Playwright 内置默认，保证本地不收紧） | 同上 |
| setup / teardown | 播种 `SEEDING_DEADLINE_S`、应用启动 `APP_STARTUP_S`、页面打开 `TIMEOUTS.PAGE_OPEN` | 各自内部 deadline（带诊断日志） | **不占整例预算**（`func_only=True`） |

> `func_only=True` 是必须项：pytest-timeout 默认把整个 runtest 协议（setup + call + teardown）计入同一计时窗口，于是 session 级播种（`SEEDING_DEADLINE_S`，实证耗时可达 294s）会吃掉首个 smoke 用例的 60~120s 预算并被硬杀——与本层要消除的失效模式同源。

#### 类别 → 预算

| 类别 marker | 基础预算 | 用途 |
|---|---|---|
| `timeout_e2e_smoke` | 60s | 冒烟（anchor / DOM 基础可用性） |
| `timeout_e2e_standard` | 180s | 常规业务流程 |
| `timeout_e2e_real` | 600s | 真实 sidecar + 真实内置 PG |

`PER_TEST_BUDGET_MS` 的 `OVERRIDES` 只为**有实证缘由**的用例保留独立预算，缘由就地写在 `OVERRIDES` 注释里（当前：`test_r01_dialog_height.py`、`test_news_risk.py`）。新增 override 必须在 PR 中给出触发它的失败 run 编号；override **只能抬高**，低于其类别预算即被门禁拒收（防止 real 被静默降为 standard）；键为文件名，同名测试文件会被拒收。

#### 不变量（评审判据）

1. `tests/e2e/**` SHALL NOT 出现 `pytest.mark.timeout(...)`（别名导入如 `pt.mark.timeout` 同样禁止）；整例预算一律由 conftest 按类别 marker 注入——**唯一例外**是 `tests/e2e/conftest.py` 的注入实现本身。
2. `tests/e2e/**` SHALL NOT 出现裸数字 `timeout=` / `timeout_s=` / `set_default_timeout(数字)`；Playwright 调用要么传 `self._tm(TIMEOUTS.X)`，要么留给 context 默认值，setup deadline 一律引 `TIMEOUTS.*`。helper 的 `timeout_ms=` 参数属步骤预算（由 `_tm` 缩放），取值优先用 `TIMEOUTS.*`（存量字面量不作为本条判据）。
3. 每个 `tests/e2e/**/test_*.py` SHALL 恰好声明一个 `timeout_e2e_{smoke|standard|real}` 类别 marker。
4. 整例预算 SHALL ≥ 该用例**调用阶段**最长串行等待链的上界：`Σ(每步基值 × 重试次数) + 取证/截图余量`。setup / teardown 不占整例预算（`func_only=True`），其上界由播种 deadline、应用启动 deadline、`PAGE_OPEN` 与隐式默认各自约束。超出即上调类别或登记 `OVERRIDES`，不得依赖 marker 硬杀兜底。

#### 为什么必须单一口径（失效模式）

`pytest-timeout --timeout-method=thread` 是**硬杀**：进程被终止后 junit、Playwright trace、失败截图全部不落盘，CI 只剩裸 `exit code 1`。当"步骤预算随倍率放大、整例预算没放大"时，用例会在每一步都还合法的前提下被 marker 杀掉——2026-12-29 run `52459384473` 的 `E2E Tests (Windows) (core-a)` 即为此例：`test_screener_anchor_click_run_button_triggers_callback` 空转 52s 后撞 60s marker，而同一 commit 的前一次运行该用例 call 仅 4.35s。三层同源后可保证"步骤合法 ⇒ 整例不会被提前杀"，失败将以真实断言/异常的形式出现并带诊断上下文。

#### 门禁

- `scripts/check_e2e_timeouts.py`（pre-commit `e2e-timeout-check`）：静态校验上述不变量 1–3，以及预算表自洽（`CATEGORY_MARKERS` 覆盖 `PER_TEST_BUDGET_MS`、类别 marker 已在 `pyproject.toml` 注册、`OVERRIDES` 键唯一对应真实测试文件、值为正整数毫秒且不低于其类别预算）。已知未覆盖：helper 的 `timeout_ms=` 参数、`**{"timeout": ...}` 与位置参数形式（Playwright 相关 API 均为关键字参数）。
- `tests/unit/test_e2e_timeout_budget.py`：以**性质断言**守护预算表与注入契约（不断言具体数值快照，避免棘轮类基线被冻结），并验证门禁对违规样例确实报错。
- 非用例预算的固定值（子进程退出等待、就绪探测单次 HTTP 超时、故意触发 `TimeoutError` 的 1ms 哨兵、播种 / 应用启动 deadline）同样集中在 `TIMEOUTS` 中并标注**不参与倍率缩放**，以免与预算倍率混淆。

### 覆盖率要求

> [!NOTE]
> 覆盖率阈值分两层：**绝对下限**在 `pyproject.toml`，**单调水位**在根目录 `coverage-baseline.json`。
> - **整体覆盖率（下限 + 单向棘轮）**：下限见 `pyproject.toml` 的 `fail_under`（目前 ≥ 85%，`precision = 2`），实际门槛为 `max(基线有效水位, fail_under)`。水位只升不降，由 `scripts/check_coverage_ratchet.py --check` 在 `ci-coverage` 合并报告后以整数基点判定（`(覆盖行+覆盖分支)×10000 // (语句+分支)`）；main 实测超过水位时由 `coverage-ratchet-update` job 自动开 PR 抬升（抬升前扣 20bp 噪声余量，余量只降不升且上限 50bp）。下调水位必须人工新增 `history[].kind=lower` 条目（含 `reason` / `approved_by`），由常驻 `coverage-ratchet-guard` job 校验。机制细节见 [ci-cd.md「覆盖率单向棘轮」](./ci-cd.md)。CI 另强制下方单文件 ≥80% 与 diff coverage ≥80%
> - **单文件覆盖率**：具体数值见 `pyproject.toml` 中的 `per_file_minimum`（目前为 ≥ 80%，由 `scripts/check_per_file_coverage.py` 强制检查）
> - **分层单文件覆盖率（分层渐进棘轮）**：`services/`、`strategies/`、`data/` 单文件阈值 ≥ 90%，`ui/` ≥ 85%（`pyproject.toml` `per_file_minimum_by_path`，最长前缀匹配，未匹配目录仍按默认 ≥ 80%），`enforce_layered = true` 对**新文件（含重命名/移动后的路径）立即生效**；存量未达标文件走根目录 `coverage-file-floors.json` 的**单调水位过渡清单**（条目值为实测向下取整到整数基点，实测 ≥ 水位即通过，水位只升不降，下调须 `history` 中 `kind=lower` 的 `reason`/`approved_by` 审批条目）。判定优先级：放宽例外（阈值低于默认的登记条目，带复核期）> 过渡清单 > 分层阈值 + 高水位。`--check` 阻断、`--report` 输出分层达标率与清单对账、`--guard --base "$(git merge-base origin/main HEAD)" --main-tip origin/main` 校验 schema / 跨版本不回退 / 抬升时的源码树指纹（`--base` 必须是本分支 merge-base，直接用 `origin/main` 会把「分支尚未同步主干」误判为放宽）、`--write-floors` 按实测抬升/回收条目（由 `coverage-ratchet-update` 自动执行，须携带 `coverage-snapshot-meta.json`）。口径细则见 [config-quality-perf.md「单文件覆盖率分层渐进棘轮」](../patterns/config-quality-perf.md#单文件覆盖率分层渐进棘轮d37)
> - **逐文件高水位（v2 `watermarks`）**：已达分层阈值的文件按整数语句+分支口径记录稀疏高水位（50bp 整档、20bp 余量、目录封顶 `[tool.custom_coverage] per_file_cap*`，有效封顶 = `max(封顶, 硬底线)`），判定为 OR 容忍（覆盖率不低于水位或缺失数不增）；只升不降，`git mv` 后由写回自动迁键。本地只改一两个文件时按两步快检（均在仓库根执行，第二步读第一步生成的 `coverage.json`）：① `python -m pytest tests/unit/test_<module>.py --cov=<package.module> --cov-branch --cov-fail-under=0 --cov-report=json`；② `python scripts/check_per_file_coverage.py --files <path/to/module.py>`
> - **基线数据的断言必须写成性质、不得冻结快照**：`coverage-file-floors.json` 的 `floors` 是会被 `--write-floors` 逐条回收至空的迁移台账，根目录/tests 下的棘轮基线同理。单测只能断言 schema 与不可退化性质（如「高水位清单非空」「条目水位不低于默认阈值」「条目指向的文件存在」），**禁止**断言条目数量 / 具体水位值。原因：棘轮写回 PR 只改基线数据、被判非代码类，重型 job（含单测）按设计跳过，冻结快照的断言不会在该 PR 内被发现，只会在后续任意代码 PR 上把无关改动拖红
> - **覆盖率源**：`core`, `app`, `data`, `services`, `strategies`, `utils`, `ui`, `config`, `main`（排除 `tests/`, `scripts/`, `data/tiktoken_cache/`）
> - **覆盖率排除行**：`pragma: no cover`、`if __name__ == "__main__"`、`if TYPE_CHECKING:`、`raise NotImplementedError`、`...`
> - **覆盖率 omit 文件**：`pyproject.toml` `[tool.coverage.run].omit` 含 `main.py`（标注 `NOTE(lazy)`；`main.py` 已瘦身为入口，可测的启动/关闭逻辑拆至 `app/application.py` 并由集成测试覆盖；移除 omit 的触发条件是补充入口 `ft.run` 分支单测后重新评估）

### 测试编写模板

> R19（未配套测试的业务逻辑变更）由 CI 强制，AI 必须交付符合项目约定的测试。下列模板为可直接复制的最小可运行样例（真实测试惯例摘录，`how-to.md` 各流程末尾的"编写单测"指向此处对应模板锚点）。

#### 模板 1：DAO 单测（mock engine 隔离 DB）

```python
# pyright: reportArgumentType=false, reportAttributeAccessIssue=false
import pandas as pd
import pytest
from unittest.mock import AsyncMock, MagicMock
from sqlalchemy.ext.asyncio import AsyncEngine

from data.persistence.daos.holder_dao import HolderDao

pytestmark = pytest.mark.unit


def _make_dao():
    dao = HolderDao(MagicMock(spec=AsyncEngine))
    dao._save_upsert = AsyncMock(return_value=5)
    dao._read_db = AsyncMock(return_value=None)
    dao._write_db = AsyncMock(return_value=0)
    return dao


@pytest.mark.asyncio
async def test_save_valid():
    dao = _make_dao()
    df = pd.DataFrame({"ts_code": ["000001.SZ"], "end_date": ["20240630"], "holder_num": [100]})
    assert await dao.save_holder_number(df) == 5
    dao._write_db.assert_called_once()
```

要点：用 `MagicMock(spec=AsyncEngine)` 构造 DAO 隔离真实 DB；对 `_save_upsert` / `_read_db` / `_write_db` 打 `AsyncMock` 桩；busy 写入路径等若涉事务须覆盖 `_guarded_begin`（可 `@asynccontextmanager` mock）。对应 [how-to.md 第 2 条流程第 4 步](../../docs/guides/how-to.md#2-新增一个-dao)。

#### 模板 2：ViewModel 单测（state 快照 + subscribe 通知）

```python
import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock

from ui.viewmodels.system_viewmodel import SystemViewModel

pytestmark = pytest.mark.unit


def _subscribe(vm):
    snapshots = []
    vm.subscribe(lambda s: snapshots.append(s))
    return snapshots


@pytest.mark.asyncio
async def test_command_updates_state(monkeypatch):
    # 覆盖 VM 依赖（ConfigHandler / TushareClient / ThreadPoolManager），
    # 使 ThreadPoolManager.run_async 直接调用同步函数（避免线程池依赖）
    mock_client = MagicMock()
    mock_client.probe_api_capabilities = AsyncMock(return_value={"daily": True})

    async def _mock_run_async(task_type, func, *args, **kwargs):
        return func(*args, **kwargs)

    mock_tp = MagicMock()
    mock_tp.return_value.run_async = _mock_run_async

    monkeypatch.setattr("data.external.tushare_client.TushareClient", lambda: mock_client)
    monkeypatch.setattr("utils.thread_pool.ThreadPoolManager", mock_tp)

    vm = SystemViewModel()
    snapshots = _subscribe(vm)
    await vm.on_tier_changed("points_5000")

    assert vm.state.probe_result is not None
    assert any(s.probe_result is not None for s in snapshots)  # subscribe 通知收到
```

要点：`vm.subscribe(cb)` 收集 state 快照；`await vm.<command>(...)` 触发；断言 `vm.state` 不可变快照 + 快照列表（验证订阅通知，对应 mvvm.md VM 契约）。VM 构造依赖外部 service 时用 `monkeypatch.setattr` 覆盖依赖（必要时 `MagicMock(spec=...)` 强制接口契约）。对应 [how-to.md 第 4 条流程第 5 步](../../docs/guides/how-to.md#4-新增一个-ui-视图)。

#### 模板 3：异步取消单测（R2 取消传播）

```python
import asyncio
import pytest
from utils.async_utils import gather_return_exceptions_propagating_cancel

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_cancelled_error_propagated():
    async def ok():
        return "ok"

    async def cancel():
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await gather_return_exceptions_propagating_cancel(ok(), cancel())
```

要点：R2（异常吞没）唯一可自动验证的表达方式即 `pytest.raises(asyncio.CancelledError)`。凡涉业务并发的循环/分组收集逻辑，须断言取消不被吞没。

#### 模板 4：策略单测（Polars 夹具 + 依赖声明）

```python
import pandas as pd
import polars as pl
import pytest

from data.persistence.quality_gate import QualityTier
from strategies.market import VolumeBreakoutStrategy

pytestmark = pytest.mark.unit


def test_required_quality_tier():
    assert VolumeBreakoutStrategy.required_quality_tier == QualityTier.SILVER


def test_market_trend_filter_selects_in_range():
    strategy = VolumeBreakoutStrategy()
    df = pd.DataFrame(
        {
            "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
            "pct_chg": [3.0, 8.0, 5.0],
            "turnover_rate": [5.0, 5.0, 5.0],
            "total_mv": [100.0, 200.0, 300.0],
        }
    )
    lf = pl.from_pandas(df).lazy()
    result = strategy._filter_logic(lf, {"params": {}}).collect()
    assert set(result["ts_code"].to_list()) == {"000001.SZ", "000003.SZ"}
```

要点：先断言 `required_quality_tier` 类属性（质量门控依赖声明，对应 §3.2 强制要求）；用 `pd.DataFrame` → `pl.from_pandas().lazy()` 构造向量化输入，断言 `_filter_logic` 结果。对应 [how-to.md 第 3 条流程第 7 步](../../docs/guides/how-to.md#3-新增一个策略)。

---

## 完成判定（canonical 入口）

> 完成门按本次变更**实际触域**分条件适用：只要求触及的域过门，不要求无关文件改动过门（R19 仅约束业务逻辑变更；纯测试 / 纯文档 / 纯配置改动不触发覆盖率义务）。

- **新增/修改单测**：新测试已按对应「测试编写模板」落地（DAO / ViewModel / 异步取消 / 策略），未发明未对齐的非标准写法；单例隔离、Mock 规范等「测试编写规则」依从
- **新增/修改业务逻辑**（R19 触发时）：配套测试同步新增/更新，覆盖率达标（单文件 ≥ 80%、diff coverage ≥80% 与整体门槛 `max(基线水位, fail_under=85%)` 均为 CI 强制；分层阈值为 advisory）
- **新增/修改集成测试**：标记 `integration`，连接本次 run 独占的 `test_*` 库，DB 隔离约定依从
- **新增/修改 E2E 用例**：按要求串行/网络隔离（Windows skipif 等既有约定）依从
- **测试门禁 / 工程脚本变更**：按「测试域归属」落位——文档静态解析 / 生成 / 结构 / 示例 → `tests/docs/`；真实应用符号 / Flet API / 业务夹具合同 → `tests/unit/` 顶层

_最小验证命令：_ `ruff` + `pyright` + 对应 `tests/unit/`/`tests/integration/`；
        E2E → `python -m pytest tests/e2e/`；文档改动 → `python scripts/check_docs_consistency.py`；
        docs 组测试改动 → `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -c tests/docs/pytest.ini --confcutdir=tests/docs tests/docs -q`。
