"""AIService Token 预算子模块（review01-A5b-1）。

自 ``services/ai_service.py`` 移出的 token 估算 / 模型上下文窗口解析 / 全局预算裁剪，
优先经 ``litellm.token_counter(model=...)`` 按当前模型挑选对应 tokenizer 精确计数（oss-A3/C2），
分词失败状态按规范化模型隔离并在冷却后自动重试（D6-13；R7 测试隔离经 ``_reset_token_estimator``）。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from core.errors import AIBudgetError
from core.i18n import Message
from utils.litellm_readiness import litellm_unavailable_in_event_loop

if TYPE_CHECKING:
    from services.ai_service import AIService
    from services.ai_service.scenario_dispatch import ScenarioDispatch

logger = logging.getLogger(__name__)

# === Issue #70: 模型上下文感知的 Token 化全局预算 ===
# 未知/自定义模型（或统一连接未声明 context_window）时的保守回退窗口。
# D13-006：不再假定 128k——未知窗口按保守值并显式告警，避免预算大于实际连接
# 窗口导致请求超限/被供应商截断。
DEFAULT_CONTEXT_WINDOW = 32_000
# 预算预留 token：覆盖 system_instruction + <strategy_rules> + 预期输出，并留安全余量。
# 注意：不覆盖预算外的 <user_custom_instructions>（该块不受预算截断）。
# 取值 8000：对常见 32k~128k 上下文模型，可为 user 内容保留足够余量。
CONTEXT_RESERVE_TOKENS = 8000
# 输出预留 token：为模型生成分析报告 JSON 结论预留基础空间（D5-4）。
OUTPUT_RESERVE_TOKENS = 4000
# 回退估算分母：litellm.token_counter 不可用/离线时分段估算（CJK 1:1，非 CJK 4:1，Issue D5-8）。
CHAR_FALLBACK_NON_CJK_DIV = 4

# CJK 字符集区间定义（含基本汉字、扩展区、CJK标点与全角字符）
_CJK_RANGES = (
    (0x4E00, 0x9FFF),  # CJK Unified Ideographs
    (0x3400, 0x4DBF),  # CJK Extension A
    (0x20000, 0x2A6DF),  # CJK Extension B
    (0xF900, 0xFAFF),  # CJK Compatibility Ideographs
    (0x3000, 0x303F),  # CJK Symbols and Punctuation (全角标点)
    (0xFF00, 0xFFEF),  # Halfwidth and Fullwidth Forms (全角ASCII与标点)
)


def _estimate_tokens_fallback(text: str) -> int:
    """token 计数不可用时的分段保守估算（Issue D5-8，oss-A3 保留作离线兜底）。

    cl100k_base 实测（启发式分母来源，用于不可用时的保守估算）：
    - CJK 字符（含汉字与全角标点）：约 1 字符/token（高估约 1.08 倍，保守安全）。
    - 非 CJK（拉丁英文、数字、ASCII 符号）：约 4 字符/token。
    历史实现采用单一分母(=1)对纯英文高估 5.56 倍，导致 token 预算被过度裁剪。
    """
    if not text:
        return 0
    cjk_count = 0
    for ch in text:
        cp = ord(ch)
        if any(lo <= cp <= hi for lo, hi in _CJK_RANGES):
            cjk_count += 1
    non_cjk_count = len(text) - cjk_count
    non_cjk_tokens = (non_cjk_count + 3) // CHAR_FALLBACK_NON_CJK_DIV if non_cjk_count > 0 else 0
    return cjk_count + non_cjk_tokens


# 分词失败状态按规范化模型隔离：单一模型抛错不再连坐其它模型（D6-13）。
# 冷却窗口内的瞬时异常记录保留以避免反复重试；窗口过后自动重试，异常可恢复。
_TOKEN_COUNTER_RETRY_COOLDOWN_SECONDS = 60.0
_token_counter_failures: dict[str, float] = {}
_token_counter_lock = threading.Lock()

# 消息结构计数（``count_messages_tokens``）的失败状态独立命名空间（R2-08）：
# 畸形 ``tools`` schema 等消息级失败不得把同模型的纯文本计数一并打入冷却，
# 反之亦然。两族键共用一个字典以便 ``_reset_token_estimator`` 整体清理。
_MESSAGES_FAILURE_KEY_PREFIX = "messages:"


def _normalize_model_key(model: str | None) -> str:
    """规范化模型引用作为失败状态键（去空白、统一大小写）。"""
    return (model or "").strip().lower()


def _reset_token_estimator() -> None:
    """清除按模型隔离的 token 计数失败状态（含文本与消息两族键；测试隔离用，R7 合规）。"""
    with _token_counter_lock:
        _token_counter_failures.clear()


def _in_event_loop_thread_without_litellm() -> bool:
    """是否处于运行中的事件循环线程且 ``litellm.token_counter`` 尚未就绪（P0-6）。

    就绪判据统一由 ``utils.litellm_readiness`` 提供（含 ``__spec__._initializing``
    半初始化防护，R2-08）；返回 True 时由调用方走字符估算 / 不可计数降级，真正加载
    交给异步云出口的线程池路径。非事件循环线程（如 ThreadPoolManager 工作线程）不
    拦截，允许正常按需导入。
    """
    return litellm_unavailable_in_event_loop("token_counter")


def _litellm_token_count(text: str, model: str | None) -> int | None:
    """经 ``litellm.token_counter`` 精确计数；失败返回 ``None`` 并记录该模型的失败时刻。

    失败状态仅对规范化后的 ``model`` 生效（同一模型的其它调用连坐，但其它模型不受影响）；
    冷却窗口过后重试，成功即清除失败记录，允许瞬时异常恢复（D6-13）。

    P0-3：``model`` 先经 ``resolve_catalog_model_id`` 归一为 litellm 官方目录键，
    避免 ``qwen/``、``openai/glm-*`` 等运行前缀导致 tokenizer 解析失败。
    """
    from utils.llm_providers import resolve_catalog_model_id

    if _in_event_loop_thread_without_litellm():
        return None
    resolved_model = resolve_catalog_model_id(model) if model else ""
    key = _normalize_model_key(resolved_model)
    now = time.monotonic()
    with _token_counter_lock:
        failed_at = _token_counter_failures.get(key)
        if failed_at is not None and now - failed_at < _TOKEN_COUNTER_RETRY_COOLDOWN_SECONDS:
            return None
    try:
        import litellm  # type: ignore[import-untyped]  # litellm 无类型存根，惰性加载

        count = int(litellm.token_counter(model=resolved_model, text=text))
    except Exception:
        with _token_counter_lock:
            _token_counter_failures[key] = time.monotonic()
        return None
    with _token_counter_lock:
        _token_counter_failures.pop(key, None)
    return count


def _encoding_candidate_names(model: str) -> tuple[str, ...]:
    """tiktoken 显式编码映射的候选模型名（含去掉 provider 前缀后的叶模型名）。"""
    names = [model]
    if "/" in model:
        names.append(model.rsplit("/", 1)[1])
    return tuple(dict.fromkeys(name for name in names if name))


#: 一次性告警标志：litellm 分词器内部符号缺失时只提示一次（不逐调用刷日志）。
_hf_tokenizer_symbol_warning_emitted = False


def _tiktoken_has_explicit_encoding(model: str) -> bool:
    """tiktoken 是否对该模型名存在显式编码映射（OpenAI 全系优先判定）。"""
    try:
        import tiktoken  # type: ignore[import-untyped]  # tiktoken 无类型存根，惰性加载
    except Exception:
        return False
    for name in _encoding_candidate_names(model):
        try:
            tiktoken.encoding_name_for_model(name)
        except Exception:
            continue
        return True
    return False


def _litellm_has_hf_tokenizer(model: str) -> bool:
    """litellm 是否为该模型解析到专属 HuggingFace tokenizer（兼容已改名内部符号）。"""
    global _hf_tokenizer_symbol_warning_emitted
    try:
        from litellm import utils as litellm_utils  # type: ignore[import-untyped]  # litellm 无类型存根，惰性加载
    except Exception:
        if not _hf_tokenizer_symbol_warning_emitted:
            _hf_tokenizer_symbol_warning_emitted = True
            logger.warning("[AIService] litellm.utils 不可用，HF tokenizer 校验按未核处理")
        return False
    select = getattr(litellm_utils, "select_tokenizer", None) or getattr(litellm_utils, "_select_tokenizer", None)
    if not callable(select):
        if not _hf_tokenizer_symbol_warning_emitted:
            _hf_tokenizer_symbol_warning_emitted = True
            logger.warning(
                "[AIService] litellm.utils 缺少 select_tokenizer/_select_tokenizer，HF tokenizer 校验按未核处理"
            )
        return False
    kind = getattr(litellm_utils, "huggingface_tokenizer_kind", None)
    try:
        if callable(kind) and kind(model) is None:
            return False
        selected = select(model)
    except Exception:
        return False
    return isinstance(selected, Mapping) and selected.get("type") == "huggingface_tokenizer"


def _model_has_verified_encoder(model: str) -> bool:
    """判断 ``model`` 是否真正映射到专属 tokenizer/编码器（D6-13 / R21；P0-2）。

    仅当 litellm 能为该模型解析到模型专属 HuggingFace tokenizer（离线词表实际加载
    成功，未回退默认分词器），或 tiktoken 对该模型名存在显式编码映射时返回 ``True``。
    ``litellm.model_cost`` 中仅有定价条目 **不构成** 编码器就绪证据；默认 cl100k 兜底
    同样不算——未知编码器一律返回 ``False``。

    判定顺序（旧实现把 litellm 内部符号 import 置于 tiktoken 之前，符号改名后
    ``ImportError`` 被静默吞掉，导致 tiktoken 分支成为不可达死代码、全仓模型恒 ``False``）：

    1. ``tiktoken.encoding_name_for_model`` 显式映射（不依赖 litellm 内部符号）；
    2. litellm 专属 HuggingFace tokenizer（兼容 ``select_tokenizer`` /
       ``_select_tokenizer``；符号缺失只告警一次，禁止静默吞错）。

    P0-3：查询前先归一为 litellm 官方目录键（qwen→dashscope、zhipu→zai、google→gemini）。
    """
    from utils.llm_providers import resolve_catalog_model_id

    model = resolve_catalog_model_id(model).strip()
    if not model:
        return False
    if _tiktoken_has_explicit_encoding(model):
        return True
    return _litellm_has_hf_tokenizer(model)


def _estimate_tokens_ex(text, model: str | None = None) -> tuple[int, bool]:
    """返回 ``(token 数, 是否由 litellm 精确计数)`` 二元组（D6-13）。"""
    if text is None:
        return 0, True
    if isinstance(text, list):
        total = 0
        verified = True
        has_text = False
        for part in text:
            if not isinstance(part, dict):
                continue
            part_text = part.get("text")
            count, part_verified = _estimate_tokens_ex(part_text, model)
            total += count
            verified = verified and part_verified
            has_text = has_text or isinstance(part_text, str)
        return total, verified if has_text else True
    if not isinstance(text, str):
        return 0, True
    if not text:
        return 0, True
    count = _litellm_token_count(text, model)
    if count is not None:
        return count, True
    return _estimate_tokens_fallback(text), False


def _estimate_tokens(text, model: str | None = None) -> int:
    """估算文本 token 数（Issue #70, D5-8, oss-A3/C2）。

    - None/空文本 → 0
    - 非 str（多模态 list content parts）递归求和其中 str 的 text 部分
    - 优先经 ``litellm.token_counter(model=...)`` 按当前模型挑选对应 tokenizer（A3，替代
      cl100k_base 硬编码使 C2 消解）；不可用（litellm 未加载/离线/抛异常等）回退
      ``_estimate_tokens_fallback``（CJK 启发式）
    """
    return _estimate_tokens_ex(text, model)[0]


def count_tokens_with_basis(text: object, model: str | None = None) -> tuple[int, bool]:
    """按 ``model`` 的 tokenizer 计数，并如实回报是否已核（R21 / D6-13）。

    返回 ``(count, verified)``。``verified`` 仅在同时满足以下条件时为 ``True``：
    ① ``model`` 为非空模型引用；② 本次计数确实由 ``litellm.token_counter`` 完成
    （未回退到字符启发式）；③ ``model`` 确有专属编码器映射证据（``_model_has_verified_encoder``）。
    未知编码器（仅靠默认分词器兜底）一律 ``False``——调用方不得把未核值当作按该模型
    核定的精确值。
    """
    if not isinstance(model, str) or not model.strip():
        return _estimate_tokens(text, None), False
    count, counted_by_litellm = _estimate_tokens_ex(text, model)
    if not counted_by_litellm:
        return count, False
    return count, _model_has_verified_encoder(model)


def count_messages_tokens(
    messages: Sequence[Mapping[str, object]] | None,
    model: str | None,
    tools: Sequence[Mapping[str, object]] | None = None,
) -> int | None:
    """按 ``model`` 的 tokenizer 精确统计 OpenAI chat ``messages``（含 ``tools`` 定义）的 token 数。

    供多轮 Agent 精确上下文预算与 compaction 触发对齐使用（P2-2）。``messages`` 须为
    OpenAI chat 格式（``[{"role": ..., "content": ...}, ...]``），``tools`` 为 OpenAI
    function-calling 工具定义序列（可选）。

    与文本计数函数分离：消息结构（role / tool_calls / tools schema）无法用字符启发式
    可靠估算，因此**不可计数时返回 ``None``**（缺失模型引用、空消息、litellm 未加载/
    离线/抛异常），调用方须按「预算未知」处理，禁止当作 0（R21）。

    复用既有守卫：事件循环线程内且 litellm 尚未就绪时直接返回 ``None``（P0-6，
    不冻结 UI）。失败状态独立于纯文本计数：按 ``messages:`` 前缀 + ``resolve_catalog_model_id``
    归一后的模型键冷却，畸形 ``tools`` schema 等消息级失败不会把同模型的文本计数一并
    打入冷却，反之亦然（R2-08）；冷却窗口过后自动重试，成功即清除自身记录。
    耗时计数应由 UI 侧经 ``ThreadPoolManager`` 提交，避免阻塞事件循环（R16）。
    """
    from utils.llm_providers import resolve_catalog_model_id

    if not messages:
        return None
    if not isinstance(model, str) or not model.strip():
        return None
    if _in_event_loop_thread_without_litellm():
        return None
    resolved_model = resolve_catalog_model_id(model)
    key = f"{_MESSAGES_FAILURE_KEY_PREFIX}{_normalize_model_key(resolved_model)}"
    now = time.monotonic()
    with _token_counter_lock:
        failed_at = _token_counter_failures.get(key)
        if failed_at is not None and now - failed_at < _TOKEN_COUNTER_RETRY_COOLDOWN_SECONDS:
            return None
    try:
        import litellm  # type: ignore[import-untyped]  # litellm 无类型存根，惰性加载

        if tools:
            # 工具定义由调用方按 OpenAI chat 线上格式（Mapping）提供，litellm 运行期不校验 TypedDict。
            count = int(
                litellm.token_counter(
                    model=resolved_model,
                    messages=messages,
                    tools=tools,  # type: ignore[reportArgumentType]  # Mapping 形态即 OpenAI tool schema
                )
            )
        else:
            count = int(litellm.token_counter(model=resolved_model, messages=messages))
    except Exception:
        with _token_counter_lock:
            _token_counter_failures[key] = time.monotonic()
        return None
    with _token_counter_lock:
        _token_counter_failures.pop(key, None)
    return count


def _get_model_context_window(llm_config: dict, model_override: str | None = None) -> int:
    """取生效模型的 context 窗口（Issue #70）。

    解析优先级：
    1. llm_config["custom_model_contexts"][provider][model]（per-model 覆盖，P2-2）
    2. LLM_PROVIDERS 内置模型信息（get_model_info）
    3. 回退 DEFAULT_CONTEXT_WINDOW（未知 / context<=0 / 自定义未声明）

    处理 provider/model 前缀与 failover 生效模型（model_override 形如 "provider/model"）。
    """
    from utils.llm_providers import get_model_info

    provider = llm_config.get("provider", "")
    model = model_override or llm_config.get("model", "")
    if "/" in model:
        provider, model = model.split("/", 1)

    # 1) per-model context 覆盖（P2-2）：自定义/未知模型可显式声明，运行时以此为准。
    # 防御容错：provider 值若非 dict（如 list/str 等非法配置），忽略该覆盖不抛错。
    override_map = llm_config.get("custom_model_contexts") or {}
    provider_ctx = override_map.get(provider) or {}
    override_ctx = provider_ctx.get(model) if isinstance(provider_ctx, dict) else None
    if isinstance(override_ctx, int) and override_ctx > 0:
        return override_ctx

    # 2) 内置模型信息
    context = get_model_info(provider, model).get("context", 0)
    if isinstance(context, int) and context > 0:
        return context

    # 3) 保守回退（D13-006：显式标记，不静默假定大窗口）
    logger.warning(
        "[AIService] Model context window unknown (provider=%r, model=%r); using conservative fallback %d tokens",
        provider,
        model,
        DEFAULT_CONTEXT_WINDOW,
    )
    return DEFAULT_CONTEXT_WINDOW


def _unified_connection_budget_basis(dispatch: ScenarioDispatch) -> tuple[str | None, int | None]:
    """统一链预算基准：场景路由首个候选连接的 (tokenizer 模型引用, context_window)。

    以用户序首候选（primary）为基准，与旧链 P2-3「长上下文主模型不被短 fallback
    拖小」一致；连接未声明 ``context_window`` 或快照结构不可解析时返回 ``None``，
    由调用方按未知窗口保守回退并显式告警（D13-006：预算与统一连接窗口同源，
    不再与 ``ConfigHandler`` failover / ``_litellm_config`` 分叉）。

    模型引用用于按实际模型选择 tokenizer（``provider/model`` 形态，provider 为空
    时仅 model）。
    """
    snapshot = getattr(dispatch, "snapshot", None)
    routes = getattr(snapshot, "routes", None)
    connections = getattr(snapshot, "connections", None)
    if not routes or not connections:
        return None, None
    for route in routes:
        candidates = route.get("candidates") if isinstance(route, Mapping) else None
        if not candidates or not isinstance(candidates[0], Mapping):
            continue
        connection_id = candidates[0].get("connection_id")
        connection = next(
            (c for c in connections if isinstance(c, Mapping) and str(c.get("connection_id")) == str(connection_id)),
            None,
        )
        if connection is None:
            return None, None
        raw_model = connection.get("model")
        provider = connection.get("provider")
        model_ref = str(raw_model) if isinstance(raw_model, str) and raw_model else None
        if model_ref is not None and isinstance(provider, str) and provider:
            model_ref = f"{provider}/{model_ref}"
        window = connection.get("context_window")
        if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
            window = None
        return model_ref, window
    return None, None


class BudgetResult(tuple):
    """Token 预算裁剪结果元组（兼容 (user_prompt, surviving_names) 双元素解包）。

    扩展提供 section_map 映射（{section_name: section_text}），
    供调用方实现平级 XML 容器组装（D5-2）。
    """

    section_map: dict[str, str]

    def __new__(cls, user_prompt: str, surviving_names: list[str], section_map: dict[str, str]):
        obj = super().__new__(cls, (user_prompt, surviving_names))
        obj.section_map = section_map
        return obj


def _apply_context_budget(sections: list[tuple], budget_tokens: int, model: str | None = None) -> BudgetResult:
    """全局 Token 预算分配（Issue #70）。

    sections: (name, priority, is_truncatable, text, max_chars, min_chars)
        - priority: 越小越重要；截断时优先裁 priority 数字大的可截断 section。
        - is_truncatable: 是否允许被预算迭代削减。
        - max_chars: 初始字符上限（None=不预截断）。
        - min_chars: 迭代削减下限（0=可整体丢弃）。
    返回 BudgetResult (join 后的有序文本, 存活 section 名列表, 存活映射)。不重写 XML 标签。
    有限终止：无可减少 section（全部达 min / 不可截断）时停并 logger.warning 接受超限。
    """
    cur: list[list] = []
    for name, priority, truncatable, text, max_chars, min_chars in sections:
        if not text:
            continue
        if max_chars is not None and len(text) > max_chars:
            text = text[:max_chars]
        cur.append([name, priority, truncatable, text, min_chars])

    def _total(secs: list[list]) -> int:
        return sum(_estimate_tokens(s[3], model) for s in secs)

    if _total(cur) <= budget_tokens:
        return BudgetResult(
            "\n\n".join(s[3] for s in cur),
            [s[0] for s in cur],
            {s[0]: s[3] for s in cur},
        )

    # 迭代削减：优先裁优先级最低（priority 数字最大）的可截断 section；
    # 在同一优先级内再裁 token 最大的，避免大体积高优先级段被先掏空。
    while True:
        reducible = [s for s in cur if s[2] and len(s[3]) > s[4]]
        if not reducible:
            logger.warning(
                "[AIService] Budget still exceeded: no reducible section below min (accepting overage, ~%d tokens)",
                _total(cur),
            )
            break
        target = max(reducible, key=lambda s: (s[1], _estimate_tokens(s[3], model)))
        new_len = max(target[4], round(len(target[3]) * 0.5))
        target[3] = target[3][:new_len]
        if _total(cur) <= budget_tokens:
            break

    surviving = [s for s in cur if s[3]]
    return BudgetResult(
        "\n\n".join(s[3] for s in surviving),
        [s[0] for s in surviving],
        {s[0]: s[3] for s in surviving},
    )


class TokenBudgetService:
    """AIService Token 预算子模块（review01-A5b-2）。

    承载 user 内容 token 预算计算（Issue #70）。持有 ``AIService`` 实例经
    ``self._service`` 访问共享配置（``_litellm_config``），本模块不 import
    ``services.ai_service`` 顶层符号以避免循环依赖。
    """

    def __init__(self, service: AIService) -> None:
        self._service = service

    def _compute_analysis_budget(
        self,
        system_messages: list[dict] | None = None,
        fixed_blocks: str | list[str] | None = None,
        reserved_output_tokens: int = OUTPUT_RESERVE_TOKENS,
        dispatch: ScenarioDispatch | None = None,
    ) -> int:
        """计算 user 内容 token 预算（Issue #70 / D5-4 / D13-006）。

        从模型窗口逐层扣减：窗口 − 输出预留 − system 消息 − 不可裁剪固定块。
        未显式传入 system_messages/fixed_blocks 时向后兼容回退至保守常数预留。

        ``dispatch`` 非 None（统一调度链）时，窗口与 tokenizer 模型取冻结快照中
        场景路由首候选连接（用户序 primary，P2-3 一致）；连接窗口未知时按
        ``DEFAULT_CONTEXT_WINDOW`` 保守回退并显式告警，不回退旧链配置——预算与
        实际连接窗口必须同源。``dispatch`` 为 None（旧链 / 迁移期）时沿用
        ConfigHandler failover primary 与 ``_litellm_config`` 解析。
        """
        if dispatch is not None:
            model, primary_context = _unified_connection_budget_basis(dispatch)
            if primary_context is None:
                primary_context = DEFAULT_CONTEXT_WINDOW
                logger.warning(
                    "[AIService] Unified connection context window unknown (model=%r); "
                    "using conservative fallback %d tokens",
                    model,
                    DEFAULT_CONTEXT_WINDOW,
                )
        else:
            # 经组合根模块属性访问 ConfigHandler/DataSanitizer：保证测试
            # patch("services.ai_service.ConfigHandler"/"DataSanitizer") 生效。
            import services.ai_service as _ai

            try:
                failover_config = _ai.ConfigHandler.get_failover_config()
            except Exception as exc:
                # 配置读取异常不应阻塞分析：回退保守预算（不截断）。R9 脱敏惯例对齐。
                logger.warning(
                    "[AIService] Failover config read failed, falling back to active/default context budget: %s",
                    _ai.DataSanitizer.sanitize_error(exc),
                )
                failover_config = {"primary": "", "fallbacks": []}
            primary = failover_config.get("primary", "")
            primary_override = primary.strip() if isinstance(primary, str) and primary.strip() else None
            # _litellm_config 可能未初始化（如测试以 AIService.__new__ 构造）：
            # 预算计算不应因此阻塞分析，缺失时按默认窗口处理。
            llm_config = getattr(self._service, "_litellm_config", None) or {}
            # 未配置 failover 时（primary 为空），以当前生效模型（llm_config）为准，而非硬编码默认窗口（D5-3）
            primary_context = _get_model_context_window(llm_config, model_override=primary_override)
            # oss-A3：按生效模型（failover primary 优先，否则当前配置模型）选 tokenizer 精确计数。
            model = primary_override or (llm_config.get("model") if isinstance(llm_config.get("model"), str) else "")

        if system_messages is None and fixed_blocks is None:
            # 向后兼容：未提供固定块时，按原保守常数预留扣除
            return max(1, primary_context - CONTEXT_RESERVE_TOKENS)

        # D5-4：精准扣除 system 消息与不可裁剪固定块
        system_tokens = sum(
            _estimate_tokens(m.get("content", ""), model) for m in (system_messages or []) if isinstance(m, dict)
        )
        if isinstance(fixed_blocks, list):
            fixed_tokens = sum(_estimate_tokens(b, model) for b in fixed_blocks if b)
        elif isinstance(fixed_blocks, str):
            fixed_tokens = _estimate_tokens(fixed_blocks, model)
        else:
            fixed_tokens = 0

        deduct_tokens = system_tokens + fixed_tokens + max(0, reserved_output_tokens)
        budget = primary_context - deduct_tokens
        if budget < 1:
            # D5-4：固定提示词 + 输出预留超出模型上下文窗口时，显式抛可操作异常
            # （而非静默 capping 到 1）。用户自定义长提示词突破余量的情形下，静默
            # 降级会让 API 400 却无法归因；显式抛出携带"占用 token / 模型窗口"，
            # 向用户呈现"自定义提示词过长"的可操作信息。
            raise AIBudgetError(
                Message(
                    "ai_prompt_too_long",
                    {
                        "tokens": deduct_tokens,
                        "window": primary_context,
                    },
                ),
                detail=(
                    f"Fixed prompt + output reserve ({deduct_tokens} tokens) exceeds model "
                    f"context window ({primary_context} tokens)"
                ),
            )
        return budget
