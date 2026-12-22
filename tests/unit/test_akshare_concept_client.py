"""Unit tests for AkshareConceptClient singleton (Task 2.1).

Covers:
- Singleton identity & _reset_singleton semantics (R7, R15)
- get_concept_list / get_concept_constituents happy path via ThreadPoolManager mock (R16)
- TokenBucket.consume_async rate limiting is invoked before each call
- CancelledError propagates (R2)
"""

import asyncio
import logging
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from data.external.akshare_concept_client import AkshareConceptClient

pytestmark = pytest.mark.unit


@pytest.fixture
def client_with_mocks():
    """Build an AkshareConceptClient with patched ThreadPoolManager and TokenBucket.

    Returns (client, mock_tpm, mock_bucket, mock_ak). The akshare module is
    lazily imported inside the client via _get_akshare; patching that method
    avoids any real akshare import during tests.
    """
    mock_ak = MagicMock()
    mock_ak.stock_board_concept_name_em.return_value = pd.DataFrame({"板块名称": ["锂电池"], "板块代码": ["BK0573"]})
    mock_ak.stock_board_concept_cons_em.return_value = pd.DataFrame({"代码": ["300750"], "名称": ["宁德时代"]})

    mock_bucket = MagicMock()
    mock_bucket.consume_async = AsyncMock()

    mock_tpm = MagicMock()
    # run_async must be awaitable and return whatever the submitted func returns.
    mock_tpm.run_async = AsyncMock(side_effect=lambda task_type, func, *args, **kwargs: func())

    with (
        patch.object(AkshareConceptClient, "_get_akshare", return_value=mock_ak),
        # review08-B4-FIND-04: 客户端不再缓存实例桶，改为调用时动态解析模块级
        # getter，故此处 patch 模块内的 get_akshare_rate_limiter。
        patch("data.external.akshare_concept_client.get_akshare_rate_limiter", return_value=mock_bucket),
        patch("data.external.akshare_concept_client.ThreadPoolManager", return_value=mock_tpm),
    ):
        client = AkshareConceptClient()
        yield client, mock_tpm, mock_bucket, mock_ak


class TestSingletonIdentity:
    def test_same_instance_returned(self):
        c1 = AkshareConceptClient()
        c2 = AkshareConceptClient()
        assert c1 is c2

    def test_reset_singleton_clears_instance(self):
        AkshareConceptClient()
        assert AkshareConceptClient._instance is not None
        AkshareConceptClient._reset_singleton()
        assert AkshareConceptClient._instance is None

    def test_reset_singleton_creates_new_instance(self):
        c1 = AkshareConceptClient()
        AkshareConceptClient._reset_singleton()
        c2 = AkshareConceptClient()
        assert c1 is not c2

    def test_reset_singleton_clears_initialized_flag(self):
        AkshareConceptClient()
        assert AkshareConceptClient._initialized is True
        AkshareConceptClient._reset_singleton()
        assert AkshareConceptClient._initialized is False

    def test_repeated_construction_initializes_once(self):
        """R003-D03-11：``_initialized`` 是类级唯一权威，二次构造不得重复初始化。

        旧实现由 ``__new__`` 写实例属性、``__init__`` 读实例属性却写类属性，实例属性
        恒为 False，每次取单例都会重跑初始化（日志可见 3 次构造 = 3 次初始化）。
        """
        AkshareConceptClient._reset_singleton()
        with patch("data.external.akshare_concept_client.logger.info") as mock_info:
            AkshareConceptClient()
            AkshareConceptClient()
            AkshareConceptClient()

        assert mock_info.call_count == 1
        assert AkshareConceptClient._initialized is True

    def test_no_instance_level_initialized_shadow(self):
        """构造后不得残留实例级 ``_initialized``（避免与类级标志分叉）。"""
        AkshareConceptClient._reset_singleton()
        client = AkshareConceptClient()
        assert "_initialized" not in client.__dict__


class TestOutboundTimeout:
    """R003-D03-11：出站请求必须限时，超时按项目分类规范转译为可重试 TimeoutError。"""

    @pytest.fixture
    def client_with_hanging_pool(self):
        """ThreadPoolManager.run_async 永不返回，模拟 AKShare 网络挂起。"""
        mock_bucket = MagicMock()
        mock_bucket.consume_async = AsyncMock()

        async def _never_returns(task_type, func, *args, **kwargs):
            await asyncio.Event().wait()

        mock_tpm = MagicMock()
        mock_tpm.run_async = AsyncMock(side_effect=_never_returns)

        with (
            patch.object(AkshareConceptClient, "_get_akshare", return_value=MagicMock()),
            patch("data.external.akshare_concept_client.get_akshare_rate_limiter", return_value=mock_bucket),
            patch("data.external.akshare_concept_client.ThreadPoolManager", return_value=mock_tpm),
        ):
            yield AkshareConceptClient()

    @pytest.mark.asyncio
    async def test_concept_list_times_out(self, client_with_hanging_pool, monkeypatch):
        from data.external import akshare_concept_client as cc_mod
        from utils.error_classifier import classify_error, classify_severity

        monkeypatch.setattr(cc_mod, "AKSHARE_CONCEPT_REQUEST_TIMEOUT_SECONDS", 0.05)

        with pytest.raises(TimeoutError) as exc_info:
            await client_with_hanging_pool.get_concept_list()

        assert "timed out" in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, TimeoutError)
        # 转译后可被统一分类识别为 timeout / 可重试，而非 unknown。
        assert classify_error(exc_info.value)["code"] == "timeout"
        assert classify_severity(exc_info.value) == "recoverable"

    @pytest.mark.asyncio
    async def test_concept_constituents_times_out(self, client_with_hanging_pool, monkeypatch):
        from data.external import akshare_concept_client as cc_mod

        monkeypatch.setattr(cc_mod, "AKSHARE_CONCEPT_REQUEST_TIMEOUT_SECONDS", 0.05)

        with pytest.raises(TimeoutError) as exc_info:
            await client_with_hanging_pool.get_concept_constituents(symbol="锂电池")

        assert "concept_constituents" in str(exc_info.value)
        assert "timed out" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_timeout_not_applied_when_fetch_returns(self, client_with_mocks, monkeypatch):
        """正常返回路径不受超时影响（不因 wait_for 包装改变返回值语义）。"""
        from data.external import akshare_concept_client as cc_mod

        monkeypatch.setattr(cc_mod, "AKSHARE_CONCEPT_REQUEST_TIMEOUT_SECONDS", 5.0)
        client, _mock_tpm, _mock_bucket, _mock_ak = client_with_mocks

        df = await client.get_concept_list()

        assert isinstance(df, pd.DataFrame)
        assert list(df["板块代码"]) == ["BK0573"]


class TestAtexitCleanup:
    def test_atexit_cleanup_no_error_when_instance_none(self):
        """_atexit_cleanup must not raise when _instance is None."""
        AkshareConceptClient._reset_singleton()
        # Should not raise
        AkshareConceptClient._atexit_cleanup()

    def test_atexit_cleanup_no_error_when_instance_present(self):
        """_atexit_cleanup must not raise when instance exists (no-op for stateless client)."""
        AkshareConceptClient()
        # Should not raise
        AkshareConceptClient._atexit_cleanup()


class TestGetConceptList:
    @pytest.mark.asyncio
    async def test_returns_dataframe(self, client_with_mocks):
        client, mock_tpm, mock_bucket, mock_ak = client_with_mocks
        df = await client.get_concept_list()
        assert isinstance(df, pd.DataFrame)
        assert "板块名称" in df.columns
        mock_ak.stock_board_concept_name_em.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_rate_limiter_consumed_before_call(self, client_with_mocks):
        client, mock_tpm, mock_bucket, mock_ak = client_with_mocks
        await client.get_concept_list()
        mock_bucket.consume_async.assert_awaited_once_with(1)

    @pytest.mark.asyncio
    async def test_submitted_to_io_pool(self, client_with_mocks):
        client, mock_tpm, mock_bucket, mock_ak = client_with_mocks
        await client.get_concept_list()
        mock_tpm.run_async.assert_awaited_once()
        # First positional arg is TaskType.IO (R16 compliance)
        from utils.thread_pool import TaskType

        args, _ = mock_tpm.run_async.call_args
        assert args[0] is TaskType.IO


class TestConceptListCacheInvalidation:
    """B1: AKShare 概念列表 lru_cache 进程级缓存必须在每次 fetch 前清理.

    复刻 akshare ``stock_board_concept_em.py`` 的真实缓存语义：内部
    ``__stock_board_concept_name_em`` 持有单个缓存 DataFrame，直到
    ``cache_clear`` 才被重置；每次真实取数返回不同内容，用于观察缓存是否被清理。
    """

    def _install_fake_em_module(self, monkeypatch: pytest.MonkeyPatch, em: object) -> None:
        """让 ``_clear_concept_list_cache`` 的 ``importlib.import_module`` 命中 fake.

        ``_clear_concept_list_cache`` 经 ``importlib.import_module`` 动态解析私有模块，
        该函数优先返回 ``sys.modules`` 中的条目，故只需覆盖模块键；测试后自动还原。
        """
        monkeypatch.setitem(sys.modules, "akshare.stock.board.stock_board_concept_em", em)

    @pytest.mark.asyncio
    async def test_second_call_refetches_after_cache_clear(self, client_with_mocks, monkeypatch):
        """连续两次调用在数据源变化后能拿到新数据（缓存被清理则底层会重新取数）。"""
        client, mock_tpm, mock_bucket, mock_ak = client_with_mocks

        state = {"cached": None, "fetches": 0, "clears": 0}

        def _source() -> pd.DataFrame:
            state["fetches"] += 1
            return pd.DataFrame({"板块名称": [f"概念{state['fetches']}"], "板块代码": [f"BK{state['fetches']:04d}"]})

        def _em_internal():
            if state["cached"] is None:
                state["cached"] = _source()
            return state["cached"]

        def _em_cache_clear():
            state["clears"] += 1
            state["cached"] = None

        _em_internal.cache_clear = _em_cache_clear  # type: ignore[attr-defined]  # 注入 fakes 属性

        def _em_public():
            return _em_internal().copy()

        fake_em = SimpleNamespace(
            __stock_board_concept_name_em=_em_internal,
            stock_board_concept_name_em=_em_public,
        )
        self._install_fake_em_module(monkeypatch, fake_em)
        mock_ak.stock_board_concept_name_em = _em_public  # type: ignore[attr-defined]  # mock 注入

        df1 = await client.get_concept_list()
        df2 = await client.get_concept_list()

        assert df1["板块名称"].iloc[0] == "概念1"
        assert df2["板块名称"].iloc[0] == "概念2"
        assert df1["板块名称"].iloc[0] != df2["板块名称"].iloc[0]
        # 清理确实在每次 fetch 前发生，底层真实取数未被缓存跳过
        assert state["clears"] == 2
        assert state["fetches"] == 2

    @pytest.mark.asyncio
    async def test_cache_clear_degrades_safely_when_internal_missing(self, client_with_mocks, monkeypatch, caplog):
        """降级路径：akshare 内部函数缺失时不影响 fetch（仅告警），不抛异常。"""
        client, mock_tpm, mock_bucket, mock_ak = client_with_mocks
        # fake 模块只含公共入口、缺失 __stock_board_concept_name_em → AttributeError 被吞
        fake_em = SimpleNamespace(stock_board_concept_name_em=mock_ak.stock_board_concept_name_em)
        self._install_fake_em_module(monkeypatch, fake_em)

        with caplog.at_level(logging.WARNING, logger="data.external.akshare_concept_client"):
            df = await client.get_concept_list()
        assert isinstance(df, pd.DataFrame)
        mock_ak.stock_board_concept_name_em.assert_called_once_with()
        # 降级必须真的发出 WARNING：否则缓存清理失效会被静默吞没（B1 的失败模式）
        assert any("无法清理概念列表缓存" in rec.getMessage() for rec in caplog.records)


class TestGetConceptConstituents:
    @pytest.mark.asyncio
    async def test_returns_dataframe(self, client_with_mocks):
        client, mock_tpm, mock_bucket, mock_ak = client_with_mocks
        df = await client.get_concept_constituents(symbol="锂电池")
        assert isinstance(df, pd.DataFrame)
        assert "代码" in df.columns
        mock_ak.stock_board_concept_cons_em.assert_called_once_with(symbol="锂电池")

    @pytest.mark.asyncio
    async def test_rate_limiter_consumed_before_call(self, client_with_mocks):
        client, mock_tpm, mock_bucket, mock_ak = client_with_mocks
        await client.get_concept_constituents(symbol="锂电池")
        mock_bucket.consume_async.assert_awaited_once_with(1)

    @pytest.mark.asyncio
    async def test_symbol_passed_through(self, client_with_mocks):
        client, mock_tpm, mock_bucket, mock_ak = client_with_mocks
        await client.get_concept_constituents(symbol="光伏概念")
        mock_ak.stock_board_concept_cons_em.assert_called_once_with(symbol="光伏概念")


class TestRateLimiterConfig:
    def test_module_limiter_uses_1_qps_capacity_2(self):
        """共享 TokenBucket 必须配置为 1 QPS / capacity 2（突发吸收）。"""
        from data.external.akshare_rate_limiter import get_akshare_rate_limiter
        from utils.rate_limiter import TokenBucket

        bucket = get_akshare_rate_limiter()
        assert isinstance(bucket, TokenBucket)
        assert bucket.original_rate == 1.0
        assert bucket.capacity == 2.0


class TestSharedRateLimiterIntegration:
    """review08-B4-FIND-04：客户端不缓存限速器实例，每次调用动态解析模块级共享桶，
    故 reset_akshare_rate_limiter() 重绑全局后已初始化的 client 立即使用新桶。"""

    @pytest.mark.asyncio
    async def test_client_resolves_limiter_at_call_time(self):
        """单例初始化后再替换模块级 getter，client 必须使用新桶（无实例缓存）。"""
        from data.external import akshare_concept_client as cc_mod

        AkshareConceptClient()  # 触发 __init__；方案 A 后不再持有实例桶
        assert not hasattr(AkshareConceptClient(), "_rate_limiter")

        new_bucket = MagicMock()
        new_bucket.consume_async = AsyncMock()
        mock_ak = MagicMock()
        mock_ak.stock_board_concept_name_em.return_value = pd.DataFrame({"板块名称": ["锂电池"]})
        mock_tpm = MagicMock()
        mock_tpm.run_async = AsyncMock(side_effect=lambda task_type, func, *args, **kwargs: func())

        with (
            patch.object(AkshareConceptClient, "_get_akshare", return_value=mock_ak),
            patch.object(AkshareConceptClient, "_clear_concept_list_cache"),
            patch("data.external.akshare_concept_client.ThreadPoolManager", return_value=mock_tpm),
            patch.object(cc_mod, "get_akshare_rate_limiter", return_value=new_bucket),
        ):
            await AkshareConceptClient().get_concept_list()

        new_bucket.consume_async.assert_awaited_once_with(1)


class TestCancelledErrorPropagation:
    @pytest.mark.asyncio
    async def test_cancelled_error_propagates_from_consume_async(self, client_with_mocks):
        """R2: asyncio.CancelledError must propagate, not be swallowed."""
        client, mock_tpm, mock_bucket, mock_ak = client_with_mocks
        import asyncio

        mock_bucket.consume_async = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await client.get_concept_list()

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates_from_run_async(self, client_with_mocks):
        """R2: CancelledError from ThreadPoolManager.run_async must propagate."""
        client, mock_tpm, mock_bucket, mock_ak = client_with_mocks
        import asyncio

        mock_tpm.run_async = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await client.get_concept_list()
