"""EgressAuditViewModel — 数据出口审计聚合 ViewModel (SEC-03 + D8-07)。

承担「数据出口」面板的聚合展示数据编排：读取 EgressAudit 单例的今日/本月
按目的地分档聚合 + 本会话外发分档计数，暴露给 View（面板表格 + 状态栏指示器）。

设计要点（CLAUDE.md §3.2 MVVM）：
- frozen state snapshot (EgressAuditState dataclass)
- 纯状态+命令层，不 import flet / 不感知 locale
- 同步阻塞聚合查盘经 EgressAudit.get_aggregates()（内部经 ThreadPoolManager IO 池，
  R16），VM 仅 await 该 command
- D8-07/R21：聚合结果携带 degraded / io_error / corrupt_lines，读取不完整必须显式
  传达到 View；读取抛异常时置 load_error，禁止渲染为「暂无外发记录」或确定零计数
- R2: asyncio.CancelledError 显式 raise，不被 except Exception 吞没
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ui.viewmodels.observable_mixin import ObservableViewModelMixin
from utils.sanitizers import DataSanitizer

if TYPE_CHECKING:
    from utils.egress_audit import EgressAggregate

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EgressAggRow:
    """按目的地聚合的一行（面板表格，按出站状态分档）。"""

    destination: str  # "llm:<effective_model>"
    sent_count: int  # 确认响应成功
    unsent_count: int  # 可证连接前本地拦截/未出站
    unconfirmed_count: int  # 出站未确证成功（超时/取消/服务端拒绝/未知）
    legacy_unknown_count: int  # 存量无 status 记录（不臆断为未发送）
    payload_size_bytes: int  # 审计记录载荷字节合计

    @property
    def total_count(self) -> int:
        """全部档位记录数（仅用于排序/展示总计）。"""
        return self.sent_count + self.unsent_count + self.unconfirmed_count + self.legacy_unknown_count


@dataclass(frozen=True)
class EgressAuditState:
    """EgressAuditViewModel 的不可变 state snapshot。"""

    # 今日/本月按目的地分档聚合（面板表格行）；空 tuple 表示未加载/降级/暂无记录
    today_rows: tuple[EgressAggRow, ...] = ()
    month_rows: tuple[EgressAggRow, ...] = ()
    # 本会话外发分档计数（状态栏指示器 + 面板说明）
    session_sent: int = 0
    session_unsent: int = 0
    session_unconfirmed: int = 0
    # 是否已成功完成扫描（区分「未加载」与「已加载但无记录」）
    loaded: bool = False
    # 扫描不完整（OSError / 损坏行）→ View 必须展示显式降级提示（R21）
    degraded: bool = False
    io_error: bool = False
    corrupt_lines: int = 0
    # 读取命令抛异常（未得到扫描结果）→ View 展示读取失败，禁止空态文案
    load_error: bool = False


class EgressAuditViewModel(ObservableViewModelMixin[EgressAuditState]):
    """数据出口审计聚合 ViewModel（SEC-03 面板 + 状态栏指示器）。"""

    def __init__(self) -> None:
        self._state = EgressAuditState()
        self._init_mixin_fields()

    async def load_aggregates(self) -> None:
        """读取今日/本月分档聚合 + 会话分档计数到 state。

        EgressAudit.get_aggregates() 内部经 ThreadPoolManager IO 池扫 JSONL 文件
        （唯一事实源），不阻塞事件循环线程（R16）。async-native，无需再包线程池。
        R2: asyncio.CancelledError 必须 raise，不被 except Exception 吞没。
        """
        try:
            from utils.egress_audit import EgressAudit as _EgressAudit

            audit = _EgressAudit()
            result = await audit.get_aggregates()
            breakdown = audit.get_session_breakdown()
        except asyncio.CancelledError:
            raise  # R2: 必须传播
        except Exception as ex:
            logger.debug(
                "[EgressAuditVM] Failed to load egress aggregates: %s",
                DataSanitizer.sanitize_error(ex),  # R9: 扫描异常可能含用户目录路径
            )
            self._set_state(
                today_rows=(),
                month_rows=(),
                session_sent=0,
                session_unsent=0,
                session_unconfirmed=0,
                loaded=False,
                degraded=False,
                io_error=False,
                corrupt_lines=0,
                load_error=True,
            )
            return

        self._set_state(
            today_rows=_to_rows(result.today),
            month_rows=_to_rows(result.month),
            session_sent=breakdown.sent,
            session_unsent=breakdown.unsent,
            session_unconfirmed=breakdown.unconfirmed,
            loaded=True,
            degraded=result.degraded,
            io_error=result.io_error,
            corrupt_lines=result.corrupt_lines,
            load_error=False,
        )


def _to_rows(agg: dict[str, EgressAggregate]) -> tuple[EgressAggRow, ...]:
    """把 ``{destination: EgressAggregate}`` 映射为行元组（按总次数降序，供 UI 排序展示）。"""
    rows = [
        EgressAggRow(
            destination=dest,
            sent_count=item.sent_count,
            unsent_count=item.unsent_count,
            unconfirmed_count=item.unconfirmed_count,
            legacy_unknown_count=item.legacy_unknown_count,
            payload_size_bytes=item.payload_size_bytes,
        )
        for dest, item in agg.items()
    ]
    rows.sort(key=lambda r: r.total_count, reverse=True)
    return tuple(rows)
