"""Tests for scripts/check_per_file_coverage.py 分层覆盖率门禁 (D37).

验证:
- load_config: 读取 pyproject.toml [tool.custom_coverage]，返回默认阈值/分层列表/enforce 标志
- match_threshold: 最长前缀匹配，路径归一化，未匹配回退默认阈值
- main: coverage.json 输入校验（fail-closed）与 0/1/2 退出码
- 输入完整性: 全 0 语句 fail-closed；[tool.coverage.run].source 源码文件全覆盖核对
- 放宽例外复核期: 必带有效期、逾期 fail-closed、临近到期提醒、僵尸登记回收
- 存量单调水位过渡清单: 实测=下限通过 / 低于下限失败 / 已达阈值提示删条目 / 僵尸条目失败 /
  配置缺失 fail-closed / 判定优先级（放宽例外 > 过渡清单 > 分层阈值）/ enforce_layered=true 回归
"""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.meta]

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_per_file_coverage  # noqa: E402 - sys.path 注入后导入
from check_per_file_coverage import (  # noqa: E402 - sys.path 注入后导入
    CoverageDataError,
    Floors,
    _bp_of,
    _report_layered,
    _validate_file_entry,
    iter_source_files,
    load_config,
    load_reevaluate_windows,
    load_source_scope,
    match_threshold,
    review_exemptions,
)


# ============================================================================
# load_config: 读取 pyproject.toml 配置
# ============================================================================


class TestLoadConfig:
    """load_config: 读取 [tool.custom_coverage] 配置."""

    def test_returns_default_threshold(self):
        default, _, _ = load_config()
        assert default == 80

    def test_returns_layered_thresholds_sorted_by_length_desc(self):
        _, layered, _ = load_config()
        prefixes = [p for p, _ in layered]
        # 目录分层 + 文件级条目（2026-11-16 Agent 特性登记平台性覆盖来源例外）
        assert {"services/", "strategies/", "data/", "ui/"} <= set(prefixes)
        # 目录分层按长度降序居末：strategies/ (11) > services/ (9) > data/ (5) > ui/ (3)
        assert prefixes[-4:] == ["strategies/", "services/", "data/", "ui/"]
        # 其余为文件级条目（精确路径匹配，长度均大于目录前缀）
        assert all(prefix.endswith(".py") for prefix in prefixes[:-4])

    def test_returns_enforce_layered_flag(self):
        _, _, enforce = load_config()
        # 分层渐进棘轮已落地：enforce_layered = true（新文件立即适用分层阈值）
        assert enforce is True

    def test_layered_thresholds_values(self):
        _, layered, _ = load_config()
        thresholds = dict(layered)
        assert thresholds["services/"] == 90
        assert thresholds["strategies/"] == 90
        assert thresholds["data/"] == 90
        assert thresholds["ui/"] == 85


# ============================================================================
# match_threshold: 最长前缀匹配
# ============================================================================


class TestMatchThreshold:
    """match_threshold: 按目录分层匹配阈值."""

    LAYERED = [
        ("strategies/", 90),
        ("services/", 90),
        ("data/", 90),
        ("ui/", 85),
    ]

    def test_services_matches_90(self):
        threshold, prefix = match_threshold("services/embedded_pg_maintenance_service.py", 80, self.LAYERED)
        assert threshold == 90
        assert prefix == "services/"

    def test_strategies_matches_90(self):
        threshold, prefix = match_threshold("strategies/base_strategy.py", 80, self.LAYERED)
        assert threshold == 90
        assert prefix == "strategies/"

    def test_ui_matches_85(self):
        threshold, prefix = match_threshold("ui/viewmodels/backup_restore_view_model.py", 80, self.LAYERED)
        assert threshold == 85
        assert prefix == "ui/"

    def test_data_matches_90(self):
        threshold, prefix = match_threshold("data/persistence/daos/base_dao.py", 80, self.LAYERED)
        assert threshold == 90
        assert prefix == "data/"

    def test_app_falls_back_to_default(self):
        threshold, prefix = match_threshold("app/bootstrap.py", 80, self.LAYERED)
        assert threshold == 80
        assert prefix is None

    def test_utils_falls_back_to_default(self):
        threshold, prefix = match_threshold("utils/singleton_registry.py", 80, self.LAYERED)
        assert threshold == 80
        assert prefix is None

    def test_core_falls_back_to_default(self):
        threshold, prefix = match_threshold("core/i18n.py", 80, self.LAYERED)
        assert threshold == 80
        assert prefix is None

    def test_longest_prefix_wins(self):
        """嵌套目录最长前缀优先：data/sync/ 应匹配 data/ 而非更短的前缀."""
        layered = [
            ("data/", 90),
            ("data/sync/", 95),  # 更长的前缀
        ]
        # 按长度降序排序后 data/sync/ 优先
        layered_sorted = sorted(layered, key=lambda kv: len(kv[0]), reverse=True)
        threshold, prefix = match_threshold("data/sync/base.py", 80, layered_sorted)
        assert threshold == 95
        assert prefix == "data/sync/"

    def test_backslash_path_normalized(self):
        """Windows 反斜杠路径归一化为 / 后匹配."""
        threshold, prefix = match_threshold("services\\embedded_pg_maintenance_service.py", 80, self.LAYERED)
        assert threshold == 90
        assert prefix == "services/"

    def test_leading_dot_slash_stripped(self):
        threshold, prefix = match_threshold("./services/foo.py", 80, self.LAYERED)
        assert threshold == 90
        assert prefix == "services/"

    def test_no_partial_match_at_filename(self):
        """services_foo.py 不应匹配 services/ 前缀（需以 / 分隔）."""
        threshold, prefix = match_threshold("services_helper.py", 80, self.LAYERED)
        assert threshold == 80
        assert prefix is None

    def test_empty_layered_falls_back_to_default(self):
        threshold, prefix = match_threshold("services/foo.py", 80, [])
        assert threshold == 80
        assert prefix is None


class TestReportLayered:
    """review07-G14: _report_layered 分层达标率统计（不阻断，输出 stderr）。"""

    def test_groups_and_counts(self, capsys):
        files = {
            "services/foo.py": {"summary": {"percent_covered": 92.0, "num_statements": 100, "missing_lines": 8}},
            "services/bar.py": {"summary": {"percent_covered": 85.0, "num_statements": 100, "missing_lines": 15}},
            "strategies/baz.py": {"summary": {"percent_covered": 95.0, "num_statements": 50, "missing_lines": 3}},
            "core/corge.py": {"summary": {"percent_covered": 70.0, "num_statements": 20, "missing_lines": 6}},
        }
        layered = [("services/", 90), ("strategies/", 90)]
        _report_layered(files, 80, layered)
        err = capsys.readouterr().err
        assert "::warning::[分层覆盖率]" in err
        assert "services/    threshold=90%" in err
        assert "1/2 达标" in err  # services 92/85 → 1 达标 1 未达标
        assert "strategies/  threshold=90%" in err
        assert "core/corge.py" in err  # (default) 组未达标样例
        assert "(default)" in err

    def test_all_pass_no_below_samples(self, capsys):
        files = {
            "services/foo.py": {"summary": {"percent_covered": 95.0, "num_statements": 100, "missing_lines": 5}},
            "ui/bar.py": {"summary": {"percent_covered": 88.0, "num_statements": 40, "missing_lines": 4}},
        }
        layered = [("services/", 90), ("ui/", 85)]
        _report_layered(files, 80, layered)
        err = capsys.readouterr().err
        assert "2/2 达标" not in err  # 不同组各自统计，无此总体行
        assert "services/    threshold=90%  1/1 达标" in err
        assert "ui/          threshold=85%  1/1 达标" in err
        assert "未达标" not in err


# ============================================================================
# 源码范围配置: [tool.coverage.run] source / omit 单一正本
# ============================================================================


class TestSourceScopeConfig:
    """load_source_scope / iter_source_files：源码范围从 pyproject 读取，不在脚本内双写."""

    def test_real_pyproject_source_and_omit(self):
        sources, omits = load_source_scope()
        assert {"core", "data", "services", "strategies", "utils", "ui", "app"} <= set(sources)
        assert "main.py" in omits

    def test_all_real_source_specs_resolve(self):
        """真实仓库 source 条目必须全部可解析（防改名后门禁静默失效）。"""
        sources, _ = load_source_scope()
        files = list(iter_source_files(sources, check_per_file_coverage.ROOT))
        assert len(files) > 300
        assert all(path.endswith(".py") for path in files)
        assert not any("__pycache__" in path for path in files)
        # source 含顶层模块 main，omit 才把它排除出统计范围
        assert "main.py" in files

    def test_module_spec_other_than_py_suffix(self, tmp_path):
        (tmp_path / "config.py").write_text("x = 1\n", encoding="utf-8")
        assert list(iter_source_files(["config"], tmp_path)) == ["config.py"]

    def test_unresolvable_spec_raises(self, tmp_path):
        with pytest.raises(CoverageDataError, match="既非目录也非模块文件"):
            list(iter_source_files(["no_such_pkg"], tmp_path))

    def test_str_source_value_accepted(self, tmp_path):
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
        assert list(iter_source_files(["pkg"], tmp_path)) == ["pkg/a.py"]


# ============================================================================
# 放宽例外复核期: load_reevaluate_windows / review_exemptions
# ============================================================================


class TestReevaluateWindows:
    """豁免必带有效期：复核期配置读取与校验."""

    def test_real_config_covers_every_relaxed_entry(self):
        """每个低于默认阈值的放宽例外都必须有复核期，且复核期不得指向不存在的例外（僵尸回收）。"""
        default, layered, _ = load_config()
        windows = load_reevaluate_windows()
        assert set(windows) == {prefix for prefix, threshold in layered if threshold < default}

    def test_review_clean_when_window_valid(self):
        layered = [("services/", 90), ("services/fast.py", 70)]
        windows = {"services/fast.py": date(2026, 12, 14) + timedelta(days=180)}
        review = review_exemptions(layered, 80, windows, date(2026, 12, 14))
        assert review.errors == ()
        assert review.warnings == ()
        assert review.info and "services/fast.py" in review.info[0]

    def test_missing_window_is_error(self):
        review = review_exemptions([("services/fast.py", 70)], 80, {}, date(2026, 12, 14))
        assert len(review.errors) == 1
        assert "缺少 per_file_minimum_reevaluate_at 复核期" in review.errors[0]

    def test_expired_window_is_error(self):
        windows = {"services/fast.py": date(2026, 12, 1)}
        review = review_exemptions([("services/fast.py", 70)], 80, windows, date(2026, 12, 14))
        assert len(review.errors) == 1
        assert "已逾期 13 天" in review.errors[0]

    def test_over_max_window_is_error(self):
        windows = {"services/fast.py": date(2026, 12, 14) + timedelta(days=400)}
        review = review_exemptions([("services/fast.py", 70)], 80, windows, date(2026, 12, 14))
        assert len(review.errors) == 1
        assert "超过单次最长窗口" in review.errors[0]

    def test_soon_expiring_window_warns(self):
        windows = {"services/fast.py": date(2026, 12, 14) + timedelta(days=10)}
        review = review_exemptions([("services/fast.py", 70)], 80, windows, date(2026, 12, 14))
        assert review.errors == ()
        assert len(review.warnings) == 1
        assert "剩余 10 天" in review.warnings[0]

    def test_zombie_window_is_error(self):
        windows = {"services/gone.py": date(2026, 12, 14) + timedelta(days=180)}
        review = review_exemptions([("services/", 90)], 80, windows, date(2026, 12, 14))
        assert len(review.errors) == 1
        assert "僵尸豁免" in review.errors[0]

    def test_tighter_layered_entry_needs_no_window(self):
        """收紧分层（阈值高于默认）不是豁免，无需复核期。"""
        review = review_exemptions([("services/", 90)], 80, {}, date(2026, 12, 14))
        assert review.errors == ()
        assert review.warnings == ()
        assert review.info == ()


# ============================================================================
# main: coverage.json 输入校验（fail-closed）与退出码
# ============================================================================


def _entry(pct: float, stmts: int = 100, missing: int | None = None) -> dict:
    """构造合法的单文件 coverage 条目."""
    return {
        "summary": {
            "percent_covered": pct,
            "num_statements": stmts,
            "missing_lines": stmts - int(stmts * pct / 100) if missing is None else missing,
        }
    }


def _run_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    payload: object = None,
    raw: str | None = None,
    report: bool = False,
    layered: list[tuple[str, int]] | None = None,
    enforce: bool = False,
    windows: dict[str, date] | None = None,
    source_scope: tuple[list[str], list[str]] = ([], []),
    floors: dict[str, int] | None = None,
    floors_missing: bool = False,
    caps: list[tuple[str, int]] | None = None,
    files: list[str] | None = None,
) -> int:
    """在临时目录写入 coverage.json、替换 ROOT/配置后调用 main()."""
    coverage_file = tmp_path / "coverage.json"
    coverage_file.write_text(raw if raw is not None else json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(check_per_file_coverage, "ROOT", tmp_path)
    monkeypatch.setattr(check_per_file_coverage, "load_config", lambda: (80, layered or [], enforce))
    monkeypatch.setattr(check_per_file_coverage, "load_caps", lambda *a, **k: (85, caps or []))
    monkeypatch.setattr(check_per_file_coverage, "load_reevaluate_windows", lambda: dict(windows or {}))
    monkeypatch.setattr(check_per_file_coverage, "load_source_scope", lambda: source_scope)
    if not floors_missing:
        monkeypatch.setattr(
            check_per_file_coverage,
            "load_floors",
            lambda path, default_threshold, layered_cfg, *, missing_ok=False: Floors(
                floors=dict(floors or {}), history=()
            ),
        )
    argv = ["check_per_file_coverage.py"]
    if report:
        argv.append("--report")
    if files:
        argv.extend(["--files", *files])
    monkeypatch.setattr(sys, "argv", argv)
    return check_per_file_coverage.main()


def _future_window(days: int = 180) -> date:
    return date.today() + timedelta(days=days)


class TestMainInputValidation:
    """缺 files / 空 files / 损坏 JSON / 条目结构非法必须失败退出，不得判 PASS."""

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"files": {}},
            {"meta": {"version": "1"}},
            {"files": []},
        ],
    )
    def test_missing_or_empty_files_returns_2(self, tmp_path, monkeypatch, capsys, payload):
        assert _run_main(tmp_path, monkeypatch, payload=payload) == 2
        out = capsys.readouterr().out
        assert "ERROR" in out
        assert "PASS" not in out

    def test_non_dict_toplevel_returns_2(self, tmp_path, monkeypatch, capsys):
        assert _run_main(tmp_path, monkeypatch, payload=[1, 2, 3]) == 2
        assert "ERROR" in capsys.readouterr().out

    def test_broken_json_returns_2(self, tmp_path, monkeypatch, capsys):
        assert _run_main(tmp_path, monkeypatch, raw="{not json") == 2
        assert "ERROR" in capsys.readouterr().out

    def test_unreadable_file_returns_2(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(check_per_file_coverage, "ROOT", tmp_path)
        monkeypatch.setattr(check_per_file_coverage, "load_config", lambda: (80, [], False))
        monkeypatch.setattr(check_per_file_coverage, "load_reevaluate_windows", lambda: {})
        monkeypatch.setattr(check_per_file_coverage, "load_source_scope", lambda: ([], []))
        monkeypatch.setattr(sys, "argv", ["check_per_file_coverage.py"])
        assert check_per_file_coverage.main() == 2
        assert "ERROR" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "entry",
        [
            "not-a-dict",
            {"summary": "not-a-dict"},
            {"summary": {"num_statements": -1, "missing_lines": 0, "percent_covered": 90.0}},
            {"summary": {"num_statements": True, "missing_lines": 0, "percent_covered": 90.0}},
            {"summary": {"num_statements": 10.0, "missing_lines": 0, "percent_covered": 90.0}},
            {"summary": {"num_statements": 10, "missing_lines": 11, "percent_covered": 90.0}},
            {"summary": {"num_statements": 10, "missing_lines": -1, "percent_covered": 90.0}},
            {"summary": {"num_statements": 10, "missing_lines": True, "percent_covered": 90.0}},
            {"summary": {"num_statements": 10, "missing_lines": 0, "percent_covered": "90"}},
            {"summary": {"num_statements": 10, "missing_lines": 0, "percent_covered": True}},
            {"summary": {"num_statements": 10, "missing_lines": 0, "percent_covered": 101}},
            {"summary": {"num_statements": 10, "missing_lines": 0, "percent_covered": float("nan")}},
        ],
    )
    def test_invalid_file_entry_returns_2(self, tmp_path, monkeypatch, capsys, entry):
        assert _run_main(tmp_path, monkeypatch, payload={"files": {"app/foo.py": entry}}) == 2
        out = capsys.readouterr().out
        assert "ERROR" in out
        assert "PASS" not in out

    def test_non_str_files_key_rejected(self):
        with pytest.raises(CoverageDataError) as exc_info:
            _validate_file_entry(1, {"summary": {"num_statements": 10, "missing_lines": 0, "percent_covered": 90.0}})
        assert "files 键必须为字符串" in str(exc_info.value)


class TestMainInputIntegrity:
    """全 0 语句 = 采集故障，必须 fail-closed（exit 2），不得 SKIP/PASS."""

    def test_all_zero_statements_fails_closed(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {"app/empty.py": _entry(0, stmts=0, missing=0)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload) == 2
        out = capsys.readouterr().out
        assert "ERROR" in out
        assert "采集故障" in out
        assert "SKIP" not in out
        assert "PASS" not in out

    def test_all_zero_statements_report_mode_fails_closed(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {"app/empty.py": _entry(0, stmts=0, missing=0)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload, report=True) == 2
        captured = capsys.readouterr()
        assert "采集故障" in captured.out
        assert "::warning::[分层覆盖率]" not in captured.err

    def test_zero_statements_file_mixed_with_covered_file_passes(self, tmp_path, monkeypatch, capsys):
        """个别文件 0 语句（空 __init__.py）是正常现象，只有全部为 0 才判采集故障."""
        payload = {"files": {"app/empty.py": _entry(0, stmts=0, missing=0), "app/foo.py": _entry(90.0)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload) == 0
        assert "PASS" in capsys.readouterr().out


class TestMainSourceCompleteness:
    """[tool.coverage.run].source 源码文件必须全部出现在 coverage.json（防漏采静默通过）."""

    def _payload(self, *keys: str) -> dict:
        return {"files": {key: _entry(95.0) for key in keys}}

    def test_missing_source_file_fails_closed(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "services").mkdir()
        (tmp_path / "services" / "foo.py").write_text("x = 1\n", encoding="utf-8")
        assert (
            _run_main(tmp_path, monkeypatch, payload=self._payload("app/bar.py"), source_scope=(["services"], [])) == 2
        )
        out = capsys.readouterr().out
        assert "未出现在 coverage.json" in out
        assert "services/foo.py" in out

    def test_all_source_files_covered_passes(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "services").mkdir()
        (tmp_path / "services" / "foo.py").write_text("x = 1\n", encoding="utf-8")
        payload = self._payload("services/foo.py")
        assert _run_main(tmp_path, monkeypatch, payload=payload, source_scope=(["services"], [])) == 0
        assert "PASS" in capsys.readouterr().out

    def test_windows_backslash_key_normalized(self, tmp_path, monkeypatch, capsys):
        """coverage.json 在 Windows 上以反斜杠记录键，归一化后不得误判为漏采."""
        (tmp_path / "services").mkdir()
        (tmp_path / "services" / "foo.py").write_text("x = 1\n", encoding="utf-8")
        payload = self._payload("services\\foo.py")
        assert _run_main(tmp_path, monkeypatch, payload=payload, source_scope=(["services"], [])) == 0

    def test_absolute_coverage_key_normalized(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "services").mkdir()
        (tmp_path / "services" / "foo.py").write_text("x = 1\n", encoding="utf-8")
        absolute = (tmp_path / "services" / "foo.py").as_posix()
        payload = self._payload(absolute)
        assert _run_main(tmp_path, monkeypatch, payload=payload, source_scope=(["services"], [])) == 0

    @pytest.mark.parametrize("omit", [["services/generated/*"], ["services/generated"]])
    def test_omitted_file_not_flagged(self, tmp_path, monkeypatch, capsys, omit):
        (tmp_path / "services" / "generated").mkdir(parents=True)
        (tmp_path / "services" / "generated" / "auto.py").write_text("x = 1\n", encoding="utf-8")
        payload = self._payload("app/bar.py")
        assert _run_main(tmp_path, monkeypatch, payload=payload, source_scope=(["services"], omit)) == 0

    def test_empty_source_file_not_flagged(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "services").mkdir()
        (tmp_path / "services" / "empty.py").write_text("   \n", encoding="utf-8")
        payload = self._payload("app/bar.py")
        assert _run_main(tmp_path, monkeypatch, payload=payload, source_scope=(["services"], [])) == 0

    def test_pycache_skipped(self, tmp_path, monkeypatch, capsys):
        cache_dir = tmp_path / "services" / "__pycache__"
        cache_dir.mkdir(parents=True)
        (cache_dir / "cached.py").write_text("x = 1\n", encoding="utf-8")
        payload = self._payload("app/bar.py")
        assert _run_main(tmp_path, monkeypatch, payload=payload, source_scope=(["services"], [])) == 0

    def test_truncated_listing(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "services").mkdir()
        for index in range(23):
            (tmp_path / "services" / f"m{index:02d}.py").write_text("x = 1\n", encoding="utf-8")
        assert (
            _run_main(tmp_path, monkeypatch, payload=self._payload("app/bar.py"), source_scope=(["services"], [])) == 2
        )
        out = capsys.readouterr().out
        assert "其余 3 个省略" in out

    def test_unresolvable_source_spec_fails_closed(self, tmp_path, monkeypatch, capsys):
        assert _run_main(tmp_path, monkeypatch, payload=self._payload("app/bar.py"), source_scope=(["gone"], [])) == 2
        assert "既非目录也非模块文件" in capsys.readouterr().out

    def test_report_mode_also_enforces_completeness(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "services").mkdir()
        (tmp_path / "services" / "foo.py").write_text("x = 1\n", encoding="utf-8")
        payload = self._payload("app/bar.py")
        assert _run_main(tmp_path, monkeypatch, payload=payload, report=True, source_scope=(["services"], [])) == 2


class TestMainThresholds:
    """默认阈值 80%：低于 1、达到 0."""

    def test_below_default_returns_1(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {"app/foo.py": _entry(79.9, stmts=1000, missing=201)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload) == 1
        assert "FAIL" in capsys.readouterr().out

    def test_at_default_returns_0(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {"app/foo.py": _entry(80.0)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload) == 0
        assert "PASS" in capsys.readouterr().out


class TestMainRelaxedFileThreshold:
    """登记阈值低于默认的放宽例外：以登记阈值为唯一门禁，豁免默认阈值.

    背景（2026-11-16 Agent 平台性覆盖例外）：per_file_minimum_by_path 支持
    文件级条目，其阈值（如 70%）低于默认 80%。原分类逻辑假设分层阈值只会
    高于默认，导致该类文件即使达到登记阈值仍被默认门禁误判 FAIL。
    """

    LAYERED = [("services/agent_service/attachment_worker.py", 70)]
    FILE = "services/agent_service/attachment_worker.py"

    def _windows(self) -> dict[str, date]:
        return {self.FILE: _future_window()}

    def test_above_registered_below_default_passes(self, tmp_path, monkeypatch, capsys):
        """71.3% < 默认 80 但 >= 登记 70：必须 PASS（修复前误判 FAIL）。"""
        payload = {"files": {self.FILE: _entry(71.3, stmts=604, missing=160)}}
        code = _run_main(
            tmp_path, monkeypatch, payload=payload, layered=self.LAYERED, enforce=False, windows=self._windows()
        )
        assert code == 0
        out = capsys.readouterr().out
        assert "PASS" in out
        assert "FAIL" not in out

    def test_below_registered_threshold_fails_even_in_advisory_mode(self, tmp_path, monkeypatch, capsys):
        """低于自身登记阈值必须 FAIL（放宽例外始终 enforce，不受 enforce_layered 影响）。"""
        payload = {"files": {self.FILE: _entry(69.0, stmts=604, missing=187)}}
        code = _run_main(
            tmp_path, monkeypatch, payload=payload, layered=self.LAYERED, enforce=False, windows=self._windows()
        )
        assert code == 1
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "below registered per-file threshold" in out

    def test_relaxed_exception_does_not_leak_to_default_gate(self, tmp_path, monkeypatch, capsys):
        """同 payload 下未登记文件仍受默认门禁约束（放宽不扩散）。"""
        payload = {"files": {self.FILE: _entry(71.3, stmts=604, missing=160), "app/foo.py": _entry(79.0, missing=21)}}
        code = _run_main(
            tmp_path, monkeypatch, payload=payload, layered=self.LAYERED, enforce=False, windows=self._windows()
        )
        assert code == 1
        out = capsys.readouterr().out
        assert "below 80%" in out
        assert "app/foo.py" in out

    def test_relaxed_exception_without_reevaluate_window_fails_closed(self, tmp_path, monkeypatch, capsys):
        """豁免必带有效期：放宽例外缺复核期必须 exit 2。"""
        payload = {"files": {self.FILE: _entry(95.0)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload, layered=self.LAYERED, windows=None) == 2
        assert "缺少 per_file_minimum_reevaluate_at 复核期" in capsys.readouterr().out

    def test_expired_reevaluate_window_fails_closed(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {self.FILE: _entry(95.0)}}
        windows = {self.FILE: date.today() - timedelta(days=1)}
        assert _run_main(tmp_path, monkeypatch, payload=payload, layered=self.LAYERED, windows=windows) == 2
        assert "已逾期" in capsys.readouterr().out

    def test_soon_expiring_window_emits_warning(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {self.FILE: _entry(95.0)}}
        windows = {self.FILE: _future_window(days=5)}
        assert _run_main(tmp_path, monkeypatch, payload=payload, layered=self.LAYERED, windows=windows) == 0
        captured = capsys.readouterr()
        assert "::warning::[覆盖率豁免复核期]" in captured.err
        assert "[INFO] [覆盖率豁免]" in captured.out


class TestMainReportMode:
    """--report 保留不阻断语义：合法输入 0，非法输入仍 2."""

    def test_report_valid_returns_0(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {"services/foo.py": _entry(92.0), "app/bar.py": _entry(70.0)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload, report=True, layered=[("services/", 90)]) == 0
        assert "::warning::[分层覆盖率]" in capsys.readouterr().err

    def test_report_invalid_returns_2(self, tmp_path, monkeypatch, capsys):
        assert _run_main(tmp_path, monkeypatch, payload={"files": {}}, report=True) == 2
        assert "ERROR" in capsys.readouterr().out


class TestMainLayered:
    """分层阈值回归：最长前缀生效，enforce=false 仅 advisory."""

    def test_longest_prefix_uses_tighter_threshold(self, tmp_path, monkeypatch, capsys):
        layered = [("data/sync/", 95), ("data/", 90)]
        payload = {"files": {"data/sync/x.py": _entry(92.0)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload, layered=layered, enforce=True) == 1
        assert "[ENFORCE]" in capsys.readouterr().out

    def test_advisory_mode_does_not_block(self, tmp_path, monkeypatch, capsys):
        layered = [("data/sync/", 95), ("data/", 90)]
        payload = {"files": {"data/sync/x.py": _entry(92.0)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload, layered=layered, enforce=False) == 0
        out = capsys.readouterr().out
        assert "[ADVISORY]" in out
        assert "PASS" in out


# ============================================================================
# 存量单调水位过渡清单：--check 判定
# ============================================================================


class TestBpOf:
    """_bp_of: 百分比 → 整数基点，向下取整（水位与实测走同一换算，保证相等边界可通过）."""

    def test_floors_to_bp(self):
        assert _bp_of(82.61) == 8261
        assert _bp_of(80.0) == 8000
        assert _bp_of(82.6086956521739) == 8260
        assert _bp_of(0.0) == 0

    def test_no_rounding_up(self):
        """向下取整而非四舍五入：89.999% 不得被抬成 9000bp（否则等于提前收紧阈值）。"""
        assert _bp_of(89.999) == 8999
        assert _bp_of(99.999999) == 9999


class TestMainFloors:
    """过渡清单条目：实测 = 下限通过、实测 < 下限失败、已达阈值提示删条目、僵尸条目失败."""

    LAYERED = [("services/", 90)]
    FILE = "services/foo.py"

    def _run(self, tmp_path, monkeypatch, *, pct: float, floors: dict[str, int], **kwargs) -> int:
        payload = {"files": {self.FILE: _entry(pct)}}
        return _run_main(
            tmp_path,
            monkeypatch,
            payload=payload,
            layered=self.LAYERED,
            enforce=True,
            floors=floors,
            **kwargs,
        )

    def test_measured_equal_floor_passes(self, tmp_path, monkeypatch, capsys):
        assert self._run(tmp_path, monkeypatch, pct=88.0, floors={self.FILE: 8800}) == 0
        assert "PASS" in capsys.readouterr().out

    def test_measured_below_floor_fails(self, tmp_path, monkeypatch, capsys):
        assert self._run(tmp_path, monkeypatch, pct=87.99, floors={self.FILE: 8800}) == 1
        out = capsys.readouterr().out
        assert "below coverage-file-floors.json floor" in out
        assert self.FILE in out

    def test_measured_above_layered_threshold_passes_with_hint(self, tmp_path, monkeypatch, capsys):
        assert self._run(tmp_path, monkeypatch, pct=90.5, floors={self.FILE: 8800}) == 0
        out = capsys.readouterr().out
        assert "PASS" in out
        assert "请删除 coverage-file-floors.json 中该条目" in out

    def test_new_file_below_layered_threshold_fails(self, tmp_path, monkeypatch, capsys):
        """未登记的新文件立即适用分层阈值（无过渡期）。"""
        payload = {"files": {"services/brand_new.py": _entry(85.0)}}
        code = _run_main(tmp_path, monkeypatch, payload=payload, layered=self.LAYERED, enforce=True, floors={})
        assert code == 1
        assert "[ENFORCE]" in capsys.readouterr().out

    def test_zombie_floor_entry_fails(self, tmp_path, monkeypatch, capsys):
        """条目指向的文件不在覆盖率报告中（已删除/改名）必须阻断，防止永久豁免。"""
        assert self._run(tmp_path, monkeypatch, pct=95.0, floors={"services/gone.py": 8500, self.FILE: 9000}) == 1
        out = capsys.readouterr().out
        assert "不在覆盖率报告中" in out
        assert "services/gone.py" in out


class TestMainFilesFastCheck:
    """``--files`` 本地快检：只判定选中文件，跳过全仓漏采与未选中文件的僵尸条目。"""

    def test_only_selected_file_is_judged(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {"services/foo.py": _entry(95.0), "services/slow.py": _entry(50.0)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload, files=["services/foo.py"]) == 0

    def test_ignores_zombie_entries_of_unselected_files(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {"services/foo.py": _entry(95.0)}}
        code = _run_main(
            tmp_path, monkeypatch, payload=payload, floors={"services/gone.py": 8500}, files=["services/foo.py"]
        )
        assert code == 0

    def test_selected_file_missing_from_report_is_input_error(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {"services/foo.py": _entry(95.0)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload, files=["services/not_collected.py"]) == 2
        assert "未出现在 coverage.json" in capsys.readouterr().out

    def test_selected_file_with_zero_statements_is_input_error(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {"services/foo.py": _entry(95.0, stmts=0)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload, files=["services/foo.py"]) == 2
        assert "语句数为 0" in capsys.readouterr().out


class TestMainFloorsConfigMissing:
    """过渡清单缺失 = 配置不可信，必须 fail-closed（exit 2，不得当作空清单放行）."""

    def test_missing_floors_file_returns_2(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {"services/foo.py": _entry(95.0)}}
        assert _run_main(tmp_path, monkeypatch, payload=payload, enforce=True, floors_missing=True) == 2
        out = capsys.readouterr().out
        assert "过渡清单不存在" in out
        assert "PASS" not in out

    def test_missing_floors_file_returns_2_in_report_mode(self, tmp_path, monkeypatch, capsys):
        payload = {"files": {"services/foo.py": _entry(95.0)}}
        code = _run_main(tmp_path, monkeypatch, payload=payload, report=True, floors_missing=True)
        assert code == 2
        assert "ERROR" in capsys.readouterr().out


class TestMainPriority:
    """判定优先级：放宽例外 > 过渡清单 > 分层阈值."""

    RELAXED = "services/agent_service/skill_workspace.py"
    LAYERED = [("services/agent_service/skill_workspace.py", 70), ("services/", 90)]

    def _windows(self) -> dict[str, date]:
        return {self.RELAXED: _future_window()}

    def test_relaxed_exception_wins_over_floor(self, tmp_path, monkeypatch, capsys):
        """放宽例外是唯一门禁：即便清单里（异常地）有更高水位也不生效。"""
        payload = {"files": {self.RELAXED: _entry(75.0)}}
        code = _run_main(
            tmp_path,
            monkeypatch,
            payload=payload,
            layered=self.LAYERED,
            enforce=True,
            windows=self._windows(),
            floors={self.RELAXED: 8500},
        )
        assert code == 0
        assert "PASS" in capsys.readouterr().out

    def test_floor_wins_over_layered_threshold(self, tmp_path, monkeypatch, capsys):
        """存量条目：实测低于分层阈值但达到下限即通过（过渡期语义）。"""
        payload = {"files": {"services/foo.py": _entry(86.0)}}
        code = _run_main(
            tmp_path,
            monkeypatch,
            payload=payload,
            layered=[("services/", 90)],
            enforce=True,
            floors={"services/foo.py": 8500},
        )
        assert code == 0
        assert "PASS" in capsys.readouterr().out


class TestMainEnforceLayeredRegression:
    """enforce_layered=true 回归：旧行为（advisory）下放行的文件现在被拦."""

    LAYERED = [("services/", 90)]
    PAYLOAD = {"files": {"services/foo.py": _entry(85.0)}}

    def test_same_payload_blocked_when_enforced(self, tmp_path, monkeypatch, capsys):
        code = _run_main(tmp_path, monkeypatch, payload=self.PAYLOAD, layered=self.LAYERED, enforce=True, floors={})
        assert code == 1
        assert "[ENFORCE]" in capsys.readouterr().out

    def test_same_payload_passed_when_advisory(self, tmp_path, monkeypatch, capsys):
        code = _run_main(tmp_path, monkeypatch, payload=self.PAYLOAD, layered=self.LAYERED, enforce=False, floors={})
        assert code == 0
        assert "[ADVISORY]" in capsys.readouterr().out
