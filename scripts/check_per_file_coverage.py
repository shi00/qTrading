"""单个文件覆盖率门禁（D37 分层阈值 + 存量过渡清单 + 全仓逐文件高水位棘轮）。

配置来源
--------
``pyproject.toml`` 的 ``[tool.custom_coverage]``：

- ``per_file_minimum``：默认阈值（未匹配分层路径的文件），始终 enforce；
- ``per_file_minimum_by_path``：按目录/文件分层阈值（最长前缀匹配）。阈值高于默认为「收紧分层」
  （由 ``enforce_layered`` 控制）；阈值低于默认为「放宽例外」，以登记阈值为唯一门禁，且必须
  登记 ``per_file_minimum_reevaluate_at`` 复核期（豁免必带有效期）；
- ``enforce_layered``：必须为 ``true``（``--guard`` 强制），分层阈值对全部文件立即生效；
- ``per_file_cap`` / ``per_file_cap_by_path``：方案 A 风险分层封顶（默认 85，core/ strategies/
  95，data/ services/ utils/ 90，ui/ app/ 85）。封顶只限制逐文件高水位抬升上限，永不低于
  硬底线（``max(cap, floor)``）；已达标文件（cap == floor）不写入水位条目。

根目录 ``coverage-file-floors.json``（与 ``coverage-baseline.json`` 同层）是
**双段式逐文件水位**：

- ``floors``（v1 沿用）：存量未达分层阈值文件的单调过渡下限（``_bp_of(percent_covered)`` 口径）；
  新文件（含重命名/移动后的路径）没有条目，立即适用分层阈值；下调必须在 ``history`` 新增
  ``kind=lower`` 审批条目（``reason`` / ``approved_by`` 必填）；
- ``watermarks``（v2 新增，稀疏存储）：已达分层阈值且封顶高于硬底线的文件高水位
  （``{"bp": 9500, "missing": 2, "zero": true}``）。口径与 ``check_coverage_ratchet.py`` 同源：
  ``denominator = num_statements + num_branches``（启用分支时），
  ``missing = missing_lines + missing_branches``，``measured_bp = covered * 10000 // denominator``；
  判定为 OR 容忍（``measured_bp >= bp`` 或 ``missing <= 水位 missing``），按 50bp 整档抬升、
  余量 = ``noise_margin_bp``（20bp）+ 一个整档（50bp）、封顶不超 ``cap``（余量必须叠加整档：
  分档取整会吞掉余量，仅扣 20bp 时水位可能只比实测低 1 个覆盖单元）。高水位条目只升不降，
  删除/改名由 ``--write-floors`` 自动迁键；
  文件仍存在却删掉条目（或改名后新键缺失）等于放宽至分层硬底线，``--guard`` 一律阻断。

判定优先级（冲突时前者优先）：**放宽例外 > 过渡清单 > 分层阈值 + 高水位**。放宽例外是机制内
登记的文件级阈值（Windows 专属分支等平台性覆盖来源，带复核期），已是该文件的唯一门禁；若再叠加
过渡清单会形成双重判据，故两者不得同时登记（配置层以 exit 2 拒绝）。

模式
----
- ``--check``（默认，CI 阻断）：用 ``coverage.json`` 逐文件判定；``--files <p...>`` 为本地
  单文件快检（跳过全仓漏采检查与未选中文件的僵尸条目，但要求被选文件真实采集到）；
- ``--report``：分层达标率 + 过渡清单对账（实测 bp vs 水位），不阻断；
- ``--guard [--base <rev>] [--main-tip <rev>]``：静态校验 schema、``enforce_layered`` 必须为
  true、过渡清单条目指向的文件必须存在（僵尸条目）、阈值/封顶/水位相对 ``--base``（默认
  ``origin/main``）不得回退（含「文件仍存在却删掉高水位条目」「改名后新键缺失」，两者都
  等于回落到分层硬底线）、``floors`` 不得新增、下调必须带新增 ``lower`` 审批条目、
  ``noise_margin_bp`` / ``step_bp`` 只降不升（治理参数无 ``lower`` 通道，放宽即令棘轮停滞）；
  ``--main-tip`` 下对「相对 base 前进」（水位抬升 / 新增高水位条目 / ``missing`` 收缩）强制校验
  ``source_tree_sha == HEAD`` 源码树指纹（防 Merge Queue 批处理中陈旧实测合入）；
- ``--write-floors``：按实测抬升/清理 ``floors`` 与 ``watermarks``，原子替换；必须提供
  ``--coverage-meta``（新鲜度核验），指纹失配时安全跳过。

输入完整性（fail-closed，输入不可信时绝不静默判 PASS）
----------------------------------------------------
全部文件 ``num_statements`` 为 0 视为覆盖率采集故障；``[tool.coverage.run].source`` 声明
（排除 omit）的源码文件必须全部出现在 ``coverage.json``。

退出码
------
0 通过 / 1 门禁失败 / 2 输入非法（配置缺失、schema 坏、rev 不可解析、分母为 0 等）。
"""

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from fnmatch import fnmatch
from pathlib import Path, PurePath

try:  # 直接运行 `python scripts/check_per_file_coverage.py` 时 scripts/ 即 sys.path[0]
    import ratchet_common
except ModuleNotFoundError:  # 以 `scripts.check_per_file_coverage` 导入（pytest / 其他脚本）
    from scripts import ratchet_common

ROOT = Path(__file__).resolve().parent.parent

# 放宽例外复核期剩余天数 ≤ 该值时输出 ::warning:: 提醒（不阻断）
EXEMPTION_REMINDER_DAYS = 30
# 单次复核期最长窗口（天）：防止一次登记超长有效期绕过周期复核
MAX_EXEMPTION_WINDOW_DAYS = 366
# 存量单调水位过渡清单（路径 → 整数基点下限）与逐文件高水位
FLOORS_NAME = "coverage-file-floors.json"
FLOORS_SCHEMA_VERSION = 2
FLOORS_SCHEMA_VERSION_V1 = 1
PYPROJECT_NAME = "pyproject.toml"
ORIGIN_MAIN = "origin/main"
ZERO_SHA = "0" * 40
DEFAULT_TREE_REV = ORIGIN_MAIN
# 高水位抬升参数（与 check_coverage_ratchet.py 同源：50bp 分档 + 20bp 余量）
WATERMARK_STEP_BP = 50
WATERMARK_NOISE_MARGIN_BP = 20
_FULL_BP = 10000
_COMMIT_HEX = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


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
class Watermark:
    """逐文件高水位条目（整数语句+分支口径，稀疏存储）。"""

    bp: int
    missing: int
    zero: bool = False

    def as_dict(self) -> dict[str, int | bool]:
        payload: dict[str, int | bool] = {"bp": self.bp, "missing": self.missing}
        if self.zero:
            payload["zero"] = True
        return payload


@dataclass(frozen=True)
class Floors:
    """``coverage-file-floors.json`` 的内存模型（v1 兼容读取，v2 双段水位）。"""

    floors: dict[str, int]
    history: tuple[LowerApproval, ...]
    watermarks: dict[str, Watermark] = field(default_factory=dict)
    baseline_commit: str | None = None
    noise_margin_bp: int = WATERMARK_NOISE_MARGIN_BP
    step_bp: int = WATERMARK_STEP_BP
    source_tree_sha: str | None = None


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


def _parse_caps(
    custom: object,
    label: str,
    default_threshold: int,
    layered: list[tuple[str, int]],
) -> tuple[int, list[tuple[str, int]]]:
    """解析 ``per_file_cap`` / ``per_file_cap_by_path``（方案 A 风险分层封顶）。

    封顶永不低于硬底线（``max(cap, floor)`` 由 ``effective_cap_bp`` 保证），配置层只拒绝
    「显式声明 cap 低于该前缀硬底线」与非法取值——否则棘轮会退化成「封顶 = 底线」。
    """
    if not isinstance(custom, dict):
        raise CoverageDataError(f"{label} 的 [tool.custom_coverage] 必须为表")
    default_cap = custom.get("per_file_cap", default_threshold)
    if type(default_cap) is not int or not 0 < default_cap <= 100:
        raise CoverageDataError(f"{label} 的 per_file_cap 必须为 (0, 100] 内整数，实际: {default_cap!r}")
    if default_cap < default_threshold:
        raise CoverageDataError(
            f"{label} 的 per_file_cap {default_cap}% 低于默认阈值 {default_threshold}%（封顶不得低于硬底线）"
        )
    by_path = custom.get("per_file_cap_by_path", {})
    if not isinstance(by_path, dict):
        raise CoverageDataError(f"{label} 的 per_file_cap_by_path 必须为表")
    caps: list[tuple[str, int]] = []
    for prefix, cap in by_path.items():
        if not isinstance(prefix, str) or type(cap) is not int or not 0 < cap <= 100:
            raise CoverageDataError(f"{label} 的 per_file_cap_by_path 条目非法: {prefix!r} = {cap!r}")
        floor, _ = match_threshold(prefix, default_threshold, layered)
        if cap < floor:
            raise CoverageDataError(f"{label}: {prefix} 的封顶 {cap}% 低于该前缀硬底线 {floor}%（封顶不得低于硬底线）")
        caps.append((prefix, cap))
    caps.sort(key=lambda kv: len(kv[0]), reverse=True)
    return default_cap, caps


def load_caps(
    default_threshold: int | None = None,
    layered: list[tuple[str, int]] | None = None,
) -> tuple[int, list[tuple[str, int]]]:
    """读取方案 A 封顶配置；缺省时退回分层阈值（等价「无额外保护带」）。"""
    if default_threshold is None or layered is None:
        default_threshold, layered, _ = load_config()
    custom = _load_pyproject().get("tool", {}).get("custom_coverage", {})
    return _parse_caps(custom, str(ROOT / PYPROJECT_NAME), default_threshold, layered)


def file_cap_bp(file_path: str, default_cap: int, caps: list[tuple[str, int]]) -> int:
    """按最长前缀匹配返回文件的封顶（整数基点）。"""
    cap, _ = match_threshold(file_path, default_cap, caps)
    return _threshold_bp(cap)


def effective_cap_bp(
    file_path: str,
    default_threshold: int,
    layered: list[tuple[str, int]],
    default_cap: int,
    caps: list[tuple[str, int]],
) -> int:
    """有效封顶 = ``max(封顶, 硬底线)``：封顶永不低于硬底线，防止棘轮退化。"""
    floor_bp = _threshold_bp(match_threshold(file_path, default_threshold, layered)[0])
    return max(file_cap_bp(file_path, default_cap, caps), floor_bp)


def load_branch_setting() -> bool | None:
    """读取 ``[tool.coverage.run].branch``（缺失时返回 None，仅用于与报告口径交叉核对）。"""
    try:
        run_cfg = _load_pyproject().get("tool", {}).get("coverage", {}).get("run", {})
    except CoverageDataError:
        return None
    value = run_cfg.get("branch") if isinstance(run_cfg, dict) else None
    return value if isinstance(value, bool) else None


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


def _validate_watermarks(raw: object) -> dict[str, Watermark]:
    """校验 ``watermarks``（v2 稀疏高水位）：bp 区间、missing 非负、zero 仅布尔。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise CoverageDataError("watermarks 必须为 JSON 对象（路径 → {bp, missing}）")
    watermarks: dict[str, Watermark] = {}
    for raw_path, raw_entry in raw.items():
        path = _normalize_entry_path(raw_path, "watermarks")
        if not isinstance(raw_entry, dict):
            raise CoverageDataError(f"watermarks[{path}] 必须为 JSON 对象")
        bp = _require_bp(raw_entry.get("bp"), f"watermarks[{path}].bp")
        missing = raw_entry.get("missing")
        if type(missing) is not int or missing < 0:
            raise CoverageDataError(f"watermarks[{path}].missing 必须为非负整数，实际: {missing!r}")
        zero = raw_entry.get("zero", False)
        if not isinstance(zero, bool):
            raise CoverageDataError(f"watermarks[{path}].zero 必须为布尔值，实际: {zero!r}")
        watermarks[path] = Watermark(bp=bp, missing=missing, zero=zero)
    return watermarks


def _require_commit_sha(value: object, label: str) -> str:
    if not isinstance(value, str) or not _COMMIT_HEX.fullmatch(value):
        raise CoverageDataError(f"{label} 必须为小写十六进制 commit SHA，实际: {value!r}")
    return value


def validate_floors(data: object, default_threshold: int, layered: list[tuple[str, int]]) -> Floors:
    """校验双段水位文件结构（v1 兼容读取，v2 完整校验）；任何偏离都抛 CoverageDataError。"""
    if not isinstance(data, dict):
        raise CoverageDataError(f"过渡清单根节点必须为 JSON 对象，实际: {type(data).__name__}")
    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version not in (FLOORS_SCHEMA_VERSION_V1, FLOORS_SCHEMA_VERSION):
        raise CoverageDataError(
            f"schema_version 必须为 {FLOORS_SCHEMA_VERSION_V1} 或 {FLOORS_SCHEMA_VERSION}，实际: {schema_version!r}"
        )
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

    watermarks: dict[str, Watermark] = {}
    baseline_commit: str | None = None
    source_tree_sha: str | None = None
    noise_margin_bp = WATERMARK_NOISE_MARGIN_BP
    step_bp = WATERMARK_STEP_BP
    if schema_version == FLOORS_SCHEMA_VERSION:
        watermarks = _validate_watermarks(data.get("watermarks"))
        overlap = sorted(set(watermarks) & set(floors))
        if overlap:
            raise CoverageDataError(
                f"同文件不得同时登记 floors 与 watermarks（过渡水位达标后应回收 floors 再进入高水位）: {overlap[0]}"
            )
        if data.get("baseline_commit") is not None:
            baseline_commit = _require_commit_sha(data["baseline_commit"], "baseline_commit")
        if data.get("source_tree_sha") is not None:
            value = data["source_tree_sha"]
            if not isinstance(value, str) or not _SHA256_HEX.fullmatch(value):
                raise CoverageDataError(f"source_tree_sha 必须为 64 位小写十六进制 SHA-256，实际: {value!r}")
            source_tree_sha = value
        noise_margin_bp = _require_bp(data.get("noise_margin_bp", WATERMARK_NOISE_MARGIN_BP), "noise_margin_bp")
        step_bp = data.get("step_bp", WATERMARK_STEP_BP)
        if type(step_bp) is not int or step_bp <= 0:
            raise CoverageDataError(f"step_bp 必须为正整数，实际: {step_bp!r}")
    return Floors(
        floors=floors,
        history=_validate_floors_history(data.get("history")),
        watermarks=watermarks,
        baseline_commit=baseline_commit,
        noise_margin_bp=noise_margin_bp,
        step_bp=step_bp,
        source_tree_sha=source_tree_sha,
    )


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


def _dump_floors(state: Floors, *, now: str, updated_by_run: str | None = None) -> str:
    """稳定序列化（键排序、``ensure_ascii=False``、indent=2、末尾换行）。"""
    payload: dict[str, object] = {"schema_version": FLOORS_SCHEMA_VERSION}
    if state.baseline_commit:
        payload["baseline_commit"] = state.baseline_commit
    if state.source_tree_sha:
        payload["source_tree_sha"] = state.source_tree_sha
    payload["updated_at"] = now
    if updated_by_run:
        payload["updated_by_run"] = updated_by_run
    payload["noise_margin_bp"] = state.noise_margin_bp
    payload["step_bp"] = state.step_bp
    payload["floors"] = dict(sorted(state.floors.items()))
    payload["watermarks"] = {path: state.watermarks[path].as_dict() for path in sorted(state.watermarks)}
    payload["history"] = [entry.as_dict() for entry in state.history]
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _write_floors_atomic(path: Path, text: str) -> None:
    """原子替换写回（同目录临时文件 + ``os.replace``），避免半写文件被后续门禁读到。"""
    try:
        ratchet_common.atomic_write_text(path, text)
    except ratchet_common.RatchetError as exc:
        raise CoverageDataError(f"写回 {path} 失败: {exc}") from exc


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


def _load_coverage_document(cov_path: Path) -> tuple[dict[str, dict], bool | None]:
    """读取并校验 coverage.json，返回 ``(files, meta.branch_coverage)``。

    缺 files / files 为空 / 条目结构损坏都视为输入不可信，由调用方以退出码 2 失败，
    避免「无输入」被误判为「全部达标」（fail-closed）。分支口径仅作为可选信号返回，
    由高水位判定按需强校验。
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
    meta = cov.get("meta")
    branch = meta.get("branch_coverage") if isinstance(meta, dict) else None
    return files, branch if isinstance(branch, bool) else None


def _load_validated_files(cov_path: Path) -> dict[str, dict]:
    """读取并校验 coverage.json，仅返回 files 映射（供不需要分支口径的路径复用）。"""
    return _load_coverage_document(cov_path)[0]


def _resolve_branch_flag(branch: bool | None, *, strict: bool) -> bool:
    """解析语句/分支口径：``strict`` 时缺少 ``meta.branch_coverage`` 即 fail-closed。

    非严格模式（历史单测/无分支工程）退回语句口径。``strict`` 仅在高水位条目非空或
    写回路径启用，确保逐文件口径与整体 ``check_coverage_ratchet.py`` 完全同源。
    """
    if branch is None:
        if strict:
            raise CoverageDataError("coverage.json 缺少 meta.branch_coverage（无法判定语句/分支口径），fail-closed")
        return False
    configured = load_branch_setting()
    if configured is not None and configured != branch:
        raise CoverageDataError(
            f"coverage.json 的 meta.branch_coverage={branch} 与 {PYPROJECT_NAME} [tool.coverage.run].branch="
            f"{configured} 不一致（口径混乱，须重新采集）"
        )
    return branch


def measured_watermark(entry: dict, *, branch: bool) -> tuple[int, int] | None:
    """返回 ``(measured_bp, missing)``；语句数为 0 时返回 None（``zero`` 文件）。

    口径与 ``check_coverage_ratchet.py`` 同源：``denominator = num_statements + num_branches``，
    ``missing = missing_lines + missing_branches``，``measured_bp = covered * 10000 // denominator``。
    """
    summary = entry.get("summary", {})
    stmts = summary.get("num_statements", 0)
    if stmts == 0:
        return None
    missing_lines = summary.get("missing_lines", 0)
    denominator = stmts
    missing = missing_lines
    if branch:
        num_branches = summary.get("num_branches")
        missing_branches = summary.get("missing_branches")
        if type(num_branches) is not int or type(missing_branches) is not int:
            raise CoverageDataError("启用分支口径时单个文件缺少 num_branches / missing_branches（fail-closed）")
        if not 0 <= missing_branches <= num_branches or not 0 <= missing_lines <= stmts:
            raise CoverageDataError("分支/语句缺失数越界（fail-closed）")
        denominator += num_branches
        missing += missing_branches
    if denominator <= 0:
        return None
    return (denominator - missing) * _FULL_BP // denominator, missing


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


def _watermark_for(
    path: str, watermarks: Mapping[str, Watermark], reverse_renames: Mapping[str, str]
) -> Watermark | None:
    """取文件的高水位条目：本路径优先，其次经 ``-M50%`` 重命名映射继承旧路径水位。"""
    entry = watermarks.get(path)
    if entry is None:
        old = reverse_renames.get(path)
        if old is not None:
            entry = watermarks.get(old)
    return entry


def _watermark_ok(measured_bp: int, measured_missing: int, watermark: Watermark) -> bool:
    """OR 容忍：实测覆盖率不低于水位，或缺失数不多于水位（防小文件重构抖动）。"""
    return ratchet_common.watermark_satisfied(measured_bp, measured_missing, watermark.as_dict())


def _write_step_summary(rows: list[tuple[str, str, str, str]]) -> None:
    """把逐文件棘轮状态写入 ``$GITHUB_STEP_SUMMARY``（未设置时静默跳过）。"""
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target or not rows:
        return
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write("### 逐文件覆盖率棘轮（floors / watermarks）\n\n")
            handle.write("| 文件 | 实测 | 门槛 / 水位 | 状态 |\n|---|---|---|---|\n")
            for row in rows:
                handle.write("| " + " | ".join(row) + " |\n")
    except OSError:
        print("::warning::无法写入 $GITHUB_STEP_SUMMARY（仅影响仪表盘，不影响判定）", file=sys.stderr)


def run_check(
    files: dict[str, dict],
    default_threshold: int,
    layered: list[tuple[str, int]],
    enforce_layered: bool,
    floors: Floors,
    *,
    branch: bool = False,
    renames: Mapping[str, str] | None = None,
    selected: set[str] | None = None,
) -> int:
    """``--check``：逐文件判定（优先级：放宽例外 > 过渡清单 > 分层阈值 + 高水位）。

    ``selected`` 为 ``--files`` 本地快检的文件集合：跳过全仓漏采核对与未选中文件的僵尸条目，
    但被选文件必须真实采集到（由调用方保证）。
    """
    relaxed = _relaxed_prefixes(layered, default_threshold)
    reverse_renames = {new: old for old, new in (renames or {}).items()}
    below_relaxed: list[tuple[str, float, int, int, str]] = []
    below_floor: list[tuple[str, float, int, int, str]] = []
    below_default: list[tuple[str, float, int, int, str]] = []
    below_layered: list[tuple[str, float, int, int, str]] = []
    below_watermark: list[tuple[str, float, int, int, str]] = []
    delete_hints: list[str] = []
    summary_rows: list[tuple[str, str, str, str]] = []

    normalized: dict[str, dict] = {}
    for file_path, entry in files.items():
        normalized[_coverage_key(file_path, ROOT)] = entry

    for path, entry in sorted(normalized.items()):
        if selected is not None and path not in selected:
            continue
        summary = entry.get("summary", {})
        stmts = summary.get("num_statements", 0)
        if stmts == 0:
            continue
        pct = summary.get("percent_covered", 0)
        missing_lines = summary.get("missing_lines", 0)
        threshold, matched_prefix = match_threshold(path, default_threshold, layered)
        watermark = _watermark_for(path, floors.watermarks, reverse_renames)
        basis = measured_watermark(entry, branch=branch) if watermark is not None else None
        measured_bp = basis[0] if basis is not None else None
        measured_missing = basis[1] if basis is not None else 0
        if matched_prefix is not None and matched_prefix in relaxed:
            # 优先级 1：放宽例外以自身登记阈值为唯一门禁（豁免默认与分层阈值），叠加高水位
            hard_bp = _threshold_bp(threshold)
            if pct < threshold or (measured_bp is not None and measured_bp < hard_bp):
                below_relaxed.append((path, pct, stmts, missing_lines, f"{threshold}%"))
            elif watermark is not None and basis is not None and not _watermark_ok(*basis, watermark):
                below_relaxed.append((path, pct, stmts, missing_lines, f"wm {watermark.bp}bp"))
            if watermark is not None and basis is not None:
                summary_rows.append(
                    (
                        path,
                        f"{basis[0] / 100:.2f}%",
                        f"豁免 {threshold}% / wm {watermark.bp}bp",
                        "OK" if _watermark_ok(*basis, watermark) else "FAIL",
                    )
                )
            continue
        floor_bp = floors.floors.get(path)
        if floor_bp is not None:
            # 优先级 2：存量过渡清单（实测 ≥ 水位即通过；仍不得低于默认阈值，由 schema 保证）
            bp = _bp_of(pct)
            if bp < floor_bp:
                below_floor.append((path, pct, stmts, missing_lines, f"{floor_bp}bp"))
            if bp >= _threshold_bp(threshold):
                delete_hints.append(
                    f"{path}: 实测 {bp}bp ≥ 分层阈值 {_threshold_bp(threshold)}bp，请删除 {FLOORS_NAME} 中该条目"
                )
            summary_rows.append((path, f"{bp / 100:.2f}%", f"floor {floor_bp}bp", "OK" if bp >= floor_bp else "FAIL"))
            continue
        # 优先级 3：分层阈值（enforce_layered 控制）；默认阈值始终 enforce；叠加高水位
        if pct < default_threshold:
            below_default.append((path, pct, stmts, missing_lines, f"{default_threshold}%"))
        elif pct < threshold:
            below_layered.append((path, pct, stmts, missing_lines, f"{threshold}%"))
        elif watermark is not None and basis is not None and not _watermark_ok(*basis, watermark):
            below_watermark.append((path, pct, stmts, measured_missing, f"wm {watermark.bp}bp"))
        if watermark is not None and basis is not None:
            summary_rows.append(
                (
                    path,
                    f"{basis[0] / 100:.2f}%",
                    f"分层 {threshold}% / wm {watermark.bp}bp",
                    "OK" if _watermark_ok(*basis, watermark) else "FAIL",
                )
            )

    zombie_entries = [path for path in sorted(floors.floors) if path not in normalized]
    for hint in delete_hints:
        print(f"[INFO] [过渡清单] {hint}")
    _write_step_summary(summary_rows)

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

    if selected is None and zombie_entries:
        print(
            f"FAIL: {len(zombie_entries)} 个过渡清单条目指向的文件不在覆盖率报告中"
            f"（文件已删除/改名，须同 PR 删除条目）:"
        )
        for path in zombie_entries:
            print(f"  - {path}")
        return 1

    if below_watermark:
        _print_table(
            f"FAIL: {len(below_watermark)} file(s) below {FLOORS_NAME} watermark（逐文件高水位只升不降）:",
            below_watermark,
            "Wm",
        )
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
        f"layered enforce={enforce_layered}, floors={len(floors.floors)}, watermarks={len(floors.watermarks)})."
    )
    return 0


# ============================================================================
# --guard：静态 schema 与跨版本单调性
# ============================================================================


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    try:
        return ratchet_common.run_git(*args)
    except ratchet_common.RatchetError as exc:
        raise CoverageDataError(str(exc)) from exc


def _verify_rev(rev: str) -> None:
    try:
        ratchet_common.verify_rev(rev)
    except ratchet_common.RatchetError as exc:
        raise CoverageDataError(str(exc)) from exc


def _file_text_in_rev(rev: str, relative_path: str) -> str | None:
    """返回 ``rev:relative_path`` 的内容；该版本无此文件时返回 None。

    委托 ``ratchet_common.file_text_in_rev``：用 ``git ls-tree`` 判定「路径不存在」而非
    ``cat-file -e`` 的任意失败，避免对象缺失被误判为 bootstrap（fail-open）。
    """
    try:
        return ratchet_common.file_text_in_rev(rev, relative_path)
    except ratchet_common.RatchetError as exc:
        raise CoverageDataError(str(exc)) from exc


def _compute_source_tree_sha(rev: str) -> str:
    """Python 域源码树指纹（纯文档改动不改变指纹，故文档 PR 不让自动 PR 无故停滞）。"""
    try:
        return ratchet_common.compute_source_tree_sha(rev, "python")
    except ratchet_common.RatchetError as exc:
        raise CoverageDataError(f"计算 {rev} 的源码树指纹失败: {exc}") from exc


def _load_rename_map(base_rev: str) -> dict[str, str]:
    """可信重命名映射：基准优先取基准版本的 ``baseline_commit``，否则回退 ``base_rev``。

    ``baseline_commit`` 是「上次写回时的提交」：它是 HEAD 祖先（且非全 0）时，跨 PR 未写回
    窗口（PR-A 的 ``git mv`` 已合入、自动写回 PR 尚未合并）里的改名为 diff 基准所需——此时
    ``base_rev``（merge-base）已在改名之后，只按它检测会返回空映射，PR-B 因基线仍是旧路径而
    丢失改名继承（P2-2）。锚点陈旧（squash / rebase 后不是 HEAD 祖先）或全 0 时只告警并回退
    ``base_rev``，不 fail-closed（否则修复 PR 会被 base 侧旧锚点死锁）。只信 git 中的基准文件，
    不信工作区可被 PR 修改的值。
    """
    text = _file_text_in_rev(base_rev, FLOORS_NAME)
    anchor = base_rev
    if text is not None:
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CoverageDataError(f"{base_rev}:{FLOORS_NAME} 不是合法 JSON: {exc}") from exc
        if isinstance(raw, dict) and raw.get("schema_version") == FLOORS_SCHEMA_VERSION:
            commit = raw.get("baseline_commit")
            if isinstance(commit, str) and commit:
                _require_commit_sha(commit, f"{base_rev}:{FLOORS_NAME}.baseline_commit")
                if commit.strip("0") and _git("merge-base", "--is-ancestor", commit, "HEAD").returncode == 0:
                    anchor = commit
                else:
                    print(
                        f"[WARN] 基线 baseline_commit {commit[:12]}… 不是 HEAD 祖先（全 0 占位，"
                        f"或 squash/rebase 历史重写），改名继承改用 {base_rev[:12]}… 为基准",
                        file=sys.stderr,
                    )
    try:
        return ratchet_common.detect_git_renames(anchor)
    except ratchet_common.RatchetError as exc:
        raise CoverageDataError(str(exc)) from exc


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


def _cap_violations(
    default_cap: int,
    caps: list[tuple[str, int]],
    base_default_cap: int,
    base_caps: list[tuple[str, int]],
) -> list[str]:
    """封顶相对基准版本的回退项（封顶下调等于放宽高水位，必须阻断）。"""
    violations: list[str] = []
    if default_cap < base_default_cap:
        violations.append(f"per_file_cap {default_cap}% < 基准 {base_default_cap}%")
    head_map = dict(caps)
    base_map = dict(base_caps)
    for prefix, base_cap in sorted(base_map.items()):
        head_cap = head_map.get(prefix)
        if head_cap is None:
            violations.append(f"封顶前缀 {prefix} 被删除（其文件回落到默认封顶）")
        elif head_cap < base_cap:
            violations.append(f"{prefix}: 封顶 {head_cap}% < 基准 {base_cap}%")
    return violations


def _param_violations(head: Floors, base: Floors) -> list[str]:
    """高水位棘轮治理参数的不可豁免单调守卫（``noise_margin_bp`` / ``step_bp`` 只降不升）。

    两者不是水位数值本身：抬高余量或分档会让抬升公式 ``量化(实测 - 余量)`` 永远落不到新档，
    高水位棘轮静默停滞，因此不提供 ``lower`` 审批通道。v1 基准无这两字段时读取回落默认值
    （与当前口径一致），不构成误判；head 删键亦回落默认值，若基准已收紧仍会被判违规。
    """
    violations: list[str] = []
    if head.noise_margin_bp > base.noise_margin_bp:
        violations.append(
            f"noise_margin_bp {head.noise_margin_bp} > 基准 {base.noise_margin_bp}"
            "（余量只降不升，抬高余量等于让高水位棘轮静默停滞）"
        )
    if head.step_bp > base.step_bp:
        violations.append(f"step_bp {head.step_bp} > 基准 {base.step_bp}（分档只降不升，抬高分档等于让高水位棘轮停滞）")
    return violations


def _watermark_violations(head: Floors, base: Floors, *, renames: Mapping[str, str] | None = None) -> list[str]:
    """高水位相对基准版本的回退/绕过项（空列表即通过；只升不降，下调须新增 ``lower`` 审批条目）。

    「删除条目」对 ``watermarks`` **不是收紧**：条目消失后该文件的判定回落到分层硬底线，
    等于静默放宽。故这里显式拦截三类绕过：

    1. 文件仍存在于 HEAD 却删掉其高水位条目；
    2. ``git mv`` 后旧键被删而新键缺失（旧条目已删、判定侧无从继承）；
    3. 改名后在新路径登记更低水位 / 更大 ``missing``（新路径优先命中即绕过「只升不降」）。

    改名比对与判定侧的继承共用 ``renames``（``-M50%`` 映射），避免两份逻辑各自演化；旧键仍在
    时不视为丢失（判定侧继承旧水位，``--write-floors`` 下轮迁键）。仅「文件已物理删除」
    （``HEAD`` 中亦无该路径）放行；``zero: true`` 的 0 语句保留不删键，不落入删除分支。
    """
    violations: list[str] = []
    for path, base_wm in sorted(base.watermarks.items()):
        new_path = renames.get(path) if renames else None
        if new_path is not None and new_path != path:
            renamed_wm = head.watermarks.get(new_path)
            if renamed_wm is None:
                # 旧键仍在：判定侧经 ``-M50%`` 映射继承旧水位（下轮 ``--write-floors`` 再迁键），
                # 棘轮未丢失；只有旧键也一并消失才是真的回落到硬底线。
                if path not in head.watermarks:
                    violations.append(
                        f"{path} → {new_path}: 改名后高水位条目消失（旧条目已删且新路径未登记，"
                        "判定侧无从继承，等于放宽至分层硬底线）"
                    )
            else:
                if renamed_wm.bp < base_wm.bp and not _has_new_lower_for(head, base, path, base_wm.bp, renamed_wm.bp):
                    violations.append(
                        f"{path} → {new_path}: 改名后高水位 {renamed_wm.bp}bp < 原 {base_wm.bp}bp"
                        f"（改名不得降低水位；确需下调须在 history 新增 path={path} 的 kind=lower 条目"
                        "并填写 reason / approved_by）"
                    )
                if renamed_wm.missing > base_wm.missing:
                    violations.append(
                        f"{path} → {new_path}: 改名后高水位 missing {renamed_wm.missing} > 原 {base_wm.missing}（只降不升）"
                    )
            continue
        head_wm = head.watermarks.get(path)
        if head_wm is None:
            if _file_text_in_rev("HEAD", path) is not None:
                violations.append(
                    f"{path}: 高水位条目消失，但文件仍存在于 HEAD（删除高水位条目等于放宽至分层硬底线；"
                    "确需下调须在 history 新增 kind=lower 条目并填写 reason / approved_by）"
                )
            continue  # 文件已物理删除：条目随文件回收，属于收紧
        if head_wm.bp < base_wm.bp and not _has_new_lower_for(head, base, path, base_wm.bp, head_wm.bp):
            violations.append(
                f"{path}: 高水位 {head_wm.bp}bp < 基准 {base_wm.bp}bp（只升不降；确需下调须在 history "
                "新增 kind=lower 条目并填写 reason / approved_by）"
            )
        if head_wm.missing > base_wm.missing:
            violations.append(f"{path}: 高水位 missing {head_wm.missing} > 基准 {base_wm.missing}（只降不升）")
    return violations


def _raised_beyond(head: Floors, base: Floors, *, renames: Mapping[str, str] | None = None) -> bool:
    """head 是否相对 base 前进了任一水位（``floors`` 或 ``watermarks``）。

    前进形态四类：``floors`` 水位抬升、高水位 ``bp`` 抬升、高水位 ``missing`` 收缩、新增高水位
    条目（新文件开始受高水位约束）。四者都只能由 ``--write-floors`` 按实测产生，故漏判任一形态
    都会让陈旧写回工件借该形态绕过 ``--main-tip`` 的新鲜度硬校验。

    ``git mv`` 改名后的新键不算新增条目：判定侧经 ``-M50%`` 映射继承旧水位，故按 ``renames``
    排除「基准已建档路径」的改名目标（与 ``_watermark_violations`` 共用同一映射，避免两份逻辑
    各自演化）；改名前后两键并存（继承中）时逐一比对，避免只按映射取键而漏掉真实抬升。基准未
    建档的路径即使改名，其新键仍属「新文件进入高水位清单」，按新增条目处理。
    """
    if any(head.floors.get(path, 0) > bp for path, bp in base.floors.items()):
        return True
    renamed_to: set[str] = set()
    for path, base_wm in base.watermarks.items():
        new_path = (renames or {}).get(path)
        if new_path:
            renamed_to.add(new_path)
        for key in (path, new_path) if new_path else (path,):
            head_wm = head.watermarks.get(key)
            if head_wm is not None and (head_wm.bp > base_wm.bp or head_wm.missing < base_wm.missing):
                return True
    return any(path not in base.watermarks and path not in renamed_to for path in head.watermarks)


def _freshness_violations(head: Floors) -> list[str]:
    """水位前进（抬升 / 新增高水位条目 / ``missing`` 收缩）的源码树新鲜度硬校验（Merge Queue 批处理安全）。"""
    if not head.source_tree_sha:
        return ["水位前进缺少 source_tree_sha（必须由 --write-floors 按实测源码树写入）"]
    current = _compute_source_tree_sha("HEAD")
    if head.source_tree_sha != current:
        return [
            f"source_tree_sha {head.source_tree_sha[:12]}… 与 HEAD 源码树指纹 {current[:12]}… 不一致"
            "（自动写回工件已陈旧，需基于最新 main 重跑写回）"
        ]
    return []


def run_guard(
    args: argparse.Namespace,
    default_threshold: int,
    layered: list[tuple[str, int]],
    enforce_layered: bool,
    default_cap: int,
    caps: list[tuple[str, int]],
) -> int:
    """``--guard``：静态校验双段水位与阈值/封顶配置，并与 ``--base`` / ``--main-tip`` 比对单调性。"""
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

    main_tip = (args.main_tip or "").strip() or None
    base_rev = (args.base or "").strip()
    if not base_rev:
        raise CoverageDataError("--base 显式给出但为空字符串")
    if base_rev == ZERO_SHA:
        if main_tip is not None:
            _verify_rev(main_tip)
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
    base_custom = base_config.get("tool", {}).get("custom_coverage", {})
    base_default, base_layered, base_enforce = _parse_custom_coverage(base_custom, f"{base_rev}:{PYPROJECT_NAME}")
    base_default_cap, base_caps = _parse_caps(base_custom, f"{base_rev}:{PYPROJECT_NAME}", base_default, base_layered)
    if not base_enforce and enforce_layered:
        print(f"[INFO] [guard] {base_rev} 的 enforce_layered=false → HEAD 已翻转为 true（收紧）")
    violations.extend(_threshold_violations(default_threshold, layered, base_default, base_layered))
    violations.extend(_cap_violations(default_cap, caps, base_default_cap, base_caps))

    base_floors_text = _file_text_in_rev(base_rev, FLOORS_NAME)
    if base_floors_text is None:
        if violations:
            _print_violations(violations)
            return 1
        print(f"guard: bootstrap（{base_rev} 无 {FLOORS_NAME}），仅校验 schema 与阈值/封顶不回退")
        return 0
    try:
        base_floors_raw = json.loads(base_floors_text)
    except json.JSONDecodeError as exc:
        raise CoverageDataError(f"{base_rev}:{FLOORS_NAME} 不是合法 JSON: {exc}") from exc
    base_floors = validate_floors(base_floors_raw, base_default, base_layered)
    violations.extend(_floors_violations(floors, base_floors))
    violations.extend(_param_violations(floors, base_floors))
    # 高水位比对与改名继承共用同一 ``-M50%`` 映射（v1 基准无 watermarks 时无需触 git）。
    base_renames = _load_rename_map(base_rev) if base_floors.watermarks else {}
    violations.extend(_watermark_violations(floors, base_floors, renames=base_renames))

    if violations:
        _print_violations(violations)
        return 1

    if main_tip is not None:
        if _raised_beyond(floors, base_floors, renames=base_renames):
            problems = _freshness_violations(floors)
            if problems:
                _print_violations(problems)
                return 1
        _verify_rev(main_tip)
        tip_text = _file_text_in_rev(main_tip, FLOORS_NAME)
        tip_config = _file_text_in_rev(main_tip, PYPROJECT_NAME)
        if tip_text is not None and (
            floors.floors != base_floors.floors or floors.watermarks != base_floors.watermarks
        ):
            tip_default, tip_layered, _ = _parse_custom_coverage(
                (tomllib.loads(tip_config) if tip_config else {}).get("tool", {}).get("custom_coverage", {}),
                f"{main_tip}:{PYPROJECT_NAME}",
            )
            tip_floors = validate_floors(json.loads(tip_text), tip_default, tip_layered)
            # 陈旧分支删除主干新建档路径的高水位条目同样视为放宽，故 tip 比对也带改名映射。
            tip_renames = _load_rename_map(main_tip) if tip_floors.watermarks else {}
            tip_violations = _watermark_violations(floors, tip_floors, renames=tip_renames)
            for path, tip_bp in sorted(tip_floors.floors.items()):
                head_bp = floors.floors.get(path)
                if head_bp is not None and head_bp < tip_bp:
                    tip_violations.append(f"{path}: 过渡水位 {head_bp}bp < {main_tip} 的 {tip_bp}bp（只升不降）")
            if tip_violations:
                _print_violations(tip_violations)
                return 1

    print(
        f"guard: 通过（{len(floors.floors)} 条过渡水位 / {len(floors.watermarks)} 条高水位，"
        f"阈值与封顶不回退，对比基准 {base_rev}；实测校验由 --check 承担）"
    )
    return 0


def _print_violations(violations: list[str]) -> None:
    print(f"::error::过渡清单/覆盖率阈值配置校验失败（{len(violations)} 项）：", file=sys.stderr)
    for message in violations:
        print(f"  - {message}", file=sys.stderr)


# ============================================================================
# --write-floors：按实测抬升 / 清理（显式调用）
# ============================================================================


def _measured_bp(files: dict[str, dict]) -> dict[str, int]:
    """覆盖率报告中 路径 → 实测整数基点（``floors`` 口径，跳过 0 语句文件）。"""
    measured: dict[str, int] = {}
    for file_path, entry in files.items():
        summary = entry.get("summary", {})
        if summary.get("num_statements", 0) == 0:
            continue
        measured[_coverage_key(file_path, ROOT)] = _bp_of(summary.get("percent_covered", 0))
    return measured


def _measured_watermarks(files: dict[str, dict], *, branch: bool) -> dict[str, tuple[int, int]]:
    """覆盖率报告中 路径 → (整数基点, missing)（``watermarks`` 口径，语句+分支）。"""
    measured: dict[str, tuple[int, int]] = {}
    for file_path, entry in files.items():
        basis = measured_watermark(entry, branch=branch)
        if basis is not None:
            measured[_coverage_key(file_path, ROOT)] = basis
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


def _sha256_file(path: Path) -> str:
    if not path.is_file():
        raise CoverageDataError(f"文件不存在，无法核验指纹: {path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_coverage_meta(path: Path | None) -> dict[str, str]:
    """加载 ``ci-coverage`` 产出的快照元数据（写回新鲜度核验的唯一依据）。"""
    if path is None:
        raise CoverageDataError("--write-floors 必须提供 --coverage-meta（写回新鲜度核验）")
    if not path.is_file():
        raise CoverageDataError(f"覆盖率快照元数据不存在: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CoverageDataError(f"{path} 不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CoverageDataError(f"{path} 根节点必须为 JSON 对象")
    keys = ("source_sha", "source_tree_sha", "pyproject_sha256")
    missing = [key for key in keys if not isinstance(data.get(key), str) or not data[key].strip()]
    if missing:
        raise CoverageDataError(f"{path} 缺少非空字段: {', '.join(missing)}")
    tree_sha, pyproject_sha = data["source_tree_sha"], data["pyproject_sha256"]
    if not isinstance(tree_sha, str) or not _SHA256_HEX.fullmatch(tree_sha):
        raise CoverageDataError(f"{path} 的 source_tree_sha 必须为 64 位小写十六进制 SHA-256")
    if not isinstance(pyproject_sha, str) or not _SHA256_HEX.fullmatch(pyproject_sha):
        raise CoverageDataError(f"{path} 的 pyproject_sha256 必须为 64 位小写十六进制 SHA-256")
    return {key: str(data[key]) for key in keys}


def _expected_tree_sha(explicit: str | None) -> str:
    """写回目标的源码树指纹：显式给出则校验格式，否则按 ``origin/main`` 现算。"""
    if explicit is not None:
        value = explicit.strip()
        if not _SHA256_HEX.fullmatch(value):
            raise CoverageDataError(f"--expected-tree-sha 必须为 64 位小写十六进制 SHA-256，实际: {explicit!r}")
        return value
    return _compute_source_tree_sha(DEFAULT_TREE_REV)


def _migrate_watermarks(watermarks: Mapping[str, Watermark], renames: Mapping[str, str]) -> dict[str, Watermark]:
    """按重命名映射迁键（``git mv`` 后水位随文件走，不二次判新）。"""
    migrated: dict[str, Watermark] = {}
    for old_path, watermark in watermarks.items():
        new_path = renames.get(old_path, old_path)
        previous = migrated.get(new_path)
        if previous is None:
            migrated[new_path] = watermark
            continue
        migrated[new_path] = Watermark(
            bp=max(previous.bp, watermark.bp),
            missing=min(previous.missing, watermark.missing),
            zero=previous.zero and watermark.zero,
        )
    return migrated


def _next_watermark(
    previous: Watermark | None,
    measured_bp: int,
    measured_missing: int,
    *,
    hard_floor_bp: int,
    cap_bp: int,
    noise_margin_bp: int,
    step_bp: int,
) -> Watermark | None:
    """逐文件高水位单向抬升：``max(prev, min(cap, max(floor, 量化(实测 - 余量))))``。

    抬升后仍停在硬底线（且无历史水位）时不建档（稀疏存储：cap == floor 的文件不占条目）。

    **有效余量 = ``noise_margin_bp + step_bp``**：分档取整本身会向下吞掉余量——只扣
    ``noise_margin_bp``（默认 20bp）时，落档后的水位可能只比实测低 20bp，而覆盖率的最小
    可分辨粒度是 ``10000 / denominator`` bp（如 ``services/agent_service/attachments.py``
    分母 492 → 20.3bp/覆盖单元）：少覆盖 1 个单元就足以让水位高于真实可达值，常驻门禁随即
    误红（实测 8109bp/缺失 93 抬到 8050bp，下一次 8048bp/缺失 96 即判红）。余量叠加一个整档
    后，抬升后的保证余量为 ``[noise_margin_bp + step_bp, noise_margin_bp + 2 * step_bp)``，
    覆盖上述单次抖动，抬升节奏仍为整档推进（不改变 step 语义、不引入新参数）。
    """
    if cap_bp <= hard_floor_bp:
        return None
    # 封顶 100%（bp=10000）在 schema 中不可表示（``_require_bp`` 要求 < 10000），
    # 按 9999 收敛：语义仍是「无实质封顶」，但不会写出下一轮自己读不回的文件。
    next_bp = ratchet_common.quantize_watermark_bp(
        measured_bp,
        previous.bp if previous is not None else hard_floor_bp,
        noise_margin_bp=noise_margin_bp + step_bp,
        step_bp=step_bp,
        cap_bp=min(cap_bp, _FULL_BP - 1),
        hard_floor_bp=hard_floor_bp,
    )
    if previous is None and next_bp <= hard_floor_bp:
        return None
    return Watermark(
        bp=next_bp,
        missing=min(previous.missing, measured_missing) if previous is not None else measured_missing,
    )


def run_write_floors(
    args: argparse.Namespace,
    default_threshold: int,
    layered: list[tuple[str, int]],
    default_cap: int,
    caps: list[tuple[str, int]],
) -> int:
    """``--write-floors``：按实测抬升/清理 ``floors`` 与 ``watermarks``（原子替换）。"""
    files, branch_raw = _load_coverage_document(args.coverage_file)
    # 写回前同样要求输入完整：残缺报告会让条目「文件不在报告中」被误判为删除而批量回收，
    # 等于把水位永久擦掉（fail-open），故这里与 --check 共用同一完整性门。
    if not _check_input_integrity(files):
        return 2

    meta = _load_coverage_meta(args.coverage_meta)
    expected_tree = _expected_tree_sha(args.expected_tree_sha)
    pyproject_sha = _sha256_file(ROOT / PYPROJECT_NAME)
    # 新鲜度（P1-1）：唯一依据是源码树指纹 + pyproject 指纹。``--expected-sha`` 只作
    # ``baseline_commit`` 审计锚（格式仍校验），不参与「能否写盘」——纯文档 PR 合入后
    # ``source_sha`` 前进但源码树不变，用 commit 做门会让整体/逐文件基线写入分裂。
    expected_sha = (args.expected_sha or "").strip()
    if expected_sha and not _COMMIT_HEX.fullmatch(expected_sha):
        raise CoverageDataError(f"--expected-sha 必须为 40 位小写十六进制 SHA-1，实际: {expected_sha!r}")
    stale: list[str] = []
    if meta["source_tree_sha"] != expected_tree:
        stale.append(f"工件 source_tree_sha {meta['source_tree_sha'][:12]}… != 目标 {expected_tree[:12]}…")
    if meta["pyproject_sha256"] != pyproject_sha:
        stale.append(f"工件 pyproject_sha256 {meta['pyproject_sha256'][:12]}… != 当前 {pyproject_sha[:12]}…")
    if stale:
        print("::warning::覆盖率工件与目标源码树不一致，安全跳过写回：" + "；".join(stale))
        return 0

    branch = _resolve_branch_flag(branch_raw, strict=True)
    measured = _measured_bp(files)
    measured_watermarks = _measured_watermarks(files, branch=branch)
    present = {_coverage_key(file_path, ROOT) for file_path in files}
    initializing = not args.floors.is_file()
    existing = load_floors(args.floors, default_threshold, layered, missing_ok=True)
    noise_margin_bp, step_bp = existing.noise_margin_bp, existing.step_bp

    # 高水位迁键：仅 watermarks 自动继承（floors 重命名须开发者同 PR 原子删条目）。
    # 锚必须可用（非全 0 / 合法格式 / HEAD 祖先）：全 0 占位符与 squash-rebase 后的孤儿锚会让
    # `git diff` 直接失败，浅克隆缺对象同理——旧实现只判真值即调用，导致写回 job 以 exit 2
    # 终止（P2-2）。不可用时安全跳过迁键并告警，水位保留旧键（不静默丢失）。
    renames: dict[str, str] = {}
    if existing.baseline_commit:
        try:
            anchor = ratchet_common.usable_rename_anchor(existing.baseline_commit)
        except ratchet_common.RatchetError as exc:
            raise CoverageDataError(f"改名锚校验失败（{existing.baseline_commit}）: {exc}") from exc
        if anchor is None:
            print(
                f"::warning::基线 baseline_commit {existing.baseline_commit[:12]}… 不可用作改名基准"
                "（全 0 占位 / 非 HEAD 祖先或浅历史缺对象 / 非法格式），本次安全跳过 watermarks 迁键",
            )
        else:
            try:
                renames = ratchet_common.detect_git_renames(anchor)
            except ratchet_common.RatchetError as exc:
                raise CoverageDataError(f"重命名检测失败（{anchor}）: {exc}") from exc
    migrated_watermarks = _migrate_watermarks(existing.watermarks, renames)

    updated_floors: dict[str, int] = {}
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
        updated_floors[path] = candidate

    if initializing:
        for path, measured_bp in sorted(measured.items()):
            candidate = _floor_candidate(path, measured_bp, default_threshold, layered)
            if candidate is not None:
                updated_floors[path] = candidate
        print(f"write-floors: 初始化 {FLOORS_NAME}（{len(updated_floors)} 条存量水位）")

    # watermarks：存量单调抬升 / 0 语句文件置 zero 保留 / 物理删除回收；新达标文件自动建档。
    updated_watermarks: dict[str, Watermark] = {}
    wm_raised: list[str] = []
    for path, watermark in sorted(migrated_watermarks.items()):
        basis = measured_watermarks.get(path)
        if basis is None:
            if path in present:
                updated_watermarks[path] = Watermark(bp=watermark.bp, missing=watermark.missing, zero=True)
            continue
        if path in updated_floors:
            continue
        threshold, _ = match_threshold(path, default_threshold, layered)
        cap_bp = effective_cap_bp(path, default_threshold, layered, default_cap, caps)
        candidate = _next_watermark(
            watermark,
            basis[0],
            basis[1],
            hard_floor_bp=_threshold_bp(threshold),
            cap_bp=cap_bp,
            noise_margin_bp=noise_margin_bp,
            step_bp=step_bp,
        )
        if candidate is None:
            updated_watermarks[path] = watermark
            continue
        if candidate.bp > watermark.bp or candidate.missing < watermark.missing:
            wm_raised.append(f"{path}: {watermark.bp}bp/{watermark.missing} -> {candidate.bp}bp/{candidate.missing}")
        updated_watermarks[path] = candidate

    for path, basis in sorted(measured_watermarks.items()):
        if path in updated_watermarks or path in updated_floors:
            continue
        threshold, _ = match_threshold(path, default_threshold, layered)
        cap_bp = effective_cap_bp(path, default_threshold, layered, default_cap, caps)
        candidate = _next_watermark(
            None,
            basis[0],
            basis[1],
            hard_floor_bp=_threshold_bp(threshold),
            cap_bp=cap_bp,
            noise_margin_bp=noise_margin_bp,
            step_bp=step_bp,
        )
        if candidate is not None:
            updated_watermarks[path] = candidate

    now = args.now or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    # 幂等判定必须对照磁盘原值：与内存中已迁键的 ``migrated_watermarks`` 比较会让
    # 「仅 git mv、实测不变」恒被判为无变化而早退，旧键永远留在清单里（迁键无法落盘）。
    changed = updated_floors != existing.floors or updated_watermarks != existing.watermarks
    new_state = Floors(
        floors=updated_floors,
        history=existing.history,
        watermarks=updated_watermarks,
        baseline_commit=ratchet_common.usable_commit_anchor(expected_sha, meta["source_sha"])
        or existing.baseline_commit,
        noise_margin_bp=noise_margin_bp,
        step_bp=step_bp,
        source_tree_sha=expected_tree,
    )
    if not initializing and not changed:
        print(
            f"write-floors: 无需变更（{len(updated_floors)} 条过渡水位 / {len(updated_watermarks)} 条高水位均已饱和）"
        )
        return 0

    text = _dump_floors(new_state, now=now, updated_by_run=args.run_url or None)
    _write_floors_atomic(args.floors, text)
    for message in raised:
        print(f"  + {message}")
    for message in wm_raised:
        print(f"  ~ {message}")
    for path in removed:
        print(f"  - {path}（已达标或文件不存在，回收条目）")
    print(f"write-floors: 写回 {args.floors}（{len(updated_floors)} 条过渡水位 / {len(updated_watermarks)} 条高水位）")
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
    parser.add_argument("--floors", type=Path, default=ROOT / FLOORS_NAME, help="双段水位文件路径")
    parser.add_argument(
        "--files",
        nargs="+",
        default=None,
        metavar="PATH",
        help="本地快检：只判定指定文件（跳过全仓漏采检查与未选中文件的僵尸条目）",
    )
    parser.add_argument(
        "--coverage-meta",
        type=Path,
        default=None,
        help="ci-coverage 产出的快照元数据（--write-floors 必填：source_sha / source_tree_sha / pyproject_sha256）",
    )
    parser.add_argument(
        "--expected-sha", dest="expected_sha", default=None, help="写入 baseline_commit 的提交锚（不参与新鲜度判定）"
    )
    parser.add_argument(
        "--expected-tree-sha",
        dest="expected_tree_sha",
        default=None,
        help=f"写回目标的 Python 源码树指纹（缺省按 {DEFAULT_TREE_REV} 现算）",
    )
    parser.add_argument("--run-url", dest="run_url", default="", help="写入 updated_by_run 的流水线链接")
    parser.add_argument(
        "--base",
        default=ORIGIN_MAIN,
        help=f"guard 对比基准 rev（默认 {ORIGIN_MAIN}；全 0 SHA 视为 bootstrap）",
    )
    parser.add_argument(
        "--main-tip", dest="main_tip", default=None, help="origin/main rev（guard 双基准 + 新鲜度校验）"
    )
    parser.add_argument("--now", default=None, help="覆盖 updated_at 的时间戳（测试用）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        default_threshold, layered, enforce_layered = load_config()
        windows = load_reevaluate_windows()
        default_cap, caps = load_caps(default_threshold, layered)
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
            return run_guard(args, default_threshold, layered, enforce_layered, default_cap, caps)
        if args.write_floors:
            return run_write_floors(args, default_threshold, layered, default_cap, caps)

        files, branch_raw = _load_coverage_document(args.coverage_file)
        floors = load_floors(args.floors, default_threshold, layered)
        if args.report:
            if not _check_input_integrity(files):
                return 2
            _report_layered(files, default_threshold, layered)
            _report_floors(files, floors)
            return 0

        arm_base = (os.environ.get("RATCHET_GIT_BASE") or "").strip()
        renames = _load_rename_map(arm_base) if arm_base else {}
        if args.files:
            # 本地快检：跳过全仓漏采检查（单文件跑测天然缺其它文件），但被选文件必须真实采集到。
            selected = {_normalize(item) for item in args.files}
            normalized = {_coverage_key(file_path, ROOT): entry for file_path, entry in files.items()}
            missing = sorted(path for path in selected if path not in normalized)
            if missing:
                raise CoverageDataError(
                    "以下文件未出现在 coverage.json（--cov 须传模块名而非 .py 路径，并加 --cov-fail-under=0）："
                    + ", ".join(missing)
                )
            empty = sorted(
                path for path in selected if normalized[path].get("summary", {}).get("num_statements", 0) == 0
            )
            if empty:
                raise CoverageDataError("以下文件语句数为 0（未真实采集到可执行代码）：" + ", ".join(empty))
            branch = _resolve_branch_flag(branch_raw, strict=bool(floors.watermarks))
            return run_check(
                files,
                default_threshold,
                layered,
                enforce_layered,
                floors,
                branch=branch,
                renames=renames,
                selected=selected,
            )

        if not _check_input_integrity(files):
            return 2
        branch = _resolve_branch_flag(branch_raw, strict=bool(floors.watermarks))
        return run_check(files, default_threshold, layered, enforce_layered, floors, branch=branch, renames=renames)
    except CoverageDataError as exc:
        print(f"ERROR: {exc}")
        return 2
    except OSError as exc:
        print(f"ERROR: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
