"""CI 流水线 SBOM 单点生成契约（P1-2）。

守护目标：
- 流水线 SBOM 只生成一份：``anchore/sbom-action`` 在 ``ci_cd.yml`` 中只允许出现在单实例 job
  ``ci-checks-static``（matrix 仅 ``3.14`` 一个值）与发行链路 ``build-windows``；单测分片 job
  ``ci-checks`` 内不得再出现任何 SBOM 步骤。此前三个 SBOM 步骤位于 4 分片 matrix job，
  每个分片各跑一次 action（其默认 ``upload-artifact`` 各传一份）、再各传一份同名工件，
  一次 run 产出 8 份重复制品。
- ``anchore/sbom-action`` 步骤必须显式 ``upload-artifact: false``：默认 true 会以 action 自行
  拼接的工件名再上传一份，与紧随其后的 ``actions/upload-artifact`` 构成同一份 SBOM 的双重上传。
- fallback 步骤硬编码的 ``SYFT_VERSION`` 必须等于 action pin 对应版本运行时实际下载的 syft；
  升级 action 时必须同步本文件的 ``ACTION_PIN_TO_SYFT`` 映射（漂移守卫）。
- ``Generate SBOM`` / fallback / 上传三步的既有语义（``id: sbom`` / ``if: always()`` /
  ``continue-on-error`` / 不附 release asset / 工件名）不得在迁移中丢失。

测试只读解析真实 workflow 文件（``yaml.safe_load`` + 原文正则），不做宽松存在性判断。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.meta]

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci_cd.yml"

SBOM_JOB = "ci-checks-static"
SHARDED_UNIT_JOB = "ci-checks"
RELEASE_JOB = "build-windows"
SBOM_ACTION = "anchore/sbom-action"
SBOM_STEP_NAME = "Generate SBOM"
SBOM_FALLBACK_STEP_NAME = "Generate SBOM (fallback via GitHub API asset download)"
SBOM_UPLOAD_STEP_NAME = "Upload SBOM artifact"
SBOM_ARTIFACT_NAME = "sbom-ci-checks-${{ matrix.python-version }}"
SBOM_SOURCE_FILE = "sbom-ci-checks.cdx.json"

# action pin 注释（``uses: anchore/sbom-action@<sha>  # vX.Y.Z``）→ 该版本运行时下载的 syft 版本。
# 升级 anchore/sbom-action 时必须同时改本映射与 ci_cd.yml fallback 的 SYFT_VERSION。
ACTION_PIN_TO_SYFT = {"v0.24.4": "v1.57.2"}

_USES_PIN_RE = re.compile(r"uses:\s+anchore/sbom-action@([0-9a-f]{40})\s+#\s*(v\d+\.\d+\.\d+)")


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "ci_cd.yml 顶层应为 mapping"
    assert isinstance(data.get("jobs"), dict), "ci_cd.yml 缺少 jobs 块"
    return data


def _steps(workflow: dict[str, Any], job_name: str) -> list[dict[str, Any]]:
    assert job_name in workflow["jobs"], f"ci_cd.yml 缺少 job: {job_name}"
    steps = workflow["jobs"][job_name].get("steps")
    assert isinstance(steps, list) and steps, f"job `{job_name}` 缺少 steps"
    return steps


def _step(workflow: dict[str, Any], job_name: str, step_name: str) -> dict[str, Any]:
    matches = [step for step in _steps(workflow, job_name) if step.get("name") == step_name]
    assert len(matches) == 1, f"job `{job_name}` 应恰有一个 `{step_name}` 步骤，实际 {len(matches)}"
    return matches[0]


def _sbom_step_owners(workflow: dict[str, Any]) -> dict[str, list[str]]:
    """job → 该 job 内全部 SBOM 相关步骤名（action 引用或三个受控步骤名）。"""
    owners: dict[str, list[str]] = {}
    for job_name, job in workflow["jobs"].items():
        for step in job.get("steps") or []:
            uses = str(step.get("uses", ""))
            name = str(step.get("name", ""))
            if SBOM_ACTION in uses or name in (SBOM_STEP_NAME, SBOM_FALLBACK_STEP_NAME, SBOM_UPLOAD_STEP_NAME):
                owners.setdefault(job_name, []).append(name)
    return owners


def test_sbom_step_lives_in_single_instance_job_and_release_job_only(workflow: dict[str, Any]) -> None:
    """SBOM 生成点只允许两处：流水线单点（ci-checks-static）与发行链路（build-windows）。"""
    owners = _sbom_step_owners(workflow)

    assert set(owners) == {SBOM_JOB, RELEASE_JOB}, (
        f"SBOM 步骤出现在非预期 job（重复生成的来源）: {sorted(owners)}，只允许 {SBOM_JOB} 与 {RELEASE_JOB}"
    )
    assert owners[SBOM_JOB] == [SBOM_STEP_NAME, SBOM_FALLBACK_STEP_NAME, SBOM_UPLOAD_STEP_NAME], (
        f"{SBOM_JOB} 的 SBOM 步骤集合被改动: {owners[SBOM_JOB]}"
    )
    assert owners[RELEASE_JOB] == [SBOM_STEP_NAME], f"{RELEASE_JOB} 只应有一个发行 SBOM 步骤: {owners[RELEASE_JOB]}"


def test_sharded_unit_job_has_no_sbom_steps(workflow: dict[str, Any]) -> None:
    """4 分片 matrix job 内不得再有任何 SBOM 步骤（每分片各跑一次即产生重复制品）。"""
    steps = _steps(workflow, SHARDED_UNIT_JOB)

    shard = ((workflow["jobs"][SHARDED_UNIT_JOB].get("strategy") or {}).get("matrix") or {}).get("shard")
    assert isinstance(shard, list) and len(shard) > 1, (
        f"{SHARDED_UNIT_JOB} 应仍是多分片 matrix job（否则本断言失去意义），实际 shard={shard!r}"
    )

    offenders = [
        str(step.get("name"))
        for step in steps
        if SBOM_ACTION in str(step.get("uses", ""))
        or str(step.get("name")) in (SBOM_STEP_NAME, SBOM_FALLBACK_STEP_NAME, SBOM_UPLOAD_STEP_NAME)
    ]
    assert not offenders, f"{SHARDED_UNIT_JOB} 内仍残留 SBOM 步骤（会按分片重复生成）: {offenders}"


def test_sbom_steps_keep_semantics_after_migration(workflow: dict[str, Any]) -> None:
    """迁移不得改变三步的条件/权限语义与制品名。"""
    steps = _steps(workflow, SBOM_JOB)
    primary = _step(workflow, SBOM_JOB, SBOM_STEP_NAME)
    fallback = _step(workflow, SBOM_JOB, SBOM_FALLBACK_STEP_NAME)
    upload = _step(workflow, SBOM_JOB, SBOM_UPLOAD_STEP_NAME)

    assert primary["id"] == "sbom", "主步骤必须保留 id: sbom（fallback 以 steps.sbom.outcome 判定）"
    assert primary["if"] == "always()", "主步骤必须 if: always() 覆盖前置步骤失败路径"
    assert primary["continue-on-error"] is True, "SBOM 失败不得阻断门禁 job（由 fallback 兜底）"
    assert primary["with"]["upload-release-assets"] is False, "job 仅有 contents: read，不得上传 release asset"

    assert fallback["if"] == "always() && steps.sbom.outcome == 'failure'", "fallback 只能接管主步骤失败"
    assert upload["if"] == "always()", "上传步骤必须 if: always() 覆盖 fallback 失败路径"
    assert upload["with"]["name"] == SBOM_ARTIFACT_NAME, f"制品名被改动: {upload['with']['name']!r}"
    assert upload["with"]["path"] == SBOM_SOURCE_FILE, f"上传路径被改动: {upload['with']['path']!r}"

    indexes = [step.get("name") for step in steps]
    assert (
        indexes.index(SBOM_STEP_NAME) < indexes.index(SBOM_FALLBACK_STEP_NAME) < indexes.index(SBOM_UPLOAD_STEP_NAME)
    ), "三步顺序必须为 主步骤 → fallback → 上传"


def test_primary_step_disables_builtin_artifact_upload(workflow: dict[str, Any]) -> None:
    """action 自带的工件上传必须显式关闭，否则与 upload-artifact 形成双重上传。"""
    with_block = _step(workflow, SBOM_JOB, SBOM_STEP_NAME)["with"]

    assert "upload-artifact" in with_block, "必须显式声明 upload-artifact（默认 true 会再上传一份不可控命名的工件）"
    assert with_block["upload-artifact"] is False, (
        f"upload-artifact 必须为 false，实际 {with_block['upload-artifact']!r}"
    )


def test_fallback_syft_version_matches_action_pin(workflow: dict[str, Any]) -> None:
    """fallback 的 SYFT_VERSION 必须等于 action pin 映射的 syft 版本（版本漂移守卫）。"""
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    pins = _USES_PIN_RE.findall(raw)
    assert pins, "未找到 `uses: anchore/sbom-action@<sha>  # vX.Y.Z` 形式的 pin 注释"

    pin_versions = {comment for _, comment in pins}
    assert len(pin_versions) == 1, f"同一 action 出现多个 pin 注释版本: {sorted(pin_versions)}"
    [pin_version] = pin_versions
    assert pin_version in ACTION_PIN_TO_SYFT, (
        f"action pin 已升级到 {pin_version}，须同步本测试的 ACTION_PIN_TO_SYFT 映射与 fallback SYFT_VERSION"
    )

    fallback_env = _step(workflow, SBOM_JOB, SBOM_FALLBACK_STEP_NAME).get("env") or {}
    assert fallback_env.get("SYFT_VERSION") == ACTION_PIN_TO_SYFT[pin_version], (
        f"fallback SYFT_VERSION 必须等于 action {pin_version} 的 syft 版本 "
        f"{ACTION_PIN_TO_SYFT[pin_version]}，实际 {fallback_env.get('SYFT_VERSION')!r}"
    )
