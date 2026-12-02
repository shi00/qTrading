"""SystemSettingsViewModel — SystemTab 配置编排 ViewModel (Task 5.2).

承担 SystemTab 中语言/主题/线程池/DB pool/proxy 等业务编排（CLAUDE.md §3.2 MVVM）。

设计要点：
- frozen state snapshot (SystemSettingsState dataclass)
- subscribe/_notify 通知机制（View 通过 use_viewmodel 订阅触发重渲染）
- commands 作为实例方法（async, 在 Flet 事件循环中执行）
- 同步阻塞 ConfigHandler 写入通过 ThreadPoolManager.run_async offload (R16)
- R2: asyncio.CancelledError 显式 raise, 不被 except Exception 吞没
- 重复提交检测：is_saving=True 时拒绝新提交

不感知 locale：状态字段为字符串值（如 'zh_CN'），View 渲染时按当前 locale 翻译。

注：本 VM 仅承担 system_tab.py 中除 TierApiPanel 之外的配置编排。
档位/probe 编排保留在 SystemViewModel 中（职责分离）。
"""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from core.i18n import LOCALE_MAP, SUPPORTED_LOCALES
from ui.viewmodels.observable_mixin import ObservableViewModelMixin
from utils.config.secrets import is_keyring_available
from utils.config_handler import ConfigHandler
from utils.sanitizers import DataSanitizer
from utils.security_utils import SecurityManager
from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)

T = TypeVar("T")


# --- Validation bounds (与原 system_tab 一致) ---
_CONCURRENCY_MIN = 1
_CONCURRENCY_MAX = 32
_DB_POOL_MIN = 1
_DB_POOL_MAX = 50
_DB_OVERFLOW_MIN = 0
_DB_OVERFLOW_MAX = 50
_DB_TIMEOUT_MIN = 5
_DB_TIMEOUT_MAX = 300
_IO_WORKERS_MIN = 4
_IO_WORKERS_MAX = 512
_CPU_WORKERS_MIN = 1
_CPU_WORKERS_MAX = 64

# --- 公开别名 (P2-13: View 从 VM 导入渲染 hint_text, 消除 View 硬编码范围常量双重定义;
# 私有常量保留, VM save_* 范围检查兜底逻辑不变) ---
CONCURRENCY_MIN = _CONCURRENCY_MIN
CONCURRENCY_MAX = _CONCURRENCY_MAX
DB_POOL_MIN = _DB_POOL_MIN
DB_POOL_MAX = _DB_POOL_MAX
DB_OVERFLOW_MIN = _DB_OVERFLOW_MIN
DB_OVERFLOW_MAX = _DB_OVERFLOW_MAX
DB_TIMEOUT_MIN = _DB_TIMEOUT_MIN
DB_TIMEOUT_MAX = _DB_TIMEOUT_MAX
IO_WORKERS_MIN = _IO_WORKERS_MIN
IO_WORKERS_MAX = _IO_WORKERS_MAX
CPU_WORKERS_MIN = _CPU_WORKERS_MIN
CPU_WORKERS_MAX = _CPU_WORKERS_MAX

# --- Dropdown 合法值集合 (FIX: system-tab index 崩溃) ---
# 主题 / 日志级别的合法 key 集合。ThemeName(ui/theme.py) 与 logger.level_map
# 均含运行态依赖或函数局部定义，VM 禁 import flet / 无法安全复用，故用字面量。
# NOTE(lazy): theme/log 集合需与 system_tab._build_*_options 手工保持同步。
# ceiling: 新增主题或日志级别时须同步本处, 否则下拉无法回显新项. upgrade: 在
# core 层引入共享无 flet 的合法值正本, VM 与 View 同源.
_VALID_THEMES = frozenset({"dark", "light", "navy", "dracula"})
_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR"})

# --- MAJOR-08: on_submit/on_blur 去重时间窗 (秒) ---
# Enter 提交会使 TextField 失焦, 同一值在毫秒级内先后触发 on_submit 与 on_blur。
# 该窗口内相同签名只派发一次 (避免重复写入 / 重复线程池重载 / 伪 "保存失败" 吐司);
# 窗口外的重复提交 (如保存失败后用户按 Enter 重试) 仍被放行。窗口远大于单次
# 事件回调间隔 (同帧) 且远小于人工重试间隔, 无需精确取值。
_SAVE_DEDUP_WINDOW_S = 1.0


@dataclass(frozen=True)
class SystemSettingsState:
    """SystemSettingsViewModel 的不可变 state snapshot。

    所有字段为字符串（VM 不做类型转换），原始字符串保留以支持 View 显示
    中间输入态（如 '' / 'abc'）。validate/save 时按需解析为 int。
    """

    language_value: str = "zh_CN"
    theme_value: str = "dark"
    concurrency_value: str = "4"
    log_level_value: str = "INFO"
    pool_size_value: str = "5"
    db_overflow_value: str = "10"
    db_timeout_value: str = "30"
    io_workers_value: str = "8"
    cpu_workers_value: str = "4"
    no_proxy_value: str = ""
    is_saving: bool = False
    # F3（检视 06）：仍在使用 legacy 明文密钥文件（.secret.key 家族）时为 True，
    # View 据此在设置页显示安全告警（过渡期提示，引导迁移到 keyring / 环境变量）。
    using_legacy_key: bool = False
    # F4（检视 06）：系统 keyring 后端不可用时为 False，View 据此在设置页顶部显示
    # 安全告警，提示凭证将降级到 AES 加密配置（较低安全级别），推荐改用环境变量。
    keyring_available: bool = True
    # D8-06：keyring 可用性异步探测中为 True。避免在探测结果未知时把「未探测」
    # 渲染为「无问题」（R21）；View 仅在探测完成后按 keyring_available 决策告警。
    keyring_checking: bool = True


@dataclass(frozen=True)
class _ConfigSnapshot:
    """IO 线程池读取的配置 + keyring 可用性快照（不可变，跨线程传递）。"""

    locale: str
    theme: str
    log_level: str
    concurrency: int
    pool_size: int
    db_overflow: int
    db_timeout: int
    io_workers: int
    cpu_workers: int
    no_proxy: tuple[str, ...]
    using_legacy_key: bool
    keyring_available: bool


class SystemSettingsViewModel(ObservableViewModelMixin[SystemSettingsState]):
    """SystemTab 配置编排 ViewModel。

    MVVM + declarative rendering paradigm (CLAUDE.md §3.2):
    - Immutable state snapshot (SystemSettingsState) via subscribe/_notify
    - Commands as async instance methods (save_language/save_theme/...)
    - 同步阻塞 IO 通过 ThreadPoolManager.run_async offload (R16)
    - R2: CancelledError 显式 raise, 不被 except Exception 吞没
    - 重复提交检测：is_saving=True 时拒绝新提交

    消费方 (SystemTab) 通过 use_viewmodel(factory=) 内部模式实例化 VM，
    View 只通过 state.* 读取值，通过 commands 触发保存。
    """

    def __init__(self) -> None:
        # D8-06: 构造期不做任何同步 IO（配置读盘 / keyring 探测）。初始 state 为
        # 默认值且 keyring_checking=True，挂载后由 View 经 page.run_task 调 load()
        # 在 IO 线程池异步加载（R16）。
        self._state = SystemSettingsState()
        self._init_mixin_fields()
        # MAJOR-08: 记录最近一次已派发的保存 (签名 + 时刻)。Enter 提交会使
        # TextField 失焦, 导致 on_submit 与 on_blur 对同一值在毫秒内连续派发保存;
        # 用该记录在 _SAVE_DEDUP_WINDOW_S 窗口内去重, 避免重复写入 / 重复线程池
        # 重载 / 伪 "保存失败" 吐司。空 dict 起步 (首次保存一律放行)。
        self._last_save_signature: dict[str, tuple[str, float]] = {}
        # D8-06: 加载代次，防止并发 load / dispose 后的迟到快照覆盖新状态。
        self._load_generation = 0

    # --- Config loading ---

    @staticmethod
    def _normalize_dropdown_value(
        value: str, valid: frozenset[str] | list[str], default: str, alias: dict[str, str] | None = None
    ) -> str:
        """将 config 原始字符串规范化到 Dropdown options 合法 key 集合。

        非法值或空值回落 ``default``；传 ``alias`` 时先尝试别名映射
        （如 locale ``en`` → ``en_US``），映射结果仍需 ∈ ``valid`` 才采用，
        否则回落（防御别名契约将来指向非法值）。避免非法 config 值直接注入
        ``ft.Dropdown.value`` 触发客户端 ``String→int of index`` 崩溃。
        """
        if value in valid:
            return value
        if alias is not None and value in alias:
            mapped = alias[value]
            if mapped in valid:
                return mapped
        return default

    async def load(self) -> None:
        """异步加载配置与 keyring 可用性（挂载后由 View 经 ``page.run_task`` 触发）。

        所有同步读盘与 keyring 探测都在 IO 线程池执行（R16），不阻塞事件循环线程。
        R2：取消时显式传播。并发/迟到快照经 ``_load_generation`` 丢弃。
        """
        self._track_inflight_cancellable()
        self._load_generation += 1
        generation = self._load_generation
        self._set_state(keyring_checking=True)
        try:
            snapshot = await ThreadPoolManager().run_async(TaskType.IO, self._read_config_snapshot)
        except asyncio.CancelledError:
            raise  # R2: 必须传播
        except Exception as ex:
            logger.error(
                "[SystemSettingsVM] Config load failed: %s",
                DataSanitizer.sanitize_error(ex),
                exc_info=True,
            )
            if generation == self._load_generation and not self._disposed:
                # 无法确定 keyring 可用性时按不可用处理（fail closed），避免把
                # 「未知」渲染成「无问题」（R21）。
                self._set_state(keyring_checking=False, keyring_available=False)
            return
        if generation != self._load_generation or self._disposed:
            return
        self._apply_config_snapshot(snapshot)

    @staticmethod
    def _read_config_snapshot() -> _ConfigSnapshot:
        """在 IO 线程池读取配置与 keyring 可用性（同步阻塞，禁止在事件循环线程调用）。"""
        return _ConfigSnapshot(
            locale=ConfigHandler.get_locale(),
            theme=ConfigHandler.get_theme_name(),
            log_level=ConfigHandler.get_log_level(),
            concurrency=ConfigHandler.get_sync_max_concurrent_heavy(),
            pool_size=ConfigHandler.get_db_connection_pool_size(),
            db_overflow=ConfigHandler.get_db_max_overflow(),
            db_timeout=ConfigHandler.get_db_pool_timeout(),
            io_workers=ConfigHandler.get_max_io_workers(),
            cpu_workers=ConfigHandler.get_max_cpu_workers(),
            no_proxy=tuple(ConfigHandler.get_no_proxy_domains()),
            using_legacy_key=SecurityManager.has_legacy_key_files(),
            keyring_available=is_keyring_available(),
        )

    def _apply_config_snapshot(self, snapshot: _ConfigSnapshot) -> None:
        """把已加载快照规范化后写入 state（含 Dropdown 非法值兜底）。"""
        # 规范化 Dropdown 绑定的枚举值, 防止 config 非法值致客户端崩溃 (FIX: system-tab index 崩溃)
        raw_locale = snapshot.locale
        raw_theme = snapshot.theme
        raw_log = snapshot.log_level
        language_value = self._normalize_dropdown_value(raw_locale, SUPPORTED_LOCALES, "zh_CN", alias=LOCALE_MAP)
        theme_value = self._normalize_dropdown_value(raw_theme, _VALID_THEMES, "dark")
        log_level_value = self._normalize_dropdown_value(raw_log, _VALID_LOG_LEVELS, "INFO")
        if raw_locale != language_value:
            logger.warning(
                "[SystemSettingsVM] locale normalized %r -> %r (invalid config)",
                raw_locale,
                language_value,
            )
        if raw_theme != theme_value:
            logger.warning(
                "[SystemSettingsVM] theme normalized %r -> %r (invalid config)",
                raw_theme,
                theme_value,
            )
        if raw_log != log_level_value:
            logger.warning(
                "[SystemSettingsVM] log_level normalized %r -> %r (invalid config)",
                raw_log,
                log_level_value,
            )
        self._set_state(
            language_value=language_value,
            theme_value=theme_value,
            concurrency_value=str(snapshot.concurrency),
            log_level_value=log_level_value,
            pool_size_value=str(snapshot.pool_size),
            db_overflow_value=str(snapshot.db_overflow),
            db_timeout_value=str(snapshot.db_timeout),
            io_workers_value=str(snapshot.io_workers),
            cpu_workers_value=str(snapshot.cpu_workers),
            no_proxy_value=",".join(snapshot.no_proxy),
            # F3（检视 06）：过渡期安全告警——仍存在 legacy 明文密钥文件即提示，
            # 引导用户迁移到 keyring / 环境变量。
            using_legacy_key=snapshot.using_legacy_key,
            # F4（检视 06）：keyring 可用性（IO 线程池探测），不可用即提示
            # 凭证将降级存储，推荐改用环境变量。
            keyring_available=snapshot.keyring_available,
            keyring_checking=False,
        )

    # --- Persist coordination (R16 + 取消时等底层写入结果确定) ---

    async def _run_persist(self, func: Callable[..., T], *args: object) -> T:
        """在 IO 线程池执行同步落盘，取消时等底层写入结果确定后再协调 UI 状态。

        - 正常完成：返回写入结果，``is_saving`` 由调用方 finally 释放。
        - 外层被取消：``asyncio.shield`` 保证底层 persist task 继续执行；注册完成
          回调，仅在底层写入真正终结后释放 ``is_saving``（避免后台迟到写入与 UI
          状态分裂 / 并发第二次写），随后传播 CancelledError（R2）。
        """
        persist_task = asyncio.create_task(ThreadPoolManager().run_async(TaskType.IO, func, *args))
        try:
            return await asyncio.shield(persist_task)
        except asyncio.CancelledError:
            persist_task.add_done_callback(self._release_saving_when_settled)
            raise  # R2: 必须传播

    def _release_saving_when_settled(self, task: asyncio.Task[T]) -> None:
        """persist task 终结回调：记录迟到失败并在写入落定后释放 ``is_saving``。"""
        if task.cancelled():
            logger.debug("[SystemSettingsVM] persist cancelled before settling")
        else:
            exc = task.exception()
            if exc is not None:
                logger.error(
                    "[SystemSettingsVM] Late persist failed: %s",
                    DataSanitizer.sanitize_error(exc),
                    exc_info=exc,
                )
        self._set_state(is_saving=False)

    # --- Update commands (View 通过 set_* 更新本地 state) ---

    @staticmethod
    def _field_signature(name: str, value: str) -> str:
        """构造字段保存签名 (用于 MAJOR-08 重复提交去重)。"""
        return f"{name}:{value}"

    def _is_duplicate_save(self, name: str, value: str) -> bool:
        """判断当前值是否与最近窗口内已派发的保存相同 (去重 on_submit+on_blur 双触发)。"""
        previous = self._last_save_signature.get(name)
        if previous is None:
            return False
        signature, dispatched_at = previous
        if signature != self._field_signature(name, value):
            return False
        return (time.monotonic() - dispatched_at) < _SAVE_DEDUP_WINDOW_S

    def should_dispatch_save(self, name: str, value: str) -> bool:
        """判断本次保存是否应派发 (MAJOR-08 去重入口)。

        Enter 提交会使 TextField 失焦, 导致 on_submit 与 on_blur 对同一值在毫秒级
        内先后派发保存。若与最近一次已派发的保存签名相同且仍在去重窗口内则返回
        False (调用方跳过派发, 避免重复写入 / 重复线程池重载 / 伪 "保存失败" 吐司);
        否则记录该签名与时刻并返回 True。窗口外的重复提交 (如保存失败后用户重试)
        仍被放行。
        """
        if self._is_duplicate_save(name, value):
            return False
        self._mark_save_dispatched(name, value)
        return True

    def _mark_save_dispatched(self, name: str, value: str) -> None:
        """记录最近一次已派发的保存签名与时刻。"""
        self._last_save_signature[name] = (self._field_signature(name, value), time.monotonic())

    def _reset_save_signature(self, name: str) -> None:
        """清除指定字段的保存签名 (值被修改后, 再次失焦应重新保存)。"""
        self._last_save_signature.pop(name, None)

    def set_language_value(self, value: str) -> None:
        self._set_state(language_value=value)

    def set_theme_value(self, value: str) -> None:
        self._set_state(theme_value=value)

    def set_concurrency_value(self, value: str) -> None:
        # MAJOR-08: 不再静默 clamp —— 原始字符串保留以支持 View 显示中间输入态,
        # 校验/越界在 View 层失焦时提示 error, 不静默修正用户输入 (UIX 最佳实践)。
        self._reset_save_signature("concurrency")
        self._set_state(concurrency_value=value)

    def set_log_level_value(self, value: str) -> None:
        self._set_state(log_level_value=value)

    def set_pool_size_value(self, value: str) -> None:
        self._reset_save_signature("db_pool")
        self._set_state(pool_size_value=value)

    def set_db_overflow_value(self, value: str) -> None:
        self._reset_save_signature("db_pool")
        self._set_state(db_overflow_value=value)

    def set_db_timeout_value(self, value: str) -> None:
        self._reset_save_signature("db_pool")
        self._set_state(db_timeout_value=value)

    def set_io_workers_value(self, value: str) -> None:
        self._reset_save_signature("thread_pool")
        self._set_state(io_workers_value=value)

    def set_cpu_workers_value(self, value: str) -> None:
        self._reset_save_signature("thread_pool")
        self._set_state(cpu_workers_value=value)

    def set_no_proxy_value(self, value: str) -> None:
        self._reset_save_signature("no_proxy")
        self._set_state(no_proxy_value=value)

    # --- Query commands ---

    def has_running_tasks(self) -> bool:
        """是否存在运行中/排队中的后台任务 (保存线程池前的告知性确认, MAJOR-08)。

        D7-2 后热重载以 ``cancel_futures=False`` 关闭旧池, 在途/排队任务在旧池继续
        执行完成、不被中断, 故本检查仅用于弹出告知性确认 (而非拦截破坏性中断)。
        仅读 TaskManager 内存快照 (``get_all_tasks``), 无 IO/DB 访问。查询失败时
        fail-open 返回 False (宁可漏一层提示也不阻塞用户保存), 并记录脱敏 debug 日志。
        """
        try:
            from services.task_manager import TaskManager, TaskStatus

            active = (TaskStatus.RUNNING, TaskStatus.QUEUED)
            return any(task.status in active for task in TaskManager().get_all_tasks())
        except Exception as ex:
            logger.debug(
                "[SystemSettingsVM] has_running_tasks check failed: %s",
                DataSanitizer.sanitize_error(ex),
            )
            return False

    # --- Async save commands (R16: IO offload via ThreadPoolManager) ---

    async def save_language(self, new_locale: str) -> bool:
        """保存语言配置。

        Returns:
            True 保存成功; False 保存失败 (ConfigHandler 返回 False 或 IO 异常)。
        Raises:
            asyncio.CancelledError: 取消时显式 raise (R2)。
        """
        if self._state.is_saving:
            return False
        self._set_state(is_saving=True)
        persist_cancelled = False
        try:
            try:
                success = await self._run_persist(ConfigHandler.set_locale, new_locale)
            except asyncio.CancelledError:
                persist_cancelled = True
                raise
            if not success:
                logger.warning(
                    "[SystemSettingsVM] set_locale returned False for locale=%s",
                    new_locale,
                )
                return False
            return True
        except asyncio.CancelledError:
            raise  # R2: 必须传播
        except Exception as ex:
            logger.error(
                "[SystemSettingsVM] Language | Change failed: %s", DataSanitizer.sanitize_error(ex), exc_info=True
            )
            return False
        finally:
            if not persist_cancelled:
                self._set_state(is_saving=False)

    async def save_theme(self, new_theme: str) -> bool:
        """保存主题配置。"""
        if self._state.is_saving:
            return False
        self._set_state(is_saving=True)
        persist_cancelled = False
        try:
            try:
                success = await self._run_persist(ConfigHandler.set_theme_name, new_theme)
            except asyncio.CancelledError:
                persist_cancelled = True
                raise
            if not success:
                logger.warning(
                    "[SystemSettingsVM] set_theme_name returned False for theme=%s",
                    new_theme,
                )
                return False
            return True
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.error(
                "[SystemSettingsVM] Theme | Change failed: %s", DataSanitizer.sanitize_error(ex), exc_info=True
            )
            return False
        finally:
            if not persist_cancelled:
                self._set_state(is_saving=False)

    async def save_log_level(self, new_level: str) -> bool:
        """保存日志级别配置。"""
        if self._state.is_saving:
            return False
        self._set_state(is_saving=True)
        persist_cancelled = False
        try:
            try:
                success = await self._run_persist(ConfigHandler.set_log_level, new_level)
            except asyncio.CancelledError:
                persist_cancelled = True
                raise
            if not success:
                # 与 save_language/save_theme 同契约: set_typed 返回 False (校验/落盘失败)
                # 时不得伪装成功, 运行时级别保持与磁盘一致 (避免重启后回退漂移)。
                logger.warning("[SystemSettingsVM] set_log_level returned False for level=%s", new_level)
                return False
            from utils.logger import update_log_level

            update_log_level(new_level)
            return True
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.error(
                "[SystemSettingsVM] LogLevel | Change failed: %s", DataSanitizer.sanitize_error(ex), exc_info=True
            )
            return False
        finally:
            if not persist_cancelled:
                self._set_state(is_saving=False)

    async def save_concurrency(self, raw_val: str) -> bool:
        """保存同步重任务并发数 (范围 1-32)。

        Returns:
            True 写入成功; False 越界/格式错误或 set_typed 返回 False（不伪装成功）。
        """
        if self._state.is_saving:
            return False
        try:
            val = int(raw_val)
        except (ValueError, TypeError):
            return False
        if not (_CONCURRENCY_MIN <= val <= _CONCURRENCY_MAX):
            return False
        self._set_state(is_saving=True)
        persist_cancelled = False
        try:
            try:
                success = await self._run_persist(ConfigHandler.set_sync_max_concurrent_heavy, val)
            except asyncio.CancelledError:
                persist_cancelled = True
                raise
            if not success:
                # UIR-F22-001: 落盘失败时不得伪装成功（否则 UI 提示已保存而配置未生效）。
                logger.warning("[SystemSettingsVM] set_sync_max_concurrent_heavy returned False for value=%s", val)
                return False
            return True
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.error(
                "[SystemSettingsVM] Concurrency | Save failed: %s", DataSanitizer.sanitize_error(ex), exc_info=True
            )
            return False
        finally:
            if not persist_cancelled:
                self._set_state(is_saving=False)

    async def save_db_pool(self, pool_size_str: str, max_overflow_str: str, timeout_str: str) -> bool:
        """保存 DB 连接池配置 (pool_size 1-50, overflow 0-50, timeout 5-300)。

        Returns:
            True 三项全部写入成功; False 越界/格式错误或任一 setter 返回 False。
        """
        if self._state.is_saving:
            return False
        try:
            pool_size = int(pool_size_str)
            max_overflow = int(max_overflow_str)
            timeout = int(timeout_str)
        except (ValueError, TypeError):
            return False
        if not (_DB_POOL_MIN <= pool_size <= _DB_POOL_MAX):
            return False
        if not (_DB_OVERFLOW_MIN <= max_overflow <= _DB_OVERFLOW_MAX):
            return False
        if not (_DB_TIMEOUT_MIN <= timeout <= _DB_TIMEOUT_MAX):
            return False
        self._set_state(is_saving=True)

        # NOTE(lazy): 三项独立落盘、失败不回滚（无跨键原子性）. ceiling: 已成功项保留新值,
        # 需用户重试整组保存才收敛. upgrade: 需要跨键原子保存时改走 ConfigHandler 批量保存接口.

        def _save_db_pool_sync() -> bool:
            """按序写入三项配置，任一失败即提前返回 False（无回滚，取舍见上方 NOTE(lazy)）。"""
            if not ConfigHandler.set_db_connection_pool_size(pool_size):
                logger.warning("[SystemSettingsVM] set_db_connection_pool_size returned False for value=%s", pool_size)
                return False
            if not ConfigHandler.set_db_max_overflow(max_overflow):
                logger.warning("[SystemSettingsVM] set_db_max_overflow returned False for value=%s", max_overflow)
                return False
            if not ConfigHandler.set_db_pool_timeout(timeout):
                logger.warning("[SystemSettingsVM] set_db_pool_timeout returned False for value=%s", timeout)
                return False
            return True

        persist_cancelled = False
        try:
            try:
                # UIR-F22-001: 任一 setter 落盘失败即返回 False（失败项已由闭包内 warning 记录）。
                return await self._run_persist(_save_db_pool_sync)
            except asyncio.CancelledError:
                persist_cancelled = True
                raise
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.error("[SystemSettingsVM] DBPool | Save failed: %s", DataSanitizer.sanitize_error(ex), exc_info=True)
            return False
        finally:
            if not persist_cancelled:
                self._set_state(is_saving=False)

    async def save_thread_pool(self, io_str: str, cpu_str: str) -> bool:
        """保存线程池配置 (io 4-512, cpu 1-64), 仅保存成功才 reload ThreadPoolManager。

        Returns:
            True 写入成功并已热重载; False 越界/格式错误或任一 setter 返回 False（不重载）。
        """
        if self._state.is_saving:
            return False
        if not io_str or not cpu_str:
            return False
        try:
            io_val = int(io_str)
            cpu_val = int(cpu_str)
        except (ValueError, TypeError):
            return False
        if not (_IO_WORKERS_MIN <= io_val <= _IO_WORKERS_MAX):
            return False
        if not (_CPU_WORKERS_MIN <= cpu_val <= _CPU_WORKERS_MAX):
            return False
        self._set_state(is_saving=True)

        def _save_thread_pool_sync() -> bool:
            """按序写入 io/cpu workers，任一失败即提前返回 False (UIR-F22-001: 失败不做回滚)。"""
            if not ConfigHandler.set_max_io_workers(io_val):
                logger.warning("[SystemSettingsVM] set_max_io_workers returned False for value=%s", io_val)
                return False
            if not ConfigHandler.set_max_cpu_workers(cpu_val):
                logger.warning("[SystemSettingsVM] set_max_cpu_workers returned False for value=%s", cpu_val)
                return False
            return True

        persist_cancelled = False
        try:
            try:
                saved = await self._run_persist(_save_thread_pool_sync)
            except asyncio.CancelledError:
                persist_cancelled = True
                raise
            if not saved:
                # UIR-F22-001: 落盘失败不得重载 —— 重载会把旧配置的池按新值重建或与磁盘不一致。
                return False
            await ThreadPoolManager().run_async(TaskType.IO, ThreadPoolManager().reload_config)
            logger.info("Updated ThreadPool: IO=%s, CPU=%s", io_val, cpu_val)
            return True
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.error(
                "[SystemSettingsVM] ThreadPool | Save failed: %s", DataSanitizer.sanitize_error(ex), exc_info=True
            )
            return False
        finally:
            if not persist_cancelled:
                self._set_state(is_saving=False)

    async def save_no_proxy(self, raw_text: str) -> bool:
        """保存 no-proxy 域名列表 (逗号分隔), 仅保存成功才 reapply proxy policy。

        Returns:
            True 写入成功并已重应用代理策略; False 落盘失败（不重应用）。
        """
        if self._state.is_saving:
            return False
        if not raw_text:
            domains: list[str] = []
        else:
            domains = [d.strip() for d in raw_text.split(",") if d.strip()]
        self._set_state(is_saving=True)
        persist_cancelled = False
        try:
            try:
                saved = await self._run_persist(ConfigHandler.set_no_proxy_domains, domains)
            except asyncio.CancelledError:
                persist_cancelled = True
                raise
            if not saved:
                # UIR-F22-001: 落盘失败时不重应用代理策略（否则运行时策略与磁盘配置漂移）。
                logger.warning("[SystemSettingsVM] set_no_proxy_domains returned False for domains=%s", domains)
                return False
            from utils.proxy_manager import ProxyManager

            ThreadPoolManager().submit(TaskType.IO, ProxyManager.reapply_proxy_policy)
            logger.info("No-Proxy domains updated: %s", domains)
            return True
        except asyncio.CancelledError:
            raise  # R2
        except Exception as ex:
            logger.error(
                "[SystemSettingsVM] No-proxy domains save failed: %s", DataSanitizer.sanitize_error(ex), exc_info=True
            )
            return False
        finally:
            if not persist_cancelled:
                self._set_state(is_saving=False)
