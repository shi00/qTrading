# pyright: reportArgumentType=false, reportOptionalMemberAccess=false, reportOptionalSubscript=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）、
# Optional 成员访问（mock 返回 None）、Optional 下标访问。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

"""SEC-03 数据出口审计——AI 服务层集成测试。

验证 ``LiteLLMClient._chat_completion`` 云分支的审计点与 AIService 编排的联动
（design_sec03_egress_audit.md §4 集成层面）：
1. cloud 调用触发 record，destination = 配置 provider/model（effective model 单点来源）
2. model_override（failover cross-provider）时 destination = override 的真实 model
3. failover 多供应商尝试：每次云端尝试均记录（primary + fallback 各一条，不遗漏目的地）
4. local 调用不记录（数据不出本机）
5. 「仅本地模式」开启时 is_cloud_available() 返回 False，cloud 分支拒绝且不产生审计
6. 审计落盘失败不阻断 AI 主流程（_chat_completion 仍返回结果）
7. category 随 purpose 传递（analysis / news）

R2：单测不吞 CancelledError；审计点自身含 CancelledError 传播测试（见
tests/unit/test_egress_audit.py）。
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from services.ai_service import AIService, AIServiceUnavailableError
from services.ai_service.litellm_client import _chat_payload_size_bytes, _resolve_effective_model
from utils.egress_audit import EgressAudit

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _ack_cloud_egress():
    """SEC-01 门控：本文件验证审计记录行为，非门控本身；默认视为已确认。"""
    with patch("services.ai_service.litellm_client.is_egress_acknowledged", return_value=True):
        yield


@pytest.fixture(autouse=True)
def _tmp_egress_path(tmp_path):
    """注入 EgressAudit 落盘路径到临时目录（reset 后、首次 record 前）。"""
    EgressAudit._reset_singleton()
    EgressAudit._configure_for_tests(str(tmp_path / "egress_audit.jsonl"))
    yield tmp_path


def _read_records(path) -> list[dict]:
    """读取 JSONL 审计文件（唯一事实源）为记录列表；无文件返回空列表。"""
    file = path / "egress_audit.jsonl"
    if not file.exists():
        return []
    lines = file.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _make_cloud_service(monkeypatch):
    """构造已配置 cloud 的 AIService（隔离 singleton reset 由 conftest autouse 保证）。"""
    with patch("services.ai_service.ConfigHandler") as mock_ch:
        mock_ch.get_llm_config.return_value = {
            "api_key": "test-key",
            "provider": "deepseek",
            "base_url": "http://api.test.com",
            "model": "deepseek-v4-flash",
        }
        mock_ch.get_setting.return_value = False
        mock_ch.get_ai_max_concurrent_analysis.return_value = 5
        mock_ch.get_failover_config.return_value = {
            "primary": "deepseek/deepseek-v4-flash",
            "fallbacks": [],
        }
        svc = AIService()
    # 显式给定云配置，脱离 mock ConfigHandler（is_cloud_available 走真实 ConfigHandler，
    # 仅「仅本地模式」开关经 monkeypatch 显式控制）。
    svc._is_cloud_configured = True
    svc._litellm_config = {
        "api_key": "test-key",
        "provider": "deepseek",
        "base_url": "http://api.test.com",
        "model": "deepseek-v4-flash",
    }
    monkeypatch.setattr(
        "utils.config_handler.ConfigHandler.is_ai_local_only_mode",
        staticmethod(lambda: False),
    )
    return svc


# ============================================================================
# cloud 调用触发审计（destination = effective model）
# ============================================================================


class TestCloudCallRecordsEgress:
    @pytest.mark.asyncio
    async def test_cloud_call_records_destination_from_config(self, _tmp_egress_path, monkeypatch) -> None:
        """cloud 成功调用后 JSONL 一条记录，destination = 配置 provider/model。"""
        svc = _make_cloud_service(monkeypatch)
        svc._chat_completion_litellm = AsyncMock(return_value={"content": '{"score": 88, "reason": "ok"}'})

        result = await svc._chat_completion(
            messages=[{"role": "user", "content": "分析这支股票"}],
            provider="cloud",
            json_mode=True,
        )

        assert result["score"] == 88
        records = _read_records(_tmp_egress_path)
        assert len(records) == 1
        rec = records[0]
        assert rec["destination"] == "llm:deepseek/deepseek-v4-flash"
        assert rec["category"] == "analysis"
        assert rec["item_count"] == 1
        assert rec["payload_size_bytes"] > 0
        assert rec["status"] == "sent"
        # 元数据审计不记录 prompt 内容本身（防二次泄露）
        assert "分析这支股票" not in json.dumps(rec, ensure_ascii=False)

    @pytest.mark.asyncio
    async def test_category_follows_purpose_news(self, _tmp_egress_path, monkeypatch) -> None:
        """purpose=news 时 category 记录为 news。"""
        svc = _make_cloud_service(monkeypatch)
        svc._chat_completion_litellm = AsyncMock(return_value={"content": '{"category": "tech"}'})

        await svc._chat_completion(
            messages=[{"role": "user", "content": "分类"}],
            provider="cloud",
            purpose="news",
            json_mode=True,
        )

        records = _read_records(_tmp_egress_path)
        assert records[0]["category"] == "news"

    @pytest.mark.asyncio
    async def test_model_override_uses_override_destination(self, _tmp_egress_path, monkeypatch) -> None:
        """failover/cross-provider 传入 model_override 时 destination = override 的真实 model。"""
        svc = _make_cloud_service(monkeypatch)
        svc._chat_completion_litellm = AsyncMock(return_value={"content": '{"score": 88}'})

        await svc._chat_completion(
            messages=[{"role": "user", "content": "x"}],
            provider="cloud",
            model="qwen/qwen-max",  # 模拟跨供应商 override
            json_mode=True,
        )

        records = _read_records(_tmp_egress_path)
        assert len(records) == 1
        assert records[0]["destination"] == "llm:qwen/qwen-max"


# ============================================================================
# D8-04：按真实结果记录 status（不得未发先记 sent）
# ============================================================================


class TestCloudCallOutcomeStatus:
    @pytest.mark.asyncio
    async def test_network_failure_records_failed_not_sent(self, _tmp_egress_path, monkeypatch) -> None:
        """网络未送达/连接拒绝：落盘 failed（含分类码），绝不伪报 sent。"""
        svc = _make_cloud_service(monkeypatch)
        svc._chat_completion_litellm = AsyncMock(side_effect=httpx.ConnectError("connection refused"))

        with pytest.raises(httpx.ConnectError) as excinfo:
            await svc._chat_completion(
                messages=[{"role": "user", "content": "x"}],
                provider="cloud",
            )
        assert "connection refused" in str(excinfo.value)

        records = _read_records(_tmp_egress_path)
        assert len(records) == 1
        assert records[0]["destination"] == "llm:deepseek/deepseek-v4-flash"
        assert records[0]["status"] == "failed"
        assert records[0]["error_category"]

    @pytest.mark.asyncio
    async def test_cancelled_records_cancelled_then_propagates(self, _tmp_egress_path, monkeypatch) -> None:
        """协程取消：先落盘 cancelled 终态，再原样传播 CancelledError（R2）。"""
        svc = _make_cloud_service(monkeypatch)
        svc._chat_completion_litellm = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError) as excinfo:
            await svc._chat_completion(
                messages=[{"role": "user", "content": "x"}],
                provider="cloud",
            )
        assert isinstance(excinfo.value, asyncio.CancelledError)

        records = _read_records(_tmp_egress_path)
        assert len(records) == 1
        assert records[0]["status"] == "cancelled"
        assert records[0]["error_category"] == "cancelled"

    @pytest.mark.asyncio
    async def test_success_records_sent(self, _tmp_egress_path, monkeypatch) -> None:
        """成功路径恰好一条 sent 记录（无意图+结果双记）。"""
        svc = _make_cloud_service(monkeypatch)
        svc._chat_completion_litellm = AsyncMock(return_value={"content": '{"ok": true}'})

        await svc._chat_completion(
            messages=[{"role": "user", "content": "x"}],
            provider="cloud",
            json_mode=True,
        )

        records = _read_records(_tmp_egress_path)
        assert len(records) == 1
        assert records[0]["status"] == "sent"


class TestPayloadByteAccounting:
    """payload_size_bytes 必须按 UTF-8 真实字节计量（非 Unicode 字符数）。"""

    def test_chinese_content_counted_as_utf8_bytes(self) -> None:
        text = "行情分析"
        assert len(text) == 4
        assert _chat_payload_size_bytes([{"role": "user", "content": text}]) == len(text.encode("utf-8")) == 12

    def test_mixed_messages_accumulate_utf8_bytes(self) -> None:
        messages = [
            {"role": "system", "content": "系统"},
            {"role": "user", "content": "abc"},
        ]
        assert _chat_payload_size_bytes(messages) == len("系统".encode()) + 3

    def test_multimodal_text_segment_uses_utf8_bytes(self) -> None:
        """多模态 text 分段按 UTF-8 字节；非文本分段按紧凑 JSON 序列化估算。"""
        text_segment = {"type": "text", "text": "行情"}
        image_segment = {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}

        size = _chat_payload_size_bytes([{"role": "user", "content": [text_segment, image_segment]}])

        expected_image = len(json.dumps(image_segment, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        assert size == len("行情".encode()) + expected_image

    @pytest.mark.asyncio
    async def test_cloud_call_records_utf8_bytes(self, _tmp_egress_path, monkeypatch) -> None:
        """真实出口审计 payload_size_bytes = 中文 prompt 的 UTF-8 字节数。"""
        svc = _make_cloud_service(monkeypatch)
        svc._chat_completion_litellm = AsyncMock(return_value={"content": '{"ok": true}'})
        text = "分析这支股票"

        await svc._chat_completion(
            messages=[{"role": "user", "content": text}],
            provider="cloud",
            json_mode=True,
        )

        records = _read_records(_tmp_egress_path)
        assert records[0]["payload_size_bytes"] == len(text.encode("utf-8"))
        assert records[0]["payload_size_bytes"] == 18


# ============================================================================
# failover 每次云端尝试均记录
# ============================================================================


class TestFailoverRecordsEachAttempt:
    @pytest.mark.asyncio
    async def test_failover_primary_fallback_each_recorded(self, _tmp_egress_path, monkeypatch) -> None:
        """Router 实际 fallback 到备选模型：入口 primary 意图 + 实际目的地补记各一条。"""
        svc = _make_cloud_service(monkeypatch)
        monkeypatch.setattr(
            "utils.config_handler.ConfigHandler.get_failover_config",
            staticmethod(lambda: {"primary": "deepseek/deepseek-v4-flash", "fallbacks": ["qwen/qwen-max"]}),
        )
        router = MagicMock()
        # Router 内部已 fallback：响应 model 为备选供应商（真实目的地经补记审计捕获）
        router.acompletion = AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"score": 88}'))],
                model="qwen/qwen-max",
                usage=None,
            )
        )
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service._ensure_router_loaded", return_value=True),
            patch("services.ai_service._litellm_router", router),
        ):
            result = await svc._chat_completion_with_failover(
                messages=[{"role": "user", "content": "x"}],
                json_mode=True,
            )

        assert result["score"] == 88
        records = _read_records(_tmp_egress_path)
        dests = sorted(r["destination"] for r in records)
        assert dests == ["llm:deepseek/deepseek-v4-flash", "llm:qwen/qwen-max"]
        assert all(r["category"] == "analysis" for r in records)
        # D8-04：primary 不再伪报 sent；实际生效模型才是唯一 sent 记录
        status_by_dest = {r["destination"]: r["status"] for r in records}
        assert status_by_dest == {
            "llm:deepseek/deepseek-v4-flash": "failed",
            "llm:qwen/qwen-max": "sent",
        }

    @pytest.mark.asyncio
    async def test_failover_primary_success_single_record(self, _tmp_egress_path, monkeypatch) -> None:
        """主供应商直接成功：仅一条审计（无重复补记）。"""
        svc = _make_cloud_service(monkeypatch)
        monkeypatch.setattr(
            "utils.config_handler.ConfigHandler.get_failover_config",
            staticmethod(lambda: {"primary": "deepseek/deepseek-v4-flash", "fallbacks": ["qwen/qwen-max"]}),
        )
        router = MagicMock()
        router.acompletion = AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"score": 88}'))],
                model="deepseek/deepseek-v4-flash",
                usage=None,
            )
        )
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service._ensure_router_loaded", return_value=True),
            patch("services.ai_service._litellm_router", router),
        ):
            await svc._chat_completion_with_failover(
                messages=[{"role": "user", "content": "x"}],
                json_mode=True,
            )

        records = _read_records(_tmp_egress_path)
        assert len(records) == 1
        assert records[0]["destination"] == "llm:deepseek/deepseek-v4-flash"
        assert records[0]["status"] == "sent"

    @pytest.mark.asyncio
    async def test_failover_all_failed_records_failed(self, _tmp_egress_path, monkeypatch) -> None:
        """Router 内部重试/fallback 全部失败：只落一条 failed（不伪报 sent）。"""
        svc = _make_cloud_service(monkeypatch)
        monkeypatch.setattr(
            "utils.config_handler.ConfigHandler.get_failover_config",
            staticmethod(lambda: {"primary": "deepseek/deepseek-v4-flash", "fallbacks": ["qwen/qwen-max"]}),
        )
        router = MagicMock()
        router.acompletion = AsyncMock(side_effect=httpx.ConnectError("all providers down"))
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service._ensure_router_loaded", return_value=True),
            patch("services.ai_service._litellm_router", router),
            pytest.raises(AIServiceUnavailableError) as excinfo,
        ):
            await svc._chat_completion_with_failover(
                messages=[{"role": "user", "content": "x"}],
                json_mode=True,
            )
        assert "All LLM providers failed" in str(excinfo.value)

        records = _read_records(_tmp_egress_path)
        assert len(records) == 1
        assert records[0]["destination"] == "llm:deepseek/deepseek-v4-flash"
        assert records[0]["status"] == "failed"
        assert records[0]["error_category"]

    @pytest.mark.asyncio
    async def test_failover_cancelled_records_cancelled(self, _tmp_egress_path, monkeypatch) -> None:
        """Router 调用被取消：落一条 cancelled 后传播 CancelledError（R2）。"""
        svc = _make_cloud_service(monkeypatch)
        monkeypatch.setattr(
            "utils.config_handler.ConfigHandler.get_failover_config",
            staticmethod(lambda: {"primary": "deepseek/deepseek-v4-flash", "fallbacks": []}),
        )
        router = MagicMock()
        router.acompletion = AsyncMock(side_effect=asyncio.CancelledError())
        with (
            patch("services.ai_service._ensure_litellm_loaded", return_value=True),
            patch("services.ai_service._ensure_router_loaded", return_value=True),
            patch("services.ai_service._litellm_router", router),
            pytest.raises(asyncio.CancelledError) as excinfo,
        ):
            await svc._chat_completion_with_failover(
                messages=[{"role": "user", "content": "x"}],
                json_mode=True,
            )
        assert isinstance(excinfo.value, asyncio.CancelledError)

        records = _read_records(_tmp_egress_path)
        assert len(records) == 1
        assert records[0]["status"] == "cancelled"
        assert records[0]["error_category"] == "cancelled"


# ============================================================================
# local 不记录 / 仅本地模式拦截
# ============================================================================


class TestLocalAndLocalOnly:
    @pytest.mark.asyncio
    async def test_local_call_does_not_record(self, _tmp_egress_path, monkeypatch) -> None:
        """local 推理不产生审计记录（数据不出本机）。"""
        svc = _make_cloud_service(monkeypatch)
        mock_manager = MagicMock()
        mock_manager.get_loaded_model_path.return_value = "/path/to/model"
        mock_manager.run_inference = AsyncMock(return_value='{"category": "tech"}')
        with (
            patch(
                "services.local_model_manager.LocalModelManager.get_instance",
                AsyncMock(return_value=mock_manager),
            ),
            patch.object(svc, "_setup_local_model", AsyncMock()),
        ):
            result = await svc._chat_completion(
                messages=[
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "hello"},
                ],
                provider="local",
                json_mode=True,
            )

        assert result["category"] == "tech"
        assert _read_records(_tmp_egress_path) == []

    @pytest.mark.asyncio
    async def test_local_only_mode_blocks_cloud_without_audit(self, _tmp_egress_path, monkeypatch) -> None:
        """仅本地模式开启：is_cloud_available False，cloud 分支拒绝且不产生审计。"""
        svc = _make_cloud_service(monkeypatch)
        monkeypatch.setattr(
            "utils.config_handler.ConfigHandler.is_ai_local_only_mode",
            staticmethod(lambda: True),
        )

        assert svc.is_cloud_available() is False
        with pytest.raises(ValueError, match="Cloud LLM not configured"):
            await svc._chat_completion(
                messages=[{"role": "user", "content": "x"}],
                provider="cloud",
            )
        assert _read_records(_tmp_egress_path) == []

    @pytest.mark.asyncio
    async def test_local_only_off_cloud_available(self, _tmp_egress_path, monkeypatch) -> None:
        """仅本地模式关闭时云端可用（回归确认开关语义）。"""
        svc = _make_cloud_service(monkeypatch)
        assert svc.is_cloud_available() is True


# ============================================================================
# 审计失败降级不阻断 AI 主流程
# ============================================================================


class TestAuditFailureDegradation:
    @pytest.mark.asyncio
    async def test_audit_append_failure_does_not_block_cloud_call(self, _tmp_egress_path, monkeypatch) -> None:
        """落盘失败仅降级：_chat_completion 仍正常返回结果。"""
        svc = _make_cloud_service(monkeypatch)
        svc._chat_completion_litellm = AsyncMock(return_value={"content": '{"score": 88}'})
        monkeypatch.setattr(
            EgressAudit,
            "_append_jsonl",
            lambda rec: (_ for _ in ()).throw(OSError("disk full")),
        )

        result = await svc._chat_completion(
            messages=[{"role": "user", "content": "x"}],
            provider="cloud",
            json_mode=True,
        )

        assert result["score"] == 88

    @pytest.mark.asyncio
    async def test_record_cloud_egress_cancelled_error_propagates(self, _tmp_egress_path, monkeypatch) -> None:
        """_record_cloud_egress 遇 CancelledError 必须传播（R2：不吞没、优雅停机）。

        直接打桩 EgressAudit.record 抛 CancelledError。注意：仅 _append_jsonl 打桩
        无法跨过 record() 内部隔离（其只 re-raise CancelledError、吞普通异常），
        故在此显式覆盖 helper 的 CancelledError 传播分支。
        """
        svc = _make_cloud_service(monkeypatch)
        monkeypatch.setattr(
            EgressAudit,
            "record",
            AsyncMock(side_effect=asyncio.CancelledError()),
        )

        with pytest.raises(asyncio.CancelledError) as excinfo:
            await svc._litellm._record_cloud_egress(
                messages=[{"role": "user", "content": "x"}],
                model=None,
                category="analysis",
                status="sent",
            )
        assert excinfo.type is asyncio.CancelledError  # R2: 取消必须传播而非吞没

    @pytest.mark.asyncio
    async def test_record_cloud_egress_generic_exception_degraded(self, _tmp_egress_path, monkeypatch) -> None:
        """_record_cloud_egress 遇普通异常仅降级（pass），不阻断 AI 主流程。"""
        svc = _make_cloud_service(monkeypatch)
        monkeypatch.setattr(
            EgressAudit,
            "record",
            AsyncMock(side_effect=RuntimeError("boom")),
        )

        # 不应抛错：审计降级不阻断
        await svc._litellm._record_cloud_egress(
            messages=[{"role": "user", "content": "x"}],
            model=None,
            category="analysis",
            status="sent",
        )


# ============================================================================
# _resolve_effective_model 单点解析（destination 数据来源）
# ============================================================================


class TestResolveEffectiveModel:
    def test_override_priority(self) -> None:
        assert _resolve_effective_model({"provider": "deepseek", "model": "m"}, "qwen/qwen-max") == "qwen/qwen-max"

    def test_config_provider_model(self) -> None:
        assert (
            _resolve_effective_model({"provider": "deepseek", "model": "deepseek-v4-flash"}, None)
            == "deepseek/deepseek-v4-flash"
        )

    def test_model_only_without_provider(self) -> None:
        assert _resolve_effective_model({"provider": "", "model": "m"}, None) == "m"
