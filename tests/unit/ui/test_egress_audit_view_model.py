# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
# 本文件含 mock/monkey-patch 模式，pyright 无法验证替身与生产类型兼容性，
# 统一在此文件局部禁用相关告警，测试行为由测试用例本身验证。

"""ui/viewmodels/egress_audit_view_model.py 单测 (SEC-03 数据出口面板 + D8-07).

覆盖：
1. load_aggregates 成功：分档聚合 → 行元组（按总次数降序）+ 会话分档 + loaded=True
2. 空聚合 → 空行元组 + loaded=True + degraded=False
3. 读取降级（损坏行/IO 错误）→ loaded=True 且 degraded=True（不得伪装为空/零）
4. 聚合读取异常 → load_error=True（不得伪装为「暂无外发记录」）
5. R2：asyncio.CancelledError 必须传播
6. _to_rows 排序与分档字段透传
7. state 行容器不可变：初始/成功/异常均为 tuple
8. 重新加载生成新快照，不改变已持有的旧快照
"""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock

import pytest

from ui.viewmodels.egress_audit_view_model import EgressAggRow, EgressAuditViewModel, _to_rows
from utils.egress_audit import EgressAggregate, EgressAudit, EgressScanResult, EgressSessionBreakdown
from utils.time_utils import get_now

pytestmark = pytest.mark.unit


def _make_vm() -> EgressAuditViewModel:
    return EgressAuditViewModel()


def _scan_result(
    today: dict[str, EgressAggregate] | None = None,
    month: dict[str, EgressAggregate] | None = None,
    *,
    degraded: bool = False,
    io_error: bool = False,
    corrupt_lines: int = 0,
) -> EgressScanResult:
    return EgressScanResult(
        today=today or {},
        month=month or {},
        degraded=degraded,
        io_error=io_error,
        corrupt_lines=corrupt_lines,
    )


def _breakdown(sent: int = 0, unsent: int = 0, unconfirmed: int = 0) -> EgressSessionBreakdown:
    return EgressSessionBreakdown(sent=sent, unsent=unsent, unconfirmed=unconfirmed)


def _assert_immutable_rows(rows: object) -> None:
    """断言行容器为 tuple，且不存在 append/clear 原地修改通道。"""
    assert isinstance(rows, tuple)
    for method in ("append", "clear"):
        assert not hasattr(rows, method), f"行容器不应暴露原地修改方法 {method}"
        with pytest.raises(AttributeError) as exc_info:
            getattr(rows, method)
        # 异常消息需指名缺失的方法，并表明行容器仍是不可变的 tuple
        assert method in str(exc_info.value)
        assert "tuple" in str(exc_info.value)


class TestLoadAggregates:
    def test_initial_state_rows_are_immutable_tuples(self) -> None:
        vm = _make_vm()

        assert vm.state.loaded is False
        assert vm.state.today_rows == ()
        assert vm.state.month_rows == ()
        _assert_immutable_rows(vm.state.today_rows)
        _assert_immutable_rows(vm.state.month_rows)

    @pytest.mark.asyncio
    async def test_success_populates_rows_and_session_breakdown(self, monkeypatch) -> None:
        audit = EgressAudit()
        monkeypatch.setattr(
            audit,
            "get_aggregates",
            AsyncMock(
                return_value=_scan_result(
                    {
                        "llm:deepseek/deepseek-v4-flash": EgressAggregate(
                            sent_count=3, unconfirmed_count=1, payload_size_bytes=300
                        ),
                        "llm:qwen/qwen-max": EgressAggregate(sent_count=1, payload_size_bytes=50),
                    },
                    {"llm:deepseek/deepseek-v4-flash": EgressAggregate(sent_count=5, payload_size_bytes=900)},
                )
            ),
        )
        monkeypatch.setattr(audit, "get_session_breakdown", lambda: _breakdown(sent=7, unsent=1, unconfirmed=2))

        vm = _make_vm()
        await vm.load_aggregates()

        assert vm.state.loaded is True
        assert vm.state.degraded is False
        assert vm.state.load_error is False
        assert (vm.state.session_sent, vm.state.session_unsent, vm.state.session_unconfirmed) == (7, 1, 2)
        # 今日按总次数降序：deepseek(4) 在前，qwen(1) 在后
        assert [r.destination for r in vm.state.today_rows] == [
            "llm:deepseek/deepseek-v4-flash",
            "llm:qwen/qwen-max",
        ]
        assert vm.state.today_rows[0].sent_count == 3
        assert vm.state.today_rows[0].unconfirmed_count == 1
        assert vm.state.today_rows[0].payload_size_bytes == 300
        assert [r.destination for r in vm.state.month_rows] == ["llm:deepseek/deepseek-v4-flash"]
        assert vm.state.month_rows[0].payload_size_bytes == 900
        _assert_immutable_rows(vm.state.today_rows)
        _assert_immutable_rows(vm.state.month_rows)

    @pytest.mark.asyncio
    async def test_reload_keeps_previous_snapshot_unchanged(self, monkeypatch) -> None:
        audit = EgressAudit()
        get_aggregates = AsyncMock(
            return_value=_scan_result(
                {
                    "llm:a/a": EgressAggregate(sent_count=2, payload_size_bytes=20),
                    "llm:b/b": EgressAggregate(sent_count=5, payload_size_bytes=50),
                },
                {"llm:a/a": EgressAggregate(sent_count=3, payload_size_bytes=30)},
            )
        )
        monkeypatch.setattr(audit, "get_aggregates", get_aggregates)
        monkeypatch.setattr(audit, "get_session_breakdown", lambda: _breakdown(sent=2))

        vm = _make_vm()
        await vm.load_aggregates()
        previous_state = vm.state
        previous_today = previous_state.today_rows
        previous_month = previous_state.month_rows

        assert [r.destination for r in previous_today] == ["llm:b/b", "llm:a/a"]
        assert [r.destination for r in previous_month] == ["llm:a/a"]

        get_aggregates.return_value = _scan_result(
            {"llm:c/c": EgressAggregate(sent_count=9, payload_size_bytes=900)},
            {"llm:c/c": EgressAggregate(sent_count=9, payload_size_bytes=900)},
        )
        await vm.load_aggregates()

        assert vm.state is not previous_state
        assert [r.destination for r in vm.state.today_rows] == ["llm:c/c"]
        assert [r.destination for r in vm.state.month_rows] == ["llm:c/c"]
        # 旧快照保留原内容，且不与新快照共享行容器
        assert previous_state.today_rows == previous_today
        assert previous_state.month_rows == previous_month
        assert previous_state.today_rows is not vm.state.today_rows
        assert previous_state.month_rows is not vm.state.month_rows

    @pytest.mark.asyncio
    async def test_empty_aggregates_sets_loaded_true(self, monkeypatch) -> None:
        audit = EgressAudit()
        monkeypatch.setattr(audit, "get_aggregates", AsyncMock(return_value=_scan_result()))
        monkeypatch.setattr(audit, "get_session_breakdown", lambda: _breakdown())

        vm = _make_vm()
        await vm.load_aggregates()

        assert vm.state.loaded is True
        assert vm.state.degraded is False
        assert vm.state.today_rows == ()
        assert vm.state.month_rows == ()
        assert (vm.state.session_sent, vm.state.session_unsent, vm.state.session_unconfirmed) == (0, 0, 0)
        _assert_immutable_rows(vm.state.today_rows)
        _assert_immutable_rows(vm.state.month_rows)

    @pytest.mark.asyncio
    async def test_degraded_scan_sets_degraded_true(self, monkeypatch) -> None:
        """D8-07/R21：读取不完整必须显式 degraded，禁止 UI 渲染为「暂无外发记录」。"""
        audit = EgressAudit()
        monkeypatch.setattr(
            audit,
            "get_aggregates",
            AsyncMock(return_value=_scan_result({}, {}, degraded=True, io_error=True)),
        )
        monkeypatch.setattr(audit, "get_session_breakdown", lambda: _breakdown())

        vm = _make_vm()
        await vm.load_aggregates()

        assert vm.state.loaded is True
        assert vm.state.degraded is True
        assert vm.state.io_error is True
        assert vm.state.corrupt_lines == 0
        assert vm.state.today_rows == ()

    @pytest.mark.asyncio
    async def test_corrupt_lines_reported(self, monkeypatch) -> None:
        audit = EgressAudit()
        monkeypatch.setattr(
            audit,
            "get_aggregates",
            AsyncMock(return_value=_scan_result({}, {}, degraded=True, corrupt_lines=3)),
        )
        monkeypatch.setattr(audit, "get_session_breakdown", lambda: _breakdown())

        vm = _make_vm()
        await vm.load_aggregates()

        assert vm.state.loaded is True
        assert vm.state.degraded is True
        assert vm.state.corrupt_lines == 3
        assert vm.state.io_error is False

    @pytest.mark.asyncio
    async def test_mixed_corrupt_lines_keep_valid_rows_loaded(self, monkeypatch, tmp_path) -> None:
        """真实扫描器：文件混杂合法非对象行时仍展示有效行，loaded=True + degraded=True（D8-07）。"""
        audit = EgressAudit()
        path = tmp_path / "egress_audit.jsonl"
        ts = get_now().date().isoformat()
        valid = json.dumps(
            {
                "timestamp": f"{ts}T00:00:00",
                "destination": "llm:ok/ok",
                "payload_size_bytes": 7,
                "status": "sent",
            }
        )
        path.write_text("\n".join(["[]", "null", valid, "123", '"a string"', valid]) + "\n", encoding="utf-8")
        monkeypatch.setattr(audit, "_file_path", lambda: str(path))

        vm = _make_vm()
        await vm.load_aggregates()

        # 跳过损坏行 ≠ 整体读取失败：loaded=True 且有效聚合保留，同时显式 degraded
        assert vm.state.loaded is True
        assert vm.state.degraded is True
        assert [(r.destination, r.sent_count, r.payload_size_bytes) for r in vm.state.today_rows] == [
            ("llm:ok/ok", 2, 14),
        ]
        assert [(r.destination, r.sent_count, r.payload_size_bytes) for r in vm.state.month_rows] == [
            ("llm:ok/ok", 2, 14),
        ]

    @pytest.mark.asyncio
    async def test_exception_sets_load_error(self, monkeypatch, caplog):
        audit = EgressAudit()
        monkeypatch.setattr(
            audit,
            "get_aggregates",
            AsyncMock(side_effect=OSError("jsonl unreadable: C:\\Users\\secret\\egress.jsonl")),
        )

        vm = _make_vm()

        with caplog.at_level(logging.DEBUG, logger="ui.viewmodels.egress_audit_view_model"):
            await vm.load_aggregates()  # 不抛异常

        assert vm.state.loaded is False
        assert vm.state.load_error is True
        assert vm.state.today_rows == ()
        assert vm.state.month_rows == ()
        assert vm.state.session_sent == 0
        _assert_immutable_rows(vm.state.today_rows)
        _assert_immutable_rows(vm.state.month_rows)
        # R9: debug 日志中的异常消息经 DataSanitizer 脱敏, 原始路径不泄露
        assert "C:\\Users\\secret" not in caplog.text
        assert "<PATH>" in caplog.text

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self, monkeypatch) -> None:
        audit = EgressAudit()
        monkeypatch.setattr(
            audit,
            "get_aggregates",
            AsyncMock(side_effect=asyncio.CancelledError()),
        )

        vm = _make_vm()
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await vm.load_aggregates()  # R2: 必须传播
        assert excinfo.type is asyncio.CancelledError


class TestToRows:
    def test_sort_by_total_count_desc(self) -> None:
        rows = _to_rows(
            {
                "llm:a/a": EgressAggregate(sent_count=1, payload_size_bytes=10),
                "llm:b/b": EgressAggregate(sent_count=4, unconfirmed_count=1, payload_size_bytes=50),
            }
        )
        assert [r.destination for r in rows] == ["llm:b/b", "llm:a/a"]

    def test_tier_counts_preserved(self) -> None:
        rows = _to_rows(
            {
                "llm:a/a": EgressAggregate(
                    sent_count=2,
                    unsent_count=1,
                    unconfirmed_count=3,
                    legacy_unknown_count=4,
                    payload_size_bytes=100,
                )
            }
        )
        row = rows[0]
        assert (row.sent_count, row.unsent_count, row.unconfirmed_count, row.legacy_unknown_count) == (2, 1, 3, 4)
        assert row.payload_size_bytes == 100
        assert row.total_count == 10

    def test_empty_map(self) -> None:
        assert _to_rows({}) == ()
        _assert_immutable_rows(_to_rows({}))

    def test_returns_tuple(self) -> None:
        rows = _to_rows({"llm:a/a": EgressAggregate(sent_count=1, payload_size_bytes=10)})
        assert isinstance(rows, tuple)
        _assert_immutable_rows(rows)

    def test_row_is_frozen(self) -> None:
        import dataclasses

        row = _to_rows({"llm:a/a": EgressAggregate(sent_count=1, payload_size_bytes=10)})[0]
        with pytest.raises(dataclasses.FrozenInstanceError) as exc_info:
            setattr(row, "sent_count", 2)  # noqa: B010  # 验证 frozen dataclass 拒绝赋值
        assert "sent_count" in str(exc_info.value)
        assert row.sent_count == 1


class TestEgressAggRowShape:
    def test_total_count_sums_all_tiers(self) -> None:
        row = EgressAggRow(
            destination="llm:a/a",
            sent_count=1,
            unsent_count=2,
            unconfirmed_count=3,
            legacy_unknown_count=4,
            payload_size_bytes=10,
        )
        assert row.total_count == 10
