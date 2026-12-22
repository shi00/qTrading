"""配置持久化基础设施：加载/保存/原子写/RWLock/缓存/深合并/迁移。

迁移动期为 review05-E11 拆分产物：逻辑原属 ``utils/config_handler.py`` 的
``ConfigHandler``，仅按域搬移、不改行为。为保持现有 2396 行单测对
``utils.config_handler` 命名空间的 mock 有效，本模块所有共享状态与跨方法访问
一律经 ``cfg = utils.config_handler`` 间接引用。
"""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import json
import os
from collections.abc import Callable
from collections.abc import Iterator
from enum import StrEnum

import filelock
from pydantic import ValidationError

from utils import config_handler as cfg
from utils.config_models import (
    AI_EXTERNAL_ACK_GLOBAL_KEY,
    AppConfig,
    ConfigValidationResult,
    ModelManagementSaveResult,
    SecurityStateCorruptionError,
    get_default_config,
    model_management_payload_fingerprint,
    validate_security_subdomain_integrity,
)
from utils.sanitizers import DataSanitizer

# 跨进程配置文件锁等待上限（§5.1：锁等待有界，超时显示可重试错误）。
_CONFIG_FILE_LOCK_TIMEOUT_SECONDS = 10.0

# 运行期扩展键（非 AppConfig 显式字段，经 extra="allow" 落盘）保留集。
# 这些键由业务模块在运行期写入并跨重启读取，属于用户设置 / 本地完整性基线，
# 启动清理不得按「未知键」删除——否则每次启动都会被清空（配置静默丢失）。
# 新增同类运行期键时须在此登记，或改为登记进 AppConfig（使其成为 DEFAULT_CONFIG 键）。
_PRESERVED_RUNTIME_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "ai_news_max_concurrent",  # utils/config/llm.py：AI 新闻并发上限
        "llm_recent_selections",  # utils/llm_providers.py：最近模型选择记录
        "local_model_sha256",  # services/local_model_manager.py：本地模型完整性基线
        "local_model_sha256_path",  # services/local_model_manager.py：基线对应模型路径
        # utils/config/llm.py：研究配置统一入口（W-18）——研究默认角色与摘要策略
        "agent_research_role",
        "agent_research_summary_enabled",
        "agent_research_summary_keep_messages",
        "agent_research_summary_prompt",
        # utils/config/llm.py：研究预算与执行引擎派发开关（D01-02）——用户在产品设置里的
        # 显式选择（单次研究费用上限 / 是否允许执行引擎派发），启动清理不得删除：
        # 删除即让费用上限静默归零、派发开关每次重启被重置为关闭。刻意不登记进 AppConfig，
        # 以免旧盘异常值（类型不符 / 越界）触发 ValidationError 使整份配置回退默认（AI-04 教训）；
        # 合法性与「未配置」语义仍由 llm.py 的读取侧显式回退承担。
        "agent_research_cost_limit_cny",
        "agent_runtime_launch_allowed",
    }
)

# 动态用户键前缀（同样非 AppConfig 显式字段，经 extra="allow" 落盘）保留集。
# 这些键由业务模块以 ``前缀 + 业务键`` 形式写入并跨重启读取，属用户资产，
# 启动清理不得按「未知键」删除：
# - ai_strategy_prompt_*：单策略自定义 Prompt；
# - strategy_presets_*：策略命名参数预设（Task 4.1）；
# - ai_role_prompt_append_* / ai_role_prompt_version_*：研究角色追加内容与
#   绑定版本（utils/config/llm.py::save_ai_role_prompts，F35 / J26）。
# 新增同类动态键时须在此登记前缀。
_PRESERVED_RUNTIME_CONFIG_PREFIXES: tuple[str, ...] = (
    "ai_strategy_prompt_",
    "strategy_presets_",
    "ai_role_prompt_append_",
    "ai_role_prompt_version_",
)


class ConfigFreshReadError(RuntimeError):
    """新鲜读取时磁盘损坏 / 不可读 / 校验失败（§5.1：禁止静默落默认）。"""


class ConfigFileLockTimeoutError(RuntimeError):
    """跨进程配置文件锁等待超时（可重试）。"""


@contextlib.contextmanager
def _config_file_lock() -> Iterator[filelock.FileLock]:
    """跨进程配置文件锁（filelock，同一路径锁文件）。

    锁顺序固定为「文件锁 → RWLock」；所有会替换配置文件的路径
    （save_config / ensure_defaults / compare_and_save_model_management）同用此顺序，
    锁内重读磁盘，只合并调用方实际变更键，不用旧缓存整字典覆盖新内容（§5.1）。
    RWLock 只保证进程内并发，跨进程互斥由本文件锁承载。
    """
    lock = filelock.FileLock(f"{cfg.CONFIG_FILE}.lock", timeout=_CONFIG_FILE_LOCK_TIMEOUT_SECONDS)
    try:
        with lock:
            yield lock
    except filelock.Timeout as e:
        raise ConfigFileLockTimeoutError(
            f"配置文件锁等待超时（{_CONFIG_FILE_LOCK_TIMEOUT_SECONDS}s），请重试: {DataSanitizer.sanitize_error(e)}"
        ) from e


def _read_disk_dict() -> tuple[dict | None, str | None]:
    """读磁盘原始 JSON（无锁，调用方必须已持「文件锁 → RWLock」）。

    Returns:
        (data, error)：文件不存在返回 (None, None)；损坏 / 不可读返回 (None, 脱敏错误)。
    """
    if not os.path.exists(cfg.CONFIG_FILE):
        return None, None
    try:
        with _open_builtin()(cfg.CONFIG_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        return None, DataSanitizer.sanitize_error(e)
    if not isinstance(data, dict):
        return None, "config root is not an object"
    return data, None


def _open_builtin():
    """返回内置 ``open`` 的可调用对象。

    review05-E11 迁移兼容：原实现在 ``utils/config_handler.py`` 函数体内直接调用未限定
    ``open()``，单测以 ``patch.object(cfg_mod, "open", create=True)`` 在 config_handler
    命名空间注入 mock。move to storage.py 后需经 ``cfg`` 命名空间回退读取该 mock；
    生产路径 ``cfg.open`` 不存在，回退内置 ``open``，行为不变。upgrade: 调用点归零后可删除。
    """
    return getattr(cfg, "open", open)


def _clear_cache() -> None:
    """Clear the in-memory config cache.

    Intended for test isolation only — prevents cross-test state leakage
    when tests modify config on disk.  Production code should never need
    this because ``save_config`` / ``ensure_defaults`` already keep the
    cache in sync.
    """
    with cfg.ConfigHandler._lock.gen_wlock():
        cfg.ConfigHandler._config_cache = None


def get_typed[T](key: str, expected_type: type[T], default: T) -> T:
    """类型安全的通用 getter。

    E12: 当配置值存在但类型转换失败时，不再静默回落默认值，而记 WARNING
    （含配置项名、脱敏后的非法值、实际使用的默认值）。
    """
    config = cfg.ConfigHandler.load_config()
    val = config.get(key, default)
    try:
        if expected_type is bool and isinstance(val, str):
            return expected_type(val.lower() == "true")  # type: ignore[return-value]
        return expected_type(val)  # type: ignore[call-arg]
    except (ValueError, TypeError):
        cfg.logger.warning(
            "[ConfigHandler] Invalid value for %s: %s. Falling back to default: %s",
            key,
            DataSanitizer.sanitize_token(str(val)),
            DataSanitizer.sanitize_token(str(default)),
        )
        return default


def set_typed(key: str, value: object, validator: Callable[..., bool] | None = None) -> bool:
    if validator and not validator(value):
        display_value = DataSanitizer.sanitize_token(str(value)) if key in cfg.SENSITIVE_KEYS else value
        cfg.logger.warning("[ConfigHandler] Validation failed for %s: %s", key, display_value)
        return False
    return cfg.ConfigHandler.save_config({key: value})


def _deep_merge_defaults(current: dict, defaults: dict) -> tuple[dict, bool]:
    """Recursively merge default values into current config.

    Returns:
        (merged_config, dirty) - merged config and whether any changes were made
    """
    result = current.copy()
    dirty = False

    for key, default_val in defaults.items():
        if key not in result:
            result[key] = default_val
            dirty = True
        elif isinstance(default_val, dict) and isinstance(result.get(key), dict):
            nested_result, nested_dirty = cfg.ConfigHandler._deep_merge_defaults(result[key], default_val)
            if nested_dirty:
                result[key] = nested_result
                dirty = True

    return result, dirty


def _normalize_ai_external_acknowledged(config: dict) -> bool:
    """AI-04 / SEC-01 配置迁移：将旧形态 ``ai_external_acknowledged`` 统一为 ``dict[str, int]``。

    迁移历史：
    - AI-04：旧单一 ``bool`` 迁移为 ``{AI_EXTERNAL_ACK_GLOBAL_KEY: bool}``，
      表示用户曾做全局知情确认，避免升级后被迫重复确认。
    - SEC-01：记录值从 ``bool`` 升级为 ``scope_version:int``（确认时的外发范围版本）。
      ``bool True`` / dict 中的 ``True`` 均迁移为版本 1（与当前 AI_EGRESS_SCOPE_VERSION 对齐）。
      旧 ``False`` 等价于未确认，迁移为 0。

    Returns:
        bool: 是否发生了迁移（dirty）。
    """
    val = config.get("ai_external_acknowledged")
    if isinstance(val, bool):
        config["ai_external_acknowledged"] = {AI_EXTERNAL_ACK_GLOBAL_KEY: 1 if val else 0}
        return True
    if isinstance(val, dict):
        dirty = False
        new_dict: dict = {}
        for key, record in val.items():
            if record is True:
                new_dict[key] = 1
                dirty = True
            elif record is False:
                new_dict[key] = 0
                dirty = True
            else:
                new_dict[key] = record
        if dirty:
            config["ai_external_acknowledged"] = new_dict
        return dirty
    return False


def _migrate_custom_models_credentials(current_config: dict) -> bool:
    """迁移 custom_models 中的凭证到 llm_provider_credentials。

    旧格式: llm_custom_models: {provider: {api_key..., base_url..., models...}}
    新格式: llm_custom_models: {provider: [model_id...,]} + llm_provider_credentials。

    Returns:
        bool: 是否进行了迁移。
    """
    custom_models = current_config.get("llm_custom_models", {})
    if not custom_models:
        return False

    needs_migration = False
    provider_credentials = current_config.get("llm_provider_credentials", {})
    cleaned_custom_models: dict[str, list[str]] = {}

    for provider, value in custom_models.items():
        if isinstance(value, list):
            cleaned_custom_models[provider] = [str(m) for m in value]
        elif isinstance(value, dict):
            needs_migration = True

            if value.get("api_key"):
                try:
                    cfg.keyring.set_password(cfg.KEYRING_SERVICE_NAME, f"ai_api_key_{provider}", str(value["api_key"]))
                # NOTE(lazy): keyring 操作失败降级到加密配置/忽略. ceiling: keyring 不可用(无 D-Bus/未登录/权限拒绝). upgrade: 引入 keyring 可用性预检或统一 fallback 包装.
                except Exception as e:
                    cfg.logger.debug(
                        "[ConfigHandler] Config encrypt fallback triggered: %s",
                        DataSanitizer.sanitize_error(e),
                        exc_info=True,
                    )
                    encrypted = cfg.SecurityManager.encrypt_data(str(value["api_key"]))
                    cred = provider_credentials.get(provider, {})
                    cred["api_key_encrypted"] = encrypted
                    provider_credentials[provider] = cred

            if value.get("base_url"):
                cred = provider_credentials.get(provider, {})
                cred["base_url"] = str(value["base_url"])
                provider_credentials[provider] = cred

            if isinstance(value.get("models"), list):
                cleaned_custom_models[provider] = [str(m) for m in value["models"]]

            cfg.logger.info("[ConfigHandler] Migrated credentials from custom_models for provider: %s", provider)

    if needs_migration:
        current_config["llm_custom_models"] = cleaned_custom_models
        current_config["llm_provider_credentials"] = provider_credentials
        cfg.logger.info("[ConfigHandler] Credential migration from custom_models completed")

    for provider, cred in provider_credentials.items():
        if "models" in cred:
            if provider not in cleaned_custom_models and isinstance(cred["models"], list):
                cleaned_custom_models[provider] = [str(m) for m in cred["models"]]
                cfg.logger.info("[ConfigHandler] Migrated 'models' from credentials to custom_models for: %s", provider)

            del cred["models"]
            needs_migration = True
            cfg.logger.info("[ConfigHandler] Removed legacy 'models' from credentials for: %s", provider)

    if needs_migration and cleaned_custom_models:
        current_config["llm_custom_models"] = cleaned_custom_models

    return needs_migration


def _save_json_atomically(data, path):
    """Helper: Atomic write for JSON config.

    D04-001：``path`` 允许是裸文件名（如 ``ASTOCK_CONFIG_FILE=prefs.json``）。
    此时 ``os.path.dirname`` 返回空字符串，不能据此建目录——否则
    ``os.makedirs("")`` 抛 ``FileNotFoundError``，所有保存（含 ``ensure_defaults``）
    失败。仅在存在父目录时创建；临时文件仍与目标同目录，保持 fsync + ``os.replace``
    的原子性。建目录失败不吞：由下方统一异常分支记 error 并返回 False，磁盘原件不变。
    """
    tmp_file = path + ".tmp"
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
            f.flush()
            os.fsync(f.fileno())

        os.replace(tmp_file, path)
        return True
    # NOTE(lazy): 配置文件 IO 失败兜底. ceiling: 系统级磁盘故障/权限拒绝. upgrade: 引入文件可读性预检或重试.
    except Exception as e:
        cfg.logger.error("Atomic save failed for %s: %s", path, DataSanitizer.sanitize_error(e))
        if os.path.exists(tmp_file):
            try:
                os.remove(tmp_file)
            except OSError:
                pass
        return False


def _migrate_config_location() -> None:
    """把 APP_ROOT 下的旧 user_settings.json 一次性迁移到 USER_DATA_ROOT。

    仅在未用 ``ASTOCK_CONFIG_FILE`` 覆盖（即 CONFIG_FILE 为默认用户数据目录路径）、
    新文件缺失、旧文件存在时复制一次；迁移后**保留源文件**，防降级安装失效。
    惰性在读写入口触发，避免 import 副作用；幂等，重复调用为 no-op。

    R04：目标存在性检查（锁内重查）与复制全程持有跨进程文件锁（与
    save_config / compare_and_save_model_management 同一把锁），防止「本进程
    检查通过后、复制落地前，他进程已完成新提交」的交错把新配置用旧副本覆盖
    回退；复制经临时文件 + ``os.replace`` 原子生效，不留半截目标文件。锁等待
    超时按幂等迁移语义警告跳过（下次入口再试）；仅取文件锁、不持 RWLock，
    调用点均在取 RWLock 之前，不改变「文件锁 → RWLock」锁顺序。
    """
    if os.environ.get("ASTOCK_CONFIG_FILE"):
        return
    target = cfg.CONFIG_FILE
    if os.path.exists(target):
        return
    source = cfg._CONFIG_FILE_LEGACY
    if not os.path.exists(source):
        return
    tmp_file = target + ".migrate.tmp"
    try:
        with _config_file_lock():
            # R04：锁内重查——他进程可能已在快速路径检查后完成迁移或写入新提交，
            # 此时不得用旧副本覆盖。
            if os.path.exists(target):
                return
            os.makedirs(os.path.dirname(target), exist_ok=True)
            # 字节级复制到临时文件后原子替换，保留原始内容与注释格式
            # （一次性迁移，非热路径）。
            import shutil

            shutil.copy2(source, tmp_file)
            os.replace(tmp_file, target)
            cfg.logger.info("[ConfigHandler] Migrated user settings to %s", target)
    except ConfigFileLockTimeoutError as e:
        cfg.logger.warning(
            "[ConfigHandler] Config location migration skipped (file lock busy), will retry on next entry: %s",
            DataSanitizer.sanitize_error(e),
        )
    except OSError as e:
        cfg.logger.warning(
            "[ConfigHandler] Config migration from legacy path skipped: %s",
            DataSanitizer.sanitize_error(e),
        )
        if os.path.exists(tmp_file):
            with contextlib.suppress(OSError):
                os.remove(tmp_file)


def ensure_defaults():
    """Ensure default settings exist AND remove unused keys from user_settings.json.

    Uses the cross-process file lock and write lock for the entire
    read-modify-write cycle (§5.1: 文件锁 → RWLock，锁内重读磁盘，防止 TOCTOU
    与跨进程覆盖)。

    F10：磁盘损坏 / 暂不可读时中止补全与清理（不写盘、不动缓存），保留损坏原件
    字节供用户手工恢复——与 save_config 的「损坏拒写」语义对齐，禁止从空 dict
    重建默认覆盖现场（会连带丢失连接凭据、撤销事实与迁移上下文）。

    F08 边界（划归 F10）：磁盘 JSON 合法但已初始化 ``model_management`` 安全子域
    结构损坏（缺安全三键）时同样中止——深合并会把缺失的 ``security_state`` 补成
    默认空安全态（零修订 / 空 grants / 空撤销）洗白后落盘，违反 fail closed。
    """
    _migrate_config_location()
    try:
        with _config_file_lock():
            with cfg.ConfigHandler._lock.gen_wlock():
                data, err = _read_disk_dict()
                if err is not None:
                    cfg.logger.error(
                        "[ConfigHandler] Config file unreadable, keeping file untouched"
                        " (skipping defaults/cleanup): %s",
                        err,
                    )
                    return
                if data is None:
                    current_config = {}
                else:
                    current_config = data
                    try:
                        validate_security_subdomain_integrity(current_config.get("model_management"))
                    except SecurityStateCorruptionError as e:
                        cfg.logger.error(
                            "[ConfigHandler] ensure_defaults: security subdomain corruption,"
                            " aborting to avoid whitewash: %s",
                            DataSanitizer.sanitize_error(e),
                        )
                        return

                dirty = False

                if _normalize_ai_external_acknowledged(current_config):
                    dirty = True

                for key, default_val in cfg.ConfigHandler.DEFAULT_CONFIG.items():
                    if key not in current_config:
                        current_config[key] = default_val
                        dirty = True
                        cfg.logger.info("Initialized default config: %s", key)
                    elif isinstance(default_val, dict) and isinstance(current_config.get(key), dict):
                        nested_result, nested_dirty = cfg.ConfigHandler._deep_merge_defaults(
                            current_config[key], default_val
                        )
                        if nested_dirty:
                            current_config[key] = nested_result
                            dirty = True
                            cfg.logger.info("Updated nested config: %s", key)

                valid_keys = set(cfg.ConfigHandler.DEFAULT_CONFIG.keys())
                existing_keys = list(current_config.keys())
                removed_keys: list[str] = []

                for key in existing_keys:
                    if key.startswith(_PRESERVED_RUNTIME_CONFIG_PREFIXES):
                        # 动态用户键（策略 Prompt / 策略预设 / 研究角色 Prompt 与
                        # 版本绑定）：启动清理只针对废弃的固定配置键，不得删除用户资产。
                        continue
                    if key in _PRESERVED_RUNTIME_CONFIG_KEYS:
                        # 运行期扩展键（非 AppConfig 字段）同样属用户数据/完整性基线，
                        # 启动清理不得删除，否则每次启动即丢失（见上方常量注释）。
                        continue
                    if key not in valid_keys:
                        cfg.logger.info("Removing deprecated/unused config: %s", key)
                        current_config.pop(key)
                        removed_keys.append(key)
                        dirty = True

                if cfg.ConfigHandler._migrate_custom_models_credentials(current_config):
                    dirty = True

                if dirty:
                    success = cfg.ConfigHandler._save_json_atomically(current_config, cfg.CONFIG_FILE)
                    if success:
                        cfg.ConfigHandler._config_cache = current_config
                    cfg.logger.info(
                        "Configuration (defaults & cleanup) synchronized. Cleared deprecated keys: %s",
                        removed_keys,
                    )

    # NOTE(lazy): 配置管理整体兜底避免单点失败阻断流程. ceiling: 配置管理内部逻辑不应抛异常. upgrade: 配置管理内部统一走 classify_error.
    except Exception as e:
        cfg.logger.error("Failed to ensure default config: %s", DataSanitizer.sanitize_error(e))


def load_config():
    """Load config with Read Lock and Validation.

    D8-06: 返回 ``_config_cache`` 的**深拷贝**——嵌套 dict/list 不得与全局缓存
    共享引用，否则调用方原地修改会静默污染全局缓存（浅拷贝只隔离顶层）。

    D01-09: 冷缓存（``_config_cache is None``）的读盘与填缓存在写锁内完成——原实现在
    读锁内写缓存，与并发写者 / ``strict_config_snapshot`` 交错时，先取到旧盘快照的一
    方后写会覆盖已提交的新缓存。缓存命中的快路径仍只取读锁；冷路径先释放读锁再取
    写锁双检（``RWLockFair`` 不可重入，读锁内升级写锁即自锁）。
    """
    _migrate_config_location()
    with cfg.ConfigHandler._lock.gen_rlock():
        if cfg.ConfigHandler._config_cache is not None:
            return copy.deepcopy(cfg.ConfigHandler._config_cache)
    with cfg.ConfigHandler._lock.gen_wlock():
        # 双检：等待写锁期间可能已有写者提交并填好缓存，命中即不再读盘。
        if cfg.ConfigHandler._config_cache is not None:
            return copy.deepcopy(cfg.ConfigHandler._config_cache)
        return _load_config_cold_into_cache()


def _load_config_cold_into_cache():
    """冷缓存读盘、校验并填充 ``_config_cache``；调用方必须已持写锁。

    锁顺序约束：本函数只读磁盘，不取配置文件锁——持 RWLock 时再取文件锁会反转
    「文件锁 → RWLock」既定顺序。写锁不可重入，故块内不得调用任何会再取 RWLock
    的配置 API（``load_config`` / ``get_typed`` 等），否则自锁。
    """
    if os.path.exists(cfg.CONFIG_FILE):
        try:
            with _open_builtin()(cfg.CONFIG_FILE, encoding="utf-8") as f:
                raw_data = json.load(f)
                # AI-04: 先把旧 bool 形态迁移为 dict，否则 AppConfig.model_validate 会
                # 因类型不符抛 ValidationError，导致整份配置回退默认（丢失其它配置）。
                # 此处仅做读时内存迁移（不落盘：读路径保存需取文件锁，会与持锁写者交错）；
                # 持久化由 ensure_defaults（写锁）及后续 save_config 复用归一化后的缓存完成。
                _normalize_ai_external_acknowledged(raw_data)
                # F10：与 F08 同一损坏语义——已初始化安全子域结构损坏时禁止把
                # Pydantic 默认值补出的空安全态装入缓存（缓存命中路径不再校验，
                # 不变量改为「所有缓存写入点均已校验或中止」）。此处沿用本函数对
                # ValidationError 的既有降级语义（显式记日志 + 落默认缓存，不写回
                # 磁盘）；安全关键消费方按契约走 read_model_management_fresh（fail closed）。
                try:
                    validate_security_subdomain_integrity(raw_data.get("model_management"))
                except SecurityStateCorruptionError as e:
                    cfg.logger.error(
                        "[ConfigHandler] Config security subdomain corruption, using defaults (file preserved): %s",
                        DataSanitizer.sanitize_error(e),
                    )
                    cfg.ConfigHandler._config_cache = get_default_config()
                    return copy.deepcopy(cfg.ConfigHandler._config_cache)
                validated = AppConfig.model_validate(raw_data)
                cfg.ConfigHandler._config_cache = validated.model_dump()
                return copy.deepcopy(cfg.ConfigHandler._config_cache)
        except ValidationError as e:
            cfg.logger.warning("[ConfigHandler] Config validation failed: %s", DataSanitizer.sanitize_error(e))
            cfg.ConfigHandler._config_cache = get_default_config()
            return copy.deepcopy(cfg.ConfigHandler._config_cache)
        # NOTE(lazy): 配置文件 IO 失败兜底. ceiling: 系统级磁盘故障/权限拒绝. upgrade: 引入文件可读性预检或重试.
        except Exception as e:
            cfg.logger.warning(
                "[ConfigHandler] Failed to load config file, using defaults: %s",
                DataSanitizer.sanitize_error(e),
            )
            cfg.ConfigHandler._config_cache = get_default_config()
            return copy.deepcopy(cfg.ConfigHandler._config_cache)
    return {}


def load_config_with_validation() -> ConfigValidationResult:
    """加载配置并返回验证详情 (供 UI 层使用)."""
    _migrate_config_location()
    with cfg.ConfigHandler._lock.gen_rlock():
        if os.path.exists(cfg.CONFIG_FILE):
            try:
                with _open_builtin()(cfg.CONFIG_FILE, encoding="utf-8") as f:
                    raw_data = json.load(f)
                    # AI-04: 读时内存迁移旧 bool 形态，与 load_config 一致（同样不落盘避免读锁取写锁死锁）。
                    _normalize_ai_external_acknowledged(raw_data)
                    validated = AppConfig.model_validate(raw_data)
                    return ConfigValidationResult(
                        is_valid=True,
                        config=validated.model_dump(),
                        errors=[],
                        used_defaults=False,
                    )
            except ValidationError as e:
                errors = []
                for err in e.errors():
                    err_str = str(err)
                    if err.get("input") is not None and err.get("loc") and err["loc"][-1] in cfg.SENSITIVE_KEYS:
                        err_str = err_str.replace(str(err["input"]), "***")
                    errors.append(err_str)
                return ConfigValidationResult(
                    is_valid=False,
                    config=get_default_config(),
                    errors=errors,
                    used_defaults=True,
                )
            # NOTE(lazy): 配置验证失败降级返回错误详情不阻断 UI. ceiling: 配置验证逻辑异常. upgrade: 配置验证统一走 classify_error.
            except Exception as e:
                return ConfigValidationResult(
                    is_valid=False,
                    config={},
                    errors=[DataSanitizer.sanitize_error(e)],
                    used_defaults=False,
                )
        return ConfigValidationResult(
            is_valid=True,
            config=get_default_config(),
            errors=[],
            used_defaults=True,
        )


def save_config(config_data, replace=False):
    """Save config with File Lock, Write Lock, Validation and Atomic Write.

    :param config_data: Dict to save
    :param replace: If True, replaces entire config with config_data. If False, merges.

    §5.1: 锁顺序固定「文件锁 → RWLock」；锁内重读磁盘为基底，只合并调用方
    实际变更键，不用旧缓存整字典覆盖新内容（防止跨进程丢失他进程写入）。
    磁盘损坏时中止保存返回 False，不以空/缓存基底覆盖损坏文件（保留用户
    可手工恢复现场）。
    """
    _migrate_config_location()
    try:
        with _config_file_lock():
            with cfg.ConfigHandler._lock.gen_wlock():
                # D01-09：磁盘现状的读取与安全子域判定对 merge / replace 两条路径统一
                # 执行——替换路径若跳过磁盘判定，磁盘上已初始化但结构损坏的安全子域
                # 会被 payload 的 Pydantic 默认值补成空安全态后落盘（fail open）。
                data, err = _read_disk_dict()
                if err is not None:
                    cfg.logger.error(
                        "[ConfigHandler] Config file unreadable, aborting save to avoid overwrite: %s", err
                    )
                    return False
                if data is not None:
                    # F08/F10 纵深拦截：磁盘安全子域已初始化但结构损坏时中止，
                    # 禁止经 model_validate 默认值补全洗白后落盘（JSON 损坏已由
                    # 上方 err 分支拒写，此处补齐「合法 JSON + 结构损坏」的拒写面）。
                    try:
                        validate_security_subdomain_integrity(data.get("model_management"))
                    except SecurityStateCorruptionError as e:
                        cfg.logger.error(
                            "[ConfigHandler] save_config: security subdomain corruption,"
                            " aborting to avoid whitewash: %s",
                            DataSanitizer.sanitize_error(e),
                        )
                        return False
                if replace:
                    current_config = config_data.copy()
                else:
                    if data is not None:
                        # AI-04/SEC-01: 磁盘基底与 load_config 对称，先归一化旧形态，
                        # 否则 model_validate 因类型不符抛 ValidationError → 静默 False。
                        _normalize_ai_external_acknowledged(data)
                        current_config = data
                    elif cfg.ConfigHandler._config_cache is not None:
                        current_config = cfg.ConfigHandler._config_cache.copy()
                    else:
                        current_config = {}
                    current_config.update(config_data)
                # F09 遗留①纵深拦截：合并 / 替换结果的安全子域仍须结构完整——普通
                # save_config 按契约不得携带 model_management 域（该域只走 CAS），
                # 调用方若经此入口带入部分安全子域，禁止以 Pydantic 默认值洗白落盘。
                # D01-09：校验从 merge 分支移出，``replace=True`` 替换路径同样执行——
                # 替换路径以调用方 payload 为整份基底，跳过校验即可清空安全态落盘。
                try:
                    validate_security_subdomain_integrity(current_config.get("model_management"))
                except SecurityStateCorruptionError as e:
                    cfg.logger.error(
                        "[ConfigHandler] save_config: security subdomain incomplete, aborting: %s",
                        DataSanitizer.sanitize_error(e),
                    )
                    return False

                try:
                    validated = AppConfig.model_validate(current_config)
                    current_config = validated.model_dump()
                except ValidationError as e:
                    cfg.logger.error("[ConfigHandler] Invalid config data: %s", DataSanitizer.sanitize_error(e))
                    return False

                success = cfg.ConfigHandler._save_json_atomically(current_config, cfg.CONFIG_FILE)

                if success:
                    cfg.ConfigHandler._config_cache = current_config
                    return True
                return False
    # NOTE(lazy): 配置管理整体兜底避免单点失败阻断流程. ceiling: 配置管理内部逻辑不应抛异常. upgrade: 配置管理内部统一走 classify_error.
    except Exception as e:
        cfg.logger.error("Error saving config: %s", DataSanitizer.sanitize_error(e))
        return False


class ConfigMutationOutcome(StrEnum):
    """``update_config_key_outcome`` 的三态结果（区分「无变更」与「写失败」）。

    - ``COMMITTED``: 变更已落盘且缓存已同步。
    - ``NOT_APPLIED``: ``mutate`` 回调判定无需变更（如目标条目不存在），未写盘；
      磁盘与缓存保持已提交值，这不是存储故障。
    - ``FAILED``: 存储未能提交（读盘失败 / 安全子域损坏 / schema 校验失败 /
      原子写失败 / 锁超时 / 未预期异常），磁盘与缓存保持已提交值（不半提交）。
    """

    COMMITTED = "committed"
    NOT_APPLIED = "not_applied"
    FAILED = "failed"


def update_config_key_outcome(key: str, mutate: Callable[[dict], bool]) -> ConfigMutationOutcome:
    """在「文件锁 → RWLock」内对单个顶层键执行 read-modify-write（D02-F06）。

    与 ``save_config`` 的区别：调用方不在锁外构造整份嵌套 dict 作为覆盖值，
    而是在锁内基于磁盘现值就地修改——避免两个进程各自持有旧快照时，其中一方
    对该顶层键写入的整段嵌套内容覆盖掉另一方已提交的条目。

    Args:
        key: 顶层配置键（如 ``strategy_presets_<strategy_key>``）。
        mutate: 锁内回调，收到该键磁盘现值的深拷贝（缺失或非 dict 时为空 dict），
            就地修改；返回 True 表示需要落盘，False 表示无需变更（不写盘）。

    Returns:
        三态结果：``COMMITTED`` 已提交；``NOT_APPLIED`` 回调判定无需变更（未写盘）；
        ``FAILED`` 存储未能提交——后两者磁盘与本进程缓存均保持上次已提交值（不半提交）。

    磁盘损坏与安全子域结构损坏沿用 ``save_config`` 的 fail-closed 拒写语义，
    不以空基底或缓存基底覆盖损坏文件。
    """
    _migrate_config_location()
    try:
        with _config_file_lock():
            with cfg.ConfigHandler._lock.gen_wlock():
                data, err = _read_disk_dict()
                if err is not None:
                    cfg.logger.error(
                        "[ConfigHandler] update_config_key: config file unreadable, aborting save: %s", err
                    )
                    return ConfigMutationOutcome.FAILED
                if data is not None:
                    try:
                        validate_security_subdomain_integrity(data.get("model_management"))
                    except SecurityStateCorruptionError as e:
                        cfg.logger.error(
                            "[ConfigHandler] update_config_key: security subdomain corruption, aborting: %s",
                            DataSanitizer.sanitize_error(e),
                        )
                        return ConfigMutationOutcome.FAILED
                    _normalize_ai_external_acknowledged(data)
                    current_config = data
                elif cfg.ConfigHandler._config_cache is not None:
                    current_config = cfg.ConfigHandler._config_cache.copy()
                else:
                    current_config = {}

                raw_section = current_config.get(key)
                section = copy.deepcopy(raw_section) if isinstance(raw_section, dict) else {}
                if not mutate(section):
                    return ConfigMutationOutcome.NOT_APPLIED
                current_config[key] = section

                try:
                    validated = AppConfig.model_validate(current_config)
                    final_config = validated.model_dump()
                except ValidationError as e:
                    cfg.logger.error(
                        "[ConfigHandler] update_config_key: invalid config data: %s",
                        DataSanitizer.sanitize_error(e),
                    )
                    return ConfigMutationOutcome.FAILED

                if not cfg.ConfigHandler._save_json_atomically(final_config, cfg.CONFIG_FILE):
                    return ConfigMutationOutcome.FAILED
                cfg.ConfigHandler._config_cache = final_config
                return ConfigMutationOutcome.COMMITTED
    except ConfigFileLockTimeoutError as e:
        cfg.logger.error("[ConfigHandler] update_config_key: file lock timeout: %s", DataSanitizer.sanitize_error(e))
        return ConfigMutationOutcome.FAILED
    # NOTE(lazy): 配置管理整体兜底避免单点失败阻断流程. ceiling: 配置管理内部逻辑不应抛异常. upgrade: 配置管理内部统一走 classify_error.
    except Exception as e:
        cfg.logger.error("update_config_key failed: %s", DataSanitizer.sanitize_error(e))
        return ConfigMutationOutcome.FAILED


def update_config_key(key: str, mutate: Callable[[dict], bool]) -> bool:
    """兼容包装：仅返回是否已提交（``False`` 同时覆盖「无变更」与「写失败」）。

    需要区分「回调判定无需变更」与「存储写入失败」时，改用
    :func:`update_config_key_outcome`。
    """
    return update_config_key_outcome(key, mutate) is ConfigMutationOutcome.COMMITTED


def _litellm_connections_missing_provider(model_management: object) -> list[str]:
    """列出 ``litellm_chat`` 连接中 ``provider`` 为空的 ``connection_id``（D6-02）。

    云端外发许可绑定要求非空 provider（:func:`utils.egress_ack.bind_egress_ack_permit`
    以空 provider fail-closed）。仅约束**草稿保存**：安全 / 迁移命令不因既有历史空
    provider 连接被连带阻断（否则无法经激活流程修复），读路径同样保持宽容。
    """
    if not isinstance(model_management, dict):
        return []
    connections = model_management.get("connections")
    if not isinstance(connections, list):
        return []
    missing: list[str] = []
    for connection in connections:
        if not isinstance(connection, dict):
            continue
        if connection.get("adapter_kind") != "litellm_chat":
            continue
        provider = connection.get("provider")
        if not isinstance(provider, str) or not provider.strip():
            missing.append(str(connection.get("connection_id", "")))
    return missing


def compare_and_save_model_management(
    expected_revision: int,
    payload: dict,
    operation_id: str,
    *,
    update_security_state: bool = False,
    update_migration_state: bool = False,
) -> ModelManagementSaveResult:
    """CAS 保存 model_management 域（§5.2）。

    锁顺序固定「文件锁 → RWLock」；锁内重读磁盘比对 revision，成功时把
    config_revision+1 与 last_config_commit 回执随同一次 os.replace 落盘。
    结果明确前不自动重试、不轮换凭据、不回滚（由调用方决定下一步）。

    update_security_state=False（save_draft 草稿路径）：payload 携带的安全键被
    无条件剥离（草稿不能修改 security_state）；磁盘已有安全域时回填磁盘现值，
    首次合法初始化（磁盘无安全域）交由 schema 默认值落出明确空安全状态
    （零修订 / 空 grants / 空撤销）。
    update_security_state=True（安全命令专用路径）：payload 安全子域原样提交。

    F07：迁移子域（migration_state / migration_transition）由迁移专用命令独占
    （begin_migration / seal_legacy / activate，须传 update_migration_state=True）。
    update_migration_state=False（草稿 / 安全命令路径）：payload 携带的迁移键被
    无条件剥离（普通保存不得修改迁移状态、不得删除切换屏障）；磁盘已有迁移
    子域时回填磁盘现值——否则 draining/sealed 屏障会被一次普通草稿保存清掉，
    pending 的旧链准入可重新变 allowed；首次初始化（磁盘无迁移子域）交由
    schema 默认值落出明确初始态（pending / 无屏障）。
    update_migration_state=True（迁移命令专用路径）：payload 迁移子域原样提交。

    F08：磁盘上已初始化的安全子域存在结构损坏（安全键缺失等）时确定不提交
    （not_committed），禁止把损坏经 Pydantic 默认值洗白为合法空安全态后落盘。

    F09：剥离不依赖磁盘已有安全域——无文件 / 旧配置首次初始化时 payload 自带
    grants 同样不得经草稿入口写入（授权只能来自安全命令）。

    F11：提交三态按阶段区分——写前故障确定未提交（not_committed，零写）；
    os.replace 成功后（缓存更新 / 结果构造 / 锁退出）故障不得据异常推断未提交，
    总异常分支按相同锁顺序读回磁盘凭回执确认：回执 operation_id 匹配即
    committed，无法证明则 commit_unknown（可能已提交，调用方不得据此重试 /
    轮换凭据 / 回滚）。
    """
    _migrate_config_location()
    # F11：操作身份在进入写路径前保留，替换后故障的读回确认不依赖写路径中的变量状态
    confirm_operation_id = operation_id
    replaced = False
    try:
        with _config_file_lock():
            with cfg.ConfigHandler._lock.gen_wlock():
                data, err = _read_disk_dict()
                if err is not None:
                    cfg.logger.error("[ConfigHandler] compare_and_save: config file unreadable, aborting: %s", err)
                    return ModelManagementSaveResult(status="not_committed")

                base = data if data is not None else {}
                disk_mm = base.get("model_management")
                try:
                    validate_security_subdomain_integrity(disk_mm)
                except SecurityStateCorruptionError as e:
                    cfg.logger.error(
                        "[ConfigHandler] compare_and_save: security subdomain corruption, aborting: %s",
                        DataSanitizer.sanitize_error(e),
                    )
                    return ModelManagementSaveResult(status="not_committed")
                if isinstance(disk_mm, dict):
                    try:
                        current_revision = int(disk_mm.get("config_revision", 1))
                    except (TypeError, ValueError):
                        current_revision = 1
                else:
                    current_revision = 1

                if current_revision != expected_revision:
                    return ModelManagementSaveResult(status="revision_conflict", current_revision=current_revision)

                merged_mm = copy.deepcopy(payload)
                if not update_security_state:
                    # F09：草稿路径无条件剥离输入安全子域（授权只能经安全命令修改），
                    # 不依赖磁盘已有安全域；磁盘已有安全域时以磁盘现值为准，首次合法
                    # 初始化（磁盘无安全域）保持缺失，由 schema 默认值落出明确空安全态。
                    merged_mm.pop("security_state", None)
                    if isinstance(disk_mm, dict) and "security_state" in disk_mm:
                        merged_mm["security_state"] = copy.deepcopy(disk_mm["security_state"])
                if not update_migration_state:
                    # F07：迁移子域由迁移专用命令独占——普通保存（草稿 / 安全命令）
                    # 无条件剥离输入迁移键，磁盘已有迁移子域时回填磁盘现值，
                    # 防止 draining/sealed 屏障被普通保存清掉或 pending 被草稿改写；
                    # 首次初始化（磁盘无迁移子域）保持缺失，由 schema 默认值落出
                    # 明确初始态（pending / 无屏障）。
                    merged_mm.pop("migration_state", None)
                    merged_mm.pop("migration_transition", None)
                    if isinstance(disk_mm, dict):
                        if "migration_state" in disk_mm:
                            merged_mm["migration_state"] = copy.deepcopy(disk_mm["migration_state"])
                        if "migration_transition" in disk_mm:
                            merged_mm["migration_transition"] = copy.deepcopy(disk_mm["migration_transition"])

                if not update_security_state and not update_migration_state:
                    # D6-02：仅约束草稿保存（连接定义唯一写入路径）——litellm_chat 连接
                    # provider 为空时外发许可绑定必抛 ValueError（派发准备阶段零出站
                    # 失败）；安全 / 迁移命令不因既有历史空 provider 连接被连带阻断
                    # （否则无法经激活流程修复），读路径亦保持宽容。
                    missing_provider = _litellm_connections_missing_provider(merged_mm)
                    if missing_provider:
                        cfg.logger.warning(
                            "[ConfigHandler] compare_and_save: litellm_chat connections missing provider %s, aborting",
                            missing_provider,
                        )
                        return ModelManagementSaveResult(status="not_committed", current_revision=current_revision)

                committed_revision = current_revision + 1
                merged_mm["config_revision"] = committed_revision
                merged_mm["last_config_commit"] = {
                    "operation_id": operation_id,
                    "committed_revision": committed_revision,
                    "payload_fingerprint": model_management_payload_fingerprint(merged_mm),
                    "committed_at": dt.datetime.now(dt.UTC).isoformat(),
                }

                new_config = copy.deepcopy(base)
                new_config["model_management"] = merged_mm

                try:
                    validated = AppConfig.model_validate(new_config)
                except ValidationError as e:
                    cfg.logger.error(
                        "[ConfigHandler] compare_and_save: invalid payload, aborting: %s",
                        DataSanitizer.sanitize_error(e),
                    )
                    return ModelManagementSaveResult(status="not_committed", current_revision=current_revision)

                final_config = validated.model_dump()
                if not cfg.ConfigHandler._save_json_atomically(final_config, cfg.CONFIG_FILE):
                    return ModelManagementSaveResult(status="not_committed", current_revision=current_revision)
                # F11：os.replace 已完成，此后故障进入读回确认分支（不臆断未提交）
                replaced = True
                cfg.ConfigHandler._config_cache = final_config
                return ModelManagementSaveResult(
                    status="committed",
                    current_revision=committed_revision,
                    committed_revision=committed_revision,
                    last_config_commit=final_config["model_management"].get("last_config_commit"),
                )
    except ConfigFileLockTimeoutError:
        return ModelManagementSaveResult(status="lock_timeout", current_revision=None)
    # NOTE(lazy): 配置管理整体兜底避免单点失败阻断流程. ceiling: 配置管理内部逻辑不应抛异常. upgrade: 配置管理内部统一走 classify_error.
    except Exception as e:
        cfg.logger.error("compare_and_save_model_management failed: %s", DataSanitizer.sanitize_error(e))
        if replaced:
            # F11：替换已成功，异常不构成未提交证据——同锁顺序读回凭回执裁决
            return _confirm_commit_after_replace(confirm_operation_id)
        return ModelManagementSaveResult(status="not_committed")


@contextlib.contextmanager
def strict_config_snapshot() -> Iterator[dict]:
    """在「文件锁 → RWLock」内新鲜读取并校验完整配置，锁保持到 ``with`` 退出。

    与 ``load_config`` 的降级语义相反：磁盘缺失 / 不可读 / JSON 损坏 / 校验失败 /
    已初始化安全子域损坏（F08）一律抛 :class:`ConfigFreshReadError`，禁止用
    ``get_default_config()``（密文字段全空）冒充磁盘现状。调用方可在 ``with`` 块内
    基于该快照做不可逆判定（如清理密钥文件），期间其他配置写者被文件锁挡在外面。

    D01-09：锁内会刷新 ``_config_cache``，故 RWLock 取写锁——原读锁下写缓存会与其他
    读路径（``load_config`` 冷缓存）交错，以旧盘快照覆盖已提交缓存。块内因此不得调用
    会再次获取配置文件锁或 RWLock 的配置 API（文件锁与 ``RWLockFair`` 都不可重入）。
    """
    _migrate_config_location()
    with _config_file_lock():
        with cfg.ConfigHandler._lock.gen_wlock():
            data, err = _read_disk_dict()
            if err is not None:
                raise ConfigFreshReadError(f"config file unreadable: {err}")
            if data is None:
                raise ConfigFreshReadError("config file does not exist")
            try:
                _normalize_ai_external_acknowledged(data)
                validate_security_subdomain_integrity(data.get("model_management"))
                validated = AppConfig.model_validate(data)
            except ValidationError as e:
                raise ConfigFreshReadError(f"config validation failed: {DataSanitizer.sanitize_error(e)}") from e
            except SecurityStateCorruptionError as e:
                raise ConfigFreshReadError(f"security subdomain corruption: {DataSanitizer.sanitize_error(e)}") from e
            fresh = validated.model_dump()
            cfg.ConfigHandler._config_cache = fresh
            yield copy.deepcopy(fresh)


def read_model_management_fresh() -> dict:
    """新鲜读取完整配置（§5.2）：磁盘为唯一事实源，绕过进程内缓存。

    成功时刷新进程内缓存并返回深拷贝完整配置 dict（model_management 域由
    调用方按 ``fresh["model_management"]`` 取用）。磁盘损坏 / 不可读 /
    校验失败 / 已初始化安全子域结构损坏（F08）时抛 :class:`ConfigFreshReadError`，
    禁止静默落默认。
    """
    with strict_config_snapshot() as fresh:
        return fresh


def _confirm_commit_after_replace(operation_id: str) -> ModelManagementSaveResult:
    """F11：os.replace 成功后故障的提交结果确认（同锁顺序「文件锁 → RWLock」读回）。

    调用时机为 CAS 主流程已退出全部锁（异常传播使 with 释放），此处经
    :func:`read_model_management_fresh` 重新按固定锁顺序新鲜读取：回执
    ``last_config_commit.operation_id`` 与本次操作身份匹配即确认 committed
    （fresh read 校验通过并刷新缓存）；磁盘不可读 / 锁超时 / 回执已被后续
    写入替换均属无法证明，保守返回 commit_unknown——不得据异常推断未提交，
    由调用方经 resolve_save_outcome 恢复或保守处置（不自动重试 / 轮换凭据 /
    回滚）。CancelledError 为 BaseException 子类，不被 except Exception 捕获，
    始终传播（R2）。
    """
    try:
        fresh = read_model_management_fresh()
    except Exception as e:
        cfg.logger.error(
            "[ConfigHandler] compare_and_save: post-replace confirmation unreadable: %s",
            DataSanitizer.sanitize_error(e),
        )
        return ModelManagementSaveResult(status="commit_unknown")
    mm = fresh.get("model_management")
    if not isinstance(mm, dict):
        return ModelManagementSaveResult(status="commit_unknown")
    receipt = mm.get("last_config_commit")
    if not (isinstance(receipt, dict) and receipt.get("operation_id") == operation_id):
        # 回执缺失 / 非对象 / 已被后续提交覆写：不能证明本次提交结果
        return ModelManagementSaveResult(status="commit_unknown", current_revision=mm.get("config_revision"))
    try:
        committed_revision = int(mm["config_revision"])
    except (KeyError, TypeError, ValueError):
        return ModelManagementSaveResult(status="commit_unknown")
    receipt_revision = receipt.get("committed_revision")
    return ModelManagementSaveResult(
        status="committed",
        current_revision=committed_revision,
        committed_revision=int(receipt_revision) if isinstance(receipt_revision, int) else committed_revision,
        last_config_commit=receipt,
    )


def _persist_migration(update: dict, migration_name: str) -> bool:
    """P3-Config-Return-Propagation-Gaps: 读时迁移路径持久化助手。

    Returns:
        True 表示 save_config 成功；False 表示失败（已记 warning，调用方可忽略）。
    """
    success = cfg.ConfigHandler.save_config(update)
    if not success:
        cfg.logger.warning(
            "[ConfigHandler] config migration failed: %s (will retry on next startup)",
            migration_name,
        )
    return success


def get_config(key, default=None):
    config = cfg.ConfigHandler.load_config()
    return config.get(key, default)


def get_setting(key, default=None):
    config = cfg.ConfigHandler.load_config()
    return config.get(key, default)
