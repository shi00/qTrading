"""AIStrategyMixin.retry_single 与 analyze_one 的 on_card_error 路径单元测试。

覆盖 UX-2.3 单股重试机制（覆盖率补强，base=origin/main 未覆盖行）：
- retry_single: L726-787（52 行）
- analyze_one: 派发前取消检查（D3-02：TaskManager 任务身份）/ res is None 软失败 / 异常分支

测试范式参考 tests/unit/test_ai_mixin.py 的 TestRunAiAnalysis。
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from core.i18n import I18n
from core.model_management_types import LegacyDispatchBlockedError
from strategies.ai_mixin import AIStrategyMixin, PreFetchedContext

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _legacy_admission_allowed(monkeypatch):
    """旧链测试前提显式化（F05 fail-closed）：准入读取必须成功且为 allowed
    （pending 未开启迁移）才走旧链——读取异常现在安静停接，不再 fail-open。
    测试环境配置文件不存在触发 ConfigFreshReadError -> read_failed 停接，
    导致 analyze_one 用例 mock 断言失败。"""
    from services.ai_service import scenario_dispatch

    config_service = MagicMock()
    config_service.get_snapshot = AsyncMock(
        return_value=MagicMock(migration_state="pending", migration_transition=None, scenario_routes=())
    )
    monkeypatch.setattr(scenario_dispatch, "_new_config_service", lambda: config_service)


# --- Fixtures & Helpers ---


class ConcreteStrategy(AIStrategyMixin):
    """测试用具体策略（与 test_ai_mixin.py 一致）。"""

    key = "test_strategy"

    def __init__(self):
        super().__init__()

    def get_ai_context(self, row):
        return f"Test context for {row.get('ts_code', '?')}"


def _make_prefetched(news_tasks: dict | None = None, news_as_of=None) -> PreFetchedContext:
    """构造 PreFetchedContext，含可选 news_tasks。"""
    return PreFetchedContext(
        news_tasks=news_tasks or {},
        news_as_of=news_as_of,
    )


def _make_candidates_df(name: str = "贵州茅台", ts_code: str = "600519.SH") -> pd.DataFrame:
    """构造单股 candidates DataFrame。"""
    return pd.DataFrame({"ts_code": [ts_code], "name": [name], "close": [1500.0]})


def _make_mock_dp_with_cache(*, is_cancelled: bool = False) -> MagicMock:
    """与 test_ai_mixin.py 的 _make_mock_dp 一致，含完整 cache mock。"""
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
    dp.get_latest_trade_date = AsyncMock(return_value="20240118")
    dp.get_stock_history = AsyncMock(return_value=pd.DataFrame())
    return dp


@pytest.fixture(autouse=True)
def _mock_ai_external_acknowledged_default_true():
    """与 test_ai_mixin.py 一致：默认 AI 外发已确认。"""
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


# ============================================================================
# retry_single
# ============================================================================


class TestRetrySingleNoCachedState:
    """L726-730: _last_candidates_df / _last_prefetched 为 None 时调 on_card_error。"""

    @pytest.mark.asyncio
    async def test_no_cached_df_calls_on_card_error(self):
        s = ConcreteStrategy()
        s._last_candidates_df = None
        s._last_prefetched = _make_prefetched()
        on_card_error = MagicMock()
        context = {"on_card_error": on_card_error}

        await s.retry_single("贵州茅台", context)

        on_card_error.assert_called_once()  # noqa: weak-assertion params verified below
        args = on_card_error.call_args.args
        assert args[0] == "贵州茅台"
        assert isinstance(args[1], str) and args[1]

    @pytest.mark.asyncio
    async def test_no_cached_prefetched_calls_on_card_error(self):
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = None
        on_card_error = MagicMock()
        context = {"on_card_error": on_card_error}

        await s.retry_single("贵州茅台", context)

        on_card_error.assert_called_once()  # noqa: weak-assertion params verified below
        assert on_card_error.call_args.args[0] == "贵州茅台"

    @pytest.mark.asyncio
    async def test_no_on_card_error_callback_is_safe(self):
        """context 无 on_card_error → 不抛异常（仅日志 warning）。"""
        s = ConcreteStrategy()
        s._last_candidates_df = None
        s._last_prefetched = None
        context = {}

        await s.retry_single("贵州茅台", context)


class TestRetrySingleTrackDispatch:
    """D6-05: retry_single 与批量同源判定轨道，纯新轨用户不再被旧门控拒绝。"""

    @pytest.mark.asyncio
    async def test_new_track_skips_legacy_preflight_and_uses_dispatch(self):
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched()
        on_result = MagicMock()
        context = {"on_result": on_result, "data_processor": MagicMock()}
        dispatch = MagicMock(name="scenario_dispatch")
        analyze = AsyncMock(return_value={"score": 70, "summary": "ok"})

        with (
            patch(
                "services.ai_service.scenario_dispatch.resolve_analysis_track",
                new=AsyncMock(return_value=dispatch),
            ),
            patch.object(s, "_preflight_cloud_call", new=AsyncMock(return_value="blocked")) as preflight,
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=analyze),
        ):
            await s.retry_single("贵州茅台", context)

        # 新轨：不套旧链 guard，且把冻结快照透传给单股分析。
        preflight.assert_not_awaited()
        assert analyze.call_args.kwargs["scenario_dispatch"] is dispatch
        emitted_row = on_result.call_args.args[0]
        assert emitted_row["name"] == "贵州茅台"
        assert emitted_row["ai_status"] == "analyzed"
        assert emitted_row["ai_score"] == 70

    @pytest.mark.asyncio
    async def test_dispatch_blocked_calls_on_card_error_without_analysis(self):
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched()
        on_card_error = MagicMock()
        context = {"on_card_error": on_card_error, "data_processor": MagicMock()}
        analyze = AsyncMock()

        with (
            patch(
                "services.ai_service.scenario_dispatch.resolve_analysis_track",
                new=AsyncMock(side_effect=LegacyDispatchBlockedError("refused")),
            ),
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=analyze),
        ):
            await s.retry_single("贵州茅台", context)

        analyze.assert_not_awaited()
        on_card_error.assert_called_once_with("贵州茅台", I18n.get("ai_legacy_dispatch_stopped"))


class TestRetrySingleStockNotFound:
    """L734-738: candidates_df 中找不到 stock_name 时调 on_card_error。"""

    @pytest.mark.asyncio
    async def test_stock_not_in_df_calls_on_card_error(self):
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df(name="贵州茅台")
        s._last_prefetched = _make_prefetched()
        on_card_error = MagicMock()
        context = {"on_card_error": on_card_error}

        await s.retry_single("不存在的股票", context)

        on_card_error.assert_called_once()  # noqa: weak-assertion params verified below
        assert on_card_error.call_args.args[0] == "不存在的股票"

    @pytest.mark.asyncio
    async def test_match_by_ts_code(self):
        """mask 同时匹配 name 与 ts_code。"""
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df(name="贵州茅台", ts_code="600519.SH")
        s._last_prefetched = _make_prefetched()
        on_result = MagicMock()
        context = {"on_result": on_result, "data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=AsyncMock(return_value={"score": 80, "summary": "ok"})),
        ):
            await s.retry_single("600519.SH", context)

            on_result.assert_called_once()  # noqa: weak-assertion success path verified


class TestRetrySingleSuccessPath:
    """主路径（news_task 复用 / 成功调 on_result）。"""

    @pytest.mark.asyncio
    async def test_does_not_create_new_card(self):
        """P1-1: retry_single 不调用 on_card_start（避免与调用方卡片复用叠加产生重复卡）。

        卡片创建/复用由调用方（ScreenerViewModel.retry_single_stock）负责——它先把失败卡
        复用为占位卡；retry_single 只复用缓存重新分析并更新已有卡，不应再触发 on_card_start
        （start_stream_card 为追加语义，会新建一张同名卡）。
        """
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched()
        on_card_start = MagicMock()
        context = {"on_card_start": on_card_start, "data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=AsyncMock(return_value={"score": 70, "summary": "ok"})),
        ):
            await s.retry_single("贵州茅台", context)

        on_card_start.assert_not_called()

    @pytest.mark.asyncio
    async def test_success_calls_on_result_with_row(self):
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched()
        on_result = MagicMock()
        context = {"on_result": on_result, "data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=AsyncMock(return_value={"score": 75, "summary": "good"})),
        ):
            await s.retry_single("贵州茅台", context)

        on_result.assert_called_once()  # noqa: weak-assertion params verified below
        row = on_result.call_args.args[0]
        assert row["name"] == "贵州茅台"
        assert row["ai_score"] == 75.0

    @pytest.mark.asyncio
    async def test_score_zero_produces_rejected_row(self):
        """D3-6: score==0（模型明确否决）不再丢弃，经 on_result 交付 rejected 行而非 on_card_error。

        UI 侧 on_result 处理会将该行 is_analyzing 置 False，同样终结占位卡，
        同时保留"AI 明确否决"信息。
        """
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched()
        on_result = MagicMock()
        on_card_error = MagicMock()
        context = {"on_result": on_result, "on_card_error": on_card_error, "data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=AsyncMock(return_value={"score": 0, "summary": "no signal"})),
        ):
            await s.retry_single("贵州茅台", context)

        on_card_error.assert_not_called()
        row = on_result.call_args.args[0]
        assert row["ai_status"] == "rejected"
        assert row["ai_score"] == 0

    @pytest.mark.asyncio
    async def test_no_on_result_callback_skips_call(self):
        """context 无 on_result → 不调 on_result（不抛异常）。"""
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched()
        context = {"data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=AsyncMock(return_value={"score": 70, "summary": "ok"})),
        ):
            await s.retry_single("贵州茅台", context)


class TestRetrySinglePromptOverride:
    """M16-F1: retry_single 与批量路径共用 prompt override 读取/校验（口径一致）。

    批量 run_ai_analysis 读取 context.params.ai_system_prompt 并经 prompt_guard
    校验清洗后传入 _mixin_analyze_single；重试此前丢失该 override（回退默认
    prompt），导致同批次 AI 结论口径漂移。修复后重试共用 _resolve_ui_prompt_override。
    """

    @pytest.mark.asyncio
    async def test_prompt_override_passed_to_analyze_single(self):
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched()
        context = {
            "data_processor": MagicMock(),
            "params": {"ai_system_prompt": "自定义系统提示"},
        }
        analyze_single = AsyncMock(return_value={"score": 75, "summary": "ok"})

        with (
            patch("strategies.ai_mixin.AIService"),
            patch("utils.prompt_guard.validate_prompt", return_value=(True, "")),
            patch("utils.prompt_guard.sanitize_prompt", return_value="自定义系统提示[已清洗]") as mock_sanitize,
            patch.object(s, "_mixin_analyze_single", new=analyze_single),
        ):
            await s.retry_single("贵州茅台", context)

        mock_sanitize.assert_called_once_with("自定义系统提示")
        assert analyze_single.call_args.kwargs["ui_prompt_override"] == "自定义系统提示[已清洗]"

    @pytest.mark.asyncio
    async def test_invalid_prompt_override_rejected_to_none(self):
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched()
        context = {
            "data_processor": MagicMock(),
            "params": {"ai_system_prompt": "恶意注入"},
        }
        analyze_single = AsyncMock(return_value={"score": 75, "summary": "ok"})

        with (
            patch("strategies.ai_mixin.AIService"),
            patch("utils.prompt_guard.validate_prompt", return_value=(False, "unsafe")),
            patch("utils.prompt_guard.sanitize_prompt") as mock_sanitize,
            patch.object(s, "_mixin_analyze_single", new=analyze_single),
        ):
            await s.retry_single("贵州茅台", context)

        mock_sanitize.assert_not_called()
        assert analyze_single.call_args.kwargs["ui_prompt_override"] is None

    @pytest.mark.asyncio
    async def test_missing_params_passes_none(self):
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched()
        context = {"data_processor": MagicMock()}
        analyze_single = AsyncMock(return_value={"score": 75, "summary": "ok"})

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=analyze_single),
        ):
            await s.retry_single("贵州茅台", context)

        assert analyze_single.call_args.kwargs["ui_prompt_override"] is None


class TestRetrySingleNewsTaskReuse:
    """L752-764: news_task 复用分支（cancelled/done/normal/none）。"""

    @pytest.mark.asyncio
    async def test_news_task_cancelled_with_as_of_refetches(self):
        """L754-757: news_task 已 cancelled + news_as_of 存在 → 重新拉取。"""
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        cancelled_task = asyncio.get_running_loop().create_future()
        cancelled_task.cancel()
        s._last_prefetched = _make_prefetched(
            news_tasks={"600519.SH": cancelled_task},
            news_as_of="20240118",
        )
        context = {"data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=AsyncMock(return_value={"score": 70, "summary": "ok"})),
            patch(
                "strategies.ai_mixin.NewsFetcher.get_stock_news", new=AsyncMock(return_value=[{"title": "n"}])
            ) as mock_news,
        ):
            await s.retry_single("贵州茅台", context)

        mock_news.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_news_task_cancelled_without_as_of_empty_list(self):
        """L758-759: news_task cancelled + 无 news_as_of → news_list=[]。"""
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        cancelled_task = asyncio.get_running_loop().create_future()
        cancelled_task.cancel()
        s._last_prefetched = _make_prefetched(
            news_tasks={"600519.SH": cancelled_task},
            news_as_of=None,
        )
        context = {"data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(
                s, "_mixin_analyze_single", new=AsyncMock(return_value={"score": 70, "summary": "ok"})
            ) as mock_analyze,
            patch("strategies.ai_mixin.NewsFetcher.get_stock_news", new=AsyncMock(return_value=[])) as mock_news,
        ):
            await s.retry_single("贵州茅台", context)

        mock_news.assert_not_awaited()
        assert mock_analyze.call_args.kwargs["news"] == []

    @pytest.mark.asyncio
    async def test_news_task_normal_awaited(self):
        """L760-762: news_task 未完成/正常完成 → await 复用。"""
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()

        async def _return_news():
            # D5-7: news task 返回 (news_list, ok)
            return [{"title": "cached news"}], True

        loop = asyncio.get_event_loop()
        normal_task = loop.create_task(_return_news())
        await normal_task

        s._last_prefetched = _make_prefetched(news_tasks={"600519.SH": normal_task})
        context = {"data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(
                s, "_mixin_analyze_single", new=AsyncMock(return_value={"score": 70, "summary": "ok"})
            ) as mock_analyze,
        ):
            await s.retry_single("贵州茅台", context)

        assert mock_analyze.call_args.kwargs["news"] == [{"title": "cached news"}]

    @pytest.mark.asyncio
    async def test_no_news_task_with_as_of_refetches(self):
        """L763-764: news_tasks 无此 ts_code + news_as_of 存在 → 重新拉取。"""
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched(
            news_tasks={},
            news_as_of="20240118",
        )
        context = {"data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=AsyncMock(return_value={"score": 70, "summary": "ok"})),
            patch(
                "strategies.ai_mixin.NewsFetcher.get_stock_news", new=AsyncMock(return_value=[{"title": "n"}])
            ) as mock_news,
        ):
            await s.retry_single("贵州茅台", context)

        mock_news.assert_awaited_once()


class TestRetrySingleResIsNone:
    """L774-777: _mixin_analyze_single 返回 None → on_card_error。"""

    @pytest.mark.asyncio
    async def test_res_none_calls_on_card_error(self):
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched()
        on_card_error = MagicMock()
        context = {"on_card_error": on_card_error, "data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=AsyncMock(return_value=None)),
        ):
            await s.retry_single("贵州茅台", context)

        on_card_error.assert_called_once()  # noqa: weak-assertion params verified below
        assert on_card_error.call_args.args[0] == "贵州茅台"


class TestRetrySingleExceptionHandling:
    """L781-786: CancelledError 传播（R2） / Exception 调 on_card_error。"""

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates_r2(self):
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched()
        context = {"data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=AsyncMock(side_effect=asyncio.CancelledError())),
        ):
            with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion  # R2 合规必须 re-raise
                await s.retry_single("贵州茅台", context)

    @pytest.mark.asyncio
    async def test_exception_calls_on_card_error(self):
        s = ConcreteStrategy()
        s._last_candidates_df = _make_candidates_df()
        s._last_prefetched = _make_prefetched()
        on_card_error = MagicMock()
        context = {"on_card_error": on_card_error, "data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(s, "_mixin_analyze_single", new=AsyncMock(side_effect=RuntimeError("network down"))),
        ):
            await s.retry_single("贵州茅台", context)

        on_card_error.assert_called_once()  # noqa: weak-assertion params verified below
        assert on_card_error.call_args.args[0] == "贵州茅台"
        assert isinstance(on_card_error.call_args.args[1], str)


# ============================================================================
# analyze_one 的 on_card_error 路径（L608 / L635 / L643）
# 通过 run_ai_analysis 触发
# ============================================================================


class TestAnalyzeOneCardError:
    """analyze_one 内 on_card_error 调用路径（覆盖率补强 L608/L635/L643）。"""

    @pytest.mark.asyncio
    async def test_stale_dp_cancel_flag_no_longer_skips_dispatch(self):
        """D3-02：dp.is_cancelled() 残留标志不再跳过派发（改由 TaskManager 任务身份判定）。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp_with_cache(is_cancelled=True)
        on_card_error = MagicMock()
        context = {"data_processor": dp, "on_card_error": on_card_error}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch.object(
                s,
                "_mixin_analyze_single",
                new=AsyncMock(return_value={"score": 60, "summary": "ok"}),
            ),
        ):
            mock_ai.return_value.is_cloud_available.return_value = True
            result = await s.run_ai_analysis(candidates, context)

        on_card_error.assert_not_called()
        assert result["ai_status"].tolist() == ["analyzed"]

    @pytest.mark.asyncio
    async def test_res_none_calls_on_card_error(self):
        """L635: _mixin_analyze_single 返回 None → on_card_error。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp_with_cache(is_cancelled=False)
        on_card_error = MagicMock()
        context = {"data_processor": dp, "on_card_error": on_card_error, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch.object(s, "_mixin_analyze_single", new=AsyncMock(return_value=None)),
        ):
            mock_ai.return_value.is_cloud_available.return_value = True
            mock_ai.return_value.analyze_stock = AsyncMock()
            await s.run_ai_analysis(candidates, context)

        on_card_error.assert_called_once()  # noqa: weak-assertion params verified below
        assert on_card_error.call_args.args[0] == "测试"

    @pytest.mark.asyncio
    async def test_analyze_single_exception_calls_on_card_error(self):
        """L643: _mixin_analyze_single 抛异常 → on_card_error。"""
        s = ConcreteStrategy()
        dp = _make_mock_dp_with_cache(is_cancelled=False)
        on_card_error = MagicMock()
        context = {"data_processor": dp, "on_card_error": on_card_error, "trade_date": "20240118"}
        candidates = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["测试"], "close": [10.0]})

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch.object(
                s,
                "_mixin_analyze_single",
                new=AsyncMock(side_effect=RuntimeError("ai error")),
            ),
        ):
            mock_ai.return_value.is_cloud_available.return_value = True
            mock_ai.return_value.analyze_stock = AsyncMock()
            await s.run_ai_analysis(candidates, context)

        on_card_error.assert_called_once()  # noqa: weak-assertion params verified below
        assert on_card_error.call_args.args[0] == "测试"
        assert isinstance(on_card_error.call_args.args[1], str)


# ============================================================================
# D04-11: 批次运行态按 batch_id 隔离（并发/交错批次互不覆盖）
# ============================================================================


class TestBatchStateIsolation:
    """D04-11：单例上的批次态（candidates/prefetched/身份/确认）按批次隔离。"""

    @pytest.mark.asyncio
    async def test_concurrent_batches_keep_separate_batch_state(self):
        """两个并发批次各自持有 BatchRunState，后完成者不覆盖前者的候选/预取。"""
        s = ConcreteStrategy()
        df_a = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["甲"], "close": [10.0]})
        df_b = pd.DataFrame({"ts_code": ["000002.SZ"], "name": ["乙"], "close": [20.0]})
        ctx_a = {"data_processor": _make_mock_dp_with_cache()}
        ctx_b = {"data_processor": _make_mock_dp_with_cache()}

        arrived = 0
        both_arrived = asyncio.Event()
        release = asyncio.Event()

        async def _barrier(candidates_df, context, prefetched):
            nonlocal arrived
            arrived += 1
            if arrived == 2:
                both_arrived.set()
            # 两个批次都进入预取 hook 后一起放行，确保预取完成后交错写回各自状态。
            await release.wait()
            return prefetched

        with (
            patch("strategies.ai_mixin.AIService") as mock_ai,
            patch.object(s, "_prefetch_strategy_specific", new=_barrier),
            patch.object(
                s,
                "_mixin_analyze_single",
                new=AsyncMock(return_value={"score": 70, "summary": "ok"}),
            ),
        ):
            mock_ai.return_value.is_cloud_available.return_value = True
            tasks = [
                asyncio.create_task(s.run_ai_analysis(df_a, ctx_a)),
                asyncio.create_task(s.run_ai_analysis(df_b, ctx_b)),
            ]
            await asyncio.wait_for(both_arrived.wait(), timeout=5)
            release.set()
            await asyncio.gather(*tasks)

        batch_a = str(ctx_a["_ai_operation_id"])
        batch_b = str(ctx_b["_ai_operation_id"])
        assert batch_a != batch_b
        state_a = s._batch_states[batch_a]
        state_b = s._batch_states[batch_b]
        assert state_a is not state_b
        assert state_a.candidates_df is not None
        assert state_a.candidates_df["ts_code"].tolist() == ["000001.SZ"]
        assert state_b.candidates_df is not None
        assert state_b.candidates_df["ts_code"].tolist() == ["000002.SZ"]
        assert state_a.prefetched is not state_b.prefetched
        # 后进入的批次为默认（无批次身份）回退对象。
        assert s._latest_batch_id == batch_b

    @pytest.mark.asyncio
    async def test_retry_with_explicit_batch_id_uses_that_batch(self):
        """retry_single 以 context 的批次身份取运行态，不串用最新批次的 prefetched。"""
        from strategies.ai_mixin import BatchRunState

        s = ConcreteStrategy()
        df_old = pd.DataFrame({"ts_code": ["600519.SH"], "name": ["茅台"], "close": [1500.0]})
        df_new = pd.DataFrame({"ts_code": ["000001.SZ"], "name": ["平安"], "close": [10.0]})
        s._remember_batch_state(
            BatchRunState(batch_id="batch-old", candidates_df=df_old, prefetched=_make_prefetched())
        )
        s._remember_batch_state(
            BatchRunState(batch_id="batch-new", candidates_df=df_new, prefetched=_make_prefetched())
        )
        on_result = MagicMock()
        context = {
            "_ai_operation_id": "batch-old",
            "on_result": on_result,
            "data_processor": MagicMock(),
        }

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(
                s,
                "_mixin_analyze_single",
                new=AsyncMock(return_value={"score": 80, "summary": "ok"}),
            ),
        ):
            await s.retry_single("600519.SH", context)

        assert on_result.call_count == 1
        assert on_result.call_args.args[0]["ts_code"] == "600519.SH"

    @pytest.mark.asyncio
    async def test_retry_single_without_name_column_matches_ts_code(self):
        """候选表仅含 ts_code（最小快照/回测）时按 ts_code 定位，不抛 KeyError。"""
        s = ConcreteStrategy()
        s._last_candidates_df = pd.DataFrame({"ts_code": ["600519.SH"], "close": [1500.0]})
        s._last_prefetched = _make_prefetched()
        on_result = MagicMock()
        on_card_error = MagicMock()
        context = {"on_result": on_result, "on_card_error": on_card_error, "data_processor": MagicMock()}

        with (
            patch("strategies.ai_mixin.AIService"),
            patch.object(
                s,
                "_mixin_analyze_single",
                new=AsyncMock(return_value={"score": 80, "summary": "ok"}),
            ),
        ):
            await s.retry_single("600519.SH", context)

        on_card_error.assert_not_called()
        assert on_result.call_count == 1
        assert on_result.call_args.args[0]["ts_code"] == "600519.SH"
