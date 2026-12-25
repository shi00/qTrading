"""``ui/viewmodels/_export_utils.py`` 导出单元格序列化单测（D09-03，R19）。

覆盖：
- ``Categorical`` 字符串列（pandas 3 下 ``is_string_dtype`` 对其返回 ``False``）经
  ``_csv_safe_frame`` 仍做公式前缀中和，且不改写原 DataFrame 的 dtype 与观察值；
- 无重解释风险的 ``Categorical`` 列走快路径（返回原 frame，不转 object）；非文本
  ``Categorical``（数值分类）不进入中和；
- ``dict`` / ``list`` / ``set`` 单元格写 XLSX 后回读为 JSON 文本（不再抛 ``ValueError``）；
- tz-aware ``Timestamp`` / ``datetime`` 按项目 CST 口径落地为 naive 值，偏移经换算
  保留（不再抛 ``TypeError``）；
- 含 ``\\x00`` 等控制符的文本在写 XLSX 前剥离（不再抛 ``IllegalCharacterError``），
  且剥离集合与 openpyxl ``ILLEGAL_CHARACTERS_RE`` 等价；
- 数值 / 布尔 / 日期 / 缺失值（NaN / NaT / NA / inf）行为不回退；
- 普通 ``str`` 列既有公式前缀中和契约不回归。
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from openpyxl import load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.worksheet.worksheet import Worksheet

from ui.viewmodels._export_utils import (
    _ILLEGAL_XLSX_CHARACTERS_RE,
    _csv_bytes,
    _csv_safe_frame,
    _excel_cell,
    _export_csv,
    _write_xlsx,
    _xlsx_bytes,
)

CST = ZoneInfo("Asia/Shanghai")


def _csv_rows(payload: bytes) -> list[list[str]]:
    """UTF-8 BOM 字节流 → CSV 行（与 ``_csv_bytes`` 的 BOM 契约一致）。"""
    assert payload.startswith(b"\xef\xbb\xbf")
    return list(csv.reader(io.StringIO(payload.decode("utf-8-sig"), newline="")))


def _first_sheet(payload: bytes) -> Worksheet:
    """xlsx 字节流 → 首个工作表（回读验证落盘内容，而非直接断言内部对象）。"""
    assert payload[:2] == b"PK"
    return load_workbook(io.BytesIO(payload)).worksheets[0]


class TestCsvCategoricalNeutralization:
    """D09-03①：``Categorical`` 文本列的 CSV 公式注入绕过。"""

    def test_categorical_formula_text_is_neutralized_in_csv_bytes(self):
        frame = pd.DataFrame({"name": pd.Categorical(["=CMD|calc", "正常"])})

        rows = _csv_rows(_csv_bytes(frame))

        assert [row[0] for row in rows[1:]] == ["'=CMD|calc", "正常"]

    def test_categorical_formula_text_is_neutralized_in_csv_file(self, tmp_path):
        frame = pd.DataFrame({"name": pd.Categorical(["+1+1", "@SUM(A1)"])})
        path = str(tmp_path / "categorical.csv")

        _export_csv(frame, path)

        with open(path, encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        assert [row[0] for row in rows[1:]] == ["'+1+1", "'@SUM(A1)"]

    def test_source_frame_dtype_and_observed_values_unchanged(self):
        frame = pd.DataFrame({"name": pd.Categorical(["=CMD|calc", "正常"])})
        expected = frame.copy(deep=True)

        _csv_bytes(frame)

        assert isinstance(frame["name"].dtype, pd.CategoricalDtype)
        pd.testing.assert_frame_equal(frame, expected)

    def test_risk_free_categorical_frame_returned_as_is(self):
        frame = pd.DataFrame({"name": pd.Categorical(["正常", "ok"])})

        assert _csv_safe_frame(frame) is frame

    def test_numeric_categorical_is_not_treated_as_text(self):
        frame = pd.DataFrame({"level": pd.Categorical([-1, 2])})

        assert _csv_safe_frame(frame) is frame
        rows = _csv_rows(_csv_bytes(frame))
        assert [row[0] for row in rows[1:]] == ["-1", "2"]

    def test_plain_string_column_contract_not_regressed(self):
        frame = pd.DataFrame({"note": ["=SUM(A1)", "正常"]})

        rows = _csv_rows(_csv_bytes(frame))

        assert [row[0] for row in rows[1:]] == ["'=SUM(A1)", "正常"]


class TestXlsxContainerCells:
    """D09-03②：``dict`` / ``list`` / ``set`` 单元格写 XLSX。"""

    def test_dict_cell_written_as_json_text(self):
        payload = {"agent": "stock_agent", "note": "中文"}

        sheet = _first_sheet(_xlsx_bytes(pd.DataFrame({"meta": [payload]})))

        assert sheet["A2"].value == json.dumps(payload, ensure_ascii=False)
        assert sheet["A2"].data_type == "s"
        assert sheet["A2"].number_format == "@"

    def test_list_cell_written_as_json_text(self):
        sheet = _first_sheet(_xlsx_bytes(pd.DataFrame({"tags": [["a", "b"]]})))

        assert sheet["A2"].value == '["a", "b"]'

    def test_set_cell_written_as_json_array(self):
        sheet = _first_sheet(_xlsx_bytes(pd.DataFrame({"codes": [{1, 2}]})))

        assert sorted(json.loads(sheet["A2"].value)) == [1, 2]

    def test_nested_dict_with_timestamp_uses_str_fallback(self):
        payload = {"at": pd.Timestamp("2024-03-15 10:00:00", tz=dt.UTC)}

        sheet = _first_sheet(_xlsx_bytes(pd.DataFrame({"meta": [payload]})))

        assert json.loads(sheet["A2"].value) == {"at": "2024-03-15 10:00:00+00:00"}


class TestXlsxTimezoneCells:
    """D09-03③：tz-aware 时间列写 XLSX 不崩且保留时区语义。"""

    def test_tz_aware_timestamp_converted_to_cst_naive(self):
        frame = pd.DataFrame({"created_at": [pd.Timestamp("2024-03-15 02:00:00", tz=dt.UTC)]})

        sheet = _first_sheet(_xlsx_bytes(frame))

        assert sheet["A2"].value == dt.datetime(2024, 3, 15, 10, 0)
        assert sheet["A2"].value.tzinfo is None

    def test_non_utc_offset_converted_not_blindly_shifted(self):
        frame = pd.DataFrame({"created_at": [dt.datetime(2024, 3, 15, 8, 0, tzinfo=CST)]})

        sheet = _first_sheet(_xlsx_bytes(frame))

        assert sheet["A2"].value == dt.datetime(2024, 3, 15, 8, 0)

    def test_local_datetime_written_to_file_roundtrip(self, tmp_path):
        target = tmp_path / "tz.xlsx"
        series = pd.Series(
            pd.to_datetime(["2024-03-15 02:00:00+00:00"]).tz_convert("UTC"),
            name="created_at",
        )

        _write_xlsx(pd.DataFrame(series), str(target))

        sheet = load_workbook(str(target)).worksheets[0]
        assert sheet["A2"].value == dt.datetime(2024, 3, 15, 10, 0)


class TestXlsxIllegalCharacters:
    """D09-03④：控制符写 XLSX。"""

    def test_control_characters_stripped_before_write(self):
        frame = pd.DataFrame({"note": ["a\x00b", "c\x0bd", "e\x1ff"]})

        sheet = _first_sheet(_xlsx_bytes(frame))

        assert [sheet["A2"].value, sheet["A3"].value, sheet["A4"].value] == ["ab", "cd", "ef"]

    def test_control_characters_inside_dict_value_carried_by_json_escape(self):
        """容器列的裸控制符由 JSON 转义承载（``\\u0000``），不写入非法字符也不丢值。"""
        sheet = _first_sheet(_xlsx_bytes(pd.DataFrame({"meta": [{"note": "a\x00b"}]})))

        assert sheet["A2"].value == '{"note": "a\\u0000b"}'
        assert sheet["A2"].data_type == "s"

    def test_illegal_character_pattern_matches_openpyxl(self):
        """剥离集合须与 openpyxl 拒绝集等价，防上游扩充后漏配。"""
        mismatched = [
            codepoint
            for codepoint in range(0x80)
            if bool(_ILLEGAL_XLSX_CHARACTERS_RE.match(chr(codepoint)))
            != bool(ILLEGAL_CHARACTERS_RE.match(chr(codepoint)))
        ]
        assert mismatched == []


class TestXlsxNonTextCellsUnchanged:
    """D09-03⑤：数值 / 布尔 / 日期 / 缺失值语义不回退。"""

    def test_numeric_boolean_date_written_with_native_types(self):
        frame = pd.DataFrame(
            {
                "num": [-1.5],
                "flag": [True],
                "day": [dt.date(2024, 3, 15)],
            }
        )

        sheet = _first_sheet(_xlsx_bytes(frame))

        assert sheet["A2"].value == -1.5
        assert sheet["A2"].data_type == "n"
        assert sheet["B2"].value is True
        assert sheet["C2"].value == dt.datetime(2024, 3, 15, 0, 0)

    def test_missing_values_written_as_empty_cells(self):
        frame = pd.DataFrame(
            {
                "float_nan": [float("nan")],
                "nat": [pd.NaT],
                "na": pd.Series([pd.NA], dtype="string"),
            }
        )

        sheet = _first_sheet(_xlsx_bytes(frame))

        assert [sheet["A2"].value, sheet["B2"].value, sheet["C2"].value] == [None, None, None]

    @pytest.mark.parametrize("value", [float("inf"), float("-inf")])
    def test_infinite_float_written_as_empty_cell(self, value):
        """xlsx 无数值无穷表示（openpyxl 落盘后回读即丢值），显式写空而非落非法数值。"""
        assert _excel_cell(value) is None

    def test_plain_text_cell_kept_as_string(self):
        sheet = _first_sheet(_xlsx_bytes(pd.DataFrame({"note": ["abc"]})))

        assert sheet["A2"].value == "abc"
        assert sheet["A2"].data_type == "s"
