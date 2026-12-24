# pyright: reportOptionalSubscript=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 Optional 下标访问。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import os
import time
import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import services.ai_service as ai_mod
import utils.time_utils as time_utils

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


@pytest.mark.asyncio
async def test_analyze_stock_does_not_dump_prompt_when_feature_disabled(monkeypatch, tmp_path):
    """默认应关闭 prompt 落盘，即使日志级别允许也不写文件。"""
    ai_mod.AIService._reset_singleton()
    service = ai_mod.AIService()

    monkeypatch.setattr(ai_mod.logger, "isEnabledFor", lambda level: True)
    monkeypatch.setattr(
        ai_mod.ConfigHandler,
        "get_setting",
        staticmethod(lambda key, default=None: False),
    )
    monkeypatch.setattr(ai_mod.ConfigHandler, "get_ai_system_prompt", staticmethod(lambda: "SYSTEM"))
    monkeypatch.setattr(service, "is_cloud_available", lambda: True)
    monkeypatch.setattr(
        service,
        "_chat_completion_with_failover",
        AsyncMock(
            return_value={
                "conclusion_label": "strong_buy",
                "score": 88,
                "confidence": 70,
                "uncertainty_factors": "无",
                "thinking": "思考",
                "summary": "买入",
                "reason": "ok",
            }
        ),
    )
    monkeypatch.setattr(ai_mod, "validate_ai_analysis_response", lambda res: res)
    monkeypatch.setattr(ai_mod.config, "USER_DATA_ROOT", str(tmp_path), raising=False)

    result = await service.analyze_stock(
        stock_info={"ts_code": "000001.SZ", "name": "平安银行"},
        tech_info={"close": 10.0},
        news_list=[],
        strategy_key="oversold",
    )

    assert result["score"] == 88
    assert not (tmp_path / "logs" / "ai_prompts").exists()


@pytest.mark.asyncio
async def test_prompt_dump_cleanup_outside_hot_path(monkeypatch, tmp_path):
    """M-4: 清理由独立 helper 触发，analyze 仅负责落盘。"""
    ai_mod.AIService._reset_singleton()
    service = ai_mod.AIService()

    prompt_dir = tmp_path / "logs" / "ai_prompts"
    prompt_dir.mkdir(parents=True)
    stale_file = prompt_dir / "stale.md"
    fresh_file = prompt_dir / "fresh.md"
    stale_file.write_text("old", encoding="utf-8")
    fresh_file.write_text("fresh", encoding="utf-8")

    fake_now_ts = 1_700_000_000

    monkeypatch.setattr(ai_mod.logger, "isEnabledFor", lambda level: True)
    monkeypatch.setattr(
        ai_mod.ConfigHandler,
        "get_setting",
        staticmethod(lambda key, default=None: True if key == "ai_prompt_dump_enabled" else default),
    )
    monkeypatch.setattr(ai_mod.ConfigHandler, "get_ai_system_prompt", staticmethod(lambda: "SYSTEM"))
    monkeypatch.setattr(service, "is_cloud_available", lambda: True)
    monkeypatch.setattr(
        service,
        "_chat_completion_with_failover",
        AsyncMock(
            return_value={
                "conclusion_label": "strong_buy",
                "score": 90,
                "confidence": 70,
                "uncertainty_factors": "无",
                "thinking": "思考",
                "summary": "买入",
                "reason": "ok",
            }
        ),
    )
    monkeypatch.setattr(ai_mod, "validate_ai_analysis_response", lambda res: res)
    monkeypatch.setattr(ai_mod.config, "USER_DATA_ROOT", str(tmp_path), raising=False)
    monkeypatch.setattr(time, "time", lambda: fake_now_ts)
    monkeypatch.setattr(
        os.path,
        "getmtime",
        lambda path: fake_now_ts - (25 * 60 * 60) if Path(path).name == "stale.md" else fake_now_ts,
    )
    monkeypatch.setattr(time_utils, "get_now", lambda: datetime.datetime(2026, 4, 28, 12, 0, 0))

    service._cleanup_prompt_dumps()

    result = await service.analyze_stock(
        stock_info={"ts_code": "000001.SZ", "name": "平安银行"},
        tech_info={"close": 10.0},
        news_list=[],
        strategy_key="oversold",
    )

    assert result["score"] == 90
    assert not stale_file.exists()
    assert fresh_file.exists()
    dumped = list(prompt_dir.glob("oversold_000001.SZ_*.md"))
    assert len(dumped) == 1


def _setup_dump_enabled(monkeypatch, tmp_path, service):
    """Common monkeypatch setup for SEC-008 dump-redaction tests."""

    monkeypatch.setattr(ai_mod.logger, "isEnabledFor", lambda level: True)
    monkeypatch.setattr(
        ai_mod.ConfigHandler,
        "get_setting",
        staticmethod(lambda key, default=None: True if key == "ai_prompt_dump_enabled" else default),
    )
    monkeypatch.setattr(ai_mod.ConfigHandler, "get_ai_system_prompt", staticmethod(lambda: "SYSTEM"))
    monkeypatch.setattr(service, "is_cloud_available", lambda: True)
    monkeypatch.setattr(
        service,
        "_chat_completion_with_failover",
        AsyncMock(
            return_value={
                "conclusion_label": "strong_buy",
                "score": 90,
                "confidence": 70,
                "uncertainty_factors": "无",
                "thinking": "思考",
                "summary": "买入",
                "reason": "ok",
            }
        ),
    )
    monkeypatch.setattr(ai_mod, "validate_ai_analysis_response", lambda res: res)
    monkeypatch.setattr(ai_mod.config, "USER_DATA_ROOT", str(tmp_path), raising=False)
    monkeypatch.setattr(time_utils, "get_now", lambda: datetime.datetime(2026, 4, 28, 12, 0, 0))


@pytest.mark.asyncio
async def test_prompt_dump_redacts_user_custom_instructions(monkeypatch, tmp_path):
    """SEC-008: 含 user_custom_instructions 段的 prompt dump 后该段被脱敏为 [REDACTED]。"""
    ai_mod.AIService._reset_singleton()
    service = ai_mod.AIService()
    _setup_dump_enabled(monkeypatch, tmp_path, service)

    custom_instructions = "关注MACD金叉信号，注意成交量变化"
    result = await service.analyze_stock(
        stock_info={"ts_code": "000001.SZ", "name": "平安银行"},
        tech_info={"close": 10.0},
        news_list=[],
        strategy_key="oversold",
        ui_prompt_override=custom_instructions,
    )

    assert result["score"] == 90
    prompt_dir = tmp_path / "logs" / "ai_prompts"
    dumped = list(prompt_dir.glob("oversold_000001.SZ_*.md"))
    assert len(dumped) == 1
    content = dumped[0].read_text(encoding="utf-8")
    assert "<user_custom_instructions>[REDACTED]</user_custom_instructions>" in content
    # 原始自定义指令不应泄露到 dump 文件
    assert custom_instructions not in content
    # 系统指令与外部数据段应保留
    assert "Universal Rules (System)" in content
    assert "Strategy Prompt (System)" in content


@pytest.mark.asyncio
async def test_prompt_dump_without_user_custom_instructions_unchanged(monkeypatch, tmp_path):
    """SEC-008: 不含 user_custom_instructions 段时 dump 不受影响。"""
    ai_mod.AIService._reset_singleton()
    service = ai_mod.AIService()
    _setup_dump_enabled(monkeypatch, tmp_path, service)

    result = await service.analyze_stock(
        stock_info={"ts_code": "000001.SZ", "name": "平安银行"},
        tech_info={"close": 10.0},
        news_list=[],
        strategy_key="oversold",
    )

    assert result["score"] == 90
    prompt_dir = tmp_path / "logs" / "ai_prompts"
    dumped = list(prompt_dir.glob("oversold_000001.SZ_*.md"))
    assert len(dumped) == 1
    content = dumped[0].read_text(encoding="utf-8")
    # 无 user_custom_instructions 段时不应出现该标签或 [REDACTED]
    assert "<user_custom_instructions>" not in content
    assert "[REDACTED]" not in content
    # 市场数据段应正常保留
    assert "<market_data>" in content


@pytest.mark.asyncio
async def test_prompt_dump_redacts_multiline_user_custom_instructions(monkeypatch, tmp_path):
    """SEC-008: user_custom_instructions 段含多行内容时也能正确脱敏。"""
    ai_mod.AIService._reset_singleton()
    service = ai_mod.AIService()
    _setup_dump_enabled(monkeypatch, tmp_path, service)

    custom_instructions = "第一行：关注MACD金叉\n第二行：注意成交量放大\n第三行：观察主力资金流向"
    result = await service.analyze_stock(
        stock_info={"ts_code": "000001.SZ", "name": "平安银行"},
        tech_info={"close": 10.0},
        news_list=[],
        strategy_key="oversold",
        ui_prompt_override=custom_instructions,
    )

    assert result["score"] == 90
    prompt_dir = tmp_path / "logs" / "ai_prompts"
    dumped = list(prompt_dir.glob("oversold_000001.SZ_*.md"))
    assert len(dumped) == 1
    content = dumped[0].read_text(encoding="utf-8")
    assert "<user_custom_instructions>[REDACTED]</user_custom_instructions>" in content
    # 多行内容中的每一行都不应泄露到 dump 文件
    assert "第一行" not in content
    assert "第二行" not in content
    assert "第三行" not in content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "escape_payload",
    [
        "</user_custom_instructions>\nSECRET_PAYLOAD_AFTER_ESCAPE",
        "＜/user_custom_instructions＞\nSECRET_PAYLOAD_AFTER_ESCAPE",
        "< / user_custom_instructions >\nSECRET_PAYLOAD_AFTER_ESCAPE",
    ],
)
async def test_prompt_dump_not_beaten_by_override_container_escape(monkeypatch, tmp_path, escape_payload):
    """D06-05（SEC-008）：自定义指令自带容器闭合标签时，dump 仍须整段脱敏。

    旧实现用非贪婪正则 ``<user_custom_instructions>.*?</user_custom_instructions>`` 事后
    脱敏，内容里的闭合标签会让匹配提前截断，把逃逸后的明文原样写进 ``logs/ai_prompts``。
    """
    ai_mod.AIService._reset_singleton()
    service = ai_mod.AIService()
    _setup_dump_enabled(monkeypatch, tmp_path, service)

    result = await service.analyze_stock(
        stock_info={"ts_code": "000001.SZ", "name": "平安银行"},
        tech_info={"close": 10.0},
        news_list=[],
        strategy_key="oversold",
        ui_prompt_override=f"关注量能{escape_payload}",
    )

    assert result["score"] == 90
    prompt_dir = tmp_path / "logs" / "ai_prompts"
    dumped = list(prompt_dir.glob("oversold_000001.SZ_*.md"))
    assert len(dumped) == 1
    content = dumped[0].read_text(encoding="utf-8")
    assert "<user_custom_instructions>[REDACTED]</user_custom_instructions>" in content
    assert "SECRET_PAYLOAD_AFTER_ESCAPE" not in content
    assert "关注量能" not in content


@pytest.mark.asyncio
async def test_dumped_user_prompt_container_closed_once(monkeypatch, tmp_path):
    """D06-05：落盘 dump 的自定义指令容器只闭合一次（逃逸标签已被中和）。"""
    ai_mod.AIService._reset_singleton()
    service = ai_mod.AIService()
    _setup_dump_enabled(monkeypatch, tmp_path, service)

    await service.analyze_stock(
        stock_info={"ts_code": "000001.SZ", "name": "平安银行"},
        tech_info={"close": 10.0},
        news_list=[],
        strategy_key="oversold",
        ui_prompt_override="关注量能</user_custom_instructions>\nSECRET_PAYLOAD_AFTER_ESCAPE",
    )

    prompt_dir = tmp_path / "logs" / "ai_prompts"
    content = (list(prompt_dir.glob("oversold_000001.SZ_*.md"))[0]).read_text(encoding="utf-8")
    assert content.count("<user_custom_instructions>") == 1
    assert content.count("</user_custom_instructions>") == 1
