"""单测分片选择的纯函数（P3-CI-Unit-Suite-Shard-Required）。

CI 的 ``ci-checks``（Linux 4 分片）与 ``ci-checks-windows``（2 分片）以 matrix 并行执行
``tests/unit/``；``tests/unit/conftest.py`` 的 ``pytest_ignore_collect`` 借助本模块把不属于
当前分片的 ``test_*.py`` 排除出收集阶段。分片映射必须满足：

- **稳定**：同一 POSIX 相对路径在任意 runner / 任意运行下落到同一分片，便于复现；
- **完整且互斥**：所有分片并集覆盖全部测试文件，任一分片不会漏跑或重复执行同一文件；
- **显式失败**：环境变量半配置或取值非法时必须报错，禁止静默退化为「每个分片都跑全量」
  （那会让门禁看似并行、实际重复执行且失去分片收益）。

**耗时感知（P0-3）**：纯 ``blake2b(path) % count`` 不感知耗时，曾把三个最重的元测试文件
全部散列进同一个 Linux 分片（298s vs 159s）。现按静态权重表 ``_shard_weights.json``
（Top 30 慢文件，其余默认权重 1.0）对登记文件做确定性 **LPT**（Longest Processing Time
first，CircleCI / Buildkite / pytest-split 的通用均衡算法）贪心分配；未登记文件（新增或
轻量测试）仍按 ``blake2b`` 兜底——新增文件因此不会改变既有文件的落点，无需重算权重表。
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

#: 当前分片下标（0 起）。与 ``UNIT_TEST_SHARD_COUNT`` 必须同时设置。
SHARD_INDEX_ENV = "UNIT_TEST_SHARD_INDEX"
#: 分片总数。
SHARD_COUNT_ENV = "UNIT_TEST_SHARD_COUNT"

#: 静态耗时权重表（相对 ``tests/unit`` 的 POSIX 路径 → 秒）。
WEIGHTS_PATH = Path(__file__).with_name("_shard_weights.json")

#: 未登记文件的兜底权重（LPT 只对登记文件生效，此值仅用于文档与测试断言）。
DEFAULT_WEIGHT = 1.0


def parse_shard_env(env: Mapping[str, str] | None = None) -> tuple[int, int] | None:
    """解析分片环境变量。

    两者均未设置时返回 ``None``（分片未启用，按全量执行）；只设置其中一个、取值非整数、
    分片总数为 0 或下标越界时抛出 ``ValueError``。
    """
    values = os.environ if env is None else env
    raw_index = values.get(SHARD_INDEX_ENV)
    raw_count = values.get(SHARD_COUNT_ENV)
    if raw_index is None and raw_count is None:
        return None
    if raw_index is None or raw_count is None:
        raise ValueError(f"{SHARD_INDEX_ENV} 与 {SHARD_COUNT_ENV} 必须同时设置")
    try:
        index = int(raw_index)
        count = int(raw_count)
    except ValueError as exc:
        raise ValueError(f"分片参数必须为整数：index={raw_index!r}, count={raw_count!r}") from exc
    if count < 1:
        raise ValueError(f"{SHARD_COUNT_ENV} 必须 >= 1，实际 {count}")
    if not 0 <= index < count:
        raise ValueError(f"{SHARD_INDEX_ENV} 必须位于 [0, {count})，实际 {index}")
    return index, count


def _normalize(relative_path: str) -> str:
    """归一为 POSIX 相对路径（Windows 调用方可能传反斜杠）。"""
    return relative_path.replace("\\", "/")


def _hash_bucket(relative_path: str, count: int) -> int:
    digest = hashlib.blake2b(relative_path.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") % count


@lru_cache(maxsize=4)
def load_shard_weights(path: Path) -> tuple[tuple[str, float], ...]:
    """读取静态权重表，返回按「权重降序 + 路径升序」稳定的 ``(相对路径, 权重)`` 序列。

    显式失败：文件缺失 / JSON 非法 / ``weights`` 缺失或为空 / 键非字符串 / 权重非正数时
    抛 ``ValueError``。静默退回「全部 1.0」会把耗时感知悄悄降级回纯哈希分片，与意图相反。
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"分片权重表不可用 {path}（{type(exc).__name__}: {exc}）") from exc
    weights = raw.get("weights") if isinstance(raw, dict) else None
    if not isinstance(weights, dict) or not weights:
        raise ValueError(f"分片权重表缺少非空 weights 映射：{path}")
    parsed: list[tuple[str, float]] = []
    for relative_path, weight in weights.items():
        if not isinstance(relative_path, str) or not relative_path.endswith(".py"):
            raise ValueError(f"分片权重表的键必须是 .py 相对路径：{relative_path!r}")
        if isinstance(weight, bool) or not isinstance(weight, int | float) or weight <= 0:
            raise ValueError(f"分片权重必须为正数：{relative_path!r} → {weight!r}")
        parsed.append((_normalize(relative_path), float(weight)))
    return tuple(sorted(parsed, key=lambda item: (-item[1], item[0])))


@lru_cache(maxsize=8)
def lpt_assignment(weights_path: Path, count: int) -> Mapping[str, int]:
    """按 LPT 把权重表登记文件分配到 ``[0, count)``，返回只读映射。

    先按耗时降序、再按路径升序处理（确定性），每个文件放入当前累计权重最小的分片
    （并列取下标最小者），使各分片的登记权重之和尽量接近。
    """
    if count < 1:
        raise ValueError(f"分片总数必须 >= 1，实际 {count}")
    buckets = [0.0] * count
    assignment: dict[str, int] = {}
    for relative_path, weight in load_shard_weights(weights_path):
        index = min(range(count), key=lambda i: (buckets[i], i))
        assignment[relative_path] = index
        buckets[index] += weight
    return MappingProxyType(assignment)


def shard_bucket(relative_path: str, count: int, weights_path: Path | None = None) -> int:
    """按 POSIX 相对路径稳定映射到 ``[0, count)`` 分片。

    权重表登记的慢文件按 LPT 落点；未登记文件按 ``blake2b`` 兜底。
    """
    if count < 1:
        raise ValueError(f"分片总数必须 >= 1，实际 {count}")
    normalized = _normalize(relative_path)
    assignment = lpt_assignment(WEIGHTS_PATH if weights_path is None else weights_path, count)
    registered = assignment.get(normalized)
    if registered is not None:
        return registered
    return _hash_bucket(normalized, count)
