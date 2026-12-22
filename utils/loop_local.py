"""Loop-local 缓存：把状态绑定到当前事件循环，避免跨循环复用同步原语（R11）。

D01-07 修复的泄漏机制：``asyncio`` 同步原语（Lock/Event/Queue/Semaphore）在首次
等待/争用时会写入 ``self._loop = loop`` 的**强**引用。若缓存用模块级
``WeakKeyDictionary[loop, value]`` 承载，则 ``value`` 反过来强引用 key(loop)，
形成 ``module._stores -> value -> value._loop -> loop`` 的**有根**强引用环，
弱引用永不失效，已关闭的 loop 永久泄漏。

修复后：映射改挂在 loop 自身属性 ``_astock_loop_local_map`` 上，环变成
``loop -> map -> value -> loop`` 的**孤环**，loop 一旦不可达即被循环 GC 回收。
不可挂载动态属性的 loop（slotted / 受限替身）回退模块级 ``WeakKeyDictionary``，
并在每次访问时清理 ``is_closed()`` 条目。
"""

import asyncio
import logging
import threading
import weakref
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

# loop 实例属性名：承载该 loop 的 loop-local 映射（loop 不可达时随孤环一起回收）
_LOOP_MAP_ATTR = "_astock_loop_local_map"

# 不可挂载动态属性的 loop 的回退存储
_stores: dict[str, weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any]] = {}
_fallback_store: dict[str, Any] = {}
# 已挂载映射的 loop（弱引用，不延长 loop 生命周期），供 clear_all_loop_locals 清理
_tracked_loops: weakref.WeakSet[asyncio.AbstractEventLoop] = weakref.WeakSet()
# per-key 锁：factory() 只在这些锁内执行，绝不在全局 _stores_lock 内执行，
# 避免 factory 回调重入 get_loop_local 时死锁（_stores_lock 不可重入）
_key_locks: dict[str, threading.Lock] = {}
# 守护 _stores / _fallback_store / _tracked_loops / _key_locks 的登记操作；
# 不得在持有本锁时等待 factory()，也不得在持有本锁时等待 per-key 锁
_stores_lock = threading.Lock()


def _get_store(key: str) -> weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any]:
    # 加锁原子化 get-or-create，避免并发首次访问同一 key 产生孤儿 store
    with _stores_lock:
        return _stores.setdefault(key, weakref.WeakKeyDictionary())


def _get_key_lock(key: str) -> threading.Lock:
    with _stores_lock:
        lock = _key_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _key_locks[key] = lock
        return lock


def _loop_mapping(loop: asyncio.AbstractEventLoop) -> dict[str, Any] | None:
    """返回挂在该 loop 上的 loop-local 映射；不可挂载时返回 None（调用方回退 _stores）。"""
    mapping = getattr(loop, _LOOP_MAP_ATTR, None)
    if isinstance(mapping, dict):
        return mapping
    untrackable = False
    with _stores_lock:
        mapping = getattr(loop, _LOOP_MAP_ATTR, None)
        if not isinstance(mapping, dict):
            try:
                setattr(loop, _LOOP_MAP_ATTR, {})
            except (AttributeError, TypeError):
                # slotted / 受限替身 loop：无法挂载自定义属性
                return None
            mapping = getattr(loop, _LOOP_MAP_ATTR, None)
            if not isinstance(mapping, dict):
                return None
            try:
                _tracked_loops.add(loop)
            except TypeError:
                untrackable = True
    if untrackable:
        # 不可弱引用的 loop 无法登记清理集合，其映射仍随 loop 自身回收；
        # 日志放在锁外，避免 logging handler 重入本模块时死锁
        try:
            logger.debug("[loop_local] loop %r is not weak-referenceable; skip tracking", type(loop))
        except (ValueError, OSError):
            pass
    return mapping


def _prune_closed_loop_entries() -> None:
    """清理回退 store 中已关闭 loop 的条目（调用方必须持有 `_stores_lock`）。

    回退 store 只在「loop 不可挂载自定义属性」时使用，缺少孤环回收路径，
    已关闭 loop 的条目会滞留在 store 中，需主动清理以免按 key 无界累积。
    """
    for store in _stores.values():
        for loop in list(store.keys()):
            # `is True` 而非真值判断：受限 loop 替身的 is_closed() 可能返回非 bool 真值对象
            if loop.is_closed() is True:
                store.pop(loop, None)


def get_loop_local(key: str, factory: Callable[[], Any], *, strict: bool = True) -> Any:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError as exc:
        if strict:
            raise RuntimeError(
                f"get_loop_local('{key}') called outside event loop in strict mode. "
                f"Callers must ensure they are inside an async context."
            ) from exc
        # strict=False: caller explicitly accepts fallback; log at DEBUG to avoid
        # noisy warnings and prevent ValueError during Python shutdown when log
        # streams are already closed (e.g. atexit handlers).
        try:
            logger.debug(
                "[loop_local] get_loop_local('%s') called outside event loop; using module-level fallback cache.",
                key,
            )
        except (ValueError, OSError):
            pass
        # factory() 仅在 per-key 锁内执行：并发首访同 key 仍只构造一次，
        # 但不占全局 _stores_lock，factory 回调重入 get_loop_local（其他 key）不会死锁
        with _get_key_lock(key):
            if key not in _fallback_store:
                _fallback_store[key] = factory()
            return _fallback_store[key]

    mapping = _loop_mapping(loop)
    if mapping is not None:
        # 同一 loop 只在其自身线程运行，映射访问天然单线程；factory() 不持任何锁
        try:
            return mapping[key]
        except KeyError:
            pass
        # setdefault 为单次原子 dict 操作（GIL），并发重复构造的实例直接丢弃
        return mapping.setdefault(key, factory())

    # 回退路径：不可挂载 loop。读写回退 store 一律在 _stores_lock 内，
    # factory() 只在 per-key 锁内、且不在 _stores_lock 内执行
    with _get_key_lock(key):
        store = _get_store(key)
        with _stores_lock:
            _prune_closed_loop_entries()
            try:
                return store[loop]
            except KeyError:
                pass
        value = factory()
        with _stores_lock:
            _prune_closed_loop_entries()
            return store.setdefault(loop, value)


def del_loop_local(key: str) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # 循环外：仅清 fallback，不触碰 loop 级条目
        with _stores_lock:
            _fallback_store.pop(key, None)
        return
    # 循环内：只清当前 loop 条目，绝不触碰 fallback（CON-11，R7 测试隔离语义）
    mapping = getattr(loop, _LOOP_MAP_ATTR, None)
    if isinstance(mapping, dict):
        mapping.pop(key, None)
    store = _stores.get(key)
    if store is not None:
        # 良性无锁单次原子 dict 操作（GIL 保证），无需加锁
        store.pop(loop, None)


def clear_all_loop_locals() -> None:
    # 与在途 get_loop_local 并发时，已取得 mapping/store 引用的调用方可能把实例写进
    # 已脱管的映射——该对象随引用释放被 GC，无泄漏、无跨测试污染，
    # 且 clear 仅用于测试隔离/停机路径，不与之并发，属可接受窗口（方案已知边界 m-3）。
    # _tracked_loops 只清条目内容、不清集合本身：集合只持弱引用（不延长 loop 生命周期），
    # 清空集合会让仍存活的 loop 失去追踪，导致下一次 clear 漏清其映射（R7 隔离缺口）。
    # _key_locks 亦不清空：清空会与持有该锁的线程产生两个锁对象，且锁本身不承载状态。
    with _stores_lock:
        loops = list(_tracked_loops)
        _stores.clear()
        _fallback_store.clear()
    for loop in loops:
        mapping = getattr(loop, _LOOP_MAP_ATTR, None)
        if isinstance(mapping, dict):
            mapping.clear()
