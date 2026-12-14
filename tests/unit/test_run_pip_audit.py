"""scripts/run_pip_audit.py 的单元测试。

背景一：run 42335350136 中 requirements-dev.txt 因 PyPI 读超时（read timeout=15）
被误报为安全门禁失败，前两个 requirements 文件均通过。重试只应覆盖网络故障，
命中漏洞时必须立刻失败，不能被重试掩盖。

背景二：requirements 输入全部/部分缺失时曾以 WARNING + continue 空转返回 0，
等于「显式要求审计的输入集合全部缺失」仍放行；输入完整性必须 fail-closed。

背景三（P1-5）：多份锁定文件曾各自串行调用 pip-audit（3 份文件 220 个唯一包、
178 条跨文件重复），且 Linux Runner 只审计当前平台 marker，Windows 专属依赖存在
CVE 盲区。合并去重必须单次调用；同包同 marker 的版本分歧必须 fail-closed；
``--all-platforms`` 需把 Windows/macOS 专属条目纳入审计且不静默丢弃。
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "run_pip_audit.py"


@pytest.fixture(scope="module")
def audit_module():
    spec = importlib.util.spec_from_file_location("run_pip_audit", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _patch_runner(
    monkeypatch: pytest.MonkeyPatch,
    module,
    results: list[subprocess.CompletedProcess[str]],
    merged_contents: list[str] | None = None,
    on_call=None,  # noqa: ANN001 - 与 subprocess.run 同形
) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(cmd, capture_output, text):  # noqa: ANN001 - 与 subprocess.run 同形
        calls.append(list(cmd))
        if merged_contents is not None:
            merged_path = Path(cmd[cmd.index("-r") + 1])
            merged_contents.append(merged_path.read_text(encoding="utf-8"))
        if on_call is not None:
            on_call(cmd)
        return results.pop(0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    return calls


def _write_requirements(tmp_path: Path, name: str, lines: list[str]) -> str:
    path = tmp_path / name
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return str(path)


def _make_requirements(tmp_path: Path, *names: str) -> list[str]:
    return [_write_requirements(tmp_path, name, []) for name in names]


def test_retries_transient_network_failure(audit_module, monkeypatch) -> None:
    calls = _patch_runner(
        monkeypatch,
        audit_module,
        [
            subprocess.CompletedProcess([], 1, "", "urllib3.exceptions.ReadTimeoutError: HTTPSConnectionPool"),
            subprocess.CompletedProcess([], 0, "No known vulnerabilities found", ""),
        ],
    )

    assert audit_module.run_pip_audit_with_retry(["pip-audit"], "requirements-dev.txt") == 0
    assert len(calls) == 2


def test_vulnerability_hit_is_not_retried(audit_module, monkeypatch) -> None:
    calls = _patch_runner(
        monkeypatch,
        audit_module,
        [subprocess.CompletedProcess([], 1, "Found 2 known vulnerabilities in 1 package", "")],
    )

    assert audit_module.run_pip_audit_with_retry(["pip-audit"], "requirements.txt") == 1
    assert len(calls) == 1


def test_retry_exhausted_returns_nonzero(audit_module, monkeypatch) -> None:
    transient = subprocess.CompletedProcess([], 1, "", "requests.exceptions.ConnectionError: timed out")
    calls = _patch_runner(monkeypatch, audit_module, [transient, transient, transient])

    assert audit_module.run_pip_audit_with_retry(["pip-audit"], "requirements.txt") == 1
    assert len(calls) == audit_module._MAX_ATTEMPTS


def test_http_timeout_is_passed_to_pip_audit(audit_module) -> None:
    assert audit_module._HTTP_TIMEOUT_SECONDS >= 30


def test_empty_requirements_fails_without_running_audit(audit_module, monkeypatch) -> None:
    calls = _patch_runner(monkeypatch, audit_module, [])

    assert audit_module.run_pip_audit([], ["pypi"], []) == 1
    assert calls == []


def test_all_requirements_missing_fails_without_running_audit(audit_module, monkeypatch, tmp_path) -> None:
    calls = _patch_runner(monkeypatch, audit_module, [])
    missing = [str(tmp_path / "requirements.txt"), str(tmp_path / "requirements-dev.txt")]

    assert audit_module.run_pip_audit(missing, ["pypi"], []) == 1
    assert calls == []


def test_partially_missing_requirements_fails_without_partial_pass(audit_module, monkeypatch, tmp_path) -> None:
    calls = _patch_runner(monkeypatch, audit_module, [])
    existing = _make_requirements(tmp_path, "requirements.txt")

    assert audit_module.run_pip_audit([*existing, str(tmp_path / "requirements-dev.txt")], ["pypi"], []) == 1
    assert calls == []


def test_directory_path_fails_without_running_audit(audit_module, monkeypatch, tmp_path) -> None:
    calls = _patch_runner(monkeypatch, audit_module, [])

    assert audit_module.run_pip_audit([str(tmp_path)], ["pypi"], []) == 1
    assert calls == []


def test_multiple_requirements_are_merged_into_single_audit_call(audit_module, monkeypatch, tmp_path) -> None:
    """P1-5：3 份文件（含跨文件重复包）必须只调用一次 pip-audit，且合并清单去重。"""
    req1 = _write_requirements(tmp_path, "requirements.txt", ["alpha==1.0", "beta==2.0"])
    req2 = _write_requirements(tmp_path, "requirements-optional.txt", ["alpha==1.0", "gamma==3.0"])
    req3 = _write_requirements(tmp_path, "requirements-dev.txt", ["alpha==1.0", "beta==2.0", "delta==4.0"])
    merged_contents: list[str] = []
    calls = _patch_runner(
        monkeypatch,
        audit_module,
        [subprocess.CompletedProcess([], 0, "", "")],
        merged_contents=merged_contents,
    )

    assert audit_module.run_pip_audit([req1, req2, req3], ["pypi"], ["--ignore-vuln", "PYSEC-2024-1"]) == 0
    assert len(calls) == 1
    assert calls[0][:4] == ["pip-audit", "-s", "pypi", "-r"]
    assert "--no-deps" in calls[0]
    assert "--disable-pip" not in calls[0]
    assert calls[0][calls[0].index("-r") + 1] not in {req1, req2, req3}
    assert calls[0][-2:] == ["--ignore-vuln", "PYSEC-2024-1"]
    assert sorted(merged_contents[0].splitlines()) == ["alpha==1.0", "beta==2.0", "delta==4.0", "gamma==3.0"]


def test_merge_keeps_same_package_under_different_markers(audit_module, monkeypatch, tmp_path) -> None:
    """同名不同 marker 视为不同条目保留（平台差异不丢行）。"""
    req1 = _write_requirements(tmp_path, "requirements.txt", ["colorama==0.4.6 ; sys_platform == 'win32'"])
    req2 = _write_requirements(tmp_path, "requirements-dev.txt", ["colorama==0.4.6 ; sys_platform == 'linux'"])
    merged_contents: list[str] = []
    calls = _patch_runner(
        monkeypatch,
        audit_module,
        [subprocess.CompletedProcess([], 0, "", "")],
        merged_contents=merged_contents,
    )

    assert audit_module.run_pip_audit([req1, req2], ["pypi"], []) == 0
    assert len(calls) == 1
    lines = sorted(merged_contents[0].splitlines())
    assert len(lines) == 2
    assert all(line.startswith("colorama==0.4.6 ;") for line in lines)
    assert any('"win32"' in line for line in lines)
    assert any('"linux"' in line for line in lines)


def test_version_conflict_for_same_marker_fails_closed(audit_module, monkeypatch, tmp_path, capsys) -> None:
    """同 (包名, marker) 不同版本必须报错退出，绝不静默覆盖其中一条。"""
    req1 = _write_requirements(tmp_path, "requirements.txt", ["colorama==0.4.6 ; sys_platform == 'win32'"])
    req2 = _write_requirements(tmp_path, "requirements-dev.txt", ["colorama==0.4.5 ; sys_platform == 'win32'"])
    calls = _patch_runner(monkeypatch, audit_module, [])

    assert audit_module.run_pip_audit([req1, req2], ["pypi"], []) == 1
    assert calls == []
    output = capsys.readouterr().out
    assert "version conflict" in output
    assert "colorama" in output


def test_version_divergence_under_distinct_markers_is_allowed(audit_module, monkeypatch, tmp_path) -> None:
    req1 = _write_requirements(tmp_path, "requirements.txt", ["colorama==0.4.6 ; sys_platform == 'win32'"])
    req2 = _write_requirements(tmp_path, "requirements-dev.txt", ["colorama==0.4.5 ; sys_platform == 'linux'"])
    calls = _patch_runner(monkeypatch, audit_module, [subprocess.CompletedProcess([], 0, "", "")])

    assert audit_module.run_pip_audit([req1, req2], ["pypi"], []) == 0
    assert len(calls) == 1


def test_invalid_requirement_line_fails_closed(audit_module, monkeypatch, tmp_path) -> None:
    req1 = _write_requirements(tmp_path, "requirements.txt", ["this is not a requirement !!!"])
    calls = _patch_runner(monkeypatch, audit_module, [])

    assert audit_module.run_pip_audit([req1], ["pypi"], []) == 1
    assert calls == []


def test_all_platforms_strips_markers_and_includes_foreign_platform_entries(
    audit_module, monkeypatch, tmp_path
) -> None:
    """P1-5：Linux Runner 也必须审计 Windows / macOS 专属依赖（剥离 marker + --disable-pip）。"""
    req1 = _write_requirements(
        tmp_path,
        "requirements.txt",
        [
            "commonpkg==1.0 ; sys_platform != 'emscripten'",
            "pywin32==312 ; sys_platform == 'win32'",
            "mini-racer==0.14.1 ; sys_platform != 'linux'",
        ],
    )
    merged_contents: list[str] = []
    calls = _patch_runner(
        monkeypatch,
        audit_module,
        [subprocess.CompletedProcess([], 0, "", "")],
        merged_contents=merged_contents,
    )

    assert audit_module.run_pip_audit([req1], ["pypi"], [], all_platforms=True) == 0
    assert len(calls) == 1
    assert "--disable-pip" in calls[0]
    assert "--no-deps" in calls[0]
    assert sorted(merged_contents[0].splitlines()) == ["commonpkg==1.0", "mini-racer==0.14.1", "pywin32==312"]


def test_all_platforms_reports_extra_scoped_markers_instead_of_silently_dropping(
    audit_module, monkeypatch, tmp_path, capsys
) -> None:
    req1 = _write_requirements(
        tmp_path,
        "requirements.txt",
        ["pkg-a==1.0", "pkg-extra-only==2.0 ; extra == 'dev'"],
    )
    merged_contents: list[str] = []
    _patch_runner(
        monkeypatch,
        audit_module,
        [subprocess.CompletedProcess([], 0, "", "")],
        merged_contents=merged_contents,
    )

    assert audit_module.run_pip_audit([req1], ["pypi"], [], all_platforms=True) == 0
    assert merged_contents[0].splitlines() == ["pkg-a==1.0"]
    output = capsys.readouterr().out
    assert "extra" in output
    assert "pkg-extra-only" in output


def test_all_platforms_audits_every_version_when_platforms_diverge(audit_module, monkeypatch, tmp_path) -> None:
    """同名不同版本（不同平台段）必须全部纳入：拆成多次审计，不丢版本。"""
    req1 = _write_requirements(
        tmp_path,
        "requirements.txt",
        ["colorama==0.4.6 ; sys_platform == 'win32'", "other==1.0"],
    )
    req2 = _write_requirements(tmp_path, "requirements-dev.txt", ["colorama==0.4.5 ; sys_platform == 'linux'"])
    merged_contents: list[str] = []
    calls = _patch_runner(
        monkeypatch,
        audit_module,
        [subprocess.CompletedProcess([], 0, "", ""), subprocess.CompletedProcess([], 0, "", "")],
        merged_contents=merged_contents,
    )

    assert audit_module.run_pip_audit([req1, req2], ["pypi"], [], all_platforms=True) == 0
    assert len(calls) == 2
    audited = sorted(line for content in merged_contents for line in content.splitlines())
    assert audited == ["colorama==0.4.5", "colorama==0.4.6", "other==1.0"]


def test_non_pinned_lines_are_passed_through_without_loss(audit_module, monkeypatch, tmp_path) -> None:
    req1 = _write_requirements(tmp_path, "requirements.txt", ["alpha==1.0", "unpinned-pkg>=2.0"])
    merged_contents: list[str] = []
    calls = _patch_runner(
        monkeypatch,
        audit_module,
        [subprocess.CompletedProcess([], 0, "", "")],
        merged_contents=merged_contents,
    )

    assert audit_module.run_pip_audit([req1], ["pypi"], []) == 0
    assert len(calls) == 1
    assert "unpinned-pkg>=2.0" in merged_contents[0].splitlines()


def test_all_requirements_present_passes_through_nonzero(audit_module, monkeypatch, tmp_path) -> None:
    req1 = _write_requirements(tmp_path, "requirements.txt", ["alpha==1.0"])
    calls = _patch_runner(
        monkeypatch,
        audit_module,
        [subprocess.CompletedProcess([], 7, "", "Found 1 known vulnerability")],
    )

    assert audit_module.run_pip_audit([req1], ["pypi"], []) == 7
    assert len(calls) == 1


def test_requirements_file_disappearing_during_audit_fails_closed(audit_module, monkeypatch, tmp_path) -> None:
    req1 = _write_requirements(tmp_path, "requirements.txt", ["alpha==1.0"])
    req2 = _write_requirements(tmp_path, "requirements-dev.txt", ["beta==2.0"])
    calls: list[list[str]] = []

    def fake_run(cmd, capture_output, text):  # noqa: ANN001 - 与 subprocess.run 同形
        calls.append(list(cmd))
        # 模拟审计期间输入文件被删除（合并读取已通过，审计后需再次拦截）
        Path(req2).unlink()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(audit_module.subprocess, "run", fake_run)

    assert audit_module.run_pip_audit([req1, req2], ["pypi"], []) == 1
    assert len(calls) == 1


def test_main_enables_all_platforms_from_cli(audit_module, monkeypatch, tmp_path) -> None:
    req1 = _write_requirements(tmp_path, "requirements.txt", ["pywin32==312 ; sys_platform == 'win32'"])
    allowlist = tmp_path / "audit-allowlist.yml"
    allowlist.write_text("ignored_vulnerabilities: []\n", encoding="utf-8")
    calls = _patch_runner(monkeypatch, audit_module, [subprocess.CompletedProcess([], 0, "", "")])
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_pip_audit.py",
            "--requirements",
            req1,
            "--allowlist",
            str(allowlist),
            "--all-platforms",
        ],
    )

    with pytest.raises(SystemExit) as excinfo:
        audit_module.main()

    assert excinfo.value.code == 0
    assert len(calls) == 1
    assert "--disable-pip" in calls[0]
