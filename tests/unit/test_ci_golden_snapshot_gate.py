"""回测金标准快照门禁接入 CI 的契约（检视 M5-6）。

守护目标（全部基于真实 workflow 文件解析，不做宽松存在性判断）：

- ``ci_cd.yml`` 存在独立轻量 job ``golden-snapshot-guard``，仅由代码类 PR 触发，
  真实执行 ``python scripts/upgrade_golden_snapshot.py --check``；不得带
  ``continue-on-error``、不得被 ``if: false`` 关闭、不得把命令改成 ``--update``
  （会覆写 expected 使门禁恒绿）或追加 ``|| true`` 吞错。
- 路径过滤（``Classify golden snapshot relevance``）必须 fail-closed：默认
  ``relevant=true``，仅在「PR 文件列表获取成功且未命中相关路径」时才置 false；
  fork PR / 非 PR 事件 / API 失败 / 达 3000 文件分页上限一律按「相关」执行。
  过滤用的路径模式覆盖策略、数据、服务、核心、横切工具、金标准脚本与 fixture、
  依赖清单与本 workflow——删掉任一模式都会让该维度变更静默跳过门禁。
- 聚合门禁 ``CI Gate`` 以 ``allow_skipped=false`` 校验代码类 PR 的该 job，
  非代码类 PR 按设计允许 skipped；金标准 fixture 缺失即失败。
- ``scripts/check_ci_meta_contract.py`` 的 ``ci_cd.yml`` 核心指标门禁合同包含该 job
  （``--check`` exact 匹配 + 路径过滤条件白名单），因此门禁被摘除会在必达辅助门失败。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci_cd.yml"
META_SCRIPT = REPO_ROOT / "scripts" / "check_ci_meta_contract.py"

JOB = "golden-snapshot-guard"
JOB_NAME = "Golden Snapshot Guard (backtest drift)"
DETECT_STEP_ID = "detect"
GATE_COMMAND = "python scripts/upgrade_golden_snapshot.py --check"
GATE_CONDITION = "steps.detect.outputs.relevant == 'true'"
SCRIPT = REPO_ROOT / "scripts" / "upgrade_golden_snapshot.py"
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "upgrade_golden"

# 必须命中「执行门禁」的路径（任一被删都会让该维度变更静默跳过漂移门禁）。
RELEVANT_PATHS = (
    "strategies/backtest/engine.py",
    "strategies/fundamental/value_strategy.py",
    "data/persistence/quality_gate.py",
    "services/ai_service/__init__.py",
    "core/singleton.py",
    "utils/config_handler.py",
    "scripts/upgrade_golden_snapshot.py",
    "tests/fixtures/upgrade_golden/expected/summary.json",
    "requirements.txt",
    "requirements-dev.in",
    "pyproject.toml",
    ".github/workflows/ci_cd.yml",
)

# 与回测数值无关的路径：必须被过滤命中为「不相关」，否则路径过滤形同虚设。
IRRELEVANT_PATHS = (
    "ui/theme.py",
    "ui/views/home_view.py",
    "app/bootstrap.py",
    "tests/unit/test_ci_golden_snapshot_gate.py",
    "locales/zh_CN/strings.json",
    "scripts/check_redlines.py",
)


def _relevance_pattern(job: dict[str, Any]) -> str:
    """从分类 step 中取出实际的 grep 正则（fail-closed：取不到即失败）。"""
    run = _detect_step(job).get("run") or ""
    for line in run.splitlines():
        if "grep -Eq" in line:
            match = re.search(r"grep -Eq '([^']+)'", line)
            assert match is not None, f"无法解析路径过滤正则: {line}"
            return match.group(1)
    raise AssertionError("分类 step 未按路径正则判定相关性")


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "ci_cd.yml 顶层应为 mapping（YAML 解析失败即门禁失败）"
    jobs = data.get("jobs")
    assert isinstance(jobs, dict) and jobs, "ci_cd.yml 缺少 jobs 块"
    return data


@pytest.fixture(scope="module")
def job(workflow: dict[str, Any]) -> dict[str, Any]:
    assert JOB in workflow["jobs"], f"ci_cd.yml 缺少金标准快照门禁 job `{JOB}`"
    return workflow["jobs"][JOB]


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps")
    assert isinstance(steps, list) and steps, f"job `{JOB}` 缺少 steps"
    return [step for step in steps if isinstance(step, dict)]


def _detect_step(job: dict[str, Any]) -> dict[str, Any]:
    for step in _steps(job):
        if step.get("id") == DETECT_STEP_ID:
            return step
    raise AssertionError(f"job `{JOB}` 缺少 id 为 `{DETECT_STEP_ID}` 的变更分类 step")


def _gate_step(job: dict[str, Any]) -> dict[str, Any]:
    for step in _steps(job):
        if GATE_COMMAND in (step.get("run") or ""):
            return step
    raise AssertionError(f"job `{JOB}` 未真实执行 `{GATE_COMMAND}`")


class TestGoldenSnapshotJob:
    def test_job_runs_only_for_code_prs(self, job: dict[str, Any]) -> None:
        assert job["needs"] == ["changes"], "金标准门禁必须依赖 Changes 分类结果"
        assert job["if"] == "needs.changes.outputs.code == 'true'"
        assert job["runs-on"] == "ubuntu-latest"
        assert job.get("continue-on-error") is None, "job 级 continue-on-error 会吞掉漂移失败"

    def test_gate_step_command_is_exactly_check(self, job: dict[str, Any]) -> None:
        step = _gate_step(job)
        assert step["run"] == GATE_COMMAND, "命令被改写（--update 会让门禁恒绿）"
        assert step.get("continue-on-error") is None
        assert step.get("if") == GATE_CONDITION

    def test_no_step_adds_swallow_suffix(self, job: dict[str, Any]) -> None:
        for step in _steps(job):
            run = step.get("run") or ""
            for marker in ("|| true", "|| :", "set +e"):
                assert marker not in run, f"step `{step.get('name')}` 含吞失败标记 `{marker}`"

    def test_dependency_install_is_gated_by_relevance(self, job: dict[str, Any]) -> None:
        """重装依赖与比对必须同受一条判据约束，否则「不相关」PR 也会付出安装成本。"""
        # P2-4：依赖安装统一由 setup-python-uv 复合 action 承担；同时接受内联安装行与复合
        # action 引用，两者都必须受同一条相关性判据约束。
        installs = [
            step
            for step in _steps(job)
            if "uv pip install" in (step.get("run") or "") or str(step.get("uses", "")).endswith("/setup-python-uv")
        ]
        assert installs, "缺少依赖安装 step"
        for step in installs:
            assert step.get("if") == GATE_CONDITION, f"step `{step.get('name')}` 未受相关性判据约束"


class TestRelevanceClassificationFailClosed:
    def test_defaults_to_relevant(self, job: dict[str, Any]) -> None:
        run = _detect_step(job).get("run") or ""
        assert "relevant=true" in run, "缺少 fail-closed 默认值（判定失败必须执行比对）"
        assert 'echo "relevant=$relevant" >> "$GITHUB_OUTPUT"' in run

    @pytest.mark.parametrize("path", RELEVANT_PATHS)
    def test_required_paths_trigger_the_gate(self, job: dict[str, Any], path: str) -> None:
        pattern = _relevance_pattern(job)
        assert re.search(pattern, path), f"路径过滤未命中 `{path}`，该维度变更会静默跳过漂移门禁"

    @pytest.mark.parametrize("path", IRRELEVANT_PATHS)
    def test_irrelevant_paths_do_not_trigger_the_gate(self, job: dict[str, Any], path: str) -> None:
        pattern = _relevance_pattern(job)
        assert not re.search(pattern, path), f"路径过滤误命中 `{path}`（过滤形同虚设）"

    def test_renamed_file_old_path_is_also_classified(self, job: dict[str, Any]) -> None:
        pattern = _relevance_pattern(job)
        assert re.search(pattern, "old/strategies/foo.py\tstrategies/foo.py")

    def test_fork_and_api_failure_paths_are_fail_closed(self, job: dict[str, Any]) -> None:
        run = _detect_step(job).get("run") or ""
        # fork PR 不进分类分支 → 保持默认 relevant=true；API 失败只记录原因、不改判据。
        assert '"$IS_FORK" != "true"' in run
        assert "-ge 3000" in run, "缺少 3000 文件分页上限的 fail-closed 分支"
        assert run.count("relevant=false") == 1, "只有「未命中路径」这一条分支可以置 false"

    def test_renamed_files_are_classified_by_both_paths(self, job: dict[str, Any]) -> None:
        run = _detect_step(job).get("run") or ""
        assert "previous_filename" in run, "重命名文件只取新路径会漏判旧路径上的相关变更"


class TestCiGateWiring:
    def test_ci_gate_needs_and_reads_result(self, workflow: dict[str, Any]) -> None:
        gate = workflow["jobs"]["ci-gate"]
        assert JOB in gate["needs"], "门禁未进入 ci-gate.needs，失败不影响 required check"
        env = gate["steps"][0]["env"]
        assert env["GOLDEN"] == f"${{{{ needs.{JOB}.result }}}}"

    def test_code_pr_requires_gate_without_skip(self, workflow: dict[str, Any]) -> None:
        run = workflow["jobs"]["ci-gate"]["steps"][0]["run"]
        assert f'check_required "{JOB_NAME}" "$GOLDEN" false' in run, "代码类 PR 必须真实通过（不允许 skipped）"
        assert f'check_required "{JOB_NAME}" "$GOLDEN" true' in run, "非代码类 PR 需保留按设计跳过"

    def test_gate_is_not_disabled_by_constant_false(self, job: dict[str, Any]) -> None:
        text = str(job.get("if"))
        assert text.strip() not in {"false", "0"}


class TestFixturesAndMetaContract:
    @pytest.mark.parametrize(
        "rel",
        [
            "inputs/manifest.json",
            "inputs/universe.csv",
            "inputs/market_snapshot.parquet",
            "inputs/history_quotes.parquet",
            "inputs/trade_calendar.parquet",
            "expected/summary.json",
            "expected/backtest_nav.csv",
            "expected/backtest_metrics.json",
            "expected/picks_value.csv",
            "expected/picks_volume_breakout.csv",
            "expected/picks_northbound_flow.csv",
            "expected/picks_oversold.csv",
            "expected/picks_oversold_ai.csv",
        ],
    )
    def test_fixture_files_exist(self, rel: str) -> None:
        assert (FIXTURE_DIR / rel).is_file(), f"金标准 fixture 缺失: {rel}（门禁将无法执行）"

    def test_golden_job_is_protected_by_meta_contract(self) -> None:
        """契约脚本必须把该 job 纳入 ci_cd.yml 核心指标门禁清单。"""
        text = META_SCRIPT.read_text(encoding="utf-8")
        assert f'job_id="{JOB}"' in text
        assert GATE_COMMAND.split(" ", 1)[1] in text
        assert GATE_CONDITION in text, "路径过滤条件未进白名单，条件被改写后契约不会拦截"

    def test_script_default_mode_is_check(self) -> None:
        """`--check` 是默认模式：命令行漏参数时仍应比对而非覆写 expected。"""
        assert SCRIPT.is_file()
        text = SCRIPT.read_text(encoding="utf-8")
        assert 'help="比对 expected 与重算结果（默认模式）"' in text
