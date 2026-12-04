"""StockDetailDialog 测试（声明式 V1）。

测试策略：
1. 模块级纯函数单测（is_valid_number/format_mv/format_vol/format_amount/
   _format_val/_format_mv/_format_vol/_format_amount/_dialog_size/_build_title/
   _build_content/_load_chart_async）
2. 契约守护测试（grep 命令式禁止模式 = 0 + 验证声明式 API）

声明式组件的渲染逻辑由 Flet 框架保证，不测组件实例化（参考 3.2.1-3.2.7 范式）。
实例方法已转为模块级纯函数，可直接单测。
"""

import contextlib
import typing
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import flet as ft
import flet_charts as fch
import pytest

from data.data_processor import DataProcessor
from ui.components.chart_utils import KlineChartData

pytestmark = pytest.mark.unit


class _TrickyInt(int):
    """int 子类，其 __float__ 抛出 ValueError。

    用于测试 format_mv/vol/amount/_format_val 中的防御性 except 分支：
    is_valid_number 对 int 子类直接返回 True（不调用 float），
    但 format 函数中的 float(val) 会触发 __float__ 从而抛出异常。
    """

    def __float__(self):
        raise ValueError("tricky")


# ---------------------------------------------------------------------------
# 模块级常量
# ---------------------------------------------------------------------------
class TestTushareUnitConstants:
    """Verify Tushare unit conversion constants are exported and correct."""

    def test_mv_unit_is_10000(self):
        from ui.components.stock_detail_dialog import TUSHARE_MV_UNIT

        assert TUSHARE_MV_UNIT == 10000

    def test_amount_unit_is_100000(self):
        from ui.components.stock_detail_dialog import TUSHARE_AMOUNT_UNIT

        assert TUSHARE_AMOUNT_UNIT == 100000


# ---------------------------------------------------------------------------
# 模块级纯函数：is_valid_number
# ---------------------------------------------------------------------------
class TestIsValidNumber:
    """Unit tests for the module-level is_valid_number function."""

    def test_none_returns_false(self):
        from ui.components.stock_detail_dialog import is_valid_number

        assert is_valid_number(None) is False

    def test_float_nan_returns_false(self):
        from ui.components.stock_detail_dialog import is_valid_number

        assert is_valid_number(float("nan")) is False

    def test_decimal_nan_returns_false(self):
        from ui.components.stock_detail_dialog import is_valid_number

        assert is_valid_number(Decimal("nan")) is False

    def test_float_returns_true(self):
        from ui.components.stock_detail_dialog import is_valid_number

        assert is_valid_number(3.14) is True

    def test_int_returns_true(self):
        from ui.components.stock_detail_dialog import is_valid_number

        assert is_valid_number(42) is True

    def test_decimal_returns_true(self):
        from ui.components.stock_detail_dialog import is_valid_number

        assert is_valid_number(Decimal("1.5")) is True

    def test_numeric_string_returns_true(self):
        from ui.components.stock_detail_dialog import is_valid_number

        assert is_valid_number("123") is True

    def test_non_numeric_string_returns_false(self):
        from ui.components.stock_detail_dialog import is_valid_number

        assert is_valid_number("abc") is False

    def test_list_returns_false(self):
        from ui.components.stock_detail_dialog import is_valid_number

        assert is_valid_number([1, 2, 3]) is False

    def test_dict_returns_false(self):
        from ui.components.stock_detail_dialog import is_valid_number

        assert is_valid_number({"v": 1}) is False

    def test_zero_returns_true(self):
        from ui.components.stock_detail_dialog import is_valid_number

        assert is_valid_number(0) is True
        assert is_valid_number(0.0) is True

    def test_negative_returns_true(self):
        from ui.components.stock_detail_dialog import is_valid_number

        assert is_valid_number(-1.5) is True


# ---------------------------------------------------------------------------
# 模块级纯函数：format_mv
# ---------------------------------------------------------------------------
class TestFormatMvPureFunction:
    """Unit tests for the module-level format_mv pure function."""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.unit_format.I18n", self.mock_i18n),
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_none_returns_dash(self):
        from ui.components.stock_detail_dialog import format_mv

        assert format_mv(None) == "-"

    def test_nan_returns_dash(self):
        from ui.components.stock_detail_dialog import format_mv

        assert format_mv(float("nan")) == "-"

    def test_decimal_nan_returns_dash(self):
        from ui.components.stock_detail_dialog import format_mv

        assert format_mv(Decimal("nan")) == "-"

    def test_normal_value_converts_wan_to_yi(self):
        from ui.components.stock_detail_dialog import format_mv

        # 15000 万元 = 1.5 亿
        result = format_mv(15000.0)
        assert result == "1.5unit_yi"

    def test_zero_value_formats_correctly(self):
        from ui.components.stock_detail_dialog import format_mv

        assert format_mv(0.0) == "0.0unit_yi"

    def test_negative_value_formats_correctly(self):
        from ui.components.stock_detail_dialog import format_mv

        result = format_mv(-50000.0)
        assert result == "-5.0unit_yi"

    def test_large_value_formats_correctly(self):
        from ui.components.stock_detail_dialog import format_mv

        # 1_000_000 万元 = 100 亿
        result = format_mv(1_000_000.0)
        assert result == "100.0unit_yi"

    def test_int_input_formats_correctly(self):
        from ui.components.stock_detail_dialog import format_mv

        result = format_mv(500000)
        assert result == "50.0unit_yi"

    def test_decimal_input_formats_correctly(self):
        from ui.components.stock_detail_dialog import format_mv

        result = format_mv(Decimal("250000"))
        assert result == "25.0unit_yi"

    def test_string_invalid_type_returns_dash(self):
        from ui.components.stock_detail_dialog import format_mv

        assert format_mv("invalid") == "-"

    def test_list_invalid_type_returns_dash(self):
        from ui.components.stock_detail_dialog import format_mv

        assert format_mv([1, 2, 3]) == "-"


# ---------------------------------------------------------------------------
# 模块级纯函数：format_vol
# ---------------------------------------------------------------------------
class TestFormatVolPureFunction:
    """Unit tests for the module-level format_vol pure function."""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.unit_format.I18n", self.mock_i18n),
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_none_returns_dash(self):
        from ui.components.stock_detail_dialog import format_vol

        assert format_vol(None) == "-"

    def test_nan_returns_dash(self):
        from ui.components.stock_detail_dialog import format_vol

        assert format_vol(float("nan")) == "-"

    def test_decimal_nan_returns_dash(self):
        from ui.components.stock_detail_dialog import format_vol

        assert format_vol(Decimal("nan")) == "-"

    def test_boundary_value_10000_uses_wanshou(self):
        from ui.components.stock_detail_dialog import format_vol

        # Boundary: 10000 → "1.0万手"
        result = format_vol(10000)
        assert result == "1.0unit_wanshou"

    def test_value_over_10000_uses_wanshou(self):
        from ui.components.stock_detail_dialog import format_vol

        result = format_vol(50000)
        assert result == "5.0unit_wanshou"

    def test_value_under_10000_uses_wanshou(self):
        from ui.components.stock_detail_dialog import format_vol

        # CRITICAL-02: 统一「万手」口径（与结果表表头一致），小额亦按万手 1 位小数
        result = format_vol(5000)
        assert result == "0.5unit_wanshou"

    def test_zero_value_formats_correctly(self):
        from ui.components.stock_detail_dialog import format_vol

        assert format_vol(0.0) == "0.0unit_wanshou"

    def test_negative_value_under_10000_uses_wanshou(self):
        from ui.components.stock_detail_dialog import format_vol

        result = format_vol(-5000)
        assert result == "-0.5unit_wanshou"

    def test_large_value_uses_wanshou(self):
        from ui.components.stock_detail_dialog import format_vol

        result = format_vol(12345678)
        assert result == "1234.6unit_wanshou"

    def test_decimal_input_formats_correctly(self):
        from ui.components.stock_detail_dialog import format_vol

        result = format_vol(Decimal("20000"))
        assert result == "2.0unit_wanshou"

    def test_string_invalid_type_returns_dash(self):
        from ui.components.stock_detail_dialog import format_vol

        assert format_vol("invalid") == "-"

    def test_dict_invalid_type_returns_dash(self):
        from ui.components.stock_detail_dialog import format_vol

        assert format_vol({"v": 1}) == "-"


# ---------------------------------------------------------------------------
# 模块级纯函数：format_amount
# ---------------------------------------------------------------------------
class TestFormatAmountPureFunction:
    """Unit tests for the module-level format_amount pure function."""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.unit_format.I18n", self.mock_i18n),
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_none_returns_dash(self):
        from ui.components.stock_detail_dialog import format_amount

        assert format_amount(None) == "-"

    def test_nan_returns_dash(self):
        from ui.components.stock_detail_dialog import format_amount

        assert format_amount(float("nan")) == "-"

    def test_decimal_nan_returns_dash(self):
        from ui.components.stock_detail_dialog import format_amount

        assert format_amount(Decimal("nan")) == "-"

    def test_normal_value_converts_qianyuan_to_yi(self):
        from ui.components.stock_detail_dialog import format_amount

        # 5_000_000 千元 = 50 亿
        result = format_amount(5_000_000.0)
        assert result == "50.00unit_yi"

    def test_zero_value_formats_correctly(self):
        from ui.components.stock_detail_dialog import format_amount

        assert format_amount(0.0) == "0.00unit_yi"

    def test_negative_value_formats_correctly(self):
        from ui.components.stock_detail_dialog import format_amount

        result = format_amount(-1_000_000.0)
        assert result == "-10.00unit_yi"

    def test_large_value_formats_correctly(self):
        from ui.components.stock_detail_dialog import format_amount

        # 100_000_000 千元 = 1000 亿
        result = format_amount(100_000_000.0)
        assert result == "1000.00unit_yi"

    def test_int_input_formats_correctly(self):
        from ui.components.stock_detail_dialog import format_amount

        result = format_amount(5000000)
        assert result == "50.00unit_yi"

    def test_decimal_input_formats_correctly(self):
        from ui.components.stock_detail_dialog import format_amount

        result = format_amount(Decimal("2500000"))
        assert result == "25.00unit_yi"

    def test_string_invalid_type_returns_dash(self):
        from ui.components.stock_detail_dialog import format_amount

        assert format_amount("invalid") == "-"

    def test_tuple_invalid_type_returns_dash(self):
        from ui.components.stock_detail_dialog import format_amount

        assert format_amount((1, 2)) == "-"


# ---------------------------------------------------------------------------
# 模块级纯函数：_format_val / _format_mv / _format_vol / _format_amount
# （由旧实例方法转换，接收 stock_data dict）
# ---------------------------------------------------------------------------
class TestFormatValModuleFunction:
    """模块级 _format_val(stock_data, key, suffix) 纯函数测试。"""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.stock_detail_dialog.I18n", self.mock_i18n),
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_format_val_none_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_val

        assert _format_val({}, "close") == "-"

    def test_format_val_nan_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_val

        assert _format_val({"close": float("nan")}, "close") == "-"

    def test_format_val_float_with_suffix(self):
        from ui.components.stock_detail_dialog import _format_val

        assert _format_val({"close": 12.34}, "close", "元") == "12.34元"

    def test_format_val_non_numeric_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_val

        assert _format_val({"close": "abc"}, "close") == "-"

    def test_format_val_zero(self):
        from ui.components.stock_detail_dialog import _format_val

        assert _format_val({"close": 0}, "close", "%") == "0.00%"

    def test_format_val_tricky_int_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_val

        assert _format_val({"close": _TrickyInt(5)}, "close") == "-"


class TestFormatMvModuleFunction:
    """模块级 _format_mv(stock_data, key) 纯函数测试。"""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.unit_format.I18n", self.mock_i18n),
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_format_mv_none_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_mv

        assert _format_mv({}, "total_mv") == "-"

    def test_format_mv_nan_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_mv

        assert _format_mv({"total_mv": float("nan")}, "total_mv") == "-"

    def test_format_mv_converts_wan_to_yi(self):
        from ui.components.stock_detail_dialog import _format_mv

        result = _format_mv({"total_mv": 500000}, "total_mv")
        assert "50.0" in result

    def test_format_mv_non_numeric_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_mv

        assert _format_mv({"total_mv": "abc"}, "total_mv") == "-"


class TestFormatVolModuleFunction:
    """模块级 _format_vol(stock_data, key) 纯函数测试。"""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.unit_format.I18n", self.mock_i18n),
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_format_vol_none_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_vol

        assert _format_vol({}, "vol") == "-"

    def test_format_vol_over_10000(self):
        from ui.components.stock_detail_dialog import _format_vol

        result = _format_vol({"vol": 50000}, "vol")
        assert "5.0" in result

    def test_format_vol_under_10000(self):
        from ui.components.stock_detail_dialog import _format_vol

        result = _format_vol({"vol": 5000}, "vol")
        assert "0.5" in result

    def test_format_vol_nan_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_vol

        assert _format_vol({"vol": float("nan")}, "vol") == "-"

    def test_format_vol_exception_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_vol

        assert _format_vol({"vol": "invalid"}, "vol") == "-"


class TestFormatAmountModuleFunction:
    """模块级 _format_amount(stock_data, key) 纯函数测试。"""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.unit_format.I18n", self.mock_i18n),
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_format_amount_none_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_amount

        assert _format_amount({}, "amount") == "-"

    def test_format_amount_converts_qianyuan_to_yi(self):
        from ui.components.stock_detail_dialog import _format_amount

        result = _format_amount({"amount": 5000000}, "amount")
        assert "50.00" in result

    def test_format_amount_nan_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_amount

        assert _format_amount({"amount": float("nan")}, "amount") == "-"

    def test_format_amount_exception_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_amount

        assert _format_amount({"amount": "invalid"}, "amount") == "-"


# ---------------------------------------------------------------------------
# 模块级纯函数：format_mv/vol/amount 防御性 except 分支
# ---------------------------------------------------------------------------
class TestFormatPureFunctionExceptionBranch:
    """覆盖 format_mv/vol/amount 中 except (ValueError, TypeError) 分支。

    使用 _TrickyInt（int 子类，__float__ 抛 ValueError）使 is_valid_number 返回 True
    但 format 函数中的 float(val) 抛异常。
    """

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.unit_format.I18n", self.mock_i18n),
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_format_mv_tricky_int_returns_dash(self):
        from ui.components.stock_detail_dialog import format_mv

        assert format_mv(_TrickyInt(5)) == "-"

    def test_format_vol_tricky_int_returns_dash(self):
        from ui.components.stock_detail_dialog import format_vol

        assert format_vol(_TrickyInt(5)) == "-"

    def test_format_amount_tricky_int_returns_dash(self):
        from ui.components.stock_detail_dialog import format_amount

        assert format_amount(_TrickyInt(5)) == "-"


# ---------------------------------------------------------------------------
# 模块级纯函数：_dialog_size
# ---------------------------------------------------------------------------
class TestDialogSizeFunction:
    """模块级 _dialog_size(page) 纯函数测试。"""

    def test_no_page_returns_default(self):
        from ui.components.stock_detail_dialog import _dialog_size

        w, h = _dialog_size(None)
        assert w == 900
        assert h == 700

    def test_with_page_uses_window_dims(self, mock_page):
        from ui.components.stock_detail_dialog import _dialog_size

        # mock_page.window.width=1200, window.height=800
        # w = min(max(1200-80, 600), 900) = 900
        # h = min(max(800-80, 500), 700) = 700
        w, h = _dialog_size(mock_page)
        assert w == 900
        assert h == 700

    def test_clamps_to_min(self, mock_page):
        from ui.components.stock_detail_dialog import _dialog_size

        mock_page.window.width = 600  # 600-80=520 < 600 → clamp to 600
        mock_page.window.height = 500  # 500-80=420 < 500 → clamp to 500
        w, h = _dialog_size(mock_page)
        assert w == 600
        assert h == 500

    def test_clamps_to_max(self, mock_page):
        from ui.components.stock_detail_dialog import _dialog_size

        mock_page.window.width = 2000  # 2000-80=1920 > 900 → clamp to 900
        mock_page.window.height = 2000  # 2000-80=1920 > 700 → clamp to 700
        w, h = _dialog_size(mock_page)
        assert w == 900
        assert h == 700

    def test_window_none_falls_back(self, mock_page):
        from ui.components.stock_detail_dialog import _dialog_size

        mock_page.window.width = None
        mock_page.window.height = None
        # int(None or 1280) = 1280, int(None or 800) = 800
        w, h = _dialog_size(mock_page)
        assert w == 900  # min(max(1280-80, 600), 900) = 900
        assert h == 700  # min(max(800-80, 500), 700) = 700


# ---------------------------------------------------------------------------
# 模块级纯函数：_build_title
# ---------------------------------------------------------------------------
class TestBuildTitleFunction:
    """模块级 _build_title(stock_data) 纯函数测试。"""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.stock_detail_dialog.I18n", self.mock_i18n),
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_build_title_with_name_and_code(self):
        from ui.components.stock_detail_dialog import _build_title

        title = _build_title({"ts_code": "000001.SZ", "name": "平安银行"})
        assert isinstance(title, ft.Row)
        # 标题应包含名称和代码
        texts = [c for c in title.controls if isinstance(c, ft.Text)]
        assert any("平安银行" in (t.value or "") for t in texts)
        assert any("000001.SZ" in (t.value or "") for t in texts)

    def test_build_title_with_empty_data(self):
        from ui.components.stock_detail_dialog import _build_title

        title = _build_title({})
        assert isinstance(title, ft.Row)


# ---------------------------------------------------------------------------
# 模块级纯函数：_initial_chart_content
# ---------------------------------------------------------------------------
class TestInitialChartContent:
    """模块级 _initial_chart_content() 纯函数测试。"""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.stock_detail_dialog.I18n", self.mock_i18n),
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def test_initial_chart_content_has_progress_ring(self):
        from ui.components.stock_detail_dialog import _initial_chart_content

        content = _initial_chart_content()
        assert isinstance(content, ft.Column)
        # 应包含 ProgressRing 和 Text
        controls = content.controls
        assert any(isinstance(c, ft.ProgressRing) for c in controls)
        assert any(isinstance(c, ft.Text) for c in controls)


# ---------------------------------------------------------------------------
# 模块级纯函数：_build_content（ai_score 解析 + markdown on_tap_link）
# ---------------------------------------------------------------------------
class TestBuildContentFunction:
    """模块级 _build_content(stock_data, chart_content, width, height) 纯函数测试。"""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.stock_detail_dialog.I18n", self.mock_i18n),
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def _build(self, data=None):
        from ui.components.stock_detail_dialog import _build_content, _initial_chart_content

        return _build_content(data or {}, _initial_chart_content(), 900, 700)

    def test_build_content_returns_container(self):
        container = self._build({"ts_code": "000001.SZ"})
        assert isinstance(container, ft.Container)

    def test_ai_score_invalid_string_treated_as_missing(self):
        # ai_score="not_a_number" → is_valid_number=False → score_val=None（徽章不渲染，R21）
        container = self._build({"ai_reason": "test", "ai_score": "not_a_number"})
        assert isinstance(container, ft.Container)

    def test_ai_score_none_with_ai_reason(self):
        # ai_score=None → score_val=None（徽章不渲染；reason 有值 → 区块仍渲染）
        container = self._build({"ai_reason": "test", "ai_score": None})
        assert isinstance(container, ft.Container)

    def test_ai_score_valid_number(self):
        container = self._build({"ai_reason": "test", "ai_score": "85.5"})
        assert isinstance(container, ft.Container)

    def test_ai_score_only_no_reason(self):
        # 仅 ai_score，无 ai_reason
        container = self._build({"ai_score": "90"})
        assert isinstance(container, ft.Container)

    def test_ai_score_int_zero(self):
        container = self._build({"ai_reason": "test", "ai_score": 0})
        assert isinstance(container, ft.Container)

    def test_markdown_controls_have_on_tap_link(self):
        """SEC-010: verify ft.Markdown controls register on_tap_link=safe_open_url."""
        from ui.components._markdown_safe import safe_open_url

        container = self._build({"ai_reason": "test reason", "thinking": "test thinking"})
        found: list = []
        _collect_markdown_controls(container, found)
        assert len(found) >= 2  # ai_reason + thinking markdown
        for md in found:
            assert md.on_tap_link is safe_open_url

    def test_build_content_contains_risk_disclaimer(self):
        """UX-09 / MAJOR-01: 个股详情固定展示投资风险提示（AI 区块下方）。"""
        from ui.i18n import I18n

        container = self._build({"ts_code": "000001.SZ", "ai_reason": "r", "ai_score": "80"})
        texts = _collect_all_texts(container)
        assert I18n.get("risk_disclaimer_notice") in texts

    def test_price_pct_chip_positive_rendered(self):
        """价格区涨跌幅 chip 渲染（_format_pct_change 接入 _build_content 集成路径）。"""
        container = self._build({"ts_code": "000001.SZ", "close": 10.0, "pct_chg": 3.5})
        texts = _collect_all_texts(container)
        assert "+3.50%" in texts

    # --- M-UI-08 R21 缺失值伪装：AI 区块与 list_date 的 NaN/缺失守卫 ---

    def test_ai_score_nan_badge_not_rendered(self):
        """ai_score=NaN → 不渲染评分徽章，缺失不伪装为 "nan" 红标（R21）。"""
        container = self._build({"ai_reason": "r", "ai_score": float("nan")})
        texts = _collect_all_texts(container)
        # AI 区块仍渲染（reason 有值），但评分徽章缺失且无裸露 "nan" 值
        # （精确匹配：避免 detail_sec_financial 等 key 的 "nan" 子串误伤）
        assert "detail_ai_analysis" in texts
        assert not any("detail_ai_score_prefix" in t for t in texts)
        assert "nan" not in [t.strip().lower() for t in texts]

    def test_ai_score_nan_only_no_reason_section_hidden(self):
        """仅 ai_score=NaN 且无 reason → 整个 AI 区块不渲染（R21）。"""
        container = self._build({"ts_code": "000001.SZ", "ai_score": float("nan")})
        texts = _collect_all_texts(container)
        assert "detail_ai_analysis" not in texts
        assert not any("detail_ai_score_prefix" in t for t in texts)

    def test_ai_reason_nan_shows_placeholder_not_nan(self):
        """ai_reason=NaN → Markdown 渲染 i18n 占位，不裸露 "nan"（R21）。"""
        container = self._build({"ai_reason": float("nan"), "ai_score": 85})
        texts = _collect_all_texts(container)
        assert "detail_ai_analysis" in texts  # score 有效 → 区块仍渲染
        assert "nan" not in [t.strip().lower() for t in texts]
        found: list = []
        _collect_markdown_controls(container, found)
        # mock_i18n.get 返回 key 本身：占位 Markdown value 应为 detail_ai_no_analysis
        assert any(md.value == "detail_ai_no_analysis" for md in found)
        assert all(str(md.value).strip().lower() != "nan" for md in found)

    def test_thinking_nan_not_rendered(self):
        """thinking=NaN → 思维链折叠区不渲染（不向 Markdown 传 NaN，R21）。"""
        container = self._build({"ai_reason": "r", "thinking": float("nan")})
        found: list = []
        _collect_markdown_controls(container, found)
        # 仅 ai_reason 一个 Markdown，thinking 的 Markdown 不存在
        assert len(found) == 1

    def test_list_date_nan_shows_dash(self):
        """list_date=NaN → "-"，不裸露 "nan"（R21）。"""
        container = self._build({"ts_code": "000001.SZ", "list_date": float("nan")})
        texts = _collect_all_texts(container)
        assert "nan" not in [t.strip().lower() for t in texts]

    # --- 债务 P3-M12：_build_content 分支回归（可选面板 / column_label_fn / 字段三态） ---

    def _build_full(
        self,
        data: dict | None = None,
        chart_content: ft.Control | None = None,
        width: int = 900,
        height: int = 700,
        column_label_fn=None,
        news_panel=None,
        sentiment_strip=None,
    ):
        from ui.components.stock_detail_dialog import _build_content, _initial_chart_content

        return _build_content(
            data or {},
            chart_content if chart_content is not None else _initial_chart_content(),
            width,
            height,
            column_label_fn=column_label_fn,
            news_panel=news_panel,
            sentiment_strip=sentiment_strip,
        )

    def test_base_sections_without_optional_panels(self):
        """无可选面板时：仅基础分区，chart_content 嵌入首段，AI 区不渲染。"""
        chart = ft.Text("chart_sentinel")
        container = self._build_full({"ts_code": "000001.SZ"}, chart_content=chart)
        assert isinstance(container.content, ft.Column)
        sections = container.content.controls
        assert isinstance(sections[0], ft.Container)
        assert sections[0].content is chart
        texts = _collect_all_texts(container)
        assert "chart_sentinel" in texts
        assert "sentiment_sentinel" not in texts
        assert "news_sentinel" not in texts
        assert "detail_ai_analysis" not in texts

    def test_optional_panels_order_chart_sentiment_then_news_last(self):
        """可选面板：情绪条紧随 K 线之后，新闻面板追加在最后。"""
        chart = ft.Text("chart_sentinel")
        sentiment = ft.Text("sentiment_sentinel")
        news = ft.Text("news_sentinel")
        container = self._build_full({}, chart_content=chart, sentiment_strip=sentiment, news_panel=news)
        assert isinstance(container.content, ft.Column)
        sections = container.content.controls
        assert isinstance(sections[0], ft.Container)
        assert sections[0].content is chart
        assert sections[1] is sentiment
        assert sections[-1] is news
        texts = _collect_all_texts(container)
        assert {"chart_sentinel", "sentiment_sentinel", "news_sentinel"} <= set(texts)

    def test_column_label_fn_applied_to_attribution(self):
        """column_label_fn 有/无两态：归因条件列名分别取别名与裸列名。"""
        raw = {
            "conditions": [{"column": "pe", "operator": "gt", "threshold": 20.0, "actual": 25.0}],
            "rank": None,
        }
        data = {"_filter_attribution": raw}
        bare = self._build_full(data)
        assert any("pe = 25.00" in t for t in _collect_all_texts(bare))

        labeled = self._build_full(data, column_label_fn=lambda col: f"{col} (市盈率)")
        assert any("市盈率 = 25.00" in t for t in _collect_all_texts(labeled))

    def test_complete_fields_render_formatted_values(self):
        """完整字段：各分区命中正确格式化值（无缺失占位）。"""
        data = {
            "ts_code": "000001.SZ",
            "close": 10.5,
            "pct_chg": 3.5,
            "turnover_rate": 2.5,
            "vol": 123456.0,
            "amount": 654321.0,
            "pe_ttm": 12.34,
            "pb": 1.23,
            "ps_ttm": 2.34,
            "dv_ttm": 3.45,
            "total_mv": 1_000_000.0,
            "circ_mv": 800_000.0,
            "roe": 12.3,
            "grossprofit_margin": 45.6,
            "debt_to_assets": 33.3,
            "or_yoy": 8.8,
            "netprofit_yoy": 9.9,
            "industry": "银行",
            "list_date": "19910403",
        }
        texts = _collect_all_texts(self._build_full(data))
        for expected in ("10.50unit_yuan", "+3.50%", "2.50%", "12.30%", "45.60%", "19910403", "银行"):
            assert expected in texts
        assert "-" not in texts

    def test_missing_fields_render_dash_not_zero(self):
        """字段全缺失：各 chip 显示 "-"，不得伪装为 0（R21）。"""
        texts = _collect_all_texts(self._build_full({}))
        assert "-" in texts
        assert "0.00" not in texts

    def test_nan_none_decimal_fields_render_dash(self):
        """NaN / Decimal("NaN") / None 字段均显示 "-"，不裸露 nan/None（R21）。"""
        data = {
            "close": float("nan"),
            "pct_chg": Decimal("NaN"),
            "turnover_rate": None,
            "vol": float("nan"),
            "amount": Decimal("NaN"),
            "pe_ttm": float("nan"),
            "pb": None,
            "ps_ttm": Decimal("NaN"),
            "dv_ttm": float("nan"),
            "total_mv": Decimal("NaN"),
            "circ_mv": None,
            "roe": float("nan"),
            "grossprofit_margin": Decimal("NaN"),
            "debt_to_assets": None,
            "or_yoy": float("nan"),
            "netprofit_yoy": Decimal("NaN"),
            "industry": float("nan"),
            "list_date": float("nan"),
        }
        texts = _collect_all_texts(self._build_full(data))
        assert "-" in texts
        lowered = [t.strip().lower() for t in texts]
        assert "nan" not in lowered
        assert "none" not in lowered

    def test_ai_score_threshold_color_tokens(self):
        """ai_score 分段（≥80 / ≥60 / 其余）分别使用 SUCCESS / WARNING / ERROR token。"""
        from ui.theme import AppColors as RealColors

        for score, token in ((85, RealColors.SUCCESS), (65, RealColors.WARNING), (50, RealColors.ERROR)):
            container = self._build_full({"ai_reason": "r", "ai_score": score})
            badge = _find_container_by_text(container, "detail_ai_score_prefix")
            assert isinstance(badge, ft.Container)
            assert isinstance(badge.content, ft.Text)
            assert badge.content.value == f"detail_ai_score_prefix{float(score)}"
            assert badge.bgcolor == token

    def test_industry_sw_l2_renders_two_chips(self):
        """live 模式含 industry_sw_l2 → 申万二级 + Tushare 行业双芯片。"""
        texts = _collect_all_texts(self._build_full({"industry_sw_l2": "银行", "industry_tushare": float("nan")}))
        assert "detail_industry_sw_l2" in texts
        assert "detail_industry_tushare" in texts
        assert "-" in texts  # Tushare 行业缺失 → "-"

    def test_review_section_rendered_when_review_data_present(self):
        """有复盘数据时渲染复盘区（无数据时为空 Container 已由 TestBuildReviewSection 覆盖）。"""
        texts = _collect_all_texts(self._build_full({"prediction_result": "WIN", "t1_pct": 1.5}))
        assert "review_section_title" in texts

    def test_long_text_arbitrary_chart_and_boundary_size_do_not_raise(self):
        """超长文本 + 任意 chart 控件 + 宽高边界值均不抛异常，尺寸原样落入容器。"""
        chart = ft.Row([ft.Text("x" * 20000)])
        container = self._build_full(
            {"name": "超长" * 5000, "ai_reason": "r" * 10000},
            chart_content=chart,
            width=1,
            height=1,
        )
        assert container.width == 1
        assert container.height == 1
        assert any(control is chart for control in _iter_controls(container))


def _iter_controls(control):
    """递归遍历 content/controls 子控件（测试辅助）。"""
    if control is None:
        return
    yield control
    content = getattr(control, "content", None)
    if content is not None:
        yield from _iter_controls(content)
    children = getattr(control, "controls", None)
    if isinstance(children, list):
        for child in children:
            yield from _iter_controls(child)


def _find_container_by_text(root, prefix):
    """查找 content 文本以 prefix 开头的 Container（测试辅助）。"""
    for control in _iter_controls(root):
        if isinstance(control, ft.Container) and isinstance(control.content, ft.Text):
            if (control.content.value or "").startswith(prefix):
                return control
    return None


def _collect_markdown_controls(control, found):
    """Recursively collect ft.Markdown controls from the flet control tree."""
    if isinstance(control, ft.Markdown):
        found.append(control)
        return
    for attr_name in ("content",):
        child = getattr(control, attr_name, None)
        if child is not None and hasattr(child, "__class__"):
            _collect_markdown_controls(child, found)
    for attr_name in ("controls",):
        children = getattr(control, attr_name, None)
        if isinstance(children, list):
            for child in children:
                if child is not None:
                    _collect_markdown_controls(child, found)


# ---------------------------------------------------------------------------
# 模块级纯函数：_load_chart_async
# ---------------------------------------------------------------------------
class TestLoadChartAsyncFunction:
    """模块级 _load_chart_async(...) 纯函数测试。

    接收 set_chart_state 回调并只提交 (status, payload) 纯数据，可独立单测。
    """

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.stock_detail_dialog.I18n", self.mock_i18n),
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    @pytest.mark.asyncio
    async def test_no_processor_sets_error_state(self):
        from ui.components.stock_detail_dialog import _load_chart_async

        calls: list = []
        await _load_chart_async(None, {}, "000001.SZ", calls.append, lambda: True)
        assert calls == [("error", "detail_err_no_processor")]

    @pytest.mark.asyncio
    async def test_empty_dataframe_sets_no_history_state(self):
        import pandas as pd

        from ui.components.stock_detail_dialog import _load_chart_async

        mock_dp = MagicMock(spec=DataProcessor)
        mock_dp.get_stock_history = AsyncMock(return_value=pd.DataFrame())

        calls: list = []
        await _load_chart_async(mock_dp, {"name": "测试"}, "000001.SZ", calls.append, lambda: True)
        assert calls == [("loading", "detail_loading_history"), ("empty", "detail_no_history")]

    @pytest.mark.asyncio
    async def test_exception_sets_error_state(self):
        from ui.components.stock_detail_dialog import _load_chart_async

        mock_dp = MagicMock(spec=DataProcessor)
        mock_dp.get_stock_history = MagicMock(side_effect=Exception("network error"))

        calls: list = []
        await _load_chart_async(mock_dp, {"name": "测试"}, "000001.SZ", calls.append, lambda: True)
        assert calls[0] == ("loading", "detail_loading_history")
        assert calls[1] == ("error", "detail_err_chart_network")

    @pytest.mark.asyncio
    async def test_success_sets_ready_chart_data(self):
        import pandas as pd

        from ui.components.chart_utils import KlineChartData
        from ui.components.stock_detail_dialog import _load_chart_async

        # 非空 DataFrame，无 vol 列（覆盖添加 vol 列分支）
        df = pd.DataFrame(
            {
                "trade_date": pd.bdate_range("2024-01-02", periods=3),
                "open": [10.0, 11.0, 12.0],
                "high": [10.5, 11.5, 12.5],
                "low": [9.5, 10.5, 11.5],
                "close": [10.2, 11.2, 12.2],
            }
        )

        mock_dp = MagicMock(spec=DataProcessor)
        mock_dp.get_stock_history = AsyncMock(return_value=df)

        calls: list = []
        await _load_chart_async(mock_dp, {"name": "测试股票"}, "000001.SZ", calls.append, lambda: True)

        status, payload = calls[-1]
        assert status == "ready"
        assert isinstance(payload, KlineChartData)
        assert len(payload.spots) == 3
        # vol 全为 0 → 无成交量副图数据
        assert payload.volume_groups == []

    @pytest.mark.asyncio
    async def test_success_with_existing_vol_column(self):
        import pandas as pd

        from ui.components.chart_utils import KlineChartData
        from ui.components.stock_detail_dialog import _load_chart_async

        # 非空 DataFrame，已有 vol 列
        df = pd.DataFrame(
            {
                "trade_date": pd.bdate_range("2024-01-02", periods=2),
                "open": [10.0, 11.0],
                "high": [10.5, 11.5],
                "low": [9.5, 10.5],
                "close": [10.2, 11.2],
                "vol": [100, 200],
            }
        )

        mock_dp = MagicMock(spec=DataProcessor)
        mock_dp.get_stock_history = AsyncMock(return_value=df)

        calls: list = []
        await _load_chart_async(mock_dp, {"name": "测试"}, "000001.SZ", calls.append, lambda: True)

        status, payload = calls[-1]
        assert status == "ready"
        assert isinstance(payload, KlineChartData)
        # vol 列已存在，不应被覆盖
        assert list(df["vol"]) == [100, 200]
        # 成交量副图数据应存在
        assert len(payload.volume_groups) == 2

    @pytest.mark.asyncio
    async def test_success_labels_qfq_when_adj_factor_present(self):
        """D5-01: adj_factor 有效时图表标注「前复权」。"""
        import pandas as pd

        from ui.components.chart_utils import KlineChartData
        from ui.components.stock_detail_dialog import _load_chart_async

        df = pd.DataFrame(
            {
                "trade_date": pd.bdate_range("2024-01-02", periods=2),
                "open": [10.0, 11.0],
                "high": [10.5, 11.5],
                "low": [9.5, 10.5],
                "close": [10.2, 11.2],
                "vol": [100, 200],
                "adj_factor": [1.0, 2.0],
            }
        )
        mock_dp = MagicMock(spec=DataProcessor)
        mock_dp.get_stock_history = AsyncMock(return_value=df)

        calls: list = []
        await _load_chart_async(mock_dp, {"name": "测试"}, "000001.SZ", calls.append, lambda: True)

        status, payload = calls[-1]
        assert status == "ready"
        assert isinstance(payload, KlineChartData)
        assert payload.adjustment == "qfq"

    @pytest.mark.asyncio
    async def test_success_labels_unadjusted_when_adj_factor_missing(self):
        """D5-01 + R21: adj_factor 缺失时显式标注「未复权（复权因子缺失）」。"""
        import pandas as pd

        from ui.components.chart_utils import KlineChartData
        from ui.components.stock_detail_dialog import _load_chart_async

        df = pd.DataFrame(
            {
                "trade_date": pd.bdate_range("2024-01-02", periods=2),
                "open": [10.0, 11.0],
                "high": [10.5, 11.5],
                "low": [9.5, 10.5],
                "close": [10.2, 11.2],
                "vol": [100, 200],
            }
        )
        mock_dp = MagicMock(spec=DataProcessor)
        mock_dp.get_stock_history = AsyncMock(return_value=df)

        calls: list = []
        await _load_chart_async(mock_dp, {"name": "测试"}, "000001.SZ", calls.append, lambda: True)

        status, payload = calls[-1]
        assert status == "ready"
        assert isinstance(payload, KlineChartData)
        assert payload.adjustment == "none"

    @pytest.mark.asyncio
    async def test_is_valid_false_discards_all_writes(self):
        """is_valid 始终 False（组件已卸载 / 代次失效）时不写入任何 chart 状态。"""
        from ui.components.stock_detail_dialog import _load_chart_async

        mock_dp = MagicMock(spec=DataProcessor)
        mock_dp.get_stock_history = AsyncMock(return_value=MagicMock())

        calls: list = []
        await _load_chart_async(mock_dp, {"name": "测试"}, "000001.SZ", calls.append, lambda: False)
        assert calls == []

    @pytest.mark.asyncio
    async def test_is_valid_false_after_fetch_discards_late_chart(self):
        """await 取数期间代次失效：loading 已写，迟到图表结果被丢弃（F05 核心）。"""
        import pandas as pd

        from ui.components.stock_detail_dialog import _load_chart_async

        df = pd.DataFrame(
            {
                "trade_date": pd.bdate_range("2024-01-02", periods=2),
                "open": [10.0, 11.0],
                "high": [10.5, 11.5],
                "low": [9.5, 10.5],
                "close": [10.2, 11.2],
            }
        )
        mock_dp = MagicMock(spec=DataProcessor)
        mock_dp.get_stock_history = AsyncMock(return_value=df)

        state = {"valid": True}

        def _is_valid() -> bool:
            return state["valid"]

        calls: list = []

        def _record(chart_state):
            calls.append(chart_state)
            # 首次写入（loading，在 await 之前）后模拟卸载，令迟到图表结果失效
            state["valid"] = False

        await _load_chart_async(mock_dp, {"name": "测试"}, "000001.SZ", _record, _is_valid)

        # 仅 loading 写入；K 线图结果被丢弃
        assert calls == [("loading", "detail_loading_history")]

    @pytest.mark.asyncio
    async def test_is_valid_true_commits_chart(self):
        """is_valid 恒 True（代次有效）时正常提交 chart（回归保护）。"""
        import pandas as pd

        from ui.components.chart_utils import KlineChartData
        from ui.components.stock_detail_dialog import _load_chart_async

        df = pd.DataFrame(
            {
                "trade_date": pd.bdate_range("2024-01-02", periods=2),
                "open": [10.0, 11.0],
                "high": [10.5, 11.5],
                "low": [9.5, 10.5],
                "close": [10.2, 11.2],
            }
        )
        mock_dp = MagicMock(spec=DataProcessor)
        mock_dp.get_stock_history = AsyncMock(return_value=df)

        calls: list = []
        await _load_chart_async(mock_dp, {"name": "测试"}, "000001.SZ", calls.append, lambda: True)
        assert calls[-1][0] == "ready"
        assert isinstance(calls[-1][1], KlineChartData)


# ---------------------------------------------------------------------------
# P2-05: K 线纯数据状态 → 渲染期控件树（切主题/语言即时重建）
# ---------------------------------------------------------------------------
def _make_kline_data(*, with_volume: bool = True, adjustment: str = "qfq") -> KlineChartData:
    """构造最小 KlineChartData（spot0 涨 / spot1 跌，成交量柱颜色为旧主题烘焙值）。"""
    spots = [
        fch.CandlestickChartSpot(x=0.0, open=10.0, high=11.0, low=9.5, close=10.8),
        fch.CandlestickChartSpot(x=1.0, open=11.0, high=11.5, low=10.0, close=10.2),
    ]
    volume_groups = (
        [
            fch.BarChartGroup(x=0, rods=[fch.BarChartRod(from_y=0, to_y=100, color="#baked")]),
            fch.BarChartGroup(x=1, rods=[fch.BarChartRod(from_y=0, to_y=200, color="#baked")]),
        ]
        if with_volume
        else []
    )
    return KlineChartData(
        spots=spots,
        volume_groups=volume_groups,
        date_labels=[],
        min_x=0.0,
        max_x=1.0,
        min_y=9.0,
        max_y=12.0,
        max_volume=200.0,
        adjustment=adjustment,
    )


class TestRenderChartState:
    """_render_chart_state 三态 + ready 控件树（i18n 文案/主题色在渲染期解析）。"""

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("ui.components.stock_detail_dialog.I18n", self.mock_i18n))
            stack.enter_context(patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac))
            yield

    def test_loading_default_key(self):
        from ui.components.stock_detail_dialog import _render_chart_state

        content = _render_chart_state(("loading", None))
        assert isinstance(content, ft.Column)
        assert any(isinstance(c, ft.ProgressRing) for c in content.controls)
        assert "detail_loading_chart" in _collect_all_texts(content)

    def test_loading_with_history_key(self):
        from ui.components.stock_detail_dialog import _render_chart_state

        content = _render_chart_state(("loading", "detail_loading_history"))
        assert "detail_loading_history" in _collect_all_texts(content)

    def test_empty_renders_hint_text(self):
        from ui.components.stock_detail_dialog import _render_chart_state

        content = _render_chart_state(("empty", "detail_no_history"))
        assert isinstance(content, ft.Text)
        assert content.value == "detail_no_history"
        assert content.color == self.mock_ac.TEXT_HINT

    def test_error_renders_error_text(self):
        from ui.components.stock_detail_dialog import _render_chart_state

        content = _render_chart_state(("error", "detail_err_chart_network"))
        assert isinstance(content, ft.Text)
        assert content.value == "detail_err_chart_network"
        assert content.color == self.mock_ac.ERROR

    def test_ready_builds_full_chart_tree(self):
        from ui.components.stock_detail_dialog import _render_chart_state

        content = _render_chart_state(("ready", _make_kline_data()))
        assert isinstance(content, ft.Column)
        chart = next((c for c in content.controls if isinstance(c, fch.CandlestickChart)), None)
        assert chart is not None
        assert len(chart.spots) == 2
        bar = next((c for c in content.controls if isinstance(c, fch.BarChart)), None)
        assert bar is not None
        assert len(bar.groups) == 2
        texts = _collect_all_texts(content)
        assert "detail_kline_rise" in texts
        assert "detail_kline_fall" in texts
        assert "detail_kline_qfq" in texts

    def test_ready_without_volume_has_no_bar_chart(self):
        from ui.components.stock_detail_dialog import _render_chart_state

        content = _render_chart_state(("ready", _make_kline_data(with_volume=False)))
        assert isinstance(content, ft.Column)
        assert not any(isinstance(c, fch.BarChart) for c in content.controls)

    def test_ready_unadjusted_label(self):
        from ui.components.stock_detail_dialog import _render_chart_state

        content = _render_chart_state(("ready", _make_kline_data(adjustment="none")))
        assert "detail_kline_unadjusted_missing_adj" in _collect_all_texts(content)

    def test_volume_rods_recolored_by_current_theme(self):
        """切主题后按 spots 涨跌方向用当前 token 重着色，且不就地修改纯数据。"""
        from ui.components.stock_detail_dialog import _themed_volume_groups

        data = _make_kline_data()
        self.mock_ac.UP_RED = "#111111"
        self.mock_ac.DOWN_GREEN = "#222222"

        groups = _themed_volume_groups(data)
        assert groups[0].rods[0].color == "#111111"  # spot0 close >= open
        assert groups[1].rods[0].color == "#222222"  # spot1 close < open
        # 纯数据保持烘焙值不变（主题切换靠重建，而非改写 state）
        assert data.volume_groups[0].rods[0].color == "#baked"

        self.mock_ac.UP_RED = "#333333"
        assert _themed_volume_groups(data)[0].rods[0].color == "#333333"


class TestChartStateRerender:
    """P2-05: state 只存纯数据；切主题/语言时图表控件树按新 token/文案重建。"""

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n_state, mock_app_colors_state, monkeypatch):
        self.i18n_state = mock_i18n_state
        self.theme_state = mock_app_colors_state
        mock_i18n = MagicMock()
        mock_i18n.get.side_effect = lambda key, *a, **kw: key
        monkeypatch.setattr("ui.components.stock_detail_dialog.I18n", mock_i18n)

    @staticmethod
    def _find_chart(root):
        return next((c for c in _iter_controls(root) if isinstance(c, fch.CandlestickChart)), None)

    def test_chart_controls_rebuilt_on_theme_and_locale_change(self):
        import pandas as pd

        from tests.unit.ui.component_renderer import FakePage, make_component, render_once, run_mount_effects
        from ui.components import stock_detail_dialog as mod

        df = pd.DataFrame(
            {
                "trade_date": pd.bdate_range("2024-01-02", periods=2),
                "open": [10.0, 11.0],
                "high": [10.5, 11.5],
                "low": [9.5, 10.5],
                "close": [10.2, 11.2],
                "vol": [100, 200],
            }
        )
        data_processor = MagicMock()
        data_processor.get_stock_history = AsyncMock(return_value=df)

        component = make_component(
            mod.StockDetailDialog,
            stock_data={"ts_code": "000001.SZ", "name": "测试"},
            data_processor=data_processor,
            page=None,
            open_state=True,
            on_close=MagicMock(),
        )
        page = FakePage()
        run_mount_effects(component, page=page)
        render_once(component)

        chart_ready = self._find_chart(page._dialogs.controls[-1])
        assert isinstance(chart_ready, fch.CandlestickChart)

        # 依赖未变 → memo 命中，返回同一控件对象
        render_once(component)
        assert self._find_chart(page._dialogs.controls[-1]) is chart_ready

        # 切主题 → 按新 token 重建
        self.theme_state.theme_name = "light"
        render_once(component)
        chart_after_theme = self._find_chart(page._dialogs.controls[-1])
        assert isinstance(chart_after_theme, fch.CandlestickChart)
        assert chart_after_theme is not chart_ready

        # 切语言 → 再次重建
        self.i18n_state.locale = "en_US"
        render_once(component)
        chart_after_locale = self._find_chart(page._dialogs.controls[-1])
        assert isinstance(chart_after_locale, fch.CandlestickChart)
        assert chart_after_locale is not chart_after_theme


# ---------------------------------------------------------------------------
# 契约守护测试：声明式组件禁止命令式模式
# ---------------------------------------------------------------------------
class TestStockDetailDialogContract:
    """契约守护测试：声明式组件禁止命令式模式。"""

    def test_no_imperative_patterns(self) -> None:
        """grep 命令式禁止模式 = 0（did_mount/will_unmount/refresh_locale/.update()/class X(ft.AlertDialog)/PageRefMixin/update_data/load_chart）。"""
        from pathlib import Path

        dialog_path = Path(__file__).parent.parent.parent.parent / "ui" / "components" / "stock_detail_dialog.py"
        content = dialog_path.read_text(encoding="utf-8")

        forbidden_patterns = [
            "def did_mount",
            "def will_unmount",
            "def refresh_locale",
            "self.update()",
            "class StockDetailDialog(ft.AlertDialog)",
            "class StockDetailDialog(ft.Container)",
            "class StockDetailDialog(ft.UserControl)",
            "PageRefMixin",
            "def update_data",
            "def load_chart",
            "page.show_dialog",
            "page.pop_dialog",
        ]
        for pattern in forbidden_patterns:
            assert pattern not in content, f"禁止命令式模式: {pattern}"

    def test_is_declarative_component(self) -> None:
        """验证是 @ft.component 声明式组件。"""
        from pathlib import Path

        dialog_path = Path(__file__).parent.parent.parent.parent / "ui" / "components" / "stock_detail_dialog.py"
        content = dialog_path.read_text(encoding="utf-8")

        assert "@ft.component" in content
        assert "def StockDetailDialog(" in content

    def test_uses_i18n_observable_state(self) -> None:
        """验证通过 ft.use_state(get_observable_state) 订阅 i18n 自动重渲染。"""
        from pathlib import Path

        dialog_path = Path(__file__).parent.parent.parent.parent / "ui" / "components" / "stock_detail_dialog.py"
        content = dialog_path.read_text(encoding="utf-8")

        assert "ft.use_state(get_observable_state)" in content

    def test_uses_use_dialog(self) -> None:
        """验证通过 ft.use_dialog 自动挂载/卸载 dialog。"""
        from pathlib import Path

        dialog_path = Path(__file__).parent.parent.parent.parent / "ui" / "components" / "stock_detail_dialog.py"
        content = dialog_path.read_text(encoding="utf-8")

        assert "ft.use_dialog(" in content

    def test_uses_use_effect_for_chart_loading(self) -> None:
        """验证通过 ft.use_effect 异步加载 K 线图。"""
        from pathlib import Path

        dialog_path = Path(__file__).parent.parent.parent.parent / "ui" / "components" / "stock_detail_dialog.py"
        content = dialog_path.read_text(encoding="utf-8")

        assert "ft.use_effect(" in content

    def test_pure_functions_preserved(self) -> None:
        """验证单位/数值纯函数经 ui/components/unit_format.py 承载并从本模块 re-export。

        CRITICAL-02: 换算提升为 UI 层共用模块（结果表与详情框共用单一数据源）。
        """
        from pathlib import Path

        comp_dir = Path(__file__).parent.parent.parent.parent / "ui" / "components"
        dialog_content = (comp_dir / "stock_detail_dialog.py").read_text(encoding="utf-8")
        unit_content = (comp_dir / "unit_format.py").read_text(encoding="utf-8")

        # 纯函数定义落在共用模块
        assert "def is_valid_number(" in unit_content
        assert "def format_mv(" in unit_content
        assert "def format_vol(" in unit_content
        assert "def format_amount(" in unit_content
        # 本模块 re-export（外部/测试经 stock_detail_dialog 引用）
        assert "from ui.components.unit_format import" in dialog_content
        # 常量
        assert "TUSHARE_MV_UNIT" in unit_content
        assert "TUSHARE_AMOUNT_UNIT" in unit_content

    def test_alert_dialog_modal_is_false(self) -> None:
        """契约：AlertDialog.modal=False，允许外部点击关闭（P3-UI-Source-Bugs-5）。"""
        from pathlib import Path

        dialog_path = Path(__file__).parent.parent.parent.parent / "ui" / "components" / "stock_detail_dialog.py"
        content = dialog_path.read_text(encoding="utf-8")

        assert "modal=False" in content
        assert "modal=True" not in content

    def test_alert_dialog_on_dismiss_registered(self) -> None:
        """契约：AlertDialog 注册 on_dismiss=_close，外部点击关闭时同步状态（P3-UI-Source-Bugs-5）。"""
        from pathlib import Path

        dialog_path = Path(__file__).parent.parent.parent.parent / "ui" / "components" / "stock_detail_dialog.py"
        content = dialog_path.read_text(encoding="utf-8")

        assert "on_dismiss=_close" in content


# ---------------------------------------------------------------------------
# 组件运行时测试：AlertDialog modal=False + on_dismiss 回调
# ---------------------------------------------------------------------------
class TestStockDetailDialogComponent:
    """StockDetailDialog 组件运行时测试（声明式 V1，P3-UI-Source-Bugs-5）。

    验证 AlertDialog 的 modal 属性和 on_dismiss 回调正确注册：
    - ``dialog.modal is False``
    - 调用 ``dialog.on_dismiss(...)`` 触发 ``set_open(False)`` + ``on_close()``
    """

    def test_dialog_modal_is_false_at_runtime(self, mock_i18n_state, mock_app_colors_state, monkeypatch):
        """挂载后 dialog.modal is False。"""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )
        from ui.components import stock_detail_dialog as mod

        mock_i18n = MagicMock()
        mock_i18n.get.side_effect = lambda key, *a, **kw: key
        monkeypatch.setattr(mod, "I18n", mock_i18n)

        component = make_component(
            mod.StockDetailDialog,
            stock_data={"ts_code": "000001.SZ", "name": "测试"},
            data_processor=None,
            page=None,
            open_state=True,
            on_close=MagicMock(),
        )
        page = FakePage()
        run_mount_effects(component, page=page)
        render_once(component)

        # 从 page._dialogs 找到 AlertDialog
        dialog = page._dialogs.controls[-1]
        assert isinstance(dialog, ft.AlertDialog)
        assert dialog.modal is False

    def test_on_dismiss_invokes_on_close(self, mock_i18n_state, mock_app_colors_state, monkeypatch):
        """调用 dialog.on_dismiss 触发 on_close 回调（同步关闭状态）。"""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )
        from ui.components import stock_detail_dialog as mod

        mock_i18n = MagicMock()
        mock_i18n.get.side_effect = lambda key, *a, **kw: key
        monkeypatch.setattr(mod, "I18n", mock_i18n)

        on_close = MagicMock()
        component = make_component(
            mod.StockDetailDialog,
            stock_data={"ts_code": "000001.SZ", "name": "测试"},
            data_processor=None,
            page=None,
            open_state=True,
            on_close=on_close,
        )
        page = FakePage()
        run_mount_effects(component, page=page)
        render_once(component)

        dialog = page._dialogs.controls[-1]
        # on_dismiss 类型为 Optional[ControlEventHandler]，测试上下文保证非 None
        assert callable(dialog.on_dismiss)
        dialog.on_dismiss(None)
        on_close.assert_called_once_with()

    def test_on_dismiss_invokes_sentiment_cancel(self, mock_i18n_state, mock_app_colors_state, monkeypatch):
        """UIR-F10-003: 关闭详情时调用 sentiment_on_cancel 取消在途情绪任务（双任务槽）。"""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )
        from ui.components import stock_detail_dialog as mod

        mock_i18n = MagicMock()
        mock_i18n.get.side_effect = lambda key, *a, **kw: key
        monkeypatch.setattr(mod, "I18n", mock_i18n)

        sentiment_on_cancel = MagicMock()
        component = make_component(
            mod.StockDetailDialog,
            stock_data={"ts_code": "000001.SZ", "name": "测试"},
            data_processor=None,
            page=None,
            open_state=True,
            on_close=MagicMock(),
            sentiment_on_cancel=sentiment_on_cancel,
        )
        page = FakePage()
        run_mount_effects(component, page=page)
        render_once(component)

        dialog = page._dialogs.controls[-1]
        assert callable(dialog.on_dismiss)
        dialog.on_dismiss(None)
        sentiment_on_cancel.assert_called_once_with()


# ---------------------------------------------------------------------------
# N15: 从详情发起研究后收起详情弹窗
# ---------------------------------------------------------------------------
class TestResearchActionClosesDialog:
    """N15: 详情内「发起研究」→ 先转发回执数据，再收起详情（避免两层观察界面叠加）。

    回执路径不变：``on_start_research`` 仍收到原始 stock_data，且仅调用一次；
    收尾复用既有 ``_close`` 路径（取消在途新闻/情绪任务 + 通知消费方清空详情）。
    """

    @staticmethod
    def _research_button(dialog: ft.AlertDialog) -> ft.TextButton:
        buttons = [
            action
            for action in (dialog.actions or [])
            if isinstance(action, ft.TextButton) and action.icon == ft.Icons.SCIENCE_OUTLINED
        ]
        assert len(buttons) == 1, "详情弹窗应渲染唯一「发起研究」按钮"
        return buttons[0]

    def test_research_action_forwards_then_closes(self, mock_i18n_state, mock_app_colors_state, monkeypatch):
        """点击发起研究 → 转发同一份数据 → 收起详情（含取消在途任务）。"""
        from tests.unit.ui.component_renderer import (
            FakePage,
            make_component,
            render_once,
            run_mount_effects,
        )
        from ui.components import stock_detail_dialog as mod

        mock_i18n = MagicMock()
        mock_i18n.get.side_effect = lambda key, *a, **kw: key
        monkeypatch.setattr(mod, "I18n", mock_i18n)

        order: list[str] = []
        stock_data = {"ts_code": "000001.SZ", "name": "测试"}
        on_start_research = MagicMock(side_effect=lambda _data: order.append("research"))
        on_close = MagicMock(side_effect=lambda: order.append("close"))
        news_on_cancel = MagicMock()
        sentiment_on_cancel = MagicMock()

        component = make_component(
            mod.StockDetailDialog,
            stock_data=stock_data,
            data_processor=None,
            page=None,
            open_state=True,
            on_close=on_close,
            on_start_research=on_start_research,
            news_on_cancel=news_on_cancel,
            sentiment_on_cancel=sentiment_on_cancel,
        )
        page = FakePage()
        run_mount_effects(component, page=page)
        render_once(component)

        dialog = page._dialogs.controls[-1]
        button = self._research_button(dialog)
        assert callable(button.on_click)
        on_click = typing.cast(typing.Any, button.on_click)
        on_click(None)
        # 重复点击（同帧）不得重复准备草稿、不得重复关闭
        on_click(None)

        # 回执路径不变：同一份数据、仅一次、先于关闭
        on_start_research.assert_called_once_with(stock_data)
        assert order == ["research", "close"]
        # 收起走既有 _close：通知消费方 + 取消在途任务
        on_close.assert_called_once_with()
        news_on_cancel.assert_called_once_with()
        sentiment_on_cancel.assert_called_once_with()


# ---------------------------------------------------------------------------
# Task 4.3 (FR-UX-005): 复盘区纯函数
# ---------------------------------------------------------------------------
class TestBuildPredictionBadge:
    """_build_prediction_badge 模块级纯函数测试 (WIN/LOSS/None 三态)."""

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("ui.components.stock_detail_dialog.I18n", self.mock_i18n))
            stack.enter_context(patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac))
            yield

    def test_win_returns_success_badge(self):
        from ui.components.stock_detail_dialog import _build_prediction_badge

        self.mock_i18n.get.side_effect = lambda key, *a, **kw: {"prediction_win": "胜"}.get(key, key)
        container = _build_prediction_badge("WIN")
        assert isinstance(container, ft.Container)
        text = container.content.controls[1]
        assert text.value == "胜"

    def test_loss_returns_error_badge(self):
        from ui.components.stock_detail_dialog import _build_prediction_badge

        self.mock_i18n.get.side_effect = lambda key, *a, **kw: {"prediction_loss": "负"}.get(key, key)
        container = _build_prediction_badge("LOSS")
        text = container.content.controls[1]
        assert text.value == "负"

    def test_none_returns_dash_badge(self):
        from ui.components.stock_detail_dialog import _build_prediction_badge

        container = _build_prediction_badge(None)
        text = container.content.controls[1]
        assert text.value == "-"

    def test_unknown_returns_dash_badge(self):
        from ui.components.stock_detail_dialog import _build_prediction_badge

        container = _build_prediction_badge("UNKNOWN")
        text = container.content.controls[1]
        assert text.value == "-"


class TestFormatPctWithSign:
    """_format_pct_with_sign 模块级纯函数测试."""

    def test_positive_value(self):
        from ui.components.stock_detail_dialog import _format_pct_with_sign

        assert _format_pct_with_sign(1.23) == "+1.23"

    def test_negative_value(self):
        from ui.components.stock_detail_dialog import _format_pct_with_sign

        assert _format_pct_with_sign(-1.23) == "-1.23"

    def test_zero_value(self):
        from ui.components.stock_detail_dialog import _format_pct_with_sign

        assert _format_pct_with_sign(0.0) == "0.00"

    def test_none_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_pct_with_sign

        assert _format_pct_with_sign(None) == "-"

    def test_nan_returns_dash(self):
        from ui.components.stock_detail_dialog import _format_pct_with_sign

        assert _format_pct_with_sign(float("nan")) == "-"


class TestFormatPctChange:
    """_format_pct_change 价格区涨跌幅三态格式化测试 (R21)."""

    patches: list

    @pytest.fixture(autouse=True)
    def _setup(self, mock_app_colors):
        self.mock_ac = mock_app_colors
        self.patches = [
            patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac),
        ]
        with contextlib.ExitStack() as stack:
            for p in self.patches:
                stack.enter_context(p)
            yield

    def _call(self, val):
        from ui.components.stock_detail_dialog import _format_pct_change

        return _format_pct_change(val)

    def test_none_returns_dash_neutral(self):
        # 键缺失 (stock_data.get → None) → "-" 中性色，不伪装为 "0.00%"
        text, color = self._call(None)
        assert text == "-"
        assert color == self.mock_ac.TEXT_SECONDARY

    def test_nan_returns_dash_neutral(self):
        text, color = self._call(float("nan"))
        assert text == "-"
        assert color == self.mock_ac.TEXT_SECONDARY

    def test_non_numeric_string_returns_dash_neutral(self):
        text, color = self._call("abc")
        assert text == "-"
        assert color == self.mock_ac.TEXT_SECONDARY

    def test_tricky_int_returns_dash_neutral(self):
        # _TrickyInt: is_valid_number 通过但 float() 抛 ValueError → 视为缺失（防御分支）
        text, color = self._call(_TrickyInt(3))
        assert text == "-"
        assert color == self.mock_ac.TEXT_SECONDARY

    def test_positive_value_up_red_with_sign(self):
        text, color = self._call(3.5)
        assert text == "+3.50%"
        assert color == self.mock_ac.UP_RED

    def test_negative_value_down_green_with_sign(self):
        text, color = self._call(-2.1)
        assert text == "-2.10%"
        assert color == self.mock_ac.DOWN_GREEN

    def test_zero_is_flat_neutral_not_down(self):
        # 0 为合法平盘值: "0.00%" 中性色（不误标跌色，也不伪装涨跌语义）
        text, color = self._call(0)
        assert text == "0.00%"
        assert color == self.mock_ac.TEXT_SECONDARY

    def test_numeric_string_accepted(self):
        # 数字字符串兼容（is_valid_number 对 "3.5" 返回 True）
        text, color = self._call("3.5")
        assert text == "+3.50%"
        assert color == self.mock_ac.UP_RED


class TestHasReviewValue:
    """_has_review_value 模块级纯函数测试."""

    def test_none_returns_false(self):
        from ui.components.stock_detail_dialog import _has_review_value

        assert _has_review_value(None) is False

    def test_nan_returns_false(self):
        from ui.components.stock_detail_dialog import _has_review_value

        assert _has_review_value(float("nan")) is False

    def test_empty_string_returns_false(self):
        from ui.components.stock_detail_dialog import _has_review_value

        assert _has_review_value("") is False
        assert _has_review_value("   ") is False

    def test_non_empty_string_returns_true(self):
        from ui.components.stock_detail_dialog import _has_review_value

        assert _has_review_value("WIN") is True

    def test_float_returns_true(self):
        from ui.components.stock_detail_dialog import _has_review_value

        assert _has_review_value(1.23) is True
        assert _has_review_value(0.0) is True

    def test_int_returns_true(self):
        from ui.components.stock_detail_dialog import _has_review_value

        assert _has_review_value(0) is True

    def test_dict_returns_true(self):
        from ui.components.stock_detail_dialog import _has_review_value

        assert _has_review_value({"key": "val"}) is True


class TestBuildParamsSnapshotSection:
    """_build_params_snapshot_section 模块级纯函数测试 (dict/str/None 三态)."""

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("ui.components.stock_detail_dialog.I18n", self.mock_i18n))
            stack.enter_context(patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac))
            yield

    def test_none_returns_empty_container(self):
        from ui.components.stock_detail_dialog import _build_params_snapshot_section

        result = _build_params_snapshot_section(None)
        assert isinstance(result, ft.Container)

    def test_empty_string_returns_empty_container(self):
        from ui.components.stock_detail_dialog import _build_params_snapshot_section

        result = _build_params_snapshot_section("")
        assert isinstance(result, ft.Container)

    def test_invalid_json_string_shows_raw(self):
        from ui.components.stock_detail_dialog import _build_params_snapshot_section

        result = _build_params_snapshot_section("not a json")
        assert isinstance(result, ft.Container)
        assert isinstance(result.content, ft.Text)
        assert result.content.value == "not a json"

    def test_valid_json_string_parses_to_dict(self):
        from ui.components.stock_detail_dialog import _build_params_snapshot_section

        result = _build_params_snapshot_section('{"strategy": "value_strategy", "n": 10}')
        assert isinstance(result, ft.Container)
        assert isinstance(result.content, ft.Column)
        assert len(result.content.controls) == 2

    def test_dict_renders_key_value_rows(self):
        from ui.components.stock_detail_dialog import _build_params_snapshot_section

        result = _build_params_snapshot_section({"strategy": "value_strategy", "n": 10})
        assert isinstance(result, ft.Container)
        assert isinstance(result.content, ft.Column)
        assert len(result.content.controls) == 2

    def test_empty_dict_returns_empty_container(self):
        from ui.components.stock_detail_dialog import _build_params_snapshot_section

        result = _build_params_snapshot_section({})
        assert isinstance(result, ft.Container)

    def test_frozen_mapping_nested_values_render_readably(self):
        """D16-008: 冻结快照 (MappingProxyType/tuple) 仍渲染, 且不裸露 mappingproxy 表示."""
        from types import MappingProxyType

        from ui.components.stock_detail_dialog import _build_params_snapshot_section

        params = MappingProxyType(
            {
                "strategy": "value_strategy",
                "global_config": MappingProxyType({"exclude_st": True}),
                "tags": ("a", "b"),
            }
        )
        result = _build_params_snapshot_section(params)
        assert isinstance(result.content, ft.Column)
        assert len(result.content.controls) == 3
        values = " ".join(row.controls[1].value for row in result.content.controls)
        assert "mappingproxy" not in values
        assert "exclude_st" in values


class TestBuildReviewSection:
    """_build_review_section 模块级纯函数测试 (有/无复盘数据分支)."""

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        self.mock_ac = mock_app_colors
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("ui.components.stock_detail_dialog.I18n", self.mock_i18n))
            stack.enter_context(patch("ui.components.stock_detail_dialog.AppColors", self.mock_ac))
            yield

    def test_no_review_data_returns_empty_container(self):
        from ui.components.stock_detail_dialog import _build_review_section

        result = _build_review_section({})
        assert isinstance(result, ft.Container)

    def test_all_none_returns_empty_container(self):
        from ui.components.stock_detail_dialog import _build_review_section

        result = _build_review_section(
            {
                "prediction_result": None,
                "t1_pct": None,
                "t5_pct": None,
                "alpha": None,
                "params_snapshot": None,
            }
        )
        assert isinstance(result, ft.Container)

    def test_all_nan_returns_empty_container(self):
        from ui.components.stock_detail_dialog import _build_review_section

        result = _build_review_section(
            {
                "prediction_result": float("nan"),
                "t1_pct": float("nan"),
                "t5_pct": float("nan"),
                "alpha": float("nan"),
            }
        )
        assert isinstance(result, ft.Container)

    def test_with_prediction_result_returns_column(self):
        from ui.components.stock_detail_dialog import _build_review_section

        self.mock_i18n.get.side_effect = lambda key, *a, **kw: key
        result = _build_review_section({"prediction_result": "WIN"})
        assert isinstance(result, ft.Column)

    def test_with_t1_pct_returns_column(self):
        from ui.components.stock_detail_dialog import _build_review_section

        result = _build_review_section({"t1_pct": 1.23})
        assert isinstance(result, ft.Column)

    def test_with_params_snapshot_returns_column(self):
        from ui.components.stock_detail_dialog import _build_review_section

        result = _build_review_section({"params_snapshot": {"key": "val"}})
        assert isinstance(result, ft.Column)


# ---------------------------------------------------------------------------
# UX-04: 筛选归因渲染 —— 模块级纯函数
# ---------------------------------------------------------------------------
class TestFmtAttrNum:
    """_fmt_attr_num 模块级纯函数测试（无效值 → '-'，有效值 → 2 位小数）。"""

    def test_invalid_values_return_dash(self):
        from ui.components.stock_detail_dialog import _fmt_attr_num

        assert _fmt_attr_num(None) == "-"
        assert _fmt_attr_num(float("nan")) == "-"
        assert _fmt_attr_num("abc") == "-"
        assert _fmt_attr_num([1, 2]) == "-"
        assert _fmt_attr_num({"v": 1}) == "-"

    def test_valid_number_formats_two_decimals(self):
        from ui.components.stock_detail_dialog import _fmt_attr_num

        assert _fmt_attr_num(3.2) == "3.20"
        assert _fmt_attr_num(2.0) == "2.00"
        assert _fmt_attr_num(0) == "0.00"
        assert _fmt_attr_num(1.2345) == "1.23"


class TestAttrLabel:
    """_attr_label 模块级纯函数测试（列名 → 展示别名）。"""

    def test_none_column_returns_dash(self):
        from ui.components.stock_detail_dialog import _attr_label

        assert _attr_label(None, lambda c: c) == "-"
        assert _attr_label("", lambda c: c) == "-"

    def test_no_label_fn_returns_bare_column(self):
        from ui.components.stock_detail_dialog import _attr_label

        assert _attr_label("dv_ttm", None) == "dv_ttm"

    def test_parses_alias_in_parentheses(self):
        from ui.components.stock_detail_dialog import _attr_label

        fn = lambda c: "dv_ttm (股息率TTM)"  # noqa: E731
        assert _attr_label("dv_ttm", fn) == "股息率TTM"

    def test_fn_empty_or_same_returns_bare_column(self):
        from ui.components.stock_detail_dialog import _attr_label

        assert _attr_label("dv_ttm", lambda c: "") == "dv_ttm"
        assert _attr_label("dv_ttm", lambda c: "dv_ttm") == "dv_ttm"

    def test_plain_alias_returned(self):
        from ui.components.stock_detail_dialog import _attr_label

        assert _attr_label("dv_ttm", lambda c: "股息率TTM") == "股息率TTM"


class TestBuildAttributionConditionRow:
    """_build_attribution_condition_row 模块级纯函数测试（单值/区间比较 + 单位后缀）。"""

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("ui.components.stock_detail_dialog.I18n", mock_i18n))
            stack.enter_context(patch("ui.components.stock_detail_dialog.AppColors", mock_app_colors))
            yield

    def test_single_compare_with_suffix(self):
        from strategies.attribution import FilterCondition
        from ui.components.stock_detail_dialog import _build_attribution_condition_row

        row = _build_attribution_condition_row(
            FilterCondition(column="dv_ttm", operator="gt", threshold=2.0, actual=3.2),
            lambda c: "dv_ttm (股息率TTM)",
        )
        assert isinstance(row, ft.Row)
        text = row.controls[0].value
        assert "股息率TTM" in text
        assert "3.20%" in text  # dv_ttm 带 % 后缀
        assert "filter_op_g" in text  # mock_i18n 返回 key
        assert "2.00%" in text

    def test_missing_actual_renders_dash_without_suffix(self):
        """R21：缺失实际值渲染 '-'，不得形成 "-%" 之类伪值。"""
        from strategies.attribution import FilterCondition
        from ui.components.stock_detail_dialog import _build_attribution_condition_row

        row = _build_attribution_condition_row(
            FilterCondition(column="dv_ttm", operator="gt", threshold=2.0, actual=None),
            None,
        )
        text = row.controls[0].value
        assert " = - " in text
        assert "-%" not in text
        assert "2.00%" in text

    def test_between_compare(self):
        from strategies.attribution import FilterCondition
        from ui.components.stock_detail_dialog import _build_attribution_condition_row

        row = _build_attribution_condition_row(
            FilterCondition(column="pe", operator="between", threshold=(1.0, 2.0), actual=1.5),
            None,
        )
        assert isinstance(row, ft.Row)
        text = row.controls[0].value
        assert "(1.00, 2.00)" in text
        assert "filter_op_between" in text
        assert "1.50" in text  # pe 无后缀

    def test_unknown_operator_falls_back_to_raw(self):
        from strategies.attribution import FilterCondition
        from ui.components.stock_detail_dialog import _build_attribution_condition_row

        row = _build_attribution_condition_row(
            FilterCondition(column="pe", operator="lt", threshold=5.0, actual=3.0),
            None,
        )
        self.mock_i18n.get.side_effect = lambda key, *a, **kw: key
        assert isinstance(row, ft.Row)
        text = row.controls[0].value
        assert "filter_op_l" in text  # lt -> filter_op_l


class TestBuildAttributionRank:
    """_build_attribution_rank 模块级纯函数测试（None / 升降序 / 缺省位置）。"""

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        mock_i18n.get.side_effect = lambda key, *a, **kw: {
            "filter_attribution_rank": "排名 {position}/{total} 按{field} · {order}",
            "filter_order_asc": "升序",
            "filter_order_desc": "降序",
        }.get(key, key)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("ui.components.stock_detail_dialog.I18n", mock_i18n))
            stack.enter_context(patch("ui.components.stock_detail_dialog.AppColors", mock_app_colors))
            yield

    def test_none_returns_empty_container(self):
        from ui.components.stock_detail_dialog import _build_attribution_rank

        assert isinstance(_build_attribution_rank(None, None), ft.Container)

    def test_ascending_with_position(self):
        from strategies.attribution import RankAttribution
        from ui.components.stock_detail_dialog import _build_attribution_rank

        rank = RankAttribution(field="dv_ttm", ascending=True, position=3, total=285)
        result = _build_attribution_rank(rank, lambda c: "dv_ttm (股息率TTM)")
        assert isinstance(result, ft.Row)
        rank_text = result.controls[1].value
        assert "升序" in rank_text
        assert "股息率TTM" in rank_text

    def test_descending_missing_position_total(self):
        from strategies.attribution import RankAttribution
        from ui.components.stock_detail_dialog import _build_attribution_rank

        rank = RankAttribution(field="dv_ttm", ascending=False, position=None, total=None)
        result = _build_attribution_rank(rank, None)
        assert isinstance(result, ft.Row)
        rank_text = result.controls[1].value
        assert "降序" in rank_text
        assert "-" in rank_text


class TestBuildAttributionSection:
    """_build_attribution_section 模块级纯函数测试（有/无归因数据分支）。"""

    @pytest.fixture(autouse=True)
    def _setup(self, mock_i18n, mock_app_colors):
        self.mock_i18n = mock_i18n
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("ui.components.stock_detail_dialog.I18n", mock_i18n))
            stack.enter_context(patch("ui.components.stock_detail_dialog.AppColors", mock_app_colors))
            yield

    def test_no_raw_returns_empty_container(self):
        from ui.components.stock_detail_dialog import _build_attribution_section

        assert isinstance(_build_attribution_section({}), ft.Container)

    def test_invalid_json_returns_empty_container(self):
        from ui.components.stock_detail_dialog import _build_attribution_section

        assert isinstance(_build_attribution_section({"_filter_attribution": "not json"}), ft.Container)

    def test_no_conditions_returns_empty_container(self):
        from ui.components.stock_detail_dialog import _build_attribution_section

        result = _build_attribution_section({"_filter_attribution": '{"conditions": [], "rank": null}'})
        assert isinstance(result, ft.Container)

    def test_dict_with_conditions_renders_column(self):
        from ui.components.stock_detail_dialog import _build_attribution_section

        self.mock_i18n.get.side_effect = lambda key, *a, **kw: {
            "filter_attribution_title": "筛选归因",
            "filter_attribution_note": "说明",
        }.get(key, key)
        raw = {
            "conditions": [{"column": "dv_ttm", "operator": "gt", "threshold": 2.0, "actual": 3.2}],
            "rank": {"field": "dv_ttm", "ascending": False, "value": 2.5, "position": 1, "total": 285},
        }
        result = _build_attribution_section({"_filter_attribution": raw})
        assert isinstance(result, ft.Column)
        texts = _collect_all_texts(result)
        assert any("筛选归因" in t for t in texts)

    def test_json_string_input_renders_column(self):
        from ui.components.stock_detail_dialog import _build_attribution_section

        self.mock_i18n.get.side_effect = lambda key, *a, **kw: {
            "filter_attribution_title": "筛选归因",
            "filter_attribution_note": "说明",
        }.get(key, key)
        raw = (
            '{"conditions": [{"column": "pe", "operator": "between", '
            '"threshold": [1.0, 2.0], "actual": 1.5}], "rank": null}'
        )
        result = _build_attribution_section({"_filter_attribution": raw})
        assert isinstance(result, ft.Column)

    def test_frozen_mapping_attribution_renders(self):
        """D16-008: VM 深冻结后的 Mapping/tuple 归因仍渲染条件与排名."""
        from types import MappingProxyType

        from ui.components.stock_detail_dialog import _build_attribution_section

        self.mock_i18n.get.side_effect = lambda key, *a, **kw: {
            "filter_attribution_title": "筛选归因",
            "filter_attribution_note": "说明",
            "filter_op_between": "介于",
        }.get(key, key)
        raw = MappingProxyType(
            {
                "conditions": (
                    MappingProxyType({"column": "pe", "operator": "between", "threshold": (1.0, 2.0), "actual": 1.5}),
                ),
                "rank": MappingProxyType(
                    {"field": "dv_ttm", "ascending": False, "value": 2.5, "position": 1, "total": 285}
                ),
            }
        )
        result = _build_attribution_section({"_filter_attribution": raw})
        assert isinstance(result, ft.Column)
        texts = _collect_all_texts(result)
        assert any("筛选归因" in t for t in texts)

    def test_history_filter_attribution_key_renders(self):
        """D3-09: 历史行归因键为 filter_attribution（screening_history 列名）也应渲染。"""
        from ui.components.stock_detail_dialog import _build_attribution_section

        self.mock_i18n.get.side_effect = lambda key, *a, **kw: {
            "filter_attribution_title": "筛选归因",
            "filter_attribution_note": "说明",
        }.get(key, key)
        raw = {
            "conditions": [{"column": "dv_ttm", "operator": "gt", "threshold": 2.0, "actual": 3.2}],
            "rank": None,
        }
        result = _build_attribution_section({"filter_attribution": raw})
        assert isinstance(result, ft.Column)
        assert any("筛选归因" in t for t in _collect_all_texts(result))

    def test_live_attribution_nan_falls_back_to_history_key(self):
        """D3-09: pandas NaN 为 truthy，实时键为 NaN 时必须回退历史键而非空渲染。"""
        from ui.components.stock_detail_dialog import _build_attribution_section

        raw = {
            "conditions": [{"column": "dv_ttm", "operator": "gt", "threshold": 2.0, "actual": 3.2}],
            "rank": None,
        }
        result = _build_attribution_section({"_filter_attribution": float("nan"), "filter_attribution": raw})
        assert isinstance(result, ft.Column)

    def test_live_key_preferred_over_history_key(self):
        """两键并存时实时键优先，不展示过期历史归因。"""
        from ui.components.stock_detail_dialog import _build_attribution_section

        live = {
            "conditions": [{"column": "pe", "operator": "gt", "threshold": 20.0, "actual": 25.0}],
            "rank": None,
        }
        hist = {
            "conditions": [{"column": "dv_ttm", "operator": "gt", "threshold": 2.0, "actual": 3.2}],
            "rank": None,
        }
        result = _build_attribution_section({"_filter_attribution": live, "filter_attribution": hist})
        texts = _collect_all_texts(result)
        assert any("pe = 25.00" in t for t in texts)
        assert not any("dv_ttm = 3.20" in t for t in texts)

    def test_roe_annualized_condition_has_percent_suffix(self):
        """D3-09: roe_annualized 归因条件带 % 单位（与 roe 同口径）。"""
        from ui.components.stock_detail_dialog import _build_attribution_section

        self.mock_i18n.get.side_effect = lambda key, *a, **kw: {
            "filter_attribution_title": "筛选归因",
            "filter_attribution_note": "说明",
        }.get(key, key)
        raw = {
            "conditions": [{"column": "roe_annualized", "operator": "gt", "threshold": 12.0, "actual": 18.2}],
            "rank": None,
        }
        result = _build_attribution_section({"_filter_attribution": raw})
        texts = _collect_all_texts(result)
        assert any("18.20%" in t and "12.00%" in t for t in texts)


def _collect_all_texts(control, found=None):
    """递归收集控件的文本值（用于断言归因卡片内容）。"""
    if found is None:
        found = []
    if isinstance(control, ft.Text):
        found.append(control.value or "")
        return found
    for attr_name in ("content",):
        child = getattr(control, attr_name, None)
        if child is not None and hasattr(child, "__class__"):
            _collect_all_texts(child, found)
    for attr_name in ("controls",):
        children = getattr(control, attr_name, None)
        if isinstance(children, list):
            for child in children:
                if child is not None:
                    _collect_all_texts(child, found)
    return found
