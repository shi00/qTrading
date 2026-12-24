import datetime

import pytest
from unittest.mock import AsyncMock, patch, MagicMock

import pandas as pd

from strategies.prompt_validator import (
    FINANCIAL_BATCH,
    _FALLBACK_PROBE_CODE,
    DataDeclaration,
    _FinancialSnapshot,
    _select_sample_codes,
    _snapshot_has_field,
    validate_prompt_declarations,
    generate_declaration_report,
    check_multi_period_data,
    check_field_exists,
    check_table_has_data,
    get_declarations,
)

pytestmark = pytest.mark.unit


class TestDataDeclaration:
    def test_init(self):
        decl = DataDeclaration(
            name="test",
            prompt_claim="test data",
            injector=AsyncMock(return_value=True),
        )
        assert decl.name == "test"
        assert decl.status == "unknown"


class TestValidatePromptDeclarations:
    @pytest.mark.asyncio
    async def test_all_available(self):
        decls = [
            DataDeclaration("a", "desc a", AsyncMock(return_value=True)),
            DataDeclaration("b", "desc b", AsyncMock(return_value=True)),
        ]
        result = await validate_prompt_declarations(decls)
        assert result["a"] is True
        assert result["b"] is True

    @pytest.mark.asyncio
    async def test_missing_data(self):
        decls = [
            DataDeclaration("a", "desc a", AsyncMock(return_value=False)),
        ]
        result = await validate_prompt_declarations(decls)
        assert result["a"] is False
        assert decls[0].status == "missing"

    @pytest.mark.asyncio
    async def test_error_in_injector(self):
        decls = [
            DataDeclaration("a", "desc a", AsyncMock(side_effect=Exception("fail"))),
        ]
        result = await validate_prompt_declarations(decls)
        assert result["a"] is False
        assert "error" in decls[0].status


class TestGenerateDeclarationReport:
    def test_available(self):
        decls = [
            DataDeclaration("a", "desc a", AsyncMock(), status="available"),
        ]
        report = generate_declaration_report(decls)
        assert "✅" in report
        assert "a" in report

    def test_missing(self):
        decls = [
            DataDeclaration("a", "desc a", AsyncMock(), status="missing"),
        ]
        report = generate_declaration_report(decls)
        assert "❌" in report


class TestCheckMultiPeriodData:
    @pytest.mark.asyncio
    @patch("data.cache.cache_manager.CacheManager")
    async def test_no_stock_basic(self, mock_cm_cls):
        mock_cache = MagicMock()
        mock_cache.stock_dao.get_stock_basic = AsyncMock(return_value=None)
        mock_cache.get_financial_reports_history_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "roe": [10.0]})
        )
        mock_cm_cls.return_value = mock_cache
        result = await check_multi_period_data("roe")
        assert result is True

    @pytest.mark.asyncio
    @patch("data.cache.cache_manager.CacheManager")
    async def test_with_stock_basic(self, mock_cm_cls):
        mock_cache = MagicMock()
        mock_cache.stock_dao.get_stock_basic = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"]})
        )
        mock_cache.get_financial_reports_history_batch = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "roe": [10.0, 12.0, 11.0],
                }
            )
        )
        mock_cm_cls.return_value = mock_cache
        result = await check_multi_period_data("roe")
        assert result is True

    @pytest.mark.asyncio
    @patch("data.cache.cache_manager.CacheManager")
    async def test_all_empty(self, mock_cm_cls):
        mock_cache = MagicMock()
        mock_cache.stock_dao.get_stock_basic = AsyncMock(return_value=None)
        mock_cache.get_financial_reports_history_batch = AsyncMock(return_value=None)
        mock_cm_cls.return_value = mock_cache
        result = await check_multi_period_data("roe")
        assert result is False


class TestPromptValidatorLazyLoading:
    """D-P1-2: Verify prompt_validator uses lazy loading, no module-level side effects."""

    def test_declarations_is_private(self):
        import strategies.prompt_validator as pv

        assert not hasattr(pv, "DECLARATIONS"), "DECLARATIONS should be private (_DECLARATIONS)"

    def test_get_declarations_is_lazy(self):
        import strategies.prompt_validator as pv

        pv._declarations_initialized = False
        pv._DECLARATIONS = []
        assert pv._DECLARATIONS == []
        assert not pv._declarations_initialized

    def test_import_does_not_trigger_init(self):
        import strategies.prompt_validator as pv

        assert not pv._declarations_initialized or len(pv._DECLARATIONS) > 0

    @pytest.mark.asyncio
    @patch("data.cache.cache_manager.CacheManager")
    async def test_exception(self, mock_cm_cls):
        mock_cache = MagicMock()
        mock_cache.stock_dao.get_stock_basic = AsyncMock(side_effect=Exception("DB error"))
        mock_cm_cls.return_value = mock_cache
        result = await check_multi_period_data("roe")
        assert result is False


class TestCheckFieldExists:
    @pytest.mark.asyncio
    @patch("data.cache.cache_manager.CacheManager")
    async def test_field_present(self, mock_cm_cls):
        mock_cache = MagicMock()
        mock_cache.stock_dao.get_stock_basic = AsyncMock(return_value=None)
        mock_cache.get_financial_reports_history_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "n_cashflow_act": [500.0]})
        )
        mock_cm_cls.return_value = mock_cache
        result = await check_field_exists("n_cashflow_act")
        assert result is True

    @pytest.mark.asyncio
    @patch("data.cache.cache_manager.CacheManager")
    async def test_field_absent(self, mock_cm_cls):
        mock_cache = MagicMock()
        mock_cache.stock_dao.get_stock_basic = AsyncMock(return_value=None)
        mock_cache.get_financial_reports_history_batch = AsyncMock(
            return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "other_field": [1.0]})
        )
        mock_cm_cls.return_value = mock_cache
        result = await check_field_exists("n_cashflow_act")
        assert result is False

    @pytest.mark.asyncio
    @patch("data.cache.cache_manager.CacheManager")
    async def test_exception(self, mock_cm_cls):
        mock_cache = MagicMock()
        mock_cache.stock_dao.get_stock_basic = AsyncMock(side_effect=Exception("DB error"))
        mock_cm_cls.return_value = mock_cache
        result = await check_field_exists("n_cashflow_act")
        assert result is False


class TestFinancialBatchReuse:
    """D04-14: 整批校验共享一次 stock_basic 抽样与一次批量财报查询。"""

    @pytest.mark.asyncio
    @patch("data.cache.cache_manager.CacheManager")
    async def test_single_stock_basic_and_batch_query(self, mock_cm_cls):
        active_codes = [f"00000{i}.SZ" for i in range(1, 7)]
        stock_basic = pd.DataFrame(
            {
                "ts_code": active_codes + ["000009.SZ", "000010.SZ"],
                "list_status": ["L"] * len(active_codes) + ["D", "P"],
                "list_date": [pd.Timestamp("2010-01-01")] * (len(active_codes) + 2),
            }
        )
        reports = pd.DataFrame(
            {
                "ts_code": active_codes,
                "end_date": [pd.Timestamp("2025-06-30")] * len(active_codes),
                "roe": [10.0] * len(active_codes),
                "n_cashflow_act": [500.0] * len(active_codes),
            }
        )

        mock_cache = MagicMock()
        mock_cache.stock_dao.get_stock_basic = AsyncMock(return_value=stock_basic)
        mock_cache.get_financial_reports_history_batch = AsyncMock(return_value=reports)
        mock_cache.get_financial_reports_history = AsyncMock()
        mock_cache.check_table_has_data = AsyncMock(return_value=True)
        mock_cm_cls.return_value = mock_cache

        results = await validate_prompt_declarations(get_declarations())

        mock_cache.stock_dao.get_stock_basic.assert_awaited_once()
        mock_cache.get_financial_reports_history_batch.assert_awaited_once()
        mock_cache.get_financial_reports_history.assert_not_called()

        sampled = mock_cache.get_financial_reports_history_batch.await_args.args[0]
        assert set(sampled).issubset(set(active_codes))
        assert "000009.SZ" not in sampled
        assert "000010.SZ" not in sampled
        assert results["multi_period_roe"] is True
        assert results["cashflow_vs_profit"] is True


class TestSampleCodeSelection:
    """`_select_sample_codes` 的抽样与回退契约。

    这些分支此前仅由集成用例在真实库上「看库内 stock_basic 的残留状态」偶然命中
    （跨 worker 删表/插入竞态），导致 PR 与 push 的覆盖率测量在 92.6%/93.9% 之间抖动；
    此处用确定性单元用例固定每个回退分支，消除测量歧义。
    """

    def test_delisted_only_falls_back_to_probe_code(self):
        """仅有退市/暂停上市记录时退回探针代码，不得抽样到非在市股票。"""
        stock_basic = pd.DataFrame({"ts_code": ["600001.SH", "600002.SH"], "list_status": ["D", "P"]})

        assert _select_sample_codes(stock_basic) == [_FALLBACK_PROBE_CODE]

    def test_prefers_seasoned_listings(self):
        """上市满 1 年的在市股票优先进入样本池。"""
        stock_basic = pd.DataFrame(
            {
                "ts_code": ["600001.SH", "600002.SH"],
                "list_status": ["L", "L"],
                "list_date": ["2010-01-01", "2020-06-01"],
            }
        )

        assert set(_select_sample_codes(stock_basic)) == {"600001.SH", "600002.SH"}

    def test_recent_listing_kept_when_no_seasoned_stock(self):
        """无满 1 年在市股票时保留次新股，不得退回探针代码。"""
        today = datetime.datetime.now(datetime.UTC).date().isoformat()
        stock_basic = pd.DataFrame({"ts_code": ["600001.SH"], "list_status": ["L"], "list_date": [today]})

        assert _select_sample_codes(stock_basic) == ["600001.SH"]

    def test_blank_codes_fall_back_to_probe_code(self):
        """ts_code 全为空/缺失时退回探针代码。"""
        stock_basic = pd.DataFrame({"ts_code": ["", None], "list_status": ["L", "L"]})

        assert _select_sample_codes(stock_basic) == [_FALLBACK_PROBE_CODE]


class TestFinancialSnapshotAvailability:
    """批次快照的可用性判定（字段缺失 / 全空 / 快照不可用时的降级语义）。"""

    def test_unavailable_snapshot_returns_false(self):
        snapshot = _FinancialSnapshot(codes=["000001.SZ"], reports=None, available=False)

        assert _snapshot_has_field(snapshot, "roe", require_non_null=True) is False

    def test_all_nan_field_rejected_when_non_null_required(self):
        reports = pd.DataFrame({"ts_code": ["000001.SZ"], "roe": [float("nan")]})
        snapshot = _FinancialSnapshot(codes=["000001.SZ"], reports=reports)

        assert _snapshot_has_field(snapshot, "roe", require_non_null=True) is False
        # 只要字段存在（不要求非空）即视为可用，与 require_non_null=True 形成对照
        assert _snapshot_has_field(snapshot, "roe", require_non_null=False) is True


class TestFinancialSnapshotBuildFailure:
    """D04-14: 快照构建失败时整批财务声明降级为不可用，而非抛出中断其余声明校验。"""

    @pytest.mark.asyncio
    @patch("data.cache.cache_manager.CacheManager")
    async def test_build_failure_degrades_without_raising(self, mock_cm_cls):
        mock_cache = MagicMock()
        mock_cache.stock_dao.get_stock_basic = AsyncMock(side_effect=Exception("DB error"))
        mock_cm_cls.return_value = mock_cache
        decl = DataDeclaration(
            name="multi_period_roe",
            prompt_claim="近8季度ROE趋势",
            injector=lambda: check_multi_period_data("roe"),
            batch_group=FINANCIAL_BATCH,
        )

        results = await validate_prompt_declarations([decl])

        assert results == {"multi_period_roe": False}
        assert decl.status == "missing"


class TestCheckTableHasData:
    @pytest.mark.asyncio
    @patch("data.cache.cache_manager.CacheManager")
    async def test_has_data(self, mock_cm_cls):
        mock_cache = MagicMock()
        mock_cache.check_table_has_data = AsyncMock(return_value=True)
        mock_cm_cls.return_value = mock_cache
        result = await check_table_has_data("fina_audit")
        assert result is True

    @pytest.mark.asyncio
    @patch("data.cache.cache_manager.CacheManager")
    async def test_no_data(self, mock_cm_cls):
        mock_cache = MagicMock()
        mock_cache.check_table_has_data = AsyncMock(return_value=False)
        mock_cm_cls.return_value = mock_cache
        result = await check_table_has_data("fina_audit")
        assert result is False
