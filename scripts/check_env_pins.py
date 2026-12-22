"""本地已安装依赖与 pyproject.toml 精确锁定版本的漂移检查（env-pin-guard）。

背景：``[project].dependencies`` 中带 ``==`` 的精确锁定项（flet / tushare / dbos /
psycopg / pydantic-ai-slim / pydantic-ai-harness / pypdf / httpx2 等）升级后，本机若未按
``requirements*.txt`` 重装，症状不是一条「版本不对」，而是一批晦涩的
``ImportError: cannot import name 'X'`` / ``TypeError: unexpected keyword argument 'Y'``
——新 API 符号在旧版本里根本不存在（实例：harness 0.81 的 HistoryMatch、
compaction capability 关键字）。本模块把该症状收敛为一条结构化差异 + 修复指引，
并由两个入口共用同一份解析实现（CLAUDE.md §3.2「复用优先」）：

1. ``python scripts/verify_versions.py --check-installed``（开发者显式自检）；
2. ``tests/conftest.py`` 的 ``pytest_sessionstart``（每次跑测试时自动触发）。

只读 ``importlib.metadata``（不导入被检查的包本身），无第三方依赖，耗时 ≪ 1s。
检查范围仅限运行时依赖 ``[project].dependencies``：dev / optional 组（如 ``flet-mcp``）
本就不保证在最小测试环境中安装，纳入比对会把合法的部分安装环境误判为漂移。

Usage: python scripts/check_env_pins.py
"""

import re
import sys
import tomllib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = ROOT / "pyproject.toml"

# extras 后缀（`pkg[extra1,extra2]`）位于版本分隔符之前，故先按 `==` 切分再剥离。
_EXTRA_SUFFIX_RE = re.compile(r"\[[^\]]*\]$")
# 环境标记分隔符（`pkg==x.y.z ; python_version < "3.14"`）。
_MARKER_SEP = ";"
# 修复动作（报告与文档共用同一表述）
FIX_HINT = "python -m pip install -r requirements.txt"


@dataclass(frozen=True)
class EnvPinMismatch:
    """单个 `==` 锁定项的漂移记录（``installed`` 为 None 表示本机未安装）。"""

    name: str
    pinned: str
    installed: str | None

    def describe(self) -> str:
        """单行差异描述（不含缩进与标点，供报告与测试共用）。"""
        actual = "未安装" if self.installed is None else self.installed
        return f"{self.name}: pyproject.toml 锁定 {self.pinned}，本机 {actual}"


def parse_pinned_requirement(spec: str) -> tuple[str, str] | None:
    """把单条依赖声明解析为 ``(发行名, 锁定版本)``；非精确锁定或无法判定时返回 None。

    - ``pkg[extra1,extra2]==x.y.z`` → ``("pkg", "x.y.z")``（extras 不参与发行名）
    - 带环境标记（``; python_version ...``）→ None：该锁定未必适用于当前解释器，
      跳过而非按宿主版本硬判（环境标记求值需 packaging，禁止为此引入依赖）
    - ``>=`` / ``~=`` / ``!=`` / 区间约束 → None（非精确锁定，无单一期望值可核对）
    """
    text = spec.strip()
    if not text or _MARKER_SEP in text:
        return None
    name_part, sep, version = text.partition("==")
    if not sep:
        return None
    name = _EXTRA_SUFFIX_RE.sub("", name_part.strip()).strip()
    version = version.strip()
    # 畸形/任意相等（`pkg===1.0`、`pkg==1==2`）不在此猜测，交回 pip 报错
    if not name or not version or "=" in version:
        return None
    return name, version


def collect_pinned_requirements(dependencies: Iterable[str]) -> list[tuple[str, str]]:
    """从依赖声明列表中提取全部 `==` 精确锁定项（顺序保持声明顺序）。"""
    pins: list[tuple[str, str]] = []
    for spec in dependencies:
        parsed = parse_pinned_requirement(str(spec))
        if parsed is not None:
            pins.append(parsed)
    return pins


def load_pinned_requirements(pyproject_path: Path | None = None) -> list[tuple[str, str]]:
    """读取 ``pyproject.toml`` 的 ``[project].dependencies`` 精确锁定项。

    文件缺失抛 ``FileNotFoundError``（缺失不等于通过，是否跳过由调用方按场景决定）。
    """
    path = pyproject_path if pyproject_path is not None else PYPROJECT_PATH
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    return collect_pinned_requirements(cfg.get("project", {}).get("dependencies", []))


def installed_version(name: str) -> str | None:
    """返回本机已安装的发行版本；未安装返回 None（按发行名查询，与导入名无关）。"""
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def find_env_pin_mismatches(
    pins: Sequence[tuple[str, str]],
    *,
    version_of: Callable[[str], str | None] | None = None,
) -> list[EnvPinMismatch]:
    """比对锁定项与本机已安装版本，返回差异清单（``version_of`` 供测试注入查表函数）。"""
    getter = version_of if version_of is not None else installed_version
    mismatches: list[EnvPinMismatch] = []
    for name, pinned in pins:
        actual = getter(name)
        if actual is None:
            mismatches.append(EnvPinMismatch(name=name, pinned=pinned, installed=None))
            continue
        # PEP 440：`==X.Y.Z` 亦匹配本机构建的 `X.Y.Z+local`，故比较时剥离本地版本段
        if actual.split("+", 1)[0] != pinned:
            mismatches.append(EnvPinMismatch(name=name, pinned=pinned, installed=actual))
    return mismatches


def collect_env_pin_mismatches(
    pyproject_path: Path | None = None,
    *,
    version_of: Callable[[str], str | None] | None = None,
) -> list[EnvPinMismatch]:
    """「读锁定项 → 与本机已安装版本比对」的唯一编排入口（两个入口共用）。"""
    return find_env_pin_mismatches(load_pinned_requirements(pyproject_path), version_of=version_of)


def format_env_pin_report(mismatches: Sequence[EnvPinMismatch]) -> str:
    """把差异清单渲染为一条可操作诊断（差异逐项 + 典型症状 + 修复动作）。"""
    lines = [
        f"本地已安装依赖与 pyproject.toml 的 {len(mismatches)} 项 `==` 精确锁定不一致"
        "（CI 每次从 requirements*.txt 全新安装，不受影响）：",
    ]
    lines.extend(f"  - {mismatch.describe()}" for mismatch in mismatches)
    lines.append(
        "典型症状不是版本错误，而是一批 ImportError（cannot import name 'X'）/ "
        "TypeError（unexpected keyword argument 'Y'），因为新 API 符号在旧版本里不存在。"
    )
    lines.append(f"修复：{FIX_HINT}（或 `uv pip install -r requirements.txt`），然后重跑。")
    return "\n".join(lines)


def main(
    pyproject_path: Path | None = None,
    *,
    version_of: Callable[[str], str | None] | None = None,
) -> int:
    """独立入口：一致返回 0，不一致打印差异清单并返回 1。"""
    mismatches = collect_env_pin_mismatches(pyproject_path, version_of=version_of)
    if mismatches:
        print(format_env_pin_report(mismatches), file=sys.stderr)
        return 1
    print("已安装依赖与 pyproject.toml `==` 精确锁定一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
