"""``data.external`` / ``data.persistence`` 包级惰性属性（``__getattr__``）分支覆盖。

覆盖：TYPE_CHECKING 之外的惰性导入、子模块/子包属性缓存、models 导入失败的
缓存清理与异常重新抛出、未知属性报错。
"""

from __future__ import annotations

import pytest

import data.external as external_pkg
import data.persistence as persistence_pkg

pytestmark = pytest.mark.unit


class TestExternalPackageLazyAttrs:
    def test_akshare_concept_client_lazy_import(self) -> None:
        assert external_pkg.AkshareConceptClient.__name__ == "AkshareConceptClient"

    def test_news_fetcher_lazy_import(self) -> None:
        assert external_pkg.NewsFetcher.__name__ == "NewsFetcher"

    def test_tushare_client_lazy_import(self) -> None:
        assert external_pkg.TushareClient.__name__ == "TushareClient"

    def test_unknown_attribute_raises_attribute_error(self) -> None:
        with pytest.raises(AttributeError, match="has no attribute 'NotARealClient'"):
            _ = external_pkg.NotARealClient


class TestPersistencePackageLazyAttrs:
    def test_base_lazy_import(self) -> None:
        assert persistence_pkg.Base.__name__ == "Base"

    def test_data_explorer_query_client_lazy_import(self) -> None:
        assert persistence_pkg.DataExplorerQueryClient.__name__ == "DataExplorerQueryClient"

    def test_models_attribute_is_lazily_imported_without_preexisting_attr(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delattr(persistence_pkg, "models", raising=False)
        mod = persistence_pkg.__getattr__("models")
        assert mod.__name__ == "data.persistence.models"
        assert persistence_pkg.__dict__["models"] is mod

    def test_models_import_failure_clears_cache_and_reraises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delattr(persistence_pkg, "models", raising=False)
        real_import = persistence_pkg.importlib.import_module

        def _boom(name: str, *args: object, **kwargs: object) -> object:
            if name == "data.persistence.models":
                raise ImportError("models unavailable")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(persistence_pkg.importlib, "import_module", _boom)

        with pytest.raises(ImportError, match="models unavailable"):
            persistence_pkg.__getattr__("models")
        assert "models" not in persistence_pkg.__dict__

    def test_submodule_attribute_is_lazily_imported(self) -> None:
        monkeypatch_target = persistence_pkg.__getattr__("instance_lock")
        assert monkeypatch_target.__name__ == "data.persistence.instance_lock"
        assert persistence_pkg.__dict__["instance_lock"] is monkeypatch_target

    def test_unknown_attribute_raises_attribute_error(self) -> None:
        with pytest.raises(AttributeError, match="has no attribute 'NotARealSubpackage'"):
            _ = persistence_pkg.NotARealSubpackage
