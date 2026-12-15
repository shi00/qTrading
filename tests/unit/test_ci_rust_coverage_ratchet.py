"""Rust sidecar 行覆盖率棘轮契约（门禁 75 → 78）。

守护目标：
- ``sidecar.yml`` 的覆盖率步骤必须存在，且保持 enforced 形态：``--bins --lcov
  --fail-under-lines``；步骤缺失、``run`` 缺失或 YAML 不可解析时一律抛
  ``AssertionError``（fail-closed），不得静默通过。
- 阈值字面量不得低于 :data:`MIN_FAIL_UNDER_LINES`（防止被静默下调），且文件内任何位置的
  阈值都不得低于该下限（防止在别处新增更低的第二道门禁）。
- 门禁不得被软化：``continue-on-error``、``|| true``、改动事件条件都会让阈值形同虚设。
- ``docs/guides/ci-cd.md`` 记载的门禁阈值必须与 workflow 完全一致（两处漂移即失败）。

抬档流程（≥5 次 run 实测一致、实测 − 新门禁 ≥ 3pp）见 ``sidecar.yml`` 覆盖率步骤上方注释与
``docs/guides/ci-cd.md`` 的 Rust 行覆盖率棘轮小节；抬档时须同步上调本文件的
``MIN_FAIL_UNDER_LINES``，让它继续作为不可回落的硬下限。

下方每个解析辅助函数都配有合成反例用例，证明它在输入不合规时确实会失败——否则「真实仓库
恰好合规」无法区分「校验生效」与「断言退化为同义反复」。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.meta]

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "sidecar.yml"
DOC_PATH = REPO_ROOT / "docs" / "guides" / "ci-cd.md"

LINT_JOB = "lint-test"
COVERAGE_STEP_NAME = "cargo llvm-cov (unit tests coverage, Linux only, enforced)"

# 棘轮硬下限：抬档时同步上调，抬档后不得回落到该值以下。
# 故意写成独立常量，而不是从被检文件里反读取期望值——后者会让断言退化为同义反复。
MIN_FAIL_UNDER_LINES = 78

_FLAG_RE = re.compile(r"--fail-under-lines(?:\s+|=)(\d+)")
_DOC_COMMAND_PREFIX = "cargo llvm-cov"


def _fail_under_values(text: str) -> list[int]:
    """返回 ``text`` 中出现的全部 ``--fail-under-lines <N>`` 数值（整数）。"""
    return [int(value) for value in _FLAG_RE.findall(text)]


def _single_threshold(text: str, *, where: str) -> int:
    """解析唯一阈值；缺失或重复出现即抛 ``AssertionError``（fail-closed）。"""
    values = _fail_under_values(text)
    if len(values) != 1:
        raise AssertionError(f"{where} 的 --fail-under-lines 应恰好出现 1 次，实际 {len(values)} 次：{values}")
    return values[0]


def _require_floor(value: int, *, where: str) -> None:
    """阈值低于棘轮硬下限即抛 ``AssertionError``（禁止静默下调）。"""
    if value < MIN_FAIL_UNDER_LINES:
        raise AssertionError(
            f"{where} 的 --fail-under-lines={value} 低于棘轮下限 {MIN_FAIL_UNDER_LINES}（禁止静默下调）"
        )


def _require_doc_sync(doc_value: int, workflow_value: int) -> None:
    """文档阈值与 workflow 阈值不等即抛 ``AssertionError``（两处漂移）。"""
    if doc_value != workflow_value:
        raise AssertionError(f"ci-cd.md 记载的阈值 {doc_value} 与 sidecar.yml 的 {workflow_value} 不一致（两处漂移）")


def _load_workflow(workflow_text: str) -> dict[str, object]:
    try:
        loaded = yaml.safe_load(workflow_text)
    except yaml.YAMLError as exc:
        raise AssertionError(f"sidecar.yml 无法解析为 YAML: {type(exc).__name__}") from exc
    if not isinstance(loaded, dict):
        raise AssertionError("sidecar.yml 顶层必须是 mapping")
    return {str(key): value for key, value in loaded.items()}


def _lint_job(workflow_text: str) -> dict[str, object]:
    """取出 ``lint-test`` job；缺失即抛 ``AssertionError``。"""
    jobs = _load_workflow(workflow_text).get("jobs")
    if not isinstance(jobs, dict):
        raise AssertionError("sidecar.yml 缺少 jobs mapping")
    lint_test = jobs.get(LINT_JOB)
    if not isinstance(lint_test, dict):
        raise AssertionError(f"sidecar.yml 缺少 job {LINT_JOB}")
    return {str(key): value for key, value in lint_test.items()}


def _coverage_step(workflow_text: str) -> dict[str, object]:
    """取出 ``lint-test`` 中唯一的覆盖率步骤；缺失或重复即抛 ``AssertionError``。"""
    steps = _lint_job(workflow_text).get("steps")
    if not isinstance(steps, list):
        raise AssertionError(f"{LINT_JOB} 缺少 steps 列表")
    matched: list[dict[str, object]] = []
    for step in steps:
        if isinstance(step, dict) and step.get("name") == COVERAGE_STEP_NAME:
            matched.append({str(key): value for key, value in step.items()})
    if len(matched) != 1:
        raise AssertionError(f"{LINT_JOB} 中应恰好有一个覆盖率步骤 {COVERAGE_STEP_NAME!r}，实际 {len(matched)} 个")
    return matched[0]


def _coverage_run(workflow_text: str) -> str:
    """取覆盖率步骤的 ``run`` 命令；缺失即抛 ``AssertionError``（门禁未实际执行）。"""
    run = _coverage_step(workflow_text).get("run")
    if not isinstance(run, str) or not run.strip():
        raise AssertionError("覆盖率步骤缺少 run 命令（门禁未实际执行）")
    return run


def _doc_gate_command(doc_text: str) -> str:
    """取 ci-cd.md 中唯一一行带阈值的 ``cargo llvm-cov`` 命令。

    约定：文档只允许出现一行描述**当前门禁**的完整命令；目标值 / 历史值用纯百分比表述，
    不得重复写出带 ``--fail-under-lines`` 的命令（否则本函数报错，强制把口径写清楚）。
    """
    commands = [
        line.strip()
        for line in doc_text.splitlines()
        if line.strip().startswith(_DOC_COMMAND_PREFIX) and "--fail-under-lines" in line
    ]
    if len(commands) != 1:
        raise AssertionError(
            f"ci-cd.md 中应恰好有 1 行带 --fail-under-lines 的 cargo llvm-cov 命令，实际 {len(commands)} 行"
        )
    return commands[0]


@pytest.fixture(scope="module")
def workflow_text() -> str:
    return WORKFLOW_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def doc_text() -> str:
    return DOC_PATH.read_text(encoding="utf-8")


def test_coverage_step_keeps_enforced_flags(workflow_text: str) -> None:
    run = _coverage_run(workflow_text)
    assert run.startswith("cargo llvm-cov "), f"覆盖率步骤必须直接执行 cargo llvm-cov，实际: {run}"
    for flag in ("--bins", "--lcov", "--fail-under-lines"):
        assert flag in run, f"覆盖率步骤丢失 {flag}（三者的口径见棘轮小节，缺一即取数口径失真）: {run}"


def test_threshold_never_below_ratchet_floor(workflow_text: str) -> None:
    step_value = _single_threshold(_coverage_run(workflow_text), where="sidecar.yml 覆盖率步骤")
    _require_floor(step_value, where="sidecar.yml 覆盖率步骤")
    for value in _fail_under_values(workflow_text):
        _require_floor(value, where="sidecar.yml 文件内所有阈值")


def test_coverage_step_is_not_softened(workflow_text: str) -> None:
    step = _coverage_step(workflow_text)
    assert step.get("continue-on-error") in (None, False), "覆盖率步骤不得 continue-on-error（失败必须阻断）"
    assert _lint_job(workflow_text).get("continue-on-error") in (None, False), (
        "lint-test 不得 continue-on-error（job 级软化会让覆盖率失败不再阻断）"
    )
    assert "|| true" not in _coverage_run(workflow_text), "覆盖率命令不得用 || true 吞掉失败"
    condition = step.get("if")
    assert isinstance(condition, str) and "matrix.os == 'linux'" in condition, (
        f"覆盖率步骤的 if 条件不得改动（改掉即整条门禁失效），实际: {condition!r}"
    )


def test_doc_threshold_matches_workflow(workflow_text: str, doc_text: str) -> None:
    workflow_value = _single_threshold(_coverage_run(workflow_text), where="sidecar.yml 覆盖率步骤")
    doc_value = _single_threshold(_doc_gate_command(doc_text), where="ci-cd.md 覆盖率命令")
    _require_doc_sync(doc_value, workflow_value)


_MISSING_STEP_YAML = """jobs:
  lint-test:
    steps:
      - name: cargo fmt --check
        run: cargo fmt --check
"""

_MISSING_RUN_YAML = """jobs:
  lint-test:
    steps:
      - name: cargo llvm-cov (unit tests coverage, Linux only, enforced)
        env:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
"""


def test_missing_coverage_step_fails_closed() -> None:
    with pytest.raises(AssertionError, match="覆盖率步骤"):
        _coverage_step(_MISSING_STEP_YAML)


def test_missing_run_fails_closed() -> None:
    with pytest.raises(AssertionError, match="run 命令"):
        _coverage_run(_MISSING_RUN_YAML)


def test_unparsable_workflow_fails_closed() -> None:
    with pytest.raises(AssertionError, match="YAML"):
        _coverage_step("jobs: [unclosed")


def test_missing_threshold_fails_closed() -> None:
    with pytest.raises(AssertionError, match="--fail-under-lines"):
        _single_threshold("cargo llvm-cov --bins --lcov --output-path lcov.info", where="合成步骤")


def test_duplicate_threshold_fails_closed() -> None:
    with pytest.raises(AssertionError, match="恰好出现 1 次"):
        _single_threshold(
            "cargo llvm-cov --bins --lcov --fail-under-lines 78 --fail-under-lines 90",
            where="合成步骤",
        )


def test_lowered_threshold_is_rejected() -> None:
    with pytest.raises(AssertionError, match="低于棘轮下限"):
        _require_floor(75, where="合成步骤")


def test_doc_missing_threshold_fails_closed() -> None:
    with pytest.raises(AssertionError, match="cargo llvm-cov"):
        _doc_gate_command("文档里没有任何覆盖率命令。")


def test_doc_drift_is_detected() -> None:
    with pytest.raises(AssertionError, match="不一致"):
        _require_doc_sync(77, 78)
