import pytest
import sys
import unittest.mock

pytestmark = pytest.mark.unit


def test_persistence_init_getattr_data_explorer_query_client():
    if "data.persistence" in sys.modules:
        del sys.modules["data.persistence"]
    import data.persistence

    assert hasattr(data.persistence, "DataExplorerQueryClient")
    from data.persistence.data_explorer_query_client import DataExplorerQueryClient

    assert data.persistence.DataExplorerQueryClient is DataExplorerQueryClient


def test_persistence_init_getattr_base():
    if "data.persistence" in sys.modules:
        del sys.modules["data.persistence"]
    import data.persistence

    assert hasattr(data.persistence, "Base")
    from data.persistence.models import Base

    assert data.persistence.Base is Base


def test_persistence_init_getattr_models():
    if "data.persistence" in sys.modules:
        del sys.modules["data.persistence"]
    import data.persistence

    assert hasattr(data.persistence, "models")
    import data.persistence.models as models_mod

    assert data.persistence.models is models_mod
    assert data.persistence.models is models_mod


def test_persistence_init_getattr_models_failure():
    if "data.persistence" in sys.modules:
        del sys.modules["data.persistence"]
    import data.persistence

    with unittest.mock.patch("importlib.import_module", side_effect=ImportError("mocked import error")):
        with pytest.raises(ImportError, match="mocked import error"):
            _ = data.persistence.models

    assert "models" not in vars(data.persistence)


def test_persistence_init_getattr_agent_migrator_after_parent_reload(monkeypatch):
    """父包重建后 ``agent_migrator`` 仍可解析（夜间 flaky 检测 run 52485548854）。

    ``test_bootstrap_prepare_database_runtime`` 以字符串路径 patch
    ``data.persistence.agent_migrator.*``。若子模块已在 sys.modules 中，删除并重建
    父包不会重新挂载该属性，字符串路径解析即撞上 ``__getattr__``；此前仅枚举
    ``daos`` / ``embedded_postgres`` / ``instance_lock``，故按用例顺序偶发 AttributeError。
    """
    import data.persistence.agent_migrator as agent_migrator

    if "data.persistence" in sys.modules:
        del sys.modules["data.persistence"]
    import data.persistence

    assert data.persistence.agent_migrator is agent_migrator

    monkeypatch.setattr(
        "data.persistence.agent_migrator.provision_runtime_database",
        lambda url: None,
    )
    assert agent_migrator.provision_runtime_database("postgresql://x") is None


def test_persistence_init_getattr_propagates_submodule_dependency_error():
    """子模块自身依赖缺失不得被降级成 AttributeError。"""
    if "data.persistence" in sys.modules:
        del sys.modules["data.persistence"]
    import data.persistence

    missing = ModuleNotFoundError("No module named 'missing_dep'", name="missing_dep")
    with unittest.mock.patch("importlib.import_module", side_effect=missing):
        with pytest.raises(ModuleNotFoundError, match="missing_dep"):
            _ = data.persistence.agent_memory_pool


def test_persistence_init_getattr_unknown():
    if "data.persistence" in sys.modules:
        del sys.modules["data.persistence"]
    import data.persistence

    with pytest.raises(
        AttributeError,
        match="module 'data.persistence' has no attribute 'UnknownAttribute'",
    ):
        _ = data.persistence.UnknownAttribute
