"""env-pin-guard 单测：本机已安装依赖与 pyproject.toml `==` 精确锁定的漂移检查。

覆盖 pin 解析（extras / 环境标记 / 非精确约束 / 畸形）、全匹配通过、单包落后、包未安装、
本地版本后缀容忍、报告内容与独立入口退出码；断言真实返回值与退出码，不依赖真实安装状态。
"""

import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent.parent / "scripts"))
import check_env_pins  # type: ignore[import-not-found]  # Resolved dynamically via sys.path

pytestmark = [pytest.mark.unit, pytest.mark.meta]


def _write_pyproject(tmp_path: Path, dependencies: list[str]) -> Path:
    """写一份最小 pyproject.toml（仅 [project].dependencies 参与检查）。"""
    deps = "\n".join(f'    "{spec}",' for spec in dependencies)
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        f'[project]\nname = "demo"\nversion = "1.0.0"\ndependencies = [\n{deps}\n]\n',
        encoding="utf-8",
    )
    return pyproject


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("flet==1.1.4", ("flet", "1.1.4")),
        ("  pypdf==6.21.4  ", ("pypdf", "6.21.4")),
        # extras 不参与发行名（否则 metadata 查询必然找不到包）
        ("psycopg[binary]==3.3.9", ("psycopg", "3.3.9")),
        (
            "pydantic-ai-harness[skills,repair-tool-arguments,convert-files]==0.81.0",
            ("pydantic-ai-harness", "0.81.0"),
        ),
        # 环境标记：该锁定未必适用于当前解释器，跳过而非按宿主版本硬判
        ('pydantic-ai-slim==2.81.0 ; python_version >= "3.13"', None),
        # 非精确约束无单一期望值可核对
        ("pandas>=3.0.6,<3.1", None),
        ("pandas~=3.0", None),
        ("pydantic>=2.14.1,!=2.14.4", None),
        ("pytest-asyncio>=1.4.1,<2.0", None),
        # 畸形/任意相等不在本模块猜测
        ("pkg===1.0", None),
        ("pkg==1.0==2.0", None),
        ("", None),
    ],
)
def test_parse_pinned_requirement(spec, expected):
    assert check_env_pins.parse_pinned_requirement(spec) == expected


def test_collect_pinned_requirements_keeps_only_exact_pins():
    dependencies = [
        "flet==1.1.4",
        "pandas>=3.0.6,<3.1",
        "psycopg[binary]==3.3.9",
        'httpx2==2.16.2 ; sys_platform == "win32"',
        "pypdf==6.21.4",
    ]
    assert check_env_pins.collect_pinned_requirements(dependencies) == [
        ("flet", "1.1.4"),
        ("psycopg", "3.3.9"),
        ("pypdf", "6.21.4"),
    ]


def test_load_pinned_requirements_reads_project_dependencies(tmp_path):
    pyproject = _write_pyproject(tmp_path, ["flet==1.1.4", "numpy>=2.5.4", "psycopg[binary]==3.3.9"])
    assert check_env_pins.load_pinned_requirements(pyproject) == [("flet", "1.1.4"), ("psycopg", "3.3.9")]


def test_load_pinned_requirements_missing_pyproject_raises(tmp_path):
    absent = tmp_path / "absent.toml"
    with pytest.raises(FileNotFoundError) as exc_info:
        check_env_pins.load_pinned_requirements(absent)
    assert exc_info.value.filename == str(absent)


def test_repo_pins_parse_to_clean_distribution_names():
    """真实 pyproject.toml：发行名不含 extras 残留，锁定值不含运算符残留。"""
    pins = check_env_pins.load_pinned_requirements()
    assert pins, "pyproject.toml [project].dependencies 应至少有一个 `==` 精确锁定项"
    for name, version in pins:
        assert "[" not in name
        assert "]" not in name
        assert "=" not in version
        assert version


def test_find_env_pin_mismatches_all_match():
    pins = [("flet", "1.1.4"), ("psycopg", "3.3.9")]
    installed = {"flet": "1.1.4", "psycopg": "3.3.9"}
    assert check_env_pins.find_env_pin_mismatches(pins, version_of=installed.get) == []


def test_find_env_pin_mismatches_reports_version_drift():
    pins = [("flet", "1.1.4"), ("pydantic-ai-harness", "0.81.0")]
    installed = {"flet": "1.1.4", "pydantic-ai-harness": "0.80.0"}
    assert check_env_pins.find_env_pin_mismatches(pins, version_of=installed.get) == [
        check_env_pins.EnvPinMismatch(name="pydantic-ai-harness", pinned="0.81.0", installed="0.80.0")
    ]


def test_find_env_pin_mismatches_reports_missing_package():
    result = check_env_pins.find_env_pin_mismatches([("pydantic-ai-harness", "0.81.0")], version_of=lambda name: None)
    assert result == [check_env_pins.EnvPinMismatch(name="pydantic-ai-harness", pinned="0.81.0", installed=None)]


def test_find_env_pin_mismatches_tolerates_local_version_suffix():
    """PEP 440：`==X.Y.Z` 亦匹配本机构建的 `X.Y.Z+local`，不误判为漂移。"""
    assert check_env_pins.find_env_pin_mismatches([("flet", "1.1.4")], version_of=lambda name: "1.1.4+local.1") == []


def test_format_env_pin_report_lists_every_difference():
    report = check_env_pins.format_env_pin_report(
        [
            check_env_pins.EnvPinMismatch(name="pydantic-ai-harness", pinned="0.81.0", installed="0.80.0"),
            check_env_pins.EnvPinMismatch(name="httpx2", pinned="2.16.2", installed=None),
        ]
    )
    assert "pydantic-ai-harness: pyproject.toml 锁定 0.81.0，本机 0.80.0" in report
    assert "httpx2: pyproject.toml 锁定 2.16.2，本机 未安装" in report
    assert check_env_pins.FIX_HINT in report


def test_main_returns_zero_when_installed_versions_match(tmp_path, capsys):
    pyproject = _write_pyproject(tmp_path, ["flet==1.1.4"])
    assert check_env_pins.main(pyproject, version_of=lambda name: "1.1.4") == 0
    captured = capsys.readouterr()
    assert "一致" in captured.out
    assert captured.err == ""


def test_main_returns_one_and_lists_drift(tmp_path, capsys):
    pyproject = _write_pyproject(tmp_path, ["flet==1.1.4", "psycopg[binary]==3.3.9"])
    code = check_env_pins.main(pyproject, version_of=lambda name: {"flet": "1.1.3", "psycopg": None}.get(name))
    assert code == 1
    captured = capsys.readouterr()
    assert "flet: pyproject.toml 锁定 1.1.4，本机 1.1.3" in captured.err
    assert "psycopg: pyproject.toml 锁定 3.3.9，本机 未安装" in captured.err
    assert check_env_pins.FIX_HINT in captured.err
