# pyright: reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）。

"""EngineManager 单元测试（review01-A4 Step2 拆分）。

引擎生命周期（创建 / dispose / 连接串解析 / URL 脱敏 / engine_provider 同步）
从 CacheManager 拆出后的独立行为验证。DAO 注册清单测试见
``test_cache_manager_dao_registry.py``。
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from data.cache.engine_manager import EngineManager
from data.persistence import engine_provider

pytestmark = pytest.mark.unit


def _reset_provider():
    engine_provider.reset_engine_provider()


class TestEngineManager:
    def test_get_connection_string_from_config_handler(self):
        em = EngineManager()
        with patch("data.cache.engine_manager.ConfigHandler.get_db_url", return_value="postgresql://u:p@h/db"):
            assert em.get_connection_string() == "postgresql://u:p@h/db"

    def test_get_connection_string_fallback_config(self):
        em = EngineManager()
        with (
            patch("data.cache.engine_manager.ConfigHandler.get_db_url", return_value=None),
            patch("data.cache.engine_manager.config.DB_URL", "postgresql://u:p@h/db"),
        ):
            assert em.get_connection_string() == "postgresql://u:p@h/db"

    def test_sanitize_url_hides_password(self):
        result = EngineManager.sanitize_url("postgresql://user:secret@localhost/db")
        assert "secret" not in result
        assert "****" in result

    def test_sanitize_url_empty(self):
        assert EngineManager.sanitize_url("") == "None"

    @pytest.mark.asyncio
    async def test_create_engine_syncs_provider(self):
        _reset_provider()
        em = EngineManager()
        mock_engine = MagicMock()
        with (
            patch("data.cache.engine_manager.create_async_engine", return_value=mock_engine) as mock_create,
            patch("data.cache.engine_manager.get_db_pool_config", return_value={}),
        ):
            em.create_engine("postgresql://u:p@h/db")
        # 强断言：验证 create_async_engine 调用参数
        mock_create.assert_called_once_with(
            "postgresql://u:p@h/db",
            echo=False,
            future=True,
            hide_parameters=True,
        )
        assert em.engine is mock_engine
        # R5: 引擎创建后 provider 恢复可用（mark_disposed(False)）
        assert engine_provider.is_disposed() is False

    def test_create_engine_rejects_second_engine(self):
        """D02-03：已有存活引擎时禁止覆写（旧连接池会泄漏），且不得改写 disposed 状态。"""
        _reset_provider()
        em = EngineManager()
        first = MagicMock()
        with (
            patch("data.cache.engine_manager.create_async_engine", return_value=first),
            patch("data.cache.engine_manager.get_db_pool_config", return_value={}),
        ):
            em.create_engine("postgresql://u:secret@h/db")

        with (
            patch("data.cache.engine_manager.create_async_engine") as mock_create,
            patch.object(engine_provider, "mark_disposed") as mock_mark,
        ):
            with pytest.raises(RuntimeError, match="already alive") as exc_info:
                em.create_engine("postgresql://u:secret@h/other")

        # 旧引擎引用保留、未创建新引擎；provider 状态不被拒绝路径改写
        assert em.engine is first
        assert engine_provider.get_engine() is first
        assert engine_provider.is_disposed(first) is False
        mock_create.assert_not_called()
        mock_mark.assert_not_called()
        # R9：异常消息不得包含连接串或口令
        assert "secret" not in str(exc_info.value)
        _reset_provider()

    @pytest.mark.asyncio
    async def test_dispose_clears_engine_and_provider_ref(self):
        _reset_provider()
        em = EngineManager()
        mock_engine = MagicMock()
        mock_engine.dispose = AsyncMock()
        em.engine = mock_engine
        engine_provider.set_engine(em.engine)
        await em.dispose()
        mock_engine.dispose.assert_called_once_with()
        assert em.engine is None
        # dispose 后 provider 引擎引用清空（disposed 布尔标记由组合根 CacheManager.close 维护）
        assert engine_provider._engine is None


class TestEngineProviderEngineScopedIsDisposed:
    """is_disposed 须按引擎身份判定（集成测试 flaky 根因回归）。

    engine_provider 追踪的是 CacheManager 独占管理的**受管引擎**（``_engine``；
    ``set_engine`` 在 EngineManager.create_engine 时登记）。全局 ``_disposed``
    只应影响该受管引擎；注入的独立引擎（如集成测试的 test_engine）即使全局
    标志遗留为 True，也不得被误判为 disposed。
    """

    def test_global_disposed_only_affects_managed_engine(self):
        _reset_provider()
        managed, injected = object(), object()
        engine_provider.set_engine(managed)
        engine_provider.mark_disposed(True)
        assert engine_provider.is_disposed(managed) is True
        assert engine_provider.is_disposed(injected) is False

    def test_unregistered_engine_with_stale_global_disposed_is_false(self):
        _reset_provider()
        injected = object()
        engine_provider.mark_disposed(True)  # 无受管引擎时遗留的全局 disposed 标志
        assert engine_provider.is_disposed(injected) is False

    def test_no_engine_falls_back_to_global_flag(self):
        _reset_provider()
        engine_provider.mark_disposed(True)
        assert engine_provider.is_disposed() is True

    def test_disposed_engine_stays_disposed_after_engine_replacement(self):
        """DAT-02: 引擎被替换后，已释放的旧引擎仍应被 is_disposed 识别。

        旧实现 `engine is _engine` 在 mark_disposed(False) + set_engine(新引擎) 后，
        对旧引擎返回 False → 放行在已释放引擎上的操作（R5 失效）。改为已释放集合
        判定后，旧引擎应永久为 disposed，新引擎可用。
        """
        _reset_provider()
        engine_a, engine_b = object(), object()
        engine_provider.set_engine(engine_a)
        engine_provider.mark_disposed(True)  # engine_a 释放
        engine_provider.set_engine(engine_b)  # 替换为新引擎
        engine_provider.mark_disposed(False)  # 新引擎就绪
        assert engine_provider.is_disposed(engine_a) is True
        assert engine_provider.is_disposed(engine_b) is False


class TestEngineProviderGetEngine:
    """get_engine 与 set_engine 对称的只读查询（AI-03 供 service 层惰性注入引擎）。

    返回当前受管引擎引用；无受管引擎时为 None；不判定可用性（由调用方经
    is_disposed 判活）。
    """

    def test_returns_current_managed_engine(self):
        _reset_provider()
        managed = object()
        engine_provider.set_engine(managed)
        assert engine_provider.get_engine() is managed
        assert engine_provider.is_disposed(managed) is False

    def test_returns_none_when_no_managed_engine(self):
        _reset_provider()
        assert engine_provider.get_engine() is None
