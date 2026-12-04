# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import datetime
import hashlib
import json
from contextlib import asynccontextmanager

import pytest
from unittest.mock import MagicMock, AsyncMock
import pandas as pd
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine

from data.persistence.daos.base_dao import EngineDisposedError
from data.persistence.daos.market_dao import MarketDao, _RISK_SUCCESS_STATUS, _row_to_dict

pytestmark = pytest.mark.unit


class _FakeResult:
    """模拟 exec_driver_sql / Core execute 的 rowcount 载体。"""

    def __init__(self, rowcount: int):
        self.rowcount = rowcount


def _install_guarded_begin(dao: MarketDao, rowcount: int) -> list:
    """替换 _guarded_begin 为捕获 stmt 的假上下文，返回 execute 调用收集列表。"""

    executed: list = []

    class _Conn:
        async def exec_driver_sql(self, sql, params):
            executed.append(("raw", sql, params))
            return _FakeResult(rowcount)

        async def execute(self, stmt):
            executed.append(("core", stmt, None))
            return _FakeResult(rowcount)

    @asynccontextmanager
    async def fake_guarded(conn=None):
        yield _Conn()

    dao._guarded_begin = fake_guarded
    return executed


def _compile_core_stmt(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


class TestMarketDaoSaveMarketNews:
    @pytest.mark.asyncio
    async def test_save(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        result = await dao.save_market_news(
            {
                "content": "Test news",
                "tags": "finance",
                "publish_time": "2024-06-15 10:00:00",
                "source": "Sina",
            }
        )
        assert result == 1

    @pytest.mark.asyncio
    async def test_date_shaped_content_bound_verbatim(self):
        """D03-F03: content 为合法日期形文本时，最终绑定参数逐字保留原字符串（不转 date）。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        captured: dict = {}

        class _Conn:
            async def exec_driver_sql(self, sql, params):
                captured["sql"] = sql
                captured["params"] = params
                return _FakeResult(1)

        @asynccontextmanager
        async def fake_begin():
            yield _Conn()

        dao.engine.begin = MagicMock(return_value=fake_begin())
        content = "2026-04-29"
        await dao.save_market_news({"content": content, "publish_time": "2026-04-29T08:30:00"})
        bound = captured["params"]
        assert bound[0] == content
        assert isinstance(bound[0], str)

    @pytest.mark.asyncio
    async def test_empty_content(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        result = await dao.save_market_news({"content": ""})
        assert result == 1

    @pytest.mark.asyncio
    async def test_sql_uses_composite_conflict_key(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        await dao.save_market_news(
            {
                "content": "Test",
                "tags": None,
                "publish_time": "2024-06-15 10:00:00",
                "source": "Sina",
            }
        )
        call_args = dao._write_db.call_args
        sql = call_args[0][0]
        assert 'ON CONFLICT("content_hash","publish_time")' in sql

    @pytest.mark.asyncio
    async def test_sql_updates_content_and_source_on_conflict(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        await dao.save_market_news(
            {
                "content": "Updated news",
                "tags": None,
                "publish_time": "2024-06-15 10:00:00",
                "source": "CLS",
            }
        )
        call_args = dao._write_db.call_args
        sql = call_args[0][0]
        assert '"content" = excluded."content"' in sql
        assert '"source" = excluded."source"' in sql

    @pytest.mark.asyncio
    async def test_sql_sentiment_coalesce_on_conflict(self):
        """N3-5：sentiment 冲突时 COALESCE 保留旧值（重试打分失败不清空已有结果）。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        await dao.save_market_news(
            {
                "content": "Test",
                "tags": "tag",
                "publish_time": "2024-06-15 10:00:00",
                "source": "CLS",
                "sentiment": "Positive",
            }
        )
        sql = dao._write_db.call_args[0][0]
        params = dao._write_db.call_args[0][1]
        assert '"sentiment" = COALESCE(excluded."sentiment", market_news."sentiment")' in sql
        assert '"sentiment"' in sql.split("VALUES")[0]
        assert params[-4] == "Positive"  # N5-2 扩列后 sentiment 位于 $6（其后跟三打分列 $7-$9）

    @pytest.mark.asyncio
    async def test_sql_sentiment_missing_binds_none(self):
        """N3-5/R21：未打分（item 无 sentiment）绑定 None，不伪装为中性。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        await dao.save_market_news(
            {
                "content": "Test",
                "tags": None,
                "publish_time": "2024-06-15 10:00:00",
                "source": "CLS",
            }
        )
        params = dao._write_db.call_args[0][1]
        assert params[-4] is None


class TestMarketDaoGetMarketNewsId:
    """N07: 落库后按 (content_hash, publish_time) 反查准确 market_news.id。"""

    @pytest.mark.asyncio
    async def test_returns_id_by_identity(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        captured: dict = {}

        async def fake_read(sql, params, **kwargs):
            captured["sql"] = sql
            captured["params"] = params
            return pd.DataFrame([{"id": 42}])

        dao._read_db = fake_read
        publish_time = datetime.datetime(2024, 6, 15, 2, 0)
        result = await dao.get_market_news_id("Test news", publish_time)
        assert result == 42
        # R4: 参数化占位符，值与宽度对齐
        assert "content_hash = $1" in captured["sql"]
        assert "publish_time = $2" in captured["sql"]
        assert captured["params"] == (hashlib.sha256(b"Test news").hexdigest(), publish_time)

    @pytest.mark.asyncio
    async def test_no_row_returns_none(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        assert await dao.get_market_news_id("c", datetime.datetime(2024, 6, 15)) is None

    @pytest.mark.asyncio
    async def test_missing_publish_time_skips_query(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame([{"id": 1}]))
        assert await dao.get_market_news_id("c", None) is None
        dao._read_db.assert_not_awaited()


class TestMarketDaoGetMarketNews:
    @pytest.mark.asyncio
    async def test_basic(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        result = await dao.get_market_news(limit=10)
        assert result is not None

    @pytest.mark.asyncio
    async def test_with_min_time(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        result = await dao.get_market_news(limit=10, min_publish_time="2024-06-15")
        assert result is not None

    @pytest.mark.asyncio
    async def test_home_filter_default_applies_telegraph(self):
        """A2: 默认 home_filter=True 应过滤出 telegraph/存量(NULL) 行，剔除 announcement/news 文档。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        await dao.get_market_news(limit=10)
        call_args = dao._read_db.call_args
        sql = call_args[0][0]
        assert "source_kind = $1" in sql
        assert "source_kind IS NULL" in sql
        params = call_args[0][1]
        assert "telegraph" in params

    @pytest.mark.asyncio
    async def test_home_filter_false_omits_source_kind_clause(self):
        """A2: home_filter=False 时保持原查询不追加来源过滤。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        await dao.get_market_news(limit=10, home_filter=False)
        call_args = dao._read_db.call_args
        sql = call_args[0][0]
        assert "source_kind" not in sql

    @pytest.mark.asyncio
    async def test_default_suppress_errors_keeps_existing_callers_compatible(self):
        """VMD-F02: 默认仍压错, 既有调用方行为不变。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        await dao.get_market_news(limit=10)
        assert dao._read_db.call_args.kwargs.get("suppress_errors") is True

    @pytest.mark.asyncio
    async def test_strict_mode_passes_false_and_propagates(self):
        """VMD-F02: 首页消费方显式严格失败, DB 故障不得折成空 DF。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))

        async def boom(*a, **k):
            raise EngineDisposedError("engine disposed")

        dao._read_db = AsyncMock(side_effect=boom)
        with pytest.raises(EngineDisposedError) as exc_info:
            await dao.get_market_news(limit=10, suppress_errors=False)
        assert isinstance(exc_info.value, EngineDisposedError)
        assert str(exc_info.value) == "engine disposed"
        assert dao._read_db.call_args.kwargs.get("suppress_errors") is False


class TestMarketDaoSaveDailyIndicators:
    @pytest.mark.asyncio
    async def test_none(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        result = await dao.save_daily_indicators(None)
        assert result == 0

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        result = await dao.save_daily_indicators(pd.DataFrame())
        assert result == 0

    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock(return_value=5)
        result = await dao.save_daily_indicators(pd.DataFrame({"ts_code": ["000001.SZ"]}))
        assert result == 5


class TestMarketDaoGetDailyIndicators:
    @pytest.mark.asyncio
    async def test_basic(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        result = await dao.get_daily_indicators(ts_code="000001.SZ")
        assert result is not None

    @pytest.mark.asyncio
    async def test_with_dates(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        result = await dao.get_daily_indicators(ts_code="000001.SZ", start_date="20240101", end_date="20240630")
        assert result is not None

    @pytest.mark.asyncio
    async def test_with_limit(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        result = await dao.get_daily_indicators(limit=10)
        assert result is not None


class TestMarketDaoGetDailyIndicatorsBulk:
    @pytest.mark.asyncio
    async def test_empty_list(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        result = await dao.get_daily_indicators_bulk([])
        assert result is not None

    @pytest.mark.asyncio
    async def test_small_list(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        result = await dao.get_daily_indicators_bulk(["000001.SZ", "000002.SZ"])
        assert result is not None

    @pytest.mark.asyncio
    async def test_large_list_chunked(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        codes = [f"{i:06d}.SZ" for i in range(600)]
        result = await dao.get_daily_indicators_bulk(codes, start_date="20240101")
        assert result is not None

    @pytest.mark.asyncio
    async def test_date_range_placeholder_numbering(self):
        """R4 等价改写守卫：start/end 日期占 $1/$2 前缀参数，IN 子句占位符顺延到 $3（编号不漂移）。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_daily_indicators_bulk(["000001.SZ"], start_date="20240101", end_date="20240630")
        call_args = dao._read_db.call_args
        sql = call_args[0][0]
        assert "trade_date >= $1" in sql
        assert "trade_date <= $2" in sql
        assert "ts_code IN ($3)" in sql
        assert call_args[0][1] == [datetime.date(2024, 1, 1), datetime.date(2024, 6, 30), "000001.SZ"]


class TestMarketDaoSaveIndexWeights:
    @pytest.mark.asyncio
    async def test_none(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        result = await dao.save_index_weights(None)
        assert result == 0

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        result = await dao.save_index_weights(pd.DataFrame())
        assert result == 0

    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock(return_value=3)
        result = await dao.save_index_weights(pd.DataFrame({"index_code": ["000300.SH"]}))
        assert result == 3


class TestMarketDaoGetIndexWeights:
    @pytest.mark.asyncio
    async def test_basic(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"index_code": ["000300.SH"]}))
        result = await dao.get_index_weights("000300.SH", "20240615")
        assert result is not None


class TestMarketDaoGetLatestIndexWeightDate:
    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"max_date": ["20240615"]}))
        result = await dao.get_latest_index_weight_date()
        assert result == "20240615"

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"max_date": [None]}))
        result = await dao.get_latest_index_weight_date()
        assert result is None


class TestMarketDaoGetLatestIndexWeightDates:
    """D05-F04: 按 index_code 的批量最新日期映射（替代全表 MAX 水位）。"""

    @pytest.mark.asyncio
    async def test_returns_per_index_latest(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "index_code": ["000001.SH", "000300.SH"],
                    "max_date": [datetime.date(2024, 6, 13), datetime.date(2024, 5, 1)],
                }
            )
        )
        result = await dao.get_latest_index_weight_dates()
        assert result == {
            "000001.SH": datetime.date(2024, 6, 13),
            "000300.SH": datetime.date(2024, 5, 1),
        }
        sql = dao._read_db.call_args[0][0]
        assert "GROUP BY index_code" in sql

    @pytest.mark.asyncio
    async def test_filters_requested_index_codes(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "index_code": ["000001.SH", "399006.SZ"],
                    "max_date": [datetime.date(2024, 6, 13), datetime.date(2024, 6, 13)],
                }
            )
        )
        result = await dao.get_latest_index_weight_dates(["399006.SZ"])
        assert result == {"399006.SZ": datetime.date(2024, 6, 13)}

    @pytest.mark.asyncio
    async def test_empty_and_none_results(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        assert await dao.get_latest_index_weight_dates() == {}

        dao._read_db = AsyncMock(return_value=None)
        assert await dao.get_latest_index_weight_dates() == {}

    @pytest.mark.asyncio
    async def test_skips_null_max_date(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "index_code": ["000001.SH", "000300.SH"],
                    "max_date": [None, datetime.date(2024, 6, 13)],
                }
            )
        )
        result = await dao.get_latest_index_weight_dates()
        assert result == {"000300.SH": datetime.date(2024, 6, 13)}


class TestMarketDaoSaveMoneyflowHsgt:
    @pytest.mark.asyncio
    async def test_none(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        result = await dao.save_moneyflow_hsgt(None)
        assert result == 0

    @pytest.mark.asyncio
    async def test_empty(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        result = await dao.save_moneyflow_hsgt(pd.DataFrame())
        assert result == 0

    @pytest.mark.asyncio
    async def test_with_data(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock(return_value=3)
        result = await dao.save_moneyflow_hsgt(pd.DataFrame({"trade_date": ["20240615"]}))
        assert result == 3


class TestMarketDaoGetMoneyflowHsgt:
    @pytest.mark.asyncio
    async def test_basic(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"trade_date": ["20240615"], "north_money": [100.0]}))
        result = await dao.get_moneyflow_hsgt(trade_date="20240615")
        assert result is not None
        assert result.attrs["column_units"]["north_money"] == "million_cny"

    @pytest.mark.asyncio
    async def test_with_limit(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"trade_date": ["20240615"], "north_money": [100.0]}))
        result = await dao.get_moneyflow_hsgt(limit=10)
        assert result is not None
        assert result.attrs["column_units"]["north_money"] == "million_cny"


class TestMarketDaoGetMoneyflowHsgtRange:
    @pytest.mark.asyncio
    async def test_with_date_range(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame({"trade_date": ["20240615", "20240614"], "north_money": [100.0, 200.0]})
        )
        result = await dao.get_moneyflow_hsgt_range("20240601", "20240615")
        assert isinstance(result, pd.DataFrame)
        assert "trade_date" in result.columns
        assert result.attrs["column_units"]["north_money"] == "million_cny"
        dao._read_db.assert_called_once()
        call_args = dao._read_db.call_args
        sql = call_args[0][0]
        assert "trade_date >= $1" in sql
        assert "trade_date <= $2" in sql

    @pytest.mark.asyncio
    async def test_empty_result(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        result = await dao.get_moneyflow_hsgt_range("20240601", "20240615")
        assert isinstance(result, pd.DataFrame)
        assert result.empty

    @pytest.mark.asyncio
    async def test_none_result(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.get_moneyflow_hsgt_range("20240601", "20240615")
        assert result is None


class TestMarketDaoSaveMoneyflowHsgtStringCoercion:
    @pytest.mark.asyncio
    async def test_numeric_string_coercion(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock(return_value=1)
        df = pd.DataFrame(
            {
                "trade_date": ["20240615"],
                "north_money": ["100.5"],
                "south_money": ["200.3"],
            }
        )
        result = await dao.save_moneyflow_hsgt(df)
        assert result == 1
        call_args = dao._save_upsert.call_args
        saved_df = call_args[0][0]
        assert saved_df["north_money"].dtype in ["float64", "float32", "int64"]


class TestMarketDaoGetDailyIndicatorsNoParams:
    @pytest.mark.asyncio
    async def test_no_params(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"]}))
        result = await dao.get_daily_indicators()
        assert isinstance(result, pd.DataFrame)
        dao._read_db.assert_called_once()


class TestMarketDaoGetMarketNewsNoMinTime:
    @pytest.mark.asyncio
    async def test_no_min_time(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        result = await dao.get_market_news()
        assert result is not None
        dao._read_db.assert_called_once()


class TestMarketDaoGetLatestIndexWeightDateEmpty:
    @pytest.mark.asyncio
    async def test_empty_dataframe(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        result = await dao.get_latest_index_weight_date()
        assert result is None


class TestMarketDaoSaveMarketNewsNoneContent:
    @pytest.mark.asyncio
    async def test_none_content(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        result = await dao.save_market_news({"content": None})
        assert result == 1


class TestRowToDict:
    def test_passthrough_container_and_none(self):
        events = [{"a": 1}]
        assert _row_to_dict({"events": events, "coverage": {"k": "v"}, "ts_code": "000001.SZ"}) == {
            "events": events,
            "coverage": {"k": "v"},
            "ts_code": "000001.SZ",
        }

    def test_float_nan_to_none(self):
        assert _row_to_dict({"score": float("nan")}) == {"score": None}

    def test_numpy_scalar_item(self):
        out = _row_to_dict({"val": __import__("numpy").int64(5)})
        assert out["val"] == 5

    def test_item_raises_falls_back_to_raw(self):
        class _BadScalar:
            def item(self):
                raise ValueError("boom")

        out = _row_to_dict({"val": _BadScalar()})
        assert isinstance(out["val"], _BadScalar)

    def test_plain_value_passthrough(self):
        out = _row_to_dict({"sentiment": "positive", "title": "x"})
        assert out == {"sentiment": "positive", "title": "x"}


class TestMarketDaoBuildContentHash:
    def test_announcement_uses_canonical_text(self):
        h = MarketDao.build_content_hash("announcement", "  body  ", "title", "000001.SZ")
        assert h == __import__("hashlib").sha256(b"000001.SZannouncementbody").hexdigest()

    def test_news_content_empty_uses_title(self):
        h = MarketDao.build_content_hash("news", None, "  mytitle ", "600519.SH")
        assert h == __import__("hashlib").sha256(b"600519.SHnewsmytitle").hexdigest()

    def test_canonical_both_empty_returns_none(self):
        assert MarketDao.build_content_hash("announcement", None, None, "600519.SH") is None

    def test_telegraph_uses_full_content(self):
        h = MarketDao.build_content_hash("telegraph", "raw content", "title", None)
        assert h == __import__("hashlib").sha256(b"raw content").hexdigest()

    def test_unknown_source_uses_full_content(self):
        h = MarketDao.build_content_hash(None, "plain", None, None)
        assert h == __import__("hashlib").sha256(b"plain").hexdigest()


class TestMarketDaoSaveMarketNewsBatch:
    @pytest.mark.asyncio
    async def test_empty_docs(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        assert await dao.save_market_news_batch([]) == []

    @pytest.mark.asyncio
    async def test_skips_docs_without_hash_material_or_publish_time(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        # announcement + no content/title -> no hash; telegraph + no publish_time -> skip
        result = await dao.save_market_news_batch(
            [
                {"source_kind": "announcement", "content": None, "title": None, "ts_code": "000001.SZ"},
                {"source_kind": "telegraph", "content": "x", "title": "t"},
            ]
        )
        assert result == []
        dao._save_upsert.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_and_lookup_ids(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock()
        import hashlib

        content_hash = hashlib.sha256(b"body").hexdigest()
        id_df = pd.DataFrame({"id": [101], "content_hash": [content_hash], "publish_time": ["2024-06-15 10:00:00"]})
        dao._read_db = AsyncMock(return_value=id_df)
        docs = [
            {
                "content": "body",
                "title": "t",
                "ts_code": "000001.SZ",
                "source_kind": "telegraph",
                "publish_time": "2024-06-15 10:00:00",
                "tags": "t1",
                "source": "CLS",
            }
        ]
        result = await dao.save_market_news_batch(docs)
        assert result == [101]
        dao._save_upsert.assert_called_once()  # noqa: weak-assertion upsert 走批量路径由下行 _read_db call_args 的 SQL 形状强断言
        call_args = dao._read_db.call_args
        assert "UNNEST($1::text[], $2::timestamp[])" in call_args[0][0]
        assert call_args.kwargs["suppress_errors"] is False

    @pytest.mark.asyncio
    async def test_lookup_empty_returns_empty(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock()
        dao._read_db = AsyncMock(return_value=None)
        result = await dao.save_market_news_batch(
            [{"content": "b", "source_kind": "telegraph", "publish_time": "2024-06-15 10:00:00"}]
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_lookup_missing_some_ids(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock()
        import hashlib

        content_hash_a = hashlib.sha256(b"a").hexdigest()
        id_df = pd.DataFrame({"id": [101], "content_hash": [content_hash_a], "publish_time": ["p1"]})
        dao._read_db = AsyncMock(return_value=id_df)
        docs = [
            {"content": "a", "source_kind": "telegraph", "publish_time": "p1"},
            {"content": "b", "source_kind": "telegraph", "publish_time": "p2"},
        ]
        result = await dao.save_market_news_batch(docs)
        assert result == [101]


class TestMarketDaoGetTelegraphNewsForStocks:
    @pytest.mark.asyncio
    async def test_no_candidates_returns_empty(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        result = await dao.get_telegraph_news_for_stocks([], [])
        assert isinstance(result, pd.DataFrame)
        assert result.empty

    @pytest.mark.asyncio
    async def test_with_codes_names_start_end(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        await dao.get_telegraph_news_for_stocks(["000001.SZ"], ["平安银行"], "2024-06-01", "2024-06-15", limit=50)
        call_args = dao._read_db.call_args
        sql = call_args[0][0]
        params = call_args[0][1]
        assert "publish_time >= $2" in sql
        assert "publish_time <= $3" in sql
        assert "ILIKE" in sql
        assert params[0] == "telegraph"

    @pytest.mark.asyncio
    async def test_short_name_ignored(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        await dao.get_telegraph_news_for_stocks([], ["ab"])
        call_args = dao._read_db.call_args
        assert "ILIKE" not in call_args[0][0]

    @pytest.mark.asyncio
    async def test_read_db_not_suppressed(self):
        """对抗性检视 Major①：证据读取必须显式失败，不得被 _read_db 默认吞成空 DF。

        suppress_errors=False 保证 DB 故障向上抛异常，服务层据此映射 db_error，
        而非伪装成 no_evidence（§8.1 / §10.3）。
        """
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        await dao.get_telegraph_news_for_stocks(["000001.SZ"], ["平安银行"], "2024-06-01", "2024-06-15")
        assert dao._read_db.call_args.kwargs.get("suppress_errors") is False

    @pytest.mark.asyncio
    async def test_engine_error_propagates(self):
        """DB 引擎异常须原样传播（不被 suppress_errors 吞掉），供服务层捕获识别。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))

        async def boom(*a, **k):
            raise EngineDisposedError("engine disposed")

        dao._read_db = AsyncMock(side_effect=boom)
        with pytest.raises(EngineDisposedError):  # noqa: weak-assertion 引擎异常须显式传播，异常类型即测试目标
            await dao.get_telegraph_news_for_stocks(["000001.SZ"], ["平安银行"], "2024-06-01", "2024-06-15")


class TestMarketDaoTelegraphTruncationAndNameIndex:
    """D5-05：截断探测（多取 1 行 + attrs 标记）与全市场简称频次索引。"""

    @pytest.mark.asyncio
    async def test_detect_truncation_marks_and_trims(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1, 2, 3]}))
        df = await dao.get_telegraph_news_for_stocks(["000001.SZ"], [], limit=2, detect_truncation=True)
        assert len(df) == 2
        assert df.attrs.get("truncated") is True
        assert dao._read_db.call_args.args[1][-1] == 3  # LIMIT 参数为 limit+1

    @pytest.mark.asyncio
    async def test_no_truncation_marks_false(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1, 2]}))
        df = await dao.get_telegraph_news_for_stocks(["000001.SZ"], [], limit=2, detect_truncation=True)
        assert df.attrs.get("truncated") is False

    @pytest.mark.asyncio
    async def test_window_prefix_pushed_to_sql(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_telegraph_news_in_window(limit=1, content_prefix="【市场】", detect_truncation=True)
        sql, params = dao._read_db.call_args.args[0], dao._read_db.call_args.args[1]
        assert "ltrim(content) LIKE" in sql
        assert "【市场】%" in params
        assert params[-1] == 2  # limit+1

    @pytest.mark.asyncio
    async def test_stock_name_frequency_grouped(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"name": ["平安银行", "贵州茅台"], "cnt": [2, 1]}))
        freq = await dao.get_stock_name_frequency()
        assert freq == {"平安银行": 2, "贵州茅台": 1}
        sql, params = dao._read_db.call_args.args[0], dao._read_db.call_args.args[1]
        assert "GROUP BY name" in sql
        assert params == ["L"]


class TestMarketDaoGetMarketNewsDocuments:
    @pytest.mark.asyncio
    async def test_empty_ts_code_returns_empty(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        result = await dao.get_market_news_documents("")
        assert isinstance(result, pd.DataFrame)
        assert result.empty

    @pytest.mark.asyncio
    async def test_with_time_range(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        await dao.get_market_news_documents("000001.SZ", "2024-06-01", "2024-06-15")
        call_args = dao._read_db.call_args
        sql = call_args[0][0]
        assert "ts_code = $1" in sql
        assert "publish_time >= $2" in sql
        assert "publish_time <= $3" in sql
        # D5-03：回填链路需据 score/conf 判定「未评分」，读取列必须包含三打分列
        assert "sentiment_score" in sql
        assert "sentiment_conf" in sql
        assert "sentiment_model" in sql
        assert call_args[0][1][0] == "000001.SZ"


class TestMarketDaoSaveNewsRiskBrief:
    """S4 MM-06：save_news_risk_brief 改 Core 条件 upsert（s4_plan §4.3）。

    成功态无条件 upsert（允许刷新成功快照）；失败态 DO UPDATE 带
    ``analysis_status NOT IN (成功态)`` 条件保护既有成功快照；
    null_protected 列 coalesce(EXCLUDED, table)。
    """

    @pytest.mark.asyncio
    async def test_empty_brief_returns_written_false(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        executed = _install_guarded_begin(dao, rowcount=1)
        outcome = await dao.save_news_risk_brief({})
        assert outcome == {"written": False, "kept_success": False}
        assert executed == []

    @pytest.mark.asyncio
    async def test_success_unconditional_upsert(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        executed = _install_guarded_begin(dao, rowcount=1)
        brief = {
            "ts_code": "000001.SZ",
            "input_hash": "h",
            "window_start": datetime.datetime(2026, 9, 1),
            "window_end": datetime.datetime(2026, 9, 10),
            "analysis_status": "analyzed_with_events",
            "risk_level": "high",
            "confidence": 80,
            "summary": "s",
            "events": [{"severity": "high"}],
            "evidence_news_ids": [1],
            "coverage": {},
            "model_id": "local",
            "analysis_profile": "p",
            "prompt_version": "v1",
        }
        outcome = await dao.save_news_risk_brief(brief)
        assert outcome == {"written": True, "kept_success": False}
        assert len(executed) == 1
        kind, stmt, _ = executed[0]
        assert kind == "core"
        sql = _compile_core_stmt(stmt).lower()
        # 复合主键冲突目标
        assert "on conflict (ts_code, input_hash) do update set" in sql
        # 成功态无条件 upsert：无 NOT IN 条件
        assert "not in" not in sql
        # null_protected 列 coalesce 保护（防 None 覆盖既有非空结果）
        assert "coalesce(excluded.risk_level, news_risk_brief.risk_level)" in sql
        assert "coalesce(excluded.summary, news_risk_brief.summary)" in sql
        # 直写列（非 null_protected）
        assert "analysis_status = excluded.analysis_status" in sql
        # 冲突命中刷新 updated_at
        assert "updated_at = now()" in sql

    @pytest.mark.asyncio
    async def test_failure_conditional_upsert(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        executed = _install_guarded_begin(dao, rowcount=0)
        brief = {
            "ts_code": "000001.SZ",
            "input_hash": "h",
            "window_start": datetime.datetime(2026, 9, 1),
            "window_end": datetime.datetime(2026, 9, 10),
            "analysis_status": "failed",
            "risk_level": None,
            "confidence": None,
            "summary": None,
            "events": [],
            "evidence_news_ids": [],
            "coverage": {},
            "model_id": None,
            "analysis_profile": "p",
            "prompt_version": "v1",
        }
        outcome = await dao.save_news_risk_brief(brief)
        assert outcome == {"written": False, "kept_success": True}
        assert len(executed) == 1
        kind, stmt, _ = executed[0]
        assert kind == "core"
        sql = _compile_core_stmt(stmt)
        # 失败态条件保护：仅当既有行非成功态才允许覆盖
        assert "analysis_status NOT IN" in sql

    @pytest.mark.asyncio
    async def test_success_written_when_rowcount_one_on_failure_state(self):
        """失败态写入且无既有成功快照（rowcount=1）→ written=True。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        _install_guarded_begin(dao, rowcount=1)
        outcome = await dao.save_news_risk_brief(
            {
                "ts_code": "000001.SZ",
                "input_hash": "h",
                "window_start": datetime.datetime(2026, 9, 1),
                "window_end": datetime.datetime(2026, 9, 10),
                "analysis_status": "failed",
                "analysis_profile": "p",
                "prompt_version": "v1",
            }
        )
        assert outcome == {"written": True, "kept_success": False}

    def test_success_status_parity_with_service_models(self):
        """data 层成功态常量与 services.news_insight_models.SUCCESS_STATUS 同值（R1 复制守护）。"""
        from services.news_insight_models import SUCCESS_STATUS

        assert set(_RISK_SUCCESS_STATUS) == set(SUCCESS_STATUS)


class TestMarketDaoSaveMarketNewsAnalysisMetadata:
    """S4 MM-06：save_market_news 情绪字段组三态分支（s4_plan §2.3）。

    - 无 analysis_metadata（或非 dict）→ 旧 SQL 逐字节保留；
    - sentiment_applied=True（成功）→ 情绪四列 excluded 直写（LLM 成功清空 GGUF 数值组）
      + analysis_metadata + category_l1/l2 透传（COALESCE 不清空既有分类）；
    - sentiment_applied 非 True（失败）→ 仅 analysis_metadata + category 透传，
      旧成功情绪组整组保留（不逐列混写）。
    """

    @staticmethod
    def _base_item(**extra) -> dict:
        item = {
            "content": "T",
            "tags": "tag",
            "publish_time": "2024-06-15 10:00:00",
            "source": "CLS",
            "sentiment": "Positive",
        }
        item.update(extra)
        return item

    @pytest.mark.asyncio
    async def test_legacy_payload_keeps_legacy_sql(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        await dao.save_market_news(self._base_item())
        sql = dao._write_db.call_args[0][0]
        assert '"sentiment" = COALESCE(excluded."sentiment", market_news."sentiment")' in sql
        assert "analysis_metadata" not in sql

    @pytest.mark.asyncio
    async def test_metadata_none_value_falls_back_legacy(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        await dao.save_market_news(self._base_item(analysis_metadata=None))
        sql = dao._write_db.call_args[0][0]
        assert '"sentiment" = COALESCE(excluded."sentiment", market_news."sentiment")' in sql
        assert "analysis_metadata" not in sql

    @pytest.mark.asyncio
    async def test_success_group_direct_write(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        am = {"sentiment_applied": True, "invocation_id": "inv-1", "sentiment_source": "dedicated:gguf"}
        await dao.save_market_news(
            self._base_item(
                sentiment="Positive",
                sentiment_score=None,
                sentiment_conf=None,
                sentiment_model=None,
                category_l1="finance",
                category_l2="a_stock",
                analysis_metadata=am,
            )
        )
        sql = dao._write_db.call_args[0][0]
        params = dao._write_db.call_args[0][1]
        update_part = " ".join(sql.split()).split("DO UPDATE SET")[1]
        # 情绪四列 excluded 直写（成功组整体原子写入，score/conf/model None 即清空 GGUF 数值组）
        assert '"sentiment" = excluded."sentiment"' in update_part
        assert '"sentiment_score" = excluded."sentiment_score"' in update_part
        assert '"sentiment_conf" = excluded."sentiment_conf"' in update_part
        assert '"sentiment_model" = excluded."sentiment_model"' in update_part
        # 来源元数据写入 analysis_metadata
        assert '"analysis_metadata" = excluded."analysis_metadata"' in update_part
        # category_l1/l2 透传：缺失不清空既有分类
        assert '"category_l1" = COALESCE(excluded."category_l1", market_news."category_l1")' in update_part
        assert '"category_l2" = COALESCE(excluded."category_l2", market_news."category_l2")' in update_part
        # analysis_metadata 以 JSON 文本绑定（asyncpg JSONB 需要 str）
        assert json.dumps(am, ensure_ascii=False, default=str) in [p for p in params if isinstance(p, str)]

    @pytest.mark.asyncio
    async def test_failure_group_kept(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        am = {"sentiment_applied": False, "invocation_id": "inv-2"}
        await dao.save_market_news(
            self._base_item(
                sentiment=None,
                category_l1="finance",
                category_l2="a_stock",
                analysis_metadata=am,
            )
        )
        sql = dao._write_db.call_args[0][0]
        update_part = " ".join(sql.split()).split("DO UPDATE SET")[1]
        # 旧成功情绪组整组保留：DO UPDATE SET 不触碰情绪四列
        assert '"sentiment" = excluded."sentiment"' not in update_part
        assert "sentiment_score" not in update_part
        assert "sentiment_conf" not in update_part
        assert "sentiment_model" not in update_part
        # 失败状态通道照写（最近尝试状态）
        assert '"analysis_metadata" = excluded."analysis_metadata"' in update_part
        # 主题分类照常透传
        assert '"category_l1" = COALESCE(excluded."category_l1", market_news."category_l1")' in update_part


class TestMarketDaoUpdateMarketNewsAnalysis:
    """S4：update_market_news_analysis 按 ID 更新入口（字段组语义同 save 三态）。"""

    @pytest.mark.asyncio
    async def test_success_writes_all_sentiment_columns(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        executed = _install_guarded_begin(dao, rowcount=1)
        am = {"sentiment_applied": True, "invocation_id": "inv-3"}
        result = await dao.update_market_news_analysis(
            42,
            sentiment="Negative",
            sentiment_score=None,
            sentiment_conf=None,
            sentiment_model=None,
            analysis_metadata=am,
        )
        assert result is True
        assert len(executed) == 1
        kind, sql, params = executed[0]
        assert kind == "raw"
        # 情绪四列直写（None 即清空）+ analysis_metadata；WHERE id 参数化（R4）
        assert '"sentiment" = $2' in sql
        assert '"sentiment_score" = $3' in sql
        assert '"sentiment_conf" = $4' in sql
        assert '"sentiment_model" = $5' in sql
        assert '"analysis_metadata" = $6::jsonb' in sql
        assert 'WHERE "id" = $1' in sql
        assert params[0] == 42
        assert params[1] == "Negative"
        assert params[2] is None and params[3] is None and params[4] is None
        assert params[5] == json.dumps(am, ensure_ascii=False, default=str)

    @pytest.mark.asyncio
    async def test_failure_updates_metadata_only(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        executed = _install_guarded_begin(dao, rowcount=1)
        am = {"sentiment_applied": False, "invocation_id": "inv-4"}
        result = await dao.update_market_news_analysis(
            42,
            sentiment=None,
            category_l1="finance",
            analysis_metadata=am,
        )
        assert result is True
        kind, sql, params = executed[0]
        assert kind == "raw"
        # 失败：情绪四列整组保留（SQL 不含任何情绪列 SET）
        assert "sentiment" not in sql
        assert '"analysis_metadata" = $2::jsonb' in sql
        # category_l1 透传（COALESCE 不清空）
        assert '"category_l1" = COALESCE($3::varchar, "category_l1")' in sql
        assert params[1] == json.dumps(am, ensure_ascii=False, default=str)
        assert params[2] == "finance"

    @pytest.mark.asyncio
    async def test_rowcount_zero_returns_false(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        _install_guarded_begin(dao, rowcount=0)
        result = await dao.update_market_news_analysis(999, analysis_metadata={"sentiment_applied": True})
        assert result is False

    @pytest.mark.asyncio
    async def test_missing_metadata_rejected(self):
        """analysis_metadata 非 dict → 显式拒绝（不伪装成功）。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        executed = _install_guarded_begin(dao, rowcount=1)
        with pytest.raises(ValueError) as excinfo:
            await dao.update_market_news_analysis(42, sentiment="Positive", analysis_metadata=None)
        assert "requires a non-empty analysis_metadata" in str(excinfo.value)
        assert executed == []


class TestMarketDaoUpdateMarketNewsSentiment:
    """D5-03：按 id 批量回填情绪四列（单条 UPDATE ... FROM (VALUES ...)）。"""

    @pytest.mark.asyncio
    async def test_batch_update_parameterized_and_coalesced(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        executed = _install_guarded_begin(dao, rowcount=2)
        total = await dao.update_market_news_sentiment(
            [
                {
                    "id": 1,
                    "sentiment": "Positive",
                    "sentiment_score": 0.8,
                    "sentiment_conf": 0.9,
                    "sentiment_model": "finbert",
                },
                {
                    "id": 2,
                    "sentiment": None,
                    "sentiment_score": float("nan"),  # 非有限 → None（R21 不伪装）
                    "sentiment_conf": None,
                    "sentiment_model": None,
                },
            ]
        )

        assert total == 2
        assert len(executed) == 1
        kind, sql, params = executed[0]
        assert kind == "raw"
        # 值一律 $N 参数绑定，禁用 %s（R4）
        assert "%s" not in sql
        assert "UPDATE market_news AS mn" in sql
        assert '"sentiment_score" = COALESCE(v."sentiment_score", mn."sentiment_score")' in sql
        assert 'WHERE mn."id" = v."id"' in sql
        # 第一行参数
        assert params[0] == 1
        assert params[1] == "Positive"
        assert params[2] == pytest.approx(0.8)
        assert params[3] == pytest.approx(0.9)
        assert params[4] == "finbert"
        # 第二行：NaN 归 None，不写业务合法值
        assert params[5] == 2
        assert params[6] is None
        assert params[7] is None
        assert params[8] is None

    @pytest.mark.asyncio
    async def test_empty_and_invalid_rows_skip_without_sql(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        executed = _install_guarded_begin(dao, rowcount=1)
        assert await dao.update_market_news_sentiment([]) == 0
        assert await dao.update_market_news_sentiment([{"id": None}, {"id": "bad"}]) == 0  # type: ignore[list-item]  # 故意构造脏值验证防御
        assert executed == []


class TestMarketDaoGetMarketNewsStableCursor:
    """UIR-F04-004: get_market_news 稳定排序 + (publish_time, id) keyset 游标。"""

    @pytest.mark.asyncio
    async def test_order_by_stable_composite(self):
        """同一 publish_time 必须有 id 次序，否则分页边界不确定。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"id": [1]}))
        await dao.get_market_news(limit=10)
        sql, params = dao._read_db.call_args.args
        assert "ORDER BY publish_time DESC, id DESC" in sql
        assert sql.count("$") == len(params)

    @pytest.mark.asyncio
    async def test_keyset_cursor_binds_time_and_id(self):
        """游标条件以 $n 参数绑定（R4），并回落到 offset=0 的向后窗口。"""
        cursor_time = datetime.datetime(2026, 10, 27, 10, 0, 0)
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_market_news(limit=20, cursor_publish_time=cursor_time, cursor_id=7)
        sql, params = dao._read_db.call_args.args
        assert "publish_time < $" in sql
        assert "id < $" in sql
        assert cursor_time in params
        assert 7 in params
        assert params[-2:] == [20, 0]
        assert sql.count("$") == len(params)

    @pytest.mark.asyncio
    async def test_cursor_with_home_filter_keeps_placeholders_bound(self):
        """home_filter 与游标组合时占位符编号连续、参数全绑定（R4）。"""
        cursor_time = datetime.datetime(2026, 10, 27, 10, 0, 0)
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_market_news(
            limit=20,
            min_publish_time="2026-10-01",
            cursor_publish_time=cursor_time,
            cursor_id=7,
        )
        sql, params = dao._read_db.call_args.args
        assert "source_kind = $" in sql
        assert sql.count("$") == len(params)
        assert params[:2] == ["2026-10-01", "telegraph"]
        assert params[2:4] == [cursor_time, cursor_time]
        assert params[4] == 7

    @pytest.mark.asyncio
    async def test_cursor_id_only_ignored(self):
        """仅传 id 不构成游标（口径不完整），退回 offset 语义。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_market_news(limit=20, cursor_id=7)
        sql, params = dao._read_db.call_args.args
        assert "id < $" not in sql
        assert 7 not in params


class TestMarketDaoGetNewsRiskBrief:
    @pytest.mark.asyncio
    async def test_empty_returns_none(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        assert await dao.get_news_risk_brief("000001.SZ", "h") is None

    @pytest.mark.asyncio
    async def test_none_returns_none(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=None)
        assert await dao.get_news_risk_brief("000001.SZ", "h") is None

    @pytest.mark.asyncio
    async def test_with_row(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "score": [3.0]}))
        result = await dao.get_news_risk_brief("000001.SZ", "h")
        assert result["ts_code"] == "000001.SZ"


class TestMarketDaoGetLatestSuccessBrief:
    @pytest.mark.asyncio
    async def test_empty_returns_none(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        assert await dao.get_latest_success_brief("000001.SZ", "w1", "w2") is None

    @pytest.mark.asyncio
    async def test_with_row_and_sql(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame({"ts_code": ["000001.SZ"], "id": [7]}))
        result = await dao.get_latest_success_brief("000001.SZ", "w1", "w2")
        assert result["id"] == 7
        call_args = dao._read_db.call_args
        sql = call_args[0][0]
        assert "analysis_status IN ($4, $5)" in sql
        params = call_args[0][1]
        assert params[3] == "analyzed_with_events"
        assert params[4] == "analyzed_no_event"


class TestMarketDaoGetLatestIndicatorsBulk:
    """UX-09 MAJOR-04: 详情估值区按 ts_code 批量取「每码最新一行」指标（DISTINCT ON）。"""

    @pytest.mark.asyncio
    async def test_empty_codes_returns_empty_df(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao.chunked_in_query = AsyncMock()
        result = await dao.get_latest_indicators_bulk([])
        assert result.empty
        dao.chunked_in_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_distinct_on_query_shape(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "pe_ttm": [8.1]})
        dao.chunked_in_query = AsyncMock(return_value=df)
        result = await dao.get_latest_indicators_bulk(["000001.SZ"])
        assert not result.empty
        sql_template = dao.chunked_in_query.call_args.args[1]
        assert "DISTINCT ON (ts_code)" in sql_template
        assert "ORDER BY ts_code, trade_date DESC" in sql_template
        assert "ps_ttm" in sql_template and "dv_ttm" in sql_template
        assert dao.chunked_in_query.call_args.args[2] == ["000001.SZ"]


class TestMarketDaoScoredNewsReads:
    """N5-2：情绪指数聚合读取（get_scored_stock_news / get_telegraph_news_in_window）。"""

    @pytest.mark.asyncio
    async def test_empty_ts_code_returns_empty_df(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock()
        result = await dao.get_scored_stock_news("")
        assert result.empty
        dao._read_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_scored_stock_news_query_shape(self):
        """ts_code 直达 + source_kind IN (announcement, news) + 三打分列 + 不吞 DB 故障。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_scored_stock_news("600519.SH", start_time="2026-10-01", end_time="2026-10-12")
        sql, params, kwargs = (
            dao._read_db.call_args.args[0],
            dao._read_db.call_args.args[1],
            dao._read_db.call_args.kwargs,
        )
        assert "WHERE ts_code = $1 AND source_kind IN ($2, $3)" in sql
        assert params == ["600519.SH", "announcement", "news", "2026-10-01", "2026-10-12"]
        for col in ("sentiment_score", "sentiment_conf", "sentiment_model"):
            assert col in sql
        assert kwargs.get("suppress_errors") is False

    @pytest.mark.asyncio
    async def test_telegraph_window_query_shape(self):
        """市场级窗口读取：telegraph/NULL 口径 + 时间窗 + LIMIT + 不吞 DB 故障。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        await dao.get_telegraph_news_in_window(start_time="2026-10-01", end_time="2026-10-12", limit=100)
        sql, params, kwargs = (
            dao._read_db.call_args.args[0],
            dao._read_db.call_args.args[1],
            dao._read_db.call_args.kwargs,
        )
        assert "(source_kind = $1 OR source_kind IS NULL)" in sql
        assert params == ["telegraph", "2026-10-01", "2026-10-12", 100]
        assert "LIMIT $4" in sql
        assert kwargs.get("suppress_errors") is False


class TestMarketDaoSaveScoredColumns:
    """N5-2：save_market_news 三打分列落库 + 冲突 COALESCE 范式。"""

    @pytest.mark.asyncio
    async def test_scored_columns_bound_and_coalesced(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        await dao.save_market_news(
            {
                "content": "Test",
                "tags": None,
                "publish_time": "2024-06-15 10:00:00",
                "source": "CLS",
                "sentiment": "Positive",
                "sentiment_score": 0.8,
                "sentiment_conf": 0.9,
                "sentiment_model": "finbert2-news-q8_0",
            }
        )
        sql = dao._write_db.call_args[0][0]
        params = dao._write_db.call_args[0][1]
        assert params[-3:] == (0.8, 0.9, "finbert2-news-q8_0")
        assert '"sentiment_score" = COALESCE(excluded."sentiment_score", market_news."sentiment_score")' in sql
        assert '"sentiment_conf" = COALESCE(excluded."sentiment_conf", market_news."sentiment_conf")' in sql
        assert '"sentiment_model" = COALESCE(excluded."sentiment_model", market_news."sentiment_model")' in sql

    @pytest.mark.asyncio
    async def test_missing_scored_columns_bind_none(self):
        """未打分（初始同步路径）→ 三数值列绑定 None（R21 不伪装）。"""
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=1)
        await dao.save_market_news({"content": "Test", "publish_time": "2024-06-15 10:00:00"})
        params = dao._write_db.call_args[0][1]
        assert params[-3:] == (None, None, None)
