"""密钥/凭证域：token、db_password、provider credentials + keyring + AES 加密降级。

迁移动期为 review05-E11 拆分产物：逻辑原属 ``utils/config_handler.py`` 的
``ConfigHandler`` 的 secrets 相关方法，仅按域搬移、不改行为。本模块所有共享状态
（keyring/SecurityManager/ENV_FALLBACK_MAP 等）与跨方法访问一律经
``cfg = utils.config_handler`` 间接引用，以保持现有单测 mock 有效。
"""

from __future__ import annotations

import os
import time

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum

from utils import config_handler as cfg
from utils.config import storage as config_storage
from utils.llm_providers import LLM_PROVIDERS
from utils.security_utils import CredentialWriteLockTimeoutError


class SaveOutcome(StrEnum):
    """凭证保存结果语义（替代裸 bool，修复 D8-2 假报成功）。

    - ``SAVED``: 已成功持久化。
    - ``OVERRIDDEN_BY_ENV``: 对应环境变量已设置，优先级高于此处配置，本次输入不生效
      （get_* 优先读环境变量，写入的值永不生效）。返回成功会让 UI 假报"已保存"。
    - ``FAILED_NO_SECURE_STORE``: 本机无可用的 keyring / 加密环境（SecurityManager
      在无既有密钥文件时故意抛 ``SecurityError``）。应提示用户改用环境变量或修复密钥服务。
    - ``FAILED``: 其他持久化失败。
    """

    SAVED = "saved"
    OVERRIDDEN_BY_ENV = "overridden_by_env"
    FAILED_NO_SECURE_STORE = "failed_no_secure_store"
    FAILED = "failed"


@dataclass(frozen=True)
class CredentialSaveResult:
    """按字段报告的凭证保存结果（修复 D8-5 部分成功不可区分）。

    ``None`` 表示本次调用未修改该字段。
    """

    api_key: SaveOutcome | None = None
    base_url: SaveOutcome | None = None
    models: SaveOutcome | None = None

    @property
    def all_ok(self) -> bool:
        outcomes = [o for o in (self.api_key, self.base_url, self.models) if o is not None]
        return all(o is SaveOutcome.SAVED for o in outcomes) if outcomes else True


def _try_decrypt(value):
    """Helper: Try to decrypt value. Returns empty string if failed."""
    if not value:
        return ""
    try:
        return cfg.SecurityManager.decrypt_data(value)
    except cfg.DecryptionError:
        cfg.logger.warning(
            "Failed to decrypt config value. It might be invalid or legacy plaintext.",
        )
        return ""
    # NOTE(lazy): 加密/解密失败兜底(密钥变化/数据损坏). ceiling: SecurityManager 密钥未初始化或数据损坏. upgrade: 引入密钥迁移机制或显式提示用户重置.
    except Exception as e:
        cfg.logger.error("Decryption error: %s", cfg.DataSanitizer.sanitize_error(e))
        return ""


_KEYRING_PROBE_ITEM = "__keyring_available_probe__"
# D8-6：keyring 可用性探测的 TTL 缓存时限。超时后重新探测，使 keyring 服务后续
# 恢复（或失效）能被感知，而非永久保持模块级缓存。
_KEYRING_PROBE_TTL_SECONDS = 60.0
_keyring_available: bool | None = None
_keyring_probe_at: float | None = None


def is_keyring_available() -> bool:
    """F4（检视 06）：探测 keyring 后端是否可用（只读，结果 TTL 限时缓存）。

    通过一次只读操作（``get_password``）检测 keyring 后端可用性：后端不可用
    （无 D-Bus / 未登录 / 权限拒绝）时该调用抛异常 → 返回 False；可正常返回
    （含未存储该项返回 None）则视为可用。结果按 ``_KEYRING_PROBE_TTL_SECONDS``
    限时缓存：TTL 内直接返回缓存避免重复 OS / IPC 探测；TTL 过期后重新探测，
    使 keyring 服务后续的恢复 / 失效能被感知（D8-6）。

    Returns:
        bool: True 表示 keyring 后端可用；否则 False。
    """
    global _keyring_available, _keyring_probe_at
    now = time.monotonic()
    if _keyring_available is not None and _keyring_probe_at is not None:
        if now - _keyring_probe_at < _KEYRING_PROBE_TTL_SECONDS:
            return _keyring_available
    try:
        cfg.keyring.get_password(cfg.KEYRING_SERVICE_NAME, _KEYRING_PROBE_ITEM)
        _keyring_available = True
    except Exception as e:
        cfg.logger.debug("Keyring availability probe failed: %s", cfg.DataSanitizer.sanitize_error(e))
        _keyring_available = False
    _keyring_probe_at = now
    return _keyring_available


def _reset_keyring_available_cache() -> None:
    """测试隔离：重置 keyring 可用性探测缓存，使下次调用重新探测。"""
    global _keyring_available, _keyring_probe_at
    _keyring_available = None
    _keyring_probe_at = None


def get_token():
    # 1. 环境变量优先（最高优先级）
    env_token = os.environ.get(cfg.ENV_FALLBACK_MAP["ts_token"])
    if env_token:
        cfg.DataSanitizer.register_secret(env_token)
        return env_token

    # 2. keyring
    kr_token = None
    try:
        kr_token = cfg.keyring.get_password(cfg.KEYRING_SERVICE_NAME, "ts_token")
    # NOTE(lazy): keyring 操作失败降级到加密配置/忽略. ceiling: keyring 不可用(无 D-Bus/未登录/权限拒绝). upgrade: 引入 keyring 可用性预检或统一 fallback 包装.
    except Exception as e:
        cfg.logger.debug("Keyring get_password for ts_token failed: %s", cfg.DataSanitizer.sanitize_error(e))
    if kr_token:
        cfg.DataSanitizer.register_secret(kr_token)
        return kr_token

    # 3. 加密配置文件（如果 SecurityManager 可用）
    config = cfg.ConfigHandler.load_config()
    token = config.get("ts_token", "")
    decrypted = cfg.ConfigHandler._try_decrypt(token)
    if decrypted:
        try:
            cfg.keyring.set_password(cfg.KEYRING_SERVICE_NAME, "ts_token", decrypted)
            cfg.ConfigHandler._persist_migration({"ts_token": ""}, "clear ts_token after keyring migration")
            cfg.logger.info("Migrated ts_token from config to keyring and cleared legacy value")
        # NOTE(lazy): keyring 操作失败降级到加密配置/忽略. ceiling: keyring 不可用(无 D-Bus/未登录/权限拒绝). upgrade: 引入 keyring 可用性预检或统一 fallback 包装.
        except Exception as e:
            cfg.logger.debug("Keyring migration failed: %s", cfg.DataSanitizer.sanitize_error(e))
    cfg.DataSanitizer.register_secret(decrypted)
    return decrypted


def _store_secret(
    item: str,
    value: str,
    env_var: str,
    *,
    clear_config: Callable[[], bool],
    encrypt_to_config: Callable[[str], bool],
) -> SaveOutcome:
    """统一的凭证存储降级链：环境变量检查 → keyring → AES → 明确失败。

    三个 save_* 函数原各自实现同一降级结构并已漂移
    （save_provider_credential 缺 SecurityError 分支，见 D8-3）。

    Args:
        item: keyring 中的存储项名（如 ``"ts_token"``）。
        value: 要保存的明文凭证。
        env_var: 对应环境变量名（如 ``"TS_TOKEN"``）。该环境变量存在时返回
            ``OVERRIDDEN_BY_ENV``，因为 get_* 会优先读环境变量，写入的值永不生效。
        clear_config: keyring 写入成功后清除配置中对应加密残留字段的可调用（返回 bool）。
        encrypt_to_config: AES 降级时把加密值写入配置的可调用（返回 bool）。

    Returns:
        保存结果（SaveOutcome），关键分支：
        - 环境变量已设置 → ``OVERRIDDEN_BY_ENV``
        - keyring + SecurityManager 均不可用 → ``FAILED_NO_SECURE_STORE``
    """
    if os.environ.get(env_var):
        return SaveOutcome.OVERRIDDEN_BY_ENV

    try:
        cfg.keyring.set_password(cfg.KEYRING_SERVICE_NAME, item, value)
        return SaveOutcome.SAVED if clear_config() else SaveOutcome.FAILED
    # NOTE(lazy): keyring 操作失败降级到加密配置/忽略. ceiling: keyring 不可用(无 D-Bus/未登录/权限拒绝). upgrade: 引入 keyring 可用性预检或统一 fallback 包装.
    except Exception as e:
        cfg.logger.error(
            "Failed to use keyring for %s: %s. Falling back to SecurityManager (lower security).",
            item,
            cfg.DataSanitizer.sanitize_error(e),
        )
        # H-3：keyring 降级到 AES 前清除陈旧的 keyring 条目，防止旧的明文/错误值在
        # keyring 恢复后"赢过"新写入的加密值。
        try:
            cfg.keyring.delete_password(cfg.KEYRING_SERVICE_NAME, item)
        # NOTE(lazy): keyring 操作失败降级到加密配置/忽略. ceiling: keyring 不可用(无 D-Bus/未登录/权限拒绝). upgrade: 引入 keyring 可用性预检或统一 fallback 包装.
        except Exception as del_err:
            cfg.logger.debug(
                "Keyring %s deletion skipped: %s",
                item,
                cfg.DataSanitizer.sanitize_error(del_err),
                exc_info=True,
            )
        try:
            # D02-F01：加密与提交必须与 legacy 密钥清理共用同一临界区，否则
            # 「已用旧 key 生成密文、清理后落盘」会产出无法解密的密文。
            with cfg.SecurityManager.credential_write_lock():
                encrypted = cfg.SecurityManager.encrypt_data(value)
                return SaveOutcome.SAVED if encrypt_to_config(encrypted) else SaveOutcome.FAILED
        except cfg.SecurityError as se:
            cfg.logger.error(
                "Cannot securely store %s: %s. Please use environment variable %s instead.",
                item,
                cfg.DataSanitizer.sanitize_error(se),
                env_var,
            )
            return SaveOutcome.FAILED_NO_SECURE_STORE
        # NOTE(lazy): 加密/解密失败兜底(密钥变化/数据损坏). ceiling: SecurityManager 密钥未初始化或数据损坏. upgrade: 引入密钥迁移机制或显式提示用户重置.
        except Exception as enc_err:
            cfg.logger.error("Failed to encrypt %s: %s", item, cfg.DataSanitizer.sanitize_error(enc_err))
            return SaveOutcome.FAILED


def save_token(token: str) -> SaveOutcome:
    """保存 Tushare token。

    环境变量存在时返回 ``OVERRIDDEN_BY_ENV`` 而非成功 —— get_token 优先读
    环境变量，写入的值永远不会生效。返回成功会让 UI 显示"保存成功"而功能
    不工作，用户无从归因（D8-2）。

    空 token 表示**清除**既有凭据：keyring 条目与 ``ts_token`` 加密字段一并清除，
    任一清除失败返回 ``FAILED``（D01-10：旧 token 仍可被读到，不得假报成功）。
    keyring 条目清空统一复用 :func:`_delete_keyring_item`，与 ``save_db_password``
    的清除语义保持一致。
    """
    if not token:
        # 与 D8-2 语义一致：环境变量存在时不做任何 keyring 操作（环境变量优先，
        # 清除 keyring 无意义，并避免误删用户长期保存的 token / 临时设环境变量时被清空）。
        if os.environ.get(cfg.ENV_FALLBACK_MAP["ts_token"]):
            return SaveOutcome.OVERRIDDEN_BY_ENV
        keyring_cleared = _delete_keyring_item("ts_token")
        config_cleared = cfg.ConfigHandler.save_config({"ts_token": ""})
        if not keyring_cleared or not config_cleared:
            cfg.logger.error(
                "Failed to clear stored ts_token (keyring_cleared=%s, config_cleared=%s)",
                keyring_cleared,
                config_cleared,
            )
            return SaveOutcome.FAILED
        return SaveOutcome.SAVED

    return _store_secret(
        "ts_token",
        token,
        cfg.ENV_FALLBACK_MAP["ts_token"],
        clear_config=lambda: cfg.ConfigHandler.save_config({"ts_token": ""}),
        encrypt_to_config=lambda enc: cfg.ConfigHandler.save_config({"ts_token": enc}),
    )


def get_db_password():
    """Get database password from keyring or encrypted config."""
    # 1. 环境变量优先（最高优先级）
    env_password = os.environ.get(cfg.ENV_FALLBACK_MAP["db_password"])
    if env_password:
        cfg.DataSanitizer.register_secret(env_password, sensitive_slot=True)
        return env_password

    # 2. keyring
    try:
        password = cfg.keyring.get_password(cfg.KEYRING_SERVICE_NAME, "db_password")
        if password:
            cfg.DataSanitizer.register_secret(password, sensitive_slot=True)
            return password
    # NOTE(lazy): keyring 操作失败降级到加密配置/忽略. ceiling: keyring 不可用(无 D-Bus/未登录/权限拒绝). upgrade: 引入 keyring 可用性预检或统一 fallback 包装.
    except Exception as e:
        cfg.logger.debug(
            "Failed to get db_password from keyring: %s", cfg.DataSanitizer.sanitize_error(e), exc_info=True
        )

    # 3. 加密配置文件
    user_config = cfg.ConfigHandler.load_config()
    encrypted = user_config.get("db_password_encrypted", "")
    if encrypted:
        decrypted = cfg.ConfigHandler._try_decrypt(encrypted)
        cfg.DataSanitizer.register_secret(decrypted, sensitive_slot=True)
        return decrypted
    return ""


def _delete_keyring_item(item: str) -> bool:
    """删除 keyring 条目（R9：仅打印条目名与脱敏错误，不打印值）。

    「未存储」（``PasswordDeleteError``）视为已清除；keyring 后端整体不可用时，
    该条目本就无法被 ``get_*`` 读取，同样视为无残留，避免无 keyring 的用户
    因清除失败而无法保存数据库配置。其它删除失败返回 False（调用方不得报成功）。
    """
    try:
        cfg.keyring.delete_password(cfg.KEYRING_SERVICE_NAME, item)
        return True
    except cfg.keyring.errors.PasswordDeleteError:  # type: ignore[reportAttributeAccessIssue]  # keyring.errors 运行时可用
        return True
    # NOTE(lazy): keyring 删除失败降级为「视为无残留」. ceiling: keyring 后端整体不可用时条目本就不可读. upgrade: 统一 keyring 可用性预检落地后改为显式清除失败.
    except Exception as e:
        if not is_keyring_available():
            cfg.logger.debug(
                "Keyring unavailable; stored %s cannot be read, treating as cleared: %s",
                item,
                cfg.DataSanitizer.sanitize_error(e),
            )
            return True
        cfg.logger.error("Failed to delete keyring item %s: %s", item, cfg.DataSanitizer.sanitize_error(e))
        return False


def save_db_password(password: str) -> SaveOutcome:
    """保存数据库密码。

    非空走统一的 keyring → AES → 明确失败降级链（环境变量存在时返回
    ``OVERRIDDEN_BY_ENV``，D8-2）。空密码表示**清除**既有凭据：同步删除
    keyring 条目与 ``db_password_encrypted``——否则切换数据库后旧库密码仍会
    被新连接沿用（D1-05）。任一清除失败返回 ``FAILED``（不得报成功）；环境变量
    覆盖时在清除陈旧副本后返回 ``OVERRIDDEN_BY_ENV``，供 UI 告警生效来源。
    """
    if not password:
        keyring_cleared = _delete_keyring_item("db_password")
        config_cleared = cfg.ConfigHandler.save_config({"db_password_encrypted": ""})
        if not keyring_cleared or not config_cleared:
            cfg.logger.error(
                "Failed to clear stored db password (keyring_cleared=%s, config_cleared=%s)",
                keyring_cleared,
                config_cleared,
            )
            return SaveOutcome.FAILED
        if os.environ.get(cfg.ENV_FALLBACK_MAP["db_password"]):
            return SaveOutcome.OVERRIDDEN_BY_ENV
        return SaveOutcome.SAVED
    return _store_secret(
        "db_password",
        password,
        cfg.ENV_FALLBACK_MAP["db_password"],
        clear_config=lambda: cfg.ConfigHandler.save_config({"db_password_encrypted": ""}),
        encrypt_to_config=lambda enc: cfg.ConfigHandler.save_config({"db_password_encrypted": enc}),
    )


def _save_outcome_from_mutation(outcome: config_storage.ConfigMutationOutcome) -> SaveOutcome:
    """配置写三态 → 字段保存结果：``NOT_APPLIED``（目标状态已满足）视为成功。"""
    return SaveOutcome.FAILED if outcome is config_storage.ConfigMutationOutcome.FAILED else SaveOutcome.SAVED


def save_provider_credential(
    provider: str,
    api_key: str | None = None,
    base_url: str | None = None,
    models: list[str] | None = None,
) -> CredentialSaveResult:
    """保存指定 LLM 供应商的凭证（用于跨供应商 failover）。

    按字段（base_url / models / api_key）独立保存并各自报告结果，使 UI 能
    区分"全部失败 / 部分失败 / 未修改"，避免 api_key 无法安全存储时连带
    回滚 base_url / models 的修改且无任何可操作指引（D8-3 / D8-5）。

    D01-07：所有配置修改均经 ``update_config_key_outcome`` 在「文件锁 → RWLock」
    内按单个 provider 局部合并，不再以锁外读到的整张字典回写，避免并发修改不同
    provider 时互相覆盖；keyring 成功后清除该 provider 的旧磁盘密文，降级 AES 前
    先删除旧 keyring 条目，与 ``_store_secret`` 的降级链保持对称。

    D01-10：``api_key=""`` 的清除路径统一复用 :func:`_delete_keyring_item`，keyring
    条目删除失败（后端可用但删除报错）时该字段返回 ``FAILED``，不再吞没异常后
    谎报 ``SAVED``；keyring 后端整体不可用时条目本就不可读，按「已清除」处理。

    Provider key 的环境变量语义与全局凭证不同：``get_provider_credential``
    仅在供应商专属 key 缺失时回退到全局，全局 ``AI_API_KEY`` 环境变量存在
    不应阻止供应商专属 key 的保存，故此处不复用 ``_store_secret`` 的环境
    变量覆盖检查，只对齐其 keyring → AES → 明确失败的降级结构。

    Args:
        provider: 供应商 ID (如 "qwen", "deepseek", "openai")
        api_key: API Key。None 表示不修改，空字符串表示清除，非空表示更新。
        base_url: API 基础 URL。None 表示不修改，空字符串表示清除，非空表示更新。
        models: 该供应商的自定义模型列表。None 表示不修改。

    Returns:
        CredentialSaveResult: 各字段独立结果（None 表示本次未修改该字段）。
    """
    result = CredentialSaveResult()

    def _update_provider_credential(mutate: Callable[[dict], bool]) -> SaveOutcome:
        return _save_outcome_from_mutation(config_storage.update_config_key_outcome("llm_provider_credentials", mutate))

    if base_url is not None:

        def _merge_base_url(section: dict) -> bool:
            cred = section.get(provider)
            merged = dict(cred) if isinstance(cred, dict) else {}
            if base_url:
                if merged.get("base_url") == base_url:
                    return False
                merged["base_url"] = base_url
            else:
                # 以真值判定「有内容需清除」：持久化层默认值为空串，删除后仍会
                # 归一化为 ``""``，若按键存在性判定将永远无法幂等。
                if not merged.get("base_url"):
                    return False
                merged.pop("base_url", None)
            section[provider] = merged
            return True

        result = replace(result, base_url=_update_provider_credential(_merge_base_url))

    if models is not None:
        updated_models = list(models)[-50:]

        def _merge_models(section: dict) -> bool:
            if section.get(provider) == updated_models:
                return False
            section[provider] = updated_models
            return True

        outcome = config_storage.update_config_key_outcome("llm_custom_models", _merge_models)
        result = replace(result, models=_save_outcome_from_mutation(outcome))

    if api_key is not None:

        def _drop_ciphertext(section: dict) -> bool:
            cred = section.get(provider)
            # 以真值判定：持久化层默认 ``api_key_encrypted=""``，仅按键存在性判定
            # 会导致每次 keyring 成功都触发一次无意义的配置写（非幂等）。
            if not isinstance(cred, dict) or not cred.get("api_key_encrypted"):
                return False
            merged = dict(cred)
            merged.pop("api_key_encrypted", None)
            section[provider] = merged
            return True

        if api_key:
            try:
                cfg.keyring.set_password(cfg.KEYRING_SERVICE_NAME, f"ai_api_key_{provider}", api_key)
            # NOTE(lazy): keyring 操作失败降级到加密配置/忽略. ceiling: keyring 不可用(无 D-Bus/未登录/权限拒绝). upgrade: 引入 keyring 可用性预检或统一 fallback 包装.
            except Exception as e:
                cfg.logger.error(
                    "[ConfigHandler] Keyring save failed for %s: %s. Falling back to SecurityManager (lower security).",
                    provider,
                    cfg.DataSanitizer.sanitize_error(e),
                )
                # H-3 对称：降级 AES 前清除陈旧 keyring 条目，防止 keyring 恢复后
                # 旧值覆盖新写入的加密值（对齐 _store_secret 的既有实现）。
                try:
                    cfg.keyring.delete_password(cfg.KEYRING_SERVICE_NAME, f"ai_api_key_{provider}")
                # NOTE(lazy): keyring 操作失败降级到加密配置/忽略. ceiling: keyring 不可用(无 D-Bus/未登录/权限拒绝). upgrade: 引入 keyring 可用性预检或统一 fallback 包装.
                except Exception as del_err:
                    cfg.logger.debug(
                        "Keyring ai_api_key_%s deletion skipped: %s",
                        provider,
                        cfg.DataSanitizer.sanitize_error(del_err),
                        exc_info=True,
                    )
                try:
                    # D02-F01：与 legacy 密钥清理串行（加密 + 提交配置在同一临界区）。
                    with cfg.SecurityManager.credential_write_lock():
                        encrypted_key = cfg.SecurityManager.encrypt_data(api_key)

                        def _merge_encrypted(section: dict) -> bool:
                            cred = section.get(provider)
                            merged = dict(cred) if isinstance(cred, dict) else {}
                            if merged.get("api_key_encrypted") == encrypted_key:
                                return False
                            merged["api_key_encrypted"] = encrypted_key
                            section[provider] = merged
                            return True

                        outcome = config_storage.update_config_key_outcome("llm_provider_credentials", _merge_encrypted)
                    result = replace(result, api_key=_save_outcome_from_mutation(outcome))
                except cfg.SecurityError as se:
                    # 与 save_token/save_db_password 保持一致：SecurityError 携带完整
                    # 解决指引（keyring 安装 / 环境变量），必须传递到 UI 而非降级为通用错误。
                    cfg.logger.error(
                        "[ConfigHandler] Cannot securely store api_key for %s: %s. Use environment variable AI_API_KEY instead.",
                        provider,
                        cfg.DataSanitizer.sanitize_error(se),
                    )
                    result = replace(result, api_key=SaveOutcome.FAILED_NO_SECURE_STORE)
                # NOTE(lazy): 加密/解密失败兜底(密钥变化/数据损坏). ceiling: SecurityManager 密钥未初始化或数据损坏. upgrade: 引入密钥迁移机制或显式提示用户重置.
                except Exception as enc_err:
                    cfg.logger.error(
                        "[ConfigHandler] Failed to encrypt api_key for %s: %s",
                        provider,
                        cfg.DataSanitizer.sanitize_error(enc_err),
                    )
                    result = replace(result, api_key=SaveOutcome.FAILED)
            else:
                # keyring 成功后清除该 provider 的旧磁盘密文：否则 keyring 后续故障时
                # 读路径会回落到过期密文，且 purge_legacy_key_if_safe() 永不清理。
                result = replace(result, api_key=_update_provider_credential(_drop_ciphertext))
        else:
            # D01-10：清空必须复用 _delete_keyring_item 并上报失败——旧 keyring 条目
            # 仍可被 get_provider_credential 读到，"已清除"不可假报；磁盘密文照常
            # 尽力清除，两者任一失败即 FAILED。
            keyring_cleared = _delete_keyring_item(f"ai_api_key_{provider}")
            ciphertext_dropped = _update_provider_credential(_drop_ciphertext)
            if not keyring_cleared:
                cfg.logger.error(
                    "[ConfigHandler] Failed to clear keyring item ai_api_key_%s; api_key reported as failed",
                    provider,
                )
            result = replace(
                result,
                api_key=ciphertext_dropped if keyring_cleared else SaveOutcome.FAILED,
            )

    return result


def get_provider_credential(provider: str, *, fallback_to_global: bool) -> dict:
    """获取指定 LLM 供应商的完整凭证。

    Args:
        provider: 供应商 ID（如 "qwen", "deepseek", "openai"）。
        fallback_to_global: 是否在无供应商专属 key 时回退到全局 ``ai_api_key``。
            关键字限定且**无默认值**，调用方必须显式表态（D8-1）——全局 key 语义上
            属于当前主供应商，跨供应商 failover 复用会使 A 的凭证被发往 B 的 endpoint
            （凭证跨域泄露）。failover / 完整性校验场景传 ``False``；仅当确知 provider
            就是主供应商时才传 ``True``。回退内部的读取顺序为环境变量 ``AI_API_KEY``
            → 全局 keyring → 全局磁盘密文（D01-10，与 ``get_llm_config`` 一致）。

    Returns:
        {"api_key": str | None, "base_url": str, "models": list[str]}
    """
    config = cfg.ConfigHandler.load_config()

    provider_credentials = config.get("llm_provider_credentials", {})
    cred = provider_credentials.get(provider, {})

    api_key = None

    try:
        api_key = cfg.keyring.get_password(cfg.KEYRING_SERVICE_NAME, f"ai_api_key_{provider}")
        if api_key:
            cfg.DataSanitizer.register_secret(api_key)
    # NOTE(lazy): keyring 操作失败降级到加密配置/忽略. ceiling: keyring 不可用(无 D-Bus/未登录/权限拒绝). upgrade: 引入 keyring 可用性预检或统一 fallback 包装.
    except Exception as e:
        cfg.logger.debug(
            "keyring operation failed: %s",
            cfg.DataSanitizer.sanitize_error(e),
            exc_info=True,
        )

    if not api_key and cred.get("api_key_encrypted"):
        try:
            api_key = cfg.SecurityManager.decrypt_data(cred["api_key_encrypted"])
            if api_key:
                cfg.DataSanitizer.register_secret(api_key)
        # NOTE(lazy): 加密/解密失败兜底(密钥变化/数据损坏). ceiling: SecurityManager 密钥未初始化或数据损坏. upgrade: 引入密钥迁移机制或显式提示用户重置.
        except Exception as e:
            cfg.logger.debug(
                "keyring operation failed: %s",
                cfg.DataSanitizer.sanitize_error(e),
                exc_info=True,
            )

    # Fallback to global api_key if provider-specific key not found
    if fallback_to_global and not api_key:
        # D01-10：全局回退的首位是环境变量 AI_API_KEY——它与 get_llm_config 的
        # 读取优先级一致（env > keyring > 磁盘密文），此前遗漏导致「仅设环境变量」
        # 的用户在 failover / 完整性校验里被判定为无凭证。
        env_api_key = os.environ.get(cfg.ENV_FALLBACK_MAP["ai_api_key"])
        if env_api_key:
            cfg.DataSanitizer.register_secret(env_api_key)
            api_key = env_api_key
        else:
            try:
                api_key = cfg.keyring.get_password(cfg.KEYRING_SERVICE_NAME, "ai_api_key")
                if api_key:
                    cfg.DataSanitizer.register_secret(api_key)
            # NOTE(lazy): keyring 操作失败降级到加密配置/忽略. ceiling: keyring 不可用(无 D-Bus/未登录/权限拒绝). upgrade: 引入 keyring 可用性预检或统一 fallback 包装.
            except Exception as e:
                cfg.logger.debug(
                    "keyring operation failed: %s",
                    cfg.DataSanitizer.sanitize_error(e),
                    exc_info=True,
                )

        if not api_key:
            global_encrypted = config.get("ai_api_key")
            if global_encrypted:
                try:
                    api_key = cfg.SecurityManager.decrypt_data(global_encrypted)
                    if api_key:
                        cfg.DataSanitizer.register_secret(api_key)
                # NOTE(lazy): 加密/解密失败兜底(密钥变化/数据损坏). ceiling: SecurityManager 密钥未初始化或数据损坏. upgrade: 引入密钥迁移机制或显式提示用户重置.
                except Exception as e:
                    cfg.logger.debug(
                        "keyring operation failed: %s",
                        cfg.DataSanitizer.sanitize_error(e),
                        exc_info=True,
                    )

    base_url = cred.get("base_url", "")
    if not base_url:
        base_url = LLM_PROVIDERS.get(provider, {}).get("base_url", "")

    custom_models = config.get("llm_custom_models", {})
    provider_models = custom_models.get(provider, cred.get("models", []))

    return {
        "api_key": api_key,
        "base_url": base_url,
        "models": provider_models,
    }


_TOP_LEVEL_CIPHERTEXT_FIELDS: tuple[str, ...] = ("ts_token", "db_password_encrypted", "ai_api_key")


def _config_has_active_ciphertext(config: dict) -> bool:
    """判定快照中是否仍有需要 legacy key 解密的 AES 密文字段。

    只认实际写入磁盘的完整配置快照（由 :func:`storage.strict_config_snapshot`
    提供），且按真实明文密文字段检查，不能以默认缓存（密文字段全空）替代。
    """
    for field in _TOP_LEVEL_CIPHERTEXT_FIELDS:
        if config.get(field):
            return True

    provider_credentials = config.get("llm_provider_credentials") or {}
    if isinstance(provider_credentials, dict):
        for cred in provider_credentials.values():
            if isinstance(cred, dict) and cred.get("api_key_encrypted"):
                return True
    return False


def purge_legacy_key_if_safe() -> bool:
    """D02-F01：安全清理 legacy 明文密钥文件（``.secret.key`` 家族）。

    删除是不可逆的凭证丢失风险，因此判定必须建立在"磁盘真实完整性"之上，且与
    仍在用该 key 加密并提交的写者严格串行：

    1. 无 legacy 密钥文件 → no-op（不读配置、不删除）；
    2. 新鲜读取使用 :func:`storage.strict_config_snapshot`：配置缺失 / 不可读 /
       JSON 损坏 / Pydantic 校验失败 / 安全子域损坏一律抛 ``ConfigFreshReadError``，
       本函数捕获后**保留文件**。不得用 ``load_config``——它失败时降级返回默认
       配置（密文字段全空），会把"读取失败"误判成"无密文"；
    3. 判定的读锁顺序为既有「文件锁 → RWLock」，且删除在锁内完成；
    4. 与密文写者共用 ``SecurityManager.credential_write_lock``：写者持锁覆盖
       "encrypt + save_config" 全程，本函数持锁覆盖"判定 + 删除"全程；锁忙/超时
       即放弃删除（不可把单次锁内检查当作并发安全证明）。

    判定字段：顶层 ``ts_token`` / ``db_password_encrypted`` / ``ai_api_key`` 与
    ``llm_provider_credentials.*.api_key_encrypted``。本函数不做任何自动轮换，
    无法证明安全时始终保留密钥文件。

    Returns:
        True 仅当新鲜读取合法、无任何密文字段且删除成功；
        其余情况（无文件 / 读取或校验失败 / 锁超时 / 仍有密文）均返回 False。
    """
    if not cfg.SecurityManager.has_legacy_key_files():
        return False

    try:
        with cfg.SecurityManager.credential_write_lock():
            with config_storage.strict_config_snapshot() as config:
                if _config_has_active_ciphertext(config):
                    cfg.logger.info("[Secrets] Legacy key files kept: config still references AES-encrypted fields")
                    return False
                removed = cfg.SecurityManager.purge_legacy_key_files()
            if removed:
                cfg.logger.info(
                    "[Secrets] Removed legacy plaintext key files (.secret.key family) after credentials migrated"
                )
            return removed
    except (
        CredentialWriteLockTimeoutError,
        config_storage.ConfigFreshReadError,
        config_storage.ConfigFileLockTimeoutError,
        OSError,
    ) as e:
        cfg.logger.warning(
            "[Secrets] Legacy key files kept: cannot prove disk state is safe: %s",
            cfg.DataSanitizer.sanitize_error(e),
        )
        return False


def validate_failover_credentials() -> list[str]:
    """校验 failover 配置的凭证完整性。

    Returns:
        list[str]: 缺少凭证的供应商列表
    """
    config = cfg.ConfigHandler.load_config()
    failover_models = config.get("llm_failover_models", [])
    missing = []
    seen = set()

    for model in failover_models:
        if "/" in model:
            provider = model.split("/")[0]
            if provider in seen:
                continue
            model_id = model.split("/", 1)[1]
            # D8-1: 必须禁全局回退。failover 目标供应商需要**自己的**专属凭证；
            # 用默认的 fallback_to_global=True 会把无凭证的供应商在全局 key 存在时
            # 误判为已配置，使本校验在最需要它的场景下失效。
            cred = cfg.ConfigHandler.get_provider_credential(provider, fallback_to_global=False)
            if not cred.get("api_key") or (
                model_id and (not cred.get("models") or model_id not in cred["models"])
            ):  # RUF021: 显式括号澄清 and/or 优先级
                missing.append(provider)
                seen.add(provider)

    return missing
