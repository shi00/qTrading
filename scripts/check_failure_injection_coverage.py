"""失败注入场景矩阵交叉校验（检视 M5-3：激活死守卫）。

数据源（受 Git 跟踪的单一正本）：``docs/governance/failure-injection-scenarios.yml``。
实现侧：正本 ``rust_source`` 指向的 ``failure_injection.rs`` 中真实的 ``fn test_inject_*``
测试函数。只认真实代码：注释（行/块/文档）与字符串、字符字面量中的伪声明会被屏蔽，
避免 ``// fn test_inject_03_x() {}`` 之类的假绿（D21-UNIT-005）。

历史背景：旧实现以本地检视主计划（pg_plan.md）§17.6 矩阵为默认数据源；该文件所在目录
在 ``.gitignore`` 中被忽略，无法随 checkout 交付，干净工作区与 CI 中必然缺失，脚本因此
自建立起从未接入任何 workflow（死守卫）。现在默认数据源改为受跟踪的正本 YAML，不再
依赖该本地文件；``--matrix`` / ``--rust-path`` 仅用于本地临时校验。

退出码（Fail-Closed，统一指标守护六项契约第 1 条）：
- 0：正本与 Rust 测试一致；
- 1：场景漂移（implemented 条目在 Rust 找不到测试 / Rust 存在未登记测试 / 同一测试被多条
  目声明）；
- 2：输入或 schema 异常（正本缺失、YAML 损坏、version 不支持、字段缺失/非法、deferred
  缺 rationale、implemented 缺 rust_test、rust 源缺失）。

Usage:
    python scripts/check_failure_injection_coverage.py
    python scripts/check_failure_injection_coverage.py --matrix <path> --rust-path <path>
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_MATRIX_PATH = ROOT / "docs" / "governance" / "failure-injection-scenarios.yml"
SUPPORTED_VERSION = 1

STATUS_IMPLEMENTED = "implemented"
STATUS_DEFERRED = "deferred"
_STATUSES = frozenset({STATUS_IMPLEMENTED, STATUS_DEFERRED})
_SOURCES = frozenset({"rust", "pg_plan"})

_ALLOWED_TOP_FIELDS = frozenset({"version", "rust_source", "scenarios"})
_ALLOWED_SCENARIO_FIELDS = frozenset(
    {"id", "title", "status", "rust_test", "rationale", "pg_plan_scenario", "note", "source"}
)

_ID_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_RUST_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PG_PLAN_ID_RE = re.compile(r"\d+[a-z]?")
# Rust 测试函数：fn test_inject_*（屏蔽注释/字符串后匹配，只认真实声明）
_RUST_TEST_FN_RE = re.compile(r"\bfn\s+(test_inject_[A-Za-z0-9_]*)\s*\(")
# Rust 字符串字面量前缀（普通 b/c 与 raw r/br/cr）
_STRING_PREFIXES = ("br", "cr", "r", "b", "c")
_RAW_STRING_PREFIXES = frozenset({"r", "br", "cr"})


class MatrixError(Exception):
    """正本不可用：文件缺失、YAML 损坏或 schema 不合规。"""


@dataclass(frozen=True)
class Scenario:
    """正本中的单条失败注入场景。"""

    id: str
    title: str
    status: str
    rust_tests: tuple[str, ...]
    pg_plan_scenario: str | None


@dataclass(frozen=True)
class Matrix:
    """已校验的正本内容。"""

    path: Path
    rust_source: str
    scenarios: tuple[Scenario, ...]

    @property
    def implemented(self) -> tuple[Scenario, ...]:
        return tuple(s for s in self.scenarios if s.status == STATUS_IMPLEMENTED)

    @property
    def deferred(self) -> tuple[Scenario, ...]:
        return tuple(s for s in self.scenarios if s.status == STATUS_DEFERRED)


def _mask_rust_comments_and_strings(content: str) -> str:
    """把 Rust 源码中的注释与字符串/字符字面量替换为空白，保留换行。

    目的：``extract_rust_tests`` 只匹配真实代码里的函数声明，避免把注释或字符串中的伪
    ``fn test_inject_*`` 当作已覆盖场景（D21-UNIT-005）。

    保守实现，不做完整 Rust 词法分析，但覆盖会影响匹配的构造：
    - 行注释 ``//``（含 ``///`` / ``//!`` 文档注释）
    - 块注释 ``/* ... */``（Rust 支持嵌套）
    - 普通字符串 ``"..."``、字节/c 字符串 ``b"..."`` / ``c"..."``（处理转义）
    - raw 字符串 ``r"..."`` / ``r#"..."#`` / ``br#"..."#``（任意 ``#`` 数量）
    - 字符字面量 ``'a'`` / ``'\\n'`` / ``'"'``（生命周期 ``'a`` 不当字面量）

    Args:
        content: Rust 源文件全文。

    Returns:
        等长文本，注释与字面量内容被空格替换（换行保留）。
    """
    out: list[str] = []
    i = 0
    n = len(content)

    def masked(start: int, end: int) -> None:
        for ch in content[start:end]:
            out.append(ch if ch in "\r\n" else " ")

    while i < n:
        ch = content[i]
        next_ch = content[i + 1] if i + 1 < n else ""

        if ch == "/" and next_ch == "/":
            end = content.find("\n", i)
            end = n if end == -1 else end
            masked(i, end)
            i = end
            continue

        if ch == "/" and next_ch == "*":
            # Rust 块注释可嵌套
            depth = 1
            j = i + 2
            while j < n and depth:
                if content.startswith("/*", j):
                    depth += 1
                    j += 2
                elif content.startswith("*/", j):
                    depth -= 1
                    j += 2
                else:
                    j += 1
            masked(i, j)
            i = j
            continue

        # 字符串字面量（含前缀）：前缀必须是独立 token，避免误吞 for/bar 等标识符
        prefix = ""
        if ch in ("b", "c", "r") and (i == 0 or not (content[i - 1].isalnum() or content[i - 1] == "_")):
            for candidate in _STRING_PREFIXES:
                if content.startswith(candidate, i):
                    prefix = candidate
                    break
        if prefix:
            j = i + len(prefix)
            if prefix in _RAW_STRING_PREFIXES:
                hashes = 0
                k = j
                while k < n and content[k] == "#":
                    hashes += 1
                    k += 1
                if k < n and content[k] == '"':
                    terminator = '"' + "#" * hashes
                    end = content.find(terminator, k + 1)
                    end = n if end == -1 else end + len(terminator)
                    masked(i, end)
                    i = end
                    continue
            elif j < n and content[j] == '"':
                end = _scan_escaped_string_end(content, j)
                masked(i, end)
                i = end
                continue

        if ch == '"':
            end = _scan_escaped_string_end(content, i)
            masked(i, end)
            i = end
            continue

        if ch == "'":
            end = _scan_char_literal_end(content, i)
            if end is not None:
                masked(i, end)
                i = end
                continue

        out.append(ch)
        i += 1

    return "".join(out)


def _scan_escaped_string_end(content: str, start: int) -> int:
    """返回普通字符串的结束下标（``start`` 指向起始双引号）。"""
    i = start + 1
    n = len(content)
    while i < n:
        if content[i] == "\\":
            i += 2
            continue
        if content[i] == '"':
            return i + 1
        i += 1
    return n


def _scan_char_literal_end(content: str, start: int) -> int | None:
    """识别字符字面量并返回结束下标；判定为生命周期时返回 None。"""
    n = len(content)
    j = start + 1
    if j >= n:
        return None
    if content[j] == "\\":
        k = j + 2  # 跳过多字节转义的首个字符，如 '\n' / '\u{...}' / '\''
        limit = start + 16
        while k < n and k <= limit:
            if content[k] == "'":
                return k + 1
            k += 1
        return None
    if j + 1 < n and content[j + 1] == "'":
        return j + 2
    return None


def extract_rust_tests(rust_path: Path) -> set[str]:
    """从 failure_injection.rs 提取真实 ``fn test_inject_*`` 测试名。

    注释（行/块/文档）、普通/raw 字符串与字符字面量中的伪声明会被屏蔽。

    Args:
        rust_path: failure_injection.rs 文件路径。

    Returns:
        测试函数名集合（不含 ``()``），如 ``{"test_inject_03_sidecar_crash_restart", ...}``。

    Raises:
        FileNotFoundError: 文件不存在。
    """
    if not rust_path.exists():
        raise FileNotFoundError(f"Rust failure_injection.rs not found: {rust_path}")
    content = rust_path.read_text(encoding="utf-8")
    code = _mask_rust_comments_and_strings(content)
    return set(_RUST_TEST_FN_RE.findall(code))


def _require_str(item: dict[str, Any], key: str, where: str, *, required: bool = True) -> str | None:
    """读取必填/可选字符串字段，缺失或类型不符即抛 MatrixError。"""
    if key not in item:
        if required:
            raise MatrixError(f"{where}: 缺必填字段 `{key}`")
        return None
    value = item[key]
    if not isinstance(value, str) or not value.strip():
        raise MatrixError(f"{where}.{key}: 必须是非空字符串，实际 {value!r}")
    return value.strip()


def _parse_rust_tests(item: dict[str, Any], where: str) -> tuple[str, ...]:
    """解析 ``rust_test``（字符串或非空字符串列表）为规范化元组。"""
    raw = item.get("rust_test")
    if raw is None:
        raise MatrixError(f"{where}: status=implemented 时必须声明 `rust_test`（Rust 测试函数名）")
    values = [raw] if isinstance(raw, str) else raw
    if not isinstance(values, list) or not values:
        raise MatrixError(f"{where}.rust_test: 必须是字符串或非空字符串列表，实际 {raw!r}")
    names: list[str] = []
    for value in values:
        if not isinstance(value, str) or not _RUST_IDENT_RE.fullmatch(value):
            raise MatrixError(f"{where}.rust_test: `{value!r}` 不是合法的 Rust 函数标识符")
        if value in names:
            raise MatrixError(f"{where}.rust_test: 重复声明 `{value}`")
        names.append(value)
    return tuple(names)


def _parse_scenario(index: int, item: Any) -> Scenario:
    """校验单条场景并转换为 ``Scenario``（schema 违规抛 MatrixError）。"""
    where = f"scenarios[{index}]"
    if not isinstance(item, dict):
        raise MatrixError(f"{where}: 必须是 mapping，实际 {type(item).__name__}")

    unknown = sorted(set(item) - _ALLOWED_SCENARIO_FIELDS)
    if unknown:
        raise MatrixError(f"{where}: 未知字段 {unknown}（允许字段 {sorted(_ALLOWED_SCENARIO_FIELDS)}）")

    scenario_id = _require_str(item, "id", where)
    assert scenario_id is not None  # required=True 已保证
    if not _ID_RE.fullmatch(scenario_id):
        raise MatrixError(f"{where}.id: `{scenario_id}` 必须是小写 kebab-case（如 sidecar-crash-restart）")
    where = f"scenarios[{index}]({scenario_id})"

    title = _require_str(item, "title", where)
    status = _require_str(item, "status", where)
    assert title is not None and status is not None
    if status not in _STATUSES:
        raise MatrixError(f"{where}.status: `{status}` 非法（允许 {sorted(_STATUSES)}）")

    pg_plan_raw = item.get("pg_plan_scenario")
    pg_plan_scenario: str | None = None
    if pg_plan_raw is not None:
        if isinstance(pg_plan_raw, int):
            pg_plan_scenario = str(pg_plan_raw)
        elif isinstance(pg_plan_raw, str) and _PG_PLAN_ID_RE.fullmatch(pg_plan_raw.strip()):
            pg_plan_scenario = pg_plan_raw.strip()
        else:
            raise MatrixError(f'{where}.pg_plan_scenario: `{pg_plan_raw!r}` 非法（应为 §17.6 编号，如 "3"）')

    source = item.get("source")
    if source is not None and source not in _SOURCES:
        raise MatrixError(f"{where}.source: `{source!r}` 非法（允许 {sorted(_SOURCES)}）")
    _require_str(item, "note", where, required=False)

    if status == STATUS_IMPLEMENTED:
        rust_tests = _parse_rust_tests(item, where)
        return Scenario(scenario_id, title, status, rust_tests, pg_plan_scenario)

    rationale = _require_str(item, "rationale", where)
    if "rust_test" in item:
        raise MatrixError(f"{where}: status=deferred 时不得声明 `rust_test`（先实现再改 status）")
    assert rationale is not None
    return Scenario(scenario_id, title, status, (), pg_plan_scenario)


def load_matrix(matrix_path: Path) -> Matrix:
    """读取并校验正本 YAML。

    Args:
        matrix_path: 正本文件路径。

    Returns:
        已校验的 ``Matrix``。

    Raises:
        MatrixError: 文件缺失、YAML 损坏或 schema 不合规。
    """
    if not matrix_path.is_file():
        raise MatrixError(
            f"失败注入矩阵正本不存在: {matrix_path}（预期受 Git 跟踪的 "
            "docs/governance/failure-injection-scenarios.yml）"
        )
    try:
        data = yaml.safe_load(matrix_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise MatrixError(f"正本 YAML 解析失败: {matrix_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise MatrixError(f"正本顶层必须是 mapping，实际 {type(data).__name__}: {matrix_path}")
    unknown = sorted(set(data) - _ALLOWED_TOP_FIELDS)
    if unknown:
        raise MatrixError(f"正本出现未知顶层字段 {unknown}（允许 {sorted(_ALLOWED_TOP_FIELDS)}）")

    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise MatrixError(f"正本 `version` 必须是整数，实际 {version!r}")
    if version != SUPPORTED_VERSION:
        raise MatrixError(f"正本 `version`={version} 不受支持（本脚本支持 {SUPPORTED_VERSION}）")

    rust_source = data.get("rust_source")
    if not isinstance(rust_source, str) or not rust_source.strip():
        raise MatrixError("正本缺 `rust_source`（failure_injection.rs 的相对仓库根路径）")
    rust_source = rust_source.strip()
    if Path(rust_source).is_absolute() or ".." in Path(rust_source).parts:
        raise MatrixError(f"正本 `rust_source` 必须是仓库内相对路径，实际 {rust_source!r}")

    items = data.get("scenarios")
    if not isinstance(items, list) or not items:
        raise MatrixError("正本 `scenarios` 必须是非空列表（不得静默当空集合）")

    scenarios: list[Scenario] = []
    seen_ids: dict[str, int] = {}
    seen_pg_plan: dict[str, str] = {}
    declared_tests: dict[str, str] = {}
    for index, item in enumerate(items):
        scenario = _parse_scenario(index, item)
        if scenario.id in seen_ids:
            raise MatrixError(
                f"scenarios[{index}] 重复 id `{scenario.id}`（首现于 scenarios[{seen_ids[scenario.id]}]）"
            )
        seen_ids[scenario.id] = index
        if scenario.pg_plan_scenario is not None:
            owner = seen_pg_plan.get(scenario.pg_plan_scenario)
            if owner is not None:
                raise MatrixError(
                    f"scenarios[{index}]({scenario.id}) 与 `{owner}` 重复声明 pg_plan_scenario="
                    f"{scenario.pg_plan_scenario}（编号必须唯一，编号复用请只保留语义正确的一条）"
                )
            seen_pg_plan[scenario.pg_plan_scenario] = scenario.id
        for name in scenario.rust_tests:
            previous = declared_tests.get(name)
            if previous is not None:
                raise MatrixError(
                    f"rust_test `{name}` 被 `{previous}` 与 `{scenario.id}` 重复声明（测试与场景必须一一对应）"
                )
            declared_tests[name] = scenario.id
        scenarios.append(scenario)

    return Matrix(path=matrix_path, rust_source=rust_source, scenarios=tuple(scenarios))


def compare_matrix(matrix: Matrix, rust_tests: set[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """比较正本与 Rust 实际测试，返回（缺失，未登记）。

    - 缺失：implemented 条目录声明的测试在 Rust 中不存在（重命名/删除测试后忘更新正本）。
    - 未登记：Rust 中存在但正本未登记的 ``test_inject_*`` 测试（新增测试未登记正本）。

    Args:
        matrix: 已校验的正本。
        rust_tests: ``extract_rust_tests`` 的返回值。

    Returns:
        ``(missing, unregistered)``；``missing`` 为 ``(场景 id, 测试名)`` 列表。
    """
    missing: list[tuple[str, str]] = []
    for scenario in matrix.implemented:
        for name in scenario.rust_tests:
            if name not in rust_tests:
                missing.append((scenario.id, name))
    declared = {name for scenario in matrix.implemented for name in scenario.rust_tests}
    unregistered = sorted(rust_tests - declared)
    return missing, unregistered


def _display_path(path: Path) -> str:
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="校验失败注入场景正本 YAML 与 Rust failure_injection.rs 的一致性。")
    parser.add_argument(
        "--matrix",
        type=Path,
        default=DEFAULT_MATRIX_PATH,
        help=f"正本 YAML 路径（默认 {DEFAULT_MATRIX_PATH}）",
    )
    parser.add_argument(
        "--rust-path",
        type=Path,
        default=None,
        help="failure_injection.rs 路径（默认取正本 `rust_source`，相对仓库根解析）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    # Windows 默认 stdout/stderr 编码可能不支持 § 等 non-ASCII 字符，
    # 显式 reconfigure 为 UTF-8 避免子进程 print 崩溃。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = _parse_args(argv if argv is not None else sys.argv[1:])

    try:
        matrix = load_matrix(args.matrix)
        rust_path = args.rust_path if args.rust_path is not None else ROOT / matrix.rust_source
        rust_tests = extract_rust_tests(rust_path)
    except MatrixError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        print("Hint: 传递 --rust-path 指定 failure_injection.rs，或修正正本的 `rust_source`。", file=sys.stderr)
        return 2

    missing, unregistered = compare_matrix(matrix, rust_tests)

    print("Failure injection coverage check:")
    print(f"  matrix       : {_display_path(matrix.path)}")
    print(f"  rust source  : {_display_path(rust_path)}")
    print(f"  implemented  ({len(matrix.implemented)} scenarios): {[s.id for s in matrix.implemented]}")
    print(f"  deferred     ({len(matrix.deferred)} scenarios): {[s.id for s in matrix.deferred]}")
    print(f"  rust tests   ({len(rust_tests)}): {sorted(rust_tests)}")

    if not missing and not unregistered:
        print("  Result: PASS — 正本与 Rust 测试一致。")
        return 0

    if missing:
        print("  MISSING（implemented 条目在 Rust 中找不到测试，检查测试是否改名/删除并同步正本）:")
        for scenario_id, name in missing:
            print(f"    - {scenario_id}: {name}")
    if unregistered:
        print("  UNREGISTERED（Rust 测试未在正本登记，补入 docs/governance/failure-injection-scenarios.yml）:")
        for name in unregistered:
            print(f"    - {name}")
    print("  Result: FAIL — 场景漂移。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
