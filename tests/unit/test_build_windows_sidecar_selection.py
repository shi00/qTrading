"""D18-A01：build-windows 的 sidecar Release 选择必须结构化、分页、共享且 fail-closed。

原实现解析 ``gh release list`` 人类表格的第一列（实际是 NAME 而非 TAG），两个 embedded
矩阵腿各自查询，且以 ``--limit 100`` 当全量。本测试守护：唯一 resolve job 经分页 REST API
读取全部 Release、用显式 JSON 过滤（精确 ``sidecar-v`` 前缀、排除 draft/prerelease）并稳定
排序取最新；两个 embedded 变体消费同一份输出；失败不静默、不把“未在前 100 项”当不存在。

新增依赖只落在 build-windows（其 needs 增加只读的 resolve job），CI Gate 的 required
job 集合不变；resolve 失败会让 build-windows 因 needs 未成功而跳过，进而 release-windows
跳过，保持 fail-closed。
"""

from __future__ import annotations
from pathlib import Path
from typing import Any

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW_PATH = PROJECT_ROOT / ".github" / "workflows" / "ci_cd.yml"

RESOLVE_JOB = "resolve-sidecar-release"
BUILD_JOB = "build-windows"
SELECT_STEP = "Select latest stable sidecar-v* release via paginated REST API"
DOWNLOAD_STEP = "Download sidecar binary (embedded variants only, Phase 5)"

# R04 后续会话需要的选择结果契约（tag / release 身份 / target commit / 资产名与摘要）。
R04_OUTPUTS = {
    "tag",
    "release_id",
    "target_commitish",
    "target_commit",
    "binary_asset_name",
    "binary_asset_digest",
    "sha256sums_asset_name",
    "sha256sums_asset_digest",
}


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    """加载 CI workflow 的 YAML 结构（仅解析，不执行）。"""
    return yaml.safe_load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def resolve_job(workflow: dict[str, Any]) -> dict[str, Any]:
    return workflow["jobs"][RESOLVE_JOB]


@pytest.fixture(scope="module")
def build_job(workflow: dict[str, Any]) -> dict[str, Any]:
    return workflow["jobs"][BUILD_JOB]


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    """按 step name 获取 workflow step 定义。"""
    for step in job["steps"]:
        if step.get("name") == name:
            return step
    raise AssertionError(f"job 缺少 step：{name}")


def test_selection_uses_paginated_rest_api_with_explicit_json(
    resolve_job: dict[str, Any],
) -> None:
    """选择必须分页读取 REST API 并显式解析 JSON，不解析人类表格、不以 limit 当全量。"""
    script = _step(resolve_job, SELECT_STEP)["run"]

    assert "gh api --paginate" in script, "未使用分页 REST API 读取 Release"
    assert "releases?per_page=100" in script, "未指定联系人可读的 releases 端点"
    assert "jq -s" in script, "未用 jq 显式合并/解析分页 JSON"
    assert "gh release list" not in script, "仍在使用 gh release list 人类输出"
    assert "--limit 100" not in script, "仍以 limit 当全量"


def test_workflow_no_longer_parses_human_readable_release_table() -> None:
    """整个 workflow 不再解析 gh 人类表格第一列（第一列是 NAME，不是 TAG）。"""
    text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")

    assert "gh release list" not in text, "workflow 仍在使用 gh release list"
    assert '-split "`t"' not in text, "workflow 仍按制表符解析人类表格"


def test_selection_filters_exact_prefix_and_excludes_draft_pre_release(
    resolve_job: dict[str, Any],
) -> None:
    """精确 ``sidecar-vX.Y.Z`` 前缀过滤，排除 draft/prerelease，并稳定排序取最新。"""
    script = _step(resolve_job, SELECT_STEP)["run"]

    assert r"^sidecar-v[0-9]+[.][0-9]+[.][0-9]+$" in script, "未锚定 sidecar-v 精确版本前缀"
    assert "jq -r '.tag_name'" in script, "未按 tag_name（而非 release 标题）取值"
    assert ".draft == false" in script, "未排除 draft Release"
    assert ".prerelease == false" in script, "未排除 prerelease Release"
    assert 'capture("^sidecar-v(?<major>' in script, "未解析语义版本"
    assert "_version" in script, "未按数字版本排序（0.10.0 可能被 0.9.0 压过）"
    assert "sort_by([._version, .published_at, .tag_name])" in script, "排序键不稳定（缺少并列时的确定性）"
    assert "| last" in script, "未取排序后的最新一条"


def test_selection_fails_closed_on_api_error_and_empty_result(
    resolve_job: dict[str, Any],
) -> None:
    """API 失败或空结果必须显式报错退出，不回落“未在前 100 项=不存在”。"""
    script = _step(resolve_job, SELECT_STEP)["run"]

    assert "set -euo pipefail" in script
    assert 'if ! releases="$(gh api --paginate' in script, "gh api 失败未被显式捕获"
    assert "::error::failed to list releases" in script, "API 失败未给出显式错误"
    assert '[ "$selected" = "null" ]' in script, "空结果未显式判定为 null"
    assert "no stable sidecar-v* release found" in script, "空结果未 fail-closed"
    assert "|| true" not in script, "存在吞掉查询失败的静默回退"


def test_resolve_job_exposes_r04_contract_outputs(resolve_job: dict[str, Any]) -> None:
    """输出 tag、release id、target commitish/commit、资产名与摘要，供 R04 SHA 绑定。"""
    outputs = set(resolve_job["outputs"])
    assert outputs >= R04_OUTPUTS, f"缺少输出契约字段：{sorted(R04_OUTPUTS - outputs)}"

    script = _step(resolve_job, SELECT_STEP)["run"]
    for name in R04_OUTPUTS:
        assert f'echo "{name}=' in script, f"未写入 output：{name}"
    assert '>> "$GITHUB_OUTPUT"' in script, "未写入 GITHUB_OUTPUT"

    assert "commits/${tag}" in script, "未从 tag 解析 target commit"
    assert '--arg n "$binary_asset_name"' in script and '--arg n "$sha256sums_asset_name"' in script, (
        "未校验 Windows binary / sha256sums 资产存在"
    )


def test_resolve_job_is_read_only_and_tag_scoped(
    workflow: dict[str, Any], resolve_job: dict[str, Any], build_job: dict[str, Any]
) -> None:
    """resolve 与 build-windows 同触发范围，只读权限，在轻量 runner 上执行。"""
    assert resolve_job["if"] == build_job["if"], "resolve 与 build-windows 触发范围不一致"
    assert resolve_job["permissions"] == {"contents": "read"}, "resolve 不应有写权限"
    assert resolve_job["runs-on"] == "ubuntu-latest", "resolve 应使用轻量 Linux runner"
    assert resolve_job["timeout-minutes"] <= 5, "resolve 超时预算过大"

    # 只读 job 不排队等待质量 job，tag 推送时可尽早 fail-closed。
    assert "needs" not in resolve_job

    # CI Gate 的 required job 集合不变（resolve 仅约束 build-windows）。
    assert RESOLVE_JOB not in workflow["jobs"]["ci-gate"]["needs"]


def test_build_windows_needs_resolve_and_keeps_quality_gates(build_job: dict[str, Any]) -> None:
    """build-windows 依赖 resolve，但不移除既有质量 job；失败链条保持 fail-closed。"""
    assert RESOLVE_JOB in build_job["needs"], "build-windows 未依赖共享的 resolve 输出"
    assert {
        "ci-checks",
        "ci-checks-static",
        "ci-checks-db",
        "ci-checks-windows",
        "e2e-tests-windows",
        "embedded-tests",
    } <= set(build_job["needs"]), "既有质量门禁 needs 被移除"


def test_build_windows_download_consumes_shared_outputs(build_job: dict[str, Any]) -> None:
    """embed 下载步骤直接消费 resolve 输出，不再自行查询 Release。"""
    step = _step(build_job, DOWNLOAD_STEP)
    env = step["env"]
    assert env["SIDECAR_RELEASE_TAG"] == "${{ needs.resolve-sidecar-release.outputs.tag }}"
    assert env["SIDECAR_BINARY_ASSET"] == "${{ needs.resolve-sidecar-release.outputs.binary_asset_name }}"
    assert env["SIDECAR_SHA256SUMS_ASSET"] == "${{ needs.resolve-sidecar-release.outputs.sha256sums_asset_name }}"
    assert env["SIDECAR_TARGET_COMMIT"] == "${{ needs.resolve-sidecar-release.outputs.target_commit }}"

    script = step["run"]
    assert "$tagName = $env:SIDECAR_RELEASE_TAG" in script, "未使用共享 tag"
    assert "gh release download $tagName" in script, "未按选定 tag 下载"
    assert "if (-not $env:SIDECAR_RELEASE_TAG)" in script, "缺少空 tag 的 fail-closed 检查"
    assert "SHA256 mismatch" in script, "原有供应链校验被移除"


def test_two_embedded_legs_share_one_selection(build_job: dict[str, Any], resolve_job: dict[str, Any]) -> None:
    """两个 embedded 矩阵腿只有唯一次 Release 查询（在 resolve job），结果共享。"""
    matrix = build_job["strategy"]["matrix"]["include"]
    embedded = {item["variant"] for item in matrix if item["embedded"] == "true"}
    assert embedded == {"embedded-cpu", "embedded-cuda"}, "embedded 矩阵腿发生变化"

    resolve_script = _step(resolve_job, SELECT_STEP)["run"]
    assert resolve_script.count("gh api --paginate") == 1, "resolve job 应只查询一次"
    download_script = _step(build_job, DOWNLOAD_STEP)["run"]
    assert "gh api --paginate" not in download_script, "下载步骤仍在各自查询 Release"


def test_download_step_env_carries_build_identity(build_job: dict[str, Any]) -> None:
    """下载步骤显式携带本次构建的 ref/commit/事件，供 R04 绑定校验。"""
    env = _step(build_job, DOWNLOAD_STEP)["env"]

    assert env["SIDECAR_BUILD_COMMIT"] == "${{ github.sha }}", "未携带本次构建 commit"
    assert env["SIDECAR_BUILD_REF"] == "${{ github.ref }}", "未携带本次构建 ref"
    assert env["SIDECAR_BUILD_REF_NAME"] == "${{ github.ref_name }}", "未携带本次构建 ref 名"
    assert env["SIDECAR_EVENT_NAME"] == "${{ github.event_name }}", "未携带触发事件名"


def test_tag_build_requires_sidecar_source_equivalence(build_job: dict[str, Any]) -> None:
    """tag 构建必须证明 sidecar 与发版源码同源：commit 精确相等，或 sidecar 子树 tree SHA 相等。

    sidecar 是同仓库内的独立 Rust 组件（``sidecars/qtrading-pg-sidecar``）。若只接受 commit
    精确相等，则每次 app 发版都必须重打 sidecar tag 并重跑四平台 Rust 构建——无 sidecar 变更
    的发版会被无谓阻断（v0.11.5 即如此）。子树 tree SHA 相等即源码逐字节相同，语义上不弱于
    commit 相等；子树不同（如 2026-08 的 sidecar-v0.1.0 被打进后续安装包）必须 fail-fast。
    """
    script = _step(build_job, DOWNLOAD_STEP)["run"]

    assert "if (-not $env:SIDECAR_TARGET_COMMIT)" in script, "缺少 target commit 空值 fail-closed"
    assert '-like "refs/tags/v*"' in script, "未按 tag ref 判定绑定"
    assert "commits/$($env:SIDECAR_BUILD_REF_NAME)" in script, (
        "tag 构建未按 tag 名解析 commit（annotated tag 的 github.sha 语义不可靠）"
    )
    # ① commit 精确相等直接放行。
    assert "if ($buildCommit -eq $env:SIDECAR_TARGET_COMMIT)" in script, "未保留 commit 精确相等放行分支"
    # ② commit 不同时按 sidecar 子树 tree SHA 比较。
    assert '$sidecarSubtreePath = "sidecars/qtrading-pg-sidecar"' in script, "未固定 sidecar 子树路径"
    assert "git/trees/{1}:{2}" in script, "未按 tree API 解析 sidecar 子树"
    assert "if ($releaseSubtree -ne $buildSubtree)" in script, "子树不同未 fail-fast"
    assert "release=$releaseSubtree build=$buildSubtree" in script, "错误信息未同时包含两侧子树 SHA"
    assert "target commit $($env:SIDECAR_TARGET_COMMIT) != build commit $buildCommit" in script, (
        "错误信息未同时包含 sidecar 与构建两个 SHA"
    )
    assert "push a new sidecar-v* tag at $buildCommit" in script, "失败信息未给出补救路径（补发 sidecar tag）"
    # 子树解析失败必须 fail-closed，不得把“查不到”当成“相同”（release / build 各一处）。
    assert script.count("failed to resolve sidecar source subtree") == 2, "子树解析失败未分别 fail-closed"
    assert "if ($releaseSubtree -ne $buildSubtree)" in script and "exit 1" in script, "绑定失败未 fail-fast"
    # 步骤摘要必须记录同源判定依据。
    assert "| sidecar source binding | $sidecarSourceState |" in script, "摘要未记录 sidecar 源码绑定依据"


def test_dispatch_build_documents_divergence_and_never_silent(build_job: dict[str, Any]) -> None:
    """workflow_dispatch 分支允许差异，但必须以 warning + Step Summary 显式标注。"""
    script = _step(build_job, DOWNLOAD_STEP)["run"]

    assert "} else {" in script, "缺少 workflow_dispatch 分支"
    assert "::warning::D18-R04" in script, "dispatch 差异未显式告警（静默忽略）"
    assert "diverged (workflow_dispatch" in script, "dispatch 差异未写入步骤摘要"
    assert "GITHUB_STEP_SUMMARY" in script, "未输出步骤摘要"

    # 摘要必须同时记录 sidecar 与构建两侧 commit，便于事后核对。
    assert "sidecar target commit | $($env:SIDECAR_TARGET_COMMIT)" in script
    assert "build commit | $buildCommit" in script


# G4（reviews/flet upgrade 1.1.0.md §4）: 201 元数据采集 / 205 回滚腿的落点。
METADATA_STEP = "Collect Installer Metadata (G4 §201 evidence)"
METADATA_UPLOAD_STEP = "Upload Installer Metadata (G4 §201 evidence)"
SMOKE_STEP = "Smoke Test - Installer Scripts (embedded variants, release tag / manual dispatch, P1-12)"
UPGRADE_SMOKE_SCRIPT = PROJECT_ROOT / "scripts" / "installer_smoke_upgrade.ps1"


def test_metadata_step_records_evidence_without_fabricating(build_job: dict[str, Any]) -> None:
    """G4-201：构建机可确定的事实落 JSON + Step Summary，取不到的值留 null 并说明原因。"""
    step = _step(build_job, METADATA_STEP)
    script = step["run"]

    assert step["if"] == "matrix.embedded == 'true'", "元数据采集未限定 embedded 变体"
    assert "Get-FileHash -Algorithm SHA256" in script, "未记录安装包 SHA-256"
    assert "Get-CimInstance Win32_OperatingSystem" in script, "未记录 OS 版本"
    assert "Win32_Processor" in script, "未记录 CPU"
    assert "Win32_VideoController" in script, "未记录 GPU / 驱动"
    assert "Get-Culture" in script, "未记录 locale"
    assert "installer-metadata-$variant.json" in script, "未落 JSON 证据文件"
    assert "GITHUB_STEP_SUMMARY" in script, "未写入步骤摘要"
    # R21：不可取得的值必须显式标注 unavailable，不得填 0/空串冒充已核对。
    assert "dpi = $null" in script and "dpi_reason" in script, "DPI 不可得未显式标注"
    assert "unavailable_reason" in script, "客户端摘要缺失未显式标注"


def test_metadata_artifact_uploaded_even_on_failure(build_job: dict[str, Any]) -> None:
    """元数据证据需作为 artifact 保留，且 smoke 失败时同样上传。"""
    step = _step(build_job, METADATA_UPLOAD_STEP)

    assert step["if"] == "always() && matrix.embedded == 'true'", "失败场景会丢失元数据证据"
    assert step["with"]["name"] == "installer-metadata-${{ matrix.variant }}"
    assert step["with"]["path"] == "Output/installer-metadata-${{ matrix.variant }}.json"
    assert "cf430e030ddbb5b0abf93d22962f4752f3646cd9" in step["uses"], "upload-artifact 未按仓库约定 pin"


def test_upgrade_smoke_runs_same_package_overwrite_install(build_job: dict[str, Any]) -> None:
    """覆盖安装冒烟：CI 只传候选包路径，脚本以同一候选包覆盖安装并校验数据保留。

    项目尚未正式发布，迁移链已重构为单一基线（D02-11），历史迁移脚本不再随包分发；
    以「最近一个已发布版本」作升级基线只会撞上 orphan fail-closed，故 CI 不得再解析发布基线。
    """
    script = _step(build_job, SMOKE_STEP)["run"]

    assert 'Invoke-InstallerSmoke "scripts/installer_smoke_upgrade.ps1"' in script, "CI 未执行升级冒烟"
    assert "-OldVersion" not in script and "-VerifyRollback" not in script, "CI 仍在传历史发布基线参数"

    # 旧版升级腿为可选：解析到「合一之后」的正式发布版本时传 -BaselineInstallerPath，
    # 否则只跑覆盖安装 + 基线增量升级。
    assert '"-BaselineInstallerPath"' in script, "CI 未把正式发布版本作为可选升级基线"
    # 合一前的版本没有 0055 基线，新版不再兼容；用它作基线只会 orphan fail-closed。
    assert "alembic/versions/0055_initial_schema_baseline.py?ref=" in script, (
        "CI 未校验基线版本是否已含当前迁移基线（会误选迁移合一前的版本）"
    )
    # 同 tag 重跑/分支 dispatch 时不得「自己升自己」（否则退化成腿 A，验证不到跨版本升级）。
    assert "$currentRef" in script and "$_ -ne $currentRef" in script, "CI 未排除当前 ref 作为升级基线"
    # 基线安装包必须按矩阵变体精确下载（单个 Release 含多个 embedded 资产）。
    assert '--pattern "AStockScreener-Setup-${{ matrix.variant }}.exe"' in script
    assert '@("-BaselineInstallerPath", $baselineInstaller)' in script, "CI 未把基线安装包传给升级冒烟"

    upgrade_script = UPGRADE_SMOKE_SCRIPT.read_text(encoding="utf-8-sig")
    assert "--- Leg A: same-version overwrite install ---" in upgrade_script, "缺少同版本覆盖安装腿"
    assert "--- Leg B: incremental upgrade from current baseline ---" in upgrade_script, "缺少基线增量升级腿"
    assert "Synthetic sentinel survived overwrite install unchanged" in upgrade_script, "覆盖安装后未校验业务数据保留"


# build-windows 的 smoke 步骤以 Windows PowerShell 5.1（`powershell -File`）运行子脚本：
# 5.1 对无 BOM 的 UTF-8 按系统 ANSI 代码页解码，中文注释里的字节在 CP1252 下会变成
# 智能引号（’ “ ”），被 PowerShell 当作字符串定界符，导致 "Missing closing '}'" 解析失败。
SMOKE_SCRIPTS = sorted((PROJECT_ROOT / "scripts").glob("installer_smoke_*.ps1"))


def test_installer_smoke_scripts_carry_utf8_bom() -> None:
    """所有 installer smoke 脚本必须是带 BOM 的 UTF-8，否则 5.1 下解析失败。"""
    assert SMOKE_SCRIPTS, "未找到 scripts/installer_smoke_*.ps1"
    missing = [p.name for p in SMOKE_SCRIPTS if not p.read_bytes().startswith(b"\xef\xbb\xbf")]
    assert not missing, f"以下脚本缺少 UTF-8 BOM（powershell 5.1 会解析失败）: {missing}"


# sidecar 的 status 由 postmaster 存活直接推导为 running（commands.rs derive_status），
# 早于 run.rs 的 ensure_database；写哨兵前必须显式等待业务库出现，否则与建库竞态。
SENTINEL_SMOKE_SCRIPTS = (
    "installer_smoke_crash_recovery.ps1",
    "installer_smoke_uninstall.ps1",
    "installer_smoke_upgrade.ps1",
)


def test_smoke_scripts_wait_for_app_database_before_sentinel() -> None:
    """sidecar ready 不代表业务库已建好：三处写哨兵的脚本必须先等库存在。"""
    for name in SENTINEL_SMOKE_SCRIPTS:
        text = (PROJECT_ROOT / "scripts" / name).read_text(encoding="utf-8-sig")
        assert "function Wait-AppDatabaseReady" in text, f"{name} 缺少 Wait-AppDatabaseReady 定义"
        assert text.index("Wait-AppDatabaseReady -Password") < text.index("$sentinelCreateSql ="), (
            f"{name} 在等业务库之前就写入了哨兵"
        )
