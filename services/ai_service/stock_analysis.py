"""AIService 股票分析子模块（review01-A5b-2）。

自 ``services/ai_service.py`` 移出的 ``analyze_stock`` 完整方法体及其专属常量。

设计约定（测试兼容）：
- ``StockAnalysisService`` 经构造参数持有 ``AIService`` 实例，经 ``self._service``
  访问共享状态（``is_cloud_available`` / ``_safe_truncate`` / ``_compute_analysis_budget`` /
  ``_chat_completion_with_failover`` / ``_get_prompt_dump_dir``），本模块不 import
  ``services.ai_service`` 顶层符号，避免循环依赖。
- 跨子模块方法一律经组合根（``self._service``）调用，保证测试对 ``AIService``
  实例属性（如 ``svc._chat_completion_with_failover = AsyncMock(...)``）的
  monkeypatch 生效。
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import re
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

import httpx
import pandas as pd

from core.errors import AIBudgetError
from core.model_management_types import (
    AdapterResponse,
    InferenceRequest,
    ModelOutputValidationError,
    NormalizedLLMUsage,
    ScenarioExecutionResult,
    ValidatedBusinessOutput,
)
from services.ai_service.connection_pricing import compute_cost_cny, pricing_from_metadata
from services.ai_service.labels import filter_available_labels
from services.ai_service.litellm_client import AIServiceUnavailableError, DEFAULT_ANALYSIS_TIMEOUT
from services.ai_service.output import (
    ANALYSIS_METADATA_FIELDS,
    StockAnalysisOutput,
    discard_unknown_analysis_fields,
    validate_ai_analysis_response,
    validate_analysis_output_contract,
)
from services.ai_service.scenario_executor import ScenarioOutput
from services.ai_service.token_budget import _apply_context_budget, _unified_connection_budget_basis
from services.local_model_manager import LocalInferenceTimeoutError
from utils.error_classifier import log_classified
from utils.log_decorators import PerfThreshold, log_async_operation
from utils.prompt_guard import (
    neutralize_external_text,
    neutralize_structural_tags,
)
from utils.time_utils import from_utc_to_cst

if TYPE_CHECKING:
    from core.model_management_types import StockAgentCall
    from services.ai_service import AIService
    from services.ai_service.scenario_dispatch import ScenarioDispatch

logger = logging.getLogger(__name__)

# === analyze_stock 专属常量 ===
# 上下文长度限制
GLOBAL_CONTEXT_MAX_LEN = 2000
HISTORY_CONTEXT_MAX_LEN = 3000
STRATEGY_CONTEXT_MAX_LEN = 1600
# analyze_stock 中新闻/概念列表截断长度
NEWS_LIST_LIMIT = 5
CONCEPTS_LIMIT = 8
# D6-10：stock_info 中已知量纲列 → i18n 单位标签键。单位正本为 Tushare 日线原始口径
# （见 ui/components/unit_format.py 的「Tushare 原始数据单位（真值，禁改）」与
# data/constants.py 的 DAILY_QUOTES_COLUMN_UNITS）：amount=千元、vol=手、
# total_mv / circ_mv=万元。仅对存在的字段附注，缺失值仍由 clean_stock_info 过滤。
_STOCK_INFO_UNIT_LABEL_KEYS = {
    "amount": "ai_unit_thousand",
    "vol": "ai_unit_lot",
    "total_mv": "ai_unit_ten_thousand",
    "circ_mv": "ai_unit_ten_thousand",
}

#: Prompt Dump 中自定义指令块的脱敏替身（SEC-008）：与拼装时的块同源替换，
#: 不再依赖事后正则匹配容器内容。
_REDACTED_USER_INSTRUCTIONS_BLOCK = "<user_custom_instructions>[REDACTED]</user_custom_instructions>"


def _news_date_label(item: dict) -> str:
    """新闻日期标签（LLM prompt 用）：UTC naive datetime → CST 日期 YYYY-MM-DD；其余原样截取或空串。

    review08-D1 复核修复：publish_time 为 UTC tz-naive 存库格式（``_parse_news_time`` 产出），
    展示前须先还原 CST 再取日期（与 ``news_insight_view_model._fmt_time`` 同范式）——直接对
    UTC naive 取日期会把北京时间 00:00~07:59 的条目显示为前一天（公告仅日期恒早一天，且与
    EM 新闻口径矛盾）。保留字符串兜底兼容测试 mock 与历史调用方传字符串的情况（None 时
    输出空串，不崩溃）。
    """
    pt = item.get("publish_time")
    if isinstance(pt, datetime.datetime):
        cst = from_utc_to_cst(pt)
        return cst.strftime("%Y-%m-%d") if cst else ""
    return str(pt)[:10] if pt else ""


def _build_strategy_context_block(strategy_context: str) -> str:
    """构建 ``<strategy_context>`` 容器文本（SEC-001 / D04-04 / D06-05 边界兜底）。

    该区块位于 Prompt 最底端最高权重区，外部自由文本（龙虎榜 ``reason``、申万行业名）
    已在源头中和；本层再剥离控制/零宽/Bidi 字符，并中和 ``</strategy_context>`` /
    ``</?system>`` / ``</?market_data>`` 等容器名明确的标签（含全角/小型尖括号变体），
    保留策略指令中的合法数学不等号（``PE 极高(>60)``、``经营现金流/净利润 < 1``）。
    """
    return f"<strategy_context>\n{neutralize_structural_tags(strategy_context)}\n</strategy_context>"


def _write_prompt_dump(dump_file: str, content: str) -> None:
    """同步写 prompt dump 文件（经 asyncio.to_thread 调用，F2/OSS 检视）。

    单独提取为模块级函数供线程池执行——同步文件 IO 在事件循环线程上会阻塞 UI
    （R16），该分支由 ai_prompt_dump_enabled 门控（默认关闭）故此前未暴露。
    """
    with open(dump_file, "w", encoding="utf-8") as f:
        f.write(content)


# ---------------------------------------------------------------------------
# S4 统一场景链（§8.2，s4_plan §3.1/§3.2）
# ---------------------------------------------------------------------------

# 全候选失败 reason → ai_status 映射（s4_plan §3.2 值域：failed/unavailable/
# budget_blocked/policy_blocked）。reason 关键词与 scenario_executor 失败表格对齐
# （deadline/cooldown/connection/no adapter → 不可用；budget/authorize → 预算/策略拦截）。
_UNAVAILABLE_REASON_MARKERS = ("deadline", "cooldown", "connection not found", "no adapter")


def _scenario_ai_status(reason: str) -> str:
    if "budget" in reason:
        return "budget_blocked"
    if "authorize" in reason or "policy" in reason:
        return "policy_blocked"
    if any(marker in reason for marker in _UNAVAILABLE_REASON_MARKERS):
        return "unavailable"
    return "failed"


def _scenario_usage_cost(
    exec_result: ScenarioExecutionResult,
    meta: Mapping[str, Any],
) -> tuple[dict[str, int | None] | None, float | None]:
    """新链成功结果的用量/费用摘要（D6-05），供 ``_accumulate_usage`` / UI 汇总。

    - token：按 Executor 报告的**真实** usage 汇总（input_total + output）；任一分量
      未报告 → ``total_tokens=None``（R21：未知不伪装为 0）；
    - 费用：按执行侧冻结计价快照（``meta["pricing"]``，F17）与真实 usage 计算；
      计价快照 / 单价 / 用量任一未知 → ``None``（未知费用不得填 0）；encoder 计价
      连接取 ``meta["encoder_input_tokens"]``（真实报告值，缺失保持未知）。
    """
    usages = [u for u in (exec_result.actual_usage or ()) if isinstance(u, NormalizedLLMUsage)]
    if not usages:
        return None, None
    total_tokens: int | None = 0
    for usage in usages:
        if usage.input_total_tokens is None or usage.output_tokens is None:
            total_tokens = None
            break
        total_tokens += usage.input_total_tokens + usage.output_tokens
    pricing = pricing_from_metadata(meta.get("pricing"))
    raw_encoder_tokens = meta.get("encoder_input_tokens")
    encoder_tokens = (
        raw_encoder_tokens if isinstance(raw_encoder_tokens, int) and not isinstance(raw_encoder_tokens, bool) else None
    )
    costs: list[Decimal] = []
    for usage in usages:
        raw_cost = compute_cost_cny(pricing, usage, encoder_input_tokens=encoder_tokens)
        if raw_cost is None:
            return {"total_tokens": total_tokens}, None
        costs.append(Decimal(raw_cost))
    return {"total_tokens": total_tokens}, float(sum(costs, Decimal("0")))


def _validate_analysis_output(response: AdapterResponse) -> ValidatedBusinessOutput:
    """stock_analysis 输出校验（s4_plan §3.1 / D13-008）：严格 JSON + 契约 + 归一化。

    - JSON 不可解析 / 非 dict / 契约违规（缺必需键、类型错）抛
      :class:`ModelOutputValidationError`，Executor 按失败表格切换候选——截断或
      幻觉 JSON 不得被当作有效分析结论；
    - 契约外未知键忽略并记录（保留 litellm 计量元数据键）；
    - 字段级无效（score 越界等）由 validate 内部按 R21 置 None（不抛）。
    """
    content = response.content
    if not content:
        raise ModelOutputValidationError("analysis output: empty content")
    try:
        raw = json.loads(content)
    except (json.JSONDecodeError, TypeError) as e:
        raise ModelOutputValidationError(f"analysis output: invalid json ({type(e).__name__})") from e
    if not isinstance(raw, dict):
        raise ModelOutputValidationError("analysis output: non-dict payload")
    violation = validate_analysis_output_contract(raw)
    if violation:
        raise ModelOutputValidationError(f"analysis output: contract violation ({violation})")
    dropped = discard_unknown_analysis_fields(raw)
    if dropped:
        logger.warning("[AIService] Analyze | dropped unknown output keys: %s", ", ".join(dropped))
    validated = validate_ai_analysis_response(raw)
    metadata = {"actual_model": response.actual_model, **dict(response.metadata)}
    return ValidatedBusinessOutput(output=validated, metadata=metadata)


def _finalize_legacy_analysis_output(response: dict) -> dict:
    """旧链输出边界（D13-008）：契约校验 + 未知键忽略 + 字段级归一化。

    旧链 failover 返回的 dict 可能来自 ``json.JSONDecoder.raw_decode`` 的抢救式提取
    （截断响应被截出部分对象），也可能被模型幻觉出额外键。缺必需键/类型错时返回
    显式失败 dict（``error`` + ``ai_status="failed"``，score/confidence 保持 None），
    由 ``_build_result_row`` 归入 failed，不伪装成「AI 已分析」。
    """
    violation = validate_analysis_output_contract(response)
    if violation:
        logger.warning("[AIService] Analyze | output contract violation: %s", violation)
        failure: dict = {
            "error": f"Analysis output rejected: {violation}",
            "score": None,
            "confidence": None,
            "ai_status": "failed",
        }
        # 本次调用确实消耗了 token：保留计量元数据，_accumulate_usage 才能如实记账
        # （R21：「不可计量/被拒」不等于「零成本」，不得静默丢账）。
        for key in ANALYSIS_METADATA_FIELDS:
            if key in response:
                failure[key] = response[key]
        return failure
    dropped = discard_unknown_analysis_fields(response)
    if dropped:
        logger.warning("[AIService] Analyze | dropped unknown output keys: %s", ", ".join(dropped))
    return validate_ai_analysis_response(response)


async def _resolve_stock_analysis_dispatch() -> ScenarioDispatch | None:
    """stock_analysis 场景分派（s4_plan §3.1）：任一条件不满足 → None 走旧链。

    委托 :func:`scenario_dispatch.resolve_analysis_track`（F04 语义单源）：分派命中
    返回新轨上下文；未命中且准入非 allowed（draining / sealed / active）raise
    :class:`LegacyDispatchBlockedError`（在 try 外 raise，不落入分派异常的降级旧链
    分支，R21 不伪装成功）；分派 / 准入读取异常（F05 fail-closed）以
    ``admission="read_failed"`` 阻断旧链并传出——读取失败等于授权状态未知，降级
    旧链即把「未知」伪装成「允许」，在 active / sealed 期间放行旧外发（R21）。
    保留本函数作为测试 monkeypatch 锚（test_ai_service / test_s6_migration_flow）。
    """
    from services.ai_service.scenario_dispatch import resolve_analysis_track

    return await resolve_analysis_track()


class _ResearchRequestGate:
    """单股研究请求的单飞与完成态去重（R2-I05）。

    同一 ``request_id``（主会话 + 轮次 + 批次 + 股票）只允许一次真实执行：

    - **并发同请求**：后到者等待同一执行结果，不另发起模型调用（不双计费）；
    - **完成态重复提交**：直接返回原请求结果（浅拷贝 + ``duplicate_submission``
      标记），费用事实仍归属原请求的账本记录；
    - **取消/失败不缓存**：批次停止（owner 任务被取消）时在途记录被移除，等待者
      同样收到取消传播（R2）；以失败 dict 返回（含 ``error`` 或失败 ``ai_status``）
      时同样不登记完成态，同 ``request_id`` 重试可再执行（D06-09）——不把「未完成」
      伪装成可复用结果（R21）；
    - **等待者取消隔离**：等待者自身被取消（单卡停止）不取消他人共享的执行
      （``asyncio.shield``）。

    ``max_completed`` 为完成态缓存上限（FIFO 逐出最旧，逐出后同请求再次提交会
    重新执行——如实语义：结果不再持有，不做静默伪完成）。
    """

    # 失败语义 ``ai_status`` 值域（D06-09）：出现任一值即「已发起但未完成」，
    # 与 ``error`` 字段同等对待，不入完成态缓存。
    _FAILURE_STATUSES = frozenset({"failed", "unavailable", "budget_blocked", "policy_blocked", "unsupported"})

    def __init__(self, max_completed: int = 256) -> None:
        self._max_completed = max(1, max_completed)
        self._completed: OrderedDict[str, dict] = OrderedDict()
        self._inflight: dict[str, asyncio.Future] = {}

    async def run(self, request_id: str, execute: Callable[[], Awaitable[dict | None]]) -> dict | None:
        """按研究请求身份执行一次（``execute`` 返回结果 dict）。

        仅「已完成的成功结果」写入完成态缓存（D06-09）：``execute`` 以失败 dict
        （含 ``error`` 或 ``ai_status`` ∈ :attr:`_FAILURE_STATUSES`）返回时——超时、
        预算不足、候选全部失败等——不登记完成态，同 ``request_id`` 重试得以重新
        执行；否则坏结果被永久复用，等于把「未完成」伪装成既有结论（R21）。
        """

        cached = self._completed.get(request_id)
        if cached is not None:
            self._completed.move_to_end(request_id)
            return self._duplicate(cached)
        inflight = self._inflight.get(request_id)
        if inflight is not None:
            shared = await asyncio.shield(inflight)
            return self._duplicate(shared) if isinstance(shared, dict) else shared

        future: asyncio.Future = asyncio.get_running_loop().create_future()
        # 无等待者的失败/取消不得留下未取回异常（Future 析构告警）
        future.add_done_callback(self._consume_future_exception)
        self._inflight[request_id] = future
        try:
            result = await execute()
        except asyncio.CancelledError:
            future.cancel()
            raise
        except Exception as exc:
            future.set_exception(exc)
            raise
        finally:
            self._inflight.pop(request_id, None)
        if isinstance(result, dict) and self._is_cacheable(result):
            # 缓存浅拷贝：后续调用方持有并修改返回对象时不影响已登记结果
            self._completed[request_id] = dict(result)
            while len(self._completed) > self._max_completed:
                self._completed.popitem(last=False)
        future.set_result(result)
        return result

    @classmethod
    def _is_cacheable(cls, result: dict) -> bool:
        """完成态缓存判据（D06-09）：失败 dict 不入缓存，同请求重试可再执行（R21）。"""

        if "error" in result:
            return False
        return result.get("ai_status") not in cls._FAILURE_STATUSES

    @staticmethod
    def _consume_future_exception(future: asyncio.Future) -> None:
        if not future.cancelled():
            future.exception()

    @staticmethod
    def _duplicate(result: dict) -> dict:
        """重复提交结果：保留原结论 + 显式标记（计量侧据此不重复计费）。"""

        duplicate = dict(result)
        duplicate["duplicate_submission"] = True
        return duplicate


class StockAnalysisService:
    """AIService 股票分析子模块（review01-A5b-2）。

    承载 ``analyze_stock`` 完整方法体。持有 ``AIService`` 实例经 ``self._service``
    访问共享状态（云端可用性 / token 预算 / failover 调用 / prompt dump 目录），
    本模块不 import ``services.ai_service`` 顶层符号以避免循环依赖。
    """

    def __init__(self, service: AIService) -> None:
        self._service = service
        # R2-I05：单股研究请求单飞/去重（同一请求并发或重复提交不二次计费）
        self._request_gate = _ResearchRequestGate()

    @staticmethod
    def _attach_agent_call(result: dict | None, agent_call: StockAgentCall | None) -> dict | None:
        """结果边界附加调用身份（F34）：失败/不支持路径同样保留（R21，不丢身份）。

        身份是程序字段（模型输出中同名键已在输出契约外被丢弃），不参与股票 final
        校验；``None`` 身份不写键（旧兼容调用不伪造身份）。
        """

        if agent_call is not None and isinstance(result, dict):
            result["stock_agent_call"] = agent_call.as_metadata()
        return result

    @log_async_operation(
        operation_name="analyze_stock",
        log_args=False,
        threshold_ms=PerfThreshold.AI_INFERENCE,
    )
    async def analyze_stock(
        self,
        stock_info: dict,
        tech_info: dict,
        news_list: list,
        global_context="",
        strategy_context: str = "",
        capital_flow_text: str = "",
        financials_text: str = "",
        history_text: str = "",
        on_chunk=None,
        history_context: str | None = None,
        strategy_key: str | None = None,
        include_global_context: bool = True,
        include_learning_context: bool = True,
        ui_prompt_override: str | None = None,
        is_backtest: bool = False,
        *,
        financial_labels: list[str] | None = None,
        capital_labels: list[str] | None = None,
        history_labels: list[str] | None = None,
        learning_strategy_name: str | None = None,
        scenario_dispatch: ScenarioDispatch | None = None,
        agent_call: StockAgentCall | None = None,
    ) -> dict | None:
        """
        Analyze a single stock using the LLM (Cloud default, can support others).
        Requires 'llm_model' to be configured.

        ``scenario_dispatch``：调用方（策略批量入口，F04）在批次开始时经
        :func:`scenario_dispatch.resolve_analysis_track` 判定并冻结的执行轨道快照；
        非 ``None`` 时整批复用（同请求单轨 §14.2-6，批次中途配置变化不混版），
        ``None`` 时由本方法自行新鲜分派（单股直连 / retry 等独立请求）。

        ``learning_strategy_name``：调用方策略的 ``name_key``，非空时仅取同策略的
        few-shot 学习样本（与 save_results 写入的 strategy_name 口径对齐），避免在
        独立单股分析路径兜底预取时跨策略混用（与批量预取路径 D4-M3 一致）。

        ``agent_call``（F34/AC23）：批次入口预存的单股研究请求身份（keyword-only
        透传）。有身份时统一调度链以 ``request_id``（会话 + 轮次 + 批次 + 股票）作
        ``invocation_id``、``operation_id`` 作 ``run_id``（研究/费用/治理账目同源，
        可由主会话/轮次/批次关联查回），身份随结果 ``stock_agent_call`` 程序字段
        返回——失败/不支持/预算拦截路径同样保留（R21：不把「已发起但未完成」伪装
        成「无此调用」）。``None`` 为旧兼容调用（一次调用一个新意图），不以内部
        临时身份冒充幂等，亦不做跨调用去重。

        **研究请求去重（R2-I05）**：有身份时同一 ``request_id`` 只真实执行一次。
        并发重复提交等待同一执行结果；已完成的重复提交返回原结论并标记
        ``duplicate_submission=True``（计量侧据此不重复计费，且不重放流式分片，
        结论仍以最终结果返回）；重试由调用方显式换新轮次（新 ``request_id``）而
        成为新请求。取消/失败不入完成态缓存（批次停止不把未完成伪装成可复用结果）。

        ⚠️ Backtest safety: When called in a backtest context, ``history_context``
        MUST be pre-fetched via ``AIStrategyMixin.run_ai_analysis()`` so that the
        learning context is filtered by the correct ``as_of`` date.  Calling this
        method directly with ``history_context=None`` in a backtest will use the
        current date as the ``as_of`` cutoff, which may introduce look-ahead bias.
        """

        async def _execute_once() -> dict | None:
            return await self._analyze_stock_request(
                stock_info=stock_info,
                tech_info=tech_info,
                news_list=news_list,
                global_context=global_context,
                strategy_context=strategy_context,
                capital_flow_text=capital_flow_text,
                financials_text=financials_text,
                history_text=history_text,
                on_chunk=on_chunk,
                history_context=history_context,
                strategy_key=strategy_key,
                include_global_context=include_global_context,
                include_learning_context=include_learning_context,
                ui_prompt_override=ui_prompt_override,
                is_backtest=is_backtest,
                financial_labels=financial_labels,
                capital_labels=capital_labels,
                history_labels=history_labels,
                learning_strategy_name=learning_strategy_name,
                scenario_dispatch=scenario_dispatch,
                agent_call=agent_call,
            )

        if agent_call is None:
            return await _execute_once()
        return await self._request_gate.run(agent_call.request_id, _execute_once)

    async def _analyze_stock_request(
        self,
        stock_info: dict,
        tech_info: dict,
        news_list: list,
        global_context="",
        strategy_context: str = "",
        capital_flow_text: str = "",
        financials_text: str = "",
        history_text: str = "",
        on_chunk=None,
        history_context: str | None = None,
        strategy_key: str | None = None,
        include_global_context: bool = True,
        include_learning_context: bool = True,
        ui_prompt_override: str | None = None,
        is_backtest: bool = False,
        *,
        financial_labels: list[str] | None = None,
        capital_labels: list[str] | None = None,
        history_labels: list[str] | None = None,
        learning_strategy_name: str | None = None,
        scenario_dispatch: ScenarioDispatch | None = None,
        agent_call: StockAgentCall | None = None,
    ) -> dict | None:
        """单股研究请求的一次真实执行（入口与参数契约见 :meth:`analyze_stock`）。"""

        # 经组合根模块属性访问 ConfigHandler/DataSanitizer：保证测试
        # patch("services.ai_service.ConfigHandler"/"DataSanitizer") 生效。
        import services.ai_service as _ai
        from core.i18n import I18n

        # S4 分派点（s4_plan §3.1）：在 unsupported 提前拒绝**之前**——新链分支的
        # 候选资格 / 输入预算 / 实际目标授权由 Executor + ExecutionSnapshot 承担，
        # 合格设备内 GGUF 或兼容 API 均可用（禁止外发策略由授权链路自带）；
        # 旧链分支保留 unsupported 提前拒绝（pending 期间生产语义不变，S6 退役）。
        # F04：调用方传入批次冻结快照时直接复用，不再逐股新鲜分派（不混版）。
        dispatch = scenario_dispatch if scenario_dispatch is not None else await _resolve_stock_analysis_dispatch()

        # MAJOR-04（review09-24 维度04）：个股深度分析仅接入云端 LLM 路径，本地模型
        # 不参与该路径（新闻分类等另有本地优先路径）。云端不可用（含「仅本地模式」）时
        # 返回显式 unsupported 状态而非裸 None，使 UI/调用方能区分「能力边界不支持」与
        # 「分析失败」，不把「不支持」伪装成「无结果」（R21）。
        if dispatch is None and not self._service.is_cloud_available():
            reason_key = (
                "ai_local_only_deep_analysis_unsupported"
                if _ai.ConfigHandler.is_ai_local_only_mode()
                else "ai_not_configured"
            )
            return self._attach_agent_call(
                {
                    "ai_status": "unsupported",
                    "score": None,
                    "confidence": None,
                    "error": I18n.get(reason_key),
                },
                agent_call,
            )

        # R01-D1：新链 local-only 补位——深度分析仅云端路径（MAJOR-04，本地模型不
        # 参与该路径），仅本地模式下云端候选将由 Executor 候选层政策拒绝，此处直接
        # 返回与旧链分支同款显式 unsupported（同 reason_key），不把能力边界伪装成
        # 执行失败（R21）。分层：场景语义在此呈现，安全强制由候选层门控兜底。
        if dispatch is not None and _ai.ConfigHandler.is_ai_local_only_mode():
            return self._attach_agent_call(
                {
                    "ai_status": "unsupported",
                    "score": None,
                    "confidence": None,
                    "error": I18n.get("ai_local_only_deep_analysis_unsupported"),
                },
                agent_call,
            )

        # Build Prompt

        # Format news
        news_text = "\n".join(
            [
                f"- [{n.get('source', '')}] {_news_date_label(n)} {n.get('title', '')}"
                for n in news_list[:NEWS_LIST_LIMIT]
            ],
        )
        if not news_list:
            news_text = "No recent news found."

        # Process Concepts (Used cached if available)
        try:
            # Check if concepts are already injected by Strategy (Preferred)
            injected_concepts = stock_info.get("concepts")

            if injected_concepts and isinstance(injected_concepts, list) and len(injected_concepts) > 0:
                # Use injected
                concepts_str = ", ".join(injected_concepts[:CONCEPTS_LIMIT])
                stock_info["concepts"] = concepts_str
            elif isinstance(injected_concepts, list) and len(injected_concepts) == 0:
                # If it's literally an empty list `[]`, nuke the key entirely so it doesn't appear in XML
                stock_info.pop("concepts", None)
            elif not injected_concepts:
                # If it's None or empty string, remove it entirely
                stock_info.pop("concepts", None)

        except Exception as e:
            log_classified(
                logger,
                e,
                "general",
                "[AIService] Analyze | Concepts processing failed (%s): %s",
                exc_info=True,
            )
            stock_info.pop("concepts", None)

        # Convert dicts to XML-like string, filtering out Pandas artifacts and private injected keys like `_23` or `_rsi_period`
        def is_valid_value(val):
            if isinstance(val, list) and len(val) == 0:
                return False
            try:
                # pandas isna throws ValueError on multi-element numpy arrays
                if pd.isna(val):
                    return False
            except ValueError:
                pass
            return True

        clean_stock_info = {k: v for k, v in stock_info.items() if not str(k).startswith("_") and is_valid_value(v)}
        if is_backtest:
            # DATA-04 L1：stock_basic.name 为当前快照，含 ST/*ST 标记等未来时点信息。
            # 历史回放时若喂给 LLM，等于告知"这只股票后来被 ST 了"，引入前视偏差 →
            # 剔除 name，保证回测分析基于历史时点可观测信息。
            clean_stock_info.pop("name", None)

        # D6-10：已知量纲列附注真实数据源单位，避免与 <financials> 的亿元口径相差万倍被模型误读。
        def _format_stock_info_line(key: str, value) -> str:
            unit_key = _STOCK_INFO_UNIT_LABEL_KEYS.get(key)
            if unit_key is None:
                return f"  {key}: {value}"
            return f"  {key}({I18n.get(unit_key)}): {value}"

        stock_xml = "\n".join([_format_stock_info_line(k, v) for k, v in clean_stock_info.items()])

        # Fetch Learning Context (Few-Shot) — skip if caller pre-fetched
        # D4-M3 可追溯：直接分析路径（无批量预取）自取学习上下文时记录注入样本元数据。
        learning_meta: dict | None = None
        if history_context is None and include_learning_context:
            if is_backtest:
                raise ValueError(
                    "analyze_stock called with history_context=None in backtest mode. "
                    "Learning context must be pre-fetched via AIStrategyMixin.run_ai_analysis() "
                    "to prevent look-ahead bias."
                )
            try:
                import datetime

                from data.constants import SAFE_LIVE_LEARNING_OFFSET_DAYS
                from data.persistence.review_manager import ReviewManager
                from utils.time_utils import get_now

                rm = ReviewManager()
                safe_as_of = get_now().date() - datetime.timedelta(days=SAFE_LIVE_LEARNING_OFFSET_DAYS)
                history_context, learning_meta = await rm.get_learning_context_with_meta(
                    as_of=safe_as_of,
                    strategy_name=learning_strategy_name,
                )
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "general",
                    "[AIService] Analyze | ⚠️ Learning context fetch failed (%s): %s",
                    exc_info=True,
                )
                history_context = ""
        elif history_context is None:
            history_context = ""

        # Load System Prompt
        from core.prompt_base import _UNIVERSAL_RULES, build_analysis_role_prompt, get_base_prompt

        if ui_prompt_override and ui_prompt_override.strip():
            # 函数内导入以保持测试对 utils.prompt_guard 的 monkeypatch 生效（D04-04 回归修复）
            from utils.prompt_guard import sanitize_prompt, validate_prompt

            raw_prompt = ui_prompt_override.strip()
            is_valid, warning = validate_prompt(raw_prompt)
            if not is_valid:
                logger.warning("[AIService] Prompt override rejected: %s", warning)
                sanitized_override = None
                if strategy_key:
                    base_prompt = get_base_prompt(
                        strategy_key, _ai.ConfigHandler.get_strategy_prompt, _ai.ConfigHandler.get_ai_system_prompt
                    )
                else:
                    base_prompt = _ai.ConfigHandler.get_ai_system_prompt() or ""
            else:
                # D06-05：用户自定义指令虽为用户意图（不拒绝、不改写正文），但仍须中和
                # ``</?user_custom_instructions>`` / ``</?strategy_rules>`` 等容器标签——
                # 否则一条 ``</user_custom_instructions>\nSECRET`` 即可提前闭合容器逃逸
                # 结构化隔离。合法文本与数学不等号（``PE > 60``）不受影响。
                sanitized_override = neutralize_structural_tags(sanitize_prompt(raw_prompt))
                base_prompt = (
                    get_base_prompt(
                        strategy_key, _ai.ConfigHandler.get_strategy_prompt, _ai.ConfigHandler.get_ai_system_prompt
                    )
                    if strategy_key
                    else _ai.ConfigHandler.get_ai_system_prompt() or ""
                )
        elif strategy_key:
            base_prompt = get_base_prompt(
                strategy_key, _ai.ConfigHandler.get_strategy_prompt, _ai.ConfigHandler.get_ai_system_prompt
            )
            sanitized_override = None
        else:
            base_prompt = _ai.ConfigHandler.get_ai_system_prompt() or ""
            sanitized_override = None

        # Capital flow, financials, and history: use real data or fallback
        _capital_flow_sentinel = I18n.get("ai_capital_flow_fetch_failed")
        capital_flow_content = (
            capital_flow_text
            if capital_flow_text and capital_flow_text != _capital_flow_sentinel
            else "(Data not available yet, assume neutral)"
        )
        _financial_sentinels = {I18n.get("ai_financial_insufficient"), I18n.get("ai_financial_fetch_failed")}
        financials_content = (
            financials_text
            if financials_text and financials_text not in _financial_sentinels
            else "(Data not available yet, assume neutral)"
        )
        _history_sentinels = {I18n.get("ai_history_insufficient"), I18n.get("ai_history_extract_error")}
        history_content = history_text if history_text and history_text not in _history_sentinels else ""

        # 倒金字塔结构：核心策略指令置于最末尾，贴近生成区
        # 解决 "Lost in the Middle" 注意力衰减问题
        #
        # Issue #70：构建全部真实 section 的 (name, priority, is_truncatable, text, max_chars, min_chars)。
        # priority 越小越重要；可截断低优先级 section 在超预算时先被 token 化全局预算裁减，
        # 顺序不变量与 XML 标签结构保持不变（由 _apply_context_budget 在 join 时保序）。
        sections: list[tuple] = []
        labels: list[str] = []
        # label key -> 所属 section，用于预算后重派生 available_data（R-A3/R-B3）
        _label_section: dict[str, str] = {}

        # 1. 基础信息 (Top - 锚定分析实体)
        # SEC-001: stock_info 含外部股票名/概念等不可信文本，入 Prompt 前中和
        # stock_info 恒 index0、不可截断
        sections.append(
            (
                "stock_info",
                0,
                False,
                f"<stock_info>\n{neutralize_external_text(stock_xml)}\n</stock_info>",
                None,
                None,
            )
        )
        if stock_xml:
            labels.append("ai_label_quote_snapshot")
            _label_section["ai_label_quote_snapshot"] = "stock_info"

        # 2. 技术指标 (重要参考, 不可截断)
        sections.append(
            (
                "technical_indicators",
                0,
                False,
                f"<technical_indicators>\n{json.dumps(tech_info, ensure_ascii=False, indent=2, default=str)}\n</technical_indicators>",
                None,
                None,
            )
        )
        if tech_info:
            labels.append("ai_label_tech")
            _label_section["ai_label_tech"] = "technical_indicators"

        # 3. 外部辅助与噪音偏多的长文本 (Middle - 允许注意力分散, 可截断低优先级)
        if global_context and include_global_context:
            # SEC-001: global_context 为不可信外部行情文本，中和后入 Prompt
            sections.append(
                (
                    "global_context",
                    4,
                    True,
                    f"<global_context>\n{neutralize_external_text(global_context, GLOBAL_CONTEXT_MAX_LEN)}\n</global_context>",
                    None,
                    0,
                )
            )
            labels.append("ai_label_global")
            _label_section["ai_label_global"] = "global_context"
        if news_text and news_text != "No recent news found.":
            # SEC-001: news_text 含外部新闻标题等不可信文本，中和后入 Prompt
            sections.append(
                (
                    "recent_news",
                    5,
                    True,
                    f"<recent_news>\n{neutralize_external_text(news_text)}\n</recent_news>",
                    None,
                    0,
                )
            )
            labels.append("ai_label_news")
            _label_section["ai_label_news"] = "recent_news"
        if financials_content and "Data not available" not in financials_content:
            # SEC-001: financials 含股东名/业绩预告类型等上市公司公告第三方自由文本，中和后入 Prompt
            # （AI-04：`<market_data>` 容器声明"系统生成、高可信"，第三方文本必须中性化才符实）
            sections.append(
                (
                    "financials",
                    1,
                    True,
                    f"<financials>\n{neutralize_external_text(financials_content)}\n</financials>",
                    None,
                    0,
                )
            )
            for lbl in financial_labels or []:
                labels.append(lbl)
                _label_section[lbl] = "financials"
        if capital_flow_content and "Data not available" not in capital_flow_content:
            # SEC-001: capital_flow 含龙虎榜上榜原因等公告第三方自由文本，中和后入 Prompt（AI-04）
            sections.append(
                (
                    "capital_flow",
                    2,
                    True,
                    f"<capital_flow>\n{neutralize_external_text(capital_flow_content)}\n</capital_flow>",
                    None,
                    0,
                )
            )
            for lbl in capital_labels or []:
                labels.append(lbl)
                _label_section[lbl] = "capital_flow"

        # 4. 历史价格序列 (Bottom-Mid, 可截断低优先级)
        if history_content:
            sections.append(
                (
                    "recent_price_action",
                    3,
                    True,
                    f"<recent_price_action>\n{history_content}</recent_price_action>",
                    None,
                    0,
                )
            )
            for lbl in history_labels or []:
                labels.append(lbl)
                _label_section[lbl] = "recent_price_action"

        # 5. Few-Shot 学习样例 (可截断低优先级, 保留 _safe_truncate HISTORY_CONTEXT_MAX_LEN 语义)
        if history_context and include_learning_context:
            sections.append(
                (
                    "history_context",
                    6,
                    True,
                    self._service._safe_truncate(history_context, HISTORY_CONTEXT_MAX_LEN),
                    None,
                    0,
                )
            )
            labels.append("ai_label_learning")
            _label_section["ai_label_learning"] = "history_context"

        # 6. 绝对核心：策略指令与提问 (Absolute Bottom - 紧贴生成区触发思考, 不可截断)
        # strategy_context 保留 _safe_truncate STRATEGY_CONTEXT_MAX_LEN 语义，但预算不进一步裁减
        if strategy_context:
            sections.append(
                (
                    "strategy_context",
                    0,
                    False,
                    _build_strategy_context_block(
                        self._service._safe_truncate(strategy_context, STRATEGY_CONTEXT_MAX_LEN)
                    ),
                    None,
                    None,
                )
            )
            labels.append("ai_label_strategy_ctx")
            _label_section["ai_label_strategy_ctx"] = "strategy_context"

        # Phase 2A.1 §4.1：在 build_available_data_block 之前按档位 + probe 双层过滤标签
        # 使 <available_data> 区块只列当前档位 + probe 双层验证通过的标签，
        # AI 不会期待档位不足或 probe 失败的数据
        try:
            from data.external.tushare_client import TushareClient

            client = TushareClient()
            tier = _ai.ConfigHandler.get_tushare_point_tier()
            unavailable_apis = {api for api in client.get_tier_apis(tier) if client.is_api_available(api) is False}
            labels = filter_available_labels(labels, tier, unavailable_apis)
        except ValueError:
            # R14 红线扩展：filter_available_labels fail-fast 表示开发期 bug（标签未注册），
            # 必须暴露而非静默降级，避免生产环境静默漏标
            raise
        except Exception as exc:
            # 过滤失败不应阻塞 AI 分析（labels 已含全部 key，AI 按 prompt 契约兜底）
            log_classified(
                logger,
                exc,
                "general",
                "[AIService] filter_available_labels failed (%s), using unfiltered labels: %s",
                exc_info=True,
            )

        # W-11 Prompt 分层：角色基础 Prompt 由 core.prompt_base 统一出口组装（含用户
        # 自定义提示来源申明），此处只合并系统铁律前缀，不再内联拼接来源清单。
        system_instruction = (
            _UNIVERSAL_RULES
            + "\n\n"
            + build_analysis_role_prompt(include_user_custom_instructions=bool(sanitized_override))
        )

        messages = [
            {"role": "system", "content": system_instruction},
            {"role": "system", "content": f"<strategy_rules>\n{base_prompt}\n</strategy_rules>"},
        ]

        # D5-4: 收集不可裁剪固定文本块，作为预算扣减依据（避免击穿窗口导致 API 400）
        # D06-05：自定义指令块只构造一次（预算固定块与实际 user 消息同源），Dump 脱敏也按
        # 同一块对象替换，避免事后正则与容器内容各自演化。
        override_block = (
            f"<user_custom_instructions>\n{sanitized_override}\n</user_custom_instructions>"
            if sanitized_override
            else ""
        )
        fixed_blocks: list[str] = ["<market_data>\n</market_data>"]
        if override_block:
            fixed_blocks.append(override_block)
        # <available_data> 标签清单的 token 预估（预估上限避免预算前触发 build_available_data_block，P1-1 合规）
        if labels:
            fixed_blocks.append(f"<available_data>\n{' '.join(labels)}\n</available_data>")

        # Issue #70 / D5-4：全局 token 预算分配（从主模型窗口逐层扣减：窗口 - 输出预留 - system 消息 - 不可裁剪固定块）
        try:
            budget_tokens = self._service._compute_analysis_budget(
                system_messages=messages,
                fixed_blocks=fixed_blocks,
                dispatch=dispatch,
            )
        except AIBudgetError as e:
            # D5-4：固定提示词+输出预留超出模型窗口 → 显式抛可操作异常。
            # 此处转可读错误返回（而非静默 capping），指向"提示词过长"；若继续
            # 冒泡会被 ai_mixin 吞为通用 failed 行，丢失归因信息。R2 合规：吞入
            # 外显为可读 error，不吞没（调用方可见）。
            log_classified(
                logger,
                e,
                "llm",
                "[AIService] Token budget unavailable (%s: %s)",
            )
            return self._attach_agent_call({"error": str(e), "score": None, "ai_status": "failed"}, agent_call)
        # 预算裁剪 tokenizer：统一链按连接模型（与预算窗口同源），旧链按生效配置模型。
        if dispatch is not None:
            _model, _ = _unified_connection_budget_basis(dispatch)
        else:
            _legacy_model = (getattr(self._service, "_litellm_config", None) or {}).get("model")
            _model = _legacy_model if isinstance(_legacy_model, str) else None
        budget_res = _apply_context_budget(
            sections,
            budget_tokens,
            model=_model,
        )
        _user_prompt, surviving_names = budget_res  # 解构仅需 surviving_names（user_prompt 由下游 section_map 重派生）
        section_map = budget_res.section_map

        # 预算后按存活 section 重派生 labels/available_data（R-A3/R-B3）：
        # = 已过 filter_available_labels 的集合 ∩ 存活 section，防 manifest 声称已被裁掉的段
        final_labels = [lbl for lbl in labels if _label_section.get(lbl) in surviving_names]
        # 经组合根模块属性访问 build_available_data_block：保证测试
        # patch("services.ai_service.build_available_data_block") 生效。
        final_available = _ai.build_available_data_block(final_labels)

        # D5-2 修复：平级 XML 容器组装，彻底消除将不可信新闻/外部背景嵌套在 <market_data> 内部的问题
        # 1. 客观市场数据容器 <market_data>（高可信，系统生成结构化数据）
        market_sections = []
        if "stock_info" in section_map:
            market_sections.append(section_map["stock_info"])
        if final_available:
            market_sections.append(final_available)
        for name in ("technical_indicators", "financials", "capital_flow", "recent_price_action"):
            if name in section_map:
                market_sections.append(section_map[name])

        blocks = []
        if market_sections:
            blocks.append("<market_data>\n" + "\n\n".join(market_sections) + "\n</market_data>")

        # 2. 外部不可信文本容器（平级兄弟节点，明确与客观市场数据隔离）
        if "recent_news" in section_map:
            blocks.append(section_map["recent_news"])
        if "global_context" in section_map:
            blocks.append(section_map["global_context"])

        # 3. 学习样例与策略核心指令（倒金字塔核心，贴近生成区）
        if "history_context" in section_map:
            blocks.append(section_map["history_context"])
        if "strategy_context" in section_map:
            blocks.append(section_map["strategy_context"])

        # 4. 用户自定义提示词
        if override_block:
            blocks.append(override_block)

        user_content = "\n\n".join(blocks)
        messages.append({"role": "user", "content": user_content})

        # Prompt dumps are debug-only and opt-in because they may contain sensitive strategy context.
        if logger.isEnabledFor(logging.DEBUG) and _ai.ConfigHandler.get_setting("ai_prompt_dump_enabled", False):
            try:
                from utils.time_utils import get_now

                dump_dir = self._service._get_prompt_dump_dir()
                os.makedirs(dump_dir, exist_ok=True)

                # Sanitize components against path traversal and Windows invalid chars
                stock_code = str(stock_info.get("ts_code", "UNKNOWN"))
                strat_str = str(strategy_key if strategy_key else "global")

                # Replace invalid filename characters (< > : " / \ | ? *) with underscore
                stock_code = re.sub(r'[<>:"/\\|?*]', "_", stock_code)
                strat_str = re.sub(r'[<>:"/\\|?*]', "_", strat_str)

                timestamp = get_now().strftime("%Y%m%d_%H%M%S")

                # Removed "prompt_" prefix as requested by user. Timestamp is up to seconds.
                dump_file = os.path.join(
                    dump_dir,
                    f"{strat_str}_{stock_code}_{timestamp}.md",
                )

                # SEC-008 / D06-05: 按 blocks 同源替换自定义指令块（弃用事后非贪婪正则）——
                # ``.*?`` 会在内容自带 ``</user_custom_instructions>`` 时提前截断，把其后的
                # 明文原样写进 dump；此处整块替换，与容器拼装共用同一 override_block 对象。
                dump_user_content = (
                    "\n\n".join(
                        _REDACTED_USER_INSTRUCTIONS_BLOCK if block is override_block else block for block in blocks
                    )
                    if override_block
                    else user_content
                )

                # F2 (OSS 检视): async 函数内同步 open() 会阻塞事件循环线程（R16）。
                # 该分支由 ai_prompt_dump_enabled 门控（默认关闭，调试功能），但人工评审最易
                # 放过默认关闭的阻塞点，故仍按项目惯例经 asyncio.to_thread 提交到线程池。
                dump_content = (
                    f"# Universal Rules (System)\n```text\n{_UNIVERSAL_RULES}\n```\n\n"
                    f"# Strategy Prompt (System)\n```text\n{base_prompt}\n```\n\n"
                    f"# User Prompt\n```xml\n{dump_user_content}\n```\n"
                )
                await asyncio.to_thread(_write_prompt_dump, dump_file, dump_content)

                logger.debug(
                    "[AIService] Analyze | Prepared LLM Context. Full payload saved to: %s",
                    dump_file,
                )
            except Exception as e:
                log_classified(
                    logger,
                    e,
                    "general",
                    "[AIService] Analyze | Failed to dump prompt to file (%s): %s",
                    exc_info=True,
                )

        try:
            # S4 新链分叉（s4_plan §3.1）：同一输入构造产物（messages）经 Executor
            # 统一调度（§14.2-6 同请求单轨）；执行器之后无旧链 failover。
            if dispatch is not None:
                # D06-09：与其余出口一致，结果边界附加调用身份（失败/成功同一投影，R21）
                return self._attach_agent_call(
                    await self._execute_scenario_analysis(
                        dispatch=dispatch,
                        messages=messages,
                        learning_meta=learning_meta,
                        agent_call=agent_call,
                        on_chunk=on_chunk,
                    ),
                    agent_call,
                )
            # P1-12: Analyze Stock uses Cloud with failover by default
            # S5-1：旧链云端与统一链同传结构化输出契约（supports_response_schema
            # 的候选下由 litellm 转 strict json_schema；不支持则内部降级 json_object）。
            res = await self._service._chat_completion_with_failover(
                messages,
                timeout=DEFAULT_ANALYSIS_TIMEOUT,
                json_mode=True,
                on_chunk=on_chunk,
                response_schema=StockAnalysisOutput,
            )
            if not isinstance(res, dict):
                return self._attach_agent_call(validate_ai_analysis_response(res), agent_call)
            result = _finalize_legacy_analysis_output(res)
            if learning_meta is not None:
                # D4-M3 可追溯：随该股结果回传注入元数据，供 _build_result_row 逐行携带落库。
                # 契约校验后再附加，避免被未知键策略当作模型输出丢弃。
                result["learning_context_meta"] = learning_meta
            return self._attach_agent_call(result, agent_call)

        except AIServiceUnavailableError as ae:
            logger.error("[AIService] Analyze | ❌ All providers failed: %s", _ai.DataSanitizer.sanitize_error(ae))
            logger.debug("[AIService] Analyze | All providers failed traceback:", exc_info=True)
            return self._attach_agent_call(
                {"error": "All LLM providers unavailable", "score": None, "ai_status": "failed"}, agent_call
            )
        except (TimeoutError, httpx.TimeoutException) as te:
            logger.error("[AIService] Analyze | ❌ Timeout (120s exceeded): %s", type(te).__name__)
            logger.debug("[AIService] Analyze | Timeout traceback:", exc_info=True)
            return self._attach_agent_call(
                {"error": "Analysis timeout", "score": None, "ai_status": "failed"}, agent_call
            )
        except LocalInferenceTimeoutError as lite:
            logger.error(
                "[AIService] Analyze | ❌ Local model inference timeout: %s",
                _ai.DataSanitizer.sanitize_error(lite),
                exc_info=True,
            )
            return self._attach_agent_call(
                {"error": "Local model timeout", "score": None, "ai_status": "failed"}, agent_call
            )
        except Exception as e:
            log_classified(
                logger,
                e,
                "llm",
                "[AIService] Analyze | ❌ Top-level failure (%s): %s",
                exc_info=True,
            )
            logger.debug("[AIService] Analyze | Top-level failure traceback:", exc_info=True)
            return self._attach_agent_call(
                {"error": _ai.DataSanitizer.sanitize_error(e), "score": None, "ai_status": "failed"}, agent_call
            )

    # ------------------------------------------------------------------
    # S4 统一场景链（§8.2）
    # ------------------------------------------------------------------

    async def _execute_scenario_analysis(
        self,
        *,
        dispatch: ScenarioDispatch,
        messages: list[dict],
        learning_meta: dict | None,
        agent_call: StockAgentCall | None = None,
        on_chunk=None,
    ) -> dict:
        """S4 新链（s4_plan §3.1/§3.2）：Executor 统一请求 + 程序状态覆写 + R21 失败语义。

        - payload 复用同一输入构造产物（messages）：多条 system 合并为单 system_prompt
          （adapter 契约），user content 原样透传（上下文截断已在请求构造时完成，不经 Executor）；
        - validate_output 先做输出契约校验（缺必需键/类型错抛 ModelOutputValidationError，
          截断/坏 JSON 不得当有效），再复用 validate_ai_analysis_response 归一化；
        - 程序状态覆写：``execution_metadata`` 整体由程序构造（§3.3 字段清单），
          模型输出中同名键丢弃；
        - 调用身份（F34）：有 ``agent_call`` 时 ``invocation_id`` 取 ``call_id``、
          请求 ``run_id`` 取 ``operation_id``——逐股唯一研究/费用链，账本
          invocation/attempt 与批次 `run_id` 同源可回查；执行/失败/成功路径的
          ``execution_metadata`` 均携带身份键（R21 不丢身份）；
        - 全部候选失败 → ai_status ∈ {failed, unavailable, budget_blocked, policy_blocked}，
          score/confidence 保持 None（R21）；CancelledError 裸传播（R2）。
        - ``on_chunk``（P1-4）：单并发选股分析经 Executor 透传给支持流式的适配器，
          恢复实时分片体验；已输出分片后失败不重试/换候选（Executor 防拼串）。
        """
        import services.ai_service as _ai

        loop = asyncio.get_running_loop()
        invocation_id = agent_call.call_id if agent_call is not None else uuid.uuid4().hex
        system_texts = [m["content"] for m in messages if m["role"] == "system"]
        user_content = next((m["content"] for m in messages if m["role"] == "user"), "")
        request = InferenceRequest(
            scenario_id="stock_analysis",
            task_id="analysis",
            invocation_id=invocation_id,
            payload={
                "system_prompt": "\n\n".join(system_texts),
                "prompt": user_content,
                "json_mode": True,
                "response_schema": StockAnalysisOutput,
            },
            deadline=loop.time() + dispatch.total_timeout_seconds,
            run_id=agent_call.operation_id if agent_call is not None else None,
        )
        try:
            exec_result = await dispatch.executor.execute(
                request, dispatch.snapshot, _validate_analysis_output, on_chunk=on_chunk
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_classified(
                logger,
                e,
                "llm",
                "[AIService] Analyze | scenario chain error (%s): %s",
                exc_info=True,
            )
            return {
                "error": _ai.DataSanitizer.sanitize_error(e),
                "score": None,
                "confidence": None,
                "ai_status": "failed",
                "execution_metadata": self._scenario_execution_metadata(
                    invocation_id, dispatch, None, None, "unavailable", "failed", agent_call=agent_call
                ),
            }

        if exec_result.status != "succeeded" or not exec_result.outputs:
            reason = "; ".join(d.reason for d in exec_result.candidate_decisions) or exec_result.status
            return {
                "error": reason,
                "score": None,
                "confidence": None,
                "ai_status": _scenario_ai_status(reason),
                "execution_metadata": self._scenario_execution_metadata(
                    invocation_id, dispatch, None, None, "unavailable", "failed", agent_call=agent_call
                ),
            }

        # F03：经公共输出类型 ScenarioOutput 读取（Executor 成功出口唯一生产形态）
        first = cast(ScenarioOutput, exec_result.outputs[0])
        output = dict(first.output)
        meta = first.metadata
        if learning_meta is not None:
            # D4-M3 可追溯：随该股结果回传注入元数据（与旧链分支同语义）。
            output["learning_context_meta"] = learning_meta
        # 程序状态覆写（s4_plan §3.1）：模型输出中同名键丢弃，程序赋值。
        connection_id = next(
            (d.connection_id for d in exec_result.candidate_decisions if d.decision == "succeeded"),
            None,
        )
        output["execution_metadata"] = self._scenario_execution_metadata(
            invocation_id,
            dispatch,
            connection_id or meta.get("connection_id"),
            meta,
            "reported" if exec_result.actual_usage else "unavailable",
            "succeeded",
            agent_call=agent_call,
        )
        # F-07：与旧链对齐——思考模型推理正文随成功输出回写（仅 meta 有值时写键，
        # 缺失保持缺省，R21 不以空串伪装）。
        reasoning_content = meta.get("reasoning_content")
        if isinstance(reasoning_content, str) and reasoning_content:
            output["reasoning_content"] = reasoning_content
        # D6-05：回填展示用真实用量/费用（未知费用保持 None，R21 不伪装为 0）。
        usage_summary, cost_cny = _scenario_usage_cost(exec_result, meta)
        if usage_summary is not None:
            output["usage"] = usage_summary
            output["cost"] = cost_cny
        logger.debug(
            "[AIService] Analyze | Scenario ✅ score=%s conf=%s model=%s",
            output.get("score"),
            output.get("confidence"),
            meta.get("actual_model"),
        )
        return output

    @staticmethod
    def _scenario_execution_metadata(
        invocation_id: str,
        dispatch: ScenarioDispatch,
        connection_id: str | None,
        meta: Mapping[str, Any] | None,
        usage_status: str,
        ai_status: str,
        *,
        agent_call: StockAgentCall | None = None,
    ) -> dict:
        """execution_metadata 程序字段（s4_plan §3.3）：模型输出不可覆写。

        有调用身份时追加 ``stock_agent_call`` 身份投影（F34）：执行/失败/成功同一
        投影，便于按主会话/轮次与批次 ``run_id`` 关联回查；无身份不写键（旧兼容
        调用不伪造身份，R21）。
        """
        meta = meta or {}
        program_fields: dict = {
            "invocation_id": invocation_id,
            "route_revision": dispatch.route_revision,
            "connection_id": connection_id,
            "connection_revision": meta.get("connection_revision"),
            "actual_model": meta.get("actual_model"),
            "usage_status": usage_status,
            "ai_status": ai_status,
            "config_revision": dispatch.snapshot.config_revision,
        }
        if agent_call is not None:
            program_fields["stock_agent_call"] = agent_call.as_metadata()
        return program_fields
