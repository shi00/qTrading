# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import pytest
import pandas as pd
from unittest.mock import AsyncMock, MagicMock, patch

from data.persistence.quality_gate import QualityGateError, QualityTier
from strategies.ai_strategy import AISelectionStrategy

pytestmark = pytest.mark.unit


def _make_dp(tier=QualityTier.GOLD):
    dp = MagicMock()
    dp._quality_tier = tier
    return dp


class TestAISelectionStrategyQualityGate:
    """P1-001: 验证 @require_quality 装饰器替代手动 _check_tier 调用。"""

    @pytest.mark.asyncio
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_quality_gate_raises_when_tier_below_silver(self, mock_ch):
        """tier=BRONZE 低于 SILVER 要求时，@require_quality 抛 QualityGateError。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        s = AISelectionStrategy()
        context = {"data_processor": _make_dp(tier=QualityTier.BRONZE)}
        with pytest.raises(QualityGateError, match="SILVER|too low"):
            await s.filter(context)

    @pytest.mark.asyncio
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_quality_gate_passes_when_tier_meets_silver(self, mock_ch):
        """tier=SILVER 满足要求时，@require_quality 放行（后续空 context 返回空 df）。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        s = AISelectionStrategy()
        context = {"data_processor": _make_dp(tier=QualityTier.SILVER)}
        result = await s.filter(context)
        assert result.empty


class TestAISelectionStrategyInit:
    @patch("strategies.ai_strategy.ConfigHandler")
    def test_init_does_not_cache_limit(self, mock_ch):
        """MAJOR-04: 候选上限不得缓存在实例上——设置页改动须立即生效、无需重启。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        s = AISelectionStrategy()
        assert not hasattr(s, "limit")

    @patch("strategies.ai_strategy.ConfigHandler")
    def test_required_history_days(self, mock_ch):
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_init_history_years.return_value = 3
        s = AISelectionStrategy()
        assert s.required_history_days == 750


class TestAISelectionStrategyFilter:
    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_none_context(self, mock_ch, mock_ai_cls):
        mock_ch.get_ai_max_candidates.return_value = 10
        s = AISelectionStrategy()
        result = await s.filter({"data_processor": _make_dp()})
        assert result.empty

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_dependencies_unready(self, mock_ch, mock_ai_cls):
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        s = AISelectionStrategy()
        context = {"data_processor": _make_dp()}
        result = await s.filter(context)
        assert result.empty

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_prefilter_reads_limit_fresh_after_config_change(self, mock_ch, mock_ai_cls):
        """MAJOR-04: 构造后配置 10→80，前置粗筛立即用 80（旧实现的实例快照会给出 10）。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        s = AISelectionStrategy()  # 构造时配置为 10（旧实现在此固化）
        mock_ch.get_ai_max_candidates.return_value = 80  # 用户在设置页改动（未重启）

        captured: dict = {}

        async def _fake_run_ai_analysis(candidates, context):
            captured["n"] = len(candidates)
            return candidates

        s.run_ai_analysis = _fake_run_ai_analysis  # type: ignore[method-assign]  # 直接观测粗筛输出行数
        df = pd.DataFrame(
            {
                "ts_code": [f"{i:06d}.SZ" for i in range(100)],
                "pe_ttm": [15.0] * 100,
                "turnover_rate": [float(i) for i in range(100)],
                "list_status": ["L"] * 100,
            }
        )
        context = {"screening_data": df, "fundamental_screening_data": df, "data_processor": _make_dp()}
        result = await s.filter(context)
        assert captured["n"] == 80, "前置粗筛应使用最新配置上限（旧实现会给出 10）"
        assert len(result) == 80

    @pytest.mark.asyncio
    @patch(
        "services.ai_service.scenario_dispatch.resolve_analysis_track",
        new=AsyncMock(return_value=None),
    )
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_api_not_configured(self, mock_ch, mock_ai_cls):
        """Task 3.4: AI 不可用时不再 raise ValueError, 统一返回量化初筛结果.

        ai_mixin.run_ai_analysis 检查 is_cloud_available() 后返回原始 candidates,
        on_progress 提示 "ai_not_configured" (与 ai_mixin 路径统一).
        F04: 批次入口先判轨道, 此处 mock 旧轨放行 (None) 以覆盖旧 guard 分支.
        """
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_ai_instance = MagicMock()
        mock_ai_instance.is_cloud_available.return_value = False
        mock_ai_cls.return_value = mock_ai_instance
        s = AISelectionStrategy()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "pe_ttm": [15.0],
                "turnover_rate": [5.0],
                "list_status": ["L"],
            }
        )
        on_progress = MagicMock()
        context = {
            "screening_data": df,
            "fundamental_screening_data": df,
            "data_processor": _make_dp(),
            "on_progress": on_progress,
        }
        result = await s.filter(context)
        # Task 3.4: 返回量化初筛结果 (不 raise), 与 ai_mixin 路径统一
        assert len(result) == 1
        assert result.iloc[0]["ts_code"] == "000001.SZ"
        # on_progress 提示 "ai_not_configured" (出现在任意一次调用中)
        # D7: progress_callback 透传 Message(key) 而非已翻译字符串, 断言 Message 对象
        from ui.viewmodels import Message

        expected_msg = Message("ai_not_configured")
        messages = [
            (c.args[2] if len(c.args) >= 3 else c.kwargs.get("message", "")) for c in on_progress.call_args_list
        ]
        assert expected_msg in messages, f"ai_not_configured not in on_progress calls: {messages}"

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_empty_data(self, mock_ch, mock_ai_cls):
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_ai_instance = MagicMock()
        mock_ai_instance.is_cloud_available.return_value = True
        mock_ai_cls.return_value = mock_ai_instance
        s = AISelectionStrategy()
        context = {
            "screening_data": pd.DataFrame(),
            "fundamental_screening_data": pd.DataFrame(),
            "data_processor": _make_dp(),
        }
        result = await s.filter(context)
        assert result.empty

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_no_candidates_after_filter(self, mock_ch, mock_ai_cls):
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_ai_instance = MagicMock()
        mock_ai_instance.is_cloud_available.return_value = True
        mock_ai_cls.return_value = mock_ai_instance
        s = AISelectionStrategy()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "pe_ttm": [-5.0],
                "turnover_rate": [0.5],
                "list_status": ["L"],
            }
        )
        context = {
            "screening_data": df,
            "fundamental_screening_data": df,
            "data_processor": _make_dp(),
        }
        result = await s.filter(context)
        assert result.empty

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_with_candidates(self, mock_ch, mock_mixin_ai):
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_mixin_ai.return_value.is_cloud_available.return_value = False
        s = AISelectionStrategy()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["测试"],
                "pe_ttm": [15.0],
                "turnover_rate": [5.0],
                "list_status": ["L"],
                "pct_chg": [2.0],
            }
        )
        context = {
            "screening_data": df,
            "fundamental_screening_data": df,
            "data_processor": _make_dp(),
        }
        result = await s.filter(context)
        assert len(result) == 1

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_legacy_data_key(self, mock_ch, mock_ai_cls):
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_ai_instance = MagicMock()
        mock_ai_instance.is_cloud_available.return_value = True
        mock_ai_cls.return_value = mock_ai_instance
        s = AISelectionStrategy()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "pe_ttm": [-5.0],
                "turnover_rate": [0.5],
                "list_status": ["L"],
            }
        )
        context = {"data": df, "data_processor": _make_dp()}
        result = await s.filter(context)
        assert result.empty

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_filter_does_not_drop_delisted_but_alive_stock(self, mock_ch, mock_ai_cls):
        """DAT-01 (M1): 存活过滤由 DAO PIT 条件承担，策略层不再按当前 list_status 过滤。

        screening_data 中 list_status='D' 但 delist_date 晚于 as_of 的股票（PIT 存活）
        不得被 filter 丢弃，否则回测引入生存者偏差。
        """
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_ai_instance = MagicMock()
        mock_ai_instance.is_cloud_available.return_value = False
        mock_ai_cls.return_value = mock_ai_instance
        s = AISelectionStrategy()
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "600000.SH"],
                "name": ["在市", "已退市但PIT存活"],
                "pe_ttm": [15.0, 20.0],
                "turnover_rate": [5.0, 6.0],
                "list_status": ["L", "D"],
                "pct_chg": [2.0, 3.0],
            }
        )
        context = {
            "screening_data": df,
            "fundamental_screening_data": df,
            "data_processor": _make_dp(),
        }
        result = await s.filter(context)
        assert len(result) == 2, "已退市但 PIT 存活的股票不应被策略层按当前 list_status 丢弃"
        assert {"000001.SZ", "600000.SH"} == set(result["ts_code"])


# --- G2: AISelectionStrategy（pandas/BaseStrategy 路径）退市整理期排除接线（review09-24-dim01-major01 复核） ---


class TestAISelectionStrategyExcludeDelisting:
    """G2: ai_active 与 PolarsBaseStrategy/OversoldStrategy 同源排除退市整理期股票。"""

    @staticmethod
    def _df(is_delisting):
        return pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "600999.SS"],
                "name": ["平安银行", "万科A", "某某退"],
                "pe_ttm": [15.0, 20.0, 8.0],
                "turnover_rate": [5.0, 6.0, 9.0],
                "is_delisting": is_delisting,
                "pct_chg": [2.0, 3.0, -1.0],
            }
        )

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_filter_excludes_delisting_and_reports_warning(self, mock_ch, mock_ai_cls):
        """退市整理期股票（is_delisting=True）必须被 ai_active 排除并经 warnings 上报。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_ai_cls.return_value.is_cloud_available.return_value = False
        s = AISelectionStrategy()
        df = self._df([False, False, True])
        context = {
            "screening_data": df,
            "fundamental_screening_data": df,
            "data_processor": _make_dp(),
        }
        result = await s.filter(context)
        assert "600999.SS" not in result["ts_code"].tolist(), "退市整理期股票必须被 ai_active 排除"
        assert set(result["ts_code"].tolist()) == {"000001.SZ", "000002.SZ"}
        warnings = context.get("warnings", [])
        assert any(m.key == "strategy_excluded_delisting" and m.params == {"count": 1} for m in warnings)

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_filter_without_is_delisting_column_keeps_all(self, mock_ch, mock_ai_cls):
        """无 is_delisting 列（旧数据源/测试构造）时原样返回，保持向后兼容。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_ai_cls.return_value.is_cloud_available.return_value = False
        s = AISelectionStrategy()
        df = self._df([False, False, True]).drop(columns=["is_delisting"])
        context = {
            "screening_data": df,
            "fundamental_screening_data": df,
            "data_processor": _make_dp(),
        }
        result = await s.filter(context)
        assert set(result["ts_code"].tolist()) == {"000001.SZ", "000002.SZ", "600999.SS"}
        assert not any(m.key == "strategy_excluded_delisting" for m in context.get("warnings", []))

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_filter_null_is_delisting_treated_as_non_delisting(self, mock_ch, mock_ai_cls):
        """NULL is_delisting（派生异常）按非退市保留，避免被 ~ 过滤造成静默漏股。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_ai_cls.return_value.is_cloud_available.return_value = False
        s = AISelectionStrategy()
        df = self._df([False, None, True])
        context = {
            "screening_data": df,
            "fundamental_screening_data": df,
            "data_processor": _make_dp(),
        }
        result = await s.filter(context)
        assert "000002.SZ" in result["ts_code"].tolist()
        assert "600999.SS" not in result["ts_code"].tolist()
        warnings = context.get("warnings", [])
        assert any(m.key == "strategy_excluded_delisting" and m.params == {"count": 1} for m in warnings)


class TestAISelectionStrategyExcludeSt:
    """D3-03: ai_active 与 PolarsBaseStrategy 同源排除 ST/*ST（回测/独立调用口径）。"""

    @staticmethod
    def _df(is_st):
        return pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000002.SZ", "600999.SS"],
                "name": ["平安银行", "*ST 某某", "某某股份"],
                "pe_ttm": [15.0, 20.0, 8.0],
                "turnover_rate": [5.0, 6.0, 9.0],
                "is_st": is_st,
                "pct_chg": [2.0, 3.0, -1.0],
            }
        )

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_filter_excludes_st_and_reports_warning(self, mock_ch, mock_ai_cls):
        """is_st=True 的股票必须被 ai_active 排除，并经 warnings 上报排除数量。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_ai_cls.return_value.is_cloud_available.return_value = False
        s = AISelectionStrategy()
        context = {"screening_data": self._df([False, True, False]), "data_processor": _make_dp()}
        result = await s.filter(context)
        assert "000002.SZ" not in result["ts_code"].tolist(), "风险警示股必须被 ai_active 排除"
        assert set(result["ts_code"].tolist()) == {"000001.SZ", "600999.SS"}
        warnings = context.get("warnings", [])
        assert any(m.key == "strategy_excluded_st" and m.params == {"count": 1} for m in warnings)

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_filter_null_is_st_kept_as_unknown(self, mock_ch, mock_ai_cls):
        """NULL is_st 为未知：保留且不计入排除（R21，不得当作非 ST 宣称已判定）。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_ai_cls.return_value.is_cloud_available.return_value = False
        s = AISelectionStrategy()
        context = {"screening_data": self._df([False, None, False]), "data_processor": _make_dp()}
        result = await s.filter(context)
        assert "000002.SZ" in result["ts_code"].tolist()
        assert not any(m.key == "strategy_excluded_st" for m in context.get("warnings", []))

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_filter_without_is_st_column_keeps_all(self, mock_ch, mock_ai_cls):
        """无 is_st 列（旧数据源/测试构造）时原样返回，保持向后兼容。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_ai_cls.return_value.is_cloud_available.return_value = False
        s = AISelectionStrategy()
        df = self._df([False, True, False]).drop(columns=["is_st"])
        context = {"screening_data": df, "data_processor": _make_dp()}
        result = await s.filter(context)
        assert set(result["ts_code"].tolist()) == {"000001.SZ", "000002.SZ", "600999.SS"}
        assert not any(m.key == "strategy_excluded_st" for m in context.get("warnings", []))

    @pytest.mark.asyncio
    @patch("strategies.ai_mixin.AIService")
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_filter_respects_exclude_st_context_override(self, mock_ch, mock_ai_cls):
        """context["exclude_st"]=False（用户关闭）时保留 ST 行。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        mock_ai_cls.return_value.is_cloud_available.return_value = False
        s = AISelectionStrategy()
        context = {
            "screening_data": self._df([False, True, False]),
            "data_processor": _make_dp(),
            "exclude_st": False,
        }
        result = await s.filter(context)
        assert "000002.SZ" in result["ts_code"].tolist()
        assert not any(m.key == "strategy_excluded_st" for m in context.get("warnings", []))


class TestAISelectionStrategyExecutionContext:
    """D04-09/R21: 执行上下文通道（warnings/_empty_reason/_dependency_status）须在入口初始化。"""

    @staticmethod
    def _df() -> pd.DataFrame:
        # 换手率低于门槛 → 前置粗筛为空，filter 在 AI 之前早退（不触发 AI 调用）。
        return pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "pe_ttm": [15.0],
                "turnover_rate": [0.5],
                "list_status": ["L"],
            }
        )

    @pytest.mark.asyncio
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_clean_run_records_empty_warnings(self, mock_ch):
        """干净运行（无告警）后 warnings 必须为 []（已记录无告警），不得缺失为 None。

        None 会落库为 SQL NULL，历史回看渲染为「未记录执行上下文」，把「确实无告警」伪装
        成「未记录」。
        """
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        s = AISelectionStrategy()
        context = {"screening_data": self._df(), "data_processor": _make_dp()}
        result = await s.filter(context)

        assert result.empty
        assert context["warnings"] == []
        assert context["_empty_reason"] == "no_match"
        assert context["_dependency_status"]["status"] == "ready"

    @pytest.mark.asyncio
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_stale_context_channels_are_reset(self, mock_ch):
        """复用带上一策略残留原因的 context 时，入口重置为初始态。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        mock_ch.get_strategy_min_turnover.return_value = 1.0
        s = AISelectionStrategy()
        context = {
            "screening_data": self._df(),
            "data_processor": _make_dp(),
            "_empty_reason": "fundamental_data_missing",
            "warnings": ["stale_warning"],
            "_dependency_status": {"status": "unready", "missing_keys": ["screening_data"]},
        }
        result = await s.filter(context)

        assert result.empty
        assert context["_empty_reason"] == "no_match"
        assert context["warnings"] == []
        assert context["_dependency_status"]["status"] == "ready"

    @pytest.mark.asyncio
    @patch("strategies.ai_strategy.ConfigHandler")
    async def test_unready_records_dependency_status(self, mock_ch):
        """依赖 unready 时 _dependency_status 必须被写入且 missing_keys 可见。"""
        mock_ch.get_ai_max_candidates.return_value = 10
        dep_result = {
            "ready": False,
            "status": "unready",
            "missing_keys": ["screening_data"],
            "missing_tables": ["daily_quotes"],
            "missing_apis": [],
            "empty_keys": [],
        }
        s = AISelectionStrategy()
        context = {"data_processor": _make_dp()}
        with patch.object(s, "check_dependencies", return_value=dep_result):
            result = await s.filter(context)

        assert result.empty
        assert context["_dependency_status"]["status"] == "unready"
        assert context["_dependency_status"]["missing_keys"] == ["screening_data"]
        assert context["warnings"] == []


class TestAISelectionStrategyGetAiContext:
    @patch("strategies.ai_strategy.ConfigHandler")
    def test_get_ai_context(self, mock_ch):
        mock_ch.get_ai_max_candidates.return_value = 10
        s = AISelectionStrategy()
        row = {"turnover_rate": 5.0, "pe_ttm": 15.0, "pct_chg": 2.0}
        result = s.get_ai_context(row)
        assert "5.0" in result
        assert "15.0" in result
