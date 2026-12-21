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
import ast
import hashlib
import json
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

# 提交锚（``baseline_commit``）与新鲜度指纹是两件事：指纹决定「能不能写」，
# 提交锚只记录「这份实测由哪个提交产出」（P1-1：用 commit 锚做新鲜度门会把
# 纯文档 PR 合并后的合法写回全部误跳过，并造成整体/逐文件双基线分裂）。
COMMIT_SHA_LENGTH = 40
_ZERO_COMMIT_SHA = "0" * COMMIT_SHA_LENGTH
_HEX_DIGITS = frozenset("0123456789abcdef")


def usable_commit_anchor(*candidates: object) -> str | None:
    """返回首个可用作 ``baseline_commit`` 的提交锚（40 位小写十六进制且非全 0）。

    按优先级依次尝试：显式 ``--expected-sha`` → 快照/工件自带的 ``source_sha``（真实产生
    实测数据的提交）→ 调用方回退值。全 0（``git rev-parse`` 失败的哨兵）与非法格式一律视为
    不可用，避免把「未知提交」固化成审计锚。
    """
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        value = candidate.strip()
        if len(value) != COMMIT_SHA_LENGTH or value == _ZERO_COMMIT_SHA:
            continue
        if _HEX_DIGITS.issuperset(value):
            return value
    return None


def usable_rename_anchor(commit: object) -> str | None:
    """返回可用作改名基准的 ``baseline_commit``：合法 HEX、非全 0、且是 ``HEAD`` 祖先。

    锚点是「上次写回时的提交」，只有同时满足这两条才能直接交给 ``git diff``：

    - 全 0 是 ``git rev-parse`` 失败的哨兵，``git diff 000…0`` 直接 exit 2 终止写回 job；
    - squash / rebase 后的锚点是孤儿提交（不在 ``HEAD`` 祖先链上），浅克隆里锚点对象也可能
      缺失，跨谱系 diff 会失败或产出伪映射。

    格式与「非全 0」口径与 ``usable_commit_anchor`` 一致（40 位小写十六进制），另允许 Rust
    侧历史沿用过的 64 位形态。不可用时调用方必须回退到自己的可信基准 rev 并告警——历史重写
    不能让写回 / 判定死锁（见 P1-1 / P2-2）。
    """
    if not isinstance(commit, str):
        return None
    value = commit.strip()
    if len(value) not in (COMMIT_SHA_LENGTH, COMMIT_SHA_LENGTH + 24) or not _HEX_DIGITS.issuperset(value):
        return None
    if not value.strip("0"):
        return None
    if run_git("merge-base", "--is-ancestor", value, "HEAD").returncode != 0:
        return None
    return value


# ===== i18n 死键（UIX-16 / S3-4）：扫描口径 + 动态键白名单（测试与 CI 共用） =====

I18N_BASELINE_DEFAULT = "tests/i18n_dead_keys_baseline.json"
I18N_LOCALE_DIR = "locales"
I18N_SOURCE_LOCALE = "zh_CN"
I18N_SNAPSHOT_METRIC = "i18n_dead_keys"
I18N_SCAN_DIRS: tuple[str, ...] = ("ui", "core", "data", "services", "strategies", "utils", "app", "tests")
I18N_DYNAMIC_PREFIXES: tuple[str, ...] = ("col_", "tab_", "strategy_", "err_")

I18N_DYNAMIC_KEY_ALLOWLIST: frozenset[str] = frozenset(
    {
        # data/data_processor.py: report_step(1..6) → I18n.get(f"init_step_{step_num}")
        "init_step_1",
        "init_step_2",
        "init_step_3",
        "init_step_4",
        "init_step_5",
        "init_step_6",
        # ui/views/settings_tabs/tier_api_panel.py + ui/components/config_panels/tushare_config_panel.py:
        # TUSHARE_POINT_TIERS → I18n.get(f"sys_tier_{tier}_label")
        "sys_tier_points_120_label",
        "sys_tier_points_2000_label",
        "sys_tier_points_5000_label",
        "sys_tier_points_10000_label",
        "sys_tier_points_15000_label",
        # services/ai_service/news_classifier.py: I18n.get(f"news_l1_{l1_code}", l1_code)
        # 枚举源 utils/config_models.py NEWS_CATEGORY_MAP 全集 5 L1
        "news_l1_finance",
        "news_l1_industry",
        "news_l1_macro_economy",
        "news_l1_geopolitics",
        "news_l1_other",
        # services/ai_service/news_classifier.py: I18n.get(f"news_l2_{l2_code}", l2_code)
        # 枚举源 NEWS_CATEGORY_MAP 全集 17 L2
        "news_l2_a_stock",
        "news_l2_hk_us",
        "news_l2_intl_macro",
        "news_l2_fiscal_policy",
        "news_l2_futures",
        "news_l2_forex",
        "news_l2_consumer",
        "news_l2_energy",
        "news_l2_energy_sector",
        "news_l2_financial_sector",
        "news_l2_entertainment",
        "news_l2_livelihood",
        "news_l2_conflict",
        "news_l2_precious_metals",
        "news_l2_macro_policy",
        "news_l2_macro_data",
        "news_l2_tech",
        # ui/components/config_panels/llm_config_panel.py: I18n.get(f"llm_provider_{provider_id}")
        # 枚举源同文件 provider_id 硬编码清单（deepseek..minimax / openai..mistral）
        "llm_provider_openai",
        "llm_provider_anthropic",
        "llm_provider_azure",
        "llm_provider_google",
        "llm_provider_mistral",
        "llm_provider_qwen",
        "llm_provider_moonshot",
        "llm_provider_minimax",
        "llm_provider_deepseek",
        "llm_provider_zhipu",
        "llm_provider_custom",
        # ui/viewmodels/llm_config_panel_view_model.py: llm_switch_provider_hint 的
        # provider_key → I18n.get(f"llm_provider_{provider_id}")，枚举源 LLM_PROVIDERS 全集（含 custom）
        # ui/views/settings_tabs/data_source_tab.py: I18n.get(f"quality_tier_{result.quality_tier}")
        # 枚举源 quality_tier 取值域 0-3
        "quality_tier_0",
        "quality_tier_1",
        "quality_tier_2",
        "quality_tier_3",
        # ui/views/decision_center_panel.py: I18n.get(f"agent_decision_consent_state_{state}")
        # 枚举源 DataConsentState 取值域（pending/approved/revoked/expired）；
        # unknown 为静态引用（同文件 _consent_state_label 回退分支），不登记在此
        "agent_decision_consent_state_pending",
        "agent_decision_consent_state_approved",
        "agent_decision_consent_state_revoked",
        "agent_decision_consent_state_expired",
    }
)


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


def collect_unreferenced_i18n_keys(root: Path | None = None) -> tuple[set[str], set[str]]:
    """扫描 locale 与源码，返回 ``(zh_CN 键集合, 未被引用且不在动态白名单的死键集合)``。

    与 ``tests/unit/test_i18n_keys_completeness.py`` 同一口径（AST 字符串常量扫描 +
    ``col_``/``tab_``/``strategy_``/``err_`` 动态前缀豁免 + 精确动态键白名单），
    测试与常驻 ``--i18n-guard`` 共用，避免两份实现漂移。
    """
    target_root = root if root is not None else ROOT
    locale_path = target_root / I18N_LOCALE_DIR / I18N_SOURCE_LOCALE / "strings.json"
    try:
        zh_keys = set(json.loads(locale_path.read_text(encoding="utf-8")).keys())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RatchetError(f"读取 {locale_path} 失败: {type(exc).__name__}") from exc
    used: set[str] = set()
    for dir_name in I18N_SCAN_DIRS:
        target = target_root / dir_name
        if not target.exists():
            continue
        for py_file in target.rglob("*.py"):
            try:
                tree = ast.parse(py_file.read_text(encoding="utf-8", errors="ignore"), filename=str(py_file))
            except (SyntaxError, OSError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    used.add(node.value)
    unreferenced = {key for key in zh_keys - used if not key.startswith(I18N_DYNAMIC_PREFIXES)}
    return zh_keys, unreferenced - I18N_DYNAMIC_KEY_ALLOWLIST


def load_i18n_baseline(path: Path) -> tuple[set[str], int]:
    """读取死键 baseline 并校验 ``count == len(keys)``（fail-closed）。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RatchetError(f"i18n 死键 baseline 不可读（{path}）: {type(exc).__name__}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
        raise RatchetError(f"{path} 缺少 keys 数组")
    keys = data["keys"]
    if any(not isinstance(key, str) for key in keys):
        raise RatchetError(f"{path} 的 keys 必须全部为字符串")
    count = data.get("count", len(keys))
    if type(count) is not int or count != len(keys):
        raise RatchetError(f"{path} 的 count({count!r}) 与 keys 数量({len(keys)}) 不一致")
    return set(keys), count


def i18n_growth_violations(previous: set[str], current: set[str]) -> list[str]:
    """死键只减不增：返回新增键（当前有、基准无）的违规描述列表。"""
    added = sorted(current - previous)
    if not added:
        return []
    return [f"新增死键 {len(added)} 个（只减不增）：{added[:10]}{' …' if len(added) > 10 else ''}"]


def _i18n_doc_at(rev: str) -> tuple[set[str], int] | None:
    text = file_text_in_rev(rev, I18N_BASELINE_DEFAULT)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RatchetError(f"{rev}:{I18N_BASELINE_DEFAULT} 不是合法 JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
        raise RatchetError(f"{rev}:{I18N_BASELINE_DEFAULT} 缺少 keys 数组")
    keys = {key for key in data["keys"] if isinstance(key, str)}
    count = data.get("count", len(keys))
    if type(count) is not int:
        raise RatchetError(f"{rev}:{I18N_BASELINE_DEFAULT} 的 count 必须是整数")
    return keys, count


def _print_violations(prefix: str, violations: list[str]) -> int:
    print(f"::error::{prefix}（{len(violations)} 项）：", file=sys.stderr)
    for message in violations:
        print(f"  - {message}", file=sys.stderr)
    return 1


def _dump_i18n_snapshot(path: Path, keys: set[str], source_sha: str | None) -> None:
    """落盘 i18n 死键静态快照（metric=i18n_dead_keys，供写回 job 零重扫收缩）。"""
    try:
        tree_sha = compute_source_tree_sha("HEAD", "python")
    except RatchetError as exc:
        raise RatchetError(f"计算 HEAD 源码树指纹失败: {exc}") from exc
    sha = (source_sha or "").strip()
    if not sha:
        result = run_git("rev-parse", "HEAD")
        sha = result.stdout.strip() if result.returncode == 0 else "0" * 40
    pyproject = ROOT / "pyproject.toml"
    document = {
        "schema_version": 1,
        "metric": I18N_SNAPSHOT_METRIC,
        "source_sha": sha,
        "source_tree_sha": tree_sha,
        "pyproject_sha256": hashlib.sha256(pyproject.read_bytes()).hexdigest() if pyproject.is_file() else "",
        "data": {"keys": sorted(keys)},
    }
    atomic_write_text(path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    print(f"静态快照已写入 {path}（metric={I18N_SNAPSHOT_METRIC}，{len(keys)} 个死键）")


def run_i18n_check(baseline: Path, *, dump_snapshot: Path | None = None, source_sha: str | None = None) -> int:
    """实时实测：不得出现 baseline 外的新死键，总数只减不增。"""
    _, unreferenced = collect_unreferenced_i18n_keys()
    baseline_keys, baseline_count = load_i18n_baseline(baseline)
    violations: list[str] = []
    new_keys = sorted(unreferenced - baseline_keys)
    if new_keys:
        violations.append(f"新增未引用键（不在 baseline）：{new_keys[:20]}")
    if len(unreferenced) > baseline_count:
        violations.append(f"死键总数 {len(unreferenced)} > baseline {baseline_count}（只减不增）")
    vanished = sorted(baseline_keys - unreferenced)
    if vanished:
        print(
            f"::warning::baseline 有 {len(vanished)} 个死键已被重新引用或删除，可运行 --i18n-shrink 自动收缩",
            file=sys.stderr,
        )
    if violations:
        return _print_violations("i18n 死键门禁未通过", violations)
    if dump_snapshot is not None:
        _dump_i18n_snapshot(dump_snapshot, unreferenced, source_sha)
    print(f"i18n: 通过（{len(unreferenced)} 个死键 / baseline {baseline_count}）")
    return 0


def run_i18n_guard(baseline: Path, base: str | None, main_tip: str | None) -> int:
    """跨版本守卫：当前 baseline 相对 ``base`` / ``main_tip`` 只减不增。"""
    current_keys, current_count = load_i18n_baseline(baseline)
    if not base:
        print(f"guard(i18n): schema 通过（{current_count} 条；未指定 --base，仅做静态自洽校验）")
        return 0
    if base == "0" * 40:
        print("guard(i18n): bootstrap（--base 为全 0 SHA）")
        return 0
    verify_rev(base)
    base_doc = _i18n_doc_at(base)
    if base_doc is None:
        print(f"guard(i18n): bootstrap（{base} 无 {I18N_BASELINE_DEFAULT}）")
        return 0
    violations = i18n_growth_violations(base_doc[0], current_keys)
    if current_count > base_doc[1]:
        violations.append(f"死键总数 {current_count} > {base} 的 {base_doc[1]}（只减不增）")
    if main_tip:
        verify_rev(main_tip)
        tip_doc = _i18n_doc_at(main_tip)
        # 仅在 PR 确实改动死键集合/计数时对比 tip（D6）：未改基线的 PR 合并后保留 main 版本，
        # 不可能把已清理的死键带回，无条件对比只会让陈旧分支在 main 收缩后 100% 误红。
        if tip_doc is not None and (current_keys != base_doc[0] or current_count != base_doc[1]):
            stale = sorted((current_keys & base_doc[0]) - tip_doc[0])
            if stale:
                violations.append(
                    f"相对 --main-tip 残留 {len(stale)} 个 main 已清理的死键（分支落后，请 rebase 后 --i18n-shrink）"
                )
    if violations:
        return _print_violations(f"i18n 死键基线相对 {base} 校验失败", violations)
    print(f"guard(i18n): 通过（{current_count} 条，对比 {base}，只减不增）")
    return 0


def run_i18n_shrink(
    baseline: Path,
    *,
    snapshot: Path | None,
    expected_sha: str | None,
    expected_tree_sha: str | None,
) -> int:
    """按实测（或静态快照）收缩 baseline：仅保留仍未被引用的键。

    写回幂等（P0-3）：只有键集合真实收缩时才写盘并同步 ``baseline_commit``；
    ``baseline_commit`` 单独变化不构成写盘理由（否则每次 push ``main`` 都改一行
    ``baseline_commit``，触发 ``chore/test-baselines-shrink`` 自动 PR 死循环）。

    新鲜度（P1-1）：唯一依据是 ``source_tree_sha == --expected-tree-sha``——纯文档 PR 合入
    不改变源码树指纹，合法写回不会被误跳过；``--expected-sha`` 不参与新鲜度判定，只作为
    ``baseline_commit`` 的显式覆盖，缺省取快照自带的 ``source_sha``（真实实测提交）。
    """
    baseline_keys, _ = load_i18n_baseline(baseline)
    live_keys: set[str]
    snapshot_source_sha: object = None
    if snapshot is not None:
        try:
            payload = json.loads(snapshot.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RatchetError(f"静态快照不可读（{snapshot}）: {type(exc).__name__}") from exc
        if not isinstance(payload, dict) or payload.get("metric") != I18N_SNAPSHOT_METRIC:
            raise RatchetError(f"{snapshot} 不是 {I18N_SNAPSHOT_METRIC} 快照")
        snapshot_source_sha = payload.get("source_sha")
        stale: list[str] = []
        if expected_tree_sha and payload.get("source_tree_sha") != expected_tree_sha:
            stale.append("source_tree_sha 与 --expected-tree-sha 不一致")
        if stale:
            print("::warning::i18n 静态快照与目标源码树不一致，安全跳过收缩：" + "；".join(stale))
            return 0
        data = payload.get("data")
        keys = data.get("keys") if isinstance(data, dict) else None
        if not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
            raise RatchetError(f"{snapshot} 缺少 data.keys 字符串数组")
        live_keys = set(keys)
    else:
        _, live_keys = collect_unreferenced_i18n_keys()
    violations = i18n_growth_violations(baseline_keys, live_keys)
    if violations:
        return _print_violations("i18n 死键基线出现新增，拒绝收缩", violations)
    kept = sorted(baseline_keys & live_keys)
    try:
        raw = json.loads(baseline.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RatchetError(f"i18n 死键 baseline 不可读（{baseline}）: {type(exc).__name__}") from exc
    previous_commit = raw.get("baseline_commit") if isinstance(raw, dict) else None
    # 锚点优先级：显式 --expected-sha（人工覆盖）→ 快照 source_sha（真实实测提交）→ 既有锚。
    target_commit = usable_commit_anchor(expected_sha, snapshot_source_sha, previous_commit)
    if kept == sorted(baseline_keys):
        print("i18n 死键基线无实质变化，不写盘")
        return 0
    document = dict(raw) if isinstance(raw, dict) else {}
    document["count"] = len(kept)
    document["keys"] = kept
    if target_commit:
        document["baseline_commit"] = target_commit
    atomic_write_text(baseline, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    print(f"✓ i18n 死键基线已收缩：{len(baseline_keys)} → {len(kept)} 条（{baseline}）")
    return 0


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

    parser.add_argument(
        "--i18n-check",
        action="store_true",
        help="实时实测 i18n 死键（不得出现 baseline 外新死键，总数只减不增）",
    )
    parser.add_argument("--i18n-guard", action="store_true", help="i18n 死键基线跨版本守卫（只减不增）")
    parser.add_argument("--i18n-shrink", action="store_true", help="按实测/静态快照收缩 i18n 死键基线")
    parser.add_argument("--baseline", default=I18N_BASELINE_DEFAULT, help="i18n 死键 baseline 路径")
    parser.add_argument("--base", default=None, help="--i18n-guard 的对比基准 rev")
    parser.add_argument("--main-tip", default=None, help="--i18n-guard 的远端 main tip")
    parser.add_argument("--snapshot", default=None, help="--i18n-shrink 消费的静态快照路径")
    parser.add_argument("--expected-sha", default=None, help="写入 baseline_commit 的提交锚（不参与新鲜度判定）")
    parser.add_argument("--expected-tree-sha", default=None, help="快照/收缩目标源码树指纹")
    parser.add_argument("--dump-snapshot", default=None, help="--i18n-check 通过后落盘静态快照路径")
    parser.add_argument("--source-sha", default=None, help="快照的实测提交 SHA（默认 HEAD）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.i18n_check:
            return run_i18n_check(
                Path(args.baseline),
                dump_snapshot=Path(args.dump_snapshot) if args.dump_snapshot else None,
                source_sha=args.source_sha,
            )
        if args.i18n_guard:
            return run_i18n_guard(Path(args.baseline), args.base, args.main_tip)
        if args.i18n_shrink:
            return run_i18n_shrink(
                Path(args.baseline),
                snapshot=Path(args.snapshot) if args.snapshot else None,
                expected_sha=args.expected_sha,
                expected_tree_sha=args.expected_tree_sha,
            )
        if not args.print_tree_sha:
            print(
                "ERROR: 未指定动作（可用 --print-tree-sha / --i18n-check / --i18n-guard / --i18n-shrink）",
                file=sys.stderr,
            )
            return 2
        print(compute_source_tree_sha(args.print_tree_sha, args.domain))
    except RatchetError as exc:
        print(f"::error::ratchet_common: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
