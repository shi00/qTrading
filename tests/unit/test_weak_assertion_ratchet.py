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

    def test_non_git_snapshot_returns_empty_map(self, tmp_path, monkeypatch):
        """P1-6：非 Git 解压快照 + 基线含真实 ``baseline_commit`` → 返回 {} 而非崩溃。

        旧实现锚点非空、跳过 ``rev-parse HEAD`` 降级分支，随后 ``git diff`` 在非 Git 目录
        抛 ``ScanInputError``（脚本 exit 2）。
        """
        snapshot = tmp_path / "snapshot"
        snapshot.mkdir()
        baseline_path = snapshot / "weak_assertion_baseline.json"
        _write_baseline(baseline_path, [], baseline_commit="a" * 40)
        monkeypatch.delenv("RATCHET_GIT_BASE", raising=False)
        monkeypatch.chdir(snapshot)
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

    def test_ancestor_git_base_anchor_spans_unwritten_window(self, tmp_path, monkeypatch):
        """P2-2：基准版本的 ``baseline_commit`` 是 HEAD 祖先时作为改名锚。

        跨 PR 未写回窗口：PR-A 的 ``git mv`` 已合入主干、自动写回 PR 尚未合并，于是 PR-B 的
        ``--git-base``（merge-base）已在改名之后，只按它会得到空映射而丢失改名继承。
        """
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        source = repo / "tests" / "unit" / "test_a.py"
        source.parent.mkdir(parents=True)
        source.write_text("def test_a():\n    assert True\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "first")
        anchor = _git(repo, "rev-parse", "HEAD")
        baseline_path = repo / "tests" / "weak_assertion_baseline.json"
        _write_baseline(baseline_path, [], baseline_commit=anchor)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "baseline")
        _git(repo, "mv", "tests/unit/test_a.py", "tests/unit/test_b.py")
        _git(repo, "commit", "-q", "-m", "rename")
        merge_base = _git(repo, "rev-parse", "HEAD")
        monkeypatch.chdir(repo)
        assert load_rename_map(baseline_path, git_base=merge_base) == {"unit/test_a.py": "unit/test_b.py"}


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


class TestGuardMainTipSkipsUnmodifiedBaseline:
    """P0-2：未改动基线的 PR 不得因 main 侧收缩而误红（D6：head != base 才比对 tip）。

    回归背景：``--guard`` 原先无条件比对 ``--main-tip``，main 上任意一次弱断言基线收缩后，
    所有尚未 rebase 的在途 PR（哪怕只改 1 行文档）在常驻 ``coverage-ratchet-guard`` 上
    100% 误红。用例用真实临时 git 仓库构造 base / tip 两代基线。
    """

    REL = "tests/weak_assertion_baseline.json"

    def _repo(self, tmp_path, monkeypatch) -> Path:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        monkeypatch.chdir(repo)
        monkeypatch.setattr(module, "_REPO_ROOT", repo)
        return repo

    def _commit(self, repo: Path, entries: list[dict[str, object]], message: str) -> str:
        _write_baseline(repo / self.REL, entries)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", message)
        return _git(repo, "rev-parse", "HEAD")

    def _guard(self, repo: Path, base_sha: str, tip_sha: str) -> int:
        return module.main(
            [
                "--guard",
                "--base",
                str(repo / self.REL),
                "--baseline-ref",
                base_sha,
                "--require-baseline-ref",
                "--main-tip",
                tip_sha,
            ]
        )

    def test_unmodified_baseline_skips_main_tip(self, tmp_path, monkeypatch):
        repo = self._repo(tmp_path, monkeypatch)
        entries = [_entry("unit/test_a.py", "assert True"), _entry("unit/test_b.py", "assert 1")]
        base_sha = self._commit(repo, entries, "base")
        tip_sha = self._commit(repo, [], "main shrink")
        # 在途 PR 未改动基线：工作区内容与 base 完全一致
        _write_baseline(repo / self.REL, entries)
        assert self._guard(repo, base_sha, tip_sha) == 0, "未改动基线的 PR 不得因 main 侧收缩而误红"

    def test_modified_baseline_still_blocks_stale_entry(self, tmp_path, monkeypatch, capsys):
        repo = self._repo(tmp_path, monkeypatch)
        kept = _entry("unit/test_a.py", "assert True")
        shrunk_by_main = _entry("unit/test_b.py", "assert 1")
        dropped_by_pr = _entry("unit/test_c.py", "assert 2")
        base_sha = self._commit(repo, [kept, shrunk_by_main, dropped_by_pr], "base")
        tip_sha = self._commit(repo, [kept, dropped_by_pr], "main shrink")
        # PR 确实改了基线（自行收缩 test_c），但仍残留 main 已清理的 test_b → 必须阻断
        _write_baseline(repo / self.REL, [kept, shrunk_by_main])
        assert self._guard(repo, base_sha, tip_sha) == 1
        assert "main-tip" in capsys.readouterr().err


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

    def test_expected_sha_drift_alone_does_not_touch_file(self, tmp_path, monkeypatch):
        """P0-3：条目零变化时 ``--expected-sha`` 漂移不得刷新 ``baseline_commit``（幂等不写盘）。

        原实现把 ``target_commit != previous_commit`` 也算作变化，导致每次 push ``main``
        都改写一行 ``baseline_commit`` → ``chore/test-baselines-shrink`` 自动 PR 死循环。
        """
        monkeypatch.setattr(module, "_REPO_ROOT", tmp_path)
        baseline = tmp_path / "baseline.json"
        _write_baseline(
            baseline,
            [_entry("unit/test_a.py", "assert True")],
            baseline_commit="a" * 40,
            baseline_count=1,
        )
        snapshot = self._snapshot(
            tmp_path / "snapshot.json",
            [_entry("unit/test_a.py", "assert True")],
            source_sha="c" * 40,
        )
        before_bytes = baseline.read_bytes()
        before_mtime = baseline.stat().st_mtime_ns
        assert module.main(self._args(baseline, snapshot, "--expected-sha", "c" * 40)) == 0
        assert baseline.read_bytes() == before_bytes, "零变化不得重写基线（内容必须字节相同）"
        assert baseline.stat().st_mtime_ns == before_mtime, "零变化不得重写基线（mtime 必须不变）"
        assert json.loads(baseline.read_text(encoding="utf-8"))["baseline_commit"] == "a" * 40

    def test_entry_order_only_diff_does_not_rewrite(self, tmp_path, monkeypatch):
        """条目集合相同、仅磁盘顺序不同 → 不写盘（多集比较，不因排序差异制造 diff）。"""
        monkeypatch.setattr(module, "_REPO_ROOT", tmp_path)
        baseline = tmp_path / "baseline.json"
        _write_baseline(
            baseline,
            [_entry("unit/test_b.py", "assert 1"), _entry("unit/test_a.py", "assert True")],
            baseline_commit="a" * 40,
            baseline_count=2,
        )
        snapshot = self._snapshot(
            tmp_path / "snapshot.json",
            [_entry("unit/test_a.py", "assert True"), _entry("unit/test_b.py", "assert 1")],
            source_sha="c" * 40,
        )
        before_bytes = baseline.read_bytes()
        assert module.main(self._args(baseline, snapshot, "--expected-sha", "c" * 40)) == 0
        assert baseline.read_bytes() == before_bytes

    def _rename_repo(self, tmp_path, monkeypatch) -> tuple[Path, Path]:
        """构造真实 git 仓库：``tests/unit/test_a.py`` → ``tests/unit/test_b.py`` 纯改名。"""
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        source = repo / "tests" / "unit" / "test_a.py"
        source.parent.mkdir(parents=True)
        source.write_text("def test_a():\n    assert True\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "first")
        first = _git(repo, "rev-parse", "HEAD")
        baseline = repo / "tests" / "weak_assertion_baseline.json"
        _write_baseline(baseline, [_entry("unit/test_a.py", "assert True")], baseline_commit=first)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "baseline")
        _git(repo, "mv", "tests/unit/test_a.py", "tests/unit/test_b.py")
        _git(repo, "commit", "-q", "-m", "rename")
        monkeypatch.chdir(repo)
        monkeypatch.setattr(module, "_REPO_ROOT", repo)
        return repo, baseline

    def test_pure_rename_migrates_keys_without_shrink(self, tmp_path, monkeypatch):
        """仅改名（无收缩）也是实质变化：必须写盘把键迁移到新路径并推进 ``baseline_commit``。"""
        _, baseline = self._rename_repo(tmp_path, monkeypatch)
        snapshot = self._snapshot(
            tmp_path / "snapshot.json",
            [_entry("unit/test_b.py", "assert True")],
            source_sha="a" * 40,
        )
        assert module.main(self._args(baseline, snapshot, "--expected-sha", "a" * 40)) == 0
        entries = load_baseline(baseline)
        assert [entry.rel_path for entry in entries] == ["unit/test_b.py"], "改名迁键必须落盘"
        assert json.loads(baseline.read_text(encoding="utf-8"))["baseline_commit"] == "a" * 40

    def test_rename_with_shrink_writes_migrated_and_shrunk_entries(self, tmp_path, monkeypatch):
        """部分收缩 + 部分改名：一次写盘同时落盘迁键与收缩结果。"""
        repo, baseline = self._rename_repo(tmp_path, monkeypatch)
        _write_baseline(
            baseline,
            [_entry("unit/test_a.py", "assert True"), _entry("unit/test_other.py", "assert 1")],
            baseline_commit=_git(repo, "rev-parse", "HEAD~1"),
        )
        snapshot = self._snapshot(
            tmp_path / "snapshot.json",
            [_entry("unit/test_b.py", "assert True")],
            source_sha="a" * 40,
        )
        assert module.main(self._args(baseline, snapshot, "--expected-sha", "a" * 40)) == 0
        document = json.loads(baseline.read_text(encoding="utf-8"))
        assert [entry["file"] for entry in document["entries"]] == ["unit/test_b.py"]
        assert document["total"] == 1
        assert document["baseline_commit"] == "a" * 40

    def test_stale_snapshot_skips_write(self, tmp_path, monkeypatch, capsys):
        """源码树指纹失配（真陈旧）才跳过：commit 漂移不构成跳过理由（P1-1）。"""
        monkeypatch.setattr(module, "_REPO_ROOT", tmp_path)
        baseline = tmp_path / "baseline.json"
        _write_baseline(baseline, [_entry("unit/test_a.py", "assert True")])
        snapshot = self._snapshot(tmp_path / "snapshot.json", [])
        before = baseline.read_text(encoding="utf-8")
        assert module.main(self._args(baseline, snapshot, "--expected-tree-sha", "e" * 64)) == 0
        assert baseline.read_text(encoding="utf-8") == before
        assert "安全跳过" in capsys.readouterr().out

    def test_pure_doc_forward_writes_with_snapshot_anchor(self, tmp_path, monkeypatch):
        """纯文档 PR 前进（源码树同、commit 不同）：必须照常落盘，锚取快照 source_sha。

        P1-1 回归：写回 job 曾在 ``require_fresh`` 放行后仍传 ``--expected-sha "$MAIN_SHA"``，
        main 合入纯文档 PR（``source_sha`` 前进、``source_tree_sha`` 不变）时整体覆盖率基线写入、
        本脚本却静默跳过 → 双基线分裂。CI 已不再传该参数，锚点改由快照自带。
        """
        monkeypatch.setattr(module, "_REPO_ROOT", tmp_path)
        baseline = tmp_path / "baseline.json"
        _write_baseline(
            baseline,
            [_entry("unit/test_a.py", "assert True"), _entry("unit/test_a.py", "assert 1")],
            baseline_commit="c" * 40,
        )
        snapshot = self._snapshot(
            tmp_path / "snapshot.json",
            [_entry("unit/test_a.py", "assert True")],
            source_sha="d" * 40,
        )
        assert module.main(self._args(baseline, snapshot, "--expected-tree-sha", "b" * 64)) == 0
        document = json.loads(baseline.read_text(encoding="utf-8"))
        assert document["total"] == 1, "源码树一致必须真实收缩（不得因 commit 前进跳过）"
        assert document["baseline_commit"] == "d" * 40, "锚点必须取快照自带的实测提交"

    def test_expected_sha_override_is_anchor_not_freshness_gate(self, tmp_path, monkeypatch):
        """``--expected-sha`` 只覆盖 ``baseline_commit`` 锚，不再参与「能否写盘」判定。"""
        monkeypatch.setattr(module, "_REPO_ROOT", tmp_path)
        baseline = tmp_path / "baseline.json"
        _write_baseline(
            baseline,
            [_entry("unit/test_a.py", "assert True"), _entry("unit/test_a.py", "assert 1")],
            baseline_commit="c" * 40,
        )
        snapshot = self._snapshot(
            tmp_path / "snapshot.json",
            [_entry("unit/test_a.py", "assert True")],
            source_sha="d" * 40,
        )
        code = module.main(self._args(baseline, snapshot, "--expected-sha", "e" * 40, "--expected-tree-sha", "b" * 64))
        assert code == 0
        document = json.loads(baseline.read_text(encoding="utf-8"))
        assert document["total"] == 1
        assert document["baseline_commit"] == "e" * 40, "显式锚优先于快照 source_sha"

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
