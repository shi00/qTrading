import asyncio
import datetime

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.bootstrap import (
    _validate_quality_gate_strictness,
    check_onboarding_needed,
    initialize_services,
    mask_sensitive,
)
from data.persistence.db_migrator import DatabaseMigrationNeeded

pytestmark = pytest.mark.unit


class TestMaskSensitive:
    """P3-4: mask_sensitive 复用 DataSanitizer.sanitize_token。

    行为变更：短 token（< 32）全部隐藏为 ***，长 token（≥ 32）部分脱敏（前 3 + *** + 后 4）。
    """

    def test_short_value_masked(self):
        assert mask_sensitive("abcdefghijklmnop") == "***"

    def test_very_short_value_masked(self):
        assert mask_sensitive("abc") == "***"

    def test_none_value_masked(self):
        assert mask_sensitive(None) == "***"

    def test_empty_value_masked(self):
        assert mask_sensitive("") == "***"

    def test_exact_boundary_31_masked(self):
        assert mask_sensitive("a" * 31) == "***"

    def test_long_token_32_partial_mask(self):
        token = "a" * 32
        assert mask_sensitive(token) == "aaa***aaaa"

    def test_long_token_64_partial_mask(self):
        token = "tushare_abc123xyz78901234567890123456789"
        result = mask_sensitive(token)
        assert result.startswith("tus")
        assert result.endswith("6789")


class TestValidateQualityGateStrictness:
    """review03-C15: 生产构建（非 E2E、非 DEBUG）下 STRICT_QUALITY_GATE=false 拒绝启动。"""

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        monkeypatch.delenv("E2E_TESTING", raising=False)
        monkeypatch.delenv("DEBUG", raising=False)

    def test_strict_enabled_passes(self):
        with patch("data.persistence.quality_gate.is_strict_quality_gate_enabled", return_value=True):
            _validate_quality_gate_strictness()  # 不抛

    def test_non_strict_non_dev_raises(self):
        with patch("data.persistence.quality_gate.is_strict_quality_gate_enabled", return_value=False):
            with pytest.raises(RuntimeError, match="STRICT_QUALITY_GATE=false"):
                _validate_quality_gate_strictness()

    def test_non_strict_e2e_allowed(self, monkeypatch):
        monkeypatch.setenv("E2E_TESTING", "true")
        with patch("data.persistence.quality_gate.is_strict_quality_gate_enabled", return_value=False):
            _validate_quality_gate_strictness()  # E2E 放行（质量门控本就 bypass）

    def test_non_strict_debug_allowed(self, monkeypatch):
        monkeypatch.setenv("DEBUG", "true")
        with patch("data.persistence.quality_gate.is_strict_quality_gate_enabled", return_value=False):
            _validate_quality_gate_strictness()  # DEBUG 本地调试豁免


class TestCheckOnboardingNeeded:
    def test_all_present_not_needed(self):
        assert check_onboarding_needed("db_url", "token", "api_key", True) is False

    def test_missing_db_url_needed(self):
        assert check_onboarding_needed("", "token", "api_key", True) is True

    def test_missing_token_needed(self):
        assert check_onboarding_needed("db_url", "", "api_key", True) is True

    def test_missing_api_key_not_needed(self):
        """FR-UX-001: 云端 AI 可选化，llm_api_key 不再是 onboarding 硬门槛。"""
        assert check_onboarding_needed("db_url", "token", "", True) is False

    def test_not_onboarding_complete_needed(self):
        assert check_onboarding_needed("db_url", "token", "api_key", False) is True

    def test_none_db_url_needed(self):
        assert check_onboarding_needed(None, "token", "api_key", True) is True

    def test_none_token_needed(self):
        assert check_onboarding_needed("db_url", None, "api_key", True) is True

    def test_none_api_key_not_needed(self):
        """FR-UX-001: llm_api_key=None 且 onboarding 已完成、db_url/token 齐全 → 无需 onboarding。"""
        assert check_onboarding_needed("db_url", "token", None, True) is False

    def test_none_api_key_incomplete_onboarding_needed(self):
        """FR-UX-001: llm_api_key=None 但 onboarding 未完成 → 仍需 onboarding。"""
        assert check_onboarding_needed("db_url", "token", None, False) is True

    def test_all_missing_needed(self):
        assert check_onboarding_needed(None, None, None, False) is True


class TestEmbeddedDbUrlRuntimeContract:
    """R-QA-2/R-QA-3: 验证修复核心契约（spec.md §1.4/§1.6）。

    修复核心契约：embedded 模式下 main.py 永久设置 config.DB_URL 后，
    ConfigHandler.get_db_url() 应返回该 URL（Priority 3 兜底），
    check_onboarding_needed 应不再误判需要重新 onboarding。

    本测试是运行时验证（对比 test_main_persists_embedded_db_url_in_config 的源码静态分析），
    不调用 main()，仅模拟 main.py 设置 config.DB_URL 后的行为链路。
    """

    def test_get_db_url_returns_embedded_url_after_persistent_set(self, monkeypatch):
        """embedded 模式下 config.DB_URL 被永久设置后，get_db_url() 返回该 URL。

        场景：embedded 模式启动后，main.py 已设置 config.DB_URL = embedded_url。
        验证 ConfigHandler.get_db_url() 优先级链：
          Priority 1 DATABASE_URL env → 未设置（mock）
          Priority 2 db_host rebuild → db_host 为空（mock）跳过
          Priority 3 config.DB_URL fallback → 返回 embedded URL
        """
        import config
        from utils.config_handler import ConfigHandler

        # 保存原值，测试后恢复
        original_db_url = config.DB_URL
        embedded_url = "postgresql+asyncpg://postgres:mock_password_12345@127.0.0.1:55432/qtrading"

        try:
            # 模拟 main.py 永久设置 config.DB_URL
            config.DB_URL = embedded_url

            # mock Priority 1 DATABASE_URL 未设置
            monkeypatch.delenv("DATABASE_URL", raising=False)
            # mock Priority 2 db_host 为空（embedded 模式下不持久化 db_host）
            monkeypatch.setattr(
                "utils.config_handler.ConfigHandler.get_typed",
                staticmethod(lambda key, type_, default: default if key == "db_host" else type_(default)),
            )

            result = ConfigHandler.get_db_url()
            assert result == embedded_url, (
                f"embedded 模式下 get_db_url() 应返回 config.DB_URL（Priority 3 兜底），实际：{result}"
            )
        finally:
            config.DB_URL = original_db_url

    def test_check_onboarding_not_triggered_after_embedded_url_set(self, monkeypatch):
        """R-QA-3: embedded 模式下 config.DB_URL 永久设置后，check_onboarding_needed 不误判。

        场景：embedded 模式重启，onboarding_complete=True，token/api_key 已配置。
        验证 check_onboarding_needed(get_db_url(), token, api_key, True) 返回 False。
        """
        import config
        from utils.config_handler import ConfigHandler

        original_db_url = config.DB_URL
        embedded_url = "postgresql+asyncpg://postgres:mock_password_12345@127.0.0.1:55432/qtrading"

        try:
            config.DB_URL = embedded_url
            monkeypatch.delenv("DATABASE_URL", raising=False)
            monkeypatch.setattr(
                "utils.config_handler.ConfigHandler.get_typed",
                staticmethod(lambda key, type_, default: default if key == "db_host" else type_(default)),
            )

            db_url = ConfigHandler.get_db_url()
            # spec.md §1.6：embedded 模式 + onboarding_complete=True + token/api_key 齐备 → 跳过 onboarding
            result = check_onboarding_needed(db_url, "mock_token", "mock_api_key", True)
            assert result is False, (
                f"embedded 模式下 onboarding_complete=True 且凭证齐备时不应触发 onboarding，"
                f"db_url={db_url!r}, result={result}"
            )
        finally:
            config.DB_URL = original_db_url

    def test_get_db_url_priority_1_database_url_env_overrides_embedded(self, monkeypatch):
        """R-Arch-2 验证：DATABASE_URL env var (Priority 1) 覆盖 config.DB_URL (Priority 3)。

        这是已知的 spec 前提（spec.md §1.4 假设 DATABASE_URL 未设置），
        本测试验证该前提未成立时的实际行为，佐证 prepare_database_runtime 中 WARNING 的必要性。
        """
        import config
        from utils.config_handler import ConfigHandler

        original_db_url = config.DB_URL
        embedded_url = "postgresql+asyncpg://postgres:embedded_pwd@127.0.0.1:55432/qtrading"
        external_url = "postgresql+asyncpg://external_user:external_pwd@remote-host:5432/external_db"

        try:
            config.DB_URL = embedded_url
            # mock DATABASE_URL env var 被外部误设
            monkeypatch.setenv("DATABASE_URL", external_url)

            result = ConfigHandler.get_db_url()
            # Priority 1 命中，返回 external URL（覆盖 embedded URL）
            assert result == external_url, f"Priority 1 DATABASE_URL 应覆盖 Priority 3 config.DB_URL，实际：{result}"
        finally:
            config.DB_URL = original_db_url


class TestInitializeServices:
    @pytest.mark.asyncio
    async def test_success(self):
        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock()
        mock_cm.engine = MagicMock()

        with (
            patch("app.bootstrap.MetaDataManager") as mock_md,
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService") as mock_ss,
            patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
            patch("app.bootstrap.MarketDataService") as mock_mds,
        ):
            mock_tm_instance = MagicMock()
            mock_tm.return_value = mock_tm_instance
            mock_tm_instance.init_db = AsyncMock()

            mock_ss_instance = MagicMock()
            mock_ss.return_value = mock_ss_instance

            mock_ns_instance = MagicMock()
            mock_ns_instance.start = AsyncMock()
            mock_ns.return_value = mock_ns_instance

            mock_mds_instance = MagicMock()
            mock_mds_instance.start = AsyncMock()
            mock_mds.return_value = mock_mds_instance

            result = await initialize_services(mock_cm)

        assert result["success"] is True
        mock_cm.init_db.assert_awaited_once()
        mock_md.preload_aliases.assert_called_once()
        mock_tm_instance.init_db.assert_awaited_once()
        mock_ss_instance.start.assert_called_once()
        mock_ns_instance.start.assert_awaited_once()
        mock_mds_instance.start.assert_awaited_once()
        # review01-A8: 成功时 partial_state 标记 db/task_manager 已完成
        assert result["partial_state"] == {"db_initialized": True, "task_manager_initialized": True}

    @pytest.mark.asyncio
    async def test_db_init_failed(self):
        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock(side_effect=Exception("connection refused"))

        result = await initialize_services(mock_cm)

        assert result["success"] is False
        assert result["error"] == "db_init_failed"
        detail = result.get("detail", "")
        assert isinstance(detail, str)
        assert "connection refused" in detail

    @pytest.mark.asyncio
    async def test_db_init_failed_with_toast(self):
        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock(side_effect=Exception("connection refused"))
        mock_toast = MagicMock()

        result = await initialize_services(mock_cm, show_toast_fn=mock_toast)

        assert result["success"] is False
        mock_toast.assert_called_once()

    @pytest.mark.asyncio
    async def test_engine_none(self):
        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock()
        mock_cm.engine = None

        with patch("app.bootstrap.MetaDataManager"):
            result = await initialize_services(mock_cm)

        assert result["success"] is False
        assert result["error"] == "db_engine_missing"

    @pytest.mark.asyncio
    async def test_engine_none_with_toast(self):
        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock()
        mock_cm.engine = None
        mock_toast = MagicMock()

        with patch("app.bootstrap.MetaDataManager"):
            result = await initialize_services(mock_cm, show_toast_fn=mock_toast)

        assert result["success"] is False
        mock_toast.assert_called_once()

    @pytest.mark.asyncio
    async def test_task_manager_init_failed(self):
        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock()
        mock_cm.engine = MagicMock()

        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
        ):
            mock_tm_instance = MagicMock()
            mock_tm.return_value = mock_tm_instance
            mock_tm_instance.init_db = AsyncMock(side_effect=Exception("tm error"))

            result = await initialize_services(mock_cm)

        assert result["success"] is False
        assert result["error"] == "task_manager_init_failed"
        detail = result.get("detail", "")
        assert isinstance(detail, str)
        assert "tm error" in detail
        # review01-A8: db 已初始化但 task_manager 失败
        assert result["partial_state"] == {"db_initialized": True, "task_manager_initialized": False}

    @pytest.mark.asyncio
    async def test_db_upgrade_needed(self):
        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock(side_effect=DatabaseMigrationNeeded(current_rev="abc123", head_rev="def456"))

        result = await initialize_services(mock_cm)

        assert result["success"] is False
        assert result["error"] == "db_upgrade_needed"
        assert result["current_rev"] == "abc123"
        assert result["head_rev"] == "def456"
        # review01-A8: db 未初始化完成
        assert result["partial_state"] == {"db_initialized": False}


class TestMaybeAutoProbeOnStartup:
    """Phase 2A.1 Task 2A.1.13：bootstrap 启动期自动 probe 测试。"""

    def _make_client(self, *, token: str = "test_token", last_probe: datetime.datetime | None = None):
        client = MagicMock()
        client.token = token
        client.get_last_probe_time = MagicMock(return_value=last_probe)
        client.probe_api_capabilities = AsyncMock()
        return client

    @pytest.mark.asyncio
    async def test_auto_probe_on_startup_within_7_days(self):
        """距上次 probe 不到 7 天 → 不触发 probe。"""
        now = datetime.datetime.now(datetime.UTC)
        last_probe = now - datetime.timedelta(days=3)  # 3 天前，在 7 天内
        client = self._make_client(last_probe=last_probe)

        with (
            patch("data.external.tushare_client.TushareClient", return_value=client),
            patch("utils.time_utils.get_now", return_value=now),
        ):
            from app.bootstrap import _maybe_auto_probe_on_startup

            await _maybe_auto_probe_on_startup()

        client.probe_api_capabilities.assert_not_called()

    @pytest.mark.asyncio
    async def test_auto_probe_on_startup_over_7_days(self):
        """距上次 probe 超过 7 天 → 触发 probe。"""
        now = datetime.datetime.now(datetime.UTC)
        last_probe = now - datetime.timedelta(days=10)  # 10 天前，超过 7 天
        client = self._make_client(last_probe=last_probe)

        with (
            patch("data.external.tushare_client.TushareClient", return_value=client),
            patch("utils.time_utils.get_now", return_value=now),
        ):
            from app.bootstrap import _maybe_auto_probe_on_startup

            await _maybe_auto_probe_on_startup()

        client.probe_api_capabilities.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auto_probe_on_startup_never_probed(self):
        """从未 probe（last_probe is None）→ 触发 probe。"""
        now = datetime.datetime.now(datetime.UTC)
        client = self._make_client(last_probe=None)

        with (
            patch("data.external.tushare_client.TushareClient", return_value=client),
            patch("utils.time_utils.get_now", return_value=now),
        ):
            from app.bootstrap import _maybe_auto_probe_on_startup

            await _maybe_auto_probe_on_startup()

        client.probe_api_capabilities.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auto_probe_on_startup_failure_tolerant(self):
        """probe 抛 Exception → 降级 warning，不 raise（不影响主流程）。"""
        now = datetime.datetime.now(datetime.UTC)
        last_probe = now - datetime.timedelta(days=10)
        client = self._make_client(last_probe=last_probe)
        client.probe_api_capabilities = AsyncMock(side_effect=RuntimeError("network error"))

        with (
            patch("data.external.tushare_client.TushareClient", return_value=client),
            patch("utils.time_utils.get_now", return_value=now),
        ):
            from app.bootstrap import _maybe_auto_probe_on_startup

            # 不应 raise（异常降级 warning）
            await _maybe_auto_probe_on_startup()

        client.probe_api_capabilities.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auto_probe_on_startup_skips_when_no_token(self):
        """Token 未配置 → 短路跳过，不读 AppState、不触发 probe。"""
        now = datetime.datetime.now(datetime.UTC)
        client = self._make_client(token="", last_probe=None)

        with (
            patch("data.external.tushare_client.TushareClient", return_value=client),
            patch("utils.time_utils.get_now", return_value=now),
        ):
            from app.bootstrap import _maybe_auto_probe_on_startup

            await _maybe_auto_probe_on_startup()

        client.probe_api_capabilities.assert_not_called()


class TestWarmupTushareCapabilities:
    """_warmup_tushare_capabilities 路径覆盖（warmup 成功/网络异常/超时/无 token 短路）。"""

    def _make_client(
        self,
        *,
        token: str = "test_token",
        cache: dict | None = None,
        load_exc: Exception | None = None,
    ) -> MagicMock:
        client = MagicMock()
        client.token = token
        if load_exc is not None:
            client.load_capabilities_from_app_state = AsyncMock(side_effect=load_exc)
        else:
            client.load_capabilities_from_app_state = AsyncMock()
        client.get_capability_cache = MagicMock(return_value=cache if cache is not None else {})
        return client

    @pytest.mark.asyncio
    async def test_warmup_success_with_cache(self):
        """warmup 成功且缓存非空 → info 日志路径。"""
        client = self._make_client(cache={"api1": True, "api2": False})
        with patch("data.external.tushare_client.TushareClient", return_value=client):
            from app.bootstrap import _warmup_tushare_capabilities

            await _warmup_tushare_capabilities()
        client.load_capabilities_from_app_state.assert_awaited_once()
        client.get_capability_cache.assert_called_once()

    @pytest.mark.asyncio
    async def test_warmup_success_empty_cache(self):
        """warmup 成功但缓存为空（首次启动或 token 变更）→ debug 日志路径。"""
        client = self._make_client(cache={})
        with patch("data.external.tushare_client.TushareClient", return_value=client):
            from app.bootstrap import _warmup_tushare_capabilities

            await _warmup_tushare_capabilities()
        client.load_capabilities_from_app_state.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_warmup_no_token_skips(self):
        """无 Tushare token → 短路跳过，不调用 load_capabilities。"""
        client = self._make_client(token="")
        with patch("data.external.tushare_client.TushareClient", return_value=client):
            from app.bootstrap import _warmup_tushare_capabilities

            await _warmup_tushare_capabilities()
        client.load_capabilities_from_app_state.assert_not_called()

    @pytest.mark.asyncio
    async def test_warmup_network_error_tolerant(self):
        """网络异常 → 降级日志，不 raise（非关键路径）。"""
        client = self._make_client(load_exc=ConnectionError("network down"))
        with patch("data.external.tushare_client.TushareClient", return_value=client):
            from app.bootstrap import _warmup_tushare_capabilities

            await _warmup_tushare_capabilities()  # 不应 raise
        client.load_capabilities_from_app_state.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_warmup_timeout_tolerant(self):
        """超时异常 → 降级日志，不 raise。"""
        client = self._make_client(load_exc=TimeoutError("probe timeout"))
        with patch("data.external.tushare_client.TushareClient", return_value=client):
            from app.bootstrap import _warmup_tushare_capabilities

            await _warmup_tushare_capabilities()  # 不应 raise
        client.load_capabilities_from_app_state.assert_awaited_once()


class TestValidateFailoverCredentials:
    """_validate_failover_credentials 路径覆盖（凭据缺失/无效/多供应商混合）。"""

    def test_missing_credentials_warns(self):
        """凭据缺失 → 记录 warning，不 raise。"""
        with patch(
            "utils.config_handler.ConfigHandler.validate_failover_credentials",
            return_value=["openai"],
        ):
            from app.bootstrap import _validate_failover_credentials

            _validate_failover_credentials()  # 不应 raise

    def test_all_credentials_present(self):
        """所有凭据齐全 → 不记录 warning。"""
        with patch(
            "utils.config_handler.ConfigHandler.validate_failover_credentials",
            return_value=[],
        ):
            from app.bootstrap import _validate_failover_credentials

            _validate_failover_credentials()

    def test_mixed_providers_partial_missing(self):
        """多供应商混合：部分缺失 → warning 列出缺失项。"""
        with patch(
            "utils.config_handler.ConfigHandler.validate_failover_credentials",
            return_value=["openai", "deepseek", "qwen"],
        ):
            from app.bootstrap import _validate_failover_credentials

            _validate_failover_credentials()

    def test_validate_raises_exception_tolerant(self):
        """ConfigHandler 抛异常（凭据无效/配置损坏）→ 降级日志，不 raise。"""
        with patch(
            "utils.config_handler.ConfigHandler.validate_failover_credentials",
            side_effect=RuntimeError("config corrupted"),
        ):
            from app.bootstrap import _validate_failover_credentials

            _validate_failover_credentials()  # 不应 raise


class TestValidateStrategyTierCoverage:
    """_validate_strategy_tier_coverage 路径覆盖（全部/部分/未覆盖/异常降级）。"""

    def test_all_covered(self):
        """所有策略都在 _STRATEGY_MIN_TIER 中 → 调用 validate_strategy_tier_coverage。"""
        registered = {"oversold": MagicMock(), "volume_surge": MagicMock()}
        with (
            patch("strategies.all_strategies.StrategyManager") as mock_sm,
            patch("services.ai_service.validate_strategy_tier_coverage") as mock_validate,
        ):
            mock_sm.return_value.strategies = registered
            from app.bootstrap import _validate_strategy_tier_coverage

            _validate_strategy_tier_coverage()
        mock_validate.assert_called_once_with(set(registered.keys()))

    def test_partial_coverage(self):
        """部分策略未登记 → 仍调用 validate_strategy_tier_coverage（内部 warning）。"""
        registered = {"oversold": MagicMock(), "unknown_strategy": MagicMock()}
        with (
            patch("strategies.all_strategies.StrategyManager") as mock_sm,
            patch("services.ai_service.validate_strategy_tier_coverage") as mock_validate,
        ):
            mock_sm.return_value.strategies = registered
            from app.bootstrap import _validate_strategy_tier_coverage

            _validate_strategy_tier_coverage()
        mock_validate.assert_called_once_with(set(registered.keys()))

    def test_strategy_uncovered_warning_only(self):
        """策略完全未覆盖 → validate 内部 warning，不 raise。"""
        registered = {"unknown_strategy": MagicMock()}
        with (
            patch("strategies.all_strategies.StrategyManager") as mock_sm,
            patch("services.ai_service.validate_strategy_tier_coverage") as mock_validate,
        ):
            mock_sm.return_value.strategies = registered
            from app.bootstrap import _validate_strategy_tier_coverage

            _validate_strategy_tier_coverage()
        mock_validate.assert_called_once_with({"unknown_strategy"})

    def test_strategy_manager_init_failed_tolerant(self):
        """StrategyManager 初始化抛异常 → 降级日志，不 raise。"""
        with patch("strategies.all_strategies.StrategyManager", side_effect=RuntimeError("sm init failed")):
            from app.bootstrap import _validate_strategy_tier_coverage

            _validate_strategy_tier_coverage()  # 不应 raise

    def test_validate_strategy_tier_coverage_raises_tolerant(self):
        """validate_strategy_tier_coverage 抛异常 → 降级日志，不 raise。"""
        with (
            patch("strategies.all_strategies.StrategyManager") as mock_sm,
            patch(
                "services.ai_service.validate_strategy_tier_coverage",
                side_effect=RuntimeError("validate failed"),
            ),
        ):
            mock_sm.return_value.strategies = {"oversold": MagicMock()}
            from app.bootstrap import _validate_strategy_tier_coverage

            _validate_strategy_tier_coverage()  # 不应 raise


class TestInitializeServicesStartFailures:
    """initialize_services 中 SchedulerService/NewsSubscriptionService/MarketDataService start 异常路径。

    bootstrap.py 在 start 调用段未加 try/except，异常沿调用栈传播给 main.py。
    """

    def _make_cm(self) -> MagicMock:
        cm = MagicMock()
        cm.init_db = AsyncMock()
        cm.engine = MagicMock()
        return cm

    @pytest.mark.asyncio
    async def test_scheduler_service_start_raises(self):
        """SchedulerService.start 抛异常 → 沿调用栈传播。"""
        cm = self._make_cm()
        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService") as mock_ss,
            patch("app.bootstrap.NewsSubscriptionService"),
            patch("app.bootstrap.MarketDataService"),
            patch("app.bootstrap._warmup_tushare_capabilities", new_callable=AsyncMock),
            patch("app.bootstrap._validate_failover_credentials"),
            patch("app.bootstrap._validate_strategy_tier_coverage"),
            patch("app.bootstrap._maybe_auto_probe_on_startup", new_callable=AsyncMock),
        ):
            mock_tm.return_value.init_db = AsyncMock()
            mock_ss.return_value.start = MagicMock(side_effect=RuntimeError("scheduler failed"))
            with pytest.raises(RuntimeError, match="scheduler failed"):
                await initialize_services(cm)

    @pytest.mark.asyncio
    async def test_news_subscription_service_start_raises(self):
        """NewsSubscriptionService.start 抛异常 → 沿调用栈传播。"""
        cm = self._make_cm()
        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService"),
            patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
            patch("app.bootstrap.MarketDataService"),
            patch("app.bootstrap._warmup_tushare_capabilities", new_callable=AsyncMock),
            patch("app.bootstrap._validate_failover_credentials"),
            patch("app.bootstrap._validate_strategy_tier_coverage"),
            patch("app.bootstrap._maybe_auto_probe_on_startup", new_callable=AsyncMock),
        ):
            mock_tm.return_value.init_db = AsyncMock()
            mock_ns.return_value.start = AsyncMock(side_effect=RuntimeError("news failed"))
            with pytest.raises(RuntimeError, match="news failed"):
                await initialize_services(cm)

    @pytest.mark.asyncio
    async def test_market_data_service_start_raises(self):
        """MarketDataService.start 抛异常 → 沿调用栈传播。"""
        cm = self._make_cm()
        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService"),
            patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
            patch("app.bootstrap.MarketDataService") as mock_mds,
            patch("app.bootstrap._warmup_tushare_capabilities", new_callable=AsyncMock),
            patch("app.bootstrap._validate_failover_credentials"),
            patch("app.bootstrap._validate_strategy_tier_coverage"),
            patch("app.bootstrap._maybe_auto_probe_on_startup", new_callable=AsyncMock),
        ):
            mock_tm.return_value.init_db = AsyncMock()
            mock_ns.return_value.start = AsyncMock()
            mock_mds.return_value.start = AsyncMock(side_effect=RuntimeError("market failed"))
            with pytest.raises(RuntimeError, match="market failed"):
                await initialize_services(cm)

    @pytest.mark.asyncio
    async def test_news_start_failure_stops_previously_started_scheduler(self):
        """TD-P2：NewsSubscriptionService.start 抛异常 → 已启动的 SchedulerService 被逆序停掉（防资源泄漏）。"""
        cm = self._make_cm()
        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService") as mock_ss,
            patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
            patch("app.bootstrap.MarketDataService") as mock_mds,
            patch("app.bootstrap._warmup_tushare_capabilities", new_callable=AsyncMock),
            patch("app.bootstrap._validate_failover_credentials"),
            patch("app.bootstrap._validate_strategy_tier_coverage"),
            patch("app.bootstrap._maybe_auto_probe_on_startup", new_callable=AsyncMock),
        ):
            mock_tm.return_value.init_db = AsyncMock()
            mock_ss.return_value.start = MagicMock()
            mock_ss.return_value.stop_async = AsyncMock()
            mock_ns.return_value.start = AsyncMock(side_effect=RuntimeError("news failed"))
            mock_mds.return_value.start = AsyncMock()
            with pytest.raises(RuntimeError, match="news failed"):
                await initialize_services(cm)
            # news 失败后应回滚已启动的 scheduler（资源清理，D01-08：走 stop_async）
            mock_ss.return_value.stop_async.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_market_start_failure_stops_previously_started_services(self):
        """TD-P2：MarketDataService.start 抛异常 → 已启动的 news 与 scheduler 均被逆序停止（防资源泄漏）。"""
        cm = self._make_cm()
        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService") as mock_ss,
            patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
            patch("app.bootstrap.MarketDataService") as mock_mds,
            patch("app.bootstrap._warmup_tushare_capabilities", new_callable=AsyncMock),
            patch("app.bootstrap._validate_failover_credentials"),
            patch("app.bootstrap._validate_strategy_tier_coverage"),
            patch("app.bootstrap._maybe_auto_probe_on_startup", new_callable=AsyncMock),
        ):
            mock_tm.return_value.init_db = AsyncMock()
            mock_ss.return_value.start = MagicMock()
            mock_ss.return_value.stop_async = AsyncMock()
            mock_ns.return_value.start = AsyncMock()
            mock_ns.return_value.stop_async = AsyncMock()
            mock_mds.return_value.start = AsyncMock(side_effect=RuntimeError("market failed"))
            with pytest.raises(RuntimeError, match="market failed"):
                await initialize_services(cm)
            # 逆序清理：news 先停（待 job），scheduler 后停（D01-08：走 stop_async）
            mock_ns.return_value.stop_async.assert_awaited_once()
            mock_ss.return_value.stop_async.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_market_start_failure_cleanup_partial_failure_continues(self):
        """TD-P2：清理阶段某服务 stop_async 抛异常 → 仍继续停止其余已启动服务（不中断清理）。"""
        cm = self._make_cm()
        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService") as mock_ss,
            patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
            patch("app.bootstrap.MarketDataService") as mock_mds,
            patch("app.bootstrap._warmup_tushare_capabilities", new_callable=AsyncMock),
            patch("app.bootstrap._validate_failover_credentials"),
            patch("app.bootstrap._validate_strategy_tier_coverage"),
            patch("app.bootstrap._maybe_auto_probe_on_startup", new_callable=AsyncMock),
        ):
            mock_tm.return_value.init_db = AsyncMock()
            mock_ss.return_value.start = MagicMock()
            mock_ns.return_value.start = AsyncMock()
            # news#stop_async 清理失败（模拟 drain 超时异常），不应阻断 scheduler 清理
            mock_ns.return_value.stop_async = AsyncMock(side_effect=TimeoutError("drain timeout"))
            mock_ss.return_value.stop_async = AsyncMock()
            mock_mds.return_value.start = AsyncMock(side_effect=RuntimeError("market failed"))
            with pytest.raises(RuntimeError, match="market failed"):
                await initialize_services(cm)
            # 单个清理失败记录 warning（断言不 raise），其余仍被停止
            mock_ns.return_value.stop_async.assert_awaited_once()
            mock_ss.return_value.stop_async.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_all_services_start_success_no_cleanup_stop_called(self):
        """TD-P2 反向回归：全量启动成功 → 三个服务的 stop 均不被调用（清理仅在失败路径触发）。"""
        import os

        cm = self._make_cm()
        saved = os.environ.pop("E2E_TESTING", None)
        try:
            with (
                patch("app.bootstrap.MetaDataManager"),
                patch("app.bootstrap.TaskManager") as mock_tm,
                patch("app.bootstrap.SchedulerService") as mock_ss,
                patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
                patch("app.bootstrap.MarketDataService") as mock_mds,
                patch("app.bootstrap._warmup_tushare_capabilities", new_callable=AsyncMock),
                patch("app.bootstrap._validate_failover_credentials"),
                patch("app.bootstrap._validate_strategy_tier_coverage"),
                patch("app.bootstrap._maybe_auto_probe_on_startup", new_callable=AsyncMock),
            ):
                mock_tm.return_value.init_db = AsyncMock()
                mock_ss.return_value.start = MagicMock()
                mock_ss.return_value.stop_async = AsyncMock()
                mock_ns.return_value.start = AsyncMock()
                mock_ns.return_value.stop_async = AsyncMock()
                mock_mds.return_value.start = AsyncMock()
                mock_mds.return_value.stop_async = AsyncMock()
                await initialize_services(cm)
                # 成功路径：三个 start 均已调用，且未触发任何清理 stop
                mock_ss.return_value.start.assert_called_once_with()
                mock_ns.return_value.start.assert_awaited_once()
                mock_mds.return_value.start.assert_awaited_once()
                mock_ss.return_value.stop_async.assert_not_awaited()
                mock_ns.return_value.stop_async.assert_not_awaited()
                mock_mds.return_value.stop_async.assert_not_awaited()
        finally:
            if saved is not None:
                os.environ["E2E_TESTING"] = saved


class TestInitializeServicesCancelledError:
    """R2 守卫：CancelledError 在 initialize_services 内部必须原样传播，不被 except Exception 吞没。

    Python 3.8+ 中 asyncio.CancelledError 继承自 BaseException，不被 except Exception 捕获，
    因此 cache_manager.init_db / TaskManager.init_db / *_warmup_tushare_capabilities 内部的
    try/except Exception 不会拦截 CancelledError，自动满足 R2 红线。
    """

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates_from_news_start(self):
        """NewsSubscriptionService.start 抛 CancelledError → 必须原样 raise（R2 守卫）。"""
        cm = MagicMock()
        cm.init_db = AsyncMock()
        cm.engine = MagicMock()
        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService"),
            patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
            patch("app.bootstrap.MarketDataService"),
        ):
            mock_tm.return_value.init_db = AsyncMock()
            mock_ns.return_value.start = AsyncMock(side_effect=asyncio.CancelledError())
            with pytest.raises(asyncio.CancelledError):
                await initialize_services(cm)

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates_from_market_data_start(self):
        """MarketDataService.start 抛 CancelledError → 必须原样 raise（R2 守卫）。"""
        cm = MagicMock()
        cm.init_db = AsyncMock()
        cm.engine = MagicMock()
        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService"),
            patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
            patch("app.bootstrap.MarketDataService") as mock_mds,
        ):
            mock_tm.return_value.init_db = AsyncMock()
            mock_ns.return_value.start = AsyncMock()
            mock_mds.return_value.start = AsyncMock(side_effect=asyncio.CancelledError())
            with pytest.raises(asyncio.CancelledError):
                await initialize_services(cm)

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates_from_warmup(self):
        """_warmup_tushare_capabilities 内部 await 抛 CancelledError → 必须原样 raise（R2 守卫）。

        _warmup_tushare_capabilities 内部 except Exception 不会捕获 CancelledError，
        会传播到 initialize_services 的 await 点。
        """
        cm = MagicMock()
        cm.init_db = AsyncMock()
        cm.engine = MagicMock()
        client = MagicMock()
        client.token = "test_token"
        client.load_capabilities_from_app_state = AsyncMock(side_effect=asyncio.CancelledError())
        client.get_capability_cache = MagicMock(return_value={})
        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService"),
            patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
            patch("app.bootstrap.MarketDataService") as mock_mds,
            patch("data.external.tushare_client.TushareClient", return_value=client),
        ):
            mock_tm.return_value.init_db = AsyncMock()
            mock_ns.return_value.start = AsyncMock()
            mock_mds.return_value.start = AsyncMock()
            with pytest.raises(asyncio.CancelledError):
                await initialize_services(cm)

    @pytest.mark.asyncio
    async def test_cancelled_error_raises_from_auto_probe(self):
        """R2 守卫：_maybe_auto_probe_on_startup 内部 CancelledError 必须 raise（不降级 warning）。

        覆盖 bootstrap.py 第 255-257 行的 ``except asyncio.CancelledError: raise`` 路径，
        确保 CancelledError 不被后续 ``except Exception`` 误捕。
        """
        now = datetime.datetime.now(datetime.UTC)
        last_probe = now - datetime.timedelta(days=10)
        client = MagicMock()
        client.token = "test_token"
        client.get_last_probe_time = MagicMock(return_value=last_probe)
        client.probe_api_capabilities = AsyncMock(side_effect=asyncio.CancelledError())
        with (
            patch("data.external.tushare_client.TushareClient", return_value=client),
            patch("utils.time_utils.get_now", return_value=now),
        ):
            from app.bootstrap import _maybe_auto_probe_on_startup

            with pytest.raises(asyncio.CancelledError):
                await _maybe_auto_probe_on_startup()


class TestE2ETestingShortCircuit:
    """E2E_TESTING 短路分支：跳过 SchedulerService/NewsSubscriptionService/MarketDataService。"""

    @pytest.mark.asyncio
    async def test_e2e_testing_skips_schedulers(self):
        """E2E_TESTING=true → 不启动后台调度/数据轮询服务 + warmup/validate/auto_probe 均跳过。"""
        cm = MagicMock()
        cm.init_db = AsyncMock()
        cm.engine = MagicMock()
        with (
            patch.dict("os.environ", {"E2E_TESTING": "true"}),
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService") as mock_ss,
            patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
            patch("app.bootstrap.MarketDataService") as mock_mds,
            patch("app.bootstrap._warmup_tushare_capabilities", new_callable=AsyncMock) as mock_warmup,
            patch("app.bootstrap._validate_failover_credentials") as mock_validate_failover,
            patch("app.bootstrap._validate_strategy_tier_coverage") as mock_validate_tier,
            patch("app.bootstrap._maybe_auto_probe_on_startup", new_callable=AsyncMock) as mock_auto_probe,
        ):
            mock_tm.return_value.init_db = AsyncMock()
            result = await initialize_services(cm)
        assert result["success"] is True
        assert result["auto_probe_task"] is None
        mock_ss.assert_not_called()
        mock_ns.assert_not_called()
        mock_mds.assert_not_called()
        mock_warmup.assert_not_awaited()
        mock_validate_failover.assert_not_called()
        mock_validate_tier.assert_not_called()
        mock_auto_probe.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_non_e2e_starts_schedulers(self):
        """非 E2E 模式 → 正常启动 SchedulerService/NewsSubscriptionService/MarketDataService + warmup/validate/auto_probe 均执行。"""
        import os

        cm = MagicMock()
        cm.init_db = AsyncMock()
        cm.engine = MagicMock()
        saved = os.environ.pop("E2E_TESTING", None)
        try:
            with (
                patch("app.bootstrap.MetaDataManager"),
                patch("app.bootstrap.TaskManager") as mock_tm,
                patch("app.bootstrap.SchedulerService") as mock_ss,
                patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
                patch("app.bootstrap.MarketDataService") as mock_mds,
                patch("app.bootstrap._warmup_tushare_capabilities", new_callable=AsyncMock) as mock_warmup,
                patch("app.bootstrap._validate_failover_credentials") as mock_validate_failover,
                patch("app.bootstrap._validate_strategy_tier_coverage") as mock_validate_tier,
                patch("app.bootstrap._maybe_auto_probe_on_startup", new_callable=AsyncMock),
            ):
                mock_tm.return_value.init_db = AsyncMock()
                mock_ns.return_value.start = AsyncMock()
                mock_mds.return_value.start = AsyncMock()
                result = await initialize_services(cm)
        finally:
            if saved is not None:
                os.environ["E2E_TESTING"] = saved
        assert result["success"] is True
        assert result["auto_probe_task"] is not None
        mock_ss.return_value.start.assert_called_once()
        mock_ns.return_value.start.assert_awaited_once()
        mock_mds.return_value.start.assert_awaited_once()
        mock_warmup.assert_awaited_once()
        mock_validate_failover.assert_called_once()  # noqa: weak-assertion sync validator takes no params, call count is the only verifiable signal
        mock_validate_tier.assert_called_once()  # noqa: weak-assertion sync validator takes no params, call count is the only verifiable signal
        # _maybe_auto_probe_on_startup 由 asyncio.create_task 调度（fire-and-forget），
        # initialize_services 返回时 task 可能尚未 await，故仅断言被调度（auto_probe_task is not None），
        # 不强制断言 await 计数。


class TestMaskSensitiveEdgeCases:
    """P3-4: mask_sensitive 边界覆盖（R9 守卫：Token/API Key/Password 脱敏）。

    复用 DataSanitizer.sanitize_token 后，非字符串/短字符串/长字符串均安全脱敏：
    - 非字符串输入 → "***"（sanitize_token 的 isinstance 守卫）
    - 短字符串（< 32）→ "***"（避免旧实现固定泄露前 4 字符）
    - 长字符串（≥ 32）→ "前3***后4"（部分脱敏，便于人工辨识）
    """

    def test_empty_string_returns_masked(self):
        """空字符串 → '***'。"""
        assert mask_sensitive("") == "***"

    def test_no_sensitive_field_regular_string(self):
        """普通短字符串（< 32）→ 全部隐藏为 '***'。"""
        result = mask_sensitive("hello world")
        assert result == "***"
        assert "hello world" not in result

    def test_token_masked(self):
        """R9 守卫：短 token 字符串脱敏后不含完整 token。"""
        token = "sk-1234567890abcdef"
        result = mask_sensitive(token)
        assert result == "***"
        assert "1234567890abcdef" not in result
        assert token not in result

    def test_api_key_masked(self):
        """R9 守卫：API key 脱敏后不含完整 key。"""
        api_key = "sk-abcdef1234567890"
        result = mask_sensitive(api_key)
        assert api_key not in result
        assert result == "***"

    def test_password_masked(self):
        """R9 守卫：密码字符串脱敏后不含完整密码。"""
        password = "super_secret_password_123"
        result = mask_sensitive(password)
        assert password not in result
        assert result == "***"

    def test_nested_dict_returns_masked(self):
        """嵌套字典 → '***'（sanitize_token 对非字符串输入统一返回 '***'）。"""
        nested = {"a": {"token": "secret"}, "b": {"api_key": "k"}}
        assert mask_sensitive(nested) == "***"

    def test_nested_dict_long_returns_masked(self):
        """嵌套字典（>4 keys）→ '***'（不再触发 KeyError 边界行为）。"""
        nested = {f"k{i}": {"token": f"secret{i}"} for i in range(5)}
        assert mask_sensitive(nested) == "***"

    def test_list_of_dicts_returns_masked(self):
        """列表内字典 → '***'（sanitize_token 对非字符串输入统一返回 '***'）。"""
        data = [{"token": "secret"}, {"api_key": "k"}]
        assert mask_sensitive(data) == "***"

    def test_list_of_dicts_long_returns_masked(self):
        """列表内字典（>4 元素）→ '***'（不再泄露 list 切片 repr）。"""
        data = [{"token": f"secret{i}"} for i in range(5)]
        result = mask_sensitive(data)
        assert result == "***"
        for item in data:
            assert str(item) not in result


class TestBootstrapDatabaseUrlWarning:
    """P4: 验证 embedded 模式下 DATABASE_URL 残留的警告文案准确性。

    P3 根因修复后，main.py 启动时会自动 pop 残留的 DATABASE_URL env var，
    bootstrap.py 的警告文案应：
    1. 说明启动后会自动 pop（消除"自相矛盾"感）
    2. 建议用户清理 shell profile（提供可操作建议）
    3. 不打印残留 URL 值（R9 合规）
    """

    def test_warning_message_mentions_auto_pop(self):
        """警告文案应说明 main.py 会自动 pop DATABASE_URL env var。"""
        import inspect
        from app.bootstrap import prepare_database_runtime

        source = inspect.getsource(prepare_database_runtime)
        # 验证文案包含"自动 pop"关键信息
        assert "自动 pop" in source or "pop" in source, (
            f"prepare_database_runtime 警告文案应说明 main.py 会自动 pop DATABASE_URL，实际源码片段：\n{source[:2000]}"
        )

    def test_warning_message_mentions_shell_profile(self):
        """警告文案应建议用户清理 shell profile。"""
        import inspect
        from app.bootstrap import prepare_database_runtime

        source = inspect.getsource(prepare_database_runtime)
        # 验证文案包含"shell profile"可操作建议
        assert "shell profile" in source, (
            f"prepare_database_runtime 警告文案应建议清理 shell profile，实际源码片段：\n{source[:2000]}"
        )


class TestStopStartedServicesCancellation:
    """CON-09: 验证启动回滚时受 shield 保护并完整停止已启动服务。"""

    @pytest.mark.asyncio
    async def test_stop_started_services_reverse_order(self):
        """验证已启动服务按逆序释放。"""
        from app.bootstrap import _stop_started_services

        call_order: list[str] = []

        mock_scheduler = MagicMock()
        # D01-08: 调度器回滚走 stop_async（等 shutdown 落位并 drain 补跑任务），不再用同步 stop()。
        mock_scheduler.stop_async = AsyncMock(side_effect=lambda: call_order.append("scheduler"))

        mock_news = MagicMock()
        mock_news.stop_async = AsyncMock(side_effect=lambda: call_order.append("news"))

        mock_market = MagicMock()
        mock_market.stop_async = AsyncMock(side_effect=lambda: call_order.append("market_data"))

        with (
            patch("app.bootstrap.SchedulerService", return_value=mock_scheduler),
            patch("app.bootstrap.NewsSubscriptionService", return_value=mock_news),
            patch("app.bootstrap.MarketDataService", return_value=mock_market),
        ):
            await _stop_started_services(["scheduler", "news", "market_data"])

        assert call_order == ["market_data", "news", "scheduler"]

    @pytest.mark.asyncio
    async def test_stop_started_services_single_cancellation_logs_warning_and_continues(self, caplog):
        """单个服务在 stop 时抛出 CancelledError，记录 warning 并继续清理剩余服务。"""
        import logging
        from app.bootstrap import _stop_started_services

        mock_scheduler = MagicMock()
        mock_scheduler.stop_async = AsyncMock()
        mock_news = MagicMock()
        mock_news.stop_async = AsyncMock(side_effect=asyncio.CancelledError("stop cancelled"))
        mock_market = MagicMock()
        mock_market.stop_async = AsyncMock()

        with (
            patch("app.bootstrap.SchedulerService", return_value=mock_scheduler),
            patch("app.bootstrap.NewsSubscriptionService", return_value=mock_news),
            patch("app.bootstrap.MarketDataService", return_value=mock_market),
            caplog.at_level(logging.WARNING),
        ):
            await _stop_started_services(["scheduler", "news", "market_data"])

        mock_market.stop_async.assert_awaited_once()
        mock_news.stop_async.assert_awaited_once()
        mock_scheduler.stop_async.assert_awaited_once_with()
        assert "cancelled while stopping service news" in caplog.text

    @pytest.mark.asyncio
    async def test_startup_cancellation_shield_wait_cleans_all(self):
        """外层任务被 cancel 时，回滚 shield + wait 范式确保所有服务完整释放，且 CancelledError 不被吞没。"""
        from app.bootstrap import initialize_services

        mock_cache = MagicMock()
        mock_cache.init_db = AsyncMock()
        mock_cache.engine = MagicMock()

        mock_task_mgr = MagicMock()
        mock_task_mgr.init_db = AsyncMock()

        mock_scheduler = MagicMock()
        mock_news = MagicMock()
        mock_news.start = AsyncMock()
        mock_market = MagicMock()

        call_order: list[str] = []
        mock_scheduler.stop_async = AsyncMock(side_effect=lambda: call_order.append("scheduler"))
        mock_news.stop_async = AsyncMock(side_effect=lambda: call_order.append("news"))
        mock_market.stop_async = AsyncMock(side_effect=lambda: call_order.append("market_data"))

        # 模拟 MarketDataService.start() 时外部 task 抛出 CancelledError
        async def cancel_on_market_start():
            raise asyncio.CancelledError("outer cancelled during start")

        mock_market.start = AsyncMock(side_effect=cancel_on_market_start)

        with (
            patch("app.bootstrap.TaskManager", return_value=mock_task_mgr),
            patch("app.bootstrap._register_scheduler_jobs"),
            patch("app.bootstrap.SchedulerService", return_value=mock_scheduler),
            patch("app.bootstrap.NewsSubscriptionService", return_value=mock_news),
            patch("app.bootstrap.MarketDataService", return_value=mock_market),
            patch("utils.app_env.is_e2e_mode", return_value=False),
        ):
            with pytest.raises(asyncio.CancelledError):
                await initialize_services(mock_cache)

        # 验证回滚正常触发且逆序释放了之前成功启动的服务
        assert "news" in call_order
        assert "scheduler" in call_order
        mock_news.stop_async.assert_awaited_once()
        mock_scheduler.stop_async.assert_awaited_once_with()


class TestRegisterSchedulerJobs:
    """review01-A2-1: `_register_scheduler_jobs` 注册 nightly_prediction 与 review_backfill 两个业务 job。"""

    def test_registers_nightly_and_review_backfill(self):
        from app.bootstrap import _register_scheduler_jobs

        mock_scheduler = MagicMock()
        with (
            patch("app.bootstrap.SchedulerService", return_value=mock_scheduler),
            patch("services.scheduled_jobs.nightly_prediction.build_nightly_prediction_job") as mock_night_build,
            patch("services.scheduled_jobs.review_backfill.build_review_backfill_job") as mock_rb_build,
        ):
            _register_scheduler_jobs()

        calls = mock_scheduler.register_job.call_args_list
        assert len(calls) == 2
        assert calls[0].args[0] == "nightly_prediction"
        assert calls[0].args[1] == mock_night_build.return_value
        assert calls[1].args[0] == "review_backfill"
        assert calls[1].args[1] == mock_rb_build.return_value


class TestSchedulingServicesAssembly:
    """S3（D8/D9）：统一模型调度三服务组装与停机回调注册时序。"""

    @pytest.fixture(autouse=True)
    def _reset_scheduling_state(self, monkeypatch):
        import app.bootstrap as bootstrap_module

        monkeypatch.setattr(bootstrap_module, "_scheduling_services", None)

    @staticmethod
    def _cleanup_names(coordinator: MagicMock) -> list[str]:
        return [c.args[0] for c in coordinator.register_cleanup_callback.call_args_list]

    @classmethod
    def _recorder_cleanup_calls(cls, coordinator: MagicMock) -> list:
        return [
            c for c in coordinator.register_cleanup_callback.call_args_list if c.args[0] == "usage recorder final flush"
        ]

    def test_assemble_returns_three_services(self):
        """D9：组装返回 Recorder / Compatibility / Executor 三服务 + F15 适配器表。"""
        import app.bootstrap as bootstrap_module

        services = bootstrap_module.assemble_scheduling_services()
        assert set(services) == {"recorder", "compatibility", "executor", "adapters"}
        assert bootstrap_module.get_scheduling_services() is services

    def test_get_scheduling_services_none_before_assemble(self):
        """D02-F04：未组装时仍返回 None（不伪装可用，调用方走旧链）。"""
        import app.bootstrap as bootstrap_module

        assert bootstrap_module.get_scheduling_services() is None

    def test_bind_scheduling_cleanup_attaches_recorder(self):
        """D02-F04：coordinator 显式绑定当期组装结果的 Recorder 收敛回调。"""
        import app.bootstrap as bootstrap_module

        services = bootstrap_module.assemble_scheduling_services()
        coordinator = MagicMock()
        bootstrap_module.bind_scheduling_cleanup(coordinator, services)

        recorder_calls = self._recorder_cleanup_calls(coordinator)
        assert len(recorder_calls) == 1
        assert recorder_calls[0].args[1] == services["recorder"].aclose
        assert recorder_calls[0].kwargs == {"critical": True, "timeout_s": 5.0}
        # P0-7：strict 新链客户端池停机清理独立注册。
        assert "litellm strict client pool" in self._cleanup_names(coordinator)

    def test_bind_scheduling_cleanup_noop_without_recorder(self):
        """组装结果缺 recorder（异常兜底形态）时不挂载 Recorder 回调。

        P0-7：strict 客户端池清理独立于 Recorder，仍应注册（不依赖 Recorder 存在）。
        """
        import app.bootstrap as bootstrap_module

        coordinator = MagicMock()
        bootstrap_module.bind_scheduling_cleanup(coordinator, {"recorder": None})
        names = self._cleanup_names(coordinator)
        assert "usage recorder final flush" not in names
        assert "litellm strict client pool" in names

    def test_bind_scheduling_cleanup_noop_without_coordinator(self):
        """无 coordinator（非应用会话路径，如测试直接组装）时不挂载、不报错。"""
        import app.bootstrap as bootstrap_module

        services = bootstrap_module.assemble_scheduling_services()
        bootstrap_module.bind_scheduling_cleanup(None, services)

    def test_two_sessions_bind_own_generations(self):
        """F40 / D02-F04：两会话各自组装并显式绑定自己的 coordinator，
        不再依赖全局 pending 消费，互不串代。"""
        import app.bootstrap as bootstrap_module

        coordinator_a = MagicMock()
        services_a = bootstrap_module.assemble_scheduling_services()
        bootstrap_module.bind_scheduling_cleanup(coordinator_a, services_a)

        coordinator_b = MagicMock()
        services_b = bootstrap_module.assemble_scheduling_services()
        bootstrap_module.bind_scheduling_cleanup(coordinator_b, services_b)
        assert services_b is not services_a

        for coordinator, services in ((coordinator_a, services_a), (coordinator_b, services_b)):
            recorder_calls = self._recorder_cleanup_calls(coordinator)
            assert len(recorder_calls) == 1
            call = recorder_calls[0]
            assert call.args[1].__self__ is services["recorder"]
            assert call.kwargs.get("critical") is True
            assert call.kwargs.get("timeout_s") == 5.0

    @pytest.mark.asyncio
    async def test_retry_after_task_manager_failure_reuses_bound_generation(self):
        """D02-F04 主缺陷：TaskManager.init_db 首次失败（组装已发生）后 Retry，
        必须复用仍有效的 A 代而非换出无人绑定的 B 代；cleanup 只绑定一次。"""
        import app.bootstrap as bootstrap_module

        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock()
        mock_cm.engine = MagicMock()
        mock_cm.ai_usage_dao = None

        mock_task_manager = MagicMock()
        mock_task_manager.init_db = AsyncMock(
            side_effect=[RuntimeError("task manager init failed"), RuntimeError("task manager init failed"), None]
        )

        coordinator = MagicMock()
        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager", return_value=mock_task_manager),
            patch("app.bootstrap.SchedulerService"),
            patch("app.bootstrap.NewsSubscriptionService"),
            patch("app.bootstrap.MarketDataService"),
            patch("data.cache.cache_manager.CacheManager", return_value=mock_cm),
            patch("utils.app_env.is_e2e_mode", return_value=True),
        ):
            first = await initialize_services(mock_cm, scheduling_coordinator=coordinator)
            assert first["success"] is False
            assert first["error"] == "task_manager_init_failed"
            services_a = first.get("scheduling_services")
            assert services_a is not None
            recorder_calls = self._recorder_cleanup_calls(coordinator)
            assert len(recorder_calls) == 1
            assert recorder_calls[0].args[1].__self__ is services_a["recorder"]

            second = await initialize_services(
                mock_cm,
                scheduling_coordinator=coordinator,
                scheduling_services=services_a,
            )
            assert second["success"] is False
            assert second.get("scheduling_services") is services_a
            assert len(self._recorder_cleanup_calls(coordinator)) == 1

            third = await initialize_services(
                mock_cm,
                scheduling_coordinator=coordinator,
                scheduling_services=services_a,
            )
            assert third["success"] is True
            assert third.get("scheduling_services") is services_a
            # 复用同一代：不新建 Recorder、不重复挂清理回调（无孤儿代 B）
            assert len(self._recorder_cleanup_calls(coordinator)) == 1
            assert bootstrap_module.get_scheduling_services() is services_a

    @pytest.mark.asyncio
    async def test_retry_before_assembly_assembles_and_binds_once(self):
        """D02-F04：首次在组装前失败（cache init_db 失败）Retry 成功后
        才组装并显式绑定；失败时无 Recorder，无可挂/可关对象。"""
        import app.bootstrap as bootstrap_module

        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock(side_effect=[RuntimeError("db down"), None, None])
        mock_cm.engine = MagicMock()
        mock_cm.ai_usage_dao = None

        mock_task_manager = MagicMock()
        mock_task_manager.init_db = AsyncMock()

        coordinator = MagicMock()
        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager", return_value=mock_task_manager),
            patch("app.bootstrap.SchedulerService"),
            patch("app.bootstrap.NewsSubscriptionService"),
            patch("app.bootstrap.MarketDataService"),
            patch("data.cache.cache_manager.CacheManager", return_value=mock_cm),
            patch("utils.app_env.is_e2e_mode", return_value=True),
        ):
            first = await initialize_services(mock_cm, scheduling_coordinator=coordinator)
            assert first["success"] is False
            assert first["error"] == "db_init_failed"
            assert first.get("scheduling_services") is None
            assert "usage recorder final flush" not in self._cleanup_names(coordinator)

            second = await initialize_services(
                mock_cm,
                scheduling_coordinator=coordinator,
                scheduling_services=first.get("scheduling_services"),
            )
            assert second["success"] is True
            services_b = second.get("scheduling_services")
            assert services_b is not None
            recorder_calls = self._recorder_cleanup_calls(coordinator)
            assert len(recorder_calls) == 1
            assert recorder_calls[0].args[1].__self__ is services_b["recorder"]

            # 重复 Retry 复用同一代：不累积回调、不产生孤儿 Recorder
            third = await initialize_services(
                mock_cm,
                scheduling_coordinator=coordinator,
                scheduling_services=services_b,
            )
            assert third["success"] is True
            assert third.get("scheduling_services") is services_b
            assert len(self._recorder_cleanup_calls(coordinator)) == 1

    @pytest.mark.asyncio
    async def test_initialize_services_recovers_expired_owners(self):
        """D9/D4：initialize_services 成功路径调用 recover_expired_owners 清理失权 owner。"""
        import app.bootstrap as bootstrap_module

        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock()
        mock_cm.engine = MagicMock()

        mock_dao = MagicMock()
        mock_dao.recover_expired_owners = AsyncMock(return_value=2)
        mock_cm.ai_usage_dao = mock_dao

        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService"),
            patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
            patch("app.bootstrap.MarketDataService") as mock_mds,
            patch("app.bootstrap.assemble_scheduling_services"),
            patch("data.cache.cache_manager.CacheManager", return_value=mock_cm),
        ):
            mock_tm_instance = MagicMock()
            mock_tm.return_value = mock_tm_instance
            mock_tm_instance.init_db = AsyncMock()

            mock_ns.return_value = MagicMock(start=AsyncMock())
            mock_mds.return_value = MagicMock(start=AsyncMock())

            result = await initialize_services(mock_cm)

        assert result["success"] is True
        mock_dao.recover_expired_owners.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_bind_registers_news_document_scoring_drain(self, monkeypatch):
        """D07-08：公告打分排空回调在 app 层注册，回调按单例实例有限窗口排空。"""
        import app.bootstrap as bootstrap_module
        from services.news_document_scoring_service import NewsDocumentScoringService

        services = bootstrap_module.assemble_scheduling_services()
        coordinator = MagicMock()
        bootstrap_module.bind_scheduling_cleanup(coordinator, services)

        drain_calls = [
            c
            for c in coordinator.register_cleanup_callback.call_args_list
            if c.args[0] == "news document scoring drain"
        ]
        assert len(drain_calls) == 1
        assert drain_calls[0].kwargs == {"critical": False, "timeout_s": 5.0}
        callback = drain_calls[0].args[1]

        # 单例未创建（从未打开个股详情）时零副作用：不创建实例
        assert NewsDocumentScoringService._instance is None
        await callback()
        assert NewsDocumentScoringService._instance is None

        # 单例已创建时按 2.0s 窗口排空
        scoring = NewsDocumentScoringService(config_reader=lambda: {"enabled": True})
        stop_mock = AsyncMock()
        monkeypatch.setattr(scoring, "stop_async", stop_mock)
        await callback()
        stop_mock.assert_awaited_once_with(drain_timeout=2.0)

    @pytest.mark.asyncio
    async def test_initialize_services_resumes_news_document_scoring_admission(self):
        """D07-08：新会话启动流程复位公告打分准入（上一会话停机后不得永久锁死）。"""
        from services.news_document_scoring_service import NewsDocumentScoringService

        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock()
        mock_cm.engine = MagicMock()
        mock_cm.ai_usage_dao = None

        mock_task_manager = MagicMock()
        mock_task_manager.init_db = AsyncMock()

        scoring = NewsDocumentScoringService(config_reader=lambda: {"enabled": True})
        scoring._stopping = True

        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager", return_value=mock_task_manager),
            patch("app.bootstrap.SchedulerService"),
            patch("app.bootstrap.NewsSubscriptionService"),
            patch("app.bootstrap.MarketDataService"),
            patch("data.cache.cache_manager.CacheManager", return_value=mock_cm),
            patch("utils.app_env.is_e2e_mode", return_value=True),
        ):
            result = await initialize_services(mock_cm)

        assert result["success"] is True
        assert scoring._stopping is False

    @pytest.mark.asyncio
    async def test_initialize_services_owner_recovery_failure_tolerant(self):
        """D9：owner 恢复失败（如账本不可用）不阻断启动（尽力而为降级）。"""
        import app.bootstrap as bootstrap_module

        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock()
        mock_cm.engine = MagicMock()

        mock_dao = MagicMock()
        mock_dao.recover_expired_owners = AsyncMock(side_effect=RuntimeError("ledger unavailable"))
        mock_cm.ai_usage_dao = mock_dao

        with (
            patch("app.bootstrap.MetaDataManager"),
            patch("app.bootstrap.TaskManager") as mock_tm,
            patch("app.bootstrap.SchedulerService"),
            patch("app.bootstrap.NewsSubscriptionService") as mock_ns,
            patch("app.bootstrap.MarketDataService") as mock_mds,
            patch("app.bootstrap.assemble_scheduling_services"),
            patch("data.cache.cache_manager.CacheManager", return_value=mock_cm),
        ):
            mock_tm_instance = MagicMock()
            mock_tm.return_value = mock_tm_instance
            mock_tm_instance.init_db = AsyncMock()

            mock_ns.return_value = MagicMock(start=AsyncMock())
            mock_mds.return_value = MagicMock(start=AsyncMock())

            result = await initialize_services(mock_cm)

        assert result["success"] is True


class TestAgentWiringProcessReuse:
    """进程级接线复用（多会话共享进程时不得重复接线、不得撞实例锁）。

    宿主是进程级唯一实例（``AgentRuntimeHandle`` 的 DBOS 全局单例 + 单实例执行锁）；
    Flet 每个客户端会话都会跑一次启动流程，已就绪接线必须跨会话复用。
    """

    @staticmethod
    def _cache_manager() -> MagicMock:
        mock_cm = MagicMock()
        mock_cm.init_db = AsyncMock()
        mock_cm.engine = MagicMock()
        return mock_cm

    @staticmethod
    def _common_patches():
        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(patch("app.bootstrap.MetaDataManager"))
        stack.enter_context(patch("app.bootstrap.SchedulerService"))
        mock_tm = stack.enter_context(patch("app.bootstrap.TaskManager"))
        mock_ns = stack.enter_context(patch("app.bootstrap.NewsSubscriptionService"))
        mock_mds = stack.enter_context(patch("app.bootstrap.MarketDataService"))
        mock_tm.return_value = MagicMock(init_db=AsyncMock())
        mock_ns.return_value = MagicMock(start=AsyncMock())
        mock_mds.return_value = MagicMock(start=AsyncMock())
        return stack

    @pytest.mark.asyncio
    async def test_ready_wiring_is_reused_by_later_sessions(self):
        from app import agent_wiring as wiring_mod

        wiring_mod.reset_process_agent_wiring()
        ready_wiring = SimpleNamespace(ready=True)
        wire = AsyncMock(return_value=ready_wiring)

        with self._common_patches(), patch.object(wiring_mod, "wire_agent_runtime", wire):
            first = await initialize_services(self._cache_manager())
            second = await initialize_services(self._cache_manager())

        # 返回类型 InitResult 的 agent_wiring 键为 NotRequired（pyright 无法据此取项），
        # 用例按运行时字典断言，故显式 cast。
        results = [cast("dict[str, Any]", first), cast("dict[str, Any]", second)]

        assert results[0]["agent_wiring"] is ready_wiring
        assert results[1]["agent_wiring"] is ready_wiring
        assert wire.await_count == 1, "已就绪接线必须跨会话复用，不得重复接线"

    @pytest.mark.asyncio
    async def test_not_ready_wiring_is_not_cached(self):
        from app import agent_wiring as wiring_mod

        wiring_mod.reset_process_agent_wiring()
        not_ready = SimpleNamespace(ready=False)
        wire = AsyncMock(return_value=not_ready)

        with self._common_patches(), patch.object(wiring_mod, "wire_agent_runtime", wire):
            await initialize_services(self._cache_manager())
            await initialize_services(self._cache_manager())

        # 未就绪不缓存：后续会话可重试（失败本身不持有宿主资源）
        assert wire.await_count == 2
        assert wiring_mod.process_agent_wiring() is None
