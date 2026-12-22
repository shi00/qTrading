import sys
import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
import pytest

# Add scripts directory to path
sys.path.append(str(Path(__file__).resolve().parent.parent.parent / "scripts"))
import verify_versions  # type: ignore[import-not-found]  # Resolved dynamically via sys.path

pytestmark = [pytest.mark.unit, pytest.mark.meta]


def setup_test_files(
    tmp_path,
    pyproject_v="0.6.9",
    manifest_v="0.6.9",
    pkg_pyright="1.1.300",
    ci_pyright="1.1.300",
    flet_v="0.86.0",
):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        f'[project]\nversion = "{pyproject_v}"\ndependencies = ["flet=={flet_v}", "flet-desktop=={flet_v}", "flet-charts=={flet_v}", "flet-code-editor=={flet_v}", "flet-datatable2=={flet_v}"]\n\n[project.optional-dependencies]\ndev = ["pyright>={pkg_pyright}", "flet-mcp=={flet_v}"]\n\n[tool.qtrading.sidecar]\nversion = "0.1.0"\nprotocol_version = "v1"\npostgresql_version = "16.14.0"\ncrate_version = "0.21.0"\n',
        encoding="utf-8",
    )

    # sidecar stub 文件：与 pyproject [tool.qtrading.sidecar] 版本一致，供 check_sidecar_version_consistency() 解析
    sidecar_dir = tmp_path / "sidecars" / "qtrading-pg-sidecar"
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    (sidecar_dir / "Cargo.toml").write_text(
        '[package]\nversion = "0.1.0"\n\n[dependencies]\npostgresql_embedded = { version = "=0.21.0" }\n',
        encoding="utf-8",
    )
    sidecar_src = sidecar_dir / "src"
    sidecar_src.mkdir(parents=True, exist_ok=True)
    (sidecar_src / "protocol.rs").write_text(
        'pub const PROTOCOL_VERSION: &str = "v1";\n',
        encoding="utf-8",
    )
    # .cargo/config.toml 为 pyproject PostgreSQL 版本的生成镜像（Check 10）
    cargo_cfg_dir = sidecar_dir / ".cargo"
    cargo_cfg_dir.mkdir(parents=True, exist_ok=True)
    (cargo_cfg_dir / "config.toml").write_text(
        '[env]\nPOSTGRESQL_VERSION = "=16.14.0"\n',
        encoding="utf-8",
    )

    pkg_json = tmp_path / "package.json"
    pkg_json.write_text(f'{{"devDependencies": {{"pyright": "{pkg_pyright}"}}}}', encoding="utf-8")

    ci_workflow = tmp_path / ".github/workflows/ci_cd.yml"
    ci_workflow.parent.mkdir(parents=True, exist_ok=True)
    ci_workflow.write_text(f"uv pip install --system pyright=={ci_pyright}", encoding="utf-8")

    manifest = tmp_path / ".release-please-manifest.json"
    manifest.write_text(f'{{".": "{manifest_v}"}}', encoding="utf-8")

    # Create doc files consistent with pyproject version（SECURITY.md 须含支持策略章节：
    # 版本策略不携带字面量，Check 4 校验章节存在且无版本表回归）
    readme = tmp_path / "README.md"
    readme.write_text(
        "# README\n[![CI](https://github.com/shi00/qTrading)](https://github.com/shi00/qTrading)\n",
        encoding="utf-8",
    )

    contributing = tmp_path / "CONTRIBUTING.md"
    contributing.write_text("# Contributing\n", encoding="utf-8")

    security = tmp_path / "SECURITY.md"
    security.write_text(
        "# Security\n\n## Supported Versions\n\nLatest published minor series receives security fixes.\n",
        encoding="utf-8",
    )

    claude = tmp_path / "CLAUDE.md"
    claude.write_text("# CLAUDE.md\n", encoding="utf-8")

    requirements_dev = tmp_path / "requirements-dev.txt"
    requirements_dev.write_text(f"pyright=={pkg_pyright}\n", encoding="utf-8")

    return (
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    )


def _patch_all_paths(
    pyproject,
    pkg_json,
    ci_workflow,
    manifest,
    readme,
    contributing,
    security,
    claude,
    requirements_dev,
):
    """Helper to patch all path constants used by verify_versions.main()."""
    # sidecar stub 路径从 pyproject.parent 推导，与 setup_test_files 中创建位置一致
    sidecar_dir = pyproject.parent / "sidecars" / "qtrading-pg-sidecar"
    return [
        patch("verify_versions.PYPROJECT_PATH", pyproject),
        patch("verify_versions.PACKAGE_JSON_PATH", pkg_json),
        patch("verify_versions.CI_WORKFLOW_PATH", ci_workflow),
        patch("verify_versions.RELEASE_MANIFEST_PATH", manifest),
        patch("verify_versions.README_PATH", readme),
        patch("verify_versions.CONTRIBUTING_PATH", contributing),
        patch("verify_versions.SECURITY_PATH", security),
        patch("verify_versions.CLAUDE_PATH", claude),
        patch("verify_versions.REQUIREMENTS_DEV_PATH", requirements_dev),
        patch("verify_versions.SIDECAR_CARGO_PATH", sidecar_dir / "Cargo.toml"),
        patch("verify_versions.SIDECAR_PROTOCOL_PATH", sidecar_dir / "src" / "protocol.rs"),
        patch("verify_versions.CARGO_CONFIG_PATH", sidecar_dir / ".cargo" / "config.toml"),
    ]


def test_verify_versions_fix(tmp_path):
    (
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    ) = setup_test_files(tmp_path, manifest_v="0.6.8")

    # Mock all paths and argv
    patches = _patch_all_paths(
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(patch("sys.argv", ["verify_versions.py", "--fix"]))
        with pytest.raises(SystemExit) as exc_info:
            verify_versions.main()

    # Must exit with code 1 after fixing files to alert Pre-commit
    assert exc_info.value.code == 1

    # Verify manifest was updated
    with open(manifest, encoding="utf-8") as f:
        data = json.load(f)
    assert data["."] == "0.6.9"


def test_update_release_manifest_version_failure(tmp_path):
    manifest = tmp_path / ".release-please-manifest.json"
    manifest.write_text("{}", encoding="utf-8")  # missing "." key
    with (
        patch("verify_versions.RELEASE_MANIFEST_PATH", manifest),
        pytest.raises(ValueError) as exc_info,
    ):
        verify_versions.update_release_manifest_version("0.6.9")
    assert "Invalid manifest structure" in str(exc_info.value)


def test_get_ci_pyright_version_failure(tmp_path):
    ci_workflow = tmp_path / "ci_cd.yml"
    ci_workflow.write_text("wrong content without pyright version", encoding="utf-8")
    with (
        patch("verify_versions.CI_WORKFLOW_PATH", ci_workflow),
        pytest.raises(ValueError) as exc_info,
    ):
        verify_versions.get_ci_pyright_version()
    assert "Could not find pyright version" in str(exc_info.value)


def test_verify_versions_all_consistent(tmp_path):
    (
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    ) = setup_test_files(tmp_path)
    patches = _patch_all_paths(
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    )
    # Test without --fix (exit 0, no exceptions)
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(patch("sys.argv", ["verify_versions.py"]))
        verify_versions.main()

    # Test with --fix (exit 0, no exceptions)
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(patch("sys.argv", ["verify_versions.py", "--fix"]))
        verify_versions.main()

    # Verify manifest was not modified
    with open(manifest, encoding="utf-8") as f:
        data = json.load(f)
    assert data["."] == "0.6.9"


def test_verify_versions_no_fix_mismatch(tmp_path):
    (
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    ) = setup_test_files(tmp_path, pyproject_v="0.6.9", manifest_v="0.6.8")
    patches = _patch_all_paths(
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(patch("sys.argv", ["verify_versions.py"]))
        with pytest.raises(SystemExit) as exc_info:
            verify_versions.main()
    assert exc_info.value.code == 1
    # Verify manifest was NOT fixed
    with open(manifest, encoding="utf-8") as f:
        data = json.load(f)
    assert data["."] == "0.6.8"


def test_verify_versions_manifest_mismatch_only(tmp_path):
    (
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    ) = setup_test_files(tmp_path, pyproject_v="0.6.9", manifest_v="0.6.8")
    patches = _patch_all_paths(
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(patch("sys.argv", ["verify_versions.py", "--fix"]))
        with pytest.raises(SystemExit) as exc_info:
            verify_versions.main()
    assert exc_info.value.code == 1
    # manifest is fixed
    with open(manifest, encoding="utf-8") as f:
        data = json.load(f)
    assert data["."] == "0.6.9"


def test_verify_versions_pyright_mismatch(tmp_path):
    (
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    ) = setup_test_files(tmp_path, pkg_pyright="1.1.300", ci_pyright="1.1.301")
    patches = _patch_all_paths(
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(patch("sys.argv", ["verify_versions.py"]))
        with pytest.raises(SystemExit) as exc_info:
            verify_versions.main()
    assert exc_info.value.code == 1


def test_verify_versions_flet_mismatch(tmp_path):
    """Check 7: flet 五包版本不一致应报错。"""
    (
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    ) = setup_test_files(tmp_path)
    # Overwrite pyproject with mismatched flet versions
    pyproject.write_text(
        '[project]\nversion = "0.6.9"\ndependencies = ["flet==0.86.0", "flet-desktop==0.86.0", "flet-charts==0.85.3", "flet-code-editor==0.86.0", "flet-datatable2==0.86.0"]\n\n[project.optional-dependencies]\ndev = ["pyright>=1.1.300", "flet-mcp==0.86.0"]\n',
        encoding="utf-8",
    )
    patches = _patch_all_paths(
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(patch("sys.argv", ["verify_versions.py"]))
        with pytest.raises(SystemExit) as exc_info:
            verify_versions.main()
    assert exc_info.value.code == 1


def test_verify_versions_flet_missing(tmp_path):
    """Check 7: flet 四包缺失应报错。"""
    (
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    ) = setup_test_files(tmp_path)
    # Overwrite pyproject without flet packages
    pyproject.write_text(
        '[project]\nversion = "0.6.9"\ndependencies = ["polars==1.0.0"]\n\n[project.optional-dependencies]\ndev = ["pyright>=1.1.300"]\n',
        encoding="utf-8",
    )
    patches = _patch_all_paths(
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(patch("sys.argv", ["verify_versions.py"]))
        with pytest.raises(SystemExit) as exc_info:
            verify_versions.main()
    assert exc_info.value.code == 1


def test_main_initial_read_failure(tmp_path):
    (
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    ) = setup_test_files(tmp_path)
    # Make one file missing to trigger OSError in main()
    missing_pyproject = tmp_path / "non_existent_pyproject.toml"
    patches = _patch_all_paths(
        missing_pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(patch("sys.argv", ["verify_versions.py"]))
        with pytest.raises(SystemExit) as exc_info:
            verify_versions.main()
    assert exc_info.value.code == 1


def test_main_manifest_fix_failure(tmp_path):
    (
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    ) = setup_test_files(tmp_path, manifest_v="0.6.8")
    patches = _patch_all_paths(
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "verify_versions.update_release_manifest_version",
                side_effect=ValueError("Mocked update failure"),
            )
        )
        stack.enter_context(patch("sys.argv", ["verify_versions.py", "--fix"]))
        with pytest.raises(SystemExit) as exc_info:
            verify_versions.main()
    assert exc_info.value.code == 1


# ============================================================================
# DoctorJson schema cross-check tests (P3-VerifyVersions-DoctorSchema)
# ============================================================================

# 正例 mock: 必需镜像字段在两个集合中一致（允许忽略表之外的 Rust 字段不出现）
_MOCK_RUST_CONSISTENT = """\
struct Issue {
    code: &'static str,
    message: String,
}

struct DoctorJson {
    schema: &'static str,
    data_dir: String,
    initialized: bool,
    pg_version: Option<u32>,
    bundled_pg_major: Option<u32>,
    version_match: bool,
    critical_files_missing: Vec<String>,
    install_dir_complete: bool,
    missing_tools: Vec<String>,
    lock_held: bool,
    postgres_alive: bool,
    port: Option<u16>,
    state_file: &'static str,
    runtime_status: Option<String>,
    last_start_error: Option<String>,
    issues: Vec<Issue>,
    restore_residuals: Vec<String>,
    dump_partials: Vec<String>,
}
"""

_MOCK_PYTHON_CONSISTENT = """\
from dataclasses import dataclass, field

@dataclass(frozen=True, slots=True)
class DoctorResult:
    schema: str
    data_dir: str
    initialized: bool
    pg_version: int | None = None
    bundled_pg_major: int | None = None
    version_match: bool = False
    critical_files_missing: list[str] = field(default_factory=list)
    install_dir_complete: bool = False
    missing_tools: list[str] = field(default_factory=list)
    lock_held: bool = False
    postgres_alive: bool = False
    port: int | None = None
    state_file: str = "unknown"
    runtime_status: str | None = None
    last_start_error: str | None = None
    issues: list[dict[str, str]] = field(default_factory=list)
    restore_residuals: list[str] = field(default_factory=list)
    dump_partials: list[str] = field(default_factory=list)
"""

# 反例 mock 1: Rust 多一个未登记字段(new_rust_only_field)，Python 未同步
_MOCK_RUST_EXTRA = _MOCK_RUST_CONSISTENT.replace(
    "    issues: Vec<Issue>,\n",
    "    issues: Vec<Issue>,\n    new_rust_only_field: String,\n",
)

# 反例 mock 2: Python 多一个字段(new_python_only_field)，Rust 未同步
_MOCK_PYTHON_EXTRA = _MOCK_PYTHON_CONSISTENT.replace(
    "    dump_partials: list[str] = field(default_factory=list)\n",
    '    dump_partials: list[str] = field(default_factory=list)\n    new_python_only_field: str = ""\n',
)

# 正例 mock 3: Rust-only 字段已在允许忽略表中登记（postmaster_pid 为纯信息性字段）
_MOCK_RUST_ALLOWED_ONLY = _MOCK_RUST_CONSISTENT.replace(
    "    issues: Vec<Issue>,\n",
    "    issues: Vec<Issue>,\n    postmaster_pid: Option<u32>,\n",
)

# 反例 mock 4/5: 必需镜像字段 issues 在任一集合中缺失
_MOCK_RUST_MISSING_ISSUES = _MOCK_RUST_CONSISTENT.replace("    issues: Vec<Issue>,\n", "")
_MOCK_PYTHON_MISSING_ISSUES = _MOCK_PYTHON_CONSISTENT.replace(
    "    issues: list[dict[str, str]] = field(default_factory=list)\n",
    "",
)


def test_doctor_schema_consistent(tmp_path):
    """DoD ②: 必需镜像字段一致 + 无未登记 Rust 字段时脚本通过(exit 0)."""
    import check_doctor_schema  # type: ignore[import-not-found]  # scripts/ via sys.path

    rust_file = tmp_path / "maint.rs"
    rust_file.write_text(_MOCK_RUST_CONSISTENT, encoding="utf-8")
    python_file = tmp_path / "service.py"
    python_file.write_text(_MOCK_PYTHON_CONSISTENT, encoding="utf-8")

    errors = check_doctor_schema.check_doctor_schema_consistency(rust_path=rust_file, python_path=python_file)
    assert errors == []

    # main() 应不抛 SystemExit(隐式 exit 0)
    with (
        patch("check_doctor_schema.RUST_MAINT_PATH", rust_file),
        patch("check_doctor_schema.PYTHON_SERVICE_PATH", python_file),
    ):
        check_doctor_schema.main()


def test_doctor_schema_rust_extra(tmp_path):
    """DoD ③: Rust 新增未登记字段时 fail(exit 非 0)，不得静默忽略新增诊断字段."""
    import check_doctor_schema  # type: ignore[import-not-found]  # scripts/ via sys.path

    rust_file = tmp_path / "maint.rs"
    rust_file.write_text(_MOCK_RUST_EXTRA, encoding="utf-8")
    python_file = tmp_path / "service.py"
    python_file.write_text(_MOCK_PYTHON_CONSISTENT, encoding="utf-8")

    errors = check_doctor_schema.check_doctor_schema_consistency(rust_path=rust_file, python_path=python_file)
    assert len(errors) > 0
    joined = "\n".join(errors)
    assert "new_rust_only_field" in joined
    assert "unregistered" in joined

    with (
        patch("check_doctor_schema.RUST_MAINT_PATH", rust_file),
        patch("check_doctor_schema.PYTHON_SERVICE_PATH", python_file),
    ):
        with pytest.raises(SystemExit) as exc_info:
            check_doctor_schema.main()
        assert exc_info.value.code != 0


def test_doctor_schema_python_extra(tmp_path):
    """DoD ④: Python 新增字段 Rust 未同步时 fail(exit 非 0)并报告冗余字段."""
    import check_doctor_schema  # type: ignore[import-not-found]  # scripts/ via sys.path

    rust_file = tmp_path / "maint.rs"
    rust_file.write_text(_MOCK_RUST_CONSISTENT, encoding="utf-8")
    python_file = tmp_path / "service.py"
    python_file.write_text(_MOCK_PYTHON_EXTRA, encoding="utf-8")

    errors = check_doctor_schema.check_doctor_schema_consistency(rust_path=rust_file, python_path=python_file)
    assert len(errors) > 0
    joined = "\n".join(errors)
    assert "new_python_only_field" in joined

    with (
        patch("check_doctor_schema.RUST_MAINT_PATH", rust_file),
        patch("check_doctor_schema.PYTHON_SERVICE_PATH", python_file),
    ):
        with pytest.raises(SystemExit) as exc_info:
            check_doctor_schema.main()
        assert exc_info.value.code != 0


def test_doctor_schema_allowlisted_rust_only_passes(tmp_path):
    """D16-Q01: 已显式登记（允许忽略表）的 Rust-only 字段不阻断。"""
    import check_doctor_schema  # type: ignore[import-not-found]  # scripts/ via sys.path

    rust_file = tmp_path / "maint.rs"
    rust_file.write_text(_MOCK_RUST_ALLOWED_ONLY, encoding="utf-8")
    python_file = tmp_path / "service.py"
    python_file.write_text(_MOCK_PYTHON_CONSISTENT, encoding="utf-8")

    errors = check_doctor_schema.check_doctor_schema_consistency(rust_path=rust_file, python_path=python_file)
    assert errors == []


def test_doctor_schema_missing_required_in_python(tmp_path):
    """D16-Q01: Python DTO 缺少必需镜像字段（issues 故障渠道）时失败。"""
    import check_doctor_schema  # type: ignore[import-not-found]  # scripts/ via sys.path

    rust_file = tmp_path / "maint.rs"
    rust_file.write_text(_MOCK_RUST_CONSISTENT, encoding="utf-8")
    python_file = tmp_path / "service.py"
    python_file.write_text(_MOCK_PYTHON_MISSING_ISSUES, encoding="utf-8")

    errors = check_doctor_schema.check_doctor_schema_consistency(rust_path=rust_file, python_path=python_file)
    joined = "\n".join(errors)
    assert "missing in Python" in joined
    assert "issues" in joined


def test_doctor_schema_missing_required_in_rust(tmp_path):
    """D16-Q01: Rust 缺少必需镜像字段（issues 故障渠道）时失败。"""
    import check_doctor_schema  # type: ignore[import-not-found]  # scripts/ via sys.path

    rust_file = tmp_path / "maint.rs"
    rust_file.write_text(_MOCK_RUST_MISSING_ISSUES, encoding="utf-8")
    python_file = tmp_path / "service.py"
    python_file.write_text(_MOCK_PYTHON_CONSISTENT, encoding="utf-8")

    errors = check_doctor_schema.check_doctor_schema_consistency(rust_path=rust_file, python_path=python_file)
    joined = "\n".join(errors)
    assert "missing in Rust" in joined
    assert "issues" in joined


def test_doctor_schema_ignored_field_issue_code_must_still_emit(tmp_path):
    """D16-Q01: 允许忽略字段声明的 issue code 从 Rust 源码消失时失败（不弱化故障诊断）。"""
    import check_doctor_schema  # type: ignore[import-not-found]  # scripts/ via sys.path

    rust_file = tmp_path / "maint.rs"
    rust_file.write_text(_MOCK_RUST_ALLOWED_ONLY, encoding="utf-8")
    python_file = tmp_path / "service.py"
    python_file.write_text(_MOCK_PYTHON_CONSISTENT, encoding="utf-8")

    spec = check_doctor_schema.IgnoredRustField("test only", ("removed_issue_code",))
    with patch.dict(check_doctor_schema.ALLOWED_RUST_ONLY_FIELDS, {"postmaster_pid": spec}, clear=True):
        errors = check_doctor_schema.check_doctor_schema_consistency(
            rust_path=rust_file,
            python_path=python_file,
        )

    joined = "\n".join(errors)
    assert "removed_issue_code" in joined
    assert "not emitted" in joined


def test_doctor_schema_real_sources_consistent():
    """D16-Q01: 仓库真实 Rust/Python 源必须通过字段契约（防止脚本与实源漂移）。"""
    import check_doctor_schema  # type: ignore[import-not-found]  # scripts/ via sys.path

    errors = check_doctor_schema.check_doctor_schema_consistency()
    assert errors == []


def test_check_repo_url_consistency_fail_closed_on_missing_doc(tmp_path):
    """§5.1/F17：README/CONTRIBUTING/SECURITY 任一缺失必须报错，不得静默跳过。"""
    readme = tmp_path / "README.md"
    readme.write_text("# README\n", encoding="utf-8")
    with (
        patch("verify_versions.README_PATH", readme),
        patch("verify_versions.CONTRIBUTING_PATH", tmp_path / "CONTRIBUTING.md"),
        patch("verify_versions.SECURITY_PATH", tmp_path / "SECURITY.md"),
    ):
        errors = verify_versions.check_repo_url_consistency()

    joined = "\n".join(errors)
    assert "CONTRIBUTING.md" in joined
    assert "SECURITY.md" in joined
    assert "fail-closed" in joined


def test_check_security_policy_accepts_policy_text(tmp_path):
    """允许例：仅声明章节与策略，不携带版本字面量。"""
    security = tmp_path / "SECURITY.md"
    security.write_text(
        "# Security Policy\n\n## Supported Versions\n\nLatest published minor series receives security fixes.\n",
        encoding="utf-8",
    )
    with patch("verify_versions.SECURITY_PATH", security):
        assert verify_versions.check_security_policy() == []


@pytest.mark.parametrize(
    "row",
    [
        "| 0.12.x | :white_check_mark: |",
        "| < 0.12 | :x: |",
        "| 0.12.0 | :white_check_mark: |",
        "| v0.13.0 | :white_check_mark: |",
        "| `0.12.x` | :white_check_mark: |",
        "| **0.12.x** | :white_check_mark: |",
        "| 0.12.x (latest) | :white_check_mark: |",
        "0.12.x | :white_check_mark: |",
        "| 0.12.3-rc.1 | :white_check_mark: |",
    ],
)
def test_check_security_policy_rejects_version_table_rows(tmp_path, row):
    """旧反例：精确 / 通配 / 带 v 前缀 / 装饰 / 省略前导竖线 / 预发布均不得重新引入。"""
    security = tmp_path / "SECURITY.md"
    security.write_text(
        f"## Supported Versions\n\n| Version | Supported |\n|---|---|\n{row}\n",
        encoding="utf-8",
    )
    with patch("verify_versions.SECURITY_PATH", security):
        errors = verify_versions.check_security_policy()

    assert len(errors) == 1
    assert "版本字面量" in errors[0]


def test_check_security_policy_requires_supported_versions_section(tmp_path):
    """章节被整节删除时显式失败，不以「文件存在」装通过。"""
    security = tmp_path / "SECURITY.md"
    security.write_text("# Security Policy\n", encoding="utf-8")
    with patch("verify_versions.SECURITY_PATH", security):
        errors = verify_versions.check_security_policy()

    assert len(errors) == 1
    assert "Supported Versions" in errors[0]


def test_check_security_policy_fail_closed_on_missing_doc(tmp_path):
    """§5.1/F17：SECURITY.md 缺失必须报错，不得静默返回空列表。"""
    with patch("verify_versions.SECURITY_PATH", tmp_path / "SECURITY.md"):
        errors = verify_versions.check_security_policy()

    assert len(errors) == 1
    assert "fail-closed" in errors[0]


# ============================================================================
# D22-001: 发行 tag 数值门（verify_versions.py --release-tag）
# ============================================================================


def _write_version_files(tmp_path, pyproject_v: str, manifest_v: str):
    """只写产品正本两文件：--release-tag 独立模式不应读取其他路径。"""
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(f'[project]\nversion = "{pyproject_v}"\n', encoding="utf-8")
    manifest = tmp_path / ".release-please-manifest.json"
    manifest.write_text(json.dumps({".": manifest_v}), encoding="utf-8")
    return pyproject, manifest


@pytest.mark.parametrize("tag", ["v0.11.7", "v1.0.0", "v0.0.0"])
def test_check_release_tag_version_accepts_matching_tags(tmp_path, tag):
    """轻量 / annotated tag 的差异只在远端 ref 对象类型，数值门只看 tag 字符串本身。"""
    pyproject, manifest = _write_version_files(tmp_path, tag[1:], tag[1:])
    with (
        patch("verify_versions.PYPROJECT_PATH", pyproject),
        patch("verify_versions.RELEASE_MANIFEST_PATH", manifest),
    ):
        assert verify_versions.check_release_tag_version(tag) == []


def test_check_release_tag_version_rejects_numeric_mismatch(tmp_path):
    """0.11.7 的提交上推 v0.11.8：数值不符必须同时报 pyproject 与 manifest。"""
    pyproject, manifest = _write_version_files(tmp_path, "0.11.7", "0.11.7")
    with (
        patch("verify_versions.PYPROJECT_PATH", pyproject),
        patch("verify_versions.RELEASE_MANIFEST_PATH", manifest),
    ):
        errors = verify_versions.check_release_tag_version("v0.11.8")

    joined = "\n".join(errors)
    assert "0.11.8" in joined
    assert "pyproject.toml" in joined
    assert ".release-please-manifest.json" in joined


def test_check_release_tag_version_rejects_manifest_mismatch(tmp_path):
    """tag 与 pyproject 相符但 manifest 不同值：照样失败（正本两处不得漂移）。"""
    pyproject, manifest = _write_version_files(tmp_path, "0.11.7", "0.11.8")
    with (
        patch("verify_versions.PYPROJECT_PATH", pyproject),
        patch("verify_versions.RELEASE_MANIFEST_PATH", manifest),
    ):
        errors = verify_versions.check_release_tag_version("v0.11.7")

    assert len(errors) == 1
    assert "manifest" in errors[0]


@pytest.mark.parametrize(
    "tag",
    ["0.11.7", "v0.11", "v0.11.7.1", "v0.11.7-rc.1", "v0.11.7+build.5", "v01.11.7", "release-v0.11.7", ""],
)
def test_check_release_tag_version_rejects_unsupported_forms(tmp_path, tag):
    """严格受支持 semver：缺 v 前缀 / 前导零 / 预发布 / 构建元数据一律拒绝。"""
    pyproject, manifest = _write_version_files(tmp_path, "0.11.7", "0.11.7")
    with (
        patch("verify_versions.PYPROJECT_PATH", pyproject),
        patch("verify_versions.RELEASE_MANIFEST_PATH", manifest),
    ):
        errors = verify_versions.check_release_tag_version(tag)

    assert len(errors) == 1
    assert "not a supported form" in errors[0]


def test_check_release_tag_version_reports_unreadable_product_version(tmp_path):
    """产品正本缺失时报错而非抛栈，保持门禁 fail-closed。"""
    manifest = tmp_path / ".release-please-manifest.json"
    manifest.write_text(json.dumps({".": "0.11.7"}), encoding="utf-8")
    with (
        patch("verify_versions.PYPROJECT_PATH", tmp_path / "missing.toml"),
        patch("verify_versions.RELEASE_MANIFEST_PATH", manifest),
    ):
        errors = verify_versions.check_release_tag_version("v0.11.7")

    assert len(errors) == 1
    assert "failed to read product version" in errors[0]


def test_main_release_tag_mode_is_standard_library_only(tmp_path):
    """--release-tag 是独立模式：不读取其他路径（发行 job 只有标准库，无 docs 依赖）。"""
    pyproject, manifest = _write_version_files(tmp_path, "0.11.7", "0.11.7")
    missing = tmp_path / "missing"
    unrelated_paths = (
        "PACKAGE_JSON_PATH",
        "CI_WORKFLOW_PATH",
        "README_PATH",
        "CONTRIBUTING_PATH",
        "SECURITY_PATH",
        "CLAUDE_PATH",
        "REQUIREMENTS_DEV_PATH",
        "SIDECAR_CARGO_PATH",
        "SIDECAR_PROTOCOL_PATH",
    )
    with ExitStack() as stack:
        stack.enter_context(patch("verify_versions.PYPROJECT_PATH", pyproject))
        stack.enter_context(patch("verify_versions.RELEASE_MANIFEST_PATH", manifest))
        for name in unrelated_paths:
            stack.enter_context(patch(f"verify_versions.{name}", missing))
        stack.enter_context(patch("sys.argv", ["verify_versions.py", "--release-tag", "v0.11.7"]))
        verify_versions.main()  # 不抛 SystemExit


def test_main_release_tag_mismatch_exits_nonzero(tmp_path):
    """数值不符必须在编译 / Release 创建前以非零退出。"""
    pyproject, manifest = _write_version_files(tmp_path, "0.11.7", "0.11.7")
    with (
        patch("verify_versions.PYPROJECT_PATH", pyproject),
        patch("verify_versions.RELEASE_MANIFEST_PATH", manifest),
        patch("sys.argv", ["verify_versions.py", "--release-tag", "v0.11.8"]),
        pytest.raises(SystemExit) as exc_info,
    ):
        verify_versions.main()

    assert exc_info.value.code == 1


def test_main_release_tag_requires_value():
    """缺参数值属于用法错误（退出码 2），不得静默跳过门禁。"""
    with (
        patch("sys.argv", ["verify_versions.py", "--release-tag"]),
        pytest.raises(SystemExit) as exc_info,
    ):
        verify_versions.main()

    assert exc_info.value.code == 2


def test_main_release_tag_rejects_fix_combination():
    """--fix 会改写 manifest，与只读数值门语义冲突，须显式拒绝。"""
    with (
        patch("sys.argv", ["verify_versions.py", "--release-tag", "v0.11.7", "--fix"]),
        pytest.raises(SystemExit) as exc_info,
    ):
        verify_versions.main()

    assert exc_info.value.code == 2


# ============================================================================
# docs_markdown 委托契约（D5 回归守护）
# ============================================================================


def test_docs_markdown_module_attribute_preserved():
    """模块级 docs_markdown 属性必须保留：tests/docs 依赖它 monkeypatch 证明唯一解析。"""
    loaded = verify_versions._load_docs_markdown()
    assert loaded is verify_versions.docs_markdown
    assert loaded.__name__ == "docs_markdown"


def test_release_tag_mode_works_without_docs_markdown(tmp_path):
    """发行门禁环境无 docs 依赖（docs_markdown=None）时 --release-tag 仍须通过。"""
    pyproject, manifest = _write_version_files(tmp_path, "0.11.7", "0.11.7")
    with (
        patch("verify_versions.docs_markdown", None),
        patch("verify_versions.PYPROJECT_PATH", pyproject),
        patch("verify_versions.RELEASE_MANIFEST_PATH", manifest),
        patch("sys.argv", ["verify_versions.py", "--release-tag", "v0.11.7"]),
    ):
        verify_versions.main()  # 不抛 SystemExit


def test_document_checks_fail_closed_without_docs_markdown(tmp_path):
    """真正执行文档检查而依赖缺失时必须显式失败，不得静默跳过装通过（F17/F22）。"""
    readme = tmp_path / "README.md"
    readme.write_text("# 标题\n\n[中文文档]()\n", encoding="utf-8")
    with (
        patch("verify_versions.docs_markdown", None),
        patch("verify_versions.README_PATH", readme),
        pytest.raises(SystemExit) as exc_info,
    ):
        verify_versions.check_empty_markdown_links()

    assert "docs_markdown" in str(exc_info.value)


class TestPostgresqlSingleSource:
    """Check 10：PostgreSQL 版本单一权威（pyproject → cargo config / CI / 文档）。"""

    _PYPROJECT = (
        '[project]\nname = "AStockScreener"\nversion = "0.9.0"\n\n'
        '[tool.qtrading.sidecar]\nversion = "0.1.0"\nprotocol_version = "v1"\n'
        'postgresql_version = "16.16.0"\ncrate_version = "0.21.0"\n'
    )

    def _setup(self, tmp_path, monkeypatch):
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(self._PYPROJECT, encoding="utf-8")
        monkeypatch.setattr("verify_versions.PYPROJECT_PATH", pyproject)

    @staticmethod
    def _cargo(tmp_path, raw_value: str):
        cfg = tmp_path / ".cargo" / "config.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(f'[env]\nPOSTGRESQL_VERSION = "{raw_value}"\n', encoding="utf-8")
        return cfg

    def _run(
        self,
        tmp_path,
        monkeypatch,
        *,
        cargo_value="=16.16.0",
        ci_text="        image: postgres:16\n",
        doc_text="PostgreSQL 16+\n",
    ):
        self._setup(tmp_path, monkeypatch)
        cargo = self._cargo(tmp_path, cargo_value)
        ci = tmp_path / "ci_cd.yml"
        ci.write_text(ci_text, encoding="utf-8")
        doc = tmp_path / "README.md"
        doc.write_text(doc_text, encoding="utf-8")
        return verify_versions.check_postgresql_single_source(
            cargo_config_path=cargo,
            ci_workflow_paths=(ci,),
            doc_paths=(doc,),
        )

    def test_in_sync_no_errors(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch) == []

    def test_cargo_mirror_mismatch(self, tmp_path, monkeypatch):
        errors = self._run(tmp_path, monkeypatch, cargo_value="=16.15.0")
        assert any("POSTGRESQL_VERSION '16.15.0'" in e and "16.16.0" in e for e in errors)

    def test_cargo_config_missing_fails_closed(self, tmp_path, monkeypatch):
        self._setup(tmp_path, monkeypatch)
        ci = tmp_path / "ci_cd.yml"
        ci.write_text("        image: postgres:16\n", encoding="utf-8")
        errors = verify_versions.check_postgresql_single_source(
            cargo_config_path=tmp_path / "absent" / "config.toml",
            ci_workflow_paths=(ci,),
            doc_paths=(),
        )
        assert any("无法读取 .cargo/config.toml" in e for e in errors)

    def test_ci_exact_patch_tag_rejected(self, tmp_path, monkeypatch):
        errors = self._run(tmp_path, monkeypatch, ci_text="        image: postgres:16.16\n")
        assert any("应浮动次版本（postgres:16）" in e for e in errors)

    def test_ci_major_mismatch_rejected(self, tmp_path, monkeypatch):
        errors = self._run(tmp_path, monkeypatch, ci_text="        image: postgres:17\n")
        assert any("应浮动次版本（postgres:16）" in e for e in errors)

    def test_doc_patch_literal_rejected(self, tmp_path, monkeypatch):
        errors = self._run(tmp_path, monkeypatch, doc_text="PostgreSQL 16.16.0+ required\n")
        assert any("补丁版本字面量" in e for e in errors)

    def test_sync_rewrites_and_is_idempotent(self, tmp_path):
        cfg = self._cargo(tmp_path, "=16.15.0")
        assert verify_versions.sync_cargo_config_pg_version("16.16.0", cfg) is True
        assert 'POSTGRESQL_VERSION = "=16.16.0"' in cfg.read_text(encoding="utf-8")
        assert verify_versions.sync_cargo_config_pg_version("16.16.0", cfg) is False

    def test_sync_missing_line_raises(self, tmp_path):
        cfg = tmp_path / "config.toml"
        cfg.write_text("[env]\n", encoding="utf-8")
        with pytest.raises(ValueError, match="未找到 POSTGRESQL_VERSION"):
            verify_versions.sync_cargo_config_pg_version("16.16.0", cfg)

    def test_get_cargo_config_pg_version_strips_pin(self, tmp_path):
        cfg = self._cargo(tmp_path, "=16.16.0")
        assert verify_versions.get_cargo_config_pg_version(cfg) == "16.16.0"


# ---------------------------------------------------------------------------
# Check 11（--check-installed）：本机已安装版本 vs pyproject.toml `==` 精确锁定
# 解析/比对委托 scripts/check_env_pins.py；此处验证 verify_versions 的开关接线与退出码。
# ---------------------------------------------------------------------------
_FLET_PIN = "0.86.0"


def _run_check_installed(tmp_path, capsys, installed: dict[str, str]) -> tuple[int, str, str]:
    """以 `--check-installed` 运行 main()，用注入的已安装版本表替代真实 site-packages。

    返回 ``(退出码, stdout, stderr)``；未触发 ``SystemExit`` 时退出码为 0。
    """
    (
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    ) = setup_test_files(tmp_path)
    patches = _patch_all_paths(
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    )
    exit_code = 0
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(patch("sys.argv", ["verify_versions.py", "--check-installed"]))
        stack.enter_context(patch("check_env_pins.installed_version", installed.get))
        try:
            verify_versions.main()
        except SystemExit as exc:
            exit_code = int(exc.code or 0)
    captured = capsys.readouterr()
    return exit_code, captured.out, captured.err


def _installed_table(datatable2: str = _FLET_PIN) -> dict[str, str]:
    return {
        "flet": _FLET_PIN,
        "flet-desktop": _FLET_PIN,
        "flet-charts": _FLET_PIN,
        "flet-code-editor": _FLET_PIN,
        "flet-datatable2": datatable2,
    }


def test_verify_versions_check_installed_passes_when_matching(tmp_path, capsys):
    """全部锁定项与注入版本一致时不阻断，且摘要显式声明该检查已执行。"""
    exit_code, out, err = _run_check_installed(tmp_path, capsys, _installed_table())
    assert exit_code == 0
    assert "installed:" in out
    assert err == ""


def test_verify_versions_check_installed_reports_drift(tmp_path, capsys):
    """单包落后（flet-datatable2 本机 0.80.0 < 锁定 0.86.0）→ 退出码 1 且逐项列出差异。"""
    exit_code, out, err = _run_check_installed(tmp_path, capsys, _installed_table("0.80.0"))
    assert exit_code == 1
    assert f"flet-datatable2: pyproject.toml 锁定 {_FLET_PIN}，本机 0.80.0" in out
    assert "python -m pip install -r requirements.txt" in out
    assert err == ""


def test_verify_versions_check_installed_absent_package_reported(tmp_path, capsys):
    """未安装的锁定包同样计入差异（未安装 ≠ 通过）。"""
    exit_code, out, _ = _run_check_installed(tmp_path, capsys, {})
    assert exit_code == 1
    assert f"flet: pyproject.toml 锁定 {_FLET_PIN}，本机 未安装" in out


def test_release_tag_mode_rejects_check_installed(tmp_path):
    """发行 tag 门禁是仅标准库的独立模式，不得叠加环境检查（参数冲突退出 2）。"""
    (
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    ) = setup_test_files(tmp_path)
    patches = _patch_all_paths(
        pyproject,
        pkg_json,
        ci_workflow,
        manifest,
        readme,
        contributing,
        security,
        claude,
        requirements_dev,
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(patch("sys.argv", ["verify_versions.py", "--release-tag", "v0.6.9", "--check-installed"]))
        with pytest.raises(SystemExit) as exc_info:
            verify_versions.main()
    assert exc_info.value.code == 2
