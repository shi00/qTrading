"""SystemSettingsViewModel 单元测试 (Task 5.2 TDD Red).

测试 VM state/commands, 不依赖 Flet 渲染。
覆盖：
- frozen state 不可变 (SystemSettingsState)
- 保存成功/失败/取消/重复提交 (save_language/save_theme/save_log_level/
  save_concurrency/save_db_pool/save_thread_pool/save_no_proxy)
- 构造注入 ConfigHandler/ThreadPoolManager
- 同步阻塞操作走 ThreadPoolManager (R16)
- R2 CancelledError 显式 raise
- subscribe / _notify / dispose
"""

import asyncio
from dataclasses import FrozenInstanceError
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ui.viewmodels.system_settings_view_model import (
    SystemSettingsState,
    SystemSettingsViewModel,
)
from utils.thread_pool import TaskType

pytestmark = pytest.mark.unit


# --- Fixtures ---


@pytest.fixture
def mock_config_handler():
    """Mock ConfigHandler 模块级 patch (VM 构造时加载配置)。"""
    with patch("ui.viewmodels.system_settings_view_model.ConfigHandler") as m:
        m.get_locale.return_value = "zh_CN"
        m.get_theme_name.return_value = "dark"
        m.get_sync_max_concurrent_heavy.return_value = 4
        m.get_log_level.return_value = "INFO"
        m.get_db_connection_pool_size.return_value = 5
        m.get_db_max_overflow.return_value = 10
        m.get_db_pool_timeout.return_value = 30
        m.get_max_io_workers.return_value = 8
        m.get_max_cpu_workers.return_value = 4
        m.get_no_proxy_domains.return_value = []
        m.set_locale.return_value = True
        m.set_theme_name.return_value = True
        m.set_log_level.return_value = True
        m.set_sync_max_concurrent_heavy.return_value = True
        m.set_db_connection_pool_size.return_value = True
        m.set_db_max_overflow.return_value = True
        m.set_db_pool_timeout.return_value = True
        m.set_max_io_workers.return_value = True
        m.set_max_cpu_workers.return_value = True
        m.set_no_proxy_domains.return_value = True
        yield m


@pytest.fixture
def mock_thread_pool():
    """Mock ThreadPoolManager.run_async 为同步 passthrough。"""

    async def _passthrough(task_type, func, *args, **kwargs):
        return func(*args, **kwargs)

    mock_tpm = MagicMock()
    mock_tpm.run_async = AsyncMock(side_effect=_passthrough)
    mock_tpm.reload_config = MagicMock()
    mock_tpm.submit = MagicMock()
    with patch(
        "ui.viewmodels.system_settings_view_model.ThreadPoolManager",
        return_value=mock_tpm,
    ) as p:
        yield mock_tpm, p


def _make_vm(mock_config_handler) -> SystemSettingsViewModel:
    return SystemSettingsViewModel()


@pytest.fixture(autouse=True)
def _hermetic_keyring_probe():
    """F4（检视 06）：VM 构造默认将 keyring 可用性预检 patch 为可用，避免单测
    触发真实 OS keyring 探测（不可控外部依赖）。TestKeyringAvailable 用内层
    patch 覆盖该默认值。"""
    with patch("ui.viewmodels.system_settings_view_model.is_keyring_available", return_value=True):
        yield


@pytest.fixture(autouse=True)
def _passthrough_thread_pool():
    """D8-06: 默认把 ThreadPoolManager 替换为同步 passthrough，供同步用例
    ``asyncio.run(vm.load())`` 使用；异步用例的 ``mock_thread_pool`` 内层覆盖。"""

    async def _passthrough(task_type, func, *args, **kwargs):
        return func(*args, **kwargs)

    mock_tpm = MagicMock()
    mock_tpm.run_async = AsyncMock(side_effect=_passthrough)
    mock_tpm.reload_config = MagicMock()
    mock_tpm.submit = MagicMock()
    with patch("ui.viewmodels.system_settings_view_model.ThreadPoolManager", return_value=mock_tpm):
        yield mock_tpm


def _load_sync(vm: SystemSettingsViewModel) -> None:
    """同步用例中加载配置（D8-06: load 为异步命令）。"""
    asyncio.run(vm.load())


# --- State immutability ---


class TestStateImmutability:
    def test_state_is_frozen(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        with pytest.raises(FrozenInstanceError):
            vm.state.language_value = "en_US"  # type: ignore[misc]

    def test_state_default_values(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        assert vm.state.language_value == "zh_CN"
        assert vm.state.theme_value == "dark"
        assert vm.state.concurrency_value == "4"
        assert vm.state.log_level_value == "INFO"
        assert vm.state.pool_size_value == "5"
        assert vm.state.db_overflow_value == "10"
        assert vm.state.db_timeout_value == "30"
        assert vm.state.io_workers_value == "8"
        assert vm.state.cpu_workers_value == "4"
        assert vm.state.no_proxy_value == ""
        assert vm.state.is_saving is False


# --- Subscribe / notify ---


class TestSubscribeNotify:
    def test_subscribe_receives_state_changes(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        received: list[SystemSettingsState] = []
        vm.subscribe(lambda s: received.append(s))
        vm.set_language_value("en_US")
        assert len(received) == 1
        assert received[0].language_value == "en_US"

    def test_unsubscribe_stops_receiving(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        received: list[SystemSettingsState] = []
        unsub = vm.subscribe(lambda s: received.append(s))
        unsub()
        vm.set_language_value("en_US")
        assert len(received) == 0

    def test_dispose_clears_subscribers(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        received: list[SystemSettingsState] = []
        vm.subscribe(lambda s: received.append(s))
        vm.dispose()
        vm.set_language_value("en_US")
        assert len(received) == 0


# --- save_language ---


class TestSaveLanguage:
    @pytest.mark.asyncio
    async def test_save_language_success(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        result = await vm.save_language("en_US")
        assert result is True
        mock_config_handler.set_locale.assert_called_once_with("en_US")

    @pytest.mark.asyncio
    async def test_save_language_failure_returns_false(self, mock_config_handler, mock_thread_pool):
        mock_config_handler.set_locale.return_value = False
        vm = _make_vm(mock_config_handler)
        result = await vm.save_language("en_US")
        assert result is False

    @pytest.mark.asyncio
    async def test_save_language_io_exception_returns_false(self, mock_config_handler, mock_thread_pool):
        mock_thread_pool[0].run_async = AsyncMock(side_effect=RuntimeError("disk full"))
        vm = _make_vm(mock_config_handler)
        result = await vm.save_language("en_US")
        assert result is False

    @pytest.mark.asyncio
    async def test_save_language_cancelled_error_propagates(self, mock_config_handler, mock_thread_pool):
        mock_thread_pool[0].run_async = AsyncMock(side_effect=asyncio.CancelledError())
        vm = _make_vm(mock_config_handler)
        with pytest.raises(asyncio.CancelledError):
            await vm.save_language("en_US")

    @pytest.mark.asyncio
    async def test_save_language_duplicate_submit_returns_false(self, mock_config_handler, mock_thread_pool):
        # 模拟第一次未完成时第二次发起
        call_count = 0

        async def _slow_run_async(task_type, func, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # 第一次：阻塞中, 让重复提交检测命中
                # 通过手动置 is_saving=True 来模拟并发场景（实际场景下锁会阻止真正并发）
                vm._state = SystemSettingsState(
                    language_value=vm.state.language_value,
                    theme_value=vm.state.theme_value,
                    concurrency_value=vm.state.concurrency_value,
                    log_level_value=vm.state.log_level_value,
                    pool_size_value=vm.state.pool_size_value,
                    db_overflow_value=vm.state.db_overflow_value,
                    db_timeout_value=vm.state.db_timeout_value,
                    io_workers_value=vm.state.io_workers_value,
                    cpu_workers_value=vm.state.cpu_workers_value,
                    no_proxy_value=vm.state.no_proxy_value,
                    is_saving=True,
                )
                return func(*args, **kwargs)
            return func(*args, **kwargs)

        mock_thread_pool[0].run_async = AsyncMock(side_effect=_slow_run_async)
        vm = _make_vm(mock_config_handler)
        # 模拟 in-flight 状态
        from dataclasses import replace

        vm._state = replace(vm._state, is_saving=True)
        result = await vm.save_language("en_US")
        assert result is False


# --- save_theme ---


class TestSaveTheme:
    @pytest.mark.asyncio
    async def test_save_theme_success(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        result = await vm.save_theme("light")
        assert result is True
        mock_config_handler.set_theme_name.assert_called_once_with("light")

    @pytest.mark.asyncio
    async def test_save_theme_failure_returns_false(self, mock_config_handler, mock_thread_pool):
        mock_config_handler.set_theme_name.return_value = False
        vm = _make_vm(mock_config_handler)
        result = await vm.save_theme("light")
        assert result is False


# --- save_log_level ---


class TestSaveLogLevel:
    @pytest.mark.asyncio
    async def test_save_log_level_success(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        result = await vm.save_log_level("DEBUG")
        assert result is True
        mock_config_handler.set_log_level.assert_called_once_with("DEBUG")

    @pytest.mark.asyncio
    async def test_save_log_level_failure_returns_false(self, mock_config_handler, mock_thread_pool):
        """落盘失败 (set_typed 返回 False) 时不伪装成功, 且不修改运行时日志级别。"""
        mock_config_handler.set_log_level.return_value = False
        with patch("utils.logger.update_log_level") as mock_update:
            vm = _make_vm(mock_config_handler)
            result = await vm.save_log_level("DEBUG")
        assert result is False
        mock_update.assert_not_called()


# --- save_concurrency ---


class TestSaveConcurrency:
    @pytest.mark.asyncio
    async def test_save_concurrency_success(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        result = await vm.save_concurrency("8")
        assert result is True
        mock_config_handler.set_sync_max_concurrent_heavy.assert_called_once_with(8)

    @pytest.mark.asyncio
    async def test_save_concurrency_invalid_range_returns_false(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        # 0 < 1 超出 1-32 范围
        result = await vm.save_concurrency("0")
        assert result is False
        mock_config_handler.set_sync_max_concurrent_heavy.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_concurrency_invalid_format_returns_false(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        result = await vm.save_concurrency("abc")
        assert result is False
        mock_config_handler.set_sync_max_concurrent_heavy.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_concurrency_setter_false_returns_false(self, mock_config_handler, mock_thread_pool):
        """UIR-F22-001: set_sync_max_concurrent_heavy 返回 False 时命令返回 False 且复位 is_saving。"""
        mock_config_handler.set_sync_max_concurrent_heavy.return_value = False
        vm = _make_vm(mock_config_handler)
        result = await vm.save_concurrency("8")
        assert result is False
        assert vm.state.is_saving is False


# --- save_db_pool ---


class TestSaveDbPool:
    @pytest.mark.asyncio
    async def test_save_db_pool_success(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        result = await vm.save_db_pool("10", "20", "60")
        assert result is True
        mock_config_handler.set_db_connection_pool_size.assert_called_once_with(10)
        mock_config_handler.set_db_max_overflow.assert_called_once_with(20)
        mock_config_handler.set_db_pool_timeout.assert_called_once_with(60)

    @pytest.mark.asyncio
    async def test_save_db_pool_invalid_pool_size_returns_false(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        # 100 > 50 超出范围
        result = await vm.save_db_pool("100", "20", "60")
        assert result is False
        mock_config_handler.set_db_connection_pool_size.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_db_pool_invalid_format_returns_false(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        result = await vm.save_db_pool("abc", "20", "60")
        assert result is False

    @pytest.mark.asyncio
    async def test_save_db_pool_first_setter_false_returns_false(self, mock_config_handler, mock_thread_pool):
        """UIR-F22-001: pool_size 落盘失败时返回 False, 且不继续写入其余两项 (失败即提前返回)。"""
        mock_config_handler.set_db_connection_pool_size.return_value = False
        vm = _make_vm(mock_config_handler)
        result = await vm.save_db_pool("10", "20", "60")
        assert result is False
        mock_config_handler.set_db_max_overflow.assert_not_called()
        mock_config_handler.set_db_pool_timeout.assert_not_called()
        assert vm.state.is_saving is False

    @pytest.mark.asyncio
    async def test_save_db_pool_mid_setter_false_returns_false(self, mock_config_handler, mock_thread_pool):
        """UIR-F22-001: overflow 落盘失败时返回 False, 且跳过 timeout 写入并复位 is_saving。"""
        mock_config_handler.set_db_max_overflow.return_value = False
        vm = _make_vm(mock_config_handler)
        result = await vm.save_db_pool("10", "20", "60")
        assert result is False
        mock_config_handler.set_db_connection_pool_size.assert_called_once_with(10)
        mock_config_handler.set_db_pool_timeout.assert_not_called()
        assert vm.state.is_saving is False


# --- save_thread_pool ---


class TestSaveThreadPool:
    @pytest.mark.asyncio
    async def test_save_thread_pool_success(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        result = await vm.save_thread_pool("16", "8")
        assert result is True
        mock_config_handler.set_max_io_workers.assert_called_once_with(16)
        mock_config_handler.set_max_cpu_workers.assert_called_once_with(8)
        mock_thread_pool[0].reload_config.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_save_thread_pool_empty_returns_false(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        result = await vm.save_thread_pool("", "8")
        assert result is False
        mock_config_handler.set_max_io_workers.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_thread_pool_invalid_range_returns_false(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        # io=2 < 4
        result = await vm.save_thread_pool("2", "8")
        assert result is False
        mock_config_handler.set_max_io_workers.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_thread_pool_io_setter_false_skips_cpu_and_reload(self, mock_config_handler, mock_thread_pool):
        """UIR-F22-001: io 落盘失败时返回 False, 不写 cpu, 不重载线程池, 且复位 is_saving。"""
        mock_config_handler.set_max_io_workers.return_value = False
        vm = _make_vm(mock_config_handler)
        result = await vm.save_thread_pool("16", "8")
        assert result is False
        mock_config_handler.set_max_cpu_workers.assert_not_called()
        mock_thread_pool[0].reload_config.assert_not_called()
        assert vm.state.is_saving is False

    @pytest.mark.asyncio
    async def test_save_thread_pool_cpu_setter_false_skips_reload(self, mock_config_handler, mock_thread_pool):
        """UIR-F22-001: cpu 落盘失败时返回 False 且不重载线程池 (旧运行态不被新配置掩盖)。"""
        mock_config_handler.set_max_cpu_workers.return_value = False
        vm = _make_vm(mock_config_handler)
        result = await vm.save_thread_pool("16", "8")
        assert result is False
        mock_config_handler.set_max_io_workers.assert_called_once_with(16)
        mock_thread_pool[0].reload_config.assert_not_called()
        assert vm.state.is_saving is False


# --- save_no_proxy ---


class TestSaveNoProxy:
    @pytest.mark.asyncio
    async def test_save_no_proxy_success(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        result = await vm.save_no_proxy("a.com,b.com")
        assert result is True
        mock_config_handler.set_no_proxy_domains.assert_called_once_with(["a.com", "b.com"])

    @pytest.mark.asyncio
    async def test_save_no_proxy_empty_string_clears(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        result = await vm.save_no_proxy("")
        assert result is True
        mock_config_handler.set_no_proxy_domains.assert_called_once_with([])

    @pytest.mark.asyncio
    async def test_save_no_proxy_with_whitespace_trims(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        result = await vm.save_no_proxy("  a.com  ,  b.com  ")
        assert result is True
        mock_config_handler.set_no_proxy_domains.assert_called_once_with(["a.com", "b.com"])

    @pytest.mark.asyncio
    async def test_save_no_proxy_setter_false_returns_false_and_skips_reapply(
        self, mock_config_handler, mock_thread_pool
    ):
        """UIR-F22-001: 落盘失败时返回 False, 不重应用代理策略, 且复位 is_saving。"""
        mock_config_handler.set_no_proxy_domains.return_value = False
        vm = _make_vm(mock_config_handler)
        result = await vm.save_no_proxy("a.com,b.com")
        assert result is False
        mock_thread_pool[0].submit.assert_not_called()
        assert vm.state.is_saving is False


# --- 构造注入 ---


class TestConstructorInjection:
    def test_constructor_accepts_custom_config_handler(self):
        custom_ch = MagicMock()
        custom_ch.get_locale.return_value = "en_US"
        custom_ch.get_theme_name.return_value = "navy"
        custom_ch.get_sync_max_concurrent_heavy.return_value = 2
        custom_ch.get_log_level.return_value = "WARNING"
        custom_ch.get_db_connection_pool_size.return_value = 7
        custom_ch.get_db_max_overflow.return_value = 3
        custom_ch.get_db_pool_timeout.return_value = 45
        custom_ch.get_max_io_workers.return_value = 12
        custom_ch.get_max_cpu_workers.return_value = 6
        custom_ch.get_no_proxy_domains.return_value = ["x.com"]
        with patch("ui.viewmodels.system_settings_view_model.ConfigHandler", custom_ch):
            vm = SystemSettingsViewModel()
            _load_sync(vm)
            assert vm.state.language_value == "en_US"
            assert vm.state.theme_value == "navy"
            assert vm.state.concurrency_value == "2"
            assert vm.state.log_level_value == "WARNING"
            assert vm.state.pool_size_value == "7"
            assert vm.state.db_overflow_value == "3"
            assert vm.state.db_timeout_value == "45"
            assert vm.state.io_workers_value == "12"
            assert vm.state.cpu_workers_value == "6"
            assert vm.state.no_proxy_value == "x.com"


# --- ThreadPoolManager 调用契约 (R16) ---


class TestThreadPoolOffloadContract:
    @pytest.mark.asyncio
    async def test_save_language_uses_thread_pool(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        await vm.save_language("en_US")
        assert mock_thread_pool[0].run_async.call_count == 1
        # 第一个参数应为 TaskType.IO
        args, _ = mock_thread_pool[0].run_async.call_args
        assert args[0] is TaskType.IO

    @pytest.mark.asyncio
    async def test_save_thread_pool_calls_reload_config(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        await vm.save_thread_pool("16", "8")
        # reload_config 应被调用 (ThreadPoolManager.reload_config)
        mock_thread_pool[0].reload_config.assert_called_once_with()


# --- P2-13: VM 公开范围常量与私有常量一致 ---


class TestPublicRangeConstants:
    """P2-13: VM 公开常量与私有常量一致 (View 导入渲染 hint_text)。"""

    def test_concurrency_constants_match(self):
        from ui.viewmodels import system_settings_view_model as m

        assert m.CONCURRENCY_MIN == m._CONCURRENCY_MIN
        assert m.CONCURRENCY_MAX == m._CONCURRENCY_MAX

    def test_db_pool_constants_match(self):
        from ui.viewmodels import system_settings_view_model as m

        assert m.DB_POOL_MIN == m._DB_POOL_MIN
        assert m.DB_POOL_MAX == m._DB_POOL_MAX
        assert m.DB_OVERFLOW_MIN == m._DB_OVERFLOW_MIN
        assert m.DB_OVERFLOW_MAX == m._DB_OVERFLOW_MAX
        assert m.DB_TIMEOUT_MIN == m._DB_TIMEOUT_MIN
        assert m.DB_TIMEOUT_MAX == m._DB_TIMEOUT_MAX

    def test_workers_constants_match(self):
        from ui.viewmodels import system_settings_view_model as m

        assert m.IO_WORKERS_MIN == m._IO_WORKERS_MIN
        assert m.IO_WORKERS_MAX == m._IO_WORKERS_MAX
        assert m.CPU_WORKERS_MIN == m._CPU_WORKERS_MIN
        assert m.CPU_WORKERS_MAX == m._CPU_WORKERS_MAX


class TestSetValuePreservesRawInput:
    """MAJOR-08: set_*_value 不再静默 clamp —— 原始字符串原样保留。

    越界校验由 View 层在失焦时展示字段 error (保留用户输入, 不静默修正)。
    """

    def test_set_concurrency_keeps_out_of_range_input(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.set_concurrency_value("99999")
        assert vm.state.concurrency_value == "99999"

    def test_set_concurrency_keeps_zero(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.set_concurrency_value("0")
        assert vm.state.concurrency_value == "0"

    def test_set_concurrency_keeps_valid_value(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.set_concurrency_value("16")
        assert vm.state.concurrency_value == "16"

    def test_set_pool_size_keeps_raw(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.set_pool_size_value("99999")
        assert vm.state.pool_size_value == "99999"

    def test_set_db_overflow_keeps_raw(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.set_db_overflow_value("-1")
        assert vm.state.db_overflow_value == "-1"

    def test_set_db_timeout_keeps_raw(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.set_db_timeout_value("0")
        assert vm.state.db_timeout_value == "0"

    def test_set_io_workers_keeps_raw(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.set_io_workers_value("99999")
        assert vm.state.io_workers_value == "99999"

    def test_set_cpu_workers_keeps_raw(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.set_cpu_workers_value("0")
        assert vm.state.cpu_workers_value == "0"

    def test_set_value_non_numeric_passthrough(self, mock_config_handler):
        """非数字输入原样保留 (中间输入态由 InputFilter 守护, VM 不破坏)。"""
        vm = _make_vm(mock_config_handler)
        vm.set_concurrency_value("")
        assert vm.state.concurrency_value == ""


class TestShouldDispatchSave:
    """MAJOR-08: on_submit/on_blur 同值双触发去重 (时间窗)。"""

    def test_first_dispatch_returns_true(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        assert vm.should_dispatch_save("concurrency", "4") is True

    def test_same_value_within_window_deduplicated(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        assert vm.should_dispatch_save("concurrency", "4") is True
        assert vm.should_dispatch_save("concurrency", "4") is False

    def test_different_value_dispatches(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        assert vm.should_dispatch_save("concurrency", "4") is True
        assert vm.should_dispatch_save("concurrency", "8") is True

    def test_different_field_not_deduplicated(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        assert vm.should_dispatch_save("concurrency", "4") is True
        assert vm.should_dispatch_save("db_pool", "4") is True

    def test_setter_resets_signature(self, mock_config_handler):
        """值被修改后再次派发同值不再被去重 (签名重置)。"""
        vm = _make_vm(mock_config_handler)
        assert vm.should_dispatch_save("concurrency", "4") is True
        vm.set_concurrency_value("8")
        assert vm.should_dispatch_save("concurrency", "4") is True

    def test_expired_window_allows_retry(self, mock_config_handler, monkeypatch):
        """超出时间窗的重复提交仍被放行 (保存失败后重试场景)。"""
        import ui.viewmodels.system_settings_view_model as m

        vm = _make_vm(mock_config_handler)
        assert vm.should_dispatch_save("concurrency", "4") is True
        monkeypatch.setattr(m, "_SAVE_DEDUP_WINDOW_S", -1.0)
        assert vm.should_dispatch_save("concurrency", "4") is True


class TestHasRunningTasks:
    """MAJOR-08: 保存线程池前的运行中任务检测。"""

    def test_true_when_running_task(self, mock_config_handler):
        from services.task_manager import AppTask, TaskManager, TaskStatus

        vm = _make_vm(mock_config_handler)
        with patch.object(TaskManager, "get_all_tasks", lambda self: [AppTask(status=TaskStatus.RUNNING)]):
            assert vm.has_running_tasks() is True

    def test_true_when_queued_task(self, mock_config_handler):
        from services.task_manager import AppTask, TaskManager, TaskStatus

        vm = _make_vm(mock_config_handler)
        with patch.object(TaskManager, "get_all_tasks", lambda self: [AppTask(status=TaskStatus.QUEUED)]):
            assert vm.has_running_tasks() is True

    def test_false_when_only_terminal_tasks(self, mock_config_handler):
        from services.task_manager import AppTask, TaskManager, TaskStatus

        vm = _make_vm(mock_config_handler)
        with patch.object(TaskManager, "get_all_tasks", lambda self: [AppTask(status=TaskStatus.COMPLETED)]):
            assert vm.has_running_tasks() is False

    def test_false_when_no_tasks(self, mock_config_handler):
        from services.task_manager import TaskManager

        vm = _make_vm(mock_config_handler)
        with patch.object(TaskManager, "get_all_tasks", lambda self: []):
            assert vm.has_running_tasks() is False

    def test_fail_open_on_query_error(self, mock_config_handler):
        """查询异常时 fail-open 返回 False (不阻塞用户保存)。"""
        from services.task_manager import TaskManager

        vm = _make_vm(mock_config_handler)

        def _raise(self):
            raise RuntimeError("boom")

        with patch.object(TaskManager, "get_all_tasks", _raise):
            assert vm.has_running_tasks() is False


class TestUsingLegacyKey:
    """F3（检视 06）：using_legacy_key state 由 SecurityManager 检测结果驱动。"""

    @patch("ui.viewmodels.system_settings_view_model.SecurityManager.has_legacy_key_files", return_value=True)
    def test_true_when_legacy_key_files_exist(self, mock_has, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        _load_sync(vm)
        assert vm.state.using_legacy_key is True

    @patch("ui.viewmodels.system_settings_view_model.SecurityManager.has_legacy_key_files", return_value=False)
    def test_false_when_no_legacy_key_files(self, mock_has, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        _load_sync(vm)
        assert vm.state.using_legacy_key is False

    def test_default_state_field_exists(self, mock_config_handler):
        """state 默认含 using_legacy_key 字段（False 兜底）。"""
        assert SystemSettingsState().using_legacy_key is False


class TestKeyringAvailable:
    """F4（检视 06）：keyring_available state 由 is_keyring_available() 探测结果驱动。"""

    def test_true_when_keyring_available(self, mock_config_handler):
        with patch("ui.viewmodels.system_settings_view_model.is_keyring_available", return_value=True):
            vm = _make_vm(mock_config_handler)
            _load_sync(vm)
        assert vm.state.keyring_available is True

    def test_false_when_keyring_unavailable(self, mock_config_handler):
        with patch("ui.viewmodels.system_settings_view_model.is_keyring_available", return_value=False):
            vm = _make_vm(mock_config_handler)
            _load_sync(vm)
        assert vm.state.keyring_available is False

    def test_default_state_field_exists(self):
        """state 默认含 keyring_available 字段（True 兜底）。"""
        assert SystemSettingsState().keyring_available is True


class TestDropdownValueNormalization:
    """FIX: config 非法枚举值致 system-tab index 崩溃——VM 读口规范化。

    覆盖 theme/locale/log_level 三个 Dropdown 绑定值：
    - 合法值原样保留
    - 非法/空值回落默认（theme→dark, locale→zh_CN, log_level→INFO）
    - locale 别名映射（en→en_US）生效
    - 规范化不改变其它字段
    """

    @staticmethod
    def _vm_with(mock_config_handler, **overrides):
        """按需覆写 getter 后构造 VM。"""
        for name, value in overrides.items():
            getattr(mock_config_handler, name).return_value = value
        vm = SystemSettingsViewModel()
        _load_sync(vm)
        return vm, mock_config_handler

    def test_invalid_theme_falls_back_to_default(self, mock_config_handler):
        vm, _ = self._vm_with(mock_config_handler, **{"get_theme_name": "system"})
        assert vm.state.theme_value == "dark"

    def test_valid_theme_preserved(self, mock_config_handler):
        vm, _ = self._vm_with(mock_config_handler, **{"get_theme_name": "navy"})
        assert vm.state.theme_value == "navy"

    def test_invalid_locale_falls_back_to_default(self, mock_config_handler):
        vm, _ = self._vm_with(mock_config_handler, **{"get_locale": "en-us"})
        assert vm.state.language_value == "zh_CN"

    def test_locale_alias_mapped(self, mock_config_handler):
        vm, _ = self._vm_with(mock_config_handler, **{"get_locale": "en"})
        assert vm.state.language_value == "en_US"

    def test_invalid_log_level_falls_back_to_default(self, mock_config_handler):
        vm, _ = self._vm_with(mock_config_handler, **{"get_log_level": "WARN"})
        assert vm.state.log_level_value == "INFO"

    def test_valid_log_level_preserved(self, mock_config_handler):
        vm, _ = self._vm_with(mock_config_handler, **{"get_log_level": "WARNING"})
        assert vm.state.log_level_value == "WARNING"

    def test_normalization_does_not_affect_other_fields(self, mock_config_handler):
        vm, _ = self._vm_with(
            mock_config_handler,
            **{"get_locale": "en-us", "get_theme_name": "system", "get_log_level": "WARN"},
        )
        assert vm.state.concurrency_value == "4"
        assert vm.state.pool_size_value == "5"
        assert vm.state.db_overflow_value == "10"
        assert vm.state.db_timeout_value == "30"
        assert vm.state.io_workers_value == "8"
        assert vm.state.cpu_workers_value == "4"

    def test_constructor_invalid_values_normalized(self, mock_config_handler):
        """构造注入自定义 handler 时非法值同样回落（覆盖构造路径）。"""
        vm, _ = self._vm_with(
            mock_config_handler,
            **{"get_locale": "fr_FR", "get_theme_name": "blue", "get_log_level": "verbose"},
        )
        assert vm.state.language_value == "zh_CN"
        assert vm.state.theme_value == "dark"
        assert vm.state.log_level_value == "INFO"

    def test_valid_values_do_not_emit_warning(self, mock_config_handler, caplog):
        """合法 config 值时不得记录 normalization warning（避免误报噪音）。"""
        with caplog.at_level("WARNING", logger="ui.viewmodels.system_settings_view_model"):
            self._vm_with(mock_config_handler)
        assert not [r for r in caplog.records if "normalized" in r.getMessage()]

    def test_static_normalize_alias_mapping_to_invalid_falls_back(self):
        """别名映射结果非法时应回落 default（防御别名契约将来指向非法值）。"""
        normalize = SystemSettingsViewModel._normalize_dropdown_value
        assert normalize("x", ["a", "b"], "default", alias={"x": "out-of-set"}) == "default"

    def test_static_normalize_empty_and_none_fall_back(self):
        """空串/None 输入应回落 default（不触发越界/异常）。"""
        normalize = SystemSettingsViewModel._normalize_dropdown_value
        assert normalize("", ["a", "b"], "default") == "default"
        assert normalize(None, ["a", "b"], "default") == "default"

    def test_static_normalize_alias_missing_falls_back(self):
        """alias 未命中且不在合法集合时回落 default。"""
        normalize = SystemSettingsViewModel._normalize_dropdown_value
        assert normalize("en-GB", ["zh_CN", "en_US"], "zh_CN", alias={"en": "en_US"}) == "zh_CN"


# --- D8-06: 异步加载配置与 keyring 可用性 (R16) ---


class TestAsyncConfigLoad:
    """构造期不做同步 IO；挂载后 load() 经 IO 线程池读取（R16）。"""

    def test_constructor_does_not_read_config(self, mock_config_handler):
        vm = SystemSettingsViewModel()
        mock_config_handler.get_locale.assert_not_called()
        mock_config_handler.get_theme_name.assert_not_called()
        assert vm.state.keyring_checking is True

    @pytest.mark.asyncio
    async def test_load_offloads_to_io_pool_and_applies(self, mock_config_handler, mock_thread_pool):
        mock_config_handler.get_theme_name.return_value = "navy"
        vm = SystemSettingsViewModel()
        await vm.load()
        args, _ = mock_thread_pool[0].run_async.call_args
        assert args[0] is TaskType.IO
        assert vm.state.theme_value == "navy"
        assert vm.state.keyring_checking is False

    @pytest.mark.asyncio
    async def test_load_failure_clears_checking(self, mock_config_handler, mock_thread_pool):
        mock_thread_pool[0].run_async = AsyncMock(side_effect=RuntimeError("disk unavailable"))
        vm = SystemSettingsViewModel()
        await vm.load()
        assert vm.state.keyring_checking is False
        # 无法判定可用性时 fail closed，不得渲染为「无问题」（R21）。
        assert vm.state.keyring_available is False

    @pytest.mark.asyncio
    async def test_load_cancelled_propagates(self, mock_config_handler, mock_thread_pool):
        mock_thread_pool[0].run_async = AsyncMock(side_effect=asyncio.CancelledError())
        vm = SystemSettingsViewModel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.load()
        assert isinstance(exc_info.value, asyncio.CancelledError)


# --- D8-06: 取消时等底层写入结果确定后再协调 is_saving ---


class TestPersistCancellationSettlement:
    """取消只终止等待；is_saving 保持到 IO 写入真正终结，防迟到写入与状态分裂。"""

    @pytest.mark.asyncio
    async def test_cancel_keeps_saving_until_persist_settles(self, mock_config_handler, mock_thread_pool):
        started = asyncio.Event()
        release = asyncio.Event()

        async def _slow_run_async(task_type, func, *args, **kwargs):
            started.set()
            await release.wait()
            return func(*args, **kwargs)

        mock_thread_pool[0].run_async = AsyncMock(side_effect=_slow_run_async)
        vm = SystemSettingsViewModel()
        task = asyncio.create_task(vm.save_language("en_US"))
        await started.wait()
        assert vm.state.is_saving is True

        task.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)

        # 底层写入尚未终结：is_saving 必须保持 True，阻止并发第二次写。
        assert vm.state.is_saving is True
        assert await vm.save_theme("light") is False

        release.set()
        for _ in range(100):
            if not vm.state.is_saving:
                break
            await asyncio.sleep(0)
        assert vm.state.is_saving is False
        mock_config_handler.set_locale.assert_called_once_with("en_US")
