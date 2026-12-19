"""动态列表编译与 Excel 直出（ADR-0021）单元测试。"""

from __future__ import annotations

import io
from datetime import datetime
from typing import Any, cast

import pytest
from openpyxl import load_workbook

from services.agent_service.dynamic_table import (
    DynamicTableError,
    TableColumn,
    TableSpec,
    _excel_cell,
    _validate_table_source,
    compile_table_model,
    export_table_xlsx,
    validate_table_rows,
)

pytestmark = pytest.mark.unit


def _spec(*, required: bool = False) -> TableSpec:
    return TableSpec(
        name="StockCompareTable",
        columns=(
            TableColumn(key="ts_code", label="代码", value_type="str", required=True),
            TableColumn(key="pe", label="市盈率", value_type="float", required=required),
            TableColumn(key="score", label="评分", value_type="float", required=required),
        ),
    )


class TestTableSpecValidation:
    def test_accepts_well_formed_spec(self) -> None:
        spec = _spec()
        assert [column.key for column in spec.columns] == ["ts_code", "pe", "score"]

    @pytest.mark.parametrize("bad_key", ["1abc", "a-b", "Upper", "中文", ""])
    def test_rejects_illegal_identifier(self, bad_key: str) -> None:
        with pytest.raises(DynamicTableError, match="snake_case"):
            TableColumn(key=bad_key)

    @pytest.mark.parametrize("reserved", ["class", "_private", "model_config"])
    def test_rejects_reserved_key(self, reserved: str) -> None:
        with pytest.raises(DynamicTableError, match="reserved"):
            TableColumn(key=reserved)

    def test_rejects_unknown_value_type(self) -> None:
        with pytest.raises(DynamicTableError, match="value_type"):
            TableColumn(key="a", value_type=cast(Any, "bytes"))

    def test_rejects_non_text_label(self) -> None:
        with pytest.raises(DynamicTableError, match="label must be text"):
            TableColumn(key="a", label=cast(Any, 1))

    def test_rejects_non_bool_required(self) -> None:
        with pytest.raises(DynamicTableError, match="required must be a bool"):
            TableColumn(key="a", required=cast(Any, "yes"))

    def test_rejects_too_many_columns(self) -> None:
        with pytest.raises(DynamicTableError, match="at most 64 columns"):
            TableSpec(name="Wide", columns=tuple(TableColumn(key=f"c{index}") for index in range(65)))

    def test_rejects_non_column_entries(self) -> None:
        with pytest.raises(DynamicTableError, match="must be TableColumn"):
            TableSpec(name="Bad", columns=(cast(Any, "a"),))

    def test_rejects_empty_columns(self) -> None:
        with pytest.raises(DynamicTableError, match="at least one column"):
            TableSpec(name="Empty", columns=())

    def test_rejects_duplicate_keys(self) -> None:
        with pytest.raises(DynamicTableError, match="duplicate column keys"):
            TableSpec(name="Dup", columns=(TableColumn(key="a"), TableColumn(key="a", label="b")))

    def test_rejects_duplicate_labels(self) -> None:
        with pytest.raises(DynamicTableError, match="duplicate column labels"):
            TableSpec(
                name="DupLabel",
                columns=(TableColumn(key="a", label="同名"), TableColumn(key="b", label="同名")),
            )

    def test_rejects_non_pascal_case_name(self) -> None:
        with pytest.raises(DynamicTableError, match="PascalCase"):
            TableSpec(name="bad_name", columns=(TableColumn(key="a"),))


class TestAstGuard:
    def test_accepts_generated_source(self) -> None:
        _validate_table_source("from pydantic import BaseModel\n\nclass T(BaseModel):\n    a: str\n")

    @pytest.mark.parametrize(
        "source",
        [
            "import os\nos.system('x')\n",
            "from pydantic import BaseModel\n\nclass T(BaseModel):\n    a: str = print('x')\n",
            "from pydantic import BaseModel\n\nclass T(BaseModel):\n    a: list[int]\n",
            "from pydantic import BaseModel\n\n@evil\nclass T(BaseModel):\n    a: str\n",
            "from pydantic import BaseModel\n\nclass T(BaseModel, object):\n    a: str\n",
        ],
    )
    def test_rejects_disallowed_source(self, source: str) -> None:
        with pytest.raises(
            DynamicTableError,
            match="exactly an import|disallowed AST node|decorators|subclass BaseModel",
        ):
            _validate_table_source(source)

    def test_rejects_non_whitelisted_union_annotation(self) -> None:
        with pytest.raises(DynamicTableError, match="whitelisted type"):
            _validate_table_source("from pydantic import BaseModel\n\nclass T(BaseModel):\n    a: int | str\n")

    def test_rejects_unknown_annotation_name(self) -> None:
        with pytest.raises(DynamicTableError, match="unsupported annotation"):
            _validate_table_source("from pydantic import BaseModel\n\nclass T(BaseModel):\n    a: Foo\n")

    def test_rejects_foreign_import(self) -> None:
        with pytest.raises(DynamicTableError, match="only `from pydantic import BaseModel`"):
            _validate_table_source("from os import BaseModel\n\nclass T(BaseModel):\n    a: str\n")

    def test_rejects_missing_import_statement(self) -> None:
        with pytest.raises(DynamicTableError, match="exactly an import and a class"):
            _validate_table_source("from pydantic import BaseModel")

    def test_rejects_aliased_import(self) -> None:
        with pytest.raises(DynamicTableError, match="only `from pydantic import BaseModel`"):
            _validate_table_source("from pydantic import BaseModel as BM\n\nclass T(BaseModel):\n    a: str\n")

    def test_rejects_non_class_second_statement(self) -> None:
        with pytest.raises(DynamicTableError, match="must define a class"):
            _validate_table_source("from pydantic import BaseModel\n\nfrom pydantic import BaseModel")

    def test_rejects_non_none_field_default(self) -> None:
        with pytest.raises(DynamicTableError, match="default must be None or absent"):
            _validate_table_source("from pydantic import BaseModel\n\nclass T(BaseModel):\n    a: str = 'x'\n")


class TestCompileAndValidate:
    def test_compiled_model_has_expected_fields(self) -> None:
        model = compile_table_model(_spec())
        assert set(model.model_fields) == {"ts_code", "pe", "score"}
        assert model.model_fields["pe"].is_required() is False

    def test_required_column_is_required(self) -> None:
        model = compile_table_model(_spec())
        assert model.model_fields["ts_code"].is_required() is True

    def test_optional_missing_is_none_not_zero(self) -> None:
        """R21：缺失业务字段保持 None，不填 0 分。"""

        validated = validate_table_rows(_spec(), [{"ts_code": "600000.SH"}])
        assert validated[0].model_dump() == {"ts_code": "600000.SH", "pe": None, "score": None}

    def test_required_missing_raises(self) -> None:
        with pytest.raises(DynamicTableError, match="row 0 is invalid"):
            validate_table_rows(_spec(), [{"pe": 12.0}])

    def test_unknown_column_raises(self) -> None:
        with pytest.raises(DynamicTableError, match="unknown columns"):
            validate_table_rows(_spec(), [{"ts_code": "600000.SH", "extra": 1}])

    def test_non_mapping_row_raises(self) -> None:
        with pytest.raises(DynamicTableError, match="row 0 must be a mapping"):
            validate_table_rows(_spec(), [cast(Any, ["600000.SH"])])

    def test_compile_requires_table_spec(self) -> None:
        with pytest.raises(DynamicTableError, match="requires a TableSpec"):
            compile_table_model(cast(Any, {"name": "X"}))


class TestExportXlsx:
    def test_writes_headers_and_rows(self) -> None:
        rows = [
            {"ts_code": "600000.SH", "pe": 6.5, "score": 88.0},
            {"ts_code": "000001.SZ", "pe": None, "score": None},
        ]
        data = export_table_xlsx(_spec(), rows)

        sheet = load_workbook(io.BytesIO(data)).active
        assert sheet is not None
        assert [cell.value for cell in sheet[1]] == ["代码", "市盈率", "评分"]
        assert [cell.value for cell in sheet[2]] == ["600000.SH", 6.5, 88.0]
        # R21：缺失值写空单元格，不写 0。
        assert [cell.value for cell in sheet[3]] == ["000001.SZ", None, None]

    def test_bool_and_date_cells(self) -> None:
        spec = TableSpec(
            name="FlagTable",
            columns=(
                TableColumn(key="name", value_type="str", required=True),
                TableColumn(key="hold", value_type="bool"),
                TableColumn(key="as_of", value_type="date"),
            ),
        )
        data = export_table_xlsx(spec, [{"name": "x", "hold": True, "as_of": "2026-12-09"}])

        sheet = load_workbook(io.BytesIO(data)).active
        assert sheet is not None
        assert sheet["B2"].value is True
        assert sheet["C2"].value == datetime(2026, 12, 9, 0, 0)

    def test_writes_target_file(self, tmp_path) -> None:
        target = tmp_path / "table.xlsx"
        data = export_table_xlsx(_spec(), [{"ts_code": "600000.SH"}], target)

        assert target.read_bytes() == data
        sheet = load_workbook(target).active
        assert sheet is not None
        assert sheet.title == "StockCompareTable"

    def test_export_requires_table_spec(self) -> None:
        with pytest.raises(DynamicTableError, match="requires a TableSpec"):
            export_table_xlsx(cast(Any, {"name": "X"}), [])

    def test_unknown_cell_type_is_rendered_as_text(self) -> None:
        assert _excel_cell({"a": 1}) == "{'a': 1}"
