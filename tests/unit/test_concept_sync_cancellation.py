"""Phase 2F + S7: concept_sync 循环内取消信号测试。

验证 AKShareConceptSyncStrategy 和 LimitListSyncStrategy 的 _run_impl 循环体
响应取消信号：
- AKShareConceptSyncStrategy: S7 修复后改为时间维度（每 2 秒）检查 _check_cancelled，
  旧实现"每 200 条"在单 board 最坏 7s+ 时最坏 1000s 才响应取消，远超 2s 红线。
- LimitListSyncStrategy: 仍按每 200 条检查（Phase 2F 行为）。

DataProcessor.run_concept_sync 的取消由 test_data_processor_concept_sync.py 覆盖。
"""

import asyncio
import gc
import time
import warnings
from types import SimpleNamespace

import pandas as pd
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from data.sync.base import SyncContext
from data.sync.concept_sync import (
    AKShareConceptSyncStrategy,
    LimitListSyncStrategy,
)

pytestmark = pytest.mark.unit


# --- Helpers ---


def _make_ctx(**overrides):
    """Build a MagicMock-backed SyncContext with all dependencies wired.

    与 tests/unit/test_concept_sync.py 中的 _make_ctx 保持一致，确保两组测试
    使用相同的上下文构造方式（便于维护、避免跨文件 helper 依赖）。
    """
    ctx = MagicMock(spec=SyncContext)
    ctx.cache = MagicMock()
    ctx.cache.stock_dao = MagicMock()
    ctx.api = MagicMock()
    ctx.cancel_event = None
    ctx.processor = None
    # LimitListSyncStrategy 调用 overwrite_limit_concepts（事务原子性）
    ctx.cache.stock_dao.overwrite_limit_concepts = AsyncMock(return_value=0)
    # review08-D3: LimitListSyncStrategy 停写后调用 clear_all_limit_concepts（清空存量）
    ctx.cache.stock_dao.clear_all_limit_concepts = AsyncMock(return_value=0)
    # review08 D2: AKShareConceptSyncStrategy 预载 code→ts_code 映射（此处仅需非 None）
    ctx.cache.stock_dao.get_ts_code_map = AsyncMock(return_value={})
    for key, value in overrides.items():
        setattr(ctx, key, value)
    return ctx


def _make_boards_df(n: int) -> pd.DataFrame:
    """Construct n AKShare concept boards for sync loop testing."""
    return pd.DataFrame(
        {
            "板块名称": [f"概念_{i}" for i in range(n)],
            "板块代码": [f"BK{i:04d}" for i in range(n)],
        }
    )


def _make_limit_list_df(n: int) -> pd.DataFrame:
    """Construct n Tushare limit_list records for sync loop testing."""
    return pd.DataFrame(
        {
            "ts_code": [f"{i:06d}.SZ" for i in range(n)],
            "trade_date": ["20240614"] * n,
            "name": [f"股票_{i}" for i in range(n)],
        }
    )


class TestAKShareLoopCancellation:
    """S7: AKShareConceptSyncStrategy 循环体按时间维度（每 2 秒）检查 _check_cancelled。

    覆盖 concept_sync.py 循环内取消检查点。_check_cancelled 调用顺序：
    1. _run_impl 入口
    2. get_concept_list 返回后
    3. 循环内距上次检查 >= 2s 时（S7 新增）
    4. gather 返回后（仅当循环内未取消）
    """

    @pytest.mark.asyncio
    async def test_loop_cancel_after_2s(self):
        """循环内 time.monotonic() 距上次检查 >= 2s，第 3 次 _check_cancelled 返回 True。

        时间序列：last_cancel_check = T0；循环第 1 次迭代 time.monotonic() 返回 T0+3s
        （差 3s >= 2s，触发 _check_cancelled）→ 返回 True → return。

        M7.5: 改用 time.monotonic() 替代 get_now()，避免 NTP 时钟回退导致取消检查失效。

        验证：返回 CANCELLED，gather 未被调用（循环提前 return）。
        """
        ctx = _make_ctx()
        strategy = AKShareConceptSyncStrategy(ctx)
        boards_df = _make_boards_df(2)

        call_count = 0

        def check_side_effect(result):
            nonlocal call_count
            call_count += 1
            if call_count == 3:
                result.status = "cancelled"
                return True
            return False

        # 时间序列：
        # - index 0: 循环前 last_cancel_check = time.monotonic() → T0
        # - index 1+: 循环内 time.monotonic() → T0+3s（差 3s >= 2s 触发检查）
        t0 = 1000.0
        t_loop = t0 + 3.0
        time_sequence = [t0, t_loop]
        time_idx = 0

        def mock_monotonic():
            nonlocal time_idx
            t = time_sequence[time_idx] if time_idx < len(time_sequence) else t_loop
            time_idx += 1
            return t

        with (
            patch("data.sync.concept_sync.AkshareConceptClient") as MockClient,
            patch.object(strategy, "_check_cancelled", side_effect=check_side_effect),
            patch("data.sync.concept_sync.gather_return_exceptions_propagating_cancel") as mock_gather,
            # R003-D03-11：替换模块内的 time 引用而非全局 time.monotonic——后者会被
            # asyncio 事件循环内部（wait/超时计算）共用，伪造序列会被其调用消耗掉，
            # 使取消检查时序断言随实现细节漂移。
            patch("data.sync.concept_sync.time", SimpleNamespace(monotonic=mock_monotonic)),
        ):
            MockClient.return_value.get_concept_list = AsyncMock(return_value=boards_df)

            result = await strategy.run()

            assert result.status == "cancelled"
            assert call_count == 3
            mock_gather.assert_not_called()

    @pytest.mark.asyncio
    async def test_loop_no_cancel_within_2s(self):
        """循环内每次 time.monotonic() 距上次检查 < 2s，不触发 _check_cancelled。

        所有 time.monotonic() 返回同一时间 T0，差 0s < 2s，循环内检查点不触发。

        验证：正常完成，_check_cancelled 调用 3 次（入口 + concept_list 后 + gather 后），
        循环内检查点不触发。
        """
        ctx = _make_ctx()
        strategy = AKShareConceptSyncStrategy(ctx)
        boards_df = _make_boards_df(2)

        fixed_time = 1000.0

        with (
            patch("data.sync.concept_sync.AkshareConceptClient") as MockClient,
            patch.object(strategy, "_check_cancelled", return_value=False) as mock_check,
            patch("data.sync.concept_sync.time.monotonic", return_value=fixed_time),
        ):
            MockClient.return_value.get_concept_list = AsyncMock(return_value=boards_df)
            # D09-001 软失败语义：空成分/代码未解析属软失败（终态降级）。本用例验证
            # 取消检查时序，需构造可解析的非空成分使同步真正成功。
            MockClient.return_value.get_concept_constituents = AsyncMock(
                return_value=pd.DataFrame({"代码": ["000001", "000002"], "名称": ["A", "B"]})
            )
            ctx.cache.stock_dao.get_ts_code_map = AsyncMock(return_value={"000001": "000001.SZ", "000002": "000002.SZ"})
            ctx.cache.stock_dao.overwrite_em_concepts = AsyncMock(return_value=2)

            result = await strategy.run()

            assert result.status == "success"
            assert mock_check.call_count == 3

    @pytest.mark.asyncio
    async def test_cancel_check_immune_to_ntp_rollback(self):
        """M7.5: time.monotonic() 不受 NTP 时钟回退影响。

        场景：NTP 将系统时钟回退 10 秒。若用 get_now()（wall clock），
        now - last_cancel_check < 0，取消检查永不被触发。time.monotonic()
        单调递增，即使 wall clock 回退，monotonic 时钟仍前进。

        时间序列：
        - index 0: last_cancel_check = T0 (monotonic)
        - index 1: now = T0 + 3s (monotonic，不受 NTP 影响)
        差 3s >= 2s → 触发 _check_cancelled → 返回 True → return。

        验证：返回 CANCELLED，证明 monotonic clock 在 wall clock 回退时仍正常工作。
        """
        ctx = _make_ctx()
        strategy = AKShareConceptSyncStrategy(ctx)
        boards_df = _make_boards_df(2)

        call_count = 0

        def check_side_effect(result):
            nonlocal call_count
            call_count += 1
            if call_count == 3:
                result.status = "cancelled"
                return True
            return False

        t0 = 1000.0
        t_loop = t0 + 3.0
        time_sequence = [t0, t_loop]
        time_idx = 0

        def mock_monotonic():
            nonlocal time_idx
            t = time_sequence[time_idx] if time_idx < len(time_sequence) else t_loop
            time_idx += 1
            return t

        with (
            patch("data.sync.concept_sync.AkshareConceptClient") as MockClient,
            patch.object(strategy, "_check_cancelled", side_effect=check_side_effect),
            patch("data.sync.concept_sync.gather_return_exceptions_propagating_cancel") as mock_gather,
            patch("data.sync.concept_sync.time", SimpleNamespace(monotonic=mock_monotonic)),
        ):
            MockClient.return_value.get_concept_list = AsyncMock(return_value=boards_df)

            result = await strategy.run()

            assert result.status == "cancelled"
            assert call_count == 3
            mock_gather.assert_not_called()

    @pytest.mark.asyncio
    async def test_loop_cancel_closes_already_created_coroutines(self):
        """循环内取消发生在已有待调度 coroutine 之后：这些 coroutine 必须被显式关闭。

        前两次迭代未到 2s 检查点，已创建 2 个 sync_one_board coroutine 但尚未交给
        gather；第 3 次迭代到检查点并命中取消。若不显式 close()，这些 coroutine
        被 GC 回收时会产生 "coroutine ... was never awaited" RuntimeWarning
        （既不调度也不关闭，属于资源泄漏）。
        """
        ctx = _make_ctx()
        strategy = AKShareConceptSyncStrategy(ctx)
        boards_df = _make_boards_df(4)

        call_count = 0

        def check_side_effect(result):
            nonlocal call_count
            call_count += 1
            if call_count == 3:
                result.status = "cancelled"
                return True
            return False

        t0 = 1000.0
        # 调用序列：last_cancel_check 初始化(T0) → 迭代 0(T0) → 迭代 1(T0) → 迭代 2(T0+3s)
        time_values = iter([t0, t0, t0, t0 + 3.0])

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with (
                patch("data.sync.concept_sync.AkshareConceptClient") as MockClient,
                patch.object(strategy, "_check_cancelled", side_effect=check_side_effect),
                patch("data.sync.concept_sync.gather_return_exceptions_propagating_cancel") as mock_gather,
                patch(
                    "data.sync.concept_sync.time",
                    SimpleNamespace(monotonic=lambda: next(time_values, t0 + 3.0)),
                ),
            ):
                MockClient.return_value.get_concept_list = AsyncMock(return_value=boards_df)

                result = await strategy.run()

                assert result.status == "cancelled"
                assert call_count == 3
                mock_gather.assert_not_called()
            gc.collect()

        assert not [w for w in caught if "sync_one_board" in str(w.message)]


class TestLimitListStoppedCancellation:
    """review08-D3 停写后 LimitListSyncStrategy 的取消语义。

    停写路径不再构造 records、不再有循环内 _check_cancelled 检查点；
    取消检查点为：入口 _check_cancelled + 外层 CancelledError 传播（R2）。
    """

    @pytest.mark.asyncio
    async def test_cancel_at_entry_no_fetch_no_clear(self):
        """入口取消：不 fetch、不 clear（取消优先）。"""
        ctx = _make_ctx()
        strategy = LimitListSyncStrategy(ctx)
        limit_df = _make_limit_list_df(5)

        ctx.api.get_limit_list = AsyncMock(return_value=limit_df)
        ctx.cache.stock_dao.clear_all_limit_concepts = AsyncMock(return_value=0)

        # 模拟基类 _check_cancelled：命中取消时设置 result.status（与 base.py 行为一致）
        def _check_cancelled(result):
            result.status = "cancelled"
            return True

        with patch.object(strategy, "_check_cancelled", side_effect=_check_cancelled):
            result = await strategy.run()

            assert result.status == "cancelled"
            ctx.api.get_limit_list.assert_not_called()
            ctx.cache.stock_dao.clear_all_limit_concepts.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancel_during_fetch_propagates(self):
        """fetch 阶段取消：CancelledError 传播（R2），状态 CANCELLED。"""
        import asyncio as _asyncio

        ctx = _make_ctx()
        strategy = LimitListSyncStrategy(ctx)
        ctx.cache.stock_dao.clear_all_limit_concepts = AsyncMock(return_value=0)
        ctx.api.get_limit_list = AsyncMock(side_effect=_asyncio.CancelledError())

        with pytest.raises(_asyncio.CancelledError) as exc_info:
            await strategy.run()
        assert isinstance(exc_info.value, _asyncio.CancelledError)

    @pytest.mark.asyncio
    async def test_no_cancel_success(self):
        """正常路径：入口检查一次后 fetch，成功返回，清空被调用。"""
        ctx = _make_ctx()
        strategy = LimitListSyncStrategy(ctx)
        limit_df = _make_limit_list_df(5)

        ctx.cache.stock_dao.clear_all_limit_concepts = AsyncMock(return_value=3)
        ctx.api.get_limit_list = AsyncMock(return_value=limit_df)

        with patch.object(strategy, "_check_cancelled", return_value=False) as mock_check:
            result = await strategy.run()

            assert result.status == "success"
            assert mock_check.call_count == 1  # 仅入口检查点（停写后无循环检查点）
            ctx.cache.stock_dao.clear_all_limit_concepts.assert_awaited_once()
            ctx.cache.stock_dao.overwrite_limit_concepts.assert_not_called()


class TestAKShareHostCancelEvent:
    """D03-08：仅置位宿主 context.cancel_event（不调 cancel()）时的协作取消。

    修复前 _run_impl 未先判 _host_cancelled() 且未复位 _cancelled；耗时数百秒的
    sync_one_board 仅判 self._cancelled，导致宿主取消被完全忽略。
    """

    @pytest.mark.asyncio
    async def test_cancel_event_cancels_at_entry(self):
        """入口置位宿主 cancel_event：不取板块列表，直接返回 cancelled。"""
        ctx = _make_ctx()
        ctx.cancel_event = asyncio.Event()
        ctx.cancel_event.set()

        with patch("data.sync.concept_sync.AkshareConceptClient") as MockClient:
            strategy = AKShareConceptSyncStrategy(ctx)
            result = await strategy.run()

            assert result.status == "cancelled"
            MockClient.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancel_event_during_execution_stops_boards(self):
        """执行中置位宿主 cancel_event：后续并发 board 任务入口即返回，整体 cancelled 不落库。"""
        ctx = _make_ctx()
        ctx.cancel_event = asyncio.Event()
        ctx.cache.stock_dao.get_ts_code_map = AsyncMock(return_value={"000001": "000001.SZ"})
        ctx.cache.stock_dao.overwrite_em_concepts = AsyncMock(return_value=1)
        boards_df = _make_boards_df(6)
        cons_df = pd.DataFrame({"代码": ["000001"], "名称": ["A"]})

        async def _fetch_then_cancel(board_name):
            # 第 1 个真正执行的 board 抓取时置位宿主信号，模拟执行中取消。
            ctx.cancel_event.set()
            return cons_df

        with patch("data.sync.concept_sync.AkshareConceptClient") as MockClient:
            MockClient.return_value.get_concept_list = AsyncMock(return_value=boards_df)
            MockClient.return_value.get_concept_constituents = AsyncMock(side_effect=_fetch_then_cancel)
            strategy = AKShareConceptSyncStrategy(ctx)
            result = await strategy.run()

        assert result.status == "cancelled"
        # 取消后不得把可能不完整的 records 落库。
        ctx.cache.stock_dao.overwrite_em_concepts.assert_not_awaited()
        # 受并发上限约束，取消后剩余 board 不再发起请求（6 > 并发 3）。
        assert MockClient.return_value.get_concept_constituents.await_count < len(boards_df)

    @pytest.mark.asyncio
    async def test_instance_reuse_resets_cancelled_flag(self):
        """实例复用：上一轮取消后，下一轮未被取消时应正常完成（复位 _cancelled）。"""
        ctx = _make_ctx()
        ctx.cache.stock_dao.get_ts_code_map = AsyncMock(return_value={"000001": "000001.SZ"})
        ctx.cache.stock_dao.overwrite_em_concepts = AsyncMock(return_value=1)
        boards_df = _make_boards_df(1)
        cons_df = pd.DataFrame({"代码": ["000001"], "名称": ["A"]})

        strategy = AKShareConceptSyncStrategy(ctx)
        strategy._cancelled = True  # 模拟上一轮已取消的残留状态

        with patch("data.sync.concept_sync.AkshareConceptClient") as MockClient:
            MockClient.return_value.get_concept_list = AsyncMock(return_value=boards_df)
            MockClient.return_value.get_concept_constituents = AsyncMock(return_value=cons_df)
            result = await strategy.run()

        assert result.status == "success"
        assert strategy._cancelled is False


class TestAKShareCancelAwareWaiting:
    """R003-D03-11：出站抓取与重试退避必须与 cancel_event 竞速（取消响应 < 2s）。

    修复前 ``sync_one_board`` 直接 ``await client.get_concept_constituents(...)`` 与
    ``await asyncio.sleep(delay)``：前者最坏等满客户端出站超时（30s），后者在指数退避
    （1/2/4s）期间完全不可中断，均远超「取消响应 ≤2s」硬约束。修复后两者经
    ``await_cancel_aware`` 以 0.25s 轮询取消信号，命中即按「协作结果取消」正常返回
    （data-sync.md C18：不得伪造 CancelledError）。
    """

    @pytest.mark.asyncio
    async def test_concept_list_fetch_cancelled_within_2s(self):
        """板块列表抓取阻塞期间置位 cancel_event：2s 内返回 cancelled，不启动成分抓取。"""
        ctx = _make_ctx()
        ctx.cancel_event = asyncio.Event()
        entered = asyncio.Event()

        async def _blocking_list():
            entered.set()
            await asyncio.Event().wait()

        with patch("data.sync.concept_sync.AkshareConceptClient") as MockClient:
            MockClient.return_value.get_concept_list = AsyncMock(side_effect=_blocking_list)
            strategy = AKShareConceptSyncStrategy(ctx)

            task = asyncio.create_task(strategy.run())
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            ctx.cancel_event.set()
            result = await asyncio.wait_for(task, timeout=2.0)

        assert result.status == "cancelled"
        MockClient.return_value.get_concept_constituents.assert_not_called()

    @pytest.mark.asyncio
    async def test_constituents_fetch_cancelled_within_2s(self):
        """单板块成分抓取阻塞期间置位 cancel_event：2s 内返回 cancelled 且不落库。"""
        ctx = _make_ctx()
        ctx.cancel_event = asyncio.Event()
        ctx.cache.stock_dao.overwrite_em_concepts = AsyncMock(return_value=1)
        entered = asyncio.Event()

        async def _blocking_cons(board_name):
            entered.set()
            await asyncio.Event().wait()

        with patch("data.sync.concept_sync.AkshareConceptClient") as MockClient:
            MockClient.return_value.get_concept_list = AsyncMock(return_value=_make_boards_df(1))
            MockClient.return_value.get_concept_constituents = AsyncMock(side_effect=_blocking_cons)
            strategy = AKShareConceptSyncStrategy(ctx)

            task = asyncio.create_task(strategy.run())
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            ctx.cancel_event.set()
            result = await asyncio.wait_for(task, timeout=2.0)

        assert result.status == "cancelled"
        ctx.cache.stock_dao.overwrite_em_concepts.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_retry_backoff_cancelled_within_2s(self, monkeypatch):
        """首次抓取失败进入长退避后置位 cancel_event：2s 内退出，不等满退避。"""
        ctx = _make_ctx()
        ctx.cancel_event = asyncio.Event()
        ctx.cache.stock_dao.overwrite_em_concepts = AsyncMock(return_value=0)
        attempt_started = asyncio.Event()

        async def _fail_once(board_name):
            attempt_started.set()
            raise ConnectionError("network error")

        # 退避基数放大到 30s：若退避不可中断，用例必然超时失败。
        monkeypatch.setattr("data.sync.concept_sync._AKSHARE_RETRY_BASE_DELAY", 30.0)

        with patch("data.sync.concept_sync.AkshareConceptClient") as MockClient:
            MockClient.return_value.get_concept_list = AsyncMock(return_value=_make_boards_df(1))
            MockClient.return_value.get_concept_constituents = AsyncMock(side_effect=_fail_once)
            strategy = AKShareConceptSyncStrategy(ctx)

            task = asyncio.create_task(strategy.run())
            await asyncio.wait_for(attempt_started.wait(), timeout=2.0)
            # 让首次失败处理与退避真正开始（退避 30s，远大于断言窗口）。
            await asyncio.sleep(0.3)
            started = time.monotonic()
            ctx.cancel_event.set()
            result = await asyncio.wait_for(task, timeout=2.0)
            elapsed = time.monotonic() - started

        assert result.status == "cancelled"
        assert elapsed < 2.0
        ctx.cache.stock_dao.overwrite_em_concepts.assert_not_awaited()
