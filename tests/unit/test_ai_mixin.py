# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import pytest
import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import patch, MagicMock, AsyncMock
import pandas as pd

from data.constants import attach_column_units
from core.i18n import I18n
from strategies.ai_context import (
    PreFetchedContext,
    _build_auxiliary_data_text,
    _build_macro_context,
    _build_capital_flow_text,
    _build_financials_text,
    _build_history_text,
    _build_multi_period_financials,
    _compute_technical_structure,
)
from strategies.ai_mixin import AIStrategyMixin
from strategies.utils import safe_float
from services.ai_service.output import validate_ai_analysis_response
from utils.limit_status import get_limit_pct
from utils.technical_analysis import TechnicalAnalysis
from utils.time_utils import get_now

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _mock_ai_external_acknowledged_default_true():
    """Task 2.2: 默认所有 ai_mixin 测试视为已确认 AI 外发政策。

    现有测试不关心确认状态，默认 True 保持原行为。
    专门测试未确认行为的用例使用 ``_mock_ai_not_acknowledged`` fixture 覆盖。
    """
    with (
        patch(
            "strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged",
            return_value=True,
        ),
        patch(
            "strategies.ai_mixin.ConfigHandler.get_llm_provider",
            return_value="deepseek",
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def _legacy_admission_allowed(monkeypatch):
    """旧链批量测试前提显式化（F05 fail-closed）：准入读取必须成功且为 allowed
    （pending 未开启迁移）才走旧链——读取异常现在安静停接，不再 fail-open。"""
    from services.ai_service import scenario_dispatch

    config_service = MagicMock()
    config_service.get_snapshot = AsyncMock(
        return_value=MagicMock(migration_state="pending", migration_transition=None, scenario_routes=())
    )
    monkeypatch.setattr(scenario_dispatch, "_new_config_service", lambda: config_service)


@pytest.fixture(autouse=True)
def _mock_news_fetcher_network():
    """单测不得触发真实新闻抓取（消除跨用例的 pandas 全局选项竞态）。

    ``strategies.ai_mixin`` 的新闻预取会把 ``NewsFetcher.get_stock_news`` 提交到真实
    ``ThreadPoolManager`` IO 线程池；该函数内部的 ``_run_with_python_string_storage``
    会改写进程级 pandas 全局选项 ``pd.options.mode.string_storage``。CI 网络慢时该 IO
    线程可能存活到本用例之后（``wait_for`` 超时无法强杀底层线程），与
    ``test_news_fetcher.py::TestRunWithPythonStringStorage`` 中断言该全局选项的用例
    竞态，导致其偶发失败（``assert 'auto' == 'python'``）。``get_us_major_moves`` 同为
    真实出网（httpx 直连），一并打桩以消除 CI 网络延迟带来的 flaky。

    默认返回空值保持「无新闻/无美股上下文」语义（与既有显式打桩一致）；
    需要新闻内容或断言 as_of 传参的用例仍可在用例内自行 patch（就近覆盖本 autouse 打桩）。
    """
    with (
        patch(
            "strategies.ai_mixin.NewsFetcher.get_stock_news",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "strategies.ai_mixin.NewsFetcher.get_us_major_moves",
            new=AsyncMock(return_value=""),
        ),
    ):
        yield


@pytest.fixture
def _mock_ai_not_acknowledged():
    """review07-G1: 未确认 AI 外发政策的具名 fixture（安全门控的未确认路径专项覆盖）。

    供专门测试「用户未同意外部 AI」分支的用例使用；autouse 默认 True 之外的
    显式 opt-out 语义，防止未来新增用例误以为未确认路径已默认覆盖。
    """
    with (
        patch(
            "strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged",
            return_value=False,
        ),
        patch(
            "strategies.ai_mixin.ConfigHandler.get_llm_provider",
            return_value="deepseek",
        ),
    ):
        yield


class TestNewsFetchNetworkIsolation:
    """回归护栏：本文件不得触发真实新闻网络抓取。

    真实抓取会在 ``ThreadPoolManager`` IO 线程中经 ``_run_with_python_string_storage``
    改写进程级 pandas 全局选项 ``pd.options.mode.string_storage``，且线程可能存活到
    后续用例，污染同 worker 的 ``test_news_fetcher.py::TestRunWithPythonStringStorage``
    （CI 偶发 ``assert 'auto' == 'python'``）。此处断言 autouse 打桩确实生效，
    防止 fixture 被误删后重现该竞态（本地难以复现，仅 CI 可见）。
    """

    def test_news_fetcher_methods_are_mocked(self):
        from strategies.ai_mixin import NewsFetcher

        assert isinstance(NewsFetcher.get_stock_news, AsyncMock)
        assert isinstance(NewsFetcher.get_us_major_moves, AsyncMock)


class TestBuildResultRowFailureClassification:
    """AI-01: stock_analysis 失败分支的 dict 不得被误判为 'rejected'。

    失败 dict（带 error 字段 / ai_status="failed"）必须归类为 'failed'、
    ai_score=None，避免"AI 没跑成"被伪装成"AI 否决"。
    """

    @staticmethod
    def _row() -> dict:
        return {"ts_code": "000001.SZ", "name": "测试", "close": 10.0}

    def test_provider_failure_yields_failed_status(self):
        res = {"error": "All LLM providers unavailable", "score": None, "ai_status": "failed"}
        row = AIStrategyMixin._build_result_row(self._row(), res)
        assert row["ai_status"] == "failed"
        assert row["ai_score"] is None
        assert row["confidence"] is None
        assert "All LLM providers unavailable" in row["ai_reason"]

    def test_timeout_yields_failed_not_rejected(self):
        res = {"error": "Analysis timeout", "score": None}
        row = AIStrategyMixin._build_result_row(self._row(), res)
        assert row["ai_status"] == "failed"
        assert row["ai_score"] is None
        assert row["confidence"] is None

    def test_error_dict_without_ai_status_key_detected(self):
        # validate_ai_analysis_response 的 "Invalid response type"（score=0 无 ai_status）
        # 同样应通过 error 字段判定为 failed，而不是被 score==0 吸收为 rejected。
        res = {"error": "Invalid response type", "score": 0}
        row = AIStrategyMixin._build_result_row(self._row(), res)
        assert row["ai_status"] == "failed"
        assert row["ai_score"] is None

    def test_genuine_rejected_score_zero_still_rejected(self):
        # 回归：模型明确否决（无 error 字段）仍应为 rejected，不被失败判定误伤。
        res = {"score": 0, "summary": "no", "recommendation": "sell"}
        row = AIStrategyMixin._build_result_row(self._row(), res)
        assert row["ai_status"] == "rejected"
        assert row["ai_score"] == 0

    def test_missing_score_yields_failed_not_rejected(self):
        # D4-M1 (R21): 模型未返回 score 字段（无 error/ai_status），视为"未打分"而非"否决"。
        res = {"summary": "看好", "confidence": 80}
        row = AIStrategyMixin._build_result_row(self._row(), res)
        assert row["ai_status"] == "failed"
        assert row["ai_score"] is None
        assert row["confidence"] is None

    def test_unparseable_score_yields_failed_not_rejected(self):
        # D4-M1 (R21): 不可解析的 score（如 "high"）置 None 后按"未打分"处理，不伪装为否决。
        res = {"score": "high"}
        row = AIStrategyMixin._build_result_row(self._row(), res)
        assert row["ai_status"] == "failed"
        assert row["ai_score"] is None

    def test_unsupported_capability_boundary_not_failed(self):
        # MAJOR-04: stock_analysis 能力边界分支（如仅本地模式下个股深度分析不可用）
        # 返回 ai_status="unsupported" 且带 error 字段，必须归类为 "unsupported" 而非
        # "failed"，避免把能力边界伪装成分析失败（R21）。
        res = {
            "ai_status": "unsupported",
            "score": None,
            "confidence": None,
            "error": "仅本地模式下不支持个股深度分析（需云端 LLM）",
        }
        row = AIStrategyMixin._build_result_row(self._row(), res)
        assert row["ai_status"] == "unsupported"
        assert row["ai_score"] is None
        assert row["confidence"] is None
        assert "仅本地模式下不支持个股深度分析" in row["ai_reason"]

    @pytest.mark.parametrize("status", ["budget_blocked", "policy_blocked", "unavailable"])
    def test_new_track_explicit_status_not_overwritten_as_failed(self, status):
        """D6-05/R21: 新链显式枚举状态带 error 字段时不得被覆写为 "failed"。"""
        res = {
            "ai_status": status,
            "score": None,
            "confidence": None,
            "conclusion_label": "buy",  # 不应残留：显式状态分支结论不适用
            "error": "scenario chain reason",
        }
        row = AIStrategyMixin._build_result_row(self._row(), res)
        assert row["ai_status"] == status
        assert row["ai_score"] is None
        assert row["confidence"] is None
        assert row["conclusion_label"] is None
        assert row["ai_reason"] == "scenario chain reason"


class ConcreteStrategy(AIStrategyMixin):
    key = "test_strategy"

    def __init__(self):
        super().__init__()

    def get_ai_context(self, row):
        return f"Test context for {row.get('ts_code', '?')}"


class _RiskCheckStrategy(ConcreteStrategy):
    """SC-02: 模拟 get_ai_context 承载定性风险检查职责的策略（ai_risk_check_in_prompt=True）。"""

    ai_risk_check_in_prompt = True


def _make_mock_dp(*, is_cancelled: bool = False, trade_date: str | None = None) -> MagicMock:
    """创建完整的 mock DataProcessor，所有 cache 异步方法均设为 AsyncMock。"""
    dp = MagicMock()
    dp.is_cancelled = MagicMock(return_value=is_cancelled)
    dp.cache = MagicMock()
    dp.cache.get_concepts = AsyncMock(return_value={})
    dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
    dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
    dp.cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
    dp.cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
    dp.cache.get_top_inst_batch = AsyncMock(return_value=pd.DataFrame())
    dp.cache.prefetch_auxiliary_data = AsyncMock(return_value={})
    dp.cache.get_macro_economy = AsyncMock(return_value=None)
    dp.cache.get_shibor_latest = AsyncMock(return_value=None)
    dp.get_latest_trade_date = AsyncMock(return_value=trade_date or "20240118")
    dp.get_stock_history = AsyncMock(return_value=pd.DataFrame())
    # D3-07：默认提供覆盖完整的交易日历，使学习样本 cutoff 按交易日口径可解析。
    dp.trade_calendar = MagicMock()
    dp.trade_calendar.get_latest_trade_date = AsyncMock(return_value=datetime.date(2024, 1, 18))
    dp.trade_calendar.get_trade_dates_with_coverage = AsyncMock(
        return_value=SimpleNamespace(
            dates=[
                datetime.date(2024, 1, 8),
                datetime.date(2024, 1, 9),
                datetime.date(2024, 1, 10),
                datetime.date(2024, 1, 11),
                datetime.date(2024, 1, 12),
                datetime.date(2024, 1, 15),
                datetime.date(2024, 1, 16),
                datetime.date(2024, 1, 17),
            ],
            complete=True,
        )
    )
    return dp


class TestPreFetchedContext:
    def test_default_values(self):
        ctx = PreFetchedContext()
        assert ctx.capital == {}
        assert ctx.history == {}
        assert ctx.concepts_map == {}
        assert ctx.news_tasks == {}
        assert ctx.history_context == ""
        assert ctx.global_context == ""
        assert ctx.trade_date is None
        assert ctx.indicators.empty
        assert ctx.sector_stats == {}
        assert ctx.market_context == {}
        assert ctx.market_context_str == ""

    def test_with_values(self):
        ctx = PreFetchedContext(
            capital={"moneyflow_df": pd.DataFrame()},
            history={"000001.SZ": pd.DataFrame()},
            concepts_map={"000001.SZ": ["概念1", "概念2"]},
            trade_date=datetime.date(2024, 3, 21),
        )
        assert "moneyflow_df" in ctx.capital
        assert "000001.SZ" in ctx.history
        assert len(ctx.concepts_map) == 1
        assert ctx.trade_date == datetime.date(2024, 3, 21)


class TestAIStrategyMixinInit:
    def test_init(self):
        s = ConcreteStrategy()
        assert s._context_builders == {}
        assert s._history_cache is not None

    def test_register_context_builder(self):
        s = ConcreteStrategy()
        s.register_context_builder("test", lambda row, pf: ("test context", True))
        assert "test" in s._context_builders


class TestHistoryCacheByteLimitation:
    """Issue D5-5: _history_cache 以字节数限容而非条目数。"""

    def test_history_cache_defaults(self):
        """AIStrategyMixin 默认初始化为 128MB 字节上限且保留 _HISTORY_CACHE_MAX 兼容（D5-5）。"""
        from strategies.ai_mixin import AIStrategyMixin

        s = ConcreteStrategy()
        assert AIStrategyMixin._HISTORY_CACHE_MAX == 4
        assert AIStrategyMixin._HISTORY_CACHE_MAX_BYTES == 128 * 1024 * 1024
        assert s._history_cache.maxsize == 128 * 1024 * 1024

    def test_history_cache_tracks_memory_bytes(self):
        """_history_cache 必须按实际内存字节跟踪容量，currsize 等于 DataFrame 字节数（D5-5）。"""
        from strategies.ai_mixin import _dataframe_sizeof

        s = ConcreteStrategy()
        df = pd.DataFrame({"close": [10.0, 11.0, 12.0], "vol": [100, 200, 300]})
        df_bytes = _dataframe_sizeof(df)
        assert df_bytes > 50  # 确保不是默认的 1

        s._history_cache["test_key"] = df
        assert len(s._history_cache) == 1
        assert s._history_cache.currsize == df_bytes

    def test_history_cache_evicts_by_bytes(self):
        """当总字节数超过 maxsize 时发生淘汰，防止多个大 DataFrame 造成 OOM（D5-5）。"""
        from cachetools import TTLCache
        from strategies.ai_mixin import _dataframe_sizeof

        s = ConcreteStrategy()
        df1 = pd.DataFrame({"close": list(range(50))})
        df1_bytes = _dataframe_sizeof(df1)

        # 设置仅能容纳约 1.5 个 df1 的小缓存
        s._history_cache = TTLCache(maxsize=int(df1_bytes * 1.5), ttl=120, getsizeof=_dataframe_sizeof)

        s._history_cache["k1"] = df1
        assert "k1" in s._history_cache

        df2 = pd.DataFrame({"close": list(range(50))})
        s._history_cache["k2"] = df2
        # k1 应因总字节数超限被 LRU 淘汰
        assert "k1" not in s._history_cache
        assert "k2" in s._history_cache

    def test_dataframe_sizeof_fallbacks(self):
        """_dataframe_sizeof 针对非 DataFrame 及异常情况的安全回退（D5-5）。"""
        import sys
        from strategies.ai_mixin import _dataframe_sizeof

        # 非 DataFrame 类型（如字符串、数字、None）
        str_size = _dataframe_sizeof("test_string")
        assert str_size == sys.getsizeof("test_string")
        assert _dataframe_sizeof(None) >= 1

        # DataFrame 模拟 memory_usage 抛错
        mock_df = MagicMock(spec=pd.DataFrame)
        mock_df.memory_usage.side_effect = RuntimeError("memory_usage failed")
        fallback_size = _dataframe_sizeof(mock_df)
        assert fallback_size >= 1

    @pytest.mark.asyncio
    async def test_run_ai_analysis_oversized_history_skips_cache(self, caplog):
        """run_ai_analysis 在全量历史超大超出缓存上限时安全跳过缓存并记录 warning（D5-5）。"""
        import logging
        from cachetools import TTLCache
        from strategies.ai_mixin import _dataframe_sizeof

        s = ConcreteStrategy()
        # 将缓存容量强制设为极小（10 字节），使任何 DataFrame 均超限触发 ValueError
        s._history_cache = TTLCache(maxsize=10, ttl=120, getsizeof=_dataframe_sizeof)

        dp = _make_mock_dp()
        dummy_history = pd.DataFrame({"ts_code": ["000001.SZ", "000001.SZ", "000001.SZ"], "close": [10.0, 11.0, 12.0]})
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=dummy_history)

        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "close": [12.0]})
        context = {"data_processor": dp}

        with (
            caplog.at_level(logging.WARNING),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("strategies.ai_mixin.NewsFetcher.get_us_major_moves", new=AsyncMock(return_value="")),
            patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("strategies.ai_mixin.ConfigHandler.get_llm_provider", return_value="deepseek"),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance

            # 运行分析：不应崩溃，顺利完成分析
            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 1

        # 验证触发了跳过缓存的 warning
        assert "exceeds cache max size" in caplog.text
        assert len(s._history_cache) == 0


class TestAIConcurrencyStreamFeedback:
    """Issue D5-6: 并发模式下流式输出状态反馈与实时卡片/进度更新。"""

    @pytest.mark.asyncio
    async def test_concurrency_info_progress_and_log_when_concurrency_gt_1(self, caplog):
        """当并发 > 1 时，on_progress 收到 ai_progress_concurrent_info 且记录提示日志（D5-6）。"""
        import logging
        from core.i18n import Message

        s = ConcreteStrategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "close": [10.0]})
        progress_calls = []

        def on_progress(cur, total, msg):
            progress_calls.append((cur, total, msg))

        context = {
            "data_processor": dp,
            "on_progress": on_progress,
        }

        with (
            caplog.at_level(logging.INFO),
            patch("strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis", return_value=3),
            patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("strategies.ai_mixin.ConfigHandler.get_llm_provider", return_value="deepseek"),
            patch("strategies.ai_mixin.NewsFetcher.get_us_major_moves", new=AsyncMock(return_value="")),
            # 新闻预取 mock：单测不得依赖真实网络（CI 网络耗时不可控，曾致同类用例 flaky）
            patch("strategies.ai_mixin.NewsFetcher.get_stock_news", new=AsyncMock(return_value=[])),
            patch("strategies.ai_mixin.AIService") as mock_ai,
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(return_value={"score": 80, "summary": "good", "decision": "Buy"})
            mock_ai.return_value = mock_ai_instance

            res = await s.run_ai_analysis(candidates, context)
            assert len(res) == 1

        # 检查初始 progress 消息为 ai_progress_concurrent_info 并携带 concurrency=3
        assert len(progress_calls) >= 1
        init_call = progress_calls[0]
        assert isinstance(init_call[2], Message)
        assert init_call[2].key == "ai_progress_concurrent_info"
        assert init_call[2].params.get("concurrency") == 3

        # 检查记录了并发流式受限的解释日志
        assert "Concurrent analysis enabled" in caplog.text

    @pytest.mark.asyncio
    async def test_single_concurrency_uses_standard_init(self):
        """当并发 == 1 时，on_progress 收到标准 ai_progress_init（D5-6）。"""
        from core.i18n import Message

        s = ConcreteStrategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "close": [10.0]})
        progress_calls = []

        def on_progress(cur, total, msg):
            progress_calls.append((cur, total, msg))

        context = {
            "data_processor": dp,
            "on_progress": on_progress,
        }

        with (
            patch("strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis", return_value=1),
            patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("strategies.ai_mixin.ConfigHandler.get_llm_provider", return_value="deepseek"),
            patch("strategies.ai_mixin.NewsFetcher.get_us_major_moves", new=AsyncMock(return_value="")),
            # 新闻预取 mock：单测不得依赖真实网络（CI 网络耗时不可控，曾致同类用例 flaky）
            patch("strategies.ai_mixin.NewsFetcher.get_stock_news", new=AsyncMock(return_value=[])),
            patch("strategies.ai_mixin.AIService") as mock_ai,
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(return_value={"score": 80, "summary": "good", "decision": "Buy"})
            mock_ai.return_value = mock_ai_instance

            res = await s.run_ai_analysis(candidates, context)
            assert len(res) == 1

        assert len(progress_calls) >= 1
        init_call = progress_calls[0]
        assert isinstance(init_call[2], Message)
        assert init_call[2].key == "ai_progress_init"

    @pytest.mark.asyncio
    async def test_realtime_on_result_and_on_progress_per_stock(self):
        """多并发模式下单股完成立即触发 on_result 与 on_progress，无重复调用（D5-6）。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "name": ["平安银行", "万科A"],
                "close": [10.0, 15.0],
            }
        )
        result_calls = []
        progress_calls = []
        c1_completed_event = asyncio.Event()

        def on_result(row):
            result_calls.append(row)
            if row.get("ts_code") == "000001.SZ":
                c1_completed_event.set()

        def on_progress(cur, total, msg):
            progress_calls.append((cur, total))

        context = {
            "data_processor": dp,
            "on_result": on_result,
            "on_progress": on_progress,
        }

        async def mock_analyze(stock_info, *args, **kwargs):
            ts_code = stock_info.get("ts_code")
            if ts_code == "000001.SZ":
                return {"score": 75, "summary": "ok", "decision": "Hold"}
            else:
                # 必须等 candidate 1 触发 on_result 并 set event 后才完成；若不是实时触发将死锁超时
                await asyncio.wait_for(c1_completed_event.wait(), timeout=2.0)
                return {"score": 85, "summary": "good", "decision": "Buy"}

        with (
            patch("strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis", return_value=2),
            patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("strategies.ai_mixin.ConfigHandler.get_llm_provider", return_value="deepseek"),
            patch("strategies.ai_mixin.NewsFetcher.get_us_major_moves", new=AsyncMock(return_value="")),
            # 新闻预取必须 mock（CI 实测真实网络 6.81s）：000001.SZ 的 on_result 依赖其新闻
            # 预取完成，若晚于 000002.SZ 的 2s 等待门限，000002.SZ 超时软失败 → 本用例 flaky。
            patch("strategies.ai_mixin.NewsFetcher.get_stock_news", new=AsyncMock(return_value=[])),
            patch("strategies.ai_mixin.AIService") as mock_ai,
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = mock_analyze
            mock_ai.return_value = mock_ai_instance

            res = await s.run_ai_analysis(candidates, context)
            assert len(res) == 2

        # 验证 on_result 被精确调用 2 次（没有多余的重复调用）
        assert len(result_calls) == 2
        # 验证包含初始 progress 以及每个任务完成时的 progress (1, 2), (2, 2)
        assert (1, 2) in progress_calls
        assert (2, 2) in progress_calls


class TestAIStrategyMixinSortForAI:
    def test_single_row(self):
        s = ConcreteStrategy()
        df = pd.DataFrame({"ts_code": ["000001.SZ"]})
        result = s._sort_for_ai(df)
        assert len(result) == 1

    def test_preserves_input_order_with_total_mv_col(self):
        # D2-M2: 默认可不再按市值排序，保留策略 _filter_logic 的业务排序。
        s = ConcreteStrategy()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "total_mv": [100.0, 200.0],
            }
        )
        result = s._sort_for_ai(df)
        assert list(result["ts_code"]) == ["000001.SZ", "000002.SZ"]

    def test_preserves_input_order_with_vol_col(self):
        # D2-M2: 默认可不再按成交量排序。
        s = ConcreteStrategy()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "vol": [1000.0, 2000.0],
            }
        )
        result = s._sort_for_ai(df)
        assert list(result["ts_code"]) == ["000001.SZ", "000002.SZ"]

    def test_preserves_order_descending_input(self):
        # D2-M2: 即使输入含 total_mv，也不注入大盘股偏好，保持原顺序。
        df = pd.DataFrame({"ts_code": ["A", "B", "C"], "total_mv": [100, 500, 200]})
        result = AIStrategyMixin()._sort_for_ai(df)
        assert list(result["ts_code"]) == ["A", "B", "C"]

    def test_preserves_order_when_no_mv(self):
        # D2-M2: 即使输入含 vol，也不注入成交量偏好，保持原顺序。
        df = pd.DataFrame({"ts_code": ["A", "B", "C"], "vol": [1000, 5000, 2000]})
        result = AIStrategyMixin()._sort_for_ai(df)
        assert list(result["ts_code"]) == ["A", "B", "C"]

    def test_empty_dataframe_returns_empty(self):
        df = pd.DataFrame()
        result = AIStrategyMixin()._sort_for_ai(df)
        assert result.empty

    def test_no_sort_columns_returns_original(self):
        df = pd.DataFrame({"ts_code": ["A", "B", "C"], "close": [10.0, 20.0, 15.0]})
        result = AIStrategyMixin()._sort_for_ai(df)
        assert list(result["ts_code"]) == ["A", "B", "C"]


class TestComputeTechnicalStructure:
    def test_empty_df(self):
        result = _compute_technical_structure(pd.DataFrame())
        assert result["ma_alignment"] == "数据不足"
        assert result["volume_trend"] == "数据不足"
        assert result["price_trend_5d"] == "数据不足"

    def test_none_history(self):
        result = _compute_technical_structure(None)
        assert result["ma_alignment"] == "数据不足"
        assert result["volume_trend"] == "数据不足"

    def test_insufficient_data(self):
        df = pd.DataFrame(
            {
                "trade_date": ["20240610"],
                "close": [10.0],
            }
        )
        result = _compute_technical_structure(df)
        assert result["ma_alignment"] == "数据不足"

    def test_unknown_adj_factor_degrades_to_insufficient(self):
        """UIR-X01-105 / R21：复权因子未知 → 结构字段显式「数据不足」，不伪造 0.0% 趋势。"""
        n = 25
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, n + 1)],
                "close": [10.0 + i * 0.5 for i in range(n)],
                "vol": [1000.0] * n,
                "adj_factor": [None] * n,
            }
        )
        result = _compute_technical_structure(df, 1.5)
        assert result["ma_alignment"] == "数据不足"
        assert result["volume_trend"] == "数据不足"
        assert result["price_trend_5d"] == "数据不足"

    def test_sufficient_data(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, 26)],
                "close": [10.0 + i * 0.5 for i in range(25)],
                "vol": [1000.0] * 25,
            }
        )
        result = _compute_technical_structure(df, 1.5)
        assert "ma_alignment" in result
        assert "volume_trend" in result
        assert "price_trend_5d" in result

    def test_bullish_alignment(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 31)],
                "close": [10.0 + i * 0.1 for i in range(30)],
                "vol": [1000000 + i * 10000 for i in range(30)],
            }
        )
        result = _compute_technical_structure(df)
        assert "多头排列" in result["ma_alignment"]

    def test_bearish_alignment(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 31)],
                "close": [15.0 - i * 0.1 for i in range(30)],
                "vol": [1000000 + i * 10000 for i in range(30)],
            }
        )
        result = _compute_technical_structure(df)
        assert "空头排列" in result["ma_alignment"]

    def test_missing_volume_column(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 31)],
                "close": [10.0 + i * 0.1 for i in range(30)],
            }
        )
        result = _compute_technical_structure(df)
        assert result["volume_trend"] == "数据不足"

    def test_zero_division_guard(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 31)],
                "close": [0.0] * 30,
                "vol": [0.0] * 30,
            }
        )
        result = _compute_technical_structure(df)
        assert result["ma_alignment"] != "计算错误" or "数据不足" in result["ma_alignment"]

    def test_with_adj_factor(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 31)],
                "close": [10.0 + i * 0.1 for i in range(30)],
                "vol": [1000000 + i * 10000 for i in range(30)],
                "adj_factor": [1.0] * 30,
            }
        )
        result = _compute_technical_structure(df)
        assert result["ma_alignment"] != "数据不足"

    def test_nan_close_does_not_produce_nan_pct(self):
        """F4-ST-003: NaN close 不应输出 "nan%" 到 AI prompt。

        修复前：current_price/ma20 为 NaN 时，deviation/pct_5d 计算为 NaN，
        f"{deviation:+.1f}%" 输出 "nan%"，污染 AI prompt。
        修复后：NaN 检查降级为 i18n 占位或 0.0。
        """
        import numpy as np

        # 构造含 NaN close 的数据（最后 5 天含 NaN）
        closes = [10.0 + i * 0.1 for i in range(25)] + [np.nan] * 5
        df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 31)],
                "close": closes,
                "vol": [1000000.0] * 30,
            }
        )
        result = _compute_technical_structure(df)

        # F4-ST-003: 任何字段都不应含 "nan"
        for key, value in result.items():
            assert "nan" not in str(value).lower(), f"F4-ST-003 违规：{key} 含 'nan': {value}"
        # D04-08/R21: 尾日价格缺失时 5 日涨跌保留缺失语义，渲染 N/A 而非 0.0%
        assert "N/A" in result["price_trend_5d"]
        assert "+0.0%" not in result["price_trend_5d"]

    def test_short_history_marks_ma_insufficient(self):
        """5~9 根 K 线：MA20 不可算，均线字段降级为「数据不足」而非冒充交叉。"""

        n = 6
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, n + 1)],
                "close": [10.0 + i for i in range(n)],
                "vol": [1000.0] * n,
            }
        )

        result = _compute_technical_structure(df)

        assert result["ma_alignment"] == I18n.get("ai_ma_insufficient")
        assert result["volume_trend"] == I18n.get("ai_data_insufficient")

    def test_volume_expand_uses_threshold(self):
        n = 25
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, n + 1)],
                "close": [10.0 + i * 0.1 for i in range(n)],
                "vol": [100.0] * 20 + [1000.0] * 5,
            }
        )

        result = _compute_technical_structure(df, 1.5)

        assert "放量" in result["volume_trend"]

    def test_volume_shrink_is_reported(self):
        n = 25
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, n + 1)],
                "close": [10.0 + i * 0.1 for i in range(n)],
                "vol": [1000.0] * 20 + [100.0] * 5,
            }
        )

        result = _compute_technical_structure(df, 1.5)

        assert "缩量" in result["volume_trend"]

    def test_volume_expand_25x_hits_expand_branch(self):
        """D04-02：前 5 日均量 100、近 5 日 250（2.5 倍放量）必须命中放量分支。

        旧口径分母含分子（近 10 日均量），比值恒 < 2，2.5 倍真实放量被算成 1.43 并误报
        「平稳」；改为非重叠窗口后比值为 2.50。
        """

        n = 25
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, n + 1)],
                "close": [10.0 + i * 0.1 for i in range(n)],
                "vol": [100.0] * 20 + [250.0] * 5,
            }
        )

        result = _compute_technical_structure(df)

        assert "放量" in result["volume_trend"]
        assert "2.50" in result["volume_trend"]

    def test_volume_ratio_reaches_two(self):
        """D04-02：比值 2.0（旧公式的数学上界）现可实际达到，不再是死区间。"""

        n = 25
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, n + 1)],
                "close": [10.0 + i * 0.1 for i in range(n)],
                "vol": [100.0] * 20 + [200.0] * 5,
            }
        )

        result = _compute_technical_structure(df)

        assert "放量" in result["volume_trend"]
        assert "2.00" in result["volume_trend"]

    def test_volume_shrink_below_point_seven(self):
        """D04-02：近 5 日均量 60、前 5 日均量 100（比值 0.60 < 0.7）命中缩量分支。"""

        n = 25
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, n + 1)],
                "close": [10.0 + i * 0.1 for i in range(n)],
                "vol": [100.0] * 20 + [60.0] * 5,
            }
        )

        result = _compute_technical_structure(df)

        assert "缩量" in result["volume_trend"]
        assert "0.60" in result["volume_trend"]

    def test_all_nan_volume_degrades_to_no_data(self):
        """D04-02：成交量整列缺失 → 无数据占位，不产出 nan/inf 比值。"""

        import numpy as np

        n = 25
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, n + 1)],
                "close": [10.0 + i * 0.1 for i in range(n)],
                "vol": [np.nan] * n,
            }
        )

        result = _compute_technical_structure(df)

        assert result["volume_trend"] == I18n.get("ai_vol_no_data")

    def test_zero_prior_average_volume_degrades_to_no_data(self):
        """D04-02：前 5 日均量为 0（停牌零量）时比值不可得 → 无数据占位，不得伪装成缩量/平稳。"""

        n = 25
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, n + 1)],
                "close": [10.0 + i * 0.1 for i in range(n)],
                "vol": [100.0] * 15 + [0.0] * 5 + [100.0] * 5,
            }
        )

        result = _compute_technical_structure(df)

        assert result["volume_trend"] == I18n.get("ai_vol_no_data")

    def test_nan_volume_ratio_degrades_to_no_data(self):
        """M17/F7：尾 5 日量能全缺 → 比值 NaN，降级为「无数据」而非「量能平稳」。"""

        n = 25
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, n + 1)],
                "close": [10.0 + i * 0.1 for i in range(n)],
                "vol": [1000.0] * 20 + [float("nan")] * 5,
            }
        )

        result = _compute_technical_structure(df, 1.5)

        assert result["volume_trend"] == I18n.get("ai_vol_no_data")

    def test_unexpected_failure_degrades_to_calc_error(self, caplog):
        """结构计算异常不外抛：三字段降级为「计算错误」占位。"""

        n = 25
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, n + 1)],
                "vol": [1000.0] * n,
            }
        )

        with caplog.at_level("WARNING", logger="strategies.ai_context.technical"):
            result = _compute_technical_structure(df)

        assert result["ma_alignment"] == I18n.get("ai_calc_error")
        assert result["volume_trend"] == I18n.get("ai_calc_error")
        assert result["price_trend_5d"] == I18n.get("ai_calc_error")

    def test_system_severity_failure_logs_error(self, monkeypatch, caplog):
        """系统类异常按严重度记 ERROR（含堆栈），仍不向调用方抛错。"""

        n = 25
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, n + 1)],
                "vol": [1000.0] * n,
            }
        )
        monkeypatch.setattr("strategies.ai_context.technical.classify_severity", lambda _exc: "system")

        with caplog.at_level("ERROR", logger="strategies.ai_context.technical"):
            result = _compute_technical_structure(df)

        assert result["ma_alignment"] == I18n.get("ai_calc_error")
        assert any(record.levelname == "ERROR" for record in caplog.records)


class TestGetLimitPct:
    """涨跌停幅度降级规则（正本迁至 utils.limit_status，MAJOR-02）。"""

    def test_main_board_st_stock(self):
        # ST 仅主板适用 5%
        assert get_limit_pct("000001.SZ", "ST某某") == 5.0

    def test_main_board_star_st_stock(self):
        assert get_limit_pct("000001.SZ", "*ST某某") == 5.0

    def test_main_board_sh_st(self):
        assert get_limit_pct("600001.SH", "ST某某") == 5.0

    def test_gem_st_still_20(self):
        # 创业板 ST 与板块一致 20%（非主板 5%）
        assert get_limit_pct("300001.SZ", "ST某某") == 20.0

    def test_gem_301_no_st(self):
        assert get_limit_pct("301001.SZ") == 20.0

    def test_star_st_still_20(self):
        # 科创板 ST 与板块一致 20%
        assert get_limit_pct("688001.SH", "ST某某") == 20.0

    def test_bse_8_prefix(self):
        assert get_limit_pct("830001.BJ") == 30.0

    def test_bse_4_prefix(self):
        assert get_limit_pct("430001.BJ") == 30.0

    def test_bse_920_prefix(self):
        assert get_limit_pct("920001.BJ") == 30.0

    def test_bse_st_still_30(self):
        assert get_limit_pct("830001.BJ", "ST某某") == 30.0

    def test_gem_stock(self):
        assert get_limit_pct("300001.SZ") == 20.0

    def test_star_stock(self):
        assert get_limit_pct("688001.SH") == 20.0

    def test_main_board_sz(self):
        assert get_limit_pct("000001.SZ") == 10.0

    def test_main_board_sh(self):
        assert get_limit_pct("600001.SH") == 10.0

    def test_unknown_returns_none(self):
        # R21：无法判定不猜
        assert get_limit_pct("") is None
        assert get_limit_pct("000001") is None


class TestBuildHistoryText:
    def test_empty_df(self):
        result = _build_history_text(pd.DataFrame())
        assert result == I18n.get("ai_history_insufficient")

    def test_none_history(self):
        result = _build_history_text(None)
        assert result == I18n.get("ai_history_insufficient")

    def test_insufficient_data(self):
        df = pd.DataFrame(
            {
                "trade_date": ["20240610", "20240611"],
                "close": [10.0, 11.0],
            }
        )
        result = _build_history_text(df)
        assert result == I18n.get("ai_history_insufficient")

    def test_with_data(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202406{i:02d}" for i in range(1, 26)],
                "close": [10.0 + i * 0.5 for i in range(25)],
                "vol": [1000.0] * 25,
                "pct_chg": [1.0] * 25,
            }
        )
        result = _build_history_text(df, ts_code="000001.SZ", stock_name="测试")
        assert len(result) > 0

    def test_valid_history(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 61)],
                "close": [10.0 + i * 0.1 for i in range(60)],
                "vol": [1000000 + i * 10000 for i in range(60)],
                "pct_chg": [1.0] * 60,
            }
        )
        result = _build_history_text(df)
        assert "趋势与波动特征" in result
        assert "量价配合" in result

    def test_with_limit_up(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 61)],
                "close": [10.0 + i * 0.1 for i in range(60)],
                "vol": [1000000 + i * 10000 for i in range(60)],
                "pct_chg": [1.0] * 57 + [9.9, 9.8, 10.0],
            }
        )
        result = _build_history_text(df, "000001.SZ", "测试股票")
        assert "涨停" in result

    def test_with_limit_down(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 61)],
                "close": [15.0 - i * 0.1 for i in range(60)],
                "vol": [1000000 + i * 10000 for i in range(60)],
                "pct_chg": [-1.0] * 57 + [-9.9, -9.8, -10.0],
            }
        )
        result = _build_history_text(df, "000001.SZ", "测试股票")
        assert "跌停" in result

    def test_missing_pct_chg(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 61)],
                "close": [10.0 + i * 0.1 for i in range(60)],
                "vol": [1000000 + i * 10000 for i in range(60)],
            }
        )
        result = _build_history_text(df)
        assert "趋势与波动特征" in result

    def test_with_adj_factor(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 61)],
                "close": [10.0 + i * 0.1 for i in range(60)],
                "vol": [1000000 + i * 10000 for i in range(60)],
                "adj_factor": [1.0 + i * 0.001 for i in range(60)],
            }
        )
        result = _build_history_text(df)
        assert result != ""

    def test_nan_values_in_pct_chg(self):
        df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 61)],
                "close": [10.0 + i * 0.1 for i in range(60)],
                "vol": [1000000 + i * 10000 for i in range(60)],
                "pct_chg": [1.0] * 30 + [float("nan")] * 30,
            }
        )
        result = _build_history_text(df)
        assert result != ""


class TestGetContextBlocks:
    def test_empty(self):
        s = ConcreteStrategy()
        assert s.get_context_blocks() == []

    def test_with_builders(self):
        s = ConcreteStrategy()
        s.register_context_builder("test1", lambda r, p: ("", False))
        s.register_context_builder("test2", lambda r, p: ("", False))
        blocks = s.get_context_blocks()
        assert "test1" in blocks
        assert "test2" in blocks

    def test_multiple_registrations(self):
        s = ConcreteStrategy()
        s.register_context_builder("test", lambda r, p: ("v1", True))
        s.register_context_builder("test", lambda r, p: ("v2", True))
        assert len(s._context_builders) == 1
        result = s._context_builders["test"]({}, PreFetchedContext())
        assert result == ("v2", True)


class TestShouldIncludeGlobalContext:
    def test_default(self):
        s = ConcreteStrategy()
        assert s.should_include_global_context() is True


class TestShouldIncludeLearningContext:
    def test_default(self):
        s = ConcreteStrategy()
        assert s.should_include_learning_context() is True


class TestGetAiContext:
    def test_default(self):
        s = ConcreteStrategy()
        result = s.get_ai_context({"ts_code": "000001.SZ"})
        assert "000001.SZ" in result


class TestAiEnabledStrategiesOverrideGetAiContext:
    """D2-M3 举一反三门禁：enable_ai_analysis=True 的策略必须覆写 get_ai_context。

    AIStrategyMixin 契约「Subclasses MUST override get_ai_context(row)」，未覆写则走
    基类默认空串实现，AI 拿到通用上下文而不知该股被选中的原因（context vacuum）。
    """

    def test_all_ai_enabled_strategies_override(self):
        import strategies.fundamental  # noqa: F401
        import strategies.market  # noqa: F401
        import strategies.oversold_strategy  # noqa: F401
        from strategies.base_strategy import get_strategy_registry

        registry = get_strategy_registry()
        assert registry, "真实策略注册表不应为空"
        unnoverridden = [
            key
            for key, cls in registry.items()
            if getattr(cls, "enable_ai_analysis", False) and cls.get_ai_context is AIStrategyMixin.get_ai_context
        ]
        assert unnoverridden == [], f"启用 AI 但未覆写 get_ai_context 的策略: {unnoverridden}"


class TestNormalizeTradeDateForCache:
    def test_none(self):
        result = AIStrategyMixin._normalize_trade_date_for_cache(None)
        assert result is None

    def test_string(self):
        result = AIStrategyMixin._normalize_trade_date_for_cache("20240614")
        assert result == "20240614"

    def test_datetime(self):
        result = AIStrategyMixin._normalize_trade_date_for_cache(datetime.datetime(2024, 6, 14))
        assert result == "20240614"

    def test_date(self):
        result = AIStrategyMixin._normalize_trade_date_for_cache(datetime.date(2024, 6, 14))
        assert result == "20240614"


class TestRunAiAnalysis:
    @pytest.mark.asyncio
    async def test_ai_not_available(self):
        s = ConcreteStrategy()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"]})
        context = {"data_processor": MagicMock()}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai.return_value.is_cloud_available.return_value = False
            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 1

    @pytest.mark.asyncio
    async def test_local_only_mode_emits_capability_boundary_notice(self):
        # MAJOR-04：仅本地模式下 AI 入口提示应为能力边界文案，而非「未配置」。
        from core.i18n import Message

        s = ConcreteStrategy()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"]})
        messages: list[Message] = []
        context = {
            "data_processor": MagicMock(),
            "on_progress": lambda *_args: messages.append(_args[-1]),
        }
        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("strategies.ai_mixin.ConfigHandler.is_ai_local_only_mode", return_value=True),
        ):
            mock_ai.return_value.is_cloud_available.return_value = False
            result = await s.run_ai_analysis(candidates, context)
        assert len(result) == 1
        assert messages and messages[-1].key == "ai_local_only_capability_boundary"

    @pytest.mark.asyncio
    async def test_not_configured_emits_not_configured_notice(self):
        # 回归：非仅本地模式仍提示「未配置」，能力边界文案不扩散。
        from core.i18n import Message

        s = ConcreteStrategy()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"]})
        messages: list[Message] = []
        context = {
            "data_processor": MagicMock(),
            "on_progress": lambda *_args: messages.append(_args[-1]),
        }
        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("strategies.ai_mixin.ConfigHandler.is_ai_local_only_mode", return_value=False),
        ):
            mock_ai.return_value.is_cloud_available.return_value = False
            result = await s.run_ai_analysis(candidates, context)
        assert len(result) == 1
        assert messages and messages[-1].key == "ai_not_configured"

    @pytest.mark.asyncio
    async def test_no_data_processor(self):
        s = ConcreteStrategy()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"]})
        context = {}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai.return_value.is_cloud_available.return_value = True
            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 1

    @pytest.mark.asyncio
    async def test_empty_candidates(self):
        s = ConcreteStrategy()
        context = {"data_processor": MagicMock()}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai.return_value.is_cloud_available.return_value = True
            result = await s.run_ai_analysis(pd.DataFrame(), context)
            assert result.empty

    @pytest.mark.asyncio
    async def test_none_candidates(self):
        s = ConcreteStrategy()
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai.return_value.is_cloud_available.return_value = False
            result = await s.run_ai_analysis(None, {})
            assert result is None or result.empty

    @pytest.mark.asyncio
    async def test_uses_context_trade_date_for_capital_prefetch(self):
        s = ConcreteStrategy()
        dp = MagicMock()
        dp.is_cancelled = MagicMock(return_value=False)
        dp.cache = MagicMock()
        dp.cache.get_concepts = AsyncMock(return_value={})
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        context = {"data_processor": dp, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.0]})
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance
            await s.run_ai_analysis(candidates, context)
            dp.cache.quote_dao.get_moneyflow.assert_awaited_once_with(trade_date="20240118")
            dp.cache.quote_dao.get_top_list.assert_awaited_once_with(trade_date="20240118")
            dp.cache.quote_dao.get_northbound.assert_awaited_once_with(trade_date="20240118")

    @pytest.mark.asyncio
    async def test_missing_trade_date_skips_capital_flow_without_latest_fallback(self, caplog):
        """R24/R21：context 缺 trade_date 时不得回退「最新交易日」取资金流。

        生产两条入口（data_processor.prepare_screening_context 与回测 data_provider）
        都显式写 ``context["trade_date"]``；缺失只可能来自手搓 context。旧实现回退
        ``dp.get_latest_trade_date()``，在回测中即拿「未来」资金流（前视偏差）且静默发生。
        修复后：告警 + 跳过注入，四表保持空 DataFrame，不再调用最新交易日。
        """
        import logging

        s = ConcreteStrategy()
        dp = _make_mock_dp()
        dp.get_latest_trade_date = AsyncMock(return_value="20240118")
        context = {"data_processor": dp}  # 故意不写 trade_date
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.0]})

        with (
            caplog.at_level(logging.WARNING, logger="strategies.ai_mixin"),
            patch("strategies.ai_mixin.AIService") as mock_ai,
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance
            await s.run_ai_analysis(candidates, context)

        # 1) 不再回退「最新交易日」，也不按任一日期预取资金流四表
        dp.get_latest_trade_date.assert_not_awaited()
        dp.cache.quote_dao.get_moneyflow.assert_not_awaited()
        dp.cache.quote_dao.get_top_list.assert_not_awaited()
        dp.cache.quote_dao.get_northbound.assert_not_awaited()
        dp.cache.get_top_inst_batch.assert_not_awaited()

        # 2) 资金流段落不注入：空文本 + 无资金流标签
        kwargs = mock_ai_instance.analyze_stock.call_args.kwargs
        assert kwargs["capital_flow_text"] == ""
        assert kwargs["capital_labels"] == []

        # 3) 缺失必须可观测（WARNING；默认 log_level=INFO 不会被过滤）
        warning_messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any(("缺少 trade_date" in msg and "R24" in msg) for msg in warning_messages), warning_messages

    @pytest.mark.asyncio
    async def test_backtest_skips_concepts_prefetch(self):
        """R24：回测批次预取不得读取 stock_concepts 当前快照（表无生效日期）。"""
        s = ConcreteStrategy()
        dp = MagicMock()
        dp.is_cancelled = MagicMock(return_value=False)
        dp.cache = MagicMock()
        dp.cache.get_concepts = AsyncMock(return_value={})
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        context = {"data_processor": dp, "trade_date": "20240118", "is_backtest": True}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.0]})
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance
            await s.run_ai_analysis(candidates, context)
            dp.cache.get_concepts.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_news_task_creation_failure_cancels_created_tasks(self):
        """M16-F3: news task 创建中途异常时，已创建的 task 被 cancel 而非成为孤儿。

        旧 dict comprehension 中途抛异常时已创建 task 引用随 comprehension 丢弃，
        无人 cancel（短暂 HTTP 资源泄漏）。修复后逐个创建 + BaseException 清理。
        外层 except Exception 吞掉普通异常继续执行（与既有降级语义一致），
        CancelledError 经 BaseException 清理后仍向上传播（R2）。
        """
        s = ConcreteStrategy()
        dp = MagicMock()
        dp.is_cancelled = MagicMock(return_value=False)
        dp.cache = MagicMock()
        dp.cache.get_concepts = AsyncMock(return_value={})
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        dp.cache.get_top_inst_batch = AsyncMock(return_value=pd.DataFrame())
        dp.cache.prefetch_auxiliary_data = AsyncMock(return_value={})
        context = {"data_processor": dp}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ", "600519.SH"], "name": ["A", "B"]})

        created_tasks: list = []
        real_create_task = asyncio.create_task

        def fake_create_task(coro, **kwargs):
            # 仅拦截 news 阶段的 bg_fetch_news 协程；batch 分析阶段
            # （analyze_one）走真实 create_task 正常执行。
            if coro.__name__ != "bg_fetch_news":
                return real_create_task(coro, **kwargs)
            if created_tasks:
                coro.close()  # 防止 "coroutine was never awaited" 警告
                raise RuntimeError("create_task exploded")
            task = real_create_task(coro, **kwargs)
            created_tasks.append(task)
            return task

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            mock_ai.return_value.is_cloud_available.return_value = True
            # 普通异常被外层 except Exception 降级吞掉（不阻断批次），run 正常返回
            await s.run_ai_analysis(candidates, context)

        assert len(created_tasks) == 1
        # F4-ST-001 finally 的 _cancel_orphan_news_tasks 已 await 清理 → cancelled
        assert created_tasks[0].cancelled()

    @pytest.mark.asyncio
    async def test_prefetches_stk_limit_once_for_near_window(self):
        """MAJOR-02：整批仅一次 stk_limit 区间查询，窗口为候选近 3 个交易日。"""
        s = ConcreteStrategy()
        dp = MagicMock()
        dp.is_cancelled = MagicMock(return_value=False)
        dp.cache = MagicMock()
        dp.cache.get_concepts = AsyncMock(return_value={})
        history_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 4,
                "trade_date": ["20240115", "20240116", "20240117", "20240118"],
                "close": [10.0, 10.1, 10.2, 10.3],
                "pct_chg": [0.0, 1.0, 1.0, 1.0],
            }
        )
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=history_df)
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        dp.cache.stk_limit_dao.get_stk_limit_range = AsyncMock(return_value=pd.DataFrame())
        context = {"data_processor": dp, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.3]})
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance
            await s.run_ai_analysis(candidates, context)
        dp.cache.stk_limit_dao.get_stk_limit_range.assert_awaited_once()
        assert dp.cache.stk_limit_dao.get_stk_limit_range.await_args.args == ("2024-01-16", "2024-01-18")

    @pytest.mark.asyncio
    async def test_with_cancellation(self):
        """D3-02：选股任务取消必须抛 CancelledError（R2），不得退回裸候选集。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp(is_cancelled=False)
        context = {"data_processor": dp, "_task_id": "task-cancel-001"}
        candidates = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "name": ["平安银行", "万科A"],
                "close": [10.0, 15.0],
            }
        )
        with (
            patch("services.task_manager.TaskManager") as mock_tm,
            patch("strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis", return_value=1),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker"),
            patch("strategies.ai_mixin.NewsFetcher.get_us_major_moves", new=AsyncMock(return_value="")),
        ):
            mock_tm.return_value.is_cancelled.return_value = True
            mock_ai.return_value.is_cloud_available.return_value = True
            with pytest.raises(asyncio.CancelledError):
                await s.run_ai_analysis(candidates, context)

    @pytest.mark.asyncio
    async def test_stale_dp_cancel_flag_does_not_stop_batch(self):
        """D3-02 回归护栏：DataProcessor 取消标志残留不得阻断本次选股分析。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp(is_cancelled=True)
        context = {"data_processor": dp}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.0]})
        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker"),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(return_value={"score": 50, "summary": "ok"})
            mock_ai.return_value = mock_ai_instance
            result = await s.run_ai_analysis(candidates, context)

        assert result["ai_status"].tolist() == ["analyzed"]

    @pytest.mark.asyncio
    async def test_legacy_admission_partial_stop_marks_rows(self):
        """D3-02：旧轨在途停接的候选行必须显式标记 legacy_stopped 并写 warning。"""
        from core.i18n import Message

        s = ConcreteStrategy()
        dp = _make_mock_dp(is_cancelled=False)
        context = {"data_processor": dp}
        candidates = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "name": ["平安银行", "万科A"],
                "close": [10.0, 15.0],
            }
        )
        admission = AsyncMock(side_effect=["allowed", "draining_stop"])
        with (
            patch("strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis", return_value=1),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker"),
            patch(
                "services.ai_service.scenario_dispatch.resolve_analysis_track",
                new=AsyncMock(return_value=None),
            ),
            patch("services.ai_service.scenario_dispatch.evaluate_legacy_admission", new=admission),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(return_value={"score": 70, "summary": "ok"})
            mock_ai.return_value = mock_ai_instance
            result = await s.run_ai_analysis(candidates, context)

        status_by_code = dict(zip(result["ts_code"], result["ai_status"], strict=True))
        assert status_by_code["000001.SZ"] == "analyzed"
        assert status_by_code["000002.SZ"] == "legacy_stopped"
        stopped = result[result["ts_code"] == "000002.SZ"].iloc[0]
        assert pd.isna(stopped["ai_score"])
        assert stopped["conclusion_label"] is None or pd.isna(stopped["conclusion_label"])
        warnings = context.get("warnings") or []
        assert Message("strategy_ai_legacy_stopped", {"count": 1}) in warnings

    @pytest.mark.asyncio
    async def test_legacy_admission_all_stopped_returns_marked_rows(self):
        """D3-02：全部停接时返回显式 legacy_stopped 行，不得回落为裸候选集。"""
        from core.i18n import Message

        s = ConcreteStrategy()
        dp = _make_mock_dp(is_cancelled=False)
        context = {"data_processor": dp}
        candidates = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "name": ["平安银行", "万科A"],
                "close": [10.0, 15.0],
            }
        )
        with (
            patch("strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis", return_value=1),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker"),
            patch(
                "services.ai_service.scenario_dispatch.resolve_analysis_track",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "services.ai_service.scenario_dispatch.evaluate_legacy_admission",
                new=AsyncMock(return_value="sealed"),
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock()
            mock_ai.return_value = mock_ai_instance
            result = await s.run_ai_analysis(candidates, context)

        mock_ai_instance.analyze_stock.assert_not_awaited()
        assert len(result) == 2
        assert (result["ai_status"] == "legacy_stopped").all()
        assert result["ai_score"].isna().all()
        assert result["conclusion_label"].isna().all()
        warnings = context.get("warnings") or []
        assert Message("strategy_ai_legacy_stopped", {"count": 2}) in warnings

    @pytest.mark.asyncio
    async def test_stop_screening_terminates_without_resumable_pause(self):
        """D3-02：选股任务取消 → 立即抛 CancelledError，不落「可恢复暂停」状态。

        语义：取消绑定到本次选股任务的 TaskManager 任务后，批次入口/派发前检查
        立即抛 CancelledError（R2）；取消后的候选不再派发模型调用，也不写任何
        可续跑的暂停/进度状态（终止而非暂停，重跑须是新的一轮）。
        """
        s = ConcreteStrategy()
        dp = _make_mock_dp(is_cancelled=False)
        counter = {"checks": 0}

        def _task_cancelled(task_id: str) -> bool:
            counter["checks"] += 1
            return counter["checks"] > 5

        codes = [f"{i:06d}.SZ" for i in range(1, 46)]  # 3 个批（20/20/5），验证批间不续跑
        candidates = pd.DataFrame({"ts_code": codes, "name": codes, "close": [10.0] * len(codes)})
        context = {"data_processor": dp, "_task_id": "task-stop-001"}
        analyze_calls: list[str] = []

        async def mock_analyze(stock_info, *args, **kwargs):
            analyze_calls.append(stock_info.get("ts_code"))
            return {"score": 80, "summary": "ok", "confidence": 0.6}

        with (
            patch("services.task_manager.TaskManager") as mock_tm,
            patch("strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis", return_value=1),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker"),
            patch("strategies.ai_mixin.NewsFetcher.get_us_major_moves", new=AsyncMock(return_value="")),
        ):
            mock_tm.return_value.is_cancelled.side_effect = _task_cancelled
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = mock_analyze
            mock_ai.return_value = mock_ai_instance

            with pytest.raises(asyncio.CancelledError):
                await s.run_ai_analysis(candidates, context)

        # 仅停止前的两只股票真实派发；批内其余候选与后续批次零派发。
        assert analyze_calls == ["000001.SZ", "000002.SZ"]
        assert counter["checks"] > 5
        # 不落可恢复暂停/进度状态（停止是终止，不是暂停）。
        assert not ({"resume_state", "resume_cursor", "paused_state", "pause_progress"} & set(context))

    @pytest.mark.asyncio
    async def test_with_candidates_cap(self):
        from core.i18n import Message

        s = ConcreteStrategy()
        dp = MagicMock()
        dp.is_cancelled = MagicMock(return_value=False)
        dp.cache = MagicMock()
        dp.cache.get_concepts = AsyncMock(return_value={})
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        context = {"data_processor": dp}
        candidates = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ"],
                "name": ["股票1", "股票2", "股票3", "股票4", "股票5"],
                "close": [10.0, 15.0, 20.0, 25.0, 30.0],
            }
        )
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai.return_value = mock_ai_instance
            with patch(
                "strategies.ai_mixin.ConfigHandler.get_ai_max_candidates",
                return_value=2,
            ):
                with patch.object(s, "_prefetch_strategy_specific", new_callable=AsyncMock) as mock_prefetch:
                    mock_prefetch.return_value = PreFetchedContext()
                    result = await s.run_ai_analysis(candidates, context)
                    assert len(result) <= 2
                    # D2-M2: 截断不再静默 — 截断须向 context["warnings"] 通道追加提示，
                    # total 为截断前候选总数（非截断后 + cap）。
                    warnings = context.get("warnings")
                    assert warnings == [Message("strategy_ai_candidate_truncated", {"total": 5, "analyzed": 2})]

    @pytest.mark.asyncio
    async def test_disable_ai_skips_ai_analysis(self):
        """_disable_ai=True should skip AI analysis and return math-only results."""
        s = ConcreteStrategy()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})
        dp = MagicMock()
        context = {"data_processor": dp, "_disable_ai": True}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai.return_value.is_cloud_available.return_value = True
            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 1
            mock_ai.return_value.analyze_stock.assert_not_called()

    @pytest.mark.asyncio
    async def test_ai_risk_check_skipped_written_when_disable_ai(self):
        """SC-02: _disable_ai=True 且策略声明 ai_risk_check_in_prompt 时，向 context['warnings'] 写入降级声明。"""
        from core.i18n import Message

        s = _RiskCheckStrategy()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})
        dp = MagicMock()
        warnings: list = []
        context = {"data_processor": dp, "_disable_ai": True, "warnings": warnings}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai.return_value.is_cloud_available.return_value = True
            await s.run_ai_analysis(candidates, context)
            assert warnings == [Message("strategy_ai_risk_check_skipped")]
            mock_ai.return_value.analyze_stock.assert_not_called()

    @pytest.mark.asyncio
    async def test_ai_risk_check_skipped_written_when_not_configured(self):
        """SC-02: AI 未配置（is_cloud_available False）且策略声明风险检查时，写入降级声明。"""
        from core.i18n import Message

        s = _RiskCheckStrategy()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})
        dp = MagicMock()
        warnings: list = []
        context = {"data_processor": dp, "warnings": warnings}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai.return_value.is_cloud_available.return_value = False
            await s.run_ai_analysis(candidates, context)
            assert warnings == [Message("strategy_ai_risk_check_skipped")]
            mock_ai.return_value.analyze_stock.assert_not_called()

    @pytest.mark.asyncio
    async def test_ai_risk_check_skipped_noop_when_flag_false(self):
        """SC-02: 未声明 ai_risk_check_in_prompt 的策略，AI 不运行时不做任何降级声明（保持既有行为）。"""
        s = ConcreteStrategy()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})
        dp = MagicMock()
        warnings: list = []
        context = {"data_processor": dp, "_disable_ai": True, "warnings": warnings}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai.return_value.is_cloud_available.return_value = True
            await s.run_ai_analysis(candidates, context)
            assert warnings == []
            mock_ai.return_value.analyze_stock.assert_not_called()

    @pytest.mark.asyncio
    async def test_disable_ai_false_runs_ai_analysis(self):
        """_disable_ai=False should proceed with AI analysis normally."""
        s = ConcreteStrategy()
        dp = MagicMock()
        dp.is_cancelled = MagicMock(return_value=False)
        dp.cache = MagicMock()
        dp.cache.get_concepts = AsyncMock(return_value={})
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})
        context = {"data_processor": dp, "_disable_ai": False}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance
            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 1

    @pytest.mark.asyncio
    async def test_disable_ai_absent_runs_ai_analysis(self):
        """No _disable_ai key in context should proceed normally (backward compatibility)."""
        s = ConcreteStrategy()
        dp = MagicMock()
        dp.is_cancelled = MagicMock(return_value=False)
        dp.cache = MagicMock()
        dp.cache.get_concepts = AsyncMock(return_value={})
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})
        context = {"data_processor": dp}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance
            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 1

    @pytest.mark.asyncio
    async def test_backtest_news_fetch_passes_as_of(self):
        """Backtest mode should pass trade_date as as_of to NewsFetcher.get_stock_news."""
        s = ConcreteStrategy()
        dp = MagicMock()
        dp.is_cancelled = MagicMock(return_value=False)
        dp.cache = MagicMock()
        dp.cache.get_concepts = AsyncMock(return_value={})
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})
        context = {"data_processor": dp, "trade_date": "20240118", "is_backtest": True}

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("strategies.ai_mixin.NewsFetcher.get_stock_news", new_callable=AsyncMock) as mock_get_news,
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance
            mock_get_news.return_value = []

            await s.run_ai_analysis(candidates, context)

            # Verify as_of parameter is passed with correctly parsed trade_date (datetime.date object)
            import datetime

            mock_get_news.assert_called_with("000001.SZ", limit=5, as_of=datetime.date(2024, 1, 18))

    @pytest.mark.asyncio
    async def test_prefetch_failure_does_not_leak_news_tasks(self):
        """M10-PR3: 预取阶段 get_daily_quotes 抛异常时，应正常降级不抛异常。

        异常在 news_tasks 创建前抛出（dict comprehension 是原子的），
        因此 news_tasks 保持空 dict，不会有孤儿 task 泄漏。
        本测试验证 run_ai_analysis 能正常降级到 math-only 结果。
        """
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        # get_daily_quotes 抛异常，触发 except 块
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(side_effect=RuntimeError("DB connection lost"))
        context = {"data_processor": dp, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})

        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance
            # 应正常降级，不抛异常
            result = await s.run_ai_analysis(candidates, context)
            # 验证返回 candidates_df（降级到 math-only）
            assert len(result) == 1

    @pytest.mark.asyncio
    async def test_bg_fetch_news_propagates_cancelled_error(self):
        """R2 合规：bg_fetch_news 应传播 CancelledError 而非吞没。

        通过 mock NewsFetcher.get_stock_news 抛 CancelledError 验证：
        bg_fetch_news 的 except asyncio.CancelledError 分支应 re-raise，
        最终 run_ai_analysis 应传播 CancelledError。
        """
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        context = {"data_processor": dp, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "strategies.ai_mixin.NewsFetcher.get_stock_news",
                new=AsyncMock(side_effect=asyncio.CancelledError()),
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance

            # bg_fetch_news 传播 CancelledError → news_task cancelled →
            # analyze_one await news_task 抛 CancelledError →
            # gather_return_exceptions_propagating_cancel raise →
            # run_ai_analysis 传播 CancelledError
            with pytest.raises(asyncio.CancelledError):
                await s.run_ai_analysis(candidates, context)

    @pytest.mark.asyncio
    async def test_bg_fetch_news_converges_httpx_http_error(self, caplog):
        """D5-7: 验证 bg_fetch_news 遇到 HTTP 错误/超时时收敛降级为空新闻，不中断个股分析。"""
        import logging
        import httpx

        s = ConcreteStrategy()
        dp = _make_mock_dp()
        context = {"data_processor": dp, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})

        req = httpx.Request("GET", "https://example.com")
        http_err = httpx.HTTPStatusError("502 Bad Gateway", request=req, response=httpx.Response(502, request=req))

        with (
            caplog.at_level(logging.WARNING),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "strategies.ai_mixin.NewsFetcher.get_stock_news",
                new=AsyncMock(side_effect=http_err),
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(return_value={"score": 88, "summary": "test", "decision": "Buy"})
            mock_ai.return_value = mock_ai_instance

            result = await s.run_ai_analysis(candidates, context)

            # 核心业务不应被中断，仍应成功完成打分
            assert len(result) == 1
            assert "ai_score" in result.columns
            assert result["ai_score"].iloc[0] == 88
            # D5-7: ok=False 透传到结果行，供 UI 提示"本次分析未包含新闻"
            assert bool(result["_ai_news_ok"].iloc[0]) is False
            # 验证 analyze_stock 接收到的 news 为降级后的空列表
            call_kwargs = mock_ai_instance.analyze_stock.call_args.kwargs
            call_args = mock_ai_instance.analyze_stock.call_args.args
            news_arg = (
                call_kwargs.get("news") if "news" in call_kwargs else (call_args[2] if len(call_args) > 2 else None)
            )
            assert news_arg == []
            # 验证记录了分类降级日志
            assert "Failed to fetch news" in caplog.text
            assert "000001.SZ" in caplog.text

    @pytest.mark.asyncio
    async def test_bg_fetch_news_converges_arbitrary_exception(self, caplog):
        """D5-7: 验证 bg_fetch_news 遇到任意未预期异常（如 JSON/KeyError）时收敛降级。"""
        import logging

        s = ConcreteStrategy()
        dp = _make_mock_dp()
        context = {"data_processor": dp, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})

        with (
            caplog.at_level(logging.WARNING),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "strategies.ai_mixin.NewsFetcher.get_stock_news",
                new=AsyncMock(side_effect=KeyError("corrupted_payload")),
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 70, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance

            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 1
            assert "ai_score" in result.columns
            assert result["ai_score"].iloc[0] == 70
            assert bool(result["_ai_news_ok"].iloc[0]) is False  # D5-7: 新闻抓取失败透传 ok=False
            assert "Failed to fetch news" in caplog.text
            assert "000001.SZ" in caplog.text

    @pytest.mark.asyncio
    async def test_analyze_one_guards_against_news_task_unhandled_exception(self, caplog):
        """D5-7: 验证 analyze_one 在 await news_task 时若遭遇异常也防御性降级，不中断分析。"""
        import logging

        s = ConcreteStrategy()
        dp = _make_mock_dp()
        context = {"data_processor": dp, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})

        async def bad_prefetch_hook(candidates_df, ctx, prefetched):
            async def failing_news():
                raise TypeError("unexpected type error in coroutine")

            prefetched.news_tasks["000001.SZ"] = asyncio.create_task(failing_news())
            return prefetched

        s._prefetch_strategy_specific = bad_prefetch_hook

        with (
            caplog.at_level(logging.WARNING),
            patch("strategies.ai_mixin.AIService") as mock_ai,
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(return_value={"score": 92, "summary": "test", "decision": "Buy"})
            mock_ai.return_value = mock_ai_instance

            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 1
            assert "ai_score" in result.columns
            assert result["ai_score"].iloc[0] == 92
            assert "Failed to await news task" in caplog.text
            assert "000001.SZ" in caplog.text

    @pytest.mark.asyncio
    async def test_skips_and_prompts_when_not_acknowledged(self, _mock_ai_not_acknowledged):
        """D5-1: 未确认 AI 外发政策时，run_ai_analysis 必须立即在最外层返回，
        绝不发起任何外部网络请求或大量预取数据，通过 on_progress 提示用户确认。
        """
        s = ConcreteStrategy()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})
        on_progress = MagicMock()
        dp = MagicMock()
        context = {"data_processor": dp, "on_progress": on_progress}
        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("strategies.ai_mixin.NewsFetcher") as mock_news,
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai.return_value = mock_ai_instance
            mock_news.get_stock_news = AsyncMock()
            mock_news.get_us_major_moves = AsyncMock()

            result = await s.run_ai_analysis(candidates, context)

            # D5-1 补充：政策未确认时返回带状态标记的结果行（不进行 AI 分析），
            # ai_status="policy_not_acknowledged" 让下游能区分状态、避免污染学习闭环。
            assert len(result) == 1
            assert result.iloc[0]["ts_code"] == "000001.SZ"
            assert result.iloc[0]["ai_score"] is None
            assert result.iloc[0]["ai_status"] == "policy_not_acknowledged"

            # 验证外部网络调用与大盘资讯完全未被触发 (D5-1 核心合规契约)
            mock_news.get_stock_news.assert_not_called()
            mock_news.get_us_major_moves.assert_not_called()
            dp.cache.quote_dao.get_daily_quotes.assert_not_called()
            mock_ai_instance.analyze_stock.assert_not_called()

            # on_progress 仅被调用一次以发送引导确认消息，无后续 progress init/done 覆盖
            from ui.viewmodels import Message

            on_progress.assert_called_once_with(
                0,
                0,
                Message("ai_external_acknowledgment_prompt"),
            )

    @pytest.mark.asyncio
    async def test_cancelled_error_triggers_news_tasks_cleanup_in_finally(self):
        """F4-ST-001: CancelledError 发生时 try/finally 应确保 _cancel_orphan_news_tasks 被调用。

        修复前：gather_return_exceptions_propagating_cancel 在 CancelledError 时直接 raise，
        导致后续 _cancel_orphan_news_tasks 调用成为死代码，news_tasks 资源泄漏。
        修复后：try/finally 确保任何路径下 news_tasks 都被清理。
        """
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        context = {"data_processor": dp, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "strategies.ai_mixin.NewsFetcher.get_stock_news",
                new=AsyncMock(side_effect=asyncio.CancelledError()),
            ),
            patch.object(AIStrategyMixin, "_cancel_orphan_news_tasks", new=AsyncMock()) as mock_cancel,
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance

            # CancelledError 传播
            with pytest.raises(asyncio.CancelledError):
                await s.run_ai_analysis(candidates, context)

            # F4-ST-001: finally 块应调用 _cancel_orphan_news_tasks 清理资源
            mock_cancel.assert_called_once()  # noqa: weak-assertion 下一行强断言验证参数
            # 强断言：传入的是本批次的新闻任务映射（dict）
            assert isinstance(mock_cancel.call_args.args[0], dict)
            assert "000001.SZ" in mock_cancel.call_args.args[0]

    @pytest.mark.asyncio
    async def test_prefetch_external_failures_degrades_gracefully(self):
        """预取阶段的各类外部失败应被逐个吞没（log_classified 后降级），不阻断整体分析。

        覆盖 run_ai_analysis 中 learning context / global context / moneyflow /
        top_list / northbound / macro context 预取失败的 except 分支。
        """
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        # 资金流预取失败（trade_date 有值时进入对应分支）
        dp.cache.quote_dao.get_moneyflow = AsyncMock(side_effect=RuntimeError("moneyflow down"))
        dp.cache.quote_dao.get_top_list = AsyncMock(side_effect=RuntimeError("top_list down"))
        dp.cache.quote_dao.get_northbound = AsyncMock(side_effect=RuntimeError("northbound down"))
        # 需要 trade_date 在 dp.get_latest_trade_date 不可用时可用（此处显式给定）
        dp.get_latest_trade_date = AsyncMock(return_value="20240118")
        context = {"data_processor": dp, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "strategies.ai_mixin.NewsFetcher.get_us_major_moves",
                new=AsyncMock(side_effect=RuntimeError("global down")),
            ),
            patch(
                "strategies.ai_mixin._build_macro_context",
                new=AsyncMock(side_effect=RuntimeError("macro down")),
            ),
            patch(
                "data.persistence.review_manager.ReviewManager.get_learning_context_with_meta",
                new=AsyncMock(side_effect=RuntimeError("learning down")),
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance

            # 各预取失败均被吞没，整体仍应返回降级结果而不抛异常
            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 1


class TestRunAiAnalysisUsageSummary:
    """AI-03(最小版本): run_ai_analysis 应累计本次成功调用的 LLM 消耗并回写 context。

    覆盖三态：
    - 成功分析携带 usage -> 累计 calls/tokens 并回写 _ai_usage_summary
    - 失败结果(无 usage / ai_status="failed") -> 不计入调用次数
    - 全部未发起(如无候选) -> 不回写 key, 避免 UI 误读「消耗 0」
    """

    @pytest.mark.asyncio
    async def test_accumulates_calls_and_tokens_from_success_usage(self):
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "name": ["平安银行", "万科A"],
                "close": [10.0, 15.0],
            }
        )
        context = {"data_processor": dp}

        async def mock_analyze(stock_info, *args, **kwargs):
            ts = stock_info.get("ts_code")
            tokens = {"000001.SZ": 120, "000002.SZ": 80}[ts]
            costs = {"000001.SZ": 0.02, "000002.SZ": 0.03}
            return {
                "score": 75,
                "summary": "ok",
                "decision": "Hold",
                "usage": {"total_tokens": tokens},
                "cost": costs[ts],
            }

        with (
            patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_tracker_cls,
            patch(
                "strategies.ai_mixin.NewsFetcher.get_us_major_moves",
                new=AsyncMock(return_value=""),
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = mock_analyze
            mock_ai.return_value = mock_ai_instance
            mock_tracker = MagicMock()
            mock_tracker.add_cost_cny = AsyncMock()
            mock_tracker_cls.return_value = mock_tracker

            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 2

        # 成功调用累计 calls/tokens/cost，并按元累加落账（0.02+0.03 同批 → 差量 0.05 元，
        # D06-11：转分与余数进位由 tracker 的 add_cost_cny 负责，mixin 不再逐批舍入）。
        assert context["_ai_usage_summary"] == {
            "calls": 2,
            "tokens": 200,
            "cost_cny": 0.05,
            "unpriced_calls": 0,
            "unpriced_tokens": 0,
        }
        mock_tracker.add_cost_cny.assert_awaited_once_with(0.05)

    @pytest.mark.asyncio
    async def test_sub_cent_costs_pass_through_without_rounding(self):
        """D06-11：三次 0.003 元调用（每次 <0.5 分）不得在 mixin 侧被舍成 0。

        批量路径按本批差量交给 tracker；若在此处 ``round(元*100)``，0.003 元 × 3 会
        逐次归零，低价模型账单长期为零（R21 把「已计量」伪装成「零成本」）。
        """
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "name": ["平安银行", "万科A", "国农科技"],
                "close": [10.0, 15.0, 8.0],
            }
        )
        context = {"data_processor": dp}

        async def mock_analyze(stock_info, *args, **kwargs):
            return {
                "score": 75,
                "summary": "ok",
                "decision": "Hold",
                "usage": {"total_tokens": 30},
                "cost": 0.003,
            }

        with (
            patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_tracker_cls,
            patch(
                "strategies.ai_mixin.NewsFetcher.get_us_major_moves",
                new=AsyncMock(return_value=""),
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = mock_analyze
            mock_ai.return_value = mock_ai_instance
            mock_tracker = MagicMock()
            mock_tracker.add_cost_cny = AsyncMock()
            mock_tracker_cls.return_value = mock_tracker

            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 3

        assert context["_ai_usage_summary"]["calls"] == 3
        # 3 × 0.003 元 = 0.009 元，原值交给 tracker（余数进位由其负责）
        mock_tracker.add_cost_cny.assert_awaited_once()
        billed_cny = mock_tracker.add_cost_cny.await_args.args[0]
        assert billed_cny == pytest.approx(0.009)

    @pytest.mark.asyncio
    async def test_failed_results_not_counted(self):
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "name": ["平安银行", "万科A"],
                "close": [10.0, 15.0],
            }
        )
        context = {"data_processor": dp}

        # 一只成功(带 usage/cost), 一只失败(失败 dict, 无 usage)
        async def mock_analyze(stock_info, *args, **kwargs):
            if stock_info.get("ts_code") == "000001.SZ":
                return {
                    "score": 75,
                    "summary": "ok",
                    "decision": "Hold",
                    "usage": {"total_tokens": 100},
                    "cost": 0.02,
                }
            return {"error": "provider unavailable", "score": None, "ai_status": "failed"}

        with (
            patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_tracker_cls,
            patch(
                "strategies.ai_mixin.NewsFetcher.get_us_major_moves",
                new=AsyncMock(return_value=""),
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = mock_analyze
            mock_ai.return_value = mock_ai_instance
            mock_tracker = MagicMock()
            mock_tracker.add_cost_cny = AsyncMock()
            mock_tracker_cls.return_value = mock_tracker

            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 2

        # 仅成功调用被累计(含成本, 0.02 元按元交给 tracker 累加), 失败不计入
        assert context["_ai_usage_summary"] == {
            "calls": 1,
            "tokens": 100,
            "cost_cny": 0.02,
            "unpriced_calls": 0,
            "unpriced_tokens": 0,
        }
        mock_tracker.add_cost_cny.assert_awaited_once_with(0.02)

    @pytest.mark.asyncio
    async def test_no_key_when_no_success_call(self):
        s = ConcreteStrategy()
        context = {"data_processor": MagicMock()}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"]})
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai.return_value.is_cloud_available.return_value = False
            result = await s.run_ai_analysis(candidates, context)
            assert len(result) == 1

        # AI 未配置, 未发起任何调用 -> 不回写 key (让 "本次无 AI 消耗" 与 "未跑 AI" 不可区分取 None)
        assert "_ai_usage_summary" not in context

    @pytest.mark.asyncio
    async def test_scenario_chain_result_not_double_charged(self):
        """DD-F34 一账：新链结果（Recorder 已入账）不带 usage/cost，不得二次落账。

        S4 统一场景链的 attempt/用量由 UsageRecorder 在出站前登记并结算；返回给
        策略行的是模型输出 + 程序 execution_metadata，不含 ``usage``/``cost``。
        若 ai_mixin 把「无 usage」当成「未计价调用」再经 ``_track_cost`` 落账，
        同一次模型调用会记两笔。本用例固化「Recorder 已入账 → 0 二次落账」。
        """
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ"],
                "name": ["平安银行", "万科A"],
                "close": [10.0, 15.0],
            }
        )
        context = {"data_processor": dp}
        analyze_calls: list[str] = []

        async def mock_analyze(stock_info, *args, **kwargs):
            analyze_calls.append(stock_info.get("ts_code"))
            return {
                "score": 88,
                "summary": "ok",
                "confidence": 0.5,
                # 新链程序字段：Recorder 已按该 invocation 记账
                "execution_metadata": {
                    "invocation_id": f"inv-{stock_info.get('ts_code')}",
                    "usage_status": "reported",
                    "ai_status": "succeeded",
                },
            }

        with (
            patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_tracker_cls,
            patch(
                "strategies.ai_mixin.NewsFetcher.get_us_major_moves",
                new=AsyncMock(return_value=""),
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = mock_analyze
            mock_ai.return_value = mock_ai_instance
            mock_tracker = MagicMock()
            mock_tracker.add_cost_cny = AsyncMock()
            mock_tracker.add_unpriced = AsyncMock()
            mock_tracker_cls.return_value = mock_tracker

            result = await s.run_ai_analysis(candidates, context)

            # 结果仍正常落行，且不把「无 usage」伪装成「未计价消耗」
            assert analyze_calls == ["000001.SZ", "000002.SZ"]
            assert set(result["ai_status"]) == {"analyzed"}
            assert set(result["ai_score"]) == {88}
            # 新链行必须携带程序 execution_metadata（本用例前提：Recorder 已记账）。
            assert all(
                isinstance(meta, dict) and meta["usage_status"] == "reported" for meta in result["execution_metadata"]
            )
            assert "_ai_usage_summary" not in context
            mock_tracker.add_cost_cny.assert_not_awaited()
            mock_tracker.add_unpriced.assert_not_awaited()

            # 对照：旧链响应（带 usage/cost、无 execution_metadata）必须真实落账一次，
            # 证明上面的「零二次落账」不是记账路径整体失效。
            mock_tracker.add_cost_cny.reset_mock()
            mock_tracker.add_unpriced.reset_mock()

            async def legacy_analyze(stock_info, *args, **kwargs):
                return {
                    "score": 70,
                    "summary": "ok",
                    "confidence": 0.5,
                    "usage": {"total_tokens": 100},
                    "cost": 0.02,
                }

            mock_ai_instance.analyze_stock = legacy_analyze
            legacy_result = await s.run_ai_analysis(candidates, {"data_processor": dp})

        assert len(legacy_result) == 2
        # 0.02 元/股 × 2 股 = 0.04 元 → 批末差量按元落账 0.04（恰一次，不重复计费）。
        mock_tracker.add_cost_cny.assert_awaited_once_with(0.04)
        mock_tracker.add_unpriced.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_budget_exhausted_soft_stops_no_llm_call(self):
        """月度预算已达上限: 不发起任何 LLM 调用, 返回 budget_exceeded 状态的候选并打软停标记。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["平安银行"],
                "close": [10.0],
            }
        )
        context = {"data_processor": dp}

        with (
            patch(
                "strategies.ai_mixin.AIStrategyMixin._ai_budget_exhausted",
                new=AsyncMock(return_value=True),
            ),
            patch("strategies.ai_mixin.AIService") as mock_ai,
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.analyze_stock = AsyncMock()
            mock_ai.return_value = mock_ai_instance

            result = await s.run_ai_analysis(candidates, context)

        # 未发起任何 LLM 调用
        mock_ai_instance.analyze_stock.assert_not_awaited()
        assert context["_ai_budget_exceeded"] is True
        assert len(result) == 1
        assert result.iloc[0]["ai_status"] == "budget_exceeded"
        # 软停路径不消耗、不落账
        assert "_ai_usage_summary" not in context

    @pytest.mark.asyncio
    async def test_budget_exhausted_mid_batch_marks_remaining(self):
        """AI-05：批内周期性预算复查——首部分析后累计成本超限，剩余候选标记
        budget_exceeded（保留行供 UI），已分析行保留且仅其耗用落账。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame(
            {
                "ts_code": [f"00000{i}.SZ" for i in range(1, 25)],
                "name": [f"stock{i}" for i in range(1, 25)],
                "close": [10.0] * 24,
            }
        )
        context = {"data_processor": dp}

        analyze_calls = []

        async def mock_analyze(stock_info, *args, **kwargs):
            analyze_calls.append(stock_info.get("ts_code"))
            return {
                "score": 50,
                "summary": "ok",
                "usage": {"total_tokens": 100},
                "cost": 0.01,
                "ai_status": "analyzed",
            }

        # 第 1 次调用（入口 guard）False → 放行；
        # 第 2 次调用（首批落账后复查）True → 软停剩余。
        budget_results = iter([False, True, False])

        async def fake_budget_exhausted():
            return next(budget_results)

        with (
            patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_tracker_cls,
            patch(
                "strategies.ai_mixin.NewsFetcher.get_us_major_moves",
                new=AsyncMock(return_value=""),
            ),
            patch.object(
                s,
                "_ai_budget_exhausted",
                side_effect=fake_budget_exhausted,
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = mock_analyze
            mock_ai.return_value = mock_ai_instance
            mock_tracker = MagicMock()
            mock_tracker.add_cost_cny = AsyncMock()
            mock_tracker_cls.return_value = mock_tracker

            result = await s.run_ai_analysis(candidates, context)

        # 首批 20 股分析完，复查超限 → 剩余 4 股标记 budget_exceeded，共 24 行
        assert len(result) == 24
        assert len(analyze_calls) == 20
        budget_rows = result[result["ai_status"] == "budget_exceeded"]
        assert len(budget_rows) == 4
        assert budget_rows["ai_score"].isna().all()
        # 已分析行正常排序在前
        assert result.iloc[0]["ai_status"] == "analyzed"
        # 仅已分析 20 股耗用落账（0.01*20=0.2 元），且只落账一次
        mock_tracker.add_cost_cny.assert_awaited_once()
        assert mock_tracker.add_cost_cny.await_args.args[0] == pytest.approx(0.2)
        assert context["_ai_usage_summary"]["calls"] == 20
        # 批内软停标记同步设置（供 UI/夜间任务区分"预算超限"与"无候选"）
        assert context["_ai_budget_exceeded"] is True

    @pytest.mark.asyncio
    async def test_run_ai_analysis_unpriced_reject_sets_context_flag(self):
        """B1（review-pr1073）：run_ai_analysis 的 unpriced 保守拒绝须写
        ``context[\"_ai_unpriced_prompt\"]`` 标志，夜间 _prediction_logic 据此区分"无候选"。"""
        s = ConcreteStrategy()
        dp = MagicMock()
        candidates = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["平安银行"],
                "close": [10.0],
            }
        )
        context = {"data_processor": dp}

        with (
            patch(
                "strategies.ai_mixin.AIStrategyMixin._should_prompt_unpriced",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "strategies.ai_mixin.AIStrategyMixin._confirm_unpriced",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "strategies.ai_mixin.AIStrategyMixin._ai_budget_exhausted",
                new=AsyncMock(return_value=False),
            ),
            patch("strategies.ai_mixin.AIService") as mock_ai,
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.analyze_stock = AsyncMock()
            mock_ai.return_value = mock_ai_instance

            result = await s.run_ai_analysis(candidates, context)

        mock_ai_instance.analyze_stock.assert_not_awaited()
        assert context["_ai_unpriced_prompt"] is True
        assert len(result) == 1
        assert result.iloc[0]["ai_status"] == "budget_unpriced_prompt"


class TestBudgetGateTrackIsolation:
    """D04-04：月度预算 / 不可计价 guard 必须按执行轨道隔离账本。

    新轨（``batch_dispatch`` 非 None）的月度预算由 Executor 按路由候选
    ``budget_limit_cny`` 逐次预留/落账；旧账本（``AIUsageTracker``）中的历史超额
    或不可计价残留不得阻断新轨批量分析（跨轨污染）。旧轨语义保持不变。
    """

    @staticmethod
    def _candidates(n: int = 1) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "ts_code": [f"{i:06d}.SZ" for i in range(1, n + 1)],
                "name": [f"stock{i}" for i in range(1, n + 1)],
                "close": [10.0] * n,
            }
        )

    @pytest.mark.asyncio
    async def test_new_track_ignores_legacy_ledger_residuals(self):
        """新轨 + 旧账本超额/不可计价残留 → 仍完成分析，不返回预算类阻断行。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        context = {"data_processor": dp}
        budget_guard = AsyncMock(return_value=True)
        unpriced_guard = AsyncMock(return_value=True)
        confirm = AsyncMock(return_value=False)

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker"),
            patch(
                "services.ai_service.scenario_dispatch.resolve_analysis_track",
                new=AsyncMock(return_value=MagicMock(name="new_track_dispatch")),
            ),
            patch.object(s, "_ai_budget_exhausted", budget_guard),
            patch.object(s, "_should_prompt_unpriced", unpriced_guard),
            patch.object(s, "_confirm_unpriced", confirm),
        ):
            mock_ai_instance = MagicMock()
            # 新轨不经旧链云端可用性判定（纯新连接用户无旧链 api_key）。
            mock_ai_instance.is_cloud_available.return_value = False
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 66, "summary": "ok", "ai_status": "analyzed"}
            )
            mock_ai.return_value = mock_ai_instance

            result = await s.run_ai_analysis(self._candidates(), context)

        mock_ai_instance.analyze_stock.assert_awaited_once()
        assert result["ai_status"].tolist() == ["analyzed"]
        # 旧账本 guard 根本不应被读取（而非仅「读后放行」）
        budget_guard.assert_not_awaited()
        unpriced_guard.assert_not_awaited()
        confirm.assert_not_awaited()
        assert "_ai_budget_exceeded" not in context
        assert "_ai_unpriced_prompt" not in context

    @pytest.mark.asyncio
    async def test_new_track_skips_mid_batch_budget_recheck(self):
        """新轨批内复查不读旧账本：全部候选完成分析，且不向旧 tracker 落账。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        candidates = self._candidates(24)
        context = {"data_processor": dp}
        analyze_calls: list[str] = []

        async def mock_analyze(stock_info, *args, **kwargs):
            analyze_calls.append(stock_info.get("ts_code"))
            return {
                "score": 50,
                "summary": "ok",
                "usage": {"total_tokens": 100},
                "cost": 0.01,
                "ai_status": "analyzed",
            }

        budget_guard = AsyncMock(return_value=True)

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_tracker_cls,
            patch(
                "services.ai_service.scenario_dispatch.resolve_analysis_track",
                new=AsyncMock(return_value=MagicMock(name="new_track_dispatch")),
            ),
            patch.object(s, "_ai_budget_exhausted", budget_guard),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.analyze_stock = mock_analyze
            mock_ai.return_value = mock_ai_instance
            mock_tracker = MagicMock()
            mock_tracker.add_cost_cny = AsyncMock()
            mock_tracker_cls.return_value = mock_tracker

            result = await s.run_ai_analysis(candidates, context)

        # 首批 20 股后不再复查旧账本 → 剩余 4 股照常分析
        assert len(analyze_calls) == 24
        assert (result["ai_status"] == "analyzed").all()
        budget_guard.assert_not_awaited()
        # 新轨用量由 Executor 账本承担，旧 tracker 不应落账（无双重记账）
        mock_tracker.add_cost_cny.assert_not_awaited()
        assert "_ai_budget_exceeded" not in context
        # 展示用消耗汇总仍回写（内存聚合与账本归属无关）
        assert context["_ai_usage_summary"]["calls"] == 24

    @pytest.mark.asyncio
    async def test_legacy_track_still_soft_stops_on_budget_residual(self):
        """旧轨（batch_dispatch None）读旧账本，超额仍软停（修复前后行为一致）。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        context = {"data_processor": dp}

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker"),
            patch(
                "services.ai_service.scenario_dispatch.resolve_analysis_track",
                new=AsyncMock(return_value=None),
            ),
            patch.object(s, "_ai_budget_exhausted", AsyncMock(return_value=True)),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock()
            mock_ai.return_value = mock_ai_instance

            result = await s.run_ai_analysis(self._candidates(2), context)

        mock_ai_instance.analyze_stock.assert_not_awaited()
        assert (result["ai_status"] == "budget_exceeded").all()
        assert result["ai_score"].isna().all()
        assert context["_ai_budget_exceeded"] is True


class TestCancelOrphanNewsTasks:
    @pytest.mark.asyncio
    async def test_cancels_undone_tasks_and_awaits_them(self):
        """_cancel_orphan_news_tasks should cancel pending tasks and await their termination.

        M10-PR3 修复点：原实现仅 ``task.cancel()`` 不 await，导致被取消的 task 仍持有
        HTTP 连接/文件句柄等资源。本测试用真实 asyncio.Task 验证 await 行为。
        """

        # 创建真实的长时间运行 task
        async def slow_task():
            await asyncio.sleep(100)

        task1 = asyncio.create_task(slow_task())
        task2 = asyncio.create_task(slow_task())
        # 让 task 调度执行，进入 sleep
        await asyncio.sleep(0)
        assert not task1.done()
        assert not task2.done()

        prefetched = PreFetchedContext(news_tasks={"A": task1, "B": task2})

        await AIStrategyMixin._cancel_orphan_news_tasks(prefetched.news_tasks)

        # 验证 task 已被取消并实际终止（await 完成）
        assert task1.done()
        assert task1.cancelled()
        assert task2.done()
        assert task2.cancelled()

    @pytest.mark.asyncio
    async def test_empty_news_tasks(self):
        """_cancel_orphan_news_tasks should handle empty news_tasks"""
        prefetched = PreFetchedContext(news_tasks={})
        # 不应抛异常
        await AIStrategyMixin._cancel_orphan_news_tasks(prefetched.news_tasks)

    @pytest.mark.asyncio
    async def test_skips_done_tasks(self):
        """_cancel_orphan_news_tasks should not cancel done tasks, only pending ones."""

        # 已完成的 task
        async def quick_task():
            return "done"

        done_task = asyncio.create_task(quick_task())
        await done_task  # 确保完成
        assert done_task.done()
        assert not done_task.cancelled()

        # 待运行的 task
        pending_task = asyncio.create_task(asyncio.sleep(100))
        await asyncio.sleep(0)

        prefetched = PreFetchedContext(news_tasks={"done": done_task, "pending": pending_task})

        await AIStrategyMixin._cancel_orphan_news_tasks(prefetched.news_tasks)

        # done_task 保持已完成状态，未被取消
        assert done_task.done()
        assert not done_task.cancelled()
        # pending_task 被取消并终止
        assert pending_task.done()
        assert pending_task.cancelled()

    @pytest.mark.asyncio
    async def test_all_tasks_done_skips_gather(self):
        """所有 task 已完成时，不应调用 gather（快速返回路径）."""
        # 使用 spy 验证 gather 不被调用
        with patch("strategies.ai_mixin.asyncio.gather", new=AsyncMock()) as mock_gather:

            async def quick_task():
                return "done"

            done_task = asyncio.create_task(quick_task())
            await done_task

            prefetched = PreFetchedContext(news_tasks={"A": done_task})
            await AIStrategyMixin._cancel_orphan_news_tasks(prefetched.news_tasks)
            mock_gather.assert_not_called()

    @pytest.mark.asyncio
    async def test_repeated_cleanup_is_idempotent(self):
        """ADD-AI-001: 重复清理必须幂等（内层分析循环 + 方法级兜底作用域都会调用）。"""
        pending_task = asyncio.create_task(asyncio.sleep(100))
        await asyncio.sleep(0)
        assert not pending_task.done()

        tasks = {"A": pending_task}
        await AIStrategyMixin._cancel_orphan_news_tasks(tasks)
        # 第二次清理：已取消任务不再 cancel，也不抛异常
        await AIStrategyMixin._cancel_orphan_news_tasks(tasks)

        assert pending_task.done()
        assert pending_task.cancelled()


class TestNewsTaskCleanupScope:
    """ADD-AI-001：新闻任务清理作用域必须覆盖后续所有预取。

    news_tasks 在资金/辅助/限价/策略 hook/宏观等预取之前创建，原实现的
    try/finally 仅包住并发分析循环；这些预取阶段的异常或取消（CancelledError
    不被各自的 except Exception 捕获）会直接向上传播，新闻任务成为孤儿后台任务
    （后台 HTTP 请求/连接泄漏）。修复后由 run_ai_analysis 方法级作用域兜底清理。
    """

    @staticmethod
    def _hanging_news_fetcher(cancelled_flags: list[bool]):
        """新闻抓取永不返回，直到被取消——保证后续预取阶段任务仍未完成。"""

        async def _fetch(*args, **kwargs):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled_flags.append(True)
                raise

        return _fetch

    @staticmethod
    def _failing_prefetch_hook(exc: BaseException):
        """策略 hook 先让出一次调度（使已创建的新闻任务进入抓取等待）再失败/取消。"""

        async def _hook(*args, **kwargs):
            await asyncio.sleep(0)
            raise exc

        return _hook

    @staticmethod
    def _capture_news_tasks(created: list):
        """仅拦截新闻预取阶段（bg_fetch_news）的任务创建，其余走真实 create_task。"""
        real_create_task = asyncio.create_task

        def fake_create_task(coro, **kwargs):
            if getattr(coro, "__name__", "") != "bg_fetch_news":
                return real_create_task(coro, **kwargs)
            task = real_create_task(coro, **kwargs)
            created.append(task)
            return task

        return fake_create_task

    @pytest.mark.asyncio
    async def test_later_prefetch_exception_cancels_news_tasks(self):
        """后续预取（策略 hook）抛异常时，已创建的新闻任务被取消并 await 回收。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        context = {"data_processor": dp, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})
        cancelled_flags: list[bool] = []
        created: list = []

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "strategies.ai_mixin.NewsFetcher.get_stock_news",
                new=self._hanging_news_fetcher(cancelled_flags),
            ),
            patch("asyncio.create_task", side_effect=self._capture_news_tasks(created)),
            patch.object(
                AIStrategyMixin,
                "_prefetch_strategy_specific",
                new=self._failing_prefetch_hook(RuntimeError("prefetch down")),
            ),
        ):
            mock_ai.return_value.is_cloud_available.return_value = True
            with pytest.raises(RuntimeError, match="prefetch down"):
                await s.run_ai_analysis(candidates, context)

        # 取消信号已被投递（依赖清理协程 await 被取消任务才可观测），且任务已终止
        assert cancelled_flags == [True]
        assert created and all(task.done() and task.cancelled() for task in created)

    @pytest.mark.asyncio
    async def test_later_prefetch_cancellation_cancels_news_tasks(self):
        """后续预取阶段收到取消信号时，新闻任务被取消、await 回收且取消不被吞没（R2）。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        context = {"data_processor": dp, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})
        cancelled_flags: list[bool] = []
        created: list = []

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "strategies.ai_mixin.NewsFetcher.get_stock_news",
                new=self._hanging_news_fetcher(cancelled_flags),
            ),
            patch("asyncio.create_task", side_effect=self._capture_news_tasks(created)),
            patch.object(
                AIStrategyMixin,
                "_prefetch_strategy_specific",
                new=self._failing_prefetch_hook(asyncio.CancelledError()),
            ),
        ):
            mock_ai.return_value.is_cloud_available.return_value = True
            with pytest.raises(asyncio.CancelledError):
                await s.run_ai_analysis(candidates, context)

        assert cancelled_flags == [True]
        assert created and all(task.done() and task.cancelled() for task in created)

    @pytest.mark.asyncio
    async def test_normal_path_leaves_news_tasks_completed(self):
        """正常路径不受影响：新闻任务照常 await 复用，不被兜底清理取消。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        context = {"data_processor": dp, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})
        created: list = []

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("asyncio.create_task", side_effect=self._capture_news_tasks(created)),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance
            result = await s.run_ai_analysis(candidates, context)

        assert len(result) == 1
        assert result.iloc[0]["ai_status"] == "analyzed"
        assert created and all(task.done() and not task.cancelled() for task in created)


class TestAIStrategyMixinAnalyzeSingle:
    @pytest.fixture
    def mock_strategy(self):
        return ConcreteStrategy()

    @pytest.fixture
    def mock_dp(self):
        return _make_mock_dp()

    @pytest.fixture
    def mock_ai_client(self):
        client = MagicMock()
        client.analyze_stock = AsyncMock(
            return_value={
                "score": 75,
                "summary": "测试分析结果",
                "thinking": "测试思考过程",
                "confidence": 80,
                "uncertainty_factors": [],
            }
        )
        return client

    @pytest.mark.asyncio
    async def test_analyze_with_empty_history(self, mock_strategy, mock_dp, mock_ai_client):
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext()
        result = await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)
        assert result is not None

    @pytest.mark.asyncio
    async def test_analyze_with_missing_concepts(self, mock_strategy, mock_dp, mock_ai_client):
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext(concepts_map={})
        result = await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)
        assert result is not None

    @pytest.mark.asyncio
    async def test_live_injects_prefetched_concepts(self, mock_strategy, mock_dp, mock_ai_client):
        """实盘口径：预取的概念归属注入 stock_info，交由 AIService 进入 prompt。"""
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext(concepts_map={"000001.SZ": ["金融", "银行"]})
        await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)

        stock_info = mock_ai_client.analyze_stock.call_args.args[0]
        assert stock_info["concepts"] == ["金融", "银行"]

    @pytest.mark.asyncio
    async def test_backtest_omits_current_snapshot_concepts(self, mock_strategy, mock_dp, mock_ai_client):
        """R24：回测不得注入 stock_concepts 当前快照（表无生效日期），避免历史决策前视。

        即使预取上下文里带有概念映射（如复用批次对象），回测口径也必须置空，
        且不得触发逐股兜底查询。
        """
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext(concepts_map={"000001.SZ": ["金融"]}, is_backtest=True)
        await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)

        stock_info = mock_ai_client.analyze_stock.call_args.args[0]
        assert stock_info["concepts"] == []
        mock_dp.cache.get_concepts.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_analyze_with_missing_news(self, mock_strategy, mock_dp, mock_ai_client):
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext(news_tasks={})
        result = await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)
        assert result is not None

    @pytest.mark.asyncio
    async def test_analyze_with_missing_capital_flow(self, mock_strategy, mock_dp, mock_ai_client):
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext(capital={})
        result = await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)
        assert result is not None

    @pytest.mark.asyncio
    async def test_analyze_with_all_data_present(self, mock_strategy, mock_dp, mock_ai_client):
        history_df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 61)],
                "open": [10.0 + i * 0.1 for i in range(60)],
                "high": [10.5 + i * 0.1 for i in range(60)],
                "low": [9.5 + i * 0.1 for i in range(60)],
                "close": [10.0 + i * 0.1 for i in range(60)],
                "vol": [1000000 + i * 10000 for i in range(60)],
                "pct_chg": [1.0] * 60,
                "adj_factor": [1.0] * 60,
            }
        )
        row = {
            "ts_code": "000001.SZ",
            "name": "平安银行",
            "close": 15.0,
            "total_mv": 1000000000,
            "pe": 10.5,
            "pb": 1.2,
        }
        prefetched = PreFetchedContext(
            concepts_map={"000001.SZ": ["金融", "银行"]},
            capital={
                "moneyflow_df": pd.DataFrame(),
                "top_list_df": pd.DataFrame(),
                "northbound_df": pd.DataFrame(),
            },
        )
        result = await mock_strategy._mixin_analyze_single(
            row, mock_dp, mock_ai_client, prefetched, history_df=history_df
        )
        assert result is not None
        assert result["score"] == 75

    @staticmethod
    def _history_df(rows: int) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, rows + 1)],
                "open": [10.0 + i * 0.1 for i in range(rows)],
                "high": [10.5 + i * 0.1 for i in range(rows)],
                "low": [9.5 + i * 0.1 for i in range(rows)],
                "close": [10.0 + i * 0.1 for i in range(rows)],
                "vol": [1000000 + i * 10000 for i in range(rows)],
                "pct_chg": [1.0] * rows,
                "adj_factor": [1.0] * rows,
            }
        )

    @pytest.mark.asyncio
    async def test_backtest_without_trade_date_skips_unbounded_history_fetch(
        self, mock_strategy, mock_dp, mock_ai_client
    ):
        """D04-01 / R24：回测缺 trade_date 时不得以 end_date=None 取历史（无界查到今日）。

        按缺失处理并显式告警，技术面沿既有「数据不足」哨兵表达（R21）。
        """
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext(is_backtest=True, trade_date=None)
        await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)

        mock_dp.get_stock_history.assert_not_awaited()
        tech_context = mock_ai_client.analyze_stock.call_args.args[1]
        assert tech_context["kdj_signal"] == I18n.get("ai_data_insufficient")

    @pytest.mark.asyncio
    async def test_live_without_trade_date_still_fetches_history(self, mock_strategy, mock_dp, mock_ai_client):
        """实盘（非历史）缺 trade_date：既有行为不变，仍按不限 end_date 取历史。"""
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext()
        await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)

        mock_dp.get_stock_history.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_kdj_sentinel_not_injected_into_tech_context(self, mock_strategy, mock_dp, mock_ai_client):
        """UIR-X01-104 / R21：get_kdj 数据不足走 ("UNKNOWN", 0, 0, 0) 哨兵，
        0 不得作为 k/j 数值进入 prompt；kdj_signal 按技术面「数据不足」约定表达。"""
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        # 默认 mock dp.get_stock_history 返回空 DataFrame → len(df) < n 走哨兵分支
        prefetched = PreFetchedContext()
        await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)

        tech_context = mock_ai_client.analyze_stock.call_args.args[1]
        assert "k" not in tech_context
        assert "j" not in tech_context
        assert tech_context["kdj_signal"] == I18n.get("ai_data_insufficient")
        assert tech_context["ma_alignment"] == I18n.get("ai_data_insufficient")

    @pytest.mark.asyncio
    async def test_kdj_short_history_sentinel_not_injected(self, mock_strategy, mock_dp, mock_ai_client):
        """次新股/极短历史（3 行）同样不得把哨兵 0 当作 KDJ 数值注入。"""
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext()
        await mock_strategy._mixin_analyze_single(
            row, mock_dp, mock_ai_client, prefetched, history_df=self._history_df(3)
        )

        tech_context = mock_ai_client.analyze_stock.call_args.args[1]
        assert "k" not in tech_context
        assert "j" not in tech_context
        assert tech_context["kdj_signal"] == I18n.get("ai_data_insufficient")

    @pytest.mark.asyncio
    async def test_kdj_flat_price_real_values_kept(self, mock_strategy, mock_dp, mock_ai_client):
        """一字板/全横盘（整窗同价）→ RSV 取中性 50，属真实计算值，不得被当作缺失删除。"""
        rows = 20
        history_df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, rows + 1)],
                "open": [10.0] * rows,
                "high": [10.0] * rows,
                "low": [10.0] * rows,
                "close": [10.0] * rows,
                "vol": [1000000] * rows,
                "pct_chg": [0.0] * rows,
                "adj_factor": [1.0] * rows,
            }
        )
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext()
        await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched, history_df=history_df)

        tech_context = mock_ai_client.analyze_stock.call_args.args[1]
        assert tech_context["kdj_signal"] == "NEUTRAL"
        assert tech_context["k"] == 50.0
        assert tech_context["j"] == 50.0

    @pytest.mark.asyncio
    async def test_kdj_real_zero_value_not_dropped(self, mock_strategy, mock_dp, mock_ai_client):
        """真实 K/J=0（正常枚举 + 数值）不得被按数值判定为哨兵而误删。"""
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext()
        with patch(
            "strategies.ai_mixin.TechnicalAnalysis.get_kdj",
            return_value=("OVERSOLD", 0.0, 20.0, 0.0),
        ):
            await mock_strategy._mixin_analyze_single(
                row, mock_dp, mock_ai_client, prefetched, history_df=self._history_df(30)
            )

        tech_context = mock_ai_client.analyze_stock.call_args.args[1]
        assert tech_context["kdj_signal"] == "OVERSOLD"
        assert tech_context["k"] == 0.0
        assert tech_context["j"] == 0.0

    @pytest.mark.asyncio
    async def test_kdj_partial_none_does_not_write_half_pair(self, mock_strategy, mock_dp, mock_ai_client):
        """J 缺失（如末窗缺价）时整体按「数据不足」处理，不写半套 k/j 数值。"""
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext()
        with patch(
            "strategies.ai_mixin.TechnicalAnalysis.get_kdj",
            return_value=("NEUTRAL", 12.3, 20.0, None),
        ):
            await mock_strategy._mixin_analyze_single(
                row, mock_dp, mock_ai_client, prefetched, history_df=self._history_df(30)
            )

        tech_context = mock_ai_client.analyze_stock.call_args.args[1]
        assert "k" not in tech_context
        assert "j" not in tech_context
        assert tech_context["kdj_signal"] == I18n.get("ai_data_insufficient")

    @pytest.mark.asyncio
    async def test_analyze_with_ai_error(self, mock_strategy, mock_dp, mock_ai_client):
        mock_ai_client.analyze_stock = AsyncMock(side_effect=Exception("AI Error"))
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext()
        result = await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)
        assert result is None

    @pytest.mark.asyncio
    async def test_analyze_with_zero_score(self, mock_strategy, mock_dp, mock_ai_client):
        mock_ai_client.analyze_stock = AsyncMock(return_value={"score": 0})
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext()
        result = await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)
        assert result["score"] == 0

    @pytest.mark.asyncio
    async def test_analyze_context_builder_failure_logged(self, mock_strategy, mock_dp, mock_ai_client):
        """context builder 抛异常时应被 log_classified 吞没，不阻断后续分析。

        覆盖 _mixin_analyze_single 中 builder 调用的 except 分支。
        """

        def _exploding_builder(row, prefetched):
            raise RuntimeError("builder boom")

        mock_strategy.register_context_builder("boom", _exploding_builder)
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0}
        prefetched = PreFetchedContext()
        # 不应抛异常，异常在 builder 调用处被吞没
        result = await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)
        assert result is not None

    @pytest.mark.asyncio
    async def test_analyze_name_ranges_failure_falls_back(self, mock_strategy, mock_dp, mock_ai_client):
        """DS-02 P3：get_name_ranges 抛异常时降级为当前名称 ST 判定，不阻断分析。

        覆盖 ai_mixin 中 name_ranges 拉取的 except Exception 分支。
        """
        mock_dp.cache.stock_name_history_dao.get_name_ranges = AsyncMock(side_effect=RuntimeError("name ranges boom"))
        history_df = pd.DataFrame(
            {
                "trade_date": [f"202403{str(i).zfill(2)}" for i in range(1, 61)],
                "open": [10.0 + i * 0.1 for i in range(60)],
                "high": [10.5 + i * 0.1 for i in range(60)],
                "low": [9.5 + i * 0.1 for i in range(60)],
                "close": [10.0 + i * 0.1 for i in range(60)],
                "vol": [1000000 + i * 10000 for i in range(60)],
                "pct_chg": [1.0] * 60,
                "adj_factor": [1.0] * 60,
            }
        )
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 15.0}
        prefetched = PreFetchedContext()
        result = await mock_strategy._mixin_analyze_single(
            row, mock_dp, mock_ai_client, prefetched, history_df=history_df
        )
        assert result is not None
        assert result["score"] == 75
        mock_dp.cache.stock_name_history_dao.get_name_ranges.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_analyze_name_ranges_cancelled_propagates(self, mock_strategy, mock_dp, mock_ai_client):
        """DS-02 P3：get_name_ranges 抛 asyncio.CancelledError 必须传播（R2），不降级吞没。"""
        mock_dp.cache.stock_name_history_dao.get_name_ranges = AsyncMock(side_effect=asyncio.CancelledError())
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 15.0}
        prefetched = PreFetchedContext()
        with pytest.raises(asyncio.CancelledError):
            await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched)
        # 强断言：异常确实来自 name_ranges 拉取，而非被降级吞没
        mock_dp.cache.stock_name_history_dao.get_name_ranges.assert_awaited_once()

    # ---- D3-06：超跌特征仅用可证实复权价 + 收敛窗口 + 阈值透传 ----

    @staticmethod
    def _rsi_history(close: list[float], adj_factor: list[float | None]) -> pd.DataFrame:
        rows = len(close)
        return pd.DataFrame(
            {
                "trade_date": [f"2024{i:04d}" for i in range(rows)],
                "open": close,
                "high": [c * 1.01 for c in close],
                "low": [c * 0.99 for c in close],
                "close": close,
                "vol": [1_000_000] * rows,
                "pct_chg": [0.0] * rows,
                "adj_factor": adj_factor,
            }
        )

    @pytest.mark.asyncio
    async def test_rsi_feature_uses_qfq_adjusted_close(self, mock_strategy, mock_dp, mock_ai_client):
        """D3-06：除权跳空不得被误判为超卖——按复权价计算 RSI。"""
        n = 80
        # 前 79 日缓慢上升，最后一日除权（价格减半、因子翻倍）；复权后连续上升。
        raw = [100.0 + i * 0.1 for i in range(n - 1)] + [53.95]
        adj = [1.0] * (n - 1) + [2.0]
        history_df = self._rsi_history(raw, adj)
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": raw[-1], "_rsi_period": 14}
        prefetched = PreFetchedContext()
        await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched, history_df=history_df)

        # 未复权原价在除权日断崖 → 末值为超卖
        raw_result = TechnicalAnalysis.analyze_rsi_oversold_features(pd.Series(raw), period=14)
        assert raw_result["consecutive_oversold_days"] > 0
        # 复权后连续上升 → 不构成超卖
        assert row["_rsi_consecutive_days"] == 0

    @pytest.mark.asyncio
    async def test_rsi_feature_skips_when_adj_factor_unknown(self, mock_strategy, mock_dp, mock_ai_client):
        """D3-06 / R21：复权因子未知时跳过并标注，绝不回退原价。"""
        n = 80
        history_df = self._rsi_history([100.0 + i * 0.1 for i in range(n)], [None] * n)
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 107.9, "_rsi_period": 14}
        prefetched = PreFetchedContext()
        await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched, history_df=history_df)

        assert "历史数据不足" in row["_rsi_feature_text"]
        assert "已连续" not in row["_rsi_feature_text"]
        assert "_rsi_consecutive_days" not in row

    @pytest.mark.asyncio
    async def test_rsi_feature_skips_below_convergence_window(self, mock_strategy, mock_dp, mock_ai_client):
        """D3-06：历史长度不足 period*5 收敛门槛时跳过并标注。"""
        n = 60  # < 14 * 5
        history_df = self._rsi_history([100.0 + i * 0.1 for i in range(n)], [1.0] * n)
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 105.9, "_rsi_period": 14}
        prefetched = PreFetchedContext()
        await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched, history_df=history_df)

        assert "历史数据不足" in row["_rsi_feature_text"]

    @pytest.mark.asyncio
    async def test_rsi_feature_skips_when_adj_factor_nonpositive(self, mock_strategy, mock_dp, mock_ai_client):
        """D3-06：复权因子含 0/非有限值时跳过并标注。"""
        n = 80
        adj: list[float | None] = [1.0] * n
        adj[10] = 0.0
        history_df = self._rsi_history([100.0 + i * 0.1 for i in range(n)], adj)
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 107.9, "_rsi_period": 14}
        prefetched = PreFetchedContext()
        await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched, history_df=history_df)

        assert "历史数据不足" in row["_rsi_feature_text"]

    @pytest.mark.asyncio
    async def test_rsi_feature_threshold_passthrough(self, mock_strategy, mock_dp, mock_ai_client):
        """D3-06：用户实际 _rsi_threshold 驱动超卖文案，不再硬编码 <30。"""
        n = 80
        history_df = self._rsi_history([100.0 + i * 0.1 for i in range(n)], [1.0] * n)
        row = {"ts_code": "000001.SZ", "name": "平安银行", "close": 107.9, "_rsi_period": 14, "_rsi_threshold": 42}
        prefetched = PreFetchedContext()
        await mock_strategy._mixin_analyze_single(row, mock_dp, mock_ai_client, prefetched, history_df=history_df)

        assert "(<42)" in row["_rsi_feature_text"]


class TestAIStrategyMixinBuildResultRowD36:
    """D3-6: _build_result_row 不再以 score==0 丢弃行，并携带 ai_status 状态。

    覆盖 analyzed / rejected / failed 三态，验证"AI 明确否决"与"分析失败"可区分。
    """

    def test_analyzed_score_positive(self):
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ", "name": "平安银行"},
            {"score": 88, "summary": "看好", "confidence": 90, "thinking": "t", "uncertainty_factors": []},
        )
        assert row["ai_status"] == "analyzed"
        assert row["ai_score"] == 88
        assert "看好" in row["ai_reason"]
        assert I18n.get("ai_confidence_label") in row["ai_reason"]
        assert row["confidence"] == 90

    def test_rejected_zero_score_kept(self):
        """score==0（模型明确否决）时行保留，ai_status=rejected，ai_reason 承载否决理由。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ", "name": "平安银行"},
            {"score": 0, "summary": "财务造假嫌疑", "thinking": "", "uncertainty_factors": []},
        )
        assert row["ai_status"] == "rejected"
        assert row["ai_score"] == 0
        assert row["ai_reason"] == "财务造假嫌疑"
        # 保留原始候选列
        assert row["ts_code"] == "000001.SZ"
        assert row["name"] == "平安银行"

    def test_failed_none_res_kept(self):
        """res=None（分析失败）时行保留，ai_status=failed，ai_score=None。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ", "name": "平安银行"},
            None,
            error_reason="timeout",
        )
        assert row["ai_status"] == "failed"
        assert row["ai_score"] is None
        assert row["ai_reason"] == "timeout"
        assert row["ts_code"] == "000001.SZ"

    def test_failed_exception_res_kept(self):
        """res 为 Exception（网络失败）时行保留，ai_status=failed。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ", "name": "平安银行"},
            ValueError("boom"),
        )
        assert row["ai_status"] == "failed"
        assert row["ai_score"] is None

    def test_analyzed_score_out_of_range_is_failed(self):
        """R21（纵深防御）：越界 score（绕过 validate 直接进 _build_result_row）置 None
        按"未打分"处理（failed），不钳位成满分/否决——与 validate 语义对齐。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ", "name": "平安银行"},
            {"score": 150, "summary": "", "thinking": "", "uncertainty_factors": []},
        )
        assert row["ai_status"] == "failed"
        assert row["ai_score"] is None

    def test_missing_confidence_kept_none(self):
        """AI-02: LLM 未返回 confidence 时不伪造为 50，保留 None（R21 缺失用 None）。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ", "name": "平安银行"},
            {"score": 88, "summary": "看好", "thinking": "t", "uncertainty_factors": []},
        )
        assert row["ai_status"] == "analyzed"
        assert row["confidence"] is None
        # 缺失 confidence 不应污染 summary 文案（第 979 行 if confidence is not None 保护）
        assert "置信度" not in row["ai_reason"]

    def test_analyzed_carries_conclusion_label(self):
        """MAJOR-01: 正常分析行透传模型结论枚举。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ"},
            {"score": 88, "summary": "看好", "conclusion_label": "strong_buy"},
        )
        assert row["ai_status"] == "analyzed"
        assert row["conclusion_label"] == "strong_buy"

    def test_rejected_carries_conclusion_label(self):
        """MAJOR-01: score==0 且 conclusion_label=reject 时结论随行保留（不被整体丢弃）。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ"},
            {"score": 0, "summary": "资金链断裂隐患", "conclusion_label": "reject"},
        )
        assert row["ai_status"] == "rejected"
        assert row["ai_score"] == 0
        assert row["conclusion_label"] == "reject"

    def test_failed_sets_conclusion_label_none(self):
        """MAJOR-01/R21: 分析失败行结论置 None。"""
        row = AIStrategyMixin._build_result_row({"ts_code": "000001.SZ"}, None, error_reason="timeout")
        assert row["ai_status"] == "failed"
        assert row["conclusion_label"] is None

    def test_missing_conclusion_label_is_none(self):
        """R21: 模型未给 conclusion_label 时为 None，不伪造。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ"},
            {"score": 88, "summary": "看好"},
        )
        assert row["ai_status"] == "analyzed"
        assert row["conclusion_label"] is None

    def test_execution_metadata_passthrough(self):
        """S4（s4_plan §3.3）：analyze_stock 新链返回 execution_metadata → 随行透传。"""
        exec_meta = {"invocation_id": "inv-1", "ai_status": "succeeded", "config_revision": 7}
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ"},
            {"score": 88, "summary": "看好", "execution_metadata": exec_meta},
        )
        assert row["execution_metadata"] == exec_meta

    def test_execution_metadata_missing_not_set(self):
        """旧链返回（无 execution_metadata 键）不设键——save_results 提取 None（R21 不伪装）。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ"},
            {"score": 88, "summary": "看好"},
        )
        assert "execution_metadata" not in row

    def test_execution_metadata_non_dict_ignored(self):
        """execution_metadata 非 dict（异常返回形状）不透传，防脏数据入库。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ"},
            {"score": 88, "summary": "看好", "execution_metadata": "bogus"},
        )
        assert "execution_metadata" not in row

    # --- MINOR-01: 置信度不再截断取整/钳位，越界与缺失一律 None（R21） ---

    def test_confidence_out_of_range_is_none(self):
        """MINOR-01/R21（纵深防御）：越界 confidence（绕过 validate）置 None，不钳位为 100。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ"},
            {"score": 88, "summary": "看好", "confidence": 500},
        )
        assert row["ai_status"] == "analyzed"
        assert row["confidence"] is None
        # 越界值不得污染 summary 文案
        assert "500" not in row["ai_reason"]

    def test_confidence_negative_is_none(self):
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ"},
            {"score": 88, "summary": "看好", "confidence": -3},
        )
        assert row["confidence"] is None

    def test_confidence_zero_kept(self):
        """0 是合法置信度（0%），非缺失，保留 0 而非置 None。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ"},
            {"score": 88, "summary": "看好", "confidence": 0},
        )
        assert row["confidence"] == 0

    def test_confidence_fractional_kept_without_truncation(self):
        """MINOR-01: 百分数小数不再被 int() 截断取整（85.5 保留 85.5，非 85）。"""
        row = AIStrategyMixin._build_result_row(
            {"ts_code": "000001.SZ"},
            {"score": 88, "summary": "看好", "confidence": 85.5},
        )
        assert row["confidence"] == 85.5

    def test_confidence_normalized_probability_flow(self):
        """MINOR-01 端到端：validate 归一化 0.85 → 85，_build_result_row 消费到 85（不再截断为 1）。"""
        res = validate_ai_analysis_response({"score": 88, "summary": "看好", "confidence": 0.85})
        row = AIStrategyMixin._build_result_row({"ts_code": "000001.SZ"}, res)
        assert row["confidence"] == 85

    # --- D04-11: bool 是 int 子类，布尔输出不得伪装成数值分数（R21） ---

    def test_bool_confidence_is_none(self):
        """D04-11：confidence=True/False 是模型布尔输出，不得落成 1%/0% 置信度。"""
        for raw in (True, False):
            row = AIStrategyMixin._build_result_row(
                {"ts_code": "000001.SZ"},
                {"score": 88, "summary": "看好", "confidence": raw},
            )
            assert row["confidence"] is None
            # 布尔值不得污染 summary 文案（缺失语义）
            assert "True" not in row["ai_reason"]
            assert "False" not in row["ai_reason"]

    def test_bool_score_is_failed_not_rejected(self):
        """D04-11：score=True/False 不得被当成 1 分/0 分（0 分会被判为 AI 明确否决）。"""
        for raw in (True, False):
            row = AIStrategyMixin._build_result_row(
                {"ts_code": "000001.SZ"},
                {"score": raw, "summary": "看好", "thinking": ""},
            )
            assert row["ai_status"] == "failed"
            assert row["ai_score"] is None


class TestBuildCapitalFlowText:
    def test_no_data(self):
        result = _build_capital_flow_text("000001.SZ", {})
        assert "暂不可用" in result

    def test_moneyflow_with_data(self):
        mf_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "buy_lg_amount": [100.0],
                "sell_lg_amount": [50.0],
                "buy_elg_amount": [200.0],
                "sell_elg_amount": [80.0],
                "net_mf_amount": [170.0],
            }
        )
        result = _build_capital_flow_text("000001.SZ", {"moneyflow_df": mf_df})
        assert "主力净流入" in result

    def test_moneyflow_no_stock(self):
        mf_df = pd.DataFrame(
            {
                "ts_code": ["000002.SZ"],
                "buy_lg_amount": [100.0],
                "sell_lg_amount": [50.0],
            }
        )
        result = _build_capital_flow_text("000001.SZ", {"moneyflow_df": mf_df})
        assert "当日无记录" in result

    def test_top_list_with_data(self):
        tl_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "reason": ["涨幅偏离"],
                "net_amount": [5000.0],
            }
        )
        with patch("strategies.ai_context.capital_flow.get_column_unit", return_value="wan_yuan"):
            result = _build_capital_flow_text("000001.SZ", {"top_list_df": tl_df})
        assert "龙虎榜" in result

    def test_top_list_multiple_reasons_all_listed_in_sorted_order(self):
        """MINOR-03：同一股票当日多条上榜记录须全部列出，并按规范化 reason 稳定排序（不依赖 DB 返回顺序）。"""
        reasons = [
            "连续三个交易日内涨幅偏离值累计达20%",
            "日涨幅偏离值达7%",
            "日振幅值达15%",
            "日涨幅偏离值达7%",  # 与第 2 条重复，用于校验稳定排序
        ]
        tl_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 4,
                "reason": reasons,
                "net_amount": [5000.0, 12000.0, 800.0, 600.0],
            }
        )
        with patch("strategies.ai_context.capital_flow.get_column_unit", return_value="wan_yuan"):
            text = _build_capital_flow_text("000001.SZ", {"top_list_df": tl_df})

        assert I18n.get("ai_top_list_yes") in text
        # 四条记录的理由与净买入额全部出现
        assert text.count(I18n.get("ai_reason")) == 4
        for reason in set(reasons):
            assert reason in text
        assert "1.20亿元" in text  # 12000 万
        assert "5000.00万元" in text
        assert "800.00万元" in text
        assert "600.00万元" in text
        # 输出顺序与按（reason, 净买入额）排序一致
        expected_order = sorted(set(reasons))
        positions = [text.index(reason) for reason in expected_order]
        assert positions == sorted(positions)
        # 相同 reason 的两条按净买入额升序（600 万在前，12000 万在后）
        assert text.index("600.00万元") < text.index("1.20亿元")

    def test_top_list_same_reason_secondary_sort_is_row_order_independent(self):
        """MINOR-03 收口：同 reason 时以净买入额为二级键排序，输出与 DB 返回行序无关。"""
        rows = [
            {"ts_code": "000001.SZ", "reason": "日涨幅偏离值达7%", "net_amount": 12000.0},
            {"ts_code": "000001.SZ", "reason": "日涨幅偏离值达7%", "net_amount": 600.0},
        ]
        with patch("strategies.ai_context.capital_flow.get_column_unit", return_value="wan_yuan"):
            text_forward = _build_capital_flow_text("000001.SZ", {"top_list_df": pd.DataFrame(rows)})
            text_reversed = _build_capital_flow_text("000001.SZ", {"top_list_df": pd.DataFrame(list(reversed(rows)))})

        assert text_forward == text_reversed
        assert text_forward.index("600.00万元") < text_forward.index("1.20亿元")

    def test_top_list_missing_net_amount_renders_na(self):
        """MINOR-03 收口：净买入额缺失/非有限渲染 N/A，不得伪装成业务合法的 0 元（R21）。"""
        tl_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 4,
                "reason": ["理由一", "理由二", "理由三", "理由四"],
                "net_amount": [None, float("nan"), float("inf"), 5000.0],
            }
        )
        with patch("strategies.ai_context.capital_flow.get_column_unit", return_value="wan_yuan"):
            text = _build_capital_flow_text("000001.SZ", {"top_list_df": tl_df})

        assert text.count(f"{I18n.get('ai_net_buy')}: N/A") == 3
        assert "0元" not in text
        assert "5000.00万元" in text

    def test_top_list_single_row_matches_legacy_format(self):
        """单行上榜时输出须与既有格式逐字一致。"""
        tl_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "reason": ["涨幅偏离"],
                "net_amount": [5000.0],
            }
        )
        with patch("strategies.ai_context.capital_flow.get_column_unit", return_value="wan_yuan"):
            text = _build_capital_flow_text("000001.SZ", {"top_list_df": tl_df})

        expected_line = (
            f"{I18n.get('ai_top_list_yes')} ({I18n.get('ai_reason')}: 涨幅偏离, {I18n.get('ai_net_buy')}: 5000.00万元)"
        )
        tl_lines = [line for line in text.splitlines() if line.startswith(I18n.get("ai_top_list_yes"))]
        assert tl_lines == [expected_line]

    def test_top_list_no_stock_record_uses_sentinel(self):
        """当日无该股龙虎榜记录时输出 ai_top_list_no 哨兵。"""
        tl_df = pd.DataFrame(
            {
                "ts_code": ["000002.SZ"],
                "reason": ["涨幅偏离"],
                "net_amount": [5000.0],
            }
        )
        text = _build_capital_flow_text("000001.SZ", {"top_list_df": tl_df})
        assert I18n.get("ai_top_list_no") in text

    def test_top_list_missing_or_empty_uses_na_sentinel(self):
        """top_list_df 为 None 或空表时输出 ai_top_list_na 哨兵。"""
        for tl_df in (None, pd.DataFrame()):
            text = _build_capital_flow_text("000001.SZ", {"top_list_df": tl_df})
            assert I18n.get("ai_top_list_na") in text

    def test_top_list_blank_or_nan_reason_renders_na(self):
        """reason 为 None / NaN / 空串时容错渲染为 N/A，且不抛错。"""
        tl_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"] * 3,
                "reason": [None, float("nan"), ""],
                "net_amount": [5000.0, 600.0, 800.0],
            }
        )
        with patch("strategies.ai_context.capital_flow.get_column_unit", return_value="wan_yuan"):
            text = _build_capital_flow_text("000001.SZ", {"top_list_df": tl_df})
        assert I18n.get("ai_top_list_yes") in text
        assert text.count(I18n.get("ai_reason")) == 3
        assert text.count("N/A") == 3

    def test_northbound_with_data(self):
        nb_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "vol": [100000.0],
                "ratio": [2.5],
            }
        )
        result = _build_capital_flow_text("000001.SZ", {"northbound_df": nb_df})
        assert "北向持股" in result

    def test_northbound_no_stock(self):
        nb_df = pd.DataFrame(
            {
                "ts_code": ["000002.SZ"],
                "vol": [100000.0],
                "ratio": [2.5],
            }
        )
        result = _build_capital_flow_text("000001.SZ", {"northbound_df": nb_df})
        assert "当日无持股记录" in result

    def test_formats_top_list_net_amount_as_yuan_based_unit(self):
        text = _build_capital_flow_text(
            "000001.SZ",
            {
                "moneyflow_df": pd.DataFrame(),
                "top_list_df": pd.DataFrame(
                    {
                        "ts_code": ["000001.SZ"],
                        "reason": ["日跌幅偏离值达到7%的前五只证券"],
                        "net_amount": [-97685500.0],
                    }
                ),
                "northbound_df": pd.DataFrame(),
            },
        )
        assert "净买入: -9768.55万元" in text
        assert "亿元" not in text

    def test_formats_moneyflow_amount_as_wan_yuan_based_unit(self):
        text = _build_capital_flow_text(
            "000001.SZ",
            {
                "moneyflow_df": pd.DataFrame(
                    {
                        "ts_code": ["000001.SZ"],
                        "buy_lg_amount": [1200.0],
                        "sell_lg_amount": [200.0],
                        "buy_elg_amount": [800.0],
                        "sell_elg_amount": [100.0],
                        "net_mf_amount": [2500.0],
                    }
                ),
                "top_list_df": pd.DataFrame(),
                "northbound_df": pd.DataFrame(),
            },
        )
        assert "主力净流入: 1700.00万元" in text
        assert "全市场净流入: 2500.00万元" in text

    def test_prefers_top_list_unit_metadata_over_default_assumption(self):
        top_list_df = attach_column_units(
            pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "reason": ["机构专用席位净买入"],
                    "net_amount": [12000.0],
                }
            ),
            {"net_amount": "wan_yuan"},
        )
        text = _build_capital_flow_text(
            "000001.SZ",
            {
                "moneyflow_df": pd.DataFrame(),
                "top_list_df": top_list_df,
                "northbound_df": pd.DataFrame(),
            },
        )
        assert "净买入: 1.20亿元" in text

    def test_build_capital_flow_text_includes_top_inst(self):
        """Phase 3C：top_inst 段落注入 + ai_label_top_inst 标签注册。

        覆盖 §4.2.3 测试约束：验证 _build_capital_flow_text 预取 top_inst 后
        输出含 ai_label_top_inst 标签，且段落文本含 locale key 翻译。
        """
        ti_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [pd.Timestamp("2024-01-18")],
                "net_buy": [120000000.0],  # 1.2 亿元（DAT-09 契约字段）
            }
        )
        labels: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            client.is_api_covered_by_tier.return_value = True  # 档位覆盖，无 stale 标注
            text = _build_capital_flow_text(
                "000001.SZ",
                {"top_inst_df": ti_df},
                labels_out=labels,
            )
        assert I18n.get("ai_top_inst_yes") in text
        assert "净买入" in text  # ai_net_buy 翻译
        assert "ai_label_top_inst" in labels

    def test_build_capital_flow_text_top_inst_empty_no_label(self):
        """Phase 3C：top_inst 段空 df 时不注入占位文本、不注册标签（§4.4.5）。"""
        labels: list[str] = []
        text = _build_capital_flow_text(
            "000001.SZ",
            {"top_inst_df": pd.DataFrame()},
            labels_out=labels,
        )
        assert I18n.get("ai_top_inst_yes") not in text
        assert "ai_label_top_inst" not in labels

    def test_build_capital_flow_text_top_inst_stale_annotation(self):
        """Phase 3C：top_inst 档位不覆盖时由 _build_stale_section 标注 stale。"""
        ti_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "trade_date": [pd.Timestamp("2024-01-18")],
                "net_buy": [120000000.0],
            }
        )
        labels: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            client.is_api_covered_by_tier.return_value = False  # 档位不覆盖，stale 标注
            text = _build_capital_flow_text(
                "000001.SZ",
                {"top_inst_df": ti_df},
                labels_out=labels,
            )
        assert "【数据停止更新" in text
        assert I18n.get("ai_top_inst_yes") in text
        assert "ai_label_top_inst" in labels


class TestBuildFinancialsText:
    def test_full_data(self):
        row = {
            "pe_ttm": 15.5,
            "pb": 1.2,
            "roe": 12.0,
            "grossprofit_margin": 30.0,
            "debt_to_assets": 40.0,
            "or_yoy": 20.0,
            "netprofit_yoy": 25.0,
            "total_mv": 500000.0,
            "dv_ttm": 3.0,
        }
        result = _build_financials_text(row)
        assert "PE(TTM)" in result
        assert "PEG" in result

    def test_negative_growth_peg_na(self):
        row = {
            "pe_ttm": 15.0,
            "netprofit_yoy": -5.0,
            "total_mv": 500000.0,
        }
        result = _build_financials_text(row)
        assert "N/A" in result

    def test_missing_data(self):
        row = {}
        result = _build_financials_text(row)
        assert "PE(TTM)" in result

    def test_roe_annualized_annotates_report_period(self):
        """D04-12: 优先展示年化 ROE 并标注报告期（避免一季报累计口径误导 AI）。"""
        row = {"roe": 4.0, "roe_annualized": 16.0, "fin_end_date": datetime.date(2025, 3, 31)}
        result = _build_financials_text(row)
        assert I18n.get("ai_roe_annualized") in result
        assert "16.00%" in result
        assert "2025-03-31" in result

    def test_roe_cumulative_fallback_annotates_basis_and_period(self):
        """D04-12: 无年化列时回退累计口径原值，但必须标注口径与报告期。"""
        row = {"roe": 4.0, "fin_end_date": datetime.date(2025, 3, 31)}
        result = _build_financials_text(row)
        assert I18n.get("ai_roe_cumulative") in result
        assert "2025-03-31" in result

    def test_roe_missing_period_marked_unknown(self):
        """D04-12: 有 ROE 但缺报告期时显式标注未知，不静默省略。"""
        result = _build_financials_text({"roe": 12.0})
        assert I18n.get("ai_unknown") in result


class TestBuildMultiPeriodFinancials:
    @pytest.mark.asyncio
    async def test_empty_df(self):
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=pd.DataFrame())
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache)
        assert result_valid is False
        assert result_text == ""
        assert "不足" not in result_text  # 不再返回翻译文本

    @pytest.mark.asyncio
    async def test_with_data(self):
        df = pd.DataFrame(
            {
                "roe": [10.0, 12.0, 11.0],
                "grossprofit_margin": [30.0, 28.0, 32.0],
                "or_yoy": [15.0, 20.0, 18.0],
                "netprofit_yoy": [25.0, 30.0, 22.0],
            }
        )
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache)
        assert result_valid is True
        assert "ROE" in result_text

    @pytest.mark.asyncio
    async def test_with_cashflow(self):
        df = pd.DataFrame(
            {
                "n_cashflow_act": [500.0],
                "n_income_attr_p": [200.0],
            }
        )
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache)
        assert result_valid is True
        assert "现金流" in result_text

    @pytest.mark.asyncio
    async def test_prefetched_data(self):
        df = pd.DataFrame({"roe": [10.0, 12.0]})
        prefetched = {"000001.SZ": {"financial_history": df}}
        cache = MagicMock()
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache, prefetched=prefetched)
        assert result_valid is True
        assert "ROE" in result_text

    @pytest.mark.asyncio
    async def test_exception(self):
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(side_effect=Exception("DB error"))
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache)
        assert result_valid is False
        assert result_text == ""

    @pytest.mark.asyncio
    async def test_none_data(self):
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=None)
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache)
        assert result_valid is False
        assert result_text == ""

    @pytest.mark.asyncio
    async def test_cashflow_ratio(self):
        df = pd.DataFrame(
            {
                "end_date": ["20231231", "20230930", "20230630", "20230331"],
                "roe": [12.5, 11.8, 10.5, 9.2],
                "grossprofit_margin": [35.0, 34.5, 33.8, 32.5],
                "or_yoy": [15.0, 12.0, 8.0, 5.0],
                "netprofit_yoy": [20.0, 18.0, 15.0, 10.0],
                "n_cashflow_act": [100000000, 90000000, 80000000, 70000000],
                "n_income_attr_p": [50000000, 45000000, 40000000, 35000000],
            }
        )
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache)
        assert result_valid is True
        assert result_text is not None

    @pytest.mark.asyncio
    async def test_cashflow_ratio_aligns_same_period(self):
        """D13-004：最新期缺净利润时不得用上一期净利润配对（防跨期错配）。"""
        df = pd.DataFrame(
            {
                "end_date": ["20231231", "20230930"],
                "n_cashflow_act": [100.0, 50.0],
                "n_income_attr_p": [float("nan"), 10.0],
            }
        )
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache)
        assert result_valid is True
        assert "现金流/净利润: 5.00" in result_text  # 同一期（20230930）：50/10
        assert "现金流/净利润: 10.00" not in result_text  # 100（最新期）/10（上一期）为跨期错配

    @pytest.mark.asyncio
    async def test_cashflow_ratio_missing_side_omitted(self):
        """D13-004：仅一侧有值时不输出该指标（缺侧省略，不伪造）。"""
        df = pd.DataFrame(
            {
                "end_date": ["20231231"],
                "roe": [12.0],
                "n_cashflow_act": [100.0],
                "n_income_attr_p": [float("nan")],
            }
        )
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        labels_out: list[str] = []
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache, labels_out=labels_out)
        assert result_valid is True
        assert "现金流/净利润" not in result_text
        assert "ai_label_cf_profit_ratio" not in labels_out

    @pytest.mark.asyncio
    async def test_goodwill_ratio_aligns_same_period(self):
        """D13-004：最新期缺总资产时不得用上一期总资产配对。"""
        df = pd.DataFrame(
            {
                "end_date": ["20231231", "20230930"],
                "total_assets": [float("nan"), 1000.0],
                "goodwill": [200.0, 100.0],
            }
        )
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache)
        assert result_valid is True
        assert "商誉/总资产: 10.00%" in result_text  # 同一期（20230930）：100/1000
        assert "商誉/总资产: 20.00%" not in result_text  # 200（最新期）/1000（上一期）为跨期错配

    @pytest.mark.asyncio
    async def test_ratio_denominator_non_positive_omitted(self):
        """D13-004：分母为 0/负时省略比率，避免除零或无经济含义的比值。"""
        df = pd.DataFrame(
            {
                "end_date": ["20231231"],
                "total_assets": [0.0],
                "goodwill": [100.0],
                "n_cashflow_act": [100.0],
                "n_income_attr_p": [0.0],
            }
        )
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        result_text, _ = await _build_multi_period_financials("000001.SZ", cache)
        assert "商誉/总资产" not in result_text
        assert "现金流/净利润" not in result_text

    @pytest.mark.asyncio
    async def test_paired_metrics_all_missing_omitted(self):
        """D13-004：配对列全缺时两个比率均省略，其余指标照常渲染。"""
        df = pd.DataFrame(
            {
                "end_date": ["20231231", "20230930"],
                "roe": [12.0, 11.0],
                "n_cashflow_act": [float("nan"), float("nan")],
                "n_income_attr_p": [float("nan"), float("nan")],
                "total_assets": [float("nan"), float("nan")],
                "goodwill": [float("nan"), float("nan")],
            }
        )
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache)
        assert result_valid is True
        assert "现金流/净利润" not in result_text
        assert "商誉/总资产" not in result_text
        assert "ROE" in result_text

    @pytest.mark.asyncio
    async def test_period_alignment_uses_end_date_not_row_order(self):
        """D13-004：行序/索引非降序时，仍按 end_date 取最近报告期配对。"""
        df = pd.DataFrame(
            {
                "end_date": ["20230930", "20231231"],
                "n_cashflow_act": [50.0, 100.0],
                "n_income_attr_p": [10.0, 25.0],
            },
            index=[9, 4],
        )
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache)
        assert result_valid is True
        assert "现金流/净利润: 4.00" in result_text  # 20231231：100/25

    @pytest.mark.asyncio
    async def test_passes_as_of_date_to_cache(self):
        df = pd.DataFrame({"roe": [10.0]})
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        await _build_multi_period_financials("000001.SZ", cache, as_of_date="20240701")
        cache.get_financial_reports_history.assert_called_once_with("000001.SZ", periods=8, as_of_date="20240701")

    @pytest.mark.asyncio
    async def test_no_as_of_date_passes_none(self):
        df = pd.DataFrame({"roe": [10.0]})
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        await _build_multi_period_financials("000001.SZ", cache)
        cache.get_financial_reports_history.assert_called_once_with("000001.SZ", periods=8, as_of_date=None)


class TestBuildAuxiliaryDataText:
    @pytest.mark.asyncio
    async def test_no_data(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
        assert result_valid is False
        assert result_text == ""

    @pytest.mark.asyncio
    async def test_with_audit(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=pd.DataFrame({"audit_result": ["标准无保留意见"]}))
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
        assert result_valid is True
        assert "审计意见" in result_text

    @pytest.mark.asyncio
    async def test_with_pledge_high(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=pd.DataFrame({"pledge_ratio": [45.0]}))
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
        assert result_valid is True
        assert "质押比例" in result_text
        assert "⚠️" in result_text

    @pytest.mark.asyncio
    async def test_with_holdernumber(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "holder_num": [50000],
                    "holder_num_ratio": [-8.0],
                }
            )
        )
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
        assert result_valid is True
        assert "股东人数" in result_text
        assert "筹码集中" in result_text

    @pytest.mark.asyncio
    async def test_with_dividend(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "end_date": ["20231231"],
                    "div_proc": ["实施"],
                }
            )
        )
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
        assert result_valid is True
        assert "分红" in result_text

    @pytest.mark.asyncio
    async def test_exception(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(side_effect=Exception("DB error"))
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
        assert result_valid is False
        assert result_text == ""

    @pytest.mark.asyncio
    async def test_empty_all_data(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=pd.DataFrame())
        cache.get_fina_mainbz = AsyncMock(return_value=pd.DataFrame())
        cache.get_dividend = AsyncMock(return_value=pd.DataFrame())
        cache.get_pledge_stat = AsyncMock(return_value=pd.DataFrame())
        cache.get_top10_holders = AsyncMock(return_value=pd.DataFrame())
        cache.get_stk_holdernumber = AsyncMock(return_value=pd.DataFrame())
        cache.get_fina_forecast = AsyncMock(return_value=pd.DataFrame())
        cache.get_pledge_detail = AsyncMock(return_value=pd.DataFrame())
        cache.get_share_float_upcoming = AsyncMock(return_value=pd.DataFrame())
        cache.get_stk_holdertrade = AsyncMock(return_value=pd.DataFrame())
        cache.get_express = AsyncMock(return_value=pd.DataFrame())
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
        assert result_valid is False
        assert result_text == ""

    @pytest.mark.asyncio
    async def test_high_pledge_warning(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=pd.DataFrame({"pledge_ratio": [50.0]}))
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
        assert result_valid is True
        assert "质押比例较高" in result_text

    @pytest.mark.asyncio
    async def test_holder_number_without_ratio(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "end_date": ["20231231"],
                    "holder_num": [500000],
                    "holder_num_change": [None],
                    "holder_num_ratio": [None],
                }
            )
        )
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
        assert result_valid is True
        assert "股东人数" in result_text
        assert "500,000" in result_text
        assert "筹码集中" not in result_text
        assert "筹码分散" not in result_text

    @pytest.mark.asyncio
    async def test_with_prefetched(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        prefetched = {
            "000001.SZ": {
                "audit": pd.DataFrame({"audit_result": ["标准无保留意见"]}),
                "dividend": pd.DataFrame({"end_date": ["20231231"]}),
                "pledge": pd.DataFrame({"pledge_ratio": [10.0]}),
                "holders": pd.DataFrame(
                    {
                        "end_date": ["20231231"],
                        "holder_name": ["测试股东"],
                        "hold_ratio": [30.0],
                    }
                ),
            }
        }
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, prefetched)
        assert result_valid is True
        assert result_text is not None

    @pytest.mark.asyncio
    async def test_passes_as_of_date_to_all_cache_calls(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        await _build_auxiliary_data_text("000001.SZ", cache, as_of_date="20240701")
        cache.get_fina_audit.assert_called_once_with("000001.SZ", as_of_date="20240701")
        cache.get_fina_mainbz.assert_called_once_with("000001.SZ", as_of_date="20240701")
        cache.get_dividend.assert_called_once_with("000001.SZ", as_of_date="20240701")
        cache.get_pledge_stat.assert_called_once_with("000001.SZ", as_of_date="20240701")
        cache.get_top10_holders.assert_called_once_with("000001.SZ", as_of_date="20240701")
        cache.get_stk_holdernumber.assert_called_once_with("000001.SZ", as_of_date="20240701")
        cache.get_fina_forecast.assert_called_once_with("000001.SZ", as_of_date="20240701")

    @pytest.mark.asyncio
    async def test_no_as_of_date_passes_none(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        await _build_auxiliary_data_text("000001.SZ", cache)
        cache.get_fina_audit.assert_called_once_with("000001.SZ", as_of_date=None)
        cache.get_fina_mainbz.assert_called_once_with("000001.SZ", as_of_date=None)
        cache.get_dividend.assert_called_once_with("000001.SZ", as_of_date=None)
        cache.get_pledge_stat.assert_called_once_with("000001.SZ", as_of_date=None)
        cache.get_top10_holders.assert_called_once_with("000001.SZ", as_of_date=None)
        cache.get_stk_holdernumber.assert_called_once_with("000001.SZ", as_of_date=None)

    @pytest.mark.asyncio
    async def test_holders_uses_ann_date_for_latest(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        holders_df = pd.DataFrame(
            {
                "end_date": ["20231231", "20231231"],
                "ann_date": ["20240430", "20240315"],
                "holder_name": ["股东B", "股东A"],
                "hold_ratio": [5.0, 30.0],
            }
        )
        cache.get_top10_holders = AsyncMock(return_value=holders_df)
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
        assert result_valid is True
        assert "股东B" in result_text

    @pytest.mark.asyncio
    async def test_build_auxiliary_data_text_includes_forecast(self):
        """Phase 3A：当 cache.get_fina_forecast 返回有效数据时，_build_auxiliary_data_text
        应注入业绩预告段落，并将 ai_label_forecast 加入 labels_out。

        forecast 段落经 _build_stale_section 标注：档位覆盖内（points_2000）时无 stale 前缀，
        仅注入 _format_forecast_section 输出。本测试 mock TushareClient 确保档位覆盖为 True，
        避免依赖默认 config 档位，保证测试稳定性。
        """
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": [datetime.date(2024, 9, 30)],
                    "ann_date": [datetime.date(2024, 10, 15)],
                    "type": ["预增"],
                    "p_change_min": [50.0],
                    "p_change_max": [70.0],
                }
            )
        )
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        labels_out: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            # forecast API 在 points_2000 覆盖内 → 无 stale 标注
            client.is_api_covered_by_tier.return_value = True
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, labels_out=labels_out)
        assert result_valid is True
        assert "业绩预告" in result_text
        assert "2024Q3" in result_text
        assert "预增" in result_text
        assert "50.0%-70.0%" in result_text
        assert "ai_label_forecast" in labels_out

    @pytest.mark.asyncio
    async def test_build_auxiliary_data_text_includes_pledge_detail(self):
        """Phase 3B：当 cache.get_pledge_detail 返回有效数据时，_build_auxiliary_data_text
        应注入质押明细段落，并将 ai_label_pledge_detail 加入 labels_out。

        pledge_detail 段落经 _build_stale_section 标注：档位覆盖内（points_2000）时无
        stale 前缀，仅注入 _format_pledge_detail_section 输出。本测试 mock TushareClient
        确保档位覆盖为 True，避免依赖默认 config 档位，保证测试稳定性。
        """
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "ann_date": [datetime.date(2024, 6, 28)],
                    "holder_name": ["张三"],
                    "pledge_amount": [1000000.0],
                    "start_date": [datetime.date(2024, 5, 1)],
                    "end_date": [datetime.date(2024, 6, 30)],
                    "is_release": [None],
                    "release_date": [None],
                    "pledgor": [None],
                    "holding_amount": [5000000.0],
                    "pledged_amount": [1000000.0],
                    "p_total_ratio": [35.2],
                    "h_total_ratio": [20.0],
                    "is_buyback": [None],
                }
            )
        )
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        labels_out: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            # pledge_detail API 在 points_2000 覆盖内 → 无 stale 标注
            client.is_api_covered_by_tier.return_value = True
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, labels_out=labels_out)
        assert result_valid is True
        assert "质押明细" in result_text
        assert "公告 2024-06-28" in result_text
        assert "股东 张三" in result_text
        assert "质押股数" in result_text
        assert "1000000.00" in result_text
        assert "持股总数" in result_text
        assert "5000000.00" in result_text
        assert "质押总数" in result_text
        assert "35.2%" in result_text
        assert "ai_label_pledge_detail" in labels_out

    @pytest.mark.asyncio
    async def test_pledge_detail_stale_annotation(self):
        """Phase 3B：pledge_detail 段落在档位不覆盖（如 points_120 降级）时，
        _build_stale_section 返回 stale 前缀 + formatter(df)。

        本测试 mock TushareClient.is_api_covered_by_tier 返回 False，模拟 pledge_detail
        不在当前档位覆盖内（降级场景），验证 stale 标注 + 历史数据仍注入。
        """
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "ann_date": [datetime.date(2024, 6, 28)],
                    "holder_name": ["张三"],
                    "pledge_amount": [1000000.0],
                    "start_date": [datetime.date(2024, 5, 1)],
                    "end_date": [datetime.date(2024, 6, 30)],
                    "is_release": [None],
                    "release_date": [None],
                    "pledgor": [None],
                    "holding_amount": [5000000.0],
                    "pledged_amount": [1000000.0],
                    "p_total_ratio": [35.2],
                    "h_total_ratio": [20.0],
                    "is_buyback": [None],
                }
            )
        )
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        labels_out: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            # pledge_detail API 不在 points_120 覆盖内 → stale 标注
            client.is_api_covered_by_tier.return_value = False
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, labels_out=labels_out)
        assert result_valid is True
        # stale 标注前缀（date_column=ann_date，review 730-M2：主时间维度为公告日）
        assert "【数据停止更新，最后更新：2024-06-28】" in result_text
        # 仍注入历史数据
        assert "质押明细" in result_text
        assert "1000000.00" in result_text
        # 标签仍加入 labels_out（stale 数据仍注入，标签照常收集，由 filter_available_labels 过滤）
        assert "ai_label_pledge_detail" in labels_out

    @pytest.mark.asyncio
    async def test_build_auxiliary_data_text_includes_share_float(self):
        """Phase 3D：当 cache.get_share_float_upcoming 返回有效数据时，_build_auxiliary_data_text
        应注入限售解禁段落，并将 ai_label_share_float 加入 labels_out。

        share_float 段落经 _build_stale_section 标注：档位覆盖内（points_5000）时无
        stale 前缀，仅注入 _format_share_float_section 输出。本测试 mock TushareClient
        确保档位覆盖为 True，避免依赖默认 config 档位，保证测试稳定性。
        """
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "ann_date": [datetime.date(2024, 6, 1)],
                    "float_date": [datetime.date(2024, 8, 15)],
                    "float_share": [1000.0],
                    "float_ratio": [5.2],
                    "share_type": ["定向增发"],
                }
            )
        )
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        labels_out: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            # share_float API 在 points_5000 覆盖内 → 无 stale 标注
            client.is_api_covered_by_tier.return_value = True
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, labels_out=labels_out)
        assert result_valid is True
        assert "限售解禁" in result_text
        assert "2024-08-15" in result_text
        assert "1000.00" in result_text
        assert "5.2%" in result_text
        assert "ai_label_share_float" in labels_out

    @pytest.mark.asyncio
    async def test_share_float_stale_annotation(self):
        """Phase 3D：share_float 段落在档位不覆盖（如 points_120 降级）时，
        _build_stale_section 返回 stale 前缀 + formatter(df)。

        本测试 mock TushareClient.is_api_covered_by_tier 返回 False，模拟 share_float
        不在当前档位覆盖内（降级场景），验证 stale 标注 + 历史数据仍注入。
        """
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "ann_date": [datetime.date(2024, 6, 1)],
                    "float_date": [datetime.date(2024, 8, 15)],
                    "float_share": [1000.0],
                    "float_ratio": [5.2],
                    "share_type": ["定向增发"],
                }
            )
        )
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(return_value=None)
        labels_out: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            # share_float API 不在 points_120 覆盖内 → stale 标注
            client.is_api_covered_by_tier.return_value = False
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, labels_out=labels_out)
        assert result_valid is True
        # stale 标注前缀（ann_date 为 2024-06-01）
        assert "【数据停止更新，最后更新：2024-06-01】" in result_text
        # 仍注入历史数据
        assert "限售解禁" in result_text
        assert "1000.00" in result_text
        # 标签仍加入 labels_out（stale 数据仍注入，标签照常收集，由 filter_available_labels 过滤）
        assert "ai_label_share_float" in labels_out

    @pytest.mark.asyncio
    async def test_build_auxiliary_data_text_includes_holder_trade(self):
        """Phase 3E：当 cache.get_stk_holdertrade 返回有效数据时，_build_auxiliary_data_text
        应注入股东增减持段落，并将 ai_label_holder_trade 加入 labels_out。

        stk_holdertrade 段落经 _build_stale_section 标注：档位覆盖内（points_2000）时
        无 stale 前缀。本测试 mock TushareClient 确保档位覆盖为 True，避免依赖默认
        config 档位，保证测试稳定性。
        """
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "ann_date": [datetime.date(2024, 6, 1)],
                    "holder_name": ["张三"],
                    "in_de": ["IN"],
                    "change_vol": [10000.0],
                    "change_ratio": [0.5],
                }
            )
        )
        cache.get_express = AsyncMock(return_value=None)
        labels_out: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            # stk_holdertrade API 在 points_2000 覆盖内 → 无 stale 标注
            client.is_api_covered_by_tier.return_value = True
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, labels_out=labels_out)
        assert result_valid is True
        assert "股东增减持" in result_text
        assert "2024-06-01" in result_text
        assert "张三" in result_text
        assert "增持" in result_text
        assert "10000.00" in result_text
        assert "0.50%" in result_text
        assert "ai_label_holder_trade" in labels_out

    @pytest.mark.asyncio
    async def test_holder_trade_stale_annotation(self):
        """Phase 3E：stk_holdertrade 段落在档位不覆盖（如 points_120 降级）时，
        _build_stale_section 返回 stale 前缀 + formatter(df)。

        本测试 mock TushareClient.is_api_covered_by_tier 返回 False，模拟
        stk_holdertrade 不在当前档位覆盖内（降级场景），验证 stale 标注 + 历史数据
        仍注入。
        """
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "ann_date": [datetime.date(2024, 6, 1)],
                    "holder_name": ["张三"],
                    "in_de": ["IN"],
                    "change_vol": [10000.0],
                    "change_ratio": [0.5],
                }
            )
        )
        cache.get_express = AsyncMock(return_value=None)
        labels_out: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            # stk_holdertrade API 不在 points_120 覆盖内 → stale 标注
            client.is_api_covered_by_tier.return_value = False
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, labels_out=labels_out)
        assert result_valid is True
        # stale 标注前缀（ann_date 为 2024-06-01）
        assert "【数据停止更新，最后更新：2024-06-01】" in result_text
        # 仍注入历史数据
        assert "股东增减持" in result_text
        assert "10000.00" in result_text
        # 标签仍加入 labels_out（stale 数据仍注入，标签照常收集，由 filter_available_labels 过滤）
        assert "ai_label_holder_trade" in labels_out

    @pytest.mark.asyncio
    async def test_build_auxiliary_data_text_includes_express(self):
        """Phase 3G §4.3.4：当 cache.get_express 返回有效数据时，_build_auxiliary_data_text
        应注入业绩快报段落，并将 ai_label_express 加入 labels_out。

        express 段落经 _build_stale_section 标注：档位覆盖内（points_2000）时
        无 stale 前缀。本测试 mock TushareClient 确保档位覆盖为 True，避免依赖默认
        config 档位，保证测试稳定性。
        """
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        # Phase 3G §4.3.4：express 数据（营收 50 亿 +25% YoY，净利 8 亿 +40% YoY，扣非 7.5 亿 +35% YoY）
        cache.get_express = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": [datetime.date(2024, 9, 30)],
                    "ann_date": [datetime.date(2024, 10, 15)],
                    "type": ["业绩快报"],
                    "revenue": [5.0e9],
                    "n_income": [8.0e8],
                    "total_profit": [9.5e8],
                    "yoy_sales": [25.0],
                    "yoy_profit": [40.0],
                    "yoy_dedu_np": [35.0],
                    "deduct_profit": [7.5e8],
                }
            )
        )
        labels_out: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            # express API 在 points_2000 覆盖内 → 无 stale 标注
            client.is_api_covered_by_tier.return_value = True
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, labels_out=labels_out)
        assert result_valid is True
        assert "业绩快报" in result_text
        # quarter 字符串从 end_date 推断：2024-09-30 → "2024Q3"
        assert "2024Q3" in result_text
        # 公告日格式化为 YYYY-MM-DD
        assert "2024-10-15" in result_text
        # 营收/净利/扣非由元转换为亿元（÷1e8），保留 2 位小数
        assert "50.00" in result_text  # revenue
        assert "8.00" in result_text  # n_income
        assert "7.50" in result_text  # deduct_profit
        # YoY 同比（带 + 号）
        assert "+25.0%" in result_text  # yoy_sales
        assert "+40.0%" in result_text  # yoy_profit
        assert "+35.0%" in result_text  # yoy_dedu_np
        assert "ai_label_express" in labels_out

    @pytest.mark.asyncio
    async def test_express_stale_annotation(self):
        """Phase 3G §4.3.4：express 段落在档位不覆盖（如 points_120 降级）时，
        _build_stale_section 返回 stale 前缀 + formatter(df)。

        本测试 mock TushareClient.is_api_covered_by_tier 返回 False，模拟
        express 不在当前档位覆盖内（降级场景），验证 stale 标注 + 历史数据仍注入。
        """
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=None)
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        cache.get_dividend = AsyncMock(return_value=None)
        cache.get_pledge_stat = AsyncMock(return_value=None)
        cache.get_top10_holders = AsyncMock(return_value=None)
        cache.get_stk_holdernumber = AsyncMock(return_value=None)
        cache.get_fina_forecast = AsyncMock(return_value=None)
        cache.get_pledge_detail = AsyncMock(return_value=None)
        cache.get_share_float_upcoming = AsyncMock(return_value=None)
        cache.get_stk_holdertrade = AsyncMock(return_value=None)
        cache.get_express = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": [datetime.date(2024, 9, 30)],
                    "ann_date": [datetime.date(2024, 10, 15)],
                    "revenue": [5.0e9],
                    "n_income": [8.0e8],
                }
            )
        )
        labels_out: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            # express API 不在 points_120 覆盖内 → stale 标注
            client.is_api_covered_by_tier.return_value = False
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, labels_out=labels_out)
        assert result_valid is True
        # stale 标注前缀（ann_date 为 2024-10-15）
        assert "【数据停止更新，最后更新：2024-10-15】" in result_text
        # 仍注入历史数据
        assert "业绩快报" in result_text
        assert "50.00" in result_text
        # 标签仍加入 labels_out（stale 数据仍注入，标签照常收集，由 filter_available_labels 过滤）
        assert "ai_label_express" in labels_out


class TestBuildMacroContext:
    @pytest.mark.asyncio
    async def test_no_data(self):
        cache = MagicMock()
        cache.get_macro_economy = AsyncMock(return_value=None)
        cache.get_shibor_latest = AsyncMock(return_value=None)
        result = await _build_macro_context(cache)
        assert result == ""

    @pytest.mark.asyncio
    async def test_with_macro_data(self):
        cache = MagicMock()
        cache.get_macro_economy = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "m2_yoy": [8.5],
                    "cpi": [0.2],
                    "ppi": [-1.5],
                }
            )
        )
        cache.get_shibor_latest = AsyncMock(return_value=None)
        result = await _build_macro_context(cache)
        assert "M2" in result
        assert "CPI" in result

    @pytest.mark.asyncio
    async def test_with_shibor(self):
        cache = MagicMock()
        cache.get_macro_economy = AsyncMock(return_value=None)
        cache.get_shibor_latest = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "on_rate": [1.5],
                    "week_1": [1.8],
                    "month_3": [2.1],
                }
            )
        )
        result = await _build_macro_context(cache)
        assert "Shibor" in result

    @pytest.mark.asyncio
    async def test_exception(self):
        cache = MagicMock()
        cache.get_macro_economy = AsyncMock(side_effect=Exception("DB error"))
        result = await _build_macro_context(cache)
        assert result == ""

    @pytest.mark.asyncio
    async def test_empty_data(self):
        cache = MagicMock()
        cache.get_macro_economy = AsyncMock(return_value=pd.DataFrame())
        cache.get_shibor_latest = AsyncMock(return_value=pd.DataFrame())
        result = await _build_macro_context(cache)
        assert result == ""

    @pytest.mark.asyncio
    async def test_with_both_macro_and_shibor(self):
        cache = MagicMock()
        cache.get_macro_economy = AsyncMock(return_value=pd.DataFrame({"m2_yoy": [8.5], "cpi": [0.2], "ppi": [-2.5]}))
        cache.get_shibor_latest = AsyncMock(
            return_value=pd.DataFrame({"on_rate": [2.0], "week_1": [2.5], "month_3": [3.0]})
        )
        result = await _build_macro_context(cache)
        assert result is not None
        assert "宏观经济环境" in result
        assert "Shibor" in result

    @pytest.mark.asyncio
    async def test_build_macro_context_includes_gdp(self):
        """Phase 2D §3.2.6：_build_macro_context 应注入 GDP 段落（含 quarter 字符串和三大产业）。"""
        cache = MagicMock()
        # GDP 行：period 为季度末日 2024-12-31，含 GDP 字段
        cache.get_macro_economy = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "period": [datetime.date(2024, 12, 31)],
                    "gdp_yoy": [5.2],
                    "pi_yoy": [3.1],
                    "si_yoy": [5.0],
                    "ti_yoy": [5.8],
                }
            )
        )
        cache.get_shibor_latest = AsyncMock(return_value=None)
        result = await _build_macro_context(cache)

        # GDP 段落应被注入
        assert "GDP" in result
        # quarter 字符串应从 period 推断：2024-12-31 → "2024Q4"
        assert "2024Q4" in result
        # 三大产业同比应被注入
        assert "5.20" in result  # gdp_yoy
        assert "3.10" in result  # pi_yoy
        assert "5.00" in result  # si_yoy
        assert "5.80" in result  # ti_yoy

    @pytest.mark.asyncio
    async def test_build_macro_context_gdp_skipped_when_no_gdp_fields(self):
        """Phase 2D：当 macro 行无 GDP 字段（仅 m2 月度行）时，不注入 GDP 段落。"""
        cache = MagicMock()
        # 仅 m2 月度行，无 GDP 字段
        cache.get_macro_economy = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "period": [datetime.date(2024, 12, 1)],
                    "m2_yoy": [8.5],
                    "cpi": [0.2],
                    "ppi": [-1.5],
                }
            )
        )
        cache.get_shibor_latest = AsyncMock(return_value=None)
        result = await _build_macro_context(cache)

        # m2 段落应被注入
        assert "M2" in result or "m2" in result.lower() or "8.50" in result
        # GDP 段落不应被注入（无 gdp_yoy 字段）
        assert "GDP" not in result

    @pytest.mark.asyncio
    async def test_build_macro_context_with_m2_and_gdp_rows(self):
        """Phase 2D §3.2.6 修复：m2 行与 GDP 行共存时不应产生 "nan%" 污染。

        DAO 返回最多 2 行（月度行 + GDP 行），二者 period 不同（月度 YYYY-MM-01 vs
        季度末日）。_build_macro_context 需分别定位 m2 行和 GDP 行，避免从 GDP 行
        读取 m2_yoy（NaN）导致 "nan%" 输出。
        """
        cache = MagicMock()
        # 模拟生产场景：2 行数据，月度行含 m2_yoy，GDP 行含 gdp_yoy
        cache.get_macro_economy = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "period": [
                        datetime.date(2024, 12, 31),  # GDP 行（季度末日）
                        datetime.date(2024, 12, 1),  # m2 行（月初）
                    ],
                    "publish_date": [
                        datetime.date(2025, 1, 20),  # GDP 发布更晚
                        datetime.date(2025, 1, 16),  # m2 发布
                    ],
                    "m2_yoy": [None, 8.5],  # GDP 行 m2_yoy 为 NULL
                    "cpi": [None, 0.2],
                    "ppi": [None, -1.5],
                    "gdp_yoy": [5.2, None],  # m2 行 gdp_yoy 为 NULL
                    "pi_yoy": [3.1, None],
                    "si_yoy": [5.0, None],
                    "ti_yoy": [5.8, None],
                }
            )
        )
        cache.get_shibor_latest = AsyncMock(return_value=None)
        result = await _build_macro_context(cache)

        # m2 段落应正确注入（从 m2 行读取，非 GDP 行的 NaN）
        assert "8.50" in result  # m2_yoy
        assert "0.20" in result  # cpi
        assert "-1.50" in result  # ppi
        # 关键断言：不应出现 "nan%" 污染
        assert "nan%" not in result
        # GDP 段落应正确注入（从 GDP 行读取）
        assert "5.20" in result  # gdp_yoy
        assert "3.10" in result  # pi_yoy
        assert "5.00" in result  # si_yoy
        assert "5.80" in result  # ti_yoy
        assert "2024Q4" in result  # quarter 推断

    @pytest.mark.asyncio
    async def test_build_macro_context_includes_lpr(self):
        """Phase 3G §4.3.4：_build_macro_context 应注入 LPR 段落（lpr_1y/lpr_5y）。

        LPR 与 shibor 同表 shibor_daily，独立 stale 标注（shibor_lpr 代理 API）。
        shibor_lpr 在 points_120 覆盖内，正常注入（无 stale 标注）。
        """
        cache = MagicMock()
        cache.get_macro_economy = AsyncMock(return_value=None)
        # shibor_latest 同时含 shibor 列 + LPR 列
        cache.get_shibor_latest = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "record_date": [datetime.date(2024, 6, 14)],
                    "on_rate": [1.8],
                    "week_1": [1.9],
                    "month_3": [2.0],
                    "lpr_1y": [3.45],
                    "lpr_5y": [3.95],
                }
            )
        )
        result = await _build_macro_context(cache)

        # shibor 段落应被注入
        assert "Shibor" in result
        # LPR 段落应被注入（独立 stale 标注，但 shibor_lpr 在 points_120 覆盖内 → 无前缀）
        assert "LPR" in result
        assert "3.45" in result  # lpr_1y
        assert "3.95" in result  # lpr_5y


class TestPrefetchStrategySpecific:
    @pytest.mark.asyncio
    async def test_no_data_processor(self):
        s = ConcreteStrategy()
        pf = PreFetchedContext()
        result = await s._prefetch_strategy_specific(pd.DataFrame(), {}, pf)
        assert isinstance(result, PreFetchedContext)


class TestMacroContextSimplifiedCheck:
    def test_macro_context_default_is_empty_string(self):
        pf = PreFetchedContext()
        assert pf.macro_context == ""
        assert not pf.macro_context

    def test_macro_context_with_value_is_truthy(self):
        pf = PreFetchedContext(macro_context="GDP growth 5.2%")
        assert pf.macro_context
        assert pf.macro_context == "GDP growth 5.2%"

    def test_no_hasattr_needed_in_source(self):
        from strategies.ai_mixin import AIStrategyMixin

        assert hasattr(AIStrategyMixin, "run_ai_analysis")
        pf = MagicMock()
        pf.macro_context = "test context"
        assert pf.macro_context is not None


def make_mock_dp():
    dp = MagicMock()
    dates = pd.date_range("2025-01-01", periods=30, freq="B")
    dp.get_stock_history = AsyncMock(
        return_value=pd.DataFrame(
            {
                "trade_date": dates,
                "close": [10.0] * 30,
                "high": [10.5] * 30,
                "low": [9.5] * 30,
                "open": [10.0] * 30,
                "vol": [1000] * 30,
                "amount": [10000] * 30,
            }
        )
    )
    dp.cache = MagicMock()
    dp.cache.get_concepts = AsyncMock(return_value={})
    dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
    dp.cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
    dp.cache.quote_dao.get_block_trade = AsyncMock(return_value=pd.DataFrame())
    dp.cache.get_northbound_holding = AsyncMock(return_value=pd.DataFrame())
    dp.cache.get_northbound_flow = AsyncMock(return_value=pd.DataFrame())
    dp.cache.get_financial_summary = AsyncMock(return_value=None)
    dp.cache.get_stock_news = AsyncMock(return_value=[])
    return dp


class TestAIStrategyMixinTimeoutHandling:
    @pytest.mark.asyncio
    async def test_httpx_timeout_exception_reraises(self):
        import httpx

        s = ConcreteStrategy()
        row = pd.Series({"ts_code": "000001.SZ", "name": "test"})
        prefetched = PreFetchedContext()
        mock_dp = make_mock_dp()
        with patch("strategies.ai_mixin.AIService") as mock_ai_cls:
            mock_ai = mock_ai_cls.return_value
            mock_ai.is_cloud_available.return_value = True
            mock_ai.analyze_stock = AsyncMock(side_effect=httpx.ReadTimeout("read timeout"))
            with pytest.raises(httpx.ReadTimeout):
                await s._mixin_analyze_single(row, mock_dp, mock_ai, prefetched)


class TestBuildMacroContextLookaheadGuard:
    @pytest.mark.asyncio
    async def test_build_macro_context_passes_as_of_date(self):
        cache = MagicMock()
        cache.get_macro_economy = AsyncMock(return_value=pd.DataFrame())
        cache.get_shibor_latest = AsyncMock(return_value=pd.DataFrame())
        as_of = datetime.date(2024, 6, 1)
        await _build_macro_context(cache, as_of_date=as_of)
        cache.get_macro_economy.assert_called_once_with(as_of_date=as_of)
        cache.get_shibor_latest.assert_called_once_with(as_of_date=as_of)

    @pytest.mark.asyncio
    async def test_build_macro_context_no_as_of_date_passes_none(self):
        cache = MagicMock()
        cache.get_macro_economy = AsyncMock(return_value=pd.DataFrame())
        cache.get_shibor_latest = AsyncMock(return_value=pd.DataFrame())
        await _build_macro_context(cache)
        cache.get_macro_economy.assert_called_once_with(as_of_date=None)
        cache.get_shibor_latest.assert_called_once_with(as_of_date=None)

    @pytest.mark.asyncio
    async def test_build_macro_context_no_future_data(self):
        cache = MagicMock()
        cutoff = datetime.date(2024, 6, 1)
        macro_df = pd.DataFrame(
            {
                "m2_yoy": [8.5],
                "cpi": [0.2],
                "ppi": [-1.5],
            }
        )
        cache.get_macro_economy = AsyncMock(return_value=macro_df)
        cache.get_shibor_latest = AsyncMock(return_value=None)
        result = await _build_macro_context(cache, as_of_date=cutoff)
        assert "M2" in result
        cache.get_macro_economy.assert_called_once_with(as_of_date=cutoff)

    @pytest.mark.asyncio
    async def test_asyncio_timeout_error_reraises(self):
        s = ConcreteStrategy()
        row = pd.Series({"ts_code": "000001.SZ", "name": "test"})
        prefetched = PreFetchedContext()
        mock_dp = make_mock_dp()
        with patch("strategies.ai_mixin.AIService") as mock_ai_cls:
            mock_ai = mock_ai_cls.return_value
            mock_ai.is_cloud_available.return_value = True
            mock_ai.analyze_stock = AsyncMock(side_effect=TimeoutError())
            with pytest.raises(asyncio.TimeoutError):
                await s._mixin_analyze_single(row, mock_dp, mock_ai, prefetched)

    @pytest.mark.asyncio
    async def test_builtin_timeout_error_reraises(self):
        s = ConcreteStrategy()
        row = pd.Series({"ts_code": "000001.SZ", "name": "test"})
        prefetched = PreFetchedContext()
        mock_dp = make_mock_dp()
        with patch("strategies.ai_mixin.AIService") as mock_ai_cls:
            mock_ai = mock_ai_cls.return_value
            mock_ai.is_cloud_available.return_value = True
            mock_ai.analyze_stock = AsyncMock(side_effect=TimeoutError("timeout"))
            with pytest.raises(TimeoutError):
                await s._mixin_analyze_single(row, mock_dp, mock_ai, prefetched)


class TestSafeFloat:
    def test_valid_number(self):
        assert safe_float(10.5) == 10.5
        assert safe_float(10) == 10.0

    def test_none_value(self):
        assert safe_float(None) == 0.0

    def test_nan_value(self):
        assert safe_float(float("nan")) == 0.0

    def test_string_value(self):
        assert safe_float("10.5") == 10.5
        assert safe_float("invalid") == 0.0

    def test_custom_default(self):
        assert safe_float(None, default=-1.0) == -1.0


class TestRunAiAnalysisConcurrency:
    def _make_strategy(self):
        return ConcreteStrategy()

    def _make_context(self):
        dp = MagicMock()
        dp.is_cancelled = MagicMock(return_value=False)
        dp.cache = MagicMock()
        dp.cache.get_concepts = AsyncMock(return_value={})
        dp.cache.quote_dao.get_daily_quotes = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_moneyflow = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_top_list = AsyncMock(return_value=pd.DataFrame())
        dp.cache.quote_dao.get_northbound = AsyncMock(return_value=pd.DataFrame())
        dp.cache.prefetch_auxiliary_data = AsyncMock(return_value={})
        dp.get_latest_trade_date = AsyncMock(return_value="20240118")
        return {"data_processor": dp}

    async def _make_candidates(self, n):
        return pd.DataFrame([{"ts_code": f"{i:06d}.SZ", "name": f"S{i}"} for i in range(n)])

    @pytest.mark.asyncio
    async def test_concurrency_bounded_by_screening_sem(self):
        import asyncio

        s = self._make_strategy()
        candidates = await self._make_candidates(12)
        context = self._make_context()

        active = 0
        peak = 0
        lock = asyncio.Lock()

        async def fake_single(*args, **kwargs):
            nonlocal active, peak
            async with lock:
                active += 1
                peak = max(peak, active)
            await asyncio.sleep(0.02)
            async with lock:
                active -= 1
            return {"score": 70, "summary": "ok"}

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis",
                return_value=3,
            ),
            patch(
                "strategies.ai_mixin.ConfigHandler.get_ai_max_candidates",
                return_value=100,
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai.return_value = mock_ai_instance

            with patch.object(s, "_mixin_analyze_single", fake_single):
                await s.run_ai_analysis(candidates, context)
            assert peak <= 3, f"Peak concurrency {peak} should be <= 3"

    @pytest.mark.asyncio
    async def test_partial_failure_does_not_abort(self):
        s = self._make_strategy()
        candidates = await self._make_candidates(5)
        context = self._make_context()

        calls = {"n": 0}

        async def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("boom")
            return {"score": 60, "summary": "ok"}

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis",
                return_value=2,
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai.return_value = mock_ai_instance

            with patch.object(s, "_mixin_analyze_single", flaky):
                result = await s.run_ai_analysis(candidates, context)
            # D3-6/D3-7: 部分失败不中断整体，但失败行保留并显式打标 ai_status="failed"，
            # 使"分析失败"与"被否决/未入选"可区分，不再静默消失。
            assert len(result) == 5
            assert result["ai_status"].tolist().count("failed") == 1

    @pytest.mark.asyncio
    async def test_result_sorted_analyzed_rejected_failed(self):
        """D3-6: 混合状态结果排序为 analyzed(score 降序) → rejected → failed，
        而非 ai_status 字符串字典序（f<r），防止 failed 错误排在 rejected 前。"""
        s = self._make_strategy()
        candidates = await self._make_candidates(4)
        context = self._make_context()

        async def mixed(*args, **kwargs):
            row = args[0]
            name = row["name"]
            if name == "S0":
                return {"score": 10, "summary": "low"}
            if name == "S1":
                return {"score": 80, "summary": "high"}
            if name == "S2":
                return {"score": 0, "summary": "veto"}
            raise RuntimeError("boom")  # S3 → failed

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis",
                return_value=2,
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai.return_value = mock_ai_instance

            with patch.object(s, "_mixin_analyze_single", mixed):
                result = await s.run_ai_analysis(candidates, context)

        assert result["name"].tolist() == ["S1", "S0", "S2", "S3"]
        assert result["ai_status"].tolist() == ["analyzed", "analyzed", "rejected", "failed"]

    @pytest.mark.asyncio
    async def test_result_sorted_new_track_explicit_statuses(self):
        """D6-05: 新链显式枚举状态纳入排序键，按 unsupported → budget_blocked →
        policy_blocked → unavailable 置于 failed 之后、legacy_stopped 之前。"""
        s = self._make_strategy()
        candidates = await self._make_candidates(7)
        context = self._make_context()

        async def mixed(*args, **kwargs):
            name = args[0]["name"]
            if name == "S0":
                return {"score": 10, "summary": "ok"}  # analyzed
            if name == "S1":
                return {"ai_status": "budget_blocked", "score": None, "error": "budget blocked"}
            if name == "S2":
                return {"ai_status": "policy_blocked", "score": None, "error": "authorize denied"}
            if name == "S3":
                return {"ai_status": "unavailable", "score": None, "error": "no adapter"}
            if name == "S4":
                return {"ai_status": "unsupported", "score": None, "error": "local only"}
            if name == "S5":
                return {"score": 0, "summary": "veto"}  # rejected
            raise RuntimeError("boom")  # S6 → failed

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis",
                return_value=2,
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai.return_value = mock_ai_instance

            with patch.object(s, "_mixin_analyze_single", mixed):
                result = await s.run_ai_analysis(candidates, context)

        assert result["name"].tolist() == ["S0", "S5", "S6", "S4", "S1", "S2", "S3"]
        assert result["ai_status"].tolist() == [
            "analyzed",
            "rejected",
            "failed",
            "unsupported",
            "budget_blocked",
            "policy_blocked",
            "unavailable",
        ]

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        s = self._make_strategy()
        candidates = await self._make_candidates(3)
        context = self._make_context()

        async def cancel_one(*args, **kwargs):
            raise asyncio.CancelledError()

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis",
                return_value=2,
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai.return_value = mock_ai_instance

            with patch.object(s, "_mixin_analyze_single", cancel_one):
                with pytest.raises(asyncio.CancelledError):
                    await s.run_ai_analysis(candidates, context)


class TestBuilderLabelsOut:
    """验证 builder 方法的 labels_out 参数行为（Issue #41）。"""

    @pytest.mark.asyncio
    async def test_multi_period_financials_labels_out_with_data(self):
        df = pd.DataFrame(
            {
                "roe": [10.0, 12.0],
                "grossprofit_margin": [30.0, 28.0],
                "or_yoy": [15.0, 20.0],
                "netprofit_yoy": [25.0, 30.0],
                "n_cashflow_act": [5e8, 4e8],
                "n_income_attr_p": [3e8, 2.5e8],
                "total_assets": [1e10, 9e9],
                "goodwill": [5e8, 4e8],
                "money_cap": [2e9, 1.8e9],
                "accounts_receiv": [1e9, 9e8],
            }
        )
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        labels: list[str] = []
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache, labels_out=labels)
        assert result_valid  # 有效数据
        assert result_text  # 非空
        assert len(labels) == 8  # 8 个子项全部注册

    @pytest.mark.asyncio
    async def test_multi_period_financials_labels_out_empty_df(self):
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=pd.DataFrame())
        labels: list[str] = []
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache, labels_out=labels)
        assert result_valid is False
        assert labels == []

    @pytest.mark.asyncio
    async def test_multi_period_financials_labels_out_exception(self):
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(side_effect=RuntimeError("DB error"))
        labels: list[str] = []
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache, labels_out=labels)
        assert result_valid is False
        assert labels == []

    @pytest.mark.asyncio
    async def test_multi_period_financials_no_labels_out_backward_compat(self):
        """不传 labels_out 时行为不变。"""
        df = pd.DataFrame({"roe": [10.0, 12.0]})
        cache = MagicMock()
        cache.get_financial_reports_history = AsyncMock(return_value=df)
        result_text, result_valid = await _build_multi_period_financials("000001.SZ", cache)
        assert result_valid is True
        assert "ROE" in result_text

    @pytest.mark.asyncio
    async def test_auxiliary_data_labels_out_with_data(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "audit_result": ["标准无保留"]})
        )
        cache.get_fina_mainbz = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "bz_item": ["白酒"], "bz_sales": [1e9]})
        )
        cache.get_dividend = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20231231"],
                    "div_proc": ["实施"],
                }
            )
        )
        cache.get_pledge_stat = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "pledge_ratio": [15.0]}))
        cache.get_top10_holders = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "end_date": ["20231231"],
                    "holder_name": ["某公司"],
                    "hold_ratio": [30.0],
                }
            )
        )
        cache.get_stk_holdernumber = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ"],
                    "ann_date": ["20240101"],
                    "holder_num": [100000],
                    "holder_num_ratio": [-3.5],
                }
            )
        )
        cache.get_fina_forecast = AsyncMock(return_value=pd.DataFrame())
        cache.get_pledge_detail = AsyncMock(return_value=pd.DataFrame())
        cache.get_share_float_upcoming = AsyncMock(return_value=pd.DataFrame())
        cache.get_stk_holdertrade = AsyncMock(return_value=pd.DataFrame())
        cache.get_express = AsyncMock(return_value=pd.DataFrame())
        labels: list[str] = []
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, labels_out=labels)
        assert result_valid  # 有效数据
        assert result_text  # 非空
        assert len(labels) == 6  # 6 个子项全部注册

    @pytest.mark.asyncio
    async def test_auxiliary_data_labels_out_no_data(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(return_value=pd.DataFrame())
        cache.get_fina_mainbz = AsyncMock(return_value=pd.DataFrame())
        cache.get_dividend = AsyncMock(return_value=pd.DataFrame())
        cache.get_pledge_stat = AsyncMock(return_value=pd.DataFrame())
        cache.get_top10_holders = AsyncMock(return_value=pd.DataFrame())
        cache.get_stk_holdernumber = AsyncMock(return_value=pd.DataFrame())
        cache.get_fina_forecast = AsyncMock(return_value=pd.DataFrame())
        cache.get_pledge_detail = AsyncMock(return_value=pd.DataFrame())
        cache.get_share_float_upcoming = AsyncMock(return_value=pd.DataFrame())
        cache.get_stk_holdertrade = AsyncMock(return_value=pd.DataFrame())
        cache.get_express = AsyncMock(return_value=pd.DataFrame())
        labels: list[str] = []
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, labels_out=labels)
        assert result_valid is False
        assert labels == []
        assert result_text == ""

    @pytest.mark.asyncio
    async def test_auxiliary_data_labels_out_exception(self):
        cache = MagicMock()
        cache.get_fina_audit = AsyncMock(side_effect=RuntimeError("DB error"))
        labels: list[str] = []
        result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache, labels_out=labels)
        assert result_valid is False
        assert labels == []
        assert result_text == ""

    def test_capital_flow_labels_out_with_data(self):
        mf_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "buy_lg_amount": [1000],
                "sell_lg_amount": [500],
                "buy_elg_amount": [200],
                "sell_elg_amount": [100],
                "net_mf_amount": [600],
            }
        )
        tl_df = pd.DataFrame({"ts_code": ["000001.SZ"], "reason": ["涨停"], "net_amount": [5000]})
        nb_df = pd.DataFrame({"ts_code": ["000001.SZ"], "vol": [100000], "ratio": [2.5]})
        labels: list[str] = []
        _build_capital_flow_text(
            "000001.SZ",
            {"moneyflow_df": mf_df, "top_list_df": tl_df, "northbound_df": nb_df},
            labels_out=labels,
        )
        assert len(labels) == 3  # 主力/龙虎榜/北向

    def test_capital_flow_labels_out_no_data(self):
        labels: list[str] = []
        _build_capital_flow_text("000001.SZ", {}, labels_out=labels)
        assert labels == []

    def test_capital_flow_labels_out_no_record(self):
        mf_df = pd.DataFrame(
            {
                "ts_code": ["999999.SZ"],
                "buy_lg_amount": [0],
                "sell_lg_amount": [0],
                "buy_elg_amount": [0],
                "sell_elg_amount": [0],
                "net_mf_amount": [0],
            }
        )
        labels: list[str] = []
        _build_capital_flow_text("000001.SZ", {"moneyflow_df": mf_df}, labels_out=labels)
        assert labels == []

    def test_capital_flow_labels_out_exception(self):
        labels: list[str] = ["ai_label_main_flow"]
        with patch("strategies.ai_context.capital_flow.safe_float", side_effect=RuntimeError("unexpected")):
            _build_capital_flow_text(
                "000001.SZ",
                {"moneyflow_df": pd.DataFrame({"ts_code": ["000001.SZ"], "buy_lg_amount": [100]})},
                labels_out=labels,
            )
        assert labels == []

    def test_history_text_labels_out_with_data(self):
        dates = pd.date_range("2024-01-01", periods=35, freq="B")
        df = pd.DataFrame(
            {
                "trade_date": dates.strftime("%Y%m%d"),
                "close": [10.0 + i * 0.1 for i in range(35)],
                "high": [11.0 + i * 0.1 for i in range(35)],
                "low": [9.0 + i * 0.1 for i in range(35)],
                "open": [10.0 + i * 0.1 for i in range(35)],
                "vol": [1e6] * 35,
                "amount": [1e7] * 35,
            }
        )
        labels: list[str] = []
        _build_history_text(df, ts_code="000001.SZ", labels_out=labels)
        assert "ai_label_kline" in labels

    def test_history_text_labels_out_empty(self):
        labels: list[str] = []
        _build_history_text(pd.DataFrame(), ts_code="000001.SZ", labels_out=labels)
        assert labels == []

    def test_history_text_labels_out_none(self):
        labels: list[str] = []
        _build_history_text(None, ts_code="000001.SZ", labels_out=labels)
        assert labels == []

    def test_financials_text_labels_out_with_data(self):
        """正常数据：labels_out 应包含 ai_label_valuation。"""
        labels: list[str] = []
        result = _build_financials_text(
            {"pe_ttm": 10, "pb": 1, "roe": 5, "total_mv": 1e6},
            labels_out=labels,
        )
        assert "ai_label_valuation" in labels
        assert result  # 非空

    def test_financials_text_labels_out_empty_row(self):
        """空 dict：fmt_val(None) 返回 N/A，parts 非空，仍注册 ai_label_valuation。"""
        labels: list[str] = []
        result = _build_financials_text({}, labels_out=labels)
        assert "ai_label_valuation" in labels
        assert result

    def test_financials_text_labels_out_no_labels_out_backward_compat(self):
        """不传 labels_out：返回值不变，向后兼容。"""
        result = _build_financials_text({"pe_ttm": 10, "pb": 1})
        assert result  # 非空，无异常

    def test_financials_text_labels_out_exception_clears(self):
        """异常路径：labels_out 应被清空，返回哨兵。"""
        labels: list[str] = ["ai_label_valuation"]  # 模拟部分注册后被异常清空
        with patch("strategies.ai_context.financials.fmt_val", side_effect=RuntimeError("unexpected")):
            result = _build_financials_text({"pe_ttm": 10}, labels_out=labels)
        assert result == I18n.get("ai_financial_insufficient")
        assert labels == []


class TestAuxiliaryDataLocaleIndependentSentinel:
    """Verify sentinel detection works regardless of current locale (AI-C1).

    With the structured (text, is_valid) return, the `is_valid` flag is the
    locale-independent sentinel. These tests verify that `is_valid` does not
    depend on the runtime locale.
    """

    @pytest.mark.asyncio
    async def test_sentinel_detected_in_zh_cn(self):
        original_locale = I18n.current_locale()
        try:
            I18n.set_locale("zh_CN")
            cache = MagicMock()
            cache.get_fina_audit = AsyncMock(return_value=None)
            cache.get_fina_mainbz = AsyncMock(return_value=None)
            cache.get_dividend = AsyncMock(return_value=None)
            cache.get_pledge_stat = AsyncMock(return_value=None)
            cache.get_top10_holders = AsyncMock(return_value=None)
            cache.get_stk_holdernumber = AsyncMock(return_value=None)
            cache.get_fina_forecast = AsyncMock(return_value=None)
            cache.get_pledge_detail = AsyncMock(return_value=None)
            cache.get_share_float_upcoming = AsyncMock(return_value=None)
            cache.get_stk_holdertrade = AsyncMock(return_value=None)
            cache.get_express = AsyncMock(return_value=None)
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
            assert result_valid is False
            assert result_text == ""
        finally:
            I18n.set_locale(original_locale)

    @pytest.mark.asyncio
    async def test_sentinel_detected_in_en_us(self):
        original_locale = I18n.current_locale()
        try:
            I18n.set_locale("en_US")
            cache = MagicMock()
            cache.get_fina_audit = AsyncMock(return_value=None)
            cache.get_fina_mainbz = AsyncMock(return_value=None)
            cache.get_dividend = AsyncMock(return_value=None)
            cache.get_pledge_stat = AsyncMock(return_value=None)
            cache.get_top10_holders = AsyncMock(return_value=None)
            cache.get_stk_holdernumber = AsyncMock(return_value=None)
            cache.get_fina_forecast = AsyncMock(return_value=None)
            cache.get_pledge_detail = AsyncMock(return_value=None)
            cache.get_share_float_upcoming = AsyncMock(return_value=None)
            cache.get_stk_holdertrade = AsyncMock(return_value=None)
            cache.get_express = AsyncMock(return_value=None)
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
            assert result_valid is False
            assert result_text == ""
        finally:
            I18n.set_locale(original_locale)

    @pytest.mark.asyncio
    async def test_valid_data_detected_in_zh_cn(self):
        original_locale = I18n.current_locale()
        try:
            I18n.set_locale("zh_CN")
            cache = MagicMock()
            cache.get_fina_audit = AsyncMock(return_value=pd.DataFrame({"audit_result": ["标准无保留意见"]}))
            cache.get_fina_mainbz = AsyncMock(return_value=None)
            cache.get_dividend = AsyncMock(return_value=None)
            cache.get_pledge_stat = AsyncMock(return_value=None)
            cache.get_top10_holders = AsyncMock(return_value=None)
            cache.get_stk_holdernumber = AsyncMock(return_value=None)
            cache.get_fina_forecast = AsyncMock(return_value=None)
            cache.get_pledge_detail = AsyncMock(return_value=None)
            cache.get_share_float_upcoming = AsyncMock(return_value=None)
            cache.get_stk_holdertrade = AsyncMock(return_value=None)
            cache.get_express = AsyncMock(return_value=None)
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
            assert result_valid is True
            assert result_text  # 非空
            assert "审计意见" in result_text
        finally:
            I18n.set_locale(original_locale)

    @pytest.mark.asyncio
    async def test_valid_data_detected_in_en_us(self):
        original_locale = I18n.current_locale()
        try:
            I18n.set_locale("en_US")
            cache = MagicMock()
            cache.get_fina_audit = AsyncMock(return_value=pd.DataFrame({"audit_result": ["Unqualified opinion"]}))
            cache.get_fina_mainbz = AsyncMock(return_value=None)
            cache.get_dividend = AsyncMock(return_value=None)
            cache.get_pledge_stat = AsyncMock(return_value=None)
            cache.get_top10_holders = AsyncMock(return_value=None)
            cache.get_stk_holdernumber = AsyncMock(return_value=None)
            cache.get_fina_forecast = AsyncMock(return_value=None)
            cache.get_pledge_detail = AsyncMock(return_value=None)
            cache.get_share_float_upcoming = AsyncMock(return_value=None)
            cache.get_stk_holdertrade = AsyncMock(return_value=None)
            cache.get_express = AsyncMock(return_value=None)
            result_text, result_valid = await _build_auxiliary_data_text("000001.SZ", cache)
            assert result_valid is True
            assert result_text  # 非空
        finally:
            I18n.set_locale(original_locale)

    @pytest.mark.asyncio
    async def test_is_valid_invariant_under_locale_switch(self):
        """核心场景：在 builder 调用过程中切换 locale，is_valid 标记保持不变。

        这验证了 is_valid 是结构化标记，不依赖运行时 locale 的翻译文本。
        """
        original_locale = I18n.current_locale()
        try:
            # 先在 zh_CN 下构建一次（无数据）
            I18n.set_locale("zh_CN")
            cache = MagicMock()
            cache.get_fina_audit = AsyncMock(return_value=None)
            cache.get_fina_mainbz = AsyncMock(return_value=None)
            cache.get_dividend = AsyncMock(return_value=None)
            cache.get_pledge_stat = AsyncMock(return_value=None)
            cache.get_top10_holders = AsyncMock(return_value=None)
            cache.get_stk_holdernumber = AsyncMock(return_value=None)
            cache.get_fina_forecast = AsyncMock(return_value=None)
            cache.get_pledge_detail = AsyncMock(return_value=None)
            cache.get_share_float_upcoming = AsyncMock(return_value=None)
            cache.get_stk_holdertrade = AsyncMock(return_value=None)
            cache.get_express = AsyncMock(return_value=None)
            _, zh_valid = await _build_auxiliary_data_text("000001.SZ", cache)

            # 切换到 en_US 后再构建一次（同样无数据）
            I18n.set_locale("en_US")
            _, en_valid = await _build_auxiliary_data_text("000001.SZ", cache)

            # is_valid 标记在两种 locale 下一致（均为 False），不依赖翻译文本
            assert zh_valid == en_valid
            assert zh_valid is False
        finally:
            I18n.set_locale(original_locale)

    @pytest.mark.asyncio
    async def test_sentinel_text_differs_across_locales(self):
        """Confirm the old sentinel text itself changes with locale, proving the
        old string-comparison approach would break on locale switch."""
        zh_text = I18n.get("ai_no_auxiliary_data", locale="zh_CN")
        en_text = I18n.get("ai_no_auxiliary_data", locale="en_US")
        assert zh_text != en_text


class TestStructuredResultSentinel:
    """AI-C1: 验证结构化 (text, is_valid) 哨兵在各种无效场景下的行为。"""

    @pytest.mark.asyncio
    async def test_multi_period_invalid_not_injected_into_financials(self):
        """多周期财务数据无效（is_valid=False）时，不注入到 financials_text。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()

        # Mock _build_multi_period_financials 返回无效结果
        with patch(
            "strategies.ai_mixin._build_multi_period_financials",
            AsyncMock(return_value=("", False)),
        ):
            with patch("strategies.ai_mixin._build_auxiliary_data_text", AsyncMock(return_value=("", False))):
                ai_client = MagicMock()
                ai_client.analyze_stock = AsyncMock(return_value={"score": 50, "summary": "test", "decision": "Hold"})
                row = {"ts_code": "000001.SZ", "name": "测试", "close": 10.0}
                prefetched = PreFetchedContext()
                result = await s._mixin_analyze_single(row, dp, ai_client, prefetched)
                assert result is not None
                # 验证 analyze_stock 被调用，且 financials_text 不包含多周期/辅助数据章节
                call_kwargs = ai_client.analyze_stock.call_args.kwargs
                financials_text = call_kwargs.get("financials_text", "")
                # 无效数据不应注入 "多期财务趋势" 或 "辅助数据" 章节标题
                assert "多期财务趋势" not in financials_text
                assert "辅助数据" not in financials_text

    @pytest.mark.asyncio
    async def test_multi_period_valid_injected_into_financials(self):
        """多周期财务数据有效（is_valid=True）时，注入到 financials_text。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()

        with patch(
            "strategies.ai_mixin._build_multi_period_financials",
            AsyncMock(return_value=("ROE: 12.5%", True)),
        ):
            with patch("strategies.ai_mixin._build_auxiliary_data_text", AsyncMock(return_value=("", False))):
                ai_client = MagicMock()
                ai_client.analyze_stock = AsyncMock(return_value={"score": 50, "summary": "test", "decision": "Hold"})
                row = {"ts_code": "000001.SZ", "name": "测试", "close": 10.0}
                prefetched = PreFetchedContext()
                result = await s._mixin_analyze_single(row, dp, ai_client, prefetched)
                assert result is not None
                call_kwargs = ai_client.analyze_stock.call_args.kwargs
                financials_text = call_kwargs.get("financials_text", "")
                assert "ROE: 12.5%" in financials_text

    @pytest.mark.asyncio
    async def test_auxiliary_invalid_not_injected_into_financials(self):
        """辅助数据无效（is_valid=False）时，不注入到 financials_text。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()

        with patch(
            "strategies.ai_mixin._build_multi_period_financials",
            AsyncMock(return_value=("", False)),
        ):
            with patch("strategies.ai_mixin._build_auxiliary_data_text", AsyncMock(return_value=("", False))):
                ai_client = MagicMock()
                ai_client.analyze_stock = AsyncMock(return_value={"score": 50, "summary": "test", "decision": "Hold"})
                row = {"ts_code": "000001.SZ", "name": "测试", "close": 10.0}
                prefetched = PreFetchedContext()
                await s._mixin_analyze_single(row, dp, ai_client, prefetched)
                call_kwargs = ai_client.analyze_stock.call_args.kwargs
                financials_text = call_kwargs.get("financials_text", "")
                assert "辅助数据" not in financials_text

    @pytest.mark.asyncio
    async def test_auxiliary_valid_injected_into_financials(self):
        """辅助数据有效（is_valid=True）时，注入到 financials_text。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()

        with patch(
            "strategies.ai_mixin._build_multi_period_financials",
            AsyncMock(return_value=("", False)),
        ):
            with patch(
                "strategies.ai_mixin._build_auxiliary_data_text",
                AsyncMock(return_value=("- 审计意见: 标准无保留", True)),
            ):
                ai_client = MagicMock()
                ai_client.analyze_stock = AsyncMock(return_value={"score": 50, "summary": "test", "decision": "Hold"})
                row = {"ts_code": "000001.SZ", "name": "测试", "close": 10.0}
                prefetched = PreFetchedContext()
                await s._mixin_analyze_single(row, dp, ai_client, prefetched)
                call_kwargs = ai_client.analyze_stock.call_args.kwargs
                financials_text = call_kwargs.get("financials_text", "")
                assert "审计意见: 标准无保留" in financials_text

    @pytest.mark.asyncio
    async def test_custom_builder_invalid_skipped(self):
        """自定义 builder 返回 (text, False) 时跳过注入。"""
        s = ConcreteStrategy()
        # 注册一个返回 (text, False) 的 builder
        s.register_context_builder("invalid_builder", lambda r, p: ("不应被注入的文本", False))
        # 注册一个返回 (text, True) 的 builder
        s.register_context_builder("valid_builder", lambda r, p: ("应被注入的文本", True))

        dp = _make_mock_dp()

        ai_client = MagicMock()
        ai_client.analyze_stock = AsyncMock(return_value={"score": 50, "summary": "test", "decision": "Hold"})
        row = {"ts_code": "000001.SZ", "name": "测试", "close": 10.0}
        prefetched = PreFetchedContext()
        await s._mixin_analyze_single(row, dp, ai_client, prefetched)
        call_kwargs = ai_client.analyze_stock.call_args.kwargs
        strategy_context = call_kwargs.get("strategy_context", "")
        assert "应被注入的文本" in strategy_context
        assert "不应被注入的文本" not in strategy_context

    @pytest.mark.asyncio
    async def test_custom_builder_empty_text_skipped(self):
        """自定义 builder 返回 ("", True) 时也跳过注入（空文本不注入）。"""
        s = ConcreteStrategy()
        s.register_context_builder("empty_builder", lambda r, p: ("", True))

        dp = _make_mock_dp()

        ai_client = MagicMock()
        ai_client.analyze_stock = AsyncMock(return_value={"score": 50, "summary": "test", "decision": "Hold"})
        row = {"ts_code": "000001.SZ", "name": "测试", "close": 10.0}
        prefetched = PreFetchedContext()
        await s._mixin_analyze_single(row, dp, ai_client, prefetched)
        call_kwargs = ai_client.analyze_stock.call_args.kwargs
        strategy_context = call_kwargs.get("strategy_context", "")
        # 空 text 即使 is_valid=True 也不应注入 block 标题
        assert "### empty_builder" not in strategy_context

    @pytest.mark.asyncio
    async def test_multi_period_is_valid_locale_independent(self):
        """多周期财务 is_valid 标记在 locale 切换下保持一致。"""
        original_locale = I18n.current_locale()
        try:
            # zh_CN 下无数据
            I18n.set_locale("zh_CN")
            cache = MagicMock()
            cache.get_financial_reports_history = AsyncMock(return_value=pd.DataFrame())
            _, zh_valid = await _build_multi_period_financials("000001.SZ", cache)

            # en_US 下同样无数据
            I18n.set_locale("en_US")
            _, en_valid = await _build_multi_period_financials("000001.SZ", cache)

            assert zh_valid == en_valid
            assert zh_valid is False
        finally:
            I18n.set_locale(original_locale)


class TestBuildStaleSection:
    """Phase 2A.1 Task 2A.1.13：stale 标注测试（_build_stale_section + _build_macro_context）。"""

    def test_build_text_stale_annotation(self):
        """_build_stale_section 在 API 不在档位覆盖时返回 stale 前缀 + formatter(df)。"""
        from strategies.ai_context import _build_stale_section

        df = pd.DataFrame({"ann_date": ["2024-01-15"], "value": [100.0]})
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            client.is_api_covered_by_tier.return_value = False  # API 不在档位覆盖内
            result = _build_stale_section("cyq_perf", df, lambda _df: "raw text")
        assert "【数据停止更新，最后更新：2024-01-15】" in result
        assert result.endswith("raw text")

    def test_build_text_no_stale_when_tier_covers(self):
        """_build_stale_section 在 API 在档位覆盖内时仅返回 formatter(df)（无 stale 标注）。"""
        from strategies.ai_context import _build_stale_section

        df = pd.DataFrame({"ann_date": ["2024-01-15"], "value": [100.0]})
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            client.is_api_covered_by_tier.return_value = True  # API 在档位覆盖内
            result = _build_stale_section("fina_indicator", df, lambda _df: "raw text")
        assert result == "raw text"
        assert "数据停止更新" not in result

    def test_build_text_stale_empty_db_returns_empty(self):
        """_build_stale_section 在 df 为空时返回空字符串（不注入）。"""
        from strategies.ai_context import _build_stale_section

        df = pd.DataFrame()
        with patch("data.external.tushare_client.TushareClient"):
            result = _build_stale_section("cyq_perf", df, lambda _df: "raw text")
        assert result == ""

    @pytest.mark.asyncio
    async def test_build_macro_context_stale_per_subsection(self):
        """_build_macro_context 按子段落分别 stale 标注：

        - points_120 档位下 macro 段落（cn_m，min_tier=points_2000）有 stale 标注
        - shibor 段落（min_tier=points_120）无 stale 标注
        """
        cache = MagicMock()
        # macro 数据（m2/cpi/ppi 段落）
        macro_df = pd.DataFrame(
            {
                "period": ["2024-06"],
                "m2_yoy": [10.5],
                "cpi": [0.3],
                "ppi": [-1.2],
            }
        )
        cache.get_macro_economy = AsyncMock(return_value=macro_df)
        # shibor 数据
        shibor_df = pd.DataFrame(
            {
                "record_date": ["2024-01-15"],
                "on_rate": [1.85],
                "week_1": [1.95],
                "month_3": [2.10],
            }
        )
        cache.get_shibor_latest = AsyncMock(return_value=shibor_df)
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            client = mock_tc.return_value
            # cn_m 不在 points_120 覆盖内 → stale 标注；shibor 在 points_120 覆盖内 → 无标注
            client.is_api_covered_by_tier.side_effect = lambda api, tier=None: api == "shibor"
            result = await _build_macro_context(cache)
        # macro 段落应有 stale 标注（period "2024-06" 被 pd.to_datetime 解析为 2024-06-01）
        assert "【数据停止更新，最后更新：2024-06-01】" in result
        # shibor 段落内容存在（on rate=1.85）
        assert "1.85" in result
        # stale 标注只出现一次（仅 macro 段落，shibor 段落无 stale 标注）
        assert result.count("【数据停止更新") == 1


class TestRetrySingleGuardsAndCost:
    """D4-M2: retry_single 必须与批量路径共用预算/政策/云端 guard，成功计入成本。"""

    @staticmethod
    def _make_strategy() -> ConcreteStrategy:
        s = ConcreteStrategy()
        s._last_candidates_df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["平安银行"],
                "close": [10.0],
            }
        )
        s._last_prefetched = PreFetchedContext()
        return s

    @pytest.mark.asyncio
    async def test_budget_exhausted_blocks_retry_no_llm_call(self):
        """预算耗尽: retry_single 不调 analyze_stock，且触发 on_card_error。"""
        s = self._make_strategy()
        on_card_error = MagicMock()
        context = {"on_card_error": on_card_error}

        with (
            patch(
                "strategies.ai_mixin.AIStrategyMixin._preflight_cloud_call",
                new=AsyncMock(return_value="ai_budget_exceeded"),
            ),
            patch("strategies.ai_mixin.AIService") as mock_ai,
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.analyze_stock = AsyncMock()
            mock_ai.return_value = mock_ai_instance

            await s.retry_single("平安银行", context)

        mock_ai_instance.analyze_stock.assert_not_awaited()
        name, reason = on_card_error.call_args[0]
        assert name == "平安银行"
        assert reason == I18n.get("ai_budget_exceeded")
        assert on_card_error.call_count == 1

    @pytest.mark.asyncio
    async def test_successful_retry_tracks_cost(self):
        """重试成功: 按 res["cost"] 以元累加落账（分以下余数由 tracker 进位）。"""
        s = self._make_strategy()
        on_result = MagicMock()
        context = {"on_result": on_result}

        with (
            patch(
                "strategies.ai_mixin.AIStrategyMixin._preflight_cloud_call",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "strategies.ai_mixin.AIStrategyMixin._mixin_analyze_single",
                new=AsyncMock(
                    return_value={
                        "score": 75,
                        "summary": "看好",
                        "confidence": 80,
                        "cost": 0.05,
                        # AI-01: _accumulate_usage 依赖 usage 存在才计数 calls/tokens
                        "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
                    }
                ),
            ),
            patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_tracker_cls,
        ):
            mock_tracker = MagicMock()
            mock_tracker.add_cost_cny = AsyncMock()
            mock_tracker_cls.return_value = mock_tracker

            await s.retry_single("平安银行", context)

        # 0.05 元按元交给 tracker 累加（分以下余数由其跨次进位，D06-11）
        mock_tracker.add_cost_cny.assert_awaited_once_with(0.05)
        result_row = on_result.call_args.args[0]
        assert result_row["ai_status"] == "analyzed"
        assert on_result.call_count == 1

    @pytest.mark.asyncio
    async def test_failed_retry_not_tracked(self):
        """失败 dict 不计费（与批量路径一致）。"""
        s = self._make_strategy()
        context = {"on_result": MagicMock()}

        with (
            patch(
                "strategies.ai_mixin.AIStrategyMixin._preflight_cloud_call",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "strategies.ai_mixin.AIStrategyMixin._mixin_analyze_single",
                new=AsyncMock(return_value={"error": "provider unavailable", "score": None, "ai_status": "failed"}),
            ),
            patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_tracker_cls,
        ):
            mock_tracker = MagicMock()
            mock_tracker.add_cost_cny = AsyncMock()
            mock_tracker_cls.return_value = mock_tracker

            await s.retry_single("平安银行", context)

        mock_tracker.add_cost_cny.assert_not_awaited()


class TestUnpricedUsageGuards:
    """AI-01 §3.1c: 不可计价调用（cost=None）的诚实计数与保守确认。

    设计决策（docs/designs/ai01-unpriced-cost-plan.md §3.1c）：
    - cost=None（模型不在 litellm 价格表）→ 计 unpriced，不伪装零成本（R21）；
    - cost=0.0（免费模型，已计价）→ 走成本记账归零，不误计 unpriced；
    - 预算已设 + 本月有不可计价量 → 保守提示确认；无确认能力 → 保守拒绝。
    """

    @pytest.fixture(autouse=True)
    def _reset_unpriced_ack(self):
        """R7: 运行级确认标记测试间隔离（AI-01 类属性）。"""
        AIStrategyMixin._ai_unpriced_acknowledged = False
        yield
        AIStrategyMixin._ai_unpriced_acknowledged = False

    # --- _accumulate_usage（静态方法直接验证） ---

    def test_accumulate_usage_unpriced_when_cost_none(self):
        """cost=None（不可计量）→ unpriced_calls/tokens 计数，不伪装零成本（R21）。"""
        cluster = {"calls": 0, "tokens": 0, "cost_cny": 0.0, "unpriced_calls": 0, "unpriced_tokens": 0}
        ConcreteStrategy._accumulate_usage(cluster, {"usage": {"total_tokens": 30}, "cost": None})
        assert cluster["calls"] == 1
        assert cluster["tokens"] == 30
        assert cluster["unpriced_calls"] == 1
        assert cluster["unpriced_tokens"] == 30
        assert cluster["cost_cny"] == 0.0

    def test_accumulate_usage_free_model_not_unpriced(self):
        """cost=0.0（免费模型，已计价）→ 计入 cost_cny=0，不误计 unpriced。"""
        cluster = {"calls": 0, "tokens": 0, "cost_cny": 0.0, "unpriced_calls": 0, "unpriced_tokens": 0}
        ConcreteStrategy._accumulate_usage(cluster, {"usage": {"total_tokens": 10}, "cost": 0.0})
        assert cluster["calls"] == 1
        assert cluster["cost_cny"] == 0.0
        assert cluster["unpriced_calls"] == 0

    def test_accumulate_usage_requires_usage(self):
        """usage 缺失 → 不计数（防御非标准响应）。"""
        cluster = {"calls": 0, "tokens": 0, "cost_cny": 0.0, "unpriced_calls": 0, "unpriced_tokens": 0}
        ConcreteStrategy._accumulate_usage(cluster, {"cost": 0.05})
        assert cluster["calls"] == 0

    def test_accumulate_usage_skips_duplicate_submission(self):
        """同一研究请求的重复提交结果不再累加（费用已由原请求承载，不双计费）。"""
        cluster = {"calls": 0, "tokens": 0, "cost_cny": 0.0, "unpriced_calls": 0, "unpriced_tokens": 0}
        ConcreteStrategy._accumulate_usage(
            cluster,
            {"usage": {"total_tokens": 30}, "cost": 0.01, "duplicate_submission": True},
        )
        assert cluster["calls"] == 0
        assert cluster["tokens"] == 0
        assert cluster["cost_cny"] == 0.0
        assert cluster["unpriced_calls"] == 0

    def test_accumulate_usage_non_numeric_cost_is_unpriced(self):
        """cost 非数值（非 int/float）→ 按不可计价处理。"""
        cluster = {"calls": 0, "tokens": 0, "cost_cny": 0.0, "unpriced_calls": 0, "unpriced_tokens": 0}
        ConcreteStrategy._accumulate_usage(cluster, {"usage": {"total_tokens": 5}, "cost": "unknown"})
        assert cluster["unpriced_calls"] == 1
        assert cluster["unpriced_tokens"] == 5

    def test_accumulate_usage_unpriced_by_model_detail(self):
        """Mi2（review-pr1073）：不可计价调用携带 model 键时聚合 model→calls 明细。"""
        cluster = {
            "calls": 0,
            "tokens": 0,
            "cost_cny": 0.0,
            "unpriced_calls": 0,
            "unpriced_tokens": 0,
            "unpriced_by_model": {},
        }
        ConcreteStrategy._accumulate_usage(
            cluster,
            {"usage": {"total_tokens": 30}, "cost": None, "model": "zhipu/glm-4-plus"},
        )
        ConcreteStrategy._accumulate_usage(
            cluster,
            {"usage": {"total_tokens": 10}, "cost": None, "model": "zhipu/glm-4-plus"},
        )
        ConcreteStrategy._accumulate_usage(
            cluster,
            {"usage": {"total_tokens": 20}, "cost": None, "model": "custom/private-llm"},
        )
        assert cluster["unpriced_calls"] == 3
        assert cluster["unpriced_by_model"] == {
            "zhipu/glm-4-plus": 2,
            "custom/private-llm": 1,
        }

    def test_accumulate_usage_by_model_missing_or_invalid(self):
        """Mi2：model 键缺失/非字符串时明细计数跳过，不阻断聚合（向后兼容）。"""
        cluster = {
            "calls": 0,
            "tokens": 0,
            "cost_cny": 0.0,
            "unpriced_calls": 0,
            "unpriced_tokens": 0,
            "unpriced_by_model": {},
        }
        ConcreteStrategy._accumulate_usage(cluster, {"usage": {"total_tokens": 5}, "cost": None})
        assert cluster["unpriced_calls"] == 1
        assert cluster["unpriced_by_model"] == {}

    # --- _should_prompt_unpriced ---

    @pytest.mark.asyncio
    async def test_should_prompt_false_when_acknowledged(self):
        s = ConcreteStrategy()
        s._ai_unpriced_acknowledged = True
        assert await s._should_prompt_unpriced() is False

    @pytest.mark.asyncio
    async def test_should_prompt_false_without_budget(self):
        s = ConcreteStrategy()
        with patch("strategies.ai_mixin.ConfigHandler.get_setting", return_value=None):
            assert await s._should_prompt_unpriced() is False

    @pytest.mark.asyncio
    async def test_should_prompt_false_when_no_unpriced_calls(self):
        s = ConcreteStrategy()
        with (
            patch("strategies.ai_mixin.ConfigHandler.get_setting", return_value=10),
            patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_cls,
        ):
            mock_tracker = MagicMock()
            mock_tracker.get_month_unpriced = AsyncMock(return_value=(0, 0))
            mock_cls.return_value = mock_tracker
            assert await s._should_prompt_unpriced() is False

    @pytest.mark.asyncio
    async def test_should_prompt_true_when_unpriced_calls_exist(self):
        s = ConcreteStrategy()
        with (
            patch("strategies.ai_mixin.ConfigHandler.get_setting", return_value=10),
            patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_cls,
        ):
            mock_tracker = MagicMock()
            mock_tracker.get_month_unpriced = AsyncMock(return_value=(3, 500))
            mock_cls.return_value = mock_tracker
            assert await s._should_prompt_unpriced() is True

    # --- _confirm_unpriced ---

    @pytest.mark.asyncio
    async def test_confirm_unpriced_without_callback_refuses(self):
        """无确认能力（夜间任务/未注入回调）→ 保守拒绝（R21）。"""
        s = ConcreteStrategy()
        assert await s._confirm_unpriced({}) is False
        assert s._ai_unpriced_acknowledged is False

    @pytest.mark.asyncio
    async def test_confirm_unpriced_accept_sets_run_flag(self):
        s = ConcreteStrategy()
        context = {"on_ai_unpriced_ack_request": AsyncMock(return_value=True)}
        assert await s._confirm_unpriced(context) is True
        assert s._ai_unpriced_acknowledged is True

    @pytest.mark.asyncio
    async def test_confirm_unpriced_reject_keeps_flag(self):
        s = ConcreteStrategy()
        context = {"on_ai_unpriced_ack_request": AsyncMock(return_value=False)}
        assert await s._confirm_unpriced(context) is False
        assert s._ai_unpriced_acknowledged is False

    @pytest.mark.asyncio
    async def test_confirm_unpriced_exception_refuses(self):
        s = ConcreteStrategy()
        context = {"on_ai_unpriced_ack_request": AsyncMock(side_effect=RuntimeError("ui error"))}
        assert await s._confirm_unpriced(context) is False
        assert s._ai_unpriced_acknowledged is False

    # --- 确认作用域 = 本次运行（MINOR-02：跨运行重置） ---

    @pytest.mark.asyncio
    async def test_run_ai_analysis_resets_unpriced_ack_at_run_start(self):
        """MINOR-02：每次批量运行开始重置「不可计价」确认标记（作用域 = 本次运行，非整个进程）。"""
        s = ConcreteStrategy()
        s._ai_unpriced_acknowledged = True  # 模拟上一次运行已确认
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.0]})
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            # AI 未配置 → 早返回；重置发生在其之前的运行入口处
            mock_ai.return_value.is_cloud_available = MagicMock(return_value=False)
            await s.run_ai_analysis(candidates, {"data_processor": MagicMock()})
        assert s._ai_unpriced_acknowledged is False

    @pytest.mark.asyncio
    async def test_unpriced_ack_reset_across_runs_reprompts(self):
        """MINOR-02：上次运行已确认，下一次运行时确认状态重置 → 重新提示。"""
        s = ConcreteStrategy()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.0]})
        with (
            patch("strategies.ai_mixin.ConfigHandler.get_setting", return_value=10),
            patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_tracker_cls,
            patch("strategies.ai_mixin.AIService") as mock_ai,
        ):
            mock_tracker = MagicMock()
            mock_tracker.get_month_unpriced = AsyncMock(return_value=(3, 500))
            mock_tracker_cls.return_value = mock_tracker
            # 上次运行已确认 → 本次不再提示
            s._ai_unpriced_acknowledged = True
            assert await s._should_prompt_unpriced() is False
            # 开启新运行（AI 未配置 → 早返回，但运行范围重置已生效）
            mock_ai.return_value.is_cloud_available = MagicMock(return_value=False)
            await s.run_ai_analysis(candidates, {"data_processor": MagicMock()})
            # 跨运行后确认状态重置 → 新运行重新提示
            assert await s._should_prompt_unpriced() is True

    @pytest.mark.asyncio
    async def test_preflight_local_only_returns_capability_boundary(self):
        """MAJOR-04：仅本地模式下预检返回能力边界原因，而非「未配置」。"""
        s = ConcreteStrategy()
        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("strategies.ai_mixin.ConfigHandler.is_ai_local_only_mode", return_value=True),
        ):
            mock_ai.return_value.is_cloud_available = MagicMock(return_value=False)
            reason = await s._preflight_cloud_call({})
        assert reason == "ai_local_only_capability_boundary"

    @pytest.mark.asyncio
    async def test_preflight_not_configured_returns_not_configured(self):
        """回归：非仅本地模式仍返回「未配置」原因。"""
        s = ConcreteStrategy()
        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("strategies.ai_mixin.ConfigHandler.is_ai_local_only_mode", return_value=False),
        ):
            mock_ai.return_value.is_cloud_available = MagicMock(return_value=False)
            reason = await s._preflight_cloud_call({})
        assert reason == "ai_not_configured"

    @pytest.mark.asyncio
    async def test_preflight_unpriced_reject_sets_context_flag(self):
        """B1（review-pr1073）：unpriced 保守拒绝时写 ``context[\"_ai_unpriced_prompt\"]`` 标志，
        夜间 _prediction_logic 据此返回专门消息，与"无候选"可区分（retry_single 共用路径）。"""
        s = ConcreteStrategy()
        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("strategies.ai_mixin.ConfigHandler.get_llm_provider", return_value="deepseek"),
            patch("strategies.ai_mixin.collect_cloud_ack_providers", return_value=["deepseek"]),
            patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch.object(s, "_ensure_cost_tracker_engine", AsyncMock()),
            patch.object(s, "_ai_budget_exhausted", AsyncMock(return_value=False)),
            patch.object(s, "_should_prompt_unpriced", AsyncMock(return_value=True)),
            patch.object(s, "_confirm_unpriced", AsyncMock(return_value=False)),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available = MagicMock(return_value=True)
            mock_ai.return_value = mock_ai_instance
            context: dict = {}
            reason = await s._preflight_cloud_call(context)
        assert reason == "ai_budget_unpriced_prompt"
        assert context.get("_ai_unpriced_prompt") is True

    # --- _track_cost ---

    @pytest.mark.asyncio
    async def test_track_cost_priced_only(self):
        """cost 非 None（元）→ 按元交给 tracker 累加（转分与余数进位在 tracker 侧）。"""
        s = ConcreteStrategy()
        with patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_cls:
            mock_tracker = MagicMock()
            mock_tracker.add_cost_cny = AsyncMock()
            mock_tracker.add_unpriced = AsyncMock()
            mock_cls.return_value = mock_tracker
            await s._track_cost(0.05)
        mock_tracker.add_cost_cny.assert_awaited_once_with(0.05)
        mock_tracker.add_unpriced.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_track_cost_keeps_sub_cent_values_intact(self):
        """D06-11：单股重试/小批成本 <0.5 分时，_track_cost 不得在 mixin 侧舍成 0。

        三次 0.003 元逐次交给 tracker（各 0.3 分），由 tracker 的余数账跨次进位；
        若此处 ``round(元*100)``，每次都被舍成 0，重试累计账单恒为零（R21）。
        """
        s = ConcreteStrategy()
        with patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_cls:
            mock_tracker = MagicMock()
            mock_tracker.add_cost_cny = AsyncMock()
            mock_tracker.add_unpriced = AsyncMock()
            mock_cls.return_value = mock_tracker
            for _ in range(3):
                await s._track_cost(0.003)
        assert [call.args[0] for call in mock_tracker.add_cost_cny.await_args_list] == [0.003, 0.003, 0.003]
        mock_tracker.add_unpriced.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_track_cost_unpriced_only(self):
        """cost=None + unpriced>0 → 累计不可计价量，不累计成本。"""
        s = ConcreteStrategy()
        with patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_cls:
            mock_tracker = MagicMock()
            mock_tracker.add_cost_cny = AsyncMock()
            mock_tracker.add_unpriced = AsyncMock()
            mock_cls.return_value = mock_tracker
            await s._track_cost(None, unpriced_calls=3, unpriced_tokens=500)
        mock_tracker.add_cost_cny.assert_not_awaited()
        mock_tracker.add_unpriced.assert_awaited_once_with(3, 500)

    @pytest.mark.asyncio
    async def test_track_cost_zero_unpriced_skips(self):
        s = ConcreteStrategy()
        with patch("services.ai_service.usage_tracker.AIUsageTracker") as mock_cls:
            mock_tracker = MagicMock()
            mock_tracker.add_unpriced = AsyncMock()
            mock_cls.return_value = mock_tracker
            await s._track_cost(None)
        mock_tracker.add_unpriced.assert_not_awaited()


class TestStockAgentCallIdentity:
    """F34/AC23：批次入口预存稳定身份，逐股唯一透传两层 analyze_stock。"""

    @pytest.mark.asyncio
    async def test_batch_identity_allocated_before_dispatch_and_threaded_per_stock(self):
        s = ConcreteStrategy()
        dp = _make_mock_dp(is_cancelled=False)
        codes = ["000001.SZ", "000002.SZ"]
        candidates = pd.DataFrame({"ts_code": codes, "name": codes, "close": [10.0, 20.0]})
        context = {"data_processor": dp, "agent_session_id": "sess-1", "agent_turn_id": "turn-1"}
        calls: list = []

        async def mock_analyze(stock_info, *args, **kwargs):
            calls.append((stock_info.get("ts_code"), kwargs.get("agent_call")))
            return {"score": 80, "summary": "ok", "confidence": 0.6}

        with (
            patch("strategies.ai_mixin.ConfigHandler.is_ai_external_acknowledged", return_value=True),
            patch("strategies.ai_mixin.ConfigHandler.get_ai_max_concurrent_analysis", return_value=1),
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch("services.ai_service.usage_tracker.AIUsageTracker"),
            patch("strategies.ai_mixin.NewsFetcher.get_us_major_moves", new=AsyncMock(return_value="")),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = mock_analyze
            mock_ai.return_value = mock_ai_instance

            result = await s.run_ai_analysis(candidates, context)

        # 批次身份一次分配并写回 context（落库方以同一 run_id 关联费用链）
        operation_id = context["_ai_operation_id"]
        assert operation_id
        assert s._last_stock_agent_batch is not None
        assert s._last_stock_agent_batch.operation_id == operation_id
        # 每股唯一调用身份，且共享批次操作身份与主会话/轮次
        assert [code for code, _ in calls] == codes
        call_by_code = {code: call for code, call in calls}
        assert all(call is not None for call in call_by_code.values())
        assert call_by_code["000001.SZ"].operation_id == operation_id  # type: ignore[union-attr]
        assert call_by_code["000002.SZ"].operation_id == operation_id  # type: ignore[union-attr]
        assert call_by_code["000001.SZ"].call_id != call_by_code["000002.SZ"].call_id  # type: ignore[union-attr]
        assert call_by_code["000001.SZ"].session_id == "sess-1"  # type: ignore[union-attr]
        assert call_by_code["000001.SZ"].turn_id == "turn-1"  # type: ignore[union-attr]
        # 结果行携带同一身份投影（失败/成功行均保留，R21）
        assert set(result["stock_agent_call"].apply(lambda m: m["call_id"])) == {
            call_by_code[code].call_id
            for code in codes  # type: ignore[union-attr]
        }


class TestLearningCutoffAndHistoricalGate:
    """D3-07 / R24：交易日历 cutoff 与历史时点概念快照门控。"""

    @pytest.mark.asyncio
    async def test_historical_as_of_skips_current_concepts(self):
        """非回测但显式历史 as-of：不得注入 stock_concepts 当前快照。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.0]})
        context = {"data_processor": dp, "trade_date": "20240118", "is_historical_as_of": True}
        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "data.persistence.review_manager.ReviewManager.get_learning_context_with_meta",
                new=AsyncMock(return_value=("", {})),
            ),
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance
            await s.run_ai_analysis(candidates, context)
        dp.cache.get_concepts.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resolve_learning_cutoff_reason_matrix(self):
        s = ConcreteStrategy()
        assert await s.resolve_learning_cutoff(SimpleNamespace(), {"trade_date": "20240118"}) == (
            None,
            "calendar_unavailable",
        )

        incomplete = SimpleNamespace(
            trade_calendar=SimpleNamespace(
                get_trade_dates_with_coverage=AsyncMock(return_value=SimpleNamespace(dates=[], complete=False))
            )
        )
        assert await s.resolve_learning_cutoff(incomplete, {"trade_date": "20240118"}) == (
            None,
            "calendar_coverage_incomplete",
        )

        too_short = SimpleNamespace(
            trade_calendar=SimpleNamespace(
                get_trade_dates_with_coverage=AsyncMock(
                    return_value=SimpleNamespace(
                        dates=[datetime.date(2024, 1, d) for d in (8, 9, 10, 11, 12)],
                        complete=True,
                    )
                )
            )
        )
        assert await s.resolve_learning_cutoff(too_short, {"trade_date": "20240118"}) == (
            None,
            "calendar_coverage_insufficient",
        )

        complete = SimpleNamespace(
            trade_calendar=SimpleNamespace(
                get_trade_dates_with_coverage=AsyncMock(
                    return_value=SimpleNamespace(
                        dates=[datetime.date(2024, 1, d) for d in (8, 9, 10, 11, 12, 15, 16, 17)],
                        complete=True,
                    )
                )
            )
        )
        assert await s.resolve_learning_cutoff(complete, {"trade_date": "20240118"}) == (
            datetime.date(2024, 1, 11),
            None,
        )

    @pytest.mark.asyncio
    async def test_learning_disabled_warns_when_calendar_incomplete(self):
        """日历覆盖不足：关闭历史学习注入、写 warnings，不调用学习样本查询（R21/R24）。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp()
        dp.trade_calendar.get_trade_dates_with_coverage = AsyncMock(
            return_value=SimpleNamespace(dates=[], complete=False)
        )
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.0]})
        context = {"data_processor": dp, "trade_date": "20240118"}
        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch(
                "data.persistence.review_manager.ReviewManager.get_learning_context_with_meta",
                new=AsyncMock(return_value=("", {})),
            ) as mock_lc,
        ):
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(
                return_value={"score": 50, "summary": "test", "decision": "Hold"}
            )
            mock_ai.return_value = mock_ai_instance
            await s.run_ai_analysis(candidates, context)

        mock_lc.assert_not_awaited()
        warnings = context.get("warnings") or []
        assert any(
            getattr(msg, "key", None) == "strategy_ai_learning_disabled_history"
            and msg.params.get("reason") == "calendar_coverage_incomplete"
            for msg in warnings
        )

    @pytest.mark.asyncio
    async def test_resolve_learning_cutoff_propagates_cancelled_error(self):
        """R2：交易日历查询被取消时必须上抛，不得吞成 calendar_unavailable。"""
        s = ConcreteStrategy()
        dp = SimpleNamespace(
            trade_calendar=SimpleNamespace(
                get_trade_dates_with_coverage=AsyncMock(side_effect=asyncio.CancelledError())
            )
        )
        with pytest.raises(asyncio.CancelledError):
            await s.resolve_learning_cutoff(dp, {"trade_date": "20240118"})


class TestHistoricalEndDateGuard:
    """D04-01 / R24：历史时点的 end_date 与新闻 as_of 必须 fail-closed，不得静默回退今日。"""

    class _NoLearningStrategy(ConcreteStrategy):
        """隔离学习样本 cutoff 的独立 fail-closed 路径，聚焦 end_date 守卫。"""

        def should_include_learning_context(self) -> bool:
            return False

    @staticmethod
    def _strategy() -> ConcreteStrategy:
        return TestHistoricalEndDateGuard._NoLearningStrategy()

    @pytest.mark.asyncio
    async def test_backtest_without_trade_date_raises_before_any_history_fetch(self):
        """回测缺 trade_date：end_date 解析 fail-closed，且异常不得被预取 try 吞掉。"""
        s = self._strategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.0]})
        context = {"data_processor": dp, "is_backtest": True}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai.return_value = mock_ai_instance
            with pytest.raises(ValueError, match="Cannot resolve end_date for historical context"):
                await s.run_ai_analysis(candidates, context)

        dp.cache.quote_dao.get_daily_quotes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_historical_as_of_without_trade_date_fails_closed(self):
        """仅设 is_historical_as_of（非回测）同样属历史时点，resolve_end_date 须消费该判定。"""
        s = self._strategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.0]})
        context = {"data_processor": dp, "is_historical_as_of": True}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai.return_value = mock_ai_instance
            with pytest.raises(ValueError, match="Cannot resolve end_date for historical context"):
                await s.run_ai_analysis(candidates, context)

        dp.cache.quote_dao.get_daily_quotes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_historical_as_of_unparseable_trade_date_raises_news_guard(self):
        """仅设 is_historical_as_of 且 trade_date 不可解析：新闻 as_of 段须 fail-closed。"""
        s = self._strategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.0]})
        context = {"data_processor": dp, "trade_date": "not_a_date", "is_historical_as_of": True}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai.return_value = mock_ai_instance
            with pytest.raises(ValueError, match="Cannot parse trade_date for backtest news context"):
                await s.run_ai_analysis(candidates, context)

    @pytest.mark.asyncio
    async def test_live_without_trade_date_keeps_current_end_date(self):
        """实盘（非历史）缺 trade_date 的既有行为不变：end_date 为当前日期。"""
        s = self._strategy()
        dp = _make_mock_dp()
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安银行"], "close": [10.0]})
        context = {"data_processor": dp}
        with patch("strategies.ai_mixin.AIService") as mock_ai:
            mock_ai_instance = MagicMock()
            mock_ai_instance.is_cloud_available.return_value = True
            mock_ai_instance.analyze_stock = AsyncMock(return_value={"score": 50, "summary": "test"})
            mock_ai.return_value = mock_ai_instance
            await s.run_ai_analysis(candidates, context)

        call_kwargs = dp.cache.quote_dao.get_daily_quotes.call_args.kwargs
        assert call_kwargs["end_date"] == get_now().date()


class TestBuildAuxiliaryDataTextPrefetchShortcuts:
    """辅助数据 prefetch 短路：已预取的数据不再回查缓存（避免 N+1），且段落语义不变。"""

    @staticmethod
    def _prefetched_all_sections() -> dict:
        ts_code = "000001.SZ"
        return {
            ts_code: {
                "audit": pd.DataFrame({"audit_result": ["标准无保留意见"]}),
                "mainbz": pd.DataFrame({"bz_sales": [60.0, 40.0, 0.0], "bz_item": ["银行", "零售", "已剥离业务"]}),
                "dividend": pd.DataFrame({"end_date": ["20231231"], "div_proc": ["实施"]}),
                "pledge": pd.DataFrame({"pledge_ratio": [12.0]}),
                "pledge_detail": pd.DataFrame(
                    {
                        "ts_code": [ts_code],
                        "ann_date": [datetime.date(2024, 6, 28)],
                        "holder_name": ["张三"],
                        "pledge_amount": [1000000.0],
                        "start_date": [datetime.date(2024, 5, 1)],
                        "end_date": [datetime.date(2024, 6, 30)],
                        "is_release": [None],
                        "release_date": [None],
                        "pledgor": [None],
                        "holding_amount": [5000000.0],
                        "pledged_amount": [1000000.0],
                        "p_total_ratio": [35.2],
                        "h_total_ratio": [20.0],
                        "is_buyback": [None],
                    }
                ),
                "share_float": pd.DataFrame(
                    {
                        "ts_code": [ts_code],
                        "ann_date": [datetime.date(2024, 6, 28)],
                        "float_date": [datetime.date(2024, 8, 15)],
                        "float_share": [1000.0],
                        "float_ratio": [5.2],
                    }
                ),
                "holdertrade": pd.DataFrame(
                    {
                        "ts_code": [ts_code],
                        "ann_date": [datetime.date(2024, 6, 1)],
                        "holder_name": ["李四"],
                        "in_de": ["IN"],
                        "change_vol": [100.0],
                        "change_ratio": [0.5],
                    }
                ),
                "holders": pd.DataFrame(
                    {
                        "ann_date": [datetime.date(2024, 3, 31)],
                        "holder_name": ["王五"],
                        "hold_ratio": [30.0],
                    }
                ),
                "holdernumber": pd.DataFrame(
                    {
                        "ann_date": [datetime.date(2024, 3, 31)],
                        "holder_num": [50000],
                        "holder_num_ratio": [8.0],
                    }
                ),
                "forecast": pd.DataFrame(
                    {
                        "ts_code": [ts_code],
                        "end_date": [datetime.date(2024, 9, 30)],
                        "ann_date": [datetime.date(2024, 10, 15)],
                        "type": ["预增"],
                        "p_change_min": [50.0],
                        "p_change_max": [70.0],
                    }
                ),
                "express": pd.DataFrame(
                    {
                        "ts_code": [ts_code],
                        "end_date": [datetime.date(2024, 9, 30)],
                        "ann_date": [datetime.date(2024, 10, 15)],
                        "revenue": [5_000_000_000.0],
                        "yoy_sales": [25.0],
                        "n_income": [800_000_000.0],
                        "yoy_profit": [40.0],
                        "deduct_profit": [750_000_000.0],
                        "yoy_dedu_np": [35.0],
                    }
                ),
            }
        }

    @pytest.mark.asyncio
    async def test_all_prefetched_sections_skip_cache_queries(self):
        cache = MagicMock()
        for getter in (
            "get_fina_audit",
            "get_fina_mainbz",
            "get_dividend",
            "get_pledge_stat",
            "get_pledge_detail",
            "get_share_float_upcoming",
            "get_stk_holdertrade",
            "get_top10_holders",
            "get_stk_holdernumber",
            "get_fina_forecast",
            "get_express",
        ):
            setattr(cache, getter, AsyncMock(return_value=None))
        labels: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            mock_tc.return_value.is_api_covered_by_tier.return_value = True
            text, valid = await _build_auxiliary_data_text(
                "000001.SZ", cache, self._prefetched_all_sections(), labels_out=labels
            )

        assert valid is True
        assert I18n.get("ai_audit_opinion") in text
        assert I18n.get("ai_main_business") in text
        assert I18n.get("ai_recent_dividend") in text
        assert I18n.get("ai_pledge_ratio") in text
        assert I18n.get("ai_pledge_detail") in text
        assert I18n.get("ai_share_float") in text
        assert I18n.get("ai_holder_trade") in text
        assert I18n.get("ai_top_holder") in text
        assert I18n.get("ai_holder_count") in text
        assert I18n.get("ai_forecast") in text
        assert I18n.get("ai_express") in text
        for label in (
            "ai_label_audit",
            "ai_label_main_business",
            "ai_label_dividend",
            "ai_label_pledge",
            "ai_label_pledge_detail",
            "ai_label_share_float",
            "ai_label_holder_trade",
            "ai_label_top_holder",
            "ai_label_holder_count",
            "ai_label_forecast",
            "ai_label_express",
        ):
            assert label in labels
        # prefetch 命中时不得回查缓存（N+1 防护）
        cache.get_fina_mainbz.assert_not_awaited()
        cache.get_pledge_detail.assert_not_awaited()
        cache.get_share_float_upcoming.assert_not_awaited()
        cache.get_stk_holdertrade.assert_not_awaited()
        cache.get_stk_holdernumber.assert_not_awaited()
        cache.get_fina_forecast.assert_not_awaited()
        cache.get_express.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_mainbz_nan_item_uses_unknown_placeholder(self):
        """M17-F4：主营业收入项名称缺失时用 i18n 占位，不输出 "nan"。"""
        cache = MagicMock()
        for getter in (
            "get_fina_audit",
            "get_dividend",
            "get_pledge_stat",
            "get_pledge_detail",
            "get_share_float_upcoming",
            "get_stk_holdertrade",
            "get_top10_holders",
            "get_stk_holdernumber",
            "get_fina_forecast",
            "get_express",
        ):
            setattr(cache, getter, AsyncMock(return_value=None))
        cache.get_fina_mainbz = AsyncMock(return_value=None)
        prefetched = {
            "000001.SZ": {
                "mainbz": pd.DataFrame({"bz_sales": [100.0, 50.0], "bz_item": [None, "零售"]}),
            }
        }
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            mock_tc.return_value.is_api_covered_by_tier.return_value = True
            text, valid = await _build_auxiliary_data_text("000001.SZ", cache, prefetched)

        assert valid is True
        assert "nan" not in text.lower()
        assert I18n.get("ai_unknown") in text
        assert "零售" in text

    @pytest.mark.asyncio
    async def test_holdernumber_increase_renders_disperse(self):
        """M17-F3：股东户数增幅 >5% 渲染「筹码分散」趋势（与下降/平稳分支对称）。"""
        cache = MagicMock()
        for getter in (
            "get_fina_audit",
            "get_fina_mainbz",
            "get_dividend",
            "get_pledge_stat",
            "get_pledge_detail",
            "get_share_float_upcoming",
            "get_stk_holdertrade",
            "get_top10_holders",
            "get_fina_forecast",
            "get_express",
        ):
            setattr(cache, getter, AsyncMock(return_value=None))
        prefetched = {
            "000001.SZ": {
                "holdernumber": pd.DataFrame(
                    {
                        "ann_date": [datetime.date(2024, 3, 31)],
                        "holder_num": [50000],
                        "holder_num_ratio": [8.0],
                    }
                ),
            }
        }
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            mock_tc.return_value.is_api_covered_by_tier.return_value = True
            text, valid = await _build_auxiliary_data_text("000001.SZ", cache, prefetched)

        assert valid is True
        assert I18n.get("ai_holder_disperse") in text
        assert "+8.0%" in text

    @pytest.mark.asyncio
    async def test_prefetched_sw_industry_injected_when_tier_covers(self):
        """R24：prefetch 的 as-of 申万行业名在档位覆盖 index_classify 时注入并注册标签。"""
        cache = MagicMock()
        for getter in (
            "get_fina_audit",
            "get_fina_mainbz",
            "get_dividend",
            "get_pledge_stat",
            "get_pledge_detail",
            "get_share_float_upcoming",
            "get_stk_holdertrade",
            "get_top10_holders",
            "get_stk_holdernumber",
            "get_fina_forecast",
            "get_express",
        ):
            setattr(cache, getter, AsyncMock(return_value=None))
        prefetched = {"000001.SZ": {"sw_industry": "银行"}}
        labels: list[str] = []
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            mock_tc.return_value.is_api_covered_by_tier.side_effect = lambda api, tier=None: api == "index_classify"
            text, valid = await _build_auxiliary_data_text("000001.SZ", cache, prefetched, labels_out=labels)

        assert valid is True
        assert f"{I18n.get('ai_label_sw_industry')}: 银行" in text
        assert "ai_label_sw_industry" in labels

    @pytest.mark.asyncio
    async def test_holders_without_ann_date_are_skipped(self):
        """M17-F2：十大股东仅有 end_date 列且全为 NaN 时无法定位最新期 → 跳过该段不崩溃。"""
        cache = MagicMock()
        for getter in (
            "get_fina_audit",
            "get_fina_mainbz",
            "get_dividend",
            "get_pledge_stat",
            "get_pledge_detail",
            "get_share_float_upcoming",
            "get_stk_holdertrade",
            "get_stk_holdernumber",
            "get_fina_forecast",
            "get_express",
        ):
            setattr(cache, getter, AsyncMock(return_value=None))
        prefetched = {
            "000001.SZ": {
                "holders": pd.DataFrame({"end_date": [None], "holder_name": ["王五"], "hold_ratio": [30.0]}),
            }
        }
        with patch("data.external.tushare_client.TushareClient") as mock_tc:
            mock_tc.return_value.is_api_covered_by_tier.return_value = True
            text, valid = await _build_auxiliary_data_text("000001.SZ", cache, prefetched)

        assert valid is False
        assert text == ""
