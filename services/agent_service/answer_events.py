"""原生答复事件解析端口（ADR-0022 3-2）：持久令牌与旧进程内令牌分流。

叶运行已提升到 DBOS workflow 代码（ADR-0022 3-1），工具审批 / 叶内追问的
``resume_token`` 由持久执行引擎发放，形态为 ``<workflow_id>:<32 位十六进制事件键>``。
答复侧必须按该令牌调用引擎的 ``resolve_external_event``（DBOS 消息），否则等待方
永远收不到答复——进程内 ``resolve_external_event`` 只认本进程的随机令牌。

升级前已在途的旧令牌（进程内随机 ID）仍走 pydantic-ai 的进程内解析，直到旧执行
清空；两类令牌按形态分流，不猜测来源。返回值只表达「答复是否已被投递通道接受」：
进程内令牌无等待者、引擎明确报令牌非法或 workflow 不存在时返回 ``False``；持久令牌
发送成功后引擎无法证明仍有等待者（workflow 已终态时消息可能无消费者），故 ``True``
只代表「消息已被引擎接受」，不谎报「确有等待被唤醒」。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Final

from pydantic_ai.exceptions import UserError

logger = logging.getLogger(__name__)

#: 持久执行令牌形态：``<workflow_id>:<32 位小写十六进制事件键>``（与 DBOS 引擎同构）。
#: 旧进程内令牌为 pydantic-ai 的随机 URL-safe 串，不含该后缀，故可稳定分流。
_DURABLE_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(r".+:[0-9a-f]{32}")


def is_durable_event_token(token: str) -> bool:
    """令牌是否来自持久执行引擎（``workflow_id:32hex``）；否则按进程内令牌处理。"""

    return isinstance(token, str) and _DURABLE_TOKEN_PATTERN.fullmatch(token) is not None


async def resolve_native_answer_event(token: str, payload: dict[str, Any]) -> bool:
    """把答复交给等待该令牌的叶；返回值只表达「答复是否已被投递通道接受」。

    - 持久令牌：经引擎发送答复（跨进程可唤醒）。引擎明确报令牌非法 / workflow 不存在
      时返回 ``False``；发送成功时无法证明仍有等待者（workflow 已终态时消息可能无消费者），
      故 ``True`` 只代表「消息已被引擎接受」；
    - 其余：pydantic-ai 进程内解析（升级前在途令牌的兼容路径），无等待者返回 ``False``。

    答复事实（已消费 / 已核定交付）由调用方先行落库；本函数只负责唤醒通知，不构成
    授权证据（R21）。
    """

    if is_durable_event_token(token):
        return await _resolve_durable(token, payload)
    return _resolve_in_process(token, payload)


async def _resolve_durable(token: str, payload: dict[str, Any]) -> bool:
    """持久令牌 → DBOS 外部事件答复（惰性导入，避免模块导入期拉起 DBOS 运行时）。"""

    from dbos import error as dbos_error
    from pydantic_ai.durable_exec.dbos import resolve_external_event as resolve_durable_event

    try:
        await resolve_durable_event(token, payload)
    except (UserError, dbos_error.DBOSException):
        # 令牌非法 / workflow 不存在 / 引擎未运行：没有可投递的通道，按未投递收口。
        # （workflow 已终态不在此列：引擎会接受消息但可能无消费者，按已投递容忍。）
        return False
    return True


def _resolve_in_process(token: str, payload: dict[str, Any]) -> bool:
    """旧进程内令牌 → pydantic-ai 进程内唤醒（无等待者返回 ``False``）。"""

    from pydantic_ai.external_events import resolve_external_event as resolve_in_process_event

    try:
        resolve_in_process_event(token, payload)
    except UserError:
        return False
    return True
