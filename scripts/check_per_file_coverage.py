"""单个文件覆盖率门禁（D37 分层阈值 + 存量单调水位过渡清单）。

配置来源
--------
``pyproject.toml`` 的 ``[tool.custom_coverage]``：

- ``per_file_minimum``：默认阈值（未匹配分层路径的文件），始终 enforce；
- ``per_file_minimum_by_path``：按目录/文件分层阈值（最长前缀匹配）。阈值高于默认为「收紧分层」
  （由 ``enforce_layered`` 控制）；阈值低于默认为「放宽例外」，以登记阈值为唯一门禁，且必须
  登记 ``per_file_minimum_reevaluate_at`` 复核期（豁免必带有效期）；
- ``enforce_layered``：必须为 ``true``（``--guard`` 强制），分层阈值对全部文件立即生效。

根目录 ``coverage-file-floors.json``（与 ``coverage-baseline.json`` 同层）是存量未达分层阈值
文件的**单调水位过渡清单**（路径 → 整数基点下限）。语义：

- 新文件（含重命名/移动后的路径）没有条目，**立即**适用分层阈值，无过渡期、无豁免入口；
- 存量文件按条目下限判定，实测不得低于下限；下限只升不降，下调必须在 ``history`` 新增
  ``kind=lower`` 审批条目（``reason`` / ``approved_by`` 必填，``from_bp`` / ``to_bp`` 与
  新区间一致）；
- 实测已达分层阈值时条目必须删除：``--check`` 提示（不阻断），``--write-floors`` 清理。

判定优先级（冲突时前者优先）：**放宽例外 > 过渡清单 > 分层阈值**。放宽例外是机制内登记的文件级
阈值（Windows 专属分支等平台性覆盖来源，带复核期），已是该文件的唯一门禁；若再叠加过渡清单会
形成双重判据，故两者不得同时登记（配置层以 exit 2 拒绝）。

模式
----
- ``--check``（默认，CI 阻断）：用 ``coverage.json`` 逐文件判定；
- ``--report``：分层达标率 + 过渡清单对账（实测 bp vs 水位），不阻断；
- ``--guard [--base <rev>]``：静态校验 schema、``enforce_layered`` 必须为 true、条目指向的文件
  必须存在（僵尸条目）、阈值与水位相对 ``--base``（默认 ``origin/main``）不得回退、不得新增
  条目、下调必须带新增 ``lower`` 审批条目；
- ``--write-floors``：按实测抬升/清理条目（显式调用；文件缺失时按实测初始化），原子替换。

输入完整性（fail-closed，输入不可信时绝不静默判 PASS）
----------------------------------------------------
全部文件 ``num_statements`` 为 0 视为覆盖率采集故障；``[tool.coverage.run].source`` 声明
（排除 omit）的源码文件必须全部出现在 ``coverage.json``。

退出码
------
0 通过 / 1 门禁失败 / 2 输入非法（配置缺失、schema 坏、rev 不可解析、分母为 0 等）。
"""

import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from fnmatch import fnmatch
from pathlib import Path, PurePath

ROOT = Path(__file__).resolve().parent.parent

# 放宽例外复核期剩余天数 ≤ 该值时输出 ::warning:: 提醒（不阻断）
EXEMPTION_REMINDER_DAYS = 30
# 单次复核期最长窗口（天）：防止一次登记超长有效期绕过周期复核
MAX_EXEMPTION_WINDOW_DAYS = 366
# 存量单调水位过渡清单（路径 → 整数基点下限）
FLOORS_NAME = "coverage-file-floors.json"
FLOORS_SCHEMA_VERSION = 1
PYPROJECT_NAME = "pyproject.toml"
ORIGIN_MAIN = "origin/main"
ZERO_SHA = "0" * 40
_FULL_BP = 10000


class CoverageDataError(ValueError):
    """coverage.json / 配置结构非法（fail-closed：输入不可信时不得静默判 PASS）。"""


@dataclass(frozen=True)
class ExemptionReview:
    """放宽例外（登记阈值 < 默认阈值）的复核期检查结果。"""

    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    info: tuple[str, ...]


@dataclass(frozen=True)
class LowerApproval:
    """``history[].kind=lower`` 审批条目：唯一合法的水位下调通道。"""

    path: str
    from_bp: int
    to_bp: int
    reason: str
    approved_by: str
    at: str = ""

    def as_dict(self) -> dict[str, str | int]:
        payload: dict[str, str | int] = {
            "kind": "lower",
            "path": self.path,
            "from_bp": self.from_bp,
            "to_bp": self.to_bp,
            "reason": self.reason,
            "approved_by": self.approved_by,
        }
        if self.at:
            payload["at"] = self.at
        return payload


@dataclass(frozen=True)
class Floors:
    """存量单调水位过渡清单：``floors`` 为 路径 → 整数基点下限，``history`` 为下调审批留痕。"""

    floors: dict[str, int]
    history: tuple[LowerApproval, ...]


def _load_pyproject() -> dict:
    """读取 pyproject.toml；不可读/非 TOML 一律抛 CoverageDataError（fail-closed）。"""
    pyproject = ROOT / "pyproject.toml"
    try:
        with open(pyproject, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise CoverageDataError(f"无法读取 {pyproject}: {exc}") from exc


def _parse_custom_coverage(custom: object, label: str) -> tuple[int, list[tuple[str, int]], bool]:
    """把 ``[tool.custom_coverage]`` 表解析为 (默认阈值, 分层列表, enforce_layered)。"""
    if not isinstance(custom, dict):
        raise CoverageDataError(f"{label} 的 [tool.custom_coverage] 必须为表")
    default_threshold = custom.get("per_file_minimum", 80)
    if type(default_threshold) is not int:
        raise CoverageDataError(f"{label} 的 per_file_minimum 必须为整数，实际: {default_threshold!r}")
    by_path = custom.get("per_file_minimum_by_path", {})
    if not isinstance(by_path, dict):
        raise CoverageDataError(f"{label} 的 per_file_minimum_by_path 必须为表")
    layered: list[tuple[str, int]] = []
    for prefix, threshold in by_path.items():
        if not isinstance(prefix, str) or type(threshold) is not int:
            raise CoverageDataError(f"{label} 的 per_file_minimum_by_path 条目非法: {prefix!r} = {threshold!r}")
        layered.append((prefix, threshold))
    # 按前缀长度降序，最长前缀优先
    layered.sort(key=lambda kv: len(kv[0]), reverse=True)
    enforce_layered = custom.get("enforce_layered", True)
    if not isinstance(enforce_layered, bool):
        raise CoverageDataError(f"{label} 的 enforce_layered 必须为布尔值，实际: {enforce_layered!r}")
    return default_threshold, layered, enforce_layered


def load_config() -> tuple[int, list[tuple[str, int]], bool]:
    """读取 [tool.custom_coverage] 配置.

    返回 (default_threshold, layered_sorted, enforce_layered):
    - layered_sorted 按 prefix 长度降序，保证最长前缀优先匹配
    """
    custom = _load_pyproject().get("tool", {}).get("custom_coverage", {})
    return _parse_custom_coverage(custom, str(ROOT / PYPROJECT_NAME))


def load_reevaluate_windows() -> dict[str, date]:
    """读取 [tool.custom_coverage.per_file_minimum_reevaluate_at] 放宽例外复核期。

    非法日期/非字符串值抛 CoverageDataError；未登记的放宽例外由 review_exemptions 判定。
    """
    custom = _load_pyproject().get("tool", {}).get("custom_coverage", {})
    windows = custom.get("per_file_minimum_reevaluate_at", {})
    if not isinstance(windows, dict):
        raise CoverageDataError("per_file_minimum_reevaluate_at 必须为 [路径 = 'YYYY-MM-DD'] 表")
    parsed: dict[str, date] = {}
    for prefix, raw in windows.items():
        if not isinstance(prefix, str) or not isinstance(raw, str):
            raise CoverageDataError(f"per_file_minimum_reevaluate_at 条目非法: {prefix!r} = {raw!r}")
        try:
            parsed[prefix] = date.fromisoformat(raw)
        except ValueError as exc:
            raise CoverageDataError(f"{prefix}: 复核期 {raw!r} 不是合法日期（YYYY-MM-DD）") from exc
    return parsed


def load_source_scope() -> tuple[list[str], list[str]]:
    """读取 [tool.coverage.run] 的 source / omit（覆盖率源码范围单一正本，禁止脚本内双写）。"""
    run_cfg = _load_pyproject().get("tool", {}).get("coverage", {}).get("run", {})
    return _as_str_list(run_cfg.get("source", []), "source"), _as_str_list(run_cfg.get("omit", []), "omit")


def _as_str_list(value: object, key: str) -> list[str]:
    """把 TOML 中的字符串或字符串数组归一化为 list[str]，其它类型抛 CoverageDataError。"""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    raise CoverageDataError(f"[tool.coverage.run].{key} 必须为字符串或字符串数组")


def _normalize(file_path: str) -> str:
    """路径归一化为 / 分隔、无前导 ./ 形式（Windows 反斜杠同样归一）。"""
    return PurePath(file_path.replace("\\", "/")).as_posix().lstrip("./")


def _coverage_key(file_path: str, root: Path) -> str:
    """把 coverage.json 的 files 键归一化为相对 root 的 / 分隔路径（兼容绝对路径键）。"""
    normalized = file_path.replace("\\", "/")
    root_posix = root.as_posix().rstrip("/")
    if root_posix and normalized.lower().startswith(root_posix.lower() + "/"):
        normalized = normalized[len(root_posix) + 1 :]
    return _normalize(normalized)


def _bp_of(pct: float) -> int:
    """百分比向下取整到整数基点（如 82.61% → 8261，89.999% → 8999）。

    走 ``Decimal(str(pct))``：十进制字面量精确取整，不做四舍五入——水位若被抬到实测之上
    会让该文件必然判红，若被抬成阈值则等于提前收紧阈值。水位生成（``--write-floors``）与
    实测判定（``--check``）必须共用本函数，保证「实测 = 下限」的相等边界可通过。
    """
    return int(Decimal(str(pct)) * 100)


def _threshold_bp(threshold: int) -> int:
    """百分数阈值换算为整数基点（90 → 9000）。"""
    return threshold * 100


def match_threshold(file_path: str, default_threshold: int, layered: list[tuple[str, int]]) -> tuple[int, str | None]:
    """按最长前缀匹配返回文件应适用的阈值.

    路径归一化为 / 分隔后匹配：目录前缀做 ``startswith(prefix + "/")`` 判断；
    同时支持文件级条目（prefix 与归一化路径完全相等，2026-11-16 Agent 特性登记
    平台性覆盖来源例外时引入，见 pyproject 注释）。
    """
    normalized = _normalize(file_path)
    for prefix, threshold in layered:
        prefix_clean = prefix.rstrip("/")
        if prefix_clean and (normalized == prefix_clean or normalized.startswith(prefix_clean + "/")):
            return threshold, prefix
    return default_threshold, None


def _relaxed_prefixes(layered: list[tuple[str, int]], default_threshold: int) -> set[str]:
    """放宽例外前缀集合（登记阈值低于默认阈值的条目）。"""
    return {prefix for prefix, threshold in layered if threshold < default_threshold}


def review_exemptions(
    layered: list[tuple[str, int]],
    default_threshold: int,
    windows: dict[str, date],
    today: date,
) -> ExemptionReview:
    """检查放宽例外复核期：缺复核期/已逾期/僵尸登记为错误，临近到期为提醒。

    「豁免必带有效期」契约：任何登记阈值低于默认阈值的例外都必须有复核期，
    到期未复核即 fail-closed（由 main() 映射为 exit 2）。
    """
    errors: list[str] = []
    warnings: list[str] = []
    info: list[str] = []
    relaxed = sorted((prefix, threshold) for prefix, threshold in layered if threshold < default_threshold)
    for prefix, threshold in relaxed:
        window = windows.get(prefix)
        if window is None:
            errors.append(
                f"{prefix}: 登记阈值 {threshold}% 低于默认 {default_threshold}%，"
                "缺少 per_file_minimum_reevaluate_at 复核期（豁免必带有效期）"
            )
            continue
        days = (window - today).days
        if days < 0:
            errors.append(f"{prefix}: 豁免复核期 {window.isoformat()} 已逾期 {-days} 天，须复核后更新复核期或移除豁免")
            continue
        if days > MAX_EXEMPTION_WINDOW_DAYS:
            errors.append(
                f"{prefix}: 豁免复核期 {window.isoformat()} 距今天 {days} 天，超过单次最长窗口 "
                f"{MAX_EXEMPTION_WINDOW_DAYS} 天（禁止一次登记超长有效期）"
            )
            continue
        if days <= EXEMPTION_REMINDER_DAYS:
            warnings.append(f"{prefix}: 豁免复核期 {window.isoformat()} 剩余 {days} 天，请安排复核")
        info.append(f"{prefix}: 阈值 {threshold}%，豁免复核期 {window.isoformat()}（剩余 {days} 天）")

    relaxed_prefixes = {prefix for prefix, _ in relaxed}
    for prefix in sorted(set(windows) - relaxed_prefixes):
        errors.append(f"{prefix}: 复核期登记未匹配任何放宽例外（僵尸豁免），须回收该条目")
    return ExemptionReview(tuple(errors), tuple(warnings), tuple(info))


# ============================================================================
# 存量单调水位过渡清单（coverage-file-floors.json）
# ============================================================================


def _require_bp(value: object, label: str) -> int:
    """校验整数基点（0 ≤ bp < 10000）；``bool`` 不得冒充整数。"""
    if type(value) is not int or not 0 <= value < _FULL_BP:
        raise CoverageDataError(f"{label} 必须为 [0, {_FULL_BP}) 内整数基点，实际: {value!r}")
    return value


def _normalize_entry_path(value: object, label: str) -> str:
    """校验并归一化过渡清单条目路径（文件级、/ 分隔、无前导 ./）。"""
    if not isinstance(value, str) or not value.strip():
        raise CoverageDataError(f"{label} 路径必须为非空字符串，实际: {value!r}")
    normalized = _normalize(value)
    if normalized != value:
        raise CoverageDataError(f"{label} 路径必须为 / 分隔且无前导 ./ 的相对路径: {value!r}")
    if not normalized.endswith(".py"):
        raise CoverageDataError(f"{label} 只允许文件级条目（.py 结尾）: {value!r}")
    return normalized


def _validate_floors_history(raw: object) -> tuple[LowerApproval, ...]:
    """校验 history：只允许 ``kind=lower``（下调审批通道），reason/approved_by 必填且区间自洽。"""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise CoverageDataError("history 必须为 JSON 数组")
    entries: list[LowerApproval] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise CoverageDataError(f"history 条目必须为 JSON 对象，实际: {entry!r}")
        kind = entry.get("kind")
        if kind != "lower":
            raise CoverageDataError(f"history 条目 kind 只允许 lower（下调审批通道），实际: {kind!r}")
        path = _normalize_entry_path(entry.get("path"), f"history.lower({entry.get('path')!r})")
        from_bp = _require_bp(entry.get("from_bp"), f"history.lower({path}).from_bp")
        to_bp = _require_bp(entry.get("to_bp"), f"history.lower({path}).to_bp")
        if to_bp >= from_bp:
            raise CoverageDataError(f"history.lower({path}): to_bp {to_bp} 必须小于 from_bp {from_bp}")
        for key in ("reason", "approved_by"):
            value = entry.get(key)
            if not isinstance(value, str) or not value.strip():
                raise CoverageDataError(f"history.lower({path}) 缺少非空 {key}")
        at = entry.get("at", "")
        if not isinstance(at, str):
            raise CoverageDataError(f"history.lower({path}): at 必须为字符串")
        entries.append(
            LowerApproval(
                path=path,
                from_bp=from_bp,
                to_bp=to_bp,
                reason=str(entry["reason"]),
                approved_by=str(entry["approved_by"]),
                at=at,
            )
        )
    return tuple(entries)


def validate_floors(data: object, default_threshold: int, layered: list[tuple[str, int]]) -> Floors:
    """校验过渡清单结构；任何偏离都抛 CoverageDataError（fail-closed）。"""
    if not isinstance(data, dict):
        raise CoverageDataError(f"过渡清单根节点必须为 JSON 对象，实际: {type(data).__name__}")
    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version != FLOORS_SCHEMA_VERSION:
        raise CoverageDataError(f"schema_version 必须为 {FLOORS_SCHEMA_VERSION}，实际: {schema_version!r}")
    raw_floors = data.get("floors")
    if not isinstance(raw_floors, dict):
        raise CoverageDataError("floors 必须为 JSON 对象（路径 → 整数基点下限）")
    relaxed = _relaxed_prefixes(layered, default_threshold)
    floors: dict[str, int] = {}
    for raw_path, raw_bp in raw_floors.items():
        path = _normalize_entry_path(raw_path, "floors")
        floor_bp = _require_bp(raw_bp, f"floors[{path}]")
        if path in floors:
            raise CoverageDataError(f"floors 存在归一化后重复的路径: {path}")
        if floor_bp < _threshold_bp(default_threshold):
            raise CoverageDataError(
                f"{path}: 过渡水位 {floor_bp} 低于默认阈值 {default_threshold}%（默认阈值始终 enforce，无过渡空间）"
            )
        threshold, matched_prefix = match_threshold(path, default_threshold, layered)
        if matched_prefix is None:
            raise CoverageDataError(f"{path}: 未命中任何分层阈值（默认阈值无过渡空间），不得登记过渡水位")
        if matched_prefix in relaxed:
            raise CoverageDataError(
                f"{path}: 同时命中放宽例外 {matched_prefix} 与过渡清单（优先级冲突，只允许一种机制）"
            )
        if floor_bp >= _threshold_bp(threshold):
            raise CoverageDataError(f"{path}: 过渡水位 {floor_bp} 不得达到或超过分层阈值 {threshold}%（该条目应删除）")
        floors[path] = floor_bp
    return Floors(floors=floors, history=_validate_floors_history(data.get("history")))


def load_floors(
    path: Path,
    default_threshold: int,
    layered: list[tuple[str, int]],
    *,
    missing_ok: bool = False,
) -> Floors:
    """读取并校验过渡清单；文件缺失时默认 fail-closed（``missing_ok`` 仅供初始化路径）。"""
    if not path.is_file():
        if missing_ok:
            return Floors(floors={}, history=())
        raise CoverageDataError(f"过渡清单不存在（fail-closed，不做隐式空清单）: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CoverageDataError(f"无法读取 {path}: {exc}") from exc
    return validate_floors(raw, default_threshold, layered)


def _dump_floors(floors: dict[str, int], history: tuple[LowerApproval, ...], *, now: str) -> str:
    """稳定序列化（键排序、``ensure_ascii=False``、indent=2、末尾换行）。"""
    payload = {
        "schema_version": FLOORS_SCHEMA_VERSION,
        "updated_at": now,
        "floors": dict(sorted(floors.items())),
        "history": [entry.as_dict() for entry in history],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _write_floors_atomic(path: Path, text: str) -> None:
    """原子替换写回（同目录临时文件 + ``os.replace``），避免半写文件被后续门禁读到。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
        newline="\n",
    ) as handle:
        handle.write(text)
        temp_path = Path(handle.name)
    try:
        os.replace(temp_path, path)
    except OSError:
        temp_path.unlink(missing_ok=True)
        raise


def iter_source_files(source_specs: list[str], root: Path) -> Iterator[str]:
    """按 [tool.coverage.run].source 枚举源码 .py，产出相对 root 的 / 分隔路径。

    source 条目可为包目录（递归）或顶层模块名（``config`` → ``config.py``）；
    条目既非目录也非模块文件视为配置错误（改名后门禁静默失效），抛 CoverageDataError。
    """
    for spec in source_specs:
        normalized = _normalize(spec)
        candidate = root / normalized
        if candidate.is_dir():
            for path in sorted(candidate.rglob("*.py")):
                rel = _relative_to_root(path, root)
                if "__pycache__" in rel.split("/"):
                    continue
                yield rel
            continue
        module_file = candidate if candidate.suffix == ".py" else root / f"{normalized}.py"
        if module_file.is_file():
            yield _relative_to_root(module_file, root)
            continue
        raise CoverageDataError(f"[tool.coverage.run].source 条目既非目录也非模块文件: {spec!r}")


def _relative_to_root(path: Path, root: Path) -> str:
    """把磁盘路径转为相对 root 的 / 分隔路径（source 条目均在 root 下）。"""
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:  # pragma: no cover - source 条目必然位于 root 下（如符号链接越界）
        raise CoverageDataError(f"源码文件不在仓库根目录下: {path}") from None


def _is_omitted(rel_path: str, omit_patterns: list[str]) -> bool:
    """判断相对路径是否命中 [tool.coverage.run].omit（支持目录前缀与 fnmatch 通配）。"""
    for pattern in omit_patterns:
        clean = pattern.rstrip("/")
        if not clean:
            continue
        if rel_path == clean or rel_path.startswith(clean + "/") or fnmatch(rel_path, pattern):
            return True
    return False


def find_missing_source_files(
    files: dict[str, dict],
    source_specs: list[str],
    omit_patterns: list[str],
    root: Path,
) -> list[str]:
    """返回源码范围内未出现在 coverage.json 的文件（空文件跳过，避免无害噪音）。

    只遍历 coverage.json 已有键会掩盖漏采：凡 source 声明且非 omit 的源码文件
    必须被覆盖率统计覆盖，否则视为采集不完整。
    """
    covered = {_coverage_key(file_path, root) for file_path in files}
    missing: list[str] = []
    for rel_path in iter_source_files(source_specs, root):
        if rel_path in covered or _is_omitted(rel_path, omit_patterns):
            continue
        if not (root / rel_path).read_bytes().strip():
            continue
        missing.append(rel_path)
    return sorted(missing)


def _validate_file_entry(file_path: object, entry: object) -> None:
    """校验单个文件的 summary 结构，非法时抛 CoverageDataError。

    num_statements / missing_lines 用 ``type(...) is int`` 而非 isinstance：
    JSON 中 bool 是 int 子类，``True`` 不得被当作合法语句数。
    """
    if not isinstance(file_path, str):
        raise CoverageDataError(f"files 键必须为字符串: {file_path!r}")
    if not isinstance(entry, dict):
        raise CoverageDataError(f"{file_path}: 文件条目必须为 JSON 对象")
    summary = entry.get("summary")
    if not isinstance(summary, dict):
        raise CoverageDataError(f"{file_path}: summary 必须为 JSON 对象")

    stmts = summary.get("num_statements")
    if type(stmts) is not int or stmts < 0:
        raise CoverageDataError(f"{file_path}: num_statements 必须为非负整数")

    missing = summary.get("missing_lines")
    if type(missing) is not int or not 0 <= missing <= stmts:
        raise CoverageDataError(f"{file_path}: missing_lines 必须为 [0, {stmts}] 内整数")

    pct = summary.get("percent_covered")
    if isinstance(pct, bool) or not isinstance(pct, int | float) or not math.isfinite(pct) or not 0 <= pct <= 100:
        raise CoverageDataError(f"{file_path}: percent_covered 必须为 [0, 100] 内有限数值")


def _load_validated_files(cov_path: Path) -> dict[str, dict]:
    """读取并校验 coverage.json，返回 files 映射；任何异常结构均抛 CoverageDataError。

    缺 files / files 为空 / 条目结构损坏都视为输入不可信，由调用方以退出码 2 失败，
    避免「无输入」被误判为「全部达标」（fail-closed）。
    """
    try:
        with open(cov_path, encoding="utf-8") as f:
            cov = json.load(f)
    except (OSError, ValueError) as exc:
        raise CoverageDataError(f"无法读取 {cov_path}: {exc}") from exc

    if not isinstance(cov, dict):
        raise CoverageDataError("coverage.json 顶层必须为 JSON 对象")
    files = cov.get("files")
    if not isinstance(files, dict) or not files:
        raise CoverageDataError("coverage.json 缺少非空 files 对象")

    for file_path, entry in files.items():
        _validate_file_entry(file_path, entry)
    return files


def _report_layered(files: dict, default_threshold: int, layered: list[tuple[str, int]]) -> None:
    """review07-G14: 输出各分层前缀的达标率统计（不阻断，供 CI 观测分层门禁差距）。

    按 match_threshold 分组，统计每前缀：文件总数 / 达标数 / 平均覆盖率 / 未达标文件样例。
    未匹配分层的文件归入 "(default)"。输出到 stderr（::warning:: 语义，不改变退出码）。
    """
    groups: dict[str, dict] = {}
    for fp, d in sorted(files.items()):
        summary = d.get("summary", {})
        stmts = summary.get("num_statements", 0)
        if stmts == 0:
            continue
        pct = summary.get("percent_covered", 0)
        threshold, matched_prefix = match_threshold(fp, default_threshold, layered)
        key = matched_prefix or "(default)"
        g = groups.setdefault(
            key,
            {"threshold": threshold, "total": 0, "pass": 0, "sum_pct": 0.0, "below": []},
        )
        g["total"] += 1
        g["sum_pct"] += pct
        if pct >= threshold:
            g["pass"] += 1
        else:
            g["below"].append(f"{fp}({pct:.0f}%)")

    lines = ["::warning::[分层覆盖率] 达标率统计（review07-G14 测量，不阻断）："]
    for key, g in sorted(groups.items()):
        avg = g["sum_pct"] / g["total"] if g["total"] else 0.0
        status = f"{g['pass']}/{g['total']} 达标" if g["pass"] == g["total"] else f"{g['pass']}/{g['total']} 达标 ⚠"
        lines.append(
            f"  - {key:<12} threshold={g['threshold']}%  {status}  平均 {avg:.1f}%"
            + (f"  未达标: {', '.join(g['below'][:5])}" if g["below"] else "")
        )
    print("\n".join(lines), file=sys.stderr)


def _report_floors(files: dict[str, dict], floors: Floors) -> None:
    """过渡清单对账：逐条输出「实测基点 vs 登记水位」，偏差 ≠ 0 即为待回收/待补测信号。"""
    if not floors.floors:
        print(f"[INFO] [过渡清单] {FLOORS_NAME} 无条目（全部文件按分层阈值判定）")
        return
    normalized = {_coverage_key(file_path, ROOT): entry for file_path, entry in files.items()}
    print(f"[INFO] [过渡清单] {len(floors.floors)} 条存量水位（实测基点 vs 登记下限）：")
    for path, floor_bp in sorted(floors.floors.items()):
        entry = normalized.get(path)
        if entry is None:
            print(f"  - {path:<62} 缺失（文件已删除或改名，须删除该条目）")
            continue
        measured_bp = _bp_of(entry.get("summary", {}).get("percent_covered", 0))
        delta = measured_bp - floor_bp
        flag = "" if delta == 0 else ("  ⚠ 高于水位，可抬升" if delta > 0 else "  ⚠ 低于水位")
        print(f"  - {path:<62} {measured_bp:>5} vs {floor_bp:>5} ({delta:+d}){flag}")


def _check_input_integrity(files: dict[str, dict]) -> bool:
    """覆盖率输入完整性核对（全 0 语句 + 源码文件全覆盖），失败时打印诊断并返回 False。

    CI 语境下业务仓库（9 万+ 语句）不可能全 0；全 0 与源文件缺失均属采集故障，
    必须 exit 2 而非 SKIP/PASS。
    """
    total_statements = sum(entry.get("summary", {}).get("num_statements", 0) for entry in files.values())
    if total_statements == 0:
        print(
            f"ERROR: coverage.json 收录 {len(files)} 个文件但可执行语句总数为 0，"
            "CI 语境属覆盖率采集故障，按 fail-closed 退出（不得视为覆盖率通过）。"
        )
        return False

    try:
        source_specs, omit_patterns = load_source_scope()
        missing = find_missing_source_files(files, source_specs, omit_patterns, ROOT)
    except (CoverageDataError, OSError) as exc:
        print(f"ERROR: 源码完整性核对失败: {exc}")
        return False

    if missing:
        print(f"ERROR: {len(missing)} 个覆盖率源码文件未出现在 coverage.json（采集不完整，fail-closed）：")
        for rel_path in missing[:20]:
            print(f"  - {rel_path}")
        if len(missing) > 20:
            print(f"  ... 其余 {len(missing) - 20} 个省略")
        return False
    return True


def _print_table(title: str, rows: list[tuple[str, float, int, int, str]], extra_header: str = "") -> None:
    """打印失败明细表（文件 / 覆盖率 / 阈值或水位 / 语句 / 缺失行）。"""
    print(f"{title}\n")
    print(f"{'File':<70} {'Cov%':>6} {extra_header:>7} {'Stmts':>6} {'Miss':>6}")
    print("-" * 98)
    for path, pct, stmts, miss, label in rows:
        print(f"{path:<70} {pct:>5.1f}% {label:>7} {stmts:>6} {miss:>6}")


def run_check(
    files: dict[str, dict],
    default_threshold: int,
    layered: list[tuple[str, int]],
    enforce_layered: bool,
    floors: Floors,
) -> int:
    """``--check``：逐文件判定（优先级：放宽例外 > 过渡清单 > 分层阈值）。"""
    relaxed = _relaxed_prefixes(layered, default_threshold)
    below_relaxed: list[tuple[str, float, int, int, str]] = []
    below_floor: list[tuple[str, float, int, int, str]] = []
    below_default: list[tuple[str, float, int, int, str]] = []
    below_layered: list[tuple[str, float, int, int, str]] = []
    delete_hints: list[str] = []

    normalized: dict[str, dict] = {}
    for file_path, entry in files.items():
        normalized[_coverage_key(file_path, ROOT)] = entry

    for path, entry in sorted(normalized.items()):
        summary = entry.get("summary", {})
        stmts = summary.get("num_statements", 0)
        if stmts == 0:
            continue
        pct = summary.get("percent_covered", 0)
        missing_lines = summary.get("missing_lines", 0)
        threshold, matched_prefix = match_threshold(path, default_threshold, layered)
        if matched_prefix is not None and matched_prefix in relaxed:
            # 优先级 1：放宽例外以自身登记阈值为唯一门禁（豁免默认与分层阈值）
            if pct < threshold:
                below_relaxed.append((path, pct, stmts, missing_lines, str(threshold)))
            continue
        floor_bp = floors.floors.get(path)
        if floor_bp is not None:
            # 优先级 2：存量过渡清单（实测 ≥ 水位即通过；仍不得低于默认阈值，由 schema 保证）
            measured_bp = _bp_of(pct)
            if measured_bp < floor_bp:
                below_floor.append((path, pct, stmts, missing_lines, f"{floor_bp}bp"))
            if measured_bp >= _threshold_bp(threshold):
                delete_hints.append(
                    f"{path}: 实测 {measured_bp}bp ≥ 分层阈值 {_threshold_bp(threshold)}bp，"
                    f"请删除 {FLOORS_NAME} 中该条目"
                )
            continue
        # 优先级 3：分层阈值（enforce_layered 控制）；默认阈值始终 enforce
        if pct < default_threshold:
            below_default.append((path, pct, stmts, missing_lines, f"{default_threshold}%"))
        elif pct < threshold:
            below_layered.append((path, pct, stmts, missing_lines, f"{threshold}%"))

    zombie_entries = [path for path in sorted(floors.floors) if path not in normalized]
    for hint in delete_hints:
        print(f"[INFO] [过渡清单] {hint}")

    if below_relaxed:
        _print_table(
            f"FAIL: {len(below_relaxed)} file(s) below registered per-file threshold:", below_relaxed, "Thresh"
        )
        return 1

    if below_floor:
        _print_table(
            f"FAIL: {len(below_floor)} file(s) below {FLOORS_NAME} floor（存量单调水位，只升不降）:",
            below_floor,
            "Floor",
        )
        return 1

    if below_default:
        _print_table(
            f"FAIL: {len(below_default)} file(s) below {default_threshold}% (default threshold):",
            below_default,
            "Thresh",
        )
        return 1

    if zombie_entries:
        print(
            f"FAIL: {len(zombie_entries)} 个过渡清单条目指向的文件不在覆盖率报告中"
            f"（文件已删除/改名，须同 PR 删除条目）:"
        )
        for path in zombie_entries:
            print(f"  - {path}")
        return 1

    if below_layered:
        mode = "ENFORCE" if enforce_layered else "ADVISORY"
        _print_table(f"[{mode}] {len(below_layered)} file(s) below layered threshold:", below_layered, "Thresh")
        if enforce_layered:
            return 1
        print(f"\nPASS: All files >= {default_threshold}% (default). {len(below_layered)} advisory warnings above.")
        return 0

    print(
        f"PASS: All source files have coverage >= required threshold (default {default_threshold}%, "
        f"layered enforce={enforce_layered}, floors={len(floors.floors)})."
    )
    return 0


# ============================================================================
# --guard：静态 schema 与跨版本单调性
# ============================================================================


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _verify_rev(rev: str) -> None:
    result = _git("rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    if result.returncode != 0:
        raise CoverageDataError(f"git rev 不可解析: {rev!r}")


def _file_text_in_rev(rev: str, relative_path: str) -> str | None:
    """返回 ``rev:relative_path`` 的内容；该版本无此文件时返回 None。

    用 ``git ls-tree`` 判定「路径不存在」而非 ``cat-file -e`` 的任意失败：后者会把对象缺失
    （浅历史 / 损坏仓库）也当成「无此文件」，使跨版本校验静默降级为 bootstrap（fail-open）。
    """
    listing = _git("ls-tree", "--name-only", rev, "--", relative_path)
    if listing.returncode != 0:
        raise CoverageDataError(f"读取 {rev} 的目录树失败: {listing.stderr.strip()}")
    if not listing.stdout.strip():
        return None
    result = _git("show", f"{rev}:{relative_path}")
    if result.returncode != 0:
        raise CoverageDataError(f"读取 {rev}:{relative_path} 失败: {result.stderr.strip()}")
    return result.stdout


def _lower_identity(entry: LowerApproval) -> tuple[str, int]:
    """审批条目的稳定身份（忽略 reason/at 等描述字段，防止补字段即视作「新增」）。"""
    return entry.path, entry.to_bp


def _has_new_lower_for(head: Floors, base: Floors, path: str, from_bp: int, to_bp: int) -> bool:
    """head 是否为该路径新增了合法 ``lower`` 审批条目（唯一合法下调通道）。"""
    known = {_lower_identity(entry) for entry in base.history}
    return any(
        _lower_identity(entry) not in known and entry.path == path and entry.from_bp == from_bp and entry.to_bp == to_bp
        for entry in head.history
    )


def _floors_violations(head: Floors, base: Floors) -> list[str]:
    """过渡清单相对基准版本的回退/绕过项（空列表即通过）。"""
    violations: list[str] = []
    for path, base_bp in sorted(base.floors.items()):
        head_bp = head.floors.get(path)
        if head_bp is None:
            continue  # 删除条目 = 收紧，始终允许
        if head_bp < base_bp and not _has_new_lower_for(head, base, path, base_bp, head_bp):
            violations.append(
                f"{path}: 过渡水位 {head_bp}bp < 基准 {base_bp}bp（只升不降；确需下调须在 history "
                "新增 kind=lower 条目并填写 reason / approved_by）"
            )
    for path in sorted(set(head.floors) - set(base.floors)):
        violations.append(f"{path}: 不得新增过渡清单条目（新文件/改名立即适用分层阈值；存量回退须补测而非登记）")
    return violations


def _threshold_violations(
    default_threshold: int,
    layered: list[tuple[str, int]],
    base_default: int,
    base_layered: list[tuple[str, int]],
) -> list[str]:
    """分层阈值相对基准版本的回退项（阈值下调即等于批量放宽全部文件）。"""
    violations: list[str] = []
    if default_threshold < base_default:
        violations.append(f"默认阈值 {default_threshold}% < 基准 {base_default}%")
    head_map = dict(layered)
    base_map = dict(base_layered)
    for prefix, base_threshold in sorted(base_map.items()):
        head_threshold = head_map.get(prefix)
        if head_threshold is None:
            violations.append(f"分层前缀 {prefix} 被删除（其文件回落到默认阈值）")
        elif head_threshold < base_threshold:
            violations.append(f"{prefix}: 阈值 {head_threshold}% < 基准 {base_threshold}%")
    return violations


def run_guard(
    args: argparse.Namespace,
    default_threshold: int,
    layered: list[tuple[str, int]],
    enforce_layered: bool,
) -> int:
    """``--guard``：静态校验过渡清单与阈值配置，必要时与 ``--base`` 比对单调性。"""
    floors = load_floors(args.floors, default_threshold, layered)
    violations: list[str] = []
    if not enforce_layered:
        violations.append(f"{PYPROJECT_NAME} 的 enforce_layered 必须为 true（关闭即绕过分层门禁）")
    for path in sorted(floors.floors):
        if not (ROOT / path).is_file():
            violations.append(f"{path}: 过渡清单条目指向不存在的文件（僵尸条目/改名残留，须删除该条目）")
    if violations:
        # 静态问题与 git rev 无关，先报先退（避免 rev 不可解析掩盖配置本身的问题）
        _print_violations(violations)
        return 1

    base_rev = (args.base or "").strip()
    if not base_rev:
        raise CoverageDataError("--base 显式给出但为空字符串")
    if base_rev == ZERO_SHA:
        print("guard: bootstrap（--base 为全 0 SHA，首次引入过渡清单）")
        return 0

    _verify_rev(base_rev)
    base_text = _file_text_in_rev(base_rev, PYPROJECT_NAME)
    if base_text is None:
        raise CoverageDataError(f"{base_rev}:{PYPROJECT_NAME} 不存在，无法比对阈值")
    try:
        base_config = tomllib.loads(base_text)
    except tomllib.TOMLDecodeError as exc:
        raise CoverageDataError(f"{base_rev}:{PYPROJECT_NAME} 解析失败: {exc}") from exc
    base_default, base_layered, base_enforce = _parse_custom_coverage(
        base_config.get("tool", {}).get("custom_coverage", {}), f"{base_rev}:{PYPROJECT_NAME}"
    )
    if not base_enforce and enforce_layered:
        print(f"[INFO] [guard] {base_rev} 的 enforce_layered=false → HEAD 已翻转为 true（收紧）")
    violations.extend(_threshold_violations(default_threshold, layered, base_default, base_layered))

    base_floors_text = _file_text_in_rev(base_rev, FLOORS_NAME)
    if base_floors_text is None:
        if violations:
            _print_violations(violations)
            return 1
        print(f"guard: bootstrap（{base_rev} 无 {FLOORS_NAME}），仅校验 schema 与阈值不回退")
        return 0
    try:
        base_floors_raw = json.loads(base_floors_text)
    except json.JSONDecodeError as exc:
        raise CoverageDataError(f"{base_rev}:{FLOORS_NAME} 不是合法 JSON: {exc}") from exc
    base_floors = validate_floors(base_floors_raw, base_default, base_layered)
    violations.extend(_floors_violations(floors, base_floors))

    if violations:
        _print_violations(violations)
        return 1
    print(f"guard: 通过（{len(floors.floors)} 条过渡水位，阈值不回退，对比基准 {base_rev}；实测校验由 --check 承担）")
    return 0


def _print_violations(violations: list[str]) -> None:
    print(f"::error::过渡清单/覆盖率阈值配置校验失败（{len(violations)} 项）：", file=sys.stderr)
    for message in violations:
        print(f"  - {message}", file=sys.stderr)


# ============================================================================
# --write-floors：按实测抬升 / 清理（显式调用）
# ============================================================================


def _measured_bp(files: dict[str, dict]) -> dict[str, int]:
    """覆盖率报告中 路径 → 实测整数基点（跳过 0 语句文件）。"""
    measured: dict[str, int] = {}
    for file_path, entry in files.items():
        summary = entry.get("summary", {})
        if summary.get("num_statements", 0) == 0:
            continue
        measured[_coverage_key(file_path, ROOT)] = _bp_of(summary.get("percent_covered", 0))
    return measured


def _floor_candidate(path: str, measured_bp: int, default_threshold: int, layered: list[tuple[str, int]]) -> int | None:
    """返回该文件应登记的水位；不适用过渡清单（未命中分层 / 已达阈值 / 命中放宽例外）时返回 None。"""
    threshold, matched_prefix = match_threshold(path, default_threshold, layered)
    if matched_prefix is None:
        return None
    if matched_prefix in _relaxed_prefixes(layered, default_threshold):
        return None
    default_bp = _threshold_bp(default_threshold)
    if measured_bp < default_bp or measured_bp >= _threshold_bp(threshold):
        return None
    return measured_bp


def run_write_floors(
    args: argparse.Namespace,
    default_threshold: int,
    layered: list[tuple[str, int]],
) -> int:
    """``--write-floors``：文件缺失时按实测初始化；已存在时只抬升/清理，永不新增条目。"""
    files = _load_validated_files(args.coverage_file)
    # 写回前同样要求输入完整：残缺报告会让条目「文件不在报告中」被误判为删除而批量回收，
    # 等于把水位永久擦掉（fail-open），故这里与 --check 共用同一完整性门。
    if not _check_input_integrity(files):
        return 2
    measured = _measured_bp(files)
    initializing = not args.floors.is_file()
    existing = load_floors(args.floors, default_threshold, layered, missing_ok=True)

    updated: dict[str, int] = {}
    raised: list[str] = []
    removed: list[str] = []
    for path, floor_bp in sorted(existing.floors.items()):
        measured_bp = measured.get(path)
        candidate = None if measured_bp is None else _floor_candidate(path, measured_bp, default_threshold, layered)
        if candidate is None or measured_bp is None:
            removed.append(path)
            continue
        if candidate > floor_bp:
            raised.append(f"{path}: {floor_bp}bp -> {candidate}bp")
        updated[path] = candidate

    if initializing:
        for path, measured_bp in sorted(measured.items()):
            candidate = _floor_candidate(path, measured_bp, default_threshold, layered)
            if candidate is not None:
                updated[path] = candidate
        print(f"write-floors: 初始化 {FLOORS_NAME}（{len(updated)} 条存量水位）")

    now = args.now or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = _dump_floors(updated, existing.history, now=now)
    if not initializing and not raised and not removed and updated == existing.floors:
        print(f"write-floors: 无需变更（{len(updated)} 条水位均已达实测，无条目待回收）")
        return 0

    _write_floors_atomic(args.floors, text)
    for message in raised:
        print(f"  + {message}")
    for path in removed:
        print(f"  - {path}（已达标或文件不存在，回收条目）")
    print(f"write-floors: 写回 {args.floors}（{len(updated)} 条水位）")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Per-file coverage gate (D37 分层阈值 + 存量单调水位过渡清单).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="（默认）用 coverage.json 逐文件判定")
    mode.add_argument(
        "--report",
        action="store_true",
        help="输出分层达标率与过渡清单对账（不阻断，用于 review07-G14 测量）",
    )
    mode.add_argument("--guard", action="store_true", help="静态校验过渡清单 schema 与跨版本单调性")
    mode.add_argument(
        "--write-floors",
        dest="write_floors",
        action="store_true",
        help="按实测抬升/清理过渡清单（显式调用，原子替换）",
    )
    parser.add_argument("--coverage-file", type=Path, default=ROOT / "coverage.json", help="coverage.json 路径")
    parser.add_argument("--floors", type=Path, default=ROOT / FLOORS_NAME, help="过渡清单路径")
    parser.add_argument(
        "--base",
        default=ORIGIN_MAIN,
        help=f"guard 对比基准 rev（默认 {ORIGIN_MAIN}；全 0 SHA 视为 bootstrap）",
    )
    parser.add_argument("--now", default=None, help="覆盖 updated_at 的时间戳（测试用）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        default_threshold, layered, enforce_layered = load_config()
        windows = load_reevaluate_windows()
    except CoverageDataError as exc:
        print(f"ERROR: {exc}")
        return 2

    review = review_exemptions(layered, default_threshold, windows, date.today())
    if review.errors:
        print("ERROR: 覆盖率豁免配置非法（豁免必带有效期契约）：")
        for message in review.errors:
            print(f"  - {message}")
        return 2
    for message in review.warnings:
        print(f"::warning::[覆盖率豁免复核期] {message}", file=sys.stderr)
    for message in review.info:
        print(f"[INFO] [覆盖率豁免] {message}")

    try:
        if args.guard:
            return run_guard(args, default_threshold, layered, enforce_layered)
        if args.write_floors:
            return run_write_floors(args, default_threshold, layered)

        files = _load_validated_files(args.coverage_file)
        if not _check_input_integrity(files):
            return 2
        floors = load_floors(args.floors, default_threshold, layered)
        if args.report:
            _report_layered(files, default_threshold, layered)
            _report_floors(files, floors)
            return 0
        return run_check(files, default_threshold, layered, enforce_layered, floors)
    except CoverageDataError as exc:
        print(f"ERROR: {exc}")
        return 2
    except OSError as exc:
        print(f"ERROR: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
