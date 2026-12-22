import asyncio
import gc
import logging
import threading
import weakref
from typing import Any

import pytest

from utils.loop_local import (
    _LOOP_MAP_ATTR,
    _fallback_store,
    _stores,
    _stores_lock,
    clear_all_loop_locals,
    del_loop_local,
    get_loop_local,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def cleanup_stores():
    yield
    clear_all_loop_locals()


class TestGetLoopLocal:
    @pytest.mark.asyncio
    async def test_caches_within_same_loop(self):
        call_count = [0]

        def factory():
            call_count[0] += 1
            return object()

        result1 = get_loop_local("test_key", factory)
        result2 = get_loop_local("test_key", factory)
        assert result1 is result2
        assert call_count[0] == 1

    @pytest.mark.asyncio
    async def test_different_keys_independent(self):
        result_a = get_loop_local("key_a", list)
        result_b = get_loop_local("key_b", list)
        assert result_a is not result_b

    def test_default_strict_outside_event_loop_raises(self):
        with pytest.raises(RuntimeError, match="strict mode"):
            get_loop_local("default_strict_key", list)

    def test_non_strict_outside_event_loop_logs_debug(self, caplog):
        with caplog.at_level(logging.DEBUG, logger="utils.loop_local"):
            result = get_loop_local("no_loop_key", list, strict=False)
            assert isinstance(result, list)
            assert any("outside event loop" in r.message for r in caplog.records)

    def test_non_strict_outside_event_loop_caches_in_fallback(self):
        call_count = [0]

        def factory():
            call_count[0] += 1
            return call_count[0]

        result1 = get_loop_local("fallback_cache_key", factory, strict=False)
        result2 = get_loop_local("fallback_cache_key", factory, strict=False)
        assert result1 == result2
        assert call_count[0] == 1


class TestDelLoopLocal:
    @pytest.mark.asyncio
    async def test_delete_existing_key(self):
        first = get_loop_local("del_key", list)
        del_loop_local("del_key")
        result = get_loop_local("del_key", list)
        assert isinstance(result, list)
        assert result is not first, "del_loop_local 未清除当前循环缓存"

    @pytest.mark.asyncio
    async def test_delete_nonexistent_key_no_error(self):
        del_loop_local("nonexistent_key")

    def test_delete_outside_event_loop_no_error(self):
        del_loop_local("outside_key")


class TestClearAllLoopLocals:
    @pytest.mark.asyncio
    async def test_clear_all(self):
        first_a = get_loop_local("clear_a", list)
        first_b = get_loop_local("clear_b", dict)
        clear_all_loop_locals()
        result_a = get_loop_local("clear_a", list)
        result_b = get_loop_local("clear_b", dict)
        assert isinstance(result_a, list)
        assert isinstance(result_b, dict)
        assert result_a is not first_a and result_b is not first_b, "clear_all_loop_locals 未清空缓存"

    @pytest.mark.asyncio
    async def test_repeated_clear_still_reaches_surviving_loop(self):
        """D01-07: 存活 loop 在 clear 后再次使用，下一次 clear 仍须清掉其映射（R7 隔离）。"""
        first = get_loop_local("reclear_key", list)
        clear_all_loop_locals()
        second = get_loop_local("reclear_key", list)
        assert second is not first

        clear_all_loop_locals()
        mapping = getattr(asyncio.get_running_loop(), _LOOP_MAP_ATTR)
        assert "reclear_key" not in mapping, "第二次 clear 未清掉存活 loop 的映射条目"


class TestGetLoopLocalStrict:
    def test_strict_outside_event_loop_raises(self):
        with pytest.raises(RuntimeError, match="strict mode"):
            get_loop_local("strict_key", list, strict=True)

    @pytest.mark.asyncio
    async def test_strict_inside_event_loop_works(self):
        result = get_loop_local("strict_in_loop", list, strict=True)
        assert isinstance(result, list)

    @pytest.mark.asyncio
    async def test_strict_caches_within_same_loop(self):
        call_count = [0]

        def factory():
            call_count[0] += 1
            return object()

        result1 = get_loop_local("strict_cache", factory, strict=True)
        result2 = get_loop_local("strict_cache", factory, strict=True)
        assert result1 is result2
        assert call_count[0] == 1

    def test_non_strict_outside_event_loop_still_works(self):
        result = get_loop_local("non_strict_key", list, strict=False)
        assert isinstance(result, list)

    def test_strict_error_message_contains_key(self):
        with pytest.raises(RuntimeError, match="my_special_key"):
            get_loop_local("my_special_key", list, strict=True)


class TestLoopLocalFallbackThreadSafety:
    """C-P0-3/D-P0-1: Verify fallback cache is thread-safe when accessed
    from multiple threads outside an event loop."""

    def test_concurrent_fallback_access_single_factory_call(self):
        call_count = [0]

        def factory():
            call_count[0] += 1
            return object()

        results = []
        errors = []

        def worker():
            try:
                r = get_loop_local("thread_safe_key", factory, strict=False)
                results.append(r)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0, f"Errors in threads: {errors}"
        assert call_count[0] == 1, f"Factory called {call_count[0]} times, expected 1"
        assert all(r is results[0] for r in results), "All threads should get the same cached object"

    def test_del_loop_local_clears_fallback_from_another_thread(self):
        get_loop_local("del_fallback_key", list, strict=False)
        del_loop_local("del_fallback_key")

        call_count = [0]

        def factory():
            call_count[0] += 1
            return list()

        result = get_loop_local("del_fallback_key", factory, strict=False)
        assert isinstance(result, list)
        assert call_count[0] == 1

    def test_clear_all_resets_fallback_across_threads(self):
        get_loop_local("clear_fallback_a", list, strict=False)
        get_loop_local("clear_fallback_b", dict, strict=False)
        clear_all_loop_locals()

        call_count = [0]

        def factory():
            call_count[0] += 1
            return list()

        result = get_loop_local("clear_fallback_a", factory, strict=False)
        assert isinstance(result, list)
        assert call_count[0] == 1


class _SlottedLoop:
    """拒绝动态属性的最小 loop 替身（模拟 slotted / 受限 loop，不可挂载自定义属性）。"""

    __slots__ = ("__weakref__", "closed")

    def __init__(self) -> None:
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed


class TestClosedLoopNotLeaked:
    """D01-07: loop-local 缓存不得让已关闭的事件循环永久泄漏。"""

    def test_closed_loop_collected_after_primitive_contention(self):
        """争用 asyncio 原语（写入原语 `_loop` 强引用）后，关闭的 loop 必须可被 GC 回收。

        修复前：模块级 `_stores` 的 value 强引用 `value._loop -> loop`，已关闭 loop
        被有根强引用环钉住，两次 `gc.collect()` 后仍存活。
        修复后：映射挂在 loop 自身属性上，形成孤环，loop 不可达即被回收。
        """

        async def _contend() -> None:
            loop = asyncio.get_running_loop()
            lock = get_loop_local("leak_probe_lock", asyncio.Lock)
            queue = get_loop_local("leak_probe_queue", asyncio.Queue)

            async def _worker() -> None:
                async with lock:
                    await asyncio.sleep(0)

            await asyncio.gather(_worker(), _worker())
            await queue.put(1)
            assert await queue.get() == 1
            # 原语争用后写入 self._loop = loop（strong ref），构成泄漏前提
            assert getattr(lock, "_loop", None) is loop

        clear_all_loop_locals()
        loop_refs: list[weakref.ref[asyncio.AbstractEventLoop]] = []
        for _ in range(5):
            loop = asyncio.new_event_loop()
            loop_refs.append(weakref.ref(loop))
            try:
                loop.run_until_complete(_contend())
            finally:
                loop.close()
            del loop

        gc.collect()
        gc.collect()
        alive = [ref for ref in loop_refs if ref() is not None]
        assert alive == [], (
            f"{len(alive)}/{len(loop_refs)} 个已关闭 loop 未被回收：loop-local 缓存仍以模块级强引用环钉住 loop"
        )

    def test_loop_mapping_attached_to_loop_not_module_store(self):
        """可挂载 loop 的缓存映射必须挂在 loop 自身属性上，不再写入模块级 store。"""

        async def _probe() -> tuple[dict, object]:
            loop = asyncio.get_running_loop()
            value = get_loop_local("attach_probe", list)
            mapping = getattr(loop, _LOOP_MAP_ATTR)
            return mapping, value

        clear_all_loop_locals()
        mapping, value = asyncio.run(_probe())
        assert isinstance(mapping, dict)
        assert mapping["attach_probe"] is value
        assert "attach_probe" not in _stores, "可挂载 loop 不应把 key 写进模块级弱引用 store"

    def test_del_loop_local_clears_attached_mapping(self):
        """循环内 del_loop_local 必须清掉 loop 自身映射中的条目。"""

        async def _probe() -> dict:
            get_loop_local("del_attached_key", list)
            del_loop_local("del_attached_key")
            return getattr(asyncio.get_running_loop(), _LOOP_MAP_ATTR)

        clear_all_loop_locals()
        mapping = asyncio.run(_probe())
        assert "del_attached_key" not in mapping


class TestFactoryOutsideStoreLock:
    """D01-07: factory() 不得在非重入的 `_stores_lock` 内执行（重入死锁回归守卫）。"""

    @staticmethod
    def _probe_factory() -> bool:
        """factory 内尝试获取全局 store 锁：若被外层持有（同线程）则超时失败。"""
        acquired = _stores_lock.acquire(timeout=1.0)
        if acquired:
            _stores_lock.release()
        return acquired

    def test_factory_not_called_while_global_store_lock_held(self):
        clear_all_loop_locals()
        assert get_loop_local("no_lock_fallback_probe", self._probe_factory, strict=False) is True

    @pytest.mark.asyncio
    async def test_factory_not_called_while_global_store_lock_held_in_loop(self):
        assert get_loop_local("no_lock_loop_probe", self._probe_factory) is True


class TestUnattachableLoopFallback:
    """D01-07: 不可挂载自定义属性的 loop 回退模块级弱引用 store，并清理已关闭条目。"""

    def test_slotted_loop_uses_stores_and_drops_closed_entries(self, monkeypatch):
        loop_a: Any = _SlottedLoop()
        loop_b: Any = _SlottedLoop()
        clear_all_loop_locals()

        monkeypatch.setattr(asyncio, "get_running_loop", lambda: loop_a)
        first = get_loop_local("slotted_key", list)
        assert _stores["slotted_key"][loop_a] is first
        assert not hasattr(loop_a, _LOOP_MAP_ATTR), "slotted loop 不应被写入自定义属性"

        monkeypatch.setattr(asyncio, "get_running_loop", lambda: loop_b)
        second = get_loop_local("slotted_key", list)
        assert second is not first, "不同 loop 必须拿到独立实例"

        loop_a.closed = True
        get_loop_local("slotted_key", list)
        assert loop_a not in _stores["slotted_key"], "回退 store 未清理已关闭 loop 条目"
        assert loop_b in _stores["slotted_key"]

    def test_slotted_loop_del_clears_store_entry(self, monkeypatch):
        loop: Any = _SlottedLoop()
        clear_all_loop_locals()
        monkeypatch.setattr(asyncio, "get_running_loop", lambda: loop)

        get_loop_local("slotted_del_key", list)
        del_loop_local("slotted_del_key")
        assert loop not in _stores["slotted_del_key"]


class _DictOnlyLoop:
    """可挂载属性但不可弱引用的 loop 替身（触发登记失败降级分支）。"""

    __slots__ = ("__dict__",)

    def is_closed(self) -> bool:
        return False


class TestNonWeakReferenceableLoop:
    """D01-07: 不可弱引用但可挂载的 loop 仍需正常缓存（登记清理集合失败仅降级）。"""

    def test_attachable_but_not_weak_referenceable_loop_still_caches(self, monkeypatch, caplog):
        loop = _DictOnlyLoop()
        clear_all_loop_locals()
        monkeypatch.setattr(asyncio, "get_running_loop", lambda: loop)

        with caplog.at_level(logging.DEBUG, logger="utils.loop_local"):
            first = get_loop_local("non_weakref_key", list)
            second = get_loop_local("non_weakref_key", list)

        assert first is second
        assert getattr(loop, _LOOP_MAP_ATTR)["non_weakref_key"] is first
        assert any("weak-referenceable" in record.message for record in caplog.records)
