"""P2-1：GitHub Actions 缓存治理的 fail-closed 契约。

守护目标（检视 `reviews/CICID-reviews.md` §3 P2-1）：

- 依赖安装全面改为 `uv pip install --system` + 显式 `UV_CACHE_DIR` 缓存后，
  `actions/setup-python` 的 `cache: 'pip'`（及其 `cache-dependency-path`）必须移除：
  runner 上并不存在 pip 缓存目录，只会产生
  `##[warning]Cache folder path is retrieved for pip but doesn't exist on disk`
  并占用每仓库 10 GB 缓存配额（超限后 LRU 会挤掉 main 的 uv / cargo 条目）；
- `Cache pytest` / `Cache ruff` 属零收益缓存：CI 从不使用 `--lf` / `--ff`（`.pytest_cache`
  对执行速度无影响），ruff 全仓冷跑约 0.5 秒，且改任意测试 / Python 文件必然 miss 并
  新写一份条目；
- 反向断言真实缓存（uv / pre-commit / Playwright）仍在，防止以「把缓存全删光」的方式
  通过本门禁；`REQUIRED_WORKFLOWS` 与各文件的 uv 缓存下限同时防止文件改名或解析失败
  导致「零命中即全绿」的真空通过。

全部为 workflow YAML 的静态断言，不触发任何 CI 副作用。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"

# 必须被扫描到且必须含 setup-python / uv 缓存的 workflow（本缺陷的原始现场）。
REQUIRED_WORKFLOWS = ("ci_cd.yml", "docs-ci.yml", "flet-nightly.yml", "precommit-config-ci.yml")

# P2-4：ci_cd.yml 的 uv 缓存统一收入 .github/actions/setup-python-uv 复合 action，故主流水线
# 不再含内联 uv 缓存步骤，改以「启用缓存的复合 action 引用数」作为下限防成片删除。
SETUP_PYTHON_UV_ACTION = ACTIONS_DIR / "setup-python-uv" / "action.yml"
MIN_CI_CD_COMPOSITE_CACHE_JOBS = 9

ZERO_VALUE_CACHE_STEP_NAMES = frozenset({"cache pytest", "cache ruff"})
ZERO_VALUE_CACHE_PATH_MARKERS = (".pytest_cache", ".ruff_cache")


def _workflow_paths() -> list[Path]:
    paths = sorted(list(WORKFLOWS_DIR.glob("*.yml")) + list(WORKFLOWS_DIR.glob("*.yaml")))
    assert paths, f"{WORKFLOWS_DIR} 下未找到任何 workflow，缓存契约无法验证（fail-closed）"
    return paths


def _load_jobs(path: Path) -> dict[str, Any]:
    """BaseLoader 保留 `on` 字面键与纯字符串值（safe_load 会把 `on` 解析为布尔 True）。"""
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(data, dict), f"{path.name} 顶层应为 mapping（YAML 解析失败即门禁失败）"
    jobs = data.get("jobs")
    assert isinstance(jobs, dict) and jobs, f"{path.name} 缺少 jobs 块"
    return jobs


def _steps(job: Any) -> list[dict[str, Any]]:
    if not isinstance(job, dict):
        return []
    steps = job.get("steps")
    if not isinstance(steps, list):
        return []
    return [step for step in steps if isinstance(step, dict)]


def _iter_steps() -> list[tuple[Path, str, int, dict[str, Any]]]:
    collected: list[tuple[Path, str, int, dict[str, Any]]] = []
    for path in _workflow_paths():
        for job_id, job in _load_jobs(path).items():
            for index, step in enumerate(_steps(job)):
                collected.append((path, job_id, index, step))
    return collected


def _step_with(step: dict[str, Any]) -> dict[str, Any]:
    with_ = step.get("with")
    return with_ if isinstance(with_, dict) else {}


def _uses(step: dict[str, Any]) -> str:
    uses = step.get("uses")
    return uses if isinstance(uses, str) else ""


def test_required_workflows_are_scanned() -> None:
    """文件名/路径漂移时不得静默零命中（否则全部断言真空通过）。"""
    scanned = {path.name for path in _workflow_paths()}
    missing = sorted(set(REQUIRED_WORKFLOWS) - scanned)
    assert not missing, f"缺少必须扫描的 workflow: {missing}"


@pytest.mark.parametrize("workflow_name", REQUIRED_WORKFLOWS)
def test_required_workflow_has_setup_python_step(workflow_name: str) -> None:
    path = WORKFLOWS_DIR / workflow_name
    assert path.is_file(), f"{workflow_name} 不存在"
    setup_steps = [
        step
        for job in _load_jobs(path).values()
        for step in _steps(job)
        if _uses(step).startswith("actions/setup-python")
    ]
    assert setup_steps, f"{workflow_name} 未解析到任何 setup-python 步骤（解析失败或文件被改写）"


def test_setup_python_does_not_enable_pip_cache() -> None:
    """任何 setup-python 步骤都不得启用 pip 缓存（依赖走 uv 的 UV_CACHE_DIR）。"""
    offenders: list[str] = []
    for path, job_id, index, step in _iter_steps():
        if not _uses(step).startswith("actions/setup-python"):
            continue
        with_ = _step_with(step)
        cache = with_.get("cache")
        if cache is not None:
            offenders.append(f"{path.name}:{job_id} step#{index} cache={cache!r}")
        if "cache-dependency-path" in with_ and cache is None:
            # 只有 cache 存在时该键才有意义；孤立残留说明清理不彻底（动作会忽略并告警）。
            offenders.append(f"{path.name}:{job_id} step#{index} 残留孤立 cache-dependency-path")
    assert not offenders, "setup-python 不应启用 pip 缓存：\n" + "\n".join(offenders)


def test_no_zero_value_pytest_or_ruff_cache_steps() -> None:
    """`Cache pytest` / `Cache ruff` 步骤及其缓存目录不得再出现在任何 workflow。"""
    offenders: list[str] = []
    for path, job_id, index, step in _iter_steps():
        name = step.get("name")
        if isinstance(name, str) and name.strip().lower() in ZERO_VALUE_CACHE_STEP_NAMES:
            offenders.append(f"{path.name}:{job_id} step#{index} name={name!r}")
        if _uses(step).startswith("actions/cache"):
            cache_path = _step_with(step).get("path")
            if isinstance(cache_path, str) and any(marker in cache_path for marker in ZERO_VALUE_CACHE_PATH_MARKERS):
                offenders.append(f"{path.name}:{job_id} step#{index} path={cache_path!r}")
    assert not offenders, "零收益的 pytest / ruff 缓存不应再被缓存：\n" + "\n".join(offenders)


def _count_composite_cache_jobs(path: Path) -> int:
    """统计 job 中启用缓存的 setup-python-uv 复合 action 引用数（enable-cache 非 'false'）。"""
    count = 0
    for job in _load_jobs(path).values():
        for step in _steps(job):
            if not _uses(step).endswith("/setup-python-uv"):
                continue
            if str(_step_with(step).get("enable-cache", "true")) != "false":
                count += 1
    return count


def test_setup_python_uv_composite_houses_uv_cache() -> None:
    """P2-4：uv 缓存机制必须真实存在于复合 action（复合引用数下限的配套守卫）。"""
    assert SETUP_PYTHON_UV_ACTION.is_file(), f"缺少 {SETUP_PYTHON_UV_ACTION}（fail-closed）"
    text = SETUP_PYTHON_UV_ACTION.read_text(encoding="utf-8")
    assert "actions/cache@" in text, "复合 action 未包含 actions/cache 步骤（uv 缓存被删）"
    assert "UV_CACHE_DIR" in text, "复合 action 未显式设置 UV_CACHE_DIR"
    assert "cache-key-prefix" in text, "复合 action 的缓存键未使用 cache-key-prefix 输入"


def test_useful_caches_are_retained() -> None:
    """反向断言：uv / pre-commit / Playwright 真实缓存必须保留。"""
    uv_steps: dict[str, int] = {}
    pre_commit = 0
    playwright = 0
    for path, _job_id, _index, step in _iter_steps():
        if not _uses(step).startswith("actions/cache"):
            continue
        with_ = _step_with(step)
        cache_path = str(with_.get("path") or "")
        cache_key = str(with_.get("key") or "")
        if "uv-cache" in cache_path:
            uv_steps[path.name] = uv_steps.get(path.name, 0) + 1
        if cache_key.startswith("pre-commit-"):
            pre_commit += 1
        if cache_key.startswith("playwright-"):
            playwright += 1

    # 未抽取复合 action 的 workflow 仍以内联方式保留 uv 缓存。
    for name in ("docs-ci.yml", "flet-nightly.yml", "precommit-config-ci.yml"):
        assert uv_steps.get(name, 0) >= 1, f"{name} 丢失了显式 UV_CACHE_DIR 缓存"
    # ci_cd.yml 的 uv 缓存已收进复合 action：改以「启用缓存的复合引用数」作为下限。
    composite_cache_jobs = _count_composite_cache_jobs(WORKFLOWS_DIR / "ci_cd.yml")
    assert composite_cache_jobs >= MIN_CI_CD_COMPOSITE_CACHE_JOBS, (
        f"ci_cd.yml 仅剩 {composite_cache_jobs} 个启用缓存的 setup-python-uv 引用，"
        f"低于下限 {MIN_CI_CD_COMPOSITE_CACHE_JOBS}（疑似成片删除或改回无缓存安装）"
    )
    assert pre_commit >= 2, f"pre-commit hook 环境缓存仅剩 {pre_commit} 条"
    assert playwright >= 3, f"Playwright 浏览器缓存仅剩 {playwright} 条"
