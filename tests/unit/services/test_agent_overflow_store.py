"""C5 叶工具输出溢出仓：有界内存实现（``OverflowStore`` 协议）。

- ``write`` 返回自包含 handle（= key），``read`` 可取回；
- 未知 handle 抛 ``FileNotFoundError``（交由原生读工具转成引导文本）；
- 单条超上限抛 ``ValueError``（由 ``Spill(then=Truncate())`` 回落截断）；
- 总量超上限按写入序淘汰最旧，同 key 重写照覆盖处理。
"""

from __future__ import annotations

import pytest

from services.agent_service.overflow_store import (
    LEAF_OVERFLOW_MAX_ENTRY_BYTES,
    LEAF_OVERFLOW_MAX_TOTAL_BYTES,
    LeafOverflowStore,
)

pytestmark = pytest.mark.unit


class TestLeafOverflowStore:
    async def test_write_returns_key_and_read_roundtrips(self) -> None:
        store = LeafOverflowStore()

        handle = await store.write("run/call.0", b"payload")

        assert handle == "run/call.0"
        assert await store.read("run/call.0") == b"payload"

    async def test_unknown_handle_raises_file_not_found(self) -> None:
        store = LeafOverflowStore()

        with pytest.raises(FileNotFoundError, match="unknown overflow handle"):
            await store.read("missing")

    async def test_blank_key_is_rejected(self) -> None:
        store = LeafOverflowStore()

        with pytest.raises(ValueError, match="key must be non-empty"):
            await store.write("", b"payload")

    async def test_entry_over_limit_is_rejected(self) -> None:
        store = LeafOverflowStore(max_total_bytes=16, max_entry_bytes=8)

        with pytest.raises(ValueError, match="per-entry limit"):
            await store.write("big", b"0123456789")

        with pytest.raises(FileNotFoundError, match="unknown overflow handle"):
            await store.read("big")

    async def test_total_limit_evicts_oldest_first(self) -> None:
        store = LeafOverflowStore(max_total_bytes=8, max_entry_bytes=8)
        await store.write("a", b"aaaaaaaa")
        await store.write("b", b"bbbbbbbb")

        with pytest.raises(FileNotFoundError, match="unknown overflow handle"):
            await store.read("a")
        assert await store.read("b") == b"bbbbbbbb"

    async def test_overwrite_replaces_payload_without_double_counting(self) -> None:
        store = LeafOverflowStore(max_total_bytes=8, max_entry_bytes=8)
        await store.write("a", b"aaaaaaaa")
        await store.write("a", b"bbbb")

        assert await store.read("a") == b"bbbb"
        # 覆盖后总量只剩 4 字节，再写 4 字节不会淘汰 ``a``。
        await store.write("b", b"cccc")
        assert await store.read("a") == b"bbbb"
        assert await store.read("b") == b"cccc"

    def test_default_limits_are_eight_mib(self) -> None:
        assert LEAF_OVERFLOW_MAX_TOTAL_BYTES == 8 * 1024 * 1024
        assert LEAF_OVERFLOW_MAX_ENTRY_BYTES == 8 * 1024 * 1024

    def test_non_positive_or_inverted_limits_are_rejected(self) -> None:
        with pytest.raises(ValueError, match="max_total_bytes must be positive"):
            LeafOverflowStore(max_total_bytes=0)
        with pytest.raises(ValueError, match="no larger than max_total_bytes"):
            LeafOverflowStore(max_total_bytes=4, max_entry_bytes=8)
