"""原生答复事件解析端口（ADR-0022 3-2）：持久令牌与旧进程内令牌分流。

叶运行已提升到 DBOS workflow 代码（ADR-0022 3-1），工具审批 / 叶内追问的
``resume_token`` 由持久执行引擎发放，形态为 ``<workflow_id>:<32 位十六进制事件键>``。
答复侧必须按该令牌调用引擎的 ``resolve_external_event``（DBOS 消息），否则等待方
永远收不到答复——进程内 ``resolve_external_event`` 只认本进程的随机令牌。

升级前已在途的旧令牌（进程内随机 ID）仍走 pydantic-ai 的进程内解析，直到旧执行
清空；两类令牌按形态分流，不猜测来源。返回值只表达「答复是否已被投递通道接受」：
进程内令牌无等待者、引擎明确报令牌非法或 workflow 不存在时返回 ``False``；持久令牌
发送成功后引擎无法证明仍有等待者（workflow 已终态时消息可能无消费者），故 ``True``
只代表「消息已被引擎接受」，不谎报「确有等待被唤醒」。引擎瞬态失败（通道状态未知）
默认按「未投递」收口（尽力通知路径），答复交付路径经 ``raise_on_transient`` 要求
原样上抛，避免把「未唤醒」记成「已交付」（R21）。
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


async def resolve_native_answer_event(token: str, payload: dict[str, Any], *, raise_on_transient: bool = False) -> bool:
    """把答复交给等待该令牌的叶；返回值只表达「答复是否已被投递通道接受」。

    - 持久令牌：经引擎发送答复（跨进程可唤醒）。引擎明确报令牌非法 / workflow 不存在
      时返回 ``False``；发送成功时无法证明仍有等待者（workflow 已终态时消息可能无消费者），
      故 ``True`` 只代表「消息已被引擎接受」；
    - 其余：pydantic-ai 进程内解析（升级前在途令牌的兼容路径），无等待者返回 ``False``。

    ``raise_on_transient`` 决定引擎瞬态失败（系统库不可用 / DBOS 未就绪等，通道状态未知）
    的收口：``False``（默认，许可唤醒等「尽力通知」路径）折算为 ``False``；``True``
    （答复交付，见 ``AgentService._deliver_native_answer``）原样上抛，调用方据此保持
    「未投递」允许重试——把瞬态折成 ``False`` 会让「未唤醒」被误记成「已交付」（R21）。

    答复事实（已消费 / 已核定交付）由调用方先行落库；本函数只负责唤醒通知，不构成
    授权证据（R21）。
    """

    if is_durable_event_token(token):
        return await _resolve_durable(token, payload, raise_on_transient=raise_on_transient)
    return _resolve_in_process(token, payload)


async def _resolve_durable(token: str, payload: dict[str, Any], *, raise_on_transient: bool) -> bool:
    """持久令牌 → DBOS 外部事件答复（惰性导入，避免模块导入期拉起 DBOS 运行时）。

    只把「没有可投递通道」的确定性失败收口为 ``False``（令牌非法 / 载荷不可序列化 /
    workflow 不存在：等待方已永久消失）；引擎瞬态失败按 ``raise_on_transient`` 决定
    折算为 ``False`` 还是原样上抛。
    """

    from dbos import error as dbos_error
    from pydantic_ai.durable_exec.dbos import resolve_external_event as resolve_durable_event

    try:
        await resolve_durable_event(token, payload)
    except UserError:
        # 令牌非法 / 载荷不可序列化：没有可投递的通道，按未投递收口。
        return False
    except dbos_error.DBOSNonExistentWorkflowError:
        # 引擎明确报 workflow 不存在：等待方已永久消失，按未投递收口（不重试）。
        # （workflow 已终态不在此列：引擎会接受消息但可能无消费者，按已投递容忍。）
        return False
    except dbos_error.DBOSException:
        # 引擎/系统库瞬态失败：通道状态未知，不得当作「无通道」收口。
        if raise_on_transient:
            raise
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
