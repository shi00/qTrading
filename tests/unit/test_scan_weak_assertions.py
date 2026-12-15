"""Tests for scripts/scan_weak_assertions.py 弱断言扫描与增量门禁。

验证：
- 弱断言扫描核心逻辑（assert True / assert 1 / 空 test / Mock 弱断言）
- 带理由白名单（`# noqa: weak-assertion <reason>`）识别
- baseline 文件加载/序列化
- --base diff 模式：新增弱断言被检测
- baseline 数量只能下降不能上升（git ref 对比）
- --update-baseline 模式：用当前扫描结果覆盖 baseline
"""

import json
import sys
from datetime import date
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.meta]

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from scan_weak_assertions import (  # noqa: E402 - sys.path 注入后导入
    ScanInputError,
    WeakAssertion,
    check_baseline_kpi,
    check_baseline_shrink,
    compute_new_issues,
    is_whitelisted,
    load_baseline,
    make_signature,
    save_baseline,
    scan_directory,
    scan_file,
)


# ============================================================================
# 工具：构造临时测试目录
# ============================================================================


def _write_test_file(root: Path, rel: str, content: str) -> Path:
    """在 root 下创建 rel 路径的测试文件，返回绝对路径。"""
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _baseline_weak_assert(rel_path: str, line_no: int = 2) -> WeakAssertion:
    """构造 weak_assert baseline 条目（签名只取 rel_path / type / 归一化源行）。"""
    return WeakAssertion(
        rel_path=rel_path,
        line_no=line_no,
        issue_type="weak_assert",
        detail="assert True / assert 1",
        source_line="    assert True",
    )


# ============================================================================
# 弱断言扫描核心逻辑
# ============================================================================


class TestScanFile:
    """scan_file 核心检测逻辑。"""

    def test_detects_assert_true(self, tmp_path):
        f = _write_test_file(tmp_path, "test_x.py", "def test_a():\n    assert True\n")
        issues = scan_file(f)
        assert any(i.issue_type == "weak_assert" for i in issues)

    def test_detects_assert_one(self, tmp_path):
        f = _write_test_file(tmp_path, "test_x.py", "def test_a():\n    assert 1\n")
        issues = scan_file(f)
        assert any(i.issue_type == "weak_assert" for i in issues)

    def test_ignores_assert_with_condition(self, tmp_path):
        f = _write_test_file(tmp_path, "test_x.py", "def test_a():\n    x = 1\n    assert x == 1\n")
        issues = scan_file(f)
        assert issues == []

    def test_detects_empty_test_body(self, tmp_path):
        f = _write_test_file(tmp_path, "test_x.py", "def test_a():\n    pass\n")
        issues = scan_file(f)
        assert any(i.issue_type == "empty_test" for i in issues)

    def test_detects_weak_mock_assert(self, tmp_path):
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    m = Mock()\n    m()\n    m.assert_called()\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_mock" for i in issues)

    def test_strong_mock_assert_not_flagged(self, tmp_path):
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    m = Mock()\n    m(1)\n    m.assert_called_with(1)\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_mock" for i in issues)

    def test_scan_file_returns_weak_assertion_with_source_line(self, tmp_path):
        f = _write_test_file(tmp_path, "test_x.py", "def test_a():\n    assert True\n")
        issues = scan_file(f)
        assert len(issues) == 1
        issue = issues[0]
        assert isinstance(issue, WeakAssertion)
        assert issue.line_no == 2
        assert issue.source_line.strip() == "assert True"

    def test_scan_file_syntax_error_fails_closed(self, tmp_path):
        """测试文件语法异常必须 fail-closed（原实现静默跳过该文件 → 可被用来绕过门禁）。"""
        f = _write_test_file(tmp_path, "test_broken.py", "def test_a(:\n    assert True\n")
        with pytest.raises(ScanInputError, match="SyntaxError"):
            scan_file(f)

    def test_scan_file_carries_relative_path(self, tmp_path):
        f = _write_test_file(tmp_path, "sub/test_x.py", "def test_a():\n    assert True\n")
        issues = scan_file(f, rel_path="sub/test_x.py")
        assert len(issues) == 1
        assert issues[0].rel_path == "sub/test_x.py"


# ============================================================================
# scan_directory：目录与单文件路径支持
# ============================================================================


class TestScanDirectory:
    """scan_directory 对目录与单文件路径的扫描行为。

    回归覆盖：``--path <single_file>`` 模式应能扫描该文件，
    而非返回空列表（root.rglob 对文件路径返回空迭代器的 bug 修复）。
    """

    def test_scan_directory_scans_subdir_test_files(self, tmp_path):
        """目录模式：rglob 递归扫描所有 test_*.py。"""
        _write_test_file(tmp_path, "test_a.py", "def test_a():\n    assert True\n")
        _write_test_file(tmp_path, "sub/test_b.py", "def test_b():\n    assert 1\n")
        issues = scan_directory(tmp_path)
        assert len(issues) == 2

    def test_scan_directory_handles_single_file_path(self, tmp_path):
        """单文件模式：root 为文件时应直接扫描该文件，不返回空列表。

        Regression: ``Path.rglob`` 对文件路径返回空迭代器，
        导致 ``--path tests/unit/x.py`` 报告 0 处弱断言。
        """
        f = _write_test_file(tmp_path, "test_x.py", "def test_a():\n    assert True\n")
        issues = scan_directory(f)
        assert len(issues) == 1
        assert issues[0].rel_path == "test_x.py"

    def test_scan_directory_single_file_preserves_filename_as_rel_path(self, tmp_path):
        """单文件模式：rel_path 使用文件名（不报绝对路径）。"""
        f = _write_test_file(tmp_path, "test_unique.py", "def test_a():\n    assert True\n")
        issues = scan_directory(f)
        assert issues[0].rel_path == "test_unique.py"


# ============================================================================
# 白名单（行内 noqa）
# ============================================================================


class TestWhitelist:
    """`# noqa: weak-assertion <reason>` 行内白名单。"""

    def test_whitelisted_with_reason(self):
        line = "    assert True  # noqa: weak-assertion guard for smoke test"
        assert is_whitelisted(line) is True

    def test_whitelisted_with_multi_word_reason(self):
        line = "    assert True  # noqa: weak-assertion smoke guard"
        assert is_whitelisted(line) is True

    def test_not_whitelisted_without_reason(self):
        line = "    assert True  # noqa: weak-assertion"
        assert is_whitelisted(line) is False

    def test_not_whitelisted_without_comment(self):
        line = "    assert True"
        assert is_whitelisted(line) is False

    def test_not_whitelisted_unrelated_noqa(self):
        line = "    assert True  # noqa: E501"
        assert is_whitelisted(line) is False

    def test_scan_file_skips_whitelisted(self, tmp_path):
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    assert True  # noqa: weak-assertion smoke guard\n",
        )
        issues = scan_file(f)
        assert issues == []


# ============================================================================
# 签名
# ============================================================================


class TestSignature:
    """make_signature 生成 (rel_path, type, normalized_line) 三元组。"""

    def test_signature_strips_and_lowercases(self):
        sig = make_signature("tests/test_x.py", "weak_assert", "    assert True\n")
        assert sig == ("tests/test_x.py", "weak_assert", "assert true")

    def test_signature_stable_across_indentation(self):
        sig1 = make_signature("a.py", "weak_assert", "    assert True")
        sig2 = make_signature("a.py", "weak_assert", "\tassert True\n")
        assert sig1 == sig2


# ============================================================================
# baseline 加载与保存
# ============================================================================


class TestBaseline:
    """load_baseline / save_baseline 往返。"""

    def test_save_and_load_roundtrip(self, tmp_path):
        entries = [
            WeakAssertion(
                rel_path="tests/test_a.py",
                line_no=2,
                issue_type="weak_assert",
                detail="assert True / assert 1",
                source_line="    assert True",
            )
        ]
        path = tmp_path / "baseline.json"
        save_baseline(path, entries)
        assert path.exists()
        loaded = load_baseline(path)
        assert len(loaded) == 1
        assert loaded[0].rel_path == "tests/test_a.py"
        assert loaded[0].issue_type == "weak_assert"
        assert loaded[0].source_line.strip() == "assert True"

    def test_baseline_file_includes_total_field(self, tmp_path):
        entries = [
            WeakAssertion(
                rel_path="tests/test_a.py",
                line_no=2,
                issue_type="weak_assert",
                detail="d",
                source_line="    assert True",
            ),
            WeakAssertion(
                rel_path="tests/test_b.py",
                line_no=5,
                issue_type="empty_test",
                detail="d",
                source_line="    pass",
            ),
        ]
        path = tmp_path / "baseline.json"
        save_baseline(path, entries)
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["version"] == 1
        assert data["total"] == 2
        assert len(data["entries"]) == 2

    def test_load_baseline_missing_file_raises(self, tmp_path):
        """基线缺失必须 fail-closed（原实现静默返回空列表 = 等同无基线）。"""
        with pytest.raises(ScanInputError, match="不存在"):
            load_baseline(tmp_path / "nonexistent.json")

    def test_load_baseline_invalid_json_raises(self, tmp_path):
        """基线 JSON 损坏必须 fail-closed，不得退化为「无基线」。"""
        path = tmp_path / "bad.json"
        path.write_text("not json", encoding="utf-8")
        with pytest.raises(ScanInputError, match="JSON 损坏"):
            load_baseline(path)

    def test_load_baseline_total_entries_mismatch_raises(self, tmp_path):
        """total 与 entries 数量不一致（篡改/半写坏）必须 fail-closed。"""
        path = tmp_path / "baseline.json"
        path.write_text(json.dumps({"version": 2, "total": 5, "entries": []}), encoding="utf-8")
        with pytest.raises(ScanInputError, match="不一致"):
            load_baseline(path)

    def test_load_baseline_entry_missing_source_line_raises(self, tmp_path):
        """条目缺少签名必需字段（source_line）必须 fail-closed，不得静默当空签名。"""
        path = tmp_path / "baseline.json"
        path.write_text(
            json.dumps({"entries": [{"file": "unit/test_x.py", "line": 2, "type": "weak_assert"}]}),
            encoding="utf-8",
        )
        with pytest.raises(ScanInputError, match="source_line"):
            load_baseline(path)

    def test_save_baseline_preserves_kpi_metadata(self, tmp_path):
        """写回不得抹掉下降 KPI 元数据（target_total / target_date / created_at / policy / stages）。"""
        path = tmp_path / "baseline.json"
        original = {
            "version": 2,
            "total": 1,
            "entries": [{"file": "unit/test_a.py", "line": 2, "type": "weak_assert", "source_line": "assert True"}],
            "baseline_count": 776,
            "target_total": 700,
            "target_date": "2026-11-30",
            "created_at": "2026-08-26",
            "policy": "每季度下降不少于 10%",
            "stages": [
                {"date": "2027-03-31", "target": 900},
                {"date": "2027-09-30", "target": 700},
            ],
        }
        path.write_text(json.dumps(original), encoding="utf-8")

        save_baseline(path, load_baseline(path))

        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["baseline_count"] == 776
        assert data["target_total"] == 700
        assert data["target_date"] == "2026-11-30"
        assert data["created_at"] == "2026-08-26"
        assert data["policy"] == "每季度下降不少于 10%"
        assert data["stages"] == original["stages"]
        assert data["version"] == 2

    def test_save_baseline_appends_growth_audit_entry(self, tmp_path):
        """growth_audit 审计条目追加写入，历史条目保留。"""
        path = tmp_path / "baseline.json"
        save_baseline(
            path,
            [],
            growth_audit_entry={"to_total": 0, "reason": "r1", "approved_by": "a", "pr": "#1"},
        )
        save_baseline(
            path,
            [],
            growth_audit_entry={"to_total": 3, "reason": "r2", "approved_by": "a", "pr": "#2"},
        )
        data = json.loads(path.read_text(encoding="utf-8"))
        assert [entry["to_total"] for entry in data["growth_audit"]] == [0, 3]
        assert "growth_justification" not in data


# ============================================================================
# --base diff 模式：新增检测
# ============================================================================


class TestDiffMode:
    """scan_directory + baseline 对比，识别新增弱断言。"""

    def test_diff_detects_new_weak_assertion(self, tmp_path):
        _write_test_file(tmp_path, "test_new.py", "def test_a():\n    assert True\n")
        # baseline 为空
        new_issues = _diff(tmp_path, baseline_entries=[])
        assert len(new_issues) == 1
        assert new_issues[0].rel_path == "test_new.py"

    def test_diff_ignores_existing_in_baseline(self, tmp_path):
        _write_test_file(tmp_path, "test_x.py", "def test_a():\n    assert True\n")
        baseline = [
            WeakAssertion(
                rel_path="test_x.py",
                line_no=2,
                issue_type="weak_assert",
                detail="d",
                source_line="    assert True",
            )
        ]
        new_issues = _diff(tmp_path, baseline)
        assert new_issues == []

    def test_duplicate_instance_of_baselined_signature_flagged(self, tmp_path):
        """M1-3 契约：baseline×1 / current×2（同文件不同测试同文本）→ 1 条新增。

        增量判定升级为 Counter 出现次数配额：同一签名的出现次数超过 baseline
        配额即阻断，「复制一份已基线化的弱断言」不再逃逸（原 set 差集语义）。
        行号不参与签名，因此这里新增的是第 2 个实例（L6），baseline 的 L2 实例仍被承认。
        同时断言 baseline 文件未被写回/扩张，避免用 baseline 增长掩盖新增。
        """
        _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    assert True\n\n\ndef test_b():\n    assert True\n",
        )
        baseline_path = tmp_path / "baseline.json"
        save_baseline(baseline_path, [_baseline_weak_assert("test_x.py")])
        before = baseline_path.read_text(encoding="utf-8")
        baseline = load_baseline(baseline_path)

        current = scan_directory(tmp_path)
        assert len(current) == 2
        assert [issue.line_no for issue in current] == [2, 6]
        assert make_signature(current[0].rel_path, current[0].issue_type, current[0].source_line) == make_signature(
            current[1].rel_path, current[1].issue_type, current[1].source_line
        )

        new_issues = compute_new_issues(current=current, baseline=baseline)
        assert len(new_issues) == 1
        assert new_issues[0].line_no == 6
        # 纯比较：baseline 文件内容与条目数均不变（不以扩张 baseline 掩盖新增）
        assert baseline_path.read_text(encoding="utf-8") == before
        assert len(load_baseline(baseline_path)) == 1

    def test_two_baseline_entries_two_instances_not_flagged(self, tmp_path):
        """Counter 配额：baseline×2 / current×2 → 0 条新增（配额用尽，未超量）。"""
        _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    assert True\n\n\ndef test_b():\n    assert True\n",
        )
        baseline = [
            _baseline_weak_assert("test_x.py", line_no=2),
            _baseline_weak_assert("test_x.py", line_no=6),
        ]
        new_issues = _diff(tmp_path, baseline)
        assert new_issues == []

    def test_baseline_instances_shrink_not_flagged(self, tmp_path):
        """Counter 配额：baseline×2 / current×1 → 0 条新增（baseline 减少不算新增）。"""
        _write_test_file(tmp_path, "test_x.py", "def test_a():\n    assert True\n")
        baseline = [
            _baseline_weak_assert("test_x.py", line_no=2),
            _baseline_weak_assert("test_x.py", line_no=6),
        ]
        new_issues = _diff(tmp_path, baseline)
        assert new_issues == []

    def test_same_text_in_different_file_still_matched_separately(self, tmp_path):
        """rel_path 参与签名：不同文件的同文本弱断言分别匹配，不被集合语义错误去重。"""
        _write_test_file(tmp_path, "test_a.py", "def test_a():\n    assert True\n")
        _write_test_file(tmp_path, "test_b.py", "def test_b():\n    assert True\n")
        baseline = [_baseline_weak_assert("test_a.py")]
        new_issues = _diff(tmp_path, baseline)
        assert len(new_issues) == 1
        assert new_issues[0].rel_path == "test_b.py"

    def test_diff_ignores_whitelisted(self, tmp_path):
        _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    assert True  # noqa: weak-assertion smoke\n",
        )
        new_issues = _diff(tmp_path, baseline_entries=[])
        assert new_issues == []

    def test_diff_line_drift_tolerant(self, tmp_path):
        """行号漂移不影响识别（按签名匹配）。"""
        _write_test_file(
            tmp_path,
            "test_x.py",
            "# comment\n# comment\n# comment\ndef test_a():\n    assert True\n",
        )
        baseline = [
            WeakAssertion(
                rel_path="test_x.py",
                line_no=2,  # 旧行号
                issue_type="weak_assert",
                detail="d",
                source_line="    assert True",
            )
        ]
        new_issues = _diff(tmp_path, baseline)
        assert new_issues == []

    def test_diff_reports_multiple_new(self, tmp_path):
        _write_test_file(
            tmp_path,
            "test_a.py",
            "def test_a():\n    assert True\n",
        )
        _write_test_file(
            tmp_path,
            "test_b.py",
            "def test_b():\n    assert 1\n",
        )
        new_issues = _diff(tmp_path, baseline_entries=[])
        assert len(new_issues) == 2


def _diff(root: Path, baseline_entries: list) -> list:
    """辅助：扫描 root 并对比 baseline，返回新增列表。"""
    from scan_weak_assertions import compute_new_issues

    current = scan_directory(root)
    return compute_new_issues(current=current, baseline=baseline_entries)


# ============================================================================
# baseline 数量只能下降
# ============================================================================


class TestBaselineShrink:
    """check_baseline_shrink：对比当前 baseline 与 git ref 旧 baseline。"""

    def test_shrink_ok_when_total_equal(self, tmp_path, monkeypatch):
        path = tmp_path / "baseline.json"
        save_baseline(
            path,
            [
                WeakAssertion(
                    rel_path="a.py",
                    line_no=1,
                    issue_type="weak_assert",
                    detail="d",
                    source_line="assert True",
                )
            ],
        )
        # mock git show 返回同样 total 的 baseline
        old_content = json.dumps({"version": 1, "total": 1, "entries": []})
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: old_content,
        )
        ok, current_total, old_total = check_baseline_shrink(path, ref="origin/main")
        assert ok is True
        assert current_total == 1
        assert old_total == 1

    def test_shrink_ok_when_total_decreased(self, tmp_path, monkeypatch):
        path = tmp_path / "baseline.json"
        save_baseline(path, [])  # 当前 0
        old_content = json.dumps({"version": 1, "total": 3, "entries": []})
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: old_content,
        )
        ok, current_total, old_total = check_baseline_shrink(path, ref="origin/main")
        assert ok is True
        assert current_total == 0
        assert old_total == 3

    def test_shrink_fails_when_total_increased(self, tmp_path, monkeypatch):
        path = tmp_path / "baseline.json"
        save_baseline(
            path,
            [
                WeakAssertion(
                    rel_path="a.py",
                    line_no=1,
                    issue_type="weak_assert",
                    detail="d",
                    source_line="assert True",
                ),
                WeakAssertion(
                    rel_path="b.py",
                    line_no=2,
                    issue_type="weak_assert",
                    detail="d",
                    source_line="assert 1",
                ),
            ],
        )  # 当前 2
        old_content = json.dumps({"version": 1, "total": 1, "entries": []})
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: old_content,
        )
        ok, current_total, old_total = check_baseline_shrink(path, ref="origin/main")
        assert ok is False
        assert current_total == 2
        assert old_total == 1

    def test_shrink_local_mode_skips_when_git_unavailable(self, tmp_path, monkeypatch):
        """本地默认模式（未传 --require-baseline-ref）：ref 不可用时跳过并返回 old_total=-1。"""
        path = tmp_path / "baseline.json"
        save_baseline(path, [])
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: None,
        )
        ok, current_total, old_total = check_baseline_shrink(path, ref="origin/main")
        # 本地跳过：ok=True、old_total=-1 表示未取得比较基准（CI 模式会 exit 2）
        assert ok is True
        assert current_total == 0
        assert old_total == -1

    def test_shrink_require_ref_fails_closed_when_git_unavailable(self, tmp_path, monkeypatch):
        """CI 模式（--require-baseline-ref）：ref 不可用必须 fail-closed 抛 ScanInputError。"""
        path = tmp_path / "baseline.json"
        save_baseline(path, [])
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: None,
        )
        with pytest.raises(ScanInputError, match="无法读取 git ref"):
            check_baseline_shrink(path, ref="origin/main", require_ref=True)

    def test_shrink_require_ref_fails_closed_when_baseline_corrupt(self, tmp_path, monkeypatch):
        """当前 baseline 损坏时，两种模式都必须 fail-closed（不静默当作空基线）。"""
        path = tmp_path / "baseline.json"
        path.write_text("{ corrupted", encoding="utf-8")
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: json.dumps({"version": 1, "total": 1, "entries": []}),
        )
        with pytest.raises(ScanInputError, match="JSON 损坏"):
            check_baseline_shrink(path, ref="origin/main")

    def test_shrink_require_ref_fails_closed_when_ref_baseline_corrupt(self, tmp_path, monkeypatch):
        """git ref 中的旧 baseline 损坏同样 fail-closed，不得退化为「跳过收缩检查」。"""
        path = tmp_path / "baseline.json"
        save_baseline(path, [])
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: "not json",
        )
        with pytest.raises(ScanInputError, match="JSON 损坏"):
            check_baseline_shrink(path, ref="origin/main", require_ref=True)

    def _write_growth_baseline(self, tmp_path: Path, audit: list[dict[str, object]]) -> Path:
        """写含 2 条条目（total=2）与给定 growth_audit 的 baseline。"""
        path = tmp_path / "baseline.json"
        save_baseline(
            path,
            [
                WeakAssertion(
                    rel_path="a.py",
                    line_no=1,
                    issue_type="weak_assert",
                    detail="d",
                    source_line="assert True",
                ),
                WeakAssertion(
                    rel_path="b.py",
                    line_no=2,
                    issue_type="weak_assert",
                    detail="d",
                    source_line="assert 1",
                ),
            ],
        )
        data = json.loads(path.read_text(encoding="utf-8"))
        if audit:
            data["growth_audit"] = audit
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_shrink_allows_growth_with_new_growth_audit_entry(self, tmp_path, monkeypatch):
        """一次性增长授权：本次新增 to_total == current_total 的完整审计条目时放行。"""
        path = self._write_growth_baseline(
            tmp_path,
            [
                {
                    "to_total": 2,
                    "reason": "扫描器 BUG 修复后浮现的存量弱断言",
                    "approved_by": "架构维护者",
                    "pr": "#2810",
                }
            ],
        )
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: json.dumps({"version": 2, "total": 1, "entries": []}),
        )
        ok, current_total, old_total = check_baseline_shrink(path, ref="origin/main", require_ref=True)
        assert ok is True
        assert current_total == 2
        assert old_total == 1

    def test_shrink_rejects_reused_growth_audit_entry(self, tmp_path, monkeypatch):
        """历史审计条目（ref 中已存在同 to_total）不得重复豁免：杜绝理由永久复用。"""
        audit_entry = {"to_total": 2, "reason": "旧理由", "approved_by": "a", "pr": "#1"}
        path = self._write_growth_baseline(tmp_path, [audit_entry])
        old_content = json.dumps({"version": 2, "total": 1, "entries": [], "growth_audit": [audit_entry]})
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: old_content,
        )
        ok, current_total, old_total = check_baseline_shrink(path, ref="origin/main", require_ref=True)
        assert ok is False
        assert current_total == 2
        assert old_total == 1

    def test_shrink_rejects_growth_audit_with_wrong_to_total(self, tmp_path, monkeypatch):
        """审计条目 to_total 与当前条目数不一致时不授权（不能预先为未来增长占位）。"""
        path = self._write_growth_baseline(
            tmp_path,
            [{"to_total": 99, "reason": "预测性增长", "approved_by": "a", "pr": "#2"}],
        )
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: json.dumps({"version": 2, "total": 1, "entries": []}),
        )
        ok, _, _ = check_baseline_shrink(path, ref="origin/main", require_ref=True)
        assert ok is False

    def test_shrink_rejects_incomplete_growth_audit_entry(self, tmp_path, monkeypatch):
        """审计条目缺 approved_by / reason 为空时不授权（缺字段不算审批）。"""
        path = self._write_growth_baseline(
            tmp_path,
            [
                {"to_total": 2, "reason": "", "approved_by": "", "pr": "#3"},
                {"to_total": 2, "reason": "只有理由"},
            ],
        )
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: json.dumps({"version": 2, "total": 1, "entries": []}),
        )
        ok, _, _ = check_baseline_shrink(path, ref="origin/main", require_ref=True)
        assert ok is False

    def test_shrink_fails_when_growth_without_audit(self, tmp_path, monkeypatch):
        """无审计条目的增长仍失败（顶层 growth_justification 已废弃，不再参与判定）。"""
        path = tmp_path / "baseline.json"
        save_baseline(
            path,
            [
                WeakAssertion(
                    rel_path="a.py",
                    line_no=1,
                    issue_type="weak_assert",
                    detail="d",
                    source_line="assert True",
                ),
                WeakAssertion(
                    rel_path="b.py",
                    line_no=2,
                    issue_type="weak_assert",
                    detail="d",
                    source_line="assert 1",
                ),
            ],
        )
        data = json.loads(path.read_text(encoding="utf-8"))
        data["growth_justification"] = "历史常驻理由不应再生效"
        path.write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: json.dumps({"version": 1, "total": 1, "entries": []}),
        )
        ok, current_total, old_total = check_baseline_shrink(path, ref="origin/main", require_ref=True)
        assert ok is False
        assert current_total == 2
        assert old_total == 1


# ============================================================================
# --update-baseline 模式
# ============================================================================


class TestBaselineKpi:
    """review07-G3: check_baseline_kpi 下降 KPI（WARNING 语义，不阻断）。"""

    def _write_kpi_baseline(self, tmp_path: Path, *, total: int = 776, **overrides) -> Path:
        data: dict = {
            "version": 2,
            "total": total,
            "baseline_count": 776,
            "target_total": 700,
            "target_date": "2026-11-30",
            "created_at": "2026-08-26",
            "policy": "每季度下降不少于 10%（约 76 条），未达标时 CI 输出 WARNING（不阻断）",
            "entries": [],
        }
        data.update(overrides)
        path = tmp_path / "baseline.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_on_track_no_warning(self, tmp_path):
        """目标日期当日：current 略高于起始，仍应在容差内无 warning。"""
        path = self._write_kpi_baseline(tmp_path)
        warnings = check_baseline_kpi(path, current_total=776, now=date(2026, 8, 26))
        assert warnings == []

    def test_behind_schedule_warns(self, tmp_path):
        """过半时间段仍无下降 → 落后 → WARNING（不阻断语义由调用方保证）。"""
        path = self._write_kpi_baseline(tmp_path)
        # 2026-10-15 已过半：期望 ≈ 776 - (776-700)*0.5 ≈ 738
        warnings = check_baseline_kpi(path, current_total=776, now=date(2026, 10, 15))
        assert len(warnings) == 1
        assert "下降进度落后" in warnings[0]

    def test_tolerance_absorbs_small_drift(self, tmp_path):
        """小幅波动（≤容差 10）不报警。"""
        path = self._write_kpi_baseline(tmp_path, baseline_count=776)
        # 2026-10-15 期望 ≈736（776-76*50/96），容差上限 746；当前 745 在容差内不报
        warnings = check_baseline_kpi(path, current_total=745, now=date(2026, 10, 15))
        assert warnings == []

    def test_target_date_passed_checks_target(self, tmp_path):
        """目标日期已过仍高于 target → WARNING。"""
        path = self._write_kpi_baseline(tmp_path)
        warnings = check_baseline_kpi(path, current_total=776, now=date(2026, 12, 15))
        assert len(warnings) == 1

    def test_no_kpi_fields_returns_empty(self, tmp_path):
        """旧版 baseline（无 target_total 字段）兼容：返回空列表。"""
        path = tmp_path / "baseline.json"
        path.write_text(json.dumps({"version": 1, "total": 776, "entries": []}), encoding="utf-8")
        warnings = check_baseline_kpi(path, current_total=776)
        assert warnings == []

    def test_missing_file_returns_empty(self, tmp_path):
        """baseline 文件不存在 → 空列表。"""
        warnings = check_baseline_kpi(tmp_path / "nonexistent.json", current_total=776)
        assert warnings == []


class TestBaselineKpiStages:
    """stages 分阶段里程碑：分段线性插值 + 非法配置 fail-closed。"""

    def _write_staged_baseline(self, tmp_path: Path, **overrides) -> Path:
        data: dict = {
            "version": 2,
            "total": 1062,
            "baseline_count": 1062,
            "target_total": 700,
            "target_date": "2027-09-30",
            "created_at": "2026-12-15",
            "policy": "分阶段里程碑",
            "stages": [
                {"date": "2027-03-31", "target": 900},
                {"date": "2027-06-30", "target": 800},
                {"date": "2027-09-30", "target": 700},
            ],
            "entries": [],
        }
        data.update(overrides)
        path = tmp_path / "baseline.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    # ---- 分段插值语义 ----

    def test_start_point_uses_created_total(self, tmp_path):
        """起点当日期望 = baseline_count（1062），容差 10 内的 1062 不报。"""
        path = self._write_staged_baseline(tmp_path)
        assert check_baseline_kpi(path, current_total=1062, now=date(2026, 12, 15)) == []
        assert len(check_baseline_kpi(path, current_total=1073, now=date(2026, 12, 15))) == 1

    def test_between_stages_interpolates_linearly(self, tmp_path):
        """2027-02-15 距起点 62 天（首段 106 天）：期望 1062-162*62/106≈967.25。"""
        path = self._write_staged_baseline(tmp_path)
        assert check_baseline_kpi(path, current_total=977, now=date(2027, 2, 15)) == []
        assert len(check_baseline_kpi(path, current_total=978, now=date(2027, 2, 15))) == 1

    def test_exact_stage_date_uses_stage_target(self, tmp_path):
        """恰好等于阶段日时取该阶段目标值（900 / 800），不用插值。"""
        path = self._write_staged_baseline(tmp_path)
        assert check_baseline_kpi(path, current_total=910, now=date(2027, 3, 31)) == []
        assert len(check_baseline_kpi(path, current_total=911, now=date(2027, 3, 31))) == 1
        assert check_baseline_kpi(path, current_total=810, now=date(2027, 6, 30)) == []
        assert len(check_baseline_kpi(path, current_total=811, now=date(2027, 6, 30))) == 1

    def test_after_last_stage_holds_final_target(self, tmp_path):
        """晚于末阶段后期望上限固定在 target_total（700），不再插值。"""
        path = self._write_staged_baseline(tmp_path)
        assert check_baseline_kpi(path, current_total=710, now=date(2028, 1, 1)) == []
        assert len(check_baseline_kpi(path, current_total=711, now=date(2028, 1, 1))) == 1

    def test_stage_warning_mentions_stage_schedule(self, tmp_path):
        """落后告警文案说明分阶段里程碑（便于 CI 日志定位）。"""
        path = self._write_staged_baseline(tmp_path)
        warnings = check_baseline_kpi(path, current_total=1062, now=date(2027, 6, 30))
        assert len(warnings) == 1
        assert "分阶段里程碑 3 个" in warnings[0]
        assert "≤900" in warnings[0]

    def test_stages_absent_keeps_linear_interpolation(self, tmp_path):
        """无 stages 时维持起点→终点线性插值（向后兼容旧 baseline）。"""
        data = {
            "version": 2,
            "total": 776,
            "baseline_count": 776,
            "target_total": 700,
            "target_date": "2026-11-30",
            "created_at": "2026-08-26",
            "entries": [],
        }
        path = tmp_path / "linear.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        # 2026-10-15 已过 50/96：期望 ≈776-76*50/96≈736.4，容差上限 746.4
        assert check_baseline_kpi(path, current_total=746, now=date(2026, 10, 15)) == []
        assert len(check_baseline_kpi(path, current_total=747, now=date(2026, 10, 15))) == 1

    # ---- 非法 stages 一律 fail-closed ----

    @pytest.mark.parametrize(
        ("stages", "top", "message"),
        [
            ([], {}, "必须是非空数组"),
            (None, {}, "必须是非空数组"),
            ({"date": "2027-03-31", "target": 900}, {}, "必须是非空数组"),
            ([{"date": "2027-03-31"}], {}, "缺少 date/target"),
            ([{"target": 900}], {}, "缺少 date/target"),
            (["2027-03-31"], {}, "不是 JSON 对象"),
            ([{"date": "not-a-date", "target": 900}], {}, "date 不可解析"),
            ([{"date": "2027-03-31", "target": 0}], {}, "target 必须是正整数"),
            ([{"date": "2027-03-31", "target": -5}], {}, "target 必须是正整数"),
            ([{"date": "2027-03-31", "target": "900"}], {}, "target 必须是正整数"),
            ([{"date": "2026-12-14", "target": 900}], {}, "必须晚于 created_at"),
            ([{"date": "2026-12-15", "target": 900}], {}, "必须晚于 created_at"),
            ([{"date": "2027-03-31", "target": 1062}], {}, "未低于起点"),
            (
                [
                    {"date": "2027-06-30", "target": 800},
                    {"date": "2027-03-31", "target": 900},
                ],
                {},
                "严格升序",
            ),
            (
                [
                    {"date": "2027-03-31", "target": 800},
                    {"date": "2027-06-30", "target": 800},
                    {"date": "2027-09-30", "target": 700},
                ],
                {},
                "必须严格低于前一阶段",
            ),
            (
                [
                    {"date": "2027-03-31", "target": 900},
                    {"date": "2027-06-30", "target": 800},
                ],
                {},
                "与 target_total",
            ),
            (
                [
                    {"date": "2027-03-31", "target": 900},
                    {"date": "2027-06-30", "target": 800},
                    {"date": "2027-08-31", "target": 700},
                ],
                {},
                "与 target_date",
            ),
            (
                [{"date": "2027-03-31", "target": 900}],
                {"target_date": "not-a-date"},
                "KPI 元数据不可解析",
            ),
        ],
    )
    def test_invalid_stages_fail_closed(self, tmp_path, stages, top, message):
        """stages 结构/单调性/终止目标非法时抛 ScanInputError，不得静默关闭 KPI。"""
        path = self._write_staged_baseline(tmp_path, stages=stages, **top)
        with pytest.raises(ScanInputError, match=message):
            check_baseline_kpi(path, current_total=1062, now=date(2027, 6, 30))


class TestUpdateBaseline:
    """--update-baseline 用当前扫描结果覆盖 baseline。"""

    def test_update_writes_current_state(self, tmp_path):
        _write_test_file(tmp_path, "test_a.py", "def test_a():\n    assert True\n")
        _write_test_file(
            tmp_path,
            "test_b.py",
            "def test_b():\n    assert True  # noqa: weak-assertion smoke\n",
        )
        baseline_path = tmp_path / "baseline.json"
        current = scan_directory(tmp_path)
        save_baseline(baseline_path, current)
        loaded = load_baseline(baseline_path)
        # 白名单的不进 baseline（已被允许，不算存量弱断言）
        assert len(loaded) == 1
        assert loaded[0].rel_path == "test_a.py"

    def test_update_overwrites_existing(self, tmp_path):
        baseline_path = tmp_path / "baseline.json"
        # 旧 baseline 有 3 条
        save_baseline(
            baseline_path,
            [
                WeakAssertion(
                    rel_path="old.py",
                    line_no=i,
                    issue_type="weak_assert",
                    detail="d",
                    source_line=f"assert {i}",
                )
                for i in range(3)
            ],
        )
        # 当前只有 1 条
        _write_test_file(tmp_path, "test_new.py", "def test_a():\n    assert True\n")
        current = scan_directory(tmp_path)
        save_baseline(baseline_path, current)
        loaded = load_baseline(baseline_path)
        assert len(loaded) == 1
        assert loaded[0].rel_path == "test_new.py"


# ============================================================================
# 集成测试：main()
# ============================================================================


class TestMainIntegration:
    """main() 命令行入口的集成测试。"""

    def test_main_base_mode_fails_on_new(self, tmp_path, capsys, monkeypatch):
        _write_test_file(tmp_path, "test_new.py", "def test_a():\n    assert True\n")
        baseline_path = tmp_path / "baseline.json"
        save_baseline(baseline_path, [])
        # 跳过 shrink 检查
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: None,
        )
        from scan_weak_assertions import main

        rc = main(
            [
                "--path",
                str(tmp_path),
                "--base",
                str(baseline_path),
            ]
        )
        assert rc == 1
        out = capsys.readouterr().out
        assert "新增" in out or "new" in out.lower()

    def test_main_base_mode_passes_on_clean(self, tmp_path, capsys, monkeypatch):
        _write_test_file(tmp_path, "test_x.py", "def test_a():\n    assert True\n")
        baseline_path = tmp_path / "baseline.json"
        current = scan_directory(tmp_path)
        save_baseline(baseline_path, current)
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: json.dumps({"version": 1, "total": 1, "entries": []}),
        )
        from scan_weak_assertions import main

        rc = main(
            [
                "--path",
                str(tmp_path),
                "--base",
                str(baseline_path),
            ]
        )
        assert rc == 0

    def test_main_base_mode_fails_on_baseline_growth(self, tmp_path, capsys, monkeypatch):
        _write_test_file(tmp_path, "test_x.py", "def test_a():\n    assert True\n")
        _write_test_file(tmp_path, "test_y.py", "def test_b():\n    assert 1\n")
        baseline_path = tmp_path / "baseline.json"
        current = scan_directory(tmp_path)
        save_baseline(baseline_path, current)  # 当前 2
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: json.dumps({"version": 1, "total": 1, "entries": []}),
        )
        from scan_weak_assertions import main

        rc = main(
            [
                "--path",
                str(tmp_path),
                "--base",
                str(baseline_path),
            ]
        )
        assert rc == 1
        out = capsys.readouterr().out
        assert "baseline" in out.lower() or "上升" in out

    def test_main_update_baseline_writes_file(self, tmp_path, capsys):
        _write_test_file(tmp_path, "test_a.py", "def test_a():\n    assert True\n")
        baseline_path = tmp_path / "baseline.json"
        from scan_weak_assertions import main

        rc = main(
            [
                "--path",
                str(tmp_path),
                "--update-baseline",
                str(baseline_path),
            ]
        )
        assert rc == 0
        assert baseline_path.exists()
        loaded = load_baseline(baseline_path)
        assert len(loaded) == 1

    def test_main_update_baseline_preserves_stages_metadata(self, tmp_path, capsys):
        """--update-baseline 覆盖写回时保留 stages 分阶段里程碑（不得被抹除）。"""
        _write_test_file(tmp_path, "test_a.py", "def test_a():\n    assert True\n")
        baseline_path = tmp_path / "baseline.json"
        stages = [
            {"date": "2027-03-31", "target": 900},
            {"date": "2027-09-30", "target": 700},
        ]
        baseline_path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "baseline_count": 1062,
                    "target_total": 700,
                    "target_date": "2027-09-30",
                    "created_at": "2026-12-15",
                    "stages": stages,
                    "total": 0,
                    "entries": [],
                }
            ),
            encoding="utf-8",
        )
        from scan_weak_assertions import main

        rc = main(["--path", str(tmp_path), "--update-baseline", str(baseline_path)])
        assert rc == 0
        data = json.loads(baseline_path.read_text(encoding="utf-8"))
        assert data["stages"] == stages
        assert data["total"] == 1
        assert data["baseline_count"] == 1062

    def test_main_require_baseline_ref_fails_closed_on_fetch_failure(self, tmp_path, capsys, monkeypatch):
        """CI 模式（--require-baseline-ref）：比较基准不可用时退出码 2（fail-closed）。

        覆盖 ci-checks-static 显式 fetch origin/main 失败/浅克隆缺 ref 的场景：
        原实现会跳过 baseline 收缩检查并以 0 通过，等于双层 fail-open 的第一层。
        """
        _write_test_file(tmp_path, "test_x.py", "def test_a():\n    assert True\n")
        baseline_path = tmp_path / "baseline.json"
        save_baseline(baseline_path, scan_directory(tmp_path))
        monkeypatch.setattr(
            "scan_weak_assertions._git_show_file",
            lambda ref, file_rel: None,
        )
        from scan_weak_assertions import main

        rc = main(
            [
                "--path",
                str(tmp_path),
                "--base",
                str(baseline_path),
                "--baseline-ref",
                "origin/main",
                "--require-baseline-ref",
            ]
        )
        assert rc == 2
        assert "fail-closed" in capsys.readouterr().err

    def test_main_base_mode_fails_closed_on_corrupt_baseline(self, tmp_path, capsys):
        """基线损坏时 main() 返回 2，而不是当作空基线放行。"""
        _write_test_file(tmp_path, "test_x.py", "def test_a():\n    assert True\n")
        baseline_path = tmp_path / "baseline.json"
        baseline_path.write_text("{ broken", encoding="utf-8")
        from scan_weak_assertions import main

        rc = main(["--path", str(tmp_path), "--base", str(baseline_path)])
        assert rc == 2
        assert "fail-closed" in capsys.readouterr().err

    def test_main_update_baseline_requires_complete_growth_audit(self, tmp_path, capsys):
        """增长审计字段不完整时拒绝写回（exit 2），不得写入半成品授权条目。"""
        _write_test_file(tmp_path, "test_x.py", "def test_a():\n    assert True\n")
        baseline_path = tmp_path / "baseline.json"
        from scan_weak_assertions import main

        rc = main(
            [
                "--path",
                str(tmp_path),
                "--update-baseline",
                str(baseline_path),
                "--growth-audit-reason",
                "理由",
            ]
        )
        assert rc == 2
        assert not baseline_path.exists()

    def test_main_advisory_mode_still_works(self, tmp_path, capsys):
        """原有 advisory 模式（不带 --strict）应保持向后兼容。"""
        _write_test_file(tmp_path, "test_a.py", "def test_a():\n    assert True\n")
        from scan_weak_assertions import main

        rc = main(["--path", str(tmp_path)])
        # advisory 模式退出码 0（仅警告）
        assert rc == 0


# ============================================================================
# 扩展规则（Task 2.3 新增 4 条）
# ============================================================================


class TestWeakCalledFlag:
    """规则 ①：assert m.called is True / assert m.called。

    Mock.called 是裸布尔标志，不验证调用参数。
    """

    def test_detects_assert_mock_called_is_true(self, tmp_path):
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    m = Mock()\n    m()\n    assert m.called is True\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_called_flag" for i in issues)

    def test_detects_assert_mock_called_alone(self, tmp_path):
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    m = Mock()\n    m()\n    assert m.called\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_called_flag" for i in issues)

    def test_ignores_assert_with_call_args(self, tmp_path):
        """assert m.call_args is not None 不算弱断言（验了 call_args 属性）。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    m = Mock()\n    m(1, 2)\n    assert m.call_args is not None\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_called_flag" for i in issues)


class TestWeakCallCount:
    """规则 ②：assert len(mock.calls) >= 1 / assert len(mock.call_args_list) >= 1。

    仅验证调用次数，不验证参数。
    """

    def test_detects_assert_len_mock_calls_ge_1(self, tmp_path):
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    m = Mock()\n    m()\n    assert len(m.calls) >= 1\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_call_count" for i in issues)

    def test_detects_assert_len_mock_call_args_list(self, tmp_path):
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    m = Mock()\n    m()\n    assert len(m.call_args_list) >= 1\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_call_count" for i in issues)

    def test_ignores_assert_len_with_content_check(self, tmp_path):
        """assert len(m.call_args_list) == 2 + 后续断言 call_args 不算弱断言。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    m = Mock()\n    m(1)\n    m(2)\n    assert len(m.call_args_list) == 2\n    assert m.call_args_list[0] == call(1)\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_call_count" for i in issues)


class TestWeakRaisesOnly:
    """规则 ③：pytest.raises(SomeError) 后无进一步断言。

    仅验证抛异常不验 message/type 细节。
    """

    def test_detects_pytest_raises_no_further_assert(self, tmp_path):
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    with pytest.raises(ValueError):\n        func()\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_raises_only" for i in issues)

    def test_ignores_pytest_raises_with_match(self, tmp_path):
        """pytest.raises(ValueError, match=...) 不算弱断言。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    with pytest.raises(ValueError, match='invalid'):\n        func()\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_raises_only" for i in issues)

    def test_ignores_pytest_raises_with_exception_info_check(self, tmp_path):
        """with pytest.raises(...) as exc_info: + assert str(exc_info.value) 不算弱断言。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n"
            "    with pytest.raises(ValueError) as exc_info:\n"
            "        func()\n"
            "    assert 'invalid' in str(exc_info.value)\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_raises_only" for i in issues)

    def test_detects_pytest_raises_with_unused_as_variable(self, tmp_path):
        """M1-4：``as _``（变量未被后续 assert 引用）仍是弱断言，不能一键绕过。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    with pytest.raises(ValueError) as _:\n        func()\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_raises_only" for i in issues)

    def test_detects_pytest_raises_with_variable_only_used_inside_with(self, tmp_path):
        """as exc_info 但仅在该 with 块内部使用、块后不引用时仍报 weak_raises_only。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    with pytest.raises(ValueError) as exc_info:\n        func(exc_info)\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_raises_only" for i in issues)

    def test_ignores_pytest_raises_with_variable_aliased_then_asserted(self, tmp_path):
        """``error = exc_info.value`` 后断言 error 属强断言（防 alias 形态误报）。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n"
            "    with pytest.raises(ValueError) as exc_info:\n"
            "        func()\n"
            "    error = exc_info.value\n"
            "    assert error.code == 7\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_raises_only" for i in issues)

    def test_ignores_pytest_raises_with_variable_passed_to_assert_helper(self, tmp_path):
        """交给 _expect_error(...) 等断言 helper 属强断言（防 helper 形态误报）。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n"
            "    with pytest.raises(ValueError) as exc_info:\n"
            "        func()\n"
            "    _expect_error(exc_info, ErrorCode.INPUT_INVALID)\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_raises_only" for i in issues)

    def test_ignores_pytest_raises_with_variable_used_in_helper_assert_after(self, tmp_path):
        """后续 assert 引用变量（间接经属性取值）时按强断言处理。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n"
            "    with pytest.raises(ValueError) as err:\n"
            "        func()\n"
            "    assert err.value.args[0] == 'invalid'\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_raises_only" for i in issues)


class TestWeakPrint:
    """规则 ④：print(...) 替代断言。

    测试中用 print 输出而非 assert 验证，属弱断言。
    """

    def test_detects_print_in_test_function(self, tmp_path):
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    result = func()\n    print(result)\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_print" for i in issues)

    def test_ignores_print_in_non_test_function(self, tmp_path):
        """非 test_ 开头函数中的 print 不算弱断言。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def helper():\n    print('debug')\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_print" for i in issues)

    def test_ignores_print_with_assert_following(self, tmp_path):
        """print 后紧跟 assert 的不算弱断言（print 仅作调试输出）。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    result = func()\n    print(result)\n    assert result == 1\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_print" for i in issues)


class TestWeakIsNotNone:
    """规则 ⑤：assert X is not None 作为函数唯一终态（链式非终态除外）。

    仅验证存在性不验证行为/参数的弱断言。注意：``assert X is None`` 是
    验证负向返回值的强断言（如边界测试 ``assert func(None) is None``），
    绝不可被误判为弱断言。
    """

    def test_detects_assert_is_not_none_as_terminal(self, tmp_path):
        """assert X is not None 作为函数唯一终态 → weak_is_not_none。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    result = func()\n    assert result is not None\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_is_not_none" for i in issues)

    def test_ignores_assert_is_none(self, tmp_path):
        """assert X is None 是验证负向返回值的强断言，不应被识别为弱断言。

        Regression: ``_is_is_not_none_assert`` 曾误将 ``ast.Is`` 判定为
        ``is not None`` 形式，导致大量边界测试被误报。
        """
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    result = func(None)\n    assert result is None\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_is_not_none" for i in issues)

    def test_ignores_is_not_none_with_other_assertions(self, tmp_path):
        """函数内还有其他内容断言时，is not None 是前置条件，不算弱断言。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    result = func()\n    assert result is not None\n    assert result.value == 42\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_is_not_none" for i in issues)

    def test_ignores_is_not_none_in_non_test_function(self, tmp_path):
        """非 test_ 开头函数内的 is not None 不算弱断言。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def helper():\n    result = func()\n    assert result is not None\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_is_not_none" for i in issues)

    def test_detects_is_not_none_with_subscript(self, tmp_path):
        """assert obj.attr is not None 作为唯一终态 → weak_is_not_none。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    obj = build()\n    assert obj.attr is not None\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_is_not_none" for i in issues)


class TestAsyncAndScopeAttribution:
    """D15-F06：async 测试函数覆盖，以及断言归属到最近封闭函数。

    Regression: 扫描器此前只收集 ``ast.FunctionDef``，async 测试的空测试体、
    print、``is not None`` 终态均漏扫；``_find_parent_func`` 仅按 lineno
    区间匹配，嵌套 helper 中的 print/断言会被误归到外层 test_ 函数。
    """

    def test_detects_empty_async_test_body(self, tmp_path):
        f = _write_test_file(tmp_path, "test_x.py", "async def test_a():\n    pass\n")
        issues = scan_file(f)
        assert any(i.issue_type == "empty_test" for i in issues)

    def test_detects_weak_print_in_async_test(self, tmp_path):
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "async def test_a():\n    result = await func()\n    print(result)\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_print" for i in issues)

    def test_detects_weak_is_not_none_in_async_test(self, tmp_path):
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "async def test_a():\n    result = await func()\n    assert result is not None\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_is_not_none" for i in issues)

    def test_detects_async_is_not_none_ratio(self, tmp_path):
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "async def test_a():\n    assert a is not None\n    assert b is not None\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_is_not_none_ratio" for i in issues)

    def test_async_call_count_with_content_assertion_not_flagged(self, tmp_path):
        """async 测试内同函数有 call_args 内容断言时，不应报 weak_call_count。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "async def test_a():\n"
            "    m = Mock()\n"
            "    m(1)\n"
            "    assert len(m.call_args_list) == 1\n"
            "    assert m.call_args_list[0] == call(1)\n",
        )
        issues = scan_file(f)
        assert not any(i.issue_type == "weak_call_count" for i in issues)

    def test_nested_helper_print_not_attributed_to_outer_test(self, tmp_path):
        """嵌套 helper 中的 print 不属于外层 test_ 函数，不应报 weak_print。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    def helper():\n        result = func()\n        print(result)\n    helper()\n",
        )
        issues = scan_file(f)
        assert issues == []

    def test_nested_async_helper_print_not_attributed_to_outer_test(self, tmp_path):
        """嵌套 async helper 中的 print 同样不应归属外层 test_ 函数。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    async def helper():\n        print('debug')\n    helper()\n",
        )
        issues = scan_file(f)
        assert issues == []

    def test_nested_helper_assert_does_not_suppress_outer_terminal(self, tmp_path):
        """helper 内的强断言不应干扰外层 assert is not None 的终态判定。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n"
            "    result = func()\n"
            "    assert result is not None\n"
            "    def helper():\n"
            "        assert helper_result == 1\n"
            "    helper()\n",
        )
        issues = scan_file(f)
        terminal = [i for i in issues if i.issue_type == "weak_is_not_none"]
        assert len(terminal) == 1
        assert terminal[0].line_no == 3

    def test_nested_helper_is_not_none_not_attributed_to_outer_test(self, tmp_path):
        """helper 内的 assert is not None 不属于外层 test_ 函数，不应被检出。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n"
            "    def helper():\n"
            "        value = build()\n"
            "        assert value is not None\n"
            "    helper()\n",
        )
        issues = scan_file(f)
        assert issues == []

    def test_decorated_async_test_detected(self, tmp_path):
        """装饰器不应影响 async 测试函数体内断言的归属。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "@pytest.mark.asyncio\nasync def test_a():\n    result = await func()\n    print(result)\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "weak_print" and i.line_no == 4 for i in issues)

    def test_async_test_method_in_class_detected(self, tmp_path):
        """类中的 async test_ 方法应被覆盖。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "class TestX:\n    async def test_a(self):\n        pass\n",
        )
        issues = scan_file(f)
        assert any(i.issue_type == "empty_test" for i in issues)

    def test_lambda_in_test_does_not_crash_or_misattribute(self, tmp_path):
        """lambda 不构成断言归属边界，且不应干扰同一测试的强断言。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    fn = lambda: 1\n    assert fn() == 1\n",
        )
        issues = scan_file(f)
        assert issues == []

    def test_class_body_assert_not_attributed_to_outer_test(self, tmp_path):
        """测试函数内定义的类，其类体断言不归属外层 test_ 函数。"""
        f = _write_test_file(
            tmp_path,
            "test_x.py",
            "def test_a():\n    class Inner:\n        assert value is not None\n    assert flag == 1\n",
        )
        issues = scan_file(f)
        assert issues == []
