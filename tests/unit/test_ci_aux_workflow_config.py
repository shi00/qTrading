"""P1-4：辅助工作流的缓存键、运行时版本与串行参数的静态契约。

守扩目标（检视 `reviews/CICID-reviews.md` §3 P1-4）：
- uv 缓存键中的 Python 版本必须与同 job 的 `actions/setup-python` 版本一致
  （历史缺陷：`docs-ci.yml` 已升 3.14 而键仍硬编码 py3.13，缓存永久错位）；
- `docs-ci.yml` 两个验证 job 与 `ci-aux-gate.yml` 的 `ci-meta-contract` 对齐 3.14，
  `docs-application-contracts` 采用与主 CI Linux 腿一致的键形以共享缓存条目；
- `precommit-config-ci.yml` 在全仓 `pre-commit run --all-files` 下设置 Node 堆上限、
  复用显式 `UV_CACHE_DIR` 缓存，不再每次冷下载；
- `flet-nightly.yml` 不启动无用 postgres service、E2E 步骤串行、依赖用 uv 锁定安装，
  并接入 uv 与 Playwright 浏览器缓存；
- `ci_cd.yml` 的 `e2e-sidecar-real-smoke` 不再每次都 `uv cache clean` 冷装。

全部为 workflow YAML 的静态断言，不触发任何 CI 副作用。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
DOCS_CI_PATH = WORKFLOWS_DIR / "docs-ci.yml"
AUX_GATE_PATH = WORKFLOWS_DIR / "ci-aux-gate.yml"
PRECOMMIT_PATH = WORKFLOWS_DIR / "precommit-config-ci.yml"
FLET_NIGHTLY_PATH = WORKFLOWS_DIR / "flet-nightly.yml"
CI_CD_PATH = WORKFLOWS_DIR / "ci_cd.yml"

# 主 CI Linux 腿的 uv 缓存键（requirements 三件套哈希）。与 ci_cd.yml 保持一致即可跨
# workflow 命中同一条目，是本文件对 docs-ci / precommit / flet-nightly 的共同期望值。
MAIN_LINUX_UV_CACHE_KEY = (
    "uv-linux-py3.14-${{ hashFiles('requirements.txt', 'requirements-optional.txt', 'requirements-dev.txt') }}"
)

# 缓存键中的 py 版本片段（py3.14 / py314 两种写法并存于本仓）。
_CACHE_KEY_PY_RE = re.compile(r"-py(\d+(?:\.\d+)?)-")

SERIAL_E2E_FLAGS = ('-o addopts=""', "-p no:xdist", "-p no:randomly")


def _load_yaml(path: Path) -> dict[str, Any]:
    """BaseLoader 保留 `on` 字面键与纯字符串值（safe_load 会把 on 解析为布尔 True）。"""
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(data, dict), f"{path.name} 顶层应为 mapping"
    return data


def _jobs(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    jobs = data.get("jobs")
    assert isinstance(jobs, dict), "缺少 jobs 块"
    return {name: job for name, job in jobs.items() if isinstance(job, dict)}


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps")
    assert isinstance(steps, list), "job 缺少 steps"
    return [step for step in steps if isinstance(step, dict)]


def _step_by_name(job: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [step for step in _steps(job) if step.get("name") == name]
    assert len(matches) == 1, f"应恰好有一个步骤 {name}，实际 {len(matches)}"
    return matches[0]


def _setup_python_versions(job: dict[str, Any]) -> set[str]:
    versions: set[str] = set()
    steps = job.get("steps")
    if not isinstance(steps, list):
        return versions  # `uses:` 型 reusable workflow job 没有 steps
    for step in steps:
        if not isinstance(step, dict):
            continue
        uses = step.get("uses", "")
        if isinstance(uses, str) and uses.startswith("actions/setup-python"):
            version = (step.get("with") or {}).get("python-version")
            if isinstance(version, str) and version and "${{" not in version:
                versions.add(version)
    return versions


def _normalize_python_token(token: str) -> str:
    """`py3.14` 与 `py314` 均归一化为 `3.14`。"""
    return token if "." in token else f"{token[0]}.{token[1:]}"


def _cache_key_python_versions(job: dict[str, Any]) -> set[str]:
    versions: set[str] = set()
    for step in _steps(job):
        key = (step.get("with") or {}).get("key")
        if not isinstance(key, str):
            continue
        versions.update(_normalize_python_token(match) for match in _CACHE_KEY_PY_RE.findall(key))
    return versions


def _uv_cache_step(job: dict[str, Any]) -> dict[str, Any]:
    """返回 job 内缓存 uv 构建缓存的 actions/cache 步骤。"""
    matches = [
        step
        for step in _steps(job)
        if isinstance(step.get("uses"), str)
        and step["uses"].startswith("actions/cache")
        and (step.get("with") or {}).get("key", "").startswith("uv-")
    ]
    assert len(matches) == 1, f"应恰好有一个 uv 缓存步骤，实际 {len(matches)}"
    return matches[0]


def _all_run_text(job: dict[str, Any]) -> str:
    return "\n".join(step["run"] for step in _steps(job) if isinstance(step.get("run"), str))


def _executed_shell_lines(job: dict[str, Any]) -> list[str]:
    """job 内真实执行的 shell 行（去掉以 `#` 开头的注释行，避免注释里的命令文本被误判）。"""
    lines: list[str] = []
    for raw in _all_run_text(job).splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


@pytest.mark.parametrize("workflow_path", sorted(WORKFLOWS_DIR.glob("*.yml")), ids=lambda path: path.name)
def test_uv_cache_key_python_version_matches_setup_python(workflow_path: Path) -> None:
    """同一 job 内，uv 缓存键的 py 版本必须与 setup-python 版本一致（P1-4 错位缺陷兜底）。

    键里用 `${{ matrix.python-version }}` 等表达式的 job 跳过：动态键无法静态求值，
    由其 matrix 定义保证一致。
    """
    for job_id, job in _jobs(_load_yaml(workflow_path)).items():
        setup_versions = _setup_python_versions(job)
        if len(setup_versions) != 1:
            continue
        expected = setup_versions.pop()
        mismatched = _cache_key_python_versions(job) - {expected}
        assert not mismatched, (
            f"{workflow_path.name} job `{job_id}`: uv 缓存键写死 py{sorted(mismatched)}，"
            f"但 setup-python 为 {expected}（缓存条目错位）"
        )


def _job_of(path: Path, job_id: str) -> dict[str, Any]:
    """读取指定 workflow 的单个 job（YAML 解析只读，无副作用）。"""
    return _jobs(_load_yaml(path))[job_id]


def _ci_cd_composite_cache_prefixes() -> set[str]:
    """ci_cd.yml 中所有 setup-python-uv 复合步骤携带的 cache-key-prefix（P2-4）。"""
    prefixes: set[str] = set()
    for job in _jobs(_load_yaml(CI_CD_PATH)).values():
        for step in _steps(job):
            uses = step.get("uses")
            if isinstance(uses, str) and uses.endswith("/setup-python-uv"):
                prefixes.add(str((step.get("with") or {}).get("cache-key-prefix", "")))
    return prefixes


class TestDocsCiWorkflow:
    def test_docs_static_runs_on_python_314_with_matching_cache_key(self) -> None:
        job = _job_of(DOCS_CI_PATH, "docs-static")
        assert _setup_python_versions(job) == {"3.14"}
        cache_with = _uv_cache_step(job)["with"]
        assert cache_with["key"].startswith("uv-windows-py3.14-docs-")
        assert "uv-windows-py3.14-docs-" in cache_with["restore-keys"]

    def test_application_contracts_job_shares_main_ci_cache_entry(self) -> None:
        job = _job_of(DOCS_CI_PATH, "docs-application-contracts")
        assert _setup_python_versions(job) == {"3.14"}
        cache_with = _uv_cache_step(job)["with"]
        assert cache_with["key"] == MAIN_LINUX_UV_CACHE_KEY
        assert "uv-linux-py3.14-" in cache_with["restore-keys"]
        # 主 CI 必须真的存在同一条键，否则「共享条目」只是自说自话。P2-4 起主 CI 的 uv
        # 缓存统一由 setup-python-uv 复合 action 承载，故改断言「有 job 以同一前缀调用它」。
        main_prefix = MAIN_LINUX_UV_CACHE_KEY.split("-${{", 1)[0]
        prefixes = _ci_cd_composite_cache_prefixes()
        assert main_prefix in prefixes, (
            f"主 CI 未以 {main_prefix} 前缀调用 setup-python-uv（缓存条目无法与 docs-ci 共享）"
        )

    def test_meta_contract_job_is_on_python_314(self) -> None:
        job = _job_of(AUX_GATE_PATH, "ci-meta-contract")
        assert _setup_python_versions(job) == {"3.14"}


class TestPrecommitConfigWorkflow:
    def test_node_heap_limit_covers_all_files_pyright(self) -> None:
        env = _job_of(PRECOMMIT_PATH, "precommit-config-smoke").get("env") or {}
        assert env.get("NODE_OPTIONS") == "--max-old-space-size=8192"

    def test_uv_cache_is_explicit_and_reused(self) -> None:
        job = _job_of(PRECOMMIT_PATH, "precommit-config-smoke")
        env = job.get("env") or {}
        assert env.get("UV_CACHE_DIR") == "/tmp/uv-cache"
        cache_with = _uv_cache_step(job)["with"]
        assert cache_with["path"] == env["UV_CACHE_DIR"]
        assert cache_with["key"] == MAIN_LINUX_UV_CACHE_KEY

    def test_runs_on_python_314(self) -> None:
        assert _setup_python_versions(_job_of(PRECOMMIT_PATH, "precommit-config-smoke")) == {"3.14"}


class TestFletNightlyWorkflow:
    def test_embedded_mode_has_no_postgres_service(self) -> None:
        job = _job_of(FLET_NIGHTLY_PATH, "flet-compatibility-check")
        assert "services" not in job, "embedded 模式下 postgres service 全程无用，不应声明容器"

    def test_both_e2e_steps_are_serial(self) -> None:
        job = _job_of(FLET_NIGHTLY_PATH, "flet-compatibility-check")
        for name in ("Run screener anchor smoke E2E (serial)", "Run anchor E2E (navigation)"):
            run = _step_by_name(job, name)["run"]
            for flag in SERIAL_E2E_FLAGS:
                assert flag in run, f"{name} 缺少串行参数 {flag}（xdist 多 worker 会并发拉起 sidecar）"

    def test_pytest_playwright_is_pinned_via_uv(self) -> None:
        job = _job_of(FLET_NIGHTLY_PATH, "flet-compatibility-check")
        install_run = _step_by_name(job, "Install dependencies")["run"]
        assert "uv pip install --system pytest-playwright==0.8.0" in install_run
        # 未锁版本的裸 pip 安装会把日检钉在未来版本上（playwright 本身已由 requirements-optional.txt 提供）。
        assert not re.search(r"^\s*pip install playwright\b", install_run, flags=re.MULTILINE)

    def test_uv_and_playwright_caches_are_wired(self) -> None:
        job = _job_of(FLET_NIGHTLY_PATH, "flet-compatibility-check")
        assert (job.get("env") or {}).get("UV_CACHE_DIR") == "/tmp/uv-cache"
        assert _uv_cache_step(job)["with"]["key"] == MAIN_LINUX_UV_CACHE_KEY
        browser_cache = _step_by_name(job, "Cache Playwright Browsers")["with"]
        assert browser_cache["path"] == "~/.cache/ms-playwright"
        assert browser_cache["key"] == "playwright-${{ runner.os }}-chromium-${{ env.PLAYWRIGHT_VERSION }}"

    def test_runs_on_python_314(self) -> None:
        assert _setup_python_versions(_job_of(FLET_NIGHTLY_PATH, "flet-compatibility-check")) == {"3.14"}


class TestE2eSidecarRealSmokeWorkflow:
    def test_uv_cache_is_wired_without_cleaning(self) -> None:
        # P2-4：uv 缓存改由 setup-python-uv 复合 action 承载，此处断言其输入而非内联步骤。
        job = _job_of(CI_CD_PATH, "e2e-sidecar-real-smoke")
        env = job.get("env") or {}
        assert env.get("UV_CACHE_DIR") == "D:\\tmp\\uv-cache"
        composite_steps = [
            step
            for step in _steps(job)
            if isinstance(step.get("uses"), str) and step["uses"].endswith("/setup-python-uv")
        ]
        assert len(composite_steps) == 1, f"应恰好有一个 setup-python-uv 复合步骤，实际 {len(composite_steps)}"
        with_ = composite_steps[0].get("with") or {}
        assert str(with_.get("cache-key-prefix", "")).startswith("uv-windows-py314"), with_
        assert str(with_.get("enable-cache", "true")) != "false", "e2e-sidecar-real-smoke 必须启用 uv 缓存"
        cleaning = [line for line in _executed_shell_lines(job) if line.startswith("uv cache clean")]
        assert not cleaning, f"清理 uv 缓存会让每次发版冷装并写入空缓存条目：{cleaning}"
