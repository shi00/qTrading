import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from utils.sanitizers import DataSanitizer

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
def _reset_known_secrets():
    """每个测试前后清空 _known_secrets，避免测试间状态污染。"""
    DataSanitizer._reset_known_secrets()
    yield
    DataSanitizer._reset_known_secrets()


class TestSanitizeToken:
    def test_none_token(self):
        assert DataSanitizer.sanitize_token(None) == "***"  # type: ignore[arg-type]

    def test_empty_token(self):
        assert DataSanitizer.sanitize_token("") == "***"

    def test_non_string_token(self):
        assert DataSanitizer.sanitize_token(12345) == "***"  # type: ignore[arg-type]

    def test_short_token(self):
        assert DataSanitizer.sanitize_token("abc") == "***"

    def test_short_token_boundary_15(self):
        """长度 15（< 32）的 token 应全部隐藏"""
        assert DataSanitizer.sanitize_token("a" * 15) == "***"

    def test_token_boundary_16(self):
        """长度 16（< 32）的 token 应全部隐藏"""
        token = "a" * 16
        result = DataSanitizer.sanitize_token(token)
        assert result == "***"

    def test_token_boundary_31(self):
        """长度 31（< 32）的 token 应全部隐藏"""
        token = "a" * 31
        result = DataSanitizer.sanitize_token(token)
        assert result == "***"

    def test_token_boundary_32(self):
        """长度 32（>= 32）的 token 应部分脱敏（边界情况）"""
        token = "a" * 32
        result = DataSanitizer.sanitize_token(token)
        assert result == "aaa***aaaa"
        assert "***" in result

    def test_token_boundary_64(self):
        """长度 64 的 token 应部分脱敏"""
        token = "a" * 64
        result = DataSanitizer.sanitize_token(token)
        assert result == "aaa***aaaa"
        assert "***" in result

    def test_long_token(self):
        result = DataSanitizer.sanitize_token("tushare_abc123xyz78901234567890123456789")
        assert result.startswith("tus")
        assert result.endswith("789")
        assert "***" in result


class TestSanitizeDataframe:
    def test_none(self):
        assert DataSanitizer.sanitize_dataframe(None) == "None"

    def test_non_dataframe(self):
        assert DataSanitizer.sanitize_dataframe([1, 2, 3]) == "list"  # type: ignore[arg-type]

    def test_empty_dataframe(self):
        df = pd.DataFrame()
        assert DataSanitizer.sanitize_dataframe(df) == "DataFrame(empty)"

    def test_normal_dataframe(self):
        df = pd.DataFrame({"a": [1], "b": [2]})
        result = DataSanitizer.sanitize_dataframe(df)
        assert "shape=" in result
        assert "cols=" in result

    def test_many_columns(self):
        df = pd.DataFrame({f"col_{i}": [i] for i in range(10)})
        result = DataSanitizer.sanitize_dataframe(df, max_cols=3)
        assert "..." in result


class TestSanitizeError:
    def test_simple_error(self):
        err = ValueError("something went wrong")
        result = DataSanitizer.sanitize_error(err)
        assert "something went wrong" in result

    def test_error_with_windows_path(self):
        err = ValueError("File not found: D:\\workspace\\test.py")
        result = DataSanitizer.sanitize_error(err)
        assert "D:\\workspace\\test.py" not in result
        assert "<PATH>" in result

    def test_error_with_unix_path(self):
        err = ValueError("File not found: /home/user/test.py")
        result = DataSanitizer.sanitize_error(err)
        assert "/home/user/test.py" not in result
        assert "<PATH>" in result

    def test_error_with_api_key_in_url(self):
        err = ValueError("Request failed: https://api.openai.com/v1/chat?api_key=sk-abc123xyz789")
        result = DataSanitizer.sanitize_error(err)
        assert "sk-abc123xyz789" not in result
        assert "***" in result

    def test_error_with_token_in_url(self):
        err = ValueError("Auth failed: https://example.com/api?token=secret_token_value")
        result = DataSanitizer.sanitize_error(err)
        assert "secret_token_value" not in result
        assert "***" in result

    def test_error_with_bearer_token(self):
        err = ValueError("HTTP 401: Bearer sk-proj-abc123def456ghi789")
        result = DataSanitizer.sanitize_error(err)
        assert "sk-proj-abc123def456ghi789" not in result
        assert "Bearer ***" in result

    def test_error_with_password_in_url(self):
        err = ValueError("Connection: postgres://user:mysecretpass@host/db")
        result = DataSanitizer.sanitize_error(err)
        assert "mysecretpass" not in result
        assert "***" in result
        assert "user" in result

    def test_error_with_compound_scheme_url_credentials(self):
        """P3-3: 复合 scheme（如 postgresql+asyncpg://）凭证也应被脱敏。

        通配正则 `[a-z][a-z0-9+.-]*` 应匹配 `postgresql+asyncpg`，密码替换为 ***，
        scheme 与 user 保留。
        """
        err = ValueError("DB connect: postgresql+asyncpg://myuser:my_db_password@host:5432/mydb")
        result = DataSanitizer.sanitize_error(err)
        assert "my_db_password" not in result
        assert "***" in result
        assert "postgresql+asyncpg" in result
        assert "myuser" in result

    def test_error_with_mysql_pymysql_scheme_url_credentials(self):
        """P3-3: mysql+pymysql:// scheme 凭证也应被脱敏。"""
        err = ValueError("DB connect: mysql+pymysql://myuser:my_mysql_pass@host:3306/mydb")
        result = DataSanitizer.sanitize_error(err)
        assert "my_mysql_pass" not in result
        assert "***" in result
        assert "mysql+pymysql" in result
        assert "myuser" in result

    def test_error_with_mssql_pyodbc_scheme_url_credentials(self):
        """P3-3: mssql+pyodbc:// scheme 凭证也应被脱敏。"""
        err = ValueError("DB connect: mssql+pyodbc://myuser:my_mssql_pass@host:1433/mydb")
        result = DataSanitizer.sanitize_error(err)
        assert "my_mssql_pass" not in result
        assert "***" in result
        assert "mssql+pyodbc" in result
        assert "myuser" in result

    def test_error_with_redis_scheme_url_credentials(self):
        """P3-3: redis:// scheme 凭证也应被脱敏。"""
        err = ValueError("Redis: redis://myuser:my_redis_pass@host:6379/0")
        result = DataSanitizer.sanitize_error(err)
        assert "my_redis_pass" not in result
        assert "***" in result
        assert "redis" in result
        assert "myuser" in result

    def test_error_with_no_username_url_credentials(self):
        """P3-security-URL-Credential-No-Username: 无用户名 URL 凭证（如 redis://:pass@host）也应被脱敏。

        正则用户名捕获组 `([^:@\\s]*)` 允许空用户名，密码替换为 ***，
        scheme 与 host 保留，输出形如 `redis://:***@host:6379`。
        """
        err = ValueError("Redis: redis://:my_secret_pass@host:6379/0")
        result = DataSanitizer.sanitize_error(err)
        assert "my_secret_pass" not in result
        assert "***" in result
        assert "redis" in result
        assert "host:6379" in result

    def test_error_with_no_username_compound_scheme_url_credentials(self):
        """P3-security-URL-Credential-No-Username: 无用户名 + 复合 scheme（如 postgresql+asyncpg://:pass@host）也应被脱敏。"""
        err = ValueError("DB connect: postgresql+asyncpg://:my_db_password@host:5432/mydb")
        result = DataSanitizer.sanitize_error(err)
        assert "my_db_password" not in result
        assert "***" in result
        assert "postgresql+asyncpg" in result
        assert "host:5432" in result

    def test_error_with_access_token(self):
        err = ValueError("Failed: ?access_token=eyJhbGciOiJIUzI1NiJ9")
        result = DataSanitizer.sanitize_error(err)
        assert "eyJhbGciOiJIUzI1NiJ9" not in result
        assert "***" in result

    def test_error_with_colon_key_value(self):
        """冒号格式: api_key: sk-xxx (LiteLLM 异常见格式)"""
        err = ValueError("Invalid api_key: sk-abc123xyz789")
        result = DataSanitizer.sanitize_error(err)
        assert "sk-abc123xyz789" not in result
        assert "***" in result

    def test_error_with_colon_token(self):
        """冒号格式: token: xxx"""
        err = ValueError("Authentication failed, token: eyJhbGciOiJIUzI1NiJ9")
        result = DataSanitizer.sanitize_error(err)
        assert "eyJhbGciOiJIUzI1NiJ9" not in result

    def test_error_with_json_api_key(self):
        """JSON 格式: "api_key": "sk-xxx" """
        err = ValueError('{"error": {"api_key": "sk-proj-LEAKED123", "message": "invalid key"}}')
        result = DataSanitizer.sanitize_error(err)
        assert "sk-proj-LEAKED123" not in result

    def test_error_with_natural_language_key(self):
        """自然语言: The api_key sk-xxx is invalid"""
        err = ValueError("The api_key sk-abc123xyz789 is invalid")
        result = DataSanitizer.sanitize_error(err)
        assert "sk-abc123xyz789" not in result

    def test_error_with_mixed_formats(self):
        """混合格式: 多种泄露方式同时出现"""
        err = ValueError("api_key=sk-xxx1 Bearer sk-xxx2 token: sk-xxx3")
        result = DataSanitizer.sanitize_error(err)
        assert "sk-xxx1" not in result
        assert "sk-xxx2" not in result
        assert "sk-xxx3" not in result

    def test_error_with_chinese_colon(self):
        """中文冒号格式: api_key：sk-xxx"""
        err = ValueError("Invalid api_key：sk-abc123xyz789")
        result = DataSanitizer.sanitize_error(err)
        assert "sk-abc123xyz789" not in result

    def test_no_false_positive_pass_keyword(self):
        """pass 关键字不应被误匹配"""
        err = ValueError("pass: true, the pass was accepted")
        result = DataSanitizer.sanitize_error(err)
        assert "pass: true" in result
        assert "accepted" in result

    def test_no_false_positive_normal_text(self):
        """正常文本不应被误匹配"""
        err = ValueError("the token is valid and the secret is out")
        result = DataSanitizer.sanitize_error(err)
        assert "the token is valid" in result
        assert "the secret is out" in result

    def test_error_with_credential_key(self):
        """credential=xxx should be sanitized"""
        err = ValueError("Failed: credential=my_credential_value")
        result = DataSanitizer.sanitize_error(err)
        assert "my_credential_value" not in result

    def test_error_with_credentials_key(self):
        """credentials=xxx should be sanitized"""
        err = ValueError("Failed: credentials=my_credentials_value")
        result = DataSanitizer.sanitize_error(err)
        assert "my_credentials_value" not in result

    def test_error_with_passphrase_key(self):
        """passphrase=xxx should be sanitized"""
        err = ValueError("Failed: passphrase=my_passphrase_value")
        result = DataSanitizer.sanitize_error(err)
        assert "my_passphrase_value" not in result

    def test_error_with_private_key(self):
        """private_key=xxx should be sanitized"""
        err = ValueError("Failed: private_key=my_private_key_value")
        result = DataSanitizer.sanitize_error(err)
        assert "my_private_key_value" not in result

    def test_error_with_apikey_hyphen_url(self):
        """?api-key=xxx in URL should be sanitized"""
        err = ValueError("Request failed: https://api.example.com/v1?api-key=sk-abc123xyz789")
        result = DataSanitizer.sanitize_error(err)
        assert "sk-abc123xyz789" not in result
        assert "***" in result


# D01-05 / R9：带引号键值与 Authorization 头凭证脱敏。
# 下列凭据均为显式构造的假值，非真实密钥（R10）。
_FAKE_QUOTED_API_KEY = "sk-proj-UNIT1234567890abcdef"
_FAKE_SK_TOKEN = "sk-UNITabcdef1234567890ABCDEF"
_FAKE_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1bml0LXRlc3QifQ.c2lnbmF0dXJlLXVuaXQtdGVzdA"
_FAKE_BASIC_CRED = "dXNlcjpwYXNzd29yZA=="
_FAKE_SHORT_CRED = "dXNlcjpwYXNz"


class TestQuotedCredentialValues:
    """D01-05（R9）：`key='...'` / `key="..."` 带引号键值不得泄露明文。

    缺陷背景：`_PATTERN_STANDALONE_KEY_VALUE` 值部为 `[^\\s,;\"']+`，遇引号即失配，
    第三方库异常或 repr 文本中的 `api_key='sk-...'`、`password="..."` 原样进入
    日志与诊断包（本机实测原文泄露）。
    """

    def test_single_quoted_api_key_masked(self):
        result = DataSanitizer.sanitize_error(ValueError(f"upstream error: api_key='{_FAKE_QUOTED_API_KEY}'"))
        assert _FAKE_QUOTED_API_KEY not in result
        assert "api_key=***" in result

    def test_double_quoted_password_masked(self):
        result = DataSanitizer.sanitize_error(ValueError('login failed: password="hunter2-unit-test"'))
        assert "hunter2-unit-test" not in result
        assert "password=***" in result

    def test_quoted_value_with_inner_space_masked(self):
        """引号内的空格不应提前截断匹配（旧值部 `[^\\s...]` 只到空格）"""
        result = DataSanitizer.sanitize_error(ValueError("payload: secret='alpha beta gamma'"))
        assert "alpha beta gamma" not in result
        assert "secret=***" in result

    def test_quoted_value_masked_in_dict_leaf(self):
        result = DataSanitizer.sanitize_dict({"detail": f"token='{_FAKE_SK_TOKEN}'"})
        assert _FAKE_SK_TOKEN not in result["detail"]
        assert "token=***" in result["detail"]

    def test_colon_quoted_value_still_masked(self):
        """冒号 + 引号形态由 `_PATTERN_JSON_KEY_VALUE` 覆盖（回归保护）"""
        result = DataSanitizer.sanitize_error(ValueError('config: password: "hunter2-unit-test"'))
        assert "hunter2-unit-test" not in result


class TestAuthorizationHeaderCredentials:
    """D01-05（R9）：`Authorization: Basic/Bearer/Token/ApiKey` 头凭证脱敏。

    缺陷背景：`_PATTERN_BEARER` 只覆盖 Bearer 方案，Basic/Token/ApiKey 方案在异常
    消息与 header repr 中原文泄露；全仓此前无 Authorization 头规则。
    """

    def test_basic_scheme_masked(self):
        result = DataSanitizer.sanitize_error(ValueError(f"headers: Authorization: Basic {_FAKE_BASIC_CRED}"))
        assert _FAKE_BASIC_CRED not in result
        assert "Authorization: Basic ***" in result

    def test_token_scheme_masked(self):
        result = DataSanitizer.sanitize_error(ValueError("Authorization: Token unit-token-value-123"))
        assert "unit-token-value-123" not in result
        assert "Authorization: Token ***" in result

    def test_apikey_scheme_masked(self):
        result = DataSanitizer.sanitize_error(ValueError("Authorization: ApiKey unit-api-key-value"))
        assert "unit-api-key-value" not in result
        assert "Authorization: ApiKey ***" in result

    def test_bearer_scheme_masked(self):
        result = DataSanitizer.sanitize_error(ValueError(f"Authorization: Bearer {_FAKE_SK_TOKEN}"))
        assert _FAKE_SK_TOKEN not in result
        assert "Bearer ***" in result

    def test_dict_repr_header_masked(self):
        """header 以 dict repr 形式出现（`{'Authorization': 'Basic ...'}`）同样遮蔽"""
        result = DataSanitizer.sanitize_error(ValueError("{'Authorization': 'Basic " + _FAKE_SHORT_CRED + "'}"))
        assert _FAKE_SHORT_CRED not in result

    def test_equals_form_masked(self):
        result = DataSanitizer.sanitize_error(ValueError(f'Authorization="Basic {_FAKE_SHORT_CRED}"'))
        assert _FAKE_SHORT_CRED not in result

    def test_masked_in_traceback(self):
        try:
            raise RuntimeError(f"401 Authorization: Basic {_FAKE_BASIC_CRED}")
        except RuntimeError as exc:
            result = DataSanitizer.sanitize_error(exc, show_traceback=True)
            assert _FAKE_BASIC_CRED not in result

    def test_masked_in_dict_leaf(self):
        result = DataSanitizer.sanitize_dict({"detail": f"Authorization: Token {_FAKE_SK_TOKEN}"})
        assert _FAKE_SK_TOKEN not in result["detail"]


class TestBareApiTokenFallback:
    """D01-05（R9）：无 key=/URL/头前缀的 `sk-` 与 JWT 裸 token 兜底脱敏。

    缺陷背景：`_PATTERN_BARE_TOKEN` 只覆盖 32-64 位**连续字母数字**串，`sk-`
    前缀（含 `-`）与 JWT（含 `.`）均不命中；未注册 secret 时原文泄露。
    """

    def test_bare_sk_token_masked(self):
        result = DataSanitizer.sanitize_error(ValueError(f"provider key {_FAKE_SK_TOKEN} rejected"))
        assert _FAKE_SK_TOKEN not in result
        assert "sk-***" in result

    def test_bare_jwt_masked(self):
        result = DataSanitizer.sanitize_error(ValueError(f"session jwt {_FAKE_JWT} expired"))
        assert _FAKE_JWT not in result
        assert "eyJ***" in result

    def test_sk_token_masked_in_traceback(self):
        try:
            raise RuntimeError(f"verify failed: {_FAKE_SK_TOKEN}")
        except RuntimeError as exc:
            result = DataSanitizer.sanitize_error(exc, show_traceback=True)
            assert _FAKE_SK_TOKEN not in result

    def test_sk_token_masked_in_dict_leaf(self):
        result = DataSanitizer.sanitize_dict({"detail": f"using {_FAKE_SK_TOKEN}"})
        assert _FAKE_SK_TOKEN not in result["detail"]

    def test_short_sk_like_word_not_masked(self):
        """`sk-` 后不足 16 位的普通词不命中（长度边界抑制误报）"""
        text = "label sk-abc123 in use"
        assert "sk-abc123" in DataSanitizer.sanitize_error(ValueError(text))

    @pytest.mark.parametrize(
        "text",
        [
            "sk-learn pipeline ready",
            "risk-based analysis done",
            "disk-space usage normal",
            "task-list empty",
        ],
    )
    def test_dash_prose_not_masked(self, text):
        """`sk-` 前一个字符为字母数字时不是 token 前缀（如 risk-based / disk-space）"""
        assert DataSanitizer.sanitize_error(ValueError(text)) == text


class TestUrlUserinfoOnlyCredentials:
    """UIR-X01-102 残留：无冒号 userinfo（http://token@host）也须脱敏（R9）。

    缺陷背景：`_PATTERN_URL_CREDENTIALS` 只匹配 `user:pass@`，代理/网关 URL 把
    token 直接放在用户名位置（`http://token@proxy:8080`）时明文进入日志与诊断包。
    同时必须不误伤路径/查询/片段中的 `@`（`http://host/path@x` 不是 userinfo）。
    """

    def test_userinfo_only_masked_and_host_port_kept(self):
        """无冒号 userinfo 遮蔽 token，host:port 保留"""
        err = ValueError("Proxy: http://tokenvalue123@proxy.corp:8080")
        result = DataSanitizer.sanitize_error(err)
        assert result == "Proxy: http://***@proxy.corp:8080"

    def test_userinfo_only_uppercase_scheme_and_host(self):
        """scheme/host 大小写不影响匹配（IGNORECASE）"""
        err = ValueError("Proxy: HTTPS://TOKENVALUE456@HOST.COM:8443")
        result = DataSanitizer.sanitize_error(err)
        assert "TOKENVALUE456" not in result
        assert "***@HOST.COM:8443" in result

    def test_userinfo_only_ipv6_host_kept(self):
        """IPv6 host（含方括号与端口）不被误伤"""
        err = ValueError("Endpoint: http://abc123token@[::1]:8080/api")
        result = DataSanitizer.sanitize_error(err)
        assert result == "Endpoint: http://***@[::1]:8080/api"

    def test_userinfo_only_percent_encoded_masked(self):
        """百分号编码凭证同样遮蔽"""
        err = ValueError("Proxy: http://p%40ssword@host:8080")
        result = DataSanitizer.sanitize_error(err)
        assert "p%40ssword" not in result
        assert "***@host:8080" in result

    def test_at_in_path_not_treated_as_userinfo(self):
        """路径中的 @ 不是 userinfo：不得产出 `scheme://***@` 形态（路径正则另计）"""
        text = "See http://example.com/docs@v2/readme"
        result = DataSanitizer.sanitize_error(ValueError(text))
        assert "***" not in result
        assert "@v2/readme" in result

    def test_at_in_query_not_treated_as_userinfo(self):
        """查询串中的 @ 不是 userinfo，不得误伤"""
        text = "Search https://example.com/list?q=name@x"
        result = DataSanitizer.sanitize_error(ValueError(text))
        assert "***" not in result
        assert "?q=name@x" in result

    def test_file_url_not_masked_as_userinfo(self):
        """file:// 路径不含 userinfo，不得误伤（也不得引入 ***）"""
        text = "Open file://localhost failed"
        result = DataSanitizer.sanitize_error(ValueError(text))
        assert "***" not in result
        assert "file://localhost" in result

    def test_colon_form_replacement_unchanged(self):
        """保留既有 user:pass@ 输出形态（scheme 与 user 不丢）"""
        err = ValueError("DB: postgres://user:mysecretpass@host:5432/db")
        result = DataSanitizer.sanitize_error(err)
        assert result == "DB: postgres://user:***@host:5432/db"

    def test_userinfo_only_masked_in_traceback(self):
        """traceback 分支与主流程口径一致"""
        try:
            raise RuntimeError("proxy http://tokenvalue789@proxy.corp:8080")
        except RuntimeError as e:
            result = DataSanitizer.sanitize_error(e, show_traceback=True)
        assert "tokenvalue789" not in result


class TestUrlPasswordWithAtSign:
    """D01-05（R9）：URL 密码含 `@` 时不得在首个 `@` 截断泄露后半段明文。"""

    def test_password_with_at_sign_fully_masked(self):
        """密码 `p@ssword123` 整体遮蔽，host/db 保留"""
        err = ValueError("DB connect: postgresql://postgres:p@ssword123@127.0.0.1:5432/db")
        result = DataSanitizer.sanitize_error(err)
        assert result == "DB connect: postgresql://postgres:***@127.0.0.1:5432/db"
        assert "ssword123" not in result

    def test_two_credential_urls_same_line_not_crossing(self):
        """同一行两个含 `@` 密码的 URL 各自脱敏，不跨串、不吞 host"""
        text = "a http://u1:p@ss@h1:8080/db b http://u2:q@ss@h2:9090/db"
        result = DataSanitizer.sanitize_error(ValueError(text))
        assert "p@ss" not in result
        assert "q@ss" not in result
        assert "h1:8080/db" in result
        assert "h2:9090/db" in result

    def test_empty_password_with_at_sign_delimiter(self):
        """空密码（user:@host）仍按 user:***@ 形态遮蔽"""
        err = ValueError("redis://user:@host:6379/0")
        result = DataSanitizer.sanitize_error(err)
        assert result == "redis://user:***@host:6379/0"

    def test_uppercase_scheme_password_with_at_sign_masked(self):
        """scheme/host 大小写不敏感，含 `@` 密码整段遮蔽"""
        err = ValueError("POSTGRESQL://User:P@ssWord9@Host:5432/db")
        result = DataSanitizer.sanitize_error(err)
        assert "P@ssWord9" not in result
        assert "Host:5432" in result

    def test_at_in_path_not_masked_by_dict_rules(self):
        """路径中的 `@` 不是 userinfo，sanitize_dict 不得误伤"""
        out = DataSanitizer.sanitize_dict({"url": "https://example.com/docs@v2/readme"})
        assert out["url"] == "https://example.com/docs@v2/readme"

    def test_at_in_query_not_masked_by_dict_rules(self):
        """查询串中的 `@` 不是 userinfo，sanitize_dict 不得误伤"""
        out = DataSanitizer.sanitize_dict({"url": "https://example.com/list?q=name@x"})
        assert out["url"] == "https://example.com/list?q=name@x"


class TestUrlCredentialsPrecedePiiRules:
    """D01-01（R9）：`sanitize_dict`/`sanitize_args` 的 URL 凭证规则须先于 PII 邮箱规则。

    缺陷背景：`_PATTERN_EMAIL` 把 `Secret!123@proxy.corp.com` 整段视为邮箱替换为
    `***` 并吃掉 `@`，致后续 `_PATTERN_URL_CREDENTIALS` 失配，密码前缀以明文留在
    诊断包 env 导出中（`http://user:Secret!***:8080`）。URL 凭证规则先行的口径与
    :meth:`DataSanitizer.sanitize_error` 一致。
    """

    @pytest.mark.parametrize("password", ["Secret!123", "ab%23cd!9", "p$ss_w0rd!42"])
    def test_special_char_password_fully_masked_in_dict(self, password):
        """含 `!`/`$`/`%` 等特殊字符的密码整体遮蔽，host:port 保留"""
        url = f"http://user:{password}@proxy.corp.com:8080"
        out = DataSanitizer.sanitize_dict({"HTTP_PROXY": url})["HTTP_PROXY"]
        assert out == "http://user:***@proxy.corp.com:8080"
        assert password not in out

    def test_password_with_at_sign_and_special_chars_masked(self):
        """密码同时含 `@` 与 `!` 时回溯至最后一个 `@` 整体遮蔽"""
        out = DataSanitizer.sanitize_dict({"conn": "http://user:p@ss!w0rd@proxy.corp.com:8080"})["conn"]
        assert out == "http://user:***@proxy.corp.com:8080"

    def test_sanitize_args_matches_dict_behavior(self):
        """位置参数走同一规则链，含特殊字符的 DB 口令同样整体遮蔽"""
        args, _ = DataSanitizer.sanitize_args("connect postgresql://user:Secret!123@db.host:5432/astock")
        assert "Secret!123" not in args[0]
        assert "db.host:5432" in args[0]

    def test_plain_email_pii_still_masked_in_dict(self):
        """顺序调整不得削弱 PII 邮箱脱敏"""
        out = DataSanitizer.sanitize_dict({"note": "联系 user@example.com"})["note"]
        assert "user@example.com" not in out

    def test_token_only_userinfo_still_masked_in_dict(self):
        """无密码 userinfo（token 置于用户名位）仍整体遮蔽，host:port 保留"""
        out = DataSanitizer.sanitize_dict({"HTTP_PROXY": "http://tokenvalue123@corpproxy:8080"})["HTTP_PROXY"]
        assert out == "http://***@corpproxy:8080"


class TestRegisterSecret:
    """SEC-007: register_secret + sanitize_error 精确替换"""

    def test_register_secret_replaces_bare_token(self):
        """异常 message 含裸 token（无 key= 前缀）时精确替换"""
        token = "tushare_bare_token_xyz123abc"
        DataSanitizer.register_secret(token)
        err = ValueError(f"Connection refused for user with token {token}")
        result = DataSanitizer.sanitize_error(err)
        assert token not in result
        assert "***" in result

    def test_register_secret_replaces_in_traceback(self):
        """traceback 中含裸 token 时也应精确替换"""
        token = "tushare_traceback_secret_456"
        DataSanitizer.register_secret(token)
        try:
            raise RuntimeError(f"Auth failed: {token}")
        except RuntimeError as e:
            result = DataSanitizer.sanitize_error(e, show_traceback=True)
            assert token not in result

    def test_register_secret_empty_value(self):
        """空值不应注册"""
        DataSanitizer.register_secret("")
        assert DataSanitizer._known_secrets == set()

    def test_register_secret_short_value(self):
        """过短的值（< 8）不应注册，避免 str.replace 误替换"""
        DataSanitizer.register_secret("abc")
        assert DataSanitizer._known_secrets == set()

    def test_register_secret_none_value(self):
        """None 不应注册"""
        DataSanitizer.register_secret(None)  # type: ignore[arg-type]
        assert DataSanitizer._known_secrets == set()

    def test_register_secret_non_string_value(self):
        """非字符串不应注册"""
        DataSanitizer.register_secret(12345678)  # type: ignore[arg-type]
        assert DataSanitizer._known_secrets == set()

    def test_register_secret_dedup(self):
        """重复注册相同值不应增长集合"""
        token = "duplicate_secret_value_12345"
        DataSanitizer.register_secret(token)
        DataSanitizer.register_secret(token)
        assert len(DataSanitizer._known_secrets) == 1

    def test_no_replacement_without_registration(self):
        """未注册的 token 不应被精确替换（仅依赖模式匹配）"""
        token = "unregistered_secret_xyz"
        err = ValueError(f"some error {token} happened")
        result = DataSanitizer.sanitize_error(err)
        # 未注册且无 key= 前缀，模式匹配不应触发，token 保留
        assert token in result

    def test_multiple_secrets_replaced(self):
        """多个已注册 secret 都应被替换"""
        s1 = "secret_one_abcdefgh"
        s2 = "secret_two_ijklmnop"
        DataSanitizer.register_secret(s1)
        DataSanitizer.register_secret(s2)
        err = ValueError(f"Failed: {s1} and {s2}")
        result = DataSanitizer.sanitize_error(err)
        assert s1 not in result
        assert s2 not in result

    def test_register_secret_capacity_rotates_to_retired_buffer(self):
        """D8-02: 活跃容量满后不得丢弃新密钥，最旧条目转入有界退役缓冲且仍被脱敏。"""
        cap = DataSanitizer._MAX_KNOWN_SECRETS
        oldest = "first_secret_value_000_padding"
        DataSanitizer.register_secret(oldest)
        for i in range(1, cap):
            DataSanitizer.register_secret(f"filler_secret_value_{i:04d}_padding")
        assert len(DataSanitizer._known_secrets) == cap

        overflow = "overflow_secret_value_xyz_padding"
        DataSanitizer.register_secret(overflow)

        assert len(DataSanitizer._known_secrets) == cap
        assert overflow in DataSanitizer._known_secrets
        assert oldest not in DataSanitizer._known_secrets
        assert oldest in DataSanitizer._retired_secrets
        result = DataSanitizer.sanitize_error(ValueError(f"{oldest} and {overflow}"))
        assert oldest not in result
        assert overflow not in result

    def test_register_secret_capacity_overflow_warns_without_leaking(self, caplog):
        """D8-02: 容量轮换需可观测告警，且告警文本不含密钥明文（R9）。"""
        cap = DataSanitizer._MAX_KNOWN_SECRETS
        for i in range(cap):
            DataSanitizer.register_secret(f"secret_value_{i:04d}_padding")
        assert len(DataSanitizer._known_secrets) == cap

        overflow = "new_secret_overflow_xyz_padding"
        with caplog.at_level(logging.WARNING, logger="utils.sanitizers"):
            DataSanitizer.register_secret(overflow)

        assert any("capacity" in r.message.lower() for r in caplog.records), (
            f"期望 WARNING 日志含 'capacity'，实际：{[r.message for r in caplog.records]}"
        )
        assert all(overflow not in r.message for r in caplog.records)
        assert overflow in DataSanitizer._known_secrets

    def test_duplicate_registration_is_idempotent_and_silent(self, caplog):
        """D8-02: 已存在密钥重复注册幂等且不告警。"""
        token = "duplicate_secret_value_12345"
        DataSanitizer.register_secret(token)
        DataSanitizer.register_secret(token)
        with caplog.at_level(logging.WARNING, logger="utils.sanitizers"):
            DataSanitizer.register_secret(token)
        assert not caplog.records
        assert len(DataSanitizer._known_secrets) == 1

    def test_longer_secret_replaced_before_shorter_prefix(self):
        """D8-02: 短密钥是长密钥前缀时按长度降序替换，不残留长密钥后缀明文。"""
        short = "prefixsecret123"
        long = "prefixsecret123ABCDEF"
        DataSanitizer.register_secret(short)
        DataSanitizer.register_secret(long)
        result = DataSanitizer.sanitize_error(ValueError(f"token {long} rejected"))
        assert long not in result
        assert "ABCDEF" not in result

    def test_concurrent_registration_and_sanitize(self):
        """D8-02: 注册与替换并发读写不抛异常，全部已注册密钥最终都被脱敏。"""
        import threading

        worker_count = 8
        per_worker = 40
        errors: list[BaseException] = []
        barrier = threading.Barrier(worker_count + 1)

        def _register(worker: int) -> None:
            barrier.wait()
            try:
                for i in range(per_worker):
                    DataSanitizer.register_secret(f"concurrent_secret_{worker:02d}_{i:03d}_padding")
                    DataSanitizer.sanitize_error(ValueError(f"probe {worker}-{i}"))
            except BaseException as exc:  # noqa: BLE001 - 汇总子线程异常供主线程断言
                errors.append(exc)

        threads = [threading.Thread(target=_register, args=(w,)) for w in range(worker_count)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()

        assert not errors, f"并发注册/脱敏抛出异常: {errors}"
        sample = "concurrent_secret_03_017_padding"
        assert sample in DataSanitizer._known_secrets
        assert sample not in DataSanitizer.sanitize_error(ValueError(f"leak {sample}"))


class TestRegisterSecretShortPasswordSlots:
    """D8-02: 受管密码槽位的 <8 位口令提供字段级遮蔽降级，禁止裸奔。"""

    def test_short_password_sensitive_slot_masks_exact_field(self):
        DataSanitizer.register_secret("abc123", sensitive_slot=True)
        assert "abc123" in DataSanitizer._short_secrets
        assert DataSanitizer.sanitize_dict({"conn": "abc123"})["conn"] == "***"
        args, _ = DataSanitizer.sanitize_args("abc123")
        assert args[0] == "***"

    def test_short_password_masked_in_error_message_token_boundary(self):
        """短口令按非字母数字边界脱敏；更长标识符中的子串不得误伤。"""
        DataSanitizer.register_secret("abc123", sensitive_slot=True)
        assert DataSanitizer.sanitize_error(ValueError("db auth failed: abc123")) == "db auth failed: ***"
        assert DataSanitizer.sanitize_error(ValueError("id abc12345 ok")) == "id abc12345 ok"

    @pytest.mark.parametrize("value", ["x", "true", "TRUE", "123", "pwd", "root", " "])
    def test_high_false_positive_short_password_not_registered(self, value):
        DataSanitizer.register_secret(value, sensitive_slot=True)
        assert DataSanitizer._short_secrets == set()

    def test_short_password_without_sensitive_slot_not_registered(self):
        DataSanitizer.register_secret("abc123")
        assert DataSanitizer._short_secrets == set()
        assert DataSanitizer.sanitize_error(ValueError("abc123")) == "abc123"

    def test_sensitive_slot_ignores_non_string_and_empty(self):
        DataSanitizer.register_secret(None, sensitive_slot=True)  # type: ignore[arg-type]
        DataSanitizer.register_secret(12345678, sensitive_slot=True)  # type: ignore[arg-type]
        DataSanitizer.register_secret("", sensitive_slot=True)
        assert DataSanitizer._short_secrets == set()
        assert DataSanitizer._known_secrets == set()

    def test_reset_clears_short_and_retired_buffers(self):
        DataSanitizer.register_secret("abc123", sensitive_slot=True)
        DataSanitizer.register_secret("long_secret_value_12345")
        DataSanitizer._reset_known_secrets()
        assert DataSanitizer._short_secrets == set()
        assert list(DataSanitizer._retired_secrets) == []
        assert DataSanitizer._known_secrets == set()


class TestSanitizeDict:
    def test_normal_keys(self):
        data = {"name": "test", "value": 42}
        result = DataSanitizer.sanitize_dict(data)
        assert result["name"] == "test"
        assert result["value"] == 42

    def test_sensitive_keys(self):
        data = {"token": "abc123456789", "password": "secret123"}
        result = DataSanitizer.sanitize_dict(data)
        assert "***" in result["token"]
        assert "***" in result["password"]

    def test_api_key(self):
        data = {"api_key": "my_api_key_12345"}
        result = DataSanitizer.sanitize_dict(data)
        assert "***" in result["api_key"]

    def test_dataframe_value(self):
        df = pd.DataFrame({"a": [1]})
        data = {"result": df}
        result = DataSanitizer.sanitize_dict(data)
        assert "DataFrame" in result["result"]

    def test_non_string_sensitive_value(self):
        data = {"secret": 12345}
        result = DataSanitizer.sanitize_dict(data)
        assert result["secret"] == "***"

    def test_custom_sensitive_keys(self):
        data = {"custom_secret": "value12345678"}
        result = DataSanitizer.sanitize_dict(data, sensitive_keys=["custom"])
        assert "***" in result["custom_secret"]

    def test_recursive_sanitize(self):
        data = {
            "name": "test",
            "sensitive_field": {
                "token": "test_token_abc1234567890123456789012",
                "nested_non_sensitive": "hello",
            },
            "nested_config_group": {
                "password": "my_password",
                "normal_field": "world",
            },
            "list_field": [
                {"secret": "nested_secret"},
                {"normal": "ok"},
            ],
        }
        result = DataSanitizer.sanitize_dict(data)
        # 1. sensitive_field contains "sensitive", but wait, "sensitive" is not in sensitive_keys. Let's make sure it is sensitive by adding "api_key" or "secret".
        # Let's verify: we can make a key containing "secret" to test sensitive dict masking
        data["sensitive_secret_group"] = {"nested_val": "secret_val"}
        result = DataSanitizer.sanitize_dict(data)
        assert result["sensitive_secret_group"] == "***"
        assert result["sensitive_field"]["token"] == "tes***9012"

        # 2. nested_config_group contains sensitive inner keys, so password should be masked, normal_field kept
        assert result["nested_config_group"]["password"] == "***"
        assert result["nested_config_group"]["normal_field"] == "world"
        # 3. list_field has inner dicts, secret should be masked, normal kept
        assert result["list_field"][0]["secret"] == "***"
        assert result["list_field"][1]["normal"] == "ok"

    def test_additional_sensitive_keys(self):
        """SEC-M4: Additional sensitive keys should be masked"""
        keys = [
            "apikey",
            "api-key",
            "credential",
            "credentials",
            "access_token",
            "refresh_token",
            "private_key",
            "passphrase",
        ]
        for key in keys:
            data = {key: "short"}
            result = DataSanitizer.sanitize_dict(data)
            assert result[key] == "***", f"Key '{key}' should be masked"

    def test_sensitive_keys_case_insensitive(self):
        """SEC-M4: Sensitive key matching should be case-insensitive"""
        data = {"API_KEY": "short", "Token": "short", "PASSWORD": "short"}
        result = DataSanitizer.sanitize_dict(data)
        assert result["API_KEY"] == "***"
        assert result["Token"] == "***"
        assert result["PASSWORD"] == "***"

    def test_non_sensitive_key_with_registered_secret_replaced(self):
        """P3-security-Sanitize-Args-Non-String-Repr 举一反三: sanitize_dict 非敏感 key 的 str 值含已注册 secret 时应替换。

        旧实现 else 分支 `result[k] = v` 不查 _known_secrets，
        utils/diagnostics.py 生产路径调用 sanitize_dict 处理环境变量/配置，
        含 secret 的非敏感 key 名（如自定义环境变量）会泄露明文。
        """
        secret = "sk-dict-non-sensitive-key-secret"
        DataSanitizer.register_secret(secret)
        try:
            data = {"custom_env_var": secret, "normal": "value"}
            result = DataSanitizer.sanitize_dict(data)
            assert secret not in result["custom_env_var"]
            assert "***" in result["custom_env_var"]
            assert result["normal"] == "value"
        finally:
            DataSanitizer._reset_known_secrets()

    def test_list_and_nested_list_string_values_sanitized(self):
        """D20-004: list（含嵌套 list）内的字符串叶子也应应用 PII 规则。"""
        data = {
            "messages": [
                "客服电话: 13812345678",
                ["邮箱 user@example.com", ["身份证 11010119900101123X"]],
                42,
                True,
                None,
            ]
        }
        result = DataSanitizer.sanitize_dict(data)
        messages = result["messages"]
        assert "13812345678" not in messages[0]
        assert "user@example.com" not in messages[1][0]
        assert "11010119900101123X" not in messages[1][1][0]
        assert messages[2:] == [42, True, None]

    def test_nested_container_url_credentials_and_query_sanitized(self):
        """D20-004: 嵌套容器内的 URL 凭证与查询参数同样脱敏。"""
        data = {"items": [{"url": "http://user:pass@example.com/path?token=abcdef"}]}
        result = DataSanitizer.sanitize_dict(data)
        url = result["items"][0]["url"]
        assert "pass" not in url
        assert "abcdef" not in url
        assert "***" in url

    def test_tuple_and_set_containers_recursed(self):
        """D20-004: tuple/set 容器递归且保持容器类型。"""
        data = {"pair": ("13812345678", {"secret": "x"}), "tags": {"user@example.com"}}
        result = DataSanitizer.sanitize_dict(data)
        assert isinstance(result["pair"], tuple)
        assert "13812345678" not in result["pair"][0]
        assert result["pair"][1]["secret"] == "***"
        assert isinstance(result["tags"], set)
        assert not any("@" in item for item in result["tags"])

    def test_scalar_semantics_preserved(self):
        """D20-004: 非字符串标量（bool/int/float/None/bytes）语义不变。"""
        data = {"flag": True, "count": 0, "ratio": 1.5, "nothing": None, "raw": b"\x00"}
        result = DataSanitizer.sanitize_dict(data)
        assert result["flag"] is True
        assert result["count"] == 0
        assert result["ratio"] == 1.5
        assert result["nothing"] is None
        assert result["raw"] == b"\x00"

    def test_cyclic_container_does_not_recurse_forever(self):
        """D20-004: 自引用容器以占位符截断，不触发 RecursionError。"""
        loop: list = []
        loop.append(loop)
        result = DataSanitizer.sanitize_dict({"loop": loop})
        assert result["loop"][0] == "***"

    def test_deep_nesting_bounded(self):
        """D20-004: 超过最大深度的容器以占位符截断，原值不泄露。"""
        value: object = "13812345678"
        for _ in range(DataSanitizer._MAX_SANITIZE_DEPTH + 5):
            value = [value]
        result = DataSanitizer.sanitize_dict({"deep": value})
        assert "13812345678" not in repr(result)

    def test_headers_authorization_and_kv_leaks_masked(self):
        """D01-05（R9）：Authorization 头与 api_key= kv 文本均须遮蔽。"""
        data = {"headers": {"Authorization": "Bearer sk-123"}, "msg": "api_key=sk-456"}
        result = DataSanitizer.sanitize_dict(data)
        assert result["headers"]["Authorization"] == "***"
        assert "sk-456" not in result["msg"]
        assert "***" in result["msg"]

    def test_cookie_and_set_cookie_keys_masked(self):
        """D01-05（R9）：Cookie / Set-Cookie 默认按敏感键脱敏。"""
        data = {
            "headers": {
                "Cookie": "session=abc123",
                "Set-Cookie": "sid=xyz789; HttpOnly",
            }
        }
        result = DataSanitizer.sanitize_dict(data)
        assert result["headers"]["Cookie"] == "***"
        assert result["headers"]["Set-Cookie"] == "***"

    def test_kv_and_bearer_text_in_non_sensitive_key_masked(self):
        """D01-05（R9）：非敏感 key 的字符串叶子补齐键值/Bearer 规则。"""
        data = {
            "detail": "api_key=sk-live-456 token: sk-live-789",
            "auth": "Authorization: Bearer sk-live-abc",
        }
        result = DataSanitizer.sanitize_dict(data)
        assert "sk-live-456" not in result["detail"]
        assert "sk-live-789" not in result["detail"]
        assert "sk-live-abc" not in result["auth"]
        assert "Bearer ***" in result["auth"]


class TestSanitizeDictPwdPassKeys:
    """UIR-X01-102 残留：env 中的 PWD/PASS 类键须默认脱敏（R9）。

    缺陷背景：默认 `sensitive_keys` 不含 `pwd`/`pass`，`MYSQL_PWD`、`DB_PASS`
    等数据库密码环境变量原样导出到诊断包。为避免子串误伤（`COMPASS` 含 `pass`），
    pwd/pass 只按「分隔出的词段」精确匹配，不做子串匹配。
    """

    def test_pwd_and_pass_env_keys_masked(self):
        data = {"MYSQL_PWD": "mysqlsecret", "DB_PASS": "dbsecret", "SUDO_PASS": "sudosecret"}
        result = DataSanitizer.sanitize_dict(data)
        assert result["MYSQL_PWD"] == "***"
        assert result["DB_PASS"] == "***"
        assert result["SUDO_PASS"] == "***"

    def test_pwd_and_pass_keys_case_insensitive(self):
        data = {"mysql_pwd": "mysqlsecret", "db_pass": "dbsecret"}
        result = DataSanitizer.sanitize_dict(data)
        assert result["mysql_pwd"] == "***"
        assert result["db_pass"] == "***"

    def test_pwd_and_pass_camel_case_segment(self):
        """camelCase 键（dbPass）按词段拆分后命中"""
        data = {"dbPass": "dbsecret"}
        result = DataSanitizer.sanitize_dict(data)
        assert result["dbPass"] == "***"

    def test_ambiguous_pass_substrings_not_masked(self):
        """COMPASS/PASSPORT/BYPASS 等子串不应被误判为敏感键"""
        data = {"COMPASS": "value123", "PASSPORT_NO": "value456", "BYPASS": "value789"}
        result = DataSanitizer.sanitize_dict(data)
        assert result["COMPASS"] == "value123"
        assert result["PASSPORT_NO"] == "value456"
        assert result["BYPASS"] == "value789"

    def test_explicit_pwd_keyword_still_segment_scoped(self):
        """调用方显式传入 pwd/pass 时同样按词段匹配，不放大误伤面"""
        data = {"compass": "value123", "db_pwd": "dbsecret"}
        result = DataSanitizer.sanitize_dict(data, sensitive_keys=["pwd"])
        assert result["compass"] == "value123"
        assert result["db_pwd"] == "***"


class TestSanitizeArgs:
    def test_basic_args(self):
        result = DataSanitizer.sanitize_args("hello", 42)
        assert isinstance(result, tuple)

    def test_positional_string_arg_with_registered_secret_replaced(self):
        """P3-5: 位置字符串参数含已注册 secret 时应精确替换为 ***。"""
        secret = "tushare_positional_secret_abc"
        DataSanitizer.register_secret(secret)
        try:
            args, _ = DataSanitizer.sanitize_args(f"token={secret}", 42)
            assert secret not in args[0]
            assert "***" in args[0]
        finally:
            DataSanitizer._reset_known_secrets()

    def test_positional_long_string_arg_with_secret_replaced_before_truncation(self):
        """P3-5: 长字符串（>100）位置参数在 truncation 前应用 secret 替换。

        旧实现 `repr(arg)[:100]` 不查 secret，长 token 在前 50 字符内会泄露。
        """
        secret = "long_running_tushare_token_xyz_1234567890_abcdefghij"
        DataSanitizer.register_secret(secret)
        try:
            long_arg = f"prefix_padding_{secret}_suffix_padding_" * 3
            args, _ = DataSanitizer.sanitize_args(long_arg)
            assert secret not in args[0]
            assert "***" in args[0]
        finally:
            DataSanitizer._reset_known_secrets()

    def test_positional_non_string_arg_unaffected(self):
        """P3-5: 非字符串位置参数（int/dict）行为不变，不触发 secret 查找。"""
        args, _ = DataSanitizer.sanitize_args(42, [1, 2, 3], {"key": "val"})
        assert args[0] == "42"
        assert isinstance(args[1], str)
        assert isinstance(args[2], str)

    def test_positional_dataframe_arg_unaffected(self):
        """P3-5: DataFrame 位置参数仍走 sanitize_dataframe 分支。"""
        df = pd.DataFrame({"a": [1, 2]})
        args, _ = DataSanitizer.sanitize_args(df)
        assert "DataFrame" in args[0]
        assert "shape=" in args[0]

    def test_positional_dict_arg_with_registered_secret_replaced(self):
        """P3-security-Sanitize-Args-Non-String-Repr: dict 位置参数含已注册 secret 时应精确替换为 ***。

        旧实现 else 分支 `repr(arg)[:100]` 不查 secret，含 secret 字段的 dict 会泄露明文。
        """
        secret = "sk-registered-dict-secret-1234567890"
        DataSanitizer.register_secret(secret)
        try:
            args, _ = DataSanitizer.sanitize_args({"token": secret})
            assert secret not in args[0]
            assert "***" in args[0]
        finally:
            DataSanitizer._reset_known_secrets()

    def test_positional_list_arg_with_registered_secret_replaced(self):
        """P3-security-Sanitize-Args-Non-String-Repr: list 位置参数含已注册 secret 时应精确替换为 ***。"""
        secret = "sk-registered-list-secret-0987654321"
        DataSanitizer.register_secret(secret)
        try:
            args, _ = DataSanitizer.sanitize_args([secret, "normal_value"])
            assert secret not in args[0]
            assert "***" in args[0]
        finally:
            DataSanitizer._reset_known_secrets()

    def test_positional_dict_arg_with_secret_crossing_truncation_boundary(self):
        """P1 修复: secret 跨 repr()[:100] 截断边界时，先在完整 repr 上替换再截断，防止前缀泄露。

        旧实现先截断再替换，当 secret 跨 100 字符边界时，子串中只含 secret 前缀，
        `if _secret in safe_repr` 为 False，不触发替换，secret 前缀以明文保留。
        """
        secret = "sk-boundary-crossing-secret-1234567890"
        DataSanitizer.register_secret(secret)
        try:
            # 构造 dict 使 repr 前 100 字符只含 secret 前缀（secret 跨边界）
            # repr({"k": "x"*67, "t": "sk-boundary-crossing-secret-1234567890"})
            # 前 100 字符约: {'k': 'xxxx...xxx', 't': 'sk-boundary-cross (此处 secret 被截断)
            long_value = "x" * 67
            args, _ = DataSanitizer.sanitize_args({"k": long_value, "t": secret})
            # secret 的前缀不应出现在截断后的输出中（最多含 *** 的一部分）
            assert secret not in args[0]
            assert "***" in args[0]
        finally:
            DataSanitizer._reset_known_secrets()

    def test_positional_string_pii_masked(self):
        """D20-004: 位置字符串参数应用 PII 规则（不再仅替换已注册 secret）。"""
        args, _ = DataSanitizer.sanitize_args("联系 13812345678 或 user@example.com")
        assert "13812345678" not in args[0]
        assert "user@example.com" not in args[0]
        assert "***" in args[0]

    def test_positional_string_url_rules_applied(self):
        """D20-004: 位置字符串参数应用 URL 凭证与查询参数规则。"""
        args, _ = DataSanitizer.sanitize_args("GET http://user:pass@api.example.com/v1?token=abcdef")
        assert "pass" not in args[0]
        assert "abcdef" not in args[0]

    def test_positional_container_pii_masked(self):
        """D20-004: list/dict 位置参数内的字符串叶子应用 PII 规则。"""
        args, _ = DataSanitizer.sanitize_args(["13812345678", {"contact": "user@example.com"}])
        assert "13812345678" not in args[0]
        assert "user@example.com" not in args[0]

    def test_positional_tuple_and_set_pii_masked(self):
        """D20-004: tuple/set 位置参数同样递归脱敏。"""
        args, _ = DataSanitizer.sanitize_args(("13812345678", "ok"), {"user@example.com"})
        assert "13812345678" not in args[0]
        assert "user@example.com" not in args[1]

    def test_positional_dict_sensitive_key_masked(self):
        """D20-004: dict 位置参数的敏感键按 sensitive_patterns 遮蔽。"""
        args, _ = DataSanitizer.sanitize_args({"password": "short"})
        assert "short" not in args[0]
        assert "***" in args[0]

    def test_positional_none_bytes_and_numbers(self):
        """D20-004: None/bytes/bool/数字位置参数保持既有 repr 语义。"""
        args, _ = DataSanitizer.sanitize_args(None, b"raw", True, 3.5)
        assert args == ("None", "b'raw'", "True", "3.5")

    def test_positional_long_string_pii_within_truncation_window(self):
        """D20-004: 长字符串截断前对窗口内 PII 脱敏，截断标记保持。"""
        args, _ = DataSanitizer.sanitize_args("联系 13812345678 " + "x" * 200)
        assert "13812345678" not in args[0]
        assert args[0].endswith("...(truncated)")


class TestAIServiceErrorSanitization:
    """S-P1-3: Verify ai_service.py uses DataSanitizer for all exception logging.

    These tests validate BEHAVIOR: trigger exceptions containing sensitive data
    (file paths, API keys) and verify the returned error messages are sanitized.
    """

    @pytest.mark.asyncio
    async def test_analyze_top_level_failure_sanitizes_error(self):
        from services.ai_service import AIService

        svc = AIService.__new__(AIService)
        svc._is_cloud_configured = True
        svc._litellm_config = {"api_key": "test-key"}
        svc._local_model_loaded = False
        svc._supports_reasoning = False
        svc._initialized = True
        sensitive_path = "D:\\workspace\\secret\\api_key_sk-abc123.py"
        svc._chat_completion_with_failover = AsyncMock(side_effect=RuntimeError(sensitive_path))
        svc._get_prompt_dump_dir = lambda: "/tmp"

        with patch("services.ai_service.ConfigHandler") as mock_cfg:
            mock_cfg.get_ai_system_prompt.return_value = ""
            mock_cfg.get_ai_news_prompt.return_value = ""
            mock_cfg.get_setting.return_value = False
            mock_cfg.get_ai_provider.return_value = "cloud"

            with patch("services.ai_service.DataSanitizer") as mock_sanitizer:
                mock_sanitizer.sanitize_error.side_effect = lambda e: "<SANITIZED>"
                with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
                    mock_rm.return_value.get_learning_context_with_meta = AsyncMock(return_value=("", {}))
                    result = await svc.analyze_stock(
                        stock_info={"ts_code": "000001.SZ", "name": "test"},
                        tech_info={},
                        news_list=[],
                        strategy_key="value",
                    )

        assert result is not None
        assert result["error"] == "<SANITIZED>", (
            "analyze_stock must sanitize exceptions via DataSanitizer.sanitize_error, "
            f"but got raw error: {result['error']}"
        )
        assert sensitive_path not in result["error"], f"Sensitive path leaked into error result: {result['error']}"

    @pytest.mark.asyncio
    async def test_classify_all_providers_failed_sanitizes_error(self):
        from services.ai_service import AIService

        svc = AIService.__new__(AIService)
        svc._is_cloud_configured = True
        svc._litellm_config = {"api_key": "test-key"}
        svc._local_model_loaded = False
        svc._supports_reasoning = False
        svc._initialized = True
        sensitive_token = "Bearer sk-proj-LEAKED-KEY-12345"
        svc._chat_completion_with_failover = AsyncMock(side_effect=RuntimeError(sensitive_token))
        svc._get_prompt_dump_dir = lambda: "/tmp"

        with patch("services.ai_service.ConfigHandler") as mock_cfg:
            mock_cfg.get_ai_system_prompt.return_value = ""
            mock_cfg.get_ai_news_prompt.return_value = ""
            mock_cfg.get_setting.return_value = False
            mock_cfg.get_ai_provider.return_value = "cloud"

            with patch("services.ai_service.DataSanitizer") as mock_sanitizer:
                mock_sanitizer.sanitize_error.side_effect = lambda e: "<SANITIZED>"
                result = await svc.classify_news(text="test news text")

        assert result["error"] == "<SANITIZED>", (
            "classify_news must sanitize exceptions via DataSanitizer.sanitize_error, "
            f"but got raw error: {result['error']}"
        )
        assert sensitive_token not in result["error"], f"Sensitive token leaked into error result: {result['error']}"

    @pytest.mark.asyncio
    async def test_no_raw_str_e_in_error_returns(self):
        from services.ai_service import AIService

        svc = AIService.__new__(AIService)
        svc._is_cloud_configured = True
        svc._litellm_config = {"api_key": "test-key"}
        svc._local_model_loaded = False
        svc._supports_reasoning = False
        svc._initialized = True
        sensitive_data = "api_key=sk-LEAKED123&token=secret_value"
        svc._chat_completion_with_failover = AsyncMock(side_effect=RuntimeError(sensitive_data))
        svc._get_prompt_dump_dir = lambda: "/tmp"

        with patch("services.ai_service.ConfigHandler") as mock_cfg:
            mock_cfg.get_ai_system_prompt.return_value = ""
            mock_cfg.get_ai_news_prompt.return_value = ""
            mock_cfg.get_setting.return_value = False
            mock_cfg.get_ai_provider.return_value = "cloud"

            with patch("services.ai_service.DataSanitizer") as mock_sanitizer:
                mock_sanitizer.sanitize_error.side_effect = lambda e: "<SANITIZED>"
                with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
                    mock_rm.return_value.get_learning_context_with_meta = AsyncMock(return_value=("", {}))
                    result = await svc.analyze_stock(
                        stock_info={"ts_code": "000001.SZ", "name": "test"},
                        tech_info={},
                        news_list=[],
                        strategy_key="value",
                    )

        assert result is not None
        assert sensitive_data not in result["error"], (
            f"Raw str(e) leaked into error return. "
            f"Error methods must use DataSanitizer.sanitize_error(e), not str(e). "
            f"Leaked data: {result['error']}"
        )

    def test_kwargs_with_sensitive(self):
        result = DataSanitizer.sanitize_args(token="abc123456789")
        assert isinstance(result, tuple)

    @pytest.mark.asyncio
    async def test_analyze_top_level_failure_actually_sanitizes(self):
        """验证 sanitize_error 真正脱敏了敏感数据（不 mock DataSanitizer）"""
        from services.ai_service import AIService

        svc = AIService.__new__(AIService)
        svc._is_cloud_configured = True
        svc._litellm_config = {"api_key": "test-key"}
        svc._local_model_loaded = False
        svc._supports_reasoning = False
        svc._initialized = True
        sensitive = "api_key=sk-LEAKED123&token=secret_value"
        svc._chat_completion_with_failover = AsyncMock(side_effect=RuntimeError(sensitive))
        svc._get_prompt_dump_dir = lambda: "/tmp"

        with patch("services.ai_service.ConfigHandler") as mock_cfg:
            mock_cfg.get_ai_system_prompt.return_value = ""
            mock_cfg.get_ai_news_prompt.return_value = ""
            mock_cfg.get_setting.return_value = False
            mock_cfg.get_ai_provider.return_value = "cloud"
            with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
                mock_rm.return_value.get_learning_context_with_meta = AsyncMock(return_value=("", {}))
                result = await svc.analyze_stock(
                    stock_info={"ts_code": "000001.SZ", "name": "test"},
                    tech_info={},
                    news_list=[],
                    strategy_key="value",
                )

        assert result is not None
        assert "sk-LEAKED123" not in result["error"], f"Sensitive data leaked in error result: {result['error']}"
        assert "secret_value" not in result["error"], f"Sensitive data leaked in error result: {result['error']}"


class TestExcInfoDowngrade:
    """S1: Verify exc_info=True is downgraded to debug level for sensitive error paths."""

    @pytest.mark.asyncio
    async def test_analyze_all_providers_failed_no_exc_info_at_error(self, caplog):
        """error 级别不应含完整堆栈（exc_info 已降级到 debug）"""
        from services.ai_service import AIService, AIServiceUnavailableError

        svc = AIService.__new__(AIService)
        svc._is_cloud_configured = True
        svc._litellm_config = {"api_key": "test-key"}
        svc._local_model_loaded = False
        svc._supports_reasoning = False
        svc._initialized = True
        svc._chat_completion_with_failover = AsyncMock(
            side_effect=AIServiceUnavailableError("All LLM providers failed. Tried: [test-model]")
        )
        svc._get_prompt_dump_dir = lambda: "/tmp"

        with patch("services.ai_service.ConfigHandler") as mock_cfg:
            mock_cfg.get_ai_system_prompt.return_value = ""
            mock_cfg.get_ai_news_prompt.return_value = ""
            mock_cfg.get_setting.return_value = False
            mock_cfg.get_ai_provider.return_value = "cloud"
            with patch("data.persistence.review_manager.ReviewManager") as mock_rm:
                mock_rm.return_value.get_learning_context_with_meta = AsyncMock(return_value=("", {}))
                with caplog.at_level(logging.ERROR):
                    await svc.analyze_stock(
                        stock_info={"ts_code": "000001.SZ", "name": "test"},
                        tech_info={},
                        news_list=[],
                        strategy_key="value",
                    )

        for record in caplog.records:
            if record.levelno == logging.ERROR and "All providers failed" in record.message:
                assert record.exc_info is None, (
                    f"ERROR level log should not have exc_info after downgrade. Got exc_info={record.exc_info}"
                )

    @pytest.mark.asyncio
    async def test_verify_connection_sanitized_in_log(self, caplog, monkeypatch, tmp_path):
        """verify_connection 日志必须脱敏异常"""
        from services.ai_service import AIService
        from utils.egress_audit import EgressAudit

        # D06-03：verify_connection 出站前校验外发确认并写 EgressAudit——此处放行门控
        # （本用例只验证日志脱敏），并把审计落盘隔离到临时文件。
        EgressAudit._reset_singleton()
        EgressAudit._configure_for_tests(str(tmp_path / "egress_audit.jsonl"))
        monkeypatch.setattr("utils.config_handler.ConfigHandler.is_ai_local_only_mode", lambda: False)
        monkeypatch.setattr(
            "utils.config_handler.ConfigHandler.is_ai_external_acknowledged",
            lambda provider=None, *, scope_version=None: True,
        )
        svc = AIService.__new__(AIService)
        svc._is_cloud_configured = True
        svc._litellm_config = {"api_key": "test-key"}
        svc._local_model_loaded = False
        svc._supports_reasoning = False
        svc._initialized = True
        sensitive_key = "sk-LEAKED_KEY_12345"
        svc._chat_completion_litellm = AsyncMock(side_effect=RuntimeError(f"Invalid api_key: {sensitive_key}"))

        try:
            with caplog.at_level(logging.ERROR):
                with pytest.raises(RuntimeError):
                    await svc.verify_connection()

            for record in caplog.records:
                assert sensitive_key not in record.message, f"API key leaked in log: {record.message}"
        finally:
            EgressAudit._reset_singleton()


class TestPIISanitization:
    """PII 脱敏: 手机号、身份证号、邮箱检测与替换"""

    def test_phone_number_detected(self):
        text = "用户电话: 13812345678 需要联系"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "13812345678" not in result
        assert "***" in result

    def test_phone_number_with_spaces(self):
        text = "联系电话 138 1234 5678 请回复"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "138" in result
        assert "1234" in result
        assert "5678" in result

    def test_id_card_detected(self):
        text = "身份证号: 110101199001011234"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "110101199001011234" not in result
        assert "***" in result

    def test_id_card_with_x_checksum(self):
        text = "身份证: 11010119900101123X"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "11010119900101123X" not in result
        assert "***" in result

    def test_email_detected(self):
        text = "联系邮箱: test.user@example.com"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "test.user@example.com" not in result
        assert "***" in result

    def test_email_with_dash_domain(self):
        text = "邮箱: admin@my-server.co.uk"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "admin@my-server.co.uk" not in result
        assert "***" in result

    def test_stock_code_not_matched_as_phone(self):
        """股票代码不应被手机号正则误匹配"""
        text = "股票代码: 600519.SH 今日涨幅5%"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "600519" in result

    def test_order_number_not_matched_as_id(self):
        """订单号不应被身份证正则误匹配"""
        text = "订单号: 20240115001234567"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "20240115001234567" in result

    def test_multiple_pii_in_one_text(self):
        """一段文本中同时包含手机号、身份证、邮箱"""
        text = "用户信息: 手机 13812345678，身份证 11010119900101123X，邮箱 john@example.com"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "13812345678" not in result
        assert "11010119900101123X" not in result
        assert "john@example.com" not in result
        assert result.count("***") == 3

    def test_pii_in_sanitize_error(self):
        """sanitize_error 应检测异常消息中的 PII"""
        err = ValueError("用户 13812345678 登录失败，邮箱 test@example.com 未验证")
        result = DataSanitizer.sanitize_error(err)
        assert "13812345678" not in result
        assert "test@example.com" not in result

    def test_pii_in_sanitize_dict_non_sensitive_key(self):
        """sanitize_dict 非敏感 key 的 str 值含 PII 时应替换"""
        data = {"message": "客服电话: 13812345678"}
        result = DataSanitizer.sanitize_dict(data)
        assert "13812345678" not in result["message"]
        assert "***" in result["message"]

    def test_phone_at_text_boundary(self):
        """文本开头/结尾的手机号应被检测"""
        text = "13812345678 是我的电话"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "13812345678" not in result

        text2 = "请拨打 13812345678"
        result2 = DataSanitizer._sanitize_pii_text(text2)
        assert "13812345678" not in result2

    def test_short_number_not_matched(self):
        """短数字串不应被误匹配"""
        text = "价格: 1381234 (仅7位)"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "1381234" in result

    def test_bank_card_detected(self):
        """境内银行卡号应被脱敏（银联 16 位）"""
        text = "收款卡号: 6222021234567890 已绑定"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "6222021234567890" not in result
        assert "***" in result

    def test_bank_card_various_lengths(self):
        """不同位数银行卡号均被脱敏（19 位）"""
        text = "银行卡: 6222021234567890123 退款"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "6222021234567890123" not in result
        assert "***" in result

    def test_bank_card_non_bin_prefix_not_matched(self):
        """非卡 BIN 前缀（非 4/5/6/9 开头）的长数字串不应被银行卡误匹配"""
        text = "订单号: 2202 021234567890 12 待发货"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "2202" in result

    def test_credit_code_detected(self):
        """统一社会信用代码应被脱敏"""
        text = "公司信用代码: 91310110MA1K4Y1234 已完成工商登记"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "91310110MA1K4Y1234" not in result
        assert "***" in result

    def test_credit_code_detected_embedded_in_sentence(self):
        """统一社会信用代码嵌入字符串中仍被脱敏"""
        text = "统一社会信用代码 91110000MA0070PQ11 已备案"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "91110000MA0070PQ11" not in result
        assert "***" in result

    def test_credit_code_allow_other_char_classes(self):
        """信用代码允许 X/Y/W 等特殊字符集字符（含校验码）"""
        text = "信用代码: 91110000MA0070PQ1X 有效"
        result = DataSanitizer._sanitize_pii_text(text)
        assert "91110000MA0070PQ1X" not in result
        assert "***" in result

    def test_pii_includes_bank_card_and_credit_code(self):
        """银行卡号与统一社会信用代码在 sanitize_error 中也应被脱敏"""
        err = ValueError("卡号 6222021234567890 与信用代码 91310110MA1K4Y1234 已曝光")
        result = DataSanitizer.sanitize_error(err)
        assert "6222021234567890" not in result
        assert "91310110MA1K4Y1234" not in result
        assert "***" in result

    def test_multiple_pii_with_new_types(self):
        """一段文本同时包含手机、身份证、邮箱、银行卡、信用代码"""
        text = (
            "用户 13812345678，身份证 11010119900101123X，邮箱 a@b.com，"
            "卡 6222021234567890，信用代码 91310110MA1K4Y1234"
        )
        result = DataSanitizer._sanitize_pii_text(text)
        assert "13812345678" not in result
        assert "11010119900101123X" not in result
        assert "a@b.com" not in result
        assert "6222021234567890" not in result
        assert "91310110MA1K4Y1234" not in result
        assert result.count("***") >= 5


class TestSanitizePaths:
    """review05-E9: sanitize_paths 对文本中的 Windows/Unix 路径脱敏"""

    def test_windows_path(self):
        """Windows 路径替换为 <PATH>，含用户名路径不泄露"""
        text = "Error in C:\\Users\\admin\\app\\file.py at line 5"
        result = DataSanitizer.sanitize_paths(text)
        assert "C:\\Users\\admin\\app\\file.py" not in result
        assert "<PATH>" in result

    def test_unix_path(self):
        """Unix 绝对路径替换为 <PATH>"""
        text = "Error in /home/admin/app/file.py at line 5"
        result = DataSanitizer.sanitize_paths(text)
        assert "/home/admin/app/file.py" not in result
        assert "<PATH>" in result

    def test_multiple_paths(self):
        """同一文本中多个路径均被替换"""
        text = "D:\\src\\main.py and /opt/proj/lib.py"
        result = DataSanitizer.sanitize_paths(text)
        assert result.count("<PATH>") == 2

    def test_no_path_unchanged(self):
        """无路径文本不做替换"""
        text = "no path here, just text"
        assert DataSanitizer.sanitize_paths(text) == text


class TestFormatterPathSanitization:
    """review05-E9: Formatter.formatException 输出的 traceback 中路径被替换为 <PATH>"""

    @staticmethod
    def _raise_and_capture():
        try:
            raise ValueError("boom")
        except ValueError:
            import sys

            return sys.exc_info()

    def test_text_formatter_sanitizes_traceback_path(self):
        import os

        from utils.logger import _SanitizingFormatter

        ei = self._raise_and_capture()
        out = _SanitizingFormatter().formatException(ei)
        assert "Traceback" in out
        assert os.path.abspath(__file__) not in out, f"测试文件路径泄漏进 traceback: {out}"
        assert "<PATH>" in out

    def test_json_formatter_sanitizes_traceback_path(self):
        import os

        from utils.logger import JSONFormatter

        ei = self._raise_and_capture()
        out = JSONFormatter().formatException(ei)
        assert "Traceback" in out
        assert os.path.abspath(__file__) not in out, f"测试文件路径泄漏进 traceback: {out}"
        assert "<PATH>" in out


class TestBareTokenFallback:
    """review05-E8: 兜底裸 token 检测（无 key= / URL / JSON 前缀时的最后防线）。

    匹配长度 32-64 的连续字母数字串，采用部分遮蔽（保留首尾各 4 位）
    降低误报率；register_secret 精确匹配优先，此规则只兜底未注册的裸 token。
    """

    def test_bare_token_masked_partially(self):
        """32-64 位连续字母数字裸串应部分遮蔽，保留首尾各 4 位"""
        token = "AbC3def8Gh0jKlMn2pQr5sTuVwXyZ9012345"
        assert 32 <= len(token) <= 64
        result = DataSanitizer.sanitize_error(f"tushare {token} 校验失败")
        assert token not in result
        assert f"{token[:4]}***{token[-4:]}" in result

    def test_short_alnum_not_matched(self):
        """长度 < 32 的字母数字串不应被兜底规则命中（避免误报）"""
        short = "A1b2C3d4E5f6G7h8"  # 16 位
        result = DataSanitizer.sanitize_error(f"标识符 {short} 正常")
        assert short in result
        assert "***" not in result

    def test_boundary_31_not_matched(self):
        """恰为 31 位的字母数字串不应被命中"""
        token = "A" * 31
        result = DataSanitizer.sanitize_error(f"ref {token} ok")
        assert token in result

    def test_boundary_32_matched(self):
        """恰为 32 位的字母数字串应被命中并部分遮蔽"""
        token = "A" * 32
        result = DataSanitizer.sanitize_error(f"ref {token} ok")
        assert token not in result
        assert f"{token[:4]}***{token[-4:]}" in result

    def test_identifier_with_underscore_not_matched(self):
        """含下划线的标识符因下划线为分隔边界，不应被整体命中"""
        ident = "some_very_long_identifier_1234567890_abcdefghijklmno"
        # 去掉下划线后最长的连续 alnum 段 < 32
        result = DataSanitizer.sanitize_error(f"ident {ident}")
        assert ident in result

    def test_masked_in_traceback(self):
        """traceback 中的裸 token 也应被遮蔽（与主流程一致）"""
        token = "5tGh9jKlMn2pQr5sTuVwXyZ9012345678AbCdEf"  # 40 位
        assert 32 <= len(token) <= 64
        try:
            raise RuntimeError(f"auth fail: {token}")
        except RuntimeError as e:
            result = DataSanitizer.sanitize_error(e, show_traceback=True)
            assert token not in result
            assert f"{token[:4]}***{token[-4:]}" in result

    def test_pii_number_not_masked(self):
        """PII 数字串（身份证/手机号）不应因兜底规则二次损坏"""
        text = "身份证 11010119900101123X 与 13812345678 均受 PII 规则保护"
        result = DataSanitizer.sanitize_error(ValueError(text))
        assert "11010119900101123X" not in result


def test_sanitizers_import_does_not_load_pandas(tmp_path, monkeypatch):
    """PRF-01: utils.sanitizers 顶层不再因 pandas 而成为重依赖枢纽。

    断言在 pandas 未加载的子进程中 import utils.sanitizers 不会连带加载 pandas，
    且 `_is_dataframe` 在 pandas 未加载时对非 DataFrame 对象返回 False（语义等价）。
    通过独立子进程执行，避免当前测试进程已导入 pandas 造成干扰。
    """
    subprocess_code = (
        "import sys\n"
        "from utils.sanitizers import _is_dataframe\n"
        "assert 'pandas' not in sys.modules, 'sanitizers import 不应加载 pandas'\n"
        "assert _is_dataframe({'a': 1}) is False\n"
        "assert _is_dataframe(None) is False\n"
        "assert _is_dataframe('str') is False\n"
        "print('OK: pandas not loaded')\n"
    )
    # test_sanitizers.py 位于 tests/unit/utils/，上溯 3 级即仓库根，用作子进程 cwd
    # 以保证子进程从 PR 源根解析 utils.sanitizers，而非继承父进程 cwd。
    _repo_root = Path(__file__).resolve().parents[3]
    result = subprocess.run(
        [sys.executable, "-c", subprocess_code],
        capture_output=True,
        text=True,
        cwd=str(_repo_root),
    )
    assert result.returncode == 0, f"子进程失败: {result.stderr or result.stdout}"
    assert "OK: pandas not loaded" in result.stdout


# D1-06 / R9：SQLAlchemy 绑定参数块剔除。测试内凭据均为显式构造值，非真实密钥（R10）。
_TEST_BOUND_SECRET = "my-pin"
_TEST_DSN_PASSWORD = "fake-dsn-password"


class _FakePgError(Exception):
    """模拟 asyncpg 驱动异常（带 sqlstate 属性）。"""

    sqlstate: str

    def __init__(self, message: str, sqlstate: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


def _make_dbapi_error():
    """构造携带短凭据与连接串的 SQLAlchemy DBAPIError。"""
    from sqlalchemy.exc import DBAPIError

    orig = _FakePgError(
        'duplicate key value violates unique constraint "app_state_pkey"; '
        f"dsn=postgresql+asyncpg://app_user:{_TEST_DSN_PASSWORD}@db.internal:5432/qtrading",
        "23505",
    )
    return DBAPIError(
        "INSERT INTO app_state (config_key, config_value) VALUES ($1, $2)",
        ("config_key", _TEST_BOUND_SECRET),
        orig,
    )


class TestSanitizeDbError:
    """D1-06：DB 异常文本中的绑定参数与连接串凭据必须剔除。"""

    def test_sanitize_error_strips_parameters_block(self):
        text = DataSanitizer.sanitize_error(_make_dbapi_error())
        assert _TEST_BOUND_SECRET not in text
        assert "[parameters" not in text
        assert "Background on this error" not in text
        assert "duplicate key value violates unique constraint" in text
        assert _TEST_DSN_PASSWORD not in text

    def test_sanitize_db_error_keeps_class_and_sqlstate(self):
        summary = DataSanitizer.sanitize_db_error(_make_dbapi_error())
        assert summary.startswith("DBAPIError (sqlstate=23505):")
        assert _TEST_BOUND_SECRET not in summary
        assert "[parameters" not in summary
        assert _TEST_DSN_PASSWORD not in summary

    def test_sanitize_db_error_accepts_plain_string(self):
        assert DataSanitizer.sanitize_db_error("plain failure") == "str: plain failure"

    def test_sanitize_error_traceback_strips_parameters_block(self):
        try:
            raise _make_dbapi_error()
        except Exception as exc:
            text = DataSanitizer.sanitize_error(exc, show_traceback=True)

        assert "Traceback" in text
        assert _TEST_BOUND_SECRET not in text
        assert "[parameters" not in text

    def test_sanitize_db_error_truncates_long_text(self):
        summary = DataSanitizer.sanitize_db_error("x" * 5000)
        assert len(summary) < 700
        assert summary.endswith("...(truncated)")
