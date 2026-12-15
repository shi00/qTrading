"""跨会话历史召回语料源（C3）：把产品库的**公开**历史投影成原生 ``HistorySource``。

生产消费方：:mod:`services.agent_service.memory_wiring` 把本类实例交给原生
``pydantic_ai_harness.conversation_search.ConversationSearch``。召回只读：

- 会话目录：``AgentDao.list_history_sessions``（排除已清理会话）；
- 消息语料：``AgentDao.read_history_messages``（仅 ``search_text`` 公开导出投影，
  不读私有原文 ``body_text`` / ``model_text``，R9/T-05）；
- 检索（2.81.0 ``SearchableHistorySource``）：``AgentDao.search_history_messages``
  在库内完成命中扫描与上下文窗口（1 次命中查询 + 每命中 2 次窄窗口查询），
  不再把整段历史拉进内存排序。

每个 run 的 ``metadata['as_of']`` 记录该会话最后一次更新的时刻（原生工具结果不渲染
metadata，但调用方/审计可据此识别语料时点），不让旧结论冒充当前事实（R24 精神）。
``list_runs`` 按 ``HistorySource`` 契约以 ``started_at`` 升序返回。

不在本模块：BM25 排序与工具暴露（原生 ``ConversationSearch`` 承担；命中排序由
DAO 以发生时刻倒序近似）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final

from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai_harness.conversation_search import HistoryMatch
from pydantic_ai_harness.step_persistence import RunRecord

__all__ = [
    "AGENT_HISTORY_AGENT_NAME",
    "DEFAULT_HISTORY_MAX_MESSAGES",
    "DEFAULT_HISTORY_MAX_SESSIONS",
    "AgentDaoHistorySource",
]

#: 召回语料中标注的 agent 名（仅用于 run 归类，不参与权限判定）。
AGENT_HISTORY_AGENT_NAME: Final[str] = "qtrading"
#: 单次召回最多枚举的会话数（新→旧）。
DEFAULT_HISTORY_MAX_SESSIONS: Final[int] = 200
#: 单个会话最多投影的公开消息数（与 ``ConversationSearch.max_scanned_messages`` 同量级）。
DEFAULT_HISTORY_MAX_MESSAGES: Final[int] = 2000
#: ``RunRecord.metadata`` 标题上限（避免超长元数据）。
_MAX_TITLE_CHARS: Final[int] = 120


def _as_of_text(moment: datetime) -> str:
    """会话更新时刻的稳定文本表示（UTC 有则保留偏移，否则如实给本地值）。"""

    return moment.isoformat()


class AgentDaoHistorySource:
    """``HistorySource`` 实现：用户域内的公开会话历史（不含私有原文）。

    Args:
        dao: ``AgentDao``（生产）或同形只读替身（测试）。
        user_scope: 用户域；本实例**只**枚举该域数据，故调用方可用
            ``ConversationSearch(scope='all')`` 而不越权。
        max_sessions: 最多枚举的会话数。
        max_messages: 单会话最多投影的消息数。
    """

    def __init__(
        self,
        dao: Any,
        *,
        user_scope: str,
        max_sessions: int = DEFAULT_HISTORY_MAX_SESSIONS,
        max_messages: int = DEFAULT_HISTORY_MAX_MESSAGES,
    ) -> None:
        if not isinstance(user_scope, str) or not user_scope:
            raise ValueError("user_scope must be non-empty text")
        if isinstance(max_sessions, bool) or not isinstance(max_sessions, int) or max_sessions < 1:
            raise ValueError("max_sessions must be a positive int")
        if isinstance(max_messages, bool) or not isinstance(max_messages, int) or max_messages < 1:
            raise ValueError("max_messages must be a positive int")
        self._dao = dao
        self._user_scope = user_scope
        self._max_sessions = max_sessions
        self._max_messages = max_messages

    async def list_runs(self) -> list[RunRecord]:
        """返回用户域内可召回会话（``started_at`` 升序），``metadata`` 携带 ``as_of`` 与标题。"""

        rows = await self._dao.list_history_sessions(user_scope=self._user_scope, limit=self._max_sessions)
        # DAO 按最近更新取前 N 条；契约要求按开始时间升序（工具按此判断「最新」）。
        rows = sorted(rows, key=lambda row: row.created_at)
        return [
            RunRecord(
                run_id=row.session_id,
                conversation_id=None,
                agent_name=AGENT_HISTORY_AGENT_NAME,
                metadata={
                    "as_of": _as_of_text(row.updated_at),
                    "title": (row.title or "")[:_MAX_TITLE_CHARS],
                },
                started_at=row.created_at,
            )
            for row in rows
        ]

    async def run_history(
        self,
        *,
        run_id: str,
        cutoff_message_id: str | None = None,
        source_message_id: str | None = None,
    ) -> list[ModelMessage]:
        """返回一个会话的公开消息语料（升序）；未知/已清理会话返回空列表。

        ``cutoff_message_id`` 为因果前缀末条（含该条），``source_message_id``
        为未显式给截点时的源消息（取严格早于它的前缀）。二者皆空时由 DAO
        按会话自身（分支会话含继承前缀）投影。
        """

        if not isinstance(run_id, str) or not run_id:
            return []
        read_kwargs: dict[str, Any] = {
            "user_scope": self._user_scope,
            "session_id": run_id,
            "limit": self._max_messages,
        }
        if cutoff_message_id is not None:
            read_kwargs["cutoff_message_id"] = cutoff_message_id
        if source_message_id is not None:
            read_kwargs["source_message_id"] = source_message_id
        rows = await self._dao.read_history_messages(**read_kwargs)
        return self._messages_from_rows(rows)

    async def search(
        self,
        query: str,
        *,
        conversation_id: str | None = None,
        run_id: str | None = None,
        limit: int = 10,
        context_lines: int = 2,
    ) -> list[HistoryMatch]:
        """``SearchableHistorySource`` 实现：命中与上下文窗口都由 DAO 在库内完成。

        - 本实例已限定单一 ``user_scope``，**仅配合 ``ConversationSearch(scope='all')``
          使用**：本类恒返回 ``conversation_id=None``，若上层切成 ``scope='conversation'``，
          原生按会话过滤会把全部命中丢弃（静默空结果）；
          ``run_id`` / ``conversation_id`` 只做进一步收窄（本仓会话即 run，两者等价）。
        - 非法参数/空查询返回空列表（原生检索层不负责任何业务校验）。
        - ``first_index`` 取窗口首条的 ``session_seq``，供摘录编号。
        """

        if not isinstance(query, str) or not query.strip():
            return []
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return []
        if isinstance(context_lines, bool) or not isinstance(context_lines, int) or context_lines < 0:
            return []
        target = run_id if run_id is not None else conversation_id
        if target is not None and (not isinstance(target, str) or not target):
            return []
        rows = await self._dao.search_history_messages(
            user_scope=self._user_scope,
            query=query,
            session_id=target,
            limit=limit,
            context_lines=context_lines,
        )
        return [
            HistoryMatch(
                messages=self._messages_from_rows(row.messages),
                conversation_id=None,
                run_id=row.session_id,
                first_index=row.first_seq,
            )
            for row in rows
        ]

    @staticmethod
    def _messages_from_rows(rows: Any) -> list[ModelMessage]:
        """公开历史行 → SDK 消息（只投影 ``search_text``，空文本跳过）。"""

        messages: list[ModelMessage] = []
        for row in rows:
            content = row.text
            if not isinstance(content, str) or not content.strip():
                continue
            if row.role == "user":
                messages.append(ModelRequest(parts=[UserPromptPart(content=content)]))
            elif row.role == "assistant":
                messages.append(ModelResponse(parts=[TextPart(content=content)]))
        return messages
