"""NewsInsightService 单元测试（新闻风险解读第一期 Phase C，R19）。

覆盖：纯工具（_window / _analysis_profile / _build_input_hash / _row_to_result /
_publish_time_or_none / _order_evidence / _fill_time_range）、证据加载（_load_evidence
各来源/降级/取消分支）、持久化（_persist 成功/失败/降级不持久化）、preview 标签、
主流程 analyze（no_evidence / cache_hit / subset / 无缓存 AI 编排 / regenerate 跳过缓存）。

isolate：注入 mock economy DAO / AI service，monkeypatch NewsFetcher 静态方法、
dedupe_documents / match_news_to_stock / get_now / ConfigHandler，避免真实网络/时间。
"""

from __future__ import annotations

import asyncio
import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from unittest.mock import AsyncMock, MagicMock

import services.news_insight_service as module
from data.persistence.daos.base_dao import EngineDisposedError
from services.news_insight_models import (
    NEWS_RISK_PROMPT_VERSION,
    EvidenceDocument,
    NewsInsightResult,
)
from services.news_insight_service import NewsInsightService, NewsInsightSourceDbError
from utils.config_handler import ConfigHandler

pytestmark = pytest.mark.unit

CST = ZoneInfo("Asia/Shanghai")


def _make_dao() -> MagicMock:
    dao = MagicMock()
    dao.save_market_news_batch = AsyncMock()
    dao.get_market_news_documents = AsyncMock(return_value=pd.DataFrame())
    dao.get_telegraph_news_for_stocks = AsyncMock(return_value=pd.DataFrame())
    dao.get_stock_name_frequency = AsyncMock(return_value={"平安银行": 1})
    dao.save_news_risk_brief = AsyncMock()
    dao.get_news_risk_brief = AsyncMock(return_value=None)
    dao.get_latest_success_brief = AsyncMock(return_value=None)
    return dao


def _make_ai() -> MagicMock:
    ai = MagicMock()
    ai.analyze_news_risk = AsyncMock(
        return_value=NewsInsightResult(
            analysis_status="analyzed_with_events",
            risk_level="high",
            confidence=80,
            summary="s",
            events=[{"severity": "high"}],
            evidence_news_ids=[1],
            coverage={},
            model_id="local",
            analysis_profile="",
            prompt_version=NEWS_RISK_PROMPT_VERSION,
        )
    )
    return ai


@pytest.fixture(autouse=True)
def _patch_config_service(monkeypatch):
    """默认把统一配置快照读取 patch 为 pending（旧链文本指纹路径）。

    S4 §4.4：_analysis_profile 异步化后在 unified 分支会构造 ModelConfigurationService
    并读快照；单测默认隔离该真实读盘路径（migration_state="pending" → 走旧链指纹，
    与既有断言语义一致），unified 用例在各自测试内显式覆盖该锚。
    """
    fake = MagicMock()
    fake.get_snapshot = AsyncMock(return_value=MagicMock(migration_state="pending"))
    monkeypatch.setattr(module, "_new_config_service", lambda: fake)


@pytest.fixture(autouse=True)
def _patch_scoring_service(monkeypatch):
    """D5-03：隔离后台打分服务（默认 no-op），避免单测派生真实后台任务/模型调用。"""
    fake = MagicMock()
    fake.submit = AsyncMock(return_value=0)
    monkeypatch.setattr(module, "_new_scoring_service", lambda: fake)
    return fake


# --- _window ---


def _validating_log_classified(*args, **kwargs):
    """校验 log_classified 占位符数与实参匹配（红线回归）。

    utils.error_classifier.log_classified(logger, exc, context, msg, *fmt_args)
    内部固定填充 code + sanitize_error 两个 %s，再透传 *fmt_args：
    因此 ``msg.count('%s') == 2 + len(fmt_args)``，否则 logging 阶段抛
    TypeError 掩盖原始异常。测试设为 no-op 时无法暴露该 bug，改用 spy 断言。
    """
    assert len(args) >= 4, f"log_classified 缺少 msg: {args!r}"
    _logger, _exc, _context, msg = args[:4]
    fmt_args = args[4:]
    assert msg.count("%s") == 2 + len(fmt_args), f"log_classified 占位符/实参不匹配: msg={msg!r}, fmt_args={fmt_args!r}"
    return None


class TestWindow:
    def test_window_shape_and_bounds(self, monkeypatch):
        fixed = datetime.datetime(2026, 9, 16, 12, 30, 0).replace(tzinfo=CST)
        monkeypatch.setattr(module, "get_now", lambda: fixed)
        start_utc, end_utc, start_date, end_date = NewsInsightService._window()
        assert isinstance(start_utc, datetime.datetime)
        assert isinstance(end_utc, datetime.datetime)
        assert start_date < end_date
        assert end_utc > start_utc
        # 窗口覆盖 30 个自然日
        assert (end_date - start_date).days == _WINDOW_DAYS - 1

    def test_window_start_is_midnight_prev_day_utc(self, monkeypatch):
        fixed = datetime.datetime(2026, 9, 16, 12, 30, 0).replace(tzinfo=CST)
        monkeypatch.setattr(module, "get_now", lambda: fixed)
        start_utc, _end_utc, start_date, end_date = NewsInsightService._window()
        assert start_date == datetime.date(2026, 8, 18)
        assert end_date == datetime.date(2026, 9, 16)
        # start_midnight CST = 前一日 16:00 UTC naive
        assert start_utc == datetime.datetime(2026, 8, 17, 16, 0, 0)

    def test_window_end_is_235959_cst(self, monkeypatch):
        fixed = datetime.datetime(2026, 9, 16, 12, 30, 0).replace(tzinfo=CST)
        monkeypatch.setattr(module, "get_now", lambda: fixed)
        _start_utc, end_utc, _sd, _ed = NewsInsightService._window()
        # 23:59:59 CST = 15:59:59 UTC naive
        assert end_utc == datetime.datetime(2026, 9, 16, 15, 59, 59)


# 最大可读天数常量（从源码对齐）
_WINDOW_DAYS = 30


# --- pure utils ---


class TestAnalysisProfile:
    """旧链文本指纹（migration_state=pending / 快照读取失败回退路径）。"""

    @pytest.mark.asyncio
    async def test_normal_path_cloud_and_local(self, monkeypatch):
        monkeypatch.setattr(ConfigHandler, "get_llm_config", lambda: {"provider": "deepseek", "model": "chat"})
        monkeypatch.setattr(ConfigHandler, "get_setting", lambda key, default=None: "/opt/models/llm.bin")
        assert await NewsInsightService._analysis_profile() == "cloud:deepseek/chat,local:llm.bin"

    @pytest.mark.asyncio
    async def test_no_provider_model_cloud_none(self, monkeypatch):
        monkeypatch.setattr(ConfigHandler, "get_llm_config", lambda: {})
        monkeypatch.setattr(ConfigHandler, "get_setting", lambda key, default=None: None)
        assert await NewsInsightService._analysis_profile() == "cloud:none"

    @pytest.mark.asyncio
    async def test_llm_config_error_yields_cloud_none(self, monkeypatch):
        def boom():
            raise RuntimeError("cfg")

        monkeypatch.setattr(ConfigHandler, "get_llm_config", boom)
        monkeypatch.setattr(ConfigHandler, "get_setting", lambda key, default=None: None)
        # 隔离日志边界：异常路径触发 log_classified，其消息模板/参数透传由生产代码决定，
        # 测试不依赖其格式化实现，仅验证业务分支（异常 → cloud:none）。
        monkeypatch.setattr(module, "log_classified", _validating_log_classified)
        assert await NewsInsightService._analysis_profile() == "cloud:none"

    @pytest.mark.asyncio
    async def test_local_path_missing_omits_local(self, monkeypatch):
        monkeypatch.setattr(ConfigHandler, "get_llm_config", lambda: {"provider": "deepseek", "model": "chat"})
        monkeypatch.setattr(ConfigHandler, "get_setting", lambda key, default=None: "")
        assert await NewsInsightService._analysis_profile() == "cloud:deepseek/chat"

    @pytest.mark.asyncio
    async def test_local_get_setting_error_still_cloud(self, monkeypatch):
        def boom(key, default=None):
            raise RuntimeError("path")

        monkeypatch.setattr(ConfigHandler, "get_llm_config", lambda: {"provider": "deepseek", "model": "chat"})
        monkeypatch.setattr(ConfigHandler, "get_setting", boom)
        monkeypatch.setattr(module, "log_classified", _validating_log_classified)
        assert await NewsInsightService._analysis_profile() == "cloud:deepseek/chat"


class TestAnalysisProfileUnified:
    """S4 §4.4：migration_state=active 时 unified 指纹 = 规范化 JSON 的 SHA-256。

    失效语义：模型 / 地址 / 产物改变 → 指纹变化；仅改显示名或价格 → 不变。
    排除字段：name / billing / last_validation / connection_revision（价格与瞬时状态）。
    """

    @staticmethod
    def _conn(**overrides) -> dict:
        conn = {
            "connection_id": "c1",
            "name": "显示名",
            "enabled": True,
            "adapter_kind": "litellm_chat",
            "provider": "deepseek",
            "model": "chat",
            "api_base": "https://api.example.com",
            "credential_ref": "keyring-ref",
            "credential_version": "v1",
            "adapter_options": {"temperature": 0.2},
            "context_window": 8192,
            "concurrency_limit": 4,
            "billing": {"input": 1.0, "output": 2.0},
            "connection_revision": 7,
            "last_validation": "2026-10-01T00:00:00",
        }
        conn.update(overrides)
        return conn

    @staticmethod
    def _snapshot(conns, routes, security_revision=3):
        snap = MagicMock()
        snap.migration_state = "active"
        snap.connections = tuple(conns)
        snap.scenario_routes = tuple(routes)
        snap.security_revision = security_revision
        return snap

    @staticmethod
    def _risk_route(candidates):
        return {
            "scenario_id": "news_risk",
            "enabled": True,
            "candidates": list(candidates),
            "route_revision": 1,
            "total_timeout_seconds": 60,
            "task_routes": {},
        }

    @staticmethod
    def _install(monkeypatch, snapshot):
        fake = MagicMock()
        fake.get_snapshot = AsyncMock(return_value=snapshot)
        monkeypatch.setattr(module, "_new_config_service", lambda: fake)

    @pytest.mark.asyncio
    async def test_active_returns_deterministic_sha256_hex(self, monkeypatch):
        conn = self._conn()
        self._install(monkeypatch, self._snapshot([conn], [self._risk_route(["c1"])]))
        p1 = await NewsInsightService._analysis_profile()
        p2 = await NewsInsightService._analysis_profile()
        assert len(p1) == 64
        assert all(ch in "0123456789abcdef" for ch in p1)
        assert p1 == p2

    @pytest.mark.asyncio
    async def test_name_and_price_change_do_not_invalidate(self, monkeypatch):
        """仅改显示名 / 价格 → 指纹不变（§4.4 失效语义）。"""
        conn_a = self._conn(name="名称A", billing={"input": 1.0, "output": 2.0}, last_validation="t1")
        conn_b = self._conn(name="名称B", billing={"input": 9.0, "output": 99.0}, last_validation="t2")
        self._install(monkeypatch, self._snapshot([conn_a], [self._risk_route(["c1"])]))
        p_a = await NewsInsightService._analysis_profile()
        self._install(monkeypatch, self._snapshot([conn_b], [self._risk_route(["c1"])]))
        p_b = await NewsInsightService._analysis_profile()
        assert p_a == p_b

    @pytest.mark.asyncio
    async def test_model_or_api_base_change_invalidates(self, monkeypatch):
        conn_a = self._conn(model="chat", api_base="https://api.example.com")
        conn_b = self._conn(model="chat-v2", api_base="https://api.example.com")
        conn_c = self._conn(model="chat", api_base="https://api2.example.com")
        self._install(monkeypatch, self._snapshot([conn_a], [self._risk_route(["c1"])]))
        p_a = await NewsInsightService._analysis_profile()
        self._install(monkeypatch, self._snapshot([conn_b], [self._risk_route(["c1"])]))
        p_b = await NewsInsightService._analysis_profile()
        self._install(monkeypatch, self._snapshot([conn_c], [self._risk_route(["c1"])]))
        p_c = await NewsInsightService._analysis_profile()
        assert p_a != p_b
        assert p_a != p_c

    @pytest.mark.asyncio
    async def test_candidate_order_and_membership_matter(self, monkeypatch):
        conn1 = self._conn(connection_id="c1", model="m1")
        conn2 = self._conn(connection_id="c2", model="m2")
        self._install(monkeypatch, self._snapshot([conn1, conn2], [self._risk_route(["c1", "c2"])]))
        p_both = await NewsInsightService._analysis_profile()
        self._install(monkeypatch, self._snapshot([conn1, conn2], [self._risk_route(["c2", "c1"])]))
        p_reversed = await NewsInsightService._analysis_profile()
        self._install(monkeypatch, self._snapshot([conn1, conn2], [self._risk_route(["c1"])]))
        p_single = await NewsInsightService._analysis_profile()
        assert p_both != p_reversed
        assert p_both != p_single

    @pytest.mark.asyncio
    async def test_unrelated_connection_change_no_effect(self, monkeypatch):
        """非本场景候选（c3）的连接变化不影响 news_risk 指纹。"""
        conn1 = self._conn(connection_id="c1", model="m1")
        conn3_a = self._conn(connection_id="c3", model="m3", adapter_kind="gguf_chat")
        conn3_b = self._conn(connection_id="c3", model="m3-v2", adapter_kind="gguf_chat")
        self._install(monkeypatch, self._snapshot([conn1, conn3_a], [self._risk_route(["c1"])]))
        p_a = await NewsInsightService._analysis_profile()
        self._install(monkeypatch, self._snapshot([conn1, conn3_b], [self._risk_route(["c1"])]))
        p_b = await NewsInsightService._analysis_profile()
        assert p_a == p_b

    @pytest.mark.asyncio
    async def test_route_disabled_or_security_change_invalidates(self, monkeypatch):
        conn = self._conn()
        route_enabled = self._risk_route(["c1"])
        route_disabled = {**route_enabled, "enabled": False}
        self._install(monkeypatch, self._snapshot([conn], [route_enabled]))
        p_enabled = await NewsInsightService._analysis_profile()
        self._install(monkeypatch, self._snapshot([conn], [route_disabled]))
        p_disabled = await NewsInsightService._analysis_profile()
        self._install(monkeypatch, self._snapshot([conn], [route_enabled], security_revision=99))
        p_sec = await NewsInsightService._analysis_profile()
        assert p_enabled != p_disabled
        assert p_enabled != p_sec

    @pytest.mark.asyncio
    async def test_snapshot_read_failure_falls_back_legacy(self, monkeypatch):
        def boom():
            raise RuntimeError("snapshot")

        fake = MagicMock()
        fake.get_snapshot = AsyncMock(side_effect=boom)
        monkeypatch.setattr(module, "_new_config_service", lambda: fake)
        monkeypatch.setattr(ConfigHandler, "get_llm_config", lambda: {"provider": "deepseek", "model": "chat"})
        monkeypatch.setattr(ConfigHandler, "get_setting", lambda key, default=None: None)
        monkeypatch.setattr(module, "log_classified", _validating_log_classified)
        assert await NewsInsightService._analysis_profile() == "cloud:deepseek/chat"


class TestBuildInputHash:
    def test_deterministic_and_sorted(self):
        h1 = NewsInsightService._build_input_hash(
            "000001.SZ", datetime.date(2026, 8, 18), datetime.date(2026, 9, 16), ["b", "a"], "profile"
        )
        h2 = NewsInsightService._build_input_hash(
            "000001.SZ", datetime.date(2026, 8, 18), datetime.date(2026, 9, 16), ["a", "b"], "profile"
        )
        h3 = NewsInsightService._build_input_hash(
            "000001.SZ", datetime.date(2026, 8, 18), datetime.date(2026, 9, 16), ["a", "b"], "profile2"
        )
        assert h1 == h2
        assert h1 != h3
        assert len(h1) == 64  # sha256 hexdigest

    def test_filters_empty_hashes(self):
        h = NewsInsightService._build_input_hash(
            "000001.SZ", datetime.date(2026, 8, 18), datetime.date(2026, 9, 16), ["", "a", None], "p"
        )
        assert len(h) == 64


class TestRowToResult:
    def test_missing_fields_defaults(self):
        r = NewsInsightService._row_to_result({}, {})
        assert r.analysis_status == "failed"
        assert r.risk_level is None
        assert r.confidence is None
        assert r.summary is None
        assert r.events == []
        assert r.evidence_news_ids == []
        assert r.coverage == {}
        assert r.model_id is None
        assert r.analysis_profile == ""
        assert r.prompt_version == NEWS_RISK_PROMPT_VERSION
        assert r.generated_at is None

    def test_generated_at_restored_as_utc_naive(self):
        """UIR-F05-003：回读保留快照生成时点（UTC-naive 原始语义）。"""
        t0 = datetime.datetime(2026, 9, 1, 2, 0, 0)
        r = NewsInsightService._row_to_result({"generated_at": t0}, {})
        assert r.generated_at == t0

    def test_generated_at_null_and_nat_become_none(self):
        """旧快照 NULL / pandas NaT 必须为 None（未记录，不得伪装读取时刻，R21）。"""
        assert NewsInsightService._row_to_result({"generated_at": None}, {}).generated_at is None
        assert NewsInsightService._row_to_result({"generated_at": pd.NaT}, {}).generated_at is None

    def test_execution_metadata_restored_key_by_key(self):
        """UIR-F05-002：快照行回读逐键还原 execution_metadata（不丢键、不改值）。"""
        meta = {
            "invocation_id": "abc123",
            "route_revision": 3,
            "connection_id": "conn-1",
            "connection_revision": 7,
            "actual_model": "gpt-x",
            "usage_status": "reported",
            "ai_status": "succeeded",
            "config_revision": 12,
        }
        r = NewsInsightService._row_to_result({"execution_metadata": meta}, {})
        assert r.execution_metadata == meta
        assert set(r.execution_metadata or {}) == set(meta)

    def test_execution_metadata_null_or_non_dict_become_none(self):
        """历史 NULL / 非 dict 脏值 → None（未记录），不得推断或填默认（R21）。"""
        assert NewsInsightService._row_to_result({}, {}).execution_metadata is None
        assert NewsInsightService._row_to_result({"execution_metadata": None}, {}).execution_metadata is None
        assert NewsInsightService._row_to_result({"execution_metadata": "bogus"}, {}).execution_metadata is None
        assert NewsInsightService._row_to_result({"execution_metadata": [1, 2]}, {}).execution_metadata is None

    def test_full_row_passed_through(self):
        row = {
            "analysis_status": "analyzed_with_events",
            "risk_level": "high",
            "confidence": 75,
            "summary": "x",
            "events": [{"severity": "high"}],
            "evidence_news_ids": [1, 2],
            "coverage": {"announcement": {"status": "ok"}},
            "model_id": "m",
            "analysis_profile": "p",
        }
        r = NewsInsightService._row_to_result(row, {})
        assert r.analysis_status == "analyzed_with_events"
        assert r.risk_level == "high"
        assert r.confidence == 75
        assert r.evidence_news_ids == [1, 2]
        assert r.model_id == "m"
        assert r.coverage == {"announcement": {"status": "ok"}}

    def test_coverage_param_priority(self):
        r = NewsInsightService._row_to_result({"coverage": {"announcement": {"x": 1}}}, {"news": {"y": 2}})
        assert r.coverage == {"news": {"y": 2}}

    def test_events_dropped_restored_from_coverage_quality_channel(self):
        """D14-002：剔除摘要从快照 coverage 同源回读，不依赖调用方本次 coverage。"""
        stored = {
            "announcement": {"status": "ok"},
            "event_validation": {"dropped": [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 2}]},
        }
        r = NewsInsightService._row_to_result({"coverage": stored}, {"news": {"status": "ok"}})
        assert r.events_dropped == [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 2}]
        assert r.coverage["news"] == {"status": "ok"}
        assert r.coverage["event_validation"] == {
            "dropped": [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 2}]
        }

    def test_events_dropped_old_row_unknown(self):
        """旧快照无该键 → None（未知，R21），不得回填 [] 伪装成「无剔除」。"""
        r = NewsInsightService._row_to_result({"coverage": {"announcement": {"status": "ok"}}}, {})
        assert r.events_dropped is None
        assert "event_validation" not in r.coverage

    def test_events_dropped_recorded_zero(self):
        """显式记录 count=0 → []（已校验无剔除），与旧快照 None 区分。"""
        stored = {"event_validation": {"dropped": []}}
        r = NewsInsightService._row_to_result({"coverage": stored}, {})
        assert r.events_dropped == []

    def test_events_dropped_invalid_payload_unknown(self):
        """脏值（非受控 reason / 非正计数 / 非 dict 项）→ None，不得部分采信。"""
        for payload in (
            {"dropped": [{"drop_reason": "free text quote!", "dropped_count": 1}]},
            {"dropped": [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 0}]},
            {"dropped": [{"drop_reason": "no_valid_evidence_quote", "dropped_count": True}]},
            {"dropped": [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 1}, "bogus"]},
            {"dropped": "bogus"},
            "bogus",
        ):
            r = NewsInsightService._row_to_result({"coverage": {"event_validation": payload}}, {})
            assert r.events_dropped is None
            assert "event_validation" not in r.coverage


class TestModulePureFunctions:
    def test_publish_time_or_none(self):
        ts = datetime.datetime(2026, 9, 1, 12, 0, 0)
        assert module._publish_time_or_none({"publish_time": ts}) == ts
        assert module._publish_time_or_none({}) is None
        assert module._publish_time_or_none({"publish_time": None}) is None
        # NaT 是 datetime 子类但自比较不等；不得作为已知时间参与排序
        assert module._publish_time_or_none({"publish_time": pd.NaT}) is None
        assert module._publish_time_or_none({"publish_time": "2026-09-01"}) is None

    def test_order_evidence_announcement_first_then_newest(self):
        """公告优先（即使更旧），组内发布时间降序。"""
        docs = [
            {"id": "n_old", "source_kind": "news", "publish_time": datetime.datetime(2026, 9, 2)},
            {"id": "a_old", "source_kind": "announcement", "publish_time": datetime.datetime(2026, 9, 1)},
            {"id": "n_new", "source_kind": "news", "publish_time": datetime.datetime(2026, 9, 4)},
            {"id": "a_new", "source_kind": "announcement", "publish_time": datetime.datetime(2026, 9, 3)},
        ]
        assert [d["id"] for d in module._order_evidence(docs)] == ["a_new", "a_old", "n_new", "n_old"]

    def test_order_evidence_unknown_time_last_per_group(self):
        """未知时间（None / NaT / 缺键）在各优先级组内末置，且保持相对顺序。"""
        pub = datetime.datetime(2026, 9, 2)
        docs = [
            {"id": "a_none", "source_kind": "announcement", "publish_time": None},
            {"id": "n_t", "source_kind": "news", "publish_time": pub},
            {"id": "a_nat", "source_kind": "announcement", "publish_time": pd.NaT},
            {"id": "a_t", "source_kind": "announcement", "publish_time": pub},
            {"id": "n_none", "source_kind": "news"},
        ]
        assert [d["id"] for d in module._order_evidence(docs)] == ["a_t", "a_none", "a_nat", "n_t", "n_none"]

    def test_order_evidence_same_time_keeps_input_order(self):
        """同时间稳定排序：保持去重后的输入顺序。"""
        pub = datetime.datetime(2026, 9, 2)
        docs = [{"id": i, "source_kind": "news", "publish_time": pub} for i in (1, 2, 3)]
        assert [d["id"] for d in module._order_evidence(docs)] == [1, 2, 3]

    def test_order_evidence_all_unknown_keeps_group_order(self):
        """全部未知时间：组间公告优先、组内保持输入顺序。"""
        docs = [
            {"id": 1, "source_kind": "news"},
            {"id": 2, "source_kind": "announcement"},
            {"id": 3, "source_kind": "news"},
            {"id": 4, "source_kind": "announcement"},
        ]
        assert [d["id"] for d in module._order_evidence(docs)] == [2, 4, 1, 3]

    def test_fill_time_range(self):
        src = {"earliest": None, "latest": None}
        d1 = datetime.datetime(2026, 9, 1, 12, 0, 0)
        d2 = datetime.datetime(2026, 9, 5, 8, 0, 0)
        module._fill_time_range(src, [{"publish_time": d2}, {"publish_time": d1}, {"publish_time": None}])
        assert src["earliest"] == d1.isoformat()
        assert src["latest"] == d2.isoformat()

    def test_fill_time_range_no_times(self):
        src = {"earliest": None, "latest": None}
        module._fill_time_range(src, [{"publish_time": None}])
        assert src["earliest"] is None
        assert src["latest"] is None


# --- _load_evidence ---


def _candidate_df(rows):
    cols = [
        "id",
        "source_kind",
        "source",
        "title",
        "content",
        "publish_time",
        "url",
        "content_hash",
        "sentiment",
        # D5-03：证据读取新增三打分列（判定未评分并投递后台打分）
        "sentiment_score",
        "sentiment_conf",
        "sentiment_model",
    ]
    data = {c: [r.get(c) for r in rows] for c in cols}
    return pd.DataFrame(data)


class TestLoadEvidence:
    def test_full_success(self, monkeypatch):
        dao = _make_dao()
        pub = datetime.datetime(2026, 9, 10, 8, 0, 0)
        monkeypatch.setattr(
            module.NewsFetcher,
            "get_stock_news_documents",
            AsyncMock(
                return_value={
                    "docs": [
                        {"source_kind": "news", "title": "n1"},
                        {"source_kind": "news", "title": "n2"},
                    ],
                    "coverage": {"announcement": "ok", "news": "fail"},
                }
            ),
        )
        dao.get_market_news_documents = AsyncMock(
            return_value=_candidate_df(
                [
                    {
                        "id": 1,
                        "source_kind": "announcement",
                        "title": "公告",
                        "content": "正文",
                        "publish_time": pub,
                        "content_hash": "h1",
                    },
                    {
                        "id": 2,
                        "source_kind": "news",
                        "title": "新闻",
                        "content": "内容",
                        "publish_time": pub,
                        "content_hash": "h2",
                    },
                ]
            )
        )
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())

        evidence, coverage = asyncio.run(svc._load_evidence("000001.SZ", "平安银行", pub, pub, None))

        assert len(evidence) == 2
        assert evidence[0].source_kind == "announcement"
        assert evidence[0].quoteable_text  # neutralize 生成摘录
        assert evidence[1].source_kind == "news"
        # coverage: announcement status 回填自 fetched_coverage；adopted 计算
        assert coverage["announcement"]["status"] == "ok"
        assert coverage["announcement"]["adopted"] == 1
        assert coverage["news"]["adopted"] == 1
        assert coverage["announcement"]["fetched"] == 0
        assert coverage["news"]["fetched"] == 2
        assert coverage["announcement"]["earliest"] == pub.isoformat()
        dao.save_market_news_batch.assert_awaited_once()
        dao.get_market_news_documents.assert_awaited_once()
        dao.get_telegraph_news_for_stocks.assert_awaited_once()
        # evidence 顺序：公告优先（announcement 在前）
        assert evidence[0].source_kind == "announcement"

    def test_top12_truncation(self, monkeypatch):
        dao = _make_dao()
        rows = []
        for i in range(13):
            rows.append(
                {
                    "id": i,
                    "source_kind": "news",
                    "title": f"n{i}",
                    "content": "c",
                    "publish_time": datetime.datetime(2026, 9, 10, 8, 0, 0) + datetime.timedelta(minutes=i),
                    "content_hash": f"h{i}",
                }
            )
        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        dao.get_market_news_documents = AsyncMock(return_value=_candidate_df(rows))
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        pub = datetime.datetime(2026, 9, 10, 8, 0, 0)

        evidence, coverage = asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))
        assert len(evidence) == 12
        # 同组内发布时间降序：保留最新 12 条（id 12..1），最旧 id=0 被截断
        assert [ev.news_id for ev in evidence] == list(range(12, 0, -1))
        assert coverage["news"]["adopted"] == 12

    def test_fewer_than_limit_keeps_all_newest_first(self, monkeypatch):
        dao = _make_dao()
        rows = [
            {
                "id": i,
                "source_kind": "news",
                "title": f"n{i}",
                "content": "c",
                "publish_time": datetime.datetime(2026, 9, 10, 8, 0, 0) + datetime.timedelta(minutes=i),
                "content_hash": f"h{i}",
            }
            for i in range(3)
        ]
        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        dao.get_market_news_documents = AsyncMock(return_value=_candidate_df(rows))
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        pub = datetime.datetime(2026, 9, 10, 8, 0, 0)

        evidence, _coverage = asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))
        assert [ev.news_id for ev in evidence] == [2, 1, 0]

    def test_announcement_priority_over_newer_news(self, monkeypatch):
        """公告优先不得被整体反转为「新闻在前」（旧实现按升序取最旧材料的回归防线）。"""
        dao = _make_dao()
        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        dao.get_market_news_documents = AsyncMock(
            return_value=_candidate_df(
                [
                    {
                        "id": 1,
                        "source_kind": "announcement",
                        "title": "公告",
                        "content": "c",
                        "publish_time": datetime.datetime(2026, 9, 10, 8, 0, 0),
                        "content_hash": "h1",
                    },
                    {
                        "id": 2,
                        "source_kind": "news",
                        "title": "新闻",
                        "content": "c",
                        "publish_time": datetime.datetime(2026, 9, 10, 9, 0, 0),
                        "content_hash": "h2",
                    },
                ]
            )
        )
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        pub = datetime.datetime(2026, 9, 10, 0, 0, 0)

        evidence, _coverage = asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))
        assert [ev.news_id for ev in evidence] == [1, 2]

    def test_dedupe_then_order(self, monkeypatch):
        """先去重再排序：同 source_kind 重复行被丢弃，不因发布时间更近而复活。"""
        dao = _make_dao()
        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        dao.get_market_news_documents = AsyncMock(
            return_value=_candidate_df(
                [
                    {
                        "id": 5,
                        "source_kind": "news",
                        "title": "同题",
                        "content": "c",
                        "publish_time": datetime.datetime(2026, 9, 10, 8, 10, 0),
                        "content_hash": "h5",
                    },
                    {
                        "id": 6,
                        "source_kind": "news",
                        "title": "同题",
                        "content": "c",
                        "publish_time": datetime.datetime(2026, 9, 10, 8, 11, 0),
                        "content_hash": "h5",
                    },
                    {
                        "id": 7,
                        "source_kind": "news",
                        "title": "另一条",
                        "content": "c",
                        "publish_time": datetime.datetime(2026, 9, 10, 8, 20, 0),
                        "content_hash": "h7",
                    },
                ]
            )
        )
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        pub = datetime.datetime(2026, 9, 10, 0, 0, 0)

        evidence, _coverage = asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))
        assert [ev.news_id for ev in evidence] == [7, 5]

    def test_telegraph_matched(self, monkeypatch):
        dao = _make_dao()
        pub = datetime.datetime(2026, 9, 10, 8, 0, 0)
        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        dao.get_telegraph_news_for_stocks = AsyncMock(
            return_value=_candidate_df(
                [
                    {
                        "id": 99,
                        "title": "000001.SZ 重大事项",
                        "source_kind": "telegraph",
                        "publish_time": pub,
                    }
                ]
            )
        )
        # 命中：文本含完整代码
        monkeypatch.setattr(
            module,
            "match_news_to_stock",
            lambda text, pool, *, name_freq=None: ["000001.SZ"] if "000001" in text else [],
        )
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())

        evidence, coverage = asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))
        assert any(ev.source_kind == "telegraph" for ev in evidence)
        assert coverage["telegraph"]["status"] == "ok"
        assert coverage["telegraph"]["adopted"] == 1
        # §8.1 telegraph 按自然日条数分布（publish_time 归一化）
        assert coverage["telegraph"]["daily_counts"]  # 非空

    def test_telegraph_daily_counts_exposes_hole(self, monkeypatch):
        """§15.1 覆盖统计：本地快讯存在整段空洞时，按日分布必须暴露空洞。

        窗口内 Day1 与 Day3 各有 telegraph，Day2 无条目 → daily_counts keys 不得被
        填充为横跨首尾的覆盖（Day2 必须缺位，暴露该空洞）。
        """
        dao = _make_dao()
        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        day1 = datetime.datetime(2026, 9, 10, 9, 0, 0)
        day3 = datetime.datetime(2026, 9, 12, 9, 0, 0)
        dao.get_telegraph_news_for_stocks = AsyncMock(
            return_value=_candidate_df(
                [
                    {"id": 1, "title": "000001.SZ 一", "source_kind": "telegraph", "publish_time": day1},
                    {"id": 2, "title": "000001.SZ 二", "source_kind": "telegraph", "publish_time": day3},
                ]
            )
        )
        monkeypatch.setattr(
            module,
            "match_news_to_stock",
            lambda text, pool, *, name_freq=None: ["000001.SZ"] if "000001" in text else [],
        )
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())

        window_start = datetime.datetime(2026, 9, 10, 0, 0, 0)
        window_end = datetime.datetime(2026, 9, 12, 23, 59, 59)
        _evidence, coverage = asyncio.run(svc._load_evidence("000001.SZ", None, window_start, window_end, None))

        daily = coverage["telegraph"]["daily_counts"]
        # 空洞暴露：Day2 不存在条目，必须缺位而非被填充成覆盖值
        assert daily.get("2026-09-10") == 1
        assert daily.get("2026-09-12") == 1
        assert "2026-09-11" not in daily

    def test_telegraph_daily_counts_ignores_deduped_duplicates(self, monkeypatch):
        """D07-12：daily_counts 按去重后的集合计（不得遍历去重前 candidates 虚高计数）。"""
        dao = _make_dao()
        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        day = datetime.datetime(2026, 9, 10, 9, 0, 0)
        dao.get_telegraph_news_for_stocks = AsyncMock(
            return_value=_candidate_df(
                [
                    {
                        "id": 1,
                        "title": "000001.SZ 一",
                        "source_kind": "telegraph",
                        "publish_time": day,
                        "content_hash": "h1",
                    },
                    {
                        "id": 2,
                        "title": "000001.SZ 一",
                        "source_kind": "telegraph",
                        "publish_time": day,
                        "content_hash": "h1",
                    },
                ]
            )
        )
        monkeypatch.setattr(
            module,
            "match_news_to_stock",
            lambda text, pool, *, name_freq=None: ["000001.SZ"] if "000001" in text else [],
        )
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())

        _evidence, coverage = asyncio.run(svc._load_evidence("000001.SZ", None, day, day, None))

        # 两条同 content_hash 快讯去重后仅 1 条 → 按日计数为 1（修复前为 2）
        assert coverage["telegraph"]["adopted"] == 1
        assert coverage["telegraph"]["daily_counts"] == {"2026-09-10": 1}

    def test_fetch_failure_still_reads_db(self, monkeypatch):
        dao = _make_dao()

        async def boom(*a, **k):
            raise RuntimeError("net")

        monkeypatch.setattr(module.NewsFetcher, "get_stock_news_documents", boom)
        monkeypatch.setattr(module, "log_classified", _validating_log_classified)
        dao.get_market_news_documents = AsyncMock(
            return_value=_candidate_df(
                [
                    {
                        "id": 1,
                        "source_kind": "news",
                        "title": "n",
                        "content": "c",
                        "publish_time": datetime.datetime(2026, 9, 10),
                    }
                ]
            )
        )
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        pub = datetime.datetime(2026, 9, 10)

        evidence, coverage = asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))
        assert len(evidence) == 1
        assert coverage["announcement"]["status"] == "fail"
        assert coverage["news"]["status"] == "fail"

    def test_save_batch_failure_continues(self, monkeypatch):
        dao = _make_dao()
        pub = datetime.datetime(2026, 9, 10)

        async def boom(*a, **k):
            raise RuntimeError("save")

        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        dao.save_market_news_batch = AsyncMock(side_effect=boom)
        monkeypatch.setattr(module, "log_classified", _validating_log_classified)
        dao.get_market_news_documents = AsyncMock(
            return_value=_candidate_df(
                [{"id": 1, "source_kind": "news", "title": "n", "content": "c", "publish_time": pub}]
            )
        )
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())

        evidence, _ = asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))
        assert len(evidence) == 1

    def test_save_batch_failure_marks_persist_error(self, monkeypatch):
        """D07-12（R21 BT-03）：抓取成功但落库失败 → 对应来源须显式降级 persist_error。

        修复前落库异常被 `except Exception` 吞掉后 coverage 仍保留抓取侧 "ok"，
        把「已知不可信（新增材料未入库）」伪装成「正常」（UI 渲染「正常」）。
        """
        dao = _make_dao()
        pub = datetime.datetime(2026, 9, 10)

        async def boom(*a, **k):
            raise RuntimeError("save")

        monkeypatch.setattr(
            module.NewsFetcher,
            "get_stock_news_documents",
            AsyncMock(
                return_value={
                    "docs": [
                        {"source_kind": "announcement", "title": "a1"},
                        {"source_kind": "news", "title": "n1"},
                    ],
                    "coverage": {"announcement": "ok", "news": "ok"},
                }
            ),
        )
        dao.save_market_news_batch = AsyncMock(side_effect=boom)
        monkeypatch.setattr(module, "log_classified", _validating_log_classified)
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())

        evidence, coverage = asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))

        assert evidence == []
        # 落库失败的来源不得保留抓取侧 ok
        assert coverage["announcement"]["status"] == "persist_error"
        assert coverage["news"]["status"] == "persist_error"
        # 未参与落库的来源不受影响（抓取覆盖面与落库面分别记账）
        assert coverage["telegraph"]["status"] == "ok"

    def test_save_batch_engine_disposed_propagates(self, monkeypatch):
        """D07-12（R5）：save_market_news_batch 抛 EngineDisposedError 须传播，不得吞成 persist_error。"""
        dao = _make_dao()
        pub = datetime.datetime(2026, 9, 10)

        async def boom(*a, **k):
            raise EngineDisposedError("Engine disposed")

        monkeypatch.setattr(
            module.NewsFetcher,
            "get_stock_news_documents",
            AsyncMock(
                return_value={
                    "docs": [{"source_kind": "news", "title": "n1"}],
                    "coverage": {"news": "ok"},
                }
            ),
        )
        dao.save_market_news_batch = AsyncMock(side_effect=boom)
        monkeypatch.setattr(module, "log_classified", _validating_log_classified)
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())

        with pytest.raises(EngineDisposedError):  # noqa: weak-assertion R5 僵尸引擎错误须显式传播，异常类型即测试目标
            asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))

    def test_name_frequency_failure_log_keeps_placeholders(self, monkeypatch):
        """D07-12：简称索引读取失败日志须带两个 %s。

        `log_classified` 恒自动填充 code + 脱敏异常两个参数；消息缺占位符时 logging
        内部 TypeError 使该条日志丢失（故障被静默）。此处用占位符校验 spy 断言。
        """
        dao = _make_dao()
        pub = datetime.datetime(2026, 9, 10)

        async def boom(*a, **k):
            raise RuntimeError("freq-down")

        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        dao.get_stock_name_frequency = AsyncMock(side_effect=boom)
        dao.get_telegraph_news_for_stocks = AsyncMock(
            return_value=_candidate_df(
                [{"id": 9, "title": "000001.SZ 快讯", "source_kind": "telegraph", "publish_time": pub}]
            )
        )
        monkeypatch.setattr(
            module,
            "match_news_to_stock",
            lambda text, pool, *, name_freq=None: ["000001.SZ"] if "000001" in text else [],
        )
        logged = []

        def spy(*args, **kwargs):
            _validating_log_classified(*args, **kwargs)
            logged.append(args)

        monkeypatch.setattr(module, "log_classified", spy)
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())

        _evidence, coverage = asyncio.run(svc._load_evidence("000001.SZ", "平安银行", pub, pub, None))

        assert len(logged) == 1
        msg = logged[0][3]
        assert "load stock name index failed" in msg
        # 两个自动填充占位符必须存在，否则 logging 格式化 TypeError 丢日志
        assert "(%s): %s" in msg
        # 索引不可得时简称不参与匹配（宁可漏报不误报），且不失真标记 telegraph 状态
        assert coverage["telegraph"]["status"] == "ok"

    def test_telegraph_db_error_marks_db_error(self, monkeypatch):
        """对抗性检视 Major①：telegraph 快讯 DB 读取失败标记 db_error（非实时抓取 fail）。"""
        dao = _make_dao()

        async def boom(*a, **k):
            raise RuntimeError("telegraph")

        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        dao.get_telegraph_news_for_stocks = AsyncMock(side_effect=boom)
        monkeypatch.setattr(module, "log_classified", _validating_log_classified)
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        pub = datetime.datetime(2026, 9, 10)

        evidence, coverage = asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))
        assert evidence == []
        assert coverage["telegraph"]["status"] == "db_error"

    def test_documents_db_error_marks_db_error(self, monkeypatch):
        """对抗性检视 Major①：get_market_news_documents DB 故障不再被吞成空证据。

        _load_evidence 须捕获读异常并把对应来源 coverage status 置为 ``db_error``，
        不得落入 ``fail``（fail 语义是"实时抓取失败"，db_error 语义是"数据库读取失败"）。
        """
        dao = _make_dao()

        async def boom(*a, **k):
            raise RuntimeError("db-down")

        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        dao.get_market_news_documents = AsyncMock(side_effect=boom)
        dao.get_telegraph_news_for_stocks = AsyncMock(return_value=pd.DataFrame())
        monkeypatch.setattr(module, "log_classified", _validating_log_classified)
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        pub = datetime.datetime(2026, 9, 10)

        evidence, coverage = asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))
        assert evidence == []
        assert coverage["announcement"]["status"] == "db_error"
        assert coverage["news"]["status"] == "db_error"

    def test_all_sources_db_error_raises(self, monkeypatch):
        """对抗性检视 Major① + 用户决策：全部证据来源均 db_error 时抛可识别异常。"""
        dao = _make_dao()

        async def boom(*a, **k):
            raise RuntimeError("db-down")

        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        dao.get_market_news_documents = AsyncMock(side_effect=boom)
        dao.get_telegraph_news_for_stocks = AsyncMock(side_effect=boom)
        monkeypatch.setattr(module, "log_classified", _validating_log_classified)
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        pub = datetime.datetime(2026, 9, 10)

        with pytest.raises(NewsInsightSourceDbError):  # noqa: weak-assertion 全来源 DB 故障须暴露可识别异常，异常类型即测试目标
            asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))

    def test_engine_disposed_propagates_from_documents(self, monkeypatch):
        """R5：get_market_news_documents 抛 EngineDisposedError 时须传播，不得吞成 db_error。"""
        dao = _make_dao()

        async def boom(*a, **k):
            raise EngineDisposedError("Engine disposed")

        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        dao.get_market_news_documents = AsyncMock(side_effect=boom)
        dao.get_telegraph_news_for_stocks = AsyncMock(return_value=pd.DataFrame())
        monkeypatch.setattr(module, "log_classified", _validating_log_classified)
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        pub = datetime.datetime(2026, 9, 10)

        with pytest.raises(EngineDisposedError):  # noqa: weak-assertion R5 僵尸引擎错误须显式传播，异常类型即测试目标
            asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))

    def test_cancel_propagates(self, monkeypatch):
        dao = _make_dao()
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        ev = asyncio.Event()
        ev.set()
        pub = datetime.datetime(2026, 9, 10)

        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 守卫：验证 _maybe_cancel 截断协同传播 CancelledError，异常类型传播即测试目标
            asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, ev))


# --- _persist ---


class TestPersist:
    """S4 §4.2：失败写入直接交 DAO 条件 upsert 裁决（去掉先查再写）。"""

    EXEC_META = {
        "invocation_id": "abc123",
        "route_revision": 3,
        "connection_id": "conn-1",
        "connection_revision": 7,
        "actual_model": "gpt-x",
        "usage_status": "reported",
        "ai_status": "succeeded",
        "config_revision": 12,
    }

    @staticmethod
    def _persist(dao, svc, status):
        result = _result(status)
        asyncio.run(
            svc._persist("000001.SZ", "h", datetime.datetime(2026, 9, 1), datetime.datetime(2026, 9, 10), result)
        )

    def test_success_saved(self):
        dao = _make_dao()
        dao.save_news_risk_brief = AsyncMock(return_value={"written": True, "kept_success": False})
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        self._persist(dao, svc, "analyzed_with_events")
        dao.save_news_risk_brief.assert_awaited_once()
        dao.get_news_risk_brief.assert_not_awaited()

    def test_success_persists_controlled_events_dropped_summary(self):
        """D14-002：剔除摘要写入既有 coverage 质量通道（count/reason），不落未校验 fact/quote。"""
        dao = _make_dao()
        dao.save_news_risk_brief = AsyncMock(return_value={"written": True, "kept_success": False})
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        result = _result("analyzed_with_events")
        result.events_dropped = [
            {"event_type": "litigation", "fact": "未经校验的长文本A", "drop_reason": "no_valid_evidence_quote"},
            {"event_type": "debt", "fact": "未经校验的长文本B", "drop_reason": "no_valid_evidence_quote"},
        ]
        svc._attach_event_validation(result)
        asyncio.run(
            svc._persist("000001.SZ", "h", datetime.datetime(2026, 9, 1), datetime.datetime(2026, 9, 10), result)
        )
        brief = dao.save_news_risk_brief.await_args.args[0]
        assert brief["coverage"]["event_validation"] == {
            "dropped": [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 2}]
        }
        assert result.events_dropped == [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 2}]
        assert "未经校验的长文本A" not in str(brief["coverage"])

    def test_success_without_drops_records_empty_summary(self):
        """合法空（无剔除）记录 ``dropped=[]``：与旧快照未知 None 区分（R21）。"""
        dao = _make_dao()
        dao.save_news_risk_brief = AsyncMock(return_value={"written": True, "kept_success": False})
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        result = _result("analyzed_no_event")
        svc._attach_event_validation(result)
        asyncio.run(
            svc._persist("000001.SZ", "h", datetime.datetime(2026, 9, 1), datetime.datetime(2026, 9, 10), result)
        )
        brief = dao.save_news_risk_brief.await_args.args[0]
        assert brief["coverage"]["event_validation"] == {"dropped": []}
        assert result.events_dropped == []

    def test_failed_does_not_record_events_dropped(self):
        """全坏 FAIL 不写质量通道（不得把校验失败伪装成可用结果的部分剔除）。"""
        svc = NewsInsightService(market_dao=_make_dao(), ai_service=_make_ai())
        result = _result("failed")
        result.events_dropped = [{"drop_reason": "no_valid_evidence_quote"}]
        svc._attach_event_validation(result)
        assert "event_validation" not in result.coverage

    def test_success_records_generated_at_utc_naive(self, monkeypatch):
        """UIR-F05-003：新生成成功由服务侧记录生成时点（CST aware → UTC-naive 落库并回填 DTO）。"""
        t0_cst = datetime.datetime(2026, 9, 1, 10, 0, 0).replace(tzinfo=CST)
        monkeypatch.setattr(module, "get_now", lambda: t0_cst)
        dao = _make_dao()
        dao.save_news_risk_brief = AsyncMock(return_value={"written": True, "kept_success": False})
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        result = _result("analyzed_with_events")

        asyncio.run(
            svc._persist("000001.SZ", "h", datetime.datetime(2026, 9, 1), datetime.datetime(2026, 9, 10), result)
        )

        expected_utc_naive = datetime.datetime(2026, 9, 1, 2, 0, 0)
        brief = dao.save_news_risk_brief.await_args.args[0]
        assert brief["generated_at"] == expected_utc_naive
        assert result.generated_at == expected_utc_naive

    def test_existing_generated_at_not_overwritten_by_clock(self, monkeypatch):
        """已有生成时点（如 AI 侧提供）必须原样落库，不被当前时钟刷新。"""
        t0 = datetime.datetime(2026, 9, 1, 2, 0, 0)
        monkeypatch.setattr(module, "get_now", lambda: datetime.datetime(2026, 9, 16, 12, 0, 0).replace(tzinfo=CST))
        dao = _make_dao()
        dao.save_news_risk_brief = AsyncMock(return_value={"written": True, "kept_success": False})
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        result = _result("analyzed_with_events", generated_at=t0)

        asyncio.run(
            svc._persist("000001.SZ", "h", datetime.datetime(2026, 9, 1), datetime.datetime(2026, 9, 10), result)
        )

        assert dao.save_news_risk_brief.await_args.args[0]["generated_at"] == t0

    def test_success_persists_whitelisted_execution_metadata(self, caplog):
        """UIR-F05-002：8 键程序元数据落库；伪造额外键剔除（不整包透传）。"""
        dao = _make_dao()
        dao.save_news_risk_brief = AsyncMock(return_value={"written": True, "kept_success": False})
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        result = _result("analyzed_with_events", execution_metadata=dict(self.EXEC_META, forged_key="x"))

        asyncio.run(
            svc._persist("000001.SZ", "h", datetime.datetime(2026, 9, 1), datetime.datetime(2026, 9, 10), result)
        )

        brief = dao.save_news_risk_brief.await_args.args[0]
        assert brief["execution_metadata"] == self.EXEC_META
        assert any("dropped unrecognized execution_metadata keys" in r.message for r in caplog.records)

    def test_non_scalar_execution_metadata_value_dropped(self, caplog):
        """非 JSON 标量值（datetime）不得裸塞 JSONB；剔除并 warning（键名入日志，值不入，R9）。"""
        metadata = {**self.EXEC_META, "connection_id": datetime.datetime(2026, 9, 1, 2, 0, 0)}
        dao = _make_dao()
        dao.save_news_risk_brief = AsyncMock(return_value={"written": True, "kept_success": False})
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        result = _result("analyzed_with_events", execution_metadata=metadata)

        asyncio.run(
            svc._persist("000001.SZ", "h", datetime.datetime(2026, 9, 1), datetime.datetime(2026, 9, 10), result)
        )

        saved = dao.save_news_risk_brief.await_args.args[0]["execution_metadata"]
        assert "connection_id" not in saved
        assert saved["ai_status"] == "succeeded"
        assert any("connection_id" in r.message for r in caplog.records)

    def test_non_finite_float_execution_metadata_value_dropped(self, caplog):
        """NaN/inf 非 JSON 可序列化值必须剔除，避免 JSONB 写入失败。"""
        metadata = {**self.EXEC_META, "confidence_nan": float("nan"), "route_revision": float("inf")}
        dao = _make_dao()
        dao.save_news_risk_brief = AsyncMock(return_value={"written": True, "kept_success": False})
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        result = _result("analyzed_with_events", execution_metadata=metadata)

        asyncio.run(
            svc._persist("000001.SZ", "h", datetime.datetime(2026, 9, 1), datetime.datetime(2026, 9, 10), result)
        )

        saved = dao.save_news_risk_brief.await_args.args[0]["execution_metadata"]
        assert "route_revision" not in saved
        assert saved["ai_status"] == "succeeded"
        assert any("route_revision" in r.message for r in caplog.records)

    def test_legacy_chain_execution_metadata_none(self):
        """旧链成功结果无执行元数据 → None（未记录，不伪装，R21）。"""
        dao = _make_dao()
        dao.save_news_risk_brief = AsyncMock(return_value={"written": True, "kept_success": False})
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        asyncio.run(
            svc._persist(
                "000001.SZ",
                "h",
                datetime.datetime(2026, 9, 1),
                datetime.datetime(2026, 9, 10),
                _result("analyzed_with_events"),
            )
        )
        assert dao.save_news_risk_brief.await_args.args[0]["execution_metadata"] is None

    def test_failed_writes_via_conditional_upsert(self):
        """failed → 直接 save，由 DAO 条件 upsert 决定是否生效；不再先查。"""
        dao = _make_dao()
        dao.save_news_risk_brief = AsyncMock(return_value={"written": True, "kept_success": False})
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        self._persist(dao, svc, "failed")
        dao.get_news_risk_brief.assert_not_awaited()
        dao.save_news_risk_brief.assert_awaited_once()

    def test_failed_kept_success_logged(self, caplog):
        """DAO 返回 kept_success=True（既有成功快照保留）→ 记录日志，不报错。"""
        dao = _make_dao()
        dao.save_news_risk_brief = AsyncMock(return_value={"written": False, "kept_success": True})
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        self._persist(dao, svc, "failed")
        dao.save_news_risk_brief.assert_awaited_once()
        assert any("failed analysis not persisted" in r.message for r in caplog.records)

    def test_failed_written_no_keep_log(self, caplog):
        dao = _make_dao()
        dao.save_news_risk_brief = AsyncMock(return_value={"written": True, "kept_success": False})
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        self._persist(dao, svc, "failed")
        assert not any("failed analysis not persisted" in r.message for r in caplog.records)

    def test_evidence_only_not_persisted(self):
        dao = _make_dao()
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        self._persist(dao, svc, "evidence_only")
        dao.save_news_risk_brief.assert_not_awaited()

    def test_no_evidence_not_persisted(self):
        dao = _make_dao()
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        self._persist(dao, svc, "no_evidence")
        dao.save_news_risk_brief.assert_not_awaited()


def _result(
    status: str,
    evidence_ids=None,
    generated_at: datetime.datetime | None = None,
    execution_metadata: dict | None = None,
) -> NewsInsightResult:
    return NewsInsightResult(
        analysis_status=status,
        risk_level="high" if status in ("analyzed_with_events", "analyzed_no_event") else None,
        confidence=80,
        summary="s",
        events=[{"severity": "high"}] if status == "analyzed_with_events" else [],
        evidence_news_ids=evidence_ids or [1],
        coverage={},
        model_id="m",
        analysis_profile="p",
        prompt_version=NEWS_RISK_PROMPT_VERSION,
        generated_at=generated_at,
        execution_metadata=execution_metadata,
    )


# --- load_evidence_preview / label ---


class TestPreview:
    def test_missing_code_raises(self):
        svc = NewsInsightService(market_dao=_make_dao(), ai_service=_make_ai())
        with pytest.raises(ValueError):  # noqa: weak-assertion 空 ts_code 输入校验守卫，异常类型即测试目标
            asyncio.run(svc.load_evidence_preview("", None))

    def test_normal(self, monkeypatch):
        dao = _make_dao()
        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        dao.get_market_news_documents = AsyncMock(
            return_value=_candidate_df(
                [
                    {
                        "id": 1,
                        "source_kind": "news",
                        "title": "n",
                        "content": "c",
                        "publish_time": datetime.datetime(2026, 9, 10),
                    }
                ]
            )
        )
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        evidence, coverage = asyncio.run(svc.load_evidence_preview("000001.SZ", "平安银行"))
        assert len(evidence) == 1
        assert isinstance(coverage, dict)

    def test_window_label(self, monkeypatch):
        fixed = datetime.datetime(2026, 9, 16, 12, 30, 0).replace(tzinfo=CST)
        monkeypatch.setattr(module, "get_now", lambda: fixed)
        svc = NewsInsightService(market_dao=_make_dao(), ai_service=_make_ai())
        assert svc.analysis_window_label() == "2026-08-18 ~ 2026-09-16"


# --- analyze ---


def _make_svc_with_fake_load(monkeypatch, dao=None, ai=None, *, evidence, coverage=None):
    dao = dao or _make_dao()
    ai = ai or _make_ai()
    svc = NewsInsightService(market_dao=dao, ai_service=ai)
    _coverage = coverage if coverage is not None else {"announcement": {"status": "ok"}}

    async def fake_load(ts, name, ws, we, ce):
        return (list(evidence), _coverage)

    monkeypatch.setattr(svc, "_load_evidence", fake_load)
    return svc, dao, ai


class TestAnalyze:
    def test_missing_code_raises(self):
        svc = NewsInsightService(market_dao=_make_dao(), ai_service=_make_ai())
        with pytest.raises(ValueError):  # noqa: weak-assertion 空 ts_code 输入校验守卫，异常类型即测试目标
            asyncio.run(svc.analyze(""))

    def test_no_evidence(self, monkeypatch):
        svc, dao, ai = _make_svc_with_fake_load(monkeypatch, evidence=[])
        outcome = asyncio.run(svc.analyze("000001.SZ"))
        assert outcome.result.analysis_status == "no_evidence"
        assert outcome.reused is False
        ai.analyze_news_risk.assert_not_awaited()

    def test_empty_evidence_with_db_error_raises(self, monkeypatch):
        """对抗性检视 Major①：空证据 + 任一来源 db_error 时，不得落入 no_evidence。

        §8.1 不得把"未观测数据"表述为"不存在"；§10.3 数据库缓存读取失败仍可尝试即时生成。
        DB 读取故障应以可识别异常向上暴露（VM 映射 error 可重试），而非伪装 no_evidence。
        """
        svc, _dao, ai = _make_svc_with_fake_load(
            monkeypatch,
            evidence=[],
            coverage={"announcement": {"status": "db_error"}},
        )
        with pytest.raises(NewsInsightSourceDbError):  # noqa: weak-assertion db_error 须显式失败并携带故障语义，异常类型即测试目标
            asyncio.run(svc.analyze("000001.SZ"))
        ai.analyze_news_risk.assert_not_awaited()

    def test_empty_evidence_with_partial_db_error_raises(self, monkeypatch):
        """空证据但仅部分来源 db_error：仍不得伪装 no_evidence（§8.1 不得把未观测数据表述为不存在）。"""
        svc, _dao, ai = _make_svc_with_fake_load(
            monkeypatch,
            evidence=[],
            coverage={
                "announcement": {"status": "fail"},
                "news": {"status": "fail"},
                "telegraph": {"status": "db_error"},
            },
        )
        with pytest.raises(NewsInsightSourceDbError):  # noqa: weak-assertion 与 test_empty_evidence_with_db_error_raises 同理
            asyncio.run(svc.analyze("000001.SZ"))
        ai.analyze_news_risk.assert_not_awaited()

    def test_empty_evidence_without_db_error_stays_no_evidence(self, monkeypatch):
        """回归守卫：无 db_error 时空证据仍按既有契约走 no_evidence（§10.3 正常无证据）。"""
        svc, dao, ai = _make_svc_with_fake_load(
            monkeypatch,
            evidence=[],
            coverage={"announcement": {"status": "fail"}, "news": {"status": "fail"}, "telegraph": {"status": "fail"}},
        )
        outcome = asyncio.run(svc.analyze("000001.SZ"))
        assert outcome.result.analysis_status == "no_evidence"
        ai.analyze_news_risk.assert_not_awaited()

    def test_cache_hit(self, monkeypatch):
        # UIR-F05-003：同输入命中必须回读快照真实生成时点 t0，不得用读取时刻替代。
        t0 = datetime.datetime(2026, 9, 10, 2, 0, 0)
        hit = {
            "analysis_status": "analyzed_with_events",
            "risk_level": "high",
            "confidence": 70,
            "summary": "x",
            "events": [{"severity": "high"}],
            "evidence_news_ids": [1],
            "model_id": "local",
            "generated_at": t0,
            "execution_metadata": {key: f"v-{key}" for key in TestPersist.EXEC_META},
        }
        dao = _make_dao()
        dao.get_news_risk_brief = AsyncMock(return_value=hit)
        svc, _, ai = _make_svc_with_fake_load(
            monkeypatch, dao=dao, evidence=[EvidenceDocument(news_id=1, content_hash="h")]
        )
        # 读取时刻 t1 晚于生成时刻 t0：若实现用读取时刻，断言会失败。
        monkeypatch.setattr(module, "get_now", lambda: datetime.datetime(2026, 9, 16, 12, 0, 0).replace(tzinfo=CST))
        outcome = asyncio.run(svc.analyze("000001.SZ"))
        assert outcome.reused is True
        assert outcome.reuse_type == "cache_hit"
        assert outcome.result.analysis_status == "analyzed_with_events"
        assert outcome.result.risk_level == "high"
        assert outcome.result.generated_at == t0
        # UIR-F05-002：命中快照逐键回读执行元数据（不被复用路径丢弃）
        assert outcome.result.execution_metadata == {key: f"v-{key}" for key in TestPersist.EXEC_META}
        ai.analyze_news_risk.assert_not_awaited()
        # cache_hit 不重复持久化
        dao.save_news_risk_brief.assert_not_awaited()

    def test_cache_hit_old_row_null_generated_at(self, monkeypatch):
        """旧快照无 generated_at → None（未记录，R21），不得填充读取时刻。"""
        hit = {
            "analysis_status": "analyzed_with_events",
            "risk_level": "high",
            "evidence_news_ids": [1],
            "generated_at": None,
            "execution_metadata": None,
        }
        dao = _make_dao()
        dao.get_news_risk_brief = AsyncMock(return_value=hit)
        svc, _, ai = _make_svc_with_fake_load(
            monkeypatch, dao=dao, evidence=[EvidenceDocument(news_id=1, content_hash="h")]
        )
        outcome = asyncio.run(svc.analyze("000001.SZ"))
        assert outcome.reused is True
        assert outcome.result.generated_at is None
        # UIR-F05-002/R21：旧行 NULL → None（未记录），不伪装成空元数据
        assert outcome.result.execution_metadata is None

    def test_partial_drop_result_and_snapshot_use_controlled_summary(self, monkeypatch):
        """D14-002：一好一坏首次成功即返回并落库受控 count/reason（不含未校验 fact）。"""
        ai = _make_ai()
        ai.analyze_news_risk = AsyncMock(
            return_value=NewsInsightResult(
                analysis_status="analyzed_with_events",
                risk_level="high",
                confidence=80,
                summary="s",
                events=[{"severity": "high"}],
                evidence_news_ids=[1],
                coverage={"announcement": {"status": "ok"}},
                model_id="local",
                analysis_profile="",
                prompt_version=NEWS_RISK_PROMPT_VERSION,
                events_dropped=[
                    {
                        "event_type": "litigation",
                        "fact": "未校验原文",
                        "drop_reason": "no_valid_evidence_quote",
                    }
                ],
            )
        )
        dao = _make_dao()
        svc, _, _ = _make_svc_with_fake_load(
            monkeypatch, dao=dao, ai=ai, evidence=[EvidenceDocument(news_id=1, content_hash="h")]
        )
        outcome = asyncio.run(svc.analyze("000001.SZ"))
        expected = [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 1}]
        assert outcome.result.events_dropped == expected
        brief = dao.save_news_risk_brief.await_args.args[0]
        assert brief["coverage"]["event_validation"] == {"dropped": expected}
        assert "未校验原文" not in str(brief["coverage"])

    def test_cache_hit_restores_events_dropped_warning(self, monkeypatch):
        """D14-002：缓存命中从快照同源回读剔除摘要，复用不丢警告。"""
        hit = {
            "analysis_status": "analyzed_with_events",
            "risk_level": "high",
            "confidence": 70,
            "summary": "x",
            "events": [{"severity": "high"}],
            "evidence_news_ids": [1],
            "model_id": "local",
            "generated_at": datetime.datetime(2026, 9, 10, 2, 0, 0),
            "coverage": {
                "announcement": {"status": "ok"},
                "event_validation": {"dropped": [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 1}]},
            },
        }
        dao = _make_dao()
        dao.get_news_risk_brief = AsyncMock(return_value=hit)
        svc, _, ai = _make_svc_with_fake_load(
            monkeypatch, dao=dao, evidence=[EvidenceDocument(news_id=1, content_hash="h")]
        )
        outcome = asyncio.run(svc.analyze("000001.SZ"))
        assert outcome.reused is True
        assert outcome.reuse_type == "cache_hit"
        assert outcome.result.events_dropped == [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 1}]
        assert outcome.result.coverage["event_validation"] == {
            "dropped": [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 1}]
        }
        ai.analyze_news_risk.assert_not_awaited()

    def test_subset_reuse_restores_events_dropped_warning(self, monkeypatch):
        """D14-002：子集复用同样从快照回读剔除摘要。"""
        monkeypatch.setattr(ConfigHandler, "get_llm_config", lambda: {"provider": "deepseek", "model": "chat"})
        monkeypatch.setattr(ConfigHandler, "get_setting", lambda key, default=None: None)
        latest = {
            "analysis_status": "analyzed_with_events",
            "risk_level": "medium",
            "confidence": 60,
            "summary": "更完整",
            "events": [],
            "evidence_news_ids": [1, 2, 3],
            "model_id": "local",
            "analysis_profile": "cloud:deepseek/chat",
            "prompt_version": NEWS_RISK_PROMPT_VERSION,
            "generated_at": datetime.datetime(2026, 9, 8, 6, 30, 0),
            "coverage": {
                "event_validation": {"dropped": [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 3}]}
            },
        }
        dao = _make_dao()
        dao.get_news_risk_brief = AsyncMock(return_value=None)
        dao.get_latest_success_brief = AsyncMock(return_value=latest)
        svc, _, ai = _make_svc_with_fake_load(
            monkeypatch,
            dao=dao,
            evidence=[EvidenceDocument(news_id=1, content_hash="h")],
            coverage={"announcement": {"status": "db_error"}, "news": {"status": "ok"}, "telegraph": {"status": "ok"}},
        )
        outcome = asyncio.run(svc.analyze("000001.SZ"))
        assert outcome.reused is True
        assert outcome.reuse_type == "subset"
        assert outcome.result.events_dropped == [{"drop_reason": "no_valid_evidence_quote", "dropped_count": 3}]
        assert outcome.result.coverage["news"] == {"status": "ok"}
        ai.analyze_news_risk.assert_not_awaited()


# --- D5-03：未评分公告/个股新闻投递后台打分 ---


def _scoring_rows() -> list[dict]:
    pub = datetime.datetime(2026, 9, 10, 8, 0, 0)
    return [
        {
            "id": 1,
            "source_kind": "announcement",
            "title": "公告",
            "content": "正文",
            "publish_time": pub,
            "content_hash": "h1",
        },
        {"id": 2, "source_kind": "news", "title": "新闻", "content": "正文", "publish_time": pub, "content_hash": "h2"},
    ]


class TestDocumentScoringSubmission:
    def test_unscored_docs_submitted_to_scoring(self, monkeypatch, _patch_scoring_service):
        dao = _make_dao()
        rows = _scoring_rows()
        rows[1]["sentiment_score"] = 0.6
        rows[1]["sentiment_conf"] = 0.8
        dao.get_market_news_documents = AsyncMock(return_value=_candidate_df(rows))
        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        pub = datetime.datetime(2026, 9, 10, 8, 0, 0)

        asyncio.run(svc._load_evidence("000001.SZ", "平安银行", pub, pub, None))

        _patch_scoring_service.submit.assert_awaited_once()
        submitted = _patch_scoring_service.submit.await_args.args[0]
        assert [doc["id"] for doc in submitted] == [1]  # 已评分行不重复投递
        assert submitted[0]["ts_code"] == "000001.SZ"
        assert _patch_scoring_service.submit.await_args.kwargs["market_dao"] is dao

    def test_all_scored_skips_scoring(self, monkeypatch, _patch_scoring_service):
        dao = _make_dao()
        rows = _scoring_rows()
        for row in rows:
            row["sentiment_score"] = 0.1
            row["sentiment_conf"] = 0.9
        dao.get_market_news_documents = AsyncMock(return_value=_candidate_df(rows))
        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        pub = datetime.datetime(2026, 9, 10, 8, 0, 0)

        asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))

        _patch_scoring_service.submit.assert_not_awaited()

    def test_scoring_submit_failure_does_not_break_evidence(self, monkeypatch, _patch_scoring_service):
        dao = _make_dao()
        dao.get_market_news_documents = AsyncMock(return_value=_candidate_df(_scoring_rows()))
        monkeypatch.setattr(
            module.NewsFetcher, "get_stock_news_documents", AsyncMock(return_value={"docs": [], "coverage": {}})
        )
        _patch_scoring_service.submit = AsyncMock(side_effect=RuntimeError("scoring down"))
        svc = NewsInsightService(market_dao=dao, ai_service=_make_ai())
        pub = datetime.datetime(2026, 9, 10, 8, 0, 0)

        evidence, _coverage = asyncio.run(svc._load_evidence("000001.SZ", None, pub, pub, None))
        assert len(evidence) == 2  # 打分投递失败不影响证据加载

    def test_subset_reuse(self, monkeypatch):
        # UIR-F05-003：子集复用同样必须回读快照生成时点 t0。
        monkeypatch.setattr(ConfigHandler, "get_llm_config", lambda: {"provider": "deepseek", "model": "chat"})
        monkeypatch.setattr(ConfigHandler, "get_setting", lambda key, default=None: None)
        t0 = datetime.datetime(2026, 9, 8, 6, 30, 0)
        latest = {
            "analysis_status": "analyzed_with_events",
            "risk_level": "medium",
            "confidence": 60,
            "summary": "更完整",
            "events": [],
            "evidence_news_ids": [1, 2, 3],
            "model_id": "local",
            "analysis_profile": "cloud:deepseek/chat",
            "prompt_version": NEWS_RISK_PROMPT_VERSION,
            "generated_at": t0,
        }
        dao = _make_dao()
        dao.get_news_risk_brief = AsyncMock(return_value=None)
        dao.get_latest_success_brief = AsyncMock(return_value=latest)
        svc, _, ai = _make_svc_with_fake_load(
            monkeypatch,
            dao=dao,
            evidence=[EvidenceDocument(news_id=1, content_hash="h")],
            coverage={"announcement": {"status": "db_error"}, "news": {"status": "ok"}, "telegraph": {"status": "ok"}},
        )
        outcome = asyncio.run(svc.analyze("000001.SZ"))
        assert outcome.reused is True
        assert outcome.reuse_type == "subset"
        assert outcome.result.summary == "更完整"
        assert outcome.result.generated_at == t0
        ai.analyze_news_risk.assert_not_awaited()

    def test_no_subset_without_db_error(self, monkeypatch):
        """Minor 假子集：无 db_error 时证据集为既有快照真子集不得误报 reuse_type='subset'。

        去重/top-12 截取导致的真子集不是"部分来源失败"，应继续走 AI 分析而非复用历史快照。
        """
        latest = {
            "analysis_status": "analyzed_with_events",
            "risk_level": "medium",
            "confidence": 60,
            "summary": "更完整",
            "events": [],
            "evidence_news_ids": [1, 2, 3],
            "model_id": "local",
        }
        dao = _make_dao()
        dao.get_news_risk_brief = AsyncMock(return_value=None)
        dao.get_latest_success_brief = AsyncMock(return_value=latest)
        svc, _, ai = _make_svc_with_fake_load(
            monkeypatch,
            dao=dao,
            evidence=[EvidenceDocument(news_id=1, content_hash="h")],
            coverage={"announcement": {"status": "ok"}, "news": {"status": "ok"}, "telegraph": {"status": "ok"}},
        )
        outcome = asyncio.run(svc.analyze("000001.SZ"))
        assert outcome.reused is False
        assert outcome.reuse_type == "none"
        ai.analyze_news_risk.assert_awaited_once()

    @pytest.mark.parametrize(
        "override",
        [
            {"analysis_profile": "cloud:other/model"},
            {"prompt_version": "news-risk-old"},
        ],
    )
    def test_no_subset_when_profile_or_prompt_version_mismatch(self, monkeypatch, override):
        """D06-07：切换模型配置或升级 Prompt 版本后，旧快照不得静默子集复用。"""
        monkeypatch.setattr(ConfigHandler, "get_llm_config", lambda: {"provider": "deepseek", "model": "chat"})
        monkeypatch.setattr(ConfigHandler, "get_setting", lambda key, default=None: None)
        latest = {
            "analysis_status": "analyzed_with_events",
            "risk_level": "medium",
            "confidence": 60,
            "summary": "旧版本",
            "events": [],
            "evidence_news_ids": [1, 2, 3],
            "model_id": "local",
            "analysis_profile": "cloud:deepseek/chat",
            "prompt_version": NEWS_RISK_PROMPT_VERSION,
        }
        latest.update(override)
        dao = _make_dao()
        dao.get_news_risk_brief = AsyncMock(return_value=None)
        dao.get_latest_success_brief = AsyncMock(return_value=latest)
        svc, _, ai = _make_svc_with_fake_load(
            monkeypatch,
            dao=dao,
            evidence=[EvidenceDocument(news_id=1, content_hash="h")],
            coverage={"announcement": {"status": "db_error"}, "news": {"status": "ok"}, "telegraph": {"status": "ok"}},
        )
        outcome = asyncio.run(svc.analyze("000001.SZ"))
        assert outcome.reused is False
        assert outcome.reuse_type == "none"
        ai.analyze_news_risk.assert_awaited_once()

    def test_no_cache_calls_ai_and_persists(self, monkeypatch):
        dao = _make_dao()
        svc, _, ai = _make_svc_with_fake_load(
            monkeypatch, dao=dao, evidence=[EvidenceDocument(news_id=1, content_hash="h")]
        )
        result = asyncio.run(svc.analyze("000001.SZ"))
        ai.analyze_news_risk.assert_awaited_once()
        assert result.reused is False
        assert result.result.analysis_status == "analyzed_with_events"
        dao.save_news_risk_brief.assert_awaited_once()

    def test_regenerate_skips_cache(self, monkeypatch):
        hit = {
            "analysis_status": "analyzed_with_events",
            "risk_level": "high",
            "evidence_news_ids": [1],
        }
        dao = _make_dao()
        dao.get_news_risk_brief = AsyncMock(return_value=hit)
        svc, _, ai = _make_svc_with_fake_load(
            monkeypatch, dao=dao, evidence=[EvidenceDocument(news_id=1, content_hash="h")]
        )
        asyncio.run(svc.analyze("000001.SZ", regenerate=True))
        ai.analyze_news_risk.assert_awaited_once()

    def test_new_generation_records_current_time(self, monkeypatch):
        """UIR-F05-003：新生成成功时记录程序生成时点 t0（UTC-naive），并写入落库 brief。"""
        t0_cst = datetime.datetime(2026, 9, 16, 12, 30, 0).replace(tzinfo=CST)
        monkeypatch.setattr(module, "get_now", lambda: t0_cst)
        dao = _make_dao()
        svc, _, ai = _make_svc_with_fake_load(
            monkeypatch, dao=dao, evidence=[EvidenceDocument(news_id=1, content_hash="h")]
        )
        outcome = asyncio.run(svc.analyze("000001.SZ"))
        ai.analyze_news_risk.assert_awaited_once()
        assert outcome.reused is False
        expected = datetime.datetime(2026, 9, 16, 4, 30, 0)
        assert outcome.result.generated_at == expected
        brief = dao.save_news_risk_brief.await_args.args[0]
        assert brief["generated_at"] == expected


# --- F39 冻结分派（profile 与执行共用同版配置） ---


def _f39_unified_snapshot(revision: int, security_revision: int = 3) -> MagicMock:
    """构造 active 态 unified 快照（含 news_risk 路由与候选连接），config_revision 可变。"""
    snap = MagicMock()
    snap.migration_state = "active"
    snap.config_revision = revision
    snap.security_revision = security_revision
    snap.connections = (
        {
            "connection_id": "c1",
            "adapter_kind": "litellm_chat",
            "provider": "deepseek",
            "model": "chat",
            "api_base": "https://api.example.com",
            "credential_version": "v1",
            "context_window": 8192,
            "adapter_options": {"temperature": 0.2},
        },
    )
    snap.scenario_routes = (
        {
            "scenario_id": "news_risk",
            "enabled": True,
            "candidates": ["c1"],
            "task_routes": {},
        },
    )
    return snap


def _f39_dispatch(revision: int) -> MagicMock:
    dispatch = MagicMock()
    dispatch.snapshot.config_revision = revision
    return dispatch


def _install_f39(monkeypatch, snapshots: list[MagicMock], dispatches: list[MagicMock | None]):
    """安装冻结测试双读取锚：快照序列 + resolve_executor 返回序列。"""
    fake = MagicMock()
    fake.get_snapshot = AsyncMock(side_effect=snapshots)
    monkeypatch.setattr(module, "_new_config_service", lambda: fake)
    from services.ai_service import scenario_dispatch

    monkeypatch.setattr(scenario_dispatch, "resolve_executor", AsyncMock(side_effect=dispatches))


class TestFreezeProfileAndDispatch:
    """F39：_freeze_profile_and_dispatch 对齐 / 重试 / 降级 / 取消传播。"""

    @pytest.mark.asyncio
    async def test_aligned_returns_frozen_dispatch_and_unified_profile(self, monkeypatch):
        snapshot = _f39_unified_snapshot(revision=5)
        dispatch = _f39_dispatch(revision=5)
        _install_f39(monkeypatch, [snapshot], [dispatch])
        profile, frozen, fd = await NewsInsightService._freeze_profile_and_dispatch()
        assert frozen is True
        assert fd is dispatch
        assert profile == NewsInsightService._analysis_profile_from_snapshot(snapshot)

    @pytest.mark.asyncio
    async def test_revision_mismatch_retries_and_aligns(self, monkeypatch):
        """报告竞争场景回归：第 1 轮指纹快照(rev=1)与分派快照(rev=2)不同版（两次读取间
        保存配置），重试后第 2 轮同版 → 冻结，指纹取第 2 轮快照（与执行同版）。"""
        snap_a = _f39_unified_snapshot(revision=1, security_revision=3)
        snap_b = _f39_unified_snapshot(revision=2, security_revision=4)
        _install_f39(monkeypatch, [snap_a, snap_b], [_f39_dispatch(revision=2), _f39_dispatch(revision=2)])
        profile, frozen, fd = await NewsInsightService._freeze_profile_and_dispatch()
        assert frozen is True
        assert fd is not None
        assert fd.snapshot.config_revision == 2
        assert profile == NewsInsightService._analysis_profile_from_snapshot(snap_b)

    @pytest.mark.asyncio
    async def test_align_exhausted_falls_back_unfrozen(self, monkeypatch):
        snapshots = [_f39_unified_snapshot(revision=r) for r in (1, 2, 3)]
        dispatches = [_f39_dispatch(revision=r + 10) for r in (1, 2, 3)]
        _install_f39(monkeypatch, snapshots, dispatches)
        _profile, frozen, fd = await NewsInsightService._freeze_profile_and_dispatch()
        assert frozen is False
        assert fd is None

    @pytest.mark.asyncio
    async def test_dispatch_none_frozen_for_legacy_domain(self, monkeypatch):
        """新链未命中（dispatch=None）：指纹域与准入域不相交，直接冻结为旧链。"""
        snapshot = _f39_unified_snapshot(revision=5)
        _install_f39(monkeypatch, [snapshot], [None])
        profile, frozen, fd = await NewsInsightService._freeze_profile_and_dispatch()
        assert frozen is True
        assert fd is None
        assert profile == NewsInsightService._analysis_profile_from_snapshot(snapshot)

    @pytest.mark.asyncio
    async def test_snapshot_read_failure_with_no_dispatch_frozen_legacy_profile(self, monkeypatch):
        """快照读取失败 + 新链未命中 → 旧链文本指纹 + 冻结（不伪装 unified，R21）。"""
        boom = MagicMock()
        boom.get_snapshot = AsyncMock(side_effect=RuntimeError("io"))
        monkeypatch.setattr(module, "_new_config_service", lambda: boom)
        from services.ai_service import scenario_dispatch

        monkeypatch.setattr(scenario_dispatch, "resolve_executor", AsyncMock(return_value=None))
        monkeypatch.setattr(ConfigHandler, "get_llm_config", lambda: {"provider": "deepseek", "model": "chat"})
        monkeypatch.setattr(ConfigHandler, "get_setting", lambda key, default=None: None)
        profile, frozen, fd = await NewsInsightService._freeze_profile_and_dispatch()
        assert frozen is True
        assert fd is None
        assert profile == "cloud:deepseek/chat"

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self, monkeypatch):
        """R2：冻结环内取消必须传播。"""
        boom = MagicMock()
        boom.get_snapshot = AsyncMock(side_effect=asyncio.CancelledError())
        monkeypatch.setattr(module, "_new_config_service", lambda: boom)
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await NewsInsightService._freeze_profile_and_dispatch()
        # R2 强断言：CancelledError 类型原样传播，未被包装/替换（excinfo.type 身份校验）。
        assert excinfo.type is asyncio.CancelledError


class TestAnalyzeFrozenDispatchCarried:
    """F39 集成：analyze 经冻结方法取指纹并把冻结载荷随请求传给 AI 入口。"""

    def test_request_carries_frozen_load(self, monkeypatch):
        snapshot = _f39_unified_snapshot(revision=5)
        dispatch = _f39_dispatch(revision=5)
        _install_f39(monkeypatch, [snapshot], [dispatch])
        ai = _make_ai()
        svc, _dao, _unused_ai = _make_svc_with_fake_load(
            monkeypatch, ai=ai, evidence=[EvidenceDocument(news_id=1, content_hash="h")]
        )
        asyncio.run(svc.analyze("000001.SZ"))
        ai.analyze_news_risk.assert_awaited_once()
        request = ai.analyze_news_risk.await_args.args[0]
        assert request.dispatch_frozen is True
        assert request.frozen_dispatch is dispatch
        assert request.analysis_profile == NewsInsightService._analysis_profile_from_snapshot(snapshot)

    def test_request_carries_unfrozen_after_exhaustion(self, monkeypatch):
        snapshots = [_f39_unified_snapshot(revision=r) for r in (1, 2, 3)]
        dispatches = [_f39_dispatch(revision=r + 10) for r in (1, 2, 3)]
        _install_f39(monkeypatch, snapshots, dispatches)
        ai = _make_ai()
        svc, _dao, _unused_ai = _make_svc_with_fake_load(
            monkeypatch, ai=ai, evidence=[EvidenceDocument(news_id=1, content_hash="h")]
        )
        asyncio.run(svc.analyze("000001.SZ"))
        request = ai.analyze_news_risk.await_args.args[0]
        assert request.dispatch_frozen is False
        assert request.frozen_dispatch is None
