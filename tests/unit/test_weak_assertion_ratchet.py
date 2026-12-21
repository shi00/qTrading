"""Tests for S3-3 弱断言逐文件棘轮：改名继承 / --guard / --shrink-baseline / 静态快照。"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.meta]

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import scan_weak_assertions as module  # noqa: E402 - sys.path 注入后导入
from scan_weak_assertions import (  # noqa: E402 - sys.path 注入后导入
    ScanInputError,
    WeakAssertion,
    inherit_renames,
    load_baseline,
    load_rename_map,
)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.email=test@example.com", "-c", "user.name=test", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


def _write_baseline(path: Path, entries: list[dict[str, object]], **extra: object) -> None:
    document: dict[str, object] = {
        "version": 1,
        "total": len(entries),
        "entries": entries,
        **extra,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")


def _entry(file: str, source_line: str, issue_type: str = "assert_true") -> dict[str, object]:
    return {"file": file, "line": 10, "type": issue_type, "detail": "", "source_line": source_line}


class TestRenameInheritance:
    """`git diff -M50%` 改名映射（基线路径空间为相对 tests/）。"""

    def test_rename_map_detected_from_baseline_commit(self, tmp_path, monkeypatch):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        source = repo / "tests" / "unit" / "test_a.py"
        source.parent.mkdir(parents=True)
        source.write_text("def test_a():\n    assert True\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "first")
        first = _git(repo, "rev-parse", "HEAD")
        baseline_path = repo / "tests" / "weak_assertion_baseline.json"
        _write_baseline(baseline_path, [_entry("unit/test_a.py", "assert True")], baseline_commit=first)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "baseline")
        _git(repo, "mv", "tests/unit/test_a.py", "tests/unit/test_b.py")
        _git(repo, "commit", "-q", "-m", "rename")
        monkeypatch.chdir(repo)
        renames = load_rename_map(baseline_path)
        assert renames == {"unit/test_a.py": "unit/test_b.py"}

    def test_inherit_renames_rewrites_path(self):
        entry = WeakAssertion(rel_path="unit/test_a.py", line_no=1, issue_type="t", detail="", source_line="s")
        inherited = inherit_renames([entry], {"unit/test_a.py": "unit/test_b.py"})
        assert inherited[0].rel_path == "unit/test_b.py"
        assert inherit_renames([entry], {}) == [entry]

    def test_non_tests_path_ignored(self, tmp_path, monkeypatch):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        source = repo / "scripts" / "mod.py"
        source.parent.mkdir(parents=True)
        source.write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "first")
        first = _git(repo, "rev-parse", "HEAD")
        baseline_path = repo / "tests" / "weak_assertion_baseline.json"
        _write_baseline(baseline_path, [], baseline_commit=first)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "baseline")
        _git(repo, "mv", "scripts/mod.py", "scripts/mod2.py")
        _git(repo, "commit", "-q", "-m", "rename")
        monkeypatch.chdir(repo)
        assert load_rename_map(baseline_path) == {}

    def test_stale_ci_anchor_warns_and_uses_base(self, tmp_path, monkeypatch, capsys):
        """squash 后 base 侧锚点陈旧：只告警，改名继承仍以 ``--git-base`` 为基准。"""
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        default_branch = _git(repo, "symbolic-ref", "--short", "HEAD")
        source = repo / "tests" / "unit" / "test_a.py"
        source.parent.mkdir(parents=True)
        source.write_text("def test_a():\n    assert True\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "first")
        _git(repo, "checkout", "-q", "-b", "side")
        (repo / "side.txt").write_text("side\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "side")
        stale_anchor = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "-q", default_branch)
        baseline_path = repo / "tests" / "weak_assertion_baseline.json"
        _write_baseline(baseline_path, [], baseline_commit=stale_anchor)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "baseline")
        base_rev = _git(repo, "rev-parse", "HEAD")
        _git(repo, "mv", "tests/unit/test_a.py", "tests/unit/test_b.py")
        _git(repo, "commit", "-q", "-m", "rename")
        monkeypatch.chdir(repo)
        assert load_rename_map(baseline_path, git_base=base_rev) == {"unit/test_a.py": "unit/test_b.py"}
        assert "不是 HEAD 祖先" in capsys.readouterr().err


class TestGuard:
    """--guard：schema 自洽 + baseline_commit 校验（不扫描）。"""

    def _args(self, baseline: Path, *extra: str):
        return module.main(["--guard", "--base", str(baseline), *extra])

    def test_schema_only_passes(self, tmp_path):
        baseline = tmp_path / "baseline.json"
        _write_baseline(baseline, [_entry("unit/test_a.py", "assert True")])
        assert self._args(baseline) == 0

    def test_invalid_baseline_commit_fails_closed(self, tmp_path, capsys):
        baseline = tmp_path / "baseline.json"
        _write_baseline(baseline, [], baseline_commit="abc")
        assert self._args(baseline) == 2
        assert "baseline_commit" in capsys.readouterr().err


class TestShrinkBaseline:
    """--shrink-baseline：按快照配额单调收缩 + 推进 baseline_commit。"""

    def _snapshot(self, path: Path, entries: list[dict[str, object]], **overrides: object) -> Path:
        document: dict[str, object] = {
            "schema_version": 1,
            "metric": "weak_assertions",
            "source_sha": "a" * 40,
            "source_tree_sha": "b" * 64,
            "pyproject_sha256": "",
            "data": {"entries": entries},
        }
        document.update(overrides)
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def _args(self, baseline: Path, snapshot: Path, *extra: str):
        return ["--shrink-baseline", str(baseline), "--snapshot", str(snapshot), *extra]

    def test_shrinks_to_snapshot_and_advances_commit(self, tmp_path, monkeypatch):
        monkeypatch.setattr(module, "_REPO_ROOT", tmp_path)
        baseline = tmp_path / "baseline.json"
        _write_baseline(
            baseline,
            [
                _entry("unit/test_a.py", "assert True"),
                _entry("unit/test_a.py", "assert 1"),
                _entry("unit/test_b.py", "assert True"),
            ],
            baseline_commit="0" * 40,
        )
        snapshot = self._snapshot(
            tmp_path / "snapshot.json",
            [_entry("unit/test_a.py", "assert True"), _entry("unit/test_a.py", "assert 1")],
        )
        code = module.main(self._args(baseline, snapshot, "--expected-sha", "a" * 40, "--expected-tree-sha", "b" * 64))
        assert code == 0
        entries = load_baseline(baseline)
        assert [entry.source_line for entry in entries] == ["assert True", "assert 1"]
        document = json.loads(baseline.read_text(encoding="utf-8"))
        assert document["baseline_commit"] == "a" * 40
        assert document["total"] == 2

    def test_quota_takes_monotonic_min(self, tmp_path, monkeypatch):
        monkeypatch.setattr(module, "_REPO_ROOT", tmp_path)
        baseline = tmp_path / "baseline.json"
        _write_baseline(
            baseline,
            [_entry("unit/test_a.py", "assert True"), _entry("unit/test_a.py", "assert True")],
        )
        snapshot = self._snapshot(tmp_path / "snapshot.json", [_entry("unit/test_a.py", "assert True")])
        assert module.main(self._args(baseline, snapshot, "--expected-sha", "a" * 40)) == 0
        assert len(load_baseline(baseline)) == 1

    def test_no_change_does_not_rewrite(self, tmp_path, monkeypatch):
        monkeypatch.setattr(module, "_REPO_ROOT", tmp_path)
        baseline = tmp_path / "baseline.json"
        _write_baseline(
            baseline,
            [_entry("unit/test_a.py", "assert True")],
            baseline_commit="a" * 40,
            baseline_count=1,
        )
        snapshot = self._snapshot(tmp_path / "snapshot.json", [_entry("unit/test_a.py", "assert True")])
        before = baseline.read_text(encoding="utf-8")
        assert module.main(self._args(baseline, snapshot, "--expected-sha", "a" * 40)) == 0
        assert baseline.read_text(encoding="utf-8") == before

    def test_stale_snapshot_skips_write(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(module, "_REPO_ROOT", tmp_path)
        baseline = tmp_path / "baseline.json"
        _write_baseline(baseline, [_entry("unit/test_a.py", "assert True")])
        snapshot = self._snapshot(tmp_path / "snapshot.json", [])
        before = baseline.read_text(encoding="utf-8")
        assert module.main(self._args(baseline, snapshot, "--expected-sha", "c" * 40)) == 0
        assert baseline.read_text(encoding="utf-8") == before
        assert "安全跳过" in capsys.readouterr().out

    def test_missing_snapshot_fails_closed(self, tmp_path):
        baseline = tmp_path / "baseline.json"
        _write_baseline(baseline, [])
        assert module.main(["--shrink-baseline", str(baseline)]) == 2

    def test_flag_form_resolves_path_from_base(self, tmp_path, monkeypatch):
        """CI 以 flag 形态传入（``--shrink-baseline --base <path>``）：取值可省略，路径取自 --base。"""
        monkeypatch.setattr(module, "_REPO_ROOT", tmp_path)
        baseline = tmp_path / "baseline.json"
        _write_baseline(
            baseline,
            [_entry("unit/test_a.py", "assert True"), _entry("unit/test_a.py", "assert 1")],
            baseline_commit="a" * 40,
        )
        snapshot = self._snapshot(tmp_path / "snapshot.json", [_entry("unit/test_a.py", "assert True")])
        code = module.main(
            [
                "--shrink-baseline",
                "--base",
                str(baseline),
                "--snapshot",
                str(snapshot),
                "--expected-sha",
                "a" * 40,
                "--expected-tree-sha",
                "b" * 64,
            ]
        )
        assert code == 0
        assert [entry.source_line for entry in load_baseline(baseline)] == ["assert True"]


def test_shrink_baseline_flag_accepts_omitted_value():
    """`--shrink-baseline` 必须允许省略取值（argparse 兼容 CI 的空格分隔 flag 形态）。"""
    args = module.build_parser().parse_args(["--shrink-baseline", "--base", "tests/weak_assertion_baseline.json"])
    assert args.shrink_baseline == ""
    assert args.base == "tests/weak_assertion_baseline.json"
    explicit = module.build_parser().parse_args(["--shrink-baseline", "custom.json"])
    assert explicit.shrink_baseline == "custom.json"


class TestDumpSnapshot:
    """--dump-snapshot：弱断言静态快照（metric=weak_assertions）。"""

    def test_dump_snapshot_schema(self, tmp_path, monkeypatch):
        monkeypatch.setattr(module, "_REPO_ROOT", tmp_path)
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_x.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
        target = tmp_path / "snapshots" / "weak.json"
        code = module.main(["--path", str(tests_dir), "--dump-snapshot", str(target), "--source-sha", "d" * 40])
        assert code == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert document["metric"] == "weak_assertions"
        assert document["source_sha"] == "d" * 40
        assert len(document["source_tree_sha"]) == 64
        assert len(document["data"]["entries"]) == 1
        assert document["data"]["entries"][0]["file"] == "test_x.py"


def test_lazy_time_utils_import():
    """`utils.time_utils` 延迟导入：模块导入期不依赖项目运行时。"""
    import scan_weak_assertions as fresh

    assert not hasattr(fresh, "get_now")
    assert callable(fresh._get_now)


def test_invalid_git_base_fails_closed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    baseline = tmp_path / "baseline.json"
    _write_baseline(baseline, [])
    with pytest.raises(ScanInputError) as excinfo:
        load_rename_map(baseline, git_base="deadbeef")
    assert "不可用" in str(excinfo.value)
