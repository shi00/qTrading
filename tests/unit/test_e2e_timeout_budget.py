"""E2E 超时预算契约测试（三层时钟同源 + 静态门禁行为）。

守护两组契约：

1. **预算表与注入契约**（``tests/e2e/timeouts.py`` + ``tests/e2e/conftest.py``）：
   - 类别 marker → ``PER_TEST_BUDGET_MS`` → × ``E2E_TIMEOUT_MULTIPLIER`` 查表注入，
     不再由测试文件手写 ``pytest.mark.timeout``；
   - ``OVERRIDES`` 只为有实证缘由的文件保留独立预算；
   - ``BrowserContext`` 经 ``_open_context`` 统一创建，Playwright 隐式默认超时与
     整例 / 步骤两层同源。
2. **门禁行为**（``scripts/check_e2e_timeouts.py``）：对违规样例必须报错，对合法
   样例必须放行（避免门禁退化为空操作）。

根因（run 52459384473 core-a 实证）：步骤预算在 CI 被放大 2.0 倍而 marker 未放大，
``test_screener_anchor_click_run_button_triggers_callback`` 在一次点击重试链中撞满
60s marker，被 pytest-timeout 的 thread 模式硬杀，junit/trace/失败断言全丢失，
只剩裸 ``exit code 1``（同 commit 前一次运行该用例 call 仅 4.35s 通过）。

conftest 相关断言用静态 AST（导入 E2E conftest 会触发模块级 keyring mock /
I18n 初始化，污染单测会话），与 ``tests/unit/test_e2e_asyncio_loop_scope_marker.py``
同策略；预算表本身无副作用，直接导入。
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest

from tests.e2e.timeouts import CATEGORY_MARKERS, OVERRIDES, PER_TEST_BUDGET_MS, TIMEOUTS, scale_timeout

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
CONFTEST_PATH = ROOT / "tests" / "e2e" / "conftest.py"
GATE_PATH = ROOT / "scripts" / "check_e2e_timeouts.py"


def _load_gate_module():
    """以文件路径加载门禁脚本（``scripts/`` 不是包，且不新增 sys.path/`# noqa`）。"""
    spec = importlib.util.spec_from_file_location("check_e2e_timeouts", GATE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_GATE = _load_gate_module()


def _tree() -> ast.Module:
    return ast.parse(CONFTEST_PATH.read_text(encoding="utf-8"))


def _function_node(name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    for node in _tree().body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"tests/e2e/conftest.py 缺少函数 {name}")


def _calls_to(node: ast.AST, func_name: str) -> list[ast.Call]:
    return [
        child
        for child in ast.walk(node)
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Name) and child.func.id == func_name
    ]


# ============================================================================
# 预算表性质
# ============================================================================


def test_every_category_marker_maps_to_positive_budget() -> None:
    """每个类别 marker 都能查到正整数毫秒预算，且预算档位递增。"""
    assert set(CATEGORY_MARKERS.values()) == set(PER_TEST_BUDGET_MS)
    assert all(isinstance(budget, int) and budget > 0 for budget in PER_TEST_BUDGET_MS.values())
    budgets = [PER_TEST_BUDGET_MS[kind] for kind in ("smoke", "standard", "real")]
    assert budgets == sorted(budgets), "smoke < standard < real 的档位关系不得倒置"


def test_overrides_point_to_existing_e2e_files() -> None:
    """OVERRIDES 的键必须是 tests/e2e 下真实存在的测试文件，值为正整数毫秒。"""
    e2e_dir = ROOT / "tests" / "e2e"
    for file_name, budget in OVERRIDES.items():
        assert (e2e_dir / file_name).is_file(), f"OVERRIDES 键 {file_name} 无对应测试文件"
        assert isinstance(budget, int) and budget > 0


def test_scale_timeout_is_the_single_multiplication_entry() -> None:
    """``scale_timeout`` 是唯一缩放实现：整数毫秒 × 倍率，向下取整。"""
    assert scale_timeout(60_000, 2.0) == 120_000
    assert scale_timeout(TIMEOUTS.NAV, 1.0) == TIMEOUTS.NAV
    assert isinstance(scale_timeout(TIMEOUTS.NAV, 1.5), int)


def test_pw_default_is_declared() -> None:
    """Playwright 隐式默认超时必须有具名常量（禁止依赖库内置 30s）。"""
    assert isinstance(TIMEOUTS.PW_DEFAULT, int) and TIMEOUTS.PW_DEFAULT > 0


# ============================================================================
# conftest 注入契约（静态 AST）
# ============================================================================


def test_inject_function_prepends_scaled_marker_from_budget_table() -> None:
    node = _function_node("_inject_per_test_timeout")
    add_marker_calls = [
        child
        for child in ast.walk(node)
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr == "add_marker"
    ]
    assert add_marker_calls, "_inject_per_test_timeout 必须调用 item.add_marker(...)"

    timeout_markers = [
        call
        for call in add_marker_calls
        if isinstance(call.args[0], ast.Call)
        and isinstance(call.args[0].func, ast.Attribute)
        and call.args[0].func.attr == "timeout"
    ]
    assert len(timeout_markers) == 1, "必须前置且仅前置一个 pytest.mark.timeout(...) marker"

    call = timeout_markers[0]
    assert any(
        kw.arg == "append" and isinstance(kw.value, ast.Constant) and kw.value.value is False for kw in call.keywords
    ), "marker 必须 append=False 前置：pytest-timeout 取 get_closest_marker 的首个 marker"
    marker_call = call.args[0]
    assert isinstance(marker_call, ast.Call), "add_marker 的首参必须是 pytest.mark.timeout(...) 调用"
    assert any(
        kw.arg == "func_only" and isinstance(kw.value, ast.Constant) and kw.value.value is True
        for kw in marker_call.keywords
    ), "必须 func_only=True：否则 session 级播种（数百秒）会吃掉 smoke 的整例预算并被硬杀"

    names = {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}
    assert "OVERRIDES" in names, "整例预算必须支持 OVERRIDES"
    assert "PER_TEST_BUDGET_MS" in names, "整例预算必须来自 PER_TEST_BUDGET_MS，不得另立常量"
    assert "TIMEOUT_MULTIPLIER" in names, "必须复用模块级 TIMEOUT_MULTIPLIER，不得另立倍率来源"
    assert "_E2E_SLOW_TIMEOUT_MULTIPLIER_FLOOR" in names, "slow 用例须按下限倍率放大（与步骤超时口径一致）"
    assert _calls_to(node, "max"), "slow 用例的倍率须取 max(TIMEOUT_MULTIPLIER, 下限)"
    assert _calls_to(node, "scale_timeout"), "marker 值必须经 scale_timeout() 缩放，禁止硬编码常量预算"


def test_category_kind_resolution_fails_closed() -> None:
    """类别解析函数必须显式拒绝缺失/重复类别（禁止静默回退默认预算）。"""
    node = _function_node("_e2e_category_kind")
    names = {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}
    assert "CATEGORY_MARKERS" in names
    raise_names: list[str] = []
    for child in ast.walk(node):
        if not isinstance(child, ast.Raise) or not isinstance(child.exc, ast.Call):
            continue
        func = child.exc.func
        if isinstance(func, ast.Attribute):
            raise_names.append(func.attr)
    assert "UsageError" in raise_names, "缺少类别 marker 时必须 pytest.UsageError"


def test_hook_invokes_injection() -> None:
    node = _function_node("pytest_collection_modifyitems")
    assert _calls_to(node, "_inject_per_test_timeout"), (
        "pytest_collection_modifyitems 必须为每个 E2E item 调用 _inject_per_test_timeout(item)"
    )


def test_context_creation_is_single_entry_with_default_timeout() -> None:
    """``BrowserContext`` 只能在 ``_open_context`` 中创建，并统一下发隐式默认超时。"""
    node = _function_node("_open_context")
    names = {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}
    attrs = {child.attr for child in ast.walk(node) if isinstance(child, ast.Attribute)}
    assert "set_default_timeout" in attrs, "必须在创建 context 后注入 Playwright 隐式默认超时"
    assert "PW_DEFAULT" in attrs, "隐式默认超时必须来自 TIMEOUTS.PW_DEFAULT"
    assert "scale_timeout" in names, "隐式默认超时必须经同一 scale_timeout() 缩放"

    creators = [
        child
        for child in ast.walk(_tree())
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr == "new_context"
    ]
    assert len(creators) == 1, f"conftest 只允许 _open_context 创建 context，实际 {len(creators)} 处调用 new_context()"


# ============================================================================
# 门禁行为（合法放行 / 违规阻断）
# ============================================================================


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_gate_accepts_compliant_layout(tmp_path: Path) -> None:
    """合法样例（类别 marker + scale_timeout(TIMEOUTS.X)）必须全部放行。"""
    _write(
        tmp_path / "test_ok.py",
        "import pytest\nfrom tests.e2e.timeouts import TIMEOUTS\n"
        "pytestmark = [pytest.mark.e2e, pytest.mark.timeout_e2e_smoke]\n",
    )
    assert _GATE.check_no_timeout_markers(tmp_path, frozenset()) == []
    assert _GATE.check_no_bare_timeout_literals(tmp_path) == []
    assert _GATE.check_category_markers(tmp_path, CATEGORY_MARKERS) == []


def test_gate_rejects_hand_written_timeout_marker(tmp_path: Path) -> None:
    bad = _write(
        tmp_path / "test_bad.py",
        "import pytest\npytestmark = [pytest.mark.timeout(60), pytest.mark.timeout_e2e_smoke]\n",
    )
    errors = _GATE.check_no_timeout_markers(tmp_path, frozenset())
    assert errors and bad.name in errors[0]


def test_gate_rejects_bare_timeout_literal(tmp_path: Path) -> None:
    _write(
        tmp_path / "test_bad.py",
        "async def f(page):\n"
        "    await page.goto('http://x', timeout=60000)\n"
        "    await g(timeout_s=600.0)\n"
        "    ctx.set_default_timeout(30000)\n",
    )
    errors = _GATE.check_no_bare_timeout_literals(tmp_path)
    assert len(errors) == 3, errors
    joined = "\n".join(errors)
    assert "timeout=60000" in joined and "timeout_s=600.0" in joined and "set_default_timeout(30000)" in joined


def test_gate_rejects_aliased_pytest_mark_timeout(tmp_path: Path) -> None:
    """别名导入（``import pytest as pt``）同样不得写 per-test 超时 marker。"""
    _write(tmp_path / "test_alias.py", "import pytest as pt\npytestmark = [pt.mark.timeout(60)]\n")
    errors = _GATE.check_no_timeout_markers(tmp_path, frozenset())
    assert errors and "pytest.mark.timeout" in errors[0]


def test_gate_requires_exactly_one_category_marker(tmp_path: Path) -> None:
    _write(tmp_path / "test_none.py", "import pytest\npytestmark = [pytest.mark.e2e]\n")
    _write(
        tmp_path / "test_two.py",
        "import pytest\npytestmark = [pytest.mark.timeout_e2e_smoke, pytest.mark.timeout_e2e_standard]\n",
    )
    errors = _GATE.check_category_markers(tmp_path, CATEGORY_MARKERS)
    assert len(errors) == 2, f"缺失与重复类别都必须报错，实际 {errors}"


def test_gate_checks_override_files_exist(tmp_path: Path) -> None:
    _write(tmp_path / "test_ok.py", "import pytest\npytestmark = [pytest.mark.timeout_e2e_smoke]\n")
    errors = _GATE.check_budget_table(
        PER_TEST_BUDGET_MS,
        CATEGORY_MARKERS,
        {"test_missing.py": 1000},
        tmp_path,
    )
    assert any("test_missing.py" in err for err in errors)


def test_gate_rejects_ambiguous_override_filename(tmp_path: Path) -> None:
    """OVERRIDES 以文件名为键：同名文件必须报错，避免预算被静默共用。"""
    body = "import pytest\npytestmark = [pytest.mark.timeout_e2e_standard]\n"
    _write(tmp_path / "test_dup.py", body)
    _write(tmp_path / "visual" / "test_dup.py", body)
    errors = _GATE.check_budget_table(
        PER_TEST_BUDGET_MS,
        CATEGORY_MARKERS,
        {"test_dup.py": 300_000},
        tmp_path,
    )
    assert any("test_dup.py" in err and "唯一" in err for err in errors), errors


def test_gate_rejects_override_that_narrows_budget(tmp_path: Path) -> None:
    """OVERRIDES 只能抬高：低于其类别预算即报错（防止 real 被静默降为 standard）。"""
    _write(
        tmp_path / "test_narrow.py",
        "import pytest\npytestmark = [pytest.mark.timeout_e2e_real]\n",
    )
    errors = _GATE.check_budget_table(
        PER_TEST_BUDGET_MS,
        CATEGORY_MARKERS,
        {"test_narrow.py": 240_000},
        tmp_path,
    )
    assert any("不得收窄" in err for err in errors), errors


def test_gate_reports_budget_table_mismatch() -> None:
    """类别集合与预算键不一致必须报错（防止新增类别漏配预算）。"""
    errors = _GATE.check_budget_table(
        PER_TEST_BUDGET_MS,
        dict(CATEGORY_MARKERS, timeout_e2e_extra="extra"),
        OVERRIDES,
        ROOT / "tests" / "e2e",
    )
    assert any("CATEGORY_MARKERS" in err for err in errors)


def test_repository_currently_complies() -> None:
    """仓库当前状态必须通过全部门禁（与 pre-commit ``e2e-timeout-check`` 同判据）。"""
    assert _GATE.collect_errors() == []
