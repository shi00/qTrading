"""EmbeddedPostgresService 单元测试（Phase 2 §5.1 红灯翻绿 + §5.2 扩展）。

Mock 策略：fake_paths fixture 提供一个用 Python 写的 mock sidecar 脚本（输出
FAKE_READY JSON + 写 password 到 password_file + 等 stdin EOF 退出），通过
平台包装器（.bat/.sh）使其可执行。service.start() 真实 Popen 该脚本，
验证 sidecar 协议解析端到端正确。

测试分组（共 44 个）：
- TestEmbeddedPostgresServiceStart: 1 TDD + 14 start 协议 = 15 个
- TestEmbeddedPostgresServiceStop: 1 TDD + 15 stop 行为 = 16 个
- TestEmbeddedPostgresServiceSingleton: 2 TDD = 2 个
- TestEmbeddedPostgresServiceFromConfig: 1 TDD = 1 个
- TestEmbeddedPostgresServiceLog: 10 个日志测试 = 10 个
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import subprocess
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from utils.sanitizers import DataSanitizer

FAKE_READY = {
    "schema": "qtrading.embedded_postgres.run.ready.v1",
    "status": "running",
    "postgres_version": "16.14.0",
    "host": "127.0.0.1",
    "port": 55432,
    "database": "qtrading",
    "username": "postgres",
    "password_source": "password_file",
    "url": "postgresql://postgres:***@127.0.0.1:55432/qtrading",
    "data_dir": "C:/fake/postgres/16/data",
    "sidecar_pid": 12340,
    "pid": 12345,
}

# mock sidecar Python 脚本：解析 run 参数 → 写 password → 输出 ready JSON → 等 stdin EOF。
# 跨平台，通过 .bat（Windows）/.sh（Unix）包装器调用。
_MOCK_SIDECAR_PY = """import argparse, json, os, sys

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command")
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--install-dir")
    parser.add_argument("--password-file")
    parser.add_argument("--database", default="qtrading")
    parser.add_argument("--username", default="qtrading")
    parser.add_argument("--listen", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--log-file")
    parser.add_argument("--parent-pid", type=int)
    args = parser.parse_args()

    if args.command != "run":
        sys.exit(2)

    if args.password_file:
        os.makedirs(os.path.dirname(args.password_file) or ".", exist_ok=True)
        with open(args.password_file, "w", encoding="utf-8") as f:
            f.write("mock_pg_password_55432")

    ready = {
        "schema": "qtrading.embedded_postgres.run.ready.v1",
        "status": "running",
        "postgres_version": "16.14.0-mock",
        "host": args.listen,
        "port": 55432,
        "database": args.database,
        "username": args.username,
        "password_source": "password_file",
        "url": "postgresql://" + args.username + ":***@" + args.listen + ":55432/" + args.database,
        "data_dir": args.data_dir,
        "sidecar_pid": os.getpid(),
        "pid": os.getpid(),
    }
    sys.stdout.write(json.dumps(ready) + "\\n")
    sys.stdout.flush()

    # 等 stdin EOF 触发 graceful stop
    try:
        sys.stdin.read()
    except Exception:
        pass
    sys.exit(0)

if __name__ == "__main__":
    main()
"""


@pytest.fixture
def fake_paths(tmp_path: Path) -> dict[str, Path]:
    """提供 sidecar/data/install 三类临时路径桩 + mock sidecar 脚本。

    mock sidecar 跨平台：写 mock_sidecar.py + 平台包装器（.bat/.sh）作为 sidecar_binary。
    """
    mock_sidecar_py = tmp_path / "mock_sidecar.py"
    mock_sidecar_py.write_text(_MOCK_SIDECAR_PY, encoding="utf-8")

    if os.name == "nt":
        sidecar = tmp_path / "qtrading-pg-sidecar.bat"
        # %~dp0 是 .bat 所在目录（含尾部 \）；%* 透传所有参数
        sidecar.write_text(
            f'@python -I "{mock_sidecar_py}" %*\n',
            encoding="utf-8",
        )
    else:
        sidecar = tmp_path / "qtrading-pg-sidecar.sh"
        sidecar.write_text(
            f'#!/bin/sh\nexec python3 -I "{mock_sidecar_py}" "$@"\n',
            encoding="utf-8",
        )
        sidecar.chmod(0o755)

    return {
        "sidecar_binary": sidecar,
        "data_dir": tmp_path / "postgres" / "16" / "data",
        "install_dir": tmp_path / "postgres" / "16" / "install",
    }


@pytest.fixture
def fake_ready_line() -> bytes:
    return (json.dumps(FAKE_READY) + "\n").encode()


class _FakeStdin:
    """Fake stdin for Popen mock."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeStdout:
    """Fake stdout for Popen mock. Returns preset line once, then EOF.

    真实管道 readline() 在对端关闭后返回 ""（EOF）。
    若永不 EOF，service.py 的 reader thread 会死循环把同一行写到
    sidecar.stdout.log，单次测试可产生 GB 级垃圾文件（实测 6GB+）。
    """

    def __init__(self, line: str = "") -> None:
        self._line = line
        self._returned = False

    def readline(self) -> str:
        if self._returned:
            return ""  # EOF
        self._returned = True
        return self._line


class _FakeStderr:
    """Fake stderr for Popen mock. Yields preset lines then EOF."""

    def __init__(self, lines: list[str] | None = None) -> None:
        # 每行保留尾部换行（与真实 readline 行为一致）
        self._lines = list(lines or [])
        self._idx = 0

    def readline(self) -> str:
        if self._idx >= len(self._lines):
            return ""  # EOF
        line = self._lines[self._idx]
        self._idx += 1
        return line if line.endswith("\n") else line + "\n"


class _FakePopen:
    """Fake subprocess.Popen for unit tests.

    Records argv, provides stdin/stdout mock, supports wait/kill/poll.
    """

    instances: list[_FakePopen] = []

    def __init__(
        self,
        cmd: list[str],
        *,
        stdin=None,
        stdout=None,
        stderr=None,
        text=False,
        encoding=None,
        errors=None,
        bufsize=0,
        **kwargs,
    ) -> None:
        self.argv = list(cmd)
        self.stdin = _FakeStdin()
        self._stdout_line = ""
        self._wait_side_effect = None
        self._wait_exit_code = 0
        self._wait_calls = 0
        self._kill_calls = 0
        self._poll_value: int | None = None
        # stderr=None 对应真实 Popen(stderr=subprocess.PIPE) 返回的管道；
        # 测试需通过 set_stderr_lines 注入内容。stderr=<file handle> 表示直接重定向。
        self.stderr = stderr if stderr is not None else _FakeStderr([])
        _FakePopen.instances.append(self)

    def set_stdout_line(self, line: str) -> None:
        self._stdout_line = line
        self.stdout = _FakeStdout(line)

    def set_stderr_lines(self, lines: list[str]) -> None:
        """注入 stderr 内容（替换 _FakeStderr 实例）。"""
        self.stderr = _FakeStderr(lines)

    def set_wait_side_effect(self, exc: Exception) -> None:
        self._wait_side_effect = exc

    def set_wait_exit_code(self, code: int) -> None:
        """设置 wait 正常返回的退出码（D07-003：模拟 sidecar exit 0 / 非零）。"""
        self._wait_exit_code = code

    def wait(self, timeout: float | None = None) -> int:
        self._wait_calls += 1
        if self._wait_side_effect is not None and self._wait_calls == 1:
            raise self._wait_side_effect
        return self._wait_exit_code

    def kill(self) -> None:
        self._kill_calls += 1

    def poll(self) -> int | None:
        return self._poll_value

    def set_poll(self, value: int | None) -> None:
        self._poll_value = value


@pytest.fixture(autouse=True)
def _reset_popen_instances() -> Iterator[None]:
    """每个测试前清空 FakePopen 实例记录 + 清理全局 logger handler 隔离。"""
    _FakePopen.instances.clear()
    # 清理 qtrading.embedded_postgres logger 的 _embedded_pg_handler，避免跨测试残留
    _svc_logger = logging.getLogger("qtrading.embedded_postgres")
    for h in list(_svc_logger.handlers):
        if getattr(h, "_embedded_pg_handler", False):
            _svc_logger.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
    # R9: 清空 DataSanitizer._known_secrets，避免 start() 注册的 URL 跨测试残留
    DataSanitizer._reset_known_secrets()
    yield
    _FakePopen.instances.clear()
    # 测试后再清理一次，避免泄漏到下一个测试
    for h in list(_svc_logger.handlers):
        if getattr(h, "_embedded_pg_handler", False):
            _svc_logger.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
    DataSanitizer._reset_known_secrets()


# =============================================================================
# TestEmbeddedPostgresServiceStart: 1 TDD + 12 start 协议测试 = 13 个
# =============================================================================
class TestEmbeddedPostgresServiceStart:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_returns_connection_info(self, fake_paths) -> None:
        """TDD 红灯翻绿：start 返回 ConnectionInfo（.url/.port）。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        service = EmbeddedPostgresService(**fake_paths)
        try:
            info = await service.start()
            assert info.url.startswith("postgresql+asyncpg://")
            assert info.port == FAKE_READY["port"]
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_spawns_sidecar_with_expected_args(self, fake_paths, monkeypatch) -> None:
        """start 调 Popen 时 argv 含全部必需参数。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:
            with patch.object(svc_module.subprocess, "Popen", _FakePopen):
                fake = _FakePopen.instances[-1] if _FakePopen.instances else None
                # 先 setup FakePopen，再调 start
                popen_call_count = {"n": 0}
                original_popen = _FakePopen

                def popen_factory(*args, **kwargs):
                    popen_call_count["n"] += 1
                    inst = original_popen(*args, **kwargs)
                    inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                    # 写 password_file
                    runtime_dir = fake_paths["data_dir"].parent / "runtime"
                    runtime_dir.mkdir(parents=True, exist_ok=True)
                    (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                    return inst

                with patch.object(svc_module.subprocess, "Popen", popen_factory):
                    info = await service.start()
                    assert info.port == FAKE_READY["port"]
                    assert popen_call_count["n"] == 1
                    fake = _FakePopen.instances[-1]
                    argv = fake.argv
                    assert "run" in argv
                    assert "--data-dir" in argv
                    assert "--install-dir" in argv
                    assert "--password-file" in argv
                    assert "--database" in argv
                    assert "--username" in argv
                    assert "--listen" in argv
                    assert "--log-file" in argv
                    assert "--parent-pid" in argv
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_passes_current_pid_as_parent_pid(self, fake_paths) -> None:
        """argv 中 --parent-pid == os.getpid()。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:
            captured_argv = []

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                captured_argv.extend(cmd)
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                await service.start()
                pid_idx = captured_argv.index("--parent-pid")
                assert captured_argv[pid_idx + 1] == str(os.getpid())
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_popen_passes_creation_flags(self, fake_paths) -> None:
        """Popen 必须传 creationflags=_SIDECAR_CREATION_FLAGS（Windows 防弹控制台窗）。"""
        from data.persistence.embedded_postgres import service as svc_module

        captured_kwargs: dict[str, object] = {}

        def popen_factory(cmd, **kwargs):
            captured_kwargs.update(kwargs)
            inst = _FakePopen(cmd, **kwargs)
            inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
            runtime_dir = fake_paths["data_dir"].parent / "runtime"
            runtime_dir.mkdir(parents=True, exist_ok=True)
            (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
            return inst

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:
            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                await service.start()
        finally:
            await service.stop()

        assert captured_kwargs.get("creationflags") == svc_module._SIDECAR_CREATION_FLAGS

    @pytest.mark.skipif(os.name != "nt", reason="CREATE_NO_WINDOW 语义仅 Windows")
    def test_sidecar_creation_flags_on_windows(self) -> None:
        """Windows 平台常量必须等于 subprocess.CREATE_NO_WINDOW（GUI 拉起 console 子系统 sidecar 防弹窗）。"""
        import subprocess as _subprocess

        from data.persistence.embedded_postgres import service as svc_module

        assert svc_module._SIDECAR_CREATION_FLAGS == _subprocess.CREATE_NO_WINDOW

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_reads_first_stdout_line_as_json(self, fake_paths) -> None:
        """start 读 stdout 首行 JSON 解析成功。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                info = await service.start()
                assert info.port == FAKE_READY["port"]
                assert info.pid == FAKE_READY["pid"]
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_rejects_invalid_json(self, fake_paths) -> None:
        """stdout 返回非 JSON → raise EmbeddedPostgresStartError + 清理子进程（MD13-01 graceful 路径）。"""
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line("not a json\n")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                with pytest.raises(EmbeddedPostgresStartError, match="JSON parse failed"):
                    await service.start()
                # MD13-01: _cleanup_failed_start 先关 stdin 触发 graceful，wait 成功则无需 kill
                assert any(inst.stdin.closed and inst._wait_calls > 0 for inst in _FakePopen.instances)
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_rejects_missing_required_fields(self, fake_paths) -> None:
        """缺 port 字段 → raise EmbeddedPostgresStartError。"""
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:
            invalid_ready = {k: v for k, v in FAKE_READY.items() if k != "port"}

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(invalid_ready) + "\n")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                with pytest.raises(EmbeddedPostgresStartError, match="invalid port"):
                    await service.start()
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_rejects_status_not_running(self, fake_paths) -> None:
        """status != 'running' → raise EmbeddedPostgresStartError。"""
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:
            invalid_ready = dict(FAKE_READY)
            invalid_ready["status"] = "starting"

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(invalid_ready) + "\n")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                with pytest.raises(EmbeddedPostgresStartError, match="unexpected ready status"):
                    await service.start()
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_rejects_port_zero(self, fake_paths) -> None:
        """port=0 → raise EmbeddedPostgresStartError。"""
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:
            invalid_ready = dict(FAKE_READY)
            invalid_ready["port"] = 0

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(invalid_ready) + "\n")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                with pytest.raises(EmbeddedPostgresStartError, match="invalid port"):
                    await service.start()
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_reads_password_from_password_file(self, fake_paths) -> None:
        """URL 中含 password_file 写入的密码。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                info = await service.start()
                assert "mock_pg_password_55432" in info.url
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_constructs_asyncpg_url(self, fake_paths) -> None:
        """URL 以 postgresql+asyncpg:// 开头。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                info = await service.start()
                assert info.url.startswith("postgresql+asyncpg://")
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_ipv6_listen_url_is_bracketed(self, fake_paths) -> None:
        """IPv6 监听地址必须渲染为 `@[::1]:port`，否则 create_async_engine 解析崩溃。"""
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        EmbeddedPostgresService._reset_singleton()
        service = svc_module.EmbeddedPostgresService(**fake_paths, listen="::1")
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps({**FAKE_READY, "host": "::1"}) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                info = await service.start()
                assert "@[::1]:55432/" in info.url
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_wildcard_listen_uses_loopback_for_client_url(self, fake_paths) -> None:
        """通配监听地址（0.0.0.0）不是可连接的单目标地址，URL 必须改用回环地址。"""
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        EmbeddedPostgresService._reset_singleton()
        service = svc_module.EmbeddedPostgresService(**fake_paths, listen="0.0.0.0")
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps({**FAKE_READY, "host": "0.0.0.0"}) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                info = await service.start()
                assert "@127.0.0.1:55432/" in info.url
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_stores_connection_info(self, fake_paths) -> None:
        """start 后 _connection_info 非 None 且 port 匹配。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                await service.start()
                assert service._connection_info is not None
                assert service._connection_info.port == FAKE_READY["port"]
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_cleans_up_child_on_failure(self, fake_paths) -> None:
        """解析失败时子进程被清理（MD13-01: graceful 关 stdin + wait，成功则不 kill）。"""
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line("not a json\n")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                with pytest.raises(EmbeddedPostgresStartError, match="JSON parse failed"):
                    await service.start()
                # MD13-01: _cleanup_failed_start 关 stdin + graceful wait；fake wait 立即成功 → 无 kill
                fake = _FakePopen.instances[-1]
                assert fake.stdin.closed
                assert fake._wait_calls >= 1
                assert fake._kill_calls == 0
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_cleanup_kills_after_graceful_timeout(self, fake_paths) -> None:
        """MD13-01: graceful wait 超时（sidecar 无响应）→ kill 兜底 + 二次 wait。"""
        import subprocess

        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line("not a json\n")
                # 第一次 wait（graceful）抛超时 → kill → 第二次 wait 成功返回 0
                inst.set_wait_side_effect(subprocess.TimeoutExpired(cmd=["fake"], timeout=5))
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                with pytest.raises(EmbeddedPostgresStartError, match="JSON parse failed"):
                    await service.start()
                fake = _FakePopen.instances[-1]
                assert fake.stdin.closed, "kill 兜底前必须已关 stdin（触发 sidecar graceful 契约）"
                assert fake._kill_calls == 1
                assert fake._wait_calls == 2
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_propagates_cancelled_error(self, fake_paths, monkeypatch) -> None:
        """取消先于工作线程执行：CancelledError 透传（R2），不泄漏进程。

        D16-R02：to_thread 立即抛 CancelledError 时工作项可能从未执行；
        取消路径通过取消令牌 + 完成握手收尾，此窗口不会创建进程，
        也不应在实例上做阻塞式清理（清理在事件循环外完成）。
        """
        import asyncio

        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)

        async def raise_cancelled(func, *args, **kwargs):
            raise asyncio.CancelledError()

        try:
            monkeypatch.setattr(asyncio, "to_thread", raise_cancelled)
            # CancelledError 无消息可 match；用 as exc_info 捕获后断言类型（R2 红线验证）
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await service.start()
            assert isinstance(exc_info.value, asyncio.CancelledError)
            assert service._process is None
            assert service._connection_info is None
        finally:
            # 先恢复 asyncio.to_thread，再调 stop 避免被 mock 影响
            monkeypatch.undo()
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_registers_url_secret(self, fake_paths) -> None:
        """R9: start() 构造 URL 后必须调 DataSanitizer.register_secret(url)。

        验证：
        1. start() 后 info.url 已注册到 DataSanitizer._known_secrets
        2. DataSanitizer.sanitize_error 能将该 URL 中的密码替换为 ***
        """
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                # 写入长度 >= 8 的密码以满足 _MIN_SECRET_LEN 阈值
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                info = await service.start()
                # 断言 1: URL 已注册到 _known_secrets
                assert info.url in DataSanitizer._known_secrets, (
                    f"URL 未注册到 DataSanitizer._known_secrets: {info.url}"
                )
                # 断言 2: sanitize_error 能精确替换该 URL 中的密码
                error_msg = f"connect failed: {info.url}"
                sanitized = DataSanitizer.sanitize_error(error_msg)
                assert info.url not in sanitized, f"sanitize_error 未脱敏 URL，原始 URL 仍存在于: {sanitized}"
                assert "mock_pg_password_55432" not in sanitized, f"sanitize_error 未脱敏密码: {sanitized}"
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_registers_password_secret(self, fake_paths) -> None:
        """R9: start() 构造 URL 后必须调 DataSanitizer.register_secret(password)。

        验证：
        1. start() 后 password 已注册到 DataSanitizer._known_secrets
        2. DataSanitizer.sanitize_error 能将裸密码（非 URL 中）替换为 ***

        场景：sidecar panic 输出中可能含裸密码（非完整 URL），需精确脱敏。
        spec.md §1.5 Secret 注册契约：password 必须单独注册。
        """
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                await service.start()
                # 断言 1: 裸密码已注册到 _known_secrets
                assert "mock_pg_password_55432" in DataSanitizer._known_secrets, (
                    "password 未注册到 DataSanitizer._known_secrets"
                )
                # 断言 2: sanitize_error 能脱敏裸密码（非 URL 中的密码）
                error_msg = "FATAL: auth failed for user postgres, password=mock_pg_password_55432"
                sanitized = DataSanitizer.sanitize_error(error_msg)
                assert "mock_pg_password_55432" not in sanitized, f"sanitize_error 未脱敏裸密码: {sanitized}"
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_concurrent_returns_same_connection_info(self, fake_paths) -> None:
        """H5: 两个协程并发 await service.start() → 返回同一 ConnectionInfo，Popen 仅调用 1 次。

        验证双检锁 + _start_lock 串行化的正确性：
        1. 并发调用 start() 返回同一 ConnectionInfo 对象（is 比较）
        2. Popen 仅被调用 1 次（避免双 Popen）
        3. URL / port 字段与 FAKE_READY 一致
        """
        import asyncio

        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        popen_call_count = {"n": 0}
        popen_call_lock = threading.Lock()

        def popen_factory(cmd, **kwargs):
            with popen_call_lock:
                popen_call_count["n"] += 1
            inst = _FakePopen(cmd, **kwargs)
            inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
            runtime_dir = fake_paths["data_dir"].parent / "runtime"
            runtime_dir.mkdir(parents=True, exist_ok=True)
            (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
            return inst

        try:
            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                info1, info2 = await asyncio.gather(service.start(), service.start())
                assert info1 is info2, f"期望两个协程返回同一 ConnectionInfo，实际：{info1!r} vs {info2!r}"
                assert info1.port == FAKE_READY["port"]
                assert popen_call_count["n"] == 1, (
                    f"期望 Popen 仅调用 1 次（H5 双检锁防双 Popen），实际：{popen_call_count['n']}"
                )
        finally:
            await service.stop()

    def test_start_stop_share_same_rlock(self, fake_paths) -> None:
        """review03-C18: start 与 stop 状态变迁共用同一 RLock，契约不再依赖调用方串行。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        assert isinstance(service._lock, type(threading.RLock())), "cls._lock 必须为 RLock（可重入）"
        assert not hasattr(service, "_start_lock"), "独立 _start_lock 应已移除（统一为 cls._lock）"
        # 结构验证：stop_sync 使用的锁即 start 使用的锁（同一 RLock）
        assert svc_module.EmbeddedPostgresService._lock is service._lock

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_stdout_reader_task_started_after_start(self, fake_paths) -> None:
        """M9: start() 后启动 daemon 线程读 stdout 写入 sidecar.stdout.log。

        验证：
        1. start() 后 sidecar.stdout.log 文件存在（reader 线程启动并 open 文件）
        2. ConnectionInfo 含 M4 扩展字段（postgres_version/host/sidecar_pid/password_source）

        注意：真实管道下 ready JSON 被 service.start() 主流程 readline 消费，
        reader thread 接管后读到的是 ready 之后的 stdout 事件。
        mock sidecar ready 后不再写 stdout，故 sidecar.stdout.log 内容为空（EOF 立即触发）。
        """
        import time

        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                info = await service.start()
                # M4 断言: 扩展字段已从 ready JSON 解析
                assert info.postgres_version == FAKE_READY["postgres_version"], (
                    f"postgres_version 字段错误，实际：{info.postgres_version!r}"
                )
                assert info.host == FAKE_READY["host"], f"host 字段错误，实际：{info.host!r}"
                assert info.sidecar_pid == FAKE_READY["sidecar_pid"], (
                    f"sidecar_pid 字段错误，实际：{info.sidecar_pid!r}"
                )
                assert info.password_source == FAKE_READY["password_source"], (
                    f"password_source 字段错误，实际：{info.password_source!r}"
                )
                # M9 断言: 等 reader 线程启动并创建 sidecar.stdout.log（最多 2s）
                stdout_log = service._log_dir / "sidecar.stdout.log"
                for _ in range(20):
                    if stdout_log.exists():
                        break
                    time.sleep(0.1)
                assert stdout_log.exists(), f"M9: start() 后应创建 sidecar.stdout.log，实际未存在：{stdout_log}"
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_restart_after_sidecar_death_closes_stale_stderr_file(self, fake_paths) -> None:
        """M09-F2: sidecar 崩溃后再次 start（重启路径）→ 上一次的 _stderr_file 句柄被关闭。

        回归验证：重启路径 _start_sync_impl 开头调 _cleanup_failed_start()，
        关闭残留 stderr 归档句柄后再打开新句柄，避免旧句柄被覆盖引用而泄漏。
        """
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                await service.start()
                stale_file = service._stderr_file
                assert stale_file is not None, "首次 start 后 _stderr_file 应为已打开句柄"

                # 模拟 sidecar 崩溃退出（poll 返回非 None）
                first_fake = _FakePopen.instances[0]
                first_fake.set_poll(1)

                # 重启路径：再次 start 应清理残留（关闭旧句柄）并成功启动
                info = await service.start()
                assert info.port == FAKE_READY["port"]
                # 关键断言：旧句柄已被关闭（修复前被覆盖引用，永不关闭 → 泄漏）
                assert stale_file.closed, "M09-F2: 重启路径必须关闭上一次残留的 _stderr_file 句柄"
                assert service._stderr_file is not None and service._stderr_file is not stale_file
                # 旧的已死 fake 进程应被清理（MD13-01: graceful 关 stdin + wait；已死进程 wait 立即返回，无 kill）
                assert first_fake.stdin.closed
                assert first_fake._wait_calls >= 1
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_rejects_non_numeric_port(self, fake_paths) -> None:
        """M09-F4: ready JSON port 非数值 → EmbeddedPostgresStartError（非裸 ValueError）。"""
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:
            invalid_ready = dict(FAKE_READY)
            invalid_ready["port"] = "not-a-number"

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(invalid_ready) + "\n")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                with pytest.raises(EmbeddedPostgresStartError, match="invalid numeric field"):
                    await service.start()
                # 启动失败必须清理子进程（MD13-01: graceful 关 stdin + wait）
                assert any(inst.stdin.closed and inst._wait_calls > 0 for inst in _FakePopen.instances)
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_tolerates_non_numeric_sidecar_pid(self, fake_paths) -> None:
        """M09-F4: sidecar_pid 扩展字段非数值 → 降级为 0，不杀健康进程、start 成功。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:
            ready = dict(FAKE_READY)
            ready["sidecar_pid"] = "garbage"

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(ready) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                info = await service.start()
                assert info.port == FAKE_READY["port"]
                assert info.sidecar_pid == 0
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_start_redacts_secrets_in_non_json_ready_line(self, fake_paths) -> None:
        """M09-F5: ready 行非 JSON 且含已注册密码 → 异常消息中密码被脱敏。"""
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:
            DataSanitizer.register_secret("mock_pg_password_55432")

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line('truncated output password=mock_pg_password_55432 port=55432"\n')
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                with pytest.raises(EmbeddedPostgresStartError) as exc_info:
                    await service.start()
                assert "mock_pg_password_55432" not in str(exc_info.value), (
                    f"M09-F5: 异常消息泄露明文密码: {exc_info.value}"
                )
                assert "JSON parse failed" in str(exc_info.value)
        finally:
            await service.stop()


# =============================================================================
# TestEmbeddedPostgresServiceStop: 1 TDD + 15 stop 行为测试 = 16 个
# =============================================================================
class TestEmbeddedPostgresServiceStop:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_is_idempotent(self, fake_paths) -> None:
        """TDD 红灯翻绿：stop 幂等。

        H9: 补强断言 — 两次 stop 后 _process / _connection_info 均为 None，
        确保第二次调用不是静默误调用（如错把 _process 仍当作有值处理）。
        """
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        service = EmbeddedPostgresService(**fake_paths)
        await service.stop()
        await service.stop()  # 第二次调用不抛异常（AM-9 幂等）
        # H9: 补强断言
        assert service._process is None, f"两次 stop 后 _process 应为 None，实际：{service._process}"
        assert service._connection_info is None, (
            f"两次 stop 后 _connection_info 应为 None，实际：{service._connection_info}"
        )

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_closes_stdin_and_waits(self, fake_paths) -> None:
        """stop 调 stdin.close + wait。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        # 手动注入 fake process
        fake_proc = _FakePopen(["fake"])
        fake_proc.set_stdout_line(json.dumps(FAKE_READY) + "\n")
        service._process = fake_proc
        service._connection_info = svc_module.ConnectionInfo(
            url="postgresql+asyncpg://u:p@h:1/d", port=1, pid=1, data_dir="/d"
        )
        await service.stop()
        assert fake_proc.stdin.closed is True
        assert fake_proc._wait_calls >= 1

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_kills_on_wait_timeout(self, fake_paths) -> None:
        """wait raise TimeoutExpired → kill + 二次 wait。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        fake_proc = _FakePopen(["fake"])
        fake_proc.set_stdout_line(json.dumps(FAKE_READY) + "\n")
        fake_proc.set_wait_side_effect(subprocess.TimeoutExpired(cmd=["fake"], timeout=60))
        service._process = fake_proc
        await service.stop()
        assert fake_proc._kill_calls >= 1
        assert fake_proc._wait_calls >= 2  # 第一次抛 TimeoutExpired，第二次兜底

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_clears_process_and_connection_info(self, fake_paths) -> None:
        """stop 后 _process=None + _connection_info=None。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        fake_proc = _FakePopen(["fake"])
        fake_proc.set_stdout_line(json.dumps(FAKE_READY) + "\n")
        service._process = fake_proc
        service._connection_info = svc_module.ConnectionInfo(
            url="postgresql+asyncpg://u:p@h:1/d", port=1, pid=1, data_dir="/d"
        )
        await service.stop()
        assert service._process is None
        assert service._connection_info is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_idempotent_multiple_calls(self, fake_paths) -> None:
        """连续 3 次 stop 不抛异常。

        H9: 补强断言 — 3 次 stop 后 _process / _connection_info 均为 None，
        确保多次幂等调用没有副作用累积。
        """
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        service = EmbeddedPostgresService(**fake_paths)
        await service.stop()
        await service.stop()
        await service.stop()
        # H9: 补强断言
        assert service._process is None, f"3 次 stop 后 _process 应为 None，实际：{service._process}"
        assert service._connection_info is None, (
            f"3 次 stop 后 _connection_info 应为 None，实际：{service._connection_info}"
        )

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_safe_when_not_started(self, fake_paths) -> None:
        """未 start 时 stop 无操作。

        H9: 补强断言 — 未 start 时 _process 本就为 None，stop 后仍为 None（含
        _connection_info），确保 stop 不在未启动时误置状态。
        """
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        service = EmbeddedPostgresService(**fake_paths)
        # _process 默认就是 None
        await service.stop()
        # H9: 补强断言
        assert service._process is None, f"未 start 时 stop 后 _process 应为 None，实际：{service._process}"
        assert service._connection_info is None, (
            f"未 start 时 stop 后 _connection_info 应为 None，实际：{service._connection_info}"
        )

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_closes_stderr_file_handle(self, fake_paths) -> None:
        """stop 后 _stderr_file=None。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        fake_proc = _FakePopen(["fake"])
        fake_proc.set_stdout_line(json.dumps(FAKE_READY) + "\n")
        service._process = fake_proc
        # 模拟 stderr_file 已开（data_dir 需先存在）
        fake_paths["data_dir"].mkdir(parents=True, exist_ok=True)
        # 句柄需保留到 stop() 关闭，不能用 with；SIM115 不适用
        err_file = open(  # noqa: SIM115
            fake_paths["data_dir"] / "fake_stderr.log", "w", encoding="utf-8"
        )
        service._stderr_file = err_file
        await service.stop()
        assert service._stderr_file is None
        assert err_file.closed

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_logs_warning_on_kill_fallback(self, fake_paths, caplog) -> None:
        """kill 路径触发 WARNING 含 'timeout' / 'killing'。"""
        import logging

        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        fake_proc = _FakePopen(["fake"])
        fake_proc.set_stdout_line(json.dumps(FAKE_READY) + "\n")
        fake_proc.set_wait_side_effect(subprocess.TimeoutExpired(cmd=["fake"], timeout=60))
        service._process = fake_proc
        with caplog.at_level(logging.WARNING, logger="qtrading.embedded_postgres"):
            await service.stop()
        assert any("timeout" in rec.message.lower() or "killing" in rec.message.lower() for rec in caplog.records)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_propagates_cancelled_error(self, fake_paths, monkeypatch) -> None:
        """asyncio.to_thread raise CancelledError → stop 重新 raise（R2）。"""
        import asyncio

        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        fake_proc = _FakePopen(["fake"])
        service._process = fake_proc

        async def raise_cancelled(func):
            raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio, "to_thread", raise_cancelled)
        # CancelledError 无消息可 match；用 as exc_info 捕获后断言类型（R2 红线验证）
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await service.stop()
        assert isinstance(exc_info.value, asyncio.CancelledError)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_does_not_block_event_loop(self, fake_paths) -> None:
        """stop 不阻塞事件循环（asyncio.wait_for 包装不超时）。"""
        import asyncio

        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        service = EmbeddedPostgresService(**fake_paths)
        await asyncio.wait_for(service.stop(), timeout=5.0)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_timeout_configurable(self, fake_paths) -> None:
        """自定义 stop_timeout 透传到 wait(timeout=...)。"""
        from data.persistence.embedded_postgres import service as svc_module

        # 构造 service 时指定 stop_timeout=30.0
        service = svc_module.EmbeddedPostgresService(
            sidecar_binary=fake_paths["sidecar_binary"],
            data_dir=fake_paths["data_dir"],
            install_dir=fake_paths["install_dir"],
            stop_timeout=30.0,
        )
        fake_proc = _FakePopen(["fake"])
        fake_proc.set_stdout_line(json.dumps(FAKE_READY) + "\n")
        service._process = fake_proc
        await service.stop()
        # _FakePopen.wait 不记录 timeout 参数，但我们可验证 stop_timeout 存储正确
        assert service._stop_timeout == 30.0

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_exit_zero_returns_graceful(self, fake_paths, caplog) -> None:
        """D07-003: sidecar exit 0 → GRACEFUL，记录 gracefully，needs_stop 清零。"""
        import logging

        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        fake_proc = _FakePopen(["fake"])
        fake_proc.set_stdout_line(json.dumps(FAKE_READY) + "\n")
        fake_proc.set_wait_exit_code(0)
        service._process = fake_proc
        service._connection_info = svc_module.ConnectionInfo(
            url="postgresql+asyncpg://u:p@h:1/d", port=1, pid=1, data_dir="/d"
        )
        with caplog.at_level(logging.INFO, logger="qtrading.embedded_postgres"):
            status = await service.stop()
        assert status is svc_module.StopStatus.GRACEFUL
        assert service.last_stop_status is svc_module.StopStatus.GRACEFUL
        assert service.needs_stop is False
        assert any("stopped gracefully" in rec.message for rec in caplog.records)
        assert service._process is None
        assert service._connection_info is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_nonzero_exit_is_failure_not_graceful(self, fake_paths, caplog) -> None:
        """D07-003: sidecar exit 20 → FAILED + ERROR，不得记录成功、不得进入 ready。"""
        import logging

        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        fake_proc = _FakePopen(["fake"])
        fake_proc.set_stdout_line(json.dumps(FAKE_READY) + "\n")
        fake_proc.set_wait_exit_code(20)  # STOP_FAILED：postgres 仍存活/归属不可证明
        service._process = fake_proc
        service._connection_info = svc_module.ConnectionInfo(
            url="postgresql+asyncpg://u:p@h:1/d", port=1, pid=1, data_dir="/d"
        )
        with caplog.at_level(logging.INFO, logger="qtrading.embedded_postgres"):
            status = await service.stop()
        assert status is svc_module.StopStatus.FAILED
        assert service.last_stop_status is svc_module.StopStatus.FAILED
        assert service.needs_stop is True
        assert not any("stopped gracefully" in rec.message for rec in caplog.records), (
            f"非零退出不得记录优雅停止，实际日志：{[r.message for r in caplog.records]}"
        )
        assert any(
            rec.levelno >= logging.ERROR and "exit=20" in rec.message and "stop failed" in rec.message
            for rec in caplog.records
        ), f"期望 ERROR 日志含 exit=20/stop failed，实际：{[r.message for r in caplog.records]}"
        # 进程已退出，但服务不得残留「已 ready」的连接信息（不静默变 ready）
        assert service._process is None
        assert service._connection_info is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_failure_is_retryable_and_clears_after_success(self, fake_paths) -> None:
        """D07-003: 非零失败后 needs_stop 保留、重试不抛；重试成功才清零。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        failed_proc = _FakePopen(["fake"])
        failed_proc.set_stdout_line(json.dumps(FAKE_READY) + "\n")
        failed_proc.set_wait_exit_code(20)
        service._process = failed_proc
        assert await service.stop() is svc_module.StopStatus.FAILED
        assert service.needs_stop is True

        # 幂等重试：无受管进程 → NOT_RUNNING（不抛），失败态不被空调用洗白
        assert await service.stop() is svc_module.StopStatus.NOT_RUNNING
        assert service.needs_stop is True
        assert service.last_stop_status is svc_module.StopStatus.FAILED

        # 重试成功（受管进程 exit 0）→ 清零
        retry_proc = _FakePopen(["fake"])
        retry_proc.set_stdout_line(json.dumps(FAKE_READY) + "\n")
        retry_proc.set_wait_exit_code(0)
        service._process = retry_proc
        assert await service.stop() is svc_module.StopStatus.GRACEFUL
        assert service.needs_stop is False

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_timeout_returns_forced_and_needs_stop(self, fake_paths, caplog) -> None:
        """D07-003: 超时 kill 兜底 → FORCED（非 GRACEFUL），停止结果未经证明。"""
        import logging

        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        fake_proc = _FakePopen(["fake"])
        fake_proc.set_stdout_line(json.dumps(FAKE_READY) + "\n")
        fake_proc.set_wait_side_effect(subprocess.TimeoutExpired(cmd=["fake"], timeout=60))
        service._process = fake_proc
        with caplog.at_level(logging.WARNING, logger="qtrading.embedded_postgres"):
            status = await service.stop()
        assert status is svc_module.StopStatus.FORCED
        assert service.last_stop_status is svc_module.StopStatus.FORCED
        assert service.needs_stop is True
        assert fake_proc._kill_calls >= 1
        assert fake_proc._wait_calls >= 2
        assert not any("stopped gracefully" in rec.message for rec in caplog.records)
        assert any("timeout" in rec.message.lower() or "killing" in rec.message.lower() for rec in caplog.records)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_without_managed_process_returns_not_running(self, fake_paths) -> None:
        """D07-003: 进程不存在 → NOT_RUNNING，不抛异常且不置 needs_stop。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        status = await service.stop()
        assert status is svc_module.StopStatus.NOT_RUNNING
        assert service.last_stop_status is svc_module.StopStatus.NOT_RUNNING
        assert service.needs_stop is False


# =============================================================================
# TestEmbeddedPostgresServiceSingleton: 2 TDD 测试
# =============================================================================
class TestEmbeddedPostgresServiceSingleton:
    def test_reset_singleton_clears_instance(self, fake_paths) -> None:
        """TDD 红灯翻绿：_reset_singleton 清空 _instance。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        first = EmbeddedPostgresService(**fake_paths)
        EmbeddedPostgresService._reset_singleton()
        second = EmbeddedPostgresService(**fake_paths)
        assert first is not second

    def test_atexit_cleanup_registered(self, fake_paths) -> None:
        """TDD 红灯翻绿：_atexit_cleanup 已实现，未启动时安全。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        service = EmbeddedPostgresService(**fake_paths)
        assert hasattr(service, "_atexit_cleanup")
        service._atexit_cleanup()  # 未启动时调用不抛异常


# =============================================================================
# TestEmbeddedPostgresServiceFromConfig: 1 TDD 测试
# =============================================================================
class TestEmbeddedPostgresServiceFromConfig:
    @pytest.fixture(autouse=True)
    def _mock_pg_major_version(self, monkeypatch) -> None:
        """mock resolve_pg_major_version，避免 from_config 默认 sidecar 路径触发真实子进程。"""
        monkeypatch.setattr(
            "data.persistence.embedded_postgres.service.resolve_pg_major_version",
            lambda _path: "16",
        )

    @pytest.mark.asyncio(loop_scope="function")
    async def test_from_config_constructs_service(self, fake_paths) -> None:
        """TDD 红灯翻绿：from_config 构造单例，二次调用返回同实例。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService
        from utils.config_models import AppConfig

        config = AppConfig()
        service = EmbeddedPostgresService.from_config(config)
        # 二次 from_config 返回同一实例（单例）
        service2 = EmbeddedPostgresService.from_config(config)
        assert service is service2

    def test_from_config_default_paths_resolution(self, monkeypatch, tmp_path: Path) -> None:
        """M6: from_config 默认路径解析 — 未显式配置时使用 platformdirs 默认值。

        验证：
        1. embedded_pg_sidecar_path 为空 → 默认 sidecars/qtrading-pg-sidecar[.exe]
        2. embedded_pg_data_root 为空 → 默认 <app_data>/postgres/<pg_major>/data
           （<pg_major> 由 mock 的 resolve_pg_major_version 返回 "16"）
        3. embedded_pg_install_root 为空 → 默认 <data_root>/install
        4. embedded_pg_log_dir 为空 → 默认从 data_dir 推导（<root>/postgres-logs）
        """
        import platformdirs

        from data.persistence.embedded_postgres.service import EmbeddedPostgresService
        from utils.config_models import AppConfig

        # mock platformdirs.user_data_dir 返回 tmp_path/app_data
        monkeypatch.setattr(
            platformdirs,
            "user_data_dir",
            lambda _app: str(tmp_path / "app_data"),
        )

        EmbeddedPostgresService._reset_singleton()
        config = AppConfig()  # 所有 embedded_pg_* 默认空
        service = EmbeddedPostgresService.from_config(config)

        # 断言 1: sidecar_binary 默认 sidecars/qtrading-pg-sidecar[.exe]
        expected_suffix = ".exe" if os.name == "nt" else ""
        assert service._sidecar_binary == Path("sidecars") / f"qtrading-pg-sidecar{expected_suffix}", (
            f"sidecar_binary 默认值错误，实际：{service._sidecar_binary}"
        )
        # 断言 2: data_dir 默认 <app_data>/postgres/16/data（pg_major 由 mock 返回 "16"）
        expected_data_dir = tmp_path / "app_data" / "postgres" / "16" / "data"
        assert service._data_dir == expected_data_dir, (
            f"data_dir 默认值错误，实际：{service._data_dir}，期望：{expected_data_dir}"
        )
        # 断言 3: install_dir 默认 <data_root>/install
        expected_install_dir = tmp_path / "app_data" / "postgres" / "16" / "install"
        assert service._install_dir == expected_install_dir, (
            f"install_dir 默认值错误，实际：{service._install_dir}，期望：{expected_install_dir}"
        )
        # 断言 4: log_dir 从 data_dir 推导 → <root>/postgres-logs
        # data_dir = <app_data>/postgres/16/data → root = data_dir.parent.parent.parent = <app_data>
        expected_log_dir = tmp_path / "app_data" / "postgres-logs"
        assert service._log_dir == expected_log_dir, (
            f"log_dir 默认值错误，实际：{service._log_dir}，期望：{expected_log_dir}"
        )

    def test_from_config_frozen_app_resolves_meipass(self, monkeypatch, tmp_path: Path) -> None:
        """P4-8: PyInstaller frozen 模式下 sidecar_binary 从 sys._MEIPASS 解析。

        验证：
        1. sys.frozen=True + sys._MEIPASS 存在 → sidecar_binary = MEIPASS/sidecars/qtrading-pg-sidecar[.exe]
        2. 不受 embedded_pg_sidecar_path 为空影响
        """
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService
        from utils.config_models import AppConfig

        meipass = tmp_path / "_internal"
        meipass.mkdir()
        monkeypatch.setattr("sys.frozen", True, raising=False)
        monkeypatch.setattr("sys._MEIPASS", str(meipass), raising=False)

        EmbeddedPostgresService._reset_singleton()
        config = AppConfig()  # embedded_pg_sidecar_path 默认空
        service = EmbeddedPostgresService.from_config(config)

        expected_suffix = ".exe" if os.name == "nt" else ""
        expected = meipass / "sidecars" / f"qtrading-pg-sidecar{expected_suffix}"
        assert service._sidecar_binary == expected, (
            f"frozen app sidecar_binary 错误，实际：{service._sidecar_binary}，期望：{expected}"
        )

    def test_from_config_frozen_app_explicit_path_overrides_meipass(self, monkeypatch, tmp_path: Path) -> None:
        """P4-8: 显式 embedded_pg_sidecar_path 优先于 frozen app _MEIPASS 解析。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService
        from utils.config_models import AppConfig

        meipass = tmp_path / "_internal"
        meipass.mkdir()
        monkeypatch.setattr("sys.frozen", True, raising=False)
        monkeypatch.setattr("sys._MEIPASS", str(meipass), raising=False)

        explicit_path = tmp_path / "custom-sidecar.exe"
        EmbeddedPostgresService._reset_singleton()
        config = AppConfig(embedded_pg_sidecar_path=str(explicit_path))
        service = EmbeddedPostgresService.from_config(config)

        assert service._sidecar_binary == explicit_path, f"显式 sidecar_path 应优先，实际：{service._sidecar_binary}"

    def test_from_config_frozen_app_missing_meipass_raises(self, monkeypatch, tmp_path: Path) -> None:
        """P4-8: sys.frozen=True 但 sys._MEIPASS=None 时抛 EmbeddedPostgresStartError。"""
        from data.persistence.embedded_postgres.service import (
            EmbeddedPostgresService,
            EmbeddedPostgresStartError,
        )
        from utils.config_models import AppConfig

        monkeypatch.setattr("sys.frozen", True, raising=False)
        # 删除 _MEIPASS 属性（getattr 默认返回 None）
        monkeypatch.delattr("sys", "_MEIPASS", raising=False)

        EmbeddedPostgresService._reset_singleton()
        config = AppConfig()
        with pytest.raises(EmbeddedPostgresStartError, match="_MEIPASS is None"):
            EmbeddedPostgresService.from_config(config)

    def test_from_config_dev_mode_does_not_use_meipass(self, monkeypatch, tmp_path: Path) -> None:
        """P4-8: 开发模式（sys.frozen=False）使用 cwd-relative 路径，不读取 _MEIPASS。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService
        from utils.config_models import AppConfig

        # 确保 sys.frozen=False（默认值，但显式设置避免污染）
        monkeypatch.setattr("sys.frozen", False, raising=False)
        EmbeddedPostgresService._reset_singleton()
        config = AppConfig()
        service = EmbeddedPostgresService.from_config(config)

        expected_suffix = ".exe" if os.name == "nt" else ""
        expected = Path("sidecars") / f"qtrading-pg-sidecar{expected_suffix}"
        assert service._sidecar_binary == expected, (
            f"开发模式 sidecar_binary 错误，实际：{service._sidecar_binary}，期望：{expected}"
        )


# =============================================================================
# TestEmbeddedPostgresServiceCrossMethodIdempotent: M7 跨方法幂等测试
# =============================================================================
class TestEmbeddedPostgresServiceCrossMethodIdempotent:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_stop_then_stop_sync_is_idempotent(self, fake_paths) -> None:
        """M7: async stop() 后再调 sync stop_sync() 不抛异常（跨方法幂等）。

        验证 stop() 和 stop_sync() 共享 _process 状态，任一方法清理后另一方法早 return。
        """
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        fake_proc = _FakePopen(["fake"])
        fake_proc.set_stdout_line(json.dumps(FAKE_READY) + "\n")
        service._process = fake_proc
        service._connection_info = svc_module.ConnectionInfo(
            url="postgresql+asyncpg://u:p@h:1/d", port=1, pid=1, data_dir="/d"
        )

        # 先调 async stop() 清理 _process
        await service.stop()
        assert service._process is None
        # 再调 sync stop_sync() 不抛异常
        service.stop_sync()
        assert service._process is None
        assert service._connection_info is None


# =============================================================================
# TestEmbeddedPostgresServiceLog: 10 个日志测试
# =============================================================================
class TestEmbeddedPostgresServiceLog:
    def test_setup_service_logger_creates_file_handler(self, fake_paths) -> None:
        """构造 service 后 embedded-pg-service.log 文件存在。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        service = EmbeddedPostgresService(**fake_paths)
        # log_dir 默认从 data_dir 推导
        log_file = service._log_dir / "embedded-pg-service.log"
        assert log_file.exists()

    def test_setup_service_logger_does_not_duplicate_handler(self, fake_paths) -> None:
        """重复构造 service 不重复挂 handler。"""
        from data.persistence.embedded_postgres import service as svc_module

        svc_module.EmbeddedPostgresService._reset_singleton()
        service1 = svc_module.EmbeddedPostgresService(**fake_paths)
        handler_count_1 = len([h for h in service1._svc_logger.handlers if getattr(h, "_embedded_pg_handler", False)])
        svc_module.EmbeddedPostgresService._reset_singleton()
        service2 = svc_module.EmbeddedPostgresService(**fake_paths)
        handler_count_2 = len([h for h in service2._svc_logger.handlers if getattr(h, "_embedded_pg_handler", False)])
        assert handler_count_1 == handler_count_2 == 1

    @pytest.mark.asyncio(loop_scope="function")
    async def test_service_logger_writes_start_event(self, fake_paths) -> None:
        """start 后日志文件含 'starting sidecar'。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                await service.start()
            log_content = (service._log_dir / "embedded-pg-service.log").read_text(encoding="utf-8")
            assert "starting sidecar" in log_content.lower()
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_service_logger_writes_stop_event(self, fake_paths) -> None:
        """stop 后日志文件含 'stopped'。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                await service.start()
            await service.stop()
            log_content = (service._log_dir / "embedded-pg-service.log").read_text(encoding="utf-8")
            assert "stopped" in log_content.lower()
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_service_logger_redacts_password_in_url(self, fake_paths, caplog) -> None:
        """日志中 URL 含 *** 或不含明文密码（service.py 仅记 host:port）。"""
        import logging

        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with caplog.at_level(logging.INFO, logger="qtrading.embedded_postgres"):
                with patch.object(svc_module.subprocess, "Popen", popen_factory):
                    await service.start()
            # 日志中不应出现明文密码
            for rec in caplog.records:
                assert "mock_pg_password_55432" not in rec.message
        finally:
            await service.stop()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_service_logger_redacts_password_file_path_in_debug(self, fake_paths, caplog) -> None:
        """DEBUG 行不附带密码内容。"""
        import logging

        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with caplog.at_level(logging.DEBUG, logger="qtrading.embedded_postgres"):
                with patch.object(svc_module.subprocess, "Popen", popen_factory):
                    await service.start()
            # 所有日志记录都不含明文密码
            for rec in caplog.records:
                assert "mock_pg_password_55432" not in rec.message
        finally:
            await service.stop()

    def test_collect_logs_summary_returns_all_four_logs(self, fake_paths) -> None:
        """collect_logs_summary 返回四个键。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        service = EmbeddedPostgresService(**fake_paths)
        summary = service.collect_logs_summary()
        assert set(summary.keys()) == {
            "sidecar.log",
            "sidecar.stderr.log",
            "postgres-start.log",
            "embedded-pg-service.log",
        }

    def test_collect_logs_summary_returns_tail_content(self, fake_paths) -> None:
        """tail_bytes 限制返回内容长度。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        service = EmbeddedPostgresService(**fake_paths)
        # 写入 16KB 内容到 sidecar.log
        big_content = "x" * 16384
        (service._log_dir / "sidecar.log").write_text(big_content, encoding="utf-8")
        summary = service.collect_logs_summary(tail_bytes=8192)
        assert len(summary["sidecar.log"]) <= 8192

    def test_collect_logs_summary_handles_missing_file(self, fake_paths) -> None:
        """缺失文件返回 <missing>。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        service = EmbeddedPostgresService(**fake_paths)
        # sidecar.log 不存在
        summary = service.collect_logs_summary()
        assert summary["sidecar.log"] == "<missing>"

    def test_collect_logs_summary_handles_read_error(self, fake_paths, monkeypatch) -> None:
        """OSError 返回 <read error: ...>。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        # 创建文件但 mock open raise OSError
        (service._log_dir / "sidecar.log").write_text("content", encoding="utf-8")

        original_open = open

        def fake_open(path, mode, *args, **kwargs):
            if "sidecar.log" in str(path) and "rb" in mode:
                raise OSError("mock read error")
            return original_open(path, mode, *args, **kwargs)

        monkeypatch.setattr("builtins.open", fake_open)
        summary = service.collect_logs_summary()
        assert "<read error:" in summary["sidecar.log"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stderr_sanitized_before_persisted(self, fake_paths) -> None:
        """D23: sidecar stderr 含密码时，落盘的 sidecar.stderr.log 中密码已被脱敏。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = svc_module.EmbeddedPostgresService(**fake_paths)
        try:
            # 注册密码为 secret，便于 DataSanitizer 精确替换
            DataSanitizer.register_secret("mock_pg_password_55432")

            def popen_factory(cmd, **kwargs):
                inst = _FakePopen(cmd, **kwargs)
                inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
                # 注入含明文密码的 stderr 行（模拟 sidecar panic 输出）
                inst.set_stderr_lines(
                    [
                        "FATAL: connection failed password=mock_pg_password_55432\n",
                        "postgresql://postgres:mock_pg_password_55432@127.0.0.1:55432/qtrading\n",
                    ]
                )
                runtime_dir = fake_paths["data_dir"].parent / "runtime"
                runtime_dir.mkdir(parents=True, exist_ok=True)
                (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
                return inst

            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                await service.start()

            # 等 stderr reader thread 处理完（daemon thread，简短 sleep 让其消化）
            import time

            time.sleep(0.2)

            stderr_log = service._log_dir / "sidecar.stderr.log"
            assert stderr_log.exists(), "stderr log file should exist"
            content = stderr_log.read_text(encoding="utf-8")
            # 明文密码不应出现在文件中（已被 DataSanitizer 替换为 ***）
            assert "mock_pg_password_55432" not in content, f"plaintext password leaked in stderr log: {content!r}"
            # 脱敏后的内容应包含 *** 标记
            assert "***" in content, f"sanitized marker not found in stderr log: {content!r}"
        finally:
            await service.stop()


class TestEmbeddedPasswordRead:
    """F5（检视 06）：read_embedded_password 的 DPAPI/明文/容错分支。"""

    _PREFIX = "PGPW2:"

    def test_plaintext_file_reads_as_is(self, tmp_path: Path) -> None:
        from data.persistence.embedded_postgres.service import read_embedded_password

        p = tmp_path / "password"
        p.write_text("PlainPwd-1_2.3~\n", encoding="utf-8")
        assert read_embedded_password(p, logging.getLogger("test")) == "PlainPwd-1_2.3~"

    def test_blank_file_reads_as_empty(self, tmp_path: Path) -> None:
        from data.persistence.embedded_postgres.service import read_embedded_password

        p = tmp_path / "password"
        p.write_text("   ", encoding="utf-8")
        assert read_embedded_password(p, logging.getLogger("test")) == ""

    def test_dpapi_prefix_on_non_windows_raises(self, monkeypatch, tmp_path: Path) -> None:
        from data.persistence.embedded_postgres.service import (
            EmbeddedPostgresStartError,
            read_embedded_password,
        )

        monkeypatch.setattr("sys.platform", "linux")
        p = tmp_path / "password"
        p.write_text(f"{self._PREFIX}deadbeef", encoding="utf-8")
        with pytest.raises(EmbeddedPostgresStartError, match="on a non-Windows platform"):
            read_embedded_password(p, logging.getLogger("test"))

    def test_dpapi_malformed_hex_raises(self, monkeypatch, tmp_path: Path) -> None:
        from data.persistence.embedded_postgres.service import (
            EmbeddedPostgresStartError,
            read_embedded_password,
        )

        monkeypatch.setattr("sys.platform", "win32")
        p = tmp_path / "password"
        p.write_text(f"{self._PREFIX}zz-not-hex", encoding="utf-8")
        with pytest.raises(EmbeddedPostgresStartError, match="DPAPI payload invalid"):
            read_embedded_password(p, logging.getLogger("test"))

    def test_dpapi_valid_hex_decodes_via_unprotect(self, monkeypatch, tmp_path: Path) -> None:
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import read_embedded_password

        monkeypatch.setattr("sys.platform", "win32")
        # blob = b'pwd\x01'.hex() = '70776401'
        monkeypatch.setattr(svc_module, "_unprotect_win32_blob", lambda _blob: b"pwd\x01")
        p = tmp_path / "password"
        p.write_text(f"{self._PREFIX}70776401", encoding="utf-8")
        assert read_embedded_password(p, logging.getLogger("test")) == "pwd\x01"

    def test_dpapi_unprotect_oserror_raises(self, monkeypatch, tmp_path: Path, caplog) -> None:
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import (
            EmbeddedPostgresStartError,
            read_embedded_password,
        )

        monkeypatch.setattr("sys.platform", "win32")

        def _boom(_blob: bytes) -> bytes:
            raise OSError(5, "crypt32 denied")

        monkeypatch.setattr(svc_module, "_unprotect_win32_blob", _boom)
        p = tmp_path / "password"
        p.write_text(f"{self._PREFIX}deadbeef", encoding="utf-8")
        with caplog.at_level(logging.ERROR, logger="qtrading.embedded_postgres"):
            with pytest.raises(EmbeddedPostgresStartError, match="DPAPI decrypt failed"):
                read_embedded_password(p, logging.getLogger("qtrading.embedded_postgres"))
        assert "DPAPI" in caplog.text


class _FakeWinApi:
    """模拟 ctypes 的外部函数对象：支持设置 ``argtypes``/``restype``，调用转发到实现。"""

    def __init__(self, impl: Callable[..., int]) -> None:
        self._impl = impl
        self.argtypes: list[Any] | None = None
        self.restype: Any = None

    def __call__(self, *args: Any) -> int:
        return self._impl(*args)


class _FakeCrypt32:
    """假 crypt32：记录 ``dwFlags`` 与输入密文，成功时写入明文到出参 blob。"""

    def __init__(self, *, succeed: bool, plain: bytes = b"") -> None:
        self.succeed = succeed
        self.plain = plain
        self.flags: list[int] = []
        self.inputs: list[bytes] = []
        self._buffers: list[Any] = []
        self.CryptUnprotectData = _FakeWinApi(self._unprotect)

    def _unprotect(
        self,
        p_data_in: Any,
        p_descr: Any,
        p_entropy: Any,
        p_reserved: Any,
        p_prompt: Any,
        flags: int,
        p_data_out: Any,
    ) -> int:
        in_blob = p_data_in.contents
        self.inputs.append(ctypes.string_at(in_blob.pbData, in_blob.cbData))
        self.flags.append(flags)
        if not self.succeed:
            return 0
        buffer = ctypes.create_string_buffer(self.plain, max(1, len(self.plain)))
        self._buffers.append(buffer)  # 保持明文缓冲存活到断言结束
        out_blob = p_data_out.contents
        out_blob.cbData = len(self.plain)
        out_blob.pbData = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))
        return 1


class _FakeKernel32:
    """假 kernel32：只记录 ``LocalFree`` 是否以非空指针调用。"""

    def __init__(self) -> None:
        self.freed: list[bool] = []
        self.LocalFree = _FakeWinApi(self._local_free)

    def _local_free(self, handle: Any) -> int:
        self.freed.append(bool(handle))
        return 0


class TestDpapiBlobDecrypt:
    """D02-08：DPAPI 解密的 ``dwFlags`` / 错误码传播 / 释放路径（注入假 API，跨平台可跑）。"""

    def test_decrypt_passes_ui_forbidden_flag_and_frees_output(self) -> None:
        from data.persistence.embedded_postgres import service as svc_module

        crypt32 = _FakeCrypt32(succeed=True, plain=b"secret-pwd")
        kernel32 = _FakeKernel32()
        assert (
            svc_module._decrypt_dpapi_blob(b"\x01\x02cipher", crypt32=crypt32, kernel32=kernel32, last_error=lambda: 0)
            == b"secret-pwd"
        )
        # dwFlags 必须是 CRYPTPROTECT_UI_FORBIDDEN（0x1），不能沿用 0
        assert svc_module._CRYPTPROTECT_UI_FORBIDDEN == 0x1
        assert crypt32.flags == [0x1]
        assert crypt32.inputs == [b"\x01\x02cipher"]
        # 输出 blob 由系统分配，成功路径必须 LocalFree 一次
        assert kernel32.freed == [True]

    def test_decrypt_failure_propagates_win32_error_code(self) -> None:
        from data.persistence.embedded_postgres import service as svc_module

        crypt32 = _FakeCrypt32(succeed=False)
        with pytest.raises(OSError) as exc_info:
            svc_module._decrypt_dpapi_blob(b"cipher", crypt32=crypt32, kernel32=_FakeKernel32(), last_error=lambda: 13)
        # 真实 Win32 错误码必须进入异常（原实现 get_last_error() 恒 0 被丢弃）
        assert exc_info.value.errno == 13
        assert "13" in str(exc_info.value)
        assert crypt32.flags == [0x1]
        assert crypt32.inputs == [b"cipher"]

    def test_load_uses_isolated_last_error_and_wires_wrapper(self, monkeypatch) -> None:
        """``ctypes.WinDLL(..., use_last_error=True)`` 与签名声明必须落到被加载 API 上。"""
        from data.persistence.embedded_postgres import service as svc_module

        calls: list[tuple[str, dict[str, Any]]] = []
        fake_crypt32 = _FakeCrypt32(succeed=True, plain=b"pwd")
        fake_kernel32 = _FakeKernel32()

        def _fake_windll(name: str, **kwargs: Any) -> Any:
            calls.append((name, kwargs))
            return fake_crypt32 if name == "crypt32" else fake_kernel32

        monkeypatch.setattr(ctypes, "WinDLL", _fake_windll, raising=False)
        monkeypatch.setattr(ctypes, "get_last_error", lambda: 0, raising=False)
        assert svc_module._unprotect_win32_blob(b"cipher") == b"pwd"
        assert [name for name, _ in calls] == ["crypt32", "kernel32"]
        assert all(kwargs.get("use_last_error") is True for _, kwargs in calls)
        assert fake_crypt32.CryptUnprotectData.restype is ctypes.c_int
        argtypes = fake_crypt32.CryptUnprotectData.argtypes
        assert argtypes is not None and argtypes[5] is ctypes.c_uint32
        assert fake_kernel32.LocalFree.restype is ctypes.c_void_p


# =============================================================================
# UIR-F15-005: sidecar SHA256 旁文件校验（打包布局严格 / 源码开发宽容）
# =============================================================================
class TestEmbeddedPostgresServiceSidecarSha256:
    """``_verify_sidecar_sha256`` 的 frozen 严格模式与源码开发宽容模式。

    frozen 布局下旁文件缺失/不可读/为空/格式非法/摘要不匹配一律明确失败，
    且失败发生在 Popen 之前（不启动 sidecar）。
    """

    @staticmethod
    def _sha256_path(binary: Path) -> Path:
        return binary.with_suffix(binary.suffix + ".sha256")

    @classmethod
    def _write_correct_side_file(cls, binary: Path) -> Path:
        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
        path = cls._sha256_path(binary)
        path.write_text(f"{digest}  {binary.name}\n", encoding="utf-8")
        return path

    @staticmethod
    def _make_service(fake_paths, monkeypatch, *, frozen: bool):
        from data.persistence.embedded_postgres.service import EmbeddedPostgresService

        monkeypatch.setattr("sys.frozen", frozen, raising=False)
        EmbeddedPostgresService._reset_singleton()
        return EmbeddedPostgresService(**fake_paths)

    @staticmethod
    def _popen_spy():
        """记录 Popen 调用次数；失败态断言零调用。"""
        calls = {"n": 0}

        def _popen(*args, **kwargs):
            calls["n"] += 1
            return _FakePopen(*args, **kwargs)

        return calls, _popen

    @pytest.mark.asyncio(loop_scope="function")
    async def test_frozen_missing_manifest_fails_before_popen(self, fake_paths, monkeypatch) -> None:
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = self._make_service(fake_paths, monkeypatch, frozen=True)
        calls, popen_spy = self._popen_spy()
        with patch.object(svc_module.subprocess, "Popen", popen_spy):
            with pytest.raises(EmbeddedPostgresStartError, match="manifest missing"):
                await service.start()
        assert calls["n"] == 0
        assert service._process is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_frozen_empty_manifest_fails_before_popen(self, fake_paths, monkeypatch) -> None:
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = self._make_service(fake_paths, monkeypatch, frozen=True)
        self._sha256_path(fake_paths["sidecar_binary"]).write_text("  \n", encoding="utf-8")
        calls, popen_spy = self._popen_spy()
        with patch.object(svc_module.subprocess, "Popen", popen_spy):
            with pytest.raises(EmbeddedPostgresStartError, match="manifest invalid"):
                await service.start()
        assert calls["n"] == 0

    @pytest.mark.asyncio(loop_scope="function")
    async def test_frozen_invalid_hash_fails_before_popen(self, fake_paths, monkeypatch) -> None:
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = self._make_service(fake_paths, monkeypatch, frozen=True)
        self._sha256_path(fake_paths["sidecar_binary"]).write_text("z" * 64 + "  file\n", encoding="utf-8")
        calls, popen_spy = self._popen_spy()
        with patch.object(svc_module.subprocess, "Popen", popen_spy):
            with pytest.raises(EmbeddedPostgresStartError, match="manifest invalid"):
                await service.start()
        assert calls["n"] == 0

    @pytest.mark.asyncio(loop_scope="function")
    async def test_frozen_unreadable_manifest_fails_before_popen(self, fake_paths, monkeypatch) -> None:
        """旁文件路径为目录 → read_text 抛 OSError，打包布局下必须失败。"""
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = self._make_service(fake_paths, monkeypatch, frozen=True)
        self._sha256_path(fake_paths["sidecar_binary"]).mkdir()
        calls, popen_spy = self._popen_spy()
        with patch.object(svc_module.subprocess, "Popen", popen_spy):
            with pytest.raises(EmbeddedPostgresStartError, match="manifest unreadable"):
                await service.start()
        assert calls["n"] == 0

    @pytest.mark.asyncio(loop_scope="function")
    async def test_frozen_undecodable_manifest_fails_before_popen(self, fake_paths, monkeypatch) -> None:
        """旁文件为非 UTF-8 字节 → UnicodeDecodeError 也必须转分类失败。"""
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = self._make_service(fake_paths, monkeypatch, frozen=True)
        self._sha256_path(fake_paths["sidecar_binary"]).write_bytes(b"\xff\xfe\x00")
        calls, popen_spy = self._popen_spy()
        with patch.object(svc_module.subprocess, "Popen", popen_spy):
            with pytest.raises(EmbeddedPostgresStartError, match="manifest unreadable"):
                await service.start()
        assert calls["n"] == 0

    @pytest.mark.asyncio(loop_scope="function")
    async def test_frozen_tampered_binary_fails_before_popen(self, fake_paths, monkeypatch) -> None:
        """旁文件摘要正确，但 binary 被改一字节 → mismatch，且不启动 sidecar。"""
        from data.persistence.embedded_postgres import service as svc_module
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = self._make_service(fake_paths, monkeypatch, frozen=True)
        binary = fake_paths["sidecar_binary"]
        self._write_correct_side_file(binary)
        binary.write_bytes(binary.read_bytes() + b"#")
        calls, popen_spy = self._popen_spy()
        with patch.object(svc_module.subprocess, "Popen", popen_spy):
            with pytest.raises(EmbeddedPostgresStartError, match="sha256 mismatch"):
                await service.start()
        assert calls["n"] == 0

    @pytest.mark.asyncio(loop_scope="function")
    async def test_frozen_matching_manifest_starts_sidecar(self, fake_paths, monkeypatch) -> None:
        """旁文件摘要与 binary 一致 → 校验通过并正常启动（Popen 调用一次）。"""
        from data.persistence.embedded_postgres import service as svc_module

        service = self._make_service(fake_paths, monkeypatch, frozen=True)
        self._write_correct_side_file(fake_paths["sidecar_binary"])
        calls, popen_spy = self._popen_spy()

        def popen_factory(cmd, **kwargs):
            inst = popen_spy(cmd, **kwargs)
            inst.set_stdout_line(json.dumps(FAKE_READY) + "\n")
            runtime_dir = fake_paths["data_dir"].parent / "runtime"
            runtime_dir.mkdir(parents=True, exist_ok=True)
            (runtime_dir / "password").write_text("mock_pg_password_55432", encoding="utf-8")
            return inst

        try:
            with patch.object(svc_module.subprocess, "Popen", popen_factory):
                info = await service.start()
            assert info.port == FAKE_READY["port"]
            assert calls["n"] == 1
        finally:
            await service.stop()

    def test_dev_mode_missing_manifest_skips_verification(self, fake_paths, monkeypatch) -> None:
        """源码开发模式（frozen=False）旁文件缺失属正常（未 cargo build），跳过校验。"""
        service = self._make_service(fake_paths, monkeypatch, frozen=False)
        service._verify_sidecar_sha256()  # 不抛异常

    def test_dev_mode_empty_manifest_skips_verification(self, fake_paths, monkeypatch) -> None:
        service = self._make_service(fake_paths, monkeypatch, frozen=False)
        self._sha256_path(fake_paths["sidecar_binary"]).write_text("\n", encoding="utf-8")
        service._verify_sidecar_sha256()  # 空文件在开发模式跳过

    def test_dev_mode_mismatch_still_rejected(self, fake_paths, monkeypatch) -> None:
        """开发模式旁文件存在但摘要不符 → 仍按损坏失败（不放宽真校验）。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = self._make_service(fake_paths, monkeypatch, frozen=False)
        self._sha256_path(fake_paths["sidecar_binary"]).write_text(f"{'0' * 64}  file\n", encoding="utf-8")
        with pytest.raises(EmbeddedPostgresStartError, match="sha256 mismatch"):
            service._verify_sidecar_sha256()

    def test_dev_mode_invalid_hash_format_still_rejected(self, fake_paths, monkeypatch) -> None:
        """开发模式旁文件非空但格式非法（非 64 位 hex）→ 仍按损坏失败。"""
        from data.persistence.embedded_postgres.service import EmbeddedPostgresStartError

        service = self._make_service(fake_paths, monkeypatch, frozen=False)
        self._sha256_path(fake_paths["sidecar_binary"]).write_text("abcdef  file\n", encoding="utf-8")
        with pytest.raises(EmbeddedPostgresStartError, match="sidecar sha256 invalid"):
            service._verify_sidecar_sha256()
