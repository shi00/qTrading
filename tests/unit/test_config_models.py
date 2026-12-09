# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import json
import logging

import pytest
from pydantic import ValidationError

from utils.config_handler import ConfigHandler
from utils.config_models import (
    AppConfig,
    BillingConfig,
    ConfigValidationResult,
    DEFAULT_AI_PROMPT,
    DEFAULT_NEWS_PROMPT,
    ModelConnectionConfig,
    SUPPORTED_THEME_NAMES,
    SyncIntegrityConfig,
    UsagePolicyConfig,
    get_default_config,
)


class TestSyncIntegrityConfig:
    def test_default_values(self):
        cfg = SyncIntegrityConfig()
        assert cfg.max_retry_days_per_sync == 30
        assert cfg.max_retry_stocks_per_sync == 100
        assert cfg.enable_adaptive_retry is True
        assert cfg.quality_threshold == 80
        assert cfg.quotes_tolerance_ratio == 0.95
        assert cfg.indicators_tolerance_ratio == 0.90
        assert cfg.moneyflow_tolerance_ratio == 0.80
        assert cfg.financial_min_periods == 4
        assert cfg.quality_weights == {
            "daily_quotes": 30,
            "daily_indicators": 25,
            "moneyflow_daily": 20,
            "margin_daily": 10,
        }

    def test_validation_rejects_out_of_range(self):
        with pytest.raises(ValidationError) as exc_info:
            SyncIntegrityConfig(quality_threshold=101)
        assert "quality_threshold" in str(exc_info.value)
        with pytest.raises(ValidationError) as exc_info:
            SyncIntegrityConfig(quality_threshold=-1)
        assert "quality_threshold" in str(exc_info.value)
        with pytest.raises(ValidationError) as exc_info:
            SyncIntegrityConfig(quotes_tolerance_ratio=1.5)
        assert "quotes_tolerance_ratio" in str(exc_info.value)
        with pytest.raises(ValidationError) as exc_info:
            SyncIntegrityConfig(max_retry_days_per_sync=0)
        assert "max_retry_days_per_sync" in str(exc_info.value)


class TestAppConfig:
    def test_default_values(self):
        cfg = AppConfig()
        assert cfg.db_host == ""
        assert cfg.db_port == 5432
        assert cfg.llm_provider == "deepseek"
        assert cfg.theme_name == "dark"
        # spec.md §3 不变量 4：locale 默认 "zh_CN"（与 build_locale_configuration 期望格式一致）
        assert cfg.locale == "zh_CN"
        assert cfg.log_level == "INFO"
        assert cfg.max_io_workers == 0
        assert cfg.onboarding_complete is False
        assert cfg.ts_token == ""
        assert cfg.config_version == 1

    def test_config_version_default(self):
        """默认 config_version 为 1"""
        cfg = AppConfig()
        assert cfg.config_version == 1

    def test_config_version_custom(self):
        """自定义 config_version 生效"""
        cfg = AppConfig(config_version=2)
        assert cfg.config_version == 2

    def test_config_version_old_config_compatibility(self):
        """旧配置（无 config_version 字段）反序列化为默认值 1"""
        raw = {"db_host": "10.0.0.1", "db_port": 5432}
        cfg = AppConfig.model_validate(raw)
        assert cfg.config_version == 1

    def test_config_version_invalid_zero(self):
        """config_version < 1 校验失败"""
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(config_version=0)
        assert "config_version" in str(exc_info.value)

    def test_config_version_invalid_negative(self):
        """config_version 负数校验失败"""
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(config_version=-1)
        assert "config_version" in str(exc_info.value)

    def test_field_validation_db_port(self):
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(db_port=0)
        assert "db_port" in str(exc_info.value)
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(db_port=70000)
        assert "db_port" in str(exc_info.value)

    def test_field_validation_log_level(self):
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(log_level="VERBOSE")
        assert "log_level" in str(exc_info.value)

    def test_field_validation_theme_name(self):
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(theme_name="blue")
        assert "theme_name" in str(exc_info.value)
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(theme_name="solarized")
        assert "theme_name" in str(exc_info.value)

    def test_theme_name_accepts_all_supported_themes(self):
        """设置页可选四主题，白名单必须全部放行。

        历史上 ``theme_name`` 只放行 light|dark，选 navy/dracula 会因 save_config
        校验失败而无法持久化；含这两个值的配置文件还会让 load_config 整份回退默认值
        （连 onboarding_complete 一并丢失）。
        """
        assert SUPPORTED_THEME_NAMES == ("dark", "light", "navy", "dracula")
        for theme in SUPPORTED_THEME_NAMES:
            assert AppConfig.model_validate({"theme_name": theme}).theme_name == theme
        assert AppConfig.model_validate({}).theme_name == "dark"

    def test_field_validation_locale(self):
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(locale="fr")
        assert "locale" in str(exc_info.value)
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(locale="zh_TW")
        assert "locale" in str(exc_info.value)

    def test_field_validation_time_format(self):
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(auto_update_time="25:00")
        assert "auto_update_time" in str(exc_info.value)
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(concept_schedule_time="abc")
        assert "concept_schedule_time" in str(exc_info.value)

    def test_extra_allow_dynamic_keys(self):
        cfg = AppConfig.model_validate(
            {
                "ai_strategy_prompt_oversold": "custom prompt",
                "ai_strategy_prompt_value": "another prompt",
            }
        )
        assert cfg.ai_strategy_prompt_oversold == "custom prompt"  # type: ignore[attr-defined]
        assert cfg.ai_strategy_prompt_value == "another prompt"  # type: ignore[attr-defined]

    def test_nested_sync_integrity(self):
        cfg = AppConfig(sync_integrity={"quality_threshold": 90})
        assert cfg.sync_integrity.quality_threshold == 90
        assert cfg.sync_integrity.quotes_tolerance_ratio == 0.95

    def test_model_validate_from_dict(self):
        raw = {"db_host": "10.0.0.1", "db_port": 5433, "theme_name": "light"}
        cfg = AppConfig.model_validate(raw)
        assert cfg.db_host == "10.0.0.1"
        assert cfg.db_port == 5433
        assert cfg.theme_name == "light"

    def test_model_validate_fills_defaults(self):
        raw = {"db_host": "10.0.0.1"}
        cfg = AppConfig.model_validate(raw)
        assert cfg.db_port == 5432
        assert cfg.llm_provider == "deepseek"

    def test_model_dump_roundtrip(self):
        cfg = AppConfig(db_host="custom", db_port=3306)
        dumped = cfg.model_dump()
        restored = AppConfig.model_validate(dumped)
        assert restored.db_host == "custom"
        assert restored.db_port == 3306


class TestGetDefaultConfig:
    def test_returns_dict(self):
        result = get_default_config()
        assert isinstance(result, dict)
        assert "db_host" in result
        assert result["db_host"] == ""

    def test_contains_all_expected_keys(self):
        result = get_default_config()
        expected_keys = [
            "db_host",
            "db_port",
            "db_user",
            "db_name",
            "llm_provider",
            "llm_model",
            "theme_name",
            "locale",
            "log_level",
            "sync_integrity",
        ]
        for key in expected_keys:
            assert key in result, f"Missing key: {key}"

    def test_ai_prompt_dump_enabled_default_disabled(self):
        """F6: ai_prompt_dump_enabled 应默认关闭（安全项，防 prompt 默认落盘泄露）。"""
        result = get_default_config()
        assert result["ai_prompt_dump_enabled"] is False

    def test_nested_sync_integrity(self):
        result = get_default_config()
        assert isinstance(result["sync_integrity"], dict)
        assert result["sync_integrity"]["quality_threshold"] == 80

    def test_returns_independent_dict(self):
        """每次调用返回独立 dict，修改返回值不影响后续调用（F6 修复后行为）。

        历史：原实现用 @cache 返回共享可变 dict，调用方修改嵌套结构会污染全局缓存。
        现在去掉 @cache，Pydantic model_dump() 每次返回全新深 dict。
        """
        r1 = get_default_config()
        r2 = get_default_config()
        assert r1 is not r2
        # 修改 r1 的一级与二级嵌套结构不影响 r2
        r1["sync_integrity"]["quality_threshold"] = 999
        assert r2["sync_integrity"]["quality_threshold"] == 80

        # 修改 r1 的深层嵌套结构（quality_weights）不影响 r2
        r1["sync_integrity"]["quality_weights"]["daily_quotes"] = 999
        assert r2["sync_integrity"]["quality_weights"]["daily_quotes"] == 30


class TestConfigValidationResult:
    def test_valid_result(self):
        result = ConfigValidationResult(
            is_valid=True,
            config={"key": "val"},
            errors=[],
            used_defaults=False,
        )
        assert result.is_valid is True
        assert result.errors == []
        assert result.used_defaults is False

    def test_invalid_result(self):
        result = ConfigValidationResult(
            is_valid=False,
            config={},
            errors=["bad value"],
            used_defaults=True,
        )
        assert result.is_valid is False
        assert len(result.errors) == 1


class TestGetTypedSetTyped:
    def test_get_typed_returns_default_when_missing(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        assert ConfigHandler.get_typed("log_level", str, "INFO") == "INFO"

    def test_get_typed_coerces_type(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        with open(config_file, "w", encoding="utf-8") as f:
            json.dump({"db_port": "5433"}, f)
        assert ConfigHandler.get_typed("db_port", int, 5432) == 5433

    def test_get_typed_bool_from_string(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        with open(config_file, "w", encoding="utf-8") as f:
            json.dump({"onboarding_complete": "true"}, f)
        assert ConfigHandler.get_typed("onboarding_complete", bool, False) is True

    def test_get_typed_fallback_on_bad_type(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        with open(config_file, "w", encoding="utf-8") as f:
            json.dump({"db_port": "not_a_number"}, f)
        assert ConfigHandler.get_typed("db_port", int, 5432) == 5432

    def test_set_typed_saves_value(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        result = ConfigHandler.set_typed("log_level", "DEBUG")
        assert result is True
        with open(config_file, encoding="utf-8") as f:
            saved = json.load(f)
        assert saved["log_level"] == "DEBUG"

    def test_set_typed_validator_rejects(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        result = ConfigHandler.set_typed("db_port", 0, validator=lambda v: 1 <= v <= 65535)
        assert result is False

    def test_set_typed_sanitizes_sensitive_key_in_log(self, monkeypatch, tmp_path, caplog):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        secret_value = "sk_super_secret_api_key_1234567890ab"
        with caplog.at_level(logging.WARNING):
            result = ConfigHandler.set_typed("ai_api_key", secret_value, validator=lambda v: False)
        assert result is False
        assert secret_value not in caplog.text
        assert "sk_***90ab" in caplog.text

    def test_set_typed_sanitizes_db_password_encrypted(self, monkeypatch, tmp_path, caplog):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        encrypted_value = "AESGCM_encrypted_password_data_abc123"
        with caplog.at_level(logging.WARNING):
            result = ConfigHandler.set_typed("db_password_encrypted", encrypted_value, validator=lambda v: False)
        assert result is False
        assert encrypted_value not in caplog.text

    def test_set_typed_non_sensitive_key_logged_as_is(self, monkeypatch, tmp_path, caplog):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        with caplog.at_level(logging.WARNING):
            result = ConfigHandler.set_typed("log_level", "INVALID", validator=lambda v: False)
        assert result is False
        assert "INVALID" in caplog.text


class TestLoadConfigWithValidation:
    def test_valid_config(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        with open(config_file, "w", encoding="utf-8") as f:
            json.dump({"db_host": "10.0.0.1", "db_port": 5433}, f)
        result = ConfigHandler.load_config_with_validation()
        assert result.is_valid is True
        assert result.config["db_host"] == "10.0.0.1"
        assert result.used_defaults is False

    def test_invalid_config_returns_defaults(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        with open(config_file, "w", encoding="utf-8") as f:
            json.dump({"db_port": 99999}, f)
        result = ConfigHandler.load_config_with_validation()
        assert result.is_valid is False
        assert len(result.errors) > 0
        assert result.used_defaults is True

    def test_missing_file_returns_defaults(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "nonexistent.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        # 声明外部覆盖：禁用 legacy 配置位置迁移（_migrate_config_location），
        # 否则 APP_ROOT 旧 user_settings.json 被复制进测试文件，破坏「缺文件」语义。
        monkeypatch.setenv("ASTOCK_CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        result = ConfigHandler.load_config_with_validation()
        assert result.is_valid is True
        assert result.used_defaults is True
        assert "db_host" in result.config


class TestSaveConfigValidation:
    def test_save_invalid_data_rejected(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        result = ConfigHandler.save_config({"db_port": 99999})
        assert result is False

    def test_save_valid_data_passes(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        result = ConfigHandler.save_config({"db_port": 5433})
        assert result is True

    def test_save_preserves_dynamic_keys(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        ConfigHandler.save_config({"ai_strategy_prompt_oversold": "custom"})
        with open(config_file, encoding="utf-8") as f:
            saved = json.load(f)
        assert saved["ai_strategy_prompt_oversold"] == "custom"


class TestLocalAiConfigConsistency:
    def test_n_ctx_default_matches_pydantic(self, monkeypatch, tmp_path):
        config_file = str(tmp_path / "test_settings.json")
        monkeypatch.setattr("utils.config_handler.CONFIG_FILE", config_file)
        ConfigHandler._clear_cache()
        ai_config = ConfigHandler.get_local_ai_config()
        pydantic_default = get_default_config()["local_n_ctx"]
        assert ai_config["n_ctx"] == pydantic_default


class TestPromptDefaultsSingleSource:
    def test_config_models_is_single_source(self):
        from utils.config_handler import DEFAULT_AI_PROMPT as ch_ai, DEFAULT_NEWS_PROMPT as ch_news

        assert ch_ai is DEFAULT_AI_PROMPT
        assert ch_news is DEFAULT_NEWS_PROMPT

    def test_app_config_uses_same_defaults(self):
        cfg = AppConfig()
        assert cfg.ai_system_prompt == DEFAULT_AI_PROMPT
        assert cfg.ai_news_prompt == DEFAULT_NEWS_PROMPT

    def test_get_default_config_uses_same_defaults(self):
        defaults = get_default_config()
        assert defaults["ai_system_prompt"] == DEFAULT_AI_PROMPT
        assert defaults["ai_news_prompt"] == DEFAULT_NEWS_PROMPT

    def test_news_prompt_is_json_classification_format(self):
        assert "JSON" in DEFAULT_NEWS_PROMPT
        assert "category_L1" in DEFAULT_NEWS_PROMPT

    def test_ai_prompt_has_analysis_framework(self):
        assert "分析框架" in DEFAULT_AI_PROMPT
        assert "技术面" in DEFAULT_AI_PROMPT

    def test_news_category_map_is_single_source_of_truth(self):
        """NEWS_CATEGORY_MAP 必须包含所有 L1/L2 code，且 Prompt 由其动态生成。"""
        from utils.config_models import NEWS_CATEGORY_MAP, DEFAULT_NEWS_PROMPT

        # 所有 L1 code 必须出现在 Prompt 中
        for l1_code in NEWS_CATEGORY_MAP:
            assert l1_code in DEFAULT_NEWS_PROMPT, f"L1 code '{l1_code}' missing in prompt"

        # 所有 L2 code 必须出现在 Prompt 中
        all_l2 = [l2 for l2_list in NEWS_CATEGORY_MAP.values() for l2 in l2_list]
        for l2_code in all_l2:
            assert l2_code in DEFAULT_NEWS_PROMPT, f"L2 code '{l2_code}' missing in prompt"

    def test_news_category_map_l2_codes_are_unique(self):
        """L2 code 不得跨 L1 重复，否则反向映射会冲突。"""
        from utils.config_models import NEWS_CATEGORY_MAP

        all_l2 = [l2 for l2_list in NEWS_CATEGORY_MAP.values() for l2 in l2_list]
        assert len(all_l2) == len(set(all_l2)), "Duplicate L2 codes found across L1 categories"


class TestTusharePointTier:
    def test_point_tier_default_is_points_5000(self):
        cfg = AppConfig()
        assert cfg.tushare_point_tier == "points_5000"

    def test_point_tier_accepts_points_tiers(self):
        for tier in [
            "points_120",
            "points_2000",
            "points_5000",
            "points_10000",
            "points_15000",
        ]:
            cfg = AppConfig(tushare_point_tier=tier)
            assert cfg.tushare_point_tier == tier

    def test_point_tier_rejects_unknown(self):
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(tushare_point_tier="platinum")
        assert "tushare_point_tier" in str(exc_info.value)

    def test_sync_max_concurrent_heavy_rejects_above_8(self):
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(sync_max_concurrent_heavy=9)
        assert "sync_max_concurrent_heavy" in str(exc_info.value)

    def test_sync_full_batch_size_default(self):
        """Phase 2C：sync_full_batch_size 默认 200。"""
        cfg = AppConfig()
        assert cfg.sync_full_batch_size == 200

    def test_sync_full_batch_size_rejects_out_of_range(self):
        """Phase 2C：sync_full_batch_size 超出 [10, 500] 应校验失败。"""
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(sync_full_batch_size=9)
        assert "sync_full_batch_size" in str(exc_info.value)
        with pytest.raises(ValidationError) as exc_info:
            AppConfig(sync_full_batch_size=501)
        assert "sync_full_batch_size" in str(exc_info.value)


class TestBillingAmountValidation:
    """R05 缺陷 D1：BillingConfig / UsagePolicyConfig 金额字段持久化边界校验。

    输入域覆盖：非法字符 / 负数 / NaN / sNaN / ±Infinity / 巨型指数 / 千分位 /
    空白 / 既有合法值回归（None 直通、原样保留不改写）。
    """

    # BillingConfig 六个价格字段 + fx_to_cny（与 field_validator 注册字段一致）
    AMOUNT_FIELDS = (
        "input_price_per_m",
        "output_price_per_m",
        "cache_read_price_per_m",
        "cache_write_price_per_m",
        "encoder_price_per_m",
        "fx_to_cny",
    )

    # ------------------------------------------------------------------
    # 合法值回归：既有合法旧值必须继续通过，且原样保留（不改写）
    # ------------------------------------------------------------------

    @pytest.mark.parametrize("value", ["0", "-0", "12.5", "0.000001", "1e-7", "1e15", "999999999999999", " 12 "])
    def test_billing_accepts_valid_amounts(self, value):
        cfg = BillingConfig(mode="estimate_cost", pricing_unit="llm_tokens", input_price_per_m=value)
        assert cfg.input_price_per_m == value

    def test_billing_accepts_none(self):
        cfg = BillingConfig(mode="usage_only", pricing_unit="llm_tokens")
        assert cfg.input_price_per_m is None
        assert cfg.fx_to_cny is None

    @pytest.mark.parametrize("field", AMOUNT_FIELDS)
    @pytest.mark.parametrize("value", ["12.5", None])
    def test_billing_valid_amounts_all_fields(self, field, value):
        payload = {"mode": "estimate_cost", "pricing_unit": "llm_tokens", field: value}
        cfg = BillingConfig.model_validate(payload)
        assert getattr(cfg, field) == value

    # ------------------------------------------------------------------
    # 非法值拒绝：R05 列出的全部输入域 + 类型防线
    # ------------------------------------------------------------------

    @pytest.mark.parametrize("field", AMOUNT_FIELDS)
    @pytest.mark.parametrize(
        "value",
        [
            "abc",  # 非法字符
            "-5",  # 负数
            "-0.01",  # 负小数
            "NaN",  # 非有限
            "sNaN",  # signaling NaN（参与比较会抛 InvalidOperation）
            "Infinity",
            "-Infinity",  # 负无穷（下游静默绕过预算）
            "+Infinity",
            "1e999999",  # 可解析且有限但超出上界
            "1,000",  # 千分位
            "",  # 空串
            "   ",  # 纯空白
            True,  # 非 str 类型
            12.5,  # 非 str 类型
        ],
    )
    def test_billing_rejects_invalid_amounts(self, field, value):
        payload = {"mode": "estimate_cost", "pricing_unit": "llm_tokens", field: value}
        with pytest.raises(ValidationError) as exc_info:
            BillingConfig.model_validate(payload)
        assert field in str(exc_info.value)

    # ------------------------------------------------------------------
    # UsagePolicyConfig.monthly_cny_limit
    # ------------------------------------------------------------------

    def test_usage_policy_accepts_valid(self):
        assert UsagePolicyConfig(monthly_cny_limit="200.50").monthly_cny_limit == "200.50"
        assert UsagePolicyConfig(monthly_cny_limit=None).monthly_cny_limit is None
        assert UsagePolicyConfig().monthly_cny_limit is None

    @pytest.mark.parametrize(
        "value",
        ["abc", "-5", "NaN", "sNaN", "Infinity", "-Infinity", "1e999999", "1,000", "", "   ", True],
    )
    def test_usage_policy_rejects_invalid(self, value):
        with pytest.raises(ValidationError) as exc_info:
            UsagePolicyConfig(monthly_cny_limit=value)
        assert "monthly_cny_limit" in str(exc_info.value)

    # ------------------------------------------------------------------
    # 真实保存链形态：嵌套 dict 载入与 JSON 往返
    # ------------------------------------------------------------------

    def test_app_config_nested_rejects_invalid_limit(self):
        """嵌套路径（AppConfig.model_validate 真实保存链）拒绝非法月预算。"""
        raw = {"model_management": {"usage_policy": {"monthly_cny_limit": "-5"}}}
        with pytest.raises(ValidationError) as exc_info:
            AppConfig.model_validate(raw)
        assert "monthly_cny_limit" in str(exc_info.value)

    def test_app_config_nested_accepts_legacy_valid_limit(self):
        """旧配置文件中的合法月预算继续可用（向后兼容）。"""
        raw = {"model_management": {"usage_policy": {"monthly_cny_limit": "100"}}}
        cfg = AppConfig.model_validate(raw)
        assert cfg.model_management.usage_policy.monthly_cny_limit == "100"

    def test_model_connection_nested_billing_rejects(self):
        payload = {
            "connection_id": "c1",
            "name": "n",
            "adapter_kind": "litellm_chat",
            "model": "m",
            "billing": {"mode": "estimate_cost", "pricing_unit": "llm_tokens", "input_price_per_m": "abc"},
        }
        with pytest.raises(ValidationError) as exc_info:
            ModelConnectionConfig.model_validate(payload)
        assert "input_price_per_m" in str(exc_info.value)

    def test_dump_roundtrip_preserves_value(self):
        """合法值 JSON 往返不丢精度、二次校验通过。"""
        cfg = BillingConfig(
            mode="estimate_cost",
            pricing_unit="llm_tokens",
            input_price_per_m="12.5",
            fx_to_cny="7.2",
        )
        restored = BillingConfig.model_validate(cfg.model_dump())
        assert restored.input_price_per_m == "12.5"
        assert restored.fx_to_cny == "7.2"


class TestModelConnectionCapabilityFields:
    """P0-5：连接级思考档位与图像能力字段（extra=forbid + 白名单校验）。"""

    @staticmethod
    def _payload(**overrides):
        payload = {
            "connection_id": "c1",
            "name": "n",
            "adapter_kind": "litellm_chat",
            "model": "m",
            "billing": {"mode": "usage_only", "pricing_unit": "llm_tokens"},
        }
        payload.update(overrides)
        return payload

    def test_defaults_are_none(self):
        """旧配置无新键仍可加载，且缺省为 None（未声明，R21 不猜默认）。"""
        cfg = ModelConnectionConfig.model_validate(self._payload())
        assert cfg.thinking is None
        assert cfg.supports_image_input is None
        assert cfg.supports_image_media_types is None

    def test_thinking_and_image_fields_roundtrip(self):
        cfg = ModelConnectionConfig.model_validate(
            self._payload(
                thinking={"effort": "high", "summary": True},
                supports_image_input=True,
                supports_image_media_types=["image/png", "image/jpeg"],
            )
        )
        assert cfg.thinking is not None
        assert cfg.thinking.effort == "high"
        assert cfg.thinking.summary is True
        assert cfg.supports_image_input is True
        assert cfg.supports_image_media_types == ["image/png", "image/jpeg"]
        assert ModelConnectionConfig.model_validate(cfg.model_dump()) == cfg

    def test_invalid_thinking_effort_rejected(self):
        with pytest.raises(ValidationError) as exc_info:
            ModelConnectionConfig.model_validate(self._payload(thinking={"effort": "turbo"}))
        assert "thinking.effort" in str(exc_info.value)

    def test_thinking_unknown_key_rejected(self):
        with pytest.raises(ValidationError) as exc_info:
            ModelConnectionConfig.model_validate(self._payload(thinking={"effort": "high", "budget": 1}))
        assert "budget" in str(exc_info.value)

    def test_invalid_image_media_type_rejected(self):
        with pytest.raises(ValidationError) as exc_info:
            ModelConnectionConfig.model_validate(self._payload(supports_image_media_types=["image/webp"]))
        assert "supports_image_media_types" in str(exc_info.value)
