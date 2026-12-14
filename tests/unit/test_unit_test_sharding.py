"""单测分片选择契约（P3-CI-Unit-Suite-Shard-Required / P0-3 耗时感知分片）。

守护 ``tests/unit/_unit_test_sharding.py`` 与 ``tests/unit/conftest.py`` 的分片钩子：
环境变量解析必须显式失败、分片映射必须稳定且完整互斥、钩子必须只过滤测试文件；
P0-3 起附加耗时感知（LPT + 静态权重表）的均衡与 fail-closed 契约。
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

import tests.unit.conftest as unit_conftest
from tests.unit._unit_test_sharding import (
    SHARD_COUNT_ENV,
    SHARD_INDEX_ENV,
    WEIGHTS_PATH,
    load_shard_weights,
    lpt_assignment,
    parse_shard_env,
    shard_bucket,
)

pytestmark = pytest.mark.unit

UNIT_DIR = Path(__file__).resolve().parent


def test_sharding_disabled_without_env() -> None:
    assert parse_shard_env({}) is None


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({SHARD_INDEX_ENV: "0"}, "必须同时设置"),
        ({SHARD_COUNT_ENV: "4"}, "必须同时设置"),
        ({SHARD_INDEX_ENV: "0", SHARD_COUNT_ENV: "four"}, "必须为整数"),
        ({SHARD_INDEX_ENV: "4", SHARD_COUNT_ENV: "4"}, "必须位于"),
        ({SHARD_INDEX_ENV: "-1", SHARD_COUNT_ENV: "4"}, "必须位于"),
        ({SHARD_INDEX_ENV: "0", SHARD_COUNT_ENV: "0"}, ">= 1"),
    ],
)
def test_invalid_shard_env_is_rejected(env: dict[str, str], expected: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        parse_shard_env(env)
    assert expected in str(excinfo.value), "半配置/非法分片参数必须给出可定位的显式错误"


def test_shard_bucket_is_stable_and_in_range() -> None:
    relative = "test_example.py"
    assert shard_bucket(relative, 4) == shard_bucket(relative, 4)
    for count in (1, 2, 3, 4, 7):
        assert 0 <= shard_bucket(relative, count) < count


def test_shards_partition_real_unit_test_files() -> None:
    files = sorted(path.relative_to(UNIT_DIR).as_posix() for path in UNIT_DIR.rglob("test_*.py"))
    assert len(files) > 100, "单测文件数量异常，分片契约应针对真实目录断言"
    for count in (2, 3, 4):
        buckets = Counter(shard_bucket(relative, count) for relative in files)
        assert set(buckets) == set(range(count)), f"{count} 分片存在空分片"
        mean = len(files) / count
        assert min(buckets.values()) >= mean * 0.4, f"{count} 分片分布过度倾斜: {buckets}"


def _hook(monkeypatch: pytest.MonkeyPatch, file_path: Path, index: int, count: int) -> bool | None:
    monkeypatch.setenv(SHARD_INDEX_ENV, str(index))
    monkeypatch.setenv(SHARD_COUNT_ENV, str(count))
    return unit_conftest.pytest_ignore_collect(file_path, config=None)


def test_hook_selects_only_own_shard_and_ignores_non_test_files(monkeypatch: pytest.MonkeyPatch) -> None:
    test_file = Path(__file__)
    relative = test_file.resolve().relative_to(UNIT_DIR).as_posix()
    own = shard_bucket(relative, 4)

    assert _hook(monkeypatch, test_file, own, 4) is False, "本分片测试文件必须被收集"
    assert _hook(monkeypatch, test_file, (own + 1) % 4, 4) is True, "他分片测试文件必须被排除"
    assert _hook(monkeypatch, UNIT_DIR / "conftest.py", own, 4) is None, "conftest 不得被分片过滤"
    assert _hook(monkeypatch, UNIT_DIR / "_unit_test_sharding.py", own, 4) is None, "辅助模块不得被分片过滤"


def test_hook_without_env_does_not_interfere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SHARD_INDEX_ENV, raising=False)
    monkeypatch.delenv(SHARD_COUNT_ENV, raising=False)
    assert unit_conftest.pytest_ignore_collect(Path(__file__), config=None) is None


# ---------------------------------------------------------------------------
# P0-3：耗时感知分片（静态权重表 + 确定性 LPT）
# ---------------------------------------------------------------------------


def test_weight_table_entries_exist_and_sorted() -> None:
    """权重表登记的相对路径必须真实存在（防残留/改名），且按权重降序稳定排列。"""
    weights = load_shard_weights(WEIGHTS_PATH)

    assert len(weights) >= 20, "权重表应覆盖 Top 慢文件，数量异常说明文件被清空"
    missing = [relative for relative, _ in weights if not (UNIT_DIR / relative).is_file()]
    assert missing == [], f"权重表登记了不存在的测试文件: {missing}"
    assert list(weights) == sorted(weights, key=lambda item: (-item[1], item[0]))


def test_lpt_balances_registered_weight_across_shards() -> None:
    """登记文件按耗时 LPT 分配：各分片登记权重之和接近、无空分片（避免重文件聚堆）。

    阈值 1.35 对应「单个最重文件已超过单分片均摊值」的现实（320s / 4 ≈ 271s）：此时
    LPT 只能把该文件独占一片、其余片均摊，极差受单个文件上界约束（LPT 上界 4/3·OPT）。
    """
    weights = dict(load_shard_weights(WEIGHTS_PATH))

    for count in (2, 4):
        assignment = lpt_assignment(WEIGHTS_PATH, count)
        assert set(assignment.values()) == set(range(count)), f"{count} 分片存在空分片"
        sums = [0.0] * count
        for relative, index in assignment.items():
            sums[index] += weights[relative]
        assert max(sums) / min(sums) <= 1.35, f"{count} 分片登记权重失衡: {[round(value, 1) for value in sums]}"


def test_heaviest_files_spread_across_shards() -> None:
    """最重的 4 个登记文件必须落在 4 个不同分片（纯哈希曾把元测试全部散进同一分片）。"""
    heaviest = [relative for relative, _ in load_shard_weights(WEIGHTS_PATH)[:4]]

    assert {shard_bucket(relative, 4) for relative in heaviest} == {0, 1, 2, 3}


def test_shards_cover_all_unit_test_files_without_overlap() -> None:
    """分片并集 == 全集且互斥：每个测试文件恰好落一个分片，不存在漏跑或重复。"""
    files = sorted(path.relative_to(UNIT_DIR).as_posix() for path in UNIT_DIR.rglob("test_*.py"))

    for count in (1, 2, 3, 4, 7):
        buckets: dict[int, list[str]] = {index: [] for index in range(count)}
        for relative in files:
            buckets[shard_bucket(relative, count)].append(relative)
        flattened = sorted(relative for members in buckets.values() for relative in members)
        assert flattened == files, f"{count} 分片并集与全集不一致（漏跑或重复）"


@pytest.mark.parametrize(
    "payload",
    [
        "{}",
        '{"weights": {}}',
        '{"weights": {"test_a.py": 0}}',
        '{"weights": {"test_a.py": -1.5}}',
        '{"weights": {"test_a.py": "slow"}}',
        '{"weights": {"test_a.py": true}}',
        '{"weights": {"not_python": 1}}',
        "not json",
    ],
)
def test_invalid_weight_table_fails_closed(tmp_path: Path, payload: str) -> None:
    """权重表损坏必须显式失败，禁止静默退回平均权重让耗时感知失效。"""
    path = tmp_path / "_shard_weights.json"
    path.write_text(payload, encoding="utf-8")

    with pytest.raises(ValueError, match="分片权重"):
        load_shard_weights(path)


def test_missing_weight_table_fails_closed(tmp_path: Path) -> None:
    """权重表缺失同样显式失败（fail-closed），不降级为纯哈希分片。"""
    with pytest.raises(ValueError, match="分片权重表不可用"):
        load_shard_weights(tmp_path / "absent_weights.json")
