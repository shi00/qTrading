"""CI 中 flet-web 硬编码 pin 必须与 pyproject.toml 的 flet 主包版本一致。

历史上 5 处 `uv pip install --system flet-web==X` 是版本一致性检查盲区，
升级时漏改会导致运行时自愈重装与 Windows 文件锁隐患。
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = ROOT / "pyproject.toml"
WORKFLOWS = [
    ROOT / ".github" / "workflows" / "ci_cd.yml",
    ROOT / ".github" / "workflows" / "flet-nightly.yml",
]
_PIN_RE = re.compile(r"flet-web==(\S+)")


def _flet_version() -> str:
    cfg = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    for dep in cfg["project"]["dependencies"]:
        m = re.fullmatch(r"flet==(\S+)", dep.strip())
        if m:
            return m.group(1)
    raise AssertionError("pyproject.toml [project.dependencies] 缺少 flet==X.Y.Z")


def test_ci_flet_web_pins_match_flet_version() -> None:
    version = _flet_version()
    pins: list[tuple[str, int, str]] = []
    for workflow in WORKFLOWS:
        for lineno, line in enumerate(workflow.read_text(encoding="utf-8").splitlines(), start=1):
            for match in _PIN_RE.finditer(line):
                pins.append((workflow.name, lineno, match.group(1)))

    assert pins, "未找到任何 flet-web== pin（预期 ci_cd.yml 4 处 + flet-nightly.yml 1 处）"
    mismatched = [(name, lineno, pin) for name, lineno, pin in pins if pin != version]
    assert not mismatched, f"flet-web pin 与 flet 主包版本 {version} 不一致: {mismatched}"
