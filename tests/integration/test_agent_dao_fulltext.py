"""AgentDao C-03-4 全文搜索投影集成测试（§9.6 search_text + §9.13 全文索引）。

真实 embedded PG 上验证：

- record_event 将内联公开正文（body_text）同事务投影到 search_text（§9.6
  「仅可读公开文本；清理同时删除」；§9.13「全文投影同事务」）；
- search_history 的 query_text 经 search_text ILIKE 子串匹配（含尾词），用户
  输入中的 LIKE 通配符（%/_）按字面量匹配（转义，不误匹配）；
- GIN tsvector 索引（idx_agent_message_search，C-01 0046 建立）随库存在；
  工程裁决：不用 to_tsvector 查询（simple 分词无法支撑中文），保持 ILIKE
  子串语义，索引/查询演化留痕（pg_trgm 备选未启用）。

依赖 ``real_embedded_pg`` fixture（临时目录隔离，符合隔离本地验证授权）。
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations


import pytest
from sqlalchemy import text

from core.agent_types import (
    AgentErrorCode,
    AgentServiceError,
    EventKind,
    HistoryQuery,
    HistoryRoundSelection,
    MessageRole,
    RecordEventRequest,
    json_doc,
)
from data.persistence.daos.agent_dao import AgentDao
from tests._helpers import create_test_engine
from tests._dao_reset import dao_embedded_url, truncate_dao_tables

pytestmark = [pytest.mark.integration, pytest.mark.embedded_real]

USER_SCOPE = "synthetic-user"


async def _setup(url: str) -> AgentDao:
    await truncate_dao_tables(url)
    return AgentDao(create_test_engine(url))


async def _seed_session(dao: AgentDao, session_id: str = "s-ft") -> None:
    from sqlalchemy import insert

    from data.persistence.models import AgentSession

    async with dao.engine.begin() as conn:
        await conn.execute(insert(AgentSession).values(user_scope=USER_SCOPE, session_id=session_id, title="全文会话"))


async def _record_message(
    dao: AgentDao,
    native_event_id: str,
    *,
    body_text: str | None = None,
    body_ref: str | None = None,
    search_text: str | None = None,
    session_id: str = "s-ft",
    role: MessageRole = MessageRole.ASSISTANT,
) -> int:
    request = RecordEventRequest(
        user_scope=USER_SCOPE,
        session_id=session_id,
        message_id=f"m-{native_event_id}",
        native_event_id=native_event_id,
        event_kind=EventKind.PUBLIC_MESSAGE_SAVED,
        subject_id=f"m-{native_event_id}",
        subject_revision=1,
        payload_kind="public_message_saved.v1",
        payload_canonical_json=json_doc({"role": role.value}),
        occurred_at="2026-06-01T12:00:00.000000Z",
        role=role,
        body_text=body_text,
        body_ref=body_ref,
        search_text=search_text,
    )
    fact = await dao.record_event(request)
    return fact.session_seq


async def _record_session_event(dao: AgentDao, native_event_id: str, *, session_id: str, subject_revision: int) -> int:
    """记录一条非公开事件（占用 ``session_seq``，公开消息序号因此出现空洞）。"""

    request = RecordEventRequest(
        user_scope=USER_SCOPE,
        session_id=session_id,
        message_id=f"m-{native_event_id}",
        native_event_id=native_event_id,
        event_kind=EventKind.SESSION_CHANGED,
        subject_id=session_id,
        subject_revision=subject_revision,
        payload_kind="session_changed.v1",
        payload_canonical_json=json_doc({"revision": subject_revision}),
        occurred_at="2026-06-01T12:00:00.000000Z",
    )
    fact = await dao.record_event(request)
    return fact.session_seq


async def _seed_branch(
    dao: AgentDao, *, source_session_id: str, cutoff_message_id: str | None, session_id: str = "s-branch"
) -> None:
    """按 revise 分支不复制正文的语义播种分支会话（冻结源会话 + 因果截点）。"""

    from sqlalchemy import insert

    from data.persistence.models import AgentSession

    async with dao.engine.begin() as conn:
        await conn.execute(
            insert(AgentSession).values(
                user_scope=USER_SCOPE,
                session_id=session_id,
                title="分支会话",
                parent_session_id=source_session_id,
                branch_metadata={
                    "schema_version": 1,
                    "source_session_id": source_session_id,
                    "source_message_id": cutoff_message_id,
                    "source_message_version": 1,
                    "causal_cutoff_message_id": cutoff_message_id,
                },
            )
        )


async def _search_text_of(dao: AgentDao, message_id: str) -> str | None:
    from sqlalchemy import select

    from data.persistence.models import AgentMessage

    async with dao.engine.begin() as conn:
        row = (
            await conn.execute(
                select(AgentMessage.search_text).where(
                    AgentMessage.user_scope == USER_SCOPE, AgentMessage.message_id == message_id
                )
            )
        ).first()
    return None if row is None else row.search_text


def _q(query_text: str) -> HistoryQuery:
    return HistoryQuery(
        scope="current_session",
        session_id="s-ft",
        round_selection=HistoryRoundSelection(kind="all_rounds"),
        query_text=query_text,
        time_basis="created",
        sort="newest_first",
    )


class TestSearchTextProjection:
    async def test_record_event_projects_declared_search_text(self, real_embedded_pg) -> None:
        # 投影合同（§9.6）：search_text 由调用方按公开性判定传入，DAO 同事务落列
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao)
        await _record_message(dao, "p1", body_text="包含回撤分析的公开正文", search_text="包含回撤分析的公开正文")
        assert await _search_text_of(dao, "m-p1") == "包含回撤分析的公开正文"

    async def test_record_event_without_declared_projection_stays_null(self, real_embedded_pg) -> None:
        # 未声明投影（search_text=None）→ 不自动以 body_text 兜底（公开性由调用方判定，留痕）
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao)
        await _record_message(dao, "r1", body_text="未声明投影的正文")
        assert await _search_text_of(dao, "m-r1") is None

    async def test_gin_index_present_after_upgrade(self, real_embedded_pg) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        async with dao.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE indexname = 'idx_agent_message_search' "
                        "AND tablename = 'agent_message'"
                    )
                )
            ).first()
        assert row is not None
        assert "to_tsvector" in row.indexdef
        assert "gin" in row.indexdef.lower()


class TestSearchQuerySemantics:
    async def test_query_text_matches_tail_of_body(self, real_embedded_pg) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao)
        await _record_message(
            dao, "t1", body_text="正文开头，尾部是阶段性结论词", search_text="正文开头，尾部是阶段性结论词"
        )
        await _record_message(dao, "t2", body_text="无关消息", search_text="无关消息")
        page = await dao.search_history(_q("阶段性结论"), user_scope=USER_SCOPE)
        assert [hit.message_id for hit in page.hits] == ["m-t1"]

    async def test_query_text_wildcards_matched_literally(self, real_embedded_pg) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao)
        # 正文字面含 % 与 _；通配符不展开为任意匹配
        await _record_message(dao, "w1", body_text="涨幅100%确定_度", search_text="涨幅100%确定_度")
        await _record_message(dao, "w2", body_text="涨幅任意值任意字符X度", search_text="涨幅任意值任意字符X度")
        page = await dao.search_history(_q("100%确定_度"), user_scope=USER_SCOPE)
        assert [hit.message_id for hit in page.hits] == ["m-w1"]

    async def test_query_text_empty_means_no_keyword_filter(self, real_embedded_pg) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao)
        await _record_message(dao, "e1", body_text="任意正文", search_text="任意正文")
        page = await dao.search_history(_q(""), user_scope=USER_SCOPE)
        assert [hit.message_id for hit in page.hits] == ["m-e1"]

    async def test_no_hits_is_explicit_empty_page(self, real_embedded_pg) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao)
        await _record_message(dao, "n1", body_text="正文", search_text="正文")
        page = await dao.search_history(_q("不存在的词"), user_scope=USER_SCOPE)
        assert page.hits == ()
        assert page.next_cursor is None

    async def test_corrupt_event_row_fail_closed_on_search(self, real_embedded_pg) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao)
        await _record_message(dao, "c1", body_text="正文", search_text="正文")
        # 破坏无值域 CHECK 的 payload_kind 列（空串合法入库但违反读取合同）→ fail-closed
        async with dao.engine.begin() as conn:
            await conn.execute(
                text("UPDATE agent_message SET payload_kind = '' WHERE user_scope = :u AND message_id = 'm-c1'"),
                {"u": USER_SCOPE},
            )
        with pytest.raises(AgentServiceError) as exc:
            await dao.search_history(_q("正文"), user_scope=USER_SCOPE)
        assert exc.value.code == AgentErrorCode.OPERATION_UNKNOWN


class TestSearchHistoryMessages:
    """OPT-03：``SearchableHistorySource`` 的下推检索（命中 + 上下文窗口，真实 PG）。"""

    async def test_hit_returns_context_window_in_ascending_order(self, real_embedded_pg) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao)
        await _record_message(dao, "h1", search_text="第一问", role=MessageRole.USER)
        await _record_message(dao, "h2", search_text="第一答")
        await _record_message(dao, "h3", search_text="第二问：回撤阈值怎么定", role=MessageRole.USER)
        await _record_message(dao, "h4", search_text="第二答")
        await _record_message(dao, "h5", search_text="第三问", role=MessageRole.USER)

        matches = await dao.search_history_messages(user_scope=USER_SCOPE, query="回撤阈值", limit=10, context_lines=2)

        assert len(matches) == 1
        match = matches[0]
        assert match.session_id == "s-ft"
        assert match.first_seq == 1  # 命中在第 3 条，向前取满 2 条
        assert [row.text for row in match.messages] == [
            "第一问",
            "第一答",
            "第二问：回撤阈值怎么定",
            "第二答",
            "第三问",
        ]

    async def test_cleaned_session_is_not_recallable(self, real_embedded_pg) -> None:
        from sqlalchemy import update

        from data.persistence.models import AgentSession

        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao)
        await _record_message(dao, "c1", search_text="已清理的回撤结论")
        async with dao.engine.begin() as conn:
            await conn.execute(
                update(AgentSession)
                .where(AgentSession.user_scope == USER_SCOPE, AgentSession.session_id == "s-ft")
                .values(cleaned_at=text("now()"))
            )

        assert await dao.search_history_messages(user_scope=USER_SCOPE, query="回撤结论") == ()

    async def test_session_narrowing_unknown_session_is_empty(self, real_embedded_pg) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao)
        await _record_message(dao, "n1", search_text="回撤结论")

        assert await dao.search_history_messages(user_scope=USER_SCOPE, query="回撤结论", session_id="s-unknown") == ()
        narrowed = await dao.search_history_messages(user_scope=USER_SCOPE, query="回撤结论", session_id="s-ft")
        assert len(narrowed) == 1

    async def test_session_narrowing_survives_global_superset_starvation(self, real_embedded_pg) -> None:
        """收窄必须在命中阶段生效：目标会话的命中不能被全局超集挤掉（静默空结果回归）。"""

        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao, "s-new")
        await _seed_session(dao, "s-old")
        for index in range(40):
            await _record_message(dao, f"new-{index}", search_text="回撤阈值研究", session_id="s-new")
        await _record_message(dao, "old-1", search_text="旧会话的回撤阈值结论", session_id="s-old")

        global_hits = await dao.search_history_messages(user_scope=USER_SCOPE, query="回撤阈值", limit=10)
        narrowed = await dao.search_history_messages(
            user_scope=USER_SCOPE, query="回撤阈值", limit=10, session_id="s-old"
        )

        assert {match.session_id for match in global_hits} == {"s-new"}
        assert len(narrowed) == 1
        assert narrowed[0].session_id == "s-old"
        assert any(row.text == "旧会话的回撤阈值结论" for row in narrowed[0].messages)

    async def test_terms_match_any_word_and_skip_private_body(self, real_embedded_pg) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao)
        await _record_message(dao, "t1", search_text="回撤阈值与止损")
        # 私有正文含关键词但公开投影不含 → 不得召回（R9）
        await _record_message(dao, "t2", body_text="私有：回撤阈值", search_text="无关公开文本")

        single = await dao.search_history_messages(user_scope=USER_SCOPE, query="止损")
        both = await dao.search_history_messages(user_scope=USER_SCOPE, query="回撤阈值")
        single_texts = [row.text for match in single for row in match.messages]
        both_texts = [row.text for match in both for row in match.messages]
        # 任一词命中即可；上下文可带出相邻同会话公开消息，但私有正文永不进入语料。
        assert "回撤阈值与止损" in single_texts
        assert "回撤阈值与止损" in both_texts
        assert "私有：回撤阈值" not in single_texts
        assert "私有：回撤阈值" not in both_texts

    async def test_recall_index_present_after_upgrade(self, real_embedded_pg) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        async with dao.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE indexname = 'idx_agent_message_history_public' "
                        "AND tablename = 'agent_message'"
                    )
                )
            ).first()
        assert row is not None
        assert "public_message_saved" in row.indexdef
        assert "(user_scope, session_id, session_seq)" in row.indexdef


class TestBranchSessionSearch:
    """LIVE-06：分支会话定向召回必须覆盖继承前缀（分支不复制父会话正文）。"""

    async def test_branch_search_covers_inherited_prefix_and_excludes_after_cutoff(self, real_embedded_pg) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao, "s-parent")
        await _record_message(dao, "p1", search_text="父会话回撤阈值结论", session_id="s-parent")
        await _record_message(dao, "p2", search_text="父会话第二问", session_id="s-parent")
        await _record_message(dao, "p3", search_text="父会话截点之后的回撤阈值追问", session_id="s-parent")
        await _seed_branch(dao, source_session_id="s-parent", cutoff_message_id="m-p2")
        await _record_message(dao, "b1", search_text="分支自身回撤阈值复核", session_id="s-branch")

        matches = await dao.search_history_messages(
            user_scope=USER_SCOPE, query="回撤阈值", limit=10, context_lines=1, session_id="s-branch"
        )

        texts = [row.text for match in matches for row in match.messages]
        assert "父会话回撤阈值结论" in texts  # 截点之前的父会话命中被覆盖
        assert "分支自身回撤阈值复核" in texts
        assert all("截点之后" not in text for text in texts)  # 截点之后零泄露

    async def test_branch_search_context_survives_non_public_event_gaps(self, real_embedded_pg) -> None:
        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao, "s-parent")
        await _record_message(dao, "g1", search_text="父会话第一问", session_id="s-parent")
        assert await _record_session_event(dao, "gap-1", session_id="s-parent", subject_revision=1) == 2
        await _record_message(dao, "g2", search_text="父会话回撤阈值结论", session_id="s-parent")
        assert await _record_session_event(dao, "gap-2", session_id="s-parent", subject_revision=2) == 4
        await _record_message(dao, "g3", search_text="父会话第二答", session_id="s-parent")
        await _seed_branch(dao, source_session_id="s-parent", cutoff_message_id="m-g3")

        matches = await dao.search_history_messages(
            user_scope=USER_SCOPE, query="回撤阈值", limit=10, context_lines=1, session_id="s-branch"
        )

        # 公开消息序号 1/3/5 存在非公开事件空洞：范围扫描会少取上下文。
        assert [[row.text for row in match.messages] for match in matches] == [
            ["父会话第一问", "父会话回撤阈值结论", "父会话第二答"]
        ]

    async def test_branch_search_excludes_cleaned_source_history(self, real_embedded_pg) -> None:
        from sqlalchemy import delete, update

        from data.persistence.models import AgentMessage, AgentSession

        dao = await _setup(dao_embedded_url(real_embedded_pg.url))
        await _seed_session(dao, "s-parent")
        await _record_message(dao, "k1", search_text="父会话回撤阈值结论", session_id="s-parent")
        await _record_message(dao, "k2", search_text="父会话第二问", session_id="s-parent")
        await _seed_branch(dao, source_session_id="s-parent", cutoff_message_id="m-k2")
        await _record_message(dao, "kb1", search_text="分支自身回撤阈值复核", session_id="s-branch")
        # 真实清理：父会话标记已清理且正文删除（截点消息随之消失）。
        async with dao.engine.begin() as conn:
            await conn.execute(
                update(AgentSession)
                .where(AgentSession.user_scope == USER_SCOPE, AgentSession.session_id == "s-parent")
                .values(cleaned_at=text("now()"))
            )
            await conn.execute(
                delete(AgentMessage).where(AgentMessage.user_scope == USER_SCOPE, AgentMessage.session_id == "s-parent")
            )

        matches = await dao.search_history_messages(
            user_scope=USER_SCOPE, query="回撤阈值", limit=10, session_id="s-branch"
        )

        assert [[row.text for row in match.messages] for match in matches] == [["分支自身回撤阈值复核"]]
