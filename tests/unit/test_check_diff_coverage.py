"""Tests for scripts/check_diff_coverage.py diff-coverage 门禁。

验证:
- parse_diff: git diff 输出解析，提取源码文件新增行号
- load_coverage: coverage.json 加载，statements = executed ∪ missing；缺测量数组/错型
  元素/重复/相交/归一化键碰撞/与 summary 矛盾一律 fail-closed；分支数组成对校验
- compute_diff_coverage: 排除非可执行行（空行/注释）、跳过被 omit 文件、路径规范化
- compute_diff_branch_coverage / find_files_without_branch_data: 变更行上的分支弧统计
- load_coverage_source: 源码范围从 pyproject [tool.coverage.run].source 动态读取
- _is_source_file: 源码目录/文件判定（含显式 source 条目）
- 分母为 0 的语义区分：仅非可执行行（合法跳过）vs 可执行变更未被统计（fail-closed）
- 已记录但 statements 为空（测量数组被清空/截断）且存在可执行变更 → fail-closed
- --include-branches: 显式要求分支维度（缺分支数据 fail-closed），默认仅 advisory
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.meta]

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from check_diff_coverage import (  # noqa: E402 - sys.path 注入后导入
    FALLBACK_SOURCE_ENTRIES,
    DiffCoverageInputError,
    _format_branch_arc,
    _is_omitted,
    _is_source_file,
    compute_diff_branch_coverage,
    compute_diff_coverage,
    find_contradictory_measured_files,
    find_executable_added_lines,
    find_files_without_branch_data,
    find_unmeasured_files,
    get_diff_added_lines,
    load_coverage,
    load_coverage_omit_patterns,
    load_coverage_source,
    main,
    parse_diff,
)


# ============================================================================
# _is_source_file: 源码目录/文件判定
# ============================================================================


class TestIsSourceFile:
    """_is_source_file: 判断文件是否在覆盖率源码目录内。"""

    def test_source_dir_app(self):
        assert _is_source_file("app/bootstrap.py") is True

    def test_source_dir_data(self):
        assert _is_source_file("data/persistence/dao.py") is True

    def test_source_file_main(self):
        assert _is_source_file("main.py") is True

    def test_source_file_config(self):
        assert _is_source_file("config.py") is True

    def test_non_source_file(self):
        assert _is_source_file("scripts/check.py") is False

    def test_non_python_file(self):
        assert _is_source_file("app/bootstrap.js") is False

    def test_test_file(self):
        assert _is_source_file("tests/unit/test_foo.py") is False

    def test_new_top_level_package_detected_from_source(self):
        """新增顶层包只需出现在 [tool.coverage.run].source 即被识别（无硬编码双写）。"""
        assert _is_source_file("newpkg/mod.py", ("newpkg",)) is True

    def test_py_file_entry_matches_exactly(self):
        """.py 结尾的 source 条目按精确文件匹配，不吞并同目录其他文件。"""
        assert _is_source_file("tools/cli.py", ("tools/cli.py",)) is True
        assert _is_source_file("tools/other.py", ("tools/cli.py",)) is False

    def test_dot_source_covers_all_modules(self):
        """source = ["."] 表示源码根下全部 .py（仍排除非 py 文件）。"""
        assert _is_source_file("whatever/mod.py", (".",)) is True
        assert _is_source_file("whatever/mod.txt", (".",)) is False


class TestLoadCoverageSource:
    """load_coverage_source: 从 pyproject [tool.coverage.run].source 读取源码范围。"""

    def test_reads_and_normalizes_source(self, tmp_path: Path):
        """目录/模块条目去重归一化（正斜杠、无尾部斜杠）。"""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[tool.coverage.run]\nsource = ["app", "./data/", "config"]\n',
            encoding="utf-8",
        )
        assert load_coverage_source(pyproject) == ("app", "data", "config")

    def test_string_source_accepted(self, tmp_path: Path):
        """source 写成裸字符串（TOML 合法形态）时同样可读。"""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[tool.coverage.run]\nsource = "core"\n', encoding="utf-8")
        assert load_coverage_source(pyproject) == ("core",)

    def test_missing_pyproject_falls_back(self, tmp_path: Path):
        """pyproject 缺失 → 兜底条目（脚本仍可运行）。"""
        assert load_coverage_source(tmp_path / "missing.toml") == FALLBACK_SOURCE_ENTRIES

    def test_invalid_toml_falls_back(self, tmp_path: Path):
        """非法 TOML → 兜底条目，不抛异常。"""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[tool.coverage.run\n", encoding="utf-8")
        assert load_coverage_source(pyproject) == FALLBACK_SOURCE_ENTRIES

    def test_empty_source_falls_back(self, tmp_path: Path):
        """source 为空列表 → 兜底条目，避免所有变更行被静默过滤。"""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[tool.coverage.run]\nsource = []\n", encoding="utf-8")
        assert load_coverage_source(pyproject) == FALLBACK_SOURCE_ENTRIES

    def test_real_repo_source_matches_pyproject(self):
        """真实仓库：source 与 pyproject 声明一致，且覆盖 app / config / main / data。"""
        entries = load_coverage_source(ROOT / "pyproject.toml")
        assert {"app", "config", "main", "data"} <= set(entries)


# ============================================================================
# parse_diff: git diff 输出解析
# ============================================================================


class TestParseDiff:
    """parse_diff: 解析 git diff 输出，提取源码文件的新增行号。"""

    def test_single_file_single_hunk(self):
        """单个文件、单个 hunk → 返回 {filepath: [line_no, ...]}。"""
        diff = """diff --git a/app/bootstrap.py b/app/bootstrap.py
index e0a3df45..696267e4 100644
--- a/app/bootstrap.py
+++ b/app/bootstrap.py
@@ -335,0 +336,3 @@ def mask_sensitive(value):
+line1
+line2
+line3
"""
        result = parse_diff(diff)
        assert result == {"app/bootstrap.py": [336, 337, 338]}

    def test_multiple_hunks(self):
        """同一文件多个 hunk → 行号按 hunk header 正确推进。"""
        diff = """diff --git a/app/bootstrap.py b/app/bootstrap.py
--- a/app/bootstrap.py
+++ b/app/bootstrap.py
@@ -10,0 +11,2 @@
+new1
+new2
@@ -50,0 +53,1 @@
+new3
"""
        result = parse_diff(diff)
        assert result == {"app/bootstrap.py": [11, 12, 53]}

    def test_non_source_file_skipped(self):
        """非源码文件（如 scripts/）→ 跳过。"""
        diff = """diff --git a/scripts/helper.py b/scripts/helper.py
--- a/scripts/helper.py
+++ b/scripts/helper.py
@@ -1,0 +2,1 @@
+new
"""
        result = parse_diff(diff)
        assert result == {}

    def test_deleted_lines_ignored(self):
        """删除行（-开头）不影响新文件行号。"""
        diff = """diff --git a/app/foo.py b/app/foo.py
--- a/app/foo.py
+++ b/app/foo.py
@@ -10,2 +10,1 @@
-removed
 kept
"""
        result = parse_diff(diff)
        # 只有 kept 行（context line），没有新增行
        assert result == {}

    def test_context_lines_advance_line_number(self):
        """context 行（空格开头）推进行号，不算新增。"""
        diff = """diff --git a/app/foo.py b/app/foo.py
--- a/app/foo.py
+++ b/app/foo.py
@@ -10,0 +11,3 @@
+new1
 kept1
+new2
"""
        result = parse_diff(diff)
        # new1 在 L11, kept1 是 context（L12）, new2 在 L13
        assert result == {"app/foo.py": [11, 13]}


class TestParseDiffQuotedPaths:
    """parse_diff: git C-quoted 路径（非 ASCII/空格/制表符）必须完整解码。

    回归：旧实现仅识别 ``+++ b/`` 前缀，遇到 ``+++ "b/..."`` 走 ``elif line.startswith("+++ ")``
    分支把 current_file 置 None，导致该文件的新增行被静默丢弃（漏报覆盖率）。
    """

    def test_octal_utf8_path_decoded(self):
        """八进制转义按字节还原为 UTF-8 路径（中文文件名）。"""
        diff = (
            r'diff --git "a/ui/\344\270\255\346\226\207.py" "b/ui/\344\270\255\346\226\207.py"'
            "\n"
            r'--- "a/ui/\344\270\255\346\226\207.py"'
            "\n"
            r'+++ "b/ui/\344\270\255\346\226\207.py"'
            "\n"
            "@@ -0,0 +1,2 @@\n"
            "+x = 1\n"
            "+y = 2\n"
        )
        assert parse_diff(diff) == {"ui/中文.py": [1, 2]}

    def test_unquoted_non_ascii_path(self):
        """core.quotePath=false 下的原样 UTF-8 路径（无引号）正常识别。"""
        diff = "diff --git a/ui/中文.py b/ui/中文.py\n--- a/ui/中文.py\n+++ b/ui/中文.py\n@@ -0,0 +1,1 @@\n+x = 1\n"
        assert parse_diff(diff) == {"ui/中文.py": [1]}

    def test_space_path_unquoted_with_tab_terminator(self):
        """含空格的路径会被 git 追加制表符分隔，解析时须剥离。"""
        diff = "diff --git a/ui/my file.py b/ui/my file.py\n--- a/ui/my file.py\n+++ b/ui/my file.py\t\n@@ -0,0 +1,1 @@\n+x = 1\n"
        assert parse_diff(diff) == {"ui/my file.py": [1]}

    def test_space_path_quoted_with_tab_terminator(self):
        """引号形式同样可能带末尾制表符分隔。"""
        diff = 'diff --git "a/ui/my file.py" "b/ui/my file.py"\n--- "a/ui/my file.py"\n+++ "b/ui/my file.py"\t\n@@ -0,0 +1,1 @@\n+x = 1\n'
        assert parse_diff(diff) == {"ui/my file.py": [1]}

    def test_tab_in_filename_quoted(self):
        """文件名中含真实制表符时 git 用 \\t 转义，解码后保留制表符。"""
        diff = (
            r'diff --git "a/ui/a\tb.py" "b/ui/a\tb.py"'
            "\n"
            r'--- "a/ui/a\tb.py"'
            "\n"
            r'+++ "b/ui/a\tb.py"'
            "\n"
            "@@ -0,0 +1,1 @@\n"
            "+x = 1\n"
        )
        assert parse_diff(diff) == {"ui/a\tb.py": [1]}

    def test_non_utf8_bytes_degrade_to_replacement_char(self):
        """非法 UTF-8 字节降级为替换符（可打印、不会匹配 coverage → 下游 fail-closed）。"""
        diff = (
            r'diff --git "a/ui/\377.py" "b/ui/\377.py"'
            "\n"
            r'--- "a/ui/\377.py"'
            "\n"
            r'+++ "b/ui/\377.py"'
            "\n@@ -0,0 +1,1 @@\n+x = 1\n"
        )
        result = parse_diff(diff)
        assert result == {"ui/\ufffd.py": [1]}
        # 不得把 surrogate 泄漏到后续打印/文件系统调用（Windows 严格 UTF-8 下会崩溃）
        assert "\udcff" not in next(iter(result))

    def test_deleted_file_dev_null_ignored(self):
        """删除文件（+++ /dev/null）不产生新增行，且不得报错。"""
        diff = (
            "diff --git a/app/gone.py b/app/gone.py\n"
            "deleted file mode 100644\n"
            "--- a/app/gone.py\n"
            "+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n"
            "-x = 1\n"
            "-y = 2\n"
        )
        assert parse_diff(diff) == {}

    def test_rename_with_changes_uses_new_path(self):
        """rename 带改动 → 新增行记在新路径下。"""
        diff = (
            "diff --git a/app/old.py b/app/new.py\n"
            "similarity index 90%\n"
            "rename from app/old.py\n"
            "rename to app/new.py\n"
            "--- a/app/old.py\n"
            "+++ b/app/new.py\n"
            "@@ -0,0 +1,1 @@\n"
            "+x = 1\n"
        )
        assert parse_diff(diff) == {"app/new.py": [1]}

    def test_pure_rename_without_hunks(self):
        """纯 rename（无 hunk/+++ 行）→ 无新增行，不得报错。"""
        diff = (
            "diff --git a/app/old.py b/app/new.py\n"
            "similarity index 100%\n"
            "rename from app/old.py\n"
            "rename to app/new.py\n"
        )
        assert parse_diff(diff) == {}

    def test_unterminated_quote_fails_closed(self):
        """引号未闭合 → fail-closed，不得静默当作无变更。"""
        diff = 'diff --git "a/app/foo.py b/app/foo.py\n--- "a/app/foo.py\n+++ "b/app/foo.py\n@@ -0,0 +1,1 @@\n+x = 1\n'
        with pytest.raises(DiffCoverageInputError, match="引号未闭合"):
            parse_diff(diff)

    def test_invalid_octal_escape_fails_closed(self):
        """非法八进制转义（非 0-7 字符）→ fail-closed。"""
        diff = (
            r'diff --git "a/app/\0x1.py" "b/app/\0x1.py"'
            + "\n"
            + r'+++ "b/app/\0x1.py"'
            + "\n@@ -0,0 +1,1 @@\n+x = 1\n"
        )
        with pytest.raises(DiffCoverageInputError, match="八进制"):
            parse_diff(diff)

    def test_out_of_range_octal_fails_closed(self):
        """八进制值超出单字节范围（\\777）→ fail-closed。"""
        diff = (
            r'diff --git "a/app/\777.py" "b/app/\777.py"'
            + "\n"
            + r'+++ "b/app/\777.py"'
            + "\n@@ -0,0 +1,1 @@\n+x = 1\n"
        )
        with pytest.raises(DiffCoverageInputError, match="越界"):
            parse_diff(diff)

    def test_unknown_prefix_fails_closed(self):
        """未知 +++ 路径格式（缺 b/ 前缀）→ fail-closed。"""
        diff = "diff --git a/app/foo.py a/app/foo.py\n--- a/app/foo.py\n+++ c/app/foo.py\n@@ -0,0 +1,1 @@\n+x = 1\n"
        with pytest.raises(DiffCoverageInputError, match="b/"):
            parse_diff(diff)

    def test_bare_triple_plus_without_space_fails_closed(self):
        """hunk 外的裸 +++（无空格）不是合法文件头 → fail-closed。"""
        diff = "diff --git a/app/foo.py b/app/foo.py\n--- a/app/foo.py\n+++b/app/foo.py\n@@ -0,0 +1,1 @@\n+x = 1\n"
        with pytest.raises(DiffCoverageInputError, match=r"\+\+\+"):
            parse_diff(diff)

    def test_content_line_starting_with_double_plus_not_treated_as_header(self):
        """hunk 内新增内容行 ``++ x``（diff 行为 ``+++ x``）不得被误判为文件头。"""
        diff = (
            "diff --git a/app/foo.py b/app/foo.py\n--- a/app/foo.py\n+++ b/app/foo.py\n@@ -0,0 +1,2 @@\n++ x\n+y = 1\n"
        )
        assert parse_diff(diff) == {"app/foo.py": [1, 2]}


# ============================================================================
# load_coverage: coverage.json 加载
# ============================================================================


class TestLoadCoverage:
    """load_coverage: 加载 coverage.json，返回 statements 和 executed。"""

    def test_basic_load(self, tmp_path: Path):
        """正常加载 → 返回 {filepath: {"executed": set, "statements": set}}。"""
        cov_data = {
            "files": {
                "app/bootstrap.py": {
                    "executed_lines": [1, 2, 3],
                    "missing_lines": [4, 5],
                    "excluded_lines": [],
                }
            }
        }
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps(cov_data), encoding="utf-8")

        result = load_coverage(cov_file)
        assert "app/bootstrap.py" in result
        assert result["app/bootstrap.py"]["executed"] == {1, 2, 3}
        assert result["app/bootstrap.py"]["statements"] == {1, 2, 3, 4, 5}

    def test_windows_path_normalization(self, tmp_path: Path):
        """Windows 反斜杠路径 → 规范化为正斜杠。"""
        cov_data = {
            "files": {
                "app\\bootstrap.py": {
                    "executed_lines": [1],
                    "missing_lines": [2],
                    "excluded_lines": [],
                }
            }
        }
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps(cov_data), encoding="utf-8")

        result = load_coverage(cov_file)
        # 反斜杠应被替换为正斜杠
        assert "app/bootstrap.py" in result
        assert "app\\bootstrap.py" not in result

    def test_empty_coverage(self, tmp_path: Path):
        """空 coverage.json → 返回空字典。"""
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps({"files": {}}), encoding="utf-8")

        result = load_coverage(cov_file)
        assert result == {}

    def test_missing_lines_field_raises(self, tmp_path: Path):
        """coverage.json 缺 missing_lines 数组 → fail-closed（不得按未测量静默跳过）。"""
        cov_data = {"files": {"app/foo.py": {"executed_lines": [1, 2]}}}
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps(cov_data), encoding="utf-8")

        with pytest.raises(DiffCoverageInputError, match="missing_lines"):
            load_coverage(cov_file)

    def test_recorded_but_empty_entry_raises(self, tmp_path: Path):
        """条目为空对象（D22-003 可达输入）→ fail-closed，不得当作已测量。"""
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps({"files": {"config.py": {}}}), encoding="utf-8")

        with pytest.raises(DiffCoverageInputError, match="executed_lines"):
            load_coverage(cov_file)

    def test_missing_files_field_raises(self, tmp_path: Path):
        """coverage.json 缺少合法的 files 字段 → fail-closed，不静默按空覆盖率通过。"""
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps({"totals": {}}), encoding="utf-8")

        with pytest.raises(DiffCoverageInputError, match="files"):
            load_coverage(cov_file)

    def test_non_object_coverage_raises(self, tmp_path: Path):
        """coverage.json 顶层不是对象 → fail-closed。"""
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps([]), encoding="utf-8")

        with pytest.raises(DiffCoverageInputError, match="files"):
            load_coverage(cov_file)


class TestLoadCoverageValidation:
    """load_coverage: 缺测量数组、错型元素、重复/相交行、键碰撞与 summary 矛盾均 fail-closed。"""

    def _load(self, tmp_path: Path, files: dict) -> dict[str, dict[str, set[int]]]:
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps({"files": files}), encoding="utf-8")
        return load_coverage(cov_file)

    @pytest.mark.parametrize("entry", [None, [], "x", 1])
    def test_non_object_entry_raises(self, tmp_path: Path, entry):
        """文件条目不是 JSON 对象 → fail-closed（不得 AttributeError 崩溃）。"""
        with pytest.raises(DiffCoverageInputError, match="JSON 对象"):
            self._load(tmp_path, {"app/foo.py": entry})

    def test_missing_executed_lines_raises(self, tmp_path: Path):
        """缺 executed_lines 数组 → fail-closed。"""
        with pytest.raises(DiffCoverageInputError, match="executed_lines"):
            self._load(tmp_path, {"app/foo.py": {"missing_lines": [1]}})

    @pytest.mark.parametrize("value", [None, {}, "1,2", 3])
    def test_non_list_line_array_raises(self, tmp_path: Path, value):
        """行号数组不是 list → fail-closed。"""
        with pytest.raises(DiffCoverageInputError, match="必须为数组"):
            self._load(tmp_path, {"app/foo.py": {"executed_lines": value, "missing_lines": []}})

    @pytest.mark.parametrize("item", [True, False, 1.0, "1", 0, -1, None])
    def test_invalid_line_element_raises(self, tmp_path: Path, item):
        """bool / 浮点 / 字符串 / 非正整数 → fail-closed。"""
        with pytest.raises(DiffCoverageInputError, match="非法行号"):
            self._load(tmp_path, {"app/foo.py": {"executed_lines": [item], "missing_lines": []}})

    def test_duplicate_line_raises(self, tmp_path: Path):
        """同一数组中重复行号 → fail-closed。"""
        with pytest.raises(DiffCoverageInputError, match="重复行号"):
            self._load(tmp_path, {"app/foo.py": {"executed_lines": [1, 1], "missing_lines": []}})

    def test_line_in_both_arrays_raises(self, tmp_path: Path):
        """同一行同时标记已执行与缺失（矛盾）→ fail-closed。"""
        with pytest.raises(DiffCoverageInputError, match="同时出现"):
            self._load(tmp_path, {"app/foo.py": {"executed_lines": [1], "missing_lines": [1, 2]}})

    def test_normalized_key_collision_raises(self, tmp_path: Path):
        """``app\\foo.py`` 与 ``app/foo.py`` 归一化后碰撞 → fail-closed，不得静默覆盖。"""
        with pytest.raises(DiffCoverageInputError, match="归一化后冲突"):
            self._load(
                tmp_path,
                {
                    "app\\foo.py": {"executed_lines": [1], "missing_lines": []},
                    "app/foo.py": {"executed_lines": [], "missing_lines": [2]},
                },
            )

    def test_summary_num_statements_mismatch_raises(self, tmp_path: Path):
        """summary 声明有语句但测量数组为空（截断/清空）→ fail-closed。"""
        with pytest.raises(DiffCoverageInputError, match="num_statements"):
            self._load(
                tmp_path,
                {
                    "config.py": {
                        "executed_lines": [],
                        "missing_lines": [],
                        "summary": {"num_statements": 3},
                    }
                },
            )

    def test_summary_num_statements_bool_raises(self, tmp_path: Path):
        """summary.num_statements 为 bool → fail-closed（bool 是 int 子类）。"""
        with pytest.raises(DiffCoverageInputError, match="num_statements"):
            self._load(
                tmp_path,
                {"app/foo.py": {"executed_lines": [], "missing_lines": [], "summary": {"num_statements": True}}},
            )

    def test_summary_consistent_passes(self, tmp_path: Path):
        """summary.num_statements 与测量行数一致 → 正常加载。"""
        result = self._load(
            tmp_path,
            {
                "app/foo.py": {
                    "executed_lines": [1, 2],
                    "missing_lines": [3],
                    "summary": {"num_statements": 3, "missing_lines": 1},
                }
            },
        )
        assert result["app/foo.py"]["statements"] == {1, 2, 3}

    def test_summary_without_num_statements_passes(self, tmp_path: Path):
        """summary 不含 num_statements（精简夹具/其他工具）→ 不校验，正常加载。"""
        result = self._load(
            tmp_path,
            {"app/foo.py": {"executed_lines": [1], "missing_lines": [], "summary": {}}},
        )
        assert result["app/foo.py"]["statements"] == {1}


# ============================================================================
# load_coverage: 分支数组
# ============================================================================


class TestLoadCoverageBranches:
    """load_coverage: executed_branches / missing_branches 成对、合法、互斥。"""

    def _load(self, tmp_path: Path, files: dict) -> dict[str, dict]:
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps({"files": files}), encoding="utf-8")
        return load_coverage(cov_file)

    def test_branches_parsed_as_arcs(self, tmp_path: Path):
        """分支数组解析为 (from, to) 集合；-1 表示退出（coverage.py 约定）合法。"""
        result = self._load(
            tmp_path,
            {
                "app/foo.py": {
                    "executed_lines": [2, 3],
                    "missing_lines": [5],
                    "executed_branches": [[2, 3]],
                    "missing_branches": [[2, 5], [3, -1]],
                }
            },
        )
        entry = result["app/foo.py"]
        assert entry["executed_branches"] == {(2, 3)}
        assert entry["missing_branches"] == {(2, 5), (3, -1)}

    def test_absent_branch_arrays_are_none(self, tmp_path: Path):
        """未启用 branch 测量（无分支数组）→ None，与「无分支」的空数组区分。"""
        result = self._load(tmp_path, {"app/foo.py": {"executed_lines": [1], "missing_lines": []}})
        assert result["app/foo.py"]["executed_branches"] is None
        assert result["app/foo.py"]["missing_branches"] is None

    def test_empty_branch_arrays_are_empty_sets(self, tmp_path: Path):
        """文件无分支时 coverage.py 输出空数组 → 空集合（已测量分支维度）。"""
        result = self._load(
            tmp_path,
            {
                "app/foo.py": {
                    "executed_lines": [1],
                    "missing_lines": [],
                    "executed_branches": [],
                    "missing_branches": [],
                }
            },
        )
        assert result["app/foo.py"]["executed_branches"] == set()
        assert result["app/foo.py"]["missing_branches"] == set()

    def test_only_executed_branches_raises(self, tmp_path: Path):
        """只含 executed_branches（缺 missing_branches）→ fail-closed。"""
        with pytest.raises(DiffCoverageInputError, match="成对"):
            self._load(
                tmp_path,
                {
                    "app/foo.py": {
                        "executed_lines": [1],
                        "missing_lines": [],
                        "executed_branches": [[1, 2]],
                    }
                },
            )

    @pytest.mark.parametrize("value", [None, {}, "1,2", 3])
    def test_non_list_branch_array_raises(self, tmp_path: Path, value):
        """分支数组不是 list → fail-closed。"""
        with pytest.raises(DiffCoverageInputError, match="必须为数组"):
            self._load(
                tmp_path,
                {
                    "app/foo.py": {
                        "executed_lines": [1],
                        "missing_lines": [],
                        "executed_branches": value,
                        "missing_branches": [],
                    }
                },
            )

    @pytest.mark.parametrize("item", [[1], [1, 2, 3], "12", 5, [True, 2], [0, 2], [1, 0], [1, "2"]])
    def test_invalid_branch_arc_raises(self, tmp_path: Path, item):
        """非二元数组 / bool / 起始行 0 / 目标行 0 / 错型 → fail-closed。"""
        with pytest.raises(DiffCoverageInputError, match="跳转|起始行|目标行"):
            self._load(
                tmp_path,
                {
                    "app/foo.py": {
                        "executed_lines": [1],
                        "missing_lines": [],
                        "executed_branches": [item],
                        "missing_branches": [],
                    }
                },
            )

    def test_duplicate_branch_raises(self, tmp_path: Path):
        """同一数组重复跳转 → fail-closed。"""
        with pytest.raises(DiffCoverageInputError, match="重复跳转"):
            self._load(
                tmp_path,
                {
                    "app/foo.py": {
                        "executed_lines": [1],
                        "missing_lines": [],
                        "executed_branches": [[1, 2], [1, 2]],
                        "missing_branches": [],
                    }
                },
            )

    def test_branch_in_both_arrays_raises(self, tmp_path: Path):
        """同一跳转同时标记执行与缺失（矛盾）→ fail-closed。"""
        with pytest.raises(DiffCoverageInputError, match="同时出现"):
            self._load(
                tmp_path,
                {
                    "app/foo.py": {
                        "executed_lines": [1],
                        "missing_lines": [],
                        "executed_branches": [[1, 2]],
                        "missing_branches": [[1, 2]],
                    }
                },
            )


# ============================================================================
# compute_diff_coverage: diff coverage 计算
# ============================================================================


class TestComputeDiffCoverage:
    """compute_diff_coverage: 计算 diff coverage。"""

    def test_all_covered(self):
        """所有 diff 行都在 executed 中 → 100% 覆盖。"""
        diff_lines = {"app/foo.py": [1, 2, 3]}
        coverage = {
            "app/foo.py": {
                "executed": {1, 2, 3},
                "statements": {1, 2, 3},
            }
        }
        covered, total, uncovered = compute_diff_coverage(diff_lines, coverage)
        assert covered == 3
        assert total == 3
        assert uncovered == {}

    def test_partial_coverage(self):
        """部分 diff 行未覆盖 → 返回未覆盖行列表。"""
        diff_lines = {"app/foo.py": [1, 2, 3, 4, 5]}
        coverage = {
            "app/foo.py": {
                "executed": {1, 2, 3},
                "statements": {1, 2, 3, 4, 5},
            }
        }
        covered, total, uncovered = compute_diff_coverage(diff_lines, coverage)
        assert covered == 3
        assert total == 5
        assert uncovered == {"app/foo.py": [4, 5]}

    def test_non_executable_lines_filtered(self):
        """diff 中的非可执行行（空行/注释，不在 statements 中）→ 被过滤，不计入 total。"""
        diff_lines = {"app/foo.py": [1, 2, 3, 4, 5, 6, 7, 8]}
        coverage = {
            "app/foo.py": {
                "executed": {1, 2, 3},
                "statements": {1, 2, 3, 6, 7},  # 4, 5, 8 是空行/注释
            }
        }
        covered, total, uncovered = compute_diff_coverage(diff_lines, coverage)
        # 只统计 statements 中的行（1,2,3,6,7），共 5 行
        assert covered == 3
        assert total == 5
        assert uncovered == {"app/foo.py": [6, 7]}

    def test_omitted_file_skipped(self):
        """被 omit 的文件（statements 为空）→ 跳过，不计入 total。"""
        diff_lines = {
            "app/foo.py": [1, 2, 3],
            "main.py": [4, 5, 6],  # main.py 被 omit
        }
        coverage = {
            "app/foo.py": {
                "executed": {1, 2, 3},
                "statements": {1, 2, 3},
            },
            "main.py": {
                "executed": set(),
                "statements": set(),  # 被 omit
            },
        }
        covered, total, uncovered = compute_diff_coverage(diff_lines, coverage)
        # main.py 被跳过，只统计 app/foo.py 的 3 行
        assert covered == 3
        assert total == 3
        assert uncovered == {}

    def test_file_not_in_coverage_skipped(self):
        """diff 中的文件不在 coverage 数据中 → 跳过（statements 为空）。"""
        diff_lines = {
            "app/foo.py": [1, 2, 3],
            "app/missing.py": [4, 5],  # 不在 coverage 中
        }
        coverage = {
            "app/foo.py": {
                "executed": {1, 2, 3},
                "statements": {1, 2, 3},
            },
        }
        covered, total, uncovered = compute_diff_coverage(diff_lines, coverage)
        # app/missing.py 不在 coverage 中，statements 默认空集，被跳过
        assert covered == 3
        assert total == 3
        assert uncovered == {}

    def test_multiple_files(self):
        """多文件 diff → 分别统计。"""
        diff_lines = {
            "app/foo.py": [1, 2, 3],
            "app/bar.py": [10, 20],
        }
        coverage = {
            "app/foo.py": {
                "executed": {1, 2},
                "statements": {1, 2, 3},
            },
            "app/bar.py": {
                "executed": {10},
                "statements": {10, 20},
            },
        }
        covered, total, uncovered = compute_diff_coverage(diff_lines, coverage)
        assert covered == 3
        assert total == 5
        assert uncovered == {"app/foo.py": [3], "app/bar.py": [20]}

    def test_empty_diff(self):
        """空 diff → 0 行，100% 覆盖。"""
        covered, total, uncovered = compute_diff_coverage({}, {})
        assert covered == 0
        assert total == 0
        assert uncovered == {}

    def test_diff_lines_all_non_executable(self):
        """diff 中所有行都是非可执行行（都不在 statements 中）→ 文件被跳过。"""
        diff_lines = {"app/foo.py": [4, 5, 8]}  # 全是空行/注释
        coverage = {
            "app/foo.py": {
                "executed": {1, 2, 3},
                "statements": {1, 2, 3},  # 4, 5, 8 不在 statements 中
            }
        }
        covered, total, uncovered = compute_diff_coverage(diff_lines, coverage)
        # 所有 diff 行都是非可执行行，relevant 为空，文件被跳过
        assert covered == 0
        assert total == 0
        assert uncovered == {}


# ============================================================================
# compute_diff_branch_coverage / find_files_without_branch_data
# ============================================================================


class TestComputeDiffBranchCoverage:
    """compute_diff_branch_coverage: 变更行（分支起始行）上的分支弧统计。"""

    def test_branch_line_partially_covered(self):
        """变更行 L2 为分支起始行：1 条执行弧 + 1 条缺失弧 → covered=1, total=2。"""
        coverage = {
            "app/foo.py": {
                "executed": {2, 3},
                "statements": {2, 3, 5},
                "executed_branches": {(2, 3)},
                "missing_branches": {(2, 5)},
            }
        }
        covered, total, uncovered = compute_diff_branch_coverage({"app/foo.py": [2]}, coverage)
        assert (covered, total) == (1, 2)
        assert uncovered == {"app/foo.py": [(2, 5)]}

    def test_branch_fully_covered(self):
        """变更行上的弧全部执行 → 无未覆盖分支。"""
        coverage = {
            "app/foo.py": {
                "executed": {2, 3, 5},
                "statements": {2, 3, 5},
                "executed_branches": {(2, 3), (2, 5)},
                "missing_branches": set(),
            }
        }
        covered, total, uncovered = compute_diff_branch_coverage({"app/foo.py": [2]}, coverage)
        assert (covered, total) == (2, 2)
        assert uncovered == {}

    def test_arc_from_unchanged_line_ignored(self):
        """只改了分支体（L3），分支起始行 L2 未变更 → 不计入（差异范围外）。"""
        coverage = {
            "app/foo.py": {
                "executed": {2, 3},
                "statements": {2, 3, 5},
                "executed_branches": {(2, 3)},
                "missing_branches": {(2, 5)},
            }
        }
        assert compute_diff_branch_coverage({"app/foo.py": [3]}, coverage) == (0, 0, {})

    def test_non_statement_change_ignored(self):
        """变更行不在 statements（空行/注释）→ 不计入分支。"""
        coverage = {
            "app/foo.py": {
                "executed": {1},
                "statements": {1},
                "executed_branches": set(),
                "missing_branches": {(1, 2)},
            }
        }
        assert compute_diff_branch_coverage({"app/foo.py": [9]}, coverage) == (0, 0, {})

    def test_absent_file_ignored(self):
        """文件不在 coverage 中 → 由 fail-closed 路径负责，这里不统计。"""
        assert compute_diff_branch_coverage({"app/missing.py": [1]}, {}) == (0, 0, {})

    def test_missing_branch_data_treated_as_no_arcs(self):
        """分支数组缺失（None）→ 不贡献分支单元（由 find_files_without_branch_data 提示）。"""
        coverage = {"app/foo.py": {"executed": {1}, "statements": {1}}}
        assert compute_diff_branch_coverage({"app/foo.py": [1]}, coverage) == (0, 0, {})

    def test_exit_arc_formatted(self):
        """退出弧（to = -1）打印为 exit，其余打印为目标行号。"""
        assert _format_branch_arc((3, -1)) == "L3 -> exit"
        assert _format_branch_arc((42, 48)) == "L42 -> L48"


class TestFindFilesWithoutBranchData:
    """find_files_without_branch_data: 变更行已测量但缺分支数组的文件。"""

    def test_absent_branch_arrays_listed(self):
        coverage = {"app/foo.py": {"executed": {1}, "statements": {1}}}
        assert find_files_without_branch_data({"app/foo.py": [1]}, coverage) == ["app/foo.py"]

    def test_empty_branch_arrays_not_listed(self):
        """空分支数组 = 已测量且文件无分支，不算缺数据。"""
        coverage = {
            "app/foo.py": {
                "executed": {1},
                "statements": {1},
                "executed_branches": set(),
                "missing_branches": set(),
            }
        }
        assert find_files_without_branch_data({"app/foo.py": [1]}, coverage) == []

    def test_non_statement_change_not_listed(self):
        """变更行不在 statements → 无分支维度诉求，不列入。"""
        coverage = {"app/foo.py": {"executed": {1}, "statements": {1}}}
        assert find_files_without_branch_data({"app/foo.py": [9]}, coverage) == []

    def test_absent_file_not_listed(self):
        """文件不在 coverage 中 → 由 find_unmeasured_files 负责。"""
        assert find_files_without_branch_data({"app/missing.py": [1]}, {}) == []


# ============================================================================
# load_coverage_omit_patterns / _is_omitted / find_unmeasured_files
# ============================================================================


class TestLoadCoverageOmitPatterns:
    """load_coverage_omit_patterns: 读取 [tool.coverage.run].omit glob 列表。"""

    def test_reads_omit_list(self, tmp_path: Path):
        """正常 pyproject → 返回 omit 条目（反斜杠统一为正斜杠）。"""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[tool.coverage.run]\nomit = ['data/tiktoken_cache/*', 'main.py']\n",
            encoding="utf-8",
        )
        assert load_coverage_omit_patterns(pyproject) == ("data/tiktoken_cache/*", "main.py")

    def test_missing_pyproject_returns_empty(self, tmp_path: Path):
        """pyproject 缺失 → 空元组（不阻塞，后续按源码内容兜底判定）。"""
        assert load_coverage_omit_patterns(tmp_path / "missing.toml") == ()

    def test_invalid_toml_returns_empty(self, tmp_path: Path):
        """非法 TOML → 空元组，不抛异常。"""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[tool.coverage.run\n", encoding="utf-8")
        assert load_coverage_omit_patterns(pyproject) == ()

    def test_real_repo_omit_contains_main_py(self):
        """真实 pyproject 的 omit 必须包含 main.py（用于豁免入口文件的新增行）。"""
        assert "main.py" in load_coverage_omit_patterns(ROOT / "pyproject.toml")


class TestIsOmitted:
    """_is_omitted: 文件是否匹配 coverage omit glob。"""

    def test_exact_file_matches(self):
        assert _is_omitted("main.py", ("main.py",)) is True

    def test_glob_directory_matches(self):
        assert _is_omitted("scripts/check_diff_coverage.py", ("scripts/*",)) is True

    def test_unmatched_returns_false(self):
        assert _is_omitted("app/bootstrap.py", ("main.py", "scripts/*")) is False


class TestFindUnmeasuredFiles:
    """find_unmeasured_files: 找出 diff 有新增行但未被 coverage 统计的文件。"""

    def test_absent_file_listed(self):
        """不在 coverage 中且非 omit → 列入未统计文件。"""
        diff_lines = {"app/foo.py": [1, 2], "app/missing.py": [3]}
        coverage = {"app/foo.py": {"executed": {1}, "statements": {1, 2}}}
        assert find_unmeasured_files(diff_lines, coverage) == ["app/missing.py"]

    def test_present_file_not_listed(self):
        """coverage 中已收录 → 不算未统计（即使 statements 为空）。"""
        diff_lines = {"app/foo.py": [1]}
        coverage = {"app/foo.py": {"executed": set(), "statements": set()}}
        assert find_unmeasured_files(diff_lines, coverage) == []

    def test_omitted_file_not_listed(self):
        """匹配 omit glob → 有意不计入覆盖率，不算未统计。"""
        diff_lines = {"main.py": [5]}
        assert find_unmeasured_files(diff_lines, {}, ("main.py",)) == []


class TestFindContradictoryMeasuredFiles:
    """find_contradictory_measured_files: 已记录但 statements 为空、且可执行变更存在。"""

    def _write_source(self, tmp_path: Path, relpath: str, lines: list[str]) -> None:
        source = tmp_path / relpath
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_empty_statements_with_executable_diff_listed(self, tmp_path: Path):
        """条目已记录但 statements 为空 + 可执行新增行（D22-003）→ 列入矛盾文件。"""
        self._write_source(tmp_path, "config.py", ["x = 1", "y = 2"])
        contradictory = find_contradictory_measured_files(
            {"config.py": [2]},
            {"config.py": {"executed": set(), "statements": set()}},
            root=tmp_path,
        )
        assert contradictory == {"config.py": [2]}

    def test_empty_statements_with_comment_only_diff_skipped(self, tmp_path: Path):
        """合法 0 statement 文件的纯注释新增行 → 不算矛盾，保留跳过语义。"""
        self._write_source(tmp_path, "app/foo.py", ["# header", "# comment"])
        assert (
            find_contradictory_measured_files(
                {"app/foo.py": [2]},
                {"app/foo.py": {"executed": set(), "statements": set()}},
                root=tmp_path,
            )
            == {}
        )

    def test_measured_file_not_listed(self, tmp_path: Path):
        """statements 非空 → 由 compute_diff_coverage 正常统计，不列入矛盾文件。"""
        self._write_source(tmp_path, "app/foo.py", ["x = 1"])
        assert (
            find_contradictory_measured_files(
                {"app/foo.py": [1]},
                {"app/foo.py": {"executed": {1}, "statements": {1}}},
                root=tmp_path,
            )
            == {}
        )

    def test_absent_file_not_listed(self, tmp_path: Path):
        """文件未收录 → 属 find_unmeasured_files 职责，不重复列入。"""
        assert find_contradictory_measured_files({"app/missing.py": [1]}, {}, root=tmp_path) == {}

    def test_omitted_file_not_listed(self, tmp_path: Path):
        """匹配 omit → 有意不计入统计，不按矛盾处理。"""
        self._write_source(tmp_path, "main.py", ["x = 1"])
        assert (
            find_contradictory_measured_files(
                {"main.py": [1]},
                {"main.py": {"executed": set(), "statements": set()}},
                ("main.py",),
                root=tmp_path,
            )
            == {}
        )

    def test_absent_file_with_executable_diff_listed(self, tmp_path: Path):
        """coverage 缺键 + 可执行新增行 → 由 find_unmeasured_files 负责（对照断言）。"""
        self._write_source(tmp_path, "app/missing.py", ["x = 1"])
        assert find_unmeasured_files({"app/missing.py": [1]}, {}) == ["app/missing.py"]


class TestFindExecutableAddedLines:
    """find_executable_added_lines: 按源码内容判定新增行是否可执行。"""

    def _write_source(self, tmp_path: Path, lines: list[str]) -> None:
        source = tmp_path / "app" / "foo.py"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_filters_blank_and_comment_lines(self, tmp_path: Path):
        """空行/纯注释视为非可执行，其余视为可执行（含 docstring 行）。"""
        self._write_source(
            tmp_path,
            [
                "# module comment",
                "",
                "def f():",
                '    """docstring"""',
                "    return 1",
            ],
        )
        assert find_executable_added_lines("app/foo.py", [1, 2, 3, 4, 5], root=tmp_path) == [3, 4, 5]

    def test_unreadable_file_treated_as_executable(self, tmp_path: Path):
        """文件不可读（缺失）→ 全部按可执行处理（fail-closed）。"""
        assert find_executable_added_lines("app/missing.py", [3, 4], root=tmp_path) == [3, 4]

    def test_out_of_range_line_treated_as_executable(self, tmp_path: Path):
        """行号越界（内容与 diff 不一致）→ 按可执行处理（fail-closed）。"""
        self._write_source(tmp_path, ["# only comment"])
        assert find_executable_added_lines("app/foo.py", [1, 99], root=tmp_path) == [99]


# ============================================================================
# 集成测试: parse_diff + load_coverage + compute_diff_coverage
# ============================================================================


class TestDiffCoverageIntegration:
    """端到端集成：parse_diff → load_coverage → compute_diff_coverage。"""

    def test_realistic_scenario(self, tmp_path: Path):
        """模拟真实场景：diff 含空行/注释/代码，coverage 有对应数据。"""
        # 模拟 git diff 输出（unified=0）
        # diff 新增 9 行：L336-L344
        diff_text = """diff --git a/app/bootstrap.py b/app/bootstrap.py
--- a/app/bootstrap.py
+++ b/app/bootstrap.py
@@ -335,0 +336,9 @@ def mask_sensitive(value):
+
+
+async def prepare_database_runtime() -> None:
+    \"\"\"docstring\"\"\"
+    import os
+    # comment line
+
+    mode = os.environ.get("X", "external")
+    return
"""
        diff_lines = parse_diff(diff_text)
        # parse_diff 应返回 L336-L344（9 行）
        assert diff_lines == {"app/bootstrap.py": [336, 337, 338, 339, 340, 341, 342, 343, 344]}

        # 模拟 coverage.json
        # coverage.py 只把可执行行算作 statements：
        # - L336, L337, L342 是空行 → 不在 statements 中
        # - L341 是纯注释 → 不在 statements 中
        # - L338 (def), L339 (docstring), L340 (import), L343 (代码), L344 (return) → 在 statements 中
        cov_data = {
            "files": {
                "app/bootstrap.py": {
                    "executed_lines": [338, 339, 340, 343, 344],
                    "missing_lines": [],
                    "excluded_lines": [],
                }
            }
        }
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps(cov_data), encoding="utf-8")
        coverage = load_coverage(cov_file)

        covered, total, uncovered = compute_diff_coverage(diff_lines, coverage)

        # diff 行：336-344（9 行）
        # statements：338, 339, 340, 343, 344（5 行，排除空行 336, 337, 342 和注释 341）
        # executed：338, 339, 340, 343, 344（全部已执行）
        assert covered == 5
        assert total == 5
        assert uncovered == {}


# ============================================================================
# _resolve_merge_base / get_diff_added_lines: 浅克隆三点退化防御 (review 流水线问题)
# ============================================================================


class _FakeResult:
    """模拟 subprocess.CompletedProcess，仅含测试所需字段。"""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class TestResolveMergeBase:
    """_resolve_merge_base: 三点 diff 需真实 merge-base，浅克隆下不可用时不得退化两点。"""

    def test_merge_base_resolved(self, monkeypatch):
        """merge-base 成功解析 → 返回该提交，据此做三点 diff。"""
        import check_diff_coverage as m
        from check_diff_coverage import _resolve_merge_base

        monkeypatch.setattr(
            m.subprocess,
            "run",
            lambda *a, **k: _FakeResult(0, "ae721f1d4210266bff3921f11dc0a0de82ded23f\n"),
        )
        assert _resolve_merge_base("origin/main") == "ae721f1d4210266bff3921f11dc0a0de82ded23f"

    def test_merge_base_unavailable_returns_empty(self, monkeypatch):
        """merge-base 计算失败（浅克隆/无共同祖先）→ 返回空串，不静默退化两点。"""
        from check_diff_coverage import _resolve_merge_base
        import check_diff_coverage as m

        monkeypatch.setattr(
            m.subprocess,
            "run",
            lambda *a, **k: _FakeResult(128, "", "fatal: no merge base"),
        )
        assert _resolve_merge_base("origin/main") == ""


class TestGetDiffAddedLinesNoDegradation:
    """get_diff_added_lines: 以真实 merge-base 计算三点差异，不退化两点。"""

    def test_uses_merge_base_not_two_point(self, monkeypatch):
        """merge-base 可用 → 用 merge-base 与 HEAD 做 diff（而非 base...HEAD 三点退化两点）。

        关键断言：git diff 命令基于 merge_base ↔ HEAD，排除 base 侧（main）并发改动。
        """
        import check_diff_coverage as m

        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[1] == "merge-base":
                return _FakeResult(0, "mb1111\n")
            # diff 命令：返回一个不含 data_processor 的源码新增行
            diff = """diff --git a/data/foo.py b/data/foo.py
--- a/data/foo.py
+++ b/data/foo.py
@@ -1,0 +2,1 @@
+new
"""
            return _FakeResult(0, diff)

        monkeypatch.setattr(m.subprocess, "run", fake_run)

        result = get_diff_added_lines("origin/main")
        # diff 参数应为 [merge_base, "HEAD"]，即命令 ["git","diff",...,"mb1111","HEAD"]
        assert "mb1111" in calls[-1]
        assert calls[-1][-1] == "HEAD"
        assert result == {"data/foo.py": [2]}

    def test_merge_base_unavailable_fails_closed(self, monkeypatch):
        """merge-base 不可用 → 抛 DiffCoverageInputError（fail-closed），不得返回空 dict 静默通过。

        这是响应浅克隆缺陷的核心：绝不把 base 侧并发改动计入本分支变更行，
        也不把「无法确定 merge-base」伪装成「无源码变更」。
        """
        import check_diff_coverage as m

        def fake_run(cmd, **kwargs):
            if cmd[1] == "merge-base":
                return _FakeResult(128, "", "fatal: no merge base")
            raise AssertionError(f"merge-base 失败后不应再执行 diff 命令: {cmd}")

        monkeypatch.setattr(m.subprocess, "run", fake_run)
        with pytest.raises(DiffCoverageInputError, match="merge-base"):
            get_diff_added_lines("origin/main")

    def test_diff_disables_git_quote_path(self, monkeypatch):
        """diff 调用须固定 ``git -c core.quotePath=false diff``，避免非 ASCII 路径被八进制转义。"""
        import check_diff_coverage as m

        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[1] == "merge-base":
                return _FakeResult(0, "mb1111\n")
            return _FakeResult(0, "")

        monkeypatch.setattr(m.subprocess, "run", fake_run)
        get_diff_added_lines("origin/main")

        assert calls[-1][:4] == ["git", "-c", "core.quotePath=false", "diff"]

    def test_git_diff_failure_fails_closed(self, monkeypatch):
        """git diff 非零退出 → 抛 DiffCoverageInputError，不得静默返回空 dict。"""
        import check_diff_coverage as m

        def fake_run(cmd, **kwargs):
            if cmd[1] == "merge-base":
                return _FakeResult(0, "mb1111\n")
            return _FakeResult(128, "", "fatal: bad revision")

        monkeypatch.setattr(m.subprocess, "run", fake_run)
        with pytest.raises(DiffCoverageInputError, match="git diff 失败"):
            get_diff_added_lines("origin/main")


# ============================================================================
# get_diff_added_lines: 非 UTF-8 diff 容忍 (review 流水线问题)
# ============================================================================


class TestGetDiffAddedLinesNonUtf8:
    """get_diff_added_lines: git diff 含非 UTF-8 字节时不得因解码失败崩溃。

    回归：PR 含 GB18030 编码的 HTML fixture（如新浪页面快照）时，git diff 输出携带
    GBK 原始字节，按默认 UTF-8 严格解码会抛 UnicodeDecodeError，导致 diff-coverage
    步骤 exit 1。修复为按 UTF-8 宽松解码（errors="replace"）。
    """

    def test_git_diff_call_decodes_tolerantly(self, monkeypatch):
        """diff 调用须显式 UTF-8 + errors="replace"，避免非 UTF-8 字节触发 UnicodeDecodeError。"""
        import check_diff_coverage as m

        captured: dict[str, object] = {}

        def fake_run(cmd, **kwargs):
            if cmd[1] == "merge-base":
                return _FakeResult(0, "mb1111\n")
            captured.update(kwargs)
            return _FakeResult(0, "")

        monkeypatch.setattr(m.subprocess, "run", fake_run)
        get_diff_added_lines("origin/main")

        assert captured.get("encoding") == "utf-8"
        assert captured.get("errors") == "replace"

    def test_replacement_chars_do_not_break_line_parsing(self):
        """宽松解码产生的替换符仅落在内容行，不影响 +++/@@ 结构行与行号推进。"""
        diff = (
            "diff --git a/data/foo.py b/data/foo.py\n"
            "--- a/data/foo.py\n"
            "+++ b/data/foo.py\n"
            "@@ -1,0 +2,2 @@\n"
            "+# \ufffd\ufffd GBK 标题\ufffd\n"
            "+value = 1\n"
        )
        assert parse_diff(diff) == {"data/foo.py": [2, 3]}


# ============================================================================
# main: 无法确定覆盖率输入时 fail-closed（exit 2）
# ============================================================================


def _invoke_main(monkeypatch, *args: str) -> int:
    """以给定 CLI 参数调用 main()，隔离真实 sys.argv。"""
    monkeypatch.setattr(sys, "argv", ["check_diff_coverage.py", *args])
    return main()


class TestMainFailClosed:
    """main: 覆盖率输入不可确定时必须返回 2，不得静默按通过处理。"""

    def test_missing_coverage_file_returns_2(self, monkeypatch, tmp_path: Path):
        """coverage 文件缺失且有源码变更 → exit 2。"""
        import check_diff_coverage as m

        monkeypatch.setattr(m, "get_diff_added_lines", lambda base: {"app/foo.py": [1]})
        missing = tmp_path / "coverage.json"
        assert _invoke_main(monkeypatch, "--coverage-file", str(missing)) == 2

    def test_coverage_path_is_directory_returns_2(self, monkeypatch, tmp_path: Path):
        """coverage 路径是目录（不可读为文件）→ exit 2。"""
        import check_diff_coverage as m

        monkeypatch.setattr(m, "get_diff_added_lines", lambda base: {"app/foo.py": [1]})
        assert _invoke_main(monkeypatch, "--coverage-file", str(tmp_path)) == 2

    def test_corrupt_coverage_json_returns_2(self, monkeypatch, tmp_path: Path):
        """coverage 文件不是合法 JSON → exit 2，而不是抛出未捕获异常或放行。"""
        import check_diff_coverage as m

        monkeypatch.setattr(m, "get_diff_added_lines", lambda base: {"app/foo.py": [1]})
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text("{not-json", encoding="utf-8")
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file)) == 2

    def test_merge_base_unavailable_returns_2(self, monkeypatch):
        """merge-base 不可用 → exit 2（不得被误判为「无源码变更」）。"""
        import check_diff_coverage as m

        def raise_input_error(base: str) -> dict[str, list[int]]:
            raise DiffCoverageInputError("无法确定 merge-base")

        monkeypatch.setattr(m, "get_diff_added_lines", raise_input_error)
        assert _invoke_main(monkeypatch) == 2

    def test_git_diff_failure_returns_2(self, monkeypatch):
        """git diff 获取失败 → exit 2。"""
        import check_diff_coverage as m

        def raise_input_error(base: str) -> dict[str, list[int]]:
            raise DiffCoverageInputError("git diff 失败")

        monkeypatch.setattr(m, "get_diff_added_lines", raise_input_error)
        assert _invoke_main(monkeypatch) == 2

    def test_git_unavailable_returns_2(self, monkeypatch):
        """git 命令无法执行（非 git 上下文/缺少 git）→ exit 2。"""
        import check_diff_coverage as m

        def raise_os_error(base: str) -> dict[str, list[int]]:
            raise FileNotFoundError("git not found")

        monkeypatch.setattr(m, "get_diff_added_lines", raise_os_error)
        assert _invoke_main(monkeypatch) == 2

    def test_empty_coverage_data_returns_2(self, monkeypatch, tmp_path: Path):
        """coverage 文件不含任何文件数据（无法确定覆盖率输入）→ exit 2。"""
        import check_diff_coverage as m

        monkeypatch.setattr(m, "get_diff_added_lines", lambda base: {"app/foo.py": [1]})
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps({"files": {}}), encoding="utf-8")
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file)) == 2

    def test_no_source_changes_returns_0_without_coverage(self, monkeypatch, tmp_path: Path):
        """无源码变更行时不需要 coverage 输入 → exit 0（保留原「跳过」语义）。"""
        import check_diff_coverage as m

        monkeypatch.setattr(m, "get_diff_added_lines", lambda base: {})
        missing = tmp_path / "coverage.json"
        assert _invoke_main(monkeypatch, "--coverage-file", str(missing)) == 0

    def test_normal_coverage_pass_returns_0(self, monkeypatch, tmp_path: Path):
        """正常输入且覆盖率达标 → exit 0。"""
        import check_diff_coverage as m

        monkeypatch.setattr(m, "get_diff_added_lines", lambda base: {"app/foo.py": [1]})
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(
            json.dumps({"files": {"app/foo.py": {"executed_lines": [1], "missing_lines": []}}}),
            encoding="utf-8",
        )
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file)) == 0

    def test_unknown_plus_path_format_returns_2(self, monkeypatch):
        """+++ 路径格式未知 → exit 2（fail-closed），不得静默当作无源码变更。"""
        import check_diff_coverage as m

        def fake_run(cmd, **kwargs):
            if cmd[1] == "merge-base":
                return _FakeResult(0, "mb1111\n")
            return _FakeResult(
                0, "diff --git a/app/foo.py a/app/foo.py\n--- a/app/foo.py\n+++ c/app/foo.py\n@@ -0,0 +1,1 @@\n+x = 1\n"
            )

        monkeypatch.setattr(m.subprocess, "run", fake_run)
        assert _invoke_main(monkeypatch) == 2

    def test_strict_quoted_unicode_path_uncovered_returns_1(self, monkeypatch, tmp_path: Path):
        """C-quoted 中文路径的新增行未覆盖 → --strict 返回 1（不得因路径丢弃而假通过）。"""
        import check_diff_coverage as m

        diff = (
            r'diff --git "a/ui/\344\270\255\346\226\207.py" "b/ui/\344\270\255\346\226\207.py"'
            "\n"
            r'--- "a/ui/\344\270\255\346\226\207.py"'
            "\n"
            r'+++ "b/ui/\344\270\255\346\226\207.py"'
            "\n"
            "@@ -1,0 +1,2 @@\n"
            "+x = 1\n"
            "+y = 2\n"
        )

        def fake_run(cmd, **kwargs):
            if cmd[1] == "merge-base":
                return _FakeResult(0, "mb1111\n")
            return _FakeResult(0, diff)

        monkeypatch.setattr(m.subprocess, "run", fake_run)
        monkeypatch.setattr(m, "ROOT", tmp_path)
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(
            json.dumps({"files": {"ui/中文.py": {"executed_lines": [1], "missing_lines": [2]}}}),
            encoding="utf-8",
        )
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file), "--strict", "--threshold", "80") == 1

    def test_strict_below_threshold_returns_1(self, monkeypatch, tmp_path: Path):
        """--strict 且覆盖率低于阈值 → exit 1（既有阈值语义不变）。"""
        import check_diff_coverage as m

        monkeypatch.setattr(m, "get_diff_added_lines", lambda base: {"app/foo.py": [1, 2]})
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(
            json.dumps({"files": {"app/foo.py": {"executed_lines": [1], "missing_lines": [2]}}}),
            encoding="utf-8",
        )
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file), "--strict", "--threshold", "80") == 1


class TestMainEmptyDenominator:
    """main: total==0 的两种语义必须区分，不得一律按 100% 假通过。

    A) diff 仅含非可执行行（文件已被 coverage 统计，或匹配 omit）→ exit 0
    B) diff 含可执行变更行但文件未被 coverage 统计 → exit 2（fail-closed）
    """

    def _prepare(self, monkeypatch, tmp_path: Path, files: dict, diff_lines: dict[str, list[int]]) -> Path:
        import check_diff_coverage as m

        monkeypatch.setattr(m, "ROOT", tmp_path)
        monkeypatch.setattr(m, "get_diff_added_lines", lambda base: diff_lines)
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps({"files": files}), encoding="utf-8")
        return cov_file

    def _write_source(self, tmp_path: Path, relpath: str, lines: list[str]) -> None:
        source = tmp_path / relpath
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_a_measured_file_non_executable_only_returns_0(self, monkeypatch, tmp_path: Path):
        """A: 文件已被 coverage 统计，diff 行均为注释/空行 → 合法跳过 exit 0。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"app/foo.py": {"executed_lines": [1], "missing_lines": []}},
            {"app/foo.py": [2, 3]},
        )
        self._write_source(tmp_path, "app/foo.py", ["x = 1", "# comment", ""])
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file), "--strict") == 0

    def test_a_omitted_file_returns_0(self, monkeypatch, tmp_path: Path):
        """A: 文件匹配 coverage omit（刻意不计入）→ 不惩罚其新增行，exit 0。"""
        (tmp_path / "pyproject.toml").write_text("[tool.coverage.run]\nomit = ['main.py']\n", encoding="utf-8")
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"app/foo.py": {"executed_lines": [1], "missing_lines": []}},
            {"main.py": [2]},
        )
        # main.py 不存在：若 omit 豁免失效会按可执行行 fail-closed exit 2
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file)) == 0

    def test_a_unmeasured_file_comment_only_returns_0(self, monkeypatch, tmp_path: Path):
        """A: 文件未被统计，但新增行均为注释 → 合法跳过 exit 0（不误杀纯注释改动）。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"app/other.py": {"executed_lines": [1], "missing_lines": []}},
            {"app/foo.py": [2]},
        )
        self._write_source(tmp_path, "app/foo.py", ["x = 1", "# comment only"])
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file)) == 0

    def test_b_unmeasured_file_executable_returns_2(self, monkeypatch, tmp_path: Path):
        """B: 文件未被 coverage 统计且新增行是代码 → exit 2（原缺陷的假通过场景）。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"app/other.py": {"executed_lines": [1], "missing_lines": []}},
            {"app/foo.py": [2]},
        )
        self._write_source(tmp_path, "app/foo.py", ["x = 1", "y = 2"])
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file)) == 2

    def test_b_unreadable_unmeasured_file_returns_2(self, monkeypatch, tmp_path: Path):
        """B: 文件未收录且无法读取源码 → 无法判定可执行性，exit 2（fail-closed）。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"app/other.py": {"executed_lines": [1], "missing_lines": []}},
            {"app/missing.py": [10]},
        )
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file)) == 2

    def test_b_with_nonzero_denominator_still_returns_2(self, monkeypatch, tmp_path: Path):
        """B: 即使另有可统计文件（total>0），未统计文件的可执行变更仍须 fail-closed。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {
                "app/covered.py": {"executed_lines": [1], "missing_lines": []},
                "app/other.py": {"executed_lines": [1], "missing_lines": []},
            },
            {"app/covered.py": [1], "app/foo.py": [2]},
        )
        self._write_source(tmp_path, "app/foo.py", ["x = 1", "y = 2"])
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file), "--strict") == 2

    def test_b_fail_closed_even_in_advisory_mode(self, monkeypatch, tmp_path: Path):
        """B: advisory 模式（未传 --strict）也必须 exit 2，不得仅在 strict 下拦截。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"app/other.py": {"executed_lines": [1], "missing_lines": []}},
            {"app/foo.py": [2]},
        )
        self._write_source(tmp_path, "app/foo.py", ["x = 1", "y = 2"])
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file)) == 2


# ============================================================================
# main: 已记录但缺测量数组/statements 为空（D22-003）必须 fail-closed
# ============================================================================


class TestMainRecordedButUnmeasured:
    """main: 「键存在」不等于「已测量」，不得因 statements 为空而静默 exit 0。"""

    def _prepare(self, monkeypatch, tmp_path: Path, files: dict, diff_lines: dict[str, list[int]]) -> Path:
        import check_diff_coverage as m

        monkeypatch.setattr(m, "ROOT", tmp_path)
        monkeypatch.setattr(m, "get_diff_added_lines", lambda base: diff_lines)
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps({"files": files}), encoding="utf-8")
        return cov_file

    def _write_source(self, tmp_path: Path, relpath: str, lines: list[str]) -> None:
        source = tmp_path / relpath
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_missing_arrays_returns_2(self, monkeypatch, tmp_path: Path):
        """条目为空对象（缺测量数组）+ 可执行 diff → exit 2（D22-003 原假通过场景）。"""
        cov_file = self._prepare(monkeypatch, tmp_path, {"config.py": {}}, {"config.py": [1]})
        self._write_source(tmp_path, "config.py", ["x = 1"])
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file)) == 2

    def test_empty_arrays_with_executable_diff_returns_2(self, monkeypatch, tmp_path: Path):
        """空测量数组 + 可执行 diff → exit 2（不得把空 statements 当测量完成）。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"config.py": {"executed_lines": [], "missing_lines": []}},
            {"config.py": [1]},
        )
        self._write_source(tmp_path, "config.py", ["x = 1"])
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file), "--strict") == 2

    def test_empty_arrays_with_comment_only_diff_returns_0(self, monkeypatch, tmp_path: Path):
        """合法 0 statement 文件仅注释新增 → 保留合法跳过（exit 0），不误杀。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"config.py": {"executed_lines": [], "missing_lines": []}},
            {"config.py": [2]},
        )
        self._write_source(tmp_path, "config.py", ["x = 1", "# comment"])
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file)) == 0

    def test_invalid_line_element_returns_2(self, monkeypatch, tmp_path: Path):
        """测量数组含错型元素（bool）→ exit 2，不得崩溃或放行。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"config.py": {"executed_lines": [True], "missing_lines": []}},
            {"config.py": [1]},
        )
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file)) == 2

    def test_exact_threshold_returns_0(self, monkeypatch, tmp_path: Path):
        """正常 80%（4/5）且 --strict --threshold 80 → exit 0（阈值边界不变）。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"app/foo.py": {"executed_lines": [1, 2, 3, 4], "missing_lines": [5]}},
            {"app/foo.py": [1, 2, 3, 4, 5]},
        )
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file), "--strict", "--threshold", "80") == 0

    def test_measured_file_non_executable_diff_returns_0(self, monkeypatch, tmp_path: Path):
        """文件正常测量、diff 仅注释 → 合法跳过 exit 0（既有语义不退化）。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"app/foo.py": {"executed_lines": [1], "missing_lines": []}},
            {"app/foo.py": [2]},
        )
        self._write_source(tmp_path, "app/foo.py", ["x = 1", "# comment"])
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file)) == 0


# ============================================================================
# main: --include-branches（行 + 分支联合口径）
# ============================================================================


class TestMainIncludeBranches:
    """main: 分支维度默认 advisory；--include-branches 才纳入分母与阈值。"""

    def _prepare(self, monkeypatch, tmp_path: Path, coverage_files: dict, diff_lines: dict[str, list[int]]) -> Path:
        import check_diff_coverage as m

        monkeypatch.setattr(m, "ROOT", tmp_path)
        monkeypatch.setattr(m, "get_diff_added_lines", lambda base: diff_lines)
        cov_file = tmp_path / "coverage.json"
        cov_file.write_text(json.dumps({"files": coverage_files}), encoding="utf-8")
        return cov_file

    @staticmethod
    def _branch_entry(executed_branches: list, missing_branches: list) -> dict:
        return {
            "executed_lines": [1, 2, 3],
            "missing_lines": [],
            "executed_branches": executed_branches,
            "missing_branches": missing_branches,
        }

    def test_default_is_advisory_and_exit_0(self, monkeypatch, tmp_path: Path):
        """默认模式：行 100% 但分支跳转缺失 → 仅 warning，--strict 仍 exit 0。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"app/foo.py": self._branch_entry([[1, 2]], [[1, 3]])},
            {"app/foo.py": [1]},
        )
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file), "--strict", "--threshold", "80") == 0

    def test_include_branches_moves_denominator_and_fails(self, monkeypatch, tmp_path: Path):
        """--include-branches：行 100% + 分支 1/2 → 联合 2/3 低于 80 → exit 1。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"app/foo.py": self._branch_entry([[1, 2]], [[1, 3]])},
            {"app/foo.py": [1]},
        )
        assert _invoke_main(monkeypatch, "--coverage-file", str(cov_file), "--strict", "--threshold", "80") == 0
        assert (
            _invoke_main(
                monkeypatch,
                "--coverage-file",
                str(cov_file),
                "--strict",
                "--threshold",
                "80",
                "--include-branches",
            )
            == 1
        )

    def test_include_branches_fully_covered_exit_0(self, monkeypatch, tmp_path: Path):
        """--include-branches 且变更行分支全执行 → exit 0。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"app/foo.py": self._branch_entry([[1, 2], [1, 3]], [])},
            {"app/foo.py": [1]},
        )
        assert (
            _invoke_main(
                monkeypatch,
                "--coverage-file",
                str(cov_file),
                "--strict",
                "--threshold",
                "80",
                "--include-branches",
            )
            == 0
        )

    def test_include_branches_without_branch_data_returns_2(self, monkeypatch, tmp_path: Path):
        """--include-branches 但 coverage 无分支数组 → fail-closed exit 2（不得退化为仅行）。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"app/foo.py": {"executed_lines": [1], "missing_lines": []}},
            {"app/foo.py": [1]},
        )
        assert (
            _invoke_main(
                monkeypatch,
                "--coverage-file",
                str(cov_file),
                "--strict",
                "--threshold",
                "80",
                "--include-branches",
            )
            == 2
        )

    def test_include_branches_empty_arrays_exit_0(self, monkeypatch, tmp_path: Path):
        """分支数组为空（文件无分支）≠ 缺数据，--include-branches 正常放行。"""
        cov_file = self._prepare(
            monkeypatch,
            tmp_path,
            {
                "app/foo.py": {
                    "executed_lines": [1],
                    "missing_lines": [],
                    "executed_branches": [],
                    "missing_branches": [],
                }
            },
            {"app/foo.py": [1]},
        )
        assert (
            _invoke_main(
                monkeypatch,
                "--coverage-file",
                str(cov_file),
                "--strict",
                "--threshold",
                "80",
                "--include-branches",
            )
            == 0
        )


# ============================================================================
# CI workflow: diff-coverage 步骤必须保留完整历史
# ============================================================================


class TestCiWorkflowDiffCoverage:
    """CI diff-coverage 步骤必须使用完整历史。

    回归：checkout ``fetch-depth: 0`` 后，步骤内再执行 ``git fetch --depth=1 origin main``
    会把 origin/main 变成浅提交，``git merge-base`` 不可算，脚本 fail-closed exit 2，
    导致所有 PR 的 Unit & Integration Tests 误失败（与分支内容无关）。
    """

    WORKFLOW = ROOT / ".github" / "workflows" / "ci_cd.yml"

    def _step_block(self) -> str:
        text = self.WORKFLOW.read_text(encoding="utf-8")
        assert "- name: Check diff coverage" in text, "CI 必须包含 diff-coverage 步骤"
        return text.split("- name: Check diff coverage", 1)[1].split("\n      - name:", 1)[0]

    def test_checkout_fetches_full_history(self) -> None:
        text = self.WORKFLOW.read_text(encoding="utf-8")
        assert "fetch-depth: 0" in text, "diff-coverage 依赖完整历史，checkout 必须 fetch-depth: 0"

    def test_diff_coverage_step_does_not_shallow_fetch(self) -> None:
        step = self._step_block()
        assert "git fetch --depth=1" not in step, "浅取会破坏 merge-base，导致 diff-coverage fail-closed"
        assert 'git fetch --no-tags origin "$BASE"' in step
        assert "check_diff_coverage.py" in step

    def _diff_coverage_step(self) -> dict:
        """按 YAML 结构取出 `Check diff coverage` 步骤（验证步骤级 `if` 与命令）。"""
        workflow = yaml.safe_load(self.WORKFLOW.read_text(encoding="utf-8"))
        steps = workflow["jobs"]["ci-coverage"]["steps"]
        matches = [step for step in steps if step.get("name") == "Check diff coverage"]
        assert len(matches) == 1, "ci-coverage 必须恰有一个 `Check diff coverage` 步骤"
        return matches[0]

    def test_diff_coverage_only_runs_on_pr_and_merge_group(self) -> None:
        """事件守卫：push main / schedule 上不运行（无差异，空跑 fetch + 0 行 diff）。"""
        step = self._diff_coverage_step()
        guard = step.get("if")
        assert isinstance(guard, str), "Check diff coverage 必须有步骤级 `if` 事件守卫"
        assert "github.event_name == 'pull_request'" in guard
        assert "github.event_name == 'merge_group'" in guard
        assert "always()" not in guard, "不得用 always() 绕过事件守卫"
        assert step.get("continue-on-error") is None, "不得以 continue-on-error 放宽门禁"

    def test_diff_coverage_base_resolution_covers_merge_group(self) -> None:
        """merge_group 无 pull_request.base.ref，须回落到 merge_group.base_ref 并剥离 refs/heads/。"""
        run = self._diff_coverage_step()["run"]
        assert "github.event.merge_group.base_ref" in run
        assert 'BASE="${BASE#refs/heads/}"' in run
        assert 'BASE="${BASE:-main}"' in run
