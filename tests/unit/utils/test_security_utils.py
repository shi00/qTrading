import base64
import logging
import os
import stat
import threading
import time

import pytest
from unittest.mock import patch, MagicMock

from utils.security_utils import (
    SecurityError,
    SecurityManager,
    DecryptionError,
    EncryptionError,
    _derive_key_from_machine,
    _get_machine_fingerprint,
    _hide_file_windows,
)

pytestmark = pytest.mark.unit


class TestMachineFingerprint:
    def test_fingerprint_is_bytes(self):
        fp = _get_machine_fingerprint()
        assert isinstance(fp, bytes)
        assert len(fp) > 0

    def test_fingerprint_deterministic(self):
        fp1 = _get_machine_fingerprint()
        fp2 = _get_machine_fingerprint()
        assert fp1 == fp2


class TestDeriveKeyFromMachine:
    def test_derived_key_length(self):
        salt = b"a" * 32
        key = _derive_key_from_machine(salt)
        assert len(key) == 32

    def test_different_salt_different_key(self):
        key1 = _derive_key_from_machine(b"a" * 32)
        key2 = _derive_key_from_machine(b"b" * 32)
        assert key1 != key2

    def test_same_salt_same_key(self):
        salt = b"x" * 32
        key1 = _derive_key_from_machine(salt)
        key2 = _derive_key_from_machine(salt)
        assert key1 == key2


class TestHideFileWindows:
    def test_non_windows_sets_permissions(self):
        with (
            patch("utils.security_utils.os.name", "posix"),
            patch("utils.security_utils.os.chmod") as mock_chmod,
        ):
            _hide_file_windows("/some/path")
            mock_chmod.assert_called_once_with("/some/path", 0o600)

    def test_non_windows_chmod_error_handled(self):
        with (
            patch("utils.security_utils.os.name", "posix"),
            patch(
                "utils.security_utils.os.chmod",
                side_effect=OSError("permission denied"),
            ),
        ):
            _hide_file_windows("/some/path")

    def test_windows_ctypes_call(self):
        with patch("utils.security_utils.os.name", "nt"):
            mock_kernel32 = MagicMock()
            mock_kernel32.SetFileAttributesW.return_value = True
            with patch("ctypes.windll", create=True) as mock_windll:
                mock_windll.kernel32 = mock_kernel32
                _hide_file_windows("C:\\test\\file.key")

    def test_no_subprocess_run_usage(self):
        import utils.security_utils as sec_mod

        assert not hasattr(sec_mod, "subprocess"), (
            "_hide_file_windows should use ctypes.windll instead of subprocess.run"
        )


class TestSecurityManagerGetKey:
    def setup_method(self):
        SecurityManager._key = None

    def test_cached_key_returned_immediately(self, tmp_path, monkeypatch):
        """密钥文件仍在时缓存命中（D02-F01 后缓存需以文件存在为前置）。"""
        monkeypatch.setattr(SecurityManager, "KEY_FILE", str(tmp_path / ".secret.key"))
        monkeypatch.setattr(SecurityManager, "KEY_FILE_BAK", str(tmp_path / ".secret.key.bak"))
        (tmp_path / ".secret.key").write_bytes(b"placeholder")
        SecurityManager._key = b"cached_key_32bytes_long_enough!!"
        result = SecurityManager.get_key()
        assert result == b"cached_key_32bytes_long_enough!!"

    @patch("utils.security_utils.os.path.exists")
    def test_no_key_files_raises_security_error(self, mock_exists):
        from utils.security_utils import SecurityError

        mock_exists.side_effect = lambda p: False
        SecurityManager._key = None

        with pytest.raises(SecurityError):
            SecurityManager.get_key()

    @patch("utils.security_utils.os.path.exists")
    def test_load_existing_key(self, mock_exists):
        key_bytes = b"existing_key_32bytes_long!!"

        mock_exists.side_effect = lambda p: p == SecurityManager.KEY_FILE
        SecurityManager._key = None

        with (
            patch.object(SecurityManager, "_load_key_file", return_value=key_bytes),
            patch.object(SecurityManager, "_copy_file"),
        ):
            result = SecurityManager.get_key()
            assert result == key_bytes

    @patch("utils.security_utils.os.path.exists")
    def test_corrupt_key_recovers_from_backup(self, mock_exists):
        key_bytes = b"backup_key_32bytes_long!!!"
        SecurityManager._key = None

        mock_exists.side_effect = lambda p: p in (SecurityManager.KEY_FILE, SecurityManager.KEY_FILE_BAK)

        with (
            patch.object(
                SecurityManager,
                "_load_key_file",
                side_effect=[Exception("corrupt"), key_bytes],
            ),
            patch.object(SecurityManager, "_copy_file"),
        ):
            result = SecurityManager.get_key()
            assert result == key_bytes

    @patch("utils.security_utils.os.path.exists")
    def test_both_keys_corrupt_raises(self, mock_exists):
        SecurityManager._key = None
        mock_exists.return_value = True

        with patch.object(SecurityManager, "_load_key_file", side_effect=Exception("corrupt")):
            with pytest.raises(RuntimeError, match="CRITICAL"):
                SecurityManager.get_key()

    @patch("utils.security_utils.os.path.exists")
    def test_key_file_exists_but_unreadable_no_backup(self, mock_exists):
        SecurityManager._key = None

        mock_exists.side_effect = lambda p: p == SecurityManager.KEY_FILE

        with patch.object(SecurityManager, "_load_key_file", side_effect=Exception("unreadable")):
            with pytest.raises(RuntimeError, match="unreadable"):
                SecurityManager.get_key()


class TestSecurityManagerSalt:
    def setup_method(self):
        SecurityManager._key = None

    @patch("utils.security_utils.os.path.exists", return_value=True)
    def test_load_existing_salt(self, mock_exists):
        from unittest.mock import mock_open

        salt_content = b"existing_salt_16bytes"
        with (
            patch("builtins.open", mock_open(read_data=salt_content)),
            # 隔离文件系统 IO：os.makedirs 内部 mkdir 是真实调用，mock 的
            # path.exists(head) 会跳过父目录递归创建，USER_DATA_ROOT 父目录
            # 不存在时（如 CI）抛 FileNotFoundError，导致环境相关 flaky。
            patch("utils.security_utils.os.makedirs"),
        ):
            result = SecurityManager._get_or_create_salt()
            assert result == salt_content

    def test_create_new_salt_when_missing(self, tmp_path, monkeypatch):
        """salt 文件缺失 → 经受限原子写生成 32 字节 salt 并落盘。"""
        salt_path = tmp_path / ".secret.salt"
        monkeypatch.setattr("utils.security_utils._MACHINE_SALT_FILE", str(salt_path))
        with patch("utils.security_utils.secrets.token_bytes", return_value=b"n" * 32):
            salt = SecurityManager._get_or_create_salt()
        assert salt == b"n" * 32
        assert salt_path.read_bytes() == b"n" * 32


class TestSecurityManagerEncryptDecrypt:
    def setup_method(self):
        SecurityManager._key = None

    def test_encrypt_empty_string(self):
        result = SecurityManager.encrypt_data("")
        assert result == ""

    def test_decrypt_empty_string(self):
        result = SecurityManager.decrypt_data("")
        assert result == ""

    def test_encrypt_decrypt_roundtrip(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        real_key = AESGCM.generate_key(bit_length=256)
        SecurityManager._key = real_key

        with patch.object(SecurityManager, "get_key", return_value=real_key):
            encrypted = SecurityManager.encrypt_data("hello world")
            decrypted = SecurityManager.decrypt_data(encrypted)
            assert decrypted == "hello world"

    def test_decrypt_invalid_base64(self):
        SecurityManager._key = b"x" * 32
        with pytest.raises(DecryptionError, match="Invalid Base64"):
            SecurityManager.decrypt_data("!!!not-base64!!!")

    def test_decrypt_data_too_short(self):
        SecurityManager._key = b"x" * 32
        short_data = base64.b64encode(b"short").decode()
        with pytest.raises(DecryptionError, match="too short"):
            SecurityManager.decrypt_data(short_data)

    def test_encrypt_failure_raises_encryption_error(self):
        SecurityManager._key = b"x" * 32
        with patch.object(SecurityManager, "get_key", side_effect=Exception("key error")):
            with pytest.raises(EncryptionError, match="Encryption failed"):
                SecurityManager.encrypt_data("test")


class TestSecurityManagerSaveKey:
    def test_save_key_atomic_write(self, tmp_path, monkeypatch):
        key_file = tmp_path / ".secret.key"
        bak_file = tmp_path / ".secret.key.bak"
        monkeypatch.setattr(SecurityManager, "KEY_FILE", str(key_file))
        monkeypatch.setattr(SecurityManager, "KEY_FILE_BAK", str(bak_file))
        with patch("utils.security_utils._hide_file_windows"):
            SecurityManager._save_key(b"test_key_32bytes_long_enough!!!")
        assert key_file.exists()
        assert bak_file.exists()

    def test_save_key_cleanup_on_failure(self, tmp_path, monkeypatch):
        """受限原子写失败 → 临时文件被清理且异常向上传播。"""
        monkeypatch.setattr(SecurityManager, "KEY_FILE", str(tmp_path / ".secret.key"))
        monkeypatch.setattr(SecurityManager, "KEY_FILE_BAK", str(tmp_path / ".secret.key.bak"))
        with patch("utils.security_utils.os.fsync", side_effect=OSError("write error")):
            with pytest.raises(OSError, match="write error"):
                SecurityManager._save_key(b"test_key_32bytes_long_enough!!!")
        assert list(tmp_path.glob(".sec_*.tmp")) == []


class TestSecurityManagerCopyFile:
    def test_copy_file_success(self):
        with patch("utils.security_utils.shutil.copy2"):
            SecurityManager._copy_file("/src", "/dst")

    def test_copy_file_failure_logs_warning(self):
        with patch("utils.security_utils.shutil.copy2", side_effect=OSError("copy error")):
            SecurityManager._copy_file("/src", "/dst")


class TestDecryptionError:
    def test_is_exception(self):
        err = DecryptionError("test")
        assert isinstance(err, Exception)
        assert str(err) == "test"


class TestEncryptionError:
    def test_is_exception(self):
        err = EncryptionError("test")
        assert isinstance(err, Exception)
        assert str(err) == "test"

    def test_is_security_error(self):
        """EncryptionError must be a subclass of SecurityError so existing except SecurityError blocks still catch it"""
        from utils.security_utils import SecurityError

        err = EncryptionError("test")
        assert isinstance(err, SecurityError)


class TestLegacyMarker:
    def setup_method(self):
        SecurityManager._key = None

    @patch("utils.security_utils.os.path.exists")
    def test_ensure_legacy_marker_creates_file(self, mock_exists):
        mock_exists.return_value = False
        with (
            patch("builtins.open", MagicMock()) as mock_open,
            patch("utils.security_utils._hide_file_windows"),
        ):
            SecurityManager._ensure_legacy_marker()
            mock_open.assert_called_once()

    @patch("utils.security_utils.os.path.exists")
    def test_ensure_legacy_marker_skips_if_exists(self, mock_exists):
        mock_exists.return_value = True
        with patch("builtins.open", MagicMock()) as mock_open:
            SecurityManager._ensure_legacy_marker()
            mock_open.assert_not_called()

    @patch("utils.security_utils.os.path.exists")
    def test_legacy_marker_warning_when_key_missing(self, mock_exists):
        from utils.security_utils import _LEGACY_MARKER, SecurityError

        SecurityManager._key = None
        mock_exists.side_effect = lambda p: p == _LEGACY_MARKER

        with pytest.raises(SecurityError):
            SecurityManager.get_key()


class TestMigrateToDerivedKey:
    def setup_method(self):
        SecurityManager._key = None

    @patch("utils.security_utils.os.path.exists")
    def test_no_file_key_returns_true(self, mock_exists):
        mock_exists.return_value = False
        result = SecurityManager.migrate_to_derived_key()
        assert result is True

    @patch("utils.security_utils.os.path.exists")
    @patch("utils.security_utils.os.remove")
    def test_migration_saves_new_key_and_cleans_up(self, mock_remove, mock_exists):
        mock_exists.return_value = True
        with (
            patch.object(SecurityManager, "_load_key_file", return_value=b"x" * 32),
            patch.object(SecurityManager, "_get_or_create_salt", return_value=b"s" * 32),
            patch.object(SecurityManager, "_save_key"),
        ):
            result = SecurityManager.migrate_to_derived_key()
            assert result is True
            from utils.security_utils import _LEGACY_MARKER

            called_paths = [call.args[0] for call in mock_remove.call_args_list]
            assert _LEGACY_MARKER in called_paths
            assert SecurityManager.KEY_FILE_BAK in called_paths

    @patch("utils.security_utils.os.path.exists")
    def test_migration_fails_if_key_unreadable(self, mock_exists):
        mock_exists.return_value = True
        with patch.object(SecurityManager, "_load_key_file", side_effect=Exception("unreadable")):
            result = SecurityManager.migrate_to_derived_key()
            assert result is False


class TestPyInstallerSpecExcludesKeyFiles:
    """S-P1-4: Verify .spec file excludes sensitive key files from packaging."""

    def test_spec_has_key_exclusion_patterns(self):
        import os

        spec_path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "AStockScreener.spec")
        if not os.path.exists(spec_path):
            pytest.skip("AStockScreener.spec not found")
        with open(spec_path, encoding="utf-8") as f:
            content = f.read()
        assert "*.key" in content, "S-P1-4: .spec should exclude *.key files"
        assert "*.salt" in content, "S-P1-4: .spec should exclude *.salt files"

    def test_spec_datas_filtered(self):
        import os

        spec_path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "AStockScreener.spec")
        if not os.path.exists(spec_path):
            pytest.skip("AStockScreener.spec not found")
        with open(spec_path, encoding="utf-8") as f:
            content = f.read()
        assert "_key_patterns" in content, "S-P1-4: .spec should define _key_patterns for exclusion"
        assert "_datas_filtered" in content, "S-P1-4: .spec should filter datas list"

    def test_spec_binaries_filtered_and_no_project_walk(self):
        """B05: .spec 应对 binaries 列表执行 _key_patterns 过滤并赋值，且不应包含全仓 os.walk 死循环。"""
        import os

        spec_path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "AStockScreener.spec")
        if not os.path.exists(spec_path):
            pytest.skip("AStockScreener.spec not found")
        with open(spec_path, encoding="utf-8") as f:
            content = f.read()
        assert "_binaries_filtered" in content, "B05: .spec 应定义 _binaries_filtered"
        assert "binaries = _binaries_filtered" in content, "B05: .spec 应将过滤后的 _binaries_filtered 赋值给 binaries"
        assert "os.walk" not in content, "B05: .spec 不应包含全量 os.walk(project_root) 死代码"

    def test_spec_syntax_valid_and_upx_disabled(self):
        """B07: .spec 文件应为合法 Python AST，且禁用无差别 upx=True（交由 Inno Setup lzma2/ultra64 固实压缩）。"""
        import ast
        import os

        spec_path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "AStockScreener.spec")
        if not os.path.exists(spec_path):
            pytest.skip("AStockScreener.spec not found")
        with open(spec_path, encoding="utf-8") as f:
            content = f.read()
        ast.parse(content, filename="AStockScreener.spec")
        assert "upx=False" in content, "B07: .spec 中 EXE/COLLECT 应设置 upx=False"
        assert "upx=True" not in content, "B07: .spec 不应启用无差别 upx=True"


class TestSecurityError:
    """P0-7: SecurityError 异常类测试"""

    def test_security_error_is_exception(self):
        from utils.security_utils import SecurityError

        err = SecurityError()
        assert isinstance(err, Exception)

    def test_security_error_default_message(self):
        from utils.security_utils import SecurityError

        err = SecurityError()
        assert "keyring unavailable" in str(err) or "secure" in str(err).lower()
        assert "environment variable" in str(err).lower() or "env" in str(err).lower()

    def test_security_error_custom_message(self):
        from utils.security_utils import SecurityError

        err = SecurityError("custom error message")
        assert str(err) == "custom error message"


class TestSecurityManagerNoFallback:
    """P0-7: 禁止 PBKDF2 降级测试"""

    def setup_method(self):
        SecurityManager._key = None

    @patch("utils.security_utils.os.path.exists")
    def test_no_key_files_raises_security_error(self, mock_exists):
        """无密钥文件时抛出 SecurityError，而非静默降级到 PBKDF2"""
        from utils.security_utils import SecurityError

        mock_exists.side_effect = lambda p: False
        SecurityManager._key = None

        with pytest.raises(SecurityError):
            SecurityManager.get_key()

    @patch("utils.security_utils.os.path.exists")
    def test_legacy_marker_with_no_key_raises_security_error(self, mock_exists):
        """有 legacy 标记但无密钥文件时抛出 SecurityError"""
        from utils.security_utils import SecurityError, _LEGACY_MARKER

        SecurityManager._key = None
        mock_exists.side_effect = lambda p: p == _LEGACY_MARKER

        with pytest.raises(SecurityError):
            SecurityManager.get_key()

    @patch("utils.security_utils.os.path.exists")
    def test_encrypt_without_key_raises_encryption_error(self, mock_exists):
        """无密钥时 encrypt_data 抛出 EncryptionError（包装 SecurityError）"""
        from utils.security_utils import EncryptionError

        mock_exists.return_value = False
        SecurityManager._key = None

        with pytest.raises(EncryptionError, match="Encryption failed"):
            SecurityManager.encrypt_data("secret_data")

    @patch("utils.security_utils.os.path.exists")
    def test_decrypt_without_key_raises_decryption_error(self, mock_exists):
        """无密钥时 decrypt_data 抛出 DecryptionError（包装 SecurityError）"""
        from utils.security_utils import DecryptionError

        mock_exists.return_value = False
        SecurityManager._key = None

        fake_encrypted = base64.b64encode(b"x" * 28).decode()

        with pytest.raises(DecryptionError, match="Decryption failed"):
            SecurityManager.decrypt_data(fake_encrypted)


class TestHasLegacyEncryptedData:
    """P0-7: 检测 legacy 加密数据测试"""

    @patch("utils.security_utils.os.path.exists")
    def test_returns_true_when_legacy_marker_exists(self, mock_exists):
        from utils.security_utils import _LEGACY_MARKER

        mock_exists.side_effect = lambda p: p == _LEGACY_MARKER
        result = SecurityManager.has_legacy_encrypted_data()
        assert result is True

    @patch("utils.security_utils.os.path.exists")
    def test_returns_false_when_no_legacy_marker(self, mock_exists):
        mock_exists.return_value = False
        result = SecurityManager.has_legacy_encrypted_data()
        assert result is False


class TestHasLegacyKeyFiles:
    """F3（检视 06）：legacy 明文密钥文件检测"""

    def setup_method(self):
        SecurityManager._key = None

    @patch("utils.security_utils.os.path.exists")
    def test_true_when_key_file_exists(self, mock_exists):
        mock_exists.side_effect = lambda p: p == SecurityManager.KEY_FILE
        assert SecurityManager.has_legacy_key_files() is True

    @patch("utils.security_utils.os.path.exists")
    def test_true_when_backup_exists(self, mock_exists):
        mock_exists.side_effect = lambda p: p == SecurityManager.KEY_FILE_BAK
        assert SecurityManager.has_legacy_key_files() is True

    @patch("utils.security_utils.os.path.exists")
    def test_false_when_no_key_files(self, mock_exists):
        mock_exists.return_value = False
        assert SecurityManager.has_legacy_key_files() is False

    @patch("utils.security_utils.os.path.exists")
    def test_false_when_only_legacy_marker(self, mock_exists):
        from utils.security_utils import _LEGACY_MARKER

        mock_exists.side_effect = lambda p: p == _LEGACY_MARKER
        assert SecurityManager.has_legacy_key_files() is False


class TestPurgeLegacyKeyFiles:
    """F3（检视 06）：legacy 明文密钥文件删除（效果断言）。

    所有测试把 KEY_FILE / KEY_FILE_BAK / 模块级 _LEGACY_MARKER / USER_DATA_ROOT
    重定向到 tmp_path 合成目录，绝不允许落到真实用户数据目录（D01-06 起 purge
    会写 ``.secret.migrated`` 标记，若 USER_DATA_ROOT 未重定向会污染真实目录）；
    _key 缓存用 monkeypatch 注入非空哨兵并在用例结束后自动恢复（R7）。
    """

    def setup_method(self):
        SecurityManager._key = None

    @staticmethod
    def _redirect_legacy_paths(monkeypatch, tmp_path, *, key=False, bak=False, marker=False):
        paths = {
            "key": tmp_path / ".secret.key",
            "bak": tmp_path / ".secret.key.bak",
            "marker": tmp_path / ".secret.legacy",
        }
        for name, present in (("key", key), ("bak", bak), ("marker", marker)):
            if present:
                paths[name].write_bytes(b"placeholder")
        monkeypatch.setattr(SecurityManager, "KEY_FILE", str(paths["key"]))
        monkeypatch.setattr(SecurityManager, "KEY_FILE_BAK", str(paths["bak"]))
        monkeypatch.setattr("utils.security_utils._LEGACY_MARKER", str(paths["marker"]))
        monkeypatch.setattr("utils.security_utils.USER_DATA_ROOT", str(tmp_path))
        return paths

    def test_purge_removes_all_files_and_clears_cache(self, tmp_path, monkeypatch):
        """三项均存在 → 三项都被删除、返回 True、内存缓存清空。"""
        paths = self._redirect_legacy_paths(monkeypatch, tmp_path, key=True, bak=True, marker=True)
        monkeypatch.setattr(SecurityManager, "_key", b"synthetic-in-memory-key")

        removed = SecurityManager.purge_legacy_key_files()

        assert removed is True
        assert not paths["key"].exists()
        assert not paths["bak"].exists()
        assert not paths["marker"].exists()
        assert SecurityManager._key is None

    def test_purge_only_backup_removes_backup_and_returns_true(self, tmp_path, monkeypatch):
        """仅备份存在 → 删除备份并返回 True。"""
        paths = self._redirect_legacy_paths(monkeypatch, tmp_path, bak=True)
        monkeypatch.setattr(SecurityManager, "_key", b"synthetic-in-memory-key")

        removed = SecurityManager.purge_legacy_key_files()

        assert removed is True
        assert not paths["bak"].exists()
        assert not paths["key"].exists()
        assert not paths["marker"].exists()
        assert SecurityManager._key is None

    def test_purge_only_marker_removes_marker_and_returns_true(self, tmp_path, monkeypatch):
        """仅 legacy marker 存在 → 删除 marker 并返回 True。"""
        paths = self._redirect_legacy_paths(monkeypatch, tmp_path, marker=True)
        monkeypatch.setattr(SecurityManager, "_key", b"synthetic-in-memory-key")

        removed = SecurityManager.purge_legacy_key_files()

        assert removed is True
        assert not paths["marker"].exists()
        assert not paths["key"].exists()
        assert not paths["bak"].exists()
        assert SecurityManager._key is None

    def test_purge_primary_permission_error_removes_rest_and_returns_true(self, tmp_path, monkeypatch):
        """主 key 删除被拒 → 保留主 key，备份/marker 仍被删除，返回 True。"""
        paths = self._redirect_legacy_paths(monkeypatch, tmp_path, key=True, bak=True, marker=True)
        monkeypatch.setattr(SecurityManager, "_key", b"synthetic-in-memory-key")
        real_remove = os.remove

        def _selective_remove(path):
            if path == str(paths["key"]):
                raise PermissionError("synthetic permission denied")
            real_remove(path)

        monkeypatch.setattr("utils.security_utils.os.remove", _selective_remove)

        removed = SecurityManager.purge_legacy_key_files()

        assert removed is True
        assert paths["key"].exists()
        assert not paths["bak"].exists()
        assert not paths["marker"].exists()
        assert SecurityManager._key is None

    def test_purge_all_removals_denied_returns_false(self, tmp_path, monkeypatch):
        """三项删除全部被拒 → 文件全部保留、返回 False、缓存仍清空。"""
        paths = self._redirect_legacy_paths(monkeypatch, tmp_path, key=True, bak=True, marker=True)
        monkeypatch.setattr(SecurityManager, "_key", b"synthetic-in-memory-key")

        def _denied_remove(_path):
            raise PermissionError("synthetic permission denied")

        monkeypatch.setattr("utils.security_utils.os.remove", _denied_remove)

        removed = SecurityManager.purge_legacy_key_files()

        assert removed is False
        assert paths["key"].exists()
        assert paths["bak"].exists()
        assert paths["marker"].exists()
        assert SecurityManager._key is None

    def test_purge_no_files_returns_false(self, tmp_path, monkeypatch):
        """三项均不存在 → 返回 False、缓存清空。"""
        paths = self._redirect_legacy_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(SecurityManager, "_key", b"synthetic-in-memory-key")

        removed = SecurityManager.purge_legacy_key_files()

        assert removed is False
        assert not paths["key"].exists()
        assert not paths["bak"].exists()
        assert not paths["marker"].exists()
        assert SecurityManager._key is None

    def test_purge_writes_migration_done_marker(self, tmp_path, monkeypatch):
        """D01-06：清理成功后写迁移标记，阻断下次导入从 APP_ROOT 复活明文密钥。"""
        self._redirect_legacy_paths(monkeypatch, tmp_path, key=True, bak=True)
        monkeypatch.setattr(SecurityManager, "_key", b"synthetic-in-memory-key")

        assert SecurityManager.purge_legacy_key_files() is True
        assert (tmp_path / ".secret.migrated").exists()

    def test_purge_aborts_without_deleting_when_marker_write_fails(self, tmp_path, monkeypatch):
        """D01-06 fail-closed：标记写失败即放弃删除，明文密钥保留（避免复活窗口）。"""
        paths = self._redirect_legacy_paths(monkeypatch, tmp_path, key=True, bak=True)
        monkeypatch.setattr(SecurityManager, "_key", b"synthetic-in-memory-key")

        def _failing_write(_target, _data):
            raise OSError("synthetic marker write failure")

        monkeypatch.setattr("utils.security_utils._write_restricted_atomic", _failing_write)

        assert SecurityManager.purge_legacy_key_files() is False
        assert paths["key"].exists()
        assert paths["bak"].exists()
        assert SecurityManager._key == b"synthetic-in-memory-key"

    def test_purge_noop_does_not_write_migration_marker(self, tmp_path, monkeypatch):
        """无 legacy 文件可清理 → 不写迁移标记（标记语义只表达「已处理旧位置迁移」）。"""
        self._redirect_legacy_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(SecurityManager, "_key", b"synthetic-in-memory-key")

        assert SecurityManager.purge_legacy_key_files() is False
        assert not (tmp_path / ".secret.migrated").exists()

    def test_purge_blocks_concurrent_key_recovery(self, tmp_path, monkeypatch):
        """D01-08：purge 全程持 _key_lock，删除期间并发 get_key 不得从备份复活明文密钥。"""
        paths = self._redirect_legacy_paths(monkeypatch, tmp_path, key=True, bak=True, marker=True)
        valid_key = b"k" * 32
        paths["key"].write_bytes(base64.b64encode(valid_key))
        paths["bak"].write_bytes(base64.b64encode(valid_key))
        monkeypatch.setattr(SecurityManager, "_key", None)

        lock_states: list[bool] = []
        errors: list[Exception] = []
        worker_done = threading.Event()
        real_remove = os.remove

        def _worker():
            try:
                SecurityManager.get_key()
            except Exception as e:  # noqa: BLE001
                errors.append(e)
            finally:
                worker_done.set()

        def _hooked_remove(path):
            lock_states.append(SecurityManager._key_lock.locked())
            if path == str(paths["bak"]):
                threading.Thread(target=_worker, daemon=True).start()
                # 给并发 get_key 推进窗口：未持锁时会在此期间从备份恢复密钥。
                time.sleep(0.05)
            real_remove(path)

        monkeypatch.setattr("utils.security_utils.os.remove", _hooked_remove)

        removed = SecurityManager.purge_legacy_key_files()

        assert worker_done.wait(5.0) is True
        assert removed is True
        assert not paths["key"].exists()
        assert not paths["bak"].exists()
        assert not paths["marker"].exists()
        assert SecurityManager._key is None
        assert lock_states == [True, True, True]
        assert len(errors) == 1
        assert isinstance(errors[0], SecurityError)


class TestStaleLegacyKeyCache:
    """D02-F01：legacy 密钥文件被其他进程清理后，本进程不得继续使用陈旧内存 key。

    清理只在清理方进程内把 ``_key`` 置 None；其他常驻进程若继续用缓存 key 加密，
    会产出失去密钥的密文（跨进程数据丢失）。因此 ``get_key`` 必须在密钥文件消失
    时丢弃缓存并 fail-closed。
    """

    def setup_method(self):
        SecurityManager._key = None

    @staticmethod
    def _redirect_key_paths(monkeypatch, tmp_path):
        monkeypatch.setattr(SecurityManager, "KEY_FILE", str(tmp_path / ".secret.key"))
        monkeypatch.setattr(SecurityManager, "KEY_FILE_BAK", str(tmp_path / ".secret.key.bak"))

    def test_cached_key_kept_while_key_file_exists(self, tmp_path, monkeypatch):
        """密钥文件仍在 → 返回缓存 key，不丢弃。"""
        self._redirect_key_paths(monkeypatch, tmp_path)
        (tmp_path / ".secret.key").write_bytes(b"placeholder")
        monkeypatch.setattr(SecurityManager, "_key", b"synthetic-cached-key")

        assert SecurityManager.get_key() == b"synthetic-cached-key"
        assert SecurityManager._key == b"synthetic-cached-key"

    def test_cached_key_dropped_after_files_removed(self, tmp_path, monkeypatch):
        """密钥文件（主/备）均被删除 → 丢弃缓存并抛 SecurityError（不静默重建）。"""
        from utils.security_utils import SecurityError

        self._redirect_key_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(SecurityManager, "_key", b"synthetic-cached-key")

        with pytest.raises(SecurityError):
            SecurityManager.get_key()
        assert SecurityManager._key is None

    def test_encrypt_refuses_stale_cached_key(self, tmp_path, monkeypatch):
        """文件消失后的加密请求失败，而不是用陈旧 key 产出无法解密的密文。"""
        self._redirect_key_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(SecurityManager, "_key", b"synthetic-cached-key")

        with pytest.raises(EncryptionError):
            SecurityManager.encrypt_data("synthetic-plaintext")
        assert SecurityManager._key is None


# ============================================================================
# 以下为 Task 5.2 补充测试：覆盖 security_utils.py 剩余路径，目标覆盖率 ≥80%
# ============================================================================


class TestMachineFingerprintPlatforms:
    """覆盖 _get_machine_fingerprint 在不同平台的输出组合"""

    def test_windows_platform_components(self):
        """Windows 平台：使用 USERNAME 环境变量（模拟无 getuid）"""
        _real_hasattr = hasattr

        def _mock_hasattr(obj, name):
            if name == "getuid":
                return False  # 模拟 Windows 无 getuid
            return _real_hasattr(obj, name)

        with (
            patch("builtins.hasattr", side_effect=_mock_hasattr),
            patch("utils.security_utils.platform.node", return_value="WIN-PC"),
            patch("utils.security_utils.platform.system", return_value="Windows"),
            patch("utils.security_utils.platform.machine", return_value="AMD64"),
            patch.dict("os.environ", {"USERNAME": "alice"}, clear=False),
        ):
            fp = _get_machine_fingerprint()
            assert b"WIN-PC" in fp
            assert b"Windows" in fp
            assert b"AMD64" in fp
            assert b"alice" in fp

    def test_linux_platform_with_getuid(self):
        """Linux 平台：使用 os.getuid()"""
        with (
            patch("utils.security_utils.platform.node", return_value="linux-host"),
            patch("utils.security_utils.platform.system", return_value="Linux"),
            patch("utils.security_utils.platform.machine", return_value="x86_64"),
            patch("utils.security_utils.os.getuid", return_value=1000, create=True),
        ):
            fp = _get_machine_fingerprint()
            assert b"linux-host" in fp
            assert b"Linux" in fp
            assert b"x86_64" in fp
            assert b"1000" in fp

    def test_macos_platform_with_getuid(self):
        """macOS 平台：使用 os.getuid()"""
        with (
            patch("utils.security_utils.platform.node", return_value="macbook"),
            patch("utils.security_utils.platform.system", return_value="Darwin"),
            patch("utils.security_utils.platform.machine", return_value="arm64"),
            patch("utils.security_utils.os.getuid", return_value=501, create=True),
        ):
            fp = _get_machine_fingerprint()
            assert b"macbook" in fp
            assert b"Darwin" in fp
            assert b"arm64" in fp
            assert b"501" in fp

    def test_fallback_when_username_missing(self):
        """Windows 上 USERNAME 缺失时回退到 'unknown'"""
        _real_hasattr = hasattr

        def _mock_hasattr(obj, name):
            if name == "getuid":
                return False
            return _real_hasattr(obj, name)

        with (
            patch("builtins.hasattr", side_effect=_mock_hasattr),
            patch("utils.security_utils.platform.node", return_value="node"),
            patch("utils.security_utils.platform.system", return_value="Windows"),
            patch("utils.security_utils.platform.machine", return_value="AMD64"),
            patch.dict("os.environ", {}, clear=True),
        ):
            fp = _get_machine_fingerprint()
            assert b"unknown" in fp


class TestDeriveKeyPbkdf2Params:
    """覆盖 _derive_key_from_machine 的 PBKDF2 参数与组合"""

    def test_pbkdf2_iteration_count_and_dklen(self):
        """验证 PBKDF2 使用 600_000 次迭代、sha256、dklen=32"""
        with patch("utils.security_utils.hashlib.pbkdf2_hmac") as mock_pbkdf2:
            mock_pbkdf2.return_value = b"k" * 32
            salt = b"a" * 32
            _derive_key_from_machine(salt)
            call = mock_pbkdf2.call_args
            assert call.args[0] == "sha256"
            assert call.kwargs["iterations"] == 600_000
            assert call.kwargs["dklen"] == 32

    def test_salt_and_fingerprint_passed_to_pbkdf2(self):
        """验证 salt 与 fingerprint 正确组合传入 PBKDF2"""
        fingerprint = b"machine|fingerprint"
        salt = b"s" * 32
        with (
            patch(
                "utils.security_utils._get_machine_fingerprint",
                return_value=fingerprint,
            ),
            patch("utils.security_utils.hashlib.pbkdf2_hmac") as mock_pbkdf2,
        ):
            mock_pbkdf2.return_value = b"k" * 32
            _derive_key_from_machine(salt)
            call = mock_pbkdf2.call_args
            assert call.args[1] == fingerprint  # password
            assert call.args[2] == salt  # salt


class TestHideFileWindowsFailure:
    """覆盖 _hide_file_windows 在 Windows 上调用失败容错"""

    def test_windows_set_file_attributes_returns_false(self):
        """SetFileAttributesW 返回 False 时记录 debug 日志，不抛出"""
        mock_kernel32 = MagicMock()
        mock_kernel32.SetFileAttributesW.return_value = False
        with (
            patch("utils.security_utils.os.name", "nt"),
            patch("ctypes.windll", create=True) as mock_windll,
        ):
            mock_windll.kernel32 = mock_kernel32
            _hide_file_windows("C:\\test\\file.key")
            mock_kernel32.SetFileAttributesW.assert_called_once()

    def test_windows_ctypes_exception_handled(self):
        """ctypes 调用抛出异常时容错处理，不向外传播"""
        mock_kernel32 = MagicMock()
        mock_kernel32.SetFileAttributesW.side_effect = OSError("access denied")
        with (
            patch("utils.security_utils.os.name", "nt"),
            patch("ctypes.windll", create=True) as mock_windll,
        ):
            mock_windll.kernel32 = mock_kernel32
            # 不应抛出
            _hide_file_windows("C:\\test\\file.key")


class TestSecurityManagerGetKeyConcurrency:
    """覆盖 get_key 并发调用时的 _key_lock 保护与多次缓存"""

    def setup_method(self):
        SecurityManager._key = None

    @patch("utils.security_utils.os.path.exists")
    def test_concurrent_get_key_calls_only_one_inner(self, mock_exists):
        """并发调用时 _get_key_inner 只被调用一次（双重检查锁）"""
        import threading
        import time

        mock_exists.side_effect = lambda p: p == SecurityManager.KEY_FILE
        key_bytes = b"key_32bytes_long_enough_for_aes!!!"

        def slow_inner():
            time.sleep(0.05)
            # 模拟真实 _get_key_inner 的副作用：设置 _key 缓存
            SecurityManager._key = key_bytes
            return key_bytes

        with (
            patch.object(SecurityManager, "_load_key_file", return_value=key_bytes),
            patch.object(SecurityManager, "_copy_file"),
            patch.object(SecurityManager, "_get_key_inner", side_effect=slow_inner) as mock_inner,
        ):
            results: list[bytes] = []
            threads: list[threading.Thread] = []

            def worker():
                results.append(SecurityManager.get_key())

            for _ in range(5):
                t = threading.Thread(target=worker)
                threads.append(t)
                t.start()

            for t in threads:
                t.join()

            assert all(r == key_bytes for r in results)
            assert mock_inner.call_count == 1

    @patch("utils.security_utils.os.path.exists")
    def test_multiple_sequential_calls_return_cached(self, mock_exists):
        """多次顺序调用返回同一缓存值"""
        mock_exists.side_effect = lambda p: p == SecurityManager.KEY_FILE
        key_bytes = b"cached_key_32bytes_long_enough!!"
        with (
            patch.object(SecurityManager, "_load_key_file", return_value=key_bytes) as mock_load,
            patch.object(SecurityManager, "_copy_file"),
        ):
            r1 = SecurityManager.get_key()
            r2 = SecurityManager.get_key()
            r3 = SecurityManager.get_key()
            assert r1 == r2 == r3 == key_bytes
            # _load_key_file 只应被调用一次（缓存生效）
            assert mock_load.call_count == 1


class TestGetKeyInnerBackupScenarios:
    """覆盖 _get_key_inner 的备份恢复与一致性场景"""

    def setup_method(self):
        SecurityManager._key = None

    @patch("utils.security_utils.os.path.exists")
    def test_key_file_missing_but_backup_exists_recovers(self, mock_exists):
        """KEY_FILE 不存在但 KEY_FILE_BAK 存在 → 从备份恢复"""
        backup_key = b"backup_key_32bytes_long_enough!!"
        SecurityManager._key = None
        mock_exists.side_effect = lambda p: p == SecurityManager.KEY_FILE_BAK

        with (
            patch.object(SecurityManager, "_load_key_file", return_value=backup_key) as mock_load,
            patch.object(SecurityManager, "_copy_file") as mock_copy,
            patch("utils.security_utils._hide_file_windows"),
        ):
            result = SecurityManager.get_key()
            assert result == backup_key
            mock_load.assert_called_once_with(SecurityManager.KEY_FILE_BAK)
            mock_copy.assert_called_once_with(SecurityManager.KEY_FILE_BAK, SecurityManager.KEY_FILE)

    @patch("utils.security_utils.os.path.exists")
    def test_both_files_consistent_loads_primary(self, mock_exists):
        """两者都存在且内容一致 → 从 KEY_FILE 加载"""
        key = b"consistent_key_32bytes_long_!!"
        SecurityManager._key = None
        mock_exists.side_effect = lambda p: p in (SecurityManager.KEY_FILE, SecurityManager.KEY_FILE_BAK)

        with (
            patch.object(SecurityManager, "_load_key_file", return_value=key) as mock_load,
            patch.object(SecurityManager, "_copy_file"),
        ):
            result = SecurityManager.get_key()
            assert result == key
            mock_load.assert_called_once_with(SecurityManager.KEY_FILE)

    @patch("utils.security_utils.os.path.exists")
    def test_primary_corrupt_recovers_from_backup(self, mock_exists):
        """两者都存在但主文件损坏 → 从备份恢复"""
        backup_key = b"backup_key_32bytes_long_enough!!"
        SecurityManager._key = None
        mock_exists.side_effect = lambda p: p in (SecurityManager.KEY_FILE, SecurityManager.KEY_FILE_BAK)

        with (
            patch.object(
                SecurityManager,
                "_load_key_file",
                side_effect=[Exception("primary corrupt"), backup_key],
            ) as mock_load,
            patch.object(SecurityManager, "_copy_file"),
            patch("utils.security_utils._hide_file_windows"),
        ):
            result = SecurityManager.get_key()
            assert result == backup_key
            assert mock_load.call_count == 2


class TestMigrateToDerivedKeyRollback:
    """覆盖 migrate_to_derived_key 迁移失败回滚"""

    def setup_method(self):
        SecurityManager._key = None

    @patch("utils.security_utils.os.path.exists")
    def test_migration_rollback_on_save_failure(self, mock_exists):
        """_save_key 失败时返回 False 且 _key 未切换"""
        mock_exists.return_value = True
        with (
            patch.object(SecurityManager, "_load_key_file", return_value=b"x" * 32),
            patch.object(SecurityManager, "_get_or_create_salt", return_value=b"s" * 32),
            patch.object(SecurityManager, "_save_key", side_effect=OSError("disk full")),
        ):
            result = SecurityManager.migrate_to_derived_key()
            assert result is False
            assert SecurityManager._key is None

    @patch("utils.security_utils.os.path.exists")
    @patch("utils.security_utils.os.remove")
    def test_migration_with_custom_decrypt_encrypt_funcs(self, mock_remove, mock_exists):
        """提供 decrypt_fn/encrypt_fn 时迁移仍成功（调用方负责 re-encrypt）"""
        mock_exists.return_value = True

        def decrypt_fn(value):
            return f"plain_{value}"

        def encrypt_fn(value):
            return f"enc_{value}"

        with (
            patch.object(SecurityManager, "_load_key_file", return_value=b"x" * 32),
            patch.object(SecurityManager, "_get_or_create_salt", return_value=b"s" * 32),
            patch.object(SecurityManager, "_save_key"),
        ):
            result = SecurityManager.migrate_to_derived_key(
                decrypt_fn=decrypt_fn,
                encrypt_fn=encrypt_fn,
            )
            assert result is True


class TestGetOrCreateSaltCorrupted:
    """覆盖 _get_or_create_salt 文件损坏重新创建路径"""

    def setup_method(self):
        SecurityManager._key = None

    def test_short_salt_regenerates(self, tmp_path, monkeypatch):
        """salt 文件内容过短（<16 bytes）→ 重新生成"""
        salt_path = tmp_path / ".secret.salt"
        salt_path.write_bytes(b"short")
        monkeypatch.setattr("utils.security_utils._MACHINE_SALT_FILE", str(salt_path))
        with patch("utils.security_utils.secrets.token_bytes", return_value=b"n" * 32):
            salt = SecurityManager._get_or_create_salt()
        assert salt == b"n" * 32
        assert salt_path.read_bytes() == b"n" * 32

    def test_salt_read_oserror_regenerates(self, tmp_path, monkeypatch):
        """salt 文件读取 OSError → 重新生成"""
        salt_path = tmp_path / ".secret.salt"
        salt_path.write_bytes(b"s" * 32)
        monkeypatch.setattr("utils.security_utils._MACHINE_SALT_FILE", str(salt_path))
        real_open = open

        def open_side_effect(path, mode="r", *args, **kwargs):
            if "rb" in str(mode):
                raise OSError("io error")
            return real_open(path, mode, *args, **kwargs)

        with (
            patch("builtins.open", side_effect=open_side_effect),
            patch("utils.security_utils.secrets.token_bytes", return_value=b"m" * 32),
        ):
            salt = SecurityManager._get_or_create_salt()
        assert salt == b"m" * 32
        assert salt_path.read_bytes() == b"m" * 32


class TestLoadKeyFile:
    """覆盖 _load_key_file 三种状态：不存在/损坏/有效"""

    def test_load_valid_key_file(self, tmp_path):
        """文件存在且有效 → 返回解码后的 key"""
        key = b"a" * 32
        key_file = tmp_path / "key"
        key_file.write_bytes(base64.b64encode(key))
        result = SecurityManager._load_key_file(str(key_file))
        assert result == key

    def test_load_empty_key_file_raises_value_error(self, tmp_path):
        """文件存在但为空 → 抛出 ValueError"""
        key_file = tmp_path / "empty"
        key_file.write_bytes(b"")
        with pytest.raises(ValueError, match="empty"):
            SecurityManager._load_key_file(str(key_file))

    def test_load_corrupt_key_file_raises(self, tmp_path):
        """文件存在但内容非合法 base64 → 抛出 binascii.Error"""
        import binascii

        key_file = tmp_path / "corrupt"
        key_file.write_bytes(b"!!!not base64!!!")
        with pytest.raises((binascii.Error, ValueError)):
            SecurityManager._load_key_file(str(key_file))

    def test_load_nonexistent_file_raises(self, tmp_path):
        """文件不存在 → FileNotFoundError"""
        key_file = tmp_path / "missing"
        with pytest.raises(FileNotFoundError):
            SecurityManager._load_key_file(str(key_file))


class TestSaveKeyBackup:
    """覆盖 _save_key 同步备份到 KEY_FILE_BAK"""

    def test_save_key_writes_main_and_backup(self, tmp_path):
        """_save_key 应同时写入 KEY_FILE 与 KEY_FILE_BAK，内容一致"""
        key = b"k" * 32
        key_file = tmp_path / "key"
        bak_file = tmp_path / "key.bak"

        with (
            patch.object(SecurityManager, "KEY_FILE", str(key_file)),
            patch.object(SecurityManager, "KEY_FILE_BAK", str(bak_file)),
            patch("utils.security_utils._hide_file_windows"),
        ):
            SecurityManager._save_key(key)
            assert key_file.exists()
            assert bak_file.exists()
            assert key_file.read_bytes() == bak_file.read_bytes()
            assert key_file.read_bytes() == base64.b64encode(key)


class TestCopyFileErrors:
    """覆盖 _copy_file 错误场景：源不存在/目标目录不存在"""

    def test_copy_nonexistent_source_no_raise(self, tmp_path):
        """源文件不存在 → 内部捕获，不向外抛出"""
        src = tmp_path / "nonexistent"
        dst = tmp_path / "dst"
        SecurityManager._copy_file(str(src), str(dst))

    def test_copy_to_nonexistent_destination_dir_no_raise(self, tmp_path):
        """目标目录不存在 → 内部捕获，不向外抛出"""
        src = tmp_path / "src"
        src.write_bytes(b"data")
        dst = tmp_path / "nonexistent_dir" / "dst"
        SecurityManager._copy_file(str(src), str(dst))


class TestRestrictedAtomicWrite:
    """D01-08：受限原子写（POSIX 创建即 0o600，无固定 .tmp 名冲突）。"""

    @pytest.mark.skipif(os.name == "nt", reason="POSIX 权限语义在 Windows 上不适用")
    def test_saved_key_and_backup_are_owner_only(self, tmp_path, monkeypatch):
        key_file = tmp_path / ".secret.key"
        bak_file = tmp_path / ".secret.key.bak"
        monkeypatch.setattr(SecurityManager, "KEY_FILE", str(key_file))
        monkeypatch.setattr(SecurityManager, "KEY_FILE_BAK", str(bak_file))
        with patch("utils.security_utils._hide_file_windows"):
            SecurityManager._save_key(b"k" * 32)
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(bak_file.stat().st_mode) == 0o600
        assert list(tmp_path.glob(".sec_*.tmp")) == []

    @pytest.mark.skipif(os.name == "nt", reason="POSIX 权限语义在 Windows 上不适用")
    def test_saved_salt_is_owner_only(self, tmp_path, monkeypatch):
        salt_path = tmp_path / ".secret.salt"
        monkeypatch.setattr("utils.security_utils._MACHINE_SALT_FILE", str(salt_path))
        with patch("utils.security_utils._hide_file_windows"):
            salt = SecurityManager._get_or_create_salt()
        assert len(salt) == 32
        assert stat.S_IMODE(salt_path.stat().st_mode) == 0o600
        assert list(tmp_path.glob(".sec_*.tmp")) == []


class TestEncryptDecryptAdditional:
    """覆盖 encrypt_data/decrypt_data 额外场景"""

    def setup_method(self):
        SecurityManager._key = None

    def test_encrypt_none_returns_empty(self):
        """data=None → 返回空字符串"""
        assert SecurityManager.encrypt_data(None) == ""

    def test_decrypt_none_returns_empty(self):
        """data=None → 返回空字符串"""
        assert SecurityManager.decrypt_data(None) == ""

    def test_large_data_roundtrip(self):
        """大数据往返测试（AESGCM 单次加密，验证非分块也能处理大数据）"""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        real_key = AESGCM.generate_key(bit_length=256)
        SecurityManager._key = real_key
        large_data = "A" * 100_000  # 100KB
        with patch.object(SecurityManager, "get_key", return_value=real_key):
            encrypted = SecurityManager.encrypt_data(large_data)
            decrypted = SecurityManager.decrypt_data(encrypted)
            assert decrypted == large_data

    def test_decrypt_with_wrong_key_raises_decryption_error(self):
        """密钥不匹配 → DecryptionError"""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key1 = AESGCM.generate_key(bit_length=256)
        key2 = AESGCM.generate_key(bit_length=256)
        SecurityManager._key = key1

        with patch.object(SecurityManager, "get_key", return_value=key1):
            encrypted = SecurityManager.encrypt_data("secret")

        SecurityManager._key = key2
        with patch.object(SecurityManager, "get_key", return_value=key2):
            with pytest.raises(DecryptionError):
                SecurityManager.decrypt_data(encrypted)

    def test_decrypt_tampered_ciphertext_raises(self):
        """密文被篡改 → DecryptionError"""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        real_key = AESGCM.generate_key(bit_length=256)
        SecurityManager._key = real_key

        with patch.object(SecurityManager, "get_key", return_value=real_key):
            encrypted = SecurityManager.encrypt_data("secret")
            # 篡改末尾 4 个字符
            corrupted = encrypted[:-4] + "AAAA"
            with pytest.raises(DecryptionError):
                SecurityManager.decrypt_data(corrupted)


class TestEnsureLegacyMarkerFailure:
    """覆盖 _ensure_legacy_marker 创建失败容错"""

    def setup_method(self):
        SecurityManager._key = None

    @patch("utils.security_utils.os.path.exists", return_value=False)
    def test_create_marker_oserror_no_raise(self, mock_exists):
        """创建 marker 失败（OSError）→ 记录 debug，不抛出"""
        with (
            patch("builtins.open", side_effect=OSError("permission denied")),
            patch("utils.security_utils.logger") as mock_logger,
        ):
            SecurityManager._ensure_legacy_marker()
            mock_logger.debug.assert_called()

    @patch("utils.security_utils.os.path.exists", return_value=False)
    def test_create_marker_permission_error_no_raise(self, mock_exists):
        """创建 marker 失败（PermissionError）→ 记录 debug，不抛出"""
        with (
            patch("builtins.open", side_effect=PermissionError("denied")),
            patch("utils.security_utils._hide_file_windows"),
        ):
            SecurityManager._ensure_legacy_marker()


class TestNoSensitiveDataInLogs:
    """R9 守卫：验证密钥/明文不被日志打印"""

    def setup_method(self):
        SecurityManager._key = None

    def test_encrypt_failure_does_not_log_plaintext(self):
        """加密失败时日志参数不含明文"""
        plaintext = "super_secret_value_12345"
        with (
            patch.object(SecurityManager, "get_key", side_effect=Exception("key error")),
            patch("utils.security_utils.logger") as mock_logger,
        ):
            with pytest.raises(EncryptionError):
                SecurityManager.encrypt_data(plaintext)
            for call in (
                mock_logger.error.call_args_list
                + mock_logger.warning.call_args_list
                + mock_logger.critical.call_args_list
            ):
                for arg in call.args:
                    assert plaintext not in str(arg), f"R9 违反：日志中包含明文 plaintext: {arg}"

    def test_decrypt_failure_does_not_log_key(self):
        """解密失败时日志参数不含密钥 hex"""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        real_key = AESGCM.generate_key(bit_length=256)
        SecurityManager._key = real_key
        key_hex = real_key.hex()
        bad_data = base64.b64encode(b"x" * 28).decode()

        with (
            patch.object(SecurityManager, "get_key", return_value=real_key),
            patch("utils.security_utils.logger") as mock_logger,
        ):
            with pytest.raises(DecryptionError):
                SecurityManager.decrypt_data(bad_data)
            for call in (
                mock_logger.error.call_args_list
                + mock_logger.warning.call_args_list
                + mock_logger.critical.call_args_list
            ):
                for arg in call.args:
                    assert key_hex not in str(arg), f"R9 违反：日志中包含密钥 hex: {arg}"


class TestNoHardcodedSecrets:
    """R10 守卫：验证源码无硬编码密钥/密码模式"""

    def test_source_has_no_hardcoded_api_key_pattern(self):
        """源码不应包含 api_key = "xxx" 等硬编码模式"""
        import re
        import utils.security_utils as sec_mod

        with open(sec_mod.__file__, encoding="utf-8") as f:
            content = f.read()
        patterns = [
            r'api_key\s*=\s*["\'][a-zA-Z0-9]{8,}["\']',
            r'password\s*=\s*["\'][a-zA-Z0-9]{8,}["\']',
            r'db_password\s*=\s*["\'][a-zA-Z0-9]{8,}["\']',
        ]
        for pattern in patterns:
            matches = re.findall(pattern, content)
            assert matches == [], f"R10 违反：发现硬编码密钥模式 {matches}"


class TestKeyFilePathFromConfig:
    """R9/R10 守卫：KEY_FILE 等路径应从 USER_DATA_ROOT 派生，不硬编码绝对路径"""

    def test_key_file_paths_derived_from_user_data_root(self):
        """KEY_FILE / KEY_FILE_BAK / _MACHINE_SALT_FILE / _LEGACY_MARKER 基于 USER_DATA_ROOT"""
        from config import USER_DATA_ROOT

        from utils.security_utils import _LEGACY_MARKER, _MACHINE_SALT_FILE

        assert SecurityManager.KEY_FILE.startswith(USER_DATA_ROOT)
        assert SecurityManager.KEY_FILE_BAK.startswith(USER_DATA_ROOT)
        assert _MACHINE_SALT_FILE.startswith(USER_DATA_ROOT)
        assert _LEGACY_MARKER.startswith(USER_DATA_ROOT)


def _redirect_migration_paths(monkeypatch, tmp_path, *, legacy=False):
    """把 security_utils 的密钥相关路径常量重导向 tmp_path（迁移用例共用）。"""
    import utils.security_utils as sec

    legacy_root = tmp_path / "legacy" if legacy else tmp_path
    new_root = tmp_path / "new"
    if legacy:
        legacy_root.mkdir(exist_ok=True)
    new_root.mkdir(exist_ok=True)

    monkeypatch.setattr(sec, "USER_DATA_ROOT", str(new_root))
    monkeypatch.setattr(sec, "_MACHINE_SALT_FILE", str(new_root / ".secret.salt"))
    monkeypatch.setattr(sec, "_LEGACY_MARKER", str(new_root / ".secret.legacy"))
    monkeypatch.setattr(sec, "_KEY_FILE", str(new_root / ".secret.key"))
    monkeypatch.setattr(sec, "_KEY_FILE_BAK", str(new_root / ".secret.key.bak"))
    monkeypatch.setattr(sec, "_MACHINE_SALT_FILE_LEGACY", str(legacy_root / ".secret.salt"))
    monkeypatch.setattr(sec, "_LEGACY_MARKER_LEGACY", str(legacy_root / ".secret.legacy"))
    monkeypatch.setattr(sec, "_KEY_FILE_LEGACY", str(legacy_root / ".secret.key"))
    monkeypatch.setattr(sec, "_KEY_FILE_BAK_LEGACY", str(legacy_root / ".secret.key.bak"))
    return sec


class TestMigrateLegacyKeyLocation:
    """D8-4：密钥文件从 APP_ROOT 一次性迁移到 USER_DATA_ROOT 的行为"""

    def _patch_paths(self, monkeypatch, tmp_path, *, legacy=False):
        """把 security_utils 的密钥相关路径常量重导向 tmp_path。"""
        return _redirect_migration_paths(monkeypatch, tmp_path, legacy=legacy)

    def test_noop_when_new_salt_exists(self, monkeypatch, tmp_path):
        sec = self._patch_paths(monkeypatch, tmp_path)
        (tmp_path / "new" / ".secret.salt").write_bytes(b"s" * 32)
        assert sec._migrate_legacy_key_location() is False

    def test_noop_when_no_legacy_sources(self, monkeypatch, tmp_path):
        sec = self._patch_paths(monkeypatch, tmp_path, legacy=True)
        assert sec._migrate_legacy_key_location() is False

    def test_copies_legacy_files_once_and_keeps_source(self, monkeypatch, tmp_path):
        sec = self._patch_paths(monkeypatch, tmp_path, legacy=True)
        old_key = tmp_path / "legacy" / ".secret.key"
        old_key.write_bytes(b"legacy-key-bytes")
        (tmp_path / "legacy" / ".secret.salt").write_bytes(b"s" * 32)

        assert sec._migrate_legacy_key_location() is True
        # 复制到新位置
        assert (tmp_path / "new" / ".secret.key").read_bytes() == b"legacy-key-bytes"
        assert (tmp_path / "new" / ".secret.salt").read_bytes() == b"s" * 32
        # 保留源文件（防降级安装）
        assert old_key.exists()

    def test_skips_copy_when_destination_exists(self, monkeypatch, tmp_path):
        sec = self._patch_paths(monkeypatch, tmp_path, legacy=True)
        new_key = tmp_path / "new" / ".secret.key"
        new_key.write_bytes(b"new-key")
        (tmp_path / "legacy" / ".secret.key").write_bytes(b"legacy-key")

        assert sec._migrate_legacy_key_location() is False
        assert new_key.read_bytes() == b"new-key"  # 未被旧文件覆盖

    def test_writes_migration_marker_after_successful_copy(self, monkeypatch, tmp_path):
        """D01-06：迁移成功后写 ``.secret.migrated`` 标记。"""
        sec = self._patch_paths(monkeypatch, tmp_path, legacy=True)
        (tmp_path / "legacy" / ".secret.key").write_bytes(b"legacy-key-bytes")

        assert sec._migrate_legacy_key_location() is True
        assert (tmp_path / "new" / ".secret.key").exists()
        assert (tmp_path / "new" / ".secret.migrated").exists()

    def test_skips_migration_when_marker_present(self, monkeypatch, tmp_path):
        """标记存在 → 即使旧位置仍有源文件也不复制（幂等、不复活）。"""
        sec = self._patch_paths(monkeypatch, tmp_path, legacy=True)
        (tmp_path / "legacy" / ".secret.key").write_bytes(b"legacy-key-bytes")
        (tmp_path / "new" / ".secret.migrated").write_bytes(b"migrated\n")

        assert sec._migrate_legacy_key_location() is False
        assert not (tmp_path / "new" / ".secret.key").exists()

    def test_purge_then_remigrate_does_not_resurrect_key(self, monkeypatch, tmp_path):
        """D01-06 回归：迁移 → purge 清理 → 再次迁移不得从 APP_ROOT 复活明文密钥。"""
        import utils.security_utils as sec

        self._patch_paths(monkeypatch, tmp_path, legacy=True)
        new_root = tmp_path / "new"
        encoded_key = base64.b64encode(b"k" * 32)
        (tmp_path / "legacy" / ".secret.key").write_bytes(encoded_key)
        (tmp_path / "legacy" / ".secret.key.bak").write_bytes(encoded_key)

        assert sec._migrate_legacy_key_location() is True
        new_key = new_root / ".secret.key"
        assert new_key.read_bytes() == encoded_key

        with (
            patch.object(SecurityManager, "KEY_FILE", str(new_key)),
            patch.object(SecurityManager, "KEY_FILE_BAK", str(new_root / ".secret.key.bak")),
        ):
            monkeypatch.setattr(SecurityManager, "_key", b"synthetic-in-memory-key")
            assert SecurityManager.purge_legacy_key_files() is True
            assert not new_key.exists()
            assert SecurityManager._key is None

            # 模拟下次启动时的模块级迁移调用
            assert sec._migrate_legacy_key_location() is False
            assert not new_key.exists()

    def test_partial_copy_failure_skips_marker_and_retries(self, monkeypatch, tmp_path):
        """部分复制失败 → 不写标记（保持可重试），下次迁移补齐文件后再写标记。"""
        sec = _redirect_migration_paths(monkeypatch, tmp_path, legacy=True)
        (tmp_path / "legacy" / ".secret.key").write_bytes(b"legacy-key-bytes")
        (tmp_path / "legacy" / ".secret.salt").write_bytes(b"s" * 32)

        real_write = sec._write_restricted_atomic
        failing_target = str(tmp_path / "new" / ".secret.salt")

        def _fail_salt(target, data):
            if target == failing_target:
                raise OSError("synthetic salt write failure")
            real_write(target, data)

        monkeypatch.setattr(sec, "_write_restricted_atomic", _fail_salt)
        assert sec._migrate_legacy_key_location() is True
        assert not (tmp_path / "new" / ".secret.migrated").exists()

        monkeypatch.setattr(sec, "_write_restricted_atomic", real_write)
        assert sec._migrate_legacy_key_location() is True
        assert (tmp_path / "new" / ".secret.salt").read_bytes() == b"s" * 32
        assert (tmp_path / "new" / ".secret.migrated").exists()

    @pytest.mark.skipif(os.name == "nt", reason="POSIX 权限语义在 Windows 上不适用")
    def test_migrated_key_is_owner_only(self, monkeypatch, tmp_path):
        """D01-06：迁移复制改用受限原子写（POSIX 下 0o600，非 shutil.copy2）。"""
        sec = self._patch_paths(monkeypatch, tmp_path, legacy=True)
        (tmp_path / "legacy" / ".secret.key").write_bytes(b"legacy-key-bytes")
        with patch("utils.security_utils._hide_file_windows"):
            assert sec._migrate_legacy_key_location() is True
        assert stat.S_IMODE((tmp_path / "new" / ".secret.key").stat().st_mode) == 0o600
        assert list((tmp_path / "new").glob(".sec_*.tmp")) == []


class TestMigrateLegacyKeyLocationLogging:
    """D01-06：迁移失败日志必须是 2 个 ``%s``（``log_classified`` 自动填前两个），
    否则格式化失败致记录丢失；且不得输出明文路径（R9）。"""

    def test_copy_failure_log_is_formattable_and_path_free(self, monkeypatch, tmp_path, caplog):
        import utils.security_utils as sec

        _redirect_migration_paths(monkeypatch, tmp_path, legacy=True)
        src = tmp_path / "legacy" / ".secret.key"
        src.write_bytes(b"legacy-key-bytes")

        def _failing_write(_target, _data):
            raise OSError("synthetic write failure")

        monkeypatch.setattr(sec, "_write_restricted_atomic", _failing_write)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="utils.security_utils"):
            assert sec._migrate_legacy_key_location() is False

        records = [r for r in caplog.records if r.name == "utils.security_utils"]
        assert len(records) == 1
        # 旧模板 3 个 %s + 2 个自动实参 → 此处抛 TypeError（记录无法格式化）
        message = records[0].getMessage()
        assert str(src) not in message
        assert str(tmp_path / "new") not in message
