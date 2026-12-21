# Contributing to AStockScreener

感谢你考虑为 AStockScreener 做贡献！本文档分为三部分：人类贡献者指南、开发环境与命令参考、实现规范手册。

> **AI 编程助手注意**：[CLAUDE.md](./CLAUDE.md) 是项目宪法（红线、架构边界、交互准则），每次会话自动加载；仅对不自动加载 `CLAUDE.md` 的工具提供 [AGENTS.md](./AGENTS.md)（最小安全集 + 指针）跨工具入口。本文件第三部分「实现规范手册」承接宪法中移出的代码模板与详细规范，需要时按需查阅。
>
> **对应版本**：以 [pyproject.toml](./pyproject.toml) `[project].version` 为唯一正本（版本字面量收敛，见 ADR-0017）。
> **元数据**（P2-07 统一格式，ruleset_version 派生自 ruleset-changelog 顶行）：
> - owner: 架构维护者
> - ruleset_version: 1.12.0（派生自 ruleset-changelog 顶行，规则集版本变更时递增）
> - last_reviewed: 2026-12-15
> - review_triggers: 红线新增/变更、架构边界调整、Flet 升级、检视报告发布时
> - canonical_for: 人类贡献流程、最小命令入口、实现规范手册索引
> - supersedes: 无

## 目录

- [第一部分：人类贡献者指南](#第一部分人类贡献者指南)
  - [行为准则](#行为准则)
  - [如何贡献](#如何贡献)
  - [Pull Request 流程](#pull-request-流程)
  - [代码审查与合并](#代码审查与合并)
  - [Git 工作流与分支策略](./docs/guides/git-workflow.md)
- [第二部分：开发环境与命令参考](#第二部分开发环境与命令参考)
  - [前置要求](#前置要求)
  - [安装步骤](#安装步骤)
  - [数据库设置](#数据库设置)
  - [常用开发与测试命令](#常用开发与测试命令)
  - [交付前 DoD 自检清单](#交付前-dod-自检清单)
  - [代码风格基础](#代码风格基础)
  - [提交信息规范](#提交信息规范)
- [第三部分：实现规范手册](#第三部分实现规范手册)
  - [AI 助手方法论与项目概览](#ai-助手方法论与项目概览)
  - [单例模式实现模板](./docs/architecture/singleton-lifecycle.md)
  - [策略模式实现模板](./docs/patterns/strategy-template.md)
  - [Polars 向量化策略基类](./docs/patterns/polars-vectorized-strategy.md)
  - [AI 策略混入](./docs/patterns/ai-strategy-mixin.md)
  - [DAO 模式](./docs/patterns/dao-pattern.md)
  - [数据同步架构](./docs/patterns/data-sync.md)
  - [TaskManager 任务生命周期](./docs/patterns/task-manager.md)
  - [配置管理、质量门控、性能监控](./docs/patterns/config-quality-perf.md)
  - [MVVM 表现层](./docs/patterns/mvvm.md)
  - [Flet V1 API 关键约束](#flet-v1-api-关键约束)
  - [类型标注与 Pyright 规则](#类型标注与-pyright-规则)
  - [日志规范](#日志规范)
  - [异步编程规范](#异步编程规范)
  - [数据库操作规范](#数据库操作规范)
  - [错误处理标准模式](#错误处理标准模式)
  - [测试规范](./docs/guides/testing.md)
  - [CI/CD 流水线与门禁](./docs/guides/ci-cd.md)
  - [FinBERT 模型产线流水线机制](./docs/guides/finbert-pipeline.md)
  - [标准开发工作流 (How-To)](./docs/guides/how-to.md)
  - [排查典型问题](#排查典型问题)
  - [已知架构技术债 (Known Technical Debt)](#已知架构技术债-known-technical-debt)
  - [AI 代码检视指南](./docs/reviews/ai-review.md)
  - [AI 问题修复指南](./docs/bug-fix/core-protocol.md)
  - [文档索引](#文档索引)

---

# 第一部分：人类贡献者指南

## 行为准则

本项目采用贡献者公约作为行为准则。参与此项目即表示你同意遵守其条款。

## 如何贡献

### 报告 Bug

如果你发现了 bug，请通过 [Bug 报告模板](https://github.com/shi00/qTrading/issues/new?template=bug_report.yml) 提交（空白 issue 已禁用，模板位于 [`.github/ISSUE_TEMPLATE/bug_report.yml`](./.github/ISSUE_TEMPLATE/bug_report.yml)）。提交前请先搜索现有 issues 确认无重复，并按模板填写：问题描述、复现步骤、期望/实际行为、环境信息、影响层与严重度。

### 提出新功能

欢迎提出新功能建议！请通过 [功能请求模板](https://github.com/shi00/qTrading/issues/new?template=feature_request.yml) 提交（模板位于 [`.github/ISSUE_TEMPLATE/feature_request.yml`](./.github/ISSUE_TEMPLATE/feature_request.yml)）。新功能需符合 [CLAUDE.md](./CLAUDE.md) §1.2「最小实现」硬规则与 CONTRIBUTING.md「极简设计方法论背景（Lazy Ladder）」的 6 步极简决策顺序（YAGNI 优先）。提问与讨论请前往 [GitHub Issues](https://github.com/shi00/qTrading/issues)。

### 代码复用与避免重复造轮子

在开始编写新代码前，请务必遵循**复用优先**原则，避免重复造轮子：
1. **优先复用工程已有代码**：开发新功能前，先全局搜索项目中是否已有类似的工具函数、基础类、UI 组件或业务逻辑。
2. **优先使用成熟开源库**：若需引入常见的基础功能，优先采用业界广泛使用、维护活跃的稳定开源库，而非自行实现。
3. **避免无谓的封装**：如果已有成熟库提供了所需功能，请直接使用，不要对其进行单薄的二次封装，除非这种封装能带来明显的业务价值（如统一鉴权、异常转换等）。

### 提交代码

1. Fork 本仓库
2. 使用 worktree 隔离开发（对应 [CLAUDE.md §3.1 R18](./CLAUDE.md#31--绝对禁止)，详见 [Git 工作流与分支策略](./docs/guides/git-workflow.md) 中的「Worktree 强制使用」与「标准工作流」）。**禁止在主工作区直接 `git checkout -b` 开发新特性或跨文件修改**
3. 提交更改 (`git commit -m 'feat: add amazing feature'`)
4. 推送到分支 (`git push origin feature/amazing-feature`)
5. 创建 Pull Request

## Pull Request 流程

### 提交前自检

1. 确保所有测试通过（单元、集成、E2E 视变更范围）
2. 确保代码覆盖率达标（整体 ≥ 85% 由 `pyproject.toml` 的 `fail_under` 强制，另由根目录 `coverage-baseline.json` 的单调水位抬升实际门槛（门槛 = `max(有效水位, fail_under)`，只升不降）；本地与 CI 均生效；单文件 ≥ 80% 与 diff coverage ≥80% 为 CI 强制；分层单文件阈值（新文件立即生效）与存量单调水位过渡清单见 [testing.md](./docs/guides/testing.md) 与 [config-quality-perf.md](./docs/patterns/config-quality-perf.md#单文件覆盖率分层渐进棘轮d37)）
3. 运行 `pre-commit run --all-files`
4. 更新相关文档（README / CLAUDE.md / CONTRIBUTING.md / SECURITY.md 视变更范围）

### PR 描述模板

提交 PR 时，GitHub 会自动加载项目预设的模板内容。
为了避免文档与实际模板内容的漂移不一致，请直接查阅实际文件：[`.github/PULL_REQUEST_TEMPLATE.md`](./.github/PULL_REQUEST_TEMPLATE.md)。

> **注意**：
> - **GitHub Web UI 创建 PR**：自动加载模板，无需手动复制，在草稿基础上如实勾选与填写。
> - **`gh pr create` 创建 PR**：**不会自动加载模板**，body 必须保留模板全部章节结构、按交互能力选参数——本地人工（有 TTY）用 `--template .github/PULL_REQUEST_TEMPLATE.md` 加载；AI/CI（无 TTY）将模板全部章节预填为最终 body 后经 `--body-file` 提交（详见 [Git 工作流与分支策略](./docs/guides/git-workflow.md)「AI 助手创建 PR 标准流程（强制）」）。
> - **CI 运行期间避免编辑 PR 标题/正文**：`pull_request` 显式订阅 `edited` 活动类型（防止 PR 改基后 required check 自锁），因此编辑标题或正文同样会触发一次全量 CI，并按 `cancel-in-progress` 取消在途 run 后从头重跑（十余分钟计费）。请在推送后避免编辑；确需修改时等当次 run 结束再改。该活动类型不可删除。
>
> 无论哪种方式，都必须确认满足“提交前自检清单（强制全部核对）”项。

## 代码审查与合并

### 审查要求

- 所有 PR 需要至少一位 reviewer 批准
- 某些关键路径（如 `data/persistence/`、`strategies/`）需要 CODEOWNERS 批准
- 解决所有 review 意见后才能合并

### 合并策略

我们使用 **Merge Queue** 确保合并安全（合并方式为 **Squash Merge**，保持 main 历史干净，详见下节「Git 工作流与分支策略」）：

1. PR 获得批准后，点击 "Ready for review" → "Merge when ready"
2. 系统会自动将 PR 加入合并队列
3. 在队列中会与 main 最新代码组合后重新运行 CI
4. 通过后自动合并

## Git 工作流与分支策略

> 本节已迁移到 [docs/guides/git-workflow.md](./docs/guides/git-workflow.md)。

---

# 第二部分：开发环境与命令参考

## 前置要求

- Python 3.13+
- PostgreSQL 16+（外置模式需要；内置模式自带 sidecar，精确版本以 [`pyproject.toml`](./pyproject.toml) 的 `[tool.qtrading.sidecar].postgresql_version` 为准，无需安装）
- Git
- [uv](https://docs.astral.sh/uv/getting-started/installation/) (依赖管理工具)

> 升级内置 PostgreSQL：只需修改 `pyproject.toml` → `[tool.qtrading.sidecar].postgresql_version`；`.cargo/config.toml` 由 `scripts/verify_versions.py --fix` 同步生成，CI 镜像与文档由同一门禁校验。

## 安装步骤

```bash
# 克隆仓库
git clone https://github.com/shi00/qTrading.git
cd qTrading

# 创建虚拟环境
uv venv
# 激活虚拟环境（Windows / Linux、macOS 激活命令不同，按你的平台执行）
.venv\Scripts\activate   # Windows (PowerShell / cmd)
# 或 source .venv/bin/activate  # Linux/macOS

# 在项目 venv 内安装依赖（不要使用 --system，否则会装到系统 Python 与 venv 意图冲突）
uv pip install -r requirements.txt
uv pip install -r requirements-optional.txt
uv pip install -r requirements-dev.txt

# 安装 pre-commit hooks
pre-commit install

# 运行测试验证环境
python -m pytest tests/unit/ -v --tb=short -m "not slow"
```

> 项目使用 pre-commit hooks（Ruff lint/format、裸 `type: ignore` 检测、禁止 `IsolatedAsyncioTestCase`、禁临时文件入库、pyright 增量类型检查（staged `.py`）、弱断言增量扫描（staged `test_*.py`，与 CI baseline 一致）、E2E anchor 引用校验、WCAG 主题对比度检查（ui/theme.py 变更时触发）、requirements 同步、版本一致性校验、文档一致性校验、红线自动化校验、import-linter 架构守护），完整 hook 清单与英文 id 见 [ci-cd.md「Pre-commit Hooks」](./docs/guides/ci-cd.md#pre-commit-hooks)（名称级正本，`repo: local` 下 16 个），名称与数量均以 [`.pre-commit-config.yaml`](./.pre-commit-config.yaml) 为唯一正本。
>
> **新特性开发请使用 worktree 隔离**，避免在主工作区直接开发（对应 [CLAUDE.md §3.1 R18](./CLAUDE.md#31--绝对禁止)，详见 [Git 工作流与分支策略](./docs/guides/git-workflow.md) 中的「Worktree 强制使用」）。
>
### 文档一致性校验

> **`docs-consistency` hook → 脚本/函数映射**：文档一致性校验由 [`.pre-commit-config.yaml`](./.pre-commit-config.yaml) 的 `docs-consistency` hook（`entry: python scripts/check_docs_consistency.py`）触发，整脚本全量运行各一致性检查函数；其中 `check_agents_md_sync()` 守护 AGENTS.md 生成区块与 [redlines.yml](./docs/governance/redlines.yml) 的一致性——AGENTS.md 声明句所指「文档一致性校验」即此函数。

## 数据库设置

> [!NOTE]
> 项目默认启用内置嵌入式 PostgreSQL（`embedded_pg_enabled` 默认 `True`），应用首次启动自动初始化数据目录并创建业务库 `qtrading`，**默认模式无需手动创建数据库、无需安装客户端**（嵌入式由 sidecar 自动建库）。本节的 `createdb` 命令仅适用于「显式使用外部 PostgreSQL」的自定义场景。数据库命名约定：
> - **项目名**：`AStockScreener`
> - **嵌入式 PG 业务库（默认）**：`qtrading`（sidecar 自动创建）
> - **外部 PostgreSQL 开发库（可选）**：`astock_screener`（须手动创建，由 Alembic 迁移驱动）
> - **本地集成测试库**：`test_astock_<run-id>_<worker>`（本次 run 独占，由测试配置自动创建与清理；显式 `TEST_DB_NAME` 默认只创建不删除，需 `TEST_DB_ALLOW_REBUILD=1` 才允许重建，详见 [测试规范](#测试规范)）

```bash
# 仅外部 PostgreSQL 场景——创建开发库（库名同为 astock_screener，小写+下划线、非 SQL 保留字，无需引号）
# 跨平台说明：createdb 为 POSIX 客户端命令；Windows/macOS 若未安装 PostgreSQL 客户端，
# 可用 psql 等价（默认连接 localhost:5432，需具备相应凭据）：
#   psql -U <admin> -c "CREATE DATABASE astock_screener"
# 或经 pgAdmin 图形界面创建。
createdb astock_screener

# 运行迁移（嵌入式 / 外部场景通用）
python -m alembic upgrade head
```

## 常用开发与测试命令

**变更相关门禁正本**（下方受控块为 AGENTS.md「最小验证命令」生成区块的唯一渲染源，由 `scripts/check_docs_consistency.py` 解析校验；修改命令或顺序只在本受控块进行，随后同步再生成 AGENTS.md 镜像，勿手工改镜像）：

<!-- generated:min-verify-commands -->
- **变更相关门禁**（提交/PR 前，顺序与 `.github/workflows/ci_cd.yml` 一致）：`ruff check .` → `ruff format --check .` → `pre-commit run --all-files` → `pyright` → `python -m pytest tests/unit/ -v --tb=short`
- **仅 Markdown / 治理文档改动**：`python scripts/check_docs_consistency.py` + `python -m pytest tests/unit/test_docs_consistency.py`
<!-- /generated -->

```bash
# 格式化与静态检查
python -m ruff check . --fix
python -m ruff format .
python -m pyright

# 运行测试（默认 testpaths 已排除 tests/docs 纯文档套件）
python -m pytest tests/unit/ -v --tb=short -m "not slow"
python -m pytest tests/integration/ -n auto -v --tb=short
python -m pytest tests/e2e/ -v --tb=short

# 纯文档独立套件（禁插件自动加载 + 截断业务 conftest，与 docs-ci 的 docs-static 一致）
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -c tests/docs/pytest.ini --confcutdir=tests/docs tests/docs -q

# 覆盖率（业务套件；不要选整个 tests/，否则会连同 tests/docs 混选并被双收集守卫拒绝）
python -m pytest tests/unit tests/integration tests/e2e --cov --cov-report=term-missing --cov-report=json
python scripts/check_coverage_ratchet.py --check
python scripts/check_per_file_coverage.py
# 逐文件快检（开发期只跑改动文件对应模块；--cov 传模块名并加 --cov-fail-under=0）
python -m pytest tests/unit/test_target.py --cov=<package.module> --cov-branch --cov-fail-under=0 --cov-report=json
python scripts/check_per_file_coverage.py --files src/<package>/<module>.py

# 数据库与安全
python -m alembic upgrade head
python -m alembic check
python -m alembic downgrade base
python -m alembic upgrade head
python scripts/run_pip_audit.py --requirements requirements.txt requirements-optional.txt requirements-dev.txt --allowlist .security/audit-allowlist.yml --sources pypi osv

# 依赖同步 (通常由 pre-commit 自动触发)
uv pip compile --universal --no-emit-index-url pyproject.toml -o requirements.txt
uv pip compile --universal --no-emit-index-url --extra dev pyproject.toml -o requirements-dev.txt
uv pip compile --universal --no-emit-index-url --extra optional pyproject.toml -o requirements-optional.txt

# Pre-commit
pre-commit run --all-files

# 启动应用
python main.py
```

**跨平台命令策略（P2-16）**：项目支持 Windows 与 Linux。文档只描述命令目的，不绑定具体 shell（如 `grep`/`source`）；命令以 POSIX 形式给出，Windows 用户按平台对应命令执行（如激活用 `.venv\Scripts\activate`），或改用 `python -m` 等价形式。AI 优先使用 IDE 搜索工具或跨平台 Python 脚本，而非机械执行 POSIX 命令；路径引用统一用仓库相对 POSIX 形式，执行时按当前 shell 转换。

## 交付前 DoD 自检清单

每次提交前对照以下清单自检：

- [ ] Ruff lint + format 通过（`ruff check .` + `ruff format --check .`）
- [ ] Pyright 无新增 error（pre-commit `pyright-changed` hook 自动拦截 staged 文件）
- [ ] 无新增弱断言（pre-commit `weak-assertion-changed` hook 自动拦截，与 CI baseline 一致）
- [ ] 相关单测通过（见下方「变更类型 → 最小验证子集」）
- [ ] 无裸 `# type: ignore`（均带 `[error-code]`，人类理由写在方括号外，对应 [CLAUDE.md R3](./CLAUDE.md#31--绝对禁止)；pre-commit 强制拦截）
- [ ] 新增 `# NOTE(lazy):` 三要素齐全（简化内容 / ceiling / upgrade）
- [ ] 对照 CLAUDE.md §3 红线逐条自查，无违规

### 变更类型 → 最小验证子集

| 改动范围 | 至少运行 |
|---------|----------|
| 仅 Markdown/治理文档 | `python scripts/check_docs_consistency.py` + 相关文档契约测试（`python -m pytest tests/unit/test_docs_consistency.py`）；若修改 redlines/schema/policy，再运行对应治理测试；无需无差别运行 pyright、业务单测和 E2E |
| 仅 `ui/` | ruff + pyright + `tests/unit/ui/` |
| `data/` DAO/模型 | ruff + pyright + `tests/unit/` + `tests/integration/`（需 DB）+ 若涉 schema 则 `alembic check` |
| `strategies/` | ruff + pyright + `tests/unit/` 对应策略用例 |
| 依赖变更 | 编辑 `pyproject.toml` → pre-commit 自动同步 `requirements*.txt`（依赖审计由 CI Security Audit 步骤执行） |
| 质量基线（8 份：`coverage-baseline.json` / `coverage-file-floors.json` / `rust-coverage-baseline.json` / `redlines-baseline.json` / `suppressions-baseline.json` / `complexity-baseline.json` / `tests/weak_assertion_baseline.json` / `tests/i18n_dead_keys_baseline.json`） | 逐基线列出脚本、命令与单测，见本节下方 8 行清单（**不使用 shell `*` 通配**：Windows PowerShell/cmd 不展开通配，清单内命令可直接复制执行）；三类扩增/下调通道互不通用，见本节末段 |

**质量基线最小验证命令**（8 份基线逐条列出；`--base` 取本分支 merge-base——先运行 `git merge-base origin/main HEAD` 取其 SHA 填入 `<merge-base-SHA>`，勿直接传 `origin/main`，否则「本地分支尚未同步主干」会被误判为放宽基线）

| 基线 | 门禁命令 | 对应单测 |
|------|----------|----------|
| `coverage-baseline.json`（整体覆盖率） | `python scripts/check_coverage_ratchet.py --guard --base <merge-base-SHA>` | `tests/unit/test_check_coverage_ratchet.py` |
| `coverage-file-floors.json`（逐文件双段水位） | `python scripts/check_per_file_coverage.py --guard --base <merge-base-SHA>`；单文件快检 `python scripts/check_per_file_coverage.py --files <PATH...>` | `tests/unit/test_check_per_file_coverage.py`、`tests/unit/test_coverage_file_floors_guard.py` |
| `rust-coverage-baseline.json`（Rust 逐 `.rs` 文件行覆盖率） | `python scripts/check_rust_coverage_ratchet.py --guard --base <merge-base-SHA>` | `tests/unit/test_check_rust_coverage_ratchet.py` |
| `redlines-baseline.json`（R20/R21/R24/R4_sql 存量指纹） | `python scripts/check_redlines.py --guard --base <merge-base-SHA>` | `tests/unit/test_redline_checks.py` |
| `suppressions-baseline.json`（高危压制，硬锁 0 新增） | `python scripts/check_redlines.py --kind suppression --guard --base <merge-base-SHA>`；实测另起一条命令 `python scripts/check_redlines.py --kind suppression --check`（两模式互斥，不可合并） | `tests/unit/test_redline_checks.py` |
| `complexity-baseline.json`（圈复杂度 `C901 > 15`） | `python scripts/check_redlines.py --kind complexity --advisory --guard --base <merge-base-SHA>`；实测 `python scripts/check_redlines.py --kind complexity --advisory --check`（依赖锁定版 ruff，见 `requirements-dev.txt`） | `tests/unit/test_redline_checks.py` |
| `tests/weak_assertion_baseline.json`（弱断言） | `python scripts/scan_weak_assertions.py --guard --base tests/weak_assertion_baseline.json`（此处 `--base` 指基线文件路径，非 git 基准）；实测 `python scripts/scan_weak_assertions.py --path tests/ --base tests/weak_assertion_baseline.json` | `tests/unit/test_scan_weak_assertions.py`、`tests/unit/test_weak_assertion_ratchet.py`、`tests/unit/test_check_staged_weak_assertions.py` |
| `tests/i18n_dead_keys_baseline.json`（i18n 死键） | `python scripts/ratchet_common.py --i18n-guard`；实测 `python scripts/ratchet_common.py --i18n-check` | `tests/unit/test_ratchet_common.py`、`tests/unit/test_i18n_keys_completeness.py` |

改动守卫命令或 job 图时，另需运行接线契约：`python scripts/check_ci_meta_contract.py` + `tests/unit/test_ci_meta_contract.py` + `tests/unit/test_coverage_report_workflow.py`。

**三类扩增/下调通道（互不通用，勿写成单一开关）**：

- **覆盖率类**（`coverage-baseline.json` / `coverage-file-floors.json` / `rust-coverage-baseline.json`）：只能抬升；下调唯一合法方式是新增 `history` 的 `kind: lower` 条目（`reason` / `approved_by` 必填，`from_bp` / `to_bp` 须与基准、新版本区间一致）。
- **弱断言**（`tests/weak_assertion_baseline.json`）：扩增须 `--update-baseline` 并同时给出 `--growth-audit-reason` / `--growth-audit-approved-by` / `--growth-audit-pr`（一次性授权留痕），否则只允许收缩。
- **红线存量 / 高危压制 / 圈复杂度**（`redlines-baseline.json` / `suppressions-baseline.json` / `complexity-baseline.json`）：扩增须 `--write-baseline`（`--kind` 独立基线用 `--write`）配 `--allow-growth --reason "<理由>"`，并经 CODEOWNERS 审批；无此组合时只允许 `--prune-baseline` 收缩。
- **i18n 死键**（`tests/i18n_dead_keys_baseline.json`）：只有收缩通道（`--i18n-shrink`），无扩增入口。

写回统一由 CI 自动完成：Python 两份覆盖率基线与 5 份静态基线由 `coverage-ratchet-update` 的自动 PR 完成（根目录 5 份 + `tests/` 2 份双 PR），Rust 逐文件水位由 `sidecar.yml` 写回；勿手改阈值或水位，动态水位以基线 JSON 为正本，本文不复制具体数值。

## 代码风格基础

### Python 代码规范

- 行宽：120 字符
- 缩进：4 空格
- 引号：双引号
- 使用 Python 3.13+ 语法（`X | None` 而非 `Optional[X]`）

### 工具

我们使用以下工具确保代码质量：

- **Ruff**: Lint 和格式化（规则 `F, E, W, UP, B, SIM, BLE, ASYNC, DTZ, RUF`，忽略 `E501, E402, SIM102, SIM105, SIM108, SIM117, BLE001, RUF001, RUF002, RUF003, ASYNC109, RUF102`；`tests/**`、`scripts/**` 另有 per-file ignores，见 `pyproject.toml`）
- **Pyright**: 静态类型检查（`basic` 模式，配置见 `pyrightconfig.json`）
- **pytest**: 测试框架

### 运行检查

```bash
# Lint 检查
ruff check .

# 格式化
ruff format .

# 类型检查
pyright

# 运行测试
python -m pytest tests/unit/ -v --tb=short -m "not slow"
```

### 类型注解

- 所有公共函数必须有类型注解
- 使用 `# type: ignore[错误码]` 格式抑制类型错误；人类理由写在方括号外（`# type: ignore[错误码]  # 原因`，理由可选）
- 禁止裸 `# type: ignore`（即不带 `[error-code]`，即使带理由；pre-commit 会拦截，对应 [CLAUDE.md R3](./CLAUDE.md#31--绝对禁止)）

## 提交信息规范

我们使用 [Conventional Commits](https://www.conventionalcommits.org/) 规范：

```
<type>(<scope>): <description>

[optional body]

[optional footer(s)]
```

### 类型

| 类型 | 描述 |
|------|------|
| `feat` | 新功能 |
| `fix` | Bug 修复 |
| `docs` | 文档更新 |
| `style` | 代码格式（不影响功能） |
| `refactor` | 重构 |
| `perf` | 性能优化 |
| `test` | 测试相关 |
| `chore` | 构建/工具相关 |
| `ci` | CI 配置相关 |

### 示例

```
feat(strategy): add MACD crossover strategy

- Add MACD calculation using Polars
- Implement signal generation logic
- Add unit tests for edge cases

Closes #123
```

---

# 第三部分：实现规范手册

> 本部分承接 [CLAUDE.md](./CLAUDE.md) 宪法中移出的代码模板、详细规范与工作流步骤，供开发人员与 AI 编码助手按需查阅。

## AI 助手方法论与项目概览

> 对应 [CLAUDE.md §1.2 / §2 / §4.1](./CLAUDE.md)。宪法 §1 只保留硬规则与不可逾越项，本节承接被下沉的通用 AI 行为方法论背景（原 §1.3~§1.7）、详细示例、完整技术栈表与完整目录树，供需要深入查阅时使用。

### 极简设计方法论背景（Lazy Ladder）

CLAUDE.md §1.2 保留的「最小实现」硬规则，其完整方法论为 6 步「极简决策顺序」，是对 [Ponytail](https://github.com/DietrichGebert/ponytail) 的 Lazy Ladder 方法论的简化落地。原版 Ponytail 7 层中，「平台原生能力」与「已装第三方依赖」两步针对 Python 桌面应用合并为第 4 步以简化决策。

**极简决策顺序**（命中即采用，不向下探索）：

1. **YAGNI**：这件事真的需要做吗？推测性需求直接跳过。
2. **项目内复用**：本代码库已有业务逻辑封装（服务/工具/混入/组件）可直接复用吗？（排除对第三方库的薄包装）
3. **Python stdlib**：标准库已提供吗？（如 `functools.lru_cache` / `dataclasses` / `pathlib`）
4. **已装依赖原生能力**：Flet / Polars / Pandas / SQLAlchemy 等已装依赖是否原生支持？若项目已有对该能力的薄包装，直接用原生 API。
5. **一行代码**：能否用一行表达（逻辑一行、可读性不降、不违反编码规范）？
6. **最小可工作代码**：写最少能工作的代码，但仍遵守本文件「实现规范手册」、强制模板、专项规范。

**Lazy Ladder 运行规则详解**：

- 决策顺序在理解问题后运行，不替代理解。先读代码、追踪真实流程，再选最简路径。
- 极简决策是快速反射，不是研究过程——多个层级都可行时，选最高（最懒）的层级，第一个有效懒方案就是对的。
- 两个 stdlib 方案代码量相同时，选边界情况正确的那个；懒意味着写更少代码，不是选更脆弱的算法。

**过度抽象的具体判定**（必须拒绝的形态）：

- 单实现的接口（仅为「未来扩展」定义的接口）
- 单产品的工厂（只有一个具体产品的工厂）
- 永不变化的配置（无运行时变更需求的可配置项）
- 单调用的层（仅被调用一次的抽象层）
- 单次使用的辅助函数独立模块（应内联或归并到调用方）

### 微创修改、编码交付与调试方法论

宪法 §1 只保留上述硬规则，以下为原 §1.4~§1.7 下沉的通用准则（AI 交付时按需遵循）：

**微创修改 (Surgical Changes)**：

- 仅修改必须触及的代码，只清理自己的逻辑，绝不随意改变周边代码。
- 禁止过度修饰/无益重构：不要顺手"优化"格式、命名、注释或无关逻辑，绝不重构没坏的代码。
- 删除优于添加（限本次变更触及的代码）；重构时先问"能否删除"，再问"如何修改"。但"不可简化"清单（输入校验、错误处理、安全、专项规范要求）不可因删除而省略。
- 严格融入现有风格（哪怕你认为不够优雅）；发现范围外的无关死代码只在回复中指出，绝不顺手删除。

**编码与交付**：

- 拒绝占位符：提供完整可运行代码，不用 `// ... 现有代码 ...` 或 `# TODO` 省略逻辑（除非明确要求）。
- 输出代码前自查是否违反 CLAUDE.md §3 红线；复用优先见 CLAUDE.md §3.2。

**调试与问题排查**：

- 修复前先收集日志、分析错误栈、找到根本原因；说明"为什么报错"和"为什么这样能修复"。
- 涉及异步/并发问题，必须考虑事件循环归属、线程归属、取消传播三个维度。
- 举一反三（Systematic Remediation）：根因是一种错误范式时，全局搜索排查同类隐患并列出排查清单；根因优先于症状（共享函数加 guard 优于各调用点各加）；同类隐患 ≤ 3 个文件且紧密相关可本次一并处理（须配套测试），> 3 个文件或跨多层须记录为独立任务延后。
- 详细修复执行协议见 docs/bug-fix/core-protocol.md。

### 目标驱动与测试驱动示例

宪法 §1.2 保留「非平凡逻辑必须验证」与「交付前按 §1.9 验证」，本节承接测试驱动思维示例与多步规划模板。

**测试驱动思维**：将每个开发任务转换为可验证的目标：

- "添加输入校验" → "编写针对无效输入的测试并使其通过"。
- "修复 Bug" → "先编写能稳定复现该 Bug 的测试，再修复代码使测试通过"。
- "重构逻辑" → "确保重构前后的测试均完全通过"。

**多步规划模板**：对于复杂或多步骤的任务，必须在动手前输出简要的步骤与验证清单：

```text
1. [步骤A] → 验证: [具体检查点/命令]
2. [步骤B] → 验证: [具体检查点/命令]
```

### 项目完整技术栈

**AStockScreener** 是一个本地化智能 A 股量化选股桌面应用，基于 Python 3.13+。以下为完整技术栈表（CLAUDE.md §2 仅保留一句话概述与高风险领域提示）：

| 维度 | 技术选型 |
|------|---------|
| **UI 框架** | Flet V1（版本见 [`pyproject.toml`](./pyproject.toml)，含 `flet` / `flet-desktop` / `flet-charts` / `flet-code-editor` / `flet-mcp` 五包；Flet V1 已稳定发布，Flutter 驱动桌面应用，dataclass 控件 + 单线程 async UI 模型） |
| **计算引擎** | Polars (策略层向量化) + Pandas (DAO 层 / 数据同步层) |
| **数据库** | PostgreSQL 16 + SQLAlchemy 2.0 (asyncpg) |
| **数据迁移** | Alembic (自动检测、幂等迁移、CI 强制验证 upgrade → check → downgrade → upgrade) |
| **AI 推理** | LiteLLM (多家云端供应商统一网关) / llama-cpp-python (本地 GGUF) |
| **数据源** | Tushare Pro (核心) + Akshare (补充) |
| **任务调度** | APScheduler + 自研 `TaskManager` (优先级、持久化、UI 通知) |
| **HTTP 客户端** | requests + httpx (异步) + urllib3 |
| **代码质量** | Ruff (Linter + Formatter) + Pyright (类型检查) |
| **配置验证** | Pydantic (AppConfig 模型验证 + 默认值管理) |
| **CI/CD** | GitHub Actions (Linux + Windows 双平台，含 Windows E2E、PyInstaller 打包、依赖同步 PR) |
| **依赖管理** | uv (`pyproject.toml` → `requirements*.txt`，`--universal` 跨平台锁定，pre-commit 自动同步) |

### 完整目录结构

CLAUDE.md §4.1 仅保留分层架构的依赖方向与禁止反向依赖规则，本节目录按该节层序（自外向内）排列（`utils/` 为横切关注点），给出完整目录树：

```text
app/              ← 引导层 (bootstrap: 启动初始化、服务编排，仅 main.py 调用)
ui/               ← 表现层 (MVVM: Views + ViewModels + Components + Theme + i18n 桥接)
strategies/       ← 策略层 (选股策略、AI 策略混入、Polars 向量化基类、Prompt 模板)
services/         ← 应用服务层 (AI 服务、任务管理器、本地模型管理、新闻订阅服务、回测服务、内置 PG 维护服务)
data/             ← 数据层 (DAO、同步策略、外部数据源、领域服务、缓存管理)
  ├── cache/             缓存管理器 (CacheManager 单例，DAO 统一入口、引擎管理)
  ├── persistence/       持久化 (DAOs、ORM 模型、数据库管理/迁移/配置、质量门控、配置/状态/元数据/复盘服务、内置 PostgreSQL 引擎 embedded_postgres/)
  ├── domain_services/   领域服务 (交易日历、市场数据、离线日历快照、交易成本)
  ├── external/          外部数据源 (Tushare 客户端、新闻抓取)
  ├── sync/              数据同步策略 (历史数据、财务数据、股东数据、宏观数据)
  ├── mixins/            数据层混入 (交易日历混入、健康检查混入)
  ├── data_processor.py  数据处理与日历服务 (DataProcessor 单例)
  ├── data_dictionary.py 数据字典 (表定义与元数据配置)
  └── constants.py       数据层常量定义
core/             ← 架构核心层 (基础类型、异常定义、i18n、Prompt 模板，不依赖任何其他层)
utils/            ← 工具层 (配置、安全、线程池、限流、日志、调度、代理、性能监控)
tests/            ← 测试目录 (unit/ 单元测试, integration/ 集成测试, e2e/ 端到端测试)
scripts/          ← 工具脚本 (覆盖率检查、安全审计、依赖同步等)
locales/          ← 国际化资源文件
man/              ← 架构专题文档 (数据库账号分离、表分区策略)
alembic/          ← 数据库迁移版本脚本与环境配置
docs/             ← 架构设计、ADR 决策、操作指南与治理文档
requirements/     ← 业务需求说明与规范
resources/        ← 应用静态资源与打包物料
sidecars/         ← 跨进程/跨语言独立辅助进程与服务
.github/          ← GitHub 平台配置（workflows/、issue/PR 模板、CODEOWNERS、dependabot.yml、renovate.json）
.security/        ← 供应链安全材料（audit-allowlist.yml 依赖审计白名单）
assets/           ← 顶层静态资产（模板/图标等非打包资源）
hooks/            ← 本地 Git/工具钩子脚本
```

**同层内文件合并原则**：在不违反分层架构的前提下，同一职责的多个小函数可合并到一个文件，不为单次使用的辅助函数创建独立模块。但跨层合并禁止（如 `data/` 与 `ui/` 不可合并）。

## 单例模式实现模板

> 本节已迁移到 [docs/architecture/singleton-lifecycle.md](./docs/architecture/singleton-lifecycle.md)。

## 策略模式实现模板

> 本节已迁移到 [docs/patterns/strategy-template.md](./docs/patterns/strategy-template.md)。

## Polars 向量化策略基类

> 本节已迁移到 [docs/patterns/polars-vectorized-strategy.md](./docs/patterns/polars-vectorized-strategy.md)。

## AI 策略混入

> 本节已迁移到 [docs/patterns/ai-strategy-mixin.md](./docs/patterns/ai-strategy-mixin.md)。

## DAO 模式

> 本节已迁移到 [docs/patterns/dao-pattern.md](./docs/patterns/dao-pattern.md)。

## 数据同步架构

> 本节已迁移到 [docs/patterns/data-sync.md](./docs/patterns/data-sync.md)。

## TaskManager 任务生命周期

> 本节已迁移到 [docs/patterns/task-manager.md](./docs/patterns/task-manager.md)。

## 配置管理、质量门控、性能监控

> 本节已迁移到 [docs/patterns/config-quality-perf.md](./docs/patterns/config-quality-perf.md)。

## MVVM 表现层

> 本节已迁移到 [docs/patterns/mvvm.md](./docs/patterns/mvvm.md)。

## Flet V1 API 关键约束

> Flet 页面设计、声明式 API、无障碍、项目差异、MCP 核验和升级流程统一从
> [docs/flet/README.md](./docs/flet/README.md) 进入。

> 相关：[CLAUDE.md §2](./CLAUDE.md#2-项目概览) 技术栈表、[CLAUDE.md §3.1 R16](./CLAUDE.md#31--绝对禁止)（V1 单线程 async 模型对 UI 阻塞更敏感）。Flet 锁定版本见 [`pyproject.toml`](./pyproject.toml)。

## 类型标注与 Pyright 规则

> 宪法依据：CLAUDE.md §3.1 R6（过时类型注解红线）、§1.10（反幻觉护栏）；实现细则以本节为准。

- **类型检查器**: Pyright (`basic` 模式，版本见 `.github/workflows/ci_cd.yml`；完整配置见 `pyrightconfig.json`，优先级高于 `pyproject.toml`)
- **关键 Pyright 规则**:

| 规则 | 级别 | 说明 |
|------|------|------|
| `reportCallIssue` | `error` | 函数调用类型不匹配必须修复 |
| `reportOptionalOperand` | `error` | Optional 值参与运算必须先判空 |
| `reportOptionalIterable` | `error` | Optional 值用于迭代必须先判空 |
| `reportGeneralTypeIssues` | `error` | 通用类型问题必须修复 |
| `reportMissingImports` | `error` | 缺失导入必须修复 |
| `reportOptionalMemberAccess` | `warning` | Optional 成员访问应判空 |
| `reportArgumentType` | `warning` | 参数类型不匹配应修复 |
| `reportAttributeAccessIssue` | `warning` | 属性访问问题应修复 |
| `reportOptionalSubscript` | `warning` | Optional 值下标访问应判空 |

- **`type: ignore` 必须带 `[error-code]`，人类理由写在方括号外**（对应 [CLAUDE.md R3](./CLAUDE.md#31--绝对禁止)；pre-commit `type-ignore-reason` hook 强制拦截）：

  ```python
  # ✅ 正确（error-code 必带；human reason 可选，写在方括号外）
  task._coroutine_gen = None  # type: ignore[assignment]
  task._coroutine_gen = None  # type: ignore[assignment]  # Flet 内部属性，运行时存在

  # ❌ 错误（裸 ignore，无 error-code，即使带理由；pre-commit 会拒绝）
  task._coroutine_gen = None  # type: ignore
  ```

  判据明细（`scripts/check_type_ignore_reason.py` 实际行为，生产代码与 `tests/` 边界不同）：

  | 场景 | 判据 |
  |------|------|
  | 生产代码（core/data/services/strategies/utils/ui/app）裸 `# type: ignore`（含裸 ignore 加理由） | ERROR，阻断（exit 1） |
  | 生产代码带 `[error-code]`（human reason 可选） | 通过 |
  | `tests/` 裸 `# type: ignore`（含裸 ignore 加理由） | ERROR，阻断（R3 为 INVARIANT，与生产同判；G5 豁免仅限带码 `attr-defined` 的理由要求，不豁免裸 ignore） |
  | `tests/` `# type: ignore[attr-defined]`（mock 替身场景） | 通过，豁免 human reason |
  | `tests/` 其他 `[error-code]` 无 human reason | WARNING，不阻断（建议 `# type: ignore[code]  # <原因>`；存量 ≤5 处或 2026-11-30 前转 ERROR，存量策略见 `scripts/check_type_ignore_reason.py` 文件头） |
  | `tests/` 其他 `[error-code]` 带 human reason | 通过 |

  覆盖边界：触发面为 pre-commit `type-ignore-reason` hook（本地 staged 文件；CI 经 `pre-commit run --all-files` 全量触发，hook 清单见 [ci-cd.md「Pre-commit Hooks」](./docs/guides/ci-cd.md#pre-commit-hooks)）；脚本仅检查 tokenize 产出的 COMMENT token（字符串/文档字符串中的示例文本不计入），按 `# type: ignore` 规范形态匹配（`type:` 与 `ignore` 间至多一个空白，不覆盖多空白变体）；入口处理 `.py` 与 `.pyi`（stub 同受 R3 约束，不可在入口过滤掉；hook `types_or` 声明含 python/pyi）。

## 日志规范

> 宪法依据：CLAUDE.md §3.1 R9（敏感信息泄露红线）；实现细则以本节为准。

- 使用 `logging.getLogger(__name__)` 获取模块级 logger。
- 日志前缀格式: `[ClassName]` 或 `[ModuleName]`，便于过滤。
- **日志级别选择**:
  - `DEBUG` — 性能采样、细粒度执行轨迹 (生产默认不输出)
  - `INFO` — 关键状态变迁 (服务启动、连接建立、任务完成)
  - `WARNING` — 慢查询、慢写入、降级路径、关机期间的连接错误、可恢复异常
  - `ERROR` — 操作失败但不影响进程
  - `CRITICAL` — 系统级失败 (`MemoryError`、磁盘满)、数据完整性问题
- **关机期间** 的连接错误 (`no active connection` / `database is closed` / `ConnectionDoesNotExistError`) 必须降级为 `warning`，避免污染日志。
- **UI 交互埋点** 使用专用 `UILogger.log_action()` 类方法或 `@log_ui_action` 装饰器，自动写入 `ui.action` logger 通道。
- **敏感参数** 必须经 `DataSanitizer.sanitize_args()` 或 `DataSanitizer.sanitize_error()` 脱敏后再记录。
- **Correlation ID** 涉及跨模块的请求链路追踪，使用 `utils/correlation.py` 提供的工具串联日志。

## 异步编程规范

> 宪法依据：CLAUDE.md §3.1 R2/R11/R16（取消传播、loop-local、UI 阻塞红线）与 §3.2（ThreadPoolManager 强制）；实现细则以本节为准。

- **asyncio 模式**: 全项目使用 `asyncio` 驱动异步。
- **线程安全**: UI 回调可能来自线程池，使用 `loop.call_soon_threadsafe()` 转移到事件循环。
- **线程池分离**: IO 密集型使用 `TaskType.IO`，CPU 密集型 (NumPy/Pandas 等 GIL 释放型) 使用 `TaskType.CPU`；纯 Python CPU 密集任务应使用 `ProcessPoolExecutor` (项目暂无)。
- **`run_async` 取消语义**: 取消 `run_async` 的 await 只取消等待（`run_in_executor` 的 Future 被取消），**不会终止 worker 线程中正在执行的同步函数**（concurrent.futures 固有语义，线程无法被外部中断）。需要真正可中断的长任务，必须自行接受 `threading.Event` 并在函数体内周期性检查。关机路径（如 shutdown Step 5/6/8）使用 `asyncio.to_thread` 而非线程池，避免关机时依赖正在被关闭的池。
- **CancelledError 必须传播**: 永远 `raise` 不吞没，否则破坏优雅停机 (对应 [CLAUDE.md R2](./CLAUDE.md#31--绝对禁止))。
- **事件循环绑定对象**: 使用 `utils.loop_local` 的 `get_loop_local()` / `del_loop_local()` / `clear_all_loop_locals()` 管理 `asyncio.Event`、`asyncio.Lock` 等绑定到特定事件循环的对象，避免跨循环死锁 (对应 [CLAUDE.md R11](./CLAUDE.md#31--绝对禁止))。
- **`asyncio.gather`** 涉及失败可恢复场景使用 `return_exceptions=True`，并在调用方逐个分类异常。
- **不要在 `__init__`** 中调用 `asyncio.create_task()`，会绑定到错误的事件循环；改为提供 `async def initialize()` 方法。

## 数据库操作规范

> 宪法依据：CLAUDE.md §3.1 R4/R5/R8/R17（SQL 注入、僵尸引擎、废弃 API、保留字红线）与 §3.2（`_save_upsert` 强制）；实现细则以本节为准。

- **异步引擎**: 使用 `asyncpg` 驱动 (通过 SQLAlchemy asyncio)。
- **参数占位符**: 使用 `$1, $2, ...` (asyncpg 原生占位符，非 `%s`) (对应 [CLAUDE.md R4](./CLAUDE.md#31--绝对禁止))。
- **批量写入**: 使用 `_save_upsert()` (基于 `ON CONFLICT DO UPDATE`，内置分块，大小见 `base_dao.py`) (对应 [CLAUDE.md R8](./CLAUDE.md#31--绝对禁止))。
- **分块 IN 查询**: 使用 `chunked_in_query()` 避免 PostgreSQL 参数上限 (分块大小见 `base_dao.py`)。
- **引擎状态检查**: DAO 操作前必须确认引擎仍可用；关机/释放后继续访问时应抛出或传播 `EngineDisposedError`，调用方按关机降级处理。
- **维护锁**: DAO 操作前 `await self._get_maintenance_event().wait()` 等待维护完成 (基类已自动处理)。
- **慢查询阈值**: 见 `base_dao.py` 配置 (基类自动告警，无需手动埋点)。
- **DB 异常应在 DAO 层处理**: 业务层只接收 `EngineDisposedError` 和业务异常，不应直接捕获 `asyncpg.*Error`。

## 错误处理标准模式

> 宪法依据：CLAUDE.md §3.1 R2（异常吞没红线）与 §3.2（`classify_error` 强制）；实现细则以本节为准。

```python
# ✅ 标准异常处理模式
# 模块顶部: from utils.sanitizers import DataSanitizer
try:
    result = await some_operation()
except asyncio.CancelledError:
    logger.warning("[Module] Cancelled during shutdown.")
    raise  # R2: 必须传播
except EngineDisposedError:
    logger.warning("[Module] Engine disposed, skipping operation.")
    return  # 优雅降级
except Exception as e:
    error_info = classify_error(e, context="general")  # 返回 dict: code / message_key [/ format_args / should_retry]
    severity = classify_severity(e, context="general")  # 返回: system / recoverable / operational
    safe_msg = DataSanitizer.sanitize_error(e)  # R9: 异常消息先脱敏再入日志
    if severity == "system":
        logger.critical("[Module] SYSTEM-LEVEL failure: %s", safe_msg, exc_info=True)
        raise  # 系统级错误必须上抛
    elif severity == "recoverable":
        logger.warning("[Module] Recoverable error (%s): %s", error_info["code"], safe_msg)
    else:
        logger.error("[Module] Operational error: %s", safe_msg, exc_info=True)
```

**脱敏边界（R9）**：

- 异常消息 `{e}` 可能携带 Token / 连接串 / PII，**禁止直接拼入日志**，必须先经 `DataSanitizer.sanitize_error(e)` 脱敏（上例 `safe_msg`，惰性 `%s` 传参）。项目已有等价封装 [app/error_logging.py](./app/error_logging.py) 的 `log_exception_with_severity()`，同等场景优先复用。
- `exc_info=True` 的堆栈由 `utils/logger.py` 的 `_SanitizingFormatter.formatException` 统一做**路径**脱敏（`DataSanitizer.sanitize_paths`，路径 → `<PATH>`），但**不覆盖凭证 / PII / 裸 token**——因此不能依赖 `exc_info` 兜底敏感消息，消息本身仍须先经 `sanitize_error`。
- 需要自行输出堆栈文本时（如写入错误详情），使用 `DataSanitizer.sanitize_error(e, show_traceback=True)` 获取已脱敏的完整堆栈。

**错误分类上下文** (`classify_error` 的 `context` 参数):

- `"token"` — Tushare Token 验证错误
- `"llm"` — LLM API 调用错误 (区分永久错误 / 瞬态可重试错误，返回 `should_retry` 字段)
- `"db"` — 数据库连接 / 认证错误
- `"chart"` — 图表渲染错误
- `"general"` — 通用错误 (默认)

**UI 层错误展示** 使用 `get_error_message(error_info)` 把 `message_key` 翻译为本地化文案。

**优雅降级例外**：当 `severity == "system"` 但当前处于关闭流程、降级路径或基础设施兜底场景时（如窗口 destroy 失败、keyring fallback、日志系统初始化失败），可不 `raise`，但须满足以下条件之一：① 场景明确无法重试或 raise 无意义（如已处于 shutdown 流程）；② 降级路径已提供合理兜底返回值（如策略空结果、AI 计算降级文案）；③ 基础设施层兜底（如 exception_hooks/logger 不适合走 classify）。此类场景应添加注释说明不 raise 的理由。

### 业务语义字段的缺失表示

业务语义字段（如 `score` / `ai_score` / `confidence`）缺失时**必须用 `None`/哨兵表示**，禁止用业务上合法的具体值填充（如 `0` 分、`50%` 置信度、空表视为「无限制」）。缺失被填充成合法值，会把「数据缺失」伪装成「有确定结论」，扭曲下游展示与统计（检视报告 04 AI-02，缺陷根因见 R21）。同类「缺失填默认数字」模式均应先判断填充值是否具有误导性语义，误导则改为 `None`。

## 测试规范

> 本节已迁移到 [docs/guides/testing.md](./docs/guides/testing.md)。
>
> 覆盖率源（事实源 [`pyproject.toml`](./pyproject.toml) `[tool.coverage.run] source`）：`core`, `data`, `services`, `strategies`, `utils`, `ui`, `app`, `config`, `main`（omit `tests/`, `scripts/`, `data/tiktoken_cache/`、`main.py`）。整体覆盖率 ≥ 85% 由 `[tool.coverage.report]` 的 `fail_under` 强制，本地与 CI 均生效（CI 未显式传 `--cov-fail-under`，pytest-cov 自动继承该配置）；单文件 ≥ 80% 由 `scripts/check_per_file_coverage.py` 强制检查；diff coverage ≥80% 由 CI `scripts/check_diff_coverage.py` 强制。

## CI/CD 流水线与门禁

> 本节已迁移到 [docs/guides/ci-cd.md](./docs/guides/ci-cd.md)。

## 标准开发工作流 (How-To)

> 本节已迁移到 [docs/guides/how-to.md](./docs/guides/how-to.md)。

## 排查典型问题

| 现象 | 可能原因 | 排查点 |
|------|---------|--------|
| 测试间状态污染 | 单例未注册到 `singleton_registry` | 检查 `@register_singleton`；需精细控制时用 `singleton_state` 包裹并检查 `extra_attrs` |
| `RuntimeError: no running event loop` | 跨循环使用同步原语 | 改用 `get_loop_local` (对应 [CLAUDE.md R11](./CLAUDE.md#31--绝对禁止)) |
| `EngineDisposedError` | 关机期间继续访问 DB | 在调用方捕获并降级，或检查 `_disposed` 早退 |
| 慢查询告警 | SQL 缺索引 / 数据量过大 / N+1 | 看 `[ClassName] Slow Read/Write` 日志，结合 `EXPLAIN` |
| Pyright 报错但运行时正常 | Optional 未判空 / 泛型推断失败 | 用 `assert x is not None` 收窄类型，或显式标注 |
| Ruff `UP*` 报错 | 使用了过时语法 | 跑 `ruff check . --fix` 自动升级 |
| Tushare 限流 | 短时调用过多 | 看 `utils/rate_limiter.py` 配置；考虑加缓存 |
| 优雅停机卡住/超时 | `CancelledError` 被吞没 | 搜索 `except asyncio.CancelledError` 后无 `raise`；参见 [CLAUDE.md R2](./CLAUDE.md#31--绝对禁止) |

## 已知架构技术债 (Known Technical Debt)

> 本节已迁移到 [docs/debt/known-technical-debt.md](./docs/debt/known-technical-debt.md)。本节作为 CONTRIBUTING.md 入口索引保留，不再维护技术债表格内容；新增条目请直接编辑 docs/debt/known-technical-debt.md。

技术债清单（含级别、产生背景、期望解法、upgrade 触发条件）见 [docs/debt/known-technical-debt.md](./docs/debt/known-technical-debt.md)。CLAUDE.md §3.3 亦指向该位置。

## 文档索引

> 本节列出 docs/ 下全部子文档及需求正本，作为 CONTRIBUTING.md 入口索引的补充。完整目录结构见 [docs/README.md](./docs/README.md)。

### 根目录 — AI 工具运行时配置

- [harness.toml](./harness.toml) — AI 工具（Harness）运行时权限与沙箱配置（命令白名单 / deniedDomains / TDD 强制开关）；规则权威按主题正本（CLAUDE.md §1 主题权威表），本文件不承载规则语义。伴生 `hooks/hooks.json` 为 hook 覆盖占位，当前为空（覆盖默认行为时填入）。

### requirements/ — 用户需求

- [USER_REQUIREMENTS.md](./requirements/USER_REQUIREMENTS.md) — 个人投资者量化选股需求正本与问题定义

### docs/guides/ — 流程类指南

- [git-workflow.md](./docs/guides/git-workflow.md) — Git 工作流与分支策略（GitHub Flow + worktree 隔离）
- [testing.md](./docs/guides/testing.md) — 测试规范（单元 / 集成 / E2E）
- [ci-cd.md](./docs/guides/ci-cd.md) — CI/CD 流水线与门禁
- [dependency-management.md](./docs/guides/dependency-management.md) — 依赖管理 + PyInstaller 打包
- [finbert-pipeline.md](./docs/guides/finbert-pipeline.md) — FinBERT 模型产线流水线机制（指纹路由 / 双 Gate / 发布闭环）
- [how-to.md](./docs/guides/how-to.md) — 标准开发工作流 (How-To)
- [documentation-maintenance.md](./docs/guides/documentation-maintenance.md) — 文档长期编写、变更与维护流程唯一正本（ADR-0018；L01—L12 控制合同 / 六类变更协议 / E01—E12 演习合同）

### docs/architecture/ — 架构类深入

- [singleton-lifecycle.md](./docs/architecture/singleton-lifecycle.md) — 单例模式实现模板
- [agent-contract.md](./docs/architecture/agent-contract.md) — 智能体权限例外与允许操作矩阵（ADR-0016 已批准；运行期工具仍关闭）
- [agent-scenario-ownership.md](./docs/architecture/agent-scenario-ownership.md) — 智能体场景归属与调用方契约（W01-B 已批准；不改变当前运行路径）

### docs/patterns/ — 模式类深入

- [strategy-template.md](./docs/patterns/strategy-template.md) — 策略模式实现模板
- [polars-vectorized-strategy.md](./docs/patterns/polars-vectorized-strategy.md) — Polars 向量化策略基类
- [ai-strategy-mixin.md](./docs/patterns/ai-strategy-mixin.md) — AI 策略混入
- [dao-pattern.md](./docs/patterns/dao-pattern.md) — DAO 模式
- [data-sync.md](./docs/patterns/data-sync.md) — 数据同步架构
- [task-manager.md](./docs/patterns/task-manager.md) — TaskManager 任务生命周期
- [config-quality-perf.md](./docs/patterns/config-quality-perf.md) — 配置管理、质量门控、性能监控
- [mvvm.md](./docs/patterns/mvvm.md) — MVVM 表现层
- [backtest-correctness.md](./docs/patterns/backtest-correctness.md) — 回测/选股正确性正本（时点正确性 / 幸存者偏差 / 复权口径 / 财报修订 / 结论可信度边界）

### docs/flet/ — Flet 开发专项

- [README.md](./docs/flet/README.md) — Flet 开发文档总入口与任务路由（UI/UX 设计 / V1 API / 无障碍 / 项目差异 / MCP 核验 / 升级 / CanvasKit E2E 避坑）

### docs/debt/ — 已知架构技术债

- [known-technical-debt.md](./docs/debt/known-technical-debt.md) — 技术债清单（含 upgrade 触发条件）

### docs/adr/ — 架构决策记录

- [0001-record-architecture-decisions.md](./docs/adr/0001-record-architecture-decisions.md) — ADR 模板与生命周期
- [0002-document-layering.md](./docs/adr/0002-document-layering.md) — 文档分层决策
- [0003-overturn-3b-3c-deferral.md](./docs/adr/0003-overturn-3b-3c-deferral.md) — 推翻「3b/3c 过度工程不做」决策
- [0004-redlines-yaml-format.md](./docs/adr/0004-redlines-yaml-format.md) — redlines.yml 格式决策
- [0005-enforcement-mapping-check.md](./docs/adr/0005-enforcement-mapping-check.md) — enforcement 字段映射不变量
- [0006-override-agents-pure-pointer.md](./docs/adr/0006-override-agents-pure-pointer.md) — AGENTS.md 从纯指针改为最小安全集 + 指针
- [0007-screening-history-override-pk.md](./docs/adr/0007-screening-history-override-pk.md) — screening_history 唯一键改覆盖语义（已被 ADR-0010 反转）
- [0008-no-ai-execution.md](./docs/adr/0008-no-ai-execution.md) — 不给 AI 执行权，仅输出评分和文本
- [0009-ai-snapshot-replay.md](./docs/adr/0009-ai-snapshot-replay.md) — AI 结论快照回放（统计归因视图落地，回测快照信号源为后续增强）
- [0010-screening-history-append-only.md](./docs/adr/0010-screening-history-append-only.md) — screening_history 唯一键改回 append-only（含 run_id，反转 ADR-0007）
- [0011-litellm-router-failover.md](./docs/adr/0011-litellm-router-failover.md) — 手写 failover 循环迁移至 litellm.Router（L4，含双层审计与错误收敛语义）
- [0012-news-sentiment-inference-paradigm.md](./docs/adr/0012-news-sentiment-inference-paradigm.md) — 新闻情绪打分的本地推理范式（CLS embedding + numpy 分类头，不用 RANK 模式；独立常驻子进程；仅展示边界）
- [0013-runtime-selection-final-gguf.md](./docs/adr/0013-runtime-selection-final-gguf.md) — 新闻情绪打分推理运行时选型终局（ORT / OpenVINO 双 PoC FAIL，保持 GGUF；修订 ADR-0012 训练依赖条款为仅限 finbert-train.yml job 内安装）
- [0014-unified-model-scheduling.md](./docs/adr/0014-unified-model-scheduling.md) — 统一模型管理的场景调度契约（ScenarioExecutor 独占候选调度；部分替代 ADR-0011 Router 职责，已经用户批准，Status 为 Accepted）
- [0015-fingerprint-driven-release.md](./docs/adr/0015-fingerprint-driven-release.md) — FinBERT 产线指纹驱动发布（内容寻址去重：装依赖前对训练输入算指纹与最新 Release 对比，输入无变化即拒绝重训）
- [0016-agent-permission-exception.md](./docs/adr/0016-agent-permission-exception.md) — 智能体有限权限例外与允许操作矩阵（部分替代 ADR-0008 的 E1—E5 范围，原禁止项继续有效）
- [0017-version-ssot.md](./docs/adr/0017-version-ssot.md) — 版本号单一正本收敛（产品版本唯一正本为 pyproject.toml；文档/工具配置版本字面量与对应门禁全部移除）
- [0018-documentation-single-source.md](./docs/adr/0018-documentation-single-source.md) — 文档体系单写入源与长期治理（承接检视 C01—C15 裁定；作者源表为 T6 切换目标，切换前现行 CLAUDE/AGENTS 权威声明与守卫保留）
- [0019-main-turn-work-log-reset-compaction.md](./docs/adr/0019-main-turn-work-log-reset-compaction.md) — 主回合工作日志与重置压缩（窗口已知时 WorkLog + ResetCompaction 作为 TieredCompaction 最后一级；单回合内存日志，不跨回合）
- [0020-main-turn-postgres-conversation-store.md](./docs/adr/0020-main-turn-postgres-conversation-store.md) — 主回合会话历史底座（PostgresConversationStore + fork 与 AgentDao 同事务；旧会话一次性种子、公开历史表不迁移）
- [0021-dynamic-table-ast-compile.md](./docs/adr/0021-dynamic-table-ast-compile.md) — 动态列横评表的 AST 校验编译与 Excel 直出（不用官方 DynamicOutput；列契约→确定性源码→AST 白名单→exec→openpyxl）
- [0022-leaf-agent-dbos-durability.md](./docs/adr/0022-leaf-agent-dbos-durability.md) — 叶 Agent 接入 DBOSDurability 与跨重启持久外部事件等待（工作流代码运行 + step 化确定性拆分 + 三处等待统一持久化；分阶段实施）
- [0023-per-file-quality-ratchet.md](./docs/adr/0023-per-file-quality-ratchet.md) — 全项目整体 + 逐文件单向质量棘轮（双段水位 floors/watermarks、50bp 分档与目录封顶、源码树指纹防陈旧写回、常驻 guard 与自动写回）

### docs/governance/ — 治理类机器可读文件

- [redlines.yml](./docs/governance/redlines.yml) — CLAUDE.md §3.1 红线表的机器可读镜像（R1~R24 编号/标题/说明/enforcement/human_review_required）
- [exceptions.yml](./docs/governance/exceptions.yml) — 架构边界例外注册表（rule_id 维度，协议级例外的唯一登记入口）
- [canonical-topics.yml](./docs/governance/canonical-topics.yml) — 主题→canonical 正本映射（决策树机器可读镜像）
- [governance-ids.md](./docs/governance/governance-ids.md) — 治理 ID 对照表（ID → 一句话含义；溯源对照）
- [ruleset-changelog.md](./docs/governance/ruleset-changelog.md) — 规则集版本变更日志（ruleset_version 递增还原）

### docs/reviews/ — AI 代码检视指南

- [ai-review.md](./docs/reviews/ai-review.md) — 核心协议（52 条稳定规则 ID：SAFE/INPUT/MODE/ROUND1-3/STOP/FIND/EVID/SEV/OUT/CHECK）
- [review-profiles/](./docs/reviews/review-profiles/) — 9 个专项 Profile（Web/API、前端/移动、消息/管道、数据库/迁移、CLI/IaC、库/SDK、第三方/RPA、AI/ML/LLM、项目 Profile）
- [quality-dimensions.md](./docs/reviews/quality-dimensions.md) — 11 个通用质量维度详细要点
- [scenario-completeness.md](./docs/reviews/scenario-completeness.md) — 场景完整性与遗漏方法
- [review-result.schema.json](./docs/reviews/review-result.schema.json) — 机器可读输出 Schema（JSON Schema Draft 2020-12，供人工/后续自动校验）
- [review-policy.yaml](./docs/reviews/review-policy.yaml) — 门禁策略（P0-P3 / 阻断规则 / 豁免 / CI 退出码，模型不决定最终门禁）
- [appendix.md](./docs/reviews/appendix.md) — 附录（执行提示词 + 参考实践）
- [evals/](./docs/reviews/evals/) — 评测集（已知缺陷 / 场景遗漏 / 提示注入 / 误报 / 信息不足样例）

### docs/bug-fix/ — AI 问题修复指南

- [core-protocol.md](./docs/bug-fix/core-protocol.md) — 核心执行协议（六状态门 + 风险信号触发 + 状态门判定 + 反模式自查）
- [profiles.md](./docs/bug-fix/profiles.md) — 专项 Profile（测试失败 / 构建依赖 / 性能 / 并发 / 数据迁移 / 安全 / 外部不可用 / 生产事故）
- [appendix.md](./docs/bug-fix/appendix.md) — 附录（详细方法 / 输入输出模板 / 提示词 / 参考实践）

### resources/maintenance/ — 数据库离线维护手册

- [README-maintenance.md](./resources/maintenance/README-maintenance.md) — 主程序无法启动时的离线诊断 / 备份 / 恢复脚本手册（`status` / `doctor` / `dump` / `restore` / `stop` / `maintenance-shell`）

---

## 获取帮助

- **GitHub Issues**: 提问或报告问题
- **Email**: louis2sin@gmail.com

---

再次感谢你的贡献！

---

## 完成判定（canonical 入口）

- 异常已按「错误处理标准模式」分类处理，未在边界吞掉关键失败信息
- 涉及异常治理文档/例外注册表改动已同步 redlines.yml / exceptions.yml（见三处同步门禁）

_最小验证命令：_ 仅文档/异常治理改动 → `python scripts/check_docs_consistency.py` + 对应治理契约测试（`tests/unit/test_docs_consistency.py`）。
