"""打包漏包静态守护：``pydantic_ai*`` 延迟导入必须全部登记于 ``AStockScreener.spec``。

PyInstaller 静态分析只能发现模块顶层导入；函数体内（延迟导入）引入的
``pydantic_ai`` / ``pydantic_ai_harness`` 子模块若未登记 ``hiddenimports``，
冻结后的 Windows 可执行文件会在运行期抛 ``ModuleNotFoundError``（ERR-03）。
本测试按 AST 扫描 ``services/`` 与 ``data/``，断言函数级导入前缀全部被
``hiddenimports`` 覆盖，防止再次漏配。
"""

from __future__ import annotations

import ast
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SPEC_PATH = PROJECT_ROOT / "AStockScreener.spec"
SCAN_ROOTS = ("services", "data")

#: ERR-03 已确认必须随包分发的运行时模块（会话历史/工作日志/媒体/缓存告警/自适应推理）。
REQUIRED_MODULES = frozenset(
    {
        "pydantic_ai.conversation",
        "pydantic_ai.conversation_store",
        "pydantic_ai_harness.work_log",
        "pydantic_ai_harness.conversation_store",
        "pydantic_ai_harness.media",
        "pydantic_ai_harness.warn_on_cache_busts",
        "pydantic_ai_harness.adaptive_reasoning",
    }
)


def _hidden_imports() -> set[str]:
    """从 spec（Python 语法）提取 ``hiddenimports`` 的字符串常量。"""

    tree = ast.parse(SPEC_PATH.read_text(encoding="utf-8"))
    collected: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = [target for target in node.targets if isinstance(target, ast.Name)]
            if not any(target.id == "hiddenimports" for target in targets):
                continue
        elif isinstance(node, ast.AugAssign):
            if not isinstance(node.target, ast.Name) or node.target.id != "hiddenimports":
                continue
        else:
            continue
        for literal in ast.walk(node.value):
            if isinstance(literal, ast.Constant) and isinstance(literal.value, str):
                collected.add(literal.value)
    return collected


def _function_level_imports() -> dict[str, set[str]]:
    """收集 ``SCAN_ROOTS`` 下函数体内导入的 ``pydantic_ai*`` 模块 → 出现文件。"""

    found: dict[str, set[str]] = {}

    def walk(node: ast.AST, depth: int, source: Path) -> None:
        for child in ast.iter_child_nodes(node):
            child_depth = depth + 1 if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else depth
            if depth > 0:
                modules: list[str] = []
                if isinstance(child, ast.Import):
                    modules = [alias.name for alias in child.names if alias.name.startswith("pydantic_ai")]
                elif isinstance(child, ast.ImportFrom) and child.module and child.module.startswith("pydantic_ai"):
                    modules = [child.module]
                for module in modules:
                    found.setdefault(module, set()).add(str(source.relative_to(PROJECT_ROOT)))
            walk(child, child_depth, source)

    for root_name in SCAN_ROOTS:
        for path in sorted((PROJECT_ROOT / root_name).rglob("*.py")):
            walk(ast.parse(path.read_text(encoding="utf-8")), 0, path)
    return found


def test_function_level_pydantic_ai_imports_are_packaged() -> None:
    hidden = _hidden_imports()
    missing = {module: sorted(files) for module, files in _function_level_imports().items() if module not in hidden}
    assert not missing, f"函数级导入未登记于 AStockScreener.spec hiddenimports: {missing}"


def test_required_runtime_modules_are_packaged() -> None:
    hidden = _hidden_imports()
    assert not (REQUIRED_MODULES - hidden), f"ERR-03 必需运行时模块缺失: {sorted(REQUIRED_MODULES - hidden)}"


#: 以「数据文件」形式打包、由运行期动态加载的项目脚本根目录。PyInstaller 的静态分析
#: 不会跟踪这些文件里的 import：它们用到的模块必须显式写进 hiddenimports，否则冻结包内
#: 缺模块、启动期迁移直接 ModuleNotFoundError（run 52895132730 实证：
#: data.persistence.migration_lock 只被 alembic/env.py 引用，打包漏收）。
ALEMBIC_SCRIPT_ROOT = PROJECT_ROOT / "alembic"
FIRST_PARTY_ROOTS = ("app", "config", "core", "data", "services", "strategies", "ui", "utils")


def _alembic_script_imports() -> dict[str, set[str]]:
    """收集 alembic/ 下数据文件脚本对项目内模块的导入 → 出现文件。"""

    found: dict[str, set[str]] = {}
    for path in sorted(ALEMBIC_SCRIPT_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules = [node.module]
            for module in modules:
                if module.split(".")[0] in FIRST_PARTY_ROOTS:
                    found.setdefault(module, set()).add(str(path.relative_to(PROJECT_ROOT)))
    return found


def _statically_analysable_imports() -> set[str]:
    """FIRST_PARTY_ROOTS 与 main.py 中的导入（PyInstaller 能自行发现的那部分）。"""

    candidates = [PROJECT_ROOT / "main.py"]
    for root in FIRST_PARTY_ROOTS:
        directory = PROJECT_ROOT / root
        if directory.is_dir():
            candidates.extend(sorted(directory.rglob("*.py")))

    found: set[str] = set()
    for path in candidates:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module)
    return found


def test_alembic_data_file_imports_are_packaged() -> None:
    hidden = _hidden_imports()
    statically_analysable = _statically_analysable_imports()
    missing = {
        module: sorted(files)
        for module, files in _alembic_script_imports().items()
        if module not in hidden and module not in statically_analysable
    }
    assert not missing, (
        "alembic/ 以数据文件打包，其导入无法被 PyInstaller 静态分析发现，"
        f"以下模块须登记于 AStockScreener.spec 的 hiddenimports: {missing}"
    )
