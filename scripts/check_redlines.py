"""红线自动化检查脚本（R4/R12/R13/R14/R15/R16 + UI 裸 ft.Colors 拦截 + Tushare token 日志脱敏）。

依据 CLAUDE.md §3.1 红线表，对项目代码进行静态分析：
- R4  SQL 注入：扫描 data/services/strategies/app 与 tests/ 目录下 asyncpg 原生查询中的 %s 占位符
  （必须用 $1, $2, ...）；补充检测"SQL 开头字面量 + %s"（绕过 1，ERROR + # noqa: R4）与 f-string
  SQL 模板（绕过 2，WARNING）；DAT-08 起新增 `text(f"...")`/`sa.text(f"...")` 形态（ERROR + # noqa: R4，
  参数化替代：`sa.text("... :v ...")` + dict 绑定）
- R12 数据表未注册：对比 models.py 的 __tablename__ 与 data_dictionary.py 的 TABLE_DEFINITIONS
- R13 DAO 未注册：对比 daos/ 下的 DAO 类与 CacheManager.__init__ 实例化清单
- R14 策略未注册：扫描继承 BaseStrategy/PolarsBaseStrategy 的类是否使用 @register_strategy
- R15 单例未注册：扫描带 _instance/__new__ 的单例类是否使用 @register_singleton
- R16 UI 阻塞主循环（部分守护）：扫描 ViewModel __init__ 中构造已注册单例（B11 类重型初始化风险）；
  事件处理器内同步 IO 仍为人工评审
- R_no_bare_ft_colors_in_ui: 扫描 UI 层裸 ft.Colors.<COLOR> 引用 (必须替换为 AppColors token)
- R_tushare_token_log: 扫描 tushare_client.py 中 logger 调用是否直接打印 self.token / token 明文 (R9 红线)
- R_lazy_import_whitelist: 扫描函数体内禁止方向的跨层 import 是否带 # lazy-import: <原因> 注释（review01-A2-2）
- R20 单位核对：扫描 strategies/ 下已知金额/数量列的裸数值比较
- R24 时点正确性：扫描 strategies/ 下「当前快照」维度（无生效日期的行业/指数/股票池维度表、
  ORM 类、派生列键）的使用，提示人工确认取数时点（正本见 docs/patterns/backtest-correctness.md）
- R21 缺失值伪装：扫描 services/strategies 下业务语义字段被填充 0 / 50
  （复用 scripts/prototype_business_redlines.py 的 MissingMaskingVisitor，单一实现避免双实现漂移）

R20 / R21 / R24 / R4_sql 为「存量指纹冻结 + 新增即阻断」（M5-1，抢在 ruleset-changelog 的
2026-12-31 升级期限前落地）：存量命中登记在仓库根 ``redlines-baseline.json``，扫描时基线内
命中以 ``[FROZEN]`` 输出且不阻断（避免存量误报阻塞所有 PR），**基线外新命中一律阻断**（新增
单位错误 / 缺失值伪装 / 前视偏差 / f-string 拼接 SQL 从第一个 PR 起被拦）。基线只允许收缩：
``--prune-baseline`` / ``--write-baseline`` 为显式、一次性入口，扩增须 ``--allow-growth --reason``
并在 PR 中经 CODEOWNERS 审批。**冻结的是「检测命中的存在性」，不是把违规合法化**——R21 的
缺失值伪装语义不变：存量冻结条目仍是待整改项，新增伪装赋值（含同类形态的重复出现）照常阻断。

R4_sql 语义升级（v2 基线）：R4 f-string / 字符串 `+` 拼接 SQL 模板由纯 WARNING 转为
「存量冻结 + 新增阻断」，原 17 条存量（16 f-string + 1 concat）以 ``history[].kind ==
"bootstrap_rule"`` 冻结在 ``rules.R4_sql``；``check_R4_fstring_sql()`` 函数名与 ``_run_checks()``
调用入口保持不变（`docs/governance/redlines.yml` 的 `R4.checks` 依赖它），行内豁免沿用
``# noqa: R4 <reason>``（reason 必填）。

跨版本守卫与收缩（v2 起）：``--guard [--base <rev>] [--main-tip <rev>]`` 只校验基线的
schema 自洽与「相对基准只减不增」（扩增须新增 ``history[].kind == "grow"`` + reason，首次
纳管规则须新增 ``history[].kind == "bootstrap_rule"`` + rule + reason），入驻常驻
``coverage-ratchet-guard``；``--prune-baseline`` 幂等（0 变化不写盘、不推进 updated_at /
history），并支持 ``--snapshot`` 消费常驻守卫产出的静态快照（新鲜度按 ``source_tree_sha``
+ ``pyproject`` 指纹校验，``--expected-sha`` 只作 ``baseline_commit`` 审计锚）。默认门禁、
``--guard`` 与 ``--prune-baseline`` 共用同一套
``git diff -M50%`` 改名映射：基线路径按 ``git mv`` 迁移，改名文件不会被二次判新。

退出码：0 通过，1 失败（扫描输入不可读/不可解析/关键白名单缺失时同样返回 1，失败关闭），
2 存量基线不可信（缺失 / 损坏 / schema 不合规，失败关闭——绝不静默降级为「全部放行」）。
供 pre-commit `redline-check` hook 与 pytest 契约测试调用。

单趟解析 + 单趟遍历（Single-Pass Parse + Facts Index）：全部检查共用 ``main()`` 内的
``_scan_context()`` 运行级缓存，每个 ``.py`` 只读取并 ``ast.parse()`` 一次（此前 17 个检查
函数各自全仓解析），且只做**一次** ``ast.walk()`` 产出事实索引 ``_FileFacts``（节点序列 +
按节点类型分桶），各规则从索引取自己关心的节点，不再各自遍历整棵树（此前单次运行对同一批
AST 做 14 次以上全树遍历，``ast.walk`` 累计产出 2000 万次节点）。索引顺序即 ``ast.walk``
的广度优先序，命中顺序与逐规则遍历时逐字一致。缓存生命周期限于单次运行、退出即释放，
不做模块级全局缓存（R7 测试状态污染）。

R16 说明（review07-G20）：最小可行切面为"ViewModel __init__ 同步构造已注册单例"。单例首次构造可能执行
重型初始化（B11：DataProcessor 阻塞 34s），VM 构造路径位于 Flet 渲染/事件线程，有阻塞主循环风险。
rule_type=NEW_CODE（docs/governance/redlines.yml）：存量 8 处持有引用已显式 # noqa: R16 豁免，
新增构造默认 ERROR，须显式声明原因或改造为惰性/命令内注入。
"""

from __future__ import annotations

import argparse
import ast
import collections
import contextlib
import contextvars
import dataclasses
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tokenize
import tomllib
import typing
from collections.abc import Iterator
from datetime import UTC, datetime
from io import TextIOWrapper
from pathlib import Path

try:  # 同目录兄弟脚本: 经 `python scripts/check_redlines.py` 运行时 scripts/ 已在 sys.path[0]
    import ratchet_common
    from prototype_business_redlines import MissingMaskingVisitor
except ImportError:  # 以 scripts.check_redlines 模块形式导入（scripts/ 不在 sys.path）时兜底
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ratchet_common
    from prototype_business_redlines import MissingMaskingVisitor

ROOT = Path(__file__).resolve().parent.parent

# ============================================================================
# 公共工具
# ============================================================================

# 受检扫描应跳过的目录（第三方代码、构建产物、缓存、测试代码等）
_SKIP_DIRS = frozenset(
    {
        "venv",
        ".venv",
        "__pycache__",
        ".git",
        "node_modules",
        ".worktrees",
        ".tmp",
        ".pytest_cache",
        ".ruff_cache",
        "build",
        "dist",
        "tests",
    }
)


def _iter_py_files(root: Path, exclude_dirs: frozenset[str] | None = None) -> Iterator[Path]:
    """遍历 root 下所有 .py 文件，跳过排除目录。

    用相对路径检查目录名，避免主工作区 ROOT 中 .worktrees 被误匹配。
    处于 ``_scan_context()`` 生命周期内时复用该运行已枚举的目录列表（同一 (root, 排除集)
    只 rglob 一次）；无上下文时行为不变（每次重新遍历）。
    """
    skip = exclude_dirs if exclude_dirs is not None else _SKIP_DIRS
    ctx = _SCAN_CONTEXT.get()
    cache_key = (root, skip)
    if ctx is not None:
        cached = ctx.file_lists.get(cache_key)
        if cached is not None:
            yield from cached
            return
    files: list[Path] = []
    for p in root.rglob("*.py"):
        try:
            rel_parts = p.relative_to(root).parts
        except ValueError:
            continue
        if any(part in skip for part in rel_parts):
            continue
        files.append(p)
    if ctx is not None:
        ctx.file_lists[cache_key] = files
    yield from files


class ScanInputError(RuntimeError):
    """扫描输入不可用：读取或解析失败时抛出，确保「检查未完成」不被当作「无问题」。"""


@dataclasses.dataclass
class ScanContext:
    """单次扫描生命周期内共享的 AST、事实索引与目录遍历缓存（运行级作用域，退出即释放）。

    17 个检查函数各自遍历全仓并 ``ast.parse()`` 曾使单次 ``main()`` 重复解析同一批
    ``.py`` 十余遍；本类把「读文件 + 解析」收敛为每次运行每个文件一次，并把「遍历整棵树」
    收敛为每个文件一次（``facts``，见 ``_FileFacts``）。

    刻意**不做模块级全局缓存**：同进程内的测试会 monkeypatch ``ROOT`` 并在同一临时
    目录覆写文件（Windows ``mtime_ns`` 粒度较粗），跨运行共享缓存会把上一次扫描的 AST
    带进下一次，属 R7「测试状态污染」。经 ``ContextVar`` 注入后，无上下文时
    ``_parse_module`` / ``_iter_py_files`` 仍保持无缓存纯函数语义。
    """

    trees: dict[Path, ast.Module] = dataclasses.field(default_factory=dict)
    file_lists: dict[tuple[Path, frozenset[str]], list[Path]] = dataclasses.field(default_factory=dict)
    # AST 事实索引（每文件一次 ast.walk 的产物）：全部规则的节点来源，与 AST 缓存同生命周期。
    facts: dict[Path, _FileFacts] = dataclasses.field(default_factory=dict)
    # 词法注释表（行号 → (注释文本, 是否独占注释行)）：R20/R21/R24 的行内豁免判定按文件缓存，
    # 与 AST 缓存共享同一运行级生命周期，同一文件每次运行只 tokenize 一次。
    comments: dict[Path, dict[int, tuple[str, bool]]] = dataclasses.field(default_factory=dict)
    # 存量基线（{规则: Counter(指纹 → 冻结次数)}）：三条规则共用一次读取结果。
    baseline: dict[str, collections.Counter[str]] | None = None


_SCAN_CONTEXT: contextvars.ContextVar[ScanContext | None] = contextvars.ContextVar(
    "check_redlines_scan_context", default=None
)


@contextlib.contextmanager
def _scan_context() -> Iterator[ScanContext]:
    """在 ``with`` 块内共享扫描缓存；退出时重置 ContextVar 并清空缓存内容。"""
    ctx = ScanContext()
    token = _SCAN_CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        ctx.trees.clear()
        ctx.file_lists.clear()
        ctx.facts.clear()
        ctx.comments.clear()
        ctx.baseline = None
        _SCAN_CONTEXT.reset(token)


def _parse_module(path: Path) -> ast.Module:
    """解析 .py 文件为 AST；读取或语法失败抛 ScanInputError（fail-closed，禁止静默跳过）。

    处于 ``_scan_context()`` 生命周期内时按路径缓存解析结果（同一文件每次运行只读一次）；
    解析失败不入缓存，保证同一运行内重复触达时仍抛出同类错误。

    异常消息仅含文件路径与异常类型，不含源码内容（避免敏感信息泄露）。
    """
    ctx = _SCAN_CONTEXT.get()
    if ctx is not None:
        cached = ctx.trees.get(path)
        if cached is not None:
            return cached
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (SyntaxError, OSError, UnicodeDecodeError) as exc:
        raise ScanInputError(f"无法读取或解析扫描输入 {path}: {type(exc).__name__}") from exc
    if ctx is not None:
        ctx.trees[path] = tree
    return tree


_NODE = typing.TypeVar("_NODE", bound=ast.AST)


@dataclasses.dataclass
class _FileFacts:
    """单个 ``.py`` 文件的 AST 事实索引：一次 ``ast.walk`` 的节点序列 + 按节点类型分桶。

    构造只做一次广度优先遍历（``ast.walk`` 的产出顺序即事实索引的顺序），此后各规则按
    「自己关心的节点类型」取桶，不再各自遍历整棵树。规则侧「遍历全部节点 + ``isinstance``
    过滤 + 按序 append」因此改写为「取桶 + 按序 append」，命中集合与命中顺序均不变。

    分桶键取 ``type(node)`` 而非 ``isinstance``：``ast.parse`` 只实例化 ``_ast`` 中的具体
    节点类，从不产生子类实例（``ast.Num`` / ``ast.Str`` 等仅为 isinstance 兼容保留的 ABC），
    故对解析产物「精确类型命中」与 ``isinstance`` 判定等价。跨兄弟类型的合并谓词（如
    ``FunctionDef`` + ``AsyncFunctionDef``，二者无继承关系）走 ``of_any`` 的 isinstance
    过滤，语义与原先逐节点判定一致，顺序仍为 ``ast.walk`` 的广度优先序。
    """

    tree: ast.AST
    nodes: tuple[ast.AST, ...]
    by_type: dict[type[ast.AST], tuple[ast.AST, ...]]
    # of_any 的合并结果缓存（同一文件内同谓词只过滤一次；键为类型元组）。
    merged: dict[tuple[type[ast.AST], ...], tuple[ast.AST, ...]] = dataclasses.field(default_factory=dict)

    def of(self, node_type: type[_NODE]) -> tuple[_NODE, ...]:
        """取该文件的全部 ``node_type`` 节点（保持 ``ast.walk`` 顺序）。"""
        return typing.cast("tuple[_NODE, ...]", self.by_type.get(node_type, ()))

    def of_any(self, *node_types: type[_NODE]) -> tuple[_NODE, ...]:
        """取多个节点类型的并集（保持 ``ast.walk`` 顺序；单类型直接取桶）。"""
        if len(node_types) == 1:
            return self.of(node_types[0])
        cached = self.merged.get(node_types)
        if cached is None:
            cached = tuple(node for node in self.nodes if isinstance(node, node_types))
            self.merged[node_types] = cached
        return typing.cast("tuple[_NODE, ...]", cached)


def _build_file_facts(tree: ast.AST) -> _FileFacts:
    """对单个 AST 做唯一一次全树遍历（``ast.walk``）并建立类型分桶。"""
    nodes = tuple(ast.walk(tree))
    buckets: dict[type[ast.AST], list[ast.AST]] = {}
    for node in nodes:
        buckets.setdefault(type(node), []).append(node)
    return _FileFacts(tree, nodes, {node_type: tuple(bucket) for node_type, bucket in buckets.items()})


def _facts_for(tree: ast.AST, source_path: Path) -> _FileFacts:
    """取文件的 AST 事实索引。

    ``_scan_context()`` 内按路径缓存（同一文件每次运行只遍历一次）；缓存命中要求
    ``tree`` 为同一对象——测试会用临时源码构造新 AST 复用同一路径，此时必须重建而
    不得串用旧索引。无上下文时每次调用都重建，保持无缓存纯函数语义。
    """
    ctx = _SCAN_CONTEXT.get()
    if ctx is not None:
        cached = ctx.facts.get(source_path)
        if cached is not None and cached.tree is tree:
            return cached
    facts = _build_file_facts(tree)
    if ctx is not None:
        ctx.facts[source_path] = facts
    return facts


def _facts_of_path(source_path: Path) -> _FileFacts:
    """按路径取事实索引；读取/解析失败仍抛 ``ScanInputError``（fail-closed，不静默跳过）。"""
    return _facts_for(_parse_module(source_path), source_path)


def _decorator_names(node: ast.ClassDef) -> set[str]:
    """提取类装饰器名称集合（支持 @x 和 @x(...) 两种形式，含属性链）。"""
    names: set[str] = set()
    for dec in node.decorator_list:
        if isinstance(dec, ast.Name):
            names.add(dec.id)
        elif isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name):
            names.add(dec.func.id)
        elif isinstance(dec, ast.Attribute):
            names.add(dec.attr)
        elif isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
            names.add(dec.func.attr)
    return names


def _base_class_names(node: ast.ClassDef) -> set[str]:
    """提取类直接基类名称集合（Name.id 或 Attribute.attr，不递归）。"""
    names: set[str] = set()
    for base in node.bases:
        if isinstance(base, ast.Name):
            names.add(base.id)
        elif isinstance(base, ast.Attribute):
            names.add(base.attr)
    return names


# ============================================================================
# R4: SQL 注入检查（asyncpg 原生查询中 %s 占位符）
# ============================================================================

# asyncpg 原生查询方法名（区分于 SQLAlchemy 的 conn.execute(sa.text(...))）
# SQLAlchemy 调用的第一个参数是 sa.text(...) 表达式或 stmt 变量，非字符串字面量，自然不匹配
_ASYNCPG_QUERY_METHODS = frozenset({"execute", "fetch", "fetchrow", "fetchval", "executemany"})


def _check_R4_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：检查 AST 中的 asyncpg 原生查询是否含 %s 占位符。"""
    errors: list[str] = []
    rel = source_path.relative_to(ROOT)

    for node in _facts_for(tree, source_path).of(ast.Call):
        # 仅匹配 conn.<method>(...) 形式
        if not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in _ASYNCPG_QUERY_METHODS:
            continue
        if not node.args:
            continue
        # 第一个参数必须是字符串字面量（asyncpg 原生调用模式）
        # SQLAlchemy 调用模式如 conn.execute(sa.text(...)) 或 conn.execute(stmt)
        # 第一个参数是 Call 或 Name，不是 Constant，自然不被匹配
        first_arg = node.args[0]
        if not isinstance(first_arg, ast.Constant) or not isinstance(first_arg.value, str):
            continue
        sql = first_arg.value
        if "%s" in sql:
            errors.append(
                f"{rel}:{node.lineno}: R4 SQL 注入 — asyncpg 原生查询使用 %s 占位符 (必须用 $1, $2, ...): {sql[:80]!r}"
            )
    return errors


def check_R4() -> list[str]:
    """R4：扫描 data/ services/ strategies/ app/ 目录下所有 .py 文件中的 asyncpg 原生查询 %s 占位符。

    review07-G18：扫描范围从仅 data/ 扩展至业务层全部目录（原绕过路径 3）。
    """
    errors: list[str] = []
    for dir_name in ("data", "services", "strategies", "app"):
        target_dir = ROOT / dir_name
        if not target_dir.exists():
            continue
        for p in _iter_py_files(target_dir):
            tree = _parse_module(p)
            errors.extend(_check_R4_in_tree(tree, p))
    return errors


# review07-G18: 补充检测 —— "以 SQL 关键字开头的字符串字面量 + %s"（绕过路径 1：SQL 存入变量）
_SQL_KEYWORD_LEAD_RE = re.compile(r"^\s*(SELECT|INSERT|UPDATE|DELETE)\b", re.IGNORECASE)
_R4_NOQA_MARKER = "# noqa: R4"


def _line_has_noqa_marker(path: Path, lineno: int, marker: str) -> bool:
    """检查指定行是否带指定 # noqa 豁免标记。"""
    try:
        line = path.read_text(encoding="utf-8").splitlines()[lineno - 1]
    except (OSError, IndexError, UnicodeDecodeError):
        return False
    return marker in line


def _R4_direct_query_constant_positions(facts: _FileFacts) -> set[tuple[int, int]]:
    """收集被 conn.<query>(<SQL 常量>) 直接传参规则命中的常量位置 (lineno, col_offset)，用于去重。"""
    positions: set[tuple[int, int]] = set()
    for node in facts.of(ast.Call):
        if not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in _ASYNCPG_QUERY_METHODS or not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str) and "%s" in first.value:
            positions.add((first.lineno, first.col_offset))
    return positions


def _check_R4_literal_assignments_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：检查"以 SQL 关键字开头且含 %s"的字符串字面量（绕过路径 1：SQL 存入变量后执行）。

    排除已由 _check_R4_in_tree 直接传参规则命中的常量（去重）；行尾 ``# noqa: R4`` 豁免。
    """
    errors: list[str] = []
    try:
        rel = source_path.relative_to(ROOT)
    except ValueError:
        # 契约测试用临时文件构造 AST（不在 ROOT 下），fallback 到绝对路径显示
        rel = source_path
    facts = _facts_for(tree, source_path)
    positions = _R4_direct_query_constant_positions(facts)
    for node in facts.of(ast.Constant):
        if not isinstance(node.value, str):
            continue
        if (node.lineno, node.col_offset) in positions:
            continue
        if "%s" not in node.value or not _SQL_KEYWORD_LEAD_RE.search(node.value):
            continue
        if _line_has_noqa_marker(source_path, node.lineno, _R4_NOQA_MARKER):
            continue
        errors.append(
            f"{rel}:{node.lineno}: R4 潜在 SQL 注入 — 字符串字面量以 SQL 关键字开头且含 %s 占位符"
            f" (asyncpg 原生查询必须用 $1, $2, ...；若为合法日志/文案请加 {_R4_NOQA_MARKER} 豁免): {node.value[:80]!r}"
        )
    return errors


def check_R4_literal_assignments() -> list[str]:
    """R4 补充（review07-G18）：扫描业务层目录中"SQL 开头 + %s"的字符串字面量。"""
    errors: list[str] = []
    for dir_name in ("data", "services", "strategies", "app", "core", "utils", "ui"):
        target_dir = ROOT / dir_name
        if not target_dir.exists():
            continue
        for p in _iter_py_files(target_dir):
            tree = _parse_module(p)
            errors.extend(_check_R4_literal_assignments_in_tree(tree, p))
    return errors


def _R4_fstring_hits(tree: ast.Module, source_path: Path) -> list[RedlineHit]:
    """纯函数：收集"以 SQL 关键字开头"的 f-string 模板命中（绕过路径 2：f-string 拼接）。

    命中形态 ``kind="fstring"``、``detail`` 仅保留 SQL 片段 ``repr``（不含行号），
    作为 ``rules.R4_sql`` 的冻结指纹组成；DAO 层合法 SQL 模板的存量已冻结不阻断，
    新增命中阻断，须参数化或加 ``# noqa: R4 <reason>``。
    """
    hits: list[RedlineHit] = []
    path = _rel_posix(source_path)
    for node in _facts_for(tree, source_path).of(ast.JoinedStr):
        consts = [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
        joined = " ".join(consts)
        if _SQL_KEYWORD_LEAD_RE.search(joined):
            hits.append(RedlineHit("R4_sql", path, node.lineno, "fstring", repr(joined[:80])))
    return hits


def _R4_concat_hits(tree: ast.Module, source_path: Path) -> list[RedlineHit]:
    """纯函数：收集"以 SQL 关键字开头的字符串字面量参与 BinOp `+` 拼接"命中（绕过路径 2b）。

    OSS 检视 E2 补充：ruff S608 能识别硬编码 SQL 表达式拼接（17 条），但项目自研
    R4 f-string 检测仅覆盖 f-string 形态，对普通字符串 `+` 拼接（如
    ``sql_insert = "INSERT INTO ..." + col_str + ...``，stock_dao.py）存在盲区。
    此处补同语义命中（``kind="concat"``），存量由 ``rules.R4_sql`` 冻结。
    """
    hits: list[RedlineHit] = []
    path = _rel_posix(source_path)
    for node in _facts_for(tree, source_path).of(ast.BinOp):
        if not isinstance(node.op, ast.Add):
            continue
        left = node.left
        # 仅检测左操作数为以 SQL 关键字开头的字符串字面量（见 stock_dao INSERT 拼接）
        if not (isinstance(left, ast.Constant) and isinstance(left.value, str)):
            continue
        if not _SQL_KEYWORD_LEAD_RE.search(left.value):
            continue
        hits.append(RedlineHit("R4_sql", path, node.lineno, "concat", repr(left.value[:60])))
    return hits


def _render_R4_sql_hit(hit: RedlineHit) -> str:
    """``R4_sql`` 命中的可读消息（区分 f-string 与 `+` 拼接两种形态）。"""
    if hit.kind == "fstring":
        return (
            f"{hit.path}:{hit.lineno}: R4 f-string 以 SQL 关键字开头 — 合法 SQL 模板可忽略；"
            f"若拼接外部输入须参数化 (asyncpg $1, $2, ...): {hit.detail}"
        )
    return (
        f"{hit.path}:{hit.lineno}: R4 字符串拼接以 SQL 关键字开头（OSS E2 盲区补齐）— "
        f"合法占位符拼接可忽略；若拼接外部输入须参数化 (asyncpg $1, $2, ...): {hit.detail}"
    )


def _check_R4_fstring_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：f-string SQL 模板的可读消息（WARNING 文案，契约测试直调）。"""
    return [_render_R4_sql_hit(hit) for hit in _R4_fstring_hits(tree, source_path)]


def _check_R4_string_concat_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：字符串 `+` 拼接 SQL 模板的可读消息（``# noqa: R4`` 行内豁免）。"""
    return [
        _render_R4_sql_hit(hit)
        for hit in _R4_concat_hits(tree, source_path)
        if not _line_has_noqa_marker(source_path, hit.lineno, _R4_NOQA_MARKER)
    ]


def _collect_R4_sql_hits() -> tuple[list[RedlineHit], list[str]]:
    """收集 R4_sql 命中（已应用 ``# noqa: R4 <reason>``），返回 (命中, 豁免缺 reason 的错误)。"""
    hits: list[RedlineHit] = []
    for dir_name in ("data", "services", "strategies", "app", "core", "utils", "ui"):
        target_dir = ROOT / dir_name
        if not target_dir.exists():
            continue
        for p in _iter_py_files(target_dir):
            tree = _parse_module(p)
            hits.extend(_R4_fstring_hits(tree, p))
            hits.extend(_R4_concat_hits(tree, p))
    return _split_noqa("R4", hits)


def check_R4_fstring_sql() -> list[str]:
    """R4_sql：f-string 与字符串拼接 SQL 模板（存量冻结 + 新增阻断）。

    保留函数名与 ``_run_checks()`` 调用入口（``docs/governance/redlines.yml`` 的 ``R4.checks``
    与文档一致性门禁依赖它）；内部复用 ``RedlineHit("R4_sql", ...)`` + ``_frozen_rule_gate``，
    与 R20/R21/R24 同一套冻结语义。行内豁免沿用 ``# noqa: R4 <reason>``（reason 必填，
    映射到 ``R4_sql`` 规则）。
    """
    hits, noqa_errors = _collect_R4_sql_hits()
    return _frozen_rule_gate("R4_sql", hits, noqa_errors)


# DAT-08: text(f"...") / sa.text(f"...") 形态检测（ERROR）
_TEXT_FSTRING_FUNC_MODULES = frozenset({"sa", "sqlalchemy"})


def _is_text_call(node: ast.Call) -> bool:
    """判断 Call 是否为 text(...) / sa.text(...) / sqlalchemy.text(...)。

    仅匹配小写 text（SQLAlchemy），排除 ft.Text 等大写控件名与其它对象方法
    （obj.text(f"...") 不匹配，避免未来合法方法调用被 ERROR 误伤）。
    """
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "text"
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "text"
        and isinstance(func.value, ast.Name)
        and func.value.id in _TEXT_FSTRING_FUNC_MODULES
    )


def _check_R4_text_fstring_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数（DAT-08）：检测 ``text(f"...")`` / ``sa.text(f"...")`` 形态（f-string 拼 SQL，禁止）。

    ERROR 语义：参数化替代为 ``sa.text("... :v ...")`` + dict 绑定。行尾 ``# noqa: R4`` 豁免
    （对齐 ``_check_R4_literal_assignments_in_tree`` 惯例）。仅扫描 Call 首参为 JoinedStr（f-string）。
    """
    errors: list[str] = []
    try:
        rel = source_path.relative_to(ROOT)
    except ValueError:
        # 契约测试用临时文件构造 AST（不在 ROOT 下），fallback 到绝对路径显示
        rel = source_path
    for node in _facts_for(tree, source_path).of(ast.Call):
        if not _is_text_call(node):
            continue
        if not node.args or not isinstance(node.args[0], ast.JoinedStr):
            continue
        if _line_has_noqa_marker(source_path, node.lineno, _R4_NOQA_MARKER):
            continue
        errors.append(
            f"{rel}:{node.lineno}: R4 f-string 拼接 SQL — text(f...) 禁止，必须参数化 "
            f'(sa.text("... :v ...") + dict 绑定)，否则未来值可配置时将成注入点'
        )
    return errors


def check_R4_text_fstring_sql() -> list[str]:
    """R4 补充（DAT-08）：``text(f"...")`` 形态检测，ERROR 阻断（改造后产品代码应为 0）。"""
    errors: list[str] = []
    for dir_name in ("data", "services", "strategies", "app", "core", "utils", "ui"):
        target_dir = ROOT / dir_name
        if not target_dir.exists():
            continue
        for p in _iter_py_files(target_dir):
            tree = _parse_module(p)
            errors.extend(_check_R4_text_fstring_in_tree(tree, p))
    return errors


# tests/ 目录扫描时跳过缓存与构建产物，但保留 tests 自身（复用 _SKIP_DIRS，移除 "tests" 以允许扫描）
_TESTS_SCAN_SKIP_DIRS = _SKIP_DIRS - {"tests"}

# R4（tests/）绕过路径 3：SQL 字面量先绑定变量，再作为 asyncpg 查询首参传入。
# 静态分析边界（保守覆盖，不宣称完整数据流）：仅追踪同一函数直线块内的 Name 绑定；
# 遇分支/循环/异常/with/match 或嵌套 def/class 立即清空绑定且不深入其内部（避免跨分支
# 伪造数据流）；绑定被重新赋值时清除或覆盖。模块级常量、别名（sql2 = sql）、walrus 赋值不覆盖。
_R4_CONTROL_FLOW_NODES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.With,
    ast.AsyncWith,
    ast.Match,
)
_R4_NESTED_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _iter_assignment_target_names(target: ast.expr) -> Iterator[str]:
    """展开赋值目标中的 Name（支持链式赋值与元组解包），用于清除同名变量的旧绑定。"""
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from _iter_assignment_target_names(elt)
    elif isinstance(target, ast.Starred):
        yield from _iter_assignment_target_names(target.value)


def _check_R4_query_names_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：检测「SQL 字面量先绑定变量，再作为 asyncpg 查询首参」的注入形态（绕过路径 3）。

    仅当同一函数直线块内存在 ``<name> = "…%s…"`` 绑定、且后续查询首参为该 Name 时报错；
    分支内赋值/查询等非直线块场景一律保守放过（遇控制流清空绑定且不深入其内部）。纯字符串
    测试数据（未传入查询）、docstring/注释（AST 不进入）、``$1/$2`` 参数化写法均不报。
    行尾 ``# noqa: R4`` 豁免（查询行或绑定行均可）。
    """
    errors: list[str] = []
    try:
        rel = source_path.relative_to(ROOT)
    except ValueError:
        rel = source_path

    facts = _facts_for(tree, source_path)
    # 等价短路：绑定只可能来自「含 %s 的字符串常量」赋值，文件内不存在此类常量时
    # ``bindings`` 恒为空 ⇒ 后续查询首参永远取不到绑定 ⇒ 不可能命中，可安全直接返回。
    if not any(isinstance(node.value, str) and "%s" in node.value for node in facts.of(ast.Constant)):
        return errors

    for fn in facts.of_any(ast.FunctionDef, ast.AsyncFunctionDef):
        bindings: dict[str, tuple[str, int]] = {}
        for stmt in fn.body:
            if isinstance(stmt, _R4_NESTED_SCOPE_NODES):
                bindings.clear()  # 嵌套作用域由外层函数遍历独立处理
                continue
            if isinstance(stmt, _R4_CONTROL_FLOW_NODES):
                bindings.clear()  # 不深入分支/循环，避免跨分支伪造数据流
                continue

            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    for name in _iter_assignment_target_names(target):
                        bindings.pop(name, None)
                        if (
                            isinstance(stmt.value, ast.Constant)
                            and isinstance(stmt.value.value, str)
                            and "%s" in stmt.value.value
                        ):
                            bindings[name] = (stmt.value.value, stmt.lineno)
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                bindings.pop(stmt.target.id, None)
                if (
                    isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                    and "%s" in stmt.value.value
                ):
                    bindings[stmt.target.id] = (stmt.value.value, stmt.lineno)
            elif isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name):
                bindings.pop(stmt.target.id, None)

            for call in ast.walk(stmt):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                if call.func.attr not in _ASYNCPG_QUERY_METHODS or not call.args:
                    continue
                first_arg = call.args[0]
                if not isinstance(first_arg, ast.Name):
                    continue
                bound = bindings.get(first_arg.id)
                if bound is None:
                    continue
                sql, bind_lineno = bound
                if _line_has_noqa_marker(source_path, call.lineno, _R4_NOQA_MARKER) or _line_has_noqa_marker(
                    source_path, bind_lineno, _R4_NOQA_MARKER
                ):
                    continue
                errors.append(
                    f"{rel}:{call.lineno}: R4 SQL 注入 — asyncpg 原生查询经变量传入含 %s 占位符的 SQL"
                    f" (必须用 $1, $2, ...): {sql[:80]!r}"
                )

            if isinstance(stmt, (ast.Return, ast.Raise)):
                bindings.clear()  # 返回/抛出后直线块结束，不再沿用既有绑定
    return errors


def check_R4_in_tests() -> list[str]:
    """R4（tests/）：扫描 tests/ 目录下所有 .py 文件中的 SQL 注入形态。

    P3-CheckRedlines-Tests-Dir: 扩展 R4 检查至 tests/ 目录。仅启用 R4（SQL 注入）检查，
    R12/R13/R14/R15 不适用于测试代码（测试中可自由定义 mock 类/单例/策略子类用于验证
    装饰器逻辑，不应被红线检查拦截）。tests/ 目录默认在 _SKIP_DIRS 中被其他检查跳过，
    本函数显式扫描 tests/ 目录。

    覆盖三种形态（与生产域对齐）：① 直接传参 ``conn.<method>("...%s...")``；
    ② ``text(f"...")`` / ``sa.text(f"...")`` f-string 拼 SQL（DAT-08）；
    ③ SQL 字面量先绑定变量再作为查询首参（``sql = "…%s…"; conn.execute(sql)``）。

    反例识别：``@pytest.fixture`` 函数内的 ``"%s" % var`` 字符串格式化不被误报，因为
    R4 检查仅匹配 ``conn.<method>("...%s...")`` 形式的 asyncpg 原生调用（第一个参数是
    字符串字面量且包含 %s），``"%s" % var`` 是 BinOp 表达式，第一个参数不是 Constant，
    天然不匹配。测试文件中构造 R4 测试用例的字符串字面量（如 ``code = 'await conn.execute("...%s...")'``）
    也不会被误报，因为 AST 不会进入字符串字面量内部解析；仅保存未查询的 SQL 字符串同样不报。
    """
    errors: list[str] = []
    tests_dir = ROOT / "tests"
    if not tests_dir.exists():
        return errors
    for p in _iter_py_files(tests_dir, exclude_dirs=_TESTS_SCAN_SKIP_DIRS):
        tree = _parse_module(p)
        errors.extend(_check_R4_in_tree(tree, p))
        errors.extend(_check_R4_text_fstring_in_tree(tree, p))
        errors.extend(_check_R4_query_names_in_tree(tree, p))
    return errors


# ============================================================================
# R12: 数据表未注册检查（models.py 的 __tablename__ 与 TABLE_DEFINITIONS 对比）
# ============================================================================

# Alembic 自动管理的表，不在 ORM 中是合理的（豁免项）。
# harness 原生会话表（ADR-0020 S1，迁移 0054 预建）由外部 ConversationStore 直接读写，
# 无 ORM 模型；已登记 TABLE_DEFINITIONS（R12）但不参与 ORM 双向比对。
_R12_EXEMPT_TABLENAMES = frozenset(
    {
        "alembic_version",
        "step_persistence_conv_records",
        "step_persistence_conv_entries",
        "step_persistence_conv_messages",
        "step_persistence_conv_branches",
    }
)


def _extract_tablenames_from_models(path: Path) -> set[str]:
    """从 models.py 中提取所有 __tablename__ = "xxx" 的字符串值。"""
    facts = _facts_of_path(path)
    names: set[str] = set()
    for node in facts.of(ast.Assign):
        for target in node.targets:
            if not isinstance(target, ast.Name) or target.id != "__tablename__":
                continue
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                names.add(node.value.value)
    return names


def _extract_table_definition_keys(path: Path) -> set[str]:
    """从 data_dictionary.py 的 TABLE_DEFINITIONS = {...} 中提取所有 key 字符串字面量。"""
    facts = _facts_of_path(path)
    keys: set[str] = set()
    for node in facts.of(ast.Assign):
        for target in node.targets:
            if not isinstance(target, ast.Name) or target.id != "TABLE_DEFINITIONS":
                continue
            if not isinstance(node.value, ast.Dict):
                continue
            for k in node.value.keys:
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    keys.add(k.value)
    return keys


def check_R12() -> list[str]:
    """R12：对比 models.py 的 __tablename__ 与 data_dictionary.py 的 TABLE_DEFINITIONS。"""
    models_path = ROOT / "data" / "persistence" / "models.py"
    dict_path = ROOT / "data" / "data_dictionary.py"

    model_tables = _extract_tablenames_from_models(models_path)
    dict_keys = _extract_table_definition_keys(dict_path)

    errors: list[str] = []
    # ORM 中定义但未注册到 TABLE_DEFINITIONS 的表
    missing_in_dict = model_tables - dict_keys
    for t in sorted(missing_in_dict):
        errors.append(
            f"R12 未注册数据表: models.py 定义 __tablename__='{t}' "
            f"但 data/data_dictionary.py 的 TABLE_DEFINITIONS 未包含"
        )
    # TABLE_DEFINITIONS 中有但 ORM 没有的（除豁免项如 alembic_version）
    missing_in_models = (dict_keys - model_tables) - _R12_EXEMPT_TABLENAMES
    for t in sorted(missing_in_models):
        errors.append(
            f"R12 数据表无 ORM 定义: data/data_dictionary.py 的 TABLE_DEFINITIONS "
            f"包含 '{t}' 但 models.py 中无 __tablename__ 定义"
        )
    return errors


# ============================================================================
# R13: DAO 未注册检查（daos/ 下的 DAO 类与 CacheManager.__init__ 实例化对比）
# ============================================================================


def _extract_dao_classes(daos_dir: Path) -> dict[str, Path]:
    """扫描 daos/ 目录下所有 *_dao.py 文件，提取继承 BaseDao 的类名 → 文件路径。"""
    result: dict[str, Path] = {}
    for p in sorted(daos_dir.glob("*_dao.py")):
        if p.name == "base_dao.py":
            continue
        facts = _facts_of_path(p)
        for node in facts.of(ast.ClassDef):
            bases = _base_class_names(node)
            if "BaseDao" in bases:
                result[node.name] = p
    return result


def _extract_cache_manager_dao_instances(path: Path) -> set[str]:
    """从 CacheManager.__init__ 方法中提取 self.<x>_dao = <ClassName>(...) 调用的 ClassName 集合。

    仅扫描 __init__ 方法体，避免误捕获 read_db/write_db 中的 BaseDao(self.engine) 调用。
    """
    facts = _facts_of_path(path)
    instantiated: set[str] = set()
    for node in facts.of(ast.ClassDef):
        if node.name != "CacheManager":
            continue
        for item in node.body:
            if not isinstance(item, ast.FunctionDef) or item.name != "__init__":
                continue
            for sub in ast.walk(item):
                if not isinstance(sub, ast.Assign) or len(sub.targets) != 1:
                    continue
                target = sub.targets[0]
                if not isinstance(target, ast.Attribute) or not isinstance(sub.value, ast.Call):
                    continue
                func = sub.value.func
                if isinstance(func, ast.Name):
                    instantiated.add(func.id)
                elif isinstance(func, ast.Attribute):
                    instantiated.add(func.attr)
    return instantiated


def check_R13() -> list[str]:
    """R13：对比 daos/ 下的 DAO 类与 CacheManager.__init__ 实例化清单。

    仅检查 __init__ 实例化维度；_create_engine/close 的 .engine 引用更新由
    sync_engines() 按类型发现驱动循环同步（OSS-03，结构上不可漏改）。
    """
    daos_dir = ROOT / "data" / "persistence" / "daos"
    cache_manager_path = ROOT / "data" / "cache" / "cache_manager.py"

    dao_classes = _extract_dao_classes(daos_dir)
    instantiated = _extract_cache_manager_dao_instances(cache_manager_path)

    errors: list[str] = []
    for cls_name, src_path in sorted(dao_classes.items()):
        if cls_name not in instantiated:
            rel = src_path.relative_to(ROOT)
            errors.append(
                f"R13 未注册 DAO: {rel} 定义 DAO 类 '{cls_name}' "
                f"但 CacheManager.__init__ 未实例化（应在 data/cache/cache_manager.py 中 "
                f"self.<name>_dao = {cls_name}(self.engine)；engine 同步由 "
                f"sync_engines() 按类型发现驱动，不要手工赋值 .engine）"
            )
    return errors


# ============================================================================
# R14: 策略未注册检查（继承 BaseStrategy/PolarsBaseStrategy 的类需 @register_strategy）
# ============================================================================

# 策略基类与 mixin，自身不应被注册（不参与 R14 检查）
_R14_BASE_CLASSES = frozenset({"BaseStrategy", "PolarsBaseStrategy", "AIStrategyMixin"})


def _is_strategy_subclass(node: ast.ClassDef) -> bool:
    """判断类是否继承 BaseStrategy 或 PolarsBaseStrategy（不含基类自身与 mixin）。"""
    bases = _base_class_names(node)
    if not (bases & {"BaseStrategy", "PolarsBaseStrategy"}):
        return False
    # 排除基类自身（BaseStrategy / PolarsBaseStrategy 不应被注册）
    return node.name not in _R14_BASE_CLASSES


def check_R14() -> list[str]:
    """R14：扫描 strategies/ 目录中继承 BaseStrategy/PolarsBaseStrategy 的类是否使用 @register_strategy。"""
    strategies_dir = ROOT / "strategies"
    errors: list[str] = []

    for p in _iter_py_files(strategies_dir):
        for node in _facts_of_path(p).of(ast.ClassDef):
            if not _is_strategy_subclass(node):
                continue
            decorators = _decorator_names(node)
            if "register_strategy" not in decorators:
                rel = p.relative_to(ROOT)
                errors.append(
                    f"R14 未注册策略: {rel}:{node.lineno} 类 '{node.name}' "
                    f'继承 BaseStrategy/PolarsBaseStrategy 但未使用 @register_strategy("key") 装饰器'
                )
    return errors


# ============================================================================
# R15: 单例未注册检查（带 _instance/__new__ 的单例类需 @register_singleton）
# ============================================================================

# 非注册单例（CLAUDE.md §4.3 明确标注为非注册单例，不参与 R15 检查）
# ConfigHandler / ProxyManager 使用模块级状态模式，无 __new__，本就不会被识别，此处保留作为防御性显式豁免
_R15_EXEMPT_CLASSES = frozenset({"ConfigHandler", "ProxyManager"})


def _is_singleton_class(node: ast.ClassDef) -> bool:
    """判断类是否为单例模式（review07-G19 扩展识别条件）。

    原规则：__new__ + (_instance 类属性 或 _reset_singleton)。
    G19 扩展：_instance 类属性 + (__new__ | _reset_singleton | 公开访问器) 任一组合。
    公开访问器 = 不以 _ 开头的方法 def 且函数体引用 _instance（近似"公开获取方法"）。

    组合判定避免误报：
    - 仅 __new__ 不够（任何不可变类型都可能有 __new__）
    - 仅 _instance 不够（可能是普通类属性，需配合 __new__/_reset/公开访问器）
    - 保留原规则命中面（__new__ + _reset_singleton，无显式 _instance 类属性）不丢失
    """
    has_new = any(isinstance(item, ast.FunctionDef) and item.name == "__new__" for item in node.body)
    has_instance_attr = any(
        isinstance(item, ast.Assign)
        and len(item.targets) == 1
        and isinstance(item.targets[0], ast.Name)
        and item.targets[0].id == "_instance"
        for item in node.body
    )
    has_reset = any(isinstance(item, ast.FunctionDef) and item.name == "_reset_singleton" for item in node.body)
    has_public_accessor = any(
        isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        and not item.name.startswith("_")
        and any(isinstance(sub, ast.Attribute) and sub.attr == "_instance" for sub in ast.walk(item))
        for item in node.body
    )
    # 原规则命中面（__new__ 单例，_instance 动态创建于 __new__）
    legacy_hit = has_new and (has_instance_attr or has_reset)
    # G19 扩展命中面：_instance 类属性 + 任一辅助信号（模块级事实单例 / 纯 get_instance 模式）
    expanded_hit = has_instance_attr and (has_new or has_reset or has_public_accessor)
    return legacy_hit or expanded_hit


def check_R15() -> list[str]:
    """R15：扫描所有业务层 .py 文件中带 _instance/__new__ 的单例类是否使用 @register_singleton。"""
    errors: list[str] = []
    # 扫描业务层目录（不含 tests/、scripts/）
    scan_dirs = ("core", "data", "services", "strategies", "utils", "app")
    for dir_name in scan_dirs:
        target_dir = ROOT / dir_name
        if not target_dir.exists():
            continue
        for p in _iter_py_files(target_dir):
            for node in _facts_of_path(p).of(ast.ClassDef):
                if not _is_singleton_class(node):
                    continue
                if node.name in _R15_EXEMPT_CLASSES:
                    continue
                # G19 豁免：# not-a-singleton: <原因>（模块级常量持有者 / 普通 _instance 类属性误报对象）
                if _line_has_noqa_marker(p, node.lineno, "# not-a-singleton:") or _line_has_noqa_marker(
                    p, node.lineno - 1, "# not-a-singleton:"
                ):
                    continue
                decorators = _decorator_names(node)
                if "register_singleton" not in decorators:
                    rel = p.relative_to(ROOT)
                    errors.append(
                        f"R15 未注册单例: {rel}:{node.lineno} 类 '{node.name}' "
                        f"使用 __new__+_instance 单例模式但未使用 @register_singleton 装饰器 "
                        f"(或未实现 _reset_singleton)"
                    )
    return errors


# ============================================================================
# R_no_bare_ft_colors_in_ui: UI 层裸 ft.Colors.<COLOR> 引用拦截
# ============================================================================

# 灰阶色 (warning 提示，不阻断)
_GRAYSCALE_COLORS = frozenset({"GREY", "WHITE", "BLACK", "TRANSPARENT"})

# Layer 1 语义 token (已合规，完全放行)
_LAYER1_SEMANTIC_TOKENS = frozenset(
    {
        "SURFACE",
        "ON_SURFACE",
        "ON_SURFACE_VARIANT",
        "SURFACE_CONTAINER_HIGHEST",
        "PRIMARY",
        "PRIMARY_CONTAINER",
        "ON_PRIMARY",
        "ON_PRIMARY_CONTAINER",
        "SECONDARY",
        "SECONDARY_CONTAINER",
        "ON_SECONDARY",
        "ON_SECONDARY_CONTAINER",
        "TERTIARY",
        "ERROR",
        "ERROR_CONTAINER",
        "ON_ERROR",
        "ON_ERROR_CONTAINER",
        "OUTLINE",
        "OUTLINE_VARIANT",
        "SHADOW",
        "SCRIM",
        "INVERSE_PRIMARY",
        "INVERSE_SURFACE",
        "ON_INVERSE_SURFACE",
        "BACKGROUND",
        "ON_BACKGROUND",
    }
)

# 裸色值拦截名单 (非零退出)
_BARE_COLOR_INTERCEPT = frozenset(
    {
        "RED",
        "RED_400",
        "GREEN",
        "BLUE",
        "YELLOW",
        "ORANGE",
        "PURPLE",
        "TEAL",
        "CYAN",
        "INDIGO",
    }
)

# settings_tabs/ 目录下 icon_color 装饰色豁免 (warning 不阻断)
# 仅装饰性色值: system_tab 的 BLUE/PURPLE/INDIGO/ORANGE/TEAL + data_source_tab 的 PURPLE
_SETTINGS_TABS_DECORATIVE = frozenset({"BLUE", "PURPLE", "INDIGO", "ORANGE", "TEAL"})


def _is_ft_colors_attr(node: ast.AST) -> str | None:
    """识别 ``ft.Colors.X`` 表达式，返回 X 名字；非此模式返回 None。"""
    if not isinstance(node, ast.Attribute):
        return None
    if not isinstance(node.value, ast.Attribute):
        return None
    inner = node.value
    if not isinstance(inner.value, ast.Name) or inner.value.id != "ft":
        return None
    if inner.attr != "Colors":
        return None
    return node.attr


def _is_settings_tabs_dir(source_path: Path) -> bool:
    """判断文件是否位于 ui/views/settings_tabs/ 目录下 (装饰色豁免范围)。"""
    try:
        rel = source_path.relative_to(ROOT)
    except ValueError:
        return False
    parts = rel.parts
    return len(parts) >= 3 and parts[0] == "ui" and parts[1] == "views" and parts[2] == "settings_tabs"


def _is_hex_color_constant(node: ast.AST) -> bool:
    """识别 ``'#RRGGBB'`` / ``'#RRGGBBAA'`` 字符串字面量 (hex color fallback 模式)。"""
    if not isinstance(node, ast.Constant):
        return False
    if not isinstance(node.value, str):
        return False
    val = node.value
    if not val.startswith("#"):
        return False
    return len(val) in (7, 9) and all(c in "0123456789abcdefABCDEF" for c in val[1:])


def _detect_hasattr_hex_fallback(node: ast.IfExp) -> str | None:
    """识别 ``X if hasattr(...) else '#hex'`` 模式, 返回 hex 字符串; 非此模式返回 None。

    OBS-6 (review fix): 堵塞 MAJ-1 类 hasattr + hex fallback 逃过 CI 的漏洞。
    检测: orelse 为 hex color 字符串字面量, test 为 hasattr() 调用。
    """
    if not _is_hex_color_constant(node.orelse):
        return None
    test = node.test
    if not isinstance(test, ast.Call):
        return None
    if not isinstance(test.func, ast.Name) or test.func.id != "hasattr":
        return None
    return node.orelse.value  # type: ignore[return-value]


def _check_R_no_bare_ft_colors_in_tree(tree: ast.Module, source_path: Path) -> tuple[list[str], list[str]]:
    """纯函数：检查 AST 中的 ft.Colors.X 裸色引用。

    返回 (errors, warnings) 元组。
    - Layer 1 语义 token (SURFACE/ON_SURFACE/...) → 完全放行
    - 灰阶色 (GREY/WHITE/BLACK/TRANSPARENT) → warning
    - 裸色值 (RED/GREEN/BLUE/YELLOW/ORANGE/PURPLE/TEAL/CYAN/INDIGO) → error
    - settings_tabs/ 目录下 icon_color 装饰色 (BLUE/PURPLE/INDIGO/ORANGE/TEAL) → warning (豁免)
    - OBS-6: ``X if hasattr(...) else '#hex'`` 模式 → warning (hasattr + hex fallback)
    """
    errors: list[str] = []
    warnings: list[str] = []
    rel = source_path.relative_to(ROOT)
    is_settings_tabs = _is_settings_tabs_dir(source_path)

    for node in _facts_for(tree, source_path).of_any(ast.IfExp, ast.Attribute):
        # OBS-6: 先检测 ast.IfExp hasattr+hex fallback 模式 (不与 ft.Colors.X 检测冲突)
        if isinstance(node, ast.IfExp):
            hex_val = _detect_hasattr_hex_fallback(node)
            if hex_val is not None:
                warnings.append(
                    f"{rel}:{node.lineno}: hasattr + hex fallback ({hex_val}) 模式建议直接使用 AppColors token"
                )
            continue
        attr = _is_ft_colors_attr(node)
        if attr is None:
            continue
        # Layer 1 语义 token 完全放行
        if attr in _LAYER1_SEMANTIC_TOKENS:
            continue
        # 灰阶色 → warning
        if attr in _GRAYSCALE_COLORS:
            warnings.append(f"{rel}:{node.lineno}: 灰阶色 ft.Colors.{attr} 建议改用 AppColors token")
            continue
        # 裸色值拦截
        if attr in _BARE_COLOR_INTERCEPT:
            # settings_tabs/ 目录下 icon_color 装饰色场景豁免（仅 warning）
            if is_settings_tabs and attr in _SETTINGS_TABS_DECORATIVE:
                warnings.append(
                    f"{rel}:{node.lineno}: 装饰色 ft.Colors.{attr} 建议改用 AppColors token "
                    f"(settings_tabs icon_color 场景豁免)"
                )
                continue
            errors.append(
                f"R_no_bare_ft_colors_in_ui: {rel}:{node.lineno}: 裸色值 ft.Colors.{attr} "
                f"必须替换为 AppColors token (RED→ERROR/GREEN→SUCCESS/BLUE→INFO 等)"
            )
    return errors, warnings


def _iter_ui_scan_files() -> list[Path]:
    """枚举 UI 生产代码待扫描文件（ui/views/ + ui/components/ + ui/startup_views.py）。

    供 R_no_bare_ft_colors_in_ui 与 R_no_bare_font_size_in_ui 复用，保证扫描域一致。
    theme.py 是 token 定义源头，不在 ui/views|ui/components|startup_views 范围内，天然排除。
    """
    scan_paths: list[Path] = []
    for sub in ("ui/views", "ui/components"):
        d = ROOT / sub
        if d.exists():
            scan_paths.extend(_iter_py_files(d))
    startup = ROOT / "ui" / "startup_views.py"
    if startup.exists():
        scan_paths.append(startup)
    return scan_paths


def check_R_no_bare_ft_colors_in_ui() -> list[str]:
    """扫描 UI 层裸 ft.Colors.<COLOR> 色值引用。

    扫描范围: ui/views/, ui/components/, ui/startup_views.py (不扫 tests)
    退出码: 0 通过；返回非空 list 表示有 error (1 失败)。
    warnings 输出到 stderr (不阻断)。
    """
    errors: list[str] = []
    warnings: list[str] = []

    scan_paths = _iter_ui_scan_files()

    for p in scan_paths:
        tree = _parse_module(p)
        errs, warns = _check_R_no_bare_ft_colors_in_tree(tree, p)
        errors.extend(errs)
        warnings.extend(warns)

    # 输出 warnings 到 stderr (不阻断)
    if warnings:
        print("[WARN] UI 灰阶/装饰色 ft.Colors 引用建议替换为 AppColors token：", file=sys.stderr)
        for w in warnings:
            print(f"  - {w}", file=sys.stderr)

    return errors


# ============================================================================
# R_tushare_token_log: Tushare token 日志脱敏检查 (R9 红线专属守护)
# ============================================================================

# logger 调用方法名（覆盖 logging 模块标准 level + Logger.exception）
_LOGGER_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "critical", "exception", "log"})

# 已脱敏调用名（self.token 在这些 Call 子树中视为已脱敏，放行）
# 覆盖：DataSanitizer.sanitize_token / sanitize_error / sanitize + hashlib.sha256 / hexdigest
_SANITIZED_CALL_NAMES = frozenset({"sanitize_token", "sanitize_error", "sanitize", "sha256", "hexdigest"})


def _is_self_token_ref(node: ast.AST) -> bool:
    """识别 ``self.token`` 表达式 (ast.Attribute with value=Name('self'), attr='token')。"""
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
        and node.attr == "token"
    )


def _collect_self_token_ids(node: ast.AST) -> set[int]:
    """收集 AST 子树中所有 self.token 引用的 id() 集合。"""
    return {id(sub) for sub in ast.walk(node) if _is_self_token_ref(sub)}


def _collect_sanitized_self_token_ids(node: ast.AST) -> set[int]:
    """收集 AST 子树中所有位于 sanitize_*/sha256/hexdigest 调用子树内的 self.token 引用 id()。

    这些引用视为已脱敏，从违规集合中排除。
    """
    sanitized: set[int] = set()
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        func = sub.func
        func_name: str | None = None
        if isinstance(func, ast.Attribute):
            func_name = func.attr
        elif isinstance(func, ast.Name):
            func_name = func.id
        if func_name is None or func_name not in _SANITIZED_CALL_NAMES:
            continue
        sanitized.update(_collect_self_token_ids(sub))
    return sanitized


def _contains_unsanitized_self_token(node: ast.AST) -> bool:
    """检测 AST 节点中是否存在未脱敏的 self.token 引用。

    判定：所有 self.token 引用 id 减去 sanitize_*/sha256/hexdigest 调用子树内的引用 id，
    剩余非空即存在未脱敏引用。
    """
    all_refs = _collect_self_token_ids(node)
    if not all_refs:
        return False
    sanitized_refs = _collect_sanitized_self_token_ids(node)
    return bool(all_refs - sanitized_refs)


def _check_R_tushare_token_log_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：检查 AST 中 logger 调用是否直接打印 self.token 明文。

    覆盖以下形式：
    - 直接引用：``logger.info("...", self.token)``
    - f-string 内嵌：``logger.info(f"...{self.token}...")``
    - format 参数：``logger.info("...".format(self.token))``
    - % 格式化：``logger.info("...%s..." % self.token)``
    - 字典/列表包装：``logger.info("...", {"token": self.token})``

    放行以下合规形式（已脱敏）：
    - ``DataSanitizer.sanitize_token(self.token or "")``
    - ``hashlib.sha256(self.token.encode()).hexdigest()[:16]``
    """
    errors: list[str] = []
    rel = source_path.relative_to(ROOT)

    for node in _facts_for(tree, source_path).of(ast.Call):
        if not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in _LOGGER_METHODS:
            continue
        # 检查位置参数
        for arg in node.args:
            if _contains_unsanitized_self_token(arg):
                errors.append(
                    f"{rel}:{node.lineno}: R_tushare_token_log — logger.{node.func.attr}(...) "
                    f"直接传入 self.token 明文，必须经 DataSanitizer.sanitize_token() 脱敏 (R9 红线)"
                )
        # 检查关键字参数
        for kw in node.keywords:
            if _contains_unsanitized_self_token(kw.value):
                errors.append(
                    f"{rel}:{node.lineno}: R_tushare_token_log — logger.{node.func.attr}(...) "
                    f"关键字参数 '{kw.arg}' 直接传入 self.token 明文，必须经 DataSanitizer.sanitize_token() 脱敏 (R9 红线)"
                )
    return errors


def check_R_tushare_token_log() -> list[str]:
    """扫描 tushare_client.py 中 logger 调用是否直接打印 self.token 明文 (R9 红线守护)。

    扫描范围：data/external/tushare_client.py（token 仅在此处出现，避免误报）
    退出码：0 通过；返回非空 list 表示有 error (1 失败)。

    设计取舍：
    - 仅检测 ``self.token`` 直接引用（含 f-string/format/%/dict 等包装），不检测局部变量 token
      （局部变量可能来自其他来源，避免误报）。
    - 不检测字符串字面量中的 'token' 关键字（如 "Token not set" 提示信息）。
    - ``DataSanitizer.sanitize_token(self.token or "")`` 视为合规（已脱敏）。
    - ``hashlib.sha256(self.token.encode()).hexdigest()[:16]`` 视为合规（已 hash）。
    """
    errors: list[str] = []
    target = ROOT / "data" / "external" / "tushare_client.py"
    if not target.exists():
        return errors
    tree = _parse_module(target)
    errors.extend(_check_R_tushare_token_log_in_tree(tree, target))
    return errors


# ============================================================================
# R22: 水位线单调性（部分自动化，D3-m1）
# ============================================================================

_R22_CONSTANTS_PATH = Path("data").joinpath("constants.py")
# set_app_state_max 为单调写入，合法；set_app_state 为无条件覆盖写，写水位 key 即违规。


def _extract_watermark_key_prefixes(constants_path: Path) -> list[str]:
    """从 data/constants.py 的 WATERMARK_KEY_PREFIXES 元组字面量提取前缀清单。

    用 AST 解析而非 import data.constants，避免 check 脚本拉取 data 层完整依赖
    （R4 扫描需独立于业务包运行）。文件不可读/语法错误由 ``_parse_module`` 抛
    ``ScanInputError``；文件可读但常量缺失时返回空清单，由 ``check_R22`` 失败关闭。
    """
    tree = _parse_module(constants_path)
    for node in _facts_for(tree, constants_path).of_any(ast.Assign, ast.AnnAssign):
        # 兼容带显式类型注解的常量赋值（AST 为 AnnAssign）与普通赋值（Assign）
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target]
        else:
            continue
        value = node.value
        if value is None:
            continue
        for target in targets:
            if not isinstance(target, ast.Name) or target.id != "WATERMARK_KEY_PREFIXES":
                continue
            if not isinstance(value, (ast.Tuple, ast.Constant)):
                continue
            elements = value.elts if isinstance(value, ast.Tuple) else [value]
            return [el.value for el in elements if isinstance(el, ast.Constant) and isinstance(el.value, str)]
    return []


def _resolve_static_str_key(node: ast.AST) -> str | None:
    """尝试将 set_app_state 的 key 参数解析为静态字符串字面量。

    仅纯字符串字面量（ast.Constant str）可静态解析；变量 / f-string 插值
    （含 `f"{PREFIX}:{table}"` 这类前置常量前缀）含动态片段均返回 None，
    不纳入自动检查（保持人工评审兜底，诚实降级范围）。
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _check_R22_in_tree(tree: ast.Module, source_path: Path, prefixes: list[str]) -> list[str]:
    """纯函数：检查 AST 中 set_app_state（非 max）调用写水位前缀 key。"""
    errors: list[str] = []
    if not prefixes:
        return errors
    try:
        rel = source_path.relative_to(ROOT)
    except ValueError:
        rel = source_path
    for node in _facts_for(tree, source_path).of(ast.Call):
        # 精确匹配 set_app_state / set_app_state_max 函数名（Name 或 Attribute.attr）
        func = node.func
        if isinstance(func, ast.Name):
            func_name = func.id
        elif isinstance(func, ast.Attribute):
            func_name = func.attr
        else:
            continue
        if func_name != "set_app_state":  # 仅非 max 变体违规；set_app_state_max 合法
            continue

        # 定位 key 参数（位置第 2 个，或 keyword key=）
        key_node: ast.AST | None = None
        if len(node.args) >= 2:
            key_node = node.args[1]
        else:
            for kw in node.keywords:
                if kw.arg == "key":
                    key_node = kw.value
                    break
        if key_node is None:
            continue

        key = _resolve_static_str_key(key_node)
        if key is None:
            continue
        for prefix in prefixes:
            if key.startswith(prefix):
                errors.append(
                    f"{rel}:{node.lineno}: R22 水位线单调性 — set_app_state 写水位前缀 key {key[:40]!r} "
                    f"(匹配白名单前缀 {prefix!r})，必须改用 set_app_state_max 保证单调写入"
                )
                break
    return errors


def check_R22() -> list[str]:
    """R22（部分自动化，D3-m1）：扫描对 set_app_state 写水位前缀 key 的调用。

    水位 key 语义（data/constants.py 的 WATERMARK_KEY_PREFIXES 白名单）必须单调写入
    （set_app_state_max）；用 set_app_state 无条件覆盖写即违规。仅对静态可解析的
    字符串字面量 key 判定，动态变量 key 无法静态分析，保持人工评审（诚实降级范围）。
    """
    prefixes = _extract_watermark_key_prefixes(ROOT / _R22_CONSTANTS_PATH)
    if not prefixes:
        # 前缀白名单缺失/为空时全部水位调用都不会被检查，必须失败关闭而非输出 PASS
        raise ScanInputError(f"R22 无法验证：{_R22_CONSTANTS_PATH} 的 WATERMARK_KEY_PREFIXES 缺失或为空")
    errors: list[str] = []
    for p in _iter_py_files(ROOT, exclude_dirs=_SKIP_DIRS | frozenset({"ui", "app"})):
        tree = _parse_module(p)
        errors.extend(_check_R22_in_tree(tree, p, prefixes))
    return errors


# ============================================================================
# R_no_bare_font_size_in_ui: UI 层裸字号数值拦截（必须用 AppStyles.FONT_SIZE_* token）
# ============================================================================


def _is_ft_control_call(node: ast.AST, control_name: str) -> str | None:
    """识别 ``ft.Text(...)`` / ``ft.TextStyle(...)`` 调用（value 为 Name 'ft'）。

    命中时返回控件名（即 ``func.attr``，如 ``"Text"``），否则返回 None。
    返回字符串而非 bool，便于调用方直接使用控件名，避免对 ``node.func.attr`` 的属性访问。
    """
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr != control_name:
        return None
    if isinstance(func.value, ast.Name) and func.value.id == "ft":
        return func.attr
    return None


def _check_R_no_bare_font_size_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：检查 AST 中 ft.Text/ft.TextStyle 的 size= 字面量数值。

    规则：`ft.Text(size=13)` / `ft.TextStyle(size=20)` 等 size 为 int 字面量 → 违规，
    必须改为 `size=AppStyles.FONT_SIZE_*` token。
    放行：size 为变量名、AppStyles.FONT_SIZE_* 属性引用、或非 int 字面量表达式。
    """
    errors: list[str] = []
    rel = source_path.relative_to(ROOT)

    for node in _facts_for(tree, source_path).of(ast.Call):
        control_name = _is_ft_control_call(node, "Text") or _is_ft_control_call(node, "TextStyle")
        if control_name is None:
            continue
        for kw in node.keywords:
            if kw.arg != "size":
                continue
            value = kw.value
            # 仅拦截 int 字面量（13/20/24 等），排除 bool（bool 是 int 子类但 size=True 无意义）；
            # 变量/属性/表达式/float 放行
            if isinstance(value, ast.Constant) and isinstance(value.value, int) and not isinstance(value.value, bool):
                errors.append(
                    f"R_no_bare_font_size_in_ui: {rel}:{node.lineno}: "
                    f"ft.{control_name}(size={value.value}) 硬编码字号数值，"
                    f"必须引用 AppStyles.FONT_SIZE_CAPTION/BODY_SM/BODY/LG/TITLE/HEADLINE/XL/DISPLAY token"
                )
    return errors


def check_R_no_bare_font_size_in_ui() -> list[str]:
    """扫描 UI 层裸字号数值引用（必须用 AppStyles.FONT_SIZE_* token）。

    扫描范围: ui/views/, ui/components/, ui/startup_views.py（与 R_no_bare_ft_colors_in_ui 一致）
    退出码: 0 通过；返回非空 list 表示有 error (1 失败)。
    """
    errors: list[str] = []
    for p in _iter_ui_scan_files():
        tree = _parse_module(p)
        errors.extend(_check_R_no_bare_font_size_in_tree(tree, p))
    return errors


# ============================================================================
# review01-A2-2: 函数体内跨层 lazy import 白名单
# ============================================================================

# 禁止方向与 tests/unit/test_architecture_boundaries.py FORBIDDEN_IMPORTS 保持一致
_LAZY_IMPORT_FORBIDDEN_DIRECTIONS: dict[str, frozenset[str]] = {
    "core": frozenset({"data", "services", "strategies", "ui", "app", "utils"}),
    "data": frozenset({"services", "strategies", "ui", "app"}),
    "services": frozenset({"strategies", "ui", "app"}),
    "strategies": frozenset({"ui", "app"}),
    "ui": frozenset({"app"}),
    "utils": frozenset({"data", "services", "strategies", "ui", "app"}),
}

_LAZY_IMPORT_MARKER = "# lazy-import:"
_LAZY_IMPORT_SCAN_LAYERS = ("core", "data", "services", "strategies", "ui", "app", "utils")


def _node_has_lazy_import_marker(path: Path, lineno: int, end_lineno: int) -> bool:
    """检查 import 语句行范围 [lineno, end_lineno] 内是否含 ``# lazy-import:`` 标记。

    ruff format 会把含行尾注释的 import 多行化（注释落在末行），故按行范围扫描。
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return True  # 读取失败不阻断检查
    return any(_LAZY_IMPORT_MARKER in lines[i] for i in range(lineno - 1, min(end_lineno, len(lines))))


class _LazyImportWhitelistVisitor(ast.NodeVisitor):
    """AST 遍历：收集函数体内禁止方向的跨层 import 缺 lazy-import 标记的错误。"""

    def __init__(self, layer: str, forbidden: frozenset[str], py_file: Path, errors: list[str]) -> None:
        self._layer = layer
        self._forbidden = forbidden
        self._py_file = py_file
        self._errors = errors
        self._in_function = False
        self._in_type_checking = False

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        # 保存外层状态并在 finally 恢复：嵌套函数退出后，外层函数体内后续的 import
        # 仍须按「函数体内」判定，否则会被误判为模块级而漏检。
        previous_in_function = self._in_function
        self._in_function = True
        try:
            self.generic_visit(node)
        finally:
            self._in_function = previous_in_function

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        previous_in_function = self._in_function
        self._in_function = True
        try:
            self.generic_visit(node)
        finally:
            self._in_function = previous_in_function

    def visit_If(self, node: ast.If) -> None:
        if isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            # 仅 body 属于类型检查块（豁免）；else 分支是运行期代码，须按原状态遍历。
            # 保存并恢复外层状态，避免嵌套 TYPE_CHECKING 结束后污染外层判定。
            previous_in_type_checking = self._in_type_checking
            self._in_type_checking = True
            try:
                for stmt in node.body:
                    self.visit(stmt)
            finally:
                self._in_type_checking = previous_in_type_checking
            for stmt in node.orelse:
                self.visit(stmt)
        else:
            self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        self._check(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self._check(node)

    def _check(self, node: ast.AST) -> None:
        if not self._in_function or self._in_type_checking:
            return
        if isinstance(node, ast.Import):
            targets = [alias.name.split(".")[0] for alias in node.names]
        else:
            # ImportFrom（node.module 可为 None，如 from . import x）
            node_from = node.module or ""
            targets = [node_from.split(".")[0]] if node.level == 0 and node_from else []
        hit = [t for t in targets if t in self._forbidden]
        if not hit:
            return
        end_lineno = getattr(node, "end_lineno", node.lineno)
        if _node_has_lazy_import_marker(self._py_file, node.lineno, end_lineno):
            return
        rel = self._py_file.relative_to(ROOT).as_posix()
        self._errors.append(
            f"[lazy-import] {rel}:{node.lineno} 函数体内跨层 import '{', '.join(hit)}' "
            f"缺 '# lazy-import: <原因>' 注释（review01-A2-2）"
        )


def check_R_lazy_import_whitelist() -> list[str]:
    """review01-A2-2: 禁止方向的函数体内跨层 import 必须带 ``# lazy-import:`` 注释。

    规则：函数体（含嵌套闭包）内的跨层 import，若 源层→目标层 属于禁止方向
    （与 test_architecture_boundaries.py FORBIDDEN_IMPORTS 一致），必须带行尾
    ``# lazy-import: <原因>`` 注释（显式白名单登记），否则报错。
    ``if TYPE_CHECKING:`` 块内导入豁免（仅类型检查，非运行时依赖）。

    补充：import-linter layers/forbidden 契约亦分析函数体内 import（contract ignore_imports
    白名单），二者双保险——本检查确保代码层面显式标注，契约确保新增违规被拦截。
    """
    errors: list[str] = []
    for layer in _LAZY_IMPORT_SCAN_LAYERS:
        layer_dir = ROOT / layer
        if not layer_dir.is_dir():
            continue
        forbidden = _LAZY_IMPORT_FORBIDDEN_DIRECTIONS.get(layer, frozenset())
        if not forbidden:
            continue
        for py_file in _iter_py_files(layer_dir):
            tree = _parse_module(py_file)
            _LazyImportWhitelistVisitor(layer, forbidden, py_file, errors).visit(tree)
    return errors


# ============================================================================
# R16: UI 阻塞主循环（部分守护：ViewModel __init__ 构造已注册单例检测）
# ============================================================================

# 已注册单例白名单（供 VM __init__ 构造单例检测；与 docs/architecture/singleton-lifecycle.md
# 注册清单保持一致，由 test_redline_checks.py::test_whitelist_matches_documented_singletons
# 自动化比对守护，新增注册单例须同步补充本白名单）
_R16_SINGLETON_CLASSES = frozenset(
    {
        "CacheManager",
        "ThreadPoolManager",
        "TaskManager",
        "AIService",
        "AIUsageTracker",
        "SchedulerService",
        "DataProcessor",
        "MarketDataService",
        "NewsSubscriptionService",
        "TushareClient",
        "AkshareConceptClient",
        "LocalModelManager",
        "NewsSentimentScorer",
        "NewsSentimentIndexService",
        "NewsDocumentScoringService",
        "StrategyManager",
        "MetaDataManager",
        "EmbeddedPostgresService",
        "EmbeddedPgMaintenanceService",
        "AppColors",
        "WriteQuality",
        "EgressAudit",
        "LeafRuntimeRegistry",
        "ActualInputBinderRegistry",
        "LeafTicketGateRegistry",
        "AnswerConsumerRegistry",
        "TerminalStateDaoRegistry",
    }
)

# 检测目录：ViewModel 与 UI 组件工厂域（B11 类同步重型初始化风险路径）
_R16_SCAN_DIRS = ("ui/viewmodels", "ui/components")

_R16_NOQA_MARKER = "# noqa: R16"


def _noqa_r16_on_line(path: Path, lineno: int) -> bool:
    """检查指定行是否带 # noqa: R16 豁免标记（存量持有引用显式豁免）。"""
    try:
        line = path.read_text(encoding="utf-8").splitlines()[lineno - 1]
    except (OSError, IndexError, UnicodeDecodeError):
        return False
    return _R16_NOQA_MARKER in line


def _check_R16_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：检查 AST 中 ViewModel __init__ 内构造已注册单例的调用。"""
    errors: list[str] = []
    try:
        rel = source_path.relative_to(ROOT)
    except ValueError:
        # 契约测试用临时文件构造 AST（不在 ROOT 下），fallback 到绝对路径显示
        rel = source_path

    for node in _facts_for(tree, source_path).of(ast.ClassDef):
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) or item.name != "__init__":
                continue
            for call in ast.walk(item):
                if not isinstance(call, ast.Call):
                    continue
                func = call.func
                if isinstance(func, ast.Name):
                    name = func.id
                elif isinstance(func, ast.Attribute):
                    name = func.attr
                else:
                    continue
                if name not in _R16_SINGLETON_CLASSES:
                    continue
                if _noqa_r16_on_line(source_path, call.lineno):
                    continue
                errors.append(
                    f"R16 UI 阻塞主循环: {rel}:{call.lineno} ViewModel {node.name}.__init__ "
                    f"同步构造已注册单例 {name}()（首次构造可能触发阻塞主循环的重型初始化；"
                    f"应改为惰性获取/命令内依赖注入，存量持有引用须显式 {_R16_NOQA_MARKER} 声明原因）"
                )
    return errors


def check_R16_vm_init_singleton_construction() -> list[str]:
    """R16（部分）：扫描 ui/viewmodels/、ui/components/ 下 ViewModel __init__ 构造已注册单例。

    review07-G20 最小可行切面：捕获 B11 类问题（VM 同步构造重单例阻塞事件循环）。
    事件处理器内同步 IO 等其他 R16 场景仍为人工评审（诚实降级范围）。
    """
    errors: list[str] = []
    for sub in _R16_SCAN_DIRS:
        target_dir = ROOT / sub
        if not target_dir.exists():
            continue
        for p in _iter_py_files(target_dir):
            tree = _parse_module(p)
            errors.extend(_check_R16_in_tree(tree, p))
    return errors


# ============================================================================
# UIX-10: 声明式组件渲染期副作用检查（禁止 @ft.component 顶层调用 logger/print）
# ============================================================================

_LOG_METHODS = frozenset({"debug", "info", "warning", "error", "critical", "exception", "log"})


def _is_component_decorator(dec: ast.expr) -> bool:
    if isinstance(dec, ast.Attribute) and dec.attr == "component":
        return True
    if isinstance(dec, ast.Name) and dec.id == "component":
        return True
    if isinstance(dec, ast.Call):
        return _is_component_decorator(dec.func)
    return False


def _iter_top_level_calls(stmt: ast.stmt) -> typing.Iterator[ast.Call]:
    stack: list[ast.AST] = [stmt]
    while stack:
        curr = stack.pop()
        if isinstance(curr, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(curr, ast.Lambda):
            # lambda 体是延迟执行的事件回调，不视为渲染期副作用；
            # 但默认值在 lambda 创建时求值，必须继续扫描（含关键字默认值）。
            stack.extend(curr.args.defaults)
            stack.extend(d for d in curr.args.kw_defaults if d is not None)
            continue
        if isinstance(curr, ast.Call):
            yield curr
            # 立即调用的 lambda（IIFE，如 (lambda: print("x"))()）的函数体在渲染期同步执行，须扫描。
            if isinstance(curr.func, ast.Lambda):
                stack.append(curr.func.body)
        for child in ast.iter_child_nodes(curr):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                stack.append(child)


def _check_no_render_side_effects_in_tree(tree: ast.AST, source_path: Path) -> list[str]:
    errors: list[str] = []
    try:
        rel = source_path.relative_to(ROOT)
    except ValueError:
        rel = source_path

    for node in _facts_for(tree, source_path).of_any(ast.FunctionDef, ast.AsyncFunctionDef):
        if not any(_is_component_decorator(dec) for dec in node.decorator_list):
            continue

        for stmt in node.body:
            for call in _iter_top_level_calls(stmt):
                func = call.func
                if isinstance(func, ast.Name) and func.id == "print":
                    errors.append(
                        f"UI 渲染期副作用 (UIX-10): {rel}:{call.lineno} @ft.component '{node.name}' "
                        f"顶层调用 print()。渲染必须为纯函数，副作用应移入 use_effect 或事件回调中。"
                    )
                elif isinstance(func, ast.Attribute) and func.attr in _LOG_METHODS:
                    val = func.value
                    if (isinstance(val, ast.Name) and "logger" in val.id.lower()) or (
                        isinstance(val, ast.Attribute) and "logger" in val.attr.lower()
                    ):
                        errors.append(
                            f"UI 渲染期副作用 (UIX-10): {rel}:{call.lineno} @ft.component '{node.name}' "
                            f"顶层调用 logger.{func.attr}()。渲染必须为纯函数，副作用日志应移入 use_effect 或事件回调中。"
                        )
    return errors


def check_no_component_render_side_effects() -> list[str]:
    """UIX-10: 扫描 ui/ 下 @ft.component 函数体顶层是否存在 logger/print 副作用。"""
    errors: list[str] = []
    target_dir = ROOT / "ui"
    if not target_dir.exists():
        return errors
    for p in _iter_py_files(target_dir):
        tree = _parse_module(p)
        errors.extend(_check_no_render_side_effects_in_tree(tree, p))
    return errors


# ============================================================================
# 存量指标红线（R20 / R21 / R24）的「指纹冻结 + 新增即阻断」基线（M5-1）
# ============================================================================

BASELINE_NAME = "redlines-baseline.json"
BASELINE_SCHEMA_VERSION = 2
_HISTORY_LIMIT = 20
_FROZEN_RULES: tuple[str, ...] = ("R20", "R21", "R24", "R4_sql")
_LEGACY_RULES: tuple[str, ...] = ("R20", "R21", "R24")
_RULE_TITLES: dict[str, str] = {
    "R20": "单位未核对",
    "R21": "缺失值伪装",
    "R24": "时点正确性",
    "R4_sql": "f-string/拼接 SQL",
}
_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{16}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_ABSOLUTE_PATH_RE = re.compile(r"^(?:[A-Za-z]:|[\\/])")
_HISTORY_KINDS = frozenset({"bootstrap", "bootstrap_rule", "shrink", "grow"})
# 行内豁免：`# noqa: R20 <reason>`（reason 必填）。锚定注释起始，`# # noqa:` 这类
# 「被注释掉的豁免」不命中；字符串 / 文档串里的 `#` 由词法器切分，不参与匹配。
_NOQA_REDLINE_RE = re.compile(r"#\s*noqa:\s*((?:R\d+)(?:\s*,\s*R\d+)*)\s*(?:[:：\-—]\s*)?(.*)$")


class RedlineBaselineError(RuntimeError):
    """存量基线不可信（缺失 / 损坏 / schema 不合规），由 main() 映射为 exit 2。"""


@dataclasses.dataclass(frozen=True)
class RedlineHit:
    """单条红线命中。

    指纹 = ``规则号 | 相对路径 | 命中形态 | 描述`` 的 SHA-256 前 16 位，**不含行号**：
    行号随无关改动漂移会让基线频繁失效，故仅用于展示；同一文件内同形态命中以计数
    （多次出现）表达，新增一次同形态命中即计数增加 → 阻断，删除一次 → 提示收缩。
    """

    rule: str
    path: str
    lineno: int
    kind: str
    detail: str

    @property
    def fingerprint(self) -> str:
        raw = f"{self.rule}|{self.path}|{self.kind}|{self.detail}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def render(self) -> str:
        return f"{self.path}:{self.lineno} {self.detail}"


def _rel_posix(path: Path) -> str:
    """相对 ROOT 的 POSIX 路径（指纹组成，消除 Windows 反斜杠/盘符差异）。"""
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _require_relative_path(value: object, label: str) -> str:
    """基线中的路径必须是非空相对 POSIX 路径（拒绝绝对路径 / 反斜杠，防跨环境指纹漂移）。"""
    if not isinstance(value, str) or not value.strip():
        raise RedlineBaselineError(f"{label} 必须为非空字符串，实际: {value!r}")
    if _ABSOLUTE_PATH_RE.match(value) or "\\" in value:
        raise RedlineBaselineError(f"{label} 必须为相对 POSIX 路径（不含盘符/反斜杠），实际: {value!r}")
    return value


def _require_int(value: object, label: str, *, minimum: int) -> int:
    """严格校验整数（``bool`` 是 ``int`` 子类，JSON 中的 true 不得当作计数）。"""
    if type(value) is not int or value < minimum:  # noqa: E721 - 刻意用 type(...) is 排除 bool
        raise RedlineBaselineError(f"{label} 必须为 >= {minimum} 的整数，实际: {value!r}")
    return value


def _validate_history_entry(entry: object) -> None:
    if not isinstance(entry, dict):
        raise RedlineBaselineError(f"history 条目必须为 JSON 对象，实际: {entry!r}")
    kind = entry.get("kind")
    if kind not in _HISTORY_KINDS:
        raise RedlineBaselineError(f"history 条目 kind 必须为 {'/'.join(sorted(_HISTORY_KINDS))}，实际: {kind!r}")
    at = entry.get("at")
    if not isinstance(at, str) or not at.strip():
        raise RedlineBaselineError("history 条目缺少非空 at 时间戳")
    if kind in {"grow", "bootstrap_rule"}:
        reason = entry.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise RedlineBaselineError(f"history({kind}) 缺少非空 reason（放宽容量的审批留痕）")
    if kind == "bootstrap_rule":
        rule = entry.get("rule")
        if rule not in _FROZEN_RULES:
            raise RedlineBaselineError(f"history(bootstrap_rule) 的 rule 必须为 {list(_FROZEN_RULES)}，实际: {rule!r}")
    if kind == "grow":
        rule = entry.get("rule")
        if rule not in _FROZEN_RULES:
            raise RedlineBaselineError(
                f"history(grow) 的 rule 必须为 {list(_FROZEN_RULES)}（扩增须按规则逐条登记，实际: {rule!r}）"
            )


def validate_baseline(data: object, label: str = BASELINE_NAME, *, allow_v1: bool = False) -> None:
    """校验基线结构，不合规即抛 RedlineBaselineError（fail-closed，不做部分容错）。

    ``allow_v1=True`` 仅用于读取 ``--base`` 指向的历史版本（v1 三规则、无 ``baseline_commit``），
    供 v1 → v2 迁移期兼容判定；HEAD 侧基线一律要求 v2（四规则 + ``baseline_commit``）。
    """
    if not isinstance(data, dict):
        raise RedlineBaselineError(f"基线根节点必须为 JSON 对象（{label}），实际: {type(data).__name__}")
    version = data.get("schema_version")
    if allow_v1 and type(version) is int and version == 1:
        expected_rules = _LEGACY_RULES
        require_commit = False
    elif type(version) is int and version == BASELINE_SCHEMA_VERSION:
        expected_rules = _FROZEN_RULES
        require_commit = True
    else:
        raise RedlineBaselineError(
            f"schema_version 必须为 {BASELINE_SCHEMA_VERSION}"
            f"{'（历史版本可为 1）' if allow_v1 else ''}（{label}），实际: {version!r}"
        )
    rules = data.get("rules")
    if not isinstance(rules, dict):
        raise RedlineBaselineError(f"基线缺少 rules 对象（{label}）")
    unknown = sorted(set(rules) - set(expected_rules))
    if unknown:
        raise RedlineBaselineError(f"基线含未登记规则 {unknown}（{label}；只允许 {list(expected_rules)}）")
    missing = sorted(set(expected_rules) - set(rules))
    if missing:
        raise RedlineBaselineError(f"基线缺失规则块 {missing}（{label}；规则必须全部显式登记，含空块）")
    for rule in expected_rules:
        block = rules[rule]
        if not isinstance(block, dict):
            raise RedlineBaselineError(f"rules.{rule} 必须为 JSON 对象（{label}）")
        total = _require_int(block.get("count"), f"rules.{rule}.count", minimum=0)
        entries = block.get("entries")
        if not isinstance(entries, list):
            raise RedlineBaselineError(f"rules.{rule}.entries 必须为 JSON 数组（{label}）")
        seen: set[str] = set()
        counted = 0
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise RedlineBaselineError(f"rules.{rule}.entries[{index}] 必须为 JSON 对象（{label}）")
            fingerprint = entry.get("fingerprint")
            if not isinstance(fingerprint, str) or _FINGERPRINT_RE.fullmatch(fingerprint) is None:
                raise RedlineBaselineError(
                    f"rules.{rule}.entries[{index}].fingerprint 必须为 16 位小写十六进制（{label}）"
                )
            if fingerprint in seen:
                raise RedlineBaselineError(f"rules.{rule} 指纹重复 {fingerprint}（{label}；同形态命中须合并计数）")
            seen.add(fingerprint)
            _require_relative_path(entry.get("path"), f"rules.{rule}.entries[{index}].path")
            if not isinstance(entry.get("kind"), str) or not str(entry.get("kind")).strip():
                raise RedlineBaselineError(f"rules.{rule}.entries[{index}].kind 必须为非空字符串（{label}）")
            if not isinstance(entry.get("detail"), str) or not str(entry.get("detail")).strip():
                raise RedlineBaselineError(f"rules.{rule}.entries[{index}].detail 必须为非空字符串（{label}）")
            counted += _require_int(entry.get("count"), f"rules.{rule}.entries[{index}].count", minimum=1)
        if counted != total:
            raise RedlineBaselineError(f"rules.{rule}.count({total}) != 条目 count 之和({counted})（{label}）")
    if require_commit:
        commit = data.get("baseline_commit")
        if not isinstance(commit, str) or _COMMIT_SHA_RE.fullmatch(commit) is None:
            raise RedlineBaselineError(
                f"schema_version {BASELINE_SCHEMA_VERSION} 必须带 40 位小写十六进制 baseline_commit（{label}），"
                f"实际: {commit!r}"
            )
    history = data.get("history")
    if not isinstance(history, list):
        raise RedlineBaselineError(f"history 必须为 JSON 数组（{label}）")
    for entry in history:
        _validate_history_entry(entry)


def _counters_from_document(data: dict[str, typing.Any]) -> dict[str, collections.Counter[str]]:
    """把已校验的基线文档展开为 {规则: Counter(指纹 → 冻结次数)}。

    v1 历史文档没有 ``rules.R4_sql``，缺失规则视为空 Counter（迁移期兼容）。
    """
    counters: dict[str, collections.Counter[str]] = {}
    for rule in _FROZEN_RULES:
        counter: collections.Counter[str] = collections.Counter()
        block = data["rules"].get(rule)
        if isinstance(block, dict):
            for entry in block.get("entries", []):
                counter[entry["fingerprint"]] = entry["count"]
        counters[rule] = counter
    return counters


def _read_baseline_document(target: Path, *, allow_v1: bool = False) -> dict[str, typing.Any]:
    """读取并校验基线原始文档（写入模式需要 history，故保留完整结构）。"""
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise RedlineBaselineError(
            f"存量基线不可读（{target}）：{type(exc).__name__}；"
            "确属首次引入请运行 python scripts/check_redlines.py --write-baseline"
        ) from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RedlineBaselineError(f"存量基线不是合法 JSON（{target}）：{exc.msg}（第 {exc.lineno} 行）") from exc
    validate_baseline(data, str(target), allow_v1=allow_v1)
    return typing.cast(dict[str, typing.Any], data)


def _git_base_env() -> str:
    """``RATCHET_GIT_BASE``（CI 注入的可信改名基准）；未设置或全 0 时返回空串。"""
    value = (os.environ.get("RATCHET_GIT_BASE") or "").strip()
    if not value or value == "0" * 40:
        return ""
    return value


def _load_rename_map(local_document: dict[str, typing.Any] | None = None) -> dict[str, str]:
    """基线路径的 ``git diff -M50%`` 改名映射 ``旧路径 → 新路径``。

    - CI（``RATCHET_GIT_BASE`` 已注入）：基准版本的 ``baseline_commit`` 是 HEAD 祖先（且非全 0）
      时优先用它——跨 PR 未写回窗口（PR-A 的 ``git mv`` 已合入、自动写回 PR 未合并）里
      ``RATCHET_GIT_BASE``（merge-base / before）已在改名之后，只按它会返回空映射而丢失改名
      继承（P2-2）；否则回退 ``RATCHET_GIT_BASE`` 自身。squash / rebase 导致锚点陈旧时只告警、
      不再阻断（否则修复 PR 会被 base 侧旧锚点永久死锁）；
    - 本地 pre-commit（未注入）：若工作区基线为 v2 则取其 ``baseline_commit``，v1 回退为
      ``HEAD``；比较到 index（``--cached``），尚未提交的 staged ``git mv`` 同样被继承。
      rebase 等历史重写导致锚点不再是 HEAD 祖先时降级为 HEAD 并告警（本地不阻断提交）。

    入口先校验 ``HEAD`` 可解析：非 Git 解压快照 / 空仓 / ``GIT_DIR`` 指向错误时无改名可得，
    直接返回空映射（与 ``_resolve_head_sha``「非 Git 快照改名映射自动跳过」契约一致）——
    否则基线里非全 0 的 ``baseline_commit`` 会让锚点非空、跳过降级分支，随后 ``git diff``
    崩溃（P1-6）。显式注入的 ``RATCHET_GIT_BASE`` 仍先经 ``verify_rev`` fail-closed：那是
    CI 环境自身可解析性问题，不得被静默降级为「无改名」。
    """
    try:
        env_base = _git_base_env()
        if env_base:
            ratchet_common.verify_rev(env_base)
            anchor = env_base
            text = ratchet_common.file_text_in_rev(env_base, BASELINE_NAME)
            if text is not None:
                try:
                    raw = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise RedlineBaselineError(f"{env_base}:{BASELINE_NAME} 不是合法 JSON: {exc}") from exc
                if isinstance(raw, dict) and raw.get("schema_version") == BASELINE_SCHEMA_VERSION:
                    commit = raw.get("baseline_commit")
                    if isinstance(commit, str) and _COMMIT_SHA_RE.fullmatch(commit) and commit.strip("0"):
                        if ratchet_common.run_git("merge-base", "--is-ancestor", commit, "HEAD").returncode == 0:
                            anchor = commit
                        else:
                            print(
                                f"[WARN] 基线 baseline_commit {commit[:12]}… 不是 HEAD 祖先"
                                f"（squash/rebase 历史重写），改名继承改用 {env_base[:12]}… 为基准",
                                file=sys.stderr,
                            )
            return ratchet_common.detect_git_renames(anchor)
        if ratchet_common.run_git("rev-parse", "--verify", "--quiet", "HEAD").returncode != 0:
            return {}  # 非 Git 环境（解压快照）/ 空仓：无改名可得，路径按原样比较
        anchor = ""
        if local_document is not None and local_document.get("schema_version") == BASELINE_SCHEMA_VERSION:
            value = local_document.get("baseline_commit")
            if isinstance(value, str) and _COMMIT_SHA_RE.fullmatch(value) and value.strip("0"):
                anchor = value
        if not anchor:
            anchor = "HEAD"
        if anchor != "HEAD" and ratchet_common.run_git("merge-base", "--is-ancestor", anchor, "HEAD").returncode != 0:
            print(
                f"[WARN] 基线 baseline_commit {anchor[:12]}… 不是 HEAD 祖先（rebase 后历史重写），"
                "本次以 HEAD 为改名基准",
                file=sys.stderr,
            )
            anchor = "HEAD"
        return ratchet_common.detect_git_renames(anchor, cached=True)
    except ratchet_common.RatchetError as exc:
        raise RedlineBaselineError(f"改名映射计算失败: {exc}") from exc


def _migrate_entries(
    rule: str, entries: list[dict[str, typing.Any]], renames: dict[str, str]
) -> list[dict[str, typing.Any]]:
    """按 ``git mv`` 映射迁移基线条目路径并重算指纹；冲突（多旧路径并入同一新路径）合并计数。"""
    grouped: dict[str, dict[str, typing.Any]] = {}
    for entry in entries:
        old_path = str(entry["path"])
        new_path = renames.get(old_path, old_path)
        fingerprint = (
            str(entry["fingerprint"])
            if new_path == old_path
            else RedlineHit(rule, new_path, 1, str(entry["kind"]), str(entry["detail"])).fingerprint
        )
        existing = grouped.get(fingerprint)
        if existing is None:
            grouped[fingerprint] = {**entry, "path": new_path, "fingerprint": fingerprint}
        else:
            existing["count"] = int(existing["count"]) + int(entry["count"])
    return [grouped[key] for key in sorted(grouped)]


def _document_with_renames(document: dict[str, typing.Any], renames: dict[str, str]) -> dict[str, typing.Any]:
    """把基线文档的条目按改名映射迁移后的等价文档（不改原对象）。"""
    if not renames:
        return document
    rules: dict[str, typing.Any] = {}
    for rule, block in document["rules"].items():
        entries = _migrate_entries(rule, list(block.get("entries", [])), renames)
        rules[rule] = {"count": sum(int(entry["count"]) for entry in entries), "entries": entries}
    return {**document, "rules": rules}


def load_baseline(path: Path | None = None) -> dict[str, collections.Counter[str]]:
    """读取存量基线（路径已按 ``git mv`` 迁移）；默认路径在 ``_scan_context()`` 生命周期内只读一次。

    缺失 / 损坏 / schema 不合规一律抛 RedlineBaselineError：不得静默降级为「全部放行」
    （新增违规漏过）或「全部阻断」（存量误报阻断所有 PR）。
    """
    ctx = _SCAN_CONTEXT.get()
    if path is None and ctx is not None and ctx.baseline is not None:
        return ctx.baseline
    document = _read_baseline_document(path if path is not None else _baseline_path())
    counters = _counters_from_document(_document_with_renames(document, _load_rename_map(document)))
    if path is None and ctx is not None:
        ctx.baseline = counters
    return counters


def _comment_map(path: Path) -> dict[int, tuple[str, bool]]:
    """按行缓存词法注释：行号 → (注释文本, 是否独占注释行)。

    注释由词法器切分，字符串 / 文档串里的 `#` 不会被误当作注释；``is_standalone``
    用于区分「紧邻上一行的独立注释」与「上一行语句的行尾注释」。
    缓存随 ``_scan_context()`` 运行级存活，退出即清空（R7：不跨运行串味）。
    异常消息只含路径与异常类型（不打印源码内容）。
    """
    ctx = _SCAN_CONTEXT.get()
    if ctx is not None:
        cached = ctx.comments.get(path)
        if cached is not None:
            return cached
    try:
        source = path.read_text(encoding="utf-8")
        lines = source.splitlines()
        comments: dict[int, tuple[str, bool]] = {}
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type != tokenize.COMMENT:
                continue
            lineno = tok.start[0]
            line_text = lines[lineno - 1] if 0 < lineno <= len(lines) else ""
            comments[lineno] = (tok.string, line_text.strip() == tok.string.strip())
    except (OSError, UnicodeDecodeError, tokenize.TokenError) as exc:
        raise ScanInputError(f"无法读取扫描输入 {path}: {type(exc).__name__}") from exc
    if ctx is not None:
        ctx.comments[path] = comments
    return comments


def _noqa_status(path: Path, lineno: int, rule: str) -> tuple[str, str]:
    """判定命中行是否带 ``# noqa: <rule> <reason>``。

    返回 ``("exempt", reason)`` / ``("missing_reason", "")`` / ``("none", "")``。
    容忍同行尾注释与紧邻上一行的独占注释（上一行的行尾注释属于上一行语句，不作依据）。
    """
    comments = _comment_map(path)
    for candidate in (lineno, lineno - 1):
        entry = comments.get(candidate)
        if entry is None:
            continue
        text, standalone = entry
        if candidate == lineno - 1 and not standalone:
            continue
        match = _NOQA_REDLINE_RE.match(text.strip())
        if match is None:
            continue
        if rule not in {item.strip() for item in match.group(1).split(",")}:
            continue
        reason = match.group(2).strip()
        if not reason:
            return "missing_reason", ""
        return "exempt", reason
    return "none", ""


def _split_noqa(rule: str, hits: list[RedlineHit]) -> tuple[list[RedlineHit], list[str]]:
    """应用行内豁免：带 reason 的 `# noqa: <rule>` 剔除命中；缺 reason 反判为违规。"""
    kept: list[RedlineHit] = []
    errors: list[str] = []
    for hit in hits:
        status, _reason = _noqa_status(ROOT / hit.path, hit.lineno, rule)
        if status == "exempt":
            continue
        if status == "missing_reason":
            errors.append(
                f"{rule} 行内豁免缺少 reason: {hit.render()} 的 `# noqa: {rule}` 必须写明理由"
                f"（如 `# noqa: {rule} 同日截面用途，不参与跨期计算`）"
            )
            continue
        kept.append(hit)
    return kept, errors


def _frozen_rule_gate(rule: str, hits: list[RedlineHit], noqa_errors: list[str]) -> list[str]:
    """基线内命中 → ``[FROZEN]`` 不阻断；基线外新命中 → 阻断错误；基线内已消失 → 提示收缩。

    冻结的是「检测命中的存在性」，不改变红线语义：R21 的缺失值伪装冻结条目仍是待整改项，
    新增伪装（含同文件同形态的重复出现，计数增加即视为新增）照常阻断。
    """
    frozen_expected = load_baseline()[rule]
    seen: collections.Counter[str] = collections.Counter(hit.fingerprint for hit in hits)
    new_counts = seen - frozen_expected
    vanished = frozen_expected - seen
    frozen = seen & frozen_expected
    title = _RULE_TITLES[rule]

    errors: list[str] = list(noqa_errors)
    if new_counts:
        errors.append(
            f"{rule} {title}: 新增 {sum(new_counts.values())} 处未冻结命中"
            "（redlines-baseline.json 冻结白名单之外，必须修复或加行内豁免）"
        )
        remaining = collections.Counter(new_counts)
        for hit in hits:
            if remaining[hit.fingerprint] <= 0:
                continue
            remaining[hit.fingerprint] -= 1
            errors.append(f"{rule} 新增: {hit.render()}")

    if frozen:
        print(
            f"[FROZEN] {rule} {title}: {sum(frozen.values())} 处存量命中"
            f"（{BASELINE_NAME} 冻结，不阻断；存量仍须按红线整改）",
            file=sys.stderr,
        )
        remaining_frozen = collections.Counter(frozen)
        for hit in hits:
            if remaining_frozen[hit.fingerprint] <= 0:
                continue
            remaining_frozen[hit.fingerprint] -= 1
            print(f"  - {hit.render()}", file=sys.stderr)

    if vanished:
        print(
            f"[WARN] {rule} {title}: 基线中 {sum(vanished.values())} 处命中已不再出现，"
            "可运行 python scripts/check_redlines.py --prune-baseline 收缩基线（不阻断）",
            file=sys.stderr,
        )
    return errors


def _baseline_entries(hits: list[RedlineHit]) -> list[dict[str, object]]:
    """把命中收敛为基线条目（同指纹合并计数，按指纹排序保证可复现）。"""
    groups: dict[str, dict[str, object]] = {}
    for hit in hits:
        fingerprint = hit.fingerprint
        entry = groups.get(fingerprint)
        if entry is None:
            groups[fingerprint] = {
                "fingerprint": fingerprint,
                "path": hit.path,
                "kind": hit.kind,
                "detail": hit.detail,
                "count": 1,
            }
        else:
            entry["count"] = typing.cast(int, entry["count"]) + 1
    return [groups[key] for key in sorted(groups)]


def _collect_hits_by_rule() -> tuple[dict[str, list[RedlineHit]], list[str]]:
    """收集三条规则的命中（已应用行内豁免），返回 (按规则命中, 豁免缺 reason 的错误)。"""
    hits_by_rule: dict[str, list[RedlineHit]] = {}
    noqa_errors: list[str] = []
    for rule, collector in (
        ("R20", _collect_R20_hits),
        ("R21", _collect_R21_hits),
        ("R24", _collect_R24_hits),
    ):
        hits, errors = collector()
        hits_by_rule[rule] = hits
        noqa_errors.extend(errors)
    return hits_by_rule, noqa_errors


# ============================================================================
# R20 单位核对：策略/回测中已知金额/数量列裸数值比较
# ============================================================================

# 已知单位列（与 scripts/prototype_business_redlines.py 保持一致；权威单位元数据正本为
# data/constants.py 的 HSGT_COLUMN_UNITS / TOP_LIST_COLUMN_UNITS）：
#   HIGH：有明确单位元数据声明（百万/元/万元）且阈值参数隐含单位的列，裸比较几乎必然
#         量纲错误（DATA-01 北向资金错 100 倍 / DATA-02 龙虎榜错 10000 倍）→ 直判
#   LOW：单位含义随上下文变的列（回测撮合中常为单位一致的合法比较）→ 需人工复核
_KNOWN_UNIT_COLUMNS_HIGH = frozenset({"north_money", "net_amount"})
_KNOWN_UNIT_COLUMNS_LOW = frozenset({"amount", "total_mv", "circ_mv", "vol"})
_KNOWN_UNIT_COLUMNS_ALL = _KNOWN_UNIT_COLUMNS_HIGH | _KNOWN_UNIT_COLUMNS_LOW

# R20 统一换算入口（经此换算后的阈值与列直接比较属合规）
_R20_CONVERSION_FUNCS = frozenset({"threshold_in_data_unit", "get_column_unit", "get_column_unit_source"})


def _is_conversion_call(node: ast.AST) -> bool:
    """判断表达式是否为 R20 统一换算入口调用（threshold_in_data_unit 等）。"""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in _R20_CONVERSION_FUNCS
    if isinstance(func, ast.Attribute):
        return func.attr in _R20_CONVERSION_FUNCS
    return False


def _collect_converted_names(facts: _FileFacts) -> set[str]:
    """收集函数作用域内由换算调用赋值的变量名。

    已换算阈值通常先赋值给变量（如 ``mv_threshold = threshold_in_data_unit(...)``）再与列比较；
    若不追踪该形态，报告模式会把已换算比较误判为裸比较——这是 AST 原型误报率高的根因。
    仅做函数内简单作用域追踪（Assign/AnnAssign 的 Name 目标），不追踪属性流/跨函数流
    （报告模式可接受轻微过度豁免，换取低误报率）。
    """
    converted: set[str] = set()
    for node in facts.of_any(ast.FunctionDef, ast.AsyncFunctionDef):
        for stmt in ast.walk(node):
            if isinstance(stmt, ast.Assign) and _is_conversion_call(stmt.value):
                targets = stmt.targets
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None and _is_conversion_call(stmt.value):
                targets = [stmt.target]
            else:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    converted.add(target.id)
    return converted


def _extract_unit_column(node: ast.AST) -> str | None:
    """从比较侧表达式提取已知单位列名。

    形态 A：``pl.col("col")`` / ``x.col("col")`` —— HIGH/LOW 均识别（列引用明确）。
    形态 B：变量名含 HIGH 列名（如 north_money_val 承载列值）—— 仅 HIGH 列；
    LOW 列名短（vol/amount）与 volume/vol_ratio 等无关变量冲突，变量名推断会误报。
    """
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "col":
        if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            col = node.args[0].value
            return col if col in _KNOWN_UNIT_COLUMNS_ALL else None
        return None
    if isinstance(node, ast.Name):
        for col in _KNOWN_UNIT_COLUMNS_HIGH:
            if col in node.id:
                return col
        return None
    return None


class _R20UnitCompareVisitor(ast.NodeVisitor):
    """R20 报告模式：检测已知单位列参与大小比较且未显式单位换算的节点。

    命中收集 (lineno, col, detail) 到 self.hits。判定规则（窄规则，控制误报）：
    - 仅大小比较（Lt/LtE/Gt/GtE）；==/!= 不构成量纲错误
    - 豁免：任一其他比较侧为 换算调用 / 已换算变量 / 字面量 0（健全性检查）/ 计算表达式
    - HIGH 列：对侧为 非 0 裸数值字面量 或 未换算变量（DATA-01/02 形态）→ 报警
    - LOW 列：仅对侧为 非 0 裸数值字面量 → 报警（变量对侧无法区分已换算/裸值，不报）
    """

    def __init__(self, converted_names: set[str]) -> None:
        super().__init__()
        self._converted = converted_names
        self.hits: list[tuple[int, str, str]] = []

    def visit_Compare(self, node: ast.Compare) -> None:
        if not any(isinstance(o, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for o in node.ops):
            return
        for side in (node.left, *node.comparators):
            col = _extract_unit_column(side)
            if col is None:
                continue
            reason = self._evaluate(side, node, col)
            if reason is not None:
                self.hits.append((node.lineno, col, reason))

    def _evaluate(self, side: ast.AST, node: ast.Compare, col: str) -> str | None:
        others = node.comparators if side is node.left else [node.left]
        if any(self._is_exempt(other) for other in others):
            return None
        for other in others:
            if isinstance(other, ast.Constant) and isinstance(other.value, (int, float)) and other.value != 0:
                return f"列 {col!r} 与裸数值 {other.value!r} 比较（未显式单位换算）"
        if col in _KNOWN_UNIT_COLUMNS_HIGH and any(isinstance(other, ast.Name) for other in others):
            return f"列 {col!r} 承载变量与未换算变量比较（DATA-01/02 形态，未显式单位换算）"
        return None

    def _is_exempt(self, other: ast.AST) -> bool:
        """判断对侧是否豁免：换算调用 / 计算表达式 / 字面量 0 / 已换算变量。"""
        if _is_conversion_call(other):
            return True
        if isinstance(other, ast.Call):
            return True  # 计算表达式（列运算等），单位不可断言
        if isinstance(other, ast.Constant) and isinstance(other.value, (int, float)) and other.value == 0:
            return True  # 字面量 0 健全性检查（如 total_mv > 0）
        return isinstance(other, ast.Name) and other.id in self._converted  # 已换算阈值变量


def _R20_hit_tuples(tree: ast.Module, facts: _FileFacts) -> list[tuple[int, str, str]]:
    """纯函数：R20 命中 (lineno, kind, detail) 列表（消息与指纹共用同一结果）。

    ``_R20UnitCompareVisitor`` 保留自身深度优先遍历（命中顺序依赖 DFS，且判定需要
    Compare 节点的原始树位置）；``facts`` 只用于「函数体 → 已换算变量名」的收集。
    """
    visitor = _R20UnitCompareVisitor(_collect_converted_names(facts))
    visitor.visit(tree)
    return [(lineno, "unit_compare", detail) for lineno, _col, detail in visitor.hits]


def _check_R20_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：检查 AST 中已知单位列裸数值大小比较（R20）。"""
    try:
        rel = source_path.relative_to(ROOT)
    except ValueError:
        # 契约测试用临时文件构造 AST（不在 ROOT 下），fallback 到绝对路径显示
        rel = source_path
    facts = _facts_for(tree, source_path)
    return [f"R20 单位未核对: {rel}:{lineno} {detail}" for lineno, _kind, detail in _R20_hit_tuples(tree, facts)]


def _collect_R20_hits() -> tuple[list[RedlineHit], list[str]]:
    """扫描 strategies/ 下已知单位列裸数值比较，返回 (命中, 行内豁免缺 reason 的错误)。"""
    hits: list[RedlineHit] = []
    target_dir = ROOT / "strategies"
    if not target_dir.exists():
        return hits, []
    for p in _iter_py_files(target_dir):
        tree = _parse_module(p)
        rel = _rel_posix(p)
        for lineno, kind, detail in _R20_hit_tuples(tree, _facts_for(tree, p)):
            hits.append(RedlineHit("R20", rel, lineno, kind, detail))
    return _split_noqa("R20", hits)


def check_R20() -> list[str]:
    """R20（存量指纹冻结 + 新增即阻断）：扫描 strategies/ 下已知单位列裸数值比较。

    基线内命中以 ``[FROZEN]`` 输出且不阻断（存量误报不阻塞日常 PR），基线外新命中阻断。
    语义与扫描范围见 docs/governance/redlines.yml R20（统一入口 threshold_in_data_unit()）。
    返回阻断错误列表（空即通过）。
    """
    return _frozen_rule_gate("R20", *_collect_R20_hits())


# ============================================================================
# R24 时点正确性：策略/回测中使用「当前快照」维度
# ============================================================================

# 「当前快照」维度 = 无生效日期（effective date）主键、只能表达「今天所知」的维度表，
# 在历史区间回测/选股中直接使用即前视候选（正本语义见 docs/patterns/backtest-correctness.md，
# 表结构证据见 data/persistence/models.py 与 review03 DAT-08②）。
_R24_SNAPSHOT_TABLES = frozenset(
    {
        "sw_industry_member",  # 申万行业成员（全局快照，主键不含日期）
        "sw_industry_classify",  # 申万行业分类（全局快照）
        "index_member_all",  # 指数成分（全局快照）
    }
)
# 上述维度表的 ORM 类名（策略层直接引用 ORM 类亦为候选）
_R24_SNAPSHOT_CLASSES = frozenset({"SwIndustryMember", "SwIndustryClassify", "IndexMemberAll"})
# 承载「当前快照」行业维度的列名/上下文字典键（由上述快照表派生，无生效日期）
_R24_SNAPSHOT_FIELDS = frozenset({"industry_sw_l2", "sw_industry"})


def _R24_hit_tuples(facts: _FileFacts) -> list[tuple[int, str, str]]:
    """纯函数：R24 命中 (lineno, kind, detail) 列表（消息与指纹共用同一结果）。"""
    hits: list[tuple[int, str, str]] = []
    for node in facts.of_any(ast.Constant, ast.Name):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in _R24_SNAPSHOT_TABLES:
                hits.append(
                    (
                        node.lineno,
                        "snapshot_table",
                        f"引用无生效日期的快照维度表 {node.value!r}"
                        f"（历史区间计算中直接使用即前视；须改用带生效日期的维度表或显式声明「当期近似」）",
                    )
                )
            elif node.value in _R24_SNAPSHOT_FIELDS:
                hits.append(
                    (
                        node.lineno,
                        "snapshot_field",
                        f"引用当前快照行业维度 {node.value!r}"
                        f"（确认是否参与跨期历史区间计算；是则须带生效日期或标注「当期近似」）",
                    )
                )
        elif isinstance(node, ast.Name) and node.id in _R24_SNAPSHOT_CLASSES:
            hits.append(
                (
                    node.lineno,
                    "snapshot_class",
                    f"引用无生效日期的快照维度 ORM 类 {node.id}"
                    f"（历史区间计算中直接使用即前视；须改用带生效日期的维度表或显式声明「当期近似」）",
                )
            )
    return hits


def _check_R24_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：检查 AST 中「当前快照」维度表/ORM 类/维度列的使用（R24）。

    命中为「需要人工确认取数时点」的候选，非确定违规：确认参与跨期历史区间计算即违规
    （应改用带生效日期的维度表，或显式声明「当期近似」并在结果中标注）；确认仅在同日截面 /
    已按 as_of 过滤的上下文中使用则放行。
    """
    try:
        rel = source_path.relative_to(ROOT)
    except ValueError:
        # 契约测试用临时文件构造 AST（不在 ROOT 下），fallback 到绝对路径显示
        rel = source_path
    facts = _facts_for(tree, source_path)
    return [f"R24 时点正确性: {rel}:{lineno} {detail}" for lineno, _kind, detail in _R24_hit_tuples(facts)]


def _collect_R24_hits() -> tuple[list[RedlineHit], list[str]]:
    """扫描 strategies/ 下对「当前快照」维度的使用，返回 (命中, 行内豁免缺 reason 的错误)。"""
    hits: list[RedlineHit] = []
    target_dir = ROOT / "strategies"
    if not target_dir.exists():
        return hits, []
    for p in _iter_py_files(target_dir):
        rel = _rel_posix(p)
        for lineno, kind, detail in _R24_hit_tuples(_facts_of_path(p)):
            hits.append(RedlineHit("R24", rel, lineno, kind, detail))
    return _split_noqa("R24", hits)


def check_R24() -> list[str]:
    """R24（存量指纹冻结 + 新增即阻断）：扫描 strategies/ 下对「当前快照」维度的使用。

    基线内命中 ``[FROZEN]`` 不阻断，基线外新命中阻断。统一判据：取数时点不得晚于被决策
    交易日（正本见 docs/patterns/backtest-correctness.md）。返回阻断错误列表（空即通过）。
    """
    return _frozen_rule_gate("R24", *_collect_R24_hits())


# ============================================================================
# R21 缺失值伪装：业务语义字段被填充 0 / 50 等合法具体值
# ============================================================================

# R21 扫描域与可行性原型 PrototypeScanner.SCAN_DIRS["R21"] 一致
# （score/ai_score/confidence 的填充点集中在策略层与服务层）
_R21_SCAN_DIRS = ("services", "strategies")


def _collect_R21_hits() -> tuple[list[RedlineHit], list[str]]:
    """扫描业务语义字段的伪装填充，返回 (命中, 行内豁免缺 reason 的错误)。

    检测逻辑复用可行性原型 scripts/prototype_business_redlines.py 的 MissingMaskingVisitor
    （单一实现，避免双实现漂移），覆盖 masking_assign（score / ai_score / confidence 被赋
    0 / 50，含三元 else 分支）与 masking_fillna_lowconf（fillna / fill 0 / 50）。
    """
    hits: list[RedlineHit] = []
    for sub in _R21_SCAN_DIRS:
        target_dir = ROOT / sub
        if not target_dir.exists():
            continue
        for p in _iter_py_files(target_dir):
            tree = _parse_module(p)
            rel = _rel_posix(p)
            visitor = MissingMaskingVisitor()
            visitor.cur_file = rel
            visitor.visit(tree)
            for hit in visitor.hits:
                lineno = hit.get("lineno")
                if type(lineno) is not int:
                    raise ScanInputError(f"R21 命中缺少行号（{rel}）")
                defect_id = hit.get("defect_id")
                tag = f" [{defect_id}]" if defect_id else ""
                hits.append(
                    RedlineHit(
                        "R21",
                        rel,
                        lineno,
                        str(hit.get("kind")),
                        f"{hit.get('detail')}{tag}",
                    )
                )
    return _split_noqa("R21", hits)


def check_R21() -> list[str]:
    """R21（存量指纹冻结 + 新增即阻断）：扫描业务语义字段被填充 0 / 50 的伪装赋值。

    基线内命中 ``[FROZEN]`` 不阻断，基线外新命中阻断。**冻结不等于合法化**：基线条目仍是
    待整改的「缺失值伪装」存量，新增伪装（含同文件同形态重复出现）照常阻断；正解仍是用
    None/哨兵表示缺失。返回阻断错误列表（空即通过）。
    """
    return _frozen_rule_gate("R21", *_collect_R21_hits())


# ============================================================================
# CLI 入口
# ============================================================================


def _run_checks() -> int:
    """运行全部红线检查，返回退出码。"""
    checks: list[tuple[str, list[str]]] = [
        ("R4 SQL 注入", check_R4()),
        ("R4 潜在 SQL 字面量", check_R4_literal_assignments()),
        ("R4 SQL 注入 (tests)", check_R4_in_tests()),
        ("R4 text(f) f-string SQL (DAT-08)", check_R4_text_fstring_sql()),
        ("R12 数据表未注册", check_R12()),
        ("R13 DAO 未注册", check_R13()),
        ("R14 策略未注册", check_R14()),
        ("R15 单例未注册", check_R15()),
        ("R16 UI 阻塞主循环 (VM 构造单例)", check_R16_vm_init_singleton_construction()),
        ("R_no_bare_ft_colors_in_ui", check_R_no_bare_ft_colors_in_ui()),
        ("R_no_bare_font_size_in_ui", check_R_no_bare_font_size_in_ui()),
        ("R_tushare_token_log", check_R_tushare_token_log()),
        ("R_lazy_import_whitelist", check_R_lazy_import_whitelist()),
        ("UI 渲染期副作用 (UIX-10)", check_no_component_render_side_effects()),
        ("R22 水位线单调性 (D3-m1)", check_R22()),
        # R20 / R21 / R24 / R4_sql：存量指纹冻结（[FROZEN] 不阻断）+ 基线外新增即阻断
        ("R20 单位核对 (存量冻结 + 新增阻断)", check_R20()),
        ("R21 缺失值伪装 (存量冻结 + 新增阻断)", check_R21()),
        ("R24 时点正确性 (存量冻结 + 新增阻断)", check_R24()),
        ("R4_sql f-string/拼接 SQL (存量冻结 + 新增阻断)", check_R4_fstring_sql()),
    ]
    all_errors: list[str] = []
    for _, errs in checks:
        all_errors.extend(errs)

    if all_errors:
        print("[FAIL] 红线自动化检查失败：", file=sys.stderr)
        for err in all_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(
        "[PASS] 红线自动化检查通过（R4/R12/R13/R14/R15/R16 + R_no_bare_ft_colors_in_ui + R_no_bare_font_size_in_ui + R_tushare_token_log + R_lazy_import_whitelist + R4 text(f) DAT-08 + UIX-10 渲染副作用 + R22 水位线单调性 + R20/R21/R24/R4_sql 存量冻结）"
    )
    return 0


# ============================================================================
# 静态快照（常驻 guard 产出、写回 job 消费）：5 份 *.json 共享同一 schema
# ============================================================================

SNAPSHOT_SCHEMA_VERSION = 1
SNAPSHOT_METRIC = "redlines"


def _collect_all_hits() -> tuple[dict[str, list[RedlineHit]], list[str]]:
    """全部冻结规则（R20/R21/R24/R4_sql）的命中与行内豁免缺 reason 错误。"""
    hits_by_rule, noqa_errors = _collect_hits_by_rule()
    r4_hits, r4_errors = _collect_R4_sql_hits()
    hits_by_rule["R4_sql"] = r4_hits
    return hits_by_rule, [*noqa_errors, *r4_errors]


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _resolve_head_sha() -> str:
    """当前 HEAD 提交 SHA；非 Git 环境（解压快照）返回全 0（schema 仍合法，改名映射自动跳过）。"""
    try:
        result = ratchet_common.run_git("rev-parse", "HEAD")
    except ratchet_common.RatchetError as exc:
        raise RedlineBaselineError(f"无法解析 HEAD: {exc}") from exc
    sha = result.stdout.strip()
    if result.returncode != 0 or _COMMIT_SHA_RE.fullmatch(sha) is None:
        return "0" * 40
    return sha


def _rules_payload(hits_by_rule: dict[str, list[RedlineHit]]) -> dict[str, object]:
    """把各规则命中收敛为基线 ``rules`` 负载（同指纹合并计数，按指纹排序）。"""
    payload: dict[str, object] = {}
    for rule in _FROZEN_RULES:
        entries = _baseline_entries(hits_by_rule.get(rule, []))
        count = sum(typing.cast(int, entry["count"]) for entry in entries)
        payload[rule] = {"count": count, "entries": entries}
    return payload


def _dump_snapshot(args: argparse.Namespace) -> int:
    """默认门禁通过后落盘静态快照（供 ``coverage-ratchet-update`` 零重扫收缩）。"""
    hits_by_rule, noqa_errors = _collect_all_hits()
    if noqa_errors:
        print("[FAIL] 行内豁免缺少 reason，拒绝产出快照：", file=sys.stderr)
        for err in noqa_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    try:
        tree_sha = ratchet_common.compute_source_tree_sha("HEAD", "python")
    except ratchet_common.RatchetError as exc:
        raise RedlineBaselineError(f"计算 HEAD 源码树指纹失败: {exc}") from exc
    pyproject = ROOT / "pyproject.toml"
    document = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "metric": SNAPSHOT_METRIC,
        "source_sha": (args.source_sha or "").strip() or _resolve_head_sha(),
        "source_tree_sha": tree_sha,
        "pyproject_sha256": _sha256_file(pyproject) if pyproject.is_file() else "",
        "data": {"rules": _rules_payload(hits_by_rule)},
    }
    target: Path = args.dump_snapshot
    ratchet_common.atomic_write_text(target, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    print(f"静态快照已写入 {target}（metric={SNAPSHOT_METRIC}，源码树 {tree_sha[:12]}…）")
    return 0


def _load_snapshot(path: Path, metric: str = SNAPSHOT_METRIC) -> dict[str, typing.Any]:
    """读取常驻 guard 产出的静态快照（schema / metric 不合规 fail-closed）。"""
    if not path.is_file():
        raise RedlineBaselineError(f"静态快照不存在: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RedlineBaselineError(f"{path} 不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise RedlineBaselineError(f"{path} 根节点必须为 JSON 对象")
    if data.get("schema_version") != SNAPSHOT_SCHEMA_VERSION or data.get("metric") != metric:
        raise RedlineBaselineError(
            f"{path} 不是 {metric} 快照（schema_version={data.get('schema_version')!r}，metric={data.get('metric')!r}）"
        )
    payload = data.get("data")
    if not isinstance(payload, dict):
        raise RedlineBaselineError(f"{path} 缺少 data")
    if metric == SNAPSHOT_METRIC and not isinstance(payload.get("rules"), dict):
        raise RedlineBaselineError(f"{path} 缺少 data.rules")
    return data


def _snapshot_stale_reasons(snapshot: dict[str, typing.Any], args: argparse.Namespace) -> list[str]:
    """快照与写回目标的新鲜度差异（非空即安全跳过，绝不写入陈旧快照）。

    P1-1：新鲜度唯一依据是源码树指纹 + ``pyproject.toml`` 指纹；``--expected-sha`` 只做
    ``baseline_commit`` 审计锚（格式仍校验），不参与「能否写盘」——纯文档 PR 合入后 commit
    前进但源码树不变，用 commit 做门会把合法收缩全部误跳过。
    """
    problems: list[str] = []
    expected_sha = (args.expected_sha or "").strip()
    if expected_sha and _COMMIT_SHA_RE.fullmatch(expected_sha) is None:
        raise RedlineBaselineError(f"--expected-sha 必须为 40 位小写十六进制，实际: {expected_sha!r}")
    expected_tree = (args.expected_tree_sha or "").strip()
    if expected_tree:
        if re.fullmatch(r"[0-9a-f]{64}", expected_tree) is None:
            raise RedlineBaselineError(f"--expected-tree-sha 必须为 64 位小写十六进制，实际: {expected_tree!r}")
        if snapshot.get("source_tree_sha") != expected_tree:
            problems.append(
                f"快照 source_tree_sha {str(snapshot.get('source_tree_sha'))[:12]}… != 目标 {expected_tree[:12]}…"
            )
    pyproject = ROOT / "pyproject.toml"
    if pyproject.is_file() and snapshot.get("pyproject_sha256") != _sha256_file(pyproject):
        problems.append("快照 pyproject_sha256 与当前 pyproject.toml 不一致")
    return problems


def _included_from_snapshot(
    previous: dict[str, typing.Any],
    snapshot: dict[str, typing.Any],
    renames: dict[str, str],
) -> dict[str, list[RedlineHit]]:
    """按快照的「仍存在的指纹」收缩基线（计数取 previous 与快照的单调 min）。"""
    migrated = _document_with_renames(previous, renames)
    snapshot_rules = typing.cast(dict[str, typing.Any], snapshot["data"]["rules"])
    included: dict[str, list[RedlineHit]] = {}
    for rule in _FROZEN_RULES:
        block = migrated["rules"].get(rule) or {"entries": []}
        snap_block = snapshot_rules.get(rule)
        snap_counts: collections.Counter[str] = collections.Counter()
        if isinstance(snap_block, dict):
            for entry in snap_block.get("entries", []):
                snap_counts[str(entry["fingerprint"])] = int(entry["count"])
        hits: list[RedlineHit] = []
        for entry in block.get("entries", []):
            fingerprint = str(entry["fingerprint"])
            count = min(int(entry["count"]), snap_counts.get(fingerprint, 0))
            if count <= 0:
                continue
            hit = RedlineHit(rule, str(entry["path"]), 1, str(entry["kind"]), str(entry["detail"]))
            hits.extend([hit] * count)
        included[rule] = hits
    return included


def _run_write_baseline(args: argparse.Namespace, *, prune_only: bool) -> int:
    """写入 / 收缩存量基线（显式、一次性入口；扩增须 ``--allow-growth --reason``）。

    ``--prune-baseline`` 幂等：收缩结果与当前 ``rules`` 完全一致（0 条清除 / 0 条迁键）时
    不更新 ``updated_at``、不追加 ``history``、不写盘。支持 ``--snapshot`` 消费常驻 guard
    产出的静态快照（新鲜度按源码树 + ``pyproject`` 指纹校验后零重扫收缩，``--expected-sha``
    只作 ``baseline_commit`` 审计锚）。
    """
    target: Path = args.baseline if args.baseline is not None else _baseline_path()
    previous = _read_baseline_document(target, allow_v1=True) if target.is_file() else None
    if prune_only and previous is None:
        print(f"[FAIL] --prune-baseline 需要已存在的基线文件：{target}", file=sys.stderr)
        return 1

    snapshot: dict[str, typing.Any] | None = None
    if args.snapshot is not None:
        snapshot = _load_snapshot(args.snapshot)
        stale = _snapshot_stale_reasons(snapshot, args)
        if stale:
            print("::warning::红线静态快照与目标源码树不一致，安全跳过收缩：" + "；".join(stale))
            return 0

    renames = _load_rename_map(previous)
    if snapshot is not None and previous is not None:
        included = _included_from_snapshot(previous, snapshot, renames)
        growth: dict[str, int] = {}
    else:
        hits_by_rule, noqa_errors = _collect_all_hits()
        if noqa_errors:
            print("[FAIL] 行内豁免缺少 reason，拒绝写入基线（先修正注释）：", file=sys.stderr)
            for err in noqa_errors:
                print(f"  - {err}", file=sys.stderr)
            return 1
        # 基线侧按改名映射迁移（live 命中的路径已是新路径，无需反向映射）
        previous_counters = (
            _counters_from_document(_document_with_renames(previous, renames)) if previous is not None else None
        )
        included = {}
        growth = {}
        for rule in _FROZEN_RULES:
            if prune_only:
                known = previous_counters[rule] if previous_counters is not None else collections.Counter()
                included[rule] = [hit for hit in hits_by_rule.get(rule, []) if hit.fingerprint in known]
                continue
            included[rule] = hits_by_rule.get(rule, [])
            if previous_counters is None:
                continue  # bootstrap：首次生成基线不构成「扩增」
            seen = collections.Counter(hit.fingerprint for hit in included[rule])
            added = sum((seen - previous_counters[rule]).values())
            if added:
                growth[rule] = added

    if growth and not (args.allow_growth and args.reason.strip()):
        print(
            "[FAIL] 基线出现扩增项，拒绝写入（防止把新增违规「洗白」为存量）："
            + "，".join(f"{rule} +{count}" for rule, count in growth.items()),
            file=sys.stderr,
        )
        print(
            "确属人工确认的合法例外，请改用行内 `# noqa: <规则> <理由>`；"
            '确需扩增须 --write-baseline --allow-growth --reason "<理由>"，并在 PR 中经 CODEOWNERS 评审',
            file=sys.stderr,
        )
        return 1

    rules_payload = _rules_payload(included)
    previous_is_v2 = previous is not None and previous.get("schema_version") == BASELINE_SCHEMA_VERSION
    if previous is not None and previous_is_v2 and rules_payload == previous["rules"]:
        print(f"基线无实质变化，不写盘（{target}）")
        return 0

    now = args.now or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if previous is None:
        history: list[object] = []
        kind = "bootstrap"
    else:
        history = list(previous["history"])
        kind = "grow" if growth else "shrink"
    # 锚点只由 main 写回提供（显式 --expected-sha 或快照自带 source_sha，即真实实测提交）：
    # 分支 HEAD 在 squash 合并后必然不再是 main 祖先，固化它只会制造陈旧锚点并让所有 PR 在
    # base 侧读取到失效锚点；无锚写全 0，运行时按 RATCHET_GIT_BASE（CI）/ HEAD（本地）解析。
    expected_sha = (args.expected_sha or "").strip()
    snapshot_source_sha = snapshot.get("source_sha") if snapshot is not None else None
    baseline_commit = ratchet_common.usable_commit_anchor(expected_sha, snapshot_source_sha) or "0" * 40
    if previous is None:
        history.append({"kind": "bootstrap", "at": now, "reason": args.reason.strip()})
    elif growth:
        # 扩增必须按规则逐条登记（grow.rule 与脚本守卫粒度一致，防止一条 grow 放行全部规则）。
        for rule in sorted(growth):
            history.append({"kind": "grow", "rule": rule, "at": now, "reason": args.reason.strip()})
    else:
        history.append({"kind": "shrink", "at": now, "reason": args.reason.strip()})
    counts = {
        rule: typing.cast(int, typing.cast(dict[str, typing.Any], rules_payload[rule])["count"])
        for rule in _FROZEN_RULES
    }
    document = {
        "schema_version": BASELINE_SCHEMA_VERSION,
        "description": (
            "R20/R21/R24/R4_sql 存量命中指纹冻结基线：指纹 = 规则|相对路径|命中形态|描述 的 SHA-256 前 16 位，"
            "行号不入指纹；只允许收缩，基线外新增命中即阻断。冻结仅表示「存量待整改」，不构成违规合法化。"
            "baseline_commit 为改名继承的审计锚（运行时按 RATCHET_GIT_BASE / HEAD 解析，不参与阻断）。"
        ),
        "baseline_commit": baseline_commit,
        "updated_at": now,
        "rules": rules_payload,
        "history": history[-_HISTORY_LIMIT:],
    }
    ratchet_common.atomic_write_text(target, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    print(f"基线已写入 {target}（{kind}）：" + "，".join(f"{rule} {counts[rule]} 条" for rule in _FROZEN_RULES))
    return 0


# ============================================================================
# --guard：跨版本只减不增（v2 基线；v1 历史基准兼容）
# ============================================================================


def _read_document_at(rev: str) -> dict[str, typing.Any] | None:
    """读取 ``rev`` 侧的基线文档（不存在返回 None，schema 不合规 fail-closed）。"""
    try:
        ratchet_common.verify_rev(rev)
        text = ratchet_common.file_text_in_rev(rev, BASELINE_NAME)
    except ratchet_common.RatchetError as exc:
        raise RedlineBaselineError(f"读取 {rev} 的基线失败: {exc}") from exc
    if text is None:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RedlineBaselineError(f"{rev}:{BASELINE_NAME} 不是合法 JSON: {exc}") from exc
    validate_baseline(data, f"{rev}:{BASELINE_NAME}", allow_v1=True)
    return typing.cast(dict[str, typing.Any], data)


def _counts_by_rule(document: dict[str, typing.Any]) -> dict[str, collections.Counter[str]]:
    return {
        rule: collections.Counter(
            {
                str(entry["fingerprint"]): int(entry["count"])
                for entry in (document["rules"].get(rule) or {}).get("entries", [])
            }
        )
        for rule in _FROZEN_RULES
    }


def _guard_violations(head: dict[str, typing.Any], base: dict[str, typing.Any]) -> list[str]:
    """相对基准的「只减不增」校验（改名条目不判新；扩增须新增 history 条目留痕）。"""
    renames = _load_rename_map(head)
    base_counts = _counts_by_rule(_document_with_renames(base, renames))
    head_counts = _counts_by_rule(head)
    new_history = [entry for entry in head["history"] if entry not in base["history"]]
    grow_rules = {entry.get("rule") for entry in new_history if entry.get("kind") == "grow"}
    boot_rules = {entry.get("rule") for entry in new_history if entry.get("kind") == "bootstrap_rule"}
    violations: list[str] = []
    for rule in _FROZEN_RULES:
        base_block = base["rules"].get(rule)
        added = head_counts[rule] - base_counts[rule]
        if base_block is None:
            if head_counts[rule] and rule not in boot_rules:
                violations.append(f"{rule}: 首次纳管规则须新增 history[].kind=bootstrap_rule（rule={rule}）与 reason")
            continue
        if added and rule not in grow_rules:
            violations.append(
                f"{rule}: 相对基准新增 {sum(added.values())} 处冻结条目（只减不增；"
                f"确需扩增须新增 history[].kind=grow（rule={rule}）+ reason 并经 CODEOWNERS 审批）"
            )
    return violations


def _guard_tip_violations(
    head: dict[str, typing.Any],
    tip: dict[str, typing.Any],
    base: dict[str, typing.Any],
) -> list[str]:
    """相对 ``--main-tip`` 的落后检查。

    只针对「基准（merge-base）里已有、main 已收缩掉、但本分支仍保留」的条目：这类条目
    说明分支未 rebase，合入会把 main 已清理的冻结债带回。本次新增的冻结（``bootstrap_rule``
    / ``grow``）不在 tip 里属正常，其合法性已由 ``--base`` 比对与 history 留痕判定。
    """
    tip_counts = _counts_by_rule(tip)
    head_counts = _counts_by_rule(head)
    base_counts = _counts_by_rule(base)
    violations: list[str] = []
    for rule in _FROZEN_RULES:
        stale = [
            fingerprint
            for fingerprint in head_counts[rule]
            if fingerprint in base_counts[rule] and fingerprint not in tip_counts[rule]
        ]
        if stale:
            violations.append(
                f"{rule}: 相对 --main-tip 残留 {len(stale)} 处 main 已收缩的冻结条目"
                "（分支落后于 main，请 rebase 后重跑 --prune-baseline）"
            )
    return violations


def _run_guard(args: argparse.Namespace) -> int:
    """``--guard``：静态自洽 + 相对 ``--base`` / ``--main-tip`` 的只减不增校验。"""
    target: Path = args.baseline if args.baseline is not None else _baseline_path()
    head = _read_baseline_document(target)
    base_arg = args.base
    if base_arg is None:
        print("guard: schema 通过（未指定 --base，仅做静态自洽校验；实测校验由默认门禁承担）")
        return 0
    base_rev = base_arg.strip()
    if not base_rev:
        raise RedlineBaselineError("--base 显式给出但为空字符串")
    if base_rev == "0" * 40:
        print("guard: bootstrap（--base 为全 0 SHA，首次引入基线）")
        return 0
    base = _read_document_at(base_rev)
    if base is None:
        print(f"guard: bootstrap（{base_rev} 无 {BASELINE_NAME}）")
        return 0
    violations = _guard_violations(head, base)
    main_tip = (args.main_tip or "").strip() or None
    if main_tip is not None:
        tip = _read_document_at(main_tip)
        # 仅在 PR 确实改动冻结条目时对比 tip（D6）：未改基线的 PR 合并后保留 main 版本，
        # 不可能把 main 已收缩的冻结条目带回，无条件对比只会让陈旧分支误红。
        if tip is not None and _counts_by_rule(head) != _counts_by_rule(base):
            violations.extend(_guard_tip_violations(head, tip, base))
    if violations:
        print(f"::error::红线存量基线相对基准 {base_rev} 校验失败（{len(violations)} 项）：", file=sys.stderr)
        for message in violations:
            print(f"  - {message}", file=sys.stderr)
        return 1
    total = sum(sum(counter.values()) for counter in _counts_by_rule(head).values())
    print(f"guard: 通过（R20/R21/R24/R4_sql 共冻结 {total} 处，对比基准 {base_rev}，只减不增）")
    return 0


def _baseline_path() -> Path:
    """存量基线路径（默认仓库根 ``redlines-baseline.json``）。"""
    return ROOT / BASELINE_NAME


# ============================================================================
# --kind suppression / complexity：高危压制与圈复杂度独立基线
# ============================================================================

SUPPRESSIONS_NAME = "suppressions-baseline.json"
COMPLEXITY_NAME = "complexity-baseline.json"
KIND_BASELINE_NAMES: dict[str, str] = {"suppression": SUPPRESSIONS_NAME, "complexity": COMPLEXITY_NAME}
KIND_SNAPSHOT_METRICS: dict[str, str] = {"suppression": "suppressions", "complexity": "complexity"}
_KIND_HISTORY_KINDS = frozenset({"bootstrap", "shrink", "grow"})

_FILE_NOQA_RE = re.compile(r"^#\s*(?:ruff|flake8)\s*:\s*noqa\b")
_EFFECTIVE_NOQA_RE = re.compile(r"^#\s*noqa(?!\w)")
_SPECIAL_NOQA_ITEM_RE = re.compile(r"^(?:R\d+|weak-assertion)$")
_TYPE_IGNORE_CODE_RE = re.compile(r"#\s*type:\s*ignore\s*\[([^\]]+)\]")
_C901_COMPLEXITY_RE = re.compile(r"is too complex \((\d+) > (\d+)\)")
_COMPLEXITY_TARGETS: tuple[str, ...] = ("core", "data", "services", "strategies", "utils", "ui", "app", "config.py")
_MCCABE_MAX = 15


def _validate_kind_history(entry: object) -> None:
    if not isinstance(entry, dict):
        raise RedlineBaselineError(f"history 条目必须为 JSON 对象，实际: {entry!r}")
    kind = entry.get("kind")
    if kind not in _KIND_HISTORY_KINDS:
        raise RedlineBaselineError(f"history 条目 kind 必须为 {sorted(_KIND_HISTORY_KINDS)}，实际: {kind!r}")
    if not isinstance(entry.get("at"), str) or not str(entry["at"]).strip():
        raise RedlineBaselineError("history 条目缺少非空 at 时间戳")
    if kind == "grow" and not str(entry.get("reason") or "").strip():
        raise RedlineBaselineError("history(grow) 缺少非空 reason（放宽容量的审批留痕）")


def _validate_entries_block(entries: object, label: str) -> list[dict[str, typing.Any]]:
    """校验条目数组（指纹 / 相对路径 / kind / detail / count），返回规范化列表。"""
    if not isinstance(entries, list):
        raise RedlineBaselineError(f"{label}.entries 必须为 JSON 数组")
    seen: set[str] = set()
    result: list[dict[str, typing.Any]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise RedlineBaselineError(f"{label}.entries[{index}] 必须为 JSON 对象")
        fingerprint = entry.get("fingerprint")
        if not isinstance(fingerprint, str) or _FINGERPRINT_RE.fullmatch(fingerprint) is None:
            raise RedlineBaselineError(f"{label}.entries[{index}].fingerprint 必须为 16 位小写十六进制")
        if fingerprint in seen:
            raise RedlineBaselineError(f"{label} 指纹重复 {fingerprint}（同形态命中须合并计数）")
        seen.add(fingerprint)
        _require_relative_path(entry.get("path"), f"{label}.entries[{index}].path")
        for field in ("kind", "detail"):
            if not isinstance(entry.get(field), str) or not str(entry[field]).strip():
                raise RedlineBaselineError(f"{label}.entries[{index}].{field} 必须为非空字符串")
        _require_int(entry.get("count"), f"{label}.entries[{index}].count", minimum=1)
        result.append(typing.cast(dict[str, typing.Any], entry))
    return result


def validate_kind_baseline(data: object, label: str, *, kind: str) -> None:
    """校验 suppression / complexity 独立基线（fail-closed）。"""
    if kind not in KIND_BASELINE_NAMES:
        raise RedlineBaselineError(f"未知基线类型: {kind!r}")
    if not isinstance(data, dict):
        raise RedlineBaselineError(f"基线根节点必须为 JSON 对象（{label}），实际: {type(data).__name__}")
    if data.get("schema_version") != 1:
        raise RedlineBaselineError(f"schema_version 必须为 1（{label}），实际: {data.get('schema_version')!r}")
    commit = data.get("baseline_commit")
    if not isinstance(commit, str) or _COMMIT_SHA_RE.fullmatch(commit) is None:
        raise RedlineBaselineError(f"基线必须带 40 位小写十六进制 baseline_commit（{label}）")
    if data.get("metric") != KIND_SNAPSHOT_METRICS[kind]:
        raise RedlineBaselineError(
            f"metric 必须为 {KIND_SNAPSHOT_METRICS[kind]}（{label}），实际: {data.get('metric')!r}"
        )
    if kind == "suppression":
        _validate_entries_block(data.get("entries"), label)
    else:
        files = data.get("files")
        if not isinstance(files, dict):
            raise RedlineBaselineError(f"{label}.files 必须为 JSON 对象")
        for path, rules in files.items():
            _require_relative_path(path, f"{label}.files 的路径")
            if not isinstance(rules, dict):
                raise RedlineBaselineError(f"{label}.files[{path}] 必须为 JSON 对象")
            for key, value in rules.items():
                if not isinstance(key, str) or not key.startswith("C901|"):
                    raise RedlineBaselineError(f"{label}.files[{path}] 键必须为 `C901|<qualname>`，实际: {key!r}")
                _require_int(value, f"{label}.files[{path}][{key}]", minimum=1)
        if data.get("mode") not in {"advisory", "enforce"}:
            raise RedlineBaselineError(f"{label}.mode 必须为 advisory / enforce")
    history = data.get("history")
    if not isinstance(history, list):
        raise RedlineBaselineError(f"history 必须为 JSON 数组（{label}）")
    for entry in history:
        _validate_kind_history(entry)


def _kind_baseline_path(kind: str) -> Path:
    return ROOT / KIND_BASELINE_NAMES[kind]


def _read_kind_document(path: Path, *, kind: str) -> dict[str, typing.Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RedlineBaselineError(f"基线不可读（{path}）：{type(exc).__name__}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RedlineBaselineError(f"基线不是合法 JSON（{path}）：{exc.msg}") from exc
    validate_kind_baseline(data, str(path), kind=kind)
    return typing.cast(dict[str, typing.Any], data)


def _kind_entries_payload(hits: list[RedlineHit]) -> dict[str, typing.Any]:
    entries = _baseline_entries(hits)
    return {"count": sum(typing.cast(int, entry["count"]) for entry in entries), "entries": entries}


def _kind_hits_signature(entries: list[dict[str, typing.Any]]) -> list[dict[str, typing.Any]]:
    return sorted(entries, key=lambda entry: str(entry["fingerprint"]))


def _entry_counts(entries: list[dict[str, typing.Any]]) -> collections.Counter[str]:
    """基线条目 → ``{指纹: 冻结次数}``（计数即存在性：同形态出现次数增加视为新增）。"""
    return collections.Counter({str(entry["fingerprint"]): int(entry["count"]) for entry in entries})


# ----------------------------------------------------------------------------
# suppression：生产 7 目录 + config.py/main.py + tests/ + pyproject.toml
# ----------------------------------------------------------------------------


def _statement_head_signature(tree: ast.AST, lines: list[str], lineno: int, column: int) -> str:
    """压制行的「语句头部签名」：复合语句只取起始行到压制行（不含子块 body）。

    行号漂移与块内无关改动不改变签名，避免一改 body 就误判为新增压制。
    """
    end_at = getattr
    best_start = lineno
    best_span = lineno + 1
    for node in ast.walk(tree):
        if not isinstance(node, ast.stmt) or node.lineno > lineno:
            continue
        end = end_at(node, "end_lineno", None) or node.lineno
        if end < lineno:
            continue
        if end - node.lineno < best_span:
            best_start = node.lineno
            best_span = end - node.lineno
    head_lines = [line.rstrip() for line in lines[best_start - 1 : lineno - 1]]
    head_lines.append(lines[lineno - 1][:column].rstrip() if lineno - 1 < len(lines) else "")
    head = " ".join(part.strip() for part in head_lines if part.strip())
    return " ".join(head.split())[:120]


def _iter_suppression_scan_files() -> Iterator[Path]:
    """生产代码扫描范围（7 个分层目录 + 入口文件）；``tests/`` 仅纳入无理由 type: ignore。"""
    for dir_name in ("core", "data", "services", "strategies", "utils", "ui", "app"):
        target = ROOT / dir_name
        if target.exists():
            yield from _iter_py_files(target)
    for name in ("config.py", "main.py"):
        target = ROOT / name
        if target.is_file():
            yield target


def _pyproject_suppression_hits() -> list[RedlineHit]:
    """``pyproject.toml`` 的 ruff per-file-ignores 与 import-linter ignore_imports。"""
    target = ROOT / "pyproject.toml"
    if not target.is_file():
        return []
    try:
        config = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ScanInputError(f"pyproject.toml 解析失败: {type(exc).__name__}") from exc
    hits: list[RedlineHit] = []
    lint = config.get("tool", {}).get("ruff", {}).get("lint", {})
    per_file = lint.get("per-file-ignores", {}) if isinstance(lint, dict) else {}
    for pattern, codes in sorted(per_file.items()):
        detail = f"ruff per-file-ignores {pattern}: {', '.join(str(code) for code in codes)}"
        hits.append(RedlineHit("suppression", "pyproject.toml", 1, "ruff_per_file_ignores", detail))
    contracts = config.get("tool", {}).get("importlinter", {}).get("contracts", [])
    for contract in contracts if isinstance(contracts, list) else []:
        imports = contract.get("ignore_imports", []) if isinstance(contract, dict) else []
        for imported in imports if isinstance(imports, list) else []:
            detail = f"importlinter ignore_imports {imported}"
            hits.append(RedlineHit("suppression", "pyproject.toml", 1, "importlinter_ignore_imports", detail))
    return hits


def _file_suppression_hits(path: Path) -> list[RedlineHit]:
    """文件级 noqa / 行尾生效 noqa（排除红线与弱断言专用豁免）。"""
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ScanInputError(f"无法读取扫描输入 {path}: {type(exc).__name__}") from exc
    lines = source.splitlines()
    rel = _rel_posix(path)
    tree = _parse_module(path)
    hits: list[RedlineHit] = []
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError) as exc:
        raise ScanInputError(f"无法解析扫描输入 {path}: {type(exc).__name__}") from exc
    for token in tokens:
        if token.type != tokenize.COMMENT:
            continue
        text = token.string.strip()
        lineno, column = token.start[0], token.start[1]
        if _FILE_NOQA_RE.match(text):
            hits.append(RedlineHit("suppression", rel, lineno, "file_noqa", f"文件级压制: {text[:80]}"))
            continue
        if not _EFFECTIVE_NOQA_RE.match(text):
            continue
        has_code_before = bool(lines[lineno - 1][:column].strip()) if lineno - 1 < len(lines) else False
        if not has_code_before:
            continue  # 独占注释行上的 noqa 不构成有效压制
        suffix = text.split(":", 1)[1] if ":" in text else ""
        items = [item.strip().split()[0] for item in suffix.split(",") if item.strip()]
        if items and all(_SPECIAL_NOQA_ITEM_RE.fullmatch(item) for item in items):
            continue  # 红线 / 弱断言专用豁免不计入高危压制基线
        signature = _statement_head_signature(tree, lines, lineno, column)
        hits.append(RedlineHit("suppression", rel, lineno, "line_noqa", f"行尾压制: {signature}"))
    return hits


def _tests_type_ignore_hits() -> list[RedlineHit]:
    """``tests/`` 中无理由 ``# type: ignore[code]``（复用 check_type_ignore_reason 的 warnings）。"""
    try:  # 同目录兄弟脚本导入（scripts/ 在 sys.path 或已注入）
        from check_type_ignore_reason import check_file as check_ignore_file
    except ImportError:  # pragma: no cover - 以 scripts.* 包形式导入时
        from scripts.check_type_ignore_reason import check_file as check_ignore_file
    tests_dir = ROOT / "tests"
    if not tests_dir.exists():
        return []
    hits: list[RedlineHit] = []
    for path in _iter_py_files(tests_dir, exclude_dirs=frozenset({"__pycache__", ".pytest_cache"})):
        _errors, warnings = check_ignore_file(path)
        if not warnings:
            continue
        rel = _rel_posix(path)
        lines: list[str] = []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
            tree = _parse_module(path)
        except (OSError, UnicodeDecodeError, ScanInputError):
            tree = None
        for warning in warnings:
            match = _TYPE_IGNORE_CODE_RE.search(warning)
            detail = f"type: ignore[{match.group(1)}]" if match else "type: ignore"
            lineno = 1
            line_match = re.match(r"^.*?:(\d+):", warning)
            if line_match:
                lineno = int(line_match.group(1))
            if tree is not None and lines and lineno <= len(lines):
                signature = _statement_head_signature(tree, lines, lineno, len(lines[lineno - 1]))
                detail = f"{detail}: {signature}"
            hits.append(RedlineHit("suppression", rel, lineno, "type_ignore_tests", detail))
    return hits


def _collect_suppression_hits() -> list[RedlineHit]:
    hits: list[RedlineHit] = _pyproject_suppression_hits()
    for path in _iter_suppression_scan_files():
        hits.extend(_file_suppression_hits(path))
    hits.extend(_tests_type_ignore_hits())
    return hits


# ----------------------------------------------------------------------------
# complexity：Ruff C901 + AST 限定名（先 advisory 后 enforce）
# ----------------------------------------------------------------------------


def _qualname_by_line(tree: ast.AST) -> dict[int, str]:
    """``def`` 行号 → 完整限定名（消除同文件多类同名方法冲突）。"""
    mapping: dict[int, str] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}{child.name}"
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    mapping[child.lineno] = name
                visit(child, f"{name}.")
            else:
                visit(child, prefix)

    visit(tree, "")
    return mapping


def _run_ruff_c901() -> list[dict[str, typing.Any]]:
    """复用锁定版 Ruff 的 C901（隔离配置，阈值 15），返回 JSON 违规列表。"""
    command = [
        sys.executable,
        "-m",
        "ruff",
        "check",
        "--isolated",
        "--no-fix",
        "--select",
        "C901",
        "--config",
        f"lint.mccabe.max-complexity={_MCCABE_MAX}",
        "--output-format",
        "json",
        *_COMPLEXITY_TARGETS,
    ]
    try:
        result = subprocess.run(
            command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
        )
    except OSError as exc:
        raise RedlineBaselineError(f"ruff 不可用: {exc}") from exc
    if result.returncode not in (0, 1):
        raise RedlineBaselineError(f"ruff C901 运行失败（exit {result.returncode}）: {result.stderr.strip()[:400]}")
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RedlineBaselineError(f"ruff C901 输出不是合法 JSON: {exc}") from exc
    if not isinstance(payload, list):
        raise RedlineBaselineError("ruff C901 输出根节点必须为 JSON 数组")
    return [item for item in payload if isinstance(item, dict)]


def _collect_complexity_files() -> dict[str, dict[str, int]]:
    """``files[相对路径][C901|<qualname>] = 实测复杂度``（仅收录超阈值函数）。"""
    files: dict[str, dict[str, int]] = {}
    qualnames: dict[Path, dict[int, str]] = {}
    for violation in _run_ruff_c901():
        if violation.get("code") != "C901":
            continue
        match = _C901_COMPLEXITY_RE.search(str(violation.get("message", "")))
        if match is None:
            raise RedlineBaselineError(f"无法解析 C901 复杂度数值: {violation.get('message')!r}")
        measured = int(match.group(1))
        filename = Path(str(violation.get("filename", "")))
        row = int(typing.cast(dict[str, typing.Any], violation.get("location") or {}).get("row") or 0)
        if row <= 0 or not filename.is_file():
            raise RedlineBaselineError(f"C901 违规缺少可定位的函数行号: {violation!r}")
        if filename not in qualnames:
            qualnames[filename] = _qualname_by_line(_parse_module(filename))
        qualname = qualnames[filename].get(row)
        if qualname is None:
            raise RedlineBaselineError(f"C901 行号 {filename}:{row} 未定位到函数定义（Ruff 与 AST 版本漂移）")
        rel = _rel_posix(filename)
        files.setdefault(rel, {})[f"C901|{qualname}"] = measured
    return files


def _complexity_mode(document: dict[str, typing.Any] | None, args: argparse.Namespace) -> str:
    """有效模式：``--advisory`` / ``--enforce`` 显式覆盖；否则以基线 ``mode`` 为准（默认 advisory）。"""
    if getattr(args, "advisory", False):
        return "advisory"
    if getattr(args, "enforce", False):
        return "enforce"
    if document is not None and document.get("mode") == "enforce":
        return "enforce"
    return "advisory"


# ----------------------------------------------------------------------------
# 三类独立基线的 check / guard / write / snapshot（suppression + complexity）
# ----------------------------------------------------------------------------


def _kind_check(kind: str, args: argparse.Namespace) -> int:
    path: Path = args.baseline if args.baseline is not None else _kind_baseline_path(kind)
    document = _read_kind_document(path, kind=kind)
    renames = _load_rename_map()
    if kind == "suppression":
        # 改名映射方向是「旧路径 → 新路径」：基线条目存旧路径、实测扫描已是新路径，
        # 因此只能迁移基线侧；迁移实测侧是无效正向映射（改名后的存量压制会被原样判为新增）。
        migrated_entries = _migrate_entries(
            "suppression", typing.cast(list[dict[str, typing.Any]], document["entries"]), renames
        )
        frozen = _entry_counts(migrated_entries)
        live = _collect_suppression_hits()
        seen = collections.Counter(hit.fingerprint for hit in live)
        new_entries = seen - frozen
        if new_entries:
            print(f"::error::suppression 新增 {sum(new_entries.values())} 处高危压制（硬锁 0 新增）：", file=sys.stderr)
            remaining = collections.Counter(new_entries)
            for hit in live:
                if remaining[hit.fingerprint] <= 0:
                    continue
                remaining[hit.fingerprint] -= 1
                print(f"  - {hit.path}:{hit.lineno} {hit.detail}", file=sys.stderr)
            return 1
        print(f"suppression: 通过（{sum(seen.values())} 处存量压制 / 基线 {len(frozen)} 条指纹）")
        return 0

    mode = _complexity_mode(document, args)
    # 同上：基线 ``files`` 存旧路径、实测已是新路径，必须先迁键基线；冲突（多旧路径并入
    # 同一新路径）取 min，与 _kind_write 的候选合并口径一致（更严的一侧胜出）。
    migrated_baseline: dict[str, dict[str, int]] = {}
    for rel, rules in typing.cast(dict[str, dict[str, int]], document["files"]).items():
        target_rules = migrated_baseline.setdefault(renames.get(rel, rel), {})
        for key, value in rules.items():
            target_rules[key] = min(target_rules.get(key, value), value)
    measured = _collect_complexity_files()
    violations: list[str] = []
    for rel, rules in sorted(measured.items()):
        base_rules = migrated_baseline.get(rel, {})
        for key, value in sorted(rules.items()):
            allowed = base_rules.get(key)
            if allowed is None:
                violations.append(f"{rel}: 新增超标函数 {key}（复杂度 {value}，须拆分或登记基线）")
            elif value > allowed:
                violations.append(f"{rel}: {key} 复杂度 {value} > 基线 {allowed}（已超标函数不得继续膨胀）")
    if violations:
        level = "warning" if mode == "advisory" else "error"
        print(f"::{level}::{len(violations)} 处圈复杂度相对基线恶化：", file=sys.stderr)
        for message in violations:
            print(f"  - {message}", file=sys.stderr)
        return 0 if mode == "advisory" else 1
    print(f"complexity: 通过（{len(measured)} 个文件超阈值，mode={mode}）")
    return 0


def _kind_growth_violations(
    kind: str,
    head: dict[str, typing.Any],
    base: dict[str, typing.Any],
    renames: dict[str, str],
    *,
    grow_allowed: bool,
) -> list[str]:
    """suppression / complexity 相对基准的「只减不增」违规（改名条目不判新）。"""
    violations: list[str] = []
    if kind == "suppression":
        migrated_base = _migrate_entries(
            "suppression", typing.cast(list[dict[str, typing.Any]], base["entries"]), renames
        )
        base_counts = _entry_counts(migrated_base)
        head_counts = _entry_counts(typing.cast(list[dict[str, typing.Any]], head["entries"]))
        added = head_counts - base_counts
        if added and not grow_allowed:
            violations.append(
                f"suppression: 相对基准新增 {sum(added.values())} 处高危压制（硬锁 0 新增；确需扩增须 history grow + reason）"
            )
        return violations
    base_files = typing.cast(dict[str, dict[str, int]], base["files"])
    migrated: dict[str, dict[str, int]] = {}
    for rel, rules in base_files.items():
        migrated[renames.get(rel, rel)] = rules
    head_files = typing.cast(dict[str, dict[str, int]], head["files"])
    for rel, rules in sorted(head_files.items()):
        base_rules = migrated.get(rel, {})
        for key, value in sorted(rules.items()):
            allowed = base_rules.get(key)
            if allowed is None:
                violations.append(f"{rel}: 新增超标函数 {key}（基线外）")
            elif value > allowed:
                violations.append(f"{rel}: {key} 复杂度 {value} > 基准允许 {allowed}")
    return violations


def _kind_guard(kind: str, args: argparse.Namespace) -> int:
    path: Path = args.baseline if args.baseline is not None else _kind_baseline_path(kind)
    head = _read_kind_document(path, kind=kind)
    base_arg = args.base
    if base_arg is None:
        print(f"guard({kind}): schema 通过（未指定 --base，仅做静态自洽校验）")
        return 0
    base_rev = base_arg.strip()
    if not base_rev:
        raise RedlineBaselineError("--base 显式给出但为空字符串")
    if base_rev == "0" * 40:
        print(f"guard({kind}): bootstrap（--base 为全 0 SHA）")
        return 0
    try:
        ratchet_common.verify_rev(base_rev)
        text = ratchet_common.file_text_in_rev(base_rev, KIND_BASELINE_NAMES[kind])
    except ratchet_common.RatchetError as exc:
        raise RedlineBaselineError(f"读取 {base_rev} 的基线失败: {exc}") from exc
    if text is None:
        print(f"guard({kind}): bootstrap（{base_rev} 无 {KIND_BASELINE_NAMES[kind]}）")
        return 0
    try:
        base = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RedlineBaselineError(f"{base_rev}:{KIND_BASELINE_NAMES[kind]} 不是合法 JSON: {exc}") from exc
    validate_kind_baseline(base, f"{base_rev}:{KIND_BASELINE_NAMES[kind]}", kind=kind)
    renames = _load_rename_map()
    new_history = [entry for entry in head["history"] if entry not in base["history"]]
    grow_allowed = any(entry.get("kind") == "grow" for entry in new_history)
    violations = _kind_growth_violations(kind, head, base, renames, grow_allowed=grow_allowed)
    main_tip = (args.main_tip or "").strip() or None
    if main_tip is not None and not violations:
        try:
            ratchet_common.verify_rev(main_tip)
            tip_text = ratchet_common.file_text_in_rev(main_tip, KIND_BASELINE_NAMES[kind])
        except ratchet_common.RatchetError as exc:
            raise RedlineBaselineError(f"读取 {main_tip} 的基线失败: {exc}") from exc
        if tip_text is not None:
            tip = json.loads(tip_text)
            validate_kind_baseline(tip, f"{main_tip}:{KIND_BASELINE_NAMES[kind]}", kind=kind)
            if kind == "suppression":
                base_counts = _entry_counts(typing.cast(list[dict[str, typing.Any]], base["entries"]))
                head_counts = _entry_counts(typing.cast(list[dict[str, typing.Any]], head["entries"]))
                # 仅在 PR 确实改动压制条目时对比 tip（D6）：未改基线的 PR 合并后保留 main 版本，
                # 不可能把 main 已收缩的压制带回，无条件对比只会让陈旧分支误红。
                if head_counts != base_counts:
                    tip_counts = _entry_counts(typing.cast(list[dict[str, typing.Any]], tip["entries"]))
                    stale = [fp for fp in head_counts if fp in base_counts and fp not in tip_counts]
                    if stale:
                        violations.append(
                            f"suppression: 相对 --main-tip 残留 {len(stale)} 处 main 已收缩条目（请 rebase）"
                        )
            elif head["files"] != base["files"]:
                # 同上（D6）：未改复杂度条目的 PR 不比对 tip。
                tip_files = typing.cast(dict[str, dict[str, int]], tip["files"])
                base_files = typing.cast(dict[str, dict[str, int]], base["files"])
                migrated: dict[str, dict[str, int]] = {}
                for rel, rules in base_files.items():
                    migrated[renames.get(rel, rel)] = rules
                for rel, rules in head["files"].items():
                    base_rules = migrated.get(rel, {})
                    tip_rules = tip_files.get(rel, {})
                    for key in rules:
                        if key in base_rules and key not in tip_rules:
                            violations.append(f"{rel}: {key} 是 --main-tip 已移除的超标函数（请 rebase）")
    if violations:
        level = "warning" if kind == "complexity" and _complexity_mode(head, args) == "advisory" else "error"
        print(f"::{level}::{kind} 基线相对基准 {base_rev} 校验失败（{len(violations)} 项）：", file=sys.stderr)
        for message in violations:
            print(f"  - {message}", file=sys.stderr)
        return 0 if level == "warning" else 1
    print(f"guard({kind}): 通过（对比基准 {base_rev}，只减不增）")
    return 0


def _kind_write(kind: str, args: argparse.Namespace) -> int:
    path: Path = args.baseline if args.baseline is not None else _kind_baseline_path(kind)
    previous = _read_kind_document(path, kind=kind) if path.is_file() else None
    snapshot: dict[str, typing.Any] | None = None
    if args.snapshot is not None:
        metric = KIND_SNAPSHOT_METRICS[kind]
        snapshot = _load_snapshot(args.snapshot, metric=metric)
        stale = _snapshot_stale_reasons(snapshot, args)
        if stale:
            print(f"::warning::{kind} 静态快照与目标源码树不一致，安全跳过写回：" + "；".join(stale))
            return 0
    renames = _load_rename_map(previous)
    now = args.now or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    expected_sha = (args.expected_sha or "").strip()
    snapshot_source_sha = snapshot.get("source_sha") if snapshot is not None else None
    head_sha = ratchet_common.usable_commit_anchor(expected_sha, snapshot_source_sha) or _resolve_head_sha()
    history = list(previous["history"]) if previous is not None else []

    if kind == "suppression":
        if snapshot is not None:
            snap_entries = typing.cast(list[dict[str, typing.Any]], snapshot["data"].get("entries") or [])
            # 快照条目携带冻结次数：必须按次数展开。逐条重建单次 hit 会把 N 处压成 1 处，
            # 写回即伪造「只减」，随后常驻 --check 的 live 扫描会把这 N-1 处判为新增而永久报红。
            hits = [
                RedlineHit("suppression", str(entry["path"]), 1, str(entry["kind"]), str(entry["detail"]))
                for entry in snap_entries
                for _ in range(max(1, int(entry.get("count", 1))))
            ]
        else:
            hits = _collect_suppression_hits()
        payload = _kind_entries_payload(hits)
        head_entries = _validate_entries_block(payload["entries"], str(path))
        previous_entries = typing.cast(list[dict[str, typing.Any]], previous["entries"]) if previous is not None else []
        # 实测侧已是新路径（不迁移）；改名的增量计数必须迁移基线侧，否则改名本身会被判成扩增。
        previous_migrated = _migrate_entries("suppression", previous_entries, renames)
        # 逐指纹判定扩增（与 --check 的 ``seen - frozen`` 同口径）：总计数相抵的
        # 「删 1 处旧压制 + 增 1 处新高危压制」不得绕过硬锁；同指纹出现次数增加亦算扩增。
        # 该守卫同时保证写盘条目恒为单调 min：added == 0 ⇒ 实测指纹集合 ⊆ 迁移后基线
        # 且逐指纹计数不增，因此 payload 条目本身就等于 min(基线, 实测)，绝无新指纹落盘。
        added_counter = _entry_counts(head_entries) - _entry_counts(previous_migrated)
        added = sum(added_counter.values())
        if previous is not None and added > 0 and not (args.allow_growth and args.reason.strip()):
            print(
                f"[FAIL] {kind} 出现 {added} 处扩增，拒绝写入（硬锁 0 新增；"
                '确需扩增须 --allow-growth --reason "<理由>" 并经 CODEOWNERS 评审）',
                file=sys.stderr,
            )
            return 1
        # 幂等判定对照未迁移的基线条目：改名本身就是要落盘的键迁移，不得被判成「无实质变化」。
        if previous is not None and head_entries == _kind_hits_signature(previous_entries):
            print(f"{kind} 基线无实质变化，不写盘（{path}）")
            return 0
        if previous is None:
            kind_name = "bootstrap"
        elif added > 0:
            kind_name = "grow"
        else:
            kind_name = "shrink"
        kind_history: dict[str, typing.Any] = {"kind": kind_name, "at": now}
        if kind_name == "grow":
            kind_history["reason"] = args.reason.strip()
        document: dict[str, typing.Any] = {
            "schema_version": 1,
            "metric": KIND_SNAPSHOT_METRICS[kind],
            "baseline_commit": head_sha,
            "updated_at": now,
            "entries": head_entries,
            "history": [*history, kind_history],
        }
        validate_kind_baseline(document, str(path), kind=kind)
        ratchet_common.atomic_write_text(path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
        print(f"{kind} 基线已写入 {path}（{payload['count']} 处）")
        return 0

    mode = _complexity_mode(previous, args)
    if snapshot is not None:
        measured = typing.cast(dict[str, dict[str, int]], snapshot["data"].get("files") or {})
    else:
        measured = _collect_complexity_files()
    previous_files = typing.cast(dict[str, dict[str, int]], previous["files"]) if previous is not None else {}
    migrated_previous: dict[str, dict[str, int]] = {}
    for rel, rules in previous_files.items():
        new_rel = renames.get(rel, rel)
        target = migrated_previous.setdefault(new_rel, {})
        for key, value in rules.items():
            target[key] = min(target.get(key, value), value)
    candidate: dict[str, dict[str, int]] = {}
    growth = 0
    for rel, rules in sorted(measured.items()):
        for key, value in sorted(rules.items()):
            allowed = migrated_previous.get(rel, {}).get(key)
            if allowed is None:
                candidate.setdefault(rel, {})[key] = value
                growth += 1
            else:
                candidate.setdefault(rel, {})[key] = min(allowed, value)
    if previous is not None and growth and mode == "enforce" and not (args.allow_growth and args.reason.strip()):
        print(f"[FAIL] complexity 新增 {growth} 个超标函数，拒绝写入（enforce 模式须先拆分）", file=sys.stderr)
        return 1
    # 幂等判定对照未迁移的磁盘条目（与 suppression 分支同口径）：改名本身就是要落盘的键迁移，
    # 与内存中已迁键的 ``migrated_previous`` 比较会把「仅 git mv、实测不变」恒判为无变化而早退。
    if previous is not None and candidate == previous_files:
        print(f"complexity 基线无实质变化，不写盘（{path}）")
        return 0
    if previous is None:
        kind_name = "bootstrap"
    elif growth:
        kind_name = "grow"
    else:
        kind_name = "shrink"
    kind_history: dict[str, typing.Any] = {"kind": kind_name, "at": now}
    if kind_name == "grow":
        kind_history["reason"] = args.reason.strip() or "advisory 阶段记录实测超标函数"
    document = {
        "schema_version": 1,
        "metric": KIND_SNAPSHOT_METRICS[kind],
        "baseline_commit": head_sha,
        "updated_at": now,
        "mode": mode,
        "threshold": _MCCABE_MAX,
        "files": candidate,
        "history": [*history, kind_history],
    }
    validate_kind_baseline(document, str(path), kind=kind)
    ratchet_common.atomic_write_text(path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    total = sum(len(rules) for rules in candidate.values())
    print(f"complexity 基线已写入 {path}（{total} 个超标函数，mode={mode}）")
    return 0


def _kind_dump_snapshot(kind: str, args: argparse.Namespace) -> int:
    metric = KIND_SNAPSHOT_METRICS[kind]
    if kind == "suppression":
        payload: dict[str, typing.Any] = {"entries": _kind_entries_payload(_collect_suppression_hits())["entries"]}
    else:
        payload = {"files": _collect_complexity_files()}
    try:
        tree_sha = ratchet_common.compute_source_tree_sha("HEAD", "python")
    except ratchet_common.RatchetError as exc:
        raise RedlineBaselineError(f"计算 HEAD 源码树指纹失败: {exc}") from exc
    pyproject = ROOT / "pyproject.toml"
    document = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "metric": metric,
        "source_sha": (args.source_sha or "").strip() or _resolve_head_sha(),
        "source_tree_sha": tree_sha,
        "pyproject_sha256": _sha256_file(pyproject) if pyproject.is_file() else "",
        "data": payload,
    }
    ratchet_common.atomic_write_text(args.dump_snapshot, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    print(f"静态快照已写入 {args.dump_snapshot}（metric={metric}）")
    return 0


def _run_kind(kind: str, args: argparse.Namespace) -> int:
    """``--kind suppression|complexity`` 的动作分派。"""
    if kind == "complexity" and args.advisory:
        pass  # advisory 由各模式内部读取
    if args.guard:
        return _kind_guard(kind, args)
    if args.write_baseline or args.prune_baseline:
        return _kind_write(kind, args)
    if args.check:
        result = _kind_check(kind, args)
        if result == 0 and args.dump_snapshot is not None:
            return _kind_dump_snapshot(kind, args)
        return result
    print(
        f"--kind {kind} 需要 --check / --guard / --write（或 --prune-baseline）；"
        "可用 --dump-snapshot 随 --check 产出静态快照",
        file=sys.stderr,
    )
    return 2


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="红线自动化检查（R20/R21/R24/R4_sql 存量指纹冻结 + 新增即阻断）",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write-baseline", action="store_true", help="按当前命中重写存量基线（默认只允许收缩）")
    mode.add_argument("--prune-baseline", action="store_true", help="仅收缩存量基线（删除已消失的冻结指纹）")
    mode.add_argument("--guard", action="store_true", help="跨版本只减不增守卫（常驻 CI；不写盘）")
    mode.add_argument("--check", action="store_true", help="--kind suppression|complexity 的实测校验")
    parser.add_argument(
        "--kind",
        choices=("redlines", "suppression", "complexity"),
        default="redlines",
        help="基线类型（默认 redlines：R20/R21/R24/R4_sql 存量冻结）",
    )
    parser.add_argument(
        "--write",
        dest="write_baseline",
        action="store_true",
        help="--kind 独立基线按实测写回（等价 --write-baseline，供写回 job 调用）",
    )
    complexity_mode = parser.add_mutually_exclusive_group()
    complexity_mode.add_argument(
        "--advisory",
        action="store_true",
        help="complexity 先观测 1–2 周：相对基线的恶化只告警不阻断",
    )
    complexity_mode.add_argument(
        "--enforce",
        action="store_true",
        help="忽略基线 mode，按 enforce 判定（须知道「主干是否落后于分支」的场景，如自动 PR 退役）",
    )
    parser.add_argument(
        "--allow-growth",
        action="store_true",
        help="允许 --write-baseline 扩增基线（须同时给出 --reason，供 CODEOWNERS 审批留痕）",
    )
    parser.add_argument("--reason", default="", help="写入 history 的审计理由（扩增必填）")
    parser.add_argument("--baseline", type=Path, default=None, help="基线文件路径（默认仓库根 redlines-baseline.json）")
    parser.add_argument("--now", default=None, help="覆盖 updated_at / history.at 的时间戳（测试用）")
    parser.add_argument("--base", default=None, help="--guard 的对比基准 rev（PR: merge-base / push: 非全 0 before）")
    parser.add_argument("--main-tip", dest="main_tip", default=None, help="--guard 的远端 main tip（D6 双基准）")
    parser.add_argument("--snapshot", type=Path, default=None, help="--prune-baseline 消费的静态快照路径")
    parser.add_argument(
        "--expected-sha",
        dest="expected_sha",
        default=None,
        help="写入 baseline_commit 的提交锚（不参与新鲜度判定）",
    )
    parser.add_argument(
        "--expected-tree-sha",
        dest="expected_tree_sha",
        default=None,
        help="快照/写回目标的 Python 源码树指纹（新鲜度校验）",
    )
    parser.add_argument(
        "--dump-snapshot",
        dest="dump_snapshot",
        type=Path,
        default=None,
        help="默认门禁通过后落盘静态快照（供写回 job 零重扫收缩）",
    )
    parser.add_argument("--source-sha", dest="source_sha", default=None, help="快照的实测提交 SHA（默认 HEAD）")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 入口。

    - 默认（无参数）：门禁模式。扫描输入不可用 exit 1、存量基线不可信 exit 2，均失败关闭。
    - ``--guard``：跨版本只减不增守卫（常驻 CI）。
    - ``--write-baseline`` / ``--prune-baseline``：显式写入 / 收缩入口（默认只允许收缩）。
    - ``--dump-snapshot``：门禁通过后落盘静态快照（不改变门禁结果）。
    - ``--kind suppression|complexity``：高危压制 / 圈复杂度独立基线（``--check`` / ``--guard`` / ``--write``）

    ``argv`` 为 None 时按「无参数（门禁模式）」解释，不读 ``sys.argv``——本函数同时是
    pytest 契约测试的入口，读 ``sys.argv`` 会把测试运行器的参数当成 CLI 开关；真实命令行
    参数由 ``__main__`` 显式传入。

    全部检查在同一个 ``_scan_context()`` 内执行：每个 ``.py`` 只读取并 ``ast.parse()``
    一次（行内豁免的注释表同样按文件缓存一次），退出即释放缓存（不跨调用驻留，避免测试间
    状态污染）。
    """
    args = _build_parser().parse_args([] if argv is None else argv)
    if args.allow_growth and not args.write_baseline:
        print("--allow-growth 仅可与 --write-baseline / --write 组合", file=sys.stderr)
        return 2
    snapshot_allowed = args.prune_baseline or (args.kind != "redlines" and args.write_baseline)
    if args.snapshot is not None and not snapshot_allowed:
        print("--snapshot 仅可与 --prune-baseline（redlines）或 --kind ... --write 组合", file=sys.stderr)
        return 2
    if args.guard and (args.write_baseline or args.prune_baseline or args.check):
        print("--guard 不能与写入 / 收缩 / --check 组合", file=sys.stderr)
        return 2
    if args.kind != "redlines" and not (args.check or args.guard or args.write_baseline or args.prune_baseline):
        return _run_kind(args.kind, args)
    if args.check and args.kind == "redlines":
        print("--check 需与 --kind suppression|complexity 组合（redlines 默认门禁无需 --check）", file=sys.stderr)
        return 2
    try:
        with _scan_context():
            if args.kind != "redlines":
                return _run_kind(args.kind, args)
            if args.guard:
                return _run_guard(args)
            if args.write_baseline or args.prune_baseline:
                return _run_write_baseline(args, prune_only=args.prune_baseline)
            result = _run_checks()
            if result == 0 and args.dump_snapshot is not None:
                return _dump_snapshot(args)
            return result
    except RedlineBaselineError as exc:
        print(f"红线扫描未完成（存量基线）：{exc}", file=sys.stderr)
        return 2
    except ScanInputError as exc:
        print(f"红线扫描未完成：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    # 兜底：Windows PYTHONIOENCODING=gbk 等非 UTF-8 环境下，emoji/中文输出会触发
    # UnicodeEncodeError。reconfigure stdout/stderr 为 UTF-8（errors="replace" 容错），
    # 避免主输出 emoji（已改为 ASCII [PASS]/[FAIL]）之外的非 ASCII 字符崩溃。
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            typing.cast(TextIOWrapper, _stream).reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main(sys.argv[1:]))
