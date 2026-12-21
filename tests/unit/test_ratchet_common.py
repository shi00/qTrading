"""``scripts/ratchet_common.py`` 契约单测（质量棘轮公共底座）。

守护目标（全部为「新增即阻断」的反例边界）：
- ``verify_rev`` / ``file_text_in_rev``：不可解析 rev、路径不存在与对象缺失的区分（fail-closed，
  不得把浅历史 / 损坏仓库误判为 bootstrap）；
- ``detect_git_renames``：``-M50%`` 重命名映射在「已提交」「仅 staged」两种形态下都被继承；
- ``compute_source_tree_sha``：内容敏感、纯文档（``*.md`` / ``tests/docs/``）不敏感、域隔离、
  未知域与坏 rev fail-closed；
- ``atomic_write_text``：内容替换且不留临时文件；
- ``quantize_watermark_bp`` / ``watermark_satisfied``：50bp 分档单向抬升 + OR 容忍语义。

测试在 tmp_path 内构造真实 git 仓库（不依赖被测仓库历史），通过 monkeypatch 替换 ``ROOT``。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.meta]

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import ratchet_common as common  # noqa: E402 - sys.path 注入后导入


def _git(repo: Path, *args: str) -> str:
    """在临时仓库执行 git（显式作者身份，避免依赖本机全局配置）。"""
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=ratchet-test",
            "-c",
            "user.email=ratchet-test@example.com",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return result.stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """最小 git 仓库：一次初始提交后把模块 ROOT 指向它。"""
    _git(tmp_path, "init", "-q")
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "a.py").write_text("print('a')\n", encoding="utf-8")
    (tmp_path / "core" / "README.md").write_text("# doc\n", encoding="utf-8")
    (tmp_path / "tests" / "docs").mkdir(parents=True)
    (tmp_path / "tests" / "docs" / "note.py").write_text("DOC = 1\n", encoding="utf-8")
    (tmp_path / "sidecars" / "qtrading-pg-sidecar" / "src").mkdir(parents=True)
    (tmp_path / "sidecars" / "qtrading-pg-sidecar" / "src" / "run.rs").write_text("fn main() {}\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    monkeypatch.setattr(common, "ROOT", tmp_path)
    return tmp_path


class TestGitReads:
    def test_verify_rev_accepts_head(self, repo: Path) -> None:
        common.verify_rev("HEAD")

    def test_verify_rev_rejects_bogus_rev(self, repo: Path) -> None:
        with pytest.raises(common.RatchetError, match="不可解析"):
            common.verify_rev("no-such-rev")

    def test_verify_rev_rejects_empty(self, repo: Path) -> None:
        with pytest.raises(common.RatchetError, match="不能为空"):
            common.verify_rev("  ")

    def test_file_text_in_rev_returns_content(self, repo: Path) -> None:
        assert common.file_text_in_rev("HEAD", "core/a.py") == "print('a')\n"

    def test_file_text_in_rev_returns_none_for_absent_path(self, repo: Path) -> None:
        assert common.file_text_in_rev("HEAD", "core/missing.py") is None

    def test_file_text_in_rev_rejects_bad_rev(self, repo: Path) -> None:
        with pytest.raises(common.RatchetError, match="目录树失败"):
            common.file_text_in_rev("no-such-rev", "core/a.py")


class TestDetectGitRenames:
    def test_committed_rename_is_mapped(self, repo: Path) -> None:
        _git(repo, "mv", "core/a.py", "core/b.py")
        _git(repo, "commit", "-q", "-m", "rename")
        assert common.detect_git_renames("HEAD~1") == {"core/a.py": "core/b.py"}

    def test_staged_rename_is_mapped_when_cached(self, repo: Path) -> None:
        _git(repo, "mv", "core/a.py", "core/c.py")
        assert common.detect_git_renames("HEAD", cached=True) == {"core/a.py": "core/c.py"}

    def test_pure_modification_is_not_a_rename(self, repo: Path) -> None:
        (repo / "core" / "a.py").write_text("print('changed')\n", encoding="utf-8")
        assert common.detect_git_renames("HEAD") == {}

    def test_bad_rev_raises(self, repo: Path) -> None:
        with pytest.raises(common.RatchetError, match="重命名检测失败"):
            common.detect_git_renames("no-such-rev")


class TestUsableRenameAnchor:
    """``usable_rename_anchor``：改名基准只接受「合法 HEX + 非全 0 + HEAD 祖先」（P2-2）。"""

    def test_accepts_ancestor_commit(self, repo: Path) -> None:
        head = _git(repo, "rev-parse", "HEAD").strip()
        assert common.usable_rename_anchor(head) == head
        assert common.usable_rename_anchor(f"  {head}  ") == head, "首尾空白必须被规范化"

    def test_rejects_zero_placeholder(self, repo: Path) -> None:
        """全 0 是 ``git rev-parse`` 失败的哨兵：``git diff 000…0`` 会直接 exit 2。"""
        assert common.usable_rename_anchor("0" * 40) is None
        assert common.usable_rename_anchor("0" * 64) is None

    def test_rejects_malformed_and_non_string(self, repo: Path) -> None:
        for value in ("", "not-a-sha", "g" * 40, "a" * 39, "a" * 41, None, 123):
            assert common.usable_rename_anchor(value) is None

    def test_rejects_orphan_commit_after_history_rewrite(self, repo: Path) -> None:
        """squash / rebase 后的孤儿锚不在 HEAD 祖先链上：跨谱系 diff 不可用。"""
        _git(repo, "checkout", "-q", "-b", "side")
        (repo / "side.txt").write_text("side\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "side")
        orphan = _git(repo, "rev-parse", "HEAD").strip()
        _git(repo, "checkout", "-q", "-")
        assert common.usable_rename_anchor(orphan) is None


class TestComputeSourceTreeSha:
    def test_is_stable_for_same_tree(self, repo: Path) -> None:
        first = common.compute_source_tree_sha("HEAD", "python")
        assert first == common.compute_source_tree_sha("HEAD", "python")
        assert len(first) == 64

    def test_changes_when_domain_source_changes(self, repo: Path) -> None:
        before = common.compute_source_tree_sha("HEAD", "python")
        (repo / "core" / "a.py").write_text("print('b')\n", encoding="utf-8")
        _git(repo, "commit", "-q", "-am", "code")
        assert common.compute_source_tree_sha("HEAD", "python") != before

    def test_markdown_and_tests_docs_are_excluded(self, repo: Path) -> None:
        before = common.compute_source_tree_sha("HEAD", "python")
        (repo / "core" / "README.md").write_text("# changed doc\n", encoding="utf-8")
        (repo / "tests" / "docs" / "note.py").write_text("DOC = 2\n", encoding="utf-8")
        _git(repo, "commit", "-q", "-am", "docs only")
        assert common.compute_source_tree_sha("HEAD", "python") == before

    def test_rust_domain_is_isolated_from_python_changes(self, repo: Path) -> None:
        before = common.compute_source_tree_sha("HEAD", "rust")
        (repo / "core" / "a.py").write_text("print('py')\n", encoding="utf-8")
        _git(repo, "commit", "-q", "-am", "py only")
        assert common.compute_source_tree_sha("HEAD", "rust") == before
        (repo / "sidecars" / "qtrading-pg-sidecar" / "src" / "run.rs").write_text(
            "fn main() { 1; }\n", encoding="utf-8"
        )
        _git(repo, "commit", "-q", "-am", "rust")
        assert common.compute_source_tree_sha("HEAD", "rust") != before

    def test_unknown_domain_raises(self, repo: Path) -> None:
        with pytest.raises(common.RatchetError, match="未知指纹域"):
            common.compute_source_tree_sha("HEAD", "java")

    def test_bad_rev_raises(self, repo: Path) -> None:
        with pytest.raises(common.RatchetError, match="不可解析"):
            common.compute_source_tree_sha("no-such-rev", "python")


class TestAtomicWriteText:
    def test_writes_new_file_without_leftover_temp(self, repo: Path) -> None:
        target = repo / "out" / "baseline.json"
        common.atomic_write_text(target, '{"a": 1}\n')
        assert target.read_text(encoding="utf-8") == '{"a": 1}\n'
        assert sorted(path.name for path in target.parent.iterdir()) == ["baseline.json"]

    def test_replaces_existing_content(self, repo: Path) -> None:
        target = repo / "baseline.json"
        target.write_text("old\n", encoding="utf-8")
        common.atomic_write_text(target, "new\n")
        assert target.read_text(encoding="utf-8") == "new\n"


class TestQuantizeWatermarkBp:
    def test_raise_quantizes_to_step_and_caps(self) -> None:
        # (9240 - 20) // 50 * 50 = 9200；低于封顶 9500，取 9200
        assert (
            common.quantize_watermark_bp(9240, 9000, noise_margin_bp=20, step_bp=50, cap_bp=9500, hard_floor_bp=8000)
            == 9200
        )

    def test_measured_above_cap_is_clamped(self) -> None:
        assert (
            common.quantize_watermark_bp(9840, 8000, noise_margin_bp=20, step_bp=50, cap_bp=9500, hard_floor_bp=8000)
            == 9500
        )

    def test_existing_watermark_never_drops(self) -> None:
        # (8010 - 20) // 50 * 50 = 7950 → 硬底线 8000；已有水位 8500 更高，保持 8500
        assert (
            common.quantize_watermark_bp(8010, 8500, noise_margin_bp=20, step_bp=50, cap_bp=9500, hard_floor_bp=8000)
            == 8500
        )

    def test_measured_below_floor_is_lifted_to_floor(self) -> None:
        assert (
            common.quantize_watermark_bp(7500, 0, noise_margin_bp=20, step_bp=50, cap_bp=9500, hard_floor_bp=8000)
            == 8000
        )

    def test_invalid_step_raises(self) -> None:
        with pytest.raises(common.RatchetError, match="step_bp"):
            common.quantize_watermark_bp(9000, 0, noise_margin_bp=20, step_bp=0, cap_bp=9500, hard_floor_bp=8000)


class TestWatermarkSatisfied:
    ENTRY = {"bp": 9500, "missing": 2}

    def test_absent_entry_always_passes(self) -> None:
        assert common.watermark_satisfied(0, 10_000, None) is True

    def test_bp_branch_passes(self) -> None:
        assert common.watermark_satisfied(9500, 99, self.ENTRY) is True

    def test_missing_branch_passes_when_bp_below(self) -> None:
        assert common.watermark_satisfied(9400, 2, self.ENTRY) is True

    def test_both_branches_fail_blocks(self) -> None:
        assert common.watermark_satisfied(9499, 3, self.ENTRY) is False


class TestI18nDeadKeys:
    """S3-4：死键扫描口径与基线收缩（测试与 CI 共用的纯函数 / CLI）。"""

    def _root(self, tmp_path: Path, keys: list[str], sources: dict[str, str]) -> Path:
        locale = tmp_path / "locales" / "zh_CN" / "strings.json"
        locale.parent.mkdir(parents=True)
        locale.write_text(json.dumps({key: key for key in keys}, ensure_ascii=False), encoding="utf-8")
        for rel, content in sources.items():
            target = tmp_path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return tmp_path

    def _baseline(self, tmp_path: Path, keys: list[str], **extra: object) -> Path:
        path = tmp_path / "baseline.json"
        path.write_text(json.dumps({"count": len(keys), "keys": keys, **extra}), encoding="utf-8")
        return path

    def _snapshot(self, path: Path, keys: list[str], **overrides: object) -> Path:
        """按 ``_dump_i18n_snapshot`` 的真实 schema 落盘快照（非 monkeypatch 伪造返回值）。"""
        document: dict[str, object] = {
            "schema_version": 1,
            "metric": common.I18N_SNAPSHOT_METRIC,
            "source_sha": "b" * 40,
            "source_tree_sha": "c" * 64,
            "pyproject_sha256": "",
            "data": {"keys": keys},
        }
        document.update(overrides)
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def test_collect_unreferenced_respects_prefix_and_allowlist(self, tmp_path: Path) -> None:
        root = self._root(
            tmp_path,
            ["used_key", "dead_key", "col_dynamic", "init_step_1"],
            {"ui/view.py": 'I18n.get("used_key")\n'},
        )
        zh_keys, unreferenced = common.collect_unreferenced_i18n_keys(root)
        assert zh_keys == {"used_key", "dead_key", "col_dynamic", "init_step_1"}
        # 前缀豁免 col_ / 精确白名单 init_step_1 都不计入死键
        assert unreferenced == {"dead_key"}

    def test_load_baseline_rejects_count_drift(self, tmp_path: Path) -> None:
        path = tmp_path / "broken.json"
        path.write_text(json.dumps({"count": 3, "keys": ["a"]}), encoding="utf-8")
        with pytest.raises(common.RatchetError, match="count"):
            common.load_i18n_baseline(path)

    def test_growth_violations(self) -> None:
        assert common.i18n_growth_violations({"a"}, {"a"}) == []
        violations = common.i18n_growth_violations({"a"}, {"a", "b"})
        assert violations
        assert "新增死键 1 个" in violations[0]

    def test_shrink_keeps_only_still_dead_keys(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = self._root(tmp_path, ["dead_key", "recovered_key"], {"ui/view.py": 'I18n.get("recovered_key")\n'})
        monkeypatch.setattr(common, "ROOT", root)
        baseline = self._baseline(tmp_path, ["dead_key", "recovered_key", "faded_key"])
        assert common.run_i18n_shrink(baseline, snapshot=None, expected_sha=None, expected_tree_sha=None) == 0
        keys, count = common.load_i18n_baseline(baseline)
        assert keys == {"dead_key"}
        assert count == 1

    def test_shrink_refuses_growth(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = self._root(tmp_path, ["dead_key"], {})
        monkeypatch.setattr(common, "ROOT", root)
        baseline = self._baseline(tmp_path, [])
        assert common.run_i18n_shrink(baseline, snapshot=None, expected_sha=None, expected_tree_sha=None) == 1
        assert common.load_i18n_baseline(baseline) == (set(), 0)

    def test_shrink_ignores_expected_sha_drift(self, tmp_path: Path) -> None:
        """P0-3：键集合零变化时 ``--expected-sha`` 漂移不得刷新 ``baseline_commit``（幂等不写盘）。

        原实现把 ``target_commit != previous_commit`` 也算作变化，导致每次 push ``main``
        都改写一行 ``baseline_commit`` → ``chore/test-baselines-shrink`` 自动 PR 死循环。
        """
        baseline = self._baseline(tmp_path, ["dead_key"], baseline_commit="a" * 40)
        snapshot = self._snapshot(tmp_path / "snapshot.json", ["dead_key"])
        before_bytes = baseline.read_bytes()
        before_mtime = baseline.stat().st_mtime_ns
        assert common.run_i18n_shrink(baseline, snapshot=snapshot, expected_sha="b" * 40, expected_tree_sha=None) == 0
        assert baseline.read_bytes() == before_bytes, "零变化不得重写基线（内容必须字节相同）"
        assert baseline.stat().st_mtime_ns == before_mtime, "零变化不得重写基线（mtime 必须不变）"
        assert json.loads(baseline.read_text(encoding="utf-8"))["baseline_commit"] == "a" * 40

    def test_shrink_ignores_key_order_only(self, tmp_path: Path) -> None:
        """键集合相同、仅文件内顺序不同 → 不写盘（避免排序差异制造 diff）。"""
        baseline = self._baseline(tmp_path, ["z_key", "a_key"], baseline_commit="a" * 40)
        snapshot = self._snapshot(tmp_path / "snapshot.json", ["a_key", "z_key"])
        before_bytes = baseline.read_bytes()
        assert common.run_i18n_shrink(baseline, snapshot=snapshot, expected_sha="b" * 40, expected_tree_sha=None) == 0
        assert baseline.read_bytes() == before_bytes

    def test_shrink_advances_commit_on_real_shrink(self, tmp_path: Path) -> None:
        """真实收缩：正常写盘并把 ``baseline_commit`` 推进到 ``--expected-sha``。"""
        baseline = self._baseline(tmp_path, ["dead_key", "recovered_key"], baseline_commit="a" * 40)
        snapshot = self._snapshot(tmp_path / "snapshot.json", ["dead_key"])
        assert common.run_i18n_shrink(baseline, snapshot=snapshot, expected_sha="b" * 40, expected_tree_sha=None) == 0
        document = json.loads(baseline.read_text(encoding="utf-8"))
        assert document["keys"] == ["dead_key"]
        assert document["count"] == 1
        assert document["baseline_commit"] == "b" * 40

    def test_shrink_writes_past_commit_drift(self, tmp_path: Path) -> None:
        """P1-1：commit 前进（纯文档 PR 合入）不得阻止写回，锚点取快照自带的 ``source_sha``。

        原实现把 ``source_sha != --expected-sha`` 当作陈旧，导致整体覆盖率基线写入而 i18n
        死键基线静默跳过（双基线分裂）。
        """
        baseline = self._baseline(tmp_path, ["dead_key", "recovered_key"], baseline_commit="a" * 40)
        snapshot = self._snapshot(tmp_path / "snapshot.json", ["dead_key"], source_sha="d" * 40)
        assert common.run_i18n_shrink(baseline, snapshot=snapshot, expected_sha=None, expected_tree_sha="c" * 64) == 0
        document = json.loads(baseline.read_text(encoding="utf-8"))
        assert document["keys"] == ["dead_key"], "源码树一致必须真实收缩"
        assert document["baseline_commit"] == "d" * 40, "锚点必须取快照自带的实测提交"

    def test_shrink_expected_sha_override_is_anchor_only(self, tmp_path: Path) -> None:
        """``--expected-sha`` 只作锚点覆盖，不再参与新鲜度判定。"""
        baseline = self._baseline(tmp_path, ["dead_key", "recovered_key"], baseline_commit="a" * 40)
        snapshot = self._snapshot(tmp_path / "snapshot.json", ["dead_key"], source_sha="d" * 40)
        assert (
            common.run_i18n_shrink(baseline, snapshot=snapshot, expected_sha="e" * 40, expected_tree_sha="c" * 64) == 0
        )
        document = json.loads(baseline.read_text(encoding="utf-8"))
        assert document["keys"] == ["dead_key"]
        assert document["baseline_commit"] == "e" * 40

    def test_shrink_skips_on_stale_tree(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """真陈旧（源码树指纹不同）仍安全跳过并给出明确提示。"""
        baseline = self._baseline(tmp_path, ["dead_key", "recovered_key"], baseline_commit="a" * 40)
        snapshot = self._snapshot(tmp_path / "snapshot.json", ["dead_key"], source_sha="d" * 40)
        before = baseline.read_text(encoding="utf-8")
        assert common.run_i18n_shrink(baseline, snapshot=snapshot, expected_sha=None, expected_tree_sha="e" * 64) == 0
        assert baseline.read_text(encoding="utf-8") == before
        out = capsys.readouterr().out
        assert "::warning::" in out
        assert "source_tree_sha" in out

    def test_check_blocks_new_dead_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = self._root(tmp_path, ["dead_key"], {})
        monkeypatch.setattr(common, "ROOT", root)
        baseline = self._baseline(tmp_path, [])
        assert common.run_i18n_check(baseline) == 1

    def test_check_passes_after_shrink(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = self._root(tmp_path, ["dead_key"], {})
        monkeypatch.setattr(common, "ROOT", root)
        baseline = self._baseline(tmp_path, ["dead_key"])
        assert common.run_i18n_check(baseline) == 0


class TestI18nGuardMainTipSkipsUnmodifiedBaseline:
    """P0-2：未改动死键基线的 PR 不得因 main 侧收缩而误红（D6：head != base 才比对 tip）。

    回归背景：``--i18n-guard`` 原先无条件比对 ``--main-tip``，main 上任意一次死键收缩后，
    所有尚未 rebase 的在途 PR（哪怕只改 1 行文档）在常驻 ``coverage-ratchet-guard`` 上
    100% 误红。用例在 ``repo`` 夹具的真实 git 仓库里构造 base / tip 两代基线。
    """

    def _commit_baseline(self, repo: Path, keys: list[str], message: str) -> str:
        path = repo / common.I18N_BASELINE_DEFAULT
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"count": len(keys), "keys": keys}), encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", message)
        return _git(repo, "rev-parse", "HEAD").strip()

    def _restore(self, repo: Path, keys: list[str]) -> Path:
        path = repo / common.I18N_BASELINE_DEFAULT
        path.write_text(json.dumps({"count": len(keys), "keys": keys}), encoding="utf-8")
        return path

    def test_unmodified_baseline_skips_main_tip(self, repo: Path) -> None:
        base = self._commit_baseline(repo, ["dead_a", "dead_b"], "base")
        tip = self._commit_baseline(repo, ["dead_a"], "main shrink")
        # 在途 PR 未改动基线：工作区内容与 base 完全一致
        path = self._restore(repo, ["dead_a", "dead_b"])
        assert common.run_i18n_guard(path, base, tip) == 0, "未改动基线的 PR 不得因 main 侧收缩而误红"

    def test_modified_baseline_still_blocks_stale_key(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        base = self._commit_baseline(repo, ["keep_key", "stale_key", "pr_dropped_key"], "base")
        tip = self._commit_baseline(repo, ["keep_key", "pr_dropped_key"], "main shrink")
        # PR 确实改了基线（自行收缩 pr_dropped_key），但仍残留 main 已清理的 stale_key → 必须阻断
        path = self._restore(repo, ["keep_key", "stale_key"])
        assert common.run_i18n_guard(path, base, tip) == 1
        assert "main-tip" in capsys.readouterr().err
