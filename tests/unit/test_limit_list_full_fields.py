"""
LimitList 完整字段保存守护测试

背景：limit_list_d 接口（Tushare doc_id=298）官方文档定义 18 个输出字段。
此前项目仅保存 10 个字段，遗漏 8 个 API 实际返回的字段（industry, amount,
limit_amount, float_mv, total_mv, turnover_ratio, up_stat, limit_times），
导致后续策略层需要这些字段时无法直接读取，必须重新调 API。

本测试守护"API 返回的全部字段必须落表"原则，防止字段再次缺失。

注：amp/fc_ratio/fl_ratio/strth 属于旧 limit_list 接口，limit_list_d
不提供，由 test_limit_list_dead_columns.py 守护其永久删除状态。

Run: pytest tests/unit/test_limit_list_full_fields.py -v
"""

import json
import re
from pathlib import Path

import pytest

from data.external.tushare_client import TushareClient
from data.persistence.models import LimitList

from tests._helpers import extract_fields_from_api_method


pytestmark = pytest.mark.unit


# limit_list_d 接口（Tushare doc_id=298）官方定义的全部 18 个输出字段
# 顺序按官方文档列示，与 ORM 字段顺序无关
# 注：这是 Tushare API 字段名，用于校验 get_limit_list 的 fields 参数
EXPECTED_LIMIT_LIST_FIELDS: set[str] = {
    "trade_date",
    "ts_code",
    "industry",
    "name",
    "close",
    "pct_chg",
    "amount",
    "limit_amount",
    "float_mv",
    "total_mv",
    "turnover_ratio",
    "fd_amount",
    "first_time",
    "last_time",
    "open_times",
    "up_stat",
    "limit_times",
    "limit",
}

# R17: limit 是 SQL 保留字，ORM 通过 Column(name="limit_type") 映射数据库列名，
# data_dictionary 同步使用 limit_type 作为键。本映射用于 API 字段名 → 数据库列名转换。
API_TO_ORM_COLUMN_MAP: dict[str, str] = {"limit": "limit_type"}

# 2026-06-27 新增的 8 个字段（此前未保存）
NEWLY_ADDED_FIELDS: set[str] = {
    "industry",
    "amount",
    "limit_amount",
    "float_mv",
    "total_mv",
    "turnover_ratio",
    "up_stat",
    "limit_times",
}

# 新增字段对应的 i18n 键（data_dictionary 中映射的目标）
# col_industry/col_amount/col_float_mv/col_total_mv 已在 COMMON_COLUMNS 中，
# 由 test_i18n_keys_completeness.py 守护；本测试仅守护 limit_list 表特有的 4 个新增 i18n 键
NEW_I18N_KEYS: set[str] = {"col_limit_amount", "col_turnover_ratio", "col_up_stat", "col_limit_times"}

# ORM 元字段，不参与 API 字段对齐
ORM_META_COLUMNS: set[str] = {"updated_at", "created_at"}


class TestLimitListFullFields:
    """验证 limit_list_d 接口的 18 个字段全部落表，防止再出现"干一半"问题。"""

    def test_orm_contains_all_18_fields(self) -> None:
        """ORM 必须包含 limit_list_d 接口的全部 18 个数据字段。

        缺失任一字段意味着 _save_upsert 写入时该列会被忽略，导致数据丢失。
        R17: limit 是 SQL 保留字，ORM 通过 Column(name="limit_type") 映射数据库列名，
        故检查时需将 API 字段名 limit 转换为数据库列名 limit_type。
        """
        orm_cols = {c.name for c in LimitList.__table__.columns} - ORM_META_COLUMNS
        expected_orm_cols = {API_TO_ORM_COLUMN_MAP.get(f, f) for f in EXPECTED_LIMIT_LIST_FIELDS}
        missing = expected_orm_cols - orm_cols
        assert not missing, (
            f"LimitList ORM 缺失 limit_list_d 接口字段 {missing}，会导致 _save_upsert 写入时丢失这些数据"
        )

    def test_api_fields_requests_all_18_fields(self) -> None:
        """get_limit_list 的 fields 参数必须请求全部 18 个字段。

        缺失任一字段意味着 Tushare 不会返回该字段，DataFrame 中无对应列。
        """
        api_fields = extract_fields_from_api_method(TushareClient.get_limit_list)
        # 防御 helper 静默失败导致空真通过
        assert api_fields, "extract_fields_from_api_method 返回空集，可能 helper 失败导致断言空真通过"
        missing = EXPECTED_LIMIT_LIST_FIELDS - api_fields
        assert not missing, (
            f"get_limit_list fields 参数未请求 limit_list_d 接口字段 {missing}，"
            f"Tushare 不会返回这些字段，DataFrame 中无对应列"
        )

    def test_data_dictionary_contains_all_18_fields(self) -> None:
        """data_dictionary（OSS-01 派生自 ORM）必须包含 limit_list 表全部 18 个字段。

        缺失映射会导致 UI 展示时找不到对应 i18n 键，影响数据透明度。
        R17: data_dictionary 键使用数据库列名（limit_type），需将 API 字段名 limit 转换。
        """
        from data.data_dictionary import columns_of

        dict_cols = columns_of("limit_list")
        expected_orm_cols = {API_TO_ORM_COLUMN_MAP.get(f, f) for f in EXPECTED_LIMIT_LIST_FIELDS}
        missing = expected_orm_cols - dict_cols
        assert not missing, f"columns_of('limit_list') 缺失字段 {missing}"

    @pytest.mark.parametrize("locale_folder", ["zh_CN", "en_US"])
    def test_locale_contains_new_i18n_keys(self, locale_folder: str) -> None:
        """i18n 资源文件必须包含新增字段对应的 i18n 键。

        col_industry/col_amount/col_float_mv/col_total_mv 已被其他表复用，
        无需新增；只需守护 col_limit_amount/col_turnover_ratio/col_up_stat/col_limit_times。
        """
        strings_path = Path(__file__).resolve().parents[2] / "locales" / locale_folder / "strings.json"
        with open(strings_path, encoding="utf-8") as f:
            strings = json.load(f)
        missing = NEW_I18N_KEYS - set(strings.keys())
        assert not missing, f"locales/{locale_folder}/strings.json 缺失新增 i18n 键 {missing}"


class TestAlembicBaselineLimitList:
    """验证初始基线完整包含 limit_list 的 8 个扩展字段（原 0004 的净 DDL）。"""

    _BASELINE_PATH = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0055_initial_schema_baseline.py"

    def _limit_list_block(self) -> str:
        source = self._BASELINE_PATH.read_text(encoding="utf-8")
        match = re.search(r"CREATE TABLE public\.limit_list \((.*?)\n\s*\);", source, re.DOTALL)
        assert match, "未在 0055_initial_schema_baseline.py 中找到 limit_list 表定义"
        return match.group(1)

    def test_baseline_includes_all_new_fields(self) -> None:
        """基线必须包含全部 8 个扩展字段。

        缺失任一字段意味着新库的 limit_list 表没有该列，新数据写入会因列不存在而失败。
        """
        block = self._limit_list_block()
        columns = {name for name in re.findall(r"(?m)^\s+(\w+)\s", block) if name != "CONSTRAINT"}

        missing = NEWLY_ADDED_FIELDS - columns
        assert not missing, f"基线 limit_list 表缺少扩展字段 {missing}"

    def test_baseline_is_single_head(self) -> None:
        """合一后迁移链只有单一 head：revision='0055' 且 down_revision=None。"""
        source = self._BASELINE_PATH.read_text(encoding="utf-8")

        revision_match = re.search(r'^revision\s*=\s*"(\w+)"', source, re.MULTILINE)
        assert revision_match and revision_match.group(1) == "0055"
        assert re.search(r"^down_revision\s*=\s*None", source, re.MULTILINE), (
            "基线必须是迁移链唯一根（down_revision = None）"
        )
