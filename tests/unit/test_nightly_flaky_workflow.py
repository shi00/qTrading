"""P0-2：nightly flaky 检测必须脱离主 CI（`schedule` 与 PR 门禁解耦）。

背景（检视 CICID P0-2）：``ci_cd.yml`` 顶层曾持有 ``schedule: 0 2 * * *``，而该 workflow 的
``Changes`` job 对所有非 ``pull_request`` 事件一律 fail-closed 输出 ``code=true``，于是定时
触发会拉起全部 PR 门禁 job——run ``48995610463`` 实测 28 个 job、218.18 计费分钟，其中
130.35 分钟只是对「已于 ``push main`` 验证过的同一提交」的纯重复执行；且与同刻 02:00 UTC 的
``sidecar.yml`` / ``cuda-wheel-warmup.yml`` 争抢 20 个并发槽（Windows 单测排队 83.5 秒）。

守护目标：
- 定时 flaky 检测位于独立 workflow ``nightly-flaky.yml``，触发面仅 ``schedule``（每日 02:00 UTC）
  与 ``workflow_dispatch``，不挂 ``pull_request`` / ``merge_group``（不产生 required check）；
- 两个 flaky job（分片 + 汇总）完整迁移：``needs`` / ``strategy`` / ``env`` / 分片轮次 /
  ``detect_flaky.py`` 参数与工件名逐字保持，迁移不得以「删 job 缩短耗时」实现；
- 两个 job 保持 advisory（``continue-on-error``），不进入 ``ci_cd.yml`` 聚合门禁 ``CI Gate``
  的 ``needs``——required check 名称与判定语义不因拆分改变；
- 独立并发组与主 CI 的 ``ci-<workflow>-<ref>`` 组互不排队，且不做 ``cancel-in-progress``
  （取消会丢分片报告，汇总 job 会把它误报成「无效轮次」退出 2）；
- ``sidecar.yml`` 的 ``schedule`` 改为每周一次并错开 02:00 UTC 夜间高峰。

测试只静态解析 workflow YAML，不执行 workflow、不访问网络。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.meta]

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
NIGHTLY_PATH = WORKFLOWS_DIR / "nightly-flaky.yml"
CI_PATH = WORKFLOWS_DIR / "ci_cd.yml"
SIDECAR_PATH = WORKFLOWS_DIR / "sidecar.yml"

SHARDS_JOB = "flaky-detection-shards"
AGGREGATE_JOB = "flaky-detection"
DETECT_SCRIPT = "scripts/detect_flaky.py"
POLLUTION_TEST = "tests/unit/test_pollution_detection.py"
POLLUTION_NODEID = f"{POLLUTION_TEST}::test_no_cross_test_pollution_in_core_subset"
EXPECTED_DETECT_COMMAND = (
    f"python {DETECT_SCRIPT} --runs 2 --run-offset ${{{{ matrix.run-offset }}}} "
    f"--workdir flaky-runs --deselect {POLLUTION_NODEID}"
)
EXPECTED_COMPARE_COMMAND = (
    f"python {DETECT_SCRIPT} --compare --runs 10 --workdir flaky-runs --summary-file flaky-summary.json"
)
# 稳定标题（无日期 / run id / 用例名）：去重键，用例名变动不得产生新单。
EXPECTED_ISSUE_TITLES = {
    "1": "Nightly flaky detection: flaky tests detected",
    "2": "Nightly flaky detection: run data incomplete",
}
# 5 分片 × 每片 2 轮 = 完整 10 轮；run-offset 必须按分片数递增，否则报告名冲突。
EXPECTED_SHARD_OFFSETS = {"0": "0", "1": "2", "2": "4", "3": "6", "4": "8"}
# `CI Gate` 的 needs 是 required check 的判定范围：拆分不得增删（尤其不得混入 advisory job）。
# `golden-snapshot-guard`（M5-6 回测金标准快照门禁）是常驻阻断型 job，按设计进入该范围。
CI_GATE_NEEDS = {
    "changes",
    "lint-fast",
    "lint-fast-313",
    "ci-checks",
    "ci-checks-integration",
    "ci-checks-embedded",
    "ci-coverage",
    "coverage-ratchet-guard",
    "ci-checks-static",
    "golden-snapshot-guard",
    "ci-checks-db",
    "ci-checks-windows",
    "e2e-tests-windows",
    "embedded-tests",
    "installer-smoke",
}


def _load(path: Path) -> dict[str, Any]:
    """BaseLoader 保留 ``on`` 字面键（safe_load 会按 YAML 1.1 解析为布尔 True）。"""
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(data, dict), f"{path.name} 顶层应为 mapping"
    return data


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    for step in job.get("steps", []):
        if step.get("name") == name:
            return step
    raise AssertionError(f"job 缺少步骤: {name}")


@pytest.fixture(scope="module")
def nightly() -> dict[str, Any]:
    return _load(NIGHTLY_PATH)


@pytest.fixture(scope="module")
def ci_cd() -> dict[str, Any]:
    return _load(CI_PATH)


def test_triggers_are_schedule_and_dispatch_only(nightly: dict[str, Any]) -> None:
    """定时检测只跑自己：挂 PR / merge_group 会引入 required check 与重复计费。"""
    triggers = nightly["on"]

    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [{"cron": "0 2 * * *"}]


def test_workflow_hosts_exactly_the_two_migrated_jobs(nightly: dict[str, Any]) -> None:
    """迁移必须是「搬走」而非「删掉」：两个 job 与既有 job 集合逐字一致。"""
    assert set(nightly["jobs"]) == {SHARDS_JOB, AGGREGATE_JOB}


def test_aggregate_job_keeps_needs_shards(nightly: dict[str, Any]) -> None:
    job = nightly["jobs"][AGGREGATE_JOB]

    assert job["needs"] == [SHARDS_JOB]
    # 分片失败/跳过时仍要汇总：缺报告由 --compare 以退出码 2 fail-closed。
    assert job["if"] == "always()"
    assert job["continue-on-error"] == "true"


def test_shards_job_keeps_advisory_and_matrix(nightly: dict[str, Any]) -> None:
    job = nightly["jobs"][SHARDS_JOB]

    assert job["continue-on-error"] == "true"
    assert job["timeout-minutes"] == "25"
    assert job["env"] == {"UV_CACHE_DIR": "/tmp/uv-cache"}
    assert job["strategy"]["fail-fast"] == "false"


def test_matrix_encodes_full_ten_rounds(nightly: dict[str, Any]) -> None:
    """5 分片 × 2 轮 = 10 轮；run-offset 递增，报告名全局唯一。"""
    matrix = nightly["jobs"][SHARDS_JOB]["strategy"]["matrix"]["include"]
    offsets = {entry["shard"]: entry["run-offset"] for entry in matrix}

    assert offsets == EXPECTED_SHARD_OFFSETS
    detect_tokens = _step(nightly["jobs"][SHARDS_JOB], "Detect flaky tests (advisory)")["run"].split()
    compare_tokens = _step(nightly["jobs"][AGGREGATE_JOB], "Compare shard reports (advisory)")["run"].split()
    rounds_per_shard = int(detect_tokens[detect_tokens.index("--runs") + 1])
    compare_runs = int(compare_tokens[compare_tokens.index("--runs") + 1])
    assert len(offsets) * rounds_per_shard == compare_runs


def test_detect_step_command_is_unchanged(nightly: dict[str, Any]) -> None:
    """`detect_flaky.py` 参数与 deselect 目标不得在迁移中漂移，否则轮次/节点集合失真。"""
    run = " ".join(_step(nightly["jobs"][SHARDS_JOB], "Detect flaky tests (advisory)")["run"].split())

    assert run == EXPECTED_DETECT_COMMAND
    assert _step(nightly["jobs"][SHARDS_JOB], "Detect flaky tests (advisory)")["if"] == "always()"


def test_compare_step_command_is_unchanged(nightly: dict[str, Any]) -> None:
    """比较命令（轮次数 / workdir / 摘要文件）不得漂移，且必须导出退出码供建单步骤消费。"""
    step = _step(nightly["jobs"][AGGREGATE_JOB], "Compare shard reports (advisory)")
    run = step["run"].replace("\\\n", " ")
    tokens = run.split()

    assert step["id"] == "compare"
    start = tokens.index("python")
    expected_tokens = EXPECTED_COMPARE_COMMAND.split()
    assert tokens[start : start + len(expected_tokens)] == expected_tokens
    # 退出码必须原样外传（step output）且仍以同一退出码结束本步骤：
    # 新增输出不得软化判定语义（0/1/2 仍是唯一判定源）。
    assert 'echo "exit_code=$rc" >> "$GITHUB_OUTPUT"' in run
    assert 'exit "$rc"' in run


def test_only_aggregate_job_can_write_issues(nightly: dict[str, Any]) -> None:
    """写权限最小化：只允许汇总 job 持有 issues: write，顶层与分片 job 均不得有写权限。"""
    assert nightly["permissions"] == {"contents": "read"}
    assert nightly["jobs"][AGGREGATE_JOB]["permissions"] == {"contents": "read", "issues": "write"}
    assert nightly["jobs"][SHARDS_JOB]["permissions"] == {"contents": "read"}
    # 分片 job 不得出现建单步骤（写权限与建单逻辑只允许集中在一处，避免多处建单产生重复单）。
    shard_uses = [step.get("uses", "") for step in nightly["jobs"][SHARDS_JOB]["steps"]]
    assert not any("github-script" in uses for uses in shard_uses), shard_uses


def _issue_step(nightly: dict[str, Any]) -> dict[str, Any]:
    return _step(nightly["jobs"][AGGREGATE_JOB], "Create or append issue on flaky verdict")


def test_issue_step_is_gated_by_detect_exit_code(nightly: dict[str, Any]) -> None:
    """建单条件必须是「detect_flaky 退出码非空且非 0」：0 不建单、崩溃（无退出码）也不建单。"""
    step = _issue_step(nightly)
    condition = step["if"]

    assert "always()" in condition
    assert "steps.compare.outputs.exit_code != ''" in condition
    assert "steps.compare.outputs.exit_code != '0'" in condition
    assert step["env"]["DETECT_EXIT_CODE"] == "${{ steps.compare.outputs.exit_code }}"
    # 复用仓库既有的 github-script 引用（不引入新 action），且必须是 40 位 SHA pin。
    uses = step["uses"]
    assert uses.startswith("actions/github-script@")
    assert len(uses.rsplit("@", 1)[1].split()[0]) == 40


def test_issue_titles_are_stable_and_split_by_verdict(nightly: dict[str, Any]) -> None:
    """标题为稳定字符串（不含 run id / 日期 / 用例名），且 1 与 2 分成两个 Issue。"""
    script = _issue_step(nightly)["with"]["script"]

    for exit_code, title in EXPECTED_ISSUE_TITLES.items():
        assert f"'{exit_code}': '{title}'" in script
    assert "${{ github.run_id }}" not in script
    assert "runId)" not in script
    # 标题不得拼入易变内容：TITLES 映射值里不得出现 runId / 日期占位。
    titles_block = script[script.index("const TITLES = {") : script.index("};", script.index("const TITLES = {"))]
    assert "runId" not in titles_block
    assert "${" not in titles_block


def test_issue_dedup_appends_comment_instead_of_duplicate_issue(nightly: dict[str, Any]) -> None:
    """同标题 open Issue 必须追加评论（分页遍历 + 排除 PR + 标题精确匹配），而非无条件新建。"""
    script = _issue_step(nightly)["with"]["script"]

    assert "github.rest.issues.listForRepo.endpoint.merge" in script
    assert "github.paginate" in script
    assert "!issue.pull_request" in script
    assert "issue.title === wanted" in script
    assert "github.rest.issues.createComment" in script
    assert "github.rest.issues.create(" in script
    # 同一 run 重跑（同 runId）不得重复追加评论，避免刷噪音。
    assert "nightly-flaky-run:${context.runId}" in script
    assert "comments.some(" in script


def test_issue_automation_failure_is_visible_but_keeps_advisory(nightly: dict[str, Any]) -> None:
    """建单失败：warning + 步骤置红（可见），但 job 仍 continue-on-error（run 不判红）。"""
    job = nightly["jobs"][AGGREGATE_JOB]
    script = _issue_step(nightly)["with"]["script"]

    assert job["continue-on-error"] == "true"
    assert "core.warning(`Failed to create/append flaky issue:" in script
    assert "core.setFailed(`Flaky issue automation failed:" in script
    # 未知退出码只留痕不建单（避免把「检测没跑起来」误报成「检出 flaky」）。
    assert "skipping flaky issue automation" in script


def test_issue_body_excludes_raw_logs(nightly: dict[str, Any]) -> None:
    """R9：Issue 正文 / 评论不得携带原始日志或长断言输出，只允许 nodeid 与失败轮次。"""
    script = _issue_step(nightly)["with"]["script"]

    assert "longrepr" not in script
    assert "stdout_summary" not in script
    assert "flaky-summary.json" in script


def test_issue_body_aligns_with_bug_report_template(nightly: dict[str, Any]) -> None:
    """CLAUDE.md 要求建单使用仓库模板：API 建单只能对齐章节，故断言关键章节存在。"""
    script = _issue_step(nightly)["with"]["script"]

    for section in ("## Bug 描述", "## 复现步骤", "## 期望行为", "## 实际行为", "## 影响层"):
        assert section in script


def test_detect_flaky_inputs_exist_on_disk() -> None:
    """输入路径与脚本缺失会让汇总以「缺报告」退出 2，属静默降级，必须静态兜住。"""
    assert (REPO_ROOT / DETECT_SCRIPT).is_file()
    assert (REPO_ROOT / POLLUTION_TEST).is_file()


def test_pollution_probe_runs_once_on_shard_zero(nightly: dict[str, Any]) -> None:
    """污染探测 3 次串行重跑成本高，只允许在 shard 0 执行。"""
    step = _step(nightly["jobs"][SHARDS_JOB], "Pollution probe (order shuffle)")

    assert step["if"] == "matrix.shard == 0"
    assert step["timeout-minutes"] == "8"
    assert POLLUTION_TEST in step["run"]


def test_shard_reports_are_uploaded_per_shard(nightly: dict[str, Any]) -> None:
    """工件名必须带 shard 后缀，否则 5 个并行腿互相覆盖。"""
    upload = _step(nightly["jobs"][SHARDS_JOB], "Upload shard reports")

    assert upload["with"]["name"] == "flaky-runs-${{ matrix.shard }}"
    assert upload["with"]["path"] == "flaky-runs/"
    assert upload["with"]["retention-days"] == "7"
    download = _step(nightly["jobs"][AGGREGATE_JOB], "Download shard reports")
    assert download["with"]["pattern"] == "flaky-runs-*"
    assert download["with"]["merge-multiple"] == "true"


def test_concurrency_group_is_isolated_and_non_cancelling(nightly: dict[str, Any], ci_cd: dict[str, Any]) -> None:
    """与主 CI 同组会让夜间检测排在整条 CI 之后；cancel-in-progress 会丢分片报告。"""
    concurrency = nightly["concurrency"]

    assert concurrency == {"group": "nightly-flaky-${{ github.ref }}", "cancel-in-progress": "false"}
    assert concurrency["group"] != ci_cd["concurrency"]["group"]


def test_main_ci_no_longer_schedules_or_hosts_flaky_jobs(ci_cd: dict[str, Any]) -> None:
    """定时触发器与 flaky job 必须全部离开主 CI，否则拆分无效（仍会拉起全量门禁）。"""
    triggers = ci_cd["on"]
    jobs = ci_cd["jobs"]

    assert set(triggers) == {"push", "pull_request", "merge_group", "workflow_dispatch"}
    assert SHARDS_JOB not in jobs
    assert AGGREGATE_JOB not in jobs


def test_ci_gate_scope_and_semantics_unchanged(ci_cd: dict[str, Any]) -> None:
    """required check 名称与 needs 范围不因拆分改变；advisory job 不得混入聚合门禁。"""
    gate = ci_cd["jobs"]["ci-gate"]

    assert gate["name"] == "CI Gate"
    assert set(gate["needs"]) == CI_GATE_NEEDS
    assert SHARDS_JOB not in gate["needs"]
    assert AGGREGATE_JOB not in gate["needs"]
    # merge_group 语义保持：agg job 仍覆盖 pull_request 与 merge_group 两类事件。
    assert "github.event_name == 'merge_group'" in gate["if"]


def test_sidecar_schedule_moves_to_weekly_offpeak() -> None:
    """sidecar 无业务代码日变化：每日 02:00 UTC 与主 CI / cuda 预热同刻，纯冗余。"""
    sidecar = _load(SIDECAR_PATH)

    assert sidecar["on"]["schedule"] == [{"cron": "30 3 * * 1"}]
