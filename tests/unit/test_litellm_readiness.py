"""litellm 就绪判据共享契约（R2-08）。

背景：``token_budget`` / ``pricing`` / ``error_classifier`` 曾各自实现「事件循环线程内
litellm 是否可用」的判定，其中前两处漏掉了 ``__spec__._initializing`` 半初始化防护，
后台预热期间主线程可能穿透并卡在模块导入锁上（R16）。本文件锁定共享判据
``utils.litellm_readiness`` 的各分支，以及三处消费方复用同一判据、按各自所需符号降级。
"""

import sys
import threading
import types

import pytest

import services.ai_service.pricing as pricing
import services.ai_service.token_budget as token_budget
import utils.error_classifier as error_classifier
from utils.litellm_readiness import litellm_module_ready, litellm_unavailable_in_event_loop

pytestmark = pytest.mark.unit


def _fake_module(*, initializing: bool, symbols: tuple[str, ...]) -> types.SimpleNamespace:
    """构造假的 ``sys.modules["litellm"]`` 替身（可控 ``_initializing`` 与已挂出符号）。"""
    module = types.SimpleNamespace(__spec__=types.SimpleNamespace(_initializing=initializing))
    for name in symbols:
        setattr(module, name, lambda *args, **kwargs: 1)
    return module


class TestLitellmModuleReady:
    """``litellm_module_ready``：已加载 + 非半初始化 + 所需符号可调用。"""

    def test_missing_module_not_ready(self, monkeypatch):
        monkeypatch.delitem(sys.modules, "litellm", raising=False)
        assert litellm_module_ready() is False
        assert litellm_module_ready("token_counter") is False

    def test_initializing_module_not_ready(self, monkeypatch):
        """导入进行中的半初始化模块不得判为就绪（即使符号已挂出）。"""
        monkeypatch.setitem(sys.modules, "litellm", _fake_module(initializing=True, symbols=("token_counter",)))
        assert litellm_module_ready() is False
        assert litellm_module_ready("token_counter") is False

    def test_loaded_without_required_symbol_not_ready(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "litellm", _fake_module(initializing=False, symbols=()))
        assert litellm_module_ready("token_counter") is False
        # error_classifier 语义：仅判「已加载且非半初始化」，不要求特定符号
        assert litellm_module_ready() is True

    def test_loaded_with_required_symbol_ready(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "litellm", _fake_module(initializing=False, symbols=("token_counter",)))
        assert litellm_module_ready("token_counter") is True

    def test_missing_spec_treated_as_not_initializing(self, monkeypatch):
        """``__spec__`` 为 None（简单替身/嵌入场景）不得误判为初始化中。"""
        monkeypatch.setitem(sys.modules, "litellm", types.SimpleNamespace(token_counter=lambda **kwargs: 1))
        assert litellm_module_ready("token_counter") is True


class TestSharedGuardConsumers:
    """三处消费方复用同一判据：半初始化窗口内一致降级、非事件循环线程不拦截。"""

    @pytest.mark.asyncio
    async def test_initializing_module_degrades_in_event_loop(self, monkeypatch):
        """半初始化 + 事件循环线程：共享判据与三处消费方一致降级。"""
        monkeypatch.setitem(
            sys.modules,
            "litellm",
            _fake_module(initializing=True, symbols=("token_counter", "cost_per_token")),
        )
        monkeypatch.setattr(error_classifier, "_LITELLM_IMPORT_ATTEMPTED", False)
        monkeypatch.setattr(error_classifier, "_LITELLM_AVAILABLE", False)

        assert litellm_unavailable_in_event_loop("token_counter") is True
        assert token_budget._in_event_loop_thread_without_litellm() is True
        assert pricing._in_event_loop_thread_without_litellm() is True
        # error_classifier 守卫 MUST 在任何状态写入之前返回（不置 IMPORT_ATTEMPTED）
        assert error_classifier._load_litellm_exceptions() is False
        assert error_classifier._LITELLM_IMPORT_ATTEMPTED is False

    @pytest.mark.asyncio
    async def test_ready_module_does_not_block_in_event_loop(self, monkeypatch):
        monkeypatch.setitem(
            sys.modules,
            "litellm",
            _fake_module(initializing=False, symbols=("token_counter", "cost_per_token")),
        )
        assert litellm_unavailable_in_event_loop("token_counter") is False
        assert token_budget._in_event_loop_thread_without_litellm() is False
        assert pricing._in_event_loop_thread_without_litellm() is False

    @pytest.mark.asyncio
    async def test_required_symbol_is_per_consumer(self, monkeypatch):
        """各消费方按自身所需符号判定，不因某符号缺失而互相误判。"""
        monkeypatch.setitem(sys.modules, "litellm", _fake_module(initializing=False, symbols=("token_counter",)))
        assert token_budget._in_event_loop_thread_without_litellm() is False
        assert pricing._in_event_loop_thread_without_litellm() is True

    def test_non_event_loop_thread_not_blocked(self, monkeypatch):
        """非事件循环线程（如 ThreadPoolManager 工作线程）允许按需导入，不降级。"""
        monkeypatch.setitem(
            sys.modules,
            "litellm",
            _fake_module(initializing=True, symbols=("token_counter", "cost_per_token")),
        )
        results: dict[str, bool] = {}

        def _run() -> None:
            results["shared"] = litellm_unavailable_in_event_loop("token_counter")
            results["token_budget"] = token_budget._in_event_loop_thread_without_litellm()
            results["pricing"] = pricing._in_event_loop_thread_without_litellm()

        worker = threading.Thread(target=_run)
        worker.start()
        worker.join()

        assert results == {"shared": False, "token_budget": False, "pricing": False}
