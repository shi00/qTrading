"""
Tests for HomeViewModel.

验证首页视图模型的数据加载、状态管理、事件订阅等核心功能。
所有测试使用 Mock 隔离外部依赖，不连接真实数据库或服务。
"""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from ui.viewmodels import Message
from ui.viewmodels.home_view_model import (
    HomeViewModel,
    HotConceptRow,
    MarketIndexRow,
    NewsRow,
    _market_data_to_state_fields,
)

pytestmark = pytest.mark.unit


class TestHomeViewModelInit:
    """测试初始化"""

    def test_init_state(self):
        """初始状态"""
        vm = HomeViewModel()

        assert vm.state.news_page == 0
        assert vm.PAGE_SIZE == 20
        assert vm.state.has_more_news is False
        assert vm.state.is_loading_more is False
        assert vm.state.news_rows == ()
        assert vm.state.market_indices == ()
        assert vm.state.market_hsgt.north_money is None
        assert vm.state.market_hsgt.flow is None
        assert vm.state.market_hot_concepts == ()
        assert vm.state.market_date == "--"
        assert vm.state.market_stale is False

    def test_init_subscribes_services(self):
        """init 订阅 NewsSubscriptionService / MarketDataService"""
        vm = HomeViewModel()

        with (
            patch("ui.viewmodels.home_view_model.NewsSubscriptionService") as mock_news_svc,
            patch("ui.viewmodels.home_view_model.MarketDataService") as mock_market_svc,
        ):
            mock_news_svc.return_value.add_listener = MagicMock()
            mock_market_svc.return_value.add_listener = MagicMock()

            vm.init()

            mock_news_svc.return_value.add_listener.assert_called_once()
            mock_market_svc.return_value.add_listener.assert_called_once()

    def test_subscribe_returns_unsubscribe_and_removes_callback(self):
        """subscribe 返回取消订阅函数,调用后移除 callback"""
        vm = HomeViewModel()
        callback = MagicMock()
        unsubscribe = vm.subscribe(callback)
        assert callable(unsubscribe)

        vm._set_state(has_more_news=True)
        callback.assert_called_once()

        unsubscribe()
        callback.reset_mock()
        vm._set_state(has_more_news=False)
        callback.assert_not_called()

    def test_dispose_clears_subscribers(self):
        """dispose 清空 subscribers 列表"""
        vm = HomeViewModel()
        callback = MagicMock()
        vm.subscribe(callback)

        with (
            patch("ui.viewmodels.home_view_model.NewsSubscriptionService"),
            patch("ui.viewmodels.home_view_model.MarketDataService"),
        ):
            vm.dispose()

        # dispose 后 _notify 不应再调用 callback
        callback.reset_mock()
        vm._set_state(has_more_news=True)
        callback.assert_not_called()


class TestHomeViewModelNewsAlertListener:
    """测试新闻告警监听注册/退订 (P2-2: View 经 VM 命令转发, 不直调 NewsSubscriptionService)."""

    def test_register_news_alert_listener_delegates_to_service(self):
        """register_news_alert_listener 转发到 NewsSubscriptionService.add_listener(is_alert=True)."""
        vm = HomeViewModel()
        callback = MagicMock()

        with patch("ui.viewmodels.home_view_model.NewsSubscriptionService") as mock_svc:
            mock_svc.return_value.add_listener = MagicMock()

            vm.register_news_alert_listener(callback)

            mock_svc.return_value.add_listener.assert_called_once_with(callback, is_alert=True)

    def test_unregister_news_alert_listener_delegates_to_service(self):
        """unregister_news_alert_listener 转发到 NewsSubscriptionService.remove_listener(is_alert=True)."""
        vm = HomeViewModel()
        callback = MagicMock()

        with patch("ui.viewmodels.home_view_model.NewsSubscriptionService") as mock_svc:
            mock_svc.return_value.remove_listener = MagicMock()

            vm.unregister_news_alert_listener(callback)

            mock_svc.return_value.remove_listener.assert_called_once_with(callback, is_alert=True)

    def test_register_and_unregister_round_trip(self):
        """注册 + 退订闭环: 同一 callback 经两个命令转发到 service."""
        vm = HomeViewModel()
        callback = MagicMock()

        with patch("ui.viewmodels.home_view_model.NewsSubscriptionService") as mock_svc:
            mock_svc.return_value.add_listener = MagicMock()
            mock_svc.return_value.remove_listener = MagicMock()

            vm.register_news_alert_listener(callback)
            vm.unregister_news_alert_listener(callback)

            mock_svc.return_value.add_listener.assert_called_once_with(callback, is_alert=True)
            mock_svc.return_value.remove_listener.assert_called_once_with(callback, is_alert=True)


class TestHomeViewModelMarketData:
    """测试市场数据加载"""

    @pytest.fixture
    def vm(self):
        """创建视图模型实例"""
        return HomeViewModel()

    @pytest.mark.asyncio
    async def test_load_market_data_with_cache(self, vm):
        """从缓存加载市场数据"""
        mock_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 10000.0, "flow": "inflow", "trade_date": "2024-03-21"},
            "hot_concepts": [{"name": "AI", "change": "+5%", "color": "red"}],
            "date": "2024-03-21",
            "stale": False,
        }

        with patch("ui.viewmodels.home_view_model.MarketDataService") as mock_svc:
            mock_svc.return_value.get_cached_data = MagicMock(return_value=mock_data)

            result = await vm.load_market_data()

            assert result == mock_data
            assert len(vm.state.market_indices) == 1
            assert vm.state.market_indices[0].value == "3000"
            assert vm.state.market_hsgt.north_money == 10000.0
            assert vm.state.market_hsgt.flow == "inflow"
            assert len(vm.state.market_hot_concepts) == 1
            assert vm.state.market_date == "2024-03-21"

    @pytest.mark.asyncio
    async def test_load_market_data_retry(self, vm):
        """市场数据重试逻辑"""
        mock_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 10000.0, "flow": "inflow", "trade_date": "2024-03-21"},
            "hot_concepts": [],
            "date": "2024-03-21",
            "stale": False,
        }

        with patch("ui.viewmodels.home_view_model.MarketDataService") as mock_svc:
            call_count = [0]

            def get_data():
                call_count[0] += 1
                if call_count[0] < 3:
                    return None
                return mock_data

            mock_svc.return_value.get_cached_data = get_data

            result = await vm.load_market_data()

            assert result == mock_data
            assert call_count[0] == 3

    @pytest.mark.asyncio
    async def test_load_market_data_empty(self, vm):
        """市场数据为空"""
        with patch("ui.viewmodels.home_view_model.MarketDataService") as mock_svc:
            mock_svc.return_value.get_cached_data = MagicMock(return_value=None)

            result = await vm.load_market_data()

            assert result is None

    @pytest.mark.asyncio
    async def test_get_cached_market_data(self, vm):
        """获取缓存市场数据"""
        mock_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 10000.0, "flow": "inflow", "trade_date": "2024-03-21"},
            "hot_concepts": [],
            "date": "2024-03-21",
            "stale": False,
        }

        with patch("ui.viewmodels.home_view_model.MarketDataService") as mock_svc:
            mock_svc.return_value.get_cached_data = MagicMock(return_value=mock_data)

            result = await vm.get_cached_market_data()

            assert result == mock_data
            assert len(vm.state.market_indices) == 1

    @pytest.mark.asyncio
    async def test_mixed_component_dates_header_key(self, vm):
        """UIR-F03-002: 单分量回退 → 页头 key 为 market_data_mixed_dates, 行 as_of 分别归属."""
        mock_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 8000.0, "flow": "outflow"},
            "hot_concepts": [],
            "date": "20260615",
            "stale": True,
            "indices_date": "20260615",
            "hsgt_date": "20260614",
        }

        with patch("ui.viewmodels.home_view_model.MarketDataService") as mock_svc:
            mock_svc.return_value.get_cached_data = MagicMock(return_value=mock_data)

            await vm.load_market_data()

            assert vm.state.market_header_key == "market_data_mixed_dates"
            assert vm.state.market_indices_date == "20260615"
            assert vm.state.market_hsgt_date == "20260614"
            assert vm.state.market_stale is True
            # 行级 as_of 填充
            assert vm.state.market_indices[0].as_of == "20260615"
            assert vm.state.market_hsgt.as_of == "20260614"

    @pytest.mark.asyncio
    async def test_swapped_mixed_component_dates_header_key(self, vm):
        """UIR-F03-002 对称: 指数回退、北向当日 → 混合 key 依然命中, 归属互换."""
        mock_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 8000.0, "flow": "outflow"},
            "hot_concepts": [],
            "date": "20260615",
            "stale": True,
            "indices_date": "20260614",
            "hsgt_date": "20260615",
        }

        with patch("ui.viewmodels.home_view_model.MarketDataService") as mock_svc:
            mock_svc.return_value.get_cached_data = MagicMock(return_value=mock_data)

            await vm.load_market_data()

            assert vm.state.market_header_key == "market_data_mixed_dates"
            assert vm.state.market_indices_date == "20260614"
            assert vm.state.market_hsgt_date == "20260615"

    @pytest.mark.asyncio
    async def test_stale_without_component_dates_falls_back_to_cached_at(self, vm):
        """UIR-F03-002: 旧缓存无分量日期键 → as_of 为 None, 页头退回 cached_at (不判混合)."""
        mock_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 10000.0, "flow": "inflow", "trade_date": "2024-03-21"},
            "hot_concepts": [],
            "date": "20260613",
            "stale": True,
        }

        with patch("ui.viewmodels.home_view_model.MarketDataService") as mock_svc:
            mock_svc.return_value.get_cached_data = MagicMock(return_value=mock_data)

            await vm.load_market_data()

            assert vm.state.market_header_key == "market_data_cached_at"
            assert vm.state.market_indices_date is None
            assert vm.state.market_hsgt_date is None
            # 旧缓存 → 行 as_of 为 None, 不默认复制页头日期 (R21)
            assert vm.state.market_indices[0].as_of is None
            assert vm.state.market_hsgt.as_of is None

    @pytest.mark.asyncio
    async def test_stale_component_date_unknown_not_mixed(self, vm):
        """UIR-F03-002: 回退仍空 (分量 as_of None) → 不伪称混合/更早, 退回 cached_at (R21)."""
        mock_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": None, "flow": None, "trade_date": None},
            "hot_concepts": [],
            "date": "20260615",
            "stale": True,
            "indices_date": "20260615",
            "hsgt_date": None,
        }

        with patch("ui.viewmodels.home_view_model.MarketDataService") as mock_svc:
            mock_svc.return_value.get_cached_data = MagicMock(return_value=mock_data)

            await vm.load_market_data()

            assert vm.state.market_header_key == "market_data_cached_at"
            assert vm.state.market_hsgt_date is None

    @pytest.mark.asyncio
    async def test_fresh_data_header_key_and_matching_as_of(self, vm):
        """UIR-F03-002: 新数据 (非 stale) → 页头 home_data_date, 分量日期与页头一致."""
        mock_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 10000.0, "flow": "inflow", "trade_date": "2024-03-21"},
            "hot_concepts": [],
            "date": "20260615",
            "stale": False,
            "indices_date": "20260615",
            "hsgt_date": "20260615",
        }

        with patch("ui.viewmodels.home_view_model.MarketDataService") as mock_svc:
            mock_svc.return_value.get_cached_data = MagicMock(return_value=mock_data)

            await vm.load_market_data()

            assert vm.state.market_header_key == "home_data_date"
            assert vm.state.market_indices_date == "20260615"
            assert vm.state.market_hsgt_date == "20260615"

    @pytest.mark.asyncio
    async def test_single_component_fallback_header_date_tracks_success(self, vm):
        """F03-002 残余: D 日双空 + 单分量回退 (另一分量 as_of None) →
        页头日期须为实际取到数据的交易日 D-1, 不能仍标名义日 D (R21/R24)。"""
        mock_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": None, "flow": None, "trade_date": None},
            "hot_concepts": [],
            "date": "20260615",
            "stale": True,
            "indices_date": "20260614",
            "hsgt_date": None,
        }

        with patch("ui.viewmodels.home_view_model.MarketDataService") as mock_svc:
            mock_svc.return_value.get_cached_data = MagicMock(return_value=mock_data)

            await vm.load_market_data()

            # 页头日期 = 实际成功取数的交易日 (D-1), 不再显示名义日 D
            assert vm.state.market_date == "20260614"
            assert vm.state.market_header_key == "market_data_cached_at"
            # 成功分量 as_of 与页头一致 → 卡片无需再追加「数据截至」行
            assert vm.state.market_indices[0].as_of == "20260614"
            assert vm.state.market_hsgt.as_of is None


class TestHotConceptChangeNormalization:
    """R21: 热门概念未知涨跌幅必须用哨兵 '--', 不得伪装为 '0.00%' 平盘。"""

    def test_row_default_is_unknown_sentinel(self):
        assert HotConceptRow(name="x").change == "--"

    def test_missing_change_uses_sentinel(self):
        fields = _market_data_to_state_fields({"hot_concepts": [{"name": "AI"}]})

        rows = fields["market_hot_concepts"]
        assert rows[0].change == "--"
        assert rows[0].change != "0.00%"

    def test_explicit_none_or_empty_change_uses_sentinel(self):
        fields = _market_data_to_state_fields(
            {
                "hot_concepts": [
                    {"name": "AI", "change": None},
                    {"name": "芯片", "change": ""},
                    {"name": "新能源", "change": "   "},
                ]
            }
        )

        assert [row.change for row in fields["market_hot_concepts"]] == ["--", "--", "--"]

    def test_explicit_zero_change_preserved(self):
        """显式 '0.00%' 是真实平盘, 不是未知, 必须原样保留。"""
        fields = _market_data_to_state_fields({"hot_concepts": [{"name": "银行", "change": "0.00%", "color": "grey"}]})

        row = fields["market_hot_concepts"][0]
        assert row.change == "0.00%"
        assert row.color == "grey"

    def test_formatted_finite_change_preserved(self):
        fields = _market_data_to_state_fields({"hot_concepts": [{"name": "AI", "change": "+2.50%", "color": "red"}]})

        row = fields["market_hot_concepts"][0]
        assert row.change == "+2.50%"
        assert row.color == "red"


class TestHomeViewModelNewsData:
    """测试新闻数据加载"""

    @pytest.fixture
    def vm(self):
        """创建视图模型实例"""
        vm = HomeViewModel()
        vm.processor = MagicMock()
        vm.processor.cache = MagicMock()
        vm.processor.cache.market_dao.get_market_news = AsyncMock()
        return vm

    @pytest.mark.asyncio
    async def test_refresh_news(self, vm):
        """刷新新闻"""
        mock_news = pd.DataFrame(
            {
                "title": [f"新闻{i}" for i in range(20)],
                "content": [f"内容{i}" for i in range(20)],
            }
        )
        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=mock_news)

        result, has_more = await vm.refresh_news()

        assert len(result) == 20
        assert has_more is True
        assert vm.state.news_page == 0
        assert len(vm.state.news_rows) == 20

    @pytest.mark.asyncio
    async def test_refresh_news_empty(self, vm):
        """刷新新闻为空"""
        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=pd.DataFrame())

        result, has_more = await vm.refresh_news()

        assert result.empty
        assert has_more is False
        assert vm.state.news_rows == ()

    @pytest.mark.asyncio
    async def test_load_next_page(self, vm):
        """加载下一页"""
        page1 = pd.DataFrame(
            {
                "title": [f"新闻{i}" for i in range(20)],
            }
        )
        page2 = pd.DataFrame(
            {
                "title": [f"新闻{i}" for i in range(20, 40)],
            }
        )

        vm.processor.cache.market_dao.get_market_news = AsyncMock(side_effect=[page1, page2])

        await vm.refresh_news()
        new_batch, has_more = await vm.load_next_page()

        assert len(new_batch) == 20
        assert has_more is True
        assert vm.state.news_page == 1
        assert len(vm.state.news_rows) == 40

    @pytest.mark.asyncio
    async def test_load_next_page_no_more(self, vm):
        """没有更多新闻"""
        page1 = pd.DataFrame(
            {
                "title": [f"新闻{i}" for i in range(10)],
            }
        )

        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=page1)

        await vm.refresh_news()
        new_batch, has_more = await vm.load_next_page()

        assert has_more is False

    @pytest.mark.asyncio
    async def test_load_next_page_while_loading(self, vm):
        """加载中时阻止重复加载"""
        vm._set_state(is_loading_more=True)

        result, has_more = await vm.load_next_page()

        assert result is None
        assert has_more is False

    @pytest.mark.asyncio
    async def test_load_next_page_generation_change(self, vm):
        """加载过程中代次变更: 旧分页结果被丢弃, 最终列表仍属刷新结果 (UIR-F04-003)."""
        page1 = pd.DataFrame(
            {
                "title": [f"新闻{i}" for i in range(20)],
            }
        )
        page2 = pd.DataFrame(
            {
                "title": [f"新闻{i}" for i in range(20, 40)],
            }
        )
        gate = asyncio.Event()
        started = asyncio.Event()
        call_count = 0

        async def fake_get(limit, offset, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return page1
            started.set()
            await gate.wait()
            return page2

        vm.processor.cache.market_dao.get_market_news = AsyncMock(side_effect=fake_get)

        await vm.refresh_news()

        task = asyncio.create_task(vm.load_next_page())
        await started.wait()
        # 旧分页挂起期间发生刷新: 推进代次, 取代旧分页
        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=page1)
        await vm.refresh_news()
        gate.set()

        result, has_more = await task

        # 旧分页不得写回: 页仍为 0, 行仍为刷新结果
        assert result is None
        assert has_more is False
        assert vm.state.news_page == 0
        assert len(vm.state.news_rows) == 20

    @pytest.mark.asyncio
    async def test_fetch_news_batch_error(self, vm):
        """VMD-F02: 新闻获取错误必须上抛, 不得折成空页/None。"""
        vm.processor.cache.market_dao.get_market_news = AsyncMock(side_effect=Exception("Database Error"))

        with pytest.raises(Exception, match="Database Error"):
            await vm._fetch_news_batch(0)

        call_kwargs = vm.processor.cache.market_dao.get_market_news.call_args.kwargs
        assert call_kwargs["suppress_errors"] is False


class TestHomeViewModelStateManagement:
    """测试状态管理"""

    @pytest.fixture
    def vm(self):
        """创建视图模型实例"""
        vm = HomeViewModel()
        vm.processor = MagicMock()
        vm.processor.cache = MagicMock()
        return vm

    def test_clear_state(self, vm):
        """清除状态"""
        vm._set_state(
            has_more_news=True,
            news_page=5,
            news_rows=(NewsRow(content="test"),),
            market_indices=(MarketIndexRow(value="3000"),),
        )

        vm.clear_state()

        assert vm.state.has_more_news is False
        assert vm.state.news_page == 0
        assert vm.state.news_rows == ()
        assert vm.state.market_indices == ()
        assert vm.state.market_hsgt.north_money is None
        assert vm.state.market_hsgt.flow is None
        assert vm.state.market_hot_concepts == ()
        # UIR-F03-002: 分量日期与页头 key 同步重置
        assert vm.state.market_indices_date is None
        assert vm.state.market_hsgt_date is None
        assert vm.state.market_header_key == "home_data_date"

    @pytest.mark.asyncio
    async def test_on_news_service_update_new_item(self, vm):
        """NEW_ITEM 事件: 前插新行到 news_rows"""
        from services.news_subscription_service import NewsUpdateType

        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))

        with patch("ui.viewmodels.home_view_model._news_item_to_row") as mock_to_row:
            mock_to_row.return_value = NewsRow(content="test")
            await vm._on_news_service_update(NewsUpdateType.NEW_ITEM, [{"content": "test"}])

        assert len(vm.state.news_rows) == 1
        assert vm.state.news_rows[0].content == "test"
        assert any(len(s.news_rows) == 1 for s in snapshots)

    @pytest.mark.asyncio
    async def test_on_news_service_update_tag_update(self, vm):
        """TAG_UPDATE 事件: 更新匹配行的 tags"""
        from services.news_subscription_service import NewsUpdateType

        vm._set_state(news_rows=(NewsRow(content="old", tags="old_tag"),))

        await vm._on_news_service_update(NewsUpdateType.TAG_UPDATE, {"content": "old", "tags": "new_tag"})

        assert vm.state.news_rows[0].tags == "new_tag"

    @pytest.mark.asyncio
    async def test_tag_update_with_identity_updates_sentiment_and_ai_flag(self, vm):
        """UIR-F04-002：按 (content, publish_time) 身份更新目标行的情绪与 AI 标记。"""
        from services.news_subscription_service import NewsUpdateType

        vm._set_state(
            news_rows=(
                NewsRow(content="same", tags="", publish_time="2024-01-01 02:00:00"),
                NewsRow(content="same", tags="", publish_time="2024-01-01 03:00:00"),
            )
        )
        refresh = AsyncMock()
        vm.refresh_news = refresh

        await vm._on_news_service_update(
            NewsUpdateType.TAG_UPDATE,
            {
                "content": "same",
                "publish_time": "2024-01-01 02:00:00",
                "tags": "AI_macro",
                "sentiment": "Positive",
            },
        )

        assert vm.state.news_rows[0].tags == "AI_macro"
        assert vm.state.news_rows[0].sentiment == "Positive"
        assert vm.state.news_rows[0].is_ai_tagged is True
        # 同正文不同时间：非目标行保持缺失/未打标
        assert vm.state.news_rows[1].tags == ""
        assert vm.state.news_rows[1].sentiment is None
        assert vm.state.news_rows[1].is_ai_tagged is False
        refresh.assert_not_awaited()  # 无需全量刷新

    @pytest.mark.asyncio
    async def test_tag_update_failure_none_does_not_clear_existing_sentiment(self, vm):
        """R21：本次分析失败（sentiment=None）不得清空 DB 已保留的旧情绪。"""
        from services.news_subscription_service import NewsUpdateType

        vm._set_state(
            news_rows=(
                NewsRow(content="old", tags="old_tag", publish_time="2024-01-01 02:00:00", sentiment="Negative"),
            )
        )

        await vm._on_news_service_update(
            NewsUpdateType.TAG_UPDATE,
            {
                "content": "old",
                "publish_time": "2024-01-01 02:00:00",
                "tags": "new_tag",
                "sentiment": None,
            },
        )

        row = vm.state.news_rows[0]
        assert row.tags == "new_tag"
        assert row.sentiment == "Negative"

    @pytest.mark.asyncio
    async def test_tag_update_with_unknown_identity_is_ignored(self, vm):
        """晚到/已刷新移除的分析：身份不匹配时不得误改任何行。"""
        from services.news_subscription_service import NewsUpdateType

        vm._set_state(news_rows=(NewsRow(content="same", publish_time="2024-01-01 02:00:00", sentiment=None),))
        before = vm.state.news_rows

        await vm._on_news_service_update(
            NewsUpdateType.TAG_UPDATE,
            {
                "content": "same",
                "publish_time": "2024-01-01 04:00:00",
                "tags": "AI_macro",
                "sentiment": "Positive",
            },
        )

        assert vm.state.news_rows == before

    @pytest.mark.asyncio
    async def test_legacy_tag_update_without_identity_keeps_sentiment(self, vm):
        """兼容旧「仅 tags」事件：仍按 content 更新 tags，情绪保持现状（不猜）。"""
        from services.news_subscription_service import NewsUpdateType

        vm._set_state(
            news_rows=(
                NewsRow(content="old", tags="old_tag", publish_time="2024-01-01 02:00:00", sentiment="Negative"),
            )
        )

        await vm._on_news_service_update(NewsUpdateType.TAG_UPDATE, {"content": "old", "tags": "AI_macro"})

        row = vm.state.news_rows[0]
        assert row.tags == "AI_macro"
        assert row.is_ai_tagged is True
        assert row.sentiment == "Negative"

    @pytest.mark.asyncio
    async def test_on_news_service_update_initial(self, vm):
        """INITIAL 事件: 触发 refresh_news 全量刷新"""
        from services.news_subscription_service import NewsUpdateType

        mock_news = pd.DataFrame({"content": [f"news{i}" for i in range(5)]})
        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=mock_news)

        await vm._on_news_service_update(NewsUpdateType.INITIAL)

        assert len(vm.state.news_rows) == 5

    def test_on_market_service_update_emits_state(self, vm):
        """市场服务更新: 更新 market_indices/hsgt/hot_concepts"""
        mock_data = {
            "indices": [{"name": "SH", "value": "3000", "change": "+10", "color": "RED"}],
            "hsgt": {"north_money": 10000.0, "flow": "inflow", "trade_date": "2024-03-21"},
            "hot_concepts": [{"name": "AI", "change": "+5%", "color": "red"}],
            "date": "2024-03-21",
            "stale": False,
        }
        snapshots: list = []
        vm.subscribe(lambda s: snapshots.append(s))

        with patch("ui.viewmodels.home_view_model.MarketDataService") as mock_svc:
            mock_svc.return_value.get_cached_data = MagicMock(return_value=mock_data)
            vm._on_market_service_update()

        assert len(vm.state.market_indices) == 1
        assert vm.state.market_indices[0].value == "3000"
        assert vm.state.market_hsgt.north_money == 10000.0
        assert vm.state.market_hsgt.flow == "inflow"
        assert any(len(s.market_indices) == 1 for s in snapshots)

    @pytest.mark.asyncio
    async def test_on_news_service_update_without_subscribers(self, vm):
        """无 subscribers 时新闻服务更新不报错"""
        from services.news_subscription_service import NewsUpdateType

        with patch("ui.viewmodels.home_view_model._news_item_to_row") as mock_to_row:
            mock_to_row.return_value = NewsRow(content="test")
            await vm._on_news_service_update(NewsUpdateType.NEW_ITEM, [{"content": "test"}])

        assert len(vm.state.news_rows) == 1


class TestHomeViewModelInitData:
    """测试数据初始化"""

    @pytest.fixture
    def vm(self):
        """创建视图模型实例"""
        vm = HomeViewModel()
        vm.processor = MagicMock()
        vm.processor.init_data = AsyncMock()
        return vm

    @pytest.mark.asyncio
    async def test_init_data(self, vm):
        """初始化数据"""
        await vm.init_data()

        vm.processor.init_data.assert_called_once()

    @pytest.mark.asyncio
    async def test_init_data_error(self, vm):
        """初始化数据错误"""
        vm.processor.init_data = AsyncMock(side_effect=Exception("Init Error"))

        with pytest.raises(Exception, match="Init Error"):
            await vm.init_data()

    @pytest.mark.asyncio
    async def test_init_data_idempotent_after_success(self, vm):
        """D17-001: 成功后重复调用不得重复 init_db / stock_basic 同步."""
        await vm.init_data()
        await vm.init_data()

        vm.processor.init_data.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_init_data_retries_after_failure(self, vm):
        """D17-001: 失败不置位就绪标记, 首页重试可重新初始化."""
        vm.processor.init_data = AsyncMock(side_effect=[Exception("db down"), None])

        with pytest.raises(Exception, match="db down"):
            await vm.init_data()

        await vm.init_data()

        assert vm.processor.init_data.await_count == 2
        assert vm._data_ready is True


class TestHomeViewModelPagination:
    """测试分页逻辑"""

    @pytest.fixture
    def vm(self):
        """创建视图模型实例"""
        vm = HomeViewModel()
        vm.processor = MagicMock()
        vm.processor.cache = MagicMock()
        return vm

    @pytest.mark.asyncio
    async def test_pagination_exact_page_size(self, vm):
        """恰好一页数据"""
        mock_news = pd.DataFrame(
            {
                "title": [f"新闻{i}" for i in range(20)],
            }
        )
        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=mock_news)

        await vm.refresh_news()

        assert vm.state.has_more_news is True

    @pytest.mark.asyncio
    async def test_pagination_less_than_page_size(self, vm):
        """少于一页数据"""
        mock_news = pd.DataFrame(
            {
                "title": [f"新闻{i}" for i in range(15)],
            }
        )
        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=mock_news)

        await vm.refresh_news()

        assert vm.state.has_more_news is False

    @pytest.mark.asyncio
    async def test_pagination_more_than_page_size(self, vm):
        """多页数据"""
        page1 = pd.DataFrame({"title": [f"新闻{i}" for i in range(20)]})
        page2 = pd.DataFrame({"title": [f"新闻{i}" for i in range(20, 40)]})
        page3 = pd.DataFrame({"title": [f"新闻{i}" for i in range(40, 55)]})

        vm.processor.cache.market_dao.get_market_news = AsyncMock(side_effect=[page1, page2, page3])

        await vm.refresh_news()
        assert vm.state.has_more_news is True

        await vm.load_next_page()
        assert vm.state.has_more_news is True

        await vm.load_next_page()
        assert vm.state.has_more_news is False

    @pytest.mark.asyncio
    async def test_load_next_page_fetch_failure_keeps_has_more(self, vm):
        """取数失败 (batch 为 None) 时保持 has_more_news, 分页不被永久关闭。

        修复 P-HOME-2: 原实现对 None 落入 has_more_news=False 分支, 单次 DB 抖动
        即关闭「加载更多」; 与 refresh_news 的 None 语义 (保持不变) 对齐。
        """
        page1 = pd.DataFrame({"title": [f"新闻{i}" for i in range(20)]})

        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=page1)

        await vm.refresh_news()
        assert vm.state.has_more_news is True

        # 第二页取数失败 → 返回 None + 保持 has_more, 不写入 has_more_news=False
        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=None)
        result, has_more = await vm.load_next_page()

        assert result is None
        assert has_more is True
        assert vm.state.has_more_news is True

        # 恢复后可继续加载下一页
        page2 = pd.DataFrame({"title": [f"新闻{i}" for i in range(20, 40)]})
        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=page2)
        result, has_more = await vm.load_next_page()

        assert result is not None
        assert has_more is True
        assert vm.state.news_page == 1

    @pytest.mark.asyncio
    async def test_load_next_page_empty_closes_pagination(self, vm):
        """第二页为空表时关闭分页 (真实无更多数据, 非故障)。"""
        page1 = pd.DataFrame({"title": [f"新闻{i}" for i in range(20)]})

        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=page1)

        await vm.refresh_news()
        assert vm.state.has_more_news is True

        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=pd.DataFrame())
        result, has_more = await vm.load_next_page()

        assert result is not None
        assert result.empty
        assert has_more is False
        assert vm.state.has_more_news is False

    @pytest.mark.asyncio
    async def test_pagination_offset_calculation(self, vm):
        """分页偏移计算"""
        mock_news = pd.DataFrame({"title": ["test"]})
        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=mock_news)

        await vm._fetch_news_batch(0)
        vm.processor.cache.market_dao.get_market_news.assert_called_with(limit=20, offset=0, suppress_errors=False)

        await vm._fetch_news_batch(1)
        vm.processor.cache.market_dao.get_market_news.assert_called_with(limit=20, offset=20, suppress_errors=False)

        await vm._fetch_news_batch(5)
        vm.processor.cache.market_dao.get_market_news.assert_called_with(limit=20, offset=100, suppress_errors=False)


class TestHomeViewModelConcurrency:
    """测试并发控制"""

    @pytest.fixture
    def vm(self):
        """创建视图模型实例"""
        vm = HomeViewModel()
        vm.processor = MagicMock()
        vm.processor.cache = MagicMock()
        return vm

    @pytest.mark.asyncio
    async def test_concurrent_refresh(self, vm):
        """并发刷新"""
        mock_news = pd.DataFrame({"title": ["test"]})
        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=mock_news)

        results = await asyncio.gather(
            vm.refresh_news(),
            vm.refresh_news(),
        )

        assert all(r[0] is not None for r in results)

    @pytest.mark.asyncio
    async def test_load_generation_invalidation(self, vm):
        """代际失效机制"""
        page1 = pd.DataFrame({"title": [f"新闻{i}" for i in range(20)]})
        page2 = pd.DataFrame({"title": [f"新闻{i}" for i in range(20, 40)]})

        vm.processor.cache.market_dao.get_market_news = AsyncMock(side_effect=[page1, page2])

        await vm.refresh_news()
        gen1 = vm._load_generation

        await vm.refresh_news()
        gen2 = vm._load_generation

        assert gen2 == gen1 + 1


class TestHomeViewModelLoadGeneration:
    """UIR-F04-003: 刷新/分页/清空/失活的写回代次与请求所有权.

    不变量: 仅最新仍有效的刷新可改变 news_rows / has_more / loading;
    清空或失活后旧结果永久失效; 旧失败不得覆盖新成功或清除新 loading。
    """

    @pytest.fixture
    def vm(self):
        vm = HomeViewModel()
        vm.processor = MagicMock()
        vm.processor.cache = MagicMock()
        vm.processor.cache.stock_dao.get_ts_code_map = AsyncMock(return_value={})
        vm.processor.cache.market_dao.get_market_news = AsyncMock()
        return vm

    @staticmethod
    def _batch(prefix: str, count: int) -> pd.DataFrame:
        return pd.DataFrame({"content": [f"{prefix}{i}" for i in range(count)]})

    @pytest.mark.asyncio
    async def test_double_refresh_latest_wins(self, vm):
        """闩锁暂停刷新 A, B 先返回; 放行 A 后最终仍是 B 且 page=0."""
        old_batch = self._batch("old", 20)
        new_batch = self._batch("new", 5)
        gate_a = asyncio.Event()
        started_a = asyncio.Event()
        call_count = 0

        async def fake_get(limit, offset, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                started_a.set()
                await gate_a.wait()
                return old_batch
            return new_batch

        vm.processor.cache.market_dao.get_market_news = AsyncMock(side_effect=fake_get)

        task_a = asyncio.create_task(vm.refresh_news())
        await started_a.wait()
        # B 在 A 挂起期间完成
        await vm.refresh_news()
        gate_a.set()
        await task_a

        assert vm.state.news_page == 0
        assert [row.content for row in vm.state.news_rows] == [f"new{i}" for i in range(5)]
        assert vm.state.has_more_news is False

    @pytest.mark.asyncio
    async def test_clear_state_discards_inflight_refresh(self, vm):
        """A 暂停后 clear_state; A 返回后列表仍空、has_more=False."""
        old_batch = self._batch("old", 20)
        gate_a = asyncio.Event()
        started_a = asyncio.Event()

        async def fake_get(limit, offset, **kwargs):
            started_a.set()
            await gate_a.wait()
            return old_batch

        vm.processor.cache.market_dao.get_market_news = AsyncMock(side_effect=fake_get)

        task = asyncio.create_task(vm.refresh_news())
        await started_a.wait()
        vm.clear_state()
        gate_a.set()
        await task

        assert vm.state.news_rows == ()
        assert vm.state.news_page == 0
        assert vm.state.has_more_news is False
        assert vm.state.has_news_data is False

    @pytest.mark.asyncio
    async def test_stale_refresh_failure_keeps_new_success(self, vm):
        """旧刷新 A 取数异常不得覆盖新刷新 B 的成功结果, 也不得发布过期错误."""
        new_batch = self._batch("new", 5)
        gate_a = asyncio.Event()
        started_a = asyncio.Event()
        call_count = 0

        async def fake_get(limit, offset, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                started_a.set()
                await gate_a.wait()
                raise RuntimeError("db down")  # A 取数失败
            return new_batch

        vm.processor.cache.market_dao.get_market_news = AsyncMock(side_effect=fake_get)

        task_a = asyncio.create_task(vm.refresh_news())
        await started_a.wait()
        await vm.refresh_news()  # B 成功
        gate_a.set()
        await task_a

        assert [row.content for row in vm.state.news_rows] == [f"new{i}" for i in range(5)]
        # 旧代次失败不得写入可见错误
        assert vm.state.load_error is None

    @pytest.mark.asyncio
    async def test_stale_pagination_does_not_clear_new_pagination_loading(self, vm):
        """旧分页结果丢弃, 且其 finally 不得清除新分页的所有权 loading."""
        page = self._batch("p", 20)
        gate_a = asyncio.Event()
        gate_b = asyncio.Event()
        started_a = asyncio.Event()
        started_b = asyncio.Event()
        call_count = 0

        async def fake_get(limit, offset, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:  # 首次刷新
                return page
            if call_count == 2:  # 旧分页
                started_a.set()
                await gate_a.wait()
                return page
            if call_count == 3:  # 新刷新取代旧分页
                return page
            started_b.set()  # 新分页
            await gate_b.wait()
            return page

        vm.processor.cache.market_dao.get_market_news = AsyncMock(side_effect=fake_get)

        await vm.refresh_news()
        assert vm.state.has_more_news is True

        old_task = asyncio.create_task(vm.load_next_page())
        await started_a.wait()

        await vm.refresh_news()  # 新刷新: 旧分页代次失效, 重置 is_loading_more
        assert vm.state.is_loading_more is False

        new_task = asyncio.create_task(vm.load_next_page())
        await started_b.wait()
        assert vm.state.is_loading_more is True

        gate_a.set()
        await old_task
        # 旧分页不得清除新分页的 loading, 也不得写回
        assert vm.state.is_loading_more is True
        assert vm.state.news_page == 0
        assert len(vm.state.news_rows) == 20

        gate_b.set()
        await new_task
        assert vm.state.is_loading_more is False
        assert vm.state.news_page == 1
        assert len(vm.state.news_rows) == 40

    def test_old_load_cannot_clear_new_loading_or_set_error(self, vm):
        """旧全量加载的 end_load 不得清除新请求 loading, 也不得写入旧错误."""
        old_view_gen, _ = vm.begin_load()
        new_view_gen, _ = vm.begin_load()

        vm.end_load(old_view_gen, Message("home_load_failed_title", {}))
        assert vm.state.is_loading is True
        assert vm.state.load_error is None

        vm.end_load(new_view_gen, None)
        assert vm.state.is_loading is False
        assert vm.state.load_error is None

    def test_clear_state_invalidates_pending_end_load(self, vm):
        """clear_state 后旧请求 end_load 不得回写错误."""
        view_gen, _ = vm.begin_load()
        vm.clear_state()
        vm.end_load(view_gen, Message("home_load_failed_title", {}))
        assert vm.state.is_loading is False
        assert vm.state.load_error is None

    @pytest.mark.asyncio
    async def test_refresh_news_propagates_cancelled_error(self, vm):
        """R2: 取数 CancelledError 必须传播, 不得被 generation 逻辑吞没."""
        vm.processor.cache.market_dao.get_market_news = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.refresh_news()

        assert isinstance(exc_info.value, asyncio.CancelledError)
        # 取消不写入任何结果 (写回前代次校验之外, 异常本身也不得落 state)
        assert vm.state.news_rows == ()
        vm.processor.cache.market_dao.get_market_news.assert_awaited_once()


class TestNewsRowSentimentWiring:
    """MINOR-02: 入库 sentiment 经 _df_to_news_rows / _news_item_to_row 透传到 NewsRow.

    缺失/NaN/空白归一为 None（R21：不伪装缺失），由 View 渲染中性样式。
    """

    def test_df_to_news_rows_reads_sentiment(self):
        from ui.viewmodels.home_view_model import _df_to_news_rows

        df = pd.DataFrame({"content": ["a", "b"], "sentiment": ["Positive", "Negative"]})
        rows = _df_to_news_rows(df)
        assert [r.sentiment for r in rows] == ["Positive", "Negative"]

    def test_df_to_news_rows_null_sentiment_is_none(self):
        from ui.viewmodels.home_view_model import _df_to_news_rows

        df = pd.DataFrame({"content": ["a"], "sentiment": [None]})
        rows = _df_to_news_rows(df)
        assert rows[0].sentiment is None

    def test_df_to_news_rows_nan_sentiment_is_none(self):
        from ui.viewmodels.home_view_model import _df_to_news_rows

        df = pd.DataFrame({"content": ["a"], "sentiment": [float("nan")]})
        rows = _df_to_news_rows(df)
        assert rows[0].sentiment is None

    def test_news_item_to_row_reads_sentiment(self):
        from ui.viewmodels.home_view_model import _news_item_to_row

        row = _news_item_to_row({"content": "c", "sentiment": "Positive"})
        assert row.sentiment == "Positive"

    def test_news_item_to_row_missing_sentiment_is_none(self):
        from ui.viewmodels.home_view_model import _news_item_to_row

        row = _news_item_to_row({"content": "c"})
        assert row.sentiment is None

    def test_coerce_sentiment_nan_and_blank_is_none(self):
        from ui.viewmodels.home_view_model import _coerce_sentiment

        assert _coerce_sentiment(float("nan")) is None
        assert _coerce_sentiment("   ") is None

    def test_coerce_sentiment_strips_but_preserves_case(self):
        from ui.viewmodels.home_view_model import _coerce_sentiment

        assert _coerce_sentiment(" Positive ") == "Positive"


class _FakeCursorNewsDao:
    """按 keyset 语义模拟 market_news 读取（publish_time DESC, id DESC）。"""

    def __init__(self, rows: list[dict]):
        self.rows = list(rows)
        self.calls: list[dict] = []

    async def get_market_news(
        self,
        limit: int = 50,
        offset: int = 0,
        cursor_publish_time=None,
        cursor_id=None,
        suppress_errors: bool = True,
    ) -> pd.DataFrame:
        self.calls.append(
            {
                "limit": limit,
                "offset": offset,
                "cursor_publish_time": cursor_publish_time,
                "cursor_id": cursor_id,
                "suppress_errors": suppress_errors,
            }
        )
        if cursor_publish_time is None:
            return pd.DataFrame(self.rows[offset : offset + limit])
        cursor_time = pd.to_datetime(cursor_publish_time).to_pydatetime()
        out: list[dict] = []
        for row in self.rows:
            row_time = pd.to_datetime(row["publish_time"]).to_pydatetime()
            if row_time < cursor_time or (row_time == cursor_time and row["id"] < cursor_id):
                out.append(row)
            if len(out) >= limit:
                break
        return pd.DataFrame(out)


def _news_rows_n(n: int) -> list[dict]:
    """构造 n 条按时间倒序、id 递减的新闻行（id=n..1）。"""
    return [{"id": i, "publish_time": f"2026-10-27 10:{i:02d}:00", "content": f"news{i}"} for i in range(n, 0, -1)]


class TestHomeViewModelCursorPagination:
    """UIR-F04-004: 实时前插后继续分页不得重复已展示新闻。"""

    @pytest.fixture
    def vm(self):
        vm = HomeViewModel()
        vm.processor = MagicMock()
        vm.processor.cache = MagicMock()
        return vm

    @pytest.mark.asyncio
    async def test_new_head_push_then_more_keeps_each_id_once(self, vm):
        """21 条稳定 id：先取 20 → 新头部推送 → 再取更多，最终每 id 一次且旧尾可达。"""
        dao = _FakeCursorNewsDao(_news_rows_n(21))
        vm.processor.cache.market_dao = dao

        await vm.refresh_news()
        assert len(vm.state.news_rows) == 20

        # 新头部入库（id=22）并实时推送
        dao.rows.insert(0, {"id": 22, "publish_time": "2026-10-27 10:22:00", "content": "news22"})
        from services.news_subscription_service import NewsUpdateType

        await vm._on_news_service_update(
            NewsUpdateType.NEW_ITEM,
            [{"content": "news22", "time": "2026-10-27 10:22:00"}],
        )
        assert len(vm.state.news_rows) == 21

        await vm.load_next_page()

        rows = vm.state.news_rows
        ids = [r.news_id for r in rows if r.news_id is not None]
        assert len(ids) == len(set(ids)) == 21
        assert ids[0] == 21  # 旧 20 条未丢失
        assert rows[-1].news_id == 1  # 旧尾项可达
        assert len(rows) == 22
        # 无 (publish_time, content) 重复项
        keys = [(r.publish_time, r.content) for r in rows]
        assert len(keys) == len(set(keys))
        # 游标以旧尾 (id=2) 为界，不受新头部影响；offset 不再参与
        last_call = dao.calls[-1]
        assert last_call["cursor_id"] == 2
        assert last_call["offset"] == 0

    @pytest.mark.asyncio
    async def test_duplicate_push_is_idempotent(self, vm):
        """同一实时消息重复推送只保留一条。"""
        from services.news_subscription_service import NewsUpdateType

        item = {"content": "dup", "time": "2026-10-27 10:00:00"}
        await vm._on_news_service_update(NewsUpdateType.NEW_ITEM, [item])
        await vm._on_news_service_update(NewsUpdateType.NEW_ITEM, [item])

        assert len(vm.state.news_rows) == 1

    @pytest.mark.asyncio
    async def test_push_matching_fetched_row_not_duplicated(self, vm):
        """推送项随后出现在已展示列表中（同时间同正文）不重复。

        UIR-F04-005 后 ``normalize_news_item`` 契约：字符串按 CST 解释转 UTC tz-naive，
        naive datetime 视为已规范化的 UTC tz-naive 直通；DB 行同样是 UTC tz-naive。
        故此处推送项用 naive datetime 表达「已与 DB 同口径」的时刻。
        """
        dao = _FakeCursorNewsDao(_news_rows_n(20))
        vm.processor.cache.market_dao = dao
        await vm.refresh_news()
        assert len(vm.state.news_rows) == 20

        from services.news_subscription_service import NewsUpdateType

        await vm._on_news_service_update(
            NewsUpdateType.NEW_ITEM,
            [{"content": "news5", "publish_time": datetime(2026, 10, 27, 10, 5)}],
        )
        assert len(vm.state.news_rows) == 20

    @pytest.mark.asyncio
    async def test_same_publish_time_distinct_ids_both_kept(self, vm):
        """同一发布时间、不同 id 是不同新闻，不得合并。"""
        dao = _FakeCursorNewsDao(
            [
                {"id": 3, "publish_time": "2026-10-27 10:00:00", "content": "a"},
                {"id": 2, "publish_time": "2026-10-27 10:00:00", "content": "b"},
            ]
        )
        vm.processor.cache.market_dao = dao
        await vm.refresh_news()
        assert [r.news_id for r in vm.state.news_rows] == [3, 2]

    @pytest.mark.asyncio
    async def test_pagination_failure_retry_does_not_skip(self, vm):
        """分页失败不推进游标；重试从同一游标继续，不跳项。"""
        dao = _FakeCursorNewsDao(_news_rows_n(21))
        vm.processor.cache.market_dao = dao
        await vm.refresh_news()
        cursor_before = vm._news_cursor

        vm.processor.cache.market_dao.get_market_news = AsyncMock(side_effect=RuntimeError("db down"))
        result, has_more = await vm.load_next_page()
        assert result is None
        assert has_more is True
        assert vm._news_cursor == cursor_before
        assert len(vm.state.news_rows) == 20
        # VMD-F02: 失败发布可见错误, 且分页资格保持
        assert vm.state.load_error is not None
        assert vm.state.load_error.key == "home_load_failed_title"
        assert vm.state.has_more_news is True
        assert vm.state.is_loading_more is False

        # 恢复后重试: 必须从同一游标继续 (替换为未打桩的新 DAO 实例)
        vm.processor.cache.market_dao = _FakeCursorNewsDao(_news_rows_n(21))
        await vm.load_next_page()
        assert len(vm.state.news_rows) == 21
        assert vm.state.news_rows[-1].news_id == 1
        # VMD-F02: 成功重试后清除新闻读取错误, 不残留错误态
        assert vm.state.load_error is None

    @pytest.mark.asyncio
    async def test_cancelled_pagination_preserves_rows_and_cursor(self, vm):
        """R2: 取消传播，且不推进游标、不改写列表。"""
        dao = _FakeCursorNewsDao(_news_rows_n(21))
        vm.processor.cache.market_dao = dao
        await vm.refresh_news()
        rows_before = vm.state.news_rows
        cursor_before = vm._news_cursor

        vm.processor.cache.market_dao.get_market_news = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await vm.load_next_page()

        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert vm.state.news_rows == rows_before
        assert vm._news_cursor == cursor_before
        assert vm.state.is_loading_more is False
        # R2/VMD-F02: 取消不得当作失败发布错误, 也不得当作末页关闭分页
        assert vm.state.load_error is None
        assert vm.state.has_more_news is True

    @pytest.mark.asyncio
    async def test_refresh_resets_cursor_to_new_boundary(self, vm):
        """跨刷新游标重置：旧游标不得被新数据沿用。"""
        dao = _FakeCursorNewsDao(_news_rows_n(21))
        vm.processor.cache.market_dao = dao
        await vm.refresh_news()
        await vm.load_next_page()
        assert vm._news_cursor is not None

        dao.rows = _news_rows_n(25)
        await vm.refresh_news()
        await vm.load_next_page()

        last_call = dao.calls[-1]
        assert last_call["cursor_id"] == 6  # 25..6 为第一页，旧尾 id=6
        assert len(vm.state.news_rows) == 25
        assert vm.state.news_rows[-1].news_id == 1

    @pytest.mark.asyncio
    async def test_clear_state_resets_cursor(self, vm):
        dao = _FakeCursorNewsDao(_news_rows_n(21))
        vm.processor.cache.market_dao = dao
        await vm.refresh_news()
        assert vm._news_cursor is not None

        vm.clear_state()
        assert vm._news_cursor is None


class TestEnsureValidStockCodes:
    """UX-09 MINOR-03: _ensure_valid_stock_codes 加载有效代码集合 (源自 stock_basic)."""

    @pytest.fixture
    def vm(self):
        vm = HomeViewModel()
        vm.processor = MagicMock()
        vm.processor.cache = MagicMock()
        return vm

    @pytest.mark.asyncio
    async def test_loads_and_caches_valid_codes(self, vm):
        vm.processor.cache.stock_dao.get_ts_code_map = AsyncMock(
            return_value={"600519": "600519.SH", "000001": "000001.SZ"}
        )
        result = await vm._ensure_valid_stock_codes()
        assert result == frozenset({"600519", "000001"})
        assert vm.state.valid_stock_codes == frozenset({"600519", "000001"})
        # D18-005: 同一映射同时产出完整 ts_code 身份集合 (宿主传给 NewsFeed)
        assert vm.state.valid_stock_ts_codes == frozenset({"600519.SH", "000001.SZ"})

        # 二次调用命中实例缓存, 不再读库
        vm.processor.cache.stock_dao.get_ts_code_map.reset_mock()
        await vm._ensure_valid_stock_codes()
        vm.processor.cache.stock_dao.get_ts_code_map.assert_not_called()

    @pytest.mark.asyncio
    async def test_ts_codes_deduped_and_keep_full_identity(self, vm):
        """D18-005: 完整身份集合保留 BJ 等交易所且去重, 不按 symbol 拼装猜测。"""
        vm.processor.cache.stock_dao.get_ts_code_map = AsyncMock(
            return_value={
                "000001": "000001.SZ",
                "000002": "000001.SZ",
                "430047": "430047.BJ",
            }
        )
        await vm._ensure_valid_stock_codes()
        assert vm.state.valid_stock_ts_codes == frozenset({"000001.SZ", "430047.BJ"})

    @pytest.mark.asyncio
    async def test_empty_map_returns_empty_set(self, vm):
        vm.processor.cache.stock_dao.get_ts_code_map = AsyncMock(return_value={})
        assert await vm._ensure_valid_stock_codes() == frozenset()
        assert vm.state.valid_stock_codes == frozenset()
        assert vm.state.valid_stock_ts_codes == frozenset()

    @pytest.mark.asyncio
    async def test_db_error_degrades_to_empty_without_caching(self, vm):
        """DB 失败降级为空集合且不缓存 (下次可重试), 不伪造代码 (R21 精神)."""
        vm.processor.cache.stock_dao.get_ts_code_map = AsyncMock(side_effect=Exception("db down"))
        assert await vm._ensure_valid_stock_codes() == frozenset()
        assert vm._valid_stock_codes is None
        assert vm._valid_stock_ts_codes is None
        assert vm.state.valid_stock_ts_codes == frozenset()

    @pytest.mark.asyncio
    async def test_refresh_news_loads_valid_codes(self, vm):
        """refresh_news 触发有效代码集合加载。"""
        vm.processor.cache.stock_dao.get_ts_code_map = AsyncMock(return_value={"600519": "600519.SH"})
        vm.processor.cache.market_dao.get_market_news = AsyncMock(return_value=pd.DataFrame())
        await vm.refresh_news()
        assert vm.state.valid_stock_codes == frozenset({"600519"})
        assert vm.state.valid_stock_ts_codes == frozenset({"600519.SH"})


class TestNewsRowIdFromRealtimePush:
    """N07: 已入库实时快讯携带准确 DB id，原卡无需手刷即可准备研究草稿。"""

    @pytest.fixture
    def vm(self):
        vm = HomeViewModel()
        vm.processor = MagicMock()
        vm.processor.cache = MagicMock()
        return vm

    def test_news_item_to_row_reads_id(self):
        from ui.viewmodels.home_view_model import _news_item_to_row

        assert _news_item_to_row({"content": "c", "id": 7}).news_id == 7
        assert _news_item_to_row({"content": "c"}).news_id is None

    @pytest.mark.asyncio
    async def test_new_item_push_keeps_db_id(self, vm):
        from services.news_subscription_service import NewsUpdateType

        await vm._on_news_service_update(
            NewsUpdateType.NEW_ITEM,
            [{"content": "已入库快讯", "time": "2026-10-27 10:05:00", "id": 9}],
        )
        assert [r.news_id for r in vm.state.news_rows] == [9]

    @pytest.mark.asyncio
    async def test_duplicate_push_backfills_missing_id_without_duplication(self, vm):
        from services.news_subscription_service import NewsUpdateType

        item = {"content": "dup", "time": "2026-10-27 10:00:00"}
        await vm._on_news_service_update(NewsUpdateType.NEW_ITEM, [item])
        assert vm.state.news_rows[0].news_id is None

        await vm._on_news_service_update(NewsUpdateType.NEW_ITEM, [{**item, "id": 5}])
        assert len(vm.state.news_rows) == 1
        assert vm.state.news_rows[0].news_id == 5

    @pytest.mark.asyncio
    async def test_backfill_does_not_cross_same_content_different_time(self, vm):
        from services.news_subscription_service import NewsUpdateType

        await vm._on_news_service_update(NewsUpdateType.NEW_ITEM, [{"content": "same", "time": "2026-10-27 10:00:00"}])
        await vm._on_news_service_update(
            NewsUpdateType.NEW_ITEM, [{"content": "same", "time": "2026-10-27 10:05:00", "id": 12}]
        )
        rows = vm.state.news_rows
        assert len(rows) == 2
        assert [r.news_id for r in rows].count(12) == 1
        assert [r.news_id for r in rows].count(None) == 1

    @pytest.mark.asyncio
    async def test_pagination_backfills_id_for_previously_pushed_row(self, vm):
        """分页命中去重时给同身份无 id 推送行补 id（不重复展示）。"""
        dao = _FakeCursorNewsDao(_news_rows_n(21))
        vm.processor.cache.market_dao = dao
        await vm.refresh_news()
        assert len(vm.state.news_rows) == 20

        from services.news_subscription_service import NewsUpdateType

        await vm._on_news_service_update(
            NewsUpdateType.NEW_ITEM,
            [{"content": "news1", "publish_time": datetime(2026, 10, 27, 10, 1)}],
        )
        pushed = next(r for r in vm.state.news_rows if r.content == "news1")
        assert pushed.news_id is None

        await vm.load_next_page()

        rows = vm.state.news_rows
        assert len(rows) == 21
        assert next(r for r in rows if r.content == "news1").news_id == 1
        keys = [(r.publish_time, r.content) for r in rows]
        assert len(keys) == len(set(keys))
