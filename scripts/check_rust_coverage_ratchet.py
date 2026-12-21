"""Rust sidecar 行覆盖率单向棘轮门禁（整体水位 + 逐 ``.rs`` 文件水位，配置驱动）。

背景
----
``sidecar.yml`` 曾把行覆盖率门槛硬编码进 ``cargo llvm-cov --fail-under-lines 75``，
每次抬档都要同时改 workflow、文档与契约测试三处，三处必然漂移。本脚本把棘轮语义搬进
根目录 ``rust-coverage-baseline.json``：整数基点（83.99% → ``8399``）、双字段水位
（``min_line_bp`` / ``watermark_bp``）、余量只降不升；workflow 只调用脚本，不再出现任何
数字门槛。

v2（逐 ``.rs`` 文件棘轮）
-------------------------
``lcov.info`` 已按 ``SF:`` 分段携带每个 ``.rs`` 文件的 ``DA:`` 记录，因此逐文件棘轮零构建
开销。v2 在原整体字段之外新增：

- ``files``：``{相对 sidecars/qtrading-pg-sidecar/ 的 POSIX 路径: {"bp": 整数基点, "missing": 缺失行数}}``，
  只收录 ``src/`` 下的 ``.rs``（Cargo registry / stdlib 路径被跳过）；
- ``file_step_bp`` / ``file_cap_bp`` / ``new_file_min_bp``：逐文件 50bp 分档、封顶 90%（整体不封顶）、
  新增 ``.rs`` 文件默认准入 80%；
- ``baseline_commit`` / ``source_tree_sha``：写回时的基准提交与 Rust 源码树指纹（新鲜度校验）。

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
    打印整体有效水位（百分数，向下取两位小数、不四舍五入），供人工或外部消费；配置缺失 /
    结构非法时退出 2，**绝不回落到任何默认值**。
``--check --lcov <path>``
    整体：用 DA 记录重算实测基点，与 ``effective = max(min_line_bp, watermark_bp)`` 比较；
    分母（DA 总数）较 ``last_observed.total`` 缩水超过 2% 且基线无同值 ``lower`` 审批条目
    时同样退出 1（防止靠删模块 / 改统计口径刷高百分比）。逐文件：既有文件按 OR 容忍
    （``measured_bp >= bp`` 或 ``missing <= 水位 missing``），未建档的**新增** ``.rs`` 必须
    ``>= new_file_min_bp``；基线尚无 ``files`` 键（逐文件水位未建档）时按 bootstrap 跳过逐文件
    准入，建档由 main 首次 ``--write`` 完成；改名经 ``RATCHET_GIT_BASE`` 的 ``-M50%`` 映射继承旧路径水位
    （不二次判新；映射统一经 ``_to_sidecar_renames`` 由仓库根相对路径转为 sidecar 相对键空间）。
    ``--check-source-completeness`` 额外要求 ``src/`` 下全部非空 ``.rs``
    出现在 lcov 中（防 lcov 截断）。
``--guard [--base <rev>] [--main-tip <rev>]``
    纯静态校验：schema 自洽（``line_bp`` 与 ``hit`` / ``total`` 一致）、有效水位不低于绝对
    下限 ``ABSOLUTE_MIN_LINE_BP``、不高于最近实测减去噪声余量（禁止不可达水位）、相对
    ``--base`` 不回退（整体与逐文件同规则）。唯一合法降级通道是**新增**的
    ``history[].kind == "lower"`` 条目（``reason`` / ``approved_by`` 必填，``to_bp`` 与
    ``min_line_bp`` / ``watermark_bp`` 一致）。**治理参数没有 ``lower`` 通道**：``noise_margin_bp``
    只降不升，``file_step_bp`` 只降不升（且 ``1 <= file_step_bp <= 10000``，0 会让 ``--write`` 量化
    除零崩溃），``file_cap_bp`` / ``new_file_min_bp`` 只升不降（双方均为 v2 时比对）；放宽任一参数
    等于让棘轮永久停滞。发生抬升时形态必须等于 ``--write`` 的唯一输出
    （双字段同值、期望值公式、新增 ``raise`` 审计条目）；整体不变而逐文件变动时必须带新增的
    ``files_update`` 审计条目。逐文件条目指向的 ``.rs`` 已从 ``HEAD`` 删除时放行（确实删除），
    仍存在则必须保留条目（或随改名迁移）。``--base`` 为全 0 SHA 或该版本无基线文件时按
    bootstrap 放行。``--main-tip`` 额外对比远端 tip，并对「相对 base 抬升」强制校验
    ``source_tree_sha == compute_source_tree_sha("HEAD", "rust")``（防陈旧自动 PR 合入）。
``--write --lcov <path> --run-url <url> --coverage-meta <path> [--reason <text>]``
    整体按 ``candidate = max(effective, measured - noise_margin_bp)`` 抬升；逐文件按
    ``max(prev, min(cap, 量化(实测 - 20bp)))`` 单向抬升、新增建档、删除回收、改名迁键。
    整体与逐文件解耦：整体未抬升而逐文件有实质变化时保持整体水位不变，仅追加
    ``history[].kind == "files_update"``（含抬升/新增/回收/改名统计）。分母缩水超过 2% 时
    必须带 ``--reason`` 并记录 ``denominator`` 条目。**必须**提供 ``--coverage-meta``
    （``source_sha`` / ``source_tree_sha`` / ``pyproject_sha256``），与目标源码树
    （``--expected-tree-sha``，缺省按 ``origin/main`` 现算）及当前 ``pyproject.toml`` 一致才
    写盘；不一致时 ``::warning::`` 安全跳过（exit 0）。``--expected-sha`` 只作
    ``baseline_commit`` 审计锚，不参与新鲜度判定（P1-1）。

退出码
------
0 通过 / 1 门禁失败 / 2 输入非法（fail-closed：基线缺失或 schema 非法、lcov 缺失或含非法
DA / SF 行、SF 路径越界或归一化后冲突、DA 总数为 0、git rev 不可解析、``--write`` 缺
``--run-url`` / ``--coverage-meta`` 或分母缩水缺 ``--reason``）。

纯标准库实现，不 import coverage / cargo；git / 指纹 / 原子写 / 稀疏水位纯函数复用
``scripts/ratchet_common.py``（与 Python 侧同一口径）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:  # 直接运行 `python scripts/check_rust_coverage_ratchet.py` 时 scripts/ 即 sys.path[0]
    import ratchet_common
except ModuleNotFoundError:  # 以 `scripts.check_rust_coverage_ratchet` 导入（pytest）
    from scripts import ratchet_common

ROOT = Path(__file__).resolve().parent.parent

BASELINE_NAME = "rust-coverage-baseline.json"
SCHEMA_VERSION = 2
SCHEMA_VERSION_V1 = 1
# 迁移前 workflow 的硬编码下限（75%）：任何整体水位都不得低于它。
ABSOLUTE_MIN_LINE_BP = 7500
HISTORY_LIMIT = 50
# 整体余量只降不升（与 Python 侧 D9 同构）：抬高余量等于变相降低棘轮。
MAX_NOISE_MARGIN_BP = 50
# 分母（DA 总数）缩水比例：--check 与 --write 共用同一阈值。
DENOMINATOR_SHRINK_RATIO = 0.98
# 逐文件棘轮参数（v2）：50bp 分档 / 20bp 余量 / 单文件封顶 90% / 新增文件准入 80%。
FILE_STEP_BP = 50
FILE_NOISE_MARGIN_BP = 20
FILE_CAP_BP = 9000
NEW_FILE_MIN_BP = 8000
SIDECAR_DIR = "sidecars/qtrading-pg-sidecar"
FILE_KEY_ROOT = "src/"
DEFAULT_TREE_REV = "origin/main"
ZERO_SHA = "0" * 40
_FULL_BP = 10000
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_COMMIT_SHA_HEX = re.compile(r"[0-9a-f]{40}")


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


def _require_sha256(value: object, label: str) -> str:
    if not isinstance(value, str) or not _SHA256_HEX.fullmatch(value):
        raise RatchetInputError(f"{label} 必须为 64 位小写十六进制 SHA-256，实际: {value!r}")
    return value


def _validate_history_entry(entry: object) -> None:
    if not isinstance(entry, dict):
        raise RatchetInputError(f"history 条目必须为 JSON 对象，实际: {entry!r}")
    kind = entry.get("kind")
    if kind not in {"raise", "lower", "denominator", "files_update"}:
        raise RatchetInputError(f"history 条目 kind 必须为 raise/lower/denominator/files_update，实际: {kind!r}")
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
    elif kind == "files_update":
        for key in ("files_raised", "files_added", "files_retired", "files_renamed"):
            _require_non_negative_int(entry.get(key, 0), f"history(files_update).{key}")
        _require_non_negative_int(entry.get("files_total", 0), "history(files_update).files_total")
    else:
        _require_non_negative_int(entry.get("from_total"), "history(denominator).from_total")
        _require_non_negative_int(entry.get("to_total"), "history(denominator).to_total")
        _require_non_empty_str(entry.get("reason"), "history(denominator).reason")


def _normalize_file_key(value: object, label: str) -> str:
    """校验逐文件键：相对 sidecar 根的 POSIX 路径、``src/`` 下 ``.rs``、无越界。"""
    if not isinstance(value, str) or not value.strip():
        raise RatchetInputError(f"{label} 必须为非空字符串，实际: {value!r}")
    text = value.strip()
    parts = text.split("/")
    if ".." in parts or text.startswith("/") or "\\" in text:
        raise RatchetInputError(f"{label} 必须为相对 POSIX 路径且不得越界: {value!r}")
    if not text.startswith(FILE_KEY_ROOT) or not text.endswith(".rs"):
        raise RatchetInputError(f"{label} 只允许 {FILE_KEY_ROOT}*.rs：{value!r}")
    return text


def _validate_files(raw: object) -> dict[str, dict[str, int]]:
    """校验 ``files``：路径 → ``{"bp": int, "missing": int}``。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise RatchetInputError("files 必须为 JSON 对象（路径 → {bp, missing}）")
    files: dict[str, dict[str, int]] = {}
    for raw_path, raw_entry in raw.items():
        key = _normalize_file_key(raw_path, "files 键")
        if not isinstance(raw_entry, dict):
            raise RatchetInputError(f"files[{key}] 必须为 JSON 对象")
        bp = _require_bp(raw_entry.get("bp"), f"files[{key}].bp")
        missing = _require_non_negative_int(raw_entry.get("missing"), f"files[{key}].missing")
        files[key] = {"bp": bp, "missing": missing}
    return files


def validate_baseline(data: object) -> dict[str, Any]:
    """校验基线结构（v1 / v2 兼容），返回同一对象（类型收窄）。"""
    if not isinstance(data, dict):
        raise RatchetInputError(f"基线文件根节点必须为 JSON 对象，实际: {type(data).__name__}")
    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version not in (SCHEMA_VERSION_V1, SCHEMA_VERSION):
        raise RatchetInputError(
            f"schema_version 必须为 {SCHEMA_VERSION_V1} 或 {SCHEMA_VERSION}，实际: {schema_version!r}"
        )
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
    if schema_version == SCHEMA_VERSION:
        data["files"] = _validate_files(data.get("files"))
        if data.get("baseline_commit") is not None:
            commit = data["baseline_commit"]
            if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit):
                raise RatchetInputError(f"baseline_commit 必须为小写十六进制 commit SHA，实际: {commit!r}")
        if data.get("source_tree_sha") is not None:
            _require_sha256(data["source_tree_sha"], "source_tree_sha")
        file_step = _require_bp(data.get("file_step_bp", FILE_STEP_BP), "file_step_bp")
        if file_step <= 0:
            # 量化公式 ``(bp // step_bp) * step_bp`` 以 step_bp 为除数：0 会让 --guard 绿灯而 --write 崩溃。
            raise RatchetInputError(f"file_step_bp 必须 >= 1（分档为量化步长，不得为 0），实际: {file_step}")
        file_cap = _require_bp(data.get("file_cap_bp", FILE_CAP_BP), "file_cap_bp")
        if file_cap <= ABSOLUTE_MIN_LINE_BP:
            raise RatchetInputError(f"file_cap_bp {file_cap} 必须高于绝对下限 {ABSOLUTE_MIN_LINE_BP}")
        _require_bp(data.get("new_file_min_bp", NEW_FILE_MIN_BP), "new_file_min_bp")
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


def baseline_files(data: dict[str, Any]) -> dict[str, dict[str, int]]:
    """逐文件水位（v1 无 ``files``，视为空集 → 首次建档）。"""
    return data.get("files") or {}


def _normalize_source_path(raw: str) -> str | None:
    """把 ``SF:`` 原始路径归一化为相对 sidecar 根的 ``src/*.rs``；非本 crate 路径返回 None。

    绝对路径（``/home/runner/work/.../sidecars/qtrading-pg-sidecar/src/run.rs``）、含仓库根前缀
    与已相对的 ``src/run.rs`` 都归一到同一键；含 ``..`` 视作越界（fail-closed），Cargo
    registry / stdlib 等不在 ``src/`` 下的路径直接跳过。
    """
    text = raw.strip().replace("\\", "/")
    if not text:
        return None
    marker = f"{SIDECAR_DIR}/"
    index = text.find(marker)
    rel = text[index + len(marker) :] if index >= 0 else text
    parts = rel.split("/")
    if ".." in parts:
        raise RatchetInputError(f"lcov 的 SF 路径越界（含 ..）: {raw!r}")
    rel = "/".join(part for part in parts if part not in ("", "."))
    if not rel.startswith(FILE_KEY_ROOT) or not rel.endswith(".rs"):
        return None
    return rel


def _parse_lcov_document(path: Path) -> tuple[int, int, int | None, int | None, dict[str, dict[str, int]]]:
    """解析 lcov，返回 ``(hit, total, lf, lh, files)``；``files`` 为逐文件 ``{hit, total}``。"""
    if not path.is_file():
        raise RatchetInputError(f"lcov 文件不存在: {path}")
    hit = 0
    total = 0
    lf_total: int | None = None
    lh_total: int | None = None
    files: dict[str, dict[str, int]] = {}
    current: str | None = None
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if line.startswith("SF:"):
            current = _normalize_source_path(line[3:])
            if current is not None:
                if current in files:
                    raise RatchetInputError(f"{path}:{lineno} SF 归一化后重复: {current!r}")
                files[current] = {"hit": 0, "total": 0}
            continue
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
            if current is not None:
                bucket = files[current]
                bucket["total"] += 1
                if count > 0:
                    bucket["hit"] += 1
        elif line.startswith("LF:"):
            lf_total = (lf_total or 0) + _parse_lcov_counter(line, path, lineno)
        elif line.startswith("LH:"):
            lh_total = (lh_total or 0) + _parse_lcov_counter(line, path, lineno)
    if total == 0:
        raise RatchetInputError(f"{path} 没有任何 DA 记录，无法计算行覆盖率")
    return hit, total, lf_total, lh_total, files


def parse_lcov(path: Path, *, expected_total: int | None = None) -> tuple[int, int, int | None, int | None]:
    """按 ``DA`` 记录统计整体 ``(hit, total, lf_total, lh_total)``（逐文件见 :func:`parse_lcov_files`）。"""
    hit, total, lf_total, lh_total, _files = _parse_lcov_document(path)
    if expected_total is not None and total != expected_total:
        raise RatchetInputError(f"{path} 的 DA 记录数为 {total}，与期望 {expected_total} 不一致")
    return hit, total, lf_total, lh_total


def parse_lcov_files(path: Path) -> tuple[tuple[int, int, int | None, int | None], dict[str, dict[str, int]]]:
    """返回 ``((hit, total, lf_total, lh_total), files)``：整体口径与逐文件口径一次解析。"""
    hit, total, lf_total, lh_total, files = _parse_lcov_document(path)
    return (hit, total, lf_total, lh_total), files


def _parse_lcov_counter(line: str, path: Path, lineno: int) -> int:
    try:
        value = int(line[3:])
    except ValueError as exc:
        raise RatchetInputError(f"{path}:{lineno} {line!r} 含非法整数") from exc
    if value < 0:
        raise RatchetInputError(f"{path}:{lineno} {line!r} 数值为负")
    return value


def _git(*args: str) -> Any:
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

    用 ``git ls-tree`` 判定「路径不存在」而非 ``cat-file -e`` 的任意失败，避免把对象缺失
    （浅历史 / 损坏仓库）误判成 bootstrap（fail-open）。
    """
    try:
        return ratchet_common.file_text_in_rev(rev, relative_path)
    except ratchet_common.RatchetError as exc:
        raise RatchetInputError(str(exc)) from exc


def _compute_source_tree_sha(rev: str) -> str:
    """Rust 域源码树指纹（排除 ``*.md``，纯文档改动不改变指纹）。"""
    try:
        return ratchet_common.compute_source_tree_sha(rev, "rust")
    except ratchet_common.RatchetError as exc:
        raise RatchetInputError(f"计算 {rev} 的源码树指纹失败: {exc}") from exc


def _strip_sidecar_prefix(git_path: str) -> str | None:
    """仓库根相对路径 → 相对 sidecar 根的 POSIX 路径；不在 sidecar 子树内返回 None。

    与 ``scripts/scan_weak_assertions.py::_baseline_key`` 同一做法：git 输出的是仓库根相对
    路径（``sidecars/qtrading-pg-sidecar/src/old.rs``），而水位键是 sidecar 相对路径，
    命名空间转换必须显式做一次，不能依赖调用方各自猜。
    """
    text = git_path.strip().replace("\\", "/")
    prefix = f"{SIDECAR_DIR}/"
    return text[len(prefix) :] if text.startswith(prefix) else None


def _to_sidecar_renames(raw: Mapping[str, str]) -> dict[str, str]:
    """``-M50%`` 改名映射（仓库根相对路径）→ 逐文件水位键空间（相对 sidecar 根的 ``src/*.rs``）。

    ``ratchet_common.detect_git_renames`` 在仓库根执行 ``git diff``，键值为
    ``sidecars/qtrading-pg-sidecar/src/old.rs``；而 ``files`` 键与 ``parse_lcov_files()`` 输出
    都是 ``src/old.rs``。不剥离前缀时 ``renames.get("src/old.rs")`` 恒为 None，改名继承在
    ``--check`` / ``--guard`` / ``--write`` 三处会同时静默失效。只保留两端都在 sidecar
    ``src/`` 下的 ``.rs``（跨入 / 跨出 ``src/`` 不是继承关系：跨出即不再建档，跨入按新增准入）。
    """
    renames: dict[str, str] = {}
    for raw_old, raw_new in raw.items():
        old = _strip_sidecar_prefix(raw_old)
        new = _strip_sidecar_prefix(raw_new)
        if old is None or new is None:
            continue
        if not old.startswith(FILE_KEY_ROOT) or not new.startswith(FILE_KEY_ROOT):
            continue
        if not old.endswith(".rs") or not new.endswith(".rs"):
            continue
        renames[old] = new
    return renames


def _load_rename_map(base_rev: str) -> dict[str, str]:
    """可信重命名映射（``-M50%``）：基准优先取基准版本的 ``baseline_commit``，否则回退 ``base_rev``。

    ``baseline_commit`` 是「上次写回时的提交」：它是 HEAD 祖先（且非全 0）时必须作为锚——跨 PR
    未写回窗口（PR-A 的 ``git mv`` 已合入、自动写回 PR 尚未合并）里 ``base_rev`` 已在改名之后，
    只按它检测会返回空映射，PR-B 丢失改名继承（P2-2）。锚点陈旧（squash / rebase 后的孤儿提交
    或浅历史缺对象）与全 0 占位时只告警并回退 ``base_rev``，不 fail-closed（否则修复 PR 会被
    base 侧旧锚点死锁）；只信 git 中的基准文件，不信工作区里可被 PR 修改的值。
    """
    text = _file_text_in_rev(base_rev, BASELINE_NAME)
    anchor = base_rev
    if text is not None:
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RatchetInputError(f"{base_rev}:{BASELINE_NAME} 不是合法 JSON: {exc}") from exc
        if isinstance(raw, dict) and raw.get("schema_version") == SCHEMA_VERSION:
            commit = raw.get("baseline_commit")
            if isinstance(commit, str) and commit:
                if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit):
                    raise RatchetInputError(f"{base_rev}:{BASELINE_NAME}.baseline_commit 非法: {commit!r}")
                if commit.strip("0") and _git("merge-base", "--is-ancestor", commit, "HEAD").returncode == 0:
                    anchor = commit
                else:
                    print(
                        f"[WARN] 基线 baseline_commit {commit[:12]}… 不是 HEAD 祖先（全 0 占位，"
                        f"或 squash/rebase 历史重写），改名继承改用 {base_rev[:12]}… 为基准",
                        file=sys.stderr,
                    )
    try:
        return _to_sidecar_renames(ratchet_common.detect_git_renames(anchor))
    except ratchet_common.RatchetError as exc:
        raise RatchetInputError(str(exc)) from exc


def _sidecar_path(key: str) -> str:
    return f"{SIDECAR_DIR}/{key}"


def _load_reference(rev: str) -> dict[str, Any] | None:
    text = _file_text_in_rev(rev, BASELINE_NAME)
    if text is None:
        return None
    return parse_baseline(text, f"{rev}:{BASELINE_NAME}")


def _history_identity(entry: dict[str, Any]) -> tuple[Any, ...]:
    """history 条目的稳定身份；刻意忽略 ``at`` / ``reason`` 等描述字段。"""
    kind = entry.get("kind")
    if kind == "denominator":
        return ("denominator", int(entry.get("to_total", 0)))
    if kind == "files_update":
        return (
            "files_update",
            int(entry.get("files_raised", 0)),
            int(entry.get("files_added", 0)),
            int(entry.get("files_retired", 0)),
            int(entry.get("files_renamed", 0)),
            int(entry.get("files_total", 0)),
        )
    return (str(kind), int(entry.get("to_bp", 0)))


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


def _has_new_files_update(head: dict[str, Any], reference: dict[str, Any]) -> bool:
    known = {_history_identity(entry) for entry in reference["history"]}
    return any(entry["kind"] == "files_update" and _history_identity(entry) not in known for entry in head["history"])


def _hard_violations(head: dict[str, Any], reference: dict[str, Any]) -> list[str]:
    """不允许 ``lower`` 条目豁免的硬违规：整体余量与逐文件治理参数只紧不松。

    治理参数（``file_step_bp`` / ``file_cap_bp`` / ``new_file_min_bp``）不是水位数值本身，放宽它们
    等于让逐文件棘轮永久停滞（分档调大 / 封顶压低 / 准入归零），因此不提供 ``lower`` 通道，与
    ``noise_margin_bp`` 同列硬违规。数值比对仅在双方均为 v2 时进行：v1 基线没有这些字段，按默认值
    参与比对会把「v1 基准 + v2 head」的升级 PR 误判成放宽。也正因如此，v2 → v1 的 schema 降级必须
    单独阻断——降级后逐文件参数既不受 schema 校验也不再参与逐项比对，是绕过本守卫的唯一形态。
    """
    problems: list[str] = []
    if head["noise_margin_bp"] > reference["noise_margin_bp"]:
        problems.append(f"noise_margin_bp {head['noise_margin_bp']} > {reference['noise_margin_bp']}（余量只降不升）")
    head_is_v2 = head.get("schema_version") == SCHEMA_VERSION
    if reference.get("schema_version") == SCHEMA_VERSION and not head_is_v2:
        downgraded = head.get("schema_version")
        problems.append(f"schema_version 由 {SCHEMA_VERSION} 降级为 {downgraded!r}（降级即放宽逐文件棘轮）")
    if head_is_v2 and reference.get("schema_version") == SCHEMA_VERSION:
        head_step = int(head.get("file_step_bp", FILE_STEP_BP))
        reference_step = int(reference.get("file_step_bp", FILE_STEP_BP))
        if head_step > reference_step:
            problems.append(f"file_step_bp {head_step} > {reference_step}（分档只降不升，抬高分档让逐文件棘轮停滞）")
        head_cap = int(head.get("file_cap_bp", FILE_CAP_BP))
        reference_cap = int(reference.get("file_cap_bp", FILE_CAP_BP))
        if head_cap < reference_cap:
            problems.append(f"file_cap_bp {head_cap} < {reference_cap}（封顶只升不降，压低封顶即封死逐文件抬升）")
        head_min = int(head.get("new_file_min_bp", NEW_FILE_MIN_BP))
        reference_min = int(reference.get("new_file_min_bp", NEW_FILE_MIN_BP))
        if head_min < reference_min:
            problems.append(f"new_file_min_bp {head_min} < {reference_min}（新增文件准入门槛只升不降）")
    return problems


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


def _file_monotonic_violations(
    head_files: dict[str, dict[str, int]],
    reference_files: dict[str, dict[str, int]],
    renames: dict[str, str],
    label: str,
) -> list[str]:
    """逐文件水位相对基准不回退（含改名继承：旧键迁到新键后不得更低/更松）。"""
    violations: list[str] = []
    for path, reference_entry in sorted(reference_files.items()):
        head_entry = head_files.get(path)
        if head_entry is None:
            renamed_to = renames.get(path)
            if renamed_to is not None:
                head_entry = head_files.get(renamed_to)
                if head_entry is None:
                    # 改名后目标仍存在却没有条目：既没保留旧键也没迁移水位 = 静默放宽，
                    # 必须阻断（只有「目标也确实删除」才是真删除）。
                    if _file_text_in_rev("HEAD", _sidecar_path(renamed_to)) is None:
                        continue
                    violations.append(
                        f"{path} → {renamed_to}: 改名后目标 .rs 仍存在于 HEAD，但逐文件水位条目缺失"
                        "（须保留旧键，或由 --write 迁移水位）"
                    )
                    continue
                if head_entry["bp"] < reference_entry["bp"] or head_entry["missing"] > reference_entry["missing"]:
                    violations.append(
                        f"{path} → {renamed_to}: 改名后水位 {head_entry['bp']}bp/{head_entry['missing']} "
                        f"不得低于原 {reference_entry['bp']}bp/{reference_entry['missing']}（对比 {label}）"
                    )
                continue
            # 条目消失：确实删除的文件由调用方核验后放行；此处只报「仍存在却缺条目」。
            if _file_text_in_rev("HEAD", _sidecar_path(path)) is not None:
                violations.append(f"{path}: 逐文件水位条目消失，但该 .rs 仍存在于 HEAD（删除条目=放宽）")
            continue
        if head_entry["bp"] < reference_entry["bp"]:
            violations.append(
                f"{path}: 逐文件水位 {head_entry['bp']}bp < {label} 的 {reference_entry['bp']}bp（只升不降）"
            )
        if head_entry["missing"] > reference_entry["missing"]:
            violations.append(
                f"{path}: 逐文件 missing {head_entry['missing']} > {label} 的 {reference_entry['missing']}（只降不升）"
            )
    return violations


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


def find_missing_sources(files: dict[str, dict[str, int]]) -> list[str]:
    """``src/`` 下全部非空 ``.rs`` 必须出现在 lcov 中（防 lcov 截断 / 漏采）。"""
    root = ROOT / SIDECAR_DIR / FILE_KEY_ROOT
    if not root.is_dir():
        raise RatchetInputError(f"sidecar 源码目录不存在，无法核对漏采: {root}")
    missing: list[str] = []
    for path in sorted(root.rglob("*.rs")):
        if path.stat().st_size == 0:
            continue
        key = f"{FILE_KEY_ROOT}{path.relative_to(root).as_posix()}"
        if key not in files:
            missing.append(key)
    return missing


def run_check(lcov_path: Path, baseline_path: Path, *, source_completeness: bool = False) -> int:
    overall, files = parse_lcov_files(lcov_path)
    hit, total, lf_total, lh_total = overall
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

    verdict = _check_files(files, baseline)
    if source_completeness:
        missing = find_missing_sources(files)
        if missing:
            print(
                f"::error::{len(missing)} 个 sidecar 源码 .rs 未出现在 lcov 中（采集不完整，fail-closed）：",
                file=sys.stderr,
            )
            for key in missing[:20]:
                print(f"  - {key}", file=sys.stderr)
            return 1
    if verdict:
        return 1
    print(f"Rust 覆盖率棘轮检查通过（整体 + {len(files)} 个 .rs 文件）")
    return 0


def _check_files(files: dict[str, dict[str, int]], baseline: dict[str, Any]) -> int:
    """逐文件判定：既有 OR 容忍，未建档的新增文件必须达 ``new_file_min_bp``。

    基线尚无 ``files`` 键（整体 v1 形态，逐文件水位尚未建档）时按 bootstrap 跳过准入判定：
    ``files`` 由 main 的 ``--write`` 首次建档（零手工冷启动），建档前每个既有 ``.rs`` 都「未建档」，
    若按新增文件要求 ``new_file_min_bp`` 会把存量低覆盖文件（如 ``src/main.rs``）一律判红——
    它们并非本次新增。整体水位、分母缩水与 ``--check-source-completeness`` 照常生效。
    一旦基线出现 ``files`` 键（即使是空对象），逐文件准入即恢复强制。
    """
    entries = baseline_files(baseline)
    new_file_min = int(baseline.get("new_file_min_bp", NEW_FILE_MIN_BP))
    per_file_ratchet = "files" in baseline
    base_rev = _ratchet_git_base()
    renames = _load_rename_map(base_rev) if base_rev else {}
    reverse_renames = {new: old for old, new in renames.items()}
    if not per_file_ratchet:
        print(
            "逐文件棘轮：基线尚无 files 水位（bootstrap），跳过逐文件准入判定；"
            "整体水位与源码完整性照常生效（由 main 首次 --write 建档）"
        )
    failures: list[str] = []
    for path, counts in sorted(files.items()):
        measured = measured_bp(counts["hit"], counts["total"])
        missing = counts["total"] - counts["hit"]
        entry = entries.get(path)
        inherited_from: str | None = None
        if entry is None:
            inherited_from = reverse_renames.get(path)
            if inherited_from is not None:
                entry = entries.get(inherited_from)
        if entry is None:
            if not per_file_ratchet:
                continue
            if measured < new_file_min:
                failures.append(f"{path}: 新增 .rs 文件覆盖率 {_format_bp(measured)} < 准入 {_format_bp(new_file_min)}")
            continue
        if measured >= entry["bp"] or missing <= entry["missing"]:
            continue
        origin = f"（继承自 {inherited_from}）" if inherited_from else ""
        failures.append(
            f"{path}: 覆盖率 {_format_bp(measured)} < 水位 {_format_bp(entry['bp'])} 且缺失 {missing} > 水位 {entry['missing']}{origin}"
        )
    if failures:
        print(f"::error::{len(failures)} 个 .rs 文件未达逐文件棘轮水位：", file=sys.stderr)
        for message in failures:
            print(f"  - {message}", file=sys.stderr)
        return 1
    return 0


def _ratchet_git_base() -> str:
    """``RATCHET_GIT_BASE``（CI 注入的可信改名基准）；未设置或全 0 时返回空串。"""
    value = (os.environ.get("RATCHET_GIT_BASE") or "").strip()
    if not value or value == ZERO_SHA:
        return ""
    return value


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

    files = baseline_files(head)
    base_files = baseline_files(base_data)
    renames = _load_rename_map(base_rev) if base_files else {}
    file_violations = _file_monotonic_violations(files, base_files, renames, base_rev)
    if file_violations:
        print(
            f"::error::Rust 逐文件水位相对 {base_rev} 回退：" + "；".join(file_violations),
            file=sys.stderr,
        )
        return 1
    if files != base_files and not _has_new_files_update(head, base_data):
        if effective_bp(head) <= effective_bp(base_data):
            print(
                f"::error::逐文件水位相对 {base_rev} 变动，但整体水位未抬升且缺少新增 "
                "history[].kind=files_update 审计条目（必须由 --write 写入）",
                file=sys.stderr,
            )
            return 1

    if not (lower_allowed and violations):
        # 只有「由 lower 条目解释的真实回退」才豁免形态校验；抬升 + 伪造 lower 条目不放行。
        shape = _write_shape_violations(head, base_data)
        if shape:
            print(
                f"::error::Rust 覆盖率基线抬升必须由 --write 产生（对比 {base_rev}）：" + "；".join(shape),
                file=sys.stderr,
            )
            return 1

    main_tip = (args.main_tip or "").strip() or None
    if main_tip is not None:
        _verify_rev(main_tip)
        if effective_bp(head) > effective_bp(base_data) or files != base_files:
            problems = _freshness_violations(head)
            if problems:
                print("::error::Rust 覆盖率基线抬升的源码树新鲜度校验失败：" + "；".join(problems), file=sys.stderr)
                return 1
        tip_data = _load_reference(main_tip)
        # 仅在 PR 确实改动基线（head != base）时对比 tip：未改基线的 PR 合并后保留 main 版本，
        # 不可能把水位改低，无条件对比只会让滞后于主干的 PR 在 main 水位上涨后误红。
        baseline_changed = effective_bp(head) != effective_bp(base_data) or files != base_files
        if tip_data is not None and baseline_changed:
            tip_files = baseline_files(tip_data)
            if tip_files:
                tip_renames = _load_rename_map(main_tip)
                tip_violations = _file_monotonic_violations(files, tip_files, tip_renames, main_tip)
                if tip_violations:
                    print(
                        f"::error::Rust 逐文件水位低于 {main_tip}：" + "；".join(tip_violations),
                        file=sys.stderr,
                    )
                    return 1

    print(f"guard: 通过（有效水位 {_format_bp(effective_bp(head))}，{len(files)} 个 .rs 水位，对比基准 {base_rev}）")
    return 0


def _freshness_violations(head: dict[str, Any]) -> list[str]:
    """抬升基线的源码树新鲜度硬校验（Merge Queue 批处理安全）。"""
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


def _timestamp(value: str | None) -> str:
    if value:
        return value
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str:
    if not path.is_file():
        raise RatchetInputError(f"文件不存在，无法核验指纹: {path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_coverage_meta(path: Path | None) -> dict[str, str]:
    """加载 sidecar 实测工件自带的快照元数据（写回新鲜度核验的唯一依据）。"""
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
    keys = ("source_sha", "source_tree_sha", "pyproject_sha256")
    missing = [key for key in keys if not isinstance(data.get(key), str) or not data[key].strip()]
    if missing:
        raise RatchetInputError(f"{path} 缺少非空字段: {', '.join(missing)}")
    _require_sha256(data["source_tree_sha"], "meta.source_tree_sha")
    _require_sha256(data["pyproject_sha256"], "meta.pyproject_sha256")
    return {key: str(data[key]) for key in keys}


def _expected_tree_sha(explicit: str | None) -> str:
    """写回目标的源码树指纹：显式给出则校验格式，否则按 ``origin/main`` 现算。"""
    if explicit is not None:
        return _require_sha256(explicit.strip(), "--expected-tree-sha")
    return _compute_source_tree_sha(DEFAULT_TREE_REV)


def _normalize_to_v2(data: dict[str, Any]) -> dict[str, Any]:
    """把 v1 基线在内存中补成 v2 形态（写回时落盘为 v2）。"""
    data.setdefault("files", {})
    data["schema_version"] = SCHEMA_VERSION
    data.setdefault("file_step_bp", FILE_STEP_BP)
    data.setdefault("file_cap_bp", FILE_CAP_BP)
    data.setdefault("new_file_min_bp", NEW_FILE_MIN_BP)
    return data


def _migrate_files(entries: dict[str, dict[str, int]], renames: dict[str, str]) -> dict[str, dict[str, int]]:
    """按重命名映射迁键；冲突时取更严的 ``max(bp)`` / ``min(missing)``。"""
    migrated: dict[str, dict[str, int]] = {}
    for old_path, entry in entries.items():
        new_path = renames.get(old_path, old_path)
        previous = migrated.get(new_path)
        if previous is None:
            migrated[new_path] = dict(entry)
            continue
        migrated[new_path] = {
            "bp": max(previous["bp"], entry["bp"]),
            "missing": min(previous["missing"], entry["missing"]),
        }
    return migrated


def _next_file_entry(
    previous: dict[str, int] | None,
    counts: dict[str, int],
    *,
    step_bp: int,
    cap_bp: int,
    noise_margin_bp: int,
) -> dict[str, int]:
    """逐文件单向抬升：``max(prev, min(cap, 量化(实测 - 余量)))``，missing 只降不升。"""
    measured = measured_bp(counts["hit"], counts["total"])
    missing = counts["total"] - counts["hit"]
    hard_floor = int(previous["bp"]) if previous is not None else 0
    try:
        next_bp = ratchet_common.quantize_watermark_bp(
            measured,
            hard_floor,
            noise_margin_bp=noise_margin_bp,
            step_bp=step_bp,
            cap_bp=min(cap_bp, _FULL_BP - 1),
            hard_floor_bp=0,
        )
    except ratchet_common.RatchetError as exc:
        raise RatchetInputError(str(exc)) from exc
    return {
        "bp": next_bp,
        "missing": min(previous["missing"], missing) if previous is not None else missing,
    }


def run_write(args: argparse.Namespace) -> int:
    if args.lcov is None:
        raise RatchetInputError("--write 必须提供 --lcov")
    if not args.run_url or not args.run_url.strip():
        raise RatchetInputError("--write 必须提供非空 --run-url（抬升审计来源）")
    run_url = args.run_url.strip()

    # 新鲜度核验先行：元数据与目标源码树 / 当前 pyproject 不一致时安全跳过，绝不写入陈旧水位。
    # P1-1：``--expected-sha`` 只作 ``baseline_commit`` 审计锚（格式仍校验），不参与新鲜度判定。
    meta = _load_coverage_meta(args.coverage_meta)
    expected_tree = _expected_tree_sha(args.expected_tree_sha)
    pyproject_sha = _sha256_file(ROOT / "pyproject.toml")
    expected_sha = (args.expected_sha or "").strip()
    if expected_sha and _COMMIT_SHA_HEX.fullmatch(expected_sha) is None:
        raise RatchetInputError(f"--expected-sha 必须为 40 位小写十六进制，实际: {expected_sha!r}")
    stale: list[str] = []
    if meta["source_tree_sha"] != expected_tree:
        stale.append(f"工件 source_tree_sha {meta['source_tree_sha'][:12]}… != 目标 {expected_tree[:12]}…")
    if meta["pyproject_sha256"] != pyproject_sha:
        stale.append(f"工件 pyproject_sha256 {meta['pyproject_sha256'][:12]}… != 当前 {pyproject_sha[:12]}…")
    if stale:
        print("::warning::sidecar 覆盖率工件与目标源码树不一致，安全跳过写回：" + "；".join(stale))
        return 0

    (hit, total, _lf_total, _lh_total), files = parse_lcov_files(args.lcov)
    measured = measured_bp(hit, total)
    baseline = _normalize_to_v2(load_baseline(args.baseline))
    now = _timestamp(args.now)

    previous = baseline["last_observed"]
    history: list[dict[str, Any]] = [entry for entry in baseline["history"] if isinstance(entry, dict)]
    denominator_payload: dict[str, Any] | None = None
    if previous["total"] > 0 and total < previous["total"] * DENOMINATOR_SHRINK_RATIO:
        reason = (args.reason or "").strip()
        if not reason:
            raise RatchetInputError(
                f"覆盖率分母（DA 记录总数）从 {previous['total']} 缩水到 {total}（>2%），"
                "疑似删模块 / 改统计口径；确属口径调整须显式传 --reason（将记录 denominator 条目）"
            )
        denominator_payload = {
            "kind": "denominator",
            "from_total": previous["total"],
            "to_total": total,
            "reason": reason,
            "at": now,
        }
    denominator_recorded = denominator_payload is not None

    effective = effective_bp(baseline)
    candidate = max(effective, measured - baseline["noise_margin_bp"])
    raised = candidate > effective

    # 逐文件：迁键 → 抬升/建档 → 回收已删除文件。整体未抬升时也要独立写回（解耦早退）。
    existing_files = baseline_files(baseline)
    # 迁键锚必须可用（非全 0 / 合法格式 / HEAD 祖先）：全 0 占位符与 squash-rebase 后的孤儿锚
    # 会让 `git diff` 直接失败（P2-2 旧实现只判真值即调用，写回 job 以 exit 2 终止）。不可用时
    # 安全跳过迁键并告警，旧键随实测回收、新键按实测建档，不静默丢水位。
    renames: dict[str, str] = {}
    baseline_commit = baseline.get("baseline_commit")
    if baseline_commit:
        try:
            anchor = ratchet_common.usable_rename_anchor(baseline_commit)
        except ratchet_common.RatchetError as exc:
            raise RatchetInputError(f"改名锚校验失败（{baseline_commit}）: {exc}") from exc
        if anchor is None:
            print(
                f"::warning::基线 baseline_commit {str(baseline_commit)[:12]}… 不可用作改名基准"
                "（全 0 占位 / 非 HEAD 祖先或浅历史缺对象 / 非法格式），本次安全跳过逐文件迁键"
            )
        else:
            try:
                renames = _to_sidecar_renames(ratchet_common.detect_git_renames(anchor))
            except ratchet_common.RatchetError as exc:
                raise RatchetInputError(f"重命名检测失败（{anchor}）: {exc}") from exc
    migrated = _migrate_files(existing_files, renames)
    step_bp = int(baseline.get("file_step_bp", FILE_STEP_BP))
    cap_bp = int(baseline.get("file_cap_bp", FILE_CAP_BP))
    updated_files: dict[str, dict[str, int]] = {}
    raised_paths: list[str] = []
    added_paths: list[str] = []
    for path, counts in sorted(files.items()):
        previous_entry = migrated.get(path)
        entry = _next_file_entry(
            previous_entry,
            counts,
            step_bp=step_bp,
            cap_bp=cap_bp,
            noise_margin_bp=FILE_NOISE_MARGIN_BP,
        )
        updated_files[path] = entry
        if previous_entry is None:
            added_paths.append(path)
        elif entry["bp"] > previous_entry["bp"] or entry["missing"] < previous_entry["missing"]:
            raised_paths.append(path)
    retired_paths = sorted(set(migrated) - set(files))
    # 审计统计看「迁移前存在旧键 + 迁移后存在新键」：migrated 已只剩新键，不能用它筛旧键。
    renamed_paths = sorted(
        f"{old}->{new}" for old, new in renames.items() if old in existing_files and new in updated_files
    )
    files_changed = updated_files != existing_files

    if not raised and not denominator_recorded and not files_changed:
        print(
            f"write: 无需抬升（实测 {_format_bp(measured)}，余量 {baseline['noise_margin_bp']}bp，"
            f"有效水位 {_format_bp(effective)}；{len(updated_files)} 个 .rs 水位均已饱和）"
        )
        return 0

    if raised:
        baseline["min_line_bp"] = candidate
        baseline["watermark_bp"] = candidate
        entry_payload: dict[str, Any] = {
            "kind": "raise",
            "from_bp": effective,
            "to_bp": candidate,
            "measured_bp": measured,
            "at": now,
        }
        reason = (args.reason or "").strip()
        if reason:
            entry_payload["reason"] = reason
        history.append(entry_payload)
    elif files_changed:
        history.append(
            {
                "kind": "files_update",
                "files_raised": len(raised_paths),
                "files_added": len(added_paths),
                "files_retired": len(retired_paths),
                "files_renamed": len(renamed_paths),
                "files_total": len(updated_files),
                "at": now,
            }
        )
    if denominator_payload is not None:
        history.append(denominator_payload)
    baseline["files"] = updated_files
    baseline["baseline_commit"] = ratchet_common.usable_commit_anchor(expected_sha, meta["source_sha"]) or baseline.get(
        "baseline_commit"
    )
    baseline["source_tree_sha"] = expected_tree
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
    try:
        ratchet_common.atomic_write_text(args.baseline, json.dumps(baseline, indent=2, ensure_ascii=False) + "\n")
    except ratchet_common.RatchetError as exc:
        raise RatchetInputError(f"写回基线失败: {exc}") from exc
    if raised:
        print(
            f"write: Rust 覆盖率水位 {_format_bp(effective)} -> {_format_bp(candidate)}"
            f"（实测 {_format_bp(measured)}，DA 分母 {total}，{len(updated_files)} 个 .rs 水位）"
        )
    else:
        print(
            f"write: 仅更新逐文件水位与实测来源（整体保持 {_format_bp(effective)}）："
            f"抬升 {len(raised_paths)} / 新增 {len(added_paths)} / 回收 {len(retired_paths)} / 改名 {len(renamed_paths)}"
        )
    for path in raised_paths:
        print(f"  ~ {path}: {updated_files[path]['bp']}bp/{updated_files[path]['missing']}")
    for path in added_paths:
        print(f"  + {path}: {updated_files[path]['bp']}bp/{updated_files[path]['missing']}")
    for path in retired_paths:
        print(f"  - {path}（已从 lcov 消失，回收条目）")
    for pair in renamed_paths:
        print(f"  > {pair}（改名继承）")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Rust sidecar 行覆盖率单向棘轮门禁（整数基点 + 逐文件水位）")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--print-threshold", dest="print_threshold", action="store_true", help="打印有效水位百分数")
    mode.add_argument("--check", action="store_true", help="用 lcov 的 DA 记录校验实测是否达门槛")
    mode.add_argument("--guard", action="store_true", help="静态校验基线 schema 与跨版本单调性")
    mode.add_argument("--write", action="store_true", help="按实测值抬升基线")
    parser.add_argument("--baseline", type=Path, default=ROOT / BASELINE_NAME, help="基线文件路径（HEAD 侧）")
    parser.add_argument("--lcov", type=Path, default=None, help="cargo llvm-cov 生成的 lcov.info 路径")
    parser.add_argument("--base", default=None, help="对比基准 rev（PR: merge-base / origin/main）")
    parser.add_argument("--main-tip", dest="main_tip", default=None, help="远端 main tip（D6 双基准）")
    parser.add_argument(
        "--check-source-completeness",
        dest="source_completeness",
        action="store_true",
        help="--check 额外核验 src/ 下全部非空 .rs 都出现在 lcov（防截断）",
    )
    parser.add_argument(
        "--coverage-meta",
        type=Path,
        default=None,
        help="sidecar 实测快照元数据（--write 必填：source_sha / source_tree_sha / pyproject_sha256）",
    )
    parser.add_argument(
        "--expected-tree-sha",
        dest="expected_tree_sha",
        default=None,
        help=f"写回目标的 Rust 源码树指纹（缺省按 {DEFAULT_TREE_REV} 现算）",
    )
    parser.add_argument(
        "--expected-sha",
        dest="expected_sha",
        default=None,
        help="写入 baseline_commit 的提交锚（不参与新鲜度判定）",
    )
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
            return run_check(args.lcov, args.baseline, source_completeness=args.source_completeness)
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
