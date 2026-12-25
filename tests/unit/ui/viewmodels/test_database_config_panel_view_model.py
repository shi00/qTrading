"""DatabaseConfigPanelViewModel 单元测试（Phase 3.2.1 TDD Red）。

测试 VM state/commands，不依赖 Flet 渲染。
VM 是独立类，消费方（DatabaseTab/OnboardingWizard）直接实例化以调用 commands。
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from data.persistence.db_config_service import ConnectionStatus
from ui.viewmodels.database_config_panel_view_model import (
    DatabaseConfigPanelViewModel,
    DatabaseConfigState,
)
from utils.config.db import DatabaseMode, DatabaseModeResolution
from utils.thread_pool import TaskType

pytestmark = pytest.mark.unit


# --- Fixtures ---


@pytest.fixture
def mock_config_handler():
    """Mock ConfigHandler 模块级 patch（VM 构造时加载配置）。"""
    with (
        patch("ui.viewmodels.database_config_panel_view_model.ConfigHandler") as m,
        patch(
            "ui.viewmodels.database_config_panel_view_model.describe_db_env_override",
            return_value=None,
        ),
    ):
        m.get_db_config.return_value = {
            "host": "localhost",
            "port": 5432,
            "user": "postgres",
            "database": "astock",
        }
        m.get_db_password.return_value = ""
        m.save_db_config.return_value = True
        yield m


@pytest.fixture
def mock_thread_pool():
    """Mock ThreadPoolManager.run_async 为同步 passthrough。"""

    async def _passthrough(task_type, func, *args, **kwargs):
        return func(*args, **kwargs)

    mock_tpm = MagicMock()
    mock_tpm.run_async = AsyncMock(side_effect=_passthrough)
    with patch(
        "ui.viewmodels.database_config_panel_view_model.ThreadPoolManager",
        return_value=mock_tpm,
    ):
        yield mock_tpm


def _make_vm(
    mock_config_handler,
    *,
    on_save_callback: Callable | None = None,
    on_test_success_callback: Callable | None = None,
    on_change: Callable | None = None,
    on_loading_change: Callable | None = None,
    load_password: bool = False,
    activate_mode_on_save: bool = False,
) -> DatabaseConfigPanelViewModel:
    return DatabaseConfigPanelViewModel(
        on_save_callback=on_save_callback,
        on_test_success_callback=on_test_success_callback,
        on_change=on_change,
        on_loading_change=on_loading_change,
        load_password=load_password,
        activate_mode_on_save=activate_mode_on_save,
    )


# --- State immutability ---


class TestStateImmutability:
    def test_state_is_frozen(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        with pytest.raises(FrozenInstanceError):
            vm.state.host = "modified"  # type: ignore[misc]

    def test_state_default_values(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        assert vm.state.host == "localhost"
        assert vm.state.port == "5432"
        assert vm.state.user == "postgres"
        assert vm.state.database == "astock"
        assert vm.state.create_if_not_exists is True
        assert vm.state.is_verifying is False
        assert vm.state.is_saving is False
        assert vm.state.status_message is None
        assert vm.state.status_type == "info"
        assert vm.state.db_info is None


# --- Config loading (D09-08: 异步加载，构造期零 Keyring IO) ---


class TestConfigLoading:
    @pytest.mark.asyncio
    async def test_load_config_populates_state(self, mock_config_handler, mock_thread_pool):
        mock_config_handler.get_db_config.return_value = {
            "host": "db.example.com",
            "port": 3306,
            "user": "admin",
            "database": "mydb",
        }
        vm = _make_vm(mock_config_handler)
        assert await vm.load_config() is True
        assert vm.state.host == "db.example.com"
        assert vm.state.port == "3306"
        assert vm.state.user == "admin"
        assert vm.state.database == "mydb"

    @pytest.mark.asyncio
    async def test_load_config_defaults_when_empty(self, mock_config_handler, mock_thread_pool):
        mock_config_handler.get_db_config.return_value = {}
        vm = _make_vm(mock_config_handler)
        assert await vm.load_config() is True
        assert vm.state.host == "localhost"
        assert vm.state.port == "5432"
        assert vm.state.user == "postgres"
        assert vm.state.database == "astock"

    @pytest.mark.asyncio
    async def test_load_password_true_loads_password(self, mock_config_handler, mock_thread_pool):
        mock_config_handler.get_db_password.return_value = "secret123"
        vm = _make_vm(mock_config_handler, load_password=True)
        assert await vm.load_config() is True
        assert vm.state.password == "secret123"

    @pytest.mark.asyncio
    async def test_load_password_false_does_not_load_password(self, mock_config_handler, mock_thread_pool):
        mock_config_handler.get_db_password.return_value = "secret123"
        vm = _make_vm(mock_config_handler, load_password=False)
        assert await vm.load_config() is True
        assert vm.state.password == ""
        mock_config_handler.get_db_password.assert_not_called()


# --- Update commands ---


class TestUpdateCommands:
    def test_update_host(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_host("newhost")
        assert vm.state.host == "newhost"

    def test_update_port_valid(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_port("6543")
        assert vm.state.port == "6543"

    def test_update_port_invalid_keeps_raw_value(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_port("abc")
        assert vm.state.port == "abc"

    def test_update_port_empty_keeps_empty(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_port("")
        assert vm.state.port == ""

    def test_update_user(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_user("newuser")
        assert vm.state.user == "newuser"

    def test_update_password(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_password("newpass")
        assert vm.state.password == "newpass"

    def test_update_database(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_database("newdb")
        assert vm.state.database == "newdb"

    def test_update_create_if_not_exists(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_create_if_not_exists(False)
        assert vm.state.create_if_not_exists is False

    def test_update_triggers_on_change(self, mock_config_handler):
        on_change = MagicMock()
        vm = _make_vm(mock_config_handler, on_change=on_change)
        vm.update_host("newhost")
        on_change.assert_called_once()

    def test_update_without_on_change_no_error(self, mock_config_handler):
        vm = _make_vm(mock_config_handler, on_change=None)
        vm.update_host("newhost")  # 不应抛异常


# --- Subscribe / notify ---


class TestSubscribeNotify:
    def test_subscribe_receives_state_changes(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        received: list[DatabaseConfigState] = []
        vm.subscribe(lambda s: received.append(s))
        vm.update_host("newhost")
        assert len(received) == 1
        assert received[0].host == "newhost"

    def test_unsubscribe_stops_receiving(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        received: list[DatabaseConfigState] = []
        unsub = vm.subscribe(lambda s: received.append(s))
        unsub()
        vm.update_host("newhost")
        assert len(received) == 0

    def test_multiple_subscribers_all_notified(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        received_a: list[DatabaseConfigState] = []
        received_b: list[DatabaseConfigState] = []
        vm.subscribe(lambda s: received_a.append(s))
        vm.subscribe(lambda s: received_b.append(s))
        vm.update_host("newhost")
        assert len(received_a) == 1
        assert len(received_b) == 1

    def test_dispose_clears_subscribers(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        received: list[DatabaseConfigState] = []
        vm.subscribe(lambda s: received.append(s))
        vm.dispose()
        vm.update_host("newhost")
        assert len(received) == 0


# --- get_config / set_config ---


class TestGetSetConfig:
    def test_get_config_returns_all_fields(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_host("myhost")
        vm.update_port("5433")
        vm.update_user("myuser")
        vm.update_password("mypass")
        vm.update_database("mydb")
        vm.update_create_if_not_exists(True)

        config = vm.get_config()

        assert config["host"] == "myhost"
        assert config["port"] == 5433
        assert config["user"] == "myuser"
        assert config["password"] == "mypass"
        assert config["database"] == "mydb"
        assert config["create_if_not_exists"] is True

    def test_set_config_updates_state(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.set_config(
            {
                "host": "newhost",
                "port": 3306,
                "user": "newuser",
                "password": "newpass",
                "database": "newdb",
                "create_if_not_exists": False,
            }
        )
        assert vm.state.host == "newhost"
        assert vm.state.port == "3306"
        assert vm.state.user == "newuser"
        assert vm.state.password == "newpass"
        assert vm.state.database == "newdb"
        assert vm.state.create_if_not_exists is False

    def test_set_config_notifies_subscribers(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        received: list[DatabaseConfigState] = []
        vm.subscribe(lambda s: received.append(s))
        vm.set_config({"host": "newhost"})
        assert len(received) == 1


# --- load_config (async, R16) ---


class TestLoadConfigCommand:
    @pytest.mark.asyncio
    async def test_load_config_reloads_from_config_handler(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        # 修改 state
        vm.update_host("modified")
        assert vm.state.host == "modified"
        # ConfigHandler 返回新值
        mock_config_handler.get_db_config.return_value = {
            "host": "reloaded.com",
            "port": 5432,
            "user": "postgres",
            "database": "astock",
        }
        assert await vm.load_config() is True
        # dirty 字段（用户已改）不被加载结果覆盖
        assert vm.state.host == "modified"
        assert vm.state.database == "astock"

    @pytest.mark.asyncio
    async def test_load_config_notifies_subscribers(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        received: list[DatabaseConfigState] = []
        vm.subscribe(lambda s: received.append(s))
        assert await vm.load_config() is True
        assert len(received) == 1


class TestAsyncConfigLoadSafety:
    """D09-08 对抗性守护：构造零 Keyring IO / IO 线程池 / R21 / R2 / dispose / 保存防覆盖。"""

    def test_constructor_does_not_touch_keyring(self, monkeypatch):
        """构造期（渲染/挂载期）不得同步调用系统 Keyring（R16）。"""
        keyring_calls: list[tuple] = []

        def _record(*args, **kwargs):
            keyring_calls.append((args, kwargs))
            return None

        monkeypatch.setattr("keyring.get_password", _record)
        monkeypatch.setattr("keyring.set_password", _record)

        vm = DatabaseConfigPanelViewModel(load_password=True)

        assert keyring_calls == []
        assert vm.state.host == "localhost"
        assert vm.state.password == ""
        # 模式解析同样延迟到 load_config（未加载前不得展示猜测出的「当前生效模式」）
        assert vm.state.mode_resolution is None

    @pytest.mark.asyncio
    async def test_load_config_offloads_read_to_io_pool(self, mock_config_handler, mock_thread_pool):
        """R16：连接配置与密码读取必须经 ThreadPoolManager + TaskType.IO。"""
        mock_config_handler.get_db_password.return_value = "stored_pass"
        vm = _make_vm(mock_config_handler, load_password=True)

        assert await vm.load_config() is True

        mock_thread_pool.run_async.assert_awaited_once()
        assert mock_thread_pool.run_async.call_args.args[0] == TaskType.IO
        assert vm.state.password == "stored_pass"

    @pytest.mark.asyncio
    async def test_load_config_preserves_dirty_password(self, mock_config_handler, mock_thread_pool):
        """加载结果不得覆盖用户已输入的密码。"""
        mock_config_handler.get_db_password.return_value = "stored_pass"
        vm = _make_vm(mock_config_handler, load_password=True)
        vm.update_password("typed_pass")

        assert await vm.load_config() is True

        assert vm.state.password == "typed_pass"

    @pytest.mark.asyncio
    async def test_load_config_read_failure_is_not_disguised_as_empty_config(
        self, mock_config_handler, mock_thread_pool
    ):
        """R21：读取失败必须显式报错，不得伪装成「无配置且正常」。"""
        mock_config_handler.get_db_password.side_effect = RuntimeError("keyring backend locked")
        vm = _make_vm(mock_config_handler, load_password=True)

        assert await vm.load_config() is False

        assert vm.state.status_type == "error"
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "error_state_load_failed_message"

    @pytest.mark.asyncio
    async def test_load_config_timeout_is_not_disguised_as_empty_config(self, mock_config_handler, mock_thread_pool):
        """R21：Keyring 超时必须显式报错。"""

        def _timeout_and_close(coro, timeout=None):
            coro.close()
            raise TimeoutError("keyring read timed out")

        with patch(
            "ui.viewmodels.database_config_panel_view_model.asyncio.wait_for",
            side_effect=_timeout_and_close,
        ):
            vm = _make_vm(mock_config_handler, load_password=True)
            assert await vm.load_config() is False

        assert vm.state.status_type == "error"
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "error_state_load_failed_message"

    @pytest.mark.asyncio
    async def test_load_config_propagates_cancelled_error(self, mock_config_handler, mock_thread_pool):
        """R2：取消必须显式传播。"""
        vm = _make_vm(mock_config_handler, load_password=True)
        mock_thread_pool.run_async = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.load_config()

        assert type(exc_info.value) is asyncio.CancelledError
        # 取消不是读取失败：不得置 error 状态
        assert vm.state.status_message is None

    @pytest.mark.asyncio
    async def test_load_config_result_ignored_after_dispose(self, mock_config_handler):
        """卸载（dispose）后迟到的加载结果不得写入已销毁 state。"""
        started = asyncio.Event()
        release = asyncio.Event()

        async def _slow(task_type, func, *args, **kwargs):
            started.set()
            await release.wait()
            return func(*args, **kwargs)

        mock_tpm = MagicMock()
        mock_tpm.run_async = AsyncMock(side_effect=_slow)
        mock_config_handler.get_db_password.return_value = "late_pass"

        with patch(
            "ui.viewmodels.database_config_panel_view_model.ThreadPoolManager",
            return_value=mock_tpm,
        ):
            vm = _make_vm(mock_config_handler, load_password=True)
            task = asyncio.create_task(vm.load_config())
            await started.wait()
            vm.dispose()
            release.set()

            assert await task is False

        assert vm.state.password == ""

    @pytest.mark.asyncio
    async def test_save_config_waits_for_load_before_persisting(self, mock_config_handler, mock_thread_pool):
        """未加载完成即保存：必须先补齐加载，不得把空密码写回覆盖已存凭据（R21）。"""
        mock_config_handler.get_db_password.return_value = "stored_pass"
        vm = _make_vm(mock_config_handler, load_password=True)

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=_success_result())
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(True, ""))
            assert await vm.save_config() is True

        assert mock_config_handler.save_db_config.call_args.kwargs["password"] == "stored_pass"

    @pytest.mark.asyncio
    async def test_save_config_fail_closed_when_config_cannot_be_loaded(self, mock_config_handler, mock_thread_pool):
        """配置读取失败时保存必须 fail-closed（不落盘、不报成功）。"""
        mock_config_handler.get_db_password.side_effect = RuntimeError("keyring backend locked")
        vm = _make_vm(mock_config_handler, load_password=True)

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock()
            assert await vm.save_config() is False
            mock_svc.test_connection.assert_not_called()

        mock_config_handler.save_db_config.assert_not_called()
        assert vm.state.status_type == "error"

    @pytest.mark.asyncio
    async def test_test_connection_waits_for_load_before_using_password(self, mock_config_handler, mock_thread_pool):
        """未加载完成即测试连接：必须先补齐加载，不得用首帧空密码发起必失败的认证。"""
        mock_config_handler.get_db_password.return_value = "stored_pass"
        vm = _make_vm(mock_config_handler, load_password=True)

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=_success_result())
            mock_svc.get_database_info = AsyncMock(return_value=None)
            assert await vm.test_connection() is True

        assert mock_svc.test_connection.call_args.kwargs["password"] == "stored_pass"

    @pytest.mark.asyncio
    async def test_late_load_does_not_revert_refreshed_mode_resolution(self, mock_config_handler, mock_thread_pool):
        """迟到的 load_config 不得用旧解析结果回退已刷新的模式身份展示。"""
        mock_config_handler.resolve_database_mode.return_value = _external_resolution(configured=DatabaseMode.EMBEDDED)
        mock_config_handler.save_database_mode.return_value = True
        vm = _make_vm(mock_config_handler)
        assert await vm.load_config() is True

        with patch.object(DatabaseConfigPanelViewModel, "_has_active_database_operation", return_value=False):
            assert await vm.switch_to_embedded_mode() is True

        # 迟到加载读到的是切换前的旧解析（configured 仍为 EXTERNAL）
        mock_config_handler.resolve_database_mode.return_value = _external_resolution(configured=DatabaseMode.EXTERNAL)
        assert await vm.load_config() is True

        assert vm.state.mode_resolution is not None
        assert vm.state.mode_resolution.configured_mode is DatabaseMode.EMBEDDED

    @pytest.mark.asyncio
    async def test_active_mode_frozen_on_first_successful_load(self, mock_config_handler, mock_thread_pool):
        """UIR-F15-001：首次成功加载冻结「当前生效模式」，保存偏好后不误显示为已生效。"""
        mock_config_handler.resolve_database_mode.return_value = _external_resolution(configured=DatabaseMode.EMBEDDED)
        vm = _make_vm(mock_config_handler)
        assert await vm.load_config() is True
        assert vm.state.mode_resolution is not None
        assert vm.state.mode_resolution.mode is DatabaseMode.EXTERNAL

        mock_config_handler.save_database_mode.return_value = True
        mock_config_handler.resolve_database_mode.return_value = _external_resolution(configured=DatabaseMode.EMBEDDED)
        with patch.object(DatabaseConfigPanelViewModel, "_has_active_database_operation", return_value=False):
            assert await vm.switch_to_embedded_mode() is True

        assert vm.state.mode_resolution is not None
        # 当前生效模式仍为进程启动时的 EXTERNAL，configured 变为 EMBEDDED（重启后生效）
        assert vm.state.mode_resolution.mode is DatabaseMode.EXTERNAL
        assert vm.state.mode_resolution.configured_mode is DatabaseMode.EMBEDDED
        assert vm.state.mode_resolution.restart_required is True


# --- validate ---


class TestValidate:
    def test_validate_empty_host_returns_false(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_host("")
        is_valid, msg = vm.validate()
        assert is_valid is False
        assert msg is not None
        assert msg.key == "wizard_err_host_required"

    def test_validate_empty_user_returns_false(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_user("")
        is_valid, msg = vm.validate()
        assert is_valid is False
        assert msg is not None
        assert msg.key == "wizard_err_user_required"

    def test_validate_empty_database_returns_false(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_user("postgres")
        vm.update_database("")
        is_valid, msg = vm.validate()
        assert is_valid is False
        assert msg is not None
        assert msg.key == "wizard_err_db_required"

    def test_validate_invalid_port_returns_false(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("abc")
        vm.update_user("postgres")
        vm.update_database("astock")
        is_valid, msg = vm.validate()
        assert is_valid is False
        assert msg is not None
        assert msg.key == "wizard_err_port_number"

    def test_validate_port_out_of_range_returns_false(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("99999")
        vm.update_user("postgres")
        vm.update_database("astock")
        is_valid, msg = vm.validate()
        assert is_valid is False
        assert msg is not None
        assert msg.key == "wizard_err_port_range"

    def test_validate_valid_config_returns_true(self, mock_config_handler):
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_database("astock")
        is_valid, msg = vm.validate()
        assert is_valid is True
        assert msg is None


# --- test_connection (async) ---


class TestConnectionCommand:
    @pytest.mark.asyncio
    async def test_test_connection_success(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.SUCCESS
        mock_result.message = "Connection successful"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.get_database_info = AsyncMock(return_value=None)
            result = await vm.test_connection()

        assert result is True
        assert vm.state.status_type == "success"
        assert vm.state.status_message is not None
        assert vm.state.is_verifying is False

    @pytest.mark.asyncio
    async def test_test_connection_database_not_found_with_create(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")
        vm.update_create_if_not_exists(True)

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.DATABASE_NOT_FOUND
        mock_result.message = "Database not found"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            result = await vm.test_connection()

        assert result is True
        assert vm.state.status_type == "warning"

    @pytest.mark.asyncio
    async def test_test_connection_database_not_found_without_create(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")
        vm.update_create_if_not_exists(False)

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.DATABASE_NOT_FOUND
        mock_result.message = "Database not found"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            result = await vm.test_connection()

        assert result is False
        assert vm.state.status_type == "error"

    @pytest.mark.asyncio
    async def test_test_connection_failure(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.CONNECTION_ERROR
        mock_result.message = "Connection failed"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            result = await vm.test_connection()

        assert result is False
        assert vm.state.status_type == "error"

    @pytest.mark.asyncio
    async def test_test_connection_validation_failure(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        vm.update_host("")  # 空 host 导致 validation 失败
        result = await vm.test_connection()
        assert result is False
        assert vm.state.status_type == "error"

    @pytest.mark.asyncio
    async def test_test_connection_triggers_on_loading_change(self, mock_config_handler, mock_thread_pool):
        on_loading_change = MagicMock()
        vm = _make_vm(mock_config_handler, on_loading_change=on_loading_change)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.SUCCESS
        mock_result.message = "ok"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.get_database_info = AsyncMock(return_value=None)
            await vm.test_connection()

        # on_loading_change(True) at start, on_loading_change(False) at end
        assert on_loading_change.call_count == 2
        assert on_loading_change.call_args_list[0][0][0] is True
        assert on_loading_change.call_args_list[1][0][0] is False

    @pytest.mark.asyncio
    async def test_test_connection_success_triggers_on_test_success_callback(
        self, mock_config_handler, mock_thread_pool
    ):
        on_test_success = MagicMock()
        vm = _make_vm(mock_config_handler, on_test_success_callback=on_test_success)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.SUCCESS
        mock_result.message = "ok"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.get_database_info = AsyncMock(return_value=None)
            await vm.test_connection()

        on_test_success.assert_called_once()


# --- save_config (async) ---


class TestSaveConfigCommand:
    @pytest.mark.asyncio
    async def test_save_config_success(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.SUCCESS
        mock_result.message = "ok"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(True, ""))
            result = await vm.save_config()

        assert result is True
        assert vm.state.status_type == "success"
        mock_config_handler.save_db_config.assert_called_once()

    @pytest.mark.asyncio
    async def test_save_config_database_not_found_with_create(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")
        vm.update_create_if_not_exists(True)

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.DATABASE_NOT_FOUND
        mock_result.message = "not found"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.create_database = AsyncMock(return_value=(True, ""))
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(True, ""))
            result = await vm.save_config()

        assert result is True
        mock_svc.create_database.assert_called_once()

    @pytest.mark.asyncio
    async def test_save_config_failure(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.CONNECTION_ERROR
        mock_result.message = "failed"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            result = await vm.save_config()

        assert result is False
        assert vm.state.status_type == "error"

    @pytest.mark.asyncio
    async def test_save_config_validation_failure(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        vm.update_host("")  # 空 host
        result = await vm.save_config()
        assert result is False
        assert vm.state.status_type == "error"

    @pytest.mark.asyncio
    async def test_save_config_success_triggers_on_save_callback(self, mock_config_handler, mock_thread_pool):
        on_save = MagicMock()
        vm = _make_vm(mock_config_handler, on_save_callback=on_save)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.SUCCESS
        mock_result.message = "ok"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(True, ""))
            await vm.save_config()

        on_save.assert_called_once()

    @pytest.mark.asyncio
    async def test_save_config_already_saving_returns_false(self, mock_config_handler, mock_thread_pool):
        """重入守卫：is_saving=True 时直接返回 False，不执行保存流程。"""
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        # 模拟正在保存中
        vm._set_state(is_saving=True)  # type: ignore[attr-defined]

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock()
            mock_svc.ensure_tables_exist = AsyncMock()
            result = await vm.save_config()

        assert result is False
        assert vm.state.status_type == "warning"
        # 不应触达 service 层
        mock_svc.test_connection.assert_not_called()
        mock_svc.ensure_tables_exist.assert_not_called()


class TestSaveConfigEnvOverride:
    """D1-05: 环境变量覆盖生效时不得报「保存成功」，须显式告警生效来源。"""

    @staticmethod
    def _prepare(vm) -> None:
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

    @pytest.mark.asyncio
    async def test_save_config_env_override_shows_warning(self, mock_config_handler, mock_thread_pool):
        vm = _make_vm(mock_config_handler)
        self._prepare(vm)

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.SUCCESS
        mock_result.message = "ok"

        with (
            patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc,
            patch(
                "ui.viewmodels.database_config_panel_view_model.describe_db_env_override",
                return_value="DB_PASSWORD",
            ),
        ):
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(True, ""))
            result = await vm.save_config()

        assert result is True
        assert vm.state.status_type == "warning"
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "secrets_save_overridden"
        assert vm.state.status_message.params["env_var"] == "DB_PASSWORD"

    @pytest.mark.asyncio
    async def test_save_config_database_url_override_shows_warning(self, mock_config_handler, mock_thread_pool):
        """DATABASE_URL 覆盖整个连接目标（host 配置不生效）同样须告警。"""
        vm = _make_vm(mock_config_handler)
        self._prepare(vm)

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.SUCCESS
        mock_result.message = "ok"

        with (
            patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc,
            patch(
                "ui.viewmodels.database_config_panel_view_model.describe_db_env_override",
                return_value="DATABASE_URL",
            ),
        ):
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(True, ""))
            result = await vm.save_config()

        assert result is True
        assert vm.state.status_type == "warning"
        assert vm.state.status_message is not None
        assert vm.state.status_message.params["env_var"] == "DATABASE_URL"


# --- 覆盖率补全：subscribe/_unsubscribe 边界 + get_config 异常分支 ---


class TestSubscribeNotifyEdgeCases:
    def test_unsubscribe_twice_does_not_raise(self, mock_config_handler):
        """重复退订不应抛异常（覆盖 _unsubscribe 中 callback 已不在列表的 False 分支）。"""
        vm = _make_vm(mock_config_handler)
        unsub = vm.subscribe(lambda s: None)
        unsub()
        unsub()  # 第二次退订：callback 已不在 _subscribers
        assert vm._subscribers == []  # type: ignore[attr-defined]


class TestGetConfigEdgeCases:
    def test_get_config_invalid_port_falls_back_to_5432(self, mock_config_handler):
        """port 无法解析为 int 时 fallback 5432（覆盖 get_config except 分支）。"""
        vm = _make_vm(mock_config_handler)
        vm.update_port("abc")
        config = vm.get_config()
        assert config["port"] == 5432


# --- 覆盖率补全：test_connection 边界与异常路径 ---


class TestConnectionEdgeCases:
    @pytest.mark.asyncio
    async def test_test_connection_already_verifying_returns_false(self, mock_config_handler, mock_thread_pool):
        """重入守卫：is_verifying=True 时直接返回 False，不执行测试流程。"""
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")
        vm._set_state(is_verifying=True)  # type: ignore[attr-defined]

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock()
            result = await vm.test_connection()

        assert result is False
        assert vm.state.status_type == "warning"
        mock_svc.test_connection.assert_not_called()

    @pytest.mark.asyncio
    async def test_test_connection_success_with_db_info(self, mock_config_handler, mock_thread_pool):
        """SUCCESS 且 get_database_info 返回非空时，db_info 写入 state。"""
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.SUCCESS
        mock_result.message = "ok"

        mock_info = MagicMock()
        mock_info.version = "PostgreSQL 16.0"
        mock_info.size = "100 MB"
        mock_info.table_count = 42

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.get_database_info = AsyncMock(return_value=mock_info)
            result = await vm.test_connection()

        assert result is True
        assert vm.state.db_info is not None
        assert vm.state.db_info.params["version"] == "PostgreSQL 16.0"
        assert vm.state.db_info.params["size"] == "100 MB"
        assert vm.state.db_info.params["tables"] == 42

    @pytest.mark.asyncio
    async def test_test_connection_db_not_found_with_create_triggers_callback(
        self, mock_config_handler, mock_thread_pool
    ):
        """DATABASE_NOT_FOUND + create_if_not_exists=True 时触发 on_test_success_callback。"""
        on_test_success = MagicMock()
        vm = _make_vm(mock_config_handler, on_test_success_callback=on_test_success)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")
        vm.update_create_if_not_exists(True)

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.DATABASE_NOT_FOUND
        mock_result.message = "not found"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            result = await vm.test_connection()

        assert result is True
        on_test_success.assert_called_once()

    @pytest.mark.asyncio
    async def test_test_connection_value_error_exception(self, mock_config_handler, mock_thread_pool):
        """test_connection 抛 ValueError 时分类错误并显示 error 状态。"""
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(side_effect=ValueError("bad value"))
            result = await vm.test_connection()

        assert result is False
        assert vm.state.status_type == "error"
        assert vm.state.status_message is not None
        assert vm.state.is_verifying is False

    @pytest.mark.asyncio
    async def test_test_connection_generic_exception(self, mock_config_handler, mock_thread_pool):
        """test_connection 抛通用 Exception 时分类错误并显示 error 状态。"""
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(side_effect=RuntimeError("boom"))
            result = await vm.test_connection()

        assert result is False
        assert vm.state.status_type == "error"
        assert vm.state.status_message is not None
        assert vm.state.is_verifying is False


# --- 覆盖率补全：save_config 异常路径 ---


class TestSaveConfigEdgeCases:
    @pytest.mark.asyncio
    async def test_save_config_create_database_fails(self, mock_config_handler, mock_thread_pool):
        """DATABASE_NOT_FOUND + create_if_not_exists=True 但 create_database 失败时返回 False。"""
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")
        vm.update_create_if_not_exists(True)

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.DATABASE_NOT_FOUND
        mock_result.message = "not found"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.create_database = AsyncMock(return_value=(False, "create failed"))
            result = await vm.save_config()

        assert result is False
        assert vm.state.status_type == "error"

    @pytest.mark.asyncio
    async def test_save_config_ensure_tables_fails(self, mock_config_handler, mock_thread_pool):
        """ensure_tables_exist 失败时返回 False 并显示 error。"""
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.SUCCESS
        mock_result.message = "ok"

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(False, "tables failed"))
            result = await vm.save_config()

        assert result is False
        assert vm.state.status_type == "error"

    @pytest.mark.asyncio
    async def test_save_config_persist_failure_returns_false(self, mock_config_handler, mock_thread_pool):
        """UIR-F15-002: save_db_config=False 不得报成功（错误态、无 success 回调、is_saving 复原）。"""
        on_save = MagicMock()
        vm = _make_vm(mock_config_handler, on_save_callback=on_save)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.SUCCESS
        mock_result.message = "ok"
        mock_config_handler.save_db_config.return_value = False

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(True, ""))
            result = await vm.save_config()

        assert result is False
        assert vm.state.status_type == "error"
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "db_save_failed"
        assert vm.state.is_saving is False
        on_save.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_config_non_bool_persist_result_is_failure(self, mock_config_handler, mock_thread_pool):
        """UIR-F15-002: save_db_config 返回非 True（None/MagicMock）时必须按失败处理。"""
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.SUCCESS
        mock_result.message = "ok"
        mock_config_handler.save_db_config.return_value = None

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(True, ""))
            result = await vm.save_config()

        assert result is False
        assert vm.state.status_type == "error"
        assert vm.state.is_saving is False

    @pytest.mark.asyncio
    async def test_save_config_cancelled_during_persist_propagates(self, mock_config_handler, mock_thread_pool):
        """R2: 持久化 await 抛 CancelledError 时必须传播，且 is_saving 在 finally 复原。"""
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        mock_result = MagicMock()
        mock_result.status = ConnectionStatus.SUCCESS
        mock_result.message = "ok"
        mock_thread_pool.run_async = AsyncMock(side_effect=asyncio.CancelledError())

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=mock_result)
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(True, ""))
            with pytest.raises(asyncio.CancelledError):
                await vm.save_config()

        assert vm.state.is_saving is False

    @pytest.mark.asyncio
    async def test_save_config_exception(self, mock_config_handler, mock_thread_pool):
        """save_config 流程抛通用 Exception 时分类错误并返回 False。"""
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(side_effect=RuntimeError("boom"))
            result = await vm.save_config()

        assert result is False
        assert vm.state.status_type == "error"
        assert vm.state.is_saving is False


# --- save_show_advanced (async, R16 IO offload) ---


class TestSaveShowAdvanced:
    """save_show_advanced: R16 ConfigHandler.save_config 通过 ThreadPoolManager offload."""

    @pytest.mark.asyncio
    async def test_save_show_advanced_offloads_to_thread_pool(self, mock_config_handler, mock_thread_pool):
        """DoD: 调 ThreadPoolManager.run_async(TaskType.IO, ConfigHandler.save_config, {...})."""
        vm = _make_vm(mock_config_handler)
        await vm.save_show_advanced(True)

        mock_thread_pool.run_async.assert_awaited_once()
        call_args = mock_thread_pool.run_async.call_args
        assert call_args.args[0] == TaskType.IO
        assert call_args.args[1] is mock_config_handler.save_config
        assert call_args.args[2] == {"db_show_advanced": True}
        mock_config_handler.save_config.assert_called_once_with({"db_show_advanced": True})

    @pytest.mark.asyncio
    async def test_save_show_advanced_false_value(self, mock_config_handler, mock_thread_pool):
        """DoD: value=False 时传 {"db_show_advanced": False}."""
        vm = _make_vm(mock_config_handler)
        await vm.save_show_advanced(False)

        call_args = mock_thread_pool.run_async.call_args
        assert call_args.args[2] == {"db_show_advanced": False}

    @pytest.mark.asyncio
    async def test_save_show_advanced_propagates_cancelled_error(self, mock_config_handler, mock_thread_pool):
        """R2: ThreadPoolManager 抛 CancelledError 时必须传播."""
        vm = _make_vm(mock_config_handler)
        mock_thread_pool.run_async = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await vm.save_show_advanced(True)


# --- R9: 异常日志脱敏 + R2: CancelledError 传播 ---


# 测试用 secret 必须长度 >= 8 (DataSanitizer._MIN_SECRET_LEN)
_LEAKED_SECRET = "leaked_db_password_xyz123"


class TestSanitizeErrorAndCancelledError:
    """R9: 异常日志中不得出现明文 secret; R2: CancelledError 必须传播。"""

    @pytest.fixture(autouse=True)
    def _reset_known_secrets(self):
        """每个测试前后清空 DataSanitizer._known_secrets，避免测试间状态污染。"""
        from utils.sanitizers import DataSanitizer

        DataSanitizer._reset_known_secrets()
        yield
        DataSanitizer._reset_known_secrets()

    @pytest.mark.asyncio
    async def test_test_connection_logs_sanitized_error(self, mock_config_handler, mock_thread_pool, caplog):
        """test_connection 抛含 secret 的异常时，日志中不得出现明文 secret。

        模拟真实场景：secret 已通过 ConfigHandler.get_db_password() 注册到
        DataSanitizer，view_model 的 except 分支用 sanitize_error(e) 脱敏。
        """
        from utils.sanitizers import DataSanitizer

        DataSanitizer.register_secret(_LEAKED_SECRET)
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(side_effect=RuntimeError(f"auth failed: {_LEAKED_SECRET}"))
            with caplog.at_level(logging.ERROR):
                result = await vm.test_connection()

        assert result is False
        assert _LEAKED_SECRET not in caplog.text

    @pytest.mark.asyncio
    async def test_save_config_logs_sanitized_error(self, mock_config_handler, mock_thread_pool, caplog):
        """save_config 抛含 secret 的异常时，日志中不得出现明文 secret。"""
        from utils.sanitizers import DataSanitizer

        DataSanitizer.register_secret(_LEAKED_SECRET)
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(side_effect=RuntimeError(f"auth failed: {_LEAKED_SECRET}"))
            with caplog.at_level(logging.ERROR):
                result = await vm.save_config()

        assert result is False
        assert _LEAKED_SECRET not in caplog.text

    @pytest.mark.asyncio
    async def test_test_connection_propagates_cancelled_error(self, mock_config_handler, mock_thread_pool):
        """R2: test_connection 中 await 抛 CancelledError 时必须传播，不被 except Exception 吞没。"""
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(side_effect=asyncio.CancelledError())
            with pytest.raises(asyncio.CancelledError):
                await vm.test_connection()

    @pytest.mark.asyncio
    async def test_save_config_propagates_cancelled_error(self, mock_config_handler, mock_thread_pool):
        """R2: save_config 中 await 抛 CancelledError 时必须传播，不被 except Exception 吞没。"""
        vm = _make_vm(mock_config_handler)
        vm.update_host("localhost")
        vm.update_port("5432")
        vm.update_user("postgres")
        vm.update_password("pass")
        vm.update_database("astock")

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(side_effect=asyncio.CancelledError())
            with pytest.raises(asyncio.CancelledError):
                await vm.save_config()


# --- UIR-F15-001: 模式切换命令（保存下次启动模式 + 重启生效） ---


def _success_result() -> MagicMock:
    result = MagicMock()
    result.status = ConnectionStatus.SUCCESS
    result.message = "ok"
    return result


def _embedded_resolution() -> DatabaseModeResolution:
    return DatabaseModeResolution(
        mode=DatabaseMode.EMBEDDED,
        source="config",
        configured_mode=DatabaseMode.EMBEDDED,
    )


def _external_resolution(configured: DatabaseMode = DatabaseMode.EXTERNAL) -> DatabaseModeResolution:
    return DatabaseModeResolution(
        mode=DatabaseMode.EXTERNAL,
        source="config",
        configured_mode=configured,
    )


class TestModeSwitchCommands:
    """保存外置配置即切换为外置模式；切回内置模式只写偏好、不热切换引擎。"""

    @pytest.mark.asyncio
    async def test_save_config_activates_external_mode(self, mock_config_handler, mock_thread_pool) -> None:
        mock_config_handler.resolve_database_mode.side_effect = [
            _embedded_resolution(),
            _external_resolution(),
        ]
        mock_config_handler.save_database_mode.return_value = True
        on_save = MagicMock()
        vm = _make_vm(mock_config_handler, on_save_callback=on_save, activate_mode_on_save=True)
        # D09-08：模式冻结改在首次成功加载时进行（构造期不再同步读配置）
        assert await vm.load_config() is True

        with (
            patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc,
            patch.object(DatabaseConfigPanelViewModel, "_has_active_database_operation", return_value=False),
        ):
            mock_svc.test_connection = AsyncMock(return_value=_success_result())
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(True, ""))

            result = await vm.save_config()

        assert result is True
        mock_config_handler.save_database_mode.assert_called_once_with(DatabaseMode.EXTERNAL)
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "settings_db_mode_saved_restart"
        on_save.assert_called_once()

    @pytest.mark.asyncio
    async def test_save_config_mode_persist_failure_is_not_success(self, mock_config_handler, mock_thread_pool) -> None:
        """模式偏好写入失败（非 True）必须报错，不得在配置已写后谎称已切换。"""
        mock_config_handler.resolve_database_mode.return_value = _embedded_resolution()
        mock_config_handler.save_database_mode.return_value = False
        on_save = MagicMock()
        vm = _make_vm(mock_config_handler, on_save_callback=on_save, activate_mode_on_save=True)

        with (
            patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc,
            patch.object(DatabaseConfigPanelViewModel, "_has_active_database_operation", return_value=False),
        ):
            mock_svc.test_connection = AsyncMock(return_value=_success_result())
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(True, ""))

            result = await vm.save_config()

        assert result is False
        assert vm.state.status_type == "error"
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "settings_db_mode_save_failed"
        on_save.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_config_without_activate_keeps_mode_untouched(
        self, mock_config_handler, mock_thread_pool
    ) -> None:
        """引导向导等非设置页消费方仅保存连接配置，不改变模式偏好。"""
        vm = _make_vm(mock_config_handler)

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=_success_result())
            mock_svc.ensure_tables_exist = AsyncMock(return_value=(True, ""))

            result = await vm.save_config()

        assert result is True
        mock_config_handler.save_database_mode.assert_not_called()
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "db_msg_saved"

    @pytest.mark.asyncio
    async def test_switch_to_embedded_mode_persists_preference(self, mock_config_handler, mock_thread_pool) -> None:
        mock_config_handler.resolve_database_mode.side_effect = [
            _external_resolution(),
            _external_resolution(configured=DatabaseMode.EMBEDDED),
        ]
        mock_config_handler.save_database_mode.return_value = True
        vm = _make_vm(mock_config_handler)
        # D09-08：模式冻结改在首次成功加载时进行（构造期不再同步读配置）
        assert await vm.load_config() is True

        with patch.object(DatabaseConfigPanelViewModel, "_has_active_database_operation", return_value=False):
            result = await vm.switch_to_embedded_mode()

        assert result is True
        mock_config_handler.save_database_mode.assert_called_once_with(DatabaseMode.EMBEDDED)
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "settings_db_mode_saved_restart"

    @pytest.mark.asyncio
    async def test_switch_to_embedded_blocked_by_env_mode(self, mock_config_handler, mock_thread_pool) -> None:
        mock_config_handler.resolve_database_mode.return_value = DatabaseModeResolution(
            mode=DatabaseMode.EMBEDDED,
            source="env",
            configured_mode=DatabaseMode.EMBEDDED,
            env_mode=DatabaseMode.EXTERNAL,
            conflict=True,
        )
        vm = _make_vm(mock_config_handler)

        result = await vm.switch_to_embedded_mode()

        assert result is False
        mock_config_handler.save_database_mode.assert_not_called()
        assert vm.state.status_type == "warning"
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "settings_db_mode_env_forced"

    @pytest.mark.asyncio
    async def test_switch_to_embedded_blocked_when_database_busy(self, mock_config_handler, mock_thread_pool) -> None:
        mock_config_handler.resolve_database_mode.return_value = _external_resolution()
        vm = _make_vm(mock_config_handler)

        with patch.object(DatabaseConfigPanelViewModel, "_has_active_database_operation", return_value=True):
            result = await vm.switch_to_embedded_mode()

        assert result is False
        mock_config_handler.save_database_mode.assert_not_called()
        assert vm.state.status_type == "warning"
        assert vm.state.status_message is not None
        assert vm.state.status_message.key == "settings_db_mode_busy"


# --- db_info 必须绑定产生它的连接配置快照 ---


def _db_info_mock() -> MagicMock:
    info = MagicMock()
    info.version = "PostgreSQL 16.0"
    info.size = "100 MB"
    info.table_count = 42
    return info


def _connection_error_result() -> MagicMock:
    result = MagicMock()
    result.status = ConnectionStatus.CONNECTION_ERROR
    result.message = "Connection failed"
    return result


class TestDbInfoConfigSnapshotBinding:
    """目标/凭据变化、验证失败或验证期间改目标后，不得残留旧库元信息。"""

    @staticmethod
    async def _show_db_info(vm: DatabaseConfigPanelViewModel) -> None:
        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=_success_result())
            mock_svc.get_database_info = AsyncMock(return_value=_db_info_mock())
            assert await vm.test_connection() is True
        assert vm.state.db_info is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "value"),
        [
            ("update_host", "other-host"),
            ("update_port", "6543"),
            ("update_user", "other-user"),
            ("update_password", "other-pass"),
            ("update_database", "other-db"),
        ],
    )
    async def test_connection_identity_change_clears_db_info(
        self, mock_config_handler, mock_thread_pool, method_name: str, value: str
    ) -> None:
        """连接身份字段任一变化即清空 db_info（含仅编辑密码）。"""
        vm = _make_vm(mock_config_handler)
        await self._show_db_info(vm)

        getattr(vm, method_name)(value)

        assert vm.state.db_info is None

    @pytest.mark.asyncio
    async def test_create_if_not_exists_change_keeps_db_info(self, mock_config_handler, mock_thread_pool) -> None:
        """create_if_not_exists 不属于连接身份，变化时不应清空 db_info。"""
        vm = _make_vm(mock_config_handler)
        await self._show_db_info(vm)

        vm.update_create_if_not_exists(False)

        assert vm.state.db_info is not None
        assert vm.state.db_info.key == "db_info_format"
        assert vm.state.db_info.params == {"version": "PostgreSQL 16.0", "size": "100 MB", "tables": 42}

    @pytest.mark.asyncio
    async def test_target_change_then_failure_leaves_db_info_empty(self, mock_config_handler, mock_thread_pool) -> None:
        """A 成功展示信息 → 改为 B → B 连接失败：db_info 为空。"""
        vm = _make_vm(mock_config_handler)
        await self._show_db_info(vm)
        vm.update_database("missing_db")

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=_connection_error_result())
            assert await vm.test_connection() is False

        assert vm.state.db_info is None

    @pytest.mark.asyncio
    async def test_failed_retest_of_same_target_clears_db_info(self, mock_config_handler, mock_thread_pool) -> None:
        """同一目标重复测试失败时，旧信息同样作废（开始验证即清空）。"""
        vm = _make_vm(mock_config_handler)
        await self._show_db_info(vm)

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=_connection_error_result())
            assert await vm.test_connection() is False

        assert vm.state.db_info is None

    @pytest.mark.asyncio
    async def test_success_without_db_info_leaves_db_info_empty(self, mock_config_handler, mock_thread_pool) -> None:
        """B 连接成功但 get_database_info 返回 None：db_info 为空。"""
        vm = _make_vm(mock_config_handler)
        await self._show_db_info(vm)

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(return_value=_success_result())
            mock_svc.get_database_info = AsyncMock(return_value=None)
            assert await vm.test_connection() is True

        assert vm.state.db_info is None

    @pytest.mark.asyncio
    async def test_identity_changed_during_verification_discards_db_info(
        self, mock_config_handler, mock_thread_pool
    ) -> None:
        """验证期间目标被修改：迟到的 A 元信息不得写成当前 B 的信息（乱序返回）。"""
        vm = _make_vm(mock_config_handler)

        async def _test_then_change_target(**_kwargs) -> MagicMock:
            vm.update_host("changed-host")
            return _success_result()

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(side_effect=_test_then_change_target)
            mock_svc.get_database_info = AsyncMock(return_value=_db_info_mock())
            assert await vm.test_connection() is True

        assert vm.state.db_info is None

    @pytest.mark.asyncio
    async def test_identity_restored_during_verification_keeps_db_info(
        self, mock_config_handler, mock_thread_pool
    ) -> None:
        """A → B → A（ABA）：当前身份仍为 A，A 的元信息有效，允许提交。"""
        vm = _make_vm(mock_config_handler)

        async def _test_then_restore_target(**_kwargs) -> MagicMock:
            vm.update_host("other-host")
            vm.update_host("localhost")
            return _success_result()

        with patch("ui.viewmodels.database_config_panel_view_model.DatabaseConfigService") as mock_svc:
            mock_svc.test_connection = AsyncMock(side_effect=_test_then_restore_target)
            mock_svc.get_database_info = AsyncMock(return_value=_db_info_mock())
            assert await vm.test_connection() is True

        assert vm.state.db_info is not None
        assert vm.state.db_info.params["version"] == "PostgreSQL 16.0"
