"""质量棘轮公共底座（纯标准库，零第三方依赖）。

Python 逐文件覆盖率、Rust sidecar 逐文件覆盖率、静态指标（业务红线 / 弱断言 / i18n 死键）
三族棘轮脚本共用本模块，避免三份复制粘贴各自演化出不同口径：

- git 只读封装：``run_git`` / ``verify_rev`` / ``file_text_in_rev``。``file_text_in_rev`` 用
  ``git ls-tree`` 判定「该版本无此路径」，而非把 ``cat-file`` 的任意失败都当成 bootstrap，
  避免对象缺失（浅历史 / 损坏仓库）被误判成「首次引入」的 fail-open；
- 重命名映射：``detect_git_renames``（``git diff -M50% --diff-filter=R``）。水位键随
  ``git mv`` 迁移，改名文件不会被二次判新；``cached=True`` 比较到 index，本地未提交的
  staged 改名同样被继承；
- 子树指纹：``compute_source_tree_sha``（``git ls-tree -r`` 后对 ``(mode, oid, path)`` 取
  SHA-256）。自动写回 PR 与合并前守卫都用它做新鲜度硬校验：只有「实测时的源码树」与
  「即将写入的源码树」完全一致才允许写盘 / 放行，纯文档 PR 不改变指纹，不会让自动 PR 无故停滞；
- 原子写：``atomic_write_text``（同目录临时文件 + ``os.replace``），半写文件不会被门禁读到；
- 稀疏水位纯函数：``quantize_watermark_bp`` / ``watermark_satisfied``，统一「50bp 分档单向抬升 +
  OR 容忍（实测 bp 不低于水位，或 missing 不多于水位）」口径，Python 与 Rust 两侧同源。

CLI::

    python scripts/ratchet_common.py --print-tree-sha <rev> --domain python|rust
"""

import argparse
import hashlib
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from fnmatch import fnmatch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 重命名判定阈值（与 CI 中 `git diff -M50%` 保持同一口径）
RENAME_SIMILARITY = "50%"
DOMAINS = ("python", "rust")

# 指纹输入路径必须 ⊆ 对应 workflow 的触发路径：Python 域覆盖覆盖率采集范围、全部棘轮脚本与
# 主流水线定义；Rust 域覆盖 sidecar 子树与其脚本/流水线。路径在该版本不存在时 git 自然忽略。
PYTHON_DOMAIN_PATHS: tuple[str, ...] = (
    "core",
    "data",
    "services",
    "strategies",
    "utils",
    "ui",
    "app",
    "config.py",
    "main.py",
    "tests",
    "alembic",
    "locales",
    "assets",
    "sidecars/qtrading-pg-sidecar",
    "pyproject.toml",
    "requirements.txt",
    "requirements-dev.txt",
    "requirements-optional.txt",
    "scripts/check_coverage_ratchet.py",
    "scripts/check_per_file_coverage.py",
    "scripts/ratchet_common.py",
    "scripts/check_redlines.py",
    "scripts/prototype_business_redlines.py",
    "scripts/check_type_ignore_reason.py",
    "scripts/scan_weak_assertions.py",
    ".github/workflows/ci_cd.yml",
)
RUST_DOMAIN_PATHS: tuple[str, ...] = (
    "sidecars/qtrading-pg-sidecar",
    "scripts/check_rust_coverage_ratchet.py",
    "scripts/ratchet_common.py",
    ".github/workflows/sidecar.yml",
)
DOMAIN_PATHS: dict[str, tuple[str, ...]] = {
    "python": PYTHON_DOMAIN_PATHS,
    "rust": RUST_DOMAIN_PATHS,
}
# 纯文档改动不得改变指纹（否则合并任意 *.md 就让自动抬升 PR 失效并停滞）
DOMAIN_EXCLUDES: dict[str, tuple[str, ...]] = {
    "python": ("*.md", "tests/docs/"),
    "rust": ("*.md",),
}


class RatchetError(RuntimeError):
    """棘轮公共底座输入/环境非法（fail-closed：不得静默降级为 bootstrap）。"""


def run_git(*args: str) -> subprocess.CompletedProcess[str]:
    """在仓库根执行只读 git 命令（不抛 CalledProcessError，由调用方按返回码判定）。"""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise RatchetError(f"git 不可用: {exc}") from exc


def verify_rev(rev: str) -> None:
    """校验 rev 可解析为 commit；不可解析即 fail-closed（调用方以 exit 2 结束）。"""
    if not rev or not rev.strip():
        raise RatchetError("git rev 不能为空")
    result = run_git("rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    if result.returncode != 0:
        raise RatchetError(f"git rev 不可解析: {rev!r}")


def file_text_in_rev(rev: str, relative_path: str) -> str | None:
    """返回 ``rev:relative_path`` 的文本；该版本无此路径时返回 None。"""
    listing = run_git("ls-tree", "--name-only", rev, "--", relative_path)
    if listing.returncode != 0:
        raise RatchetError(f"读取 {rev} 的目录树失败: {listing.stderr.strip()}")
    if not listing.stdout.strip():
        return None
    content = run_git("show", f"{rev}:{relative_path}")
    if content.returncode != 0:
        raise RatchetError(f"读取 {rev}:{relative_path} 失败: {content.stderr.strip()}")
    return content.stdout


def detect_git_renames(rev: str, *, cached: bool = False) -> dict[str, str]:
    """返回 ``rev`` 到工作区（``cached=True`` 时为 index）的重命名映射 ``old → new``。

    只看 ``--diff-filter=R``（新增 / 删除不参与继承）；``-M50%`` 与 CI 口径一致。
    """
    args = ["diff", f"--find-renames={RENAME_SIMILARITY}", "--diff-filter=R", "--name-status", "-z"]
    if cached:
        args.append("--cached")
    args.append(rev)
    result = run_git(*args)
    if result.returncode != 0:
        raise RatchetError(f"git diff 重命名检测失败（{rev}）: {result.stderr.strip()}")
    tokens = result.stdout.split("\0")
    renames: dict[str, str] = {}
    index = 0
    while index < len(tokens):
        status = tokens[index]
        if not status:
            index += 1
            continue
        if not status.startswith("R"):
            # 非重命名条目（A/M/D/T）只占 status + 单路径两个 token
            index += 2
            continue
        old_path, new_path = tokens[index + 1], tokens[index + 2]
        renames[old_path] = new_path
        index += 3
    return renames


def _is_excluded(path: str, patterns: Sequence[str]) -> bool:
    for pattern in patterns:
        if pattern.endswith("/"):
            if path.startswith(pattern):
                return True
        elif fnmatch(path, pattern):
            return True
    return False


def compute_source_tree_sha(rev: str, domain: str) -> str:
    """计算 ``rev`` 下指定域的源码树指纹（对 ``(mode, oid, path)`` 排序后取 SHA-256）。

    指纹只反映文件内容与路径：纯文档改动（``*.md`` / ``tests/docs/``）不改变指纹，
    因此不会让基于该指纹的自动写回 / 守卫无故失效。
    """
    paths = DOMAIN_PATHS.get(domain)
    if paths is None:
        raise RatchetError(f"未知指纹域: {domain!r}（可选 {', '.join(DOMAINS)}）")
    verify_rev(rev)
    raw = run_git("ls-tree", "-r", "-z", rev, "--", *paths)
    if raw.returncode != 0:
        raise RatchetError(f"读取 {rev} 的源码树失败: {raw.stderr.strip()}")
    excludes = DOMAIN_EXCLUDES[domain]
    entries: list[tuple[str, str, str]] = []
    for record in raw.stdout.split("\0"):
        if not record:
            continue
        meta, _, path = record.partition("\t")
        fields = meta.split()
        if len(fields) != 3 or not path:
            raise RatchetError(f"git ls-tree 记录格式非法: {record!r}")
        mode, oid = fields[0], fields[2]
        if _is_excluded(path, excludes):
            continue
        entries.append((mode, oid, path))
    digest = hashlib.sha256()
    for mode, oid, path in sorted(entries, key=lambda item: item[2]):
        digest.update(f"{mode} {oid} {path}\n".encode())
    return digest.hexdigest()


def atomic_write_text(path: Path, text: str) -> None:
    """原子替换写回（同目录临时文件 + ``os.replace``），失败时清理临时文件。"""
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


def quantize_watermark_bp(
    measured_bp: int,
    prev_bp: int,
    *,
    noise_margin_bp: int,
    step_bp: int,
    cap_bp: int,
    hard_floor_bp: int,
) -> int:
    """逐文件高水位抬升公式：``max(prev, min(cap, max(hard_floor, 量化(实测 - 余量))))``。

    - 量化到 ``step_bp`` 整档并扣 ``noise_margin_bp`` 余量，避免小抖动逐次抬升；
    - 已有水位不因跨目录重命名或分母变化而降（``max(prev, ...)``）；
    - 抬升不超过风险分层封顶 ``cap_bp``，也不低于硬底线 ``hard_floor_bp``。
    """
    if step_bp <= 0:
        raise RatchetError(f"step_bp 必须为正整数，实际: {step_bp!r}")
    quantized = ((measured_bp - noise_margin_bp) // step_bp) * step_bp
    return max(prev_bp, min(cap_bp, max(hard_floor_bp, quantized)))


def watermark_satisfied(measured_bp: int, measured_missing: int, entry: Mapping[str, object] | None) -> bool:
    """高水位判定（OR 容忍）：``measured_bp >= bp`` 或 ``measured_missing <= missing``。

    ``entry`` 为 None 表示该文件无水位条目（只看硬阈值）。OR 的诚实边界：删除已覆盖代码
    导致分母缩小但未新增缺失行时由 missing 分支放行；新增未测代码使 missing 增加且实测
    跌破水位时才阻断。
    """
    if entry is None:
        return True
    return measured_bp >= int(entry["bp"]) or measured_missing <= int(entry["missing"])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="质量棘轮公共底座（git 读取 / 子树指纹 / 稀疏水位纯函数）")
    parser.add_argument(
        "--print-tree-sha",
        dest="print_tree_sha",
        metavar="REV",
        default=None,
        help="打印指定 rev 的源码树指纹（配合 --domain）",
    )
    parser.add_argument("--domain", choices=DOMAINS, default="python", help="指纹域（默认 python）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.print_tree_sha:
        print("ERROR: 未指定动作（可用 --print-tree-sha <rev> --domain python|rust）")
        return 2
    try:
        print(compute_source_tree_sha(args.print_tree_sha, args.domain))
    except RatchetError as exc:
        print(f"::error::ratchet_common: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
