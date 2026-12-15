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

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import check_rust_coverage_ratchet as ratchet

pytestmark = [pytest.mark.unit, pytest.mark.meta]

BASELINE_NAME = ratchet.BASELINE_NAME
RUN_URL = "https://github.com/owner/repo/actions/runs/1"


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

    def _verify_rev(rev: str) -> None:
        if rev not in verified:
            raise ratchet.RatchetInputError(f"git rev 不可解析: {rev!r}")

    def _file_text_in_rev(rev: str, relative_path: str) -> str | None:
        return files.get((rev, relative_path))

    monkeypatch.setattr(ratchet, "_verify_rev", _verify_rev)
    monkeypatch.setattr(ratchet, "_file_text_in_rev", _file_text_in_rev)
    return SimpleNamespace(files=files, verified=verified)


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
    _write_baseline(workdir, _baseline(schema_version=2))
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
    return ratchet.main(
        ["--write", "--lcov", str(workdir.lcov), "--baseline", str(workdir.baseline), "--run-url", RUN_URL, *extra]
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
    assert text.startswith('{\n  "schema_version": 1')
    assert list(workdir.dir.glob(f"{BASELINE_NAME}.*.tmp")) == []


def test_write_does_not_touch_file_when_no_raise(workdir: SimpleNamespace) -> None:
    _write_baseline(workdir, _baseline(last_observed=_last_observed(84, 100)))
    before = workdir.baseline.read_text(encoding="utf-8")
    _write_lcov(workdir, [(index, 1 if index < 70 else 0) for index in range(1, 101)])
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
