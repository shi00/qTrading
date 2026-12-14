"""整体覆盖率单向棘轮门禁（coverage ratchet）。

背景
----
``pyproject.toml`` 的 ``[tool.coverage.report].fail_under`` 是静态常量：不论实测覆盖率
涨到多少，门槛都不上抬；且 ``coverage`` 的 ``should_fail_under()`` 为
``round(total, precision) < fail_under``，``precision = 0`` 时 84.6% 也能通过，实际下限
比声明的 85% 更松。本脚本把棘轮语义搬进根目录 ``coverage-baseline.json``：整数基点
（85.37% → ``8537``）、双字段水位（``overall_bp`` / ``watermark_bp``）、余量只降不升。

三种互斥模式
------------
``--check``
    用合并后的 ``coverage.json`` 重算整体基点，与 ``max(effective_bp, fail_under*100)``
    比较，低于门槛退出 1；分母较 ``last_observed`` 缩水 >2% 且基线未按 ``lower`` 流程登记
    理由时同样退出 1（D7 分母缩水守卫，防止靠 ``omit`` / 删模块刷高百分比）。
``--guard [--base <rev>] [--main-tip <rev>]``
    纯静态校验：基线 schema、自洽性（水位不低于绝对下限、不超过最近实测）、相对
    ``--base`` / ``--main-tip`` 的不回退、以及「抬升形态必须等于 ``--write`` 的输出」。
    唯一合法降级通道是**新增**的 ``history[].kind == "lower"`` 条目（``reason`` /
    ``approved_by`` 必填，且 ``to_bp`` 与新 ``overall_bp`` / ``watermark_bp`` 一致）；
    ``noise_margin_bp`` 抬升不在豁免范围内（D9）。``--base`` 为全 0 SHA 或该版本无基线
    文件时按 bootstrap 放行（首次引入场景）。
``--write``
    按实测值抬升基线（``candidate = max(effective, measured - noise_margin)``），带分母
    缩水守卫；只在抬升时修改文件，永不产生 ``lower`` 条目。

退出码
------
0 通过 / 1 门禁失败 / 2 输入非法（fail-closed：基线 schema 非法、rev 不可解析、HEAD
缺基线文件、分母为 0、基线水位高于最近实测）。纯标准库实现，不 import coverage。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

BASELINE_NAME = "coverage-baseline.json"
PYPROJECT_NAME = "pyproject.toml"
SCHEMA_VERSION = 1
HISTORY_LIMIT = 50
MAX_NOISE_MARGIN_BP = 50
# ``--write``：分母缩水 >1% 拒绝抬升（抬升是自动写回，容忍度更窄）。
DENOMINATOR_SHRINK_RATIO = 0.99
# ``--check``：分母缩水 >2% 阻断 PR（允许常规重构删除 ≤2% 代码；更大幅度的口径调整须走 lower 审批）。
CHECK_DENOMINATOR_SHRINK_RATIO = 0.98
ZERO_SHA = "0" * 40
_FULL_BP = 10000


class RatchetInputError(RuntimeError):
    """输入不可信（基线/覆盖率报告/git rev），由 main() 映射为 exit 2。"""


def _format_bp(value: int) -> str:
    return f"{value / 100:.2f}%"


def _require_non_negative_int(value: object, label: str) -> int:
    """严格校验非负整数。

    用 ``type(...) is int`` 而非 ``isinstance``：JSON 中 ``true`` 是 ``int`` 子类，
    不得被当作合法基点或分母。
    """
    if type(value) is not int or value < 0:
        raise RatchetInputError(f"{label} 必须为非负整数，实际: {value!r}")
    return value


def _validate_history_entry(entry: object) -> None:
    if not isinstance(entry, dict):
        raise RatchetInputError(f"history 条目必须为 JSON 对象，实际: {entry!r}")
    kind = entry.get("kind")
    if kind not in {"raise", "lower"}:
        raise RatchetInputError(f"history 条目 kind 必须为 raise/lower，实际: {kind!r}")
    _require_non_negative_int(entry.get("to_bp"), f"history({kind}).to_bp")
    if kind == "lower":
        for key in ("reason", "approved_by"):
            value = entry.get(key)
            if not isinstance(value, str) or not value.strip():
                raise RatchetInputError(f"history(lower) 缺少非空 {key}")


def validate_baseline(data: object) -> dict[str, Any]:
    """校验基线文件结构，返回同一对象（类型收窄）。"""
    if not isinstance(data, dict):
        raise RatchetInputError(f"基线文件根节点必须为 JSON 对象，实际: {type(data).__name__}")
    if type(data.get("schema_version")) is not int or data["schema_version"] != SCHEMA_VERSION:
        raise RatchetInputError(f"schema_version 必须为 {SCHEMA_VERSION}，实际: {data.get('schema_version')!r}")
    for key in ("overall_bp", "watermark_bp", "noise_margin_bp"):
        _require_non_negative_int(data.get(key), key)
    for key in ("overall_bp", "watermark_bp"):
        if data[key] > _FULL_BP:
            raise RatchetInputError(f"{key} 不得超过 {_FULL_BP}，实际: {data[key]}")
    if data["noise_margin_bp"] > MAX_NOISE_MARGIN_BP:
        raise RatchetInputError(
            f"noise_margin_bp 必须 <= {MAX_NOISE_MARGIN_BP}（余量只降不升，防止棘轮静默停滞），"
            f"实际: {data['noise_margin_bp']}"
        )
    last_observed = data.get("last_observed")
    if not isinstance(last_observed, dict):
        raise RatchetInputError("last_observed 必须为 JSON 对象")
    for key in ("measured_bp", "denominator", "fragments"):
        # 键名 ``fragments`` 为历史 schema 兼容保留（schema_version 仍为 1）：其语义是
        # ``coverage.json`` 覆盖到的源码文件数，不是 ``.coverage.*`` 片段数；片段完整性由
        # ``ci_cd.yml`` 的 combine 步骤断言。
        _require_non_negative_int(last_observed.get(key), f"last_observed.{key}")
    history = data.get("history")
    if not isinstance(history, list):
        raise RatchetInputError("history 必须为 JSON 数组")
    for entry in history:
        _validate_history_entry(entry)
    return data


def parse_baseline(text: str, label: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RatchetInputError(f"{label} 不是合法 JSON: {exc}") from exc
    return validate_baseline(data)


def load_baseline(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise RatchetInputError(f"基线文件不存在（fail-closed，不做 bootstrap）: {path}")
    return parse_baseline(path.read_text(encoding="utf-8"), str(path))


def effective_bp(data: dict[str, Any]) -> int:
    """有效水位：``overall_bp`` 与历史最高水位 ``watermark_bp`` 取大（D5 双字段）。"""
    return max(data["overall_bp"], data["watermark_bp"])


def load_fail_under(text: str) -> int:
    """读取 ``[tool.coverage.report].fail_under`` 并换算为整数基点。"""
    try:
        config = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RatchetInputError(f"{PYPROJECT_NAME} 解析失败: {exc}") from exc
    value = config.get("tool", {}).get("coverage", {}).get("report", {}).get("fail_under")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RatchetInputError(f"[tool.coverage.report].fail_under 缺失或非数值，实际: {value!r}")
    return round(float(value) * 100)


def summarize_coverage(path: Path) -> tuple[int, int, int]:
    """从 ``coverage.json`` 重算整体基点。

    返回 ``(measured_bp, denominator, measured_files)``；分母 = 语句数 +（启用分支时的）
    分支数，``measured_files`` 为报告覆盖到的源码文件数（**不是** ``.coverage.*`` 片段数：
    片段齐全性由 ``ci_cd.yml`` 的 combine 步骤断言，两者口径不可混用）。
    ``meta.branch_coverage`` 缺失或非布尔时无法判定口径，按 fail-closed 退出 2。
    """
    if not path.is_file():
        raise RatchetInputError(f"覆盖率报告不存在: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RatchetInputError(f"{path} 不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise RatchetInputError(f"{path} 根节点必须为 JSON 对象")
    totals = data.get("totals")
    if not isinstance(totals, dict):
        raise RatchetInputError(f"{path} 缺少 totals 对象")
    meta = data.get("meta")
    branch = meta.get("branch_coverage") if isinstance(meta, dict) else None
    if not isinstance(branch, bool):
        raise RatchetInputError(f"{path} 缺少 meta.branch_coverage，无法判定语句/分支口径")
    covered = _require_non_negative_int(totals.get("covered_lines"), "totals.covered_lines")
    statements = _require_non_negative_int(totals.get("num_statements"), "totals.num_statements")
    if covered > statements:
        raise RatchetInputError(f"totals.covered_lines({covered}) 大于 num_statements({statements})")
    denominator = statements
    if branch:
        covered_branches = _require_non_negative_int(totals.get("covered_branches"), "totals.covered_branches")
        num_branches = _require_non_negative_int(totals.get("num_branches"), "totals.num_branches")
        if covered_branches > num_branches:
            raise RatchetInputError(f"totals.covered_branches({covered_branches}) 大于 num_branches({num_branches})")
        covered += covered_branches
        denominator += num_branches
    if denominator <= 0:
        raise RatchetInputError(f"{path} 的分母（语句+分支）为 0，无法计算整体覆盖率")
    files = data.get("files")
    measured_files = len(files) if isinstance(files, dict) else 0
    return covered * _FULL_BP // denominator, denominator, measured_files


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
        raise RatchetInputError(f"git rev 不可解析: {rev!r}")


def _file_text_in_rev(rev: str, relative_path: str) -> str | None:
    """返回 ``rev:relative_path`` 的内容；该版本无此文件时返回 None。

    用 ``git ls-tree`` 判定「路径不存在」而非 ``cat-file -e`` 的任意失败：后者会把对象缺失
    （浅历史 / 损坏仓库）也当成「无此文件」，使跨版本校验静默降级为 bootstrap（fail-open）。
    """
    listing = _git("ls-tree", "--name-only", rev, "--", relative_path)
    if listing.returncode != 0:
        raise RatchetInputError(f"读取 {rev} 的目录树失败: {listing.stderr.strip()}")
    if not listing.stdout.strip():
        return None
    result = _git("show", f"{rev}:{relative_path}")
    if result.returncode != 0:
        raise RatchetInputError(f"读取 {rev}:{relative_path} 失败: {result.stderr.strip()}")
    return result.stdout


def _fail_under_in_rev(rev: str, fallback: int) -> int:
    text = _file_text_in_rev(rev, PYPROJECT_NAME)
    if text is None:
        return fallback
    return load_fail_under(text)


def _history_identity(entry: dict[str, Any]) -> tuple[str, int]:
    """history 条目的稳定身份；刻意忽略 ``at`` / ``reason`` 等描述字段。

    若用整条 JSON 做身份，给已用过的 ``lower`` 条目补一个 ``at`` 字段就会被当作「新增」，
    从而绕过「不能复用同一降级条目」的判定。
    """
    return str(entry["kind"]), int(entry["to_bp"])


def _has_new_valid_lower(head: dict[str, Any], reference: dict[str, Any]) -> bool:
    """head 是否新增了合法 ``lower`` 条目（唯一允许下调水位的通道）。"""
    known = {_history_identity(entry) for entry in reference["history"]}
    target = head["overall_bp"]
    return any(
        _history_identity(entry) not in known
        and entry["kind"] == "lower"
        and entry["to_bp"] == target
        and target == head["watermark_bp"]
        for entry in head["history"]
    )


def _hard_violations(head: dict[str, Any], reference: dict[str, Any]) -> list[str]:
    """不允许 ``lower`` 条目豁免的硬违规。

    D9 规定 ``noise_margin_bp`` 只降不升；若把它并入可豁免的单调性列表，一个「合法 lower
    条目」就能顺带把余量从 20 抬到 50，使 ``--write`` 永远算不出高于水位的新值（棘轮停滞）。
    """
    if head["noise_margin_bp"] > reference["noise_margin_bp"]:
        return [f"noise_margin_bp {head['noise_margin_bp']} > {reference['noise_margin_bp']}（D9：余量只降不升）"]
    return []


def _has_new_raise(head: dict[str, Any], reference: dict[str, Any]) -> bool:
    """抬升是否带 ``--write`` 写的 ``raise`` 审计条目（to_bp / measured_bp 必须自洽）。"""
    known = {_history_identity(entry) for entry in reference["history"]}
    target = head["overall_bp"]
    measured = head["last_observed"]["measured_bp"]
    return any(
        _history_identity(entry) not in known
        and entry["kind"] == "raise"
        and entry["to_bp"] == target
        and target == head["watermark_bp"]
        and entry.get("measured_bp") == measured
        for entry in head["history"]
    )


def _write_shape_violations(head: dict[str, Any], reference: dict[str, Any]) -> list[str]:
    """抬升形态必须是 ``--write`` 的唯一输出形态（D1：写回只有一个 writer）。

    否则手改 PR 可把 ``overall_bp`` / ``watermark_bp`` / ``last_observed`` 改成任意高值：守卫的
    自洽性与单调性都能通过，而该 PR 被判非代码类、``--check`` 根本不运行，合入后 main 永久红。
    这里只能拦住「内部不一致」的手改；完全自洽的伪造仍依赖人工评审（CODEOWNERS）。
    仅在「确实发生抬升」时校验，不干扰余量 / ``fail_under`` 的单独调整。
    """
    if head["overall_bp"] <= reference["overall_bp"] and head["watermark_bp"] <= reference["watermark_bp"]:
        return []
    measured = head["last_observed"]["measured_bp"]
    expected = max(effective_bp(reference), measured - head["noise_margin_bp"])
    problems: list[str] = []
    if head["overall_bp"] != head["watermark_bp"]:
        problems.append(
            f"overall_bp {_format_bp(head['overall_bp'])} != watermark_bp {_format_bp(head['watermark_bp'])}"
        )
    if measured <= 0:
        problems.append("抬升缺少 last_observed.measured_bp（必须由 --write 写入）")
    if head["overall_bp"] != expected:
        problems.append(
            f"overall_bp {_format_bp(head['overall_bp'])} != --write 期望 {_format_bp(expected)}"
            "（实测 " + _format_bp(measured) + f" − 余量 {head['noise_margin_bp']}bp）"
        )
    if not _has_new_raise(head, reference):
        problems.append("抬升缺少新的 history[].kind=raise 审计条目（必须由 --write 写入）")
    return problems


def _monotonic_violations(
    head: dict[str, Any],
    head_fail_under: int,
    reference: dict[str, Any],
    reference_fail_under: int,
) -> list[str]:
    """返回 head 相对 reference 的可豁免回退项（空列表即通过）。"""
    violations: list[str] = []
    head_effective = effective_bp(head)
    reference_effective = effective_bp(reference)
    if head_effective < reference_effective:
        violations.append(f"有效水位 {_format_bp(head_effective)} < {_format_bp(reference_effective)}")
    if head["watermark_bp"] < reference["watermark_bp"]:
        violations.append(f"watermark_bp {_format_bp(head['watermark_bp'])} < {_format_bp(reference['watermark_bp'])}")
    if head_fail_under < reference_fail_under:
        violations.append(
            f"fail_under {_format_bp(head_fail_under)} < {_format_bp(reference_fail_under)}"
            "（降低绝对下限须同时登记 lower 条目）"
        )
    return violations


def _assert_self_consistent(data: dict[str, Any], fail_under: int) -> None:
    effective = effective_bp(data)
    if effective < fail_under:
        raise RatchetInputError(
            f"基线有效水位 {_format_bp(effective)} 低于 fail_under 绝对下限 {_format_bp(fail_under)}"
        )
    measured = data["last_observed"]["measured_bp"]
    if measured > 0 and data["overall_bp"] > measured:
        raise RatchetInputError(
            f"overall_bp {_format_bp(data['overall_bp'])} 高于最近一次实测 {_format_bp(measured)}，基线不可达"
        )


def _has_lower_approval(baseline: dict[str, Any]) -> bool:
    """基线是否已按既有 ``lower`` 流程登记下调理由（D7 分母缩水守卫的豁免依据）。

    ``--check`` 没有参考版本、无法判定条目新旧，故这里只做「存在性」判断（形态与
    ``_has_new_valid_lower`` 一致：``to_bp`` 等于当前水位且双字段自洽）；条目是否为本次
    新增由常驻守卫 ``--guard`` 相对 merge-base / ``origin/main`` 校验，避免复用历史条目。
    """
    target = baseline["overall_bp"]
    return target == baseline["watermark_bp"] and any(
        entry["kind"] == "lower" and entry["to_bp"] == target for entry in baseline["history"]
    )


def run_check(coverage_path: Path, baseline_path: Path, pyproject_path: Path) -> int:
    measured, denominator, measured_files = summarize_coverage(coverage_path)
    baseline = load_baseline(baseline_path)
    fail_under = load_fail_under(pyproject_path.read_text(encoding="utf-8"))
    effective = effective_bp(baseline)
    threshold = max(effective, fail_under)
    print(
        f"覆盖率达到 {_format_bp(measured)}（分母 {denominator}，覆盖文件 {measured_files}）；"
        f"门槛 {_format_bp(threshold)}（基线 {_format_bp(effective)}，绝对下限 {_format_bp(fail_under)}）"
    )
    if measured < threshold:
        print(
            f"::error::整体覆盖率 {_format_bp(measured)} 低于棘轮门槛 {_format_bp(threshold)}："
            "请补充测试；确需下调水位须在历史中登记 lower 条目并走审批",
            file=sys.stderr,
        )
        return 1
    previous_denominator = baseline["last_observed"]["denominator"]
    if (
        previous_denominator > 0
        and denominator < previous_denominator * CHECK_DENOMINATOR_SHRINK_RATIO
        and not _has_lower_approval(baseline)
    ):
        print(
            f"::error::覆盖率分母从 {previous_denominator} 缩水到 {denominator}（>2%），"
            "疑似通过 [tool.coverage.run].omit / 删模块刷高百分比；"
            f"确属口径调整须在 {BASELINE_NAME} 的 history 登记 lower 条目（reason / approved_by）后再跑",
            file=sys.stderr,
        )
        return 1
    print("覆盖率棘轮检查通过")
    return 0


def _load_reference(rev: str, label: str) -> dict[str, Any] | None:
    text = _file_text_in_rev(rev, BASELINE_NAME)
    if text is None:
        return None
    return parse_baseline(text, label)


def _check_against(
    head: dict[str, Any],
    head_fail_under: int,
    reference: dict[str, Any],
    reference_fail_under: int,
    label: str,
    *,
    check_write_shape: bool,
) -> bool:
    """把 head 与某个参考版本比对；返回 True 表示通过（失败已打印并需 exit 1）。"""
    hard = _hard_violations(head, reference)
    if hard:
        print(f"::error::覆盖率基线相对 {label} 含不可豁免的违规：" + "；".join(hard), file=sys.stderr)
        return False
    violations = _monotonic_violations(head, head_fail_under, reference, reference_fail_under)
    lower_allowed = _has_new_valid_lower(head, reference)
    if violations:
        if not lower_allowed:
            print(f"::error::覆盖率基线相对 {label} 回退：" + "；".join(violations), file=sys.stderr)
            return False
        print(f"::warning::覆盖率水位下调（新增合法 lower 条目，对比 {label}；需人工批准）：" + "；".join(violations))
    if check_write_shape and not (lower_allowed and violations):
        # 只有「由 lower 条目解释的真实回退」才豁免形态校验；抬升 + 伪造 lower 条目不放行。
        shape = _write_shape_violations(head, reference)
        if shape:
            print(f"::error::基线抬升必须由 --write 产生（对比 {label}）：" + "；".join(shape), file=sys.stderr)
            return False
    return True


def run_guard(args: argparse.Namespace) -> int:
    head = load_baseline(args.baseline)
    head_fail_under = load_fail_under(args.pyproject.read_text(encoding="utf-8"))
    _assert_self_consistent(head, head_fail_under)

    base: str | None = args.base
    main_tip: str | None = args.main_tip
    if base is not None and not base.strip():
        raise RatchetInputError("--base 显式给出但为空字符串")
    if main_tip is not None and not main_tip.strip():
        raise RatchetInputError("--main-tip 显式给出但为空字符串")

    if base is None:
        if main_tip is not None:
            # 显式给出的 rev 必须可解析，即便缺少 --base 也无法完成对比（fail-closed）。
            _verify_rev(main_tip.strip())
        print(
            f"guard: schema 通过，有效水位 {_format_bp(effective_bp(head))} "
            f">= fail_under {_format_bp(head_fail_under)}（未指定 --base，仅做静态校验）"
        )
        return 0

    base_rev = base.strip()
    if base_rev == ZERO_SHA:
        print("guard: bootstrap（--base 为全 0 SHA，首次引入基线）")
        return 0

    _verify_rev(base_rev)
    base_data = _load_reference(base_rev, f"{base_rev}:{BASELINE_NAME}")
    if base_data is None:
        print(f"guard: bootstrap（{base_rev} 无 {BASELINE_NAME}）")
        return 0

    base_fail_under = _fail_under_in_rev(base_rev, head_fail_under)
    floor = max(base_fail_under, head_fail_under)
    for label, value in (("HEAD", effective_bp(head)), (base_rev, effective_bp(base_data))):
        if value < floor:
            raise RatchetInputError(
                f"{label} 的有效水位 {_format_bp(value)} 低于跨版本 fail_under 下限 {_format_bp(floor)}"
            )

    if not _check_against(head, head_fail_under, base_data, base_fail_under, base_rev, check_write_shape=True):
        return 1

    if main_tip is not None:
        tip_rev = main_tip.strip()
        _verify_rev(tip_rev)
        tip_data = _load_reference(tip_rev, f"{tip_rev}:{BASELINE_NAME}")
        # 仅在 PR 确实改动基线文件（head != base）时对比 tip（D6）：未改基线的 PR 合并后
        # 保留 main 版本，不可能把水位改低，无条件对比只会让陈旧分支在 main 水位上涨后误红。
        if tip_data is not None and head != base_data:
            tip_fail_under = _fail_under_in_rev(tip_rev, head_fail_under)
            if not _check_against(head, head_fail_under, tip_data, tip_fail_under, tip_rev, check_write_shape=False):
                return 1

    print(f"guard: 通过（有效水位 {_format_bp(effective_bp(head))}，对比基准 {base_rev}）")
    return 0


def _timestamp(value: str | None) -> str:
    if value:
        return value
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_write(args: argparse.Namespace) -> int:
    measured, denominator, measured_files = summarize_coverage(args.coverage_file)
    baseline = load_baseline(args.baseline)
    last_observed = baseline["last_observed"]
    if last_observed["denominator"] > 0 and denominator < last_observed["denominator"] * DENOMINATOR_SHRINK_RATIO:
        print(
            f"::warning::分母从 {last_observed['denominator']} 缩水到 {denominator}（>1%），"
            "拒绝抬升基线（防止靠 omit / 删模块刷分）"
        )
        return 0

    effective = effective_bp(baseline)
    candidate = max(effective, measured - baseline["noise_margin_bp"])
    if candidate <= effective:
        print(
            f"write: 无需抬升（实测 {_format_bp(measured)}，余量 {baseline['noise_margin_bp']}bp，"
            f"有效水位 {_format_bp(effective)}）"
        )
        return 0

    now = _timestamp(args.now)
    baseline["overall_bp"] = candidate
    baseline["watermark_bp"] = candidate
    baseline["updated_at"] = now
    baseline["updated_by_run"] = args.run_url or baseline.get("updated_by_run") or "unknown"
    baseline["last_observed"] = {
        "measured_bp": measured,
        "denominator": denominator,
        # 键名保持 ``fragments``（schema_version 1 兼容），语义为覆盖到的源码文件数。
        "fragments": measured_files,
    }
    history = [entry for entry in baseline["history"] if isinstance(entry, dict)]
    history.append(
        {
            "kind": "raise",
            "from_bp": effective,
            "to_bp": candidate,
            "measured_bp": measured,
            "at": now,
        }
    )
    baseline["history"] = history[-HISTORY_LIMIT:]
    args.baseline.write_text(json.dumps(baseline, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(
        f"write: 基线 {_format_bp(effective)} -> {_format_bp(candidate)}"
        f"（实测 {_format_bp(measured)}，分母 {denominator}，覆盖文件 {measured_files}）"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="整体覆盖率单向棘轮门禁（整数基点 + 双字段水位）")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="用 coverage.json 校验实测是否达门槛")
    mode.add_argument("--guard", action="store_true", help="静态校验基线 schema 与跨版本单调性")
    mode.add_argument("--write", action="store_true", help="按实测值抬升基线")
    parser.add_argument("--coverage-file", type=Path, default=ROOT / "coverage.json", help="coverage.json 路径")
    parser.add_argument("--baseline", type=Path, default=ROOT / BASELINE_NAME, help="基线文件路径（HEAD 侧）")
    parser.add_argument("--pyproject", type=Path, default=ROOT / PYPROJECT_NAME, help="pyproject.toml 路径（HEAD 侧）")
    parser.add_argument("--base", default=None, help="对比基准 rev（PR: merge-base；push: event.before）")
    parser.add_argument("--main-tip", dest="main_tip", default=None, help="origin/main rev（D6 双基准）")
    parser.add_argument("--run-url", dest="run_url", default="", help="写入 updated_by_run 的流水线链接")
    parser.add_argument("--now", default=None, help="覆盖 updated_at / history.at 的时间戳（测试用）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.check:
            return run_check(args.coverage_file, args.baseline, args.pyproject)
        if args.guard:
            return run_guard(args)
        return run_write(args)
    except RatchetInputError as exc:
        print(f"::error::覆盖率棘轮输入非法：{exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"::error::覆盖率棘轮读取失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
