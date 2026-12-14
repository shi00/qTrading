"""P2-4：setup-python-uv 复合 action 抽取的 fail-closed 契约。

守护目标（检视 `reviews/CICID-reviews.md` §3 P2-4）：

- ci_cd.yml 中「setup-python → setup-uv（enable-cache: false）→ actions/cache（UV_CACHE_DIR）
  → uv pip install --system -r …」的 35 行样板曾重复 12 次以上，P1-4 / P2-1 已分别修正过其中
  两处漂移即为例证。抽取为 `.github/actions/setup-python-uv` 后，必须满足：
  1. 复合 action 真实存在、为 composite，且内部外部 `uses` 全部固定到 40 位 commit SHA；
  2. 复合 action 真正承载 uv 缓存机制（显式 UV_CACHE_DIR、cache-key-prefix 键、enable-cache 门）；
  3. ci_cd.yml 中除真实特殊差异的少量白名单 job 外，不得再出现内联「Python+uv+装 requirements」
     样板（新增 job 必须复用复合 action，禁止复制样板）；
  4. 复合 action 被至少 N 个 job 引用（防「删样板 = 删安装」的真空通过）。

测试只读解析 YAML 文本，不执行 workflow / action、不访问网络。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.meta]

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_CD_PATH = REPO_ROOT / ".github" / "workflows" / "ci_cd.yml"
ACTION_PATH = REPO_ROOT / ".github" / "actions" / "setup-python-uv" / "action.yml"

# 抽取后仍以内联「Python+uv+装 requirements」样板存在的 job：仅有真实特殊差异者。
# - build-windows：PyInstaller 构建，含 CUDA wheel 装/卸、CMAKE_ARGS、--only-binary 回退，
#   逻辑不可复用，属「保留少量额外步骤」的合法特例（见任务「明确不做」）。
ALLOWED_INLINE_BOILERPLATE_JOBS = frozenset({"build-windows"})
# 复合 action 至少被这些数量的 job 引用（当前 11 个；低于阈值即视为抽样被回退）。
MIN_COMPOSITE_JOB_REFS = 11
# 复合 action 必须存在的关键外部引用（删除任一步骤都会丢失等价语义）。
REQUIRED_ACTION_USES = (
    "actions/setup-python@",
    "astral-sh/setup-uv@",
    "actions/cache@",
)

_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")


def _load(path: Path) -> dict[str, Any]:
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(data, dict), f"{path.name} 顶层应为 mapping"
    return data


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps")
    return [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []


def _uses_values(job: dict[str, Any]) -> list[str]:
    return [str(step.get("uses")) for step in _steps(job) if isinstance(step.get("uses"), str)]


def _job_text(job: dict[str, Any]) -> str:
    """job 内全部 run / uses 文本（用于检测内联样板）。"""
    chunks: list[str] = []
    for step in _steps(job):
        if isinstance(step.get("uses"), str):
            chunks.append(step["uses"])
        if isinstance(step.get("run"), str):
            chunks.append(step["run"])
    return "\n".join(chunks)


def find_inline_boilerplate_jobs(jobs: dict[str, Any]) -> set[str]:
    """返回仍内联「setup-uv + uv pip install --system -r」样板的 job id 集合。

    供真实仓库断言与 fail-closed 反例共用：任何 job 只要同时含内联 setup-uv 与
    `uv pip install --system -r`，即视为复制了样板（应改用复合 action）。
    """
    offenders: set[str] = set()
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            continue
        uses = _uses_values(job)
        text = _job_text(job)
        has_inline_uv = any(u.startswith("astral-sh/setup-uv") for u in uses)
        has_inline_req = "uv pip install --system -r " in text
        if has_inline_uv and has_inline_req:
            offenders.add(job_id)
    return offenders


def _count_composite_refs(jobs: dict[str, Any]) -> int:
    return sum(
        1
        for job in jobs.values()
        if isinstance(job, dict) and any(u.endswith("/setup-python-uv") for u in _uses_values(job))
    )


def test_composite_action_exists_and_is_composite() -> None:
    assert ACTION_PATH.is_file(), f"缺少 {ACTION_PATH}（fail-closed）"
    data = _load(ACTION_PATH)
    runs = data.get("runs")
    assert isinstance(runs, dict) and runs.get("using") == "composite", "action 必须为 composite"
    inputs = data.get("inputs") or {}
    assert "python-version" in inputs and inputs["python-version"].get("required") == "true", (
        "python-version 必须为必填输入"
    )
    # 关键输入存在，保证各 job 的差异化参数（requirements / extras / 缓存键 / 启用缓存）可表达。
    for name in ("requirements", "extras", "cache-key-prefix", "uv-cache-dir", "enable-cache"):
        assert name in inputs, f"复合 action 缺少输入 `{name}`"


def test_composite_action_keeps_pinned_setup_uv_cache_steps() -> None:
    """复合 action 必须保留 setup-python / setup-uv / actions/cache 三个关键外部步骤。"""
    uses_values = [
        str(step.get("uses"))
        for step in (_load(ACTION_PATH).get("runs") or {}).get("steps", [])
        if isinstance(step, dict) and isinstance(step.get("uses"), str)
    ]
    missing = [prefix for prefix in REQUIRED_ACTION_USES if not any(u.startswith(prefix) for u in uses_values)]
    assert not missing, f"复合 action 缺少关键引用: {missing}（实际: {uses_values}）"


def test_composite_action_inline_uses_are_sha_pinned() -> None:
    """复合 action 内部外部 uses 必须固定到 40 位 commit SHA（与全仓 pin 门禁一致）。"""
    mutable: list[str] = []
    for step in (_load(ACTION_PATH).get("runs") or {}).get("steps", []):
        if not isinstance(step, dict):
            continue
        uses = step.get("uses")
        if not isinstance(uses, str) or uses.startswith("./") or uses.startswith("docker://"):
            continue
        ref = uses.rsplit("@", 1)[1] if "@" in uses else ""
        if not _COMMIT_SHA_RE.fullmatch(ref):
            mutable.append(uses)
    assert not mutable, f"复合 action 存在可变 ref 引用: {mutable}"


def test_composite_action_sets_uv_cache_dir_and_keyed_cache() -> None:
    """复合 action 必须显式设置 UV_CACHE_DIR，并以 cache-key-prefix 构造缓存键。"""
    text = ACTION_PATH.read_text(encoding="utf-8")
    assert "UV_CACHE_DIR" in text, "复合 action 未设置 UV_CACHE_DIR（缓存路径将漂移）"
    assert "inputs.cache-key-prefix" in text, "缓存键未使用 cache-key-prefix 输入"
    assert "enable-cache" in text, "缺少 enable-cache 门（无法表达无缓存 job）"
    # enable-cache: false 的 setup-uv 必须仍禁用自带缓存（与全仓口径一致）。
    assert "enable-cache: false" in text, "setup-uv 必须保持禁用自带缓存"


def test_ci_cd_inline_boilerplate_only_in_whitelisted_jobs() -> None:
    """ci_cd.yml 不得再出现内联样板（白名单外的 job 一律视为复制了样板）。"""
    jobs = _load(CI_CD_PATH).get("jobs") or {}
    offenders = find_inline_boilerplate_jobs(jobs) - ALLOWED_INLINE_BOILERPLATE_JOBS
    assert not offenders, (
        f"以下 job 仍内联复制 Python+uv 安装样板（应改用 ./.github/actions/setup-python-uv）: {sorted(offenders)}"
    )


def test_ci_cd_composite_is_referenced_by_enough_jobs() -> None:
    """复合 action 引用数不得低于下限（防「删样板 = 删安装」的真空通过）。"""
    jobs = _load(CI_CD_PATH).get("jobs") or {}
    refs = _count_composite_refs(jobs)
    assert refs >= MIN_COMPOSITE_JOB_REFS, (
        f"仅 {refs} 个 job 引用 setup-python-uv，低于下限 {MIN_COMPOSITE_JOB_REFS}（疑似回退到内联样板）"
    )


def test_new_inline_boilerplate_job_would_be_rejected() -> None:
    """fail-closed 反例：新增带内联样板的 job 必须被检测器标红（防真空通过）。"""
    synthetic = {
        "new-boilerplate-job": {
            "steps": [
                {"uses": "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0"},
                {"uses": "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951"},
                {"run": "uv pip install --system -r requirements.txt"},
            ]
        },
        "compliant-job": {
            "steps": [
                {"uses": "./.github/actions/setup-python-uv", "with": {"python-version": "3.14"}},
            ]
        },
    }
    offenders = find_inline_boilerplate_jobs(synthetic)
    assert "new-boilerplate-job" in offenders, "检测器未识别出内联样板（门禁失效）"
    assert "compliant-job" not in offenders, "复用复合 action 的 job 不应被误判"
