"""``scripts/check_failure_injection_coverage.py`` 的回证（检视 M5-3：激活死守卫）。

正本改为受 Git 跟踪的 ``docs/governance/failure-injection-scenarios.yml`` 后，脚本必须
Fail-Closed（统一指标守护六项契约第 1 条）。本文件覆盖：
- 正例：真实正本 + 真实 ``failure_injection.rs`` 一致（exit 0），以及临时正本最小集；
- 输入类失败：正本缺失、YAML 损坏、version 不支持、缺字段/未知字段/非法 status、
  ``deferred`` 缺 rationale、``deferred`` 声明 rust_test、``implemented`` 缺 rust_test、
  重复 id / 重复 pg_plan 编号 / 同一测试被两条目声明、rust 源缺失（均 exit 2）；
- 漂移类失败：implemented 声明的测试在 Rust 中不存在、Rust 有未登记测试（均 exit 1）；
- 回归：注释 / 字符串 / raw 字符串中的伪 ``fn test_inject_*`` 不得被当作已覆盖（D21-UNIT-005）。

外部输入一律用 ``tmp_path`` 构造，不依赖 ``reviews/pg_plan.md``（该目录被 .gitignore 忽略）。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.meta]

ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT_PATH = ROOT / "scripts" / "check_failure_injection_coverage.py"
REAL_MATRIX_PATH = ROOT / "docs" / "governance" / "failure-injection-scenarios.yml"
REAL_RUST_PATH = ROOT / "sidecars" / "qtrading-pg-sidecar" / "tests" / "failure_injection.rs"


def _subprocess_env() -> dict[str, str]:
    """构造子进程环境，强制 UTF-8 IO 编码（Windows 默认 code page 可能不支持非 ASCII）。"""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    """以子进程调用脚本，捕获 stdout/stderr 与退出码。"""
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_subprocess_env(),
    )


def _write_rust(path: Path, test_names: list[str], *, extra: str = "") -> None:
    """构造 mock failure_injection.rs：每个测试名生成一个真实 ``fn`` 声明。"""
    lines = ["//! 失败注入集成测试（mock）。", "mod common;", "use common::*;", ""]
    for name in test_names:
        lines.extend(["#[test]", f"fn {name}() {{", "    let _ = ();", "}", ""])
    if extra:
        lines.append(extra)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _scenario(
    scenario_id: str,
    *,
    status: str = "implemented",
    rust_test: str | None = None,
    rationale: str | None = None,
    pg_plan_scenario: str | None = None,
) -> str:
    """拼一条场景 YAML（``implemented`` 默认带同名测试，``deferred`` 默认带 rationale）。"""
    lines = [f"  - id: {scenario_id}", f"    title: 场景 {scenario_id}", f"    status: {status}"]
    if pg_plan_scenario is not None:
        lines.append(f'    pg_plan_scenario: "{pg_plan_scenario}"')
    if status == "implemented":
        lines.append(f"    rust_test: {rust_test or f'test_inject_{scenario_id}'}")
    else:
        lines.append(f"    rationale: {rationale or '未实现（mock）'}")
    return "\n".join(lines)


def _write_matrix(
    path: Path,
    scenario_blocks: list[str],
    *,
    rust_source: str = "sidecars/qtrading-pg-sidecar/tests/failure_injection.rs",
) -> None:
    """构造 mock 正本 YAML（顶层 version / rust_source / scenarios）。"""
    header = ["# 失败注入测试矩阵正本（mock）", "version: 1", f"rust_source: {rust_source}"]
    path.write_text("\n".join([*header, "scenarios:", *scenario_blocks, ""]) + "\n", encoding="utf-8")


def _matrix_and_rust(tmp_path: Path, rust_test_names: list[str], blocks: list[str]):
    """构造互相对应的 mock 正本与 Rust 文件，返回脚本参数三元组。"""
    rust_file = tmp_path / "failure_injection.rs"
    matrix_file = tmp_path / "scenarios.yml"
    _write_rust(rust_file, rust_test_names)
    _write_matrix(matrix_file, blocks)
    return str(matrix_file), str(rust_file)


class TestRealRepoConsistency:
    """真实仓库正本与 Rust 集成测试一致（防止正本登记漂移）。"""

    def test_real_matrix_matches_real_rust(self) -> None:
        result = _run()
        assert result.returncode == 0, f"stdout: {result.stdout}\nstderr: {result.stderr}"
        assert "PASS" in result.stdout
        # 摘要必须区分 implemented / deferred 两侧
        assert "implemented  (" in result.stdout
        assert "deferred     (" in result.stdout

    def test_real_matrix_is_git_tracked_and_not_reviews_path(self) -> None:
        assert REAL_MATRIX_PATH.is_file()
        assert REAL_RUST_PATH.is_file()
        text = REAL_MATRIX_PATH.read_text(encoding="utf-8")
        assert "reviews/" not in text
        assert "rust_source: sidecars/qtrading-pg-sidecar/tests/failure_injection.rs" in text


class TestConsistentMatrix:
    """正例：正本条目与 Rust 测试一一对应 → exit 0。"""

    def test_minimal_matrix_passes(self, tmp_path: Path) -> None:
        matrix, rust = _matrix_and_rust(
            tmp_path,
            ["test_inject_03_sidecar_crash_restart"],
            [_scenario("sidecar-crash-restart", rust_test="test_inject_03_sidecar_crash_restart")],
        )
        result = _run("--matrix", matrix, "--rust-path", rust)
        assert result.returncode == 0, f"stdout: {result.stdout}\nstderr: {result.stderr}"
        assert "PASS" in result.stdout

    def test_implemented_and_deferred_can_coexist(self, tmp_path: Path) -> None:
        matrix, rust = _matrix_and_rust(
            tmp_path,
            ["test_inject_03_sidecar_crash_restart"],
            [
                _scenario("sidecar-crash-restart", rust_test="test_inject_03_sidecar_crash_restart"),
                _scenario("data-page-checksum-error", status="deferred", pg_plan_scenario="25"),
            ],
        )
        result = _run("--matrix", matrix, "--rust-path", rust)
        assert result.returncode == 0, f"stdout: {result.stdout}\nstderr: {result.stderr}"

    def test_rust_path_defaults_to_matrix_rust_source(self, tmp_path: Path) -> None:
        """未传 --rust-path 时按正本 rust_source 相对仓库根解析（缺失即 exit 2）。"""
        matrix_file = tmp_path / "scenarios.yml"
        _write_matrix(
            matrix_file,
            [_scenario("sidecar-crash-restart", rust_test="test_inject_03_sidecar_crash_restart")],
            rust_source="does/not/exist/failure_injection.rs",
        )
        result = _run("--matrix", str(matrix_file))
        assert result.returncode == 2
        assert "failure_injection.rs" in result.stderr
        assert "does" in result.stderr


class TestInputFailures:
    """输入/schema 异常必须 Fail-Closed（exit 2），不得静默返回 0。"""

    def test_missing_matrix_is_rejected(self, tmp_path: Path) -> None:
        rust_file = tmp_path / "failure_injection.rs"
        _write_rust(rust_file, [])
        result = _run("--matrix", str(tmp_path / "nope.yml"), "--rust-path", str(rust_file))
        assert result.returncode == 2
        assert "正本不存在" in result.stderr

    def test_corrupt_yaml_is_rejected(self, tmp_path: Path) -> None:
        rust_file = tmp_path / "failure_injection.rs"
        _write_rust(rust_file, [])
        matrix_file = tmp_path / "scenarios.yml"
        matrix_file.write_text("version: 1\nscenarios: [ {id: 'x'\n", encoding="utf-8")
        result = _run("--matrix", str(matrix_file), "--rust-path", str(rust_file))
        assert result.returncode == 2
        assert "YAML 解析失败" in result.stderr

    @pytest.mark.parametrize(
        ("content", "needle"),
        [
            ("scenarios: []\n", "version"),
            (
                "version: 2\nrust_source: a/b.rs\nscenarios:\n  - id: a\n    title: t\n    status: deferred\n"
                "    rationale: r\n",
                "不受支持",
            ),
            ("version: 1\nscenarios:\n  - id: a\n    title: t\n    status: deferred\n", "rust_source"),
            (
                "version: 1\nrust_source: ../escape.rs\nscenarios:\n  - id: a\n    title: t\n    status: deferred\n"
                "    rationale: r\n",
                "相对路径",
            ),
            ("version: 1\nrust_source: a/b.rs\nscenarios: []\n", "非空列表"),
            (
                "version: 1\nrust_source: a/b.rs\nunexpected: 1\nscenarios:\n  - id: a\n    title: t\n"
                "    status: deferred\n    rationale: r\n",
                "未知顶层字段",
            ),
        ],
    )
    def test_top_level_schema_violations_are_rejected(self, tmp_path: Path, content: str, needle: str) -> None:
        rust_file = tmp_path / "failure_injection.rs"
        _write_rust(rust_file, [])
        matrix_file = tmp_path / "scenarios.yml"
        matrix_file.write_text(content, encoding="utf-8")
        result = _run("--matrix", str(matrix_file), "--rust-path", str(rust_file))
        assert result.returncode == 2, f"stdout: {result.stdout}\nstderr: {result.stderr}"
        assert needle in result.stderr, result.stderr

    @pytest.mark.parametrize(
        ("block", "needle"),
        [
            ("  - id: a\n    status: deferred\n    rationale: r", "缺必填字段 `title`"),
            ("  - id: a\n    title: t\n    rationale: r", "缺必填字段 `status`"),
            ("  - id: A_bad\n    title: t\n    status: deferred\n    rationale: r", "kebab-case"),
            ("  - id: a\n    title: t\n    status: done\n    rationale: r", "非法"),
            ("  - id: a\n    title: t\n    status: deferred\n    rationale: r\n    rust_test: x", "不得声明"),
            ("  - id: a\n    title: t\n    status: implemented", "必须声明 `rust_test`"),
            ("  - id: a\n    title: t\n    status: implemented\n    rust_test: ''", "rust_test"),
            ("  - id: a\n    title: t\n    status: implemented\n    rust_test: 1bad-name", "合法的 Rust 函数标识符"),
            ("  - id: a\n    title: t\n    status: deferred\n    rationale: r\n    typo_field: 1", "未知字段"),
            ("  - id: a\n    title: t\n    status: deferred\n    rationale: r\n    source: docs", "source"),
            (
                "  - id: a\n    title: t\n    status: deferred\n    rationale: r\n    pg_plan_scenario: x-1",
                "pg_plan_scenario",
            ),
            ("  - just-a-string", "必须是 mapping"),
        ],
    )
    def test_scenario_schema_violations_are_rejected(self, tmp_path: Path, block: str, needle: str) -> None:
        rust_file = tmp_path / "failure_injection.rs"
        _write_rust(rust_file, [])
        matrix_file = tmp_path / "scenarios.yml"
        _write_matrix(matrix_file, [block])
        result = _run("--matrix", str(matrix_file), "--rust-path", str(rust_file))
        assert result.returncode == 2, f"stdout: {result.stdout}\nstderr: {result.stderr}"
        assert needle in result.stderr, result.stderr

    @pytest.mark.parametrize(
        ("blocks", "needle"),
        [
            (
                [
                    _scenario("dup", rust_test="test_inject_a"),
                    _scenario("dup", rust_test="test_inject_b"),
                ],
                "重复 id",
            ),
            (
                [
                    _scenario("first", rust_test="test_inject_a", pg_plan_scenario="3"),
                    _scenario("second", rust_test="test_inject_b", pg_plan_scenario="3"),
                ],
                "重复声明 pg_plan_scenario",
            ),
            (
                [
                    _scenario("first", rust_test="test_inject_a"),
                    _scenario("second", rust_test="test_inject_a"),
                ],
                "重复声明",
            ),
        ],
    )
    def test_duplicate_declarations_are_rejected(self, tmp_path: Path, blocks: list[str], needle: str) -> None:
        rust_file = tmp_path / "failure_injection.rs"
        _write_rust(rust_file, ["test_inject_a", "test_inject_b"])
        matrix_file = tmp_path / "scenarios.yml"
        _write_matrix(matrix_file, blocks)
        result = _run("--matrix", str(matrix_file), "--rust-path", str(rust_file))
        assert result.returncode == 2, f"stdout: {result.stdout}\nstderr: {result.stderr}"
        assert needle in result.stderr, result.stderr

    def test_missing_rust_source_is_rejected(self, tmp_path: Path) -> None:
        matrix_file = tmp_path / "scenarios.yml"
        _write_matrix(
            matrix_file,
            [_scenario("sidecar-crash-restart", rust_test="test_inject_03_sidecar_crash_restart")],
        )
        result = _run("--matrix", str(matrix_file), "--rust-path", str(tmp_path / "missing.rs"))
        assert result.returncode == 2
        assert "failure_injection" in result.stderr


class TestDriftDetected:
    """正本与 Rust 不一致 → exit 1，且指出具体场景 id / 测试名。"""

    def test_implemented_test_missing_in_rust_is_reported(self, tmp_path: Path) -> None:
        matrix, rust = _matrix_and_rust(
            tmp_path,
            ["test_inject_03_sidecar_crash_restart"],
            [
                _scenario("sidecar-crash-restart", rust_test="test_inject_03_sidecar_crash_restart"),
                _scenario("postgres-crash-restart", rust_test="test_inject_04_postgres_crash_exit_60"),
            ],
        )
        result = _run("--matrix", matrix, "--rust-path", rust)
        assert result.returncode == 1, f"stdout: {result.stdout}\nstderr: {result.stderr}"
        assert "MISSING" in result.stdout
        assert "postgres-crash-restart" in result.stdout
        assert "test_inject_04_postgres_crash_exit_60" in result.stdout

    def test_renamed_rust_test_is_reported_with_scenario_id(self, tmp_path: Path) -> None:
        """Rust 测试改名后正本未同步：必须报出场景 id（可定位），而不是静默通过。"""
        matrix, rust = _matrix_and_rust(
            tmp_path,
            ["test_inject_03_sidecar_crash_restart_v2"],
            [_scenario("sidecar-crash-restart", rust_test="test_inject_03_sidecar_crash_restart")],
        )
        result = _run("--matrix", matrix, "--rust-path", rust)
        assert result.returncode == 1
        assert "sidecar-crash-restart" in result.stdout
        assert "UNREGISTERED" in result.stdout
        assert "test_inject_03_sidecar_crash_restart_v2" in result.stdout

    def test_unregistered_rust_test_is_reported(self, tmp_path: Path) -> None:
        matrix, rust = _matrix_and_rust(
            tmp_path,
            ["test_inject_03_sidecar_crash_restart", "test_inject_99_new"],
            [_scenario("sidecar-crash-restart", rust_test="test_inject_03_sidecar_crash_restart")],
        )
        result = _run("--matrix", matrix, "--rust-path", rust)
        assert result.returncode == 1
        assert "UNREGISTERED" in result.stdout
        assert "test_inject_99_new" in result.stdout


class TestCommentAndStringMasking:
    """回归（D21-UNIT-005）：注释 / 字符串中的伪声明不得被当成已覆盖场景。"""

    def test_line_and_block_comment_pseudo_declarations(self, tmp_path: Path) -> None:
        rust_file = tmp_path / "failure_injection.rs"
        _write_rust(
            rust_file,
            ["test_inject_a"],
            extra=(
                "// fn test_inject_03_disabled_in_line_comment() {}\n"
                "/*\n"
                "fn test_inject_04_disabled_in_block_comment() {}\n"
                "*/\n"
            ),
        )
        matrix_file = tmp_path / "scenarios.yml"
        _write_matrix(
            matrix_file,
            [
                _scenario("a", rust_test="test_inject_a"),
                _scenario("sidecar-crash-restart", rust_test="test_inject_03_disabled_in_line_comment"),
            ],
        )
        result = _run("--matrix", str(matrix_file), "--rust-path", str(rust_file))
        assert result.returncode == 1, f"stdout: {result.stdout}\nstderr: {result.stderr}"
        assert "MISSING" in result.stdout
        assert "sidecar-crash-restart" in result.stdout

    def test_doc_comment_pseudo_declaration(self, tmp_path: Path) -> None:
        rust_file = tmp_path / "failure_injection.rs"
        _write_rust(
            rust_file,
            ["test_inject_a"],
            extra="/// fn test_inject_08_disabled_in_doc_comment() {}\n",
        )
        matrix_file = tmp_path / "scenarios.yml"
        _write_matrix(
            matrix_file,
            [
                _scenario("a", rust_test="test_inject_a"),
                _scenario("windows-parent-crash", rust_test="test_inject_08_disabled_in_doc_comment"),
            ],
        )
        result = _run("--matrix", str(matrix_file), "--rust-path", str(rust_file))
        assert result.returncode == 1
        assert "windows-parent-crash" in result.stdout

    def test_string_and_raw_string_pseudo_declarations(self, tmp_path: Path) -> None:
        rust_file = tmp_path / "failure_injection.rs"
        _write_rust(
            rust_file,
            ["test_inject_a"],
            extra=(
                'const NOT_A_TEST: &str = "fn test_inject_26_disabled_in_string() {}";\n'
                'const NOT_A_TEST_RAW: &str = r#"fn test_inject_27_disabled_in_raw_string() {}"#;\n'
            ),
        )
        matrix_file = tmp_path / "scenarios.yml"
        _write_matrix(
            matrix_file,
            [
                _scenario("a", rust_test="test_inject_a"),
                _scenario("wal-file-lock", rust_test="test_inject_26_disabled_in_string"),
                _scenario("fat32", rust_test="test_inject_27_disabled_in_raw_string"),
            ],
        )
        result = _run("--matrix", str(matrix_file), "--rust-path", str(rust_file))
        assert result.returncode == 1
        assert "wal-file-lock" in result.stdout and "fat32" in result.stdout

    def test_real_declarations_survive_inline_comments_and_char_literal(self, tmp_path: Path) -> None:
        rust_file = tmp_path / "failure_injection.rs"
        _write_rust(
            rust_file,
            ["test_inject_a"],
            extra=(
                "const QUOTE: char = '\"';\n"
                "let r#fn = 1;\n"
                "#[test] // 行内属性注释\n"
                "fn /* 行内块注释 */ test_inject_b_with_inline_comment() {}\n"
                "/* 嵌套 /* 内层 */ 外层注释 */\n"
            ),
        )
        matrix_file = tmp_path / "scenarios.yml"
        _write_matrix(
            matrix_file,
            [
                _scenario("a", rust_test="test_inject_a"),
                _scenario("b", rust_test="test_inject_b_with_inline_comment"),
            ],
        )
        result = _run("--matrix", str(matrix_file), "--rust-path", str(rust_file))
        assert result.returncode == 0, f"stdout: {result.stdout}\nstderr: {result.stderr}"

    def test_crlf_file_with_commented_declaration(self, tmp_path: Path) -> None:
        rust_file = tmp_path / "failure_injection.rs"
        lines = [
            "//! CRLF 换行。",
            "",
            "#[test]",
            "fn test_inject_a() {",
            "}",
            "",
            "// fn test_inject_03_disabled_in_line_comment() {}",
            "",
        ]
        rust_file.write_bytes("\r\n".join(lines).encode("utf-8"))
        matrix_file = tmp_path / "scenarios.yml"
        _write_matrix(
            matrix_file,
            [
                _scenario("a", rust_test="test_inject_a"),
                _scenario("sidecar-crash-restart", rust_test="test_inject_03_disabled_in_line_comment"),
            ],
        )
        result = _run("--matrix", str(matrix_file), "--rust-path", str(rust_file))
        assert result.returncode == 1
        assert "sidecar-crash-restart" in result.stdout
