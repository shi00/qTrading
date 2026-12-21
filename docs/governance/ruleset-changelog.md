# 规则集版本变更日志 (Ruleset Changelog)

> **目的**：`CLAUDE.md` / `AGENTS.md` / `CONTRIBUTING.md` 元数据块中 `ruleset_version` 与产品版本分离（P2-07 统一格式），但此版本号无配套变更记录，导致「版本号退化为一个数字」、无处可查每次递增改了什么（AI文档检视 P3-04）。本文件提供 ruleset_version 递增的最小还原日志。
>
> **记录规则**：`ruleset_version` 在治理正本（仓库根 [CLAUDE.md](../../CLAUDE.md) / [AGENTS.md](../../AGENTS.md) / [CONTRIBUTING.md](../../CONTRIBUTING.md) 的元数据块，以及 `docs/governance/` 下相关治理文档）中每次递增时，在本文件变更记录表**顶部追加一行**，列格式为 `ruleset_version | 变更日期 | 变更摘要 | 受影响对象`。**顶行是 `ruleset_version` 的唯一作者**：三份入口文档的 `ruleset_version` 均为其派生视图，必须等于顶行版本（由 `check_ruleset_changelog_version()` 守护，禁止以宪法版本反向认证日志）。**受影响对象**以 `、` 分隔列出本轮确需重新审核的入口文档（仅可为 `CLAUDE.md` / `CONTRIBUTING.md` / `AGENTS.md`，本轮不影响任何入口文档时填 `—`）：仅这些文档的 `last_reviewed` 受「不早于顶行变更日期」复核门约束，未列出的文档保留真实复核日期，不因日志递增被迫同步更新（由 `check_ruleset_metadata_consistency()` 守护）。仅登记版本递增，不登记产品版本、不复制红线表全文。
>
> **维护约束**：顶行版本号由 `scripts/check_docs_consistency.py::check_ruleset_changelog_version()` 自动守护——顶行是版本作者，`CLAUDE.md` / `AGENTS.md` / `CONTRIBUTING.md` 的 `ruleset_version` 必须与其一致（不一致时 docs 一致性门禁 FAIL）；顶行「受影响对象」的 `last_reviewed` 复核门由 `check_ruleset_metadata_consistency()` 守护。涉及红线变更的递增必须同时在 [redlines.yml](./redlines.yml) 与 [exceptions.yml](./exceptions.yml) 留痕。

## 变更记录

| ruleset_version | 变更日期 | 变更摘要 | 受影响对象 |
|-----------------|----------|---------|-----------|
| 1.12.0 | 2026-12-15 | 全项目整体 + 逐文件单向质量棘轮（ADR-0023）：`coverage-file-floors.json` 升 v2（`floors` 过渡清单 + `watermarks` 逐文件高水位，整数语句+分支口径、50bp 分档、20bp 余量、目录封顶 `max(cap, floor)`）；`coverage-baseline.json` 增加可选 `source_tree_sha` 新鲜度字段；整体与逐文件覆盖率写回必须携带 `coverage-snapshot-meta.json` 并核验源码树/pyproject 指纹，失配安全跳过；`coverage-ratchet-guard` 常驻对「抬升」强制 `source_tree_sha == HEAD`；`coverage-ratchet-update` 自动写回两份覆盖率基线；新增本地 `--files` 快检与 `RATCHET_GIT_BASE` 可信重命名继承。CLAUDE.md §3.2 增加逐文件棘轮强制要求。**Step 2（Rust 逐文件行覆盖率棘轮）**：`rust-coverage-baseline.json` + `scripts/check_rust_coverage_ratchet.py`，与 Python 同型的单向水位（下调只能新增 `history[].kind=lower` 审批条目）。**Step 3（5 份静态基线）**：`redlines-baseline.json`（R20/R21/R24/R4_sql 存量指纹冻结）、`suppressions-baseline.json`（高危压制硬锁 0 新增，`--kind suppression`）、`complexity-baseline.json`（`C901 > 15`，先 `advisory`）、`tests/weak_assertion_baseline.json`、`tests/i18n_dead_keys_baseline.json`；均由常驻 `coverage-ratchet-guard`（PR 恒需通过，只改 JSON 基线的非代码 PR 亦不跳过）守护，`coverage-ratchet-update` 拆为根目录 5 份 + `tests/` 2 份双自动 PR 写回 | CLAUDE.md、AGENTS.md、CONTRIBUTING.md |
| 1.11.0 | 2026-12-14 | R20/R21/R24 由「纯报告模式」升级为「存量指纹冻结 + 新增即阻断」（CI/CD 检视 M5-1，抢在 2026-12-31 升级期限前落地）：check_redlines.py 新增 redlines-baseline.json 基线（指纹 = 规则号 + 相对路径 + 命中形态 + 描述 的 SHA-256 前 16 位，行号不入指纹）、行内豁免 `# noqa: R20/R21/R24 <reason>`（reason 必填）、`--write-baseline` / `--prune-baseline` 显式收缩入口（扩增须 `--allow-growth --reason` 并经 CODEOWNERS 审批），基线缺失/损坏/schema 不合规 exit 2；三条 redlines.yml enforcement 与 R21 self_check 同步，基线文件纳入 .github/CODEOWNERS | CLAUDE.md |
| 1.10.0 | 2026-11-13 | 文档体系检视 D6 入口切换：架构正文（CLAUDE.md §4 分层架构/依赖规则/core 隔离/单例模式）迁出为唯一正本 docs/architecture/overview.md，CLAUDE.md §4 改为最小摘要 + 指针（语义不减），GDR-11 消费者（check_core_modules_completeness）断言对象同步切换；docs/README.md 文件级目录索引/ADR 索引（含补齐存量缺失的 ADR-0017 行）与新增 docs/governance/README.md 规则参考/任务路由视图接入 docs_generated.py 受控生成（封闭注册表 +4 激活条目）；CLAUDE.md 头部/§2/§5 压缩精简（§1.8 决策树与 §3 红线不动）；CLAUDE/AGENTS/CONTRIBUTING 元数据同步，checker-migration-map.md 与 governance-ids.md 消费者登记同步 | CLAUDE.md、AGENTS.md、CONTRIBUTING.md |
| 1.9.0 | 2026-09-24 | 新增 R24「时点正确性」红线（报告模式）：任何进入策略或回测的数据取数时点不得晚于被决策交易日，使用「当前快照」类维度参与历史区间计算即违规；check_redlines.py 新增 check_R24（warning 不阻断），redlines.yml/CLAUDE.md §3.1 同步登记；新增 docs/patterns/backtest-correctness.md 为 backtest 主题 canonical 正本（时点正确性/幸存者偏差/复权口径/财报修订/结论可信度边界），DAT-07/DAT-08/BT-05 迁入其「已知限制」 | — |
| 1.9.0 | 2026-09-24 | R21 报告模式落地（H2）：check_redlines.py 新增 check_R21（warning 输出 stderr 不阻断，复用原型 MissingMaskingVisitor），redlines.yml R21 登记 checks/enforcement、automation_coverage none→partial；redlines.yml 新增 self_check 字段（R5/R17/R21 可执行自查判据），CLAUDE.md §3.1 新增「人工评审红线可执行自查清单」生成区块（check_claude_self_check_sync 守护）；检视协议新增 ROUND3-05 无自动拦截红线独立会话复核 | — |
| 1.8.0 | 2026-09-21 | R13 语义简化（OSS-03）：删除 _DAO_REGISTRY 显式注册清单，改为 CacheManager.__init__ 显式实例化 + sync_engines() 按类型发现（isinstance BaseDao）；CLAUDE.md/redlines.yml R13 描述与 enforcement 同步（补回 CI-test 静态契约维度），how-to.md/dao-pattern.md 登记步骤同步删除 | — |
| 1.7.0 | 2026-09-17 | R20 第一阶段报告模式落地：check_redlines.py 新增 check_R20（warning 输出 stderr 不阻断），redlines.yml R20 登记 checks/enforcement，automation_coverage none→partial（语义仍以人工评审为准，误报率达标后评估升级为拦截） | — |
| 1.6.0 | 2026-09-14 | 初版快照登记（ruleset-changelog.md 引入时所在版本；历史 1.3.1→1.6.0 的变更未回溯，自本版本起记录） | — |

## 治理 ID 存量 WARNING 清零期限

`scripts/check_docs_consistency.py::check_governance_id_glossary()`（检查项 19）对入口文档
（CLAUDE.md / AGENTS.md / CONTRIBUTING.md）之外的受检面——其余受检文档（`docs/**`、`SECURITY.md`、
`man/**`）、`docs/governance/*.yml` 与 `scripts/`、`tests/` 的 `.py`——中**未登记治理 ID** 输出
WARNING（渐进部署、不阻断），脚本注释与文档均声明「存量清零后翻转 ERROR」，但此前无清零期限或责任人，
存在「无期限渐进部署永久停留 WARNING」的反模式（文档体系检视 F-11）。现记录如下约束（H6-c/H2）：

- **期限**：2026-12-31（Q4 末）。
- **责任人**：架构维护者。
- **现状基准（已清零）**：H6-c 治理 ID 通用形态（`_GOVERNANCE_ID_PATTERN`）落地后，上述受检面实测
  245 条未登记 ID；经在 `scripts/check_docs_consistency.py` 内建立**显式豁免清单**折算后，WARNING = 0。
  豁免清单为该折算的唯一判据（SSOT），按命名空间性质分列并附理由：外部编号体系前缀
  `_GOVERNANCE_ID_EXEMPT_PREFIXES`、纯报告命名空间前缀 `_REPORT_FINDING_PREFIXES`、共享命名空间逐条
  列举 `_REPORT_FINDING_SHARED_IDS`（含已登记治理 ID 的前缀不得整体豁免）、门禁自引用
  `_GATE_SELF_REFERENCE_PREFIXES` / `_GATE_SELF_REFERENCE_IDS`、门禁夹具 `_FIXTURE_ID_SUFFIX` /
  `_FIXTURE_ID_PREFIXES`、非治理 token `_NON_GOVERNANCE_TOKEN_PREFIXES`；清单外任一新增未登记 ID 即
  计入 WARNING（豁免清单增删须同步更新下述守卫单测，不得以宽泛正则静默）。
- **量化判据**：连续 2 次全量扫描（CI 运行 `python scripts/check_docs_consistency.py`，检查项 19）
  `check_governance_id_glossary()` 的 WARNING 条数 = 0（相对上述显式豁免清单）。该判据由
  `tests/unit/test_docs_consistency.py::TestGovernanceIdGenericForm::test_real_repo_has_zero_unregistered_warning`
  守护（断言 `errors == [] and warnings == []`，即「清单外仍有未登记 ID 时必须失败」），并以
  `test_report_finding_prefixes_have_no_registered_member` 守护「纯报告前缀清单内不得出现已登记治理 ID」
  的结构不变量，防止前缀级豁免退化为静默真实漂移。
- **翻转触发**：届期（2026-12-31）若量化判据已连续满足，由架构维护者将其余受检面 WARNING 升级为
  ERROR（阻断门禁）并作为独立检视项复核；若届期量化判据未满足（清单外存在未登记 ID），同样升级为
  ERROR 以阻断清单外新增未登记 ID，不得继续以无期限 WARNING 停留。

## R20 报告模式升级期限

`check_redlines.py::check_R20`（R20 单位未核对的量纲比较）当前为报告模式（warning 输出 stderr 不阻断），
升级条件此前写作「实测误报率达标后评估升级为拦截」，与「治理 ID 存量 WARNING 清零期限」同型——无日期、
无责任人、无量化阈值，存在「无期限渐进部署永久停留 WARNING」的反模式（文档体系检视 GOV-10）。现记录如下约束：

- **误报率阈值**：连续 2 次全量扫描误报 ≤ 2 条（全量扫描指 CI 每次运行 `scripts/check_redlines.py` 对
  `strategies/` 全树的 R20 检查；误报 = 非 `north_money`/`net_amount`/`amount`/`total_mv`/`circ_mv`/`vol`
  列或调用链上已含 `threshold_in_data_unit()` 换算却被告警的命中）。
- **复核期限**：2026-12-31（Q4 末）。
- **责任人**：架构维护者。
- **翻转触发**：届期若误报率未达标或未评估，须将对应 WARNING 升级为 ERROR（阻断门禁）并作为独立检视项
  复核；若提前达标则立即评估升级为拦截。
- **现状基准**：R20 自 2026-09-17（ruleset 1.7.0）进入报告模式以来以 warning 运行，尚无系统性误报统计，
  首次达标评估应在 2026-12-31 前完成。
- **落地状态（ruleset 1.11.0，2026-12-14）**：已抢在期限前以「存量指纹冻结 + 新增即阻断」落地（CI/CD 检视
  M5-1）——存量 0 条（当前 `strategies/` 无命中），基线外新命中即阻断；后续不再依赖「误报率达标」这一前置条件，
  存量条目整改后由 `--prune-baseline` 收缩。

## R24 报告模式升级期限

`check_redlines.py::check_R24`（R24 时点正确性）当前为报告模式（warning 输出 stderr 不阻断），
沿用 R20 已走通的流程。按「R20 报告模式升级期限」同型记录四要素（避免「无期限渐进部署永久停留
WARNING」的反模式）：

- **误报率阈值**：连续 2 次全量扫描误报 ≤ 3 条（全量扫描指 CI 每次运行 `scripts/check_redlines.py` 对
  `strategies/` 全树的 R24 检查；误报 = 「当前快照」维度标识命中但该处并未参与跨期历史区间计算，
  例如同日截面行业统计、AI prompt 上下文注入等在 `trade_date` 内自洽的使用）。
- **复核期限**：2026-12-31（Q4 末）。
- **责任人**：架构维护者。
- **翻转触发**：届期若误报率未达标或未评估，须将对应 WARNING 升级为 ERROR（阻断门禁）并作为独立检视项
  复核；若提前达标则立即评估升级为拦截（并相应放宽 `automation_coverage` 说明）。
- **现状基准**：R24 自 2026-09-24（ruleset 1.9.0）进入报告模式时，`strategies/` 全树基线命中约 5 处
  （`oversold_strategy.py` 的 `industry_sw_l2` 列 3 处、`ai_context/auxiliary.py` 的 `sw_industry` 键 2 处）——
  均为同日截面/prompt 上下文用途、非跨期前视候选，作为首次达标评估（2026-12-31 前完成）的误报样本。
  `data/` 层已知的跨期前视点（`screener_dao` 行业 `LATERAL` 子查询）属 DAT-08② 已文档化的「已知限制」，
  不在当前 check_R24 扫描范围（其准确性依赖人工评审，诚实降级范围见 [docs/patterns/backtest-correctness.md](../patterns/backtest-correctness.md)）。
- **落地状态（ruleset 1.11.0，2026-12-14）**：已抢在期限前以「存量指纹冻结 + 新增即阻断」落地（CI/CD 检视
  M5-1）——上述 5 处基线命中登记在 `redlines-baseline.json`（以 `[FROZEN]` 输出、不阻断），基线外新命中即阻断；
  存量条目整改后由 `--prune-baseline` 收缩，基线只允许收缩且受 CODEOWNERS 审批。
- **整改状态（2026-12-15）**：上述 5 处经 as-of 证据复核（`screener_dao` 的行业 `LATERAL` 按
  `in_date/out_date` 过滤、`SwIndustryMemberDao.get_sw_l2_mapping` 的 as-of SQL，二者均以决策交易日为 as_of）
  确认非当前快照，已按 `# noqa: R24 <理由>` 行内豁免（理由必填），基线经 `--prune-baseline` 收缩至 R24 0 条。

## R21 报告模式升级期限

`check_redlines.py::check_R21`（R21 缺失值伪装）当前为报告模式（warning 输出 stderr 不阻断），其检测
逻辑复用可行性原型 `scripts/prototype_business_redlines.py` 的 `MissingMaskingVisitor`（检出
`masking_assign`：`score`/`ai_score`/`confidence` 被赋 `0`/`50` 含三元 else 分支；`masking_fillna_lowconf`：
`fillna`/`fill` `0`/`50`）。与「治理 ID 存量 WARNING 清零期限」同型，须以同四要素约束，避免
「无期限渐进部署永久停留 WARNING」（文档体系检视 H2）。现记录如下约束：

- **误报率阈值**：连续 2 次全量扫描误报 ≤ 0 条（全量扫描指 CI 每次运行 `scripts/check_redlines.py` 对
  `services/` 与 `strategies/` 两树的 R21 检查；误报 = 命中点实为业务合法语义却被告警的命中，如模型
  明确否决的 `score == 0`（AI-01 修复后默认 `None`）与 `suspend_data_absent` 哨兵（DATA-03））。
- **复核期限**：2026-12-31（Q4 末）。
- **责任人**：架构维护者。
- **翻转触发**：届期若误报率未达标或未评估，须将对应 WARNING 升级为 ERROR（阻断门禁）并作为独立
  检视项复核；若提前达标则立即评估升级为拦截。
- **现状基准**：R21 接入报告模式时全库扫描 0 命中（`strategies/ai_mixin.py` 的 AI-01/AI-02 缺陷均已修复
  为 `None` 表示），首次达标评估应在 2026-12-31 前完成。
- **落地状态（ruleset 1.11.0，2026-12-14）**：已抢在期限前以「存量指纹冻结 + 新增即阻断」落地（CI/CD 检视
  M5-1）——存量 0 条，新增伪装赋值（含同文件同形态重复出现）即阻断；冻结仅表示「存量待整改」，不构成
  缺失值伪装的合法化，R21 语义（缺失必须用 `None`/哨兵）不变。

## 规则集复核状态

`ruleset_version` 元数据块中 `review_triggers` 写明「检视报告发布时」复核。复核流程（GOV-07，规则性约定，不写日期快照）：

1. 检视报告发布后，由**架构维护者**对照 `docs/debt/known-technical-debt.md` 登记的未关闭发现（含历次检视迁入项），评估治理变更是否需要递增 `ruleset_version`；
2. 若递增：按本文件「记录规则」在变更记录表顶部登记（含「受影响对象」），并同步三份入口文档的 `ruleset_version`（入口派生自顶行）；仅对「受影响对象」列出的文档将 `last_reviewed` 更新为真实复核日期（须不早于本文件顶行变更日期，DS-05），未受影响的入口文档保留原复核日期，不因日志递增被迫同步；
3. 动态状态（`last_reviewed` 现值、未关闭发现与技术债）由 `docs/debt/known-technical-debt.md` 与三份治理文档元数据块单一承载，本段落不复制。