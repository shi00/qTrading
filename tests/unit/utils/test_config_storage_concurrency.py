"""D01-09：配置存储并发与安全边界（三处缺口）的回归测试。

覆盖范围：

1. ``app_prefs.set_ai_external_acknowledged`` 原先在锁外 ``get_typed`` + ``set_typed``
   做 read-modify-write，两个并发确认会互相覆盖；修复后经
   ``storage.update_config_key_outcome`` 在「文件锁 → RWLock」内基于磁盘现值就地修改。
2. ``storage.save_config(replace=True)`` 原先跳过 ``validate_security_subdomain_integrity``，
   允许结构损坏的安全子域经 Pydantic 默认值洗白后落盘；修复后替换路径同样 fail-closed。
3. ``load_config`` 冷缓存与 ``strict_config_snapshot`` 原先在读锁内写 ``_config_cache``，
   与并发写者/新鲜读取者交错会以旧盘快照覆盖已提交缓存；修复后缓存写入一律在写锁内。
"""

from __future__ import annotations

import copy
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

import utils.config_handler as cfg_mod
from utils.config import storage as storage_mod
from utils.config.storage import ConfigMutationOutcome
from utils.config_models import AI_EGRESS_SCOPE_VERSION

pytestmark = pytest.mark.unit


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    """配置隔离：CONFIG_FILE 指向临时文件并清空进程内缓存。

    ``ASTOCK_CONFIG_FILE`` 视为外部覆盖，禁用 legacy 配置位置迁移
    （``_migrate_config_location``），避免真实用户配置被复制进临时文件。
    """
    config_file = tmp_path / "concurrency_settings.json"
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", str(config_file))
    monkeypatch.setenv("ASTOCK_CONFIG_FILE", str(config_file))
    cfg_mod.ConfigHandler._clear_cache()
    yield config_file
    cfg_mod.ConfigHandler._clear_cache()


def _write_config(config_file, payload: dict) -> None:
    config_file.write_text(json.dumps(payload), encoding="utf-8")


def _read_config(config_file) -> dict:
    return json.loads(config_file.read_text(encoding="utf-8"))


def _complete_model_management(config_revision: int) -> dict:
    """构造 schema 合法的完整 ``model_management`` 域（默认 dump 后仅改修订号）。"""
    mm = copy.deepcopy(cfg_mod.ConfigHandler.DEFAULT_CONFIG["model_management"])
    mm["config_revision"] = config_revision
    return mm


class TestAiExternalAckAtomicUpdate:
    """``set_ai_external_acknowledged`` 必须基于锁内磁盘现值修改，不得整段覆盖。"""

    def test_persists_provider_using_disk_base_not_stale_snapshot(self, isolated_config):
        """锁外旧快照不得覆盖已提交条目（旧实现会丢失 qwen 的确认记录）。"""
        _write_config(
            isolated_config,
            {"llm_provider": "deepseek", "ai_external_acknowledged": {"qwen": AI_EGRESS_SCOPE_VERSION}},
        )
        # 模拟并发调用方持有的旧快照：若实现仍走锁外 get_typed，这份空 dict 会成为写入基底。
        with patch.object(cfg_mod.ConfigHandler, "get_typed", return_value={}):
            assert cfg_mod.ConfigHandler.set_ai_external_acknowledged("deepseek", True) is True

        assert _read_config(isolated_config)["ai_external_acknowledged"] == {
            "qwen": AI_EGRESS_SCOPE_VERSION,
            "deepseek": AI_EGRESS_SCOPE_VERSION,
        }

    def test_unacknowledge_writes_zero_and_keeps_other_providers(self, isolated_config):
        """取消勾选：目标 provider 置 0/未确认，其他 provider 的确认不被连带清除。"""
        assert cfg_mod.ConfigHandler.set_ai_external_acknowledged("qwen", True) is True
        assert cfg_mod.ConfigHandler.set_ai_external_acknowledged("deepseek", True) is True
        assert cfg_mod.ConfigHandler.set_ai_external_acknowledged("deepseek", False) is True

        assert _read_config(isolated_config)["ai_external_acknowledged"] == {
            "qwen": AI_EGRESS_SCOPE_VERSION,
            "deepseek": 0,
        }
        assert cfg_mod.ConfigHandler.is_ai_external_acknowledged(provider="deepseek") is False
        assert cfg_mod.ConfigHandler.is_ai_external_acknowledged(provider="qwen") is True

    def test_returns_false_when_storage_failed(self, isolated_config):
        """存储未提交（FAILED）必须如实返回 False，不得伪装成功。"""
        with patch.object(
            storage_mod, "update_config_key_outcome", return_value=ConfigMutationOutcome.FAILED
        ) as mock_update:
            assert cfg_mod.ConfigHandler.set_ai_external_acknowledged("deepseek", True) is False
        assert mock_update.call_args.args[0] == "ai_external_acknowledged"

    def test_not_applied_counts_as_not_failed(self, isolated_config):
        """NOT_APPLIED 表示无需变更（磁盘与缓存保持已提交值），不构成失败。"""
        with patch.object(storage_mod, "update_config_key_outcome", return_value=ConfigMutationOutcome.NOT_APPLIED):
            assert cfg_mod.ConfigHandler.set_ai_external_acknowledged("deepseek", True) is True

    def test_concurrent_confirmations_do_not_lose_providers(self, isolated_config):
        """多线程并发确认：每个 provider 的确认都保留（无锁外 RMW 覆盖）。"""
        providers = [f"provider_{idx}" for idx in range(6)]
        barrier = threading.Barrier(len(providers))

        def _confirm(provider: str) -> bool:
            barrier.wait(timeout=10)
            return cfg_mod.ConfigHandler.set_ai_external_acknowledged(provider, True)

        with ThreadPoolExecutor(max_workers=len(providers)) as pool:
            futures = [pool.submit(_confirm, provider) for provider in providers]
            results = [future.result(timeout=60) for future in futures]

        assert all(results)
        assert _read_config(isolated_config)["ai_external_acknowledged"] == {
            provider: AI_EGRESS_SCOPE_VERSION for provider in providers
        }


class TestSaveConfigReplaceSecurityGuard:
    """``save_config(replace=True)`` 必须与 merge 路径同享安全子域 fail-closed 拒写。"""

    def test_replace_rejects_partial_security_subdomain(self, isolated_config):
        """替换路径携带结构损坏的安全子域 → 拒写且不落盘。"""
        payload = {"model_management": {"schema_version": 1, "config_revision": 9}}
        assert cfg_mod.ConfigHandler.save_config(payload, replace=True) is False
        assert not isolated_config.exists()

    def test_replace_rejects_non_dict_security_subdomain(self, isolated_config):
        """``model_management`` 非对象形态同样判为结构损坏。"""
        assert cfg_mod.ConfigHandler.save_config({"model_management": []}, replace=True) is False
        assert not isolated_config.exists()

    def test_replace_rejects_when_disk_security_subdomain_corrupt(self, isolated_config):
        """磁盘安全子域已损坏时，替换保存不得以 Pydantic 默认值洗白为空安全态落盘。"""
        raw = {"llm_provider": "deepseek", "model_management": {"schema_version": 1, "config_revision": 2}}
        _write_config(isolated_config, raw)
        before = isolated_config.read_bytes()

        assert cfg_mod.ConfigHandler.save_config({"log_level": "DEBUG"}, replace=True) is False

        assert isolated_config.read_bytes() == before

    def test_replace_accepts_complete_security_subdomain(self, isolated_config):
        """安全子域完整时替换保存正常提交（不误阻断既有调用方）。"""
        complete_mm = _complete_model_management(config_revision=9)
        assert cfg_mod.ConfigHandler.save_config({"model_management": complete_mm}, replace=True) is True
        on_disk_mm = _read_config(isolated_config)["model_management"]
        assert on_disk_mm["config_revision"] == 9
        assert on_disk_mm["security_state"]["grants"] == []

    def test_replace_without_security_subdomain_still_succeeds(self, isolated_config):
        """未携带安全子域（合法初始化前状态）不受影响。"""
        assert cfg_mod.ConfigHandler.save_config({"log_level": "DEBUG"}, replace=True) is True
        assert _read_config(isolated_config)["log_level"] == "DEBUG"


class TestConfigCacheWriteLocking:
    """缓存写入点必须持写锁：冷缓存读、新鲜读取快照都不得在读锁内改 ``_config_cache``。"""

    def test_cold_load_runs_under_write_lock(self, isolated_config):
        """冷缓存读盘期间持有写锁（其他读者被排除），避免并发读者同时填缓存。"""
        _write_config(isolated_config, {"llm_provider": "deepseek"})
        probe: dict[str, bool] = {}

        def _probe_open(*_args, **_kwargs):
            reader_lock = cfg_mod.ConfigHandler._lock.gen_rlock()
            probe["read_lock_acquired"] = reader_lock.acquire(timeout=0.05)
            if probe["read_lock_acquired"]:
                reader_lock.release()
            return io.StringIO(json.dumps({"llm_provider": "deepseek"}))

        with patch.object(storage_mod, "_open_builtin", lambda: _probe_open):
            loaded = cfg_mod.ConfigHandler.load_config()

        assert loaded["llm_provider"] == "deepseek"
        assert probe["read_lock_acquired"] is False

    def test_cold_load_reads_disk_once_then_serves_cache(self, isolated_config):
        """冷缓存只读盘一次；后续命中缓存不再读盘（双检后不重复 I/O）。"""
        _write_config(isolated_config, {"llm_provider": "deepseek"})
        open_calls: list[int] = []

        def _counting_open(*_args, **_kwargs):
            open_calls.append(1)
            return io.StringIO(json.dumps({"llm_provider": "deepseek"}))

        with patch.object(storage_mod, "_open_builtin", lambda: _counting_open):
            first = cfg_mod.ConfigHandler.load_config()
            second = cfg_mod.ConfigHandler.load_config()

        assert len(open_calls) == 1
        assert first == second

    def test_strict_config_snapshot_holds_write_lock(self, isolated_config):
        """新鲜读取快照在 ``with`` 块内持有写锁（缓存刷新不得与其他读写交错）。"""
        _write_config(isolated_config, {"llm_provider": "deepseek"})

        with storage_mod.strict_config_snapshot() as fresh:
            reader_lock = cfg_mod.ConfigHandler._lock.gen_rlock()
            acquired = reader_lock.acquire(timeout=0.05)
            if acquired:
                reader_lock.release()

        assert acquired is False
        assert fresh["llm_provider"] == "deepseek"
        assert cfg_mod.ConfigHandler._config_cache is not None
