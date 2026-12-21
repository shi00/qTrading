"""``sidecar.yml`` 的 Rust 覆盖率棘轮接线契约（配置驱动，替代 #2840 的三处硬编码）。

守护目标：
- workflow 内**不再出现**任何 ``--fail-under-lines <数字>`` 硬编码；阈值单源于根目录
  ``rust-coverage-baseline.json``，由 ``check_rust_coverage_ratchet.py --check`` 判定；
- ``lint-test``（Linux 腿）真实执行 ``--check``，PR 事件另执行
  ``--guard --base "$(git merge-base origin/main HEAD)"``（基准必须是本分支 merge-base，
  直接用 ``origin/main`` 会把「分支尚未同步主干」误判为降档）且 checkout 为全量历史；
- ``update-rust-coverage-ratchet`` job 存在且 main-only、``needs: lint-test``、写权限收敛、
  ``PAT_FOR_CI`` 缺失即 fail-closed、下载 lcov 工件、``--write`` 回写、bot PR 的 ``add-paths``
  仅基线文件；
- ``rust-coverage-lcov`` 工件上传保留（``--write`` 的输入）；
- 配置保持非代码类（不得加入 ``CODE_PATTERNS``），否则抬档 PR 会自触发重型 CI。

全部为静态断言；``_violations`` 同时用于真实文件的空违规与逐项负向用例，避免只测
「仓库恰好合规」这一侧。
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import check_rust_coverage_ratchet as ratchet
from scripts import classify_changed_paths

pytestmark = [pytest.mark.unit, pytest.mark.meta]

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "sidecar.yml"
BASELINE_PATH = REPO_ROOT / ratchet.BASELINE_NAME

LINT_JOB = "lint-test"
RATCHET_JOB = "update-rust-coverage-ratchet"
LLVM_COV_STEP = "cargo llvm-cov (unit tests coverage, Linux only, lcov output)"
CHECK_STEP = "Check Rust coverage ratchet (Linux only)"
GUARD_STEP = "Guard Rust coverage ratchet baseline (PR only)"
UPLOAD_STEP = "Upload coverage report (Linux only)"
WRITE_STEP = "Update baseline from measured coverage"
PAT_STEP = "Require PAT_FOR_CI"
DOWNLOAD_STEP = "Download coverage lcov"
CREATE_PR_STEP = "Create PR for rust coverage ratchet baseline"

_HARDCODED_THRESHOLD_RE = re.compile(r"--fail-under-lines\s+\d+")
# `--base origin/main`（漂移的主干 tip）反模式；`--base "$(git merge-base origin/main HEAD)"` 不匹配。
_BARE_TIP_BASE_RE = re.compile(r"--base\s+origin/main")
_SHA_RE = re.compile(r"[0-9a-f]{40}")


@pytest.fixture(scope="module")
def workflow_text() -> str:
    return WORKFLOW_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def workflow(workflow_text: str) -> dict[str, Any]:
    return yaml.safe_load(workflow_text)


def _steps(workflow: dict[str, Any], job_name: str) -> list[dict[str, Any]]:
    jobs = workflow["jobs"]
    assert job_name in jobs, f"sidecar.yml 缺少 job {job_name}"
    return jobs[job_name]["steps"]


def _step(workflow: dict[str, Any], job_name: str, step_name: str) -> dict[str, Any]:
    found = [step for step in _steps(workflow, job_name) if step.get("name") == step_name]
    assert len(found) == 1, f"{job_name} 中应恰好有一个步骤 {step_name}，实际 {len(found)}"
    return found[0]


def _wiring_violations(workflow: dict[str, Any], text: str) -> list[str]:
    """返回契约违例（空列表 = 合规）；负向用例直接对它断言非空。"""
    problems: list[str] = []
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return ["sidecar.yml 缺少 jobs 块"]

    # 原文与解析后的结构一起扫描：负向用例在内存结构里注入硬编码也必须被捕获。
    scanned = text + "\n" + yaml.safe_dump(workflow, allow_unicode=True)
    if _HARDCODED_THRESHOLD_RE.search(scanned):
        problems.append("workflow 仍硬编码 --fail-under-lines <数字>（阈值必须只来自基线配置）")

    if LINT_JOB not in jobs:
        problems.append("缺少 lint-test job")
    else:
        lint_steps = _steps(workflow, LINT_JOB)
        names = [step.get("name") for step in lint_steps]
        for required in (LLVM_COV_STEP, CHECK_STEP, GUARD_STEP, UPLOAD_STEP):
            if required not in names:
                problems.append(f"lint-test 缺少步骤 {required}")
        if LLVM_COV_STEP in names:
            run = _step(workflow, LINT_JOB, LLVM_COV_STEP).get("run", "")
            if "--lcov" not in run or "lcov.info" not in run:
                problems.append("cargo llvm-cov 步骤未生成 lcov.info")
        if CHECK_STEP in names:
            step = _step(workflow, LINT_JOB, CHECK_STEP)
            run = step.get("run", "")
            if "check_rust_coverage_ratchet.py --check" not in run or "--lcov" not in run:
                problems.append("--check 步骤未调用棘轮脚本或未传 --lcov")
            if "--check-source-completeness" not in run:
                problems.append("--check 步骤缺少 --check-source-completeness（防 lcov 漏采截断）")
            if "RATCHET_GIT_BASE" not in run:
                problems.append("--check 步骤未注入 RATCHET_GIT_BASE（改名继承基准）")
            if "matrix.os == 'linux'" not in str(step.get("if", "")):
                problems.append("--check 必须限定在 Linux 腿执行")
        if GUARD_STEP in names:
            step = _step(workflow, LINT_JOB, GUARD_STEP)
            run = step.get("run", "")
            if "check_rust_coverage_ratchet.py --guard" not in run:
                problems.append("--guard 步骤未调用棘轮脚本")
            # 基准必须是本分支 merge-base：用漂移的 origin/main 当 --base 会把「分支尚未同步
            # 主干」误判为「本 PR 降档」，使任何滞后于主干的 PR（尤其自动棘轮 PR）假红。
            if _BARE_TIP_BASE_RE.search(run):
                problems.append("--guard 不得把 origin/main 直接当 --base（须用 merge-base，否则滞后 PR 假红）")
            if "git merge-base origin/main HEAD" not in run:
                problems.append("--guard 的 --base 必须取自 git merge-base origin/main HEAD")
            if "origin main" not in run:
                problems.append("--guard 步骤缺少 git fetch origin main（浅克隆下无基线）")
            if "pull_request" not in str(step.get("if", "")):
                problems.append("--guard 必须在 pull_request 事件执行")
        if UPLOAD_STEP in names:
            upload = _step(workflow, LINT_JOB, UPLOAD_STEP)
            with_block = upload.get("with", {})
            if with_block.get("name") != "rust-coverage-lcov":
                problems.append("覆盖率工件名必须保持 rust-coverage-lcov（--write 依赖它）")
            upload_paths = str(with_block.get("path", ""))
            if "lcov.info" not in upload_paths:
                problems.append("覆盖率工件路径必须包含 lcov.info")
            if "rust-snapshot-meta.json" not in upload_paths:
                problems.append("覆盖率工件必须同传 rust-snapshot-meta.json（写回新鲜度核验）")
            retention = with_block.get("retention-days")
            if not isinstance(retention, int) or retention > 7:
                problems.append("覆盖率工件 retention-days 不得超过 7 天")
            if with_block.get("if-no-files-found") != "error":
                problems.append("覆盖率工件缺失必须使上传失败")
        # 守卫读 origin/main 需要完整历史。
        checkout = [step for step in lint_steps if str(step.get("uses", "")).startswith("actions/checkout@")]
        if not checkout or checkout[0].get("with", {}).get("fetch-depth") != 0:
            problems.append("lint-test 的 checkout 必须 fetch-depth: 0（守卫读取 origin/main 基线）")

    if RATCHET_JOB not in jobs:
        problems.append("缺少 update-rust-coverage-ratchet job（自动抬档）")
        return problems

    job = jobs[RATCHET_JOB]
    needs = job.get("needs")
    if needs not in (LINT_JOB, [LINT_JOB]):
        problems.append("自动抬档 job 必须 needs lint-test")
    job_if = str(job.get("if", ""))
    for token in ("refs/heads/main", "github.event_name == 'push'", "github.event_name == 'workflow_dispatch'"):
        if token not in job_if:
            problems.append(f"自动抬档 job 必须 main-only（缺少 {token}）")
    permissions = job.get("permissions") or {}
    if permissions.get("contents") != "write" or permissions.get("pull-requests") != "write":
        problems.append("自动抬档 job 必须声明 contents: write 与 pull-requests: write")
    concurrency = job.get("concurrency") or {}
    if not concurrency.get("group"):
        problems.append("自动抬档 job 缺少固定 concurrency group")
    if concurrency.get("cancel-in-progress") is not False:
        problems.append("自动抬档 job 必须 cancel-in-progress: false（串行写回）")

    names = [step.get("name") for step in job.get("steps", [])]
    for required in (PAT_STEP, DOWNLOAD_STEP, WRITE_STEP, CREATE_PR_STEP):
        if required not in names:
            problems.append(f"自动抬档 job 缺少步骤 {required}")
    if PAT_STEP in names:
        pat = _step(workflow, RATCHET_JOB, PAT_STEP)
        run = pat.get("run", "")
        if '-z "$PAT_FOR_CI"' not in run or "exit 1" not in run:
            problems.append("PAT_FOR_CI 为空时未 fail-closed")
        if "PAT_FOR_CI" not in str(pat.get("env", {})):
            problems.append("PAT 检查步骤未读取 secrets.PAT_FOR_CI")
    if DOWNLOAD_STEP in names:
        download = _step(workflow, RATCHET_JOB, DOWNLOAD_STEP)
        if download.get("with", {}).get("name") != "rust-coverage-lcov":
            problems.append("自动抬档 job 未下载 rust-coverage-lcov 工件")
        if download.get("with", {}).get("path") != "lcov-artifact":
            problems.append("自动抬档 job 的工件下载路径必须为 lcov-artifact")
    if WRITE_STEP in names:
        run = _step(workflow, RATCHET_JOB, WRITE_STEP).get("run", "")
        if "check_rust_coverage_ratchet.py --write" not in run:
            problems.append("自动抬档 job 未调用 --write")
        if "rust-coverage-baseline.json" not in run:
            problems.append("--write 未对齐 origin/main 的基线文件")
        if "--coverage-meta" not in run or "rust-snapshot-meta.json" not in run:
            problems.append("--write 缺少 --coverage-meta（写回新鲜度核验）")
        if "--expected-tree-sha" not in run:
            problems.append("--write 缺少 --expected-tree-sha（源码树新鲜度）")
    if CREATE_PR_STEP in names:
        create = _step(workflow, RATCHET_JOB, CREATE_PR_STEP)
        uses = str(create.get("uses", ""))
        if not uses.startswith("peter-evans/create-pull-request@"):
            problems.append("bot PR 步骤未使用 create-pull-request")
        elif not _SHA_RE.fullmatch(uses.rsplit("@", 1)[1]):
            problems.append("create-pull-request 未 pin 到 40 位 SHA")
        with_block = create.get("with", {})
        if with_block.get("add-paths") != ratchet.BASELINE_NAME:
            problems.append("bot PR 的 add-paths 必须仅含基线配置文件")
        if with_block.get("branch") != "chore/rust-coverage-ratchet":
            problems.append("bot PR 分支必须为 chore/rust-coverage-ratchet")
        if with_block.get("title") != "chore(ci): raise rust coverage ratchet baseline":
            problems.append("bot PR 标题漂移")
        if with_block.get("base") != "main":
            problems.append("bot PR 必须以 main 为 base")
    return problems


def test_sidecar_workflow_meets_rust_coverage_ratchet_contract(workflow: dict[str, Any], workflow_text: str) -> None:
    assert _wiring_violations(workflow, workflow_text) == []


def test_no_hardcoded_fail_under_lines_anywhere(workflow_text: str) -> None:
    assert _HARDCODED_THRESHOLD_RE.findall(workflow_text) == []


def test_baseline_config_is_valid_and_non_code() -> None:
    """配置单源：schema 合法、水位不低于绝对下限、不属于代码类路径。

    不在此重复声明期望阈值（如 78）：门槛只由配置文件与脚本派生，避免三处硬编码漂移。
    """
    data = ratchet.validate_baseline(json.loads(BASELINE_PATH.read_text(encoding="utf-8")))
    assert ratchet.effective_bp(data) >= ratchet.ABSOLUTE_MIN_LINE_BP
    assert len(data["history"]) >= 1, "基线必须保留抬升审计历史"
    # 不得把基线文件加入 CODE_PATTERNS：抬档 PR 若被判代码类会自触发一次新测量。
    assert classify_changed_paths.is_code_path(ratchet.BASELINE_NAME) is False


def test_print_threshold_derives_from_the_same_config(capsys: pytest.CaptureFixture[str]) -> None:
    data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    assert ratchet.run_print_threshold(BASELINE_PATH) == 0
    printed = capsys.readouterr().out.strip()
    assert printed != ""
    assert printed == ratchet.format_threshold(ratchet.effective_bp(data))


# ---- 负向用例：每一项改动都必须被 `_violations` 捕获 ----


def _mutated(workflow: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(workflow)


def test_violations_detects_hardcoded_threshold(workflow: dict[str, Any], workflow_text: str) -> None:
    broken = _mutated(workflow)
    cov = _step(broken, LINT_JOB, LLVM_COV_STEP)
    cov["run"] = cov["run"] + " --fail-under-lines 75"
    assert _wiring_violations(broken, workflow_text)


def test_violations_detects_missing_guard_step(workflow: dict[str, Any], workflow_text: str) -> None:
    broken = _mutated(workflow)
    broken["jobs"][LINT_JOB]["steps"] = [step for step in _steps(broken, LINT_JOB) if step.get("name") != GUARD_STEP]
    assert any(GUARD_STEP in item for item in _wiring_violations(broken, workflow_text))


def test_violations_detects_bare_tip_as_guard_base(workflow: dict[str, Any], workflow_text: str) -> None:
    """把 `--base` 换回漂移的 origin/main，即恢复「滞后 PR 假红」缺陷，必须被拦。"""
    broken = _mutated(workflow)
    step = _step(broken, LINT_JOB, GUARD_STEP)
    step["run"] = step["run"].replace('--base "$(git merge-base origin/main HEAD)"', "--base origin/main")
    assert any("merge-base" in item for item in _wiring_violations(broken, workflow_text))


def test_violations_detects_non_main_only_ratchet_job(workflow: dict[str, Any], workflow_text: str) -> None:
    broken = _mutated(workflow)
    broken["jobs"][RATCHET_JOB]["if"] = "github.event_name == 'pull_request'"
    assert any("main-only" in item for item in _wiring_violations(broken, workflow_text))


def test_violations_detects_extra_add_paths(workflow: dict[str, Any], workflow_text: str) -> None:
    broken = _mutated(workflow)
    _step(broken, RATCHET_JOB, CREATE_PR_STEP)["with"]["add-paths"] = "rust-coverage-baseline.json, lcov.info"
    assert any("add-paths" in item for item in _wiring_violations(broken, workflow_text))


def test_violations_detects_missing_artifact_upload(workflow: dict[str, Any], workflow_text: str) -> None:
    broken = _mutated(workflow)
    broken["jobs"][LINT_JOB]["steps"] = [step for step in _steps(broken, LINT_JOB) if step.get("name") != UPLOAD_STEP]
    assert any(UPLOAD_STEP in item for item in _wiring_violations(broken, workflow_text))


def test_violations_detects_pat_fail_open(workflow: dict[str, Any], workflow_text: str) -> None:
    broken = _mutated(workflow)
    _step(broken, RATCHET_JOB, PAT_STEP)["run"] = 'echo "skip pat check"'
    assert any("fail-closed" in item for item in _wiring_violations(broken, workflow_text))


def test_violations_detects_missing_write_step(workflow: dict[str, Any], workflow_text: str) -> None:
    broken = _mutated(workflow)
    broken["jobs"][RATCHET_JOB]["steps"] = [
        step for step in _steps(broken, RATCHET_JOB) if step.get("name") != WRITE_STEP
    ]
    assert any(WRITE_STEP in item for item in _wiring_violations(broken, workflow_text))
