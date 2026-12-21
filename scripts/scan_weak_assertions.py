"""CI 健康度脚本：扫描测试文件中的弱断言。

检测模式：
- assert True / assert 1  （裸布尔断言）
- pass  （空测试体，仅 docstring）
- mock.assert_called() / mock.assert_called_once()  （Mock 弱断言，不验证参数）
- assert m.called is True / assert m.called  （Mock.called 裸布尔标志）
- assert len(mock.calls) >= 1 / assert len(mock.call_args_list) >= 1  （仅验证调用次数）
- pytest.raises(SomeError) 后无进一步断言  （仅验证抛异常不验 message/type）
- print(...) 替代断言  （测试中用 print 输出而非 assert）
- assert X is not None 作为函数唯一终态  （仅验证存在性，不验证行为/参数）

模式：
    python scripts/scan_weak_assertions.py
        默认 advisory 模式，发现弱断言只打印 ::warning，退出码 0。
    python scripts/scan_weak_assertions.py --strict
        发现任何弱断言即返回 1（用于全量门禁）。
    python scripts/scan_weak_assertions.py --base <baseline.json>
        增量门禁：与 baseline 对比，仅新增弱断言使 CI 失败（退出码 1）。
        同一签名的出现次数按 Counter 配额比较：同文件复制弱断言也阻断。
        同时检查 baseline 文件条目数只能下降不能上升（对比 git ref 旧版本）。
        CI 必须追加 --baseline-ref origin/main --require-baseline-ref：比较基准不可用、
        基线损坏、测试文件语法异常一律 exit 2（fail-closed，禁止静默跳过）。
    python scripts/scan_weak_assertions.py --update-baseline <baseline.json>
        用当前扫描结果覆盖 baseline 文件（开发态使用，不检查 shrink）。
        既有 KPI 元数据（target_total / target_date / created_at / policy / stages）原样保留；
        需要一次性增长授权时用 --growth-audit-reason/--growth-audit-approved-by/
        --growth-audit-pr 写入 growth_audit 审计条目（to_total 取本次条目数）。

行内白名单：
    assert True  # noqa: weak-assertion <reason>
    跳过该行弱断言检测。<reason> 必填，简短说明为何该断言是充分的。

退出码：
    0: 通过（无新增弱断言 / advisory / baseline 未增长）
    1: 发现新增弱断言 或 baseline 数量上升
    2: 路径不存在 或 扫描输入不可用（fail-closed：baseline 缺失/损坏、测试文件语法异常、
       比较基准 git ref 不可用）
"""

import argparse
import ast
import hashlib
import itertools
import json
import os
import re
import subprocess
import sys
from collections import Counter, deque
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

# 以 `python scripts/scan_weak_assertions.py` 方式运行时 sys.path[0] 指向 scripts/，
# utils 包位于仓库根目录，需显式补齐（同 check_theme_contrast.py 等脚本惯例）
_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:  # 同目录公共棘轮库（scripts/ 已在本脚本 sys.path）
    import ratchet_common
except ImportError:  # pragma: no cover - 以 scripts.* 包形式导入时
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ratchet_common


def _get_now():
    """延迟导入 ``utils.time_utils.get_now``（常驻 guard 需纯标准库即可运行）。"""
    from utils.time_utils import get_now

    return get_now()


# Mock 弱断言方法名（不验证调用参数）
WEAK_MOCK_METHODS = frozenset(
    {
        "assert_called",
        "assert_called_once",
    }
)

# 测试函数既可能是同步 def，也可能是 async def（pytest 支持 async 测试）
TestFunction = ast.FunctionDef | ast.AsyncFunctionDef

WHITELIST_RE = re.compile(
    r"#\s*noqa:\s*weak-assertion\s+\S+.+?$",
    re.IGNORECASE,
)

# baseline 写回时原样保留的元数据字段（下降 KPI 与序列化版本），避免覆盖抹除
_PRESERVED_METADATA_KEYS = (
    "version",
    "baseline_count",
    "target_total",
    "target_date",
    "created_at",
    "policy",
    "stages",
    "baseline_commit",
)

# 一次性增长审计条目必填字段（值为空即视为无效，不做豁免）
_GROWTH_AUDIT_FIELDS = ("reason", "approved_by", "pr")


class ScanInputError(RuntimeError):
    """扫描输入不可用：baseline 缺失/损坏或测试文件无法解析。

    语义与 ``check_redlines.py`` 的 ``ScanInputError`` 一致：fail-closed，
    确保「检查未完成」不会被当作「无问题」。
    """


@dataclass(frozen=True)
class WeakAssertion:
    """单条弱断言记录。

    Attributes:
        rel_path: 相对扫描根的路径（用于 baseline 索引与显示）。
        line_no: 行号（仅显示参考，不参与签名匹配，容忍行号漂移）。
        issue_type: weak_assert / empty_test / weak_mock。
        detail: 人类可读描述。
        source_line: 该行原始源代码（用于签名计算与白名单检测）。
    """

    rel_path: str
    line_no: int
    issue_type: str
    detail: str
    source_line: str


def make_signature(rel_path: str, issue_type: str, source_line: str) -> tuple[str, str, str]:
    """构造弱断言签名：(rel_path, issue_type, normalized_source_line)。

    归一化：strip + lower，容忍缩进/大小写差异。行号不参与签名，
    因此代码编辑导致的行号漂移不会误报新增。

    契约：签名只描述「哪一类弱断言」，出现次数由 ``compute_new_issues`` 的
    Counter 配额单独比较——同一签名在 baseline 中出现 1 次、current 中出现 2 次
    会判 1 条新增（同文件复制弱断言不再逃逸）。
    """
    return (rel_path, issue_type, source_line.strip().lower())


def is_whitelisted(source_line: str) -> bool:
    """检测行内 `# noqa: weak-assertion <reason>` 白名单。

    reason 必填（至少一个非空 token），无 reason 的 noqa 不算白名单。
    """
    return bool(WHITELIST_RE.search(source_line))


def _is_weak_assert(node: ast.AST) -> bool:
    """判断 assert 语句是否为弱断言（assert True / assert 1）。"""
    if isinstance(node, ast.Assert):
        if isinstance(node.test, ast.Constant) and node.test.value is True:
            return True
        if isinstance(node.test, ast.Constant) and node.test.value == 1:
            return True
    return False


def _is_empty_test(body: list) -> bool:
    """判断测试方法体是否为空（仅 pass 或 docstring）。"""
    if not body:
        return True
    real_stmts = [s for s in body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
    if not real_stmts:
        return True
    return len(real_stmts) == 1 and isinstance(real_stmts[0], ast.Pass)


def _is_weak_mock_assert(node: ast.AST) -> bool:
    """判断是否为 Mock 弱断言（mock.assert_called() 等表达式语句）。"""
    if not isinstance(node, ast.Expr):
        return False
    val = node.value
    if not isinstance(val, ast.Call):
        return False
    func = val.func
    if not isinstance(func, ast.Attribute):
        return False
    return func.attr in WEAK_MOCK_METHODS


def _is_weak_called_flag(node: ast.AST) -> bool:
    """判断是否为 Mock.called 裸布尔标志断言。

    匹配模式：
    - assert m.called is True
    - assert m.called

    不匹配（强断言）：
    - assert m.call_args is not None  （验了 call_args 属性）
    """
    if not isinstance(node, ast.Assert):
        return False
    test = node.test
    # assert m.called is True
    if isinstance(test, ast.Compare) and isinstance(test.ops[0], ast.Is):
        left = test.left
        if isinstance(left, ast.Attribute) and left.attr == "called":
            return True
    # assert m.called
    return isinstance(test, ast.Attribute) and test.attr == "called"


def _is_weak_call_count(node: ast.AST, parent_func: TestFunction | None) -> bool:
    """判断是否为仅验证调用次数的弱断言。

    匹配模式：
    - assert len(mock.calls) >= 1
    - assert len(mock.call_args_list) >= 1
    - assert len(mock.calls) == 2  （仅次数无后续参数断言）

    不匹配（强断言）：
    - 同函数体内有 assert m.call_args_list[i] == ... 等内容断言
    """
    if not isinstance(node, ast.Assert):
        return False
    test = node.test
    # assert <compare> where left is len(call)
    if not isinstance(test, ast.Compare):
        return False
    left = test.left
    if not isinstance(left, ast.Call) or not isinstance(left.func, ast.Name):
        return False
    if left.func.id != "len":
        return False
    arg = left.args[0] if left.args else None
    if not isinstance(arg, ast.Attribute):
        return False
    # 匹配 .calls / .call_args_list
    if arg.attr not in ("calls", "call_args_list"):
        return False
    # 检查同函数体内是否有其他针对 call_args_list/call_args/calls 的强断言
    if parent_func is not None:
        for child in _iter_own_func_nodes(parent_func):
            if child is node or not isinstance(child, ast.Assert):
                continue
            if _has_call_args_assertion(child):
                return False
    return True


def _has_call_args_assertion(node: ast.Assert) -> bool:
    """判断 assert 语句是否包含 call_args/call_args_list[i] 形式的内容断言。

    匹配（强断言，排除 weak_call_count）：
    - assert m.call_args_list[0] == call(1)
    - assert m.call_args == call(1)

    不匹配：
    - assert len(m.call_args_list) == 2  （自身 weak_call_count 形式）
    """
    for child in ast.walk(node):
        # 检查 m.call_args_list[i] 形式（Subscript + Attribute）
        if isinstance(child, ast.Subscript):
            val = child.value
            if isinstance(val, ast.Attribute) and val.attr in (
                "call_args",
                "call_args_list",
                "calls",
            ):
                return True
    return False


def _is_weak_raises_only(node: ast.AST, parent_func: TestFunction | None) -> bool:
    """判断 pytest.raises(SomeError) 后无进一步断言。

    匹配模式（弱断言）：
    - with pytest.raises(ValueError):\\n    func()  （无 match= / 无 as）
    - with pytest.raises(ValueError) as exc:\\n    func()  （exc 在 with 块后再未被使用）

    不匹配（强断言）：
    - pytest.raises(ValueError, match='...')
    - with pytest.raises(...) as exc_info: + 后续语句引用 exc_info
      （直接断言 / 别名后断言 / 交给 _expect_error 等断言 helper 均属此列）
    """
    if not isinstance(node, ast.With):
        return False
    for item in node.items:
        ctx = item.context_expr
        if not isinstance(ctx, ast.Call):
            continue
        func = ctx.func
        if not (isinstance(func, ast.Attribute) and func.attr == "raises"):
            continue
        # 有 match= 关键字参数不算弱断言
        if any(kw.arg == "match" for kw in ctx.keywords):
            return False
        var = item.optional_vars
        if var is None:
            return True
        if not isinstance(var, ast.Name):
            # 解构/属性等非简单变量目标无法追踪引用，保守判为弱断言（fail-closed）
            return True
        return not _is_variable_used_after(var.id, node, parent_func)
    return False


def _is_variable_used_after(name: str, with_node: ast.With, parent_func: TestFunction | None) -> bool:
    """判断 with 块之后的同函数语句是否引用了变量名。

    原实现仅凭 ``as exc_info`` 存在就放行，``as _`` 可一键绕过弱断言检测（M1-4）。
    这里要求变量在 with 块之后真正被读取：既覆盖 ``assert ... exc_info ...``，
    也覆盖 ``error = exc_info.value`` / ``_expect_error(exc_info, ...)`` 等
    「断言前置处理 / 断言 helper」形态，避免把强断言误判为弱断言。
    仅在 with 块内部使用（如 ``func(exc_info)``）不算进一步验证。
    """
    nodes: Iterator[ast.AST] = (
        _iter_own_func_nodes(parent_func) if parent_func is not None else iter(ast.walk(with_node))
    )
    end_line = getattr(with_node, "end_lineno", None) or with_node.lineno
    for child in nodes:
        if child is with_node:
            continue
        if (getattr(child, "lineno", 0) or 0) <= end_line:
            continue
        if isinstance(child, ast.Name) and child.id == name and isinstance(child.ctx, ast.Load):
            return True
    return False


def _is_weak_print(node: ast.AST, parent_func: TestFunction | None) -> bool:
    """判断 print() 是否替代断言（仅在 test_ 函数内且无后续 assert 时报。

    匹配模式（弱断言）：
    - test_ 函数内 print(result)  且函数体内无其他 assert 语句

    不匹配（强断言）：
    - 非 test_ 函数（helper 等调试输出）
    - test_ 函数内 print + 后续 assert（print 仅作调试输出）
    """
    if not isinstance(node, ast.Expr):
        return False
    val = node.value
    if not isinstance(val, ast.Call):
        return False
    func = val.func
    if not isinstance(func, ast.Name):
        return False
    if func.id != "print":
        return False
    if parent_func is None or not parent_func.name.startswith("test_"):
        return False
    # 检查函数体内是否有其他 assert 语句（排除嵌套函数作用域）
    return all(not (isinstance(child, ast.Assert) and child is not node) for child in _iter_own_func_nodes(parent_func))


def _is_is_not_none_assert(node: ast.AST) -> bool:
    """判断 assert 是否为 `assert X is not None` 形式。"""
    if not isinstance(node, ast.Assert):
        return False
    test = node.test
    if not isinstance(test, ast.Compare):
        return False
    if not test.ops or not isinstance(test.ops[0], ast.IsNot):
        return False
    right = test.comparators[0] if test.comparators else None
    return isinstance(right, ast.Constant) and right.value is None


def _is_weak_is_not_none_terminal(node: ast.AST, parent_func: TestFunction | None) -> bool:
    """判断 `assert X is not None` 是否作为函数内唯一终态断言（弱断言）。

    匹配模式（弱断言）：
    - test_ 函数内 `assert X is not None`，且函数体内仅含此类断言，
      无其他内容断言（如 ``assert result == expected`` / ``assert "x" in s`` 等）。

    不匹配（强断言 / 链式非终态）：
    - 函数内还有其他非 `is not None` 的断言（说明 `is not None` 是
      前置条件，函数有真实意图断言）。
    - 不在 test_ 函数内（helper 等不报）。
    """
    if not isinstance(node, ast.Assert):
        return False
    if not _is_is_not_none_assert(node):
        return False
    if parent_func is None or not parent_func.name.startswith("test_"):
        return False
    for child in _iter_own_func_nodes(parent_func):
        if child is node or not isinstance(child, ast.Assert):
            continue
        if not _is_is_not_none_assert(child):
            return False
    return True


def _check_function_is_not_none_ratio(
    func: TestFunction, threshold: float = 0.40
) -> tuple[bool, int, int, float, ast.Assert | None]:
    """检查测试函数内部 `assert X is not None` 的比例是否超过 threshold (>40%)。

    仅当函数内总断言数 >= 2 时生效。返回 (is_over_threshold, inn_count, total_asserts, ratio, first_node)。
    """
    total_asserts = 0
    inn_count = 0
    first_node: ast.Assert | None = None
    for child in _iter_own_func_nodes(func):
        if isinstance(child, ast.Assert):
            total_asserts += 1
            if _is_is_not_none_assert(child):
                inn_count += 1
                if first_node is None:
                    first_node = child
    if total_asserts < 2:
        return False, inn_count, total_asserts, 0.0, None
    ratio = inn_count / total_asserts
    return ratio > threshold, inn_count, total_asserts, ratio, first_node


def _iter_own_func_nodes(func: TestFunction) -> Iterator[ast.AST]:
    """遍历函数自身作用域的节点，不进入嵌套函数 / lambda / 类定义。

    用 BFS（与 ``ast.walk`` 顺序一致）保证同一函数内断言的遍历顺序稳定。
    裁剪嵌套作用域可避免 helper 内的断言影响外层测试函数的
    ``is not None`` / print / call-count 判定（断言应归属其所属函数）。
    """
    queue: deque[ast.AST] = deque([func])
    while queue:
        node = queue.popleft()
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            queue.append(child)


def _build_parent_func_map(tree: ast.AST) -> dict[int, TestFunction | None]:
    """构建 AST 节点 → 最近封闭函数定义的映射（键为 ``id(node)``）。

    相比按 ``lineno`` 区间匹配，映射能区分嵌套函数：helper 内的节点归属于
    helper，而不是外层 ``test_`` 函数，避免断言/print 被错误归属。
    同步 def、async def 与 class 均作为作用域边界（类体语句不归属外层函数）。
    """
    parent_map: dict[int, TestFunction | None] = {}
    stack: list[tuple[ast.AST, TestFunction | None]] = [(tree, None)]
    while stack:
        node, current = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            parent_map[id(node)] = current
            current = node
        elif isinstance(node, ast.ClassDef):
            parent_map[id(node)] = current
            current = None
        else:
            parent_map[id(node)] = current
        for child in ast.iter_child_nodes(node):
            stack.append((child, current))
    return parent_map


def _find_parent_func(node: ast.AST, parent_map: dict[int, TestFunction | None]) -> TestFunction | None:
    """查找 node 的所属函数（最近封闭 def/async def，按 AST 父子关系精确匹配）。"""
    return parent_map.get(id(node))


def scan_file(filepath: Path, rel_path: str | None = None) -> list[WeakAssertion]:
    """扫描单个测试文件，返回弱断言列表（已过滤白名单）。

    Args:
        filepath: 文件绝对路径。
        rel_path: 相对路径（用于 baseline 索引）；None 时用 filepath 自身。

    Raises:
        ScanInputError: 文件不可读或语法异常（fail-closed，不静默跳过）。
            异常消息仅含路径与异常类型，不含源码内容（避免敏感信息泄露）。
    """
    rel = rel_path if rel_path is not None else str(filepath)
    issues: list[WeakAssertion] = []
    try:
        source_text = filepath.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ScanInputError(f"无法读取扫描输入 {filepath}: {type(exc).__name__}") from exc
    try:
        tree = ast.parse(source_text, filename=str(filepath))
    except SyntaxError as exc:
        raise ScanInputError(f"无法解析扫描输入 {filepath}: SyntaxError") from exc
    source_lines = source_text.splitlines()

    # 先收集所有 test_ 函数节点（同步 def 与 async def），用于函数级规则
    test_funcs: list[TestFunction] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            test_funcs.append(node)
    parent_map = _build_parent_func_map(tree)

    # 1. 检查测试函数级别的 is not None 占比是否 > 40%
    for tf in test_funcs:
        is_over, inn_cnt, tot_cnt, ratio, first_inn = _check_function_is_not_none_ratio(tf, threshold=0.40)
        if is_over and first_inn is not None:
            line_no = getattr(first_inn, "lineno", None) or tf.lineno
            if isinstance(line_no, int):
                source_line = source_lines[line_no - 1] if 0 < line_no <= len(source_lines) else ""
                if not is_whitelisted(source_line):
                    issues.append(
                        WeakAssertion(
                            rel_path=rel,
                            line_no=line_no,
                            issue_type="weak_is_not_none_ratio",
                            detail=f"is not None 断言占比过高 ({inn_cnt}/{tot_cnt} = {ratio:.1%}) > 40% in {tf.name}",
                            source_line=source_line,
                        )
                    )

    for node in ast.walk(tree):
        # 仅处理有 lineno 的语句级节点（跳过 Module/arguments/Load 等内部节点）
        node_lineno = getattr(node, "lineno", None)
        if node_lineno is None:
            continue
        line_no: int | None = None
        issue_type: str | None = None
        detail: str | None = None
        parent_func: TestFunction | None = _find_parent_func(node, parent_map)

        if _is_weak_assert(node):
            line_no = node_lineno
            issue_type = "weak_assert"
            detail = "assert True / assert 1"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            if _is_empty_test(node.body):
                line_no = node_lineno
                issue_type = "empty_test"
                detail = f"空测试方法: {node.name}"
        elif _is_weak_mock_assert(node):
            line_no = node_lineno
            issue_type = "weak_mock"
            detail = "Mock 弱断言（不验证参数）"
        elif _is_weak_called_flag(node):
            line_no = node_lineno
            issue_type = "weak_called_flag"
            detail = "assert m.called 裸布尔标志（不验证调用参数）"
        elif _is_weak_call_count(node, parent_func):
            line_no = node_lineno
            issue_type = "weak_call_count"
            detail = "assert len(mock.calls) >= N 仅验证次数"
        elif _is_weak_raises_only(node, parent_func):
            line_no = node_lineno
            issue_type = "weak_raises_only"
            detail = "pytest.raises 后无进一步断言"
        elif _is_weak_is_not_none_terminal(node, parent_func):
            line_no = node_lineno
            issue_type = "weak_is_not_none"
            detail = "assert X is not None 作为函数唯一终态（链式非终态除外）"
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            if _is_weak_print(node, parent_func):
                line_no = node_lineno
                issue_type = "weak_print"
                detail = "print() 替代断言（无后续 assert）"

        if line_no is None or issue_type is None or detail is None:
            continue

        source_line = source_lines[line_no - 1] if 0 < line_no <= len(source_lines) else ""
        if is_whitelisted(source_line):
            continue

        issues.append(
            WeakAssertion(
                rel_path=rel,
                line_no=line_no,
                issue_type=issue_type,
                detail=detail,
                source_line=source_line,
            )
        )

    return issues


def scan_directory(root: Path) -> list[WeakAssertion]:
    """扫描目录或单个文件，返回 WeakAssertion 列表（rel_path 相对 root）。

    支持两种 ``root`` 形式：
    - 目录：``rglob("test_*.py")`` 递归扫描所有 test_*.py。
    - 单文件：直接扫描该文件（``--path tests/unit/x.py`` 模式）。
      ``Path.rglob`` 对文件路径返回空迭代器，需显式分发。
    """
    results: list[WeakAssertion] = []
    if root.is_file():
        results.extend(scan_file(root, rel_path=root.name))
        return results
    for filepath in root.rglob("test_*.py"):
        try:
            rel = filepath.relative_to(root).as_posix()
        except ValueError:
            rel = str(filepath)
        results.extend(scan_file(filepath, rel_path=rel))
    return results


def _read_baseline_document(path: Path) -> dict[str, object]:
    """读取并校验 baseline JSON 文档结构。

    Raises:
        ScanInputError: 文件缺失、不可读、JSON 损坏、顶层非对象、entries 非数组，
            或 total 与 entries 数量不一致（防篡改/半写坏文件被当作空基线）。
    """
    if not path.exists():
        raise ScanInputError(f"baseline 文件不存在：{path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ScanInputError(f"baseline 不可读 {path}: {type(exc).__name__}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ScanInputError(f"baseline JSON 损坏：{path}") from exc
    if not isinstance(data, dict):
        raise ScanInputError(f"baseline 顶层必须是 JSON 对象：{path}")
    entries = data.get("entries")
    if not isinstance(entries, list):
        raise ScanInputError(f"baseline 缺少 entries 数组：{path}")
    _declared_total(data, str(path), entries, require_match=True)
    return data


def _declared_total(
    data: dict[str, object],
    source: str,
    entries: list[object],
    *,
    require_match: bool,
) -> int:
    """返回 baseline 的权威条目数。

    Args:
        data: baseline 文档。
        source: 错误消息中的来源标识（路径或 ref:path）。
        entries: 已校验为 list 的 entries。
        require_match: True 时要求 total 与 entries 数量严格一致（当前工作区文件，
            拒绝「改 total 冒充收缩」）；False 时仅校验类型（git ref 中的旧文件，
            以 total 为权威，兼容历史写法）。

    Raises:
        ScanInputError: total 存在但不是整数，或 require_match 且数量不一致。
    """
    actual = len(entries)
    declared = data.get("total")
    if declared is None:
        return actual
    if type(declared) is not int:
        raise ScanInputError(f"{source} 的 total 必须是整数")
    if require_match and declared != actual:
        raise ScanInputError(f"{source} 的 total({declared}) 与 entries 数量({actual}) 不一致")
    return declared


def _entries_from_document(data: dict[str, object], path: Path) -> list[WeakAssertion]:
    """把已校验的 baseline 文档转换为弱断言条目（结构非法即 fail-closed）。"""
    raw_entries = data["entries"]
    if not isinstance(raw_entries, list):
        raise ScanInputError(f"baseline 缺少 entries 数组：{path}")
    result: list[WeakAssertion] = []
    for index, entry in enumerate(raw_entries):
        if not isinstance(entry, dict):
            raise ScanInputError(f"baseline 条目 #{index} 不是 JSON 对象：{path}")
        missing = [key for key in ("file", "type", "source_line") if not isinstance(entry.get(key), str)]
        if missing:
            raise ScanInputError(f"baseline 条目 #{index} 缺少字符串字段 {missing}：{path}")
        line = entry.get("line", 0)
        if type(line) is not int:
            raise ScanInputError(f"baseline 条目 #{index} 的 line 必须是整数：{path}")
        result.append(
            WeakAssertion(
                rel_path=str(entry["file"]),
                line_no=line,
                issue_type=str(entry["type"]),
                detail=str(entry.get("detail", "")),
                source_line=str(entry["source_line"]),
            )
        )
    return result


def load_baseline(path: Path) -> list[WeakAssertion]:
    """加载 baseline 文件。

    Raises:
        ScanInputError: 文件缺失/损坏/结构非法（fail-closed）。
            原实现返回空列表会让「基线被误改坏」静默退化为「无基线」。
    """
    return _entries_from_document(_read_baseline_document(path), path)


def save_baseline(
    path: Path,
    entries: list[WeakAssertion],
    growth_audit_entry: dict[str, object] | None = None,
    *,
    baseline_commit: str | None = None,
) -> None:
    """序列化 baseline 文件，保留既有 KPI 元数据与历史增长审计。

    覆盖写不得抹掉 ``baseline_count`` / ``target_total`` / ``target_date`` /
    ``created_at`` / ``policy`` / ``version``（原实现只写 version/total/entries，
    丢失下降 KPI 与序列化版本，M1-3）。

    Args:
        path: baseline 文件路径。
        entries: 弱断言列表。
        growth_audit_entry: 可选的一次性增长审计条目
            ``{"to_total", "reason", "approved_by", "pr"}``，追加到 ``growth_audit``。
    """
    data: dict[str, object] = {"version": 1}
    growth_audit: list[dict[str, object]] = []
    if path.exists():
        existing = _read_baseline_document(path)
        for key in _PRESERVED_METADATA_KEYS:
            if key in existing:
                data[key] = existing[key]
        growth_audit = _read_growth_audit(existing, str(path))
    if growth_audit_entry is not None:
        growth_audit.append(growth_audit_entry)

    data["total"] = len(entries)
    data["entries"] = [
        {
            "file": e.rel_path,
            "line": e.line_no,
            "type": e.issue_type,
            "detail": e.detail,
            "source_line": e.source_line,
        }
        for e in entries
    ]
    if growth_audit:
        data["growth_audit"] = growth_audit
    if baseline_commit is not None:
        data["baseline_commit"] = baseline_commit
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def compute_new_issues(current: list[WeakAssertion], baseline: list[WeakAssertion]) -> list[WeakAssertion]:
    """对比当前扫描结果与 baseline，返回新增弱断言列表。

    增量判定为签名出现次数配额（Counter）：同一签名在 current 中的出现次数
    超过 baseline 中的次数即视为新增，多出的实例逐条返回（白名单已在
    ``scan_file`` 阶段过滤）。行号不参与签名，因此仅行号漂移 → 0 条新增；
    rel_path 参与签名，不同文件的同文本仍分别匹配。

    原 set 差集语义会让「同文件复制一份已基线化的弱断言」逃逸（M1-3），
    现已改为配额比较，由 ``tests/unit/test_scan_weak_assertions.py`` 的
    ``TestDiffMode`` 固化。本函数只做纯比较：不读取、不写回 baseline 文件。
    """
    allowed = Counter(make_signature(e.rel_path, e.issue_type, e.source_line) for e in baseline)
    used: Counter[tuple[str, str, str]] = Counter()
    new_issues: list[WeakAssertion] = []
    for issue in current:
        signature = make_signature(issue.rel_path, issue.issue_type, issue.source_line)
        used[signature] += 1
        if used[signature] > allowed[signature]:
            new_issues.append(issue)
    return new_issues


def _git_show_file(ref: str, file_rel: str) -> str | None:
    """通过 git show 读取指定 ref 下的文件内容。失败返回 None。"""
    try:
        result = subprocess.run(
            ["git", "show", f"{ref}:{file_rel}"],
            capture_output=True,
            text=True,
            check=False,
            encoding="utf-8",
        )
    except (FileNotFoundError, OSError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _read_growth_audit(data: dict[str, object], source: str) -> list[dict[str, object]]:
    """读取 growth_audit 数组（一次性增长授权审计条目）。

    Raises:
        ScanInputError: growth_audit 存在但不是数组 / 含非对象条目。
    """
    raw = data.get("growth_audit")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ScanInputError(f"{source} 的 growth_audit 必须是数组")
    audit: list[dict[str, object]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ScanInputError(f"{source} 的 growth_audit 条目 #{index} 不是 JSON 对象")
        audit.append(item)
    return audit


def _is_complete_growth_audit_entry(entry: dict[str, object]) -> bool:
    """审计条目是否完整：to_total 整数 + reason/approved_by/pr 均非空字符串。"""
    if type(entry.get("to_total")) is not int:
        return False
    return all(isinstance(entry.get(field), str) and str(entry[field]).strip() for field in _GROWTH_AUDIT_FIELDS)


def _audit_target(entry: dict[str, object]) -> int | None:
    """返回审计条目的 to_total（非整数返回 None，供身份比较使用）。"""
    value = entry.get("to_total")
    return value if type(value) is int else None


def check_baseline_shrink(
    baseline_path: Path,
    ref: str = "origin/main",
    require_ref: bool = False,
) -> tuple[bool, int, int]:
    """检查 baseline 条目数只能下降不能上升。

    增长豁免只认「本次相对 ``ref`` 新增的 growth_audit 审计条目」：条目必须完整
    （reason/approved_by/pr 非空）且 ``to_total == current_total``，并且旧版本
    （``ref``）中不存在同 ``to_total`` 的条目——否则历史条目的理由可被永久复用。
    顶层常驻字符串 ``growth_justification`` 已废弃，不再参与判定。

    Args:
        baseline_path: 当前 baseline 文件路径。
        ref: 比较基准 git ref。
        require_ref: True（CI 必须传）时比较基准不可用即抛错 fail-closed；
            False（本地默认）时打印告警并跳过收缩比较，由 CI 兜底。

    Returns:
        (ok, current_total, old_total)。old_total 为 -1 表示未取得比较基准。

    Raises:
        ScanInputError: baseline 损坏、比较基准内容损坏，或 require_ref 且 ref 不可用。
    """
    document = _read_baseline_document(baseline_path)
    current = _entries_from_document(document, baseline_path)
    current_total = len(current)
    current_audit = _read_growth_audit(document, str(baseline_path))

    # baseline_path 相对仓库根的路径，用于 git show
    try:
        file_rel = baseline_path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        file_rel = baseline_path.as_posix()

    old_content = _git_show_file(ref, file_rel)
    if old_content is None:
        if require_ref:
            raise ScanInputError(f"无法读取 git ref {ref} 中的 baseline（{file_rel}）")
        return True, current_total, -1

    try:
        old_data = json.loads(old_content)
    except json.JSONDecodeError as exc:
        raise ScanInputError(f"git ref {ref} 中的 baseline JSON 损坏：{file_rel}") from exc
    if not isinstance(old_data, dict) or not isinstance(old_data.get("entries"), list):
        raise ScanInputError(f"git ref {ref} 中的 baseline 结构非法：{file_rel}")
    old_total = _declared_total(old_data, f"{ref}:{file_rel}", old_data["entries"], require_match=False)

    if current_total <= old_total:
        return True, current_total, old_total

    old_audit = _read_growth_audit(old_data, f"{ref}:{file_rel}")
    old_targets = {_audit_target(entry) for entry in old_audit}
    for entry in current_audit:
        if not _is_complete_growth_audit_entry(entry):
            continue
        if entry["to_total"] == current_total and entry["to_total"] not in old_targets:
            return True, current_total, old_total
    return False, current_total, old_total


# ============================================================================
# 逐文件棘轮（S3-3）：改名继承 / --guard / --shrink-baseline / 静态快照
# ============================================================================

_SNAPSHOT_SCHEMA_VERSION = 1
_SNAPSHOT_METRIC = "weak_assertions"
_BASELINE_FILE_REL = "tests/weak_assertion_baseline.json"
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_TREE_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def _git_run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", check=False)


def _git_base_env() -> str:
    value = (os.environ.get("RATCHET_GIT_BASE") or "").strip()
    return "" if not value or value == "0" * 40 else value


def _workspace_baseline_commit(path: Path) -> str | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    value = raw.get("baseline_commit") if isinstance(raw, dict) else None
    if isinstance(value, str) and _COMMIT_SHA_RE.fullmatch(value) and value.strip("0"):
        return value
    return None


def _baseline_key(git_path: str) -> str | None:
    """git 路径 → baseline 签名空间（相对 ``tests/``）。"""
    prefix = "tests/"
    return git_path[len(prefix) :] if git_path.startswith(prefix) else None


def load_rename_map(baseline_path: Path, *, git_base: str | None = None, cached: bool = False) -> dict[str, str]:
    """baseline 路径的 ``git diff -M50%`` 改名映射（键为相对 ``tests/`` 的路径）。

    与 ``scripts/check_redlines.py`` 同一套信任模型：CI（``RATCHET_GIT_BASE`` / ``--git-base``）
    / 基准版本基线中的 ``baseline_commit`` 同时满足「非全 0 且是 HEAD 祖先」时优先用它——跨 PR
    未写回窗口（PR-A 的 ``git mv`` 已合入、自动写回 PR 未合并）里 base rev 已在改名之后，只按它
    会返回空映射而丢失改名继承（P2-2）；锚点陈旧（squash / rebase 后不是 HEAD 祖先）时只告警、
    回退 base rev，不再 fail-closed（否则修复 PR 会被 base 侧旧锚点死锁）。本地 pre-commit
    （``cached=True``）比较到 index，未提交的 ``git mv`` 同样被继承。

    入口先校验 ``HEAD`` 可解析：非 Git 解压快照 / 空仓 / ``GIT_DIR`` 指向错误时无改名可得，
    直接返回空映射（与 ``check_redlines._load_rename_map`` 同一条契约）——否则基线里
    非全 0 的 ``baseline_commit`` 会让锚点非空、跳过降级分支，随后 ``git diff`` 崩溃（P1-6）。
    显式传入的 ``--git-base`` / ``RATCHET_GIT_BASE`` 仍先经 rev 校验 fail-closed。
    """
    env_base = (git_base or "").strip() or _git_base_env()
    anchor = ""
    if env_base:
        if _git_run("rev-parse", "--verify", "--quiet", f"{env_base}^{{commit}}").returncode != 0:
            raise ScanInputError(f"--git-base 指定的 rev 不可用：{env_base}")
        anchor = env_base
        content = _git_show_file(env_base, _BASELINE_FILE_REL)
        if content is not None:
            try:
                raw = json.loads(content)
            except json.JSONDecodeError as exc:
                raise ScanInputError(f"{env_base}:{_BASELINE_FILE_REL} 不是合法 JSON") from exc
            if isinstance(raw, dict):
                value = raw.get("baseline_commit")
                if isinstance(value, str) and _COMMIT_SHA_RE.fullmatch(value) and value.strip("0"):
                    if _git_run("merge-base", "--is-ancestor", value, "HEAD").returncode == 0:
                        anchor = value
                    else:
                        print(
                            f"[WARN] 基线 baseline_commit {value[:12]}… 不是 HEAD 祖先"
                            f"（squash/rebase 历史重写），改名继承改用 {env_base[:12]}… 为基准",
                            file=sys.stderr,
                        )
    else:
        if _git_run("rev-parse", "--verify", "--quiet", "HEAD").returncode != 0:
            return {}  # 非 Git 环境（解压快照）/ 空仓：无改名可得，路径按原样比较
        anchor = _workspace_baseline_commit(baseline_path) or "HEAD"
        if anchor != "HEAD" and _git_run("merge-base", "--is-ancestor", anchor, "HEAD").returncode != 0:
            print(
                f"[WARN] baseline_commit {anchor[:12]}… 不是 HEAD 祖先（rebase 后历史重写），本次以 HEAD 为改名基准",
                file=sys.stderr,
            )
            anchor = "HEAD"
    command = ["diff"]
    if cached:
        command.append("--cached")
    command += ["--find-renames=50%", "--diff-filter=R", "--name-status", "-z", anchor]
    result = _git_run(*command)
    if result.returncode != 0:
        raise ScanInputError(f"git diff 改名检测失败（anchor={anchor}）：{result.stderr.strip()[:200]}")
    tokens = [token for token in result.stdout.split("\0") if token]
    mapping: dict[str, str] = {}
    index = 0
    while index < len(tokens):
        status = tokens[index]
        if status.startswith("R") and index + 2 < len(tokens):
            old_key = _baseline_key(tokens[index + 1])
            new_key = _baseline_key(tokens[index + 2])
            if old_key is not None and new_key is not None:
                mapping[old_key] = new_key
            index += 3
        else:
            index += 1
    return mapping


def inherit_renames(entries: list[WeakAssertion], renames: dict[str, str]) -> list[WeakAssertion]:
    """把基线条目按改名映射迁移到新路径（改名文件不判新）。"""
    if not renames:
        return entries
    return [replace(entry, rel_path=renames.get(entry.rel_path, entry.rel_path)) for entry in entries]


def _read_git_document(ref: str, file_rel: str) -> dict[str, object] | None:
    content = _git_show_file(ref, file_rel)
    if content is None:
        return None
    try:
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ScanInputError(f"{ref}:{file_rel} 不是合法 JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ScanInputError(f"{ref}:{file_rel} 结构非法（缺 entries 数组）")
    return data


def _signature_counts(entries: list[dict[str, object]]) -> Counter[tuple[str, str, str]]:
    return Counter(
        make_signature(str(entry.get("file", "")), str(entry.get("type", "")), str(entry.get("source_line", "")))
        for entry in entries
    )


def _run_guard(args: argparse.Namespace) -> int:
    """``--guard``：静态自洽 + 相对 ``--baseline-ref`` / ``--main-tip`` 的只减不增校验。"""
    baseline_path = Path(args.base) if args.base else Path(_BASELINE_FILE_REL)
    document = _read_baseline_document(baseline_path)
    entries = _entries_from_document(document, baseline_path)
    commit = document.get("baseline_commit")
    if commit is not None and (not isinstance(commit, str) or _COMMIT_SHA_RE.fullmatch(commit) is None):
        raise ScanInputError(f"{baseline_path} 的 baseline_commit 必须为 40 位小写十六进制")
    ref = (args.baseline_ref or "").strip()
    if not ref:
        print(f"guard: schema 通过（{len(entries)} 条；未指定 --baseline-ref，仅做静态自洽校验）")
        return 0
    ok, current_total, old_total = check_baseline_shrink(baseline_path, ref=ref, require_ref=args.require_baseline_ref)
    violations: list[str] = []
    if not ok:
        violations.append(
            f"baseline 数量上升：当前 {current_total} > {ref} 的 {old_total}（只减不增；增长须完整 growth_audit）"
        )
    main_tip = (args.main_tip or "").strip()
    if main_tip:
        tip = _read_git_document(main_tip, _BASELINE_FILE_REL)
        base = _read_git_document(ref, _BASELINE_FILE_REL)
        if tip is not None and base is not None:
            tip_entries = tip.get("entries")
            base_entries = base.get("entries")
            if not isinstance(tip_entries, list) or not isinstance(base_entries, list):
                raise ScanInputError(f"{main_tip}:{_BASELINE_FILE_REL} 缺少 entries 数组")
            tip_counts = _signature_counts([entry for entry in tip_entries if isinstance(entry, dict)])
            base_counts = _signature_counts([entry for entry in base_entries if isinstance(entry, dict)])
            head_counts = Counter(make_signature(e.rel_path, e.issue_type, e.source_line) for e in entries)
            # 仅在 PR 确实改动基线条目时对比 tip（D6）：未改基线的 PR 合并后保留 main 版本，
            # 不可能把 main 已清理的弱断言带回，无条件对比只会让陈旧分支误红。
            if head_counts != base_counts:
                stale = [sig for sig in head_counts if sig in base_counts and sig not in tip_counts]
                if stale:
                    violations.append(
                        f"相对 --main-tip 残留 {len(stale)} 条 main 已清理的弱断言"
                        "（分支落后，请 rebase 后 --shrink-baseline）"
                    )
    if violations:
        print(f"::error::弱断言基线相对基准 {ref} 校验失败（{len(violations)} 项）：", file=sys.stderr)
        for message in violations:
            print(f"  - {message}", file=sys.stderr)
        return 1
    print(f"guard: 通过（{current_total} 条，对比 {ref}，只减不增）")
    return 0


def _load_snapshot(path: Path) -> dict[str, object]:
    if not path.is_file():
        raise ScanInputError(f"静态快照不存在：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ScanInputError(f"{path} 不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise ScanInputError(f"{path} 根节点必须为 JSON 对象")
    if data.get("schema_version") != _SNAPSHOT_SCHEMA_VERSION or data.get("metric") != _SNAPSHOT_METRIC:
        raise ScanInputError(f"{path} 不是 {_SNAPSHOT_METRIC} 快照（metric={data.get('metric')!r}）")
    payload = data.get("data")
    if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
        raise ScanInputError(f"{path} 缺少 data.entries")
    return data


def _snapshot_stale_reasons(snapshot: dict[str, object], expected_sha: str, expected_tree_sha: str) -> list[str]:
    """快照新鲜度判定（P1-1：只看源码树 + pyproject 指纹，不看 commit）。

    ``--expected-sha`` 只做 ``baseline_commit`` 审计锚（格式仍校验），不参与「能否写盘」：
    纯文档 PR 合入后 ``source_sha`` 必然前进但 ``source_tree_sha`` 不变，用 commit 做新鲜度门
    会把合法收缩全部误跳过。
    """
    reasons: list[str] = []
    if expected_sha and _COMMIT_SHA_RE.fullmatch(expected_sha) is None:
        raise ScanInputError(f"--expected-sha 必须为 40 位小写十六进制：{expected_sha!r}")
    if expected_tree_sha:
        if _TREE_SHA_RE.fullmatch(expected_tree_sha) is None:
            raise ScanInputError(f"--expected-tree-sha 必须为 64 位小写十六进制：{expected_tree_sha!r}")
        if snapshot.get("source_tree_sha") != expected_tree_sha:
            reasons.append("快照 source_tree_sha 与目标源码树不一致")
    pyproject = _REPO_ROOT / "pyproject.toml"
    if pyproject.is_file() and snapshot.get("pyproject_sha256") != hashlib.sha256(pyproject.read_bytes()).hexdigest():
        reasons.append("快照 pyproject_sha256 与当前 pyproject.toml 不一致")
    return reasons


def _run_shrink_baseline(args: argparse.Namespace) -> int:
    """``--shrink-baseline``：按静态快照收缩配额，并在实质变化时推进 ``baseline_commit``。

    基线路径支持两种写法：``--shrink-baseline <path>``（显式）与
    ``--shrink-baseline --base <path>``（CI Runbook 形态，路径取 ``--base``）。

    写回幂等（P0-3）：只有实质条目变化（收缩或改名迁键）才写盘并刷新 ``baseline_commit``。
    ``baseline_commit`` 只是审计元数据，单独变化不构成写盘理由——否则每次 push
    ``main`` 都会改写一行 ``baseline_commit``，触发 ``chore/test-baselines-shrink`` 自动 PR
    死循环。新鲜度只看源码树 + pyproject 指纹（P1-1），``--expected-sha`` 仅作锚点覆盖。
    条目比较基于**迁键前**的磁盘原始条目（多集比较，忽略仅顺序差异），
    与 ``check_redlines.py`` / ``check_per_file_coverage.py`` 的写回口径一致。
    """
    path = Path(args.shrink_baseline or args.base or _BASELINE_FILE_REL)
    if not args.snapshot:
        raise ScanInputError("--shrink-baseline 需要 --snapshot（常驻 guard 产出的静态快照）")
    snapshot = _load_snapshot(Path(args.snapshot))
    expected_sha = (args.expected_sha or "").strip()
    reasons = _snapshot_stale_reasons(snapshot, expected_sha, (args.expected_tree_sha or "").strip())
    if reasons:
        print("::warning::弱断言静态快照与目标源码树不一致，安全跳过收缩：" + "；".join(reasons))
        return 0
    original_entries = load_baseline(path)
    renames = load_rename_map(path)
    entries = inherit_renames(original_entries, renames)
    payload = snapshot["data"]
    snapshot_entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(snapshot_entries, list):
        raise ScanInputError(f"{args.snapshot} 的 data.entries 必须为数组")
    snapshot_counts = _signature_counts([entry for entry in snapshot_entries if isinstance(entry, dict)])
    grouped: dict[tuple[str, str, str], list[WeakAssertion]] = {}
    for entry in entries:
        grouped.setdefault(make_signature(entry.rel_path, entry.issue_type, entry.source_line), []).append(entry)
    kept: list[WeakAssertion] = []
    for signature, rows in grouped.items():
        kept.extend(rows[: snapshot_counts.get(signature, 0)])
    kept.sort(key=lambda entry: (entry.rel_path, entry.line_no))
    previous_commit = _workspace_baseline_commit(path)
    # 锚点优先级：显式 --expected-sha（人工覆盖）→ 快照 source_sha（真实实测提交）→ 既有锚。
    target_commit = ratchet_common.usable_commit_anchor(expected_sha, snapshot.get("source_sha"), previous_commit) or ""
    if Counter(original_entries) == Counter(kept):
        print("弱断言基线无实质变化，不写盘")
        return 0
    save_baseline(path, kept, baseline_commit=target_commit or None)
    print(f"✓ 弱断言基线已收缩：{len(original_entries)} → {len(kept)} 条（{path}）")
    return 0


def _run_dump_snapshot(args: argparse.Namespace) -> int:
    """扫描后落盘静态快照（供写回 job 零重扫收缩）。"""
    root = Path(args.path)
    if not root.exists():
        print(f"错误：路径不存在 {root}")
        return 2
    issues = scan_directory(root)
    try:
        tree_sha = ratchet_common.compute_source_tree_sha("HEAD", "python")
    except ratchet_common.RatchetError as exc:
        raise ScanInputError(f"计算 HEAD 源码树指纹失败: {exc}") from exc
    pyproject = _REPO_ROOT / "pyproject.toml"
    source_sha = (args.source_sha or "").strip()
    if not source_sha:
        result = _git_run("rev-parse", "HEAD")
        source_sha = result.stdout.strip() if result.returncode == 0 else "0" * 40
    document = {
        "schema_version": _SNAPSHOT_SCHEMA_VERSION,
        "metric": _SNAPSHOT_METRIC,
        "source_sha": source_sha,
        "source_tree_sha": tree_sha,
        "pyproject_sha256": hashlib.sha256(pyproject.read_bytes()).hexdigest() if pyproject.is_file() else "",
        "data": {
            "entries": [
                {
                    "file": issue.rel_path,
                    "line": issue.line_no,
                    "type": issue.issue_type,
                    "detail": issue.detail,
                    "source_line": issue.source_line,
                }
                for issue in issues
            ]
        },
    }
    ratchet_common.atomic_write_text(
        Path(args.dump_snapshot), json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    )
    print(f"静态快照已写入 {args.dump_snapshot}（metric={_SNAPSHOT_METRIC}，{len(issues)} 条）")
    return 0


def _format_issue(issue: WeakAssertion) -> str:
    return f"  {issue.rel_path}:L{issue.line_no} [{issue.issue_type}] {issue.detail}"


# review07-G3: baseline 下降 KPI（防"776 条债务永久化"）
# target: 从 created_at 到 target_date 线性插值期望上限；当前实际数超预期+容差时输出 WARNING（不阻断）
# stages（可选）：分阶段里程碑 [{date, target}, ...]。存在时以 created_at/baseline_count 为起点，
# 对「起点 → 各里程碑」分段线性插值求期望上限；缺失时保持原起点→终点线性语义（向后兼容）。
_KPI_TOLERANCE = 10  # 容差：baseline 计数日常波动不报警


def _parse_kpi_stages(
    raw: object,
    *,
    source: str,
    created: date,
    created_total: int,
    target: date,
    target_total: int,
) -> tuple[tuple[date, int], ...]:
    """解析并校验分阶段里程碑；结构非法一律抛 ``ScanInputError``（fail-closed）。

    合法性约束（任一不满足即视为 KPI 被配置坏，不能静默降级为「永不报警」）：
    - 非空数组，每项为含可解析 ISO ``date`` 与正整数 ``target`` 的 JSON 对象；
    - ``date`` 严格升序，且均晚于 ``created_at``（起点锚点之后才构成分段）；
    - ``target`` 严格递减且不超过起点存量（平段/上升段都会让「下降目标」自相矛盾）；
    - 末项必须与顶层 ``target_total`` / ``target_date`` 完全一致（终止目标唯一）。
    """
    if not isinstance(raw, list) or not raw:
        raise ScanInputError(f"{source} 的 stages 必须是非空数组")
    stages: list[tuple[date, int]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ScanInputError(f"{source} 的 stages 条目 #{index} 不是 JSON 对象")
        if "date" not in item or "target" not in item:
            raise ScanInputError(f"{source} 的 stages 条目 #{index} 缺少 date/target")
        try:
            stage_date = date.fromisoformat(str(item["date"]))
        except ValueError as exc:
            raise ScanInputError(f"{source} 的 stages 条目 #{index} 的 date 不可解析") from exc
        target_value = item["target"]
        if type(target_value) is not int or target_value <= 0:
            raise ScanInputError(f"{source} 的 stages 条目 #{index} 的 target 必须是正整数")
        if stage_date <= created:
            raise ScanInputError(f"{source} 的 stages 条目 #{index} 的 date 必须晚于 created_at")
        if target_value >= created_total:
            raise ScanInputError(
                f"{source} 的 stages 条目 #{index} 的 target({target_value}) 未低于起点 {created_total}，与下降目标矛盾"
            )
        if stages:
            prev_date, prev_target = stages[-1]
            if stage_date <= prev_date:
                raise ScanInputError(f"{source} 的 stages 必须按 date 严格升序")
            if target_value >= prev_target:
                raise ScanInputError(f"{source} 的 stages 条目 #{index} 的 target 必须严格低于前一阶段")
        stages.append((stage_date, target_value))
    last_date, last_target = stages[-1]
    if last_target != target_total:
        raise ScanInputError(f"{source} 的 stages 末项 target({last_target}) 与 target_total({target_total}) 不一致")
    if last_date != target:
        raise ScanInputError(
            f"{source} 的 stages 末项 date({last_date.isoformat()}) 与 target_date({target.isoformat()}) 不一致"
        )
    return tuple(stages)


def _expected_kpi_upper_bound(
    *,
    created: date,
    created_total: int,
    target: date,
    target_total: int,
    stages: tuple[tuple[date, int], ...] | None,
    today: date,
) -> float:
    """返回今日的期望上限（stages 存在时分段线性插值，否则起点→终点线性插值）。"""
    if stages:
        points: list[tuple[date, float]] = [(created, float(created_total))]
        points.extend((stage_date, float(stage_target)) for stage_date, stage_target in stages)
        if today <= points[0][0]:
            return points[0][1]
        for (start_date, start_value), (end_date, end_value) in itertools.pairwise(points):
            if today <= end_date:
                span = (end_date - start_date).days
                if span <= 0:  # 校验已拒绝同日/倒序阶段，此处仅防御
                    return end_value
                return start_value + (end_value - start_value) * ((today - start_date).days / span)
        return points[-1][1]

    span = (target - created).days
    if span <= 0:
        # 目标日期已过期：直接按目标值判定
        return float(target_total)
    elapsed = max(0.0, min(1.0, (today - created).days / span))
    return created_total - (created_total - target_total) * elapsed


def check_baseline_kpi(baseline_path: Path, current_total: int, now: date | None = None) -> list[str]:
    """检查 baseline 下降进度是否达标（WARNING 语义，不改变退出码）。

    Args:
        baseline_path: baseline 文件路径。
        current_total: 当前实际弱断言总数（本次扫描结果）。
        now: 当前日期（注入便于测试）。

    Returns:
        warnings 列表（空 = 达标或未配置 KPI）。未配置 target_total/target_date/created_at
        时返回空（旧版本 baseline 兼容）；日期不可解析时跳过（仅无 stages 的旧格式）。

    Raises:
        ScanInputError: baseline 含 ``stages`` 但结构非法（缺字段/非升序/非正/与终止目标矛盾），
            fail-closed 而非静默关闭 KPI。
    """
    try:
        raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return []
    if not isinstance(raw, dict):
        return []

    source = str(baseline_path)
    target_total_raw = raw.get("target_total")
    target_date_s = raw.get("target_date")
    created_at_s = raw.get("created_at")
    created_total_raw = raw.get("baseline_count") or raw.get("total")
    if target_total_raw is None or target_date_s is None or created_at_s is None or created_total_raw is None:
        return []
    has_stages = "stages" in raw
    try:
        target_total = int(target_total_raw)
        created_total = int(created_total_raw)
        created = date.fromisoformat(str(created_at_s))
        target = date.fromisoformat(str(target_date_s))
    except (ValueError, TypeError) as exc:
        if has_stages:
            raise ScanInputError(f"{source} 的 KPI 元数据不可解析（存在 stages 时不得静默跳过）") from exc
        return []

    stages = (
        _parse_kpi_stages(
            raw["stages"],
            source=source,
            created=created,
            created_total=created_total,
            target=target,
            target_total=target_total,
        )
        if has_stages
        else None
    )

    today = now or _get_now().date()
    expected = _expected_kpi_upper_bound(
        created=created,
        created_total=created_total,
        target=target,
        target_total=target_total,
        stages=stages,
        today=today,
    )

    if current_total <= expected + _KPI_TOLERANCE:
        return []

    schedule = (
        f"分阶段里程碑 {len(stages)} 个，首阶段 ≤{stages[0][1]} @ {stages[0][0].isoformat()}"
        if stages
        else "policy: 每季度下降不少于 10%"
    )
    return [
        "::warning::weak-assertion baseline 下降进度落后："
        f"当前 {current_total} 条，期望 ≤{int(expected)}条（target {target_total} @ {target_date_s}；{schedule}）。"
        "请在触达的测试文件中顺手清理存量弱断言。"
    ]


def _run_advisory_or_strict(args: argparse.Namespace) -> int:
    """advisory / --strict 模式（向后兼容原行为）。"""
    root = Path(args.path)
    if not root.exists():
        print(f"错误：路径不存在 {root}")
        return 2

    issues = scan_directory(root)
    if not issues:
        print(f"✓ {root} 下无弱断言")
        return 0

    print(f"发现 {len(issues)} 处弱断言：\n")
    for issue in sorted(issues, key=lambda e: (e.rel_path, e.line_no)):
        print(_format_issue(issue))
        if not args.strict:
            print(f"::warning file={issue.rel_path},line={issue.line_no}::{issue.issue_type}: {issue.detail}")
    print()

    if args.strict:
        print(f"✗ 启用 --strict：发现 {len(issues)} 处弱断言")
        return 1
    return 0


def _run_base_mode(args: argparse.Namespace) -> int:
    """--base 增量门禁模式。"""
    root = Path(args.path)
    if not root.exists():
        print(f"错误：路径不存在 {root}")
        return 2

    baseline_path = Path(args.base) if args.base else None
    if baseline_path is None:
        print("错误：--base 需指定 baseline 文件路径")
        return 2

    baseline = load_baseline(baseline_path)
    renames = load_rename_map(baseline_path, git_base=getattr(args, "git_base", None))
    baseline = inherit_renames(baseline, renames)
    current = scan_directory(root)
    new_issues = compute_new_issues(current=current, baseline=baseline)

    # 检查 baseline 数量只能下降不能上升
    baseline_ref = args.baseline_ref or "origin/main"
    ok_shrink, current_total, old_total = check_baseline_shrink(
        baseline_path,
        ref=baseline_ref,
        require_ref=args.require_baseline_ref,
    )
    if old_total == -1:
        print(
            f"::warning::未取得比较基准 {baseline_ref}，跳过 baseline 收缩检查（本地模式）；"
            "CI 会以 --require-baseline-ref 强制比对。",
            file=sys.stderr,
        )

    failed = False

    if new_issues:
        failed = True
        print(f"✗ 发现 {len(new_issues)} 处新增弱断言：\n")
        for issue in sorted(new_issues, key=lambda e: (e.rel_path, e.line_no)):
            print(_format_issue(issue))
            print(f"::error file={issue.rel_path},line={issue.line_no}::{issue.issue_type}: {issue.detail}")
        print()
        print(
            "修复建议：删除新增弱断言并替换为强断言；或如属充分断言，"
            "添加 `# noqa: weak-assertion <reason>` 行内白名单。"
        )

    if not ok_shrink:
        failed = True
        print(
            f"✗ baseline 数量上升：当前 {current_total} > 旧 {old_total}"
            f"（ref={baseline_ref}）。baseline 只能下降不能上升；"
            "确需增长必须新增 growth_audit 审计条目（to_total 必须等于当前条目数）。"
        )

    # review07-G3: baseline 下降 KPI（WARNING 不阻断，输出到 stderr 供 CI 展示）
    for kpi_warning in check_baseline_kpi(baseline_path, len(current)):
        print(kpi_warning, file=sys.stderr)

    if not failed:
        print(f"✓ 增量门禁通过：当前 {len(current)} 处弱断言，baseline {len(baseline)} 处，无新增。")
        return 0
    return 1


def _build_growth_audit_entry(args: argparse.Namespace, current_total: int) -> dict[str, object] | None:
    """根据命令行参数构造一次性增长审计条目（三字段必须同时提供）。"""
    reason = args.growth_audit_reason
    approved_by = args.growth_audit_approved_by
    pr = args.growth_audit_pr
    provided = [value for value in (reason, approved_by, pr) if value]
    if not provided:
        return None
    missing = [
        flag
        for flag, value in (
            ("--growth-audit-reason", reason),
            ("--growth-audit-approved-by", approved_by),
            ("--growth-audit-pr", pr),
        )
        if not value
    ]
    if missing:
        raise ScanInputError(f"增长审计条目字段不完整，缺少 {', '.join(missing)}")
    return {"to_total": current_total, "reason": reason, "approved_by": approved_by, "pr": pr}


def _run_update_baseline(args: argparse.Namespace) -> int:
    """--update-baseline 模式：用当前扫描结果覆盖 baseline（保留 KPI 元数据）。"""
    root = Path(args.path)
    if not root.exists():
        print(f"错误：路径不存在 {root}")
        return 2

    baseline_path = Path(args.update_baseline)
    current = scan_directory(root)
    audit_entry = _build_growth_audit_entry(args, len(current))
    save_baseline(baseline_path, current, growth_audit_entry=audit_entry)
    print(f"✓ 已更新 baseline：{baseline_path}（共 {len(current)} 条）")
    if audit_entry is not None:
        print(f"  growth_audit: to_total={audit_entry['to_total']} pr={audit_entry['pr']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """构造 CLI 解析器（测试与 CI Runbook 契约测试共用，确保命令形态可解析）。"""
    parser = argparse.ArgumentParser(description="扫描测试文件中的弱断言")
    parser.add_argument("--path", default="tests/", help="扫描路径（默认 tests/）")
    parser.add_argument("--strict", action="store_true", help="发现弱断言时返回非零退出码")
    parser.add_argument(
        "--base",
        default=None,
        help="baseline 文件路径，启用增量门禁模式：仅新增弱断言失败",
    )
    parser.add_argument(
        "--update-baseline",
        default=None,
        help="用当前扫描结果覆盖 baseline 文件（开发态使用）",
    )
    parser.add_argument(
        "--baseline-ref",
        default=None,
        help="对比 baseline 数量变化时的 git ref（默认 origin/main）",
    )
    parser.add_argument(
        "--require-baseline-ref",
        action="store_true",
        help="比较基准不可用时 exit 2（fail-closed）；CI 必须传，本地默认仅告警跳过",
    )
    parser.add_argument(
        "--guard",
        action="store_true",
        help="跨版本只减不增守卫（常驻 CI；不扫描、不写盘）：schema + 相对 --baseline-ref/--main-tip 校验",
    )
    parser.add_argument("--main-tip", default=None, help="--guard 的远端 main tip（D6 双基准）")
    parser.add_argument(
        "--git-base",
        default=None,
        help="改名继承的可信基准 rev（CI 注入 merge-base / before；v1 无 baseline_commit 时回退它）",
    )
    parser.add_argument(
        "--shrink-baseline",
        nargs="?",
        const="",
        default=None,
        help="按 --snapshot 的实测配额收缩 baseline（删消失条目 + 单调 min），仅在实质变化时推进"
        " baseline_commit（零变化不写盘）；"
        "路径可紧跟参数值，或省略后由 --base 指定（CI Runbook 形态）",
    )
    parser.add_argument("--snapshot", default=None, help="--shrink-baseline 消费的静态快照路径")
    parser.add_argument("--expected-sha", default=None, help="写入 baseline_commit 的提交锚（不参与新鲜度判定）")
    parser.add_argument("--expected-tree-sha", default=None, help="快照/收缩目标的 Python 源码树指纹")
    parser.add_argument(
        "--dump-snapshot",
        default=None,
        help="扫描后落盘静态快照（metric=weak_assertions，供写回 job 零重扫收缩）",
    )
    parser.add_argument("--source-sha", default=None, help="快照的实测提交 SHA（默认 HEAD）")
    parser.add_argument(
        "--growth-audit-reason",
        default=None,
        help="一次性增长授权理由（与 --update-baseline 配合，需同时给出 "
        "--growth-audit-approved-by 与 --growth-audit-pr）",
    )
    parser.add_argument(
        "--growth-audit-approved-by",
        default=None,
        help="一次性增长授权审批人（与 --growth-audit-reason 配合）",
    )
    parser.add_argument(
        "--growth-audit-pr",
        default=None,
        help="一次性增长授权所属 PR（与 --growth-audit-reason 配合）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        if args.guard:
            return _run_guard(args)
        if args.shrink_baseline is not None:
            return _run_shrink_baseline(args)
        if args.dump_snapshot:
            return _run_dump_snapshot(args)
        if args.update_baseline:
            return _run_update_baseline(args)
        if args.base:
            return _run_base_mode(args)
        return _run_advisory_or_strict(args)
    except ScanInputError as exc:
        print(f"✗ 弱断言门禁未完成（fail-closed）：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
