"""SessionStream 切片 VM（F-12b）：会话导航、消息/执行树展示与流式消费。

字段归属见 ``STREAM_FIELDS``；命令直接写组合根聚合 state（单一写入口），
流订阅任务/订阅键由本 VM 独占持有，``dispose()`` 级联取消（R2 取消原样传播）。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from typing import Any, cast

from core.agent_types import EventReadQuery
from ui.viewmodels.research_observer_slice_base import ResearchObserverSliceViewModel
from ui.viewmodels.research_observer_view_model import (
    CATCH_UP_INCOMPLETE,
    ObservationViewState,
    _EVENT_CATCH_UP_MAX_PAGES,
    _EVENT_CATCH_UP_PAGE,
    _LIVE_SYNC_LOADING_WAIT_ATTEMPTS,
    _LIVE_SYNC_LOADING_WAIT_SECONDS,
    _LIVE_SYNC_MIN_INTERVAL_SECONDS,
    _STREAM_FLUSH_SECONDS,
    _ancestor_path,
    _execution_ids,
    _flatten_executions,
    _normalized_collapsed,
    _normalized_selection,
    _progress_summary,
    _project_artifacts,
    _project_messages,
    _subtree_ids,
)

logger = logging.getLogger(__name__)

#: 零模型成本的轻量清理处理器（只删/去重/截断既有内容，不重写历史）：
#: 这类压缩不产生新摘要，不弹「正在整理」重型横幅，只静默收起提示（BUG-04）。
_LIGHTWEIGHT_COMPACTION_HANDLERS = frozenset(
    {
        "deduplicate_file_reads",
        "clear_tool_results",
        "prune_tool_results",
        "clamp_oversized_messages",
    }
)


class SessionStreamViewModel(ResearchObserverSliceViewModel):
    """会话流/消息/执行树展示切片（高频 50ms 批合并；不负责执行控制）。"""

    def __init__(self, shell: Any, owned: Iterable[str]) -> None:
        super().__init__(shell, owned)
        #: 流展示订阅任务/订阅键（``None`` 键 = 新会话待采纳的全会话订阅）。
        self._stream_subscription: Any | None = None
        self._stream_task: asyncio.Task[None] | None = None
        self._stream_loop: asyncio.AbstractEventLoop | None = None
        self._stream_watch_started = False
        self._stream_watch_key: str | None = None
        self._stream_adopted_session: str | None = None

    # ------------------------------------------------------------------
    # 会话导航
    # ------------------------------------------------------------------

    async def open_session(self, session_id: str) -> None:
        """导航到精确会话（建稿回执驱动；不退回历史首条、不派发研究）。"""

        if self._service is None or not self._state.available:
            self._set_state(error_key=self._state.unavailable_reason_key)
            return
        target = (session_id or "").strip()
        if not target:
            return
        # 清理预览绑定原会话：切走后不得沿用旧会话的冻结集合。
        self._set_state(cleanup_preview=None, cleanup_error_key=None, cleanup_error_code=None)
        await self._refresh(target)

    # ------------------------------------------------------------------
    # 只读观察位置命令（不派发、不控制执行）
    # ------------------------------------------------------------------

    def toggle_execution(self, execution_id: str) -> None:
        """展开/收起子任务节点（纯展示状态；共享 VM 持有，切页不丢）。"""

        executions = self._shell.raw_executions
        if execution_id not in _execution_ids(executions):
            return
        collapsed = set(self._shell.state.collapsed_execution_ids)
        if execution_id in collapsed:
            collapsed.discard(execution_id)
        else:
            collapsed.add(execution_id)
        normalized = _normalized_collapsed(executions, tuple(collapsed))
        self._set_state(
            collapsed_execution_ids=normalized,
            **self._projection_changes(
                selected=self._shell.state.selected_execution_id,
                collapsed=normalized,
            ),
        )

    def select_execution(self, execution_id: str | None, *, scroll_anchor: str | None = None) -> None:
        """改变观察位置（整会话 / 某执行子树）；只改展示过滤，不改变研究执行。

        子会话为只读视图，返回父级即恢复到上一现场：``scroll_anchor`` 由 View 上报
        当前滚动锚点，离开节点前存入可注入的现场存储；返回该节点时恢复锚点与
        离开时选中的子执行（父→子→返回父两级返回）。
        """

        current = self._shell.state.selected_execution_id
        executions = self._shell.raw_executions
        selected = _normalized_selection(executions, execution_id)
        self._save_view_state(current, scroll_anchor=scroll_anchor, leaving_to=selected)
        restored = self._load_view_state(selected)
        self._set_state(
            selected_execution_id=selected,
            restored_scroll_anchor=restored.scroll_anchor if restored is not None else None,
            restored_child_selection=restored.selected_execution_id if restored is not None else None,
            **self._observation_changes(selected),
            **self._progress_changes(),
            **self._projection_changes(
                selected=selected,
                collapsed=self._shell.state.collapsed_execution_ids,
            ),
        )

    def _save_view_state(
        self,
        execution_id: str | None,
        *,
        scroll_anchor: str | None,
        leaving_to: str | None,
    ) -> None:
        """离开某观察节点前保存现场（会话隔离；无会话不保存，避免跨会话锚点）。"""

        session_id = self._shell.state.session_id
        if session_id is None:
            return
        self._view_store.save(
            session_id,
            execution_id or "",
            ObservationViewState(scroll_anchor=scroll_anchor, selected_execution_id=leaving_to),
        )

    def _load_view_state(self, execution_id: str | None) -> ObservationViewState | None:
        session_id = self._shell.state.session_id
        if session_id is None:
            return None
        return self._view_store.load(session_id, execution_id or "")

    def _observation_changes(self, selected: str | None) -> dict[str, Any]:
        """观察位置派生：父链与「返回父级」目标（无父即整会话，返回 None）。"""

        path = _ancestor_path(self._shell.raw_executions, selected)
        return {
            "observation_path": path,
            "return_to_execution_id": path[-1] if path else None,
        }

    def _progress_changes(self, *, streaming: bool | None = None) -> dict[str, Any]:
        """按当前已知事实重算首层进度（未读到会话时显式未知，R21）。"""

        return {
            "progress": _progress_summary(
                session_known=self._shell.state.session_id is not None,
                executions=self._shell.raw_executions,
                pending_count=self._shell.state.pending_count,
                artifact_count=len(self._shell.raw_artifacts),
                streaming=bool(self._state.stream_fragments) if streaming is None else streaming,
            )
        }

    def _projection_changes(self, *, selected: str | None, collapsed: tuple[str, ...]) -> dict[str, Any]:
        """按观察位置重算树/消息/成果（纯函数投影，不发任何请求）。"""

        raw_executions = self._shell.raw_executions
        only_ids = _subtree_ids(raw_executions, selected) if selected is not None else None
        return {
            "execution_nodes": _flatten_executions(
                raw_executions,
                collapsed=frozenset(collapsed),
                only_ids=only_ids,
            ),
            "messages": _project_messages(self._shell.raw_messages, only_ids=only_ids),
            "artifacts": _project_artifacts(self._shell.raw_artifacts, only_ids=only_ids),
        }

    # ------------------------------------------------------------------
    # 增量流式呈现（W-13：受治理片段；合成片段显式标记，不混入真实正文）
    # ------------------------------------------------------------------

    def apply_stream_event(self, event: object, *, synthetic: bool = False) -> None:
        """合并一个受治理流事件（``LeafStreamEvent`` / ``ChatStreamEvent`` 形态）。"""

        # N01：惰性导入，避免 UI 模块导入期拉入 ``services.agent_service`` 重依赖。
        from services.agent_service.model import (
            STREAM_SOURCE_MODEL,
            STREAM_SOURCE_SYNTHETIC,
            project_stream_text_fragment,
        )

        if getattr(event, "kind", None) == "reset":
            self.reset_stream()
            return
        fragment = project_stream_text_fragment(
            event,
            source=STREAM_SOURCE_SYNTHETIC if synthetic else STREAM_SOURCE_MODEL,
        )
        if fragment is None:
            return
        self._merge_stream_fragment(fragment)

    def apply_stream_text(
        self,
        text: str,
        *,
        sequence: int | None = None,
        synthetic: bool = False,
    ) -> None:
        """合并一段增量文本（无来源事件时的入口；``sequence`` 缺省按已并入序号 +1）。"""

        if not text:
            return
        # N01：惰性导入，避免 UI 模块导入期拉入 ``services.agent_service`` 重依赖。
        from services.agent_service.model import (
            STREAM_SOURCE_MODEL,
            STREAM_SOURCE_SYNTHETIC,
            StreamedTextFragment,
        )

        resolved = sequence if sequence is not None else self._next_stream_sequence()
        self._merge_stream_fragment(
            StreamedTextFragment(
                sequence=resolved,
                text=text,
                source=STREAM_SOURCE_SYNTHETIC if synthetic else STREAM_SOURCE_MODEL,
            )
        )

    def _merge_stream_fragment(self, fragment: Any) -> None:
        """按序号幂等合并（重复序号覆盖为同一片段，乱序按序插入）。"""

        self._set_state(**self._stream_merge_changes(fragment))

    def _stream_merge_changes(self, fragment: Any) -> dict[str, Any]:
        """计算并合并片段后的 state 变更（供单片段与 50ms 批合并共用一次通知）。"""

        # N01：惰性导入，避免 UI 模块导入期拉入 ``services.agent_service`` 重依赖。
        from services.agent_service.model import STREAM_SOURCE_MODEL

        fragments = [item for item in self._state.stream_fragments if item.sequence != fragment.sequence]
        fragments.append(fragment)
        fragments.sort(key=lambda item: item.sequence)
        return {
            "stream_fragments": tuple(fragments),
            "stream_text": "".join(item.text for item in fragments if item.source == STREAM_SOURCE_MODEL),
            "stream_synthetic_visible": any(item.synthetic for item in fragments),
            **self._progress_changes(streaming=True),
        }

    def reset_stream(self) -> None:
        """清空内存增量片段（断线/切会话/attempt 取代；不影响持久化消息与执行）。"""

        self._set_state(
            stream_fragments=(),
            stream_text="",
            stream_thinking_summary="",
            stream_synthetic_visible=False,
            stream_tool_name=None,
            stream_compaction_kind=None,
            stream_compaction_reason=None,
            stream_compaction_messages_before=None,
            stream_compaction_messages_after=None,
            **self._progress_changes(streaming=False),
        )

    # ------------------------------------------------------------------
    # F-02：会话流展示通道订阅（50ms 批合并；仅展示，不落库）
    # ------------------------------------------------------------------

    def start_stream_watch(self, session_id: str | None) -> None:
        """订阅会话流（``None`` = 新会话待采纳的全会话订阅）；未接线时零副作用。"""

        hub = self._stream_hub
        if hub is None:
            return
        if self._stream_watch_started and self._stream_watch_key == session_id:
            return
        self.stop_stream_watch()
        try:
            subscription = hub.subscribe(session_id)
        except Exception as e:  # 展示通道故障不得影响受理/读取（只记录类型名）
            logger.warning("[SessionStreamVM] stream hub subscribe failed: %s", type(e).__name__)
            return
        self._stream_subscription = subscription
        self._stream_watch_key = session_id
        self._stream_adopted_session = None
        self._stream_watch_started = True
        self._stream_loop = asyncio.get_running_loop()
        try:
            self._stream_task = asyncio.create_task(self._consume_stream(subscription))
        except RuntimeError:  # 无运行循环（同步测试/关闭中）：不建任务，不伪造订阅
            self._stream_watch_started = False
            self._stream_subscription = None
            self._stream_loop = None
            subscription.close()

    def stop_stream_watch(self) -> None:
        """停止当前订阅（幂等；取消任务并向 Hub 注销）。"""

        task = self._stream_task
        subscription = self._stream_subscription
        loop = self._stream_loop
        self._stream_task = None
        self._stream_subscription = None
        self._stream_loop = None
        self._stream_watch_started = False
        self._stream_adopted_session = None
        if task is not None:
            self._cancel_stream_task(task, loop if loop is not None else self._get_loop_or_none())
        if subscription is not None:
            try:
                subscription.close()
            except Exception as e:  # 注销失败不影响关闭流程（幂等 close）
                logger.warning("[SessionStreamVM] stream unsubscribe failed: %s", type(e).__name__)

    @staticmethod
    def _cancel_stream_task(task: asyncio.Task[None], loop: asyncio.AbstractEventLoop | None) -> None:
        if task.done():
            return
        try:
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(task.cancel)
            else:
                task.cancel()
        except RuntimeError:
            return

    async def _consume_stream(self, subscription: Any) -> None:
        """消费会话流：text_delta 50ms 合并为一次 state 通知；取消原样传播（R2）。"""

        # N01：惰性导入，避免 UI 模块导入期拉入 ``services.agent_service`` 重依赖。
        from services.agent_service.model import STREAM_SOURCE_MODEL, StreamedTextFragment

        loop = asyncio.get_running_loop()
        buffer: list[str] = []
        thinking_buffer: list[str] = []
        tool_name: str | None = None
        tool_changed = False
        flush_handle: asyncio.TimerHandle | None = None

        def _flush() -> None:
            nonlocal flush_handle, tool_name, tool_changed
            flush_handle = None
            if self._stream_subscription is not subscription:
                # 旧订阅（已切会话/销毁）的计时器不得写 state。
                return
            text = "".join(buffer)
            buffer.clear()
            thinking = "".join(thinking_buffer)
            thinking_buffer.clear()
            pending_tool = tool_name
            should_update_tool = tool_changed
            tool_changed = False
            changes: dict[str, Any] = {}
            if text:
                changes.update(
                    self._stream_merge_changes(
                        StreamedTextFragment(
                            sequence=self._next_stream_sequence(),
                            text=text,
                            source=STREAM_SOURCE_MODEL,
                        )
                    )
                )
            if thinking:
                # 思考摘要与正文一样走批合并：每 token 同步重绘会 O(N²) 拼接并卡死 UI。
                changes["stream_thinking_summary"] = self._state.stream_thinking_summary + thinking
            if should_update_tool and pending_tool != self._state.stream_tool_name:
                changes["stream_tool_name"] = pending_tool
            if changes:
                self._set_state(**changes)

        cancelled = False
        stale = False
        try:
            while True:
                event = await subscription.get()
                if event is None:
                    break
                if self._stream_subscription is not subscription:
                    # 已切到新会话/新订阅：旧消费者不得再写 state。
                    stale = True
                    break
                kind = getattr(event, "kind", None)
                event_session = getattr(event, "session_id", None)
                if self._stream_watch_key is None:
                    # 新会话：只采纳主回合事件以对接会话 id，避免误采纳其他会话的叶流。
                    expected = self._stream_adopted_session
                    if expected is None:
                        if getattr(event, "source", None) != "main_turn":
                            continue
                        if not isinstance(event_session, str) or not event_session:
                            continue
                        self._stream_adopted_session = event_session
                        expected = event_session
                    if isinstance(event_session, str) and event_session != expected:
                        continue
                if kind == "reset":
                    if flush_handle is not None:
                        flush_handle.cancel()
                        flush_handle = None
                    buffer.clear()
                    thinking_buffer.clear()
                    tool_name = None
                    tool_changed = False
                    self.reset_stream()
                    continue
                if kind in ("text_delta", "text"):
                    delta = getattr(event, "text_delta", None)
                    if isinstance(delta, str) and delta:
                        buffer.append(delta)
                elif kind == "thinking_summary":
                    delta = getattr(event, "text_delta", None)
                    if isinstance(delta, str) and delta:
                        # 只并入临时折叠区；不入 stream_fragments/历史/导出（E4）。
                        # 与其他分片一并走 50ms 批合并，避免逐 token 同步重绘。
                        thinking_buffer.append(delta)
                elif kind == "tool_call":
                    name = getattr(event, "tool_name", None)
                    if isinstance(name, str) and name:
                        tool_name = name
                        tool_changed = True
                elif kind in ("tool_result", "finish"):
                    tool_name = None
                    tool_changed = True
                    if kind == "finish" and self._state.stream_thinking_summary:
                        self._set_state(stream_thinking_summary="")
                    if kind == "finish" and self._state.stream_compaction_kind is not None:
                        # 压缩提示属临时通道：回合结束即收起，避免「正在整理」常驻误导。
                        self._set_state(
                            stream_compaction_kind=None,
                            stream_compaction_reason=None,
                            stream_compaction_messages_before=None,
                            stream_compaction_messages_after=None,
                        )
                elif kind in ("compaction_start", "compaction_end"):
                    reason = getattr(event, "compaction_reason", None)
                    handler = getattr(event, "compaction_handler", None)
                    messages_before = getattr(event, "messages_before", None)
                    messages_after = getattr(event, "messages_after", None)
                    before = (
                        messages_before
                        if isinstance(messages_before, int) and not isinstance(messages_before, bool)
                        else None
                    )
                    after = (
                        messages_after
                        if isinstance(messages_after, int) and not isinstance(messages_after, bool)
                        else None
                    )
                    lightweight = isinstance(handler, str) and handler in _LIGHTWEIGHT_COMPACTION_HANDLERS
                    if kind == "compaction_end" and (
                        lightweight or (before is not None and after is not None and after >= before)
                    ):
                        # 零缩减或零成本轻量清理（去重/清工具结果/截断）没有重写历史，
                        # 不弹「正在整理」干扰横幅，只静默收起提示。
                        self._set_state(
                            stream_compaction_kind=None,
                            stream_compaction_reason=None,
                            stream_compaction_messages_before=None,
                            stream_compaction_messages_after=None,
                        )
                    else:
                        self._set_state(
                            stream_compaction_kind=kind,
                            stream_compaction_reason=reason if isinstance(reason, str) else None,
                            stream_compaction_messages_before=before,
                            stream_compaction_messages_after=after,
                        )
                if (buffer or thinking_buffer or tool_changed) and flush_handle is None:
                    flush_handle = loop.call_later(_STREAM_FLUSH_SECONDS, _flush)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if flush_handle is not None:
                flush_handle.cancel()
            if not cancelled and not stale:
                # 取消/过期订阅不再写 state，避免旧会话尾片段落入新会话。
                _flush()
            try:
                subscription.close()
            except Exception as e:  # 关闭失败不掩盖取消/异常
                logger.warning("[SessionStreamVM] stream close failed: %s", type(e).__name__)

    def _on_after_dispose(
        self,
        subs_snapshot: list[Callable[[Any], None]],
        pending_snapshot: Any,
        captured_loop: asyncio.AbstractEventLoop | None,
    ) -> None:
        """销毁后取消流订阅任务（跨线程安全）；不得留下后台消费者。"""

        task = self._stream_task
        subscription = self._stream_subscription
        loop = self._stream_loop
        self._stream_task = None
        self._stream_subscription = None
        self._stream_loop = None
        self._stream_watch_started = False
        self._stream_adopted_session = None
        if task is not None:
            self._cancel_stream_task(task, loop if loop is not None else captured_loop)
        if subscription is not None:
            try:
                subscription.close()
            except Exception as e:
                logger.warning("[SessionStreamVM] stream close on dispose failed: %s", type(e).__name__)

    def _next_stream_sequence(self) -> int:
        fragments = self._state.stream_fragments
        return (max((item.sequence for item in fragments), default=0)) + 1

    # ------------------------------------------------------------------
    # F-08：观察层实时同步（持久事件订阅；仅触发只读刷新，不控制执行）
    # ------------------------------------------------------------------

    async def watch_live_events(self, *, on_activity: Callable[[], None] | None = None) -> None:
        """订阅当前会话的持久事件并节流刷新（观察层打开期间；退订不影响执行）。"""

        service = self._service
        session_id = self._shell.state.session_id
        if service is None or not self._shell.state.available or session_id is None:
            return
        observer = getattr(service, "observe_session", None)
        if not callable(observer):
            # 未接线持久观察：保持既有手动刷新行为，不起后台任务、不伪造订阅。
            return
        try:
            iterator = cast("Callable[..., AsyncIterator[Any]]", observer)(
                session_id,
                user_scope=self._user_scope,
                after_seq=self._state.authoritative_seq,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[SessionStreamVM] live subscribe failed: %s", type(e).__name__)
            return
        try:
            await self._consume_live_events(iterator, session_id=session_id, on_activity=on_activity)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # 读取面故障降级为「不再实时刷新」，保留手动刷新与既有快照（不伪装成功）。
            logger.warning("[SessionStreamVM] live sync stopped: %s", type(e).__name__)
        finally:
            aclose = getattr(iterator, "aclose", None)
            if callable(aclose):
                close_iterator = cast("Callable[[], Awaitable[None]]", aclose)
                try:
                    await close_iterator()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning("[SessionStreamVM] live close failed: %s", type(e).__name__)

    async def _consume_live_events(
        self,
        iterator: AsyncIterator[Any],
        *,
        session_id: str,
        on_activity: Callable[[], None] | None = None,
    ) -> None:
        """消费持久事件：合并突发事件为一次权威刷新；切会话即退出（由订阅方重订）。"""

        loop = asyncio.get_running_loop()
        last_refresh_at: float | None = None
        while True:
            try:
                # 事件内容不直接投影：它只是「有新持久事实」的唤醒信号，
                # 权威内容统一由 refresh 从读取面重读（避免两套投影口径）。
                await anext(iterator)
            except StopAsyncIteration:
                return
            if self._shell.state.session_id != session_id:
                return  # 已切会话：旧会话事件不得继续驱动刷新（订阅方会按新会话重订）
            if last_refresh_at is not None:
                wait_s = _LIVE_SYNC_MIN_INTERVAL_SECONDS - (loop.time() - last_refresh_at)
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
            for _attempt in range(_LIVE_SYNC_LOADING_WAIT_ATTEMPTS):
                if not self._shell.state.loading:
                    break
                await asyncio.sleep(_LIVE_SYNC_LOADING_WAIT_SECONDS)
            await self._refresh(preserve_stream=True, silent=True)
            last_refresh_at = loop.time()
            if on_activity is not None:
                try:
                    on_activity()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # 外部钩子（决定中心刷新）失败不影响实时同步
                    logger.warning("[SessionStreamVM] live activity hook failed: %s", type(e).__name__)

    # ------------------------------------------------------------------
    # 返焦/重连：以持久化事件为权威补齐（W-13）
    # ------------------------------------------------------------------

    async def catch_up(self) -> None:
        """窗口返焦或连接恢复时自动核权威：先追平持久事件，再重读会话快照。"""

        if self._service is None or not self._shell.state.available:
            return
        session_id = self._shell.state.session_id
        if session_id is None:
            await self._refresh()
            return
        await self._reconcile_persisted_events(session_id)
        await self._refresh()

    async def _reconcile_persisted_events(self, session_id: str) -> None:
        """按 ``authoritative_seq`` 有界追平持久事件；未追平如实报码，不宣称已核。"""

        service = self._service
        reader = getattr(service, "read_events", None) if service is not None else None
        if not callable(reader):
            # 未接线事件读取：仍以会话首读为权威（refresh），不报成功也不报错。
            return
        read_events = cast("Callable[[EventReadQuery], Awaitable[Any]]", reader)
        after_seq = self._state.authoritative_seq
        cursor = after_seq
        incomplete = False
        try:
            for _page_index in range(_EVENT_CATCH_UP_MAX_PAGES):
                page = await read_events(
                    EventReadQuery(
                        user_scope=self._user_scope,
                        session_id=session_id,
                        after_seq=cursor,
                        limit=_EVENT_CATCH_UP_PAGE,
                    )
                )
                for event in getattr(page, "events", ()):
                    seq = getattr(event, "session_seq", None)
                    if isinstance(seq, int) and not isinstance(seq, bool) and seq > cursor:
                        cursor = seq
                last_seq = getattr(page, "last_seq", None)
                if isinstance(last_seq, int) and not isinstance(last_seq, bool) and last_seq > cursor:
                    cursor = last_seq
                if not bool(getattr(page, "has_more", False)):
                    break
            else:
                incomplete = True  # 达到页数上限仍有更多：不宣称已核（R21）
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._set_state(last_catch_up_error_code=self._error_code(e))
            return
        changes: dict[str, Any] = {
            "last_catch_up_error_code": CATCH_UP_INCOMPLETE if incomplete else None,
            "authoritative_seq": cursor,
        }
        if cursor > after_seq:
            # 持久事件确认了更新事实：内存增量被权威快照取代（后续 refresh 投影）。
            changes.update(
                stream_fragments=(), stream_text="", stream_thinking_summary="", stream_synthetic_visible=False
            )
        self._set_state(**changes)
