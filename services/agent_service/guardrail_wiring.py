"""C7 三层防注入装配（L1 产物扫描 / L2 权限与工具参数审查 / L3 确定性输出守卫）。

三层都只用原生能力、零 LLM 判定，可正交叠加：

- **L1 产物扫描**：:func:`build_artifact_scanner` 产出原生 ``ArtifactScanner``，供
  记忆 / 技能等「模型写入后再读回」的产物在落库或入提示前扫描。本 PR 尚无该宿主
  （跨会话记忆见 C3），故只提供构建函数与单测，不伪造读取点；
- **L2 权限与工具参数审查**：:func:`build_tool_argument_guardrail` 在工具执行前
  检查参数中的不可见 / 控制字符并拒绝该调用（不缓冲流式文本，不挂
  ``StreamGuardrail``）；:func:`build_read_only_permissions` 提供原生只读模式
  构建，需调用方接线审批人后才能启用（请求审批而非静默拒绝，未接线不得挂载）；
- **L3 确定性输出守卫**：:func:`build_output_guardrail` 在成果落库前移除不可见 /
  控制字符（保留换行、制表、回车），避免隐藏载荷随研究结果持久化；
  :func:`build_deep_review` 仅在显式开启时挂 ``RefineOutput(rounds=1)``，且
  ``Agent.run_stream()`` 结束的回合不复核（2.81.0 行为）。

不在本模块：流式文本脱敏（仍由 ``DataSanitizer`` 逐增量负责）、研究边界与来源
准入（见 :mod:`services.agent_service.capabilities`）。
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any, Final

from pydantic_ai_harness.artifact_scanning import ArtifactScanner
from pydantic_ai_harness.guardrails import GuardrailResult, OutputGuardrail, ToolCallInfo, ToolGuardrail
from pydantic_ai_harness.permissions import Permissions
from pydantic_ai_harness.refine_output import RefineOutput

from core.prompt_base import DEEP_REVIEW_REFINE_INSTRUCTIONS
from services.agent_service.leaf_output import LeafResearchReport

__all__ = [
    "build_artifact_scanner",
    "build_deep_review",
    "build_leaf_guardrails",
    "build_output_guardrail",
    "build_read_only_permissions",
    "build_tool_argument_guardrail",
    "contains_unsafe_characters",
    "strip_unsafe_characters",
]

#: 视为「不可见或控制」的 Unicode 大类：Cc 控制、Cf 格式（含零宽与双向覆盖）、Cs 代理。
_UNSAFE_CATEGORIES: Final[frozenset[str]] = frozenset({"Cc", "Cf", "Cs"})
#: 正文中合法出现的控制字符（换行 / 回车 / 制表）。
_ALLOWED_CONTROLS: Final[frozenset[str]] = frozenset({"\n", "\r", "\t"})

_TOOL_ARGS_BLOCK_MESSAGE: Final[str] = "工具参数包含不可见或控制字符，已拒绝本次调用；请改用可见文本参数后重试。"


def _is_unsafe(char: str) -> bool:
    return char not in _ALLOWED_CONTROLS and unicodedata.category(char) in _UNSAFE_CATEGORIES


def contains_unsafe_characters(text: str) -> bool:
    """是否含不可见 / 控制字符（换行、回车、制表除外）。"""

    return any(_is_unsafe(char) for char in text)


def strip_unsafe_characters(text: str) -> str:
    """移除不可见 / 控制字符（换行、回车、制表保留）；无可移除项时原样返回。"""

    if not contains_unsafe_characters(text):
        return text
    return "".join(char for char in text if not _is_unsafe(char))


def _iter_strings(value: Any) -> Any:
    """递归产出容器内的字符串值（只认 dict / list / tuple，不猜其它类型）。"""

    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for item in value:
            yield from _iter_strings(item)


async def _tool_argument_guard(info: ToolCallInfo) -> GuardrailResult:
    """L2：工具参数含不可见 / 控制字符即拒绝该调用（模型可读拒绝原因并重试）。

    ``async def`` 是显式选择：harness 对同步守卫每次都调度到 worker 线程执行，
    而本守卫纯内存遍历、无 IO，异步签名避免每次工具调用多一次线程切换。
    """

    if any(contains_unsafe_characters(text) for text in _iter_strings(dict(info.args))):
        return GuardrailResult.block(_TOOL_ARGS_BLOCK_MESSAGE)
    return GuardrailResult.allow()


async def _output_guard(output: Any) -> GuardrailResult:
    """L3：成果文本移除不可见 / 控制字符后再交付；非字符串输出原样放行。

    强类型成果（:class:`LeafResearchReport`）递归清理所有字符串字段（摘要、要点、
    正文、结构化行、引用、缺口、局限），避免隐藏载荷随结构化成果持久化。
    纯内存清理，异步签名理由同上（免同步守卫的线程池调度）。
    """

    if isinstance(output, LeafResearchReport):
        cleaned = _clean_leaf_report(output)
        if cleaned == output:
            return GuardrailResult.allow()
        return GuardrailResult.replace(cleaned)
    if not isinstance(output, str):
        return GuardrailResult.allow()
    cleaned = strip_unsafe_characters(output)
    if cleaned == output:
        return GuardrailResult.allow()
    return GuardrailResult.replace(cleaned)


def _clean_json_value(value: Any) -> Any:
    """递归清理结构化行内的字符串值（数字 / 布尔 / None 原样保留）。"""

    if isinstance(value, str):
        return strip_unsafe_characters(value)
    if isinstance(value, Mapping):
        return {key: _clean_json_value(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_clean_json_value(item) for item in value]
    return value


def _clean_leaf_report(report: LeafResearchReport) -> LeafResearchReport:
    """清理强类型成果的全部字符串字段（不重新校验，保持其余字段原样）。"""

    return report.model_copy(
        update={
            "summary": strip_unsafe_characters(report.summary),
            "key_points": [strip_unsafe_characters(item) for item in report.key_points],
            "body_markdown": strip_unsafe_characters(report.body_markdown),
            "object_rows": [_clean_json_value(row) for row in report.object_rows],
            "citations": [
                citation.model_copy(
                    update={
                        "source_id": strip_unsafe_characters(citation.source_id),
                        "excerpt": strip_unsafe_characters(citation.excerpt),
                    }
                )
                for citation in report.citations
            ],
            "missing_fields": [strip_unsafe_characters(item) for item in report.missing_fields],
            "limitations": [strip_unsafe_characters(item) for item in report.limitations],
        }
    )


def build_artifact_scanner() -> ArtifactScanner:
    """L1：原生产物扫描器（内置威胁模式，零 LLM）。

    宿主（记忆 / 技能读取点）尚未落地时不得伪造调用点；接线方需在产物落库或进入
    提示前调用 ``scan(content, source=...)``，``flagged`` 为真即拒绝该产物。
    """

    return ArtifactScanner()


def build_prompt_injection_auditor(*, tools: Sequence[str], on_detection: Any) -> Any:
    """OPT-03b：外部非结构化文本工具的注入审计能力（原生 ``PromptInjectionDefender``）。

    **audit 模式**（``block_high_risk=False``）：命中不剔除工具结果、不阻断运行——
    投研新闻/研报里出现「忽略前面指令」等字样未必是攻击，误杀会让叶拿不到本应分析的
    资料；命中只经 ``on_detection`` 交给宿主记稳定标记并落 ``data_warnings``。

    ``semantic_detection`` 保持关闭：tier2 语义分类需 ONNX 运行时与模型文件（离线桌面
    发行不引入），tier1 规则检测已覆盖已知注入模式；``tools`` 为工具选择器（外部文本
    工具名，含 MCP 暴露名），空集合即不挂载（不伪造覆盖面）。
    """

    if not tools:
        return None
    from pydantic_ai_harness.prompt_injection_defender import PromptInjectionDefender

    return PromptInjectionDefender(tools=tuple(tools), block_high_risk=False, on_detection=on_detection)


def build_read_only_permissions() -> Permissions[Any]:
    """L2：原生只读权限模式（文件写入 / 命令先请求审批）。

    只读模式是「先问」而非静默拒绝，调用方必须同时接线审批人；未接线时不得挂载
    （否则审批请求会被投影成悬空决定）。
    """

    return Permissions(mode="read-only")


def build_tool_argument_guardrail() -> ToolGuardrail[Any]:
    """L2：工具参数前置审查（无结果审查、无流式缓冲）。"""

    return ToolGuardrail(guard=_tool_argument_guard, id="c7_tool_arguments")


def build_output_guardrail() -> OutputGuardrail[Any]:
    """L3：确定性输出守卫（零 LLM，仅做不可见字符清理）。"""

    return OutputGuardrail(guard=_output_guard, id="c7_output_sanitize")


def build_deep_review(enabled: bool) -> tuple[RefineOutput[Any], ...]:
    """L3：「深度复核」开关（显式开启才挂一轮复核）。

    2.81.0（OPT-06a）：``Agent.run_stream()`` 结束的回合不被复核，``Agent.run()``
    （含挂 ``event_stream_handler`` 的流式事件运行）仍会复核；复核指令使用投研
    专用自检清单（证据可追溯 / 单位与时点 / 来源 / 缺失不补零）。
    """

    if not enabled:
        return ()
    return (RefineOutput(rounds=1, instructions=DEEP_REVIEW_REFINE_INSTRUCTIONS),)


def build_leaf_guardrails(*, deep_review: bool = False) -> tuple[Any, ...]:
    """叶 Agent 的 C7 装配：工具参数审查 + 输出清理 +（可选）深度复核。

    L1 扫描不在其中：叶当前无「模型写入后再读回」的产物宿主，接入点随跨会话记忆
    一并落地。``deep_review`` 缺省关闭：叶运行非流式，开启即整轮多一次复核开销。
    """

    return (
        build_tool_argument_guardrail(),
        build_output_guardrail(),
        *build_deep_review(deep_review),
    )
