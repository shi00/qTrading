from unittest.mock import patch, MagicMock
import json
import os
import shutil

from utils import config_handler as cfg_mod
from utils.config import storage as storage_mod
from utils.config.storage import ConfigMutationOutcome
from utils.config_handler import ConfigHandler
from utils.config.secrets import SaveOutcome
from utils.config_models import PresetDeleteOutcome
import pytest


pytestmark = pytest.mark.unit


@pytest.fixture
def isolated_provider_config(tmp_path, monkeypatch):
    """D01-07：把 CONFIG_FILE 指向临时文件并清空缓存。

    ``save_provider_credential`` 改为经 ``update_config_key_outcome`` 在锁内直接
    读写磁盘，无法再用 ``patch(load_config/save_config)`` 隔离，故需真实临时文件。
    """
    config_file = tmp_path / "user_settings.json"
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", str(config_file))
    # 声明外部覆盖：禁用 legacy 配置位置迁移，避免 APP_ROOT 旧文件被复制进临时文件。
    monkeypatch.setenv("ASTOCK_CONFIG_FILE", str(config_file))
    cfg_mod.ConfigHandler._clear_cache()
    yield config_file
    cfg_mod.ConfigHandler._clear_cache()


class TestConfigHandlerDefaults:
    def test_default_config_has_keys(self):
        assert "auto_update_time" in ConfigHandler.DEFAULT_CONFIG
        assert "auto_update_enabled" in ConfigHandler.DEFAULT_CONFIG
        # SEC-03 第一步: 仅本地模式默认关闭
        assert "ai_local_only_mode" in ConfigHandler.DEFAULT_CONFIG
        assert ConfigHandler.DEFAULT_CONFIG["ai_local_only_mode"] is False


class TestConfigHandlerDeepMerge:
    def test_merge_adds_missing_keys(self):
        current = {"a": 1}
        defaults = {"a": 1, "b": 2}
        result, dirty = ConfigHandler._deep_merge_defaults(current, defaults)
        assert result["b"] == 2
        assert dirty is True

    def test_merge_no_change(self):
        current = {"a": 1, "b": 2}
        defaults = {"a": 1, "b": 2}
        result, dirty = ConfigHandler._deep_merge_defaults(current, defaults)
        assert dirty is False

    def test_merge_nested(self):
        current = {"outer": {"a": 1}}
        defaults = {"outer": {"a": 1, "b": 2}}
        result, dirty = ConfigHandler._deep_merge_defaults(current, defaults)
        assert result["outer"]["b"] == 2
        assert dirty is True


class TestConfigHandlerTryDecrypt:
    @patch("utils.config_handler.SecurityManager")
    def test_decrypt_success(self, mock_sm):
        mock_sm.decrypt_data.return_value = "decrypted_value"
        result = ConfigHandler._try_decrypt("encrypted_value")
        assert result == "decrypted_value"

    @patch("utils.config_handler.SecurityManager")
    def test_decrypt_empty(self, mock_sm):
        result = ConfigHandler._try_decrypt("")
        assert result == ""

    @patch("utils.config_handler.SecurityManager")
    def test_decrypt_none(self, mock_sm):
        result = ConfigHandler._try_decrypt(None)
        assert result == ""


class TestConfigHandlerGetToken:
    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    @patch("utils.config_handler.ConfigHandler.load_config")
    @patch("utils.config_handler.ConfigHandler._try_decrypt")
    def test_get_token(self, mock_decrypt, mock_load, mock_kr):
        mock_load.return_value = {"ts_token": "encrypted"}
        mock_decrypt.return_value = "decrypted_token"
        result = ConfigHandler.get_token()
        assert result == "decrypted_token"


class TestConfigHandlerIsAutoUpdateEnabled:
    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_enabled(self, mock_load):
        mock_load.return_value = {"auto_update_enabled": True}
        assert ConfigHandler.is_auto_update_enabled() is True

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_disabled(self, mock_load):
        mock_load.return_value = {"auto_update_enabled": False}
        assert ConfigHandler.is_auto_update_enabled() is False


class TestConfigHandlerGetAutoUpdateTime:
    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_get_time(self, mock_load):
        mock_load.return_value = {"auto_update_time": "09:30"}
        assert ConfigHandler.get_auto_update_time() == "09:30"


class TestConfigHandlerIsAiLocalOnlyMode:
    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_enabled(self, mock_load):
        mock_load.return_value = {"ai_local_only_mode": True}
        assert ConfigHandler.is_ai_local_only_mode() is True

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_disabled(self, mock_load):
        mock_load.return_value = {"ai_local_only_mode": False}
        assert ConfigHandler.is_ai_local_only_mode() is False

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_missing_key_defaults_false(self, mock_load):
        mock_load.return_value = {}
        assert ConfigHandler.is_ai_local_only_mode() is False


class TestConfigHandlerSetAiLocalOnlyMode:
    @patch("utils.config_handler.ConfigHandler.set_typed", return_value=True)
    def test_enable(self, mock_set):
        assert ConfigHandler.set_ai_local_only_mode(True) is True
        mock_set.assert_called_once_with("ai_local_only_mode", True)

    @patch("utils.config_handler.ConfigHandler.set_typed", return_value=True)
    def test_disable_coerces_bool(self, mock_set):
        assert ConfigHandler.set_ai_local_only_mode(0) is True
        mock_set.assert_called_once_with("ai_local_only_mode", False)


class TestConfigHandlerIsConceptScheduleEnabled:
    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_enabled(self, mock_load):
        mock_load.return_value = {"concept_schedule_enabled": True}
        assert ConfigHandler.is_concept_schedule_enabled() is True


class TestConfigHandlerGetConceptScheduleTime:
    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_get_time(self, mock_load):
        mock_load.return_value = {"concept_schedule_time": "10:00"}
        assert ConfigHandler.get_concept_schedule_time() == "10:00"


class TestConfigHandlerGetLocalAiConfig:
    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_get_config(self, mock_load):
        mock_load.return_value = {
            "local_model_path": "/path/to/model.gguf",
            "local_model_timeout": 90,
            "n_threads": 4,
            "n_batch": 1024,
            "n_ctx": 4096,
            "n_gpu_layers": 0,
            "flash_attn": True,
        }
        result = ConfigHandler.get_local_ai_config()
        assert result["local_model_path"] == "/path/to/model.gguf"
        assert result["n_threads"] == 4


class TestDbUrlPasswordMasking:
    """get_db_url() 从组件重建 URL，正确 URL-encode 密码"""

    def test_get_db_url_rebuilds_from_components(self, monkeypatch):
        """当 db_host 已配置时，从组件重建 URL 而非读取 db_url 字段"""
        monkeypatch.delenv("DATABASE_URL", raising=False)
        with (
            patch.object(
                cfg_mod.ConfigHandler,
                "get_typed",
                side_effect=lambda key, typ, default: {
                    "db_host": "myhost",
                    "db_port": 5433,
                    "db_user": "admin",
                    "db_name": "testdb",
                }.get(key, default),
            ),
            patch.object(cfg_mod.ConfigHandler, "get_db_password", return_value="secret123"),
        ):
            url = cfg_mod.ConfigHandler.get_db_url()
            assert url is not None
            assert "secret123" in url
            assert "myhost" in url
            assert "5433" in url
            assert "admin" in url
            assert "testdb" in url
            assert "+asyncpg" in url

    def test_get_db_url_encodes_special_chars(self, monkeypatch):
        """密码含特殊字符时正确 URL-encode"""
        monkeypatch.delenv("DATABASE_URL", raising=False)
        with (
            patch.object(
                cfg_mod.ConfigHandler,
                "get_typed",
                side_effect=lambda key, typ, default: {
                    "db_host": "localhost",
                    "db_port": 5432,
                    "db_user": "postgres",
                    "db_name": "astock",
                }.get(key, default),
            ),
            patch.object(cfg_mod.ConfigHandler, "get_db_password", return_value="p@ss:word/123"),
        ):
            url = cfg_mod.ConfigHandler.get_db_url()
            # quote_plus encodes @ : /
            assert url is not None
            assert "p%40ss%3Aword%2F123" in url
            assert "@localhost" in url  # @ before host, not in password

    def test_get_db_url_falls_back_to_config_when_no_host(self, monkeypatch):
        """当 db_host 未配置时（pre-onboarding），回退到 config.DB_URL"""
        monkeypatch.delenv("DATABASE_URL", raising=False)
        with (
            patch.object(
                cfg_mod.ConfigHandler,
                "get_typed",
                side_effect=lambda key, typ, default: {
                    "db_host": "",
                    "db_port": 5432,
                    "db_user": "postgres",
                    "db_name": "astock",
                }.get(key, default),
            ),
            patch.object(cfg_mod.config, "DB_URL", "postgresql+asyncpg://env:pass@envhost/db"),
        ):
            url = cfg_mod.ConfigHandler.get_db_url()
            assert url == "postgresql+asyncpg://env:pass@envhost/db"


class TestGetDbUrlPriority:
    """CONF-C1: get_db_url() resolution priority —
    DATABASE_URL env > component rebuild > config.DB_URL fallback."""

    def test_database_url_env_takes_priority_over_components(self, monkeypatch):
        """DATABASE_URL 环境变量设置时，即使 db_host 已配置也必须返回环境变量值"""
        env_url = "postgresql+asyncpg://envuser:envpass@envhost:5432/envdb"
        monkeypatch.setenv("DATABASE_URL", env_url)
        with (
            patch.object(
                cfg_mod.ConfigHandler,
                "get_typed",
                side_effect=lambda key, typ, default: {
                    "db_host": "myhost",
                    "db_port": 5433,
                    "db_user": "admin",
                    "db_name": "testdb",
                }.get(key, default),
            ),
            patch.object(cfg_mod.ConfigHandler, "get_db_password", return_value="secret123"),
        ):
            url = cfg_mod.ConfigHandler.get_db_url()
            assert url == env_url

    def test_database_url_empty_env_falls_through_to_components(self, monkeypatch):
        """DATABASE_URL 设为空字符串时（falsy），应回退到组件重建路径"""
        monkeypatch.setenv("DATABASE_URL", "")
        with (
            patch.object(
                cfg_mod.ConfigHandler,
                "get_typed",
                side_effect=lambda key, typ, default: {
                    "db_host": "myhost",
                    "db_port": 5432,
                    "db_user": "postgres",
                    "db_name": "astock",
                }.get(key, default),
            ),
            patch.object(cfg_mod.ConfigHandler, "get_db_password", return_value="pw"),
        ):
            url = cfg_mod.ConfigHandler.get_db_url()
            assert url is not None
            assert "myhost" in url
            assert "+asyncpg" in url

    def test_database_url_unset_and_host_empty_falls_back_to_config(self, monkeypatch):
        """DATABASE_URL 未设置且 db_host 为空时，回退到 config.DB_URL"""
        monkeypatch.delenv("DATABASE_URL", raising=False)
        with (
            patch.object(
                cfg_mod.ConfigHandler,
                "get_typed",
                side_effect=lambda key, typ, default: {
                    "db_host": "",
                    "db_port": 5432,
                    "db_user": "postgres",
                    "db_name": "astock",
                }.get(key, default),
            ),
            patch.object(cfg_mod.config, "DB_URL", "postgresql+asyncpg://fallback:pw@fbhost/fbdb"),
        ):
            url = cfg_mod.ConfigHandler.get_db_url()
            assert url == "postgresql+asyncpg://fallback:pw@fbhost/fbdb"


class TestSaveDbPasswordEncryptFallback:
    """ConfigHandler.save_db_password 加密 fallback 路径"""

    def test_save_db_password_encrypt_failure_returns_false(self):
        with (
            patch.object(
                cfg_mod.keyring,
                "set_password",
                side_effect=RuntimeError("keyring unavailable"),
            ),
            patch.object(cfg_mod.keyring, "delete_password", MagicMock()),
            patch.object(
                cfg_mod.SecurityManager,
                "encrypt_data",
                side_effect=cfg_mod.DecryptionError("encrypt failed"),
            ),
            patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True),
        ):
            result = cfg_mod.ConfigHandler.save_db_password("my_password")
            assert result is SaveOutcome.FAILED

    def test_security_error_returns_false(self):
        """SecurityManager.encrypt_data 抛 SecurityError → 返回 False"""
        from utils.security_utils import SecurityError

        with (
            patch.object(
                cfg_mod.keyring,
                "set_password",
                side_effect=RuntimeError("keyring unavailable"),
            ),
            patch.object(cfg_mod.keyring, "delete_password", MagicMock()),
            patch.object(
                cfg_mod.SecurityManager,
                "encrypt_data",
                side_effect=SecurityError("security error"),
            ),
            patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True),
        ):
            result = cfg_mod.ConfigHandler.save_db_password("my_password")
            assert result is SaveOutcome.FAILED_NO_SECURE_STORE

    def test_generic_exception_returns_false(self):
        """SecurityManager.encrypt_data 抛普通 Exception → 返回 False"""
        with (
            patch.object(
                cfg_mod.keyring,
                "set_password",
                side_effect=RuntimeError("keyring unavailable"),
            ),
            patch.object(cfg_mod.keyring, "delete_password", MagicMock()),
            patch.object(
                cfg_mod.SecurityManager,
                "encrypt_data",
                side_effect=RuntimeError("unexpected"),
            ),
            patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True),
        ):
            result = cfg_mod.ConfigHandler.save_db_password("my_password")
            assert result is SaveOutcome.FAILED

    def test_fallback_logs_error_not_warning(self):
        """F4（检视 06）：keyring 降级到加密配置属于安全级别降级，须记 error 而非 warning。"""
        with (
            patch.object(
                cfg_mod.keyring,
                "set_password",
                side_effect=RuntimeError("keyring unavailable"),
            ),
            patch.object(cfg_mod.keyring, "delete_password", MagicMock()),
            patch.object(
                cfg_mod.SecurityManager,
                "encrypt_data",
                return_value="ENCRYPTED",
            ),
            patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True),
            patch.object(cfg_mod.logger, "error") as mock_error,
            patch.object(cfg_mod.logger, "warning") as mock_warning,
        ):
            result = cfg_mod.ConfigHandler.save_db_password("my_password")
            assert result is SaveOutcome.SAVED
            assert any("Falling back to SecurityManager" in str(c[0][0]) for c in mock_error.call_args_list)
            assert not any("Falling back to SecurityManager" in str(c[0][0]) for c in mock_warning.call_args_list)


class TestSaveTokenEncryptFallback:
    """ConfigHandler.save_token 加密 fallback 路径"""

    def test_save_token_encrypt_failure_returns_false(self):
        with (
            patch.object(
                cfg_mod.keyring,
                "set_password",
                side_effect=RuntimeError("keyring unavailable"),
            ),
            patch.object(
                cfg_mod.SecurityManager,
                "encrypt_data",
                side_effect=cfg_mod.DecryptionError("encrypt failed"),
            ),
        ):
            result = cfg_mod.ConfigHandler.save_token("my_token")
            assert result is SaveOutcome.FAILED


class TestConfigHandlerSaveConfigReplace:
    @patch.object(cfg_mod.ConfigHandler, "_save_json_atomically", return_value=True)
    def test_replace_mode(self, mock_save):
        cfg_mod.ConfigHandler._config_cache = {"old_key": "old_val"}
        result = cfg_mod.ConfigHandler.save_config({"new_key": "new_val"}, replace=True)
        assert result is True
        saved_data = mock_save.call_args[0][0]
        assert "new_key" in saved_data
        assert "old_key" not in saved_data
        cfg_mod.ConfigHandler._clear_cache()


class TestConfigHandlerGetDbPassword:
    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"db_password_encrypted": "enc_val"},
    )
    @patch.object(cfg_mod.ConfigHandler, "_try_decrypt", return_value="decrypted_pw")
    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    def test_from_encrypted_config(self, mock_kr, mock_decrypt, mock_load):
        result = cfg_mod.ConfigHandler.get_db_password()
        assert result == "decrypted_pw"

    @patch.object(cfg_mod.keyring, "get_password", return_value="keyring_pw")
    def test_from_keyring(self, mock_kr):
        result = cfg_mod.ConfigHandler.get_db_password()
        assert result == "keyring_pw"

    @patch.dict(cfg_mod.os.environ, {"DB_PASSWORD": "env_pw"}, clear=False)
    @patch.object(cfg_mod.keyring, "get_password", return_value="keyring_pw")
    def test_env_variable_highest_priority(self, mock_kr):
        """DB_PASSWORD 环境变量优先级最高，覆盖 keyring"""
        result = cfg_mod.ConfigHandler.get_db_password()
        assert result == "env_pw"
        mock_kr.assert_not_called()

    @patch.dict(cfg_mod.os.environ, {"DB_PASSWORD": ""}, clear=False)
    @patch.object(cfg_mod.keyring, "get_password", return_value="keyring_pw")
    def test_empty_env_variable_skipped(self, mock_kr):
        """空字符串的环境变量不视为有效密码，回退到 keyring"""
        result = cfg_mod.ConfigHandler.get_db_password()
        assert result == "keyring_pw"


class TestConfigHandlerSaveDbPassword:
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(cfg_mod.keyring, "set_password")
    def test_save_to_keyring(self, mock_set, mock_save):
        result = cfg_mod.ConfigHandler.save_db_password("mypassword")
        assert result is SaveOutcome.SAVED
        mock_set.assert_called_once()

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(cfg_mod.keyring, "delete_password")
    def test_empty_password_clears_keyring_and_encrypted_field(self, mock_delete, mock_save):
        """D1-05: 空密码必须清除残留 keyring 条目与加密字段（切库后旧库密码不得保留）。"""
        env = {k: v for k, v in os.environ.items() if k != "DB_PASSWORD"}
        with patch.dict(os.environ, env, clear=True):
            result = cfg_mod.ConfigHandler.save_db_password("")
        assert result is SaveOutcome.SAVED
        mock_delete.assert_called_once_with(cfg_mod.KEYRING_SERVICE_NAME, "db_password")
        mock_save.assert_called_once_with({"db_password_encrypted": ""})

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=False)
    @patch.object(cfg_mod.keyring, "delete_password")
    def test_empty_password_config_clear_failure_returns_failed(self, mock_delete, mock_save):
        """D1-05: 加密字段清除失败不得返回成功（残留密文仍会被当作新连接密码）。"""
        env = {k: v for k, v in os.environ.items() if k != "DB_PASSWORD"}
        with patch.dict(os.environ, env, clear=True):
            result = cfg_mod.ConfigHandler.save_db_password("")
        assert result is SaveOutcome.FAILED

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(cfg_mod.keyring, "delete_password", side_effect=RuntimeError("keyring locked"))
    @patch("utils.config.secrets.is_keyring_available", return_value=True)
    def test_empty_password_keyring_delete_failure_returns_failed(self, mock_probe, mock_delete, mock_save):
        """D1-05: keyring 可用但删除失败 → 不得返回成功。"""
        env = {k: v for k, v in os.environ.items() if k != "DB_PASSWORD"}
        with patch.dict(os.environ, env, clear=True):
            result = cfg_mod.ConfigHandler.save_db_password("")
        assert result is SaveOutcome.FAILED

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(cfg_mod.keyring, "delete_password", side_effect=RuntimeError("no backend"))
    @patch("utils.config.secrets.is_keyring_available", return_value=False)
    def test_empty_password_keyring_unavailable_treated_as_cleared(self, mock_probe, mock_delete, mock_save):
        """keyring 后端不可用 → 条目本就不可读，视为无残留（避免无 keyring 用户无法保存）。"""
        env = {k: v for k, v in os.environ.items() if k != "DB_PASSWORD"}
        with patch.dict(os.environ, env, clear=True):
            result = cfg_mod.ConfigHandler.save_db_password("")
        assert result is SaveOutcome.SAVED

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(cfg_mod.keyring, "delete_password")
    def test_empty_password_env_override_still_clears_stale_copy(self, mock_delete, mock_save):
        """D1-05: DB_PASSWORD 生效时返回 OVERRIDDEN_BY_ENV（非成功），但仍清除旧的持久化副本。"""
        with patch.dict(os.environ, {**os.environ, "DB_PASSWORD": "env-pw"}):
            result = cfg_mod.ConfigHandler.save_db_password("")
        assert result is SaveOutcome.OVERRIDDEN_BY_ENV
        mock_delete.assert_called_once_with(cfg_mod.KEYRING_SERVICE_NAME, "db_password")
        mock_save.assert_called_once_with({"db_password_encrypted": ""})


class TestConfigHandlerGetDbConfig:
    @patch.object(cfg_mod.ConfigHandler, "get_db_password", return_value="pw123")
    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={
            "db_host": "localhost",
            "db_port": 5432,
            "db_user": "admin",
            "db_name": "testdb",
        },
    )
    def test_full_config(self, mock_load, mock_pw):
        result = cfg_mod.ConfigHandler.get_db_config()
        assert result["host"] == "localhost"
        assert result["password"] == "pw123"


class TestConfigHandlerGetLlmConfig:
    @patch.object(cfg_mod.keyring, "get_password", return_value="my-key")
    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={
            "llm_provider": "deepseek",
            "llm_model": "deepseek-v4-flash",
            "llm_base_url": "https://api.deepseek.com",
        },
    )
    def test_deepseek_default_url(self, mock_load, mock_kr):
        result = cfg_mod.ConfigHandler.get_llm_config()
        assert result["provider"] == "deepseek"
        assert result["api_key"] == "my-key"

    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    @patch.object(cfg_mod.ConfigHandler, "_try_decrypt", return_value="")
    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={
            "llm_provider": "openai",
            "llm_model": "gpt-5.4",
            "llm_base_url": "",
        },
    )
    def test_openai_default_url(self, mock_load, mock_decrypt, mock_kr):
        result = cfg_mod.ConfigHandler.get_llm_config()
        assert result["base_url"] == "https://api.openai.com"

    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    @patch.object(cfg_mod.ConfigHandler, "_try_decrypt", return_value="")
    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={
            "llm_provider": "azure",
            "llm_model": "mydeploy",
            "llm_base_url": "https://myresource.openai.azure.com",
            "llm_provider_extras": {
                "azure": {
                    "api_version": "2024-02-01",
                    "resource_name": "myresource",
                    "deployment_name": "mydeploy",
                }
            },
        },
    )
    def test_azure_with_extras(self, mock_load, mock_decrypt, mock_kr):
        result = cfg_mod.ConfigHandler.get_llm_config()
        assert result["azure_resource_name"] == "myresource"
        assert result["azure_deployment_name"] == "mydeploy"


class TestConfigHandlerSaveLlmConfig:
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(cfg_mod.keyring, "set_password")
    def test_save_azure_config(self, mock_kr, mock_save):
        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="azure",
            model="mydeploy",
            base_url="",
            api_key="test-key",
            azure_resource_name="myresource",
            azure_deployment_name="mydeploy",
        )
        assert result is True

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(cfg_mod.keyring, "delete_password")
    def test_save_empty_key_clears(self, mock_del, mock_save):
        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="deepseek",
            model="deepseek-v4-flash",
            base_url="https://api.deepseek.com",
            api_key="",
        )
        assert result is True


class TestConfigHandlerLocalAiTimeout:
    @patch.object(cfg_mod.ConfigHandler, "get_setting", return_value=60)
    def test_get_timeout(self, mock_setting):
        result = cfg_mod.ConfigHandler.get_local_ai_timeout()
        assert result == 60

    @patch.object(cfg_mod.ConfigHandler, "get_setting", return_value=None)
    def test_get_timeout_none(self, mock_setting):
        result = cfg_mod.ConfigHandler.get_local_ai_timeout()
        assert result is None

    @patch.object(cfg_mod.ConfigHandler, "get_setting", return_value="invalid")
    def test_get_timeout_invalid(self, mock_setting):
        result = cfg_mod.ConfigHandler.get_local_ai_timeout()
        assert result is None

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_timeout(self, mock_save):
        cfg_mod.ConfigHandler.set_local_ai_timeout(120)
        mock_save.assert_called_once()


class TestConfigHandlerSaveLocalAiConfig:
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_save_with_kwargs(self, mock_save):
        cfg_mod.ConfigHandler.save_local_ai_config(
            "/path/to/model.gguf",
            timeout=60,
            n_threads=8,
            n_batch=2048,
            n_ctx=8192,
            flash_attn=False,
            n_gpu_layers=1,
        )
        mock_save.assert_called_once()
        saved = mock_save.call_args[0][0]
        assert saved["local_model_path"] == "/path/to/model.gguf"
        assert saved["local_n_threads"] == 8

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_save_returns_bool_true(self, mock_save):
        res = ConfigHandler.save_local_ai_config(model_path="/fake/model", timeout=60)
        assert isinstance(res, bool)
        assert res is True

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=False)
    def test_save_returns_bool_false_on_failure(self, mock_save):
        res = ConfigHandler.save_local_ai_config(model_path="/fake/model", timeout=60)
        assert isinstance(res, bool)
        assert res is False


class TestConfigHandlerNoProxyDomains:
    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"no_proxy_domains": ["localhost", "127.0.0.1"]},
    )
    def test_get_domains(self, mock_load):
        result = cfg_mod.ConfigHandler.get_no_proxy_domains()
        assert result == ["localhost", "127.0.0.1"]

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"no_proxy_domains": "not_a_list"},
    )
    def test_invalid_format(self, mock_load):
        result = cfg_mod.ConfigHandler.get_no_proxy_domains()
        assert result == []

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_domains(self, mock_save):
        result = cfg_mod.ConfigHandler.set_no_proxy_domains(["example.com"])
        assert result is True

    def test_set_invalid_domains(self):
        result = cfg_mod.ConfigHandler.set_no_proxy_domains("not_a_list")
        assert result is False


class TestConfigHandlerSyncIntegrityConfig:
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_defaults(self, mock_load):
        result = cfg_mod.ConfigHandler.get_sync_integrity_config()
        assert result["quotes_tolerance_ratio"] == 0.95
        assert result["quality_threshold"] == 80

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"sync_integrity": {"quotes_tolerance_ratio": 0.90, "quality_threshold": 70}},
    )
    def test_custom(self, mock_load):
        result = cfg_mod.ConfigHandler.get_sync_integrity_config()
        assert result["quotes_tolerance_ratio"] == 0.90
        assert result["quality_threshold"] == 70


class TestConfigHandlerEnsureDefaults:
    @patch.object(cfg_mod.ConfigHandler, "_save_json_atomically", return_value=True)
    def test_merges_and_saves(self, mock_save, tmp_path):
        """磁盘存在部分配置时，ensure_defaults 以磁盘为基底合并默认项并落盘（§5.1）。"""
        config_file = tmp_path / "user_settings.json"
        config_file.write_text(json.dumps({"llm_provider": "deepseek"}), encoding="utf-8")
        with patch.object(cfg_mod, "CONFIG_FILE", str(config_file)):
            cfg_mod.ConfigHandler.ensure_defaults()
            mock_save.assert_called_once()

    @patch.object(cfg_mod.ConfigHandler, "_save_json_atomically", return_value=True)
    def test_no_save_when_already_complete(self, mock_save, tmp_path):
        """磁盘已是完整默认配置时，ensure_defaults 不产生多余写入（§5.1 磁盘为基底）。"""
        config_file = tmp_path / "user_settings.json"
        config_file.write_text(json.dumps(cfg_mod.ConfigHandler.DEFAULT_CONFIG), encoding="utf-8")
        with patch.object(cfg_mod, "CONFIG_FILE", str(config_file)):
            cfg_mod.ConfigHandler.ensure_defaults()
            mock_save.assert_not_called()


class TestRelativeConfigFilePath:
    """D04-001：``ASTOCK_CONFIG_FILE`` 为相对文件名时保存必须成功。

    根因回归：``_save_json_atomically`` 曾对 ``os.path.dirname(path)`` 无条件
    ``os.makedirs``，裸文件名得到空字符串抛 ``FileNotFoundError``，导致
    ``save_config`` 与 ``ensure_defaults`` 全部失败、设置无法落盘。用例在独立
    工作目录内以相对路径配置，断言真实 JSON 落盘、清缓存后重读一致，并覆盖
    子目录 / Unicode+空格 / 父目录不可创建（失败且原件不变、无临时文件残留）。
    """

    @pytest.fixture()
    def relative_config(self, tmp_path, monkeypatch):
        """切到独立目录，把配置路径设为裸相对文件名。"""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(cfg_mod, "CONFIG_FILE", "prefs.json")
        # 声明外部覆盖：禁用 legacy 配置位置迁移（同 TestF10StartupPreserveCorruption）。
        monkeypatch.setenv("ASTOCK_CONFIG_FILE", "prefs.json")
        monkeypatch.setattr(cfg_mod.ConfigHandler, "_config_cache", None)
        yield tmp_path / "prefs.json"
        cfg_mod.ConfigHandler._clear_cache()

    def test_save_bare_filename_persists_real_json(self, relative_config):
        """裸文件名保存 → 落盘成功，清缓存后重读为同一值。"""
        assert ConfigHandler.save_config({"auto_update_time": "03:00"}) is True
        assert relative_config.exists()
        on_disk = json.loads(relative_config.read_text(encoding="utf-8"))
        assert on_disk["auto_update_time"] == "03:00"
        cfg_mod.ConfigHandler._clear_cache()
        assert ConfigHandler.load_config()["auto_update_time"] == "03:00"

    def test_ensure_defaults_bare_filename_writes_defaults(self, relative_config):
        """ensure_defaults 在裸文件名路径上同样能补全并落盘。"""
        ConfigHandler.ensure_defaults()
        assert relative_config.exists()
        on_disk = json.loads(relative_config.read_text(encoding="utf-8"))
        assert on_disk["auto_update_time"] == ConfigHandler.DEFAULT_CONFIG["auto_update_time"]

    def test_save_relative_subdirectory_path(self, tmp_path, monkeypatch):
        """相对路径含子目录 → 自动创建父目录后落盘。"""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(cfg_mod, "CONFIG_FILE", "conf/prefs.json")
        monkeypatch.setenv("ASTOCK_CONFIG_FILE", "conf/prefs.json")
        monkeypatch.setattr(cfg_mod.ConfigHandler, "_config_cache", None)
        assert ConfigHandler.save_config({"auto_update_time": "04:00"}) is True
        target = tmp_path / "conf" / "prefs.json"
        assert json.loads(target.read_text(encoding="utf-8"))["auto_update_time"] == "04:00"

    def test_save_unicode_and_space_path(self, tmp_path, monkeypatch):
        """相对路径含 Unicode 与空格 → 落盘成功。"""
        rel_path = "用户 配置/偏好 设置.json"
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(cfg_mod, "CONFIG_FILE", rel_path)
        monkeypatch.setenv("ASTOCK_CONFIG_FILE", rel_path)
        monkeypatch.setattr(cfg_mod.ConfigHandler, "_config_cache", None)
        assert ConfigHandler.save_config({"auto_update_time": "05:00"}) is True
        target = tmp_path / "用户 配置" / "偏好 设置.json"
        assert json.loads(target.read_text(encoding="utf-8"))["auto_update_time"] == "05:00"

    def test_uncreatable_parent_keeps_original_untouched(self, tmp_path, monkeypatch):
        """父目录不可创建 → 保存返回 False，原件字节不变，无 .tmp 残留（不吞 mkdir 失败）。"""

        def _deny_makedirs(*args, **kwargs):
            raise PermissionError("parent directory is not writable")

        sub_dir = tmp_path / "sub"
        sub_dir.mkdir()
        config_file = sub_dir / "prefs.json"
        config_file.write_text(json.dumps({"auto_update_time": "01:00"}), encoding="utf-8")
        before = config_file.read_bytes()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(cfg_mod, "CONFIG_FILE", "sub/prefs.json")
        monkeypatch.setenv("ASTOCK_CONFIG_FILE", "sub/prefs.json")
        monkeypatch.setattr(cfg_mod.ConfigHandler, "_config_cache", None)
        monkeypatch.setattr("utils.config.storage.os.makedirs", _deny_makedirs)
        assert ConfigHandler.save_config({"auto_update_time": "02:00"}) is False
        assert config_file.read_bytes() == before
        assert not (sub_dir / "prefs.json.tmp").exists()


class TestF10StartupPreserveCorruption:
    """F10 回归：启动补全损坏不写 + 旧情绪七键保留。

    - 坏文件（JSON 损坏 / 根非对象）调用 ensure_defaults 后字节不变，禁止从空 dict 重建默认；
    - 已初始化安全子域结构损坏（F08 语义）时中止，禁止深合并把缺失 security_state
      洗白为空安全态落盘；
    - 真实旧文件依次「启动补全 → scorer 替身读取 → 迁移预览替身读取」，七项值保持；
    - 缺文件首次初始化仍正常落默认；load_config / save_config 同一损坏语义对齐。
    """

    @pytest.fixture()
    def isolated_config(self, tmp_path):
        config_file = tmp_path / "user_settings.json"
        with (
            patch.object(cfg_mod, "CONFIG_FILE", str(config_file)),
            patch.object(cfg_mod.ConfigHandler, "_config_cache", None),
            # 声明外部覆盖：禁用 legacy 配置位置迁移（_migrate_config_location），
            # 否则 APP_ROOT 旧 user_settings.json 被复制进测试文件，
            # 破坏「缺文件首次初始化」用例（test_first_run_initialization_*）的语义。
            patch.dict(os.environ, {"ASTOCK_CONFIG_FILE": str(config_file)}),
        ):
            yield config_file

    @staticmethod
    def _legacy_sentiment_keys():
        """旧版七键及典型盘值（timeout_s 以 int 落盘的历史形态）。"""
        return {
            "news_sentiment_enabled": True,
            "news_sentiment_model_path": "D:/models/finbert.gguf",
            "news_sentiment_head_path": "D:/models/head.npz",
            "news_sentiment_tokenizer_path": "D:/models/tokenizer.json",
            "news_sentiment_n_threads": 4,
            "news_sentiment_max_length": 256,
            "news_sentiment_timeout_s": 45,
        }

    # 配置键 → 消费端替身结果键（scorer/预览产物均为语义短键，与真实消费端同形）
    _CONSUMER_KEY_ALIASES = {
        "news_sentiment_enabled": "enabled",
        "news_sentiment_model_path": "model_path",
        "news_sentiment_head_path": "head_path",
        "news_sentiment_tokenizer_path": "tokenizer_path",
        "news_sentiment_n_threads": "n_threads",
        "news_sentiment_max_length": "max_length",
        "news_sentiment_timeout_s": "timeout_s",
    }

    def _scorer_read_standins(self):
        """scorer 替身：与 services/news_sentiment_scorer.py::_read_config 同型取值。"""
        return {
            "enabled": cfg_mod.ConfigHandler.get_typed("news_sentiment_enabled", bool, False),
            "model_path": cfg_mod.ConfigHandler.get_typed("news_sentiment_model_path", str, ""),
            "head_path": cfg_mod.ConfigHandler.get_typed("news_sentiment_head_path", str, ""),
            "tokenizer_path": cfg_mod.ConfigHandler.get_typed("news_sentiment_tokenizer_path", str, ""),
            "n_threads": cfg_mod.ConfigHandler.get_typed("news_sentiment_n_threads", int, 6),
            "max_length": cfg_mod.ConfigHandler.get_typed("news_sentiment_max_length", int, 128),
            "timeout_s": cfg_mod.ConfigHandler.get_typed("news_sentiment_timeout_s", float, 30.0),
        }

    def _migration_preview_standins(self):
        """迁移预览替身：与 services/model_configuration_service.py 七键映射同型取值。"""
        loaded = cfg_mod.ConfigHandler.load_config()
        return {
            "enabled": bool(loaded.get("news_sentiment_enabled", False)),
            "model_path": loaded.get("news_sentiment_model_path"),
            "head_path": loaded.get("news_sentiment_head_path"),
            "tokenizer_path": loaded.get("news_sentiment_tokenizer_path"),
            "n_threads": loaded.get("news_sentiment_n_threads"),
            "max_length": loaded.get("news_sentiment_max_length"),
            "timeout_s": loaded.get("news_sentiment_timeout_s"),
        }

    def test_default_config_registers_legacy_sentiment_keys(self):
        """七键已登记进 AppConfig 默认导出（ensure_defaults 不再当未知键清理的前提）。"""
        for key in self._legacy_sentiment_keys():
            assert key in cfg_mod.ConfigHandler.DEFAULT_CONFIG

    def test_corrupt_file_bytes_unchanged_after_ensure_defaults(self, isolated_config):
        """F10 核心回归：坏文件调用后字节不变，缓存不落默认重建值。"""
        isolated_config.write_bytes(b'{"llm_provider": "deep", "ts_tok')
        before = isolated_config.read_bytes()
        cfg_mod.ConfigHandler.ensure_defaults()
        assert isolated_config.read_bytes() == before
        assert cfg_mod.ConfigHandler._config_cache is None

    def test_root_not_object_preserved_after_ensure_defaults(self, isolated_config):
        """根非对象（合法 JSON 数组）同样按损坏处理，字节不变。"""
        isolated_config.write_bytes(b'["not", "an", "object"]')
        before = isolated_config.read_bytes()
        cfg_mod.ConfigHandler.ensure_defaults()
        assert isolated_config.read_bytes() == before

    def test_security_subdomain_corruption_aborts_ensure_defaults(self, isolated_config):
        """F08→F10 边界：v1 域缺 security_state 时中止，禁止深合并补默认洗白落盘。"""
        raw = {"llm_provider": "deepseek", "model_management": {"schema_version": 1, "config_revision": 5}}
        isolated_config.write_text(json.dumps(raw), encoding="utf-8")
        before = isolated_config.read_bytes()
        cfg_mod.ConfigHandler.ensure_defaults()
        assert isolated_config.read_bytes() == before
        after = json.loads(isolated_config.read_text(encoding="utf-8"))
        assert after["model_management"]["config_revision"] == 5
        assert "security_state" not in after["model_management"]

    def test_ensure_defaults_preserves_legacy_sentiment_keys(self, isolated_config):
        """旧文件含七键时启动补全后盘面值保持（不再被未知键清理删除）。"""
        isolated_config.write_text(
            json.dumps({"llm_provider": "deepseek", **self._legacy_sentiment_keys()}), encoding="utf-8"
        )
        cfg_mod.ConfigHandler.ensure_defaults()
        raw = json.loads(isolated_config.read_text(encoding="utf-8"))
        for key, val in self._legacy_sentiment_keys().items():
            assert raw[key] == val

    def test_legacy_file_startup_scorer_preview_values_preserved(self, isolated_config):
        """核心回归：真实旧文件依次启动补全 → scorer 替身 → 预览替身，七项值保持。"""
        isolated_config.write_text(
            json.dumps({"llm_provider": "deepseek", **self._legacy_sentiment_keys()}), encoding="utf-8"
        )
        cfg_mod.ConfigHandler.ensure_defaults()
        scorer_vals = self._scorer_read_standins()
        preview_vals = self._migration_preview_standins()
        for key, val in self._legacy_sentiment_keys().items():
            consumer_key = self._CONSUMER_KEY_ALIASES[key]
            assert scorer_vals[consumer_key] == val, f"scorer 替身读取失真: {key}"
            assert preview_vals[consumer_key] == val, f"迁移预览替身读取失真: {key}"

    def test_first_run_initialization_still_writes_defaults(self, isolated_config):
        """缺文件首次初始化不受影响：正常落默认（含 mm 域与七键默认）。"""
        assert not isolated_config.exists()
        cfg_mod.ConfigHandler.ensure_defaults()
        raw = json.loads(isolated_config.read_text(encoding="utf-8"))
        assert raw["model_management"]["schema_version"] == 1
        assert raw["news_sentiment_enabled"] is False
        assert raw["news_sentiment_n_threads"] == 6

    def test_load_config_defaults_on_security_corruption_file_preserved(self, isolated_config):
        """load_config 磁盘路径安全域损坏：显式落默认缓存，不写回磁盘、不洗白盘面。"""
        raw = {"llm_provider": "openai", "model_management": {"schema_version": 1, "config_revision": 2}}
        isolated_config.write_text(json.dumps(raw), encoding="utf-8")
        before = isolated_config.read_bytes()
        loaded = cfg_mod.ConfigHandler.load_config()
        # 回退默认（非盘面洗白值：config_revision 保持默认 1 而非盘上 2）
        assert loaded["llm_provider"] == "deepseek"
        assert loaded["model_management"]["config_revision"] == 1
        assert isolated_config.read_bytes() == before

    def test_save_config_aborts_on_security_corrupted_disk(self, isolated_config):
        """save_config 纵深拦截①：合法 JSON + 安全域结构损坏 → 拒写，盘面不变。"""
        raw = {"llm_provider": "deepseek", "model_management": {"schema_version": 1, "config_revision": 2}}
        isolated_config.write_text(json.dumps(raw), encoding="utf-8")
        before = isolated_config.read_bytes()
        assert cfg_mod.ConfigHandler.save_config({"log_level": "DEBUG"}) is False
        assert isolated_config.read_bytes() == before

    def test_save_config_aborts_on_partial_mm_in_merge_payload(self, isolated_config):
        """save_config 纵深拦截②（F09 遗留①）：合并携带部分安全子域 → 拒写。"""
        isolated_config.write_text(json.dumps({"llm_provider": "deepseek"}), encoding="utf-8")
        before = isolated_config.read_bytes()
        partial_mm = {"model_management": {"schema_version": 1, "config_revision": 9}}
        assert cfg_mod.ConfigHandler.save_config(partial_mm) is False
        assert isolated_config.read_bytes() == before

    def test_save_config_persists_normal_keys_with_legacy_sentiment_values(self, isolated_config):
        """正常旧文件（含七键）普通保存仍成功，七键往返不丢。"""
        isolated_config.write_text(
            json.dumps({"llm_provider": "deepseek", **self._legacy_sentiment_keys()}), encoding="utf-8"
        )
        assert cfg_mod.ConfigHandler.save_config({"log_level": "DEBUG"}) is True
        raw = json.loads(isolated_config.read_text(encoding="utf-8"))
        assert raw["log_level"] == "DEBUG"
        for key, val in self._legacy_sentiment_keys().items():
            assert raw[key] == val

    def test_ensure_defaults_preserves_strategy_presets(self, isolated_config):
        """策略预设（strategy_presets_* 动态键）为用户数据：启动清理不得删除。

        回归：ensure_defaults 清理未知键时此前只豁免 ai_strategy_prompt_ 前缀，
        strategy_presets_* 被当作废弃键清除，用户保存的策略预设每次启动即丢失。
        """
        presets = {"激进": {"rsi_threshold": 20}, "稳健": {"rsi_threshold": 35}}
        isolated_config.write_text(
            json.dumps({"llm_provider": "deepseek", "strategy_presets_oversold": presets}),
            encoding="utf-8",
        )
        cfg_mod.ConfigHandler.ensure_defaults()
        raw = json.loads(isolated_config.read_text(encoding="utf-8"))
        assert raw["strategy_presets_oversold"] == presets
        # 读路径同样保留（model_validate extra=allow 往返不丢）
        cfg_mod.ConfigHandler._clear_cache()
        assert cfg_mod.ConfigHandler.load_config()["strategy_presets_oversold"] == presets

    def test_ensure_defaults_preserves_runtime_extension_keys(self, isolated_config):
        """运行期扩展键（非 AppConfig 字段）跨启动保留，不得被未知键清理删除。

        回归：ensure_defaults 仅豁免 ai_strategy_prompt_ / strategy_presets_ 前缀；
        ai_news_max_concurrent / llm_recent_selections / local_model_sha256(_path)
        经 AppConfig extra="allow" 落盘但不在 DEFAULT_CONFIG 键集内，每次启动即被清除
        （AI 新闻并发设置、最近模型选择记录、本地模型完整性基线随之丢失）。
        """
        runtime_keys = {
            "ai_news_max_concurrent": 3,
            "llm_recent_selections": [{"provider": "deepseek", "model": "deepseek-chat"}],
            "local_model_sha256": "abc123",
            "local_model_sha256_path": "D:/models/qwen.gguf",
        }
        isolated_config.write_text(
            json.dumps({"llm_provider": "deepseek", **runtime_keys, "obsolete_deprecated_key": 1}),
            encoding="utf-8",
        )
        cfg_mod.ConfigHandler.ensure_defaults()
        raw = json.loads(isolated_config.read_text(encoding="utf-8"))
        for key, val in runtime_keys.items():
            assert raw[key] == val, f"运行期扩展键被启动清理误删: {key}"
        # 清理语义不失效：真正的未知/废弃键仍被移除
        assert "obsolete_deprecated_key" not in raw

    def test_ensure_defaults_preserves_ai_role_prompts(self, isolated_config):
        """研究角色追加 Prompt 与版本绑定（ai_role_prompt_*）跨重启保留（D01-01）。

        回归：save_ai_role_prompts 写入的 ai_role_prompt_append_* /
        ai_role_prompt_version_* 既不在 AppConfig 字段也不在保留集合/豁免前缀，
        启动清理按未知键删除并写回磁盘，用户保存的研究角色 Prompt 每次重启即丢失。
        """
        assert cfg_mod.ConfigHandler.save_ai_role_prompts({"main": "追加规则"}, {"main": "v2"}) is True
        cfg_mod.ConfigHandler.ensure_defaults()

        raw = json.loads(isolated_config.read_text(encoding="utf-8"))
        assert raw["ai_role_prompt_append_main"] == "追加规则"
        assert raw["ai_role_prompt_version_main"] == "v2"
        # 读路径同样保留（重启后经 load_config 读到同一内容）
        cfg_mod.ConfigHandler._clear_cache()
        assert cfg_mod.ConfigHandler.get_ai_role_prompt_append("main") == "追加规则"
        assert cfg_mod.ConfigHandler.get_ai_role_prompt_version("main") == "v2"

    def test_ensure_defaults_preserves_agent_research_budget_and_launch_keys(self, isolated_config):
        """研究费用上限与执行引擎派发开关跨重启保留（D01-02）。

        回归：save_agent_research_config 把 agent_research_cost_limit_cny /
        agent_runtime_launch_allowed 经 AppConfig extra="allow" 落盘，但两键既不是
        AppConfig 字段也不在保留集合，启动清理按未知键删除并回写磁盘——
        用户设置的单次研究费用上限重启后静默失效、执行引擎开关每次重启被重置为关闭。
        """
        from utils.config.llm import (
            get_agent_runtime_launch_allowed,
            save_agent_research_config,
        )

        assert (
            save_agent_research_config(
                "main",
                True,
                6,
                "",
                runtime_launch_allowed=True,
                cost_limit_cny=5.0,
            )
            is True
        )
        stored = json.loads(isolated_config.read_text(encoding="utf-8"))
        assert stored["agent_runtime_launch_allowed"] is True
        assert stored["agent_research_cost_limit_cny"] == 5.0

        # 同时注入一个真正的废弃键，验证「保留」不削弱既有清理语义
        stored["obsolete_deprecated_key"] = 1
        isolated_config.write_text(json.dumps(stored), encoding="utf-8")

        cfg_mod.ConfigHandler.ensure_defaults()

        raw = json.loads(isolated_config.read_text(encoding="utf-8"))
        assert raw["agent_runtime_launch_allowed"] is True, "执行引擎派发开关被启动清理误删"
        assert raw["agent_research_cost_limit_cny"] == 5.0, "单次研究费用上限被启动清理误删"
        assert "obsolete_deprecated_key" not in raw
        # 读路径同样拿到用户设置（清缓存后从磁盘重读，避免缓存掩盖持久化缺陷）
        cfg_mod.ConfigHandler._clear_cache()
        assert get_agent_runtime_launch_allowed() is True
        # 费用上限按落盘值断言配置层结果：读取侧 getter
        # （utils.config.llm.get_agent_research_cost_limit_cny 经 get_typed(key, object, ...)）
        # 恒抛 TypeError 回落 None，属另一处读取缺陷（范围外，已上报），不在本用例内断言。
        assert cfg_mod.ConfigHandler.load_config()["agent_research_cost_limit_cny"] == 5.0

    def test_ensure_defaults_does_not_fabricate_agent_research_keys(self, isolated_config):
        """未配置时不得凭空补值（R21）：两键缺失即缺失，保持读取侧回落语义。"""
        assert not isolated_config.exists()
        cfg_mod.ConfigHandler.ensure_defaults()
        raw = json.loads(isolated_config.read_text(encoding="utf-8"))
        assert "agent_runtime_launch_allowed" not in raw
        assert "agent_research_cost_limit_cny" not in raw


class TestConfigHandlerGetTokenKeyringMigration:
    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"ts_token": "encrypted_val"})
    @patch.object(cfg_mod.ConfigHandler, "_try_decrypt", return_value="decrypted_token")
    @patch.object(cfg_mod.keyring, "set_password")
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_migrates_to_keyring(self, mock_save, mock_set_pw, mock_decrypt, mock_load, mock_get_pw):
        result = cfg_mod.ConfigHandler.get_token()
        assert result == "decrypted_token"
        mock_set_pw.assert_called_once()


class TestConfigMigrationWarnings:
    """P3-Config-Return-Propagation-Gaps: 读时迁移路径失败告警测试。

    覆盖 get_token 与 get_llm_config 两条迁移路径，验证：
    ① save_config 返回 False 时触发 logger.warning；
    ② 迁移失败不破坏返回值契约（get_token 返回 str，get_llm_config 返回 dict）；
    ③ _persist_migration 助手本身的成功/失败返回值。
    """

    def test_persist_migration_returns_true_on_success(self):
        """_persist_migration 成功时返回 True。"""
        with patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True) as mock_save:
            result = cfg_mod.ConfigHandler._persist_migration({"ts_token": ""}, "clear ts_token")
            assert result is True
            mock_save.assert_called_once_with({"ts_token": ""})

    def test_persist_migration_returns_false_on_failure(self):
        """_persist_migration 失败时返回 False 且触发 logger.warning。"""
        with (
            patch.object(cfg_mod.ConfigHandler, "save_config", return_value=False),
            patch.object(cfg_mod.logger, "warning") as mock_warning,
        ):
            result = cfg_mod.ConfigHandler._persist_migration({"ts_token": ""}, "clear ts_token")
            assert result is False
            # 强断言：验证 warning 含 migration_name 与幂等提示
            mock_warning.assert_called_once_with(
                "[ConfigHandler] config migration failed: %s (will retry on next startup)",
                "clear ts_token",
            )

    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"ts_token": "encrypted_val"})
    @patch.object(cfg_mod.ConfigHandler, "_try_decrypt", return_value="decrypted_token")
    @patch.object(cfg_mod.keyring, "set_password")
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=False)
    @patch.object(cfg_mod.logger, "warning")
    def test_get_token_warns_on_migration_failure(
        self, mock_warning, mock_save, mock_set_pw, mock_decrypt, mock_load, mock_get_pw
    ):
        """P3-Config-Return-Propagation-Gaps: get_token 迁移失败时触发 logger.warning。"""
        result = cfg_mod.ConfigHandler.get_token()
        # 返回值契约不变：仍返回 token 字符串
        assert result == "decrypted_token"
        # 强断言：验证 warning 含 ts_token 迁移名称
        mock_warning.assert_called_once_with(
            "[ConfigHandler] config migration failed: %s (will retry on next startup)",
            "clear ts_token after keyring migration",
        )

    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"ts_token": "encrypted_val"})
    @patch.object(cfg_mod.ConfigHandler, "_try_decrypt", return_value="decrypted_token")
    @patch.object(cfg_mod.keyring, "set_password")
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(cfg_mod.logger, "warning")
    def test_get_token_no_warning_on_migration_success(
        self, mock_warning, mock_save, mock_set_pw, mock_decrypt, mock_load, mock_get_pw
    ):
        """P3-Config-Return-Propagation-Gaps: get_token 迁移成功时不触发 warning。"""
        result = cfg_mod.ConfigHandler.get_token()
        assert result == "decrypted_token"
        mock_warning.assert_not_called()

    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"ai_api_key": "encrypted_val"})
    @patch.object(cfg_mod.ConfigHandler, "_try_decrypt", return_value="decrypted_key")
    @patch.object(cfg_mod.keyring, "set_password")
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=False)
    @patch.object(cfg_mod.logger, "warning")
    def test_get_llm_config_warns_on_migration_failure(
        self, mock_warning, mock_save, mock_set_pw, mock_decrypt, mock_load, mock_get_pw
    ):
        """P3-Config-Return-Propagation-Gaps: get_llm_config 迁移失败时触发 logger.warning。"""
        result = cfg_mod.ConfigHandler.get_llm_config()
        # 返回值契约不变：仍返回 dict 且 api_key 为迁移后的值
        assert isinstance(result, dict)
        assert result["api_key"] == "decrypted_key"
        # 强断言：验证 warning 含 ai_api_key 迁移名称
        mock_warning.assert_called_once_with(
            "[ConfigHandler] config migration failed: %s (will retry on next startup)",
            "clear ai_api_key after keyring migration",
        )

    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"ai_api_key": "encrypted_val"})
    @patch.object(cfg_mod.ConfigHandler, "_try_decrypt", return_value="decrypted_key")
    @patch.object(cfg_mod.keyring, "set_password")
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(cfg_mod.logger, "warning")
    def test_get_llm_config_no_warning_on_migration_success(
        self, mock_warning, mock_save, mock_set_pw, mock_decrypt, mock_load, mock_get_pw
    ):
        """P3-Config-Return-Propagation-Gaps: get_llm_config 迁移成功时不触发 warning。"""
        result = cfg_mod.ConfigHandler.get_llm_config()
        assert isinstance(result, dict)
        assert result["api_key"] == "decrypted_key"
        mock_warning.assert_not_called()


class TestConfigHandlerNoLockReentry:
    """C-P1-7: Verify save_config does not call load_config inside write lock,
    which would cause deadlock with RWLockFair (non-reentrant)."""

    def test_save_config_does_not_call_load_config(self):
        with patch.object(cfg_mod.ConfigHandler, "load_config") as mock_load:
            mock_load.return_value = {"test_key": "test_val"}
            with patch.object(cfg_mod.ConfigHandler, "_save_json_atomically", return_value=True):
                cfg_mod.ConfigHandler._config_cache = {"test_key": "old_val"}
                cfg_mod.ConfigHandler.save_config({"test_key": "new_val"})
                mock_load.assert_not_called()

    def test_save_config_no_deadlock_on_reentry(self):
        original_cache = cfg_mod.ConfigHandler._config_cache
        try:
            cfg_mod.ConfigHandler._config_cache = {"key": "val"}
            with patch.object(cfg_mod.ConfigHandler, "_save_json_atomically", return_value=True):
                result = cfg_mod.ConfigHandler.save_config({"key": "updated"})
                assert result is True
        finally:
            cfg_mod.ConfigHandler._config_cache = original_cache


class TestGetDbConfigUsesDefaultConfig:
    """Q-P2-8: get_db_config() should use DEFAULT_CONFIG as default value source,
    not hardcoded literals, so defaults stay in sync."""

    @patch.object(cfg_mod.ConfigHandler, "get_db_password", return_value="pw")
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_host_defaults_from_default_config(self, mock_load, mock_pw):
        result = cfg_mod.ConfigHandler.get_db_config()
        assert result["host"] == cfg_mod.ConfigHandler.DEFAULT_CONFIG["db_host"]

    @patch.object(cfg_mod.ConfigHandler, "get_db_password", return_value="pw")
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_port_defaults_from_default_config(self, mock_load, mock_pw):
        result = cfg_mod.ConfigHandler.get_db_config()
        assert result["port"] == cfg_mod.ConfigHandler.DEFAULT_CONFIG["db_port"]

    @patch.object(cfg_mod.ConfigHandler, "get_db_password", return_value="pw")
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_user_defaults_from_default_config(self, mock_load, mock_pw):
        result = cfg_mod.ConfigHandler.get_db_config()
        assert result["user"] == cfg_mod.ConfigHandler.DEFAULT_CONFIG["db_user"]

    @patch.object(cfg_mod.ConfigHandler, "get_db_password", return_value="pw")
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_database_defaults_from_default_config(self, mock_load, mock_pw):
        result = cfg_mod.ConfigHandler.get_db_config()
        assert result["database"] == cfg_mod.ConfigHandler.DEFAULT_CONFIG["db_name"]

    @patch.object(cfg_mod.ConfigHandler, "get_db_password", return_value="pw")
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"db_host": "10.0.0.1"})
    def test_custom_host_overrides_default(self, mock_load, mock_pw):
        result = cfg_mod.ConfigHandler.get_db_config()
        assert result["host"] == "10.0.0.1"

    def test_default_config_host_is_empty(self):
        assert cfg_mod.ConfigHandler.DEFAULT_CONFIG["db_host"] == ""


class TestSaveTokenKeyringClearFailure:
    """D01-10: 清空 token 时 keyring 删除失败必须上报，不得假报成功。"""

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(
        cfg_mod.keyring,
        "delete_password",
        side_effect=RuntimeError("keyring locked"),
    )
    @patch("utils.config.secrets.is_keyring_available", return_value=True)
    def test_empty_token_keyring_delete_failure_returns_failed(self, mock_probe, mock_del, mock_save):
        """keyring 可用但删除失败 → FAILED（旧 token 仍可被读到，不得报已清除）。"""
        with patch.dict(cfg_mod.os.environ, {k: v for k, v in os.environ.items() if k != "TS_TOKEN"}, clear=True):
            result = cfg_mod.ConfigHandler.save_token("")
        assert result is SaveOutcome.FAILED
        # 磁盘密文照常清除（尽力两处都清），失败信息经返回值上报
        mock_save.assert_called_once_with({"ts_token": ""})

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(
        cfg_mod.keyring,
        "delete_password",
        side_effect=RuntimeError("no backend"),
    )
    @patch("utils.config.secrets.is_keyring_available", return_value=False)
    def test_empty_token_keyring_unavailable_treated_as_cleared(self, mock_probe, mock_del, mock_save):
        """keyring 后端整体不可用 → 条目本就不可读，视为无残留（SAVED）。"""
        with patch.dict(cfg_mod.os.environ, {k: v for k, v in os.environ.items() if k != "TS_TOKEN"}, clear=True):
            result = cfg_mod.ConfigHandler.save_token("")
        assert result is SaveOutcome.SAVED


class TestSaveDbPasswordKeyringDeleteLogsDebug:
    """Q-P1-3: save_db_password fallback path should log debug when keyring
    deletion fails, not silently swallow the exception."""

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(cfg_mod.SecurityManager, "encrypt_data", return_value="encrypted")
    @patch.object(
        cfg_mod.keyring,
        "delete_password",
        side_effect=RuntimeError("keyring unavailable"),
    )
    @patch.object(cfg_mod.keyring, "set_password", side_effect=RuntimeError("keyring unavailable"))
    def test_fallback_logs_debug_on_keyring_delete_failure(self, mock_set, mock_del, mock_enc, mock_save):
        with patch.object(cfg_mod, "logger") as mock_logger:
            cfg_mod.ConfigHandler.save_db_password("my_password")
            debug_calls = [c for c in mock_logger.debug.call_args_list if any("db_password" in str(a) for a in c.args)]
            assert len(debug_calls) >= 1


class TestSaveLlmConfigEmptyKeyClear:
    """D01-10: 清空 api_key 时 keyring 删除失败必须上报（False），且不落半提交配置。"""

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(
        cfg_mod.keyring,
        "delete_password",
        side_effect=RuntimeError("keyring locked"),
    )
    @patch("utils.config.secrets.is_keyring_available", return_value=True)
    def test_empty_api_key_keyring_delete_failure_returns_false(self, mock_probe, mock_del, mock_save, monkeypatch):
        """keyring 可用但删除失败 → 返回 False，且非敏感字段不得落盘（避免密钥/配置错配）。"""
        monkeypatch.delenv(cfg_mod.ENV_FALLBACK_MAP["ai_api_key"], raising=False)
        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="deepseek",
            model="deepseek-v4-flash",
            base_url="https://api.deepseek.com",
            api_key="",
        )
        assert result is False
        mock_save.assert_not_called()

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(
        cfg_mod.keyring,
        "delete_password",
        side_effect=RuntimeError("no backend"),
    )
    @patch("utils.config.secrets.is_keyring_available", return_value=False)
    def test_empty_api_key_keyring_unavailable_treated_as_cleared(self, mock_probe, mock_del, mock_save, monkeypatch):
        """keyring 后端整体不可用 → 视为无残留，单次提交（含密文字段清空）后返回 True。"""
        monkeypatch.delenv(cfg_mod.ENV_FALLBACK_MAP["ai_api_key"], raising=False)
        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="deepseek",
            model="deepseek-v4-flash",
            base_url="https://api.deepseek.com",
            api_key="",
        )
        assert result is True
        # 单次原子提交：provider/model/base_url 与密文字段清空同批落盘
        assert mock_save.call_count == 1
        assert mock_save.call_args[0][0]["ai_api_key"] == ""
        assert mock_save.call_args[0][0]["llm_provider"] == "deepseek"


class TestSaveTokenEnvShortCircuit:
    """M2: save_token 在 TS_TOKEN 环境变量存在时跳过 keyring 读写（含空值分支 delete_password 隔离）"""

    @patch.dict(cfg_mod.os.environ, {"TS_TOKEN": "env_token"}, clear=False)
    @patch.object(cfg_mod.keyring, "delete_password")
    @patch.object(cfg_mod.keyring, "set_password")
    def test_empty_token_skips_keyring_delete_when_env_exists(self, mock_set, mock_del):
        """TS_TOKEN 存在时，save_token("") 不删除 keyring"""
        result = cfg_mod.ConfigHandler.save_token("")
        assert result is SaveOutcome.OVERRIDDEN_BY_ENV
        mock_del.assert_not_called()
        mock_set.assert_not_called()

    @patch.dict(cfg_mod.os.environ, {"TS_TOKEN": "env_token"}, clear=False)
    @patch.object(cfg_mod.keyring, "set_password")
    def test_nonempty_token_skips_keyring_write_when_env_exists(self, mock_set):
        """TS_TOKEN 存在时，save_token("valid") 不写入 keyring"""
        result = cfg_mod.ConfigHandler.save_token("valid_token")
        assert result is SaveOutcome.OVERRIDDEN_BY_ENV
        mock_set.assert_not_called()


class TestSaveLlmConfigEnvShortCircuit:
    """M3: save_llm_config 在 AI_API_KEY 环境变量存在时跳过 keyring 读写（含空值分支 delete_password 隔离）"""

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.dict(cfg_mod.os.environ, {"AI_API_KEY": "env_key"}, clear=False)
    @patch.object(cfg_mod.keyring, "delete_password")
    @patch.object(cfg_mod.keyring, "set_password")
    def test_empty_api_key_skips_keyring_delete_when_env_exists(self, mock_set, mock_del, mock_save):
        """AI_API_KEY 存在时，save_llm_config(api_key="") 不删除 keyring，但仍持久化 provider/model/base_url"""
        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="deepseek",
            model="deepseek-v4-flash",
            base_url="https://api.deepseek.com",
            api_key="",
        )
        assert result is True
        mock_del.assert_not_called()
        mock_set.assert_not_called()
        # M2: 验证非敏感配置字段仍被持久化（环境变量短路仅保护 keyring，不跳过 save_config）
        mock_save.assert_called_once()

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.dict(cfg_mod.os.environ, {"AI_API_KEY": "env_key"}, clear=False)
    @patch.object(cfg_mod.keyring, "set_password")
    def test_nonempty_api_key_skips_keyring_write_when_env_exists(self, mock_set, mock_save):
        """AI_API_KEY 存在时，save_llm_config(api_key="valid") 不写入 keyring，但仍持久化 provider/model/base_url"""
        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="deepseek",
            model="deepseek-v4-flash",
            base_url="https://api.deepseek.com",
            api_key="new_key",
        )
        assert result is True
        mock_set.assert_not_called()
        # M2: 验证非敏感配置字段仍被持久化（环境变量短路仅保护 keyring，不跳过 save_config）
        mock_save.assert_called_once()

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.dict(cfg_mod.os.environ, {"AI_API_KEY": "env_key"}, clear=False)
    @patch.object(cfg_mod.keyring, "set_password")
    def test_nonempty_api_key_logs_warning_when_env_overrides(self, mock_set, mock_save):
        """A-02: AI_API_KEY 覆盖生效时提交非空 api_key——密钥未持久化，仍返回 True，
        但须发出 warning 告知该降级（避免静默假报保存成功）。消息含环境变量名、不含密钥明文。"""
        with patch.object(cfg_mod, "logger") as mock_logger:
            result = cfg_mod.ConfigHandler.save_llm_config(
                provider="deepseek",
                model="deepseek-v4-flash",
                base_url="https://api.deepseek.com",
                api_key="new_key",
            )
        assert result is True
        mock_set.assert_not_called()
        mock_save.assert_called_once()
        warning_calls = [c for c in mock_logger.warning.call_args_list if "AI_API_KEY" in str(c.args)]
        assert len(warning_calls) >= 1
        assert any("not persisted" in str(c.args[0]) for c in warning_calls)
        # R9: warning 不得携带提交的密钥明文
        assert all("new_key" not in str(c) for c in mock_logger.warning.call_args_list)


class TestGetLlmConfigCustomModelsIsolation:
    """R3-1: get_llm_config() must return a deep copy of custom_models,
    not a reference to DEFAULT_CONFIG, to prevent mutation of defaults."""

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    def test_custom_models_is_deepcopy_not_reference(self, mock_kr, mock_load):
        result = cfg_mod.ConfigHandler.get_llm_config()
        cm = result["custom_models"]
        assert cm == cfg_mod.ConfigHandler.DEFAULT_CONFIG["llm_custom_models"]
        assert cm is not cfg_mod.ConfigHandler.DEFAULT_CONFIG["llm_custom_models"]

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    def test_mutating_custom_models_does_not_affect_default(self, mock_kr, mock_load):
        result = cfg_mod.ConfigHandler.get_llm_config()
        result["custom_models"]["test_provider"] = ["model_x"]
        assert "test_provider" not in cfg_mod.ConfigHandler.DEFAULT_CONFIG["llm_custom_models"]

    # --- Issue #70 (P2-2): custom_model_contexts 返回契约与 deepcopy 隔离 ---
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    def test_custom_model_contexts_is_deepcopy_not_reference(self, mock_kr, mock_load):
        result = cfg_mod.ConfigHandler.get_llm_config()
        cmc = result["custom_model_contexts"]
        assert cmc == cfg_mod.ConfigHandler.DEFAULT_CONFIG["llm_custom_model_contexts"]
        assert cmc is not cfg_mod.ConfigHandler.DEFAULT_CONFIG["llm_custom_model_contexts"]

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    def test_mutating_custom_model_contexts_does_not_affect_default(self, mock_kr, mock_load):
        result = cfg_mod.ConfigHandler.get_llm_config()
        result["custom_model_contexts"]["test_provider"] = {"model_x": 32000}
        assert "test_provider" not in cfg_mod.ConfigHandler.DEFAULT_CONFIG["llm_custom_model_contexts"]

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"llm_custom_model_contexts": {"custom": {"my-model": 32000}}},
    )
    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    def test_custom_model_contexts_passed_through(self, mock_kr, mock_load):
        result = cfg_mod.ConfigHandler.get_llm_config()
        assert result["custom_model_contexts"] == {"custom": {"my-model": 32000}}


class TestGetNoProxyDomainsIsolation:
    """R3-1b: get_no_proxy_domains() must return a copy of the list,
    not a reference to DEFAULT_CONFIG, to prevent mutation of defaults."""

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_returns_copy_not_reference(self, mock_load):
        result = cfg_mod.ConfigHandler.get_no_proxy_domains()
        assert result == cfg_mod.ConfigHandler.DEFAULT_CONFIG["no_proxy_domains"]
        assert result is not cfg_mod.ConfigHandler.DEFAULT_CONFIG["no_proxy_domains"]

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_mutating_result_does_not_affect_default(self, mock_load):
        result = cfg_mod.ConfigHandler.get_no_proxy_domains()
        result.append("evil.example.com")
        assert "evil.example.com" not in cfg_mod.ConfigHandler.DEFAULT_CONFIG["no_proxy_domains"]


class TestGetSyncIntegrityConfigUsesDefaultConfig:
    """R3-2: get_sync_integrity_config() should use DEFAULT_CONFIG as
    default value source for nested keys, not hardcoded literals."""

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_quotes_tolerance_from_default_config(self, mock_load):
        result = cfg_mod.ConfigHandler.get_sync_integrity_config()
        assert (
            result["quotes_tolerance_ratio"]
            == (cfg_mod.ConfigHandler.DEFAULT_CONFIG["sync_integrity"]["quotes_tolerance_ratio"])
        )

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_quality_weights_from_default_config(self, mock_load):
        result = cfg_mod.ConfigHandler.get_sync_integrity_config()
        assert result["quality_weights"] == cfg_mod.ConfigHandler.DEFAULT_CONFIG["sync_integrity"]["quality_weights"]

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"sync_integrity": {"quotes_tolerance_ratio": 0.5}},
    )
    def test_partial_config_overrides_default(self, mock_load):
        result = cfg_mod.ConfigHandler.get_sync_integrity_config()
        assert result["quotes_tolerance_ratio"] == 0.5
        assert (
            result["indicators_tolerance_ratio"]
            == (cfg_mod.ConfigHandler.DEFAULT_CONFIG["sync_integrity"]["indicators_tolerance_ratio"])
        )


class TestGetMaxIoWorkersUsesDefaultConfig:
    """R3-5: get_max_io_workers() should use DEFAULT_CONFIG as default value
    source for max_io_workers. Note: result is capped by db_capacity."""

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_max_io_workers_capped_by_db_capacity(self, mock_load):
        result = cfg_mod.ConfigHandler.get_max_io_workers()
        db_capacity = (
            cfg_mod.ConfigHandler.DEFAULT_CONFIG["db_connection_pool_size"]
            + cfg_mod.ConfigHandler.DEFAULT_CONFIG["db_max_overflow"]
        )
        # Default max_io_workers is 0 (auto), so result = min(cpu_count, db_capacity)
        assert result == min(os.cpu_count() or 4, db_capacity)

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={
            "max_io_workers": 5,
            "db_connection_pool_size": 20,
            "db_max_overflow": 10,
        },
    )
    def test_custom_io_workers_within_db_capacity(self, mock_load):
        result = cfg_mod.ConfigHandler.get_max_io_workers()
        assert result == 5

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={
            "max_io_workers": 16,
            "db_connection_pool_size": 10,
            "db_max_overflow": 5,
        },
    )
    def test_explicit_io_workers_exceeding_db_capacity_capped(self, mock_load):
        """User explicitly sets max_io_workers=16 but db_capacity=15 → capped to 15."""
        result = cfg_mod.ConfigHandler.get_max_io_workers()
        assert result == 15


class TestMultiProviderCredentials:
    """P0-8: 多供应商凭证存储与读取测试"""

    @patch.object(cfg_mod.keyring, "set_password")
    def test_save_provider_credential(self, mock_set, isolated_provider_config):
        result = cfg_mod.ConfigHandler.save_provider_credential(
            provider="qwen",
            api_key="qwen_key_123",
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            models=["qwen-plus", "qwen-turbo"],
        )
        assert result.all_ok is True
        assert result.api_key is SaveOutcome.SAVED
        mock_set.assert_called_once_with(cfg_mod.KEYRING_SERVICE_NAME, "ai_api_key_qwen", "qwen_key_123")

    @patch.object(cfg_mod.keyring, "get_password", return_value="qwen_key_123")
    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={
            "llm_provider_credentials": {
                "qwen": {
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "models": ["qwen-plus"],
                }
            }
        },
    )
    def test_get_provider_credential(self, mock_load, mock_kr):
        result = cfg_mod.ConfigHandler.get_provider_credential("qwen", fallback_to_global=True)
        assert result["api_key"] == "qwen_key_123"
        assert result["base_url"] == "https://dashscope.aliyuncs.com/compatible-mode/v1"
        assert "qwen-plus" in result["models"]

    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    @patch.object(cfg_mod.ConfigHandler, "_try_decrypt", return_value="")
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_fallback_to_global_api_key(self, mock_load, mock_decrypt, mock_kr):
        with patch.object(
            cfg_mod.keyring,
            "get_password",
            side_effect=lambda svc, key: "global_key" if key == "ai_api_key" else None,
        ):
            result = cfg_mod.ConfigHandler.get_provider_credential("qwen", fallback_to_global=True)
            assert result["api_key"] == "global_key"

    @patch.object(cfg_mod.keyring, "get_password", return_value="qwen_key")
    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"llm_provider_credentials": {"qwen": {"models": ["qwen-plus"]}}},
    )
    def test_get_llm_config_for_provider(self, mock_load, mock_kr):
        result = cfg_mod.ConfigHandler.get_llm_config_for_provider("qwen")
        assert result["provider"] == "qwen"
        assert result["model"] == "qwen-plus"
        assert result["api_key"] == "qwen_key"

    @patch.object(cfg_mod.keyring, "set_password")
    def test_save_provider_credential_without_base_url_persists_models(self, mock_set, isolated_provider_config):
        result = cfg_mod.ConfigHandler.save_provider_credential(
            provider="qwen",
            api_key="qwen_key",
            base_url="",
            models=["qwen-plus"],
        )
        assert result.all_ok is True
        # D01-07：按字段在锁内局部合并——models 落 llm_custom_models；
        # 空 base_url 且原无该字段时不再写入无意义的空 provider 条目。
        config = cfg_mod.ConfigHandler.load_config()
        assert config.get("llm_custom_models", {}).get("qwen") == ["qwen-plus"]
        assert "qwen" not in config.get("llm_provider_credentials", {})

    @patch.object(cfg_mod.keyring, "set_password")
    def test_save_provider_credential_models_limit_50(self, mock_set, isolated_provider_config):
        result = cfg_mod.ConfigHandler.save_provider_credential(
            provider="qwen",
            api_key="qwen_key",
            base_url="https://api.qwen.com/v1",
            models=[f"model-{i}" for i in range(53)],
        )
        assert result.all_ok is True
        config = cfg_mod.ConfigHandler.load_config()
        models_list = config["llm_custom_models"]["qwen"]
        assert len(models_list) == 50
        assert models_list == [f"model-{i}" for i in range(3, 53)]


class TestMigrateCustomModelsCredentials:
    """测试 _migrate_custom_models_credentials 迁移旧格式到新格式"""

    def test_no_custom_models_returns_false(self):
        result = cfg_mod.ConfigHandler._migrate_custom_models_credentials({})
        assert result is False

    def test_empty_custom_models_returns_false(self):
        result = cfg_mod.ConfigHandler._migrate_custom_models_credentials({"llm_custom_models": {}})
        assert result is False

    def test_already_new_format_list_returns_false(self):
        config = {"llm_custom_models": {"deepseek": ["deepseek-v3", "deepseek-v4-flash"]}}
        result = cfg_mod.ConfigHandler._migrate_custom_models_credentials(config)
        assert result is False
        assert config["llm_custom_models"]["deepseek"] == [
            "deepseek-v3",
            "deepseek-v4-flash",
        ]

    @patch.object(cfg_mod.keyring, "set_password")
    def test_migrate_old_dict_format_with_api_key(self, mock_keyring):
        config = {
            "llm_custom_models": {
                "qwen": {
                    "api_key": "qwen_secret_key",
                    "base_url": "https://dashscope.aliyuncs.com/v1",
                    "models": ["qwen-plus", "qwen-turbo"],
                }
            }
        }
        result = cfg_mod.ConfigHandler._migrate_custom_models_credentials(config)
        assert result is True
        mock_keyring.assert_called_once_with(cfg_mod.KEYRING_SERVICE_NAME, "ai_api_key_qwen", "qwen_secret_key")
        assert config["llm_custom_models"]["qwen"] == ["qwen-plus", "qwen-turbo"]
        assert "qwen" in config["llm_provider_credentials"]
        assert config["llm_provider_credentials"]["qwen"]["base_url"] == "https://dashscope.aliyuncs.com/v1"

    @patch.object(cfg_mod.keyring, "set_password", side_effect=RuntimeError("keyring unavailable"))
    @patch.object(cfg_mod.SecurityManager, "encrypt_data", return_value="ENCRYPTED_KEY")
    def test_migrate_old_dict_format_keyring_fallback(self, mock_encrypt, mock_keyring):
        config = {
            "llm_custom_models": {
                "qwen": {
                    "api_key": "qwen_secret_key",
                    "models": ["qwen-plus"],
                }
            }
        }
        result = cfg_mod.ConfigHandler._migrate_custom_models_credentials(config)
        assert result is True
        mock_encrypt.assert_called_once_with("qwen_secret_key")
        assert config["llm_provider_credentials"]["qwen"]["api_key_encrypted"] == "ENCRYPTED_KEY"

    def test_migrate_old_dict_format_only_base_url(self):
        config = {
            "llm_custom_models": {
                "openai": {
                    "base_url": "https://api.openai.com/v1",
                    "models": ["gpt-4"],
                }
            }
        }
        result = cfg_mod.ConfigHandler._migrate_custom_models_credentials(config)
        assert result is True
        assert config["llm_custom_models"]["openai"] == ["gpt-4"]
        assert config["llm_provider_credentials"]["openai"]["base_url"] == "https://api.openai.com/v1"

    def test_migrate_old_dict_format_no_models(self):
        config = {
            "llm_custom_models": {
                "deepseek": {
                    "api_key": "ds_key",
                }
            }
        }
        with patch.object(cfg_mod.keyring, "set_password"):
            result = cfg_mod.ConfigHandler._migrate_custom_models_credentials(config)
        assert result is True
        assert "deepseek" not in config["llm_custom_models"]

    def test_migrate_models_from_credentials_to_custom_models(self):
        config = {
            "llm_custom_models": {"other": ["model1"]},
            "llm_provider_credentials": {
                "azure": {
                    "models": ["gpt-4-azure"],
                    "base_url": "https://azure.openai.com",
                }
            },
        }
        result = cfg_mod.ConfigHandler._migrate_custom_models_credentials(config)
        assert result is True
        assert config["llm_custom_models"]["azure"] == ["gpt-4-azure"]
        assert "models" not in config["llm_provider_credentials"]["azure"]

    def test_migrate_mixed_formats(self):
        config = {
            "llm_custom_models": {
                "deepseek": ["deepseek-v3"],
                "qwen": {
                    "api_key": "qwen_key",
                    "models": ["qwen-plus"],
                },
            }
        }
        with patch.object(cfg_mod.keyring, "set_password"):
            result = cfg_mod.ConfigHandler._migrate_custom_models_credentials(config)
            assert result is True
            assert config["llm_custom_models"]["deepseek"] == ["deepseek-v3"]
            assert config["llm_custom_models"]["qwen"] == ["qwen-plus"]


class TestValidateFailoverCredentials:
    """测试 validate_failover_credentials 校验 failover 配置完整性"""

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"llm_failover_models": []})
    def test_empty_failover_list_returns_empty(self, mock_load):
        result = cfg_mod.ConfigHandler.validate_failover_credentials()
        assert result == []

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"llm_failover_models": ["deepseek/deepseek-v3"]},
    )
    @patch.object(
        cfg_mod.ConfigHandler,
        "get_provider_credential",
        return_value={
            "api_key": "valid_key",
            "models": ["deepseek-v3"],
            "base_url": "",
        },
    )
    def test_valid_credentials_returns_empty(self, mock_cred, mock_load):
        result = cfg_mod.ConfigHandler.validate_failover_credentials()
        assert result == []

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"llm_failover_models": ["qwen/qwen-plus"]},
    )
    @patch.object(
        cfg_mod.ConfigHandler,
        "get_provider_credential",
        return_value={"api_key": None, "models": [], "base_url": ""},
    )
    def test_missing_api_key(self, mock_cred, mock_load):
        result = cfg_mod.ConfigHandler.validate_failover_credentials()
        assert "qwen" in result

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"llm_failover_models": ["qwen/qwen-plus"]},
    )
    @patch.object(
        cfg_mod.ConfigHandler,
        "get_provider_credential",
        return_value={"api_key": "valid_key", "models": ["qwen-turbo"], "base_url": ""},
    )
    def test_model_not_in_list(self, mock_cred, mock_load):
        result = cfg_mod.ConfigHandler.validate_failover_credentials()
        assert "qwen" in result

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"llm_failover_models": ["deepseek/v3", "qwen/qwen-plus", "openai/gpt-4"]},
    )
    def test_multiple_providers_dedup(self, mock_load):
        cred_calls = {
            "deepseek": {"api_key": "ds_key", "models": ["v3"], "base_url": ""},
            "qwen": {"api_key": None, "models": [], "base_url": ""},
            "openai": {"api_key": None, "models": [], "base_url": ""},
        }
        with patch.object(
            cfg_mod.ConfigHandler,
            "get_provider_credential",
            side_effect=lambda p, **kw: cred_calls[p],
        ):
            result = cfg_mod.ConfigHandler.validate_failover_credentials()
            assert "deepseek" not in result
            assert "qwen" in result
            assert "openai" in result


class TestLoadConfigWithValidation:
    """测试 load_config_with_validation 返回验证详情"""

    @patch.object(cfg_mod, "CONFIG_FILE", "/nonexistent/user_settings.json")
    def test_file_not_exist_returns_defaults(self):
        with patch.object(cfg_mod.os.path, "exists", return_value=False):
            result = cfg_mod.ConfigHandler.load_config_with_validation()
            assert result.is_valid is True
            assert result.used_defaults is True
            assert result.errors == []

    @patch.object(cfg_mod, "CONFIG_FILE", "/exists/user_settings.json")
    @patch.object(cfg_mod.os.path, "exists", return_value=True)
    @patch.object(cfg_mod, "open", create=True)
    def test_valid_config(self, mock_open, mock_exists):
        mock_file = MagicMock()
        mock_file.read.return_value = '{"llm_provider": "deepseek", "llm_model": "deepseek-v3"}'
        mock_open.return_value.__enter__.return_value = mock_file
        with patch.object(
            cfg_mod.json,
            "load",
            return_value={"llm_provider": "deepseek", "llm_model": "deepseek-v3"},
        ):
            result = cfg_mod.ConfigHandler.load_config_with_validation()
            assert result.is_valid is True
            assert result.used_defaults is False

    @patch.object(cfg_mod.os.path, "exists", return_value=True)
    def test_validation_error_sanitizes_sensitive_keys(self, mock_exists):
        from pydantic import ValidationError

        config_data = {"ts_token": "secret_token_value", "invalid_key": "value"}
        with patch.object(cfg_mod, "open", create=True) as mock_open:
            mock_open.return_value.__enter__.return_value.read.return_value = "{}"
            with patch.object(cfg_mod.json, "load", return_value=config_data):
                with patch.object(
                    cfg_mod.AppConfig,
                    "model_validate",
                    side_effect=ValidationError.from_exception_data(
                        "test",
                        [
                            {
                                "type": "extra_forbidden",
                                "loc": ("ts_token",),
                                "input": "secret_token_value",
                            }
                        ],
                    ),
                ):
                    result = cfg_mod.ConfigHandler.load_config_with_validation()
                    assert result.is_valid is False
                    assert result.used_defaults is True

    @patch.object(cfg_mod, "CONFIG_FILE", "/exists/user_settings.json")
    @patch.object(cfg_mod.os.path, "exists", return_value=True)
    def test_general_exception(self, mock_exists):
        with patch.object(cfg_mod.json, "load", side_effect=RuntimeError("read error")):
            result = cfg_mod.ConfigHandler.load_config_with_validation()
            assert result.is_valid is False
            assert result.config == {}


class TestAiPrompts:
    """测试 AI prompt 相关方法"""

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"ai_system_prompt": "custom prompt"},
    )
    def test_get_ai_system_prompt_custom(self, mock_load):
        result = cfg_mod.ConfigHandler.get_ai_system_prompt()
        assert result == "custom prompt"

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_get_ai_system_prompt_default(self, mock_load):
        result = cfg_mod.ConfigHandler.get_ai_system_prompt()
        assert result == cfg_mod.DEFAULT_AI_PROMPT

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_save_ai_system_prompt_valid(self, mock_save):
        import utils.prompt_guard as pg

        with patch.object(pg, "validate_prompt", return_value=(True, None)):
            with patch.object(pg, "sanitize_prompt", return_value="sanitized"):
                result = cfg_mod.ConfigHandler.save_ai_system_prompt("test prompt")
                assert result is True
                mock_save.assert_called_once_with({"ai_system_prompt": "sanitized"})

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_save_ai_system_prompt_invalid(self, mock_save):
        import utils.prompt_guard as pg

        with patch.object(pg, "validate_prompt", return_value=(False, "invalid")):
            result = cfg_mod.ConfigHandler.save_ai_system_prompt("bad prompt")
            assert result is False
            mock_save.assert_not_called()

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_save_ai_system_prompt_empty(self, mock_save):
        result = cfg_mod.ConfigHandler.save_ai_system_prompt("")
        assert result is True
        mock_save.assert_called_once_with({"ai_system_prompt": ""})

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"ai_strategy_prompt_oversold": "custom strategy prompt"},
    )
    def test_get_strategy_prompt(self, mock_load):
        result = cfg_mod.ConfigHandler.get_strategy_prompt("oversold")
        assert result == "custom strategy prompt"

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_get_strategy_prompt_none(self, mock_load):
        result = cfg_mod.ConfigHandler.get_strategy_prompt("unknown")
        assert result is None

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_strategy_prompt_valid(self, mock_save):
        import utils.prompt_guard as pg

        with patch.object(pg, "validate_prompt", return_value=(True, None)):
            with patch.object(pg, "sanitize_prompt", return_value="sanitized"):
                result = cfg_mod.ConfigHandler.set_strategy_prompt("oversold", "test prompt")
                assert result is True
                mock_save.assert_called_once_with({"ai_strategy_prompt_oversold": "sanitized"})

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_strategy_prompt_invalid(self, mock_save):
        import utils.prompt_guard as pg

        with patch.object(pg, "validate_prompt", return_value=(False, "invalid")):
            result = cfg_mod.ConfigHandler.set_strategy_prompt("oversold", "bad prompt")
            assert result is False

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"ai_news_prompt": "custom news prompt"},
    )
    def test_get_ai_news_prompt_custom(self, mock_load):
        result = cfg_mod.ConfigHandler.get_ai_news_prompt()
        assert result == "custom news prompt"

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_get_ai_news_prompt_default(self, mock_load):
        result = cfg_mod.ConfigHandler.get_ai_news_prompt()
        assert result == cfg_mod.DEFAULT_NEWS_PROMPT

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_ai_news_prompt(self, mock_save):
        result = cfg_mod.ConfigHandler.set_ai_news_prompt("new prompt")
        assert result is True


class TestSaveProviderCredentialEncrypt:
    """测试 save_provider_credential 加密 fallback 路径"""

    @patch.object(cfg_mod.keyring, "set_password", side_effect=RuntimeError("keyring unavailable"))
    @patch.object(cfg_mod.SecurityManager, "encrypt_data", return_value="ENCRYPTED_KEY")
    def test_keyring_fallback_to_encrypt(self, mock_encrypt, mock_keyring, isolated_provider_config):
        result = cfg_mod.ConfigHandler.save_provider_credential(
            provider="qwen",
            api_key="qwen_secret_key",
        )
        assert result.api_key is SaveOutcome.SAVED
        mock_encrypt.assert_called_once_with("qwen_secret_key")
        config = cfg_mod.ConfigHandler.load_config()
        assert config["llm_provider_credentials"]["qwen"]["api_key_encrypted"] == "ENCRYPTED_KEY"

    @patch.object(cfg_mod.keyring, "set_password", side_effect=RuntimeError("keyring unavailable"))
    @patch.object(
        cfg_mod.SecurityManager,
        "encrypt_data",
        side_effect=RuntimeError("encrypt failed"),
    )
    def test_encrypt_failure_returns_false(self, mock_encrypt, mock_keyring, isolated_provider_config):
        result = cfg_mod.ConfigHandler.save_provider_credential(
            provider="qwen",
            api_key="qwen_secret_key",
        )
        assert result.api_key is SaveOutcome.FAILED

    @patch.object(cfg_mod.keyring, "set_password")
    def test_with_models_limits_to_50(self, mock_keyring, isolated_provider_config):
        models = [f"model_{i}" for i in range(60)]
        result = cfg_mod.ConfigHandler.save_provider_credential(
            provider="qwen",
            models=models,
        )
        assert result.all_ok is True
        config = cfg_mod.ConfigHandler.load_config()
        assert len(config["llm_custom_models"]["qwen"]) == 50


class TestGetProviderCredentialFallback:
    """测试 get_provider_credential keyring fallback 路径"""

    @patch.object(
        cfg_mod.keyring,
        "get_password",
        side_effect=lambda s, k: "provider_key" if k == "ai_api_key_qwen" else None,
    )
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_from_provider_keyring(self, mock_load, mock_kr):
        result = cfg_mod.ConfigHandler.get_provider_credential("qwen", fallback_to_global=True)
        assert result["api_key"] == "provider_key"

    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"llm_provider_credentials": {"qwen": {"api_key_encrypted": "ENC_KEY"}}},
    )
    @patch.object(cfg_mod.SecurityManager, "decrypt_data", return_value="decrypted_key")
    def test_from_encrypted_config(self, mock_decrypt, mock_load, mock_kr):
        result = cfg_mod.ConfigHandler.get_provider_credential("qwen", fallback_to_global=True)
        assert result["api_key"] == "decrypted_key"

    @patch.object(
        cfg_mod.keyring,
        "get_password",
        side_effect=lambda s, k: "global_key" if k == "ai_api_key" else None,
    )
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_fallback_to_global_keyring(self, mock_load, mock_kr):
        result = cfg_mod.ConfigHandler.get_provider_credential("unknown_provider", fallback_to_global=True)
        assert result["api_key"] == "global_key"

    @patch.object(cfg_mod.keyring, "get_password", return_value=None)
    @patch.object(cfg_mod.SecurityManager, "decrypt_data", return_value="decrypted_from_config")
    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"ai_api_key": "ENCRYPTED_GLOBAL"},
    )
    def test_fallback_to_global_encrypted(self, mock_load, mock_decrypt, mock_kr):
        result = cfg_mod.ConfigHandler.get_provider_credential("unknown_provider", fallback_to_global=True)
        assert result["api_key"] == "decrypted_from_config"


class TestSimpleGetterSetters:
    """测试简单 getter/setter 方法"""

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"log_level": "DEBUG"})
    def test_get_log_level(self, mock_load):
        assert cfg_mod.ConfigHandler.get_log_level() == "DEBUG"

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_log_level(self, mock_set):
        cfg_mod.ConfigHandler.set_log_level("info")
        mock_set.assert_called_once_with("log_level", "INFO")

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"log_format": "json"})
    def test_get_log_format(self, mock_load):
        assert cfg_mod.ConfigHandler.get_log_format() == "json"

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_log_format(self, mock_set):
        cfg_mod.ConfigHandler.set_log_format("TEXT")
        mock_set.assert_called_once_with("log_format", "text")

    @patch.object(cfg_mod.ConfigHandler, "get_typed", return_value=5)
    def test_get_init_history_years(self, mock_get):
        assert cfg_mod.ConfigHandler.get_init_history_years() == 5

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_init_history_years_clamped(self, mock_set):
        cfg_mod.ConfigHandler.set_init_history_years(10)
        mock_set.assert_called_once_with("init_history_years", 5)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_concept_schedule_enabled(self, mock_set):
        cfg_mod.ConfigHandler.set_concept_schedule_enabled(True)
        mock_set.assert_called_once_with("concept_schedule_enabled", True)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_concept_schedule_time(self, mock_set):
        cfg_mod.ConfigHandler.set_concept_schedule_time("12:00")
        mock_set.assert_called_once_with("concept_schedule_time", "12:00")

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_db_connection_pool_size(self, mock_set):
        cfg_mod.ConfigHandler.set_db_connection_pool_size(20)
        mock_set.assert_called_once_with("db_connection_pool_size", 20)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_db_max_overflow(self, mock_set):
        cfg_mod.ConfigHandler.set_db_max_overflow(10)
        mock_set.assert_called_once_with("db_max_overflow", 10)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_db_pool_timeout(self, mock_set):
        cfg_mod.ConfigHandler.set_db_pool_timeout(60)
        mock_set.assert_called_once_with("db_pool_timeout", 60)

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_sync_concurrency(self, mock_save):
        cfg_mod.ConfigHandler.set_sync_concurrency(5)
        mock_save.assert_called_once_with({"sync_max_concurrent_heavy": 5})

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_sync_batch_size(self, mock_save):
        cfg_mod.ConfigHandler.set_sync_batch_size(100)
        mock_save.assert_called_once_with({"sync_batch_size": 100})

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_sync_batch_size_clamps_low(self, mock_save):
        cfg_mod.ConfigHandler.set_sync_batch_size(1)
        mock_save.assert_called_once_with({"sync_batch_size": 5})

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_sync_batch_size_clamps_high(self, mock_save):
        cfg_mod.ConfigHandler.set_sync_batch_size(999)
        mock_save.assert_called_once_with({"sync_batch_size": 200})

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_max_batch_rows(self, mock_set):
        cfg_mod.ConfigHandler.set_max_batch_rows(50000)
        mock_set.assert_called_once_with("max_batch_rows", 50000)

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"locale": "en"})
    def test_get_locale(self, mock_load):
        assert cfg_mod.ConfigHandler.get_locale() == "en"

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_get_locale_default_returns_zh_CN(self, mock_load):
        """spec.md §3 不变量 4：空配置时 get_locale 默认返回 "zh_CN"。

        与 build_locale_configuration 期望的 "lang_COUNTRY" 格式一致，
        避免启动时走 ValueError 回退路径（无声回退不优雅）。
        """
        assert cfg_mod.ConfigHandler.get_locale() == "zh_CN"

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_locale(self, mock_set):
        cfg_mod.ConfigHandler.set_locale("zh")
        mock_set.assert_called_once_with("locale", "zh")

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"theme_name": "light"})
    def test_get_theme_name(self, mock_load):
        assert cfg_mod.ConfigHandler.get_theme_name() == "light"

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_theme_name(self, mock_set):
        cfg_mod.ConfigHandler.set_theme_name("dark")
        mock_set.assert_called_once_with("theme_name", "dark")

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_max_io_workers(self, mock_set):
        cfg_mod.ConfigHandler.set_max_io_workers(8)
        mock_set.assert_called_once_with("max_io_workers", 8)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_max_cpu_workers(self, mock_set):
        cfg_mod.ConfigHandler.set_max_cpu_workers(4)
        mock_set.assert_called_once_with("max_cpu_workers", 4)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_max_concurrent_tasks(self, mock_set):
        cfg_mod.ConfigHandler.set_max_concurrent_tasks(10)
        mock_set.assert_called_once_with("max_concurrent_tasks", 10)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_sync_request_delay_heavy(self, mock_set):
        cfg_mod.ConfigHandler.set_sync_request_delay(0.5, is_heavy=True)
        mock_set.assert_called_once_with("sync_request_delay_heavy", 0.5)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_sync_request_delay_light(self, mock_set):
        cfg_mod.ConfigHandler.set_sync_request_delay(0.1, is_heavy=False)
        mock_set.assert_called_once_with("sync_request_delay_light", 0.1)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_news_poll_interval(self, mock_set):
        cfg_mod.ConfigHandler.set_news_poll_interval(30)
        mock_set.assert_called_once_with("news_poll_interval", 30)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_market_data_poll_interval(self, mock_set):
        cfg_mod.ConfigHandler.set_market_data_poll_interval(15)
        mock_set.assert_called_once_with("market_data_poll_interval", 15)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_ai_max_candidates(self, mock_set):
        cfg_mod.ConfigHandler.set_ai_max_candidates(50)
        mock_set.assert_called_once_with("ai_max_candidates", 50)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_ai_max_concurrent_analysis(self, mock_set):
        cfg_mod.ConfigHandler.set_ai_max_concurrent_analysis(10)
        mock_set.assert_called_once_with("ai_max_concurrent_analysis", 10)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_strategy_min_turnover(self, mock_set):
        cfg_mod.ConfigHandler.set_strategy_min_turnover(5.0)
        mock_set.assert_called_once_with("strategy_min_turnover", 5.0)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_tushare_timeout(self, mock_set):
        cfg_mod.ConfigHandler.set_tushare_timeout(60)
        mock_set.assert_called_once_with("tushare_timeout", 60)


class TestGetFailoverConfig:
    """测试 get_failover_config 获取 failover 配置"""

    @patch.object(
        cfg_mod.ConfigHandler,
        "get_llm_config",
        return_value={
            "provider": "deepseek",
            "model": "deepseek-v3",
            "api_key": "key",
            "base_url": "",
            "api_version": "",
            "azure_resource_name": "",
            "azure_deployment_name": "",
            "custom_models": {},
        },
    )
    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"llm_failover_models": ["qwen/qwen-plus", "openai/gpt-4"]},
    )
    def test_with_fallbacks(self, mock_load, mock_llm):
        result = cfg_mod.ConfigHandler.get_failover_config()
        assert result["primary"] == "deepseek/deepseek-v3"
        assert result["fallbacks"] == ["qwen/qwen-plus", "openai/gpt-4"]

    @patch.object(
        cfg_mod.ConfigHandler,
        "get_llm_config",
        return_value={
            "provider": "deepseek",
            "model": "deepseek-v3",
            "api_key": "key",
            "base_url": "",
            "api_version": "",
            "azure_resource_name": "",
            "azure_deployment_name": "",
            "custom_models": {},
        },
    )
    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"llm_failover_models": "not_a_list"},
    )
    def test_invalid_fallbacks_returns_empty(self, mock_load, mock_llm):
        result = cfg_mod.ConfigHandler.get_failover_config()
        assert result["fallbacks"] == []

    @patch.object(
        cfg_mod.ConfigHandler,
        "get_llm_config",
        return_value={
            "provider": "",
            "model": "",
            "api_key": "key",
            "base_url": "",
            "api_version": "",
            "azure_resource_name": "",
            "azure_deployment_name": "",
            "custom_models": {},
        },
    )
    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_empty_provider(self, mock_load, mock_llm):
        result = cfg_mod.ConfigHandler.get_failover_config()
        assert result["primary"] == ""


class TestGetTypedExceptions:
    """测试 get_typed 异常路径"""

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"test_bool": "true"})
    def test_bool_from_string_true(self, mock_load):
        result = cfg_mod.ConfigHandler.get_typed("test_bool", bool, False)
        assert result is True

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"test_bool": "FALSE"})
    def test_bool_from_string_false(self, mock_load):
        result = cfg_mod.ConfigHandler.get_typed("test_bool", bool, True)
        assert result is False

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"test_int": "not_a_number"})
    def test_int_invalid_returns_default(self, mock_load):
        result = cfg_mod.ConfigHandler.get_typed("test_int", int, 42)
        assert result == 42


class TestSetTypedValidation:
    """测试 set_typed 验证路径"""

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_with_validator_pass(self, mock_save):
        result = cfg_mod.ConfigHandler.set_typed("test_key", "valid_value", validator=lambda x: len(x) > 3)
        assert result is True

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_with_validator_fail(self, mock_save):
        result = cfg_mod.ConfigHandler.set_typed("test_key", "x", validator=lambda x: len(x) > 3)
        assert result is False
        mock_save.assert_not_called()

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_sensitive_key_sanitized_in_log(self, mock_save):
        with patch.object(cfg_mod, "logger"):
            result = cfg_mod.ConfigHandler.set_typed("ts_token", "short", validator=lambda x: len(x) > 10)
            assert result is False


class TestSaveDbConfig:
    """测试 save_db_config 保存数据库配置"""

    @patch.object(cfg_mod.ConfigHandler, "save_db_password", return_value=SaveOutcome.SAVED)
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_save_full_config(self, mock_save, mock_pw):
        from data.persistence.db_config_service import DatabaseConfigService

        with patch.object(
            DatabaseConfigService,
            "build_url",
            return_value="postgresql+asyncpg://user:pass@host:5432/db",
        ):
            result = cfg_mod.ConfigHandler.save_db_config("localhost", 5432, "user", "password", "mydb")
        assert result is True

    @patch.object(cfg_mod.ConfigHandler, "save_db_password", return_value=SaveOutcome.SAVED)
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_save_without_password(self, mock_save, mock_pw):
        """D1-05: 空密码也必须调用 save_db_password 清理旧凭据（不得跳过）。"""
        from data.persistence.db_config_service import DatabaseConfigService

        with patch.object(
            DatabaseConfigService,
            "build_url",
            return_value="postgresql://user:@host:5432/db",
        ):
            result = cfg_mod.ConfigHandler.save_db_config("localhost", 5432, "user", "", "mydb")
        assert result is True
        mock_pw.assert_called_once_with("")

    @patch.object(cfg_mod.ConfigHandler, "save_db_password", return_value=SaveOutcome.SAVED)
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_syncs_config_db_url(self, mock_save, mock_pw):
        """save_db_config 必须保存 db 组件，get_db_url 从组件重建 URL"""
        from data.persistence.db_config_service import DatabaseConfigService

        built_url = "postgresql+asyncpg://admin:secret@dbhost:5433/testdb"
        with patch.object(DatabaseConfigService, "build_url", return_value=built_url):
            cfg_mod.ConfigHandler.save_db_config("dbhost", 5433, "admin", "secret", "testdb")
        # save_db_config() no longer mutates config.DB_URL; components are saved
        # and get_db_url() rebuilds the URL from them
        saved_data = mock_save.call_args[0][0]
        assert saved_data["db_host"] == "dbhost"
        assert saved_data["db_port"] == 5433
        assert saved_data["db_user"] == "admin"
        assert saved_data["db_name"] == "testdb"

    @patch.object(cfg_mod.ConfigHandler, "save_db_password", return_value=SaveOutcome.SAVED)
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_password_masked_in_saved_url(self, mock_save, mock_pw):
        """保存到 user_settings.json 的 db_url 中密码必须被掩码"""
        from data.persistence.db_config_service import DatabaseConfigService

        built_url = "postgresql+asyncpg://admin:secret@dbhost:5433/testdb"
        with patch.object(DatabaseConfigService, "build_url", return_value=built_url):
            cfg_mod.ConfigHandler.save_db_config("dbhost", 5433, "admin", "secret", "testdb")
        saved_data = mock_save.call_args[0][0]
        assert "secret" not in saved_data["db_url"]
        assert "****" in saved_data["db_url"]

    @patch.object(cfg_mod.ConfigHandler, "save_db_password", return_value=SaveOutcome.SAVED)
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_password_with_at_sign_masked_correctly(self, mock_save, mock_pw):
        """密码含 @ 时掩码正则仍能正确匹配"""
        from data.persistence.db_config_service import DatabaseConfigService

        built_url = "postgresql+asyncpg://admin:p%40ssword@dbhost:5432/db"
        with patch.object(DatabaseConfigService, "build_url", return_value=built_url):
            cfg_mod.ConfigHandler.save_db_config("dbhost", 5432, "admin", "p@ssword", "db")
        saved_data = mock_save.call_args[0][0]
        assert "p%40ssword" not in saved_data["db_url"]
        assert "****" in saved_data["db_url"]


class TestDescribeDbEnvOverride:
    """D1-05: UI 告警所需的「当前生效覆盖来源」判定（DATABASE_URL 优先）。"""

    def test_returns_none_without_env(self):
        from utils.config.db import describe_db_env_override

        env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "DB_PASSWORD")}
        with patch.dict(os.environ, env, clear=True):
            assert describe_db_env_override() is None

    def test_returns_database_url_first(self):
        from utils.config.db import describe_db_env_override

        with patch.dict(
            os.environ,
            {**os.environ, "DATABASE_URL": "postgresql://u:p@h/d", "DB_PASSWORD": "x"},
        ):
            assert describe_db_env_override() == "DATABASE_URL"

    def test_returns_db_password_when_only_password_set(self):
        from utils.config.db import describe_db_env_override

        env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
        env["DB_PASSWORD"] = "env-pw"
        with patch.dict(os.environ, env, clear=True):
            assert describe_db_env_override() == "DB_PASSWORD"


class TestGetLlmConfigForProviderWarning:
    """测试 get_llm_config_for_provider 无模型警告"""

    @patch.object(
        cfg_mod.ConfigHandler,
        "get_provider_credential",
        return_value={"api_key": "key", "base_url": "", "models": []},
    )
    def test_no_models_warning(self, mock_cred):
        with patch.object(cfg_mod, "logger") as mock_logger:
            result = cfg_mod.ConfigHandler.get_llm_config_for_provider("unknown")
            assert result["model"] == ""
            mock_logger.warning.assert_called_once()


class TestGetMaxConcurrentTasks:
    """测试 get_max_concurrent_tasks 默认值逻辑"""

    @patch.object(cfg_mod.ConfigHandler, "get_typed", return_value=0)
    @patch.object(cfg_mod.ConfigHandler, "get_max_cpu_workers", return_value=8)
    def test_fallback_to_cpu_workers(self, mock_cpu, mock_get):
        result = cfg_mod.ConfigHandler.get_max_concurrent_tasks()
        assert result == 8

    @patch.object(cfg_mod.ConfigHandler, "get_typed", return_value=0)
    @patch.object(cfg_mod.ConfigHandler, "get_max_cpu_workers", return_value=0)
    def test_fallback_to_default_5(self, mock_cpu, mock_get):
        result = cfg_mod.ConfigHandler.get_max_concurrent_tasks()
        assert result == 5

    @patch.object(cfg_mod.ConfigHandler, "get_typed", return_value=10)
    def test_configured_value(self, mock_get):
        result = cfg_mod.ConfigHandler.get_max_concurrent_tasks()
        assert result == 10


class TestTusharePointTier:
    """测试 get_tushare_point_tier / set_tushare_point_tier"""

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={"tushare_point_tier": "points_5000"})
    def test_get_tushare_point_tier_points_5000(self, mock_load):
        result = cfg_mod.ConfigHandler.get_tushare_point_tier()
        assert result == "points_5000"

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_get_tushare_point_tier_default(self, mock_load):
        result = cfg_mod.ConfigHandler.get_tushare_point_tier()
        assert result == "points_5000"

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_tushare_point_tier(self, mock_set):
        result = cfg_mod.ConfigHandler.set_tushare_point_tier("points_5000")
        assert result is True
        mock_set.assert_called_once_with("tushare_point_tier", "points_5000")

    def test_point_tier_roundtrip(self):
        with patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True):
            cfg_mod.ConfigHandler._config_cache = {"tushare_point_tier": "points_5000"}
            result = cfg_mod.ConfigHandler.get_tushare_point_tier()
            assert result == "points_5000"
            cfg_mod.ConfigHandler._clear_cache()

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_point_tier_default_when_unset(self, mock_load):
        result = cfg_mod.ConfigHandler.get_tushare_point_tier()
        assert result == "points_5000"

    def test_set_tushare_point_tier_rejects_invalid(self):
        with patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True) as mock_set:
            result = cfg_mod.ConfigHandler.set_tushare_point_tier("platinum")
            assert result is False
            mock_set.assert_not_called()


class TestConfigReviewFixes:
    """系统配置检视修复的回归测试（F1/F2/F3/F4/F7/F8/F9/F12/F13）。

    覆盖行为变更项：返回值检查、缓存污染防护、异常分支统一、日志记录。
    签名/死代码/冗余删除项（F5/F10/F11）不新增测试。
    """

    # === F1: save_db_config 检查返回值 ===

    @patch.object(cfg_mod.ConfigHandler, "save_db_password", return_value=SaveOutcome.SAVED)
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=False)
    def test_save_db_config_returns_false_when_save_config_fails(self, mock_save, mock_pw):
        """F1: save_config 失败时 save_db_config 返回 False"""
        result = cfg_mod.ConfigHandler.save_db_config(
            host="localhost", port=5432, user="postgres", password="secret", database="astock"
        )
        assert result is False

    @patch.object(cfg_mod.ConfigHandler, "save_db_password", return_value=SaveOutcome.FAILED)
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_save_db_config_returns_false_when_save_db_password_fails(self, mock_save, mock_pwd):
        """F1: save_db_password 失败时 save_db_config 返回 False"""
        result = cfg_mod.ConfigHandler.save_db_config(
            host="localhost", port=5432, user="postgres", password="secret", database="astock"
        )
        assert result is False

    @patch.object(cfg_mod.ConfigHandler, "save_db_password", return_value=SaveOutcome.FAILED)
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_password_failure_does_not_persist_host_fields(self, mock_save, mock_pwd):
        """D1-05: 凭据保存失败时不得先写主机字段（避免「新库地址 + 旧密码」的部分状态）。"""
        result = cfg_mod.ConfigHandler.save_db_config(
            host="newhost", port=5432, user="postgres", password="secret", database="newdb"
        )
        assert result is False
        mock_save.assert_not_called()

    @patch.object(cfg_mod.ConfigHandler, "save_db_password", return_value=SaveOutcome.OVERRIDDEN_BY_ENV)
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_env_override_persists_host_fields_and_returns_true(self, mock_save, mock_pwd):
        """D1-05: 密码由环境变量提供时主机字段仍持久化；UI 负责警示生效来源。"""
        result = cfg_mod.ConfigHandler.save_db_config(
            host="localhost", port=5432, user="postgres", password="ignored", database="astock"
        )
        assert result is True
        mock_save.assert_called_once()

    @patch.object(cfg_mod.ConfigHandler, "save_db_password", return_value=SaveOutcome.SAVED)
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_save_db_config_returns_true_when_all_succeed(self, mock_save, mock_pwd):
        """F1: 全部成功时 save_db_config 返回 True"""
        result = cfg_mod.ConfigHandler.save_db_config(
            host="localhost", port=5432, user="postgres", password="secret", database="astock"
        )
        assert result is True

    @patch.object(cfg_mod.ConfigHandler, "save_db_password", return_value=SaveOutcome.SAVED)
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_save_db_config_no_password_returns_true(self, mock_save, mock_pw):
        """D1-05: 无密码时仍走 save_db_password（清除旧凭据），全部成功返回 True。"""
        result = cfg_mod.ConfigHandler.save_db_config(
            host="localhost", port=5432, user="postgres", password="", database="astock"
        )
        assert result is True
        mock_pw.assert_called_once_with("")

    # === F2: save_db_password 传播 save_config 返回值 ===

    @patch.object(cfg_mod.keyring, "set_password")
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=False)
    def test_save_db_password_returns_save_config_result_on_success_path(self, mock_save, mock_kr):
        """F2: keyring 成功后，save_db_password 返回 save_config 的实际返回值（False）"""
        result = cfg_mod.ConfigHandler.save_db_password("my_password")
        assert result is SaveOutcome.FAILED

    @patch.object(cfg_mod.SecurityManager, "encrypt_data", return_value="encrypted")
    @patch.object(cfg_mod.keyring, "delete_password")
    @patch.object(cfg_mod.keyring, "set_password", side_effect=RuntimeError("keyring unavailable"))
    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=False)
    def test_save_db_password_returns_save_config_result_on_encrypt_fallback(
        self, mock_save, mock_set, mock_del, mock_enc
    ):
        """F2: 加密 fallback 路径，save_db_password 返回 save_config 的实际返回值（False）"""
        result = cfg_mod.ConfigHandler.save_db_password("my_password")
        assert result is SaveOutcome.FAILED

    # === F3: save_provider_credential 不污染 _config_cache ===

    def test_save_provider_credential_does_not_pollute_cache_on_storage_failure(self):
        """F3/D01-07: 存储失败时 _config_cache 中的 provider 数据不被污染"""
        original_credentials = {"existing_provider": {"base_url": "https://original.example.com"}}
        cfg_mod.ConfigHandler._config_cache = {
            "llm_provider_credentials": original_credentials,
            "llm_custom_models": {"existing_provider": ["model-a"]},
        }
        try:
            with (
                patch(
                    "utils.config.storage.update_config_key_outcome",
                    return_value=ConfigMutationOutcome.FAILED,
                ),
                patch.object(cfg_mod.keyring, "set_password"),
            ):
                cfg_mod.ConfigHandler.save_provider_credential(
                    provider="new_provider",
                    api_key="new-key",
                    base_url="https://new.example.com",
                    models=["model-b"],
                )
                # 验证 _config_cache 未被污染
                cached = cfg_mod.ConfigHandler._config_cache
                assert "new_provider" not in cached["llm_provider_credentials"]
                assert "new_provider" not in cached["llm_custom_models"]
                # 原有数据保持不变
                assert "existing_provider" in cached["llm_provider_credentials"]
        finally:
            cfg_mod.ConfigHandler._clear_cache()

    def test_save_provider_credential_returns_false_when_storage_fails(self):
        """N1/D01-07: 存储失败必须传播为 FAILED，不能无条件返回成功。

        keyring 已写入但旧密文清除失败时 api_key 亦报 FAILED——否则 keyring 后续
        故障会回落到过期密文（D01-07 根因）。
        """
        try:
            with (
                patch(
                    "utils.config.storage.update_config_key_outcome",
                    return_value=ConfigMutationOutcome.FAILED,
                ),
                patch.object(cfg_mod.keyring, "set_password"),
            ):
                result = cfg_mod.ConfigHandler.save_provider_credential(
                    provider="new_provider",
                    api_key="new-key",
                    base_url="https://new.example.com",
                    models=["model-b"],
                )
                assert result.api_key is SaveOutcome.FAILED
                assert result.base_url is SaveOutcome.FAILED
                assert result.models is SaveOutcome.FAILED
                assert result.all_ok is False
        finally:
            cfg_mod.ConfigHandler._clear_cache()

    def test_save_provider_credential_returns_true_when_storage_committed(self):
        """N1/D01-07: 存储提交成功（含 NOT_APPLIED 幂等）时返回全字段 SAVED。"""
        try:
            with (
                patch(
                    "utils.config.storage.update_config_key_outcome",
                    return_value=ConfigMutationOutcome.COMMITTED,
                ),
                patch.object(cfg_mod.keyring, "set_password"),
            ):
                result = cfg_mod.ConfigHandler.save_provider_credential(
                    provider="new_provider",
                    api_key="new-key",
                    base_url="https://new.example.com",
                    models=["model-b"],
                )
                assert result.all_ok is True
        finally:
            cfg_mod.ConfigHandler._clear_cache()

    # === F4: save_llm_config 加密 fallback 检查返回值 ===

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=False)
    @patch.object(cfg_mod.SecurityManager, "encrypt_data", return_value="encrypted")
    @patch.object(cfg_mod.keyring, "delete_password")
    @patch.object(cfg_mod.keyring, "set_password", side_effect=RuntimeError("keyring unavailable"))
    def test_save_llm_config_returns_false_when_encrypted_save_fails(self, mock_set, mock_del, mock_enc, mock_save):
        """F4/D01-10: 加密降级路径的单次原子提交失败时返回 False（全部字段均未提交）。"""
        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="deepseek",
            model="deepseek-v4-flash",
            base_url="https://api.deepseek.com",
            api_key="test-key",
        )
        assert result is False

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    @patch.object(cfg_mod.keyring, "delete_password")
    def test_save_llm_config_empty_api_key_clears_keyring_and_returns_true(self, mock_del, mock_save):
        """P3-Config-SaveLLM-Empty-Path-Untested: save_llm_config 清空 api_key (api_key="") 并且带 custom_models 时返回 True 并删除 keyring 密码"""
        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="openai",
            model="gpt-4o",
            base_url="https://api.openai.com",
            api_key="",
            custom_models=["custom-model-1"],
        )
        assert result is True
        mock_del.assert_called_once_with(cfg_mod.KEYRING_SERVICE_NAME, "ai_api_key")
        save_args_list = [call[0][0] for call in mock_save.call_args_list]
        assert any(args.get("llm_custom_models") == ["custom-model-1"] for args in save_args_list)
        assert any(args.get("ai_api_key") == "" for args in save_args_list)


class TestSaveLlmConfigCredentialFirstAtomicity:
    """D01-10：密钥写/删先落位，非敏感字段以**单次** save_config 原子提交。

    半提交窗口显式覆盖：密钥未落位成功（加密失败 / 清除失败）时不得落盘
    provider/model/base_url，否则运行期会用旧密钥打新 endpoint。
    """

    @staticmethod
    def _spy_save(monkeypatch) -> list[dict]:
        """记录每次 save_config 的 payload（透传真实实现）。"""
        calls: list[dict] = []
        real_save = cfg_mod.ConfigHandler.save_config

        def _spy(payload):
            calls.append(dict(payload))
            return real_save(payload)

        monkeypatch.setattr(cfg_mod.ConfigHandler, "save_config", staticmethod(_spy))
        return calls

    def test_keyring_success_commits_once_with_ciphertext_clear(self, isolated_provider_config, monkeypatch):
        """keyring 写入成功 → 单次提交同时落非敏感字段并清空磁盘残留密文。"""
        monkeypatch.delenv(cfg_mod.ENV_FALLBACK_MAP["ai_api_key"], raising=False)
        monkeypatch.setattr(cfg_mod.keyring, "set_password", MagicMock())
        calls = self._spy_save(monkeypatch)

        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="deepseek",
            model="deepseek-v4-flash",
            base_url="https://api.deepseek.com",
            api_key="new-key",
        )

        assert result is True
        assert len(calls) == 1
        assert calls[0]["llm_provider"] == "deepseek"
        assert calls[0]["ai_api_key"] == ""

    def test_aes_fallback_commits_once_with_ciphertext(self, isolated_provider_config, monkeypatch):
        """keyring 不可用降级 AES → 密文与非敏感字段在同一次提交中落盘。"""
        monkeypatch.delenv(cfg_mod.ENV_FALLBACK_MAP["ai_api_key"], raising=False)
        monkeypatch.setattr(cfg_mod.keyring, "set_password", MagicMock(side_effect=RuntimeError("no backend")))
        monkeypatch.setattr(cfg_mod.keyring, "delete_password", MagicMock())
        monkeypatch.setattr(cfg_mod.SecurityManager, "encrypt_data", lambda value: "ENC_KEY")
        calls = self._spy_save(monkeypatch)

        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="openai",
            model="gpt-x",
            base_url="https://api.openai.com",
            api_key="new-key",
        )

        assert result is True
        assert len(calls) == 1
        assert calls[0]["llm_provider"] == "openai"
        assert calls[0]["ai_api_key"] == "ENC_KEY"
        assert cfg_mod.ConfigHandler.load_config()["ai_api_key"] == "ENC_KEY"

    def test_encrypt_failure_aborts_before_any_commit(self, isolated_provider_config, monkeypatch):
        """加密失败（SecurityError）→ 返回 False 且 provider/model/base_url 一概不落盘。"""
        monkeypatch.delenv(cfg_mod.ENV_FALLBACK_MAP["ai_api_key"], raising=False)
        cfg_mod.ConfigHandler.save_config({"llm_provider": "qwen"})
        monkeypatch.setattr(cfg_mod.keyring, "set_password", MagicMock(side_effect=RuntimeError("no backend")))
        monkeypatch.setattr(cfg_mod.keyring, "delete_password", MagicMock())
        monkeypatch.setattr(
            cfg_mod.SecurityManager, "encrypt_data", MagicMock(side_effect=cfg_mod.SecurityError("no key"))
        )
        calls = self._spy_save(monkeypatch)

        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="openai",
            model="gpt-x",
            base_url="https://api.openai.com",
            api_key="new-key",
        )

        assert result is False
        assert calls == []
        assert cfg_mod.ConfigHandler.load_config()["llm_provider"] == "qwen"

    @patch("utils.config.secrets.is_keyring_available", return_value=True)
    def test_clear_failure_aborts_before_any_commit(self, mock_probe, isolated_provider_config, monkeypatch):
        """清除密钥失败 → 返回 False 且 provider/model/base_url 一概不落盘。"""
        monkeypatch.delenv(cfg_mod.ENV_FALLBACK_MAP["ai_api_key"], raising=False)
        cfg_mod.ConfigHandler.save_config({"llm_provider": "qwen"})
        monkeypatch.setattr(cfg_mod.keyring, "delete_password", MagicMock(side_effect=RuntimeError("locked")))
        calls = self._spy_save(monkeypatch)

        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="openai",
            model="gpt-x",
            base_url="https://api.openai.com",
            api_key="",
        )

        assert result is False
        assert calls == []
        assert cfg_mod.ConfigHandler.load_config()["llm_provider"] == "qwen"

    def test_preserve_key_skips_keyring_and_commits_once(self, isolated_provider_config, monkeypatch):
        """api_key=None → 保持现值：不触碰 keyring，单次提交仅含非敏感字段。"""
        monkeypatch.delenv(cfg_mod.ENV_FALLBACK_MAP["ai_api_key"], raising=False)
        set_password = MagicMock()
        delete_password = MagicMock()
        monkeypatch.setattr(cfg_mod.keyring, "set_password", set_password)
        monkeypatch.setattr(cfg_mod.keyring, "delete_password", delete_password)
        calls = self._spy_save(monkeypatch)

        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="deepseek",
            model="deepseek-v4-pro",
            base_url="https://api.deepseek.com",
            api_key=None,
        )

        assert result is True
        assert len(calls) == 1
        assert "ai_api_key" not in calls[0]
        set_password.assert_not_called()
        delete_password.assert_not_called()

    # === F7: load_config IO 错误返回默认配置 ===

    def test_load_config_returns_defaults_on_io_error(self):
        """F7: 配置文件 IO 异常时返回默认配置而非空 dict"""
        cfg_mod.ConfigHandler._clear_cache()
        with (
            patch("os.path.exists", return_value=True),
            patch("builtins.open", side_effect=OSError("disk error")),
            patch.object(cfg_mod, "logger") as mock_logger,
        ):
            result = cfg_mod.ConfigHandler.load_config()
            # 应返回默认配置（含 db_host 等字段），而非空 dict
            assert "db_host" in result
            assert "llm_provider" in result
            # 应记录 warning 日志
            warning_calls = [c for c in mock_logger.warning.call_args_list if "Failed to load" in c[0][0]]
            assert len(warning_calls) >= 1
        cfg_mod.ConfigHandler._clear_cache()

    # === F8: is_embedded_mode 加日志 ===

    @patch.dict(cfg_mod.os.environ, {"QTRADING_DATABASE_MODE": "embedded"}, clear=False)
    @patch.object(cfg_mod.ConfigHandler, "load_config", side_effect=RuntimeError("unexpected"))
    def test_is_embedded_mode_logs_warning_on_load_failure(self, mock_load):
        """F8: load_config 失败时 is_embedded_mode 记录 warning 并返回 True（保持默认 embedded 模式）。

        UIR-F15-001：判定已收敛到 resolve_database_mode 单一入口，warning 由该入口记录。
        """
        with patch.object(cfg_mod, "logger") as mock_logger:
            result = cfg_mod.ConfigHandler.is_embedded_mode()
            # 与 QTRADING_DATABASE_MODE 默认 "embedded" 保持一致：
            # load_config 失败时返回 True，避免误判为 external 模式导致行为不一致
            assert result is True
            warning_calls = [c for c in mock_logger.warning.call_args_list if "resolve_database_mode" in c[0][0]]
            assert len(warning_calls) >= 1

    # === F9/F10: ensure_defaults 配置文件损坏加日志且保留原件 ===

    def test_ensure_defaults_logs_and_preserves_corrupted_config(self, tmp_path):
        """F9/F10: 配置文件损坏时 ensure_defaults 记录日志且不重建（字节不变、不写盘）"""
        corrupted_file = tmp_path / "corrupted.json"
        corrupted_file.write_text("{ invalid json", encoding="utf-8")
        cfg_mod.ConfigHandler._clear_cache()
        with (
            patch.object(cfg_mod, "CONFIG_FILE", str(corrupted_file)),
            patch.object(cfg_mod, "logger") as mock_logger,
            patch.object(cfg_mod.ConfigHandler, "_save_json_atomically", return_value=True) as mock_save,
            patch.object(cfg_mod.ConfigHandler, "_migrate_custom_models_credentials", return_value=False),
        ):
            cfg_mod.ConfigHandler.ensure_defaults()
            error_calls = [c for c in mock_logger.error.call_args_list if "unreadable" in c[0][0]]
            assert len(error_calls) >= 1
            # F10: 损坏不写——不得从空 dict 重建默认覆盖现场
            mock_save.assert_not_called()
            assert corrupted_file.read_text(encoding="utf-8") == "{ invalid json"
            assert cfg_mod.ConfigHandler._config_cache is None
        cfg_mod.ConfigHandler._clear_cache()

    # === F12: set_local_ai_timeout 返回 save_config 结果 ===

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=False)
    def test_set_local_ai_timeout_returns_save_result(self, mock_save):
        """F12: set_local_ai_timeout 返回 save_config 的实际返回值"""
        result = cfg_mod.ConfigHandler.set_local_ai_timeout(120)
        assert result is False

    # === F13: get_max_io_workers 用 get_typed ===

    def test_get_max_io_workers_returns_zero_on_invalid_value(self):
        """F13: 非法值降级到 0（get_typed 行为）"""
        cfg_mod.ConfigHandler._config_cache = {"max_io_workers": "not_a_number"}
        try:
            with patch.object(cfg_mod.ConfigHandler, "get_typed", return_value=0) as mock_get_typed:
                cfg_mod.ConfigHandler.get_max_io_workers()
                # get_max_io_workers 内部会调用 get_typed("max_io_workers", int, 0)
                # 当 io_workers <= 0 时，fallback 到 min(cpu_count, db_capacity)
                # 这里 mock get_typed 返回 0，所以会走 fallback 路径
                mock_get_typed.assert_any_call("max_io_workers", int, 0)
        finally:
            cfg_mod.ConfigHandler._clear_cache()

    def test_set_tushare_point_tier_accepts_all_5_points_tiers(self):
        """验证 5 档 points_* 值均被白名单接受。"""
        for tier in [
            "points_120",
            "points_2000",
            "points_5000",
            "points_10000",
            "points_15000",
        ]:
            with patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True) as mock_set:
                result = cfg_mod.ConfigHandler.set_tushare_point_tier(tier)
                assert result is True
                mock_set.assert_called_once_with("tushare_point_tier", tier)


class TestSyncMaxConcurrentHeavyDynamicClamp:
    """测试 get/set_sync_max_concurrent_heavy 的动态 clamp 行为（按 tushare_point_tier）"""

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_sync_max_concurrent_heavy_clamps_high(self, mock_save):
        """传入 32 应 clamp 到 8（heavy 上限）。"""
        cfg_mod.ConfigHandler.set_sync_max_concurrent_heavy(32)
        mock_save.assert_called_once_with({"sync_max_concurrent_heavy": 8})

    @patch.object(
        cfg_mod.ConfigHandler,
        "get_tushare_point_tier",
        return_value="points_120",
    )
    @patch.object(cfg_mod.ConfigHandler, "get_typed", return_value=5)
    def test_get_sync_max_concurrent_heavy_dynamic_clamp_by_tier_120(self, mock_get_typed, mock_tier):
        """points_120 档位上限 1，传入 5 应 clamp 到 1。"""
        assert cfg_mod.ConfigHandler.get_sync_max_concurrent_heavy() == 1

    @patch.object(
        cfg_mod.ConfigHandler,
        "get_tushare_point_tier",
        return_value="points_2000",
    )
    @patch.object(cfg_mod.ConfigHandler, "get_typed", return_value=5)
    def test_get_sync_max_concurrent_heavy_dynamic_clamp_by_tier_2000(self, mock_get_typed, mock_tier):
        """points_2000 档位上限 3，传入 5 应 clamp 到 3。"""
        assert cfg_mod.ConfigHandler.get_sync_max_concurrent_heavy() == 3

    @patch.object(
        cfg_mod.ConfigHandler,
        "get_tushare_point_tier",
        return_value="points_5000",
    )
    @patch.object(cfg_mod.ConfigHandler, "get_typed", return_value=5)
    def test_get_sync_max_concurrent_heavy_dynamic_clamp_by_tier_5000(self, mock_get_typed, mock_tier):
        """points_5000+ 档位上限 8，传入 5 应保持 5。"""
        assert cfg_mod.ConfigHandler.get_sync_max_concurrent_heavy() == 5

    @patch.object(
        cfg_mod.ConfigHandler,
        "get_tushare_point_tier",
        return_value="points_10000",
    )
    @patch.object(cfg_mod.ConfigHandler, "get_typed", return_value=5)
    def test_get_sync_max_concurrent_heavy_dynamic_clamp_by_tier_10000(self, mock_get_typed, mock_tier):
        """points_10000 档位上限 8（与 points_5000 同），传入 5 应保持 5。"""
        assert cfg_mod.ConfigHandler.get_sync_max_concurrent_heavy() == 5

    @patch.object(
        cfg_mod.ConfigHandler,
        "get_tushare_point_tier",
        return_value="points_15000",
    )
    @patch.object(cfg_mod.ConfigHandler, "get_typed", return_value=32)
    def test_get_sync_max_concurrent_heavy_dynamic_clamp_high_tier_caps_at_8(self, mock_get_typed, mock_tier):
        """points_15000 档位上限 8，传入 32 应 clamp 到 8。"""
        assert cfg_mod.ConfigHandler.get_sync_max_concurrent_heavy() == 8


class TestSyncFullBatchSize:
    """测试 get/set_sync_full_batch_size 的 clamp 行为（Phase 2C）"""

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_sync_full_batch_size(self, mock_save):
        """正常值原样保存。"""
        cfg_mod.ConfigHandler.set_sync_full_batch_size(150)
        mock_save.assert_called_once_with({"sync_full_batch_size": 150})

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_sync_full_batch_size_clamps_low(self, mock_save):
        """低于下限 10 应 clamp 到 10。"""
        cfg_mod.ConfigHandler.set_sync_full_batch_size(1)
        mock_save.assert_called_once_with({"sync_full_batch_size": 10})

    @patch.object(cfg_mod.ConfigHandler, "save_config", return_value=True)
    def test_set_sync_full_batch_size_clamps_high(self, mock_save):
        """高于上限 500 应 clamp 到 500。"""
        cfg_mod.ConfigHandler.set_sync_full_batch_size(9999)
        mock_save.assert_called_once_with({"sync_full_batch_size": 500})


class TestSaveProviderCredentialClearSemantics:
    """测试 save_provider_credential 的清空语义 (Fix 7)

    api_key/base_url 参数语义：
    - None 表示不修改该字段
    - "" 表示清除该字段
    - 其他值表示更新该字段
    """

    @patch.object(cfg_mod.keyring, "delete_password")
    def test_empty_api_key_deletes_keyring(self, mock_del, isolated_provider_config):
        """空字符串 api_key 应删除 keyring 条目"""
        result = cfg_mod.ConfigHandler.save_provider_credential(
            provider="qwen",
            api_key="",
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        )
        assert result.all_ok is True
        mock_del.assert_called_once_with(cfg_mod.KEYRING_SERVICE_NAME, "ai_api_key_qwen")

    @patch.object(cfg_mod.keyring, "delete_password", side_effect=RuntimeError("keyring locked"))
    @patch("utils.config.secrets.is_keyring_available", return_value=True)
    def test_empty_api_key_keyring_delete_failure_returns_failed(self, mock_probe, mock_del, isolated_provider_config):
        """D01-10: keyring 可用但删除失败 → api_key 字段报 FAILED（旧密钥仍可被读到）。"""
        result = cfg_mod.ConfigHandler.save_provider_credential(provider="qwen", api_key="")
        assert result.api_key is SaveOutcome.FAILED
        assert result.all_ok is False

    @patch.object(cfg_mod.keyring, "delete_password", side_effect=RuntimeError("no backend"))
    @patch("utils.config.secrets.is_keyring_available", return_value=False)
    def test_empty_api_key_keyring_unavailable_treated_as_cleared(self, mock_probe, mock_del, isolated_provider_config):
        """keyring 后端整体不可用 → 条目本就不可读，视为已清除（SAVED）。"""
        result = cfg_mod.ConfigHandler.save_provider_credential(provider="qwen", api_key="")
        assert result.api_key is SaveOutcome.SAVED

    @patch.object(cfg_mod.keyring, "set_password")
    def test_empty_base_url_clears_config(self, mock_set, isolated_provider_config):
        """空字符串 base_url 应清除配置中的 base_url 字段"""
        cfg_mod.ConfigHandler.save_config({"llm_provider_credentials": {"qwen": {"base_url": "https://old.url"}}})
        result = cfg_mod.ConfigHandler.save_provider_credential(
            provider="qwen",
            api_key="test_key",
            base_url="",
        )
        assert result.all_ok is True
        config = cfg_mod.ConfigHandler.load_config()
        # AppConfig 落盘时会为凭据子域补默认空字段，故校验空值而非键不存在。
        assert config["llm_provider_credentials"]["qwen"].get("base_url") == ""

    @patch.object(cfg_mod.keyring, "set_password")
    def test_none_api_key_does_not_modify_keyring(self, mock_set, isolated_provider_config):
        """None api_key 不应修改 keyring"""
        result = cfg_mod.ConfigHandler.save_provider_credential(
            provider="qwen",
            api_key=None,
            base_url="https://api.qwen.com/v1",
        )
        assert result.all_ok is True
        mock_set.assert_not_called()

    @patch.object(cfg_mod.keyring, "set_password")
    def test_none_base_url_preserves_existing(self, mock_set, isolated_provider_config):
        """None base_url 应保留配置中的已有值"""
        cfg_mod.ConfigHandler.save_config({"llm_provider_credentials": {"qwen": {"base_url": "https://old.url"}}})
        result = cfg_mod.ConfigHandler.save_provider_credential(
            provider="qwen",
            api_key="test_key",
            base_url=None,
        )
        # base_url=None 表示不修改：磁盘已有值保持不变，结果字段为 None。
        assert result.base_url is None
        assert result.api_key is SaveOutcome.SAVED
        config = cfg_mod.ConfigHandler.load_config()
        assert config["llm_provider_credentials"]["qwen"]["base_url"] == "https://old.url"


class TestCredentialStorageSymmetry:
    """D01-07：凭据降级链对称（清旧密文/删旧 keyring）与并发局部合并回归。"""

    def test_keyring_success_clears_legacy_ciphertext(self, isolated_provider_config, monkeypatch):
        """① AES 旧密文 → keyring 新 key：磁盘密文清空，legacy key 可被安全清理。"""
        from utils.config.secrets import purge_legacy_key_if_safe

        cfg_mod.ConfigHandler.save_config({"ai_api_key": "OLD_CIPHERTEXT"})
        stored: dict[str, str] = {}

        def _set_password(service: str, item: str, value: str) -> None:
            stored[item] = value

        monkeypatch.setattr(cfg_mod.keyring, "set_password", _set_password)

        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="deepseek",
            model="deepseek-v4-flash",
            base_url="https://api.deepseek.com",
            api_key="new-key",
        )

        assert result is True
        assert stored["ai_api_key"] == "new-key"
        config = cfg_mod.ConfigHandler.load_config()
        assert config.get("ai_api_key") == ""

        with (
            patch.object(cfg_mod.SecurityManager, "has_legacy_key_files", return_value=True),
            patch.object(cfg_mod.SecurityManager, "purge_legacy_key_files", return_value=True) as purge,
        ):
            assert purge_legacy_key_if_safe() is True
        purge.assert_called_once_with()

    def test_provider_keyring_success_clears_legacy_ciphertext(self, isolated_provider_config, monkeypatch):
        """①（provider）：AES 旧密文 → keyring 存新 key：清除该 provider 的磁盘密文。"""
        cfg_mod.ConfigHandler.save_config(
            {
                "llm_provider_credentials": {
                    "qwen": {"base_url": "https://qwen.example", "api_key_encrypted": "OLD_CIPHERTEXT"}
                }
            }
        )
        monkeypatch.setattr(cfg_mod.keyring, "set_password", MagicMock())

        result = cfg_mod.ConfigHandler.save_provider_credential(provider="qwen", api_key="new-key")

        assert result.api_key is SaveOutcome.SAVED
        config = cfg_mod.ConfigHandler.load_config()
        cred = config["llm_provider_credentials"]["qwen"]
        # 持久化层会以默认空串归一化缺失字段，故断言密文已清空而非键不存在。
        assert not cred.get("api_key_encrypted")
        assert cred["base_url"] == "https://qwen.example"

    def test_aes_fallback_deletes_stale_provider_keyring(self, isolated_provider_config, monkeypatch):
        """② keyring 旧 key → 降级 AES 存新 key：先删除旧 keyring 条目再落密文。"""
        deleted: list[tuple[str, str]] = []
        monkeypatch.setattr(
            cfg_mod.keyring,
            "set_password",
            MagicMock(side_effect=RuntimeError("keyring unavailable")),
        )
        monkeypatch.setattr(
            cfg_mod.keyring,
            "delete_password",
            lambda service, item: deleted.append((service, item)),
        )
        monkeypatch.setattr(cfg_mod.SecurityManager, "encrypt_data", lambda value: "NEW_CIPHERTEXT")

        result = cfg_mod.ConfigHandler.save_provider_credential(provider="qwen", api_key="new-key")

        assert result.api_key is SaveOutcome.SAVED
        assert deleted == [(cfg_mod.KEYRING_SERVICE_NAME, "ai_api_key_qwen")]
        config = cfg_mod.ConfigHandler.load_config()
        assert config["llm_provider_credentials"]["qwen"]["api_key_encrypted"] == "NEW_CIPHERTEXT"

    def test_save_llm_config_aes_fallback_deletes_stale_keyring(self, isolated_provider_config, monkeypatch):
        """②（全局 key）：save_llm_config 降级 AES 前同样删除旧 keyring 条目。"""
        deleted: list[tuple[str, str]] = []
        monkeypatch.setattr(
            cfg_mod.keyring,
            "set_password",
            MagicMock(side_effect=RuntimeError("keyring unavailable")),
        )
        monkeypatch.setattr(
            cfg_mod.keyring,
            "delete_password",
            lambda service, item: deleted.append((service, item)),
        )
        monkeypatch.setattr(cfg_mod.SecurityManager, "encrypt_data", lambda value: "ENC_GLOBAL")

        result = cfg_mod.ConfigHandler.save_llm_config(
            provider="deepseek",
            model="deepseek-v4-flash",
            base_url="https://api.deepseek.com",
            api_key="new-key",
        )

        assert result is True
        assert (cfg_mod.KEYRING_SERVICE_NAME, "ai_api_key") in deleted
        config = cfg_mod.ConfigHandler.load_config()
        assert config["ai_api_key"] == "ENC_GLOBAL"

    def test_concurrent_provider_saves_do_not_overwrite(self, isolated_provider_config, monkeypatch):
        """③ 并发保存不同 provider：锁内按 provider 局部合并，互不覆盖。"""
        import threading

        monkeypatch.setattr(cfg_mod.keyring, "set_password", MagicMock())
        barrier = threading.Barrier(2)
        errors: list[Exception] = []

        def _save(provider: str, base_url: str, models: list[str]) -> None:
            try:
                barrier.wait(5)
                cfg_mod.ConfigHandler.save_provider_credential(
                    provider=provider,
                    base_url=base_url,
                    models=models,
                )
            except Exception as exc:  # 收集线程内异常供主线程断言
                errors.append(exc)

        threads = [
            threading.Thread(target=_save, args=("qwen", "https://qwen.example", ["qwen-max"])),
            threading.Thread(target=_save, args=("deepseek", "https://deepseek.example", ["deepseek-chat"])),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)

        assert errors == []
        config = cfg_mod.ConfigHandler.load_config()
        assert config["llm_provider_credentials"]["qwen"]["base_url"] == "https://qwen.example"
        assert config["llm_provider_credentials"]["deepseek"]["base_url"] == "https://deepseek.example"
        assert config["llm_custom_models"]["qwen"] == ["qwen-max"]
        assert config["llm_custom_models"]["deepseek"] == ["deepseek-chat"]

    def test_repeat_save_maps_not_applied_to_saved(self, isolated_provider_config, monkeypatch):
        """④ 幂等重复写：目标状态已满足（NOT_APPLIED）视为成功，不算存储失败。"""
        monkeypatch.setattr(cfg_mod.keyring, "set_password", MagicMock())

        first = cfg_mod.ConfigHandler.save_provider_credential(
            provider="qwen", base_url="https://qwen.example", models=["qwen-max"]
        )
        second = cfg_mod.ConfigHandler.save_provider_credential(
            provider="qwen", base_url="https://qwen.example", models=["qwen-max"]
        )

        assert first.all_ok is True
        assert second.all_ok is True


class TestConfigHandlerConceptSchedule:
    """概念同步调度配置方法（前身 ai_concept_schedule_* / doubao_schedule_*）"""

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_is_concept_schedule_enabled_default_false(self, mock_load):
        mock_load.return_value = {}
        assert ConfigHandler.is_concept_schedule_enabled() is False

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_is_concept_schedule_enabled_true(self, mock_load):
        mock_load.return_value = {"concept_schedule_enabled": True}
        assert ConfigHandler.is_concept_schedule_enabled() is True

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_get_concept_schedule_time_default_18(self, mock_load):
        """默认调度时间应为 "18:00"（Task 5.2 规范）"""
        mock_load.return_value = {}
        assert ConfigHandler.get_concept_schedule_time() == "18:00"

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_get_concept_schedule_time_custom(self, mock_load):
        mock_load.return_value = {"concept_schedule_time": "20:30"}
        assert ConfigHandler.get_concept_schedule_time() == "20:30"

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_concept_schedule_enabled_persists(self, mock_set):
        ConfigHandler.set_concept_schedule_enabled(True)
        mock_set.assert_called_once_with("concept_schedule_enabled", True)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_concept_schedule_time_persists(self, mock_set):
        ConfigHandler.set_concept_schedule_time("18:00")
        mock_set.assert_called_once_with("concept_schedule_time", "18:00")


class TestConfigHandlerOldDoubaoMethodsRemoved:
    """Task 5.2: 验证旧 doubao_* 方法已从 ConfigHandler 移除"""

    def test_old_doubao_methods_removed(self):
        for name in [
            "is_doubao_schedule_enabled",
            "set_doubao_schedule_enabled",
            "get_doubao_schedule_time",
            "set_doubao_schedule_time",
        ]:
            assert not hasattr(ConfigHandler, name), f"ConfigHandler.{name} 应已删除"


class TestConfigHandlerIsEmbeddedMode:
    """P3-7: ConfigHandler.is_embedded_mode() — embedded/external 模式单一入口点（R-B1）。

    判定条件：QTRADING_DATABASE_MODE == "embedded" AND AppConfig.embedded_pg_enabled == True
    默认 embedded（spec.md §3 不变量 1：QTRADING_DATABASE_MODE 默认值为 "embedded"）。
    """

    def test_embedded_mode_enabled_returns_true(self, monkeypatch):
        """QTRADING_DATABASE_MODE=embedded + embedded_pg_enabled=True → True"""
        monkeypatch.setenv("QTRADING_DATABASE_MODE", "embedded")
        with patch.object(
            cfg_mod.ConfigHandler,
            "load_config",
            return_value={"embedded_pg_enabled": True},
        ):
            assert ConfigHandler.is_embedded_mode() is True

    def test_external_mode_returns_false(self, monkeypatch):
        """QTRADING_DATABASE_MODE=external + embedded_pg_enabled=True → False"""
        monkeypatch.setenv("QTRADING_DATABASE_MODE", "external")
        with patch.object(
            cfg_mod.ConfigHandler,
            "load_config",
            return_value={"embedded_pg_enabled": True},
        ):
            assert ConfigHandler.is_embedded_mode() is False

    def test_embedded_env_but_config_disabled_returns_false(self, monkeypatch):
        """QTRADING_DATABASE_MODE=embedded + embedded_pg_enabled=False → False"""
        monkeypatch.setenv("QTRADING_DATABASE_MODE", "embedded")
        with patch.object(
            cfg_mod.ConfigHandler,
            "load_config",
            return_value={"embedded_pg_enabled": False},
        ):
            assert ConfigHandler.is_embedded_mode() is False

    def test_env_unset_defaults_embedded_returns_true(self, monkeypatch):
        """QTRADING_DATABASE_MODE 未设置（默认 embedded）+ embedded_pg_enabled=True → True

        spec.md §3 不变量 1: QTRADING_DATABASE_MODE 环境变量默认值为 "embedded"。
        spec.md §3 不变量 3: ConfigHandler.is_embedded_mode() 在无环境变量、
        无配置文件覆盖时返回 True（前提：embedded_pg_enabled=True，默认值见 §3 不变量 2）。
        """
        monkeypatch.delenv("QTRADING_DATABASE_MODE", raising=False)
        with patch.object(
            cfg_mod.ConfigHandler,
            "load_config",
            return_value={"embedded_pg_enabled": True},
        ):
            assert ConfigHandler.is_embedded_mode() is True

    def test_embedded_mode_case_insensitive(self, monkeypatch):
        """QTRADING_DATABASE_MODE=EMBEDDED（大写）+ embedded_pg_enabled=True → True"""
        monkeypatch.setenv("QTRADING_DATABASE_MODE", "EMBEDDED")
        with patch.object(
            cfg_mod.ConfigHandler,
            "load_config",
            return_value={"embedded_pg_enabled": True},
        ):
            assert ConfigHandler.is_embedded_mode() is True

    def test_embedded_env_config_missing_returns_true(self, monkeypatch):
        """QTRADING_DATABASE_MODE=embedded + load_config 返回 {}（配置缺失）→ True

        spec.md §3 不变量 2：embedded_pg_enabled 默认 True（AppConfig field default）。
        R-B1 单一判定函数契约：is_embedded_mode() 的 .get() default 与 AppConfig
        field default 保持一致，配置缺失时走默认 True 分支。
        """
        monkeypatch.setenv("QTRADING_DATABASE_MODE", "embedded")
        with patch.object(cfg_mod.ConfigHandler, "load_config", return_value={}):
            assert ConfigHandler.is_embedded_mode() is True

    def test_load_config_exception_returns_false(self, monkeypatch):
        """QTRADING_DATABASE_MODE=embedded + load_config 抛异常 → True（保持默认 embedded 模式）

        与 QTRADING_DATABASE_MODE 默认 "embedded" 保持一致：
        load_config 失败时返回 True，避免误判为 external 模式导致行为不一致。
        """
        monkeypatch.setenv("QTRADING_DATABASE_MODE", "embedded")
        with patch.object(
            cfg_mod.ConfigHandler,
            "load_config",
            side_effect=RuntimeError("config read error"),
        ):
            assert ConfigHandler.is_embedded_mode() is True

    def test_frozen_standard_variant_without_sidecar_returns_false(self, monkeypatch, tmp_path):
        """B01/MAJOR-1: sys.frozen=True、未显式设 QTRADING_DATABASE_MODE=embedded 且无 sidecar 二进制时，
        ConfigHandler.is_embedded_mode() 必须返回 False，确保 OnboardingWizard 渲染 ExternalPgForm。
        """
        import sys

        monkeypatch.delenv("QTRADING_DATABASE_MODE", raising=False)
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        meipass = tmp_path / "app" / "_internal"
        meipass.mkdir(parents=True)
        monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
        with patch.object(
            cfg_mod.ConfigHandler,
            "load_config",
            return_value={"embedded_pg_enabled": True, "embedded_pg_sidecar_path": ""},
        ):
            assert ConfigHandler.is_embedded_mode() is False

    def test_frozen_embedded_variant_missing_sidecar_but_maintenance_dir_exists_returns_true(
        self, monkeypatch, tmp_path
    ):
        """B01/MAJOR-2: sys.frozen=True、无 sidecar 二进制，但存在 {app}/resources/maintenance 目录时，
        说明是 embedded 变体丢失了 sidecar，is_embedded_mode() 仍返回 True（禁止静默降级）。
        """
        import sys

        monkeypatch.delenv("QTRADING_DATABASE_MODE", raising=False)
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        meipass = tmp_path / "app" / "_internal"
        meipass.mkdir(parents=True)
        (tmp_path / "app" / "resources" / "maintenance").mkdir(parents=True)
        monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
        with patch.object(
            cfg_mod.ConfigHandler,
            "load_config",
            return_value={"embedded_pg_enabled": True, "embedded_pg_sidecar_path": ""},
        ):
            assert ConfigHandler.is_embedded_mode() is True


class TestConfigHandlerStrategyPresets:
    """Task 4.1: 策略参数预设保存/载入/删除 (FR-UX-003)

    覆盖 Plans.md 要求:
    ① 保存→切策略→载入→参数还原单测 (跨策略隔离)
    ② 重名覆盖与删除单测

    D02-F06：保存/删除改为「文件锁 → RWLock」内的磁盘 read-modify-write，
    不得基于锁外旧缓存构造整份预设 dict 再整体覆盖。
    """

    @pytest.fixture()
    def preset_config(self, tmp_path):
        config_file = tmp_path / "user_settings.json"
        with (
            patch.object(cfg_mod, "CONFIG_FILE", str(config_file)),
            patch.object(cfg_mod.ConfigHandler, "_config_cache", None),
            # 声明外部覆盖：禁用 legacy 配置位置迁移（与 isolated_config 一致）。
            patch.dict(os.environ, {"ASTOCK_CONFIG_FILE": str(config_file)}),
        ):
            yield config_file

    @staticmethod
    def _write_presets(config_file, presets, strategy_key="value_strategy"):
        config_file.write_text(
            json.dumps({f"strategy_presets_{strategy_key}": presets}, ensure_ascii=False), encoding="utf-8"
        )

    @staticmethod
    def _read_presets(config_file, strategy_key="value_strategy"):
        raw = json.loads(config_file.read_text(encoding="utf-8"))
        return raw.get(f"strategy_presets_{strategy_key}")

    # --- get_strategy_presets ---

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"strategy_presets_value_strategy": {"保守型": {"pe": 15}}},
    )
    def test_get_presets_returns_dict(self, mock_load):
        """获取预设 → 返回 {name: params} dict"""
        presets = ConfigHandler.get_strategy_presets("value_strategy")
        assert presets == {"保守型": {"pe": 15}}

    @patch.object(cfg_mod.ConfigHandler, "load_config", return_value={})
    def test_get_presets_empty_config_returns_empty_dict(self, mock_load):
        """无预设时 → 返回空 dict"""
        presets = ConfigHandler.get_strategy_presets("value_strategy")
        assert presets == {}

    @patch.object(
        cfg_mod.ConfigHandler,
        "load_config",
        return_value={"strategy_presets_value_strategy": "not_a_dict"},
    )
    def test_get_presets_invalid_type_returns_empty_dict(self, mock_load):
        """预设字段类型非法 (非 dict) → 返回空 dict (防御性)"""
        presets = ConfigHandler.get_strategy_presets("value_strategy")
        assert presets == {}

    # --- save_strategy_preset：文件锁内磁盘 read-modify-write ---

    def test_save_preset_to_empty_config(self, preset_config):
        """保存预设到无预设的配置 → 落盘新预设。"""
        result = ConfigHandler.save_strategy_preset("value_strategy", "保守型", {"pe": 15})
        assert result is True
        assert self._read_presets(preset_config) == {"保守型": {"pe": 15}}

    def test_save_preset_appends_to_existing(self, preset_config):
        """已有预设时保存新预设 → 不同名合并，保留旧预设。"""
        self._write_presets(preset_config, {"existing": {"pe": 10}})
        result = ConfigHandler.save_strategy_preset("value_strategy", "激进型", {"pe": 5})
        assert result is True
        assert self._read_presets(preset_config) == {"existing": {"pe": 10}, "激进型": {"pe": 5}}

    def test_save_preset_resets_invalid_type(self, preset_config):
        """预设字段类型非法时保存 → 重置为空 dict 再写入新预设（既有语义）。"""
        self._write_presets(preset_config, "not_a_dict")
        result = ConfigHandler.save_strategy_preset("value_strategy", "new", {"pe": 10})
        assert result is True
        assert self._read_presets(preset_config) == {"new": {"pe": 10}}

    def test_save_preset_same_name_last_writer_wins(self, preset_config):
        """重名覆盖：明确最后写者，旧字段不残留。"""
        self._write_presets(preset_config, {"my": {"pe": 15, "roe": 10}})
        assert ConfigHandler.save_strategy_preset("value_strategy", "my", {"pe": 20}) is True
        assert self._read_presets(preset_config)["my"] == {"pe": 20}

    def test_save_preset_stale_cache_merges_disk_entries(self, preset_config):
        """D02-F06：锁外旧快照 + 他进程新增 → 不同名合并，不整体覆盖。

        进程 A 先缓存 {"old"}；进程 B 在磁盘新增 B（此处直接写盘模拟独立进程，
        不刷新 A 的缓存）；A 随后保存 A —— 三者在盘面共存。
        """
        self._write_presets(preset_config, {"old": {"pe": 1}})
        ConfigHandler.load_config()  # A 的旧快照（缓存命中）
        self._write_presets(preset_config, {"old": {"pe": 1}, "B": {"pe": 2}})  # B 的独立写入
        assert ConfigHandler.save_strategy_preset("value_strategy", "A", {"pe": 3}) is True
        assert self._read_presets(preset_config) == {
            "old": {"pe": 1},
            "B": {"pe": 2},
            "A": {"pe": 3},
        }

    def test_save_preset_write_failure_keeps_disk_and_cache(self, preset_config):
        """写失败 → 磁盘与本进程缓存均保持已提交值（不得半提交）。"""
        self._write_presets(preset_config, {"a": {"pe": 1}})
        committed = ConfigHandler.load_config()["strategy_presets_value_strategy"]
        with patch.object(cfg_mod.ConfigHandler, "_save_json_atomically", return_value=False):
            assert ConfigHandler.save_strategy_preset("value_strategy", "b", {"pe": 2}) is False
        assert self._read_presets(preset_config) == {"a": {"pe": 1}}
        assert ConfigHandler.load_config()["strategy_presets_value_strategy"] == committed

    def test_save_preset_aborts_on_corrupt_disk(self, preset_config):
        """磁盘 JSON 损坏 → fail-closed 拒写，保留损坏现场。"""
        preset_config.write_text("{corrupt", encoding="utf-8")
        before = preset_config.read_bytes()
        assert ConfigHandler.save_strategy_preset("value_strategy", "x", {"pe": 1}) is False
        assert preset_config.read_bytes() == before

    def test_save_preset_aborts_on_security_corrupted_disk(self, preset_config):
        """合法 JSON + 安全子域结构损坏 → 拒写，盘面不变。"""
        preset_config.write_text(
            json.dumps({"model_management": {"schema_version": 1, "config_revision": 2}}), encoding="utf-8"
        )
        before = preset_config.read_bytes()
        assert ConfigHandler.save_strategy_preset("value_strategy", "x", {"pe": 1}) is False
        assert preset_config.read_bytes() == before

    def test_save_preset_validation_failure_returns_false(self, preset_config):
        """合并结果 schema 校验失败 → 返回 False，盘面不变。"""
        preset_config.write_text(json.dumps({"log_level": "TRACE"}), encoding="utf-8")
        before = preset_config.read_bytes()
        assert ConfigHandler.save_strategy_preset("value_strategy", "x", {"pe": 1}) is False
        assert preset_config.read_bytes() == before

    def test_save_preset_lock_timeout_returns_false(self, preset_config):
        """文件锁等待超时 → 返回 False，零写。"""
        from utils.config.storage import ConfigFileLockTimeoutError

        with patch("utils.config.storage._config_file_lock", side_effect=ConfigFileLockTimeoutError("timeout")):
            assert ConfigHandler.save_strategy_preset("value_strategy", "x", {"pe": 1}) is False
        assert not preset_config.exists()

    def test_save_preset_unexpected_error_returns_false(self, preset_config):
        """锁内意外异常 → 返回 False，不半提交。"""
        with patch("utils.config.storage._read_disk_dict", side_effect=RuntimeError("boom")):
            assert ConfigHandler.save_strategy_preset("value_strategy", "x", {"pe": 1}) is False
        assert not preset_config.exists()

    def test_save_preset_without_file_uses_cache_base(self, preset_config):
        """文件缺失但缓存存在时沿用缓存基底（与 save_config 一致），不丢缓存键。"""
        cfg_mod.ConfigHandler._config_cache = {"log_level": "DEBUG"}
        assert ConfigHandler.save_strategy_preset("value_strategy", "x", {"pe": 1}) is True
        raw = json.loads(preset_config.read_text(encoding="utf-8"))
        assert raw["log_level"] == "DEBUG"
        assert raw["strategy_presets_value_strategy"] == {"x": {"pe": 1}}

    # --- delete_strategy_preset：锁内基于磁盘判定存在性 ---

    def test_delete_preset_exists_returns_deleted(self, preset_config):
        """删除存在的预设 → DELETED, 预设从盘面移除"""
        self._write_presets(preset_config, {"保守型": {"pe": 15}})
        assert ConfigHandler.delete_strategy_preset("value_strategy", "保守型") is PresetDeleteOutcome.DELETED
        assert self._read_presets(preset_config) == {}

    def test_delete_preset_not_exists_returns_not_found(self, preset_config):
        """删除不存在的预设 → NOT_FOUND（非写失败）, 不写盘"""
        self._write_presets(preset_config, {"保守型": {"pe": 15}})
        with patch.object(cfg_mod.ConfigHandler, "_save_json_atomically") as mock_save:
            assert ConfigHandler.delete_strategy_preset("value_strategy", "不存在") is PresetDeleteOutcome.NOT_FOUND
            mock_save.assert_not_called()
        assert self._read_presets(preset_config) == {"保守型": {"pe": 15}}

    def test_delete_preset_empty_config_returns_not_found(self, preset_config):
        """配置无预设时删除 → NOT_FOUND，且不创建配置文件"""
        assert ConfigHandler.delete_strategy_preset("value_strategy", "任何") is PresetDeleteOutcome.NOT_FOUND
        assert not preset_config.exists()

    def test_delete_preset_invalid_type_returns_not_found(self, preset_config):
        """预设字段类型非法时删除 → NOT_FOUND (防御性)"""
        self._write_presets(preset_config, "not_a_dict")
        assert ConfigHandler.delete_strategy_preset("value_strategy", "任何") is PresetDeleteOutcome.NOT_FOUND

    def test_delete_preset_stale_cache_does_not_resurrect(self, preset_config):
        """D02-F06：A 的旧快照仍含 old，B 已删除 old → A 的操作不得复活 old。

        存在性必须在文件锁内基于磁盘判定，不能依据锁外缓存。
        """
        self._write_presets(preset_config, {"old": {"pe": 1}, "keep": {"pe": 2}})
        ConfigHandler.load_config()  # A 的旧快照仍含 old
        self._write_presets(preset_config, {"keep": {"pe": 2}})  # B 已删除 old
        assert ConfigHandler.delete_strategy_preset("value_strategy", "old") is PresetDeleteOutcome.NOT_FOUND
        assert ConfigHandler.save_strategy_preset("value_strategy", "A", {"pe": 3}) is True
        assert self._read_presets(preset_config) == {"keep": {"pe": 2}, "A": {"pe": 3}}

    def test_delete_preset_write_failure_keeps_disk_and_cache(self, preset_config):
        """删除写失败 → WRITE_FAILED（区别于目标缺失），磁盘与缓存保持已提交值（不得半提交）。"""
        self._write_presets(preset_config, {"a": {"pe": 1}, "b": {"pe": 2}})
        ConfigHandler.load_config()
        with patch.object(cfg_mod.ConfigHandler, "_save_json_atomically", return_value=False):
            assert ConfigHandler.delete_strategy_preset("value_strategy", "a") is PresetDeleteOutcome.WRITE_FAILED
        assert self._read_presets(preset_config) == {"a": {"pe": 1}, "b": {"pe": 2}}
        assert ConfigHandler.load_config()["strategy_presets_value_strategy"] == {
            "a": {"pe": 1},
            "b": {"pe": 2},
        }

    def test_delete_preset_lock_timeout_returns_write_failed(self, preset_config):
        """文件锁超时（存储未提交）→ WRITE_FAILED，不得报为目标缺失。"""
        from utils.config.storage import ConfigFileLockTimeoutError

        self._write_presets(preset_config, {"a": {"pe": 1}})
        with patch("utils.config.storage._config_file_lock", side_effect=ConfigFileLockTimeoutError("timeout")):
            assert ConfigHandler.delete_strategy_preset("value_strategy", "a") is PresetDeleteOutcome.WRITE_FAILED
        assert self._read_presets(preset_config) == {"a": {"pe": 1}}

    def test_delete_preset_read_error_returns_write_failed(self, preset_config):
        """磁盘读取失败 → WRITE_FAILED，不得报为目标缺失。"""
        self._write_presets(preset_config, {"a": {"pe": 1}})
        with patch("utils.config.storage._read_disk_dict", return_value=(None, "boom")):
            assert ConfigHandler.delete_strategy_preset("value_strategy", "a") is PresetDeleteOutcome.WRITE_FAILED

    # --- 缓存引用隔离（深拷贝回归） ---

    def test_get_presets_returns_deep_copy(self):
        """读路径返回深拷贝：调用方改动不得污染 load_config 的嵌套引用。"""
        loaded = {"strategy_presets_value_strategy": {"a": {"pe": 1}}}
        with patch.object(cfg_mod.ConfigHandler, "load_config", return_value=loaded):
            presets = ConfigHandler.get_strategy_presets("value_strategy")
            presets["a"]["pe"] = 999
            presets["b"] = {"pe": 2}
        assert loaded["strategy_presets_value_strategy"] == {"a": {"pe": 1}}

    def test_save_preset_failure_does_not_mutate_loaded_config(self, preset_config):
        """保存失败时不得原地污染缓存中的嵌套预设（半提交回归）。"""
        self._write_presets(preset_config, {"a": {"pe": 1}})
        committed = ConfigHandler.load_config()["strategy_presets_value_strategy"]
        with patch.object(cfg_mod.ConfigHandler, "_save_json_atomically", return_value=False):
            assert ConfigHandler.save_strategy_preset("value_strategy", "b", {"pe": 2}) is False
        assert committed == {"a": {"pe": 1}}
        assert ConfigHandler.load_config()["strategy_presets_value_strategy"] == {"a": {"pe": 1}}

    def test_delete_preset_failure_does_not_mutate_loaded_config(self, preset_config):
        """删除保存失败时缓存中的嵌套预设保持原值（半提交回归）。"""
        self._write_presets(preset_config, {"a": {"pe": 1}, "b": {"pe": 2}})
        ConfigHandler.load_config()
        with patch.object(cfg_mod.ConfigHandler, "_save_json_atomically", return_value=False):
            assert ConfigHandler.delete_strategy_preset("value_strategy", "a") is PresetDeleteOutcome.WRITE_FAILED
        assert ConfigHandler.load_config()["strategy_presets_value_strategy"] == {
            "a": {"pe": 1},
            "b": {"pe": 2},
        }

    # --- ① 保存→切策略→载入→参数还原 (跨策略隔离) ---

    def test_cross_strategy_isolation(self, preset_config):
        """① 跨策略隔离: 策略 A 的预设不影响策略 B

        保存 value 策略预设 → 切到 growth 策略 → 载入 growth 预设 → 参数还原
        验证两策略预设独立存储 (key 隔离: strategy_presets_{strategy_key})。
        """
        preset_config.write_text(
            json.dumps(
                {
                    "strategy_presets_value_strategy": {"保守型": {"pe": 15, "roe": 10}},
                    "strategy_presets_growth_strategy": {"激进型": {"pe": 30, "rev_growth": 0.5}},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # 载入 value 策略预设
        value_presets = ConfigHandler.get_strategy_presets("value_strategy")
        assert value_presets == {"保守型": {"pe": 15, "roe": 10}}

        # 切到 growth 策略, 载入其预设
        growth_presets = ConfigHandler.get_strategy_presets("growth_strategy")
        assert growth_presets == {"激进型": {"pe": 30, "rev_growth": 0.5}}

        # 参数还原: 各策略预设互不污染
        assert value_presets != growth_presets
        assert "保守型" not in growth_presets
        assert "激进型" not in value_presets

        # 保存 value 策略新预设不影响 growth 策略预设
        assert ConfigHandler.save_strategy_preset("value_strategy", "新方案", {"pe": 12}) is True
        raw = json.loads(preset_config.read_text(encoding="utf-8"))
        assert "新方案" in raw["strategy_presets_value_strategy"]
        assert raw["strategy_presets_growth_strategy"] == {"激进型": {"pe": 30, "rev_growth": 0.5}}

    # --- ② 重名覆盖与删除 ---

    def test_overwrite_same_name_replaces_params(self, preset_config):
        """② 重名覆盖: 保存同名预设 → 整体替换参数 dict (旧字段不残留)"""
        self._write_presets(preset_config, {"my": {"pe": 15, "roe": 10}})
        result = ConfigHandler.save_strategy_preset("value_strategy", "my", {"pe": 20})
        assert result is True
        preset = self._read_presets(preset_config)["my"]
        assert preset == {"pe": 20}  # 新值
        assert "roe" not in preset  # 旧字段被覆盖, 不残留

    def test_overwrite_then_delete_flow(self, preset_config):
        """② 重名覆盖 → 删除流程

        保存 "my" 预设 (pe=15) → 重名覆盖 (pe=20) → 删除 → DELETED
        """
        self._write_presets(preset_config, {"my": {"pe": 15}})
        assert ConfigHandler.save_strategy_preset("value_strategy", "my", {"pe": 20}) is True
        assert self._read_presets(preset_config)["my"] == {"pe": 20}

        assert ConfigHandler.delete_strategy_preset("value_strategy", "my") is PresetDeleteOutcome.DELETED
        assert self._read_presets(preset_config) == {}


class TestConfigHandlerAIExternalAcknowledged:
    """Task 2.2 / AI-04 / SEC-01: ai_external_acknowledged 按 provider 记录确认时的外发范围版本"""

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_default_false_when_missing(self, mock_load):
        mock_load.return_value = {}
        assert ConfigHandler.is_ai_external_acknowledged() is False
        assert ConfigHandler.is_ai_external_acknowledged(provider="deepseek") is False

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_returns_true_for_acknowledged_provider_only(self, mock_load):
        mock_load.return_value = {"ai_external_acknowledged": {"deepseek": 1}}
        # 已确认的 provider → True；其他 provider → False（更换 provider 需重新确认）
        assert ConfigHandler.is_ai_external_acknowledged(provider="deepseek") is True
        assert ConfigHandler.is_ai_external_acknowledged(provider="qwen") is False

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_legacy_bool_value_counts_as_acknowledged(self, mock_load):
        """迁移兜底：旧 dict[str, bool] 的 True 按 scope_version 1 读取。"""
        mock_load.return_value = {"ai_external_acknowledged": {"deepseek": True}}
        assert ConfigHandler.is_ai_external_acknowledged(provider="deepseek") is True

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_legacy_global_bool_counts_as_acknowledged(self, mock_load):
        """历史全局确认（__global__）对任意 provider 回落为已确认。"""
        from utils.config_models import AI_EXTERNAL_ACK_GLOBAL_KEY

        mock_load.return_value = {"ai_external_acknowledged": {AI_EXTERNAL_ACK_GLOBAL_KEY: True}}
        assert ConfigHandler.is_ai_external_acknowledged(provider="deepseek") is True
        assert ConfigHandler.is_ai_external_acknowledged() is True

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_no_arg_returns_true_if_any_acknowledged(self, mock_load):
        mock_load.return_value = {"ai_external_acknowledged": {"qwen": 1}}
        assert ConfigHandler.is_ai_external_acknowledged() is True

    @patch.object(storage_mod, "update_config_key_outcome", return_value=ConfigMutationOutcome.COMMITTED)
    def test_set_true_persists_provider_with_current_scope(self, mock_update):
        """D01-09：锁内 mutate 回调把该 provider 写成当前外发范围版本。"""
        result = ConfigHandler.set_ai_external_acknowledged("deepseek", True)
        assert result is True
        from utils.config_models import AI_EGRESS_SCOPE_VERSION

        key, mutate = mock_update.call_args.args
        assert key == "ai_external_acknowledged"
        section: dict = {}
        assert mutate(section) is True
        assert section == {"deepseek": AI_EGRESS_SCOPE_VERSION}

    @patch.object(storage_mod, "update_config_key_outcome", return_value=ConfigMutationOutcome.COMMITTED)
    def test_set_merges_into_existing_dict_for_other_provider(self, mock_update):
        """锁内 mutate 基于磁盘现值合并：其他 provider 的既有记录不被覆盖。"""
        result = ConfigHandler.set_ai_external_acknowledged("deepseek", True)
        assert result is True
        from utils.config_models import AI_EGRESS_SCOPE_VERSION

        _key, mutate = mock_update.call_args.args
        section: dict = {"qwen": 1}
        assert mutate(section) is True
        assert section == {"qwen": 1, "deepseek": AI_EGRESS_SCOPE_VERSION}

    # --- SEC-01: 外发范围版本失效语义 ---

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_ack_invalidated_on_scope_version_bump(self, mock_load):
        """SEC-01 缺口 2：外发范围版本升级后，旧确认（v1）自动失效。"""
        mock_load.return_value = {"ai_external_acknowledged": {"deepseek": 1}}
        # 当前版本 v1 → 已确认
        assert ConfigHandler.is_ai_external_acknowledged(provider="deepseek", scope_version=1) is True
        # 范围升级到 v2 → 旧 v1 记录不再满足，需重新确认
        assert ConfigHandler.is_ai_external_acknowledged(provider="deepseek", scope_version=2) is False
        # 宽松判断同样随版本失效
        assert ConfigHandler.is_ai_external_acknowledged(scope_version=2) is False

    @patch("utils.config_handler.ConfigHandler.load_config")
    def test_ack_invalidated_on_provider_change(self, mock_load):
        """SEC-01 缺口 1：更换 provider 后新 provider 无确认记录 → 未确认。"""
        mock_load.return_value = {"ai_external_acknowledged": {"deepseek": 1}}
        assert ConfigHandler.is_ai_external_acknowledged(provider="deepseek") is True
        assert ConfigHandler.is_ai_external_acknowledged(provider="qwen") is False

    @patch.object(storage_mod, "update_config_key_outcome", return_value=ConfigMutationOutcome.COMMITTED)
    def test_set_false_unacknowledges_provider(self, mock_update):
        """SEC-01: 取消勾选 → 该 provider 记录置 0（未确认）。"""
        assert ConfigHandler.set_ai_external_acknowledged("deepseek", False) is True
        _key, mutate = mock_update.call_args.args
        section: dict = {"deepseek": 1}
        assert mutate(section) is True
        assert section == {"deepseek": 0}

    def test_field_in_default_config(self):
        """AppConfig 默认 dump 应包含 ai_external_acknowledged 为空 dict"""
        from utils.config_models import AppConfig

        cfg = AppConfig()
        assert cfg.ai_external_acknowledged == {}
        dumped = cfg.model_dump()
        assert dumped["ai_external_acknowledged"] == {}


class TestConfigHandlerRiskDisclaimerAcknowledged:
    """UX-09 / MAJOR-01: risk_disclaimer_acknowledged 读取/写入（向导欢迎步风险提示确认）。"""

    @patch("utils.config_handler.ConfigHandler.get_typed")
    def test_is_reads_false_by_default(self, mock_get):
        mock_get.return_value = False
        assert ConfigHandler.is_risk_disclaimer_acknowledged() is False
        # 默认值取自 DEFAULT_CONFIG
        assert mock_get.call_args.args[0] == "risk_disclaimer_acknowledged"
        assert mock_get.call_args.args[2] is False

    @patch("utils.config_handler.ConfigHandler.get_typed")
    def test_is_reads_persisted_true(self, mock_get):
        mock_get.return_value = True
        assert ConfigHandler.is_risk_disclaimer_acknowledged() is True

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_true_persists(self, mock_set):
        assert ConfigHandler.set_risk_disclaimer_acknowledged(True) is True
        mock_set.assert_called_once_with("risk_disclaimer_acknowledged", True)

    @patch.object(cfg_mod.ConfigHandler, "set_typed", return_value=True)
    def test_set_defaults_to_true(self, mock_set):
        assert ConfigHandler.set_risk_disclaimer_acknowledged() is True
        mock_set.assert_called_once_with("risk_disclaimer_acknowledged", True)

    def test_field_in_default_config(self):
        """AppConfig 默认 dump 应包含 risk_disclaimer_acknowledged=False"""
        from utils.config_models import AppConfig

        assert AppConfig().model_dump()["risk_disclaimer_acknowledged"] is False


class TestAIExternalAcknowledgementMigration:
    """AI-04 / SEC-01: 旧形态 ``ai_external_acknowledged`` 统一迁移为 ``dict[str, int]``。

    迁移在三个层面：ensure_defaults（写锁，落盘）；load_config / load_config_with_validation
    读时在内存归一化，避免 AppConfig.model_validate 因类型不匹配抛错回退默认配置；
    save_config merge 路径 raw 读盘后同样归一化（缓存为空且磁盘为旧形态时，
    保证 merge 保存与读时迁移落盘不因校验失败静默 return False）。
    """

    def test_normalize_legacy_bool_to_global_dict(self):
        """直接验证 storage._normalize_ai_external_acknowledged 将旧 bool 迁移为 dict[str,int]。"""
        from utils.config_models import AI_EXTERNAL_ACK_GLOBAL_KEY, AI_EGRESS_SCOPE_VERSION
        from utils.config.storage import _normalize_ai_external_acknowledged

        config = {"ai_external_acknowledged": True}
        assert _normalize_ai_external_acknowledged(config) is True
        assert config["ai_external_acknowledged"] == {AI_EXTERNAL_ACK_GLOBAL_KEY: AI_EGRESS_SCOPE_VERSION}

        # dict[str, bool]：True → 当前版本号，返回 dirty=True
        config2 = {"ai_external_acknowledged": {"deepseek": True, "qwen": False}}
        assert _normalize_ai_external_acknowledged(config2) is True
        assert config2["ai_external_acknowledged"] == {"deepseek": AI_EGRESS_SCOPE_VERSION, "qwen": 0}

        # 已是 dict[str,int] / 缺失 → 原样返回，不迁移
        config3 = {"ai_external_acknowledged": {"deepseek": 1}}
        assert _normalize_ai_external_acknowledged(config3) is False
        config4: dict = {}
        assert _normalize_ai_external_acknowledged(config4) is False

    @patch.object(cfg_mod.ConfigHandler, "_save_json_atomically", return_value=True)
    def test_ensure_defaults_migrates_legacy_bool(self, mock_save, tmp_path):
        """ensure_defaults 在「文件锁+写锁、磁盘为基底」下把旧 bool 迁移为 dict[str,int] 并落盘。"""
        from utils.config_models import AI_EXTERNAL_ACK_GLOBAL_KEY, AI_EGRESS_SCOPE_VERSION

        config_file = tmp_path / "user_settings.json"
        config_file.write_text(
            json.dumps({"ai_external_acknowledged": True, "llm_provider": "deepseek"}),
            encoding="utf-8",
        )
        with patch.object(cfg_mod, "CONFIG_FILE", str(config_file)):
            cfg_mod.ConfigHandler.ensure_defaults()
            mock_save.assert_called_once()
            migrated = mock_save.call_args.args[0]["ai_external_acknowledged"]
            assert isinstance(migrated, dict)
            assert migrated == {AI_EXTERNAL_ACK_GLOBAL_KEY: AI_EGRESS_SCOPE_VERSION}

    @patch.object(cfg_mod.ConfigHandler, "_save_json_atomically", return_value=True)
    @patch("os.path.exists", return_value=True)
    def test_load_config_accepts_legacy_bool_in_memory(self, mock_exists, mock_save):
        """load_config 读时归一化旧 bool，AppConfig.model_validate 不抛错（不落盘）。"""
        from utils.config_models import AI_EXTERNAL_ACK_GLOBAL_KEY, AI_EGRESS_SCOPE_VERSION
        from utils.config import storage as storage_mod

        import io
        import json

        raw = {"ai_external_acknowledged": True, "llm_provider": "deepseek"}

        def _fake_open_factory():
            # 取代 _open_builtin：返回一个接受任意参数的 open callable，产出该 JSON 的内存流
            return lambda *a, **k: io.StringIO(json.dumps(raw))

        with (
            patch.object(cfg_mod.ConfigHandler, "_config_cache", None),
            patch.object(storage_mod, "_open_builtin", _fake_open_factory),
        ):
            result = cfg_mod.ConfigHandler.load_config()
            assert result["ai_external_acknowledged"] == {AI_EXTERNAL_ACK_GLOBAL_KEY: AI_EGRESS_SCOPE_VERSION}
            # 读锁路径不落盘（避免死锁），validate 已通过
            mock_save.assert_not_called()

    def test_save_config_merge_normalizes_legacy_bool_from_disk(self, tmp_path, monkeypatch):
        """save_config merge 路径 raw 读盘后归一化旧 bool 形态（与 load_config 对称）。

        缺陷场景：磁盘配置为旧 bool 形态且缓存为空时，merge 保存的
        AppConfig.model_validate 失败 → 静默 return False → 读时迁移
        （_persist_migration）永不落盘、每次启动重试。
        """
        import json

        from utils.config_models import AI_EXTERNAL_ACK_GLOBAL_KEY, AI_EGRESS_SCOPE_VERSION

        config_file = tmp_path / "user_settings.json"
        config_file.write_text(
            json.dumps({"ai_external_acknowledged": True, "llm_provider": "deepseek"}),
            encoding="utf-8",
        )
        monkeypatch.setattr(cfg_mod, "CONFIG_FILE", str(config_file))
        cfg_mod.ConfigHandler._clear_cache()

        result = cfg_mod.ConfigHandler.save_config({"llm_model": "deepseek-v4-flash"})

        assert result is True
        on_disk = json.loads(config_file.read_text(encoding="utf-8"))
        assert on_disk["ai_external_acknowledged"] == {AI_EXTERNAL_ACK_GLOBAL_KEY: AI_EGRESS_SCOPE_VERSION}
        assert on_disk["llm_model"] == "deepseek-v4-flash"
        assert on_disk["llm_provider"] == "deepseek"
        cfg_mod.ConfigHandler._clear_cache()


class TestPurgeLegacyKeyIfSafe:
    """D02-F01：启动期 legacy 密钥清理必须 fail-closed 且与凭据写者串行。

    不变量：
    1. 无真实 legacy 密钥文件 → no-op（不读配置、不删除）；
    2. 判定只用「不降级的新鲜磁盘完整性读取」：配置缺失 / 不可读 / JSON 损坏 /
       校验失败一律不删除——``load_config`` 此时会返回默认值（密文字段全空），
       不能把降级默认值当作"磁盘无密文"的证明；
    3. 合法配置下仍按顶层 ``ts_token`` / ``db_password_encrypted`` / ``ai_api_key``
       与 ``llm_provider_credentials.*.api_key_encrypted`` 判定；
    4. 与「持旧 key 加密并提交」的写者共用 ``credential_write_lock``：锁被占用时
       拒绝删除（二者严格串行，避免"新密文已提交、key 被删"）。
    """

    @pytest.fixture()
    def purge_env(self, tmp_path, monkeypatch):
        """合成配置/密钥目录；绝不触碰真实用户数据目录、keyring 或 .env。"""
        config_file = tmp_path / "user_settings.json"
        monkeypatch.setattr(cfg_mod, "CONFIG_FILE", str(config_file))
        monkeypatch.setattr(cfg_mod, "_CONFIG_FILE_LEGACY", str(tmp_path / "legacy.json"))
        monkeypatch.setenv("ASTOCK_CONFIG_FILE", str(config_file))
        monkeypatch.setattr(cfg_mod.ConfigHandler, "_config_cache", None)
        monkeypatch.setattr(cfg_mod.SecurityManager, "KEY_FILE", str(tmp_path / ".secret.key"))
        monkeypatch.setattr(cfg_mod.SecurityManager, "KEY_FILE_BAK", str(tmp_path / ".secret.key.bak"))
        monkeypatch.setattr("utils.security_utils._LEGACY_MARKER", str(tmp_path / ".secret.legacy"))
        (tmp_path / ".secret.key").write_bytes(b"synthetic-legacy-key")
        (tmp_path / ".secret.key.bak").write_bytes(b"synthetic-legacy-key-bak")
        return config_file

    def test_no_legacy_files_is_noop(self, tmp_path, monkeypatch):
        """无 legacy 密钥文件 → 直接返回 False，且不读取配置、不调用删除。"""
        from utils.config.secrets import purge_legacy_key_if_safe

        config_file = tmp_path / "user_settings.json"
        config_file.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(cfg_mod, "CONFIG_FILE", str(config_file))
        monkeypatch.setattr(cfg_mod.SecurityManager, "KEY_FILE", str(tmp_path / "missing.key"))
        monkeypatch.setattr(cfg_mod.SecurityManager, "KEY_FILE_BAK", str(tmp_path / "missing.key.bak"))
        with (
            patch.object(cfg_mod.ConfigHandler, "load_config", return_value={}) as mock_load,
            patch.object(cfg_mod.SecurityManager, "purge_legacy_key_files", return_value=True) as purge,
        ):
            assert purge_legacy_key_if_safe() is False
        mock_load.assert_not_called()
        purge.assert_not_called()

    def test_corrupt_json_with_ciphertext_never_purges(self, purge_env):
        """① 磁盘含合成密文但 JSON 语法损坏 → 新鲜读取失败，不删除（原缺陷回归）。"""
        from utils.config.secrets import purge_legacy_key_if_safe

        purge_env.write_text('{"ts_token": "SYNTHETIC_CIPHERTEXT",', encoding="utf-8")
        with patch.object(cfg_mod.SecurityManager, "purge_legacy_key_files", return_value=True) as purge:
            assert purge_legacy_key_if_safe() is False
        purge.assert_not_called()
        # 降级默认值不得写入缓存（否则后续判定继续被污染）
        assert cfg_mod.ConfigHandler._config_cache is None

    def test_unreadable_config_never_purges(self, purge_env, monkeypatch):
        """② 配置文件读取被拒 → 新鲜读取失败，不删除。"""
        from utils.config import storage as storage_mod
        from utils.config.secrets import purge_legacy_key_if_safe

        purge_env.write_text(json.dumps({"ts_token": "SYNTHETIC_CIPHERTEXT"}), encoding="utf-8")

        def _denied_open(*args, **kwargs):
            raise PermissionError("synthetic permission denied")

        monkeypatch.setattr(storage_mod, "_open_builtin", lambda: _denied_open)
        with patch.object(cfg_mod.SecurityManager, "purge_legacy_key_files", return_value=True) as purge:
            assert purge_legacy_key_if_safe() is False
        purge.assert_not_called()

    def test_missing_config_never_purges(self, purge_env):
        """配置缺失同样不删除（无法证明磁盘无密文）。"""
        from utils.config.secrets import purge_legacy_key_if_safe

        assert not purge_env.exists()
        with patch.object(cfg_mod.SecurityManager, "purge_legacy_key_files", return_value=True) as purge:
            assert purge_legacy_key_if_safe() is False
        purge.assert_not_called()

    def test_valid_config_without_ciphertext_purges_once(self, purge_env):
        """③ 合法且无密文 → 允许一次清理，返回删除结果。"""
        from utils.config.secrets import purge_legacy_key_if_safe

        purge_env.write_text(json.dumps({"llm_provider": "deepseek"}), encoding="utf-8")
        with patch.object(cfg_mod.SecurityManager, "purge_legacy_key_files", return_value=True) as purge:
            assert purge_legacy_key_if_safe() is True
        purge.assert_called_once_with()

    @pytest.mark.parametrize("field", ["ts_token", "db_password_encrypted", "ai_api_key"])
    def test_top_level_ciphertext_keeps_files(self, purge_env, field):
        """合法配置中任一顶层 AES 密文字段非空 → 保留文件并返回 False。"""
        from utils.config.secrets import purge_legacy_key_if_safe

        purge_env.write_text(json.dumps({field: "SYNTHETIC_CIPHERTEXT"}), encoding="utf-8")
        with patch.object(cfg_mod.SecurityManager, "purge_legacy_key_files", return_value=True) as purge:
            assert purge_legacy_key_if_safe() is False
        purge.assert_not_called()

    def test_provider_ciphertext_keeps_files(self, purge_env):
        """供应商 api_key_encrypted 非空 → 保留文件并返回 False。"""
        from utils.config.secrets import purge_legacy_key_if_safe

        purge_env.write_text(
            json.dumps({"llm_provider_credentials": {"qwen": {"api_key_encrypted": "SYNTHETIC_CIPHERTEXT"}}}),
            encoding="utf-8",
        )
        with patch.object(cfg_mod.SecurityManager, "purge_legacy_key_files", return_value=True) as purge:
            assert purge_legacy_key_if_safe() is False
        purge.assert_not_called()

    def test_provider_plain_fields_do_not_block(self, purge_env):
        """供应商仅存明文字段（api_key_encrypted 为空）→ 不阻断删除。"""
        from utils.config.secrets import purge_legacy_key_if_safe

        purge_env.write_text(
            json.dumps({"llm_provider_credentials": {"qwen": {"base_url": "http://localhost"}}}),
            encoding="utf-8",
        )
        with patch.object(cfg_mod.SecurityManager, "purge_legacy_key_files", return_value=True) as purge:
            assert purge_legacy_key_if_safe() is True
        purge.assert_called_once_with()

    def test_purge_false_propagates(self, purge_env):
        """判定通过但未实际删除（purge 返回 False）→ 返回 False。"""
        from utils.config.secrets import purge_legacy_key_if_safe

        purge_env.write_text(json.dumps({"llm_provider": "deepseek"}), encoding="utf-8")
        with patch.object(cfg_mod.SecurityManager, "purge_legacy_key_files", return_value=False) as purge:
            assert purge_legacy_key_if_safe() is False
        purge.assert_called_once_with()

    def test_writer_lock_held_refuses_purge(self, purge_env, monkeypatch):
        """④ 另一写者持旧 key 正在加密/提交 → 清理拒绝（静态串行断言）。

        写者与清理共用 ``SecurityManager.credential_write_lock``：此处由另一线程持有
        该跨进程锁来模拟另一进程的加密+提交临界区，清理在锁超时后必须放弃删除。
        """
        import threading

        from utils import security_utils as security_mod
        from utils.config.secrets import purge_legacy_key_if_safe

        purge_env.write_text(json.dumps({"llm_provider": "deepseek"}), encoding="utf-8")
        monkeypatch.setattr(security_mod, "_CREDENTIAL_WRITE_LOCK_TIMEOUT_SECONDS", 0.2)

        started = threading.Event()
        release = threading.Event()

        def _hold_writer_lock():
            with cfg_mod.SecurityManager.credential_write_lock():
                started.set()
                release.wait(5)

        thread = threading.Thread(target=_hold_writer_lock, daemon=True)
        thread.start()
        try:
            assert started.wait(5)
            with patch.object(cfg_mod.SecurityManager, "purge_legacy_key_files", return_value=True) as purge:
                assert purge_legacy_key_if_safe() is False
            purge.assert_not_called()
        finally:
            release.set()
            thread.join(5)

        # 锁释放后恢复可用：不是永久禁用，只是拒绝与写者重叠的清理
        with patch.object(cfg_mod.SecurityManager, "purge_legacy_key_files", return_value=True) as purge:
            assert purge_legacy_key_if_safe() is True
        purge.assert_called_once_with()


class TestSecretsKeyringAvailability:
    """F4（检视 06）：is_keyring_available 只读预检 + 结果缓存。

    只读探测（get_password）不写 OS keyring：后端可用但无该项时返回 None（不抛
    异常）→ 判为可用；后端不可用（无 D-Bus/未登录/权限拒绝）时抛异常 → 判为
    不可用。结果缓存于模块级，_reset_keyring_available_cache 供测试重置。
    """

    def setup_method(self):
        # setup 阶段重置：清理同 worker 中其他用例（application/system_tab）对
        # secrets 模块级缓存的真实探测污染，保证每个用例从干净状态开始。
        from utils.config import secrets as secrets_mod

        secrets_mod._reset_keyring_available_cache()

    def teardown_method(self):
        from utils.config import secrets as secrets_mod

        secrets_mod._reset_keyring_available_cache()

    def test_returns_true_when_get_password_succeeds(self):
        """get_password 正常返回（后端可用）→ True。"""
        from utils.config import secrets as secrets_mod

        with patch.object(cfg_mod.keyring, "get_password", return_value=None):
            assert secrets_mod.is_keyring_available() is True

    def test_returns_false_when_get_password_raises(self):
        """get_password 抛异常（后端不可用）→ False。"""
        from utils.config import secrets as secrets_mod

        with patch.object(cfg_mod.keyring, "get_password", side_effect=RuntimeError("no dbus")):
            assert secrets_mod.is_keyring_available() is False

    def test_result_is_cached(self):
        """结果缓存：首次探测后不再重复调用 get_password。"""
        from utils.config import secrets as secrets_mod

        with patch.object(
            cfg_mod.keyring,
            "get_password",
            side_effect=[None, RuntimeError("should not be called")],
        ):
            assert secrets_mod.is_keyring_available() is True
            # 缓存命中：第二次调用不再触发 new get_password
            assert secrets_mod.is_keyring_available() is True

    def test_reset_cache_reenables_probe(self):
        """重置缓存后重新探测，反映后端最新可用性。"""
        from utils.config import secrets as secrets_mod

        with patch.object(cfg_mod.keyring, "get_password", side_effect=RuntimeError("unavailable")):
            assert secrets_mod.is_keyring_available() is False
        # 后端恢复后（模拟），reset 缓存 + get_password 成功 → True
        secrets_mod._reset_keyring_available_cache()
        with patch.object(cfg_mod.keyring, "get_password", return_value=None):
            assert secrets_mod.is_keyring_available() is True

    def test_within_ttl_returns_cached_without_reprobe(self):
        """D8-6：TTL 内命中缓存，不重复探测（get_password 不再被调用）。"""
        from utils.config import secrets as secrets_mod

        t0 = 1000.0
        with (
            patch.object(
                secrets_mod.time,
                "monotonic",
                side_effect=[t0, t0, t0 + 30.0],
            ),
            patch.object(
                cfg_mod.keyring,
                "get_password",
                side_effect=[None, RuntimeError("should not be re-probed")],
            ),
        ):
            assert secrets_mod.is_keyring_available() is True
            # 距首次探测 30s（< 60s TTL）：直接返回缓存，不再触发 get_password
            assert secrets_mod.is_keyring_available() is True

    def test_ttl_expiry_redetects_recovery(self):
        """D8-6：TTL 过期后重新探测，能感知 keyring 服务后续恢复。"""
        from utils.config import secrets as secrets_mod

        t0 = 1000.0
        with (
            patch.object(
                secrets_mod.time,
                "monotonic",
                side_effect=[t0, t0 + 61.0],
            ),
            patch.object(
                cfg_mod.keyring,
                "get_password",
                side_effect=[RuntimeError("no dbus"), None],
            ),
        ):
            # 首次探测：keyring 不可用 → False
            assert secrets_mod.is_keyring_available() is False
            # 61s 后（≥ 60s TTL）：重新探测，keyring 已恢复 → True
            assert secrets_mod.is_keyring_available() is True

    def test_ttl_expiry_redetects_failure(self):
        """D8-6：TTL 过期后重新探测，也能感知 keyring 服务后续失效。"""
        from utils.config import secrets as secrets_mod

        t0 = 1000.0
        with (
            patch.object(
                secrets_mod.time,
                "monotonic",
                side_effect=[t0, t0 + 61.0],
            ),
            patch.object(
                cfg_mod.keyring,
                "get_password",
                side_effect=[None, RuntimeError("no dbus")],
            ),
        ):
            assert secrets_mod.is_keyring_available() is True
            assert secrets_mod.is_keyring_available() is False


class TestMigrateConfigLocation:
    """D8-4：user_settings.json 从 APP_ROOT 一次性迁移到 USER_DATA_ROOT 的行为"""

    def test_noop_when_env_override_set(self, monkeypatch, tmp_path):
        """ASTOCK_CONFIG_FILE 覆盖时跳过迁移，不触碰旧路径。"""
        from utils.config import storage as storage_mod

        monkeypatch.delenv("ASTOCK_CONFIG_FILE", raising=False)
        with patch.dict(os.environ, {"ASTOCK_CONFIG_FILE": str(tmp_path / "custom.json")}):
            with patch.object(cfg_mod, "CONFIG_FILE", str(tmp_path / "custom.json")):
                with patch.object(cfg_mod, "_CONFIG_FILE_LEGACY", str(tmp_path / "legacy.json")):
                    (tmp_path / "legacy.json").write_text("{}", encoding="utf-8")
                    storage_mod._migrate_config_location()
        assert not (tmp_path / "custom.json").exists()

    def test_migrates_legacy_config_once_and_keeps_source(self, monkeypatch, tmp_path):
        from utils.config import storage as storage_mod

        monkeypatch.delenv("ASTOCK_CONFIG_FILE", raising=False)
        legacy = tmp_path / "old" / "user_settings.json"
        target = tmp_path / "new" / "user_settings.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text('{"log_level": "INFO"}', encoding="utf-8")

        with patch.object(cfg_mod, "CONFIG_FILE", str(target)):
            with patch.object(cfg_mod, "_CONFIG_FILE_LEGACY", str(legacy)):
                storage_mod._migrate_config_location()

        assert target.read_text(encoding="utf-8") == '{"log_level": "INFO"}'
        # 保留源文件（防降级安装）
        assert legacy.exists()

    def test_noop_when_target_exists(self, monkeypatch, tmp_path):
        """目标已存在时不复制源（不覆盖用户现有配置）。"""
        from utils.config import storage as storage_mod

        monkeypatch.delenv("ASTOCK_CONFIG_FILE", raising=False)
        target = tmp_path / "user_settings.json"
        legacy = tmp_path / "legacy.json"
        target.write_text('{"log_level": "DEBUG"}', encoding="utf-8")
        legacy.write_text('{"log_level": "INFO"}', encoding="utf-8")

        with patch.object(cfg_mod, "CONFIG_FILE", str(target)):
            with patch.object(cfg_mod, "_CONFIG_FILE_LEGACY", str(legacy)):
                storage_mod._migrate_config_location()

        # 目标未被旧文件覆盖
        assert target.read_text(encoding="utf-8") == '{"log_level": "DEBUG"}'

    def test_noop_when_legacy_missing(self, monkeypatch, tmp_path):
        from utils.config import storage as storage_mod

        monkeypatch.delenv("ASTOCK_CONFIG_FILE", raising=False)
        target = tmp_path / "user_settings.json"
        with patch.object(cfg_mod, "CONFIG_FILE", str(target)):
            with patch.object(cfg_mod, "_CONFIG_FILE_LEGACY", str(tmp_path / "missing.json")):
                storage_mod._migrate_config_location()
        assert not target.exists()

    def test_migration_holds_file_lock(self, monkeypatch, tmp_path):
        """R04：迁移复制全程持有跨进程文件锁——持锁期间他进程抢同一锁必须超时。"""
        import filelock

        from utils.config import storage as storage_mod

        monkeypatch.delenv("ASTOCK_CONFIG_FILE", raising=False)
        legacy = tmp_path / "legacy.json"
        target = tmp_path / "user_settings.json"
        legacy.write_text('{"log_level": "INFO"}', encoding="utf-8")

        observed: list[str] = []
        real_copy2 = shutil.copy2

        def copy2_probe(src, dst, **kwargs):
            # 迁移持锁期间，另一实例以非阻塞方式抢同一锁文件必须失败（Timeout）
            probe = filelock.FileLock(f"{target}.lock", timeout=0)
            try:
                probe.acquire()
                observed.append("acquired")
            except filelock.Timeout:
                observed.append("timeout")
            finally:
                if probe.is_locked:
                    probe.release()
            return real_copy2(src, dst, **kwargs)

        with patch.object(cfg_mod, "CONFIG_FILE", str(target)):
            with patch.object(cfg_mod, "_CONFIG_FILE_LEGACY", str(legacy)):
                with patch("shutil.copy2", copy2_probe):
                    storage_mod._migrate_config_location()

        assert observed == ["timeout"]
        assert target.exists()

    def test_recheck_under_lock_skips_when_target_appears(self, monkeypatch, tmp_path):
        """R04：快速路径检查后、锁内重查前目标被他进程写入新提交 → 不迁移不覆盖。"""
        import filelock

        from utils.config import storage as storage_mod

        monkeypatch.delenv("ASTOCK_CONFIG_FILE", raising=False)
        legacy = tmp_path / "legacy.json"
        target = tmp_path / "user_settings.json"
        legacy.write_text('{"marker": "OLD-legacy"}', encoding="utf-8")

        real_file_lock = filelock.FileLock

        class CommitThenLock(real_file_lock):
            """acquire 成功瞬间模拟他进程落盘新提交（B 检查后、重查前的交错）。"""

            def acquire(self, *args, **kwargs):
                acquired = super().acquire(*args, **kwargs)
                target.write_text('{"marker": "NEW-from-A"}', encoding="utf-8")
                return acquired

        with patch.object(cfg_mod, "CONFIG_FILE", str(target)):
            with patch.object(cfg_mod, "_CONFIG_FILE_LEGACY", str(legacy)):
                monkeypatch.setattr(storage_mod.filelock, "FileLock", CommitThenLock)
                storage_mod._migrate_config_location()

        # 旧 legacy 副本不得覆盖他进程已提交的新配置
        assert target.read_text(encoding="utf-8") == '{"marker": "NEW-from-A"}'

    def test_atomic_migration_no_tmp_leftover(self, monkeypatch, tmp_path):
        """R04：迁移经临时文件 + os.replace 原子生效，成功后不残留 .migrate.tmp。"""
        from utils.config import storage as storage_mod

        monkeypatch.delenv("ASTOCK_CONFIG_FILE", raising=False)
        legacy = tmp_path / "legacy.json"
        target = tmp_path / "user_settings.json"
        legacy.write_text('{"log_level": "INFO"}', encoding="utf-8")

        with patch.object(cfg_mod, "CONFIG_FILE", str(target)):
            with patch.object(cfg_mod, "_CONFIG_FILE_LEGACY", str(legacy)):
                storage_mod._migrate_config_location()

        assert target.read_text(encoding="utf-8") == '{"log_level": "INFO"}'
        assert legacy.exists()
        assert not (tmp_path / "user_settings.json.migrate.tmp").exists()

    def test_lock_timeout_skips_migration_idempotently(self, monkeypatch, tmp_path):
        """R04：文件锁等待超时按幂等迁移语义警告跳过，不抛异常、不写目标。"""
        import filelock

        from utils.config import storage as storage_mod

        monkeypatch.delenv("ASTOCK_CONFIG_FILE", raising=False)
        legacy = tmp_path / "legacy.json"
        target = tmp_path / "user_settings.json"
        legacy.write_text('{"log_level": "INFO"}', encoding="utf-8")

        real_file_lock = filelock.FileLock

        class AlwaysTimeoutLock(real_file_lock):
            def acquire(self, *args, **kwargs):
                raise filelock.Timeout(self.lock_file)

        with patch.object(cfg_mod, "CONFIG_FILE", str(target)):
            with patch.object(cfg_mod, "_CONFIG_FILE_LEGACY", str(legacy)):
                monkeypatch.setattr(storage_mod.filelock, "FileLock", AlwaysTimeoutLock)
                # 锁超时不向外传播（迁移失败不阻断读写入口）
                storage_mod._migrate_config_location()

        assert not target.exists()

    def test_copy_failure_cleans_tmp_and_keeps_target_absent(self, monkeypatch, tmp_path):
        """R04：复制失败（OSError）时警告跳过，清理临时文件，目标不被半截写入。"""
        from utils.config import storage as storage_mod

        monkeypatch.delenv("ASTOCK_CONFIG_FILE", raising=False)
        legacy = tmp_path / "legacy.json"
        target = tmp_path / "user_settings.json"
        tmp_file = tmp_path / "user_settings.json.migrate.tmp"
        legacy.write_text('{"log_level": "INFO"}', encoding="utf-8")

        def failing_copy2(src, dst, **kwargs):
            # 模拟 copy2 中途失败且已残留半截临时文件
            tmp_file.write_text("{partial", encoding="utf-8")
            raise PermissionError(13, "denied")

        with patch.object(cfg_mod, "CONFIG_FILE", str(target)):
            with patch.object(cfg_mod, "_CONFIG_FILE_LEGACY", str(legacy)):
                with patch("shutil.copy2", failing_copy2):
                    storage_mod._migrate_config_location()

        assert not target.exists()
        assert not tmp_file.exists()
