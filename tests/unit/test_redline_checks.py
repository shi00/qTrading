"""Tests for scripts/check_redlines.py redline automation checks.

验证 R4/R12/R13/R14/R15 五项红线检查的纯函数逻辑与集成正确性：
- 纯函数测试：构造 AST/临时文件验证检测逻辑（误报与漏报边界）
- 集成测试：验证当前代码库通过所有检查（契约测试）
"""

import ast
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import typing
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.meta]

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from check_redlines import (  # noqa: E402 - sys.path 注入后导入
    _KNOWN_UNIT_COLUMNS_HIGH,
    _KNOWN_UNIT_COLUMNS_LOW,
    _R16_SINGLETON_CLASSES,
    _R24_SNAPSHOT_CLASSES,
    _R24_SNAPSHOT_FIELDS,
    _R24_SNAPSHOT_TABLES,
    ScanInputError,
    RedlineBaselineError,
    RedlineHit,
    _base_class_names,
    _check_R16_in_tree,
    _check_R20_in_tree,
    _check_R22_in_tree,
    _check_R24_in_tree,
    _check_R4_fstring_in_tree,
    _check_R4_in_tree,
    _check_R4_literal_assignments_in_tree,
    _check_R4_string_concat_in_tree,
    _check_R4_text_fstring_in_tree,
    _check_R_no_bare_ft_colors_in_tree,
    _check_R_no_bare_font_size_in_tree,
    _decorator_names,
    _extract_cache_manager_dao_instances,
    _extract_dao_classes,
    _extract_table_definition_keys,
    _extract_tablenames_from_models,
    _extract_watermark_key_prefixes,
    _is_settings_tabs_dir,
    _is_singleton_class,
    _is_strategy_subclass,
    _parse_module,
    check_R12,
    check_R13,
    check_R14,
    check_R15,
    check_R16_vm_init_singleton_construction,
    check_R20,
    check_R21,
    check_R22,
    check_R24,
    check_R4,
    check_R4_in_tests,
    check_R4_literal_assignments,
    check_R4_text_fstring_sql,
    check_R_no_bare_ft_colors_in_ui,
    check_R_no_bare_font_size_in_ui,
    load_baseline,
    main,
    validate_baseline,
)


_BASELINE_RULES = ("R20", "R21", "R24", "R4_sql")


def _write_test_baseline(root: Path, entries_by_rule: dict[str, list[dict[str, object]]] | None = None) -> Path:
    """在测试用 ROOT 下写入合规的存量基线（缺省四条规则均为空块）。"""
    entries_by_rule = entries_by_rule or {}
    rules: dict[str, object] = {}
    for rule in _BASELINE_RULES:
        entries = entries_by_rule.get(rule, [])
        rules[rule] = {"count": sum(int(str(entry["count"])) for entry in entries), "entries": entries}
    document = {
        "schema_version": 2,
        # 全 0 表示「无改名信任锚」：改名映射自动回退 HEAD，测试不依赖真实提交历史
        "baseline_commit": "0" * 40,
        "description": "test baseline",
        "updated_at": "2026-12-14T00:00:00Z",
        "rules": rules,
        "history": [],
    }
    path = root / "redlines-baseline.json"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return path


def _frozen_entry(rule: str, path: str, kind: str, detail: str, count: int = 1) -> dict[str, object]:
    """构造与扫描器同一指纹算法的基线条目（行号不入指纹，故任意行号等价）。"""
    return {
        "fingerprint": RedlineHit(rule, path, 1, kind, detail).fingerprint,
        "path": path,
        "kind": kind,
        "detail": detail,
        "count": count,
    }


def _added_errors(errors: list[str], rule: str) -> list[str]:
    """从阻断错误中挑出「新增命中」明细行（排除汇总行与豁免错误）。"""
    return [err for err in errors if err.startswith(f"{rule} 新增:")]


def _first_class_def(code: str) -> ast.ClassDef:
    """从代码中提取第一个 ClassDef 节点。"""
    tree = ast.parse(code)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            return node
    raise AssertionError("No ClassDef found in code")


@pytest.fixture(scope="module")
def full_repo_main() -> tuple[int, str]:
    """对当前仓库只跑一次完整 ``main()``，返回 (退出码, stderr)。

    P0-3：多条契约用例都断言「当前代码库 main() == 0」/「R24 warning 出现在 stderr」，
    逐条重跑会把同一份全仓扫描算 N 遍。改用 module 作用域夹具复用同一结果，断言语义不变；
    夹具只持有一次运行的只读结果，缓存本身由 check_redlines 的 ScanContext 限制在单次
    ``main()`` 内并退出即释放，不构成跨用例共享状态（R7）。
    """
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        exit_code = main()
    return exit_code, stderr.getvalue()


# ============================================================================
# R4 纯函数测试
# ============================================================================


class TestR4PureFunction:
    """R4 纯函数测试：直接调用 _check_R4_in_tree 验证 %s 占位符检测。"""

    def _check(self, code: str) -> list[str]:
        tree = ast.parse(code)
        fake_path = ROOT / "data" / "fake_module.py"
        return _check_R4_in_tree(tree, fake_path)

    def test_detects_percent_s_in_execute(self):
        """conn.execute 字符串中含 %s 应被检测。"""
        code = 'async def f():\n    await conn.execute("SELECT * FROM users WHERE id = %s", user_id)\n'
        errors = self._check(code)
        assert len(errors) == 1
        assert "R4" in errors[0]
        assert "%s" in errors[0]

    def test_detects_percent_s_in_fetchval(self):
        """conn.fetchval 字符串中含 %s 应被检测。"""
        code = 'async def f():\n    await conn.fetchval("SELECT version() WHERE x = %s", x)\n'
        errors = self._check(code)
        assert len(errors) == 1

    def test_detects_percent_s_in_fetchrow(self):
        """conn.fetchrow 字符串中含 %s 应被检测。"""
        code = 'async def f():\n    await conn.fetchrow("SELECT * FROM t WHERE id = %s", x)\n'
        errors = self._check(code)
        assert len(errors) == 1

    def test_dollar_placeholder_not_flagged(self):
        """$1 占位符（asyncpg 正确用法）不应被检测。"""
        code = 'async def f():\n    await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", database)\n'
        errors = self._check(code)
        assert errors == []

    def test_sqlalchemy_text_not_flagged(self):
        """SQLAlchemy conn.execute(sa.text(...)) 不应被检测（参数是 Call 不是 Constant）。"""
        code = 'async def f():\n    await conn.execute(sa.text("SELECT * FROM users WHERE id = :id"))\n'
        errors = self._check(code)
        assert errors == []

    def test_sqlalchemy_stmt_not_flagged(self):
        """SQLAlchemy conn.execute(stmt) 不应被检测（参数是 Name 不是 Constant）。"""
        code = "async def f():\n    stmt = sa.select(User)\n    await conn.execute(stmt)\n"
        errors = self._check(code)
        assert errors == []

    def test_fstring_not_flagged(self):
        """f-string 字符串不应被检测（ast.JoinedStr 不是 ast.Constant）。

        R4 仅针对字符串字面量中的 %s 占位符；f-string 的 SQL 注入是另一个问题
        （应通过白名单校验，而非参数化）。
        """
        code = 'async def f():\n    await conn.execute(f"SELECT * FROM {table}")\n'
        errors = self._check(code)
        assert errors == []

    def test_non_string_constant_not_flagged(self):
        """非字符串常量参数不应被检测。"""
        code = "async def f():\n    await conn.execute(123)\n"
        errors = self._check(code)
        assert errors == []

    def test_no_percent_s_not_flagged(self):
        """字符串中无 %s 不应被检测。"""
        code = 'async def f():\n    await conn.execute("SELECT 1")\n'
        errors = self._check(code)
        assert errors == []

    def test_multiple_percent_s_in_one_call_count_once(self):
        """单个调用中多个 %s 只报一个错误（一个调用一个错误）。"""
        code = 'async def f():\n    await conn.execute("SELECT * FROM users WHERE id = %s AND name = %s", id, name)\n'
        errors = self._check(code)
        assert len(errors) == 1

    def test_non_query_method_not_flagged(self):
        """非查询方法（如 conn.close()）不应被检测。"""
        code = "async def f():\n    await conn.close()\n"
        errors = self._check(code)
        assert errors == []


class TestR4LiteralAssignmentsFunction:
    """R4 补充检测（review07-G18）：'以 SQL 关键字开头 + %s' 字符串字面量。

    绕过路径 1（SQL 存入变量）：``sql = "SELECT ... %s"`` 后 ``conn.execute(sql, x)``，
    原先第一参数非常量未被检出；本检测对字面量本体打标记。
    """

    def _check(self, code: str) -> list[str]:
        import tempfile

        tree = ast.parse(code)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "fake_module.py"
            p.write_text(code, encoding="utf-8")
            return _check_R4_literal_assignments_in_tree(tree, p)

    def test_sql_literal_with_percent_s_detected(self):
        """变量赋值：'SELECT ... %s' 常量字面量应被检测（绕过路径 1）。"""
        code = 'async def f():\n    sql = "SELECT * FROM users WHERE id = %s"\n    await conn.execute(sql, uid)\n'
        errors = self._check(code)
        assert len(errors) == 1
        assert "R4" in errors[0]

    def test_direct_call_not_duplicated(self):
        """conn.execute("...%s...") 直接被原规则命中，本检测不应重复报（去重）。"""
        code = 'async def f():\n    await conn.execute("SELECT * FROM t WHERE id = %s", x)\n'
        errors = self._check(code)
        assert errors == []

    def test_log_message_not_flagged(self):
        """日志/文案（非 SQL 关键字开头）不应被误报（如 '[X] Failed to update %s'）。"""
        code = 'logger.info("[DAO] Failed to update prediction result: %s", (e,))\n'
        errors = self._check(code)
        assert errors == []

    def test_no_percent_s_not_flagged(self):
        """SQL 开头但无 %s 的常量不应被检测。"""
        code = 'async def f():\n    sql = "SELECT * FROM users WHERE id = 1"\n'
        errors = self._check(code)
        assert errors == []

    def test_noqa_r4_exempts_line(self):
        """行尾 # noqa: R4 豁免合法 SQL 模板（如文档化示例）。"""
        code = 'async def f():\n    sql = "SELECT * FROM t WHERE id = %s"  # noqa: R4 - 文档示例\n    return sql\n'
        errors = self._check(code)
        assert errors == []


class TestR4FstringFunction:
    """R4 补充检测（review07-G18）：f-string SQL 模板（绕过路径 2），WARNING 语义。"""

    def _warn(self, code: str) -> list[str]:
        tree = ast.parse(code)
        fake_path = ROOT / "data" / "fake_module.py"
        return _check_R4_fstring_in_tree(tree, fake_path)

    def test_sql_fstring_template_warns(self):
        """f-string 以 SQL 关键字开头应产生 WARNING。"""
        code = 'async def f():\n    sql = f"SELECT DISTINCT ON (ts_code) {cols}"\n'
        warnings = self._warn(code)
        assert len(warnings) == 1
        assert "R4" in warnings[0]

    def test_non_sql_fstring_not_warned(self):
        """非 SQL 开头的 f-string（如文案）不应产生 WARNING。"""
        code = 'msg = f"Security Alert: Only SELECT statements are allowed. Found: {x}"\n'
        warnings = self._warn(code)
        assert warnings == []

    def test_plain_string_not_warned(self):
        """普通字符串（非 f-string）不进入 f-string 检测。"""
        code = 'sql = "SELECT * FROM t"\n'
        warnings = self._warn(code)
        assert warnings == []


class TestR4StringConcatFunction:
    """R4 补充检测（OSS E2）：BinOp `+` 拼接 SQL 模板（绕过路径 2b），WARNING 语义。

    背景：ruff S608 能识别 17 条硬编码 SQL 表达式拼接，而项目自研 check_R4_fstring_sql
    仅覆盖 f-string 形态，对普通字符串 ``+`` 拼接（如 ``"INSERT INTO ..." + col_str + ...``，
    见 stock_dao.py:288）存在盲区。本检测补齐同语义 WARNING。
    """

    def _warn(self, code: str) -> list[str]:
        tree = ast.parse(code)
        fake_path = ROOT / "data" / "fake_module.py"
        return _check_R4_string_concat_in_tree(tree, fake_path)

    def _warn_on_disk(self, code: str) -> list[str]:
        """写临时文件后检测（noqa 豁免需真实行内容，对齐 literal 测试模式）。"""
        tree = ast.parse(code)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "fake_module.py"
            p.write_text(code, encoding="utf-8")
            return _check_R4_string_concat_in_tree(tree, p)

    def test_sql_concat_with_string_left_warns(self):
        """以 SQL 关键字开头的字符串字面量参与 `+` 拼接应产生 WARNING。"""
        code = (
            "async def f():\n"
            '    sql_insert = "INSERT INTO stock_concepts (" + col_str + ") VALUES (" + placeholders + ")"\n'
        )
        warnings = self._warn(code)
        assert len(warnings) == 1
        assert "R4" in warnings[0]
        assert "INSERT" in warnings[0]

    def test_fstring_left_operand_not_flagged(self):
        """左操作数为 f-string 的 BinOp 应交给 f-string 检测而非此处（避免重复报）。"""
        code = 'async def f():\n    sql = f"SELECT {cols}" + " FROM t"\n'
        warnings = self._warn(code)
        assert warnings == []

    def test_non_sql_string_left_not_warned(self):
        """非 SQL 关键字开头的字符串左操作数不应产生 WARNING。"""
        code = 'msg = "prefix" + name\n'
        warnings = self._warn(code)
        assert warnings == []

    def test_noqa_exempts_line(self):
        """行尾 # noqa: R4 豁免合法字符串拼接模板。"""
        code = 'async def f():\n    sql = "INSERT INTO t (" + cols + ")"  # noqa: R4 - 列名来自 ORM 元数据\n'
        warnings = self._warn_on_disk(code)
        assert warnings == []


class TestR4TextFstringFunction:
    """R4 补充检测（DAT-08）：``text(f"...")`` / ``sa.text(f"...")`` 形态，ERROR 语义。

    覆盖场景：
    - text(f"...") / sa.text(f"...") 应被检测
    - 行尾 ``# noqa: R4`` 豁免（对齐 _check_R4_literal_assignments_in_tree 惯例）
    - ft.Text(f"...") 等大写控件名、其它对象方法 text(f"...") 不误报
    - 普通字符串（非 f-string）与变量参数不检测
    """

    def _check(self, code: str, *, add_noqa: bool = False) -> list[str]:
        tree = ast.parse(code)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "fake_module.py"
            content = code + ("  # noqa: R4\n" if add_noqa else "")
            p.write_text(content, encoding="utf-8")
            return _check_R4_text_fstring_in_tree(tree, p)

    def test_text_fstring_detected(self):
        """text(f"...") 拼 SQL 应被检测为 ERROR。"""
        code = "from sqlalchemy import text\nconn.execute(text(f\"SET LOCAL timeout = '{t}'\"))"
        errors = self._check(code)
        assert len(errors) == 1
        assert "R4 f-string 拼接 SQL" in errors[0]

    def test_sa_text_fstring_detected(self):
        """sa.text(f"...") 形态应被检测为 ERROR。"""
        code = 'conn.execute(sa.text(f"SELECT {cols} FROM t"))'
        errors = self._check(code)
        assert len(errors) == 1
        assert "R4 f-string 拼接 SQL" in errors[0]

    def test_sqlalchemy_text_fstring_detected(self):
        """sqlalchemy.text(f"...") 形态应被检测为 ERROR。"""
        code = 'conn.execute(sqlalchemy.text(f"SELECT * FROM {tbl}"))'
        errors = self._check(code)
        assert len(errors) == 1

    def test_noqa_exempted(self):
        """行尾 # noqa: R4 应豁免 text(f"...")。"""
        code = "conn.execute(text(f\"SET LOCAL timeout = '{t}'\"))"
        errors = self._check(code, add_noqa=True)
        assert errors == []

    def test_ft_text_not_flagged(self):
        """ft.Text(f"...") 大写控件名不应误报。"""
        code = 'ft.Text(f"row {i} loaded")'
        errors = self._check(code)
        assert errors == []

    def test_object_method_text_not_flagged(self):
        """其它对象的方法 text(f"...") 不应误报（非 SQLAlchemy text）。"""
        code = 'obj.text(f"anything {x}")'
        errors = self._check(code)
        assert errors == []

    def test_plain_string_not_flagged(self):
        """text("...") 普通字符串（非 f-string）不应检测。"""
        code = 'conn.execute(text("SELECT 1"))'
        errors = self._check(code)
        assert errors == []

    def test_variable_arg_not_flagged(self):
        """text(var) 变量参数（非 f-string）不应检测。"""
        code = "conn.execute(text(sql_query))"
        errors = self._check(code)
        assert errors == []


# ============================================================================
# R4 (tests/) 函数测试：验证 check_R4_in_tests 的目录扫描与误报防护
# ============================================================================


class TestR4InTestsFunction:
    """R4 (tests/) 函数测试：验证 check_R4_in_tests 的目录扫描行为与误报防护。

    覆盖 P3-CheckRedlines-Tests-Dir 的关键场景：
    - tests/ 目录下 R4 违规（conn.execute("...%s...")）应被检测
    - tests/ 目录下 "%s" % var 字符串格式化不应被误报（BinOp 表达式，第一个参数非 Constant）
    - tests/ 目录下字符串字面量含 R4 模式不应被误报（AST 不进入字符串内部）
    - tests/ 目录下 @pytest.fixture 函数内的违规应被检测（fixture 不影响 AST 检查）
    - tests/ 目录不存在时应返回空列表
    """

    def test_violation_in_tests_detected(self, tmp_path, monkeypatch):
        """tests/ 目录下含 conn.execute("...%s...") 应被检测。"""
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_bad.py").write_text(
            'async def f():\n    await conn.execute("SELECT * FROM t WHERE id = %s", x)\n',
            encoding="utf-8",
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R4_in_tests()
        assert len(errors) == 1
        assert "R4" in errors[0]
        assert "%s" in errors[0]

    def test_percent_format_not_flagged(self, tmp_path, monkeypatch):
        """``"%s" % var`` 字符串格式化不应被误报（BinOp，第一个参数非 Constant）。"""
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_format.py").write_text(
            'def test_something():\n    msg = "%s is broken" % name\n    assert msg\n',
            encoding="utf-8",
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R4_in_tests()
        assert errors == []

    def test_string_literal_with_r4_pattern_not_flagged(self, tmp_path, monkeypatch):
        """字符串字面量含 R4 模式（作为测试用例数据）不应被误报。

        AST 不会进入字符串字面量内部解析，因此 ``code = 'await conn.execute("...%s...")'``
        中的 ``code`` 是 Constant 字符串赋值，不是真实的 conn.execute 调用。
        """
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_fixture.py").write_text(
            "def test_r4_detection():\n"
            "    code = 'await conn.execute(\"SELECT * FROM t WHERE id = %s\", x)'\n"
            "    assert '%s' in code\n",
            encoding="utf-8",
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R4_in_tests()
        assert errors == []

    def test_violation_in_pytest_fixture_detected(self, tmp_path, monkeypatch):
        """@pytest.fixture 函数内的 R4 违规应被检测（fixture 不影响 AST 检查）。"""
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_fixture_bad.py").write_text(
            "import pytest\n"
            "@pytest.fixture\n"
            "async def bad_cursor():\n"
            '    await conn.execute("SELECT * FROM t WHERE id = %s", x)\n'
            "    return None\n",
            encoding="utf-8",
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R4_in_tests()
        assert len(errors) == 1
        assert "R4" in errors[0]

    def test_tests_dir_not_exists_returns_empty(self, tmp_path, monkeypatch):
        """tests/ 目录不存在时应返回空列表。"""
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R4_in_tests()
        assert errors == []

    def test_skip_cache_dirs(self, tmp_path, monkeypatch):
        """__pycache__/.pytest_cache/.ruff_cache/.tmp 目录应被跳过。"""
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        # 在缓存目录下放违规文件，应被跳过
        for cache_dir in ("__pycache__", ".pytest_cache", ".ruff_cache", ".tmp"):
            cache_path = tests_dir / cache_dir
            cache_path.mkdir()
            (cache_path / "cached_module.py").write_text(
                'async def f():\n    await conn.execute("SELECT * FROM t WHERE id = %s", x)\n',
                encoding="utf-8",
            )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R4_in_tests()
        assert errors == []

    def test_dollar_placeholder_not_flagged(self, tmp_path, monkeypatch):
        """tests/ 目录下 $1 占位符（asyncpg 正确用法）不应被检测。"""
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_ok.py").write_text(
            'async def f():\n    await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", db)\n',
            encoding="utf-8",
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R4_in_tests()
        assert errors == []

    def test_sync_call_without_await_detected(self, tmp_path, monkeypatch):
        """同步调用（无 await）的 conn.execute 也应被检测。

        _check_R4_in_tree 只匹配 Call 节点，不关心是否在 await 中。
        测试代码中 mock 调用通常无 await，应同样受 R4 红线约束。
        """
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_sync.py").write_text(
            'def test_sync_call():\n    conn.execute("SELECT * FROM t WHERE id = %s", x)\n',
            encoding="utf-8",
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R4_in_tests()
        assert len(errors) == 1
        assert "R4" in errors[0]

    def test_subdirectory_scanned_recursively(self, tmp_path, monkeypatch):
        """tests/integration/ 子目录下的违规也应被递归扫描。"""
        tests_dir = tmp_path / "tests"
        integration_dir = tests_dir / "integration"
        integration_dir.mkdir(parents=True)
        (integration_dir / "test_integration.py").write_text(
            'async def test_db():\n    await conn.execute("SELECT * FROM t WHERE id = %s", x)\n',
            encoding="utf-8",
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R4_in_tests()
        assert len(errors) == 1
        assert "R4" in errors[0]

    def test_non_conn_variable_name_detected(self, tmp_path, monkeypatch):
        """变量名不是 conn 的 asyncpg 调用也应被检测。

        _check_R4_in_tree 不依赖调用者变量名，只匹配 .<method>("...%s...") 模式。
        """
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_db_var.py").write_text(
            'async def f():\n    await db.execute("SELECT * FROM t WHERE id = %s", x)\n',
            encoding="utf-8",
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R4_in_tests()
        assert len(errors) == 1
        assert "R4" in errors[0]

    def test_triple_quoted_string_detected(self, tmp_path, monkeypatch):
        """三引号字符串字面量含 %s 也应被检测（AST 中是单个 Constant）。"""
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_triple.py").write_text(
            'async def f():\n    await conn.execute("""SELECT * FROM t WHERE id = %s""", x)\n',
            encoding="utf-8",
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R4_in_tests()
        assert len(errors) == 1
        assert "R4" in errors[0]


class TestR4InTestsExtendedPatterns:
    """R4（tests/）扩展形态：text(f"...") 与「SQL 先绑定变量再查询」。"""

    @staticmethod
    def _scan(tmp_path, monkeypatch, filename: str, source: str) -> list[str]:
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir(exist_ok=True)
        (tests_dir / filename).write_text(source, encoding="utf-8")
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        return check_redlines.check_R4_in_tests()

    def test_text_fstring_in_tests_detected(self, tmp_path, monkeypatch):
        """tests/ 中真实 ``text(f"...")`` 拼 SQL 应被检测。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_bad_text.py",
            'async def f():\n    await conn.execute(text(f"SELECT * FROM t WHERE id = {x}"))\n',
        )
        assert len(errors) == 1
        assert "text(f...)" in errors[0]

    def test_sql_name_binding_then_query_detected(self, tmp_path, monkeypatch):
        """``sql = "…%s…"`` 后作为查询首参应被检测（绕过路径 3）。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_bad_binding.py",
            'async def f():\n    sql = "SELECT * FROM t WHERE id = %s"\n    await conn.execute(sql, x)\n',
        )
        assert len(errors) == 1
        assert "经变量传入" in errors[0]

    def test_dollar_placeholder_binding_not_flagged(self, tmp_path, monkeypatch):
        """``sql = "…$1…"`` 合法参数化写法不应被检测。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_ok_binding.py",
            'async def f():\n    sql = "SELECT * FROM t WHERE id = $1"\n    await conn.execute(sql, x)\n',
        )
        assert errors == []

    def test_sql_string_not_queried_not_flagged(self, tmp_path, monkeypatch):
        """仅保存 SQL 字符串（未传入查询）的测试数据不应被误报。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_data_only.py",
            'def test_x():\n    sql = "SELECT * FROM t WHERE id = %s"\n    assert "%s" in sql\n',
        )
        assert errors == []

    def test_reassignment_after_control_flow_not_flagged(self, tmp_path, monkeypatch):
        """分支内重新赋值后查询应保守不报（清空跨分支绑定，避免误判）。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_branch_binding.py",
            "async def f(cond):\n"
            '    sql = "SELECT * FROM t WHERE id = $1"\n'
            "    if cond:\n"
            '        sql = "SELECT * FROM t WHERE id = %s"\n'
            "    await conn.execute(sql, x)\n",
        )
        assert errors == []

    def test_noqa_exempts_binding_query(self, tmp_path, monkeypatch):
        """查询行 ``# noqa: R4`` 应豁免变量绑定形态。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_noqa_binding.py",
            "async def f():\n"
            '    sql = "SELECT * FROM t WHERE id = %s"\n'
            "    await conn.execute(sql, x)  # noqa: R4 - 测试替身\n",
        )
        assert errors == []

    def test_direct_percent_call_still_detected(self, tmp_path, monkeypatch):
        """既有直接 ``conn.execute("…%s…")`` 检测不回归。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_direct_regression.py",
            'async def f():\n    await conn.execute("SELECT * FROM t WHERE id = %s", x)\n',
        )
        assert len(errors) == 1
        assert "%s" in errors[0]

    def test_binding_line_noqa_exempts(self, tmp_path, monkeypatch):
        """``# noqa: R4`` 写在绑定行也应豁免。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_noqa_binding_line.py",
            "async def f():\n"
            '    sql = "SELECT * FROM t WHERE id = %s"  # noqa: R4 - 测试替身\n'
            "    await conn.execute(sql, x)\n",
        )
        assert errors == []

    def test_annassign_binding_detected(self, tmp_path, monkeypatch):
        """带类型注解的 ``sql: str = "…%s…"`` 绑定同样应被检测。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_annassign.py",
            'async def f():\n    sql: str = "SELECT * FROM t WHERE id = %s"\n    await conn.execute(sql, x)\n',
        )
        assert len(errors) == 1

    def test_augassign_and_unpacking_clear_binding(self, tmp_path, monkeypatch):
        """增量赋值/解包重绑定后应清除旧 SQL 绑定（保守不报）。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_rebind.py",
            "async def f():\n"
            '    sql = "SELECT * FROM t WHERE id = %s"\n'
            '    sql, *rest = ("x", "y")\n'
            '    sql += " AND 1=1"\n'
            "    await conn.execute(sql, x)\n",
        )
        assert errors == []

    def test_return_query_detected(self, tmp_path, monkeypatch):
        """``return await conn.execute(sql)`` 形态也应被检测。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_return_query.py",
            'async def f():\n    sql = "SELECT * FROM t WHERE id = %s"\n    return await conn.execute(sql, x)\n',
        )
        assert len(errors) == 1

    def test_branch_internal_assignment_and_query_not_flagged(self, tmp_path, monkeypatch):
        """分支内赋值后立即查询应保守不报（不深入控制流子块）。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_branch_internal.py",
            "async def f(cond):\n"
            "    if cond:\n"
            '        sql = "SELECT * FROM t WHERE id = %s"\n'
            "        await conn.execute(sql, x)\n",
        )
        assert errors == []

    def test_control_flow_blocks_not_descended(self, tmp_path, monkeypatch):
        """with/try/match 等控制流子块内的赋值与查询均保守跳过（避免跨分支伪造）。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_control_flow_blocks.py",
            "async def f(kind):\n"
            "    async with conn.transaction():\n"
            '        sql = "SELECT * FROM t WHERE id = %s"\n'
            "        await conn.execute(sql, x)\n"
            "    try:\n"
            '        sql = "SELECT * FROM t WHERE id = %s"\n'
            "        await conn.execute(sql, x)\n"
            "    except Exception:\n"
            "        pass\n"
            "    match kind:\n"
            '        case "a":\n'
            '            sql = "SELECT * FROM t WHERE id = %s"\n'
            "            await conn.execute(sql, x)\n",
        )
        assert errors == []

    def test_nested_function_scope_not_leaked(self, tmp_path, monkeypatch):
        """外层绑定不泄漏进嵌套函数（嵌套作用域独立分析，保守不报）。"""
        errors = self._scan(
            tmp_path,
            monkeypatch,
            "test_nested_scope.py",
            "async def outer():\n"
            '    sql = "SELECT * FROM t WHERE id = %s"\n'
            "    async def inner():\n"
            "        await conn.execute(sql, x)\n"
            "    await inner()\n",
        )
        assert errors == []


# ============================================================================
# R12 纯函数测试
# ============================================================================


class TestR12PureFunction:
    """R12 纯函数测试：验证 __tablename__ 与 TABLE_DEFINITIONS key 提取逻辑。"""

    def test_extract_tablenames(self, tmp_path):
        """从 models.py 提取 __tablename__ 字符串值。"""
        models_py = tmp_path / "models.py"
        models_py.write_text(
            'class Stock:\n    __tablename__ = "stock_basic"\nclass DailyQuotes:\n    __tablename__ = "daily_quotes"\n',
            encoding="utf-8",
        )
        names = _extract_tablenames_from_models(models_py)
        assert names == {"stock_basic", "daily_quotes"}

    def test_extract_table_definition_keys(self, tmp_path):
        """从 data_dictionary.py 提取 TABLE_DEFINITIONS 字典 key。"""
        dict_py = tmp_path / "data_dictionary.py"
        dict_py.write_text(
            "TABLE_DEFINITIONS = {\n"
            '    "stock_basic": {"alias": "tab_stock_basic"},\n'
            '    "daily_quotes": {"alias": "tab_daily_quotes"},\n'
            "}\n",
            encoding="utf-8",
        )
        keys = _extract_table_definition_keys(dict_py)
        assert keys == {"stock_basic", "daily_quotes"}

    def test_extract_tablenames_ignores_non_string(self, tmp_path):
        """非字符串 __tablename__ 赋值应被忽略。"""
        models_py = tmp_path / "models.py"
        models_py.write_text("class Foo:\n    __tablename__ = 123\n", encoding="utf-8")
        names = _extract_tablenames_from_models(models_py)
        assert names == set()

    def test_extract_tablenames_ignores_non_assign(self, tmp_path):
        """__tablename__ 作为类属性注解（AnnAssign）应被忽略（项目用 Assign 不用 AnnAssign）。"""
        models_py = tmp_path / "models.py"
        models_py.write_text('class Foo:\n    __tablename__: str = "foo"\n', encoding="utf-8")
        names = _extract_tablenames_from_models(models_py)
        assert names == set()

    def test_extract_table_definition_keys_ignores_wrong_var(self, tmp_path):
        """非 TABLE_DEFINITIONS 的字典赋值应被忽略。"""
        dict_py = tmp_path / "data_dictionary.py"
        dict_py.write_text(
            'OTHER_DICT = {"foo": 1}\nTABLE_DEFINITIONS = {"stock_basic": {}}\n',
            encoding="utf-8",
        )
        keys = _extract_table_definition_keys(dict_py)
        assert keys == {"stock_basic"}


# ============================================================================
# R13 纯函数测试
# ============================================================================


class TestR13PureFunction:
    """R13 纯函数测试：验证 DAO 类提取与 CacheManager 实例化提取逻辑。"""

    def test_extract_dao_classes(self, tmp_path):
        """从 daos/ 目录提取继承 BaseDao 的类名。"""
        daos_dir = tmp_path / "daos"
        daos_dir.mkdir()
        (daos_dir / "stock_dao.py").write_text(
            "from data.persistence.daos.base_dao import BaseDao\nclass StockDao(BaseDao):\n    pass\n",
            encoding="utf-8",
        )
        (daos_dir / "base_dao.py").write_text("class BaseDao:\n    pass\n", encoding="utf-8")
        result = _extract_dao_classes(daos_dir)
        assert "StockDao" in result
        assert "BaseDao" not in result  # base_dao.py 被排除

    def test_extract_dao_classes_ignores_non_base_dao(self, tmp_path):
        """不继承 BaseDao 的类不应被提取。"""
        daos_dir = tmp_path / "daos"
        daos_dir.mkdir()
        (daos_dir / "foo_dao.py").write_text("class FooDao:\n    pass\n", encoding="utf-8")
        result = _extract_dao_classes(daos_dir)
        assert "FooDao" not in result

    def test_extract_cache_manager_instances(self, tmp_path):
        """从 CacheManager.__init__ 提取实例化的 DAO 类名。"""
        cm_py = tmp_path / "cache_manager.py"
        cm_py.write_text(
            "class CacheManager:\n"
            "    def __init__(self):\n"
            "        self.stock_dao = StockDao(self.engine)\n"
            "        self.quote_dao = QuoteDao(self.engine)\n"
            "    def read_db(self):\n"
            "        dao = BaseDao(self.engine)  # __init__ 外不应被捕获\n"
            "        return dao\n",
            encoding="utf-8",
        )
        result = _extract_cache_manager_dao_instances(cm_py)
        assert "StockDao" in result
        assert "QuoteDao" in result
        assert "BaseDao" not in result  # __init__ 外的不被捕获

    def test_extract_cache_manager_instances_only_init(self, tmp_path):
        """仅扫描 __init__ 方法，其他方法的实例化不被捕获。"""
        cm_py = tmp_path / "cache_manager.py"
        cm_py.write_text(
            "class CacheManager:\n"
            "    def __init__(self):\n"
            "        self.stock_dao = StockDao(self.engine)\n"
            "    def other_method(self):\n"
            "        self.extra_dao = ExtraDao(self.engine)\n",
            encoding="utf-8",
        )
        result = _extract_cache_manager_dao_instances(cm_py)
        assert "StockDao" in result
        assert "ExtraDao" not in result  # other_method 内的不被捕获


# ============================================================================
# R14 纯函数测试
# ============================================================================


class TestR14PureFunction:
    """R14 纯函数测试：验证策略子类识别与装饰器检测逻辑。"""

    def test_strategy_subclass_detected(self):
        """继承 BaseStrategy 的类应被识别为策略子类。"""
        node = _first_class_def("class MyStrategy(BaseStrategy):\n    pass\n")
        assert _is_strategy_subclass(node) is True

    def test_polars_subclass_detected(self):
        """继承 PolarsBaseStrategy 的类应被识别为策略子类。"""
        node = _first_class_def("class MyStrategy(PolarsBaseStrategy):\n    pass\n")
        assert _is_strategy_subclass(node) is True

    def test_base_strategy_not_flagged(self):
        """BaseStrategy 基类自身不应被识别为策略子类。"""
        node = _first_class_def("class BaseStrategy(ABC):\n    pass\n")
        assert _is_strategy_subclass(node) is False

    def test_polars_base_not_flagged(self):
        """PolarsBaseStrategy 基类自身不应被识别为策略子类。"""
        node = _first_class_def("class PolarsBaseStrategy(BaseStrategy, AIStrategyMixin):\n    pass\n")
        assert _is_strategy_subclass(node) is False

    def test_mixin_not_flagged(self):
        """AIStrategyMixin 不应被识别为策略子类。"""
        node = _first_class_def("class AIStrategyMixin:\n    pass\n")
        assert _is_strategy_subclass(node) is False

    def test_non_strategy_not_flagged(self):
        """不继承策略基类的类不应被识别。"""
        node = _first_class_def("class Foo:\n    pass\n")
        assert _is_strategy_subclass(node) is False

    def test_decorator_names_register_strategy_call(self):
        """@register_strategy("key") 装饰器应被识别。"""
        node = _first_class_def('@register_strategy("oversold")\nclass Foo:\n    pass\n')
        assert "register_strategy" in _decorator_names(node)

    def test_decorator_names_register_singleton_name(self):
        """@register_singleton 装饰器应被识别。"""
        node = _first_class_def("@register_singleton\nclass Foo:\n    pass\n")
        assert "register_singleton" in _decorator_names(node)


# ============================================================================
# R15 纯函数测试
# ============================================================================


class TestR15PureFunction:
    """R15 纯函数测试：验证单例类识别逻辑。"""

    def test_singleton_with_instance_attr_detected(self):
        """有 _instance 类属性 + __new__ 的类应被识别为单例。"""
        node = _first_class_def(
            "class MySingleton:\n"
            "    _instance = None\n"
            "    def __new__(cls):\n"
            "        if cls._instance is None:\n"
            "            cls._instance = super().__new__(cls)\n"
            "        return cls._instance\n"
        )
        assert _is_singleton_class(node) is True

    def test_singleton_with_reset_detected(self):
        """有 __new__ + _reset_singleton 的类应被识别为单例（无显式 _instance 类属性）。"""
        node = _first_class_def(
            "class MySingleton:\n"
            "    def __new__(cls):\n"
            '        if not hasattr(cls, "_instance"):\n'
            "            cls._instance = super().__new__(cls)\n"
            "        return cls._instance\n"
            "    @classmethod\n"
            "    def _reset_singleton(cls):\n"
            "        cls._instance = None\n"
        )
        assert _is_singleton_class(node) is True

    def test_plain_class_not_detected(self):
        """普通类不应被识别为单例。"""
        node = _first_class_def("class Foo:\n    pass\n")
        assert _is_singleton_class(node) is False

    def test_class_with_new_only_not_detected(self):
        """仅有 __new__ 但无 _instance/_reset_singleton 的类不应被识别（避免误报不可变类型）。"""
        node = _first_class_def("class Foo:\n    def __new__(cls):\n        return super().__new__(cls)\n")
        assert _is_singleton_class(node) is False

    def test_class_with_instance_only_not_detected(self):
        """仅有 _instance 类属性但无 __new__ 的类不应被识别（可能是普通类属性）。"""
        node = _first_class_def("class Foo:\n    _instance = None\n")
        assert _is_singleton_class(node) is False

    def test_class_with_reset_only_not_detected(self):
        """仅有 _reset_singleton 但无 __new__ 的类不应被识别（如 ProxyManager 模块级状态单例）。"""
        node = _first_class_def("class Foo:\n    @classmethod\n    def _reset_singleton(cls):\n        pass\n")
        assert _is_singleton_class(node) is False

    def test_instance_attr_with_public_accessor_detected(self):
        """_instance 类属性 + 公开访问器（get_instance 引用 _instance）应识别（G19 扩展：模块级事实单例）。"""
        node = _first_class_def(
            "class MySingleton:\n"
            "    _instance = None\n"
            "    @classmethod\n"
            "    def get_instance(cls):\n"
            "        return cls._instance\n"
        )
        assert _is_singleton_class(node) is True

    def test_instance_attr_with_reset_detected(self):
        """_instance 类属性 + _reset_singleton（无 __new__）应识别（G19 扩展）。"""
        node = _first_class_def(
            "class MySingleton:\n"
            "    _instance = None\n"
            "    @classmethod\n"
            "    def _reset_singleton(cls):\n"
            "        cls._instance = None\n"
        )
        assert _is_singleton_class(node) is True

    def test_private_method_not_accessor(self):
        """仅私有方法（如 _init）引用 _instance 不视为公开访问器 → 不识别（避免常量持有类误报）。"""
        node = _first_class_def(
            "class MyStorage:\n    _instance = {}\n    def _init(self):\n        return self._instance\n"
        )
        assert _is_singleton_class(node) is False


# ============================================================================
# R16 纯函数测试 (review07-G20)
# ============================================================================


def _r16_check(code: str) -> list[str]:
    """构造临时源码树并调用 _check_R16_in_tree（源码经临时文件落盘以支持 noqa 行读取）。"""
    import tempfile
    from pathlib import Path

    tree = ast.parse(code)
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "ui" / "viewmodels" / "fake_vm.py"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(code, encoding="utf-8")
        return _check_R16_in_tree(tree, p)


class TestR16PureFunction:
    """R16 纯函数测试：验证 ViewModel __init__ 构造已注册单例的检测逻辑。"""

    def test_detects_singleton_construction_in_init(self):
        """VM __init__ 中构造已注册单例应被检测。"""
        code = "import services.task_manager\nclass MyVM:\n    def __init__(self):\n        self._tm = TaskManager()\n"
        errors = _r16_check(code)
        assert len(errors) == 1
        assert "R16" in errors[0]
        assert "TaskManager" in errors[0]

    def test_noqa_r16_exempts_line(self):
        """显式 # noqa: R16 豁免的调用行不应被检测。"""
        code = (
            "import services.task_manager\n"
            "class MyVM:\n"
            "    def __init__(self):\n"
            "        self._tm = TaskManager()  # noqa: R16 - 持有引用\n"
        )
        errors = _r16_check(code)
        assert errors == []

    def test_reflection_without_construction_not_detected(self):
        """仅引用（赋值给变量引用而非构造调用，如 lambda/类型传递）不涉及构造则不应报。"""
        code = "class MyVM:\n    def __init__(self):\n        self._tp = ThreadPoolManager  # 仅类型引用\n"
        errors = _r16_check(code)
        assert errors == []

    def test_non_singleton_call_not_detected(self):
        """构造非注册单例类（如普通类）不应被检测。"""
        code = "class MyVM:\n    def __init__(self):\n        self._x = SomeService()\n"
        errors = _r16_check(code)
        assert errors == []

    def test_other_methods_not_scanned(self):
        """仅 __init__ 被扫描；其他方法中构造单例不报（避免误伤命令内 DI）。"""
        code = (
            "import services.task_manager\n"
            "class MyVM:\n"
            "    def __init__(self):\n"
            "        pass\n"
            "    def run(self):\n"
            "        m = TaskManager()\n"
        )
        errors = _r16_check(code)
        assert errors == []

    def test_whitelist_matches_content(self):
        """单例白名单与 singleton-lifecycle.md 注册清单保持一致（联动 G24 动态比对测试）。"""
        assert "TaskManager" in _R16_SINGLETON_CLASSES
        assert "DataProcessor" in _R16_SINGLETON_CLASSES
        assert "SomeService" not in _R16_SINGLETON_CLASSES

    def test_whitelist_matches_documented_singletons(self):
        """R16 单例白名单 == singleton-lifecycle.md 注册单例集合（防漂移传递闭包）。

        G24 的 TestSingletonRegistryConsistency 强制 文档清单 ↔ singleton_registry 一致；
        本测试再强制 白名单 ↔ 文档清单 一致，二者传递闭包确保白名单永不漂移。
        """
        import re

        content = (ROOT / "docs" / "architecture" / "singleton-lifecycle.md").read_text(encoding="utf-8")
        section = content.split("**注册单例（", 1)[1].split("**非注册单例", 1)[0]
        documented = frozenset(re.findall(r"^\| `(\w+)`", section, flags=re.M))
        assert documented == _R16_SINGLETON_CLASSES, (
            "check_redlines.py _R16_SINGLETON_CLASSES 与 singleton-lifecycle.md 注册清单不一致。"
            f"\n白名单独有: {sorted(_R16_SINGLETON_CLASSES - documented)}"
            f"\n文档独有: {sorted(documented - _R16_SINGLETON_CLASSES)}"
        )


# ============================================================================
# R20 报告模式纯函数测试
# ============================================================================


def _r20_check(code: str) -> list[str]:
    """对代码片段执行 R20 报告模式纯函数检查（fake 路径挂在 strategies/ 下）。"""
    tree = ast.parse(code)
    fake_path = ROOT / "strategies" / "fake_module.py"
    return _check_R20_in_tree(tree, fake_path)


class TestR20PureFunction:
    """R20 报告模式纯函数测试：验证已知单位列裸数值比较检测与豁免边界。

    覆盖窄规则（第一阶段）判定：HIGH 列直判、LOW 列仅非 0 字面量报警、
    换算调用/已换算变量/字面量 0/计算表达式豁免、变量名形态仅 HIGH 列。
    """

    def test_high_column_vs_nonzero_literal_warns(self):
        """HIGH 列与裸数值比较（pl.col('north_money') > 500）应报警。"""
        code = "import polars as pl\ndef f(lf):\n    return lf.filter(pl.col('north_money') > 500)\n"
        warnings = _r20_check(code)
        assert len(warnings) == 1
        assert "R20" in warnings[0]
        assert "north_money" in warnings[0]

    def test_high_column_vs_zero_not_warned(self):
        """HIGH 列与字面量 0 比较（健全性检查）不应报警。"""
        code = "import polars as pl\ndef f(lf):\n    return lf.filter(pl.col('net_amount') > 0)\n"
        assert _r20_check(code) == []

    def test_high_column_vs_conversion_call_not_warned(self):
        """对侧为 threshold_in_data_unit 调用（已换算）不应报警。"""
        code = (
            "import polars as pl\n"
            "def f(lf):\n"
            "    return lf.filter(pl.col('north_money') > threshold_in_data_unit(lf, 'north_money', 'm_cny', 50, 'yi_cny'))\n"
        )
        assert _r20_check(code) == []

    def test_conversion_call_with_module_prefix_exempt(self):
        """对侧为模块前缀的换算调用（utils.threshold_in_data_unit）同样豁免。"""
        code = (
            "import polars as pl\n"
            "def f(lf):\n"
            "    return lf.filter(pl.col('north_money') > utils.threshold_in_data_unit(lf, 'north_money', 'm_cny', 50, 'yi_cny'))\n"
        )
        assert _r20_check(code) == []

    def test_high_column_vs_converted_variable_not_warned(self):
        """对侧为同函数内由换算调用赋值的变量（已换算阈值）不应报警。"""
        code = (
            "import polars as pl\n"
            "def f(lf):\n"
            "    threshold = threshold_in_data_unit(lf, 'north_money', 'm_cny', 50, 'yi_cny')\n"
            "    return lf.filter(pl.col('north_money') > threshold)\n"
        )
        assert _r20_check(code) == []

    def test_annassign_converted_variable_exempt(self):
        """AnnAssign 形态（threshold: float = threshold_in_data_unit(...)）同样追踪。"""
        code = (
            "import polars as pl\n"
            "def f(lf):\n"
            "    threshold: float = threshold_in_data_unit(lf, 'north_money', 'm_cny', 50, 'yi_cny')\n"
            "    return lf.filter(pl.col('north_money') > threshold)\n"
        )
        assert _r20_check(code) == []

    def test_high_variable_form_warns(self):
        """变量承载列值（DATA-01 形态 north_money_val <= target_flow）应报警。"""
        code = "def f():\n    return north_money_val <= target_flow\n"
        warnings = _r20_check(code)
        assert len(warnings) == 1
        assert "R20" in warnings[0]
        assert "north_money" in warnings[0]

    def test_high_variable_form_converted_exempt(self):
        """变量承载列值但对侧为已换算变量（修复后代码）不应报警。"""
        code = (
            "def f(df):\n"
            "    threshold = threshold_in_data_unit(df, 'north_money', 'm_cny', 50, 'yi_cny')\n"
            "    return north_money_val <= threshold\n"
        )
        assert _r20_check(code) == []

    def test_low_column_vs_nonzero_literal_warns(self):
        """LOW 列与裸数值比较（pl.col('total_mv') > 100）应报警。"""
        code = "import polars as pl\ndef f(lf):\n    return lf.filter(pl.col('total_mv') > 100)\n"
        warnings = _r20_check(code)
        assert len(warnings) == 1
        assert "total_mv" in warnings[0]

    def test_low_column_vs_plain_variable_not_warned(self):
        """LOW 列与普通变量比较（无法区分已换算/裸值）不报警（避免误报）。"""
        code = "import polars as pl\ndef f(lf):\n    return lf.filter(pl.col('total_mv') > mv_threshold)\n"
        assert _r20_check(code) == []

    def test_low_variable_form_not_warned(self):
        """LOW 列不做变量名推断（volume/vol_ratio 等无关变量不误报）。"""
        code = "def f():\n    if volume > 1000 or vol_ratio_threshold > 1.7:\n        return True\n    return False\n"
        assert _r20_check(code) == []

    def test_equality_not_flagged(self):
        """==/!= 比较不构成量纲错误，不报警。"""
        code = "import polars as pl\ndef f(lf):\n    return lf.filter(pl.col('north_money') == 500)\n"
        assert _r20_check(code) == []

    def test_non_unit_column_not_flagged(self):
        """非已知单位列（pe_ttm）不受 R20 约束。"""
        code = "import polars as pl\ndef f(lf):\n    return lf.filter(pl.col('pe_ttm') > 0)\n"
        assert _r20_check(code) == []

    def test_expression_other_side_not_flagged(self):
        """对侧为计算表达式（列运算）不报警（单位不可断言）。"""
        code = "import polars as pl\ndef f(lf):\n    return lf.filter(pl.col('amount') > pl.col('amount').mean())\n"
        assert _r20_check(code) == []

    def test_col_call_with_variable_arg_not_flagged(self):
        """pl.col(变量名)（列名非字面量）无法断言单位，不报警。"""
        code = "import polars as pl\ndef f(lf, col_name):\n    return lf.filter(pl.col(col_name) > 500)\n"
        assert _r20_check(code) == []

    def test_known_column_sets_cover_redline(self):
        """红线列集合与 redlines.yml R20 清单一致（防漂移快照）。"""
        assert {
            "amount",
            "circ_mv",
            "net_amount",
            "north_money",
            "total_mv",
            "vol",
        } == _KNOWN_UNIT_COLUMNS_HIGH | _KNOWN_UNIT_COLUMNS_LOW


class TestR20IntegrationOnCurrentCodebase:
    """R20 集成测试：报告模式机制验证（warning 输出 stderr、不阻断 exit code）。

    test_check_R20_runs_clean_on_codebase 为误报率 0 基线契约：当前 strategies/ 在
    窄规则下无报警（已修复的 DATA-01/02 换算点与健全性检查全部豁免）。
    """

    def test_check_R20_runs_clean_on_codebase(self):
        """当前 strategies/ 在窄规则下无命中（误报率 0 基线契约）。"""
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            errors = check_R20()
        assert errors == [], "R20 当前代码库应无命中:\n  " + "\n  ".join(errors)
        assert "R20" not in buf.getvalue()

    def test_check_R20_new_fingerprint_blocks(self, tmp_path, monkeypatch):
        """未登记在基线的命中必须阻断（新增即阻断），并给出可执行的修复提示。"""
        strategies_dir = tmp_path / "strategies"
        strategies_dir.mkdir()
        (strategies_dir / "bad_strategy.py").write_text(
            "import polars as pl\ndef f(lf):\n    return lf.filter(pl.col('north_money') > 500)\n",
            encoding="utf-8",
        )
        _write_test_baseline(tmp_path)
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            errors = check_redlines.check_R20()
        detail_errors = _added_errors(errors, "R20")
        assert len(detail_errors) == 1, errors
        assert "north_money" in detail_errors[0]
        assert any("新增 1 处未冻结命中" in err for err in errors), errors
        assert "[FROZEN]" not in buf.getvalue()

    def test_check_R20_frozen_entry_not_blocking(self, tmp_path, monkeypatch):
        """基线内命中以 [FROZEN] 输出且不阻断（存量误报不阻塞 PR）。"""
        strategies_dir = tmp_path / "strategies"
        strategies_dir.mkdir()
        (strategies_dir / "bad_strategy.py").write_text(
            "import polars as pl\ndef f(lf):\n    return lf.filter(pl.col('north_money') > 500)\n",
            encoding="utf-8",
        )
        _write_test_baseline(
            tmp_path,
            {
                "R20": [
                    _frozen_entry(
                        "R20",
                        "strategies/bad_strategy.py",
                        "unit_compare",
                        "列 'north_money' 与裸数值 500 比较（未显式单位换算）",
                    )
                ]
            },
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            errors = check_redlines.check_R20()
        assert errors == []
        out = buf.getvalue()
        assert "[FROZEN] R20" in out
        assert "north_money" in out

    def test_check_R20_vanished_entry_hints_prune(self, tmp_path, monkeypatch):
        """基线内命中已消失时提示可收缩（默认不阻断）。"""
        strategies_dir = tmp_path / "strategies"
        strategies_dir.mkdir()
        (strategies_dir / "ok_strategy.py").write_text("def f(lf):\n    return lf\n", encoding="utf-8")
        _write_test_baseline(
            tmp_path,
            {
                "R20": [
                    _frozen_entry("R20", "strategies/bad_strategy.py", "unit_compare", "列 'amount' 与裸数值 1 比较")
                ]
            },
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            errors = check_redlines.check_R20()
        assert errors == []
        assert "--prune-baseline" in buf.getvalue()

    def test_check_R20_missing_dir_returns_silently(self, tmp_path, monkeypatch):
        """strategies/ 目录不存在时返回空阻断列表（不抛错、无输出）。"""
        import check_redlines

        _write_test_baseline(tmp_path)
        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        assert check_redlines.check_R20() == []

    def test_check_R20_missing_baseline_fails_closed(self, tmp_path, monkeypatch):
        """基线缺失必须失败关闭（不得静默当作「全部放行」）。"""
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        with pytest.raises(RedlineBaselineError) as excinfo:
            check_redlines.check_R20()
        assert "不可读" in str(excinfo.value)


# ============================================================================
# R21 测试（H2：启用原型 MissingMaskingVisitor 的检出/误报边界；M5-1：存量冻结 + 新增阻断）
# ============================================================================


def _run_r21_on_files(
    tmp_path,
    monkeypatch,
    files: dict[str, str],
    *,
    entries: list[dict[str, object]] | None = None,
) -> tuple[list[str], str]:
    """在临时 ROOT 下写入文件并运行 check_R21，返回 (阻断错误, stderr 文本)。

    默认写入空基线（无冻结条目），即所有命中都按「新增」判定。
    """
    import check_redlines

    for rel, src in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src, encoding="utf-8")
    _write_test_baseline(tmp_path, {"R21": entries} if entries else None)
    monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        errors = check_redlines.check_R21()
    return errors, buf.getvalue()


class TestR21PureDetection:
    """R21 检出与误报抑制边界（判定逻辑复用原型 MissingMaskingVisitor）。"""

    def test_masking_assign_confidence_hit(self, tmp_path, monkeypatch):
        """confidence 填 50（Subscript 目标）应命中 R21（未冻结 → 阻断）。"""
        src = "def f(row):\n    row['confidence'] = 50\n"
        errors, out = _run_r21_on_files(tmp_path, monkeypatch, {"strategies/fake_ai.py": src})
        detail_errors = _added_errors(errors, "R21")
        assert len(detail_errors) == 1, errors
        assert "R21 缺失值伪装" not in out  # 新增走阻断错误，不再以 warning 形式放行
        assert "confidence" in detail_errors[0]

    def test_masking_assign_score_zero_hit(self, tmp_path, monkeypatch):
        """ai_score 填 0（Name 目标）应命中 R21。"""
        src = "def f():\n    ai_score = 0\n"
        errors, out = _run_r21_on_files(tmp_path, monkeypatch, {"services/fake_job.py": src})
        detail_errors = _added_errors(errors, "R21")
        assert len(detail_errors) == 1, (errors, out)
        assert "ai_score" in detail_errors[0]

    def test_masking_ternary_else_hit(self, tmp_path, monkeypatch):
        """三元表达式 else 分支填 0（缺失即 0 分）应命中 R21。"""
        src = "def f(res):\n    score = int(res['score']) if res else 0\n"
        errors, out = _run_r21_on_files(tmp_path, monkeypatch, {"strategies/fake_ai.py": src})
        detail_errors = _added_errors(errors, "R21")
        assert len(detail_errors) == 1, (errors, out)
        assert "score" in detail_errors[0]

    def test_masking_fillna_lowconf_hit(self, tmp_path, monkeypatch):
        """fillna(0) 应命中 R21 低置信档（须人工复核）。"""
        src = "def f(df):\n    return df['score'].fillna(0)\n"
        errors, out = _run_r21_on_files(tmp_path, monkeypatch, {"strategies/fake_ai.py": src})
        detail_errors = _added_errors(errors, "R21")
        assert len(detail_errors) == 1, (errors, out)
        assert "fillna" in detail_errors[0]

    def test_none_sentinel_not_flagged(self, tmp_path, monkeypatch):
        """缺失用 None 表示（正确姿势）不应命中。"""
        src = (
            "def f(row, res):\n"
            "    row['ai_score'] = None\n"
            "    row['confidence'] = None\n"
            "    score = res.get('score')\n"
            "    return score\n"
        )
        errors, out = _run_r21_on_files(tmp_path, monkeypatch, {"strategies/fake_ai.py": src})
        assert errors == [], (errors, out)

    def test_score_zero_comparison_not_flagged(self, tmp_path, monkeypatch):
        """合法的 score == 0 语义比较（模型明确否决）不是伪装赋值，不应命中。"""
        src = "def f(row):\n    if row['score'] == 0:\n        return 'rejected'\n    return 'analyzed'\n"
        errors, out = _run_r21_on_files(tmp_path, monkeypatch, {"strategies/fake_ai.py": src})
        assert errors == [], (errors, out)

    def test_non_sentinel_field_not_flagged(self, tmp_path, monkeypatch):
        """非业务语义字段（非 score/ai_score/confidence）填 0 不受 R21 约束。"""
        src = "def f(row):\n    row['retry_count'] = 0\n"
        errors, out = _run_r21_on_files(tmp_path, monkeypatch, {"services/fake_job.py": src})
        assert errors == [], (errors, out)


class TestR21IntegrationOnCurrentCodebase:
    """R21 集成测试：当前代码库基线、目录缺失与冻结语义。"""

    def test_check_R21_runs_clean_on_codebase(self):
        """当前 services/ 与 strategies/ 在 R21 判定下无命中（AI-01/AI-02 已修为 None 表示）。"""
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            errors = check_R21()
        assert errors == [], "R21 当前代码库应无命中:\n  " + "\n  ".join(errors)
        assert "R21 缺失值伪装" not in buf.getvalue()

    def test_check_R21_missing_dir_returns_silently(self, tmp_path, monkeypatch):
        """services/ 与 strategies/ 均不存在时返回空阻断列表（不抛错、无输出）。"""
        import check_redlines

        _write_test_baseline(tmp_path)
        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        assert check_redlines.check_R21() == []

    def test_check_R21_new_hit_blocks(self, tmp_path, monkeypatch):
        """未冻结的伪装赋值必须阻断（冻结存量不等于放行新增）。"""
        errors, _out = _run_r21_on_files(
            tmp_path,
            monkeypatch,
            {"strategies/fake_ai.py": "def f(row):\n    row['confidence'] = 50\n"},
        )
        assert any("新增 1 处未冻结命中" in err for err in errors), errors

    def test_check_R21_frozen_hit_not_blocking(self, tmp_path, monkeypatch):
        """已冻结的伪装赋值不阻断，但以 [FROZEN] 明示「存量仍须整改」。"""
        src = "def f(row):\n    row['confidence'] = 50\n"
        errors, out = _run_r21_on_files(
            tmp_path,
            monkeypatch,
            {"strategies/fake_ai.py": src},
            entries=[
                _frozen_entry(
                    "R21",
                    "strategies/fake_ai.py",
                    "masking_assign",
                    "字段 confidence 被填充常量 50 [AI-02]",
                )
            ],
        )
        assert errors == [], (errors, out)
        assert "[FROZEN] R21" in out
        assert "存量仍须按红线整改" in out

    def test_check_R21_repeated_shape_blocks(self, tmp_path, monkeypatch):
        """同文件同形态重复出现（计数增加）即算新增，仍须阻断。"""
        src = "def f(row):\n    row['confidence'] = 50\n    row['confidence'] = 50\n"
        errors, _out = _run_r21_on_files(
            tmp_path,
            monkeypatch,
            {"strategies/fake_ai.py": src},
            entries=[
                _frozen_entry(
                    "R21",
                    "strategies/fake_ai.py",
                    "masking_assign",
                    "字段 confidence 被填充常量 50 [AI-02]",
                )
            ],
        )
        detail_errors = _added_errors(errors, "R21")
        assert len(detail_errors) == 1, errors


class TestR22:
    """R22 纯函数测试：set_app_state 写水位前缀 key 的单调检测与豁免边界。

    覆盖窄判定：set_app_state（非 max）写白名单前缀 → 报错；set_app_state_max 合法；
    非水位 key / 动态 key / 非常量 f-string 插值 → 豁免（保持人工评审）。
    """

    R22_PREFIXES = ["sync_attempted_upto"]

    def _check(self, code: str, path: Path) -> list[str]:
        tree = ast.parse(code)
        return _check_R22_in_tree(tree, path, list(self.R22_PREFIXES))

    def test_set_app_state_with_watermark_prefix_flagged(self, tmp_path):
        """set_app_state 写水位前缀 key（positional）应报 R22。"""
        code = "set_app_state('quotes', 'sync_attempted_upto:daily_quotes')\n"
        errors = self._check(code, tmp_path / "m.py")
        assert len(errors) == 1
        assert "R22" in errors[0]
        assert "set_app_state_max" in errors[0]

    def test_set_app_state_with_keyword_key_flagged(self, tmp_path):
        """set_app_state 以 keyword key= 写水位前缀同样报 R22。"""
        code = "set_app_state(state='quotes', key='sync_attempted_upto:fin')\n"
        errors = self._check(code, tmp_path / "m.py")
        assert len(errors) == 1
        assert "R22" in errors[0]

    def test_set_app_state_max_with_watermark_prefix_allowed(self, tmp_path):
        """set_app_state_max 写水位前缀为单调写入，应豁免。"""
        code = "set_app_state_max('quotes', 'sync_attempted_upto:daily_quotes')\n"
        assert self._check(code, tmp_path / "m.py") == []

    def test_set_app_state_with_non_watermark_key_allowed(self, tmp_path):
        """set_app_state 写非水位前缀 key 不受 R22 约束。"""
        code = "set_app_state('schema', 'db_version')\n"
        assert self._check(code, tmp_path / "m.py") == []

    def test_dynamic_key_skipped(self, tmp_path):
        """set_app_state 写变量 key 无法静态判定，豁免（人工评审兜底）。"""
        code = "set_app_state('quotes', key)\n"
        assert self._check(code, tmp_path / "m.py") == []

    def test_fstring_key_skipped(self, tmp_path):
        """f-string key（含插值片段，即使前置常量前缀）无法静态判定，豁免（人工评审兜底）。"""
        code = "set_app_state('quotes', f'{PREFIX}:daily_quotes')\n"
        assert self._check(code, tmp_path / "m.py") == []

    def test_fstring_key_with_interpolated_nonconst_part_skipped(self, tmp_path):
        """f-string 含动态插值片段（f'{PREFIX}:{table}'）同样豁免。"""
        code = "set_app_state('quotes', f'{PREFIX}:{table}')\n"
        assert self._check(code, tmp_path / "m.py") == []

    def test_func_name_not_set_app_state_ignored(self, tmp_path):
        """函数名非 set_app_state（如 set_app_state_max / 其他调用）不误报。"""
        code = "persist_state('quotes', 'sync_attempted_upto:daily_quotes')\n"
        assert self._check(code, tmp_path / "m.py") == []

    def test_empty_prefixes_returns_empty(self, tmp_path):
        """prefixes 为空时不做判定（不产生误报、丢失守护）。"""
        tree = ast.parse("set_app_state('quotes', 'sync_attempted_upto:daily_quotes')\n")
        assert _check_R22_in_tree(tree, tmp_path / "m.py", []) == []

    def test_prefixed_attr_func_flagged(self, tmp_path):
        """属性形态调用（obj.set_app_state）同样匹配函数名。"""
        code = "cache.set_app_state('quotes', 'sync_attempted_upto:daily_quotes')\n"
        errors = self._check(code, tmp_path / "m.py")
        assert len(errors) == 1
        assert "R22" in errors[0]


class TestR22ExtractPrefixedKey:
    """R22 白名单前缀提取：从 constants.py 元组字面量（含 AnnAssign 带注解形态）解析。"""

    def test_extract_prefixes_from_constants(self, tmp_path):
        """从带类型注解的元组常量（AnnAssign）提取前缀。"""
        constants_py = tmp_path / "constants.py"
        constants_py.write_text(
            'WATERMARK_KEY_PREFIXES: tuple[str, ...] = (\n    "sync_attempted_upto",\n    "next_watermark",\n)\n',
            encoding="utf-8",
        )
        prefixes = _extract_watermark_key_prefixes(constants_py)
        assert "sync_attempted_upto" in prefixes
        assert "next_watermark" in prefixes

    def test_extract_prefixes_from_plain_assign(self, tmp_path):
        """普通赋值（Assign，无类型注解）同样解析。"""
        constants_py = tmp_path / "constants.py"
        constants_py.write_text(
            'WATERMARK_KEY_PREFIXES = ("sync_attempted_upto",)\n',
            encoding="utf-8",
        )
        assert _extract_watermark_key_prefixes(constants_py) == ["sync_attempted_upto"]

    def test_extract_prefixes_from_missing_constants_raises(self, tmp_path):
        """constants 文件不存在时抛 ScanInputError（失败关闭，而非静默返回空清单）。"""
        with pytest.raises(ScanInputError) as excinfo:
            _extract_watermark_key_prefixes(tmp_path / "nope.py")
        assert "nope.py" in str(excinfo.value)
        assert "FileNotFoundError" in str(excinfo.value)


class TestR22IntegrationOnCurrentCodebase:
    """R22 集成测试：当前代码库不应有任何 set_app_state 写白名单前缀 key 的调用。"""

    def test_check_R22_runs_clean_on_codebase(self):
        """全库扫描（排除 ui/app/tests 后）R22 无报警（合规基线契约）。"""
        assert check_R22() == []


# ============================================================================
# R24 时点正确性纯函数测试（AI 文档操作系统检视 H1）
# ============================================================================


def _r24_check(code: str) -> list[str]:
    """对代码片段执行 R24 报告模式纯函数检查（fake 路径挂在 strategies/ 下）。"""
    tree = ast.parse(code)
    fake_path = ROOT / "strategies" / "fake_module.py"
    return _check_R24_in_tree(tree, fake_path)


class TestR24PureFunction:
    """R24 报告模式纯函数测试：验证「当前快照」维度表/ORM 类/派生列键的检测与豁免边界。

    覆盖窄规则（第一阶段）：无生效日期维度表（sw_industry_member 等）、ORM 类、
    派生列键（industry_sw_l2 / sw_industry）字符串字面量命中；无关字符串不误报。
    """

    def test_snapshot_table_literal_warns(self):
        """字符串字面量引用无生效日期快照表（sw_industry_member）应报警。"""
        code = "def f():\n    return query('sw_industry_member')\n"
        warnings = _r24_check(code)
        assert len(warnings) == 1
        assert "R24" in warnings[0]
        assert "sw_industry_member" in warnings[0]

    def test_snapshot_class_name_warns(self):
        """引用快照维度 ORM 类名（SwIndustryMember）应报警。"""
        code = "def f():\n    rows = await dao.fetch_all(SwIndustryMember)\n    return rows\n"
        warnings = _r24_check(code)
        assert len(warnings) == 1
        assert "R24" in warnings[0]
        assert "SwIndustryMember" in warnings[0]

    def test_snapshot_field_literal_warns(self):
        """引用当前快照行业维度列键（industry_sw_l2 / sw_industry）应报警。"""
        code = "def f(df):\n    return df.groupby('industry_sw_l2')\n"
        warnings = _r24_check(code)
        assert len(warnings) == 1
        assert "industry_sw_l2" in warnings[0]

    def test_sw_industry_context_key_warns(self):
        """AI 上下文字典键 'sw_industry'（快照表派生）应报警（提示确认取数时点）。"""
        code = "def f(prefetched):\n    name = prefetched[ts_code]['sw_industry']\n    return name\n"
        warnings = _r24_check(code)
        assert len(warnings) == 1
        assert "sw_industry" in warnings[0]

    def test_unrelated_string_not_flagged(self):
        """无关字符串（industry 常规列名/普通文案）不应误报。"""
        code = (
            "def f():\n"
            "    industry = row.get('industry', '')\n"
            "    msg = 'sw_industry_member table is a global snapshot'\n"
            "    return industry, msg\n"
        )
        assert _r24_check(code) == []

    def test_unrelated_class_name_not_flagged(self):
        """无关类名（IndexWeight 带日期主键，非快照维度）不应误报。"""
        code = "def f():\n    return IndexWeight\n"
        assert _r24_check(code) == []

    def test_known_snapshot_sets_cover_redline(self):
        """快照表/类/字段清单与红线语义一致（防漂移快照）。"""
        assert "sw_industry_member" in _R24_SNAPSHOT_TABLES
        assert "SwIndustryMember" in _R24_SNAPSHOT_CLASSES
        assert "industry_sw_l2" in _R24_SNAPSHOT_FIELDS
        assert "sw_industry" in _R24_SNAPSHOT_FIELDS


def _run_r24_on_source(tmp_path, monkeypatch, source: str) -> list[str]:
    """在临时 ROOT 的 strategies/ 下写入单文件并运行 check_R24（空基线）。"""
    import check_redlines

    strategies_dir = tmp_path / "strategies"
    strategies_dir.mkdir(exist_ok=True)
    (strategies_dir / "sample.py").write_text(source, encoding="utf-8")
    _write_test_baseline(tmp_path)
    monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
    return check_redlines.check_R24()


class TestR24NoqaExemption:
    """R24 行内豁免：reason 必填——覆盖整改点真实形态（industry_sw_l2 列 / sw_industry 键）。

    两个形态分别在 `strategies/oversold_strategy.py`（3 处）与
    `strategies/ai_context/auxiliary.py`（2 处）以 as-of 证据豁免，本类守护该豁免协议：
    带 reason 即放行、缺 reason 反判违规（不得以空理由静默清空 R24）。
    """

    _OVERSOLD_GROUPBY = "def f(df):\n    return df.groupby('industry_sw_l2', dropna=False)"
    _AUX_CONTEXT_KEY = "def f(prefetched, ts_code):\n    return prefetched[ts_code]['sw_industry']"

    @pytest.mark.parametrize("source", [_OVERSOLD_GROUPBY, _AUX_CONTEXT_KEY])
    def test_noqa_with_reason_exempts(self, tmp_path, monkeypatch, source):
        src = source + "  # noqa: R24 由 screener_dao LATERAL join 按 in_date/out_date as-of 生成\n"
        assert _run_r24_on_source(tmp_path, monkeypatch, src) == []

    @pytest.mark.parametrize("source", [_OVERSOLD_GROUPBY, _AUX_CONTEXT_KEY])
    def test_missing_reason_is_violation(self, tmp_path, monkeypatch, source):
        src = source + "  # noqa: R24\n"
        errors = _run_r24_on_source(tmp_path, monkeypatch, src)
        assert any("缺少 reason" in err for err in errors), errors


class TestR24IntegrationOnCurrentCodebase:
    """R24 集成测试：存量命中已整改——基线收缩为空，且后续新增命中照常阻断。

    5 处存量（`oversold_strategy.py` 的 `industry_sw_l2` ×3、`ai_context/auxiliary.py` 的
    `sw_industry` ×2）经 as-of 证据确认（screener_dao 的 LATERAL join +
    `SwIndustryMemberDao.get_sw_l2_mapping` 的 in_date/out_date 过滤）后行内豁免，
    基线由 `--prune-baseline` 收缩至 0 条；断言改为失败关闭，任何回归都会再次出现
    `[FROZEN]` 或未冻结命中而使用例失败。
    """

    def test_check_R24_no_outstanding_hits(self, full_repo_main):
        """当前 strategies/ 无 R24 命中：main() 返回 0、无 [FROZEN] R24、基线 R24 条目为空。"""
        exit_code, stderr = full_repo_main
        assert exit_code == 0, "R24 无存量命中时 main() 必须返回 0"
        assert "[FROZEN] R24" not in stderr, (
            "R24 存量已于 as-of 证据确认后行内豁免并收缩基线，出现 [FROZEN] R24 说明存在未登记命中"
        )
        document = json.loads((ROOT / "redlines-baseline.json").read_text(encoding="utf-8"))
        assert document["rules"]["R24"]["count"] == 0
        assert document["rules"]["R24"]["entries"] == []

    def test_check_R24_current_tree_has_no_hits(self):
        """直接调用 check_R24 亦无未豁免命中（忽略基线也不应存在命中）。"""
        assert check_R24() == []

    def test_check_R24_new_hit_blocks(self, tmp_path, monkeypatch):
        """基线外的「当前快照」引用必须阻断（新增前视偏差从第一个 PR 起被拦）。"""
        strategies_dir = tmp_path / "strategies"
        strategies_dir.mkdir()
        (strategies_dir / "new_strategy.py").write_text(
            "def f(df):\n    return df.groupby('industry_sw_l2')\n", encoding="utf-8"
        )
        _write_test_baseline(tmp_path)
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R24()
        detail_errors = _added_errors(errors, "R24")
        assert len(detail_errors) == 1, errors
        assert "industry_sw_l2" in detail_errors[0]

    def test_check_R24_missing_dir_returns_silently(self, tmp_path, monkeypatch):
        """strategies/ 目录不存在时返回空阻断列表（不抛错、无输出）。"""
        import check_redlines

        _write_test_baseline(tmp_path)
        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        assert check_redlines.check_R24() == []


# ============================================================================
# 存量基线（redlines-baseline.json）：行内豁免、schema 失败关闭、写入与收缩
# ============================================================================


def _run_r20_on_source(tmp_path, monkeypatch, source: str) -> list[str]:
    """在临时 ROOT 的 strategies/ 下写入单文件并运行 check_R20（空基线）。"""
    import check_redlines

    strategies_dir = tmp_path / "strategies"
    strategies_dir.mkdir(exist_ok=True)
    (strategies_dir / "sample.py").write_text(source, encoding="utf-8")
    _write_test_baseline(tmp_path)
    monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
    return check_redlines.check_R20()


class TestNoqaExemption:
    """`# noqa: <规则> <reason>`：reason 必填、同行/上一行容忍、字符串与注释掉的写法不得绕过。"""

    _SOURCE = "import polars as pl\ndef f(lf):\n    return lf.filter(pl.col('north_money') > 500)"

    def test_trailing_noqa_with_reason_exempts(self, tmp_path, monkeypatch):
        src = self._SOURCE + "  # noqa: R20 阈值与列单位同源，已按百万口径核对\n"
        assert _run_r20_on_source(tmp_path, monkeypatch, src) == []

    def test_previous_standalone_comment_exempts(self, tmp_path, monkeypatch):
        src = self._SOURCE.replace(
            "    return lf.filter(",
            "    # noqa: R20 阈值与列单位同源，已按百万口径核对\n    return lf.filter(",
        )
        assert _run_r20_on_source(tmp_path, monkeypatch, src) == []

    def test_missing_reason_is_violation(self, tmp_path, monkeypatch):
        src = self._SOURCE + "  # noqa: R20\n"
        errors = _run_r20_on_source(tmp_path, monkeypatch, src)
        assert any("缺少 reason" in err for err in errors), errors

    def test_previous_trailing_comment_does_not_exempt(self, tmp_path, monkeypatch):
        """上一行是代码行尾注释时，不构成本行豁免依据。"""
        src = (
            "import polars as pl\n"
            "def f(lf):\n"
            "    keep = True  # noqa: R20 理由写在上一行行尾\n"
            "    return lf.filter(pl.col('north_money') > 500)\n"
        )
        assert _added_errors(_run_r20_on_source(tmp_path, monkeypatch, src), "R20")

    def test_noqa_inside_string_does_not_exempt(self, tmp_path, monkeypatch):
        src = self._SOURCE.replace(
            "> 500)",
            "> 500, note='# noqa: R20 字符串里的假豁免')",
        )
        assert _added_errors(_run_r20_on_source(tmp_path, monkeypatch, src), "R20")

    def test_commented_out_noqa_does_not_exempt(self, tmp_path, monkeypatch):
        src = self._SOURCE + "  # # noqa: R20 被注释掉的豁免\n"
        assert _added_errors(_run_r20_on_source(tmp_path, monkeypatch, src), "R20")

    def test_noqa_for_other_rule_does_not_exempt(self, tmp_path, monkeypatch):
        src = self._SOURCE + "  # noqa: R21 只豁免 R21\n"
        assert _added_errors(_run_r20_on_source(tmp_path, monkeypatch, src), "R20")


class TestBaselineSchemaFailClosed:
    """基线缺失/损坏/schema 不合规必须失败关闭（不得静默放行或全量阻断）。"""

    def _payload(self, **overrides: object) -> dict[str, typing.Any]:
        document: dict[str, typing.Any] = {
            "schema_version": 2,
            "baseline_commit": "0" * 40,
            "description": "test",
            "updated_at": "2026-12-14T00:00:00Z",
            "rules": {rule: {"count": 0, "entries": []} for rule in _BASELINE_RULES},
            "history": [],
        }
        document.update(overrides)
        return document

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(RedlineBaselineError) as excinfo:
            load_baseline(tmp_path / "redlines-baseline.json")
        assert "存量基线不可读" in str(excinfo.value)

    def test_broken_json_raises(self, tmp_path):
        path = tmp_path / "redlines-baseline.json"
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(RedlineBaselineError) as excinfo:
            load_baseline(path)
        assert "不是合法 JSON" in str(excinfo.value)

    def test_wrong_schema_version_raises(self, tmp_path):
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(self._payload(schema_version=3))
        assert "schema_version" in str(excinfo.value)

    def test_unknown_rule_block_raises(self):
        document = self._payload()
        document["rules"]["R25"] = {"count": 0, "entries": []}
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(document)
        assert "未登记规则" in str(excinfo.value)

    def test_missing_rule_block_raises(self):
        document = self._payload()
        del document["rules"]["R21"]
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(document)
        assert "缺失规则块" in str(excinfo.value)

    def test_absolute_path_raises(self):
        document = self._payload()
        document["rules"]["R20"] = {
            "count": 1,
            "entries": [_frozen_entry("R20", "strategies/a.py", "unit_compare", "d")],
        }
        document["rules"]["R20"]["entries"][0]["path"] = "C:/abs/a.py"
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(document)
        assert "相对 POSIX 路径" in str(excinfo.value)

    def test_backslash_path_raises(self):
        document = self._payload()
        document["rules"]["R20"] = {
            "count": 1,
            "entries": [_frozen_entry("R20", "strategies/a.py", "unit_compare", "d")],
        }
        document["rules"]["R20"]["entries"][0]["path"] = "strategies\\a.py"
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(document)
        assert "反斜杠" in str(excinfo.value)

    def test_duplicate_fingerprint_raises(self):
        entry = _frozen_entry("R20", "strategies/a.py", "unit_compare", "d")
        document = self._payload()
        document["rules"]["R20"] = {"count": 2, "entries": [entry, dict(entry)]}
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(document)
        assert "指纹重复" in str(excinfo.value)

    def test_count_mismatch_raises(self):
        document = self._payload()
        document["rules"]["R20"] = {
            "count": 5,
            "entries": [_frozen_entry("R20", "strategies/a.py", "unit_compare", "d")],
        }
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(document)
        assert "count" in str(excinfo.value)

    def test_grow_history_without_reason_raises(self):
        document = self._payload(history=[{"kind": "grow", "at": "2026-12-14T00:00:00Z"}])
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(document)
        assert "reason" in str(excinfo.value)

    def test_main_gate_returns_2_when_baseline_missing(self, tmp_path, monkeypatch):
        """门禁模式下基线缺失 → exit 2（fail-closed，且不输出 PASS）。"""
        import check_redlines as module

        data_dir = tmp_path / "data"
        (data_dir / "persistence").mkdir(parents=True)
        (data_dir / "persistence" / "models.py").write_text("", encoding="utf-8")
        (data_dir / "data_dictionary.py").write_text("TABLE_DEFINITIONS = {}\n", encoding="utf-8")
        (data_dir / "cache").mkdir()
        (data_dir / "cache" / "cache_manager.py").write_text("", encoding="utf-8")
        (data_dir / "constants.py").write_text("WATERMARK_KEY_PREFIXES = ('sync_attempted_upto',)\n", encoding="utf-8")

        monkeypatch.setattr(module, "ROOT", tmp_path)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            assert module.main() == 2
        assert "存量基线" in err.getvalue()
        assert "[PASS]" not in out.getvalue()


class TestBaselineWriteAndPrune:
    """写入 / 收缩入口：默认只允许收缩，扩增须 --allow-growth --reason。"""

    def _repo_with_hit(self, tmp_path: Path) -> Path:
        strategies_dir = tmp_path / "strategies"
        strategies_dir.mkdir()
        (strategies_dir / "bad_strategy.py").write_text(
            "import polars as pl\ndef f(lf):\n    return lf.filter(pl.col('north_money') > 500)\n",
            encoding="utf-8",
        )
        return tmp_path / "redlines-baseline.json"

    def test_write_baseline_bootstraps(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = self._repo_with_hit(tmp_path)
        monkeypatch.setattr(module, "ROOT", tmp_path)
        assert module.main(["--write-baseline", "--baseline", str(target), "--now", "2026-12-14T00:00:00Z"]) == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert document["rules"]["R20"]["count"] == 1
        assert document["history"][-1]["kind"] == "bootstrap"
        # 无 --expected-sha（分支/本地写入）不得把 HEAD 固化为锚：squash 合并后它必然不是 main 祖先
        assert document["baseline_commit"] == "0" * 40

    def test_write_baseline_refuses_growth(self, tmp_path, monkeypatch):
        """已存在基线且出现新命中时拒绝写入（防止把新增违规洗白为存量）。"""
        import check_redlines as module

        target = self._repo_with_hit(tmp_path)
        _write_test_baseline(tmp_path)
        before = target.read_text(encoding="utf-8")
        monkeypatch.setattr(module, "ROOT", tmp_path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert module.main(["--write-baseline", "--baseline", str(target)]) == 1
        assert "扩增项" in err.getvalue()
        assert target.read_text(encoding="utf-8") == before

    def test_write_baseline_allows_growth_with_reason(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = self._repo_with_hit(tmp_path)
        _write_test_baseline(tmp_path)
        monkeypatch.setattr(module, "ROOT", tmp_path)
        code = module.main(
            ["--write-baseline", "--allow-growth", "--reason", "人工确认的合法例外", "--baseline", str(target)]
        )
        assert code == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert document["history"][-1]["kind"] == "grow"
        assert document["history"][-1]["reason"] == "人工确认的合法例外"
        assert document["rules"]["R20"]["count"] == 1

    def test_prune_baseline_drops_vanished_entries(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = self._repo_with_hit(tmp_path)
        _write_test_baseline(
            tmp_path,
            {
                "R24": [
                    _frozen_entry("R24", "strategies/gone.py", "snapshot_field", "引用当前快照行业维度 'sw_industry'")
                ]
            },
        )
        monkeypatch.setattr(module, "ROOT", tmp_path)
        assert module.main(["--prune-baseline", "--baseline", str(target)]) == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert document["rules"]["R24"]["count"] == 0
        assert document["rules"]["R20"]["count"] == 0  # 新增命中不因收缩被写入
        assert document["history"][-1]["kind"] == "shrink"

    def test_prune_baseline_requires_existing_file(self, tmp_path, monkeypatch):
        import check_redlines as module

        monkeypatch.setattr(module, "ROOT", tmp_path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert module.main(["--prune-baseline", "--baseline", str(tmp_path / "redlines-baseline.json")]) == 1
        assert "--prune-baseline 需要已存在的基线文件" in err.getvalue()

    def test_allow_growth_requires_write_mode(self, tmp_path, monkeypatch):
        import check_redlines as module

        monkeypatch.setattr(module, "ROOT", tmp_path)
        assert module.main(["--allow-growth"]) == 2


class TestRenameMapTrustAnchor:
    """squash 合并后 base 侧锚点陈旧：只告警不阻断，改名基准恒取 ``RATCHET_GIT_BASE``。

    回归背景：v2 基线锚点写入「写基线的分支 HEAD」，squash 合并后它永远不是 main 祖先；
    旧实现从 base 侧读到该锚点即 fail-closed，导致所有 PR（含修复 PR）被永久死锁。
    """

    def _git(self, repo: Path, *args: str) -> str:
        result = subprocess.run(
            [
                "git",
                "-c",
                "user.name=ratchet-test",
                "-c",
                "user.email=ratchet-test@example.com",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return result.stdout.strip()

    def test_stale_anchor_warns_and_keeps_rename_inheritance(self, tmp_path, monkeypatch, capsys):
        import check_redlines as module

        repo = tmp_path / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q")
        default_branch = self._git(repo, "symbolic-ref", "--short", "HEAD")
        (repo / "core").mkdir()
        (repo / "core" / "a.py").write_text("print('a')\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "init")
        # 侧分支提交：模拟 squash 合并前的功能分支 commit，永远不进入 main 祖先链
        self._git(repo, "checkout", "-q", "-b", "side")
        (repo / "side.txt").write_text("side\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "side")
        stale_anchor = self._git(repo, "rev-parse", "HEAD")
        self._git(repo, "checkout", "-q", default_branch)
        baseline = {"schema_version": module.BASELINE_SCHEMA_VERSION, "baseline_commit": stale_anchor}
        (repo / "redlines-baseline.json").write_text(json.dumps(baseline), encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "baseline")
        base_rev = self._git(repo, "rev-parse", "HEAD")
        self._git(repo, "mv", "core/a.py", "core/b.py")
        self._git(repo, "commit", "-q", "-m", "rename")

        monkeypatch.setattr(module.ratchet_common, "ROOT", repo)
        monkeypatch.setenv("RATCHET_GIT_BASE", base_rev)
        assert module._load_rename_map() == {"core/a.py": "core/b.py"}
        assert "不是 HEAD 祖先" in capsys.readouterr().err

    def test_ancestor_anchor_spans_unwritten_rename_window(self, tmp_path, monkeypatch, capsys):
        """P2-2：基准版本的 ``baseline_commit`` 是 HEAD 祖先时作为改名锚。

        跨 PR 未写回窗口：PR-A 的 ``git mv`` 已合入主干、自动写回 PR 尚未合并，于是 PR-B 的
        ``RATCHET_GIT_BASE``（merge-base）已在改名之后，只按它会得到空映射而丢失改名继承。
        """
        import check_redlines as module

        repo = tmp_path / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q")
        (repo / "core").mkdir()
        (repo / "core" / "a.py").write_text("print('a')\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "init")
        anchor = self._git(repo, "rev-parse", "HEAD")
        baseline = {"schema_version": module.BASELINE_SCHEMA_VERSION, "baseline_commit": anchor}
        (repo / "redlines-baseline.json").write_text(json.dumps(baseline), encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "baseline")
        self._git(repo, "mv", "core/a.py", "core/b.py")
        self._git(repo, "commit", "-q", "-m", "rename")

        monkeypatch.setattr(module.ratchet_common, "ROOT", repo)
        merge_base = self._git(repo, "rev-parse", "HEAD")
        monkeypatch.setenv("RATCHET_GIT_BASE", merge_base)
        assert module.ratchet_common.detect_git_renames(merge_base) == {}, "基准 rev 已在改名之后"
        assert module._load_rename_map() == {"core/a.py": "core/b.py"}
        assert "不是 HEAD 祖先" not in capsys.readouterr().err


class TestRenameMapNonGitSnapshot:
    """P1-6：非 Git 解压快照 + 基线含真实 ``baseline_commit`` → 返回 {} 而非崩溃。

    回归背景：``baseline_commit`` 非全 0 时旧实现锚点非空、跳过 ``rev-parse HEAD`` 的降级
    分支，随后 ``git diff`` 在非 Git 目录崩溃（message 含 ``unknown option 'cached'``，
    脚本 exit 2），违背 ``_resolve_head_sha``「非 Git 快照改名映射自动跳过」的既有契约。
    """

    def _git(self, repo: Path, *args: str) -> str:
        result = subprocess.run(
            [
                "git",
                "-c",
                "user.name=ratchet-test",
                "-c",
                "user.email=ratchet-test@example.com",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return result.stdout.strip()

    def test_non_git_snapshot_returns_empty_map(self, tmp_path, monkeypatch):
        import check_redlines as module

        snapshot = tmp_path / "snapshot"
        snapshot.mkdir()
        monkeypatch.delenv("RATCHET_GIT_BASE", raising=False)
        monkeypatch.setattr(module.ratchet_common, "ROOT", snapshot)
        document = {"schema_version": module.BASELINE_SCHEMA_VERSION, "baseline_commit": "a" * 40}
        # 基线自带真实锚点 / 未传锚点两种入口都不得抛 RedlineBaselineError
        assert module._load_rename_map(document) == {}
        assert module._load_rename_map() == {}

    def test_local_anchor_still_inherits_rename(self, tmp_path, monkeypatch):
        """Git 仓库内正常场景不变：本地锚点（未注入 ``RATCHET_GIT_BASE``）仍产出改名映射。"""
        import check_redlines as module

        repo = tmp_path / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q")
        (repo / "core").mkdir()
        (repo / "core" / "a.py").write_text("print('a')\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "init")
        anchor = self._git(repo, "rev-parse", "HEAD")
        self._git(repo, "mv", "core/a.py", "core/b.py")
        self._git(repo, "commit", "-q", "-m", "rename")

        monkeypatch.delenv("RATCHET_GIT_BASE", raising=False)
        monkeypatch.setattr(module.ratchet_common, "ROOT", repo)
        document = {"schema_version": module.BASELINE_SCHEMA_VERSION, "baseline_commit": anchor}
        assert module._load_rename_map(document) == {"core/a.py": "core/b.py"}


class TestR4SqlFreeze:
    """R4_sql：f-string / 拼接 SQL 的存量冻结与新增阻断（v2 基线，替代纯 WARNING）。"""

    _FSTRING = 'async def f():\n    sql = f"SELECT DISTINCT ON (ts_code) {cols}"\n'
    _FSTRING_DETAIL = repr("SELECT DISTINCT ON (ts_code) ")
    _CONCAT = 'async def f():\n    sql = "INSERT INTO t (" + cols + ")"\n'
    _CONCAT_DETAIL = repr("INSERT INTO t (")

    def _run(self, tmp_path, monkeypatch, source: str, entries: dict[str, list[dict[str, object]]] | None = None):
        import check_redlines as module

        data_dir = tmp_path / "data"
        data_dir.mkdir(exist_ok=True)
        (data_dir / "dao_sample.py").write_text(source, encoding="utf-8")
        _write_test_baseline(tmp_path, entries)
        monkeypatch.setattr(module, "ROOT", tmp_path)
        return module.check_R4_fstring_sql()

    def test_new_fstring_hit_blocks(self, tmp_path, monkeypatch):
        errors = self._run(tmp_path, monkeypatch, self._FSTRING)
        assert _added_errors(errors, "R4_sql"), errors
        assert any("f-string" in err for err in errors)

    def test_frozen_fstring_hit_passes(self, tmp_path, monkeypatch):
        entries = {"R4_sql": [_frozen_entry("R4_sql", "data/dao_sample.py", "fstring", self._FSTRING_DETAIL)]}
        assert self._run(tmp_path, monkeypatch, self._FSTRING, entries) == []

    def test_frozen_count_growth_blocks(self, tmp_path, monkeypatch):
        """同文件同形态出现两次 → 计数增加即视为新增（冻结的是存在性而非放行）。"""
        entries = {"R4_sql": [_frozen_entry("R4_sql", "data/dao_sample.py", "fstring", self._FSTRING_DETAIL)]}
        doubled = self._FSTRING + '    sql2 = f"SELECT DISTINCT ON (ts_code) {cols2}"\n'
        assert _added_errors(self._run(tmp_path, monkeypatch, doubled, entries), "R4_sql")

    def test_new_concat_hit_blocks(self, tmp_path, monkeypatch):
        errors = self._run(tmp_path, monkeypatch, self._CONCAT)
        assert _added_errors(errors, "R4_sql"), errors
        assert any("INSERT INTO t (" in err for err in errors)

    def test_noqa_with_reason_exempts(self, tmp_path, monkeypatch):
        source = 'async def f():\n    sql = f"SELECT {cols} FROM t"  # noqa: R4 合法 SQL 模板，列名来自 ORM 元数据\n'
        assert self._run(tmp_path, monkeypatch, source) == []

    def test_noqa_without_reason_blocks(self, tmp_path, monkeypatch):
        source = 'async def f():\n    sql = f"SELECT {cols} FROM t"  # noqa: R4\n'
        errors = self._run(tmp_path, monkeypatch, source)
        assert any("缺少 reason" in err for err in errors), errors


class TestBaselineSchemaV2:
    """v1 → v2 迁移：baseline_commit 与 bootstrap_rule 历史的 schema 约束。"""

    def _v2(self, **overrides: object) -> dict[str, typing.Any]:
        document: dict[str, typing.Any] = {
            "schema_version": 2,
            "baseline_commit": "a" * 40,
            "description": "test",
            "updated_at": "2026-12-14T00:00:00Z",
            "rules": {rule: {"count": 0, "entries": []} for rule in _BASELINE_RULES},
            "history": [],
        }
        document.update(overrides)
        return document

    def test_v1_accepted_only_with_allow_v1(self):
        legacy = {
            "schema_version": 1,
            "description": "legacy",
            "updated_at": "2026-12-14T00:00:00Z",
            "rules": {rule: {"count": 0, "entries": []} for rule in ("R20", "R21", "R24")},
            "history": [],
        }
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(legacy)
        assert "schema_version" in str(excinfo.value)
        validate_baseline(legacy, allow_v1=True)

    def test_v2_requires_baseline_commit(self):
        document = self._v2()
        del document["baseline_commit"]
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(document)
        assert "baseline_commit" in str(excinfo.value)

    def test_v2_rejects_short_commit(self):
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(self._v2(baseline_commit="abc123"))
        assert "baseline_commit" in str(excinfo.value)

    def test_bootstrap_rule_requires_registered_rule(self):
        history = [{"kind": "bootstrap_rule", "rule": "R99", "at": "2026-12-14T00:00:00Z", "reason": "x"}]
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(self._v2(history=history))
        assert "bootstrap_rule" in str(excinfo.value)

    def test_bootstrap_rule_requires_reason(self):
        history = [{"kind": "bootstrap_rule", "rule": "R4_sql", "at": "2026-12-14T00:00:00Z"}]
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(self._v2(history=history))
        assert "reason" in str(excinfo.value)

    def test_bootstrap_rule_valid(self):
        history = [{"kind": "bootstrap_rule", "rule": "R4_sql", "at": "2026-12-14T00:00:00Z", "reason": "首次纳管"}]
        validate_baseline(self._v2(history=history))


class TestGuardMonotonicity:
    """``--guard``：跨版本只减不增 + 首次纳管 bootstrap_rule + 改名继承。"""

    def _doc(self, entries_by_rule: dict[str, list[dict[str, object]]], history: list | None = None) -> dict:
        rules = {}
        for rule in _BASELINE_RULES:
            entries = entries_by_rule.get(rule, [])
            rules[rule] = {"count": sum(int(str(e["count"])) for e in entries), "entries": entries}
        return {
            "schema_version": 2,
            "baseline_commit": "a" * 40,
            "description": "test",
            "updated_at": "2026-12-14T00:00:00Z",
            "rules": rules,
            "history": history or [],
        }

    def test_shrink_allowed(self):
        import check_redlines as module

        entry = _frozen_entry("R4_sql", "data/a.py", "fstring", "'SELECT '")
        base = self._doc({"R4_sql": [entry]})
        head = self._doc({})
        assert module._guard_violations(head, base) == []

    def test_growth_without_history_blocks(self):
        import check_redlines as module

        entry = _frozen_entry("R4_sql", "data/a.py", "fstring", "'SELECT '")
        base = self._doc({})
        head = self._doc({"R4_sql": [entry]})
        violations = module._guard_violations(head, base)
        assert any("新增" in item for item in violations), violations

    def test_growth_with_new_grow_history_allowed(self):
        import check_redlines as module

        entry = _frozen_entry("R4_sql", "data/a.py", "fstring", "'SELECT '")
        base = self._doc({})
        grow = [
            {
                "kind": "grow",
                "rule": "R4_sql",
                "at": "2026-12-15T00:00:00Z",
                "reason": "CODEOWNERS 批准的合法例外",
            }
        ]
        head = self._doc({"R4_sql": [entry]}, history=grow)
        assert module._guard_violations(head, base) == []

    def test_grow_history_for_other_rule_does_not_unlock(self):
        """grow 留痕必须按规则绑定：为 R4_sql 扩增不能靠 R20 的 grow 条目放行。"""
        import check_redlines as module

        entry = _frozen_entry("R4_sql", "data/a.py", "fstring", "'SELECT '")
        base = self._doc({})
        grow = [
            {
                "kind": "grow",
                "rule": "R20",
                "at": "2026-12-15T00:00:00Z",
                "reason": "另一条规则的审批",
            }
        ]
        head = self._doc({"R4_sql": [entry]}, history=grow)
        assert any("R4_sql" in item for item in module._guard_violations(head, base))

    def test_grow_history_without_rule_rejected(self):
        """grow 条目缺 rule 无法定位放行对象，validate_baseline 必须拒绝。"""
        document = self._doc({}, history=[{"kind": "grow", "at": "2026-12-14T00:00:00Z", "reason": "缺失 rule"}])
        with pytest.raises(RedlineBaselineError) as excinfo:
            validate_baseline(document)
        assert "rule" in str(excinfo.value)

    def test_new_rule_block_requires_bootstrap_rule(self):
        import check_redlines as module

        legacy_base = {
            "schema_version": 1,
            "description": "legacy",
            "updated_at": "2026-12-14T00:00:00Z",
            "rules": {rule: {"count": 0, "entries": []} for rule in ("R20", "R21", "R24")},
            "history": [],
        }
        entry = _frozen_entry("R4_sql", "data/a.py", "fstring", "'SELECT '")
        head = self._doc({"R4_sql": [entry]})
        assert any("bootstrap_rule" in item for item in module._guard_violations(head, legacy_base))
        head["history"] = [
            {"kind": "bootstrap_rule", "rule": "R4_sql", "at": "2026-12-15T00:00:00Z", "reason": "首次纳管"}
        ]
        assert module._guard_violations(head, legacy_base) == []

    def test_renamed_path_inherits_freeze(self, tmp_path, monkeypatch):
        import check_redlines as module

        monkeypatch.setattr(module, "_load_rename_map", lambda _doc=None: {"data/old.py": "data/new.py"})
        base = self._doc({"R4_sql": [_frozen_entry("R4_sql", "data/old.py", "fstring", "'SELECT '")]})
        head = self._doc({"R4_sql": [_frozen_entry("R4_sql", "data/new.py", "fstring", "'SELECT '")]})
        assert module._guard_violations(head, base) == []

    def test_tip_regression_blocks(self):
        """基准有、main 已收缩、HEAD 仍保留 → 判定分支落后（须 rebase）。"""
        import check_redlines as module

        entry = _frozen_entry("R4_sql", "data/a.py", "fstring", "'SELECT '")
        base = self._doc({"R4_sql": [entry]})
        head = self._doc({"R4_sql": [entry]})
        tip = self._doc({})
        assert any("main-tip" in item for item in module._guard_tip_violations(head, tip, base))

    def test_tip_new_bootstrap_not_flagged(self):
        """本次新增的冻结（基准里没有）不在 tip 里属正常，不得判为落后。"""
        import check_redlines as module

        entry = _frozen_entry("R4_sql", "data/a.py", "fstring", "'SELECT '")
        legacy_base = {
            "schema_version": 1,
            "description": "legacy",
            "updated_at": "2026-12-14T00:00:00Z",
            "rules": {rule: {"count": 0, "entries": []} for rule in ("R20", "R21", "R24")},
            "history": [],
        }
        head = self._doc({"R4_sql": [entry]})
        tip = self._doc({})
        assert module._guard_tip_violations(head, tip, legacy_base) == []

    def test_guard_without_base_checks_schema_only(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = _write_test_baseline(tmp_path)
        monkeypatch.setattr(module, "ROOT", tmp_path)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert module.main(["--guard", "--baseline", str(target)]) == 0
        assert "schema 通过" in out.getvalue()

    def test_guard_violations_detect_missing_bootstrap_rule(self, tmp_path, monkeypatch):
        """v1 基准无 R4_sql 块时，HEAD 新增该块必须带 bootstrap_rule 留痕。"""
        import check_redlines as module

        target = _write_test_baseline(
            tmp_path,
            {"R4_sql": [_frozen_entry("R4_sql", "data/a.py", "fstring", "'SELECT '")]},
        )
        monkeypatch.setattr(module, "ROOT", tmp_path)
        legacy_base = {
            "schema_version": 1,
            "description": "legacy",
            "updated_at": "2026-12-14T00:00:00Z",
            "rules": {rule: {"count": 0, "entries": []} for rule in ("R20", "R21", "R24")},
            "history": [],
        }
        violations = module._guard_violations(json.loads(target.read_text(encoding="utf-8")), legacy_base)
        assert any("bootstrap_rule" in item for item in violations), violations


class TestGuardMainTipSkipsUnmodifiedBaseline:
    """P0-2：未改动基线的 PR 不得因 main 侧收缩而误红（D6：head != base 才比对 tip）。

    回归背景：3 份静态基线（红线冻结 / 高危压制 / 圈复杂度）的 ``--guard`` 原先无条件
    比对 ``--main-tip``，main 上任意一次基线收缩后，所有尚未 rebase 的在途 PR（哪怕只改
    1 行文档）在常驻 ``coverage-ratchet-guard`` 上 100% 误红。用例用真实临时 git 仓库
    构造 base / tip 两代基线，比对门禁的「未改动即跳过 / 改动后仍阻断」两侧。
    """

    def _git(self, repo: Path, *args: str) -> str:
        result = subprocess.run(
            [
                "git",
                "-c",
                "user.name=ratchet-test",
                "-c",
                "user.email=ratchet-test@example.com",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return result.stdout.strip()

    def _repo(self, tmp_path, monkeypatch) -> Path:
        import check_redlines as module

        repo = tmp_path / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q")
        monkeypatch.setattr(module, "ROOT", repo)
        monkeypatch.setattr(module.ratchet_common, "ROOT", repo)
        monkeypatch.delenv("RATCHET_GIT_BASE", raising=False)
        return repo

    def _write(self, repo: Path, rel: str, payload: dict[str, typing.Any]) -> Path:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _commit(self, repo: Path, rel: str, payload: dict[str, typing.Any], message: str) -> str:
        self._write(repo, rel, payload)
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", message)
        return self._git(repo, "rev-parse", "HEAD")

    def _redlines_doc(self, entries_by_rule: dict[str, list[dict[str, object]]]) -> dict[str, typing.Any]:
        rules: dict[str, typing.Any] = {}
        for rule in _BASELINE_RULES:
            entries = entries_by_rule.get(rule, [])
            rules[rule] = {"count": sum(int(str(entry["count"])) for entry in entries), "entries": entries}
        return {
            "schema_version": 2,
            "baseline_commit": "0" * 40,
            "description": "test baseline",
            "updated_at": "2026-12-14T00:00:00Z",
            "rules": rules,
            "history": [],
        }

    def _suppression_entry(self, path: str, detail: str) -> dict[str, object]:
        return {
            "fingerprint": RedlineHit("suppression", path, 1, "line_noqa", detail).fingerprint,
            "path": path,
            "kind": "line_noqa",
            "detail": detail,
            "count": 1,
        }

    def _suppression_doc(self, entries: list[dict[str, object]]) -> dict[str, typing.Any]:
        return {
            "schema_version": 1,
            "metric": "suppressions",
            "baseline_commit": "0" * 40,
            "updated_at": "2026-12-15T00:00:00Z",
            "entries": entries,
            "history": [],
        }

    def _complexity_doc(self, files: dict[str, dict[str, int]]) -> dict[str, typing.Any]:
        return {
            "schema_version": 1,
            "metric": "complexity",
            "baseline_commit": "0" * 40,
            "updated_at": "2026-12-15T00:00:00Z",
            "mode": "enforce",
            "threshold": 15,
            "files": files,
            "history": [],
        }

    # ---- redlines-baseline.json ----

    def test_redlines_unmodified_baseline_skips_main_tip(self, tmp_path, monkeypatch):
        import check_redlines as module

        repo = self._repo(tmp_path, monkeypatch)
        kept = _frozen_entry("R4_sql", "data/a.py", "fstring", "'SELECT '")
        shrunk_by_main = _frozen_entry("R4_sql", "data/b.py", "fstring", "'INSERT '")
        base = self._commit(repo, module.BASELINE_NAME, self._redlines_doc({"R4_sql": [kept, shrunk_by_main]}), "base")
        tip = self._commit(repo, module.BASELINE_NAME, self._redlines_doc({"R4_sql": [kept]}), "main shrink")
        # 在途 PR 未改动基线：工作区内容与 base 完全一致
        target = self._write(repo, module.BASELINE_NAME, self._redlines_doc({"R4_sql": [kept, shrunk_by_main]}))
        code = module.main(["--guard", "--baseline", str(target), "--base", base, "--main-tip", tip])
        assert code == 0, "未改动基线的 PR 不得因 main 侧收缩而误红"

    def test_redlines_modified_baseline_still_blocks_stale_entry(self, tmp_path, monkeypatch):
        import check_redlines as module

        repo = self._repo(tmp_path, monkeypatch)
        kept = _frozen_entry("R4_sql", "data/a.py", "fstring", "'SELECT '")
        shrunk_by_main = _frozen_entry("R4_sql", "data/b.py", "fstring", "'INSERT '")
        dropped_by_pr = _frozen_entry("R4_sql", "data/c.py", "fstring", "'UPDATE '")
        base = self._commit(
            repo,
            module.BASELINE_NAME,
            self._redlines_doc({"R4_sql": [kept, shrunk_by_main, dropped_by_pr]}),
            "base",
        )
        tip = self._commit(
            repo, module.BASELINE_NAME, self._redlines_doc({"R4_sql": [kept, dropped_by_pr]}), "main shrink"
        )
        # PR 确实改了基线（自行收缩 c.py），但仍残留 main 已收缩的 b.py → 必须阻断
        target = self._write(repo, module.BASELINE_NAME, self._redlines_doc({"R4_sql": [kept, shrunk_by_main]}))
        code = module.main(["--guard", "--baseline", str(target), "--base", base, "--main-tip", tip])
        assert code == 1, "改动基线后仍残留 main 已收缩条目必须阻断（不得放宽真实违规）"

    # ---- suppressions-baseline.json ----

    def test_suppression_unmodified_baseline_skips_main_tip(self, tmp_path, monkeypatch):
        import check_redlines as module

        repo = self._repo(tmp_path, monkeypatch)
        rel = module.KIND_BASELINE_NAMES["suppression"]
        kept = self._suppression_entry("app/x.py", "行尾压制: x = 1")
        shrunk_by_main = self._suppression_entry("app/y.py", "行尾压制: y = 1")
        base = self._commit(repo, rel, self._suppression_doc([kept, shrunk_by_main]), "base")
        tip = self._commit(repo, rel, self._suppression_doc([kept]), "main shrink")
        target = self._write(repo, rel, self._suppression_doc([kept, shrunk_by_main]))
        code = module.main(
            ["--kind", "suppression", "--guard", "--baseline", str(target), "--base", base, "--main-tip", tip]
        )
        assert code == 0, "未改动基线的 PR 不得因 main 侧收缩而误红"

    def test_suppression_modified_baseline_still_blocks_stale_entry(self, tmp_path, monkeypatch):
        import check_redlines as module

        repo = self._repo(tmp_path, monkeypatch)
        rel = module.KIND_BASELINE_NAMES["suppression"]
        kept = self._suppression_entry("app/x.py", "行尾压制: x = 1")
        shrunk_by_main = self._suppression_entry("app/y.py", "行尾压制: y = 1")
        dropped_by_pr = self._suppression_entry("app/z.py", "行尾压制: z = 1")
        base = self._commit(repo, rel, self._suppression_doc([kept, shrunk_by_main, dropped_by_pr]), "base")
        tip = self._commit(repo, rel, self._suppression_doc([kept, dropped_by_pr]), "main shrink")
        target = self._write(repo, rel, self._suppression_doc([kept, shrunk_by_main]))
        code = module.main(
            ["--kind", "suppression", "--guard", "--baseline", str(target), "--base", base, "--main-tip", tip]
        )
        assert code == 1, "改动基线后仍残留 main 已收缩条目必须阻断（不得放宽真实违规）"

    # ---- complexity-baseline.json ----

    def test_complexity_unmodified_baseline_skips_main_tip(self, tmp_path, monkeypatch):
        import check_redlines as module

        repo = self._repo(tmp_path, monkeypatch)
        rel = module.KIND_BASELINE_NAMES["complexity"]
        files = {"app/mod.py": {"C901|run": 20, "C901|other": 18}}
        base = self._commit(repo, rel, self._complexity_doc(files), "base")
        tip = self._commit(repo, rel, self._complexity_doc({"app/mod.py": {"C901|run": 20}}), "main shrink")
        target = self._write(repo, rel, self._complexity_doc(files))
        code = module.main(
            ["--kind", "complexity", "--guard", "--baseline", str(target), "--base", base, "--main-tip", tip]
        )
        assert code == 0, "未改动基线的 PR 不得因 main 侧收缩而误红"

    def test_complexity_modified_baseline_still_blocks_stale_entry(self, tmp_path, monkeypatch):
        import check_redlines as module

        repo = self._repo(tmp_path, monkeypatch)
        rel = module.KIND_BASELINE_NAMES["complexity"]
        files = {"app/mod.py": {"C901|run": 20, "C901|other": 18, "C901|third": 17}}
        base = self._commit(repo, rel, self._complexity_doc(files), "base")
        tip = self._commit(
            repo, rel, self._complexity_doc({"app/mod.py": {"C901|run": 20, "C901|third": 17}}), "main shrink"
        )
        # PR 自行回收 third（改动基线），但仍残留 main 已回收的 other → 必须阻断
        target = self._write(repo, rel, self._complexity_doc({"app/mod.py": {"C901|run": 20, "C901|other": 18}}))
        code = module.main(
            ["--kind", "complexity", "--guard", "--baseline", str(target), "--base", base, "--main-tip", tip]
        )
        assert code == 1, "改动基线后仍残留 main 已收缩条目必须阻断（不得放宽真实违规）"


class TestPruneAndSnapshot:
    """``--prune-baseline`` 幂等 + 静态快照消费（新鲜度不符安全跳过）。"""

    def test_prune_without_changes_does_not_rewrite(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = _write_test_baseline(tmp_path)
        monkeypatch.setattr(module, "ROOT", tmp_path)
        before = target.read_text(encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert module.main(["--prune-baseline", "--baseline", str(target)]) == 0
        assert "无实质变化" in out.getvalue()
        assert target.read_text(encoding="utf-8") == before

    def _snapshot(self, path: Path, *, source_sha: str = "b" * 40, tree_sha: str = "c" * 64) -> Path:
        document = {
            "schema_version": 1,
            "metric": "redlines",
            "source_sha": source_sha,
            "source_tree_sha": tree_sha,
            "pyproject_sha256": "",
            "data": {"rules": {rule: {"count": 0, "entries": []} for rule in _BASELINE_RULES}},
        }
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def test_prune_with_snapshot_shrinks_and_advances_commit(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = _write_test_baseline(
            tmp_path,
            {
                "R24": [
                    _frozen_entry("R24", "strategies/gone.py", "snapshot_field", "引用当前快照行业维度 'sw_industry'")
                ]
            },
        )
        snapshot = self._snapshot(tmp_path / "redlines-snapshot.json")
        monkeypatch.setattr(module, "ROOT", tmp_path)
        code = module.main(
            [
                "--prune-baseline",
                "--baseline",
                str(target),
                "--snapshot",
                str(snapshot),
                "--expected-sha",
                "b" * 40,
                "--expected-tree-sha",
                "c" * 64,
            ]
        )
        assert code == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert document["rules"]["R24"]["count"] == 0
        assert document["baseline_commit"] == "b" * 40
        assert document["history"][-1]["kind"] == "shrink"

    def test_stale_snapshot_skips_write(self, tmp_path, monkeypatch):
        """真陈旧（源码树指纹不同）才跳过：commit 漂移不构成跳过理由（P1-1）。"""
        import check_redlines as module

        target = _write_test_baseline(
            tmp_path, {"R24": [_frozen_entry("R24", "strategies/gone.py", "snapshot_field", "d")]}
        )
        snapshot = self._snapshot(tmp_path / "redlines-snapshot.json")
        monkeypatch.setattr(module, "ROOT", tmp_path)
        before = target.read_text(encoding="utf-8")
        code = module.main(
            [
                "--prune-baseline",
                "--baseline",
                str(target),
                "--snapshot",
                str(snapshot),
                "--expected-tree-sha",
                "d" * 64,
            ]
        )
        assert code == 0
        assert target.read_text(encoding="utf-8") == before

    def test_pure_doc_forward_writes_with_snapshot_anchor(self, tmp_path, monkeypatch):
        """纯文档 PR 前进（源码树同、commit 不同）：照常收缩，锚取快照 source_sha。

        P1-1 回归：写回 job 曾同时传 ``--expected-sha "$MAIN_SHA"``，main 合入纯文档 PR 时
        整体覆盖率基线写入、本基线静默跳过 → 双基线分裂。
        """
        import check_redlines as module

        target = _write_test_baseline(
            tmp_path, {"R24": [_frozen_entry("R24", "strategies/gone.py", "snapshot_field", "d")]}
        )
        snapshot = self._snapshot(tmp_path / "redlines-snapshot.json", source_sha="e" * 40, tree_sha="c" * 64)
        monkeypatch.setattr(module, "ROOT", tmp_path)
        code = module.main(
            [
                "--prune-baseline",
                "--baseline",
                str(target),
                "--snapshot",
                str(snapshot),
                "--expected-tree-sha",
                "c" * 64,
            ]
        )
        assert code == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert document["rules"]["R24"]["count"] == 0, "源码树一致必须真实收缩"
        assert document["baseline_commit"] == "e" * 40, "锚点必须取快照自带的实测提交"

    def test_snapshot_requires_metric(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = _write_test_baseline(tmp_path)
        bad = tmp_path / "bad.json"
        bad.write_text(json.dumps({"schema_version": 1, "metric": "weak_assertions", "data": {}}), encoding="utf-8")
        monkeypatch.setattr(module, "ROOT", tmp_path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert module.main(["--prune-baseline", "--baseline", str(target), "--snapshot", str(bad)]) == 2
        assert "redlines" in err.getvalue()

    def test_dump_snapshot_schema(self, tmp_path, monkeypatch):
        import argparse

        import check_redlines as module

        _write_test_baseline(tmp_path)
        monkeypatch.setattr(module, "ROOT", tmp_path)
        target = tmp_path / "snapshots" / "redlines.json"
        args = argparse.Namespace(dump_snapshot=target, source_sha="a" * 40)
        with module._scan_context():
            assert module._dump_snapshot(args) == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert document["schema_version"] == 1
        assert document["metric"] == "redlines"
        assert document["source_sha"] == "a" * 40
        assert len(document["source_tree_sha"]) == 64
        assert set(document["data"]["rules"]) == set(_BASELINE_RULES)


class TestSuppressionRatchet:
    """--kind suppression：高危压制硬锁（文件级 / 行尾 noqa、pyproject、tests type: ignore）。"""

    def _write(self, root: Path, rel: str, text: str) -> Path:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def _kind_document(self, entries: list[dict[str, object]] | None = None) -> dict[str, typing.Any]:
        return {
            "schema_version": 1,
            "metric": "suppressions",
            "baseline_commit": "0" * 40,
            "updated_at": "2026-12-15T00:00:00Z",
            "entries": entries or [],
            "history": [],
        }

    def _frozen_suppression(self, path: str, kind: str, detail: str) -> dict[str, object]:
        return {
            "fingerprint": RedlineHit("suppression", path, 1, kind, detail).fingerprint,
            "path": path,
            "kind": kind,
            "detail": detail,
            "count": 1,
        }

    def test_file_level_noqa_detected(self, tmp_path, monkeypatch):
        import check_redlines as module

        monkeypatch.setattr(module, "ROOT", tmp_path)
        target = self._write(tmp_path, "app/x.py", "# ruff: noqa\nx = 1\n")
        hits = module._file_suppression_hits(target)
        assert [hit.kind for hit in hits] == ["file_noqa"]

    def test_trailing_noqa_signature_stable_across_body_change(self, tmp_path, monkeypatch):
        import check_redlines as module

        monkeypatch.setattr(module, "ROOT", tmp_path)
        target = self._write(tmp_path, "app/x.py", "if cond:  # noqa: E501\n    value = 1\n")
        first = module._file_suppression_hits(target)
        target.write_text("if cond:  # noqa: E501\n    value = 2\n", encoding="utf-8")
        second = module._file_suppression_hits(target)
        assert [hit.kind for hit in first] == ["line_noqa"]
        assert first[0].detail == second[0].detail
        assert first[0].detail.endswith("if cond:")

    def test_special_noqa_excluded(self, tmp_path, monkeypatch):
        import check_redlines as module

        monkeypatch.setattr(module, "ROOT", tmp_path)
        target = self._write(
            tmp_path,
            "app/x.py",
            "sql = 1  # noqa: R20 阈值已核对\nval = 1  # noqa: weak-assertion 已补强断言\nx = 1  # noqa: R4, R16\n",
        )
        assert module._file_suppression_hits(target) == []

    def test_mixed_noqa_counts(self, tmp_path, monkeypatch):
        import check_redlines as module

        monkeypatch.setattr(module, "ROOT", tmp_path)
        target = self._write(tmp_path, "app/x.py", "x = 1  # noqa: E501, R20 混合形态\n")
        assert [hit.kind for hit in module._file_suppression_hits(target)] == ["line_noqa"]

    def test_standalone_comment_not_counted(self, tmp_path, monkeypatch):
        import check_redlines as module

        monkeypatch.setattr(module, "ROOT", tmp_path)
        target = self._write(tmp_path, "app/x.py", "# noqa: E501\nx = 1\n")
        assert module._file_suppression_hits(target) == []

    def test_pyproject_suppressions_locked(self, tmp_path, monkeypatch):
        import check_redlines as module

        monkeypatch.setattr(module, "ROOT", tmp_path)
        self._write(
            tmp_path,
            "pyproject.toml",
            '[tool.ruff.lint.per-file-ignores]\n"tests/*" = ["S101"]\n'
            '[[tool.importlinter.contracts]]\nname = "x"\nignore_imports = ["a -> b"]\n',
        )
        kinds = sorted(hit.kind for hit in module._pyproject_suppression_hits())
        assert kinds == ["importlinter_ignore_imports", "ruff_per_file_ignores"]

    def test_check_blocks_new_suppression(self, tmp_path, monkeypatch):
        import check_redlines as module

        self._write(tmp_path, "app/x.py", "x = 1  # noqa: E501\n")
        target = tmp_path / "suppressions-baseline.json"
        target.write_text(json.dumps(self._kind_document()), encoding="utf-8")
        monkeypatch.setattr(module, "ROOT", tmp_path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert module.main(["--kind", "suppression", "--check", "--baseline", str(target)]) == 1
        assert "硬锁 0 新增" in err.getvalue()

    def test_check_frozen_passes(self, tmp_path, monkeypatch):
        import check_redlines as module

        self._write(tmp_path, "app/x.py", "x = 1  # noqa: E501\n")
        monkeypatch.setattr(module, "ROOT", tmp_path)
        hits = module._file_suppression_hits(tmp_path / "app" / "x.py")
        entries = [self._frozen_suppression(hit.path, hit.kind, hit.detail) for hit in hits]
        target = tmp_path / "suppressions-baseline.json"
        target.write_text(json.dumps(self._kind_document(entries)), encoding="utf-8")
        assert module.main(["--kind", "suppression", "--check", "--baseline", str(target)]) == 0

    def test_guard_growth_blocks_and_shrink_allowed(self, tmp_path, monkeypatch):
        import check_redlines as module

        monkeypatch.setattr(module, "_load_rename_map", lambda _doc=None: {})
        entry = self._frozen_suppression("app/x.py", "line_noqa", "行尾压制: x = 1")
        base = self._kind_document([])
        head = self._kind_document([entry])
        assert module._kind_growth_violations("suppression", head, base, {}, grow_allowed=False)
        assert module._kind_growth_violations("suppression", head, base, {}, grow_allowed=True) == []
        assert module._kind_growth_violations("suppression", base, head, {}, grow_allowed=False) == []

    def test_write_idempotent(self, tmp_path, monkeypatch):
        import check_redlines as module

        self._write(tmp_path, "app/x.py", "x = 1  # noqa: E501\n")
        target = tmp_path / "suppressions-baseline.json"
        monkeypatch.setattr(module, "ROOT", tmp_path)
        args = module._build_parser().parse_args(
            ["--kind", "suppression", "--write", "--baseline", str(target), "--now", "2026-12-15T00:00:00Z"]
        )
        with module._scan_context():
            assert module._kind_write("suppression", args) == 0
        before = target.read_text(encoding="utf-8")
        document = json.loads(before)
        assert document["history"][-1]["kind"] == "bootstrap"
        assert document["entries"][0]["count"] == 1
        out = io.StringIO()
        with contextlib.redirect_stdout(out), module._scan_context():
            assert module._kind_write("suppression", args) == 0
        assert "无实质变化" in out.getvalue()
        assert target.read_text(encoding="utf-8") == before

    def test_write_from_snapshot_preserves_counts(self, tmp_path, monkeypatch):
        """快照条目携带冻结次数：写回必须按次数展开，不得把 N 处压成 1 处。"""
        import check_redlines as module

        monkeypatch.setattr(module, "_load_rename_map", lambda _doc=None: {})
        entry = self._frozen_suppression("app/x.py", "line_noqa", "行尾压制: x = 1")
        entry["count"] = 3
        target = tmp_path / "suppressions-baseline.json"
        target.write_text(json.dumps(self._kind_document([entry])), encoding="utf-8")
        shrunk = dict(entry, count=2)  # 快照实测仍在 2 处：只允许 3 → 2，不得压成 1
        snapshot = tmp_path / "suppressions.json"
        snapshot.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "metric": "suppressions",
                    "source_sha": "a" * 40,
                    "source_tree_sha": "b" * 64,
                    "pyproject_sha256": "",
                    "data": {"entries": [shrunk]},
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(module, "ROOT", tmp_path)
        args = module._build_parser().parse_args(
            ["--kind", "suppression", "--write", "--baseline", str(target), "--snapshot", str(snapshot)]
        )
        with module._scan_context():
            assert module._kind_write("suppression", args) == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert document["entries"][0]["count"] == 2
        assert document["history"][-1]["kind"] == "shrink"

    def test_write_past_commit_drift_uses_snapshot_anchor(self, tmp_path, monkeypatch):
        """P1-1：commit 前进（纯文档 PR 合入）不阻止写回，锚取快照自带的 ``source_sha``。

        写回 job 曾在 ``require_fresh`` 放行后仍传 ``--expected-sha "$MAIN_SHA"``，main 合入
        纯文档 PR 时本基线静默跳过、整体覆盖率基线照写（双基线分裂）。
        """
        import check_redlines as module

        monkeypatch.setattr(module, "_load_rename_map", lambda _doc=None: {})
        entry = self._frozen_suppression("app/x.py", "line_noqa", "行尾压制: x = 1")
        entry["count"] = 2
        target = tmp_path / "suppressions-baseline.json"
        target.write_text(json.dumps(self._kind_document([entry])), encoding="utf-8")
        shrunk = dict(entry, count=1)
        snapshot = tmp_path / "suppressions.json"
        snapshot.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "metric": "suppressions",
                    "source_sha": "c" * 40,
                    "source_tree_sha": "b" * 64,
                    "pyproject_sha256": "",
                    "data": {"entries": [shrunk]},
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(module, "ROOT", tmp_path)
        args = module._build_parser().parse_args(
            [
                "--kind",
                "suppression",
                "--write",
                "--baseline",
                str(target),
                "--snapshot",
                str(snapshot),
                "--expected-tree-sha",
                "b" * 64,
            ]
        )
        with module._scan_context():
            assert module._kind_write("suppression", args) == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert document["entries"][0]["count"] == 1, "源码树一致必须真实收缩"
        assert document["baseline_commit"] == "c" * 40, "锚点必须取快照自带的实测提交"

    def _write_args(self, target: Path, *extra: str) -> list[str]:
        return [
            "--kind",
            "suppression",
            "--write",
            "--baseline",
            str(target),
            "--now",
            "2026-12-21T00:00:00Z",
            *extra,
        ]

    def test_write_blocks_new_suppression_when_total_count_equal(self, tmp_path, monkeypatch):
        """P1-4：删 1 处旧压制 + 增 1 处新高危压制（总计数相抵）不得被写回洗白。"""
        import check_redlines as module

        monkeypatch.setattr(module, "_load_rename_map", lambda _doc=None: {})
        monkeypatch.setattr(module, "ROOT", tmp_path)
        stale = self._frozen_suppression("app/old.py", "line_noqa", "行尾压制: x = 1")
        target = tmp_path / "suppressions-baseline.json"
        target.write_text(json.dumps(self._kind_document([stale])), encoding="utf-8")
        before = target.read_text(encoding="utf-8")
        # 旧压制随文件删除而消失，同时在另一文件新增 1 处高危压制：总计数仍为 1。
        self._write(tmp_path, "app/new.py", "y = 2  # noqa: E501\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert module.main(self._write_args(target)) == 1
        assert "硬锁 0 新增" in err.getvalue()
        assert target.read_text(encoding="utf-8") == before

    def test_write_blocks_count_swap_within_same_file(self, tmp_path, monkeypatch):
        """同文件内「同指纹出现次数减少 + 新指纹出现」也不得用总计数相抵绕过。"""
        import check_redlines as module

        monkeypatch.setattr(module, "_load_rename_map", lambda _doc=None: {})
        monkeypatch.setattr(module, "ROOT", tmp_path)
        kept = dict(self._frozen_suppression("app/mix.py", "line_noqa", "行尾压制: if a:"), count=2)
        target = tmp_path / "suppressions-baseline.json"
        target.write_text(json.dumps(self._kind_document([kept])), encoding="utf-8")
        before = target.read_text(encoding="utf-8")
        self._write(tmp_path, "app/mix.py", "if a:  # noqa: E501\n    x = 1\nif b:  # noqa: E501\n    y = 2\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert module.main(self._write_args(target)) == 1
        assert "硬锁 0 新增" in err.getvalue()
        assert target.read_text(encoding="utf-8") == before

    def test_write_real_shrink_keeps_min_counts_only(self, tmp_path, monkeypatch):
        """真实收缩：写回只保留 min(基线, 实测) 指纹集合，绝不引入新指纹。"""
        import check_redlines as module

        monkeypatch.setattr(module, "_load_rename_map", lambda _doc=None: {})
        monkeypatch.setattr(module, "ROOT", tmp_path)
        kept = dict(self._frozen_suppression("app/keep.py", "line_noqa", "行尾压制: keep = 1"), count=2)
        gone = self._frozen_suppression("app/gone.py", "line_noqa", "行尾压制: gone = 1")
        target = tmp_path / "suppressions-baseline.json"
        target.write_text(json.dumps(self._kind_document([kept, gone])), encoding="utf-8")
        self._write(tmp_path, "app/keep.py", "keep = 1  # noqa: E501\n")
        with contextlib.redirect_stdout(io.StringIO()):
            assert module.main(self._write_args(target)) == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert document["entries"] == [dict(kept, count=1)]  # min(2, 1)；gone.py 指纹已删除
        assert document["history"][-1]["kind"] == "shrink"

    def test_write_growth_requires_allow_growth_and_reason(self, tmp_path, monkeypatch):
        """合法新增：必须 --allow-growth + --reason 才落盘，且 history 记录 grow 理由。"""
        import check_redlines as module

        monkeypatch.setattr(module, "_load_rename_map", lambda _doc=None: {})
        monkeypatch.setattr(module, "ROOT", tmp_path)
        kept = self._frozen_suppression("app/keep.py", "line_noqa", "行尾压制: keep = 1")
        target = tmp_path / "suppressions-baseline.json"
        target.write_text(json.dumps(self._kind_document([kept])), encoding="utf-8")
        self._write(tmp_path, "app/keep.py", "keep = 1  # noqa: E501\n")
        self._write(tmp_path, "app/extra.py", "extra = 2  # noqa: E501\n")
        before = target.read_text(encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert module.main(self._write_args(target)) == 1
        assert "硬锁 0 新增" in err.getvalue()
        # --allow-growth 缺少 --reason 不是有效审批留痕，仍须拦截。
        with contextlib.redirect_stderr(io.StringIO()):
            assert module.main(self._write_args(target, "--allow-growth")) == 1
        assert target.read_text(encoding="utf-8") == before
        with contextlib.redirect_stdout(io.StringIO()):
            assert module.main(self._write_args(target, "--allow-growth", "--reason", "存量迁移补登压制")) == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert {entry["path"] for entry in document["entries"]} == {"app/extra.py", "app/keep.py"}
        assert document["history"][-1]["kind"] == "grow"
        assert document["history"][-1]["reason"] == "存量迁移补登压制"


class TestComplexityRatchet:
    """--kind complexity：Ruff C901 + AST 限定名（advisory → enforce 单调）。"""

    def _repo(
        self,
        tmp_path: Path,
        monkeypatch,
        *,
        allowed: int | None = 20,
        mode: str = "enforce",
    ) -> Path:
        import check_redlines as module

        source = tmp_path / "app" / "mod.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("def run():\n    pass\n", encoding="utf-8")
        violation = {
            "code": "C901",
            "filename": str(source),
            "location": {"row": 1},
            "message": "`run` is too complex (20 > 15)",
        }
        monkeypatch.setattr(module, "_run_ruff_c901", lambda: [violation])
        monkeypatch.setattr(module, "ROOT", tmp_path)
        target = tmp_path / "complexity-baseline.json"
        files = {"app/mod.py": {"C901|run": allowed}} if allowed is not None else {}
        document = {
            "schema_version": 1,
            "metric": "complexity",
            "baseline_commit": "0" * 40,
            "updated_at": "2026-12-15T00:00:00Z",
            "mode": mode,
            "threshold": 15,
            "files": files,
            "history": [],
        }
        target.write_text(json.dumps(document), encoding="utf-8")
        return target

    def _args(self, module, target: Path, *extra: str):
        return module._build_parser().parse_args(["--kind", "complexity", "--check", "--baseline", str(target), *extra])

    def test_check_passes_at_allowed(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = self._repo(tmp_path, monkeypatch, allowed=20)
        with module._scan_context():
            assert module._kind_check("complexity", self._args(module, target)) == 0

    def test_check_blocks_increase_in_enforce(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = self._repo(tmp_path, monkeypatch, allowed=19)
        with module._scan_context():
            result = module._kind_check("complexity", self._args(module, target))
        assert result == 1

    def test_advisory_reports_but_passes(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = self._repo(tmp_path, monkeypatch, allowed=19, mode="advisory")
        with module._scan_context():
            assert module._kind_check("complexity", self._args(module, target)) == 0

    def test_missing_entry_blocks_enforce(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = self._repo(tmp_path, monkeypatch, allowed=None)
        with module._scan_context():
            assert module._kind_check("complexity", self._args(module, target)) == 1

    def test_guard_growth_violations(self):
        import check_redlines as module

        base = {"files": {"app/mod.py": {"C901|run": 20}}}
        head = {"files": {"app/mod.py": {"C901|run": 21}}}
        assert module._kind_growth_violations("complexity", head, base, {}, grow_allowed=False)
        assert module._kind_growth_violations("complexity", base, base, {}, grow_allowed=False) == []
        renamed = module._kind_growth_violations(
            "complexity",
            {"files": {"app/new.py": {"C901|run": 20}}},
            base,
            {"app/mod.py": "app/new.py"},
            grow_allowed=False,
        )
        assert renamed == []

    def test_write_tightens_to_measured(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = self._repo(tmp_path, monkeypatch, allowed=25, mode="advisory")
        args = module._build_parser().parse_args(
            [
                "--kind",
                "complexity",
                "--write",
                "--advisory",
                "--baseline",
                str(target),
                "--now",
                "2026-12-15T00:00:00Z",
            ]
        )
        with module._scan_context():
            assert module._kind_write("complexity", args) == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert document["files"]["app/mod.py"]["C901|run"] == 20
        assert document["history"][-1]["kind"] == "shrink"

    def test_qualname_disambiguates_same_method_name(self):
        import check_redlines as module

        tree = ast.parse("class A:\n    def run(self):\n        pass\n\nclass B:\n    def run(self):\n        pass\n")
        mapping = module._qualname_by_line(tree)
        assert sorted(mapping.values()) == ["A.run", "B.run"]

    def test_guard_enforce_overrides_advisory_baseline_mode(self, tmp_path: Path, monkeypatch):
        """``--enforce`` 必须压过基线 ``mode: advisory``（真实临时 git 仓库，无 mock）。

        自动 PR 退役需要知道「主干是否已覆盖分支的复杂度收缩」：基线 mode=advisory 时
        ``--guard`` 把违规降级为告警并 exit 0，会被读成「主干已覆盖」而误关仍领先的有效 PR。
        """
        import check_redlines as module

        repo = tmp_path / "repo"
        repo.mkdir()

        def git(*args: str) -> str:
            result = subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=ratchet-test",
                    "-c",
                    "user.email=ratchet-test@example.com",
                    "-c",
                    "commit.gpgsign=false",
                    "-c",
                    "core.autocrlf=false",
                    *args,
                ],
                cwd=repo,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            return result.stdout.strip()

        def document(files: dict[str, dict[str, int]]) -> str:
            return json.dumps(
                {
                    "schema_version": 1,
                    "metric": "complexity",
                    "baseline_commit": "0" * 40,
                    "updated_at": "2026-12-21T00:00:00Z",
                    "mode": "advisory",
                    "threshold": 15,
                    "files": files,
                    "history": [],
                }
            )

        git("init", "-q")
        target = repo / "complexity-baseline.json"
        target.write_text(document({}), encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", "init")
        base_sha = git("rev-parse", "HEAD")
        monkeypatch.setattr(module, "ROOT", repo)
        monkeypatch.setattr(module.ratchet_common, "ROOT", repo)
        monkeypatch.setenv("RATCHET_GIT_BASE", base_sha)
        args = ["--kind", "complexity", "--guard", "--baseline", str(target), "--base", base_sha]
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            # 与基准完全一致：两种模式都必须判「无违规」（--enforce 不得把相等误判为落后）。
            assert module.main([*args, "--enforce"]) == 0
            assert module.main([*args, "--advisory"]) == 0
        # 工作区新增一条基线外超标函数（= 分支已收缩、主干仍落后）：
        target.write_text(document({"app/mod.py": {"C901|run": 20}}), encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            assert module.main([*args, "--advisory"]) == 0, "advisory 模式降级为告警（退役判定不可用）"
            assert module.main([*args, "--enforce"]) == 1, "--enforce 必须取到真实违规"


class TestKindRenameMigration:
    """kind 基线改名迁移方向：基线存旧路径、实测扫描已是新路径（全部真实临时 git 仓库）。

    回归背景：旧实现对「已在新路径上的实测命中」做 old→new 正向迁移、基线侧却不迁移，
    导致任意 ``git mv`` 重命名含存量 ``# noqa``（suppression）或 C901 超标函数（complexity）
    的文件即 100% 误报「新增」；改名链（a→b、b→c）还会把新路径 b 二次错迁成 c。
    """

    _NOQA_A = "def run():\n    value = 1  # noqa: E501\n    return value\n"
    _NOQA_B = "def run():\n    counter = 2  # noqa: E501\n    return counter\n"

    def _git(self, repo: Path, *args: str) -> str:
        result = subprocess.run(
            [
                "git",
                "-c",
                "user.name=ratchet-test",
                "-c",
                "user.email=ratchet-test@example.com",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.autocrlf=false",
                *args,
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return result.stdout.strip()

    def _write_files(self, repo: Path, files: dict[str, str]) -> None:
        for rel, text in files.items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def _repo(self, tmp_path: Path, monkeypatch, files: dict[str, str]) -> tuple[Path, str]:
        """真实临时 git 仓库（含一次提交），返回 ``(repo, 初始提交 SHA)``。"""
        import check_redlines as module

        repo = tmp_path / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q")
        self._write_files(repo, files)
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "init")
        monkeypatch.setattr(module, "ROOT", repo)
        monkeypatch.setattr(module.ratchet_common, "ROOT", repo)
        return repo, self._git(repo, "rev-parse", "HEAD")

    def _suppression_baseline(self, module, repo: Path, base_sha: str) -> Path:
        """按改名前的真实扫描结果落盘 suppression 基线（条目路径为旧路径）。"""
        with module._scan_context():
            entries = module._kind_entries_payload(module._collect_suppression_hits())["entries"]
        target = repo / "suppressions-baseline.json"
        target.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "metric": "suppressions",
                    "baseline_commit": base_sha,
                    "updated_at": "2026-12-21T00:00:00Z",
                    "entries": entries,
                    "history": [],
                }
            ),
            encoding="utf-8",
        )
        return target

    def _complex_source(self, name: str = "run") -> str:
        """真实 C901 超标函数（复杂度 17 > 阈值 15，由锁定版 Ruff 实际判定）。"""
        lines = [f"def {name}(x):"]
        for index in range(16):
            lines.append(f"    if x == {index}:")
            lines.append(f"        return {index}")
        lines.append("    return -1")
        return "\n".join(lines) + "\n"

    def test_suppression_check_passes_after_rename(self, tmp_path, monkeypatch):
        """跨目录改名（app→services / app→utils）：基线条目迁移后不得误报「新增压制」。"""
        import check_redlines as module

        repo, base_sha = self._repo(tmp_path, monkeypatch, {"app/one.py": self._NOQA_A, "app/two.py": self._NOQA_B})
        target = self._suppression_baseline(module, repo, base_sha)
        (repo / "services").mkdir()
        (repo / "utils").mkdir()
        self._git(repo, "mv", "app/one.py", "services/one.py")
        self._git(repo, "mv", "app/two.py", "utils/two.py")
        monkeypatch.setenv("RATCHET_GIT_BASE", base_sha)
        with module._scan_context():
            assert module._load_rename_map() == {"app/one.py": "services/one.py", "app/two.py": "utils/two.py"}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert module.main(["--kind", "suppression", "--check", "--baseline", str(target)]) == 0
        assert "新增" not in err.getvalue()

    def test_suppression_check_blocks_new_noqa_after_rename(self, tmp_path, monkeypatch):
        """改名之外真新增压制（反向）必须仍被拦截，不得因迁移而放行。"""
        import check_redlines as module

        repo, base_sha = self._repo(tmp_path, monkeypatch, {"app/old.py": self._NOQA_A})
        target = self._suppression_baseline(module, repo, base_sha)
        self._git(repo, "mv", "app/old.py", "app/new.py")
        self._write_files(
            repo, {"app/new.py": self._NOQA_A + "def other():\n    flag = True  # noqa: E501\n    return flag\n"}
        )
        monkeypatch.setenv("RATCHET_GIT_BASE", base_sha)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert module.main(["--kind", "suppression", "--check", "--baseline", str(target)]) == 1
        assert "硬锁 0 新增" in err.getvalue()

    def test_suppression_write_migrates_baseline_keys(self, tmp_path, monkeypatch):
        """写回把基线键迁到新路径（旧路径消失），且写回后幂等。"""
        import check_redlines as module

        repo, base_sha = self._repo(tmp_path, monkeypatch, {"app/old.py": self._NOQA_A})
        target = self._suppression_baseline(module, repo, base_sha)
        self._git(repo, "mv", "app/old.py", "app/new.py")
        monkeypatch.setenv("RATCHET_GIT_BASE", base_sha)
        args = ["--kind", "suppression", "--write", "--baseline", str(target), "--now", "2026-12-21T00:00:00Z"]
        with contextlib.redirect_stdout(io.StringIO()):
            assert module.main(args) == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        assert {entry["path"] for entry in document["entries"]} == {"app/new.py"}
        assert document["history"][-1]["kind"] != "grow"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert module.main(args) == 0
        assert "无实质变化" in out.getvalue()
        assert json.loads(target.read_text(encoding="utf-8"))["entries"] == document["entries"]

    def test_complexity_check_passes_after_rename_in_enforce(self, tmp_path, monkeypatch):
        """enforce 模式下改名不得被误判「新增超标函数」（基线为真实 Ruff 实测值）。"""
        import check_redlines as module

        repo, base_sha = self._repo(tmp_path, monkeypatch, {"app/old.py": self._complex_source()})
        with module._scan_context():
            measured = module._collect_complexity_files()
        assert list(measured) == ["app/old.py"], measured
        target = repo / "complexity-baseline.json"
        target.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "metric": "complexity",
                    "baseline_commit": base_sha,
                    "updated_at": "2026-12-21T00:00:00Z",
                    "mode": "enforce",
                    "threshold": 15,
                    "files": measured,
                    "history": [],
                }
            ),
            encoding="utf-8",
        )
        self._git(repo, "mv", "app/old.py", "app/new.py")
        monkeypatch.setenv("RATCHET_GIT_BASE", base_sha)
        with module._scan_context():
            assert module._load_rename_map() == {"app/old.py": "app/new.py"}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert module.main(["--kind", "complexity", "--check", "--baseline", str(target)]) == 0
        assert "新增超标函数" not in err.getvalue()

    def test_complexity_check_blocks_new_function_after_rename(self, tmp_path, monkeypatch):
        """反向：改名迁移只搬键、不放行新增额度——基线外的新超标函数仍须拦截。"""
        import check_redlines as module

        source = self._complex_source() + self._complex_source("extra")
        repo, base_sha = self._repo(tmp_path, monkeypatch, {"app/old.py": source})
        with module._scan_context():
            measured = module._collect_complexity_files()
        assert sorted(measured["app/old.py"]) == ["C901|extra", "C901|run"], measured
        target = repo / "complexity-baseline.json"
        target.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "metric": "complexity",
                    "baseline_commit": base_sha,
                    "updated_at": "2026-12-21T00:00:00Z",
                    "mode": "enforce",
                    "threshold": 15,
                    "files": {"app/old.py": {"C901|run": measured["app/old.py"]["C901|run"]}},
                    "history": [],
                }
            ),
            encoding="utf-8",
        )
        self._git(repo, "mv", "app/old.py", "app/new.py")
        monkeypatch.setenv("RATCHET_GIT_BASE", base_sha)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert module.main(["--kind", "complexity", "--check", "--baseline", str(target)]) == 1
        reported = err.getvalue()
        assert "C901|extra" in reported, reported
        assert "C901|run" not in reported, reported

    def test_complexity_write_migrates_baseline_keys(self, tmp_path, monkeypatch):
        """``git mv`` 后复杂度不变：``complexity --write`` 必须落盘迁键（旧键消失），且再写幂等。

        回归背景（P1-5）：早退判定曾对照内存中已迁键的 ``migrated_previous``，导致「仅改名、
        数值不变」恒判无变化，基线永远残留旧路径。
        """
        import check_redlines as module

        repo, base_sha = self._repo(tmp_path, monkeypatch, {"app/old.py": self._complex_source()})
        with module._scan_context():
            measured = module._collect_complexity_files()
        assert list(measured) == ["app/old.py"], measured
        target = repo / "complexity-baseline.json"
        target.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "metric": "complexity",
                    "baseline_commit": base_sha,
                    "updated_at": "2026-12-21T00:00:00Z",
                    "mode": "enforce",
                    "threshold": 15,
                    "files": measured,
                    "history": [],
                }
            ),
            encoding="utf-8",
        )
        self._git(repo, "mv", "app/old.py", "app/new.py")
        monkeypatch.setenv("RATCHET_GIT_BASE", base_sha)
        args = ["--kind", "complexity", "--write", "--baseline", str(target), "--now", "2026-12-21T00:00:00Z"]
        with contextlib.redirect_stdout(io.StringIO()):
            assert module.main(args) == 0
        document = json.loads(target.read_text(encoding="utf-8"))
        # 数值原样迁移（min(旧, 实测) = 旧值），键迁到新路径、旧路径消失、不得记为 grow
        assert document["files"] == {"app/new.py": measured["app/old.py"]}
        assert document["mode"] == "enforce"
        assert document["history"][-1]["kind"] != "grow"

        # 迁键落盘后同一实测再写一次必须幂等（不重写 → mtime 不变）
        before_text = target.read_text(encoding="utf-8")
        before_mtime = target.stat().st_mtime_ns
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert module.main(args) == 0
        assert "无实质变化" in out.getvalue()
        assert target.read_text(encoding="utf-8") == before_text
        assert target.stat().st_mtime_ns == before_mtime


class TestScanCacheStillEffective:
    """新逻辑必须复用 ScanContext 运行级缓存（不得让同一文件被重复解析/tokenize）。"""

    def test_same_file_parsed_once_across_frozen_rules(self, tmp_path, monkeypatch):
        import check_redlines as module

        strategies_dir = tmp_path / "strategies"
        strategies_dir.mkdir()
        (strategies_dir / "shared.py").write_text(
            "def f(df):\n    return df.groupby('industry_sw_l2')\n", encoding="utf-8"
        )
        _write_test_baseline(tmp_path)
        monkeypatch.setattr(module, "ROOT", tmp_path)
        parsed: list[str] = []
        real_parse = module.ast.parse

        def counting_parse(source, *args, **kwargs):
            filename = str(kwargs.get("filename", ""))
            if filename.endswith("shared.py"):
                parsed.append(filename)
            return real_parse(source, *args, **kwargs)

        monkeypatch.setattr(module.ast, "parse", counting_parse)
        with module._scan_context():
            module.check_R20()
            module.check_R24()
        assert len(parsed) == 1, f"同一文件在多条规则间应只解析一次，实际 {len(parsed)} 次"

    def test_comment_map_cached_within_scan_context(self, tmp_path, monkeypatch):
        import check_redlines as module

        target = tmp_path / "a.py"
        target.write_text("x = 1  # noqa: R20 理由\n", encoding="utf-8")
        tokenized: list[int] = []
        real_generate = module.tokenize.generate_tokens

        def counting_generate(readline):
            tokenized.append(1)
            return real_generate(readline)

        monkeypatch.setattr(module.tokenize, "generate_tokens", counting_generate)
        with module._scan_context():
            first = module._comment_map(target)
            second = module._comment_map(target)
        assert first is second
        assert len(tokenized) == 1


class TestSinglePassFactsIndex:
    """单遍事实索引（_FileFacts）：每文件每次运行只全树遍历一次、失败关闭、与逐规则遍历等价。"""

    def test_each_py_file_walked_once_per_run(self, tmp_path, monkeypatch):
        """同一运行内多次命中同一文件时，全树遍历（ast.walk(Module)）每个文件只发生一次。"""
        import check_redlines as module

        (tmp_path / "data").mkdir()
        (tmp_path / "strategies").mkdir()
        (tmp_path / "data" / "a.py").write_text("SQL = 'SELECT 1'\n", encoding="utf-8")
        (tmp_path / "strategies" / "b.py").write_text("def f(df):\n    return df\n", encoding="utf-8")
        monkeypatch.setattr(module, "ROOT", tmp_path)
        module_walks: list[int] = []
        real_walk = module.ast.walk

        def counting_walk(node):
            if isinstance(node, module.ast.Module):
                module_walks.append(1)
            return real_walk(node)

        monkeypatch.setattr(module.ast, "walk", counting_walk)
        with module._scan_context():
            # 三条规则都覆盖同一批文件：索引复用后每个文件只应被全树遍历一次
            module.check_R4()
            module.check_R4_literal_assignments()
            module.check_R14()
        assert len(module_walks) == 2, f"两个 .py 文件应各只遍历一次，实际 {len(module_walks)} 次"

    def test_facts_build_fail_closed_on_syntax_error(self, tmp_path):
        """索引构建遇到语法错误仍抛 ScanInputError（不得静默跳过该文件）。"""
        import check_redlines as module

        bad = tmp_path / "bad_syntax.py"
        bad.write_text("def broken(:\n", encoding="utf-8")
        with pytest.raises(module.ScanInputError) as excinfo:
            module._facts_of_path(bad)
        assert "bad_syntax.py" in str(excinfo.value)
        assert "SyntaxError" in str(excinfo.value)

    def test_facts_cached_only_within_scan_context(self, tmp_path):
        """索引缓存只在单次扫描上下文内生效（无上下文保持纯函数语义，退出即释放）。"""
        import check_redlines as module

        target = tmp_path / "s.py"
        target.write_text("X = 1\n", encoding="utf-8")
        first = module._facts_of_path(target)
        assert module._facts_of_path(target) is not first, "无扫描上下文时不得复用索引"

        with module._scan_context():
            cached = module._facts_of_path(target)
            assert module._facts_of_path(target) is cached, "扫描上下文内同一文件应只建索引一次"
            # 同一路径但 tree 对象不同（测试临时构造）必须重建，不得串用旧索引
            assert module._facts_for(ast.parse("Y = 2\n"), target) is not cached

        with module._scan_context():
            assert module._facts_of_path(target) is not cached, "上下文退出后索引缓存必须释放"

    def test_facts_buckets_match_walk_isinstance_filter(self):
        """索引桶与「ast.walk + isinstance 过滤」逐项一致（含顺序）。"""
        import check_redlines as module

        source = (
            "import os\n"
            "class A:\n"
            "    x = 1\n"
            "    def m(self):\n"
            "        return os.sep\n"
            "async def n():\n"
            "    return 'SELECT 1'\n"
            "y = f'{x}'\n"
            "z = 'a' + 'b'\n"
            "call = len([1, 2])\n"
        )
        tree = ast.parse(source)
        facts = module._build_file_facts(tree)
        for node_type in (ast.Call, ast.Constant, ast.Name, ast.ClassDef, ast.Assign, ast.BinOp, ast.JoinedStr):
            assert list(facts.of(node_type)) == [node for node in ast.walk(tree) if isinstance(node, node_type)]
        assert list(facts.of_any(ast.FunctionDef, ast.AsyncFunctionDef)) == [
            node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        # 顺序必须与 ast.walk 一致（广度优先），而非 DFS
        assert [node.lineno for node in facts.of(ast.Constant)] == [
            node.lineno for node in ast.walk(tree) if isinstance(node, ast.Constant)
        ]

    def test_literal_assignment_rule_matches_walk_path(self, tmp_path, monkeypatch):
        """真实规则（R4 字面量赋值）：索引路径的命中序列与原 ast.walk 遍历参照实现一致。"""
        import check_redlines as module

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        target = data_dir / "fixture.py"
        target.write_text(
            "def f(conn):\n"
            '    sql = "SELECT id FROM t WHERE id = %s"\n'
            '    other = "  insert into t values (%s)"\n'
            '    conn.execute("SELECT id FROM t WHERE id = %s")\n'
            '    excused = "SELECT %s"  # noqa: R4\n'
            '    ok = "SELECT id FROM t WHERE id = $1"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(module, "ROOT", tmp_path)
        tree = module._parse_module(target)

        # 参照实现：原先「逐规则 ast.walk」的两趟遍历
        positions: set[tuple[int, int]] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in module._ASYNCPG_QUERY_METHODS or not node.args:
                continue
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str) and "%s" in first.value:
                positions.add((first.lineno, first.col_offset))
        expected: list[int] = []
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            if (node.lineno, node.col_offset) in positions:
                continue
            if "%s" not in node.value or not module._SQL_KEYWORD_LEAD_RE.search(node.value):
                continue
            if module._line_has_noqa_marker(target, node.lineno, module._R4_NOQA_MARKER):
                continue
            expected.append(node.lineno)

        actual = module._check_R4_literal_assignments_in_tree(tree, target)
        assert [int(err.split(":")[1]) for err in actual] == expected
        assert expected == [2, 3], f"fixture 命中行应为 2、3，实际 {expected}"


# ============================================================================
# 辅助函数测试
# ============================================================================


class TestBaseClassNames:
    """验证 _base_class_names 正确提取直接基类名称。"""

    def test_name_base(self):
        node = _first_class_def("class Foo(Bar):\n    pass\n")
        assert _base_class_names(node) == {"Bar"}

    def test_attribute_base(self):
        """属性链基类（如 module.BaseClass）应提取 attr 名。"""
        node = _first_class_def("class Foo(base.BaseClass):\n    pass\n")
        assert _base_class_names(node) == {"BaseClass"}

    def test_multiple_bases(self):
        node = _first_class_def("class Foo(Bar, Baz):\n    pass\n")
        assert _base_class_names(node) == {"Bar", "Baz"}

    def test_no_bases(self):
        node = _first_class_def("class Foo:\n    pass\n")
        assert _base_class_names(node) == set()


# ============================================================================
# 集成测试：验证当前代码库通过所有红线检查（契约测试）
# ============================================================================


class TestRedlineIntegrationOnCurrentCodebase:
    """集成测试：验证当前代码库通过所有红线检查。

    这些测试作为契约测试，确保代码库始终符合 R4/R12/R13/R14/R15 红线。
    如果某项检查失败，说明有违规引入，应立即修复。
    """

    def test_check_R4_passes(self):
        """R4：当前代码库无 asyncpg 原生查询 %s 占位符。"""
        errors = check_R4()
        assert errors == [], "R4 violations found:\n  " + "\n  ".join(errors)

    def test_check_R4_in_tests_passes(self):
        """R4（tests/）：当前 tests/ 目录无 asyncpg 原生查询 %s 占位符。"""
        errors = check_R4_in_tests()
        assert errors == [], "R4 (tests) violations found:\n  " + "\n  ".join(errors)

    def test_check_R4_literal_assignments_passes(self):
        """R4 补充（review07-G18）：当前生产代码无'SQL 开头 + %s'的未豁免字面量。"""
        errors = check_R4_literal_assignments()
        assert errors == [], "R4 literal assignment violations found:\n  " + "\n  ".join(errors)

    def test_check_R4_text_fstring_passes(self):
        """R4 补充（DAT-08）：当前生产代码无 text(f"...") f-string 拼 SQL。"""
        errors = check_R4_text_fstring_sql()
        assert errors == [], "R4 text(f) violations found:\n  " + "\n  ".join(errors)

    def test_check_R12_passes(self):
        """R12：当前代码库 models.py 的 __tablename__ 与 TABLE_DEFINITIONS 一致。"""
        errors = check_R12()
        assert errors == [], "R12 violations found:\n  " + "\n  ".join(errors)

    def test_check_R13_passes(self):
        """R13：当前代码库所有 DAO 类在 CacheManager.__init__ 中实例化。"""
        errors = check_R13()
        assert errors == [], "R13 violations found:\n  " + "\n  ".join(errors)

    def test_check_R14_passes(self):
        """R14：当前代码库所有策略子类使用 @register_strategy 装饰器。"""
        errors = check_R14()
        assert errors == [], "R14 violations found:\n  " + "\n  ".join(errors)

    def test_check_R15_passes(self):
        """R15：当前代码库所有单例类使用 @register_singleton 装饰器。"""
        errors = check_R15()
        assert errors == [], "R15 violations found:\n  " + "\n  ".join(errors)

    def test_check_R15_detects_unregistered_module_singleton(self, tmp_path, monkeypatch):
        """R15（G19 扩展）：_instance + 公开访问器的未注册单例应被检出。"""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        (services_dir / "test_mod.py").write_text(
            "class FactSoftSingleton:\n"
            "    _instance = None\n"
            "    @classmethod\n"
            "    def get_instance(cls):\n"
            "        return cls._instance\n",
            encoding="utf-8",
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R15()
        assert any("FactSoftSingleton" in e for e in errors), "module-level singleton should be flagged:\n" + "\n".join(
            errors
        )

    def test_check_R15_not_a_singleton_marker_exempts(self, tmp_path, monkeypatch):
        """R15（G19 豁免）：# not-a-singleton: <原因> 标记类不被误报。"""
        services_dir = tmp_path / "services"
        services_dir.mkdir()
        (services_dir / "test_mod.py").write_text(
            "# not-a-singleton: 常量持有者，_instance 为普通类属性\n"
            "class ConstantsHolder:\n"
            "    _instance = {}\n"
            "    @classmethod\n"
            "    def get_constants(cls):\n"
            "        return cls._instance\n",
            encoding="utf-8",
        )
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        errors = check_redlines.check_R15()
        assert not any("ConstantsHolder" in e for e in errors), "not-a-singleton marker should exempt:\n" + "\n".join(
            errors
        )

    def test_check_R16_passes(self):
        """R16（部分）：当前代码库 ViewModel __init__ 无未豁免的已注册单例构造。"""
        errors = check_R16_vm_init_singleton_construction()
        assert errors == [], "R16 (VM singleton construction) violations found:\n  " + "\n  ".join(errors)

    def test_main_returns_zero(self, full_repo_main):
        """脚本 main() 在当前代码库状态下应返回 0（全部通过）。"""
        exit_code, _ = full_repo_main
        assert exit_code == 0, "check_redlines.py main() should return 0 when all checks pass"


# ============================================================================
# 扫描输入失败关闭（ScanInputError / main 返回 1）
# ============================================================================


class TestScanInputFailClosed:
    """扫描输入不可用时必须失败关闭：不得把「检查未完成」当作「无问题」输出 PASS。"""

    def test_parse_module_bad_syntax_raises(self, tmp_path):
        """语法错误文件抛 ScanInputError，消息含文件名与异常类型。"""
        bad = tmp_path / "bad.py"
        bad.write_text("def broken(:\n", encoding="utf-8")
        with pytest.raises(ScanInputError) as excinfo:
            _parse_module(bad)
        assert "bad.py" in str(excinfo.value)
        assert "SyntaxError" in str(excinfo.value)

    def test_parse_module_empty_module_ok(self, tmp_path):
        """合法空模块正常返回 ast.Module（不误判为失败）。"""
        empty = tmp_path / "empty.py"
        empty.write_text("", encoding="utf-8")
        assert isinstance(_parse_module(empty), ast.Module)

    def test_parse_module_invalid_utf8_raises(self, tmp_path):
        """非法 UTF-8 编码文件抛 ScanInputError，异常类型为 UnicodeDecodeError。"""
        bad = tmp_path / "bad_encoding.py"
        bad.write_bytes(b"\xff\xfe\x00def f():\n    pass\n")
        with pytest.raises(ScanInputError) as excinfo:
            _parse_module(bad)
        assert "UnicodeDecodeError" in str(excinfo.value)

    def test_ast_cache_is_run_scoped_not_global(self, tmp_path):
        """AST 缓存只活在单次扫描上下文内（P0-3 / R7）。

        无上下文时 ``_parse_module`` 必须每次重新解析（保持纯函数语义）；进入
        ``_scan_context()`` 后同一文件只解析一次；退出上下文后缓存必须释放——否则同一
        进程里 monkeypatch ``ROOT`` 的用例会读到上一次扫描的 AST（R7 测试状态污染）。
        """
        import check_redlines as module

        target = tmp_path / "sample.py"
        target.write_text("X = 1\n", encoding="utf-8")
        first = module._parse_module(target)
        target.write_text("Y = 2\n", encoding="utf-8")
        assert module._parse_module(target) is not first, "无扫描上下文时不得复用 AST（纯函数语义）"

        with module._scan_context():
            cached = module._parse_module(target)
            assert module._parse_module(target) is cached, "扫描上下文内同一文件应只解析一次"

        target.write_text("Z = 3\n", encoding="utf-8")
        with module._scan_context():
            assert module._parse_module(target) is not cached, "上下文退出后缓存必须释放（不得跨运行串味）"

    def test_main_returns_1_when_key_files_missing(self, tmp_path, monkeypatch):
        """关键文件（models.py / data_dictionary.py）缺失时 main 返回 1 且不打印 PASS。"""
        import check_redlines as module

        monkeypatch.setattr(module, "ROOT", tmp_path)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            assert module.main() == 1
        assert "红线扫描未完成" in err.getvalue()
        assert "[PASS]" not in out.getvalue()

    def test_main_returns_1_when_key_file_undecodable(self, tmp_path, monkeypatch):
        """关键文件编码损坏时 main 返回 1 且不打印 PASS。"""
        import check_redlines as module

        models_dir = tmp_path / "data" / "persistence"
        models_dir.mkdir(parents=True)
        (models_dir / "models.py").write_bytes(b"\xff\xfe not utf-8\n")
        (tmp_path / "data" / "data_dictionary.py").write_text("TABLE_DEFINITIONS = {}\n", encoding="utf-8")

        monkeypatch.setattr(module, "ROOT", tmp_path)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            assert module.main() == 1
        assert "红线扫描未完成" in err.getvalue()
        assert "UnicodeDecodeError" in err.getvalue()
        assert "[PASS]" not in out.getvalue()

    def test_check_R22_raises_when_watermark_prefixes_missing(self, tmp_path, monkeypatch):
        """constants.py 存在但缺少 WATERMARK_KEY_PREFIXES 时 check_R22 抛 ScanInputError。"""
        import check_redlines as module

        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "constants.py").write_text("OTHER_CONST = 1\n", encoding="utf-8")
        monkeypatch.setattr(module, "ROOT", tmp_path)
        with pytest.raises(ScanInputError) as excinfo:
            module.check_R22()
        assert "WATERMARK_KEY_PREFIXES" in str(excinfo.value)

    def test_main_returns_1_when_watermark_prefixes_empty(self, tmp_path, monkeypatch):
        """WATERMARK_KEY_PREFIXES 缺失/为空时 main 返回 1 且不打印 PASS。

        用 tmp_path 最小仓库（仅 R12/R13/R22 必需输入）走真实解析路径，避免为验证
        「空白名单必须失败关闭」而全仓扫描一遍（P0-3）。
        """
        import check_redlines as module

        data_dir = tmp_path / "data"
        (data_dir / "persistence").mkdir(parents=True)
        (data_dir / "persistence" / "models.py").write_text("", encoding="utf-8")
        (data_dir / "data_dictionary.py").write_text("TABLE_DEFINITIONS = {}\n", encoding="utf-8")
        (data_dir / "cache").mkdir()
        (data_dir / "cache" / "cache_manager.py").write_text("", encoding="utf-8")
        (data_dir / "constants.py").write_text("WATERMARK_KEY_PREFIXES = ()\n", encoding="utf-8")

        monkeypatch.setattr(module, "ROOT", tmp_path)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            assert module.main() == 1
        assert "红线扫描未完成" in err.getvalue()
        assert "WATERMARK_KEY_PREFIXES" in err.getvalue()
        assert "[PASS]" not in out.getvalue()


# ============================================================================
# GBK 编码兼容性测试（Windows PYTHONIOENCODING=gbk 兜底）
# ============================================================================


class TestGBKEncodingCompatibility:
    """验证脚本在 GBK 编码环境下不会触发 UnicodeEncodeError。

    Windows 环境下 PYTHONIOENCODING=gbk 时，emoji（❌✅）输出会触发
    UnicodeEncodeError，导致 pre-commit hook 异常退出。脚本应将输出改为
    纯 ASCII（如 [PASS]/[FAIL]），并在入口处 reconfigure sys.stdout 兜底。
    """

    def test_no_unicode_error_under_gbk(self, tmp_path):
        """PYTHONIOENCODING=gbk 下运行脚本，应无 UnicodeEncodeError 且退出码正确。

        把入口脚本与其同目录依赖复制进 tmp_path 最小仓库（ROOT 由脚本位置推导），使
        编码兜底验证不再对全仓做完整扫描（原用例单跑 40~60s，P0-3）；测的仍是真实
        ``__main__`` 入口的 stdout/stderr reconfigure 行为。
        """
        scripts_dst = tmp_path / "scripts"
        scripts_dst.mkdir()
        for name in ("check_redlines.py", "prototype_business_redlines.py", "ratchet_common.py"):
            shutil.copy2(ROOT / "scripts" / name, scripts_dst / name)
        data_dir = tmp_path / "data"
        (data_dir / "persistence").mkdir(parents=True)
        (data_dir / "persistence" / "models.py").write_text("", encoding="utf-8")
        (data_dir / "data_dictionary.py").write_text("TABLE_DEFINITIONS = {}\n", encoding="utf-8")
        (data_dir / "cache").mkdir()
        (data_dir / "cache" / "cache_manager.py").write_text("", encoding="utf-8")
        (data_dir / "constants.py").write_text('WATERMARK_KEY_PREFIXES = ("checkpoint:",)\n', encoding="utf-8")
        # 存量基线为必读输入（缺失即 exit 2，fail-closed）：最小仓库同样需要一份合法基线
        _write_test_baseline(tmp_path)

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "gbk"
        result = subprocess.run(
            [sys.executable, str(scripts_dst / "check_redlines.py")],
            capture_output=True,
            env=env,
            cwd=tmp_path,
            # 最小仓库只含数个文件，超时仅守护「脚本能跑完」，不是性能断言。
            timeout=180,
            check=False,
        )
        # 退出码符合检查结果（最小仓库应通过所有检查，退出码为 0）
        assert result.returncode == 0, (
            f"expected exit 0, got {result.returncode}\nstdout: {result.stdout!r}\nstderr: {result.stderr!r}"
        )
        # 不应有 UnicodeEncodeError（emoji 输出在 GBK 下会触发）
        combined = result.stdout + result.stderr
        assert b"UnicodeEncodeError" not in combined, (
            f"UnicodeEncodeError detected under GBK encoding\nstdout: {result.stdout!r}\nstderr: {result.stderr!r}"
        )


# ============================================================================
# R_no_bare_ft_colors_in_ui 纯函数测试 (P1-2 #54)
# ============================================================================


class TestRNoBareFtColorsPureFunction:
    """R_no_bare_ft_colors_in_ui 纯函数测试: 灰阶/Layer1/裸色值/装饰色豁免分类逻辑。"""

    def _check(self, code: str, source_path: Path) -> tuple[list[str], list[str]]:
        tree = ast.parse(code)
        return _check_R_no_bare_ft_colors_in_tree(tree, source_path)

    def _ui_path(self, rel: str) -> Path:
        """构造 ROOT 下 ui/ 路径 (用于 rel 计算)。"""
        return ROOT / rel

    def test_layer1_surface_not_flagged(self):
        """Layer 1 语义 token ft.Colors.SURFACE 完全放行 (error/warning 均为空)。"""
        code = "x = ft.Colors.SURFACE\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert warns == []

    def test_layer1_on_surface_not_flagged(self):
        """Layer 1 语义 token ft.Colors.ON_SURFACE 完全放行。"""
        code = "x = ft.Colors.ON_SURFACE\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert warns == []

    def test_layer1_primary_not_flagged(self):
        """Layer 1 语义 token ft.Colors.PRIMARY 完全放行。"""
        code = "x = ft.Colors.PRIMARY\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert warns == []

    def test_layer1_error_not_flagged(self):
        """Layer 1 语义 token ft.Colors.ERROR 完全放行。"""
        code = "x = ft.Colors.ERROR\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert warns == []

    def test_grayscale_grey_only_warning(self):
        """灰阶色 ft.Colors.GREY 仅 warning, 不进入 error (不阻断)。"""
        code = "x = ft.Colors.GREY\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert len(warns) == 1
        assert "GREY" in warns[0]

    def test_grayscale_white_only_warning(self):
        """灰阶色 ft.Colors.WHITE 仅 warning。"""
        code = "x = ft.Colors.WHITE\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert len(warns) == 1
        assert "WHITE" in warns[0]

    def test_grayscale_black_only_warning(self):
        """灰阶色 ft.Colors.BLACK 仅 warning。"""
        code = "x = ft.Colors.BLACK\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert len(warns) == 1
        assert "BLACK" in warns[0]

    def test_grayscale_transparent_only_warning(self):
        """灰阶色 ft.Colors.TRANSPARENT 仅 warning。"""
        code = "x = ft.Colors.TRANSPARENT\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert len(warns) == 1
        assert "TRANSPARENT" in warns[0]

    def test_bare_red_intercepted_as_error(self):
        """裸色值 ft.Colors.RED 必须进入 error (非零退出)。"""
        code = "x = ft.Colors.RED\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "RED" in errs[0]
        assert "R_no_bare_ft_colors_in_ui" in errs[0]
        assert warns == []

    def test_bare_green_intercepted_as_error(self):
        """裸色值 ft.Colors.GREEN 必须进入 error。"""
        code = "x = ft.Colors.GREEN\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "GREEN" in errs[0]

    def test_bare_blue_intercepted_as_error(self):
        """裸色值 ft.Colors.BLUE 必须进入 error。"""
        code = "x = ft.Colors.BLUE\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "BLUE" in errs[0]

    def test_bare_red_400_intercepted_as_error(self):
        """裸色值 ft.Colors.RED_400 必须进入 error (startup_views L180 场景)。"""
        code = "x = ft.Colors.RED_400\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "RED_400" in errs[0]

    def test_bare_purple_intercepted_as_error(self):
        """裸色值 ft.Colors.PURPLE 必须进入 error (非 settings_tabs 目录)。"""
        code = "x = ft.Colors.PURPLE\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "PURPLE" in errs[0]

    def test_bare_yellow_intercepted_as_error(self):
        """裸色值 ft.Colors.YELLOW 必须进入 error。"""
        code = "x = ft.Colors.YELLOW\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "YELLOW" in errs[0]

    def test_bare_orange_intercepted_as_error(self):
        """裸色值 ft.Colors.ORANGE 必须进入 error (非 settings_tabs 目录)。"""
        code = "x = ft.Colors.ORANGE\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "ORANGE" in errs[0]

    def test_bare_teal_intercepted_as_error(self):
        """裸色值 ft.Colors.TEAL 必须进入 error (非 settings_tabs 目录)。"""
        code = "x = ft.Colors.TEAL\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "TEAL" in errs[0]

    def test_bare_cyan_intercepted_as_error(self):
        """裸色值 ft.Colors.CYAN 必须进入 error。"""
        code = "x = ft.Colors.CYAN\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "CYAN" in errs[0]

    def test_bare_indigo_intercepted_as_error(self):
        """裸色值 ft.Colors.INDIGO 必须进入 error (非 settings_tabs 目录)。"""
        code = "x = ft.Colors.INDIGO\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "INDIGO" in errs[0]

    def test_settings_tabs_decorative_blue_only_warning(self):
        """settings_tabs/ 目录下装饰色 ft.Colors.BLUE 仅 warning (icon_color 场景豁免)。"""
        code = "x = ft.Colors.BLUE\n"
        errs, warns = self._check(code, self._ui_path("ui/views/settings_tabs/system_tab.py"))
        assert errs == []
        assert len(warns) == 1
        assert "BLUE" in warns[0]
        assert "settings_tabs icon_color" in warns[0]

    def test_settings_tabs_decorative_purple_only_warning(self):
        """settings_tabs/ 目录下装饰色 ft.Colors.PURPLE 仅 warning。"""
        code = "x = ft.Colors.PURPLE\n"
        errs, warns = self._check(code, self._ui_path("ui/views/settings_tabs/system_tab.py"))
        assert errs == []
        assert len(warns) == 1
        assert "PURPLE" in warns[0]

    def test_settings_tabs_decorative_indigo_only_warning(self):
        """settings_tabs/ 目录下装饰色 ft.Colors.INDIGO 仅 warning。"""
        code = "x = ft.Colors.INDIGO\n"
        errs, warns = self._check(code, self._ui_path("ui/views/settings_tabs/system_tab.py"))
        assert errs == []
        assert len(warns) == 1
        assert "INDIGO" in warns[0]

    def test_settings_tabs_decorative_orange_only_warning(self):
        """settings_tabs/ 目录下装饰色 ft.Colors.ORANGE 仅 warning。"""
        code = "x = ft.Colors.ORANGE\n"
        errs, warns = self._check(code, self._ui_path("ui/views/settings_tabs/system_tab.py"))
        assert errs == []
        assert len(warns) == 1
        assert "ORANGE" in warns[0]

    def test_settings_tabs_decorative_teal_only_warning(self):
        """settings_tabs/ 目录下装饰色 ft.Colors.TEAL 仅 warning。"""
        code = "x = ft.Colors.TEAL\n"
        errs, warns = self._check(code, self._ui_path("ui/views/settings_tabs/system_tab.py"))
        assert errs == []
        assert len(warns) == 1
        assert "TEAL" in warns[0]

    def test_settings_tabs_red_still_intercepted(self):
        """settings_tabs/ 目录下 ft.Colors.RED 仍拦截 (RED 非装饰色, 应改 ERROR)。"""
        code = "x = ft.Colors.RED\n"
        errs, warns = self._check(code, self._ui_path("ui/views/settings_tabs/system_tab.py"))
        assert len(errs) == 1
        assert "RED" in errs[0]
        assert warns == []

    def test_settings_tabs_green_still_intercepted(self):
        """settings_tabs/ 目录下 ft.Colors.GREEN 仍拦截 (GREEN 非装饰色, 应改 SUCCESS)。"""
        code = "x = ft.Colors.GREEN\n"
        errs, warns = self._check(code, self._ui_path("ui/views/settings_tabs/system_tab.py"))
        assert len(errs) == 1
        assert "GREEN" in errs[0]

    def test_non_ft_colors_attribute_not_flagged(self):
        """非 ft.Colors.X 表达式不应被检测 (如 ft.Icons.X)。"""
        code = "x = ft.Icons.RED\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert warns == []

    def test_module_attribute_not_flagged(self):
        """非 ft 模块的 Colors.X 不应被检测 (如 other.Colors.RED)。"""
        code = "x = other.Colors.RED\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert warns == []

    def test_multiple_violations_count_correctly(self):
        """多个违规按出现次数计数 (每个 ft.Colors.X 一个 error)。"""
        code = "x = ft.Colors.RED\ny = ft.Colors.GREEN\nz = ft.Colors.BLUE\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 3
        assert warns == []

    # ------------------------------------------------------------------
    # OBS-6: ast.IfExp hasattr + hex fallback 模式检测
    # ------------------------------------------------------------------

    def test_hasattr_hex_fallback_warning(self):
        """OBS-6: ``X if hasattr(...) else '#888888'`` 模式 → warning (不阻断)."""
        code = "color = AppColors.TEXT_TERTIARY if hasattr(AppColors, 'TEXT_TERTIARY') else '#888888'\n"
        errs, warns = self._check(code, self._ui_path("ui/components/datatable2_table.py"))
        assert errs == []
        assert len(warns) == 1
        assert "hasattr + hex fallback" in warns[0]
        assert "#888888" in warns[0]

    def test_hasattr_non_hex_fallback_not_flagged(self):
        """OBS-6: hasattr + 非 hex 字符串 fallback 不应被检测 (避免误报)."""
        code = "name = obj.name if hasattr(obj, 'name') else 'unknown'\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert warns == []

    def test_hex_fallback_without_hasattr_not_flagged(self):
        """OBS-6: 非 hasattr 的 ternary + hex fallback 不应被检测 (避免误报)."""
        # 例: condition 直接为 bool 表达式 (非 hasattr 调用)
        code = "color = '#FF0000' if use_red else '#00FF00'\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert warns == []

    def test_hasattr_hex_fallback_does_not_block_main(self):
        """OBS-6: hasattr + hex fallback 为 warning, 不进 errors (main 退出码仍 0)."""
        code = "color = AppColors.X if hasattr(AppColors, 'X') else '#abcdef'\n"
        errs, warns = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []
        assert len(warns) == 1


# ============================================================================
# R_no_bare_ft_colors_in_ui 辅助函数测试
# ============================================================================


class TestIsSettingsTabsDir:
    """_is_settings_tabs_dir: 判断文件是否位于 ui/views/settings_tabs/ 目录下。"""

    def test_system_tab_returns_true(self):
        assert _is_settings_tabs_dir(ROOT / "ui" / "views" / "settings_tabs" / "system_tab.py") is True

    def test_data_source_tab_returns_true(self):
        assert _is_settings_tabs_dir(ROOT / "ui" / "views" / "settings_tabs" / "data_source_tab.py") is True

    def test_other_views_returns_false(self):
        assert _is_settings_tabs_dir(ROOT / "ui" / "views" / "data_view.py") is False

    def test_components_returns_false(self):
        assert _is_settings_tabs_dir(ROOT / "ui" / "components" / "news_feed.py") is False

    def test_non_ui_returns_false(self):
        assert _is_settings_tabs_dir(ROOT / "scripts" / "check_redlines.py") is False


# ============================================================================
# R_no_bare_ft_colors_in_ui 集成测试 (当前代码库契约)
# ============================================================================


class TestRNoBareFtColorsIntegration:
    """R_no_bare_ft_colors_in_ui 集成测试: 当前代码库契约守护。

    验证当前 UI 层无裸 ft.Colors.<拦截名单色值> 引用 (RED/RED_400/GREEN/BLUE 等)。
    装饰色豁免 (settings_tabs icon_color) 与灰阶色 warning 不影响 main() 退出码 0。
    """

    def test_check_R_no_bare_ft_colors_in_ui_passes(self):
        """R_no_bare_ft_colors_in_ui: 当前代码库无裸色值 (errors 为空)。"""
        errors = check_R_no_bare_ft_colors_in_ui()
        assert errors == [], "R_no_bare_ft_colors_in_ui violations:\n  " + "\n  ".join(errors)

    def test_main_returns_zero_with_bare_color_check(self, full_repo_main):
        """main() 包含 R_no_bare_ft_colors_in_ui 检查后仍应返回 0 (当前代码库合规)。"""
        exit_code, _ = full_repo_main
        assert exit_code == 0


# ============================================================================
# R_no_bare_font_size_in_ui 纯函数测试
# ============================================================================


class TestRNoBareFontSizePureFunction:
    """R_no_bare_font_size_in_ui 纯函数测试: ft.Text/ft.TextStyle size= 裸数值拦截分类逻辑。

    规则：`ft.Text(size=13)` / `ft.TextStyle(size=20)` 等 size 为 int 字面量 → 违规 (error)，
    必须改为 `size=AppStyles.FONT_SIZE_*` token。
    放行：size 为变量名、AppStyles.FONT_SIZE_* 属性引用、或非 int 字面量表达式。
    """

    def _check(self, code: str, source_path: Path) -> list[str]:
        tree = ast.parse(code)
        return _check_R_no_bare_font_size_in_tree(tree, source_path)

    def _ui_path(self, rel: str) -> Path:
        """构造 ROOT 下 ui/ 路径 (用于 rel 计算)。"""
        return ROOT / rel

    def test_text_bare_int_flagged(self):
        """ft.Text(size=13) 硬编码字号 → error。"""
        code = "t = ft.Text('hello', size=13)\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "R_no_bare_font_size_in_ui" in errs[0]
        assert "size=13" in errs[0]

    def test_text_xl_int_flagged(self):
        """ft.Text(size=24) 硬编码页面主标题字号 → error (历史 Issue #445 根因场景)。"""
        code = "t = ft.Text('page title', size=24)\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "size=24" in errs[0]

    def test_text_style_bare_int_flagged(self):
        """ft.TextStyle(size=20) 硬编码字号 → error。"""
        code = "s = ft.TextStyle(size=20)\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "size=20" in errs[0]

    def test_token_attribute_not_flagged(self):
        """size=AppStyles.FONT_SIZE_BODY 属性引用 → 放行。"""
        code = "t = ft.Text('body', size=AppStyles.FONT_SIZE_BODY)\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []

    def test_token_variable_not_flagged(self):
        """size 为变量名 → 放行。"""
        code = "size = 13\nt = ft.Text('body', size=size)\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []

    def test_non_ft_control_not_flagged(self):
        """非 ft.Text/ft.TextStyle 的 size 参数 → 放行 (如 button.height 无关)。"""
        code = "b = ft.Button(width=13)\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []

    def test_other_module_text_not_flagged(self):
        """非 ft 模块的 Text 调用 → 放行 (如 other.Text(size=13))。"""
        code = "t = other.Text('x', size=13)\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []

    def test_positional_size_not_flagged(self):
        """size 作为位置参数 → 放行 (规则仅匹配 size= 关键字)。"""
        code = "t = ft.Text('x', 13)\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []

    def test_multiple_text_one_error(self):
        """单个 ft.Text 仅报一个 error (一个控件一个违规)。"""
        code = "t = ft.Text('x', size=12)\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1

    def test_multiple_controls_count_correctly(self):
        """多个违规按控件数计数。"""
        code = "a = ft.Text('a', size=11)\nb = ft.TextStyle(size=12)\nc = ft.Text('c')\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 2

    def test_string_size_not_flagged(self):
        """size 为字符串 (如 'bold') → 放行 (非 int 字面量)。"""
        code = "t = ft.Text('x', size='inherit')\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []

    def test_bool_size_not_flagged(self):
        """size=True/False → 放行 (bool 是 int 子类但无字号语义，排除避免误报)。"""
        code = "t = ft.Text('x', size=True)\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []

    def test_float_size_not_flagged(self):
        """size=13.5 (float) → 放行 (仅拦截 int，float 实践中不使用)。"""
        code = "t = ft.Text('x', size=13.5)\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []

    def test_text_size_keyword_not_flagged(self):
        """text_size=13 (非 size= 关键字) → 放行 (检查器仅守护 size= 关键字)。"""
        code = "d = ft.Dropdown(text_size=13)\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert errs == []

    def test_nested_text_in_container_detected(self):
        """嵌套在容器中的 ft.Text(size=13) → 仍被检测 (ast.walk 遍历所有节点)。"""
        code = "c = ft.Column([ft.Text('x', size=13)])\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "size=13" in errs[0]

    def test_textstyle_inside_text_detected(self):
        """ft.Text(style=ft.TextStyle(size=20)) 双层嵌套 → TextStyle 被检测。"""
        code = "t = ft.Text('x', style=ft.TextStyle(size=20))\n"
        errs = self._check(code, self._ui_path("ui/views/foo.py"))
        assert len(errs) == 1
        assert "size=20" in errs[0]
        assert "TextStyle" in errs[0]


# ============================================================================
# R_no_bare_font_size_in_ui 集成测试 (当前代码库契约)
# ============================================================================


class TestRNoBareFontSizeIntegration:
    """R_no_bare_font_size_in_ui 集成测试: 当前代码库契约守护。

    验证当前 UI 层无 ft.Text/ft.TextStyle 硬编码字号数值 (必须用 AppStyles.FONT_SIZE_* token)。
    """

    def test_check_R_no_bare_font_size_in_ui_passes(self):
        """R_no_bare_font_size_in_ui: 当前代码库无裸字号数值 (errors 为空)。"""
        errors = check_R_no_bare_font_size_in_ui()
        assert errors == [], "R_no_bare_font_size_in_ui violations:\n  " + "\n  ".join(errors)

    def test_main_returns_zero_with_font_size_check(self, full_repo_main):
        """main() 包含 R_no_bare_font_size_in_ui 检查后仍应返回 0 (当前代码库合规)。"""
        exit_code, _ = full_repo_main
        assert exit_code == 0


# ============================================================================
# R_lazy_import_whitelist 纯函数测试 (review01-A2-2)
# ============================================================================


class TestLazyImportWhitelist:
    """review01-A2-2: 禁止方向的函数体内跨层 import 必须带 # lazy-import: 注释。

    覆盖场景：
    - utils 层函数体内跨层 import（data/services）无注释 → 报错
    - 带 # lazy-import: 注释 → 通过
    - 模块级跨层 import（非函数体内）→ 不报
    - if TYPE_CHECKING: 块内跨层 import → 豁免
    - 合法方向（services → data）→ 不报
    - import 多行化（ruff format 后注释落末行）→ 按行范围检测
    """

    def _mk(self, tmp_path, monkeypatch, layer: str, filename: str, content: str):
        """构造 layer/<filename> 文件并 monkeypatch ROOT，返回 (errors)。"""
        layer_dir = tmp_path / layer
        layer_dir.mkdir(parents=True, exist_ok=True)
        (layer_dir / filename).write_text(content, encoding="utf-8")
        import check_redlines

        monkeypatch.setattr(check_redlines, "ROOT", tmp_path)
        return check_redlines.check_R_lazy_import_whitelist()

    def test_function_body_cross_layer_import_without_marker_flagged(self, tmp_path, monkeypatch):
        """utils 层函数体内 import data 无 lazy-import 注释 → 报错。"""
        errors = self._mk(
            tmp_path,
            monkeypatch,
            "utils",
            "bad.py",
            "def f():\n    from data.data_processor import DataProcessor\n    return DataProcessor()\n",
        )
        assert len(errors) == 1
        assert "lazy-import" in errors[0]
        assert "utils/bad.py:2" in errors[0]

    def test_function_body_cross_layer_import_with_marker_ok(self, tmp_path, monkeypatch):
        """utils 层函数体内 import services 带 lazy-import 注释 → 通过。"""
        errors = self._mk(
            tmp_path,
            monkeypatch,
            "utils",
            "ok.py",
            "def f():\n    from services.task_manager import TaskManager  # lazy-import: 打破循环\n    return TaskManager()\n",
        )
        assert errors == []

    def test_module_level_cross_layer_import_not_flagged(self, tmp_path, monkeypatch):
        """模块级跨层 import（非函数体内）→ 不报（import-linter "R1: utils must not import business layers" 契约已守护）。"""
        errors = self._mk(
            tmp_path,
            monkeypatch,
            "utils",
            "mod.py",
            "from data.data_processor import DataProcessor\n\ndef f():\n    return 1\n",
        )
        assert errors == []

    def test_type_checking_block_exempt(self, tmp_path, monkeypatch):
        """if TYPE_CHECKING: 块内跨层 import → 豁免（仅类型检查，非运行时依赖）。"""
        errors = self._mk(
            tmp_path,
            monkeypatch,
            "services",
            "tc.py",
            "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from strategies.ai_strategy import AISelectionStrategy\n\ndef f() -> None:\n    return None\n",
        )
        assert errors == []

    def test_legal_direction_not_flagged(self, tmp_path, monkeypatch):
        """合法方向（services 层函数内 import data）→ 不报（services → data 属合法依赖）。"""
        errors = self._mk(
            tmp_path,
            monkeypatch,
            "services",
            "legal.py",
            "async def f():\n    from data.data_processor import DataProcessor\n    return DataProcessor()\n",
        )
        assert errors == []

    def test_multiline_import_marker_on_end_line(self, tmp_path, monkeypatch):
        """ruff format 多行化 import 后注释落在末行 → 按 [lineno, end_lineno] 范围检测。"""
        content = (
            "def f():\n"
            "    from data.persistence.db_config_service import (\n"
            "        DatabaseConfigService,\n"
            "    )  # lazy-import: 打破循环依赖\n"
            "    return DatabaseConfigService()\n"
        )
        errors = self._mk(tmp_path, monkeypatch, "utils", "multi.py", content)
        assert errors == []

    def test_multiline_import_without_marker_flagged(self, tmp_path, monkeypatch):
        """ruff format 多行化 import 且无 lazy-import 注释 → 报错。"""
        content = (
            "def f():\n"
            "    from data.persistence.db_config_service import (\n"
            "        DatabaseConfigService,\n"
            "    )\n"
            "    return DatabaseConfigService()\n"
        )
        errors = self._mk(tmp_path, monkeypatch, "utils", "multi_bad.py", content)
        assert len(errors) == 1
        assert "multi_bad.py" in errors[0]

    def test_import_multi_alias_targets(self, tmp_path, monkeypatch):
        """from services import a, b（多别名 import）→ 目标模块 'services' 命中禁止方向。"""
        errors = self._mk(
            tmp_path,
            monkeypatch,
            "utils",
            "multi_alias.py",
            "def f():\n    from services import a, b\n    return a\n",
        )
        assert len(errors) == 1
        assert "services" in errors[0]

    def test_import_after_nested_function_flagged(self, tmp_path, monkeypatch):
        """外层函数先定义内层函数，随后的禁止方向 import 仍属函数体内 → 报错。"""
        content = (
            "def outer():\n"
            "    def inner():\n"
            "        return 1\n"
            "    from data.data_processor import DataProcessor\n"
            "    return DataProcessor()\n"
        )
        errors = self._mk(tmp_path, monkeypatch, "utils", "nested.py", content)
        assert len(errors) == 1
        assert "nested.py:4" in errors[0]

    def test_async_import_after_nested_function_flagged(self, tmp_path, monkeypatch):
        """异步外层函数定义内层函数后，后续禁止方向 import 仍属函数体内 → 报错。"""
        content = (
            "async def outer():\n"
            "    async def inner():\n"
            "        return 1\n"
            "    from services.task_manager import TaskManager\n"
            "    return TaskManager()\n"
        )
        errors = self._mk(tmp_path, monkeypatch, "utils", "nested_async.py", content)
        assert len(errors) == 1
        assert "nested_async.py:4" in errors[0]

    def test_import_after_nested_function_legal_direction_ok(self, tmp_path, monkeypatch):
        """嵌套函数之后的合法方向 import → 不报。"""
        content = (
            "def outer():\n"
            "    def inner():\n"
            "        return 1\n"
            "    from data.data_processor import DataProcessor\n"
            "    return DataProcessor()\n"
        )
        errors = self._mk(tmp_path, monkeypatch, "services", "legal_nested.py", content)
        assert errors == []

    def test_import_after_nested_function_with_marker_ok(self, tmp_path, monkeypatch):
        """嵌套函数之后的禁止方向 import 带 lazy-import 注释 → 不报。"""
        content = (
            "def outer():\n"
            "    def inner():\n"
            "        return 1\n"
            "    from data.data_processor import DataProcessor  # lazy-import: 打破循环\n"
            "    return DataProcessor()\n"
        )
        errors = self._mk(tmp_path, monkeypatch, "utils", "nested_marked.py", content)
        assert errors == []

    def test_type_checking_else_runtime_import_flagged(self, tmp_path, monkeypatch):
        """if TYPE_CHECKING 的 else 分支属运行期代码 → 报错（仅 body 豁免）。"""
        content = (
            "from typing import TYPE_CHECKING\n"
            "\n"
            "def f() -> None:\n"
            "    if TYPE_CHECKING:\n"
            "        from strategies.ai_strategy import AISelectionStrategy\n"
            "    else:\n"
            "        from strategies.ai_strategy import AISelectionStrategy\n"
        )
        errors = self._mk(tmp_path, monkeypatch, "services", "tc_else.py", content)
        assert len(errors) == 1
        assert "tc_else.py:7" in errors[0]

    def test_import_after_type_checking_block_flagged(self, tmp_path, monkeypatch):
        """TYPE_CHECKING 块内不报，块结束后的函数体内 import → 报错。"""
        content = (
            "from typing import TYPE_CHECKING\n"
            "\n"
            "def f() -> None:\n"
            "    if TYPE_CHECKING:\n"
            "        from strategies.ai_strategy import AISelectionStrategy\n"
            "    from data.data_processor import DataProcessor\n"
            "    return None\n"
        )
        errors = self._mk(tmp_path, monkeypatch, "utils", "tc_then_import.py", content)
        assert len(errors) == 1
        assert "tc_then_import.py:6" in errors[0]

    def test_module_level_import_after_nested_function_not_flagged(self, tmp_path, monkeypatch):
        """嵌套函数结束后的模块级（函数外）import → 不报（非函数体内）。"""
        content = (
            "def outer():\n"
            "    def inner():\n"
            "        return 1\n"
            "    return inner()\n"
            "\n"
            "from data.data_processor import DataProcessor\n"
        )
        errors = self._mk(tmp_path, monkeypatch, "utils", "after_func.py", content)
        assert errors == []

    def test_type_checking_body_in_function_exempt(self, tmp_path, monkeypatch):
        """函数体内 if TYPE_CHECKING 的 body import → 豁免（仅类型检查）。"""
        content = (
            "from typing import TYPE_CHECKING\n"
            "\n"
            "def f() -> None:\n"
            "    if TYPE_CHECKING:\n"
            "        from strategies.ai_strategy import AISelectionStrategy\n"
            "    return None\n"
        )
        errors = self._mk(tmp_path, monkeypatch, "services", "tc_body_in_func.py", content)
        assert errors == []

    def test_nested_type_checking_restores_outer_state(self, tmp_path, monkeypatch):
        """嵌套 TYPE_CHECKING 结束后恢复外层状态：外层 body 仍豁免，外层结束后恢复检测。"""
        content = (
            "from typing import TYPE_CHECKING\n"
            "\n"
            "def f() -> None:\n"
            "    if TYPE_CHECKING:\n"
            "        if TYPE_CHECKING:\n"
            "            from strategies.ai_strategy import AISelectionStrategy\n"
            "        from data.data_processor import DataProcessor\n"
            "    from services.task_manager import TaskManager\n"
            "    return None\n"
        )
        errors = self._mk(tmp_path, monkeypatch, "utils", "tc_nested.py", content)
        assert len(errors) == 1
        assert "tc_nested.py:8" in errors[0]


class TestNoComponentRenderSideEffects:
    """UIX-10: 声明式组件顶层渲染期副作用检查测试。"""

    def test_component_top_level_logger_flagged(self, tmp_path):
        from scripts.check_redlines import _check_no_render_side_effects_in_tree

        code = (
            "import flet as ft\n"
            "import logging\n"
            "logger = logging.getLogger(__name__)\n\n"
            "@ft.component\n"
            "def MyView():\n"
            '    logger.info("rendering")\n'
            "    return ft.Text('hello')\n"
        )
        tree = ast.parse(code)
        file_path = tmp_path / "my_view.py"
        errors = _check_no_render_side_effects_in_tree(tree, file_path)
        assert len(errors) == 1
        assert "UI 渲染期副作用" in errors[0]
        assert "logger.info" in errors[0]

    def test_component_top_level_print_flagged(self, tmp_path):
        from scripts.check_redlines import _check_no_render_side_effects_in_tree

        code = "import flet as ft\n\n@ft.component\ndef MyView():\n    print(\"debug\")\n    return ft.Text('hello')\n"
        tree = ast.parse(code)
        file_path = tmp_path / "my_view.py"
        errors = _check_no_render_side_effects_in_tree(tree, file_path)
        assert len(errors) == 1
        assert "UI 渲染期副作用" in errors[0]
        assert "print" in errors[0]

    def test_component_nested_handler_logger_allowed(self, tmp_path):
        from scripts.check_redlines import _check_no_render_side_effects_in_tree

        code = (
            "import flet as ft\n"
            "import logging\n"
            "logger = logging.getLogger(__name__)\n\n"
            "@ft.component\n"
            "def MyView():\n"
            "    def _on_click(e):\n"
            '        logger.info("clicked")\n'
            "    return ft.Button(on_click=_on_click)\n"
        )
        tree = ast.parse(code)
        file_path = tmp_path / "my_view.py"
        errors = _check_no_render_side_effects_in_tree(tree, file_path)
        assert errors == []

    def test_component_on_click_lambda_logger_allowed(self, tmp_path):
        from scripts.check_redlines import _check_no_render_side_effects_in_tree

        code = (
            "import flet as ft\n"
            "import logging\n"
            "logger = logging.getLogger(__name__)\n\n"
            "@ft.component\n"
            "def MyView():\n"
            '    return ft.Button(on_click=lambda e: logger.info("clicked"))\n'
        )
        tree = ast.parse(code)
        file_path = tmp_path / "my_view.py"
        errors = _check_no_render_side_effects_in_tree(tree, file_path)
        assert errors == []

    def test_component_on_click_lambda_print_allowed(self, tmp_path):
        from scripts.check_redlines import _check_no_render_side_effects_in_tree

        code = (
            "import flet as ft\n\n"
            "@ft.component\n"
            "def MyView():\n"
            '    return ft.Button(on_click=lambda e: print("clicked"))\n'
        )
        tree = ast.parse(code)
        file_path = tmp_path / "my_view.py"
        errors = _check_no_render_side_effects_in_tree(tree, file_path)
        assert errors == []

    def test_component_iife_lambda_print_flagged(self, tmp_path):
        from scripts.check_redlines import _check_no_render_side_effects_in_tree

        code = "import flet as ft\n\n@ft.component\ndef MyView():\n    (lambda: print(\"x\"))()\n    return ft.Text('hello')\n"
        tree = ast.parse(code)
        file_path = tmp_path / "my_view.py"
        errors = _check_no_render_side_effects_in_tree(tree, file_path)
        assert len(errors) == 1
        assert "UI 渲染期副作用" in errors[0]
        assert "print" in errors[0]

    def test_component_lambda_default_print_flagged(self, tmp_path):
        from scripts.check_redlines import _check_no_render_side_effects_in_tree

        code = (
            "import flet as ft\n\n"
            "@ft.component\n"
            "def MyView():\n"
            '    cb = lambda e, x=print("y"): None\n'
            "    return ft.Button(on_click=cb)\n"
        )
        tree = ast.parse(code)
        file_path = tmp_path / "my_view.py"
        errors = _check_no_render_side_effects_in_tree(tree, file_path)
        assert len(errors) == 1
        assert "UI 渲染期副作用" in errors[0]
        assert "print" in errors[0]

    def test_non_component_top_level_logger_allowed(self, tmp_path):
        from scripts.check_redlines import _check_no_render_side_effects_in_tree

        code = (
            "import logging\n"
            "logger = logging.getLogger(__name__)\n\n"
            "def helper():\n"
            '    logger.info("helper called")\n'
            "    return 1\n"
        )
        tree = ast.parse(code)
        file_path = tmp_path / "helper.py"
        errors = _check_no_render_side_effects_in_tree(tree, file_path)
        assert errors == []
