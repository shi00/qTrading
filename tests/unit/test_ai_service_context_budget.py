# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportArgumentType=false, reportCallIssue=false
# 本文件含 mock/monkey-patch 的测试替身模式；pyright 无法验证替身与生产类型兼容性，
# 统一在此文件局部禁用相关告警，测试行为由用例本身验证。
#
# Issue #70: 模型上下文感知的 Token 化全局预算。
# 覆盖 _estimate_tokens / _get_model_context_window / _apply_context_budget /
# _compute_analysis_budget 及 analyze_stock 集成点。

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

import services.ai_service as ai_mod
import services.ai_service.token_budget as token_budget
from core.i18n import Message
from services.ai_service import (
    AIService,
    CONTEXT_RESERVE_TOKENS,
    DEFAULT_CONTEXT_WINDOW,
    _apply_context_budget,
    _estimate_tokens,
    _estimate_tokens_fallback,
    _get_model_context_window,
    _reset_token_estimator,
)
from services.ai_service.token_budget import count_messages_tokens, count_tokens_with_basis

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _legacy_admission_allowed(monkeypatch):
    """旧链测试前提显式化（F05 fail-closed）：分派/准入读取必须成功且为 allowed
    （pending 未开启迁移）才走旧链——读取异常现在阻断旧链，不再 fail-open。
    自行 mock 分派环境的场景链测试会覆盖此设置，互不冲突。"""
    from services.ai_service import scenario_dispatch

    config_service = MagicMock()
    config_service.get_snapshot = AsyncMock(
        return_value=MagicMock(migration_state="pending", migration_transition=None, scenario_routes=())
    )
    monkeypatch.setattr(scenario_dispatch, "_new_config_service", lambda: config_service)


@pytest.fixture(autouse=True)
def _reset_estimator():
    """每个用例重置 token 计数失败标志，避免跨用例污染（R7 测试隔离）。"""
    _reset_token_estimator()
    yield
    _reset_token_estimator()


# ---------------------------------------------------------------------------
# _estimate_tokens
# ---------------------------------------------------------------------------
class TestEstimateTokens:
    def test_none_returns_zero(self):
        assert _estimate_tokens(None) == 0

    def test_empty_string_returns_zero(self):
        assert _estimate_tokens("") == 0

    def test_non_string_returns_zero(self):
        assert _estimate_tokens(123) == 0
        assert _estimate_tokens({"a": 1}) == 0

    def test_list_content_parts_summed(self):
        # 多模态 list content parts：只累加 str 的 text 部分
        parts = [
            {"type": "text", "text": "hello"},
            {"type": "image_url", "image_url": {"url": "x"}},
            {"type": "text", "text": "world"},
        ]
        total = _estimate_tokens(parts)
        assert total == _estimate_tokens("hello") + _estimate_tokens("world")

    def test_estimate_returns_positive_and_idempotent(self):
        text = "hello world"
        assert _estimate_tokens(text) > 0
        assert _estimate_tokens(text) == _estimate_tokens(text)

    def test_model_path_uses_litellm_token_counter(self):
        """oss-A3：正常模型优先走 litellm.token_counter，且透传 model/text。"""
        with patch("litellm.token_counter", return_value=42) as mock_tc:
            _reset_token_estimator()
            assert _estimate_tokens("你好世界", model="deepseek-chat") == 42
        # 目录归一（F-02）：裸名借品牌前缀补全为 litellm 官方 key 后再透传
        mock_tc.assert_called_once_with(model="deepseek/deepseek-chat", text="你好世界")

    def test_fallback_on_token_counter_error_not_underestimate_cjk(self):
        """token_counter 抛异常时回退启发式，CJK 字符不得被低估（每字至少 1 token）。"""
        with patch("litellm.token_counter", side_effect=RuntimeError("tokenizer unavailable")):
            _reset_token_estimator()
            cjk = "平安银行股份有限公司"  # 9 个 CJK 字符
            assert _estimate_tokens(cjk, model="deepseek-chat") >= len(cjk)

    def test_fallback_caches_error_per_model_within_cooldown(self):
        """单个模型失败后在冷却窗口内不再重复调用 token_counter，走回退估算。"""
        with patch("litellm.token_counter", side_effect=RuntimeError("offline")):
            _reset_token_estimator()
            _estimate_tokens("abc", model="m")
            assert "m" in token_budget._token_counter_failures
            # 第二次：即使 token_counter 恢复，冷却窗口内仍走回退（不再调用）
            with patch("litellm.token_counter") as mock_tc:
                assert _estimate_tokens("abc", model="m") == 1  # heuristic: (3+3)//4=1
                mock_tc.assert_not_called()

    def test_failure_isolated_per_model(self):
        """一个模型分词失败不得连坐其它模型（D6-13）。"""
        _reset_token_estimator()

        def _flaky(*, model, text):
            raise RuntimeError("broken model")

        with patch("litellm.token_counter", side_effect=_flaky):
            assert _estimate_tokens("abc", model="broken") == 1
        assert "broken" in token_budget._token_counter_failures
        with patch("litellm.token_counter", return_value=9) as mock_tc:
            assert _estimate_tokens("abc", model="healthy") == 9
        mock_tc.assert_called_once_with(model="healthy", text="abc")

    def test_failure_recovers_after_cooldown(self, monkeypatch):
        """冷却窗口过后自动重试，瞬时异常可恢复（D6-13）。"""
        monkeypatch.setattr(token_budget, "_TOKEN_COUNTER_RETRY_COOLDOWN_SECONDS", 0.0)
        with patch("litellm.token_counter", side_effect=RuntimeError("offline")):
            _reset_token_estimator()
            _estimate_tokens("abc", model="m")
            assert "m" in token_budget._token_counter_failures
        with patch("litellm.token_counter", return_value=5) as mock_tc:
            assert _estimate_tokens("abc", model="m") == 5
        mock_tc.assert_called_once_with(model="m", text="abc")
        assert "m" not in token_budget._token_counter_failures

    def test_reset_clears_failure_state(self):
        with patch("litellm.token_counter", side_effect=RuntimeError("offline")):
            _reset_token_estimator()
            _estimate_tokens("abc", model="m")
            assert "m" in token_budget._token_counter_failures
        _reset_token_estimator()
        assert token_budget._token_counter_failures == {}


class TestTokenEstimatorFallbackCJK:
    """Issue D5-8: token 计数回退时的分段估算（CJK 1:1，非 CJK 4:1）。"""

    def test_pure_cjk_fallback(self):
        """纯中文文本回退估算按 1 字符 = 1 token 计量。"""
        cjk = "平安银行股份有限公司"
        assert _estimate_tokens_fallback(cjk) == 10

    def test_cjk_with_chinese_punctuation(self):
        """中文字符与全角标点符号全部被识别为 CJK（1:1）。"""
        text = "平安银行，好！【优质标的】"
        # 汉字 8 个，中文标点 5 个（，！【】），共 13 个字符
        assert _estimate_tokens_fallback(text) == 13

    def test_pure_english_fallback_eliminates_overestimation(self):
        """纯英文文本按 4 字符 ≈ 1 token 估算，消除 5.56 倍高估。"""
        english = "This is an in-depth stock analysis financial summary for evaluation purposes only. " * 16
        # 83 字符/段 × 16 = 1328 字符；按 4 字符 ≈ 1 token 向上取整 = (1328 + 3) // 4 = 332
        assert _estimate_tokens_fallback(english) == 332
        # 边界护栏：估算 token 远小于字符数（不再按 1:1 高估 5 倍）
        assert len(english) // 3 > 332

    def test_mixed_cjk_and_ascii(self):
        """混合文本：CJK 字符与 ASCII 字符分段精确累计。"""
        # 2 个 CJK ('平安') + 12 个 ASCII (' (000001.SZ)')
        text = "平安 (000001.SZ)"
        # CJK = 2, non-CJK = 12 -> (12 + 3) // 4 = 3 -> total = 5
        assert _estimate_tokens_fallback(text) == 5

    def test_empty_and_short_strings(self):
        """空字符串为 0，单字符非 CJK 为 1，单字符 CJK 为 1。"""
        assert _estimate_tokens_fallback("") == 0
        assert _estimate_tokens_fallback(None) == 0  # type: ignore[arg-type]
        assert _estimate_tokens_fallback("a") == 1
        assert _estimate_tokens_fallback("中") == 1


# ---------------------------------------------------------------------------
# count_tokens_with_basis（N36：区分「按模型 tokenizer 已核」与「保守估算」）
# ---------------------------------------------------------------------------
class TestCountTokensWithBasis:
    def test_model_tokenizer_success_is_verified(self):
        # 用 tiktoken 显式映射的模型（gpt-4o）验证「已核」语义：不依赖 HF 词表下载，
        # CI 无网络时也可复现（deepseek 等模型需 HF tokenizer，离线会被判未核）。
        with patch("litellm.token_counter", return_value=42) as mock_tc:
            count, verified = count_tokens_with_basis("你好世界", "openai/gpt-4o")

        assert count == 42
        assert verified is True
        mock_tc.assert_called_once_with(model="openai/gpt-4o", text="你好世界")

    def test_missing_model_is_estimate(self):
        count, verified = count_tokens_with_basis("你好世界", None)

        assert count > 0
        assert verified is False

    def test_tokenizer_failure_is_estimate(self):
        with patch("litellm.token_counter", side_effect=RuntimeError("tokenizer unavailable")):
            count, verified = count_tokens_with_basis("你好世界", "deepseek/deepseek-chat")

        assert count == _estimate_tokens_fallback("你好世界")
        assert verified is False

    def test_known_openai_encoding_is_verified(self):
        """OpenAI 模型有 tiktoken 显式编码映射时，计数成功即视为已核。"""
        with patch("litellm.token_counter", return_value=11):
            count, verified = count_tokens_with_basis("hello", "openai/gpt-4o")

        assert count == 11
        assert verified is True

    def test_catalog_key_applied_for_token_counter(self):
        """P0-3：分词查询键同样归一到 litellm 目录键（openai/qwen-max → dashscope/qwen-max）。"""
        with (
            patch("litellm.token_counter", return_value=9) as mock_tc,
            patch("services.ai_service.token_budget._model_has_verified_encoder", return_value=True),
        ):
            count, verified = count_tokens_with_basis("hi", "openai/qwen-max")

        assert count == 9
        assert verified is True
        mock_tc.assert_called_once_with(model="dashscope/qwen-max", text="hi")

    @pytest.mark.asyncio
    async def test_event_loop_thread_without_litellm_uses_fallback(self, monkeypatch):
        """P0-6：事件循环线程内且 litellm 未加载时不冻结 UI，走字符估算降级且不触发 import。"""
        import sys

        monkeypatch.delitem(sys.modules, "litellm", raising=False)
        tokens = _estimate_tokens("hello world", "openai/gpt-4o")

        assert tokens > 0
        assert "litellm" not in sys.modules

    @pytest.mark.asyncio
    async def test_partially_initialized_litellm_uses_fallback(self, monkeypatch):
        """P0-6：导入中的半初始化模块不得被判为可用（不写入失败冷却）。"""
        import sys
        import types

        from services.ai_service.token_budget import _reset_token_estimator, _token_counter_failures

        _reset_token_estimator()
        monkeypatch.setitem(sys.modules, "litellm", types.SimpleNamespace())
        tokens = _estimate_tokens("hello world", "openai/gpt-4o")

        assert tokens > 0
        assert _token_counter_failures == {}

    def test_unknown_encoder_is_not_verified(self):
        """未知编码器（仅默认分词器兜底）即便计数成功也不得标为已核（R21 / D6-13）。"""
        for model in ("ollama/qwen3:8b", "custom/mystery-xyz"):
            with patch("litellm.token_counter", return_value=7):
                count, verified = count_tokens_with_basis("你好世界", model)

            assert count == 7
            assert verified is False

    def test_real_library_openai_encoding_is_verified(self):
        """P0-2 回归：真实 tiktoken 显式映射使 OpenAI 模型判定为已核（不再恒 False）。"""
        from services.ai_service.token_budget import _model_has_verified_encoder

        assert _model_has_verified_encoder("openai/gpt-4o") is True

    def test_hf_tokenizer_symbol_alias_is_recognized(self, monkeypatch):
        """兼容 litellm 已改名的内部符号 ``_select_tokenizer``（旧名缺失不静默降级）。"""
        import litellm.utils as lt_utils

        from services.ai_service import token_budget

        monkeypatch.delattr(lt_utils, "select_tokenizer", raising=False)
        monkeypatch.setattr(lt_utils, "huggingface_tokenizer_kind", lambda model: {"kind": "hf"})
        monkeypatch.setattr(lt_utils, "_select_tokenizer", lambda model: {"type": "huggingface_tokenizer"})
        assert token_budget._model_has_verified_encoder("mystery-model-xyz") is True

    def test_failure_isolated_per_model_in_verified_basis(self):
        """一个模型分词失败不影响其它模型的 verified 判定（D6-13）。"""
        _reset_token_estimator()

        def _flaky(*, model, text):
            if model == "deepseek/deepseek-chat":
                raise RuntimeError("broken model")
            return 13

        with patch("litellm.token_counter", side_effect=_flaky):
            bad_count, bad_verified = count_tokens_with_basis("你好", "deepseek/deepseek-chat")
            good_count, good_verified = count_tokens_with_basis("hello", "openai/gpt-4o")

        assert bad_count == _estimate_tokens_fallback("你好")
        assert bad_verified is False
        assert good_count == 13
        assert good_verified is True


# ---------------------------------------------------------------------------
# count_messages_tokens（P2-2：多轮 Agent 精确上下文预算）
# ---------------------------------------------------------------------------
class TestCountMessagesTokens:
    MESSAGES = [
        {"role": "system", "content": "你是一个股票分析助手"},
        {"role": "user", "content": "分析平安银行 000001.SZ"},
    ]
    TOOLS = [
        {
            "type": "function",
            "function": {
                "name": "get_price",
                "description": "get price",
                "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
            },
        }
    ]

    def test_counts_messages_without_tools(self):
        """不带 tools 时只透传 model/messages，计数结果如实返回。"""
        with patch("litellm.token_counter", return_value=26) as mock_tc:
            assert count_messages_tokens(self.MESSAGES, "openai/gpt-4o") == 26
        mock_tc.assert_called_once_with(model="openai/gpt-4o", messages=self.MESSAGES)

    def test_counts_messages_with_tools(self):
        """带 tools 时透传 tools 定义，计数包含工具 schema 开销。"""
        with patch("litellm.token_counter", return_value=56) as mock_tc:
            assert count_messages_tokens(self.MESSAGES, "openai/gpt-4o", self.TOOLS) == 56
        mock_tc.assert_called_once_with(model="openai/gpt-4o", messages=self.MESSAGES, tools=self.TOOLS)

    def test_catalog_key_applied_for_messages(self):
        """P0-3：消息计数查询键同样归一到 litellm 目录键（openai/qwen-max → dashscope/qwen-max）。"""
        with patch("litellm.token_counter", return_value=9) as mock_tc:
            assert count_messages_tokens(self.MESSAGES, "openai/qwen-max") == 9
        mock_tc.assert_called_once_with(model="dashscope/qwen-max", messages=self.MESSAGES)

    def test_missing_model_returns_none(self):
        """无模型引用无法选 tokenizer，返回 None 而非伪装 0（R21）。"""
        with patch("litellm.token_counter") as mock_tc:
            assert count_messages_tokens(self.MESSAGES, None) is None
            assert count_messages_tokens(self.MESSAGES, "   ") is None
        mock_tc.assert_not_called()

    def test_empty_or_missing_messages_returns_none(self):
        """空/缺失消息无预算语义，返回 None 而非常量计数（R21）。"""
        with patch("litellm.token_counter") as mock_tc:
            assert count_messages_tokens([], "openai/gpt-4o") is None
            assert count_messages_tokens(None, "openai/gpt-4o") is None
        mock_tc.assert_not_called()

    def test_counter_error_returns_none_and_cools_down(self):
        """litellm 异常返回 None 并记录失败冷却（messages: 命名空间）；冷却内不再重复调用。"""
        with patch("litellm.token_counter", side_effect=RuntimeError("offline")):
            _reset_token_estimator()
            assert count_messages_tokens(self.MESSAGES, "m") is None
        assert "messages:m" in token_budget._token_counter_failures
        with patch("litellm.token_counter", return_value=10) as mock_tc:
            assert count_messages_tokens(self.MESSAGES, "m") is None
            mock_tc.assert_not_called()

    def test_failure_recovers_after_cooldown(self, monkeypatch):
        """冷却窗口过后自动重试，成功后清除失败记录。"""
        monkeypatch.setattr(token_budget, "_TOKEN_COUNTER_RETRY_COOLDOWN_SECONDS", 0.0)
        with patch("litellm.token_counter", side_effect=RuntimeError("offline")):
            _reset_token_estimator()
            assert count_messages_tokens(self.MESSAGES, "m") is None
            assert "messages:m" in token_budget._token_counter_failures
        with patch("litellm.token_counter", return_value=12) as mock_tc:
            assert count_messages_tokens(self.MESSAGES, "m") == 12
        mock_tc.assert_called_once_with(model="m", messages=self.MESSAGES)
        assert "messages:m" not in token_budget._token_counter_failures

    @pytest.mark.asyncio
    async def test_event_loop_thread_without_litellm_returns_none(self, monkeypatch):
        """P0-6：事件循环线程内且 litellm 未加载时直接返回 None，不冻结 UI、不触发 import。"""
        import sys

        monkeypatch.delitem(sys.modules, "litellm", raising=False)
        _reset_token_estimator()
        assert count_messages_tokens(self.MESSAGES, "openai/gpt-4o") is None
        assert "litellm" not in sys.modules
        assert token_budget._token_counter_failures == {}

    @pytest.mark.asyncio
    async def test_partially_initialized_litellm_returns_none(self, monkeypatch):
        """P0-6：导入中的半初始化模块不得被判为可用（返回 None 且不写入失败冷却）。"""
        import sys
        import types

        monkeypatch.setitem(sys.modules, "litellm", types.SimpleNamespace())
        _reset_token_estimator()
        assert count_messages_tokens(self.MESSAGES, "openai/gpt-4o") is None
        assert token_budget._token_counter_failures == {}


class TestTokenCounterFailureIsolation:
    """R2-08：消息计数与纯文本计数的失败冷却互不连坐（独立键命名空间）。"""

    MESSAGES = TestCountMessagesTokens.MESSAGES
    TOOLS = TestCountMessagesTokens.TOOLS

    def test_malformed_tools_failure_does_not_cool_down_text_count(self):
        """畸形 tools schema 抛错后，同模型的文本计数仍须正常返回（不被冷却连坐）。"""

        def _flaky(*, model, text=None, messages=None, tools=None):
            if tools is not None:
                raise ValueError("malformed tools schema")
            return 7

        with patch("litellm.token_counter", side_effect=_flaky):
            _reset_token_estimator()
            assert count_messages_tokens(self.MESSAGES, "openai/gpt-4o", self.TOOLS) is None
            assert "messages:openai/gpt-4o" in token_budget._token_counter_failures
            # 文本计数不受消息级失败影响，且成功不误清消息键（各自独立）
            assert _estimate_tokens("hello", "openai/gpt-4o") == 7
            assert "openai/gpt-4o" not in token_budget._token_counter_failures
            assert "messages:openai/gpt-4o" in token_budget._token_counter_failures

    def test_text_count_failure_does_not_block_message_count(self):
        """文本计数失败不阻塞消息计数（反向隔离）。"""

        def _flaky(*, model, text=None, messages=None, tools=None):
            if text is not None:
                raise ValueError("tokenizer offline")
            return 13

        with patch("litellm.token_counter", side_effect=_flaky):
            _reset_token_estimator()
            assert _estimate_tokens("hello", "openai/gpt-4o") == _estimate_tokens_fallback("hello")
            assert "openai/gpt-4o" in token_budget._token_counter_failures
            assert count_messages_tokens(self.MESSAGES, "openai/gpt-4o") == 13
            assert "messages:openai/gpt-4o" not in token_budget._token_counter_failures

    def test_reset_clears_both_failure_namespaces(self):
        """``_reset_token_estimator`` 同时清理文本与消息两族键（R7 测试隔离）。"""

        def _always_fail(**kwargs):
            raise RuntimeError("offline")

        with patch("litellm.token_counter", side_effect=_always_fail):
            _reset_token_estimator()
            _estimate_tokens("hello", "m")
            count_messages_tokens(self.MESSAGES, "m")
        assert {"m", "messages:m"} <= set(token_budget._token_counter_failures)
        _reset_token_estimator()
        assert token_budget._token_counter_failures == {}


# ---------------------------------------------------------------------------
# _get_model_context_window
# ---------------------------------------------------------------------------
class TestGetModelContextWindow:
    # AI-01 §3.1c: context 来自 litellm 官方目录投影（经 get_model_info），
    # 单测以 patch 投影锁定各模型 context（pytest 环境 litellm 被 conftest mock）。
    def test_known_model_returns_context(self):
        llm_config = {"provider": "deepseek", "model": "deepseek-v4-flash"}
        with patch(
            "utils.llm_providers.get_model_info",
            return_value={"id": "deepseek-v4-flash", "name": "deepseek-v4-flash", "context": 1_000_000},
        ):
            ctx = _get_model_context_window(llm_config)
        assert ctx == 1_000_000

    def test_known_model_returns_context_different(self):
        """验证不同 context 的模型返回各自值（P2-1 核心）。"""
        llm_config = {"provider": "mistral", "model": "mistral-small-latest"}
        with patch(
            "utils.llm_providers.get_model_info",
            return_value={"id": "mistral-small-latest", "name": "mistral-small-latest", "context": 131072},
        ):
            assert _get_model_context_window(llm_config) == 131072

    def test_unknown_model_falls_back(self):
        llm_config = {"provider": "deepseek", "model": "does-not-exist-xyz"}
        assert _get_model_context_window(llm_config) == DEFAULT_CONTEXT_WINDOW

    def test_zero_context_falls_back(self):
        llm_config = {"provider": "custom", "model": "custom-model"}
        assert _get_model_context_window(llm_config) == DEFAULT_CONTEXT_WINDOW

    def test_model_override_with_provider_prefix(self):
        """failover 生效模型形如 'provider/model'，应拆分后查 provider+model。"""
        llm_config = {"provider": "deepseek", "model": "deepseek-v4-flash"}
        with patch(
            "utils.llm_providers.get_model_info",
            return_value={"id": "deepseek-v4-flash", "name": "deepseek-v4-flash", "context": 1_000_000},
        ):
            ctx = _get_model_context_window(llm_config, model_override="deepseek/deepseek-v4-flash")
        assert ctx == 1_000_000

    def test_model_override_unknown_falls_back(self):
        llm_config = {"provider": "deepseek", "model": "deepseek-v4-flash"}
        assert _get_model_context_window(llm_config, model_override="nope/nope-x") == DEFAULT_CONTEXT_WINDOW

    # --- P2-2: per-model context 覆盖 ---
    def test_custom_model_context_override_used(self):
        """自定义模型显式声明 context 时，运行时以此为准（优先于回退）。"""
        llm_config = {
            "provider": "custom",
            "model": "my-custom-model",
            "custom_model_contexts": {"custom": {"my-custom-model": 32000}},
        }
        assert _get_model_context_window(llm_config) == 32000

    def test_custom_model_context_override_with_prefix(self):
        """ "provider/model" 拆分的生效模型也能命中覆盖映射。"""
        llm_config = {
            "provider": "custom",
            "model": "my-custom-model",
            "custom_model_contexts": {"custom": {"my-custom-model": 64000}},
        }
        assert _get_model_context_window(llm_config, model_override="custom/my-custom-model") == 64000

    def test_custom_model_context_override_invalid_falls_back(self):
        """覆盖值非 int 或 <=0 时忽略，回退内置信息/默认窗口。"""
        for bad in (0, -5, "32k"):
            llm_config = {
                "provider": "custom",
                "model": "my-custom-model",
                "custom_model_contexts": {"custom": {"my-custom-model": bad}},
            }
            assert _get_model_context_window(llm_config) == DEFAULT_CONTEXT_WINDOW

    def test_custom_model_context_non_dict_provider_ignored_without_error(self):
        """provider 的覆盖值非 dict（如 list/str 非法配置）时不抛错，静默回退（评审 Rvd-2）。"""
        for bad in ([32000], "32k"):
            llm_config = {
                "provider": "custom",
                "model": "my-custom-model",
                "custom_model_contexts": {"custom": bad},
            }
            assert _get_model_context_window(llm_config) == DEFAULT_CONTEXT_WINDOW

    def test_custom_model_context_override_precedence_over_builtin(self):
        """覆盖优先于内置 LLM_PROVIDERS 信息。"""
        llm_config = {
            "provider": "deepseek",
            "model": "deepseek-v4-flash",
            "custom_model_contexts": {"deepseek": {"deepseek-v4-flash": 50000}},
        }
        assert _get_model_context_window(llm_config) == 50000


# ---------------------------------------------------------------------------
# _apply_context_budget
# ---------------------------------------------------------------------------
class TestApplyContextBudget:
    def _mk(self, name, priority, text, truncatable=True, min_chars=0, max_chars=None):
        return (name, priority, truncatable, text, max_chars, min_chars)

    def test_no_overflow_returns_all_in_order(self):
        sections = [
            self._mk("stock_info", 0, "S", truncatable=False),
            self._mk("tech", 0, "T", truncatable=False),
            self._mk("financials", 1, "F"),
            self._mk("history", 3, "H"),
        ]
        text, names = _apply_context_budget(sections, budget_tokens=1_000_000)
        assert names == ["stock_info", "tech", "financials", "history"]
        assert "S" in text and "H" in text

    def test_truncatable_low_priority_cut_first(self):
        """超预算时，可截断 + 低优先级（priority 大）先被裁掉，不可截断保留。"""
        stock = self._mk("stock_info", 0, "A" * 50, truncatable=False)
        tech = self._mk("tech", 0, "B" * 50, truncatable=False)
        financials = self._mk("financials", 1, "C" * 50, truncatable=True)
        news = self._mk("news", 5, "N" * 50, truncatable=True)
        # budget 小到只够保留不可截断 + 少量
        text, names = _apply_context_budget([stock, tech, financials, news], budget_tokens=1)
        assert "stock_info" in names
        assert "tech" in names
        # news 优先级最低，最先被裁
        assert "news" not in names

    def test_min_chars_zero_means_droppable(self):
        """min_chars=0 的可截断 section 可被整体丢弃；min>0 的保留非空下界。"""
        keep = self._mk("keep", 0, "K" * 100, truncatable=False)
        # min_chars=50：最多裁到 50 字符，不会整体消失
        semi = self._mk("semi", 1, "S" * 100, truncatable=True, min_chars=50)
        drop = self._mk("drop", 5, "D" * 100, truncatable=True, min_chars=0)
        text, names = _apply_context_budget([keep, semi, drop], budget_tokens=1)
        assert "drop" not in names
        assert "semi" in names
        # semi 保留长度 >= 50
        seg = text.split("\n\n")
        semi_text = [s for s in seg if "S" in s][0]
        assert len(semi_text) >= 50

    def test_finite_termination_when_no_reducible(self):
        """全部不可截断或已到 min 下界时，有限终止并接受超限（不无限循环）。"""
        big = self._mk("stock_info", 0, "A" * 1000, truncatable=False)
        text, names = _apply_context_budget([big], budget_tokens=1)
        assert names == ["stock_info"]
        assert "A" in text  # 超限但保留，未崩溃

    def test_order_invariant_preserved(self):
        """存活 section 顺序与输入一致（XML 标签结构保序）。"""
        sections = [
            self._mk("stock_info", 0, "A" * 100, truncatable=False),
            self._mk("tech", 0, "B" * 100, truncatable=False),
            self._mk("history", 3, "H" * 100, truncatable=True),
            self._mk("strategy", 0, "S" * 100, truncatable=False),
        ]
        _, names = _apply_context_budget(sections, budget_tokens=1)
        expected = ["stock_info", "tech", "strategy"]  # history 被裁
        assert names == expected

    def test_empty_text_sections_skipped(self):
        sections = [
            self._mk("stock_info", 0, "", truncatable=False),
            self._mk("tech", 0, "REAL", truncatable=False),
        ]
        _, names = _apply_context_budget(sections, budget_tokens=1_000_000)
        assert names == ["tech"]

    def test_low_priority_small_cut_before_high_priority_large(self):
        """大体积高优先级段不应被先掏空：优先级为主、token 数为辅（评审 Rvd-1）。"""
        # financials 优先级更高（priority 小）但体积巨大；news 优先级低（priority 大）但体积小。
        # 预算极小：应优先裁低优先级的小段 news，而非先掏空高优先级的大段 financials。
        financials = self._mk("financials", 1, "F" * 100_000, truncatable=True)
        news = self._mk("news", 5, "N" * 50, truncatable=True)
        _, names = _apply_context_budget([financials, news], budget_tokens=1)
        # 优先级低的 news 先被整体丢弃（min_chars=0）
        assert "news" not in names
        # 高优先级 financials 保留（即便它体积最大）
        assert "financials" in names


# ---------------------------------------------------------------------------
# _compute_analysis_budget
# ---------------------------------------------------------------------------
class TestComputeAnalysisBudget:
    def _make_svc(self, failover=None):
        svc = AIService.__new__(AIService)
        svc._litellm_config = {"provider": "deepseek", "model": "deepseek-v4-flash"}
        return svc

    def test_primary_is_budget_basis(self):
        """P2-3：预算以 primary 模型 context 为基准，不被短 fallback 拖小。"""
        svc = self._make_svc()
        failover = {
            "primary": "deepseek/deepseek-v4-flash",  # 1M
            "fallbacks": ["mistral/mistral-small-latest"],  # 131072（更小）
        }
        with (
            patch("services.ai_service.ConfigHandler.get_failover_config", return_value=failover),
            patch(
                "utils.llm_providers.get_model_info",
                return_value={"id": "deepseek-v4-flash", "name": "deepseek-v4-flash", "context": 1_000_000},
            ),
        ):
            budget = svc._compute_analysis_budget()
        # 只取 primary=1M，忽略更小的 fallback
        assert budget == max(1, 1_000_000 - CONTEXT_RESERVE_TOKENS)

    def test_primary_override_context_used(self):
        """primary 命中 per-model 覆盖时以其 context 为基准。"""
        svc = self._make_svc()
        svc._litellm_config = {
            "provider": "custom",
            "model": "my-custom-model",
            "custom_model_contexts": {"custom": {"my-custom-model": 32000}},
        }
        failover = {"primary": "custom/my-custom-model", "fallbacks": []}
        with patch("services.ai_service.ConfigHandler.get_failover_config", return_value=failover):
            budget = svc._compute_analysis_budget()
        assert budget == max(1, 32000 - CONTEXT_RESERVE_TOKENS)

    def test_failover_read_error_falls_back_to_active_model(self):
        """failover 配置读取异常时，安全降级至当前生效模型预算（D5-3）。"""
        svc = self._make_svc()
        with (
            patch(
                "services.ai_service.ConfigHandler.get_failover_config",
                side_effect=Exception("config read failed"),
            ),
            patch(
                "utils.llm_providers.get_model_info",
                return_value={"id": "deepseek-v4-flash", "name": "deepseek-v4-flash", "context": 1_000_000},
            ),
        ):
            budget = svc._compute_analysis_budget()
        assert budget == max(1, 1_000_000 - CONTEXT_RESERVE_TOKENS)

    def test_failover_read_error_no_active_model_falls_back_to_default(self):
        """failover 配置读取异常且无生效模型配置时，安全回退到默认窗口（D5-3）。"""
        svc = self._make_svc()
        svc._litellm_config = {}
        with patch(
            "services.ai_service.ConfigHandler.get_failover_config",
            side_effect=Exception("config read failed"),
        ):
            budget = svc._compute_analysis_budget()
        assert budget == max(1, DEFAULT_CONTEXT_WINDOW - CONTEXT_RESERVE_TOKENS)

    def test_empty_failover_uses_active_model_context(self):
        """未配置 failover 时，应以当前生效模型（1M）的 context 为基准，而非硬编码默认窗口（D5-3）。"""
        svc = self._make_svc()
        with (
            patch(
                "services.ai_service.ConfigHandler.get_failover_config",
                return_value={"primary": "", "fallbacks": []},
            ),
            patch(
                "utils.llm_providers.get_model_info",
                return_value={"id": "deepseek-v4-flash", "name": "deepseek-v4-flash", "context": 1_000_000},
            ),
        ):
            budget = svc._compute_analysis_budget()
        assert budget == max(1, 1_000_000 - CONTEXT_RESERVE_TOKENS)

    def test_empty_failover_with_small_model_budget(self):
        """未配置 failover 时，小模型（32k）应严格按其自身 context 计算预算，避免超窗导致 API 400（D5-3）。"""
        svc = self._make_svc()
        svc._litellm_config = {
            "provider": "custom",
            "model": "custom-32k",
            "custom_model_contexts": {"custom": {"custom-32k": 32000}},
        }
        with patch(
            "services.ai_service.ConfigHandler.get_failover_config",
            return_value={"primary": "", "fallbacks": []},
        ):
            budget = svc._compute_analysis_budget()
        assert budget == max(1, 32000 - CONTEXT_RESERVE_TOKENS)

    def test_empty_failover_unknown_model_falls_back_to_default(self):
        """未配置 failover 且当前生效模型未知时，安全回退到默认窗口（D5-3）。"""
        svc = self._make_svc()
        svc._litellm_config = {"provider": "unknown", "model": "unknown-model"}
        with patch(
            "services.ai_service.ConfigHandler.get_failover_config",
            return_value={"primary": "", "fallbacks": []},
        ):
            budget = svc._compute_analysis_budget()
        assert budget == max(1, DEFAULT_CONTEXT_WINDOW - CONTEXT_RESERVE_TOKENS)

    def test_empty_failover_whitespace_primary_uses_active_model(self):
        """failover primary 为纯空白字符串时，安全防御等同未指定，按当前生效模型计算（D5-3 对抗性检视）。"""
        svc = self._make_svc()
        svc._litellm_config = {
            "provider": "custom",
            "model": "custom-64k",
            "custom_model_contexts": {"custom": {"custom-64k": 64000}},
        }
        with patch(
            "services.ai_service.ConfigHandler.get_failover_config",
            return_value={"primary": "   ", "fallbacks": []},
        ):
            budget = svc._compute_analysis_budget()
        assert budget == max(1, 64000 - CONTEXT_RESERVE_TOKENS)

    def test_budget_at_least_one(self):
        """预算下限为 1，避免除零/负预算。"""
        svc = self._make_svc({})
        # 制造一个 context 很小（<=reserve）的模型
        with patch(
            "services.ai_service.ConfigHandler.get_failover_config",
            return_value={"primary": "custom/tiny-model", "fallbacks": []},
        ):
            budget = svc._compute_analysis_budget()
        assert budget >= 1


class TestUnifiedConnectionBudgetBasis:
    """D13-006：统一链下预算以连接（ResolvedConnection）context_window 为准。"""

    def _svc(self):
        svc = AIService.__new__(AIService)
        # 旧链配置故意给大窗口（1M），用于证明统一链下不被沿用
        svc._litellm_config = {"provider": "deepseek", "model": "deepseek-v4-flash"}
        return svc

    @staticmethod
    def _dispatch(connections, candidate_ids):
        from types import SimpleNamespace

        return SimpleNamespace(
            snapshot=SimpleNamespace(
                routes=(
                    {
                        "scenario_id": "stock_analysis",
                        "candidates": [{"connection_id": cid} for cid in candidate_ids],
                    },
                ),
                connections=tuple(connections),
            )
        )

    def test_connection_window_is_budget_basis(self):
        """已知连接窗口（8192）优先于旧链 failover 主模型窗口。"""
        svc = self._svc()
        dispatch = self._dispatch(
            [{"connection_id": "conn-local", "provider": "ollama", "model": "qwen3:8b", "context_window": 8192}],
            ["conn-local"],
        )
        with patch(
            "services.ai_service.ConfigHandler.get_failover_config",
            return_value={"primary": "deepseek/deepseek-v4-flash", "fallbacks": []},
        ):
            budget = svc._compute_analysis_budget(dispatch=dispatch)
        assert budget == max(1, 8192 - CONTEXT_RESERVE_TOKENS)

    def test_unknown_connection_window_uses_conservative_fallback(self, caplog):
        """连接未声明窗口：使用保守回退值并显式告警，不静默按 128k 计。"""
        import logging

        svc = self._svc()
        dispatch = self._dispatch(
            [{"connection_id": "conn-unknown", "provider": "custom", "model": "mystery", "context_window": None}],
            ["conn-unknown"],
        )
        with (
            patch(
                "services.ai_service.ConfigHandler.get_failover_config",
                return_value={"primary": "deepseek/deepseek-v4-flash", "fallbacks": []},
            ),
            caplog.at_level(logging.WARNING),
        ):
            budget = svc._compute_analysis_budget(dispatch=dispatch)
        assert budget == max(1, DEFAULT_CONTEXT_WINDOW - CONTEXT_RESERVE_TOKENS)
        assert DEFAULT_CONTEXT_WINDOW < 128_000
        assert any("conservative" in r.message for r in caplog.records)

    def test_unknown_connection_window_not_replaced_by_legacy_model_window(self):
        """连接窗口未知时不得回退到旧链模型窗口（来源分叉即本缺陷）。"""
        svc = self._svc()
        dispatch = self._dispatch(
            [{"connection_id": "conn-unknown", "provider": "custom", "model": "mystery"}],
            ["conn-unknown"],
        )
        with (
            patch(
                "services.ai_service.ConfigHandler.get_failover_config",
                return_value={"primary": "deepseek/deepseek-v4-flash", "fallbacks": []},
            ),
            patch(
                "utils.llm_providers.get_model_info",
                return_value={"id": "deepseek-v4-flash", "name": "deepseek-v4-flash", "context": 1_000_000},
            ),
        ):
            budget = svc._compute_analysis_budget(dispatch=dispatch)
        assert budget == max(1, DEFAULT_CONTEXT_WINDOW - CONTEXT_RESERVE_TOKENS)

    def test_multi_model_uses_primary_candidate_window(self):
        """多候选（模型）时按用户序首候选窗口计，不被更小候选拖小（P2-3 一致）。"""
        svc = self._svc()
        dispatch = self._dispatch(
            [
                {"connection_id": "conn-a", "provider": "deepseek", "model": "pro", "context_window": 1_000_000},
                {"connection_id": "conn-b", "provider": "ollama", "model": "qwen3:8b", "context_window": 8192},
            ],
            ["conn-a", "conn-b"],
        )
        with patch(
            "services.ai_service.ConfigHandler.get_failover_config",
            return_value={"primary": "", "fallbacks": []},
        ):
            budget = svc._compute_analysis_budget(dispatch=dispatch)
        assert budget == max(1, 1_000_000 - CONTEXT_RESERVE_TOKENS)

    def test_tiny_connection_window_raises_on_overflow(self):
        """极小窗口（2048）下固定块超窗时显式抛 AIBudgetError（不静默超限）。"""
        from core.errors import AIBudgetError

        svc = self._svc()
        dispatch = self._dispatch(
            [{"connection_id": "conn-tiny", "provider": "ollama", "model": "tiny", "context_window": 2048}],
            ["conn-tiny"],
        )
        with (
            patch(
                "services.ai_service.ConfigHandler.get_failover_config",
                return_value={"primary": "", "fallbacks": []},
            ),
            patch("litellm.token_counter", side_effect=lambda model, text: len(text) // 3 + 1),
            pytest.raises(AIBudgetError) as excinfo,
        ):
            svc._compute_analysis_budget(
                system_messages=[{"role": "system", "content": "x" * 20000}],
                reserved_output_tokens=4000,
                dispatch=dispatch,
            )
        assert excinfo.value.info.format_args["window"] == 2048


class TestComputeAnalysisBudgetDeductFixed:
    """Issue D5-4: 动态扣减 system 消息与不可裁剪固定块。"""

    def _make_svc(self, model="model-test", context=32000):
        svc = AIService.__new__(AIService)
        svc._litellm_config = {
            "provider": "custom",
            "model": model,
            "custom_model_contexts": {"custom": {model: context}},
        }
        return svc

    def test_system_messages_and_fixed_blocks_deducted(self):
        """模型窗口逐层扣减：窗口 - 输出预留(4000) - system 消息 - 不可裁剪块（D5-4）。"""
        svc = self._make_svc(model="model-32k", context=32000)
        failover = {"primary": "custom/model-32k", "fallbacks": []}

        # 构造约 500 token 的 system message
        sys_msgs = [
            {"role": "system", "content": "A" * 500},
            {"role": "system", "content": "B" * 500},
        ]
        # 构造约 200 token 的 fixed block
        fixed_block = "C" * 200

        with patch("services.ai_service.ConfigHandler.get_failover_config", return_value=failover):
            budget = svc._compute_analysis_budget(
                system_messages=sys_msgs,
                fixed_blocks=fixed_block,
                reserved_output_tokens=4000,
            )

        expected_deduct = _estimate_tokens("A" * 500) + _estimate_tokens("B" * 500) + _estimate_tokens("C" * 200) + 4000
        assert budget == 32000 - expected_deduct

    def test_fixed_blocks_as_list_deducted(self):
        """fixed_blocks 传入字符串列表时逐项累加扣减（D5-4）。"""
        svc = self._make_svc(model="model-32k", context=32000)
        failover = {"primary": "custom/model-32k", "fallbacks": []}

        fixed_list = ["BlockOne " * 10, "BlockTwo " * 20]
        with patch("services.ai_service.ConfigHandler.get_failover_config", return_value=failover):
            budget = svc._compute_analysis_budget(
                fixed_blocks=fixed_list,
                reserved_output_tokens=2000,
            )

        expected_deduct = sum(_estimate_tokens(b) for b in fixed_list) + 2000
        assert budget == 32000 - expected_deduct

    def test_overflow_fixed_blocks_raises(self):
        """当固定提示词 + 预留输出超过模型上下文上限时，显式抛 AIBudgetError（D5-4）。

        pytest 环境 litellm 被 conftest mock 成 MagicMock（token_counter 经 int() 得 1），
        无法直接得到真实的大 token 数；故用副作用模拟真实 tokenizer（≈len//3），
        使超大提示词必然产生 >8000 的估算 token 数来验证溢出抛错路径。
        """
        from core.errors import AIBudgetError

        svc = self._make_svc(model="model-8k", context=8000)
        failover = {"primary": "custom/model-8k", "fallbacks": []}

        # 超大 system prompt（>8000 tokens，必然溢出 8k 窗口）
        sys_msgs = [{"role": "system", "content": "SuperLongPrompt " * 4000}]

        with (
            patch("services.ai_service.ConfigHandler.get_failover_config", return_value=failover),
            patch(
                "litellm.token_counter",
                side_effect=lambda model, text: len(text) // 3 + 1,
            ),
        ):
            with pytest.raises(AIBudgetError) as excinfo:
                svc._compute_analysis_budget(
                    system_messages=sys_msgs,
                    reserved_output_tokens=4000,
                )
        # 强断言：异常携带可操作"提示词过长"信息（tokens / window）
        assert excinfo.value.info.message_key == "ai_prompt_too_long"
        assert excinfo.value.info.format_args["tokens"] > 8000

    def test_backward_compatible_no_args(self):
        """不传参数时 100% 保持向后兼容性（D5-4）。"""
        svc = self._make_svc(model="model-32k", context=32000)
        failover = {"primary": "custom/model-32k", "fallbacks": []}
        with patch("services.ai_service.ConfigHandler.get_failover_config", return_value=failover):
            budget = svc._compute_analysis_budget()
        assert budget == 32000 - CONTEXT_RESERVE_TOKENS


# ---------------------------------------------------------------------------
# analyze_stock 集成
# ---------------------------------------------------------------------------
class TestAnalyzeStockBudgetIntegration:
    @pytest.mark.asyncio
    async def test_user_custom_instructions_survive_tiny_budget(self):
        """<user_custom_instructions> 置于预算外，tiny budget 下仍存活。"""
        svc = AIService.__new__(AIService)
        svc._chat_completion_with_failover = AsyncMock(return_value={"score": 50, "recommendation": "hold"})

        with (
            patch.object(AIService, "_compute_analysis_budget", return_value=1),
            patch.object(AIService, "is_cloud_available", return_value=True),
            patch("services.ai_service.ConfigHandler") as mock_ch,
            patch("core.prompt_base.get_base_prompt", return_value="prompt"),
            patch("utils.prompt_guard.validate_prompt", return_value=(True, "")),
            patch("utils.prompt_guard.sanitize_prompt", return_value="user custom content"),
        ):
            mock_ch.get_ai_system_prompt.return_value = "SYSTEM"
            mock_ch.get_setting.return_value = False
            await svc.analyze_stock(
                stock_info={"ts_code": "000001.SZ"},
                tech_info={},
                news_list=[],
                ui_prompt_override="custom",
            )
        messages = svc._chat_completion_with_failover.await_args.args[0]
        user_msgs = [m for m in messages if m["role"] == "user"]
        assert any("<user_custom_instructions>" in m["content"] for m in user_msgs)

    @pytest.mark.asyncio
    async def test_available_data_matches_surviving_sections(self):
        """预算后 available_data 只声明仍存活的 section（被裁段不出现）。"""
        svc = AIService.__new__(AIService)
        svc._chat_completion_with_failover = AsyncMock(return_value={"score": 50, "recommendation": "hold"})

        # spy：记录每次 build_available_data_block 收到的 labels，验证重派生
        calls: list[list] = []
        real_builder = ai_mod.build_available_data_block

        def spy(labels):
            calls.append(list(labels))
            return real_builder(labels)

        with (
            patch.object(AIService, "_compute_analysis_budget", return_value=1),
            patch.object(AIService, "is_cloud_available", return_value=True),
            patch("services.ai_service.ConfigHandler") as mock_ch,
            patch("core.prompt_base.get_base_prompt", return_value="prompt"),
            patch("utils.prompt_guard.validate_prompt", return_value=(True, "")),
            patch("utils.prompt_guard.sanitize_prompt", return_value="safe"),
            patch("services.ai_service.build_available_data_block", side_effect=spy),
        ):
            mock_ch.get_ai_system_prompt.return_value = "SYSTEM"
            mock_ch.get_setting.return_value = False
            await svc.analyze_stock(
                stock_info={"ts_code": "000001.SZ"},
                tech_info={},
                news_list=[{"source": "s", "publish_time": "2024-01-01", "title": "t"}],
                include_learning_context=False,
            )

        messages = svc._chat_completion_with_failover.await_args.args[0]
        user_content = [m for m in messages if m["role"] == "user"][0]["content"]
        # news 是可截断低优先级，tiny budget 下被裁掉，其 section 不应出现
        assert "<recent_news>" not in user_content
        # stock_info 恒存活
        assert "<stock_info>" in user_content
        # 预算后只调用一次 build_available_data_block（P1-1：预算前渲染已被移除）
        assert len(calls) == 1
        # 重派生的 labels 不含被裁掉的 news
        assert "ai_label_news" not in calls[0]

    @pytest.mark.asyncio
    async def test_analyze_stock_passes_system_and_fixed_blocks_to_budget(self):
        """analyze_stock 必须向 _compute_analysis_budget 传入 system_messages 与 fixed_blocks（D5-4）。"""
        svc = AIService.__new__(AIService)
        svc._chat_completion_with_failover = AsyncMock(return_value={"score": 50, "recommendation": "hold"})

        with (
            patch.object(AIService, "_compute_analysis_budget", return_value=50000) as mock_budget,
            patch.object(AIService, "is_cloud_available", return_value=True),
            patch("services.ai_service.ConfigHandler") as mock_ch,
            patch("core.prompt_base.get_base_prompt", return_value="prompt"),
            patch("utils.prompt_guard.validate_prompt", return_value=(True, "")),
            patch("utils.prompt_guard.sanitize_prompt", return_value="safe_custom"),
        ):
            mock_ch.get_ai_system_prompt.return_value = "SYSTEM_STRATEGY_RULES"
            mock_ch.get_setting.return_value = False
            await svc.analyze_stock(
                stock_info={"ts_code": "000001.SZ"},
                tech_info={},
                news_list=[],
                ui_prompt_override="override_prompt",
            )

        assert mock_budget.call_count == 1
        call_kwargs = mock_budget.call_args.kwargs
        assert "system_messages" in call_kwargs
        assert "fixed_blocks" in call_kwargs
        sys_msgs = call_kwargs["system_messages"]
        assert len(sys_msgs) >= 2
        # system messages 包含 strategy_rules
        assert any("SYSTEM_STRATEGY_RULES" in m["content"] for m in sys_msgs)
        # fixed_blocks 包含 user_custom_instructions
        assert any("safe_custom" in str(b) for b in call_kwargs["fixed_blocks"])

    @pytest.mark.asyncio
    async def test_analyze_stock_passes_dispatch_to_budget(self):
        """统一链（dispatch 非 None）预算基准必须来自 dispatch 冻结快照（D13-006）。"""
        svc = AIService.__new__(AIService)
        dispatch = TestUnifiedConnectionBudgetBasis._dispatch(
            [{"connection_id": "conn-local", "provider": "ollama", "model": "qwen3:8b", "context_window": 8192}],
            ["conn-local"],
        )
        dispatch.route_revision = 1
        dispatch.total_timeout_seconds = 60
        dispatch.snapshot.config_revision = 1
        dispatch.executor = MagicMock()
        dispatch.executor.execute = AsyncMock(side_effect=RuntimeError("stop after budget"))

        with (
            patch.object(AIService, "_compute_analysis_budget", return_value=50000) as mock_budget,
            patch("services.ai_service.ConfigHandler") as mock_ch,
            patch("core.prompt_base.get_base_prompt", return_value="prompt"),
            patch("utils.prompt_guard.validate_prompt", return_value=(True, "")),
            patch("utils.prompt_guard.sanitize_prompt", return_value="safe_custom"),
        ):
            mock_ch.get_ai_system_prompt.return_value = "SYSTEM_STRATEGY_RULES"
            mock_ch.get_setting.return_value = False
            mock_ch.is_ai_local_only_mode.return_value = False
            result = await svc.analyze_stock(
                stock_info={"ts_code": "000001.SZ"},
                tech_info={},
                news_list=[],
                scenario_dispatch=dispatch,
            )

        assert mock_budget.call_count == 1
        assert mock_budget.call_args.kwargs["dispatch"] is dispatch
        # 新链执行由 Executor 承担（此处替身抛错 → 可读 failed，不冒泡）
        assert result is not None
        assert result.get("ai_status") == "failed"

    @pytest.mark.asyncio
    async def test_analyze_stock_budget_overflow_returns_readable_error(self):
        """预算超窗时 analyze_stock 转可读 error 返回，而非冒泡为通用失败（D5-4）。"""
        from core.errors import AIBudgetError

        svc = AIService.__new__(AIService)
        svc._chat_completion_with_failover = AsyncMock(return_value={"score": 50, "recommendation": "hold"})

        with (
            patch.object(
                AIService,
                "_compute_analysis_budget",
                side_effect=AIBudgetError(
                    Message(
                        "ai_prompt_too_long",
                        {"tokens": 99999, "window": 8000},
                    )
                ),
            ),
            patch.object(AIService, "is_cloud_available", return_value=True),
            patch("services.ai_service.ConfigHandler") as mock_ch,
            patch("core.prompt_base.get_base_prompt", return_value="prompt"),
            patch("utils.prompt_guard.validate_prompt", return_value=(True, "")),
            patch("utils.prompt_guard.sanitize_prompt", return_value="safe_custom"),
        ):
            mock_ch.get_ai_system_prompt.return_value = "SYSTEM_STRATEGY_RULES"
            mock_ch.get_setting.return_value = False
            result = await svc.analyze_stock(
                stock_info={"ts_code": "000001.SZ"},
                tech_info={},
                news_list=[],
                ui_prompt_override="override_prompt",
            )

        # 返回可读错误 dict，score=None + ai_status="failed"（AI-01：失败独立建模，不伪装成否决），
        # 不向上抛（否则被 ai_mixin 吞为通用 failed 行）。
        assert result is not None
        assert result.get("score") is None
        assert result.get("ai_status") == "failed"
        assert "error" in result
