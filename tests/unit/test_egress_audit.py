"""utils/egress_audit.py 单测 (SEC-03 数据出口集中审计).

覆盖 (design §4 + D8-07):
1. record 字段构造 / JSONL 落盘格式
2. 今日/本月聚合 = 文件唯一事实源, 无双重计数 (多条 record 后聚合 = 文件全量)
3. 会话计数只计确认成功 (sent), 未出站/未确证分档单列
4. 聚合按 status 分档: sent / 未出站 / 出站未确证 / 存量无 status 兼容
5. 文件不存在 = 合法零记录; OSError/损坏行 = 显式 degraded, 不伪装为零
6. 落盘失败降级 (会话计数仍 +1, 聚合低估, 不抛异常)
7. 单例重置 (会话计数/缓冲清空; 落盘路径 override 保留)
8. 并发追加无交错 (单例写锁)
9. recent(N) 缓冲 maxlen 截断
10. add_listener 订阅/退订 + 回调隔离
"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from utils.egress_audit import EgressAudit, EgressRecord, destination_host_from_url
from utils.time_utils import get_now

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _tmp_egress_path(tmp_path, monkeypatch):
    """把 EgressAudit 落盘路径注入临时目录 (须在 reset 后、首次 record 前)."""
    EgressAudit._configure_for_tests(str(tmp_path / "egress_audit.jsonl"))
    yield tmp_path


# ============================================================================
# record 字段与 JSONL 落盘格式
# ============================================================================


class TestRecordAndJsonl:
    async def test_record_writes_jsonl_line(self, _tmp_egress_path) -> None:
        await EgressAudit().record(
            destination="llm:deepseek/deepseek-chat",
            category="analysis",
            item_count=2,
            payload_size_bytes=1200,
        )

        lines = (_tmp_egress_path / "egress_audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        obj = json.loads(lines[0])
        assert obj["destination"] == "llm:deepseek/deepseek-chat"
        assert obj["category"] == "analysis"
        assert obj["item_count"] == 2
        assert obj["payload_size_bytes"] == 1200
        assert obj["status"] == "sent"
        assert obj["timestamp"]  # ISO 字符串

    async def test_record_status_failed(self, _tmp_egress_path) -> None:
        await EgressAudit().record(
            destination="llm:qwen/qwen-max",
            category="news",
            item_count=1,
            payload_size_bytes=500,
            status="failed",
        )
        lines = (_tmp_egress_path / "egress_audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
        assert json.loads(lines[0])["status"] == "failed"

    async def test_record_status_cancelled_with_error_category(self, _tmp_egress_path) -> None:
        """D8-04：取消尝试按 ``cancelled`` 终态落盘（不伪报 sent），分类码可追溯。"""
        await EgressAudit().record(
            destination="llm:deepseek/deepseek-chat",
            category="analysis",
            item_count=1,
            payload_size_bytes=18,
            status="cancelled",
            error_category="cancelled",
        )
        line = (_tmp_egress_path / "egress_audit.jsonl").read_text(encoding="utf-8").strip()
        obj = json.loads(line)
        assert obj["status"] == "cancelled"
        assert obj["error_category"] == "cancelled"

    async def test_record_increments_session_count(self, _tmp_egress_path) -> None:
        audit = EgressAudit()
        assert audit.get_session_egress_count() == 0
        await audit.record(destination="llm:a/b", category="analysis", item_count=1, payload_size_bytes=10)
        await audit.record(destination="llm:a/b", category="analysis", item_count=1, payload_size_bytes=10)
        assert audit.get_session_egress_count() == 2


# ============================================================================
# 会话计数语义：只有确认成功（sent）计入「外发次数」
# ============================================================================


class TestSessionCountSemantics:
    async def test_session_count_only_confirmed_sent(self, _tmp_egress_path) -> None:
        """D8-07: failed/cancelled 不混入「外发次数」；未确证出站单列（R21）。"""
        audit = EgressAudit()
        await audit.record(destination="llm:a/b", category="analysis", item_count=1, payload_size_bytes=10)
        await audit.record(
            destination="llm:a/b",
            category="analysis",
            item_count=1,
            payload_size_bytes=10,
            status="failed",
            error_category="timeout",
        )
        await audit.record(
            destination="llm:a/b",
            category="analysis",
            item_count=1,
            payload_size_bytes=10,
            status="cancelled",
            error_category="cancelled",
        )

        assert audit.get_session_egress_count() == 1
        breakdown = audit.get_session_breakdown()
        assert (breakdown.sent, breakdown.unsent, breakdown.unconfirmed) == (1, 0, 2)

    async def test_session_unsent_bucket_for_explicit_local_block(self, _tmp_egress_path) -> None:
        """仅显式本地拦截分类码计入「未出站」；其余 failed 保守归入「未确证」。"""
        audit = EgressAudit()
        await audit.record(
            destination="llm:a/b",
            category="analysis",
            item_count=1,
            payload_size_bytes=10,
            status="failed",
            error_category="local_blocked",
        )
        breakdown = audit.get_session_breakdown()
        assert (breakdown.sent, breakdown.unsent, breakdown.unconfirmed) == (0, 1, 0)
        assert audit.get_session_egress_count() == 0


# ============================================================================
# 聚合 = 文件唯一事实源, 无双重计数 + status 分档
# ============================================================================


def _write_jsonl(path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestAggregatesNoDoubleCount:
    async def test_aggregates_match_jsonl_file(self, _tmp_egress_path) -> None:
        audit = EgressAudit()
        # 同一目的地多条记录: 聚合 count/bytes 应为文件全量, 不叠加内存 deque (无双计)
        for _ in range(3):
            await audit.record(
                destination="llm:deepseek/deepseek-chat", category="analysis", item_count=1, payload_size_bytes=100
            )
        await audit.record(destination="llm:qwen/qwen-max", category="news", item_count=1, payload_size_bytes=50)

        result = await audit.get_aggregates()
        assert result.degraded is False
        deepseek = result.today["llm:deepseek/deepseek-chat"]
        assert (deepseek.sent_count, deepseek.payload_size_bytes) == (3, 300)
        assert (result.today["llm:qwen/qwen-max"].sent_count, result.today["llm:qwen/qwen-max"].payload_size_bytes) == (
            1,
            50,
        )
        assert result.month["llm:deepseek/deepseek-chat"].sent_count == 3

    async def test_aggregates_empty_when_no_file(self, _tmp_egress_path) -> None:
        """文件尚未创建 = 合法零记录（非 degraded）。"""
        result = await EgressAudit().get_aggregates()
        assert result.today == {}
        assert result.month == {}
        assert result.degraded is False
        assert result.io_error is False
        assert result.corrupt_lines == 0

    async def test_aggregates_ignore_corrupt_lines(self, _tmp_egress_path) -> None:
        path = _tmp_egress_path / "egress_audit.jsonl"
        ts = get_now().date().isoformat()  # 须为今天 (CST get_now, 与生产 today 前缀一致)
        _write_jsonl(
            path,
            [
                json.dumps({"timestamp": f"{ts}T00:00:00", "destination": "llm:ok/ok", "status": "sent"}),
                "not-json-line",
            ],
        )
        result = await EgressAudit().get_aggregates()
        assert result.today["llm:ok/ok"].sent_count == 1
        assert result.degraded is True
        assert result.corrupt_lines == 1
        assert result.io_error is False

    async def test_aggregates_skip_non_object_json_lines(self, _tmp_egress_path, caplog) -> None:
        """合法非对象 JSON（[]/null/数字/字符串）与半行只跳过，不清空有效聚合（D20-002）。"""
        path = _tmp_egress_path / "egress_audit.jsonl"
        ts = get_now().date().isoformat()
        valid = json.dumps(
            {"timestamp": f"{ts}T00:00:00", "destination": "llm:ok/ok", "payload_size_bytes": 7, "status": "sent"},
            ensure_ascii=False,
        )
        _write_jsonl(
            path,
            [valid, "[]", "null", "123", '"a string"', "[]", valid, '{"timestamp": "2026-'],
        )

        with caplog.at_level(logging.WARNING, logger="utils.egress_audit"):
            result = await EgressAudit().get_aggregates()

        # 有效行（损坏行前后各一条）全部保留，计数与字节数不被清空
        assert (result.today["llm:ok/ok"].sent_count, result.today["llm:ok/ok"].payload_size_bytes) == (2, 14)
        assert result.month["llm:ok/ok"].sent_count == 2
        # 损坏行 → 显式 degraded（D8-07：不得把不完整统计伪装为完整）
        assert result.degraded is True
        assert result.corrupt_lines == 6
        messages = [r.getMessage() for r in caplog.records if r.name == "utils.egress_audit"]
        assert any("skipped 6 corrupt JSONL line(s)" in m for m in messages)
        # R9: 受控损坏计数不携带行内容/目的地
        assert all("llm:ok/ok" not in m for m in messages)

    async def test_aggregates_skip_bad_payload_and_destination(self, _tmp_egress_path) -> None:
        """坏 payload / 非字符串 destination / 非字符串 timestamp 均跳过，不影响有效行。"""
        path = _tmp_egress_path / "egress_audit.jsonl"
        ts = get_now().date().isoformat()
        lines = [
            json.dumps(
                {"timestamp": f"{ts}T01:00:00", "destination": "llm:ok/ok", "payload_size_bytes": 5, "status": "sent"}
            ),
            json.dumps({"timestamp": f"{ts}T01:00:01", "destination": "llm:bad/payload", "payload_size_bytes": "abc"}),
            json.dumps({"timestamp": f"{ts}T01:00:02", "destination": 12345, "payload_size_bytes": 1}),
            json.dumps({"timestamp": 20260101, "destination": "llm:bad/ts", "payload_size_bytes": 1}),
            json.dumps({"timestamp": f"{ts}T01:00:03", "destination": "", "payload_size_bytes": 1}),
            json.dumps(
                {"timestamp": f"{ts}T01:00:04", "destination": "llm:ok/ok", "payload_size_bytes": 5, "status": "sent"}
            ),
        ]
        _write_jsonl(path, lines)

        result = await EgressAudit().get_aggregates()

        assert (result.today["llm:ok/ok"].sent_count, result.today["llm:ok/ok"].payload_size_bytes) == (2, 10)
        assert result.corrupt_lines == 4
        assert result.degraded is True

    async def test_aggregates_empty_file_returns_empty_maps(self, _tmp_egress_path) -> None:
        (_tmp_egress_path / "egress_audit.jsonl").write_text("", encoding="utf-8")
        result = await EgressAudit().get_aggregates()
        assert (result.today, result.month) == ({}, {})
        assert result.degraded is False


class TestAggregateStatusBuckets:
    async def test_tiers_split_sent_failed_cancelled(self, _tmp_egress_path) -> None:
        """sent / 未出站 / 出站未确证 三档分别计数（D8-07）。"""
        path = _tmp_egress_path / "egress_audit.jsonl"
        ts = get_now().date().isoformat()

        def line(status: str | None, error_category: str | None, payload: int) -> str:
            obj: dict = {
                "timestamp": f"{ts}T00:00:00",
                "destination": "llm:a/b",
                "payload_size_bytes": payload,
            }
            if status is not None:
                obj["status"] = status
            if error_category is not None:
                obj["error_category"] = error_category
            return json.dumps(obj)

        _write_jsonl(
            path,
            [
                line("sent", None, 100),
                line("failed", "timeout", 50),  # 请求可能已发出 → 未确证
                line("failed", "local_blocked", 20),  # 显式本地拦截 → 未出站
                line("cancelled", "cancelled", 30),  # 取消可能发生在发出后 → 未确证
            ],
        )

        result = await EgressAudit().get_aggregates()
        agg = result.today["llm:a/b"]
        assert (agg.sent_count, agg.unsent_count, agg.unconfirmed_count, agg.legacy_unknown_count) == (1, 1, 2, 0)
        assert agg.payload_size_bytes == 200
        assert result.degraded is False

    async def test_legacy_record_without_status_not_counted_as_sent(self, _tmp_egress_path) -> None:
        """存量无 status 记录单列兼容，不臆断为已发送（R21）。"""
        path = _tmp_egress_path / "egress_audit.jsonl"
        ts = get_now().date().isoformat()
        _write_jsonl(
            path,
            [json.dumps({"timestamp": f"{ts}T00:00:00", "destination": "llm:legacy/x", "payload_size_bytes": 9})],
        )

        agg = (await EgressAudit().get_aggregates()).today["llm:legacy/x"]
        assert (agg.sent_count, agg.unsent_count, agg.unconfirmed_count, agg.legacy_unknown_count) == (0, 0, 0, 1)

    async def test_unknown_status_or_null_not_counted_as_sent(self, _tmp_egress_path) -> None:
        """未知/非法 status 归入未确证，绝不当作 sent。"""
        path = _tmp_egress_path / "egress_audit.jsonl"
        ts = get_now().date().isoformat()
        _write_jsonl(
            path,
            [
                json.dumps(
                    {
                        "timestamp": f"{ts}T00:00:00",
                        "destination": "llm:x/x",
                        "payload_size_bytes": 1,
                        "status": "weird",
                    }
                ),
                json.dumps(
                    {"timestamp": f"{ts}T00:00:01", "destination": "llm:x/x", "payload_size_bytes": 1, "status": None}
                ),
            ],
        )

        agg = (await EgressAudit().get_aggregates()).today["llm:x/x"]
        assert (agg.sent_count, agg.unconfirmed_count, agg.legacy_unknown_count) == (0, 2, 0)

    async def test_all_corrupt_file_is_degraded_not_zero(self, _tmp_egress_path) -> None:
        """全损坏：返回 degraded + 损坏行数，UI 可据此禁止显示「暂无外发记录」（R21）。"""
        path = _tmp_egress_path / "egress_audit.jsonl"
        _write_jsonl(path, ["garbage", "null", '{"timestamp": 1}'])

        result = await EgressAudit().get_aggregates()
        assert result.today == {}
        assert result.degraded is True
        assert result.corrupt_lines == 3

    async def test_non_utf8_line_is_corrupt_and_later_lines_still_counted(self, _tmp_egress_path) -> None:
        """半行/非 UTF-8 字节不中断整文件扫描，后续有效行仍计。"""
        path = _tmp_egress_path / "egress_audit.jsonl"
        ts = get_now().date().isoformat()
        valid = json.dumps(
            {"timestamp": f"{ts}T00:00:00", "destination": "llm:ok/ok", "payload_size_bytes": 4, "status": "sent"}
        ).encode()
        path.write_bytes(valid + b"\n" + b"\xff\xfe\n" + valid + b"\n")

        result = await EgressAudit().get_aggregates()
        assert result.today["llm:ok/ok"].sent_count == 2
        assert result.corrupt_lines == 1
        assert result.degraded is True


class TestAggregateIoDegradation:
    async def test_oserror_returns_degraded_not_empty_zero(self, _tmp_egress_path, caplog) -> None:
        """读取失败（权限/目录等 OSError）→ degraded + io_error，不伪装为零外发（R21）。"""
        # 让审计路径指向目录：open(dir) 在 Windows/Linux 均抛 OSError 子类
        target = _tmp_egress_path / "egress_audit.jsonl"
        target.mkdir()

        with caplog.at_level(logging.WARNING, logger="utils.egress_audit"):
            result = await EgressAudit().get_aggregates()

        assert result.today == {}
        assert result.month == {}
        assert result.degraded is True
        assert result.io_error is True
        # R9: 日志不输出本地路径/记录内容
        assert str(_tmp_egress_path) not in caplog.text


# ============================================================================
# 落盘失败降级
# ============================================================================


class TestAppendFailureDegradation:
    async def test_append_failure_does_not_raise_and_count_still_increments(
        self, _tmp_egress_path, monkeypatch
    ) -> None:
        audit = EgressAudit()
        monkeypatch.setattr(audit, "_append_jsonl", lambda rec: (_ for _ in ()).throw(OSError("disk full")))
        # 不应抛出异常 (审计降级不阻断 AI 主流程)
        await audit.record(destination="llm:a/b", category="analysis", item_count=1, payload_size_bytes=10)
        assert audit.get_session_egress_count() == 1

    async def test_cancelled_error_propagates(self, _tmp_egress_path, monkeypatch) -> None:
        audit = EgressAudit()
        monkeypatch.setattr(audit, "_append_jsonl", lambda rec: (_ for _ in ()).throw(asyncio.CancelledError()))
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await audit.record(destination="llm:a/b", category="analysis", item_count=1, payload_size_bytes=10)
        assert excinfo.type is asyncio.CancelledError  # R2: 取消必须传播而非吞没


# ============================================================================
# 单例重置
# ============================================================================


class TestSingletonReset:
    async def test_reset_clears_count_and_buffer(self, _tmp_egress_path) -> None:
        audit = EgressAudit()
        await audit.record(destination="llm:a/b", category="analysis", item_count=1, payload_size_bytes=10)
        assert audit.get_session_egress_count() == 1
        assert audit.recent(limit=10)

        EgressAudit._reset_singleton()
        fresh = EgressAudit()
        assert fresh.get_session_egress_count() == 0
        assert fresh.recent(limit=10) == []
        # 落盘路径 override 保留 (单测注入的临时路径)
        assert fresh._file_path() == str(_tmp_egress_path / "egress_audit.jsonl")


# ============================================================================
# recent(N) maxlen 缓冲
# ============================================================================


class TestRecentBuffer:
    async def test_recent_limited_by_maxlen(self, _tmp_egress_path, monkeypatch) -> None:
        audit = EgressAudit()
        # 超过 maxlen 仍保留最近 N 条 (maxlen=200)
        for i in range(5):
            await audit.record(destination=f"llm:m{i}/m", category="analysis", item_count=1, payload_size_bytes=i)
        recent = audit.recent(limit=3)
        assert len(recent) == 3
        assert recent[-1]["destination"] == "llm:m4/m"
        assert audit.get_session_egress_count() == 5  # 会话计数不受 maxlen 截断


# ============================================================================
# 并发追加无交错 (写锁)
# ============================================================================


class TestConcurrentAppend:
    async def test_concurrent_records_produce_valid_lines(self, _tmp_egress_path) -> None:
        audit = EgressAudit()
        await asyncio.gather(
            *[
                audit.record(destination=f"llm:model{i % 3}/m", category="analysis", item_count=1, payload_size_bytes=i)
                for i in range(12)
            ]
        )
        lines = (_tmp_egress_path / "egress_audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 12
        for line in lines:
            obj = json.loads(line)  # 每行合法 JSON = 无交错
            assert obj["destination"].startswith("llm:")


# ============================================================================
# add_listener 订阅/退订 + 回调隔离
# ============================================================================


class TestListeners:
    async def test_listener_receives_count_updates(self, _tmp_egress_path) -> None:
        audit = EgressAudit()
        seen: list[int] = []
        unsub = audit.add_listener(lambda count: seen.append(count))
        await audit.record(destination="llm:a/b", category="analysis", item_count=1, payload_size_bytes=10)
        await audit.record(destination="llm:a/b", category="analysis", item_count=1, payload_size_bytes=10)
        assert seen == [1, 2]
        unsub()
        await audit.record(destination="llm:a/b", category="analysis", item_count=1, payload_size_bytes=10)
        assert seen == [1, 2]  # 退订后不再回调

    async def test_listener_exception_isolated(self, _tmp_egress_path) -> None:
        audit = EgressAudit()
        audit.add_listener(lambda _count: (_ for _ in ()).throw(RuntimeError("boom")))
        # 回调异常被隔离, 不阻断 record/落盘
        await audit.record(destination="llm:a/b", category="analysis", item_count=1, payload_size_bytes=10)
        assert audit.get_session_egress_count() == 1
        lines = (_tmp_egress_path / "egress_audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1


# ============================================================================
# 出口主机提取（host[:port]，剔除凭据/路径，R9）
# ============================================================================


class TestDestinationHostFromUrl:
    """``destination_host_from_url``：审计只记出口主机，不记凭据/路径（R9/R21）。"""

    def test_plain_host(self) -> None:
        assert destination_host_from_url("https://api.deepseek.com") == "api.deepseek.com"
        # hostname 归一为小写（审计口径稳定）
        assert destination_host_from_url("HTTPS://API.OpenAI.COM/v1") == "api.openai.com"

    def test_host_with_port(self) -> None:
        assert destination_host_from_url("https://api.example.com:8443/v1/proxy") == "api.example.com:8443"

    def test_credentials_stripped(self) -> None:
        assert destination_host_from_url("https://user:secret@api.example.com:8443/v1") == "api.example.com:8443"

    def test_scheme_less_url(self) -> None:
        # 容错：用户填写不带 scheme 的 base_url
        assert destination_host_from_url("api.moonshot.cn/v1") == "api.moonshot.cn"

    def test_ipv6_host(self) -> None:
        assert destination_host_from_url("https://[::1]:8080/v1") == "[::1]:8080"

    def test_unknown_or_invalid_returns_none(self) -> None:
        # R21：无法确定主机时记 None，不伪装具体主机
        assert destination_host_from_url(None) is None
        assert destination_host_from_url("") is None
        assert destination_host_from_url("   ") is None
        assert destination_host_from_url("https://api.example.com:notaport/v1") is None


# ============================================================================
# 辅助构造验证 (EgressRecord dataclass)
# ============================================================================


class TestEgressRecord:
    def test_frozen_dataclass(self) -> None:
        from datetime import datetime

        rec = EgressRecord(
            timestamp=datetime(2026, 9, 14, 10, 0, 0),
            destination="llm:a/b",
            category="analysis",
            payload_size_bytes=100,
            item_count=1,
        )
        assert rec.status == "sent"
        with pytest.raises(AttributeError) as excinfo:
            rec.destination = "changed"  # frozen: 不可变
        assert isinstance(excinfo.value, AttributeError)  # frozen dataclass 拒绝赋值
