import base64
import contextlib
import hashlib
import logging
import os
import platform
import secrets
import shutil
import tempfile
import threading
import typing

import filelock
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from config import APP_ROOT, USER_DATA_ROOT
from utils.error_classifier import log_classified
from utils.sanitizers import DataSanitizer

logger = logging.getLogger(__name__)

_MACHINE_SALT_FILE = os.path.join(USER_DATA_ROOT, ".secret.salt")
_LEGACY_MARKER = os.path.join(USER_DATA_ROOT, ".secret.legacy")
_KEY_FILE = os.path.join(USER_DATA_ROOT, ".secret.key")
_KEY_FILE_BAK = os.path.join(USER_DATA_ROOT, ".secret.key.bak")
# 旧位置（APP_ROOT 即安装/源码目录）：升级迁移的一次性复制源（D8-4）。
_MACHINE_SALT_FILE_LEGACY = os.path.join(APP_ROOT, ".secret.salt")
_LEGACY_MARKER_LEGACY = os.path.join(APP_ROOT, ".secret.legacy")
_KEY_FILE_LEGACY = os.path.join(APP_ROOT, ".secret.key")
_KEY_FILE_BAK_LEGACY = os.path.join(APP_ROOT, ".secret.key.bak")

# 跨进程凭据写锁等待上限（D02-F01）：覆盖「用 legacy key 加密 + 提交」与
# 「判定并删除 legacy key」的临界区，等待有界，超时放弃本次写/清理。
_CREDENTIAL_WRITE_LOCK_TIMEOUT_SECONDS = 10.0


class CredentialWriteLockTimeoutError(RuntimeError):
    """跨进程凭据写锁等待超时（可重试；调用方应保持现状，不得跳过锁继续写/删）。"""


def _migration_done_marker_path() -> str:
    """旧位置密钥迁移完成标记的路径（D01-06）。

    每次调用动态拼接、不在模块期固化为常量：``USER_DATA_ROOT`` 可被单元测试
    monkeypatch 重定向（R7），固化常量会绕过该重定向，使标记落到真实用户数据目录。
    """
    return os.path.join(USER_DATA_ROOT, ".secret.migrated")


def _write_migration_done_marker() -> bool:
    """写入迁移完成标记（受限原子写）；失败返回 False 且不抛出，由调用方决定 fail-closed 行为。"""
    try:
        _write_restricted_atomic(_migration_done_marker_path(), b"migrated\n")
    except OSError as e:
        log_classified(
            logger,
            e,
            "general",
            "Failed to write legacy key migration marker (%s): %s",
            exc_info=True,
        )
        return False
    return True


def _migrate_legacy_key_location() -> bool:
    """把 APP_ROOT 下的旧密钥/盐/标记文件迁移到 USER_DATA_ROOT。

    仅当目标缺失且源存在时复制一次，迁移后**保留源文件**（不删除），避免降级
    安装（回退到旧版本）时用户凭证不可解密。返回 True 表示实际发生了复制。

    D01-06：迁移完成（或 :meth:`SecurityManager.purge_legacy_key_files` 清理明文
    密钥）后写入 ``.secret.migrated`` 标记，标记存在即直接跳过。否则每次导入都会
    从 APP_ROOT 复活已被清理的 ``.secret.key``，使「keyring 故障时 fail-closed」
    的保证失效。复制经 :func:`_write_restricted_atomic` 落盘（仅属主可读），
    不使用 ``shutil.copy2``（默认 umask 权限窗口）。
    """
    if os.path.exists(_migration_done_marker_path()):
        return False
    if os.path.exists(_MACHINE_SALT_FILE) and os.path.exists(USER_DATA_ROOT):
        return False
    pairs = (
        (_KEY_FILE_LEGACY, _KEY_FILE),
        (_KEY_FILE_BAK_LEGACY, _KEY_FILE_BAK),
        (_MACHINE_SALT_FILE_LEGACY, _MACHINE_SALT_FILE),
        (_LEGACY_MARKER_LEGACY, _LEGACY_MARKER),
    )
    sources = [s for s, _ in pairs if os.path.exists(s)]
    if not sources:
        return False
    os.makedirs(USER_DATA_ROOT, exist_ok=True)
    copied = False
    failed = False
    for src, dst in pairs:
        if os.path.exists(src) and not os.path.exists(dst):
            try:
                with open(src, "rb") as f:
                    payload = f.read()
                _write_restricted_atomic(dst, payload)
                copied = True
            except OSError as e:
                failed = True
                log_classified(
                    logger,
                    e,
                    "general",
                    "Failed to migrate legacy secret file (%s): %s",
                    exc_info=True,
                )
    # 任一文件复制失败时不写标记，保证下次导入可重试补齐（否则会永久停留在半迁移状态）。
    if copied and not failed:
        _write_migration_done_marker()
    return copied


def _get_machine_fingerprint():
    """Derive a machine-specific fingerprint for key derivation."""
    parts = [
        platform.node(),
        platform.system(),
        platform.machine(),
        str(typing.cast(typing.Any, os).getuid() if hasattr(os, "getuid") else os.environ.get("USERNAME", "unknown")),
    ]
    return "|".join(parts).encode("utf-8")


def _derive_key_from_machine(salt: bytes) -> bytes:
    """Derive a 256-bit key from machine fingerprint using PBKDF2.

    Security notes (SEC-004):
        - This function is ONLY used by ``migrate_to_derived_key`` for the
          legacy migration path. New installs never go through this path:
          ``SecurityManager.get_key`` raises ``SecurityError`` when no key
          file exists, guiding users to keyring or environment variables.
        - The machine fingerprint alone has limited entropy, but combined
          with the high-entropy salt (``.secret.salt``, 32 random bytes from
          ``secrets.token_bytes``), the overall entropy is sufficient for
          the migration scenario.
        - Long-term direction on Windows: migrate to DPAPI
          (``CryptProtectData``) which binds the key to the OS user account
          and removes the need for a machine-fingerprint-based PBKDF2 path.
    """
    fingerprint = _get_machine_fingerprint()
    return hashlib.pbkdf2_hmac("sha256", fingerprint, salt, iterations=600_000, dklen=32)


def _hide_file_windows(filepath):
    """Set hidden attribute on Windows, or owner-only permissions on Linux/macOS."""
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.SetFileAttributesW.restype = ctypes.c_bool
            kernel32.SetFileAttributesW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
            FILE_ATTRIBUTE_HIDDEN = 0x2
            result = kernel32.SetFileAttributesW(filepath, FILE_ATTRIBUTE_HIDDEN)
            if not result:
                logger.debug("SetFileAttributesW returned False for %s", filepath)
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "Failed to hide file via Win32 API (%s): %s",
                exc_info=True,
            )
    else:
        try:
            os.chmod(filepath, 0o600)
        except OSError as e:
            logger.debug("Failed to set permissions on %s: %s", filepath, e, exc_info=True)


def _write_restricted_atomic(target: str, data: bytes) -> None:
    """以仅属主可读的权限原子写入 ``target``（D01-08）。

    POSIX 下临时文件由 :func:`tempfile.mkstemp` 创建，内核从第一字节起即以
    ``0o600`` 打开，不存在「默认 umask 落盘 → 稍后 chmod」之间同机其他用户
    可读的窗口；随机临时文件名同时消除固定 ``.tmp`` 名的并发写冲突。
    写入并 ``fsync`` 后经 ``os.replace`` 原子替换目标，最后设置隐藏属性
    （Windows）/复核属主权限（POSIX）。
    """
    parent = os.path.dirname(target) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".sec_", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)
        raise
    _hide_file_windows(target)


# D8-4：升级已有用户时将旧安装目录/源码目录下的密钥文件一次性复制到用户数据目录。
# 在模块导入期即触发（早于任何 get_key / 密钥读写），幂等且无迁移源时自动跳过。
# D01-06：必须置于 _write_restricted_atomic 定义之后——迁移复制已改用该受限原子写，
# 若仍在原位置（其定义之前）调用，旧位置存在密钥文件时导入期会因名字未定义抛 NameError。
_migrate_legacy_key_location()


class DecryptionError(Exception):
    """Raised when data cannot be decrypted (wrong key or corrupted data)"""

    pass


class SecurityError(Exception):
    """
    Raised when secure key storage is unavailable and fallback is prohibited.

    This indicates that the application cannot safely store sensitive data
    because no secure keyring service is available. The user should either:

    1. Ensure keyring service is running (Windows/macOS: automatic; Linux: libsecret)
    2. Use environment variables instead (TS_TOKEN, DB_PASSWORD, AI_API_KEY)

    This is intentionally NOT a silent fallback to maintain security guarantees.
    """

    def __init__(self, message: str | None = None):
        if message is None:
            message = (
                "Cannot create encryption key: secure keyring unavailable.\n\n"
                "Solutions:\n"
                "  - Windows/macOS: ensure you are logged in with a user account\n"
                "  - Linux: install libsecret and ensure a keyring daemon is running\n"
                "  - Or use environment variables: TS_TOKEN, DB_PASSWORD, AI_API_KEY\n\n"
                "See docs/security.md for details."
            )
        super().__init__(message)


class EncryptionError(SecurityError):
    """Raised when data cannot be encrypted (key unavailable or encryption failure)"""

    pass


class SecurityManager:
    """
    Manages AES-GCM encryption for sensitive data.

    Key storage strategy (in priority order):
        1. Keyring (preferred, OS-backed secure storage)
        2. Environment variables (TS_TOKEN, DB_PASSWORD, AI_API_KEY)
        3. File-based key (.secret.key) — legacy compatibility only

    Security warning (SEC-005):
        The file-based key (``.secret.key``) stores the AES key as base64
        plaintext. It is protected only by filesystem permissions (chmod 600
        on Linux, hidden attribute on Windows). This is equivalent to
        plaintext storage — an attacker with read access to the file can
        decrypt all credentials. Strongly prefer keyring or environment
        variables. New installs never create this file: ``get_key`` raises
        ``SecurityError`` to guide users to safer alternatives.

    Improvements:
    - Atomic writes to prevent key corruption.
    - Automatic backup (.secret.key.bak).
    - Strict error handling (no accidental overwrites).
    """

    # Legacy path: base64-encoded AES key stored as plaintext on disk.
    # Security equivalent to plaintext — see class docstring (SEC-005).
    # Prefer keyring or environment variables for new deployments.
    KEY_FILE = _KEY_FILE
    KEY_FILE_BAK = _KEY_FILE_BAK
    # D8-4：升级已有用户时从旧安装/源码目录迁移密钥文件（含主文件与备份）。
    # 迁移逻辑见模块级 _migrate_legacy_key_location()。
    KEY_FILE_LEGACY = _KEY_FILE_LEGACY
    KEY_FILE_BAK_LEGACY = _KEY_FILE_BAK_LEGACY
    _key = None
    _key_lock = threading.Lock()

    @classmethod
    def get_key(cls):
        """
        Load or generate the 256-bit AES key.
        Prioritizes safety: tries to recover from backup if main key is corrupt.
        Fallback: derives key from machine fingerprint using PBKDF2.
        Thread-safe: protected by _key_lock to prevent concurrent key generation.

        D02-F01：legacy 密钥文件被其他进程清理后，本进程缓存的旧 key 必须失效——
        否则会继续产出只有已删除密钥才能解密的密文。文件消失时丢弃缓存并走
        fail-closed 路径（``_get_key_inner`` 无文件时抛 SecurityError，不静默重建）。
        """
        if cls._key is not None and cls.has_legacy_key_files():
            return cls._key

        with cls._key_lock:
            if cls._key is not None:
                if cls.has_legacy_key_files():
                    return cls._key
                cls._key = None

            return cls._get_key_inner()

    @classmethod
    @contextlib.contextmanager
    def credential_write_lock(cls):
        """跨进程凭据写锁（D02-F01）。

        覆盖两类互斥临界区：
        - 密文写者：用 legacy key 加密并提交配置的完整过程（加密发生在配置写锁
          之前，仅靠配置文件锁无法排除「已生成密文、待他进程删 key 后才落盘」）；
        - 清理方：判定无密文并删除 legacy 密钥文件的过程。

        锁文件与密钥文件同目录且不随清理删除；锁等待有界，超时抛
        :class:`CredentialWriteLockTimeoutError`，调用方须放弃本次操作而非绕锁执行。
        """
        parent = os.path.dirname(cls.KEY_FILE)
        if parent:
            # 与 _save_key 一致：首次使用（用户数据目录尚未创建）也能建立锁文件。
            os.makedirs(parent, exist_ok=True)
        lock = filelock.FileLock(
            f"{cls.KEY_FILE}.write.lock",
            timeout=_CREDENTIAL_WRITE_LOCK_TIMEOUT_SECONDS,
        )
        try:
            with lock:
                yield lock
        except filelock.Timeout as e:
            raise CredentialWriteLockTimeoutError(
                f"凭据写锁等待超时（{_CREDENTIAL_WRITE_LOCK_TIMEOUT_SECONDS}s）: {DataSanitizer.sanitize_error(e)}"
            ) from e

    @classmethod
    def _get_key_inner(cls):
        """Internal key loading logic, must be called while holding _key_lock."""
        # 1. Try to load existing key file
        if os.path.exists(cls.KEY_FILE):
            try:
                cls._key = cls._load_key_file(cls.KEY_FILE)
                if not os.path.exists(cls.KEY_FILE_BAK):
                    cls._copy_file(cls.KEY_FILE, cls.KEY_FILE_BAK)
                    _hide_file_windows(cls.KEY_FILE_BAK)
                cls._ensure_legacy_marker()
                return cls._key
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "general",
                    "Failed to load primary key file (%s): %s",
                    exc_info=True,
                )

        # 2. Try to recover from backup
        if os.path.exists(cls.KEY_FILE_BAK):
            logger.warning("Attempting to recover key from backup...")
            try:
                cls._key = cls._load_key_file(cls.KEY_FILE_BAK)
                cls._copy_file(cls.KEY_FILE_BAK, cls.KEY_FILE)
                _hide_file_windows(cls.KEY_FILE)
                logger.info("Key successfully recovered from backup.")
                cls._ensure_legacy_marker()
                return cls._key
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "general",
                    "Failed to load backup key file (%s): %s",
                    exc_info=True,
                )
                raise RuntimeError(
                    "CRITICAL: Both primary and backup key files are corrupt. Cannot proceed.",
                ) from e

        # 3. If key file exists but is unreadable, bail out
        if os.path.exists(cls.KEY_FILE):
            raise RuntimeError(
                "CRITICAL: Key file exists but is unreadable (and no backup found). "
                "Manual intervention required to prevent data loss. "
                "Delete '.secret.key' manually to reset (WARNING: All encrypted data will be lost).",
            )

        # 4. No key file exists: check for legacy marker (data may be undecryptable)
        if os.path.exists(_LEGACY_MARKER):
            logger.warning(
                "Legacy key marker found but key file is missing. "
                "Previously encrypted data (API keys, tokens) may be undecryptable. "
                "You may need to re-enter credentials, or use environment variables."
            )

        # 5. NO MORE SILENT FALLBACK TO PBKDF2
        # Require the caller to provide a master key, or use environment variables for credentials
        raise SecurityError()

    @classmethod
    def has_legacy_encrypted_data(cls) -> bool:
        """Check if there is legacy encrypted data that may be undecryptable."""
        return os.path.exists(_LEGACY_MARKER)

    @classmethod
    def has_legacy_key_files(cls) -> bool:
        """Whether legacy plaintext key files (.secret.key family) exist on disk."""
        return os.path.exists(cls.KEY_FILE) or os.path.exists(cls.KEY_FILE_BAK)

    @classmethod
    def purge_legacy_key_files(cls) -> bool:
        """Delete legacy plaintext key files and reset the in-memory key cache.

        前置条件（调用方保证）：配置中已无任何仍需该密钥解密的 AES 加密字段，
        或解密能力已迁移到 keyring / 环境变量。否则删除会导致既有加密值不可解密
        （数据丢失）。满足前置条件时才调用；本方法不做数据残留判定，只负责删除。

        D01-06：删除前先写 ``.secret.migrated`` 标记，使下次导入
        :func:`_migrate_legacy_key_location` 不再从 APP_ROOT 复活刚被清理的明文
        密钥。标记写入失败即放弃删除（fail-closed）：留下「密钥仍在磁盘」的一致
        状态，而不是「密钥已删但下次启动会复活」的破口。

        Returns:
            True 若有任一 legacy 密钥文件被删除，否则 False。
        """
        removed = False
        targets = (cls.KEY_FILE_BAK, cls.KEY_FILE, _LEGACY_MARKER)
        # D01-08：与 get_key/_get_key_inner 共用同一把进程内锁，避免删除期间
        # 并发 get_key 从残留备份「复活」明文密钥文件。先删备份再删主文件，
        # 保证中途失败/崩溃时不会留下「主文件已删、备份仍在」可被恢复的状态。
        with cls._key_lock:
            if any(os.path.exists(path) for path in targets) and not _write_migration_done_marker():
                return False
            for path in targets:
                if os.path.exists(path):
                    try:
                        os.remove(path)
                        removed = True
                    except OSError as e:
                        log_classified(
                            logger,
                            e,
                            "general",
                            "Failed to remove legacy key file (%s): %s",
                            exc_info=True,
                        )
            cls._key = None
        return removed

    @classmethod
    def _ensure_legacy_marker(cls):
        """Create a marker file when using file-based key to aid future migration."""
        if not os.path.exists(_LEGACY_MARKER):
            try:
                with open(_LEGACY_MARKER, "w", encoding="utf-8") as f:
                    f.write("legacy-file-key\n")
                _hide_file_windows(_LEGACY_MARKER)
            except (OSError, PermissionError) as exc:
                logger.debug("[SecurityManager] Failed to write legacy marker: %s", exc, exc_info=True)

    @classmethod
    def migrate_to_derived_key(cls, decrypt_fn=None, encrypt_fn=None):
        """
        Migrate from file-based key to PBKDF2-derived key.

        Args:
            decrypt_fn: Callable that decrypts a value using the old key.
                        Should accept (encrypted_text) and return plaintext.
            encrypt_fn: Callable that encrypts a value using the new key.
                        Should accept (plaintext) and return encrypted_text.

        Returns:
            True if migration succeeded, False otherwise.

        Usage:
            # Example: migrate config values
            def re_encrypt(value):
                plain = SecurityManager.decrypt_data(value)
                return SecurityManager.encrypt_data(plain)

            SecurityManager.migrate_to_derived_key(
                decrypt_fn=SecurityManager.decrypt_data,
                encrypt_fn=re_encrypt,
            )
        """
        if not os.path.exists(cls.KEY_FILE):
            logger.info("No file-based key found. Already using derived key.")
            return True

        try:
            cls._load_key_file(cls.KEY_FILE)
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "Cannot read old key file for migration (%s): %s",
                exc_info=True,
            )
            return False

        salt = cls._get_or_create_salt()
        new_key = _derive_key_from_machine(salt)

        if decrypt_fn and encrypt_fn:
            logger.info("Migrating encrypted data to new key...")
            logger.warning(
                "Custom decrypt/encrypt functions provided but automatic re-encryption "
                "of config values must be handled by the caller. "
                "Use ConfigHandler to re-encrypt ts_token, db_password, ai_api_key after migration."
            )

        try:
            cls._save_key(new_key)
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "Failed to save new derived key during migration (%s): %s",
                exc_info=True,
            )
            return False

        for path in (_LEGACY_MARKER, cls.KEY_FILE_BAK):
            if os.path.exists(path):
                with contextlib.suppress(OSError):
                    os.remove(path)

        cls._key = new_key
        logger.info("Migration complete: switched to PBKDF2-derived key.")
        return True

    @classmethod
    def _get_or_create_salt(cls):
        """Load or generate a random salt for PBKDF2 key derivation."""
        os.makedirs(USER_DATA_ROOT, exist_ok=True)
        if os.path.exists(_MACHINE_SALT_FILE):
            try:
                with open(_MACHINE_SALT_FILE, "rb") as f:
                    salt = f.read()
                    if len(salt) >= 16:
                        return salt
            except (OSError, ValueError) as exc:
                logger.debug("[SecurityManager] Salt file read failed, will generate: %s", exc, exc_info=True)

        salt = secrets.token_bytes(32)
        try:
            # D01-08：经受限原子写落盘，避免默认 umask 权限窗口与固定 .tmp 名冲突。
            _write_restricted_atomic(_MACHINE_SALT_FILE, salt)
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "Error saving salt file (%s): %s",
                exc_info=True,
            )
            raise
        return salt

    @staticmethod
    def _load_key_file(path):
        """Read and decode key from path"""
        with open(path, "rb") as f:
            encoded_key = f.read()
            if not encoded_key:
                raise ValueError("Key file is empty")
            return base64.b64decode(encoded_key)

    @classmethod
    def _save_key(cls, key_bytes):
        """Atomic write of key file and its backup with owner-only permissions."""
        encoded = base64.b64encode(key_bytes)
        try:
            # D01-08：主键与备份均经受限原子写，POSIX 下创建即 0o600。
            _write_restricted_atomic(cls.KEY_FILE, encoded)
            _write_restricted_atomic(cls.KEY_FILE_BAK, encoded)
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "Error saving key (%s): %s",
                exc_info=True,
            )
            raise

    @staticmethod
    def _copy_file(src, dst):
        try:
            shutil.copy2(src, dst)
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "Failed to copy file (%s): %s (src=%s, dst=%s)",
                src,
                dst,
                exc_info=True,
            )

    @classmethod
    def encrypt_data(cls, plaintext):
        """
        Encrypt plaintext using AES-GCM.
        Returns: base64(nonce + ciphertext + tag)
        """
        if not plaintext:
            return ""

        try:
            key = cls.get_key()
            aesgcm = AESGCM(key)
            nonce = secrets.token_bytes(12)  # NIST recommended 96-bit nonce

            # encrypt() returns ciphertext + tag
            data = plaintext.encode("utf-8")
            ciphertext = aesgcm.encrypt(nonce, data, None)

            return base64.b64encode(nonce + ciphertext).decode("utf-8")
        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "Encryption error (%s): %s",
                exc_info=True,
            )
            raise EncryptionError(f"Encryption failed: {DataSanitizer.sanitize_error(e)}") from e

    @classmethod
    def decrypt_data(cls, encrypted_text):
        """
        Decrypt base64 encoded string.
        Raises DecryptionError on failure.
        """
        if not encrypted_text:
            return ""

        try:
            # Basic validation
            try:
                decoded = base64.b64decode(encrypted_text.encode("utf-8"))
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "general",
                    "Base64 decode failed during decryption (%s): %s",
                    exc_info=True,
                )
                raise DecryptionError("Invalid Base64 encoding") from e

            if len(decoded) < 28:  # 12 nonce + 16 tag
                raise DecryptionError("Data too short")

            nonce = decoded[:12]
            ciphertext = decoded[12:]

            key = cls.get_key()
            aesgcm = AESGCM(key)

            plaintext = aesgcm.decrypt(nonce, ciphertext, None)
            return plaintext.decode("utf-8")

        except (ValueError, TypeError) as e:
            raise DecryptionError(f"Data corruption: {DataSanitizer.sanitize_error(e)}") from e
        except Exception as e:
            # cryptography library raises built-in exceptions like InvalidTag
            log_classified(
                logger,
                e,
                "general",
                "Decryption error (%s): %s",
                exc_info=True,
            )
            raise DecryptionError(f"Decryption failed (Wrong Key?): {DataSanitizer.sanitize_error(e)}") from e
