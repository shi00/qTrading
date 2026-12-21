"""本地 pre-commit 必须覆盖两份独立质量基线（P2-4）。

回归背景：``redline-check`` 的 ``files`` 只监听 ``redlines-baseline.json``，而同一脚本下
新增的两份独立基线（``--kind suppression`` / ``--kind complexity``）长期只由 CI 常驻
``coverage-ratchet-guard`` 守护——本地提交新增 ``# noqa`` 或手改坏这两份 JSON 时没有任何
hook 触发，只能等 CI 报红后返工。

用例只读解析 ``.pre-commit-config.yaml`` 的 ``files`` 正则与 ``entry``，不执行 hook：
断言「两份基线被至少一个 hook 命中」「命中的 hook 走 ``--kind ... --check`` 实测校验」
「被守护的输入（生产代码 / ``tests/`` / ``pyproject.toml``）同样命中」「无关路径不命中」。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
PRECOMMIT_PATH = REPO_ROOT / ".pre-commit-config.yaml"

SUPPRESSIONS_BASELINE = "suppressions-baseline.json"
COMPLEXITY_BASELINE = "complexity-baseline.json"


def _local_hooks() -> list[dict[str, Any]]:
    """``repo: local`` 下的 hook 定义列表（本仓库全部 hook 都在 local repo）。"""
    config = yaml.safe_load(PRECOMMIT_PATH.read_text(encoding="utf-8"))
    hooks: list[dict[str, Any]] = []
    for repo in config["repos"]:
        if repo.get("repo") == "local":
            hooks.extend(repo.get("hooks") or [])
    return hooks


def _hooks_matching(path: str) -> list[dict[str, Any]]:
    """命中给定仓库内相对路径的 hook（无 ``files`` 过滤的 hook 视为全量命中）。"""
    matched: list[dict[str, Any]] = []
    for hook in _local_hooks():
        pattern = hook.get("files")
        if pattern is None or re.search(pattern, path):
            matched.append(hook)
    return matched


def _kind_hooks(path: str, kind: str) -> list[dict[str, Any]]:
    return [hook for hook in _hooks_matching(path) if f"--kind {kind}" in str(hook.get("entry", ""))]


@pytest.mark.parametrize(
    ("baseline", "kind"), [(SUPPRESSIONS_BASELINE, "suppression"), (COMPLEXITY_BASELINE, "complexity")]
)
def test_baseline_change_triggers_kind_check(baseline: str, kind: str) -> None:
    """改动基线文件本身必须触发对应 ``--kind ... --check``（手改坏 JSON 的秒级提示）。"""
    hooks = _kind_hooks(baseline, kind)
    assert hooks, f"{baseline} 未命中任何 `--kind {kind}` hook（本地手改坏基线无法即时暴露）"
    for hook in hooks:
        assert "--check" in str(hook["entry"]), f"{hook['id']} 必须走 --check 实测校验，而非仅 schema 自检"
        assert hook.get("language") == "system", f"{hook['id']} 应复用系统解释器，避免引入重型 hook 环境"
        assert hook.get("pass_filenames") is False, f"{hook['id']} 须扫描全量输入，不得只读暂存文件名"


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("core/utils/helper.py", "suppression"),
        ("services/app_service.py", "suppression"),
        ("tests/unit/test_demo.py", "suppression"),
        ("pyproject.toml", "suppression"),
        ("data/dao/sample_dao.py", "complexity"),
        ("config.py", "complexity"),
    ],
)
def test_guarded_inputs_trigger_kind_check(path: str, kind: str) -> None:
    """新增压制 / 复杂度恶化的真实输入路径必须命中对应 hook（否则本地完全不触发）。"""
    assert _kind_hooks(path, kind), f"{path} 变更不会触发 `--kind {kind}` hook"


@pytest.mark.parametrize("path", ["docs/guides/ci-cd.md", "README.md", "tests/weak_assertion_baseline.json"])
def test_unrelated_paths_do_not_trigger_kind_check(path: str) -> None:
    """纯文档 / 其它基线改动不得触发实测扫描（避免每次文档提交多付一次全仓扫描）。"""
    triggered = [hook["id"] for hook in _hooks_matching(path) if "--kind" in str(hook.get("entry", ""))]
    assert triggered == [], f"{path} 不应触发 {triggered}"
