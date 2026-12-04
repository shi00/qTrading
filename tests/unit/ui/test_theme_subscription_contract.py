"""声明式组件主题订阅契约（P2-01）。

``AppColors`` 的 Layer-2 业务色是 Hex 值（涨跌色 / 表格色 / 输入框色等），主题切换时
只有订阅 ``AppColors.get_observable_state`` 的 ``@ft.component`` 才会自动重渲染。
未订阅的组件在切换主题后仍渲染旧色（引入 ``ft.memo`` 后会永久停留旧色）。

本测试用 AST 守护 ``ui/`` 下所有直接引用 Layer-2 色属性的 ``@ft.component`` 函数：
必须在组件体内调用 ``ft.use_state(AppColors.get_observable_state)``。

边界说明：
- 模块级辅助函数不是组件、不能调用 hooks，其颜色引用不单独要求订阅；由调用它的
  组件承担订阅责任。因此下方以 P2-01 点名组件清单做回归守护，覆盖颜色引用位于
  辅助函数、组件仅负责组装控件树的场景。
- Layer-1 语义 token（如 ``AppColors.TEXT_PRIMARY``）随 Flet ColorScheme 自动切换，
  不属于本契约范围。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import pytest

from ui.theme import ThemeColors

pytestmark = pytest.mark.unit

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
UI_DIR = PROJECT_ROOT / "ui"

#: AppColors 中定义为 Layer-2 业务 Hex 色的属性（含 TABLE_GRID 的 V/H 别名）。
LAYER2_COLOR_ATTRS: frozenset[str] = frozenset(ThemeColors.__annotations__) | {
    "TABLE_GRID_V",
    "TABLE_GRID_H",
}

#: P2-01 点名且已修复的组件：组件颜色引用可能位于模块级辅助函数中，需显式回归守护。
P201_COMPONENTS: tuple[tuple[str, str], ...] = (
    ("ui/components/backtest/backtest_config_panel.py", "BacktestConfigPanel"),
    ("ui/components/backtest/backtest_result_panel.py", "BacktestResultPanel"),
    ("ui/components/stock_detail_dialog.py", "StockDetailDialog"),
    ("ui/components/config_panels/backup_restore_panel.py", "BackupRestorePanel"),
    ("ui/components/multi_subject_research_panel.py", "MultiSubjectResearchPanel"),
    ("ui/components/news_insight_panel.py", "NewsInsightPanel"),
    ("ui/views/research_comparison_panel.py", "ResearchComparisonPanel"),
    ("ui/views/settings_tabs/research_config_card.py", "ResearchConfigCard"),
    ("ui/views/settings_tabs/tier_api_panel.py", "TierApiPanel"),
    ("ui/views/settings_view.py", "SettingsView"),
    ("ui/views/workbench_panel.py", "WorkbenchPanel"),
)


@dataclass(frozen=True)
class ComponentScan:
    """单个文件的组件扫描结果。"""

    relative_path: str
    violated: tuple[str, ...]


def _display_path(path: Path) -> str:
    try:
        return path.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return str(path)


def _parse(path: Path) -> ast.Module:
    source = path.read_text(encoding="utf-8")
    return ast.parse(source, filename=str(path))


def _is_component_decorator(decorator: ast.expr) -> bool:
    """识别 ``@ft.component``（及 ``from flet import component`` 后的 ``@component``）。"""
    if isinstance(decorator, ast.Attribute):
        return decorator.attr == "component" and isinstance(decorator.value, ast.Name) and decorator.value.id == "ft"
    return isinstance(decorator, ast.Name) and decorator.id == "component"


def _is_component_function(node: ast.AST) -> bool:
    return isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and any(
        _is_component_decorator(decorator) for decorator in node.decorator_list
    )


def _iter_components(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    components: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and _is_component_function(node):
            components.append(node)
    return components


def _referenced_layer2_attrs(node: ast.AST) -> set[str]:
    """收集 ``AppColors.<Layer-2 属性>`` 引用（字符串/注释不参与 AST 匹配）。"""
    found: set[str] = set()
    for child in ast.walk(node):
        if (
            isinstance(child, ast.Attribute)
            and child.attr in LAYER2_COLOR_ATTRS
            and isinstance(child.value, ast.Name)
            and child.value.id == "AppColors"
        ):
            found.add(child.attr)
    return found


def _subscribes_appcolors_theme(node: ast.AST) -> bool:
    """判断组件体内是否调用 ``ft.use_state(AppColors.get_observable_state)``。"""
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr == "use_state"
            and isinstance(func.value, ast.Name)
            and func.value.id == "ft"
        ):
            continue
        initial = child.args[0] if child.args else None
        if initial is None:
            initial = next((kw.value for kw in child.keywords if kw.arg == "initial"), None)
        if (
            isinstance(initial, ast.Attribute)
            and initial.attr == "get_observable_state"
            and isinstance(initial.value, ast.Name)
            and initial.value.id == "AppColors"
        ):
            return True
    return False


def _scan_components(scan_dir: Path) -> list[ComponentScan]:
    """扫描目录下全部 .py；读取/解析失败直接抛错（fail-closed）。"""
    results: list[ComponentScan] = []
    for path in sorted(scan_dir.rglob("*.py")):
        tree = _parse(path)
        violated = tuple(
            component.name
            for component in _iter_components(tree)
            if _referenced_layer2_attrs(component) and not _subscribes_appcolors_theme(component)
        )
        results.append(ComponentScan(relative_path=_display_path(path), violated=violated))
    return results


def _find_component(tree: ast.Module, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            return node
    return None


# ============================================================================
# 契约：引用 Layer-2 业务色的组件必须订阅主题状态
# ============================================================================


def test_all_layer2_consuming_components_subscribe_appcolors_theme() -> None:
    """ui/ 下直接引用 Layer-2 业务色的 @ft.component 必须订阅 AppColors 主题状态。"""
    files_scanned = 0
    components_checked = 0
    violations: list[str] = []

    for path in sorted(UI_DIR.rglob("*.py")):
        files_scanned += 1
        try:
            tree = _parse(path)
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            violations.append(f"{_display_path(path)}: 无法读取/解析源码 ({type(exc).__name__}: {exc})")
            continue
        for component in _iter_components(tree):
            components_checked += 1
            if _referenced_layer2_attrs(component) and not _subscribes_appcolors_theme(component):
                violations.append(f"{_display_path(path)}::{component.name}")

    assert files_scanned > 0, f"未扫描到任何 ui/ 源文件：{_display_path(UI_DIR)}"
    assert components_checked > 0, "未识别到任何 @ft.component 函数，扫描口径失效"
    assert not violations, (
        f"以下 @ft.component 直接引用 AppColors Layer-2 业务色但未订阅主题状态（{len(violations)} 处）：\n"
        + "\n".join(f"  - {v}" for v in violations)
        + "\n修复：组件体内调用 ft.use_state(AppColors.get_observable_state)。"
    )


@pytest.mark.parametrize(("relative_path", "component_name"), P201_COMPONENTS)
def test_p201_named_components_subscribe_appcolors_theme(relative_path: str, component_name: str) -> None:
    """P2-01 点名组件（含颜色引用位于模块级辅助函数的场景）必须订阅主题状态。"""
    tree = _parse(PROJECT_ROOT / relative_path)
    component = _find_component(tree, component_name)

    assert component is not None, f"{relative_path} 中未找到组件 {component_name}"
    assert _is_component_function(component), f"{relative_path}::{component_name} 不是 @ft.component 函数"
    assert _subscribes_appcolors_theme(component), (
        f"{relative_path}::{component_name} 未订阅 AppColors 主题状态；切主题不会重绘（P2-01）"
    )


# ============================================================================
# 扫描器边界（防止契约空转或误报）
# ============================================================================


def _scan_source(tmp_path: Path, source: str) -> list[ComponentScan]:
    (tmp_path / "sample.py").write_text(source, encoding="utf-8")
    return _scan_components(tmp_path)


def test_scan_flags_layer2_consumer_without_subscription(tmp_path: Path) -> None:
    result = _scan_source(
        tmp_path,
        """
import flet as ft
from ui.theme import AppColors


@ft.component
def Missing():
    return ft.Text(color=AppColors.UP_RED)
""",
    )
    assert result[0].violated == ("Missing",)


def test_scan_accepts_layer2_consumer_with_subscription(tmp_path: Path) -> None:
    result = _scan_source(
        tmp_path,
        """
import flet as ft
from ui.theme import AppColors


@ft.component
def Subscribed():
    ft.use_state(AppColors.get_observable_state)
    return ft.Text(color=AppColors.WARNING)
""",
    )
    assert result[0].violated == ()


def test_scan_ignores_layer1_semantic_tokens(tmp_path: Path) -> None:
    """Layer-1 token 随 ColorScheme 自动切换，不要求额外订阅。"""
    result = _scan_source(
        tmp_path,
        """
import flet as ft
from ui.theme import AppColors


@ft.component
def Layer1Only():
    return ft.Text(color=AppColors.TEXT_PRIMARY)
""",
    )
    assert result[0].violated == ()


def test_scan_ignores_helper_functions(tmp_path: Path) -> None:
    """模块级辅助函数不是组件，不直接要求订阅（由调用组件负责）。"""
    result = _scan_source(
        tmp_path,
        """
import flet as ft
from ui.theme import AppColors


def _helper():
    return ft.Text(color=AppColors.SUCCESS)


@ft.component
def Host():
    return _helper()
""",
    )
    assert result[0].violated == ()


def test_scan_fails_closed_on_broken_source(tmp_path: Path) -> None:
    with pytest.raises(SyntaxError) as exc_info:
        _scan_source(tmp_path, "def Broken(:\n")
    assert exc_info.value.lineno == 1
