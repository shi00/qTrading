"""DatabaseConfigPanelViewModel — DatabaseConfigPanel 的 ViewModel（CLAUDE.md §3.2 MVVM）。

声明式渲染范式：
- 不可变 state snapshot（DatabaseConfigState frozen dataclass）
- subscribe/_notify 通知机制（View 通过 use_state + use_effect 订阅）
- commands 作为实例方法（消费方可直接调用 save_config/test_connection）

VM 不感知 locale：status_message 用 Message dataclass 产出 (key, params)，
View 渲染时 I18n.get(msg.key, **msg.params)。动态错误消息用 _RAW_MSG_KEY
+ default=params 传递，I18n.get 对不存在的 key 返回 default。

线程模型：
- test_connection/save_config 是 async，在 Flet 事件循环中执行
- ConfigHandler.save_db_config 是同步 IO，通过 ThreadPoolManager offload
- 已持久化配置（含 Keyring 中的数据库密码）由 ``load_config()`` 异步加载，
  构造期不触碰 Keyring（D09-08：渲染/挂载期同步 Keyring IO 会冻结 Flet 主循环）
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace

from data.persistence.db_config_service import ConnectionStatus, DatabaseConfigService
from ui.viewmodels import Message
from ui.viewmodels.config_panel_view_model_base import ConfigPanelViewModelBase
from utils.config.db import DatabaseMode, DatabaseModeResolution, describe_db_env_override
from utils.config_handler import ConfigHandler
from utils.error_classifier import classify_error, get_error_message_key
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.sanitizers import DataSanitizer
from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)

# db_info 的产生依据——连接身份字段。create_if_not_exists 不是连接身份，不参与比较。
_CONNECTION_IDENTITY_KEYS = ("host", "port", "user", "password", "database")


@dataclass(frozen=True)
class _PersistedDatabaseConfig:
    """工作线程一次性读到的已持久化数据库配置（含可选密码与模式解析结果）。"""

    db_config: dict
    password: str
    mode_resolution: DatabaseModeResolution | None


@dataclass(frozen=True)
class DatabaseConfigState:
    """DatabaseConfigPanel 的不可变 state snapshot。

    port 保留原始字符串以支持 validate 检测无效输入（如 "abc"）。
    get_config / validate 时解析为 int。
    """

    # Config fields
    host: str = "localhost"
    port: str = "5432"
    user: str = "postgres"
    password: str = ""
    database: str = "astock"
    create_if_not_exists: bool = True
    # Status fields
    is_verifying: bool = False
    is_saving: bool = False
    status_message: Message | None = None
    status_type: str = "info"  # "success" / "error" / "warning" / "info"
    db_info: Message | None = None
    # UIR-F15-001：当前生效模式 / 待生效模式（设置页身份展示的唯一数据源）
    mode_resolution: DatabaseModeResolution | None = None


class DatabaseConfigPanelViewModel(ConfigPanelViewModelBase[DatabaseConfigState]):
    """ViewModel for DatabaseConfigPanel.

    MVVM + declarative rendering paradigm (CLAUDE.md §3.2):
    - Immutable state snapshot (DatabaseConfigState) via subscribe/_notify
    - Commands as instance methods (stable references)
    - VM 不感知 locale，status_message 用 Message 产出 (key, params)

    消费方（DatabaseTab/OnboardingWizard）直接实例化 VM 以调用 commands
    （save_config/test_connection/reload_config），View 通过 use_state +
    use_effect 订阅 VM state 变化触发重渲染。
    """

    def __init__(
        self,
        on_save_callback: Callable | None = None,
        on_test_success_callback: Callable | None = None,
        on_change: Callable | None = None,
        on_loading_change: Callable[[bool], None] | None = None,
        load_password: bool = False,
        activate_mode_on_save: bool = False,
    ):
        self._on_save_callback = on_save_callback
        self._on_test_success_callback = on_test_success_callback
        self._on_change = on_change
        self._on_loading_change = on_loading_change
        self._load_password = load_password
        # UIR-F15-001：设置页保存外置配置即「切换为外置模式」，引导向导仅保存连接配置
        self._activate_mode_on_save = activate_mode_on_save
        self._state = DatabaseConfigState()
        # 用户已修改字段：`load_config()` 不得用已持久化值覆盖（防丢用户输入）
        self._dirty_fields: set[str] = set()
        # D09-08：配置是否已成功加载（保存前必须为 True，否则不得把空密码写回覆盖已存凭据）
        self._config_loaded = False
        # UIR-F15-001：当前生效模式 / 来源在本进程首次成功加载时冻结（None = 尚未加载）
        self._mode_frozen = False
        self._active_mode: DatabaseMode | None = None
        self._active_source: str | None = None
        self._init_mixin_fields()
        # D09-08: 构造期（渲染/挂载期）零 IO —— 已持久化配置由宿主经
        # page.run_task(vm.load_config) 在挂载 effect 中异步加载（R16）。

    # --- Config loading（D09-08/R16：Keyring/配置 IO 不得在渲染/挂载期同步执行） ---
    # 注意：基类同步骨架 reload_config() 对本 VM 不可用（其 _load_config_to_state 已移除，
    # 同步读 Keyring 违反 R16）；刷新已持久化配置一律调用 load_config()。

    _LOAD_CONFIG_TIMEOUT_SECONDS = 15.0

    def _read_persisted_config(self) -> _PersistedDatabaseConfig:
        """在工作线程读取已持久化配置（同步 IO，禁止在事件循环线程调用）."""
        db_config = ConfigHandler.get_db_config()
        password = ConfigHandler.get_db_password() if self._load_password else ""
        return _PersistedDatabaseConfig(
            db_config=db_config,
            password=password or "",
            mode_resolution=self._resolve_mode(),
        )

    @log_async_operation(
        operation_name="db_panel_load_config",
        threshold_ms=PerfThreshold.EXTERNAL_NETWORK,
    )
    async def load_config(self) -> bool:
        """把已持久化配置异步加载进 state（宿主在挂载 effect 中经 page.run_task 触发）。

        - 读取（含 Keyring 密码）经 IO 线程池 + 15s 兜底，不阻塞 Flet 主循环（R16）；
        - 用户已修改字段（`_dirty_fields`）不被加载结果覆盖；
        - 读取失败/超时：不改写任何字段，以 error 状态显式提示，不伪装为「无配置」（R21）；
        - 首次成功加载时冻结「当前生效模式」，避免保存偏好后把「重启后生效」误显示为已生效。

        Returns:
            是否成功加载。

        Raises:
            asyncio.CancelledError: 取消时显式传播（R2）。
        """
        if self._disposed:
            return False

        try:
            loaded = await asyncio.wait_for(
                ThreadPoolManager().run_async(TaskType.IO, self._read_persisted_config),
                timeout=self._LOAD_CONFIG_TIMEOUT_SECONDS,
            )
        except asyncio.CancelledError:  # R2: CancelledError 必须传播, 不被 except Exception 吞没
            raise
        except Exception as exc:
            # 超时/读取失败不得让首帧默认值冒充「已读取到的空配置」（R21）
            logger.warning(
                "[DatabaseConfigVM] Failed to load persisted config: %s",
                DataSanitizer.sanitize_error(exc),
                exc_info=True,
            )
            self._show_error(Message("error_state_load_failed_message"))
            return False

        if self._disposed:
            return False

        if not self._mode_frozen:
            resolution = loaded.mode_resolution
            self._active_mode = resolution.mode if isinstance(resolution, DatabaseModeResolution) else None
            self._active_source = resolution.source if isinstance(resolution, DatabaseModeResolution) else None
            self._mode_frozen = True

        db_config = loaded.db_config
        changes: dict[str, object] = {}
        if "mode_resolution" not in self._dirty_fields:
            changes["mode_resolution"] = loaded.mode_resolution
        if "host" not in self._dirty_fields:
            changes["host"] = db_config.get("host", "localhost")
        if "port" not in self._dirty_fields:
            changes["port"] = str(db_config.get("port", 5432))
        if "user" not in self._dirty_fields:
            changes["user"] = db_config.get("user", "postgres")
        if "password" not in self._dirty_fields:
            changes["password"] = loaded.password
        if "database" not in self._dirty_fields:
            changes["database"] = db_config.get("database", "astock")
        self._config_loaded = True
        self._set_state(**changes)
        return True

    @staticmethod
    def _resolve_mode() -> DatabaseModeResolution | None:
        try:
            return ConfigHandler.resolve_database_mode()
        except Exception as e:
            logger.warning("[DatabaseConfigVM] resolve_database_mode failed: %s", DataSanitizer.sanitize_error(e))
            return None

    # --- Mode / preference queries (View 通过 VM 访问, 避免直接 import ConfigHandler) ---

    @property
    def is_embedded_mode(self) -> bool:
        """是否为 embedded 模式 (P3-13: View 通过 VM 访问, 避免直接 import ConfigHandler)."""
        return ConfigHandler.is_embedded_mode()

    def load_show_advanced(self) -> bool:
        """读取 db_show_advanced 配置 (P3-13: View 通过 VM 访问)."""
        return bool(ConfigHandler.load_config().get("db_show_advanced", False))

    async def save_show_advanced(self, value: bool) -> None:
        """持久化 db_show_advanced 配置 (P3-13: View 通过 VM 访问; R16: IO offload).

        Raises:
            asyncio.CancelledError: 取消时显式传播 (R2).
        """
        await ThreadPoolManager().run_async(TaskType.IO, ConfigHandler.save_config, {"db_show_advanced": value})

    # --- Mode switching commands (UIR-F15-001) ---

    def _mode_switch_block_reason(self, target: DatabaseMode) -> Message | None:
        """返回禁止写入模式偏好原因；None 表示可写入。"""
        resolution = self._state.mode_resolution
        if resolution is not None and resolution.env_mode is not None and resolution.env_mode is not target:
            return Message("settings_db_mode_env_forced", {"mode": resolution.env_mode.value})
        if self._has_active_database_operation():
            return Message("settings_db_mode_busy")
        return None

    @staticmethod
    def _has_active_database_operation() -> bool:
        """同步/迁移/备份进行中禁止切换模式（lazy import 避免 UI 层加载时依赖 services）。"""
        from services.embedded_pg_maintenance_service import EmbeddedPgMaintenanceService
        from services.task_manager import TaskManager, TaskStatus

        if EmbeddedPgMaintenanceService.has_active_operation():
            return True
        return any(task.status in (TaskStatus.QUEUED, TaskStatus.RUNNING) for task in TaskManager().get_all_tasks())

    def _refresh_mode_resolution(self) -> None:
        resolution = self._resolve_mode()
        if resolution is None:
            return
        if self._active_mode is not None:
            # 保持「当前生效模式 = 进程启动模式」，只刷新 configured_mode（待生效偏好）
            resolution = replace(resolution, mode=self._active_mode, source=self._active_source or "config")
        # 用户操作后已刷新到最新解析结果：迟到的 load_config 不得用旧解析回退展示
        self._dirty_fields.add("mode_resolution")
        self._set_state(mode_resolution=resolution)

    async def _persist_database_mode(self, target: DatabaseMode) -> bool:
        """持久化下次启动模式偏好（严格成功判定，失败不得报成功）。"""
        blocked = self._mode_switch_block_reason(target)
        if blocked is not None:
            self._show_warning(blocked)
            return False
        saved = await ThreadPoolManager().run_async(TaskType.IO, ConfigHandler.save_database_mode, target)
        if saved is not True:
            logger.error(
                "[DatabaseConfigVM] save_database_mode(%s) returned %r; mode not persisted", target.value, saved
            )
            self._show_error(Message("settings_db_mode_save_failed"))
            return False
        self._refresh_mode_resolution()
        return True

    async def switch_to_embedded_mode(self) -> bool:
        """切回内置 PostgreSQL 模式（重启后生效）。"""
        if self._state.is_saving:
            self._show_warning(Message("db_saving_in_progress"))
            return False
        # D09-08：模式偏好写前必须已加载解析结果，否则「环境变量强制模式」等禁止原因
        # 不可知，可能写入永不生效的偏好（R21 类「已知不可信伪装为无限制」）。
        if not self._config_loaded:
            await self.load_config()
            if not self._config_loaded:
                return False
        if not await self._persist_database_mode(DatabaseMode.EMBEDDED):
            return False
        resolution = self._state.mode_resolution
        if resolution is not None and resolution.restart_required:
            self._show_success(Message("settings_db_mode_saved_restart"))
        else:
            self._show_success(Message("db_msg_saved"))
        return True

    # --- Update commands ---

    def update_host(self, value: str) -> None:
        # 连接身份变化即作废旧 db_info，避免展示与当前目标不一致的元信息。
        self._dirty_fields.add("host")
        self._set_state(host=value, db_info=None)
        self._notify_on_change()

    def update_port(self, value: str) -> None:
        self._dirty_fields.add("port")
        self._set_state(port=value, db_info=None)
        self._notify_on_change()

    def update_user(self, value: str) -> None:
        self._dirty_fields.add("user")
        self._set_state(user=value, db_info=None)
        self._notify_on_change()

    def update_password(self, value: str) -> None:
        self._dirty_fields.add("password")
        self._set_state(password=value, db_info=None)
        self._notify_on_change()

    def update_database(self, value: str) -> None:
        self._dirty_fields.add("database")
        self._set_state(database=value, db_info=None)
        self._notify_on_change()

    def update_create_if_not_exists(self, value: bool) -> None:
        self._set_state(create_if_not_exists=value)
        self._notify_on_change()

    # --- get_config / set_config ---

    def get_config(self) -> dict:
        """返回配置字典，port 解析为 int（无效时 fallback 5432）。"""
        try:
            port = int((self._state.port or "").strip() or 5432)
        except (ValueError, TypeError):
            port = 5432
        return {
            "host": self._state.host.strip(),
            "port": port,
            "user": self._state.user.strip(),
            "password": self._state.password,
            "database": self._state.database.strip(),
            "create_if_not_exists": self._state.create_if_not_exists,
        }

    @staticmethod
    def _connection_identity(config: dict) -> dict:
        """提取连接身份子集：判定 db_info 是否仍属于当前配置快照。"""
        return {key: config[key] for key in _CONNECTION_IDENTITY_KEYS}

    def set_config(self, config: dict) -> None:
        """批量更新配置字段。"""
        self._dirty_fields.update(key for key in _CONNECTION_IDENTITY_KEYS if key in config)
        self._set_state(
            host=config.get("host", "localhost"),
            port=str(config.get("port", 5432)),
            user=config.get("user", "postgres"),
            password=config.get("password", ""),
            database=config.get("database", "astock"),
            create_if_not_exists=config.get("create_if_not_exists", False),
        )

    # --- validate ---

    def validate(self) -> tuple[bool, Message | None]:
        """校验配置，返回 (是否有效, 错误 Message | None)。"""
        if not self._state.host.strip():
            return False, Message("wizard_err_host_required", {"default": "Host is required"})

        try:
            port = int((self._state.port or "").strip() or 5432)
            if not (1 <= port <= 65535):
                return False, Message("wizard_err_port_range", {"default": "Port must be between 1 and 65535"})
        except ValueError:
            return False, Message("wizard_err_port_number", {"default": "Port must be a number"})

        if not self._state.user.strip():
            return False, Message("wizard_err_user_required", {"default": "Username is required"})

        if not self._state.database.strip():
            return False, Message("wizard_err_db_required", {"default": "Database name is required"})

        return True, None

    # --- async commands ---

    @log_async_operation(operation_name="db_panel_test_connection", threshold_ms=PerfThreshold.EXTERNAL_NETWORK)
    async def test_connection(self) -> bool:
        """测试数据库连接。"""
        # D09-08：需要密码时先补齐加载，避免用首帧空密码发起必失败的认证（R21 类误导）。
        if self._load_password and not self._config_loaded:
            await self.load_config()
            if not self._config_loaded:
                return False

        is_valid, error_msg = self.validate()
        if not is_valid:
            assert error_msg is not None
            self._show_error(error_msg)
            return False

        if self._state.is_verifying:
            self._show_warning(Message("db_testing_in_progress"))
            return False

        self._set_state(is_verifying=True, db_info=None)
        self._show_warning(Message("db_testing"))
        if self._on_loading_change:
            self._on_loading_change(True)

        try:
            config = self.get_config()

            result = await DatabaseConfigService.test_connection(
                host=config["host"],
                port=config["port"],
                user=config["user"],
                password=config["password"],
                database=config["database"],
            )

            if result.status == ConnectionStatus.SUCCESS:
                self._show_success(self._raw_message(result.message))

                info = await DatabaseConfigService.get_database_info(
                    host=config["host"],
                    port=config["port"],
                    user=config["user"],
                    password=config["password"],
                    database=config["database"],
                )
                # 只有当前配置仍是本次请求捕获的身份时才提交元信息。
                # 验证期间目标被修改则丢弃；若改走后又恢复为同一身份（ABA），
                # 当前配置与快照一致，元信息仍有效，允许提交。
                if info and self._connection_identity(self.get_config()) == self._connection_identity(config):
                    db_info = Message(
                        "db_info_format",
                        {
                            "version": info.version,
                            "size": info.size,
                            "tables": info.table_count,
                        },
                    )
                    self._set_state(db_info=db_info)

                if self._on_test_success_callback:
                    self._on_test_success_callback(config)

                return True

            elif result.status == ConnectionStatus.DATABASE_NOT_FOUND:
                if self._state.create_if_not_exists:
                    self._show_warning(
                        Message(
                            "db_will_create",
                            {"default": "Database not found. Will create on save."},
                        )
                    )
                    if self._on_test_success_callback:
                        self._on_test_success_callback(config)
                    return True
                else:
                    self._show_error(self._raw_message(result.message))
                    return False
            else:
                self._show_error(self._raw_message(result.message))
                return False

        except asyncio.CancelledError:  # R2: CancelledError 必须传播, 不被 except Exception 吞没
            raise
        except ValueError as e:
            logger.warning("[DatabaseConfigVM] ValueError: %s", DataSanitizer.sanitize_error(e))
            logger.debug("[DatabaseConfigVM] ValueError traceback", exc_info=True)
            error_info = classify_error(e, context="db")
            self._show_error(get_error_message_key(error_info))
            return False
        except Exception as e:
            logger.error("[DatabaseConfigVM] Test connection failed: %s", DataSanitizer.sanitize_error(e))
            logger.debug("[DatabaseConfigVM] Test connection failed traceback", exc_info=True)
            error_info = classify_error(e, context="db")
            self._show_error(get_error_message_key(error_info))
            return False
        finally:
            self._set_state(is_verifying=False)
            if self._on_loading_change:
                self._on_loading_change(False)

    @log_async_operation(operation_name="db_panel_save_config", threshold_ms=PerfThreshold.DB_BULK_IO)
    async def save_config(self) -> bool:
        """保存数据库配置（4 步：test → create_if_not_exists → ensure_tables → save）。"""
        if self._state.is_saving:
            self._show_warning(Message("db_saving_in_progress"))
            return False

        # D09-08：需要密码时，state.password 必须来自已加载的持久化值。
        # 加载未完成即保存会把首帧空密码写回覆盖已存凭据（R21 类数据丢失），故先补齐加载；
        # 加载失败时 fail-closed（load_config 已置 error 状态，不伪装为「无配置」）。
        if self._load_password and not self._config_loaded:
            await self.load_config()
            if not self._config_loaded:
                return False

        is_valid, error_msg = self.validate()
        if not is_valid:
            assert error_msg is not None
            self._show_error(error_msg)
            return False

        self._show_warning(Message("db_saving"))
        self._set_state(is_saving=True)

        try:
            config = self.get_config()

            result = await DatabaseConfigService.test_connection(
                host=config["host"],
                port=config["port"],
                user=config["user"],
                password=config["password"],
                database=config["database"],
            )

            if result.status == ConnectionStatus.DATABASE_NOT_FOUND and config["create_if_not_exists"]:
                success, msg = await DatabaseConfigService.create_database(
                    host=config["host"],
                    port=config["port"],
                    user=config["user"],
                    password=config["password"],
                    database=config["database"],
                )
                if not success:
                    self._show_error(self._raw_message(msg))
                    return False
            elif result.status != ConnectionStatus.SUCCESS:
                self._show_error(self._raw_message(result.message))
                return False

            self._show_warning(Message("db_creating_tables"))

            success, msg = await DatabaseConfigService.ensure_tables_exist(
                host=config["host"],
                port=config["port"],
                user=config["user"],
                password=config["password"],
                database=config["database"],
            )

            if not success:
                self._show_error(self._raw_message(msg))
                return False

            saved = await ThreadPoolManager().run_async(
                TaskType.IO,
                ConfigHandler.save_db_config,
                host=config["host"],
                port=config["port"],
                user=config["user"],
                password=config["password"],
                database=config["database"],
            )

            # UIR-F15-002: 必须严格 is True 才报成功。save_db_config 在配置文件写入失败或
            # 密码安全存储失败时返回 False（含「普通字段已写、密码未写」的部分写入），
            # 吞掉返回值会造成假成功：重启后配置丢失，或目标/凭据不配套。
            if saved is not True:
                logger.error(
                    "[DatabaseConfigVM] save_db_config returned %r; configuration not persisted",
                    saved,
                )
                self._show_error(Message("db_save_failed"))
                return False

            # UIR-F15-001：设置页保存外置配置即切换为外置模式（重启后生效）；
            # 模式偏好写入失败必须报错，不得在配置已写后谎称已切换。
            if self._activate_mode_on_save:
                if not await self._persist_database_mode(DatabaseMode.EXTERNAL):
                    return False

            # D1-05: DB_PASSWORD / DATABASE_URL 环境变量优先级高于此处配置，写入的值
            # 运行时不生效；不得报「保存成功」，须显式告警生效来源（VM 产出 Message，
            # View 按当前 locale 渲染）。
            env_override = describe_db_env_override()
            if env_override is not None:
                logger.warning(
                    "[DatabaseConfigVM] %s overrides saved database config; entered values not effective",
                    env_override,
                )
                self._show_warning(Message("secrets_save_overridden", {"env_var": env_override}))
            else:
                resolution = self._state.mode_resolution
                if self._activate_mode_on_save and resolution is not None and resolution.restart_required:
                    self._show_success(Message("settings_db_mode_saved_restart"))
                else:
                    self._show_success(Message("db_msg_saved"))

            if self._on_save_callback:
                self._on_save_callback(config)

            return True

        except asyncio.CancelledError:  # R2: CancelledError 必须传播, 不被 except Exception 吞没
            raise
        except Exception as e:
            logger.error("[DatabaseConfigVM] Save config failed: %s", DataSanitizer.sanitize_error(e))
            logger.debug("[DatabaseConfigVM] Save config failed traceback", exc_info=True)
            error_info = classify_error(e, context="db")
            self._show_error(get_error_message_key(error_info))
            return False
        finally:
            self._set_state(is_saving=False)
