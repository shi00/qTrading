"""``scripts/check_coverage_ratchet.py`` 三模式契约单测（覆盖率单向棘轮）。

守护目标（对应 Plans.md「CI 覆盖率阈值单向棘轮」§2.2）：
- ``--check``：整数基点重算、``max(有效水位, fail_under*100)`` 门槛、0.5bp 边界、输入非法退出 2、
  D7 分母缩水（>2%）阻断（``lower`` 条目豁免）。
- ``--guard``：schema、bootstrap（全 0 base / base 无文件）、跨版本单调性、D6 双基准、
  D8 跨版本 ``fail_under`` 下限、D9 余量只降不升（不可被 lower 豁免）、``lower`` 唯一降级通道、
  抬升形态唯一性（必须等于 ``--write`` 输出）、不可达基线。
- ``--write``：抬升公式、同值不写文件、D7 分母缩水守卫、双字段同写、history 裁剪与审计字段、
  快照元数据新鲜度核验（源码树指纹 / pyproject 指纹失配时安全跳过并告警）。
- 源码树指纹：抬升基线必须携带与 ``HEAD`` 一致的 ``source_tree_sha``（常驻 ``--main-tip`` 守卫）。

不依赖真实 coverage 运行：覆盖率报告由 fixture 直接构造；只在 git 集成用例中使用临时仓库。
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import check_coverage_ratchet as ratchet

pytestmark = [pytest.mark.unit, pytest.mark.meta]

BASELINE_NAME = ratchet.BASELINE_NAME
# 单测把源码树指纹固定为常量：真实算法（git ls-tree 排序取 SHA-256）由
# ``tests/unit/test_ratchet_common.py`` 覆盖，这里只验证读写与守卫链路。
TREE_SHA = "a" * 64
PYPROJECT_TEXT = """\
[tool.coverage.report]
fail_under = 85
precision = 2
"""


@pytest.fixture(autouse=True)
def stub_source_tree_sha(monkeypatch: pytest.MonkeyPatch) -> str:
    """固定 ``_compute_source_tree_sha``，避免单测依赖真实仓库内容。"""
    monkeypatch.setattr(ratchet, "_compute_source_tree_sha", lambda rev: TREE_SHA)
    return TREE_SHA


def _baseline(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema_version": 1,
        "overall_bp": 8500,
        "watermark_bp": 8500,
        "noise_margin_bp": 20,
        "updated_at": "2026-12-12T00:00:00Z",
        "updated_by_run": "bootstrap",
        "last_observed": {"measured_bp": 0, "denominator": 0, "fragments": 0},
        "history": [],
    }
    data.update(overrides)
    return data


def _raise_entry(to_bp: int, measured_bp: int, *, from_bp: int = 8500) -> dict[str, Any]:
    """``--write`` 追加的 raise 审计条目（形态校验要求存在）。"""
    return {"kind": "raise", "from_bp": from_bp, "to_bp": to_bp, "measured_bp": measured_bp, "at": "t"}


def _coverage(
    covered_lines: int,
    num_statements: int,
    *,
    covered_branches: int | None = None,
    num_branches: int | None = None,
    branch: bool | None = True,
) -> dict[str, Any]:
    """构造 coverage.json 结构；``branch=None`` 时不写 ``meta.branch_coverage``。"""
    meta: dict[str, Any] = {"format": 3, "version": "test"}
    if branch is not None:
        meta["branch_coverage"] = branch
    totals: dict[str, Any] = {
        "covered_lines": covered_lines,
        "num_statements": num_statements,
        "percent_covered": 0,
    }
    if branch:
        totals["covered_branches"] = 0 if covered_branches is None else covered_branches
        totals["num_branches"] = 0 if num_branches is None else num_branches
    return {"meta": meta, "files": {"a.py": {}}, "totals": totals}


@pytest.fixture()
def workdir(tmp_path: Path) -> SimpleNamespace:
    """可写的输入文件目录（含默认合法的快照元数据）。"""
    coverage_path = tmp_path / "coverage.json"
    baseline_path = tmp_path / BASELINE_NAME
    pyproject_path = tmp_path / "pyproject.toml"
    meta_path = tmp_path / "coverage-snapshot-meta.json"
    pyproject_path.write_text(PYPROJECT_TEXT, encoding="utf-8")
    _write_meta(meta_path, pyproject_sha256=hashlib.sha256(pyproject_path.read_bytes()).hexdigest())
    return SimpleNamespace(
        dir=tmp_path,
        coverage=coverage_path,
        baseline=baseline_path,
        pyproject=pyproject_path,
        meta=meta_path,
    )


def _write_meta(
    path: Path,
    *,
    source_tree_sha: str = TREE_SHA,
    pyproject_sha256: str = "f" * 64,
) -> Path:
    """构造 ``ci-coverage`` 快照元数据（写回新鲜度核验的输入）。"""
    return _write_json(
        path,
        {
            "source_sha": "0" * 40,
            "source_tree_sha": source_tree_sha,
            "pyproject_sha256": pyproject_sha256,
        },
    )


def _write_json(path: Path, data: object) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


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


def _seed_rev(
    fake: SimpleNamespace,
    rev: str,
    baseline: dict[str, Any] | None,
    *,
    pyproject_text: str = PYPROJECT_TEXT,
) -> None:
    fake.verified.add(rev)
    if baseline is not None:
        fake.files[(rev, BASELINE_NAME)] = json.dumps(baseline)
    fake.files[(rev, ratchet.PYPROJECT_NAME)] = pyproject_text


def _guard_args(workdir: SimpleNamespace, *extra: str) -> list[str]:
    return [
        "--guard",
        "--baseline",
        str(workdir.baseline),
        "--pyproject",
        str(workdir.pyproject),
        *extra,
    ]


# ---- summarize_coverage：整数基点重算 ----


def test_summarize_coverage_counts_lines_and_branches(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(90, 100, covered_branches=10, num_branches=20))
    measured, denominator, measured_files = ratchet.summarize_coverage(workdir.coverage)
    assert measured == 8333
    assert denominator == 120
    assert measured_files == 1


def test_summarize_coverage_reports_measured_file_count(workdir: SimpleNamespace) -> None:
    """第三个返回值是 ``coverage.json`` 覆盖到的源码文件数，不是 ``.coverage.*`` 片段数。"""
    report = _coverage(85, 100, branch=False)
    report["files"] = {"a.py": {}, "b.py": {}, "c.py": {}}
    _write_json(workdir.coverage, report)
    _, _, measured_files = ratchet.summarize_coverage(workdir.coverage)
    assert measured_files == 3


def test_summarize_coverage_statement_only_when_branch_disabled(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(85, 100, branch=False))
    measured, denominator, _ = ratchet.summarize_coverage(workdir.coverage)
    assert measured == 8500
    assert denominator == 100


def test_summarize_coverage_rejects_unknown_branch_scope(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(85, 100, branch=None))
    with pytest.raises(ratchet.RatchetInputError, match="branch_coverage"):
        ratchet.summarize_coverage(workdir.coverage)


def test_summarize_coverage_rejects_zero_denominator(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(0, 0, branch=True))
    with pytest.raises(ratchet.RatchetInputError, match="分母"):
        ratchet.summarize_coverage(workdir.coverage)


def test_summarize_coverage_rejects_covered_above_total(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(101, 100, branch=False))
    with pytest.raises(ratchet.RatchetInputError, match="covered_lines"):
        ratchet.summarize_coverage(workdir.coverage)


def test_summarize_coverage_rejects_missing_report(workdir: SimpleNamespace) -> None:
    with pytest.raises(ratchet.RatchetInputError, match="覆盖率报告不存在"):
        ratchet.summarize_coverage(workdir.coverage)


# ---- --check ----


def test_check_passes_at_threshold(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(8500, 10000, branch=False))
    _write_json(workdir.baseline, _baseline())
    assert (
        ratchet.main(
            [
                "--check",
                "--coverage-file",
                str(workdir.coverage),
                "--baseline",
                str(workdir.baseline),
                "--pyproject",
                str(workdir.pyproject),
            ]
        )
        == 0
    )


def test_check_fails_one_bp_below_threshold(workdir: SimpleNamespace) -> None:
    """0.5bp 边界：整数基点 8499 必须红（coverage 自身的 precision=2 会四舍五入成 85.00）。"""
    _write_json(workdir.coverage, _coverage(8499, 10000, branch=False))
    _write_json(workdir.baseline, _baseline())
    assert (
        ratchet.main(
            [
                "--check",
                "--coverage-file",
                str(workdir.coverage),
                "--baseline",
                str(workdir.baseline),
                "--pyproject",
                str(workdir.pyproject),
            ]
        )
        == 1
    )


def test_check_uses_ratchet_watermark_above_fail_under(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(8999, 10000, branch=False))
    _write_json(workdir.baseline, _baseline(overall_bp=9000, watermark_bp=9000))
    assert (
        ratchet.main(
            [
                "--check",
                "--coverage-file",
                str(workdir.coverage),
                "--baseline",
                str(workdir.baseline),
                "--pyproject",
                str(workdir.pyproject),
            ]
        )
        == 1
    )


def test_check_uses_max_of_both_watermarks(workdir: SimpleNamespace) -> None:
    """门槛取 max(overall_bp, watermark_bp)：仅 watermark 更高时以 watermark 为准。"""
    _write_json(workdir.coverage, _coverage(8999, 10000, branch=False))
    _write_json(workdir.baseline, _baseline(overall_bp=8500, watermark_bp=9000))
    assert (
        ratchet.main(
            [
                "--check",
                "--coverage-file",
                str(workdir.coverage),
                "--baseline",
                str(workdir.baseline),
                "--pyproject",
                str(workdir.pyproject),
            ]
        )
        == 1
    )


def test_check_uses_fail_under_when_above_watermark(workdir: SimpleNamespace) -> None:
    (workdir.pyproject).write_text("[tool.coverage.report]\nfail_under = 90\n", encoding="utf-8")
    _write_json(workdir.coverage, _coverage(8700, 10000, branch=False))
    _write_json(workdir.baseline, _baseline())
    assert (
        ratchet.main(
            [
                "--check",
                "--coverage-file",
                str(workdir.coverage),
                "--baseline",
                str(workdir.baseline),
                "--pyproject",
                str(workdir.pyproject),
            ]
        )
        == 1
    )


def test_check_rejects_invalid_baseline(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(9000, 10000, branch=False))
    _write_json(workdir.baseline, _baseline(schema_version=2))
    assert (
        ratchet.main(
            [
                "--check",
                "--coverage-file",
                str(workdir.coverage),
                "--baseline",
                str(workdir.baseline),
                "--pyproject",
                str(workdir.pyproject),
            ]
        )
        == 2
    )


# ---- --check：D7 分母缩水守卫 ----


def _check_args(workdir: SimpleNamespace) -> list[str]:
    return [
        "--check",
        "--coverage-file",
        str(workdir.coverage),
        "--baseline",
        str(workdir.baseline),
        "--pyproject",
        str(workdir.pyproject),
    ]


def test_check_rejects_denominator_shrink(workdir: SimpleNamespace) -> None:
    """D7：PR 侧分母缩水 >2% 必须阻断（防靠 omit / 删模块刷高百分比）。"""
    _write_json(workdir.coverage, _coverage(9000, 9000, branch=False))
    _write_json(
        workdir.baseline, _baseline(last_observed={"measured_bp": 9000, "denominator": 10000, "fragments": 300})
    )
    assert ratchet.main(_check_args(workdir)) == 1


def test_check_allows_small_denominator_drift(workdir: SimpleNamespace) -> None:
    """常规重构删除 ≤2% 代码不误伤。"""
    _write_json(workdir.coverage, _coverage(9801, 9900, branch=False))
    _write_json(
        workdir.baseline, _baseline(last_observed={"measured_bp": 9000, "denominator": 10000, "fragments": 300})
    )
    assert ratchet.main(_check_args(workdir)) == 0


def test_check_allows_denominator_shrink_with_lower_entry(workdir: SimpleNamespace) -> None:
    """已按既有 lower 流程登记口径调整理由时放行。"""
    lower = {"kind": "lower", "to_bp": 8500, "reason": "omit 口径调整", "approved_by": "架构维护者"}
    _write_json(workdir.coverage, _coverage(9000, 9000, branch=False))
    _write_json(
        workdir.baseline,
        _baseline(
            history=[lower],
            last_observed={"measured_bp": 9000, "denominator": 10000, "fragments": 300},
        ),
    )
    assert ratchet.main(_check_args(workdir)) == 0


def test_check_skips_denominator_guard_on_bootstrap(workdir: SimpleNamespace) -> None:
    """``last_observed.denominator`` 为 0（bootstrap）时无参照点，不做分母守卫。"""
    _write_json(workdir.coverage, _coverage(900, 1000, branch=False))
    _write_json(workdir.baseline, _baseline())
    assert ratchet.main(_check_args(workdir)) == 0


# ---- 基线 schema ----


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"schema_version": 0}, "schema_version"),
        ({"noise_margin_bp": 51}, "noise_margin_bp"),
        ({"overall_bp": -1}, "overall_bp"),
        ({"watermark_bp": 10001}, "watermark_bp"),
        ({"history": [{"kind": "lower", "to_bp": 8000, "reason": "x"}]}, "approved_by"),
        ({"history": [{"kind": "unknown", "to_bp": 8000}]}, "kind"),
        ({"last_observed": {"measured_bp": 0, "denominator": 0}}, "fragments"),
        ({"source_tree_sha": "not-a-sha256"}, "source_tree_sha"),
        ({"source_tree_sha": "A" * 64}, "source_tree_sha"),
    ],
)
def test_validate_baseline_rejects_invalid_fields(overrides: dict[str, Any], match: str) -> None:
    with pytest.raises(ratchet.RatchetInputError, match=match):
        ratchet.validate_baseline(_baseline(**overrides))


def test_validate_baseline_rejects_bool_as_integer() -> None:
    with pytest.raises(ratchet.RatchetInputError, match="overall_bp"):
        ratchet.validate_baseline(_baseline(overall_bp=True))


def test_validate_baseline_rejects_bool_schema_version() -> None:
    """``True == 1``，schema_version 也必须做严格类型校验。"""
    with pytest.raises(ratchet.RatchetInputError, match="schema_version"):
        ratchet.validate_baseline(_baseline(schema_version=True))


def test_validate_baseline_accepts_repository_file() -> None:
    """仓库真实基线必须能被加载并通过 schema 校验，且保持「水位可达」自洽性。

    不冻结具体水位与实测值：棘轮每次抬升都会改写 ``overall_bp`` / ``watermark_bp`` /
    ``last_observed``（如 #2799：8500 → 9231），冻结字面量会让每次抬升后全仓单测变红。
    数值演化与跨版本单调性由 ``scripts/check_coverage_ratchet.py --guard`` 判定。
    """
    repo_baseline = Path(__file__).resolve().parents[2] / BASELINE_NAME
    data = ratchet.load_baseline(repo_baseline)
    assert data["schema_version"] == ratchet.SCHEMA_VERSION
    measured = data["last_observed"]["measured_bp"]
    if measured > 0:
        assert data["overall_bp"] <= measured, "基线水位不得高于最近一次实测（guard 判为不可达）"


# ---- --guard：bootstrap 与输入非法 ----


def test_guard_without_base_only_checks_schema(
    workdir: SimpleNamespace, fake_git: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_json(workdir.baseline, _baseline())
    assert ratchet.main(_guard_args(workdir)) == 0
    assert "仅做静态校验" in capsys.readouterr().out


def test_guard_rejects_watermark_below_absolute_floor(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_json(workdir.baseline, _baseline(overall_bp=8400, watermark_bp=8400))
    assert ratchet.main(_guard_args(workdir)) == 2


def test_guard_rejects_baseline_above_last_observation(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_json(
        workdir.baseline,
        _baseline(
            overall_bp=9200, watermark_bp=9200, last_observed={"measured_bp": 9000, "denominator": 10, "fragments": 1}
        ),
    )
    assert ratchet.main(_guard_args(workdir)) == 2


def test_guard_rejects_empty_base(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_json(workdir.baseline, _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "")) == 2


def test_guard_rejects_missing_head_baseline(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    assert ratchet.main(_guard_args(workdir, "--base", "0" * 40)) == 2


def test_guard_bootstraps_on_zero_sha(
    workdir: SimpleNamespace, fake_git: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_json(workdir.baseline, _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "0" * 40)) == 0
    assert "bootstrap" in capsys.readouterr().out


def test_guard_bootstraps_when_base_has_no_baseline(
    workdir: SimpleNamespace, fake_git: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_json(workdir.baseline, _baseline())
    _seed_rev(fake_git, "base-rev", None)
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 0
    assert "bootstrap" in capsys.readouterr().out


def test_guard_rejects_corrupted_base_baseline(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """base 侧基线 JSON 损坏必须 fail-closed（不得当作「无文件」bootstrap 放行）。"""
    _write_json(workdir.baseline, _baseline())
    fake_git.verified.add("base-rev")
    fake_git.files[("base-rev", ratchet.BASELINE_NAME)] = "{not-json"
    fake_git.files[("base-rev", ratchet.PYPROJECT_NAME)] = PYPROJECT_TEXT
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 2


def test_guard_rejects_unresolvable_base(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_json(workdir.baseline, _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "missing-rev")) == 2


def test_guard_rejects_empty_main_tip(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_json(workdir.baseline, _baseline())
    _seed_rev(fake_git, "base-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev", "--main-tip", "")) == 2


def test_guard_rejects_unresolvable_main_tip(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_json(workdir.baseline, _baseline())
    _seed_rev(fake_git, "base-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev", "--main-tip", "missing-tip")) == 2


def test_guard_verifies_main_tip_even_without_base(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """只给 --main-tip 也要校验 rev，不得静默忽略。"""
    _write_json(workdir.baseline, _baseline())
    assert ratchet.main(_guard_args(workdir, "--main-tip", "missing-tip")) == 2


# ---- --guard：单调性 ----


def test_guard_allows_raise(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """合法抬升必须等于 --write 形态：max(base 有效水位, 实测 − 余量) + raise 审计条目。"""
    _write_json(
        workdir.baseline,
        _baseline(
            overall_bp=9000,
            watermark_bp=9000,
            last_observed={"measured_bp": 9020, "denominator": 100, "fragments": 1},
            history=[_raise_entry(9000, 9020)],
        ),
    )
    _seed_rev(fake_git, "base-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 0


def test_guard_rejects_manual_raise_not_produced_by_write(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """手改水位到不可达高值（同时改 last_observed）必须红：该 PR 是非代码类，--check 不会运行。"""
    _write_json(
        workdir.baseline,
        _baseline(
            overall_bp=9500,
            watermark_bp=9500,
            last_observed={"measured_bp": 9520, "denominator": 100, "fragments": 1},
        ),
    )
    _seed_rev(fake_git, "base-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 1


def test_guard_rejects_raise_with_fabricated_lower_entry(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """抬升 + 伪造一条同值 lower 条目不得豁免形态校验（缺 raise 审计条目即红）。"""
    lower = {"kind": "lower", "to_bp": 9500, "reason": "口径调整", "approved_by": "架构维护者"}
    _write_json(
        workdir.baseline,
        _baseline(
            overall_bp=9500,
            watermark_bp=9500,
            last_observed={"measured_bp": 9520, "denominator": 100, "fragments": 1},
            history=[lower],
        ),
    )
    _seed_rev(fake_git, "base-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 1


def test_guard_rejects_raise_below_reference_watermark(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """抬升目标若低于「参考水位」与「实测 − 余量」的较大者，也不是 --write 形态。"""
    _write_json(
        workdir.baseline,
        _baseline(
            overall_bp=8600,
            watermark_bp=8600,
            last_observed={"measured_bp": 8600, "denominator": 100, "fragments": 1},
            history=[_raise_entry(8600, 8600)],
        ),
    )
    _seed_rev(fake_git, "base-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 1


def test_guard_rejects_raise_without_measurement(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """抬升但 last_observed.measured_bp 为 0：无法证明来自 --write。"""
    _write_json(workdir.baseline, _baseline(overall_bp=9000, watermark_bp=9000))
    _seed_rev(fake_git, "base-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 1


def test_guard_rejects_lower_effective(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_json(workdir.baseline, _baseline(overall_bp=8600, watermark_bp=8600))
    _seed_rev(fake_git, "base-rev", _baseline(overall_bp=9000, watermark_bp=9000))
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 1


def test_guard_rejects_lower_watermark_only(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_json(workdir.baseline, _baseline(overall_bp=9000, watermark_bp=9000))
    _seed_rev(fake_git, "base-rev", _baseline(overall_bp=9000, watermark_bp=9100))
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 1


def test_guard_rejects_larger_noise_margin(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_json(workdir.baseline, _baseline(noise_margin_bp=40))
    _seed_rev(fake_git, "base-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 1


def test_guard_rejects_margin_increase_even_with_lower_entry(
    workdir: SimpleNamespace, fake_git: SimpleNamespace
) -> None:
    """D9 回归：lower 条目不得顺带豁免 noise_margin 抬升（否则棘轮静默停滞）。"""
    lower = {"kind": "lower", "to_bp": 8500, "reason": "口径调整", "approved_by": "架构维护者"}
    _write_json(
        workdir.baseline,
        _baseline(overall_bp=8500, watermark_bp=8500, noise_margin_bp=50, history=[lower]),
    )
    _seed_rev(fake_git, "base-rev", _baseline(overall_bp=9000, watermark_bp=9000))
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 1


def test_guard_rejects_lowered_fail_under(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """D8：单 PR 同时降 fail_under 与基线，仍须走审批通道（无 lower 条目即红）。"""
    (workdir.pyproject).write_text("[tool.coverage.report]\nfail_under = 60\n", encoding="utf-8")
    _write_json(workdir.baseline, _baseline())
    _seed_rev(fake_git, "base-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 1


def test_guard_rejects_baseline_below_cross_version_floor(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """D8：跨版本下限取 max(base, head) fail_under；带 lower 条目也不得跌破该下限。"""
    (workdir.pyproject).write_text("[tool.coverage.report]\nfail_under = 60\n", encoding="utf-8")
    lower = {"kind": "lower", "to_bp": 8000, "reason": "口径调整", "approved_by": "架构维护者"}
    _write_json(workdir.baseline, _baseline(overall_bp=8000, watermark_bp=8000, history=[lower]))
    _seed_rev(fake_git, "base-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 2


def test_guard_allows_lower_with_new_entry(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    lower = {"kind": "lower", "to_bp": 8500, "reason": "分母口径调整", "approved_by": "架构维护者"}
    _write_json(workdir.baseline, _baseline(overall_bp=8500, watermark_bp=8500, history=[lower]))
    _seed_rev(fake_git, "base-rev", _baseline(overall_bp=9000, watermark_bp=9000))
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 0


def test_guard_rejects_reused_lower_entry(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """已在 base 中存在的 lower 条目不能重复充当降级通道。"""
    lower = {"kind": "lower", "to_bp": 8500, "reason": "分母口径调整", "approved_by": "架构维护者"}
    _write_json(workdir.baseline, _baseline(overall_bp=8500, watermark_bp=8500, history=[lower]))
    _seed_rev(
        fake_git,
        "base-rev",
        _baseline(overall_bp=9000, watermark_bp=9000, history=[lower]),
    )
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 1


def test_guard_rejects_reused_lower_entry_with_extra_field(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """给已用过的 lower 条目补描述字段不得被当作「新增」条目（身份键忽略 at/reason）。"""
    base_lower = {"kind": "lower", "to_bp": 8500, "reason": "口径调整", "approved_by": "架构维护者"}
    head_lower = dict(base_lower, at="2026-12-12T00:00:00Z")
    _write_json(workdir.baseline, _baseline(overall_bp=8500, watermark_bp=8500, history=[head_lower]))
    _seed_rev(
        fake_git,
        "base-rev",
        _baseline(overall_bp=9000, watermark_bp=9000, history=[base_lower]),
    )
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 1


def test_guard_rejects_lower_entry_with_mismatched_to_bp(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    lower = {"kind": "lower", "to_bp": 8300, "reason": "r", "approved_by": "a"}
    _write_json(workdir.baseline, _baseline(overall_bp=8500, watermark_bp=8500, history=[lower]))
    _seed_rev(fake_git, "base-rev", _baseline(overall_bp=9000, watermark_bp=9000))
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 1


# ---- --guard：D6 双基准 ----


def test_guard_compares_against_main_tip_when_baseline_modified(
    workdir: SimpleNamespace, fake_git: SimpleNamespace
) -> None:
    _write_json(
        workdir.baseline,
        _baseline(
            overall_bp=8600,
            watermark_bp=8600,
            last_observed={"measured_bp": 8620, "denominator": 100, "fragments": 1},
            history=[_raise_entry(8600, 8620)],
            source_tree_sha=TREE_SHA,
        ),
    )
    _seed_rev(fake_git, "base-rev", _baseline())
    _seed_rev(fake_git, "tip-rev", _baseline(overall_bp=9000, watermark_bp=9000))
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev", "--main-tip", "tip-rev")) == 1


def test_guard_skips_main_tip_when_baseline_unmodified(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """未改基线的 PR 合并后保留 main 版本，不因 main 水位上涨而误红。"""
    _write_json(workdir.baseline, _baseline())
    _seed_rev(fake_git, "base-rev", _baseline())
    _seed_rev(fake_git, "tip-rev", _baseline(overall_bp=9000, watermark_bp=9000))
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev", "--main-tip", "tip-rev")) == 0


def test_guard_allows_raise_above_main_tip(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_json(
        workdir.baseline,
        _baseline(
            overall_bp=9100,
            watermark_bp=9100,
            last_observed={"measured_bp": 9120, "denominator": 100, "fragments": 1},
            history=[_raise_entry(9100, 9120)],
            source_tree_sha=TREE_SHA,
        ),
    )
    _seed_rev(fake_git, "base-rev", _baseline())
    _seed_rev(fake_git, "tip-rev", _baseline(overall_bp=9000, watermark_bp=9000))
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev", "--main-tip", "tip-rev")) == 0


# ---- --guard：抬升基线的源码树新鲜度（Merge Queue 批处理安全） ----


def test_guard_rejects_raise_without_source_tree_sha(
    workdir: SimpleNamespace, fake_git: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """抬升基线缺 ``source_tree_sha``：无法证明水位来自当前源码树实测，必须红。"""
    _write_json(
        workdir.baseline,
        _baseline(
            overall_bp=9000,
            watermark_bp=9000,
            last_observed={"measured_bp": 9020, "denominator": 100, "fragments": 1},
            history=[_raise_entry(9000, 9020)],
        ),
    )
    _seed_rev(fake_git, "base-rev", _baseline())
    _seed_rev(fake_git, "tip-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev", "--main-tip", "tip-rev")) == 1
    assert "source_tree_sha" in capsys.readouterr().err


def test_guard_rejects_stale_source_tree_sha(
    workdir: SimpleNamespace, fake_git: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """陈旧自动 PR（前序 PR 已改源码树）的指纹必然失配，必须在合并前拦截。"""
    _write_json(
        workdir.baseline,
        _baseline(
            overall_bp=9000,
            watermark_bp=9000,
            last_observed={"measured_bp": 9020, "denominator": 100, "fragments": 1},
            history=[_raise_entry(9000, 9020)],
            source_tree_sha="b" * 64,
        ),
    )
    _seed_rev(fake_git, "base-rev", _baseline())
    _seed_rev(fake_git, "tip-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev", "--main-tip", "tip-rev")) == 1
    assert "陈旧" in capsys.readouterr().err


def test_guard_allows_raise_with_matching_source_tree_sha(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    _write_json(
        workdir.baseline,
        _baseline(
            overall_bp=9000,
            watermark_bp=9000,
            last_observed={"measured_bp": 9020, "denominator": 100, "fragments": 1},
            history=[_raise_entry(9000, 9020)],
            source_tree_sha=TREE_SHA,
        ),
    )
    _seed_rev(fake_git, "base-rev", _baseline())
    _seed_rev(fake_git, "tip-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev", "--main-tip", "tip-rev")) == 0


def test_guard_skips_freshness_for_pure_document_pr(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """未抬升基线的 PR（纯文档 / 代码）不要求指纹：无关 PR 不得无故停滞。"""
    _write_json(workdir.baseline, _baseline())
    _seed_rev(fake_git, "base-rev", _baseline())
    _seed_rev(fake_git, "tip-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev", "--main-tip", "tip-rev")) == 0


# ---- --write ----


def _write_args(workdir: SimpleNamespace, *extra: str) -> list[str]:
    return [
        "--write",
        "--coverage-file",
        str(workdir.coverage),
        "--coverage-meta",
        str(workdir.meta),
        "--expected-tree-sha",
        TREE_SHA,
        "--baseline",
        str(workdir.baseline),
        "--pyproject",
        str(workdir.pyproject),
        *extra,
    ]


def test_write_raises_both_watermarks_and_records_history(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(9200, 10000, branch=False))
    _write_json(workdir.baseline, _baseline())
    exit_code = ratchet.main(_write_args(workdir, "--run-url", "https://ci/run/1", "--now", "2026-12-13T00:00:00Z"))
    assert exit_code == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert data["overall_bp"] == 9180
    assert data["watermark_bp"] == 9180
    assert data["updated_at"] == "2026-12-13T00:00:00Z"
    assert data["updated_by_run"] == "https://ci/run/1"
    assert data["last_observed"] == {"measured_bp": 9200, "denominator": 10000, "fragments": 1}
    assert data["source_tree_sha"] == TREE_SHA
    assert data["history"] == [
        {"kind": "raise", "from_bp": 8500, "to_bp": 9180, "measured_bp": 9200, "at": "2026-12-13T00:00:00Z"}
    ]


def test_write_keeps_file_bytes_when_already_saturated(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(8600, 10000, branch=False))
    _write_json(workdir.baseline, _baseline(overall_bp=9000, watermark_bp=9000))
    before = workdir.baseline.read_text(encoding="utf-8")
    assert ratchet.main(_write_args(workdir)) == 0
    assert workdir.baseline.read_text(encoding="utf-8") == before


def test_write_refuses_when_denominator_shrinks(workdir: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    """D7：分母缩水 >1% 时拒绝抬升并告警（防靠 omit / 删模块刷分）。"""
    _write_json(workdir.coverage, _coverage(920, 1000, branch=False))
    _write_json(
        workdir.baseline,
        _baseline(last_observed={"measured_bp": 9000, "denominator": 2000, "fragments": 2}),
    )
    before = workdir.baseline.read_text(encoding="utf-8")
    assert ratchet.main(_write_args(workdir)) == 0
    assert workdir.baseline.read_text(encoding="utf-8") == before
    assert "::warning::" in capsys.readouterr().out


def test_write_allows_small_denominator_drift(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(1900, 1990, branch=False))
    _write_json(
        workdir.baseline,
        _baseline(last_observed={"measured_bp": 9000, "denominator": 2000, "fragments": 2}),
    )
    assert ratchet.main(_write_args(workdir)) == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert data["overall_bp"] == 9527


def test_write_trims_history_to_limit(workdir: SimpleNamespace) -> None:
    history = [
        {"kind": "raise", "from_bp": 8500, "to_bp": 8600 + index, "measured_bp": 8600, "at": "t"}
        for index in range(ratchet.HISTORY_LIMIT)
    ]
    _write_json(workdir.coverage, _coverage(9200, 10000, branch=False))
    _write_json(workdir.baseline, _baseline(overall_bp=9000, watermark_bp=9000, history=history))
    assert ratchet.main(_write_args(workdir)) == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert len(data["history"]) == ratchet.HISTORY_LIMIT
    assert data["history"][-1]["to_bp"] == 9180
    assert data["history"][0] == history[1]


def test_write_rejects_invalid_baseline(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(9200, 10000, branch=False))
    _write_json(workdir.baseline, _baseline(noise_margin_bp=60))
    assert ratchet.main(_write_args(workdir)) == 2


def test_write_is_idempotent(workdir: SimpleNamespace) -> None:
    """同一份实测报告连跑两次：第一次抬升，第二次字节不变（幂等）。"""
    _write_json(workdir.coverage, _coverage(9200, 10000, branch=False))
    _write_json(workdir.baseline, _baseline())
    assert ratchet.main(_write_args(workdir, "--now", "2026-12-13T00:00:00Z")) == 0
    first = workdir.baseline.read_text(encoding="utf-8")
    assert ratchet.main(_write_args(workdir, "--now", "2026-12-13T01:00:00Z")) == 0
    assert workdir.baseline.read_text(encoding="utf-8") == first


def test_write_keeps_watermark_under_out_of_order_measurements(workdir: SimpleNamespace) -> None:
    """R22：乱序写入下最终值必须为最大值（先低后高再低，水位不回退）。"""
    _write_json(workdir.baseline, _baseline())
    _write_json(workdir.coverage, _coverage(8000, 10000, branch=False))
    assert ratchet.main(_write_args(workdir)) == 0
    _write_json(workdir.coverage, _coverage(9200, 10000, branch=False))
    assert ratchet.main(_write_args(workdir, "--now", "2026-12-13T00:00:00Z")) == 0
    _write_json(workdir.coverage, _coverage(8100, 10000, branch=False))
    assert ratchet.main(_write_args(workdir)) == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert data["overall_bp"] == 9180
    assert data["watermark_bp"] == 9180
    assert [entry["kind"] for entry in data["history"]] == ["raise"]


def test_guard_accepts_real_writer_output(workdir: SimpleNamespace, fake_git: SimpleNamespace) -> None:
    """``--write`` 的真实输出必须恒被 guard 接受（否则 bot PR 永远红、棘轮停滞）。"""
    _write_json(workdir.coverage, _coverage(9253, 10000, branch=False))
    _write_json(workdir.baseline, _baseline())
    assert ratchet.main(_write_args(workdir, "--now", "2026-12-13T00:00:00Z")) == 0
    written = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert written["overall_bp"] == 9233
    _seed_rev(fake_git, "base-rev", _baseline())
    assert ratchet.main(_guard_args(workdir, "--base", "base-rev")) == 0


def test_write_never_creates_lower_entry(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(8000, 10000, branch=False))
    _write_json(workdir.baseline, _baseline(overall_bp=9000, watermark_bp=9000))
    assert ratchet.main(_write_args(workdir)) == 0
    data = json.loads(workdir.baseline.read_text(encoding="utf-8"))
    assert [entry["kind"] for entry in data["history"]] == []


# ---- --write：快照元数据新鲜度（陈旧工件绝不写盘） ----


def test_write_requires_coverage_meta(workdir: SimpleNamespace) -> None:
    """``--write`` 缺少 ``--coverage-meta`` 即拒绝（不允许无新鲜度证据的自动写回）。"""
    _write_json(workdir.coverage, _coverage(9200, 10000, branch=False))
    _write_json(workdir.baseline, _baseline())
    args = ["--write", "--coverage-file", str(workdir.coverage), "--baseline", str(workdir.baseline)]
    assert ratchet.main(args) == 2


@pytest.mark.parametrize(
    ("meta", "match"),
    [
        ({"source_sha": "0" * 40, "source_tree_sha": TREE_SHA}, "pyproject_sha256"),
        ({"source_sha": "0" * 40, "pyproject_sha256": "f" * 64}, "source_tree_sha"),
        ({"source_sha": "0" * 40, "source_tree_sha": "short", "pyproject_sha256": "f" * 64}, "source_tree_sha"),
    ],
)
def test_write_rejects_malformed_meta(workdir: SimpleNamespace, meta: dict[str, Any], match: str) -> None:
    _write_json(workdir.coverage, _coverage(9200, 10000, branch=False))
    _write_json(workdir.baseline, _baseline())
    _write_json(workdir.meta, meta)
    assert ratchet.main(_write_args(workdir)) == 2
    assert json.loads(workdir.baseline.read_text(encoding="utf-8")) == _baseline()


def test_write_skips_when_tree_sha_stale(workdir: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    """工件实测时的源码树已不是目标源码树：安全跳过（exit 0 + 告警），不写盘。"""
    _write_json(workdir.coverage, _coverage(9200, 10000, branch=False))
    _write_json(workdir.baseline, _baseline())
    _write_meta(
        workdir.meta,
        source_tree_sha="b" * 64,
        pyproject_sha256=hashlib.sha256(workdir.pyproject.read_bytes()).hexdigest(),
    )
    before = workdir.baseline.read_text(encoding="utf-8")
    assert ratchet.main(_write_args(workdir)) == 0
    assert workdir.baseline.read_text(encoding="utf-8") == before
    assert "::warning::" in capsys.readouterr().out


def test_write_skips_when_pyproject_sha_stale(workdir: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    """``pyproject.toml``（覆盖率配置）已变：同一实测工件不再可信，安全跳过。"""
    _write_json(workdir.coverage, _coverage(9200, 10000, branch=False))
    _write_json(workdir.baseline, _baseline())
    _write_meta(workdir.meta, source_tree_sha=TREE_SHA, pyproject_sha256="b" * 64)
    before = workdir.baseline.read_text(encoding="utf-8")
    assert ratchet.main(_write_args(workdir)) == 0
    assert workdir.baseline.read_text(encoding="utf-8") == before
    assert "pyproject_sha256" in capsys.readouterr().out


def test_write_rejects_malformed_expected_tree_sha(workdir: SimpleNamespace) -> None:
    _write_json(workdir.coverage, _coverage(9200, 10000, branch=False))
    _write_json(workdir.baseline, _baseline())
    args = _write_args(workdir)
    args[args.index("--expected-tree-sha") + 1] = "not-a-sha"
    assert ratchet.main(args) == 2


def test_expected_tree_sha_defaults_to_origin_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """未显式给出 ``--expected-tree-sha``：按 ``origin/main`` 现算（写回目标是 main 实测）。"""
    seen: list[str] = []

    def _fake(rev: str) -> str:
        seen.append(rev)
        return TREE_SHA

    monkeypatch.setattr(ratchet, "_compute_source_tree_sha", _fake)
    assert ratchet._expected_tree_sha(None) == TREE_SHA
    assert seen == [ratchet.DEFAULT_TREE_REV]


# ---- 脚本自身约束 ----


def test_script_does_not_import_coverage() -> None:
    """纯标准库实现：脚本不得在运行时依赖 coverage / pytest-cov。"""
    source = Path(ratchet.__file__).read_text(encoding="utf-8")
    imports = re.findall(r"^\s*(?:import|from)\s+(coverage|pytest_cov|pytest)\b", source, re.MULTILINE)
    assert imports == []


# ---- git 集成（临时仓库，验证 rev 解析与缺失文件语义） ----


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, f"git {' '.join(args)} 失败: {result.stderr}"
    return result


@pytest.fixture()
def real_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    (repo / BASELINE_NAME).write_text(json.dumps(_baseline()), encoding="utf-8")
    (repo / "pyproject.toml").write_text(PYPROJECT_TEXT, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    monkeypatch.setattr(ratchet, "ROOT", repo)
    return repo


def test_git_helpers_read_head_and_detect_missing_file(real_repo: Path) -> None:
    ratchet._verify_rev("HEAD")
    text = ratchet._file_text_in_rev("HEAD", BASELINE_NAME)
    assert text is not None
    assert (
        tomllib.loads(ratchet._file_text_in_rev("HEAD", ratchet.PYPROJECT_NAME) or "")["tool"]["coverage"]["report"][
            "fail_under"
        ]
        == 85
    )
    assert ratchet._file_text_in_rev("HEAD", "no-such-file.json") is None
    assert ratchet._fail_under_in_rev("HEAD", 0) == 8500


def test_git_helpers_reject_unknown_rev(real_repo: Path) -> None:
    with pytest.raises(ratchet.RatchetInputError, match="不可解析"):
        ratchet._verify_rev("no-such-rev")
