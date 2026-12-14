"""GitHub Actions 引用必须固定到不可变 commit SHA（D18-R01）。

守护目标：
- 全仓库 ``.github/workflows/*.yml`` 与 ``.github/actions/**/action.{yml,yaml}``（Composite
  Action）中每一处外部 ``uses:`` 引用都必须以 40 位小写十六进制 commit SHA 结尾，不得使用
  可变 ref（分支 / tag / 语义版本）。可变 ref 可被上游移动（``stable`` 分支前移、``v1`` tag
  被重打），使 CI 实际执行的 action 代码与评审时不一致，构成供应链绕过面。
- 复合 action 内部的 ``uses`` 与 workflow 受同等约束：此前扫描范围只覆盖 workflows，
  ``.github/actions/**/action.yml`` 完全在门禁之外（P1-3 供应链守护盲区），抽取
  ``setup-sidecar-binary`` 等复合 action 时该盲区会被直接放大。
- ``dtolnay/rust-toolchain`` 曾以 ``@stable`` 分支引用（含 ``sidecar.yml`` 中
  ``contents: write`` 的 release job），须固定为 ``stable`` 分支当时的不可变 SHA，
  并保留 ``# stable`` 注释（Dependabot 以该注释识别升级基线）；各处的
  ``with: toolchain:`` 输入保持不变。
- 本地复用 workflow / action（``./`` 前缀）与 ``docker://`` 引用不在此断言范围。

测试只读解析 YAML 文本，不执行 workflow、不访问网络。
"""

import re
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.meta]

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
WORKFLOW_FILES = sorted(WORKFLOWS_DIR.glob("*.yml")) + sorted(WORKFLOWS_DIR.glob("*.yaml"))
ACTION_FILES = sorted(ACTIONS_DIR.glob("**/action.yml")) + sorted(ACTIONS_DIR.glob("**/action.yaml"))
# 扫描对象 = workflow + composite action；零命中即真空通过，故在用例中断言非空。
PIN_SCANNED_FILES = WORKFLOW_FILES + ACTION_FILES

# 必须存在的复合 action（抽取/改名后扫描面不得静默缩小）。
REQUIRED_COMPOSITE_ACTIONS = ("restore-cuda-wheel", "setup-sidecar-binary", "setup-python-uv")

# sidecar 复合 action 的关键外部引用：删除任一步骤都会让「跳过 Rust 编译」的加速消失，
# 因此不仅要求已存在的引用被 pin，还要求这些引用真实存在（防「删步骤即通过」）。
REQUIRED_SIDECAR_ACTION_USES = (
    "actions/cache/restore@",
    "actions/cache/save@",
    "dtolnay/rust-toolchain@",
    "Swatinem/rust-cache@",
)

# 不可变引用：GitHub 上 commit SHA 为 40 位小写十六进制。
_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
_USES_LINE_RE = re.compile(r"^\s*uses:\s+", re.MULTILINE)
# dtolnay/rust-toolchain 固定形态：SHA + 保留的人类可读注释（Dependabot 升级基线）。
_RUST_TOOLCHAIN_LINE_RE = re.compile(r"uses:\s+dtolnay/rust-toolchain@([0-9a-f]{40})\s+#\s*stable\s*")


def _collect_uses(node: object, location: str = "") -> list[tuple[str, str]]:
    """递归收集 YAML 中全部 ``uses`` 值及其路径（job / step 层级均可）。"""
    found: list[tuple[str, str]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "uses" and isinstance(value, str):
                found.append((f"{location}.{key}", value))
            else:
                found.extend(_collect_uses(value, f"{location}.{key}"))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found.extend(_collect_uses(value, f"{location}[{index}]"))
    return found


def _load_uses(workflow_path: Path) -> list[tuple[str, str]]:
    return _collect_uses(yaml.safe_load(workflow_path.read_text(encoding="utf-8")))


def find_mutable_action_refs(path: Path) -> list[str]:
    """返回 ``path`` 中所有非 40 位 SHA 的外部 ``uses`` 引用（空列表 = 全部合规）。

    供 workflow / composite action 两类文件共用，也供 fail-closed 反例（临时目录构造
    未 pin 的 action 内容）直接调用，避免只测「真实仓库恰好合规」这一侧。
    """
    mutable: list[str] = []
    for location, uses in _load_uses(path):
        if uses.startswith("./") or uses.startswith("docker://"):
            continue
        if "@" not in uses:
            mutable.append(f"{location}: {uses}（缺少 @ref）")
            continue
        ref = uses.rsplit("@", 1)[1]
        if not _COMMIT_SHA_RE.fullmatch(ref):
            mutable.append(f"{location}: {uses}")
    return mutable


def test_pin_scan_covers_workflows_and_composite_actions() -> None:
    """扫描面必须同时含 workflows 与 composite actions，且关键 action 未被改名遗漏。"""
    assert WORKFLOW_FILES, f"{WORKFLOWS_DIR} 下未找到任何 workflow（fail-closed）"
    assert ACTION_FILES, f"{ACTIONS_DIR} 下未找到任何 action.yml（fail-closed）"
    discovered = {path.parent.name for path in ACTION_FILES}
    missing = sorted(set(REQUIRED_COMPOSITE_ACTIONS) - discovered)
    assert not missing, f"缺少必须扫描的复合 action: {missing}（改名后须同步本测试）"


@pytest.mark.parametrize("workflow_path", WORKFLOW_FILES, ids=lambda path: path.name)
def test_external_action_refs_are_immutable_commit_shas(workflow_path: Path) -> None:
    """每一处外部 ``uses`` 都必须以 40 位 commit SHA 结尾，禁止分支 / tag 等可变 ref。"""
    mutable_refs = find_mutable_action_refs(workflow_path)
    assert not mutable_refs, (
        f"{workflow_path.name} 存在非 40 位 SHA 的可变 action 引用（上游移动即可改变 CI 行为）: {mutable_refs}"
    )


@pytest.mark.parametrize(
    "action_path",
    ACTION_FILES,
    ids=lambda path: f"{path.parent.name}/{path.name}",
)
def test_composite_action_refs_are_immutable_commit_shas(action_path: Path) -> None:
    """复合 action 内部的外部 ``uses`` 同样必须固定到 40 位 commit SHA。"""
    mutable_refs = find_mutable_action_refs(action_path)
    assert not mutable_refs, (
        f"{action_path.parent.name}/{action_path.name} 存在非 40 位 SHA 的可变 action 引用: {mutable_refs}"
    )


def test_sidecar_composite_action_keeps_pinned_cache_and_rust_steps() -> None:
    """sidecar 复合 action 的缓存 / Rust 步骤不得被删除（否则 pin 断言会静默失去对象）。"""
    action_path = ACTIONS_DIR / "setup-sidecar-binary" / "action.yml"
    assert action_path.is_file(), "缺少 .github/actions/setup-sidecar-binary/action.yml"
    uses_values = [uses for _location, uses in _load_uses(action_path)]
    missing = [prefix for prefix in REQUIRED_SIDECAR_ACTION_USES if not any(u.startswith(prefix) for u in uses_values)]
    assert not missing, f"sidecar 复合 action 缺少关键引用: {missing}（实际: {uses_values}）"


def test_pin_scan_covers_every_uses_line() -> None:
    """防遍历漏检：YAML 解析到的 uses 数量须等于非注释 uses 行数（结构变更须同步本测试）。"""
    parsed_total = 0
    raw_total = 0
    for scanned_path in PIN_SCANNED_FILES:
        parsed_total += len(_load_uses(scanned_path))
        raw_total += len(_USES_LINE_RE.findall(scanned_path.read_text(encoding="utf-8")))
    assert parsed_total == raw_total, (
        f"uses 行解析数量与原文不一致（解析 {parsed_total} / 原文 {raw_total}）: 可能存在本测试未覆盖的结构"
    )


def test_rust_toolchain_refs_are_sha_pinned_and_annotated() -> None:
    """dtolnay/rust-toolchain 必须固定为 SHA，并保留 ``# stable`` 可读性注释。"""
    rust_toolchain_lines = [
        (scanned_path.name, line.strip())
        for scanned_path in PIN_SCANNED_FILES
        for line in scanned_path.read_text(encoding="utf-8").splitlines()
        if "dtolnay/rust-toolchain@" in line
    ]
    # 工作流/action 结构变更（移除 Rust 构建）须同步修订本测试，避免空集合恒真通过。
    assert rust_toolchain_lines, "未找到任何 dtolnay/rust-toolchain 引用"
    for name, line in rust_toolchain_lines:
        assert _RUST_TOOLCHAIN_LINE_RE.search(line), (
            f"{name}: dtolnay/rust-toolchain 引用未固定为 40 位 SHA 或缺少 '# stable' 注释: {line!r}"
        )


def test_find_mutable_action_refs_flags_unpinned_composite_action(tmp_path: Path) -> None:
    """fail-closed 反例：未 pin 的 composite action 必须被检测器报出（正反两侧都验）。"""
    unpinned = tmp_path / "action.yml"
    unpinned.write_text(
        "\n".join(
            [
                "name: demo",
                "runs:",
                "  using: composite",
                "  steps:",
                "    - name: cache",
                "      uses: actions/cache@v4",
                "    - name: rust",
                "      uses: dtolnay/rust-toolchain@stable  # stable",
                "    - name: local",
                "      uses: ./.github/actions/restore-cuda-wheel",
                "    - name: docker",
                "      uses: docker://alpine:3.20",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    offenders = find_mutable_action_refs(unpinned)
    assert any("actions/cache@v4" in item for item in offenders), offenders
    assert any("dtolnay/rust-toolchain@stable" in item for item in offenders), offenders
    # 本地复用与 docker:// 引用不在断言范围，不得误伤。
    assert not any("restore-cuda-wheel" in item for item in offenders), offenders
    assert not any("docker://" in item for item in offenders), offenders

    pinned = tmp_path / "pinned-action.yml"
    pinned.write_text(
        "\n".join(
            [
                "name: demo",
                "runs:",
                "  using: composite",
                "  steps:",
                "    - name: cache",
                "      uses: actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9  # v6.1.0",
                "    - name: local",
                "      uses: ./.github/actions/setup-sidecar-binary",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert find_mutable_action_refs(pinned) == []
