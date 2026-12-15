import ast
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
import pytest

from core.i18n import I18n


pytestmark = pytest.mark.unit

_CJK_PATTERN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")

# OSS-04：动态引用键白名单与死键扫描口径已下沉 scripts/ratchet_common.py
# （测试与常驻 `--i18n-guard` 共用，避免两份实现漂移；白名单仍精确枚举，非前缀豁免）。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts"))

from ratchet_common import (  # noqa: E402 - sys.path 注入后导入
    I18N_BASELINE_DEFAULT,
    I18N_DYNAMIC_KEY_ALLOWLIST as _DYNAMIC_KEY_ALLOWLIST,
    RatchetError,
    collect_unreferenced_i18n_keys,
    i18n_growth_violations,
    load_i18n_baseline,
)


def _load_baseline_with_ratchet(baseline_path: Path) -> tuple[set[str], int]:
    """读取 i18n 死键 baseline 并校验 count 自洽。

    棘轮单调性不再依赖硬编码 ``_BASELINE_CEILING``：由 ``--i18n-guard``（常驻 CI）与
    本文件「相对 origin/main 前一版本只减不增」断言守护；``load_i18n_baseline`` 对
    ``count != len(keys)`` 直接 fail-closed（改 count 冒充收缩会被拦截）。
    """
    return load_i18n_baseline(baseline_path)


def _previous_baseline_keys() -> set[str] | None:
    """读取 origin/main 上的前一版本 baseline keys（不可用时返回 None，仅本机浅历史降级）。"""
    result = subprocess.run(
        ["git", "show", f"origin/main:{I18N_BASELINE_DEFAULT}"],
        cwd=Path(__file__).resolve().parent.parent.parent,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode != 0:
        return None
    try:
        document = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    keys = document.get("keys") if isinstance(document, dict) else None
    return {key for key in keys if isinstance(key, str)} if isinstance(keys, list) else None


def _collect_duplicate_keys(path: Path) -> list[str]:
    """读取 locale JSON 并返回重复出现的键。

    ``json.load`` 对重复键静默取后者，重复定义会让「文件里看到的文本」与
    「运行时实际生效的文本」不一致，故须用 ``object_pairs_hook`` 逐对检查。
    """
    duplicates: list[str] = []
    seen: set[str] = set()

    def _hook(pairs: list[tuple[str, object]]) -> dict[str, object]:
        for key, _ in pairs:
            if key in seen:
                duplicates.append(key)
            seen.add(key)
        return dict(pairs)

    with open(path, encoding="utf-8") as f:
        json.load(f, object_pairs_hook=_hook)
    return duplicates


class TestI18nKeysCompleteness(unittest.TestCase):
    LOCALES_DIR = Path(__file__).parent.parent.parent / "locales"

    def _load_keys(self, locale: str) -> set[str]:
        path = self.LOCALES_DIR / locale / "strings.json"
        with open(path, encoding="utf-8") as f:
            return set(json.load(f).keys())

    def test_zh_cn_and_en_us_have_same_keys(self):
        zh_keys = self._load_keys("zh_CN")
        en_keys = self._load_keys("en_US")

        missing_in_en = zh_keys - en_keys
        missing_in_zh = en_keys - zh_keys

        self.assertFalse(
            missing_in_en,
            f"Keys in zh_CN but missing from en_US: {sorted(missing_in_en)[:20]}",
        )
        self.assertFalse(
            missing_in_zh,
            f"Keys in en_US but missing from zh_CN: {sorted(missing_in_zh)[:20]}",
        )

    def test_locale_files_have_no_duplicate_keys(self):
        """T-13: 两份 locale JSON 不得存在重复键。

        ``json.load`` 对重复键静默取后者，同一文件里的两份定义会让
        「文件里看到的文本」与「运行时实际生效的文本」不一致，且易漏改其中一份。
        历史事故：``screener_preset_saved`` / ``_deleted`` 等 7 键各定义两次，
        后者含 ``{name}`` 而调用方未传参，用户看到字面 ``{name}``。
        """
        for locale in ("zh_CN", "en_US"):
            path = self.LOCALES_DIR / locale / "strings.json"
            duplicates = _collect_duplicate_keys(path)
            self.assertFalse(
                duplicates,
                f"{locale}/strings.json 存在重复键（json.load 只保留最后一个定义）: {duplicates}",
            )

    def test_screener_section_titles_are_neutral(self):
        """CRITICAL-01: 结果区三分区标题不得含投资判断语义 (推荐/看好/买入 等)。

        分区标题只应表达 AI 处理状态 (是否分析 / 评分), 不得把内部状态表述成买入建议,
        否则用户会据分区标题误判 AI 给了买入结论 (投资判断交由每行 ai_score 数值承载)。
        """
        forbidden = {
            "zh_CN": ("推荐", "看好", "买入", "建议买", "值得买"),
            "en_US": ("recommend", "bullish", "buy", "outperform", "overweight"),
        }
        for locale, words in forbidden.items():
            with open(self.LOCALES_DIR / locale / "strings.json", encoding="utf-8") as f:
                data = json.load(f)
            for key, value in data.items():
                if not key.startswith("screener_section_"):
                    continue
                lowered = value.lower()
                for word in words:
                    self.assertNotIn(
                        word,
                        lowered,
                        f"{locale} {key} 分区标题含投资判断语义 '{word}': {value!r}",
                    )

    def test_data_dictionary_i18n_keys_exist(self):
        from data.data_dictionary import TABLE_DEFINITIONS, column_i18n_key, columns_of

        zh_keys = self._load_keys("zh_CN")
        en_keys = self._load_keys("en_US")

        # OSS-01：表 alias 仍来自 TABLE_DEFINITIONS 表级元数据；列级 i18n key 经
        # column_i18n_key 统一解析（非 None 时必须在 zh/en 两个 locale 中定义）。
        missing_aliases_zh: list[str] = []
        missing_aliases_en: list[str] = []
        missing_cols_zh: list[str] = []
        missing_cols_en: list[str] = []
        for table_name, meta in TABLE_DEFINITIONS.items():
            alias = meta.get("alias")
            if alias:
                if alias not in zh_keys:
                    missing_aliases_zh.append(f"{table_name}:{alias}")
                if alias not in en_keys:
                    missing_aliases_en.append(f"{table_name}:{alias}")
            for col_name in columns_of(table_name):
                i18n_key = column_i18n_key(table_name, col_name)
                if i18n_key is None:
                    continue  # 无标签（回退裸列名），不要求 locale 存在
                if i18n_key not in zh_keys:
                    missing_cols_zh.append(f"{table_name}.{col_name}:{i18n_key}")
                if i18n_key not in en_keys:
                    missing_cols_en.append(f"{table_name}.{col_name}:{i18n_key}")

        self.assertFalse(
            missing_aliases_zh,
            f"Missing table alias i18n keys in zh_CN: {missing_aliases_zh[:10]}",
        )
        self.assertFalse(
            missing_aliases_en,
            f"Missing table alias i18n keys in en_US: {missing_aliases_en[:10]}",
        )
        self.assertFalse(
            missing_cols_zh,
            f"Missing column i18n keys in zh_CN: {missing_cols_zh[:10]}",
        )
        self.assertFalse(
            missing_cols_en,
            f"Missing column i18n keys in en_US: {missing_cols_en[:10]}",
        )

    def test_common_columns_i18n_keys_exist(self):
        """OSS-01B: COMMON_COLUMNS 全量兜底键必须在 zh/en locale 中定义。

        列级 i18n key 经 column_i18n_key 从 ORM 列派生，不属于任何 ORM 列的
        COMMON_COLUMNS 条目（如 rsi_6 / volume 等动态列）不会被
        test_data_dictionary_i18n_keys_exist 遍历到，须在此独立守护双语存在性。
        """
        from data.data_dictionary import COMMON_COLUMNS

        zh_keys = self._load_keys("zh_CN")
        en_keys = self._load_keys("en_US")

        missing_zh = sorted({k for k in COMMON_COLUMNS.values() if k not in zh_keys})
        missing_en = sorted({k for k in COMMON_COLUMNS.values() if k not in en_keys})

        self.assertFalse(
            missing_zh,
            f"Missing COMMON_COLUMNS i18n keys in zh_CN: {missing_zh}",
        )
        self.assertFalse(
            missing_en,
            f"Missing COMMON_COLUMNS i18n keys in en_US: {missing_en}",
        )

    def test_no_empty_values(self):
        for locale in ["zh_CN", "en_US"]:
            path = self.LOCALES_DIR / locale / "strings.json"
            with open(path, encoding="utf-8") as f:
                data = json.load(f)

            empty_keys = [k for k, v in data.items() if not v or not v.strip()]
            self.assertFalse(
                empty_keys,
                f"Empty values in {locale}: {empty_keys[:10]}",
            )

    def test_main_py_i18n_keys_exist(self):
        """Verify all i18n keys used in main.py exist in both locale files."""
        zh_keys = self._load_keys("zh_CN")
        en_keys = self._load_keys("en_US")

        required_keys = [
            "error_db_init_failed",
            "error_db_engine_missing",
            "warning_skip_db",
            "retry",
            "skip",
            "app_title",
            "exit_confirm_title",
            "exit_confirm_content",
            "common_cancel",
            "common_confirm",
            "db_upgrade_needed_title",
            "db_upgrade_needed_content",
            "db_upgrade_btn",
            "db_upgrade_in_progress_title",
            "db_upgrade_in_progress_content",
            "db_upgrade_success_title",
            "db_upgrade_success_content",
            "db_upgrade_error_title",
            "db_upgrade_error_content",
            "exit_program",
            "retry_upgrade",
        ]

        missing_zh = [k for k in required_keys if k not in zh_keys]
        missing_en = [k for k in required_keys if k not in en_keys]

        self.assertFalse(missing_zh, f"Missing main.py keys in zh_CN: {missing_zh}")
        self.assertFalse(missing_en, f"Missing main.py keys in en_US: {missing_en}")

    def test_deprecated_qfq_keys_removed(self):
        """P0-1: col_qfq_* keys should be removed since qfq columns no longer exist in DB."""
        zh_keys = self._load_keys("zh_CN")
        en_keys = self._load_keys("en_US")

        deprecated_keys = {
            "col_qfq_open",
            "col_qfq_high",
            "col_qfq_low",
            "col_qfq_close",
        }

        remaining_zh = deprecated_keys & zh_keys
        remaining_en = deprecated_keys & en_keys

        self.assertFalse(remaining_zh, f"Deprecated qfq keys still in zh_CN: {remaining_zh}")
        self.assertFalse(remaining_en, f"Deprecated qfq keys still in en_US: {remaining_en}")

    def test_db_upgrade_skip_key_removed(self):
        """P0-6: db_upgrade_skip key should be removed since upgrade is now mandatory."""
        zh_keys = self._load_keys("zh_CN")
        en_keys = self._load_keys("en_US")

        deprecated_key = "db_upgrade_skip"

        self.assertNotIn(deprecated_key, zh_keys, f"Deprecated key '{deprecated_key}' still in zh_CN")
        self.assertNotIn(deprecated_key, en_keys, f"Deprecated key '{deprecated_key}' still in en_US")

    def test_no_chinese_fallback_in_i18n_get(self):
        """UI-003: I18n.get() default parameter must not contain CJK characters.

        Chinese fallback values silently mask missing keys in non-Chinese locales.
        All i18n text should live in locale files; if a key is missing, the warning
        log (triggered when default=None) makes the gap visible.

        Note: Dynamic defaults (e.g. I18n.get(warning, warning)) cannot be detected
        by AST analysis. These are manually verified to use English enum values only:
        - screener_view.py / ai_brain_tab.py: validate_prompt() returns English keys
        - news_feed.py: news tags are English enums (stock, policy, etc.)
        - ai_service.py: AI classification codes are English enums
        """
        project_root = Path(__file__).parent.parent.parent
        violations: list[str] = []

        for py_file in project_root.rglob("*.py"):
            # Skip test directories and virtual environments
            parts = py_file.relative_to(project_root).parts
            if parts[0] in (
                "tests",
                "scripts",
                ".venv",
                "venv",
                "node_modules",
                ".worktrees",
                ".git",
                "tiktoken_cache",
            ):
                continue

            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))

            for node in ast.walk(tree):
                # Match I18n.get(...) calls
                if not isinstance(node, ast.Call):
                    continue
                if not (isinstance(node.func, ast.Attribute) and node.func.attr == "get"):
                    continue
                if not (isinstance(node.func.value, ast.Name) and node.func.value.id == "I18n"):
                    continue

                # Check positional default (2nd arg)
                if len(node.args) >= 2:
                    val = node.args[1]
                    if isinstance(val, ast.Constant) and isinstance(val.value, str):
                        if _CJK_PATTERN.search(val.value):
                            key_name = (
                                node.args[0].value
                                if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
                                else "?"
                            )
                            rel = py_file.relative_to(project_root)
                            violations.append(f'{rel}:{node.lineno} key="{key_name}" (positional default)')

                # Check keyword default=
                for kw in node.keywords:
                    if kw.arg == "default" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        if _CJK_PATTERN.search(kw.value.value):
                            key_name = (
                                node.args[0].value
                                if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
                                else "?"
                            )
                            rel = py_file.relative_to(project_root)
                            violations.append(f'{rel}:{node.lineno} key="{key_name}" (keyword default)')

        self.assertFalse(
            violations,
            f"Found {len(violations)} I18n.get() calls with CJK fallback defaults:\n" + "\n".join(violations),
        )

    def test_no_new_unreferenced_i18n_keys(self):
        """UIX-16: Ratchet baseline gate for dead / unreferenced i18n keys.

        Every key defined in locales/zh_CN/strings.json must appear in Python AST string constants
        across the project, be covered by a dynamic-key allowlist / prefix, or be registered in
        tests/i18n_dead_keys_baseline.json. New unreferenced keys are forbidden; the total
        unreferenced key count is ratcheted (may only stay equal or decrease).

        OSS-01：``col_`` / ``tab_`` 等前缀为动态拼接键（``column_i18n_key`` / 表 alias 在
        运行时按 ``col_<列名>`` / ``tab_<表名>`` 拼接），AST 静态扫描无法检出它们的字面引用，
        属系统性假阳性，予以豁免（检视报告 §5 同款前缀白名单思路）。

        OSS-04 增强（a-e 五断言，堵检视报告 §5 复核发现的危害链）：
        1. 新增死键禁止 + 总数棘轮（原 UIX-16）
        2. allowlist ⊆ zh_keys：动态引用键误删 locale 定义时 FAIL（此前零拦截、运行时回退裸键名）
        3. baseline keys ⊆ zh_keys：死键清理须在同一提交原子完成「删 zh 键 + 删 en 键 +
           摘 baseline 键 + 减 count」四处修改（任一中间态提交都会被本组断言拦截）
        4. len(baseline keys) == count：baseline JSON 自洽，防 count 虚高静默放宽棘轮
        5. baseline 与 allowlist 互斥：动态活键不得登记进死键 baseline（语义分离）
        6. 跨版本只减不增：相对 origin/main 前一版本 baseline 不得出现新增键（替代原硬编码
           `_BASELINE_CEILING=214`）；浅历史下降级为「仅本版本自洽」，CI 的 `--i18n-guard`
           以 `--base`/`--main-tip` 双基准兜底
        """
        project_root = Path(__file__).parent.parent.parent
        baseline_path = project_root / "tests" / "i18n_dead_keys_baseline.json"
        self.assertTrue(baseline_path.exists(), f"Missing i18n dead keys baseline: {baseline_path}")

        baseline_keys, baseline_count = _load_baseline_with_ratchet(baseline_path)

        zh_keys = self._load_keys("zh_CN")

        # OSS-04 断言 d：动态活键与死键登记互斥
        overlap = baseline_keys & _DYNAMIC_KEY_ALLOWLIST
        self.assertFalse(
            overlap,
            f"以下动态引用活键被误登记进死键 baseline（应移入 _DYNAMIC_KEY_ALLOWLIST）: {sorted(overlap)}",
        )
        # OSS-04 断言 a：动态引用键必须在 locale 定义（误删会导致运行时回退裸键名）
        missing_dynamic = _DYNAMIC_KEY_ALLOWLIST - zh_keys
        self.assertFalse(
            missing_dynamic,
            f"动态引用键从 strings.json 丢失（运行时将回退裸键名）: {sorted(missing_dynamic)}；"
            f"若为有意下线，须先删除代码中的动态引用点并同步收缩 _DYNAMIC_KEY_ALLOWLIST",
        )
        # OSS-04 断言 b：baseline 死键须仍在 locale（清理须原子完成四处同步修改）
        vanished = baseline_keys - zh_keys
        self.assertFalse(
            vanished,
            f"baseline 登记的死键已从 strings.json 消失: {sorted(vanished)[:20]}；"
            f"清理死键须在同一提交完成：删 zh 键 + 删 en 键 + 摘 baseline 条目 + 减 count",
        )

        _, unreferenced_keys = collect_unreferenced_i18n_keys(project_root)
        new_unreferenced = unreferenced_keys - baseline_keys

        self.assertFalse(
            new_unreferenced,
            f"New unreferenced / dead i18n keys detected (not in baseline or code): {sorted(new_unreferenced)[:20]}",
        )
        self.assertLessEqual(
            len(unreferenced_keys),
            baseline_count,
            f"Unreferenced i18n keys count ({len(unreferenced_keys)}) exceeded baseline ({baseline_count}). "
            f"Ratchet invariant violated: dead key count may only decrease.",
        )

        # OSS-04 跨版本守卫（替代原硬编码 _BASELINE_CEILING=214）：相对 origin/main
        # 前一版本 baseline 只减不增；浅历史/无远端时降级为「仅本版本自洽」（CI 的
        # --i18n-guard 会以 --require 语义兜底）。
        previous_keys = _previous_baseline_keys()
        if previous_keys is not None:
            growth = i18n_growth_violations(previous_keys, baseline_keys)
            self.assertFalse(
                growth,
                "i18n 死键 baseline 相对 origin/main 出现新增（只减不增）："
                f"{growth}；新增未引用键须先修复引用，不得登记进 baseline",
            )


@pytest.fixture()
def isolated_i18n():
    """隔离 I18n 全局状态，避免 locale/缓存污染其他用例（R7 同款做法）。"""
    saved_listeners = list(I18n._listeners) if I18n._listeners else None
    I18n._initialized = False
    I18n._locale = "zh_CN"
    I18n._strings_cache = {}
    I18n._missing_keys = {}
    I18n.initialize("zh_CN")
    yield I18n
    I18n._listeners = saved_listeners
    I18n._initialized = False
    I18n._locale = "zh_CN"
    I18n._strings_cache = {}
    I18n._missing_keys = {}


class TestScreenerPresetMessageRendering:
    """T-13: 方案操作提示必须渲染出方案名，且不残留 ``{name}`` 占位符。

    这些 key 的模板含 ``{name}``，调用方漏传参时 ``I18n.get`` 会原样返回模板，
    用户看到字面 ``{name}``。本用例用真实 locale 数据锁定「传入 name → 正常渲染」。
    """

    _NAME_TEMPLATE_KEYS = (
        "screener_preset_saved",
        "screener_preset_deleted",
        "screener_preset_delete_failed",
        "screener_preset_loaded",
    )

    @pytest.mark.parametrize("locale", ["zh_CN", "en_US"])
    @pytest.mark.parametrize("key", _NAME_TEMPLATE_KEYS)
    def test_preset_message_renders_name_without_residual_placeholder(self, isolated_i18n, locale, key) -> None:
        rendered = isolated_i18n.get(key, locale=locale, name="示例方案")
        assert "{name}" not in rendered, f"{locale} {key} 渲染后仍残留占位符: {rendered!r}"
        assert "示例方案" in rendered, f"{locale} {key} 未渲染方案名: {rendered!r}"


def test_baseline_growth_rejected(tmp_path: Path) -> None:
    """负向用例：伪造「相对旧版本新增死键」的 baseline 必须被守卫拦截。

    不再依赖硬编码天花板：用 tmp_path 构造 old/new 两份 baseline，证明
    ``i18n_growth_violations`` 对新增键返回违规，且 ``load_i18n_baseline`` 对
    ``count != len(keys)`` 的伪造收缩 fail-closed（不污染真实 baseline）。
    """
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps({"count": 1, "keys": ["dead_key_0"]}), encoding="utf-8")
    current = tmp_path / "current.json"
    current.write_text(json.dumps({"count": 2, "keys": ["dead_key_0", "dead_key_1"]}), encoding="utf-8")

    previous_keys, previous_count = load_i18n_baseline(previous)
    current_keys, current_count = load_i18n_baseline(current)
    assert previous_count == 1
    assert current_count == 2
    violations = i18n_growth_violations(previous_keys, current_keys)
    assert violations, "新增死键必须被识别为违规"
    assert "新增死键" in violations[0]

    broken = tmp_path / "broken.json"
    broken.write_text(json.dumps({"count": 3, "keys": ["dead_key_0"]}), encoding="utf-8")
    with pytest.raises(RatchetError) as excinfo:
        load_i18n_baseline(broken)
    assert "count" in str(excinfo.value)


if __name__ == "__main__":
    unittest.main()
