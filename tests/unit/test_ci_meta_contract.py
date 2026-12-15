"""D22：CI 选择元检查的自身回证（真实 job 图 / 选择 / 条件 / 错误传播）。

``tests/docs/test_consistency.py`` 的 workflow 合同此前只断言触发、job 名称、
并发与权限；把 docs 验证 job 的 ``run`` 换成 ``echo`` 时 5 个用例仍全绿。本文件
对 ``scripts/check_ci_meta_contract.py`` 做正例（真实仓库）+ 反例（临时副本上构造
删除必需文件 / echo 替换 / 禁用 job / 吞失败 / 摘除自身接线），并覆盖 M5-4 新增的
``ci_cd.yml`` 核心指标门禁契约（命令被 echo 顶替、``|| true``、``if: false``、
``continue-on-error: true`` 与 advisory 模式顶替）。
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

# 与 scripts/check_ci_meta_contract.py 的选择合同对应：验证 job 选中且必须存在的文件。
REQUIRED_FILES = (
    "scripts/check_docs_consistency.py",
    "tests/docs/pytest.ini",
    "tests/docs/test_consistency.py",
    "tests/unit/test_docs_consistency.py",
    "tests/unit/test_docs_template_symbols.py",
    "tests/unit/test_docs_accessibility_baseline_api.py",
    # ci_cd.yml 核心指标门禁（M5-4）依赖的脚本、基线与白名单。
    "scripts/run_pip_audit.py",
    ".security/audit-allowlist.yml",
    "scripts/scan_weak_assertions.py",
    "tests/weak_assertion_baseline.json",
    "scripts/check_coverage_ratchet.py",
    "scripts/check_per_file_coverage.py",
    "scripts/check_diff_coverage.py",
    "coverage-baseline.json",
    "coverage-file-floors.json",
    "scripts/check_rust_coverage_ratchet.py",
    "rust-coverage-baseline.json",
    # 常驻 coverage-ratchet-guard 追加的静态棘轮（红线冻结 / 压制 / 复杂度 / 弱断言 / i18n）。
    "scripts/check_redlines.py",
    "scripts/ratchet_common.py",
    "redlines-baseline.json",
    "suppressions-baseline.json",
    "complexity-baseline.json",
    "tests/i18n_dead_keys_baseline.json",
    # 回测金标准快照门禁（M5-6）依赖的脚本与冻结 fixture。
    "scripts/upgrade_golden_snapshot.py",
    "tests/fixtures/upgrade_golden/inputs/manifest.json",
    "tests/fixtures/upgrade_golden/expected/summary.json",
    # sidecar.yml 失败注入场景正本校验（M5-3）依赖的脚本、正本与 Rust 测试文件。
    "scripts/check_failure_injection_coverage.py",
    "docs/governance/failure-injection-scenarios.yml",
    "sidecars/qtrading-pg-sidecar/tests/failure_injection.rs",
    "pyproject.toml",
)

Mutation = Callable[[Path, dict[str, Any], dict[str, Any]], None]
CiCdMutation = Callable[[Path, dict[str, Any]], None]
SidecarMutation = Callable[[Path, dict[str, Any]], None]


def _meta_module():
    if str(REPO_ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import check_ci_meta_contract

    return check_ci_meta_contract


def _load_workflow(name: str) -> dict[str, Any]:
    # BaseLoader 保留 `on` 字面键（safe_load 会按 YAML 1.1 解析为布尔 True）。
    return yaml.load((WORKFLOWS_DIR / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _step_with_run(docs: dict[str, Any], job_id: str, marker: str) -> dict[str, Any]:
    """返回 job 内 run 含 marker 的 step（单一变因测试用）。"""
    for step in docs["jobs"][job_id]["steps"]:
        if isinstance(step.get("run"), str) and marker in step["run"]:
            return step
    raise AssertionError(f"job `{job_id}` 中未找到含 `{marker}` 的 run 步骤")


def _step_by_name(workflow: dict[str, Any], job_id: str, name: str) -> dict[str, Any]:
    """按 step 名定位（用于门禁步骤本身被改写 / 删除前的单变因测试）。"""
    for step in workflow["jobs"][job_id]["steps"]:
        if step.get("name") == name:
            return step
    raise AssertionError(f"job `{job_id}` 中未找到名为 `{name}` 的步骤")


def _build_repo(
    tmp_path: Path,
    mutate: Mutation | None = None,
    ci_mutate: CiCdMutation | None = None,
    sidecar_mutate: SidecarMutation | None = None,
) -> Path:
    """复制真实 workflow + 选择目标文件到临时仓库，可选施加单变因。"""
    root = tmp_path / "repo"
    wf_dir = root / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    docs_ci = _load_workflow("docs-ci.yml")
    aux_gate = _load_workflow("ci-aux-gate.yml")
    ci_cd = _load_workflow("ci_cd.yml")
    sidecar = _load_workflow("sidecar.yml")
    for rel in REQUIRED_FILES:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
    if mutate is not None:
        mutate(root, docs_ci, aux_gate)
    if ci_mutate is not None:
        ci_mutate(root, ci_cd)
    if sidecar_mutate is not None:
        sidecar_mutate(root, sidecar)
    for name, data in (
        ("docs-ci.yml", docs_ci),
        ("ci-aux-gate.yml", aux_gate),
        ("ci_cd.yml", ci_cd),
        ("sidecar.yml", sidecar),
    ):
        (wf_dir / name).write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return root


class TestRealRepoPasses:
    def test_real_workflows_satisfy_meta_contract(self) -> None:
        errors = _meta_module().check_repo(REPO_ROOT)
        assert errors == []

    def test_cli_exits_zero_on_real_repo(self) -> None:
        assert _meta_module().main(["--root", str(REPO_ROOT)]) == 0


class TestNegativeMutations:
    def test_deleting_required_test_file_is_rejected(self, tmp_path: Path) -> None:
        root = _build_repo(
            tmp_path,
            lambda repo, _docs, _gate: (repo / "tests/unit/test_docs_template_symbols.py").unlink(),
        )
        errors = _meta_module().check_repo(root)
        assert any("必需文件缺失" in e and "test_docs_template_symbols.py" in e for e in errors), errors

    def test_echo_replacing_run_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            for job_id in ("docs-static", "docs-application-contracts"):
                for step in docs["jobs"][job_id]["steps"]:
                    if "run" in step:
                        step["run"] = "echo skipped"

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("空操作" in e for e in errors), errors
        assert any("未选择必需命令" in e for e in errors), errors

    def test_disabling_verification_job_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            docs["jobs"]["docs-static"]["if"] = "false"

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("被条件关闭" in e and "docs-static" in e for e in errors), errors

    def test_disabling_required_step_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            _step_with_run(docs, "docs-static", "-m pytest")["if"] = "false"

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("被 `if: false` 关闭" in e and "docs-static" in e for e in errors), errors

    def test_disabling_job_with_zero_condition_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            docs["jobs"]["docs-static"]["if"] = "0"

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("被条件关闭" in e and "docs-static" in e for e in errors), errors

    @pytest.mark.parametrize(
        "condition",
        ["${{ github.event_name == 'workflow_dispatch' }}", "github.event_name == 'pull_request'"],
    )
    def test_skippable_required_step_condition_is_rejected(self, tmp_path: Path, condition: str) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            _step_with_run(docs, "docs-static", "-m pytest")["if"] = condition

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("无法证明必定执行" in e and "docs-static" in e for e in errors), errors

    def test_meta_job_required_step_condition_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, _docs: dict[str, Any], gate: dict[str, Any]) -> None:
            step = _step_with_run(gate, "ci-meta-contract", "check_ci_meta_contract.py")
            step["if"] = "${{ github.event_name == 'workflow_dispatch' }}"

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("无法证明必定执行" in e and "ci-meta-contract" in e for e in errors), errors

    def test_echoing_required_command_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            step = _step_with_run(docs, "docs-static", "-m pytest")
            step["run"] = f'echo "{step["run"]}"'

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("未选择必需命令" in e and "-m pytest" in e for e in errors), errors

    def test_quoting_required_command_as_string_argument_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            step = _step_with_run(docs, "docs-static", "-m pytest")
            flattened = " ".join(step["run"].split())
            step["run"] = f"python -c \"print('{flattened}')\""

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("未选择必需命令" in e and "-m pytest" in e for e in errors), errors

    @pytest.mark.parametrize("flag", ["--collect-only", "--co"])
    def test_pytest_collect_only_is_rejected(self, tmp_path: Path, flag: str) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            step = _step_with_run(docs, "docs-static", "-m pytest")
            step["run"] = f"{step['run']} {flag}"

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("只收集不执行" in e and flag in e for e in errors), errors

    def test_always_true_step_condition_is_not_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            _step_with_run(docs, "docs-static", "-m pytest")["if"] = "always()"

        assert _meta_module().check_repo(_build_repo(tmp_path, mutate)) == []

    def test_continue_on_error_false_is_not_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            _step_with_run(docs, "docs-static", "-m pytest")["continue-on-error"] = "false"

        assert _meta_module().check_repo(_build_repo(tmp_path, mutate)) == []

    def test_dynamic_continue_on_error_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            _step_with_run(docs, "docs-static", "-m pytest")["continue-on-error"] = "${{ github.event_name == 'push' }}"

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("continue-on-error" in e and "无法证明" in e for e in errors), errors

    def test_swallowing_failure_marker_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            step = docs["jobs"]["docs-application-contracts"]["steps"][-1]
            step["run"] = f"{step['run']}\n          || true"

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("吞失败标记" in e and "|| true" in e for e in errors), errors

    def test_continue_on_error_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            docs["jobs"]["docs-static"]["steps"][-1]["continue-on-error"] = "true"

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("continue-on-error" in e for e in errors), errors

    def test_removing_meta_job_from_aggregate_needs_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, _docs: dict[str, Any], gate: dict[str, Any]) -> None:
            aggregate = gate["jobs"]["ci-aux-gate"]
            aggregate["needs"] = [job for job in aggregate["needs"] if job != "ci-meta-contract"]

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("needs 未包含 `ci-meta-contract`" in e for e in errors), errors

    def test_aggregate_echo_spoof_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            docs["jobs"]["docs-check"]["steps"][0]["run"] = "echo '\"success\" fail=1 exit 1'"

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("未要求各验证 job 结果为 success" in e for e in errors), errors
        assert any("缺少 `exit 1`" in e for e in errors), errors
        assert any("缺少 `fail=1`" in e for e in errors), errors

    def test_aggregate_fully_commented_out_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            step = docs["jobs"]["docs-check"]["steps"][0]
            step["run"] = "\n".join(f"# {line}" for line in step["run"].splitlines())

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("未要求各验证 job 结果为 success" in e for e in errors), errors

    def test_aux_aggregate_echo_spoof_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, _docs: dict[str, Any], gate: dict[str, Any]) -> None:
            gate["jobs"]["ci-aux-gate"]["steps"][0]["run"] = 'echo \'"$META_RESULT" != "success" exit 1\''

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("未把 `$META_RESULT` 非 success 判为失败" in e for e in errors), errors
        assert any("缺少 `exit 1`" in e for e in errors), errors

    def test_missing_aggregate_job_is_rejected(self, tmp_path: Path) -> None:
        def mutate(_root: Path, docs: dict[str, Any], _gate: dict[str, Any]) -> None:
            del docs["jobs"]["docs-check"]

        errors = _meta_module().check_repo(_build_repo(tmp_path, mutate))
        assert any("缺少聚合 job `docs-check`" in e for e in errors), errors

    def test_cli_exits_nonzero_on_mutation(self, tmp_path: Path) -> None:
        root = _build_repo(tmp_path, lambda repo, _docs, _gate: (repo / "tests/docs/pytest.ini").unlink())
        assert _meta_module().main(["--root", str(root)]) == 1


def _step_by_exact_run(workflow: dict[str, Any], job_id: str, run_text: str) -> dict[str, Any]:
    """返回 job 内 run 与给定文本完全一致的 step（精确门禁命令用）。"""
    for step in workflow["jobs"][job_id]["steps"]:
        if step.get("run") == run_text:
            return step
    raise AssertionError(f"job `{job_id}` 中未找到 run 为 `{run_text}` 的步骤")


class TestMetricGateContracts:
    """M5-4：``ci_cd.yml`` 核心指标门禁不得被静默弱化。"""

    def test_echo_replacing_ratchet_gate_is_rejected(self, tmp_path: Path) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            _step_with_run(ci, "ci-coverage", "check_coverage_ratchet.py --check")["run"] = "echo skipped"

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any("未选择必需命令" in e and "check_coverage_ratchet.py --check" in e for e in errors), errors

    def test_echo_replacing_ratchet_guard_is_rejected(self, tmp_path: Path) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            _step_with_run(ci, "coverage-ratchet-guard", "--guard")["run"] = "echo skipped"

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any("未选择必需命令" in e and "--guard" in e for e in errors), errors

    @pytest.mark.parametrize(
        ("weaken", "expected"),
        [
            (lambda step: step.__setitem__("if", "false"), "被 `if: false` 关闭"),
            (lambda step: step.__setitem__("continue-on-error", "true"), "continue-on-error"),
            (lambda step: step.__setitem__("run", f"{step['run']}\n          || true"), "吞失败标记"),
            (lambda step: step.__setitem__("run", f"{step['run']}\n          set +e"), "吞失败标记"),
        ],
    )
    def test_metric_gate_step_weakening_is_rejected(
        self, tmp_path: Path, weaken: Callable[[dict[str, Any]], None], expected: str
    ) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            weaken(_step_with_run(ci, "ci-coverage", "check_coverage_ratchet.py --check"))

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any(expected in e and "ci-coverage" in e for e in errors), errors

    @pytest.mark.parametrize(
        ("weaken", "expected"),
        [
            (lambda job: job.__setitem__("if", "false"), "被条件关闭"),
            (lambda job: job.__setitem__("continue-on-error", "true"), "continue-on-error"),
        ],
    )
    def test_metric_gate_job_weakening_is_rejected(
        self, tmp_path: Path, weaken: Callable[[dict[str, Any]], None], expected: str
    ) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            weaken(ci["jobs"]["ci-coverage"])

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any(expected in e and "ci-coverage" in e for e in errors), errors

    def test_deleting_metric_gate_job_is_rejected(self, tmp_path: Path) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            del ci["jobs"]["coverage-ratchet-guard"]

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any("缺少核心指标门禁 job `coverage-ratchet-guard`" in e for e in errors), errors

    def test_deleting_metric_gate_required_file_is_rejected(self, tmp_path: Path) -> None:
        root = _build_repo(tmp_path, ci_mutate=lambda repo, _ci: (repo / "coverage-baseline.json").unlink())
        errors = _meta_module().check_repo(root)
        assert any("必需文件缺失" in e and "coverage-baseline.json" in e for e in errors), errors

    def test_pip_install_pyright_does_not_satisfy_gate(self, tmp_path: Path) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            _step_by_exact_run(ci, "ci-checks-static", "pyright")["run"] = "pip install pyright"

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any("未选择必需命令 `pyright`" in e for e in errors), errors

    def test_per_file_coverage_report_mode_does_not_satisfy_gate(self, tmp_path: Path) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            step = _step_by_exact_run(ci, "ci-coverage", "python scripts/check_per_file_coverage.py")
            step["run"] = "python scripts/check_per_file_coverage.py --report"

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any("未选择必需命令" in e and "check_per_file_coverage.py" in e for e in errors), errors

    def test_event_filter_on_metric_gate_step_is_not_rejected(self, tmp_path: Path) -> None:
        """门禁 step 的事件过滤是合法设计（如差异覆盖率只在 PR 事件跑），不得误报。"""

        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            _step_with_run(ci, "ci-coverage", "check_coverage_ratchet.py --check")["if"] = (
                "github.event_name == 'pull_request'"
            )

        assert _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate)) == []


class TestGoldenSnapshotGateContract:
    """M5-6：回测金标准快照 ``--check`` 不得被摘除、覆写或软化。"""

    GOLDEN_JOB = "golden-snapshot-guard"
    GOLDEN_STEP = "Check backtest golden snapshot"
    GOLDEN_MARKER = "upgrade_golden_snapshot.py --check"
    GOLDEN_COMMAND = "python scripts/upgrade_golden_snapshot.py --check"

    def test_echo_replacing_golden_gate_is_rejected(self, tmp_path: Path) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            _step_by_name(ci, self.GOLDEN_JOB, self.GOLDEN_STEP)["run"] = "echo skipped"

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any("未选择必需命令" in e and self.GOLDEN_MARKER in e for e in errors), errors

    def test_deleting_golden_gate_step_is_rejected(self, tmp_path: Path) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            steps = ci["jobs"][self.GOLDEN_JOB]["steps"]
            ci["jobs"][self.GOLDEN_JOB]["steps"] = [step for step in steps if step.get("name") != self.GOLDEN_STEP]

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any("未选择必需命令" in e and self.GOLDEN_MARKER in e for e in errors), errors

    def test_update_mode_does_not_satisfy_golden_gate(self, tmp_path: Path) -> None:
        """``--update`` 会覆写 expected 使门禁恒绿，必须被 exact 匹配拦下。"""

        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            _step_by_name(ci, self.GOLDEN_JOB, self.GOLDEN_STEP)["run"] = (
                "python scripts/upgrade_golden_snapshot.py --update"
            )

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any("未选择必需命令" in e and self.GOLDEN_MARKER in e for e in errors), errors

    @pytest.mark.parametrize(
        ("weaken", "expected"),
        [
            (lambda step: step.__setitem__("if", "false"), "被 `if: false` 关闭"),
            (lambda step: step.__setitem__("continue-on-error", "true"), "continue-on-error"),
            (lambda step: step.__setitem__("run", f"{step['run']} || true"), "吞失败标记"),
            (lambda step: step.__setitem__("run", f"{step['run']} || :"), "吞失败标记"),
        ],
    )
    def test_golden_gate_step_weakening_is_rejected(
        self, tmp_path: Path, weaken: Callable[[dict[str, Any]], None], expected: str
    ) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            weaken(_step_by_name(ci, self.GOLDEN_JOB, self.GOLDEN_STEP))

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any(expected in e and self.GOLDEN_JOB in e for e in errors), errors

    def test_event_filter_replacing_relevance_is_rejected(self, tmp_path: Path) -> None:
        """把「相关路径命中」改成事件过滤等于在 PR 上跳过门禁，必须拦截。"""

        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            _step_by_name(ci, self.GOLDEN_JOB, self.GOLDEN_STEP)["if"] = "github.event_name == 'workflow_dispatch'"

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any("只允许" in e and self.GOLDEN_JOB in e for e in errors), errors

    def test_disabling_golden_job_is_rejected(self, tmp_path: Path) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            ci["jobs"][self.GOLDEN_JOB]["if"] = "false"

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any("被条件关闭" in e and self.GOLDEN_JOB in e for e in errors), errors

    def test_deleting_golden_job_is_rejected(self, tmp_path: Path) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            del ci["jobs"][self.GOLDEN_JOB]

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any(f"缺少核心指标门禁 job `{self.GOLDEN_JOB}`" in e for e in errors), errors

    def test_deleting_golden_fixture_is_rejected(self, tmp_path: Path) -> None:
        root = _build_repo(
            tmp_path,
            ci_mutate=lambda repo, _ci: (repo / "tests/fixtures/upgrade_golden/expected/summary.json").unlink(),
        )
        errors = _meta_module().check_repo(root)
        assert any("必需文件缺失" in e and "summary.json" in e for e in errors), errors


class TestSidecarGateContract:
    """M5-3：``sidecar.yml`` 失败注入场景正本校验不得被静默弱化。"""

    def test_echo_replacing_failure_injection_check_is_rejected(self, tmp_path: Path) -> None:
        def sidecar_mutate(_root: Path, sidecar: dict[str, Any]) -> None:
            _step_with_run(sidecar, "lint-test", "check_failure_injection_coverage.py")["run"] = "echo skipped"

        errors = _meta_module().check_repo(_build_repo(tmp_path, sidecar_mutate=sidecar_mutate))
        assert any("未选择必需命令" in e and "check_failure_injection_coverage.py" in e for e in errors), errors

    @pytest.mark.parametrize(
        ("weaken", "expected"),
        [
            (lambda step: step.__setitem__("if", "false"), "被 `if: false` 关闭"),
            (lambda step: step.__setitem__("continue-on-error", "true"), "continue-on-error"),
            (lambda step: step.__setitem__("run", f"{step['run']}\n          || true"), "吞失败标记"),
            (lambda step: step.__setitem__("run", f"{step['run']}\n          set +e"), "吞失败标记"),
        ],
    )
    def test_check_step_weakening_is_rejected(
        self, tmp_path: Path, weaken: Callable[[dict[str, Any]], None], expected: str
    ) -> None:
        def sidecar_mutate(_root: Path, sidecar: dict[str, Any]) -> None:
            weaken(_step_with_run(sidecar, "lint-test", "check_failure_injection_coverage.py"))

        errors = _meta_module().check_repo(_build_repo(tmp_path, sidecar_mutate=sidecar_mutate))
        assert any(expected in e and "lint-test" in e for e in errors), errors

    def test_matrix_override_in_workflow_is_rejected(self, tmp_path: Path) -> None:
        """CI 侧不得用 --matrix 指向其他文件绕过默认正本（exact 命令匹配）。"""

        def sidecar_mutate(_root: Path, sidecar: dict[str, Any]) -> None:
            _step_with_run(sidecar, "lint-test", "check_failure_injection_coverage.py")["run"] = (
                "python ../../scripts/check_failure_injection_coverage.py --matrix docs/other.yml"
            )

        errors = _meta_module().check_repo(_build_repo(tmp_path, sidecar_mutate=sidecar_mutate))
        assert any("未选择必需命令" in e and "check_failure_injection_coverage.py" in e for e in errors), errors

    def test_event_filter_replacing_platform_filter_is_rejected(self, tmp_path: Path) -> None:
        """把门禁 step 改成事件过滤等于在 PR 上静默跳过，必须拦截。"""

        def sidecar_mutate(_root: Path, sidecar: dict[str, Any]) -> None:
            _step_with_run(sidecar, "lint-test", "check_failure_injection_coverage.py")["if"] = (
                "github.event_name == 'workflow_dispatch'"
            )

        errors = _meta_module().check_repo(_build_repo(tmp_path, sidecar_mutate=sidecar_mutate))
        assert any("只允许" in e and "lint-test" in e for e in errors), errors

    def test_platform_filter_on_check_step_is_not_rejected(self, tmp_path: Path) -> None:
        """平台过滤（静态检查只在 Linux 跑一次）是合法设计，不得误报。"""
        # 真实 sidecar.yml 已带该条件，正例由 TestRealRepoPasses 覆盖；此处再显式断言一次。
        assert _meta_module().check_repo(_build_repo(tmp_path)) == []

    def test_disabling_lint_test_job_is_rejected(self, tmp_path: Path) -> None:
        def sidecar_mutate(_root: Path, sidecar: dict[str, Any]) -> None:
            sidecar["jobs"]["lint-test"]["if"] = "false"

        errors = _meta_module().check_repo(_build_repo(tmp_path, sidecar_mutate=sidecar_mutate))
        assert any("被条件关闭" in e and "lint-test" in e for e in errors), errors

    def test_deleting_lint_test_job_is_rejected(self, tmp_path: Path) -> None:
        def sidecar_mutate(_root: Path, sidecar: dict[str, Any]) -> None:
            del sidecar["jobs"]["lint-test"]

        errors = _meta_module().check_repo(_build_repo(tmp_path, sidecar_mutate=sidecar_mutate))
        assert any("缺少核心指标门禁 job `lint-test`" in e for e in errors), errors

    def test_missing_matrix_file_is_rejected(self, tmp_path: Path) -> None:
        root = _build_repo(
            tmp_path,
            sidecar_mutate=lambda repo, _sidecar: (repo / "docs/governance/failure-injection-scenarios.yml").unlink(),
        )
        errors = _meta_module().check_repo(root)
        assert any("必需文件缺失" in e and "failure-injection-scenarios.yml" in e for e in errors), errors

    def test_missing_sidecar_workflow_is_rejected(self, tmp_path: Path) -> None:
        root = _build_repo(tmp_path)
        (root / ".github/workflows/sidecar.yml").unlink()
        errors = _meta_module().check_repo(root)
        assert any("workflow 文件缺失" in e and "sidecar.yml" in e for e in errors), errors


class TestPerFileFloorsGuardContract:
    """单文件覆盖率存量水位（D37 单调棘轮）的 ``--guard`` 必须在 CI 真实执行。

    ``--check`` 只比「实测 vs 水位」：把 ``coverage-file-floors.json`` 的水位下调后清单
    依然自洽，门禁恒绿。因此守卫命令必须是相对基准版本比对的 ``--guard --base``，
    且出现在 ``ci-coverage``（覆盖率门禁）与 ``coverage-ratchet-guard``（不随 Changes
    分类跳过的常驻 job，只改清单文件的 PR 不会触发 ci-coverage）两个 job 中。
    """

    STEP_NAME = "Guard per-file coverage floors (D37 单调水位)"
    GUARD_MARKER = "check_per_file_coverage.py --guard"

    def test_real_workflow_runs_guard_with_base(self) -> None:
        ci = _load_workflow("ci_cd.yml")
        step = _step_by_name(ci, "ci-coverage", self.STEP_NAME)
        assert "run" in step
        assert "--guard" in step["run"]
        assert "--base" in step["run"]
        # 不得把门禁 step 改成事件过滤 / 吞失败形态
        assert "if" not in step, "guard step 不得带 if 条件（PR 上可能被静默跳过）"
        assert "continue-on-error" not in step, "guard step 不得 continue-on-error"
        assert "|| true" not in step["run"]

    def test_resident_guard_job_also_runs_floors_guard(self) -> None:
        ci = _load_workflow("ci_cd.yml")
        step = _step_with_run(ci, "coverage-ratchet-guard", self.GUARD_MARKER)
        assert "--base" in step["run"]
        assert "continue-on-error" not in step

    @pytest.mark.parametrize("job_id", ["ci-coverage", "coverage-ratchet-guard"])
    def test_deleting_floors_guard_is_rejected(self, tmp_path: Path, job_id: str) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            steps = ci["jobs"][job_id]["steps"]
            if job_id == "ci-coverage":
                steps[:] = [step for step in steps if step.get("name") != self.STEP_NAME]
                return
            step = _step_with_run(ci, job_id, self.GUARD_MARKER)
            step["run"] = "\n".join(line for line in step["run"].splitlines() if self.GUARD_MARKER not in line)

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any(
            "未选择必需命令" in e and "check_per_file_coverage.py --guard" in e and job_id in e for e in errors
        ), errors

    @pytest.mark.parametrize("job_id", ["ci-coverage", "coverage-ratchet-guard"])
    def test_downgrading_guard_to_check_is_rejected(self, tmp_path: Path, job_id: str) -> None:
        """把 --guard 换成 --check（只比实测 vs 水位）等于放弃单调性守护。"""

        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            step = (
                _step_by_name(ci, job_id, self.STEP_NAME)
                if job_id == "ci-coverage"
                else _step_with_run(ci, job_id, self.GUARD_MARKER)
            )
            step["run"] = step["run"].replace("--guard", "--check")

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any(
            "未选择必需命令" in e and "check_per_file_coverage.py --guard" in e and job_id in e for e in errors
        ), errors

    def test_guard_without_base_is_rejected(self, tmp_path: Path) -> None:
        """去掉 --base 会退化为「只校验 head 自洽」，无法发现水位下调。"""

        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            step = _step_by_name(ci, "ci-coverage", self.STEP_NAME)
            step["run"] = step["run"].replace(" --base", " ")

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any("未选择必需命令" in e and "check_per_file_coverage.py --guard" in e for e in errors), errors

    @pytest.mark.parametrize(
        ("weaken", "expected"),
        [
            (lambda step: step.__setitem__("if", "false"), "被 `if: false` 关闭"),
            (lambda step: step.__setitem__("continue-on-error", "true"), "continue-on-error"),
            (lambda step: step.__setitem__("run", f"{step['run']}\n          || true"), "吞失败标记"),
            (lambda step: step.__setitem__("run", f"{step['run']}\n          set +e"), "吞失败标记"),
        ],
    )
    def test_floors_guard_step_weakening_is_rejected(
        self, tmp_path: Path, weaken: Callable[[dict[str, Any]], None], expected: str
    ) -> None:
        def ci_mutate(_root: Path, ci: dict[str, Any]) -> None:
            weaken(_step_by_name(ci, "ci-coverage", self.STEP_NAME))

        errors = _meta_module().check_repo(_build_repo(tmp_path, ci_mutate=ci_mutate))
        assert any(expected in e and "ci-coverage" in e for e in errors), errors
