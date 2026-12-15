# ADR-0023: 全项目整体 + 逐文件单向质量棘轮

- 状态：已接受（Accepted）
- 日期：2026-12-15
- 决策人：架构维护者
- 关联：`scripts/ratchet_common.py`、`scripts/check_coverage_ratchet.py`、`scripts/check_per_file_coverage.py`、`coverage-baseline.json`、`coverage-file-floors.json`、`rust-coverage-baseline.json`、`redlines-baseline.json`、`.github/workflows/ci_cd.yml`（`ci-coverage` / `coverage-ratchet-guard` / `coverage-ratchet-update`）、ADR-0017（版本单一来源）

## 背景与问题（Context）

项目已有六套质量基线与门禁：整体 Python 覆盖率（`coverage-baseline.json` + `check_coverage_ratchet.py`）、分层逐文件阈值与存量过渡清单（`coverage-file-floors.json` + `check_per_file_coverage.py`）、Rust sidecar 整体行覆盖率、业务红线指纹基线（R20/R21/R24）、弱断言 Counter 配额、i18n 死键基线。已落地部分解决「整体不倒退」，但仍有系统性缺口：

1. **逐文件单向棘轮缺位**：分层阈值只保证「不低于 80/85/90」，`core/` 从 98% 掉到 80.5%、`strategies/` 从 96% 掉到 90.1% 不会被拦截；37 条存量过渡清单只覆盖未达标文件，其余已达标文件无高水位。
2. **文件增删改名感知缺位**：重命名会把存量弱断言误报为全部新增；高水位若不随 `git mv` 迁移，改名即等于清空棘轮。
3. **常驻守卫与自动写回缺位**：只改基线文件的非代码 PR 会跳过 `ci-checks-static` / `ci-coverage`；逐文件水位的写回仍靠人工调用 `--write-floors`。
4. **Merge Queue 陈旧工件风险**：批处理中前序 PR 已改变源码树，后序自动写回 PR 携带的旧实测会被直接合入，把水位钉在过期数据上。

## 决策（Decision）

**在完全复用既有架构（不改 job 名、不搬迁基线、不新增 workflow）的前提下，把「整体 + 逐文件」质量水位统一为单向棘轮：所有抬升由 CI 实测自动写回，所有下调只能经人工审批条目，且写回工件必须携带可核验的源码树指纹。**

### D1. 基线布局与口径

- 基线路径不变：`coverage-baseline.json`、`coverage-file-floors.json`、`rust-coverage-baseline.json`、`redlines-baseline.json` 留根目录；`tests/weak_assertion_baseline.json`、`tests/i18n_dead_keys_baseline.json` 留 `tests/`。
- `coverage-file-floors.json` 原地 `v1 → v2`：保留 `floors`（未达分层线的存量过渡下限，`_bp_of(percent_covered)` 口径），新增稀疏 `watermarks`（已达分层线文件的高水位，整数语句+分支口径：`denominator = num_statements + num_branches`，`missing = missing_lines + missing_branches`，`measured_bp = covered * 10000 // denominator`）。高水位判定为 OR 容忍（实测覆盖率不低于水位，或缺失数不多于水位），按 50bp 整档抬升、20bp 余量，封顶由 `[tool.custom_coverage] per_file_cap` / `per_file_cap_by_path` 按目录分层（core/strategies 95、data/services/utils 90、ui/app 与默认 85），**有效封顶 = `max(封顶, 硬底线)`**，已达标文件（封顶等于硬底线）不写占位条目。
- v1 基线保持可读：`--guard` 对 v1 基准按空集比对，`--check` 不因缺 `watermarks` 变更判定。

### D2. 只升不降的三重保障

- **数据层**：`--guard` 静态校验水位相对 `--base`（默认 `origin/main`）不得下降，`floors` 不得新增（新增只能由 `--write-floors` 产生），下调必须携带新增 `kind=lower` 审批条目（`reason` / `approved_by` 必填）；重命名 `git mv` 后旧路径条目必须同 PR 原子删除。
- **写回层**：`--write-floors` 写前对齐 `origin/main` 的现有水位，`candidate = max(现有, 实测 - 余量)`；`baseline_commit` 仅在 `floors` / `watermarks` 实质变化时推进，并作为后续 `RATCHET_GIT_BASE` 可信重命名基准（不信任工作区可被 PR 修改的值）。
- **判定层**：`--check` 优先级固定为「放宽例外（带复核期）> `floors` 过渡清单 > 分层阈值 + `watermarks`」，同一文件不得同时登记 `floors` 与 `watermarks`（exit 2）。

### D3. 陈腐工件防护（Merge Queue 安全）

- `ci-coverage` 产出 `coverage-snapshot-meta.json`：`source_sha`、`source_tree_sha`（Python 域源码树指纹，排除 `*.md` 与 `tests/docs/`，纯文档 PR 不改变指纹）、`pyproject_sha256`。
- `--write*` 必须提供 `--coverage-meta` 并核验指纹与目标源码树（`--expected-tree-sha`，缺省按 `origin/main` 现算）一致，失配时 `::warning::` 安全跳过（exit 0），绝不写入陈旧水位；写盘同时把 `source_tree_sha` 记入基线。
- `--guard` 在 `--main-tip` 下对「相对 base 抬升」无条件要求 `head.source_tree_sha == compute_source_tree_sha("HEAD")`，缺失或失配即 exit 1。

### D4. 常驻与自动化

- `coverage-ratchet-guard` 常驻（不受 `Changes` 分类影响），负责整体覆盖率与逐文件双段水位的跨版本守卫。
- `coverage-ratchet-update`（`needs: [ci-coverage]`，main-only）同时写回两份覆盖率基线，`add-paths` 限定为这两份文件。
- 本地开发提供 `check_per_file_coverage.py --files <p...>` 快检（跳过全仓漏采与未选中文件的僵尸条目，但被选文件必须真实采集到）；`RATCHET_GIT_BASE` 提供可信重命名继承。

### D5. Rust sidecar 逐 `.rs` 文件水位

- `rust-coverage-baseline.json` 原地 `v1 → v2`：保留整体字段，新增稀疏 `files`（相对 `sidecars/qtrading-pg-sidecar/` 的 `src/**/*.rs` 键）、`file_step_bp`（50）、`file_cap_bp`（9000，整体不封顶）、`new_file_min_bp`（8000）、`baseline_commit`、`source_tree_sha`。
- `SF:` 路径跨平台归一化为同一键（绝对路径 / 含仓库根前缀 / 已相对），含 `..` 或归一化后重复即 exit 2；Cargo registry / stdlib 路径被跳过，`src/` 下非空 `.rs` 漏采由 `--check-source-completeness` 阻断。
- 整体与逐文件写回解耦：整体未抬升而逐文件有实质变化时保持整体水位不变，只追加 `history[].kind=files_update`（含抬升 / 新增 / 回收 / 改名统计），`--guard` 对该形态放行；`git mv` 经 `RATCHET_GIT_BASE` 的 `-M50%` 映射继承，判定、守卫与写回共用同一映射。
- `sidecar.yml` 同传 `rust-snapshot-meta.json`，写回前强校验 `source_tree_sha == compute_source_tree_sha("origin/main", "rust")`；`update-rust-coverage-ratchet` 支持 `push` 与 `workflow_dispatch`（手动兜底）。`ci_cd.yml` 常驻 `coverage-ratchet-guard` 同步执行 Rust 逐文件 `--guard`（只改基线的 PR 不触发 sidecar.yml）。

## 后果（Consequences）

- 正面：所有已达标文件的覆盖率成为单向棘轮，重构/改名/删文件不再能静默降低逐文件水位；陈旧自动 PR 无法在 Merge Queue 中合入；写回链路可审计（`history` + 指纹 + 运行链接）。
- 代价：每次 `--write*` 依赖 CI 工件；高水位条目随达标文件数增长（稀疏存储 + 50bp 分档已控制规模）；`source_tree_sha` 使「基线单独回滚」在抬升场景下被守卫拦截，回滚须走 `lower` 审批。
- 兼容：v1 基线与既有 CLI（`--check` / `--report` / `--guard --base`）语义不变；`M5-4` 元契约中的命令与 job 图未变，仅新增 `--main-tip`、逐文件参数与写回参数。

## 后续（Follow-ups）

- 红线 `R4`（SQL f-string / 拼接）纳入 `redlines-baseline.json` 指纹冻结；`check_redlines.py --guard` 常驻。
- 弱断言与 i18n 死键的常驻守卫、自动收缩写回与重命名继承。
- 高危压制（`type: ignore` / `per-file-ignores`）与圈复杂度（Ruff `C901`）逐文件棘轮，先 advisory 后 enforce。
