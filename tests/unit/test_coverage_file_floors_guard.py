"""``scripts/check_per_file_coverage.py`` 过渡清单契约单测（分层渐进棘轮 §--guard/--write-floors）。

守护目标：
- ``validate_floors`` / ``load_floors``：schema（schema_version、整数基点、路径形态、水位区间）、
  与放宽例外的优先级冲突、``history`` 只允许 ``kind=lower`` 且 reason/approved_by 必填；
- ``--guard``：``enforce_layered`` 必须为 true、僵尸条目（文件不存在）、bootstrap（全 0 SHA /
  基准版本无清单）、水位只升不降（下调必须带新增 ``lower`` 审批条目且区间一致）、不得新增条目、
  分层阈值不得回退、基准版本清单损坏或 rev 不可解析 fail-closed（exit 2）；
- ``--write-floors``：按实测初始化、只抬升、回收达标/失效条目、已存在时绝不新增、饱和时幂等、
  输出稳定（键排序 / ensure_ascii=False / 末尾换行）。

不依赖真实 coverage 与真实 git 历史：git 读取由 fixture 替换为内存映射。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.meta]

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_per_file_coverage as gate  # noqa: E402 - sys.path 注入后导入
from check_per_file_coverage import Floors, LowerApproval, load_floors, validate_floors  # noqa: E402

LAYERED: list[tuple[str, int]] = [("services/", 90), ("data/", 90), ("ui/", 85)]
DEFAULT = 80
PYPROJECT_TEXT = """\
[tool.custom_coverage]
per_file_minimum = 80
enforce_layered = true

[tool.custom_coverage.per_file_minimum_by_path]
"services/" = 90
"data/" = 90
"ui/" = 85
"""


def _floors_doc(floors: dict[str, int] | None = None, history: list[dict] | None = None) -> dict:
    return {
        "schema_version": 1,
        "updated_at": "2026-12-15T00:00:00Z",
        "floors": dict(floors or {}),
        "history": list(history or []),
    }


def _lower_entry(path: str, from_bp: int, to_bp: int, **overrides: object) -> dict:
    entry: dict[str, object] = {
        "kind": "lower",
        "path": path,
        "from_bp": from_bp,
        "to_bp": to_bp,
        "reason": "平台重构后覆盖率口径变化",
        "approved_by": "@maintainer",
        "at": "2026-12-15T00:00:00Z",
    }
    entry.update(overrides)
    return entry


def _coverage_entry(pct: float, stmts: int = 100) -> dict:
    return {"summary": {"percent_covered": pct, "num_statements": stmts, "missing_lines": stmts}}


# ============================================================================
# validate_floors / load_floors
# ============================================================================


class TestValidateFloors:
    """schema 校验：任何偏离都按 fail-closed 抛 CoverageDataError."""

    def test_accepts_valid_document(self):
        floors = validate_floors(_floors_doc({"services/a.py": 8800}), DEFAULT, LAYERED)
        assert floors.floors == {"services/a.py": 8800}
        assert floors.history == ()

    def test_rejects_wrong_schema_version(self):
        doc = _floors_doc({"services/a.py": 8800})
        doc["schema_version"] = 2
        with pytest.raises(gate.CoverageDataError, match="schema_version"):
            validate_floors(doc, DEFAULT, LAYERED)

    def test_rejects_bool_schema_version(self):
        doc = _floors_doc({"services/a.py": 8800})
        doc["schema_version"] = True
        with pytest.raises(gate.CoverageDataError, match="schema_version"):
            validate_floors(doc, DEFAULT, LAYERED)

    def test_rejects_non_object_root(self):
        with pytest.raises(gate.CoverageDataError, match="根节点"):
            validate_floors([], DEFAULT, LAYERED)

    def test_rejects_non_object_floors(self):
        doc = _floors_doc()
        doc["floors"] = []
        with pytest.raises(gate.CoverageDataError, match="floors 必须为 JSON 对象"):
            validate_floors(doc, DEFAULT, LAYERED)

    @pytest.mark.parametrize("value", [True, 88.0, "8800", -1, 10000])
    def test_rejects_invalid_bp(self, value):
        with pytest.raises(gate.CoverageDataError, match="整数基点"):
            validate_floors(_floors_doc({"services/a.py": value}), DEFAULT, LAYERED)

    def test_rejects_bp_below_default(self):
        """默认阈值始终 enforce，低于它的水位没有过渡空间。"""
        with pytest.raises(gate.CoverageDataError, match="低于默认阈值"):
            validate_floors(_floors_doc({"services/a.py": 7999}), DEFAULT, LAYERED)

    def test_rejects_bp_at_or_above_layered_threshold(self):
        with pytest.raises(gate.CoverageDataError, match="不得达到或超过分层阈值"):
            validate_floors(_floors_doc({"services/a.py": 9000}), DEFAULT, LAYERED)

    def test_rejects_path_without_layered_match(self):
        """只对命中最长前缀分层阈值的文件开放过渡（默认阈值层无过渡空间）。"""
        with pytest.raises(gate.CoverageDataError, match="未命中任何分层阈值"):
            validate_floors(_floors_doc({"app/bootstrap.py": 8500}), DEFAULT, LAYERED)

    @pytest.mark.parametrize(
        ("path", "match"),
        [
            ("./services/a.py", "必须为 / 分隔且无前导"),
            ("services\\a.py", "必须为 / 分隔且无前导"),
            ("services/pkg", "只允许文件级条目"),
            ("services/a.pyc", "只允许文件级条目"),
        ],
    )
    def test_rejects_non_canonical_path(self, path, match):
        with pytest.raises(gate.CoverageDataError, match=match):
            validate_floors(_floors_doc({path: 8800}), DEFAULT, LAYERED)

    def test_rejects_floor_for_relaxed_exception(self):
        """放宽例外与过渡清单不得同时登记（优先级冲突）。"""
        layered = sorted([("services/", 90), ("services/platform.py", 70)], key=lambda kv: len(kv[0]), reverse=True)
        with pytest.raises(gate.CoverageDataError, match="优先级冲突"):
            validate_floors(_floors_doc({"services/platform.py": 8500}), DEFAULT, layered)

    def test_rejects_history_non_list(self):
        doc = _floors_doc({"services/a.py": 8800})
        doc["history"] = {}
        with pytest.raises(gate.CoverageDataError, match="history 必须为 JSON 数组"):
            validate_floors(doc, DEFAULT, LAYERED)

    def test_rejects_raise_history_entry(self):
        doc = _floors_doc({"services/a.py": 8800}, history=[{"kind": "raise", "to_bp": 8800}])
        with pytest.raises(gate.CoverageDataError, match="只允许 lower"):
            validate_floors(doc, DEFAULT, LAYERED)

    def test_rejects_lower_without_reason(self):
        doc = _floors_doc({"services/a.py": 8700}, history=[_lower_entry("services/a.py", 8800, 8700, reason="")])
        with pytest.raises(gate.CoverageDataError, match="缺少非空 reason"):
            validate_floors(doc, DEFAULT, LAYERED)

    def test_rejects_lower_without_approver(self):
        doc = _floors_doc({"services/a.py": 8700}, history=[_lower_entry("services/a.py", 8800, 8700, approved_by=" ")])
        with pytest.raises(gate.CoverageDataError, match="缺少非空 approved_by"):
            validate_floors(doc, DEFAULT, LAYERED)

    def test_rejects_lower_with_non_shrinking_range(self):
        doc = _floors_doc({"services/a.py": 8800}, history=[_lower_entry("services/a.py", 8800, 8800)])
        with pytest.raises(gate.CoverageDataError, match="必须小于 from_bp"):
            validate_floors(doc, DEFAULT, LAYERED)

    def test_accepts_valid_lower_entry(self):
        floors = validate_floors(
            _floors_doc({"services/a.py": 8700}, history=[_lower_entry("services/a.py", 8800, 8700)]),
            DEFAULT,
            LAYERED,
        )
        assert floors.history == (
            LowerApproval(
                path="services/a.py",
                from_bp=8800,
                to_bp=8700,
                reason="平台重构后覆盖率口径变化",
                approved_by="@maintainer",
                at="2026-12-15T00:00:00Z",
            ),
        )


class TestLoadFloors:
    """文件级读取：缺失默认 fail-closed，``missing_ok`` 仅供初始化路径."""

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(gate.CoverageDataError, match="过渡清单不存在"):
            load_floors(tmp_path / "nope.json", DEFAULT, LAYERED)

    def test_missing_file_allowed_for_initialization(self, tmp_path):
        floors = load_floors(tmp_path / "nope.json", DEFAULT, LAYERED, missing_ok=True)
        assert floors == Floors(floors={}, history=())

    def test_corrupt_json_raises(self, tmp_path):
        path = tmp_path / "floors.json"
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(gate.CoverageDataError, match="无法读取"):
            load_floors(path, DEFAULT, LAYERED)

    def test_real_repository_file_is_valid(self):
        """仓库内过渡清单必须通过 schema（CI 每次 --check 都会走这条路径）。"""
        floors = load_floors(ROOT / gate.FLOORS_NAME, *gate.load_config()[:2])
        assert floors.floors, "仓库内过渡清单不得为空（37 条存量水位）"
        assert all(bp >= 8000 for bp in floors.floors.values())


# ============================================================================
# --guard
# ============================================================================


@pytest.fixture()
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 ROOT 指向临时目录（条目存在性检查与 git 调用都在此）。"""
    monkeypatch.setattr(gate, "ROOT", tmp_path)
    monkeypatch.setattr(gate, "load_reevaluate_windows", lambda: {})
    monkeypatch.setattr(gate, "load_source_scope", lambda: ([], []))
    return tmp_path


@pytest.fixture()
def fake_git(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """把 guard 的 git 读取替换为内存映射，避免单测依赖真实仓库历史。"""
    files: dict[tuple[str, str], str] = {}
    verified: set[str] = set()

    def _verify_rev(rev: str) -> None:
        if rev not in verified:
            raise gate.CoverageDataError(f"git rev 不可解析: {rev!r}")

    def _file_text_in_rev(rev: str, relative_path: str) -> str | None:
        return files.get((rev, relative_path))

    monkeypatch.setattr(gate, "_verify_rev", _verify_rev)
    monkeypatch.setattr(gate, "_file_text_in_rev", _file_text_in_rev)
    return SimpleNamespace(files=files, verified=verified)


def _seed_rev(
    fake: SimpleNamespace,
    rev: str,
    floors: dict | None,
    *,
    pyproject_text: str = PYPROJECT_TEXT,
) -> None:
    fake.verified.add(rev)
    fake.files[(rev, gate.PYPROJECT_NAME)] = pyproject_text
    if floors is not None:
        fake.files[(rev, gate.FLOORS_NAME)] = json.dumps(floors)


def _patch_head_config(
    monkeypatch: pytest.MonkeyPatch,
    *,
    layered: list[tuple[str, int]] | None = None,
    enforce: bool = True,
) -> None:
    monkeypatch.setattr(gate, "load_config", lambda: (DEFAULT, layered if layered is not None else LAYERED, enforce))


def _install_floors(workdir: Path, doc: dict) -> Path:
    path = workdir / gate.FLOORS_NAME
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return path


def _touch(workdir: Path, *relative_paths: str) -> None:
    for relative_path in relative_paths:
        target = workdir / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n", encoding="utf-8")


def _run_guard(floors_path: Path, base: str) -> int:
    return gate.main(["--guard", "--floors", str(floors_path), "--base", base])


class TestGuardStatic:
    """静态校验：schema、enforce_layered、僵尸条目."""

    def test_bootstrap_on_zero_sha(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        _touch(workdir, "services/a.py")
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8800}))
        assert _run_guard(floors, gate.ZERO_SHA) == 0
        assert "bootstrap" in capsys.readouterr().out

    def test_bootstrap_when_base_has_no_floors(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        _touch(workdir, "services/a.py")
        _seed_rev(fake_git, "BASE", None)
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8800}))
        assert _run_guard(floors, "BASE") == 0
        assert "bootstrap" in capsys.readouterr().out

    def test_rejects_enforce_layered_false(self, workdir, monkeypatch, fake_git, capsys):
        """关闭分层门禁等于让新文件重新无门槛合入，必须阻断。"""
        _patch_head_config(monkeypatch, enforce=False)
        _touch(workdir, "services/a.py")
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8800}))
        assert _run_guard(floors, gate.ZERO_SHA) == 1
        assert "enforce_layered 必须为 true" in capsys.readouterr().err

    def test_rejects_zombie_entry_for_missing_file(self, workdir, monkeypatch, fake_git, capsys):
        """改名/删除后残留的条目必须清理，否则等于永久豁免。"""
        _patch_head_config(monkeypatch)
        _touch(workdir, "services/a.py")
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8800, "services/gone.py": 8500}))
        assert _run_guard(floors, gate.ZERO_SHA) == 1
        assert "services/gone.py" in capsys.readouterr().err

    def test_missing_head_floors_file_fails_closed(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        assert _run_guard(workdir / "absent.json", gate.ZERO_SHA) == 2
        assert "过渡清单不存在" in capsys.readouterr().out

    def test_corrupt_head_floors_fails_closed(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        path = workdir / gate.FLOORS_NAME
        path.write_text("{not json", encoding="utf-8")
        assert _run_guard(path, gate.ZERO_SHA) == 2
        assert "ERROR" in capsys.readouterr().out


class TestGuardMonotonicity:
    """跨版本单调性：水位只升不降、不得新增条目、阈值不得回退."""

    def test_allows_raise(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        _touch(workdir, "services/a.py")
        _seed_rev(fake_git, "BASE", _floors_doc({"services/a.py": 8700}))
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8900}))
        assert _run_guard(floors, "BASE") == 0
        assert "guard: 通过" in capsys.readouterr().out

    def test_rejects_lower_without_approval_entry(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        _touch(workdir, "services/a.py")
        _seed_rev(fake_git, "BASE", _floors_doc({"services/a.py": 8800}))
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8700}))
        assert _run_guard(floors, "BASE") == 1
        err = capsys.readouterr().err
        assert "只升不降" in err
        assert "kind=lower" in err

    def test_accepts_lower_with_new_approval_entry(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        _touch(workdir, "services/a.py")
        _seed_rev(fake_git, "BASE", _floors_doc({"services/a.py": 8800}))
        doc = _floors_doc({"services/a.py": 8700}, history=[_lower_entry("services/a.py", 8800, 8700)])
        floors = _install_floors(workdir, doc)
        assert _run_guard(floors, "BASE") == 0
        assert "guard: 通过" in capsys.readouterr().out

    def test_rejects_lower_entry_with_mismatched_range(self, workdir, monkeypatch, fake_git, capsys):
        """审批条目必须与新区间一致（否则一个条目可反复用于任何下调）。"""
        _patch_head_config(monkeypatch)
        _touch(workdir, "services/a.py")
        _seed_rev(fake_git, "BASE", _floors_doc({"services/a.py": 8800}))
        doc = _floors_doc({"services/a.py": 8600}, history=[_lower_entry("services/a.py", 8800, 8700)])
        floors = _install_floors(workdir, doc)
        assert _run_guard(floors, "BASE") == 1
        assert "只升不降" in capsys.readouterr().err

    def test_rejects_reused_historical_lower_entry(self, workdir, monkeypatch, fake_git, capsys):
        """基准版本已有的 lower 条目不能复用来解释新的下调。"""
        _patch_head_config(monkeypatch)
        _touch(workdir, "services/a.py")
        base_doc = _floors_doc({"services/a.py": 8800}, history=[_lower_entry("services/a.py", 8900, 8800)])
        _seed_rev(fake_git, "BASE", base_doc)
        doc = _floors_doc({"services/a.py": 8700}, history=base_doc["history"])
        floors = _install_floors(workdir, doc)
        assert _run_guard(floors, "BASE") == 1
        assert "只升不降" in capsys.readouterr().err

    def test_allows_entry_removal(self, workdir, monkeypatch, fake_git, capsys):
        """删除条目（收紧到分层阈值）始终允许。"""
        _patch_head_config(monkeypatch)
        _touch(workdir, "services/a.py")
        _seed_rev(fake_git, "BASE", _floors_doc({"services/a.py": 8800}))
        floors = _install_floors(workdir, _floors_doc({}))
        assert _run_guard(floors, "BASE") == 0

    def test_rejects_new_entry(self, workdir, monkeypatch, fake_git, capsys):
        """新增条目 = 给新文件/改名文件开口子，必须拒绝（立即适用分层阈值）。"""
        _patch_head_config(monkeypatch)
        _touch(workdir, "services/a.py", "services/new.py")
        _seed_rev(fake_git, "BASE", _floors_doc({"services/a.py": 8800}))
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8800, "services/new.py": 8100}))
        assert _run_guard(floors, "BASE") == 1
        assert "不得新增过渡清单条目" in capsys.readouterr().err

    def test_rejects_layered_threshold_regression(self, workdir, monkeypatch, fake_git, capsys):
        """把 services/ 从 90 降到 85 等于批量放宽，必须阻断。"""
        _patch_head_config(monkeypatch, layered=[("services/", 85), ("data/", 90), ("ui/", 85)])
        _touch(workdir, "services/a.py")
        _seed_rev(fake_git, "BASE", _floors_doc({"services/a.py": 8300}))
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8300}))
        assert _run_guard(floors, "BASE") == 1
        assert "阈值 85% < 基准 90%" in capsys.readouterr().err

    def test_rejects_removed_layered_prefix(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch, layered=[("data/", 90), ("ui/", 85)])
        _touch(workdir, "data/a.py")
        _seed_rev(fake_git, "BASE", _floors_doc({"data/a.py": 8800}))
        floors = _install_floors(workdir, _floors_doc({"data/a.py": 8800}))
        assert _run_guard(floors, "BASE") == 1
        assert "分层前缀 services/ 被删除" in capsys.readouterr().err

    def test_unresolvable_base_returns_2(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        _touch(workdir, "services/a.py")
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8800}))
        assert _run_guard(floors, "NO_SUCH_REV") == 2
        assert "git rev 不可解析" in capsys.readouterr().out

    def test_corrupt_base_floors_returns_2(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        _touch(workdir, "services/a.py")
        fake_git.verified.add("BASE")
        fake_git.files[("BASE", gate.PYPROJECT_NAME)] = PYPROJECT_TEXT
        fake_git.files[("BASE", gate.FLOORS_NAME)] = "{not json"
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8800}))
        assert _run_guard(floors, "BASE") == 2
        assert "不是合法 JSON" in capsys.readouterr().out


# ============================================================================
# --write-floors
# ============================================================================


def _write_coverage(workdir: Path, entries: dict[str, float]) -> Path:
    path = workdir / "coverage.json"
    path.write_text(
        json.dumps({"files": {key: _coverage_entry(pct) for key, pct in entries.items()}}),
        encoding="utf-8",
    )
    return path


def _run_write(workdir: Path, coverage: Path, floors: Path) -> int:
    return gate.main(
        ["--write-floors", "--coverage-file", str(coverage), "--floors", str(floors), "--now", "2026-12-15T00:00:00Z"]
    )


class TestWriteFloors:
    """按实测初始化 / 抬升 / 回收；已存在时永不新增条目；饱和时保持文件不变."""

    def test_initializes_from_measurement(self, workdir, monkeypatch, capsys):
        _patch_head_config(monkeypatch)
        coverage = _write_coverage(
            workdir, {"services/low.py": 82.61, "services/ok.py": 95.0, "app/plain.py": 82.0, "services/empty.py": 0.0}
        )
        floors = workdir / gate.FLOORS_NAME
        assert _run_write(workdir, coverage, floors) == 0
        doc = json.loads(floors.read_text(encoding="utf-8"))
        # 只有命中分层阈值且未达标的文件入清单：ok.py 达标、app/ 无分层、empty.py 0 语句
        assert doc["floors"] == {"services/low.py": 8261}
        assert doc["schema_version"] == 1
        assert list(doc["floors"]) == sorted(doc["floors"])
        assert floors.read_text(encoding="utf-8").endswith("\n")
        assert "初始化" in capsys.readouterr().out

    def test_raises_existing_floor_only(self, workdir, monkeypatch, capsys):
        _patch_head_config(monkeypatch)
        coverage = _write_coverage(workdir, {"services/a.py": 88.5, "services/b.py": 84.0})
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8700}))
        assert _run_write(workdir, coverage, floors) == 0
        doc = json.loads(floors.read_text(encoding="utf-8"))
        assert doc["floors"] == {"services/a.py": 8850}  # 抬升
        assert "services/b.py" not in doc["floors"]  # 已存在清单时不新增条目
        assert "+ services/a.py: 8700bp -> 8850bp" in capsys.readouterr().out

    def test_reclaims_entries_at_threshold_or_missing(self, workdir, monkeypatch, capsys):
        _patch_head_config(monkeypatch)
        coverage = _write_coverage(workdir, {"services/ok.py": 92.0})
        floors = _install_floors(
            workdir, _floors_doc({"services/ok.py": 9000 - 100, "services/gone.py": 8500, "data/a.py": 8700})
        )
        assert _run_write(workdir, coverage, floors) == 0
        doc = json.loads(floors.read_text(encoding="utf-8"))
        assert doc["floors"] == {}
        out = capsys.readouterr().out
        assert "services/ok.py" in out
        assert "services/gone.py" in out

    def test_incomplete_report_fails_closed(self, workdir, monkeypatch, capsys):
        """残缺报告不得批量回收条目（否则一次误写就把水位永久擦掉）。"""
        _patch_head_config(monkeypatch)
        monkeypatch.setattr(gate, "load_source_scope", lambda: (["services"], []))
        _touch(workdir, "services/existing.py")
        coverage = _write_coverage(workdir, {"data/a.py": 88.0})
        floors = _install_floors(workdir, _floors_doc({"services/existing.py": 8800}))
        assert _run_write(workdir, coverage, floors) == 2
        assert "未出现在 coverage.json" in capsys.readouterr().out
        assert json.loads(floors.read_text(encoding="utf-8"))["floors"] == {"services/existing.py": 8800}

    def test_idempotent_when_saturated(self, workdir, monkeypatch, capsys):
        _patch_head_config(monkeypatch)
        coverage = _write_coverage(workdir, {"services/a.py": 88.0})
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8800}))
        before = floors.read_text(encoding="utf-8")
        assert _run_write(workdir, coverage, floors) == 0
        assert floors.read_text(encoding="utf-8") == before
        assert "无需变更" in capsys.readouterr().out

    def test_never_creates_floor_below_default_threshold(self, workdir, monkeypatch, capsys):
        """低于默认阈值 80% 的文件由默认门禁拦截，不能靠登记水位绕过。"""
        _patch_head_config(monkeypatch)
        coverage = _write_coverage(workdir, {"services/bad.py": 79.0})
        floors = workdir / gate.FLOORS_NAME
        assert _run_write(workdir, coverage, floors) == 0
        assert json.loads(floors.read_text(encoding="utf-8"))["floors"] == {}

    def test_preserves_history_and_writes_stable_json(self, workdir, monkeypatch, capsys):
        _patch_head_config(monkeypatch)
        coverage = _write_coverage(workdir, {"services/a.py": 88.0})
        history = [_lower_entry("services/a.py", 8900, 8700)]
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8700}, history=history))
        assert _run_write(workdir, coverage, floors) == 0
        text = floors.read_text(encoding="utf-8")
        doc = json.loads(text)
        assert doc["history"] == history
        assert doc["updated_at"] == "2026-12-15T00:00:00Z"
        assert text.startswith('{\n  "schema_version": 1,\n  "updated_at"')
