"""E2E 超时预算口径静态门禁。

不变量正本：``docs/guides/testing.md``「E2E 超时预算（单一口径）」。本脚本把
「三层时钟同源」从约定变成可执行校验：

1. ``tests/e2e/**`` 不得出现 ``pytest.mark.timeout(...)``（别名导入 ``pt.mark.timeout``
   同样拦截；唯一例外是 ``tests/e2e/conftest.py`` 的注入实现）——整例预算只能由
   ``tests/e2e/conftest.py`` 按类别 marker 从 ``tests/e2e/timeouts.py`` 注入；
2. ``tests/e2e/**`` 不得出现裸数字 ``timeout=`` / ``timeout_s=`` / ``set_default_timeout(数字)``
   ——须引 ``TIMEOUTS.*``（步骤预算再经 ``scale_timeout()`` 缩放）；
3. 每个 ``tests/e2e/**/test_*.py`` 恰好声明一个 ``timeout_e2e_{smoke|standard|real}``
   类别 marker；
4. 预算表自洽：``CATEGORY_MARKERS`` 的值集合覆盖 ``PER_TEST_BUDGET_MS`` 的键，类别
   marker 已在 ``pyproject.toml`` 注册（``--strict-markers`` 下缺失即运行期报错），
   ``OVERRIDES`` 的键在 ``tests/e2e`` 下唯一存在、值为正整数毫秒且**只抬高不收窄**
   （不低于其类别预算）。

退出码：0 通过，1 失败。供 pre-commit ``e2e-timeout-check`` hook 调用。
"""

from __future__ import annotations

import ast
import sys
import tomllib
import typing
from collections.abc import Iterator
from io import TextIOWrapper
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
E2E_DIR = ROOT / "tests" / "e2e"
CONFTEST_PATH = E2E_DIR / "conftest.py"

# 整例预算注入点自身允许出现 pytest.mark.timeout(...)（它是唯一的注入实现）
_INJECTION_EXEMPT = frozenset({CONFTEST_PATH})

# 受检的超时关键字：``timeout``（Playwright 单步）与 ``timeout_s``（setup 阶段秒级 deadline）
_TIMEOUT_KWARGS = frozenset({"timeout", "timeout_s"})


# ============================================================================
# 预算表加载（唯一来源：tests/e2e/timeouts.py）
# ============================================================================


def load_budget_table() -> tuple[dict[str, int], dict[str, str], dict[str, int]]:
    """导入 ``tests/e2e/timeouts.py`` 的预算表（纯常量模块，无 conftest 副作用）。

    导入失败（语法错误/模块缺失）直接抛出，由 ``main`` 失败关闭，避免「读不到表」
    被当作「没有违规」。
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from tests.e2e.timeouts import CATEGORY_MARKERS, OVERRIDES, PER_TEST_BUDGET_MS

    return PER_TEST_BUDGET_MS, CATEGORY_MARKERS, OVERRIDES


# ============================================================================
# 公共工具
# ============================================================================


def _iter_py_files(root: Path) -> Iterator[Path]:
    """遍历 ``root`` 下所有 .py 文件（跳过 ``__pycache__``）。"""
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        yield path


def _parse_module(path: Path) -> ast.Module | None:
    """解析为 AST；语法或编码错误返回 None（由调用方按违规处理）。"""
    try:
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (SyntaxError, OSError, UnicodeDecodeError):
        return None


def _pytest_mark_name(node: ast.AST) -> str | None:
    """若 ``node`` 是 ``<任意别名>.mark.<name>`` 属性节点，返回 ``<name>``。

    不限定基名叫 ``pytest``：``import pytest as pt`` 后写 ``pt.mark.timeout(...)``
    同样违规，按「任意 X.mark.Y」识别可覆盖别名导入。
    """
    if not isinstance(node, ast.Attribute):
        return None
    inner = node.value
    if not isinstance(inner, ast.Attribute) or inner.attr != "mark":
        return None
    if not isinstance(inner.value, ast.Name):
        return None
    return node.attr


def _line(node: ast.AST) -> int:
    """AST 节点行号（``expr`` / ``stmt`` 均有该属性，``AST`` 基类未声明）。"""
    return int(getattr(node, "lineno", 0))


def _rel(path: Path) -> str:
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


# ============================================================================
# 不变量 1：禁止手写 per-test 超时 marker
# ============================================================================


def check_no_timeout_markers(e2e_dir: Path, exempt: frozenset[Path]) -> list[str]:
    """``tests/e2e/**`` 不得出现 ``pytest.mark.timeout(...)``（注入点自身除外）。"""
    errors: list[str] = []
    for path in _iter_py_files(e2e_dir):
        if path in exempt:
            continue
        tree = _parse_module(path)
        if tree is None:
            errors.append(f"{_rel(path)}: 无法解析（语法或编码错误），门禁失败关闭")
            continue
        for node in ast.walk(tree):
            if _pytest_mark_name(node) == "timeout":
                errors.append(
                    f"{_rel(path)}:{_line(node)}: 禁止 pytest.mark.timeout(...)，"
                    "整例预算由 conftest 按 timeout_e2e_* 类别 marker 注入"
                )
    return errors


# ============================================================================
# 不变量 2：禁止裸数字 timeout 字面量
# ============================================================================


def check_no_bare_timeout_literals(e2e_dir: Path) -> list[str]:
    """``tests/e2e/**`` 不得出现裸数字 ``timeout=`` / ``timeout_s=`` / ``set_default_timeout(数字)``。

    覆盖三层时钟中的两层：Playwright 单步/隐式默认（``timeout=`` /
    ``set_default_timeout``）与 setup 阶段秒级 deadline（``timeout_s=``）。
    已知未覆盖（有意收敛范围，见 ``docs/guides/testing.md``）：helper 的
    ``timeout_ms=`` 参数（属步骤预算，由 ``_tm`` 缩放）、``**{"timeout": ...}``
    形式与位置参数（Playwright 相关 API 均为关键字参数）。
    """
    errors: list[str] = []
    for path in _iter_py_files(e2e_dir):
        tree = _parse_module(path)
        if tree is None:
            errors.append(f"{_rel(path)}: 无法解析（语法或编码错误），门禁失败关闭")
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Attribute) and node.func.attr == "set_default_timeout":
                first = node.args[0] if node.args else None
                if isinstance(first, ast.Constant) and not isinstance(first.value, bool):
                    if isinstance(first.value, int | float):
                        errors.append(
                            f"{_rel(path)}:{_line(first)}: set_default_timeout({first.value!r}) 禁止裸数字，"
                            "须经 _open_context 的 scale_timeout(TIMEOUTS.PW_DEFAULT, ·)"
                        )
            for keyword in node.keywords:
                value = keyword.value
                if keyword.arg not in _TIMEOUT_KWARGS or not isinstance(value, ast.Constant):
                    continue
                if isinstance(value.value, bool) or not isinstance(value.value, int | float):
                    continue
                errors.append(
                    f"{_rel(path)}:{_line(value)}: 禁止裸数字 {keyword.arg}={value.value!r}，"
                    "须引 TIMEOUTS.X（步骤预算经 scale_timeout 缩放）"
                )
    return errors


# ============================================================================
# 不变量 3：每个测试文件恰好一个类别 marker
# ============================================================================


def _module_category_markers(tree: ast.Module, category_markers: dict[str, str]) -> list[str]:
    """收集模块级 ``pytestmark`` 中声明的类别 marker 名（保持声明顺序）。"""
    names: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets):
            continue
        values = node.value.elts if isinstance(node.value, (ast.List, ast.Tuple)) else [node.value]
        for value in values:
            name = _pytest_mark_name(value)
            if name is not None and name in category_markers:
                names.append(name)
    return names


def check_category_markers(e2e_dir: Path, category_markers: dict[str, str]) -> list[str]:
    """每个 ``tests/e2e/**/test_*.py`` 必须恰好声明一个类别 marker。"""
    errors: list[str] = []
    allowed = "/".join(sorted(category_markers))
    for path in _iter_py_files(e2e_dir):
        if not path.name.startswith("test_"):
            continue
        tree = _parse_module(path)
        if tree is None:
            errors.append(f"{_rel(path)}: 无法解析（语法或编码错误），门禁失败关闭")
            continue
        declared = _module_category_markers(tree, category_markers)
        if len(declared) != 1:
            errors.append(
                f"{_rel(path)}: 必须恰好声明一个类别 marker（{allowed}），实际 {len(declared)} 个：{declared}"
            )
    return errors


# ============================================================================
# 不变量 4：预算表与 OVERRIDES 自洽
# ============================================================================


def _registered_markers() -> set[str]:
    """从 ``pyproject.toml`` 读取已注册的 marker 名（``--strict-markers`` 依赖）。"""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    markers = data["tool"]["pytest"]["ini_options"]["markers"]
    return {str(marker).split(":", 1)[0].strip() for marker in markers}


def check_budget_table(
    per_test_budget_ms: dict[str, int],
    category_markers: dict[str, str],
    overrides: dict[str, int],
    e2e_dir: Path,
) -> list[str]:
    """校验预算表键覆盖、marker 注册与 OVERRIDES 指向真实测试文件。"""
    errors: list[str] = []
    if not per_test_budget_ms:
        return ["PER_TEST_BUDGET_MS 为空：整例预算无来源"]
    if set(category_markers.values()) != set(per_test_budget_ms):
        errors.append(
            "CATEGORY_MARKERS 的类别集合与 PER_TEST_BUDGET_MS 的键不一致："
            f"{sorted(set(category_markers.values()))} vs {sorted(per_test_budget_ms)}"
        )
    for kind, budget in per_test_budget_ms.items():
        if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
            errors.append(f"PER_TEST_BUDGET_MS[{kind!r}] 必须是正整数毫秒，实际 {budget!r}")

    registered = _registered_markers()
    for marker in sorted(category_markers):
        if marker not in registered:
            errors.append(f"类别 marker {marker!r} 未在 pyproject.toml [tool.pytest.ini_options].markers 注册")

    by_name: dict[str, list[Path]] = {}
    for path in _iter_py_files(e2e_dir):
        by_name.setdefault(path.name, []).append(path)
    for file_name, budget in overrides.items():
        matched = by_name.get(file_name, [])
        if not matched:
            errors.append(f"OVERRIDES 键 {file_name!r} 在 tests/e2e 下不存在对应测试文件")
        elif len(matched) > 1:
            # OVERRIDES 以文件名为键：同名文件会静默共享预算，须保证唯一
            errors.append(
                f"OVERRIDES 键 {file_name!r} 命中 {len(matched)} 个测试文件"
                f"（{[_rel(path) for path in matched]}），文件名在 tests/e2e 下必须唯一"
            )
        else:
            errors.extend(_check_override_floor(file_name, budget, matched[0], per_test_budget_ms, category_markers))
        if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
            errors.append(f"OVERRIDES[{file_name!r}] 必须是正整数毫秒，实际 {budget!r}")
    return errors


def _check_override_floor(
    file_name: str,
    budget: object,
    path: Path,
    per_test_budget_ms: dict[str, int],
    category_markers: dict[str, str],
) -> list[str]:
    """OVERRIDES 只能抬高预算：低于其类别预算即为收窄（会把 real 静默降为 standard）。"""
    tree = _parse_module(path)
    if tree is None:
        return []
    kinds = [
        category_markers[name] for name in _module_category_markers(tree, category_markers) if name in category_markers
    ]
    if len(kinds) != 1 or isinstance(budget, bool) or not isinstance(budget, int):
        return []
    floor = per_test_budget_ms[kinds[0]]
    if budget < floor:
        return [
            f"OVERRIDES[{file_name!r}]={budget}ms 低于其类别 {kinds[0]} 预算 {floor}ms：override 只能抬高，不得收窄"
        ]
    return []


# ============================================================================
# CLI 入口
# ============================================================================


def collect_errors(e2e_dir: Path = E2E_DIR) -> list[str]:
    """汇总全部不变量检查错误（空列表表示通过）。"""
    per_test_budget_ms, category_markers, overrides = load_budget_table()
    if not e2e_dir.is_dir():
        return [f"E2E 测试目录不存在: {e2e_dir}"]
    return [
        *check_budget_table(per_test_budget_ms, category_markers, overrides, e2e_dir),
        *check_no_timeout_markers(e2e_dir, _INJECTION_EXEMPT),
        *check_no_bare_timeout_literals(e2e_dir),
        *check_category_markers(e2e_dir, category_markers),
    ]


def main() -> int:
    """执行全部检查并返回退出码（0 通过，1 失败）。"""
    try:
        errors = collect_errors()
    except (ImportError, OSError, KeyError, SyntaxError) as exc:
        print(f"[FAIL] E2E 超时预算门禁无法加载预算表：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if errors:
        print("[FAIL] E2E 超时预算口径检查失败：", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print("[PASS] E2E 超时预算口径检查通过")
    return 0


if __name__ == "__main__":
    # 兜底：Windows PYTHONIOENCODING=gbk 等非 UTF-8 环境下，中文输出会触发
    # UnicodeEncodeError。reconfigure stdout/stderr 为 UTF-8（errors="replace" 容错）。
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            typing.cast(TextIOWrapper, _stream).reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
