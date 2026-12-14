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
- R20 单位核对（报告模式，warning 不阻断）：扫描 strategies/ 下已知金额/数量列的裸数值比较
- R24 时点正确性（报告模式，warning 不阻断）：扫描 strategies/ 下「当前快照」维度（无生效日期
  的行业/指数/股票池维度表、ORM 类、派生列键）的使用，提示人工确认取数时点（正本见
  docs/patterns/backtest-correctness.md）
- R21 缺失值伪装（报告模式，warning 不阻断）：扫描 services/strategies 下业务语义字段被填充 0 / 50
  （复用 scripts/prototype_business_redlines.py 的 MissingMaskingVisitor，单一实现避免双实现漂移）

退出码：0 通过，1 失败（扫描输入不可读/不可解析/关键白名单缺失时同样返回 1，失败关闭）。
供 pre-commit `redline-check` hook 与 pytest 契约测试调用。

单趟解析（Single-Pass AST Cache）：全部检查共用 ``main()`` 内的 ``_scan_context()``
运行级缓存，每个 ``.py`` 只读取并 ``ast.parse()`` 一次（此前 17 个检查函数各自全仓解析）。
缓存生命周期限于单次运行、退出即释放，不做模块级全局缓存（R7 测试状态污染）。

R16 说明（review07-G20）：最小可行切面为"ViewModel __init__ 同步构造已注册单例"。单例首次构造可能执行
重型初始化（B11：DataProcessor 阻塞 34s），VM 构造路径位于 Flet 渲染/事件线程，有阻塞主循环风险。
rule_type=NEW_CODE（docs/governance/redlines.yml）：存量 8 处持有引用已显式 # noqa: R16 豁免，
新增构造默认 ERROR，须显式声明原因或改造为惰性/命令内注入。
"""

from __future__ import annotations

import ast
import contextlib
import contextvars
import dataclasses
import re
import sys
import typing
from collections.abc import Iterator
from io import TextIOWrapper
from pathlib import Path

try:  # 同目录兄弟脚本: 经 `python scripts/check_redlines.py` 运行时 scripts/ 已在 sys.path[0]
    from prototype_business_redlines import MissingMaskingVisitor
except ImportError:  # 以 scripts.check_redlines 模块形式导入（scripts/ 不在 sys.path）时兜底
    sys.path.insert(0, str(Path(__file__).resolve().parent))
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
    """单次扫描生命周期内共享的 AST 与目录遍历缓存（运行级作用域，退出即释放）。

    17 个检查函数各自遍历全仓并 ``ast.parse()`` 曾使单次 ``main()`` 重复解析同一批
    ``.py`` 十余遍；本类把「读文件 + 解析」收敛为每次运行每个文件一次。

    刻意**不做模块级全局缓存**：同进程内的测试会 monkeypatch ``ROOT`` 并在同一临时
    目录覆写文件（Windows ``mtime_ns`` 粒度较粗），跨运行共享缓存会把上一次扫描的 AST
    带进下一次，属 R7「测试状态污染」。经 ``ContextVar`` 注入后，无上下文时
    ``_parse_module`` / ``_iter_py_files`` 仍保持无缓存纯函数语义。
    """

    trees: dict[Path, ast.Module] = dataclasses.field(default_factory=dict)
    file_lists: dict[tuple[Path, frozenset[str]], list[Path]] = dataclasses.field(default_factory=dict)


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

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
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


def _R4_direct_query_constant_positions(tree: ast.Module) -> set[tuple[int, int]]:
    """收集被 conn.<query>(<SQL 常量>) 直接传参规则命中的常量位置 (lineno, col_offset)，用于去重。"""
    positions: set[tuple[int, int]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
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
    positions = _R4_direct_query_constant_positions(tree)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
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


def _check_R4_fstring_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：检查"以 SQL 关键字开头"的 f-string 模板（绕过路径 2：f-string 拼接）。

    WARNING 语义：DAO 层存在合法 SQL 模板 f-string（报告 03 C7），故不阻断，
    仅提示人工确认拼接值已参数化。
    """
    warnings: list[str] = []
    rel = source_path.relative_to(ROOT)
    for node in ast.walk(tree):
        if not isinstance(node, ast.JoinedStr):
            continue
        consts = [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
        joined = " ".join(consts)
        if _SQL_KEYWORD_LEAD_RE.search(joined):
            warnings.append(
                f"{rel}:{node.lineno}: R4 f-string 以 SQL 关键字开头 — 合法 SQL 模板可忽略；"
                f"若拼接外部输入须参数化 (asyncpg $1, $2, ...): {joined[:80]!r}"
            )
    return warnings


def _check_R4_string_concat_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：检查"以 SQL 关键字开头的字符串字面量参与 BinOp `+` 拼接"（绕过路径 2b）。

    OSS 检视 E2 补充：ruff S608 能识别硬编码 SQL 表达式拼接（17 条），但项目自研
    check_R4_fstring_sql 仅覆盖 f-string 形态，对普通字符串 `+` 拼接（如
    ``sql_insert = "INSERT INTO ..." + col_str + ...``，stock_dao.py:288）存在盲区。
    此处补同语义 WARNING 对齐：DAO 层存在合法占位符拼接（列名来自 ORM 元数据 /
    确定性整数编号），故不阻断，仅提示人工确认拼接值非用户输入。
    """
    warnings: list[str] = []
    try:
        rel = source_path.relative_to(ROOT)
    except ValueError:
        rel = source_path
    for node in ast.walk(tree):
        if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Add):
            continue
        left = node.left
        # 仅检测左操作数为以 SQL 关键字开头的字符串字面量（见 stock_dao INSERT 拼接）
        if not (isinstance(left, ast.Constant) and isinstance(left.value, str)):
            continue
        if not _SQL_KEYWORD_LEAD_RE.search(left.value):
            continue
        if _line_has_noqa_marker(source_path, node.lineno, _R4_NOQA_MARKER):
            continue
        warnings.append(
            f"{rel}:{node.lineno}: R4 字符串拼接以 SQL 关键字开头（OSS E2 盲区补齐）— "
            f"合法占位符拼接可忽略；若拼接外部输入须参数化 (asyncpg $1, $2, ...): {left.value[:60]!r}"
        )
    return warnings


def check_R4_fstring_sql() -> int:
    """R4 补充（review07-G18）：f-string 与字符串拼接 SQL 模板检测，WARNING 输出到 stderr（不阻断）。

    返回 WARNING 条数，供 main() 汇总显示（GATE-05：[PASS] 输出须明示 WARNING 计数，
    避免只看 [PASS] 误以为零违规）。
    """
    warnings: list[str] = []
    for dir_name in ("data", "services", "strategies", "app", "core", "utils", "ui"):
        target_dir = ROOT / dir_name
        if not target_dir.exists():
            continue
        for p in _iter_py_files(target_dir):
            tree = _parse_module(p)
            warnings.extend(_check_R4_fstring_in_tree(tree, p))
            # OSS E2: 补齐 BinOp `+` 拼接形态（stock_dao 类，ruff S608 与自研检查的盲区）
            warnings.extend(_check_R4_string_concat_in_tree(tree, p))
    if warnings:
        print("[WARN] R4 f-string/字符串拼接 SQL 模板（合法用法可忽略，拼接外部输入须参数化）：", file=sys.stderr)
        for w in warnings:
            print(f"  - {w}", file=sys.stderr)
    return len(warnings)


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
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_text_call(node):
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

    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        bindings: dict[str, tuple[str, int]] = {}
        for stmt in fn.body:
            if isinstance(stmt, _R4_NESTED_SCOPE_NODES):
                bindings.clear()  # 嵌套作用域由外层 ast.walk 独立处理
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
    tree = _parse_module(path)
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name) or target.id != "__tablename__":
                continue
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                names.add(node.value.value)
    return names


def _extract_table_definition_keys(path: Path) -> set[str]:
    """从 data_dictionary.py 的 TABLE_DEFINITIONS = {...} 中提取所有 key 字符串字面量。"""
    tree = _parse_module(path)
    keys: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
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
        tree = _parse_module(p)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            bases = _base_class_names(node)
            if "BaseDao" in bases:
                result[node.name] = p
    return result


def _extract_cache_manager_dao_instances(path: Path) -> set[str]:
    """从 CacheManager.__init__ 方法中提取 self.<x>_dao = <ClassName>(...) 调用的 ClassName 集合。

    仅扫描 __init__ 方法体，避免误捕获 read_db/write_db 中的 BaseDao(self.engine) 调用。
    """
    tree = _parse_module(path)
    instantiated: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or node.name != "CacheManager":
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
        tree = _parse_module(p)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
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
            tree = _parse_module(p)
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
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

    for node in ast.walk(tree):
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

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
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
    for node in ast.walk(tree):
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
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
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

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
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

    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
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

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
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
# R20 单位核对（报告模式，warning 不阻断）：策略/回测中已知金额/数量列裸数值比较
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


def _collect_converted_names(tree: ast.Module) -> set[str]:
    """收集函数作用域内由换算调用赋值的变量名。

    已换算阈值通常先赋值给变量（如 ``mv_threshold = threshold_in_data_unit(...)``）再与列比较；
    若不追踪该形态，报告模式会把已换算比较误判为裸比较——这是 AST 原型误报率高的根因。
    仅做函数内简单作用域追踪（Assign/AnnAssign 的 Name 目标），不追踪属性流/跨函数流
    （报告模式可接受轻微过度豁免，换取低误报率）。
    """
    converted: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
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


def _check_R20_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：检查 AST 中已知单位列裸数值大小比较（R20 报告模式）。

    返回 warning 文本列表（R20 报告模式不阻断 exit code）。
    """
    warnings: list[str] = []
    try:
        rel = source_path.relative_to(ROOT)
    except ValueError:
        # 契约测试用临时文件构造 AST（不在 ROOT 下），fallback 到绝对路径显示
        rel = source_path
    visitor = _R20UnitCompareVisitor(_collect_converted_names(tree))
    visitor.visit(tree)
    for lineno, _col, detail in visitor.hits:
        warnings.append(f"R20 单位未核对: {rel}:{lineno} {detail}")
    return warnings


def check_R20() -> int:
    """R20（报告模式，warning 不阻断）：扫描 strategies/ 下已知单位列裸数值比较。

    第一阶段为报告模式：warning 输出到 stderr、不阻断 exit code，全库实测误报率，
    达标后评估升级为硬拦截（第二阶段）。语义与扫描范围见 docs/governance/redlines.yml
    R20（NEW_CODE，仅人工评审；统一入口 threshold_in_data_unit()）。
    返回 WARNING 条数，供 main() 汇总显示（GATE-05）。
    """
    warnings: list[str] = []
    target_dir = ROOT / "strategies"
    if not target_dir.exists():
        return 0
    for p in _iter_py_files(target_dir):
        tree = _parse_module(p)
        warnings.extend(_check_R20_in_tree(tree, p))
    if warnings:
        print(
            f"[WARN] R20 单位未核对 {len(warnings)} 处（报告模式，请人工复核；误报率达标后升级为拦截）：",
            file=sys.stderr,
        )
        for w in warnings:
            print(f"  - {w}", file=sys.stderr)
    return len(warnings)


# ============================================================================
# R24 时点正确性（报告模式，warning 不阻断）：策略/回测中使用「当前快照」维度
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


def _check_R24_in_tree(tree: ast.Module, source_path: Path) -> list[str]:
    """纯函数：检查 AST 中「当前快照」维度表/ORM 类/维度列的使用（R24 报告模式）。

    返回 warning 文本列表（R24 报告模式不阻断 exit code）。命中为「需要人工确认取数时点」的
    候选，非确定违规：确认参与跨期历史区间计算即违规（应改用带生效日期的维度表，或显式声明
    「当期近似」并在结果中标注）；确认仅在同日截面 / 已按 as_of 过滤的上下文中使用则放行。
    """
    warnings: list[str] = []
    try:
        rel = source_path.relative_to(ROOT)
    except ValueError:
        # 契约测试用临时文件构造 AST（不在 ROOT 下），fallback 到绝对路径显示
        rel = source_path
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in _R24_SNAPSHOT_TABLES:
                warnings.append(
                    f"R24 时点正确性: {rel}:{node.lineno} 引用无生效日期的快照维度表 {node.value!r}"
                    f"（历史区间计算中直接使用即前视；须改用带生效日期的维度表或显式声明「当期近似」）"
                )
            elif node.value in _R24_SNAPSHOT_FIELDS:
                warnings.append(
                    f"R24 时点正确性: {rel}:{node.lineno} 引用当前快照行业维度 {node.value!r}"
                    f"（确认是否参与跨期历史区间计算；是则须带生效日期或标注「当期近似」）"
                )
        elif isinstance(node, ast.Name) and node.id in _R24_SNAPSHOT_CLASSES:
            warnings.append(
                f"R24 时点正确性: {rel}:{node.lineno} 引用无生效日期的快照维度 ORM 类 {node.id}"
                f"（历史区间计算中直接使用即前视；须改用带生效日期的维度表或显式声明「当期近似」）"
            )
    return warnings


def check_R24() -> int:
    """R24（报告模式，warning 不阻断）：扫描 strategies/ 下对「当前快照」维度的使用。

    第一阶段为报告模式：warning 输出到 stderr、不阻断 exit code，全库实测误报率，
    达标后评估升级为硬拦截（第二阶段）。语义见 docs/governance/redlines.yml R24
    （NEW_CODE；统一判据：取数时点不得晚于被决策交易日，正本见
    docs/patterns/backtest-correctness.md）。返回 WARNING 条数，供 main() 汇总（GATE-05）。
    """
    warnings: list[str] = []
    target_dir = ROOT / "strategies"
    if not target_dir.exists():
        return 0
    for p in _iter_py_files(target_dir):
        tree = _parse_module(p)
        warnings.extend(_check_R24_in_tree(tree, p))
    if warnings:
        print(
            f"[WARN] R24 时点正确性 {len(warnings)} 处（报告模式，请人工复核取数时点；误报率达标后升级为拦截）：",
            file=sys.stderr,
        )
        for w in warnings:
            print(f"  - {w}", file=sys.stderr)
    return len(warnings)


# ============================================================================
# R21 缺失值伪装（报告模式，warning 不阻断）：业务语义字段被填充 0 / 50 等合法具体值
# ============================================================================

# R21 扫描域与可行性原型 PrototypeScanner.SCAN_DIRS["R21"] 一致
# （score/ai_score/confidence 的填充点集中在策略层与服务层）
_R21_SCAN_DIRS = ("services", "strategies")


def check_R21() -> int:
    """R21（报告模式，warning 不阻断）：扫描业务语义字段被填充 0 / 50 的伪装赋值。

    检测逻辑复用可行性原型 scripts/prototype_business_redlines.py 的 MissingMaskingVisitor
    （单一实现，避免双实现漂移），覆盖 masking_assign（score / ai_score / confidence 被赋
    0 / 50，含三元 else 分支）与 masking_fillna_lowconf（fillna / fill 0 / 50）。

    第一阶段为报告模式：warning 输出到 stderr、不阻断 exit code，全库实测误报率，达标后
    评估升级为硬拦截；升级期限与翻转触发见 docs/governance/ruleset-changelog.md
    「R21 报告模式升级期限」。返回 WARNING 条数，供 main() 汇总显示（GATE-05）。
    """
    warnings: list[str] = []
    for sub in _R21_SCAN_DIRS:
        target_dir = ROOT / sub
        if not target_dir.exists():
            continue
        for p in _iter_py_files(target_dir):
            tree = _parse_module(p)
            visitor = MissingMaskingVisitor()
            visitor.cur_file = p.relative_to(ROOT).as_posix()
            visitor.visit(tree)
            for hit in visitor.hits:
                defect_id = hit.get("defect_id")
                tag = f" [{defect_id}]" if defect_id else ""
                warnings.append(f"R21 缺失值伪装: {hit['file']}:{hit['lineno']} {hit['detail']}{tag}")
    if warnings:
        print(
            f"[WARN] R21 缺失值伪装 {len(warnings)} 处（报告模式，请人工复核；误报率达标后升级为拦截）：",
            file=sys.stderr,
        )
        for w in warnings:
            print(f"  - {w}", file=sys.stderr)
    return len(warnings)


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
    ]
    # R4 f-string SQL 模板为 WARNING（不阻断），输出到 stderr；返回计数供 [PASS] 汇总（GATE-05）
    # R20 单位核对 / R21 缺失值伪装 / R24 时点正确性为 WARNING（报告模式，不阻断），输出到 stderr
    warn_count = check_R4_fstring_sql() + check_R20() + check_R21() + check_R24()
    all_errors: list[str] = []
    for _, errs in checks:
        all_errors.extend(errs)

    if all_errors:
        print("[FAIL] 红线自动化检查失败：", file=sys.stderr)
        for err in all_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(
        "[PASS] 红线自动化检查通过（R4/R12/R13/R14/R15/R16 + R_no_bare_ft_colors_in_ui + R_no_bare_font_size_in_ui + R_tushare_token_log + R_lazy_import_whitelist + R4 text(f) DAT-08 + UIX-10 渲染副作用 + R22 水位线单调性）"
        + (
            f"；含 {warn_count} 条 WARNING（R4 f-string SQL / R20 单位核对 / R21 缺失值伪装 / R24 时点正确性，不阻断但请人工复核）"
            if warn_count
            else ""
        )
    )
    return 0


def main() -> int:
    """CLI 入口：扫描输入不可用时失败关闭（exit 1），不以「未完成」冒充「无问题」。

    全部检查在同一个 ``_scan_context()`` 内执行：每个 ``.py`` 只读取并 ``ast.parse()``
    一次，退出即释放缓存（不跨调用驻留，避免测试间状态污染）。
    """
    try:
        with _scan_context():
            return _run_checks()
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
    sys.exit(main())
