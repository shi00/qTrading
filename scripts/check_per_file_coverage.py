"""单个文件覆盖率门禁 (D37 分层阈值).

读取 pyproject.toml [tool.custom_coverage] 配置:
- per_file_minimum: 默认阈值（未匹配分层路径的文件），始终 enforce
- per_file_minimum_by_path: 按目录/文件分层阈值（最长前缀匹配）；条目阈值高于默认时
  为收紧分层（enforce_layered 控制），低于默认时为放宽例外（以登记阈值为唯一门禁，
  始终 enforce，且必须登记复核期）
- per_file_minimum_reevaluate_at: 放宽例外复核期（YYYY-MM-DD，半年复核）；
  「豁免必带有效期」——登记阈值低于默认阈值的例外缺复核期或复核期逾期即 fail-closed
- enforce_layered: True=收紧分层阈值阻断, False=advisory 仅警告

同时校验覆盖率输入完整性（fail-closed，输入不可信时绝不静默判 PASS）：
- 全部文件 num_statements 为 0 视为覆盖率采集故障；
- [tool.coverage.run].source 声明（排除 omit）的源码文件必须全部出现在 coverage.json，
  防止「只遍历已有键」掩盖漏采文件。

用法::

    python scripts/check_per_file_coverage.py
    python scripts/check_per_file_coverage.py --report   # 分层达标率统计（不阻断，review07-G14 测量）

前置：先跑 ``pytest --cov --cov-report=json`` 生成 coverage.json。

退出码:
    0: 通过（advisory 模式下分层警告不阻断）
    1: 有文件低于默认阈值、低于登记放宽例外阈值（始终 enforce），或
       enforce_layered=true 时低于收紧分层阈值
    2: 输入或配置不可信（fail-closed）：coverage.json 未找到 / 不可读取 / 结构非法；
       全部文件 num_statements 为 0；[tool.coverage.run].source 声明的非 omit 源码
       文件未出现在 coverage.json；配置错误（放宽例外缺复核期 / 复核期逾期 /
       复核期僵尸登记 / source 条目无法解析）
"""

import argparse
import json
import math
import sys
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from fnmatch import fnmatch
from pathlib import Path, PurePath

ROOT = Path(__file__).resolve().parent.parent

# 放宽例外复核期剩余天数 ≤ 该值时输出 ::warning:: 提醒（不阻断）
EXEMPTION_REMINDER_DAYS = 30
# 单次复核期最长窗口（天）：防止一次登记超长有效期绕过周期复核
MAX_EXEMPTION_WINDOW_DAYS = 366


class CoverageDataError(ValueError):
    """coverage.json / pyproject 配置结构非法（fail-closed：输入不可信时不得静默判 PASS）。"""


@dataclass(frozen=True)
class ExemptionReview:
    """放宽例外（登记阈值 < 默认阈值）的复核期检查结果。"""

    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    info: tuple[str, ...]


def _load_pyproject() -> dict:
    """读取 pyproject.toml；不可读/非 TOML 一律抛 CoverageDataError（fail-closed）。"""
    pyproject = ROOT / "pyproject.toml"
    try:
        with open(pyproject, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise CoverageDataError(f"无法读取 {pyproject}: {exc}") from exc


def load_config() -> tuple[int, list[tuple[str, int]], bool]:
    """读取 [tool.custom_coverage] 配置.

    返回 (default_threshold, layered_sorted, enforce_layered):
    - layered_sorted 按 prefix 长度降序，保证最长前缀优先匹配
    """
    custom = _load_pyproject().get("tool", {}).get("custom_coverage", {})
    default_threshold = custom.get("per_file_minimum", 80)
    by_path = custom.get("per_file_minimum_by_path", {})
    # 按前缀长度降序，最长前缀优先
    layered_sorted = sorted(by_path.items(), key=lambda kv: len(kv[0]), reverse=True)
    enforce_layered = custom.get("enforce_layered", True)
    return default_threshold, layered_sorted, enforce_layered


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


def main() -> int:
    parser = argparse.ArgumentParser(description="Per-file coverage gate (D37).")
    parser.add_argument(
        "--report",
        action="store_true",
        help="输出分层达标率统计（不阻断，用于 review07-G14 测量分层门禁差距）",
    )
    args = parser.parse_args()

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

    cov_path = ROOT / "coverage.json"

    # 输入校验必须先于 --report 分支：两种模式都不得在损坏/空/漏采输入上静默返回 0
    try:
        files = _load_validated_files(cov_path)
    except CoverageDataError as exc:
        print(f"ERROR: {exc}")
        return 2

    if not _check_input_integrity(files):
        return 2

    # --report 模式：输出各分层前缀的达标率统计（不阻断），用于判断是否可开启 enforce_layered
    if args.report:
        _report_layered(files, default_threshold, layered)
        return 0

    below_default: list[tuple[str, float, int, int, int, str | None]] = []
    below_layered: list[tuple[str, float, int, int, int, str | None]] = []
    below_relaxed: list[tuple[str, float, int, int, int, str | None]] = []

    for fp, d in sorted(files.items()):
        summary = d.get("summary", {})
        pct = summary.get("percent_covered", 0)
        stmts = summary.get("num_statements", 0)
        if stmts == 0:
            continue
        threshold, matched_prefix = match_threshold(fp, default_threshold, layered)
        miss = summary.get("missing_lines", 0)
        if matched_prefix is not None and threshold < default_threshold:
            # 登记阈值低于默认（放宽例外，如文件级平台性覆盖登记）：以登记阈值为
            # 唯一门禁，豁免默认阈值；低于自身登记阈值仍始终 enforce
            if pct < threshold:
                below_relaxed.append((fp, pct, stmts, miss, threshold, matched_prefix))
        elif pct < default_threshold:
            below_default.append((fp, pct, stmts, miss, threshold, matched_prefix))
        elif pct < threshold:
            # 仅当分层阈值 > 默认阈值时才会进入此分支
            below_layered.append((fp, pct, stmts, miss, threshold, matched_prefix))

    # 登记放宽例外低于自身阈值：始终 enforce（登记不等于豁免判定本身）
    if below_relaxed:
        print(f"FAIL: {len(below_relaxed)} file(s) below registered per-file threshold:\n")
        print(f"{'File':<70} {'Cov%':>6} {'Thresh':>7} {'Stmts':>6} {'Miss':>6}")
        print("-" * 98)
        for fp, pct, s, m, t, _ in below_relaxed:
            print(f"{fp:<70} {pct:>5.1f}% {t:>6}% {s:>6} {m:>6}")
        return 1

    # 默认阈值始终 enforce
    if below_default:
        print(f"FAIL: {len(below_default)} file(s) below {default_threshold}% (default threshold):\n")
        print(f"{'File':<70} {'Cov%':>6} {'Thresh':>7} {'Stmts':>6} {'Miss':>6}")
        print("-" * 98)
        for fp, pct, s, m, t, _ in below_default:
            print(f"{fp:<70} {pct:>5.1f}% {t:>6}% {s:>6} {m:>6}")
        return 1

    # 分层阈值：enforce 阻断，advisory 仅警告
    if below_layered:
        mode = "ENFORCE" if enforce_layered else "ADVISORY"
        print(f"[{mode}] {len(below_layered)} file(s) below layered threshold:\n")
        print(f"{'File':<70} {'Cov%':>6} {'Thresh':>7} {'Prefix':>14} {'Stmts':>6} {'Miss':>6}")
        print("-" * 112)
        for fp, pct, s, m, t, p in below_layered:
            print(f"{fp:<70} {pct:>5.1f}% {t:>6}% {(p or '-'):>14} {s:>6} {m:>6}")
        if enforce_layered:
            return 1
        print(f"\nPASS: All files >= {default_threshold}% (default). {len(below_layered)} advisory warnings above.")
        return 0

    print(
        f"PASS: All source files have coverage >= required threshold (default {default_threshold}%, layered enforce={enforce_layered})."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
