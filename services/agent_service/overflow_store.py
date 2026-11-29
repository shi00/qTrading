"""叶工具输出溢出仓（C5）：原生 ``OverflowStore`` 的有界内存实现。

生产消费方：:func:`services.agent_service.capability_wiring.build_leaf_request_capabilities`
为每次叶运行新建实例并装入原生 ``ToolOutputLimits``。超阈值工具结果先落本仓
（``Spill``），模型经原生 ``read_tool_result`` / ``grep_tool_result`` 按需取回；
仓写失败（含单条超上限）由 ``Spill(then=Truncate())`` 回落截断，不阻断运行。

不在本模块：持久化落库（跨运行留存属记忆能力，见 C3）、工具结果裁剪策略。
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Final

__all__ = [
    "LEAF_OVERFLOW_MAX_ENTRY_BYTES",
    "LEAF_OVERFLOW_MAX_TOTAL_BYTES",
    "LeafOverflowStore",
]

#: 单叶溢出仓总量上限（8 MiB）：超限按写入序淘汰最旧。
LEAF_OVERFLOW_MAX_TOTAL_BYTES: Final[int] = 8 * 1024 * 1024
#: 单条载荷上限（8 MiB）：超限直接拒绝，交由 ``Spill.then`` 回落截断。
LEAF_OVERFLOW_MAX_ENTRY_BYTES: Final[int] = 8 * 1024 * 1024


class LeafOverflowStore:
    """单叶有界内存溢出仓（原生 ``OverflowStore`` 协议实现）。

    - 总量上限 ``max_total_bytes``，超限按写入序淘汰最旧条目；
    - 单条超 ``max_entry_bytes`` 直接抛 ``ValueError``，不把超大载荷整块驻留
      内存，也保证 ``Spill(then=Truncate())`` 能回落截断；
    - handle 即 key（自包含）；同 key 重写按覆盖处理（持久执行的恢复重放语义）；
    - ``write`` / ``read`` 无 await 段，事件循环内调用天然原子，无需额外锁。
    """

    def __init__(
        self,
        *,
        max_total_bytes: int = LEAF_OVERFLOW_MAX_TOTAL_BYTES,
        max_entry_bytes: int = LEAF_OVERFLOW_MAX_ENTRY_BYTES,
    ) -> None:
        if max_total_bytes < 1:
            raise ValueError("max_total_bytes must be positive")
        if max_entry_bytes < 1 or max_entry_bytes > max_total_bytes:
            raise ValueError("max_entry_bytes must be positive and no larger than max_total_bytes")
        self._max_total_bytes = max_total_bytes
        self._max_entry_bytes = max_entry_bytes
        self._entries: OrderedDict[str, bytes] = OrderedDict()
        self._total_bytes = 0

    async def write(self, key: str, data: bytes) -> str:
        """写入 ``data`` 并返回 handle（即 ``key``）；超限按最旧淘汰。"""

        if not isinstance(key, str) or not key:
            raise ValueError("overflow key must be non-empty text")
        if len(data) > self._max_entry_bytes:
            raise ValueError("overflow payload exceeds per-entry limit")
        previous = self._entries.pop(key, None)
        if previous is not None:
            self._total_bytes -= len(previous)
        self._entries[key] = data
        self._total_bytes += len(data)
        while self._total_bytes > self._max_total_bytes:
            _evicted_key, evicted = self._entries.popitem(last=False)
            self._total_bytes -= len(evicted)
        return key

    async def read(self, handle: str) -> bytes:
        """按 handle 取回载荷；未知 handle 抛 ``FileNotFoundError``。"""

        try:
            return self._entries[handle]
        except KeyError:
            raise FileNotFoundError(f"unknown overflow handle: {handle}") from None
