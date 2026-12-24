# pyright: reportArgumentType=false
# 本文件含 mock/monkey-patch 模式，触发 参数类型不兼容 告警；pyright 无法验证
# 替身类与生产类型兼容性，统一在此文件局部禁用相关告警。

import datetime
import hashlib

import pytest
import pandas as pd
from unittest.mock import MagicMock, AsyncMock
from sqlalchemy.ext.asyncio import AsyncEngine

from data.persistence.daos.base_dao import DatabaseQueryError
from data.persistence.daos.market_dao import MarketDao
from data.persistence.models import MarketNews
from data.news_match import match_news_to_stock, dedupe_documents

pytestmark = pytest.mark.unit


# ---------- B2 build_content_hash 分口径 ----------
class TestBuildContentHash:
    def test_telegraph_uses_raw_content(self):
        """telegraph / None 口径：输入 = 入库前原始 content 全文（与 save_market_news 逐字节一致）。"""
        expected = hashlib.sha256(b"  hello  ").hexdigest()
        assert MarketDao.build_content_hash("telegraph", "  hello  ", None, "600519.SH") == expected
        assert MarketDao.build_content_hash(None, "  hello  ", None, "600519.SH") == expected

    def test_telegraph_empty_content_matches_save_market_news(self):
        """telegraph 空 content 哈希为空串文案（与现有 save_market_news 行为一致，非拒绝）。"""
        expected = hashlib.sha256(b"").hexdigest()
        assert MarketDao.build_content_hash("telegraph", "", None, None) == expected

    def test_announcement_uses_code_kind_canonical(self):
        """announcement 口径：ts_code + source_kind + canonical_text(content.strip())。"""
        content = "  半年度报告  "
        expected = hashlib.sha256("600519.SHannouncement半年度报告".encode()).hexdigest()
        assert MarketDao.build_content_hash("announcement", content, None, "600519.SH") == expected

    def test_news_uses_title_when_content_empty(self):
        """news 口径 content 为空 → canonical_text = title.strip()。"""
        expected = hashlib.sha256("000001.SZnews独家新闻".encode()).hexdigest()
        assert MarketDao.build_content_hash("news", "  ", " 独家新闻 ", "000001.SZ") == expected

    def test_announcement_both_empty_rejects(self):
        """announcement/content、title 皆空 → 拒绝（返回 None）。"""
        assert MarketDao.build_content_hash("announcement", None, None, "600519.SH") is None
        assert MarketDao.build_content_hash("news", "", "", None) is None


# ---------- B2 save_market_news_batch 批量落库 + 反查 id ----------
class TestSaveMarketNewsBatch:
    def _dao(self):
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._save_upsert = AsyncMock(return_value=2)
        return dao

    @pytest.mark.asyncio
    async def test_writes_via_upsert_with_conflict_columns(self):
        dao = self._dao()
        docs = [
            {
                "ts_code": "600519.SH",
                "source_kind": "announcement",
                "title": "半年报",
                "publish_time": datetime.datetime(2024, 6, 15),
            },
            {
                "ts_code": "000001.SZ",
                "source_kind": "news",
                "title": "独家",
                "publish_time": datetime.datetime(2024, 6, 15),
            },
        ]
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "id": [101, 102],
                    "content_hash": [marker for marker in ("", "")],
                    "publish_time": [datetime.datetime(2024, 6, 15), datetime.datetime(2024, 6, 15)],
                }
            )
        )
        ids = await dao.save_market_news_batch(docs)
        upsert_args = dao._save_upsert.call_args
        assert upsert_args.args[1] == "market_news"
        upsert_kwargs = upsert_args.kwargs
        assert upsert_kwargs["conflict_columns"] == ["content_hash", "publish_time"]
        assert upsert_kwargs["pk_columns"] == ["content_hash", "publish_time"]
        assert isinstance(ids, list)

    @pytest.mark.asyncio
    async def test_requery_sql_uses_unnest_array_params(self):
        """D02-05：反查改为 UNNEST 数组参数（R4 常量 SQL + $N 绑定，参数数不随行数增长）。"""
        dao = self._dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        ts_a = datetime.datetime(2024, 6, 15)
        ts_b = datetime.datetime(2024, 6, 16)
        docs = [
            {"ts_code": "600519.SH", "source_kind": "news", "title": "a", "publish_time": ts_a},
            {"ts_code": "000001.SZ", "source_kind": "news", "title": "b", "publish_time": ts_b},
        ]
        await dao.save_market_news_batch(docs)
        call = dao._read_db.call_args
        sql = call[0][0]
        params = call[0][1]
        assert "UNNEST($1::text[], $2::timestamp[])" in sql
        assert isinstance(params, tuple) and len(params) == 2
        hashes, times = params
        expected_hashes = [MarketDao.build_content_hash("news", "", d["title"], d["ts_code"]) for d in docs]
        assert hashes == expected_hashes
        assert times == [ts_a, ts_b]
        # 反查失败不得被吞成「无 id」（R21：查询故障 ≠ 未命中）
        assert call.kwargs["suppress_errors"] is False

    @pytest.mark.asyncio
    async def test_requery_error_propagates(self):
        """D02-05：反查 DB 故障必须上抛，不得返回部分/空 id 列表伪装成功。"""
        dao = self._dao()
        dao._read_db = AsyncMock(side_effect=DatabaseQueryError("boom"))
        with pytest.raises(DatabaseQueryError) as exc_info:
            await dao.save_market_news_batch(
                [
                    {
                        "ts_code": "600519.SH",
                        "source_kind": "news",
                        "title": "a",
                        "publish_time": datetime.datetime(2024, 6, 15),
                    }
                ]
            )
        assert "boom" in str(exc_info.value)
        assert dao._save_upsert.await_count == 1

    @pytest.mark.asyncio
    async def test_large_batch_requery_keeps_two_params(self):
        """D02-05：大批量反查参数恒为 2 个数组，不会触发 asyncpg 参数数上限。"""
        dao = self._dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        base = datetime.datetime(2024, 6, 15)
        docs = [
            {"ts_code": f"{i:06d}.SZ", "source_kind": "news", "title": f"t{i}", "publish_time": base}
            for i in range(20000)
        ]
        await dao.save_market_news_batch(docs)
        params = dao._read_db.call_args[0][1]
        assert len(params) == 2
        assert len(params[0]) == 20000
        assert len(params[1]) == 20000

    @pytest.mark.asyncio
    async def test_returns_ids_in_doc_order_from_requery(self):
        dao = self._dao()
        ts_a = datetime.datetime(2024, 6, 15)
        ts_b = datetime.datetime(2024, 6, 16)
        rows = [
            {"ts_code": "600519.SH", "source_kind": "news", "title": "a", "publish_time": ts_a},
            {"ts_code": "000001.SZ", "source_kind": "news", "title": "b", "publish_time": ts_b},
        ]
        content_hashes = [MarketDao.build_content_hash("news", "", r["title"], r["ts_code"]) for r in rows]
        dao._read_db = AsyncMock(
            return_value=pd.DataFrame(
                {
                    "id": [201, 202],
                    "content_hash": content_hashes,
                    "publish_time": [ts_a, ts_b],
                }
            )
        )
        ids = await dao.save_market_news_batch(rows)
        assert ids == [201, 202]

    @pytest.mark.asyncio
    async def test_empty_docs_returns_empty(self):
        dao = self._dao()
        assert await dao.save_market_news_batch([]) == []

    @pytest.mark.asyncio
    async def test_empty_hash_material_skipped(self):
        """announcement 且 content/title 皆空 → 该 doc 被拒绝，不进入反查。"""
        dao = self._dao()
        dao._read_db = AsyncMock(return_value=pd.DataFrame())
        result = await dao.save_market_news_batch(
            [
                {
                    "ts_code": "600519.SH",
                    "source_kind": "announcement",
                    "title": None,
                    "publish_time": datetime.datetime(2024, 6, 15),
                },
                {
                    "ts_code": "000001.SZ",
                    "source_kind": "news",
                    "title": "ok",
                    "publish_time": datetime.datetime(2024, 6, 15),
                },
            ]
        )
        # 只有第二个 doc 进入反查 → 数组参数各含 1 个元素
        sql = dao._read_db.call_args[0][0]
        params = dao._read_db.call_args[0][1]
        assert "UNNEST($1::text[], $2::timestamp[])" in sql
        assert len(params[0]) == 1 and len(params[1]) == 1
        assert result == []


class TestMarketNewsNullProtectedColumns:
    """D02-05：MarketNews 已打分/已分类字段须声明 null_protected，批量 UPSERT 用 COALESCE 保护。"""

    def test_scored_and_category_fields_declare_null_protected(self):
        table = MarketNews.__table__
        expected = {"tags", "category_l1", "category_l2", "sentiment"}
        actual = {c.name for c in table.columns if c.info.get("null_protected", False)}
        assert expected <= actual

    def test_null_protected_does_not_alter_column_types_or_nullability(self):
        """info 仅影响 UPSERT 更新分支，不进入 DDL（无需 Alembic 迁移）。"""
        table = MarketNews.__table__
        assert table.c.sentiment.type.length == 16
        assert table.c.category_l1.type.length == 32
        assert table.c.category_l2.type.length == 64
        assert table.c.tags.type.length is None
        for name in ("tags", "category_l1", "category_l2", "sentiment"):
            assert table.c[name].nullable is True


# ---------- D07-07 save_market_news：tags 空串不得抹空既有 AI 标签 ----------
class TestSaveMarketNewsTagsPreserve:
    """``tags=""`` 是 ``_generate_tags`` / ``normalize_news_item`` 的既有「无标签」契约。

    纯 ``COALESCE(excluded, 旧值)`` 把空串当有效新值：每次重跑处理链或初始同步
    重拉同一 (content_hash, publish_time) 都会把已有 AI 标签抹空。SQL 冲突分支
    改为 ``NULLIF(excluded."tags", '')``，空串按缺失处理（与 None 同义）。
    """

    _TAGS_NO_WIPE = 'COALESCE(NULLIF(excluded."tags", \'\'), market_news."tags")'

    @staticmethod
    def _dao():
        dao = MarketDao(MagicMock(spec=AsyncEngine))
        dao._write_db = AsyncMock(return_value=None)
        return dao

    @staticmethod
    def _item(**overrides):
        item = {
            "content": "央行宣布降准",
            "publish_time": datetime.datetime(2024, 6, 15),
            "source": "Sina",
            "tags": "",
        }
        item.update(overrides)
        return item

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "extra",
        [
            {},
            {"analysis_metadata": {"sentiment_applied": True}},
            {"analysis_metadata": {"sentiment_applied": False}},
        ],
        ids=["legacy", "sentiment_applied", "sentiment_failed"],
    )
    async def test_empty_tags_treated_as_missing_in_all_three_branches(self, extra):
        """三条 UPSERT 分支（旧链 / 情绪成功 / 情绪失败）都必须带 NULLIF 保护。"""
        dao = self._dao()
        await dao.save_market_news(self._item(**extra))
        sql, params = dao._write_db.call_args[0]
        assert self._TAGS_NO_WIPE in sql
        # 载荷契约不变：_generate_tags 仍返回空串，由 SQL 侧负责不覆盖旧标签
        assert params[2] == ""

    @pytest.mark.asyncio
    async def test_non_empty_tags_still_write_through(self):
        """NULLIF 只把空串降级为 NULL，非空标签照常覆盖。"""
        dao = self._dao()
        tag = "🏛️|finance.macro_policy"
        await dao.save_market_news(self._item(tags=tag))
        sql, params = dao._write_db.call_args[0]
        assert self._TAGS_NO_WIPE in sql
        assert params[2] == tag

    @pytest.mark.asyncio
    async def test_none_tags_still_protected(self):
        """既有 None 语义不回归（缺失不清空既有标签）。"""
        dao = self._dao()
        await dao.save_market_news(self._item(tags=None))
        sql, _params = dao._write_db.call_args[0]
        assert self._TAGS_NO_WIPE in sql


# ---------- B4 match_news_to_stock 直接关联（§15.1 用例） ----------
def _cand(*entries):
    return [{"ts_code": c, "name": n} for c, n in entries]


class TestMatchNewsToStock:
    def test_full_code_sh_prefix(self):
        cands = _cand(("600519.SH", "贵州茅台"), ("000001.SZ", "平安银行"))
        assert match_news_to_stock("贵州茅台今日 SH600519 创历史新高", cands) == ["600519.SH"]

    def test_full_code_dot_suffix(self):
        cands = _cand(("600519.SH", "贵州茅台"))
        assert match_news_to_stock("关注 600519.SH 走势", cands) == ["600519.SH"]

    def test_bare_six_digit_in_pool(self):
        cands = _cand(("600519.SH", "贵州茅台"))
        assert match_news_to_stock("茅台 600519 涨停", cands) == ["600519.SH"]

    def test_bare_six_digit_not_in_pool_no_match(self):
        cands = _cand(("000001.SZ", "平安银行"))
        assert match_news_to_stock("白酒龙头 603555 异动", cands) == []

    def test_bare_date_segment_excluded(self):
        """19xx/20xx 日期段不误匹配。"""
        cands = _cand(("000001.SZ", "平安银行"))
        assert match_news_to_stock("资金面 202403 数据显示回暖", cands) == []

    def test_bare_money_amount_excluded(self):
        """大额金额（以 6 位连续数字形态）不误匹配候选代码。"""
        cands = _cand(("600519.SH", "贵州茅台"))
        assert match_news_to_stock("预计投入 888888 万元", cands) == []

    def test_consecutive_number_excluded(self):
        cands = _cand(("000001.SZ", "平安银行"))
        assert match_news_to_stock("测试序列 123456 结束", cands) == []

    def test_full_name_match(self):
        cands = _cand(("600519.SH", "贵州茅台酒股份有限公司"), ("000001.SZ", "平安银行"))
        assert match_news_to_stock("贵州茅台酒股份有限公司发布业绩预告", cands) == ["600519.SH"]

    def test_unique_short_name_match(self):
        """唯一且 >= 3 汉字的简称 → 直接匹配。"""
        cands = _cand(("600519.SH", "茅台酒"))
        assert match_news_to_stock("茅台酒涨价传闻", cands) == ["600519.SH"]

    def test_ambiguous_short_name_not_matched(self):
        """同名简称在候选池非唯一 → 歧义，不直接关联（>= 3 汉字仍不匹配）。"""
        cands = _cand(("000001.SZ", "茅台酒"), ("300001.SZ", "茅台酒"))
        assert match_news_to_stock("茅台酒发布重大事项", cands) == []

    def test_industry_theme_no_match(self):
        """行业/宏观推理（不含代码/名称）不关联。"""
        cands = _cand(("600519.SH", "贵州茅台"), ("000001.SZ", "平安银行"))
        assert match_news_to_stock("白酒板块今日资金净流入，食品饮料走强", cands) == []

    def test_short_two_hanzi_name_not_direct(self):
        """不足 3 汉字的简称不作为直接关联依据。"""
        cands = _cand(("600519.SH", "茅台"), ("000001.SZ", "银行"))  # 2 汉字简称应忽略
        # "银行"仅 2 汉字 → 不匹配；但 "茅台"2 汉字同样不匹配
        assert match_news_to_stock("银行板块拉升", cands) == []


# ---------- B4 dedupe_documents 确定性去重（§8.4） ----------
def _doc(source_kind, title, publish_time, url=None, content_hash=None):
    return {
        "source_kind": source_kind,
        "title": title,
        "publish_time": publish_time,
        "url": url,
        "content_hash": content_hash,
    }


_T = datetime.datetime(2024, 6, 15, 10, 0, 0)


class TestDedupeDocuments:
    def test_url_same_dropped(self):
        kept, dropped = dedupe_documents(
            [_doc("news", "A", _T, url="http://x/1"), _doc("news", "A复制", _T, url="http://x/1")]
        )
        assert len(kept) == 1
        assert dropped[0]["dedup_reason"] == "url_same"

    def test_hash_same_dropped(self):
        kept, dropped = dedupe_documents(
            [_doc("news", "A", _T, content_hash="h1"), _doc("news", "B", _T, content_hash="h1")]
        )
        assert len(kept) == 1
        assert dropped[0]["dedup_reason"] == "content_hash_same"

    def test_title_time_near_dropped_within_10min(self):
        kept, dropped = dedupe_documents(
            [_doc("news", "苹果  大跌", _T), _doc("news", "苹果 大跌", _T + datetime.timedelta(minutes=5))]
        )
        assert len(kept) == 1
        assert dropped[0]["dedup_reason"] == "title_time_similar"

    def test_announcement_same_day_counted_near(self):
        """公告同日算接近，即使无精确时间戳差异。"""
        kept, dropped = dedupe_documents(
            [
                _doc("announcement", "半年报", datetime.datetime(2024, 6, 15), content_hash="a"),
                _doc("announcement", "半年报", datetime.datetime(2024, 6, 15), content_hash="b"),
            ]
        )
        # content_hash 不同、无 url，但标题同 + 同日 → 去重
        assert len(kept) == 1
        assert dropped[0]["dedup_reason"] == "title_time_similar"

    def test_title_same_different_day_kept(self):
        kept, dropped = dedupe_documents(
            [_doc("news", "苹果大跌", _T), _doc("news", "苹果大跌", _T + datetime.timedelta(days=3))]
        )
        assert len(kept) == 2
        assert dropped == []

    def test_cross_source_kind_not_deduplicated(self):
        """跨 source_kind 不去重。"""
        kept, dropped = dedupe_documents(
            [_doc("announcement", "数月报告", _T, content_hash="h1"), _doc("news", "数月报告", _T, content_hash="h1")]
        )
        assert len(kept) == 2
        assert dropped == []
