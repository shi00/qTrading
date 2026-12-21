"""``scripts/check_rust_coverage_ratchet.py`` 四模式契约单测（配置驱动棘轮）。

守护目标：
- DA 口径解析（``count > 0`` 计命中；``LF`` / ``LH`` 与 DA 冲突时以 DA 为准；空文件 / 非法行
  fail-closed）；
- ``--print-threshold`` 只从配置派生，配置缺失 / 损坏退出 2 且不输出任何默认值；
- ``--check`` 通过 / 低于阈值 / 分母缩水（含 ``lower`` 审批豁免）；
- ``--guard`` 拒绝降级、拒绝无 ``reason`` / ``approved_by`` 的 lower、拒绝不可达水位、
  拒绝手改形态（抬升必须等于 ``--write`` 输出）、拒绝抬高噪声余量、bootstrap 放行；
- ``--write`` 单调抬升（含 origin/main 已更高的场景）、同值不写文件、分母缩水缺 ``--reason``
  退出 2、原子替换无残留临时文件、JSON 输出稳定。

不依赖 cargo / coverage：lcov 与基线由 fixture 直接构造；git 读取以内存映射替换。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import check_rust_coverage_ratchet as ratchet

pytestmark = [pytest.mark.unit, pytest.mark.meta]

BASELINE_NAME = ratchet.BASELINE_NAME
RUN_URL = "https://github.com/owner/repo/actions/runs/1"
TREE_SHA = "b" * 64


def _lcov(
    records: list[tuple[int, int]], *, file_name: str = "src/lib.rs", lf: int | None = None, lh: int | None = None
) -> str:
    lines = [f"SF:{file_name}", "FN:1,demo"]
    lines.extend(f"DA:{line_no},{count}" for line_no, count in records)
    if lf is not None:
        lines.append(f"LF:{lf}")
    if lh is not None:
        lines.append(f"LH:{lh}")
    lines.append("end_of_record")
    return "\n".join(lines) + "\n"


def _last_observed(hit: int, total: int, *, run_url: str = RUN_URL, at: str = "2026-12-15T00:00:00Z") -> dict[str, Any]:
    return {
        "line_bp": ratchet.measured_bp(hit, total),
        "hit": hit,
        "total": total,
        "run_url": run_url,
        "at": at,
    }


def _baseline(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema_version": 1,
        "min_line_bp": 7800,
        "watermark_bp": 7800,
        "noise_margin_bp": 30,
        "updated_at": "2026-12-15T00:00:00Z",
        "updated_by_run": "bootstrap",
        "last_observed": _last_observed(7124, 8482),
        "history": [],
    }
    data.update(overrides)
    return data


@pytest.fixture()
def workdir(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        dir=tmp_path,
        baseline=tmp_path / BASELINE_NAME,
        lcov=tmp_path / "lcov.info",
        meta=tmp_path / "rust-snapshot-meta.json",
    )


def _write_json(path: Path, data: object) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _write_baseline(workdir: SimpleNamespace, data: object) -> Path:
    return _write_json(workdir.baseline, data)


def _write_lcov(workdir: SimpleNamespace, records: list[tuple[int, int]], **kwargs: Any) -> Path:
    workdir.lcov.write_text(_lcov(records, **kwargs), encoding="utf-8")
    return workdir.lcov


@pytest.fixture()
def fake_git(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """把 guard 的 git 读取替换为内存映射，避免单测依赖真实仓库历史。"""
    files: dict[tuple[str, str], str] = {}
    verified: set[str] = set()
    renames: dict[str, str] = {}

    def _verify_rev(rev: str) -> None:
        if rev not in verified:
            raise ratchet.RatchetInputError(f"git rev 不可解析: {rev!r}")

    def _file_text_in_rev(rev: str, relative_path: str) -> str | None:
        return files.get((rev, relative_path))

    monkeypatch.setattr(ratchet, "_verify_rev", _verify_rev)
    monkeypatch.setattr(ratchet, "_file_text_in_rev", _file_text_in_rev)
    # 改名映射不触真实仓库：默认空映射，需要时往 fake.renames 里塞 old → new。
    monkeypatch.setattr(ratchet.ratchet_common, "detect_git_renames", lambda rev, cached=False: dict(renames))
    return SimpleNamespace(files=files, verified=verified, renames=renames)


def _seed_rev(fake: SimpleNamespace, rev: str, baseline: dict[str, Any] | None) -> None:
    fake.verified.add(rev)
    if baseline is not None:
        fake.files[(rev, BASELINE_NAME)] = json.dumps(baseline)


def _guard(workdir: SimpleNamespace, *extra: str) -> int:
    return ratchet.main(["--guard", "--baseline", str(workdir.baseline), *extra])


# ---- DA 口径解析 ----


def test_parse_lcov_counts_only_positive_da_counts(workdir: SimpleNamespace) -> None:
    path = _write_lcov(workdir, [(1, 3), (2, 0), (3, 1), (4, 0)])
    hit, total, lf_total, lh_total = ratchet.parse_lcov(path)
    assert (hit, total) == (2, 4)
    assert lf_total is None and lh_total is None


def test_parse_lcov_defers_to_da_when_lf_lh_conflict(workdir: SimpleNamespace) -> None:
    """历史 artifact 的 LF/LH 跨文件累加会给出错误分母，必须只看 DA。"""
    path = _write_lcov(workdir, [(1, 1), (2, 0), (3, 1), (4, 1)], lf=1000, lh=89)
    hit, total, lf_total, lh_total = ratchet.parse_lcov(path)
    assert (hit, total) == (3, 4)
    assert (lf_total, lh_total) == (1000, 89)


@pytest.mark.parametrize(
    ("content", "fragment"),
    [
        ("", "没有任何 DA 记录"),
        ("SF:src/lib.rs\nend_of_record\n", "没有任何 DA 记录"),
        ("DA:1\n", "格式非法"),
        ("DA:1,abc\n", "非法整数"),
        ("DA:0,1\n", "数值越界"),
        ("DA:1,-1\n", "数值越界"),
        ("SF:src/lib.rs\nDA:1,1\nLF:x\n", "含非法整数"),
    ],
    ids=["empty-file", "no-da-records", "missing-count", "non-integer", "zero-line", "negative", "bad-lf"],
)
def test_parse_lcov_fails_closed_on_invalid_input(workdir: SimpleNamespace, content: str, fragment: str) -> None:
    workdir.lcov.write_text(content, encoding="utf-8")
    with pytest.raises(ratchet.RatchetInputError, match=fragment):
        ratchet.parse_lcov(workdir.lcov)


def test_parse_lcov_rejects_missing_file(workdir: SimpleNamespace) -> None:
    with pytest.raises(ratchet.RatchetInputError, match="lcov 文件不存在"):
        ratchet.parse_lcov(workdir.lcov)


def test_measured_bp_rounds_half_up_without_floats() -> None:
    # 7124 / 8482 = 83.9896...% → 8399 基点（与历史 CI 实测一致）
    assert ratchet.measured_bp(7124, 8482) == 8399
    assert ratchet.measured_bp(1, 2) == 5000
    assert ratchet.measured_bp(0, 10) == 0


def test_measured_bp_rejects_zero_denominator() -> None:
    with pytest.raises(ratchet.RatchetInputError, match="无法计算行覆盖率"):
        ratchet.measured_bp(0, 0)


# ---- --print-threshold ----


def test_print_threshold_prints_effective_watermark(
    workdir: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_baseline(workdir, _baseline())
    assert ratchet.main(["--print-threshold", "--baseline", str(workdir.baseline)]) == 0
    assert capsys.readouterr().out.strip() == "78.0"


def test_print_threshold_does_not_round_up(workdir: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    _write_baseline(workdir, _baseline(min_line_bp=7835, watermark_bp=7835))
    assert ratchet.main(["--print-threshold", "--baseline", str(workdir.baseline)]) == 0
    assert capsys.readouterr().out.strip() == "78.35"


def test_print_threshold_missing_config_exits_2_without_default(
    workdir: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    assert ratchet.main(["--print-threshold", "--baseline", str(workdir.baseline)]) == 2
    assert capsys.readouterr().out.strip() == "", "配置缺失时不得输出任何默认阈值"


def test_print_threshold_corrupt_config_exits_2(workdir: SimpleNamespace) -> None:
    workdir.baseline.write_text("{not json", encoding="utf-8")
    assert ratchet.main(["--print-threshold", "--baseline", str(workdir.baseline)]) == 2


# ---- --check ----


def test_check_passes_when_measured_above_threshold(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(last_observed=_last_observed(84, 100)))
    _write_lcov(workdir, [(index, 1 if index < 84 else 0) for index in range(1, 101)])
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 0


def test_check_fails_when_measured_below_threshold(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(last_observed=_last_observed(84, 100)))
    _write_lcov(workdir, [(index, 1 if index < 70 else 0) for index in range(1, 101)])
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 1


def test_check_fails_on_denominator_shrink(workdir: SimpleNamespace) -> None:
    """分母腰斩但命中率高：百分比更高，仍必须失败（防删模块刷分）。"""
    _write_baseline(workdir, _baseline(last_observed=_last_observed(84, 200)))
    _write_lcov(workdir, [(index, 1 if index < 95 else 0) for index in range(1, 101)])
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 1


def test_check_allows_shrink_after_lower_approval(workdir: SimpleNamespace) -> None:
    history = [{"kind": "lower", "to_bp": 7800, "reason": "口径调整", "approved_by": "owner"}]
    _write_baseline(workdir, _baseline(last_observed=_last_observed(84, 200), history=history))
    _write_lcov(workdir, [(index, 1 if index < 95 else 0) for index in range(1, 101)])
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 0


def test_check_missing_baseline_exits_2(workdir: SimpleNamespace) -> None:
    _write_lcov(workdir, [(1, 1)])
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 2


def test_check_missing_lcov_exits_2(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline())
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 2


def test_check_rejects_threshold_below_absolute_floor(workdir: SimpleNamespace) -> None:
    """手改到 75% 以下的门槛即便实测很高也不得放行（--guard 之外的第二道防线）。"""
    _write_baseline(workdir, _baseline(min_line_bp=7000, watermark_bp=7000, last_observed=_last_observed(70, 100)))
    _write_lcov(workdir, [(index, 1) for index in range(1, 101)])
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 2


# ---- --guard ----


def test_guard_static_only_passes(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline())
    assert _guard(workdir) == 0


def test_guard_rejects_schema_version_mismatch(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(schema_version=3))
    assert _guard(workdir) == 2


def test_guard_rejects_inconsistent_last_observed(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(last_observed={**_last_observed(70, 100), "line_bp": 8399}))
    assert _guard(workdir) == 2


def test_guard_rejects_below_absolute_floor(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(min_line_bp=7000, watermark_bp=7000, last_observed=_last_observed(70, 100)))
    assert _guard(workdir) == 2


def test_guard_rejects_unreachable_watermark(workdir: SimpleNamespace) -> None:
    """水位高于「最近实测 − 余量」→ 下一次检查必然红，必须在基线侧拦住。"""
    _write_baseline(workdir, _baseline(min_line_bp=8600, watermark_bp=8600))
    assert _guard(workdir) == 2


def test_guard_bootstrap_on_zero_sha(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline())
    assert _guard(workdir, "--base", ratchet.ZERO_SHA) == 0


def test_guard_bootstrap_when_base_has_no_baseline(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline())
    _seed_rev(fake_git, "origin/main", None)
    assert _guard(workdir, "--base", "origin/main") == 0


def test_guard_rejects_unresolvable_rev(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline())
    assert _guard(workdir, "--base", "origin/main") == 2


def test_guard_rejects_empty_base(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline())
    assert _guard(workdir, "--base", "   ") == 2


def test_guard_passes_when_unchanged(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline())
    _seed_rev(fake_git, "origin/main", _baseline())
    assert _guard(workdir, "--base", "origin/main") == 0


def test_guard_rejects_downgrade_without_lower_entry(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(min_line_bp=7600, watermark_bp=7600))
    _seed_rev(fake_git, "origin/main", _baseline())
    assert _guard(workdir, "--base", "origin/main") == 1


def test_guard_allows_downgrade_with_new_lower_entry(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    history = [{"kind": "lower", "to_bp": 7600, "reason": "口径修正", "approved_by": "owner"}]
    _write_baseline(workdir, _baseline(min_line_bp=7600, watermark_bp=7600, history=history))
    _seed_rev(fake_git, "origin/main", _baseline())
    assert _guard(workdir, "--base", "origin/main") == 0


def test_guard_rejects_lower_entry_missing_approver(workdir: SimpleNamespace) -> None:
    history = [{"kind": "lower", "to_bp": 7600, "reason": "口径修正"}]
    _write_baseline(workdir, _baseline(min_line_bp=7600, watermark_bp=7600, history=history))
    assert _guard(workdir) == 2


def test_guard_rejects_lower_entry_with_mismatched_target(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    history = [{"kind": "lower", "to_bp": 7700, "reason": "口径修正", "approved_by": "owner"}]
    _write_baseline(workdir, _baseline(min_line_bp=7600, watermark_bp=7600, history=history))
    _seed_rev(fake_git, "origin/main", _baseline())
    assert _guard(workdir, "--base", "origin/main") == 1


def test_guard_rejects_noise_margin_increase(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(noise_margin_bp=40))
    _seed_rev(fake_git, "origin/main", _baseline())
    assert _guard(workdir, "--base", "origin/main") == 1


def test_guard_rejects_raise_with_divergent_fields(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(min_line_bp=8000, watermark_bp=7900))
    _seed_rev(fake_git, "origin/main", _baseline())
    assert _guard(workdir, "--base", "origin/main") == 1


def test_guard_rejects_hand_edited_watermark(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """自洽但未按 --write 公式（实测 − 余量）的抬升必须被拒。"""
    _write_baseline(
        workdir,
        _baseline(
            min_line_bp=8300,
            watermark_bp=8300,
            history=[{"kind": "raise", "to_bp": 8300, "measured_bp": 8399, "at": "t"}],
        ),
    )
    _seed_rev(fake_git, "origin/main", _baseline())
    assert _guard(workdir, "--base", "origin/main") == 1


def test_guard_accepts_raise_with_write_shape(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    candidate = 8399 - 30
    _write_baseline(
        workdir,
        _baseline(
            min_line_bp=candidate,
            watermark_bp=candidate,
            history=[{"kind": "raise", "from_bp": 7800, "to_bp": candidate, "measured_bp": 8399, "at": "t"}],
        ),
    )
    _seed_rev(fake_git, "origin/main", _baseline())
    assert _guard(workdir, "--base", "origin/main") == 0


def test_guard_rejects_missing_raise_audit_entry(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    candidate = 8399 - 30
    _write_baseline(workdir, _baseline(min_line_bp=candidate, watermark_bp=candidate))
    _seed_rev(fake_git, "origin/main", _baseline())
    assert _guard(workdir, "--base", "origin/main") == 1


# ---- --write ----


def _write(workdir: SimpleNamespace, *extra: str) -> int:
    """写入一份与目标源码树一致的快照元数据（--write 的新鲜度核验依据）。"""
    pyproject_sha = hashlib.sha256((ratchet.ROOT / "pyproject.toml").read_bytes()).hexdigest()
    workdir.meta.write_text(
        json.dumps(
            {
                "source_sha": "a" * 40,
                "source_tree_sha": TREE_SHA,
                "pyproject_sha256": pyproject_sha,
            }
        ),
        encoding="utf-8",
    )
    return ratchet.main(
        [
            "--write",
            "--lcov",
            str(workdir.lcov),
            "--baseline",
            str(workdir.baseline),
            "--run-url",
            RUN_URL,
            "--coverage-meta",
            str(workdir.meta),
            "--expected-tree-sha",
            TREE_SHA,
            "--expected-sha",
            "a" * 40,
            *extra,
        ]
    )


def test_write_raises_watermark_from_measured(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(last_observed=_last_observed(84, 100)))
    _write_lcov(workdir, [(index, 1 if index <= 90 else 0) for index in range(1, 101)])
    assert _write(workdir) == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert (data["min_line_bp"], data["watermark_bp"]) == (8970, 8970)  # 9000 - 30
    assert data["last_observed"]["line_bp"] == 9000
    assert data["last_observed"]["hit"] == 90
    assert data["last_observed"]["total"] == 100
    assert data["history"][-1]["kind"] == "raise"
    assert data["history"][-1]["to_bp"] == 8970
    assert data["updated_by_run"] == RUN_URL


def test_write_is_atomic_and_keeps_stable_json(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(last_observed=_last_observed(84, 100)))
    _write_lcov(workdir, [(index, 1 if index <= 90 else 0) for index in range(1, 101)])
    assert _write(workdir) == 0
    text = workdir.baseline.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert text.startswith('{\n  "schema_version": 2')
    assert list(workdir.dir.glob(f".{BASELINE_NAME}.*.tmp")) == []


def test_write_does_not_touch_file_when_no_raise(workdir: SimpleNamespace) -> None:
    """整体与逐文件水位均已饱和时早退（不刷新 updated_at / last_observed）。"""
    baseline = _baseline(
        last_observed=_last_observed(78, 100),
        files={"src/lib.rs": {"bp": 7800, "missing": 17}},
    )
    _write_baseline(workdir, baseline)
    before = workdir.baseline.read_text(encoding="utf-8")
    _write_lcov(workdir, [(index, 1 if index <= 78 else 0) for index in range(1, 101)])
    assert _write(workdir) == 0
    assert workdir.baseline.read_text(encoding="utf-8") == before


def test_write_rejects_denominator_shrink_without_reason(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(last_observed=_last_observed(84, 200)))
    before = workdir.baseline.read_text(encoding="utf-8")
    _write_lcov(workdir, [(index, 1 if index < 95 else 0) for index in range(1, 101)])
    assert _write(workdir) == 2
    assert workdir.baseline.read_text(encoding="utf-8") == before


def test_write_records_denominator_entry_with_reason(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(last_observed=_last_observed(84, 200)))
    _write_lcov(workdir, [(index, 1 if index < 95 else 0) for index in range(1, 101)])
    assert _write(workdir, "--reason", "删除了整块 dead code") == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    denominator = [entry for entry in data["history"] if entry["kind"] == "denominator"]
    assert len(denominator) == 1
    assert denominator[0]["from_total"] == 200
    assert denominator[0]["to_total"] == 100
    assert denominator[0]["reason"] == "删除了整块 dead code"
    assert data["last_observed"]["total"] == 100


def test_write_raises_from_origin_main_effective(workdir: SimpleNamespace) -> None:
    """origin/main 已抬到更高时，candidate 以其有效水位为下界（不回退）。"""
    _write_baseline(workdir, _baseline(min_line_bp=8500, watermark_bp=8500, last_observed=_last_observed(84, 100)))
    _write_lcov(workdir, [(index, 1 if index < 84 else 0) for index in range(1, 101)])
    assert _write(workdir) == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    # 实测 8400 - 30 = 8370 < 8500，保持原水位不降
    assert (data["min_line_bp"], data["watermark_bp"]) == (8500, 8500)
    assert all(entry["kind"] != "raise" for entry in data["history"])


def test_write_records_denominator_only_when_no_raise(workdir: SimpleNamespace) -> None:
    """口径调整但水位已达上限：只落 denominator 条目并刷新实测来源。"""
    _write_baseline(workdir, _baseline(min_line_bp=9500, watermark_bp=9500, last_observed=_last_observed(190, 200)))
    _write_lcov(workdir, [(index, 1 if index <= 95 else 0) for index in range(1, 101)])
    assert _write(workdir, "--reason", "统计范围调整") == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert (data["min_line_bp"], data["watermark_bp"]) == (9500, 9500)
    assert data["history"][-1]["kind"] == "denominator"
    assert data["updated_by_run"] == RUN_URL
    assert data["last_observed"]["total"] == 100


def test_write_skips_rename_migration_on_zero_baseline_commit(
    workdir: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """P2-2：``baseline_commit`` 为全 0 占位时写回不得崩溃（旧实现 exit 2），只告警跳过迁键。"""
    _write_baseline(
        workdir,
        _v2(
            {"src/old.rs": {"bp": 9500, "missing": 2}},
            baseline_commit="0" * 40,
            last_observed=_last_observed(84, 100),
        ),
    )
    _write_lcov(workdir, [(index, 1 if index <= 90 else 0) for index in range(1, 101)], file_name="src/new.rs")
    assert _write(workdir) == 0, "全 0 锚不得让写回以 exit 2 崩溃"
    out = capsys.readouterr().out
    assert "::warning::" in out
    assert "baseline_commit" in out
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert list(data["files"]) == ["src/new.rs"], "跳过的迁键不得把旧键留在清单里（按实测回收）"


def test_write_requires_run_url(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline())
    _write_lcov(workdir, [(1, 1)])
    assert ratchet.main(["--write", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 2


def test_write_requires_lcov(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline())
    assert ratchet.main(["--write", "--baseline", str(workdir.baseline), "--run-url", RUN_URL]) == 2


def test_write_trims_history(workdir: SimpleNamespace) -> None:
    history = [
        {"kind": "raise", "to_bp": 7800, "measured_bp": 8399, "at": f"t{index}"}
        for index in range(ratchet.HISTORY_LIMIT + 5)
    ]
    _write_baseline(workdir, _baseline(history=history, last_observed=_last_observed(84, 100)))
    _write_lcov(workdir, [(index, 1 if index < 90 else 0) for index in range(1, 101)])
    assert _write(workdir) == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert len(data["history"]) == ratchet.HISTORY_LIMIT
    assert data["history"][-1]["kind"] == "raise"


def test_help_text_renders_without_format_error() -> None:
    """``argparse`` 用 ``%`` 格式化 help 字符串，裸 ``%`` 会让 ``--help`` 直接抛 ValueError。

    PR #2841 首轮 CI 即因 ``--reason`` 的 help 含裸 ``%`` 而全量失败（40 例 + sidecar job），
    此用例把「help 可渲染」固化为契约，任何新增 help 文案引入裸 ``%`` 都会在本地先红。
    """
    text = ratchet.build_parser().format_help()

    assert "--reason" in text
    assert "2%" in text


# ---- v2：SF 归一化与逐 .rs 文件棘轮 ----


def _lcov_multi(sections: list[tuple[str, list[tuple[int, int]]]]) -> str:
    lines: list[str] = []
    for file_name, records in sections:
        lines.append(f"SF:{file_name}")
        lines.extend(f"DA:{line_no},{count}" for line_no, count in records)
        lines.append("end_of_record")
    return "\n".join(lines) + "\n"


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    )
    assert result.returncode == 0, f"git {' '.join(args)} 失败: {result.stderr}"
    return result.stdout.strip()


@pytest.fixture()
def rust_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """真实临时 git 仓库：``git mv sidecars/qtrading-pg-sidecar/src/old.rs → src/new.rs``。

    改名继承的键空间错位（``git diff`` 输出仓库根相对路径 vs 水位键的 sidecar 相对路径）
    只有真实 ``git diff -M50%`` 才能端到端复现，伪造返回值会把缺陷一起蒙住。
    """
    if shutil.which("git") is None:  # pragma: no cover - 无 git 环境
        pytest.skip("git 不可用，跳过真实改名继承用例")
    repo = tmp_path / "repo"
    src = repo / ratchet.SIDECAR_DIR / "src"
    src.mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (src / "old.rs").write_text("fn demo() {\n" + "    1;\n" * 20 + "}\n", encoding="utf-8")
    (repo / BASELINE_NAME).write_text(json.dumps(_v2({"src/old.rs": {"bp": 9000, "missing": 2}})), encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "ci@example.invalid")
    _git(repo, "config", "user.name", "ci")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "mv", f"{ratchet.SIDECAR_DIR}/src/old.rs", f"{ratchet.SIDECAR_DIR}/src/new.rs")
    _git(repo, "commit", "-m", "rename")
    head = _git(repo, "rev-parse", "HEAD")
    # 脚本的 git 读取与 ROOT（pyproject 指纹 / 源码树路径）都切到临时仓库。
    monkeypatch.setattr(ratchet.ratchet_common, "ROOT", repo)
    monkeypatch.setattr(ratchet, "ROOT", repo)
    return SimpleNamespace(repo=repo, base=base, head=head)


def _check(workdir: SimpleNamespace, *extra: str) -> int:
    return ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline), *extra])


def test_to_sidecar_renames_strips_repo_root_prefix() -> None:
    """``-M50%`` 映射必须由仓库根相对路径转成 sidecar 相对键空间（护栏：分隔符 / 越界 / 非 .rs）。"""
    sidecar = ratchet.SIDECAR_DIR
    raw = {
        f"{sidecar}/src/old.rs": f"{sidecar}/src/new.rs",
        f"{sidecar}\\src\\win.rs": f"{sidecar}\\src\\win2.rs",
        f"{sidecar}/src/drop.rs": f"{sidecar}/tests/helper.rs",
        f"{sidecar}/docs/a.md": f"{sidecar}/docs/b.md",
        "scripts/check_x.py": "scripts/check_y.py",
    }
    assert ratchet._to_sidecar_renames(raw) == {"src/old.rs": "src/new.rs", "src/win.rs": "src/win2.rs"}


def test_sf_paths_normalize_to_sidecar_relative_keys(workdir: SimpleNamespace) -> None:
    """绝对路径 / 仓库根前缀 / 相对路径三种形态归一化到同一 src/*.rs 键。"""
    content = _lcov_multi(
        [
            ("/home/runner/work/qTrading/qTrading/sidecars/qtrading-pg-sidecar/src/run.rs", [(1, 1), (2, 0)]),
            ("sidecars/qtrading-pg-sidecar/src/cli.rs", [(1, 1)]),
            ("/root/.cargo/registry/src/rand-0.8.5/src/lib.rs", [(1, 1)]),
        ]
    )
    workdir.lcov.write_text(content, encoding="utf-8")
    (_overall, files) = ratchet.parse_lcov_files(workdir.lcov)
    assert set(files) == {"src/run.rs", "src/cli.rs"}
    assert files["src/run.rs"] == {"hit": 1, "total": 2}


def test_sf_path_with_parent_traversal_fails_closed(workdir: SimpleNamespace) -> None:
    workdir.lcov.write_text("SF:src/../src/run.rs\nDA:1,1\n", encoding="utf-8")
    with pytest.raises(ratchet.RatchetInputError, match="越界"):
        ratchet.parse_lcov(workdir.lcov)


def test_duplicate_normalized_sf_fails_closed(workdir: SimpleNamespace) -> None:
    content = _lcov_multi([("src/run.rs", [(1, 1)]), (f"{ratchet.SIDECAR_DIR}/src/run.rs", [(2, 1)])])
    workdir.lcov.write_text(content, encoding="utf-8")
    with pytest.raises(ratchet.RatchetInputError, match="重复"):
        ratchet.parse_lcov(workdir.lcov)


def _v2(files: dict[str, dict[str, int]], **overrides: Any) -> dict[str, Any]:
    """v2 基线（不写 baseline_commit，避免单测触真实 git 的改名检测）。"""
    return _baseline(schema_version=2, files=files, **overrides)


def test_check_enforces_file_watermark_or_missing_tolerance(workdir: SimpleNamespace) -> None:
    """既有文件：实测跌破水位但 missing 未增加 → 放行；两者同时恶化 → 阻断。"""
    _write_baseline(workdir, _v2({"src/lib.rs": {"bp": 9500, "missing": 5}}, last_observed=_last_observed(84, 100)))
    _write_lcov(workdir, [(index, 1 if index <= 92 else 0) for index in range(1, 101)])
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 1
    _write_lcov(workdir, [(index, 1 if index <= 96 else 0) for index in range(1, 101)])
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 0


def test_check_rejects_new_file_below_entry_threshold(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _v2({}, last_observed=_last_observed(84, 100)))
    _write_lcov(workdir, [(index, 1 if index <= 70 else 0) for index in range(1, 101)])
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 1


def test_check_bootstrap_without_files_key_skips_admission(
    workdir: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """v1 基线无 ``files`` 键 → bootstrap：存量低覆盖 .rs 不得被判「新增」而阻断 PR。

    零手工冷启动：``files`` 由 main 首次 ``--write`` 建档；建档前 PR 上每个既有 ``.rs`` 都
    「未建档」，若按新增文件准入 80% 判定，``src/main.rs`` 等存量文件会永久判红。
    """
    _write_baseline(workdir, _baseline(last_observed=_last_observed(80, 100)))
    workdir.lcov.write_text(
        _lcov_multi(
            [
                ("src/lib.rs", [(index, 1) for index in range(1, 80)]),
                ("src/main.rs", [(index, 1 if index == 1 else 0) for index in range(1, 22)]),
            ]
        ),
        encoding="utf-8",
    )
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 0
    out = capsys.readouterr().out
    assert "bootstrap" in out
    assert "跳过逐文件准入" in out


def test_check_empty_files_key_keeps_admission_enforcement(workdir: SimpleNamespace) -> None:
    """``files`` 键存在（即使是空对象）即视为逐文件棘轮已建档，新文件准入恢复强制。"""
    _write_baseline(workdir, _v2({}, last_observed=_last_observed(80, 100)))
    workdir.lcov.write_text(
        _lcov_multi(
            [
                ("src/lib.rs", [(index, 1) for index in range(1, 80)]),
                ("src/main.rs", [(index, 1 if index == 1 else 0) for index in range(1, 22)]),
            ]
        ),
        encoding="utf-8",
    )
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 1


def test_check_inherits_watermark_across_real_rename(
    workdir: SimpleNamespace,
    rust_repo: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``RATCHET_GIT_BASE`` 的 -M50% 映射让改名文件继承旧路径水位（不二次判新）。

    端到端跑真实 ``git mv``：映射键必须从仓库根相对路径剥离成 ``src/*.rs``，否则
    ``renames.get("src/old.rs")`` 恒为 None，这里会退化成「新增文件准入 80%」而放行。
    """
    _write_baseline(workdir, _v2({"src/old.rs": {"bp": 9500, "missing": 2}}, last_observed=_last_observed(84, 100)))
    workdir.lcov.write_text(
        _lcov_multi(
            [(f"{ratchet.SIDECAR_DIR}/src/new.rs", [(index, 1 if index <= 80 else 0) for index in range(1, 101)])]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("RATCHET_GIT_BASE", rust_repo.base)
    assert _check(workdir) == 1
    assert "继承自 src/old.rs" in capsys.readouterr().err
    monkeypatch.delenv("RATCHET_GIT_BASE")
    # 无基准时按新增文件准入 80% 判定：80% 恰好达标
    assert _check(workdir) == 0


def test_stale_anchor_warns_and_uses_base_rev(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """squash 后 base 侧锚点陈旧：只告警，改名基准仍取 ``base_rev``（不 fail-closed）。

    ``detect_git_renames`` 返回的是仓库根相对路径；``_load_rename_map`` 必须剥离 sidecar
    前缀后再交给判定/守卫/写回（同一映射，见 ADR-0023 D5）。
    """
    document = json.dumps({"schema_version": ratchet.SCHEMA_VERSION, "baseline_commit": "f" * 40})
    monkeypatch.setattr(ratchet, "_file_text_in_rev", lambda rev, path: document)
    monkeypatch.setattr(ratchet, "_git", lambda *args: SimpleNamespace(returncode=1))
    seen: dict[str, str] = {}

    def _detect(rev: str, *, cached: bool = False) -> dict[str, str]:
        seen["rev"] = rev
        return {
            f"{ratchet.SIDECAR_DIR}/src/old.rs": f"{ratchet.SIDECAR_DIR}/src/new.rs",
            "scripts/check_x.py": "scripts/check_y.py",
        }

    monkeypatch.setattr(ratchet.ratchet_common, "detect_git_renames", _detect)
    assert ratchet._load_rename_map("BASE") == {"src/old.rs": "src/new.rs"}
    assert seen["rev"] == "BASE"
    assert "不是 HEAD 祖先" in capsys.readouterr().err


def test_ancestor_anchor_spans_unwritten_rename_window(
    rust_repo: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """P2-2：基准版本的 ``baseline_commit`` 是 HEAD 祖先时作为改名锚。

    跨 PR 未写回窗口：PR-A 的 ``git mv`` 已合入主干、自动写回 PR 尚未合并，于是 PR-B 的
    ``base_rev``（merge-base）已在改名之后，只按它会返回空映射而丢失改名继承。
    """
    repo = rust_repo.repo
    baseline = _v2({"src/old.rs": {"bp": 9500, "missing": 2}}, baseline_commit=rust_repo.base)
    (repo / BASELINE_NAME).write_text(json.dumps(baseline), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "baseline")
    merge_base = _git(repo, "rev-parse", "HEAD")
    assert ratchet.ratchet_common.detect_git_renames(merge_base) == {}, "基准 rev 已在改名之后"
    assert ratchet._load_rename_map(merge_base) == {"src/old.rs": "src/new.rs"}
    assert "不是 HEAD 祖先" not in capsys.readouterr().err


def test_check_source_completeness_flags_missing_files(
    workdir: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = workdir.dir / ratchet.SIDECAR_DIR / "src"
    (root / "sub").mkdir(parents=True)
    (root / "run.rs").write_text("fn main() {}\n", encoding="utf-8")
    (root / "sub" / "maint.rs").write_text("fn maint() {}\n", encoding="utf-8")
    (root / "empty.rs").write_text("", encoding="utf-8")
    monkeypatch.setattr(ratchet, "ROOT", workdir.dir)
    _write_baseline(workdir, _v2({}, last_observed=_last_observed(84, 100)))
    _write_lcov(workdir, [(index, 1) for index in range(1, 101)], file_name="src/run.rs")
    assert ratchet.main(["--check", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline)]) == 0
    assert (
        ratchet.main(
            [
                "--check",
                "--lcov",
                str(workdir.lcov),
                "--baseline",
                str(workdir.baseline),
                "--check-source-completeness",
            ]
        )
        == 1
    )


def test_guard_rejects_lowered_file_watermark(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _seed_rev(fake_git, "BASE", _v2({"src/lib.rs": {"bp": 9000, "missing": 2}}))
    _write_baseline(workdir, _v2({"src/lib.rs": {"bp": 8900, "missing": 2}}))
    assert _guard(workdir, "--base", "BASE") == 1


def test_guard_rejects_removed_entry_for_existing_file(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _seed_rev(fake_git, "BASE", _v2({"src/lib.rs": {"bp": 9000, "missing": 2}}))
    fake_git.files[("HEAD", ratchet._sidecar_path("src/lib.rs"))] = "fn demo() {}\n"
    _write_baseline(workdir, _v2({}))
    assert _guard(workdir, "--base", "BASE") == 1


def test_guard_allows_removed_entry_for_deleted_file(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _seed_rev(fake_git, "BASE", _v2({"src/gone.rs": {"bp": 9000, "missing": 2}}))
    head = _v2(
        {},
        history=[{"kind": "files_update", "files_retired": 1, "files_total": 0, "at": "t"}],
    )
    _write_baseline(workdir, head)
    assert _guard(workdir, "--base", "BASE") == 0


def test_guard_inherits_file_watermark_across_real_rename(
    workdir: SimpleNamespace, rust_repo: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--guard`` 必须用同一 sidecar 键空间的映射识别改名继承（真实 ``git mv``）。"""
    head = _v2(
        {"src/new.rs": {"bp": 8900, "missing": 2}},
        last_observed=_last_observed(89, 100),
        history=[{"kind": "files_update", "files_renamed": 1, "files_total": 1, "at": "t"}],
    )
    _write_baseline(workdir, head)
    assert _guard(workdir, "--base", rust_repo.base) == 1
    assert "src/old.rs → src/new.rs" in capsys.readouterr().err
    head["files"] = {"src/new.rs": {"bp": 9100, "missing": 2}}
    _write_baseline(workdir, head)
    assert _guard(workdir, "--base", rust_repo.base) == 0


def test_guard_rejects_missing_new_key_after_rename(
    workdir: SimpleNamespace, rust_repo: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """改名后目标 ``.rs`` 仍存在却既无旧键也无新键：静默放宽，必须阻断。"""
    head = _v2(
        {},
        history=[{"kind": "files_update", "files_retired": 1, "files_total": 0, "at": "t"}],
    )
    _write_baseline(workdir, head)
    assert _guard(workdir, "--base", rust_repo.base) == 1
    assert "仍存在于 HEAD" in capsys.readouterr().err


def test_guard_allows_rename_when_target_also_deleted(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """改名后目标也被删除（真删除）：放行；映射仍以仓库根相对路径给出（不伪造键空间）。"""
    _seed_rev(fake_git, "BASE", _v2({"src/old.rs": {"bp": 9000, "missing": 2}}))
    fake_git.renames[f"{ratchet.SIDECAR_DIR}/src/old.rs"] = f"{ratchet.SIDECAR_DIR}/src/new.rs"
    _write_baseline(
        workdir, _v2({}, history=[{"kind": "files_update", "files_retired": 1, "files_total": 0, "at": "t"}])
    )
    assert _guard(workdir, "--base", "BASE") == 0


def test_guard_requires_files_update_when_overall_unchanged(
    workdir: SimpleNamespace, fake_git: SimpleNamespace
) -> None:
    _seed_rev(fake_git, "BASE", _v2({"src/lib.rs": {"bp": 9000, "missing": 2}}))
    _write_baseline(workdir, _v2({"src/lib.rs": {"bp": 9050, "missing": 2}}))
    assert _guard(workdir, "--base", "BASE") == 1


def test_guard_accepts_files_update_entry(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _seed_rev(fake_git, "BASE", _v2({"src/lib.rs": {"bp": 9000, "missing": 2}}))
    head = _v2(
        {"src/lib.rs": {"bp": 9050, "missing": 2}},
        history=[
            {
                "kind": "files_update",
                "files_raised": 1,
                "files_added": 0,
                "files_retired": 0,
                "files_renamed": 0,
                "files_total": 1,
                "at": "t",
            }
        ],
    )
    _write_baseline(workdir, head)
    assert _guard(workdir, "--base", "BASE") == 0


def test_guard_requires_fresh_tree_sha_when_files_raised(
    workdir: SimpleNamespace, fake_git: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_rev(fake_git, "BASE", _v2({"src/lib.rs": {"bp": 9000, "missing": 2}}))
    monkeypatch.setattr(ratchet, "_compute_source_tree_sha", lambda rev: TREE_SHA)
    head = _v2(
        {"src/lib.rs": {"bp": 9050, "missing": 2}},
        history=[{"kind": "files_update", "files_total": 1, "at": "t"}],
    )
    _write_baseline(workdir, head)
    assert _guard(workdir, "--base", "BASE", "--main-tip", "BASE") == 1
    head["source_tree_sha"] = TREE_SHA
    _write_baseline(workdir, head)
    assert _guard(workdir, "--base", "BASE", "--main-tip", "BASE") == 0


def test_guard_skips_tip_comparison_when_baseline_unchanged(
    workdir: SimpleNamespace, fake_git: SimpleNamespace
) -> None:
    """滞后分支（未改基线）不得因主干水位上涨而误红。

    未改基线的 PR 合并后保留 main 版本，不可能把水位改低；若无条件对比 tip，
    任何滞后于主干的 PR 都会在 main 抬档后假红。
    """
    base = _v2({"src/lib.rs": {"bp": 9000, "missing": 2}})
    _seed_rev(fake_git, "BASE", base)
    _seed_rev(fake_git, "TIP", _v2({"src/lib.rs": {"bp": 9100, "missing": 2}}))
    _write_baseline(workdir, base)
    assert _guard(workdir, "--base", "BASE", "--main-tip", "TIP") == 0


def test_guard_still_blocks_changed_baseline_below_tip(
    workdir: SimpleNamespace, fake_git: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """确实改动基线的 PR 仍须与主干 tip 对比（防止把主干水位改低）。"""
    _seed_rev(fake_git, "BASE", _v2({"src/lib.rs": {"bp": 9000, "missing": 2}}))
    _seed_rev(fake_git, "TIP", _v2({"src/lib.rs": {"bp": 9150, "missing": 2}}))
    monkeypatch.setattr(ratchet, "_compute_source_tree_sha", lambda rev: TREE_SHA)
    head = _v2(
        {"src/lib.rs": {"bp": 9100, "missing": 2}},
        history=[{"kind": "files_update", "files_total": 1, "at": "t"}],
    )
    head["source_tree_sha"] = TREE_SHA
    _write_baseline(workdir, head)
    assert _guard(workdir, "--base", "BASE", "--main-tip", "TIP") == 1


# ---- 逐文件治理参数（file_step_bp / file_cap_bp / new_file_min_bp）：不可豁免且只紧不松 ----


def test_guard_rejects_zero_file_step_bp(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """``file_step_bp=0`` 是量化公式的除数：必须 exit 2，而不是 --guard 绿灯后 --write 崩溃。"""
    _seed_rev(fake_git, "BASE", _v2({}))
    _write_baseline(workdir, _v2({}, file_step_bp=0))
    assert _guard(workdir, "--base", "BASE") == 2


def test_write_fails_closed_on_zero_file_step_bp(workdir: SimpleNamespace) -> None:
    """写回侧同样在 schema 层拦截 0 分档（fail-closed exit 2，不做除零崩溃）。"""
    _write_baseline(workdir, _v2({}, file_step_bp=0, last_observed=_last_observed(84, 100)))
    _write_lcov(workdir, [(index, 1 if index <= 90 else 0) for index in range(1, 101)])
    assert _write(workdir) == 2


def test_guard_rejects_lowered_new_file_min(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """把新增 ``.rs`` 准入门槛改成 0 等于废除准入，必须硬阻断（无 lower 通道）。"""
    _seed_rev(fake_git, "BASE", _v2({}, new_file_min_bp=8000))
    _write_baseline(workdir, _v2({}, new_file_min_bp=0))
    assert _guard(workdir, "--base", "BASE") == 1


def test_guard_rejects_lowered_file_cap(
    workdir: SimpleNamespace, fake_git: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """压低逐文件封顶即封死抬升空间。"""
    _seed_rev(fake_git, "BASE", _v2({}, file_cap_bp=9000))
    _write_baseline(workdir, _v2({}, file_cap_bp=7501))
    assert _guard(workdir, "--base", "BASE") == 1
    assert "file_cap_bp 7501 < 9000" in capsys.readouterr().err


def test_guard_rejects_raised_file_step(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """把分档调到 10000bp 让量化永远停在原档，逐文件棘轮永久停滞。"""
    _seed_rev(fake_git, "BASE", _v2({}, file_step_bp=50))
    _write_baseline(workdir, _v2({}, file_step_bp=10000))
    assert _guard(workdir, "--base", "BASE") == 1


def test_guard_reports_combined_param_relaxation(
    workdir: SimpleNamespace, fake_git: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """多个参数同时放宽不得互相掩盖：逐项独立比对，全部列出。"""
    _seed_rev(fake_git, "BASE", _v2({}, file_cap_bp=9000, new_file_min_bp=8000))
    _write_baseline(workdir, _v2({}, file_cap_bp=8000, new_file_min_bp=0))
    assert _guard(workdir, "--base", "BASE") == 1
    err = capsys.readouterr().err
    assert "file_cap_bp" in err and "new_file_min_bp" in err


def test_guard_rejects_param_relaxation_hidden_by_deleted_key(
    workdir: SimpleNamespace, fake_git: SimpleNamespace
) -> None:
    """删键即回落默认值：基准已收紧到 25bp 时删键（默认 50）仍属放宽。"""
    _seed_rev(fake_git, "BASE", _v2({}, file_step_bp=25))
    _write_baseline(workdir, _v2({}))
    assert _guard(workdir, "--base", "BASE") == 1


def test_guard_rejects_schema_downgrade_bypass(
    workdir: SimpleNamespace, fake_git: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """把 schema_version 改回 1 会让逐文件参数既不校验也不比对：降级本身必须阻断。"""
    _seed_rev(fake_git, "BASE", _v2({}, file_cap_bp=9000))
    head = _v2({}, file_cap_bp=7501)
    head["schema_version"] = 1
    _write_baseline(workdir, head)
    assert _guard(workdir, "--base", "BASE") == 1
    err = capsys.readouterr().err
    assert "降级" in err
    assert "file_cap_bp" not in err


def test_guard_accepts_tightened_governance_params(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """收紧方向（分档变小、封顶与准入门槛抬高）不得误伤。"""
    _seed_rev(fake_git, "BASE", _v2({}))
    head = _v2({}, file_step_bp=25, file_cap_bp=9500, new_file_min_bp=8500)
    _write_baseline(workdir, head)
    assert _guard(workdir, "--base", "BASE") == 0


def test_guard_skips_param_comparison_against_v1_base(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """v1 基准没有这些字段：v1 → v2 升级 PR 不得被误判成放宽参数。"""
    _seed_rev(fake_git, "BASE", _baseline())
    _write_baseline(workdir, _v2({}))
    assert _guard(workdir, "--base", "BASE") == 0


def test_write_creates_file_entries_and_upgrades_v1(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(last_observed=_last_observed(78, 100)))
    _write_lcov(workdir, [(index, 1 if index <= 84 else 0) for index in range(1, 101)], file_name="src/lib.rs")
    assert _write(workdir) == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert data["schema_version"] == 2
    assert data["files"]["src/lib.rs"]["bp"] == 8350  # (8400-20) 量化到 50bp 档
    assert data["files"]["src/lib.rs"]["missing"] == 16
    assert data["baseline_commit"] == "a" * 40
    assert data["source_tree_sha"] == TREE_SHA


def test_write_records_files_update_when_overall_saturated(workdir: SimpleNamespace) -> None:
    """整体已封顶但逐文件抬升：整体字段不变，只追加 files_update。"""
    baseline = _v2(
        {"src/lib.rs": {"bp": 8000, "missing": 20}},
        min_line_bp=9500,
        watermark_bp=9500,
        last_observed=_last_observed(95, 100),
    )
    _write_baseline(workdir, baseline)
    _write_lcov(workdir, [(index, 1 if index <= 95 else 0) for index in range(1, 101)], file_name="src/lib.rs")
    assert _write(workdir) == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert (data["min_line_bp"], data["watermark_bp"]) == (9500, 9500)
    assert data["files"]["src/lib.rs"]["bp"] == 9000  # 量化 9450 但封顶 90%
    assert data["history"][-1]["kind"] == "files_update"
    assert data["history"][-1]["files_raised"] == 1


def test_write_retires_deleted_files(workdir: SimpleNamespace) -> None:
    baseline = _v2(
        {"src/old.rs": {"bp": 9000, "missing": 2}},
        min_line_bp=7800,
        watermark_bp=7800,
        last_observed=_last_observed(78, 100),
    )
    _write_baseline(workdir, baseline)
    _write_lcov(workdir, [(index, 1 if index <= 80 else 0) for index in range(1, 101)], file_name="src/new.rs")
    assert _write(workdir) == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert "src/old.rs" not in data["files"]
    assert "src/new.rs" in data["files"]


def test_write_migrates_renamed_file_watermark(workdir: SimpleNamespace, rust_repo: SimpleNamespace) -> None:
    """``--write`` 迁键：真实 ``git mv`` 下旧键迁到新键并继承旧水位（含 files_update 审计）。"""
    baseline = _v2(
        {"src/old.rs": {"bp": 9000, "missing": 2}},
        baseline_commit=rust_repo.base,
        min_line_bp=9500,
        watermark_bp=9500,
        last_observed=_last_observed(95, 100),
    )
    _write_baseline(workdir, baseline)
    workdir.lcov.write_text(
        _lcov_multi(
            [(f"{ratchet.SIDECAR_DIR}/src/new.rs", [(index, 1 if index <= 90 else 0) for index in range(1, 101)])]
        ),
        encoding="utf-8",
    )
    assert _write(workdir) == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert "src/old.rs" not in data["files"]
    assert data["files"]["src/new.rs"]["bp"] == 9000  # 改名继承旧水位 9000，不因本次实测 90% 下降
    assert data["history"][-1]["kind"] == "files_update"
    assert data["history"][-1]["files_renamed"] == 1


def test_write_skips_stale_meta_without_touching_baseline(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(last_observed=_last_observed(84, 100)))
    before = workdir.baseline.read_text(encoding="utf-8")
    _write_lcov(workdir, [(index, 1 if index <= 90 else 0) for index in range(1, 101)])
    workdir.meta.write_text(
        json.dumps(
            {
                "source_sha": "a" * 40,
                "source_tree_sha": "d" * 64,
                "pyproject_sha256": "e" * 64,
            }
        ),
        encoding="utf-8",
    )
    assert (
        ratchet.main(
            [
                "--write",
                "--lcov",
                str(workdir.lcov),
                "--baseline",
                str(workdir.baseline),
                "--run-url",
                RUN_URL,
                "--coverage-meta",
                str(workdir.meta),
                "--expected-tree-sha",
                TREE_SHA,
            ]
        )
        == 0
    )
    assert workdir.baseline.read_text(encoding="utf-8") == before


def test_write_past_commit_drift_uses_meta_anchor(workdir: SimpleNamespace) -> None:
    """P1-1：commit 前进（纯文档 PR 合入）不阻止写回，``baseline_commit`` 锚取工件自带的 source_sha。

    原实现把 ``meta.source_sha != --expected-sha`` 当作陈旧，导致 sidecar 写回在 main 合入
    纯文档 PR 后恒定跳过（与 Python 侧整体/逐文件写入分裂同源）。
    """
    _write_baseline(workdir, _baseline(last_observed=_last_observed(84, 100)))
    _write_lcov(workdir, [(index, 1 if index <= 90 else 0) for index in range(1, 101)])
    pyproject_sha = hashlib.sha256((ratchet.ROOT / "pyproject.toml").read_bytes()).hexdigest()
    workdir.meta.write_text(
        json.dumps(
            {
                "source_sha": "c" * 40,
                "source_tree_sha": TREE_SHA,
                "pyproject_sha256": pyproject_sha,
            }
        ),
        encoding="utf-8",
    )
    assert (
        ratchet.main(
            [
                "--write",
                "--lcov",
                str(workdir.lcov),
                "--baseline",
                str(workdir.baseline),
                "--run-url",
                RUN_URL,
                "--coverage-meta",
                str(workdir.meta),
                "--expected-tree-sha",
                TREE_SHA,
            ]
        )
        == 0
    )
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert data["watermark_bp"] == 8970, "源码树一致必须真实抬升"
    assert data["baseline_commit"] == "c" * 40, "锚点必须取工件自带的实测提交"


def test_write_requires_coverage_meta(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline())
    _write_lcov(workdir, [(1, 1)])
    assert (
        ratchet.main(
            ["--write", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline), "--run-url", RUN_URL]
        )
        == 2
    )
