"""文档一致性检查（C5 第一阶段 + 第二阶段 3a + 3b + 3c + Flet 入口完整性）。

检查项：
1. Markdown 锚点死链校验：扫描 CHECKED_DOCS 全部受检文件中带 `#anchor` 的 markdown 链接,
   确认目标文件存在且标题存在（支持同文件 `#anchor` 与跨文件 `./file.md#anchor`）。
2. CLAUDE.md 顶部版本与 pyproject.toml `[project].version` 一致。
3. 文档中"项目使用 N 个 pre-commit hook"的数量与 `.pre-commit-config.yaml` 本地 hook 数量一致。
4. NOTE(lazy) 三要素格式检查：扫描所有 .py 文件中的 `NOTE(lazy):` 标记,
   校验后续块内是否含 `ceiling:` 与 `upgrade:` 两个关键字（CLAUDE.md §3.3 要求）。
5. Flet 版本漂移检查：扫描治理文档中 Flet 关键词附近的具体补丁版本号
   （CLAUDE.md §3.2「文档 SHALL NOT 硬编码 Flet 补丁版本号」）。
6. 相对链接死链检查：扫描受检 markdown 中不含锚点的相对路径链接，确认目标文件存在。
7. redlines.yml 一致性检查：校验 docs/governance/redlines.yml 与 CLAUDE.md §3.1 红线表一致
   （R 编号 append-only / 连续 / 条目数匹配，见 ADR-0003）。
8. enforcement 字段映射一致性检查（3c）：校验 redlines.yml `enforcement` 字段中声称的守护机制
   实际配置存在且粗粒度可达（不变量 N1~N8，见 ADR-0005）。
9. Flet 入口完整性检查：校验 docs/flet/README.md 覆盖全部 docs/flet/*.md 专题文档，
   且不引用不存在的专题文件。
10. exceptions.yml 例外注册表一致性检查（P1-01）：校验 docs/governance/exceptions.yml 必填字段、
   字段类型与非空、未知字段、id 唯一性与格式、rule_id 存在性、paths 非空且为仓库内真实路径
   （不指向仓库根，空范围不构成全局豁免）与 expires_at/removal_trigger 二选一。
   owner/approved_by 仅校验身份字段非空，批准真实性仍由人工核验。
11. canonical-topics.yml 主题映射一致性检查（P2-12）：校验 docs/governance/canonical-topics.yml
   必填字段、id 唯一性、canonical/workflow 路径在仓库中真实存在。
12. 规则集元数据一致性检查（DOC-01）：CLAUDE.md / CONTRIBUTING.md / AGENTS.md 的
   ruleset_version 互不漂移（入口为其派生视图），last_reviewed 为合法日期且仅顶行
   「受影响对象」列出的文档受「不早于顶行变更日期」复核门约束。
13. 决策树映射一致性检查（DOC-04）：CLAUDE.md §1.8 决策树与 canonical-topics.yml 逐行绑定一致——
   每个数据行以行尾 `<!-- route: ... -->` 锚声明承载的 yml topic id（正文任务身份），
   校验「行 → 锚 id → canonical」精确对应（F03：路径集合相等不保证任务归属相等，两行入口
   交换 / 合并成员删除 / 行内夹带其他正本均须检出）。
14. canonical 路由一致性检查（DOC-05）：声明 workflow 的 canonical 入口必须含指向该 workflow 的链接，
   令入口承担条件路由责任。
15. 文档索引全覆盖检查（DOC-07/DOC-11）：docs/**/*.md 每个文件均被 CONTRIBUTING.md 或
   docs/README.md 引用（目录级引用视为覆盖其下全部文件）。
16. 治理 id 引用一致性检查（DOC-09）：EX-\\d{4} 双向校验——消费文档引用的例外必须已登记，
   已登记例外必须被消费文档引用。
17. 检视方法论文档登记检查（DOC-07）：docs/reviews/README.md 以文件级链接登记全部顶层
   方法论文档（ai-review / appendix / quality-dimensions / scenario-completeness），使检视
   方法论对新会话一跳可达（检视报告不入库，正文落根 reviews/ 为本地 gitignored 产物）。
18. core 模块清单完整性检查（GDR-11）：断言 docs/architecture/overview.md §4.2 声明的
   core/ 模块列表与实际 core/*.py 文件一致（D6 起检查对象自 CLAUDE.md §4.2 迁至架构正文正本）。
19. ADR 索引完整性检查（GDR-12）：校验 CONTRIBUTING.md 文件级登记全部 docs/adr/*.md
   决策文档。
20. 书名号章节引用一致性检查（GDR-13）：扫描受检 markdown 中形如 `<文档路径>「<章节名>」`
   的引用，断言目标文档存在同名标题（或标题以「：」+ 章节名 结尾，容忍「第三部分：实现规范手册」
   这类前缀修饰）；章节改名或删除时不再无报警。
21. 策略静态描述与可调参数一致性检查（D2-M4）：扫描 `strategy_*_desc` 静态描述中硬编码的
   数字字面量阈值，若含数字则必须配套 `strategy_*_desc_dynamic` 动态模板，避免 UI 展示阈值
   与可调参数脱钩漂移。
22. Flet 徽章版本一致性检查（文档复检 H1 根因）：扫描 README 的 UI 徽章中 Flet 后的版本声明，
   断言与 pyproject.toml 锁定 flet 主版本一致（主版本 `>=N` 形式或补丁 `N.M.P` 的 N 均须对齐），
   避免徽章落后锁定版写版本造成「宣称守护却漏检」。
23. 例外清单数量守卫检查（文档复检 L1 根因）：扫描受检 markdown 中「现存 N 条 R1 例外」
   式数量自述，断言 N 与 exceptions.yml 实际注册 EX 条目数一致，避免清单数量陈旧快照。
24. 治理 ID 对义守卫检查（文档复检 H3 根因）：检测 governance-ids.md 中同一 ID 被登记为多条
   不同语义（同名异义）；行内已声明「双义登记/另义」的视为已披露而豁免，未披露的多义报 WARNING
   （渐进部署，存量清零后翻转 ERROR），弥补仅查「是否登记」不查「是否对义」的守护盲区。
25. 注册单例散文数量守卫检查（文档复检盲1）：解析 docs/architecture/singleton-lifecycle.md 中
   「注册单例（@register_singleton，N 个）」散文 N，与「注册单例」章节表格实际数据行数比对，
   守护单例清单数量随增删同步。
26. ADR supersede 双向链守卫检查（文档复检盲2）：解析 docs/adr/*.md 头元数据的 Supersedes 与
   Superseded by 声明，校验双向对称（X 声明 supersedes Y ⇔ Y 声明被 X 部分/整体 supersede），
   守护 ADR supersede 引用不单向断链。
27. 脚本索引完整性检查（F-08）：校验 docs/guides/ci-cd.md 以 `scripts/<name>.py` 形式登记了
   scripts/*.py 全部工程脚本（含未登记与幽灵引用双向检测），防止新增脚本成为不可发现的暗坑。
28. pre-commit hook 名称级一致性检查（F-09）：从 .pre-commit-config.yaml 提取本地 hook id 集合，
   断言 ci-cd.md「Pre-commit Hooks」节的受控枚举与之一致（无遗漏 + 无幽灵），
   守护"只能数数量、不能核名字"的枚举漂移（数量门禁可被指针式写法绕过）。
29. workflow 枚举无遗漏检查（F-09）：断言 .github/workflows/*.yml 每一文件都在 ci-cd.md 出现，
   守护 CI 前端流水线（docs-ci / flet-nightly / sidecar 等）因仅存在于文件而被文档漏登记。
30. 人工评审红线自查清单一致性检查（H2）：CLAUDE.md「人工评审红线可执行自查清单」生成区块须等于
   redlines.yml `self_check` 字段渲染结果，且该字段声明时须为非空字符串列表——把需人工评审红线的
   「尤须 AI 自查」（态度式要求）变为可勾选判据（见 check_claude_self_check_sync()）。
31. 非注册单例清单守卫检查（M1）：生产代码类 docstring 自述为「非注册单例/单例豁免」者须登记在
   docs/architecture/singleton-lifecycle.md 的「非注册单例」表；表内类名亦须在生产代码中存在，
   防「代码指向文档但文档零命中」的指针落空与幽灵条目。

退出码：0 通过，1 失败。供 pre-commit `docs-consistency` hook 与 pytest 契约测试调用。

第二阶段扩展：
- 3a NOTE(lazy) 三要素检查（已实现：check_note_lazy_format()）。
- 3b 红线 R1~R24 编号 append-only 检查（已实现：check_redlines_yaml_consistency()，见 ADR-0003）。
- 3c enforcement 字段与实际 hook / CI job 映射检查（已实现：check_enforcement_mapping()，见 ADR-0005）。
- Flet 入口完整性检查（已实现：check_flet_hub_completeness()）。
- exceptions.yml 例外注册表一致性检查（已实现：check_exceptions_yaml_consistency()，P1-01）。
- 例外有效期与移除条件有效性检查（已实现：check_exceptions_effectiveness()，L10 生产集成）。
- canonical-topics.yml 主题映射一致性检查（已实现：check_canonical_topics_consistency()，P2-12）。
"""

from __future__ import annotations

import argparse
import ast
import json
import posixpath
import re
import subprocess
import sys
import tomllib
import typing
import urllib.parse
from collections.abc import Callable, Iterable, Iterator
from functools import lru_cache
from dataclasses import dataclass
from datetime import date
from io import TextIOWrapper
from pathlib import Path

import docs_generated
import docs_markdown

# Windows 默认 GBK 终端会因 emoji（✅/❌）输出触发 UnicodeEncodeError，强制 UTF-8 输出。
# 在模块加载时配置，确保 main() 与单元测试导入时均生效（不依赖 -X utf8 启动参数）。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        # AttributeError: stream 无 reconfigure 方法（如被替换为非 TextIO）。
        # ValueError: encoding 参数无效。
        pass

ROOT = Path(__file__).resolve().parent.parent

CLAUDE_PATH = ROOT / "CLAUDE.md"
CONTRIBUTING_PATH = ROOT / "CONTRIBUTING.md"
# workflow 目录（F-09 workflow 枚举门禁的数据源；CI_CD_PATH 在下方与 SCRIPTS_DIR 一并定义）
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
# Flet 徽章版本守卫（文档复检 H1）：README UI 徽章中的 Flet 版本声明须与 pyproject 锁定主版本对齐
README_PATH = ROOT / "README.md"
# man/flet-best-practices.md 现为 stub，指向 docs/flet/README.md（保留历史路径兼容）
FLET_BEST_PRACTICES_PATH = ROOT / "man" / "flet-best-practices.md"
KNOWN_TECHNICAL_DEBT_PATH = ROOT / "docs" / "debt" / "known-technical-debt.md"
REDLINES_YAML_PATH = ROOT / "docs" / "governance" / "redlines.yml"
EXCEPTIONS_YAML_PATH = ROOT / "docs" / "governance" / "exceptions.yml"
CANONICAL_TOPICS_YAML_PATH = ROOT / "docs" / "governance" / "canonical-topics.yml"
RULESET_CHANGELOG_PATH = ROOT / "docs" / "governance" / "ruleset-changelog.md"
AGENTS_PATH = ROOT / "AGENTS.md"
# 生成区块统一结束标记（AGENTS.md 最小安全集 / CLAUDE.md 顶部摘要共用）
_GENERATED_END_TAG = "<!-- /generated -->"
PYPROJECT_PATH = ROOT / "pyproject.toml"
PRECOMMIT_PATH = ROOT / ".pre-commit-config.yaml"
# 单例注册清单文档（盲1 守卫基准）：散文「注册单例（@register_singleton，N 个）」数量 vs 表格实计
SINGLETON_LIFECYCLE_PATH = ROOT / "docs" / "architecture" / "singleton-lifecycle.md"

# 3c: enforcement 字段校验所需的项目配置路径常量（monkeypatch 可注入，禁止内联路径构造）
CI_WORKFLOW_DIR = ROOT / ".github" / "workflows"
CHECK_REDLINES_SCRIPT_PATH = ROOT / "scripts" / "check_redlines.py"
GITLEAKS_CONFIG_PATH = ROOT / ".gitleaks.toml"

# docs/ 顶层目录与导航入口（check_docs_index_completeness 的索引源之一）
DOCS_README_PATH = ROOT / "docs" / "README.md"

# docs/flet/ 目录与导航入口
FLET_DOCS_DIR = ROOT / "docs" / "flet"
FLET_HUB_PATH = FLET_DOCS_DIR / "README.md"

# docs/reviews/ 目录与索引入口（DOC-07 检视方法论文档登记）
REVIEWS_DOCS_DIR = ROOT / "docs" / "reviews"
REVIEWS_README_PATH = REVIEWS_DOCS_DIR / "README.md"

# docs/adr/ 目录（GDR-12 ADR 决策文档文件级登记）
ADR_DOCS_DIR = ROOT / "docs" / "adr"
SCRIPTS_DIR = ROOT / "scripts"
CI_CD_PATH = ROOT / "docs" / "guides" / "ci-cd.md"


def _load_yaml_file(path: Path) -> typing.Any:
    """读取治理 YAML 作者源：共用安全 loader（重复 mapping 键报告字段路径与位置）。"""
    return docs_generated.load_yaml(path.read_text(encoding="utf-8"), source=path.name)


# 动态发现 docs/flet/*.md（含 README.md、ui-ux-best-practices.md、canvaskit-rendering-e2e-guide.md 等）
# 新增 Flet 专题文档会自动纳入门禁，无需手动维护清单
FLET_DOCS_PATHS: list[Path] = sorted(FLET_DOCS_DIR.glob("*.md"))

# 受检 markdown 文件清单（锚点死链 + 相对链接死链 + pre-commit hook 数量校验范围）
# P2-06 修复：改为递归发现全部受跟踪 Markdown，再用显式排除清单处理生成物和归档。
# H1 修复：受检集单一来源改为 git 跟踪文件（`git ls-files "*.md"`），未跟踪 / gitignored 的
# 根级 md（如本地 .pr_body_*.md）自动不入集；git 不可用时降级为文件系统发现（见 _collect_checked_docs）。
# 排除项必须带原因（_build_doc_excludes）。
# Flet 入口完整性：FLET_DOCS_PATHS 动态发现 docs/flet/*.md，新增专题自动纳入门禁。

# 真实 gitignored 的本地产物 / 归档目录（受 .gitignore 保护，不入版本控制，GDR-07）。
# 统一供两处消费：受检集排除（_build_doc_excludes）与索引完整性扫描豁免
# （check_docs_index_completeness）。本集合严格限定为真实 gitignored 目录。
_GITIGNORED_ARTIFACT_DIRS: tuple[Path, ...] = (
    ROOT / "docs" / "plans" / "archive",
    ROOT / "docs" / "audit",
    ROOT / "docs" / "superpowers",
    ROOT / "docs" / "reviews" / "findings",
)

# 兼容别名：保留 _LOCAL_ARTIFACT_DIRS 供外部或现有测试引用
_LOCAL_ARTIFACT_DIRS: tuple[Path, ...] = _GITIGNORED_ARTIFACT_DIRS

# 本地会话计划文件（.gitignore 排除、内容随会话变化或固化历史状态，不入版本控制）：
# 与 _GITIGNORED_ARTIFACT_DIRS 同属 gitignored 本地产物但为根级文件。统一在此登记，
# 受检集构建与治理 ID 扫描共用同一来源（H1：此前 Plans.md 仅在治理 ID 扫描处按名排除，
# 受检集漏排，导致本地 pre-commit 持续假 FAIL）。
_LOCAL_PLAN_FILE_RELS: tuple[str, ...] = ("Plans.md", "Plans-tech-debt.md")

# 排除登记的生效面（L1：排除机制归一入口后仍区分两个消费面）：
# - _SCOPE_CHECKED_DOCS：从受检集 CHECKED_DOCS 中整体排除；
# - _SCOPE_GOVERNANCE_SCAN：仅从治理 ID 扫描语料中排除（文件本身仍受其它检查管辖）。
_SCOPE_CHECKED_DOCS = "checked_docs"
_SCOPE_GOVERNANCE_SCAN = "governance_scan"


@dataclass(frozen=True)
class _DocExclusion:
    """单条排除登记：path 支持精确文件或目录前缀，scopes 声明生效的消费面。"""

    path: Path
    scopes: frozenset[str]
    reason: str


def _build_doc_excludes() -> tuple[_DocExclusion, ...]:
    """构建排除登记清单（单一入口）：gitignored 产物目录 / 本地会话计划文件 / 扫描语料豁免。

    按当前 ROOT 动态计算（导入期由 _collect_checked_docs 调用；测试可先 monkeypatch
    ROOT 再调用 _collect_checked_docs 重算，无需真实本地文件在场）。
    """
    entries = [
        _DocExclusion(
            d,
            frozenset({_SCOPE_CHECKED_DOCS}),
            "本地 gitignored 产物 / 归档目录（GDR-07），非交付物，不参与文档一致性校验",
        )
        for d in _GITIGNORED_ARTIFACT_DIRS
    ]
    entries += [
        _DocExclusion(
            ROOT / rel,
            frozenset({_SCOPE_CHECKED_DOCS}),
            "本地会话计划文件（.gitignore 排除，内容随会话变化或固化历史状态），不参与一致性门禁",
        )
        for rel in _LOCAL_PLAN_FILE_RELS
    ]
    # 治理 ID 扫描语料豁免（L1：原硬编码在 check_governance_id_glossary 内，现归一到本入口）
    entries += [
        _DocExclusion(
            ROOT / "CHANGELOG.md",
            frozenset({_SCOPE_GOVERNANCE_SCAN}),
            "release-please 自动生成发布日志，含历史提交标题里的治理 ID 噪声，非治理溯源目标",
        ),
        _DocExclusion(
            ROOT / "docs" / "governance" / "governance-ids.md",
            frozenset({_SCOPE_GOVERNANCE_SCAN}),
            "治理 ID 登记正本自身，文本含别名/夹具示例等非「引用需登记」对象",
        ),
        _DocExclusion(
            ROOT / "requirements",
            frozenset({_SCOPE_GOVERNANCE_SCAN}),
            "需求正本使用需求编号（FR-UX-xxx）与阶段工作码，属非治理 ID 噪声",
        ),
    ]
    return tuple(entries)


def _is_excluded(path: Path, scope: str, excludes: tuple[_DocExclusion, ...]) -> bool:
    """path 是否在给定消费面被排除（精确文件或目录前缀匹配）。"""
    return any(scope in e.scopes and (path == e.path or e.path in path.parents) for e in excludes)


def _git_tracked_md_files() -> list[Path] | None:
    """经 git 交付候选列出 markdown（受检集单一来源，H1 + Q15）。

    交付候选 = git 索引内文件（已 staged 新增亦在索引内）∪ 调用方经
    ``DOCS_DELIVERY_CANDIDATES`` 显式申报的暂存前正式页（见
    ``docs_generated.git_delivery_files``）；未申报的 untracked / gitignored 文件
    自动排除，不把全部 untracked 升为现行。非 git 环境（归档解压、IDE 映射目录、
    git 不可用）返回 None，由调用方降级为文件系统发现。
    """
    files = docs_generated.git_delivery_files(ROOT, "*.md")
    if files is None:
        return None
    return [ROOT / rel for rel in files]


def _git_tracked_files_under(directory: Path) -> list[str]:
    """列出目录下被 git 跟踪的文件（相对仓库根的 posix 路径）。

    目录不在 ROOT 内（测试注入临时仓库）或 git 不可用时返回空列表；由调用方
    自行决定降级语义（仅用于「不得入库」类守卫，不做受检集来源）。
    """
    try:
        rel_dir = directory.relative_to(ROOT)
    except ValueError:
        return []
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", "--", rel_dir.as_posix()],
            cwd=ROOT,
            capture_output=True,
            check=False,
        )
    except OSError:
        return []
    if result.returncode != 0:
        return []
    return [rel for rel in result.stdout.decode("utf-8", errors="replace").split("\0") if rel]


def _collect_checked_docs() -> list[Path]:
    """构建受检文档集（导入期执行；测试经 monkeypatch ROOT 后重算以注入临时仓库）。

    来源为 git 跟踪文件；git 不可用时降级为文件系统发现（根目录 + docs/ + man/ +
    requirements/ + PR 模板，与历史受检范围一致）。
    """
    excludes = _build_doc_excludes()
    tracked = _git_tracked_md_files()
    if tracked is None:
        tracked = [
            *ROOT.glob("*.md"),
            *(ROOT / "docs").rglob("*.md"),
            *(ROOT / "man").rglob("*.md"),
            *(ROOT / "requirements").rglob("*.md"),
            ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md",
        ]
    # 排除支持精确文件与目录前缀（目录下全部子文档一并排除）；is_file 过滤索引中已删除的路径
    return sorted(d for d in set(tracked) if d.is_file() and not _is_excluded(d, _SCOPE_CHECKED_DOCS, excludes))


CHECKED_DOCS: list[Path] = _collect_checked_docs()

# Flet 版本漂移检查范围（治理文档；api-verification-template.md 为 API 核验历史快照，豁免 GDR-06）
FLET_VERSION_DOCS: list[Path] = [
    CLAUDE_PATH,
    CONTRIBUTING_PATH,
    *(p for p in FLET_DOCS_PATHS if p.name != "api-verification-template.md"),
]

# Flet 包名（用于从 pyproject.toml 提取锁定版本）
# flet/flet-desktop/flet-charts/flet-code-editor 在 [project.dependencies]，
# flet-mcp 在 [project.optional-dependencies].dev（开发期 MCP 包，与主包版本对齐，见 CLAUDE.md §1.10）
_FLET_PACKAGES = ("flet", "flet-desktop", "flet-charts", "flet-code-editor", "flet-mcp")


def github_anchor(heading_text: str) -> str:
    """生成 GitHub 风格 markdown 锚点（兼容层，委托 docs_markdown 唯一工厂）。

    检视 §5.1 解析边界迁移（D5）+ Q10：锚点语义唯一来源为 ``create_slugger()``，
    与共享解析视图同源；本函数不再自行固定 Compat 实现，避免消费者后端与解析视图分叉。
    实际生效后端由 ``docs_markdown.SLUGGER_BACKEND`` 声明（github-slugger 可用则用包，
    否则回退等价实现）。本函数保留旧名兼容既有调用方与测试，单次调用无历史状态。

    例如 "3.1 ❌ 绝对禁止" → 移除 "." 和 "❌" 后得 "31  绝对禁止" → "31--绝对禁止"。
    """
    return docs_markdown.create_slugger().slug(heading_text)


def parse_doc_view(content: str) -> docs_markdown.DocumentView:
    """解析 Markdown 文本为统一不可变视图（检视 §5.1：一次解析，全检查复用）。

    check_docs_consistency 不再全文正则再造 Markdown：标题/锚点、标准与引用式链接、
    HTML ID、代码块/行号映射一律经 docs_markdown 解析视图承载。
    """
    return docs_markdown.parse_text(content)


def _view_effective_lines(view: docs_markdown.DocumentView) -> list[tuple[int, str]]:
    """非代码块正文行序列 [(1-based 行号, 原文行)]（行级治理结构扫描的共享底座）。

    代码块区间（含围栏 ```/~~~ 与缩进代码块）来自解析视图 token 行号映射，
    替代旧手写 ``` 单字符状态机（旧实现漏 ~~~ 围栏与缩进块）。
    """
    blocked: set[int] = set()
    for block in view.code_blocks:
        blocked.update(range(block.start_line, block.end_line + 1))
    return [(no, line) for no, line in enumerate(view.source, 1) if no not in blocked]


def _view_effective_text(view: docs_markdown.DocumentView) -> str:
    """非代码块正文拼接文本（保留原始行结构，行号 = 视图行号）。"""
    return "\n".join(line for _, line in _view_effective_lines(view))


@lru_cache(maxsize=1024)
def _load_doc_view_cached(path_str: str, mtime_ns: int, size: int) -> docs_markdown.DocumentView:
    """路径+mtime+size 键控的视图缓存：main() 中同一文档被多个检查复用，避免重复解析。

    D5 迁移后每份受检文档平均被 6+ 个检查各解析一次（锚点预载 / 死链 / 书名号 /
    索引覆盖 / 散文数量守卫等），300 份受检文档全量运行时解析次数从 ~2000 次降至 ~300 次。
    mtime_ns/size 入键保证文件内容变化后缓存自然失效（测试注入 tmp 文件同路径不同内容）。
    """
    del mtime_ns, size  # 仅作缓存键参与
    return docs_markdown.load_document_view(Path(path_str))


def _load_doc_view(path: Path) -> docs_markdown.DocumentView:
    """读取并解析文档为统一视图（带缓存）；文件读取异常按直接传播边界原样上抛。"""
    stat = path.stat()
    return _load_doc_view_cached(str(path), stat.st_mtime_ns, stat.st_size)


# 检查器视为「外部链接、无需本地存在性校验」的协议（大小写不敏感，urlsplit 归一化）。
_EXTERNAL_SCHEMES = frozenset({"http", "https", "mailto"})


@dataclass(frozen=True)
class _LinkTarget:
    """链接 URL 的分解结果（scheme/netloc/path/query/fragment，本地 path 已解码）。"""

    scheme: str
    netloc: str
    path: str
    query: str
    fragment: str

    @property
    def is_external(self) -> bool:
        """外部协议链接：无需本地文件存在性校验。"""
        return self.scheme in _EXTERNAL_SCHEMES

    @property
    def is_non_local(self) -> bool:
        """非本地链接：外部协议或协议相对地址（`//host/path`）。

        未知协议（如 `ftp:` / `tel:`）不算「非本地」而是「不支持」，由相对链接检查
        显式报错——否则带 host 的未知协议会被静默跳过（Q09）。
        """
        return self.is_external or (not self.scheme and bool(self.netloc))


def _split_link_target(url: str) -> _LinkTarget:
    """统一 URL 分解入口（Q09）：分离 scheme/netloc/path/query/fragment，再解码本地 path。

    解析视图（docs_markdown / markdown-it）按 URL 规范对目标 percent-encode：
    `中文.md` → `%E4%B8%AD%E6%96%87.md`、`a b.md` → `a%20b.md`。直接拿编码串拼磁盘
    路径会把编码当文件名而误报，故本地 path 必须解码。解码发生在组件分离之后：
    - 先分离 query/fragment，`%23`/`%3F` 才不会被误当成锚点/查询分隔符；
    - 只解码一次，`%2520` 保持为字面 `%20`（避免二次解码把用户显式编码还原成空格）；
    - query 不参与磁盘路径。
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        # 畸形 URL（如非法 IPv6 主机）：按既有本地路径语义处理，不让检查器崩溃。
        return _LinkTarget(scheme="", netloc="", path=url, query="", fragment="")
    path = urllib.parse.unquote(parts.path)
    if "\x00" in path:
        # NUL 不是合法文件名字符，解码后会让 Path.resolve()/stat 抛 ValueError；
        # 保留编码形态，令其按「不存在的本地路径」正常报错而非中断整个检查。
        path = parts.path
    return _LinkTarget(
        scheme=parts.scheme,
        netloc=parts.netloc,
        path=path,
        query=parts.query,
        fragment=urllib.parse.unquote(parts.fragment),
    )


def _iter_local_urls(view: docs_markdown.DocumentView) -> Iterator[tuple[int, str]]:
    """统一本地 URL 来源：Markdown 链接 ∪ HTML href，按解析后的目标去重。

    HTML href 经 ``docs_markdown`` 静态解析（不执行 HTML），与同一行指向同一目标的
    Markdown 链接不重复计入，避免同一死链重复报错。去重键由 ``_split_link_target``
    归一化（percent-decode 后组件比较）：markdown-it 会编码中文/空格，HTML href 保留
    原文，不归一化会把同一目标误判为两条；按组件比较也避免 ``%23``（文件名中的 #）
    与真实锚点被误并。真正的协议/路径校验仍由消费者调用 ``_split_link_target``。
    """
    seen: set[tuple[int, str, str, str, str, str]] = set()

    def emit(line: int, raw_url: str) -> Iterator[tuple[int, str]]:
        url = raw_url.strip()
        if not url:
            return
        target = _split_link_target(url)
        key = (line, target.scheme, target.netloc, target.path, target.query, target.fragment)
        if key in seen:
            return
        seen.add(key)
        yield (line, url)

    for link in view.links:
        yield from emit(link.line, link.target)
    for href in view.html_hrefs:
        yield from emit(href.line, href.href)


def extract_headings(content: str) -> set[str]:
    """提取 markdown 文件所有标题对应的锚点集合（兼容层，委托统一解析视图）。

    检视 §5.1 解析边界迁移（D5）：旧手写 fence 状态机 + 行级标题正则退役——
    围栏（```/~~~，含更长围栏与匹配关闭）、缩进代码块、行内代码边界一律由
    CommonMark token 判定；锚点 slug 经 docs_markdown slugger（github 语义）。
    """
    return {heading.slug for heading in parse_doc_view(content).headings}


def check_anchor_dead_links() -> list[str]:
    """检查项 1：markdown 锚点死链（D5 迁移：经统一解析视图判定）。

    校验逻辑（spec §11.3 修复锚点逃逸）：
    1. 同文件锚点（`#anchor`）：直接校验锚点存在性（标题 slug ∪ HTML id）。
    2. 跨文件链接（`./file.md#anchor`）：
       a. 先判断目标文件是否存在，不存在立即报错（不跳过）。
       b. 文件存在但不在 CHECKED_DOCS 中：跳过锚点校验（避免误报外部文档）。
       c. 文件存在且在 CHECKED_DOCS 中：校验锚点存在性。

    链接提取与代码块排除（两类围栏 + 缩进块 + 行内代码）由 docs_markdown 视图
    token 判定（检视 §5.1 解析边界迁移，替代旧手写 ``` 状态机 + 行级链接正则）；
    引用式链接（`[t][label]`，已解析成链者）同样纳入锚点校验。Q12：HTML ``href``
    经 ``html_hrefs`` 一并纳入（只静态解析，不执行 HTML），与 Markdown 链接去重。
    """
    errors: list[str] = []
    # 预加载所有受检文件的锚点集合（标题 slug ∪ HTML id）
    doc_anchors: dict[Path, frozenset[str]] = {}
    for doc in CHECKED_DOCS:
        doc_anchors[doc] = _load_doc_view(doc).anchor_ids()

    for doc in CHECKED_DOCS:
        view = _load_doc_view(doc)
        for line, url in _iter_local_urls(view):
            target = _split_link_target(url)
            # 外部链接与协议相对地址不校验本地文件
            if target.is_non_local:
                continue
            # 未知协议由 check_relative_dead_links 统一报「不支持」，此处不重复
            if target.scheme:
                continue
            # 只检查带锚点的链接
            if not target.fragment:
                continue
            # 解析视图按 URL 规范对目标 percent-encode（中文锚点 → %XX 形态），
            # 已在统一入口解码（GitHub 渲染器同语义）
            anchor = target.fragment

            # 同文件锚点：直接校验锚点存在性
            if not target.path:
                if anchor not in doc_anchors.get(doc, frozenset()):
                    errors.append(f"{doc.name}:{line}: 锚点死链 '{url}' (锚点 '{anchor}' 在 {doc.name} 中不存在)")
                continue

            # 跨文件链接：先检查目标文件存在性（spec §11.3 修复锚点逃逸）
            target_path = (doc.parent / target.path).resolve()
            if not target_path.exists():
                errors.append(f"{doc.name}:{line}: 锚点死链 '{url}' (目标文件 '{target_path}' 不存在)")
                continue

            # 文件存在但不在 CHECKED_DOCS 中：跳过锚点校验（避免误报外部文档）
            if target_path not in CHECKED_DOCS:
                continue

            # 文件存在且在 CHECKED_DOCS 中：校验锚点存在性
            if anchor not in doc_anchors.get(target_path, frozenset()):
                errors.append(f"{doc.name}:{line}: 锚点死链 '{url}' (锚点 '{anchor}' 在 {target_path.name} 中不存在)")
    return errors


def check_relative_dead_links() -> list[str]:
    """检查项 6：相对链接死链（不含锚点的相对路径链接；D5 迁移：经统一解析视图判定）。

    扫描 CHECKED_DOCS 中所有 markdown 链接，经统一 URL 入口分离
    scheme/netloc/path/query/fragment 并解码本地 path 后，从 source_doc 所在目录解析，
    目标文件不存在则报错。query 不参与磁盘路径（`./f.md?x=1` 校验 `f.md`）；
    带锚点的链接由 check_anchor_dead_links 处理；未知协议显式报「不支持」而非误报死链。

    另检引用式死链（`[text][label]` label 未定义）：解析视图 unresolved_references
    显式失败（F17：真死链不得漏检、不从全文取样例代替）；围栏/行内代码内的假链接
    由 token 判定天然排除（检视 §6.4 不误报负例）。Q12：HTML ``href`` 经
    ``html_hrefs`` 一并纳入（只静态解析，不执行 HTML），与 Markdown 链接去重。
    """
    errors: list[str] = []
    for doc in CHECKED_DOCS:
        view = _load_doc_view(doc)
        for line, url in _iter_local_urls(view):
            target = _split_link_target(url)
            # 外部链接与协议相对地址不校验本地文件
            if target.is_non_local:
                continue
            # 未知协议：明确不支持，不得拼成磁盘路径误报为死链
            if target.scheme:
                errors.append(
                    f"{doc.name}:{line}: 不支持的链接协议 '{target.scheme}:' '{url}' "
                    f"(仅支持 http/https/mailto 与本地相对路径)"
                )
                continue
            # 只检查不含锚点的相对路径链接（带锚点的由 check_anchor_dead_links 处理）
            if target.fragment:
                continue
            # 纯 query 链接（`?x=1`）不指向文件，无可校验的本地路径
            if not target.path:
                continue
            # 从 source_doc 所在目录解析相对路径
            local_path = (doc.parent / target.path).resolve()
            if not local_path.exists():
                errors.append(f"{doc.name}:{line}: 相对链接死链 '{url}' (目标 '{local_path}' 不存在)")
        for ref in view.unresolved_references:
            errors.append(
                f"{doc.name}:{ref.line}: 引用式死链 '[{ref.text}][{ref.label}]' "
                f"(引用定义 '{ref.label}' 在 {doc.name} 中不存在)"
            )
    return errors


def _count_local_hooks() -> int:
    """计数 .pre-commit-config.yaml 中 local repo 下的 hook 数量。

    采用正则匹配 `^      - id:` 行（6 空格缩进 + dash + id:），
    与现有 verify_versions.py 风格一致，避免引入 yaml 依赖。
    """
    content = PRECOMMIT_PATH.read_text(encoding="utf-8")
    return len(re.findall(r"^ {6}- id: \S+", content, re.MULTILINE))


def check_precommit_hook_count() -> list[str]:
    """检查项 3：文档中 pre-commit hook 数量与配置一致。

    D5 迁移：散文扫描底座改为统一解析视图的非代码块正文行（检视 §5.1 解析边界），
    替代旧全文 finditer（旧实现把命令示例代码块中的数量自述也当正文）。
    """
    errors: list[str] = []
    actual_count = _count_local_hooks()

    prose_re = re.compile(r"(\d+)\s*个\s*pre-commit\s*hook")
    for doc in CHECKED_DOCS:
        view = _load_doc_view(doc)
        for line_no, line in _view_effective_lines(view):
            for m in prose_re.finditer(line):
                declared = int(m.group(1))
                if declared != actual_count:
                    errors.append(
                        f"{doc.name}:{line_no}: 声明 {declared} 个 pre-commit hook，"
                        f"实际 .pre-commit-config.yaml 有 {actual_count} 个"
                    )
    return errors


# 本地 pre-commit hook id：形如反引号包裹的纯小写 kebab（`ruff-check`），
# 排除 `.pre-commit-config.yaml`（含点）、`ci_cd`（含下划线）、`IsolatedAsyncioTestCase`（首字母大写）等非 hook token。
_HOOK_ID_SPAN = re.compile(r"`([a-z][a-z0-9]*(?:-[a-z0-9]+)+)`")


def _local_hook_ids() -> set[str]:
    """提取 .pre-commit-config.yaml 中本地（repo: local）hook 的 id 集合。"""
    content = PRECOMMIT_PATH.read_text(encoding="utf-8")
    return set(re.findall(r"^ {6}- id: (\S+)", content, re.MULTILINE))


def check_precommit_hook_names() -> list[str]:
    """检查项 27：pre-commit hook 名称级一致性（F-09）。

    从 .pre-commit-config.yaml 提取本地 hook id 集合，断言 ci-cd.md「Pre-commit Hooks」节
    以反引号枚举到与配置一致：既有 hook 漏枚举（无遗漏）与文档枚举出配置没有的幽灵 hook
    （子集）双向报错。数量门禁（check_precommit_hook_count）可被「hook 数量见配置文件」的
    指针式写法绕过，此检查改由名称锚定，阻塞枚举漂移。
    """
    errors: list[str] = []
    if not CI_CD_PATH.exists():
        return [f"ci-cd.md 不存在: {CI_CD_PATH}"]
    config_ids = _local_hook_ids()
    doc_content = CI_CD_PATH.read_text(encoding="utf-8")
    # 限定到「### Pre-commit Hooks」节内提取反引号 hook id，避免同文档其他段落
    # 的小写 kebab token（如 `continue-on-error`）被误判为幽灵枚举。
    section = re.search(r"### Pre-commit Hooks(.*?)(?:\n### |\Z)", doc_content, re.DOTALL)
    text = section.group(1) if section else doc_content
    doc_ids = set(_HOOK_ID_SPAN.findall(text))
    for hook_id in sorted(config_ids - doc_ids):
        errors.append(
            f"pre-commit hook 名称一致性: .pre-commit-config.yaml 有本地 hook '{hook_id}' "
            f"未在 ci-cd.md 枚举（无遗漏违规，F-09）"
        )
    for hook_id in sorted(doc_ids - config_ids):
        errors.append(f"pre-commit hook 名称一致性: ci-cd.md 枚举了配置中不存在的 hook '{hook_id}' （幽灵枚举，F-09）")
    return errors


def check_workflow_enum() -> list[str]:
    r"""检查项 28：workflow 枚举无遗漏（F-09）。

    断言 .github/workflows/*.yml 每一文件 base（如 `docs-ci.yml`）都在 ci-cd.md 中出现，
    守护 docs-ci / flet-nightly / sidecar 等流水线因仅在文件系统中存在而未被文档登记
    （CI 前端存在性漂移）。

    D5（F21 rename 新旧路径并集）：补登记幽灵方向——ci-cd.md 中登记为
    `.github/workflows/<name>.yml` 形态的引用，实际文件必须存在；workflow rename 后
    文档残留旧名即报幽灵，使「登记集合 == 实际路径集合」双向一致
    （旧名与新名的引用闭包取并集后仍须各自可达，rename 必须同步清理旧引用）。

    逐文件按文件名断言（F-09 复核修正）：原实现的条件是「文档中存在任意 .yml 引用」，
    未使用循环变量 `wf`，只要 ci-cd.md 提及任一 `.yml` 即对全部 workflow 放行，实为空操作。
    现改为按文件名匹配，并以 `(?<![\w.-])` / `(?![\w.-])` 边界防止 `sidecar.yml` 被
    `pg-sidecar.yml` 之类的长名误命中。
    """
    errors: list[str] = []
    if not WORKFLOWS_DIR.is_dir():
        return [f"workflow 目录不存在: {WORKFLOWS_DIR}"]
    if not CI_CD_PATH.exists():
        return [f"ci-cd.md 不存在: {CI_CD_PATH}"]
    content = CI_CD_PATH.read_text(encoding="utf-8")
    actual_names = {p.name for p in WORKFLOWS_DIR.glob("*.yml") if p.is_file()}
    for wf in sorted(actual_names):
        if not re.search(rf"(?<![\w.-]){re.escape(wf)}(?![\w.-])", content):
            errors.append(f"workflow 枚举无遗漏: .github/workflows/{wf} 未在 ci-cd.md 登记（F-09）")
    # 幽灵方向（D5）：文档登记的 workflows 目录引用必须实际存在（rename 后旧名残留即报）
    workflow_ref_re = re.compile(r"\.github/workflows/([A-Za-z0-9_.-]+\.yml)")
    for ref_name in sorted(set(workflow_ref_re.findall(content))):
        if ref_name not in actual_names:
            errors.append(
                f"workflow 枚举幽灵: ci-cd.md 登记的 .github/workflows/{ref_name} 不存在"
                "（workflow rename 后须同步清理旧路径引用，F-09/D5）"
            )
    return errors


# NOTE(lazy) 三要素检查常量
NOTE_LAZY_PATTERN = re.compile(r"NOTE\(lazy\):")
# 单个 NOTE(lazy) 块向后扫描窗口上限（覆盖单行/多行 # 注释/docstring 多行场景）
# ceiling: 跨 20 行仍无 ceiling:/upgrade: 时认定为缺要素（实际样本最大跨度 7 行）.
# upgrade: 调整 NOTE(lazy) 描述风格或新增跨 20 行的块时复核上限.
NOTE_LAZY_SCAN_WINDOW = 20

# NOTE(lazy) 检查应跳过的目录（第三方代码、构建产物、worktree 副本等）
_NOTE_LAZY_SKIP_DIRS = frozenset(
    {
        "venv",
        ".venv",
        "__pycache__",
        ".git",
        "node_modules",
        ".worktrees",
        ".tmp",
        ".pytest_cache",
        ".ruff_cache",
        "build",
        "dist",
    }
)


def _find_note_lazy_blocks(content: str) -> list[tuple[int, str]]:
    """找到所有 NOTE(lazy) 块的 (起始行号 0-based, 块文本)。

    块边界：从 ``NOTE(lazy):`` 所在行开始，向后扫描最多 NOTE_LAZY_SCAN_WINDOW 行，
    遇到下一个 ``NOTE(lazy):`` 标记时截断（不含该行），避免吞下下一块的 ceiling/upgrade。

    跳过 fenced code block（```...```）内的 NOTE(lazy) 标记，避免代码示例误判。
    """
    lines = content.splitlines()
    in_code_block = False
    note_lazy_line_idxs: list[int] = []
    for i, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        if NOTE_LAZY_PATTERN.search(line):
            note_lazy_line_idxs.append(i)

    blocks: list[tuple[int, str]] = []
    for pos_idx, line_idx in enumerate(note_lazy_line_idxs):
        next_line_idx = note_lazy_line_idxs[pos_idx + 1] if pos_idx + 1 < len(note_lazy_line_idxs) else len(lines)
        block_end = min(line_idx + NOTE_LAZY_SCAN_WINDOW, next_line_idx)
        block_text = "\n".join(lines[line_idx:block_end])
        blocks.append((line_idx, block_text))
    return blocks


def _check_note_lazy_in_text(content: str) -> list[tuple[int, list[str]]]:
    """纯函数：检查给定文本中的 NOTE(lazy) 块，返回 (line_idx 0-based, missing_elements) 列表。

    missing_elements 取值：``"ceiling:"`` / ``"upgrade:"``（或两者）。
    """
    issues: list[tuple[int, list[str]]] = []
    for line_idx, block_text in _find_note_lazy_blocks(content):
        has_ceiling = "ceiling:" in block_text
        has_upgrade = "upgrade:" in block_text
        if not has_ceiling or not has_upgrade:
            missing: list[str] = []
            if not has_ceiling:
                missing.append("ceiling:")
            if not has_upgrade:
                missing.append("upgrade:")
            issues.append((line_idx, missing))
    return issues


def check_note_lazy_format() -> list[str]:
    """检查项 4：NOTE(lazy) 三要素格式检查（CLAUDE.md §3.3 要求）。

    扫描所有 .py 文件（排除第三方/构建产物/worktree 副本）中的 ``NOTE(lazy):`` 标记，
    校验后续块内是否含 ``ceiling:`` 与 ``upgrade:`` 两个关键字。

    支持格式：
    - 单行：所有三要素在 ``NOTE(lazy):`` 同行
    - 多行 # 注释：ceiling/upgrade 在后续 ``#`` 注释行
    - docstring 多行：ceiling/upgrade 在后续 docstring 行

    区分 NOTE(lazy) 与 ``# TODO:``：后者不匹配 ``NOTE\\(lazy\\):`` 正则，自然不被检查。
    """
    errors: list[str] = []
    self_path = Path(__file__).resolve()
    # 显式跳过专门测试 NOTE(lazy) 校验规则的测试文件，防止其单元测试用例中的演示文本被误判
    # （D9 迁移：规则测试自 tests/unit/test_docs_consistency.py 迁至 tests/docs/test_consistency.py）
    test_consistency_path = ROOT / "tests" / "docs" / "test_consistency.py"

    # D5（F17）：扫描根缺失显式失败，不得以空文件集合自然通过（失踪输入空转）
    if not ROOT.is_dir():
        return [f"NOTE(lazy) 扫描根不存在，源码契约检查无法执行: {ROOT}"]

    for p in ROOT.rglob("*.py"):
        rel_path = p.relative_to(ROOT)
        # 排除判断必须基于相对 ROOT 的路径段：开发根自身位于 .worktrees/<name> 时，
        # 绝对路径的每一段都含 .worktrees，会把全部文件误判为 worktree 副本而整体跳过。
        if any(part in _NOTE_LAZY_SKIP_DIRS for part in rel_path.parts):
            continue
        if p in (self_path, test_consistency_path):
            # 跳过脚本自身以及专门的规则测试脚本
            continue
        try:
            content = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line_idx, missing in _check_note_lazy_in_text(content):
            errors.append(f"{rel_path}:{line_idx + 1}: NOTE(lazy) 缺少三要素: {', '.join(missing)}")
    return errors


def _get_flet_locked_versions() -> set[str]:
    """从 pyproject.toml 读取 flet/flet-desktop/flet-charts/flet-code-editor/flet-mcp 锁定版本。

    flet/flet-desktop/flet-charts/flet-code-editor 在 `[project.dependencies]`，
    flet-mcp 在 `[project.optional-dependencies].dev`（开发期 MCP 包，与主包版本对齐）。

    返回版本号集合（五包通常锁定同一版本，如 {"0.86.3"}）。
    """
    with open(PYPROJECT_PATH, "rb") as f:
        cfg = tomllib.load(f)
    versions: set[str] = set()
    # 合并运行时依赖与全部可选依赖组（dev/optional 等），覆盖 flet-mcp 在 dev 中的场景
    deps: list[str] = list(cfg["project"]["dependencies"])
    for extra_group in cfg.get("project", {}).get("optional-dependencies", {}).values():
        deps.extend(extra_group)
    for dep in deps:
        for pkg in _FLET_PACKAGES:
            m = re.match(rf"{re.escape(pkg)}==(\d+\.\d+\.\d+)", dep.strip())
            if m:
                versions.add(m.group(1))
    return versions


def check_flet_version_drift() -> list[str]:
    """检查项 5：Flet 版本漂移检查（CLAUDE.md §3.2 文档 SHALL NOT 硬编码 Flet 补丁版本号）。

    扫描治理文档中「含 Flet 关键词的整行」内的 `\\d+.\\d+.\\d+` 版本号（含可选 `v` 前缀变体，
    如 `v1.2.3`，对抗检视 GDR-06 P1）。
    整行全量拦截消除字距依赖：同一行出现 Flet 关键词即视为 Flet 上下文，任何补丁版本号都报错
    （GOV-08）。`docs/flet/api-verification-template.md` 为 API 核验历史快照（按定义需要
    记录具体版本号），已从 FLET_VERSION_DOCS 范围排除（豁免 GDR-06）。

    报错格式：``{doc.name}:{line_no}: Flet 版本漂移：文档声明 {doc_ver}，pyproject.toml 锁定 {actual_ver}``
    """
    errors: list[str] = []
    locked_versions = _get_flet_locked_versions()
    # 取代表版本（三包通常锁定同一版本）用于报错信息
    actual_ver = next(iter(locked_versions)) if locked_versions else "unknown"

    # GDR-06 P1：`[vV]?` 兼容 "Flet v1.2.3" / "Flet V1.2.3" 形式（`\b` 在 v/V 前，裸 \d+ 或纯小写 v? 漏检）
    version_pattern = re.compile(r"\b[vV]?\d+\.\d+\.\d+\b")
    # Flet 关键词正则：匹配 "Flet" 或 "flet"（word boundary 防止匹配 "fletch" 等）
    flet_keyword_pattern = re.compile(r"\b[Ff]let\b")

    for doc in FLET_VERSION_DOCS:
        content = doc.read_text(encoding="utf-8")
        for line_no, line in enumerate(content.splitlines(), 1):
            if not flet_keyword_pattern.search(line):
                continue
            for v_match in version_pattern.finditer(line):
                doc_ver = v_match.group()
                errors.append(
                    f"{doc.name}:{line_no}: Flet 版本漂移：文档声明 {doc_ver}，pyproject.toml 锁定 {actual_ver}"
                )
    return errors


def check_flet_badge_version() -> list[str]:
    """检查项 22：README UI 徽章中的 Flet 版本声明与 pyproject 锁定主版本对齐（文档复检 H1 根因）。

    README 徽章（https://img.shields.io/badge/...）是当前状态的单点自述，此前无守卫：
    锁定的 flet 升级到 1.0 后徽章仍写 `Flet 0.86.3`（补丁号，主版本 0）不落检。
    规则：提取 `Flet` 之后的版本 token（URL 编码，如 `Flet%200.86.3` / `Flet%20%3E%3D1.0`），
    解码后若是补丁版本 `<major.minor.patch>`（取 major）或主版本 `>=<major>`，其 major 均须等于
    pyproject 锁定 flet 的 major；**README 当前无 Flet 徽章（无 `Flet`+版本 token 行）时静默通过**
    （GOV-09：该检查只在徽章存在时校验，缺失由人工维护，不误报——docstring 与此行为对齐）。
    API 验证记录等历史快照不在此范围，由 check_flet_version_drift 对治理文档另行守护。
    """
    errors: list[str] = []
    locked = _get_flet_locked_versions()
    if not locked:
        return errors
    py_major = next(iter(locked)).split(".")[0]
    # URL 编码还原（`%20` 空格、`%3E%3D` >=）
    import urllib.parse

    content = README_PATH.read_text(encoding="utf-8")
    for line_no, line in enumerate(content.splitlines(), 1):
        m = re.search(r"[Ff]let\s*([0-9%][^\s)\]]*)", line)
        if not m:
            continue
        token = m.group(1)

        raw = urllib.parse.unquote(token)
        raw = raw.strip().strip("()[]")
        # 前缀匹配版本段：徽章版本后常跟颜色后缀（如 `-00d2b4`），故只取语首的
        # 补丁版本 `N.M.P` 或主版本 `>=N`，忽略其后颜色/命名后缀。
        ver = re.match(r"(?:>=?(\d+))|(\d+)\.\d+(?:\.\d+)?", raw)
        if ver is not None:
            declared_major = ver.group(1) or ver.group(2)
        else:
            declared_major = None
        if declared_major is None:
            errors.append(
                f"{README_PATH.name}:{line_no}: Flet 徽章版本无法解析（{token!r}），"
                f"须为 `>=N` 主版本或 `N.M.P` 补丁版本以与 pyproject flet major {py_major} 对齐"
            )
        elif declared_major != py_major:
            errors.append(
                f"{README_PATH.name}:{line_no}: Flet 徽章版本 {raw} 主版本 {declared_major}"
                f" != pyproject 锁定 flet major {py_major}"
            )
    return errors


def _count_exceptions() -> int | None:
    """实计 exceptions.yml 已注册 R1 例外（rule_id == R1）条目数；无法解析返回 None。

    散文守卫匹配的「现存 N 条 *R1* 例外」语义上特指 R1 例外的数量，故只统计
    rule_id == R1 的条目，剔除 R5 等其他规则例外（如 EX-0017/EX-0018），
    避免把非 R1 例外混入 R1 计数造成正文与实计不一致（文档复检 L1）。
    """
    import yaml  # PyYAML 是 transitive 依赖，与 check_exceptions_yaml_consistency 一致延迟 import

    try:
        data = _load_yaml_file(EXCEPTIONS_YAML_PATH)
    except (OSError, yaml.YAMLError):
        return None
    if isinstance(data, dict):
        items = data.get("exceptions")
        if isinstance(items, list):
            return sum(1 for e in items if isinstance(e, dict) and e.get("rule_id") == "R1")
    return None


def check_exception_count_prose() -> list[str]:
    """检查项 23：受检 markdown 中「现存 N 条 R1 例外」式数量自述与 exceptions.yml 实计一致（文档复检 L1 根因）。

    治理清单数量（如 governance-ids.md 的「现存 N 条 R1 例外」）此前为人工自述无守卫：
    新增 EX id 后若遗漏同步 N，会宣称「现存 N 条」却与实际不符。对齐 check_precommit_hook_count
    的散文数量守卫范式。受检范围限 CHECKED_DOCS（markdown），exceptions.yml 以实计为唯一正本。
    D5（F17）：exceptions.yml 缺失/解析失败不再静默空转——必需源缺失显式失败
    （check_exceptions_yaml_consistency 仍负责结构细节，两者可重复报错）。
    """
    errors: list[str] = []
    actual = _count_exceptions()
    if actual is None:
        return [f"exceptions.yml 缺失或无法解析，例外数量守卫无法执行: {EXCEPTIONS_YAML_PATH}"]
    prose_re = re.compile(r"现存\s*(\d+)\s*条\s*R1\s*例外")
    for doc in CHECKED_DOCS:
        try:
            view = _load_doc_view(doc)
        except OSError:
            continue
        for line_no, line in _view_effective_lines(view):
            for m in prose_re.finditer(line):
                declared = int(m.group(1))
                if declared != actual:
                    errors.append(
                        f"{doc.name}:{line_no}: 声明现存 {declared} 条 R1 例外，exceptions.yml 实际注册 {actual} 条"
                    )
    return errors


# =============================================================================
# Flet 入口完整性检查（spec §11.2）
#
# 校验 docs/flet/README.md 覆盖全部 docs/flet/*.md 专题文档（除 README.md 自身），
# 且不引用不存在的专题文件。新增 docs/flet/*.md 未登记到 README 时 fail closed。
# =============================================================================

# markdown 链接提取统一由 docs_markdown 解析视图承担（见 parse_doc_view），
# 不在本模块保留行级链接正则（两类围栏/行内代码边界由 token 判定）。


def check_flet_hub_completeness() -> list[str]:
    """检查项 9：Flet 入口完整性（spec §11.2）。

    校验 docs/flet/README.md 是否覆盖全部 docs/flet/*.md 专题文档：
    1. 枚举 docs/flet/*.md（排除 README.md 自身）。
    2. 检查 README 是否链接每个专题文件（通过文件名在 markdown 链接 url 中出现）。
    3. 检查 README 是否引用不存在的专题文件（防止幽灵链接）。
    4. 文件名大小写必须一致。

    仅检查指向 docs/flet/ 目录内 .md 文件的链接，忽略指向外部目录的链接
    （如 ../../CLAUDE.md、../patterns/mvvm.md 等）。

    返回错误列表（空列表表示通过）。
    """
    errors: list[str] = []

    if not FLET_HUB_PATH.exists():
        errors.append(f"Flet 入口文件不存在: {FLET_HUB_PATH}")
        return errors

    # 枚举 docs/flet/*.md 实际文件（排除 README.md 自身）
    actual_files: set[str] = set()
    for flet_doc in FLET_DOCS_PATHS:
        if flet_doc.name == "README.md":
            continue
        actual_files.add(flet_doc.name)
    # 提取 README 中所有 markdown 链接的 url，筛选指向 docs/flet/ 目录内 .md 文件的链接
    # 链接 url 形态：./xxx.md / xxx.md / ./subdir/xxx.md 等（相对 FLET_HUB_PATH 所在目录）
    # D5 迁移：链接提取经统一解析视图 token 判定，替代旧手写 ``` 状态机 + 行级正则。
    referenced_files: set[str] = set()
    for link in _load_doc_view(FLET_HUB_PATH).links:
        url = link.target.strip()
        # 忽略外部链接
        if url.startswith(("http://", "https://", "mailto:")):
            continue
        # 提取文件名部分（去掉锚点和查询参数）
        url_path = url.split("#", 1)[0].split("?", 1)[0]
        if not url_path:
            continue
        # 解析目标文件路径（相对 FLET_HUB_PATH 所在目录）
        target_path = (FLET_HUB_PATH.parent / url_path).resolve()
        # 只检查解析后仍在 FLET_DOCS_DIR 目录内的链接（排除 ../CLAUDE.md 等外部链接）
        try:
            target_path.relative_to(FLET_DOCS_DIR)
        except ValueError:
            # 目标在 docs/flet/ 目录外，跳过（不属于 Flet 专题文档）
            continue
        url_basename = target_path.name
        if url_basename.endswith(".md") and url_basename != "README.md":
            referenced_files.add(url_basename)

    # 检查 1：README 是否覆盖全部专题文件
    missing_in_readme = actual_files - referenced_files
    for fname in sorted(missing_in_readme):
        errors.append(f"Flet 入口完整性：{FLET_HUB_PATH.name} 未链接专题文档 '{fname}'")

    # 检查 2：README 是否引用不存在的专题文件（幽灵链接）
    phantom_files = referenced_files - actual_files
    for fname in sorted(phantom_files):
        errors.append(f"Flet 入口完整性：{FLET_HUB_PATH.name} 引用了不存在的专题文档 '{fname}'")

    return errors


# redlines.yml 字段完整性校验常量
REDLINE_REQUIRED_FIELDS: frozenset[str] = frozenset(
    {"id", "title", "description", "enforcement", "automation_coverage", "human_review_required", "rule_type"}
)
# automation_coverage 合法值（ADR-0005 N6/N8 一致性校验基础）
AUTOMATION_COVERAGE_VALUES: frozenset[str] = frozenset({"full", "partial", "none"})
# rule_type 合法值（P2-11 规则类型标记）
RULE_TYPE_VALUES: frozenset[str] = frozenset(
    {"INVARIANT", "DEFAULT", "NEW_CODE", "MIGRATION_TARGET", "WORKFLOW", "EXCEPTIONABLE"}
)
# R 编号格式正则: R1 ~ R999。仅验证格式; append-only / 不复用废弃编号为治理语义,
# 由校验 3 的当前连续性检查近似守护 (连续性不能证明历史编号未被复用, F04)
REDLINE_ID_PATTERN = re.compile(r"^R(\d+)$")
# CLAUDE.md §3.1 红线表行匹配: 以 `| R\d+ |` 开头的 markdown 表格行
CLAUDE_REDLINE_TABLE_ROW_PATTERN = re.compile(r"^\|\s*R\d+\s*\|")


def _normalize_for_comparison(text: str) -> str:
    """标准化文本用于 CLAUDE.md 与 YAML 字段语义比较。

    规范化步骤：
    1. 反转义 markdown 表格中的 ``\\|`` 为 ``|``（CLAUDE.md 表格转义管道符）
    2. 移除 markdown 粗体标记 ``**``（CLAUDE.md 标题列使用 ``**title**``）
    3. 移除 markdown 行内代码标记 `` ` ``（CLAUDE.md 描述列使用 `` `code` ``）
    4. 移除两端引号（YAML 字符串可能带 ``"`` 或 ``'``）
    5. strip 首尾空白

    纯函数，便于单元测试。
    """
    # 1. 反转义 markdown 表格转义管道符
    s = text.replace("\\|", "|")
    # 2. 移除粗体标记
    s = s.replace("**", "")
    # 3. 移除行内代码标记
    s = s.replace("`", "")
    # 4. 移除两端引号（循环处理嵌套引号场景，如 "'value'"）
    while len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        s = s[1:-1]
    # 5. strip 首尾空白
    return s.strip()


def _parse_claude_redline_table(claude_content: str) -> tuple[dict[str, dict[str, str]], list[str]]:
    """解析 CLAUDE.md §3.1 红线表，返回 ({id: {title, description, enforcement}}, errors) 二元组。

    表格行格式: ``| R1 | **title** | description | enforcement |``
    列之间用 ``|`` 分隔，描述列可能含转义管道符 ``\\|``（如 R6 的 ``X \\| Y``）。

    解析策略:
    1. 匹配以 ``| R\\d+ |`` 开头的行
    2. 按 ``(?<!\\\\)\\|`` 分割（不分割转义管道符）
    3. 严格预期 6 段（首尾空 + id + title + description + enforcement），畸形行（
       段数不足/含未转义管道符）报错跳过，不静默吞掉（F04：畸形行可被行数校验掩盖）
    4. 重复 id 报错并保留首次出现（F04：dict 覆盖写入会让等行数替换逃逸字段比较）
    5. id 不匹配 ``R\\d+`` 报错（fail-closed，不静默 continue）
    6. 对每个字段做 ``_normalize_for_comparison()`` 标准化

    纯函数，便于单元测试。
    """
    result: dict[str, dict[str, str]] = {}
    errors: list[str] = []
    for line in claude_content.splitlines():
        if not CLAUDE_REDLINE_TABLE_ROW_PATTERN.match(line):
            continue
        # 按非转义管道符分割
        parts = re.split(r"(?<!\\)\|", line)
        if len(parts) != 6:
            errors.append(
                f"CLAUDE.md §3.1 红线表行列数异常 (应为 6 段, 实际 {len(parts)} 段, "
                f"注意描述列内管道符须转义为 \\|): {line[:80]}"
            )
            continue
        # parts[0] 和 parts[-1] 为首尾空串，中间 4 列为 id/title/description/enforcement
        rid = _normalize_for_comparison(parts[1])
        title = _normalize_for_comparison(parts[2])
        description = _normalize_for_comparison(parts[3])
        enforcement = _normalize_for_comparison(parts[4])
        id_match = REDLINE_ID_PATTERN.match(rid)
        if not id_match:
            errors.append(f"CLAUDE.md §3.1 红线表行 id 非法: '{rid}' (应为 R\\d+): {line[:80]}")
            continue
        if rid in result:
            errors.append(f"CLAUDE.md §3.1 红线表 id 重复: {rid} (保留首次出现, 后续重复行忽略; F04)")
            continue
        result[rid] = {
            "title": title,
            "description": description,
            "enforcement": enforcement,
        }
    return result, errors


def check_redlines_yaml_consistency() -> list[str]:
    """检查项 7：redlines.yml 与 CLAUDE.md §3.1 红线表一致性（ADR-0003 决策落地）。

    校验:
    1. redlines.yml 可被安全 loader 解析（重复 mapping 键拒绝）, 顶层为 dict, 含 "redlines" key (list)
    2. 每条红线含 7 字段: id/title/description/enforcement/automation_coverage/human_review_required/rule_type
    3. id 格式为 R\\d+; 当前连续 (R1, R2, ..., R_N, 无缺号/重号/跳号)。
       注: 连续性是 append-only「不复用废弃编号」的机器可验证子集——它只能证明当前
       集合无缺号/重号, 不能证明历史废弃编号未被复用 (历史复用需人工核验 git 历史, F04)
    4. CLAUDE.md §3.1 红线表行数 (以 ``| R\\d+ |`` 开头的行) = yml 条目数
       (行数相等仅是必要条件, 身份一致性由第 7 条的 ID 集合断言守护, F04)
    5. automation_coverage 值校验: 必须为 full/partial/none 之一
    6. automation_coverage 与 human_review_required 一致性:
       automation_coverage != full ⇒ human_review_required == true
       automation_coverage == full ⇒ human_review_required == false
    7. CLAUDE.md §3.1 表格与 YAML 两侧 ID 集合一致 + 字段语义一致: 先断言两侧 id 集合
       双向相等 (等行数替换/漏行不可逃逸, F04), 再对 id/title/description/enforcement 四字段
       做标准化比较（strip 空白、移除两端引号、移除 markdown 标记后比较）

    退出码: 0 通过, 1 失败 (返回非空 errors 列表)。
    """
    errors: list[str] = []

    if not REDLINES_YAML_PATH.exists():
        errors.append(f"redlines.yml 不存在: {REDLINES_YAML_PATH}")
        return errors

    try:
        import yaml  # 延迟 import: PyYAML 是 transitive 依赖, 避免未安装时影响其他检查
    except ImportError:
        errors.append("PyYAML 未安装, 无法解析 redlines.yml (检查 requirements*.txt)")
        return errors

    try:
        data = _load_yaml_file(REDLINES_YAML_PATH)
    except yaml.YAMLError as e:
        errors.append(f"redlines.yml YAML 解析失败: {e}")
        return errors

    if not isinstance(data, dict):
        errors.append(f"redlines.yml 顶层应为 dict, 实际 {type(data).__name__}")
        return errors

    if "redlines" not in data:
        errors.append("redlines.yml 顶层应含 'redlines' key")
        return errors

    redlines = data["redlines"]
    if not isinstance(redlines, list):
        errors.append(f"'redlines' 应为 list, 实际 {type(redlines).__name__}")
        return errors

    # 校验 2: 字段完整性
    for i, entry in enumerate(redlines):
        if not isinstance(entry, dict):
            errors.append(f"redlines[{i}] 应为 dict, 实际 {type(entry).__name__}")
            continue
        missing = REDLINE_REQUIRED_FIELDS - set(entry.keys())
        if missing:
            errors.append(f"redlines[{i}] 缺字段: {sorted(missing)}")

    # 校验 2b: automation_coverage 值校验 + 与 human_review_required 一致性
    for i, entry in enumerate(redlines):
        if not isinstance(entry, dict):
            continue
        automation_coverage = entry.get("automation_coverage")
        if automation_coverage is None:
            continue  # 字段缺失由校验 2 守护
        rid = str(entry.get("id", f"redlines[{i}]"))
        if automation_coverage not in AUTOMATION_COVERAGE_VALUES:
            errors.append(f"{rid}: automation_coverage 值非法: {automation_coverage} (应为 full/partial/none)")
            continue
        human_review = entry.get("human_review_required")
        if human_review is None:
            continue  # 字段缺失由校验 2 守护
        if automation_coverage != "full" and not human_review:
            errors.append(f"{rid}: automation_coverage='{automation_coverage}' 但 human_review_required=false")
        if automation_coverage == "full" and human_review:
            errors.append(f"{rid}: automation_coverage='full' 但 human_review_required=true")

    # 校验 2c: rule_type 值合法性 + EXCEPTIONABLE 与例外注册表联动 (P2-11)
    for i, entry in enumerate(redlines):
        if not isinstance(entry, dict):
            continue
        rule_type = entry.get("rule_type")
        rid = str(entry.get("id", f"redlines[{i}]"))
        if rule_type is None:
            continue  # 字段缺失由校验 2 守护
        if rule_type not in RULE_TYPE_VALUES:
            errors.append(f"{rid}: rule_type 值非法: {rule_type} (应为 {sorted(RULE_TYPE_VALUES)})")

    # EXCEPTIONABLE 联动: 例外注册表中引用的 rule_id 必须为 EXCEPTIONABLE 规则
    exceptionable_ids = {
        str(e.get("id")) for e in redlines if isinstance(e, dict) and e.get("rule_type") == "EXCEPTIONABLE"
    }
    try:
        import yaml  # noqa: F811

        exc_data = _load_yaml_file(EXCEPTIONS_YAML_PATH)
    except (yaml.YAMLError, OSError):
        exc_data = None
    if isinstance(exc_data, dict) and isinstance(exc_data.get("exceptions"), list):
        for entry in exc_data["exceptions"]:
            if not isinstance(entry, dict):
                continue
            rule_id = entry.get("rule_id")
            if rule_id is not None and rule_id not in exceptionable_ids:
                errors.append(f"例外 {entry.get('id')} 引用的 rule_id '{rule_id}' 不是 EXCEPTIONABLE 规则")

    # 校验 3: id 格式 + 连续 append-only
    parsed_nums: list[int] = []
    for i, entry in enumerate(redlines):
        if not isinstance(entry, dict) or "id" not in entry:
            continue
        rid = entry["id"]
        m = REDLINE_ID_PATTERN.match(str(rid))
        if not m:
            errors.append(f"redlines[{i}] id 格式错误: {rid} (应为 R\\d+)")
            continue
        parsed_nums.append(int(m.group(1)))

    # 无重号
    if len(parsed_nums) != len(set(parsed_nums)):
        duplicates = sorted({n for n in parsed_nums if parsed_nums.count(n) > 1})
        errors.append(f"redlines.yml R 编号有重号: {duplicates}")

    # 连续 append-only: 1, 2, ..., N (无缺号/跳号)
    if parsed_nums:
        expected_set = set(range(1, len(parsed_nums) + 1))
        actual_set = set(parsed_nums)
        missing_nums = sorted(expected_set - actual_set)
        extra_nums = sorted(actual_set - expected_set)
        if missing_nums:
            missing_ids = [f"R{n}" for n in missing_nums]
            errors.append(f"redlines.yml R 编号缺号 (append-only 违规): 缺 {missing_ids}")
        if extra_nums:
            extra_ids = [f"R{n}" for n in extra_nums]
            errors.append(f"redlines.yml R 编号超出连续范围: 多 {extra_ids}")

    # 校验 4: CLAUDE.md §3.1 表格行数 = yml 条目数
    # (行数相等仅是必要条件; 身份一致性由校验 5 的 ID 集合断言守护, F04)
    claude_content = CLAUDE_PATH.read_text(encoding="utf-8")
    r_lines = [line for line in claude_content.splitlines() if CLAUDE_REDLINE_TABLE_ROW_PATTERN.match(line)]
    if len(r_lines) != len(redlines):
        errors.append(f"CLAUDE.md §3.1 表格行数 {len(r_lines)} != redlines.yml 条目数 {len(redlines)}")

    # 校验 5: CLAUDE.md §3.1 表格与 YAML 两侧 ID 集合一致 + 字段语义一致
    # 解析 CLAUDE.md 红线表，提取 id/title/description/enforcement 四字段
    # 与 YAML 中对应条目的同名字段做标准化比较（strip 空白、移除两端引号、移除 markdown 标记后比较）
    claude_table, parse_errors = _parse_claude_redline_table(claude_content)
    errors.extend(parse_errors)
    # ID 集合断言 (F04): 仅行数相等不足以证明身份一致——等行数替换 (如以第二条 R23 副本
    # 替换 R24 行) 在旧逻辑下经 dict 覆盖写入 + 逐条目 continue 完全逃逸。
    yaml_ids = {str(entry["id"]) for entry in redlines if isinstance(entry, dict) and "id" in entry}
    claude_ids = set(claude_table)
    only_in_claude = sorted(claude_ids - yaml_ids)
    only_in_yaml = sorted(yaml_ids - claude_ids)
    if only_in_claude:
        errors.append(f"CLAUDE.md §3.1 表含 redlines.yml 中不存在的红线 id: {only_in_claude}")
    if only_in_yaml:
        errors.append(
            f"redlines.yml 存在但 CLAUDE.md §3.1 表缺失的红线 id: {only_in_yaml} (等行数替换/漏行不可逃逸, F04)"
        )
    for entry in redlines:
        if not isinstance(entry, dict):
            continue
        rid = str(entry.get("id", "?"))
        if rid not in claude_table:
            continue  # 两侧 ID 集合不一致已由上方集合断言报告 (F04)
        claude_entry = claude_table[rid]
        for field in ("title", "description", "enforcement"):
            yaml_value = _normalize_for_comparison(str(entry.get(field, "")))
            claude_value = claude_entry[field]
            if yaml_value != claude_value:
                errors.append(f"{rid}: CLAUDE.md 与 redlines.yml 字段 '{field}' 不一致")

    return errors


# 红线总数散文模式：R1 至 Rn，容忍 ~ / - / – / − 分隔符（如 R1~R24 / R1-R24）
REDLINE_RANGE_PATTERN = re.compile(r"R1\s*[~\-–−]\s*R(\d+)")


def check_redline_range_consistency() -> list[str]:
    """检查项 7b：受检文档中「红线总数」散文（R1~Rxx）与 redlines.yml 实际一致。

    背景（DS）：check_redlines_yaml_consistency() 只守卫 redlines.yml ↔ CLAUDE.md §3.1
    红线「表格行」一致，覆盖不到散文式自述「R1~Rxx 总数」。新增红线时若只加表格行、
    遗漏同步诸如「引用 R1~R22 前确认存在」等散文，此守卫会拦截。

    规则：
    - Rmax 取自 redlines.yml 实际最大红线号（其 id 已由 check_redlines_yaml_consistency 保证连续）。
    - 遍历 CHECKED_DOCS，跳过 docs/adr/ 下文档（ADR 为决策时点历史快照，其中 R1~R18 是当时范围，
      由 ADR-0002 Errata 声明以 redlines.yml 为准；其余快照文档经 _build_doc_excludes 排除，不在 CHECKED_DOCS）。
    :return: 错误信息列表。
    """
    errors: list[str] = []
    try:
        import yaml  # PyYAML 是 transitive 依赖，与 check_redlines_yaml_consistency 一致延迟 import

        data = _load_yaml_file(REDLINES_YAML_PATH)
    except (ImportError, OSError, yaml.YAMLError):
        # D5（F17）：必需源缺失/解析失败显式失败，不再静默空转
        # （scope 固定责任下本检查自身必须可达，"由 3b 报告"不能作为跳过依据）
        return [f"redlines.yml 缺失或无法解析，红线总数散文守卫无法执行: {REDLINES_YAML_PATH}"]
    redlines = data.get("redlines") if isinstance(data, dict) else None
    if not isinstance(redlines, list):
        return [f"redlines.yml 结构非法（无 redlines 列表），红线总数散文守卫无法执行: {REDLINES_YAML_PATH}"]
    rmax = max(int(r["id"][1:]) for r in redlines if isinstance(r, dict) and str(r.get("id", "")).startswith("R"))

    for doc in CHECKED_DOCS:
        if ADR_DOCS_DIR in doc.parents:
            continue  # ADR 为决策时点历史快照，含当时红线范围，不入当前总数守卫
        if doc.name == "CHANGELOG.md":
            continue  # release-please 自动生成，历史提交标题含旧红线范围引文（如"R1~R22 同步为 R1~R23"），
            # 与治理 ID 检查对 CHANGELOG.md 的处理一致（见 check_governance_id_references 注释），不入守卫
        content = doc.read_text(encoding="utf-8")
        for m in REDLINE_RANGE_PATTERN.finditer(content):
            declared = int(m.group(1))
            if declared != rmax:
                line_no = content[: m.start()].count("\n") + 1
                errors.append(f"{doc.name}:{line_no}: 声明红线总数 R1~R{declared}，redlines.yml 实际最大为 R{rmax}")
    return errors


def check_contract_count_prose() -> list[str]:
    """检查项 7c：受检文档中 import-linter「N 条契约」散文与 pyproject.toml 实际契约数一致（H6-b）。

    背景：N2（_check_enforcement_invariants）只校验 redlines.yml 的 enforcement 字段；
    ADR-0006 / known-technical-debt.md 等文档中的同型「N 条契约」散文无守护，OSS E4
    重构（6 条手工 forbidden 拆为 1 条 layers + 2 条 forbidden）后即发生数量漂移。

    规则：
    - 契约数取自 pyproject.toml 的 [[tool.importlinter.contracts]] 节数（与 N2 同源）。
    - 遍历 CHECKED_DOCS，跳过 docs/adr/（决策时点历史快照，当前值以 pyproject.toml 为准，
      由 Errata 声明，与 check_redline_range_consistency 的 ADR 豁免同源）与 CHANGELOG.md
      （release-please 自动生成，历史提交标题含旧数量引文）。
    :return: 错误信息列表。
    """
    errors: list[str] = []
    try:
        pyproject_content = PYPROJECT_PATH.read_text(encoding="utf-8")
    except OSError:
        return [f"pyproject.toml 不存在或不可读: {PYPROJECT_PATH}"]
    actual = len(IMPORT_LINTER_CONTRACT_SECTION_PATTERN.findall(pyproject_content))

    for doc in CHECKED_DOCS:
        if ADR_DOCS_DIR in doc.parents:
            continue  # ADR 为决策时点历史快照，数量以 Errata + pyproject.toml 当前值裁决
        if doc.name == "CHANGELOG.md":
            continue  # release-please 自动生成，历史提交标题含当时数量引文
        content = doc.read_text(encoding="utf-8")
        for m in IMPORT_LINTER_CONTRACT_COUNT_PATTERN.finditer(content):
            declared = int(m.group(1))
            if declared != actual:
                line_no = content[: m.start()].count("\n") + 1
                errors.append(
                    f"{doc.name}:{line_no}: 声明 import-linter {declared} 条契约，pyproject.toml 实际 {actual} 条"
                )
    return errors


# =============================================================================
# 3c: enforcement 字段与实际 hook/CI job 映射一致性检查（ADR-0005）
#
# 8 个不变量 N1~N8 守护 enforcement 字段声称的守护机制配置存在且粗粒度可达。
# 核心校验 _check_enforcement_invariants() 为纯函数，接受 redlines 列表与
# EnforcementEnvironment 配置快照，不读文件，便于单元测试构造正例/反例。
# 实际文件读取集中在 _collect_enforcement_environment()。
#
# 已知漏检场景（3c 范围外，由人工评审兜底）：
# - R3 enforcement="pre-commit"（无具体 hook 名）：R3 yml 精确化为独立跟进任务
# - 删除 docs-consistency hook 本身：meta 悎论，守护者无法守护自己
# - R2/R7/R8 特定守护测试用例被删除：3c 根本限制，机器无法校验特定测试存在
# - Hook files 过滤器收窄导致 hook 不触发：属 hook 配置审查范畴
# - CI job if: 条件禁用：属 CI 配置审查范畴
# =============================================================================

# enforcement 字段关键词常量
ENFORCEMENT_KEYWORD_CHECK_REDLINES = "check_redlines.py"
ENFORCEMENT_KEYWORD_IMPORT_LINTER = "import-linter"
ENFORCEMENT_KEYWORD_SECURITY_SCAN = "安全扫描"
ENFORCEMENT_KEYWORD_CI_TEST = "CI-test"
ENFORCEMENT_KEYWORD_HUMAN_REVIEW = (
    "仅人工评审"  # 保留用于 keywords 提取；N6/N8 演进后不再被不变量消费（见 ADR-0005 Errata 2026-08-13）
)
ENFORCEMENT_KEYWORD_PENDING: tuple[str, ...] = ("待实现", "暂缓")  # R16 特例

# ruff 关键词使用 word boundary 匹配，避免误匹配 'scruffian' 等
RUFF_KEYWORD_PATTERN = re.compile(r"\bruff\b", re.IGNORECASE)

# import-linter 契约数量正则（从 enforcement 文本解析期望数量，如 "6 条契约"）
IMPORT_LINTER_CONTRACT_COUNT_PATTERN = re.compile(r"(\d+)\s*条契约")
# pyproject.toml 中 import-linter 契约 section 起始标记
IMPORT_LINTER_CONTRACT_SECTION_PATTERN = re.compile(r"^\[\[tool\.importlinter\.contracts\]\]", re.MULTILINE)

# pytest 命令正则：仅匹配 run: 命令块中以 pytest 开头的命令行
# 语法：行首 + 任意空格 + 可选 'python -m ' / 'python3 -m ' 前缀 + 'pytest' + 空格或行尾
# 避免误匹配 'pip install pytest'（pytest 不在行首）和 'Cache pytest'（非命令文本）
PYTEST_COMMAND_PATTERN = re.compile(
    r"^\s*(?:python[0-9]*\s+-m\s+)?pytest(?:\s|$)",
    re.MULTILINE,
)

# Gitleaks action 名称正则（GitHub Actions workflow 中识别 Gitleaks secret scan）
GITLEAKS_ACTION_PATTERN = re.compile(r"gitleaks/gitleaks-action", re.IGNORECASE)

# CI workflow glob 模式（扫描全部 workflow 文件，GitHub Actions 同时支持 .yml / .yaml）
CI_WORKFLOW_GLOBS: tuple[str, ...] = ("*.yml", "*.yaml")


@dataclass(frozen=True)
class EnforcementEnvironment:
    """3c 不变量校验所需的项目配置快照。

    所有字段在 _collect_enforcement_environment() 中一次性收集，
    _check_enforcement_invariants() 接受此快照后不再读文件系统。
    """

    precommit_content: str
    workflow_contents: tuple[str, ...]
    pyproject_content: str
    check_redlines_script_exists: bool
    gitleaks_config_exists: bool


def _extract_enforcement_keywords(enforcement: str) -> set[str]:
    """从 enforcement 文本中提取守护机制关键词集合。

    纯函数，便于单元测试。

    匹配规则：
    - 中文关键词（安全扫描/仅人工评审/待实现/暂缓）：in 子串匹配
    - 英文关键词 ruff：word boundary 正则匹配
    - 含特殊字符关键词（check_redlines.py/import-linter/CI-test）：in 子串匹配
    """
    keywords: set[str] = set()
    if ENFORCEMENT_KEYWORD_CHECK_REDLINES in enforcement:
        keywords.add(ENFORCEMENT_KEYWORD_CHECK_REDLINES)
    if ENFORCEMENT_KEYWORD_IMPORT_LINTER in enforcement:
        keywords.add(ENFORCEMENT_KEYWORD_IMPORT_LINTER)
    if ENFORCEMENT_KEYWORD_SECURITY_SCAN in enforcement:
        keywords.add(ENFORCEMENT_KEYWORD_SECURITY_SCAN)
    if ENFORCEMENT_KEYWORD_CI_TEST in enforcement:
        keywords.add(ENFORCEMENT_KEYWORD_CI_TEST)
    if ENFORCEMENT_KEYWORD_HUMAN_REVIEW in enforcement:
        keywords.add(ENFORCEMENT_KEYWORD_HUMAN_REVIEW)
    for pending in ENFORCEMENT_KEYWORD_PENDING:
        if pending in enforcement:
            keywords.add(pending)
    if RUFF_KEYWORD_PATTERN.search(enforcement):
        keywords.add("ruff")
    return keywords


def _check_precommit_hook(
    precommit_content: str,
    hook_id: str,
    entry_keyword: str,
) -> bool:
    """检查 pre-commit 内容是否含指定 id 的 local hook，且 entry 字段含 entry_keyword。

    匹配风格与 _count_local_hooks() 一致：`^ {6}- id: <hook_id>` 行（6 空格缩进）。
    """
    # 注意：f-string 中 {6} 会被当作表达式求值，必须用字面 6 空格或 {{6}} 转义。
    # 这里用字面 6 空格，与 _count_local_hooks() 的 r"^ {6}- id: \S+" 风格一致。
    hook_pattern = re.compile(rf"^      - id: {re.escape(hook_id)}\s*$", re.MULTILINE)
    m = hook_pattern.search(precommit_content)
    if not m:
        return False
    # 从 hook 行结束位置扫描到下一个 `- id:` 或文件末尾，提取 hook 块
    start = m.end()
    next_hook = re.search(r"^      - id: \S+", precommit_content[start:], re.MULTILINE)
    end = start + next_hook.start() if next_hook else len(precommit_content)
    hook_block = precommit_content[start:end]
    entry_match = re.search(r"^\s*entry:\s*(.+)$", hook_block, re.MULTILINE)
    if not entry_match:
        return False
    return entry_keyword in entry_match.group(1)


def _extract_workflow_run_blocks(workflow_content: str) -> list[str]:
    """提取 GitHub Actions workflow 中的 run: 命令块（F21 兼容层：仅文本，不含触发器）。

    支持 4 种 YAML 风格：
    1. run: pytest（单行无引号）
    2. run: python -m pytest tests/unit/（单行带参数）
    3. run: | + 多行命令块（块状字面量）
    4. run: >- + 多行折叠块（折叠去尾换行）

    用轻量缩进扫描而非完整 YAML 解析，避免 GitHub Actions 表达式带来的解析兼容成本。
    F21：N5 执行证据判定须用 _extract_run_blocks_with_triggers（触发器感知），
    本函数保留为旧调用方的文本形态兼容层。
    """
    return [block.text for block in _extract_run_blocks_with_triggers(workflow_content)]


# 禁用触发器形态（F21：配置存在不冒充执行——禁用步骤/job 下的 run 块不构成执行证据）：
# - `if: false` / `if: ${{ false }}` / `if: 'false'`（显式永假条件）；
# - `continue-on-error: true`（失败不阻断 → 不构成「必要门真实运行」证据）。
# 复合条件表达式（如 `if: ${{ github.event_name == 'dispatch' }}`）按可达处理，
# 执行必达由真实 CI 运行层证明（粗配置检查只守护机制配置可达，范围见 N5 docstring）。
_DISABLED_IF_RE = re.compile(r"^if:\s*(?:['\"]|\$\{\{)?\s*false\s*(?:['\"]]|\}\})?\s*$", re.IGNORECASE)
_CONTINUE_ON_ERROR_TRUE_RE = re.compile(r"^continue-on-error:\s*true\s*$", re.IGNORECASE)

# N5 执行证据排除形态（F21「测试选择/skip 有负例」）：
# - `--collect-only` / `--co`：仅收集不执行；
# - `|| true` / `|| :` / `; true`：吞失败命令（失败仍绿 ≠ 必要门真实运行）。
_PYTEST_COLLECT_ONLY_RE = re.compile(r"^\s*(?:python[0-9]*\s+-m\s+)?pytest(?=\s|$).*?(?:--collect-only|--co(?:\s|$))")
_PYTEST_SWALLOWED_FAILURE_RE = re.compile(
    r"^\s*(?:python[0-9]*\s+-m\s+)?pytest(?=\s|$).*(?:\|\|\s*(?:true|:)|;\s*true)"
)


@dataclass(frozen=True)
class _RunBlock:
    """workflow run 块及其触发器可达性（F21：enabled=False 的块不冒充执行证据）。"""

    text: str
    enabled: bool


def _extract_run_blocks_with_triggers(workflow_content: str) -> list[_RunBlock]:
    """提取 workflow run: 块并感知其上游触发器（F21）。

    触发器判定（缩进扫描近似）：自 run: 行向上回溯至 `jobs:` 边界，收集路径上全部
    `if:` / `continue-on-error:` 键值行；任一 `if: false` 形态或 `continue-on-error: true`
    即判定该 run 块禁用。复合条件按可达处理（无法可靠判定的不冒充「已禁用」，
    执行必达由真实运行层承担——见模块 F21 范围声明）。
    """
    blocks: list[_RunBlock] = []
    lines = workflow_content.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        # GitHub Actions 中 run: 通常写作 `- run: cmd`，因此正则需允许 `- ` 前缀。
        # run_indent 为 `run:` 关键字所在列（含 `- ` 前缀的总缩进），用于判断块字面量后续行的缩进深度。
        m = re.match(r"^(\s*(?:-\s+)?)run:\s*(.*)$", line)
        if not m:
            i += 1
            continue
        prefix_str, rest = m.group(1), m.group(2)
        run_indent = len(prefix_str)
        # —— 触发器回溯（F21）：从 run: 行向上至 jobs: 边界收集 if:/continue-on-error: ——
        enabled = True
        for back in range(i - 1, -1, -1):
            back_line = lines[back]
            stripped = back_line.strip()
            if not stripped:
                continue
            back_indent = len(back_line) - len(back_line.lstrip())
            if back_indent < run_indent or (back_indent == run_indent and stripped.startswith("- ")):
                # 剥离列表项前缀（`- if: false` 与 `if: false` 同义）
                normalized = stripped[2:].strip() if stripped.startswith("- ") else stripped
                if re.match(r"^jobs:\s*$", normalized):
                    break
                if _CONTINUE_ON_ERROR_TRUE_RE.match(normalized) or _DISABLED_IF_RE.match(normalized):
                    enabled = False
                    break
        if rest in ("|", "|-", "|+", ">", ">-", ">+"):
            # 块状字面量 / 折叠块：收集后续更深层缩进的行
            block_lines: list[str] = []
            i += 1
            while i < len(lines):
                next_line = lines[i]
                if not next_line.strip() or next_line.strip().startswith("#"):
                    block_lines.append(next_line)
                    i += 1
                    continue
                next_indent = len(next_line) - len(next_line.lstrip())
                if next_indent > run_indent:
                    block_lines.append(next_line)
                    i += 1
                else:
                    break
            blocks.append(_RunBlock(text="\n".join(block_lines), enabled=enabled))
        elif rest:
            # 单行命令：rest 即命令
            blocks.append(_RunBlock(text=rest, enabled=enabled))
            i += 1
        else:
            # run: 后为空（罕见），跳过
            i += 1
    return blocks


def _run_block_is_pytest_evidence(block: _RunBlock) -> bool:
    """run 块是否构成 N5 的 pytest 执行证据（F21：可达 + 非收集选择 + 未吞失败）。"""
    if not block.enabled:
        return False
    for line in block.text.splitlines():
        if not PYTEST_COMMAND_PATTERN.search(line):
            continue
        # 测试选择排除：--collect-only / --co 仅收集不执行
        if _PYTEST_COLLECT_ONLY_RE.search(line):
            continue
        # 吞失败排除：|| true / || : / ; true 失败仍绿
        if _PYTEST_SWALLOWED_FAILURE_RE.search(line):
            continue
        return True
    return False


def _check_enforcement_invariants(redlines: list[dict], env: EnforcementEnvironment) -> list[str]:
    """纯函数：对已解析的 redlines 列表与配置快照校验 8 个不变量，返回错误列表。

    不变量清单（v4，8 项；原 N9 在实施后检视中删除——与 N6 触发条件等价仅操作数顺序不同）：
    - N1: enforcement 含 'check_redlines.py' ⇒ redline-check hook 存在 + entry 含 check_redlines.py + 脚本文件存在
    - N2: enforcement 含 'import-linter' ⇒ lint-imports hook 存在 + entry 含 lint-imports + 契约数量一致
    - N3: enforcement 含 'ruff' ⇒ ruff-check hook 存在 + entry 含 ruff
    - N4: enforcement 含 '安全扫描' ⇒ Gitleaks workflow + .gitleaks.toml 同时存在
    - N5: enforcement 含 'CI-test' ⇒ workflow run: 命令块含 pytest 命令
    - N6: automation_coverage != full ⇒ human_review_required == true
    - N7: enforcement 含 '待实现'/'暂缓' ⇒ automation_coverage == none 且 human_review_required == true（R16 特化守护）
    - N8: human_review_required == true ⇒ automation_coverage != full

    N6 + N8 共同构成 `automation_coverage != full ⇔ human_review_required == true` 双向一致性。
    N7 仍然检查 enforcement 文本中的 '待实现'/'暂缓' 关键词，但现在要求 automation_coverage == none
    且 human_review_required == true（与 N8 的 automation_coverage != full 要求一致）。

    使用 .get() 防御性访问 human_review_required / automation_coverage 字段；字段缺失时跳过 N6~N8
    （由 3b 守护字段完整性）。
    """
    errors: list[str] = []
    for entry in redlines:
        if not isinstance(entry, dict):
            continue
        rid = str(entry.get("id", "?"))
        enforcement = str(entry.get("enforcement", ""))
        # human_review_required 可能是 None（字段缺失）/ True / False
        human_review = entry.get("human_review_required")
        keywords = _extract_enforcement_keywords(enforcement)

        # N1: check_redlines.py
        if ENFORCEMENT_KEYWORD_CHECK_REDLINES in keywords:
            if not _check_precommit_hook(env.precommit_content, "redline-check", "check_redlines.py"):
                errors.append(
                    f"{rid}: N1 enforcement 含 'check_redlines.py' 但 redline-check hook 不存在或 entry 不含 check_redlines.py"
                )
            elif not env.check_redlines_script_exists:
                errors.append(f"{rid}: N1 enforcement 含 'check_redlines.py' 但 scripts/check_redlines.py 文件不存在")

        # N2: import-linter
        if ENFORCEMENT_KEYWORD_IMPORT_LINTER in keywords:
            if not _check_precommit_hook(env.precommit_content, "lint-imports", "lint-imports"):
                errors.append(
                    f"{rid}: N2 enforcement 含 'import-linter' 但 lint-imports hook 不存在或 entry 不含 lint-imports"
                )
            else:
                # 契约数量校验（enforcement 含『N 条契约』描述时才校验）
                count_match = IMPORT_LINTER_CONTRACT_COUNT_PATTERN.search(enforcement)
                if count_match:
                    expected = int(count_match.group(1))
                    actual = len(IMPORT_LINTER_CONTRACT_SECTION_PATTERN.findall(env.pyproject_content))
                    if expected != actual:
                        errors.append(f"{rid}: N2 enforcement 声明 {expected} 条契约，pyproject.toml 实际 {actual} 条")

        # N3: ruff（word boundary 匹配）
        if "ruff" in keywords:
            if not _check_precommit_hook(env.precommit_content, "ruff-check", "ruff"):
                errors.append(f"{rid}: N3 enforcement 含 'ruff' 但 ruff-check hook 不存在或 entry 不含 ruff")

        # N4: 安全扫描（R9/R10 enforcement 含「安全扫描」要求 Gitleaks workflow + .gitleaks.toml 同时存在；
        # pip-audit 不作为证据——依赖安全审计 ≠ 密钥/敏感信息泄露扫描）
        if ENFORCEMENT_KEYWORD_SECURITY_SCAN in keywords:
            gitleaks_ok = env.gitleaks_config_exists and any(
                GITLEAKS_ACTION_PATTERN.search(content) for content in env.workflow_contents
            )
            if not gitleaks_ok:
                errors.append(
                    f"{rid}: N4 enforcement 含 '安全扫描' 但未检测到 Gitleaks workflow 与 .gitleaks.toml 同时存在"
                )

        # N5: CI-test（在任一 workflow 的 run: 命令块中检测 pytest 命令）。
        # F21 范围声明：本不变量为**粗配置可达**检查——run 块须触发器可达（非 if:false /
        # continue-on-error:true）、非 --collect-only 测试选择、未 `|| true` 吞失败；
        # 复合条件表达式按可达处理，执行必达由真实 CI 运行层证明，粗配置检查不冒充执行。
        if ENFORCEMENT_KEYWORD_CI_TEST in keywords:
            pytest_ok = any(
                _run_block_is_pytest_evidence(block)
                for content in env.workflow_contents
                for block in _extract_run_blocks_with_triggers(content)
            )
            if not pytest_ok:
                errors.append(
                    f"{rid}: N5 enforcement 含 'CI-test' 但 workflow 中无触发器可达的 pytest 执行命令"
                    "（if:false / continue-on-error / --collect-only / || true 均不构成执行证据，F21）"
                )

        # N6~N8: automation_coverage 与 human_review_required 一致性校验
        # 字段缺失时跳过（由 3b check_redlines_yaml_consistency() 守护字段完整性）
        automation_coverage = entry.get("automation_coverage")
        if human_review is not None and automation_coverage is not None:
            # N6: automation_coverage != full ⇒ human_review_required == true
            if automation_coverage != "full" and not human_review:
                errors.append(f"{rid}: N6 automation_coverage='{automation_coverage}' 但 human_review_required=false")
            # N7: 待实现/暂缓 ⇒ automation_coverage == none 且 human_review_required == true（R16 特化守护）
            if any(p in keywords for p in ENFORCEMENT_KEYWORD_PENDING):
                if automation_coverage != "none" or not human_review:
                    errors.append(
                        f"{rid}: N7 enforcement 含 '待实现/暂缓' 但 automation_coverage!='none' 或 human_review_required!=true"
                    )
            # N8: human_review_required == true ⇒ automation_coverage != full
            if human_review and automation_coverage == "full":
                errors.append(f"{rid}: N8 human_review_required=true 但 automation_coverage='full'")

    return errors


def _collect_enforcement_environment() -> EnforcementEnvironment:
    """读取 .pre-commit-config.yaml、workflow、pyproject.toml 与脚本存在性，生成配置快照。

    异常处理策略（v3 §14.3）：
    - OSError / PermissionError 硬失败：直接抛出，由 main() 传播，脚本以非零退出码退出。
    - 禁止 try/except 吞没 OSError（避免漂移静默漏检）。
    - 所有路径访问必须且仅通过模块级路径常量（PRECOMMIT_PATH / PYPROJECT_PATH /
      CI_WORKFLOW_DIR / CHECK_REDLINES_SCRIPT_PATH / GITLEAKS_CONFIG_PATH），
      确保测试 monkeypatch 生效。
    """
    precommit_content = PRECOMMIT_PATH.read_text(encoding="utf-8")
    pyproject_content = PYPROJECT_PATH.read_text(encoding="utf-8")

    workflow_contents_list: list[str] = []
    for pattern in CI_WORKFLOW_GLOBS:
        for wf_path in CI_WORKFLOW_DIR.glob(pattern):
            workflow_contents_list.append(wf_path.read_text(encoding="utf-8"))
    workflow_contents = tuple(workflow_contents_list)

    return EnforcementEnvironment(
        precommit_content=precommit_content,
        workflow_contents=workflow_contents,
        pyproject_content=pyproject_content,
        check_redlines_script_exists=CHECK_REDLINES_SCRIPT_PATH.exists(),
        gitleaks_config_exists=GITLEAKS_CONFIG_PATH.exists(),
    )


def check_enforcement_mapping() -> list[str]:
    """检查项 8: enforcement 字段与实际 hook/CI job 映射一致性（3c 落地，见 ADR-0005）。

    读取 redlines.yml + .pre-commit-config.yaml + .github/workflows/*.yml/*.yaml + pyproject.toml,
    校验 enforcement 字段中声称的守护机制配置存在且粗粒度可达。

    独立解析 yml，不依赖 check_redlines_yaml_consistency() 的执行顺序。
    yml 解析失败时返回精确错误（允许与 3b 重复报错）。

    异常处理策略：
    - 环境收集失败（PermissionError / OSError）时硬失败：抛异常传播到 main()，
      脚本以非零退出码退出。禁止 try/except 吞没异常（避免漂移静默漏检）。
    - yml 解析失败时返回精确错误列表（与 3b 一致，允许重复报错）。
    - 不变量校验失败时返回错误列表（不抛异常）。
    """
    errors: list[str] = []

    if not REDLINES_YAML_PATH.exists():
        errors.append(f"redlines.yml 不存在: {REDLINES_YAML_PATH}")
        return errors

    try:
        import yaml  # 延迟 import: PyYAML 是 transitive 依赖
    except ImportError:
        errors.append("PyYAML 未安装, 无法解析 redlines.yml (检查 requirements*.txt)")
        return errors

    try:
        data = _load_yaml_file(REDLINES_YAML_PATH)
    except yaml.YAMLError as e:
        errors.append(f"redlines.yml YAML 解析失败: {e}")
        return errors

    if not isinstance(data, dict) or "redlines" not in data:
        errors.append("redlines.yml 顶层应为 dict 且含 'redlines' key")
        return errors

    redlines = data["redlines"]
    if not isinstance(redlines, list):
        errors.append(f"'redlines' 应为 list, 实际 {type(redlines).__name__}")
        return errors

    # 环境收集（硬失败：抛 OSError 传播到 main()）
    env = _collect_enforcement_environment()

    # 不变量校验
    errors.extend(_check_enforcement_invariants(redlines, env))

    return errors


# check_ 函数名正则（识别 enforcement 文本中提及的 check_redlines.py 检查函数名）
CHECK_CALL_NAME_PATTERN = re.compile(r"\b(check_[a-zA-Z0-9_]+)\b")

# check_redlines.py 的检查入口函数：main() 为 ScanInputError 失败关闭包装，
# 检查体保留在 _run_checks()，两者均需扫描以避免包装层造成孤儿登记误报。
_REDLINE_CHECK_ENTRY_FUNCS = ("main", "_run_checks")


def _extract_redline_check_calls(source: str) -> set[str]:
    """AST 提取 check_redlines.py 入口函数（main / _run_checks）中所有 check_*() 调用名。

    纯函数，便于单元测试。找到入口函数后，在其中遍历所有 Call 节点，
    收集 func 为 Name 且以 'check_' 开头的调用名。
    """
    tree = ast.parse(source)
    names: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name not in _REDLINE_CHECK_ENTRY_FUNCS:
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            func = sub.func
            if isinstance(func, ast.Name) and func.id.startswith("check_"):
                names.add(func.id)
    return names


def check_enforcement_reverse_coverage() -> list[str]:
    """检查项: check_redlines.py 实际执行的 check_* 是否全部在 redlines.yml 登记 (DS-11 反向不变量)。

    用 AST 解析 scripts/check_redlines.py 的入口函数（main / _run_checks），提取所有
    check_*() 调用名，断言每个都能在 redlines.yml 某条红线的 `checks:` 字段（或 enforcement
    文本提及）中找到登记。这把 ADR-0005 的单向 enforcement 映射（文档声称的机制是否真实存在）补成双向：
    给 check_redlines.py 新增检查而不登记，即触发一致性失败。

    登记来源（取并集，两者任一命中即视为已登记）：
    - 红线条目新增的 `checks:` 可选字段（list[str]）
    - 红线条目 `enforcement` 文本中的 check_* 函数名（R4/R16/R23 已内联提及）

    第二方向（GATE-03/GOV-11）：`checks:` 字段登记的 check_*（仅此集合，不含 enforcement 文本提取）
    必须实际存在于 check_redlines.py 且被 main() / _run_checks() 调用——yml 声称有守护但函数被删/未执行即孤儿登记报错。

    基于模块级路径常量 REDLINES_YAML_PATH / CHECK_REDLINES_SCRIPT_PATH 读取，便于测试 monkeypatch。
    解析失败时返回精确错误列表（不抛异常）。
    """
    errors: list[str] = []

    if not CHECK_REDLINES_SCRIPT_PATH.exists():
        errors.append(f"check_redlines.py 不存在: {CHECK_REDLINES_SCRIPT_PATH}")
        return errors
    try:
        source = CHECK_REDLINES_SCRIPT_PATH.read_text(encoding="utf-8")
        call_names = _extract_redline_check_calls(source)
    except (OSError, SyntaxError, UnicodeDecodeError) as e:
        errors.append(f"解析 check_redlines.py 失败: {e}")
        return errors

    registered: set[str] = set()
    checks_names: set[str] = set()
    if not REDLINES_YAML_PATH.exists():
        errors.append(f"redlines.yml 不存在: {REDLINES_YAML_PATH}")
        return errors
    try:
        import yaml  # noqa: F811

        data = _load_yaml_file(REDLINES_YAML_PATH)
    except (yaml.YAMLError, OSError) as e:
        errors.append(f"redlines.yml 解析失败: {e}")
        return errors

    if isinstance(data, dict) and isinstance(data.get("redlines"), list):
        for entry in data["redlines"]:
            if not isinstance(entry, dict):
                continue
            checks_field = entry.get("checks")
            if isinstance(checks_field, list):
                for c in checks_field:
                    if isinstance(c, str):
                        checks_names.add(c.strip())
                        registered.add(c.strip())
            enforcement = entry.get("enforcement")
            if isinstance(enforcement, str):
                registered.update(CHECK_CALL_NAME_PATTERN.findall(enforcement))

    missing = sorted(call_names - registered)
    if missing:
        errors.append(
            "check_redlines.py 实际执行但未在 redlines.yml 登记的检查: "
            + ", ".join(missing)
            + "（需在某条红线的 checks: 字段补登记，DS-11 反向不变量）"
        )
    # GATE-03/GOV-11 第二方向：yml checks 登记的 check_* 必须存在于脚本且被 main()/_run_checks() 调用（无孤儿登记）
    orphan = sorted(checks_names - call_names)
    if orphan:
        errors.append(
            "redlines.yml checks 登记但 check_redlines.py main()/_run_checks() 未执行的检查: "
            + ", ".join(orphan)
            + "（需补齐实现；确属『计划中』的守护函数须显式声明，不得只登记不实现）"
        )
    return errors


# 例外注册表必填字段 (P1-01: 集中例外治理, 见 docs/governance/exceptions.yml)
# validity_criteria (F-05): 可执行判据——供 AI 判定"例外是否仍应存在"的正向检查条件。
EXCEPTION_REQUIRED_FIELDS: frozenset[str] = frozenset(
    {"id", "rule_id", "paths", "reason", "owner", "approved_by", "verification", "validity_criteria"}
)
# expires_at 与 removal_trigger 二选一必填
EXCEPTION_EXPIRY_FIELDS: frozenset[str] = frozenset({"expires_at", "removal_trigger"})
# 字段全集封闭：未登记字段一律拒绝（拼写错误的字段名不得充当豁免依据）
EXCEPTION_ALLOWED_FIELDS: frozenset[str] = EXCEPTION_REQUIRED_FIELDS | EXCEPTION_EXPIRY_FIELDS
# 自由文本字段须为非空白字符串；owner/approved_by 只校验身份字段非空，批准真实性仍人工核验
EXCEPTION_TEXT_FIELDS: tuple[str, ...] = (
    "reason",
    "owner",
    "approved_by",
    "verification",
    "validity_criteria",
)
EXCEPTION_ID_PATTERN = re.compile(r"^EX-\d{4}$")


def check_exceptions_yaml_consistency() -> list[str]:
    """例外注册表一致性检查 (P1-01)。

    校验 docs/governance/exceptions.yml：
    1. 可被安全 loader 解析（重复 mapping 键拒绝）, 顶层为 dict, 含 "exceptions" key (list)。
    2. 每条例外必填字段齐全 (id/rule_id/paths/reason/owner/approved_by/verification/validity_criteria)，
       且字段值严格校验：文本字段为非空字符串；id 须为 EX-XXXX；rule_id 须为非空字符串。
    3. 字段全集封闭：出现未登记字段即报错。
    4. expires_at 与 removal_trigger 二选一必填（日期合法性与到期判断由
       check_exceptions_effectiveness() 负责，本函数不重复）。
    5. id 唯一且格式为 EX-XXXX。
    6. rule_id 必须存在于 docs/governance/redlines.yml。
    7. paths 必须为非空 list，每项为仓库相对、真实存在且不指向仓库根的路径（空范围不构成全局豁免）。
    8. owner/approved_by 仅校验身份字段非空；批准真实性仍由人工核验，本函数不自动化。
    """
    errors: list[str] = []

    if not EXCEPTIONS_YAML_PATH.exists():
        errors.append(f"exceptions.yml 不存在: {EXCEPTIONS_YAML_PATH}")
        return errors

    try:
        import yaml  # 延迟 import: PyYAML 是 transitive 依赖

        data = _load_yaml_file(EXCEPTIONS_YAML_PATH)
    except yaml.YAMLError as e:
        errors.append(f"exceptions.yml YAML 解析失败: {e}")
        return errors

    if not isinstance(data, dict) or "exceptions" not in data:
        errors.append("exceptions.yml 顶层应为 dict 且含 'exceptions' key")
        return errors

    exceptions = data["exceptions"]
    if not isinstance(exceptions, list):
        errors.append(f"'exceptions' 应为 list, 实际 {type(exceptions).__name__}")
        return errors

    # 收集 redlines.yml 中已注册的 rule_id (用于校验 rule_id 存在性)
    try:
        redlines_data = _load_yaml_file(REDLINES_YAML_PATH)
    except yaml.YAMLError:
        redlines_data = None
    registered_rule_ids: set[str] = set()
    if isinstance(redlines_data, dict) and isinstance(redlines_data.get("redlines"), list):
        registered_rule_ids = {
            str(entry.get("id")) for entry in redlines_data["redlines"] if isinstance(entry, dict) and entry.get("id")
        }

    seen_ids: set[str] = set()
    root_resolved = ROOT.resolve()
    for idx, entry in enumerate(exceptions, 1):
        if not isinstance(entry, dict):
            errors.append(f"exceptions[{idx}] 应为 dict, 实际 {type(entry).__name__}")
            continue

        # 未知字段：拼错的字段名不得充当豁免依据
        unknown_fields = sorted(set(entry.keys()) - EXCEPTION_ALLOWED_FIELDS)
        if unknown_fields:
            errors.append(f"exceptions[{idx}] 含未知字段: {unknown_fields}")

        # 必填字段
        missing = EXCEPTION_REQUIRED_FIELDS - entry.keys()
        if missing:
            errors.append(f"exceptions[{idx}] 缺少必填字段: {sorted(missing)}")
        # 二选一字段
        if not (EXCEPTION_EXPIRY_FIELDS & entry.keys()):
            errors.append(f"exceptions[{idx}] 缺少 expires_at 或 removal_trigger (二选一必填)")

        # 自由文本字段：类型与非空（空串/纯空白/null/非字符串均拒绝；
        # owner/approved_by 只核身份字段非空，批准真实性仍由人工核验）
        for field in EXCEPTION_TEXT_FIELDS:
            if field in entry:
                value = entry[field]
                if not isinstance(value, str) or not value.strip():
                    errors.append(f"exceptions[{idx}] {field} 应为非空字符串, 实际 {value!r}")

        # id 唯一性与格式
        if "id" in entry:
            exc_id = entry["id"]
            if not isinstance(exc_id, str) or not EXCEPTION_ID_PATTERN.match(exc_id):
                errors.append(f"exceptions[{idx}] id 格式应为 EX-XXXX, 实际 {exc_id!r}")
            elif exc_id in seen_ids:
                errors.append(f"exceptions[{idx}] id 重复: {exc_id}")
            else:
                seen_ids.add(exc_id)

        # rule_id 形态与存在性
        if "rule_id" in entry:
            rule_id = entry["rule_id"]
            if not isinstance(rule_id, str) or not rule_id.strip():
                errors.append(f"exceptions[{idx}] rule_id 应为非空字符串, 实际 {rule_id!r}")
            elif registered_rule_ids and rule_id not in registered_rule_ids:
                errors.append(f"exceptions[{idx}] rule_id '{rule_id}' 不存在于 redlines.yml")

        # paths 范围：非空 list、仓库相对、仓库内真实存在且不指向仓库根
        # （空范围不得解释为全局豁免）
        if "paths" in entry:
            paths = entry["paths"]
            if not isinstance(paths, list) or not paths:
                errors.append(f"exceptions[{idx}] paths 应为非空 list, 实际 {paths!r}")
            else:
                for p in paths:
                    if not isinstance(p, str) or not p.strip():
                        errors.append(f"exceptions[{idx}] paths 元素应为非空字符串, 实际 {p!r}")
                        continue
                    if Path(p).is_absolute():
                        errors.append(f"exceptions[{idx}] paths 须为仓库相对路径: {p!r}")
                        continue
                    try:
                        resolved = (ROOT / p).resolve()
                    except (OSError, RuntimeError, ValueError):
                        errors.append(f"exceptions[{idx}] paths 元素不是合法路径: {p!r}")
                        continue
                    if not resolved.is_relative_to(root_resolved):
                        errors.append(f"exceptions[{idx}] paths 不得指向仓库之外: {p!r}")
                    elif resolved == root_resolved:
                        errors.append(f"exceptions[{idx}] paths 不得指向仓库根（空范围不构成全局豁免）: {p!r}")
                    elif not resolved.exists():
                        errors.append(f"exceptions[{idx}] 路径不存在: {p}")

    # GATE-02: R1 例外条目数 == pyproject.toml "R1: utils must not import business layers" 契约 ignore_imports 条数（GDR-01 条数唯一事实源，
    # 防 exceptions.yml 自己文件里的头注释漂移）。
    try:
        import tomllib

        with open(PYPROJECT_PATH, "rb") as f:
            proj = tomllib.load(f)
        ignore_count: int | None = None
        for contract in proj.get("tool", {}).get("importlinter", {}).get("contracts", []):
            if str(contract.get("name", "")).startswith("R1: utils"):
                ignores = contract.get("ignore_imports")
                if isinstance(ignores, list):
                    ignore_count = len(ignores)
        r1_exceptions = sum(1 for e in exceptions if isinstance(e, dict) and e.get("rule_id") == "R1")
        if ignore_count is not None and r1_exceptions != ignore_count:
            errors.append(
                f"exceptions.yml R1 例外条目数 {r1_exceptions} != pyproject.toml 'R1: utils must not import business layers' 契约 ignore_imports 条数 {ignore_count}"
            )
    except (OSError, tomllib.TOMLDecodeError):
        pass  # pyproject 解析失败由其他检查报告

    # GATE-04: "R1: utils must not import business layers" 契约 ignore_imports ↔ exceptions.yml EX 交叉回指（GDR-01）
    # pyproject.toml 中 `# EX-XXXX` 注释回指的 EX 集合必须与 exceptions.yml 的 R1 例外 id 集合一致
    # （防 GATE-01 型漂移：yml 自建注释与 pyproject 回指分叉时自动拦截）。
    try:
        pyproject_text = PYPROJECT_PATH.read_text(encoding="utf-8")
        referenced_ex = set(re.findall(r"EX-\d{4}", pyproject_text))
        r1_ids = {str(e.get("id")) for e in exceptions if isinstance(e, dict) and e.get("rule_id") == "R1"}
        if referenced_ex and referenced_ex != r1_ids:
            errors.append(
                "pyproject.toml 「R1: utils must not import business layers」契约 EX 回指与 exceptions.yml R1 例外不一致："
                f"pyproject 引用但 yml 缺失 {sorted(referenced_ex - r1_ids)}；"
                f"yml 有但 pyproject 未回指 {sorted(r1_ids - referenced_ex)}"
            )
    except OSError:
        pass  # pyproject 读取失败由其他检查报告

    return errors


# 反向一致性检查 (P1-04)：技术债表中豁免 EXCEPTIONABLE 红线的条目必须已在 exceptions.yml 登记。
# 检视报告建议：「扫描 known-technical-debt.md 中出现的 R\d+ 引用，若上下文含豁免性措辞而该条目未在
# exceptions.yml 登记则报错」，消除 P1-01 立项要治理的红线豁免漂移（前期只消除了 R1 那一半）。
# 为避免误报（债表大量条目含「保持现状 / 合理降级」但多数仅描述现状或推迟优化，并未豁免红线），
# 本检查做三重收敛：① 只针对 rule_type == EXCEPTIONABLE 的红线（当前 R1 / R5）；
# ② 仅当行内出现「豁免意图词」才视为豁免声明；③ 债目录带稳定行 ID（第一列 `P<级别>-...`，级别 P2/P3 泛化）；
# DS-03 起，裸级别 `**P<级别>**` 且含豁免意图的行也报错（防静默绕过例外注册入口）。
# 「推迟优化 / 已落地现状」等非豁免词不触发，故不误报（如 P3-CON04 / P3-M9-EmbeddedPg-TimeoutExpired）。
_DEBT_EXEMPTION_INTENT_WORDS = ("保持现状", "合理设计", "不适用 R", "严格按 R", "豁免")
_DEBT_ROW_ID_PATTERN = re.compile(r"^\|\s*\*\*\s*(P[0-3]-[A-Za-z0-9-]+)\s*\*\*")
# DS-03：债目录裸级别行的行首形如 `| **P<级别>** |`（无稳定 ID）。该 pattern 用于识别
# 「有稳定 ID 的债目录行（应含 `**P<级别>-xxx**`）却被写成裸级别」的行，以便无 ID 即报错。
_DEBT_BARE_LEVEL_ROW_PATTERN = re.compile(r"^\|\s*\*\*\s*P[0-3](?![A-Za-z0-9-])\s*\*\*")
_DEBT_REDLINE_REF_PATTERN = re.compile(r"\bR(\d+)\b")


def check_exceptions_reverse_coverage() -> list[str]:
    """反向一致性检查 (P1-04)：技术债表中豁免 EXCEPTIONABLE 红线的条目必须已登记例外。

    通过检查：确保任何「在技术债表中声明豁免某条 EXCEPTIONABLE 红线（如 R5）」的条目，
    都已在 docs/governance/exceptions.yml 中以 rule_id 对应登记（reason 回指该条目标识），
    否则报错——从机制上消除红线豁免绕过例外唯一注册入口的漂移。
    误报防护见函数上方注释，具体豁免清单登记见 EX-0017/EX-0018（R5）。
    """
    errors: list[str] = []

    # D5（F17）：必需源缺失显式失败，不再静默空转（scope 固定责任下本检查自身必须可达）
    missing_sources = [
        str(path) for path in (REDLINES_YAML_PATH, EXCEPTIONS_YAML_PATH, KNOWN_TECHNICAL_DEBT_PATH) if not path.exists()
    ]
    if missing_sources:
        return [f"反向覆盖检查必需源缺失: {', '.join(missing_sources)}"]

    import yaml  # 延迟 import: PyYAML 是 transitive 依赖

    try:
        redlines_data = _load_yaml_file(REDLINES_YAML_PATH)
        exc_data = _load_yaml_file(EXCEPTIONS_YAML_PATH)
    except yaml.YAMLError as exc:
        return [f"反向覆盖检查必需源解析失败: {exc}"]

    # 1. EXCEPTIONABLE 红线 id 集合
    exceptable_ids: set[str] = set()
    if isinstance(redlines_data, dict) and isinstance(redlines_data.get("redlines"), list):
        for entry in redlines_data["redlines"]:
            if isinstance(entry, dict) and entry.get("rule_type") == "EXCEPTIONABLE" and entry.get("id"):
                exceptable_ids.add(str(entry["id"]))

    # 2. exceptions.yml 已登记：rule_id -> reason 聚合文本集合（用于「reason 回指条目」判定）
    registered: dict[str, list[str]] = {}
    if isinstance(exc_data, dict) and isinstance(exc_data.get("exceptions"), list):
        for entry in exc_data["exceptions"]:
            if not isinstance(entry, dict):
                continue
            rule_id = entry.get("rule_id")
            reason = entry.get("reason")
            if isinstance(rule_id, str) and isinstance(reason, str):
                registered.setdefault(rule_id, []).append(reason)

    # 仅当存在待守护的 EXCEPTIONABLE 红线且已有登记时才需要校验
    if not exceptable_ids:
        return errors

    # 3. 扫描技术债表表格行，校验豁免登记
    for line in KNOWN_TECHNICAL_DEBT_PATH.read_text(encoding="utf-8").splitlines():
        row_id_match = _DEBT_ROW_ID_PATTERN.match(line)
        if not row_id_match:
            # DS-03：债目录若写成裸级别（`| **P<级别>** |` 无稳定 ID）且含豁免意图，
            # 会被「未匹配即跳过」静默漏检——新增无 ID 债目并声明豁免 EXCEPTIONABLE
            # 红线（R1/R5）即可绕过例外唯一注册入口，违反 P1-01 立项意图。
            if _DEBT_BARE_LEVEL_ROW_PATTERN.match(line) and any(word in line for word in _DEBT_EXEMPTION_INTENT_WORDS):
                errors.append(
                    f"known-technical-debt.md 债目录表格行声明了豁免意图措辞"
                    f"（{'/'.join(_DEBT_EXEMPTION_INTENT_WORDS)}），但行首仅用裸级别（如 **P2** /**P3**）而无稳定 ID"
                    f"（应含 **P<级别>-xxx**）。豁免 EXCEPTIONABLE 红线的债目录必须带稳定 ID，以防绕过"
                    f"例外唯一注册入口：{line.strip()[:120]}"
                )
            continue  # 非表格行、无豁免意图或无稳定 ID 的行，跳过
        row_id = row_id_match.group(1)
        if not any(word in line for word in _DEBT_EXEMPTION_INTENT_WORDS):
            continue  # 无豁免意图（描述现状/推迟优化），不视为红线豁免
        # 行内引用的 EXCEPTIONABLE 红线
        exempted_ids = {f"R{rid}" for rid in _DEBT_REDLINE_REF_PATTERN.findall(line) if f"R{rid}" in exceptable_ids}
        for rid in sorted(exempted_ids):
            if rid not in registered:
                errors.append(
                    f"known-technical-debt.md 条目 {row_id} 声明豁免 EXCEPTIONABLE 红线 {rid}（含豁免意图措辞），"
                    f"但 exceptions.yml 未登记任何 rule_id={rid} 的例外。请在 exceptions.yml 补录该豁免，"
                    f"或用不含豁免意图的措辞（推迟优化）描述。"
                )
                continue
            if not any(row_id in reason for reason in registered[rid]):
                errors.append(
                    f"known-technical-debt.md 条目 {row_id} 声明的 {rid} 豁免，exceptions.yml 中 rule_id={rid} "
                    f"的例外（{', '.join(registered[rid])[:80]}…）均未在 reason 中回指条目 {row_id}。"
                    f"请将条目 {row_id} 补记入对应例外的 reason，或在 exceptions.yml 新增该豁免。"
                )

    return errors


def check_exceptions_effectiveness(*, today: date | None = None) -> list[str]:
    """例外有效期与移除条件有效性检查（L10 生产集成：例外不得自动续效）。

    逐条机判 docs/governance/exceptions.yml：
    1. 声明 expires_at 者须为非空字符串且为合法 ISO 日期；过期（expires_at < 判定日）
       即报错——须移除该例外或重新批准续期，不得自动续效；
    2. 声明 removal_trigger 者须为非空白字符串。
    expires_at 与 removal_trigger 两者皆缺由 check_exceptions_yaml_consistency() 的
    二选一必填检查负责，本函数不重复报同一问题。

    边界：removal_trigger 是否已实际满足属人工语义判定，机器不判定（checker 只校验
    expires_at 日期合法性与字段完备性）；逐条人工判定节律与处置见
    docs/guides/documentation-maintenance.md §9。判定日经关键字参数注入以便测试确定性。
    """
    errors: list[str] = []
    judge_day = today if today is not None else date.today()

    if not EXCEPTIONS_YAML_PATH.exists():
        errors.append(f"exceptions.yml 不存在: {EXCEPTIONS_YAML_PATH}")
        return errors

    try:
        import yaml  # 延迟 import: PyYAML 是 transitive 依赖

        data = _load_yaml_file(EXCEPTIONS_YAML_PATH)
    except yaml.YAMLError as e:
        errors.append(f"exceptions.yml YAML 解析失败: {e}")
        return errors

    if not isinstance(data, dict) or not isinstance(data.get("exceptions"), list):
        errors.append("exceptions.yml 顶层应为 dict 且含 'exceptions' list（例外有效期检查无法执行）")
        return errors

    for idx, entry in enumerate(data["exceptions"], 1):
        if not isinstance(entry, dict):
            errors.append(f"exceptions[{idx}] 应为 dict, 实际 {type(entry).__name__}")
            continue

        if "expires_at" in entry:
            expires_raw = entry.get("expires_at")
            if not isinstance(expires_raw, str) or not expires_raw.strip():
                errors.append(f"exceptions[{idx}] expires_at 应为非空字符串, 实际 {expires_raw!r}")
            else:
                try:
                    expires_on = date.fromisoformat(expires_raw.strip())
                except ValueError:
                    errors.append(f"exceptions[{idx}] expires_at 非法日期: {expires_raw!r}（须为 YYYY-MM-DD）")
                else:
                    if expires_on < judge_day:
                        errors.append(
                            f"exceptions[{idx}] 例外已过期（expires_at={expires_raw} < 判定日 "
                            f"{judge_day.isoformat()}）：须移除该例外或重新批准续期，不得自动续效"
                        )

        if "removal_trigger" in entry:
            trigger_raw = entry.get("removal_trigger")
            if not isinstance(trigger_raw, str) or not trigger_raw.strip():
                errors.append(f"exceptions[{idx}] removal_trigger 应为非空白字符串, 实际 {trigger_raw!r}")

    return errors


def check_canonical_topics_consistency() -> list[str]:
    """主题 → canonical 正本映射一致性检查 (P2-12)。

    校验 docs/governance/canonical-topics.yml：
    1. 可被安全 loader 解析（重复 mapping 键拒绝）, 顶层为 dict, 含 "topics" key (非空 list)。
    2. 每个主题必填 id/title/canonical, 且三者均为非空字符串（null/空串/纯空白拒绝）。
    3. id 唯一。
    4. canonical 路径在仓库中真实存在。
    5. workflow 路径（若存在）在仓库中真实存在。
    6. section（若存在）在 canonical 文档内存在同名标题（M4）：章节改名/删除会静默断路由，
       故以 `_heading_matches_section` 复用书名号引用的标题归一化逻辑（含「：」前缀与英文括注）。
    """
    errors: list[str] = []

    if not CANONICAL_TOPICS_YAML_PATH.exists():
        errors.append(f"canonical-topics.yml 不存在: {CANONICAL_TOPICS_YAML_PATH}")
        return errors

    try:
        import yaml  # 延迟 import: PyYAML 是 transitive 依赖

        data = _load_yaml_file(CANONICAL_TOPICS_YAML_PATH)
    except yaml.YAMLError as e:
        errors.append(f"canonical-topics.yml YAML 解析失败: {e}")
        return errors

    if not isinstance(data, dict) or "topics" not in data:
        errors.append("canonical-topics.yml 顶层应为 dict 且含 'topics' key")
        return errors

    topics = data["topics"]
    if not isinstance(topics, list):
        errors.append(f"'topics' 应为 list, 实际 {type(topics).__name__}")
        return errors
    if not topics:
        errors.append("'topics' 应为非空 list（不得静默当空集合）")
        return errors

    seen_ids: set[str] = set()
    for idx, entry in enumerate(topics, 1):
        if not isinstance(entry, dict):
            errors.append(f"topics[{idx}] 应为 dict, 实际 {type(entry).__name__}")
            continue

        # 必填字段
        missing = {"id", "title", "canonical"} - entry.keys()
        if missing:
            errors.append(f"topics[{idx}] 缺少必填字段: {sorted(missing)}")

        # 必填值形态：id/title/canonical 须为非空字符串（null/空串/纯空白/非字符串均拒绝）
        for field in ("id", "title", "canonical"):
            if field not in entry:
                continue
            value = entry[field]
            if not isinstance(value, str) or not value.strip():
                errors.append(f"topics[{idx}] {field} 须为非空字符串, 实际 {value!r}")

        # id 唯一性
        topic_id = entry.get("id")
        if isinstance(topic_id, str) and topic_id.strip():
            if topic_id in seen_ids:
                errors.append(f"topics[{idx}] id 重复: {topic_id}")
            else:
                seen_ids.add(topic_id)

        # canonical 路径存在性
        canonical = entry.get("canonical")
        canonical_path: Path | None = None
        if isinstance(canonical, str) and canonical.strip():
            canonical_path = ROOT / canonical
            if not canonical_path.exists():
                errors.append(f"topics[{idx}] canonical 路径不存在: {canonical}")
        elif canonical is not None and not isinstance(canonical, str):
            errors.append(f"topics[{idx}] canonical 应为 str, 实际 {type(canonical).__name__}")

        # workflow 路径存在性（可选）
        workflow = entry.get("workflow")
        if isinstance(workflow, str):
            if not workflow.strip():
                errors.append(f"topics[{idx}] workflow 须为非空字符串, 实际 {workflow!r}")
            elif not (ROOT / workflow).exists():
                errors.append(f"topics[{idx}] workflow 路径不存在: {workflow}")
        elif workflow is not None:
            errors.append(f"topics[{idx}] workflow 应为 str, 实际 {type(workflow).__name__}")

        # section 存在性（可选）：canonical 文档内必须存在同名标题，否则章节改名静默断路由（M4）
        section = entry.get("section")
        if isinstance(section, str):
            # 仅当 canonical 为真实文件时才读取；缺失/非文件已由上方存在性断言或受检范围门禁兜底
            if canonical_path is not None and canonical_path.is_file():
                if not _heading_matches_section(
                    _extract_heading_texts(canonical_path.read_text(encoding="utf-8")), section
                ):
                    errors.append(
                        f"topics[{idx}] section 章节不存在: '{section}'（canonical {canonical} 内无同名标题，"
                        f"章节改名将静默断路由，请同步 canonical-topics.yml）"
                    )
        elif section is not None:
            errors.append(f"topics[{idx}] section 应为 str, 实际 {type(section).__name__}")

    return errors


def _render_agents_invariant_lines() -> list[str]:
    """从 redlines.yml 渲染 AGENTS.md 最小安全集生成区块内容（不含包裹标记）。

    取 `rule_type: INVARIANT` 的红线（按 yml 顺序）+ 追加 R18（WORKFLOW，影响工作区整洁）。
    行格式 `- R<id>：<title> — <description>`：把判定条件并入跨工具入口，使不自动加载
    CLAUDE.md 的工具也能拿到可执行的最小安全集（GOV-01）。INVARIANT 与 R18 条目在
    redlines.yml 均有 description 字段（缺字段即刻 KeyError 暴露，不做静默回退）。
    """
    data = _load_yaml_file(REDLINES_YAML_PATH)
    redlines = data["redlines"]
    lines: list[str] = []
    for entry in redlines:
        rule_type = entry.get("rule_type")
        if rule_type != "INVARIANT":
            continue
        lines.append(f"- {entry['id']}：{entry['title']} — {entry['description']}")
    # R18 为 WORKFLOW 但影响工作区整洁，显式追加为区块末项
    for entry in redlines:
        if entry.get("id") == "R18":
            lines.append(f"- {entry['id']}：{entry['title']} — {entry['description']}")
            break
    return lines


def _render_claude_executive_block() -> list[str]:
    """从 redlines.yml 渲染 CLAUDE.md 顶部「本次会话必须遵守」摘要生成区块行（不含包裹标记）。

    与 _render_agents_invariant_lines() 同源，均以 redlines.yml 为唯一事实源，按 rule_type 分组
    全量渲染 INVARIANT（不可豁免安全不变量）与 EXCEPTIONABLE（可豁免）红线，并追加 R18
    （工作区整洁）。修复手工摘要仅列 R5 可豁免而漏 R1（EXCEPTIONABLE，例外 16 条）导致的
    「第一屏」失真（F-04，机制推广 DOC-08）。
    """
    data = _load_yaml_file(REDLINES_YAML_PATH)
    redlines = data["redlines"]

    def _join(rule_type: str, sep: str) -> str:
        return sep.join(f"{entry['id']} {entry['title']}" for entry in redlines if entry.get("rule_type") == rule_type)

    r18 = next(entry for entry in redlines if entry.get("id") == "R18")
    return [
        f"> - **不可豁免安全不变量（INVARIANT，先读后写）**：{_join('INVARIANT', ' · ')}",
        f"> - **可豁免（EXCEPTIONABLE，经 exceptions.yml 例外注册豁免）**：{_join('EXCEPTIONABLE', ' / ')}",
        f"> - **工作区整洁**：R18 {r18['title']}（跨多文件任务须 git worktree 隔离）",
    ]


def _check_agents_declaration(content: str) -> list[str]:
    """校验 AGENTS.md 最小安全集区块前的声明句是否披露组成规则（含 R18）。

    生成区块内容本身由 _render_agents_invariant_lines + check_agents_md_sync 守护，
    但区块外的声明句（自然语言，AGENTS.md 中为普通段落，非引用块）可能与之脱节。
    本函数取 start_tag 之前**最后一段连续正文**（跨空行分隔，兼容普通段落与 `>` 引用块），
    断言其同时含 `INVARIANT` 与 `R18` 两个关键词（fail-closed：start_tag 前无正文段
    或 start_tag 缺失时显式报错，不静默跳过）。
    """
    start_tag = "<!-- generated:redlines-invariant -->"
    start = content.find(start_tag)
    if start == -1:
        return ["AGENTS.md 缺少生成区块标记（start_tag 缺失），无法核实区块前声明句是否披露组成规则"]
    lines = content[:start].splitlines()
    # 跳过尾随空行，定位最后一段正文的首行边界
    i = len(lines) - 1
    while i >= 0 and not lines[i].strip():
        i -= 1
    if i < 0:
        return ["AGENTS.md 最小安全集区块前缺少声明句（无正文段落），无法核实其披露组成规则"]
    paragraph: list[str] = []
    while i >= 0 and lines[i].strip():
        paragraph.append(lines[i])
        i -= 1
    merged = " ".join(reversed(paragraph))
    errors: list[str] = []
    for keyword in ("INVARIANT", "R18"):
        if keyword not in merged:
            errors.append(
                f"AGENTS.md 声明句未披露区块包含 {keyword}（区块组成 = INVARIANT 全量 + R18），"
                "请与 check_agents_md_sync 组成规则保持同步，勿使声明句与生成区块脱节"
            )
    return errors


def _generated_block_sync(
    content: str,
    start_tag: str,
    expected: list[str],
    mismatch_msg: str,
    missing_msg: str,
) -> list[str]:
    """比对文档中生成区块内容是否等于预期渲染结果（DOC-08，F-04 推广到 CLAUDE.md）。

    定位 start_tag 与 _GENERATED_END_TAG 之间内容，整段 strip 后按行与 expected 比对。
    AGENTS.md 最小安全集与 CLAUDE.md 顶部摘要两个生成区块共用此同一比对机制，避免分叉。
    """
    start = content.find(start_tag)
    # 从 start_tag 之后查找结束标记：同一文档可含多个生成区块（如 AGENTS.md 的红线最小安全集
    # 区块 + 最小验证命令区块，M2），取全文第一个结束标记会误判为「缺少标记」
    end = content.find(_GENERATED_END_TAG, start + len(start_tag))
    if start == -1 or end == -1 or end <= start:
        return [missing_msg]
    block = content[start + len(start_tag) : end].strip().splitlines()
    if block != expected:
        return [mismatch_msg]
    return []


def check_agents_md_sync() -> list[str]:
    """校验 AGENTS.md 生成区块与 redlines.yml 一致性（DOC-08/DOC-13）。

    AGENTS.md 的 `<!-- generated:redlines-invariant -->` 与 `<!-- /generated -->` 之间内容
    必须等于由 redlines.yml 渲染的结果（见 _render_agents_invariant_lines），从机制上消除多源漂移；
    同时校验区块前声明句披露组成规则（见 _check_agents_declaration）。
    """
    import yaml  # 延迟 import: PyYAML 是 transitive 依赖, 仅用于解析失败报告

    errors: list[str] = []
    if not AGENTS_PATH.exists():
        return [f"AGENTS.md 不存在: {AGENTS_PATH}"]
    content = AGENTS_PATH.read_text(encoding="utf-8")
    start_tag = "<!-- generated:redlines-invariant -->"
    try:
        rendered = _render_agents_invariant_lines()
    except yaml.YAMLError as exc:
        return [f"redlines.yml YAML 解析失败: {exc}"]
    errors.extend(
        _generated_block_sync(
            content,
            start_tag,
            rendered,
            "AGENTS.md 生成区块与 redlines.yml 不一致（INVARIANT 红线 + R18）。"
            "请改正本 redlines.yml 后同步 AGENTS.md，勿手工修改生成区块。",
            f"AGENTS.md 缺少生成区块标记（{start_tag} / {_GENERATED_END_TAG}）",
        )
    )
    errors.extend(_check_agents_declaration(content))
    return errors


# M2（文档体系检视）：AGENTS.md 此前全文无任何命令——只加载它的工具链（Codex CLI 等）改完
# 代码不知道跑什么验证，而「变更类型 → 最小验证子集」恰是 AI 交付质量的关键约束（CONTRIBUTING.md
# canonical_for 含「最小命令入口」）。命令正本为 CONTRIBUTING.md「常用开发与测试命令」。
# F02：渲染源由此前的脚本内 _MIN_VERIFY_COMMANDS 常量改为正本受控块（<!-- generated:min-verify-commands -->，
# 见 CONTRIBUTING.md「常用开发与测试命令」节首）——常量与正本是两个独立维护源，参数/顺序/增删变化时
# 镜像仍由常量决定，且旧校验对正本仅做子串包含检查、无法捕获有序性，存在独立维护源漂移。
# 现由 _parse_min_verify_command_block() 从受控块解析完整有序命令列表（fail-closed），
# check_agents_md_min_verify_commands() 经 _generated_block_sync 对 AGENTS.md 镜像做逐行精确比较，
# 不再对正本做子串检查（与 redlines.yml → AGENTS.md 红线区块同机制）。
_MIN_VERIFY_START_TAG = "<!-- generated:min-verify-commands -->"
# 正本受控块 id（与 docs_generated 注册表一致）：块区间经共享块扫描器取得，
# 不再全文 find——后者会被前置/后置围栏样例中的同名标记诱导（Q07）。
_MIN_VERIFY_BLOCK_ID = "min-verify-commands"
# 受控块两条 bullet 的固定标签前缀（受控契约：标签改写/增删 bullet 即视为正本形态漂移，fail-closed）。
_MIN_VERIFY_GATE_LABEL = "- **变更相关门禁**"
_MIN_VERIFY_DOC_LABEL = "- **仅 Markdown / 治理文档改动**"


def _min_verify_block_text(content: str) -> tuple[str, list[str]]:
    """取 CONTRIBUTING.md 最小验证命令受控块的**已验证块区间**文本（Q07）。

    直接消费 ``docs_generated.scan_blocks()`` 的块契约：围栏/缩进代码块内的同名标记
    只是示例文本，不构成现行块；不再用全文 ``find`` 定位，避免被前置/后置样例诱导。
    同时保留 F02 反例防护（Q08 收窄）：受控块结束后、同一小节（至下一个二级标题或
    文末）内仅识别与受控块标签同前缀的 bullet（真正的命令声明），防止新增命令绕过
    受控块被静默丢弃；普通说明列表项属于正文，不误判。代码块内的样例文本一并排除。
    返回 (块内容文本, errors)：失败时文本为空且 errors 非空。
    """
    try:
        blocks = docs_generated.scan_blocks(content, "markdown")
    except docs_generated.DocsGeneratedError as exc:
        return "", [f"CONTRIBUTING.md 最小验证命令受控块结构非法: {exc}"]
    span = blocks.get(_MIN_VERIFY_BLOCK_ID)
    if span is None:
        return "", [
            f"CONTRIBUTING.md 缺少最小验证命令受控块标记（{_MIN_VERIFY_START_TAG}），"
            "无法解析 AGENTS.md 镜像的渲染源（正本受控块为唯一渲染源，F02）"
        ]
    # 块结束后同节内容：边界与代码块行由共享解析视图给出（围栏内的伪标题/伪命令声明
    # 只是示例文本），不重新在全文搜索标记。
    view = docs_markdown.parse_text(content)
    code_lines = view.code_line_numbers()
    next_h2 = next((h.line for h in view.headings if h.level == 2 and h.line > span.end_line), None)
    lines = content.splitlines()
    scan_end = next_h2 - 1 if next_h2 is not None else len(lines)
    duplicate_declarations = [
        line
        for lineno, line in enumerate(lines, start=1)
        if span.end_line < lineno <= scan_end
        and lineno not in code_lines
        and line.startswith((_MIN_VERIFY_GATE_LABEL, _MIN_VERIFY_DOC_LABEL))
    ]
    if duplicate_declarations:
        return "", [
            "CONTRIBUTING.md 最小验证命令受控块后同节内含重复命令声明"
            "（命令声明只能写入受控块内，防止被静默丢弃，F02）: " + " / ".join(duplicate_declarations)
        ]
    return "\n".join(span.content_lines) + ("\n" if span.content_lines else ""), []


def _parse_min_verify_command_block(block_text: str) -> tuple[list[str], list[str], list[str]]:
    """解析最小验证命令受控块的已验证区间文本（M2/F02，Q07）。

    ``block_text`` 为 ``_min_verify_block_text()`` 取得的块内容（或 docs_generated 以
    ``author_payload="block"`` 校验后传入），不含包裹标记；本函数不再从全文定位块，
    避免围栏样例中的同名标记冒充作者源。受控块恰两条 bullet：「变更相关门禁」
    （` → ` 链）与「仅 Markdown / 治理文档改动」（` + ` 链）。命令取各 bullet 首个
    「：」之后的行内代码段（标签散文中的代码引用如 `.github/workflows/ci_cd.yml` 位于
    「：」之前，不参与解析）。
    返回 (gate_commands, doc_commands, errors)：解析失败时 errors 非空且命令列表为空——
    含无法识别的行/标签 bullet 缺失或多条/缺「：」/无命令/链内重复命令均显式报错，
    不静默跳过（fail-closed）。
    """
    errors: list[str] = []
    body_lines = [line for line in block_text.strip().splitlines() if line.strip()]
    unknown_lines = [
        line for line in body_lines if not line.startswith((_MIN_VERIFY_GATE_LABEL, _MIN_VERIFY_DOC_LABEL))
    ]
    if unknown_lines:
        errors.append(
            "CONTRIBUTING.md 最小验证命令受控块含无法识别的行"
            "（受控块仅允许「变更相关门禁」与「仅 Markdown / 治理文档改动」两条 bullet，F02）: "
            + " / ".join(unknown_lines)
        )
    gate_commands: list[str] = []
    doc_commands: list[str] = []
    for label, target in ((_MIN_VERIFY_GATE_LABEL, gate_commands), (_MIN_VERIFY_DOC_LABEL, doc_commands)):
        matched = [line for line in body_lines if line.startswith(label)]
        if not matched:
            errors.append(f"CONTRIBUTING.md 最小验证命令受控块缺少「{label}」bullet")
            continue
        if len(matched) > 1:
            errors.append(
                f"CONTRIBUTING.md 最小验证命令受控块「{label}」bullet 出现 {len(matched)} 条（应恰 1 条，F02）"
            )
            continue
        line = matched[0]
        _, sep, commands_part = line.partition("：")
        if not sep:
            errors.append(f"CONTRIBUTING.md 最小验证命令受控块 bullet 缺少「：」分隔: {line}")
            continue
        commands = [cmd.strip() for cmd in re.findall(r"`([^`]+)`", commands_part)]
        if not commands or any(not cmd for cmd in commands):
            errors.append(
                f"CONTRIBUTING.md 最小验证命令受控块「{label}」未解析到非空命令"
                "（命令须为「：」后的行内代码段列表，F02）"
            )
            continue
        duplicates = sorted({cmd for cmd in commands if commands.count(cmd) > 1})
        if duplicates:
            errors.append(
                f"CONTRIBUTING.md 最小验证命令受控块「{label}」存在重复命令 {duplicates}"
                "（命令列表须唯一，F02 反例防护）"
            )
            continue
        target.extend(commands)
    if errors:
        return [], [], errors
    return gate_commands, doc_commands, []


def _render_agents_min_verify_lines(gate_commands: list[str], doc_commands: list[str]) -> list[str]:
    """据正本受控块解析出的完整有序命令列表渲染 AGENTS.md「最小验证命令」生成区块内容（不含包裹标记，M2/F02）。"""
    chain = " → ".join(f"`{c}`" for c in gate_commands)
    doc_chain = " + ".join(f"`{c}`" for c in doc_commands)
    return [
        f"- **变更相关门禁**（提交/PR 前，顺序与 `.github/workflows/ci_cd.yml` 一致）：{chain}",
        "- **最小验证子集**（按变更范围裁剪，勿全量跑）：见 [CONTRIBUTING.md](./CONTRIBUTING.md#变更类型--最小验证子集)",
        f"- **仅 Markdown / 治理文档改动**：{doc_chain}",
        "- **不得声称未运行项已通过**；无法运行的验证需说明原因",
    ]


def check_agents_md_min_verify_commands() -> list[str]:
    """校验 AGENTS.md「最小验证命令」生成区块与正本受控块一致（M2/F02）。

    渲染正本为 CONTRIBUTING.md「常用开发与测试命令」的受控块（唯一渲染源）：
    1. `_parse_min_verify_command_block()` 解析受控块得到完整有序命令列表（fail-closed）；
    2. 据此渲染 AGENTS.md 期望区块，经 `_generated_block_sync()` 与 AGENTS.md 现状逐行精确比较
       （取代旧「每条命令 `cmd not in contributing` 子串包含检查」——子串检查无法捕获顺序与整块漂移）。
    """
    errors: list[str] = []
    if not AGENTS_PATH.exists():
        return [f"AGENTS.md 不存在: {AGENTS_PATH}"]
    try:
        contributing = CONTRIBUTING_PATH.read_text(encoding="utf-8")
    except OSError:
        return [f"CONTRIBUTING.md 不存在或不可读: {CONTRIBUTING_PATH}"]
    block_text, block_errors = _min_verify_block_text(contributing)
    if block_errors:
        return block_errors
    gate_commands, doc_commands, parse_errors = _parse_min_verify_command_block(block_text)
    if parse_errors:
        return parse_errors
    content = AGENTS_PATH.read_text(encoding="utf-8")
    errors.extend(
        _generated_block_sync(
            content,
            _MIN_VERIFY_START_TAG,
            _render_agents_min_verify_lines(gate_commands, doc_commands),
            "AGENTS.md 最小验证命令区块与 CONTRIBUTING.md 受控块渲染结果不一致（M2/F02）。"
            "请改正本 CONTRIBUTING.md「常用开发与测试命令」受控块后按渲染逻辑同步 AGENTS.md，勿手工修改生成区块。",
            f"AGENTS.md 缺少最小验证命令生成区块标记（{_MIN_VERIFY_START_TAG} / {_GENERATED_END_TAG}）",
        )
    )
    return errors


def check_claude_executive_sync() -> list[str]:
    """校验 CLAUDE.md 顶部「本次会话必须遵守」摘要生成区块与 redlines.yml 一致性（F-04）。

    与 check_agents_md_sync 同机制：CLAUDE.md 的 `<!-- generated:claude-executive -->` 与
    `<!-- /generated -->` 之间内容须等于 redlines.yml 渲染结果（见 _render_claude_executive_block）。
    """
    import yaml  # 延迟 import: PyYAML 是 transitive 依赖, 仅用于解析失败报告

    content = CLAUDE_PATH.read_text(encoding="utf-8")
    start_tag = "<!-- generated:claude-executive -->"
    try:
        rendered = _render_claude_executive_block()
    except yaml.YAMLError as exc:
        return [f"redlines.yml YAML 解析失败: {exc}"]
    return _generated_block_sync(
        content,
        start_tag,
        rendered,
        "CLAUDE.md 顶部摘要生成区块与 redlines.yml 不一致（INVARIANT + EXCEPTIONABLE + R18）。"
        "请改正本 redlines.yml 后同步生成区块，勿手工修改。",
        f"CLAUDE.md 缺少顶部摘要生成区块标记（{start_tag} / {_GENERATED_END_TAG}）",
    )


# H2（AI 文档操作系统检视）：需人工评审的红线（automation_coverage != full）此前只有「尤须 AI 自查」
# 这一态度式要求——让被约束者自评、且无可勾选判据，等于无约束。redlines.yml 新增 `self_check` 字段承载
# **可执行自查判据**，下列渲染器把带判据的红线渲染为 CLAUDE.md §3.1 生成区块（自查清单），复用既有
# _generated_block_sync 机制（与 AGENTS.md 最小安全集、CLAUDE.md 顶部摘要同源），不引入新范式。
# 清单口径为「已声明 self_check 的红线」（当前 R5 / R17 / R21，含 none 与仅报告模式的 partial），
# 不按 automation_coverage 分类过滤——避免 R21 由 none 升为 partial 时清单与口径失配。
_SELF_CHECK_START_TAG = "<!-- generated:redlines-self-check -->"


def _render_claude_self_check_lines() -> list[str]:
    """从 redlines.yml 渲染 CLAUDE.md「人工评审红线可执行自查清单」生成区块行（H2）。

    取声明 `self_check`（非空 list[str]）的红线，按 yml 顺序每条红线一行：
    `> - **R<id> <title>**：<判据1>；<判据2>`，判据以「；」连接，逐条可在交付报告中勾选回答。
    未声明 self_check 的红线不入清单（R18 有独立执行决策树），首行显式说明其去向，避免
    「清单不完整」的误读。字段缺失即刻跳过而非静默补空（缺字段由本检查的形态校验守护）。
    """
    data = _load_yaml_file(REDLINES_YAML_PATH)
    lines: list[str] = []
    ids: list[str] = []
    for entry in data["redlines"]:
        criteria = entry.get("self_check")
        if not isinstance(criteria, list) or not criteria:
            continue
        ids.append(str(entry["id"]))
        lines.append(f"> - **{entry['id']} {entry['title']}**：{'；'.join(criteria)}")
    header = (
        "> **人工评审红线可执行自查清单**（判据正本为 `redlines.yml` 的 `self_check` 字段："
        f"{' / '.join(ids)}；逐条回答后再交付；R18 有独立执行决策树，见下方）："
    )
    return [header, *lines]


def _check_self_check_field_shape() -> list[str]:
    """校验 redlines.yml 各条 `self_check` 字段的形态：声明即须为非空字符串列表。

    防止用空判据「登记了但不可执行」把自查清单变成形式合规（H2 的根因是判据不可勾选）。
    """
    import yaml  # 延迟 import: 与 _render_claude_self_check_lines 一致

    errors: list[str] = []
    if not REDLINES_YAML_PATH.exists():
        return [f"redlines.yml 不存在: {REDLINES_YAML_PATH}"]
    try:
        data = _load_yaml_file(REDLINES_YAML_PATH)
    except yaml.YAMLError as e:
        return [f"redlines.yml YAML 解析失败: {e}"]
    if not isinstance(data, dict) or not isinstance(data.get("redlines"), list):
        return ["redlines.yml 顶层应为 dict 且含 'redlines' 列表（self_check 形态校验前置条件）"]
    for entry in data["redlines"]:
        if not isinstance(entry, dict) or "self_check" not in entry:
            continue
        rid = str(entry.get("id", "?"))
        value = entry["self_check"]
        if not isinstance(value, list) or not value:
            errors.append(f"{rid}: self_check 须为非空列表（可执行自查判据），实际 {value!r}")
            continue
        if not all(isinstance(c, str) and c.strip() for c in value):
            errors.append(f"{rid}: self_check 每项须为非空字符串（可执行自查判据），实际 {value!r}")
    return errors


def check_claude_self_check_sync() -> list[str]:
    """校验 CLAUDE.md「人工评审红线可执行自查清单」生成区块与 redlines.yml 一致（H2）。

    1. `self_check` 字段形态校验（见 _check_self_check_field_shape）——先做，redlines.yml
       缺失/不可解析时在此 fail-closed 返回，避免随后渲染抛出未捕获异常；
    2. 区块内容须等于 _render_claude_self_check_lines() 渲染结果（防手工改块与漂移）。
    """
    errors = _check_self_check_field_shape()
    if errors:
        return errors
    content = CLAUDE_PATH.read_text(encoding="utf-8")
    errors.extend(
        _generated_block_sync(
            content,
            _SELF_CHECK_START_TAG,
            _render_claude_self_check_lines(),
            "CLAUDE.md 人工评审红线自查清单区块与 redlines.yml 渲染结果不一致。"
            "请改正本 redlines.yml 的 self_check 字段后同步生成区块，勿手工修改。",
            f"CLAUDE.md 缺少人工评审红线自查清单生成区块标记（{_SELF_CHECK_START_TAG} / {_GENERATED_END_TAG}）",
        )
    )
    return errors


# --- DOC-01: 规则集元数据一致性（入口 ruleset_version 派生自日志顶行；受影响对象 last_reviewed 复核门）---
# 元数据格式（P2-07 统一格式）：
#   `> - ruleset_version: 1.3.0（...）`  与  `> - last_reviewed: 2026-09-03`
_RULESET_VERSION_PATTERN = re.compile(r"ruleset_version[：:]\s*([0-9]+\.[0-9]+\.[0-9]+)")
_LAST_REVIEWED_PATTERN = re.compile(r"last_reviewed[：:]\s*([0-9]{4}-[0-9]{2}-[0-9]{2})")


def _extract_metadata_versions(content: str) -> tuple[str | None, str | None]:
    """从 markdown 元数据块提取 (ruleset_version, last_reviewed)，缺失返回 None。"""
    m = _RULESET_VERSION_PATTERN.search(content)
    d = _LAST_REVIEWED_PATTERN.search(content)
    return (m.group(1) if m else None, d.group(1) if d else None)


@dataclass(frozen=True)
class _RulesetChangelogTopEntry:
    """ruleset-changelog.md「变更记录」表顶行（ruleset_version 的唯一作者记录）。

    `affected_text` 为第 4 列「受影响对象」原文（数据行须恰为 4 列，故该列必然存在）；
    显式空值（`—` 等）由 `_parse_affected_objects` 归一为空元组。
    """

    version: str
    date_text: str
    affected_text: str


# 复核门可守护的对象：仅这三份入口文档承载 last_reviewed 元数据。
_RULESET_REVIEW_GATED_DOCS: tuple[str, ...] = ("CLAUDE.md", "CONTRIBUTING.md", "AGENTS.md")
# 「受影响对象」列的空值标记（显式声明本轮不影响任何入口文档 / 历史行未登记）。
_AFFECTED_NONE_MARKERS = frozenset({"-", "—", "–", "无", "不适用"})
# 「变更记录」表数据行列数（ruleset_version | 变更日期 | 变更摘要 | 受影响对象）。
_RULESET_CHANGELOG_ROW_COLUMNS = 4


def _extract_changelog_top_entry() -> _RulesetChangelogTopEntry | None:
    """从 ruleset-changelog.md「变更记录」表首条数据行提取顶行记录（DS-05/DS-10）。

    表头 `| ruleset_version | 变更日期 | 变更摘要 | 受影响对象 |`，首条数据行如
    `| 1.6.0 | 2026-09-14 | ... | CLAUDE.md、AGENTS.md |`。文件缺失、未找到数据行、
    或首列不是 x.y.z 时返回 None（调用方 fail-closed 报错）；日期合法性由调用方校验。
    标题与代码块边界经 docs_markdown 解析视图判定：围栏内的伪标题/伪表格不得冒充日志结构。
    每条数据行须恰为 4 列：任一行列数不符（如两行粘连为一行）即整表按结构损坏处理、
    返回 None，不按位置猜列——否则错行会以合法外观冒充顶行版本作者（DS-10）。
    """
    if not RULESET_CHANGELOG_PATH.exists():
        return None
    view = docs_markdown.load_document_view(RULESET_CHANGELOG_PATH)
    heading_index: int | None = None
    for idx, heading in enumerate(view.headings):
        if heading.text.strip() == "变更记录" and heading.level == 2:
            heading_index = idx
            break
    if heading_index is None:
        return None
    section_end = len(view.source) + 1
    for nxt in view.headings[heading_index + 1 :]:
        if nxt.level <= 2:
            section_end = nxt.line
            break
    code_lines = view.code_line_numbers()
    top_entry: _RulesetChangelogTopEntry | None = None
    for lineno in range(view.headings[heading_index].end_line + 1, section_end):
        if lineno in code_lines:
            continue  # 代码块内的伪表格不算变更记录
        stripped = view.source[lineno - 1].strip()
        if not stripped.startswith("|"):
            continue
        if re.fullmatch(r"\|[\s\-:]+\|", stripped):
            continue  # 表格分隔行（|---|）
        cols = [c.strip() for c in stripped.strip("|").split("|")]
        if not cols or cols[0] in {"", "ruleset_version"}:
            continue  # 表头或空行
        if len(cols) != _RULESET_CHANGELOG_ROW_COLUMNS:
            return None  # 任一行结构损坏（如两行粘连）→ fail-closed，不得按位置猜列
        if top_entry is None and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", cols[0]):
            top_entry = _RulesetChangelogTopEntry(
                version=cols[0],
                date_text=cols[1],
                affected_text=cols[3],
            )
    return top_entry


def _extract_changelog_top_date() -> date | None:
    """提取顶行变更日期（DS-05）；记录缺失或日期非法时返回 None（调用方 fail-closed）。"""
    entry = _extract_changelog_top_entry()
    if entry is None:
        return None
    try:
        return date.fromisoformat(entry.date_text)
    except ValueError:
        return None


def _parse_affected_objects(cell: str) -> tuple[str, ...]:
    """解析顶行「受影响对象」列；显式空值（`—` 等）归一为空元组。"""
    tokens = [token.strip() for token in re.split(r"[,，、]", cell) if token.strip()]
    if all(token in _AFFECTED_NONE_MARKERS for token in tokens):
        return ()
    return tuple(tokens)


def check_ruleset_metadata_consistency() -> list[str]:
    """检查项 12：入口文档规则集元数据一致性（DOC-01/DOC-13/DS-05）。

    ruleset_version 的唯一作者是 ruleset-changelog.md「变更记录」表顶行（其派生视图
    由 check_ruleset_changelog_version 校验）；本检查守护 last_reviewed：

    1. 三份文件均有 last_reviewed，且值为合法日期（AGENTS 为跨工具入口）。
    2. 复核门只作用于顶行「受影响对象」列出的文档：其 last_reviewed 不得早于顶行
       变更日期（受影响对象确须复核）。未列出的文档保留真实复核日期，不因日志递增
       或其他入口文档更新而被迫同步（日期表达真实复核事件，不设跨文件无条件下限）。
    3. 顶行数据行结构不合法（列数不为 4）、列入未受守护的对象或日期非法时一律 fail-closed。
    """
    errors: list[str] = []
    claude_ver, claude_reviewed = _extract_metadata_versions(CLAUDE_PATH.read_text(encoding="utf-8"))
    contributing_ver, contributing_reviewed = _extract_metadata_versions(CONTRIBUTING_PATH.read_text(encoding="utf-8"))
    # AGENTS.md 为跨工具入口：纳入 ruleset_version 与 last_reviewed 双重同步（DS-05）。存在性由
    # check_agents_md_sync fail-closed 守护，故此处不存在时跳过 ruleset 校验。
    agents_ver: str | None = None
    agents_reviewed: str | None = None
    if AGENTS_PATH.exists():
        agents_ver, agents_reviewed = _extract_metadata_versions(AGENTS_PATH.read_text(encoding="utf-8"))

    if claude_ver is None:
        errors.append("CLAUDE.md 缺少 ruleset_version 元数据字段")
    if contributing_ver is None:
        errors.append("CONTRIBUTING.md 缺少 ruleset_version 元数据字段")
    if agents_ver is None:
        errors.append("AGENTS.md 缺少 ruleset_version 元数据字段")
    if claude_ver is not None and contributing_ver is not None and claude_ver != contributing_ver:
        errors.append(
            f"ruleset_version 漂移: CLAUDE.md={claude_ver} != CONTRIBUTING.md={contributing_ver} "
            "(入口为规则集日志的派生视图，须与 ruleset-changelog 顶行版本一致)"
        )
    if claude_ver is not None and agents_ver is not None and claude_ver != agents_ver:
        errors.append(
            f"ruleset_version 漂移: CLAUDE.md={claude_ver} != AGENTS.md={agents_ver} "
            "(AGENTS 为跨工具入口，须与 ruleset-changelog 顶行版本一致)"
        )

    if claude_reviewed is None:
        errors.append("CLAUDE.md 缺少 last_reviewed 元数据字段")
    if contributing_reviewed is None:
        errors.append("CONTRIBUTING.md 缺少 last_reviewed 元数据字段")
    if agents_ver is not None and agents_reviewed is None:
        errors.append("AGENTS.md 缺少 last_reviewed 元数据字段")

    parsed_dates: dict[str, date] = {}
    for _name, _raw in (
        ("CLAUDE.md", claude_reviewed),
        ("CONTRIBUTING.md", contributing_reviewed),
        ("AGENTS.md", agents_reviewed),
    ):
        if _raw is None:
            continue
        try:
            parsed_dates[_name] = date.fromisoformat(_raw)
        except ValueError:
            errors.append(f"{_name} 的 last_reviewed({_raw}) 不是合法日期 (YYYY-MM-DD)")

    entry = _extract_changelog_top_entry()
    if entry is None:
        errors.append(
            "ruleset-changelog.md「变更记录」表未找到结构合法的顶行（每条数据行须恰为 4 列："
            "ruleset_version | 变更日期 | 变更摘要 | 受影响对象）"
        )
        return errors
    try:
        changelog_date = date.fromisoformat(entry.date_text)
    except ValueError:
        errors.append(f"ruleset-changelog.md 顶行变更日期({entry.date_text}) 不是合法日期 (YYYY-MM-DD)")
        return errors

    affected = _parse_affected_objects(entry.affected_text)
    unknown = [name for name in affected if name not in _RULESET_REVIEW_GATED_DOCS]
    if unknown:
        errors.append(
            f"ruleset-changelog.md 顶行「受影响对象」含未受复核门守护的对象: {', '.join(unknown)} "
            f"(仅支持 {' / '.join(_RULESET_REVIEW_GATED_DOCS)})"
        )
    for name in affected:
        doc_date = parsed_dates.get(name)
        if doc_date is not None and doc_date < changelog_date:
            errors.append(
                f"{name} last_reviewed({doc_date.isoformat()}) 早于 ruleset-changelog 顶行变更日期"
                f"({changelog_date.isoformat()})（该文档在顶行「受影响对象」内，须重新审核并更新 last_reviewed）"
            )
    return errors


def check_ruleset_changelog_version() -> list[str]:
    """检查项：ruleset-changelog 顶行是 ruleset_version 的唯一作者（DS-10）。

    「变更记录」表在 ruleset_version 递增时于顶部追加一行，该顶行即版本作者记录；
    CLAUDE.md / CONTRIBUTING.md / AGENTS.md 的 ruleset_version 均为派生视图，必须等于
    顶行版本（不得以宪法版本反向认证日志）。日志缺失、顶行无合法版本号或入口漂移时
    一律 fail-closed 报错。
    """
    errors: list[str] = []
    if not RULESET_CHANGELOG_PATH.exists():
        try:
            display = RULESET_CHANGELOG_PATH.relative_to(ROOT)
        except ValueError:
            display = RULESET_CHANGELOG_PATH  # 注入/外部路径不在 ROOT 下
        errors.append(f"规则集变更日志不存在: {display}")
        return errors

    entry = _extract_changelog_top_entry()
    if entry is None:
        errors.append(
            "ruleset-changelog.md「变更记录」表未找到首行合法 x.y.z 版本号（每条数据行须恰为 4 列："
            "ruleset_version | 变更日期 | 变更摘要 | 受影响对象）"
        )
        return errors

    for _name, _path in (
        ("CLAUDE.md", CLAUDE_PATH),
        ("CONTRIBUTING.md", CONTRIBUTING_PATH),
        ("AGENTS.md", AGENTS_PATH),
    ):
        if _name == "AGENTS.md" and not AGENTS_PATH.exists():
            continue
        ver, _ = _extract_metadata_versions(_path.read_text(encoding="utf-8"))
        if ver is None:
            errors.append(f"{_name} 缺少 ruleset_version 元数据字段")
        elif ver != entry.version:
            errors.append(
                f"{_name} ruleset_version({ver}) != ruleset-changelog 顶行版本({entry.version}) "
                "(日志记录为版本作者，入口 ruleset_version 须派生自顶行记录)"
            )
    return errors


# --- DOC-04: 决策树生成视图与判据正本的一致性（CLAUDE.md §1.8 ↔ canonical-topics.yml）---
# CLAUDE.md §1.8「必读入口」列既可能以 markdown 链接 `[text](./docs/x.md)` 出现，
# 也可能以裸路径文本出现（如 `docs/guides/how-to.md「7. 新增回测配置」`、`CONTRIBUTING.md「...」`）。
# canonical-topics.yml 的 canonical 值统一为仓库相对路径（如 `docs/patterns/mvvm.md` / `CONTRIBUTING.md`）。
_CANONICAL_TOPICS_REQUIRED = frozenset({"id", "title", "canonical"})

# 宪法 §1.8 采用「合并行」：一行任务类型承载 yml 拆分的多个主题（共享同一 canonical）。
# （F03）路由检查绑定正文任务身份：每个数据行以行尾 `<!-- route: <id1>[,<id2>...] -->` 锚
# 显式声明本行承载的 yml 稳定 topic id，检查按「行 → 锚 id → canonical」逐行精确绑定——
# 两行入口交换、锚点成员删除、行内夹带其他正本均可检出；共享 canonical 的主题归属不再
# 依赖脚本内手工白名单（原 _DECISION_TREE_MERGED_IDS），而由正文锚点直接推导（单一数据源）。
_DECISION_TREE_ROUTE_ANCHOR_PATTERN = re.compile(r"<!--\s*route:\s*([\w\-]+(?:\s*,\s*[\w\-]+)*)\s*-->")
# 与 CLAUDE.md §1.8「必读入口」列的路径 token 形态一致（markdown 链接目标或裸路径）
_DECISION_TREE_PATH_TOKEN_PATTERN = re.compile(r"(?:\./)?(?:(?:docs|requirements)/[\w.\-/]+\.md|CONTRIBUTING\.md)")

# 决策树元条目（非具体任务路由，承载「未列类型 → 按层选最接近入口」的兜底规则）。
# 其 canonical 指向 CLAUDE.md §3/§4（红线 + 架构边界），不在路径 token 形态内，
# 不参与「锚 id → 行入口路径」绑定，DOC-04 对其豁免（F-11）。
_DECISION_TREE_META_IDS: frozenset[str] = frozenset({"fallback"})


def _load_canonical_topics() -> list[dict] | None:
    """加载 canonical-topics.yml 的 topics 列表；无法解析或结构非法时返回 None。"""
    try:
        import yaml  # 延迟 import: PyYAML 是 transitive 依赖

        data = _load_yaml_file(CANONICAL_TOPICS_YAML_PATH)
    except (yaml.YAMLError, OSError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("topics"), list):
        return None
    return [t for t in data["topics"] if isinstance(t, dict)]


# ---------------------------------------------------------------------------
# D36：文档变更影响分析（T12 / LA03/04/16）
# 读取真实作者源（canonical-topics.yml 的 canonical/workflow 路由）、消费者文本引用
# 与 old/new 路径并集；未映射项显式进入 unresolved。只做一次临时计算，不建永久库。
# ---------------------------------------------------------------------------

_IMPACT_AUTHOR_PREFIXES: tuple[str, ...] = (
    "docs/",
    "requirements/",
    "CLAUDE.md",
    "AGENTS.md",
    "CONTRIBUTING.md",
    "README.md",
)
# 消费者发现范围（L02：调用方/摘要/随包说明均查，不能仅凭目录名把活消费者排除）：
# - 调用方/门禁消费：tests/、scripts/、.github/
# - 正文/随包说明：docs/、man/、requirements/、resources/ 的 markdown（相对链接经共享解析视图）
# - 源码静态消费：生产源码中的路径引用
# - 随包清单：PyInstaller spec 与安装器脚本
_IMPACT_CONSUMER_PREFIXES: tuple[str, ...] = ("tests/", "scripts/", ".github/")
_IMPACT_DOC_PREFIXES: tuple[str, ...] = ("docs/", "man/", "requirements/", "resources/")
_IMPACT_SOURCE_PREFIXES: tuple[str, ...] = (
    "app/",
    "core/",
    "data/",
    "services/",
    "strategies/",
    "ui/",
    "utils/",
    "alembic/",
    "hooks/",
    "sidecars/",
    "main.py",
    "config.py",
)
_IMPACT_PACKAGED_PREFIXES: tuple[str, ...] = ("installer.iss", "AStockScreener.spec")
_IMPACT_SCAN_PREFIXES: tuple[str, ...] = (
    *_IMPACT_CONSUMER_PREFIXES,
    *_IMPACT_DOC_PREFIXES,
    *_IMPACT_SOURCE_PREFIXES,
    *_IMPACT_PACKAGED_PREFIXES,
)
_IMPACT_SCANNED_SUFFIXES: frozenset[str] = frozenset(
    {".py", ".yml", ".yaml", ".md", ".json", ".toml", ".txt", ".sh", ".bat", ".iss", ".spec"}
)
_IMPACT_SKIP_DIRS: frozenset[str] = frozenset(
    {".git", ".worktrees", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules", ".venv", "venv", ".uploads"}
)
# 责任测试组映射（维护合同 §5：影响清单须区分 test_groups；纯函数规则，不建关系库）
_IMPACT_GROUP_RULES: tuple[tuple[str, str], ...] = (
    ("tests/docs/", "docs-suite"),
    ("tests/unit/", "unit-suite"),
    ("scripts/check_docs", "docs-gate"),
    ("scripts/docs_", "docs-gate"),
    ("docs/", "docs-suite"),
)


@dataclass(frozen=True)
class DocImpact:
    """文档变更影响清单（结构化、可复核；不完整项显式落 unresolved）。"""

    author_paths: tuple[str, ...]
    consumer_paths: tuple[str, ...]
    old_paths: tuple[str, ...]
    new_paths: tuple[str, ...]
    topics: tuple[str, ...]
    # (topic_id, 路由路径, section | None, "canonical" | "workflow")
    routes: tuple[tuple[str, str, str | None, str], ...]
    test_groups: tuple[str, ...]
    unresolved: tuple[str, ...]


def _normalize_repo_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _is_impact_author_path(path: str) -> bool:
    return any(path == prefix.rstrip("/") or path.startswith(prefix) for prefix in _IMPACT_AUTHOR_PREFIXES)


def _is_impact_consumer_path(path: str) -> bool:
    return any(path.startswith(prefix) for prefix in _IMPACT_CONSUMER_PREFIXES)


def _load_impact_routes(root: Path) -> dict[str, list[tuple[str, str, str | None, str]]]:
    """按 canonical/workflow 索引真实路由；作者源不可用时 fail-closed。"""
    path = root / "docs" / "governance" / "canonical-topics.yml"
    try:
        import yaml  # 延迟 import: PyYAML 是 transitive 依赖

        data = _load_yaml_file(path)
    except OSError as exc:
        raise RuntimeError(f"D36 影响分析缺少作者源 {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise RuntimeError(f"D36 影响分析作者源 {path} 解析失败: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("topics"), list):
        raise RuntimeError(f"D36 影响分析作者源 {path} 顶层结构非法（须含 topics 列表）")

    routes: dict[str, list[tuple[str, str, str | None, str]]] = {}
    for topic in data["topics"]:
        if not isinstance(topic, dict):
            continue
        topic_id = topic.get("id")
        if not isinstance(topic_id, str) or not topic_id:
            continue
        section = topic.get("section") if isinstance(topic.get("section"), str) else None
        for key, kind in (("canonical", "canonical"), ("workflow", "workflow")):
            value = topic.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            route_path = _normalize_repo_path(value.strip())
            routes.setdefault(route_path, []).append((topic_id, route_path, section, kind))
    return routes


def _iter_impact_scan_files(root: Path) -> typing.Iterator[Path]:
    """遍历影响分析候选消费文件（调用方/正文/源码/随包，跳过缓存与隔离目录）。

    根级 markdown（CLAUDE.md / CONTRIBUTING.md 等）一并纳入正文消费范围；
    去重后每份文件只读取一次，避免同一路径被多个前缀重复扫描。
    """
    seen: set[Path] = set()
    for prefix in _IMPACT_SCAN_PREFIXES:
        base = root / prefix.rstrip("/")
        if base.is_file():
            candidates: typing.Iterable[Path] = (base,)
        elif base.is_dir():
            candidates = base.rglob("*")
        else:
            continue
        for candidate in candidates:
            if candidate in seen or not candidate.is_file():
                continue
            if candidate.suffix.lower() not in _IMPACT_SCANNED_SUFFIXES:
                continue
            rel_parts = candidate.relative_to(root).parts
            if any(part in _IMPACT_SKIP_DIRS for part in rel_parts):
                continue
            seen.add(candidate)
            yield candidate
    for candidate in sorted(root.glob("*.md")):
        if candidate.is_file() and candidate not in seen:
            seen.add(candidate)
            yield candidate


def _read_impact_text(path: Path) -> str | None:
    """读取候选消费文件文本；读取失败返回 None，由调用方显式列入 unresolved。"""
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _resolve_impact_link(source_rel: str, target: str) -> str | None:
    """把 markdown 链接目标解析为仓库相对路径（相对链接以来源文件所在目录为基准）。

    外部链接、纯锚点、绝对路径与越出仓库根的目标返回 None（不参与影响图）；
    锚点/查询串剥离后再解析，URL 编码路径按渲染语义解码。
    """
    url = target.strip()
    if not url or url.startswith(("http://", "https://", "mailto:", "#", "/")):
        return None
    path_part = urllib.parse.unquote(url.split("#", 1)[0].split("?", 1)[0].strip())
    if not path_part:
        return None
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(source_rel), path_part.replace("\\", "/")))
    if joined == ".." or joined.startswith("../"):
        return None
    return joined


def build_doc_impact(changes: Iterable[tuple[str, str | None]], root: Path = ROOT) -> DocImpact:
    """从 (new_path, old_path | None) 构建真实影响清单（D36 生产入口）。

    旧/新路径都参与作者源、路由与消费者扫描；rename 不得丢失旧路径身份。
    消费者范围覆盖调用方（tests/scripts/.github）、正文相对链接与路径文本
    （docs/man/requirements/resources 及根级 markdown）、源码静态引用与随包清单；
    markdown 链接统一经既有解析视图解析，不另造正则解析器。读取失败的候选文件
    显式进入 unresolved，不以其它检查全绿代替影响图完备性；自然语言语义关联
    不要求自动穷尽。无路由映射的作者路径与非作者/非消费者路径同样进入 unresolved。
    """
    routes_by_path = _load_impact_routes(root)
    author_paths: set[str] = set()
    old_paths: set[str] = set()
    new_paths: set[str] = set()
    topics: set[str] = set()
    routes: set[tuple[str, str, str | None, str]] = set()
    test_groups: set[str] = set()
    unresolved: set[str] = set()

    for new_path, old_path in changes:
        labeled = [(_normalize_repo_path(new_path), True)]
        if old_path is not None:
            labeled.append((_normalize_repo_path(old_path), False))
        for path, is_new in labeled:
            (new_paths if is_new else old_paths).add(path)
            is_author = _is_impact_author_path(path)
            if is_author:
                author_paths.add(path)
            matched = routes_by_path.get(path, [])
            for entry in matched:
                topics.add(entry[0])
                routes.add(entry)
            if not matched and (is_author or not _is_impact_consumer_path(path)):
                unresolved.add(path)
            test_groups.update(group for prefix, group in _IMPACT_GROUP_RULES if path.startswith(prefix))

    consumer_paths: set[str] = set()
    # old/new 路径并集：rename 后旧路径的正文链接与源码引用仍须被看见
    search_refs = tuple(sorted(p for p in (author_paths | old_paths | new_paths) if _is_impact_author_path(p)))
    search_ref_set = set(search_refs)
    if search_refs:
        for candidate in _iter_impact_scan_files(root):
            source_rel = candidate.relative_to(root).as_posix()
            text = _read_impact_text(candidate)
            if text is None:
                unresolved.add(source_rel)
                continue
            matched = any(ref in text and ref != source_rel for ref in search_refs)
            if not matched and candidate.suffix.lower() == ".md":
                for link in parse_doc_view(text).links:
                    resolved = _resolve_impact_link(source_rel, link.target)
                    if resolved is not None and resolved in search_ref_set and resolved != source_rel:
                        matched = True
                        break
            if matched:
                consumer_paths.add(source_rel)

    # 测试组从实际消费者汇总（发现应用测试时不能仍只推荐 docs-suite）
    for path in consumer_paths:
        test_groups.update(group for prefix, group in _IMPACT_GROUP_RULES if path.startswith(prefix))

    return DocImpact(
        author_paths=tuple(sorted(author_paths)),
        consumer_paths=tuple(sorted(consumer_paths)),
        old_paths=tuple(sorted(old_paths)),
        new_paths=tuple(sorted(new_paths)),
        topics=tuple(sorted(topics)),
        routes=tuple(sorted(routes)),
        test_groups=tuple(sorted(test_groups)),
        unresolved=tuple(sorted(unresolved)),
    )


class _DecisionTreeRow(typing.NamedTuple):
    """§1.8 决策树表格的一个数据行：锚点声明的 topic id 与该行入口路径（均已归一化）。"""

    route_ids: tuple[str, ...]
    entry_paths: tuple[str, ...]


def _parse_decision_tree_rows(claude_content: str) -> tuple[list[_DecisionTreeRow], list[str]]:
    """解析 CLAUDE.md §1.8 决策树表格为逐行 (route_ids, entry_paths)；fail-closed。

    表头行（含「必读入口」）与分隔行跳过；其余 `|` 开头行视为数据行：
    - 行内 `<!-- route: ... -->` 锚（可多个，全部合并）声明本行承载的 topic id；
    - 「必读入口」列提取路径 token（剥离 `./` 前缀）。
    数据行缺锚不中断解析（该行 route_ids 记为空并报错），其入口路径仍参与方向 1
    登记校验，防止缺锚行夹带未登记路径逃逸。
    """
    rows: list[_DecisionTreeRow] = []
    errors: list[str] = []
    in_decision_table = False
    for line in claude_content.splitlines():
        stripped = line.strip()
        if not in_decision_table:
            if stripped.startswith("|") and "必读入口" in line:
                in_decision_table = True
            continue
        if not stripped.startswith("|"):
            break  # 决策树表格结束（其后的引用块说明行不含 `|` 前缀）
        if set(stripped) <= {"|", "-", ":", " "}:
            continue  # 分隔行（仅含 | - : 与空白）
        cols = stripped.split("|")
        if len(cols) < 3:
            continue  # 单列残行，无入口列
        entry_col = cols[2]
        entry_paths = tuple(t.removeprefix("./") for t in _DECISION_TREE_PATH_TOKEN_PATTERN.findall(entry_col))
        anchor_ids: list[str] = []
        for m in _DECISION_TREE_ROUTE_ANCHOR_PATTERN.finditer(line):
            anchor_ids.extend(part.strip() for part in m.group(1).split(",") if part.strip())
        if not anchor_ids:
            row_label = cols[1].strip()[:30] or stripped[:30]
            errors.append(
                f"决策树映射: §1.8 数据行「{row_label}」缺少行尾 <!-- route: ... --> 锚点"
                "（每行须显式声明承载的 canonical-topics.yml topic id）"
            )
        rows.append(_DecisionTreeRow(tuple(anchor_ids), entry_paths))
    return rows, errors


def _extract_decision_tree_targets(claude_content: str) -> set[str]:
    """从 CLAUDE.md §1.8 决策树表格「必读入口」列提取目标路径集合（去 ./ 前缀、去重）。

    基于 _parse_decision_tree_rows 的逐行解析扁平化，保持单一解析路径（F03）。
    """
    rows, _ = _parse_decision_tree_rows(claude_content)
    return {path for row in rows for path in row.entry_paths}


def check_decision_tree_mapping() -> list[str]:
    """检查项 13：CLAUDE.md §1.8 决策树与 canonical-topics.yml 逐行绑定一致（DOC-04）。

    canonical-topics.yml 是「判据正本」，CLAUDE.md §1.8 是「生成视图」。检查把视图中
    的任务身份绑定到路由（F03）：每个数据行以 `<!-- route: ... -->` 锚声明承载的 yml
    topic id，校验「行 → 锚 id → canonical」精确对应：
    1. fail-closed：数据行缺锚即报错（防新增行绕过身份绑定）；
    2. 行锚引用的 topic id 必须在 yml 登记，且同一 id 不得绑定多行；
    3. 行入口路径必须已登记（方向 1），且与该行锚主题的 canonical 双向一致——
       入口不得夹带非本行主题的正本、锚主题的 canonical 不得缺席该行入口
       （两行入口交换 / 行内夹带在此检出）；
    4. 反向：yml 每个非元 topic id 必须锚定到某行（yml 单边新增 / 合并成员删除在此检出）。
    元条目（fallback）canonical 指向宪法自身，豁免 3 的行级绑定与 4 的反向锚定。
    """
    errors: list[str] = []
    claude_content = CLAUDE_PATH.read_text(encoding="utf-8")
    rows, parse_errors = _parse_decision_tree_rows(claude_content)
    errors.extend(parse_errors)

    topics = _load_canonical_topics()
    if topics is None:
        errors.append("canonical-topics.yml 无法解析或无 topics 列表，跳过决策树映射校验")
        return errors

    topic_canonical: dict[str, str] = {}
    missing_fields = []
    for idx, topic in enumerate(topics, 1):
        missing = _CANONICAL_TOPICS_REQUIRED - topic.keys()
        if missing:
            missing_fields.append(f"topics[{idx}] 缺字段 {sorted(missing)}")
        canonical = topic.get("canonical")
        topic_id = topic.get("id")
        if isinstance(canonical, str) and isinstance(topic_id, str):
            topic_canonical[topic_id] = canonical.removeprefix("./")
    errors.extend(missing_fields)

    all_canonicals = set(topic_canonical.values())
    bound_row_of: dict[str, int] = {}  # topic_id -> 锚定行号（重复绑定检测）

    # 正向：逐行绑定「任务身份 ↔ 入口路径」
    for row_idx, row in enumerate(rows, 1):
        # 锚引用的 topic id 须在 yml 登记；同一 id 不得绑定多行
        for topic_id in row.route_ids:
            if topic_id in _DECISION_TREE_META_IDS:
                continue
            if topic_id in bound_row_of:
                errors.append(
                    f"决策树映射: topic id '{topic_id}' 同时锚定 §1.8 第 {bound_row_of[topic_id]} 与"
                    f" 第 {row_idx} 行，一个主题只能绑定一行"
                )
            else:
                bound_row_of[topic_id] = row_idx
            if topic_id not in topic_canonical:
                errors.append(
                    f"决策树映射: §1.8 第 {row_idx} 行锚点引用 topic id '{topic_id}' 未在 canonical-topics.yml 中登记"
                )
        # 方向 1: 行入口路径须在 yml 登记（缺锚行同样受检，防夹带未登记路径逃逸）
        for path in row.entry_paths:
            if path == "docs/governance/canonical-topics.yml":
                continue
            if path not in all_canonicals:
                errors.append(f"决策树映射: CLAUDE.md §1.8 引用目标 '{path}' 未在 canonical-topics.yml 中登记")
        if not row.route_ids or set(row.route_ids) & _DECISION_TREE_META_IDS:
            continue  # 缺锚行已单独报错；元条目行（fallback）canonical 指向宪法自身，豁免行级绑定
        row_canonicals = {topic_canonical[tid] for tid in row.route_ids if tid in topic_canonical}
        # 行入口不得夹带非本行主题的正本（两行入口交换在此检出）
        for path in row.entry_paths:
            if path in all_canonicals and path not in row_canonicals:
                errors.append(
                    f"决策树映射: §1.8 第 {row_idx} 行入口 '{path}' 不属于该行锚点主题的正本"
                    f" {sorted(row_canonicals)}（任务身份与入口错配，如两行入口交换）"
                )
        # 每个锚主题的 canonical 必须出现在该行入口（身份声明与入口反向一致）
        for topic_id in row.route_ids:
            canonical = topic_canonical.get(topic_id)
            if canonical is not None and canonical not in row.entry_paths:
                errors.append(
                    f"决策树映射: §1.8 第 {row_idx} 行锚点主题 '{topic_id}' 的 canonical '{canonical}'"
                    f" 不在该行入口 {list(row.entry_paths)} 中（任务身份与入口错配）"
                )

    # 反向：yml 每个非元 topic id 须锚定到宪法某行（yml 单边新增 / 合并成员删除在此检出）
    for topic_id in sorted(topic_canonical):
        if topic_id in _DECISION_TREE_META_IDS:
            continue
        if topic_id not in bound_row_of:
            errors.append(
                f"决策树映射: canonical-topics.yml 主题 '{topic_id}'（canonical '{topic_canonical[topic_id]}'）"
                "未锚定到 CLAUDE.md §1.8 决策树任何行"
            )
    return errors


def _canonical_routes_to_workflow(doc_content: str, doc_dir: Path, workflow_target: Path) -> bool:
    """canonical 文档中是否存在一条真实 markdown 链接，经相对解析后指向 workflow 目标文档。

    纯文本/反引号提及、代码块/行内代码内示例链接不算真路由：DOC-05 要求 canonical 入口
    文档完整承担条件路由责任，必须以可点击的相对路径链接指向 workflow 文档。
    链接提取统一走 docs_markdown 解析视图（引用式与内联式同等处理，代码语境天然排除）。
    """
    view = parse_doc_view(doc_content)
    for link in view.links:
        url = link.target.strip()
        if url.startswith(("http://", "https://", "mailto:")):
            continue
        path_part = url.split("#", 1)[0].split("?", 1)[0]
        if not path_part:
            continue
        try:
            target = (doc_dir / path_part).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if target == workflow_target:
            return True
    return False


def check_canonical_routing() -> list[str]:
    """检查项 14：canonical 入口承担条件路由责任（DOC-05）。

    canonical-topics.yml 的字段说明声明「入口文档负责条件路由」。本检查将对「带工作流入口」
    主题（yml 中声明了 `workflow` 字段）做可执行断言：其 canonical 文档中必须存在指向该
    workflow 文档的真实 markdown 链接（纯文本/反引号提及不算真路由）。

    说明：embedded-pg 主题的 canonical 直接就是 how-to.md 本身，无需 workflow 字段，故不在校验
    范围（它天然承担操作步骤承载）。
    """
    errors: list[str] = []
    topics = _load_canonical_topics()
    if topics is None:
        errors.append("canonical-topics.yml 无法解析或无 topics 列表，跳过 canonical 路由校验")
        return errors

    for idx, topic in enumerate(topics, 1):
        workflow = topic.get("workflow")
        canonical = topic.get("canonical")
        # 仅校验显式声明 workflow 的主题（strategy / dao / ui-view 等）
        if not isinstance(workflow, str) or not isinstance(canonical, str):
            continue
        canonical_path = ROOT / canonical.removeprefix("./")
        if not canonical_path.exists():
            errors.append(f"topics[{idx}] canonical 路径不存在: {canonical}")
            continue
        workflow_target = (ROOT / workflow.removeprefix("./")).resolve()
        doc_content = canonical_path.read_text(encoding="utf-8")
        # 真链接断言：必须存在指向 workflow 文档的 markdown 链接（纯文本/反引号提及不算真路由）
        if not _canonical_routes_to_workflow(doc_content, canonical_path.parent, workflow_target):
            errors.append(
                f"topics[{idx}] (id={topic.get('id')}) canonical '{canonical}' 未路由到 "
                f"workflow '{workflow}'（真链接断言：应含指向 {Path(workflow).name} 的 markdown 链接）"
            )
    return errors


# 含『路由（必读 / 条件触发 / 完成判定）』三段式或『完成判定』章节的 canonical 反例断言（不匹配即报错）：
# 主题正本须承载『完成判定』，否则 AI 交付『做没做完』只能自行推断，交付质量随任务类型随机波动（F-03）。
# 与 check_canonical_routing()（workflow 条件路由）同一思路，实现成本低。
def _completion_section(content: str) -> str | None:
    """「完成判定」章节的正文块：首个含「完成判定」的真实标题之后、下一同级或更高级标题之前。

    标题识别（含 Setext）与代码块边界统一由 docs_markdown 解析视图承担：围栏/缩进块内的
    伪标题不参与匹配，代码示例行也不计入章节正文（避免示例冒认判据与最小验证命令）。
    """
    view = parse_doc_view(content)
    code_lines = view.code_line_numbers()
    for idx, heading in enumerate(view.headings):
        if "完成判定" not in heading.text:
            continue
        end_line = len(view.source) + 1
        for nxt in view.headings[idx + 1 :]:
            if nxt.level <= heading.level:
                end_line = nxt.line
                break
        block: list[str] = []
        for line_idx in range(heading.end_line, end_line - 1):
            if line_idx + 1 in code_lines:
                continue
            block.append(view.source[line_idx])
        return "\n".join(block)
    return None


def check_canonical_completion_criteria() -> list[str]:
    """检查项：canonical 入口文档必须承载「完成判定」判据（F-03）。

    canonical-topics.yml 登记为任务入口（canonical）的文档须承载「完成判定」可打勾判据
    与最小验证命令，否则 AI 完成质量随任务类型随机波动（CLAUDE.md §1.2/§1.9 的落地依赖
    入口文档给出判据）。除断言 heading 含「完成判定」外，还校验该章节正文含「最小验证命令」
    字样与至少一条 `- ` 判据，防只挂空标题不写判据（内容门禁）。
    遍历每个 distinct canonical 文档，跳过 fallback 元条目（指向 CLAUDE.md §3/§4 兜底，
    非具体任务正本，DOC-04 方向 2 / F-11 豁免）。
    """
    errors: list[str] = []
    topics = _load_canonical_topics()
    if topics is None:
        errors.append("canonical-topics.yml 无法解析或无 topics 列表，跳过完成判定校验")
        return errors

    seen_canonical: set[str] = set()
    for idx, topic in enumerate(topics, 1):
        if topic.get("id") in _DECISION_TREE_META_IDS:
            continue  # fallback 元条目（CLAUDE.md），非具体任务正本，豁免
        canonical = topic.get("canonical")
        if not isinstance(canonical, str):
            continue
        norm = canonical.removeprefix("./")
        if norm in seen_canonical:
            continue  # 共享 canonical 只校验一次
        seen_canonical.add(norm)
        canonical_path = ROOT / norm
        if not canonical_path.exists():
            # 路径有效性已由 check_canonical_topics_consistency() 承担，此处不重复报
            continue
        content = canonical_path.read_text(encoding="utf-8")
        block = _completion_section(content)
        if block is None:
            errors.append(
                f"topics[{idx}] (id={topic.get('id')}) canonical '{norm}' 缺「完成判定」章节"
                f"（F-03：canonical 入口须承载可打勾完成判定 + 最小验证命令）"
            )
            continue
        if "最小验证命令" not in block:
            errors.append(
                f"topics[{idx}] (id={topic.get('id')}) canonical '{norm}' 的「完成判定」章节"
                f"缺「最小验证命令」段（F-03：对接 CONTRIBUTING 变更类型 → 最小验证子集）"
            )
        if not any(re.match(r"^\s*-\s+", ln) for ln in block.splitlines()):
            errors.append(
                f"topics[{idx}] (id={topic.get('id')}) canonical '{norm}' 的「完成判定」章节"
                f"无可打勾判据列表（至少一条 `- ` 项）"
            )
    return errors


def check_canonical_docs_are_gated() -> list[str]:
    """检查项 N：被登记为 canonical 正本的文档必须落在文档门禁受检范围内（F-13）。

    canonical-topics.yml 把若干文档登记为正本；正本若不在 CHECKED_DOCS 内，就得不到
    锚点死链 / 相对链接死链 / 版本一致 / 治理 ID / 书名号引用等任何门禁保护，准确性只靠
    人工维护。本检查断言：每个 canonical 值都必须落在受检范围内。

    与既有反向覆盖检查（check_enforcement_reverse_coverage）同思路：配置/代码里被声明为
    正本的东西，在门禁中必须受保护。
    """
    errors: list[str] = []

    # 受检集合：CHECKED_DOCS 解析后的绝对路径（含小写归一，规避 Windows 盘符/大小写差异）
    checked: set[str] = set()
    for d in CHECKED_DOCS:
        try:
            resolved = str(d.resolve())
        except OSError:
            continue
        checked.add(resolved)
        checked.add(resolved.lower())

    topics = _load_canonical_topics()
    if topics is None:
        errors.append("canonical-topics.yml 无法解析或无 topics 列表，跳过 canonical 受检范围校验")
        return errors

    for idx, topic in enumerate(topics, 1):
        canonical = topic.get("canonical")
        if not isinstance(canonical, str):
            continue
        canonical_path = ROOT / canonical.removeprefix("./").strip()
        if not canonical_path.exists():
            errors.append(f"topics[{idx}] (id={topic.get('id')}) canonical 路径不存在: {canonical}")
            continue
        try:
            resolved = str(canonical_path.resolve())
        except OSError:
            errors.append(f"topics[{idx}] (id={topic.get('id')}) canonical 无法解析: {canonical}")
            continue
        if resolved not in checked and resolved.lower() not in checked:
            errors.append(
                f"topics[{idx}] (id={topic.get('id')}) 正本 '{canonical}' 不在文档门禁受检范围 "
                f"CHECKED_DOCS 内：声明为正本却不受保护 (F-13)"
            )
    return errors


# --- DOC-07/DOC-11: 文档索引全覆盖（CONTRIBUTING.md 或 docs/README.md 目录级引用覆盖 docs/**/*.md）---
# 职责单一：断言 `docs/**/*.md` 中每个文件都能被索引源引用，目录级引用视为覆盖其下全部文件。
# 固定双索引源（CONTRIBUTING_PATH / DOCS_README_PATH），不依赖手动维护的清单。
# docs 根目录由 DOCS_README_PATH 推导，便于单测 monkeypatch 注入临时树。


def _docs_doc_covered(doc: Path, index_sources: list[Path]) -> bool:
    """判断 doc 是否被任一索引源的链接（文件级或目录级）覆盖。

    D5 迁移：链接提取经统一解析视图 token 判定（替代旧行级正则——旧实现未排除
    代码块内的示例链接，存在误覆盖通道）。
    """
    docs_root = DOCS_README_PATH.parent
    for src in index_sources:
        for link in _load_doc_view(src).links:
            url = link.target.strip()
            if url.startswith(("http://", "https://", "mailto:")):
                continue
            target = url.split("#", 1)[0].split("?", 1)[0].rstrip("/")
            if not target:
                continue
            resolved = (src.parent / target).resolve()
            try:
                resolved.relative_to(docs_root)
            except ValueError:
                continue  # 目标在 docs/ 外，不构成覆盖
            if resolved.is_dir():
                # 目录级引用覆盖其下全部文件（含嵌套子目录）
                if doc.is_relative_to(resolved):
                    return True
            else:
                if resolved == doc:
                    return True
    return False


def _docs_index_candidates(docs_root: Path) -> list[Path]:
    """文档索引全覆盖候选集：git 交付候选（检视开放问题 4 + Q15，与 _collect_checked_docs 同源）。

    Path.rglob 不识别 .gitignore——未跟踪/被忽略的本地产物目录（如 docs/plans/ 会话计划、
    docs/audit 归档）会被误报「未被索引引用」，造成真实仓库门禁假失败。候选集单一来源
    改为 git 交付候选（``docs_generated.git_delivery_files``：索引内文件含已 staged 新增，
    加显式申报的暂存前正式页，ignored/未申报 untracked 排除），使尚未 ``git add`` 的新增
    正式页在暂存前即可被发现；git 不可用时降级文件系统发现 + 静态排除清单
    （_GITIGNORED_ARTIFACT_DIRS，与历史行为兼容）。
    """
    covered_suffixes = (".md", ".yml", ".yaml", ".json")
    try:
        rel_dir = docs_root.relative_to(ROOT).as_posix()
    except ValueError:
        # 目录不在 ROOT 内（测试注入临时仓库）→ 降级
        tracked: list[str] | None = None
    else:
        tracked = docs_generated.git_delivery_files(ROOT, rel_dir)
    if tracked:
        # git 交付候选非空：以 git 索引 + 显式交付候选为唯一候选来源（ignored/未申报产物天然排除）
        return sorted(
            ROOT / rel for rel in tracked if (ROOT / rel).suffix in covered_suffixes and (ROOT / rel).is_file()
        )
    # git 跟踪集为空（git 不可用 / 目录不在 ROOT / 仓库无跟踪文件）→ 降级文件系统发现
    # + 静态排除（历史行为，含 _LOCAL_ARTIFACT_DIRS 别名）；git 环境异常时不得以空候选集
    # 静默通过（F17）。
    artifact_exclusions = (*_GITIGNORED_ARTIFACT_DIRS, *_LOCAL_ARTIFACT_DIRS)
    return sorted(
        p
        for p in docs_root.rglob("*")
        if p.is_file() and p.suffix in covered_suffixes and not any(p.is_relative_to(d) for d in artifact_exclusions)
    )


def check_docs_index_completeness() -> list[str]:
    """检查项 15：文档索引全覆盖（DOC-07 / DOC-11）。

    断言 `docs/` 下每个治理文件（markdown + yml/yaml/json）都能在
    `CONTRIBUTING.md`「文档索引」或 `docs/README.md`「目录结构」中被引用，
    目录级引用（指向目录的链接）视为覆盖其下全部文件。

    这是 check_flet_hub_completeness() 向全 docs 目录的推广，同时闭合
    DOC-07（reviews 检视报告不可发现）与 DOC-11（索自称全覆盖实缺目录）。
    DS-10：扫描范围由仅 `.md` 扩展为 `.md`/`.yml`/`.yaml`/`.json`，使
    docs/ 下非 markdown 治理文件（redlines.yml / canonical-topics.yml 等）
    同样纳入索引全覆盖门禁，避免新增治理文件成为不可发现的暗坑。
    候选集仅取 git 跟踪文件（检视开放问题 4）：未跟踪/gitignored 产物目录
    （docs/plans/ 等）不再触发「未被索引引用」假失败。
    """
    errors: list[str] = []
    if not DOCS_README_PATH.exists():
        return [f"docs 索引入口不存在: {DOCS_README_PATH}"]

    docs_root = DOCS_README_PATH.parent
    index_sources = [CONTRIBUTING_PATH, DOCS_README_PATH]
    candidates = _docs_index_candidates(docs_root)
    for doc in candidates:
        if doc == DOCS_README_PATH:
            continue
        if _docs_doc_covered(doc, index_sources):
            continue
        errors.append(
            f"文档索引全覆盖: {doc.relative_to(docs_root).as_posix()} "
            "未被 CONTRIBUTING.md 或 docs/README.md 引用（目录级引用视为覆盖其下文件）"
        )
    return errors


# --- DOC-07: 检视方法论文档登记（docs/reviews/README.md 文件级登记顶层方法论）---
# check_docs_index_completeness 的目录级引用（`[reviews/](./reviews/)`）只保证「顶层目录可达」，
# 无法要求「新增方法论文档必须被登记」。本检查仿 check_flet_hub_completeness，把 docs/reviews/
# 顶层方法论文档的登记从「目录级覆盖」收紧到「README 文件级链接」，使新增方法论对新会话可达。
# 仅枚举 docs/reviews/*.md 顶层文件（排除 README 自身与子目录）；子目录（review-profiles/、
# evals/）由各自子 README 与 check_docs_index_completeness 兜底。检视报告不入库，正文落根 reviews/
# （gitignored 本地产物）不在仓库扫描范围。


def check_reviews_index_completeness() -> list[str]:
    """检查项 17：检视方法论文档登记完整性（DOC-07）。

    确保 docs/reviews/README.md 以文件级链接登记全部顶层方法论文档
    （ai-review / appendix / quality-dimensions / scenario-completeness 等），
    使检视方法论对新会话一跳可达（检视报告不入库，正文为本地 gitignored 产物）。
    """
    errors: list[str] = []
    if not REVIEWS_README_PATH.exists():
        return [f"reviews 索引入口不存在: {REVIEWS_README_PATH}"]

    # 枚举 docs/reviews/ 顶层 .md（排除 README 自身）
    actual_files: set[str] = set()
    for path in REVIEWS_README_PATH.parent.glob("*.md"):
        if path.name == "README.md":
            continue
        actual_files.add(path.name)
    # 提取 README 中指向 docs/reviews/ 目录内 .md 文件的链接的文件名集合
    # D5 迁移：链接提取经统一解析视图 token 判定，替代旧手写 ``` 状态机 + 行级正则。
    referenced_files: set[str] = set()
    for link in _load_doc_view(REVIEWS_README_PATH).links:
        url = link.target.strip()
        if url.startswith(("http://", "https://", "mailto:")):
            continue
        url_path = url.split("#", 1)[0].split("?", 1)[0]
        if not url_path:
            continue
        target_path = (REVIEWS_README_PATH.parent / url_path).resolve()
        try:
            rel = target_path.relative_to(REVIEWS_DOCS_DIR)
        except ValueError:
            continue  # 目标在 docs/reviews/ 外，跳过（如 ../../CLAUDE.md、../debt/...）
        if len(rel.parts) != 1:
            # 仅统计顶层（`./xxx.md` 形式）引用；根 reviews/ 路径/子目录引用不纳入登记集
            continue
        url_basename = rel.name
        if url_basename.endswith(".md") and url_basename != "README.md":
            referenced_files.add(url_basename)

    # 未登记的顶层文档（按前缀区分方法论文档与误落的检视报告）
    for fname in sorted(actual_files - referenced_files):
        if re.match(r"^\d{4}-\d{2}-\d{2}", fname):
            errors.append(
                f"检视文档登记: docs/reviews/README.md 未登记顶层检视文件 '{fname}'"
                "（检视报告不得入库，正文请落根目录 reviews/）"
            )
        else:
            errors.append(
                f"检视方法论文档登记: docs/reviews/README.md 未登记顶层方法论文档 '{fname}'"
                "（若该文件实为检视报告/结论，不得入库，正文请落根目录 reviews/）"
            )
    # 幽灵链接（README 引用不存在的 docs/reviews/ 内文档）
    for fname in sorted(referenced_files - actual_files):
        errors.append(f"检视方法论文档登记: docs/reviews/README.md 引用了不存在的文档 '{fname}'")

    # 废弃机制守卫：docs/reviews/findings/（原 GOV-04 结论登记）内的文件不得入库。
    # 本地文件可保留（.gitignore 已排除），但一旦被 git 跟踪即违反「检视结论与报告不入库」。
    findings_dir = REVIEWS_DOCS_DIR / "findings"
    if findings_dir.is_dir():
        tracked_findings = _git_tracked_files_under(findings_dir)
        for rel in tracked_findings:
            errors.append(
                f"检视结论登记: '{rel}' 已被 git 跟踪（docs/reviews/findings/ 为已废弃机制，"
                "检视结论与报告不得入库，正文请落根目录 reviews/，未关闭发现迁 docs/debt/known-technical-debt.md）"
            )
    return errors


# --- GDR-12: ADR 文件级索引完整性（CONTRIBUTING.md 文件级登记全部 docs/adr/*.md）---
def check_adr_index_completeness() -> list[str]:
    """检查项：ADR 决策文档文件级索引完整性（GDR-12）。

    确保 CONTRIBUTING.md「docs/adr/」小节文件级登记了 docs/adr/*.md 全部 ADR 文档，
    防止新增 ADR 因仅有目录级引用而成为不可发现的暗坑。
    """
    errors: list[str] = []
    if not ADR_DOCS_DIR.is_dir():
        return [f"ADR 目录不存在: {ADR_DOCS_DIR}"]
    if not CONTRIBUTING_PATH.exists():
        return [f"CONTRIBUTING.md 不存在: {CONTRIBUTING_PATH}"]

    # 枚举 docs/adr/ 下全部 *.md（排除 README 自身）
    actual_files: set[str] = set()
    for path in ADR_DOCS_DIR.glob("*.md"):
        if path.name == "README.md":
            continue
        actual_files.add(path.name)

    # 提取 CONTRIBUTING.md 中指向 docs/adr/*.md 文件的链接的文件名集合
    # D5 迁移：链接提取经统一解析视图 token 判定，替代旧手写 ``` 状态机 + 行级正则。
    referenced_files: set[str] = set()
    for link in _load_doc_view(CONTRIBUTING_PATH).links:
        url = link.target.strip()
        if url.startswith(("http://", "https://", "mailto:")):
            continue
        url_path = url.split("#", 1)[0].split("?", 1)[0]
        if not url_path:
            continue
        target_path = (CONTRIBUTING_PATH.parent / url_path).resolve()
        try:
            rel = target_path.relative_to(ADR_DOCS_DIR)
        except ValueError:
            continue  # 目标在 docs/adr/ 外，跳过
        if len(rel.parts) == 1 and rel.name.endswith(".md"):
            referenced_files.add(rel.name)

    # 未登记的 ADR 文档
    for fname in sorted(actual_files - referenced_files):
        errors.append(f"ADR 索引完整性: CONTRIBUTING.md 未登记 ADR 文档 '{fname}'")
    # 幽灵链接（CONTRIBUTING.md 引用不存在的 docs/adr/ 内文档）
    for fname in sorted(referenced_files - actual_files):
        errors.append(f"ADR 索引完整性: CONTRIBUTING.md 引用了不存在的 ADR 文档 '{fname}'")
    return errors


# scripts/ Python 脚本路径引用（F-08：工程脚本清单完整性）。仅匹配仓库根 `scripts/<name>.py`
# 顶层脚本，排除 `.rs`/`.ps1` 及子目录引用与带 `#`/`?` 后缀的链接形态。
_SCRIPT_FILE_REF = re.compile(r"scripts/([A-Za-z0-9_][A-Za-z0-9_.-]*\.py)")


def check_scripts_index_completeness() -> list[str]:
    """检查项：工程脚本清单完整性（F-08）。

    确保 docs/guides/ci-cd.md 以 `scripts/<name>.py` 形式登记了 scripts/*.py 全部工程脚本，
    防止新增脚本（pre-commit hook / CI 步骤 / 维护工具）因仅有文件存在而成为 AI 不可发现的暗坑
    （CLAUDE.md §3.2「复用优先」要求 AI 能通过文档发现既有脚本及其触发时机/是否 CI 强制）。

    参照既有 check_adr_index_completeness / check_flet_hub_completeness 的「目录实际文件 ⊆ 文档引用」
    双向模式：未登记（实际有文件、文档没写）与幽灵引用（文档写了、实际无文件）均报错。
    """
    errors: list[str] = []
    if not SCRIPTS_DIR.is_dir():
        return [f"脚本目录不存在: {SCRIPTS_DIR}"]
    if not CI_CD_PATH.exists():
        return [f"ci-cd.md 不存在: {CI_CD_PATH}"]

    actual_files: set[str] = {p.name for p in SCRIPTS_DIR.glob("*.py") if p.is_file()}

    # D5 迁移：逐行扫描底座改为统一解析视图的非代码块正文行（_view_effective_lines），
    # 替代旧手写 ``` 状态机；`scripts/<name>.py` 引用为裸文本形态（非链接），仍按行正则提取。
    effective_text = _view_effective_text(_load_doc_view(CI_CD_PATH))

    referenced_files: set[str] = set()
    for m in _SCRIPT_FILE_REF.finditer(effective_text):
        referenced_files.add(m.group(1))

    # 未登记的工程脚本
    for fname in sorted(actual_files - referenced_files):
        errors.append(f"脚本索引完整性: ci-cd.md 未登记工程脚本 '{fname}'")
    # 幽灵引用（ci-cd.md 引用不存在的 scripts/*.py）
    for fname in sorted(referenced_files - actual_files):
        errors.append(f"脚本索引完整性: ci-cd.md 引用了不存在的工程脚本 '{fname}'")
    return errors


# --- DOC-09: 治理 id 引用一致性（EX-\d{4} 双向：注册表 ↔ 消费文档）---
# 宪法曾引用未登记的 EX-0001（复现 GOV-01，DOC-09）。本检查把「引用必须落在注册表、
# 登记必须被消费」沉淀为机制：任一方向漂移即报错，防止悬空/孤儿例外长期存活。
# 消费语料 = CLAUDE.md + CONTRIBUTING.md + docs/**/*.md（exceptions.yml 自身是注册表非消费者）。
_EX_ID_PATTERN = re.compile(r"\bEX-\d{4}\b")

# EX 引用语料豁免目录（用于 check_governance_id_references()，GDR-07）：
# 包含全部 gitignored 目录，另加受跟踪但属评测用例/注入测试语料的目录（evals/），
# 防止评测负例中的历史/演示 EX 编号充当活引用掩盖孤儿判定。
_EX_REF_EXCLUDED_DIRS: tuple[Path, ...] = (
    *_GITIGNORED_ARTIFACT_DIRS,
    ROOT / "docs" / "reviews" / "evals",
)


def _load_exception_ids() -> list[str] | None:
    """加载 exceptions.yml 已登记例外 id 列表；无法解析或结构非法返回 None。"""
    try:
        import yaml  # 延迟 import: PyYAML 是 transitive 依赖

        data = _load_yaml_file(EXCEPTIONS_YAML_PATH)
    except (yaml.YAMLError, OSError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("exceptions"), list):
        return None
    return [e["id"] for e in data["exceptions"] if isinstance(e, dict) and isinstance(e.get("id"), str)]


def _load_exception_r1_count() -> int:
    """统计 exceptions.yml 中 rule_id=R1 的例外数；解析失败或结构非法返回 -1（调用方跳过断言）。"""
    try:
        import yaml  # 延迟 import: PyYAML 是 transitive 依赖

        data = _load_yaml_file(EXCEPTIONS_YAML_PATH)
    except (yaml.YAMLError, OSError):
        return -1
    if not isinstance(data, dict) or not isinstance(data.get("exceptions"), list):
        return -1
    return sum(1 for e in data["exceptions"] if isinstance(e, dict) and e.get("rule_id") == "R1")


def _load_r1_ignore_imports() -> tuple[list[str], list[str]] | None:
    """加载 pyproject.toml 全部 R1 契约（名称以 'R1:' 开头）的 ignore_imports 条目。

    GDR-01 数量闭环：回指注释（方向 1）只校验「引用的 EX id 已登记」，新增 ignore 条目但忘写
    EX 注释时不产生 EX 文本引用、方向 1/2 均不报，本加载器配合方向 3 断言强制条目级同步。
    解析失败返回 None（调用方跳过断言）；返回 (ignore_entries, duplicate_errors)。
    """
    try:
        with open(PYPROJECT_PATH, "rb") as f:
            cfg = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None

    all_entries: list[str] = []
    duplicate_errors: list[str] = []
    seen: set[str] = set()

    for contract in cfg.get("tool", {}).get("importlinter", {}).get("contracts", []):
        name = str(contract.get("name", ""))
        if name.startswith("R1:"):
            for item in contract.get("ignore_imports", []):
                s = str(item)
                if s in seen:
                    duplicate_errors.append(f"治理 id 引用: pyproject.toml 契约中 ignore_imports 存在重复条目: '{s}'")
                else:
                    seen.add(s)
                all_entries.append(s)

    return all_entries, duplicate_errors


def _scan_exception_refs() -> set[str]:
    """扫描消费语料中出现的全部 EX-\\d{4} 引用 id（排除注册表自身与归档/记录/评测豁免目录）。

    consumer 为 CLAUDE.md + CONTRIBUTING.md + pyproject.toml + docs/**/*.md（活文档）；
    pyproject.toml 「R1: utils must not import business layers」契约注释回指 EX id（GDR-01），纳入消费语料后方向 2
    「登记必须被消费」对真实登记的例外不再误报孤儿；归档/记录/评测目录由
    _EX_REF_EXCLUDED_DIRS 豁免，其引用不构成治理消费。
    """
    refs: set[str] = set()
    consumers = [CLAUDE_PATH, CONTRIBUTING_PATH, PYPROJECT_PATH]
    for path in DOCS_README_PATH.parent.rglob("*.md"):
        if path == EXCEPTIONS_YAML_PATH:
            continue
        if any(path.is_relative_to(excluded) for excluded in _EX_REF_EXCLUDED_DIRS):
            continue
        consumers.append(path)
    for path in consumers:
        refs.update(_EX_ID_PATTERN.findall(path.read_text(encoding="utf-8")))
    return refs


def check_governance_id_references() -> list[str]:
    """检查项 16：治理 id 引用一致性（DOC-09，`EX-\\d{4}` 双向）。

    1. 方向 1（悬空）：消费文档引用的每个 EX-\\d{4} 必须已在 exceptions.yml 登记。
       宪法中的 EX 引用若指向未登记例外，会导致 AI 认为存在一条已批准例外——**直接误导**。
    2. 方向 2（孤儿）：exceptions.yml 登记的唯一 id（EX-\\d{4}）必须被至少一个消费文档引用。
       登记但从不被引用说明例外已过期，应按 append-only + 移除规则清理。

    仅校验 EX-\\d{4}（架构边界例外，rule_id=R1，见 exceptions.yml 字段说明）。
    """
    errors: list[str] = []
    loaded = _load_exception_ids()
    if loaded is None:
        errors.append("exceptions.yml 无法解析或无 exceptions 列表，跳过治理 id 引用校验")
        return errors
    registered = set(loaded)

    refs = _scan_exception_refs()

    # 方向 1: 悬空引用（被引用但未登记）
    for ref in sorted(refs - registered):
        errors.append(f"治理 id 引用: {ref} 被消费文档引用，但未在 exceptions.yml 登记")
    # 方向 2: 孤儿登记（已登记但从未被消费文档引用）
    for ex_id in sorted(registered - refs):
        errors.append(f"治理 id 引用: {ex_id} 已在 exceptions.yml 登记，但从未被任何消费文档引用")
    # 方向 3（GDR-01 数量闭环）: 全部以 R1: 开头的契约 ignore_imports 条目数必须等于 exceptions.yml 中
    # rule_id=R1 登记数。新增 ignore 条目忘写 EX 注释时不产生 EX 文本引用（方向 1/2 均不报），
    # 本断言强制条目级同步，堵住「例外游离于注册表之外」的复发路径。同时检查 ignore_imports 重复条目。
    r1_res = _load_r1_ignore_imports()
    if r1_res is not None:
        ignore_entries, duplicate_errors = r1_res
        errors.extend(duplicate_errors)
        r1_count = _load_exception_r1_count()
        if r1_count >= 0 and len(ignore_entries) != r1_count:
            errors.append(
                f"治理 id 引用: pyproject.toml R1 契约 ignore_imports 条目数 {len(ignore_entries)} "
                f"!= exceptions.yml 中 rule_id=R1 登记数 {r1_count}（新增/删除 ignore 条目必须同步登记或回指 EX id）"
            )

    return errors


def check_core_modules_completeness() -> list[str]:
    """断言 docs/architecture/overview.md §4.2 声明的 core/ 模块列表与实际 core/*.py 文件一致 (GDR-11).

    D6 迁移：架构正文正本自 CLAUDE.md §4.2 迁至 docs/architecture/overview.md（ADR-0018 §4.1），
    本检查作为消费者同步切换断言对象；检查语义（双向一致性 + fail-closed）不变。
    """
    errors: list[str] = []
    overview_path = ROOT / "docs" / "architecture" / "overview.md"
    if not overview_path.exists():
        return ["docs/architecture/overview.md 不存在（架构正文正本，GDR-11 断言对象）"]
    overview_text = overview_path.read_text(encoding="utf-8")
    m = re.search(r"core/`\s*是架构核心层.*?目前含\s*(.*?)[)）]", overview_text, re.DOTALL)
    if not m:
        return ["docs/architecture/overview.md §4.2 未找到 core/ 模块清单声明（如 '目前含 `...`'）"]
    declared_str = m.group(1)
    declared_modules = set(re.findall(r"`([a-zA-Z0-9_]+)`", declared_str))
    core_dir = ROOT / "core"
    if not core_dir.is_dir():
        return ["core/ 目录不存在"]
    actual_modules = {p.stem for p in core_dir.glob("*.py") if p.name != "__init__.py" and not p.name.startswith(".")}
    missing_in_doc = sorted(actual_modules - declared_modules)
    extra_in_doc = sorted(declared_modules - actual_modules)
    if missing_in_doc:
        errors.append(
            f"docs/architecture/overview.md §4.2 漏声明 core/ 实际模块: {missing_in_doc}，实际模块包括: {sorted(actual_modules)}"
        )
    if extra_in_doc:
        errors.append(
            f"docs/architecture/overview.md §4.2 声明了不存在的 core/ 模块: {extra_in_doc}，实际模块包括: {sorted(actual_modules)}"
        )
    return errors


# --- GDR-09: 治理 ID 对照表一致性（自动加载文档中的治理 ID 必须已登记）---
# 自动加载文档（CLAUDE.md / AGENTS.md）中的治理 ID（P2-07 / DOC-04 / review01-A2 / GDR-06 等）
# 对每个新会话都是上下文噪声：指向的检视报告正文多为 gitignored 本地产物，读不到。GDR-09
# 建立 docs/governance/governance-ids.md 对照表，本检查守护「自动加载文档中出现的 ID 必须已
# 登记」，防止新增 ID 不登记（GDR-11 批评的「无门禁事实性漂移」）。
# H6-c（文档体系检视）：原前缀白名单枚举（P/DOC/GDR/GOV/UIX/UX/review）无法跟上新增的治理 ID
# 命名空间——业务域 ID（BT/AI/DAT/DATA/SYNC/CON 等）全部落在白名单外，等效于「出现即必须登记」
# 的门禁对它们不生效。改为通用形态（大写字母前缀 + 短横 + 数字）+ 显式豁免清单（外部编号体系
# 与检视协议内部规则 ID，均为封闭集合，不随项目治理命名空间增长）。
# FR- 复合前缀（需求编号 FR-UX-xxx，正本 requirements/，文档扫描面已整体排除）为非治理命名空间：
# 负向后顾 (?<!FR-) 使需求编号整体不采集——否则正则在中间连字符处截断出 UX-00x 形态的未登记
# 尾段，被迫逐条豁免且与两位前导零治理 ID 数值撞车、人工难辨。登记/引用两侧共用本正则
# （H6-c 教训）：FR-* 形态若被登记进对照表首列会被静默跳过而非报错（有意为之，需求编号不属
# 治理命名空间）。已知宽松边角：任意以 FR- 结尾的更长前缀（XFR-UX-xxx）与两节误写
# （FR-UX-0x，实为治理 ID 缺一节）同样不采集。
# 许可证标识（BSD-2-Clause / LGPL-3.0-only）不是治理 ID：禁止后接「-非数字」（三段式许可证）
# 或「.数字」（带点版本号），否则会被截断成未登记 ID（E-05 文档门禁实测）。句子末尾的
# 「P2-07.」仍正常采集（点后非数字）。
_GOVERNANCE_ID_PATTERN = re.compile(r"(?<![A-Za-z0-9])(?<!FR-)([A-Z][A-Z0-9]*-\d+)(?![A-Za-z0-9]|-\D|\.\d)")
# review 系列形态（review01-A2 / review03-C11 / review05-E18）：小写 review 前缀 + 轮次号 + 短横 +
# 字母数字后缀。通用形态要求大写前缀，无法匹配该形态——H6-c 复核发现其在「对照表登记」与「文档引用」
# 两侧同时漏匹配（净零报错），review 系列 ID 实质失去门禁覆盖（旧白名单 `review\d+-[A-Za-z0-9]+`
# 被通用形态替换时引入的覆盖回退）。独立补一条后备形态，登记侧与引用侧必须共用同一形态集合。
_REVIEW_ID_PATTERN = re.compile(r"(?<![A-Za-z0-9])(review\d+-[A-Za-z0-9]+)(?![A-Za-z0-9])")
_GOVERNANCE_ID_REFERENCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    _GOVERNANCE_ID_PATTERN,
    _REVIEW_ID_PATTERN,
)
# 豁免前缀（封闭集合，非本项目治理 ID 命名空间）：
#   - ADR / EX / CVE / PYSEC：架构决策记录编号（check_adr_index_completeness 守护）、架构例外 ID
#     （exceptions.yml + GDR-01 双向引用守护）、安全公告编号（SECURITY.md 引用；CVE=NVD，PYSEC=OSV/PyPI）；
#   - UTF / SHA / AES / TLS / RFC / ISO / HTTP / HTTPS / SQL / FIPS / PCI / IEEE / ANSI / ASCII：
#     行业标准与规范代号；
#   - SAFE / INPUT / MODE / ROUND1 / ROUND2 / ROUND3 / STOP / FIND / EVID / SEV / OUT / CHECK：
#     AI 检视协议内部规则 ID（由 docs/reviews/ai-review.md 定义、CONTRIBUTING.md「docs/reviews/」节声明前缀）。
_GOVERNANCE_ID_EXEMPT_PREFIXES: frozenset[str] = frozenset(
    {
        "ADR",
        "EX",
        "CVE",
        "PYSEC",
        "UTF",
        "SHA",
        "AES",
        "TLS",
        "RFC",
        "ISO",
        "HTTP",
        "HTTPS",
        "SQL",
        "FIPS",
        "PCI",
        "IEEE",
        "ANSI",
        "ASCII",
        "SAFE",
        "INPUT",
        "MODE",
        "ROUND1",
        "ROUND2",
        "ROUND3",
        "STOP",
        "FIND",
        "EVID",
        "SEV",
        "OUT",
        "CHECK",
    }
)
# 轮次检视报告发现编号——「纯报告命名空间」（H2）：前缀下**无任何已登记治理 ID**，是各轮检视报告
# 内部发现编号的命名空间（报告正文 gitignored，编号不跨文档溯源）。按前缀整体豁免是安全的：该命名
# 空间从未承载治理 ID，若未来要在其中引入治理 ID，须先在此移除该前缀并登记对照表。
_REPORT_FINDING_PREFIXES: frozenset[str] = frozenset(
    {
        "AC",  # 前端/可访问性检视
        "AM",  # embedded PG 生命周期检视
        "APP",  # app 层检视（M 系报告 app 域发现编号）
        "ARCH",
        "ASYNC",
        "BUG",
        "CRIT",
        "CRITICAL",
        "LIFE",  # 生命周期检视
        "LOG",
        "MAJ",
        "MAJOR",  # 检视报告严重度标签
        "MD",
        "MINOR",
        "MKT",
        "MM",
        "MVVM",
        "NEW",
        "OBS",  # 可观测性检视
        "OSS",  # 开源组件复用检视
        "P4",
        "P5",  # 文档体系检视后续轮次（P0~P3 见 _REPORT_FINDING_IDS）
        "PRF",  # 性能检视
        "QA",
        "REVIEW",
        "RV",  # 复盘检视
        "SC",  # 选股/策略检视
        "SEC",  # 安全检视
        "SHUTDOWN",
        "SINGLETON",
        "ST",
        "UI",
        "UN",  # 需求闭合检视
    }
)
# 轮次检视报告发现编号——「共享命名空间」（H2）：这些前缀下**已有已登记治理 ID**（如 BT-03/BT-05、
# DAT-07/DAT-08、GOV-01/DOC-04），故**不得按前缀整体豁免**——否则会一并静默同前缀下真实新增的未登记
# 治理 ID（违反「不得用一刀切豁免掩盖真实漂移」）。改为逐条列举现存报告发现编号：清单外的同前缀新
# ID 仍会被门禁捕获（见 tests/unit/test_docs_consistency.py 的守卫用例）。
_REPORT_FINDING_SHARED_IDS: frozenset[str] = frozenset(
    {
        "AI-03",
        "AI-04",
        "AI-05",
        "AI-12",
        "BIZ-01",
        "BIZ-02",
        "BIZ-03",
        "BT-002",
        "BT-003",
        "BT-01",
        "BT-02",
        "BT-04",
        "BT-06",
        "BT-07",
        "BT-08",
        "BT-09",
        "CON-01",
        "CON-02",
        "CON-03",
        "CON-05",
        "CON-06",
        "CON-07",
        "CON-09",
        "CON-10",
        "CON-11",
        "CON-16",
        "DAT-01",
        "DAT-02",
        "DAT-03",
        "DAT-04",
        "DAT-06",
        "DAT-09",
        "DAT-10",
        "DAT-12",
        "DAT-13",
        "DAT-15",
        "DAT-22",
        "DAT-26",
        "DATA-03",
        "DATA-04",
        "DATA-05",
        "P0-01",
        "P0-2",
        "P0-3",
        "P0-4",
        "P0-6",
        "P0-7",
        "P0-8",
        "P1-001",
        "P1-12",
        "P1-14",
        "P1-15",
        "P1-18",
        "P1-19",
        "P1-21",
        "P1-4",
        "P1-5",
        "P1-6",
        "P1-7",
        "P1-8",
        "P1-9",
        "P2-01",
        "P2-02",
        "P2-04",
        "P2-09",
        "P2-1",
        "P2-10",
        "P2-3",
        "P2-5",
        "P2-7",
        "P2-8",
        "P2-9",
        "P3-1",
        "P3-10",
        "P3-11",
        "P3-12",
        "P3-13",
        "P3-15",
        "P3-17",
        "P3-18",
        "P3-2",
        "P3-20",
        "P3-24",
        "P3-25",
        "P3-3",
        "P3-4",
        "P3-5",
        "P3-7",
        "P3-8",
        "P3-9",
        "SYNC-02",
        "SYNC-03",
        "SYNC-04",
        "SYNC-05",
        "TO-01",
        "TO-02",
        "TO-03",
        "TO-05",
        "UX-02",
        "UX-03",
        "UX-08",
        "UX-09",
        "UX-10",
        "UX-2",
        # review 系列轮次报告发现编号（H6-c 复核 × H2 合并结论）：`review08-*` 前缀下已有已登记
        # 治理 ID（review08-D1 / review08-D3），故不得按前缀整体豁免；以下为逐条列举的现存未晋升
        # 报告发现编号（均未在对照表登记，仅是各轮检视报告的定位标签），清单外的同前缀新 ID
        # （含未来晋升为治理 ID 者）仍会被门禁捕获。`review09-24` 为轮次编号形态
        # （review09-24-dim01-major01），同样按条列举而非按 `review09` 前缀豁免（该前缀未来可能
        # 承载已登记治理 ID）。
        "review08-B2",
        "review08-B3",
        "review08-B4",
        "review08-B5",
        "review08-C2",
        "review08-D2",
        "review09-24",
    }
)
# 门禁自引用 ID（L2）：文档一致性门禁**自身**的决策点编号（check_docs_consistency.py 的 DS 系列
# 判据、check_redlines.py 的门禁点），定义在脚本与契约测试内、不构成跨文档治理 ID 命名空间。
# GOV-06/08/09/11 同为门禁自引用（GOV-01/04/07/10 才是已登记治理 ID，故按 ID 逐条豁免而非按前缀）。
_GATE_SELF_REFERENCE_PREFIXES: frozenset[str] = frozenset({"DS", "GATE"})
_GATE_SELF_REFERENCE_IDS: frozenset[str] = frozenset({"GOV-06", "GOV-08", "GOV-09", "GOV-11"})
# 门禁测试夹具 ID（H2）：governance-ids.md「编号格式规范」声明 `-99` 后缀为门禁测试夹具、**不得登记**，
# 但门禁若要求登记即与规范自相矛盾。P9 为夹具保留序列（真实检视轮次为 P0~P5），故 `P9-97/98` 一并豁免。
_FIXTURE_ID_SUFFIX = "-99"
_FIXTURE_ID_PREFIXES: frozenset[str] = frozenset({"P9"})
# 非治理 token 命名空间（H2）：模型名（GLM 系列）与假密钥样例（KEY-…，脱敏示例）——均为外部编号
# 体系，其前缀不承载治理 ID，按前缀整体豁免安全。
_NON_GOVERNANCE_TOKEN_PREFIXES: frozenset[str] = frozenset({"GLM", "KEY"})
# 非治理 token 逐条列举（H2）：集成测试编号（IT-1/IT-2）与 PR 检视轮次 / PR 编号 / 页面锚点编号
# （PR-1~PR-4 / PR-478）。IT/PR 为通用两字母命名空间、**可能被治理 ID 复用**，故不得按前缀整体
# 豁免（否则会静默同前缀下真实新增的未登记治理 ID），改为逐条列举：清单外新增即落入 WARNING。
_NON_GOVERNANCE_TOKEN_IDS: frozenset[str] = frozenset({"IT-1", "IT-2", "PR-1", "PR-2", "PR-3", "PR-4", "PR-478"})
# ERROR 级扫描范围（H6-c 分级）：「入口级」文档——AI 每次会话自动加载（CLAUDE.md / AGENTS.md）
# 或进入项目的命令/流程入口（CONTRIBUTING.md）。这些文档中的未登记 ID 会让读者无从解析
# （GDR-09 原始诉求），故为硬性 error；其余受检文档与 .py 扫描同为 WARNING（渐进部署，存量
# 清零后翻转 ERROR，与 R20/R21 报告模式、DS-02 同范式）。按文件名判定，便于单测注入临时文档。
_GOVERNANCE_ERROR_DOC_NAMES: frozenset[str] = frozenset({"CLAUDE.md", "AGENTS.md", "CONTRIBUTING.md"})
GOVERNANCE_IDS_PATH = ROOT / "docs" / "governance" / "governance-ids.md"


def _collect_governance_ids(text: str, *, entry_doc: bool = False) -> set[str]:
    """从文本提取治理 ID 引用，过滤豁免项（外部体系 / 检视协议 / 报告发现 / 夹具）。

    引用形态集合为通用形态（大写前缀 + 短横 + 数字）与 review 系列后备形态
    （review01-A2 / review03-C11）：通用形态要求大写前缀，无法匹配小写 review 前缀，
    H6-c 复核发现两侧同时漏匹配（净零报错）后补后备形态，登记侧与引用侧共用同一集合。

    entry_doc=True（入口级文档）时**不适用**报告发现编号豁免（纯报告前缀与共享 ID 清单均不生效）：
    入口文档是「读者无从解析」的原始诉求面（GDR-09），只允许引用已登记治理 ID；报告发现编号一旦
    进入入口文档即视为需要登记（详见 _is_exempt_governance_id）。
    """
    ids = {m.group(1) for pattern in _GOVERNANCE_ID_REFERENCE_PATTERNS for m in pattern.finditer(text)}
    return {i for i in ids if not _is_exempt_governance_id(i, entry_doc=entry_doc)}


def _match_governance_id(text: str) -> str | None:
    """返回文本中首个治理 ID（通用形态优先，review 后备形态兜底）；无匹配返回 None。

    供登记侧（_load_glossary_entries 解析对照表首列）使用，与引用侧 _collect_governance_ids 共用
    同一形态集合，避免两侧漏匹配不对称导致「登记与引用同时漏检」的净零报错（H6-c 复核缺陷 1）。
    """
    for pattern in _GOVERNANCE_ID_REFERENCE_PATTERNS:
        m = pattern.search(text)
        if m:
            return m.group(1)
    return None


# 检视报告发现编号形态（F-09 / M9-010 / D6-1 / L111-134 / C5-5 等）：前缀为单字母或
# 「单字母 + 数字」（报告序号）。这些是各轮检视报告内部的发现编号（报告正文 gitignored），
# 不构成跨文档治理 ID 命名空间；跨文档溯源由报告级 ID（review01-A2 / BT-03 等）承载。
# 豁免该形态可避免「数百条永不登记的 WARNING」永久停留（GOV-10 反模式）。
# P 系列（P0-1 / P2-07 / P3-20）是治理 ID，显式排除在形态豁免之外。
_REPORT_FINDING_PREFIX_FORM = re.compile(r"[A-Z]\d*")


def _is_exempt_governance_id(gov_id: str, *, entry_doc: bool = False) -> bool:
    """判定是否豁免「引用必须登记」——按命名空间性质分门别类，全部为显式登记清单。

    - 外部编号体系 / AI 检视协议内部规则 ID：始终豁免；
    - 非治理 token（模型名/假密钥样例前缀，及逐条列举的集成测试与 PR 编号）：始终豁免；
    - 门禁自引用 ID（DS/GATE 前缀 + GOV-06/08/09/11）：始终豁免；
    - 门禁测试夹具 ID（`-99` 后缀 / P9 保留序列）：始终豁免（governance-ids.md 声明不得登记）；
    - 单字母形态检视报告发现编号（F-09 / M9-010 / D6-1 等）：始终豁免（非治理命名空间）；
    - 纯报告前缀与逐条列举的共享命名空间报告发现编号：仅在非入口文档豁免——入口文档
      （CLAUDE.md / AGENTS.md / CONTRIBUTING.md）要求它们登记，防止以「报告发现」之名把真实
      新增未登记治理 ID 静默掉。
    """
    prefix = gov_id.split("-", 1)[0]
    if prefix in _GOVERNANCE_ID_EXEMPT_PREFIXES:
        return True
    if prefix in _NON_GOVERNANCE_TOKEN_PREFIXES or gov_id in _NON_GOVERNANCE_TOKEN_IDS:
        return True
    if prefix in _GATE_SELF_REFERENCE_PREFIXES or gov_id in _GATE_SELF_REFERENCE_IDS:
        return True
    if gov_id.endswith(_FIXTURE_ID_SUFFIX) or prefix in _FIXTURE_ID_PREFIXES:
        return True
    if _REPORT_FINDING_PREFIX_FORM.fullmatch(prefix) is not None and re.fullmatch(r"P\d+", prefix) is None:
        return True
    if entry_doc:
        return False
    return prefix in _REPORT_FINDING_PREFIXES or gov_id in _REPORT_FINDING_SHARED_IDS


def _load_glossary_entries() -> dict[str, list[tuple[str, int]]] | None:
    """加载 governance-ids.md 对照表已登记 ID → [(语义描述, 行号)] 列表；文件缺失/无法解析返回 None。

    保留同名同 ID 的多行语义（比对 registered set 更细，供 check_governance_id_dual_meaning 检测对义）。
    """
    path = GOVERNANCE_IDS_PATH
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    entries: dict[str, list[tuple[str, int]]] = {}
    for line_no, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 2:
            continue
        gov_id = _match_governance_id(cells[0])
        if gov_id:
            entries.setdefault(gov_id, []).append((cells[1], line_no))
    return entries


def _load_glossary_ids() -> set[str] | None:
    """加载 governance-ids.md 对照表已登记 ID；文件缺失或无法解析返回 None。

    仅返回注册 ID 集合，供 check_governance_id_glossary 查询「是否登记」。
    """
    entries = _load_glossary_entries()
    return None if entries is None else set(entries)


def check_governance_id_dual_meaning() -> list[str]:
    """检查项 24：治理 ID 同名异义（对义）守卫（文档复检 H3 根因）。

    现有 check_governance_id_glossary 只查「是否登记」，查不出「同名异义」：同一 ID 在对照表
    登记为两条不同语义时，引用方无从确定所指，且新会话会误读。检测规则：
    - 同一 ID 在对照表出现 ≥2 行（语义不同）→ 视为潜在对义；
    - 行内已声明「双义登记」或「另义（同名异义」子串 → 视为已披露而豁免（如 P1-04 双义登记）；
    - 未披露的对义报 WARNING（渐进部署，与 .py 扫描 WARNING 分级一致，存量清零后翻转 ERROR）。
    """
    warnings: list[str] = []
    entries = _load_glossary_entries()
    if entries is None:
        # D5（F17）：对照表正本缺失/无法解析显式失败，不再静默空转
        return [f"governance-ids.md 缺失或无法解析，治理 ID 对义守卫无法执行: {GOVERNANCE_IDS_PATH}"]
    for gov_id in sorted(entries):
        rows = entries[gov_id]
        if len(rows) < 2:
            continue
        # 任一行已披露双义则豁免：批次2 登记 P1-04 时在语义首列标注「另义（同名异义双义登记）」
        if any("双义登记" in sem or "另义（同名异义" in sem for sem, _ in rows):
            continue
        meanings = [sem for sem, _ in rows]
        warnings.append(
            f"治理 ID 对义(WARNING): {gov_id} 在 governance-ids.md 有多条不同语义未声明双义登记"
            f"（{'; '.join(meanings)}）；请在对应登记行标注「另义（同名异义双义登记）」或拆分 ID（渐进部署，存量清零后翻转为 ERROR）"
        )
    return warnings


_REGISTERED_SINGLETON_PROSE = re.compile(r"注册单例（`@register_singleton`，(\d+) 个）")


def check_singleton_count_prose() -> list[str]:
    """检查项 25：注册单例散文数量守卫（文档复检盲1）。

    现有测试只守护注册单例**类名集合**与代码白名单一致，不守护散文「注册单例（N 个）」的
    N 是否随表格增减同步。新增/移除注册单例后若漏同步 N，会宣称「19 个」却与实际表格行数不符。
    本守卫对齐 check_exception_count_prose 的散文数量守卫范式：解析 SINGLETON_LIFECYCLE_PATH
    中「注册单例（@register_singleton，N 个）」的散文 N，与「注册单例」章节实际表格数据行数比对。
    """
    errors: list[str] = []
    try:
        content = SINGLETON_LIFECYCLE_PATH.read_text(encoding="utf-8")
    except OSError:
        return [f"单例注册清单文档不存在: {SINGLETON_LIFECYCLE_PATH}"]

    m = _REGISTERED_SINGLETON_PROSE.search(content)
    if not m:
        return [f"未找到「注册单例（@register_singleton，N 个）」散文声明: {SINGLETON_LIFECYCLE_PATH.name}"]
    declared = int(m.group(1))

    # 统计「注册单例」章节到「非注册单例」章节之间的表格数据行
    # （首列被反引号包裹的类名行即数据行，表头「类名」与分隔行不匹配）
    section_start = m.end()
    next_section = content.find("**非注册单例", section_start)
    section_end = next_section if next_section != -1 else len(content)
    actual = 0
    for line in content[section_start:section_end].splitlines():
        if re.match(r"^\|\s*`([^`]+)`", line):
            actual += 1

    if declared != actual:
        prose_line = content[: m.start()].count("\n") + 1
        errors.append(
            f"{SINGLETON_LIFECYCLE_PATH.name}:{prose_line}: 散文声明注册单例 {declared} 个，"
            f"「注册单例」章节表格实计 {actual} 行"
        )
    return errors


# 非注册单例清单守卫（M1）：代码 docstring 自述为「非注册单例/单例豁免」的类，须登记在
# singleton-lifecycle.md 的「非注册单例」表；表内类名亦须在生产代码中存在（防幽灵条目）。
_NON_REGISTERED_SINGLETON_MARKER = re.compile(r"非注册单例|单例豁免")
# 生产层扫描根（不含 tests/scripts，排除测试夹具与门禁脚本自身引用造成的误报）
_NON_REGISTERED_SINGLETON_CODE_ROOT = ROOT
_NON_REGISTERED_SINGLETON_CODE_DIRS = ("data", "services", "strategies", "utils", "ui", "core", "app")


def check_non_registered_singleton_doc() -> list[str]:
    """检查项 31：非注册单例清单散文守卫（M1）。

    代码 docstring 常自述「属于非注册单例，详见 docs/architecture/singleton-lifecycle.md」，
    但该文档 grep 零命中时指针落空、R15 人工评审对照基准漏项。本守卫做双向校对：
    - 生产代码类 docstring 含「非注册单例/单例豁免」标记者，须已登记在「非注册单例」表；
    - 表内登记的类名须在生产代码中真实存在（幽灵条目报错）。
    含空转守护：扫描不到任何标记即报错，避免路径/标记词变更后门禁静默失效。
    """
    errors: list[str] = []
    try:
        content = SINGLETON_LIFECYCLE_PATH.read_text(encoding="utf-8")
    except OSError:
        return [f"单例注册清单文档不存在: {SINGLETON_LIFECYCLE_PATH}"]

    if "**非注册单例" not in content:
        return [f"{SINGLETON_LIFECYCLE_PATH.name}: 未找到「**非注册单例」章节标题"]

    section = content.split("**非注册单例", 1)[1].split("**非单例服务", 1)[0]
    documented = {m.group(1) for m in re.finditer(r"^\|\s*`(\w+)`", section, flags=re.M)}

    all_classes: set[str] = set()
    declared: dict[str, str] = {}
    for dir_name in _NON_REGISTERED_SINGLETON_CODE_DIRS:
        dir_path = _NON_REGISTERED_SINGLETON_CODE_ROOT / dir_name
        if not dir_path.is_dir():
            continue
        for py in dir_path.rglob("*.py"):
            try:
                tree = ast.parse(py.read_text(encoding="utf-8"))
            except (OSError, SyntaxError, ValueError):
                # 无法读取/解析的源文件跳过（EncodingError 为 ValueError 子类）
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    all_classes.add(node.name)
                    if _NON_REGISTERED_SINGLETON_MARKER.search(ast.get_docstring(node) or ""):
                        declared[node.name] = py.relative_to(_NON_REGISTERED_SINGLETON_CODE_ROOT).as_posix()

    if not declared:
        errors.append(
            "非注册单例守卫: 生产代码中未检测到任何「非注册单例/单例豁免」自述标记"
            "（扫描路径或标记词变更时勿让本门禁空转）"
        )
        return errors

    for name, rel in sorted(declared.items()):
        if name not in documented:
            errors.append(
                f"非注册单例守卫: {rel} 的 `{name}` 自述为非注册单例，"
                f"但 {SINGLETON_LIFECYCLE_PATH.name}「非注册单例」表未登记"
            )
    for name in sorted(documented):
        if name not in all_classes:
            errors.append(
                f"非注册单例守卫: {SINGLETON_LIFECYCLE_PATH.name}「非注册单例」表登记的 `{name}` "
                f"在生产代码中不存在（幽灵条目）"
            )
    return errors


# ADR supersede 双向链守卫（盲2）：ADR 头元数据中的 supersedes 与 superseded-by 声明须互相印证。
# 提取声明（收窄匹配避免解释性引用误报，如 ADR-0002 `Supersedes: CONTRIBUTING.md...（3b 由 ADR-0003 单独推翻）`）：
#   - sup 行：`> Partial Supersedes: ADR-0003 ...` / `> Supersedes: ADR-0002 ...`
#     目标须紧跟在「Supersedes:」关键字后的首 token 即为 ADR-NNNN，才作为真声明捕获；
#   - 被 sup 行（限 Status）：`> Status: Partial Superseded by ADR-0005 ... and ADR-0006 ...`
#     捕获 Status 行中「Superseded by」之后全部 ADR-NNNN。
_ADR_SUPERSEDES = re.compile(
    r"^>\s*(?:Partial\s+)?Supersedes:\s*"
    r"ADR-\d{4}(?:\s*[（(][^）)]*[）)])?"
    r"(?:\s*;\s*(?:and\s+)?ADR-\d{4}(?:\s*[（(][^）)]*[）)])?)*"
)
_ADR_SUPERSEDED_BY_STATUS = re.compile(r"^>\s*Status:.*?Superseded\s+by\s+(.+)$")
_ADR_ID_INLINE = re.compile(r"ADR-(\d{4})")


def check_adr_supersede_chain() -> list[str]:
    """检查项 26：ADR supersede 双向链守卫（文档复检盲2）。

    ADR X 声明「Supersedes ADR-Y」，则 ADR-Y 的 Status 应声明「Superseded by ADR-X」，反之亦然。
    检视发现 ADR-0002 声明「Partial Superseded by ADR-0005」，但 ADR-0005 仅回指 ADR-0003 未回指
    ADR-0002，构成单向断链。本守卫对 docs/adr/*.md 头元数据建立双向映射并校验对称性。
    """
    errors: list[str] = []
    # D5（F17）：ADR 目录为必需源，缺失显式失败，不得静默空转
    if not ADR_DOCS_DIR.is_dir():
        return [f"ADR 目录不存在，supersede 双向链守卫无法执行: {ADR_DOCS_DIR}"]

    supersedes: dict[str, set[str]] = {}
    superseded_by: dict[str, set[str]] = {}
    for path in ADR_DOCS_DIR.glob("*.md"):
        if path.name == "README.md":
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            continue
        adr_id = path.name.split("-", 1)[0]  # 0001
        supersedes.setdefault(adr_id, set())
        superseded_by.setdefault(adr_id, set())
        for line in content.splitlines():
            sm = _ADR_SUPERSEDES.match(line)
            if sm:
                # 正则已按「首 token + 圆括号注释 + 分号/and 并列目标」限界整个 ADR 目标段，
                # 只从该段提取 ADR 编号，避免把其后解释性文本中的 ADR 引用误当 supersede 目标。
                supersedes[adr_id].update(_ADR_ID_INLINE.findall(sm.group(0)))
                continue
            dm = _ADR_SUPERSEDED_BY_STATUS.match(line)
            if dm:
                superseded_by[adr_id].update(_ADR_ID_INLINE.findall(dm.group(1)))

    # 双向校验：X 声明 supersedes Y ⇒ Y 必须声明 superseded by X；反之亦然。
    # 映射键仅对成功读取的 ADR setdefault，故端点不在映射即未读取到（文件缺失或读取失败），
    # 属于无效端点，须报错而非静默放行（否则声明指向不存在的 ADR 时检查恒通过）。
    for x, targets in supersedes.items():
        for y in targets:
            if y not in superseded_by:
                errors.append(f"ADR-{x} 声明 Supersedes ADR-{y}，但目标 ADR-{y} 未读取到（端点无效）")
                continue
            if x not in superseded_by[y]:
                errors.append(f"ADR-{x} 声明 Supersedes ADR-{y}，但 ADR-{y} 未声明 Superseded by ADR-{x}（单向断链）")
    for y, sources in superseded_by.items():
        for x in sources:
            if x not in supersedes:
                errors.append(f"ADR-{y} 声明被 ADR-{x} Supersede，但来源 ADR-{x} 未读取到（端点无效）")
                continue
            if y not in supersedes[x]:
                errors.append(f"ADR-{y} 声明被 ADR-{x} Supersede，但 ADR-{x} 未声明 Supersedes ADR-{y}（单向断链）")
    return errors


def check_governance_id_glossary() -> tuple[list[str], list[str]]:
    """检查项 19：治理 ID 对照表一致性（GDR-09 + H6-c 分级）。

    入口级文档（CLAUDE.md / AGENTS.md / CONTRIBUTING.md）中出现的治理 ID 必须全部已在
    docs/governance/governance-ids.md 登记——新会话读不到 gitignored 检视报告，
    未登记 ID 即纯上下文噪声且诱发臆测（违反 §1.10 反幻觉护栏精神）。

    返回 (errors, warnings)：
    - errors：入口级文档（_GOVERNANCE_ERROR_DOC_NAMES）中未登记的 ID（硬性，读者无从解析）；
    - warnings：其余受检文档（docs/**、SECURITY.md、man/**）、docs/governance/*.yml 与
      scripts/、tests/ 的 .py 中未登记的 ID（渐进部署，存量清零后翻转 ERROR，
      参照 check_redlines 的分级先例）。
    """
    errors: list[str] = []
    warnings: list[str] = []
    registered = _load_glossary_ids()
    if registered is None:
        errors.append("治理 ID 对照表: governance-ids.md 不存在或无法解析，跳过登记校验")
        return errors, warnings
    # 扩展扫描范围到受检治理文档：CHANGELOG.md（release-please 自动生成，含历史提交标题
    # 里的治理 ID 噪声）、登记正本 governance-ids.md 自身（其文本除登记行外还含说明文字，
    # 如别名/夹具示例 P1-4、DOC-99，以及嵌入式非治理编号如 Q-P2-7，这些不是「引用需登记」
    # 对象）与需求正本 requirements/*.md（使用需求编号与阶段工作码，属非治理 ID 噪声）均在
    # 排除登记清单（_build_doc_excludes）的 _SCOPE_GOVERNANCE_SCAN 面登记；本地会话计划文件
    # （Plans*.md）已由 _SCOPE_CHECKED_DOCS 面整体排除。其余 CHECKED_DOCS 全部纳入。
    # 另补扫 docs/governance/ 下的机器可读治理文件（exceptions.yml / redlines.yml /
    # canonical-topics.yml 等，非 markdown，不在 CHECKED_DOCS）。
    governance_yml = [
        p for p in (ROOT / "docs" / "governance").rglob("*") if p.is_file() and p.suffix in (".yml", ".yaml")
    ]
    excludes = _build_doc_excludes()
    scan_paths = [p for p in CHECKED_DOCS if not _is_excluded(p, _SCOPE_GOVERNANCE_SCAN, excludes)] + governance_yml
    warn_refs: set[str] = set()
    for path in scan_paths:
        if not path.exists():
            continue
        refs = _collect_governance_ids(
            path.read_text(encoding="utf-8"), entry_doc=path.name in _GOVERNANCE_ERROR_DOC_NAMES
        )
        if path.name in _GOVERNANCE_ERROR_DOC_NAMES:
            for gov_id in sorted(refs - registered):
                errors.append(f"治理 ID 对照表: {gov_id} 出现在入口文档 {path.name} 中，但未在 governance-ids.md 登记")
        else:
            warn_refs.update(refs - registered)

    # DS-02 + H6-c：scripts/ 与 tests/ 的 .py 亦为 WARNING 面。测试注释中的治理 ID 是「这个断言
    # 为什么存在」的高价值线索（如 review03-C1 标注守护性断言的来源检视发现）；存量未登记 ID
    # 先以 WARNING 落地（渐进部署，不阻断），存量清零后再翻转 ERROR。
    for py_dir in ("scripts", "tests"):
        for path in (ROOT / py_dir).rglob("*.py"):
            if path.is_file():
                collected = _collect_governance_ids(path.read_text(encoding="utf-8", errors="replace"))
                warn_refs.update(collected - registered)
    for gov_id in sorted(warn_refs):
        warnings.append(
            f"治理 ID 对照表(WARNING): {gov_id} 未在 governance-ids.md 登记（渐进部署，存量清零后翻转为 ERROR）"
        )
    return errors, warnings


# GDR-13: 书名号式章节引用——形如 `<文档路径>「<章节名>」`（如 `CONTRIBUTING.md「错误处理标准模式」`）。
# 这类引用不是 markdown 链接，check_anchor_dead_links / check_relative_dead_links 均扫不到；
# 章节改名或删除时若无本检查，将无任何报警。引用路径以仓库根相对形式书写（不含 `./` 前缀），
# 与 CLAUDE.md §1.8 决策树「必读入口」列的裸路径文本形态一致（见 _extract_decision_tree_targets）。
_GUILLEMET_REF_PATTERN = re.compile(r"(?<![\w./-])([\w./-]+\.md)\s*「([^」]+)」")


def _strip_md_links_from_line(line: str) -> str:
    """剔除单行内的 markdown 链接形态 ``[text](url)``（书名号扫描的行级文本准备）。

    仅用于已知含链接的行（链接行号来自解析视图），fence/缩进块边界由视图承载；
    本函数只做行内链接形态剔除，不承担 Markdown 结构解析。
    """
    return re.sub(r"\[[^\]]*\]\([^)]*\)", "", line)


def _extract_heading_texts(content: str) -> set[str]:
    """提取 markdown 全部标题的原文（保留序号/前缀，如「### 7. 新增回测配置」）。

    D5 迁移：委托统一解析视图 token 判定（替代旧行级正则——旧实现会把代码示例中的
    `# 标题` 注释行误判为真实标题）。
    """
    return {heading.text for heading in parse_doc_view(content).headings}


def _strip_english_suffix(heading: str) -> str:
    """剥离标题末尾的英文括注（如「已知架构技术债 (Known Technical Debt)」→「已知架构技术债」）。

    仅剥离含 ASCII 字母的圆括号后缀，避免误删中文括注或关键语义；不匹配则原样返回。
    """
    return re.sub(r"\s*\([^)]*[A-Za-z][^)]*\)$", "", heading)


# 书名号引用目标为裸文件名（无目录前缀）时的回落搜索范围（H1）：引用者常省略目录前缀
# （如 `testing.md「测试资产地图」`），仅按仓库根相对解析会把正确引用误报为
# 「目标文档不存在」。搜索根按当前 ROOT 动态派生（与 CHECKED_DOCS 递归发现范围一致；
# 根目录文件本身由 `ROOT / raw_path` 首查覆盖，无需重复列出）。


def _heading_matches_section(headings: set[str], section: str) -> bool:
    """标题集合中是否存在与章节引用同名的标题（含「：」前缀修饰与英文括注归一化）。

    同时供书名号章节引用门禁（GDR-13）与 canonical-topics.yml 的 `section` 字段门禁（M4）复用，
    避免两处各写一套匹配规则导致口径漂移。
    """
    if any(h == section or h.endswith(f"：{section}") for h in headings):
        return True
    normalized = {_strip_english_suffix(h) for h in headings}
    return any(h == section or h.endswith(f"：{section}") for h in normalized)


def _has_guillemet_heading(target: Path, section: str) -> bool:
    """目标文档是否存在与章节引用同名的标题（含「：」前缀修饰与英文括注归一化）。"""
    return _heading_matches_section(_extract_heading_texts(target.read_text(encoding="utf-8")), section)


def _resolve_bare_doc_name(raw_path: str) -> list[Path]:
    """把无目录前缀的裸文件名解析为 docs/、man/、requirements/ 下的同名文档候选。

    仅处理不含目录分隔符的路径；返回全部同名候选（可能为空，或多个——如同名 README.md）。
    """
    if "/" in raw_path or "\\" in raw_path:
        return []
    roots = (ROOT / "docs", ROOT / "man", ROOT / "requirements")
    return sorted(p for base in roots for p in base.rglob(raw_path) if p.is_file())


def check_guillemet_references() -> list[str]:
    """检查项 20：书名号式章节引用一致性（GDR-13）。

    扫描 CHECKED_DOCS 中形如 `<文档路径>「<章节名>」` 的引用，断言目标文档存在同名标题。
    匹配规则：目标标题等于章节名，或目标标题以「：」+ 章节名 结尾（容忍「第三部分：实现规范手册」
    这类「第 N 部分」前缀修饰）。markdown 链接 `[text「章节」](./path#anchor)` 内的书名号
    由锚点门禁 check_anchor_dead_links 覆盖，本检查跳过（避免重复报警与「链接文本 ≠ 标题」误报）。
    目标解析：先按仓库根相对解析；裸文件名（无目录前缀）解析不到时回落到 docs/、man/、
    requirements/ 内同名候选，多候选时任一候选含同名标题即视为有效引用（H1）。
    """
    errors: list[str] = []
    for doc in CHECKED_DOCS:
        if not doc.exists():
            # D5（F17）：受检文件缺失显式失败，不得静默 continue（失踪输入空转）
            errors.append(f"书名号引用: 受检文档不存在（受检集与文件系统不一致）: {doc}")
            continue
        view = _load_doc_view(doc)
        # 剔除 markdown 链接 `[text](url)`，链接内书名号由锚点门禁覆盖。
        # D5 迁移：代码块边界来自统一解析视图（_view_effective_lines）；链接形态剔除
        # 逐行做（行级文本准备，非结构解析）——inline token 的行号是段落起始行
        # （多行段落 lazy continuation），按链接行号剔除会漏掉段落后续物理行。
        for line_no, line in _view_effective_lines(view):
            text = _strip_md_links_from_line(line)
            for m in _GUILLEMET_REF_PATTERN.finditer(text):
                raw_path, section = m.group(1), m.group(2).strip()
                target = ROOT / raw_path
                candidates = [target] if target.exists() else _resolve_bare_doc_name(raw_path)
                if not candidates:
                    errors.append(
                        f"书名号引用: {doc.name}:{line_no} 引用 {raw_path}「{section}」，目标文档 {raw_path} 不存在"
                    )
                    continue
                if any(_has_guillemet_heading(candidate, section) for candidate in candidates):
                    continue
                if len(candidates) == 1:
                    headings = _extract_heading_texts(candidates[0].read_text(encoding="utf-8"))
                    errors.append(
                        f"书名号引用: {doc.name}:{line_no} 引用 {raw_path}「{section}」，目标文档无同名标题"
                        f"（现有标题示例: {sorted(headings)[:6]}）"
                    )
                else:
                    errors.append(
                        f"书名号引用: {doc.name}:{line_no} 引用 {raw_path}「{section}」，"
                        f"docs/、man/、requirements/ 下存在 {len(candidates)} 个同名文档但均无该标题"
                    )
    return errors


def check_strategy_desc_dynamic_consistency() -> list[str]:
    """检查项 21：策略静态描述与可调参数的一致性（D2-M4）。

    扫描 ``locales/*/strings.json`` 中形如 ``strategy_*_desc`` 的静态描述 key，
    若其值含数字字面量（硬编码阈值，如 ``> 3000万``），则该策略存在可调参数，
    必须同时提供动态描述 ``strategy_*_desc_dynamic``，避免 UI 展示的阈值与
    用户拖动的滑块参数脱钩而漂移。
    """
    errors: list[str] = []
    number_re = re.compile(r"\d")
    # D5（F17）：locale 资产为必需源，缺失显式失败，不得静默 continue（失踪输入空转）
    for locale_dir in ("zh_CN", "en_US"):
        path = ROOT / "locales" / locale_dir / "strings.json"
        if not path.exists():
            errors.append(f"策略描述动态一致性: 必需 locale 资产缺失: {path}")
            continue
        try:
            strings = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            errors.append(f"策略描述动态一致性: {locale_dir}/strings.json JSON 解析失败: {e}")
            continue
        for key, value in strings.items():
            if not key.startswith("strategy_") or not key.endswith("_desc"):
                continue
            # 排除已带 _dynamic 后缀的动态 key（其为最终消费形态，不要求再嵌套）
            if key.endswith("_desc_dynamic") or key.endswith("_dynamic_desc"):
                continue
            # 静态 desc 仅当含硬编码数字字面量时才触发门禁
            if not isinstance(value, str) or not number_re.search(value):
                continue
            # 兼容两种动态模板命名：基类派生 `strategy_*_desc_dynamic` 与手工覆写 `strategy_*_dynamic_desc`
            dynamic_key = f"{key}_dynamic"
            alt_dynamic_key = key.replace("_desc", "_dynamic_desc")
            if dynamic_key not in strings and alt_dynamic_key not in strings:
                errors.append(
                    f"策略描述动态一致性: {locale_dir}「{key}」含数字字面量 '{value}'，"
                    f"但缺少动态模板 '{dynamic_key}' / '{alt_dynamic_key}'"
                    f"（硬编码阈值与可调参数脱钩，见 D2-M4）"
                )
    return errors


# --- L7: evals 样例目录「当前 case 文件」列与实际文件一致性 ---
# docs/reviews/evals/README.md 的「样例目录」表以「当前 case 文件」列登记每个类别目录下的
# 样例文件，README 自述「新增 case 必须同步改本 README」，但此前无门禁守护：追加 case-002.md
# 而漏登记 README（或登记了不存在的文件）均无报警。本检查双向断言二者一致。
EVALS_README_PATH = ROOT / "docs" / "reviews" / "evals" / "README.md"
# 「样例目录」表内仅本表使用 `./<相对路径>` 形式的链接（其余链接均为 `../` 跨目录引用或纯文本），
# 链接提取统一由 docs_markdown 解析视图承担（内联式/引用式等价，代码块内示例不计数）。


def check_evals_case_index_consistency() -> list[str]:
    """检查项 22：evals 样例目录索引与实际 case 文件一致性（L7）。

    解析 docs/reviews/evals/README.md「样例目录」表的相对链接，得到每个类别目录（以 `/` 结尾）
    与登记的 case 文件集，双向断言：目录内 `case-*.md` 实际文件集 == README 登记集。
    含空转守护：抽不到任何类别目录/case 文件即报错（而非静默通过），防止 README 表结构变更后
    本检查退化为无操作。
    """
    errors: list[str] = []

    if not EVALS_README_PATH.exists():
        errors.append(f"evals 索引一致性: README 不存在: {EVALS_README_PATH}")
        return errors

    evals_dir = EVALS_README_PATH.parent
    declared: dict[str, set[str]] = {}
    view = docs_markdown.load_document_view(EVALS_README_PATH)
    for link in view.links:
        target = link.target.strip()
        if not target.startswith("./"):
            continue
        target = target[2:]
        if not target:
            continue
        if target.endswith("/"):
            declared.setdefault(target.rstrip("/"), set())
        elif "/" in target and target.endswith(".md"):
            declared.setdefault(target.rsplit("/", 1)[0], set()).add(target)

    if not declared:
        errors.append(
            "evals 索引一致性: README「样例目录」表未解析到任何类别目录/case 文件链接"
            "（检查格式是否变更，勿让本门禁空转）"
        )
        return errors

    for rel_dir, declared_files in sorted(declared.items()):
        dir_path = evals_dir / rel_dir
        if not dir_path.is_dir():
            errors.append(f"evals 索引一致性: README 登记的类别目录不存在: {rel_dir}/")
            continue
        actual = {f"{rel_dir}/{p.name}" for p in dir_path.glob("case-*.md") if p.is_file()}
        for missing in sorted(declared_files - actual):
            errors.append(f"evals 索引一致性: README 登记了不存在的样例文件: {missing}")
        for unregistered in sorted(actual - declared_files):
            errors.append(f"evals 索引一致性: 样例目录存在未在 README「样例目录」表登记的 case 文件: {unregistered}")
    return errors


# ---------------------------------------------------------------------------
# D4：scope 固定责任映射、生成输出检查与 --check/--update CLI（检视 §5.2）
# ---------------------------------------------------------------------------

_SCOPE_LABELS = frozenset({"all", "document", "governance", "source"})

# scope 固定责任映射（D4 初始分类，D5 迁移时逐项精调；顺序与旧 main() 线性调用一致）：
# - document：正式文档结构、路径/锚点、目录索引与生成输出；
# - governance：作者源（redlines/exceptions/canonical）、路由与配置映射；
# - source：NOTE(lazy)/模块/单例/动态文案等源码契约。
_SCOPE_CHECK_NAMES: tuple[tuple[frozenset[str], str], ...] = (
    (frozenset({"document"}), "check_anchor_dead_links"),
    (frozenset({"document"}), "check_relative_dead_links"),
    (frozenset({"governance"}), "check_precommit_hook_count"),
    (frozenset({"governance"}), "check_precommit_hook_names"),
    (frozenset({"governance"}), "check_workflow_enum"),
    (frozenset({"governance"}), "check_flet_version_drift"),
    (frozenset({"source"}), "check_note_lazy_format"),
    (frozenset({"governance"}), "check_redlines_yaml_consistency"),
    (frozenset({"governance"}), "check_redline_range_consistency"),
    (frozenset({"governance"}), "check_contract_count_prose"),
    (frozenset({"governance"}), "check_enforcement_mapping"),
    (frozenset({"governance"}), "check_enforcement_reverse_coverage"),
    (frozenset({"governance"}), "check_exceptions_yaml_consistency"),
    (frozenset({"governance"}), "check_exceptions_reverse_coverage"),
    (frozenset({"governance"}), "check_exceptions_effectiveness"),
    (frozenset({"governance"}), "check_canonical_topics_consistency"),
    (frozenset({"document"}), "check_flet_hub_completeness"),
    (frozenset({"document"}), "check_agents_md_sync"),
    (frozenset({"document"}), "check_agents_md_min_verify_commands"),
    (frozenset({"document"}), "check_claude_executive_sync"),
    (frozenset({"document"}), "check_claude_self_check_sync"),
    (frozenset({"governance"}), "check_ruleset_metadata_consistency"),
    (frozenset({"governance"}), "check_ruleset_changelog_version"),
    (frozenset({"governance"}), "check_decision_tree_mapping"),
    (frozenset({"governance"}), "check_canonical_routing"),
    (frozenset({"document"}), "check_canonical_completion_criteria"),
    (frozenset({"document"}), "check_canonical_docs_are_gated"),
    (frozenset({"document"}), "check_docs_index_completeness"),
    (frozenset({"document"}), "check_reviews_index_completeness"),
    (frozenset({"document"}), "check_adr_index_completeness"),
    (frozenset({"document"}), "check_scripts_index_completeness"),
    (frozenset({"governance"}), "check_governance_id_references"),
    (frozenset({"source"}), "check_core_modules_completeness"),
    (frozenset({"governance"}), "_glossary_check_with_warnings"),
    (frozenset({"document"}), "check_guillemet_references"),
    (frozenset({"source"}), "check_strategy_desc_dynamic_consistency"),
    (frozenset({"governance"}), "check_flet_badge_version"),
    (frozenset({"governance"}), "check_exception_count_prose"),
    (frozenset({"source"}), "check_singleton_count_prose"),
    (frozenset({"source"}), "check_non_registered_singleton_doc"),
    (frozenset({"document"}), "check_adr_supersede_chain"),
    (frozenset({"governance"}), "check_governance_id_dual_meaning"),
    (frozenset({"document"}), "check_evals_case_index_consistency"),
    (frozenset({"document"}), "check_docs_generated"),
)


def _glossary_check_with_warnings() -> list[str]:
    """治理 ID 对照表检查的 warning 打印包装（保持旧 main() 的渐进部署输出行为）。

    F19 分层口径（与实际退出码一致）：
    - WARNING（渐进部署项，如治理 ID 渐进部署 warning / R3 tests 存量）：以
      ``::warning::`` 前缀输出，**不进** errors 聚合 → CLI 退出码 0（不阻断）；
    - ERROR（真实违规）：进 errors 聚合 → main() 以退出码 1 失败；
    - 真实仓库基线：all 检查退出码应为 0；基线非零即失败，不与 warning 互相背书。
    """
    errors, warnings = check_governance_id_glossary()
    if warnings:
        print("::warning::治理 ID 对照表（渐进部署，不阻断）存在未在 governance-ids.md 登记的治理 ID：")
        for w in warnings[:40]:
            print(f"  - {w}")
        if len(warnings) > 40:
            print(f"  - ...另有 {len(warnings) - 40} 条未列出（存量清零后翻转为 ERROR）")
    return errors


def _describe_line_diff(actual: list[str], expected: list[str], limit: int = 3) -> str:
    """生成块不一致时的可核差异摘要（首个差异行号 + 前后内容，避免只看「不一致」无从定位）。

    只输出前 ``limit`` 处差异且截断单行长度；行数差异单列，便于区分「多/少行」与「同行内容不同」。
    """
    parts: list[str] = []
    if len(actual) != len(expected):
        parts.append(f"（行数 现块 {len(actual)} / 渲染 {len(expected)}）")
    shown = 0
    for idx in range(max(len(actual), len(expected))):
        got = actual[idx] if idx < len(actual) else "<缺失行>"
        want = expected[idx] if idx < len(expected) else "<多余行>"
        if got == want:
            continue
        parts.append(f" 第 {idx + 1} 行 现块={got[:160]!r} 渲染={want[:160]!r}")
        shown += 1
        if shown >= limit:
            break
    return "".join(parts)


def check_docs_generated() -> list[str]:
    """生成输出一致性检查（D4 新增，document scope）。

    遍历内置封闭注册表的激活条目：目标现块内容须等于作者源渲染结果；缺块/块结构
    违规/作者源校验失败/路径越界均显式报错（fail-closed，不做静默跳过）。
    """
    errors: list[str] = []
    for spec in docs_generated.BUILTIN_REGISTRY:
        if not spec.active:
            continue
        label = f"{spec.target}#{spec.block_id}"
        try:
            target_path = docs_generated.resolve_within(ROOT, spec.target)
            if not target_path.is_file():
                errors.append(f"{label}: 登记目标文件不存在")
                continue
            text = target_path.read_text(encoding="utf-8")
            blocks = docs_generated.scan_blocks(text, spec.block_format)
            if spec.block_id not in blocks:
                errors.append(f"{label}: 目标缺生成块标记（开始/结束成对注释缺失或形态不符）")
                continue
            rendered = docs_generated.render_block_lines(ROOT, spec)
            actual = list(blocks[spec.block_id].content_lines)
            if actual != rendered:
                errors.append(
                    f"{label}: 生成块与作者源渲染结果不一致（请改正本后同步生成区块，勿手工修改）"
                    + _describe_line_diff(actual, rendered)
                )
        except docs_generated.DocsGeneratedError as exc:
            errors.append(f"{label}: {exc}")
    return errors


def build_scope_plan() -> list[tuple[frozenset[str], Callable[[], list[str]]]]:
    """构建 scope 固定责任映射的检查计划（条目为 标签集 → 检查函数）。

    检查函数经 globals() 按名动态解析：保持 tests/unit 以 monkeypatch 替换单个检查
    函数后调用 main() 的既有兼容（计划不在导入期固化函数引用）。
    """
    return [(labels, globals()[name]) for labels, name in _SCOPE_CHECK_NAMES]


def collect_scope_errors(plan: list[tuple[frozenset[str], Callable[[], list[str]]]], scope: str) -> list[str]:
    """执行 scope 固定责任映射内的检查并聚合错误（scope 是固定责任，不是跳过失败的途径）。"""
    errors: list[str] = []
    for labels, check in plan:
        if scope == "all" or scope in labels:
            errors.extend(check())
    return errors


def _builtin_registry() -> tuple[docs_generated.BlockSpec, ...]:
    """生产 --update 所用封闭内置注册表（生成目标是封闭清单，非扫描到标记就能写）。"""
    return docs_generated.BUILTIN_REGISTRY


def run_builtin_update() -> docs_generated.UpdateResult:
    """生产 --update 入口：内置封闭注册表更新 + 更新后 all 检查（同一写入保护窗口）。"""
    return docs_generated.run_update(
        ROOT,
        docs_generated.BUILTIN_REGISTRY,
        post_check=lambda: collect_scope_errors(build_scope_plan(), "all"),
    )


def _report_update_result(result: docs_generated.UpdateResult) -> None:
    """如实输出已写/未变/冲突/写失败/阻塞与更新后检查错误（§5.2.1-4）。

    不谎称全批事务回滚：部分目标写失败或冲突时其余目标按各自核对结果提交，
    输出必须让调用方分辨哪些目标已写、哪些未写。
    """
    if result.blocked:
        print(f"[FAIL] 更新被阻塞（不基于旧快照继续、不自动重试）: {result.blocked}")
        return
    if result.written:
        print("[更新] 已写入目标:")
        for rel in result.written:
            print(f"  - {rel}")
    if result.unchanged:
        print("[更新] 渲染零差异未写目标:")
        for rel in result.unchanged:
            print(f"  - {rel}")
    if result.conflicts:
        print("[FAIL] 检出并发冲突（原位未覆盖，用户新稿已保留）:")
        for index, rel in enumerate(result.conflicts):
            reason = result.conflict_reasons[index] if index < len(result.conflict_reasons) else "未提供原因"
            print(f"  - {rel}: {reason}")
    if result.failed:
        print("[FAIL] 写入失败目标（不承诺跨文件事务，其余目标已各自提交）:")
        for index, rel in enumerate(result.failed):
            reason = result.failure_reasons[index] if index < len(result.failure_reasons) else "未提供原因"
            print(f"  - {rel}: {reason}")
    if result.post_check_errors:
        print("[FAIL] 更新后 all 检查失败:")
        for err in result.post_check_errors:
            print(f"  - {err}")


def _build_arg_parser() -> argparse.ArgumentParser:
    """构建 CLI 解析器：--check/--scope/--update（检视 §5.2 固定接口）。"""
    parser = argparse.ArgumentParser(
        prog="check_docs_consistency",
        description=(
            "文档一致性检查（--check --scope）与受控生成块更新（--update）。"
            "注意：生产差异更新当前被安全拒绝，生成逻辑仅经测试替身验证，真实写入路线需另行确认。"
        ),
    )
    parser.add_argument("--check", action="store_true", help="运行一致性检查（无参数时等价 --check --scope all）")
    parser.add_argument(
        "--scope",
        choices=sorted(_SCOPE_LABELS),
        default=None,
        help="固定责任范围：document=结构/路径/锚点/目录/生成输出；governance=作者源/例外/路由/配置映射；source=NOTE/模块/单例/动态文案源码契约",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help=(
            "更新封闭注册表登记的生成块并自动运行 all 检查（不得与 --check/--scope 组合）；"
            "生产差异更新当前被安全拒绝（生成逻辑仅经测试替身验证），真实写入路线需另行确认"
        ),
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    plan: list[tuple[frozenset[str], Callable[[], list[str]]]] | None = None,
    update_runner: Callable[[], docs_generated.UpdateResult] | None = None,
) -> int:
    """CLI 入口：无参数等价 --check --scope all；退出码 成功 0 / 失败 1 / 参数误用 2。

    argv=None（既有调用方直接 main()）时不解析命令行、只读执行全部检查，保持旧签名兼容；
    真实 CLI 经 __main__ 显式传入 sys.argv[1:]。
    """
    if argv is None:
        args = argparse.Namespace(check=False, scope=None, update=False)
    else:
        parser = _build_arg_parser()
        args = parser.parse_args(argv)
    if args.update and (args.check or args.scope is not None):
        parser = _build_arg_parser()
        parser.error("--update 不得与 --check/--scope 组合（更新隐含更新后 all 检查）")
    if args.update:
        runner = update_runner if update_runner is not None else run_builtin_update
        try:
            result = runner()
        except docs_generated.DocsGeneratedError as exc:
            # 显式拒绝（缺源/缺块/越界/保护失败/目标未登记等）→ 如实报告并退出 1
            print(f"[FAIL] 更新被拒绝: {exc}")
            return 1
        _report_update_result(result)
        return 0 if result.ok else 1

    scope = args.scope if args.scope is not None else "all"
    effective_plan = plan if plan is not None else build_scope_plan()
    all_errors = collect_scope_errors(effective_plan, scope)

    if all_errors:
        print("[FAIL] 文档一致性检查失败：", file=sys.stderr)
        for err in all_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    if scope == "all":
        print(
            "[PASS] 文档一致性检查通过（锚点死链 / 相对链接死链 / 版本一致 / "
            "pre-commit hook 数量 / hook 名称一致性 / workflow 枚举 / Flet 版本漂移 / NOTE(lazy) 三要素 / redlines.yml 一致性 / "
            "红线总数散文一致性 / enforcement 字段映射一致性 / exceptions.yml 一致性 / 例外反向覆盖一致性 / 例外有效期与移除条件有效性 / canonical-topics.yml 一致性 / "
            "Flet 入口完整性 / AGENTS/CLAUDE 顶部生成区块一致性 / 人工评审红线自查清单生成区块一致性 / 规则集元数据一致性 / "
            "决策树映射一致性 / canonical 路由一致性 / canonical 完成判定覆盖 / 文档索引全覆盖 / canonical 受检范围完整性 / 检视方法论文档登记 / "
            "治理 id 引用一致性 / core 模块清单完整性 / 治理 ID 对照表一致性 / 书名号章节引用一致性 / "
            "规则集变更日志版本一致 / ADR 索引完整性 / 脚本索引完整性 / 策略描述动态一致性 / "
            "Flet 徽章版本一致性 / 例外清单数量守卫 / 治理 ID 对义守卫 / "
            "注册单例散文数量守卫 / ADR supersede 双向链守卫 / "
            "canonical section 章节存在性 / evals 样例目录索引一致性 / 非注册单例清单守卫）"
        )
    else:
        print(f"[PASS] 文档一致性检查通过（scope={scope}；仅执行该 scope 固定责任映射内检查）")
    return 0


if __name__ == "__main__":
    # 兜底：Windows PYTHONIOENCODING=gbk 等非 UTF-8 环境下，emoji/中文输出会触发
    # UnicodeEncodeError。reconfigure stdout/stderr 为 UTF-8（errors="replace" 容错），
    # 避免主输出 emoji（已改为 ASCII [PASS]/[FAIL]）之外的非 ASCII 字符崩溃。
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            typing.cast(TextIOWrapper, _stream).reconfigure(encoding="utf-8", errors="replace")
    # 显式传入命令行参数：main(argv=None) 保持旧签名兼容（不解析 argv），CLI 路径在此解析。
    sys.exit(main(sys.argv[1:]))
