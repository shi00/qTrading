"""CI-F03：Linux 测试拆分后的覆盖率采集/合并契约。

守护目标：
- 单测 / 集成 / embedded 三个采集 job 只产覆盖率片段（``COVERAGE_FILE=cov/*.data`` 且
  ``--cov-report=``），不得在采集阶段产出 ``coverage.xml`` / ``coverage.json``，避免下游
  或人工消费到局部报告。
- ``ci-coverage`` 必须按 ``coverage combine`` → ``coverage xml`` → ``coverage json`` →
  ``coverage report`` 的顺序产出唯一最终报告；``fail_under`` 只在合并后的数据上判定。
- combine 前必须断言 unit 4 分片 + integration + embedded 共 6 份片段齐全，缺任一份即
  fail-closed（残缺片段会被 combine 成「高覆盖率」静默放行）。
- per-file / 分层 / diff / Codecov / artifact 等下游步骤必须位于 combine 之后，且消费
  同名 ``coverage.xml`` / ``coverage.json``。
- ``pyproject.toml`` 的 ``[tool.coverage.report] fail_under`` 是静态阈值（数值允许调整，测试
  不冻结），workflow 不得以更低的 ``--cov-fail-under`` 放宽，也不得对覆盖率步骤使用
  ``continue-on-error``。
- 两组 Linux job 的跳过条件各自同源、不得互相污染：依赖仓库 secrets 的
  integration / embedded / coverage 共用「排除 dependabot 与 fork PR」的模板；不依赖任何
  secret 的 unit / static 只按 ``needs.changes.outputs.code == 'true'`` 执行，fork 与
  Dependabot PR 同样运行（P1-1），不得再出现 dependabot / fork 排除条件。

测试只读解析 YAML / TOML，不安装 pytest-cov、不执行 workflow。
"""

from __future__ import annotations

import copy
import json
import re
import shlex
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import check_coverage_ratchet as coverage_ratchet

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci_cd.yml"
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
BASELINE_PATH = REPO_ROOT / "coverage-baseline.json"
CODEOWNERS_PATH = REPO_ROOT / ".github" / "CODEOWNERS"

GATE_JOB = "ci-coverage"
GATE_COMBINE_STEP = "Combine coverage and generate reports"
GATE_RATCHET_STEP = "Check coverage ratchet"
GATE_PER_FILE_STEP = "Check Per-File Coverage >= 80%"
GATE_FLOORS_STEP = "Guard per-file coverage floors (D37 单调水位)"
GATE_DOWNSTREAM_STEPS = (
    GATE_RATCHET_STEP,
    GATE_PER_FILE_STEP,
    "Report Layered Coverage (review07-G14, advisory)",
    "Check diff coverage",
    "Upload coverage to Codecov",
    "Upload coverage reports",
)

GUARD_JOB = "coverage-ratchet-guard"
GUARD_STEP = "Guard ratchet baselines"
UPDATE_JOB = "coverage-ratchet-update"
UPDATE_STEP = "Update baseline from measured coverage"
RATCHET_ARTIFACT = "coverage-report-Linux-3.14"

# 采集 job → (测试步骤名, 覆盖率片段路径)
# 单测 job 以 4 个 matrix 分片并行，片段名必须含 shard（merge-multiple 会覆盖同名文件）；
# 集成 / embedded 仍为单 job。
COLLECTORS = {
    "ci-checks": ("Run Unit Tests", "cov/unit-${{ matrix.shard }}.data"),
    "ci-checks-integration": ("Run Integration Tests", "cov/integration.data"),
    "ci-checks-embedded": ("Run agent embedded integration tests (serial, sidecar)", "cov/embedded.data"),
}

# 依赖仓库 secrets 的 Linux job：postgres service 容器（CI_PG_PASSWORD）与 CODECOV_TOKEN 在
# fork / Dependabot PR 下不可用，必须整体跳过，故共用逐字一致的跳过模板。
SECRET_LINUX_JOBS = ("ci-checks-integration", "ci-checks-embedded", "ci-coverage")

# 不依赖任何 secret 的 Linux job：只按变更分类决定是否执行，fork / Dependabot PR 同样运行。
SECRETLESS_LINUX_JOBS = ("ci-checks", "ci-checks-static")

# 依赖 secrets 的跳过模板：显式排除 Dependabot 与 fork PR（平台不注入 secrets）。
SECRET_SKIP_CONDITION = (
    "needs.changes.outputs.code == 'true' && github.actor != 'dependabot[bot]' && "
    "(github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository)"
)
# 无 secret 依赖的跳过模板：只看变更分类。
SECRETLESS_SKIP_CONDITION = "needs.changes.outputs.code == 'true'"


def _fail_under_bp() -> int:
    """现读 ``pyproject.toml`` 的 ``fail_under`` 基点。

    阈值属静态配置、允许随策略调整，测试只校验其合法性与自洽性，不冻结字面量。
    """
    return coverage_ratchet.load_fail_under(PYPROJECT_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    return yaml.safe_load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))


def _steps(workflow: dict[str, Any], job: str) -> list[dict[str, Any]]:
    assert job in workflow["jobs"], f"ci_cd.yml 缺少 job: {job}"
    return workflow["jobs"][job]["steps"]


def _step(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1, f"应恰有一个 `{name}` 步骤，实际: {len(matches)}"
    return matches[0]


def _step_index(steps: list[dict[str, Any]], name: str) -> int:
    indexes = [index for index, step in enumerate(steps) if step.get("name") == name]
    assert len(indexes) == 1, f"应恰有一个 `{name}` 步骤，实际: {len(indexes)}"
    return indexes[0]


def _code_lines(run: str) -> list[str]:
    """剔除 shell 注释行，只保留真实执行的命令文本（契约只约束命令参数）。"""
    return [line for line in run.splitlines() if not line.strip().startswith("#")]


def _tokens(step: dict[str, Any]) -> list[str]:
    run = step.get("run")
    assert isinstance(run, str), f"步骤 `{step.get('name')}` 缺少 run 脚本"
    return run.replace("\\\n", " ").split()


def _has_flag(tokens: list[str], flag: str) -> bool:
    return any(token == flag for token in tokens)


def _flag_values(tokens: list[str], flag: str) -> list[str]:
    prefix = f"{flag}="
    return [token[len(prefix) :] for token in tokens if token.startswith(prefix)]


def _assert_collector(job: str, steps: list[dict[str, Any]], step_name: str, coverage_file: str) -> None:
    step = _step(steps, step_name)
    tokens = _tokens(step)
    assert _has_flag(tokens, "--cov"), f"{job} 采集阶段缺少 --cov"
    assert not _has_flag(tokens, "--cov-append"), f"{job} 拆分后不得再使用 --cov-append"
    assert _flag_values(tokens, "--cov-report") == [""], (
        f"{job} 采集阶段必须且只能使用 `--cov-report=`（禁止产出局部 coverage.xml/json），"
        f"实际: {_flag_values(tokens, '--cov-report')}"
    )
    assert _flag_values(tokens, "--cov-fail-under") == ["0"], (
        f"{job} 采集阶段必须显式 `--cov-fail-under=0`：pytest-cov 即使不产报告也会继承 "
        f"pyproject 的 fail_under，未显式关闭会使分片覆盖率误判失败；实际: "
        f"{_flag_values(tokens, '--cov-fail-under')}"
    )
    env = step.get("env", {})
    assert env.get("COVERAGE_FILE") == coverage_file, (
        f"{job} 必须使用独立覆盖率片段文件 {coverage_file}，实际: {env.get('COVERAGE_FILE')}"
    )

    upload = _step(steps, "Upload test reports")
    upload_path = str(upload.get("with", {}).get("path", ""))
    assert "coverage.xml" not in upload_path and "coverage.json" not in upload_path, (
        f"{job} 的测试工件不得包含局部覆盖率报告（应由 ci-coverage 统一产出），实际: {upload_path}"
    )

    fragment_upload = _step(steps, "Upload coverage fragment")
    with_ = fragment_upload.get("with", {})
    assert with_.get("path") == coverage_file, (
        f"{job} 覆盖率片段上传路径应与 COVERAGE_FILE 一致，实际: {with_.get('path')}"
    )
    assert with_.get("if-no-files-found") == "error", f"{job} 片段上传须在缺失时失败（避免静默丢数据）"


def _assert_combine_order(tokens: list[str]) -> None:
    joined = " ".join(tokens)
    markers = ("coverage combine fragments", "coverage xml", "coverage json", "coverage report")
    indexes = [joined.find(marker) for marker in markers]
    assert all(index >= 0 for index in indexes), f"缺少 combine/报告命令: {dict(zip(markers, indexes, strict=True))}"
    assert indexes == sorted(indexes), (
        f"combine → xml → json → report 顺序错误: {dict(zip(markers, indexes, strict=True))}"
    )
    assert "--cov-fail-under" not in joined, "阈值必须由 pyproject fail_under 提供，不得在 workflow 覆盖"


def _cov_fail_under_values(workflow: dict[str, Any]) -> list[float]:
    values: list[float] = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if not isinstance(step.get("run"), str):
                continue
            tokens = _tokens(step)
            for index, token in enumerate(tokens):
                if token.startswith("--cov-fail-under="):
                    values.append(float(token.split("=", 1)[1]))
                elif token == "--cov-fail-under" and index + 1 < len(tokens):
                    values.append(float(tokens[index + 1]))
    return values


@pytest.mark.parametrize("job", sorted(COLLECTORS))
def test_collectors_emit_fragments_only(workflow: dict[str, Any], job: str) -> None:
    step_name, coverage_file = COLLECTORS[job]
    _assert_collector(job, _steps(workflow, job), step_name, coverage_file)


def test_unit_job_shards_emit_distinct_artifacts(workflow: dict[str, Any]) -> None:
    """单测分片后片段 / 工件名必须唯一，且分片数与钩子 env 一致（P3-CI-Unit-Suite-Shard-Required）。"""
    job = workflow["jobs"]["ci-checks"]
    shards = job["strategy"]["matrix"]["shard"]
    assert len(shards) >= 2, "单测 job 未按 matrix 分片"
    assert len(set(shards)) == len(shards), f"分片取值重复: {shards}"

    step = _step(job["steps"], "Run Unit Tests")
    env = step.get("env", {})
    assert env.get("UNIT_TEST_SHARD_INDEX") == "${{ matrix.shard }}", "分片下标未接入 tests/unit 分片钩子"
    assert env.get("UNIT_TEST_SHARD_COUNT") == str(len(shards)), "分片总数必须与 matrix 分片数一致"
    assert "${{ matrix.shard }}" in str(env.get("COVERAGE_FILE")), "覆盖率片段名须含 shard，避免 merge-multiple 覆盖"
    assert "${{ matrix.shard }}" in str(step.get("run")), "junit 文件名须含 shard，避免同名覆盖"

    upload = _step(job["steps"], "Upload test reports").get("with", {})
    assert "${{ matrix.shard }}" in str(upload.get("name")), "upload-artifact 名称须唯一（分片并行上传）"
    fragment = _step(job["steps"], "Upload coverage fragment").get("with", {})
    assert "${{ matrix.shard }}" in str(fragment.get("name"))
    assert fragment.get("path") == env.get("COVERAGE_FILE")


def test_gate_combines_then_reports(workflow: dict[str, Any]) -> None:
    tokens = _tokens(_step(_steps(workflow, GATE_JOB), GATE_COMBINE_STEP))
    _assert_combine_order(tokens)


def _expected_fragments(workflow: dict[str, Any]) -> list[str]:
    """采集 job 实际产出的片段名（单源：unit 按 matrix shard 展开 + integration + embedded）。"""
    shards = workflow["jobs"]["ci-checks"]["strategy"]["matrix"]["shard"]
    return [f"unit-{shard}" for shard in shards] + ["integration", "embedded"]


def _assert_fragment_completeness_guard(workflow: dict[str, Any]) -> None:
    """combine 前必须逐个断言预期片段存在，缺任一份 fail-closed（exit 2）。"""
    run = _step(_steps(workflow, GATE_JOB), GATE_COMBINE_STEP)["run"]
    declared = re.search(r'^EXPECTED_FRAGMENTS="([^"]+)"$', run, re.MULTILINE)
    assert declared is not None, "combine 步骤必须声明 EXPECTED_FRAGMENTS 片段清单"
    fragments = declared.group(1).split()
    assert fragments == _expected_fragments(workflow), (
        f"EXPECTED_FRAGMENTS 必须与采集 job 的片段一一对应，实际: {fragments}"
    )
    assert 'if [ ! -f "fragments/.coverage.$name" ]' in run, "必须逐个断言片段文件存在"
    assert "exit 2" in run, "缺口段必须 fail-closed（exit 2），不得继续 combine"
    assert run.index("EXPECTED_FRAGMENTS=") < run.index("coverage combine fragments"), (
        "片段完整性断言必须早于 coverage combine"
    )


def test_gate_combine_step_asserts_all_fragments(workflow: dict[str, Any]) -> None:
    _assert_fragment_completeness_guard(workflow)


def test_gate_combine_step_precedes_all_downstream_consumers(workflow: dict[str, Any]) -> None:
    steps = _steps(workflow, GATE_JOB)
    combine_index = _step_index(steps, GATE_COMBINE_STEP)
    for name in GATE_DOWNSTREAM_STEPS:
        assert _step_index(steps, name) > combine_index, f"`{name}` 必须消费 combine 后的最终报告"


def test_codecov_and_artifact_consume_final_reports(workflow: dict[str, Any]) -> None:
    steps = _steps(workflow, GATE_JOB)
    codecov_with = _step(steps, "Upload coverage to Codecov").get("with", {})
    assert codecov_with.get("files") == "coverage.xml", (
        f"Codecov 消费路径应保持 coverage.xml，实际: {codecov_with.get('files')}"
    )
    artifact_path = _step(steps, "Upload coverage reports").get("with", {}).get("path", "")
    assert "coverage.xml" in artifact_path
    assert "coverage.json" in artifact_path


def test_coverage_steps_are_not_soft_failed(workflow: dict[str, Any]) -> None:
    checked = [(job, step_name) for job, (step_name, _) in COLLECTORS.items()]
    checked.append((GATE_JOB, GATE_COMBINE_STEP))
    checked.extend((GATE_JOB, name) for name in GATE_DOWNSTREAM_STEPS)
    for job, name in checked:
        step = _step(_steps(workflow, job), name)
        assert step.get("continue-on-error") is None, f"覆盖率步骤 `{job}.{name}` 不得以 continue-on-error 放宽门禁"


def test_pyproject_fail_under_is_valid_threshold() -> None:
    """``fail_under`` 允许按阈值策略调整，测试只校验其为合法百分比。

    不冻结具体数值：水位与绝对下限的关系由 test_baseline_watermark_not_below_absolute_floor
    守护，采集端不得用更低的 ``--cov-fail-under`` 覆盖由
    test_workflow_threshold_is_disabled_only_in_collectors 守护。
    """
    fail_under_bp = _fail_under_bp()
    assert 0 < fail_under_bp <= 10000, f"fail_under 基点应落在 (0, 10000]，实际: {fail_under_bp}"


def test_workflow_threshold_is_disabled_only_in_collectors(workflow: dict[str, Any]) -> None:
    for job, (step_name, _) in COLLECTORS.items():
        tokens = _tokens(_step(_steps(workflow, job), step_name))
        assert _flag_values(tokens, "--cov-fail-under") == ["0"], (
            f"{job} 采集阶段必须显式 --cov-fail-under=0，实际: {_flag_values(tokens, '--cov-fail-under')}"
        )
    gate_tokens = _tokens(_step(_steps(workflow, GATE_JOB), GATE_COMBINE_STEP))
    assert _flag_values(gate_tokens, "--cov-fail-under") == [], (
        "ci-coverage 必须依赖 pyproject fail_under，不得在 workflow 覆盖"
    )
    disallowed = [value for value in _cov_fail_under_values(workflow) if value != 0]
    assert not disallowed, f"采集端只允许 0，其余 --cov-fail-under 一律禁止: {disallowed}"


def test_secret_dependent_linux_jobs_share_identical_skip_condition(workflow: dict[str, Any]) -> None:
    conditions = {job: workflow["jobs"][job].get("if") for job in SECRET_LINUX_JOBS}
    assert all(conditions.values()), f"依赖 secrets 的 Linux job 必须显式声明跳过条件: {conditions}"
    assert len(set(conditions.values())) == 1, (
        f"依赖 secrets 的 Linux job 跳过条件必须完全一致（防策略漂移）: {conditions}"
    )
    assert set(conditions.values()) == {SECRET_SKIP_CONDITION}, (
        f"依赖 secrets 的 job 必须显式排除 dependabot / fork PR（平台不注入 secrets）: {conditions}"
    )


def test_secretless_linux_jobs_run_on_fork_and_dependabot(workflow: dict[str, Any]) -> None:
    for job in SECRETLESS_LINUX_JOBS:
        assert job in workflow["jobs"], f"ci_cd.yml 缺少 job: {job}"
        condition = workflow["jobs"][job].get("if")
        assert condition == SECRETLESS_SKIP_CONDITION, (
            f"{job} 不依赖 secrets，只应按变更分类跳过（fork / Dependabot PR 必须执行），实际: {condition}"
        )
        assert "dependabot" not in condition, f"{job} 不得再排除 Dependabot PR: {condition}"
        assert "pull_request" not in condition, f"{job} 不得再按 PR 来源（fork）排除: {condition}"
        assert workflow["jobs"][job]["needs"] == ["lint-fast", "changes"], (
            f"{job} 的前置依赖应保持 [lint-fast, changes]，实际: {workflow['jobs'][job]['needs']}"
        )


# ---- 变异测试：断言上述契约不是纯文本匹配 ----


def test_mutation_secretless_job_renarrowed_to_secret_template_is_detected(workflow: dict[str, Any]) -> None:
    """回归 P1-1：把无 secret 依赖的 job 重新绑回 dependabot / fork 排除条件必须被拦住。"""
    mutated = copy.deepcopy(workflow)
    mutated["jobs"]["ci-checks"]["if"] = SECRET_SKIP_CONDITION
    with pytest.raises(AssertionError, match="只应按变更分类跳过"):
        test_secretless_linux_jobs_run_on_fork_and_dependabot(mutated)


def test_mutation_missing_combine_is_detected(workflow: dict[str, Any]) -> None:
    tokens = _tokens(_step(_steps(workflow, GATE_JOB), GATE_COMBINE_STEP))
    mutated = [token for token in tokens if token != "combine"]
    with pytest.raises(AssertionError, match="缺少 combine/报告命令"):
        _assert_combine_order(mutated)


def test_mutation_wrong_report_order_is_detected(workflow: dict[str, Any]) -> None:
    step = copy.deepcopy(_step(_steps(workflow, GATE_JOB), GATE_COMBINE_STEP))
    step["run"] = "coverage xml\ncoverage json\ncoverage combine fragments\ncoverage report"
    with pytest.raises(AssertionError, match="顺序错误"):
        _assert_combine_order(_tokens(step))


def test_mutation_local_report_in_collector_is_detected(workflow: dict[str, Any]) -> None:
    steps = copy.deepcopy(_steps(workflow, "ci-checks"))
    step = _step(steps, "Run Unit Tests")
    step["run"] = step["run"].replace("--cov-report=", "--cov-report=xml")
    with pytest.raises(AssertionError, match="cov-report"):
        _assert_collector("ci-checks", steps, "Run Unit Tests", COLLECTORS["ci-checks"][1])


def test_mutation_missing_fragment_in_expected_list_is_detected(workflow: dict[str, Any]) -> None:
    mutated = copy.deepcopy(workflow)
    step = _step(_steps(mutated, GATE_JOB), GATE_COMBINE_STEP)
    step["run"] = step["run"].replace(" integration embedded", " integration")
    with pytest.raises(AssertionError, match="EXPECTED_FRAGMENTS"):
        _assert_fragment_completeness_guard(mutated)


def test_mutation_fragment_guard_fail_open_is_detected(workflow: dict[str, Any]) -> None:
    mutated = copy.deepcopy(workflow)
    step = _step(_steps(mutated, GATE_JOB), GATE_COMBINE_STEP)
    step["run"] = step["run"].replace("exit 2", "true")
    with pytest.raises(AssertionError, match="fail-closed"):
        _assert_fragment_completeness_guard(mutated)


def test_mutation_gate_threshold_override_is_detected(workflow: dict[str, Any]) -> None:
    mutated = copy.deepcopy(workflow)
    step = _step(_steps(mutated, GATE_JOB), GATE_COMBINE_STEP)
    step["run"] = step["run"] + "\ncoverage report --cov-fail-under=80\n"
    with pytest.raises(AssertionError, match="不得在 workflow 覆盖"):
        test_workflow_threshold_is_disabled_only_in_collectors(mutated)


def test_mutation_collector_threshold_reintroduced_is_detected(workflow: dict[str, Any]) -> None:
    steps = copy.deepcopy(_steps(workflow, "ci-checks"))
    step = _step(steps, "Run Unit Tests")
    step["run"] = step["run"].replace("--cov-fail-under=0", "--cov-fail-under=85")
    with pytest.raises(AssertionError, match="cov-fail-under"):
        _assert_collector("ci-checks", steps, "Run Unit Tests", COLLECTORS["ci-checks"][1])


# ---- 覆盖率单向棘轮（coverage-baseline.json + guard / writer job） ----


def _assert_guard_static_measure_rename_base(workflow: dict[str, Any]) -> None:
    """push main 的静态实测必须注入改名基准 ``$BEFORE_SHA``（P2-2）。

    PR / merge_group 分支已用 ``RATCHET_GIT_BASE="$BASE"``；push 分支漏注入时，刚合入且尚未被
    自动写回吸收的 ``git mv`` 会让静态检查按空映射回退到 HEAD，从而在主干误红。
    """
    run = _step(_steps(workflow, GUARD_JOB), GUARD_STEP)["run"]
    expected = (
        'RATCHET_GIT_BASE="$BEFORE_SHA" python scripts/check_redlines.py '
        "--dump-snapshot ratchet-static-snapshots/redlines.json",
        'RATCHET_GIT_BASE="$BEFORE_SHA" python scripts/check_redlines.py --kind suppression --check '
        "--dump-snapshot ratchet-static-snapshots/suppressions.json",
        'RATCHET_GIT_BASE="$BEFORE_SHA" python scripts/check_redlines.py --kind complexity --advisory --check '
        "--dump-snapshot ratchet-static-snapshots/complexity.json",
        'RATCHET_GIT_BASE="$BEFORE_SHA" python scripts/scan_weak_assertions.py --path tests/ '
        "--dump-snapshot ratchet-static-snapshots/weak_assertions.json",
    )
    for command in expected:
        assert command in run, f"push main 的静态实测必须带改名基准（P2-2）：缺少 {command!r}"
    assert run.count('RATCHET_GIT_BASE="$BEFORE_SHA"') == len(expected), (
        "push 分支静态实测恰有 4 条命令（全 0 SHA 由脚本自身识别为「未注入」）"
    )


def _assert_ratchet_step_contract(workflow: dict[str, Any]) -> None:
    """``ci-coverage`` 内的棘轮 step 必须紧跟 combine、走 ``--check``、不得软失败。"""
    steps = _steps(workflow, GATE_JOB)
    step = _step(steps, GATE_RATCHET_STEP)
    assert step.get("continue-on-error") is None, "棘轮步骤不得以 continue-on-error 放宽门禁"
    assert _tokens(step) == ["python", "scripts/check_coverage_ratchet.py", "--check"], (
        f"棘轮步骤必须精确调用 --check 模式，实际: {step.get('run')!r}"
    )
    combine_index = _step_index(steps, GATE_COMBINE_STEP)
    ratchet_index = _step_index(steps, GATE_RATCHET_STEP)
    per_file_index = _step_index(steps, GATE_PER_FILE_STEP)
    assert combine_index < ratchet_index < per_file_index, (
        f"步骤顺序必须为 combine → 棘轮 → per-file，实际索引: {combine_index}/{ratchet_index}/{per_file_index}"
    )


def _assert_gate_floors_guard_contract(workflow: dict[str, Any]) -> None:
    """``ci-coverage`` 的逐文件水位 guard 必须与常驻守卫同口径（merge-base + 基准分支 tip）。

    用漂移的主干 tip 当 ``--base`` 会把「分支尚未同步主干」读成「本 PR 放宽」：main 回收
    过渡条目变成「新增条目」、main 抬高水位变成「水位下降」，于是任何滞后于主干的 PR 都会
    假红——固定分支的自动棘轮 PR 每次都会撞上（基线文件本身不受 PR 保护）。
    """
    step = _step(_steps(workflow, GATE_JOB), GATE_FLOORS_STEP)
    run = step.get("run")
    assert isinstance(run, str)
    assert step.get("continue-on-error") is None, "逐文件水位 guard 不得软失败"
    assert step["env"]["RAW_BASE_REF"] == ("${{ github.base_ref || github.event.merge_group.base_ref || 'main' }}"), (
        "guard 必须按 PR / merge_group 的 base ref 解析基准分支（base 非 main 时也要正确）"
    )
    guard_lines = [line for line in run.splitlines() if "scripts/check_per_file_coverage.py --guard" in line]
    assert len(guard_lines) == 3, f"三个事件分支各须一条 --guard 命令，实际: {guard_lines}"
    assert "--base origin/" not in run, (
        "不得以漂移的主干 tip 作 --base：分支未同步主干会被误判为本 PR 放宽，滞后自动 PR 必红"
    )
    pr_lines = [line for line in guard_lines if "--main-tip" in line]
    assert len(pr_lines) == 1, f"PR / merge_group 分支必须带 --main-tip，实际: {guard_lines}"
    pr_line = pr_lines[0]
    # 基准必须来自本 job 前序 `Compute RATCHET_GIT_BASE`（PR/merge_group = merge-base），
    # 单一来源且缺失即 fail-closed；不得在本 step 内重复计算。
    assert 'BASE="${RATCHET_GIT_BASE:?' in run, "PR / merge_group 必须以 RATCHET_GIT_BASE 为 base（缺失即 fail-closed）"
    assert '--base "$BASE" --main-tip "origin/$BASE_REF"' in pr_line, (
        f"PR / merge_group 必须用 merge-base 作 --base 且带 --main-tip，实际: {pr_line!r}"
    )
    assert "git merge-base" not in run, "同一 job 已在前序算好 RATCHET_GIT_BASE，不得在本 step 重复计算 merge-base"
    assert 'git fetch --no-tags origin "$BASE_REF"' in run, "远端 ref 缺失须 fail-closed，不得静默 bootstrap"
    assert '--base "${RATCHET_GIT_BASE:-$ZERO_SHA}"' in run, "push main 必须以事件前提交为基准（新分支回落全 0 SHA）"


def _assert_gate_floors_guard_matches_guard_job(workflow: dict[str, Any]) -> None:
    """同一条 guard 在两处实现必须同口径：都用 merge-base 作 base、都用基准分支 tip 作 main-tip。

    只改一处即可漂移（本次事故的成因），因此把「两处命令形态一致」固化为契约。
    """
    gate_run = _step(_steps(workflow, GATE_JOB), GATE_FLOORS_STEP)["run"]
    guard_run = _step(_steps(workflow, GUARD_JOB), GUARD_STEP)["run"]
    for label, run in (("ci-coverage", gate_run), ("coverage-ratchet-guard", guard_run)):
        assert "--base origin/" not in run, f"{label} 不得把主干 tip 当 --base"
        per_file_lines = [line for line in run.splitlines() if "check_per_file_coverage.py --guard" in line]
        assert per_file_lines, f"{label} 缺少 check_per_file_coverage.py --guard"
        assert any('--main-tip "origin/$BASE_REF"' in line for line in per_file_lines), (
            f"{label} 的逐文件 guard 必须带 --main-tip（PR / merge_group 分支）"
        )


def _assert_guard_job_contract(workflow: dict[str, Any]) -> None:
    """常驻守卫 job：不受 Changes 分类影响、只读权限、完整历史、按事件选基准。"""
    assert GUARD_JOB not in COLLECTORS, "守卫不是覆盖率采集 job"
    job = workflow["jobs"][GUARD_JOB]
    condition = job.get("if")
    assert isinstance(condition, str), "守卫必须显式声明跳过条件（仅排除 tag 推送）"
    assert "github.event_name != 'push'" in condition
    assert "refs/heads/main" in condition
    assert "needs." not in condition, "守卫必须常驻：依赖 changes 分类会让非代码类 PR 绕过门禁"
    assert job.get("continue-on-error") is None, "守卫不得软失败"
    assert job.get("permissions") == {"contents": "read"}, f"守卫权限应为只读，实际: {job.get('permissions')}"

    checkout = _step(job["steps"], "Checkout Code")
    assert checkout.get("with", {}).get("fetch-depth") == 0, "守卫需要完整历史计算 merge-base"

    step = _step(job["steps"], GUARD_STEP)
    run = step.get("run")
    assert isinstance(run, str)
    assert "scripts/check_coverage_ratchet.py --guard" in run
    assert "--base" in run and "--main-tip" in run, (
        "PR / merge_group 必须同时对比 merge-base 与 origin/main（--base / --main-tip）"
    )
    assert '--main-tip "origin/$BASE_REF"' in run, (
        "整体覆盖率 guard 必须以 --main-tip 绑定 origin/$BASE_REF（base 非 main 的 PR 也要正确解析）"
    )
    assert 'git merge-base "origin/$BASE_REF" HEAD' in run
    assert '--base "$BEFORE_SHA"' in run, "push main 必须以事件前的 main 为基准"

    def command_line(needle: str) -> str:
        return next((line for line in run.splitlines() if needle in line), "")

    coverage_line = command_line("check_coverage_ratchet.py --guard")
    assert '--main-tip "origin/$BASE_REF"' in coverage_line, (
        "整体覆盖率 guard 命令自身必须带 --main-tip（不能靠其它命令行兜底）"
    )
    assert "scripts/check_per_file_coverage.py --guard" in run, (
        "逐文件双段水位 guard 必须常驻（只改 coverage-file-floors.json 的 PR 不走 ci-coverage）"
    )
    per_file_line = command_line("check_per_file_coverage.py --guard")
    assert '--main-tip "origin/$BASE_REF"' in per_file_line, (
        "逐文件 guard 必须带 --main-tip：抬升水位时强制 source_tree_sha == HEAD 源码树指纹"
    )
    assert step.get("continue-on-error") is None


def _assert_ci_gate_requires_ratchet(workflow: dict[str, Any]) -> None:
    gate = workflow["jobs"]["ci-gate"]
    assert GUARD_JOB in gate["needs"], "守卫必须进入 ci-gate.needs，否则失败不影响 required check"
    assert UPDATE_JOB not in gate["needs"], "写回 job 不应阻塞合并"
    step = _step(gate["steps"], "Evaluate required jobs")
    assert step["env"]["RATCHET"] == "${{ needs.coverage-ratchet-guard.result }}"
    run = step["run"]
    expected = 'check_required "Coverage Ratchet Guard" "$RATCHET" false'
    assert run.count(expected) == 2, (
        f"代码类 / 非代码类两个分支都必须以 allow_skipped=false 校验守卫，实际出现 {run.count(expected)} 次"
    )


def _assert_update_job_contract(workflow: dict[str, Any]) -> None:
    """写回 job：main-only、可写权限、PAT 非空、消费最终工件、固定分支与串行并发。"""
    job = workflow["jobs"][UPDATE_JOB]
    assert job.get("needs") == [GUARD_JOB, GATE_JOB], "写回必须同时依赖常驻守卫与 ci-coverage（任一失败则不写）"
    condition = job.get("if")
    assert isinstance(condition, str)
    assert "refs/heads/main" in condition, f"写回必须限定 refs/heads/main，实际: {condition}"
    for event in ("push", "workflow_dispatch"):
        assert f"github.event_name == '{event}'" in condition, f"写回触发条件缺少 {event}"
    assert "schedule" not in condition, (
        "本 workflow 无 schedule 触发（定时任务已拆到 nightly-flaky.yml），写回条件不得残留失效的 schedule 分支"
    )
    assert job.get("permissions") == {"contents": "write", "pull-requests": "write"}
    assert job.get("concurrency") == {"group": "coverage-ratchet-update", "cancel-in-progress": False}, (
        f"写回并发组必须串行，实际: {job.get('concurrency')}"
    )

    checkout = _step(job["steps"], "Checkout Code")
    assert checkout.get("with", {}).get("ref") == "main", "写回必须检出 main 而非 detached HEAD"
    assert checkout.get("with", {}).get("fetch-depth") == 0

    pat = _step(job["steps"], "Require PAT_FOR_CI")
    assert pat["env"]["PAT_FOR_CI"] == "${{ secrets.PAT_FOR_CI }}"
    assert "exit 1" in pat["run"], "PAT 为空必须 fail-closed"

    download = _step(job["steps"], "Download coverage report")
    assert download.get("with", {}).get("name") == RATCHET_ARTIFACT
    assert download.get("with", {}).get("path") == "coverage-report"

    snapshots = _step(job["steps"], "Download static ratchet snapshots")
    assert snapshots.get("with", {}).get("name") == "ratchet-static-snapshots"
    assert snapshots.get("with", {}).get("path") == "ratchet-static-snapshots"

    step = _step(job["steps"], UPDATE_STEP)
    run = step["run"]
    assert "coverage-report/coverage.json" in run
    assert "coverage-report/coverage-snapshot-meta.json" in run, "写回必须核验实测快照元数据（新鲜度）"
    assert "scripts/check_coverage_ratchet.py --write" in run
    assert "--coverage-meta" in run, "整体覆盖率写回必须携带快照元数据"
    assert "--expected-tree-sha" in run, "写回必须核验源码树指纹"
    assert "scripts/check_per_file_coverage.py --write-floors" in run, "逐文件双段水位必须接入自动写回"
    assert all("--expected-sha" not in line for line in _code_lines(run)), (
        "写回不得按 commit 判新鲜度（P1-1）：main 合入纯文档 PR 后 commit 前进而源码树不变，"
        "传 --expected-sha 会让整体基线写入、逐文件/静态基线静默跳过（双基线分裂）"
    )
    assert run.count("--expected-tree-sha") >= 5, "5 条根目录写回命令都必须按源码树指纹校验新鲜度"
    assert "for baseline in coverage-baseline.json coverage-file-floors.json" in run, (
        "写前必须同时对齐 origin/main 的覆盖率基线"
    )
    assert 'git show "origin/main:$baseline"' in run, "写前必须对齐 origin/main 的有效水位"
    assert "scripts/check_redlines.py --prune-baseline" in run, "红线冻结基线必须消费静态快照收缩"
    assert "scripts/check_redlines.py --kind suppression --write" in run
    assert "scripts/check_redlines.py --kind complexity --write" in run
    assert step.get("continue-on-error") is None

    tests_step = _step(job["steps"], "Shrink test baselines")
    assert "git checkout -- ." in tests_step["run"], "测试基线 PR 前必须重置工作区（与根目录 PR 隔离）"
    assert "scripts/scan_weak_assertions.py --shrink-baseline" in tests_step["run"]
    assert "scripts/ratchet_common.py --i18n-shrink" in tests_step["run"]
    assert all("--expected-sha" not in line for line in _code_lines(tests_step["run"])), (
        "测试侧收缩同样不得按 commit 判新鲜度（P1-1）"
    )
    assert tests_step["run"].count("--expected-tree-sha") == 2, "两条测试侧写回都必须按源码树指纹校验"
    # 收缩必须对齐最新 origin/main：`git checkout -- .` 只回到 job 起始 checkout 的 HEAD，
    # main 在 job 运行期间前进时，单调收缩会以陈旧基线为起点（P1-2）。
    assert (
        "for baseline in tests/weak_assertion_baseline.json tests/i18n_dead_keys_baseline.json" in tests_step["run"]
    ), "测试侧 2 份基线必须逐个显式对齐 origin/main"
    assert 'git show "origin/main:$baseline" > "$baseline"' in tests_step["run"], (
        "测试基线收缩不得只靠 `git checkout -- .`（回到 job 起始 HEAD 而非最新 origin/main）"
    )

    pr = _step(job["steps"], "Create PR for coverage ratchet baseline")
    assert pr.get("with", {}).get("token") == "${{ secrets.PAT_FOR_CI }}"
    assert pr.get("with", {}).get("base") == "main"
    assert pr.get("with", {}).get("branch") == "chore/coverage-ratchet"
    assert pr.get("with", {}).get("add-paths") == (
        "coverage-baseline.json,coverage-file-floors.json,redlines-baseline.json,"
        "suppressions-baseline.json,complexity-baseline.json"
    ), "writer 必须限定只提交 5 份根目录非代码基线"
    assert pr.get("with", {}).get("delete-branch") is True
    assert pr.get("if") == "steps.update_root.outputs.should_root_pr == 'true'", (
        "无差异时不得执行 create-pull-request（须与测试基线 PR 对称，避免空跑刷新陈旧 bot PR）"
    )

    tests_pr = _step(job["steps"], "Create PR for test baselines shrink")
    assert tests_pr.get("with", {}).get("branch") == "chore/test-baselines-shrink"
    assert tests_pr.get("with", {}).get("add-paths") == (
        "tests/weak_assertion_baseline.json,tests/i18n_dead_keys_baseline.json"
    ), "测试基线 writer 必须限定只提交 2 份测试侧基线"

    # 陈旧 bot PR 必须自动退役：固定分支的增量一旦被 main 吸收（本次重算无差异），
    # 该 PR 会长期停在红灯且不再自动关闭，只能人工处理。
    retire = _step(job["steps"], "Retire superseded auto ratchet PRs")
    assert retire.get("if") == "steps.update_root.outputs.fresh == 'true'", (
        "仅在写回工件新鲜（可判定「主干是否已覆盖该分支」）时才允许退役"
    )
    retire_run = retire["run"]
    assert retire["env"]["GH_TOKEN"] == "${{ github.token }}", (
        "关闭 PR / 删分支只需仓库内写权限，必须用最小权限的 github.token（PAT 仅 create-pull-request 触发 CI 才需要）"
    )
    assert retire["env"]["ROOT_PR"] == "${{ steps.update_root.outputs.should_root_pr }}"
    assert retire["env"]["TESTS_PR"] == "${{ steps.update_tests.outputs.should_tests_pr }}", (
        "两条固定分支的差异标记必须分别来自各自的写回步骤"
    )
    for needle in ("gh pr close", "--delete-branch", '"chore/coverage-ratchet"', '"chore/test-baselines-shrink"'):
        assert needle in retire_run, f"退役 step 缺少 {needle!r}"
    # 缺省必须是「不退役」：删分支不可逆，输出缺失（未知）不得被当作「有差异」。
    for guard in ("${ROOT_PR:-true}", "${TESTS_PR:-true}"):
        assert guard in retire_run, f"退役必须用 {guard}（缺省不退役，避免未知态被当成可删）"
    _assert_retire_covers_all_baselines(retire_run)
    # 只允许退役两条固定分支：多写目标分支即可能误关他人 PR。
    assert retire_run.count('retire "chore/') == 2, "退役目标必须恰为两条固定分支"
    assert _step_index(job["steps"], "Create PR for test baselines shrink") < _step_index(
        job["steps"], "Retire superseded auto ratchet PRs"
    ), "退役必须在两条建 PR 之后（先建后判）"


def _assert_retire_covers_all_baselines(retire_run: str) -> None:
    """退役判据必须覆盖 ``chore/coverage-ratchet`` 承载的 5 份根目录基线。

    该分支的 PR 可能只含静态基线收缩（无覆盖率变化）：漏检任一份，下一次
    ``should_root_pr=false`` 就会把它判成「已被主干覆盖」并 ``gh pr close --delete-branch``。
    """
    # complexity 基线当前 mode=advisory：--advisory 会把「主干落后于分支」降级为 exit 0。
    assert "--advisory" not in retire_run, (
        "complexity 基线 mode=advisory 时 --advisory 会把「主干落后于分支」降级为 exit 0 而误关 PR，"
        "退役判定必须用 --enforce 强制取到真实违规"
    )
    # 判据必须是「主干已覆盖该分支」（以 origin/<branch> 为基准跑同一套 guard），
    # 而不是「本次重算无差异」——后者会在测量回落时误删已挣得的抬升。
    for guard_cmd in (
        'check_coverage_ratchet.py --guard --base "origin/$branch"',
        'check_per_file_coverage.py --guard --base "origin/$branch"',
        'check_redlines.py --guard --base "origin/$branch"',
        'check_redlines.py --kind suppression --guard --base "origin/$branch"',
        'check_redlines.py --kind complexity --enforce --guard --base "origin/$branch"',
        "scan_weak_assertions.py --guard --base tests/weak_assertion_baseline.json",
        'ratchet_common.py --i18n-guard --base "origin/$branch"',
    ):
        assert guard_cmd in retire_run, f"退役判据缺少 {guard_cmd!r}"
    # 任一份基线领先主干都必须保留 PR，因此 5 个退出码必须全部参与合取。
    for variable in ("overall", "per_file", "redlines", "suppressions", "complexity"):
        assert f'[ "${variable}" -eq 0 ]' in retire_run, (
            f"退役判据必须覆盖 {variable}（{variable} 非 0 即代表分支领先主干，须保留 PR）"
        )
    # 判定对象必须是最新 origin/main，而不是 job 起始 HEAD 的工作区（P1-2）。
    assert "for baseline in coverage-baseline.json coverage-file-floors.json redlines-baseline.json" in retire_run, (
        "退役前必须用 origin/main 覆盖 5 份根目录基线（被测对象 = 最新主干）"
    )
    assert 'git show "origin/main:$baseline" > "$baseline"' in retire_run, "退役判定不得基于陈旧 HEAD 的基线"
    assert retire_run.index('git show "origin/main:$baseline"') < retire_run.index('retire "chore/coverage-ratchet"'), (
        "工作区对齐 origin/main 必须早于退役调用（否则仍以陈旧基线判定）"
    )
    assert "covered_by_main" in retire_run, "退役必须以 guard 结果作为「已被主干覆盖」判据"
    assert 'if ! covered_by_main "$branch"; then' in retire_run, (
        "退役放行条件必须是 covered_by_main 的 guard 结果，不得被短路成无条件关闭"
    )
    assert '|| echo "::warning::' in retire_run, "退役失败只许 warning（housekeeping 不得让写回 run 转红）"


def _assert_update_job_step_order(workflow: dict[str, Any]) -> None:
    """写回必须「更新根目录基线 → 根目录 PR → 重置工作区收缩测试基线 → 测试基线 PR」。

    ``Shrink test baselines`` 以 ``git checkout -- .`` 重置工作区（隔离两份 PR），
    若它排在根目录 PR 之前，Step A 的写回成果会被清空、根目录基线 PR 永不产生。
    """
    steps = _steps(workflow, UPDATE_JOB)
    order = (
        UPDATE_STEP,
        "Create PR for coverage ratchet baseline",
        "Shrink test baselines",
        "Create PR for test baselines shrink",
    )
    indexes = [_step_index(steps, name) for name in order]
    assert indexes == sorted(indexes), (
        f"写回步骤顺序错误（根目录 PR 必须先于工作区重置），期望 {order}，实际索引: {indexes}"
    )
    reset_index = _step_index(steps, "Shrink test baselines")
    root_pr_index = _step_index(steps, "Create PR for coverage ratchet baseline")
    assert root_pr_index < reset_index, "`git checkout -- .` 不得早于根目录基线 PR，否则清空待提交的根目录基线"


def _logical_python_commands(run: str) -> list[list[str]]:
    """抽出 shell 脚本中的 ``python scripts/...`` 调用 argv（合并 ``\\`` 续行）。"""
    merged: list[str] = []
    buffer = ""
    for raw in run.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.endswith("\\"):
            buffer += line[:-1] + " "
            continue
        merged.append(buffer + line)
        buffer = ""
    if buffer:
        merged.append(buffer)
    commands: list[list[str]] = []
    for line in merged:
        tokens = shlex.split(line, comments=True)
        if len(tokens) >= 2 and tokens[0] == "python" and tokens[1].startswith("scripts/"):
            commands.append(tokens[1:])
    return commands


def _assert_update_commands_are_parseable(workflow: dict[str, Any]) -> None:
    """写回 job 的每条棘轮命令都必须能被对应脚本的 parser 解析（防 CLAUDE.md 式参数形态漂移）。

    ``--shrink-baseline`` 曾是必填取值，CI 却以空格分隔的 flag 形态传入（argparse exit 2），
    导致整个写回 job 永久失败；此契约把「工作流命令 ↔ 脚本 CLI」绑定为可验证断言。
    """
    from scripts import check_redlines, ratchet_common, scan_weak_assertions

    parsers = {
        "scripts/check_redlines.py": check_redlines._build_parser,
        "scripts/scan_weak_assertions.py": scan_weak_assertions.build_parser,
        "scripts/ratchet_common.py": ratchet_common.build_parser,
    }
    checked: dict[str, int] = {}
    for step in _steps(workflow, UPDATE_JOB):
        run = step.get("run")
        if not isinstance(run, str):
            continue
        for argv in _logical_python_commands(run):
            script = argv[0]
            if script not in parsers:
                continue
            parsers[script]().parse_args(argv[1:])  # SystemExit 即为失败
            checked[script] = checked.get(script, 0) + 1
    for script in parsers:
        assert checked.get(script, 0) >= 1, f"写回 job 未调用 {script}（或调用形态无法解析）"


def test_gate_runs_ratchet_after_combine(workflow: dict[str, Any]) -> None:
    _assert_ratchet_step_contract(workflow)


def test_gate_per_file_floors_guard_uses_merge_base(workflow: dict[str, Any]) -> None:
    _assert_gate_floors_guard_contract(workflow)


def test_gate_and_guard_job_share_floors_base_semantics(workflow: dict[str, Any]) -> None:
    _assert_gate_floors_guard_matches_guard_job(workflow)


def test_ratchet_guard_job_is_always_on(workflow: dict[str, Any]) -> None:
    _assert_guard_job_contract(workflow)


def test_guard_push_static_measure_uses_event_before_sha(workflow: dict[str, Any]) -> None:
    _assert_guard_static_measure_rename_base(workflow)


def test_mutation_push_static_measure_without_rename_base_is_detected(workflow: dict[str, Any]) -> None:
    mutated = copy.deepcopy(workflow)
    step = _step(mutated["jobs"][GUARD_JOB]["steps"], GUARD_STEP)
    step["run"] = step["run"].replace(
        'RATCHET_GIT_BASE="$BEFORE_SHA" python scripts/scan_weak_assertions.py',
        "python scripts/scan_weak_assertions.py",
    )
    with pytest.raises(AssertionError, match="改名基准"):
        _assert_guard_static_measure_rename_base(mutated)


def test_ci_gate_requires_ratchet_guard_without_skip(workflow: dict[str, Any]) -> None:
    _assert_ci_gate_requires_ratchet(workflow)


def test_ratchet_update_job_contract(workflow: dict[str, Any]) -> None:
    _assert_update_job_contract(workflow)


def test_ratchet_update_job_step_order(workflow: dict[str, Any]) -> None:
    _assert_update_job_step_order(workflow)


def test_ratchet_update_commands_are_parseable(workflow: dict[str, Any]) -> None:
    _assert_update_commands_are_parseable(workflow)


def test_baseline_file_matches_schema_contract() -> None:
    data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    # 余量只降不升（D9），允许被合法下调，故只锁 schema 上界而不冻结当前值。
    assert 0 <= data["noise_margin_bp"] <= coverage_ratchet.MAX_NOISE_MARGIN_BP
    assert set(data["last_observed"]) == {"measured_bp", "denominator", "fragments"}
    # 水位数值不在此冻结：棘轮每次抬升都会改写 overall_bp / watermark_bp 并追加
    # history（如 #2799：8500 → 9231），冻结字面量会让每次抬升后全仓单测变红。
    # 这里只锁结构契约与自洽性；数值演化由 scripts/check_coverage_ratchet.py --guard 判定。
    overall_bp = data["overall_bp"]
    watermark_bp = data["watermark_bp"]
    assert type(overall_bp) is int and 0 <= overall_bp <= 10000
    assert type(watermark_bp) is int and overall_bp <= watermark_bp <= 10000
    history = data["history"]
    assert isinstance(history, list)
    if history:
        assert history[-1]["to_bp"] == overall_bp, "history 末条落点必须等于当前 overall 水位"
    else:
        # bootstrap（无 history）不保证恰好落在绝对下限，只要求不低于它。
        assert overall_bp >= _fail_under_bp(), "无 history 时基线不得低于 fail_under 绝对下限"


def test_baseline_watermark_not_below_absolute_floor() -> None:
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    pyproject = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    fail_under = pyproject["tool"]["coverage"]["report"]["fail_under"]
    assert max(baseline["overall_bp"], baseline["watermark_bp"]) >= round(fail_under * 100), (
        "棘轮水位不得低于 fail_under 绝对下限"
    )


@pytest.mark.parametrize("path", ["coverage-baseline.json", "coverage-file-floors.json", ".pre-commit-config.yaml"])
def test_quality_gate_files_are_code_owned(path: str) -> None:
    """自洽可伪造的基线 / 钩子配置必须登记 CODEOWNERS owner（机器守卫之外的唯一兜底）。"""
    entries: dict[str, list[str]] = {}
    for line in CODEOWNERS_PATH.read_text(encoding="utf-8").splitlines():
        tokens = line.split()
        if not tokens or tokens[0].startswith("#"):
            continue
        entries[tokens[0]] = tokens[1:]
    owners = entries.get(path, [])
    assert owners and all(owner.startswith("@") for owner in owners), (
        f"CODEOWNERS 未覆盖 {path}（手改须经 owner 评审），实际: {owners}"
    )


def test_baseline_file_is_not_classified_as_code() -> None:
    """基线文件必须保持非代码类：否则棘轮 PR 会自跑新测量并被自身新基线判红。"""
    from scripts.classify_changed_paths import CODE_PATTERNS, classify

    assert "*.json" not in CODE_PATTERNS
    root_baselines = (
        "coverage-baseline.json",
        "coverage-file-floors.json",
        "redlines-baseline.json",
        "suppressions-baseline.json",
        "complexity-baseline.json",
    )
    for path in root_baselines:
        assert classify([path]) is False, f"{path} 必须保持非代码类（否则自动 PR 自触发重测）"
    # tests/ 下基线命中 `tests/**` 代码模式，故必须走独立固定分支 PR（避免自触发）；
    # 该分支隔离由 add-paths 与 branch 断言（见 _assert_update_job_contract）兜底。
    for path in ("tests/weak_assertion_baseline.json", "tests/i18n_dead_keys_baseline.json"):
        assert classify([path]) is True, f"{path} 应按测试侧代码变更处理，走独立 PR 通道"


def test_pyproject_precision_matches_ratchet_precision() -> None:
    pyproject = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    report = pyproject["tool"]["coverage"]["report"]
    assert report["precision"] == 2, "precision 必须为 2，否则 round(total, 0) 会把未达 fail_under 的覆盖率判为通过"


def test_mutation_ratchet_before_combine_is_detected(workflow: dict[str, Any]) -> None:
    mutated = copy.deepcopy(workflow)
    steps = mutated["jobs"][GATE_JOB]["steps"]
    ratchet = next(step for step in steps if step.get("name") == GATE_RATCHET_STEP)
    steps.remove(ratchet)
    steps.insert(0, ratchet)
    with pytest.raises(AssertionError, match="combine → 棘轮 → per-file"):
        _assert_ratchet_step_contract(mutated)


def test_mutation_guard_main_tip_removed_is_detected(workflow: dict[str, Any]) -> None:
    mutated = copy.deepcopy(workflow)
    step = _step(mutated["jobs"][GUARD_JOB]["steps"], GUARD_STEP)
    step["run"] = step["run"].replace(
        'check_coverage_ratchet.py --guard --base "$BASE" --main-tip "origin/$BASE_REF"',
        'check_coverage_ratchet.py --guard --base "$BASE"',
    )
    with pytest.raises(AssertionError, match="main-tip"):
        _assert_guard_job_contract(mutated)


def test_mutation_gate_allows_skipped_guard_is_detected(workflow: dict[str, Any]) -> None:
    mutated = copy.deepcopy(workflow)
    step = _step(mutated["jobs"]["ci-gate"]["steps"], "Evaluate required jobs")
    step["run"] = step["run"].replace('"$RATCHET" false', '"$RATCHET" true')
    with pytest.raises(AssertionError, match="RATCHET"):
        _assert_ci_gate_requires_ratchet(mutated)


def test_mutation_per_file_guard_main_tip_removed_is_detected(workflow: dict[str, Any]) -> None:
    """逐文件 guard 去掉 --main-tip 即失去新鲜度硬校验（陈旧自动 PR 可直接合入），必须被拦。"""
    mutated = copy.deepcopy(workflow)
    step = _step(mutated["jobs"][GUARD_JOB]["steps"], GUARD_STEP)
    step["run"] = step["run"].replace(
        'check_per_file_coverage.py --guard --base "$BASE" --main-tip "origin/$BASE_REF"',
        'check_per_file_coverage.py --guard --base "$BASE"',
    )
    with pytest.raises(AssertionError, match="逐文件 guard"):
        _assert_guard_job_contract(mutated)


def test_mutation_update_without_per_file_write_is_detected(workflow: dict[str, Any]) -> None:
    """写回 job 丢掉 --write-floors 即逐文件水位永不自动抬升，必须被拦。"""
    mutated = copy.deepcopy(workflow)
    step = _step(mutated["jobs"][UPDATE_JOB]["steps"], UPDATE_STEP)
    step["run"] = step["run"].replace("scripts/check_per_file_coverage.py --write-floors", "true")
    with pytest.raises(AssertionError, match="write-floors"):
        _assert_update_job_contract(mutated)


def test_mutation_update_job_not_main_only_is_detected(workflow: dict[str, Any]) -> None:
    mutated = copy.deepcopy(workflow)
    mutated["jobs"][UPDATE_JOB]["if"] = "github.event_name == 'pull_request'"
    with pytest.raises(AssertionError, match="refs/heads/main"):
        _assert_update_job_contract(mutated)


def test_mutation_shrink_before_root_pr_is_detected(workflow: dict[str, Any]) -> None:
    """`git checkout -- .` 若排到根目录基线 PR 之前，会清空 Step A 写回成果（根目录 PR 永不产生）。"""
    mutated = copy.deepcopy(workflow)
    steps = mutated["jobs"][UPDATE_JOB]["steps"]
    shrink = next(step for step in steps if step.get("name") == "Shrink test baselines")
    steps.remove(shrink)
    root_pr_index = _step_index(steps, "Create PR for coverage ratchet baseline")
    steps.insert(root_pr_index, shrink)
    with pytest.raises(AssertionError, match="顺序|清空"):
        _assert_update_job_step_order(mutated)


def test_mutation_gate_floors_guard_tip_as_base_is_detected(workflow: dict[str, Any]) -> None:
    """把 `--base` 换回漂移的主干 tip，即恢复「滞后自动 PR 假红」缺陷，必须被拦。"""
    mutated = copy.deepcopy(workflow)
    step = _step(mutated["jobs"][GATE_JOB]["steps"], GATE_FLOORS_STEP)
    step["run"] = step["run"].replace('--base "$BASE" --main-tip "origin/$BASE_REF"', "--base origin/main")
    with pytest.raises(AssertionError, match="漂移的主干 tip"):
        _assert_gate_floors_guard_contract(mutated)


def test_mutation_gate_floors_guard_base_recomputed_is_detected(workflow: dict[str, Any]) -> None:
    """在 step 内重复计算 merge-base（绕过 RATCHET_GIT_BASE）会让两处基准口径重新漂移，必须被拦。"""
    mutated = copy.deepcopy(workflow)
    step = _step(mutated["jobs"][GATE_JOB]["steps"], GATE_FLOORS_STEP)
    step["run"] = step["run"].replace(
        'BASE="${RATCHET_GIT_BASE:?RATCHET_GIT_BASE 未由 Compute RATCHET_GIT_BASE 注入}"',
        'BASE="$(git merge-base "origin/$BASE_REF" HEAD)"',
    )
    with pytest.raises(AssertionError, match="RATCHET_GIT_BASE"):
        _assert_gate_floors_guard_contract(mutated)


def test_mutation_superseded_pr_retire_removed_is_detected(workflow: dict[str, Any]) -> None:
    """删掉退役 step 即回到「陈旧 bot PR 持续红、只能人工关闭」，必须被拦。"""
    mutated = copy.deepcopy(workflow)
    steps = mutated["jobs"][UPDATE_JOB]["steps"]
    steps[:] = [step for step in steps if step.get("name") != "Retire superseded auto ratchet PRs"]
    with pytest.raises(AssertionError, match="Retire superseded auto ratchet PRs"):
        _assert_update_job_contract(mutated)


def test_mutation_retire_without_dominance_check_is_detected(workflow: dict[str, Any]) -> None:
    """退役不再以 guard 判定「主干已覆盖」，就会误删仍领先主干的抬升 PR，必须被拦。"""
    mutated = copy.deepcopy(workflow)
    step = _step(mutated["jobs"][UPDATE_JOB]["steps"], "Retire superseded auto ratchet PRs")
    step["run"] = step["run"].replace('if ! covered_by_main "$branch"; then', "if false; then")
    with pytest.raises(AssertionError, match="covered_by_main"):
        _assert_update_job_contract(mutated)


def test_mutation_retire_complexity_advisory_is_detected(workflow: dict[str, Any]) -> None:
    """complexity guard 退回 --advisory（基线 mode=advisory）即把「主干落后」读成 0，会误关有效 PR。"""
    mutated = copy.deepcopy(workflow)
    step = _step(mutated["jobs"][UPDATE_JOB]["steps"], "Retire superseded auto ratchet PRs")
    step["run"] = step["run"].replace("--kind complexity --enforce --guard", "--kind complexity --advisory --guard")
    with pytest.raises(AssertionError, match="advisory"):
        _assert_update_job_contract(mutated)


def test_mutation_retire_drops_static_baseline_guard_is_detected(workflow: dict[str, Any]) -> None:
    """退役判据少校验任一份静态基线，仅含该基线收缩的有效 PR 会被误关。"""
    mutated = copy.deepcopy(workflow)
    step = _step(mutated["jobs"][UPDATE_JOB]["steps"], "Retire superseded auto ratchet PRs")
    step["run"] = step["run"].replace("--kind suppression --guard", "--kind suppression --check")
    with pytest.raises(AssertionError, match="suppression"):
        _assert_update_job_contract(mutated)


def test_mutation_retire_stale_workspace_baseline_is_detected(workflow: dict[str, Any]) -> None:
    """退役判定不再对齐 origin/main，即回到「以 job 起始 HEAD 的陈旧基线做不可逆判定」。"""
    mutated = copy.deepcopy(workflow)
    step = _step(mutated["jobs"][UPDATE_JOB]["steps"], "Retire superseded auto ratchet PRs")
    step["run"] = step["run"].replace('git show "origin/main:$baseline" > "$baseline"', "true")
    with pytest.raises(AssertionError, match="陈旧"):
        _assert_update_job_contract(mutated)


def test_mutation_root_pr_without_condition_is_detected(workflow: dict[str, Any]) -> None:
    """根目录基线 PR 去掉 should_root_pr 条件即回到「无差异也空跑 create-pull-request」。"""
    mutated = copy.deepcopy(workflow)
    step = _step(mutated["jobs"][UPDATE_JOB]["steps"], "Create PR for coverage ratchet baseline")
    del step["if"]
    with pytest.raises(AssertionError, match="should_root_pr"):
        _assert_update_job_contract(mutated)
