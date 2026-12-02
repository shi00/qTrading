"""CSV/Excel 导出公共工具（D09-01 从 ``export_mixin`` 抽取）。

供 screener 导出 mixin、数据浏览器与模型用量导出复用：导出前对列名与文本单元格
中和表格公式前缀（规则与 ``services/agent_service/delivery_render.py`` 一致），
真实数值（含负值）保持数值类型；XLSX 文本单元格显式写为字符串类型，避免被表格
软件按公式执行。

置于 ``ui/viewmodels/`` 内，避免 R1 跨层（``utils/`` 为横切叶子，不应引入
``openpyxl`` 等 UI 导出依赖）。

线程池分类由调用方决定：磁盘落盘函数（``_export_csv`` / ``_write_xlsx``）经
``TaskType.IO`` 提交；纯内存序列化（``_csv_bytes`` / ``_xlsx_bytes``）经
``TaskType.CPU`` 提交（R16）。
"""

from __future__ import annotations

import io
import math
import re

import pandas as pd
from openpyxl import Workbook
from pandas.api.types import is_string_dtype

#: 表格软件的文本前缀：前导 ``'`` 让单元格按文本落盘，不按公式/数字解释。
_CSV_TEXT_MARKER = "'"
#: 会触发公式求值或被当作运算符的起始字符（OWASP CSV 注入清单）。
_CSV_FORMULA_PREFIXES = frozenset("=+-@")
#: 会被表格软件吞成数字的完整数字词法（含前导零、正负号、指数、十六进制）。
_CSV_NUMERIC_LEXEME = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|0[xX][0-9a-fA-F]+")


def _csv_text_prefix_required(text: str) -> bool:
    """值是否会被表格软件重解释：公式前缀、前导空白/控制字符、单引号前缀或数字词法。"""
    if not text:
        return False
    first = text[0]
    if first in _CSV_FORMULA_PREFIXES or first.isspace() or first == _CSV_TEXT_MARKER:
        return True
    return _CSV_NUMERIC_LEXEME.fullmatch(text) is not None


def _csv_safe_text(text: str) -> str:
    """命中重解释风险时加一个前导 ``'``（文本前缀），否则原样返回。"""
    return _CSV_TEXT_MARKER + text if _csv_text_prefix_required(text) else text


def _csv_safe_cell(value: object) -> object:
    """仅字符串单元格做中和；数值/缺失值保持原类型（真实负值不被转成文本）。"""
    return _csv_safe_text(value) if isinstance(value, str) else value


def _csv_safe_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """返回列名与字符串单元格中和后的副本；无需中和时返回原 ``frame``。"""
    result = frame
    for column in frame.columns:
        series = frame[column]
        if not is_string_dtype(series.dtype):
            continue
        sanitized = series.map(_csv_safe_cell)
        if sanitized.equals(series):
            continue
        if result is frame:
            result = frame.copy()
        result[column] = sanitized
    columns = [_csv_safe_text(column) if isinstance(column, str) else column for column in frame.columns]
    if columns != list(frame.columns):
        if result is frame:
            result = frame.copy()
        result.columns = columns
    return result


def _export_csv(frame: pd.DataFrame, filepath: str) -> None:
    """CSV 落盘（同步，调用方经 IO 线程池提交）。"""
    _csv_safe_frame(frame).to_csv(filepath, index=False, encoding="utf-8-sig")


def _csv_bytes(frame: pd.DataFrame) -> bytes:
    """CSV 字节流（同步，调用方经 CPU 线程池提交），保留 UTF-8 BOM 契约。"""
    text = _csv_safe_frame(frame).to_csv(index=False, encoding="utf-8-sig")
    assert text is not None
    return text.encode("utf-8-sig")


def _excel_cell(value: object) -> object:
    """缺失值统一写空单元格（与 ``DataFrame.to_excel`` 默认行为一致）。"""
    if value is None or value is pd.NaT or value is pd.NA:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    return value


def _write_xlsx(frame: pd.DataFrame, target: str | io.BytesIO) -> None:
    """写 XLSX（同步，调用方经对应线程池提交）：文本单元格显式字符串类型，数值保持数值。"""
    workbook = Workbook()
    sheet = workbook.worksheets[0]
    sheet.append([_excel_cell(value) for value in frame.columns])
    for row in frame.itertuples(index=False, name=None):
        sheet.append([_excel_cell(value) for value in row])
    for sheet_row in sheet.iter_rows():
        for cell in sheet_row:
            if isinstance(cell.value, str):
                cell.number_format = "@"
                if cell.data_type == "f":
                    cell.data_type = "s"
    workbook.save(target)


def _xlsx_bytes(frame: pd.DataFrame) -> bytes:
    """XLSX 字节流（同步，调用方经 CPU 线程池提交）。"""
    buffer = io.BytesIO()
    _write_xlsx(frame, buffer)
    return buffer.getvalue()
