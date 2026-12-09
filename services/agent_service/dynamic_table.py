"""按需编译受 AST 校验的动态 Pydantic 表结构，并直出 Excel（ADR-0021）。

适用：用户要求「自定义列的多股横评表」时，把列契约编译成 ``BaseModel``，逐行校验
后写 xlsx。安全边界：

- 列名与类型只接受白名单（``str/int/float/bool/date``），构造期拒绝 Python 关键字、
  ``_`` / ``model_`` 前缀与非法标识符；
- 由 ``TableSpec`` **确定性生成**极简源码（仅 ``from pydantic import BaseModel`` 与一个
  类定义），编译前先做 AST 节点白名单校验：调用、属性访问、额外导入、lambda、下标、
  推导式等一律拒绝；通过后才 ``exec`` 到受控命名空间；
- 本模块的 ``exec`` 面由白名单与确定性源码收敛，但**不是沙箱**：禁止把外部不可信
  文本拼进类名/列名（构造期已拒绝）。

调用约定：``export_table_xlsx`` 为同步阻塞函数；在事件循环线程调用时须经
``ThreadPoolManager`` 投递到 IO 池（R16）。
"""

from __future__ import annotations

import ast
import io
import keyword
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Final, Literal, cast

from openpyxl import Workbook
from pydantic import BaseModel, ValidationError

__all__ = [
    "DynamicTableError",
    "TableColumn",
    "TableSpec",
    "compile_table_model",
    "export_table_xlsx",
    "validate_table_rows",
]

ValueType = Literal["str", "int", "float", "bool", "date"]

_IDENTIFIER_RE: Final = re.compile(r"^[a-z_][a-z0-9_]*$")
_CLASS_NAME_RE: Final = re.compile(r"^[A-Z][A-Za-z0-9_]*$")
_MAX_COLUMNS: Final = 64

#: 列类型白名单：注解名 → Python 类型（``date`` 需显式注入 exec 命名空间）。
_PY_TYPES: Final[dict[str, type[Any]]] = {
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "date": date,
}

#: 禁止作为列名的 Pydantic 保留/受保护前缀。
_RESERVED_PREFIXES: Final[tuple[str, ...]] = ("_", "model_")


class DynamicTableError(ValueError):
    """表结构或行数据不满足动态表契约。"""


@dataclass(frozen=True, slots=True)
class TableColumn:
    """一列的定义：稳定键、表头、白名单类型与是否必填。"""

    key: str
    label: str = ""
    value_type: ValueType = "str"
    required: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not _IDENTIFIER_RE.match(self.key):
            raise DynamicTableError("column key must be a snake_case identifier")
        if keyword.iskeyword(self.key) or self.key.startswith(_RESERVED_PREFIXES):
            raise DynamicTableError(f"column key {self.key!r} is reserved")
        if not isinstance(self.label, str):
            raise DynamicTableError("column label must be text")
        if self.value_type not in _PY_TYPES:
            raise DynamicTableError(f"unsupported column value_type {self.value_type!r}")
        if not isinstance(self.required, bool):
            raise DynamicTableError("column required must be a bool")

    @property
    def header(self) -> str:
        """导出的表头文本（label 优先，空 label 回退到 key）。"""

        return self.label.strip() or self.key


@dataclass(frozen=True, slots=True)
class TableSpec:
    """动态表契约：类名 + 列集合。"""

    name: str
    columns: tuple[TableColumn, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _CLASS_NAME_RE.match(self.name) or keyword.iskeyword(self.name):
            raise DynamicTableError("table name must be a PascalCase identifier")
        columns = tuple(self.columns)
        if not columns:
            raise DynamicTableError("table requires at least one column")
        if len(columns) > _MAX_COLUMNS:
            raise DynamicTableError(f"table supports at most {_MAX_COLUMNS} columns")
        for column in columns:
            if not isinstance(column, TableColumn):
                raise DynamicTableError("table columns must be TableColumn instances")
        keys = [column.key for column in columns]
        if len(set(keys)) != len(keys):
            raise DynamicTableError("duplicate column keys")
        headers = [column.header for column in columns if column.label.strip()]
        if len(set(headers)) != len(headers):
            raise DynamicTableError("duplicate column labels")


_ALLOWED_AST_NODES: Final[tuple[type[ast.AST], ...]] = (
    ast.Module,
    ast.ImportFrom,
    ast.alias,
    ast.ClassDef,
    ast.AnnAssign,
    ast.Name,
    ast.Constant,
    ast.BinOp,
    ast.BitOr,
    ast.Load,
    ast.Store,
)


def _annotation_parts(annotation: ast.expr) -> tuple[str, bool]:
    """解析字段注解，返回 ``(类型名, 是否可选)``；只接受白名单形态。"""

    if isinstance(annotation, ast.Name):
        if annotation.id not in _PY_TYPES:
            raise DynamicTableError(f"unsupported annotation {annotation.id!r}")
        return annotation.id, False
    if (
        isinstance(annotation, ast.BinOp)
        and isinstance(annotation.op, ast.BitOr)
        and isinstance(annotation.left, ast.Name)
        and annotation.left.id in _PY_TYPES
        and isinstance(annotation.right, ast.Constant)
        and annotation.right.value is None
    ):
        return annotation.left.id, True
    raise DynamicTableError("field annotation must be a whitelisted type or `T | None`")


def _validate_table_source(source: str) -> None:
    """AST 节点白名单与结构校验；任何越界形态直接拒绝。"""

    try:
        tree = ast.parse(source)
    except SyntaxError as error:  # pragma: no cover - 生成源码不应语法错误
        raise DynamicTableError("generated source is not valid Python") from error
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_AST_NODES):
            raise DynamicTableError(f"disallowed AST node {type(node).__name__}")
    if len(tree.body) != 2:
        raise DynamicTableError("generated source must contain exactly an import and a class")
    import_node, class_node = tree.body
    if (
        not isinstance(import_node, ast.ImportFrom)
        or import_node.module != "pydantic"
        or import_node.level != 0
        or [alias.name for alias in import_node.names] != ["BaseModel"]
        or import_node.names[0].asname is not None
    ):
        raise DynamicTableError("only `from pydantic import BaseModel` is allowed")
    if not isinstance(class_node, ast.ClassDef):
        raise DynamicTableError("generated source must define a class")
    if class_node.decorator_list or class_node.keywords:
        raise DynamicTableError("class decorators and keywords are not allowed")
    if (
        len(class_node.bases) != 1
        or not isinstance(class_node.bases[0], ast.Name)
        or class_node.bases[0].id != "BaseModel"
    ):
        raise DynamicTableError("class must subclass BaseModel only")
    if not class_node.body:  # pragma: no cover - 空表在构造期已拒绝
        raise DynamicTableError("class must declare at least one field")
    for statement in class_node.body:
        if not isinstance(statement, ast.AnnAssign) or not isinstance(statement.target, ast.Name):
            raise DynamicTableError("class body must contain only field annotations")
        _annotation_parts(statement.annotation)
        if statement.value is not None and not (
            isinstance(statement.value, ast.Constant) and statement.value.value is None
        ):
            raise DynamicTableError("field default must be None or absent")


def _table_source(spec: TableSpec) -> str:
    """由列契约确定性生成极简源码。"""

    lines = ["from pydantic import BaseModel", "", f"class {spec.name}(BaseModel):"]
    for column in spec.columns:
        annotation = column.value_type if column.required else f"{column.value_type} | None"
        if column.required:
            lines.append(f"    {column.key}: {annotation}")
        else:
            lines.append(f"    {column.key}: {annotation} = None")
    return "\n".join(lines) + "\n"


def compile_table_model(spec: TableSpec) -> type[BaseModel]:
    """编译列契约为 ``BaseModel`` 子类（源码先过 AST 白名单再 exec）。"""

    if not isinstance(spec, TableSpec):
        raise DynamicTableError("compile_table_model requires a TableSpec")
    source = _table_source(spec)
    _validate_table_source(source)
    namespace: dict[str, Any] = {"BaseModel": BaseModel, "date": date}
    # 源码由白名单标识符确定性生成，且已通过 _validate_table_source 的 AST 节点白名单。
    exec(compile(source, f"<dynamic-table:{spec.name}>", "exec"), namespace)
    model = cast(type[BaseModel], namespace[spec.name])
    # exec 得到的类其模块命名空间不含 `date`，显式重建以解析注解。
    model.model_rebuild(_types_namespace={"BaseModel": BaseModel, "date": date})
    return model


def validate_table_rows(spec: TableSpec, rows: Sequence[Mapping[str, Any]]) -> list[BaseModel]:
    """校验每行数据；未知键显式拒绝，必填缺失由 Pydantic 报错（不填默认值）。"""

    model = compile_table_model(spec)
    keys = {column.key for column in spec.columns}
    validated: list[BaseModel] = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise DynamicTableError(f"row {index} must be a mapping")
        unknown = set(row) - keys
        if unknown:
            raise DynamicTableError(f"row {index} has unknown columns: {sorted(unknown)}")
        try:
            validated.append(model.model_validate(dict(row)))
        except ValidationError as error:
            raise DynamicTableError(f"row {index} is invalid: {error}") from error
    return validated


def _excel_cell(value: object) -> object:
    """缺失值写空单元格；非日期/基础类型统一转文本，避免 openpyxl 拒绝未知类型。"""

    if value is None:
        return None
    if isinstance(value, (str, int, float, bool, date, datetime)):
        return value
    return str(value)


def export_table_xlsx(
    spec: TableSpec,
    rows: Sequence[Mapping[str, Any]],
    target: str | Path | None = None,
) -> bytes:
    """校验行数据后写 xlsx，返回字节；``target`` 给出时一并落盘（同步阻塞）。"""

    if not isinstance(spec, TableSpec):
        raise DynamicTableError("export_table_xlsx requires a TableSpec")
    validated = validate_table_rows(spec, rows)
    workbook = Workbook()
    try:
        sheet = workbook.active
        if sheet is None:  # pragma: no cover - 新建工作簿必有活动表
            raise DynamicTableError("workbook has no active sheet")
        sheet.title = spec.name[:31]
        sheet.append([column.header for column in spec.columns])
        for model in validated:
            sheet.append([_excel_cell(getattr(model, column.key)) for column in spec.columns])
        buffer = io.BytesIO()
        workbook.save(buffer)
        data = buffer.getvalue()
    finally:
        workbook.close()
    if target is not None:
        Path(target).write_bytes(data)
    return data
