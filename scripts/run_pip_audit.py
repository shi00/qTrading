#!/usr/bin/env python
"""
pip-audit wrapper with structured allowlist support.

This script reads a YAML allowlist file and runs pip-audit with the appropriate
--ignore-vuln flags. It also checks if any ignored vulnerabilities have expired
(reevaluate_at date passed) and fails the CI if so.

P1-5：多份 requirements 锁定文件按 ``(normalized_name, version, marker)`` 精确去重后
合并为一个临时 pinned 文件，只调用一次 ``pip-audit``（锁定文件由
``uv pip compile --universal`` 完整展开传递依赖，故使用 ``--no-deps``，不因去重丢失
覆盖）。同一 ``(normalized_name, marker)`` 出现不同版本视为不可合并的输入冲突，
fail-closed 退出（绝不静默覆盖）。

``--all-platforms``：剥离合并清单中的平台 marker，配合 ``--disable-pip`` 只查询
PyPI 漏洞库（不在本机解析/安装），使 Linux Runner 也能审计 Windows / macOS 专属
依赖；依赖 extras 上下文的 marker 无法安全展开，跳过并计入报告摘要（不静默忽略）。

Usage:
    python scripts/run_pip_audit.py --requirements requirements.txt requirements-optional.txt requirements-dev.txt --allowlist .security/audit-allowlist.yml
    python scripts/run_pip_audit.py --requirements requirements.txt --allowlist .security/audit-allowlist.yml --all-platforms
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import time
import typing
from dataclasses import dataclass
from datetime import date, datetime
from io import TextIOWrapper
from pathlib import Path

import yaml
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

# 以 `python scripts/run_pip_audit.py` 方式运行时 sys.path[0] 指向 scripts/，
# utils 包位于仓库根目录，需显式补齐（同 check_theme_contrast.py 等脚本惯例）
_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

from utils.time_utils import get_now  # noqa: E402 - sys.path 注入后导入

# pip-audit 默认 socket 超时 15s；PyPI 偶发握手/读超时会把安全门禁误判为失败
# （run 42335350136：requirements-dev.txt 报 ReadTimeoutError，前两个文件均通过）。
_HTTP_TIMEOUT_SECONDS = 60
_MAX_ATTEMPTS = 3
_RETRY_BASE_DELAY_SECONDS = 10
# 仅传输层故障可重试；命中漏洞时 stderr 不含这些标记，直接失败，避免把真实发现重试掉。
_TRANSIENT_NETWORK_MARKERS = (
    "TimeoutError",
    "ReadTimeoutError",
    "ConnectTimeoutError",
    "ConnectionError",
    "ConnectionResetError",
    "NewConnectionError",
    "SSLError",
    "handshake operation timed out",
    "RemoteDisconnected",
    "Temporary failure in name resolution",
)

# 锁定行必须精确锁定单一版本（`==X.Y.Z`）；通配/区间要求保留原文透传，交给 pip-audit 原路径处理。
_EXACT_PIN_RE = re.compile(r"^==(?P<version>[^*]+)$")
# marker 中引用 `extra` 变量时，脱离 extras 上下文无法求值/展开（全平台审计时显式跳过）。
_EXTRA_MARKER_RE = re.compile(r"\bextra\b")


class MergeError(Exception):
    """requirements 合并失败（输入冲突或不可解析），调用方须 fail-closed。"""


@dataclass(frozen=True)
class PinnedRequirement:
    """合并后的单条精确锁定依赖。"""

    name: str
    version: str
    extras: tuple[str, ...]
    marker: str

    def render(self, *, strip_marker: bool) -> str:
        extras = f"[{','.join(self.extras)}]" if self.extras else ""
        line = f"{self.name}{extras}=={self.version}"
        if self.marker and not strip_marker:
            line += f" ; {self.marker}"
        return line


@dataclass
class MergedRequirements:
    """多份锁定文件合并结果（pinned 去重 + 非锁定行原文透传）。"""

    pinned: list[PinnedRequirement]
    passthrough: list[str]
    pinned_line_count: int
    duplicate_line_count: int


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run pip-audit with structured allowlist")
    parser.add_argument(
        "--requirements",
        nargs="+",
        required=True,
        help="One or more requirements files to audit",
    )
    parser.add_argument(
        "--allowlist",
        required=True,
        help="Path to YAML allowlist file",
    )
    parser.add_argument(
        "--sources",
        nargs="+",
        default=["pypi"],
        help="Vulnerability data sources (default: pypi)",
    )
    parser.add_argument(
        "--all-platforms",
        action="store_true",
        help="Strip platform markers and audit every pinned (name, version) without local installation",
    )
    return parser.parse_args()


def load_allowlist(allowlist_path: Path) -> dict:
    if not allowlist_path.exists():
        print(f"ERROR: Allowlist file not found: {allowlist_path}")
        sys.exit(1)

    with open(allowlist_path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def check_expired_vulnerabilities(allowlist: dict) -> list[str]:
    expired = []
    today = get_now().date()

    vulns = allowlist.get("ignored_vulnerabilities", [])
    for vuln in vulns:
        vuln_id = vuln.get("id", "UNKNOWN")
        reevaluate_at_str = vuln.get("reevaluate_at")

        if not reevaluate_at_str:
            print(f"WARNING: Vulnerability {vuln_id} has no reevaluate_at date")
            continue

        try:
            if isinstance(reevaluate_at_str, date):
                reevaluate_at = reevaluate_at_str
            else:
                reevaluate_at = datetime.strptime(reevaluate_at_str, "%Y-%m-%d").date()  # noqa: DTZ007  # 人工填写的 YYYY-MM-DD 业务日期字符串无时区语义
        except ValueError:
            print(f"ERROR: Invalid date format for {vuln_id}: {reevaluate_at_str}")
            sys.exit(1)

        if today >= reevaluate_at:
            expired.append(vuln_id)
            print(f"ERROR: Vulnerability {vuln_id} has expired (reevaluate_at: {reevaluate_at_str})")
            print(f"  Package: {vuln.get('package', 'UNKNOWN')}")
            print(f"  Reason: {vuln.get('reason', 'No reason provided')[:100]}...")
            print(f"  Reviewer: {vuln.get('reviewer', 'UNKNOWN')}")

    return expired


def get_ignore_flags(allowlist: dict) -> list[str]:
    flags = []
    vulns = allowlist.get("ignored_vulnerabilities", [])
    for vuln in vulns:
        vuln_id = vuln.get("id")
        if vuln_id:
            flags.extend(["--ignore-vuln", vuln_id])
    return flags


def _strip_inline_comment(line: str) -> str:
    """去掉行首/行内注释（`#` 前为行首或空白才视为注释起点，URL 片段不受影响）。"""
    for index, char in enumerate(line):
        if char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index].strip()
    return line.strip()


def _parse_exact_pin(line: str) -> PinnedRequirement | None:
    """解析精确锁定行；非精确锁定（URL / 区间 / 通配）返回 None 表示原文透传。"""
    requirement = Requirement(line)
    specifiers = list(requirement.specifier)
    if requirement.url is not None or len(specifiers) != 1:
        return None
    pinned = _EXACT_PIN_RE.match(str(specifiers[0]))
    if specifiers[0].operator != "==" or pinned is None:
        return None
    marker = str(requirement.marker) if requirement.marker is not None else ""
    return PinnedRequirement(
        name=canonicalize_name(requirement.name),
        version=pinned.group("version"),
        extras=tuple(sorted(requirement.extras)),
        marker=marker,
    )


def merge_requirements(requirements_files: list[str]) -> MergedRequirements:
    """把多份锁定文件合并为去重后的 pinned 集合。

    去重键为 ``(normalized_name, version, marker)``；同一 ``(normalized_name, marker)``
    出现不同版本时抛出 :class:`MergeError`（fail-closed，绝不静默覆盖）。同名不同
    marker 视为不同条目保留。
    """
    pinned: dict[tuple[str, str, str], PinnedRequirement] = {}
    passthrough: dict[str, None] = {}
    versions: dict[tuple[str, str], tuple[str, str]] = {}
    pinned_line_count = 0
    duplicate_line_count = 0

    for req_file in requirements_files:
        try:
            lines = Path(req_file).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise MergeError(f"cannot read requirements file {req_file}: {exc}") from exc

        for lineno, raw_line in enumerate(lines, start=1):
            line = _strip_inline_comment(raw_line)
            if not line:
                continue
            if line.startswith("-"):
                passthrough.setdefault(line, None)
                continue
            try:
                entry = _parse_exact_pin(line)
            except InvalidRequirement as exc:
                raise MergeError(f"{req_file}:{lineno}: invalid requirement line ({exc})") from exc
            if entry is None:
                passthrough.setdefault(line, None)
                continue

            pinned_line_count += 1
            previous = versions.get((entry.name, entry.marker))
            if previous is None:
                versions[(entry.name, entry.marker)] = (entry.version, req_file)
            elif previous[0] != entry.version:
                marker_label = entry.marker or "<none>"
                raise MergeError(
                    f"version conflict for package '{entry.name}' under marker [{marker_label}]: "
                    f"{entry.version} ({req_file}) vs {previous[0]} ({previous[1]})"
                )

            key = (entry.name, entry.version, entry.marker)
            existing = pinned.get(key)
            if existing is None:
                pinned[key] = entry
                continue
            duplicate_line_count += 1
            merged_extras = tuple(sorted(set(existing.extras) | set(entry.extras)))
            if merged_extras != existing.extras:
                pinned[key] = PinnedRequirement(entry.name, entry.version, merged_extras, entry.marker)

    return MergedRequirements(
        pinned=list(pinned.values()),
        passthrough=list(passthrough),
        pinned_line_count=pinned_line_count,
        duplicate_line_count=duplicate_line_count,
    )


def _partition_unique_names(entries: list[PinnedRequirement]) -> list[list[PinnedRequirement]]:
    """按包名分组，使每组内包名唯一（pip-audit 不支持同一包的多版本同批审计）。"""
    groups: list[list[PinnedRequirement]] = []
    for entry in entries:
        for group in groups:
            if all(item.name != entry.name for item in group):
                group.append(entry)
                break
        else:
            groups.append([entry])
    return groups


def _expand_all_platforms(merged: MergedRequirements) -> tuple[list[list[PinnedRequirement]], dict[str, list[str]]]:
    """剥离 marker 展开为全平台唯一 ``(name, version)`` 分组；返回 (分组, 无法展开的 marker)。"""
    kept: dict[tuple[str, str], PinnedRequirement] = {}
    skipped: dict[str, list[str]] = {}
    for entry in merged.pinned:
        if entry.marker and _EXTRA_MARKER_RE.search(entry.marker):
            skipped.setdefault(entry.marker, []).append(entry.name)
            continue
        kept.setdefault((entry.name, entry.version), entry)
    return _partition_unique_names(list(kept.values())), skipped


def _print_merge_summary(merged: MergedRequirements, requirements_files: list[str]) -> None:
    print(f"\n{'=' * 60}")
    print(f"Merged {len(requirements_files)} requirements file(s): {', '.join(requirements_files)}")
    print(
        f"  pinned lines: {merged.pinned_line_count}; unique (name, version, marker): {len(merged.pinned)}; "
        f"duplicate lines collapsed: {merged.duplicate_line_count}; "
        f"non-pinned lines passed through: {len(merged.passthrough)}"
    )
    print(f"{'=' * 60}")


def _build_audit_command(
    merged_path: str,
    sources: list[str],
    ignore_flags: list[str],
    *,
    all_platforms: bool,
) -> list[str]:
    cmd = ["pip-audit"]
    for source in sources:
        cmd.extend(["-s", source])
    # 锁定文件已由 `uv pip compile --universal` 展开全部传递依赖，--no-deps 不会缩小覆盖面。
    cmd.extend(["-r", merged_path, "--desc", "--timeout", str(_HTTP_TIMEOUT_SECONDS), "--no-deps"])
    if all_platforms:
        # 全平台清单含本机平台不可安装的条目（如 Linux 上的 pywin32），--disable-pip 直接
        # 读取 pinned 清单查漏洞库，不触发本机解析/安装。
        cmd.append("--disable-pip")
    cmd.extend(ignore_flags)
    return cmd


def _is_transient_network_failure(stderr: str) -> bool:
    return any(marker in stderr for marker in _TRANSIENT_NETWORK_MARKERS)


def run_pip_audit_with_retry(cmd: list[str], req_file: str) -> int:
    """执行 pip-audit，仅对传输层故障重试；漏洞命中与参数错误立即返回。"""
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        result = subprocess.run(cmd, capture_output=True, text=True)
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        if result.returncode == 0:
            return 0
        if attempt == _MAX_ATTEMPTS or not _is_transient_network_failure(result.stderr):
            return result.returncode
        delay = _RETRY_BASE_DELAY_SECONDS * attempt
        print(f"WARNING: pip-audit 传输层故障（{req_file}，第 {attempt} 次），{delay}s 后重试")
        time.sleep(delay)
    return 1


def _missing_inputs(requirements_files: list[str]) -> list[str]:
    return [req_file for req_file in requirements_files if not Path(req_file).is_file()]


def run_pip_audit(
    requirements_files: list[str],
    sources: list[str],
    ignore_flags: list[str],
    *,
    all_platforms: bool = False,
) -> int:
    exit_code = 0

    # 显式要求审计的输入集合必须完整：任一输入缺失都视为「审计未执行」并整体失败，
    # 不允许以「部分文件审计通过」冒充安全门禁通过（fail-closed）。
    if not requirements_files:
        print("ERROR: No requirements files provided; security audit was not executed")
        return 1
    missing = _missing_inputs(requirements_files)
    if missing:
        for req_file in missing:
            print(f"ERROR: Requirements file not found or not a regular file: {req_file}")
        print("ERROR: Security audit was not executed; refusing to pass with incomplete inputs")
        return 1

    try:
        merged = merge_requirements(requirements_files)
    except MergeError as exc:
        print(f"ERROR: {exc}")
        print("ERROR: Requirements merge failed; security audit was not executed (fail-closed)")
        return 1

    _print_merge_summary(merged, requirements_files)

    if all_platforms:
        groups, skipped = _expand_all_platforms(merged)
        print(
            f"All-platforms: markers stripped; {sum(len(group) for group in groups)} unique "
            f"(name, version) entries in {len(groups) or 1} pip-audit invocation(s)"
        )
        skipped_entries = sum(len(names) for names in skipped.values())
        if skipped_entries:
            print(
                f"WARNING: skipped {skipped_entries} entry(ies) whose marker depends on the `extra` "
                f"context (cannot be expanded safely):"
            )
            for marker, names in skipped.items():
                print(f"  - [{marker}]: {', '.join(names)}")
        group_lines = [[entry.render(strip_marker=True) for entry in group] for group in (groups or [[]])]
        if merged.passthrough:
            print(
                f"WARNING: {len(merged.passthrough)} non-pinned line(s) cannot be marker-stripped; "
                "passed through unchanged for pip-audit to handle"
            )
            group_lines[0].extend(merged.passthrough)
    else:
        merged_lines = [entry.render(strip_marker=False) for entry in merged.pinned]
        merged_lines.extend(merged.passthrough)
        group_lines = [merged_lines]

    with tempfile.TemporaryDirectory(prefix="pip-audit-merged-") as tmp_dir:
        merged_paths: list[str] = []
        for index, lines in enumerate(group_lines):
            merged_path = Path(tmp_dir) / f"merged-{index}.txt"
            merged_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
            merged_paths.append(str(merged_path))

        for index, merged_path in enumerate(merged_paths, start=1):
            print(f"\n{'=' * 60}")
            print(
                f"Auditing merged requirements #{index}/{len(merged_paths)} (inputs: {', '.join(requirements_files)})"
            )
            print(f"Sources: {', '.join(sources)}")
            print(f"{'=' * 60}")

            cmd = _build_audit_command(merged_path, sources, ignore_flags, all_platforms=all_platforms)
            print(f"Running: {' '.join(cmd)}")
            try:
                returncode = run_pip_audit_with_retry(cmd, f"merged requirements #{index}")
            except FileNotFoundError:
                print("ERROR: pip-audit not found. Install with: pip install pip-audit")
                sys.exit(1)
            except subprocess.SubprocessError as e:
                print(f"ERROR: Failed to run pip-audit: {e}")
                sys.exit(1)

            # 读取合并清单与审计之间输入仍可能被删除/替换（TOCTOU），缺失即失败。
            disappeared = _missing_inputs(requirements_files)
            if disappeared:
                for req_file in disappeared:
                    print(f"ERROR: Requirements file disappeared during audit: {req_file}")
                print("ERROR: Security audit did not complete; failing instead of passing partially")
                return 1

            if returncode != 0:
                exit_code = returncode

    return exit_code


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        typing.cast(TextIOWrapper, sys.stdout).reconfigure(line_buffering=True)

    args = parse_args()

    allowlist_path = Path(args.allowlist)
    allowlist = load_allowlist(allowlist_path)

    print(f"Loaded allowlist from: {allowlist_path}")
    vulns = allowlist.get("ignored_vulnerabilities", [])
    print(f"Ignored vulnerabilities: {len(vulns)}")
    for vuln in vulns:
        print(f"  - {vuln.get('id')}: {vuln.get('package')} (expires: {vuln.get('reevaluate_at')})")

    expired = check_expired_vulnerabilities(allowlist)
    if expired:
        print(f"\nERROR: {len(expired)} vulnerability ignore(s) have expired!")
        print("Please review and either:")
        print("  1. Update the reevaluate_at date if the vulnerability is still acceptable")
        print("  2. Remove the ignore if the vulnerability has been fixed")
        print("  3. Update the package to a fixed version")
        sys.exit(1)

    ignore_flags = get_ignore_flags(allowlist)
    exit_code = run_pip_audit(args.requirements, args.sources, ignore_flags, all_platforms=args.all_platforms)

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
