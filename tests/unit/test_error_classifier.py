# pyright: reportArgumentType=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 参数类型不兼容（替身类/Optional/dict 替代）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import json
import logging
import sys
import threading
from unittest.mock import patch

import pytest

from core.errors import AIPolicyNotAcknowledgedError, AppError, ErrorInfo
from core.i18n import Message
from utils.error_classifier import (
    classify_error,
    classify_severity,
    get_error_message,
    get_error_message_key,
    log_classified,
)
from utils.time_utils import get_now

pytestmark = pytest.mark.unit


class TestClassifyErrorTokenContext:
    def test_invalid_token(self):
        result = classify_error(Exception("invalid token not set"), context="token")
        assert result["code"] == "invalid"
        assert result["message_key"] == "wizard_err_token_invalid"

    def test_token_timeout(self):
        result = classify_error(Exception("request timed out"), context="token")
        assert result["code"] == "timeout"
        assert result["message_key"] == "wizard_err_token_timeout"

    def test_token_network(self):
        result = classify_error(Exception("connection refused"), context="token")
        assert result["code"] == "network"
        assert result["message_key"] == "wizard_err_token_network"

    def test_token_server_chinese(self):
        result = classify_error(Exception("抱歉，每分钟限制"), context="token")
        assert result["code"] == "server"
        assert result["message_key"] == "wizard_err_token_server"

    def test_token_unknown_falls_back_to_invalid(self):
        result = classify_error(Exception("something unexpected"), context="token")
        assert result["code"] == "invalid"
        assert result["message_key"] == "wizard_err_token_invalid"

    def test_token_http_403(self):
        result = classify_error(Exception("403 forbidden: api error"), context="token")
        assert result["code"] == "invalid"
        assert result["message_key"] == "wizard_err_token_invalid"

    def test_token_http_401(self):
        result = classify_error(Exception("401 unauthorized"), context="token")
        assert result["code"] == "invalid"
        assert result["message_key"] == "wizard_err_token_invalid"

    def test_token_chinese_auth_error(self):
        result = classify_error(Exception("权限不足，请检查token"), context="token")
        assert result["code"] == "invalid"
        assert result["message_key"] == "wizard_err_token_invalid"

    def test_token_unauthorized_keyword(self):
        result = classify_error(Exception("unauthorized access"), context="token")
        assert result["code"] == "invalid"
        assert result["message_key"] == "wizard_err_token_invalid"


class TestClassifyErrorLLMContext:
    def test_auth_failed_401(self):
        result = classify_error(Exception("401 unauthorized"), context="llm")
        assert result["code"] == "auth_failed"
        assert result["message_key"] == "llm_err_auth_failed"

    def test_forbidden_403(self):
        result = classify_error(Exception("403 forbidden"), context="llm")
        assert result["code"] == "forbidden"
        assert result["message_key"] == "llm_err_forbidden"

    def test_not_found_404(self):
        result = classify_error(Exception("404 not found"), context="llm")
        assert result["code"] == "not_found"
        assert result["message_key"] == "llm_err_not_found"

    def test_rate_limit_429(self):
        result = classify_error(Exception("429 too many requests"), context="llm")
        assert result["code"] == "rate_limit"
        assert result["message_key"] == "llm_err_rate_limit"

    def test_server_error_500(self):
        result = classify_error(Exception("502 bad gateway"), context="llm")
        assert result["code"] == "server_error"
        assert result["message_key"] == "llm_err_server"

    def test_timeout(self):
        result = classify_error(Exception("request timed out"), context="llm")
        assert result["code"] == "timeout"
        assert result["message_key"] == "llm_err_timeout"

    def test_network(self):
        result = classify_error(Exception("connection refused"), context="llm")
        assert result["code"] == "network"
        assert result["message_key"] == "llm_err_network"

    def test_dns(self):
        result = classify_error(Exception("getaddrinfo failed"), context="llm")
        assert result["code"] == "dns"
        assert result["message_key"] == "llm_err_dns"

    def test_ssl(self):
        result = classify_error(Exception("ssl certificate verify failed"), context="llm")
        assert result["code"] == "ssl"
        assert result["message_key"] == "llm_err_ssl"

    def test_model_not_found(self):
        result = classify_error(Exception("model unsupported in api"), context="llm")
        assert result["code"] == "model_not_found"
        assert result["message_key"] == "llm_err_model_not_found"

    def test_unknown(self):
        result = classify_error(Exception("something weird"), context="llm")
        assert result["code"] == "unknown"
        assert result["message_key"] == "llm_err_unknown"

    def test_should_retry_field_for_permanent_errors(self):
        result = classify_error(Exception("401 unauthorized"), context="llm")
        assert result["code"] == "auth_failed"
        assert result.get("should_retry") is False

    def test_should_retry_field_for_transient_errors(self):
        result = classify_error(Exception("429 too many requests"), context="llm")
        assert result["code"] == "rate_limit"
        assert result.get("should_retry") is True

    def test_content_policy_violation(self):
        result = classify_error(Exception("content policy violation"), context="llm")
        assert result["code"] == "content_policy"
        assert result.get("should_retry") is False

    def test_insufficient_quota(self):
        result = classify_error(Exception("insufficient_quota error"), context="llm")
        assert result["code"] == "insufficient_quota"
        assert result.get("should_retry") is False

    def test_httpx_timeout_exception(self):
        import httpx

        result = classify_error(httpx.TimeoutException(""), context="llm")
        assert result["code"] == "timeout"
        assert result.get("should_retry") is True

    def test_httpx_connect_error(self):
        import httpx

        result = classify_error(httpx.ConnectError(""), context="llm")
        assert result["code"] == "network"
        assert result.get("should_retry") is True

    def test_stdlib_timeout_error_empty_string(self):
        result = classify_error(TimeoutError(""), context="llm")
        assert result["code"] == "timeout"
        assert result.get("should_retry") is True

    def test_stdlib_connection_error_empty_string(self):
        result = classify_error(ConnectionError(""), context="llm")
        assert result["code"] == "network"
        assert result.get("should_retry") is True

    def test_litellm_internal_server_error(self):
        try:
            from litellm.exceptions import InternalServerError

            result = classify_error(
                InternalServerError("500 internal server error", model="m", llm_provider="p"), context="llm"
            )
            assert result["code"] == "server_error"
            assert result.get("should_retry") is True
        except ImportError:
            pass

    def test_litellm_api_connection_error(self):
        try:
            from litellm.exceptions import APIConnectionError

            result = classify_error(APIConnectionError("connection failed", model="m", llm_provider="p"), context="llm")
            assert result["code"] == "network"
            assert result.get("should_retry") is True
        except ImportError:
            pass


class TestClassifyErrorLLMLocalFileErrors:
    """D01-12：llm 上下文的本地文件/权限异常不得落入 OSError → network 可重试分支。

    ``FileNotFoundError`` / ``PermissionError`` 都是 ``OSError`` 子类，旧实现由
    ``isinstance(e, (ConnectionError, OSError))`` 先命中，被当成瞬态网络错误并置
    ``should_retry=True``，诱发无效重试与 failover。
    """

    def test_file_not_found_is_permanent_not_network(self):
        result = classify_error(FileNotFoundError("local model file missing"), context="llm")
        assert result["code"] == "file_not_found"
        assert result["message_key"] == "common_err_file_not_found"
        assert result["should_retry"] is False

    def test_permission_error_is_permanent_not_network(self):
        result = classify_error(PermissionError("access denied"), context="llm")
        assert result["code"] == "permission"
        assert result["message_key"] == "common_err_permission"
        assert result["should_retry"] is False

    def test_non_file_oserror_still_network_retryable(self):
        """回归护栏：普通 OSError 仍按瞬态网络错误处理，新分支不得扩大拦截范围。"""
        result = classify_error(OSError("temporary failure in name resolution"), context="llm")
        assert result["code"] == "network"
        assert result["should_retry"] is True

    def test_other_contexts_unaffected(self):
        """拦截范围限定 llm：general / db 的既有映射（含是否带 should_retry）保持不变。"""
        general = classify_error(FileNotFoundError("no such file"), context="general")
        assert general == {"code": "file_not_found", "message_key": "common_err_file_not_found"}
        db = classify_error(PermissionError("permission denied"), context="db")
        assert db["code"] == "unknown"
        assert "should_retry" not in db


class TestClassifyErrorLLMEventLoopGuard:
    """F-05/R16：事件循环线程中 litellm 未加载完成时不得同步导入重库。"""

    @pytest.mark.asyncio
    async def test_event_loop_without_litellm_skips_import(self, monkeypatch):
        import utils.error_classifier as ec

        # R7：用 monkeypatch 隔离模块级全局标志与 sys.modules，测试结束自动恢复。
        monkeypatch.setattr(ec, "_LITELLM_IMPORT_ATTEMPTED", False)
        monkeypatch.setattr(ec, "_LITELLM_AVAILABLE", False)
        monkeypatch.delitem(sys.modules, "litellm", raising=False)

        result = ec.classify_error(TimeoutError("request timed out"), context="llm")

        assert result["code"] == "timeout"
        assert result["message_key"] == "llm_err_timeout"
        assert result["should_retry"] is True
        assert "litellm" not in sys.modules, "事件循环线程内不得触发 litellm 同步导入"
        assert ec._LITELLM_IMPORT_ATTEMPTED is False, "被守卫拦截时不得置导入尝试标志"


class TestClassifyErrorLiteLLMHighFrequencyExceptions:
    """P0-4：补全 6 个高频 litellm 异常的结构化分类（子类分支先于 BadRequestError）。"""

    @staticmethod
    def _response(status_code: int) -> object:
        import httpx

        return httpx.Response(status_code, request=httpx.Request("POST", "https://example.test"))

    def test_timeout_maps_to_timeout_not_network(self):
        """litellm.Timeout 是 APIConnectionError 子类，须先命中 timeout 分支。"""
        from litellm.exceptions import Timeout

        result = classify_error(Timeout("timed out", model="m", llm_provider="p"), context="llm")

        assert result["code"] == "timeout"
        assert result["message_key"] == "llm_err_timeout"
        assert result["should_retry"] is True

    def test_bad_gateway_maps_to_server_error(self):
        from litellm.exceptions import BadGatewayError

        result = classify_error(
            BadGatewayError("bad gateway", llm_provider="openai", model="m", response=self._response(502)),
            context="llm",
        )

        assert result["code"] == "server_error"
        assert result["message_key"] == "llm_err_server"
        assert result["should_retry"] is True

    def test_unsupported_params_maps_to_provider_params_rejected(self):
        from litellm.exceptions import UnsupportedParamsError

        result = classify_error(
            UnsupportedParamsError("unsupported param", llm_provider="openai", model="m"), context="llm"
        )

        assert result["code"] == "provider_params_rejected"
        assert result["message_key"] == "llm_err_params_rejected"
        assert result["should_retry"] is False

    def test_unprocessable_entity_maps_to_provider_params_rejected(self):
        from litellm.exceptions import UnprocessableEntityError

        result = classify_error(
            UnprocessableEntityError("unprocessable", model="m", llm_provider="openai", response=self._response(422)),
            context="llm",
        )

        assert result["code"] == "provider_params_rejected"
        assert result["message_key"] == "llm_err_params_rejected"
        assert result["should_retry"] is False

    def test_bad_request_maps_to_bad_request(self):
        from litellm.exceptions import BadRequestError

        result = classify_error(
            BadRequestError("bad request", model="m", llm_provider="openai", response=self._response(400)),
            context="llm",
        )

        assert result["code"] == "bad_request"
        assert result["message_key"] == "llm_err_bad_request"
        assert result["should_retry"] is False

    def test_json_schema_validation_maps_to_invalid_output(self):
        from litellm.exceptions import JSONSchemaValidationError

        result = classify_error(
            JSONSchemaValidationError("m", "openai", raw_response="{}", schema="{}"),
            context="llm",
        )

        assert result["code"] == "invalid_output"
        assert result["message_key"] == "llm_err_invalid_output"
        assert result["should_retry"] is False


class TestClassifyErrorStatusCodeBoundary:
    """状态码须按词边界匹配，不得命中 request_id UUID 等长数字串中的数字。

    回归场景（CI E2E test_ai_brain_test_connection 失败）：DeepSeek 认证失败异常
    经 litellm 包装为 BadRequestError 后，message 含 ``request_id: 85d7a8c7-d075-404e-...``。
    裸 ``"404" in error_str`` 命中该 UUID 子串，使 401 认证失败被误分类为 not_found，
    用户看到"API 地址不存在，请检查 Base URL"而非连接失败提示。
    """

    # 真实 CI app 日志中的异常形态（仅 request_id 随机）
    _REAL_AUTH_FAILED_MSG = (
        "litellm.BadRequestError: DeepseekException - "
        '{"error":{"message":"Authentication Fails, Your api key: ****-key is invalid '
        '(request_id: 85d7a8c7-d075-404e-9f5c-b4cbfd7ecb73)"}} LiteLLM Retried: 2 times'
    )

    def test_real_ci_auth_failure_falls_back_to_llm_err_unknown(self):
        """真实异常应落 unknown 兜底，不得伪装成 not_found 等其他具体错误。"""
        result = classify_error(Exception(self._REAL_AUTH_FAILED_MSG), context="llm")
        assert result["code"] == "unknown"
        assert result["message_key"] == "llm_err_unknown"

    @pytest.mark.parametrize(
        ("request_id", "misclassified_code"),
        [
            ("85d7a8c7-d075-404e-9f5c-b4cbfd7ecb73", "not_found"),  # 含 "404" 子串
            ("1a2b-502c-3d4e-5f60-7a8b9c0d1e2f", "server_error"),  # 含 "502" 子串
            ("1a2b-429f-3d4e-5f60-7a8b9c0d1e2f", "rate_limit"),  # 含 "429" 子串
            ("1a2b-401c-3d4e-5f60-7a8b9c0d1e2f", "auth_failed"),  # 含 "401" 子串
        ],
    )
    def test_request_id_uuid_digits_not_read_as_status_code(self, request_id, misclassified_code):
        result = classify_error(Exception(f"api error (request_id: {request_id})"), context="llm")
        assert result["code"] != misclassified_code, f"UUID 中的数字不得被识别为 {misclassified_code}: {request_id}"

    def test_general_context_ignores_digits_inside_longer_number(self):
        # "15003" 含 "500" 子串，裸匹配会误判为 server
        result = classify_error(Exception("upstream failed, port 15003 unreachable"), context="general")
        assert result["code"] == "unknown"
        assert result["message_key"] == "common_err_unknown"

    def test_sync_context_ignores_digits_inside_request_id(self):
        # "4020" 含 "402" 子串，裸匹配会误判为 insufficient_quota
        result = classify_error(Exception("api rejected, request_id 1111-4020-abcd"), context="sync")
        assert result["code"] == "unknown"
        assert result["message_key"] == "common_op_fail"

    @pytest.mark.parametrize(
        ("error_str", "code", "expected"),
        [
            ("error code: 404", "404", True),  # 前后为空格/边界 → 命中
            ("status_code=403", "403", True),  # 前后为 "="/结尾 → 命中
            ("接口返回404错误", "404", True),  # 紧邻中文仍须命中（不得用 Unicode 词边界收窄）
            ("request_id: d075-404e-9f5c", "404", False),  # 后接字母 → 不命中
            ("port 15003 closed", "500", False),  # 前接数字 → 不命中
        ],
    )
    def test_has_status_code_boundary_semantics(self, error_str, code, expected):
        from utils.error_classifier import _has_status_code

        assert _has_status_code(error_str, code) is expected


class TestClassifyErrorDBContext:
    def test_value_error_format(self):
        result = classify_error(ValueError("bad format"), context="db")
        assert result["code"] == "format"
        assert result["message_key"] == "db_err_format"
        assert result["format_args"] == {"error": "bad format"}

    def test_auth_password(self):
        result = classify_error(Exception("authentication failed for password"), context="db")
        assert result["code"] == "auth"
        assert result["message_key"] == "db_err_auth"

    def test_timeout(self):
        result = classify_error(Exception("timeout waiting for db"), context="db")
        assert result["code"] == "timeout"
        assert result["message_key"] == "db_err_timeout"

    def test_refused(self):
        result = classify_error(Exception("connection refused"), context="db")
        assert result["code"] == "refused"
        assert result["message_key"] == "db_err_refused"

    def test_unknown(self):
        result = classify_error(Exception("unexpected db error"), context="db")
        assert result["code"] == "unknown"
        assert result["message_key"] == "db_err_unknown"

    def test_orphaned_revision(self):
        result = classify_error(Exception("Can't locate revision identified by '0004'"), context="db")
        assert result["code"] == "orphaned_revision"
        assert result["message_key"] == "db_err_orphaned_revision"
        assert result["format_args"] == {"error": "Can't locate revision identified by '0004'"}

    # P3-M5-ClassifyError-System-Gap: 扩展 interrupted code 识别 asyncpg/SQLAlchemy
    # 连接断开异常字符串（原 base_dao.py 手写字符串匹配移除）
    def test_interrupted_no_active_connection(self):
        result = classify_error(Exception("no active connection"), context="db")
        assert result["code"] == "interrupted"
        assert result["message_key"] == "db_err_interrupted"

    def test_interrupted_database_is_closed(self):
        result = classify_error(Exception("database is closed"), context="db")
        assert result["code"] == "interrupted"
        assert result["message_key"] == "db_err_interrupted"

    def test_interrupted_connection_does_not_exist(self):
        result = classify_error(Exception("ConnectionDoesNotExistError"), context="db")
        assert result["code"] == "interrupted"
        assert result["message_key"] == "db_err_interrupted"

    def test_interrupted_closed_in_middle(self):
        result = classify_error(Exception("closed in the middle of operation"), context="db")
        assert result["code"] == "interrupted"
        assert result["message_key"] == "db_err_interrupted"

    # P3-M5-ClassifyError-System-Gap: 扩展 not_found code 识别 "no such table"
    def test_not_found_no_such_table(self):
        result = classify_error(Exception("no such table: stock_basic"), context="db")
        assert result["code"] == "not_found"

    def test_embedded_postgres_sidecar_not_found(self):
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        exc = EmbeddedPostgresStartError("sidecar binary not found: sidecars\\qtrading-pg-sidecar.exe")
        result = classify_error(exc, context="db")
        assert result["code"] == "sidecar_not_found"
        assert result["message_key"] == "db_err_sidecar_not_found"
        assert result["format_args"]["path"] == "sidecars\\qtrading-pg-sidecar.exe"

    def test_embedded_postgres_sidecar_not_executable(self):
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        exc = EmbeddedPostgresStartError("sidecar binary not executable: sidecars\\qtrading-pg-sidecar.exe")
        result = classify_error(exc, context="db")
        assert result["code"] == "sidecar_not_executable"
        assert result["message_key"] == "db_err_sidecar_not_executable"
        assert result["format_args"]["path"] == "sidecars\\qtrading-pg-sidecar.exe"

    def test_embedded_postgres_sha256_mismatch(self):
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        exc = EmbeddedPostgresStartError("sidecar binary sha256 mismatch")
        result = classify_error(exc, context="db")
        assert result["code"] == "sha256_mismatch"
        assert result["message_key"] == "db_err_sidecar_sha256_mismatch"

    def test_embedded_postgres_exit_codes(self):
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        assert (
            classify_error(EmbeddedPostgresStartError("initdb failed (exit=11)"), context="db")["code"]
            == "initdb_failed"
        )
        preflight = classify_error(EmbeddedPostgresStartError("resource preflight failed (exit=15)"), context="db")
        assert preflight["code"] == "preflight_failed"
        assert preflight["message_key"] == "db_err_embedded_preflight_failed"
        assert (
            classify_error(EmbeddedPostgresStartError("password error (exit=16)"), context="db")["code"]
            == "password_error"
        )
        assert (
            classify_error(EmbeddedPostgresStartError("qTrading already running (exit=50)"), context="db")["code"]
            == "already_running"
        )
        assert (
            classify_error(EmbeddedPostgresStartError("sidecar crashed (exit=60)"), context="db")["code"] == "crashed"
        )

    def test_embedded_postgres_fallback_no_format_args(self):
        """fallback 分支（无已知关键词）不应传 format_args，防止原始异常泄露（R9）。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        exc = EmbeddedPostgresStartError("some unknown sidecar failure mode")
        result = classify_error(exc, context="db")
        assert result["code"] == "embedded_start_failed"
        assert result["message_key"] == "db_err_embedded_start_failed"
        assert "format_args" not in result, "fallback 分支不应传 format_args，模板无 {error} 占位符"


class TestLogClassified:
    """log_classified（A13 收口）测试：按严重度选级别 + 返回 error_info。

    msg 前两个 %s 由函数自动填充 (error_info["code"], sanitize_error(exc))。
    """

    def test_system_severity_uses_critical(self):
        logger = logging.getLogger("test_log_classified_system")
        with (
            patch.object(logger, "critical") as mock_critical,
            patch.object(logger, "warning") as mock_warning,
            patch.object(logger, "error") as mock_error,
        ):
            error_info = log_classified(logger, MemoryError("boom"), "general", "ops (%s): %s")
        mock_critical.assert_called_once_with("ops (%s): %s", "unknown", "boom")
        mock_warning.assert_not_called()
        mock_error.assert_not_called()
        assert error_info["code"] == "unknown"

    def test_recoverable_severity_uses_warning(self):
        logger = logging.getLogger("test_log_classified_recoverable")
        with (
            patch.object(logger, "critical") as mock_critical,
            patch.object(logger, "warning") as mock_warning,
            patch.object(logger, "error") as mock_error,
        ):
            error_info = log_classified(logger, TimeoutError("timed out"), "general", "ops (%s): %s")
        mock_warning.assert_called_once_with("ops (%s): %s", "timeout", "timed out")
        mock_critical.assert_not_called()
        mock_error.assert_not_called()
        assert error_info["code"] == "timeout"

    def test_operational_severity_uses_error(self):
        logger = logging.getLogger("test_log_classified_operational")
        with (
            patch.object(logger, "critical") as mock_critical,
            patch.object(logger, "warning") as mock_warning,
            patch.object(logger, "error") as mock_error,
        ):
            error_info = log_classified(logger, ValueError("bad value"), "general", "ops (%s): %s")
        mock_error.assert_called_once_with("ops (%s): %s", "unknown", "bad value")
        mock_critical.assert_not_called()
        mock_warning.assert_not_called()
        assert error_info["code"] == "unknown"

    def test_passes_extra_args_and_kwargs(self):
        logger = logging.getLogger("test_log_classified_extra")
        with patch.object(logger, "error") as mock_error:
            log_classified(
                logger,
                ValueError("bad value"),
                "general",
                "detail (%s) ctx=%s",
                "extra-ctx",
                exc_info=True,
            )
        mock_error.assert_called_once_with("detail (%s) ctx=%s", "unknown", "bad value", "extra-ctx", exc_info=True)

    def test_context_token_uses_code_first(self):
        logger = logging.getLogger("test_log_classified_token")
        with patch.object(logger, "warning") as mock_warning:
            error_info = log_classified(logger, Exception("connection refused"), "token", "t (%s): %s")
        mock_warning.assert_called_once_with("t (%s): %s", "network", "connection refused")
        assert error_info["code"] == "network"

    def test_sanitizes_sensitive_error_text(self):
        logger = logging.getLogger("test_log_classified_sanitize")
        with patch.object(logger, "error") as mock_error:
            log_classified(
                logger,
                Exception("db failed password=secret123"),
                "general",
                "err (%s): %s",
            )
        # password=secret123 应被脱敏为 password=***
        call_args = mock_error.call_args[0]
        assert "secret123" not in call_args[2]
        assert "password=***" in call_args[2]


class TestClassifyErrorChartContext:
    def test_timeout(self):
        result = classify_error(Exception("chart timed out"), context="chart")
        assert result["code"] == "timeout"
        assert result["message_key"] == "detail_err_chart_timeout"

    def test_network(self):
        result = classify_error(Exception("network error"), context="chart")
        assert result["code"] == "network"
        assert result["message_key"] == "detail_err_chart_network"

    def test_data_empty(self):
        result = classify_error(Exception("data is empty"), context="chart")
        assert result["code"] == "data"
        assert result["message_key"] == "detail_err_chart_data"

    def test_null_data(self):
        result = classify_error(Exception("null data received"), context="chart")
        assert result["code"] == "data"
        assert result["message_key"] == "detail_err_chart_data"

    def test_unknown(self):
        result = classify_error(Exception("something went wrong"), context="chart")
        assert result["code"] == "unknown"
        assert result["message_key"] == "detail_err_chart_unknown"


class TestClassifyErrorGeneralContext:
    def test_json_decode_error(self):
        result = classify_error(json.JSONDecodeError("msg", "doc", 0), context="general")
        assert result["code"] == "json_parse"
        assert result["message_key"] == "common_err_json_parse"

    def test_file_not_found(self):
        result = classify_error(FileNotFoundError("no such file"), context="general")
        assert result["code"] == "file_not_found"
        assert result["message_key"] == "common_err_file_not_found"

    def test_file_exists(self):
        result = classify_error(FileExistsError("file exists"), context="general")
        assert result["code"] == "file_not_found"
        assert result["message_key"] == "common_err_file_not_found"

    def test_permission_error(self):
        result = classify_error(PermissionError("access denied"), context="general")
        assert result["code"] == "permission"
        assert result["message_key"] == "common_err_permission"

    def test_oserror_disk_space(self):
        result = classify_error(OSError("No space left on device"), context="general")
        assert result["code"] == "disk_space"
        assert result["message_key"] == "common_err_disk_space"

    def test_general_timeout(self):
        result = classify_error(Exception("timeout occurred"), context="general")
        assert result["code"] == "timeout"
        assert result["message_key"] == "common_err_timeout"

    def test_general_network(self):
        result = classify_error(Exception("network failure"), context="general")
        assert result["code"] == "network"
        assert result["message_key"] == "common_err_network"

    def test_general_server_500(self):
        result = classify_error(Exception("503 service unavailable"), context="general")
        assert result["code"] == "server"
        assert result["message_key"] == "common_err_server"

    def test_general_unknown(self):
        result = classify_error(Exception("something unexpected"), context="general")
        assert result["code"] == "unknown"
        assert result["message_key"] == "common_err_unknown"


class TestClassifyErrorNoI18nDependency:
    def test_classify_error_does_not_import_ui(self):
        import utils.error_classifier as mod

        assert "I18n" not in dir(mod), "error_classifier module should not expose I18n"
        import inspect

        members = dict(inspect.getmembers(mod.classify_error))
        assert "I18n" not in members, "classify_error should not reference I18n"

    def test_classify_error_returns_result_without_i18n(self):
        result = classify_error(Exception("invalid token"), context="token")
        assert "code" in result
        assert "message_key" in result
        assert not result.get("message_key", "").startswith("I18n")

    def test_no_ui_import_at_module_level(self):
        import utils.error_classifier as mod

        assert not hasattr(mod, "I18n"), "error_classifier should not have I18n at module level"


class TestGetErrorMessage:
    def test_translates_message_key(self):
        from unittest.mock import patch

        with patch("core.i18n.I18n.get", return_value="翻译后的消息"):
            result = get_error_message({"code": "test", "message_key": "some_key"})
            assert result == "翻译后的消息"

    def test_passes_format_args(self):
        from unittest.mock import patch

        with patch("core.i18n.I18n.get", return_value="格式化: bad") as mock_get:
            get_error_message(
                {
                    "code": "format",
                    "message_key": "db_err_format",
                    "format_args": {"error": "bad"},
                }
            )
            mock_get.assert_called_once_with("db_err_format", error="bad")

    def test_no_format_args(self):
        from unittest.mock import patch

        with patch("core.i18n.I18n.get", return_value="简单消息") as mock_get:
            get_error_message({"code": "test", "message_key": "some_key"})
            mock_get.assert_called_once_with("some_key")

    def test_default_key_when_missing(self):
        from unittest.mock import patch

        with patch("core.i18n.I18n.get", return_value="未知错误") as mock_get:
            get_error_message({"code": "test"})
            mock_get.assert_called_once_with("common_err_unknown")


class TestGetErrorMessageKey:
    """D5: VM 层经 get_error_message_key 产出 Message(key, params)，不感知 locale。"""

    def test_message_key_and_empty_params(self):
        result = get_error_message_key({"code": "test", "message_key": "some_key"})
        assert isinstance(result, Message)
        assert result.key == "some_key"
        assert result.params == {}

    def test_passes_format_args(self):
        result = get_error_message_key(
            {
                "code": "format",
                "message_key": "db_err_format",
                "format_args": {"error": "bad"},
            }
        )
        assert result.key == "db_err_format"
        assert result.params == {"error": "bad"}

    def test_no_format_args(self):
        result = get_error_message_key({"code": "test", "message_key": "some_key"})
        assert result.params == {}

    def test_default_key_when_missing(self):
        result = get_error_message_key({"code": "test"})
        assert result.key == "common_err_unknown"
        assert result.params == {}


class TestClassifySeverityAdditional:
    def test_system_exit_is_system(self):
        result = classify_severity(SystemExit(1))
        assert result == "system"

    def test_keyboard_interrupt_is_system(self):
        result = classify_severity(KeyboardInterrupt())
        assert result == "system"

    def test_file_not_found_is_operational(self):
        result = classify_severity(FileNotFoundError("missing file"))
        assert result == "operational"

    def test_rate_limit_exception_is_recoverable(self):
        result = classify_severity(Exception("429 rate limit"), context="llm")
        assert result == "recoverable"

    def test_server_error_is_recoverable(self):
        result = classify_severity(Exception("500 server error"), context="llm")
        assert result == "recoverable"

    def test_dns_error_is_recoverable(self):
        result = classify_severity(Exception("dns resolution failed"), context="llm")
        assert result == "recoverable"

    def test_ssl_error_is_recoverable(self):
        result = classify_severity(Exception("ssl certificate error"), context="llm")
        assert result == "recoverable"

    def test_connection_refused_is_recoverable(self):
        result = classify_severity(Exception("connection refused"), context="db")
        assert result == "recoverable"


class TestClassifySeverity:
    def test_memory_error_is_system(self):
        result = classify_severity(MemoryError("out of memory"))
        assert result == "system"

    def test_recursion_error_is_system(self):
        result = classify_severity(RecursionError("max depth"))
        assert result == "system"

    def test_permission_error_is_system(self):
        result = classify_severity(PermissionError("access denied"))
        assert result == "system"

    def test_timeout_is_recoverable(self):
        result = classify_severity(TimeoutError("request timed out"), context="llm")
        assert result == "recoverable"

    def test_connection_error_is_recoverable(self):
        result = classify_severity(ConnectionError("connection refused"), context="db")
        assert result == "recoverable"

    def test_value_error_is_operational(self):
        result = classify_severity(ValueError("invalid format"), context="db")
        assert result == "operational"

    def test_rate_limit_is_recoverable(self):
        result = classify_severity(Exception("429 rate limit exceeded"), context="llm")
        assert result == "recoverable"

    def test_generic_exception_is_operational(self):
        result = classify_severity(Exception("something went wrong"), context="general")
        assert result == "operational"

    def test_value_error_with_space_word_is_not_system(self):
        assert classify_severity(ValueError("namespace conflict")) == "operational"
        assert classify_severity(RuntimeError("workspace empty")) == "operational"
        assert classify_severity(Exception("replace foo with bar")) == "operational"

    def test_oserror_disk_or_space_still_system(self):
        assert classify_severity(OSError("No space left on device")) == "system"
        assert classify_severity(OSError("disk full")) == "system"


class TestClassifyErrorSystemGapIntegration:
    """P3-M5-ClassifyError-System-Gap: 验证 cache_manager/base_dao 接入分类器后的关键路径。

    覆盖 DoD ③ 三级分类断言：
    - system 级 → raise（EngineDisposedError 转换路径）
    - recoverable 级 → logger.warning（降级路径）
    - operational 级 → logger.debug（业务降级路径）
    """

    def test_system_level_memory_error_classified_as_system(self):
        """system 级：MemoryError 必须归为 system，触发 raise 路径。"""
        assert classify_severity(MemoryError("out of memory"), "db") == "system"

    def test_system_level_connection_interrupted_classified_for_engine_disposed(self):
        """system 级等价路径：连接中断字符串识别为 interrupted code，触发 EngineDisposedError 转换。"""
        for err_msg in [
            "no active connection",
            "database is closed",
            "ConnectionDoesNotExistError",
            "closed in the middle of operation",
            "connection was closed",
        ]:
            result = classify_error(Exception(err_msg), "db")
            assert result["code"] == "interrupted", f"Failed for: {err_msg}"

    def test_recoverable_level_timeout_classified_as_recoverable(self):
        """recoverable 级：timeout 归为 recoverable，触发 logger.warning 降级。"""
        assert classify_severity(TimeoutError("db timeout"), "db") == "recoverable"

    def test_recoverable_level_connection_refused_classified_as_recoverable(self):
        """recoverable 级：connection refused 归为 recoverable（网络层可重试）。"""
        assert classify_severity(Exception("connection refused"), "db") == "recoverable"

    def test_operational_level_value_error_classified_as_operational(self):
        """operational 级：ValueError 归为 operational，触发 logger.debug 业务降级。"""
        assert classify_severity(ValueError("invalid format"), "db") == "operational"

    def test_operational_level_not_found_classified_for_table_missing(self):
        """operational 级等价路径：'no such table' 识别为 not_found code，cache_manager 走 warning 降级。"""
        result = classify_error(Exception("no such table: stock_basic"), "db")
        assert result["code"] == "not_found"


class TestClassifySeverityIntegration:
    def test_task_manager_imports_classify_severity(self):
        from services.task_manager import TaskManager

        assert hasattr(TaskManager, "_task_runner"), "TaskManager should have _task_runner method"

    @pytest.mark.asyncio
    async def test_task_manager_system_error_uses_critical_log(self, caplog):
        import logging

        from services.task_manager import TaskManager, AppTask, TaskStatus

        tm = TaskManager()
        tm._initialized = True
        tm._tasks = {}
        tm._subscribers = []
        tm._background_tasks = set()
        tm._db_ready = False

        task = AppTask(
            name="test_system_error",
            task_type="System",
            cancellable=True,
        )
        task.status = TaskStatus.RUNNING
        task.started_at = get_now()
        task._cancel_event = threading.Event()
        task._coroutine_gen = lambda: self._raise_system()

        tm._tasks[task.id] = task

        with caplog.at_level(logging.CRITICAL, logger="services.task_manager"):
            await tm._task_runner(task.id)

        assert task.status == TaskStatus.FAILED
        assert any("SYSTEM-LEVEL" in r.message for r in caplog.records if r.levelno == logging.CRITICAL)

    @pytest.mark.asyncio
    async def test_task_manager_includes_severity_in_error_log(self, caplog):
        import logging

        from services.task_manager import TaskManager, AppTask, TaskStatus

        tm = TaskManager()
        tm._initialized = True
        tm._tasks = {}
        tm._subscribers = []
        tm._background_tasks = set()
        tm._db_ready = False

        task = AppTask(
            name="test_operational_error",
            task_type="System",
            cancellable=True,
        )
        task.status = TaskStatus.RUNNING
        task.started_at = get_now()
        task._cancel_event = threading.Event()
        task._coroutine_gen = lambda: self._raise_operational()

        tm._tasks[task.id] = task

        with caplog.at_level(logging.ERROR, logger="services.task_manager"):
            await tm._task_runner(task.id)

        assert task.status == TaskStatus.FAILED
        assert any("operational" in r.message.lower() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_task_manager_running_log_is_info(self, caplog):
        import logging
        from services.task_manager import TaskManager, AppTask, TaskStatus

        tm = TaskManager()
        tm._initialized = True
        tm._tasks = {}
        tm._subscribers = []
        tm._background_tasks = set()
        tm._db_ready = False

        task = AppTask(
            name="test_running_info_log",
            task_type="System",
            cancellable=True,
        )
        task.status = TaskStatus.RUNNING
        task.started_at = get_now()
        task._cancel_event = threading.Event()

        async def dummy_coro():
            return "ok"

        task._coroutine_gen = dummy_coro

        tm._tasks[task.id] = task

        with caplog.at_level(logging.INFO, logger="services.task_manager"):
            await tm._task_runner(task.id)

        assert task.status == TaskStatus.COMPLETED
        # Verify there is an INFO log starting with "[TaskManager] Running:"
        running_logs = [r for r in caplog.records if r.levelno == logging.INFO and "Running:" in r.message]
        assert len(running_logs) == 1
        assert "[TaskManager] Running:" in running_logs[0].message

    @staticmethod
    async def _raise_system():
        raise MemoryError("out of memory")

    @staticmethod
    async def _raise_operational():
        raise ValueError("bad input")


class TestClassifyErrorDBTypeMatching:
    def test_asyncpg_invalid_password(self):
        import asyncpg

        result = classify_error(asyncpg.InvalidPasswordError("bad password"), context="db")
        assert result["code"] == "auth"
        assert result["message_key"] == "db_err_auth"

    def test_asyncpg_invalid_catalog_name(self):
        import asyncpg

        result = classify_error(asyncpg.InvalidCatalogNameError("no db"), context="db")
        assert result["code"] == "not_found"
        assert result["message_key"] == "db_err_not_found"

    def test_asyncpg_type_takes_priority_over_string(self):
        import asyncpg

        exc = asyncpg.InvalidPasswordError("bad password")
        result = classify_error(exc, context="db")
        assert result["code"] == "auth"

    def test_string_fallback_still_works_without_asyncpg_type(self):
        result = classify_error(Exception("password authentication failed"), context="db")
        assert result["code"] == "auth"


class TestClassifyErrorBackwardCompat:
    """ui.i18n re-export 契约测试（合并自 tests/unit/test_onboarding_wizard.py）。"""

    def test_re_export_from_ui_i18n(self):
        from ui.i18n import classify_error as ce_from_i18n
        from utils.error_classifier import classify_error as ce_from_utils

        assert ce_from_i18n is ce_from_utils, "ui.i18n.classify_error must re-export from utils.error_classifier"

    def test_re_export_functional(self):
        from ui.i18n import classify_error

        e = FileNotFoundError("test")
        result = classify_error(e)
        assert result["code"] == "file_not_found"


class TestClassifySeverityTusharePermission:
    """TushareAPIPermissionError 应归为 recoverable，避免 token 失效刷屏 ERROR + traceback。
    用动态创建同名异常类测试，避免 utils 测试反向依赖 data 层（R1 架构边界）。"""

    def test_tushare_api_permission_error_is_recoverable(self):
        # 动态创建类名为 TushareAPIPermissionError 的异常，模拟真实异常的 type 匹配
        TushareAPIPermissionError = type("TushareAPIPermissionError", (Exception,), {})
        e = TushareAPIPermissionError("Token marked invalid")
        assert classify_severity(e) == "recoverable"

    def test_tushare_api_permission_error_in_any_context(self):
        # 无论何种 context，token 熔断都应识别为 recoverable
        TushareAPIPermissionError = type("TushareAPIPermissionError", (Exception,), {})
        for ctx in ("general", "token", "llm", "db", "chart"):
            e = TushareAPIPermissionError("test")
            assert classify_severity(e, context=ctx) == "recoverable", f"context={ctx} 应识别为 recoverable"

    def test_other_permission_named_exception_not_affected(self):
        # 验证不会误伤其他名称相似的异常
        OtherPermissionError = type("OtherPermissionError", (Exception,), {})
        assert classify_severity(OtherPermissionError("test")) == "operational"

    def test_builtin_permission_error_still_system(self):
        # 内置 PermissionError（文件系统权限）仍归为 system，不受影响
        assert classify_severity(PermissionError("access denied")) == "system"


class TestClassifySeverityEngineDisposed:
    """R5: EngineDisposedError 应归为 system，确保 except Exception 块中
    `if severity == "system": raise` 能正确传播，避免僵尸引擎操作被静默吞没。
    用动态创建同名异常类测试，避免 utils 测试反向依赖 data 层（R1 架构边界）。"""

    def test_engine_disposed_error_is_system(self):
        EngineDisposedError = type("EngineDisposedError", (Exception,), {})
        e = EngineDisposedError("Engine disposed during check")
        assert classify_severity(e) == "system"

    def test_engine_disposed_error_is_system_in_db_context(self):
        EngineDisposedError = type("EngineDisposedError", (Exception,), {})
        e = EngineDisposedError("Engine disposed")
        assert classify_severity(e, context="db") == "system"

    def test_engine_disposed_error_is_system_in_all_contexts(self):
        EngineDisposedError = type("EngineDisposedError", (Exception,), {})
        for ctx in ("general", "token", "llm", "db", "chart"):
            e = EngineDisposedError("test")
            assert classify_severity(e, context=ctx) == "system", f"context={ctx} 应识别为 system"


class TestClassifyErrorAppError:
    """review05-E3: AppError 首分支 —— 结构化异常语义由异常自身携带，
    classify_error / classify_severity 无需再事后推断。"""

    def test_app_error_first_branch_returns_info(self):
        e = AppError(ErrorInfo(code="auth_failed", message_key="llm_err_auth_failed"))
        result = classify_error(e, context="token")  # 即便 token 上下文也走首分支
        assert result["code"] == "auth_failed"
        assert result["message_key"] == "llm_err_auth_failed"

    def test_app_error_retryable_flag_preserved(self):
        e = AppError(ErrorInfo(code="rate_limit", message_key="llm_err_rate_limit", retryable=True))
        result = classify_error(e)
        assert result.get("retryable") is True

    def test_app_error_format_args_preserved(self):
        e = AppError(
            ErrorInfo(
                code="not_found",
                message_key="db_err_not_found",
                format_args={"database": "app"},
            )
        )
        result = classify_error(e, context="db")
        assert result["format_args"] == {"database": "app"}

    def test_app_error_stays_operational_by_default(self):
        # AppError 不含 recoverable/system 信号时默认 operational
        e = AppError(ErrorInfo(code="bad_input", message_key="common_err_unknown"))
        assert classify_severity(e) == "operational"

    def test_app_error_recoverable_code_maps_to_recoverable(self):
        e = AppError(ErrorInfo(code="timeout", message_key="common_err_timeout", retryable=True))
        assert classify_severity(e, context="general") == "recoverable"

    def test_app_error_subclass_attr_info(self):
        # to_error_info 与 to_dict 结构与 classify_error 返回兼容
        e = AppError(ErrorInfo(code="network", message_key="llm_err_network"))
        assert e.info.code == "network"
        assert isinstance(e.to_error_info(), dict)

    def test_app_error_retryable_true_maps_to_should_retry(self):
        # CORE-02: AppError 自带的可重试声明必须映射为 failover 消费点读取的
        # should_retry，否则 retryable=True 子类的重试语义在 failover 路径静默失效。
        e = AppError(ErrorInfo(code="rate_limit", message_key="llm_err_rate_limit", retryable=True))
        result = classify_error(e)
        assert result["should_retry"] is True
        assert result["retryable"] is True

    def test_app_error_retryable_false_maps_to_should_retry_false(self):
        # CORE-02: retryable=False（ErrorInfo 缺省）→ should_retry 显式 False，
        # 与改动前 should_retry 缺省 False 的 failover 行为完全一致。
        e = AppError(ErrorInfo(code="strategy_param_invalid", message_key="common_err_unknown"))
        result = classify_error(e)
        assert result["should_retry"] is False
        assert "retryable" not in result

    def test_app_policy_not_acknowledged_error_should_retry_false(self):
        # CORE-02: 现有子类行为不变——AIPolicyNotAcknowledgedError（SEC-01 门控，
        # 设计为非可重试）retryable 缺省 False，failover 路径仍以 should_retry=False
        # 直接上报，不做跨 provider 空转重试。
        e = AIPolicyNotAcknowledgedError(Message("ai_external_acknowledgment_prompt"))
        result = classify_error(e, context="llm")
        assert result["should_retry"] is False
        assert "retryable" not in result


class TestClassifyErrorFallbackDebugLog:
    """review05-E1: 字符串匹配兜底需留 debug 日志，开发期暴露缺失的类型化分支。"""

    def test_message_matching_logs_debug(self, caplog):
        import utils.error_classifier as ec

        ec._MESSAGE_MATCH_LOG_EMITTED.clear()
        with caplog.at_level(logging.DEBUG, logger="utils.error_classifier"):
            classify_error(Exception("timeout occurred"), context="general")
        assert "fell back to message matching" in caplog.text
        assert "Exception" in caplog.text

    def test_fallback_log_dedups_by_type_and_context(self, caplog):
        import utils.error_classifier as ec

        ec._MESSAGE_MATCH_LOG_EMITTED.clear()
        with caplog.at_level(logging.DEBUG, logger="utils.error_classifier"):
            classify_error(Exception("timeout"), context="general")
            classify_error(Exception("timeout again"), context="general")  # 同 type+context 不重复
        assert caplog.text.count("fell back to message matching") == 1

    def test_app_error_skips_fallback_log(self, caplog):
        import utils.error_classifier as ec

        ec._MESSAGE_MATCH_LOG_EMITTED.clear()
        with caplog.at_level(logging.DEBUG, logger="utils.error_classifier"):
            classify_error(AppError(ErrorInfo(code="timeout", message_key="common_err_timeout")))
        assert "fell back to message matching" not in caplog.text


def test_provider_params_rejected_code_matches_bridge_constant():
    """P0-4 契约：Executor 稳定码与桥层转译常量同源（单侧改名会在此断链）。"""
    from core.errors import AIProviderParamsRejectedError
    from services.agent_service.model import PROVIDER_PARAMS_REJECTED_CODE

    assert (
        AIProviderParamsRejectedError("detail").to_error_info()["code"]
        == PROVIDER_PARAMS_REJECTED_CODE
        == "provider_params_rejected"
    )
