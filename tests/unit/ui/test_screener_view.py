"""ui/views/screener_view.py 纯函数单元测试 (Phase F.3).

声明式重写后 View 层测试聚焦:
- 纯函数辅助 (_format_cell_value / _build_table_data / _parse_num /
  _build_strategy_options / _build_page_size_options / _resolve_group_title /
  _build_strategy_desc) 覆盖
- _format_history_date 已内聚到 VM (A16), 测试见本文件 TestFormatHistoryDate (调用 VM 静态方法)
- _compute_tier_hint 已迁入 VM (R.2.1), 测试见 test_screener_view_model.py
- 声明式契约守护见 test_screener_view_contract.py
- VM 交互 / 流式渲染 / 深度链接 / 模式切换由集成测试 (flet_test_page fixture) 承担,
  声明式组件含 use_state 在无 renderer 下抛 RuntimeError
"""

import asyncio
import datetime
from types import MappingProxyType
from unittest.mock import MagicMock, patch

import flet as ft
import pandas as pd
import pytest

from data.domain_services import compute_ai_attribution_stats, compute_strategy_review_stats
from ui.theme import AppColors
from ui.viewmodels.screener_view_model import ScreenerRow, ScreenerViewModel, StrategyDepRow
from ui.viewmodels.watchlist_view_model import WatchlistMutationResult, WatchlistViewModel
from ui.views.screener_view import (
    _COLUMN_WIDTHS,
    _COVERAGE_GAP_RATIO,
    _HIDDEN_COLS,
    _SECTION_META,
    _build_ai_attribution_section,
    _build_page_size_options,
    _build_review_stats_section,
    _build_strategy_options,
    _build_table_data,
    _ci_text,
    _coverage_gap_pct,
    _execute_add_to_watchlist,
    _format_cell_value,
    _format_pct,
    _parse_num,
    _render_status_message,
    _resolve_group_title,
)

pytestmark = pytest.mark.unit


def _df_rows(df: pd.DataFrame) -> tuple[ScreenerRow, ...]:
    """C2b: 把 DataFrame 转为 locale-neutral current_page_rows (模拟 VM 切片产出)."""
    return tuple(ScreenerRow(values=MappingProxyType(dict(record))) for record in df.to_dict("records"))


class TestFormatCellValue:
    def test_nan_returns_dash(self):
        result = _format_cell_value("close", float("nan"))
        assert result == "-"

    def test_strategy_name_translates(self):
        with patch("ui.views.screener_view.translate_strategy_name", return_value="策略A"):
            with patch("ui.views.screener_view.I18n"):
                result = _format_cell_value("strategy_name", "strategy_a")
                assert result == "策略A"

    def test_date_col_with_datetime(self):
        dt = datetime.date(2024, 1, 15)
        result = _format_cell_value("trade_date", dt)
        assert result == "2024-01-15"

    def test_date_col_with_8digit_string(self):
        result = _format_cell_value("trade_date", "20240115")
        assert result == "2024-01-15"

    def test_date_col_with_non_date_string(self):
        result = _format_cell_value("trade_date", "notadate")
        assert result == "notadate"

    def test_volume_col_uses_wanshou(self):
        # CRITICAL-02: vol(手) 统一经元数据换算 → 万手（与详情框同源）
        with patch("ui.components.unit_format.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key, *a, **kw: key
            result = _format_cell_value("vol", 50_000)
            assert result == "5.0unit_wanshou"

    def test_amount_col_uses_unit_metadata(self):
        # CRITICAL-02: amount(千元) → 亿元（zh 口径；en 为 B，见 test_unit_format.py）
        with patch("ui.components.unit_format.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key, *a, **kw: key
            result = _format_cell_value("amount", 5_000_000)
            assert result == "50.00unit_yi"

    def test_total_mv_col_uses_unit_metadata(self):
        with patch("ui.components.unit_format.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key, *a, **kw: key
            result = _format_cell_value("total_mv", 1_000_000)
            assert result == "100.0unit_yi"

    def test_bool_col_maps_to_yes_no(self):
        with patch("ui.components.unit_format.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key, *a, **kw: key
            assert _format_cell_value("is_tradable", True) == "common_yes"
            assert _format_cell_value("is_tradable", False) == "common_no"

    def test_float_format_two_decimals(self):
        result = _format_cell_value("close", 12.3456)
        assert result == "12.35"

    def test_ts_code_not_formatted(self):
        result = _format_cell_value("ts_code", "000001.SZ")
        assert result == "000001.SZ"

    def test_string_value_returns_str(self):
        result = _format_cell_value("name", "平安银行")
        assert result == "平安银行"

    def test_int_non_volume_returns_str(self):
        # int 值且非 volume 列时跳过 float 格式化，走 str(val)
        result = _format_cell_value("ai_score", 85)
        assert result == "85"

    # --- Task 4.3 (FR-UX-005): 复盘列格式化 ---

    def test_prediction_result_win(self):
        with patch("ui.views.screener_view.I18n.get", return_value="胜") as mock_get:
            result = _format_cell_value("prediction_result", "WIN")
            assert result == "胜"
            mock_get.assert_called_with("prediction_win")

    def test_prediction_result_loss(self):
        with patch("ui.views.screener_view.I18n.get", return_value="负") as mock_get:
            result = _format_cell_value("prediction_result", "LOSS")
            assert result == "负"
            mock_get.assert_called_with("prediction_loss")

    def test_prediction_result_none(self):
        result = _format_cell_value("prediction_result", None)
        assert result == "-"

    def test_prediction_result_unknown(self):
        result = _format_cell_value("prediction_result", "UNKNOWN")
        assert result == "-"

    # --- MAJOR-01: 模型结论枚举呈现（含「模型否决」）---

    def test_conclusion_label_reject_shows_model_rejected(self):
        with patch("ui.views.screener_view.I18n.get", return_value="模型否决") as mock_get:
            result = _format_cell_value("conclusion_label", "reject")
            assert result == "模型否决"
            mock_get.assert_called_with("ai_conclusion_reject")

    def test_conclusion_label_strong_buy(self):
        with patch("ui.views.screener_view.I18n.get", return_value="强烈看多") as mock_get:
            result = _format_cell_value("conclusion_label", "strong_buy")
            assert result == "强烈看多"
            mock_get.assert_called_with("ai_conclusion_strong_buy")

    def test_conclusion_label_none_returns_dash(self):
        assert _format_cell_value("conclusion_label", None) == "-"

    def test_conclusion_label_unknown_returns_dash(self):
        assert _format_cell_value("conclusion_label", "bogus") == "-"

    def test_t1_pct_positive(self):
        result = _format_cell_value("t1_pct", 1.23)
        assert result == "+1.23%"

    def test_t1_pct_negative(self):
        result = _format_cell_value("t1_pct", -1.23)
        assert result == "-1.23%"

    def test_t5_pct_zero(self):
        result = _format_cell_value("t5_pct", 0.0)
        assert result == "0.00%"

    def test_alpha_positive(self):
        result = _format_cell_value("alpha", 5.67)
        assert result == "+5.67%"

    def test_alpha_negative(self):
        result = _format_cell_value("alpha", -5.67)
        assert result == "-5.67%"


class TestHiddenColsContract:
    """Task 4.3 (FR-UX-005): _HIDDEN_COLS 契约守护 - 复盘列可见, params_snapshot 隐藏."""

    def test_prediction_result_visible(self):
        assert "prediction_result" not in _HIDDEN_COLS

    def test_t1_pct_visible(self):
        assert "t1_pct" not in _HIDDEN_COLS

    def test_t5_pct_visible(self):
        assert "t5_pct" not in _HIDDEN_COLS

    def test_params_snapshot_hidden(self):
        assert "params_snapshot" in _HIDDEN_COLS

    def test_t1_price_still_hidden(self):
        assert "t1_price" in _HIDDEN_COLS

    def test_t5_price_still_hidden(self):
        assert "t5_price" in _HIDDEN_COLS

    def test_exec_metadata_cols_hidden(self):
        """CRITICAL-02: 落库的执行期可信度元数据不上表格（经 warnings 横幅呈现）。"""
        assert "exec_warnings" in _HIDDEN_COLS
        assert "filter_attribution" in _HIDDEN_COLS

    def test_is_delisting_hidden(self):
        """G2: 内部退市过滤列（is_st 同组）不得渲染为结果表裸列。"""
        assert "is_delisting" in _HIDDEN_COLS

    def test_stock_agent_call_hidden(self):
        """N13: 结果行程序字段「调用身份字典」是内部元数据, 不得渲染为可排序列."""
        assert "stock_agent_call" in _HIDDEN_COLS


class TestSectionMetaNeutral:
    """CRITICAL-01: 三分区标题中性化 — 分区标题只表达 AI 处理状态, 不作投资判断。

    analyzed(评分>0) 分区原用「AI 推荐」+ SUCCESS 对勾, 会被误读为买入建议;
    现改中性图标/中性色, 投资判断交由每行 ai_score 数值承载 (不依赖分区颜色暗示)。
    """

    def test_recommended_section_uses_neutral_icon_and_color(self):
        meta = {m[3]: m for m in _SECTION_META}
        assert meta["recommended"][0] == "screener_section_recommended"
        assert meta["recommended"][1] != ft.Icons.CHECK_CIRCLE
        # D19-001: 颜色位保存语义属性名, 渲染期解析为当期主题色.
        assert meta["recommended"][2] == "TEXT_SECONDARY"
        assert getattr(AppColors, meta["recommended"][2]) == AppColors.TEXT_SECONDARY
        assert meta["recommended"][2] != "SUCCESS"

    def test_section_order_and_labels_unchanged(self):
        assert [m[0] for m in _SECTION_META] == [
            "screener_section_recommended",
            "screener_section_excluded",
            "screener_section_failed",
        ]
        assert [m[3] for m in _SECTION_META] == ["recommended", "excluded", "failed"]


class TestBuildTableData:
    def _make_vm(self) -> MagicMock:
        """Task 5.1: _build_table_data 需要 vm.get_column_alias 参数。"""
        vm = MagicMock()
        vm.get_column_alias.side_effect = lambda table, col: col
        return vm

    def test_hides_hidden_columns(self):
        df = pd.DataFrame({"symbol": ["s1"], "ts_code": ["000001.SZ"], "name": ["test"]})
        cols, rows = _build_table_data(_df_rows(df), self._make_vm())
        col_ids = [c["id"] for c in cols]
        assert "symbol" not in col_ids
        assert "ts_code" in col_ids
        assert "name" in col_ids

    def test_stock_agent_call_not_projected_but_kept_in_raw(self):
        """N13: 身份字典不进列投影/表头, 但原始行保留（归档/追溯身份不被消费）."""
        identity = {"call_id": "c1", "operation_id": "op1", "ts_code": "000001.SZ"}
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["平安银行"],
                "stock_agent_call": [identity],
            }
        )
        cols, rows = _build_table_data(_df_rows(df), self._make_vm())
        col_ids = [c["id"] for c in cols]
        assert "stock_agent_call" not in col_ids
        assert col_ids == ["ts_code", "name"]
        assert "stock_agent_call" not in rows[0]
        assert rows[0]["name"] == "平安银行"
        # 原始行仍携带身份, 归档/导出不被列投影消费
        assert rows[0]["_raw"]["stock_agent_call"] == identity

    def test_uses_custom_width(self):
        df = pd.DataFrame({"ts_code": ["000001.SZ"]})
        cols, _ = _build_table_data(_df_rows(df), self._make_vm())
        assert cols[0]["width"] == _COLUMN_WIDTHS["ts_code"]

    def test_numeric_flag_only_for_unit_or_pct_columns(self):
        """D3-13: 单位换算列/百分比列标记 numeric，普通文本与纯数值列不标。"""
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ"],
                "name": ["test"],
                "total_mv": [100.0],
                "vol": [10.0],
                "pct_chg": [1.5],
                "close": [10.0],
            }
        )
        cols, _ = _build_table_data(_df_rows(df), self._make_vm())
        flags = {c["id"]: c.get("numeric") for c in cols}
        assert flags["total_mv"] is True
        assert flags["vol"] is True
        assert flags["pct_chg"] is True
        assert flags["close"] is False
        assert flags["name"] is False

    def test_default_width_for_unknown_col(self):
        df = pd.DataFrame({"unknown_col": ["val"]})
        cols, _ = _build_table_data(_df_rows(df), self._make_vm())
        assert cols[0]["width"] == 80

    def test_formats_rows(self):
        df = pd.DataFrame({"name": ["test"], "close": [12.34]})
        _, rows = _build_table_data(_df_rows(df), self._make_vm())
        assert len(rows) == 1
        assert rows[0]["name"] == "test"
        assert rows[0]["close"] == "12.34"

    def test_raw_reference_attached(self):
        """#423: formatted_row 携带 _raw 引用, 指向对应原始行 (含隐藏列)."""
        df = pd.DataFrame(
            {
                "ts_code": ["000001.SZ", "000001.SZ"],
                "name": ["平安银行", "平安银行"],
                "trade_date": ["20260101", "20260102"],  # 隐藏列
                "close": [10.5, 11.0],
            }
        )
        _, rows = _build_table_data(_df_rows(df), self._make_vm())
        assert len(rows) == 2
        # trade_date 在 _HIDDEN_COLS 中: formatted_row 顶层不含 (仅 _raw 携带原始值)
        assert "trade_date" not in rows[0]  # 顶层无 trade_date (验证隐藏)
        # _raw 携带对应原始行 (含隐藏列), 同名多行各自独立
        assert rows[0]["_raw"]["trade_date"] == "20260101"
        assert rows[0]["_raw"]["close"] == 10.5
        assert rows[1]["_raw"]["trade_date"] == "20260102"
        assert rows[1]["_raw"]["close"] == 11.0


class TestParseNum:
    """_parse_num 纯函数测试: 尝试解析数值, 失败时返回原字符串。"""

    def test_valid_int_string(self):
        assert _parse_num("42") == 42.0

    def test_valid_float_string(self):
        assert _parse_num("3.14") == 3.14

    def test_negative_number(self):
        assert _parse_num("-5.5") == -5.5

    def test_int_value_passthrough(self):
        assert _parse_num(10) == 10.0

    def test_float_value_passthrough(self):
        assert _parse_num(2.71) == 2.71

    def test_invalid_string_returns_original(self):
        assert _parse_num("not_a_number") == "not_a_number"

    def test_empty_string_returns_original(self):
        assert _parse_num("") == ""

    def test_none_returns_none(self):
        # None 触发 TypeError → 返回原值 None
        assert _parse_num(None) is None


class TestBuildStrategyOptions:
    """_build_strategy_options 纯函数测试 (D10: 入参由裸 dict 改 StrategyDepRow 行对象)."""

    def test_translates_name_key(self):
        """name_key 经 I18n.get() 即时翻译 (D16: 每次渲染按当前 locale, 无 stale)."""
        with patch("ui.views.screener_view.I18n") as mock_i18n:
            mock_i18n.get.return_value = "价值策略"
            result = _build_strategy_options((StrategyDepRow(key="value", name_key="strategy_value_name"),))
        assert len(result) == 1
        assert result[0].key == "value"
        assert result[0].text == "价值策略"
        mock_i18n.get.assert_called_once_with("strategy_value_name")

    def test_name_key_falls_back_to_key(self):
        """策略无 name_key 时 VM 回退 key 作为 name_key, View 按其翻译。"""
        with patch("ui.views.screener_view.I18n") as mock_i18n:
            mock_i18n.get.return_value = "动量策略"
            result = _build_strategy_options((StrategyDepRow(key="momentum", name_key="momentum"),))
        assert len(result) == 1
        assert result[0].text == "动量策略"

    def test_missing_apis_adds_warning_suffix(self):
        """missing_apis 非空时追加 (!) 标记 (P2-7: ⚠️ → 文本符号)。"""
        with patch("ui.views.screener_view.I18n") as mock_i18n:
            mock_i18n.get.return_value = "北向资金"
            result = _build_strategy_options(
                (StrategyDepRow(key="northbound", name_key="northbound", missing_apis=("api1", "api2")),)
            )
        assert result[0].text is not None
        assert "(!)" in result[0].text

    def test_supports_ai_adds_badge_suffix(self):
        """supports_ai=True 时追加 [AI] 徽章 (AI-05)，且仍经 I18n.get 翻译 name_key。"""
        with patch("ui.views.screener_view.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key: {
                "strategy_ai_active_name": "AI 深度精选",
                "strategy_ai_badge": "AI",
            }.get(key, key)
            result = _build_strategy_options(
                (StrategyDepRow(key="ai", name_key="strategy_ai_active_name", supports_ai=True),)
            )
        assert result[0].text == "AI 深度精选 [AI]"

    def test_ai_badge_and_missing_apis_coexist(self):
        """AI 徽章与 (!) 警告可共存 (AI-05)。"""
        with patch("ui.views.screener_view.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key: {
                "strategy_ai_active_name": "AI 深度精选",
                "strategy_ai_badge": "AI",
            }.get(key, key)
            result = _build_strategy_options(
                (
                    StrategyDepRow(
                        key="ai",
                        name_key="strategy_ai_active_name",
                        supports_ai=True,
                        missing_apis=("api1",),
                    ),
                )
            )
        assert result[0].text == "AI 深度精选 [AI] (!)"

    def test_empty_strategies(self):
        """空策略列表返回空 options。"""
        assert _build_strategy_options(()) == []


class TestBuildPageSizeOptions:
    """_build_page_size_options 纯函数测试。"""

    def test_returns_four_options(self):
        with patch("ui.views.screener_view.I18n") as mock_i18n:
            mock_i18n.get.return_value = "条/页"
            result = _build_page_size_options()
        assert len(result) == 4
        keys = [opt.key for opt in result]
        assert keys == ["10", "20", "50", "100"]


class TestResolveGroupTitle:
    """_resolve_group_title 纯函数测试。"""

    def test_label_key_takes_priority(self):
        with patch("ui.views.screener_view.I18n") as mock_i18n:
            mock_i18n.get.return_value = "自定义标签"
            result = _resolve_group_title("some_group", "label_key_xyz")
        assert result == "自定义标签"
        mock_i18n.get.assert_called_with("label_key_xyz")

    def test_default_group_label(self):
        # DEFAULT_GROUP_LABELS 为 group_name→i18n_key 映射，应通过 I18n.get 渲染
        with (
            patch("ui.theme.DEFAULT_GROUP_LABELS", {"default": "param_group_default"}),
            patch("ui.views.screener_view.I18n") as mock_i18n,
        ):
            mock_i18n.get.return_value = "基础设置"
            result = _resolve_group_title("default", None)
        assert result == "基础设置"
        mock_i18n.get.assert_called_with("param_group_default")

    def test_fallback_to_group_name(self):
        # group_name 不在 DEFAULT_GROUP_LABELS 中时，直接返回 group_name
        with patch("ui.theme.DEFAULT_GROUP_LABELS", {}):
            result = _resolve_group_title("unknown_group", None)
        assert result == "unknown_group"


class TestFormatHistoryDate:
    """ScreenerViewModel._format_history_date 纯函数测试（A16：View 侧重复实现已删除）。"""

    def test_date_object(self):
        dt = datetime.date(2024, 3, 15)
        display, key = ScreenerViewModel._format_history_date(dt)
        assert display == "2024-03-15"
        assert key == "2024-03-15"

    def test_datetime_object(self):
        dt = datetime.datetime(2024, 3, 15, 10, 30)
        display, key = ScreenerViewModel._format_history_date(dt)
        assert display == "2024-03-15"
        assert key == "2024-03-15"

    def test_8digit_string(self):
        display, key = ScreenerViewModel._format_history_date("20240315")
        assert display == "2024-03-15"
        assert key == "20240315"

    def test_non_date_string(self):
        display, key = ScreenerViewModel._format_history_date("notadate")
        assert display == "notadate"
        assert key == "notadate"


# ============================================================================
# R.2.3: _render_status_message helper 单元测试
# 验证 VM 传 i18n key (如 name_key), View 渲染时翻译为当前 locale
# ============================================================================


class TestRenderStatusMessage:
    """R.2.3: _render_status_message 翻译 ``*_key`` 后缀 params 为当前 locale.

    覆盖 None 边界 / 单 *_key 翻译 / 多 *_key / 非 str 跳过 / 非 *_key 保留 / 空 params.
    """

    def test_none_returns_empty(self):
        """msg=None 时返回空字符串."""
        assert _render_status_message(None) == ""

    @patch("ui.views.screener_view.I18n")
    def test_single_key_param_translated(self, mock_i18n):
        """单个 *_key 后缀 param 翻译并替换字段名 (name_key → name)."""
        from ui.viewmodels import Message

        mock_i18n.get.side_effect = lambda key, **kw: f"[T]{key}" if not kw else f"[T]{key}/{kw}"
        msg = Message("screener_running_strategy", {"name_key": "strategy_value_name"})

        _render_status_message(msg)

        # name_key 被翻译为 [T]strategy_value_name, 字段名替换为 name
        mock_i18n.get.assert_any_call("strategy_value_name")
        # 最终 I18n.get 调用应传 name=翻译值 (非 name_key=raw key)
        final_call = mock_i18n.get.call_args_list[-1]
        assert final_call.args == ("screener_running_strategy",)
        assert final_call.kwargs == {"name": "[T]strategy_value_name"}

    @patch("ui.views.screener_view.I18n")
    def test_non_key_params_preserved(self, mock_i18n):
        """非 *_key 后缀 params 保留原样, 不翻译."""
        from ui.viewmodels import Message

        mock_i18n.get.side_effect = lambda key, **kw: f"[T]{key}" if not kw else f"[T]{key}/{kw}"
        msg = Message("screener_done_saved", {"count": 42, "tables": "northbound_data"})

        _render_status_message(msg)

        # 最终调用应保留 count + tables 原值
        final_call = mock_i18n.get.call_args_list[-1]
        assert final_call.args == ("screener_done_saved",)
        assert final_call.kwargs == {"count": 42, "tables": "northbound_data"}

    @patch("ui.views.screener_view.I18n")
    def test_multiple_key_params_translated(self, mock_i18n):
        """多个 *_key 后缀 params 同时翻译 (name_key + provider_key), 并注入非 *_key 普通参数.

        R.3 D5-6: *_key 指向的模板可能自身含占位符 (如 ai_progress_concurrent_info 的
        {concurrency}), 因此子翻译时须注入同级非 *_key 参数 (count) 供模板填充;
        其他 *_key 原始 key 被排除, 不当作占位符值混入.
        """
        from ui.viewmodels import Message

        mock_i18n.get.side_effect = lambda key, **kw: f"[T]{key}"
        msg = Message(
            "test_multi_key",
            {"name_key": "strategy_value_name", "provider_key": "provider_qwen", "count": 5},
        )

        _render_status_message(msg)

        # 每个 *_key 均翻译; 子翻译时注入非 *_key 参数 count (供模板占位符填充)
        mock_i18n.get.assert_any_call("strategy_value_name", count=5)
        mock_i18n.get.assert_any_call("provider_qwen", count=5, name="[T]strategy_value_name")
        final_call = mock_i18n.get.call_args_list[-1]
        assert final_call.args == ("test_multi_key",)
        assert final_call.kwargs == {
            "name": "[T]strategy_value_name",
            "provider": "[T]provider_qwen",
            "count": 5,
        }

    @patch("ui.views.screener_view.I18n")
    def test_key_translation_injects_sibling_params_for_placeholder(self, mock_i18n):
        """R.3 D5-6: 翻译 *_key 指向的模板时注入同级非 *_key 参数, 使占位符可填充.

        覆盖 ai_progress_concurrent_info 场景: VM 透传 msg_key + concurrency,
        View 翻译 msg_key (ai_progress_concurrent_info) 时必须收到 concurrency,
        否则模板内 {concurrency} 会以字面量残留.
        """
        from ui.viewmodels import Message

        mock_i18n.get.side_effect = lambda key, **kw: f"[T]{key}" if not kw else f"[T]{key}/{kw}"
        msg = Message(
            "screener_ai_analyzing",
            {"msg_key": "ai_progress_concurrent_info", "concurrency": 3, "done": 0, "total": 5},
        )

        _render_status_message(msg)

        # msg_key 翻译应注入 concurrency (供 {concurrency} 填充), 但不注入其它 *_key
        mock_i18n.get.assert_any_call("ai_progress_concurrent_info", concurrency=3, done=0, total=5)

    @patch("ui.views.screener_view.I18n")
    def test_non_str_key_param_skipped(self, mock_i18n):
        """*_key 后缀但值非 str 时跳过翻译 (isinstance 守卫)."""
        from ui.viewmodels import Message

        mock_i18n.get.side_effect = lambda key, **kw: f"[T]{key}" if not kw else f"[T]{key}/{kw}"
        # name_key 是 int (异常场景), 不应被翻译
        msg = Message("test_key", {"name_key": 123, "count": 5})

        _render_status_message(msg)

        # name_key 应保留原字段名和值 (因非 str)
        final_call = mock_i18n.get.call_args_list[-1]
        assert final_call.args == ("test_key",)
        assert final_call.kwargs == {"name_key": 123, "count": 5}

    @patch("ui.views.screener_view.I18n")
    def test_empty_params(self, mock_i18n):
        """空 params 的 Message 正常处理."""
        from ui.viewmodels import Message

        mock_i18n.get.return_value = "[T]empty"
        msg = Message("test_empty", {})

        result = _render_status_message(msg)

        assert result == "[T]empty"
        mock_i18n.get.assert_called_once_with("test_empty")

    @patch("ui.views.screener_view.I18n")
    def test_locale_switch_retranslates(self, mock_i18n):
        """R.2.3 核心目标: locale 切换后, 同一 Message 重渲染时用新 locale 翻译 name_key.

        验证: helper 每次调用都重新调 I18n.get(name_key), 不缓存翻译结果.
        """
        from ui.viewmodels import Message

        # 模拟 locale 切换: 第一次 I18n.get(name_key) 返回中文, 第二次返回英文
        translations = iter(["价值策略", "Value Strategy"])
        mock_i18n.get.side_effect = lambda key, **kw: (
            next(translations) if not kw and key == "strategy_value_name" else f"[T]{key}/{kw}"
        )
        msg = Message("screener_running_strategy", {"name_key": "strategy_value_name"})

        # 第一次渲染 (zh_CN locale)
        _render_status_message(msg)
        first_call = mock_i18n.get.call_args_list[-1]
        assert first_call.kwargs == {"name": "价值策略"}

        # 第二次渲染 (en_US locale, 同一 msg)
        _render_status_message(msg)
        second_call = mock_i18n.get.call_args_list[-1]
        assert second_call.kwargs == {"name": "Value Strategy"}, (
            "locale 切换后 helper 必须用新 locale 重新翻译 name_key (R.2.3 核心目标)"
        )


class _FakeAlpha:
    """模拟 MetricStat（含 RV-10 row_n），供覆盖缺口纯函数测试。"""

    def __init__(self, row_n: int, n: int):
        self.row_n = row_n
        self.n = n


class TestCoverageGap:
    """RV-10: 覆盖缺口比率 row_n/(avg_daily_count*n) 与阈值判定（UI 纯函数）。"""

    def test_ratio_below_threshold(self):
        """实际参与率低于 0.8 → 返回比率（触发提示）。"""
        alpha = _FakeAlpha(row_n=12, n=20)
        ratio = _coverage_gap_pct(alpha, avg_daily_count=1.0)
        # noqa: weak-assertion 先显式缩窄 None（下一条强断言覆盖数值；None 时若通过即 TypeError）
        assert ratio is not None  # noqa: weak-assertion 显式 None 缩窄后由下方强断言保证
        assert ratio < _COVERAGE_GAP_RATIO
        assert ratio == pytest.approx(12 / 20)

    def test_ratio_above_threshold(self):
        """实际参与率 >= 0.8 → 返回比率但不低于阈值。"""
        alpha = _FakeAlpha(row_n=17, n=20)
        ratio = _coverage_gap_pct(alpha, avg_daily_count=1.0)
        # noqa: weak-assertion 显式 None 缩窄（下方数值比较需非 None）
        assert ratio is not None  # noqa: weak-assertion None 缩窄供 >= 比较
        assert ratio >= _COVERAGE_GAP_RATIO

    def test_row_n_zero_returns_none(self):
        """row_n=0（无任何有效记录）→ None（R21 缺失不伪装）。"""
        alpha = _FakeAlpha(row_n=0, n=20)
        assert _coverage_gap_pct(alpha, avg_daily_count=1.0) is None

    def test_no_row_n_attribute_returns_none(self):
        """纵深防御：row_n 属性缺失（旧对象）→ None。"""

        class LegacyAlpha:
            n = 20

        assert _coverage_gap_pct(LegacyAlpha(), avg_daily_count=1.0) is None

    def test_avg_daily_count_zero_returns_none(self):
        alpha = _FakeAlpha(row_n=5, n=20)
        assert _coverage_gap_pct(alpha, avg_daily_count=0.0) is None


# ---------------------------------------------------------------------------
# F01-R1: _execute_add_to_watchlist 结果三态分支反馈
# ---------------------------------------------------------------------------


class _FakeWatchlistViewModelForAdd(WatchlistViewModel):
    """仅满足 _execute_add_to_watchlist 调用面的 fake VM（覆盖 __init__，不实例化 CacheManager）。"""

    def __init__(
        self,
        result: WatchlistMutationResult | None = None,
        exc: BaseException | None = None,
    ) -> None:
        self._result = result
        self._exc = exc
        self.calls: list[tuple[str, str]] = []

    async def add_to_watchlist(  # noqa: D102 - 测试替身无需 docstring
        self, ts_code: str, stock_name: str, note: str | None = None
    ) -> WatchlistMutationResult:
        self.calls.append((ts_code, stock_name))
        if self._exc is not None:
            raise self._exc
        assert self._result is not None
        return self._result


class TestExecuteAddToWatchlist:
    """F01-R1: 加入关注按写操作结果三态分支反馈，写失败/刷新失败不得伪装成功."""

    @staticmethod
    def _make_page(toast_calls: list[tuple[str, str]]) -> MagicMock:
        page = MagicMock(name="Page")
        page.toast = MagicMock(name="ToastManager")
        page.toast.show.side_effect = lambda msg, msg_type="info", **kw: toast_calls.append((msg, msg_type))
        return page

    @patch("ui.views.screener_view.I18n")
    def test_applied_shows_success_toast(self, mock_i18n):
        """写入成功且刷新成功 → 成功 toast."""
        mock_i18n.get.side_effect = lambda key, *a, **kw: key
        toast_calls: list[tuple[str, str]] = []
        page = self._make_page(toast_calls)
        wl_vm = _FakeWatchlistViewModelForAdd(result=WatchlistMutationResult("applied"))

        asyncio.run(_execute_add_to_watchlist(wl_vm, page, "000001.SZ", "平安银行"))

        assert wl_vm.calls == [("000001.SZ", "平安银行")]
        assert toast_calls == [("watchlist_added", "success")]

    @patch("ui.views.screener_view.I18n")
    def test_failed_shows_error_toast_not_success(self, mock_i18n):
        """写入失败（VM 返回 failed）→ 失败 toast，不得出现成功提示（F01-R1 核心）."""
        mock_i18n.get.side_effect = lambda key, *a, **kw: key
        toast_calls: list[tuple[str, str]] = []
        page = self._make_page(toast_calls)
        wl_vm = _FakeWatchlistViewModelForAdd(result=WatchlistMutationResult("failed"))

        asyncio.run(_execute_add_to_watchlist(wl_vm, page, "000001.SZ", "平安银行"))

        assert toast_calls == [("watchlist_add_failed", "error")]

    @patch("ui.views.screener_view.I18n")
    def test_applied_refresh_failed_shows_warning(self, mock_i18n):
        """写入成功但刷新失败 → warning（已落库，提示手动刷新），不得伪装成功."""
        mock_i18n.get.side_effect = lambda key, *a, **kw: key
        toast_calls: list[tuple[str, str]] = []
        page = self._make_page(toast_calls)
        wl_vm = _FakeWatchlistViewModelForAdd(result=WatchlistMutationResult("applied_refresh_failed"))

        asyncio.run(_execute_add_to_watchlist(wl_vm, page, "600000.SH", "浦发银行"))

        assert toast_calls == [("watchlist_refresh_failed", "warning")]

    @patch("ui.views.screener_view.I18n")
    def test_vm_exception_shows_error_toast(self, mock_i18n):
        """VM 契约外普通异常 → 失败 toast（不 crash、不伪装成功）."""
        mock_i18n.get.side_effect = lambda key, *a, **kw: key
        toast_calls: list[tuple[str, str]] = []
        page = self._make_page(toast_calls)
        wl_vm = _FakeWatchlistViewModelForAdd(exc=RuntimeError("unexpected vm failure"))

        asyncio.run(_execute_add_to_watchlist(wl_vm, page, "000001.SZ", "平安银行"))

        assert toast_calls == [("watchlist_add_failed", "error")]

    @patch("ui.views.screener_view.I18n")
    def test_cancelled_error_propagates(self, mock_i18n):
        """R2 红线：CancelledError 必须 raise（不吞没）；取消路径不产生任何 toast。"""
        mock_i18n.get.side_effect = lambda key, *a, **kw: key
        toast_calls: list[tuple[str, str]] = []
        page = self._make_page(toast_calls)
        wl_vm = _FakeWatchlistViewModelForAdd(exc=asyncio.CancelledError())

        # R2 红线契约仅验证 CancelledError 类型传播即可，pytest.raises 本身即为强断言；
        # 取消路径无进一步可断言状态（toast 必须为空，见 with 块后的断言）。
        with pytest.raises(asyncio.CancelledError):  # noqa: weak-assertion R2 红线契约仅验证 CancelledError 类型传播，pytest.raises 即为强断言
            asyncio.run(_execute_add_to_watchlist(wl_vm, page, "000001.SZ", "平安银行"))

        assert toast_calls == []

    def test_none_page_does_not_crash(self):
        """page 为 None（无渲染上下文）→ 不崩溃、不显示 toast."""
        wl_vm = _FakeWatchlistViewModelForAdd(result=WatchlistMutationResult("applied"))

        asyncio.run(_execute_add_to_watchlist(wl_vm, None, "000001.SZ", "平安银行"))

        assert wl_vm.calls == [("000001.SZ", "平安银行")]


# ---------------------------------------------------------------------------
# UIR-F09-004: 复盘汇总百分数不再二次放大 100 倍
# 上游全链（DAO t5_pct/alpha → review_stats_service 均值 → View 侧栏）已是百分数/百分点
# ---------------------------------------------------------------------------


def _collect_texts(root: object) -> list[str]:
    """递归收集控件树中所有 ft.Text 的 value（供侧栏文本联合断言）。"""
    texts: list[str] = []
    seen: set[int] = set()

    def visit(node: object) -> None:
        if node is None or id(node) in seen:
            return
        seen.add(id(node))
        if isinstance(node, ft.Text):
            texts.append(node.value)
            return
        if isinstance(node, (list, tuple)):
            for item in node:
                visit(item)
            return
        if isinstance(node, ft.Control):
            for value in vars(node).values():
                visit(value)
            # Flet 1.x 部分控件（Container / ExpansionTile 等）的字段值存于 `_values`
            # 字典而非直接挂在 __dict__；两处都遍历以覆盖 title/subtitle/content/controls。
            inner = vars(node).get("_values")
            if isinstance(inner, dict):
                for value in inner.values():
                    visit(value)

    visit(root)
    return texts


def _joined_texts(control: object) -> str:
    return "\n".join(t for t in _collect_texts(control) if isinstance(t, str))


def _dao_daily_row(
    *,
    strategy: str,
    benchmark: str | None,
    t5_mean: float | None,
    alpha_mean: float | None,
    win: int = 0,
    loss: int = 0,
    has_ai: bool | None = None,
) -> dict:
    """构建一行 DAO 日级聚合（get_strategy_review_stats / get_ai_attribution_stats 形状）。"""
    row: dict = {
        "trade_date": datetime.date(2026, 1, 1),
        "strategy_name": strategy,
        "benchmark_code": benchmark,
        "daily_cnt": 1,
        "t1_mean": 2.0,
        "t1_n": 1,
        "t5_mean": t5_mean,
        "t5_n": (0 if t5_mean is None else 1),
        "alpha_mean": alpha_mean,
        "alpha_n": (0 if alpha_mean is None else 1),
        "win_cnt": win,
        "loss_cnt": loss,
    }
    if has_ai is not None:
        row["has_ai"] = has_ai
    return row


class TestFormatPctUnit:
    """UIR-F09-004: _format_pct 输入已是百分数，不再 ×100。"""

    def test_none_returns_dash(self):
        assert _format_pct(None) == "—"

    def test_zero_not_masked(self):
        """真实 0 显示 0.00%（R21: 不把 0 伪装成缺失，也不省略）。"""
        assert _format_pct(0) == "0.00%"

    def test_negative_keeps_sign(self):
        assert _format_pct(-1.5) == "-1.50%"

    def test_percentage_kept_as_is(self):
        """回归: 旧实现 2.0 → 200.00%；修复后 2.0 → 2.00%。"""
        assert _format_pct(2) == "2.00%"
        assert _format_pct(1.5) == "1.50%"


class TestCiTextUnit:
    """UIR-F09-004: _ci_text 上下界为百分点，不再 ×100。"""

    def test_bounds_as_percentage_points(self):
        assert _ci_text(1, 2) == "[1.00%, 2.00%]"

    def test_none_low_returns_dash(self):
        assert _ci_text(None, 2) == "—"

    def test_none_high_returns_dash(self):
        assert _ci_text(1, None) == "—"


class TestReviewStatsSectionPercentUnits:
    """UIR-F09-004 联合断言: 统计服务 compute_* → View 两个历史侧栏文本单位一致。"""

    def test_strategy_section_keeps_percentage_units(self):
        """Given DAO 日聚合 t5_mean=2 / alpha_mean=1.5；When 构建策略汇总侧栏；
        Then 文本含 2.00%/1.50% 且不含 200.00%/150.00%，win_rate=.6 仍为 60.0%。"""
        df = pd.DataFrame(
            [_dao_daily_row(strategy="s", benchmark="000300.SH", t5_mean=2.0, alpha_mean=1.5, win=6, loss=4)]
        )
        rows = compute_strategy_review_stats(df)
        # 前置: 统计服务未改变量纲（同值透传）
        assert rows[0].t5.mean == pytest.approx(2.0)
        assert rows[0].alpha.mean == pytest.approx(1.5)

        with patch("ui.views.screener_view.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key, **params: key
            joined = _joined_texts(_build_review_stats_section(rows))

        assert "1.50%" in joined  # alpha 百分点
        assert "2.00%" in joined  # t1/t5 百分数
        assert "60.0%" in joined  # win_rate 为分数 → 仍 ×100
        assert "review_stats_t1" in joined  # D3-08: T+1 原始收益行已展示
        assert "review_stats_t1_no_excess" in joined  # D3-08: 明确「未计算 T+1 超额」
        assert "review_stats_no_excess_benchmark" not in joined  # D3-08: T+5 行不再误标缺基准
        assert "150.00%" not in joined
        assert "200.00%" not in joined

    def test_ai_attribution_section_keeps_percentage_units(self):
        """AI 归因侧栏与策略汇总同口径（百分点不再 ×100，win_rate 分数仍 ×100）。"""
        df = pd.DataFrame(
            [
                _dao_daily_row(
                    strategy="s",
                    benchmark="000300.SH",
                    t5_mean=2.0,
                    alpha_mean=1.5,
                    win=6,
                    loss=4,
                    has_ai=True,
                )
            ]
        )
        rows = compute_ai_attribution_stats(df)
        assert rows[0].alpha.mean == pytest.approx(1.5)

        with patch("ui.views.screener_view.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key, **params: key
            joined = _joined_texts(_build_ai_attribution_section(rows))

        assert "1.50%" in joined
        assert "2.00%" in joined
        assert "60.0%" in joined
        assert "review_stats_t1" in joined  # D3-08: T+1 原始收益行已展示
        assert "review_stats_t1_no_excess" in joined  # D3-08: 明确「未计算 T+1 超额」
        assert "review_stats_no_excess_benchmark" not in joined  # D3-08: T+5 行不再误标缺基准
        assert "150.00%" not in joined
        assert "200.00%" not in joined

    def test_strategy_section_none_alpha_shows_dash(self):
        """基准未知组（benchmark_code=None）不渲染 alpha 行（改显示「基准未知」文案），
        但 T+5 仍按百分数渲染；缺失的 alpha 不会被伪装成 0.00%（R21）。"""
        df = pd.DataFrame([_dao_daily_row(strategy="s", benchmark=None, t5_mean=2.0, alpha_mean=None)])
        rows = compute_strategy_review_stats(df)
        assert rows[0].benchmark_known is False
        assert rows[0].alpha.mean is None

        with patch("ui.views.screener_view.I18n") as mock_i18n:
            mock_i18n.get.side_effect = lambda key, **params: key
            joined = _joined_texts(_build_review_stats_section(rows))

        # 基准未知组不渲染 alpha 行，但仍应显示 t5 的百分数
        assert "2.00%" in joined
        assert "0.00%" not in joined
        assert "review_stats_no_excess_benchmark" in joined  # D3-08: 基准未知组保留无超额基准标注
