"""ScreenerViewModel 导出 mixin（C3-7 拆分）。

从 ``screener_view_model.py`` 按职责拆出：结果导出 CSV/Excel/bytes（``get_export_data``、
``export_results``/``export_results_excel``/``export_results_bytes``）、导出按钮判据
``has_export_data``、导出进行中守卫（``try_begin_export``/``end_export``，状态
``state.is_exporting`` 供 View 禁用按钮并防连点重入）。

本 mixin 无独立内部缓冲，仅依赖宿主 VM 的 ``_full_results``。导出前对列名与文本单元格
中和表格公式前缀（规则与 ``services/agent_service/delivery_render.py`` 一致），真实数值
（含负值）保持数值类型；XLSX 文本单元格显式写为字符串类型，避免被表格软件按公式执行。
磁盘落盘经 ``ThreadPoolManager.run_async(TaskType.IO, ...)``，纯内存序列化经
``TaskType.CPU``（R16）。
"""

from __future__ import annotations

import io
import logging
import math
import re
from collections.abc import Callable

import pandas as pd
from openpyxl import Workbook
from pandas.api.types import is_string_dtype

from ui.viewmodels.screener_types import ScreenerState
from utils.sanitizers import DataSanitizer
from utils.thread_pool import TaskType, ThreadPoolManager

logger = logging.getLogger(__name__)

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


class ExportMixin:
    """导出职责（C3-7）。组合进 ``ScreenerViewModel``。"""

    _full_results: pd.DataFrame | None
    _state: ScreenerState
    _set_state: Callable[..., None]

    @property
    def has_export_data(self) -> bool:
        """UX-04: 全量结果非空判据 (导出按钮禁用用, 与过滤后 total_items 解耦)."""
        return self._full_results is not None and not self._full_results.empty

    def try_begin_export(self) -> bool:
        """进入导出临界区 (P-SCREENER-01: 连点守卫)。

        Returns:
            bool: True 表示成功置位可执行导出; False 表示已有导出进行中, 调用方直接返回。
        成功置位后调用方 MUST 经 ``end_export()`` 复位 (含异常/取消路径)。
        """
        if self._state.is_exporting:
            return False
        self._set_state(is_exporting=True)
        return True

    def end_export(self) -> None:
        """退出导出临界区, 复位 ``is_exporting`` (与 ``try_begin_export`` 配对)."""
        self._set_state(is_exporting=False)

    def get_export_data(self):
        """Get the current results DataFrame for export"""
        if self._full_results is None or self._full_results.empty:
            return None
        return self._full_results

    async def export_results(self, filepath):
        """Export current results to CSV at the specified path.

        列名与文本单元格做公式前缀中和后，经 ``TaskType.IO`` 线程池写盘（阻塞磁盘 IO）。
        """
        if self._full_results is None or self._full_results.empty:
            return None, "No data to export"

        try:
            await ThreadPoolManager().run_async(
                TaskType.IO,
                _export_csv,
                self._full_results,
                filepath,
            )
            return filepath, None
        except Exception as e:
            logger.error("Export failed: %s", DataSanitizer.sanitize_error(e))
            logger.debug("Export failed traceback", exc_info=True)
            return None, DataSanitizer.sanitize_error(e)

    async def export_results_excel(self, filepath: str) -> tuple[str | None, str | None]:
        """Export current results to Excel (.xlsx) at the specified path.

        文本单元格显式写为字符串类型（列名同受保护），经 ``TaskType.IO`` 线程池写盘。
        ``asyncio.CancelledError`` 为 BaseException, 不被 ``except Exception`` 捕获,
        自动传播 (R2 与 ``export_results`` 一致).
        """
        if self._full_results is None or self._full_results.empty:
            return None, "No data to export"

        try:
            await ThreadPoolManager().run_async(
                TaskType.IO,
                _write_xlsx,
                self._full_results,
                filepath,
            )
            return filepath, None
        except Exception as e:
            logger.error("Export Excel failed: %s", DataSanitizer.sanitize_error(e))
            logger.debug("Export Excel failed traceback", exc_info=True)
            return None, DataSanitizer.sanitize_error(e)

    async def export_results_bytes(self, format_: str) -> tuple[bytes | None, str | None]:
        """Export current results to bytes (Web mode: browser download via ``src_bytes``).

        纯内存序列化经 ``TaskType.CPU`` 线程池提交 (R16)，与本地落盘（IO 池）分池。
        View (Web 模式) 调用此方法获取 bytes, 传给 ``file_picker.save_file(src_bytes=...)``.

        Args:
            format_: "csv" 或 "xlsx"

        Returns:
            (bytes, None) 成功; (None, error_msg) 失败.
        """
        if self._full_results is None or self._full_results.empty:
            return None, "No data to export"

        try:
            if format_ == "csv":
                csv_bytes = await ThreadPoolManager().run_async(TaskType.CPU, _csv_bytes, self._full_results)
                return csv_bytes, None
            xlsx_bytes = await ThreadPoolManager().run_async(TaskType.CPU, _xlsx_bytes, self._full_results)
            return xlsx_bytes, None
        except Exception as e:
            logger.error("Export bytes failed: %s", DataSanitizer.sanitize_error(e))
            logger.debug("Export bytes failed traceback", exc_info=True)
            return None, DataSanitizer.sanitize_error(e)
