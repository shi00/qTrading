"""Tests for documentation consistency — 纯文档用例（D9，检视 5.3）。

自 tests/unit/test_docs_consistency.py 迁入的、不依赖业务模块导入的纯文档用例
（版本/链接/锚点/登记表/规则路由/受控生成等一致性检查），在 tests/docs 独立轻量
环境运行（docs 组 + 标准库，PYTEST_DISABLE_PLUGIN_AUTOLOAD=1）。依赖应用符号
导入的合同（TestLLMProviderCount / TestSingletonRegistryConsistency）保留在
tests/unit 原环境，旧节点名经 tests/unit/test_docs_consistency.py 兼容转发；
同一实现不得在两处重复定义（双收集守卫见 test_no_double_collection.py）。

Ensures real project files don't drift:
- Version consistency: release-please-manifest / pyright versions match pyproject.toml
- No stale repo URLs / empty markdown links
- CLAUDE.md references point to existing files
- README strategy example signature matches actual code
"""

import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.docs_pure

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))


@pytest.fixture(autouse=True)
def _reset_doc_view_cache():
    """D5：统一解析视图缓存与本文件 `pathlib.Path.read_text` mock 的隔离。

    `_load_doc_view_cached` 以 (路径, mtime_ns, size) 为键；mock read_text 的测试
    不改动 stat() 结果——mock 前不清理会命中真实内容视图（mock 失效），mock 期间
    解析的假视图会驻留缓存、污染同 worker 后续真实读取。每个测试前后清空缓存。
    """
    from check_docs_consistency import _load_doc_view_cached

    _load_doc_view_cached.cache_clear()
    yield
    _load_doc_view_cached.cache_clear()


@pytest.fixture(scope="module")
def docs_consistency_main_exit_code() -> int:
    """对当前仓库只跑一次 ``check_docs_consistency.main()``，返回其退出码。

    P0-3：断言「当前文档状态 main() == 0」的用例不再各自全仓扫描一遍。本夹具定义在
    真实实现模块（被 ``tests/unit/test_docs_consistency.py`` 转发收集时同样注册，故
    旧入口也有同名夹具可用），一次运行内结果只读复用。
    """
    from check_docs_consistency import main

    return main()


README_PATH = ROOT / "README.md"
SECURITY_PATH = ROOT / "SECURITY.md"
CONTRIBUTING_PATH = ROOT / "CONTRIBUTING.md"
CLAUDE_PATH = ROOT / "CLAUDE.md"
PYPROJECT_PATH = ROOT / "pyproject.toml"
PACKAGE_JSON_PATH = ROOT / "package.json"
RELEASE_MANIFEST_PATH = ROOT / ".release-please-manifest.json"
CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci_cd.yml"
DOCS_CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "docs-ci.yml"


def _get_pyproject_version() -> str:
    with open(PYPROJECT_PATH, "rb") as f:
        cfg = tomllib.load(f)
    return cfg["project"]["version"]


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _get_coverage_sources() -> list[str]:
    """从 pyproject.toml 读取 [tool.coverage.run] source 配置。"""
    with open(PYPROJECT_PATH, "rb") as f:
        cfg = tomllib.load(f)
    try:
        return cfg["tool"]["coverage"]["run"]["source"]
    except KeyError as e:
        raise AssertionError(f"pyproject.toml missing [tool.coverage.run] source config (key {e} not found)") from e


class TestVersionConsistency:
    """Real file version consistency (mirrors verify_versions.py)."""

    def test_pyright_versions_match(self):
        """package.json pyright version must match CI pinned pyright version."""
        with open(PACKAGE_JSON_PATH, encoding="utf-8") as f:
            pkg_ver = json.load(f)["devDependencies"]["pyright"]
        ci_content = _read(CI_WORKFLOW_PATH)
        # P2-4：pyright 的安装行已收进 setup-python-uv 复合 action 的 `extras` 输入（逐行
        # `uv pip install --system <line>` 执行），故同时接受内联 pip 行与 extras 中的独立
        # `pyright==X` 行，两者都要求是真实安装 pin（非注释 / 非正文提及）。
        m = re.search(r"pip install(?: --system)? pyright==(\S+)", ci_content) or re.search(
            r"^\s*pyright==(\S+)\s*$", ci_content, re.MULTILINE
        )
        assert m, f"Could not find pyright version in {CI_WORKFLOW_PATH}"
        ci_ver = m.group(1)
        assert pkg_ver == ci_ver, f"package.json pyright '{pkg_ver}' != CI pyright '{ci_ver}'"

    def test_release_manifest_version_matches_pyproject(self):
        """.release-please-manifest.json version must match pyproject.toml version."""
        with open(RELEASE_MANIFEST_PATH, encoding="utf-8") as f:
            manifest_ver = json.load(f)["."]
        pyproject_ver = _get_pyproject_version()
        assert manifest_ver == pyproject_ver, (
            f".release-please-manifest.json version '{manifest_ver}' != pyproject.toml version '{pyproject_ver}'"
        )


class TestSecurityPolicy:
    """ADR-0017 Errata（2026-11-24）：支持版本为无版本字面量策略，且章节必须存在。

    直接调用生产检查函数，使纯文档 PR（不触发 ci-checks-static）同样受 docs-static 门禁覆盖。
    """

    def test_security_policy_structure(self):
        import verify_versions

        assert verify_versions.check_security_policy() == []


class TestRepoUrlConsistency:
    """J②: No stale repo URLs in docs."""

    @pytest.mark.parametrize("doc_path", [README_PATH, CONTRIBUTING_PATH, SECURITY_PATH])
    def test_no_stale_repo_url(self, doc_path):
        content = _read(doc_path)
        assert "louis2sin/AStockScreener" not in content, (
            f"{doc_path.name} contains stale repo URL 'louis2sin/AStockScreener'"
        )


class TestEmptyMarkdownLinks:
    """J②: No empty markdown links in README."""

    def test_no_empty_links_in_readme(self):
        content = _read(README_PATH)
        for i, line in enumerate(content.splitlines(), 1):
            assert "]()" not in line, f"README.md:{i} contains empty markdown link ']()'"


class TestReadmeRiskDisclaimer:
    """UX-09 / MAJOR-01: README 必须含投资风险免责章节。"""

    def test_readme_has_disclaimer_section(self):
        content = _read(README_PATH)
        assert "免责" in content, "README.md 应包含投资风险免责声明章节"

    def test_readme_disclaimer_not_investment_advice(self):
        content = _read(README_PATH)
        assert "不构成任何投资建议" in content, "README.md 免责声明应明确「不构成任何投资建议」"


class TestClaudeReferences:
    """Check 7: CLAUDE.md reference-style pointers target existing files."""

    def test_claude_file_references_exist(self):
        """CLAUDE.md '见 `xxx.py`' references should point to existing files."""
        content = _read(CLAUDE_PATH)
        refs = re.findall(r"见 `([^`]+)`", content)
        for ref in refs:
            if ref.startswith("§") or not (
                ref.endswith(".py") or ref.endswith(".yml") or ref.endswith(".yaml") or ref.endswith(".json")
            ):
                continue
            target = ROOT / ref
            if target.exists():
                continue
            matches = list(ROOT.rglob(ref))
            assert matches, f"CLAUDE.md references '{ref}' but file does not exist"


class TestStrategyExampleSignature:
    """J⑤: README strategy example signature matches actual code."""

    def test_readme_uses_real_filter_signature(self):
        """README should use 'async def filter(self, context: StrategyContext)' not '_filter_logic'."""
        content = _read(README_PATH)
        # The example should use the real filter() method, not _filter_logic
        assert "async def filter(self, context: StrategyContext)" in content, (
            "README strategy example should use 'async def filter(self, context: StrategyContext)'"
        )
        # Should not use the wrong _filter_logic signature from PolarsBaseStrategy
        # (OversoldStrategy inherits BaseStrategy, not PolarsBaseStrategy)
        wrong_pattern = r"def _filter_logic\(self, lf: pl\.LazyFrame, context: dict\)"
        assert not re.search(wrong_pattern, content), (
            "README strategy example should not use '_filter_logic(self, lf, context: dict)' "
            "(OversoldStrategy uses filter(), not _filter_logic)"
        )

    def test_claude_uses_tuple_not_list(self):
        """CLAUDE.md or strategy template doc should use tuple, not list for required_context_keys."""
        strategy_template_path = ROOT / "docs" / "patterns" / "strategy-template.md"
        content = _read(CLAUDE_PATH) + "\n" + _read(ROOT / "CONTRIBUTING.md")
        if strategy_template_path.exists():
            content += "\n" + _read(strategy_template_path)
        # Should use tuple syntax
        assert "required_context_keys: tuple[str, ...]" in content, (
            "CLAUDE.md, CONTRIBUTING.md, or docs/patterns/strategy-template.md should use 'tuple[str, ...]' for required_context_keys"
        )
        # Should not use list syntax
        wrong_pattern = r"required_context_keys\s*=\s*\["
        assert not re.search(wrong_pattern, content), (
            "should not use list syntax for required_context_keys (should be tuple)"
        )


class TestTrackedDocsLinksResolve:
    """审计报告 P0: 被跟踪 markdown 中指向 docs/ 的链接目标必须存在。

    docs/ 已从 .gitignore 移除，转为正式文档目录；引用 docs/ 路径的链接
    应解析到真实存在的文件，避免死链。沿用 check_relative_dead_links 逻辑：
    扫描 markdown 链接 [text](url)，跳过外部链接与 fenced code block。
    """

    # CHANGELOG.md 由 release-please 自动生成，不纳入手动检查
    TRACKED_MD_FILES = [
        README_PATH,
        CONTRIBUTING_PATH,
        SECURITY_PATH,
        CLAUDE_PATH,
        ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md",
        ROOT / "man" / "database-account-separation.md",
        ROOT / "man" / "table-partitioning-strategy.md",
    ]

    @pytest.mark.parametrize("doc_path", TRACKED_MD_FILES)
    def test_docs_links_resolve(self, doc_path):
        """被跟踪 markdown 中指向 docs/ 的链接目标必须存在（沿用 check_relative_dead_links 逻辑）。"""
        content = _read(doc_path)
        link_pattern = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
        in_code_block = False
        for line_no, line in enumerate(content.splitlines(), 1):
            if line.lstrip().startswith("```"):
                in_code_block = not in_code_block
                continue
            if in_code_block:
                continue
            for m in link_pattern.finditer(line):
                url = m.group(2).strip()
                # 忽略外部链接
                if url.startswith(("http://", "https://", "mailto:")):
                    continue
                # 解析路径部分（去掉锚点），同文件锚点链接跳过
                path_part = url.split("#", 1)[0]
                if not path_part:
                    continue
                # 从 source_doc 所在目录解析相对路径
                target = (doc_path.parent / path_part).resolve()
                # 只检查指向 docs/ 目录的链接
                try:
                    target.relative_to(ROOT / "docs")
                except ValueError:
                    continue
                assert target.exists(), f"{doc_path.name}:{line_no}: 指向 docs/ 的死链 '{url}' (目标 '{target}' 不存在)"


class TestCoverageSourceConsistency:
    """审计报告 P1: README/CONTRIBUTING 覆盖率源清单与 pyproject.toml 一致。"""

    def test_readme_coverage_source_matches_pyproject(self):
        """README.md 覆盖率源模块路径清单与 pyproject.toml source 一致。"""
        sources = _get_coverage_sources()
        content = _read(README_PATH)
        # 每个 source 模块都应以路径形式（如 `core/`）出现在 README 覆盖率维度表
        for module in sources:
            assert f"`{module}/`" in content, (
                f"README.md coverage table missing path `{module}/` (pyproject source: {sources})"
            )
        # "X 个核心模块"中的数字应等于 source 数量（要求阿拉伯数字）
        m = re.search(r"(\d+)\s*个核心模块", content)
        assert m, f"README.md missing 'X 个核心模块' count declaration (should use Arabic numerals, sources: {sources})"
        declared = int(m.group(1))
        assert declared == len(sources), (
            f"README.md declares {declared} 核心模块 but pyproject.toml has {len(sources)} sources: {sources}"
        )

    def test_contributing_coverage_source_matches_pyproject(self):
        """CONTRIBUTING.md 覆盖率源模块名清单与 pyproject.toml source 一致。"""
        sources = _get_coverage_sources()
        content = _read(CONTRIBUTING_PATH)
        # 每个 source 模块都应以反引号包裹的名称形式（如 `core`）出现在 CONTRIBUTING
        for module in sources:
            assert f"`{module}`" in content, f"CONTRIBUTING.md missing module `{module}` (pyproject source: {sources})"


class TestDaoCountConsistency:
    """README DAO 数量自述防漂移（审计报告 P1 + 第二轮检视 M5）。

    原守卫要求 README 出现「N 个业务 DAO + Base」并等于 `data/persistence/daos/` 文件数（17）。
    第二轮检视 M5 判定该口径不清：dao 文件数 17 / CacheManager 实例化 19 / 枚举概念名 17 三者
    不一致。照 H6-d「去数字化」先例移除数字、仅保留枚举，本测试改为守护「不再硬编码可数事实」，
    防止回退到会漂移的数字形态（原则：可数事实要么门禁守护、要么不写数字）。
    """

    def test_readme_dao_node_has_no_hardcoded_count(self):
        """README 不得再出现 'N 个业务 DAO + Base' 式硬编码数量（漂移源）。"""
        content = _read(README_PATH)
        m = re.search(r"\d+\s*个业务\s*DAO", content)
        assert m is None, (
            f"README.md 不应硬编码业务 DAO 数量（M5：可数事实要么门禁守护要么不写数字），got: {m.group(0)}"
        )


def _stub_doc_checks_except(monkeypatch: pytest.MonkeyPatch, *real_checks: str) -> None:
    """把 main() 聚合的其余 check_* 替换为无错数据源，使用例仅依赖 tmp_path 夹具。

    main() 是 CI 的退出码边界：任一项检查报错都必须返回非零。仅保留 ``real_checks``
    指向的真实检查函数读取夹具，其余检查置空，避免用例被仓库真实文档状态漂移干扰。
    """
    import check_docs_consistency as docs_check

    for name in dir(docs_check):
        if not name.startswith("check_") or name in real_checks:
            continue
        if not callable(getattr(docs_check, name)):
            continue
        if name == "check_governance_id_glossary":
            monkeypatch.setattr(docs_check, name, lambda: ([], []))
        else:
            monkeypatch.setattr(docs_check, name, lambda: [])


class TestDocsConsistencyScript:
    """C5: scripts/check_docs_consistency.py 契约测试。

    验证 doc-lint 第一阶段三项检查（锚点死链 / 版本一致 / pre-commit hook 数量）正确工作。
    """

    def test_github_anchor_emoji_heading(self):
        """带 emoji 的标题应生成双连字符锚点（GitHub 行为：不折叠连续空格）。"""
        from check_docs_consistency import github_anchor

        # "3.1 ❌ 绝对禁止" → 移除 "." 和 "❌" → "31  绝对禁止" → "31--绝对禁止"
        assert github_anchor("3.1 ❌ 绝对禁止") == "31--绝对禁止"
        assert github_anchor("3.2 ✅ 强制要求") == "32--强制要求"

    def test_github_anchor_cjk_and_punctuation(self):
        """CJK 保留，标点/括号移除。"""
        from check_docs_consistency import github_anchor

        assert github_anchor("语言切换响应 (I18n Hot Reload)") == "语言切换响应-i18n-hot-reload"
        assert github_anchor("V1 声明式 UI 开发规范") == "v1-声明式-ui-开发规范"

    def test_extract_headings_skips_backtick_fenced_example_headings(self):
        """反引号 fence 内的示例标题不计入；fence 外的正文标题保留。"""
        from check_docs_consistency import extract_headings

        content = "# 真实标题\n\n```python\n# Phantom\n```\n\n## 正文小节\n"
        assert extract_headings(content) == {"真实标题", "正文小节"}

    def test_extract_headings_skips_tilde_fenced_example_headings(self):
        """波浪号 fence 同样跳过示例标题。"""
        from check_docs_consistency import extract_headings

        content = "# 标题\n\n~~~markdown\n# Phantom\n~~~\n"
        assert extract_headings(content) == {"标题"}

    def test_extract_headings_fence_closer_requires_same_char_and_min_length(self):
        """关闭 fence 须同字符且不短于开启长度；不匹配的行不关闭 fence。"""
        from check_docs_consistency import extract_headings

        # ```` 开启后，3 个反引号与波浪号均不能关闭；最后 4 个反引号关闭，其后标题保留
        content = "````text\n# Phantom\n```\n~~~\n# 仍在代码块\n````\n# 真实标题\n"
        assert extract_headings(content) == {"真实标题"}

    def test_extract_headings_unclosed_fence_swallows_to_eof(self):
        """未闭合 fence 持续到文末，其后标题均不计入。"""
        from check_docs_consistency import extract_headings

        content = "# 标题\n\n```python\n# Phantom\n## 也不计入\n"
        assert extract_headings(content) == {"标题"}

    def test_extract_headings_inline_code_with_backticks_not_fence(self):
        """行内代码（info string 含反引号）不开启 fence，后续正文标题仍计入。"""
        from check_docs_consistency import extract_headings

        content = "# 标题\n\n```` ``` ````\n\n# 正文\n"
        assert extract_headings(content) == {"标题", "正文"}

    def test_anchor_to_fenced_example_heading_is_dead_while_body_heading_passes(self, tmp_path, monkeypatch):
        """示例内标题不可作为锚点；正文同名标题存在时对应链接通过。"""
        from check_docs_consistency import check_anchor_dead_links

        content = "# 真实标题\n\n```text\n# 幻影标题\n```\n\n[正文](#真实标题)\n[示例](#幻影标题)\n"
        doc = tmp_path / "fenced_anchor.md"
        doc.write_text(content, encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [doc])

        errors = check_anchor_dead_links()
        assert len(errors) == 1, f"示例内标题不应放行锚点，仅应报告 1 条错误, got: {errors}"
        assert "幻影标题" in errors[0]

    def test_check_anchor_dead_links_passes(self):
        """CLAUDE.md 与 CONTRIBUTING.md 不含死锚点。"""
        from check_docs_consistency import check_anchor_dead_links

        errors = check_anchor_dead_links()
        assert errors == [], "Dead anchor links found:\n  " + "\n  ".join(errors)

    def test_check_precommit_hook_count_passes(self):
        """文档中 pre-commit hook 数量与 .pre-commit-config.yaml 一致。"""
        from check_docs_consistency import check_precommit_hook_count

        errors = check_precommit_hook_count()
        assert errors == [], "Hook count mismatch:\n  " + "\n  ".join(errors)

    def test_main_returns_zero(self, docs_consistency_main_exit_code: int):
        """脚本 main() 在当前文档状态下应返回 0（全部通过）。"""
        assert docs_consistency_main_exit_code == 0, (
            "check_docs_consistency.py main() should return 0 when all checks pass"
        )

    def test_main_returns_one_on_doc_errors(self, tmp_path, monkeypatch, capsys):
        """检测到治理错误时 main() 必须返回 1（CI 合并阻断依赖该退出码）。"""
        import check_docs_consistency as docs_check

        _stub_doc_checks_except(monkeypatch, "check_precommit_hook_count")
        stale_doc = tmp_path / "stale_hooks.md"
        stale_doc.write_text("项目使用 999 个 pre-commit hook。\n", encoding="utf-8")
        monkeypatch.setattr(docs_check, "CHECKED_DOCS", [stale_doc])

        assert docs_check.main() == 1, "治理错误未被聚合为退出码 1，门禁将失效"

        captured = capsys.readouterr()
        assert "[FAIL]" in captured.err, f"错误摘要应写入 stderr, got: {captured.err!r}"
        assert "999" in captured.err, f"应输出具体错误, got: {captured.err!r}"
        assert "[PASS]" not in captured.out, f"失败路径不应输出 [PASS], got: {captured.out!r}"

    def test_main_returns_one_on_link_errors(self, tmp_path, monkeypatch, capsys):
        """锚点死链 + 相对链接死链均被检测时，main() 返回 1 且聚合全部错误。"""
        import check_docs_consistency as docs_check

        _stub_doc_checks_except(monkeypatch, "check_anchor_dead_links", "check_relative_dead_links")
        broken_doc = tmp_path / "broken_links.md"
        broken_doc.write_text(
            "# 标题\n\n[同文件死锚点](#missing-heading)\n[相对死链](./missing_target.md)\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(docs_check, "CHECKED_DOCS", [broken_doc])

        assert docs_check.main() == 1, "链接死链未被聚合为退出码 1，门禁将失效"

        captured = capsys.readouterr()
        assert "锚点死链" in captured.err, f"应输出锚点死链错误, got: {captured.err!r}"
        assert "相对链接死链" in captured.err, f"应聚合相对链接死链错误, got: {captured.err!r}"

    def test_main_returns_zero_when_all_checks_pass(self, monkeypatch, capsys):
        """全部检查无错时 main() 返回 0（成功路径与失败路径的退出码语义对称）。"""
        import check_docs_consistency as docs_check

        _stub_doc_checks_except(monkeypatch)

        assert docs_check.main() == 0, "全部检查通过时 main() 应返回 0"

        captured = capsys.readouterr()
        assert "[PASS]" in captured.out, f"通过路径应输出 [PASS], got: {captured.out!r}"
        assert "[FAIL]" not in captured.err, f"通过路径不应输出 [FAIL], got: {captured.err!r}"

    def test_main_warning_only_returns_zero_and_prints_warning(self, tmp_path, monkeypatch, capsys):
        """仅产生 WARNING（无 error）时 main() 返回 0 且把 warning 打印到 stdout（渐进部署不阻断契约）.

        契约来源：main() 只把各 check_* 的 error 聚合进 ``all_errors`` 并以非空返回 1；
        ``check_governance_id_glossary`` 返回的 warnings 仅以 GitHub Actions ``::warning::``
        注解打印（GDR-09 / DS-02 渐进部署），不参与退出码。本用例保留真实
        ``check_governance_id_glossary``（非 stub），用 tmp 夹具构造「仅 warning」输入，
        同时断言退出码为 0 与 warning 确实被输出——缺任一条即说明 warning 被误判成失败
        或 warning 被静默吞掉。
        """
        import check_docs_consistency as docs_check

        _stub_doc_checks_except(monkeypatch, "check_governance_id_glossary")
        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        glossary = gov_dir / "governance-ids.md"
        glossary.write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )
        warning_doc = tmp_path / "docs" / "patterns" / "warning_only_doc.md"
        warning_doc.parent.mkdir(parents=True)
        unregistered = _unregistered_id_sample("P2")
        warning_doc.write_text(f"本测试文档引用未登记 ID {unregistered}（仅触发 WARNING）。\n", encoding="utf-8")

        monkeypatch.setattr(docs_check, "GOVERNANCE_IDS_PATH", glossary)
        monkeypatch.setattr(docs_check, "ROOT", tmp_path)
        monkeypatch.setattr(docs_check, "CHECKED_DOCS", [warning_doc])

        assert docs_check.main() == 0, "warning-only 不应被误判为失败，退出码必须为 0"

        captured = capsys.readouterr()
        assert "::warning::" in captured.out, f"warning 注解应写入 stdout, got: {captured.out!r}"
        assert unregistered in captured.out, f"warning 应包含具体未登记 ID, got: {captured.out!r}"
        assert "未在 governance-ids.md 登记" in captured.out, f"warning 应说明未登记原因, got: {captured.out!r}"
        assert "[PASS]" in captured.out, f"warning-only 应输出 [PASS], got: {captured.out!r}"
        assert "[FAIL]" not in captured.err, f"warning-only 不应走失败路径, got: {captured.err!r}"

    def test_count_local_hooks_matches_config(self):
        """_count_local_hooks 返回 .pre-commit-config.yaml 实际 hook 数量。"""
        from check_docs_consistency import _count_local_hooks

        count = _count_local_hooks()
        assert count >= 8, f"Expected at least 8 local hooks, got {count}"

    def test_check_note_lazy_format_passes(self):
        """现有代码库所有 NOTE(lazy) 标记都含三要素（ceiling + upgrade）。"""
        from check_docs_consistency import check_note_lazy_format

        errors = check_note_lazy_format()
        assert errors == [], "NOTE(lazy) missing three-element format:\n  " + "\n  ".join(errors)


class TestNoteLazyFormatDetection:
    """C5 第二阶段 3a: NOTE(lazy) 三要素格式检查的纯函数测试。

    直接调用 _check_note_lazy_in_text 验证块识别与要素校验逻辑，
    避免构造临时 .py 文件的开销。
    """

    def test_single_line_all_elements(self):
        """单行格式：所有三要素在 NOTE(lazy): 同行。"""
        from check_docs_consistency import _check_note_lazy_in_text

        content = "# NOTE(lazy): except Exception 保留. ceiling: 38处策略层异常. upgrade: 策略层重构.\n"
        issues = _check_note_lazy_in_text(content)
        assert issues == [], f"Should not flag valid single-line NOTE(lazy): {issues}"

    def test_multiline_hash_comments(self):
        """多行 # 注释格式：ceiling/upgrade 在后续 # 注释行。"""
        from check_docs_consistency import _check_note_lazy_in_text

        content = (
            "# NOTE(lazy): _on_exit 不触发 state 变化.\n"
            "#   ceiling: exit cleanup 5s 窗口内 Retry 可点击.\n"
            "#   upgrade: 重写为 EXITING 状态时处理.\n"
        )
        issues = _check_note_lazy_in_text(content)
        assert issues == [], f"Should not flag valid multi-line # NOTE(lazy): {issues}"

    def test_docstring_multiline_format(self):
        """docstring 内多行格式：ceiling/upgrade 在后续 docstring 行。"""
        from check_docs_consistency import _check_note_lazy_in_text

        content = (
            '"""BacktestState.\n\n'
            "    NOTE(lazy): result 字段类型为 BacktestResult | None.\n"
            "    dataclass 领域对象, 内部含 pl.DataFrame/pl.Series.\n"
            "    ceiling: BacktestResult 拆解为 tuple[Row, ...] 需重写 Panel.\n"
            "    upgrade: BacktestResultPanel 接收 tuple[Row, ...] 时移除自定义 __eq__.\n"
            '    """\n'
        )
        issues = _check_note_lazy_in_text(content)
        assert issues == [], f"Should not flag valid docstring NOTE(lazy): {issues}"

    def test_missing_ceiling_flagged(self):
        """缺 ceiling: 应被标记。"""
        from check_docs_consistency import _check_note_lazy_in_text

        content = "# NOTE(lazy): xxx. upgrade: B.\n"
        issues = _check_note_lazy_in_text(content)
        assert len(issues) == 1, f"Should flag 1 issue, got {issues}"
        line_idx, missing = issues[0]
        assert "ceiling:" in missing, f"Should report missing ceiling:, got {missing}"

    def test_missing_upgrade_flagged(self):
        """缺 upgrade: 应被标记。"""
        from check_docs_consistency import _check_note_lazy_in_text

        content = "# NOTE(lazy): xxx. ceiling: A.\n"
        issues = _check_note_lazy_in_text(content)
        assert len(issues) == 1, f"Should flag 1 issue, got {issues}"
        line_idx, missing = issues[0]
        assert "upgrade:" in missing, f"Should report missing upgrade:, got {missing}"

    def test_missing_both_flagged(self):
        """缺 ceiling: 和 upgrade: 都应被标记。"""
        from check_docs_consistency import _check_note_lazy_in_text

        content = "# NOTE(lazy): xxx without ceiling or upgrade.\n"
        issues = _check_note_lazy_in_text(content)
        assert len(issues) == 1, f"Should flag 1 issue, got {issues}"
        _, missing = issues[0]
        assert "ceiling:" in missing and "upgrade:" in missing, f"Should report both missing, got {missing}"

    def test_todo_not_flagged(self):
        """# TODO: 不触发 NOTE(lazy) 检查。"""
        from check_docs_consistency import _check_note_lazy_in_text

        content = "# TODO: this is a todo without ceiling or upgrade.\n"
        issues = _check_note_lazy_in_text(content)
        assert issues == [], f"# TODO: should not be flagged as NOTE(lazy): {issues}"

    def test_note_lazy_in_fenced_code_block_not_flagged(self):
        """fenced code block 内的 NOTE(lazy) 不被检查（避免代码示例误判）。"""
        from check_docs_consistency import _check_note_lazy_in_text

        content = "Some markdown.\n\n```\n# NOTE(lazy): xxx without ceiling or upgrade.\n```\n"
        issues = _check_note_lazy_in_text(content)
        assert issues == [], f"NOTE(lazy) in fenced code block should not be flagged: {issues}"

    def test_two_independent_blocks_both_flagged(self):
        """两个 NOTE(lazy) 块各缺要素，应被独立标记。"""
        from check_docs_consistency import _check_note_lazy_in_text

        content = "# NOTE(lazy): a. upgrade: A.\n# NOTE(lazy): b. ceiling: B.\n"
        issues = _check_note_lazy_in_text(content)
        assert len(issues) == 2, f"Should flag 2 independent issues, got {issues}"
        missing_set = {tuple(missing) for _, missing in issues}
        assert ("ceiling:",) in missing_set, f"First block should miss ceiling:, got {issues}"
        assert ("upgrade:",) in missing_set, f"Second block should miss upgrade:, got {issues}"

    def test_note_lazy_block_truncated_at_next_note_lazy(self):
        """NOTE(lazy) 块在遇到下一个 NOTE(lazy): 时截断（避免吞下下一块要素）。"""
        from check_docs_consistency import _check_note_lazy_in_text

        # 第一个 NOTE(lazy) 缺 ceiling/upgrade，紧邻的第二个 NOTE(lazy) 有
        # 第一个块的扫描窗口应在第二个 NOTE(lazy) 行截断，所以第一个块仍应被标记为缺要素
        content = "# NOTE(lazy): first block missing both.\n# NOTE(lazy): second. ceiling: A. upgrade: B.\n"
        issues = _check_note_lazy_in_text(content)
        assert len(issues) == 1, f"First block should be flagged, second should not. Got: {issues}"
        _, missing = issues[0]
        assert "ceiling:" in missing and "upgrade:" in missing, f"First block should miss both, got {missing}"


class TestNoteLazyFormatRootLayout:
    """NOTE(lazy) 目录排除的布局级契约（基于相对 ROOT 的路径段）。

    根因回归：若用绝对路径 ``p.parts`` 判断 ``.worktrees`` 排除，开发根自身位于
    ``.worktrees/<name>`` 时全部文件都被误判为 worktree 副本而整体跳过，门禁形同虚设。
    """

    _INVALID_NOTE = "# NOTE(lazy): 缺少三要素的示例.\n"

    @classmethod
    def _write_invalid_note(cls, py_file: Path) -> None:
        py_file.parent.mkdir(parents=True, exist_ok=True)
        py_file.write_text(cls._INVALID_NOTE, encoding="utf-8")

    def test_plain_root_detects_violation(self, tmp_path, monkeypatch):
        """普通根布局（相对路径不含 .worktrees）：违规笔记必须被检出。"""
        from check_docs_consistency import check_note_lazy_format

        self._write_invalid_note(tmp_path / "pkg" / "bad.py")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)

        errors = check_note_lazy_format()
        assert len(errors) == 1, f"普通根布局应检出 1 条违规, got: {errors}"
        assert errors[0].startswith(f"{Path('pkg') / 'bad.py'}:1:"), f"错误应给出相对 ROOT 的路径, got: {errors[0]!r}"
        assert "ceiling:" in errors[0] and "upgrade:" in errors[0], f"应报缺失要素, got: {errors[0]!r}"

    def test_root_inside_worktree_detects_violation(self, tmp_path, monkeypatch):
        """根目录自身路径段含 .worktrees（模拟 worktree 内运行）：违规笔记仍须被检出。"""
        from check_docs_consistency import check_note_lazy_format

        worktree_root = tmp_path / ".worktrees" / "feature-x"
        self._write_invalid_note(worktree_root / "pkg" / "bad.py")
        monkeypatch.setattr("check_docs_consistency.ROOT", worktree_root)

        errors = check_note_lazy_format()
        assert len(errors) == 1, f"worktree 内运行不得整体跳过扫描, got: {errors}"
        assert errors[0].startswith(f"{Path('pkg') / 'bad.py'}:1:"), f"路径应相对 worktree 根, got: {errors[0]!r}"

    def test_nested_worktree_copy_skipped(self, tmp_path, monkeypatch):
        """根下真实 .worktrees 子目录副本：必须跳过，同一根内其他文件仍被检查。"""
        from check_docs_consistency import check_note_lazy_format

        self._write_invalid_note(tmp_path / "pkg" / "bad.py")
        self._write_invalid_note(tmp_path / ".worktrees" / "copy" / "pkg" / "bad.py")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)

        errors = check_note_lazy_format()
        assert len(errors) == 1, f"仅根下非 worktree 副本应被检查, got: {errors}"
        assert errors[0].startswith(f"{Path('pkg') / 'bad.py'}:1:"), f".worktrees 副本必须被排除, got: {errors[0]!r}"

    def test_rule_test_file_excluded(self, tmp_path, monkeypatch):
        """规则测试文件自身仍被排除（其演示文本不得成为违规），其他文件照常检查。"""
        from check_docs_consistency import check_note_lazy_format

        # D9 迁移：规则测试正本现位于 tests/docs/test_consistency.py
        self._write_invalid_note(tmp_path / "tests" / "docs" / "test_consistency.py")
        self._write_invalid_note(tmp_path / "pkg" / "bad.py")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)

        errors = check_note_lazy_format()
        assert len(errors) == 1, f"规则测试文件应被排除, got: {errors}"
        assert errors[0].startswith(f"{Path('pkg') / 'bad.py'}:1:"), f"仅非测试文件应被检查, got: {errors[0]!r}"


class TestDocsConsistencyScriptExtensions:
    """C5 第二阶段扩展：Windows 编码修复 / man/ 受检 / Flet 版本漂移 / 相对链接死链。

    覆盖 r6 检视报告 M4 修复项的契约测试。
    """

    def test_flet_best_practices_in_checked_docs(self):
        """man/flet-best-practices.md 应在 CHECKED_DOCS 中。"""
        from check_docs_consistency import CHECKED_DOCS, FLET_BEST_PRACTICES_PATH

        assert FLET_BEST_PRACTICES_PATH in CHECKED_DOCS, (
            f"FLET_BEST_PRACTICES_PATH should be in CHECKED_DOCS, got {CHECKED_DOCS}"
        )

    def test_utf8_reconfigure_no_error_on_import(self):
        """导入 check_docs_consistency 模块时 reconfigure stdout/stderr 不应抛异常。

        Windows 默认 GBK 终端下，若未 reconfigure，emoji（✅/❌）输出会触发 UnicodeEncodeError。
        模块加载时已调用 reconfigure(encoding="utf-8")，导入成功即证明不抛异常。
        """
        import importlib

        import check_docs_consistency

        # reload 重新执行模块级 reconfigure 代码，验证不抛异常
        importlib.reload(check_docs_consistency)

    def test_main_emoji_output_no_unicode_error(self):
        """main() 输出含 emoji（✅/❌）但不应触发 UnicodeEncodeError。

        无论 main() 返回 0 或 1，emoji 输出都不应触发 UnicodeEncodeError。
        """
        from check_docs_consistency import main

        try:
            main()
        except UnicodeEncodeError:
            pytest.fail("main() should not raise UnicodeEncodeError on emoji output")

    def test_relative_dead_links_detects_broken(self, tmp_path, monkeypatch):
        """man/ 目录下含 ./nonexistent.py 的文档应报死链。"""
        from check_docs_consistency import check_relative_dead_links

        # 构造 man/ 目录下的临时文档
        man_dir = tmp_path / "man"
        man_dir.mkdir()
        tmp_doc = man_dir / "test_doc.md"
        tmp_doc.write_text("# Test\n\n[link](./nonexistent.py)\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [tmp_doc])

        errors = check_relative_dead_links()
        assert len(errors) == 1, f"Should detect 1 broken link, got {errors}"
        assert "nonexistent.py" in errors[0]

    def test_relative_dead_links_valid_path(self, tmp_path, monkeypatch):
        """man/ 目录下含 ../ui/hooks.py 的文档不应报死链（ROOT/ui/hooks.py 存在）。"""
        from check_docs_consistency import check_relative_dead_links

        # 构造 man/ 目录下的临时文档，引用 ../ui/hooks.py
        man_dir = tmp_path / "man"
        man_dir.mkdir()
        # 创建 ui/hooks.py 文件
        ui_dir = tmp_path / "ui"
        ui_dir.mkdir()
        (ui_dir / "hooks.py").write_text("# stub\n", encoding="utf-8")

        tmp_doc = man_dir / "test_doc.md"
        tmp_doc.write_text("# Test\n\n[link](../ui/hooks.py)\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [tmp_doc])

        errors = check_relative_dead_links()
        assert errors == [], f"Should not flag valid relative link: {errors}"

    def test_relative_dead_links_skips_anchor_links(self, tmp_path, monkeypatch):
        """含锚点的链接（./file.md#section）不应被 check_relative_dead_links 检查。"""
        from check_docs_consistency import check_relative_dead_links

        tmp_doc = tmp_path / "test_doc.md"
        # 带锚点的链接，目标文件不存在，但应由 check_anchor_dead_links 处理
        tmp_doc.write_text("# Test\n\n[link](./nonexistent.md#section)\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [tmp_doc])

        errors = check_relative_dead_links()
        assert errors == [], f"Should not flag anchor links: {errors}"

    def test_flet_version_drift_detects_old_version(self, tmp_path, monkeypatch):
        """Flet 上下文中含 0.85.3（旧版本）的文档应被检测到。"""
        from check_docs_consistency import check_flet_version_drift

        tmp_doc = tmp_path / "test_doc.md"
        tmp_doc.write_text("# Test\n\nFlet 0.85.3 是当前版本。\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.FLET_VERSION_DOCS", [tmp_doc])

        errors = check_flet_version_drift()
        assert any("0.85.3" in e for e in errors), f"Should detect 0.85.3: {errors}"

    def test_flet_version_drift_detects_current_version(self, tmp_path, monkeypatch):
        """Flet 上下文中含 0.86.0（pyproject.toml 锁定版本）的文档也应被检测到。

        根据 spec「文档 SHALL NOT 硬编码 Flet 补丁版本号」，任何具体版本号都应报错。
        """
        from check_docs_consistency import check_flet_version_drift

        tmp_doc = tmp_path / "test_doc.md"
        tmp_doc.write_text("# Test\n\nFlet 0.86.0 是当前版本。\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.FLET_VERSION_DOCS", [tmp_doc])

        errors = check_flet_version_drift()
        assert any("0.86.0" in e for e in errors), f"Should detect 0.86.0: {errors}"

    def test_flet_version_drift_no_version_no_error(self, tmp_path, monkeypatch):
        """文档中无 Flet 关键词附近版本号时不报错。"""
        from check_docs_consistency import check_flet_version_drift

        tmp_doc = tmp_path / "test_doc.md"
        tmp_doc.write_text("# Test\n\n这是一个测试文档，无版本号。\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.FLET_VERSION_DOCS", [tmp_doc])

        errors = check_flet_version_drift()
        assert errors == [], f"Should not flag document without version: {errors}"

    def test_flet_version_drift_version_same_line_as_flet_keyword(self, tmp_path, monkeypatch):
        """版本号与 Flet 关键词同一行即拦截（行内任意距离，GOV-08 整行全量拦截消除字距依赖）。"""
        from check_docs_consistency import check_flet_version_drift

        tmp_doc = tmp_path / "test_doc.md"
        # 版本号与 Flet 关键词同行、相距超 50 字符仍应拦截（原窗口 50 字符启发式已废弃）
        content = "# Test\n\n" + "Flet 是一个框架。" + "x" * 60 + " 0.85.3 是某个版本。\n"
        tmp_doc.write_text(content, encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.FLET_VERSION_DOCS", [tmp_doc])

        errors = check_flet_version_drift()
        assert any("0.85.3" in e for e in errors), f"Should flag version on same line: {errors}"

    def test_flet_version_drift_lowercase_flet_keyword(self, tmp_path, monkeypatch):
        """小写 'flet' 关键词附近的版本号也应被检测到。"""
        from check_docs_consistency import check_flet_version_drift

        tmp_doc = tmp_path / "test_doc.md"
        tmp_doc.write_text("# Test\n\n使用 flet==0.85.3 进行开发。\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.FLET_VERSION_DOCS", [tmp_doc])

        errors = check_flet_version_drift()
        assert any("0.85.3" in e for e in errors), f"Should detect 0.85.3 near 'flet': {errors}"

    def test_flet_version_drift_detects_v_prefix_variant(self, tmp_path, monkeypatch):
        """Flet 上下文中含 v 前缀变体（如 v1.2.3）也应被检测到（对抗检视 GDR-06 P1）。"""
        from check_docs_consistency import check_flet_version_drift

        tmp_doc = tmp_path / "test_doc.md"
        tmp_doc.write_text("# Test\n\n升级到 Flet v1.2.3 修复问题。\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.FLET_VERSION_DOCS", [tmp_doc])

        errors = check_flet_version_drift()
        assert any("1.2.3" in e for e in errors), f"Should detect v-prefixed 1.2.3: {errors}"

    def test_flet_version_drift_detects_uppercase_v_prefix_variant(self, tmp_path, monkeypatch):
        """Flet 上下文中含大写 V 前缀变体（如 V1.2.3）也应被检测到。"""
        from check_docs_consistency import check_flet_version_drift

        tmp_doc = tmp_path / "test_doc.md"
        tmp_doc.write_text("# Test\n\n升级到 Flet V1.2.3 修复问题。\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.FLET_VERSION_DOCS", [tmp_doc])

        errors = check_flet_version_drift()
        assert any("1.2.3" in e for e in errors), f"Should detect uppercase V-prefixed 1.2.3: {errors}"


class TestRedlinesYamlConsistency:
    """C5 第二阶段 3b: redlines.yml 机器可读映射一致性校验 (ADR-0003 推翻 3b 决策后落地)。

    校验 docs/governance/redlines.yml 与 CLAUDE.md §3.1 红线表一致:
    - YAML 解析成功 + 含 redlines key
    - 每条红线含 6 字段 (id/title/description/enforcement/automation_coverage/human_review_required)
    - R 编号当前连续 (R1~R24, 无缺号/重号/跳号; 为 append-only 不复用语义的机器可验证子集)
    - CLAUDE.md §3.1 表格行数 = yml 条目数
    - CLAUDE.md §3.1 表格与 yml 两侧 ID 集合一致 (F04: 等行数替换/漏行不可逃逸)
    - automation_coverage 值合法 (full/partial/none) 且与 human_review_required 一致
    - CLAUDE.md §3.1 表格与 YAML 字段语义一致 (id/title/description/enforcement)
    - 构造缺 R15 的 yml 验证检测
    """

    def test_redlines_yaml_file_exists(self):
        """docs/governance/redlines.yml 文件存在 (ADR-0003 决策落地前置)."""
        from check_docs_consistency import REDLINES_YAML_PATH

        assert REDLINES_YAML_PATH.exists(), f"redlines.yml should exist at {REDLINES_YAML_PATH}"

    def test_redlines_yaml_parses_successfully(self):
        """redlines.yml 可被 yaml.safe_load 解析,且含 redlines key (list)."""
        import yaml

        from check_docs_consistency import REDLINES_YAML_PATH

        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        assert isinstance(data, dict), f"redlines.yml 顶层应为 dict, 实际 {type(data)}"
        assert "redlines" in data, "redlines.yml 顶层应含 'redlines' key"
        assert isinstance(data["redlines"], list), f"'redlines' 应为 list, 实际 {type(data['redlines'])}"
        assert len(data["redlines"]) > 0, "'redlines' 不应为空"

    def test_redline_fields_complete(self):
        """每条红线含全部必填字段 (由 REDLINE_REQUIRED_FIELDS 常量统一维护)."""
        import yaml

        from check_docs_consistency import REDLINES_YAML_PATH, REDLINE_REQUIRED_FIELDS

        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        for i, entry in enumerate(data["redlines"]):
            missing = REDLINE_REQUIRED_FIELDS - set(entry.keys())
            assert not missing, f"redlines[{i}] 缺字段: {missing}, 实际字段: {set(entry.keys())}"

    def test_redline_ids_are_sequential_append_only(self):
        """R 编号当前连续: R1, R2, ..., R_N, 无缺号/重号/跳号 (append-only 不复用的机器可验证子集)."""
        import re

        import yaml

        from check_docs_consistency import REDLINES_YAML_PATH

        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        ids = [entry["id"] for entry in data["redlines"]]
        # 校验格式: R\d+
        id_pattern = re.compile(r"^R(\d+)$")
        parsed_nums = []
        for rid in ids:
            m = id_pattern.match(rid)
            assert m, f"R 编号格式错误: {rid} (应为 R\\d+)"
            parsed_nums.append(int(m.group(1)))
        # 校验无重号
        assert len(parsed_nums) == len(set(parsed_nums)), f"R 编号有重号: {parsed_nums}"
        # 校验连续 append-only: 1, 2, ..., N
        expected = list(range(1, len(parsed_nums) + 1))
        assert parsed_nums == expected, f"R 编号不连续 append-only: 期望 {expected}, 实际 {parsed_nums}"

    def test_redlines_count_matches_claude_md_section_3_1_table(self):
        """CLAUDE.md §3.1 红线表行数 = redlines.yml 条目数.

        CLAUDE.md §3.1 表格中以 ``| R`` 开头的行计为红线行.
        """
        import yaml

        from check_docs_consistency import CLAUDE_PATH, REDLINES_YAML_PATH

        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        yml_count = len(data["redlines"])

        claude_content = CLAUDE_PATH.read_text(encoding="utf-8")
        # 提取 §3.1 红线表: 以 "| R" 开头 (markdown 表格行)
        # 格式: "| R1 | **架构越界** | ... |"
        r_lines = [line for line in claude_content.splitlines() if re.match(r"^\|\s*R\d+\s*\|", line)]
        assert len(r_lines) == yml_count, f"CLAUDE.md §3.1 表格行数 {len(r_lines)} != redlines.yml 条目数 {yml_count}"

    def test_check_redlines_yaml_consistency_passes(self):
        """check_redlines_yaml_consistency() 在当前 redlines.yml 状态下应返回空错误列表."""
        from check_docs_consistency import check_redlines_yaml_consistency

        errors = check_redlines_yaml_consistency()
        assert errors == [], "redlines.yml consistency check failed:\n  " + "\n  ".join(errors)

    def test_check_redline_range_consistency_passes(self):
        """当前受检文档（非 ADR 快照）的红线总数散文为 R1~R24，应与 redlines.yml 一致。"""
        from check_docs_consistency import check_redline_range_consistency

        errors = check_redline_range_consistency()
        assert errors == [], "Redline range consistency failed:\n  " + "\n  ".join(errors)

    def test_redline_range_consistency_detects_stale_range(self, tmp_path, monkeypatch):
        """非快照文档声明 R1~R18（滞后于实际 R24）时应报错（散文漏同步根因）。"""
        from check_docs_consistency import check_redline_range_consistency

        doc = tmp_path / "stale_range.md"
        doc.write_text("红线 R1~R18 为项目宪法核心\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [doc])
        errors = check_redline_range_consistency()
        assert any("R1~R18" in e and "R24" in e for e in errors), f"应报红线总数游标过期, got: {errors}"

    def test_redline_range_consistency_ignores_adr_snapshot(self, tmp_path, monkeypatch):
        """ADR 历史快照（R1~R18 为决策时点范围）不应被当前总数守卫误报。"""
        from check_docs_consistency import check_redline_range_consistency

        adr_dir = tmp_path / "adr"
        adr_dir.mkdir()
        doc = adr_dir / "0003-history.md"
        doc.write_text("红线 R1~R18 编号 append-only 检查\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [doc])
        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", adr_dir)
        errors = check_redline_range_consistency()
        assert errors == [], f"ADR 快照不应被误报, got: {errors}"

    def test_redline_range_consistency_ignores_changelog(self, tmp_path, monkeypatch):
        """CHANGELOG.md 为 release-please 自动生成历史, 含修复提交标题引用的旧红线范围(如"R1~R22 同步为 R1~R23"),
        不应被当前总数守卫误报(与治理 ID 检查对 CHANGELOG.md 的处理一致)。"""
        from check_docs_consistency import check_redline_range_consistency

        doc = tmp_path / "CHANGELOG.md"
        doc.write_text("历史提交: 红线 R1~R22 同步为 R1~R23 并补 project-profile R23 行\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [doc])
        errors = check_redline_range_consistency()
        assert errors == [], f"CHANGELOG 不应被误报, got: {errors}"

    def test_detects_missing_r15_in_yaml(self, tmp_path, monkeypatch):
        """构造缺 R15 的 yml, check_redlines_yaml_consistency() 应报错 (append-only 守护)."""
        import yaml

        from check_docs_consistency import check_redlines_yaml_consistency

        # 从真实 redlines.yml 读取并删除 R15, 写入临时 yml
        from check_docs_consistency import REDLINES_YAML_PATH

        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        data["redlines"] = [r for r in data["redlines"] if r["id"] != "R15"]
        tmp_yml = tmp_path / "redlines_missing_r15.yml"
        tmp_yml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

        # monkeypatch 路径常量指向临时 yml
        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", tmp_yml)

        errors = check_redlines_yaml_consistency()
        assert len(errors) > 0, "Should detect missing R15, got no errors"
        assert any("R15" in e for e in errors), f"Errors should mention R15, got: {errors}"

    def test_detects_invalid_automation_coverage_value(self, tmp_path, monkeypatch):
        """automation_coverage 值非法 (非 full/partial/none) → 报错."""
        import yaml

        from check_docs_consistency import REDLINES_YAML_PATH, check_redlines_yaml_consistency

        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        data["redlines"][0]["automation_coverage"] = "invalid_value"
        tmp_yml = tmp_path / "redlines_bad_coverage.yml"
        tmp_yml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", tmp_yml)

        errors = check_redlines_yaml_consistency()
        assert any("automation_coverage" in e and "非法" in e for e in errors), (
            f"应报 automation_coverage 值非法, got: {errors}"
        )

    def test_detects_partial_coverage_but_human_review_false(self, tmp_path, monkeypatch):
        """automation_coverage=partial 但 human_review_required=false → 报错."""
        import yaml

        from check_docs_consistency import REDLINES_YAML_PATH, check_redlines_yaml_consistency

        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        # R5: automation_coverage=none, human_review_required=true → 改为矛盾
        for entry in data["redlines"]:
            if entry["id"] == "R5":
                entry["automation_coverage"] = "partial"
                entry["human_review_required"] = False
        tmp_yml = tmp_path / "redlines_mismatch.yml"
        tmp_yml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", tmp_yml)

        errors = check_redlines_yaml_consistency()
        assert any("R5" in e and "human_review_required=false" in e for e in errors), (
            f"应报 partial+false 矛盾, got: {errors}"
        )

    def test_detects_full_coverage_but_human_review_true(self, tmp_path, monkeypatch):
        """automation_coverage=full 但 human_review_required=true → 报错."""
        import yaml

        from check_docs_consistency import REDLINES_YAML_PATH, check_redlines_yaml_consistency

        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        # R3: automation_coverage=full, human_review_required=false → 改为矛盾
        for entry in data["redlines"]:
            if entry["id"] == "R3":
                entry["automation_coverage"] = "full"
                entry["human_review_required"] = True
        tmp_yml = tmp_path / "redlines_mismatch.yml"
        tmp_yml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", tmp_yml)

        errors = check_redlines_yaml_consistency()
        assert any("R3" in e and "human_review_required=true" in e for e in errors), (
            f"应报 full+true 矛盾, got: {errors}"
        )

    def test_detects_claude_yaml_semantic_mismatch(self, tmp_path, monkeypatch):
        """CLAUDE.md 与 YAML 字段语义不一致 → 报错."""
        import yaml

        from check_docs_consistency import REDLINES_YAML_PATH, check_redlines_yaml_consistency

        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        # 篡改 R1 title 使其与 CLAUDE.md 不一致
        data["redlines"][0]["title"] = "篡改的标题"
        tmp_yml = tmp_path / "redlines_semantic_mismatch.yml"
        tmp_yml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", tmp_yml)

        errors = check_redlines_yaml_consistency()
        assert any("R1" in e and "不一致" in e for e in errors), f"应报 CLAUDE.md 与 YAML 字段不一致, got: {errors}"

    def test_redline_rule_type_valid(self):
        """每条红线 rule_type 应为合法值 (P2-11)."""
        import yaml

        from check_docs_consistency import REDLINES_YAML_PATH, RULE_TYPE_VALUES

        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        for entry in data["redlines"]:
            rule_type = entry.get("rule_type")
            assert rule_type in RULE_TYPE_VALUES, (
                f"redlines[{entry.get('id')}] rule_type 非法: {rule_type} (应为 {sorted(RULE_TYPE_VALUES)})"
            )

    def test_detects_invalid_rule_type(self, tmp_path, monkeypatch):
        """rule_type 值非法 (非 6 种合法类型) → 报错."""
        import yaml

        from check_docs_consistency import REDLINES_YAML_PATH, check_redlines_yaml_consistency

        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        data["redlines"][0]["rule_type"] = "INVALID_TYPE"
        tmp_yml = tmp_path / "redlines_bad_rule_type.yml"
        tmp_yml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", tmp_yml)

        errors = check_redlines_yaml_consistency()
        assert any("rule_type" in e and "非法" in e for e in errors), f"应报 rule_type 值非法, got: {errors}"

    def test_detects_exceptionable_linkage_violation(self, tmp_path, monkeypatch):
        """例外注册表引用的 rule_id 不是 EXCEPTIONABLE 规则 → 报错."""
        import yaml

        from check_docs_consistency import (
            REDLINES_YAML_PATH,
            check_redlines_yaml_consistency,
        )

        # 将 R1 改为 INVARIANT (非 EXCEPTIONABLE), 且构造 exceptions.yml 引用 R1
        # （真实 exceptions.yml 已有 EX-0001~EX-0015（GDR-01 补录）引用 R1，故本用例构造自包含 fixture，不依赖真实注册表）
        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        for entry in data["redlines"]:
            if entry["id"] == "R1":
                entry["rule_type"] = "INVARIANT"
        tmp_yml = tmp_path / "redlines_non_exceptionable.yml"
        tmp_yml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

        tmp_exc = tmp_path / "exceptions.yml"
        tmp_exc.write_text(
            yaml.safe_dump(
                {
                    "exceptions": [
                        {
                            "id": "EX-TEST-LINKAGE",
                            "rule_id": "R1",
                            "paths": ["ui/startup_views.py"],
                            "reason": "test fixture",
                            "owner": "test",
                            "approved_by": "test",
                            "removal_trigger": "test",
                            "verification": "test",
                        }
                    ]
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", tmp_yml)
        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", tmp_exc)

        errors = check_redlines_yaml_consistency()
        assert any("不是 EXCEPTIONABLE 规则" in e for e in errors), f"应报例外引用非 EXCEPTIONABLE 规则, got: {errors}"

    # === F04: 等行数替换 / 畸形行 / ID 集合一致性失败用例 ===

    @staticmethod
    def _claude_table_rows() -> list[str]:
        """从真实 CLAUDE.md 提取 §3.1 红线表行 (供 F04 用例篡改后构造临时文档)."""
        import re

        from check_docs_consistency import CLAUDE_PATH

        content = CLAUDE_PATH.read_text(encoding="utf-8")
        return [line for line in content.splitlines() if re.match(r"^\|\s*R\d+\s*\|", line)]

    def test_detects_equal_row_count_id_replacement(self, tmp_path, monkeypatch):
        """等行数替换 (R24 行替换为 R23 副本) 必须报错 (F04 核心逃逸路径)."""
        from check_docs_consistency import check_redlines_yaml_consistency

        rows = self._claude_table_rows()
        r23_row = next(line for line in rows if line.startswith("| R23"))
        replaced = [r23_row if line.startswith("| R24") else line for line in rows]
        assert len(replaced) == len(rows), "前置: 替换不应改变行数"
        tmp_claude = tmp_path / "CLAUDE_replaced.md"
        tmp_claude.write_text("\n".join(replaced) + "\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", tmp_claude)

        errors = check_redlines_yaml_consistency()
        assert any("重复" in e and "R23" in e for e in errors), f"应报 R23 重复, got: {errors}"
        assert any("缺失" in e and "R24" in e for e in errors), f"应报 R24 缺失, got: {errors}"

    def test_detects_abnormal_column_count_row(self, tmp_path, monkeypatch):
        """行数相等但存在列数异常行 (未转义管道符) 必须报错 (F04)."""
        from check_docs_consistency import check_redlines_yaml_consistency

        rows = self._claude_table_rows()
        corrupted = [line + " 意外管道 | 尾部 |" if line.startswith("| R1 ") else line for line in rows]
        assert len(corrupted) == len(rows), "前置: 篡改不应改变行数"
        tmp_claude = tmp_path / "CLAUDE_corrupted.md"
        tmp_claude.write_text("\n".join(corrupted) + "\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", tmp_claude)

        errors = check_redlines_yaml_consistency()
        assert any("列数异常" in e for e in errors), f"应报列数异常, got: {errors}"

    def test_detects_id_set_mismatch_extra_in_claude(self, tmp_path, monkeypatch):
        """CLAUDE.md 表含 yml 中不存在的 id (如 R99) 必须由集合断言报错 (F04)."""
        from check_docs_consistency import check_redlines_yaml_consistency

        rows = self._claude_table_rows()
        fake_row = "| R99 | **幽灵红线** | yml 中不存在的 id | 测试 |"
        tmp_claude = tmp_path / "CLAUDE_extra.md"
        tmp_claude.write_text("\n".join([*rows, fake_row]) + "\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", tmp_claude)

        errors = check_redlines_yaml_consistency()
        assert any("不存在的红线 id" in e and "R99" in e for e in errors), f"应报 R99 不在 yml, got: {errors}"

    # === _normalize_for_comparison 纯函数测试 ===

    def test_normalize_removes_bold_markers(self):
        """`**title**` → `title` (移除 markdown 粗体标记)."""
        from check_docs_consistency import _normalize_for_comparison

        assert _normalize_for_comparison("**title**") == "title"

    def test_normalize_removes_code_marks(self):
        """`` `code` `` → `code` (移除 markdown 行内代码标记)."""
        from check_docs_consistency import _normalize_for_comparison

        assert _normalize_for_comparison("`code`") == "code"

    def test_normalize_reverses_escaped_pipes(self):
        """`X \\| Y` → `X | Y` (反转义 markdown 表格转义管道符)."""
        from check_docs_consistency import _normalize_for_comparison

        assert _normalize_for_comparison("X \\| Y") == "X | Y"

    def test_normalize_removes_quotes(self):
        """`"value"` → `value`, `'value'` → `value` (移除两端引号)."""
        from check_docs_consistency import _normalize_for_comparison

        assert _normalize_for_comparison('"value"') == "value"
        assert _normalize_for_comparison("'value'") == "value"

    def test_normalize_strips_whitespace(self):
        """`  text  ` → `text` (strip 首尾空白)."""
        from check_docs_consistency import _normalize_for_comparison

        assert _normalize_for_comparison("  text  ") == "text"

    # === _parse_claude_redline_table 纯函数测试 ===

    def test_parse_typical_redline_row(self):
        """解析标准红线行, 验证 id/title/description/enforcement 正确提取."""
        from check_docs_consistency import _parse_claude_redline_table

        claude_content = "| R1 | **架构越界** | `core/` 导入任何其他层模块 | pre-commit（import-linter 4 条契约） |\n"
        result, errors = _parse_claude_redline_table(claude_content)
        assert errors == [], f"标准行不应报错, got: {errors}"
        assert "R1" in result
        assert result["R1"]["title"] == "架构越界"
        assert result["R1"]["description"] == "core/ 导入任何其他层模块"
        assert result["R1"]["enforcement"] == "pre-commit（import-linter 4 条契约）"

    def test_parse_escaped_pipe_in_description(self):
        """解析 R6 描述中的 `X \\| Y`, 验证转义管道符正确处理 (不分割字段)."""
        from check_docs_consistency import _parse_claude_redline_table

        claude_content = (
            "| R6 | **过时类型注解** | 使用 `Union[X, Y]` / `Optional[X]` "
            "(必须使用 `X \\| Y` / `X \\| None`) | ruff |\n"
        )
        result, errors = _parse_claude_redline_table(claude_content)
        assert errors == [], f"转义管道符不应报错, got: {errors}"
        assert "R6" in result
        assert result["R6"]["title"] == "过时类型注解"
        assert result["R6"]["description"] == "使用 Union[X, Y] / Optional[X] (必须使用 X | Y / X | None)"
        assert result["R6"]["enforcement"] == "ruff"

    def test_parse_rejects_duplicate_id(self):
        """重复 id 报错并保留首次出现 (F04: dict 覆盖写入会让等行数替换逃逸)."""
        from check_docs_consistency import _parse_claude_redline_table

        claude_content = "| R23 | **裸 UI token** | 原描述 | pre-commit |\n| R23 | **伪标题** | 伪描述 | 伪强制状态 |\n"
        result, errors = _parse_claude_redline_table(claude_content)
        assert any("重复" in e and "R23" in e for e in errors), f"应报 id 重复, got: {errors}"
        # 保留首次出现, 第二条不覆盖
        assert result["R23"]["title"] == "裸 UI token"

    def test_parse_rejects_missing_columns(self):
        """列数不足 (段数 < 6) 报错, 不静默跳过 (F04: 畸形行可被行数校验掩盖)."""
        from check_docs_consistency import _parse_claude_redline_table

        claude_content = "| R1 | **架构越界** | 只有三列内容 |\n"
        result, errors = _parse_claude_redline_table(claude_content)
        assert "R1" not in result
        assert any("列数异常" in e for e in errors), f"应报列数异常, got: {errors}"

    def test_parse_rejects_extra_columns(self):
        """描述列含未转义管道符 (段数 > 6) 报错, 不静默截断字段 (F04)."""
        from check_docs_consistency import _parse_claude_redline_table

        claude_content = "| R1 | **架构越界** | 描述 A | 描述 B | 强制状态 |\n"
        result, errors = _parse_claude_redline_table(claude_content)
        assert "R1" not in result
        assert any("列数异常" in e and "7 段" in e for e in errors), f"应报 7 段列数异常, got: {errors}"


class TestEnforcementMapping:
    """C5 第二阶段 3c: enforcement 字段与实际 hook/CI job 映射一致性校验 (ADR-0005).

    校验 docs/governance/redlines.yml 的 enforcement 字段中声称的守护机制
    实际配置存在且粗粒度可达 (9 个不变量 N1~N9).

    测试覆盖:
    - 纯函数 _extract_enforcement_keywords / _check_enforcement_invariants 正反例
    - 辅助函数 _check_precommit_hook / _extract_workflow_run_blocks / _check_gitleaks_scan_exists
    - 集成测试 check_enforcement_mapping() 在当前项目配置下通过
    - 漂移检测: monkeypatch 替换模块级路径常量构造临时配置
    """

    # === _extract_enforcement_keywords 纯函数测试 ===

    def test_extract_keywords_check_redlines(self):
        """enforcement 含 'check_redlines.py' 关键词被正确提取."""
        from check_docs_consistency import _extract_enforcement_keywords

        kws = _extract_enforcement_keywords("pre-commit（check_redlines.py）")
        assert "check_redlines.py" in kws

    def test_extract_keywords_multiple(self):
        """enforcement 含多个关键词 (如 '安全扫描 + 仅人工评审') 被全部提取."""
        from check_docs_consistency import _extract_enforcement_keywords

        kws = _extract_enforcement_keywords("安全扫描 + 仅人工评审")
        assert "安全扫描" in kws
        assert "仅人工评审" in kws

    def test_extract_keywords_pending(self):
        """enforcement 含 '待实现' 和 '暂缓' 被识别为 pending 关键词."""
        from check_docs_consistency import _extract_enforcement_keywords

        kws = _extract_enforcement_keywords("可自动化待实现（AST 检查，暂缓：误报风险高）")
        assert "待实现" in kws
        assert "暂缓" in kws

    def test_extract_keywords_ruff_word_boundary(self):
        """'ruff' 关键词使用 word boundary 匹配, 不误匹配 'scruffian'."""
        from check_docs_consistency import _extract_enforcement_keywords

        assert "ruff" in _extract_enforcement_keywords("ruff")
        assert "ruff" in _extract_enforcement_keywords("使用 ruff 检查")
        assert "ruff" not in _extract_enforcement_keywords("scruffian")
        assert "ruff" not in _extract_enforcement_keywords("scruffy")

    # === N1: check_redlines.py 不变量测试 ===

    def test_n1_check_redlines_keyword_without_hook(self):
        """N1: enforcement 含 'check_redlines.py' 但 redline-check hook 不存在 → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        env = EnforcementEnvironment(
            precommit_content="",  # 空 precommit → hook 不存在
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R4",
                "enforcement": "pre-commit（check_redlines.py）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R4" in e and "N1" in e for e in errors), f"应报 N1 错误, got: {errors}"

    def test_n1_check_redlines_keyword_with_hook_but_wrong_entry(self):
        """N1: enforcement 含 'check_redlines.py' 且 hook 存在但 entry 指向其他脚本 → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        precommit = """repos:
  - repo: local
    hooks:
      - id: redline-check
        name: Redline
        entry: python scripts/other_script.py
        language: system
"""
        env = EnforcementEnvironment(
            precommit_content=precommit,
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R4",
                "enforcement": "pre-commit（check_redlines.py）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R4" in e and "N1" in e for e in errors), f"应报 N1 entry 错误, got: {errors}"

    def test_n1_check_redlines_keyword_with_hook_and_correct_entry(self):
        """N1: enforcement 含 'check_redlines.py' 且 hook + entry + 脚本文件均正确 → 通过."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        precommit = """repos:
  - repo: local
    hooks:
      - id: redline-check
        name: Redline
        entry: python scripts/check_redlines.py
        language: system
"""
        env = EnforcementEnvironment(
            precommit_content=precommit,
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R4",
                "enforcement": "pre-commit（check_redlines.py）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert errors == [], f"N1 正例不应报错, got: {errors}"

    def test_r9_enforcement_triggers_n1_and_n4(self):
        """GDR-05: 真实 redlines.yml 中 R9 的 enforcement 包含 check_redlines.py 与安全扫描，均通过 N1 与 N4."""
        from check_docs_consistency import check_enforcement_mapping

        errors = check_enforcement_mapping()
        assert errors == [], f"check_enforcement_mapping 应通过, got: {errors}"

    def test_n1_check_redlines_script_missing(self):
        """N1: hook + entry 正确但 scripts/check_redlines.py 文件不存在 → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        precommit = """repos:
  - repo: local
    hooks:
      - id: redline-check
        name: Redline
        entry: python scripts/check_redlines.py
        language: system
"""
        env = EnforcementEnvironment(
            precommit_content=precommit,
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=False,  # 脚本文件不存在
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R4",
                "enforcement": "pre-commit（check_redlines.py）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R4" in e and "N1" in e and "文件不存在" in e for e in errors), f"应报 N1 脚本缺失, got: {errors}"

    # === N2: import-linter 不变量测试 ===

    def test_n2_import_linter_hook_missing(self):
        """N2: enforcement 含 'import-linter' 但 lint-imports hook 不存在 → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        env = EnforcementEnvironment(
            precommit_content="",  # 无 hook
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R1",
                "enforcement": "pre-commit（import-linter 4 条契约）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R1" in e and "N2" in e for e in errors), f"应报 N2 错误, got: {errors}"

    def test_n2_import_linter_wrong_entry(self):
        """N2: enforcement 含 'import-linter' 且 hook 存在但 entry 不含 lint-imports → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        precommit = """repos:
  - repo: local
    hooks:
      - id: lint-imports
        name: Lint Imports
        entry: python scripts/other_linter.py
        language: system
"""
        env = EnforcementEnvironment(
            precommit_content=precommit,
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R1",
                "enforcement": "pre-commit（import-linter 4 条契约）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R1" in e and "N2" in e for e in errors), f"应报 N2 entry 错误, got: {errors}"

    def test_n2_import_linter_no_contract_count_in_enforcement_skipped(self):
        """N2: enforcement 含 'import-linter' 但未含『N 条契约』描述 → 跳过数量校验 (不报错)."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        precommit = """repos:
  - repo: local
    hooks:
      - id: lint-imports
        name: Lint Imports
        entry: lint-imports
        language: system
"""
        env = EnforcementEnvironment(
            precommit_content=precommit,
            workflow_contents=(),
            pyproject_content="",  # 空 pyproject
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        # enforcement 不含 "N 条契约" → 跳过数量校验
        redlines = [
            {
                "id": "R1",
                "enforcement": "pre-commit（import-linter）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert errors == [], f"无契约数量描述时不应报 N2 数量错误, got: {errors}"

    def test_n2_import_linter_contract_count_mismatch(self):
        """N2: enforcement 声明 '4 条契约' 但 pyproject.toml 实际 3 条 → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        precommit = """repos:
  - repo: local
    hooks:
      - id: lint-imports
        name: Lint Imports
        entry: lint-imports
        language: system
"""
        pyproject = """[[tool.importlinter.contracts]]\nname = "c1"\n[[tool.importlinter.contracts]]\nname = "c2"\n[[tool.importlinter.contracts]]\nname = "c3"\n"""
        env = EnforcementEnvironment(
            precommit_content=precommit,
            workflow_contents=(),
            pyproject_content=pyproject,  # 3 条契约
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R1",
                "enforcement": "pre-commit（import-linter 4 条契约）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R1" in e and "N2" in e and "4" in e and "3" in e for e in errors), (
            f"应报 N2 数量不匹配, got: {errors}"
        )

    def test_n2_import_linter_contract_count_match(self):
        """N2: enforcement 声明 '4 条契约' 且 pyproject.toml 实际 4 条 → 通过."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        precommit = """repos:
  - repo: local
    hooks:
      - id: lint-imports
        name: Lint Imports
        entry: lint-imports
        language: system
"""
        pyproject = """[[tool.importlinter.contracts]]\nname = "c1"\n[[tool.importlinter.contracts]]\nname = "c2"\n[[tool.importlinter.contracts]]\nname = "c3"\n[[tool.importlinter.contracts]]\nname = "c4"\n"""
        env = EnforcementEnvironment(
            precommit_content=precommit,
            workflow_contents=(),
            pyproject_content=pyproject,  # 4 条契约
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R1",
                "enforcement": "pre-commit（import-linter 4 条契约）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert errors == [], f"N2 正例不应报错, got: {errors}"

    # === N3: ruff 不变量测试 (v3 §14.2.1 补齐) ===

    def test_n3_ruff_hook_missing(self):
        """N3: enforcement 含 'ruff' 但 ruff-check hook 不存在 → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        env = EnforcementEnvironment(
            precommit_content="",  # 无 hook
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [{"id": "R6", "enforcement": "ruff", "automation_coverage": "full", "human_review_required": False}]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R6" in e and "N3" in e for e in errors), f"应报 N3 错误, got: {errors}"

    def test_n3_ruff_hook_wrong_entry(self):
        """N3: enforcement 含 'ruff' 且 hook 存在但 entry 不含 ruff → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        precommit = """repos:
  - repo: local
    hooks:
      - id: ruff-check
        name: Ruff Check
        entry: python scripts/other_linter.py
        language: system
"""
        env = EnforcementEnvironment(
            precommit_content=precommit,
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [{"id": "R6", "enforcement": "ruff", "automation_coverage": "full", "human_review_required": False}]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R6" in e and "N3" in e for e in errors), f"应报 N3 entry 错误, got: {errors}"

    def test_n3_ruff_hook_correct(self):
        """N3: enforcement 含 'ruff' 且 hook + entry 正确 → 通过."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        precommit = """repos:
  - repo: local
    hooks:
      - id: ruff-check
        name: Ruff Check
        entry: python -m ruff check --fix
        language: system
"""
        env = EnforcementEnvironment(
            precommit_content=precommit,
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [{"id": "R6", "enforcement": "ruff", "automation_coverage": "full", "human_review_required": False}]
        errors = _check_enforcement_invariants(redlines, env)
        assert errors == [], f"N3 正例不应报错, got: {errors}"

    # === N4: 安全扫描不变量测试 (含 v3 §14.2.4 半配置反例) ===

    def test_n4_security_scan_requires_gitleaks_and_config(self):
        """N4: 安全扫描需同时存在 Gitleaks workflow 与 .gitleaks.toml."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        # 无 Gitleaks workflow + 无 config
        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=False,
        )
        redlines = [
            {
                "id": "R9",
                "enforcement": "安全扫描 + 仅人工评审",
                "automation_coverage": "partial",
                "human_review_required": True,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R9" in e and "N4" in e for e in errors), f"应报 N4 错误, got: {errors}"

    def test_n4_pip_audit_alone_not_security_scan_evidence(self):
        """N4: 仅存在 pip-audit 不应被当作 R9/R10 安全扫描证据."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        # workflow 只含 pip-audit, 不含 gitleaks/gitleaks-action
        workflow = """name: CI
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pip install pip-audit
      - run: pip-audit
"""
        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(workflow,),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R9",
                "enforcement": "安全扫描 + 仅人工评审",
                "automation_coverage": "partial",
                "human_review_required": True,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R9" in e and "N4" in e for e in errors), f"pip-audit 不应满足 N4, got: {errors}"

    def test_n4_gitleaks_workflow_exists_but_config_missing(self):
        """N4: Gitleaks workflow 存在但 .gitleaks.toml 缺失 → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        workflow = """name: Gitleaks
jobs:
  scan:
    steps:
      - uses: gitleaks/gitleaks-action@v2
"""
        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(workflow,),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=False,  # config 缺失
        )
        redlines = [
            {
                "id": "R9",
                "enforcement": "安全扫描 + 仅人工评审",
                "automation_coverage": "partial",
                "human_review_required": True,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R9" in e and "N4" in e for e in errors), f"半配置应报 N4, got: {errors}"

    def test_n4_gitleaks_config_exists_but_workflow_missing(self):
        """N4: .gitleaks.toml 存在但所有 workflow 均无 Gitleaks → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(),  # 无 workflow
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,  # config 存在
        )
        redlines = [
            {
                "id": "R9",
                "enforcement": "安全扫描 + 仅人工评审",
                "automation_coverage": "partial",
                "human_review_required": True,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R9" in e and "N4" in e for e in errors), f"半配置应报 N4, got: {errors}"

    # === N5: CI-test 不变量测试 ===

    def test_n5_pytest_only_matches_run_command_block(self):
        """N5: pytest 只在 run: 命令块中出现时才算 CI-test 证据."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        # workflow 含 pytest in run block → 应通过
        workflow = """name: CI
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: python -m pytest tests/unit/
"""
        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(workflow,),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R2",
                "enforcement": "CI-test（全量，asyncio 相关测试）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert errors == [], f"N5 正例不应报错, got: {errors}"

        # 无 pytest in run block → 应报错
        env2 = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(),  # 无 workflow
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        errors2 = _check_enforcement_invariants(redlines, env2)
        assert any("R2" in e and "N5" in e for e in errors2), f"无 pytest 应报 N5, got: {errors2}"

    def test_n5_pytest_in_cache_step_name_does_not_satisfy_ci_test(self):
        """N5: pytest 只出现在 step 名称或 cache key 中时, 不应满足 CI-test 映射."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        # pytest 只出现在 step name 和 cache key, 不在 run: 命令块
        workflow = """name: CI
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Cache pytest
        uses: actions/cache@v3
        with:
          path: .pytest_cache
          key: pytest-${{ runner.os }}
"""
        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(workflow,),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R2",
                "enforcement": "CI-test（全量，asyncio 相关测试）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R2" in e and "N5" in e for e in errors), f"step name 中的 pytest 不应满足 N5, got: {errors}"

    def test_n5_pip_install_pytest_in_run_block_does_not_satisfy_ci_test(self):
        """N5: run: 块中含 'pip install pytest' → 不应被误判为满足 CI-test 映射.

        真实场景: ci_cd.yml:314 含 'pip install playwright pytest-playwright'.
        验证 'pip install pytest' 中的 pytest 不会被误匹配 (正则要求 pytest 在行首).
        """
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        workflow = """name: CI
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pip install pytest
      - run: pip install pytest-playwright
"""
        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(workflow,),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R2",
                "enforcement": "CI-test（全量，asyncio 相关测试）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R2" in e and "N5" in e for e in errors), f"pip install pytest 不应满足 N5, got: {errors}"

    # === N6~N9: human_review_required 一致性测试 ===

    def test_n6_human_review_keyword_mismatch(self):
        """N6: automation_coverage != full 但 human_review_required=false → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {"id": "R5", "enforcement": "仅人工评审", "automation_coverage": "partial", "human_review_required": False}
        ]  # 矛盾
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R5" in e and "N6" in e for e in errors), f"应报 N6 错误, got: {errors}"

    def test_n7_pending_keyword_mismatch(self):
        """N7: enforcement 含 '待实现' 但 automation_coverage != none → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R16",
                "enforcement": "可自动化待实现",
                "automation_coverage": "partial",
                "human_review_required": True,
            }
        ]  # 矛盾
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R16" in e and "N7" in e for e in errors), f"应报 N7 错误, got: {errors}"

    def test_n7_pending_keyword_with_human_review_false(self):
        """N7: enforcement 含 '待实现', automation_coverage=none 但 human_review_required=false → 报错.

        R16 特化守护: 待实现关键词要求 automation_coverage=none 且 human_review_required=true,
        human_review_required=false 违反 N7 (同时也违反 N6).
        """
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R16",
                "enforcement": "可自动化待实现",
                "automation_coverage": "none",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R16" in e and "N7" in e for e in errors), f"应报 N7 错误, got: {errors}"

    def test_n8_reverse_invariant_violation(self):
        """N8: human_review_required=true 但 automation_coverage=full → 报错."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R5",
                "enforcement": "pre-commit（some-hook）",
                "automation_coverage": "full",
                "human_review_required": True,
            }
        ]  # 矛盾
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R5" in e and "N8" in e for e in errors), f"应报 N8 错误, got: {errors}"

    def test_n9_deleted_no_duplicate_with_n6(self):
        """N9 已在实施后检视中删除（与 N6 触发条件等价）：相同场景仅 N6 报错，无 N9 错误."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {"id": "R5", "enforcement": "仅人工评审", "automation_coverage": "partial", "human_review_required": False}
        ]  # 矛盾
        errors = _check_enforcement_invariants(redlines, env)
        # N6 应报错（automation_coverage='partial' != full 但 human_review_required=false）
        assert any("R5" in e and "N6" in e for e in errors), f"应报 N6 错误, got: {errors}"
        # N9 已删除，不应出现 N9 错误
        assert not any("N9" in e for e in errors), f"N9 已删除不应报错, got: {errors}"

    def test_missing_human_review_required_field_skipped(self):
        """yml 条目缺 human_review_required 字段时 N6~N8 跳过 (由 3b 守护字段完整性)."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        # 缺 human_review_required 字段 → N6~N8 跳过 (不报 N6/N7/N8 错误)
        redlines = [{"id": "R5", "enforcement": "仅人工评审"}]  # 无 human_review_required
        errors = _check_enforcement_invariants(redlines, env)
        n6_to_n8_errors = [e for e in errors if "N6" in e or "N7" in e or "N8" in e]
        assert n6_to_n8_errors == [], f"字段缺失时应跳过 N6~N8, got: {n6_to_n8_errors}"

    # === v3 §14.2.7 R9 多关键词 + R16 双 pending 特例 ===

    def test_n4_and_n6_both_checked_for_r9_style_enforcement(self):
        """R9 风格 enforcement='安全扫描 + 仅人工评审' 触发 N4 + N6 双重校验.

        构造 Gitleaks 缺失场景: N4 报错, N6 通过 (human_review_required=true).
        """
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(),  # 无 Gitleaks workflow
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R9",
                "enforcement": "安全扫描 + 仅人工评审",
                "automation_coverage": "partial",
                "human_review_required": True,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert any("R9" in e and "N4" in e for e in errors), f"应报 N4, got: {errors}"
        # N6 应通过 (automation_coverage='partial' != full, human_review_required=true 一致)
        assert not any("R9" in e and "N6" in e for e in errors), f"不应报 N6, got: {errors}"

    def test_r16_dual_pending_keywords_passes_n7(self):
        """R16 enforcement='可自动化待实现（AST 检查，暂缓：误报风险高）'
        同时含 '待实现' 和 '暂缓', automation_coverage=none, human_review_required=true → N7 通过 (不报错).
        """
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R16",
                "enforcement": "可自动化待实现（AST 检查，暂缓：误报风险高）",
                "automation_coverage": "none",
                "human_review_required": True,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        n7_errors = [e for e in errors if "R16" in e and "N7" in e]
        assert n7_errors == [], f"R16 双 pending 特例不应报 N7, got: {n7_errors}"

    # === _extract_workflow_run_blocks 辅助函数单测 (v3 §14.2.6) ===

    def test_extract_workflow_run_blocks_excludes_step_names(self):
        """_extract_workflow_run_blocks() 不应纳入 step name 行 (只含 run: 命令块)."""
        from check_docs_consistency import _extract_workflow_run_blocks

        workflow = """name: CI
jobs:
  test:
    steps:
      - name: Run pytest tests
        run: pytest tests/
      - name: Cache pytest
        uses: actions/cache@v3
"""
        blocks = _extract_workflow_run_blocks(workflow)
        # 应只提取 1 个 block: 'pytest tests/'
        assert len(blocks) == 1, f"应提取 1 个 run block, got {len(blocks)}: {blocks}"
        assert "pytest tests/" in blocks[0]
        # step name 中的 'Run pytest tests' 不应出现在任何 block 中
        for block in blocks:
            assert "Run pytest tests" not in block, f"step name 不应被提取: {block}"
            assert "Cache pytest" not in block, f"step name 不应被提取: {block}"

    def test_extract_workflow_run_blocks_handles_four_yaml_styles(self):
        """_extract_workflow_run_blocks() 必须覆盖 4 种 YAML 写法:
        1. run: pytest (单行无引号)
        2. run: python -m pytest tests/unit/ (单行带参数)
        3. run: | + 多行命令块 (块状字面量)
        4. run: >- + 多行折叠块 (折叠去尾换行)
        """
        from check_docs_consistency import _extract_workflow_run_blocks

        workflow = """name: CI
jobs:
  test1:
    steps:
      - run: pytest
  test2:
    steps:
      - run: python -m pytest tests/unit/
  test3:
    steps:
      - run: |
          set -e
          python -m pytest tests/unit/
  test4:
    steps:
      - run: >-
          set -e
          pytest tests/integration/
"""
        blocks = _extract_workflow_run_blocks(workflow)
        # 应提取 4 个 block，按出现顺序对应 4 种 YAML 风格
        assert len(blocks) == 4, f"应提取 4 个 run block, got {len(blocks)}: {blocks}"
        # 风格 1: 单行无引号 → block 内容 = 'pytest'
        assert blocks[0] == "pytest", f"blocks[0] 应为 'pytest', got: {blocks[0]!r}"
        # 风格 2: 单行带参数 → block 内容 = 'python -m pytest tests/unit/'
        assert blocks[1] == "python -m pytest tests/unit/", f"blocks[1] 错误, got: {blocks[1]!r}"
        # 风格 3: 块状字面量 → block 含 'set -e' 和 'python -m pytest tests/unit/'
        assert "set -e" in blocks[2], f"blocks[2] 应含 'set -e', got: {blocks[2]!r}"
        assert "python -m pytest tests/unit/" in blocks[2], f"blocks[2] 应含 pytest 命令, got: {blocks[2]!r}"
        # 风格 4: 折叠块 → block 含 'set -e' 和 'pytest tests/integration/'
        assert "set -e" in blocks[3], f"blocks[3] 应含 'set -e', got: {blocks[3]!r}"
        assert "pytest tests/integration/" in blocks[3], f"blocks[3] 应含 pytest 命令, got: {blocks[3]!r}"

    def test_n5_four_yaml_styles_all_satisfy_ci_test(self):
        """N5 端到端: 4 种 YAML 风格的 pytest 命令都应让 N5 通过 (不报错)."""
        from check_docs_consistency import (
            EnforcementEnvironment,
            _check_enforcement_invariants,
        )

        # 4 种 YAML 风格各一个 workflow，都含 pytest 命令
        workflow = """name: CI
jobs:
  test1:
    steps:
      - run: pytest
  test2:
    steps:
      - run: python -m pytest tests/unit/
  test3:
    steps:
      - run: |
          set -e
          python -m pytest tests/unit/
  test4:
    steps:
      - run: >-
          set -e
          pytest tests/integration/
"""
        env = EnforcementEnvironment(
            precommit_content="",
            workflow_contents=(workflow,),
            pyproject_content="",
            check_redlines_script_exists=True,
            gitleaks_config_exists=True,
        )
        redlines = [
            {
                "id": "R2",
                "enforcement": "CI-test（全量，asyncio 相关测试）",
                "automation_coverage": "full",
                "human_review_required": False,
            }
        ]
        errors = _check_enforcement_invariants(redlines, env)
        assert errors == [], f"4 种 YAML 风格都含 pytest，N5 不应报错, got: {errors}"

    # === 集成测试: 真实项目配置 ===

    def test_check_enforcement_mapping_passes(self):
        """当前项目配置下 check_enforcement_mapping() 应返回空错误列表."""
        from check_docs_consistency import check_enforcement_mapping

        errors = check_enforcement_mapping()
        assert errors == [], "当前项目配置应通过 3c 校验, 失败:\n  " + "\n  ".join(errors)

    # === 漂移检测: monkeypatch 构造临时配置 ===

    def test_detects_deleted_redline_check_hook(self, tmp_path, monkeypatch):
        """构造缺失 redline-check hook 的 .pre-commit-config.yaml → 应报错 (N1)."""
        from check_docs_consistency import check_enforcement_mapping

        # 真实 redlines.yml (含 R4 含 'check_redlines.py')
        from check_docs_consistency import REDLINES_YAML_PATH

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", REDLINES_YAML_PATH)

        # 构造无 redline-check hook 的 precommit
        precommit = """repos:
  - repo: local
    hooks:
      - id: ruff-check
        name: Ruff Check
        entry: python -m ruff check --fix
        language: system
"""
        tmp_precommit = tmp_path / ".pre-commit-config.yaml"
        tmp_precommit.write_text(precommit, encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.PRECOMMIT_PATH", tmp_precommit)

        errors = check_enforcement_mapping()
        assert any("N1" in e for e in errors), f"应检测到 redline-check hook 缺失, got: {errors}"

    def test_detects_wrong_hook_entry(self, tmp_path, monkeypatch):
        """构造 redline-check hook 但 entry 指向其他脚本 → 应报错 (N1)."""
        from check_docs_consistency import check_enforcement_mapping

        from check_docs_consistency import REDLINES_YAML_PATH

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", REDLINES_YAML_PATH)

        # entry 指向 other_script.py 而非 check_redlines.py
        precommit = """repos:
  - repo: local
    hooks:
      - id: redline-check
        name: Redline
        entry: python scripts/other_script.py
        language: system
"""
        tmp_precommit = tmp_path / ".pre-commit-config.yaml"
        tmp_precommit.write_text(precommit, encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.PRECOMMIT_PATH", tmp_precommit)

        errors = check_enforcement_mapping()
        assert any("N1" in e for e in errors), f"应检测到 entry 篡改, got: {errors}"

    def test_detects_gitleaks_removed_from_all_workflows(self, tmp_path, monkeypatch):
        """构造全部 workflow 文件缺失 Gitleaks → 应报错 (N4, R9/R10 enforcement 含 '安全扫描')."""
        from check_docs_consistency import check_enforcement_mapping

        from check_docs_consistency import REDLINES_YAML_PATH

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", REDLINES_YAML_PATH)

        # 构造无 Gitleaks 的 workflow 目录
        workflows_dir = tmp_path / "workflows"
        workflows_dir.mkdir()
        (workflows_dir / "ci.yml").write_text(
            "name: CI\njobs:\n  test:\n    steps:\n      - run: pytest\n", encoding="utf-8"
        )
        monkeypatch.setattr("check_docs_consistency.CI_WORKFLOW_DIR", workflows_dir)

        errors = check_enforcement_mapping()
        assert any("N4" in e for e in errors), f"应检测到 Gitleaks 缺失, got: {errors}"

    def test_detects_gitleaks_moved_to_security_workflow(self, tmp_path, monkeypatch):
        """Gitleaks 从 ci_cd.yml 迁移到 security.yml → 不应报错 (glob 扫描全部 workflow)."""
        from check_docs_consistency import check_enforcement_mapping

        from check_docs_consistency import REDLINES_YAML_PATH

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", REDLINES_YAML_PATH)

        # Gitleaks 在 security.yml 而非 ci.yml
        workflows_dir = tmp_path / "workflows"
        workflows_dir.mkdir()
        (workflows_dir / "ci.yml").write_text(
            "name: CI\njobs:\n  test:\n    steps:\n      - run: pytest\n", encoding="utf-8"
        )
        (workflows_dir / "security.yml").write_text(
            "name: Gitleaks\njobs:\n  scan:\n    steps:\n      - uses: gitleaks/gitleaks-action@v2\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CI_WORKFLOW_DIR", workflows_dir)
        # gitleaks config 存在
        tmp_config = tmp_path / ".gitleaks.toml"
        tmp_config.write_text("[allowlist]\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.GITLEAKS_CONFIG_PATH", tmp_config)

        errors = check_enforcement_mapping()
        n4_errors = [e for e in errors if "N4" in e]
        assert n4_errors == [], f"Gitleaks 迁移到 security.yml 不应报 N4, got: {n4_errors}"

    def test_detects_gitleaks_moved_to_yaml_extension_workflow(self, tmp_path, monkeypatch):
        """Gitleaks 迁移到 security.yaml (非 .yml) → 不应报错 (glob 双模式扫描, v3 §14.2.5)."""
        from check_docs_consistency import check_enforcement_mapping

        from check_docs_consistency import REDLINES_YAML_PATH

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", REDLINES_YAML_PATH)

        workflows_dir = tmp_path / "workflows"
        workflows_dir.mkdir()
        (workflows_dir / "ci.yml").write_text(
            "name: CI\njobs:\n  test:\n    steps:\n      - run: pytest\n", encoding="utf-8"
        )
        # security.yaml (注意 .yaml 扩展名)
        (workflows_dir / "security.yaml").write_text(
            "name: Gitleaks\njobs:\n  scan:\n    steps:\n      - uses: gitleaks/gitleaks-action@v2\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CI_WORKFLOW_DIR", workflows_dir)
        tmp_config = tmp_path / ".gitleaks.toml"
        tmp_config.write_text("[allowlist]\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.GITLEAKS_CONFIG_PATH", tmp_config)

        errors = check_enforcement_mapping()
        n4_errors = [e for e in errors if "N4" in e]
        assert n4_errors == [], f"Gitleaks 迁移到 .yaml 不应报 N4, got: {n4_errors}"

    def test_detects_pytest_removed_from_all_workflows(self, tmp_path, monkeypatch):
        """构造全部 workflow run: 命令块缺失 pytest → 应报错 (N5, R2/R7/R8 enforcement 含 'CI-test')."""
        from check_docs_consistency import check_enforcement_mapping

        from check_docs_consistency import REDLINES_YAML_PATH

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", REDLINES_YAML_PATH)

        # workflow 只含 ruff 命令, 无 pytest
        workflows_dir = tmp_path / "workflows"
        workflows_dir.mkdir()
        (workflows_dir / "ci.yml").write_text(
            "name: CI\njobs:\n  test:\n    steps:\n      - run: ruff check .\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CI_WORKFLOW_DIR", workflows_dir)

        errors = check_enforcement_mapping()
        assert any("N5" in e for e in errors), f"应检测到 pytest 缺失, got: {errors}"


class TestEnforcementReverseCoverage:
    """DS-11 反向不变量: check_redlines.py 实际执行的 check_* 必须全部在 redlines.yml 登记.

    测试覆盖:
    - 纯函数 _extract_redline_check_calls 正反例（提取 main() / _run_checks() 中 check_* 调用名）
    - 集成测试 check_enforcement_reverse_coverage() 在当前项目配置下通过
    - 漂移检测: monkeypatch 替换 REDLINES_YAML_PATH 构造缺登记红线的反例
    """

    def test_extract_main_check_calls(self):
        """提取 check_redlines.py main() 中所有 check_* 调用名."""
        from check_docs_consistency import _extract_redline_check_calls

        source = (
            "def main() -> int:\n"
            '    checks = [("R4 SQL 注入", check_R4()), ("R12 数据表未注册", check_R12())]\n'
            "    check_R4_fstring_sql()\n"
            "    return 0\n"
        )
        assert _extract_redline_check_calls(source) == {"check_R4", "check_R12", "check_R4_fstring_sql"}

    def test_extract_ignores_non_main(self):
        """未定义入口函数时返回空集合."""
        from check_docs_consistency import _extract_redline_check_calls

        assert _extract_redline_check_calls("def other():\n    check_R4()\n") == set()

    def test_extract_follows_run_checks_wrapper(self):
        """main() 仅做失败关闭包装时，检查体位于 _run_checks() 仍应被提取."""
        from check_docs_consistency import _extract_redline_check_calls

        source = (
            "def _run_checks() -> int:\n    check_R22()\n    return 0\n\ndef main() -> int:\n    return _run_checks()\n"
        )
        assert _extract_redline_check_calls(source) == {"check_R22"}

    def test_extract_ignores_non_check_calls(self):
        """非 check_ 前缀的调用不应被提取."""
        from check_docs_consistency import _extract_redline_check_calls

        source = "def main() -> int:\n    configuration()\n    check_R4()\n    return 0\n"
        assert _extract_redline_check_calls(source) == {"check_R4"}

    def test_real_project_passes(self):
        """当前项目 check_redlines.py 全部 check_* 均已在 redlines.yml 登记."""
        from check_docs_consistency import check_enforcement_reverse_coverage

        errors = check_enforcement_reverse_coverage()
        assert errors == [], f"反向不变量应通过, got: {errors}"

    def test_unregistered_check_fails(self, tmp_path, monkeypatch):
        """redlines.yml 缺登记某 check_* 时应报错."""
        from check_docs_consistency import check_enforcement_reverse_coverage

        # 用只含 R4(登记 check_R4) 的最小清单替代 redlines.yml
        fake_yml = tmp_path / "redlines.yml"
        fake_yml.write_text(
            "redlines:\n"
            "  - id: R4\n"
            "    title: SQL 注入\n"
            "    description: d\n"
            "    enforcement: pre-commit（check_redlines.py）\n"
            "    checks:\n"
            "      - check_R4\n"
            "    automation_coverage: partial\n"
            "    human_review_required: true\n"
            "    rule_type: INVARIANT\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", fake_yml)

        errors = check_enforcement_reverse_coverage()
        # 实际项目 check_redlines.py 含 check_R12 等多个 check_*, 应报告未登记
        assert any("未在 redlines.yml 登记" in e for e in errors), f"应检测到未登记检查, got: {errors}"

    def test_registered_via_enforcement_text(self, tmp_path, monkeypatch):
        """check_* 名称内联于 enforcement 文本亦视为已登记（R23 模式）."""
        from check_docs_consistency import check_enforcement_reverse_coverage

        # 用最小 check_redlines.py 保证只测登记来源逻辑
        check_src = tmp_path / "check_redlines.py"
        check_src.write_text(
            "def main():\n    checks = [('x', check_R_no_bare_ft_colors_in_ui())]\n    return 0\n",
            encoding="utf-8",
        )
        fake_yml = tmp_path / "redlines.yml"
        fake_yml.write_text(
            "redlines:\n"
            "  - id: R23\n"
            "    title: 裸 UI token\n"
            "    description: d\n"
            "    enforcement: pre-commit（check_redlines.py：check_R_no_bare_ft_colors_in_ui）\n"
            "    automation_coverage: partial\n"
            "    human_review_required: true\n"
            "    rule_type: NEW_CODE\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", fake_yml)
        monkeypatch.setattr("check_docs_consistency.CHECK_REDLINES_SCRIPT_PATH", check_src)

        errors = check_enforcement_reverse_coverage()
        assert errors == [], f"enforcement 文本提及应视为已登记, got: {errors}"

    def test_second_direction_orphan_fails(self, tmp_path, monkeypatch):
        """yml checks 登记但脚本未实现/未调用 → 第二方向报错（GATE-03/GOV-11，无孤儿登记）。"""
        from check_docs_consistency import check_enforcement_reverse_coverage

        check_src = tmp_path / "check_redlines.py"
        check_src.write_text("def main():\n    checks = [('x', check_R4())]\n    return 0\n", encoding="utf-8")
        fake_yml = tmp_path / "redlines.yml"
        fake_yml.write_text(
            "redlines:\n"
            "  - id: R4\n"
            "    title: SQL 注入\n"
            "    description: d\n"
            "    enforcement: pre-commit（check_redlines.py）\n"
            "    checks:\n"
            "      - check_R4\n"
            "      - check_planned_orphan\n"
            "    automation_coverage: partial\n"
            "    human_review_required: true\n"
            "    rule_type: INVARIANT\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", fake_yml)
        monkeypatch.setattr("check_docs_consistency.CHECK_REDLINES_SCRIPT_PATH", check_src)

        errors = check_enforcement_reverse_coverage()
        assert any("check_planned_orphan" in e for e in errors), f"应检出孤儿登记, got: {errors}"


class TestFletHubCompleteness:
    """Flet 入口完整性检查（spec §11.1 + §11.2 + §11.3 + §11.4）。

    验证 docs/flet/README.md 作为唯一导航入口的完整性：
    - 动态发现 docs/flet/*.md 全部纳入 CHECKED_DOCS
    - README 覆盖全部专题文档（无遗漏）
    - README 不引用不存在的专题（无幽灵链接）
    - 带锚点的缺失 Markdown 文件会被报告（§11.3 修复验证）
    - man/flet-best-practices.md 只指向 README（不含子文档深链接）
    - Flet 四包版本一致（flet / flet-desktop / flet-charts / flet-mcp）
    """

    def test_flet_readme_in_checked_docs(self):
        """docs/flet/README.md 应在 CHECKED_DOCS 中（通过 FLET_DOCS_PATHS 动态发现）。"""
        from check_docs_consistency import CHECKED_DOCS, FLET_HUB_PATH

        assert FLET_HUB_PATH in CHECKED_DOCS, (
            f"FLET_HUB_PATH {FLET_HUB_PATH} not in CHECKED_DOCS, "
            f"FLET_DOCS_PATHS should dynamically discover docs/flet/README.md"
        )

    def test_mcp_usage_in_checked_docs(self):
        """docs/flet/mcp-usage.md 应在 CHECKED_DOCS 中（通过 FLET_DOCS_PATHS 动态发现）。"""
        from check_docs_consistency import CHECKED_DOCS

        mcp_usage_path = ROOT / "docs" / "flet" / "mcp-usage.md"
        assert mcp_usage_path in CHECKED_DOCS, (
            "docs/flet/mcp-usage.md not in CHECKED_DOCS, FLET_DOCS_PATHS should dynamically discover all docs/flet/*.md"
        )

    def test_ui_ux_best_practices_in_checked_docs(self):
        """docs/flet/ui-ux-best-practices.md 应在 CHECKED_DOCS 中（新增专题自动纳入门禁）。"""
        from check_docs_consistency import CHECKED_DOCS

        ui_ux_path = ROOT / "docs" / "flet" / "ui-ux-best-practices.md"
        assert ui_ux_path in CHECKED_DOCS, (
            "docs/flet/ui-ux-best-practices.md not in CHECKED_DOCS, "
            "FLET_DOCS_PATHS should dynamically discover all docs/flet/*.md"
        )

    def test_canvaskit_e2e_guide_in_checked_docs(self):
        """docs/flet/canvaskit-rendering-e2e-guide.md 应在 CHECKED_DOCS 中。"""
        from check_docs_consistency import CHECKED_DOCS

        canvaskit_path = ROOT / "docs" / "flet" / "canvaskit-rendering-e2e-guide.md"
        assert canvaskit_path in CHECKED_DOCS, (
            "docs/flet/canvaskit-rendering-e2e-guide.md not in CHECKED_DOCS, "
            "FLET_DOCS_PATHS should dynamically discover all docs/flet/*.md"
        )

    def test_flet_docs_paths_matches_glob(self):
        """FLET_DOCS_PATHS 应与 sorted(docs/flet/*.md) 实际集合一致（动态发现验证）。"""
        from check_docs_consistency import FLET_DOCS_DIR, FLET_DOCS_PATHS

        expected = sorted(FLET_DOCS_DIR.glob("*.md"))
        assert expected == FLET_DOCS_PATHS, (
            f"FLET_DOCS_PATHS does not match sorted(FLET_DOCS_DIR.glob('*.md')):\n"
            f"  FLET_DOCS_PATHS: {FLET_DOCS_PATHS}\n"
            f"  expected: {expected}"
        )

    def test_readme_covers_all_flet_docs(self):
        """README 应覆盖全部 docs/flet/*.md 专题文档（除 README.md 自身）。"""
        from check_docs_consistency import check_flet_hub_completeness

        errors = check_flet_hub_completeness()
        missing_errors = [e for e in errors if "未链接专题文档" in e]
        assert missing_errors == [], "docs/flet/README.md 未覆盖全部专题文档:\n  " + "\n  ".join(missing_errors)

    def test_readme_no_phantom_links(self):
        """README 不应引用不存在的专题文档（防止幽灵链接）。"""
        from check_docs_consistency import check_flet_hub_completeness

        errors = check_flet_hub_completeness()
        phantom_errors = [e for e in errors if "引用了不存在的专题文档" in e]
        assert phantom_errors == [], "docs/flet/README.md 引用了不存在的专题文档:\n  " + "\n  ".join(phantom_errors)

    def test_check_flet_hub_completeness_passes(self):
        """check_flet_hub_completeness() 在当前项目状态下应返回空列表（全部通过）。"""
        from check_docs_consistency import check_flet_hub_completeness

        errors = check_flet_hub_completeness()
        assert errors == [], "check_flet_hub_completeness() should pass:\n  " + "\n  ".join(errors)

    def test_flet_hub_completeness_detects_missing_registration(self, tmp_path, monkeypatch):
        """新增 docs/flet/xxx.md 未登记到 README 时应报错（fail closed）。"""
        from check_docs_consistency import check_flet_hub_completeness

        # 构造临时 docs/flet/ 目录
        flet_dir = tmp_path / "docs" / "flet"
        flet_dir.mkdir(parents=True)
        # README 只链接 a.md
        (flet_dir / "README.md").write_text("# Flet Hub\n\n[a](./a.md)\n", encoding="utf-8")
        (flet_dir / "a.md").write_text("# A\n", encoding="utf-8")
        # b.md 未在 README 中登记
        (flet_dir / "b.md").write_text("# B\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.FLET_HUB_PATH", flet_dir / "README.md")
        monkeypatch.setattr("check_docs_consistency.FLET_DOCS_DIR", flet_dir)
        monkeypatch.setattr(
            "check_docs_consistency.FLET_DOCS_PATHS",
            sorted(flet_dir.glob("*.md")),
        )

        errors = check_flet_hub_completeness()
        assert any("b.md" in e and "未链接" in e for e in errors), f"应检测到 b.md 未登记到 README, got: {errors}"

    def test_flet_hub_completeness_detects_phantom_link(self, tmp_path, monkeypatch):
        """README 引用不存在的专题文件时应报错（防止幽灵链接）。"""
        from check_docs_consistency import check_flet_hub_completeness

        # 构造临时 docs/flet/ 目录
        flet_dir = tmp_path / "docs" / "flet"
        flet_dir.mkdir(parents=True)
        # README 引用了不存在的 phantom.md
        (flet_dir / "README.md").write_text("# Flet Hub\n\n[phantom](./phantom.md)\n[a](./a.md)\n", encoding="utf-8")
        (flet_dir / "a.md").write_text("# A\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.FLET_HUB_PATH", flet_dir / "README.md")
        monkeypatch.setattr("check_docs_consistency.FLET_DOCS_DIR", flet_dir)
        monkeypatch.setattr(
            "check_docs_consistency.FLET_DOCS_PATHS",
            sorted(flet_dir.glob("*.md")),
        )

        errors = check_flet_hub_completeness()
        assert any("phantom.md" in e and "引用了不存在" in e for e in errors), (
            f"应检测到 phantom.md 幽灵链接, got: {errors}"
        )

    def test_anchor_dead_link_to_missing_file_detected(self, tmp_path, monkeypatch):
        """带锚点的链接指向不存在的 Markdown 文件时应被报告（spec §11.3 修复验证）。"""
        from check_docs_consistency import check_anchor_dead_links

        # 构造临时文档，含指向不存在文件的带锚点链接
        tmp_doc = tmp_path / "test_doc.md"
        tmp_doc.write_text("# Test\n\n[link](./nonexistent.md#section)\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [tmp_doc])

        errors = check_anchor_dead_links()
        assert len(errors) == 1, f"Should detect 1 dead link to missing file, got {errors}"
        assert "nonexistent.md" in errors[0]
        assert "不存在" in errors[0]

    def test_anchor_dead_link_to_existing_non_checked_file_skips_anchor_check(self, tmp_path, monkeypatch):
        """带锚点的链接指向存在但不在 CHECKED_DOCS 中的文件时，跳过锚点校验（不误报）。"""
        from check_docs_consistency import check_anchor_dead_links

        # 构造临时文档，含指向存在但不在 CHECKED_DOCS 中的文件的带锚点链接
        tmp_doc = tmp_path / "test_doc.md"
        # 创建目标文件（存在但不在 CHECKED_DOCS 中）
        target_file = tmp_path / "target.md"
        target_file.write_text("# Target\n", encoding="utf-8")
        tmp_doc.write_text("# Test\n\n[link](./target.md#nonexistent-anchor)\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [tmp_doc])

        errors = check_anchor_dead_links()
        # 目标文件存在但不在 CHECKED_DOCS 中 → 跳过锚点校验，不报错
        assert errors == [], f"Should not flag anchor for existing non-CHECKED_DOCS file, got: {errors}"

    def test_man_flet_best_practices_only_links_readme(self):
        """man/flet-best-practices.md 应只指向 README，不含子文档深链接。

        spec §9 要求 man/flet-best-practices.md 缩减为最小 stub，只链接 docs/flet/README.md。
        """
        from check_docs_consistency import FLET_BEST_PRACTICES_PATH

        content = FLET_BEST_PRACTICES_PATH.read_text(encoding="utf-8")
        # 应包含指向 docs/flet/README.md 的链接
        assert "../docs/flet/README.md" in content or "docs/flet/README.md" in content, (
            "man/flet-best-practices.md should link to docs/flet/README.md"
        )
        # 不应包含 docs/flet/ 子文档深链接（如 v1-api-constraints.md / project-differences.md 等）
        # 排除 README.md 自身（允许链接 README.md）
        sub_doc_pattern = re.compile(r"\(\.\./docs/flet/(?!README\.md)[^)]+\.md[^)]*\)")
        deep_links = sub_doc_pattern.findall(content)
        assert deep_links == [], (
            f"man/flet-best-practices.md should not contain deep links to docs/flet/ sub-documents "
            f"(only README.md allowed), found: {deep_links}"
        )

    def test_flet_four_packages_version_consistent(self):
        """Flet 四包（flet / flet-desktop / flet-charts / flet-mcp）版本应一致。"""
        from check_docs_consistency import _get_flet_locked_versions

        versions = _get_flet_locked_versions()
        assert len(versions) == 1, (
            f"Flet 四包版本不一致 (应全部锁定同一版本): {versions}. "
            f"检查 pyproject.toml [project.dependencies] 和 [project.optional-dependencies].dev"
        )

    def test_flet_packages_includes_flet_mcp(self):
        """_FLET_PACKAGES 应包含 flet-mcp（spec §11.4 四包版本一致性）。"""
        from check_docs_consistency import _FLET_PACKAGES

        assert "flet-mcp" in _FLET_PACKAGES, (
            f"_FLET_PACKAGES should include 'flet-mcp' for 4-package version consistency, got: {_FLET_PACKAGES}"
        )

    def test_flet_version_drift_check_passes(self):
        """check_flet_version_drift() 在当前项目状态下应返回空列表（无版本漂移）。"""
        from check_docs_consistency import check_flet_version_drift

        errors = check_flet_version_drift()
        assert errors == [], "check_flet_version_drift() should pass:\n  " + "\n  ".join(errors)

    def test_main_returns_zero_with_flet_hub_check(self, docs_consistency_main_exit_code: int):
        """脚本 main() 包含 Flet 入口完整性检查后仍应返回 0（全部通过）。"""
        assert docs_consistency_main_exit_code == 0, (
            "check_docs_consistency.py main() should return 0 when all checks pass (including Flet hub completeness)"
        )


class TestStrategyDescDynamicConsistency:
    """D2-M4 策略静态描述与可调参数一致性门禁。

    覆盖:
    - main() 在当前项目状态下通过（静态 desc 含数字字面量的策略均已补 _desc_dynamic）
    - 漂移检测: 仅移除某策略的 _desc_dynamic 键后应报错（fail closed）
    - 未含数字字面量的静态 desc 不应被门禁触发
    """

    def test_main_passes_with_dynamic_descs(self):
        """当前项目已为含数字字面量的策略补 _desc_dynamic，main() 应通过。"""
        from check_docs_consistency import check_strategy_desc_dynamic_consistency

        errors = check_strategy_desc_dynamic_consistency()
        assert errors == [], "现有 locales 应通过 D2-M4 门禁:\n  " + "\n  ".join(errors)

    def test_missing_dynamic_key_fails(self, tmp_path, monkeypatch):
        """静态 desc 含数字字面量但缺少 _desc_dynamic 时应报错。"""
        from check_docs_consistency import check_strategy_desc_dynamic_consistency

        fake = tmp_path / "locales" / "zh_CN"
        fake.mkdir(parents=True)
        (fake / "strings.json").write_text(
            '{"strategy_foo_desc": "标准：阈值 > 3000万"}',
            encoding="utf-8",
        )
        # en_US locale 为必需资产（D5/F17），夹具补齐以隔离「缺动态模板」这一目标变因
        fake_en = tmp_path / "locales" / "en_US"
        fake_en.mkdir(parents=True)
        (fake_en / "strings.json").write_text('{"strategy_foo_desc": "threshold > 30m"}', encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)

        errors = check_strategy_desc_dynamic_consistency()
        assert any("strategy_foo_desc" in e and "缺少动态模板" in e for e in errors), (
            f"应检测缺 _desc_dynamic, got: {errors}"
        )

    def test_desc_without_number_not_flagged(self, tmp_path, monkeypatch):
        """静态 desc 无数字字面量（如 '持股比例 > 设定值'）不应触发门禁。"""
        from check_docs_consistency import check_strategy_desc_dynamic_consistency

        fake = tmp_path / "locales" / "zh_CN"
        fake.mkdir(parents=True)
        # desc 无数字字面量，成员又不含 _dynamic 键 → 不报错（无硬编码阈值可脱钩）
        (fake / "strings.json").write_text(
            '{"strategy_foo_desc": "标准：持股比例 > 设定值"}',
            encoding="utf-8",
        )
        # en_US locale 为必需资产（D5/F17），夹具补齐以隔离「无数字字面量」这一目标变因
        fake_en = tmp_path / "locales" / "en_US"
        fake_en.mkdir(parents=True)
        (fake_en / "strings.json").write_text('{"strategy_foo_desc": "ratio > threshold"}', encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)

        errors = check_strategy_desc_dynamic_consistency()
        assert errors == [], f"无数字字面量的 desc 不应触发门禁, got: {errors}"


class TestExceptionsYamlConsistency:
    """例外注册表一致性校验 (P1-01: 集中例外治理).

    校验 docs/governance/exceptions.yml 的 schema、rule_id 存在性、路径存在性。
    """

    def test_exceptions_yaml_file_exists(self):
        """exceptions.yml 应存在于 docs/governance/ 下."""
        from check_docs_consistency import EXCEPTIONS_YAML_PATH

        assert EXCEPTIONS_YAML_PATH.exists(), f"exceptions.yml should exist at {EXCEPTIONS_YAML_PATH}"

    def test_exceptions_yaml_parses_successfully(self):
        """exceptions.yml 应可被 yaml.safe_load 解析."""
        import yaml

        from check_docs_consistency import EXCEPTIONS_YAML_PATH

        data = yaml.safe_load(EXCEPTIONS_YAML_PATH.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        assert "exceptions" in data
        assert isinstance(data["exceptions"], list)

    def test_exception_fields_complete(self):
        """每条例外必填字段齐全, 且 expires_at/removal_trigger 二选一."""
        import yaml

        from check_docs_consistency import (
            EXCEPTIONS_YAML_PATH,
            EXCEPTION_EXPIRY_FIELDS,
            EXCEPTION_REQUIRED_FIELDS,
        )

        data = yaml.safe_load(EXCEPTIONS_YAML_PATH.read_text(encoding="utf-8"))
        for entry in data["exceptions"]:
            missing = EXCEPTION_REQUIRED_FIELDS - entry.keys()
            assert not missing, f"例外 {entry.get('id')} 缺少必填字段: {sorted(missing)}"
            assert EXCEPTION_EXPIRY_FIELDS & entry.keys(), f"例外 {entry.get('id')} 缺少 expires_at 或 removal_trigger"

    def test_exception_ids_unique(self):
        """例外 id 应唯一且格式为 EX-XXXX."""
        import yaml

        from check_docs_consistency import EXCEPTIONS_YAML_PATH

        data = yaml.safe_load(EXCEPTIONS_YAML_PATH.read_text(encoding="utf-8"))
        ids = [e["id"] for e in data["exceptions"]]
        assert len(ids) == len(set(ids)), f"例外 id 重复: {ids}"
        for exc_id in ids:
            assert exc_id.startswith("EX-"), f"例外 id 格式应为 EX-XXXX: {exc_id}"

    def test_exception_rule_id_exists_in_redlines(self):
        """例外 rule_id 必须存在于 redlines.yml."""
        import yaml

        from check_docs_consistency import EXCEPTIONS_YAML_PATH, REDLINES_YAML_PATH

        exc_data = yaml.safe_load(EXCEPTIONS_YAML_PATH.read_text(encoding="utf-8"))
        red_data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        registered = {e["id"] for e in red_data["redlines"]}
        for entry in exc_data["exceptions"]:
            assert entry["rule_id"] in registered, (
                f"例外 {entry['id']} 的 rule_id '{entry['rule_id']}' 不存在于 redlines.yml"
            )

    def test_exception_paths_exist(self):
        """例外 paths 指向的仓库路径必须真实存在."""
        import yaml

        from check_docs_consistency import EXCEPTIONS_YAML_PATH, ROOT

        data = yaml.safe_load(EXCEPTIONS_YAML_PATH.read_text(encoding="utf-8"))
        for entry in data["exceptions"]:
            for p in entry["paths"]:
                assert (ROOT / p).exists(), f"例外 {entry['id']} 的路径不存在: {p}"

    def test_check_exceptions_yaml_consistency_passes(self):
        """当前项目配置下 check_exceptions_yaml_consistency() 应返回空错误列表."""
        from check_docs_consistency import check_exceptions_yaml_consistency

        errors = check_exceptions_yaml_consistency()
        assert errors == [], "当前项目配置应通过 exceptions.yml 校验, 失败:\n  " + "\n  ".join(errors)

    def _mutate_real_ex0017(self, tmp_path, monkeypatch, **changes):
        """复制真实 exceptions.yml 并只改 EX-0017 的指定字段（单变因），切换到临时注册表.

        保留其余条目与真实 pyproject 回指，确保完整 all 检查中不会被 GATE-02/04 等
        其他守卫替代拦截——断言失败即由本次字段校验负责。
        """
        import yaml

        real_registry = ROOT / "docs" / "governance" / "exceptions.yml"
        data = yaml.safe_load(real_registry.read_text(encoding="utf-8"))
        entry = next(e for e in data["exceptions"] if e.get("id") == "EX-0017")
        entry.update(changes)
        target = tmp_path / "exceptions.yml"
        target.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", target)
        return target

    @pytest.mark.parametrize(
        ("field", "value", "expected"),
        [
            ("approved_by", "", "approved_by 应为非空字符串"),
            ("approved_by", 123, "approved_by 应为非空字符串"),
            ("paths", [], "paths 应为非空 list"),
            ("paths", "services/news_subscription_service.py", "paths 应为非空 list"),
            ("paths", [""], "paths 元素应为非空字符串"),
            ("owner", "", "owner 应为非空字符串"),
            ("owner", ["架构维护者"], "owner 应为非空字符串"),
            ("verification", "   ", "verification 应为非空字符串"),
            ("validity_criteria", "", "validity_criteria 应为非空字符串"),
            ("validity_criteria", None, "validity_criteria 应为非空字符串"),
            ("reason", "  ", "reason 应为非空字符串"),
            ("id", "EX-17", "id 格式应为 EX-XXXX"),
            ("rule_id", "", "rule_id 应为非空字符串"),
        ],
    )
    def test_rejects_blank_or_wrong_typed_exception_field(self, tmp_path, monkeypatch, field, value, expected):
        """EX-0017 任一字段置空或类型错误（单变因）都必须被拒绝，不得只核 key 存在."""
        from check_docs_consistency import check_exceptions_yaml_consistency

        self._mutate_real_ex0017(tmp_path, monkeypatch, **{field: value})
        errors = check_exceptions_yaml_consistency()
        assert any(expected in e for e in errors), f"{field}={value!r} 应被拒绝（{expected}）, got: {errors}"

    def test_rejects_unknown_exception_field(self, tmp_path, monkeypatch):
        """未登记字段（如拼写错误的 approved）不得被当作合法豁免依据."""
        from check_docs_consistency import check_exceptions_yaml_consistency

        self._mutate_real_ex0017(tmp_path, monkeypatch, approved="架构维护者")
        errors = check_exceptions_yaml_consistency()
        assert any("含未知字段" in e and "approved" in e for e in errors), f"应拒绝未知字段, got: {errors}"

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            (".", "不得指向仓库根"),
            ("../pyproject.toml", "不得指向仓库之外"),
        ],
    )
    def test_rejects_scope_that_escapes_or_means_global(self, tmp_path, monkeypatch, path, expected):
        """空范围/仓库根/越界路径不得被解释为全仓库豁免."""
        from check_docs_consistency import ROOT, check_exceptions_yaml_consistency

        absolute = str((ROOT / "pyproject.toml").resolve())
        self._mutate_real_ex0017(tmp_path, monkeypatch, paths=[path])
        errors = check_exceptions_yaml_consistency()
        assert any(expected in e for e in errors), f"paths={path!r} 应被拒绝（{expected}）, got: {errors}"

        self._mutate_real_ex0017(tmp_path, monkeypatch, paths=[absolute])
        errors = check_exceptions_yaml_consistency()
        assert any("须为仓库相对路径" in e for e in errors), f"绝对路径 {absolute!r} 应被拒绝, got: {errors}"

    def test_gate02_detects_r1_count_mismatch(self, tmp_path, monkeypatch):
        """exceptions.yml R1 条目数 ≠ pyproject "R1: utils must not import business layers" 契约 ignore_imports 数 → 报错（GATE-02，GDR-01 计数唯一事实源）."""
        from check_docs_consistency import check_exceptions_yaml_consistency

        exc_yaml = tmp_path / "exceptions.yml"
        exc_yaml.write_text(
            "exceptions:\n"
            "  - id: EX-0001\n"
            "    rule_id: R1\n"
            '    paths: ["utils/config/db.py"]\n'
            "    reason: r\n    owner: o\n    approved_by: a\n    removal_trigger: t\n"
            "    verification: v\n    validity_criteria: c\n",
            encoding="utf-8",
        )
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[[tool.importlinter.contracts]]\n"
            'name = "R1: utils must not import business layers"\n'
            'ignore_imports = ["a -> b"]\n',
            encoding="utf-8",
        )  # utils 契约声明 1 条 ignore，yml 仅 1 条 R1 → 一致；再改 yml 为 2 条触发
        # 构造不匹配：yml 2 条 R1 例外
        exc_yaml.write_text(
            exc_yaml.read_text(encoding="utf-8") + "  - id: EX-0002\n"
            "    rule_id: R1\n"
            '    paths: ["utils/config/db.py"]\n'
            "    reason: r\n    owner: o\n    approved_by: a\n    removal_trigger: t\n"
            "    verification: v\n    validity_criteria: c\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", exc_yaml)
        monkeypatch.setattr("check_docs_consistency.PYPROJECT_PATH", pyproject)

        errors = check_exceptions_yaml_consistency()
        assert any("R1 例外条目数" in e and "ignore_imports 条数" in e for e in errors), (
            f"应检出 R1 计数不匹配, got: {errors}"
        )

    def test_gate04_detects_ex_reference_mismatch(self, tmp_path, monkeypatch):
        """pyproject EX 回指与 yml R1 例外不一致 → 报错（GATE-04，GDR-01 双向回指）。"""
        from check_docs_consistency import check_exceptions_yaml_consistency

        exc_yaml = tmp_path / "exceptions.yml"
        exc_yaml.write_text(
            "exceptions:\n"
            "  - id: EX-0001\n"
            "    rule_id: R1\n"
            '    paths: ["p"]\n'
            "    reason: r\n    owner: o\n    approved_by: a\n    removal_trigger: t\n"
            "    verification: v\n    validity_criteria: c\n",
            encoding="utf-8",
        )
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("# EX-0001 回指\n# EX-0099 不存在于 yml\n", encoding="utf-8")
        (tmp_path / "p").write_text("", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", exc_yaml)
        monkeypatch.setattr("check_docs_consistency.PYPROJECT_PATH", pyproject)
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)

        errors = check_exceptions_yaml_consistency()
        assert any("EX-0099" in e and "不一致" in e for e in errors), f"应检出 EX 回指不一致, got: {errors}"

    def test_detects_missing_required_field(self, tmp_path, monkeypatch):
        """缺少必填字段时应报错."""
        from check_docs_consistency import check_exceptions_yaml_consistency

        tmp_yml = tmp_path / "exceptions.yml"
        tmp_yml.write_text(
            "exceptions:\n  - id: EX-0001\n    rule_id: R1\n    paths: [ui/startup_views.py]\n    reason: test\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", tmp_yml)
        errors = check_exceptions_yaml_consistency()
        assert any("缺少必填字段" in e for e in errors), f"应报缺少必填字段, got: {errors}"

    def test_detects_missing_expiry_field(self, tmp_path, monkeypatch):
        """缺少 expires_at/removal_trigger 二选一字段时应报错."""
        from check_docs_consistency import check_exceptions_yaml_consistency

        tmp_yml = tmp_path / "exceptions.yml"
        tmp_yml.write_text(
            "exceptions:\n"
            "  - id: EX-0001\n"
            "    rule_id: R1\n"
            "    paths: [ui/startup_views.py]\n"
            "    reason: test\n"
            "    owner: test\n"
            "    approved_by: test\n"
            "    verification: test\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", tmp_yml)
        errors = check_exceptions_yaml_consistency()
        assert any("expires_at 或 removal_trigger" in e for e in errors), f"应报缺少二选一字段, got: {errors}"

    # --- 反向一致性检查 (P1-04)：技术债表豁免 EXCEPTIONABLE 红线必须已登记 ---

    def _write_rev_redlines_with_r5(self, tmp_path, rule_type: str = "EXCEPTIONABLE"):
        red = tmp_path / "redlines.yml"
        red.write_text(
            f"redlines:\n  - id: R5\n    title: 僵尸引擎操作\n    rule_type: {rule_type}\n",
            encoding="utf-8",
        )
        return red

    def _write_rev_debt_with_exemption(self, tmp_path, row_id: str = "P3-M9-NewsSub") -> object:
        debt = tmp_path / "known-technical-debt.md"
        debt.write_text(
            f"| **{row_id}** | **#M9 R5: 吞没 EngineDisposedError** | "
            f"设计合理但严格按 R5 应传播，保持现状 | 保持现状 |\n",
            encoding="utf-8",
        )
        return debt

    def _write_rev_exceptions(self, tmp_path, yaml_body: str) -> object:
        exc = tmp_path / "exceptions.yml"
        exc.write_text(yaml_body, encoding="utf-8")
        return exc

    def test_reverse_coverage_detects_unregistered_exemption(self, tmp_path, monkeypatch):
        """债表声明豁免 EXCEPTIONABLE 红线但未登记 exceptions.yml 时应报错."""
        from check_docs_consistency import check_exceptions_reverse_coverage

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", self._write_rev_redlines_with_r5(tmp_path))
        monkeypatch.setattr(
            "check_docs_consistency.EXCEPTIONS_YAML_PATH", self._write_rev_exceptions(tmp_path, "exceptions: []\n")
        )
        monkeypatch.setattr(
            "check_docs_consistency.KNOWN_TECHNICAL_DEBT_PATH", self._write_rev_debt_with_exemption(tmp_path)
        )
        errors = check_exceptions_reverse_coverage()
        assert any("P3-M9-NewsSub" in e and "R5" in e for e in errors), f"应报未登记豁免, got: {errors}"

    def test_reverse_coverage_passes_when_registered(self, tmp_path, monkeypatch):
        """债表豁免已在 exceptions.yml 登记（reason 回指条目）时应通过."""
        from check_docs_consistency import check_exceptions_reverse_coverage

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", self._write_rev_redlines_with_r5(tmp_path))
        monkeypatch.setattr(
            "check_docs_consistency.EXCEPTIONS_YAML_PATH",
            self._write_rev_exceptions(
                tmp_path,
                "exceptions:\n"
                "  - id: EX-0017\n"
                "    rule_id: R5\n"
                "    paths: [services/x.py]\n"
                "    reason: 技术债条目 P3-M9-NewsSub 登记于此\n",
            ),
        )
        monkeypatch.setattr(
            "check_docs_consistency.KNOWN_TECHNICAL_DEBT_PATH", self._write_rev_debt_with_exemption(tmp_path)
        )
        errors = check_exceptions_reverse_coverage()
        assert errors == [], f"应通过检查, got: {errors}"

    def test_reverse_coverage_requires_reason_backref(self, tmp_path, monkeypatch):
        """exceptions.yml 有 rule_id 但 reason 未回指条目时应报错."""
        from check_docs_consistency import check_exceptions_reverse_coverage

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", self._write_rev_redlines_with_r5(tmp_path))
        monkeypatch.setattr(
            "check_docs_consistency.EXCEPTIONS_YAML_PATH",
            self._write_rev_exceptions(
                tmp_path,
                "exceptions:\n"
                "  - id: EX-0017\n"
                "    rule_id: R5\n"
                "    paths: [services/x.py]\n"
                "    reason: 未回指任意技术债条目\n",
            ),
        )
        monkeypatch.setattr(
            "check_docs_consistency.KNOWN_TECHNICAL_DEBT_PATH", self._write_rev_debt_with_exemption(tmp_path)
        )
        errors = check_exceptions_reverse_coverage()
        assert any("未在 reason 中回指" in e and "P3-M9-NewsSub" in e for e in errors), (
            f"应报 reason 未回指, got: {errors}"
        )

    def test_reverse_coverage_ignores_non_exceptionable(self, tmp_path, monkeypatch):
        """非 EXCEPTIONABLE 红线（INVARIANT）在债表中豁免不应被反向检查拦截."""
        from check_docs_consistency import check_exceptions_reverse_coverage

        monkeypatch.setattr(
            "check_docs_consistency.REDLINES_YAML_PATH", self._write_rev_redlines_with_r5(tmp_path, "INVARIANT")
        )
        monkeypatch.setattr(
            "check_docs_consistency.EXCEPTIONS_YAML_PATH", self._write_rev_exceptions(tmp_path, "exceptions: []\n")
        )
        monkeypatch.setattr(
            "check_docs_consistency.KNOWN_TECHNICAL_DEBT_PATH", self._write_rev_debt_with_exemption(tmp_path)
        )
        errors = check_exceptions_reverse_coverage()
        assert errors == [], f"INVARIANT 红线豁免不应触发反向检查, got: {errors}"

    def test_reverse_coverage_flags_bare_level_row_with_exemption(self, tmp_path, monkeypatch):
        """DS-03：债目录裸级别（`| **P3** |`，无稳定 ID）且含豁免意图时应报错，防静默绕过."""
        from check_docs_consistency import check_exceptions_reverse_coverage

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", self._write_rev_redlines_with_r5(tmp_path))
        monkeypatch.setattr(
            "check_docs_consistency.EXCEPTIONS_YAML_PATH", self._write_rev_exceptions(tmp_path, "exceptions: []\n")
        )
        debt = tmp_path / "known-technical-debt.md"
        debt.write_text(
            "| 级别 | 一句话 | upgrade 触发条件 |\n"
            "|------|--------|------------------|\n"
            "| **P3** | #M9 R5: 吞没 EngineDisposedError，保持现状 | 重构时 |\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.KNOWN_TECHNICAL_DEBT_PATH", debt)
        errors = check_exceptions_reverse_coverage()
        assert any("裸级别" in e and "无稳定 ID" in e for e in errors), f"应报裸级别无 ID, got: {errors}"

    def test_reverse_coverage_ignores_bare_level_row_without_exemption(self, tmp_path, monkeypatch):
        """DS-03：债目录裸级别但无豁免意图（仅描述现状/推迟优化）不应报错."""
        from check_docs_consistency import check_exceptions_reverse_coverage

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", self._write_rev_redlines_with_r5(tmp_path))
        monkeypatch.setattr(
            "check_docs_consistency.EXCEPTIONS_YAML_PATH", self._write_rev_exceptions(tmp_path, "exceptions: []\n")
        )
        debt = tmp_path / "known-technical-debt.md"
        debt.write_text(
            "| 级别 | 一句话 | upgrade 触发条件 |\n"
            "|------|--------|------------------|\n"
            "| **P3** | #M9 性能监控阈值标注 DB_SINGLE_QUERY 实际批量，待评估 | 重构时 |\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.KNOWN_TECHNICAL_DEBT_PATH", debt)
        errors = check_exceptions_reverse_coverage()
        assert errors == [], f"无豁免意图的裸级别行不应报错, got: {errors}"

    def test_reverse_coverage_matches_p2_stable_id(self, tmp_path, monkeypatch):
        """P2 前缀稳定 ID 的债目也应纳入反向覆盖检查（级别前缀泛化 P[0-3]-）."""
        from check_docs_consistency import check_exceptions_reverse_coverage

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", self._write_rev_redlines_with_r5(tmp_path))
        monkeypatch.setattr(
            "check_docs_consistency.EXCEPTIONS_YAML_PATH", self._write_rev_exceptions(tmp_path, "exceptions: []\n")
        )
        monkeypatch.setattr(
            "check_docs_consistency.KNOWN_TECHNICAL_DEBT_PATH",
            self._write_rev_debt_with_exemption(tmp_path, row_id="P2-M9-NewsSub"),
        )
        errors = check_exceptions_reverse_coverage()
        assert any("P2-M9-NewsSub" in e and "未登记任何 rule_id=R5" in e for e in errors), (
            f"应报 P2 稳定 ID 条目未登记例外, got: {errors}"
        )

    def test_reverse_coverage_flags_p2_bare_level_row_with_exemption(self, tmp_path, monkeypatch):
        """DS-03：裸级别 `| **P2** |` 且含豁免意图时应报错（级别前缀泛化 P[0-3]）."""
        from check_docs_consistency import check_exceptions_reverse_coverage

        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", self._write_rev_redlines_with_r5(tmp_path))
        monkeypatch.setattr(
            "check_docs_consistency.EXCEPTIONS_YAML_PATH", self._write_rev_exceptions(tmp_path, "exceptions: []\n")
        )
        debt = tmp_path / "known-technical-debt.md"
        debt.write_text(
            "| 级别 | 一句话 | upgrade 触发条件 |\n"
            "|------|--------|------------------|\n"
            "| **P2** | #M9 R5: 吞没 EngineDisposedError，保持现状 | 重构时 |\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.KNOWN_TECHNICAL_DEBT_PATH", debt)
        errors = check_exceptions_reverse_coverage()
        assert any("裸级别" in e and "无稳定 ID" in e for e in errors), f"应报 P2 裸级别无 ID, got: {errors}"

    def test_reverse_coverage_pass_on_current_repo(self):
        """真实仓库：技术债表豁免反向覆盖检查通过（所有豁免债目录均带稳定 ID 且已登记）."""
        from check_docs_consistency import check_exceptions_reverse_coverage

        errors = check_exceptions_reverse_coverage()
        assert errors == [], "当前仓库反向覆盖检查应通过，实际报错:\n  " + "\n  ".join(errors)

    def test_detects_duplicate_id(self, tmp_path, monkeypatch):
        """例外 id 重复时应报错."""
        from check_docs_consistency import check_exceptions_yaml_consistency

        tmp_yml = tmp_path / "exceptions.yml"
        tmp_yml.write_text(
            "exceptions:\n"
            "  - id: EX-0001\n"
            "    rule_id: R1\n"
            "    paths: [ui/startup_views.py]\n"
            "    reason: test\n"
            "    owner: test\n"
            "    approved_by: test\n"
            "    verification: test\n"
            "    removal_trigger: test\n"
            "  - id: EX-0001\n"
            "    rule_id: R1\n"
            "    paths: [ui/startup_views.py]\n"
            "    reason: test\n"
            "    owner: test\n"
            "    approved_by: test\n"
            "    verification: test\n"
            "    removal_trigger: test\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", tmp_yml)
        errors = check_exceptions_yaml_consistency()
        assert any("id 重复" in e for e in errors), f"应报 id 重复, got: {errors}"

    def test_detects_invalid_rule_id(self, tmp_path, monkeypatch):
        """rule_id 不存在于 redlines.yml 时应报错."""
        from check_docs_consistency import check_exceptions_yaml_consistency

        tmp_yml = tmp_path / "exceptions.yml"
        tmp_yml.write_text(
            "exceptions:\n"
            "  - id: EX-0001\n"
            "    rule_id: R999\n"
            "    paths: [ui/startup_views.py]\n"
            "    reason: test\n"
            "    owner: test\n"
            "    approved_by: test\n"
            "    verification: test\n"
            "    removal_trigger: test\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", tmp_yml)
        errors = check_exceptions_yaml_consistency()
        assert any("rule_id" in e and "不存在于 redlines.yml" in e for e in errors), (
            f"应报 rule_id 不存在, got: {errors}"
        )

    def test_detects_missing_path(self, tmp_path, monkeypatch):
        """paths 指向不存在的文件时应报错."""
        from check_docs_consistency import check_exceptions_yaml_consistency

        tmp_yml = tmp_path / "exceptions.yml"
        tmp_yml.write_text(
            "exceptions:\n"
            "  - id: EX-0001\n"
            "    rule_id: R1\n"
            "    paths: [nonexistent/file.py]\n"
            "    reason: test\n"
            "    owner: test\n"
            "    approved_by: test\n"
            "    verification: test\n"
            "    removal_trigger: test\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", tmp_yml)
        errors = check_exceptions_yaml_consistency()
        assert any("路径不存在" in e for e in errors), f"应报路径不存在, got: {errors}"


class TestCanonicalTopicsYamlConsistency:
    """主题 → canonical 正本映射一致性校验 (P2-12).

    校验 docs/governance/canonical-topics.yml 的 schema、id 唯一性、路径存在性。
    """

    def test_canonical_topics_yaml_file_exists(self):
        """canonical-topics.yml 应存在于 docs/governance/ 下."""
        from check_docs_consistency import CANONICAL_TOPICS_YAML_PATH

        assert CANONICAL_TOPICS_YAML_PATH.exists(), f"canonical-topics.yml should exist at {CANONICAL_TOPICS_YAML_PATH}"

    def test_canonical_topics_yaml_parses_successfully(self):
        """canonical-topics.yml 应可被 yaml.safe_load 解析."""
        import yaml

        from check_docs_consistency import CANONICAL_TOPICS_YAML_PATH

        data = yaml.safe_load(CANONICAL_TOPICS_YAML_PATH.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        assert "topics" in data
        assert isinstance(data["topics"], list)

    def test_topic_fields_complete(self):
        """每个主题必填 id/title/canonical."""
        import yaml

        from check_docs_consistency import CANONICAL_TOPICS_YAML_PATH

        data = yaml.safe_load(CANONICAL_TOPICS_YAML_PATH.read_text(encoding="utf-8"))
        for entry in data["topics"]:
            missing = {"id", "title", "canonical"} - entry.keys()
            assert not missing, f"主题 {entry.get('id')} 缺少必填字段: {sorted(missing)}"

    def test_topic_ids_unique(self):
        """主题 id 应唯一."""
        import yaml

        from check_docs_consistency import CANONICAL_TOPICS_YAML_PATH

        data = yaml.safe_load(CANONICAL_TOPICS_YAML_PATH.read_text(encoding="utf-8"))
        ids = [t["id"] for t in data["topics"]]
        assert len(ids) == len(set(ids)), f"主题 id 重复: {ids}"

    def test_topic_canonical_paths_exist(self):
        """canonical 指向的文档路径必须真实存在."""
        import yaml

        from check_docs_consistency import CANONICAL_TOPICS_YAML_PATH, ROOT

        data = yaml.safe_load(CANONICAL_TOPICS_YAML_PATH.read_text(encoding="utf-8"))
        for entry in data["topics"]:
            assert (ROOT / entry["canonical"]).exists(), (
                f"主题 {entry['id']} 的 canonical 路径不存在: {entry['canonical']}"
            )

    def test_topic_workflow_paths_exist(self):
        """workflow（若存在）指向的文档路径必须真实存在."""
        import yaml

        from check_docs_consistency import CANONICAL_TOPICS_YAML_PATH, ROOT

        data = yaml.safe_load(CANONICAL_TOPICS_YAML_PATH.read_text(encoding="utf-8"))
        for entry in data["topics"]:
            workflow = entry.get("workflow")
            if workflow is not None:
                assert (ROOT / workflow).exists(), f"主题 {entry['id']} 的 workflow 路径不存在: {workflow}"

    def test_check_canonical_topics_consistency_passes(self):
        """当前项目配置下 check_canonical_topics_consistency() 应返回空错误列表."""
        from check_docs_consistency import check_canonical_topics_consistency

        errors = check_canonical_topics_consistency()
        assert errors == [], "当前项目配置应通过 canonical-topics.yml 校验, 失败:\n  " + "\n  ".join(errors)

    def test_release_and_packaging_canonical_topics_exist(self):
        """GDR-08: release 与 packaging 主题存在且 §1.8 ci-cd 合并行锚点正确承载两主题 (F03)."""
        from check_docs_consistency import CLAUDE_PATH, _load_canonical_topics, _parse_decision_tree_rows

        topics = _load_canonical_topics()
        assert topics is not None
        topic_map = {t["id"]: t for t in topics}
        assert "release" in topic_map
        assert "packaging" in topic_map
        assert topic_map["release"]["canonical"] == "docs/guides/ci-cd.md"
        assert topic_map["packaging"]["canonical"] == "docs/guides/dependency-management.md"
        # 共享 canonical 的主题归属由宪法 §1.8 正文锚点推导（不再依赖脚本内手工白名单）
        rows, parse_errors = _parse_decision_tree_rows(CLAUDE_PATH.read_text(encoding="utf-8"))
        assert parse_errors == [], f"真实 §1.8 锚点解析应无错误, got: {parse_errors}"
        ci_rows = [row for row in rows if "docs/guides/ci-cd.md" in row.entry_paths]
        assert len(ci_rows) == 1, "docs/guides/ci-cd.md 应恰好由一行承载"
        assert set(ci_rows[0].route_ids) == {"ci-deps", "release"}

    def test_requirement_topic_canonical_and_decision_tree_extracted(self):
        """GDR-04: requirement 主题正本存在且能被 _extract_decision_tree_targets 提取."""
        from check_docs_consistency import CLAUDE_PATH, _extract_decision_tree_targets

        targets = _extract_decision_tree_targets(CLAUDE_PATH.read_text(encoding="utf-8"))
        assert "requirements/USER_REQUIREMENTS.md" in targets, (
            "requirements/USER_REQUIREMENTS.md 应能被 _extract_decision_tree_targets 提取"
        )

    def test_detects_missing_required_field(self, tmp_path, monkeypatch):
        """缺少必填字段时应报错."""
        from check_docs_consistency import check_canonical_topics_consistency

        tmp_yml = tmp_path / "canonical-topics.yml"
        tmp_yml.write_text(
            "topics:\n  - id: strategy\n    title: 新增/修改策略\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", tmp_yml)
        errors = check_canonical_topics_consistency()
        assert any("缺少必填字段" in e for e in errors), f"应报缺少必填字段, got: {errors}"

    def test_detects_duplicate_id(self, tmp_path, monkeypatch):
        """主题 id 重复时应报错."""
        from check_docs_consistency import check_canonical_topics_consistency

        tmp_yml = tmp_path / "canonical-topics.yml"
        tmp_yml.write_text(
            "topics:\n"
            "  - id: strategy\n    title: A\n    canonical: docs/patterns/strategy-template.md\n"
            "  - id: strategy\n    title: B\n    canonical: docs/patterns/dao-pattern.md\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", tmp_yml)
        errors = check_canonical_topics_consistency()
        assert any("id 重复" in e for e in errors), f"应报 id 重复, got: {errors}"

    def test_detects_missing_canonical_path(self, tmp_path, monkeypatch):
        """canonical 指向不存在的文件时应报错."""
        from check_docs_consistency import check_canonical_topics_consistency

        tmp_yml = tmp_path / "canonical-topics.yml"
        tmp_yml.write_text(
            "topics:\n  - id: strategy\n    title: A\n    canonical: docs/nonexistent.md\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", tmp_yml)
        errors = check_canonical_topics_consistency()
        assert any("canonical 路径不存在" in e for e in errors), f"应报 canonical 路径不存在, got: {errors}"

    def test_detects_missing_workflow_path(self, tmp_path, monkeypatch):
        """workflow 指向不存在的文件时应报错."""
        from check_docs_consistency import check_canonical_topics_consistency

        tmp_yml = tmp_path / "canonical-topics.yml"
        tmp_yml.write_text(
            "topics:\n"
            "  - id: strategy\n    title: A\n    canonical: docs/patterns/strategy-template.md\n"
            "    workflow: docs/nonexistent.md\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", tmp_yml)
        errors = check_canonical_topics_consistency()
        assert any("workflow 路径不存在" in e for e in errors), f"应报 workflow 路径不存在, got: {errors}"

    def test_detects_empty_topics(self, tmp_path, monkeypatch):
        """topics 为空列表时应报错（不得静默当空集合）(D34)."""
        from check_docs_consistency import check_canonical_topics_consistency

        tmp_yml = tmp_path / "canonical-topics.yml"
        tmp_yml.write_text("topics: []\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", tmp_yml)
        errors = check_canonical_topics_consistency()
        assert any("非空 list" in e for e in errors), f"应报 topics 为空, got: {errors}"

    @pytest.mark.parametrize(
        ("field", "raw_value"),
        [
            ("id", "null"),
            ("id", "''"),
            ("id", "'   '"),
            ("title", "null"),
            ("title", "''"),
            ("title", "'   '"),
            ("canonical", "null"),
            ("canonical", "''"),
            ("canonical", "'   '"),
        ],
    )
    def test_detects_required_field_invalid_value_shape(self, tmp_path, monkeypatch, field, raw_value):
        """id/title/canonical 为 null/空串/纯空白时应报值形态错误 (D34)."""
        from check_docs_consistency import check_canonical_topics_consistency

        values = {
            "id": "strategy",
            "title": "A",
            "canonical": "docs/patterns/strategy-template.md",
        }
        values[field] = raw_value
        tmp_yml = tmp_path / "canonical-topics.yml"
        tmp_yml.write_text(
            f"topics:\n  - id: {values['id']}\n    title: {values['title']}\n    canonical: {values['canonical']}\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", tmp_yml)
        errors = check_canonical_topics_consistency()
        assert any(f"{field} 须为非空字符串" in e for e in errors), f"应报 {field} 值形态错误, got: {errors}"

    def test_detects_missing_section_heading(self, tmp_path, monkeypatch):
        """section 指向的章节在 canonical 文档内不存在时应报错 (M4)."""
        from check_docs_consistency import check_canonical_topics_consistency

        tmp_yml = tmp_path / "canonical-topics.yml"
        tmp_yml.write_text(
            "topics:\n"
            "  - id: strategy\n    title: A\n    canonical: docs/guides/testing.md\n"
            "    section: 不存在的章节名\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", tmp_yml)
        errors = check_canonical_topics_consistency()
        assert any("section 章节不存在" in e for e in errors), f"应报 section 章节不存在, got: {errors}"

    def test_accepts_existing_section_heading(self, tmp_path, monkeypatch):
        """section 指向真实存在的章节时应通过（正例，防误杀）."""
        from check_docs_consistency import check_canonical_topics_consistency

        tmp_yml = tmp_path / "canonical-topics.yml"
        tmp_yml.write_text(
            "topics:\n"
            "  - id: testing\n    title: A\n    canonical: docs/guides/testing.md\n"
            "    section: 测试编写模板\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", tmp_yml)
        assert check_canonical_topics_consistency() == []

    def test_detects_non_str_section(self, tmp_path, monkeypatch):
        """section 非字符串时应报类型错误."""
        from check_docs_consistency import check_canonical_topics_consistency

        tmp_yml = tmp_path / "canonical-topics.yml"
        tmp_yml.write_text(
            "topics:\n  - id: testing\n    title: A\n    canonical: docs/guides/testing.md\n    section: 123\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", tmp_yml)
        errors = check_canonical_topics_consistency()
        assert any("section 应为 str" in e for e in errors), f"应报 section 类型错误, got: {errors}"

    def test_current_sections_all_resolved(self):
        """空转守护：当前 yml 的每个 section 都能真实解析到标题（证明门禁确实抽取了标题）."""
        import yaml

        from check_docs_consistency import (
            CANONICAL_TOPICS_YAML_PATH,
            ROOT,
            _extract_heading_texts,
            _heading_matches_section,
        )

        data = yaml.safe_load(CANONICAL_TOPICS_YAML_PATH.read_text(encoding="utf-8"))
        with_section = [t for t in data["topics"] if "section" in t]
        assert with_section, "canonical-topics.yml 应至少有一个 section 字段供本门禁守护"
        for entry in with_section:
            headings = _extract_heading_texts((ROOT / entry["canonical"]).read_text(encoding="utf-8"))
            assert headings, f"{entry['canonical']} 未抽到任何标题（门禁空转）"
            assert _heading_matches_section(headings, entry["section"]), (
                f"section '{entry['section']}' 应能解析到 {entry['canonical']} 内标题"
            )

    def test_canonical_topics_align_with_claude_decision_tree(self):
        """§1.8 决策树表引用的路径应存在于 canonical-topics.yml 的 canonical 集合中 (P2-12 镜像一致性).

        §1.8 是 canonical-topics.yml 的人类可读摘要，有意合并相关主题（如 UI 视图/布局/ViewModel/i18n
        合并为一行）。因此不校验标题一一对应，而是校验 §1.8 表中引用的每个 .md 路径
        都在 canonical-topics.yml 中注册，防止新增 §1.8 行时遗漏 canonical-topics.yml 同步。
        """
        import re
        import yaml

        from check_docs_consistency import CANONICAL_TOPICS_YAML_PATH, CLAUDE_PATH

        claude_text = CLAUDE_PATH.read_text(encoding="utf-8")
        # 提取 §1.8 决策树表格内容（从「### 1.8」到下一个「###」或「##」）
        m = re.search(r"### 1\.8.*?\n(\|.*?\|.*?\n(?:\|[-:| ]+\n)?(?:\|.*?\|.*?\n)+)", claude_text, re.DOTALL)
        assert m, "CLAUDE.md §1.8 决策树表格未找到"
        table_text = m.group(1)

        # 提取表中引用的 .md 路径（markdown 链接目标或裸路径），统一去掉 ./ 前缀
        all_paths_raw = re.findall(r"[\w/\-.]+\.md", table_text)
        all_paths = {p.lstrip("./") for p in all_paths_raw}

        data = yaml.safe_load(CANONICAL_TOPICS_YAML_PATH.read_text(encoding="utf-8"))
        canonical_set = {entry["canonical"] for entry in data["topics"]}

        for path in all_paths:
            assert path in canonical_set, (
                f"CLAUDE.md §1.8 引用的路径 '{path}' 未在 canonical-topics.yml 中注册，"
                f"可能存在单边漂移（新增 §1.8 行时未同步 canonical-topics.yml）"
            )


class TestCanonicalDocsAreGated:
    """canonical 正本必须落在文档门禁受检范围内 (F-13 元规则门禁).

    与 TestCanonicalTopicsYamlConsistency / TestDecisionTreeMapping 共享同名临时 yml 注入手法：
    monkeypatch CANONICAL_TOPICS_YAML_PATH 与 CHECKED_DOCS 模块级常量，验证
    check_canonical_docs_are_gated() 的「正本受保护」断言。
    """

    def test_all_canonical_docs_gated_passes(self):
        """真实配置下：所有 canonical 正本都应在 CHECKED_DOCS 内，返回空错误."""
        from check_docs_consistency import check_canonical_docs_are_gated

        errors = check_canonical_docs_are_gated()
        assert errors == [], "当前项目配置应通过 canonical 受检范围校验, 失败:\n  " + "\n  ".join(errors)

    def test_detects_canonical_not_in_checked_docs(self, tmp_path, monkeypatch):
        """canonical 指向真实文件但不在 CHECKED_DOCS 时应报不受保护."""
        from check_docs_consistency import ROOT, check_canonical_docs_are_gated

        tmp_yml = tmp_path / "canonical-topics.yml"
        tmp_yml.write_text(
            "topics:\n  - id: strategy\n    title: A\n    canonical: docs/guides/ci-cd.md\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", tmp_yml)
        assert (ROOT / "docs/guides/ci-cd.md").exists()
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [])
        errors = check_canonical_docs_are_gated()
        assert any("不在文档门禁受检范围" in e for e in errors), f"应报 canonical 不受保护, got: {errors}"

    def test_gated_when_checked_docs_includes_canonical(self, tmp_path, monkeypatch):
        """受检集合包含 canonical 时应通过."""
        from check_docs_consistency import ROOT, check_canonical_docs_are_gated

        tmp_yml = tmp_path / "canonical-topics.yml"
        tmp_yml.write_text(
            "topics:\n  - id: strategy\n    title: A\n    canonical: docs/guides/ci-cd.md\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", tmp_yml)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [ROOT / "docs/guides/ci-cd.md"])
        errors = check_canonical_docs_are_gated()
        assert errors == [], f"受检集合含 canonical 时应通过, got: {errors}"

    def test_detects_missing_canonical_path(self, tmp_path, monkeypatch):
        """canonical 指向不存在文件时应报路径不存在."""
        from check_docs_consistency import check_canonical_docs_are_gated

        tmp_yml = tmp_path / "canonical-topics.yml"
        tmp_yml.write_text(
            "topics:\n  - id: strategy\n    title: A\n    canonical: docs/nonexistent.md\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", tmp_yml)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [])
        errors = check_canonical_docs_are_gated()
        assert any("canonical 路径不存在" in e for e in errors), f"应报 canonical 路径不存在, got: {errors}"


class TestEvalsCaseIndexConsistency:
    """evals 样例目录「当前 case 文件」列与实际文件一致性门禁 (L7)."""

    def test_current_repo_passes(self):
        """真实配置下 check_evals_case_index_consistency() 应返回空错误列表."""
        from check_docs_consistency import check_evals_case_index_consistency

        errors = check_evals_case_index_consistency()
        assert errors == [], "当前 evals 索引应一致, 失败:\n  " + "\n  ".join(errors)

    def test_current_index_parses_nonempty(self):
        """空转守护：README 实际解析出类别目录与 case 文件（证明解析未空转）."""
        from check_docs_consistency import EVALS_README_PATH, parse_doc_view

        view = parse_doc_view(EVALS_README_PATH.read_text(encoding="utf-8"))
        targets = [link.target[2:] for link in view.links if link.target.startswith("./")]
        dirs = {t.rstrip("/") for t in targets if t.endswith("/")}
        files = {t for t in targets if "/" in t and t.endswith(".md")}
        assert dirs, "README 未解析到任何类别目录（门禁空转）"
        assert files, "README 未解析到任何 case 文件（门禁空转）"

    def test_detects_unregistered_case_file(self, tmp_path, monkeypatch):
        """目录内存在未在 README 登记的 case 文件时应报错."""
        from check_docs_consistency import check_evals_case_index_consistency

        evals_dir = tmp_path / "evals"
        (evals_dir / "known-defects").mkdir(parents=True)
        (evals_dir / "known-defects" / "case-001.md").write_text("# a", encoding="utf-8")
        (evals_dir / "known-defects" / "case-002.md").write_text("# b", encoding="utf-8")
        readme = evals_dir / "README.md"
        readme.write_text(
            "| 类别 | 目录 | 当前 case 文件 | 目的 |\n"
            "|------|------|---------------|------|\n"
            "| 已知缺陷 | [known-defects/](./known-defects/) | "
            "[known-defects/case-001.md](./known-defects/case-001.md) | x |\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.EVALS_README_PATH", readme)
        errors = check_evals_case_index_consistency()
        assert any("未在 README" in e and "case-002.md" in e for e in errors), f"got: {errors}"

    def test_detects_phantom_registered_case(self, tmp_path, monkeypatch):
        """README 登记了不存在的 case 文件时应报错."""
        from check_docs_consistency import check_evals_case_index_consistency

        evals_dir = tmp_path / "evals"
        (evals_dir / "known-defects").mkdir(parents=True)
        readme = evals_dir / "README.md"
        readme.write_text(
            "| 类别 | 目录 | 当前 case 文件 | 目的 |\n"
            "|------|------|---------------|------|\n"
            "| 已知缺陷 | [known-defects/](./known-defects/) | "
            "[known-defects/case-009.md](./known-defects/case-009.md) | x |\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.EVALS_README_PATH", readme)
        errors = check_evals_case_index_consistency()
        assert any("不存在的样例文件" in e and "case-009.md" in e for e in errors), f"got: {errors}"

    def test_detects_missing_category_dir(self, tmp_path, monkeypatch):
        """README 登记的类别目录不存在时应报错."""
        from check_docs_consistency import check_evals_case_index_consistency

        evals_dir = tmp_path / "evals"
        evals_dir.mkdir(parents=True)
        readme = evals_dir / "README.md"
        readme.write_text(
            "| 类别 | 目录 | 当前 case 文件 | 目的 |\n"
            "|------|------|---------------|------|\n"
            "| 已知缺陷 | [known-defects/](./known-defects/) | "
            "[known-defects/case-001.md](./known-defects/case-001.md) | x |\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.EVALS_README_PATH", readme)
        errors = check_evals_case_index_consistency()
        assert any("类别目录不存在" in e and "known-defects" in e for e in errors), f"got: {errors}"

    def test_empty_index_is_error_not_silent_pass(self, tmp_path, monkeypatch):
        """空转守护：README 无任何相对链接时应报错而非静默通过."""
        from check_docs_consistency import check_evals_case_index_consistency

        readme = tmp_path / "README.md"
        readme.write_text("# evals\n\n无表格\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.EVALS_README_PATH", readme)
        errors = check_evals_case_index_consistency()
        assert any("未解析到任何类别目录" in e for e in errors), f"got: {errors}"

    def test_missing_readme_is_error(self, tmp_path, monkeypatch):
        """README 不存在时应报错."""
        from check_docs_consistency import check_evals_case_index_consistency

        monkeypatch.setattr("check_docs_consistency.EVALS_README_PATH", tmp_path / "nope.md")
        errors = check_evals_case_index_consistency()
        assert any("README 不存在" in e for e in errors), f"got: {errors}"


class TestAgentsMdSync:
    """AGENTS.md 最小安全集生成区块与 redlines.yml 一致性契约测试 (DOC-08 / DOC-13, 见 ADR-0006)."""

    def test_agents_md_exists_and_has_generated_block(self):
        """AGENTS.md 存在且含生成区块包裹标记."""
        from check_docs_consistency import AGENTS_PATH

        assert AGENTS_PATH.exists(), "AGENTS.md should exist"
        content = AGENTS_PATH.read_text(encoding="utf-8")
        assert "<!-- generated:redlines-invariant -->" in content, "缺少生成区块起始标记"
        assert "<!-- /generated -->" in content, "缺少生成区块结束标记"

    def test_render_invariant_lines_expected_ids(self):
        """渲染结果应为 INVARIANT(R2/R3/R4/R7/R9/R10) + R18, 共 7 行 (R5 降为 EXCEPTIONABLE 后移出)."""
        from check_docs_consistency import _render_agents_invariant_lines

        lines = _render_agents_invariant_lines()
        ids = [line.removeprefix("- R").split("：")[0] for line in lines]
        assert ids == ["2", "3", "4", "7", "9", "10", "18"], f"红线集合漂移, got: {ids}"

    def test_render_invariant_lines_include_description(self):
        """渲染行含 redlines.yml 判定条件（GOV-01：不加载 CLAUDE.md 的工具也能得到可执行最小安全集)."""
        from check_docs_consistency import _render_agents_invariant_lines

        lines = _render_agents_invariant_lines()
        assert len(lines) == 7, f"应为 7 行, got: {len(lines)}"
        # R4 描述含「禁 %s / 必须 $1」判定条件
        r4 = next(ln for ln in lines if ln.startswith("- R4："))
        assert "%s" in r4 and "$1, $2" in r4, f"R4 行应含判定条件, got: {r4}"
        # R18 描述含 worktree 隔离要点
        r18 = next(ln for ln in lines if ln.startswith("- R18："))
        assert "worktree" in r18, f"R18 行应含判定条件, got: {r18}"
        # 每行格式统一为 `- R<id>：<title> — <description>`
        for ln in lines:
            assert " — " in ln, f"渲染行应含 ' — ' 分隔 description, got: {ln}"

    def test_check_agents_md_sync_passes(self):
        """真实 AGENTS.md 生成区块应与 redlines.yml 渲染一致 (无错误)."""
        from check_docs_consistency import check_agents_md_sync

        assert check_agents_md_sync() == []

    def test_detects_block_drift(self, tmp_path, monkeypatch):
        """篡改 AGENTS.md 生成区块 → check_agents_md_sync() 报错."""
        from check_docs_consistency import (
            AGENTS_PATH,
            check_agents_md_sync,
            _render_agents_invariant_lines,
        )

        content = AGENTS_PATH.read_text(encoding="utf-8")
        start_tag = "<!-- generated:redlines-invariant -->"
        end_tag = "<!-- /generated -->"
        start = content.find(start_tag)
        end = content.find(end_tag)
        expected = _render_agents_invariant_lines()
        tampered = "\n".join([expected[0]] + ["- R99：臆造红线"] + expected[1:])
        new_content = content[: start + len(start_tag)] + "\n" + tampered + "\n" + content[end:]
        tmp_agents = tmp_path / "AGENTS.md"
        tmp_agents.write_text(new_content, encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", tmp_agents)

        errors = check_agents_md_sync()
        assert len(errors) > 0, "应检出生成区块漂移, got no errors"
        assert any("不一致" in e for e in errors), f"错误信息应含『不一致』, got: {errors}"

    def test_detects_missing_markers(self, tmp_path, monkeypatch):
        """缺少标记块 → check_agents_md_sync() 报错并提示标记缺失."""
        from check_docs_consistency import check_agents_md_sync

        tmp_agents = tmp_path / "AGENTS.md"
        tmp_agents.write_text("# no markers here", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", tmp_agents)

        errors = check_agents_md_sync()
        assert len(errors) > 0, "应检出缺少标记, got no errors"
        assert any("缺少生成区块标记" in e for e in errors), f"错误信息应提示标记缺失, got: {errors}"


class TestAgentsMinVerifyCommands:
    """M2/F02：AGENTS.md「最小验证命令」生成区块与正本受控块（CONTRIBUTING.md）逐行一致性。"""

    GATE_COMMANDS = [
        "ruff check .",
        "ruff format --check .",
        "pre-commit run --all-files",
        "pyright",
        "python -m pytest tests/unit/ -v --tb=short",
    ]
    DOC_COMMANDS = [
        "python scripts/check_docs_consistency.py",
        "python -m pytest tests/unit/test_docs_consistency.py",
    ]

    @classmethod
    def _contributing_with_block(cls, gate: list[str], doc: list[str]) -> str:
        """构造带受控块的 CONTRIBUTING.md 片段（与真实正本同构，命令列表可注入反例）。"""
        gate_chain = " → ".join(f"`{c}`" for c in gate)
        doc_chain = " + ".join(f"`{c}`" for c in doc)
        return (
            "## 常用开发与测试命令\n\n"
            "<!-- generated:min-verify-commands -->\n"
            f"- **变更相关门禁**（提交/PR 前，顺序与 `.github/workflows/ci_cd.yml` 一致）：{gate_chain}\n"
            f"- **仅 Markdown / 治理文档改动**：{doc_chain}\n"
            "<!-- /generated -->\n"
        )

    @staticmethod
    def _agents_with_mirror(lines: list[str]) -> str:
        return "<!-- generated:min-verify-commands -->\n" + "\n".join(lines) + "\n<!-- /generated -->\n"

    def test_min_verify_commands_pass_on_current_repo(self):
        """真实仓库端到端：正本受控块解析渲染 == AGENTS.md 镜像."""
        from check_docs_consistency import check_agents_md_min_verify_commands

        errors = check_agents_md_min_verify_commands()
        assert errors == [], f"最小验证命令区块应通过, got: {errors}"

    def test_render_from_canonical_block_passes(self, tmp_path, monkeypatch):
        """正本受控块解析 → 渲染 → AGENTS.md 镜像逐行一致 → 通过."""
        from check_docs_consistency import _render_agents_min_verify_lines, check_agents_md_min_verify_commands

        agents = tmp_path / "AGENTS.md"
        agents.write_text(
            self._agents_with_mirror(_render_agents_min_verify_lines(self.GATE_COMMANDS, self.DOC_COMMANDS)),
            encoding="utf-8",
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text(self._contributing_with_block(self.GATE_COMMANDS, self.DOC_COMMANDS), encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert errors == [], f"渲染自受控块应通过, got: {errors}"

    def test_detects_parameter_change_not_synced_to_mirror(self, tmp_path, monkeypatch):
        """反例（F02）：正本块命令参数变化而镜像未同步 → 逐行比较报不一致（旧常量渲染漏检）."""
        from check_docs_consistency import _render_agents_min_verify_lines, check_agents_md_min_verify_commands

        changed_gate = [*self.GATE_COMMANDS[:-1], "python -m pytest tests/unit/ -v --tb=long"]
        agents = tmp_path / "AGENTS.md"
        agents.write_text(
            self._agents_with_mirror(_render_agents_min_verify_lines(self.GATE_COMMANDS, self.DOC_COMMANDS)),
            encoding="utf-8",
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text(self._contributing_with_block(changed_gate, self.DOC_COMMANDS), encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert any("不一致" in e for e in errors), f"应检出参数变化漂移, got: {errors}"

    def test_detects_order_swap_not_synced_to_mirror(self, tmp_path, monkeypatch):
        """反例（F02）：正本块命令顺序交换 → 逐行比较捕获（旧子串检查漏检有序性）."""
        from check_docs_consistency import _render_agents_min_verify_lines, check_agents_md_min_verify_commands

        swapped_gate = [self.GATE_COMMANDS[1], self.GATE_COMMANDS[0], *self.GATE_COMMANDS[2:]]
        agents = tmp_path / "AGENTS.md"
        agents.write_text(
            self._agents_with_mirror(_render_agents_min_verify_lines(self.GATE_COMMANDS, self.DOC_COMMANDS)),
            encoding="utf-8",
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text(self._contributing_with_block(swapped_gate, self.DOC_COMMANDS), encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert any("不一致" in e for e in errors), f"应检出顺序漂移, got: {errors}"

    def test_detects_command_removal_not_synced_to_mirror(self, tmp_path, monkeypatch):
        """反例（F02）：正本块删除一条命令 → 镜像仍含该命令 → 报不一致."""
        from check_docs_consistency import _render_agents_min_verify_lines, check_agents_md_min_verify_commands

        agents = tmp_path / "AGENTS.md"
        agents.write_text(
            self._agents_with_mirror(_render_agents_min_verify_lines(self.GATE_COMMANDS, self.DOC_COMMANDS)),
            encoding="utf-8",
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text(
            self._contributing_with_block(self.GATE_COMMANDS[:-1], self.DOC_COMMANDS), encoding="utf-8"
        )
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert any("不一致" in e for e in errors), f"应检出命令删除漂移, got: {errors}"

    def test_detects_missing_canonical_block_in_contributing(self, tmp_path, monkeypatch):
        """反例（F02）：正本 CONTRIBUTING.md 缺受控块 → fail-closed 报错（取代旧子串检查）."""
        from check_docs_consistency import _render_agents_min_verify_lines, check_agents_md_min_verify_commands

        agents = tmp_path / "AGENTS.md"
        agents.write_text(
            self._agents_with_mirror(_render_agents_min_verify_lines(self.GATE_COMMANDS, self.DOC_COMMANDS)),
            encoding="utf-8",
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("# CONTRIBUTING\n\n（无受控块）\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert any("缺少最小验证命令受控块标记" in e for e in errors), f"应检出正本块缺失, got: {errors}"

    def test_detects_duplicate_command_in_block(self, tmp_path, monkeypatch):
        """反例（F02）：受控块链内重复命令 → 解析层显式报错（旧机制无法发现）."""
        from check_docs_consistency import check_agents_md_min_verify_commands

        dup_gate = [*self.GATE_COMMANDS, self.GATE_COMMANDS[0]]
        agents = tmp_path / "AGENTS.md"
        agents.write_text(self._agents_with_mirror(["（占位镜像）"]), encoding="utf-8")
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text(self._contributing_with_block(dup_gate, self.DOC_COMMANDS), encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert any("重复命令" in e for e in errors), f"应检出受控块重复命令, got: {errors}"

    def test_detects_unrecognized_line_in_block(self, tmp_path, monkeypatch):
        """反例（F02/F20 修法）：受控块**内**含第三条未知 bullet → 拒绝（防新增行被静默丢弃）.

        检视 §6.2 修法：额外行必须插在结束标记前（受控块内部），使「仅目标违规改变」
        即可让反例失败——旧夹具把额外行写在块外，反例变因不唯一.
        """
        from check_docs_consistency import check_agents_md_min_verify_commands

        agents = tmp_path / "AGENTS.md"
        agents.write_text(self._agents_with_mirror(["（占位镜像）"]), encoding="utf-8")
        content = self._contributing_with_block(self.GATE_COMMANDS, self.DOC_COMMANDS)
        tampered = content.replace(
            "<!-- /generated -->",
            "- **额外行**：`some cmd`\n<!-- /generated -->",
            1,
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text(tampered, encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert any("无法识别" in e for e in errors), f"应检出受控块未知行, got: {errors}"

    def test_prose_outside_block_with_same_text_passes(self, tmp_path, monkeypatch):
        """通过对照（F20/Q08）：同样文本出现在受控块外（同一小节普通说明）→ 不报「无法识别」.

        证明反例变因唯一：同节普通说明列表不得被泛禁；只有块内未知行才触发失败.
        """
        from check_docs_consistency import _render_agents_min_verify_lines, check_agents_md_min_verify_commands

        agents = tmp_path / "AGENTS.md"
        agents.write_text(
            self._agents_with_mirror(_render_agents_min_verify_lines(self.GATE_COMMANDS, self.DOC_COMMANDS)),
            encoding="utf-8",
        )
        content = self._contributing_with_block(self.GATE_COMMANDS, self.DOC_COMMANDS)
        prose = content + "\n- **额外行**：`some cmd`\n\n（同一小节的普通说明，不在受控块内）\n"
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text(prose, encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert errors == [], f"同节块外普通说明不得误报, got: {errors}"

    def test_same_bullet_outside_block_passes_but_inside_block_rejected(self, tmp_path, monkeypatch):
        """对照（Q08）：同一目标行只改变块内/块外位置——块外同节通过，块内第三条未知命令拒绝."""
        from check_docs_consistency import _render_agents_min_verify_lines, check_agents_md_min_verify_commands

        agents = tmp_path / "AGENTS.md"
        agents.write_text(
            self._agents_with_mirror(_render_agents_min_verify_lines(self.GATE_COMMANDS, self.DOC_COMMANDS)),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        base = self._contributing_with_block(self.GATE_COMMANDS, self.DOC_COMMANDS)
        extra = "- **额外行**：`some cmd`\n"

        outside = tmp_path / "CONTRIBUTING_outside.md"
        outside.write_text(base + "\n" + extra, encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", outside)
        assert check_agents_md_min_verify_commands() == [], "块外同节普通说明应通过"

        inside = tmp_path / "CONTRIBUTING_inside.md"
        inside.write_text(base.replace("<!-- /generated -->", extra + "<!-- /generated -->", 1), encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", inside)
        errors = check_agents_md_min_verify_commands()
        assert any("无法识别" in e for e in errors), f"块内第三条未知命令应拒绝, got: {errors}"

    def test_duplicate_command_declaration_outside_block_rejected(self, tmp_path, monkeypatch):
        """反例（F02/Q08）：受控块外同节重复「变更相关门禁」命令声明 → 拒绝."""
        from check_docs_consistency import check_agents_md_min_verify_commands

        agents = tmp_path / "AGENTS.md"
        agents.write_text(self._agents_with_mirror(["（占位镜像）"]), encoding="utf-8")
        content = self._contributing_with_block(self.GATE_COMMANDS, self.DOC_COMMANDS)
        duplicated = content + "\n- **变更相关门禁**：`ruff check .`\n"
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text(duplicated, encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert any("重复命令声明" in e for e in errors), f"应检出块外重复命令声明, got: {errors}"

    def test_detects_bullet_without_colon_separator(self, tmp_path, monkeypatch):
        """反例（F02）：受控块 bullet 缺「：」分隔 → 解析层 fail-closed 报错."""
        from check_docs_consistency import check_agents_md_min_verify_commands

        agents = tmp_path / "AGENTS.md"
        agents.write_text(self._agents_with_mirror(["（占位镜像）"]), encoding="utf-8")
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text(
            "<!-- generated:min-verify-commands -->\n"
            f"- **变更相关门禁** `{'` → `'.join(self.GATE_COMMANDS)}`\n"
            f"- **仅 Markdown / 治理文档改动**：`{self.DOC_COMMANDS[0]}` + `{self.DOC_COMMANDS[1]}`\n"
            "<!-- /generated -->\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert any("缺少「：」分隔" in e for e in errors), f"应检出 bullet 缺分隔, got: {errors}"

    def test_fenced_samples_do_not_override_author_block(self, tmp_path, monkeypatch):
        """Q07：前置/后置围栏样例中的同名块标记与命令不得冒充作者源.

        旧实现以全文 find 定位块，会命中围栏样例；修法消费块扫描器的已验证区间，
        围栏内标记只是示例文本，解析结果仍来自真实受控块。
        """
        from check_docs_consistency import _render_agents_min_verify_lines, check_agents_md_min_verify_commands

        agents = tmp_path / "AGENTS.md"
        agents.write_text(
            self._agents_with_mirror(_render_agents_min_verify_lines(self.GATE_COMMANDS, self.DOC_COMMANDS)),
            encoding="utf-8",
        )
        sample = (
            "```markdown\n"
            "<!-- generated:min-verify-commands -->\n"
            "- **变更相关门禁**：`evil command before`\n"
            "- **仅 Markdown / 治理文档改动**：`evil doc before`\n"
            "<!-- /generated -->\n"
            "```\n\n"
        )
        after_sample = (
            "\n```markdown\n"
            "<!-- generated:min-verify-commands -->\n"
            "- **变更相关门禁**：`evil command after`\n"
            "- **仅 Markdown / 治理文档改动**：`evil doc after`\n"
            "<!-- /generated -->\n"
            "```\n"
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text(
            sample + self._contributing_with_block(self.GATE_COMMANDS, self.DOC_COMMANDS) + after_sample,
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert errors == [], f"围栏样例不得改变作者命令, got: {errors}"

    def test_fenced_sample_without_real_block_is_rejected(self, tmp_path, monkeypatch):
        """Q07：删除真实受控块但保留围栏样例 → 仍 fail-closed 拒绝（样例不冒作者源）."""
        from check_docs_consistency import _render_agents_min_verify_lines, check_agents_md_min_verify_commands

        agents = tmp_path / "AGENTS.md"
        agents.write_text(
            self._agents_with_mirror(_render_agents_min_verify_lines(self.GATE_COMMANDS, self.DOC_COMMANDS)),
            encoding="utf-8",
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text(
            "## 常用开发与测试命令\n\n"
            "```markdown\n"
            "<!-- generated:min-verify-commands -->\n"
            f"- **变更相关门禁**：`{self.GATE_COMMANDS[0]}`\n"
            f"- **仅 Markdown / 治理文档改动**：`{self.DOC_COMMANDS[0]}`\n"
            "<!-- /generated -->\n"
            "```\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert any("缺少最小验证命令受控块标记" in e for e in errors), f"应拒绝仅有围栏样例的正本, got: {errors}"

    def test_stray_declaration_after_real_block_still_rejected(self, tmp_path, monkeypatch):
        """Q07 回归：跳过围栏样例不得削弱 F02/Q08——块后同节真实重复命令声明仍 fail-closed."""
        from check_docs_consistency import _render_agents_min_verify_lines, check_agents_md_min_verify_commands

        agents = tmp_path / "AGENTS.md"
        agents.write_text(
            self._agents_with_mirror(_render_agents_min_verify_lines(self.GATE_COMMANDS, self.DOC_COMMANDS)),
            encoding="utf-8",
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text(
            self._contributing_with_block(self.GATE_COMMANDS, self.DOC_COMMANDS)
            + "- **变更相关门禁**：`evil command outside block`\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_agents_md_min_verify_commands()
        assert any("重复命令声明" in e for e in errors), f"块外重复命令声明应拒绝, got: {errors}"

    def test_detects_missing_block_marker(self, tmp_path, monkeypatch):
        """AGENTS.md 缺生成区块标记 → 报错（不静默通过）."""
        from check_docs_consistency import check_agents_md_min_verify_commands

        agents = tmp_path / "AGENTS.md"
        agents.write_text("# AGENTS.md\n\n无生成区块\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)

        errors = check_agents_md_min_verify_commands()
        assert any("缺少最小验证命令生成区块标记" in e for e in errors), f"应检出缺标记, got: {errors}"


class TestClaudeExecutiveSync:
    """CLAUDE.md 顶部摘要生成区块与 redlines.yml 一致性契约测试 (F-04, 机制延续 DOC-08)."""

    def test_claude_md_has_generated_executive_block(self):
        """CLAUDE.md 顶部摘要含生成区块包裹标记."""
        from check_docs_consistency import CLAUDE_PATH

        content = CLAUDE_PATH.read_text(encoding="utf-8")
        assert "<!-- generated:claude-executive -->" in content, "缺少摘要生成区块起始标记"
        assert "<!-- /generated -->" in content, "缺少生成区块结束标记"

    def test_render_claude_executive_block_covers_exceptionable(self):
        """渲染结果须同时包含 INVARIANT 全量 与 EXCEPTIONABLE 全量 (R1 不可再被漏列)."""
        from check_docs_consistency import _render_claude_executive_block

        lines = _render_claude_executive_block()
        inv_line = next(ln for ln in lines if "INVARIANT" in ln)
        exc_line = next(ln for ln in lines if "EXCEPTIONABLE" in ln)
        assert "R1" in exc_line, f"可豁免清单应含 R1, got: {exc_line}"
        assert "R5" in exc_line, f"可豁免清单应含 R5, got: {exc_line}"
        assert "R2" in inv_line and "R10" in inv_line, f"INVARIANT 清单应前后齐备, got: {inv_line}"

    def test_check_claude_executive_sync_passes(self):
        """真实 CLAUDE.md 顶部摘要应与 redlines.yml 渲染一致 (无错误)."""
        from check_docs_consistency import check_claude_executive_sync

        assert check_claude_executive_sync() == []

    def test_detects_claude_executive_drift(self, tmp_path, monkeypatch):
        """篡改 CLAUDE.md 摘要生成区块 → check_claude_executive_sync() 报错.

        检视 §6.2 F20 修法：tampered_lines 一次 join 得 tampered_content 直接写入，
        不得对已 join 的字符串二次 join（旧夹具逐字符拼接使断言对象失真）.
        """
        import check_docs_consistency as cdc
        from check_docs_consistency import _render_claude_executive_block

        lines = _render_claude_executive_block()
        tampered_lines = [lines[0], lines[1].replace("R1", "R99"), *lines[2:]]
        tampered_content = "\n".join(tampered_lines)
        tmp_claude = tmp_path / "CLAUDE.md"
        tmp_claude.write_text(
            "# CLAUDE.md\n\n## 本次会话必须遵守\n\n> 引述\n>\n"
            "<!-- generated:claude-executive -->\n" + tampered_content + "\n<!-- /generated -->\n\n## 正文\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", tmp_claude)

        errors = cdc.check_claude_executive_sync()
        assert len(errors) > 0, "应检出摘要生成区块漂移, got no errors"
        assert any("不一致" in e for e in errors), f"错误信息应含『不一致』, got: {errors}"

    def test_executive_block_with_prose_outside_passes(self, tmp_path, monkeypatch):
        """通过对照（F20）：生成区块正确、块外普通正文存在 → 通过.

        证明「仅目标违规改变即可使反例失败」：块外正文不参与区块一致性比对.
        """
        import check_docs_consistency as cdc
        from check_docs_consistency import _render_claude_executive_block

        lines = _render_claude_executive_block()
        tmp_claude = tmp_path / "CLAUDE.md"
        tmp_claude.write_text(
            "# CLAUDE.md\n\n## 本次会话必须遵守\n\n> 引述\n>\n"
            "<!-- generated:claude-executive -->\n"
            + "\n".join(lines)
            + "\n<!-- /generated -->\n\n## 正文\n\n- **额外行**：`some cmd`\n\n普通正文段落。\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", tmp_claude)

        errors = cdc.check_claude_executive_sync()
        assert errors == [], f"块外普通正文不得误伤，got: {errors}"


class TestClaudeSelfCheckSync:
    """CLAUDE.md 人工评审红线可执行自查清单生成区块与 redlines.yml 一致性契约测试 (H2).

    与 TestClaudeExecutiveSync 同机制：`self_check` 字段承载可执行自查判据，渲染进
    CLAUDE.md §3.1 的 `<!-- generated:redlines-self-check -->` 区块（check_claude_self_check_sync
    守护），把需人工评审红线的「尤须 AI 自查」从态度变为可勾选清单。
    """

    def test_claude_md_has_generated_self_check_block(self):
        """CLAUDE.md §3.1 含自查清单生成区块包裹标记."""
        from check_docs_consistency import CLAUDE_PATH

        content = CLAUDE_PATH.read_text(encoding="utf-8")
        assert "<!-- generated:redlines-self-check -->" in content, "缺少自查清单生成区块起始标记"
        assert "<!-- /generated -->" in content, "缺少生成区块结束标记"

    def test_render_self_check_covers_r5_r17_r21(self):
        """渲染结果须覆盖 R5 / R17 / R21 三条已给判据的零自动化红线."""
        from check_docs_consistency import _render_claude_self_check_lines

        lines = _render_claude_self_check_lines()
        joined = "\n".join(lines)
        for rid in ("R5", "R17", "R21"):
            assert f"**{rid} " in joined, f"自查清单应含 {rid}, got: {joined}"
        assert "R5" in lines[0] and "R17" in lines[0] and "R21" in lines[0], f"首行应列出红线 ID, got: {lines[0]}"

    def test_check_claude_self_check_sync_passes(self):
        """真实 CLAUDE.md 自查清单应与 redlines.yml 渲染一致（无错误）."""
        from check_docs_consistency import check_claude_self_check_sync

        assert check_claude_self_check_sync() == []

    def test_detects_self_check_drift(self, tmp_path, monkeypatch):
        """篡改 CLAUDE.md 自查清单生成区块 → check_claude_self_check_sync() 报错."""
        import check_docs_consistency as cdc
        from check_docs_consistency import _render_claude_self_check_lines

        lines = _render_claude_self_check_lines()
        tampered = [lines[0]] + [lines[1].replace("R5", "R99")] + lines[2:]
        tmp_claude = tmp_path / "CLAUDE.md"
        tmp_claude.write_text(
            "# CLAUDE.md\n\n## 正文\n\n> 引述\n>\n"
            "<!-- generated:redlines-self-check -->\n" + "\n".join(tampered) + "\n<!-- /generated -->\n\n## 尾\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", tmp_claude)

        errors = cdc.check_claude_self_check_sync()
        assert len(errors) > 0, "应检出自查清单生成区块漂移, got no errors"
        assert any("不一致" in e for e in errors), f"错误信息应含『不一致』, got: {errors}"

    def test_empty_self_check_field_rejected(self, tmp_path, monkeypatch):
        """self_check 声明为空列表 → 形态校验报错（不得用空判据做形式合规）."""
        import yaml

        import check_docs_consistency as cdc
        from check_docs_consistency import REDLINES_YAML_PATH

        data = yaml.safe_load(REDLINES_YAML_PATH.read_text(encoding="utf-8"))
        for entry in data["redlines"]:
            if entry["id"] == "R17":
                entry["self_check"] = []
        tmp_yml = tmp_path / "redlines_empty_self_check.yml"
        tmp_yml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", tmp_yml)

        errors = cdc.check_claude_self_check_sync()
        assert any("self_check" in e for e in errors), f"应报 self_check 形态错误, got: {errors}"

    def test_malformed_redlines_yaml_fails_closed(self, tmp_path, monkeypatch):
        """redlines.yml 缺 redlines 列表 → fail-closed 报错（不因渲染抛未捕获异常）."""
        import check_docs_consistency as cdc

        tmp_yml = tmp_path / "redlines_no_list.yml"
        tmp_yml.write_text("not_redlines: 1\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.REDLINES_YAML_PATH", tmp_yml)

        errors = cdc.check_claude_self_check_sync()
        assert any("redlines" in e for e in errors), f"应 fail-closed 报缺少 redlines 列表, got: {errors}"


class TestRulesetMetadataConsistency:
    """规则集元数据一致性（DOC-01）：ruleset_version 派生视图同步 + last_reviewed 复核门."""

    def _write_changelog(
        self,
        tmp_path,
        version="1.6.0",
        date_str="2026-09-14",
        affected="CLAUDE.md、AGENTS.md、CONTRIBUTING.md",
        with_affected_column=True,
    ):
        changelog = tmp_path / "ruleset-changelog.md"
        header = (
            "| ruleset_version | 变更日期 | 变更摘要 | 受影响对象 |\n"
            "|-----------------|----------|---------|-----------|\n"
            f"| {version} | {date_str} | x | {affected} |\n"
        )
        legacy = (
            "| ruleset_version | 变更日期 | 变更摘要 |\n"
            "|-----------------|----------|---------|\n"
            f"| {version} | {date_str} | x |\n"
        )
        changelog.write_text("## 变更记录\n\n" + (header if with_affected_column else legacy), encoding="utf-8")
        return changelog

    def _write_three(
        self,
        tmp_path,
        reviewed="2026-09-17",
        claude_reviewed=None,
        contributing_reviewed=None,
        agents_reviewed=None,
        agents_missing_reviewed=False,
    ):
        claude = tmp_path / "CLAUDE.md"
        contributing = tmp_path / "CONTRIBUTING.md"
        agents = tmp_path / "AGENTS.md"
        claude.write_text(
            f"> - ruleset_version: 1.6.0\n> - last_reviewed: {claude_reviewed or reviewed}\n", encoding="utf-8"
        )
        contributing.write_text(
            f"> - ruleset_version: 1.6.0\n> - last_reviewed: {contributing_reviewed or reviewed}\n",
            encoding="utf-8",
        )
        if agents_missing_reviewed:
            agents.write_text("> - ruleset_version: 1.6.0\n", encoding="utf-8")
        else:
            agents.write_text(
                f"> - ruleset_version: 1.6.0\n> - last_reviewed: {agents_reviewed or reviewed}\n",
                encoding="utf-8",
            )
        return claude, contributing, agents

    def _patch_all(self, monkeypatch, changelog, docs):
        claude, contributing, agents = docs
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.RULESET_CHANGELOG_PATH", changelog)

    def test_metadata_pass_on_current_repo(self):
        """真实 CLAUDE.md / CONTRIBUTING.md / AGENTS.md 应满足元数据同步（无错误）."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        assert check_ruleset_metadata_consistency() == []

    def test_detects_ruleset_version_drift(self, tmp_path, monkeypatch):
        """ruleset_version 不一致 → 报错（fail closed）."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        claude = tmp_path / "CLAUDE.md"
        contributing = tmp_path / "CONTRIBUTING.md"
        agents = tmp_path / "AGENTS.md"
        claude.write_text("> - ruleset_version: 1.3.0\n> - last_reviewed: 2026-09-20\n", encoding="utf-8")
        contributing.write_text("> - ruleset_version: 1.2.0\n> - last_reviewed: 2026-09-20\n", encoding="utf-8")
        agents.write_text("> - ruleset_version: 1.3.0\n> - last_reviewed: 2026-09-20\n", encoding="utf-8")
        changelog = self._write_changelog(tmp_path, version="1.3.0", affected="—")
        self._patch_all(monkeypatch, changelog, (claude, contributing, agents))

        errors = check_ruleset_metadata_consistency()
        assert any("ruleset_version 漂移" in e for e in errors), f"应检出 ruleset_version 漂移, got: {errors}"

    def test_detects_missing_metadata(self, tmp_path, monkeypatch):
        """任一份文件缺元数据字段 → 报错."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        claude = tmp_path / "CLAUDE.md"
        contributing = tmp_path / "CONTRIBUTING.md"
        agents = tmp_path / "AGENTS.md"
        claude.write_text("# no ruleset metadata\n", encoding="utf-8")
        contributing.write_text("> - ruleset_version: 1.3.0\n> - last_reviewed: 2026-09-20\n", encoding="utf-8")
        agents.write_text("> - ruleset_version: 1.3.0\n> - last_reviewed: 2026-09-20\n", encoding="utf-8")
        changelog = self._write_changelog(tmp_path, version="1.3.0", affected="—")
        self._patch_all(monkeypatch, changelog, (claude, contributing, agents))

        errors = check_ruleset_metadata_consistency()
        assert any("CLAUDE.md 缺少 ruleset_version" in e for e in errors), f"应检出缺字段, got: {errors}"

    def test_detects_agents_ruleset_version_drift(self, tmp_path, monkeypatch):
        """AGENTS.md 的 ruleset_version 与 CLAUDE 不一致 → 报错（DOC-13 纳入跨工具入口）."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        claude = tmp_path / "CLAUDE.md"
        contributing = tmp_path / "CONTRIBUTING.md"
        agents = tmp_path / "AGENTS.md"
        claude.write_text("> - ruleset_version: 1.3.0\n> - last_reviewed: 2026-09-20\n", encoding="utf-8")
        contributing.write_text("> - ruleset_version: 1.3.0\n> - last_reviewed: 2026-09-20\n", encoding="utf-8")
        agents.write_text("> - ruleset_version: 1.2.0\n> - last_reviewed: 2026-09-20\n", encoding="utf-8")
        changelog = self._write_changelog(tmp_path, version="1.3.0", affected="—")
        self._patch_all(monkeypatch, changelog, (claude, contributing, agents))

        errors = check_ruleset_metadata_consistency()
        assert any("AGENTS.md" in e and "!=" in e for e in errors), f"应检出 AGENTS 漂移, got: {errors}"

    def test_agents_missing_ruleset_version(self, tmp_path, monkeypatch):
        """AGENTS.md 存在但缺 ruleset_version → 报错."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        claude = tmp_path / "CLAUDE.md"
        contributing = tmp_path / "CONTRIBUTING.md"
        agents = tmp_path / "AGENTS.md"
        claude.write_text("> - ruleset_version: 1.3.0\n> - last_reviewed: 2026-09-20\n", encoding="utf-8")
        contributing.write_text("> - ruleset_version: 1.3.0\n> - last_reviewed: 2026-09-20\n", encoding="utf-8")
        agents.write_text("# AGENTS.md\n", encoding="utf-8")
        changelog = self._write_changelog(tmp_path, version="1.3.0", affected="—")
        self._patch_all(monkeypatch, changelog, (claude, contributing, agents))

        errors = check_ruleset_metadata_consistency()
        assert any("AGENTS.md 缺少 ruleset_version" in e for e in errors), f"应检出 AGENTS 缺字段, got: {errors}"

    def test_passes_when_last_reviewed_not_earlier_than_changelog(self, tmp_path, monkeypatch):
        """三份 last_reviewed 均不早于 changelog 顶行变更日期 → 无错误."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        docs = self._write_three(tmp_path, reviewed="2026-09-17")
        changelog = self._write_changelog(tmp_path, date_str="2026-09-14")
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_metadata_consistency()
        assert errors == [], f"应无错误, got: {errors}"

    def test_detects_last_reviewed_earlier_than_changelog(self, tmp_path, monkeypatch):
        """受影响对象 last_reviewed 早于 changelog 顶行变更日期 → 报错（DS-05）."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        docs = self._write_three(tmp_path, reviewed="2026-09-03")
        changelog = self._write_changelog(tmp_path, date_str="2026-09-14")
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_metadata_consistency()
        assert any("早于" in e and "ruleset-changelog" in e for e in errors), f"应检出 changelog 倒挂, got: {errors}"

    def test_unaffected_docs_keep_real_review_dates(self, tmp_path, monkeypatch):
        """未被顶行「受影响对象」列出：日期可早于顶行日期、也可早于其他文档 → 无错误."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        docs = self._write_three(
            tmp_path,
            claude_reviewed="2026-09-17",
            contributing_reviewed="2026-08-01",
            agents_reviewed="2026-07-01",
        )
        changelog = self._write_changelog(tmp_path, date_str="2026-09-14", affected="CLAUDE.md")
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_metadata_consistency()
        assert errors == [], f"未受影响文档不应被日期门约束, got: {errors}"

    def test_detects_affected_doc_not_reviewed(self, tmp_path, monkeypatch):
        """受影响对象 last_reviewed 早于顶行日期 → 精确报出该文档."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        docs = self._write_three(tmp_path, claude_reviewed="2026-09-17", agents_reviewed="2026-09-01")
        changelog = self._write_changelog(tmp_path, date_str="2026-09-14", affected="CLAUDE.md、AGENTS.md")
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_metadata_consistency()
        assert any("AGENTS.md" in e and "早于" in e for e in errors), f"应检出受影响 AGENTS 未复核, got: {errors}"
        assert not any("CLAUDE.md last_reviewed" in e for e in errors), f"不应误报已复核的 CLAUDE, got: {errors}"

    def test_detects_agents_missing_last_reviewed(self, tmp_path, monkeypatch):
        """AGENTS 存在但缺 last_reviewed → 报错（DS-05 纳入双重同步）."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        docs = self._write_three(tmp_path, agents_missing_reviewed=True)
        changelog = self._write_changelog(tmp_path, date_str="2026-09-14", affected="AGENTS.md")
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_metadata_consistency()
        assert any("AGENTS.md 缺少 last_reviewed" in e for e in errors), (
            f"应检出 AGENTS 缺 last_reviewed, got: {errors}"
        )

    def test_missing_affected_column_fails_closed(self, tmp_path, monkeypatch):
        """顶行缺「受影响对象」列 → fail-closed（不得静默放行复核门）."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        docs = self._write_three(tmp_path)
        changelog = self._write_changelog(tmp_path, with_affected_column=False)
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_metadata_consistency()
        assert any("受影响对象" in e for e in errors), f"应检出缺受影响对象列, got: {errors}"

    def test_unknown_affected_object_fails_closed(self, tmp_path, monkeypatch):
        """受影响对象含未受复核门守护的文档 → fail-closed（防止拼写/越界绕过）."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        docs = self._write_three(tmp_path)
        changelog = self._write_changelog(tmp_path, affected="CLAUDE.md、README.md")
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_metadata_consistency()
        assert any("未受复核门守护" in e and "README.md" in e for e in errors), (
            f"应检出未受守护的受影响对象, got: {errors}"
        )

    def test_invalid_review_date_fails_closed(self, tmp_path, monkeypatch):
        """last_reviewed 非合法日期 → 报错."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        docs = self._write_three(tmp_path, reviewed="2026-13-40")
        changelog = self._write_changelog(tmp_path, affected="—")
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_metadata_consistency()
        assert any("不是合法日期" in e for e in errors), f"应检出非法日期, got: {errors}"

    def test_missing_changelog_fails_closed(self, tmp_path, monkeypatch):
        """变更日志缺失 → 不得静默通过复核门."""
        from check_docs_consistency import check_ruleset_metadata_consistency

        docs = self._write_three(tmp_path)
        missing = tmp_path / "_absent" / "ruleset-changelog.md"
        self._patch_all(monkeypatch, missing, docs)

        errors = check_ruleset_metadata_consistency()
        assert any("ruleset-changelog" in e for e in errors), f"应检出变更日志缺失, got: {errors}"


class TestDecisionTreeMapping:
    """决策树与机器可读镜像逐行绑定一致（DOC-04）：CLAUDE.md §1.8 ↔ canonical-topics.yml.

    F03：路径集合相等不保证任务归属相等——§1.8 每个数据行以行尾 `<!-- route: ... -->` 锚
    声明承载的 yml topic id，检查按「行 → 锚 id → canonical」精确绑定；两行入口交换、
    合并成员删除、行内夹带其他正本、缺锚行均须检出（失败用例见本类各 test_detects_*）。
    """

    def test_mapping_pass_on_current_repo(self):
        """真实 §1.8 决策树与 canonical-topics.yml 应逐行绑定一致（无错误）."""
        from check_docs_consistency import check_decision_tree_mapping

        assert check_decision_tree_mapping() == []

    def test_detects_claude_target_not_registered(self, tmp_path, monkeypatch):
        """§1.8 引用的路径未在 yml 登记 → 报错."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            "## 1.8 任务类型 → 必读文件\n"
            "| 任务类型 | 必读入口 |\n"
            "| --- | --- |\n"
            "| X | [foo](./docs/patterns/foo.md) <!-- route: foo --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump({"topics": [{"id": "bar", "title": "Bar", "canonical": "docs/patterns/bar.md"}]}),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any("docs/patterns/foo.md" in e and "未在 canonical-topics.yml" in e for e in errors), (
            f"应检出 §1.8 目标未登记, got: {errors}"
        )

    def test_detects_yml_canonical_missing_in_claude(self, tmp_path, monkeypatch):
        """yml 主题未锚定到 §1.8 任何行 → 报错."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            "## 1.8 任务类型 → 必读文件\n"
            "| 任务类型 | 必读入口 |\n"
            "| --- | --- |\n"
            "| X | [foo](./docs/patterns/foo.md) <!-- route: foo --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        # yml 追加一个宪法未锚定的主题，制造反向漂移
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {"id": "foo", "title": "Foo", "canonical": "docs/patterns/foo.md"},
                        {"id": "orphan", "title": "Orphan", "canonical": "CONTRIBUTING.md"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any("CONTRIBUTING.md" in e and "未锚定到 CLAUDE.md" in e for e in errors), (
            f"应检出反向漂移, got: {errors}"
        )

    def test_detects_route_swap_between_rows(self, tmp_path, monkeypatch):
        """F03 核心反例：两行合法入口交换（路径集合不变）→ 必须逐行报错."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        header = "## 1.8 任务类型 → 必读文件\n| 任务类型 | 必读入口 |\n| --- | --- |\n"
        # 交换后：strategy 行指 dao 正本、dao 行指 strategy 正本（交换前为各自正本，可通过）
        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            header
            + "| 策略 | [s](./docs/patterns/dao-pattern.md) <!-- route: strategy --> |\n"
            + "| DAO | [d](./docs/patterns/strategy-template.md) <!-- route: dao --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {"id": "strategy", "title": "S", "canonical": "docs/patterns/strategy-template.md"},
                        {"id": "dao", "title": "D", "canonical": "docs/patterns/dao-pattern.md"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any("第 1 行" in e and "docs/patterns/strategy-template.md" in e for e in errors), (
            f"应检出第 1 行 strategy 锚的 canonical 缺席, got: {errors}"
        )
        assert any("第 1 行" in e and "docs/patterns/dao-pattern.md" in e for e in errors), (
            f"应检出第 1 行入口夹带 dao 正本, got: {errors}"
        )

    def test_route_binding_passes_before_swap(self, tmp_path, monkeypatch):
        """交换前的正确配置应通过（防交换用例误报，证明报错来自交换而非结构）."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        header = "## 1.8 任务类型 → 必读文件\n| 任务类型 | 必读入口 |\n| --- | --- |\n"
        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            header
            + "| 策略 | [s](./docs/patterns/strategy-template.md) <!-- route: strategy --> |\n"
            + "| DAO | [d](./docs/patterns/dao-pattern.md) <!-- route: dao --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {"id": "strategy", "title": "S", "canonical": "docs/patterns/strategy-template.md"},
                        {"id": "dao", "title": "D", "canonical": "docs/patterns/dao-pattern.md"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        assert check_decision_tree_mapping() == []

    def test_detects_row_entry_replaced_with_other_canonical(self, tmp_path, monkeypatch):
        """行入口被换成另一已登记正本（另一存在章节）→ 逐行报错."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        header = "## 1.8 任务类型 → 必读文件\n| 任务类型 | 必读入口 |\n| --- | --- |\n"
        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            header
            + "| VM | [v](./docs/patterns/strategy-template.md) <!-- route: viewmodel --> |\n"
            + "| 策略 | [s](./docs/patterns/strategy-template.md) <!-- route: strategy --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {"id": "viewmodel", "title": "VM", "canonical": "docs/patterns/mvvm.md"},
                        {"id": "strategy", "title": "S", "canonical": "docs/patterns/strategy-template.md"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any("第 1 行" in e and "docs/patterns/mvvm.md" in e for e in errors), (
            f"应检出 viewmodel 锚的 canonical 缺席该行入口, got: {errors}"
        )
        assert any("第 1 行" in e and "docs/patterns/strategy-template.md" in e for e in errors), (
            f"应检出第 1 行入口不属于其锚点主题, got: {errors}"
        )

    def test_detects_shared_canonical_topic_misassigned(self, tmp_path, monkeypatch):
        """共享 canonical 的行承载主题与锚点声明不一致（归属错配）→ 逐行报错."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        claude = tmp_path / "CLAUDE.md"
        # 行 1 锚点声明承载 a,b，但行入口写的是 c 的正本 flet/README（a/b 的 canonical 是 mvvm.md）；
        # 行 2 正确承载 c（保证 flet/README 已登记，夹带检查与方向 1 职责分离）
        claude.write_text(
            "## 1.8 任务类型 → 必读文件\n"
            "| 任务类型 | 必读入口 |\n"
            "| --- | --- |\n"
            "| 主题 A | [docs/flet/README.md](./docs/flet/README.md) <!-- route: a,b --> |\n"
            "| 主题 C | [docs/flet/README.md](./docs/flet/README.md) <!-- route: c --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {"id": "a", "title": "A", "canonical": "docs/patterns/mvvm.md"},
                        {"id": "b", "title": "B", "canonical": "docs/patterns/mvvm.md"},
                        {"id": "c", "title": "C", "canonical": "docs/flet/README.md"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any("第 1 行" in e and "docs/patterns/mvvm.md" in e and "不在该行入口" in e for e in errors), (
            f"应检出锚主题 canonical 缺席行入口, got: {errors}"
        )
        assert any("第 1 行" in e and "docs/flet/README.md" in e and "不属于该行锚点主题" in e for e in errors), (
            f"应检出行入口夹带非本行主题正本, got: {errors}"
        )

    def test_detects_merged_topic_removed_from_anchor(self, tmp_path, monkeypatch):
        """合并行锚点成员在 yml 被删除（合并行承载主题数丢）→ 报锚引用未登记."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            "## 1.8 任务类型 → 必读文件\n"
            "| 任务类型 | 必读入口 |\n"
            "| --- | --- |\n"
            "| 视图 | [docs/flet/README.md](./docs/flet/README.md) <!-- route: a,b --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        # yml 只剩 a，b 被删除
        yml.write_text(
            yaml.safe_dump({"topics": [{"id": "a", "title": "A", "canonical": "docs/flet/README.md"}]}),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any("'b'" in e and "未在 canonical-topics.yml 中登记" in e for e in errors), (
            f"应检出锚点引用已删除主题, got: {errors}"
        )

    def test_detects_merged_topic_removed_from_yml(self, tmp_path, monkeypatch):
        """yml 主题被删后宪法锚点仍引用（或 yml 新增主题未锚定）→ 报反向漂移."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            "## 1.8 任务类型 → 必读文件\n"
            "| 任务类型 | 必读入口 |\n"
            "| --- | --- |\n"
            "| 视图 | [docs/flet/README.md](./docs/flet/README.md) <!-- route: a --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        # yml 有 a、b 两个主题共享 flet/README，宪法行只锚 a（b 的锚成员被删）
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {"id": "a", "title": "A", "canonical": "docs/flet/README.md"},
                        {"id": "b", "title": "B", "canonical": "docs/flet/README.md"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any("'b'" in e and "未锚定到 CLAUDE.md" in e for e in errors), (
            f"应检出 yml 主题未被任何行锚定, got: {errors}"
        )

    def test_detects_unregistered_shared_canonical(self, tmp_path, monkeypatch):
        """单主题行只锚定部分共享主题（其余 yml 主题悬空）→ 报反向漂移."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            "## 1.8 任务类型 → 必读文件\n"
            "| 任务类型 | 必读入口 |\n"
            "| --- | --- |\n"
            "| 策略 | [docs/patterns/strategy.md](./docs/patterns/strategy.md) <!-- route: p1 --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {"id": "p1", "title": "P1", "canonical": "docs/patterns/strategy.md"},
                        {"id": "p2", "title": "P2", "canonical": "docs/patterns/strategy.md"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any("'p2'" in e and "未锚定到 CLAUDE.md" in e for e in errors), f"应检出共享主题悬空, got: {errors}"

    def test_detects_merged_canonical_missing_in_claude(self, tmp_path, monkeypatch):
        """共享 canonical 的主题未锚定到宪法 §1.8 → 报反向漂移."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            "## 1.8 任务类型 → 必读文件\n"
            "| 任务类型 | 必读入口 |\n"
            "| --- | --- |\n"
            "| A | [docs/patterns/a.md](./docs/patterns/a.md) <!-- route: a --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {"id": "a", "title": "A", "canonical": "docs/patterns/a.md"},
                        {"id": "x", "title": "X", "canonical": "docs/patterns/merged.md"},
                        {"id": "y", "title": "Y", "canonical": "docs/patterns/merged.md"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any("docs/patterns/merged.md" in e and "未锚定到 CLAUDE.md" in e for e in errors), (
            f"应检出合并 canonical 主题缺于宪法, got: {errors}"
        )

    def test_detects_missing_route_anchor(self, tmp_path, monkeypatch):
        """F03 fail-closed：数据行缺 <!-- route: ... --> 锚 → 报错（防新增行绕过身份绑定）."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            "## 1.8 任务类型 → 必读文件\n"
            "| 任务类型 | 必读入口 |\n"
            "| --- | --- |\n"
            "| X | [foo](./docs/patterns/foo.md) |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump({"topics": [{"id": "foo", "title": "Foo", "canonical": "docs/patterns/foo.md"}]}),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any("缺少行尾 <!-- route: ... --> 锚点" in e for e in errors), f"应检出缺锚数据行, got: {errors}"

    def test_detects_entry_path_hijack(self, tmp_path, monkeypatch):
        """行内夹带其他主题的正本（同表内另一行的 canonical）→ 报错."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        header = "## 1.8 任务类型 → 必读文件\n| 任务类型 | 必读入口 |\n| --- | --- |\n"
        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            header + "| 策略 | [s](./docs/patterns/strategy-template.md) [d](./docs/patterns/dao-pattern.md)"
            " <!-- route: strategy --> |\n" + "| DAO | [d](./docs/patterns/dao-pattern.md) <!-- route: dao --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {"id": "strategy", "title": "S", "canonical": "docs/patterns/strategy-template.md"},
                        {"id": "dao", "title": "D", "canonical": "docs/patterns/dao-pattern.md"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any(
            "第 1 行" in e and "docs/patterns/dao-pattern.md" in e and "不属于该行锚点主题" in e for e in errors
        ), f"应检出第 1 行夹带 dao 正本, got: {errors}"

    def test_detects_duplicate_anchor_binding(self, tmp_path, monkeypatch):
        """同一 topic id 锚定多行 → 报错."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        header = "## 1.8 任务类型 → 必读文件\n| 任务类型 | 必读入口 |\n| --- | --- |\n"
        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            header
            + "| A | [a](./docs/patterns/a.md) <!-- route: t1 --> |\n"
            + "| B | [a](./docs/patterns/a.md) <!-- route: t1 --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump({"topics": [{"id": "t1", "title": "T1", "canonical": "docs/patterns/a.md"}]}),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any("'t1'" in e and "同时锚定" in e for e in errors), f"应检出重复锚定, got: {errors}"

    def test_double_anchor_ids_are_merged(self, tmp_path, monkeypatch):
        """一行挂两个锚注释时应合并全部 id（防第二个锚被静默丢弃）→ 正例通过."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            "## 1.8 任务类型 → 必读文件\n"
            "| 任务类型 | 必读入口 |\n"
            "| --- | --- |\n"
            "| A | [a](./docs/patterns/a.md) <!-- route: t1 --> <!-- route: t2 --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {"id": "t1", "title": "T1", "canonical": "docs/patterns/a.md"},
                        {"id": "t2", "title": "T2", "canonical": "docs/patterns/a.md"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert errors == [], f"双锚合并后应无错误（t2 不得被静默丢弃）, got: {errors}"

    def test_missing_id_field_does_not_crash(self, tmp_path, monkeypatch):
        """topic 缺 id 字段不应 KeyError 崩溃，而应优雅报缺字段（回归 guard）."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            "## 1.8 任务类型 → 必读文件\n"
            "| 任务类型 | 必读入口 |\n"
            "| --- | --- |\n"
            "| A | [docs/patterns/a.md](./docs/patterns/a.md) <!-- route: a --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump({"topics": [{"title": "A", "canonical": "docs/patterns/a.md"}]}),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert any("缺字段" in e and "id" in e for e in errors), f"应优雅报缺 id 字段, got: {errors}"

    def test_meta_fallback_exempt_from_reverse_canonical_mapping(self, tmp_path, monkeypatch):
        """决策树元条目（fallback 兜底行）不作任务路由，canonical 不必在 §1.8 决策树出现（DOC-04 方向 2 豁免）."""
        import yaml

        from check_docs_consistency import check_decision_tree_mapping

        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            "## 1.8 任务类型 → 必读文件\n"
            "| 任务类型 | 必读入口 |\n"
            "| --- | --- |\n"
            "| A | [docs/patterns/a.md](./docs/patterns/a.md) <!-- route: a --> |\n",
            encoding="utf-8",
        )
        yml = tmp_path / "canonical-topics.yml"
        # fallback 元条目 canonical 指向 CLAUDE.md（红线/架构边界），该 canonical 不参与任务路由
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {"id": "a", "title": "A", "canonical": "docs/patterns/a.md"},
                        {"id": "fallback", "title": "未列出任务类型", "canonical": "CLAUDE.md"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency._DECISION_TREE_META_IDS", frozenset({"fallback"}))
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_decision_tree_mapping()
        assert errors == [], f"fallback 元条目不应触发反向映射误报, got: {errors}"


class TestCanonicalRouting:
    """canonical 入口承担条件路由责任（DOC-05）：声明 workflow 的入口必须含指向 workflow 的链接."""

    def test_routing_pass_on_current_repo(self):
        """真实 canonical-topics.yml 中声明 workflow 的主题均应路由到 workflow（无错误）."""
        from check_docs_consistency import check_canonical_routing

        assert check_canonical_routing() == []

    def test_detects_missing_workflow_link(self, tmp_path, monkeypatch):
        """canonical 文档未含指向 workflow 的链接 → 报错."""
        import yaml

        from check_docs_consistency import check_canonical_routing

        # canonical 指向仓库真实文件（CONTRIBUTING.md），workflow 用制造的文件名确保缺失
        yml = tmp_path / "canonical-topics.yml"
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {
                            "id": "dao",
                            "title": "DAO",
                            "canonical": "CONTRIBUTING.md",
                            "workflow": "docs/fabricated-routing-guide.md",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_canonical_routing()
        assert any("未路由到" in e and "fabricated-routing-guide.md" in e for e in errors), (
            f"应检出 canonical 未路由到 workflow, got: {errors}"
        )

    def test_detects_text_mention_without_markdown_link(self, tmp_path, monkeypatch):
        """canonical 仅纯文本提及 workflow 文件名（非 markdown 链接）→ 报错."""
        import yaml

        from check_docs_consistency import check_canonical_routing

        # 构造 tmp 目录树：canonical 与 workflow 文档均在 tmp 下
        root = tmp_path
        (root / "docs" / "patterns").mkdir(parents=True)
        (root / "docs" / "guides").mkdir(parents=True)

        # workflow 目标文档存在
        workflow_path = root / "docs" / "guides" / "how-to.md"
        workflow_path.write_text("# 工作流文档\n", encoding="utf-8")

        # canonical 文档仅纯文本提及 how-to.md（无 markdown 链接）
        canonical_path = root / "docs" / "patterns" / "dao-pattern.md"
        canonical_path.write_text("## DAO 模式\n\n操作步骤见 how-to.md 第 1 节\n", encoding="utf-8")

        # mock canonical-topics.yml，声明 dao → workflow: how-to.md
        yml = root / "docs" / "governance" / "canonical-topics.yml"
        yml.parent.mkdir(parents=True)
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {
                            "id": "dao",
                            "title": "DAO",
                            "canonical": "docs/patterns/dao-pattern.md",
                            "workflow": "docs/guides/how-to.md",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.setattr("check_docs_consistency.ROOT", root)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_canonical_routing()
        assert any("未路由到" in e and "how-to.md" in e for e in errors), f"应检出纯文本提及未路由, got: {errors}"


class TestCanonicalCompletionCriteria:
    """canonical 入口必须含「完成判定」标题（F-03）：否则 AI 交付「做没做完」只能自行推断."""

    def test_completion_pass_on_current_repo(self):
        """真实 canonical-topics.yml 的每个非元 canonical 均含「完成判定」标题（无错误）."""
        from check_docs_consistency import check_canonical_completion_criteria

        assert check_canonical_completion_criteria() == []

    def test_detects_missing_completion_criteria(self, tmp_path, monkeypatch):
        """canonical 文档缺「完成判定」标题 → 报错."""
        import yaml

        from check_docs_consistency import check_canonical_completion_criteria

        root = tmp_path
        doc = root / "docs" / "patterns" / "mvvm.md"
        doc.parent.mkdir(parents=True)
        doc.write_text("## MVVM 表现层\n\n正文内容，缺完成判定\n", encoding="utf-8")
        yml = root / "docs" / "governance" / "canonical-topics.yml"
        yml.parent.mkdir(parents=True)
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {
                            "id": "viewmodel",
                            "title": "新增/修改 ViewModel",
                            "canonical": "docs/patterns/mvvm.md",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.ROOT", root)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_canonical_completion_criteria()
        assert any("缺「完成判定」" in e and "mvvm.md" in e for e in errors), (
            f"应检出 canonical 缺完成判定, got: {errors}"
        )

    def test_meta_fallback_exempted(self, tmp_path, monkeypatch):
        """fallback 元条目（指向 CLAUDE.md）不强制「完成判定」."""
        import yaml

        from check_docs_consistency import check_canonical_completion_criteria

        root = tmp_path
        claude = root / "CLAUDE.md"
        claude.write_text("# CLAUDE\n\n宪法正文，无完成判定\n", encoding="utf-8")
        yml = root / "docs" / "governance" / "canonical-topics.yml"
        yml.parent.mkdir(parents=True)
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {
                            "id": "fallback",
                            "title": "未列出的任务类型",
                            "canonical": "CLAUDE.md",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.ROOT", root)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_canonical_completion_criteria()
        assert errors == [], f"fallback 元条目应豁免完成判定, got: {errors}"

    def test_passes_when_heading_present(self, tmp_path, monkeypatch):
        """canonical 文档含「完成判定」标题 → 不报错（共享 canonical 一次校验通过）."""
        import yaml

        from check_docs_consistency import check_canonical_completion_criteria

        root = tmp_path
        doc = root / "docs" / "patterns" / "dao-pattern.md"
        doc.parent.mkdir(parents=True)
        doc.write_text("## 完成判定\n\n- 可打勾判据\n- 最小验证命令：对应最小验证子集\n", encoding="utf-8")
        yml = root / "docs" / "governance" / "canonical-topics.yml"
        yml.parent.mkdir(parents=True)
        # 两个主题共享同一 canonical，应只校验一次（避免对共享入口重复强制）
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {"id": "dao", "title": "DAO", "canonical": "docs/patterns/dao-pattern.md"},
                        {"id": "dao2", "title": "DAO2", "canonical": "docs/patterns/dao-pattern.md"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.ROOT", root)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_canonical_completion_criteria()
        assert errors == [], f"含完成判定标题不应报错, got: {errors}"

    def test_detects_heading_without_criteria(self, tmp_path, monkeypatch):
        """canonical 有「完成判定」标题但缺判据/最小验证命令 → 报错."""
        import yaml

        from check_docs_consistency import check_canonical_completion_criteria

        root = tmp_path
        doc = root / "docs" / "patterns" / "mvvm.md"
        doc.parent.mkdir(parents=True)
        doc.write_text("## 完成判定\n\n（空正文，未写判据与最小验证命令）\n", encoding="utf-8")
        yml = root / "docs" / "governance" / "canonical-topics.yml"
        yml.parent.mkdir(parents=True)
        yml.write_text(
            yaml.safe_dump(
                {
                    "topics": [
                        {
                            "id": "viewmodel",
                            "title": "新增/修改 ViewModel",
                            "canonical": "docs/patterns/mvvm.md",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.ROOT", root)
        monkeypatch.setattr("check_docs_consistency.CANONICAL_TOPICS_YAML_PATH", yml)

        errors = check_canonical_completion_criteria()
        assert any("可打勾判据" in e or "最小验证命令" in e for e in errors), f"应检出空完成判定正文, got: {errors}"


class TestDocsIndexCompleteness:
    """文档索引全覆盖（DOC-07 / DOC-11）：docs/**/*.md 均被 CONTRIBUTING 或 docs/README 引用."""

    def test_index_pass_on_current_repo(self):
        """真实 docs/ 目录应全被两级索引覆盖（无错误）."""
        from check_docs_consistency import check_docs_index_completeness

        assert check_docs_index_completeness() == []

    def test_detects_uncovered_file(self, tmp_path, monkeypatch):
        """docs/ 下存在未被任何索引源引用的 .md → 报错."""
        from check_docs_consistency import check_docs_index_completeness

        docs_dir = tmp_path / "docs"
        docs_dir.mkdir(parents=True)
        (docs_dir / "README.md").write_text("# Index\n", encoding="utf-8")
        (docs_dir / "a.md").write_text("# A\n", encoding="utf-8")
        (docs_dir / "b.md").write_text("# B\n", encoding="utf-8")
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("# Contrib\n[a](./docs/a.md)\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.DOCS_README_PATH", docs_dir / "README.md")
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_docs_index_completeness()
        assert any("b.md" in e and "未被 CONTRIBUTING.md" in e for e in errors), f"应检出未覆盖 b.md, got: {errors}"

    def test_detects_uncovered_yml_file(self, tmp_path, monkeypatch):
        """docs/ 下未覆盖的 .yml 治理文件同样应被索引门禁检出（DS-10 范围扩展）."""
        from check_docs_consistency import check_docs_index_completeness

        docs_dir = tmp_path / "docs"
        gov = docs_dir / "governance"
        gov.mkdir(parents=True)
        (docs_dir / "README.md").write_text("# Index\n", encoding="utf-8")
        (gov / "orphan.yml").write_text("rules: []\n", encoding="utf-8")
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("# Contrib\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.DOCS_README_PATH", docs_dir / "README.md")
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        errors = check_docs_index_completeness()
        assert any("orphan.yml" in e and "未被 CONTRIBUTING.md" in e for e in errors), (
            f"应检出未覆盖 orphan.yml, got: {errors}"
        )

    def test_directory_link_covers_subfiles(self, tmp_path, monkeypatch):
        """目录级引用应覆盖其下全部文件（含子目录）."""
        from check_docs_consistency import check_docs_index_completeness

        docs_dir = tmp_path / "docs"
        sub = docs_dir / "sub"
        sub.mkdir(parents=True)
        (docs_dir / "README.md").write_text("# Index\n[sub](./sub/)\n", encoding="utf-8")
        (sub / "x.md").write_text("# X\n", encoding="utf-8")
        (sub / "nested").mkdir()
        (sub / "nested" / "y.md").write_text("# Y\n", encoding="utf-8")
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("# Contrib\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.DOCS_README_PATH", docs_dir / "README.md")
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)

        assert check_docs_index_completeness() == [], "目录级引用应覆盖其下全部文件"

    def test_local_artifact_dirs_exempt_from_index_scan(self, tmp_path, monkeypatch):
        """本地产物/归档目录内的 .md 不参与索引覆盖校验（DOC-11 产物豁免，修复误报）.

        Path.rglob 不识别 .gitignore，此前会把未跟踪本地产物纳入「索引全覆盖」扫描并误报
        「未进索引」。本测试断言产物目录（如 docs/audit/）内未引用文档不再报错。
        """
        from check_docs_consistency import check_docs_index_completeness

        docs_dir = tmp_path / "docs"
        artifact = docs_dir / "audit"
        artifact.mkdir(parents=True)
        (docs_dir / "README.md").write_text("# Index\n", encoding="utf-8")
        # 产物目录内文档未被任何索引源引用
        (artifact / "remote-unwanted-content-audit.md").write_text("# Audit\n", encoding="utf-8")
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("# Contrib\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.DOCS_README_PATH", docs_dir / "README.md")
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)
        monkeypatch.setattr(
            "check_docs_consistency._LOCAL_ARTIFACT_DIRS",
            (artifact,),
        )

        assert check_docs_index_completeness() == [], "本地产物目录内文档应豁免索引覆盖校验"

    def test_artifact_dirs_constants_split(self):
        """GDR-07: _GITIGNORED_ARTIFACT_DIRS 仅含真实 gitignored 目录，_EX_REF_EXCLUDED_DIRS 额外含 evals."""
        from check_docs_consistency import (
            ROOT,
            _EX_REF_EXCLUDED_DIRS,
            _GITIGNORED_ARTIFACT_DIRS,
            _LOCAL_ARTIFACT_DIRS,
        )

        assert ROOT / "docs" / "reviews" / "evals" not in _GITIGNORED_ARTIFACT_DIRS
        assert ROOT / "docs" / "reviews" / "evals" in _EX_REF_EXCLUDED_DIRS
        assert _LOCAL_ARTIFACT_DIRS == _GITIGNORED_ARTIFACT_DIRS


class TestRulesetChangelogVersion:
    """ruleset-changelog 顶行为 ruleset_version 唯一作者，入口文档派生（DS-10）."""

    def _write_changelog(self, tmp_path, version="1.6.0", date_str="2026-09-14", affected="—"):
        changelog = tmp_path / "ruleset-changelog.md"
        changelog.write_text(
            "## 变更记录\n\n"
            "| ruleset_version | 变更日期 | 变更摘要 | 受影响对象 |\n"
            "|-----------------|----------|---------|-----------|\n"
            f"| {version} | {date_str} | x | {affected} |\n",
            encoding="utf-8",
        )
        return changelog

    def _write_three(self, tmp_path, version="1.6.0"):
        claude = tmp_path / "CLAUDE.md"
        contributing = tmp_path / "CONTRIBUTING.md"
        agents = tmp_path / "AGENTS.md"
        for path in (claude, contributing, agents):
            path.write_text(f"> - ruleset_version: {version}\n> - last_reviewed: 2026-09-14\n", encoding="utf-8")
        return claude, contributing, agents

    def _patch_all(self, monkeypatch, changelog, docs):
        claude, contributing, agents = docs
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.RULESET_CHANGELOG_PATH", changelog)

    def test_changelog_pass_on_current_repo(self):
        """真实 ruleset-changelog.md 顶行应等于三份入口文档 ruleset_version（无错误）."""
        from check_docs_consistency import check_ruleset_changelog_version

        assert check_ruleset_changelog_version() == []

    def test_detects_version_drift(self, tmp_path, monkeypatch):
        """入口文档 ruleset_version 落后于日志顶行 → 逐份报错（入口派生自顶行）."""
        from check_docs_consistency import check_ruleset_changelog_version

        changelog = self._write_changelog(tmp_path, version="1.2.0")
        docs = self._write_three(tmp_path, version="1.3.0")
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_changelog_version()
        assert len([e for e in errors if "须派生自顶行记录" in e]) == 3, f"应逐份报出入口漂移, got: {errors}"

    def test_missing_changelog(self, tmp_path, monkeypatch):
        """变更日志文件不存在 → 报错."""
        from check_docs_consistency import check_ruleset_changelog_version

        missing = tmp_path / "ruleset-changelog.md"
        monkeypatch.setattr("check_docs_consistency.RULESET_CHANGELOG_PATH", missing)
        assert any("规则集变更日志不存在" in e for e in check_ruleset_changelog_version())

    def test_no_valid_version_row(self, tmp_path, monkeypatch):
        """变更记录表首行无合法 x.y.z 版本号 → 报错."""
        from check_docs_consistency import check_ruleset_changelog_version

        changelog = tmp_path / "ruleset-changelog.md"
        changelog.write_text(
            "## 变更记录\n\n| ruleset_version | 变更日期 | 变更摘要 | 受影响对象 |\n|---|---|---|---|\n",
            encoding="utf-8",
        )
        docs = self._write_three(tmp_path)
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_changelog_version()
        assert any("未找到首行合法" in e for e in errors), f"应检出缺版本号, got: {errors}"

    def test_claude_missing_ruleset_version(self, tmp_path, monkeypatch):
        """CLAUDE.md 缺 ruleset_version → 报错."""
        from check_docs_consistency import check_ruleset_changelog_version

        changelog = self._write_changelog(tmp_path, version="1.3.0")
        docs = self._write_three(tmp_path, version="1.3.0")
        docs[0].write_text("# no metadata\n", encoding="utf-8")
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_changelog_version()
        assert any("CLAUDE.md 缺少 ruleset_version" in e for e in errors), f"应检出缺元数据, got: {errors}"

    def test_author_change_requires_entry_sync(self, tmp_path, monkeypatch):
        """只改作者（日志顶行）→ 三份入口全部报错；同步入口后一次通过（改作者一次即可再生版本）."""
        from check_docs_consistency import check_ruleset_changelog_version

        changelog = self._write_changelog(tmp_path, version="1.7.0")
        docs = self._write_three(tmp_path, version="1.6.0")
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_changelog_version()
        assert len([e for e in errors if "1.7.0" in e]) == 3, f"作者变更后三入口均应报错, got: {errors}"

        for path in docs:
            path.write_text("> - ruleset_version: 1.7.0\n> - last_reviewed: 2026-09-14\n", encoding="utf-8")
        assert check_ruleset_changelog_version() == [], "入口同步后应一次通过"

    def test_entry_cannot_certify_log_in_reverse(self, tmp_path, monkeypatch):
        """仅抬高 CLAUDE 版本不能反向认证日志：日志顶行仍为作者，报 CLAUDE 漂移."""
        from check_docs_consistency import check_ruleset_changelog_version

        changelog = self._write_changelog(tmp_path, version="1.6.0")
        docs = self._write_three(tmp_path, version="1.6.0")
        docs[0].write_text("> - ruleset_version: 1.7.0\n> - last_reviewed: 2026-09-14\n", encoding="utf-8")
        self._patch_all(monkeypatch, changelog, docs)

        errors = check_ruleset_changelog_version()
        assert any("CLAUDE.md ruleset_version(1.7.0)" in e and "1.6.0" in e for e in errors), (
            f"应检出以宪法版本反向认证日志, got: {errors}"
        )
        assert not any("CONTRIBUTING.md ruleset_version" in e for e in errors), f"其余入口不应误报, got: {errors}"


class TestRulesetChangelogRowColumns:
    """P2-3：变更记录数据行须恰为 4 列，两行粘连等多列形态必须 fail-closed.

    列数不匹配时整条记录不予产出（不按位置猜列），否则错行会以合法外观冒充
    ruleset_version 的顶行版本作者（DS-10）。
    """

    def _write_changelog(self, tmp_path: Path, body: str) -> Path:
        changelog = tmp_path / "ruleset-changelog.md"
        changelog.write_text(
            "## 变更记录\n\n"
            "| ruleset_version | 变更日期 | 变更摘要 | 受影响对象 |\n"
            "|-----------------|----------|---------|-----------|\n" + body,
            encoding="utf-8",
        )
        return changelog

    def _write_three(self, tmp_path: Path, version: str = "1.12.0") -> tuple[Path, Path, Path]:
        claude = tmp_path / "CLAUDE.md"
        contributing = tmp_path / "CONTRIBUTING.md"
        agents = tmp_path / "AGENTS.md"
        for path in (claude, contributing, agents):
            path.write_text(f"> - ruleset_version: {version}\n> - last_reviewed: 2026-12-15\n", encoding="utf-8")
        return claude, contributing, agents

    def _patch_all(self, monkeypatch: pytest.MonkeyPatch, changelog: Path, docs: tuple[Path, Path, Path]) -> None:
        claude, contributing, agents = docs
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.RULESET_CHANGELOG_PATH", changelog)

    @pytest.mark.parametrize(
        "body",
        [
            # 两行（各 4 列）粘连为一行：末列与下一行首列之间缺换行
            "| 1.12.0 | 2026-12-15 | x | CLAUDE.md || 1.11.0 | 2026-12-14 | y | CLAUDE.md |\n",
            # 5 列形态：多出的列说明行已被拼接
            "| 1.12.0 | 2026-12-15 | x | CLAUDE.md | 1.11.0 |\n",
        ],
        ids=["glued-two-rows", "five-columns"],
    )
    def test_malformed_row_count_fails_closed(self, tmp_path, monkeypatch, body):
        """列数不为 4 的数据行 → 顶行记录不产出，版本门禁 fail-closed."""
        from check_docs_consistency import _extract_changelog_top_entry, check_ruleset_changelog_version

        changelog = self._write_changelog(tmp_path, body)
        self._patch_all(monkeypatch, changelog, self._write_three(tmp_path))

        assert _extract_changelog_top_entry() is None, "列数异常的行不得产出顶行记录"
        errors = check_ruleset_changelog_version()
        assert any("4 列" in e for e in errors), f"应 fail-closed 并指明 4 列契约, got: {errors}"

    def test_malformed_second_row_does_not_shadow_top(self, tmp_path, monkeypatch):
        """顶行合法但后续行粘连 → 整表按结构损坏处理，不因顶行可解析而静默放行."""
        from check_docs_consistency import check_ruleset_changelog_version

        body = (
            "| 1.12.0 | 2026-12-15 | x | CLAUDE.md |\n| 1.10.0 | 2026-11-13 | y | — || 1.9.0 | 2026-09-24 | z | — |\n"
        )
        changelog = self._write_changelog(tmp_path, body)
        self._patch_all(monkeypatch, changelog, self._write_three(tmp_path))

        assert any("4 列" in e for e in check_ruleset_changelog_version())

    def test_four_column_rows_pass(self, tmp_path, monkeypatch):
        """4 列合法数据行（含 `—` 空受影响对象）→ 记录正常产出且门禁通过."""
        from check_docs_consistency import _extract_changelog_top_entry, check_ruleset_changelog_version

        body = "| 1.12.0 | 2026-12-15 | x | CLAUDE.md |\n| 1.11.0 | 2026-12-14 | y | — |\n"
        changelog = self._write_changelog(tmp_path, body)
        self._patch_all(monkeypatch, changelog, self._write_three(tmp_path))

        entry = _extract_changelog_top_entry()
        assert entry is not None
        assert (entry.version, entry.date_text, entry.affected_text) == ("1.12.0", "2026-12-15", "CLAUDE.md")
        assert check_ruleset_changelog_version() == []


class TestReviewsIndexCompleteness:
    """检视方法论文档登记（DOC-07）：docs/reviews/README.md 以文件级链接登记顶层方法论."""

    def test_reviews_index_pass_on_current_repo(self):
        """真实 docs/reviews/README.md 应登记全部顶层方法论文档（无错误）."""
        from check_docs_consistency import check_reviews_index_completeness

        assert check_reviews_index_completeness() == []

    def test_detects_unregistered_top_level_doc(self, tmp_path, monkeypatch):
        """新增顶层方法论文档未在 README 登记 → 报错."""
        from check_docs_consistency import check_reviews_index_completeness

        reviews_dir = tmp_path / "reviews"
        reviews_dir.mkdir(parents=True)
        (reviews_dir / "README.md").write_text("# Index\n[ai-review.md](./ai-review.md)\n", encoding="utf-8")
        (reviews_dir / "ai-review.md").write_text("# A\n", encoding="utf-8")
        (reviews_dir / "new-methodology.md").write_text("# N\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.REVIEWS_README_PATH", reviews_dir / "README.md")
        monkeypatch.setattr("check_docs_consistency.REVIEWS_DOCS_DIR", reviews_dir)

        errors = check_reviews_index_completeness()
        assert any("new-methodology.md" in e and "未登记顶层方法论文档" in e for e in errors), (
            f"应检出未登记, got: {errors}"
        )

    def test_detects_unregistered_review_report_doc_distinguished_message(self, tmp_path, monkeypatch):
        """GDR-03: 日期前缀检视报告文件未登记时，应提示检视报告不得入库并指引落根目录."""
        from check_docs_consistency import check_reviews_index_completeness

        reviews_dir = tmp_path / "reviews"
        reviews_dir.mkdir(parents=True)
        (reviews_dir / "README.md").write_text("# Index\n[ai-review.md](./ai-review.md)\n", encoding="utf-8")
        (reviews_dir / "ai-review.md").write_text("# A\n", encoding="utf-8")
        (reviews_dir / "2026-09-08-scope.md").write_text("# Report\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.REVIEWS_README_PATH", reviews_dir / "README.md")
        monkeypatch.setattr("check_docs_consistency.REVIEWS_DOCS_DIR", reviews_dir)

        errors = check_reviews_index_completeness()
        assert any(
            "2026-09-08-scope.md" in e and "未登记顶层检视文件" in e and "检视报告不得入库" in e for e in errors
        ), f"应区分检视文件错误提示, got: {errors}"

    def test_detects_tracked_findings_file(self, tmp_path, monkeypatch):
        """findings/ 内文件被 git 跟踪 → 报错（废弃结论登记机制守卫）."""
        from check_docs_consistency import check_reviews_index_completeness

        reviews_dir = tmp_path / "reviews"
        findings_dir = reviews_dir / "findings"
        findings_dir.mkdir(parents=True)
        (reviews_dir / "README.md").write_text("# Index\n", encoding="utf-8")
        (findings_dir / "review09.md").write_text("# 本地结论\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.REVIEWS_README_PATH", reviews_dir / "README.md")
        monkeypatch.setattr("check_docs_consistency.REVIEWS_DOCS_DIR", reviews_dir)
        monkeypatch.setattr(
            "check_docs_consistency._git_tracked_files_under",
            lambda _dir: ["docs/reviews/findings/review09.md"],
        )

        errors = check_reviews_index_completeness()
        assert any("review09.md" in e and "不得入库" in e for e in errors), f"应检出误入库的结论文件, got: {errors}"

    def test_detects_phantom_link(self, tmp_path, monkeypatch):
        """README 引用不存在的 docs/reviews/ 内文档 → 报错（幽灵链接）."""
        from check_docs_consistency import check_reviews_index_completeness

        reviews_dir = tmp_path / "reviews"
        reviews_dir.mkdir(parents=True)
        (reviews_dir / "README.md").write_text("# Index\n[ghost.md](./ghost.md)\n", encoding="utf-8")
        # 无 ghost.md 实体文件

        monkeypatch.setattr("check_docs_consistency.REVIEWS_README_PATH", reviews_dir / "README.md")
        monkeypatch.setattr("check_docs_consistency.REVIEWS_DOCS_DIR", reviews_dir)

        errors = check_reviews_index_completeness()
        assert any("ghost.md" in e and "引用了不存在的文档" in e for e in errors), f"应检出幽灵链接, got: {errors}"


class TestGovernanceIdReferences:
    """治理 id 引用一致性（DOC-09）：EX-\\d{4} 双向——引用须已登记，登记须被消费."""

    def test_id_refs_pass_on_current_repo(self):
        """真实 exceptions.yml（15 条 R1 例外）与消费文档（含 pyproject.toml "R1: utils must not import business layers" 契约回指）间应无悬空/孤儿引用（无错误）."""
        from check_docs_consistency import check_governance_id_references

        assert check_governance_id_references() == []

    def test_detects_dangling_reference(self, tmp_path, monkeypatch):
        """消费文档引用未登记的 EX-\\d{4} → 报错."""
        from check_docs_consistency import check_governance_id_references

        docs_dir = tmp_path / "docs" / "governance"
        docs_dir.mkdir(parents=True)
        (docs_dir / "exceptions.yml").write_text("exceptions: []\n", encoding="utf-8")
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("引用已删除的例外 EX-0001\n", encoding="utf-8")
        claude = tmp_path / "CLAUDE.md"
        claude.write_text("# no EX reference\n", encoding="utf-8")
        tmp_proj = tmp_path / "pyproject.toml"
        tmp_proj.write_text("[project]\nname = 'x'\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", docs_dir / "exceptions.yml")
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)
        monkeypatch.setattr("check_docs_consistency.PYPROJECT_PATH", tmp_proj)
        monkeypatch.setattr("check_docs_consistency.DOCS_README_PATH", tmp_path / "docs" / "README.md")

        errors = check_governance_id_references()
        assert any("EX-0001" in e and "未在 exceptions.yml" in e for e in errors), f"应检出悬空引用, got: {errors}"

    def test_detects_orphan_registration(self, tmp_path, monkeypatch):
        """exceptions.yml 登记但从未被消费文档引用 → 报错."""
        from check_docs_consistency import check_governance_id_references

        docs_dir = tmp_path / "docs" / "governance"
        docs_dir.mkdir(parents=True)
        (docs_dir / "exceptions.yml").write_text(
            "exceptions:\n  - id: EX-0001\n    rule_id: R1\n    reason: x\n"
            "    owner: n\n    approved_by: n\n    removal_trigger: x\n    verification: x\n"
            "    paths:\n      - CONTRIBUTING.md\n",
            encoding="utf-8",
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("# no EX reference\n", encoding="utf-8")
        claude = tmp_path / "CLAUDE.md"
        claude.write_text("# no EX reference\n", encoding="utf-8")
        # utils 契约 mock 1 条 ignore，与 1 条 R1 登记数量一致，保证本用例只测孤儿方向
        tmp_proj = tmp_path / "pyproject.toml"
        tmp_proj.write_text(
            "[[tool.importlinter.contracts]]\n"
            "name = 'R1: utils must not import business layers'\n"
            "type = 'forbidden'\n"
            "source_modules = ['utils']\n"
            "forbidden_modules = ['data']\n"
            "ignore_imports = ['utils.x -> data.y']\n",
            encoding="utf-8",
        )

        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", docs_dir / "exceptions.yml")
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)
        monkeypatch.setattr("check_docs_consistency.PYPROJECT_PATH", tmp_proj)
        monkeypatch.setattr("check_docs_consistency.DOCS_README_PATH", tmp_path / "docs" / "README.md")

        errors = check_governance_id_references()
        assert any("EX-0001" in e and "从未被任何消费文档引用" in e for e in errors), f"应检出孤儿登记, got: {errors}"

    def test_detects_utils_contract_ignore_count_mismatch(self, tmp_path, monkeypatch):
        """utils 契约 ignore_imports 条目数 ≠ exceptions.yml 中 rule_id=R1 登记数 → 报错（GDR-01 数量闭环）."""
        from check_docs_consistency import check_governance_id_references

        docs_dir = tmp_path / "docs" / "governance"
        docs_dir.mkdir(parents=True)
        (docs_dir / "exceptions.yml").write_text(
            "exceptions:\n"
            "  - id: EX-0001\n    rule_id: R1\n    reason: x\n    owner: n\n    approved_by: n\n"
            "    removal_trigger: x\n    verification: x\n    paths:\n      - CONTRIBUTING.md\n"
            "  - id: EX-0002\n    rule_id: R1\n    reason: x\n    owner: n\n    approved_by: n\n"
            "    removal_trigger: x\n    verification: x\n    paths:\n      - CONTRIBUTING.md\n",
            encoding="utf-8",
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("引用 EX-0001 与 EX-0002\n", encoding="utf-8")
        claude = tmp_path / "CLAUDE.md"
        claude.write_text("# no EX reference\n", encoding="utf-8")
        # 1 条 ignore vs 2 条 R1 登记 → 数量不匹配（新增 ignore 忘写 EX 注释的复发场景）
        tmp_proj = tmp_path / "pyproject.toml"
        tmp_proj.write_text(
            "[[tool.importlinter.contracts]]\n"
            "name = 'R1: utils must not import business layers'\n"
            "type = 'forbidden'\n"
            "source_modules = ['utils']\n"
            "forbidden_modules = ['data']\n"
            "ignore_imports = ['utils.x -> data.y']\n",
            encoding="utf-8",
        )

        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", docs_dir / "exceptions.yml")
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)
        monkeypatch.setattr("check_docs_consistency.PYPROJECT_PATH", tmp_proj)
        monkeypatch.setattr("check_docs_consistency.DOCS_README_PATH", tmp_path / "docs" / "README.md")

        errors = check_governance_id_references()
        assert any("条目数" in e and "!=" in e for e in errors), f"应检出数量不匹配, got: {errors}"

    def test_detects_pyproject_dangling_reference(self, tmp_path, monkeypatch):
        """pyproject.toml 自身出现未登记的 EX id 引用时，应被检出为悬空引用."""
        from check_docs_consistency import check_governance_id_references

        docs_dir = tmp_path / "docs" / "governance"
        docs_dir.mkdir(parents=True)
        (docs_dir / "exceptions.yml").write_text("exceptions: []\n", encoding="utf-8")
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("# no EX reference\n", encoding="utf-8")
        claude = tmp_path / "CLAUDE.md"
        claude.write_text("# no EX reference\n", encoding="utf-8")
        tmp_proj = tmp_path / "pyproject.toml"
        tmp_proj.write_text(
            "[[tool.importlinter.contracts]]\n"
            "name = 'R1: utils must not import business layers'\n"
            "type = 'forbidden'\n"
            "source_modules = ['utils']\n"
            "forbidden_modules = ['data']\n"
            "# 引用未在 exceptions.yml 登记的 EX-9999\n"
            "ignore_imports = []\n",
            encoding="utf-8",
        )

        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", docs_dir / "exceptions.yml")
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)
        monkeypatch.setattr("check_docs_consistency.PYPROJECT_PATH", tmp_proj)
        monkeypatch.setattr("check_docs_consistency.DOCS_README_PATH", tmp_path / "docs" / "README.md")

        errors = check_governance_id_references()
        assert any("EX-9999" in e and "未在 exceptions.yml 登记" in e for e in errors), (
            f"应检出 pyproject.toml 悬空引用, got: {errors}"
        )

    def test_multi_contract_r1_ignore_count_pass(self, tmp_path, monkeypatch):
        """多个 R1 契约的 ignore_imports 条目数之和 = exceptions.yml 中 rule_id=R1 登记数 → 通过."""
        from check_docs_consistency import check_governance_id_references

        docs_dir = tmp_path / "docs" / "governance"
        docs_dir.mkdir(parents=True)
        (docs_dir / "exceptions.yml").write_text(
            "exceptions:\n"
            "  - id: EX-0001\n    rule_id: R1\n    reason: x\n    owner: n\n    approved_by: n\n"
            "    removal_trigger: x\n    verification: x\n    paths:\n      - CONTRIBUTING.md\n"
            "  - id: EX-0002\n    rule_id: R1\n    reason: x\n    owner: n\n    approved_by: n\n"
            "    removal_trigger: x\n    verification: x\n    paths:\n      - CONTRIBUTING.md\n",
            encoding="utf-8",
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("# no EX\n", encoding="utf-8")
        claude = tmp_path / "CLAUDE.md"
        claude.write_text("# no EX\n", encoding="utf-8")
        # mock 两条 R1 契约各 1 条 ignore（EX-0001 / EX-0002），总计 2 条，匹配 exceptions.yml 中 2 条 R1
        tmp_proj = tmp_path / "pyproject.toml"
        tmp_proj.write_text(
            "[[tool.importlinter.contracts]]\n"
            "name = 'R1: data must not import services/strategies/ui'\n"
            "type = 'forbidden'\n"
            "source_modules = ['data']\n"
            "forbidden_modules = ['services']\n"
            "# EX-0001\n"
            "ignore_imports = ['data.x -> services.y']\n"
            "\n"
            "[[tool.importlinter.contracts]]\n"
            "name = 'R1: utils must not import business layers'\n"
            "type = 'forbidden'\n"
            "source_modules = ['utils']\n"
            "forbidden_modules = ['data']\n"
            "# EX-0002\n"
            "ignore_imports = ['utils.x -> data.y']\n",
            encoding="utf-8",
        )

        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", docs_dir / "exceptions.yml")
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)
        monkeypatch.setattr("check_docs_consistency.PYPROJECT_PATH", tmp_proj)
        monkeypatch.setattr("check_docs_consistency.DOCS_README_PATH", tmp_path / "docs" / "README.md")

        errors = check_governance_id_references()
        assert errors == [], f"多契约 R1 ignore 组合与登记数一致时应通过, got: {errors}"

    def test_detects_duplicate_ignore_imports(self, tmp_path, monkeypatch):
        """R1 契约的 ignore_imports 包含重复条目时 → 报错."""
        from check_docs_consistency import check_governance_id_references

        docs_dir = tmp_path / "docs" / "governance"
        docs_dir.mkdir(parents=True)
        (docs_dir / "exceptions.yml").write_text(
            "exceptions:\n"
            "  - id: EX-0001\n    rule_id: R1\n    reason: x\n    owner: n\n    approved_by: n\n"
            "    removal_trigger: x\n    verification: x\n    paths:\n      - CONTRIBUTING.md\n"
            "  - id: EX-0002\n    rule_id: R1\n    reason: x\n    owner: n\n    approved_by: n\n"
            "    removal_trigger: x\n    verification: x\n    paths:\n      - CONTRIBUTING.md\n",
            encoding="utf-8",
        )
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("# no EX\n", encoding="utf-8")
        claude = tmp_path / "CLAUDE.md"
        claude.write_text("# no EX\n", encoding="utf-8")
        # mock 契约出现重复 ignore_imports 条目
        tmp_proj = tmp_path / "pyproject.toml"
        tmp_proj.write_text(
            "[[tool.importlinter.contracts]]\n"
            "name = 'R1: utils must not import business layers'\n"
            "type = 'forbidden'\n"
            "source_modules = ['utils']\n"
            "forbidden_modules = ['data']\n"
            "# EX-0001\n"
            "# EX-0002\n"
            "ignore_imports = [\n"
            "    'utils.x -> data.y',\n"
            "    'utils.x -> data.y',\n"
            "]\n",
            encoding="utf-8",
        )

        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", docs_dir / "exceptions.yml")
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)
        monkeypatch.setattr("check_docs_consistency.PYPROJECT_PATH", tmp_proj)
        monkeypatch.setattr("check_docs_consistency.DOCS_README_PATH", tmp_path / "docs" / "README.md")

        errors = check_governance_id_references()
        assert any("重复" in e for e in errors), f"应检出重复 ignore 条目, got: {errors}"

    def test_excluded_dir_refs_do_not_trigger_dangling(self, tmp_path, monkeypatch):
        """归档/豁免目录中的 EX 引用不参与悬空校验（不构成治理消费）."""
        from check_docs_consistency import check_governance_id_references

        docs_dir = tmp_path / "docs"
        (docs_dir / "governance").mkdir(parents=True)
        (docs_dir / "governance" / "exceptions.yml").write_text("exceptions: []\n", encoding="utf-8")
        archive_dir = docs_dir / "plans" / "archive"
        archive_dir.mkdir(parents=True)
        (archive_dir / "old-plan.md").write_text("历史计划引用 EX-0001\n", encoding="utf-8")
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("# no EX reference\n", encoding="utf-8")
        claude = tmp_path / "CLAUDE.md"
        claude.write_text("# no EX reference\n", encoding="utf-8")
        tmp_proj = tmp_path / "pyproject.toml"
        tmp_proj.write_text("[project]\nname = 'x'\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", docs_dir / "governance" / "exceptions.yml")
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)
        monkeypatch.setattr("check_docs_consistency.PYPROJECT_PATH", tmp_proj)
        monkeypatch.setattr("check_docs_consistency.DOCS_README_PATH", docs_dir / "README.md")
        # 仅豁免 plans/archive，归档中的 EX 引用不再是治理消费
        monkeypatch.setattr("check_docs_consistency._EX_REF_EXCLUDED_DIRS", (archive_dir,))

        assert check_governance_id_references() == []

    def test_active_dir_refs_still_trigger_dangling(self, tmp_path, monkeypatch):
        """非豁免活文档目录中的 EX 悬空引用仍被检出（豁免不发生扩散）."""
        from check_docs_consistency import check_governance_id_references

        docs_dir = tmp_path / "docs"
        (docs_dir / "governance").mkdir(parents=True)
        (docs_dir / "governance" / "exceptions.yml").write_text("exceptions: []\n", encoding="utf-8")
        (docs_dir / "active.md").write_text("活文档引用 EX-0001\n", encoding="utf-8")
        contributing = tmp_path / "CONTRIBUTING.md"
        contributing.write_text("# no EX reference\n", encoding="utf-8")
        claude = tmp_path / "CLAUDE.md"
        claude.write_text("# no EX reference\n", encoding="utf-8")
        tmp_proj = tmp_path / "pyproject.toml"
        tmp_proj.write_text("[project]\nname = 'x'\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", docs_dir / "governance" / "exceptions.yml")
        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.CONTRIBUTING_PATH", contributing)
        monkeypatch.setattr("check_docs_consistency.PYPROJECT_PATH", tmp_proj)
        monkeypatch.setattr("check_docs_consistency.DOCS_README_PATH", docs_dir / "README.md")
        # 豁免目录设为不存在的归档目录，active.md 仍在扫描范围
        monkeypatch.setattr("check_docs_consistency._EX_REF_EXCLUDED_DIRS", (docs_dir / "plans" / "archive",))

        errors = check_governance_id_references()
        assert any("EX-0001" in e and "未在 exceptions.yml" in e for e in errors), (
            f"活文档悬空引用应仍被检出, got: {errors}"
        )


class TestAgentsDeclaration:
    """_check_agents_declaration 声明句披露组成规则契约测试（DOC-08）。

    生成区块内容由 check_agents_md_sync 守护；本类专测区块前声明句是否披露
    「INVARIANT 全量 + R18（WORKFLOW）」这一组成规则，覆盖全部 return 分支。
    """

    START_TAG = "<!-- generated:redlines-invariant -->"
    END_TAG = "<!-- /generated -->"

    def _agents_content(self, declaration: str) -> str:
        """合成最小 AGENTS.md：头部声明（普通段落，与真实文件一致）+ 生成区块。"""
        return (
            "# AGENTS.md — 跨工具规则入口\n"
            "> 元数据块\n"
            "\n"
            f"{declaration}\n"
            "\n"
            f"{self.START_TAG}\n"
            "- R2：异常吞没\n"
            "- R18：未隔离开发\n"
            f"{self.END_TAG}\n"
        )

    def test_positive_declaration_discloses_composition(self):
        from check_docs_consistency import _check_agents_declaration

        content = self._agents_content("下方为跨工具红线最小安全集：INVARIANT 全量 + R18（WORKFLOW，守护工作区整洁）。")
        assert _check_agents_declaration(content) == []

    def test_negative_declaration_missing_r18(self):
        from check_docs_consistency import _check_agents_declaration

        content = self._agents_content("下方为跨工具红线最小安全集：INVARIANT 全量。")
        errors = _check_agents_declaration(content)
        assert len(errors) == 1, f"应仅报 R18 缺失, got: {errors}"
        assert "R18" in errors[0]

    def test_negative_declaration_missing_invariant(self):
        from check_docs_consistency import _check_agents_declaration

        content = self._agents_content("下方为跨工具红线最小安全集：R18（WORKFLOW，守护工作区整洁）。")
        errors = _check_agents_declaration(content)
        assert len(errors) == 1, f"应仅报 INVARIANT 缺失, got: {errors}"
        assert "INVARIANT" in errors[0]

    def test_fail_closed_no_paragraph_before_start_tag(self):
        from check_docs_consistency import _check_agents_declaration

        # start_tag 前只有空行、无正文段落 → 无法核实声明句（fail-closed）
        content = f"\n{self.START_TAG}\n- R18：未隔离开发\n{self.END_TAG}\n"
        errors = _check_agents_declaration(content)
        assert len(errors) == 1, f"应报缺少声明句, got: {errors}"
        assert "缺少声明句" in errors[0]

    def test_fail_closed_missing_start_tag(self):
        from check_docs_consistency import _check_agents_declaration

        content = "# AGENTS.md\n\n下方为跨工具红线最小安全集：INVARIANT 全量 + R18（WORKFLOW）。\n"
        errors = _check_agents_declaration(content)
        assert len(errors) == 1, f"应报 start_tag 缺失, got: {errors}"
        assert "start_tag 缺失" in errors[0]


class TestCoreModulesCompleteness:
    """GDR-11: 校验 docs/architecture/overview.md §4.2 声明的 core/ 模块与实际文件一致.

    D6 迁移：架构正文正本自 CLAUDE.md §4.2 迁至 docs/architecture/overview.md，
    检查断言对象同步切换；本组负例即「切后同一违规仍失败」的等价证据。
    """

    def test_core_modules_completeness_passes(self):
        from check_docs_consistency import check_core_modules_completeness

        errors = check_core_modules_completeness()
        assert errors == [], f"core 模块清单检查应通过，实际报错: {errors}"

    def test_detects_missing_module(self, monkeypatch):
        from check_docs_consistency import ROOT, check_core_modules_completeness

        real_text = (ROOT / "docs" / "architecture" / "overview.md").read_text(encoding="utf-8")
        # 故意把 startup_types 从声明中删掉
        tampered_text = real_text.replace("`startup_types`", "`old_startup`")

        # 针对 Path.read_text 打补丁
        monkeypatch.setattr(
            "pathlib.Path.read_text",
            lambda self, encoding="utf-8": tampered_text if self.name == "overview.md" else real_text,
        )
        errors = check_core_modules_completeness()
        assert any("漏声明 core/ 实际模块" in e for e in errors)
        assert any("声明了不存在的 core/ 模块" in e for e in errors)

    def test_detects_missing_declaration(self, monkeypatch):
        from check_docs_consistency import check_core_modules_completeness

        monkeypatch.setattr(
            "pathlib.Path.read_text",
            lambda self, encoding="utf-8": "未声明 core 架构核心层",
        )
        errors = check_core_modules_completeness()
        assert len(errors) == 1
        assert "未找到 core/ 模块清单声明" in errors[0]


def _unregistered_id_sample(prefix: str) -> str:
    """构造「未登记治理 ID」测试样本（拼接构造，避免测试源码字面量进入 GDR-09 扫描面）.

    本文件位于 `tests/**.py`——正是 GDR-09 的 .py 扫描面。若样本 ID 以字面量书写，本文件自身
    即产生未登记 WARNING，破坏 H2 的「WARNING=0」基线；故以拼接方式构造运行时值
    （源码不出现 `前缀-数字` 形态，运行时为真实未登记 ID）。
    """
    return f"{prefix}-42"


def _review_series_id_sample() -> str:
    """构造 review 系列形态（小写前缀 + 轮次号）测试样本（拼接构造，避免源码字面量进入扫描面）.

    同 `_unregistered_id_sample`：本文件在 GDR-09 的 .py 扫描面内，字面量会破坏 H2「WARNING=0」基线。
    """
    return "review" + "09" + "-" + "Z9"


class TestGovernanceIdGlossary:
    """GDR-09: 自动加载文档（CLAUDE.md/AGENTS.md）中出现的治理 ID 必须已在 governance-ids.md 登记."""

    def test_glossary_passes_on_current_repo(self):
        """真实仓库：自动加载文档中出现的治理 ID 全部已登记（无错误）."""
        from check_docs_consistency import check_governance_id_glossary

        errors, _ = check_governance_id_glossary()
        assert errors == [], f"治理 ID 对照表检查应通过，实际报错: {errors}"

    def test_detects_unregistered_id_in_claude(self, tmp_path, monkeypatch):
        """CLAUDE.md 出现未登记 ID（P2 前缀下清单外新编号）→ 报错.

        样本用共享命名空间（P2 已有登记 ID）内的**清单外**新编号：验证报告发现编号豁免不会
        把同前缀下真实新增的未登记治理 ID 一并静默（H2/L2 硬约束）。
        """
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )
        claude = tmp_path / "CLAUDE.md"
        sample = _unregistered_id_sample("P2")
        claude.write_text(f"新增规则引用 {sample}（未登记）\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude])

        errors, _ = check_governance_id_glossary()
        assert any(sample in e and "未在 governance-ids.md 登记" in e for e in errors), (
            f"应检出未登记 ID, got: {errors}"
        )

    def test_detects_unregistered_id_in_agents(self, tmp_path, monkeypatch):
        """AGENTS.md 出现未登记 ID（DOC 前缀下清单外新编号）→ 报错."""
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| DOC-04 | 决策树镜像 |\n",
            encoding="utf-8",
        )
        agents = tmp_path / "AGENTS.md"
        sample = _unregistered_id_sample("DOC")
        agents.write_text(f"引用 {sample}（未登记）\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [agents])

        errors, _ = check_governance_id_glossary()
        assert any(sample in e and "未在 governance-ids.md 登记" in e for e in errors), (
            f"应检出未登记 ID, got: {errors}"
        )

    def test_missing_glossary_reports_error(self, tmp_path, monkeypatch):
        """对照表文件缺失 → 报错（不静默通过）."""
        from check_docs_consistency import check_governance_id_glossary

        missing = tmp_path / "no-such" / "governance-ids.md"
        claude = tmp_path / "CLAUDE.md"
        claude.write_text("引用 P2-07\n", encoding="utf-8")
        agents = tmp_path / "AGENTS.md"
        agents.write_text("# no ids\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.CLAUDE_PATH", claude)
        monkeypatch.setattr("check_docs_consistency.AGENTS_PATH", agents)
        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", missing)

        errors, _ = check_governance_id_glossary()
        assert len(errors) == 1
        assert "不存在或无法解析" in errors[0]

    def test_all_registered_ids_pass(self, tmp_path, monkeypatch):
        """文档中所有 ID 均已登记 → 无错误."""
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n"
            "| P2-07 | 元数据统一格式 |\n"
            "| DOC-04 | 决策树镜像 |\n"
            "| GDR-06 | Flet 版本号 |\n",
            encoding="utf-8",
        )
        claude = tmp_path / "CLAUDE.md"
        claude.write_text("引用 P2-07 与 DOC-04\n", encoding="utf-8")
        agents = tmp_path / "AGENTS.md"
        agents.write_text("引用 GDR-06\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude, agents])

        errors, _ = check_governance_id_glossary()
        assert errors == [], f"全部已登记应通过, got: {errors}"

    def test_detects_unregistered_uix_id(self, tmp_path, monkeypatch):
        """受检文档中出现未登记的 UIX- 系列 ID → 报错（DS-12：UIX 前缀须可被识别）."""
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        # 对照表只登记了 UIX-03，未登记 UIX 前缀下清单外新编号（UIX 的 -99 后缀为夹具，见夹具豁免用例）
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| UIX-03 | 订阅建立时机 |\n",
            encoding="utf-8",
        )
        claude = tmp_path / "CLAUDE.md"
        sample = _unregistered_id_sample("UIX")
        claude.write_text(f"引用 {sample}（未登记）\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude])

        errors, _ = check_governance_id_glossary()
        assert any(sample in e and "未在 governance-ids.md 登记" in e for e in errors), (
            f"应检出未登记 UIX ID, got: {errors}"
        )

    def test_registered_uix_id_passes(self, tmp_path, monkeypatch):
        """受检文档中出现的 UIX- 系列 ID 已登记 → 通过（不被误判，也不被 UX- 前缀误吞）."""
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| UIX-03 | 订阅建立时机 |\n| UX-07 | UI/UX 审视轮次 |\n",
            encoding="utf-8",
        )
        claude = tmp_path / "CLAUDE.md"
        claude.write_text("引用 UIX-03 与 UX-07\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude])

        errors, _ = check_governance_id_glossary()
        assert errors == [], f"已登记 UIX/UX 应通过, got: {errors}"

    # ---- DS-02：.py（scripts/ + tests/）扫描以 WARNING 渐进部署，不阻断 ----
    def test_py_scan_reports_warning_for_unregistered(self, tmp_path, monkeypatch):
        """.py 中出现未登记治理 ID → 进 WARNING（不阻断），不进 error."""
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )
        (tmp_path / "scripts").mkdir()
        sample = _unregistered_id_sample("P2")
        (tmp_path / "scripts" / "x.py").write_text(
            f"'''本测试守护 {sample}（未登记）的退出路径.'''\n", encoding="utf-8"
        )

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [])

        errors, warnings = check_governance_id_glossary()
        assert errors == [], f".py 未登记 ID 不应进 error, got: {errors}"
        assert any(sample in w for w in warnings), f"应产生 .py 未登记 WARNING, got: {warnings}"

    def test_py_scan_silent_when_registered(self, tmp_path, monkeypatch):
        """.py 中治理 ID 已登记 → 无 error 亦无 WARNING."""
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "t.py").write_text("'''本测试守护 P2-07 的语义.'''\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [])

        errors, warnings = check_governance_id_glossary()
        assert errors == [] and warnings == [], f"已登记 ID 应零告警, got: errors={errors}, warnings={warnings}"

    def test_py_warning_channel_does_not_suppress_doc_error(self, tmp_path, monkeypatch):
        """受检文档未登记 ID 仍为 error；.py 未登记 ID 为 WARNING——两通道并存互不遮蔽."""
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )
        claude = tmp_path / "CLAUDE.md"
        doc_sample = _unregistered_id_sample("P2")
        claude.write_text(f"引用 {doc_sample}（未登记）\n", encoding="utf-8")
        py_sample = _unregistered_id_sample("DOC")
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts" / "x.py").write_text(f"'''本测试守护 {py_sample}（未登记）.'''\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude])

        errors, warnings = check_governance_id_glossary()
        assert any(doc_sample in e and "未在 governance-ids.md 登记" in e for e in errors), (
            f"受检文档未登记 ID 仍应是 error, got: {errors}"
        )
        assert any(py_sample in w for w in warnings), f".py 未登记 ID 应为 WARNING, got: {warnings}"

    def test_glossary_excludes_self_reference(self, tmp_path, monkeypatch):
        """登记正本 governance-ids.md 自身说明文字（夹具/别名示例）不触发未登记 error.

        登记正本被 scan_paths 显式排除：其文本除登记行外还含说明性 ID（如夹具
        DOC-99、别名 P1-4），这些是元解释而非「引用需登记」对象。
        """
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        glossary = gov_dir / "governance-ids.md"
        # 说明文字含夹具/别名 ID（均不得登记），登记表仅 P2-07
        glossary.write_text(
            "> `-99` 后缀（如 DOC-99）为门禁测试夹具，不得登记。\n"
            "> 单位数写法（如 P1-4、UX-2）为无前导零别名。\n"
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", glossary)
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        # 登记正本虽在 CHECKED_DOCS 中，但自身被 scan_paths 显式排除
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [glossary])

        errors, warnings = check_governance_id_glossary()
        assert errors == [], f"登记正本自身说明文字不应报未登记 error, got: {errors}"
        assert warnings == [], f"不应产生未登记警告, got: {warnings}"


class TestGovernanceIdGenericForm:
    """H6-c：治理 ID 通用形态（大写前缀 + 短横 + 数字）+ 豁免清单 + 入口/非入口分级。"""

    def test_license_identifiers_are_not_collected_as_ids(self):
        """许可证标识（BSD-2-Clause / LGPL-3.0-only）不得被截断成未登记治理 ID。"""
        from check_docs_consistency import _collect_governance_ids

        ids = _collect_governance_ids("许可 Apache-2.0 / MIT / BSD-2-Clause / BSD-3-Clause / LGPL-3.0-only。")
        assert ids == set()

    def test_sentence_final_id_is_still_collected(self):
        """句末治理 ID（后接句点）仍须采集，不能因许可证豁免而漏检。"""
        from check_docs_consistency import _collect_governance_ids

        assert "P2-07" in _collect_governance_ids("见 P2-07.")

    def test_generic_form_detects_business_domain_id(self, tmp_path, monkeypatch):
        """通用形态：入口文档出现未登记业务域 ID（BT 前缀下清单外新编号）→ 报错（原白名单漏检业务域命名空间）."""
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| BT-03 | R21 变体 |\n",
            encoding="utf-8",
        )
        claude = tmp_path / "CLAUDE.md"
        sample = _unregistered_id_sample("BT")
        claude.write_text(f"引用 {sample}（未登记）\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude])

        errors, _ = check_governance_id_glossary()
        assert any(sample in e and "未在 governance-ids.md 登记" in e for e in errors), (
            f"通用形态应检出业务域 ID, got: {errors}"
        )

    def test_fr_compound_prefix_not_collected(self):
        """DS-02 修订：FR- 复合前缀（需求编号命名空间）整体不采集，登记/引用两侧一致.

        需求编号（FR-UX-xxx 形态，正本 requirements/）曾被通用正则在中间连字符处截断为未登记
        尾段，被迫在共享清单逐条豁免；改为负向后顾后整体不采集。本测试源码中的 FR-UX-xxx
        字面量在修复后不被采集（若正则回退，本文件自身将落入 .py 扫描面产生 WARNING，
        清零基线用例与本用例双重拦截）。登记侧断言防 H6-c 式两侧不对称回归。
        """
        from check_docs_consistency import _collect_governance_ids, _match_governance_id

        assert _collect_governance_ids("FR-UX-006 与 FR-TO-001") == set()
        # 登记侧与引用侧共用同一正则（H6-c 教训）：FR-* 登记进对照表首列亦被静默跳过
        assert _match_governance_id("FR-UX-006") is None

    def test_bare_two_digit_id_still_collected(self):
        """负向后顾不得过度抑制：裸两位前导零治理 ID 形态仍被采集.

        样本运行时值以分段拼接构造（前半段不带连字符与数字，后半段不带前缀字母）——含数字的
        前半段片段自身即匹配形态，不能入源码；以此防本文件落入 .py 扫描面反红清零基线。
        """
        from check_docs_consistency import _collect_governance_ids, _match_governance_id

        bare = "UX" + "-006"
        assert _collect_governance_ids(f"FR-UX-006 与 {bare} 混排") == {bare}
        assert _match_governance_id(bare) == bare

    def test_compound_registered_id_tail_capture_unchanged(self):
        """复合登记 ID 按末段捕获语义不变（[A-Z0-9]* 不跨连字符）.

        锁死既有行为：对照表复合 ID（P-SCREENER-01 / UTILS-B-07 已登记，字面量安全）解析为
        末段（未登记，故期望值分段拼接构造），防止后续误改为完整复合捕获导致登记侧解析集合漂移。
        """
        from check_docs_consistency import _match_governance_id

        tail_screener = "SCREENER" + "-01"
        tail_utils_b = "B" + "-07"
        assert _match_governance_id("P-SCREENER-01") == tail_screener
        assert _match_governance_id("UTILS-B-07") == tail_utils_b

    def test_exempt_prefixes_and_report_forms_not_reported(self, tmp_path, monkeypatch):
        """豁免不误报：外部编号体系（ADR/EX/CVE/PYSEC/UTF/SHA）+ 检视协议 ID（CHECK）+ 报告发现编号（M9-010/F-09/L111-134）."""
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )
        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            "见 ADR-0002 / EX-0001 / CVE-2025 / PYSEC-2026 / UTF-8 / SHA-256 / CHECK-01 / M9-010 / F-09 / L111-134\n",
            encoding="utf-8",
        )

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude])

        errors, warnings = check_governance_id_glossary()
        assert errors == [], f"豁免项不应误报, got: {errors}"
        assert warnings == [], f"豁免项不应进入 WARNING, got: {warnings}"

    def test_non_entry_doc_unregistered_id_is_warning_not_error(self, tmp_path, monkeypatch):
        """分级：非入口文档（docs/patterns/*.md）未登记 ID 为 WARNING（渐进部署），不阻断."""
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )
        patterns_dir = tmp_path / "docs" / "patterns"
        patterns_dir.mkdir(parents=True)
        doc = patterns_dir / "sample.md"
        sample = _unregistered_id_sample("BT")
        doc.write_text(f"引用 {sample}（未登记）\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [doc])

        errors, warnings = check_governance_id_glossary()
        assert errors == [], f"非入口文档不应报 error, got: {errors}"
        assert any(sample in w for w in warnings), f"非入口文档应报 WARNING, got: {warnings}"

    def test_report_finding_prefix_exempt_outside_entry_doc(self, tmp_path, monkeypatch):
        """H2：非入口文档引用轮次报告发现编号（如 MINOR-42）→ 豁免，不报未登记.

        纯报告命名空间前缀（MINOR/MAJOR/SEC/RV/OSS…）下无任何已登记治理 ID，按前缀整体豁免。
        """
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )
        patterns_dir = tmp_path / "docs" / "patterns"
        patterns_dir.mkdir(parents=True)
        doc = patterns_dir / "sample.md"
        doc.write_text("见 MINOR-42 / SEC-42 / OSS-42 / RV-42（报告发现编号）\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [doc])

        errors, warnings = check_governance_id_glossary()
        assert errors == [] and warnings == [], f"纯报告前缀应豁免, got: errors={errors}, warnings={warnings}"

    def test_report_finding_prefix_not_exempt_in_entry_doc(self, tmp_path, monkeypatch):
        """H2 硬约束：入口文档引用纯报告前缀编号（如 MINOR-42）**不豁免** → 报错.

        入口文档（读者无从解析面）只允许引用已登记治理 ID；否则「以报告发现之名引入真实治理 ID」
        会被静默。共享命名空间内清单外的 ID（BT 前缀新编号）同理不豁免（见 test_generic_form_*）。
        """
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )
        claude = tmp_path / "CLAUDE.md"
        claude.write_text("引用 MINOR-42（未登记）\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude])

        errors, _ = check_governance_id_glossary()
        assert any("MINOR-42" in e and "未在 governance-ids.md 登记" in e for e in errors), (
            f"入口文档中的报告发现编号应报错, got: {errors}"
        )

    def test_fixture_and_non_governance_tokens_always_exempt(self, tmp_path, monkeypatch):
        """H2：夹具 ID（-99 / P9-97）与非治理 token（GLM-5/KEY-12345/IT-1/PR-478）在入口文档也豁免.

        governance-ids.md 声明 `-99` 夹具不得登记；非治理 token 非治理命名空间。门禁自引用 ID
        （DS-07 / GATE-09 / GOV-06）同为门禁脚本内部编号，亦豁免。
        """
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )
        claude = tmp_path / "CLAUDE.md"
        claude.write_text(
            "夹具 DOC-99 / P9-99 / P9-97；模型 GLM-5；样例 KEY-12345；"
            "集成测试 IT-1；锚点 PR-478；门禁自引用 DS-07 / GATE-09 / GOV-06\n",
            encoding="utf-8",
        )

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude])

        errors, warnings = check_governance_id_glossary()
        assert errors == [] and warnings == [], f"夹具/非治理 token 应豁免, got: errors={errors}, warnings={warnings}"

    def test_real_repo_has_zero_unregistered_warning(self):
        """H2 DoD：真实仓库相对显式豁免清单外无未登记 ID（WARNING=0）.

        本用例是「显式豁免清单外仍有未登记 ID 时必须失败」的守卫——新增未登记且未豁免的 ID
        （无论 .py 注释还是受检文档）会在此失败，从而锁死 ruleset-changelog.md 声明的清零基线。
        """
        from check_docs_consistency import check_governance_id_glossary

        errors, warnings = check_governance_id_glossary()
        assert errors == [], f"真实仓库不应有未登记 error: {errors}"
        assert warnings == [], f"真实仓库不应有未登记 WARNING（清零基线）: {warnings}"

    def test_report_finding_prefixes_have_no_registered_member(self):
        """结构不变量：豁免清单的命名空间划分不得与已登记治理 ID 冲突.

        前缀级豁免仅对「从未承载治理 ID」的命名空间安全；若某前缀下出现已登记治理 ID，该前缀必须
        从清单移除并改为逐条列举（如 _REPORT_FINDING_SHARED_IDS 的处理），否则会静默同前缀新增 ID。
        同理，`-99` 夹具后缀按 governance-ids.md 声明不得登记——若被登记，夹具豁免会静默一个真实 ID。
        """
        import check_docs_consistency as mod

        registered_ids = mod._load_glossary_ids()
        assert registered_ids is not None, "governance-ids.md 应可解析"
        registered_prefixes = {gid.split("-", 1)[0] for gid in registered_ids}
        overlap = mod._REPORT_FINDING_PREFIXES & registered_prefixes
        assert overlap == frozenset(), f"纯报告前缀清单含已登记治理 ID 前缀: {sorted(overlap)}"
        fixture_overlap = mod._FIXTURE_ID_PREFIXES & registered_prefixes
        assert fixture_overlap == frozenset(), f"夹具保留前缀与已登记前缀重合: {sorted(fixture_overlap)}"
        token_overlap = mod._NON_GOVERNANCE_TOKEN_PREFIXES & registered_prefixes
        assert token_overlap == frozenset(), f"非治理 token 前缀与已登记前缀重合: {sorted(token_overlap)}"
        # 逐条列举清单（共享报告发现 / 非治理 token）不得与已登记 ID 冲突
        listed = (mod._REPORT_FINDING_SHARED_IDS | mod._NON_GOVERNANCE_TOKEN_IDS) & registered_ids
        assert listed == frozenset(), f"逐条豁免清单含已登记 ID: {sorted(listed)}"
        # `-99` 后缀按 governance-ids.md 声明为夹具、不得登记
        suffix_registered = {gid for gid in registered_ids if gid.endswith(mod._FIXTURE_ID_SUFFIX)}
        assert suffix_registered == frozenset(), f"已登记 ID 中含 -99 夹具后缀: {sorted(suffix_registered)}"

    def test_review_series_id_detected_when_unregistered(self, tmp_path, monkeypatch):
        """H6-c 复核缺陷 1：review 系列形态（小写前缀 + 轮次号）未登记时应被检出.

        通用形态要求大写前缀（[A-Z][A-Z0-9]*），无法匹配该形态（如 review01-A2）；旧白名单被
        替换为通用形态时引入覆盖回退，登记侧与引用侧同时漏匹配（净零报错）。此处守护后备形态已生效。
        """
        from check_docs_consistency import check_governance_id_glossary

        sample = _review_series_id_sample()
        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )
        claude = tmp_path / "CLAUDE.md"
        claude.write_text(f"见 {sample}（未登记）\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude])

        errors, _ = check_governance_id_glossary()
        assert any(sample in e and "未在 governance-ids.md 登记" in e for e in errors), (
            f"review 系列未登记 ID 应被检出, got: {errors}"
        )

    def test_review_series_id_registered_passes(self, tmp_path, monkeypatch):
        """H6-c 复核缺陷 1：review 系列形态已登记 → 通过（登记侧与引用侧共用同一形态集合）."""
        from check_docs_consistency import check_governance_id_glossary

        sample = _review_series_id_sample()
        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            f"| ID | 一句话含义 |\n|---|-----------|\n| {sample} | 某轮检视发现 |\n",
            encoding="utf-8",
        )
        claude = tmp_path / "CLAUDE.md"
        claude.write_text(f"见 {sample}\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude])

        errors, _ = check_governance_id_glossary()
        assert errors == [], f"review 系列已登记 ID 应通过, got: {errors}"

    def test_py_scan_includes_tests_dir(self, tmp_path, monkeypatch):
        """H6-c × H2/L2（#1240）合并结论：tests/ 的 .py 仍在 WARNING 扫描面内.

        本分支原拟把扫描面收敛为仅 scripts/；main 侧 #1240 改为以显式豁免清单
        （_REPORT_FINDING_PREFIXES / _REPORT_FINDING_SHARED_IDS）清零 tests/ 存量 WARNING，
        全仓实测 WARNING 为 0，故保留 tests/ 覆盖、不做无收益的覆盖率回退。
        tests/ 中未登记 ID 仍产出 WARNING（渐进部署，不阻断）。
        """
        from check_docs_consistency import check_governance_id_glossary

        gov_dir = tmp_path / "docs" / "governance"
        gov_dir.mkdir(parents=True)
        (gov_dir / "governance-ids.md").write_text(
            "| ID | 一句话含义 |\n|---|-----------|\n| P2-07 | 元数据统一格式 |\n",
            encoding="utf-8",
        )
        sample = _unregistered_id_sample("BT")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "t.py").write_text(f"'''守护 {sample}（未登记）'''\n", encoding="utf-8")

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", gov_dir / "governance-ids.md")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [])

        errors, warnings = check_governance_id_glossary()
        assert errors == [], f"tests/ 未登记 ID 不应进 error, got: {errors}"
        assert any(sample in w for w in warnings), f"tests/ 未登记 ID 应产出 WARNING, got: {warnings}"


class TestAdrIndexCompleteness:
    """GDR-12: ADR 决策文档文件级索引完整性（CONTRIBUTING.md 登记全部 docs/adr/*.md）."""

    def test_adr_index_pass_on_current_repo(self):
        from check_docs_consistency import check_adr_index_completeness

        errors = check_adr_index_completeness()
        assert errors == [], "当前仓库 ADR 索引应全覆盖，实际报错:\n  " + "\n  ".join(errors)

    def test_detects_uncovered_adr(self, monkeypatch):
        from check_docs_consistency import CONTRIBUTING_PATH, check_adr_index_completeness

        real_text = CONTRIBUTING_PATH.read_text(encoding="utf-8")
        # 故意移除 0006 的引用
        tampered_text = real_text.replace("0006-override-agents-pure-pointer.md", "ignore-me.md")
        monkeypatch.setattr(
            "pathlib.Path.read_text",
            lambda self, encoding="utf-8": tampered_text if self.name == "CONTRIBUTING.md" else real_text,
        )

        errors = check_adr_index_completeness()
        assert any("未登记 ADR 文档 '0006-override-agents-pure-pointer.md'" in e for e in errors)

    def test_detects_ghost_adr(self, monkeypatch):
        from check_docs_consistency import CONTRIBUTING_PATH, check_adr_index_completeness

        real_text = CONTRIBUTING_PATH.read_text(encoding="utf-8")
        # 故意增加不存在的 ADR 引用
        ghost_entry = "- [0099-ghost.md](./docs/adr/0099-ghost.md) — 幽灵 ADR\n"
        tampered_text = real_text + "\n" + ghost_entry
        monkeypatch.setattr(
            "pathlib.Path.read_text",
            lambda self, encoding="utf-8": tampered_text if self.name == "CONTRIBUTING.md" else real_text,
        )

        errors = check_adr_index_completeness()
        assert any("引用了不存在的 ADR 文档 '0099-ghost.md'" in e for e in errors)


class TestScriptsIndexCompleteness:
    """F-08: 工程脚本清单完整性（docs/guides/ci-cd.md 登记全部 scripts/*.py）."""

    def test_scripts_index_pass_on_current_repo(self):
        from check_docs_consistency import check_scripts_index_completeness

        errors = check_scripts_index_completeness()
        assert errors == [], "当前仓库 ci-cd.md 应登记全部工程脚本，实际报错:\n  " + "\n  ".join(errors)

    def test_detects_uncovered_script(self, tmp_path, monkeypatch):
        from check_docs_consistency import check_scripts_index_completeness

        (tmp_path / "new_guard.py").write_text("", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.SCRIPTS_DIR", tmp_path)
        errors = check_scripts_index_completeness()
        assert any("未登记工程脚本 'new_guard.py'" in e for e in errors), f"缺失, got: {errors}"

    def test_detects_ghost_script(self, monkeypatch):
        from check_docs_consistency import CI_CD_PATH, check_scripts_index_completeness

        real_text = CI_CD_PATH.read_text(encoding="utf-8")
        ghost_entry = "\n`scripts/no_such_script.py` 幽灵引用\n"
        tampered_text = real_text + ghost_entry
        monkeypatch.setattr(
            "pathlib.Path.read_text",
            lambda self, encoding="utf-8": tampered_text if self.name == "ci-cd.md" else real_text,
        )
        errors = check_scripts_index_completeness()
        assert any("引用了不存在的工程脚本 'no_such_script.py'" in e for e in errors), f"缺失, got: {errors}"


class TestGuillemetReferences:
    """GDR-13: 书名号式章节引用（<文档路径>「<章节名>」）必须指向目标文档真实标题."""

    def _setup(self, tmp_path, monkeypatch, claude_text: str, contributing_text: str):
        """构造临时仓库：CLAUDE.md 为受检文档，CONTRIBUTING.md 为目标文档。"""
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        (tmp_path / "CONTRIBUTING.md").write_text(contributing_text, encoding="utf-8")
        claude = tmp_path / "CLAUDE.md"
        claude.write_text(claude_text, encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude])
        from check_docs_consistency import check_guillemet_references

        return check_guillemet_references

    def test_passes_on_current_repo(self):
        """真实仓库：全部书名号引用均指向存在的标题（无错误）。"""
        from check_docs_consistency import check_guillemet_references

        errors = check_guillemet_references()
        assert errors == [], "书名号引用检查应通过，实际报错:\n  " + "\n  ".join(errors)

    def test_accepts_exact_heading(self, tmp_path, monkeypatch):
        """章节名与目标文档标题同名 → 通过。"""
        check = self._setup(
            tmp_path,
            monkeypatch,
            "见 CONTRIBUTING.md「错误处理标准模式」\n",
            "## 错误处理标准模式\n",
        )
        assert check() == []

    def test_accepts_prefixed_heading(self, tmp_path, monkeypatch):
        """章节名是目标标题的「：」后缀（如「实现规范手册」→「第三部分：实现规范手册」）→ 通过。"""
        check = self._setup(
            tmp_path,
            monkeypatch,
            "遵守 CONTRIBUTING.md「实现规范手册」\n",
            "# 第三部分：实现规范手册\n",
        )
        assert check() == []

    def test_detects_dead_reference(self, tmp_path, monkeypatch):
        """目标文档存在但无同名标题 → 报错（GDR-13 核心反例）。"""
        check = self._setup(
            tmp_path,
            monkeypatch,
            "见 CONTRIBUTING.md「文档一致性校验」\n",
            "## 数据库设置\n",
        )
        errors = check()
        assert len(errors) == 1
        assert "CONTRIBUTING.md「文档一致性校验」" in errors[0]
        assert "无同名标题" in errors[0]

    def test_detects_missing_target_doc(self, tmp_path, monkeypatch):
        """目标文档不存在 → 报错。"""
        check = self._setup(
            tmp_path,
            monkeypatch,
            "见 docs/guides/how-to.md「7. 新增回测配置」\n",
            "## 数据库设置\n",
        )
        errors = check()
        assert len(errors) == 1
        assert "docs/guides/how-to.md「7. 新增回测配置」" in errors[0]
        assert "不存在" in errors[0]

    def test_skips_markdown_link_text(self, tmp_path, monkeypatch):
        """markdown 链接内的书名号由锚点门禁覆盖，本检查跳过（避免重复报警）。"""
        check = self._setup(
            tmp_path,
            monkeypatch,
            "[CONTRIBUTING.md「不存在的章节」](./CONTRIBUTING.md#不存在)\n",
            "## 数据库设置\n",
        )
        assert check() == []

    def test_accepts_english_suffixed_heading(self, tmp_path, monkeypatch):
        """目标标题含英文括注（如「已知架构技术债 (Known Technical Debt)」）时，引用中文名应通过（X1 误报源）。"""
        check = self._setup(
            tmp_path,
            monkeypatch,
            "见 CONTRIBUTING.md「已知架构技术债」\n",
            "## 已知架构技术债 (Known Technical Debt)\n",
        )
        assert check() == []

    def test_detects_dead_reference_with_mismatched_english_suffix(self, tmp_path, monkeypatch):
        """标题中文基名与引用不同（即便带英文括注）→ 仍报错，防止归一化过度松弛。"""
        check = self._setup(
            tmp_path,
            monkeypatch,
            "见 CONTRIBUTING.md「文档一致性校验」\n",
            "## 数据库设置 (Database Setup)\n",
        )
        errors = check()
        assert len(errors) == 1
        assert "无同名标题" in errors[0]

    def test_accepts_full_heading_reference_with_english_suffix(self, tmp_path, monkeypatch):
        """引用完整英文括注标题本身（如「Database (DB)」）→ 精确命中，不受归一化影响。"""
        check = self._setup(
            tmp_path,
            monkeypatch,
            "见 CONTRIBUTING.md「Database (DB)」\n",
            "## Database (DB)\n",
        )
        assert check() == []

    def _setup_bare(self, tmp_path, monkeypatch, claude_text: str):
        """构造临时仓库（受检文档 CLAUDE.md；裸名引用目标由各用例自行放置于 docs/ 等）。"""
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        claude = tmp_path / "CLAUDE.md"
        claude.write_text(claude_text, encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [claude])
        from check_docs_consistency import check_guillemet_references

        return check_guillemet_references

    def test_accepts_bare_filename_resolved_in_docs(self, tmp_path, monkeypatch):
        """H1: 裸文件名（无目录前缀）回落到 docs/ 下同名文档且标题命中 → 通过。"""
        guides = tmp_path / "docs" / "guides"
        guides.mkdir(parents=True)
        (guides / "testing.md").write_text("# 测试资产地图\n", encoding="utf-8")
        check = self._setup_bare(tmp_path, monkeypatch, "见 testing.md「测试资产地图」\n")
        assert check() == []

    def test_bare_filename_multiple_candidates_any_heading_passes(self, tmp_path, monkeypatch):
        """H1: 裸文件名多候选（如同名 README.md），任一候选含同名标题即视为有效引用。"""
        for sub, heading in (("guides", "# 其他章节"), ("patterns", "# 事件总线")):
            d = tmp_path / "docs" / sub
            d.mkdir(parents=True)
            (d / "README.md").write_text(heading + "\n", encoding="utf-8")
        check = self._setup_bare(tmp_path, monkeypatch, "见 README.md「事件总线」\n")
        assert check() == []

    def test_bare_filename_single_candidate_without_heading_reports(self, tmp_path, monkeypatch):
        """H1: 裸文件名解析到唯一候选但无同名标题 → 报「无同名标题」（不静默放过）。"""
        guides = tmp_path / "docs" / "guides"
        guides.mkdir(parents=True)
        (guides / "testing.md").write_text("# 数据库设置\n", encoding="utf-8")
        check = self._setup_bare(tmp_path, monkeypatch, "见 testing.md「测试资产地图」\n")
        errors = check()
        assert len(errors) == 1
        assert "无同名标题" in errors[0]

    def test_bare_filename_multiple_candidates_without_heading_reports(self, tmp_path, monkeypatch):
        """H1: 裸文件名多候选且均无同名标题 → 报错（含候选数，供读者定位）。"""
        for sub in ("guides", "patterns"):
            d = tmp_path / "docs" / sub
            d.mkdir(parents=True)
            (d / "README.md").write_text("# 其他章节\n", encoding="utf-8")
        check = self._setup_bare(tmp_path, monkeypatch, "见 README.md「事件总线」\n")
        errors = check()
        assert len(errors) == 1
        assert "均无该标题" in errors[0]

    def test_bare_filename_unresolved_reports_missing_doc(self, tmp_path, monkeypatch):
        """H1: 裸文件名在根目录与 docs/man/requirements 均无候选 → 仍报「不存在」。"""
        check = self._setup_bare(tmp_path, monkeypatch, "见 missing-guide.md「任意标题」\n")
        errors = check()
        assert len(errors) == 1
        assert "不存在" in errors[0]


class TestCheckedDocsExclusions:
    """H1: 本地会话计划文件与 gitignored 产物目录不进入受检集（CHECKED_DOCS）。"""

    def test_plans_md_excluded_from_checked_docs(self, tmp_path, monkeypatch):
        """Plans.md（.gitignore 排除的本地会话计划）不入受检集；同目录 CLAUDE.md 正常受检。"""
        (tmp_path / "Plans.md").write_text("# 会话计划\n", encoding="utf-8")
        (tmp_path / "CLAUDE.md").write_text("# 宪法\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        from check_docs_consistency import _collect_checked_docs

        docs = _collect_checked_docs()
        assert tmp_path / "CLAUDE.md" in docs
        assert not any(p.name == "Plans.md" for p in docs)

    def test_plans_tech_debt_md_excluded_from_checked_docs(self, tmp_path, monkeypatch):
        """Plans-tech-debt.md（历史计划归档）同样不入受检集。"""
        (tmp_path / "Plans-tech-debt.md").write_text("# 历史归档\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        from check_docs_consistency import _collect_checked_docs

        assert not any(p.name == "Plans-tech-debt.md" for p in _collect_checked_docs())

    def test_gitignored_artifact_dir_excluded_from_checked_docs(self, tmp_path, monkeypatch):
        """gitignored 产物目录（docs/audit 等）下 md 不入受检集；docs/ 其他文档正常受检。"""
        audit = tmp_path / "docs" / "audit"
        audit.mkdir(parents=True)
        (audit / "audit-note.md").write_text("# 归档\n", encoding="utf-8")
        (tmp_path / "docs" / "guide.md").write_text("# 指南\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        monkeypatch.setattr("check_docs_consistency._GITIGNORED_ARTIFACT_DIRS", (audit,))
        from check_docs_consistency import _collect_checked_docs

        docs = _collect_checked_docs()
        assert tmp_path / "docs" / "guide.md" in docs
        assert not any(p.parent == audit for p in docs)

    def test_plans_md_bare_reference_does_not_fail_guillemet_check(self, tmp_path, monkeypatch):
        """H1 回归：Plans.md 内裸文件名引用既不进受检集、也不产生假 FAIL。"""
        (tmp_path / "Plans.md").write_text("见 testing.md「测试资产地图」\n", encoding="utf-8")
        guides = tmp_path / "docs" / "guides"
        guides.mkdir(parents=True)
        (guides / "testing.md").write_text("# 测试资产地图\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        import check_docs_consistency as c

        monkeypatch.setattr(c, "CHECKED_DOCS", c._collect_checked_docs())
        assert c.check_guillemet_references() == []


def _init_git_repo(repo: Path, paths: list[str] | None = None) -> None:
    """初始化 git 仓库并暂存文件；paths 为 None 时 `git add -A`（供 gitignore 场景验证）。"""
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
    add_cmd = ["git", "add", "-A"] if paths is None else ["git", "add", "--", *paths]
    subprocess.run(add_cmd, cwd=repo, check=True, capture_output=True)


@pytest.mark.skipif(shutil.which("git") is None, reason="受检集来源为 git 跟踪文件，需 git 可用")
class TestCheckedDocsGitSource:
    """H1: 受检集来源为 git 跟踪文件（未跟踪 / gitignored 根 md 不入集，跟踪 md 仍入选）。"""

    def test_untracked_root_md_not_collected(self, tmp_path, monkeypatch):
        """未跟踪根级 md（如本地 .pr_body_*.md / 探针）不入受检集，跟踪的 CLAUDE.md 正常受检。"""
        (tmp_path / "CLAUDE.md").write_text("# 宪法\n", encoding="utf-8")
        (tmp_path / "_t1_untracked_probe.md").write_text("# 探针\n", encoding="utf-8")
        _init_git_repo(tmp_path, ["CLAUDE.md"])
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        from check_docs_consistency import _collect_checked_docs

        docs = _collect_checked_docs()
        assert tmp_path / "CLAUDE.md" in docs
        assert not any(p.name == "_t1_untracked_probe.md" for p in docs)

    def test_gitignored_plan_files_not_collected(self, tmp_path, monkeypatch):
        """gitignored 的 Plans.md / Plans-tech-debt.md 不入受检集（.gitignore 与排除登记双重保障）。"""
        (tmp_path / ".gitignore").write_text("Plans*.md\n", encoding="utf-8")
        (tmp_path / "CLAUDE.md").write_text("# 宪法\n", encoding="utf-8")
        (tmp_path / "Plans.md").write_text("# 会话计划\n", encoding="utf-8")
        (tmp_path / "Plans-tech-debt.md").write_text("# 历史归档\n", encoding="utf-8")
        _init_git_repo(tmp_path)
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        from check_docs_consistency import _collect_checked_docs

        docs = _collect_checked_docs()
        assert tmp_path / "CLAUDE.md" in docs
        assert not any(p.name in ("Plans.md", "Plans-tech-debt.md") for p in docs)

    def test_tracked_root_md_collected(self, tmp_path, monkeypatch):
        """git 跟踪的根级 md 仍入选，且 docs/ 子目录跟踪文档经 pathspec 递归发现。"""
        (tmp_path / "README.md").write_text("# 说明\n", encoding="utf-8")
        (tmp_path / "CONTRIBUTING.md").write_text("# 贡献\n", encoding="utf-8")
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        (docs_dir / "README.md").write_text("# 文档索引\n", encoding="utf-8")
        _init_git_repo(tmp_path, ["README.md", "CONTRIBUTING.md", "docs/README.md"])
        monkeypatch.setattr("check_docs_consistency.ROOT", tmp_path)
        from check_docs_consistency import _collect_checked_docs

        docs = _collect_checked_docs()
        assert tmp_path / "README.md" in docs
        assert tmp_path / "CONTRIBUTING.md" in docs
        assert docs_dir / "README.md" in docs


def _make_exceptions_yaml(count: int) -> str:
    """构造含 `count` 个 EX 条目的精简 exceptions.yml（供 L1 数量守卫测试复用）。"""
    lines = ["exceptions:"]
    for i in range(1, count + 1):
        lines.append(f"  - id: EX-{i:04d}")
        lines.append("    rule_id: R1")
    return "\n".join(lines) + "\n"


class TestProseMetaGuards:
    """文档复检（H1/L1/H3）根因治理三守卫配套单测（报告「四、修复建议」第 5 条门禁增强）。

    - H1 `check_flet_badge_version`：README UI 徽章 Flet 版本与 pyproject 锁定主版本对齐。
    - L1 `check_exception_count_prose`：「现存 N 条 R1 例外」散文数量与 exceptions.yml 实计一致。
    - H3 `check_governance_id_dual_meaning`：治理 ID 同名异义，未披露双义时报 WARNING。
    """

    # --- H1 Flet 徽章版本守卫 ---

    def test_flet_badge_version_passes_current_major(self, tmp_path, monkeypatch):
        """徽章 `Flet%20%3E%3D1.0`（>=1 主版本）应与 pyproject 锁定 flet major 对齐。"""
        from check_docs_consistency import check_flet_badge_version

        readme = tmp_path / "README.md"
        readme.write_text("![flet](https://img.shields.io/badge/Flet%20%3E%3D1.0-red)\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.README_PATH", readme)
        errors = check_flet_badge_version()
        assert errors == [], f"Flet%20%3E%3D1.0 主版本应对齐 pyproject flet, got: {errors}"

    def test_flet_badge_version_detects_stale_patch(self, tmp_path, monkeypatch):
        """徽章 `Flet%200.86.3`（主版本 0）滞后于锁定 flet major → 应报错。"""
        from check_docs_consistency import check_flet_badge_version

        readme = tmp_path / "README.md"
        readme.write_text("![flet](https://img.shields.io/badge/Flet%200.86.3-red)\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.README_PATH", readme)
        errors = check_flet_badge_version()
        assert any("0.86.3" in e for e in errors), f"主版本 0 非对齐应报错, got: {errors}"

    def test_flet_badge_version_detects_unparseable(self, tmp_path, monkeypatch):
        """徽章版本 `Flet%20latest` 非 `>=N` 或 `N.M.P` 形态 → 无法解析应报错。"""
        from check_docs_consistency import check_flet_badge_version

        readme = tmp_path / "README.md"
        readme.write_text("![flet](https://img.shields.io/badge/Flet%20latest-red)\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.README_PATH", readme)
        errors = check_flet_badge_version()
        assert any("无法解析" in e for e in errors), f"latest 不可解析应报错, got: {errors}"

    # --- L1 例外清单数量守卫 ---

    def test_exception_count_prose_passes_match(self, tmp_path, monkeypatch):
        """散文「现存 16 条 R1 例外」与 exceptions.yml 实计一致 → 放行。"""
        from check_docs_consistency import check_exception_count_prose

        exc = tmp_path / "exceptions.yml"
        exc.write_text(_make_exceptions_yaml(16), encoding="utf-8")
        doc = tmp_path / "governance-ids.md"
        doc.write_text("现存 16 条 R1 例外（EX-0001~EX-0016）\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", exc)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [doc])
        errors = check_exception_count_prose()
        assert errors == [], f"声明 16 与实计 16 应一致, got: {errors}"

    def test_exception_count_prose_detects_mismatch(self, tmp_path, monkeypatch):
        """散文「现存 15 条 R1 例外」滞后于实计 16 → 报错（散文漏同步根因）。"""
        from check_docs_consistency import check_exception_count_prose

        exc = tmp_path / "exceptions.yml"
        exc.write_text(_make_exceptions_yaml(16), encoding="utf-8")
        doc = tmp_path / "governance-ids.md"
        doc.write_text("现存 15 条 R1 例外\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", exc)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [doc])
        errors = check_exception_count_prose()
        assert any("15" in e and "16" in e for e in errors), f"声明 15 实计 16 应报错, got: {errors}"

    def test_exception_count_prose_absent_yaml_fails_loudly(self, tmp_path, monkeypatch):
        """exceptions.yml 缺失 → 本守卫显式失败（D5/F17：必需源缺失不再静默空转）。"""
        from check_docs_consistency import check_exception_count_prose

        exc = tmp_path / "missing.yml"
        doc = tmp_path / "governance-ids.md"
        doc.write_text("现存 16 条 R1 例外\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.EXCEPTIONS_YAML_PATH", exc)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [doc])
        errors = check_exception_count_prose()
        assert any("缺失或无法解析" in e for e in errors), f"缺失 yaml 应显式失败, got: {errors}"

    # --- H3 治理 ID 对义守卫 ---

    def test_governance_id_dual_meaning_single_row_pass(self, tmp_path, monkeypatch):
        """同 ID 仅登记一行语义 → 无对义报警。"""
        from check_docs_consistency import check_governance_id_dual_meaning

        glossary = tmp_path / "governance-ids.md"
        glossary.write_text("| GDR-06 | 治理文档不得硬编码 Flet 补丁版本号 |\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", glossary)
        warnings = check_governance_id_dual_meaning()
        assert warnings == [], f"单行语义不应报警, got: {warnings}"

    def test_governance_id_dual_meaning_disclosed_exempt(self, tmp_path, monkeypatch):
        """同 ID 多行但已标注「另义（同名异义双义登记）」→ 已披露豁免。"""
        from check_docs_consistency import check_governance_id_dual_meaning

        glossary = tmp_path / "governance-ids.md"
        glossary.write_text(
            "| P1-04 | 含义 A（另义（同名异义双义登记）） |\n| P1-04 | 含义 B |\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", glossary)
        warnings = check_governance_id_dual_meaning()
        assert warnings == [], f"已披露双义应豁免, got: {warnings}"

    def test_governance_id_dual_meaning_detects_concealed(self, tmp_path, monkeypatch):
        """同 ID 多行不同语义且未声明双义 → WARNING 报警（渐进部署不阻断）。"""
        from check_docs_consistency import check_governance_id_dual_meaning

        glossary = tmp_path / "governance-ids.md"
        glossary.write_text("| P1-04 | 含义 A |\n| P1-04 | 含义 B |\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", glossary)
        warnings = check_governance_id_dual_meaning()
        assert any("P1-04" in w and "双义" in w for w in warnings), f"未披露对义应报警, got: {warnings}"

    def test_governance_id_missing_glossary_silent(self, tmp_path, monkeypatch):
        """对照表缺失 → 本守卫显式失败（D5/F17：必需源缺失不再静默空转）。"""
        from check_docs_consistency import check_governance_id_dual_meaning

        monkeypatch.setattr("check_docs_consistency.GOVERNANCE_IDS_PATH", tmp_path / "missing.md")
        warnings = check_governance_id_dual_meaning()
        assert any("缺失或无法解析" in w for w in warnings), f"缺失对照表应显式失败, got: {warnings}"


class TestContractCountProse:
    """H6-b：import-linter 契约数量散文（「N 条契约」）与 pyproject.toml 实际契约数一致性守卫。"""

    def test_check_contract_count_prose_passes(self):
        """当前受检文档的契约数量散文应与 pyproject.toml 实际契约数一致（无漂移）。"""
        from check_docs_consistency import check_contract_count_prose

        errors = check_contract_count_prose()
        assert errors == [], "契约数量散文守卫失败:\n  " + "\n  ".join(errors)

    def test_contract_count_prose_detects_stale_count(self, tmp_path, monkeypatch):
        """受检文档声明「6 条契约」而 pyproject.toml 实际 3 条时应报错（E4 重构后的漂移根因）。"""
        from check_docs_consistency import check_contract_count_prose

        doc = tmp_path / "stale_contract_count.md"
        doc.write_text("R1 由 import-linter 6 条契约守护\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [doc])
        errors = check_contract_count_prose()
        assert any("6 条契约" in e and "实际 3 条" in e for e in errors), f"应报契约数量漂移, got: {errors}"

    def test_contract_count_prose_ignores_adr_snapshot_and_changelog(self, tmp_path, monkeypatch):
        """ADR 历史快照与 CHANGELOG.md 中引用的旧契约数不应被误报（与 7b 的豁免口径一致）。"""
        from check_docs_consistency import check_contract_count_prose

        adr_dir = tmp_path / "adr"
        adr_dir.mkdir()
        adr_doc = adr_dir / "0006-history.md"
        adr_doc.write_text("R1 由 import-linter 6 条契约在 pre-commit 与 CI 双重拦截\n", encoding="utf-8")
        changelog = tmp_path / "CHANGELOG.md"
        changelog.write_text("契约数自述从 6 条契约同步为 3 条契约\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [adr_doc, changelog])
        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", adr_dir)
        errors = check_contract_count_prose()
        assert errors == [], f"ADR/CHANGELOG 不应被误报, got: {errors}"

    def test_contract_count_change_fails_under_governance_scope(self, tmp_path, monkeypatch):
        """pyproject.toml 契约节数变更（3→4）→ 报漂移，且该检查只归属 governance scope。"""
        from check_docs_consistency import _SCOPE_CHECK_NAMES, check_contract_count_prose

        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "".join(f'[[tool.importlinter.contracts]]\nname = "c{i}"\n' for i in range(4)),
            encoding="utf-8",
        )
        doc = tmp_path / "contracts.md"
        doc.write_text("R1 由 import-linter 3 条契约守护\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.PYPROJECT_PATH", pyproject)
        monkeypatch.setattr("check_docs_consistency.CHECKED_DOCS", [doc])

        errors = check_contract_count_prose()
        assert any("3 条契约" in e and "实际 4 条" in e for e in errors), f"应报契约数变更漂移, got: {errors}"

        scopes = {labels for labels, name in _SCOPE_CHECK_NAMES if name == "check_contract_count_prose"}
        assert scopes == {frozenset({"governance"})}, f"契约数检查须只归属 governance scope: {scopes}"


class TestSingletonCountProse:
    """盲1：注册单例散文数量守卫（@register_singleton，N 个）vs 表格实计。

    只守护类名集合的既有测试查不出散文数字与表格行数脱钩；本守卫对齐
    check_exception_count_prose 的散文数量范式，守护 N 随表格增减同步。
    """

    @staticmethod
    def _doc(declared: int, data_rows: int) -> str:
        rows = "\n".join(f"| `Class{i}` | `mod{i}.py` | 职责 {i} |" for i in range(data_rows))
        return (
            f"### 单例注册清单\n\n"
            f"**注册单例（`@register_singleton`，{declared} 个）**：\n\n"
            f"| 类名 | 模块路径 | 职责 |\n"
            f"|------|---------|------|\n"
            f"{rows}\n\n"
            f"**非注册单例（...）**：\n"
            f"| 类名 | 模块路径 | 不纳入原因 |\n"
            f"|------|---------|-----------|\n"
            f"| `ConfigHandler` | `utils/config_handler.py` | 全静态方法 |\n"
        )

    def test_singleton_count_passes_match(self, tmp_path, monkeypatch):
        """散文声明 N 与注册单例表格数据行数一致 → 放行。"""
        from check_docs_consistency import check_singleton_count_prose

        doc = tmp_path / "singleton-lifecycle.md"
        doc.write_text(self._doc(2, 2), encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.SINGLETON_LIFECYCLE_PATH", doc)
        errors = check_singleton_count_prose()
        assert errors == [], f"声明 2 与表格 2 行应一致, got: {errors}"

    def test_singleton_count_detects_prose_drift(self, tmp_path, monkeypatch):
        """散文声明 2 个但表格已扩到 3 行 → 报错（散文漏同步根因）。"""
        from check_docs_consistency import check_singleton_count_prose

        doc = tmp_path / "singleton-lifecycle.md"
        doc.write_text(self._doc(2, 3), encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.SINGLETON_LIFECYCLE_PATH", doc)
        errors = check_singleton_count_prose()
        assert any("声明注册单例 2" in e and "实计 3" in e for e in errors), f"散文 2 vs 表格 3 应报错, got: {errors}"

    def test_singleton_count_unable_to_parse_reports(self, tmp_path, monkeypatch):
        """文档不含「注册单例（@register_singleton，N 个）」散文声明 → 缺失声明报错。"""
        from check_docs_consistency import check_singleton_count_prose

        doc = tmp_path / "singleton-lifecycle.md"
        doc.write_text("只有正文\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.SINGLETON_LIFECYCLE_PATH", doc)
        errors = check_singleton_count_prose()
        assert any("未找到" in e for e in errors), f"无散文声明应报错, got: {errors}"

    def test_singleton_count_missing_doc_reports(self, tmp_path, monkeypatch):
        """文档不存在 → 报错（区别于 check_redlines 的白名单缺失场景）。"""
        from check_docs_consistency import check_singleton_count_prose

        monkeypatch.setattr("check_docs_consistency.SINGLETON_LIFECYCLE_PATH", tmp_path / "missing.md")
        errors = check_singleton_count_prose()
        assert any("不存在" in e for e in errors), f"文档缺失应报错, got: {errors}"


class TestNonRegisteredSingletonDoc:
    """M1：非注册单例清单双向守卫（代码 docstring 自述 ↔ 文档「非注册单例」表）。

    代码常自述「属于非注册单例，详见 singleton-lifecycle.md」，但文档若漏登记则指针落空
    （R15 人工评审对照基准漏项）。本守卫：代码标记者须登记于表；表内类名须在代码中存在。
    """

    _DOC_TEMPLATE = (
        "### 单例注册清单\n\n"
        "**注册单例（`@register_singleton`，1 个）**：\n\n"
        "| 类名 | 模块路径 | 职责 |\n"
        "|------|---------|------|\n"
        "| `RealSingleton` | `data/real.py` | 职责 |\n\n"
        "**非注册单例（无 `@register_singleton`，但事实单例）**：\n\n"
        "| 类名 | 模块路径 | 不纳入注册的原因 |\n"
        "|------|---------|-----------------|\n"
        "{rows}"
        "**非单例服务（每次按需实例化）**：\n\n"
        "| 类名 | 模块路径 | 不纳入单例的原因 |\n"
        "|------|---------|-----------------|\n"
        "| `SomeService` | `services/x.py` | 按需实例化 |\n"
    )

    @staticmethod
    def _write_class(root: Path, rel: str, class_name: str, doc: str) -> None:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'class {class_name}:\n    """{doc}"""\n', encoding="utf-8")

    def _setup(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        doc_rows: str,
        code: tuple[tuple[str, str, str], ...] = (),
    ) -> None:
        doc = tmp_path / "singleton-lifecycle.md"
        doc.write_text(self._DOC_TEMPLATE.format(rows=doc_rows), encoding="utf-8")
        code_root = tmp_path / "repo"
        code_root.mkdir()
        for rel, name, d in code:
            self._write_class(code_root, rel, name, d)
        monkeypatch.setattr("check_docs_consistency.SINGLETON_LIFECYCLE_PATH", doc)
        monkeypatch.setattr("check_docs_consistency._NON_REGISTERED_SINGLETON_CODE_ROOT", code_root)

    def test_current_repo_passes(self):
        """存量仓库：代码自述与文档表一致 → 放行（含空转守护不触发）。"""
        from check_docs_consistency import check_non_registered_singleton_doc

        assert check_non_registered_singleton_doc() == []

    def test_detects_code_declared_but_undocumented(self, tmp_path, monkeypatch):
        """代码 docstring 自述非注册单例但文档表未登记 → 报错（M1 指针落空根因）。"""
        from check_docs_consistency import check_non_registered_singleton_doc

        self._setup(
            tmp_path,
            monkeypatch,
            doc_rows="| `ConfigHandler` | `utils/config_handler.py` | 全静态方法 |\n",
            code=(
                ("data/a.py", "Foo", "本类属于非注册单例，详见 singleton-lifecycle.md"),
                ("utils/config_handler.py", "ConfigHandler", "全静态方法（classmethod + 类级 cache）"),
            ),
        )
        errors = check_non_registered_singleton_doc()
        assert any("`Foo`" in e and "未登记" in e for e in errors), f"漏登记应报错, got: {errors}"

    def test_detects_phantom_documented_class(self, tmp_path, monkeypatch):
        """文档表登记了代码中不存在的类 → 报错（幽灵条目，删除单例后漏同步）。"""
        from check_docs_consistency import check_non_registered_singleton_doc

        self._setup(
            tmp_path,
            monkeypatch,
            doc_rows=("| `Foo` | `data/a.py` | 非注册单例 |\n| `GhostClass` | `data/ghost.py` | 幽灵 |\n"),
            code=(("data/a.py", "Foo", "本类属于非注册单例"),),
        )
        errors = check_non_registered_singleton_doc()
        assert any("`GhostClass`" in e and "不存在" in e for e in errors), f"幽灵条目应报错, got: {errors}"

    def test_empty_scan_is_error_not_silent_pass(self, tmp_path, monkeypatch):
        """扫描不到任何标记 → 报错而非静默通过（防路径/标记词变更后门禁空转）。"""
        from check_docs_consistency import check_non_registered_singleton_doc

        self._setup(
            tmp_path,
            monkeypatch,
            doc_rows="| `ConfigHandler` | `utils/config_handler.py` | 全静态方法 |\n",
            code=(("data/a.py", "Bar", "普通类，无单例语义"),),
        )
        errors = check_non_registered_singleton_doc()
        assert any("未检测到任何" in e for e in errors), f"空转应报错, got: {errors}"

    def test_missing_doc_reports(self, tmp_path, monkeypatch):
        """文档不存在 → 报错。"""
        from check_docs_consistency import check_non_registered_singleton_doc

        monkeypatch.setattr("check_docs_consistency.SINGLETON_LIFECYCLE_PATH", tmp_path / "missing.md")
        errors = check_non_registered_singleton_doc()
        assert any("不存在" in e for e in errors), f"文档缺失应报错, got: {errors}"

    def test_missing_non_registered_section_reports(self, tmp_path, monkeypatch):
        """文档无「**非注册单例」章节 → 报错（章节改名后勿静默通过）。"""
        from check_docs_consistency import check_non_registered_singleton_doc

        doc = tmp_path / "singleton-lifecycle.md"
        doc.write_text("只有正文，无清单\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.SINGLETON_LIFECYCLE_PATH", doc)
        errors = check_non_registered_singleton_doc()
        assert any("未找到" in e for e in errors), f"缺章节应报错, got: {errors}"


class TestAdrSupersedeChain:
    """盲2：ADR supersede 双向链守卫（X supersedes Y ⇔ Y 被 X supersede）。

    检视发现 ADR-0002 声明「Partial Superseded by ADR-0005」但 ADR-0005 未回指 → 单向断链。
    本守卫对 docs/adr/*.md 头元数据建立双向映射并校验对称性。
    """

    @staticmethod
    def _adr(name: str, status: str, supersedes: str | None = None) -> str:
        header = f"> Status: {status}\n"
        if supersedes:
            header += f"> {supersedes}\n"
        return f"# {name}\n\n{header}## Context\n"

    def test_adr_supersede_chain_pass_symmetric(self, tmp_path, monkeypatch):
        """X supersedes Y 且 Y Status 声明被 X supersede → 双向印证放行。"""
        from check_docs_consistency import check_adr_supersede_chain

        (tmp_path / "0001-x.md").write_text(
            self._adr("ADR-0001", "Accepted", "Partial Supersedes: ADR-0002 (3c)"), encoding="utf-8"
        )
        (tmp_path / "0002-y.md").write_text(
            self._adr("ADR-0002", "Partial Superseded by ADR-0001 (3c portion only)"), encoding="utf-8"
        )
        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", tmp_path)
        errors = check_adr_supersede_chain()
        assert errors == [], f"双向印证应放行, got: {errors}"

    def test_adr_supersede_chain_detects_one_way(self, tmp_path, monkeypatch):
        """X 声明 supersedes Y，但 Y 不声明被 X supersede → 单向断链报错。"""
        from check_docs_consistency import check_adr_supersede_chain

        (tmp_path / "0001-x.md").write_text(self._adr("ADR-0001", "Accepted", "Supersedes: ADR-0002"), encoding="utf-8")
        (tmp_path / "0002-y.md").write_text(self._adr("ADR-0002", "Accepted"), encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", tmp_path)
        errors = check_adr_supersede_chain()
        assert any("ADR-0001" in e and "ADR-0002" in e for e in errors), f"单向断链应报错, got: {errors}"

    def test_adr_supersede_chain_detects_reverse_way(self, tmp_path, monkeypatch):
        """Y 声明被 X supersede，但 X 不声明 supersedes Y → 反向断链报错。"""
        from check_docs_consistency import check_adr_supersede_chain

        (tmp_path / "0001-x.md").write_text(self._adr("ADR-0001", "Accepted"), encoding="utf-8")
        (tmp_path / "0002-y.md").write_text(
            self._adr("ADR-0002", "Partial Superseded by ADR-0001 (3c)"), encoding="utf-8"
        )
        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", tmp_path)
        errors = check_adr_supersede_chain()
        assert any("ADR-0002" in e and "ADR-0001" in e for e in errors), f"反向断链应报错, got: {errors}"

    def test_adr_supersede_chain_ignores_explanatory_ref(self, tmp_path, monkeypatch):
        """Supersedes 目标非 ADR（如 CONTRIBUTING.md 引用）不误判为 ADR 断链。"""
        from check_docs_consistency import check_adr_supersede_chain

        (tmp_path / "0001-x.md").write_text(
            self._adr("ADR-0001", "Accepted", "Supersedes: CONTRIBUTING.md 历史版本（3b 部分）"),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", tmp_path)
        errors = check_adr_supersede_chain()
        assert errors == [], f"非 ADR 目标不应误报, got: {errors}"

    def test_adr_supersede_chain_ignores_trailing_explanatory_ref(self, tmp_path, monkeypatch):
        """ADR 目标后跟解释性 ADR 引用（如「详见 ADR-0009」）不被误捕为 supersede 目标。

        收窄正则限界于「首 token + 圆括号注释 + 分号并列」；段后游离的解释性 ADR 引用不在捕获范围。
        """
        from check_docs_consistency import check_adr_supersede_chain

        (tmp_path / "0001-x.md").write_text(
            self._adr("ADR-0001", "Accepted", "Partial Supersedes: ADR-0002（3c）; 详见 ADR-0009"),
            encoding="utf-8",
        )
        (tmp_path / "0002-y.md").write_text(
            self._adr("ADR-0002", "Partial Superseded by ADR-0001 (3c portion only)"), encoding="utf-8"
        )
        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", tmp_path)
        errors = check_adr_supersede_chain()
        assert errors == [], f"段后解释性引用不应误捕为 supersede 目标, got: {errors}"

    def test_adr_supersede_chain_real_repo_passes(self):
        """真实仓库 docs/adr/ 全量头元数据：双向印证实计通过（防未来 ADR 引入断链回归）。"""
        import check_docs_consistency

        errors = check_docs_consistency.check_adr_supersede_chain()
        assert errors == [], f"当前仓库 ADR supersede 链应全部双向印证, got: {errors}"

    def test_adr_supersede_chain_missing_dir_fails_loudly(self, tmp_path, monkeypatch):
        """ADR 目录缺失 → 本守卫显式失败（D5/F17：必需源缺失不再静默空转）。"""
        from check_docs_consistency import check_adr_supersede_chain

        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", tmp_path / "missing")
        errors = check_adr_supersede_chain()
        assert any("目录不存在" in e for e in errors), f"缺失目录应显式失败, got: {errors}"

    def test_adr_supersede_chain_dangling_target_reports(self, tmp_path, monkeypatch):
        """只有 ADR-X 却正式声明 Supersedes ADR-Y（Y 未读取到）→ 报悬空端点而非静默放行。"""
        from check_docs_consistency import check_adr_supersede_chain

        (tmp_path / "0001-x.md").write_text(self._adr("ADR-0001", "Accepted", "Supersedes: ADR-0002"), encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", tmp_path)
        errors = check_adr_supersede_chain()
        assert any("ADR-0001" in e and "ADR-0002" in e and "目标 ADR" in e and "未读取到" in e for e in errors), (
            f"悬空目标应报错, got: {errors}"
        )

    def test_adr_supersede_chain_dangling_source_reports(self, tmp_path, monkeypatch):
        """只有 ADR-X 却声明被 ADR-Y supersede（来源 Y 未读取到）→ 报悬空端点。"""
        from check_docs_consistency import check_adr_supersede_chain

        (tmp_path / "0001-x.md").write_text(
            self._adr("ADR-0001", "Partial Superseded by ADR-0002 (3c portion only)"), encoding="utf-8"
        )
        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", tmp_path)
        errors = check_adr_supersede_chain()
        assert any("ADR-0001" in e and "ADR-0002" in e and "来源 ADR" in e and "未读取到" in e for e in errors), (
            f"悬空来源应报错, got: {errors}"
        )

    def test_adr_supersede_chain_pass_multi_target(self, tmp_path, monkeypatch):
        """一对多合法链（X 同时 supersede Y/Z 且均回指）不因端点存在性校验被误报。"""
        from check_docs_consistency import check_adr_supersede_chain

        (tmp_path / "0001-x.md").write_text(
            self._adr("ADR-0001", "Accepted", "Partial Supersedes: ADR-0002（3c）; ADR-0003"), encoding="utf-8"
        )
        (tmp_path / "0002-y.md").write_text(
            self._adr("ADR-0002", "Partial Superseded by ADR-0001 (3c portion only)"), encoding="utf-8"
        )
        (tmp_path / "0003-z.md").write_text(self._adr("ADR-0003", "Superseded by ADR-0001"), encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", tmp_path)
        errors = check_adr_supersede_chain()
        assert errors == [], f"一对多合法链应放行, got: {errors}"

    def test_adr_supersede_chain_trailing_ref_not_dangling(self, tmp_path, monkeypatch):
        """目标段后的解释性 ADR 引用不参与捕获，故不得产生额外悬空端点报错。"""
        from check_docs_consistency import check_adr_supersede_chain

        (tmp_path / "0001-x.md").write_text(
            self._adr("ADR-0001", "Accepted", "Partial Supersedes: ADR-0002（3c）; 详见 ADR-0009"),
            encoding="utf-8",
        )
        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", tmp_path)
        errors = check_adr_supersede_chain()
        assert len(errors) == 1, f"仅应因 ADR-0002 未读取到报一条错误, got: {errors}"
        assert "ADR-0002" in errors[0]
        assert "ADR-0009" not in errors[0], f"解释性引用不应被当作目标, got: {errors}"

    def test_adr_supersede_chain_unreadable_target_reports(self, tmp_path, monkeypatch):
        """目标 ADR 读取失败（OSError）与缺失同等视为无效端点 → 报错。"""
        from check_docs_consistency import check_adr_supersede_chain

        (tmp_path / "0001-x.md").write_text(self._adr("ADR-0001", "Accepted", "Supersedes: ADR-0002"), encoding="utf-8")
        (tmp_path / "0002-y.md").write_text(self._adr("ADR-0002", "Superseded by ADR-0001"), encoding="utf-8")
        original_read_text = Path.read_text

        def _read_text(path: Path, *args, **kwargs) -> str:
            if path.name == "0002-y.md":
                raise OSError("模拟读取失败")
            return original_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _read_text)
        monkeypatch.setattr("check_docs_consistency.ADR_DOCS_DIR", tmp_path)
        errors = check_adr_supersede_chain()
        assert any("ADR-0001" in e and "ADR-0002" in e and "目标 ADR" in e and "未读取到" in e for e in errors), (
            f"读取失败应视为无效端点并报错, got: {errors}"
        )


class TestPrecommitHookAndWorkflowEnum:
    """F-09：hook / workflow 枚举名称级门禁（数量门禁可被指针式写法绕过）。

    数量校验（check_precommit_hook_count）只认「N 个 pre-commit hook」数字；当文档收敛为
    「hook 数量见配置文件」指针式后该正则不再命中，枚举漂移失去守护。本门禁从配置 id 集合
    与磁盘 workflow 文件出发，按「名称」双向/单向比对，新增/删除 hook 或 workflow 不登记即报错。
    """

    def test_precommit_hook_names_real_repo_passes(self):
        """真实仓库：ci-cd.md 受控枚举与配置本地 hook id 完全一致。"""
        from check_docs_consistency import check_precommit_hook_names

        errors = check_precommit_hook_names()
        assert errors == [], "pre-commit hook 名称一致性失败:\n  " + "\n  ".join(errors)

    def test_precommit_hook_names_detects_missing(self, tmp_path, monkeypatch):
        """配置存在但文档漏枚举 → 无遗漏报错。"""
        from check_docs_consistency import check_precommit_hook_names, _local_hook_ids

        # 真实配置集合中取一个 id，作为临时文档缺失的样本
        missing = sorted(_local_hook_ids())[0]
        fake_doc = "### Pre-commit Hooks\n\n`ruff-check`\n"
        doc = tmp_path / "ci-cd.md"
        doc.write_text(fake_doc, encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CI_CD_PATH", doc)
        errors = check_precommit_hook_names()
        assert any(missing in e and "未在 ci-cd.md 枚举" in e for e in errors), (
            f"应报缺失 hook {missing}, got: {errors}"
        )

    def test_precommit_hook_names_detects_ghost(self, tmp_path, monkeypatch):
        """文档枚举配置不存在的 hook → 幽灵枚举报错。"""
        from check_docs_consistency import check_precommit_hook_names

        doc = tmp_path / "ci-cd.md"
        doc.write_text("### Pre-commit Hooks\n\n`ruff-check` · `ghost-hook`\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.CI_CD_PATH", doc)
        errors = check_precommit_hook_names()
        assert any("ghost-hook" in e and "幽灵枚举" in e for e in errors), f"应报幽灵 hook ghost-hook, got: {errors}"

    def test_workflow_enum_real_repo_passes(self):
        """真实仓库：所有 .github/workflows/*.yml 均已在 ci-cd.md 登记。"""
        from check_docs_consistency import check_workflow_enum

        errors = check_workflow_enum()
        assert errors == [], "workflow 枚举无遗漏失败:\n  " + "\n  ".join(errors)

    def test_workflow_enum_detects_unregistered(self, tmp_path, monkeypatch):
        """workflow 文件存在但文档未登记 → 无遗漏报错。"""
        from check_docs_consistency import check_workflow_enum

        wf_dir = tmp_path / "workflows"
        wf_dir.mkdir()
        (wf_dir / "nightly-probe.yml").write_text("name: probe\n", encoding="utf-8")
        doc = tmp_path / "ci-cd.md"
        doc.write_text("# 无 workflow 引用\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.WORKFLOWS_DIR", wf_dir)
        monkeypatch.setattr("check_docs_consistency.CI_CD_PATH", doc)
        errors = check_workflow_enum()
        assert any("nightly-probe.yml" in e and "未在 ci-cd.md 登记" in e for e in errors), (
            f"应报未登记 workflow, got: {errors}"
        )

    def test_workflow_enum_detects_unregistered_amid_other_yml_refs(self, tmp_path, monkeypatch):
        """文档已引用其他 .yml，但缺目标 workflow → 仍须报未登记（F-09 复核）。

        原实现条件为「文档中存在任意 .yml 引用」，未使用循环变量 wf，只要 ci-cd.md 提及
        任一 `.yml` 即对全部 workflow 放行，实为空操作；本用例覆盖该回归。
        """
        from check_docs_consistency import check_workflow_enum

        wf_dir = tmp_path / "workflows"
        wf_dir.mkdir()
        (wf_dir / "ci_cd.yml").write_text("name: ci\n", encoding="utf-8")
        (wf_dir / "flet-nightly.yml").write_text("name: nightly\n", encoding="utf-8")
        doc = tmp_path / "ci-cd.md"
        doc.write_text("主矩阵见 `.github/workflows/ci_cd.yml`。\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.WORKFLOWS_DIR", wf_dir)
        monkeypatch.setattr("check_docs_consistency.CI_CD_PATH", doc)
        errors = check_workflow_enum()
        assert any("flet-nightly.yml" in e and "未在 ci-cd.md 登记" in e for e in errors), (
            f"已引用其他 .yml 时仍应报未登记的 flet-nightly.yml, got: {errors}"
        )
        assert not any("ci_cd.yml" in e for e in errors), f"已登记的 ci_cd.yml 不应报错, got: {errors}"

    def test_workflow_enum_filename_boundary(self, tmp_path, monkeypatch):
        """文件名按边界匹配：`qtrading-pg-sidecar.yml` 不得视为已登记 `sidecar.yml`。"""
        from check_docs_consistency import check_workflow_enum

        wf_dir = tmp_path / "workflows"
        wf_dir.mkdir()
        (wf_dir / "sidecar.yml").write_text("name: sidecar\n", encoding="utf-8")
        doc = tmp_path / "ci-cd.md"
        doc.write_text("相关产物见 `qtrading-pg-sidecar.yml`。\n", encoding="utf-8")
        monkeypatch.setattr("check_docs_consistency.WORKFLOWS_DIR", wf_dir)
        monkeypatch.setattr("check_docs_consistency.CI_CD_PATH", doc)
        errors = check_workflow_enum()
        assert any("sidecar.yml" in e and "未在 ci-cd.md 登记" in e for e in errors), (
            f"长名不应视为已登记 sidecar.yml, got: {errors}"
        )


class TestDocsWorkflowMergeQueueContract:
    """D18-Q01：docs-ci 的 merge queue 契约。

    `Docs Consistency Check` 是 main 的 required check。仓库启用 merge queue 后，
    merge_group 事件只运行显式声明该触发的 workflow；缺该触发会使队列永远缺 check。
    """

    @staticmethod
    def _load_workflow() -> dict[str, object]:
        """用 BaseLoader 解析：YAML 1.1 会把裸 `on` 键解析成布尔 True，BaseLoader 保持字符串键。"""
        import yaml

        return yaml.load(DOCS_CI_WORKFLOW_PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)

    def test_merge_group_trigger_declared_for_main(self):
        data = self._load_workflow()
        triggers = data["on"]
        assert isinstance(triggers, dict), f"on 触发块应为 mapping, got: {type(triggers)}"
        assert "merge_group" in triggers, f"docs-ci.yml 缺少 merge_group 触发: {triggers}"
        merge_group = triggers["merge_group"]
        assert isinstance(merge_group, dict), f"merge_group 应声明 branches: main, got: {merge_group}"
        assert merge_group.get("branches") == ["main"], f"merge_group 应只针对 main, got: {merge_group}"

    def test_pull_request_trigger_has_no_paths_filter(self):
        data = self._load_workflow()
        triggers = data["on"]
        assert isinstance(triggers, dict), f"on 触发块应为 mapping, got: {type(triggers)}"
        pull_request = triggers["pull_request"]
        assert isinstance(pull_request, dict), f"pull_request 触发块应为 mapping, got: {pull_request}"
        assert "paths" not in pull_request, "paths 未命中时 required check 会永久停在 Pending"

    def test_required_check_job_name_is_stable(self):
        data = self._load_workflow()
        jobs = data["jobs"]
        assert isinstance(jobs, dict), f"jobs 应为 mapping, got: {type(jobs)}"
        names = [job.get("name") for job in jobs.values() if isinstance(job, dict)]
        assert names.count("Docs Consistency Check") == 1, (
            f"required check job name 必须精确为 Docs Consistency Check, got: {names}"
        )

    def test_concurrency_group_has_ref_fallback(self):
        data = self._load_workflow()
        concurrency = data["concurrency"]
        assert isinstance(concurrency, dict), f"concurrency 应为 mapping, got: {type(concurrency)}"
        group = concurrency["group"]
        assert isinstance(group, str), f"concurrency group 应为字符串, got: {group}"
        assert "github.head_ref" in group and "github.ref" in group and "||" in group, (
            f"merge_group 下 github.head_ref 为空，group 必须回落到 github.ref: {group}"
        )

    def test_permissions_are_read_only(self):
        data = self._load_workflow()
        permissions = data["permissions"]
        assert isinstance(permissions, dict), f"permissions 应为 mapping, got: {type(permissions)}"
        assert permissions == {"contents": "read"}, f"permissions 应最小化为 contents: read, got: {permissions}"


class TestRequiredCheckPullRequestEditedTrigger:
    """PR 基线在最后一次 push 之后才改到 main 时，GitHub 只发 edited 事件。

    默认活动类型 opened / synchronize / reopened 均不触发，required check 的聚合 job
    永不生成，PR 永久 BLOCKED（PR #2384 即此形态）。故三个 required check workflow
    必须显式声明 `types` 且包含 `edited`；声明 `types` 会覆盖默认值，须同时保留
    opened / synchronize / reopened。
    """

    REQUIRED_CI_WORKFLOWS = ("ci_cd.yml", "docs-ci.yml", "ci-aux-gate.yml")
    REQUIRED_PR_ACTIONS = ("opened", "synchronize", "reopened", "edited")

    @pytest.mark.parametrize("workflow_name", REQUIRED_CI_WORKFLOWS)
    def test_pull_request_types_include_edited(self, workflow_name: str) -> None:
        import yaml

        path = ROOT / ".github" / "workflows" / workflow_name
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        pull_request = data["on"]["pull_request"]
        assert isinstance(pull_request, dict), f"{workflow_name}: pull_request 触发块应为 mapping, got: {pull_request}"
        types = pull_request.get("types")
        assert types is not None, f"{workflow_name}: 未声明 types 时改基只发 edited，required check 会永久停在 Pending"
        missing = [action for action in self.REQUIRED_PR_ACTIONS if action not in types]
        assert not missing, f"{workflow_name}: types 缺少 {missing}（声明 types 会覆盖默认活动类型）, got: {types}"
