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

import hashlib
import json
import subprocess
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
# 单测把源码树指纹固定为常量（真实算法由 test_ratchet_common.py 覆盖）
TREE_SHA = "a" * 64
PYPROJECT_TEXT = """\
[tool.custom_coverage]
per_file_minimum = 80
enforce_layered = true

[tool.custom_coverage.per_file_minimum_by_path]
"services/" = 90
"data/" = 90
"ui/" = 85
"""
# 基准版本 pyproject（带封顶配置，用于验证封顶回退守卫）
CAPS_PYPROJECT = PYPROJECT_TEXT + '\n[tool.custom_coverage.per_file_cap_by_path]\n"core/" = 95\n"services/" = 90\n'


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


def _coverage_entry(pct: float, stmts: int = 100, missing: int | None = None) -> dict:
    """构造与 ``percent_covered`` 自洽的单文件条目（``missing`` 默认由百分比反推）。"""
    missing_lines = stmts - int(stmts * pct / 100) if missing is None else missing
    return {"summary": {"percent_covered": pct, "num_statements": stmts, "missing_lines": missing_lines}}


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
        doc["schema_version"] = 3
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
        """仓库内过渡清单必须通过 schema（CI 每次 ``--check`` 都会走这条路径）。

        过渡清单是「终将清空」的迁移台账：条目被 ``--write-floors`` 逐条回收至 0 即设计终态，
        因此只校验不可退化的性质（高水位清单非空、条目水位不低于默认阈值），**不冻结条目数量**。
        冻结数量会让一次纯数据写回 PR（被判非代码类、不跑单测）在后续任意代码 PR 上把无关
        改动拖红——数据 schema 的常驻守护由 ``coverage-ratchet-guard`` 的 ``--guard`` 承担。
        """
        default_threshold, layered = gate.load_config()[:2]
        floors = load_floors(ROOT / gate.FLOORS_NAME, default_threshold, layered)
        assert floors.watermarks, "仓库内高水位清单不得为空（存量文件的永久记录）"
        assert all(bp >= default_threshold * 100 for bp in floors.floors.values()), (
            "过渡条目水位不得低于默认阈值（低于即等于放宽全仓门禁）"
        )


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
    renames: dict[str, str] = {}

    def _verify_rev(rev: str) -> None:
        if rev not in verified:
            raise gate.CoverageDataError(f"git rev 不可解析: {rev!r}")

    def _file_text_in_rev(rev: str, relative_path: str) -> str | None:
        return files.get((rev, relative_path))

    monkeypatch.setattr(gate, "_verify_rev", _verify_rev)
    monkeypatch.setattr(gate, "_file_text_in_rev", _file_text_in_rev)
    # 改名映射同样不触真实仓库：默认空映射，需要时往 fake.renames 里塞 old → new。
    monkeypatch.setattr(gate.ratchet_common, "detect_git_renames", lambda rev, cached=False: dict(renames))
    return SimpleNamespace(files=files, verified=verified, renames=renames)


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
    caps: list[tuple[str, int]] | None = None,
) -> None:
    monkeypatch.setattr(gate, "load_config", lambda: (DEFAULT, layered if layered is not None else LAYERED, enforce))
    monkeypatch.setattr(gate, "load_caps", lambda *a, **k: (85, caps if caps is not None else []))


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
        json.dumps(
            {
                "meta": {"branch_coverage": False},
                "files": {key: _coverage_entry(pct) for key, pct in entries.items()},
            }
        ),
        encoding="utf-8",
    )
    return path


def _run_write(workdir: Path, coverage: Path, floors: Path) -> int:
    pyproject = workdir / gate.PYPROJECT_NAME
    pyproject.write_text(PYPROJECT_TEXT, encoding="utf-8")
    meta = workdir / "coverage-snapshot-meta.json"
    meta.write_text(
        json.dumps(
            {
                "source_sha": "0" * 40,
                "source_tree_sha": TREE_SHA,
                "pyproject_sha256": hashlib.sha256(pyproject.read_bytes()).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    return gate.main(
        [
            "--write-floors",
            "--coverage-file",
            str(coverage),
            "--floors",
            str(floors),
            "--coverage-meta",
            str(meta),
            "--expected-tree-sha",
            TREE_SHA,
            "--now",
            "2026-12-15T00:00:00Z",
        ]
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
        assert doc["schema_version"] == 2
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
        assert text.startswith('{\n  "schema_version": 2,\n  "source_tree_sha"')

    def test_creates_watermark_with_quantization_and_cap(self, workdir, monkeypatch, capsys):
        """方案 A：cap > 硬底线的目录（core/ 95%）自动建档，按 50bp 分档并扣「余量 + 一个整档」。"""
        _patch_head_config(monkeypatch, caps=[("core/", 95)])
        coverage = _write_coverage(workdir, {"core/a.py": 90.0})
        floors = workdir / gate.FLOORS_NAME
        assert _run_write(workdir, coverage, floors) == 0
        doc = json.loads(floors.read_text(encoding="utf-8"))
        # (9000 - 20 - 50) // 50 * 50 = 8900；missing = 10（100 语句 - 90 覆盖）
        assert doc["watermarks"] == {"core/a.py": {"bp": 8900, "missing": 10}}

    @pytest.mark.parametrize("measured_pct", [90.0, 91.0, 93.0])
    def test_raise_keeps_margin_plus_one_step_headroom(self, workdir, monkeypatch, measured_pct):
        """抬升后水位与实测之间必须留出「噪声余量 + 一个整档」的余量（防过冲误红）。

        回归背景（main 常驻门禁误红）：分档取整会向下吞掉余量，只扣 ``noise_margin_bp``（20bp）时
        水位可能只比实测低 20bp；而覆盖率的最小可分辨粒度是 ``10000 / 分母`` bp，少覆盖 1 个单元
        就足以让水位高于真实可达值。断言保证余量落在 ``[余量+整档, 余量+2*整档)`` 内。
        """
        _patch_head_config(monkeypatch, caps=[("core/", 95)])
        coverage = _write_coverage(workdir, {"core/a.py": measured_pct})
        floors = workdir / gate.FLOORS_NAME
        assert _run_write(workdir, coverage, floors) == 0
        watermark = json.loads(floors.read_text(encoding="utf-8"))["watermarks"]["core/a.py"]
        headroom = gate._bp_of(measured_pct) - watermark["bp"]
        assert headroom >= 70  # WATERMARK_NOISE_MARGIN_BP(20) + WATERMARK_STEP_BP(50)
        assert headroom < 70 + 50

    def test_watermark_never_exceeds_cap(self, workdir, monkeypatch):
        _patch_head_config(monkeypatch, caps=[("core/", 90)])
        coverage = _write_coverage(workdir, {"core/a.py": 99.0})
        floors = workdir / gate.FLOORS_NAME
        assert _run_write(workdir, coverage, floors) == 0
        assert json.loads(floors.read_text(encoding="utf-8"))["watermarks"]["core/a.py"]["bp"] == 9000

    def test_no_watermark_when_cap_equals_floor(self, workdir, monkeypatch):
        """services/ 封顶 == 分层底线（90）：已达标文件不写占位条目（稀疏存储）。"""
        _patch_head_config(monkeypatch)
        coverage = _write_coverage(workdir, {"services/a.py": 96.0})
        floors = workdir / gate.FLOORS_NAME
        assert _run_write(workdir, coverage, floors) == 0
        assert json.loads(floors.read_text(encoding="utf-8"))["watermarks"] == {}

    def test_skips_when_snapshot_meta_stale(self, workdir, monkeypatch, capsys):
        """工件源码树与目标不一致：安全跳过（exit 0 + 告警），绝不写下陈旧水位。"""
        _patch_head_config(monkeypatch)
        coverage = _write_coverage(workdir, {"services/a.py": 88.0})
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8700}))
        before = floors.read_text(encoding="utf-8")
        pyproject = workdir / gate.PYPROJECT_NAME
        pyproject.write_text(PYPROJECT_TEXT, encoding="utf-8")
        meta = workdir / "coverage-snapshot-meta.json"
        meta.write_text(
            json.dumps(
                {
                    "source_sha": "0" * 40,
                    "source_tree_sha": "b" * 64,
                    "pyproject_sha256": hashlib.sha256(pyproject.read_bytes()).hexdigest(),
                }
            ),
            encoding="utf-8",
        )
        exit_code = gate.main(
            [
                "--write-floors",
                "--coverage-file",
                str(coverage),
                "--floors",
                str(floors),
                "--coverage-meta",
                str(meta),
                "--expected-tree-sha",
                TREE_SHA,
            ]
        )
        assert exit_code == 0
        assert floors.read_text(encoding="utf-8") == before
        assert "::warning::" in capsys.readouterr().out

    def test_writes_past_commit_drift_with_meta_anchor(self, workdir, monkeypatch):
        """P1-1：commit 前进（纯文档 PR 合入）不阻止写回，``baseline_commit`` 锚取 meta.source_sha。

        原实现把 ``meta.source_sha != --expected-sha`` 当作陈旧：main 合入纯文档 PR 后整体
        覆盖率基线照写、逐文件水位全跳过，形成「整体/逐文件双基线分裂」。
        """
        _patch_head_config(monkeypatch)
        coverage = _write_coverage(workdir, {"services/a.py": 88.0})
        floors = _install_floors(workdir, _floors_doc({"services/a.py": 8700}))
        pyproject = workdir / gate.PYPROJECT_NAME
        pyproject.write_text(PYPROJECT_TEXT, encoding="utf-8")
        meta = workdir / "coverage-snapshot-meta.json"
        meta.write_text(
            json.dumps(
                {
                    "source_sha": "b" * 40,
                    "source_tree_sha": TREE_SHA,
                    "pyproject_sha256": hashlib.sha256(pyproject.read_bytes()).hexdigest(),
                }
            ),
            encoding="utf-8",
        )
        exit_code = gate.main(
            [
                "--write-floors",
                "--coverage-file",
                str(coverage),
                "--floors",
                str(floors),
                "--coverage-meta",
                str(meta),
                "--expected-tree-sha",
                TREE_SHA,
                "--now",
                "2026-12-15T00:00:00Z",
            ]
        )
        assert exit_code == 0
        document = json.loads(floors.read_text(encoding="utf-8"))
        assert document["floors"] == {"services/a.py": 8800}, "源码树一致必须真实抬升"
        assert document["baseline_commit"] == "b" * 40, "锚点必须取工件自带的实测提交"


# ============================================================================
# v2 高水位判定 / 封顶 / guard 兼容与新鲜度
# ============================================================================


def _watermark_doc(watermarks: dict[str, dict], floors: dict[str, int] | None = None, **extra: object) -> dict:
    doc = {
        "schema_version": 2,
        "updated_at": "2026-12-15T00:00:00Z",
        "noise_margin_bp": 20,
        "step_bp": 50,
        "floors": dict(floors or {}),
        "watermarks": dict(watermarks),
        "history": [],
    }
    doc.update(extra)
    return doc


def _file_entry(*, stmts: int = 100, missing_lines: int = 10, branch: bool = False, **extra: int) -> dict:
    summary: dict[str, int | float] = {
        "num_statements": stmts,
        "missing_lines": missing_lines,
        "percent_covered": 100.0 * (stmts - missing_lines) / stmts,
    }
    if branch:
        summary.update(extra)
    return {"summary": summary}


class TestWatermarkSchema:
    def test_accepts_v2_document(self):
        floors = validate_floors(
            _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}, baseline_commit="a" * 40),
            DEFAULT,
            LAYERED,
        )
        assert floors.watermarks == {"core/a.py": gate.Watermark(bp=9500, missing=2)}
        assert floors.baseline_commit == "a" * 40

    @pytest.mark.parametrize(
        "watermarks",
        [
            {"core/a.py": {"bp": 10000, "missing": 0}},
            {"core/a.py": {"bp": 9500, "missing": -1}},
            {"core/a.py": {"bp": 9500, "missing": 0, "zero": "yes"}},
            {"core/a.py": 9500},
        ],
    )
    def test_rejects_invalid_watermark(self, watermarks):
        with pytest.raises(gate.CoverageDataError, match=r"watermarks\["):
            validate_floors(_watermark_doc(watermarks), DEFAULT, LAYERED)

    def test_rejects_floors_watermarks_overlap(self):
        with pytest.raises(gate.CoverageDataError, match="不得同时登记"):
            validate_floors(
                _watermark_doc({"services/a.py": {"bp": 8900, "missing": 1}}, {"services/a.py": 8800}), DEFAULT, LAYERED
            )

    def test_rejects_bad_baseline_commit(self):
        with pytest.raises(gate.CoverageDataError, match="baseline_commit"):
            validate_floors(_watermark_doc({}, baseline_commit="not-a-sha"), DEFAULT, LAYERED)


class TestWatermarkCheck:
    """高水位 OR 容忍：实测覆盖率跌破水位且缺失数增加才阻断。"""

    FLOORS = Floors(floors={}, history=(), watermarks={"core/a.py": gate.Watermark(bp=9500, missing=5)})

    def _run(self, entry: dict) -> int:
        return gate.run_check({"core/a.py": entry}, DEFAULT, LAYERED, True, self.FLOORS)

    def test_passes_when_above_watermark(self):
        assert self._run(_file_entry(missing_lines=2)) == 0

    def test_passes_when_missing_not_increased(self):
        """实测 9200 < 9500，但 missing 8 <= 水位 10：OR 容忍放行（防小文件重构抖动）。"""
        floors = Floors(floors={}, history=(), watermarks={"core/a.py": gate.Watermark(bp=9500, missing=10)})
        assert gate.run_check({"core/a.py": _file_entry(missing_lines=8)}, DEFAULT, LAYERED, True, floors) == 0

    def test_fails_when_below_and_missing_increased(self):
        assert self._run(_file_entry(missing_lines=10)) == 1

    def test_branch_basis_counts_branches(self):
        """分支口径：denominator = 语句 + 分支，missing = 缺行 + 缺分支。"""
        floors = Floors(floors={}, history=(), watermarks={"core/a.py": gate.Watermark(bp=9500, missing=5)})
        entry = _file_entry(stmts=100, missing_lines=2, branch=True, num_branches=100, missing_branches=50)
        assert gate.measured_watermark(entry, branch=True) == (7400, 52)
        assert gate.run_check({"core/a.py": entry}, DEFAULT, LAYERED, True, floors, branch=True) == 1


class TestCaps:
    def test_effective_cap_never_below_floor(self):
        """services/ 未登记封顶 → 默认 85 但硬底线 90，有效封顶取 90（不退化成 85）。"""
        assert gate.effective_cap_bp("services/a.py", DEFAULT, LAYERED, 85, []) == 9000

    def test_longest_prefix_cap_wins(self):
        caps = [("core/rules/", 100), ("core/", 95)]  # load_caps 已按前缀长度降序
        assert gate.effective_cap_bp("core/rules/x.py", DEFAULT, LAYERED, 85, caps) == 10000
        assert gate.file_cap_bp("core/x.py", 85, caps) == 9500

    def test_config_rejects_cap_below_floor(self):
        custom = {
            "per_file_minimum": 80,
            "per_file_minimum_by_path": {"services/": 90},
            "per_file_cap": 85,
            "per_file_cap_by_path": {"services/": 85},
        }
        with pytest.raises(gate.CoverageDataError, match="封顶"):
            gate._parse_caps(custom, "pyproject.toml", 80, [("services/", 90)])


class TestGuardWatermarks:
    def _guard(self, workdir, head_doc, *extra):
        _install_floors(workdir, head_doc)
        _touch(workdir, "core/a.py")
        return gate.main(["--guard", "--floors", str(workdir / gate.FLOORS_NAME), "--base", "BASE", *extra])

    def test_accepts_v1_base_and_v2_head(self, workdir, monkeypatch, fake_git, capsys):
        """升级 PR 自身：base 为 v1（无 watermarks）时按空集比对，不回退即可通过。"""
        _patch_head_config(monkeypatch)
        _seed_rev(fake_git, "BASE", _floors_doc({}))
        assert self._guard(workdir, _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}})) == 0

    def test_rejects_lowered_watermark(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        _seed_rev(fake_git, "BASE", _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        assert self._guard(workdir, _watermark_doc({"core/a.py": {"bp": 9400, "missing": 2}})) == 1
        assert "只升不降" in capsys.readouterr().err

    def test_rejects_cap_regression(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch, caps=[("core/", 90)])
        _seed_rev(fake_git, "BASE", _watermark_doc({}), pyproject_text=CAPS_PYPROJECT)
        assert self._guard(workdir, _watermark_doc({})) == 1
        assert "封顶" in capsys.readouterr().err

    def test_rejects_raised_noise_margin(self, workdir, monkeypatch, fake_git, capsys):
        """抬高余量等于让抬升公式永远落不到新档：治理参数无 lower 通道，一律阻断。"""
        _patch_head_config(monkeypatch)
        _seed_rev(fake_git, "BASE", _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        head = _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}, noise_margin_bp=500)
        assert self._guard(workdir, head) == 1
        assert "noise_margin_bp 500 > 基准 20" in capsys.readouterr().err

    def test_rejects_raised_step_bp(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        _seed_rev(fake_git, "BASE", _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        head = _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}, step_bp=5000)
        assert self._guard(workdir, head) == 1
        assert "step_bp 5000 > 基准 50" in capsys.readouterr().err

    def test_rejects_raised_noise_margin_against_v1_base(self, workdir, monkeypatch, fake_git):
        """v1 基准无余量字段（回落默认 20）：抬高到 500 同样属放宽。"""
        _patch_head_config(monkeypatch)
        _seed_rev(fake_git, "BASE", _floors_doc({}))
        assert self._guard(workdir, _watermark_doc({}, noise_margin_bp=500)) == 1

    def test_rejects_param_relaxation_hidden_by_deleted_keys(self, workdir, monkeypatch, fake_git, capsys):
        """删键即回落默认值（20/50）：基准已收紧时删键仍属放宽。"""
        _patch_head_config(monkeypatch)
        _seed_rev(fake_git, "BASE", _watermark_doc({}, noise_margin_bp=10, step_bp=25))
        head = _watermark_doc({})
        del head["noise_margin_bp"]
        del head["step_bp"]
        assert self._guard(workdir, head) == 1
        err = capsys.readouterr().err
        assert "noise_margin_bp" in err and "step_bp" in err

    def test_accepts_tightened_governance_params(self, workdir, monkeypatch, fake_git):
        """收紧方向（余量 10bp / 分档 25bp）不得误伤。"""
        _patch_head_config(monkeypatch)
        _seed_rev(fake_git, "BASE", _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        head = _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}, noise_margin_bp=10, step_bp=25)
        assert self._guard(workdir, head) == 0

    def test_requires_fresh_tree_sha_on_raise(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        _seed_rev(fake_git, "BASE", _watermark_doc({"core/a.py": {"bp": 9400, "missing": 2}}))
        head = _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}})
        assert self._guard(workdir, head, "--main-tip", "BASE") == 1
        assert "source_tree_sha" in capsys.readouterr().err

    def test_accepts_matching_tree_sha_on_raise(self, workdir, monkeypatch, fake_git, capsys):
        _patch_head_config(monkeypatch)
        monkeypatch.setattr(gate, "_compute_source_tree_sha", lambda rev: TREE_SHA)
        _seed_rev(fake_git, "BASE", _watermark_doc({"core/a.py": {"bp": 9400, "missing": 2}}))
        head = _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}, source_tree_sha=TREE_SHA)
        assert self._guard(workdir, head, "--main-tip", "BASE") == 0

    def test_rejects_lowered_watermark_under_renamed_path(self, workdir, monkeypatch, fake_git, capsys):
        """``git mv`` + 新路径登记更低水位 = 变相回退，必须阻断。"""
        _patch_head_config(monkeypatch)
        fake_git.renames["core/a.py"] = "core/b.py"
        _seed_rev(fake_git, "BASE", _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        _touch(workdir, "core/b.py")
        head = _watermark_doc({"core/b.py": {"bp": 9000, "missing": 2}})
        _install_floors(workdir, head)
        assert gate.main(["--guard", "--floors", str(workdir / gate.FLOORS_NAME), "--base", "BASE"]) == 1
        assert "改名不得降低水位" in capsys.readouterr().err

    def test_allows_migrated_watermark_under_renamed_path(self, workdir, monkeypatch, fake_git, capsys):
        """改名且水位原样迁移（--write-floors 的正常输出）不得误判。"""
        _patch_head_config(monkeypatch)
        fake_git.renames["core/a.py"] = "core/b.py"
        _seed_rev(fake_git, "BASE", _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        _touch(workdir, "core/b.py")
        _install_floors(workdir, _watermark_doc({"core/b.py": {"bp": 9500, "missing": 2}}))
        assert gate.main(["--guard", "--floors", str(workdir / gate.FLOORS_NAME), "--base", "BASE"]) == 0


class TestWatermarkCeiling:
    def test_cap_100_stays_representable(self):
        """封顶 100%（bp=10000）不可表示：写回必须收敛到 < 10000，否则下一轮读不回自己。"""
        watermark = gate._next_watermark(
            None,
            10000,
            0,
            hard_floor_bp=8000,
            cap_bp=gate._FULL_BP,
            noise_margin_bp=20,
            step_bp=50,
        )
        assert watermark is not None and watermark.bp < gate._FULL_BP


class TestRenameMapTrustAnchor:
    """squash 后 base 侧锚点陈旧：只告警不阻断，改名基准回退 ``base_rev``。"""

    def test_stale_anchor_warns_and_uses_base_rev(self, monkeypatch, capsys):
        document = json.dumps({"schema_version": gate.FLOORS_SCHEMA_VERSION, "baseline_commit": "f" * 40})
        monkeypatch.setattr(gate, "_file_text_in_rev", lambda rev, path: document)
        monkeypatch.setattr(gate, "_git", lambda *args: SimpleNamespace(returncode=1))
        seen: dict[str, str] = {}

        def _detect(rev: str, *, cached: bool = False) -> dict[str, str]:
            seen["rev"] = rev
            return {"core/a.py": "core/b.py"}

        monkeypatch.setattr(gate.ratchet_common, "detect_git_renames", _detect)
        assert gate._load_rename_map("BASE") == {"core/a.py": "core/b.py"}
        assert seen["rev"] == "BASE"
        assert "不是 HEAD 祖先" in capsys.readouterr().err

    def test_zero_anchor_warns_and_uses_base_rev(self, monkeypatch, capsys):
        """全 0 占位锚（``git rev-parse`` 失败哨兵）同样回退 ``base_rev`` 并告警（P2-2）。"""
        document = json.dumps({"schema_version": gate.FLOORS_SCHEMA_VERSION, "baseline_commit": "0" * 40})
        monkeypatch.setattr(gate, "_file_text_in_rev", lambda rev, path: document)
        monkeypatch.setattr(gate, "_git", lambda *args: SimpleNamespace(returncode=0))
        seen: dict[str, str] = {}

        def _detect(rev: str, *, cached: bool = False) -> dict[str, str]:
            seen["rev"] = rev
            return {}

        monkeypatch.setattr(gate.ratchet_common, "detect_git_renames", _detect)
        assert gate._load_rename_map("BASE") == {}
        assert seen["rev"] == "BASE", "全 0 锚不得传给 git diff"
        assert "不是 HEAD 祖先" in capsys.readouterr().err


class TestRenameAnchorCrossPrWindow:
    """P2-2：``baseline_commit`` 是 HEAD 祖先时必须作为改名锚。

    跨 PR 未写回窗口：PR-A 的 ``git mv`` 已合入主干、自动写回 PR 尚未合并，于是 PR-B 的
    ``base_rev``（merge-base）已在改名之后，只按它会得到空映射而丢失改名继承。
    """

    def test_ancestor_anchor_spans_unwritten_rename_window(self, git_repo, monkeypatch, capsys):
        _patch_head_config(monkeypatch)
        (git_repo / gate.PYPROJECT_NAME).write_text(PYPROJECT_TEXT, encoding="utf-8")
        source = git_repo / "core" / "a.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("x = 1\n", encoding="utf-8")
        anchor = _commit_all(git_repo, "source")
        # 基线写回时的锚点：此时清单仍登记旧路径（自动写回 PR 尚未合并）
        (git_repo / gate.FLOORS_NAME).write_text(
            json.dumps(_watermark_doc({"core/a.py": {"bp": 8950, "missing": 10}}, baseline_commit=anchor)),
            encoding="utf-8",
        )
        _commit_all(git_repo, "baseline")
        # PR-A：改名合入主干（基线未被吸收）
        _git_in(git_repo, "mv", "core/a.py", "core/b.py")
        merge_base = _commit_all(git_repo, "rename")
        # PR-B 基于改名后的主干切出：以 merge-base 为基准检测不到任何改名
        assert gate.ratchet_common.detect_git_renames(merge_base) == {}
        assert gate._load_rename_map(merge_base) == {"core/a.py": "core/b.py"}
        assert "不是 HEAD 祖先" not in capsys.readouterr().err


# ============================================================================
# 高水位删键 / 改名缺失 / lower 审批（真实临时 git 仓库）
# ============================================================================


def _git_in(repo: Path, *args: str) -> str:
    completed = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=False)
    assert completed.returncode == 0, f"git {' '.join(args)} 失败: {completed.stderr.strip()}"
    return completed.stdout.strip()


@pytest.fixture()
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """真实临时 git 仓库（``git init``）。

    删除 / 改名语义必须由 git 自身给出：伪造 ``detect_git_renames`` 的返回值会让「改名后新键
    缺失」这类用例失去意义（被测函数依赖的就是 git 的 ``-M50%`` 映射）。
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_in(repo, "init", "-q")
    _git_in(repo, "config", "user.email", "unit@example.com")
    _git_in(repo, "config", "user.name", "unit test")
    _git_in(repo, "config", "commit.gpgsign", "false")
    monkeypatch.setattr(gate, "ROOT", repo)
    monkeypatch.setattr(gate.ratchet_common, "ROOT", repo)
    monkeypatch.setattr(gate, "load_reevaluate_windows", lambda: {})
    monkeypatch.setattr(gate, "load_source_scope", lambda: ([], []))
    return repo


def _commit_all(repo: Path, message: str) -> str:
    _git_in(repo, "add", "-A")
    _git_in(repo, "commit", "-q", "-m", message)
    return _git_in(repo, "rev-parse", "HEAD")


def _seed_watermark_repo(repo: Path, doc: dict, *source_paths: str) -> str:
    """提交基准版本：``pyproject.toml`` + 过渡清单 + 受保护源码文件。"""
    (repo / gate.PYPROJECT_NAME).write_text(PYPROJECT_TEXT, encoding="utf-8")
    (repo / gate.FLOORS_NAME).write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    for relative_path in source_paths or ("core/a.py",):
        target = repo / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n", encoding="utf-8")
    return _commit_all(repo, "base")


def _guard_repo(repo: Path, base: str, *extra: str) -> int:
    return gate.main(["--guard", "--floors", str(repo / gate.FLOORS_NAME), "--base", base, *extra])


class TestGuardWatermarkDeletion:
    """删除高水位条目不等于收紧：条目消失即回落到分层硬底线，只有文件物理删除才放行。"""

    def test_rejects_removed_watermark_for_existing_file(self, git_repo, monkeypatch, capsys):
        """文件仍在 HEAD 却删掉 watermarks 条目（如 9500bp → 硬底线）必须阻断。"""
        _patch_head_config(monkeypatch)
        base = _seed_watermark_repo(git_repo, _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        _install_floors(git_repo, _watermark_doc({}))
        assert _guard_repo(git_repo, base) == 1
        assert "高水位条目消失" in capsys.readouterr().err

    def test_allows_removed_watermark_for_deleted_file(self, git_repo, monkeypatch, capsys):
        """文件已物理删除（HEAD 中亦无该路径）：条目随文件回收属于收紧。"""
        _patch_head_config(monkeypatch)
        base = _seed_watermark_repo(git_repo, _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        _git_in(git_repo, "rm", "-q", "core/a.py")
        _commit_all(git_repo, "delete core/a.py")
        _install_floors(git_repo, _watermark_doc({}))
        assert _guard_repo(git_repo, base) == 0
        assert "guard: 通过" in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("head_watermarks", "expected", "message"),
        [
            ({}, 1, "改名后高水位条目消失"),
            ({"core/b.py": {"bp": 9000, "missing": 2}}, 1, "改名不得降低水位"),
            ({"core/b.py": {"bp": 9500, "missing": 2}}, 0, "guard: 通过"),
            # 旧键仍在：判定侧经 -M50% 映射继承旧水位（CI 恒设 RATCHET_GIT_BASE），不算丢失。
            ({"core/a.py": {"bp": 9500, "missing": 2}}, 0, "guard: 通过"),
        ],
    )
    def test_rename_must_carry_watermark(self, git_repo, monkeypatch, capsys, head_watermarks, expected, message):
        """``git mv`` 后旧键删除：新键缺失或更低都等于棘轮丢失（迁移正常/继承路径不得误判）。"""
        _patch_head_config(monkeypatch)
        base = _seed_watermark_repo(git_repo, _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        _git_in(git_repo, "mv", "core/a.py", "core/b.py")
        _install_floors(git_repo, _watermark_doc(head_watermarks))
        assert _guard_repo(git_repo, base) == expected
        captured = capsys.readouterr()
        assert message in (captured.out if expected == 0 else captured.err)


class TestGuardWatermarkLowerApproval:
    """高水位下调走与 ``floors`` 相同的 ``kind=lower`` 审批通道（新增条目 + 区间一致）。"""

    def test_accepts_lowered_watermark_with_new_approval_entry(self, git_repo, monkeypatch, capsys):
        _patch_head_config(monkeypatch)
        base = _seed_watermark_repo(git_repo, _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        doc = _watermark_doc({"core/a.py": {"bp": 9400, "missing": 2}}, history=[_lower_entry("core/a.py", 9500, 9400)])
        _install_floors(git_repo, doc)
        assert _guard_repo(git_repo, base) == 0
        assert "guard: 通过" in capsys.readouterr().out

    def test_rejects_reused_lower_entry_for_watermark(self, git_repo, monkeypatch, capsys):
        """基准版本已有的 lower 条目不能复用来解释新的高水位下调。"""
        _patch_head_config(monkeypatch)
        history = [_lower_entry("core/a.py", 9600, 9500)]
        base = _seed_watermark_repo(
            git_repo, _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}, history=history)
        )
        doc = _watermark_doc({"core/a.py": {"bp": 9400, "missing": 2}}, history=history)
        _install_floors(git_repo, doc)
        assert _guard_repo(git_repo, base) == 1
        assert "只升不降" in capsys.readouterr().err


class TestGuardFreshnessOnAdvance:
    """棘轮前进的全部形态都要求新鲜源码树指纹（``--main-tip`` 下 `source_tree_sha == HEAD`）。

    遗漏「新增高水位条目」或「``missing`` 收缩」时，陈旧写回工件可借这两类形态跳过
    ``_freshness_violations``（P1-3）；反向须保证「键 / 值 / missing 均未收紧」与「仅改名迁移」
    不误判，否则正常 PR 会被新鲜度校验无故拖红。
    """

    STALE_TREE_SHA = "b" * 64

    def test_rejects_new_watermark_key_with_stale_tree_sha(self, git_repo, monkeypatch, capsys):
        """新增高水位条目 = 新文件进入高水位清单，陈旧工件必须阻断。"""
        _patch_head_config(monkeypatch)
        monkeypatch.setattr(gate, "_compute_source_tree_sha", lambda rev: TREE_SHA)
        base = _seed_watermark_repo(git_repo, _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        _touch(git_repo, "core/b.py")
        head = _watermark_doc(
            {"core/a.py": {"bp": 9500, "missing": 2}, "core/b.py": {"bp": 9000, "missing": 5}},
            source_tree_sha=self.STALE_TREE_SHA,
        )
        _install_floors(git_repo, head)
        assert _guard_repo(git_repo, base, "--main-tip", base) == 1
        assert "source_tree_sha" in capsys.readouterr().err

    def test_rejects_missing_shrink_with_stale_tree_sha(self, git_repo, monkeypatch, capsys):
        """``missing`` 收缩同样是收紧（OR 容忍的第二条判据变严），陈旧工件必须阻断。"""
        _patch_head_config(monkeypatch)
        monkeypatch.setattr(gate, "_compute_source_tree_sha", lambda rev: TREE_SHA)
        base = _seed_watermark_repo(git_repo, _watermark_doc({"core/a.py": {"bp": 9500, "missing": 5}}))
        head = _watermark_doc({"core/a.py": {"bp": 9500, "missing": 3}}, source_tree_sha=self.STALE_TREE_SHA)
        _install_floors(git_repo, head)
        assert _guard_repo(git_repo, base, "--main-tip", base) == 1
        assert "source_tree_sha" in capsys.readouterr().err

    def test_allows_new_watermark_key_with_matching_tree_sha(self, git_repo, monkeypatch, capsys):
        """新鲜写回（``--write-floors`` 正常输出）不得误判。"""
        _patch_head_config(monkeypatch)
        monkeypatch.setattr(gate, "_compute_source_tree_sha", lambda rev: TREE_SHA)
        base = _seed_watermark_repo(git_repo, _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        _touch(git_repo, "core/b.py")
        head = _watermark_doc(
            {"core/a.py": {"bp": 9500, "missing": 2}, "core/b.py": {"bp": 9000, "missing": 5}},
            source_tree_sha=TREE_SHA,
        )
        _install_floors(git_repo, head)
        assert _guard_repo(git_repo, base, "--main-tip", base) == 0
        assert "guard: 通过" in capsys.readouterr().out

    def test_allows_unchanged_watermarks_with_stale_tree_sha(self, git_repo, monkeypatch, capsys):
        """键 / 值 / ``missing`` 均未收紧的 PR 仍按原语义通过（不强制新鲜指纹）。"""
        _patch_head_config(monkeypatch)
        base = _seed_watermark_repo(git_repo, _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        head = _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}, source_tree_sha=self.STALE_TREE_SHA)
        _install_floors(git_repo, head)
        assert _guard_repo(git_repo, base, "--main-tip", base) == 0
        assert "guard: 通过" in capsys.readouterr().out

    def test_rename_migration_is_not_an_advance(self, git_repo, monkeypatch, capsys):
        """``git mv`` 后原值迁键不是新增条目（判定侧继承旧水位），不得要求新鲜指纹。"""
        _patch_head_config(monkeypatch)
        base = _seed_watermark_repo(git_repo, _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}))
        _git_in(git_repo, "mv", "core/a.py", "core/b.py")
        head = _watermark_doc({"core/b.py": {"bp": 9500, "missing": 2}}, source_tree_sha=self.STALE_TREE_SHA)
        _install_floors(git_repo, head)
        assert _guard_repo(git_repo, base, "--main-tip", base) == 0
        assert "guard: 通过" in capsys.readouterr().out

    def test_rejects_first_watermark_on_renamed_file_with_stale_tree_sha(self, git_repo, monkeypatch, capsys):
        """基准未建档的文件改名后首次建档仍是新增条目（无旧水位可继承），陈旧工件必须阻断。"""
        _patch_head_config(monkeypatch)
        monkeypatch.setattr(gate, "_compute_source_tree_sha", lambda rev: TREE_SHA)
        base = _seed_watermark_repo(
            git_repo,
            _watermark_doc({"core/x.py": {"bp": 9500, "missing": 2}}),
            "core/x.py",
            "core/a.py",
        )
        _git_in(git_repo, "mv", "core/a.py", "core/b.py")
        head = _watermark_doc(
            {"core/x.py": {"bp": 9500, "missing": 2}, "core/b.py": {"bp": 9000, "missing": 5}},
            source_tree_sha=self.STALE_TREE_SHA,
        )
        _install_floors(git_repo, head)
        assert _guard_repo(git_repo, base, "--main-tip", base) == 1
        assert "source_tree_sha" in capsys.readouterr().err


class TestGuardMainTipSkipsUnmodifiedBaseline:
    """D6：未改动水位的 PR 不得因主干水位上涨而误红（``head != base`` 才比对 ``--main-tip``）。

    回归背景：``--guard`` 原先无条件把工作区水位与 ``--main-tip`` 比对，main 上任意一次自动
    抬档（``coverage-ratchet-update`` 写回高水位）之后，所有尚未 rebase 的在途 PR——哪怕只改
    1 行文档——都会在常驻 ``coverage-ratchet-guard`` 上被读成「把主干水位改低」而误红。
    未改动水位的 PR 合并后保留 main 版本，不可能把水位改低，故此时必须跳过 tip 比对。
    """

    def test_unchanged_watermarks_skip_raised_main_tip(self, git_repo, monkeypatch, capsys):
        """base / 工作区水位一致（PR 未改基线）+ tip 已抬档 → 放行。"""
        _patch_head_config(monkeypatch)
        base_doc = _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}})
        base = _seed_watermark_repo(git_repo, base_doc)
        (git_repo / gate.FLOORS_NAME).write_text(
            json.dumps(_watermark_doc({"core/a.py": {"bp": 9600, "missing": 2}}), ensure_ascii=False),
            encoding="utf-8",
        )
        tip = _commit_all(git_repo, "main raise")
        # 在途 PR 未改动水位：工作区内容与 base 完全一致
        _install_floors(git_repo, base_doc)
        assert _guard_repo(git_repo, base, "--main-tip", tip) == 0, "未改动水位的 PR 不得因 main 抬档而误红"
        assert "guard: 通过" in capsys.readouterr().out

    def test_modified_watermarks_still_compare_against_main_tip(self, git_repo, monkeypatch, capsys):
        """反向：确实改动水位的 PR 仍须与主干 tip 比对（不得借 D6 跳过把主干水位改低）。"""
        _patch_head_config(monkeypatch)
        monkeypatch.setattr(gate, "_compute_source_tree_sha", lambda rev: TREE_SHA)
        base = _seed_watermark_repo(git_repo, _watermark_doc({"core/a.py": {"bp": 9400, "missing": 2}}))
        (git_repo / gate.FLOORS_NAME).write_text(
            json.dumps(_watermark_doc({"core/a.py": {"bp": 9600, "missing": 2}}), ensure_ascii=False),
            encoding="utf-8",
        )
        tip = _commit_all(git_repo, "main raise")
        # PR 自行抬到 9500（确实改了水位，指纹新鲜），但仍低于 tip 的 9600 → 必须阻断
        _install_floors(git_repo, _watermark_doc({"core/a.py": {"bp": 9500, "missing": 2}}, source_tree_sha=TREE_SHA))
        assert _guard_repo(git_repo, base, "--main-tip", tip) == 1
        assert "core/a.py" in capsys.readouterr().err


class TestWriteFloorsRenameMigration:
    """``git mv`` 后实测水位不变：写回必须把键迁到新路径（判定基准 = 磁盘原值）。

    回归背景（P1-5）：旧实现以 ``updated_watermarks != migrated_watermarks`` 判「无变化」，
    而 ``migrated_watermarks`` 已是内存中迁键后的结果，故「仅改名、数值不变」恒早退，
    基线永远残留旧路径，后续一次改名或锚点失效即漏管。全部走真实临时 git 仓库，
    改名由 git 自身的 ``-M50%`` 给出（不伪造映射）。
    """

    def _seed_base(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> str:
        _patch_head_config(monkeypatch, caps=[("core/", 95)])
        (repo / gate.PYPROJECT_NAME).write_text(PYPROJECT_TEXT, encoding="utf-8")
        source = repo / "core" / "a.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("x = 1\n", encoding="utf-8")
        return _commit_all(repo, "base")

    def test_rename_writes_migrated_keys(self, git_repo: Path, monkeypatch, capsys):
        base = self._seed_base(git_repo, monkeypatch)
        floors = _install_floors(
            git_repo, _watermark_doc({"core/a.py": {"bp": 8950, "missing": 10}}, baseline_commit=base)
        )
        _git_in(git_repo, "mv", "core/a.py", "core/b.py")
        # 实测 90%（100 语句 / 10 缺失）→ 量化后仍是 8950bp / missing 10：数值完全不变
        coverage = _write_coverage(git_repo, {"core/b.py": 90.0})
        assert _run_write(git_repo, coverage, floors) == 0
        document = json.loads(floors.read_text(encoding="utf-8"))
        assert document["watermarks"] == {"core/b.py": {"bp": 8950, "missing": 10}}
        assert "core/a.py" not in document["watermarks"], "旧路径必须随迁键消失"
        assert "写回" in capsys.readouterr().out

        # 迁键落盘后同一快照再写一次必须幂等（不重写 → mtime 不变，不产生伪 diff）
        before_text = floors.read_text(encoding="utf-8")
        before_mtime = floors.stat().st_mtime_ns
        assert _run_write(git_repo, coverage, floors) == 0
        assert floors.read_text(encoding="utf-8") == before_text
        assert floors.stat().st_mtime_ns == before_mtime
        assert "无需变更" in capsys.readouterr().out

    def test_unchanged_snapshot_is_not_rewritten(self, git_repo: Path, monkeypatch, capsys):
        """无改名且实测不变：绝不重写（mtime 不变），保持写回幂等。"""
        base = self._seed_base(git_repo, monkeypatch)
        floors = _install_floors(
            git_repo, _watermark_doc({"core/a.py": {"bp": 8950, "missing": 10}}, baseline_commit=base)
        )
        coverage = _write_coverage(git_repo, {"core/a.py": 90.0})
        before_text = floors.read_text(encoding="utf-8")
        before_mtime = floors.stat().st_mtime_ns
        assert _run_write(git_repo, coverage, floors) == 0
        assert floors.read_text(encoding="utf-8") == before_text
        assert floors.stat().st_mtime_ns == before_mtime
        assert "无需变更" in capsys.readouterr().out


class TestWriteFloorsUnusableAnchor:
    """P2-2：``baseline_commit`` 不可用（全 0 / 非祖先）时写回不得崩溃。

    旧实现只判 ``if existing.baseline_commit:`` 即调用 ``detect_git_renames``：全 0 占位符
    会让 ``git diff`` 直接失败，写回 job 以 exit 2 终止（水位永不更新）。
    """

    def _seed(self, repo: Path, monkeypatch: pytest.MonkeyPatch, anchor: str) -> Path:
        _patch_head_config(monkeypatch, caps=[("core/", 95)])
        (repo / gate.PYPROJECT_NAME).write_text(PYPROJECT_TEXT, encoding="utf-8")
        source = repo / "core" / "a.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("x = 1\n", encoding="utf-8")
        _commit_all(repo, "base")
        floors = _install_floors(
            repo, _watermark_doc({"core/a.py": {"bp": 8950, "missing": 10}}, baseline_commit=anchor)
        )
        _git_in(repo, "mv", "core/a.py", "core/b.py")
        return floors

    def test_zero_anchor_skips_migration_with_warning(self, git_repo: Path, monkeypatch, capsys):
        floors = self._seed(git_repo, monkeypatch, "0" * 40)
        coverage = _write_coverage(git_repo, {"core/b.py": 90.0})
        assert _run_write(git_repo, coverage, floors) == 0, "全 0 锚不得让写回以 exit 2 崩溃"
        out = capsys.readouterr().out
        assert "::warning::" in out
        assert "baseline_commit" in out
        watermarks = json.loads(floors.read_text(encoding="utf-8"))["watermarks"]
        assert "core/a.py" not in watermarks, "跳过的迁键不得把旧键留在清单里"
        assert watermarks["core/b.py"]["bp"] == 8900, "新路径按实测建档（实测 90% → 8900bp）"

    def test_orphan_anchor_skips_migration_with_warning(self, git_repo: Path, monkeypatch, capsys):
        """squash / rebase 后的孤儿锚（非 HEAD 祖先）同样安全跳过，不 fail-closed。"""
        _patch_head_config(monkeypatch, caps=[("core/", 95)])
        (git_repo / gate.PYPROJECT_NAME).write_text(PYPROJECT_TEXT, encoding="utf-8")
        source = git_repo / "core" / "a.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("x = 1\n", encoding="utf-8")
        _commit_all(git_repo, "base")
        _git_in(git_repo, "checkout", "-q", "-b", "side")
        (git_repo / "side.txt").write_text("side\n", encoding="utf-8")
        orphan = _commit_all(git_repo, "side")
        _git_in(git_repo, "checkout", "-q", "-")
        floors = _install_floors(
            git_repo, _watermark_doc({"core/a.py": {"bp": 8950, "missing": 10}}, baseline_commit=orphan)
        )
        coverage = _write_coverage(git_repo, {"core/a.py": 90.0})
        assert _run_write(git_repo, coverage, floors) == 0
        assert "::warning::" in capsys.readouterr().out
