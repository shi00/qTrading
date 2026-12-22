"""EmbeddedPostgresService.start 取消时序回归测试（D16-R02）。

真实工作线程 + 真实 Popen 覆盖三个取消窗口，不使用“mock asyncio.to_thread
立即抛 CancelledError”的弱模拟：

- W1 已调度未 Popen：取消后不得创建进程；
- W2 已 Popen 未 ready：取消返回后子进程已终止；
- W3 已 ready：取消返回后不得残留进程 / reader / 连接信息；
- W3b 工作线程已完成后取消：由收尾方回收本次尝试拥有的进程；
- 取消第二次 start 不得误杀此前已存在的启动进程。

测试用 mock sidecar（Python 脚本 + 平台包装器）保证跨平台。
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import threading
import time
from pathlib import Path

import pytest

from data.persistence.embedded_postgres import service as svc_module
from data.persistence.embedded_postgres.service import EmbeddedPostgresService, EmbeddedPostgresStartError

_MOCK_SIDECAR = """import argparse, json, os, sys

MODE = {mode!r}
parser = argparse.ArgumentParser()
parser.add_argument("command")
parser.add_argument("--data-dir", required=True)
parser.add_argument("--install-dir")
parser.add_argument("--password-file")
parser.add_argument("--database", default="qtrading")
parser.add_argument("--username", default="postgres")
parser.add_argument("--listen", default="127.0.0.1")
parser.add_argument("--port", type=int, default=0)
parser.add_argument("--log-file")
parser.add_argument("--parent-pid", type=int)
args = parser.parse_args()
if args.command != "run":
    sys.exit(2)
if MODE == "ready":
    if args.password_file:
        os.makedirs(os.path.dirname(args.password_file) or ".", exist_ok=True)
        with open(args.password_file, "w", encoding="utf-8") as f:
            f.write("mock_pg_password_race")
    ready = {{
        "schema": "qtrading.embedded_postgres.run.ready.v1",
        "status": "running",
        "postgres_version": "16.14.0-mock",
        "host": args.listen,
        "port": 55432,
        "database": args.database,
        "username": args.username,
        "password_source": "password_file",
        "url": "postgresql://x:***@127.0.0.1:55432/x",
        "data_dir": args.data_dir,
        "sidecar_pid": os.getpid(),
        "pid": os.getpid(),
    }}
    sys.stdout.write(json.dumps(ready) + "\\n")
    sys.stdout.flush()
sys.stdin.read()
sys.exit(0)
"""


@pytest.fixture
def race_paths(tmp_path: Path) -> dict[str, Path]:
    return {
        "data_dir": tmp_path / "postgres" / "16" / "data",
        "install_dir": tmp_path / "postgres" / "16" / "install",
        "log_dir": tmp_path / "logs",
        "tmp_path": tmp_path,
    }


def _mock_binary(paths: dict[str, Path], mode: str) -> Path:
    """写 mock sidecar 脚本 + 平台包装器，返回可执行路径。"""
    mock_py = paths["tmp_path"] / f"mock_sidecar_{mode}.py"
    mock_py.write_text(_MOCK_SIDECAR.format(mode=mode), encoding="utf-8")
    if os.name == "nt":
        binary = paths["tmp_path"] / f"sidecar_{mode}.bat"
        binary.write_text(f'@python -I "{mock_py}" %*\n', encoding="utf-8")
    else:
        binary = paths["tmp_path"] / f"sidecar_{mode}.sh"
        binary.write_text(f'#!/bin/sh\nexec python3 -I "{mock_py}" "$@"\n', encoding="utf-8")
        binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    return binary


def _make_service(paths: dict[str, Path], mode: str) -> EmbeddedPostgresService:
    return EmbeddedPostgresService(
        sidecar_binary=_mock_binary(paths, mode),
        data_dir=paths["data_dir"],
        install_dir=paths["install_dir"],
        log_dir=paths["log_dir"],
        start_timeout=5.0,
        stop_timeout=5.0,
    )


def _raw_sidecar_process(binary: Path, paths: dict[str, Path]) -> subprocess.Popen[str]:
    """直接拉起 mock sidecar（不进入服务状态），用于构造「非实例所有」的进程句柄。"""
    return subprocess.Popen(
        [str(binary), "run", "--data-dir", str(paths["data_dir"])],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def _terminate_raw_process(proc: subprocess.Popen[str] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    if proc.stdin is not None:
        proc.stdin.close()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


async def _wait_thread_event(event: threading.Event, *, description: str, timeout: float = 10.0) -> None:
    """等待工作线程显式 signal（事件驱动，不轮询共享状态）。

    工作线程在被观测点置位 ``threading.Event``，本协程在事件到达时立即返回；
    ``timeout`` 仅是防止实现回归导致永久挂起的兜底，不是靠墙钟等待“撞上”状态。
    """
    loop = asyncio.get_running_loop()
    signaled = loop.create_future()

    def _mark_signaled() -> None:
        if not signaled.done():
            signaled.set_result(None)

    def _watch() -> None:
        if event.wait(timeout):
            try:
                loop.call_soon_threadsafe(_mark_signaled)
            except RuntimeError:
                pass  # 事件循环已关闭（超时边界），无需再通知

    threading.Thread(target=_watch, name="test-signal-watch", daemon=True).start()
    try:
        await asyncio.wait_for(signaled, timeout)
    except TimeoutError as exc:
        raise AssertionError(f"worker thread did not signal {description} within {timeout}s") from exc


async def _assert_no_reader_threads(timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        leaked = [t.name for t in threading.enumerate() if t.name.startswith("embedded-pg-")]
        if not leaked:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"reader threads leaked: {leaked}")


class _RecordingPopen:
    """记录 Popen 并在工作线程完成 spawn 后显式 signal。

    R02-CI 回归：``svc_module.subprocess`` 是标准库模块对象，monkeypatch 会替换
    模块上的 ``Popen`` 本身；包装器若在 ``__call__`` 内再次读取
    ``svc_module.subprocess.Popen`` 会递归调用自身（RecursionError），必须提前
    捕获真实构造器。
    """

    def __init__(self) -> None:
        self.processes = []
        self.spawned = threading.Event()
        self._real_popen = svc_module.subprocess.Popen

    def __call__(self, *args, **kwargs):
        proc = self._real_popen(*args, **kwargs)
        self.processes.append(proc)
        self.spawned.set()
        return proc


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_before_popen_does_not_spawn(race_paths, monkeypatch) -> None:
    """W1：工作线程已调度但未 Popen 时取消 → 不创建进程。"""
    service = _make_service(race_paths, "ready")
    recording = _RecordingPopen()
    entered = threading.Event()
    release = threading.Event()

    monkeypatch.setattr(svc_module.subprocess, "Popen", recording)

    def blocked_verify() -> None:
        entered.set()
        assert release.wait(10), "test did not release blocked worker"

    monkeypatch.setattr(service, "_verify_sidecar_sha256", blocked_verify)

    # CI 抖动修复：task.cancel() 只是把 CancelledError 排入事件循环，工作线程
    # 可能在 ``attempt.request_cancel()`` 执行前就被 release 唤醒并继续 Popen。
    # 用 spy 等待取消令牌确实置位后再放行工作线程，消除测试自身的时序竞态。
    cancel_requested = threading.Event()
    original_request_cancel = svc_module._StartAttempt.request_cancel

    def _request_cancel_spy(attempt: object) -> None:
        original_request_cancel(attempt)  # pyright: ignore[reportArgumentType]
        cancel_requested.set()

    monkeypatch.setattr(svc_module._StartAttempt, "request_cancel", _request_cancel_spy)
    try:
        task = asyncio.create_task(service.start())
        await _wait_thread_event(entered, description="verify hook entered")
        task.cancel()
        await _wait_thread_event(cancel_requested, description="cancel token set")
        release.set()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task.cancelled()
        assert recording.processes == []
        assert service._process is None
        assert service._connection_info is None
        await _assert_no_reader_threads()
    finally:
        EmbeddedPostgresService._reset_singleton()


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_after_popen_before_ready_terminates_child(race_paths, monkeypatch) -> None:
    """W2：已 Popen 未 ready 时取消 → 取消返回后子进程已终止。"""
    service = _make_service(race_paths, "never_ready")
    recording = _RecordingPopen()
    monkeypatch.setattr(svc_module.subprocess, "Popen", recording)
    try:
        task = asyncio.create_task(service.start())
        await _wait_thread_event(recording.spawned, description="sidecar spawned")
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task.cancelled()
        assert recording.processes and recording.processes[0].poll() is not None
        assert service._process is None
        assert service._connection_info is None
        await _assert_no_reader_threads()
    finally:
        await service.stop()
        EmbeddedPostgresService._reset_singleton()


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_after_ready_terminates_child(race_paths, monkeypatch) -> None:
    """W3：已 ready 且 start 尚未返回时取消 → 无进程/reader/连接信息残留。"""
    service = _make_service(race_paths, "ready")
    recording = _RecordingPopen()
    ready_entered = threading.Event()
    release = threading.Event()

    monkeypatch.setattr(svc_module.subprocess, "Popen", recording)
    original_reader = service._start_stdout_reader_thread

    def blocked_stdout_reader() -> None:
        original_reader()
        ready_entered.set()
        assert release.wait(10), "test did not release blocked worker"

    monkeypatch.setattr(service, "_start_stdout_reader_thread", blocked_stdout_reader)
    try:
        task = asyncio.create_task(service.start())
        await _wait_thread_event(ready_entered, description="stdout reader started")
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task.cancelled()
        assert recording.processes and recording.processes[0].poll() is not None
        assert service._process is None
        assert service._connection_info is None
        await _assert_no_reader_threads()
    finally:
        await service.stop()
        EmbeddedPostgresService._reset_singleton()


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_after_worker_finished_cleans_owned_process(race_paths) -> None:
    """W3b：工作线程已完成（已 ready）后取消 → 收尾方回收本次尝试拥有的进程。"""
    service = _make_service(race_paths, "ready")
    try:
        await service.start()
        proc = service._process
        assert proc is not None and proc.poll() is None
        attempt = svc_module._StartAttempt()
        attempt.mark_started()
        attempt.mark_finished()
        attempt.publish_process(proc)
        await asyncio.get_running_loop().run_in_executor(None, service._finalize_cancelled_start, attempt)
        assert proc.poll() is not None
        assert service._process is None
        assert service._connection_info is None
        await _assert_no_reader_threads()
    finally:
        EmbeddedPostgresService._reset_singleton()


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_second_start_keeps_existing_process(race_paths, monkeypatch) -> None:
    """重复 start：取消第二次 start 不得误杀第一次启动的进程。"""
    service = _make_service(race_paths, "ready")
    entered = threading.Event()
    release = threading.Event()
    original_start_sync = service._start_sync

    try:
        await service.start()
        assert service._process is not None and service._process.poll() is None

        def delayed_start_sync(attempt):
            entered.set()
            assert release.wait(10), "test did not release blocked worker"
            return original_start_sync(attempt)

        monkeypatch.setattr(service, "_start_sync", delayed_start_sync)
        task = asyncio.create_task(service.start())
        await _wait_thread_event(entered, description="second start worker entered")
        task.cancel()
        # 必须先释放工作线程：取消收尾在等待 finished 握手，若延后释放会等到
        # blocked_start_sync 的 wait 超时（测试变成 10s 空转并依赖断言失败）
        release.set()
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await task
        assert isinstance(exc_info.value, asyncio.CancelledError)
        assert task.cancelled()
        assert service._process is not None and service._process.poll() is None
        assert service._connection_info is not None
    finally:
        await service.stop()
        EmbeddedPostgresService._reset_singleton()


# =============================================================================
# D02-08：start 失败后的归属校验清理（不得误杀非本次 attempt 拥有的进程）
# =============================================================================
@pytest.mark.asyncio(loop_scope="function")
async def test_cleanup_attempt_process_reclaims_owned_process(race_paths) -> None:
    """归属匹配：实例进程即本次尝试进程 → 照常回收并清空实例状态。"""
    service = _make_service(race_paths, "ready")
    try:
        await service.start()
        proc = service._process
        assert proc is not None and proc.poll() is None
        attempt = svc_module._StartAttempt()
        attempt.publish_process(proc)
        cleaned = await asyncio.get_running_loop().run_in_executor(None, service._cleanup_attempt_process, attempt)
        assert cleaned is True
        assert proc.poll() is not None
        assert service._process is None
        assert service._connection_info is None
        assert attempt.owned_process is None
        await _assert_no_reader_threads()
    finally:
        EmbeddedPostgresService._reset_singleton()


@pytest.mark.asyncio(loop_scope="function")
async def test_cleanup_attempt_process_keeps_process_of_other_attempt(race_paths) -> None:
    """归属不匹配：实例已被后续 start 接管 → 不触碰任何进程与实例字段。"""
    service = _make_service(race_paths, "ready")
    other_binary = _mock_binary(race_paths, "never_ready")
    raw: subprocess.Popen[str] | None = None
    try:
        await service.start()
        live = service._process
        assert live is not None and live.poll() is None
        raw = _raw_sidecar_process(other_binary, race_paths)
        attempt = svc_module._StartAttempt()
        attempt.publish_process(raw)
        cleaned = await asyncio.get_running_loop().run_in_executor(None, service._cleanup_attempt_process, attempt)
        assert cleaned is False
        # 实例的健康 sidecar 未被误杀，连接信息保留
        assert service._process is live
        assert live.poll() is None
        assert service._connection_info is not None
        # 非实例所有的进程也不被触碰，仅丢弃本 attempt 的句柄引用
        assert raw.poll() is None
        assert attempt.owned_process is None
    finally:
        _terminate_raw_process(raw)
        await service.stop()
        EmbeddedPostgresService._reset_singleton()


@pytest.mark.asyncio(loop_scope="function")
async def test_cleanup_attempt_without_owned_process_keeps_instance(race_paths) -> None:
    """本次尝试未 Popen（句柄为空）：实例进程不得被清理。"""
    service = _make_service(race_paths, "ready")
    try:
        await service.start()
        live = service._process
        assert live is not None and live.poll() is None
        attempt = svc_module._StartAttempt()
        cleaned = await asyncio.get_running_loop().run_in_executor(None, service._cleanup_attempt_process, attempt)
        assert cleaned is False
        assert service._process is live
        assert live.poll() is None
        assert service._connection_info is not None
    finally:
        await service.stop()
        EmbeddedPostgresService._reset_singleton()


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_start_does_not_kill_process_started_meanwhile(race_paths, monkeypatch) -> None:
    """并发交错：A 的 start 失败后、其清理未执行前 B 已启动健康 sidecar。

    D02-08 回归：旧实现（``except BaseException`` 无条件调实例级
    ``_cleanup_failed_start``）会在此窗口误杀 B 的进程并清空 ``_connection_info``。
    """
    service = _make_service(race_paths, "never_ready")
    ready_binary = _mock_binary(race_paths, "ready")
    service._start_timeout = 1.0
    cleanup_entered = threading.Event()
    release = threading.Event()
    original_cleanup = service._cleanup_attempt_process

    def gated_cleanup(attempt: svc_module._StartAttempt) -> bool:
        cleanup_entered.set()
        assert release.wait(15), "test did not release failed-start cleanup"
        return original_cleanup(attempt)

    monkeypatch.setattr(service, "_cleanup_attempt_process", gated_cleanup)
    try:
        task_a = asyncio.create_task(service.start())
        await _wait_thread_event(cleanup_entered, description="attempt A cleanup entered")
        # A 已失败并清空了自己的实例状态；此刻 B 用 ready 版 sidecar 成功启动
        service._sidecar_binary = ready_binary
        service._start_timeout = 5.0
        info_b = await service.start()
        proc_b = service._process
        assert proc_b is not None and proc_b.poll() is None
        release.set()
        with pytest.raises(EmbeddedPostgresStartError) as exc_info:
            await task_a
        assert "before ready line" in str(exc_info.value)
        # A 的收尾不得动 B 的进程与连接信息
        assert service._process is proc_b
        assert proc_b.poll() is None
        assert service._connection_info is not None
        assert service._connection_info.url == info_b.url
    finally:
        release.set()
        await service.stop()
        EmbeddedPostgresService._reset_singleton()
