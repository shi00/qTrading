import os
import sys
from pathlib import Path
from unittest.mock import patch
import pytest


pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def restore_config_after_reload():
    import config

    original_db_url = config.DB_URL
    original_db_url_sync = config.DB_URL_SYNC
    original_app_root = config.APP_ROOT
    original_user_data_root = config.USER_DATA_ROOT
    original_resource_root = config.RESOURCE_ROOT
    yield
    config.DB_URL = original_db_url
    config.DB_URL_SYNC = original_db_url_sync
    config.APP_ROOT = original_app_root
    config.USER_DATA_ROOT = original_user_data_root
    config.RESOURCE_ROOT = original_resource_root


class TestConfigModule:
    def test_litellm_local_model_cost_map_default(self, monkeypatch):
        """P0-6：默认强制 litellm 使用本地定价表（离线可用，避免启动期远端拉取）。"""
        monkeypatch.delenv("LITELLM_LOCAL_MODEL_COST_MAP", raising=False)
        import importlib

        import config

        importlib.reload(config)
        assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "True"
        # monkeypatch 的 delenv undo 在 teardown 删除该键，无需额外清理。

    def test_litellm_local_model_cost_map_respects_override(self, monkeypatch):
        monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "False")
        import importlib

        import config

        importlib.reload(config)
        assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "False"

    def test_db_url_from_environment(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:pass@host:5432/db")
        import importlib
        import config

        importlib.reload(config)
        assert config.DB_URL == "postgresql+asyncpg://user:pass@host:5432/db"
        assert config.DB_URL_SYNC == "postgresql+psycopg2://user:pass@host:5432/db"

    def test_app_root_when_frozen(self, monkeypatch):
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", "/path/to/executable", raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", "/path/to/_internal", raising=False)
        import importlib
        import config

        importlib.reload(config)
        expected_app_root = os.path.dirname("/path/to/executable")
        assert expected_app_root == config.APP_ROOT
        assert config.RESOURCE_ROOT == "/path/to/_internal"

    def test_frozen_when_meipass_is_none_falls_back_to_executable_dir(self, monkeypatch):
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", "/path/to/executable", raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", None, raising=False)
        import importlib
        import config

        importlib.reload(config)
        expected_dir = os.path.dirname("/path/to/executable")
        assert expected_dir == config.APP_ROOT
        assert expected_dir == config.RESOURCE_ROOT

    def test_tiktoken_cache_dir_set_when_exists(self, monkeypatch, tmp_path):
        monkeypatch.delenv("TIKTOKEN_CACHE_DIR", raising=False)
        monkeypatch.delenv("CUSTOM_TIKTOKEN_CACHE_DIR", raising=False)
        tiktoken_cache = tmp_path / "data" / "tiktoken_cache"
        tiktoken_cache.mkdir(parents=True, exist_ok=True)
        with patch("os.path.isdir", return_value=True):
            with patch("os.path.join", return_value=str(tiktoken_cache)):
                import importlib
                import config

                importlib.reload(config)
                assert os.environ.get("TIKTOKEN_CACHE_DIR") == str(tiktoken_cache)
                # litellm >=1.101.0 只认 CUSTOM_ 前缀，缺失即离线能力失效
                assert os.environ.get("CUSTOM_TIKTOKEN_CACHE_DIR") == str(tiktoken_cache)

    def test_tiktoken_cache_dir_not_set_when_not_exists(self, monkeypatch):
        monkeypatch.delenv("TIKTOKEN_CACHE_DIR", raising=False)
        monkeypatch.delenv("CUSTOM_TIKTOKEN_CACHE_DIR", raising=False)
        with patch("os.path.isdir", return_value=False):
            import importlib
            import config

            importlib.reload(config)
            assert os.environ.get("TIKTOKEN_CACHE_DIR") is None
            assert os.environ.get("CUSTOM_TIKTOKEN_CACHE_DIR") is None

    def test_bundled_cache_contains_cl100k_base(self):
        """捆绑缓存必须含 cl100k_base（L1 回归）。

        litellm>=1.101.0 在 import 期无条件覆盖 TIKTOKEN_CACHE_DIR，只认
        CUSTOM_TIKTOKEN_CACHE_DIR；其自带 tokenizers 目录是否含 cl100k_base
        随版本不定，故离线保障（国内/MITM 无法下载）应锁定项目捆绑缓存入口，
        不依赖 litellm 包内文件齐全性。此用例锁定前置不变量：缓存文件存在。
        """
        import hashlib

        import config

        blob = "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
        name = hashlib.sha1(blob.encode()).hexdigest()  # noqa: S324 -- tiktoken 缓存命名规则，非安全用途
        assert (Path(config.RESOURCE_ROOT) / "data" / "tiktoken_cache" / name).is_file()

    def test_db_url_sync_strips_asyncpg(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:pass@host:5432/db")
        import importlib
        import config

        importlib.reload(config)
        assert config.DB_URL_SYNC is not None
        assert "+asyncpg" not in config.DB_URL_SYNC
        assert config.DB_URL_SYNC == "postgresql+psycopg2://user:pass@host:5432/db"


class TestConfigDotenvImport:
    def test_dotenv_import_error_handled(self, monkeypatch):
        original_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

        def mock_import(name, *args, **kwargs):
            if name == "dotenv":
                raise ImportError("No module named 'dotenv'")
            return original_import(name, *args, **kwargs)

        monkeypatch.setattr("builtins.__import__", mock_import)
        import importlib
        import config

        importlib.reload(config)


class TestUserDataDir:
    def test_user_data_dir_env_override(self, monkeypatch):
        import config

        monkeypatch.setenv("ASTOCK_USER_DATA_DIR", "/custom/user/data")
        assert config._user_data_dir() == "/custom/user/data"

    @pytest.mark.parametrize(
        ("platform", "env", "must_contain"),
        [
            ("win32", {"APPDATA": "C:/Users/demo/AppData/Roaming"}, "appdata"),
            ("darwin", {}, "app_support"),
            ("linux", {"XDG_CONFIG_HOME": "/x/stub"}, "xdg"),
        ],
        ids=["win32", "darwin", "else"],
    )
    def test_user_data_dir_fallback_without_platformdirs(self, monkeypatch, platform, env, must_contain):
        original_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

        def mock_import(name, *args, **kwargs):
            if name == "platformdirs":
                raise ImportError("No module named platformdirs")
            return original_import(name, *args, **kwargs)

        import config

        monkeypatch.delenv("ASTOCK_USER_DATA_DIR", raising=False)
        monkeypatch.setattr("builtins.__import__", mock_import)
        monkeypatch.setattr(sys, "platform", platform)
        for key, value in env.items():
            monkeypatch.setenv(key, value)

        result = config._user_data_dir()

        assert result.endswith("AStockScreener")
        if must_contain == "appdata":
            assert Path(result).as_posix().startswith("C:/Users/demo/AppData/Roaming")
        elif must_contain == "xdg":
            assert Path(result).as_posix().startswith("/x/stub")
        else:
            assert "Application Support" in result
