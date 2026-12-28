"""CSV/Excel 导出公共工具（D09-01 从 ``export_mixin`` 抽取）。

供 screener 导出 mixin、数据浏览器与模型用量导出复用：导出前对列名与文本单元格
中和表格公式前缀（规则与 ``services/agent_service/delivery_render.py`` 一致），
真实数值（含负值）保持数值类型；XLSX 文本单元格显式写为字符串类型，避免被表格
软件按公式执行。

XLSX 单元格须先归一化为 openpyxl 可表示的值（D09-03）：``dict``/``list`` 等容器列
（PostgreSQL ``JSONB``、选股元数据）转 JSON 文本、tz-aware 时间按 CST 口径去时区、
文本剥离控制字符，否则 ``openpyxl`` 分别抛 ``ValueError``/``TypeError``/
``IllegalCharacterError`` 使整次导出失败。

置于 ``ui/viewmodels/`` 内，避免 R1 跨层（``utils/`` 为横切叶子，不应引入
``openpyxl`` 等 UI 导出依赖）。

线程池分类由调用方决定：磁盘落盘函数（``_export_csv`` / ``_write_xlsx``）经
``TaskType.IO`` 提交；纯内存序列化（``_csv_bytes`` / ``_xlsx_bytes``）经
``TaskType.CPU`` 提交（R16）。
"""

from __future__ import annotations

import datetime as dt
import io
import json
import math
import re

import pandas as pd
from openpyxl import Workbook
from pandas.api.types import is_string_dtype

from utils.time_utils import CST_TZ

#: 表格软件的文本前缀：前导 ``'`` 让单元格按文本落盘，不按公式/数字解释。
_CSV_TEXT_MARKER = "'"
#: 会触发公式求值或被当作运算符的起始字符（OWASP CSV 注入清单）。
_CSV_FORMULA_PREFIXES = frozenset("=+-@")
#: 会被表格软件吞成数字的完整数字词法（含前导零、正负号、指数、十六进制）。
_CSV_NUMERIC_LEXEME = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|0[xX][0-9a-fA-F]+")
#: openpyxl 拒绝写入 xlsx 的控制字符集合（等价于 ``openpyxl.cell.cell.ILLEGAL_CHARACTERS_RE``，
#: 由单测守护一致性；不在运行时依赖该非公开符号）。
_ILLEGAL_XLSX_CHARACTERS_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")
#: openpyxl 无法表示的容器类单元格（JSONB 列 / 选股结果元数据列），需转 JSON 文本。
_XLSX_JSON_TYPES = (dict, list, tuple, set, frozenset)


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


def _csv_text_values(series: pd.Series) -> pd.Series | None:
    """取用于公式中和的文本值视图；非文本列返回 ``None``。

    ``Categorical`` 文本列的 ``dtype`` 在 pandas 3 下不被 ``is_string_dtype`` 认作文本
    （D09-03），若直接跳过会让 ``=CMD|calc`` 原样落盘，故先取 ``object`` 视图再判定；
    该视图只用于生成中和副本，不回写调用方 DataFrame。
    """
    if isinstance(series.dtype, pd.CategoricalDtype):
        return series.astype(object) if is_string_dtype(series.cat.categories.dtype) else None
    return series if is_string_dtype(series.dtype) else None


def _csv_safe_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """返回列名与字符串单元格中和后的副本；无需中和时返回原 ``frame``。"""
    result = frame
    for column in frame.columns:
        values = _csv_text_values(frame[column])
        if values is None:
            continue
        if not any(isinstance(value, str) and _csv_text_prefix_required(value) for value in values):
            continue
        if result is frame:
            result = frame.copy()
        result[column] = values.map(_csv_safe_cell)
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


def _xlsx_text(text: str) -> str:
    """剥离 xlsx 不接受的控制字符（原样写入会抛 ``IllegalCharacterError``）。"""
    return _ILLEGAL_XLSX_CHARACTERS_RE.sub("", text)


def _excel_cell(value: object) -> object:
    """把单元格归一化为 openpyxl 可写入的值（缺失值统一写空单元格）。

    处理顺序（D09-03）：
    1. 缺失值（``None``/``NaT``/``NA``/``NaN``）与无穷浮点 → 空单元格（xlsx 无表示，
       与 ``DataFrame.to_excel`` 默认行为一致）；
    2. ``dict``/``list``/``tuple``/``set`` → JSON 文本（含 JSONB 列，openpyxl 对容器
       类型无表示，原样写入抛 ``ValueError``）；非 JSON 原生对象经 ``default=str``
       降级为文本，导出物为只读交付件、不回写业务状态；
    3. 文本 → 剥离控制字符；
    4. tz-aware 时间 → 按项目 CST 口径换算后去时区（xlsx 不支持时区，原样写入抛
       ``TypeError``；换算而非丢弃偏移，以免时间点漂移）；
    5. 数值/布尔/日期等其余类型原样返回（Excel 数值语义不变）。
    """
    if value is None or value is pd.NaT or value is pd.NA:
        return None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, _XLSX_JSON_TYPES):
        # 容器类无 openpyxl 表示 → JSON 文本；JSON 转义已消除裸控制符（``\x00`` → ``\u0000``）。
        payload = list(value) if isinstance(value, (set, frozenset)) else value
        return json.dumps(payload, ensure_ascii=False, default=str)
    if isinstance(value, str):
        return _xlsx_text(value)
    if isinstance(value, dt.datetime) and value.tzinfo is not None:
        return value.astimezone(CST_TZ).replace(tzinfo=None)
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
