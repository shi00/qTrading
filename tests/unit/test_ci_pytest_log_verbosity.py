"""CI pytest 日志瘦身契约（检视 `reviews/CICID-reviews.md` §3 P2-3）。

守护目标：

- `.github/workflows/*.yml` 中的所有 pytest 调用不得再带 `-v` / `--verbose`：
  `-v` 为每条用例打印一行 PASSED，`ci-checks-windows` 单文件日志因此膨胀到
  8.72 MB / 58,694 行（Linux 4 分片合计 8.93 MB），GitHub Web UI 渲染卡顿且下载
  排障困难；完整用例清单本就写入 `--junitxml` 工件；
- 日志瘦身不得牺牲失败可诊断性：Linux / Windows 单测与 integration job 的 pytest
  命令必须同时保留 `--tb=`（失败堆栈级别）与 `--junitxml`（逐用例结果工件）；
- fail-closed：workflow 目录为空、YAML 解析失败、关键 job / step 缺失，或扫描到的
  pytest 调用少于下限，均判失败，避免文件改名或结构漂移时契约真空通过。

全部为 workflow YAML 的静态断言，不触发任何 CI 副作用。
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

# 关键 job → (pytest 步骤名, 必须保留的诊断参数前缀)。
REQUIRED_DIAGNOSTICS: dict[str, tuple[str, tuple[str, ...]]] = {
    "ci-checks": ("Run Unit Tests", ("--tb=", "--junitxml")),
    "ci-checks-windows": ("Run Unit Tests", ("--tb=", "--junitxml")),
    "ci-checks-integration": ("Run Integration Tests", ("--tb=", "--junitxml")),
}

# 低于该数量说明 pytest 调用被整体删除或扫描逻辑失效（当前全仓 17 条），fail-closed。
MIN_PYTEST_COMMANDS = 15

_VERBOSE_SHORT = re.compile(r"^-v+$")
_VERBOSE_LONG = re.compile(r"^--verbose(?:=.*)?$")
# 组合短选项（如 `-qv`）：排除 `--tb=...` 这类长选项与 `pytest-timeout` 这类包名。
_SHORT_FLAG_CLUSTER = re.compile(r"^-[A-Za-z]{2,}$")
# pytest 调用：`python -m pytest` 或裸 `pytest`；`(?=\s|$)` 排除 pytest.ini / pytest-playwright。
_PYTEST_INVOCATION = re.compile(r"(?:^|\s)(?:python[\w.]*\s+-m\s+)?pytest(?:\.exe)?(?=\s|$)")


def _workflow_paths() -> list[Path]:
    paths = sorted(list(WORKFLOWS_DIR.glob("*.yml")) + list(WORKFLOWS_DIR.glob("*.yaml")))
    assert paths, f"{WORKFLOWS_DIR} 下未找到任何 workflow，日志契约无法验证（fail-closed）"
    return paths


def _load_workflow(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} 顶层应为 mapping（YAML 解析失败即门禁失败）"
    jobs = data.get("jobs")
    assert isinstance(jobs, dict) and jobs, f"{path.name} 缺少 jobs 块"
    return data


def _pytest_command_lines(run: str) -> list[str]:
    """从 run 块提取 pytest 命令行：合并行尾续行符、跳过注释行与非 pytest 命令行。"""
    joined = run.replace("\\\r\n", " ").replace("\\\n", " ")
    commands: list[str] = []
    for line in joined.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if _PYTEST_INVOCATION.search(stripped):
            commands.append(stripped)
    return commands


def _iter_pytest_commands() -> list[tuple[str, str, str]]:
    """返回 (workflow 文件名, job id, 命令行) 三元组。"""
    collected: list[tuple[str, str, str]] = []
    for path in _workflow_paths():
        for job_id, job in _load_workflow(path)["jobs"].items():
            if not isinstance(job, dict) or not isinstance(job.get("steps"), list):
                continue
            for step in job["steps"]:
                if not isinstance(step, dict) or not isinstance(step.get("run"), str):
                    continue
                for command in _pytest_command_lines(step["run"]):
                    collected.append((path.name, str(job_id), command))
    return collected


def _tokens(command: str) -> list[str]:
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        # 引号不配平等异常形态仍要能被检查：退化为空白切分而不是跳过。
        return command.split()


def _verbose_token(tokens: list[str]) -> str | None:
    for token in tokens:
        if _VERBOSE_SHORT.match(token) or _VERBOSE_LONG.match(token):
            return token
        if _SHORT_FLAG_CLUSTER.match(token) and "v" in token[1:]:
            return token
    return None


def _step_run_text(workflow_name: str, job_id: str, step_name: str) -> str:
    path = WORKFLOWS_DIR / workflow_name
    assert path.is_file(), f"{workflow_name} 不存在"
    jobs = _load_workflow(path)["jobs"]
    assert job_id in jobs, f"{workflow_name} 缺少关键 job {job_id}"
    steps = jobs[job_id].get("steps")
    assert isinstance(steps, list), f"{workflow_name}/{job_id} 缺少 steps"
    for step in steps:
        if isinstance(step, dict) and step.get("name") == step_name:
            run = step.get("run")
            assert isinstance(run, str), f"{workflow_name}/{job_id}/{step_name} 不是 run 步骤"
            return run
    raise AssertionError(f"{workflow_name}/{job_id} 缺少步骤 {step_name}")


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("python -m pytest tests/unit/ -v --tb=short", "-v"),
        ("python -m pytest tests/ -qv", "-qv"),
        ("python -m pytest tests/ --verbose", "--verbose"),
        ("python -m pytest tests/ -q --tb=short -p no:randomly", None),
        ("python -m pytest tests/ --durations=30 --durations-min=1.0", None),
    ],
)
def test_verbose_detector_recognizes_variants(command: str, expected: str | None) -> None:
    """检测器自身必须可辨 `-v` / `--verbose` / 组合短选项，否则本契约会静默失效。"""
    assert _verbose_token(_tokens(command)) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("python -m pytest tests/unit/ -q", True),
        ("pytest tests/unit/ -q", True),
        ("uv pip install --system pytest-playwright==0.8.0", False),
        ("python -m pytest -c tests/docs/pytest.ini tests/docs", True),
        ("python scripts/detect_flaky.py --runs 2", False),
    ],
)
def test_pytest_invocation_detector_recognizes_command_lines(line: str, expected: bool) -> None:
    """命令行识别不得把插件安装行或脚本调用误判为 pytest 调用（以免掩盖真实缺口）。"""
    assert bool(_PYTEST_INVOCATION.search(line)) is expected


def test_workflow_scan_is_fail_closed() -> None:
    """扫描到的 pytest 调用数不得低于下限，避免「删命令 / 改文件名」时契约真空通过。"""
    commands = _iter_pytest_commands()
    assert len(commands) >= MIN_PYTEST_COMMANDS, (
        f"仅扫描到 {len(commands)} 条 pytest 调用（下限 {MIN_PYTEST_COMMANDS}）："
        "命令被整体删除或扫描逻辑已漂移，契约失效"
    )


def test_no_pytest_verbose_flag_in_workflows() -> None:
    """全部 workflow 的 pytest 调用不得带 `-v` / `--verbose`（`-q` 允许）。"""
    offenders: list[str] = []
    for workflow_name, job_id, command in _iter_pytest_commands():
        verbose = _verbose_token(_tokens(command))
        if verbose is not None:
            offenders.append(f"{workflow_name} / {job_id}: {verbose} → {command}")
    assert not offenders, "pytest 调用不得再带 -v/--verbose（日志体量膨胀，P2-3）：\n" + "\n".join(offenders)


@pytest.mark.parametrize("job_id", sorted(REQUIRED_DIAGNOSTICS))
def test_key_jobs_keep_failure_diagnostics(job_id: str) -> None:
    """单测 / integration 关键 job 必须保留 `--tb=` 与 `--junitxml`，防止瘦身误删诊断能力。"""
    step_name, required_prefixes = REQUIRED_DIAGNOSTICS[job_id]
    run = _step_run_text("ci_cd.yml", job_id, step_name)
    commands = _pytest_command_lines(run)
    assert commands, f"ci_cd.yml/{job_id}/{step_name} 未扫描到 pytest 调用"

    tokens = [token for command in commands for token in _tokens(command)]
    missing = [prefix for prefix in required_prefixes if not any(token.startswith(prefix) for token in tokens)]
    assert not missing, f"ci_cd.yml/{job_id}/{step_name} 缺少诊断参数 {missing}，失败将无法定位"
