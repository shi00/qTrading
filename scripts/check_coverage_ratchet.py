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
    文件时按 bootstrap 放行（首次引入场景）。给出 ``--main-tip`` 且 head 相对 ``--base``
    发生水位抬升（非 ``lower`` 审批）时，**无条件**强制 ``head.source_tree_sha`` 存在且
    等于 ``compute_source_tree_sha("HEAD", "python")``：Merge Queue 批处理中前序 PR 改变
    了源码树，旧自动 PR 携带的旧指纹必然失配而立即标红，防陈旧实测被合入。
``--write``
    按实测值抬升基线（``candidate = max(effective, measured - noise_margin)``），带分母
    缩水守卫；只在抬升时修改文件，永不产生 ``lower`` 条目。**必须**提供 ``--coverage-meta``
    （``ci-coverage`` 产出的快照元数据，含 ``source_sha`` / ``source_tree_sha`` /
    ``pyproject_sha256``），核验其指纹与目标源码树（``--expected-tree-sha``，缺省按
    ``origin/main`` 现算）及当前 ``pyproject.toml`` 一致才写盘；不一致时打印
    ``::warning::`` 并安全跳过（exit 0），写盘同时把 ``source_tree_sha`` 记入基线。

退出码
------
0 通过 / 1 门禁失败 / 2 输入非法（fail-closed：基线 schema 非法、rev 不可解析、HEAD
缺基线文件、分母为 0、基线水位高于最近实测）。纯标准库实现，不 import coverage。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:  # 直接运行 `python scripts/check_coverage_ratchet.py` 时 scripts/ 即 sys.path[0]
    import ratchet_common
except ModuleNotFoundError:  # 以 `scripts.check_coverage_ratchet` 导入（pytest / 其他脚本）
    from scripts import ratchet_common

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
# 源码树指纹的默认参照（写回目标是 main 的实测工件）。
DEFAULT_TREE_REV = "origin/main"
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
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


def _require_sha256(value: object, label: str) -> str:
    """严格校验 64 位小写十六进制 SHA-256 字符串。"""
    if not isinstance(value, str) or not _SHA256_HEX.fullmatch(value):
        raise RatchetInputError(f"{label} 必须为 64 位小写十六进制 SHA-256，实际: {value!r}")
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
    # 可选新鲜度字段（向后兼容 v1）：由 ``--write`` 写入实测时的 Python 源码树指纹。
    if data.get("source_tree_sha") is not None:
        _require_sha256(data["source_tree_sha"], "source_tree_sha")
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
    try:
        return ratchet_common.run_git(*args)
    except ratchet_common.RatchetError as exc:
        raise RatchetInputError(str(exc)) from exc


def _verify_rev(rev: str) -> None:
    try:
        ratchet_common.verify_rev(rev)
    except ratchet_common.RatchetError as exc:
        raise RatchetInputError(str(exc)) from exc


def _file_text_in_rev(rev: str, relative_path: str) -> str | None:
    """返回 ``rev:relative_path`` 的内容；该版本无此文件时返回 None。

    委托 ``ratchet_common.file_text_in_rev``：用 ``git ls-tree`` 判定「路径不存在」而非
    ``cat-file -e`` 的任意失败，避免对象缺失被误判为 bootstrap（fail-open）。
    """
    try:
        return ratchet_common.file_text_in_rev(rev, relative_path)
    except ratchet_common.RatchetError as exc:
        raise RatchetInputError(str(exc)) from exc


def _compute_source_tree_sha(rev: str) -> str:
    """Python 域源码树指纹（纯文档改动不改变指纹，故文档 PR 不让自动 PR 无故停滞）。"""
    try:
        return ratchet_common.compute_source_tree_sha(rev, "python")
    except ratchet_common.RatchetError as exc:
        raise RatchetInputError(f"计算 {rev} 的源码树指纹失败: {exc}") from exc


def _sha256_file(path: Path) -> str:
    if not path.is_file():
        raise RatchetInputError(f"文件不存在，无法核验指纹: {path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_coverage_meta(path: Path | None) -> dict[str, str]:
    """加载 ``ci-coverage`` 产出的快照元数据（写回新鲜度核验的唯一依据）。"""
    if path is None:
        raise RatchetInputError("--write 必须提供 --coverage-meta（写回新鲜度核验）")
    if not path.is_file():
        raise RatchetInputError(f"覆盖率快照元数据不存在: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RatchetInputError(f"{path} 不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise RatchetInputError(f"{path} 根节点必须为 JSON 对象")
    expected_keys = ("source_sha", "source_tree_sha", "pyproject_sha256")
    missing = [key for key in expected_keys if not isinstance(data.get(key), str) or not data[key].strip()]
    if missing:
        raise RatchetInputError(f"{path} 缺少非空字段: {', '.join(missing)}")
    _require_sha256(data["source_tree_sha"], "meta.source_tree_sha")
    _require_sha256(data["pyproject_sha256"], "meta.pyproject_sha256")
    return {key: str(data[key]) for key in expected_keys}


def _expected_tree_sha(explicit: str | None) -> str:
    """写回目标的源码树指纹：显式给出则校验格式，否则按 ``origin/main`` 现算。"""
    if explicit is not None:
        return _require_sha256(explicit.strip(), "--expected-tree-sha")
    return _compute_source_tree_sha(DEFAULT_TREE_REV)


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


def _raised_beyond(head: dict[str, Any], reference: dict[str, Any]) -> bool:
    """head 相对 reference 是否发生了水位抬升（``lower`` 审批不在此列）。"""
    return head["overall_bp"] > reference["overall_bp"] or head["watermark_bp"] > reference["watermark_bp"]


def _freshness_violations(head: dict[str, Any]) -> list[str]:
    """抬升基线的源码树新鲜度硬校验（Merge Queue 批处理安全）。

    只要发生抬升就必须证明「基线里的水位来自当前 HEAD 源码树的实测」：陈旧自动 PR
    （前序 PR 已改变源码树）会在此立即标红，而不是合入 ``main`` 后才永久红灯。
    """
    stored = head.get("source_tree_sha")
    if not isinstance(stored, str) or not stored:
        return ["抬升基线缺少 source_tree_sha（必须由 --write 按实测源码树写入）"]
    current = _compute_source_tree_sha("HEAD")
    if stored != current:
        return [
            f"source_tree_sha {stored[:12]}… 与 HEAD 源码树指纹 {current[:12]}… 不一致"
            "（自动写回工件已陈旧，需基于最新 main 重跑写回）"
        ]
    return []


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
        # 常驻守卫（PR / merge_group）独有的新鲜度硬校验：仅在「相对 base 抬升」时要求。
        if _raised_beyond(head, base_data):
            problems = _freshness_violations(head)
            if problems:
                print("::error::覆盖率基线抬升的源码树新鲜度校验失败：" + "；".join(problems), file=sys.stderr)
                return 1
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
    # 新鲜度核验先行：元数据与目标源码树/当前 pyproject 不一致时安全跳过，绝不写入陈旧水位。
    meta = _load_coverage_meta(args.coverage_meta)
    expected_tree = _expected_tree_sha(args.expected_tree_sha)
    pyproject_sha = _sha256_file(args.pyproject)
    stale: list[str] = []
    if meta["source_tree_sha"] != expected_tree:
        stale.append(f"工件 source_tree_sha {meta['source_tree_sha'][:12]}… != 目标 {expected_tree[:12]}…")
    if meta["pyproject_sha256"] != pyproject_sha:
        stale.append(f"工件 pyproject_sha256 {meta['pyproject_sha256'][:12]}… != 当前 {pyproject_sha[:12]}…")
    if stale:
        print("::warning::覆盖率工件与目标源码树不一致，安全跳过写回：" + "；".join(stale))
        return 0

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
    baseline["source_tree_sha"] = expected_tree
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
    try:
        ratchet_common.atomic_write_text(args.baseline, json.dumps(baseline, indent=2, ensure_ascii=False) + "\n")
    except ratchet_common.RatchetError as exc:
        raise RatchetInputError(f"写回基线失败: {exc}") from exc
    print(
        f"write: 基线 {_format_bp(effective)} -> {_format_bp(candidate)}"
        f"（实测 {_format_bp(measured)}，分母 {denominator}，覆盖文件 {measured_files}，"
        f"源码树 {expected_tree[:12]}…）"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="整体覆盖率单向棘轮门禁（整数基点 + 双字段水位）")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="用 coverage.json 校验实测是否达门槛")
    mode.add_argument("--guard", action="store_true", help="静态校验基线 schema 与跨版本单调性")
    mode.add_argument("--write", action="store_true", help="按实测值抬升基线")
    parser.add_argument("--coverage-file", type=Path, default=ROOT / "coverage.json", help="coverage.json 路径")
    parser.add_argument(
        "--coverage-meta",
        type=Path,
        default=None,
        help="ci-coverage 产出的快照元数据（--write 必填：source_sha / source_tree_sha / pyproject_sha256）",
    )
    parser.add_argument(
        "--expected-tree-sha",
        dest="expected_tree_sha",
        default=None,
        help=f"写回目标的 Python 源码树指纹（缺省按 {DEFAULT_TREE_REV} 现算）",
    )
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
