"""Rust sidecar 行覆盖率单向棘轮门禁（配置驱动）。

背景
----
``sidecar.yml`` 曾把行覆盖率门槛硬编码进 ``cargo llvm-cov --fail-under-lines 75``，
每次抬档都要同时改 workflow、文档与契约测试三处，三处必然漂移。本脚本把棘轮语义搬进
根目录 ``rust-coverage-baseline.json``：整数基点（83.99% → ``8399``）、双字段水位
（``min_line_bp`` / ``watermark_bp``）、余量只降不升；workflow 只调用脚本，不再出现任何
数字门槛。

取数口径
--------
以 lcov 的 ``DA:<line>,<count>`` 记录为准（``count > 0`` 计命中），**不使用** ``LF`` / ``LH``
汇总：``cargo llvm-cov`` 的 LF/LH 是逐文件行数，跨文件累加会给出与 DA 完全不同的分母
（历史 artifact 累加 LF/LH 会得到约 8.89% 的错误结论）。``LF`` / ``LH`` 仅用于一致性告警。

实测基点用整数运算半进位取整：``(hit * 10000 + total // 2) // total``；全程不出现浮点，
避免 ``round`` 在 .5 边界上的方向不确定。

四种互斥模式
------------
``--print-threshold``
    打印有效水位（百分数，向下取两位小数、不四舍五入），供人工或外部消费；配置缺失 /
    结构非法时退出 2，**绝不回落到任何默认值**。
``--check --lcov <path>``
    用 DA 记录重算实测基点，与 ``effective = max(min_line_bp, watermark_bp)`` 比较；
    分母（DA 总数）较 ``last_observed.total`` 缩水超过 2% 且基线无同值 ``lower`` 审批条目
    时同样退出 1（防止靠删模块 / 改统计口径刷高百分比）。
``--guard [--base <rev>]``
    纯静态校验：schema 自洽（``line_bp`` 与 ``hit`` / ``total`` 一致）、有效水位不低于绝对
    下限 ``ABSOLUTE_MIN_LINE_BP``、不高于最近实测减去噪声余量（禁止不可达水位）、相对
    ``--base`` 不回退。唯一合法降级通道是**新增**的 ``history[].kind == "lower"`` 条目
    （``reason`` / ``approved_by`` 必填，``to_bp`` 与 ``min_line_bp`` / ``watermark_bp``
    一致）。发生抬升时形态必须等于 ``--write`` 的唯一输出（双字段同值、期望值公式、新增
    ``raise`` 审计条目），拦住内部不一致的手改。``--base`` 为全 0 SHA 或该版本无基线文件时
    按 bootstrap 放行（首次引入场景）。
``--write --lcov <path> --run-url <url> [--reason <text>]``
    按 ``candidate = max(effective, measured - noise_margin_bp)`` 抬升；只在抬升时改文件
    （双字段同写、追加 ``raise`` 条目、更新 ``last_observed``）。分母缩水超过 2% 时必须带
    ``--reason`` 并记录 ``denominator`` 条目（把口径调整留痕），否则退出 2。

退出码
------
0 通过 / 1 门禁失败 / 2 输入非法（fail-closed：基线缺失或 schema 非法、lcov 缺失或含非法
DA 行、DA 总数为 0、git rev 不可解析、``--write`` 缺 ``--run-url`` 或分母缩水缺 ``--reason``）。
纯标准库实现，不 import coverage / cargo。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

BASELINE_NAME = "rust-coverage-baseline.json"
SCHEMA_VERSION = 1
# 迁移前 workflow 的硬编码下限（75%）：任何水位都不得低于它。
ABSOLUTE_MIN_LINE_BP = 7500
HISTORY_LIMIT = 50
# 余量只降不升（与 Python 侧 D9 同构）：抬高余量等于变相降低棘轮。
MAX_NOISE_MARGIN_BP = 50
# 分母（DA 总数）缩水比例：--check 与 --write 共用同一阈值。
DENOMINATOR_SHRINK_RATIO = 0.98
ZERO_SHA = "0" * 40
_FULL_BP = 10000


class RatchetInputError(RuntimeError):
    """输入不可信（基线 / lcov / git rev），由 main() 映射为 exit 2。"""


def _format_bp(value: int) -> str:
    return f"{value / 100:.2f}%"


def format_threshold(bp: int) -> str:
    """把整数基点格式化为百分数，保留有效小数且**不向上取整**。

    7800 → ``78.0``；8399 → ``83.99``；7835 → ``78.35``。若用 ``f"{bp / 100:.1f}"``，
    7835 会被抬成 78.4，作为阈值传入即抬高门禁。
    """
    whole, frac = divmod(bp, 100)
    text = f"{whole}.{frac:02d}".rstrip("0")
    if text.endswith("."):
        text += "0"
    return text


def measured_bp(hit: int, total: int) -> int:
    """整数半进位取整的实测基点；``total <= 0`` 视为非法输入。"""
    if total <= 0:
        raise RatchetInputError(f"覆盖率分母（DA 记录总数）为 {total}，无法计算行覆盖率")
    if hit > total:
        raise RatchetInputError(f"命中行数 {hit} 大于 DA 记录总数 {total}")
    return (hit * _FULL_BP + total // 2) // total


def _require_non_negative_int(value: object, label: str) -> int:
    """严格校验非负整数（``true`` 是 ``int`` 子类，不得当作合法数值）。"""
    if type(value) is not int or value < 0:
        raise RatchetInputError(f"{label} 必须为非负整数，实际: {value!r}")
    return value


def _require_bp(value: object, label: str) -> int:
    result = _require_non_negative_int(value, label)
    if result > _FULL_BP:
        raise RatchetInputError(f"{label} 不得超过 {_FULL_BP}，实际: {result}")
    return result


def _require_non_empty_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RatchetInputError(f"{label} 必须为非空字符串，实际: {value!r}")
    return value


def _validate_history_entry(entry: object) -> None:
    if not isinstance(entry, dict):
        raise RatchetInputError(f"history 条目必须为 JSON 对象，实际: {entry!r}")
    kind = entry.get("kind")
    if kind not in {"raise", "lower", "denominator"}:
        raise RatchetInputError(f"history 条目 kind 必须为 raise/lower/denominator，实际: {kind!r}")
    if kind == "raise":
        _require_bp(entry.get("to_bp"), "history(raise).to_bp")
        if "measured_bp" in entry:
            _require_bp(entry["measured_bp"], "history(raise).measured_bp")
        if "reason" in entry:
            _require_non_empty_str(entry["reason"], "history(raise).reason")
    elif kind == "lower":
        _require_bp(entry.get("to_bp"), "history(lower).to_bp")
        for key in ("reason", "approved_by"):
            _require_non_empty_str(entry.get(key), f"history(lower).{key}")
    else:
        _require_non_negative_int(entry.get("from_total"), "history(denominator).from_total")
        _require_non_negative_int(entry.get("to_total"), "history(denominator).to_total")
        _require_non_empty_str(entry.get("reason"), "history(denominator).reason")


def validate_baseline(data: object) -> dict[str, Any]:
    """校验基线结构，返回同一对象（类型收窄）。"""
    if not isinstance(data, dict):
        raise RatchetInputError(f"基线文件根节点必须为 JSON 对象，实际: {type(data).__name__}")
    if type(data.get("schema_version")) is not int or data["schema_version"] != SCHEMA_VERSION:
        raise RatchetInputError(f"schema_version 必须为 {SCHEMA_VERSION}，实际: {data.get('schema_version')!r}")
    _require_bp(data.get("min_line_bp"), "min_line_bp")
    _require_bp(data.get("watermark_bp"), "watermark_bp")
    noise = _require_non_negative_int(data.get("noise_margin_bp"), "noise_margin_bp")
    if noise > MAX_NOISE_MARGIN_BP:
        raise RatchetInputError(
            f"noise_margin_bp 必须 <= {MAX_NOISE_MARGIN_BP}（余量只降不升，防止棘轮静默停滞），实际: {noise}"
        )
    last_observed = data.get("last_observed")
    if not isinstance(last_observed, dict):
        raise RatchetInputError("last_observed 必须为 JSON 对象")
    line_bp = _require_bp(last_observed.get("line_bp"), "last_observed.line_bp")
    hit = _require_non_negative_int(last_observed.get("hit"), "last_observed.hit")
    total = _require_non_negative_int(last_observed.get("total"), "last_observed.total")
    if total == 0:
        raise RatchetInputError("last_observed.total 为 0：基线必须带一次真实实测，否则无法判定水位可达性")
    if line_bp != measured_bp(hit, total):
        raise RatchetInputError(
            f"last_observed.line_bp {line_bp} 与 hit/total（{hit}/{total}）不一致"
            f"（应为 {measured_bp(hit, total)}）：基线必须由 --write 写入"
        )
    for key in ("run_url", "at"):
        _require_non_empty_str(last_observed.get(key), f"last_observed.{key}")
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
        raise RatchetInputError(f"基线文件不存在（fail-closed，不做默认值回落）: {path}")
    return parse_baseline(path.read_text(encoding="utf-8"), str(path))


def effective_bp(data: dict[str, Any]) -> int:
    """有效水位：``min_line_bp`` 与历史最高水位 ``watermark_bp`` 取大。"""
    return max(data["min_line_bp"], data["watermark_bp"])


def parse_lcov(path: Path, *, expected_total: int | None = None) -> tuple[int, int, int | None, int | None]:
    """按 ``DA`` 记录统计 ``(hit, total, lf_total, lh_total)``。

    ``hit`` 为 ``count > 0`` 的 DA 记录数，``total`` 为全部 DA 记录数；``LF`` / ``LH`` 仅
    逐文件累加用于告警（``None`` 表示文件中没有该类记录）。任何无法解析的 DA 行都
    fail-closed（退出 2），不得静默跳过——跳过一行就少一个分母。
    """
    if not path.is_file():
        raise RatchetInputError(f"lcov 文件不存在: {path}")
    hit = 0
    total = 0
    lf_total: int | None = None
    lh_total: int | None = None
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if line.startswith("DA:"):
            parts = line[3:].split(",")
            if len(parts) not in (2, 3):
                raise RatchetInputError(f"{path}:{lineno} DA 记录格式非法: {line!r}")
            try:
                line_no = int(parts[0])
                count = int(parts[1])
            except ValueError as exc:
                raise RatchetInputError(f"{path}:{lineno} DA 记录含非法整数: {line!r}") from exc
            if line_no <= 0 or count < 0:
                raise RatchetInputError(f"{path}:{lineno} DA 记录数值越界: {line!r}")
            total += 1
            if count > 0:
                hit += 1
        elif line.startswith("LF:"):
            lf_total = (lf_total or 0) + _parse_lcov_counter(line, path, lineno)
        elif line.startswith("LH:"):
            lh_total = (lh_total or 0) + _parse_lcov_counter(line, path, lineno)
    if expected_total is not None and total != expected_total:
        raise RatchetInputError(f"{path} 的 DA 记录数为 {total}，与期望 {expected_total} 不一致")
    if total == 0:
        raise RatchetInputError(f"{path} 没有任何 DA 记录，无法计算行覆盖率")
    return hit, total, lf_total, lh_total


def _parse_lcov_counter(line: str, path: Path, lineno: int) -> int:
    try:
        value = int(line[3:])
    except ValueError as exc:
        raise RatchetInputError(f"{path}:{lineno} {line!r} 含非法整数") from exc
    if value < 0:
        raise RatchetInputError(f"{path}:{lineno} {line!r} 数值为负")
    return value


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

    用 ``git ls-tree`` 判定「路径不存在」而非 ``cat-file -e`` 的任意失败，避免把对象缺失
    （浅历史 / 损坏仓库）误判成 bootstrap（fail-open）。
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


def _load_reference(rev: str) -> dict[str, Any] | None:
    text = _file_text_in_rev(rev, BASELINE_NAME)
    if text is None:
        return None
    return parse_baseline(text, f"{rev}:{BASELINE_NAME}")


def _history_identity(entry: dict[str, Any]) -> tuple[str, int]:
    """history 条目的稳定身份；刻意忽略 ``at`` / ``reason`` 等描述字段。"""
    if entry["kind"] == "denominator":
        return "denominator", int(entry["to_total"])
    return str(entry["kind"]), int(entry["to_bp"])


def _has_new_valid_lower(head: dict[str, Any], reference: dict[str, Any]) -> bool:
    """head 是否新增了合法 ``lower`` 条目（唯一允许下调水位的通道）。"""
    known = {_history_identity(entry) for entry in reference["history"]}
    target = effective_bp(head)
    return any(
        _history_identity(entry) not in known
        and entry["kind"] == "lower"
        and entry["to_bp"] == target
        and target == head["watermark_bp"]
        and target == head["min_line_bp"]
        for entry in head["history"]
    )


def _has_new_raise(head: dict[str, Any], reference: dict[str, Any]) -> bool:
    """抬升是否带 ``--write`` 写的 ``raise`` 审计条目（to_bp / measured_bp 自洽）。"""
    known = {_history_identity(entry) for entry in reference["history"]}
    target = effective_bp(head)
    measured = head["last_observed"]["line_bp"]
    return any(
        _history_identity(entry) not in known
        and entry["kind"] == "raise"
        and entry["to_bp"] == target
        and target == head["watermark_bp"]
        and entry.get("measured_bp") == measured
        for entry in head["history"]
    )


def _hard_violations(head: dict[str, Any], reference: dict[str, Any]) -> list[str]:
    """不允许 ``lower`` 条目豁免的硬违规（余量只降不升）。"""
    if head["noise_margin_bp"] > reference["noise_margin_bp"]:
        return [f"noise_margin_bp {head['noise_margin_bp']} > {reference['noise_margin_bp']}（余量只降不升）"]
    return []


def _monotonic_violations(head: dict[str, Any], reference: dict[str, Any]) -> list[str]:
    violations: list[str] = []
    head_effective = effective_bp(head)
    reference_effective = effective_bp(reference)
    if head_effective < reference_effective:
        violations.append(f"有效水位 {_format_bp(head_effective)} < {_format_bp(reference_effective)}")
    if head["watermark_bp"] < reference["watermark_bp"]:
        violations.append(f"watermark_bp {_format_bp(head['watermark_bp'])} < {_format_bp(reference['watermark_bp'])}")
    return violations


def _write_shape_violations(head: dict[str, Any], reference: dict[str, Any]) -> list[str]:
    """抬升形态必须是 ``--write`` 的唯一输出形态。

    否则手改 PR 可把水位改成任意值：自洽性与单调性都能通过，而该 PR 被分类为非代码类、
    ``--check`` 根本不运行。这里只能拦住「内部不一致」的手改；完全自洽的伪造仍依赖
    人工评审（CODEOWNERS）。
    """
    head_effective = effective_bp(head)
    if head_effective <= effective_bp(reference):
        return []
    measured = head["last_observed"]["line_bp"]
    expected = max(effective_bp(reference), measured - head["noise_margin_bp"])
    problems: list[str] = []
    if head["min_line_bp"] != head["watermark_bp"]:
        problems.append(
            f"min_line_bp {_format_bp(head['min_line_bp'])} != watermark_bp {_format_bp(head['watermark_bp'])}"
        )
    if measured <= 0:
        problems.append("抬升缺少 last_observed.line_bp（必须由 --write 写入）")
    if head_effective != expected:
        problems.append(
            f"有效水位 {_format_bp(head_effective)} != --write 期望 {_format_bp(expected)}"
            f"（实测 {_format_bp(measured)} − 余量 {head['noise_margin_bp']}bp）"
        )
    if not _has_new_raise(head, reference):
        problems.append("抬升缺少新的 history[].kind=raise 审计条目（必须由 --write 写入）")
    return problems


def _assert_self_consistent(data: dict[str, Any]) -> None:
    effective = effective_bp(data)
    if effective < ABSOLUTE_MIN_LINE_BP:
        raise RatchetInputError(f"有效水位 {_format_bp(effective)} 低于绝对下限 {_format_bp(ABSOLUTE_MIN_LINE_BP)}")
    bound = data["last_observed"]["line_bp"] - data["noise_margin_bp"]
    if effective > bound:
        raise RatchetInputError(
            f"有效水位 {_format_bp(effective)} 高于「最近实测 {_format_bp(data['last_observed']['line_bp'])} "
            f"− 余量 {data['noise_margin_bp']}bp = {_format_bp(bound)}」，基线不可达"
        )


def _has_lower_approval(baseline: dict[str, Any]) -> bool:
    """基线是否已登记与当前水位同值的 ``lower`` 审批条目（分母缩水守卫的豁免依据）。

    ``--check`` 无参考版本、无法判定条目新旧，故只做存在性判断；条目是否为本次新增由
    常驻守卫 ``--guard`` 相对 ``origin/main`` 校验。
    """
    target = effective_bp(baseline)
    return target == baseline["min_line_bp"] == baseline["watermark_bp"] and any(
        entry["kind"] == "lower" and entry["to_bp"] == target for entry in baseline["history"]
    )


def run_print_threshold(baseline_path: Path) -> int:
    data = load_baseline(baseline_path)
    print(format_threshold(effective_bp(data)))
    return 0


def run_check(lcov_path: Path, baseline_path: Path) -> int:
    hit, total, lf_total, lh_total = parse_lcov(lcov_path)
    measured = measured_bp(hit, total)
    baseline = load_baseline(baseline_path)
    threshold = effective_bp(baseline)
    if threshold < ABSOLUTE_MIN_LINE_BP:
        # 双重防线：--guard 会拒绝，但 --check 也不得接受被手改到绝对下限以下的门槛。
        raise RatchetInputError(f"有效水位 {_format_bp(threshold)} 低于绝对下限 {_format_bp(ABSOLUTE_MIN_LINE_BP)}")
    print(
        f"Rust sidecar 行覆盖率达到 {_format_bp(measured)}（DA 口径：命中 {hit}/{total}）；"
        f"门槛 {_format_bp(threshold)}（min_line_bp {_format_bp(baseline['min_line_bp'])}，"
        f"watermark_bp {_format_bp(baseline['watermark_bp'])}）"
    )
    if lf_total is not None and (lf_total != total or lh_total != hit):
        print(
            f"::warning::lcov 的 LF/LH 汇总（LF={lf_total}，LH={lh_total}）与 DA 记录（{total}/{hit}）不一致；"
            "以 DA 为准（LF/LH 为逐文件行数，跨文件累加会给出错误分母）"
        )
    if measured < threshold:
        print(
            f"::error::Rust sidecar 行覆盖率 {_format_bp(measured)} 低于棘轮门槛 {_format_bp(threshold)}："
            f"请补充测试；确需下调水位须在 {BASELINE_NAME} 的 history 登记 lower 条目并审批",
            file=sys.stderr,
        )
        return 1
    previous_total = baseline["last_observed"]["total"]
    if total < previous_total * DENOMINATOR_SHRINK_RATIO and not _has_lower_approval(baseline):
        print(
            f"::error::覆盖率分母（DA 记录总数）从 {previous_total} 缩水到 {total}（>2%），"
            f"疑似通过删模块 / 改统计口径刷高百分比；确属口径调整须在 {BASELINE_NAME} 的 history "
            "登记 lower 条目（reason / approved_by）后再跑，或由人工以 --write --reason 记录 denominator 条目",
            file=sys.stderr,
        )
        return 1
    print("Rust 覆盖率棘轮检查通过")
    return 0


def run_guard(args: argparse.Namespace) -> int:
    head = load_baseline(args.baseline)
    _assert_self_consistent(head)

    base = args.base
    if base is not None and not base.strip():
        raise RatchetInputError("--base 显式给出但为空字符串")
    if base is None:
        print(
            f"guard: schema 通过，有效水位 {_format_bp(effective_bp(head))} "
            f">= 绝对下限 {_format_bp(ABSOLUTE_MIN_LINE_BP)}（未指定 --base，仅做静态校验）"
        )
        return 0

    base_rev = base.strip()
    if base_rev == ZERO_SHA:
        print("guard: bootstrap（--base 为全 0 SHA，首次引入基线）")
        return 0

    _verify_rev(base_rev)
    base_data = _load_reference(base_rev)
    if base_data is None:
        print(f"guard: bootstrap（{base_rev} 无 {BASELINE_NAME}）")
        return 0

    hard = _hard_violations(head, base_data)
    if hard:
        print(f"::error::Rust 覆盖率基线相对 {base_rev} 含不可豁免的违规：" + "；".join(hard), file=sys.stderr)
        return 1

    violations = _monotonic_violations(head, base_data)
    lower_allowed = _has_new_valid_lower(head, base_data)
    if violations:
        if not lower_allowed:
            print(
                f"::error::Rust 覆盖率基线相对 {base_rev} 回退："
                + "；".join(violations)
                + "（唯一降级通道是新增 history[].kind=lower 条目，含 reason 与 approved_by）",
                file=sys.stderr,
            )
            return 1
        print(
            f"::warning::Rust 覆盖率水位下调（新增合法 lower 条目，对比 {base_rev}；需人工批准）："
            + "；".join(violations)
        )

    if not (lower_allowed and violations):
        # 只有「由 lower 条目解释的真实回退」才豁免形态校验；抬升 + 伪造 lower 条目不放行。
        shape = _write_shape_violations(head, base_data)
        if shape:
            print(
                f"::error::Rust 覆盖率基线抬升必须由 --write 产生（对比 {base_rev}）：" + "；".join(shape),
                file=sys.stderr,
            )
            return 1

    print(f"guard: 通过（有效水位 {_format_bp(effective_bp(head))}，对比基准 {base_rev}）")
    return 0


def _timestamp(value: str | None) -> str:
    if value:
        return value
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    """临时文件 + ``os.replace`` 原子替换，输出格式稳定便于 diff。"""
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    handle, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def run_write(args: argparse.Namespace) -> int:
    if args.lcov is None:
        raise RatchetInputError("--write 必须提供 --lcov")
    if not args.run_url or not args.run_url.strip():
        raise RatchetInputError("--write 必须提供非空 --run-url（抬升审计来源）")
    run_url = args.run_url.strip()
    hit, total, _lf_total, _lh_total = parse_lcov(args.lcov)
    measured = measured_bp(hit, total)
    baseline = load_baseline(args.baseline)
    now = _timestamp(args.now)

    previous = baseline["last_observed"]
    history: list[dict[str, Any]] = [entry for entry in baseline["history"] if isinstance(entry, dict)]
    denominator_recorded = False
    if previous["total"] > 0 and total < previous["total"] * DENOMINATOR_SHRINK_RATIO:
        reason = (args.reason or "").strip()
        if not reason:
            raise RatchetInputError(
                f"覆盖率分母（DA 记录总数）从 {previous['total']} 缩水到 {total}（>2%），"
                "疑似删模块 / 改统计口径；确属口径调整须显式传 --reason（将记录 denominator 条目）"
            )
        history.append(
            {
                "kind": "denominator",
                "from_total": previous["total"],
                "to_total": total,
                "reason": reason,
                "at": now,
            }
        )
        denominator_recorded = True

    effective = effective_bp(baseline)
    candidate = max(effective, measured - baseline["noise_margin_bp"])
    raised = candidate > effective
    if not raised and not denominator_recorded:
        print(
            f"write: 无需抬升（实测 {_format_bp(measured)}，余量 {baseline['noise_margin_bp']}bp，"
            f"有效水位 {_format_bp(effective)}）"
        )
        return 0

    if raised:
        baseline["min_line_bp"] = candidate
        baseline["watermark_bp"] = candidate
        entry: dict[str, Any] = {
            "kind": "raise",
            "from_bp": effective,
            "to_bp": candidate,
            "measured_bp": measured,
            "at": now,
        }
        reason = (args.reason or "").strip()
        if reason:
            entry["reason"] = reason
        history.append(entry)
    baseline["updated_at"] = now
    baseline["updated_by_run"] = run_url
    baseline["last_observed"] = {
        "line_bp": measured,
        "hit": hit,
        "total": total,
        "run_url": run_url,
        "at": now,
    }
    baseline["history"] = history[-HISTORY_LIMIT:]
    validate_baseline(baseline)
    _atomic_write(args.baseline, baseline)
    if raised:
        print(
            f"write: Rust 覆盖率水位 {_format_bp(effective)} -> {_format_bp(candidate)}"
            f"（实测 {_format_bp(measured)}，DA 分母 {total}）"
        )
    else:
        print(f"write: 仅登记分母口径调整（{previous['total']} -> {total}），水位保持 {_format_bp(effective)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Rust sidecar 行覆盖率单向棘轮门禁（整数基点 + 双字段水位）")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--print-threshold", dest="print_threshold", action="store_true", help="打印有效水位百分数")
    mode.add_argument("--check", action="store_true", help="用 lcov 的 DA 记录校验实测是否达门槛")
    mode.add_argument("--guard", action="store_true", help="静态校验基线 schema 与跨版本单调性")
    mode.add_argument("--write", action="store_true", help="按实测值抬升基线")
    parser.add_argument("--baseline", type=Path, default=ROOT / BASELINE_NAME, help="基线文件路径（HEAD 侧）")
    parser.add_argument("--lcov", type=Path, default=None, help="cargo llvm-cov 生成的 lcov.info 路径")
    parser.add_argument("--base", default=None, help="对比基准 rev（PR: origin/main）")
    parser.add_argument("--run-url", dest="run_url", default="", help="写入 last_observed / history 的流水线链接")
    parser.add_argument("--reason", default=None, help="分母口径调整理由（缩水 >2%% 时必填）")
    parser.add_argument("--now", default=None, help="覆盖时间戳（测试用）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.print_threshold:
            return run_print_threshold(args.baseline)
        if args.check:
            if args.lcov is None:
                raise RatchetInputError("--check 必须提供 --lcov")
            return run_check(args.lcov, args.baseline)
        if args.guard:
            return run_guard(args)
        return run_write(args)
    except RatchetInputError as exc:
        print(f"::error::Rust 覆盖率棘轮输入非法：{exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"::error::Rust 覆盖率棘轮读取失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
