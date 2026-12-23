# pyright: reportAttributeAccessIssue=false
# 本文件含测试替身/mock/monkey-patch 模式，触发 动态属性访问（mock/stub/monkey-patch）。
# pyright 无法验证替身类与生产类型的兼容性，统一在此文件局部禁用相关告警，
# 测试行为由测试用例本身验证。

import asyncio
import multiprocessing
import os
import queue
import threading
import time
from pathlib import Path

import pytest
from unittest.mock import patch, MagicMock, AsyncMock

from core.model_management_types import (
    AdapterResponse,
    AttemptContext,
    InferenceRequest,
    ResolvedConnection,
)
from services.local_model_manager import (
    LocalModelManager,
    _DEFAULT_INVOKE_SYSTEM_PROMPT,
    _HAS_LLAMA_CPP,
    _SENTINEL,
    _EnsureAttempt,
    _model_tag_of,
    _persistent_worker,
    _probe_llama_cpp,
    _validate_model_file,
)
from utils.thread_pool import TaskType

pytestmark = pytest.mark.unit

# Save real class references before any patching replaces them on the multiprocessing module
_RealProcess = multiprocessing.Process
_RealQueue = multiprocessing.Queue


class TestLocalModelManagerGetLoadedModelPath:
    def test_no_model_loaded(self):
        mgr = LocalModelManager()
        assert mgr.get_loaded_model_path() == ""

    def test_with_model_path(self):
        mgr = LocalModelManager()
        mgr._model_path = "/path/to/model.gguf"
        assert mgr.get_loaded_model_path() == "/path/to/model.gguf"


class TestLocalModelManagerGetLoadedModelSha256:
    def test_no_model_loaded(self):
        mgr = LocalModelManager()
        assert mgr.get_loaded_model_sha256() == ""

    def test_with_sha256(self):
        mgr = LocalModelManager()
        mgr._model_sha256 = "abc123"
        assert mgr.get_loaded_model_sha256() == "abc123"


class TestLocalModelManagerCalculateFileSha256:
    def test_nonexistent_file(self):
        result = LocalModelManager.calculate_file_sha256("/nonexistent/file.gguf")
        assert result == ""


class TestLocalModelManagerGetInstance:
    @pytest.mark.asyncio
    async def test_creates_instance(self):
        instance = await LocalModelManager.get_instance()
        assert instance is not None


class TestLocalModelManagerUnloadModel:
    def test_unload_no_model(self):
        mgr = LocalModelManager()
        mgr.unload_model()
        assert mgr._worker_ready is False
        assert mgr._model_path == ""

    def test_unload_with_model(self):
        mgr = LocalModelManager()
        mgr._worker_ready = True
        mgr._model_path = "/path/to/model.gguf"
        with patch.object(mgr, "_shutdown_worker_locked"):
            mgr.unload_model()
        assert mgr._model_path == ""
        assert mgr._model_sha256 == ""
        assert mgr._model_stat == (0, 0)
        assert mgr._last_config == {}


class TestValidateModelFile:
    """review 06 F14: _validate_model_file 轻量校验（resolve/存在性/GGUF magic header）。"""

    def _write(self, path, payload: bytes) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return str(path)

    def test_valid_gguf(self, tmp_path):
        p = tmp_path / "model.gguf"
        assert _validate_model_file(self._write(p, b"GGUF" + b"rest-of-file")) is True

    def test_magic_based_not_suffix(self, tmp_path):
        # 非 .gguf 后缀但魔数为 GGUF 的真模型应通过（llama.cpp 以魔数识别格式）
        p = tmp_path / "model.bin"
        assert _validate_model_file(self._write(p, b"GGUF" + b"metadata")) is True

    def test_normalizes_path_with_dotdot(self, tmp_path):
        # resolve() 将嵌套 ".." 规范化后仍应通过真实文件校验
        p = tmp_path / "model.gguf"
        self._write(p, b"GGUF\nmetadata")
        nested = tmp_path / "sub" / ".." / "model.gguf"
        assert _validate_model_file(str(nested)) is True

    def test_nonexistent_file(self, tmp_path):
        assert _validate_model_file(str(tmp_path / "missing.gguf")) is False

    def test_directory(self, tmp_path):
        d = tmp_path / "model.gguf"
        d.mkdir(parents=True, exist_ok=True)
        assert _validate_model_file(str(d)) is False

    def test_uppercase_suffix_accepted(self, tmp_path):
        p = tmp_path / "MODEL.GGUF"
        assert _validate_model_file(self._write(p, b"GGUF")) is True

    def test_bad_magic_header(self, tmp_path):
        p = tmp_path / "model.gguf"
        assert _validate_model_file(self._write(p, b"FAKE" + b"payload")) is False

    def test_empty_file(self, tmp_path):
        p = tmp_path / "model.gguf"
        path = self._write(p, b"")
        assert _validate_model_file(path) is False

    def test_invalid_path_string(self):
        # 不可解析路径（含 NUL）应被拒绝而非抛异常
        assert _validate_model_file("bad\x00path") is False

    def test_resolve_error_returns_false(self, tmp_path):
        # resolve() 抛出 OSError 时按校验失败处理
        with patch("pathlib.Path.resolve", side_effect=OSError("resolve failed")):
            assert _validate_model_file(str(tmp_path / "m.gguf")) is False

    def test_read_error_returns_false(self, tmp_path):
        # 文件可 stat 但读取失败（IO 错误）时按校验失败处理
        p = tmp_path / "m.gguf"
        p.write_bytes(b"GGUF")
        with (
            patch.object(Path, "is_file", return_value=True),
            patch.object(Path, "open", side_effect=OSError("read failed")),
        ):
            assert _validate_model_file(str(p)) is False


class TestLocalModelManagerLoadModel:
    @pytest.mark.asyncio
    async def test_no_llama_cpp(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", False):
            mgr = LocalModelManager()
            result = await mgr.load_model("/path/to/model.gguf")
            assert result is False


class TestPersistentWorkerEnsureWorker:
    def test_ensure_worker_returns_true_if_already_ready(self):
        mgr = LocalModelManager()
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._worker_ready = True
        mgr._model_path = "/path/to/model.gguf"

        result = mgr._ensure_worker_impl("/path/to/model.gguf", {})
        assert result is True

    def test_ensure_worker_restarts_if_model_path_changed(self):
        mgr = LocalModelManager()
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._worker_ready = True
        mgr._model_path = "/old/model.gguf"

        with (
            patch.object(mgr, "_shutdown_worker_locked"),
            patch("services.local_model_manager.multiprocessing.Process") as mock_proc_cls,
            patch("services.local_model_manager.multiprocessing.Queue") as mock_queue_cls,
        ):
            mock_res_queue = MagicMock(spec=queue.Queue)
            mock_res_queue.get.return_value = ("ready", "/new/model.gguf", 0)
            mock_req_queue = MagicMock(spec=queue.Queue)
            mock_queue_cls.side_effect = [mock_req_queue, mock_res_queue]

            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.is_alive.return_value = True
            mock_proc_cls.return_value = mock_proc

            result = mgr._ensure_worker_impl("/new/model.gguf", {"n_threads": 4})
            assert result is True
            mgr._shutdown_worker_locked.assert_called_once_with()

    def test_ensure_worker_returns_true_on_process_start(self):
        mgr = LocalModelManager()
        mgr._worker_proc = None
        mgr._worker_ready = False

        with (
            patch.object(mgr, "_shutdown_worker_locked"),
            patch("services.local_model_manager.multiprocessing.Process") as mock_proc_cls,
            patch("services.local_model_manager.multiprocessing.Queue") as mock_queue_cls,
        ):
            mock_res_queue = MagicMock(spec=queue.Queue)
            mock_req_queue = MagicMock(spec=queue.Queue)
            mock_queue_cls.side_effect = [mock_req_queue, mock_res_queue]

            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.is_alive.return_value = True
            mock_proc_cls.return_value = mock_proc

            result = mgr._ensure_worker_impl("/path/to/model.gguf", {})
            assert result is True

    @pytest.mark.asyncio
    async def test_await_worker_ready_returns_false_on_load_failure(self):
        mgr = LocalModelManager()
        mgr._worker_ready = False
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.return_value = (
            "error",
            "Model load failed: no file",
            0,
        )
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        with patch.object(mgr, "_shutdown_worker"):
            result = await mgr._await_worker_ready()
            assert result is False
            assert mgr._worker_ready is False
            mgr._shutdown_worker.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_await_worker_ready_returns_true_on_ready(self):
        mgr = LocalModelManager()
        mgr._worker_ready = False
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.return_value = ("ready", "/path/to/model.gguf", 0)
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        result = await mgr._await_worker_ready()
        assert result is True
        assert mgr._worker_ready is True

    @pytest.mark.asyncio
    async def test_await_worker_ready_detects_worker_crash(self):
        mgr = LocalModelManager()
        mgr._worker_ready = False
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.side_effect = queue.Empty
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = False
        mgr._worker_proc.exitcode = -11

        with patch.object(mgr, "_shutdown_worker"):
            result = await mgr._await_worker_ready(timeout=1)
            assert result is False
            assert mgr._worker_ready is False
            mgr._shutdown_worker.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_await_worker_ready_respects_cancel_event(self):
        mgr = LocalModelManager()
        mgr._worker_ready = False
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.side_effect = queue.Empty
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._cancel_event.set()

        with patch.object(mgr, "_shutdown_worker"):
            result = await mgr._await_worker_ready(timeout=1)
            assert result is False
            mgr._shutdown_worker.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_await_worker_ready_no_result_queue(self):
        mgr = LocalModelManager()
        mgr._result_queue = None

        result = await mgr._await_worker_ready()
        assert result is False


class TestPersistentWorkerShutdownWorker:
    def test_shutdown_worker_sends_sentinel(self):
        from services.local_model_manager import _SENTINEL

        mgr = LocalModelManager()
        # spec omitted: needs close/join_thread (multiprocessing.Queue) and get/put (queue.Queue)
        mock_req_queue = MagicMock()
        mock_proc = MagicMock(spec=_RealProcess)
        mock_proc.is_alive.return_value = True
        mock_proc.join.return_value = None
        mgr._request_queue = mock_req_queue
        mgr._worker_proc = mock_proc
        # spec omitted: same reason as mock_req_queue above
        mgr._result_queue = MagicMock()
        mgr._worker_ready = True

        mgr._shutdown_worker()

        mock_req_queue.put.assert_called_once_with(_SENTINEL, timeout=2.0)
        assert mgr._worker_proc is None
        assert mgr._worker_ready is False

    def test_shutdown_worker_terminates_if_join_times_out(self):
        mgr = LocalModelManager()
        # spec omitted: needs close/join_thread (multiprocessing.Queue) and get/put (queue.Queue)
        mock_req_queue = MagicMock()
        mock_proc = MagicMock(spec=_RealProcess)
        mock_proc.is_alive.side_effect = [True, True, False]
        mock_proc.join.return_value = None
        mgr._request_queue = mock_req_queue
        mgr._worker_proc = mock_proc
        # spec omitted: same reason as mock_req_queue above
        mgr._result_queue = MagicMock()
        mgr._worker_ready = True

        mgr._shutdown_worker()

        mock_proc.terminate.assert_called_once_with()

    def test_shutdown_worker_kills_if_terminate_fails(self):
        mgr = LocalModelManager()
        # spec omitted: needs close/join_thread (multiprocessing.Queue) and get/put (queue.Queue)
        mock_req_queue = MagicMock()
        mock_proc = MagicMock(spec=_RealProcess)
        mock_proc.is_alive.side_effect = [True, True, True, False]
        mock_proc.join.return_value = None
        mgr._request_queue = mock_req_queue
        mgr._worker_proc = mock_proc
        # spec omitted: same reason as mock_req_queue above
        mgr._result_queue = MagicMock()
        mgr._worker_ready = True

        mgr._shutdown_worker()

        mock_proc.kill.assert_called_once_with()

    def test_shutdown_worker_noop_if_no_proc(self):
        mgr = LocalModelManager()
        mgr._worker_proc = None
        mgr._request_queue = None
        mgr._result_queue = None
        mgr._shutdown_worker()
        assert mgr._worker_proc is None
        assert mgr._worker_ready is False

    def test_unload_model_calls_shutdown_worker(self):
        mgr = LocalModelManager()
        with patch.object(mgr, "_shutdown_worker_locked") as mock_sw:
            mgr.unload_model()
            mock_sw.assert_called_once_with(force=False)

    def test_unload_model_force_propagates(self):
        mgr = LocalModelManager()
        with patch.object(mgr, "_shutdown_worker_locked") as mock_sw:
            mgr.unload_model(force=True)
            mock_sw.assert_called_once_with(force=True)

    def test_unload_model_resets_state_while_holding_worker_lock(self):
        """D06-11：shutdown 与元数据清空在 _worker_lock 内原子完成。"""
        mgr = LocalModelManager()
        mgr._model_path = "/path/to/model.gguf"
        mgr._model_sha256 = "abc"
        mgr._last_config = {"n_threads": 4}
        mgr._pending_identity = ("p", (1, 2), {})
        observed: dict = {}

        def _fake_locked(*, force=False, generation=None):
            observed["locked"] = mgr._worker_lock.locked()
            observed["model_path_before_reset"] = mgr._model_path

        with patch.object(mgr, "_shutdown_worker_locked", side_effect=_fake_locked):
            mgr.unload_model()

        assert observed["locked"] is True
        assert observed["model_path_before_reset"] == "/path/to/model.gguf"
        assert mgr._model_path == ""
        assert mgr._model_sha256 == ""
        assert mgr._model_stat == (0, 0)
        assert mgr._last_config == {}
        assert mgr._pending_identity is None

    def test_shutdown_worker_force_skips_sentinel(self):
        """force=True 时不发送 sentinel，直接 terminate。"""
        mgr = LocalModelManager()
        mock_req_queue = MagicMock()
        mock_proc = MagicMock(spec=_RealProcess)
        mock_proc.is_alive.side_effect = [True, False]
        mock_proc.join.return_value = None
        mgr._request_queue = mock_req_queue
        mgr._worker_proc = mock_proc
        mgr._result_queue = MagicMock()
        mgr._worker_ready = True

        mgr._shutdown_worker(force=True)

        mock_req_queue.put.assert_not_called()
        mock_proc.terminate.assert_called_once_with()
        mock_proc.kill.assert_not_called()

    def test_shutdown_worker_force_kills_if_terminate_fails(self):
        """force=True 且 terminate 后仍存活时，升级到 kill。"""
        mgr = LocalModelManager()
        mock_req_queue = MagicMock()
        mock_proc = MagicMock(spec=_RealProcess)
        mock_proc.is_alive.side_effect = [True, True, False]
        mock_proc.join.return_value = None
        mgr._request_queue = mock_req_queue
        mgr._worker_proc = mock_proc
        mgr._result_queue = MagicMock()
        mgr._worker_ready = True

        mgr._shutdown_worker(force=True)

        mock_req_queue.put.assert_not_called()
        mock_proc.terminate.assert_called_once_with()
        mock_proc.kill.assert_called_once_with()


class TestShutdownWorkerForcedKillQueueTeardown:
    """D06-08：强制终止后不得 join feeder 线程（持 _worker_lock 等满管道即死锁）。"""

    @staticmethod
    def _mgr_with_queues(is_alive_sequence: list[bool]) -> tuple[LocalModelManager, MagicMock, MagicMock]:
        mgr = LocalModelManager()
        # spec omitted: needs close/join_thread/cancel_join_thread (multiprocessing.Queue)
        mock_req_queue = MagicMock()
        # spec omitted: same reason as mock_req_queue above
        mock_res_queue = MagicMock()
        mock_proc = MagicMock(spec=_RealProcess)
        mock_proc.is_alive.side_effect = is_alive_sequence
        mock_proc.join.return_value = None
        mgr._request_queue = mock_req_queue
        mgr._result_queue = mock_res_queue
        mgr._worker_proc = mock_proc
        mgr._worker_ready = True
        return mgr, mock_req_queue, mock_res_queue

    def test_force_kill_cancels_join_thread(self):
        """force=True：terminate 后两个队列均 cancel_join_thread() + close()，不 join_thread()。"""
        mgr, mock_req_queue, mock_res_queue = self._mgr_with_queues([True, False])

        mgr._shutdown_worker(force=True)

        for queue_mock in (mock_req_queue, mock_res_queue):
            queue_mock.cancel_join_thread.assert_called_once_with()
            queue_mock.close.assert_called_once_with()
            queue_mock.join_thread.assert_not_called()
        assert mgr._worker_proc is None

    def test_grace_timeout_then_terminate_cancels_join_thread(self):
        """非 force 但 sentinel 宽限后仍 terminate：同属强制终止，不 join feeder。"""
        mgr, mock_req_queue, _ = self._mgr_with_queues([True, True, False])

        mgr._shutdown_worker()

        mock_req_queue.put.assert_called_once_with(_SENTINEL, timeout=2.0)
        mock_req_queue.cancel_join_thread.assert_called_once_with()
        mock_req_queue.join_thread.assert_not_called()

    def test_graceful_shutdown_still_joins_feeder_thread(self):
        """非取消路径行为不变：sentinel 后进程正常退出仍 close() + join_thread()。"""
        mgr, mock_req_queue, mock_res_queue = self._mgr_with_queues([True, False])

        mgr._shutdown_worker()

        for queue_mock in (mock_req_queue, mock_res_queue):
            queue_mock.join_thread.assert_called_once_with()
            queue_mock.cancel_join_thread.assert_not_called()


class TestPersistentWorkerModelReuse:
    @pytest.mark.asyncio
    async def test_second_inference_reuses_worker(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"

            ensure_call_count = 0

            def mock_ensure(model_path, core_config):
                nonlocal ensure_call_count
                ensure_call_count += 1
                mgr._worker_ready = True
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True
                if mgr._request_queue is None:
                    mgr._request_queue = MagicMock(spec=queue.Queue)
                if mgr._result_queue is None:
                    mgr._result_queue = MagicMock(spec=queue.Queue)
                return True

            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(side_effect=mock_ensure)),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }

                mgr._result_queue = MagicMock(spec=queue.Queue)
                mgr._result_queue.get_nowait.return_value = ("ok", 0, 0, "first result")
                result1 = await mgr.run_inference("first prompt")
                assert result1 == "first result"

                mgr._result_queue.get_nowait.return_value = ("ok", 1, 0, "second result")
                result2 = await mgr.run_inference("second prompt")
                assert result2 == "second result"

                assert ensure_call_count == 2

    @pytest.mark.asyncio
    async def test_file_not_found(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            result = await mgr.load_model("/nonexistent/model.gguf")
            assert result is False

    @pytest.mark.asyncio
    async def test_same_model_skip_reload(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._worker_ready = True
            mgr._model_path = "/path/to/model.gguf"
            mgr._model_stat = (0, 0)
            # F25 复用口径：快路径需核实 proc 存活
            mgr._worker_proc = MagicMock(spec=_RealProcess)
            mgr._worker_proc.is_alive.return_value = True
            mgr._last_config = {
                "n_threads": 4,
                "n_batch": 1024,
                "n_ctx": 4096,
                "n_gpu_layers": 0,
                "flash_attn": True,
            }
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=0, st_size=0)),
            ):
                result = await mgr.load_model(
                    "/path/to/model.gguf",
                    config={
                        "n_threads": 4,
                        "n_batch": 1024,
                        "n_ctx": 4096,
                        "n_gpu_layers": 0,
                        "flash_attn": True,
                    },
                )
                assert result is True


class TestLocalModelManagerRunInference:
    @pytest.mark.asyncio
    async def test_no_llama_cpp(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", False):
            mgr = LocalModelManager()
            with pytest.raises(ImportError, match="llama-cpp-python not installed") as exc_info:
                await mgr.run_inference("test prompt")
            assert isinstance(exc_info.value, ImportError)

    @pytest.mark.asyncio
    async def test_no_model_configured(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with patch(
                "utils.config_handler.ConfigHandler.get_local_ai_config",
                return_value={"local_model_path": ""},
            ):
                with pytest.raises(RuntimeError, match="not configured"):
                    await mgr.run_inference("test prompt")


class TestLocalModelManagerCalculateSha256:
    def test_nonexistent_file(self):
        result = LocalModelManager.calculate_file_sha256("/nonexistent/file.gguf")
        assert result == ""


class TestLocalModelManagerConstants:
    def test_has_llama_cpp_is_bool(self):
        assert isinstance(_HAS_LLAMA_CPP, bool)


class TestLocalModelManagerGetModelInfo:
    def test_get_loaded_model_path_empty(self):
        mgr = LocalModelManager.__new__(LocalModelManager)
        mgr._model_path = ""
        assert mgr.get_loaded_model_path() == ""

    def test_get_loaded_model_sha256_empty(self):
        mgr = LocalModelManager.__new__(LocalModelManager)
        mgr._model_sha256 = ""
        assert mgr.get_loaded_model_sha256() == ""

    def test_get_loaded_model_path_set(self):
        mgr = LocalModelManager.__new__(LocalModelManager)
        mgr._model_path = "/path/to/model.gguf"
        assert mgr.get_loaded_model_path() == "/path/to/model.gguf"


class TestLocalModelManagerGetters:
    def test_get_loaded_model_path_empty(self):
        LocalModelManager._model_path = ""
        assert LocalModelManager._model_path == ""

    def test_get_loaded_model_sha256_empty(self):
        LocalModelManager._model_sha256 = ""
        assert LocalModelManager._model_sha256 == ""


class TestLocalModelManagerReset:
    def test_reset_clears_instance(self):
        LocalModelManager._instance = MagicMock(spec=LocalModelManager)
        LocalModelManager._reset_singleton()
        assert LocalModelManager._instance is None


class TestLocalModelManagerCalculateFileSha256Success:
    def test_with_real_file(self, tmp_path):
        p = tmp_path / "model.gguf"
        p.write_bytes(b"hello world")
        result = LocalModelManager.calculate_file_sha256(str(p))
        assert result != ""


class TestLocalModelManagerLoadModelWithLlama:
    @pytest.mark.asyncio
    async def test_load_model_success(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="abc123")
                result = await mgr.load_model("/path/to/model.gguf", config={"n_threads": 2})
                assert result is True
                assert mgr._model_path == "/path/to/model.gguf"
                assert mgr._model_sha256 == "abc123"

    @pytest.mark.asyncio
    async def test_load_model_failure(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
            ):
                # 首次 run_async 为文件校验（offload），第二次为 SHA-256 计算；
                # 让 SHA-256 阶段抛错以复现「加载失败」路径。
                mock_tpm.return_value.run_async = AsyncMock(side_effect=[True, Exception("load failed")])
                result = await mgr.load_model("/path/to/model.gguf")
                assert result is False
                assert mgr._model_path == ""

    @pytest.mark.asyncio
    async def test_load_model_no_config(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_local_ai_config.return_value = {"n_threads": 4}
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="sha256val")
                result = await mgr.load_model("/path/to/model.gguf")
                assert result is True

    @pytest.mark.asyncio
    async def test_load_model_ensure_worker_fails(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=False)),
            ):
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="abc123")
                result = await mgr.load_model("/path/to/model.gguf", config={"n_threads": 2})
                assert result is False

    @pytest.mark.asyncio
    async def test_load_model_await_worker_fails(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=False),
            ):
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="abc123")
                result = await mgr.load_model("/path/to/model.gguf", config={"n_threads": 2})
                assert result is False

    @pytest.mark.asyncio
    async def test_load_model_persist_sha256_failure_logs_sanitized_error(self, caplog):
        """R9: save_config 抛含 secret 的异常时，日志不得出现明文 secret（覆盖 L655-660）。"""
        import logging

        from utils.sanitizers import DataSanitizer

        leaked_secret = "sk-test-secret-do-not-leak-9f8e7d6c"
        DataSanitizer.register_secret(leaked_secret)
        try:
            with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
                mgr = LocalModelManager()
                with (
                    patch("os.path.exists", return_value=True),
                    patch("services.local_model_manager._validate_model_file", return_value=True),
                    patch.object(LocalModelManager, "calculate_file_sha256", return_value="abc123"),
                    # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                    patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                    patch.object(LocalModelManager, "_get_load_lock"),
                    patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                    patch("services.local_model_manager.ConfigHandler") as mock_ch,
                    patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                    patch.object(mgr, "_await_worker_ready", return_value=True),
                ):
                    mock_ch.get_typed.return_value = ""
                    mock_ch.save_config.side_effect = ValueError(f"persist failed: {leaked_secret}")

                    async def _dispatch(_task_type, func, *args, **kwargs):
                        # 让 offload 调用真正执行目标函数，以验证 save_config 的异常
                        # 经线程池 await 回到事件循环后仍被本地捕获并脱敏记录。
                        return func(*args, **kwargs)

                    mock_tpm.return_value.run_async = AsyncMock(side_effect=_dispatch)
                    with caplog.at_level(logging.WARNING):
                        result = await mgr.load_model("/path/to/model.gguf", config={"n_threads": 2})

                    # 持久化失败不阻塞加载流程
                    assert result is True
                    assert mgr._model_path == "/path/to/model.gguf"
                    assert mgr._model_sha256 == "abc123"
                    # R9：%s 格式化部分必须经 sanitize_error 脱敏（exc_info traceback
                    # 由解释器控制，是项目接受的折衷，见 M9 检视报告 §3.1 反证 5）
                    warning_records = [
                        rec
                        for rec in caplog.records
                        if rec.levelno == logging.WARNING and "Failed to persist model SHA-256" in rec.getMessage()
                    ]
                    assert len(warning_records) == 1, "expected exactly one warning log"
                    assert leaked_secret not in warning_records[0].getMessage()
                    assert "***" in warning_records[0].getMessage()
        finally:
            # 清理注册的 secret，避免污染其他测试
            DataSanitizer._reset_known_secrets()


class TestLocalModelManagerLoadModelIOOffload:
    """R16: load_model 的文件校验与 SHA-256 持久化必须经线程池 offload。"""

    @pytest.mark.asyncio
    async def test_validate_model_file_runs_in_thread_pool(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("services.local_model_manager._validate_model_file", return_value=False) as mock_validate,
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
            ):
                mock_tpm.return_value.run_async = AsyncMock(return_value=False)

                result = await mgr.load_model("/path/to/model.gguf")

                assert result is False
                awaited = mock_tpm.return_value.run_async.await_args_list
                assert len(awaited) == 1
                assert awaited[0].args[0] is TaskType.IO
                assert awaited[0].args[1] is mock_validate
                assert awaited[0].args[2] == "/path/to/model.gguf"

    @pytest.mark.asyncio
    async def test_sha256_persist_runs_in_thread_pool(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                patch.object(LocalModelManager, "calculate_file_sha256", return_value="abc123"),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_typed.return_value = ""

                async def _dispatch(_task_type, func, *args, **kwargs):
                    return func(*args, **kwargs)

                mock_tpm.return_value.run_async = AsyncMock(side_effect=_dispatch)

                result = await mgr.load_model("/path/to/model.gguf", config={"n_threads": 2})

                assert result is True
                persist_calls = [
                    call
                    for call in mock_tpm.return_value.run_async.await_args_list
                    if call.args[1] is mock_ch.save_config
                ]
                assert len(persist_calls) == 1
                assert persist_calls[0].args[0] is TaskType.IO
                assert persist_calls[0].args[2] == {
                    "local_model_sha256": "abc123",
                    "local_model_sha256_path": "/path/to/model.gguf",
                }

    @pytest.mark.asyncio
    async def test_validation_offload_error_returns_false(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with patch("services.local_model_manager.ThreadPoolManager") as mock_tpm:
                mock_tpm.return_value.run_async = AsyncMock(side_effect=RuntimeError("pool unavailable"))

                result = await mgr.load_model("/path/to/model.gguf")

                assert result is False
                assert mgr._model_path == ""

    @pytest.mark.asyncio
    async def test_cancelled_during_validation_propagates(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with patch("services.local_model_manager.ThreadPoolManager") as mock_tpm:
                mock_tpm.return_value.run_async = AsyncMock(side_effect=asyncio.CancelledError())

                with pytest.raises(asyncio.CancelledError) as exc_info:
                    await mgr.load_model("/path/to/model.gguf")

                assert isinstance(exc_info.value, asyncio.CancelledError)
                assert mgr._model_path == ""
                assert mgr._is_loading is False

    @pytest.mark.asyncio
    async def test_cancelled_during_persist_keeps_loaded_model_state(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                patch.object(LocalModelManager, "calculate_file_sha256", return_value="abc123"),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_typed.return_value = ""

                async def _dispatch(_task_type, func, *args, **kwargs):
                    if func is mock_ch.save_config:
                        raise asyncio.CancelledError()
                    return func(*args, **kwargs)

                mock_tpm.return_value.run_async = AsyncMock(side_effect=_dispatch)

                with pytest.raises(asyncio.CancelledError) as exc_info:
                    await mgr.load_model("/path/to/model.gguf", config={"n_threads": 2})

                assert isinstance(exc_info.value, asyncio.CancelledError)
                # 取消发生在模型已就绪后：加载结果不被回滚，但加载标志必须复位（R2）。
                assert mgr._model_path == "/path/to/model.gguf"
                assert mgr._model_sha256 == "abc123"
                assert mgr._is_loading is False


class TestLocalModelManagerRunInferenceWithModel:
    @pytest.mark.asyncio
    async def test_run_inference_success(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }

                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_res_queue = MagicMock(spec=queue.Queue)
                mock_res_queue.get_nowait.return_value = ("ok", 0, 0, "result text")
                mgr._request_queue = mock_req_queue
                mgr._result_queue = mock_res_queue
                mgr._worker_ready = True
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                result = await mgr.run_inference("test prompt")
                assert result == "result text"

    @pytest.mark.asyncio
    async def test_run_inference_timeout(self):
        from services.local_model_manager import LocalInferenceTimeoutError

        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
                patch.object(mgr, "_shutdown_worker"),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 1,
                }

                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_res_queue = MagicMock(spec=queue.Queue)
                mock_res_queue.get_nowait.side_effect = queue.Empty
                mgr._request_queue = mock_req_queue
                mgr._result_queue = mock_res_queue
                mgr._worker_ready = True
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                with pytest.raises(LocalInferenceTimeoutError, match=r"Local inference timed out \(1s\)") as exc_info:
                    await mgr.run_inference("test prompt")
                assert isinstance(exc_info.value, LocalInferenceTimeoutError)

                mgr._shutdown_worker.assert_called_once_with(force=True)

    @pytest.mark.asyncio
    async def test_run_inference_error_response(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }

                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_res_queue = MagicMock(spec=queue.Queue)
                mock_res_queue.get_nowait.return_value = (
                    "error",
                    0,
                    0,
                    "something went wrong",
                )
                mgr._request_queue = mock_req_queue
                mgr._result_queue = mock_res_queue
                mgr._worker_ready = True
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                with pytest.raises(RuntimeError, match="Inference execution failed"):
                    await mgr.run_inference("test prompt")

    @pytest.mark.asyncio
    async def test_run_inference_worker_shutdown(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }

                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_res_queue = MagicMock(spec=queue.Queue)
                mock_res_queue.get_nowait.return_value = ("shutdown", "ok", 0)
                mgr._request_queue = mock_req_queue
                mgr._result_queue = mock_res_queue
                mgr._worker_ready = True
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                with pytest.raises(RuntimeError, match="Worker shut down unexpectedly"):
                    await mgr.run_inference("test prompt")
                assert mgr._worker_ready is False

    @pytest.mark.asyncio
    async def test_run_inference_request_queue_full(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }

                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_req_queue.put.side_effect = Exception("queue full")
                mgr._request_queue = mock_req_queue
                mgr._result_queue = MagicMock(spec=queue.Queue)
                mgr._worker_ready = True
                mgr._worker_proc = MagicMock(spec=_RealProcess)

                with pytest.raises(RuntimeError, match="Failed to send request to worker"):
                    await mgr.run_inference("test prompt")
                assert mgr._worker_ready is False


class TestLocalModelManagerUnloadSetsCancel:
    def test_unload_leaves_cancel_event_set(self):
        mgr = LocalModelManager()
        mgr._cancel_event.clear()
        with patch.object(mgr, "_shutdown_worker_locked"):
            mgr.unload_model()
        assert mgr._cancel_event.is_set()

    def test_unload_no_model_still_sets_cancel(self):
        mgr = LocalModelManager()
        mgr._cancel_event.clear()
        with patch.object(mgr, "_shutdown_worker_locked"):
            mgr.unload_model()
        assert mgr._cancel_event.is_set()


class TestLocalModelManagerLoadModelTimeout:
    """Verify load_model() passes the resolved timeout to _await_worker_ready()."""

    @pytest.mark.asyncio
    async def test_timeout_from_panel_config(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True) as mock_await,
            ):
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="sha256val")
                result = await mgr.load_model("/path/to/model.gguf", config={"timeout": 60, "n_threads": 4})
                assert result is True
                mock_await.assert_called_once_with(timeout=60.0)

    @pytest.mark.asyncio
    async def test_timeout_from_persisted_config(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True) as mock_await,
            ):
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="sha256val")
                result = await mgr.load_model(
                    "/path/to/model.gguf",
                    config={"local_model_timeout": 120, "n_threads": 4},
                )
                assert result is True
                mock_await.assert_called_once_with(timeout=120.0)

    @pytest.mark.asyncio
    async def test_timeout_default_when_missing(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True) as mock_await,
            ):
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="sha256val")
                result = await mgr.load_model("/path/to/model.gguf", config={"n_threads": 4})
                assert result is True
                mock_await.assert_called_once_with(timeout=180.0)


class TestLocalModelManagerLoadModelClearsCancel:
    """Verify load_model() clears _cancel_event before starting worker."""

    @pytest.mark.asyncio
    async def test_cancel_event_cleared_before_worker_start(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._cancel_event.set()
            assert mgr._cancel_event.is_set()

            async def _assert_cancel_cleared_then_return(*args, **kwargs):
                assert not mgr._cancel_event.is_set(), (
                    "cancel_event should be cleared before _await_worker_ready is called"
                )
                return True

            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(
                    mgr,
                    "_await_worker_ready",
                    side_effect=_assert_cancel_cleared_then_return,
                ),
            ):
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="sha256val")
                result = await mgr.load_model("/path/to/model.gguf", config={"n_threads": 4})
                assert result is True


class TestLocalModelManagerGetLoadLock:
    @pytest.mark.asyncio
    async def test_get_load_lock_returns_lock(self):
        lock = LocalModelManager._get_load_lock()
        assert lock is not None


class TestLocalModelManagerSubprocessCleanup:
    @pytest.mark.asyncio
    async def test_timeout_shuts_down_worker(self):
        from services.local_model_manager import LocalInferenceTimeoutError

        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
                patch.object(mgr, "_shutdown_worker"),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 1,
                }

                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_res_queue = MagicMock(spec=queue.Queue)
                mock_res_queue.get_nowait.side_effect = queue.Empty
                mgr._request_queue = mock_req_queue
                mgr._result_queue = mock_res_queue
                mgr._worker_ready = True
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                with pytest.raises(LocalInferenceTimeoutError, match=r"Local inference timed out \(1s\)") as exc_info:
                    await mgr.run_inference("test prompt")
                assert isinstance(exc_info.value, LocalInferenceTimeoutError)

                mgr._shutdown_worker.assert_called_once_with(force=True)

    @pytest.mark.asyncio
    async def test_worker_exits_without_result(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }

                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_res_queue = MagicMock(spec=queue.Queue)
                mock_res_queue.get_nowait.side_effect = queue.Empty
                mgr._request_queue = mock_req_queue
                mgr._result_queue = mock_res_queue
                mgr._worker_ready = True
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = False

                with pytest.raises(RuntimeError, match="exited without producing"):
                    await mgr.run_inference("test prompt")
                assert mgr._worker_ready is False


class TestLocalInferenceTimeoutErrorType:
    """E-P1-4: Verify LocalInferenceTimeoutError is a distinct RuntimeError subclass."""

    def test_is_runtime_error_subclass(self):
        from services.local_model_manager import LocalInferenceTimeoutError

        assert issubclass(LocalInferenceTimeoutError, RuntimeError), (
            "E-P1-4: LocalInferenceTimeoutError should be a RuntimeError subclass"
        )

    def test_not_timeout_error_subclass(self):
        from services.local_model_manager import LocalInferenceTimeoutError

        assert not issubclass(LocalInferenceTimeoutError, TimeoutError), (
            "E-P1-4: LocalInferenceTimeoutError should NOT be a TimeoutError subclass "
            "to avoid being caught by generic asyncio.TimeoutError handlers"
        )

    def test_can_be_raised_and_caught(self):
        from services.local_model_manager import LocalInferenceTimeoutError

        with pytest.raises(LocalInferenceTimeoutError, match="test timeout") as exc_info:
            raise LocalInferenceTimeoutError("test timeout")
        assert isinstance(exc_info.value, LocalInferenceTimeoutError)

    def test_caught_by_runtime_error(self):
        from services.local_model_manager import LocalInferenceTimeoutError

        with pytest.raises(RuntimeError, match="test timeout") as exc_info:
            raise LocalInferenceTimeoutError("test timeout")
        assert isinstance(exc_info.value, LocalInferenceTimeoutError)


class TestSentinelEqualityComparison:
    """BUG-1: _SENTINEL must use == not is for cross-process comparison."""

    def test_sentinel_eq_works_for_equal_string(self):
        from services.local_model_manager import _SENTINEL

        reconstructed = "__SHUTDOWN__"
        assert reconstructed == _SENTINEL

    def test_normal_request_not_equal_to_sentinel(self):
        from services.local_model_manager import _SENTINEL

        normal_request = ("prompt", 100, 0.7, "system")
        assert normal_request != _SENTINEL


class TestCancelEventInterruptsInference:
    """BUG-2: _cancel_event should be checked in run_inference polling loop."""

    @pytest.mark.asyncio
    async def test_cancel_event_raises_runtime_error(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._worker_ready = True
            mgr._model_path = "/fake/model.gguf"
            # F25 复用口径：快路径身份核对 = 路径 + stat + core_config + proc 存活
            mgr._model_stat = (0, 0)
            mgr._last_config = {
                "n_threads": 4,
                "n_batch": 1024,
                "n_ctx": 4096,
                "n_gpu_layers": 0,
                "flash_attn": True,
            }
            mgr._worker_proc = MagicMock(spec=_RealProcess)
            mgr._worker_proc.is_alive.return_value = True
            mgr._request_queue = MagicMock(spec=queue.Queue)
            mgr._result_queue = MagicMock(spec=queue.Queue)
            mgr._result_queue.get_nowait.side_effect = queue.Empty
            mgr._cancel_event.set()

            with (
                patch.object(mgr, "_shutdown_worker"),
                patch(
                    "services.local_model_manager.ConfigHandler.get_local_ai_config",
                    return_value={
                        "local_model_path": "/fake/model.gguf",
                        "local_model_timeout": 90,
                    },
                ),
            ):
                with pytest.raises(RuntimeError, match="Inference cancelled"):
                    await mgr.run_inference("test prompt")
                mgr._shutdown_worker.assert_called_once_with()


class TestLoadModelClearsCancelEvent:
    """load_model should clear _cancel_event on success so a fresh inference is not blocked."""

    @pytest.mark.asyncio
    async def test_cancel_event_cleared_on_load_success(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._cancel_event.set()

            async def _assert_cancel_cleared_then_return(*args, **kwargs):
                assert not mgr._cancel_event.is_set(), (
                    "cancel_event should be cleared before _await_worker_ready is called"
                )
                return True

            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=1, st_size=2)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(
                    mgr,
                    "_await_worker_ready",
                    side_effect=_assert_cancel_cleared_then_return,
                ),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/fake/model.gguf",
                    "local_model_timeout": 90,
                }
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="abc123")
                result = await mgr.load_model("/fake/model.gguf")
                assert result is True
                assert not mgr._cancel_event.is_set()


class TestShutdownWorkerLockedNoDeadlock:
    """Verify _ensure_worker calls _shutdown_worker_locked (not _shutdown_worker) to avoid reentrant deadlock."""

    def test_ensure_worker_calls_locked_version(self):
        mgr = LocalModelManager()
        mgr._worker_proc = None
        mgr._worker_ready = False

        with (
            patch.object(mgr, "_shutdown_worker_locked") as mock_locked,
            patch.object(mgr, "_shutdown_worker") as mock_public,
            patch("services.local_model_manager.multiprocessing.Process") as mock_proc_cls,
            patch("services.local_model_manager.multiprocessing.Queue") as mock_queue_cls,
        ):
            mock_req_queue = MagicMock(spec=queue.Queue)
            mock_res_queue = MagicMock(spec=queue.Queue)
            mock_queue_cls.side_effect = [mock_req_queue, mock_res_queue]

            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.is_alive.return_value = True
            mock_proc_cls.return_value = mock_proc

            mgr._ensure_worker_impl("/path/to/model.gguf", {})

            mock_locked.assert_called_once_with()
            mock_public.assert_not_called()

    def test_shutdown_worker_delegates_to_locked(self):
        mgr = LocalModelManager()
        mgr._worker_proc = None
        mgr._request_queue = None
        mgr._result_queue = None

        with patch.object(mgr, "_shutdown_worker_locked") as mock_locked:
            mgr._shutdown_worker()
            mock_locked.assert_called_once_with(force=False, generation=None)


class TestAwaitWorkerReadyPolling:
    """Comprehensive tests for the polling-based _await_worker_ready implementation."""

    @pytest.mark.asyncio
    async def test_timeout_with_alive_worker(self):
        """Worker is alive but never produces a result → timeout after specified duration."""
        mgr = LocalModelManager()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.side_effect = queue.Empty
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        with patch.object(mgr, "_shutdown_worker"):
            result = await mgr._await_worker_ready(timeout=0.5)
            assert result is False
            assert mgr._worker_ready is False
            mgr._shutdown_worker.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_worker_crash_with_exitcode_logged(self):
        """Worker crashes → detect is_alive()=False, log exitcode, return False quickly."""
        mgr = LocalModelManager()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.side_effect = queue.Empty
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = False
        mgr._worker_proc.exitcode = -6

        with patch.object(mgr, "_shutdown_worker"):
            with patch("services.local_model_manager.logger") as mock_logger:
                result = await mgr._await_worker_ready(timeout=5)
                assert result is False
                # Verify exitcode was logged
                # logger 改用 %s 参数化后，格式字符串含 "exitcode="，参数含 "-6"
                error_calls = [str(c) for c in mock_logger.error.call_args_list]
                assert any("exitcode=" in c and "-6" in c for c in error_calls)

    @pytest.mark.asyncio
    async def test_error_status_from_worker(self):
        """Worker sends ("error", msg) via queue → return False with _worker_ready=False."""
        mgr = LocalModelManager()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.return_value = ("error", "CUDA out of memory", 0)
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        with patch.object(mgr, "_shutdown_worker"):
            result = await mgr._await_worker_ready()
            assert result is False
            assert mgr._worker_ready is False
            mgr._shutdown_worker.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_ready_status_sets_worker_ready(self):
        """Worker sends ("ready", path, gen) → return True, _worker_ready=True."""
        mgr = LocalModelManager()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.return_value = ("ready", "/path/to/model.gguf", 0)
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        result = await mgr._await_worker_ready()
        assert result is True
        assert mgr._worker_ready is True

    @pytest.mark.asyncio
    async def test_cancel_event_aborts_waiting(self):
        """Cancel event is set → immediately return False without waiting for timeout."""
        mgr = LocalModelManager()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.side_effect = queue.Empty
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._cancel_event.set()

        with patch.object(mgr, "_shutdown_worker"):
            result = await mgr._await_worker_ready(timeout=10)
            assert result is False
            mgr._shutdown_worker.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_worker_crash_with_residual_result(self):
        """Worker crashes but left an error message in the queue → should read and return it."""
        mgr = LocalModelManager()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        # First get_nowait raises Empty (in polling loop), second returns error (after crash detected)
        mgr._result_queue.get_nowait.side_effect = [
            queue.Empty,
            ("error", "import failed", 0),
        ]
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = False

        with patch.object(mgr, "_shutdown_worker"):
            result = await mgr._await_worker_ready()
            assert result is False


class TestShutdownWorkerLockedExceptionPaths:
    """Cover exception handling branches in _shutdown_worker_locked."""

    def test_close_request_queue_raises(self):
        mgr = LocalModelManager()
        # spec omitted: needs close/join_thread (multiprocessing.Queue) and get/put (queue.Queue)
        mock_req_queue = MagicMock()
        mock_req_queue.close.side_effect = OSError("broken pipe")
        mock_req_queue.join_thread.side_effect = OSError("broken pipe")
        # spec omitted: same reason as mock_req_queue above
        mock_res_queue = MagicMock()
        mock_proc = MagicMock(spec=_RealProcess)
        mock_proc.is_alive.return_value = False
        mgr._request_queue = mock_req_queue
        mgr._result_queue = mock_res_queue
        mgr._worker_proc = mock_proc
        mgr._worker_ready = True

        mgr._shutdown_worker()

        assert mgr._worker_proc is None
        assert mgr._worker_ready is False

    def test_close_result_queue_raises(self):
        mgr = LocalModelManager()
        # spec omitted: needs close/join_thread (multiprocessing.Queue) and get/put (queue.Queue)
        mock_req_queue = MagicMock()
        # spec omitted: same reason as mock_req_queue above
        mock_res_queue = MagicMock()
        mock_res_queue.close.side_effect = OSError("broken pipe")
        mock_res_queue.join_thread.side_effect = OSError("broken pipe")
        mock_proc = MagicMock(spec=_RealProcess)
        mock_proc.is_alive.return_value = False
        mgr._request_queue = mock_req_queue
        mgr._result_queue = mock_res_queue
        mgr._worker_proc = mock_proc
        mgr._worker_ready = True

        mgr._shutdown_worker()

        assert mgr._worker_proc is None
        assert mgr._worker_ready is False

    def test_sentinel_put_raises(self):
        mgr = LocalModelManager()
        mock_req_queue = MagicMock(spec=queue.Queue)
        mock_req_queue.put.side_effect = Exception("queue closed")
        mock_res_queue = MagicMock(spec=queue.Queue)
        mock_proc = MagicMock(spec=_RealProcess)
        mock_proc.is_alive.side_effect = [True, False]
        mock_proc.join.return_value = None
        mgr._request_queue = mock_req_queue
        mgr._result_queue = mock_res_queue
        mgr._worker_proc = mock_proc
        mgr._worker_ready = True

        mgr._shutdown_worker()

        assert mgr._worker_proc is None


class TestAwaitWorkerReadyEdgeCases:
    """Cover final drain and result_queue None branches."""

    @pytest.mark.asyncio
    async def test_result_queue_becomes_none_mid_poll(self):
        """result_queue is not None initially but becomes None before get_nowait."""
        mgr = LocalModelManager()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.side_effect = queue.Empty
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        # Simulate result_queue becoming None after first poll
        call_count = 0

        def get_nowait_with_none():
            nonlocal call_count
            call_count += 1
            if call_count > 1:
                mgr._result_queue = None
                raise queue.Empty
            raise queue.Empty

        mgr._result_queue.get_nowait = get_nowait_with_none

        with patch.object(mgr, "_shutdown_worker"):
            result = await mgr._await_worker_ready(timeout=0.5)
            assert result is False

    @pytest.mark.asyncio
    async def test_final_drain_succeeds(self):
        """Polling loop finds nothing, but final drain gets a result."""
        mgr = LocalModelManager()
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        # First get_nowait in loop raises Empty, second in final drain returns ready
        call_count = 0

        def get_nowait_sequence():
            nonlocal call_count
            call_count += 1
            if call_count <= 1:
                raise queue.Empty
            return ("ready", "/path/to/model.gguf", 0)

        mgr._result_queue.get_nowait = get_nowait_sequence

        result = await mgr._await_worker_ready()
        assert result is True
        assert mgr._worker_ready is True


class TestRunInferenceWorkerNotReady:
    """Cover run_inference when _worker_ready is False."""

    @pytest.mark.asyncio
    async def test_worker_not_ready_calls_await(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            mgr._worker_ready = False

            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }

                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_res_queue = MagicMock(spec=queue.Queue)
                mock_res_queue.get_nowait.return_value = ("ok", 0, 0, "result")
                mgr._request_queue = mock_req_queue
                mgr._result_queue = mock_res_queue
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                result = await mgr.run_inference("test prompt")
                assert result == "result"
                mgr._await_worker_ready.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_worker_not_ready_await_fails(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            mgr._worker_ready = False

            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=False),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }

                with pytest.raises(RuntimeError, match="failed to become ready"):
                    await mgr.run_inference("test prompt")


class TestLoadModelOSError:
    """Cover load_model when os.stat raises OSError."""

    @pytest.mark.asyncio
    async def test_os_stat_fails(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                patch("os.stat", side_effect=OSError("permission denied")),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="abc123")
                result = await mgr.load_model("/path/to/model.gguf", config={"n_threads": 2})
                assert result is True
                assert mgr._model_stat == (0, 0)


class TestResetSingleton:
    """Cover _reset_singleton with an active instance."""

    def test_reset_calls_shutdown_worker(self):
        mock_instance = MagicMock(spec=LocalModelManager)
        LocalModelManager._instance = mock_instance
        LocalModelManager._reset_singleton()
        mock_instance._shutdown_worker.assert_called_once_with()
        assert LocalModelManager._instance is None


class TestGetInstance:
    """Cover get_instance creation path."""

    @pytest.mark.asyncio
    async def test_creates_new_instance(self):
        LocalModelManager._instance = None
        LocalModelManager._initialized = False
        instance = await LocalModelManager.get_instance()
        assert instance is not None
        assert LocalModelManager._instance is instance


class TestInitAlreadyInitialized:
    """Cover __init__ when _initialized is True."""

    def test_init_skips_when_initialized(self):
        LocalModelManager._initialized = True
        mgr = LocalModelManager()
        # Should not reset any attributes
        assert mgr._last_config == {}
        LocalModelManager._initialized = False


class TestPersistentWorkerImportFailure:
    """_persistent_worker 在 llama-cpp-python 导入失败时的容错分支。"""

    def test_llama_cpp_import_failure(self):
        mock_req_queue = MagicMock(spec=queue.Queue)
        mock_res_queue = MagicMock(spec=queue.Queue)

        with patch("importlib.import_module", side_effect=ImportError("no module")):
            _persistent_worker("/path/to/model.gguf", {}, 0, mock_req_queue, mock_res_queue)

        mock_res_queue.put.assert_called_once()  # noqa: weak-assertion result 含非确定性 traceback；参数已由后续 call_args 断言验证
        call_args = mock_res_queue.put.call_args[0][0]
        assert call_args[0] == "error"
        assert "llama-cpp-python import failed" in call_args[1]
        mock_req_queue.get.assert_not_called()

    def test_llama_cpp_attribute_failure(self):
        mock_req_queue = MagicMock(spec=queue.Queue)
        mock_res_queue = MagicMock(spec=queue.Queue)

        with patch("importlib.import_module", side_effect=AttributeError("no attr")):
            _persistent_worker("/path/to/model.gguf", {}, 0, mock_req_queue, mock_res_queue)

        mock_res_queue.put.assert_called_once()  # noqa: weak-assertion result 含非确定性 traceback；参数已由后续 call_args 断言验证
        call_args = mock_res_queue.put.call_args[0][0]
        assert call_args[0] == "error"


class TestPersistentWorkerModelLoadFailure:
    """_persistent_worker 在模型加载失败时的容错分支。"""

    def test_model_load_failure(self):
        mock_req_queue = MagicMock(spec=queue.Queue)
        mock_res_queue = MagicMock(spec=queue.Queue)

        # spec omitted: external library (llama_cpp) with no available type stubs
        mock_llama_module = MagicMock()
        mock_llama_module.Llama.side_effect = Exception("model not found")

        with patch("importlib.import_module", return_value=mock_llama_module):
            _persistent_worker("/path/to/model.gguf", {}, 0, mock_req_queue, mock_res_queue)

        mock_res_queue.put.assert_called_once()  # noqa: weak-assertion result 含非确定性 traceback；参数已由后续 call_args 断言验证
        call_args = mock_res_queue.put.call_args[0][0]
        assert call_args[0] == "error"
        assert "Model load failed" in call_args[1]


class TestPersistentWorkerInvalidRequest:
    """_persistent_worker 在收到无效请求格式时的容错分支。"""

    def test_invalid_request_format_not_tuple(self):
        mock_req_queue = MagicMock(spec=queue.Queue)
        mock_res_queue = MagicMock(spec=queue.Queue)

        # spec omitted: external library (llama_cpp) with no available type stubs
        mock_llama_module = MagicMock()
        # spec omitted: external library (llama_cpp.Llama) with no available type stubs
        mock_llama = MagicMock()
        mock_llama_module.Llama.return_value = mock_llama

        mock_req_queue.get.side_effect = ["invalid_request", _SENTINEL]

        with patch("importlib.import_module", return_value=mock_llama_module):
            _persistent_worker("/path/to/model.gguf", {}, 0, mock_req_queue, mock_res_queue)

        error_calls = [c for c in mock_res_queue.put.call_args_list if c[0][0][0] == "error"]
        assert len(error_calls) >= 1
        assert "Invalid request format" in error_calls[0][0][0][3]

    def test_invalid_request_format_wrong_length(self):
        mock_req_queue = MagicMock(spec=queue.Queue)
        mock_res_queue = MagicMock(spec=queue.Queue)

        # spec omitted: external library (llama_cpp) with no available type stubs
        mock_llama_module = MagicMock()
        # spec omitted: external library (llama_cpp.Llama) with no available type stubs
        mock_llama = MagicMock()
        mock_llama_module.Llama.return_value = mock_llama

        mock_req_queue.get.side_effect = [("prompt", 100), _SENTINEL]

        with patch("importlib.import_module", return_value=mock_llama_module):
            _persistent_worker("/path/to/model.gguf", {}, 0, mock_req_queue, mock_res_queue)

        error_calls = [c for c in mock_res_queue.put.call_args_list if c[0][0][0] == "error"]
        assert len(error_calls) >= 1


class TestPersistentWorkerInferenceError:
    """_persistent_worker 在推理异常时的容错分支。"""

    def test_inference_error(self):
        mock_req_queue = MagicMock(spec=queue.Queue)
        mock_res_queue = MagicMock(spec=queue.Queue)

        # spec omitted: external library (llama_cpp) with no available type stubs
        mock_llama_module = MagicMock()
        # spec omitted: external library (llama_cpp.Llama) with no available type stubs
        mock_llama = MagicMock()
        mock_llama.create_chat_completion.side_effect = Exception("inference failed")
        mock_llama_module.Llama.return_value = mock_llama

        mock_req_queue.get.side_effect = [("prompt", 100, 0.7, "system", 0), _SENTINEL]

        with patch("importlib.import_module", return_value=mock_llama_module):
            _persistent_worker("/path/to/model.gguf", {}, 0, mock_req_queue, mock_res_queue)

        error_calls = [c for c in mock_res_queue.put.call_args_list if c[0][0][0] == "error"]
        assert len(error_calls) >= 1
        assert "inference failed" in error_calls[-1][0][0][3]


class TestPersistentWorkerQueueGetError:
    """_persistent_worker 在 queue.get 异常时继续循环的分支。"""

    def test_queue_get_error_continues(self):
        mock_req_queue = MagicMock(spec=queue.Queue)
        mock_res_queue = MagicMock(spec=queue.Queue)

        # spec omitted: external library (llama_cpp) with no available type stubs
        mock_llama_module = MagicMock()
        # spec omitted: external library (llama_cpp.Llama) with no available type stubs
        mock_llama = MagicMock()
        mock_llama_module.Llama.return_value = mock_llama

        mock_req_queue.get.side_effect = [Exception("queue error"), _SENTINEL]

        with patch("importlib.import_module", return_value=mock_llama_module):
            _persistent_worker("/path/to/model.gguf", {}, 0, mock_req_queue, mock_res_queue)

        ready_calls = [c for c in mock_res_queue.put.call_args_list if c[0][0][0] == "ready"]
        assert len(ready_calls) == 1


class TestPersistentWorkerSentinelShutdown:
    """_persistent_worker 收到 sentinel 时正常关闭的分支。"""

    def test_sentinel_shutdown(self):
        mock_req_queue = MagicMock(spec=queue.Queue)
        mock_res_queue = MagicMock(spec=queue.Queue)

        # spec omitted: external library (llama_cpp) with no available type stubs
        mock_llama_module = MagicMock()
        # spec omitted: external library (llama_cpp.Llama) with no available type stubs
        mock_llama = MagicMock()
        mock_llama_module.Llama.return_value = mock_llama

        mock_req_queue.get.side_effect = [_SENTINEL]

        with patch("importlib.import_module", return_value=mock_llama_module):
            _persistent_worker("/path/to/model.gguf", {}, 0, mock_req_queue, mock_res_queue)

        shutdown_calls = [c for c in mock_res_queue.put.call_args_list if c[0][0][0] == "shutdown"]
        assert len(shutdown_calls) == 1


class TestAwaitWorkerReadyOsAndTimeoutErrors:
    """_await_worker_ready 在 OSError 与 queue.Empty 异常时的分支。"""

    @pytest.mark.asyncio
    async def test_await_worker_ready_os_error(self):
        mgr = LocalModelManager()
        mgr._worker_ready = False
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait = MagicMock(side_effect=OSError("os error"))
        mgr._worker_proc = None

        with patch.object(mgr, "_shutdown_worker"):
            result = await mgr._await_worker_ready(timeout=0.1)
            assert result is False
            mgr._shutdown_worker.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_await_worker_ready_timeout_error(self):
        mgr = LocalModelManager()
        mgr._worker_ready = False
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait = MagicMock(side_effect=queue.Empty)
        mgr._worker_proc = None

        with patch.object(mgr, "_shutdown_worker"):
            result = await mgr._await_worker_ready(timeout=0.1)
            assert result is False
            mgr._shutdown_worker.assert_called_once_with()


class TestRunInferenceWorkerDiesDuringPolling:
    """run_inference 在 polling 中 worker 死亡但队列仍有结果的分支。"""

    @pytest.mark.asyncio
    async def test_worker_dies_after_first_poll(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"

            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }

                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_res_queue = MagicMock(spec=queue.Queue)

                poll_count = 0

                def mock_get_nowait():
                    nonlocal poll_count
                    poll_count += 1
                    if poll_count == 1:
                        raise queue.Empty()
                    return ("ok", 0, 0, "result")

                mock_res_queue.get_nowait.side_effect = mock_get_nowait

                mock_proc = MagicMock(spec=_RealProcess)
                mock_proc.is_alive.side_effect = [True, False]

                mgr._request_queue = mock_req_queue
                mgr._result_queue = mock_res_queue
                mgr._worker_ready = True
                mgr._worker_proc = mock_proc

                result = await mgr.run_inference("test prompt")
                assert result == "result"


class TestRunInferenceDeadlineReached:
    """run_inference 在 deadline 达到后仍从队列拿到结果的分支。"""

    @pytest.mark.asyncio
    async def test_deadline_reached_with_result_at_end(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"

            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 2.0,
                }

                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_res_queue = MagicMock(spec=queue.Queue)

                call_count = 0

                def mock_get_nowait():
                    nonlocal call_count
                    call_count += 1
                    if call_count <= 5:
                        raise queue.Empty()
                    return ("ok", 0, 0, "late result")

                mock_res_queue.get_nowait.side_effect = mock_get_nowait

                mock_proc = MagicMock(spec=_RealProcess)
                mock_proc.is_alive.return_value = True

                mgr._request_queue = mock_req_queue
                mgr._result_queue = mock_res_queue
                mgr._worker_ready = True
                mgr._worker_proc = mock_proc

                result = await mgr.run_inference("test prompt")
                assert result == "late result"


class TestF4S1ShutdownWorkerOffloaded:
    """F4-S-1: run_inference/ _await_worker_ready 中 _shutdown_worker 调用通过 ThreadPoolManager offload (R16)."""

    @pytest.mark.asyncio
    async def test_run_inference_cancel_event_offloads_shutdown(self):
        """F4-S-1: run_inference polling 中 _cancel_event.is_set() 分支应 offload _shutdown_worker."""

        from utils.thread_pool import TaskType

        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            mgr._cancel_event.set()  # 触发 cancel 分支

            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
                patch.object(mgr, "_shutdown_worker") as mock_sw,
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm_cls,
            ):
                mock_tpm = MagicMock()
                mock_tpm_cls.return_value = mock_tpm
                # 模拟 run_async 立即返回 (offload 到线程池)
                mock_tpm.run_async = AsyncMock(return_value=None)

                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }

                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_res_queue = MagicMock(spec=queue.Queue)
                mgr._request_queue = mock_req_queue
                mgr._result_queue = mock_res_queue
                mgr._worker_ready = True
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                with pytest.raises(RuntimeError, match="Inference cancelled by user"):
                    await mgr.run_inference("test prompt")

                # F4-S-1: 应通过 ThreadPoolManager.run_async(TaskType.IO, _shutdown_worker) offload
                mock_tpm.run_async.assert_called_once_with(TaskType.IO, mgr._shutdown_worker)
                mock_sw.assert_not_called()  # 不应直接同步调用

    @pytest.mark.asyncio
    async def test_run_inference_timeout_offloads_shutdown(self):
        """F4-S-1: run_inference TimeoutError 分支应 offload _shutdown_worker."""
        from services.local_model_manager import LocalInferenceTimeoutError
        from utils.thread_pool import TaskType

        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
                patch.object(mgr, "_shutdown_worker") as mock_sw,
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm_cls,
            ):
                mock_tpm = MagicMock()
                mock_tpm_cls.return_value = mock_tpm
                mock_tpm.run_async = AsyncMock(return_value=None)

                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 1,
                }

                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_res_queue = MagicMock(spec=queue.Queue)
                mock_res_queue.get_nowait.side_effect = queue.Empty
                mgr._request_queue = mock_req_queue
                mgr._result_queue = mock_res_queue
                mgr._worker_ready = True
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                with pytest.raises(LocalInferenceTimeoutError, match="timed out"):
                    await mgr.run_inference("test prompt")

                # F4-S-1 + D06-11: TimeoutError 分支 offload，且以 force=True 直接关闭 worker
                call_args = mock_tpm.run_async.await_args
                assert call_args is not None
                assert call_args.args[0] is TaskType.IO
                offload = call_args.args[1]
                assert callable(offload)
                offload()
                mock_sw.assert_called_once_with(force=True)

    @pytest.mark.asyncio
    async def test_await_worker_ready_cancel_offloads_shutdown(self):
        """F4-S-1: _await_worker_ready cancel_event 分支应 offload _shutdown_worker."""
        from utils.thread_pool import TaskType

        mgr = LocalModelManager()
        mgr._cancel_event.set()  # 触发 cancel 分支
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.side_effect = queue.Empty
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = False

        with (
            patch.object(mgr, "_shutdown_worker") as mock_sw,
            patch("services.local_model_manager.ThreadPoolManager") as mock_tpm_cls,
        ):
            mock_tpm = MagicMock()
            mock_tpm_cls.return_value = mock_tpm
            mock_tpm.run_async = AsyncMock(return_value=None)

            result = await mgr._await_worker_ready(timeout=1.0)

            assert result is False
            mock_tpm.run_async.assert_called_once_with(TaskType.IO, mgr._shutdown_worker)
            mock_sw.assert_not_called()

    @pytest.mark.asyncio
    async def test_shutdown_worker_offload_does_not_block_event_loop(self):
        """F4-S-1 行为级: _shutdown_worker 阻塞 2s 时事件循环不阻塞 (R16 回归保护).

        若有人将 ``await ThreadPoolManager().run_async(...)`` 改回同步 ``self._shutdown_worker()``，
        本测试会失败：事件循环被阻塞 2s，concurrent_done 不会被 set。
        """
        import asyncio
        import threading
        import time

        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            mgr._cancel_event.set()  # 触发 cancel 分支

            shutdown_started = threading.Event()

            def slow_shutdown():
                shutdown_started.set()
                time.sleep(2)  # 模拟 _shutdown_worker 同步阻塞

            concurrent_done = asyncio.Event()

            async def _concurrent():
                # 等 shutdown 开始（确保在 _shutdown_worker 期间检测）
                while not shutdown_started.is_set():
                    await asyncio.sleep(0.01)
                # 若事件循环未被阻塞，0.1s 后完成
                await asyncio.sleep(0.1)
                concurrent_done.set()

            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
                patch.object(mgr, "_shutdown_worker", side_effect=slow_shutdown),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }
                mgr._request_queue = MagicMock(spec=queue.Queue)
                mgr._result_queue = MagicMock(spec=queue.Queue)
                mgr._worker_ready = True
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                asyncio.create_task(_concurrent())

                with pytest.raises(RuntimeError, match="Inference cancelled by user"):
                    await mgr.run_inference("test prompt")

                assert concurrent_done.is_set(), (
                    "事件循环被阻塞: _shutdown_worker 未正确 offload，asyncio.sleep 未按时完成"
                )


class TestModelIntegritySha256:
    """SEC-H1: SHA-256 model file integrity verification tests."""

    @pytest.mark.asyncio
    async def test_first_load_records_sha256(self):
        """First load (no stored hash) calculates and records SHA-256 to config."""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_typed.return_value = ""

                async def _dispatch(_task_type, func, *args, **kwargs):
                    # 仅让 save_config 真正执行（其余 offload 调用返回固定 SHA-256），
                    # 以验证持久化经线程池提交且参数完整。
                    if func is mock_ch.save_config:
                        return func(*args, **kwargs)
                    return "abc123"

                mock_tpm.return_value.run_async = AsyncMock(side_effect=_dispatch)
                result = await mgr.load_model("/path/to/model.gguf", config={"n_threads": 2})
                assert result is True
                assert mgr._model_sha256 == "abc123"
                mock_ch.save_config.assert_called_once_with(
                    {
                        "local_model_sha256": "abc123",
                        "local_model_sha256_path": "/path/to/model.gguf",
                    }
                )

    @pytest.mark.asyncio
    async def test_subsequent_load_verifies_sha256_success(self):
        """Subsequent load with matching SHA-256 loads successfully."""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                stored_values = {
                    "local_model_sha256_path": "/path/to/model.gguf",
                    "local_model_sha256": "abc123",
                }
                mock_ch.get_typed.side_effect = lambda key, *args, **kwargs: stored_values.get(key, "")
                mock_tpm.return_value.run_async = AsyncMock(return_value="abc123")
                result = await mgr.load_model("/path/to/model.gguf", config={"n_threads": 2})
                assert result is True
                assert mgr._model_sha256 == "abc123"

    @pytest.mark.asyncio
    async def test_tampered_file_refuses_load(self):
        """Tampered file (SHA-256 mismatch) refuses to load and returns False."""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)) as mock_ensure,
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                stored_values = {
                    "local_model_sha256_path": "/path/to/model.gguf",
                    "local_model_sha256": "original_hash",
                }
                mock_ch.get_typed.side_effect = lambda key, *args, **kwargs: stored_values.get(key, "")
                mock_tpm.return_value.run_async = AsyncMock(return_value="tampered_hash")
                result = await mgr.load_model("/path/to/model.gguf", config={"n_threads": 2})
                assert result is False
                assert mgr._model_path == ""
                mock_ensure.assert_not_called()

    def test_calculate_file_md5_alias_returns_sha256(self, tmp_path):
        """Backward-compatible calculate_file_md5 alias delegates to calculate_file_sha256."""
        p = tmp_path / "model.gguf"
        p.write_bytes(b"hello world")
        md5_result = LocalModelManager.calculate_file_md5(str(p))
        sha256_result = LocalModelManager.calculate_file_sha256(str(p))
        assert md5_result == sha256_result
        assert md5_result != ""

    def test_get_loaded_model_md5_alias_delegates_to_sha256(self):
        """Backward-compatible get_loaded_model_md5 alias delegates to get_loaded_model_sha256."""
        mgr = LocalModelManager.__new__(LocalModelManager)
        mgr._model_sha256 = "abc123"
        assert mgr.get_loaded_model_md5() == "abc123"
        assert mgr.get_loaded_model_sha256() == "abc123"


class TestLocalModelVerificationMode:
    """验证模式状态机测试。"""

    @pytest.mark.asyncio
    async def test_verification_mode_flow(self):
        """验证成功并提交：_verification_mode 重置，模型保留。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="abc123")
                result = await mgr.load_model(
                    "/path/to/model.gguf",
                    config={"n_threads": 2},
                    is_verification=True,
                )
                assert result is True
                assert mgr._verification_mode is True
                mgr.commit_verification()
                assert mgr._verification_mode is False
                assert mgr._model_path == "/path/to/model.gguf"

    @pytest.mark.asyncio
    async def test_inference_raises_in_verification_mode(self):
        """验证期间推理抛出 RuntimeError。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._verification_mode = True
            mgr._verification_start_time = time.monotonic()
            with patch("services.local_model_manager.ConfigHandler") as mock_ch:
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/fake/model.gguf",
                    "local_model_timeout": 30,
                }
                with pytest.raises(RuntimeError, match="verification in progress"):
                    await mgr.run_inference("test prompt")

    @pytest.mark.asyncio
    async def test_verification_failure_resets_mode(self):
        """加载异常时 _verification_mode 恢复为 False（finally 块清理）。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=False)),
            ):
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="abc123")
                result = await mgr.load_model(
                    "/path/to/model.gguf",
                    config={"n_threads": 2},
                    is_verification=True,
                )
                assert result is False
                assert mgr._verification_mode is False

    @pytest.mark.asyncio
    async def test_verification_resets_on_llama_cpp_missing(self):
        """_HAS_LLAMA_CPP=False 时验证，_verification_mode 保持 False（早期返回，未设置）。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", False):
            mgr = LocalModelManager()
            result = await mgr.load_model(
                "/path/to/model.gguf",
                config={"n_threads": 2},
                is_verification=True,
            )
            assert result is False
            assert mgr._verification_mode is False

    @pytest.mark.asyncio
    async def test_verification_resets_on_file_not_found(self):
        """文件不存在时验证，_verification_mode 保持 False（早期返回，未设置）。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with patch("os.path.exists", return_value=False):
                result = await mgr.load_model(
                    "/path/to/model.gguf",
                    config={"n_threads": 2},
                    is_verification=True,
                )
                assert result is False
                assert mgr._verification_mode is False

    @pytest.mark.asyncio
    async def test_verification_timeout_auto_cancels(self):
        """模拟超时后 run_inference 自动调用 cancel_verification，状态被清理。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._verification_mode = True
            mgr._verification_start_time = time.monotonic() - 301
            with (
                patch.object(mgr, "unload_model") as mock_unload,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=False)),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/fake/model.gguf",
                    "local_model_timeout": 30,
                }
                with pytest.raises(RuntimeError, match="failed to start"):
                    await mgr.run_inference("test prompt")
                assert mgr._verification_mode is False
                mock_unload.assert_called_once_with()

    def test_commit_verification_clears_flag(self):
        """commit_verification 后 _verification_mode=False，模型仍保留。"""
        mgr = LocalModelManager()
        mgr._verification_mode = True
        mgr._model_path = "/fake"
        mgr.commit_verification()
        assert mgr._verification_mode is False
        assert mgr._model_path == "/fake"

    def test_cancel_verification_unloads_model(self):
        """cancel_verification 后 _verification_mode=False 且 unload_model 被调用。"""
        mgr = LocalModelManager()
        mgr._verification_mode = True
        mgr._model_path = "/fake"
        with patch.object(mgr, "unload_model") as mock_unload:
            mgr.cancel_verification()
            assert mgr._verification_mode is False
            mock_unload.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_verify_same_model_already_loaded(self):
        """已加载模型 A 时验证模型 A，load_model 提前返回，验证模式正确设置。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("os.path.exists", return_value=True),
                patch("services.local_model_manager._validate_model_file", return_value=True),
                # spec omitted: os.stat_result constructor is incompatible with MagicMock keyword args
                patch("os.stat", return_value=MagicMock(st_mtime=100, st_size=999)),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_typed.return_value = ""
                mock_tpm.return_value.run_async = AsyncMock(return_value="abc123")
                # 第一次正常加载模型 A
                result1 = await mgr.load_model(
                    "/path/to/model.gguf",
                    config={"n_threads": 2},
                )
                assert result1 is True
                assert mgr._model_path == "/path/to/model.gguf"
                # 第二次以验证模式加载同一模型，应提前返回 True
                result2 = await mgr.load_model(
                    "/path/to/model.gguf",
                    config={"n_threads": 2},
                    is_verification=True,
                )
                assert result2 is True
                assert mgr._verification_mode is True
                mgr.commit_verification()
                assert mgr._verification_mode is False

    def test_commit_if_active_noop_when_no_instance(self):
        """commit_verification_if_active() 在 _instance=None 时不报错。"""
        LocalModelManager._instance = None
        LocalModelManager.commit_verification_if_active()

    def test_cancel_if_active_noop_when_no_instance(self):
        """cancel_verification_if_active() 在 _instance=None 时不报错。"""
        LocalModelManager._instance = None
        LocalModelManager.cancel_verification_if_active()


class TestPayloadSanitization:
    """R9: payload 含 traceback 路径时经 DataSanitizer.sanitize_error 脱敏后才记录。"""

    @pytest.mark.asyncio
    async def test_persistent_worker_failure_payload_sanitized_in_log(self, caplog):
        """L492: _await_worker_ready 的 error payload 含路径时，caplog 中原始路径不出现。"""
        mgr = LocalModelManager()
        mgr._worker_ready = False
        mgr._result_queue = MagicMock(spec=queue.Queue)
        # 含空格的 Windows 路径（项目真实工作目录风格）
        sensitive_path = r"D:\workspace\Quantitative Trading\models\test.gguf"
        payload = f'Model load failed: Traceback:\n  File "{sensitive_path}", line 1'
        mgr._result_queue.get_nowait.return_value = ("error", payload, 0)
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        with patch.object(mgr, "_shutdown_worker"):
            with caplog.at_level("ERROR", logger="services.local_model_manager"):
                result = await mgr._await_worker_ready()
            assert result is False

        # 反向断言：原始路径字符串不出现在 caplog 记录中
        for record in caplog.records:
            assert sensitive_path not in record.getMessage()

    @pytest.mark.asyncio
    async def test_inference_error_payload_sanitized_in_log(self, caplog):
        """L854: run_inference 的 error payload 含路径时，caplog 中原始路径不出现。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            mgr._model_path = "/path/to/model.gguf"
            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }

                sensitive_path = r"D:\workspace\Quantitative Trading\models\test.gguf"
                payload = f'Inference failed: Traceback:\n  File "{sensitive_path}", line 42'
                mock_req_queue = MagicMock(spec=queue.Queue)
                mock_res_queue = MagicMock(spec=queue.Queue)
                mock_res_queue.get_nowait.return_value = ("error", 0, 0, payload)
                mgr._request_queue = mock_req_queue
                mgr._result_queue = mock_res_queue
                mgr._worker_ready = True
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                with caplog.at_level("ERROR", logger="services.local_model_manager"):
                    with pytest.raises(RuntimeError, match="Inference execution failed") as exc_info:
                        await mgr.run_inference("test prompt")

                # 反向断言：原始路径字符串不出现在 caplog 记录中
                for record in caplog.records:
                    assert sensitive_path not in record.getMessage()

                # R9 守卫：异常消息体同样必须脱敏。
                # 上游 ai_service.py 在 _log(..., exc_info=True) 时会输出完整 traceback
                # （含 RuntimeError 消息体），未脱敏 payload 会经此路径泄露。
                assert sensitive_path not in str(exc_info.value)


def test_local_model_manager_probe_does_not_load_llama_cpp():
    """PRF-04: 模块级 llama_cpp 探测改用 find_spec，不应触发模块加载。

    在独立子进程中 import services.local_model_manager，断言：
    1. 模块导入后 ``llama_cpp`` 不在 ``sys.modules``（探测仅解析元数据，不加载模块）；
    2. 模块级 ``_HAS_LLAMA_CPP`` 与 ``find_spec("llama_cpp") is not None`` 语义一致。

    通过独立子进程执行，避免当前测试进程已加载 llama_cpp 造成干扰。
    """
    import os
    import subprocess
    import sys

    subprocess_code = (
        "import sys\n"
        "import services.local_model_manager as m\n"
        "import importlib.util\n"
        "assert 'llama_cpp' not in sys.modules, 'local_model_manager import 不应加载 llama_cpp'\n"
        "expected = importlib.util.find_spec('llama_cpp') is not None\n"
        "assert m._HAS_LLAMA_CPP is expected, '探测结果与 find_spec 语义应一致'\n"
        "print('OK: llama_cpp not loaded')\n"
    )
    # test_local_model_manager.py 位于 tests/unit/，上溯 2 级即仓库根，用作子进程 cwd
    # 以保证子进程从仓库根解析 services.local_model_manager。
    _repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-c", subprocess_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(_repo_root),
    )
    assert result.returncode == 0, f"子进程失败: {result.stderr or result.stdout}"
    assert "OK: llama_cpp not loaded" in result.stdout


class TestLlamaCppProbe:
    """PRF-04: _probe_llama_cpp 的边界与容错场景测试。"""

    def test_probe_when_sys_modules_has_mock_without_spec(self, monkeypatch):
        """当 sys.modules['llama_cpp'] 为无 __spec__ 的 Mock 对象时，探测应判定为可用且不崩溃。"""
        import sys

        mock_mod = MagicMock()
        # 确保模拟的模块不含 __spec__ 属性，触发原生 find_spec 的 ValueError 风险路径
        del mock_mod.__spec__
        monkeypatch.setitem(sys.modules, "llama_cpp", mock_mod)
        assert _probe_llama_cpp() is True

    def test_probe_when_sys_modules_explicitly_none(self, monkeypatch):
        """当 sys.modules['llama_cpp'] 显式置为 None（模拟不可导入占位符）时，探测应返回 False。"""
        import sys

        monkeypatch.setitem(sys.modules, "llama_cpp", None)
        assert _probe_llama_cpp() is False

    def test_probe_when_find_spec_returns_none(self, monkeypatch):
        """当 find_spec 返回 None（未安装）时，探测应返回 False。"""
        import sys

        monkeypatch.delitem(sys.modules, "llama_cpp", raising=False)
        with patch("importlib.util.find_spec", return_value=None):
            assert _probe_llama_cpp() is False

    @pytest.mark.parametrize(
        "exc",
        [
            ImportError("no module"),
            AttributeError("no util"),
            ValueError("spec not set"),
        ],
    )
    def test_probe_when_find_spec_raises_exceptions(self, monkeypatch, exc):
        """当 find_spec 抛出常见导入相关异常时，探测应安全捕获并返回 False。"""
        import sys

        monkeypatch.delitem(sys.modules, "llama_cpp", raising=False)
        with patch("importlib.util.find_spec", side_effect=exc):
            assert _probe_llama_cpp() is False


# --------------------------------------------------------------------------- #
# S2 统一单连接入口：§7.3 判定用例（「A 提交后取消，B 立即提交，A 迟到返回」）
# --------------------------------------------------------------------------- #
def _conn(**overrides) -> ResolvedConnection:
    defaults = dict(
        connection_id="conn-1",
        connection_revision=1,
        adapter_kind="gguf_chat",
        provider="local",
        model="C:/models/chat.gguf",
        api_base=None,
        adapter_options={},
        context_window=None,
        concurrency_limit=1,
        credential_ref=None,
        credential_version=None,
    )
    defaults.update(overrides)
    return ResolvedConnection(**defaults)


def _ctx(invocation_id: str = "inv-1") -> AttemptContext:
    return AttemptContext(
        owner_session_id="test-session", owner_epoch=1, invocation_id=invocation_id, attempt_id="att-1"
    )


def _req(prompt: str, deadline: float) -> InferenceRequest:
    return InferenceRequest(
        scenario_id="scenario-test",
        task_id="task-test",
        invocation_id="inv-1",
        payload={"prompt": prompt},
        deadline=deadline,
    )


class TestInvokeForConnection:
    """统一单连接推理判定用例（Plans.md S2 DoD：四场景回归）。"""

    @pytest.mark.asyncio
    async def test_cancel_then_immediate_submit_late_response_discarded(self):
        """场景①同模型不同输入：A 取消后 B 立即提交，A 迟到响应（rid=0）被
        rid 配对丢弃——B 收到自己的输出；req_id 终态后 _inflight 同步移除。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            with patch("services.local_model_manager._validate_model_file", return_value=True):
                mgr = LocalModelManager()
                mgr._worker_ready = True  # 跳过 ready 等待，聚焦请求-响应配对
                mgr._shutdown_worker = MagicMock()  # 清理任务 no-op，防 mock 队列被清空
                mgr._ensure_worker = AsyncMock(return_value=True)
                mgr._request_queue = MagicMock(spec=queue.Queue)
                mgr._result_queue = MagicMock(spec=queue.Queue)
                mgr._result_queue.get_nowait.side_effect = queue.Empty
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                loop = asyncio.get_running_loop()
                deadline = loop.time() + 30.0
                conn = _conn()
                ctx = _ctx()

                dispatched_a = asyncio.Event()

                def _put(payload, timeout=None):
                    dispatched_a.set()

                mgr._request_queue.put.side_effect = _put
                task_a = asyncio.create_task(mgr.invoke_for_connection(_req("A-prompt", deadline), conn, deadline, ctx))
                await asyncio.wait_for(dispatched_a.wait(), timeout=2.0)
                task_a.cancel()
                with pytest.raises(asyncio.CancelledError) as exc_info:
                    await task_a
                assert type(exc_info.value) is asyncio.CancelledError
                assert mgr._worker_state == "quarantined"
                # 取消即终态：A 的出站注册已移除（迟到响应由 rid 单调性丢弃）
                assert mgr._inflight == {}

                # B 立即提交：A 的迟到响应（rid=0）在前，B 的（rid=1）在后
                mgr._result_queue.get_nowait.side_effect = [
                    ("ok", 0, 0, "A-output"),
                    ("ok", 1, 0, "B-output"),
                ]
                mgr._request_queue.put.side_effect = None

                response = await asyncio.wait_for(
                    mgr.invoke_for_connection(_req("B-prompt", deadline), conn, deadline, ctx),
                    timeout=5.0,
                )

                assert isinstance(response, AdapterResponse)
                assert response.content == "B-output"
                assert response.actual_model == _model_tag_of(conn.model)
                assert response.usage is None
                assert response.metadata == {}
                # 出站顺序：A=rid 0，B=rid 1（计数器跨取消单调）
                assert [c.args[0] for c in mgr._request_queue.put.call_args_list] == [
                    ("A-prompt", 256, 0.7, _DEFAULT_INVOKE_SYSTEM_PROMPT, 0),
                    ("B-prompt", 256, 0.7, _DEFAULT_INVOKE_SYSTEM_PROMPT, 1),
                ]
                assert mgr._inflight == {}
                assert mgr._worker_state == "idle"
                mgr._cancel_cleanup_task()

    @pytest.mark.asyncio
    async def test_startup_cancel_quarantines_and_propagates(self):
        """场景③启动取消：ready 等待阶段取消 → CancelledError 传播（R2），
        worker 隔离并 spawn 清理任务（隔离覆盖启动/ready 阶段）。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            with patch("services.local_model_manager._validate_model_file", return_value=True):
                mgr = LocalModelManager()
                mgr._worker_ready = False
                mgr._ensure_worker = AsyncMock(return_value=True)
                mgr._await_worker_ready = AsyncMock(side_effect=asyncio.CancelledError())

                loop = asyncio.get_running_loop()
                deadline = loop.time() + 30.0
                with pytest.raises(asyncio.CancelledError) as exc_info:
                    await mgr.invoke_for_connection(_req("x", deadline), _conn(), deadline, _ctx())

                assert type(exc_info.value) is asyncio.CancelledError
                assert mgr._worker_state == "quarantined"
                assert mgr._cleanup_task is not None
                assert mgr._cleanup_target_generation == 0
                mgr._cancel_cleanup_task()

    @pytest.mark.asyncio
    async def test_cleanup_failure_keeps_quarantined_then_self_heals(self):
        """场景④清理失败：清理任务失败（shutdown 抛 OSError）→ 保持
        quarantined；下次调用快路径失效，走完整 shutdown+respawn 自愈
        （generation 递增，B 以新 generation 拿到自己的响应）。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            with patch("services.local_model_manager._validate_model_file", return_value=True):
                mgr = LocalModelManager()
                conn = _conn()
                mgr._model_path = conn.model
                mgr._worker_ready = True
                mgr._shutdown_worker = MagicMock(side_effect=OSError("terminate failed"))
                mgr._await_worker_ready = AsyncMock(return_value=True)
                mgr._request_queue = MagicMock(spec=queue.Queue)
                mgr._result_queue = MagicMock(spec=queue.Queue)
                mgr._result_queue.get_nowait.side_effect = queue.Empty
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                loop = asyncio.get_running_loop()
                deadline = loop.time() + 30.0
                ctx = _ctx()

                # A：推理轮询阶段取消 → 隔离 + spawn 清理（清理将失败）
                with patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)):
                    dispatched_a = asyncio.Event()
                    mgr._request_queue.put.side_effect = lambda payload, timeout=None: dispatched_a.set()
                    task_a = asyncio.create_task(
                        mgr.invoke_for_connection(_req("A-prompt", deadline), conn, deadline, ctx)
                    )
                    await asyncio.wait_for(dispatched_a.wait(), timeout=2.0)
                    task_a.cancel()
                    with pytest.raises(asyncio.CancelledError) as exc_info:
                        await task_a
                    assert type(exc_info.value) is asyncio.CancelledError
                assert mgr._worker_state == "quarantined"

                # 让清理任务执行并失败
                await asyncio.sleep(0.1)
                assert mgr._cleanup_task.done()
                assert mgr._worker_state == "quarantined"  # 清理失败保持隔离
                mgr._shutdown_worker.assert_called_once_with(force=True, generation=0)

                # B：下次调用——quarantined 使快路径失效，走完整 respawn 自愈
                mgr._request_queue.put.side_effect = None
                new_req_q = MagicMock(spec=queue.Queue)
                new_res_q = MagicMock(spec=queue.Queue)
                new_res_q.get_nowait.side_effect = [("ok", 1, 1, "B-output")]
                with (
                    patch("services.local_model_manager.multiprocessing.Process") as mock_proc_cls,
                    patch("services.local_model_manager.multiprocessing.Queue") as mock_queue_cls,
                ):
                    mock_queue_cls.side_effect = [new_req_q, new_res_q]
                    mock_proc = MagicMock(spec=_RealProcess)
                    mock_proc.is_alive.return_value = True
                    mock_proc_cls.return_value = mock_proc

                    response = await asyncio.wait_for(
                        mgr.invoke_for_connection(_req("B-prompt", deadline), conn, deadline, ctx),
                        timeout=5.0,
                    )

                assert response.content == "B-output"
                assert mgr._worker_generation == 1  # respawn 后 generation 递增
                assert mgr._worker_state == "idle"
                assert mgr._inflight == {}
                mgr._cancel_cleanup_task()

    @pytest.mark.asyncio
    async def test_legacy_cancel_event_does_not_kill_unified_chain(self):
        """D1 回归：legacy unload_model 后 _cancel_event 永久 set（仅 legacy
        加载链 clear），统一链 invoke_for_connection 的 ready 等待不得被历史
        unload 误杀（check_cancel_event=False）——正常 ready 并返回响应。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            with patch("services.local_model_manager._validate_model_file", return_value=True):
                mgr = LocalModelManager()
                mgr._cancel_event.set()  # 模拟用户曾 unload_model（永久取消态）
                mgr._worker_ready = False
                mgr._ensure_worker = AsyncMock(return_value=True)  # spawn 成功
                mgr._await_worker_ready = AsyncMock(return_value=True)  # ready 成功
                mgr._request_queue = MagicMock(spec=queue.Queue)
                mgr._result_queue = MagicMock(spec=queue.Queue)
                mgr._result_queue.get_nowait.side_effect = [
                    ("ok", 0, 0, "output-after-unload"),
                ]
                mgr._worker_proc = MagicMock(spec=_RealProcess)
                mgr._worker_proc.is_alive.return_value = True

                loop = asyncio.get_running_loop()
                deadline = loop.time() + 30.0
                conn = _conn()

                response = await asyncio.wait_for(
                    mgr.invoke_for_connection(_req("prompt", deadline), conn, deadline, _ctx()),
                    timeout=5.0,
                )
                assert response.content == "output-after-unload"
                # ready 等待以统一链语义调用（不消费 legacy 全局取消态）
                mgr._await_worker_ready.assert_awaited_once()
                assert mgr._await_worker_ready.await_args.kwargs["check_cancel_event"] is False
                assert mgr._inflight == {}
                assert mgr._worker_state == "idle"


_CORE_CFG = {"n_threads": 4, "n_batch": 1024, "n_ctx": 4096, "n_gpu_layers": 0, "flash_attn": True}


class TestQuarantineLockSeparation:
    """LMM-02 回归：隔离意图短锁与 worker 生命周期锁分离。

    背景：``_quarantine_worker`` 曾在事件循环线程获取 ``_worker_lock``，而 IO
    线程可能正持该锁执行数秒级 shutdown/join（``_ensure_worker`` 整体卸载到
    线程池），取消处理器等锁会把事件循环与取消传播一起拖住。以下用例用闩锁把
    IO 线程暂停在 ``_ensure_worker_impl`` 锁内，复现并守护该窗口。
    """

    @pytest.mark.asyncio
    async def test_cancel_while_impl_holds_lifecycle_lock_does_not_block_loop(self):
        """IO 线程持生命周期锁被闩锁暂停时，取消统一入口不得阻塞 loop 心跳；
        放行后旧代清理完成且可重建，迟到清理不误杀新代。"""
        with (
            patch("services.local_model_manager._HAS_LLAMA_CPP", True),
            patch("services.local_model_manager._validate_model_file", return_value=True),
        ):
            mgr = LocalModelManager()
            mgr._worker_ready = False
            entered = threading.Event()
            release = threading.Event()

            def _latched_shutdown() -> None:
                entered.set()
                release.wait(timeout=5.0)

            # 看门狗：实现若回退为「取消处理器等生命周期锁」，3s 后放行以免测试挂死
            watchdog = threading.Timer(3.0, release.set)
            watchdog.daemon = True
            watchdog.start()

            ticks = 0

            async def _heartbeat() -> None:
                nonlocal ticks
                while True:
                    ticks += 1
                    await asyncio.sleep(0.01)

            with (
                patch.object(mgr, "_shutdown_worker_locked", side_effect=_latched_shutdown),
                patch.object(mgr, "_shutdown_worker") as mock_shutdown,
                patch("services.local_model_manager.multiprocessing.Process") as proc_cls,
                patch("services.local_model_manager.multiprocessing.Queue") as queue_cls,
            ):
                proc_cls.return_value = MagicMock(spec=_RealProcess)
                queue_cls.side_effect = lambda: MagicMock(spec=queue.Queue)
                heartbeat = asyncio.create_task(_heartbeat())
                loop = asyncio.get_running_loop()
                deadline = loop.time() + 30.0
                task = asyncio.create_task(mgr.invoke_for_connection(_req("x", deadline), _conn(), deadline, _ctx()))
                while not entered.is_set():
                    await asyncio.sleep(0.01)

                ticks_before = ticks
                started = time.monotonic()
                task.cancel()
                with pytest.raises(asyncio.CancelledError) as exc_info:
                    await task
                elapsed = time.monotonic() - started
                # 取消返回后 loop 仍可调度（心跳推进）；若处理器在 loop 线程等锁，
                # elapsed 会被看门狗放行时间（3s）撑大。
                await asyncio.sleep(0.05)
                ticks_after = ticks
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)

                # R2：取消原样传播；且取消处理器未等待生命周期锁（退出远快于看门狗）
                assert type(exc_info.value) is asyncio.CancelledError
                assert elapsed < 0.5, f"取消处理被生命周期锁阻塞 {elapsed:.2f}s"
                assert ticks_after > ticks_before, "取消期间事件循环心跳停止（loop 被阻塞）"
                assert mgr._worker_state == "quarantined"

                # 放行：取消已登记 → impl 不再 spawn 孤儿 worker，旧代 shutdown 完成
                release.set()
                for _ in range(300):
                    if mgr._worker_generation >= 1:
                        break
                    await asyncio.sleep(0.01)
                assert mgr._worker_generation == 1
                assert mgr._worker_proc is None
                for _ in range(200):
                    if not mgr._quarantined_generations:
                        break
                    await asyncio.sleep(0.01)
                assert mgr._quarantined_generations == set()

                # 可重建：放行后同模型能 spawn 出新代
                assert await mgr._ensure_worker("/path/to/model.gguf", {}) is True
                assert mgr._worker_generation == 2
                assert mgr._worker_proc is not None

                # 迟到清理不得误杀新代（generation 守卫）
                await asyncio.sleep(0.2)
                assert all(call.kwargs.get("generation") != 2 for call in mock_shutdown.call_args_list), (
                    f"迟到清理误杀新代: {mock_shutdown.call_args_list}"
                )
                mgr._cancel_cleanup_task()

    @pytest.mark.asyncio
    async def test_impl_fast_path_rejects_quarantine_intent_even_if_state_reset(self):
        """状态被 shutdown 覆写为 stopped 时，隔离意图集合仍须使快路径失效。"""
        mgr = LocalModelManager()
        mgr._worker_ready = True
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True
        mgr._model_path = "/m.gguf"
        mgr._model_stat = (0, 0)
        mgr._last_config = {}
        mgr._quarantined_generations.add(0)
        mgr._worker_state = "stopped"

        with (
            patch.object(mgr, "_shutdown_worker_locked") as mock_locked,
            patch("services.local_model_manager.multiprocessing.Process") as proc_cls,
            patch("services.local_model_manager.multiprocessing.Queue") as queue_cls,
        ):
            proc_cls.return_value = MagicMock(spec=_RealProcess)
            queue_cls.side_effect = lambda: MagicMock(spec=queue.Queue)
            assert mgr._ensure_worker_impl("/m.gguf", {}) is True

            mock_locked.assert_called_once_with()
        assert mgr._worker_generation == 1  # 未走快路径 → 完整 respawn
        assert mgr._quarantined_generations == set()  # 旧代意图随 shutdown 失效

    def test_impl_skips_spawn_when_cancel_already_registered(self):
        """取消已登记且 spawn 未提交 → 不再 spawn 无人等待的孤儿 worker。"""
        mgr = LocalModelManager()
        attempt = _EnsureAttempt()
        attempt.cancelled = True
        with (
            patch("services.local_model_manager.multiprocessing.Process") as proc_cls,
            patch("services.local_model_manager.multiprocessing.Queue") as queue_cls,
        ):
            assert mgr._ensure_worker_impl("/m.gguf", {}, attempt) is False
            proc_cls.assert_not_called()
            queue_cls.assert_not_called()
        assert mgr._worker_generation == 1
        assert mgr._worker_proc is None

    def test_impl_collects_generation_spawned_during_cancel(self):
        """取消在 spawn 提交期间到达 → 收编该代（意图集合 + quarantined），
        不得用旧代号假称已清理。"""
        mgr = LocalModelManager()
        attempt = _EnsureAttempt()

        with (
            patch("services.local_model_manager.multiprocessing.Process") as proc_cls,
            patch("services.local_model_manager.multiprocessing.Queue") as queue_cls,
        ):
            proc = MagicMock(spec=_RealProcess)
            proc.pid = 4242
            # 模拟取消处理器在 proc.start() 期间登记取消
            proc.start.side_effect = lambda: setattr(attempt, "cancelled", True)
            proc_cls.return_value = proc
            queue_cls.side_effect = lambda: MagicMock(spec=queue.Queue)
            assert mgr._ensure_worker_impl("/m.gguf", {}, attempt) is True

        assert attempt.generation == 1
        assert mgr._quarantined_generations == {1}
        assert mgr._worker_state == "quarantined"

    def test_drain_discards_stale_intent_without_killing_current(self):
        """迟到清理遇到已前进的 generation → 只丢弃过期意图，不关闭当前代。"""
        mgr = LocalModelManager()
        mgr._worker_generation = 3
        mgr._quarantined_generations.add(2)
        with patch.object(mgr, "_shutdown_worker") as mock_shutdown:
            assert mgr._drain_quarantined_workers() == 0
            mock_shutdown.assert_not_called()
        assert mgr._quarantined_generations == set()

    def test_drain_removes_intent_only_after_successful_shutdown(self):
        """当代意图清理成功后移除意图（失败路径由既有用例覆盖：保留意图自愈）。"""
        mgr = LocalModelManager()
        mgr._worker_generation = 1
        mgr._quarantined_generations.add(1)
        with patch.object(mgr, "_shutdown_worker") as mock_shutdown:
            assert mgr._drain_quarantined_workers() == 0
            mock_shutdown.assert_called_once_with(force=True, generation=1)
        assert mgr._quarantined_generations == set()


class TestWorkerIdentityConsistency:
    """F25 回归：worker 复用身份必须与当前 generation 实际加载产物一致。

    离线替身（不加载真实模型）：真实 ``_ensure_worker_impl``（multiprocessing
    Process/Queue 替身）+ 真实 ``_await_worker_ready``（result 队列喂 ready），
    覆盖 A→B→A、纯统一链复用、同路径换产物/换参数重载、旧链与统一链交错。
    """

    @staticmethod
    def _write_model(tmp_path, name: str, payload: bytes = b"GGUF-fake") -> str:
        p = tmp_path / name
        p.write_bytes(payload)
        return str(p)

    async def _spawn_and_ready(self, mgr: LocalModelManager, model_path: str, core_config: dict) -> MagicMock:
        """以真实 impl + 真实 ready 等待走一遍 spawn→ready（一次完整 respawn）。

        返回 Process 构造类 mock（供断言 spawn 次数）；ready 响应的 generation
        动态取 spawn 后的 ``_worker_generation``，与生产配对语义一致。
        """
        with (
            patch.object(mgr, "_shutdown_worker_locked"),
            patch("services.local_model_manager.multiprocessing.Process") as mock_proc_cls,
            patch("services.local_model_manager.multiprocessing.Queue") as mock_queue_cls,
        ):
            mock_req_q = MagicMock(spec=queue.Queue)
            mock_res_q = MagicMock(spec=queue.Queue)
            mock_res_q.get_nowait.side_effect = lambda: ("ready", model_path, mgr._worker_generation)
            mock_queue_cls.side_effect = [mock_req_q, mock_res_q]
            mock_proc = MagicMock(spec=_RealProcess)
            mock_proc.is_alive.return_value = True
            mock_proc_cls.return_value = mock_proc

            assert mgr._ensure_worker_impl(model_path, core_config) is True
            assert await mgr._await_worker_ready() is True
        return mock_proc_cls

    @pytest.mark.asyncio
    async def test_aba_sequence_reloads_and_identity_follows_actual(self, tmp_path):
        """报告主回归：旧链先载 A→统一链切 B→再请求 A，第三次必须 respawn
        且身份回写为 A（修复前按残留的 A 身份复用实际加载 B 的 worker）。"""
        path_a = self._write_model(tmp_path, "a.gguf", b"GGUF-model-a")
        path_b = self._write_model(tmp_path, "b.gguf", b"GGUF-model-b")
        mgr = LocalModelManager()

        spawns = 0
        spawns += (await self._spawn_and_ready(mgr, path_a, _CORE_CFG)).call_count  # 旧链载 A
        assert mgr.get_loaded_model_path() == path_a

        spawns += (await self._spawn_and_ready(mgr, path_b, _CORE_CFG)).call_count  # 统一链切 B
        assert mgr.get_loaded_model_path() == path_b

        spawns += (await self._spawn_and_ready(mgr, path_a, _CORE_CFG)).call_count  # 再请求 A
        assert spawns == 3, "A→B→A 每次切换都必须 respawn，不得按残留身份复用"
        assert mgr.get_loaded_model_path() == path_a
        assert mgr._model_stat[0] == pytest.approx(os.stat(path_a).st_mtime)
        assert mgr._last_config == _CORE_CFG

    @pytest.mark.asyncio
    async def test_unified_chain_same_model_spawns_once(self, tmp_path):
        """纯统一链连续同模型同参数调用只 spawn 一次（修复前身份不回写，
        每次调用都重载）。"""
        model = self._write_model(tmp_path, "chat.gguf", b"GGUF-chat")
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            with patch("services.local_model_manager._validate_model_file", return_value=True):
                mgr = LocalModelManager()
                with (
                    patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                    patch("services.local_model_manager.multiprocessing.Process") as mock_proc_cls,
                    patch("services.local_model_manager.multiprocessing.Queue") as mock_queue_cls,
                ):

                    async def fake_run_async(task_type, fn, *a, **kw):
                        return fn(*a, **kw)

                    mock_tpm.return_value.run_async = fake_run_async
                    mock_proc = MagicMock(spec=_RealProcess)
                    mock_proc.is_alive.return_value = True
                    mock_proc_cls.return_value = mock_proc

                    pending: list[tuple] = []

                    def _get_nowait():
                        if not pending:
                            raise queue.Empty
                        item = pending.pop(0)
                        if item[0] == "ready":
                            return ("ready", item[1], mgr._worker_generation)
                        return item

                    mock_res_q = MagicMock(spec=queue.Queue)
                    mock_res_q.get_nowait.side_effect = _get_nowait
                    mock_req_q = MagicMock(spec=queue.Queue)
                    mock_queue_cls.side_effect = [mock_req_q, mock_res_q]

                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + 30.0
                    conn = _conn(model=model)

                    pending.extend([("ready", model), ("ok", 0, 1, "out-1")])
                    resp1 = await mgr.invoke_for_connection(_req("p1", deadline), conn, deadline, _ctx())
                    assert resp1.content == "out-1"
                    assert mock_proc_cls.call_count == 1
                    assert mgr.get_loaded_model_path() == model

                    # 同模型同参数第二次调用：快路径复用，不再 spawn
                    pending.extend([("ok", 1, 1, "out-2")])
                    resp2 = await mgr.invoke_for_connection(_req("p2", deadline), conn, deadline, _ctx())
                    assert resp2.content == "out-2"
                    assert mock_proc_cls.call_count == 1
                    assert mgr._last_config == _CORE_CFG
                    assert resp2.actual_model == _model_tag_of(model)

    @pytest.mark.asyncio
    async def test_same_path_changed_artifact_reloads(self, tmp_path):
        """同路径换产物（mtime 变化）：必须 respawn，不得按旧 stat 复用。"""
        path = self._write_model(tmp_path, "model.gguf", b"GGUF-v1")
        mgr = LocalModelManager()
        await self._spawn_and_ready(mgr, path, _CORE_CFG)

        os.utime(path, (200.0, 200.0))  # 模拟同路径产物被替换
        spawns = (await self._spawn_and_ready(mgr, path, _CORE_CFG)).call_count
        assert spawns == 1
        assert mgr._model_stat[0] == pytest.approx(200.0)
        assert mgr.get_loaded_model_path() == path

    @pytest.mark.asyncio
    async def test_same_path_changed_core_config_reloads(self, tmp_path):
        """同路径换核心参数（n_ctx 热变）：必须 respawn 并回写新参数。"""
        path = self._write_model(tmp_path, "model.gguf", b"GGUF-cfg")
        cfg_b = {**_CORE_CFG, "n_ctx": 2048}
        mgr = LocalModelManager()
        await self._spawn_and_ready(mgr, path, _CORE_CFG)

        spawns = (await self._spawn_and_ready(mgr, path, cfg_b)).call_count
        assert spawns == 1
        assert mgr._last_config == cfg_b

    @pytest.mark.asyncio
    async def test_load_model_does_not_reuse_dead_worker_identity(self, tmp_path):
        """worker 静默死亡后 load_model 不得按残留身份早退谎报「已加载」。"""
        path = self._write_model(tmp_path, "model.gguf", b"GGUF-dead")
        mgr = LocalModelManager()
        mgr._worker_ready = True
        mgr._model_path = path
        mgr._model_stat = (os.stat(path).st_mtime, os.stat(path).st_size)
        mgr._last_config = _CORE_CFG
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = False

        with (
            patch("services.local_model_manager._HAS_LLAMA_CPP", True),
            patch("services.local_model_manager._validate_model_file", return_value=True),
            patch.object(LocalModelManager, "_get_load_lock"),
            patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
            patch("services.local_model_manager.ConfigHandler") as mock_ch,
            patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)) as mock_ensure,
            patch.object(mgr, "_await_worker_ready", return_value=True),
        ):
            mock_ch.get_typed.return_value = ""
            mock_tpm.return_value.run_async = AsyncMock(return_value="sha")
            assert await mgr.load_model(path, config=_CORE_CFG) is True
            mock_ensure.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_load_model_does_not_reuse_quarantined_worker(self, tmp_path):
        """quarantined 后 load_model 早退分支必须失效（与 impl 快路径同口径）。"""
        path = self._write_model(tmp_path, "model.gguf", b"GGUF-quar")
        mgr = LocalModelManager()
        mgr._worker_ready = True
        mgr._worker_state = "quarantined"
        mgr._model_path = path
        mgr._model_stat = (os.stat(path).st_mtime, os.stat(path).st_size)
        mgr._last_config = _CORE_CFG
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        with (
            patch("services.local_model_manager._HAS_LLAMA_CPP", True),
            patch("services.local_model_manager._validate_model_file", return_value=True),
            patch.object(LocalModelManager, "_get_load_lock"),
            patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
            patch("services.local_model_manager.ConfigHandler") as mock_ch,
            patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)) as mock_ensure,
            patch.object(mgr, "_await_worker_ready", return_value=True),
        ):
            mock_ch.get_typed.return_value = ""
            mock_tpm.return_value.run_async = AsyncMock(return_value="sha")
            assert await mgr.load_model(path, config=_CORE_CFG) is True
            mock_ensure.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_load_model_does_not_reuse_generation_with_quarantine_intent(self, tmp_path):
        """状态被 shutdown 覆写为 stopped 时，隔离意图集合仍须让早退分支失效（LMM-02）。"""
        path = self._write_model(tmp_path, "model.gguf", b"GGUF-intent")
        mgr = LocalModelManager()
        mgr._worker_ready = True
        mgr._worker_state = "stopped"
        mgr._quarantined_generations.add(mgr._worker_generation)
        mgr._model_path = path
        mgr._model_stat = (os.stat(path).st_mtime, os.stat(path).st_size)
        mgr._last_config = _CORE_CFG
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        with (
            patch("services.local_model_manager._HAS_LLAMA_CPP", True),
            patch("services.local_model_manager._validate_model_file", return_value=True),
            patch.object(LocalModelManager, "_get_load_lock"),
            patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
            patch("services.local_model_manager.ConfigHandler") as mock_ch,
            patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)) as mock_ensure,
            patch.object(mgr, "_await_worker_ready", return_value=True),
        ):
            mock_ch.get_typed.return_value = ""
            mock_tpm.return_value.run_async = AsyncMock(return_value="sha")
            assert await mgr.load_model(path, config=_CORE_CFG) is True
            mock_ensure.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_legacy_run_inference_respawn_updates_identity(self, tmp_path):
        """旧链视角回归：旧链已载 A 后 run_inference 切到 B，respawn 后身份
        必须跟随实际加载回写为 B（修复前停留 A）。"""
        path_a = self._write_model(tmp_path, "a.gguf", b"GGUF-a")
        path_b = self._write_model(tmp_path, "b.gguf", b"GGUF-b")
        mgr = LocalModelManager()
        await self._spawn_and_ready(mgr, path_a, _CORE_CFG)  # 旧链先载 A（generation=1）

        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            with (
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.multiprocessing.Process") as mock_proc_cls,
                patch("services.local_model_manager.multiprocessing.Queue") as mock_queue_cls,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
            ):

                async def fake_run_async(task_type, fn, *a, **kw):
                    return fn(*a, **kw)

                mock_tpm.return_value.run_async = fake_run_async
                mock_proc = MagicMock(spec=_RealProcess)
                mock_proc.is_alive.return_value = True
                mock_proc_cls.return_value = mock_proc
                mock_req_q = MagicMock(spec=queue.Queue)
                mock_res_q = MagicMock(spec=queue.Queue)
                # respawn 后 generation=2；req_id 从 0 起计数
                mock_res_q.get_nowait.side_effect = [("ready", path_b, 2), ("ok", 0, 2, "out-b")]
                mock_queue_cls.side_effect = [mock_req_q, mock_res_q]
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": path_b,
                    "local_model_timeout": 30,
                }

                out = await mgr.run_inference("prompt")
                assert out == "out-b"
                assert mock_proc_cls.call_count == 1
                assert mgr.get_loaded_model_path() == path_b
                assert mgr._last_config == _CORE_CFG

    @pytest.mark.asyncio
    async def test_await_worker_ready_discards_stale_generation_then_submits_pending(self):
        """ready 等待丢弃旧 generation 残留响应，仅当前 generation ready 提交
        pending 身份（generation 过滤与身份提交严格配对）。"""
        mgr = LocalModelManager()
        mgr._worker_ready = False
        mgr._pending_identity = ("pending-model.gguf", (1, 2), {"n_threads": 4})
        mgr._result_queue = MagicMock(spec=queue.Queue)
        # 旧 generation（999≠当前 0）ready 先到被丢弃，当前 generation ready 后到
        mgr._result_queue.get_nowait.side_effect = [
            ("ready", "stale.gguf", 999),
            ("ready", "current.gguf", 0),
        ]
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        assert await mgr._await_worker_ready() is True
        assert mgr._model_path == "pending-model.gguf"
        assert mgr._model_stat == (1, 2)
        assert mgr._last_config == {"n_threads": 4}
        assert mgr._pending_identity is None

    @pytest.mark.asyncio
    async def test_await_worker_ready_malformed_result_fails_without_pending_commit(self):
        """malformed ready 响应（非 3 元组）→ 失败且不提交 pending 身份。"""
        mgr = LocalModelManager()
        mgr._worker_ready = False
        mgr._pending_identity = ("pending-model.gguf", (1, 2), {})
        mgr._result_queue = MagicMock(spec=queue.Queue)
        mgr._result_queue.get_nowait.side_effect = [("ready", "only-two-elements")]
        mgr._worker_proc = MagicMock(spec=_RealProcess)
        mgr._worker_proc.is_alive.return_value = True

        with patch.object(mgr, "_shutdown_worker"):
            assert await mgr._await_worker_ready() is False
        assert mgr._worker_ready is False
        assert mgr._model_path == ""  # pending 未提交，身份不回写
        assert mgr._pending_identity == ("pending-model.gguf", (1, 2), {})  # 残留无害（下次 spawn 覆盖）

    @pytest.mark.asyncio
    async def test_load_model_skips_integrity_check_when_stored_sha_lookup_fails(self, tmp_path):
        """存量 sha 查询异常（配置存储故障）时跳过完整性校验，加载继续。"""
        path = self._write_model(tmp_path, "model.gguf", b"GGUF-sha-err")
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("services.local_model_manager._validate_model_file", return_value=True),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_typed.side_effect = ValueError("config storage unavailable")
                mock_ch.save_config = MagicMock()
                mock_tpm.return_value.run_async = AsyncMock(return_value="sha-value")
                assert await mgr.load_model(path, config=_CORE_CFG) is True
                assert mgr._model_sha256 == "sha-value"

    @pytest.mark.asyncio
    async def test_load_model_skips_persist_when_sha_empty(self, tmp_path):
        """sha 计算失败（空指纹）时跳过完整性校验与持久化，不阻塞加载。"""
        path = self._write_model(tmp_path, "model.gguf", b"GGUF-sha-empty")
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = LocalModelManager()
            with (
                patch("services.local_model_manager._validate_model_file", return_value=True),
                patch.object(LocalModelManager, "_get_load_lock"),
                patch("services.local_model_manager.ThreadPoolManager") as mock_tpm,
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_typed.return_value = ""
                mock_ch.save_config = MagicMock()
                # 首次 run_async 为文件校验（offload），第二次为 SHA-256 计算（返回空）。
                mock_tpm.return_value.run_async = AsyncMock(side_effect=[True, ""])
                assert await mgr.load_model(path, config=_CORE_CFG) is True
                mock_ch.save_config.assert_not_called()
                assert mgr._model_sha256 == ""


# --------------------------------------------------------------------------- #
# R02 回归：三条 worker 操作链全程持同一把 loop-local 操作锁
# （跨连接 semaphore 不能隔离进程单例共享的请求/结果队列；无锁时并发轮询
# 循环互吞对方响应 → 双双超时并 quarantine 误杀 healthy worker）
# --------------------------------------------------------------------------- #
class TestR02OpLockSerialization:
    """并发 invoke / legacy-unified 交错 / 取消释放锁的离线回归（无真实子进程）。"""

    @staticmethod
    def _make_serializable_mgr() -> tuple[LocalModelManager, dict]:
        mgr = LocalModelManager()
        mgr._worker_ready = True
        mgr._ensure_worker = AsyncMock(return_value=True)
        counters = {"active": 0, "max_active": 0}

        async def fake_dispatch(**kwargs):
            counters["active"] += 1
            counters["max_active"] = max(counters["max_active"], counters["active"])
            await asyncio.sleep(0.02)
            counters["active"] -= 1
            return "legacy-out" if kwargs["invocation_id"] == "legacy" else f"out-{kwargs['req_id']}"

        mgr._dispatch_and_collect = fake_dispatch
        return mgr, counters

    @pytest.mark.asyncio
    async def test_concurrent_invokes_serialized(self):
        """双连接并发 invoke_for_connection：dispatch 全程不重叠（max_active == 1）。"""
        with (
            patch("services.local_model_manager._HAS_LLAMA_CPP", True),
            patch("services.local_model_manager._validate_model_file", return_value=True),
        ):
            mgr, counters = self._make_serializable_mgr()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 30.0
            resp_a, resp_b = await asyncio.gather(
                mgr.invoke_for_connection(_req("A", deadline), _conn(connection_id="conn-a"), deadline, _ctx("inv-a")),
                mgr.invoke_for_connection(_req("B", deadline), _conn(connection_id="conn-b"), deadline, _ctx("inv-b")),
            )
            assert resp_a.content == "out-0"
            assert resp_b.content == "out-1"
            assert counters["max_active"] == 1, "并发调用在 dispatch 段交错——互吞响应回归"

    @pytest.mark.asyncio
    async def test_legacy_and_unified_serialized(self):
        """legacy run_inference 与统一链 invoke_for_connection 互斥（同一把锁）。"""
        with (
            patch("services.local_model_manager._HAS_LLAMA_CPP", True),
            patch("services.local_model_manager._validate_model_file", return_value=True),
        ):
            mgr, counters = self._make_serializable_mgr()
            with patch("services.local_model_manager.ConfigHandler") as mock_ch:
                mock_ch.get_local_ai_config.return_value = {"local_model_path": _conn().model}
                loop = asyncio.get_running_loop()
                deadline = loop.time() + 30.0
                legacy_out, unified_out = await asyncio.gather(
                    mgr.run_inference("legacy prompt"),
                    mgr.invoke_for_connection(_req("x", deadline), _conn(), deadline, _ctx()),
                )
            assert legacy_out == "legacy-out"
            assert unified_out.content.startswith("out-")
            assert counters["max_active"] == 1, "legacy 与统一链在 dispatch 段交错——互吞响应回归"

    @pytest.mark.asyncio
    async def test_lock_released_on_cancel(self):
        """取消（R2）传播后锁随 async with 释放：后续请求不被永久卡死。"""
        with (
            patch("services.local_model_manager._HAS_LLAMA_CPP", True),
            patch("services.local_model_manager._validate_model_file", return_value=True),
        ):
            mgr, _ = self._make_serializable_mgr()
            mgr._dispatch_and_collect = AsyncMock(side_effect=asyncio.CancelledError())
            # 清理任务 no-op：防止后台 cleanup 把 _worker_ready 置 False 触发真实
            # ready 等待（与判定用例场景①同模式）
            mgr._shutdown_worker = MagicMock()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 30.0
            conn = _conn()
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await mgr.invoke_for_connection(_req("A", deadline), conn, deadline, _ctx())
            assert type(exc_info.value) is asyncio.CancelledError

            # 取消后锁已释放：B 正常完成（若锁泄漏此步将超时）
            mgr._dispatch_and_collect = AsyncMock(return_value="B-out")
            resp = await asyncio.wait_for(
                mgr.invoke_for_connection(_req("B", deadline), conn, deadline, _ctx()),
                timeout=5.0,
            )
            assert resp.content == "B-out"
            mgr._cancel_cleanup_task()


class TestConsumeInferenceResult:
    """S2 单点响应消费：generation/rid 配对、迟到响应丢弃与协议坏 fail-closed。"""

    @staticmethod
    def _mgr(inflight: dict | None = None) -> LocalModelManager:
        mgr = LocalModelManager()
        mgr._worker_lock = threading.Lock()
        mgr._quarantine_lock = threading.Lock()
        mgr._inflight = dict(inflight or {})
        mgr._worker_state = "busy"
        return mgr

    def test_matching_ok_response_returns_output_and_clears_inflight(self):
        mgr = self._mgr({1: ("inv", "att")})

        output = mgr._consume_inference_result(1, ("ok", 1, 7, "结果"), generation=7)

        assert output == "结果"
        assert mgr._inflight == {}
        assert mgr._worker_state == "idle"

    def test_stale_generation_ok_discarded(self):
        mgr = self._mgr({1: ("inv", "att")})

        assert mgr._consume_inference_result(1, ("ok", 1, 6, "结果"), generation=7) is None
        assert 1 in mgr._inflight

    def test_mismatched_rid_ok_discarded(self):
        mgr = self._mgr({1: ("inv", "att")})

        assert mgr._consume_inference_result(1, ("ok", 2, 7, "结果"), generation=7) is None
        assert 1 in mgr._inflight

    def test_late_response_for_unknown_req_discarded(self):
        mgr = self._mgr()

        assert mgr._consume_inference_result(1, ("ok", 1, 7, "结果"), generation=7) is None

    def test_malformed_ok_result_raises(self):
        mgr = self._mgr({1: ("inv", "att")})

        with pytest.raises(RuntimeError, match="Malformed ok result"):
            mgr._consume_inference_result(1, ("ok", 1, 7), generation=7)

    def test_non_text_output_raises(self):
        mgr = self._mgr({1: ("inv", "att")})

        with pytest.raises(RuntimeError, match="Malformed output payload"):
            mgr._consume_inference_result(1, ("ok", 1, 7, b"bytes"), generation=7)

    def test_stale_generation_error_discarded(self):
        mgr = self._mgr({1: ("inv", "att")})

        assert mgr._consume_inference_result(1, ("error", 1, 6, "boom"), generation=7) is None

    def test_mismatched_error_rid_discarded(self):
        mgr = self._mgr({1: ("inv", "att")})

        assert mgr._consume_inference_result(1, ("error", 2, 7, "boom"), generation=7) is None

    def test_matching_error_raises_sanitized(self):
        mgr = self._mgr({1: ("inv", "att")})

        with pytest.raises(RuntimeError, match="Inference execution failed"):
            mgr._consume_inference_result(1, ("error", -1, 7, "boom"), generation=7)
        assert mgr._inflight == {}

    def test_broadcast_error_of_len_three(self):
        mgr = self._mgr({1: ("inv", "att")})

        with pytest.raises(RuntimeError, match="Inference execution failed"):
            mgr._consume_inference_result(1, ("error", "load failed", 7), generation=7)
        assert mgr._inflight == {}

    def test_broadcast_error_stale_generation_discarded(self):
        mgr = self._mgr({1: ("inv", "att")})

        assert mgr._consume_inference_result(1, ("error", "load failed", 6), generation=7) is None

    def test_malformed_error_result_raises(self):
        mgr = self._mgr({1: ("inv", "att")})

        with pytest.raises(RuntimeError, match="Malformed error result"):
            mgr._consume_inference_result(1, ("error",), generation=7)

    def test_shutdown_response_stale_generation_discarded(self):
        mgr = self._mgr({1: ("inv", "att")})

        assert mgr._consume_inference_result(1, ("shutdown", "worker exiting", 6), generation=7) is None

    def test_shutdown_response_clears_ready_and_raises(self):
        mgr = self._mgr({1: ("inv", "att")})
        mgr._worker_ready = True

        with pytest.raises(RuntimeError, match="shut down unexpectedly"):
            mgr._consume_inference_result(1, ("shutdown", "worker exiting", 7), generation=7)
        assert mgr._worker_ready is False

    def test_unknown_status_raises(self):
        mgr = self._mgr({1: ("inv", "att")})

        with pytest.raises(RuntimeError, match="Unknown result status"):
            mgr._consume_inference_result(1, ("weird",), generation=7)


class TestRunInferenceCancelQuarantine:
    """D06-08：legacy ``run_inference`` 取消须隔离 worker（R2 传播，不吞没）。

    此前取消只移除 ``_inflight``，子进程持续满载跑 C++ 推理且状态滞留 busy，
    后续请求复用忙碌 worker 连续超时；现与 ``invoke_for_connection`` 同口径。
    """

    @staticmethod
    def _prep_mgr(*, worker_ready: bool) -> LocalModelManager:
        mgr = LocalModelManager()
        mgr._worker_ready = worker_ready
        # 清理任务 no-op：避免后台 cleanup 触碰真实队列/子进程（与本文件既有用例同模式）
        mgr._shutdown_worker = MagicMock()
        return mgr

    @pytest.mark.asyncio
    async def test_dispatch_cancel_quarantines_and_propagates(self):
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = self._prep_mgr(worker_ready=True)
            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }
                mgr._dispatch_and_collect = AsyncMock(side_effect=asyncio.CancelledError())

                with pytest.raises(asyncio.CancelledError) as exc_info:
                    await mgr.run_inference("test prompt")

                assert type(exc_info.value) is asyncio.CancelledError
                assert mgr._worker_state == "quarantined"
                assert mgr._current_generation() in mgr._quarantined_generations
                assert mgr._cleanup_task is not None
                assert mgr._cleanup_target_generation == mgr._current_generation()
                mgr._cancel_cleanup_task()

    @pytest.mark.asyncio
    async def test_ready_wait_cancel_quarantines_and_propagates(self):
        """ready 等待阶段取消同样隔离（worker 可能正在加载模型）。"""
        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = self._prep_mgr(worker_ready=False)
            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }
                mgr._await_worker_ready = AsyncMock(side_effect=asyncio.CancelledError())

                with pytest.raises(asyncio.CancelledError) as exc_info:
                    await mgr.run_inference("test prompt")

                assert type(exc_info.value) is asyncio.CancelledError
                assert mgr._worker_state == "quarantined"
                assert mgr._current_generation() in mgr._quarantined_generations
                assert mgr._cleanup_target_generation == mgr._current_generation()
                mgr._cancel_cleanup_task()
                assert mgr._cleanup_task is None

    @pytest.mark.asyncio
    async def test_timeout_path_unchanged_does_not_quarantine(self):
        """非取消路径行为不变：超时仍走 force shutdown + LocalInferenceTimeoutError。"""
        from services.local_model_manager import LocalInferenceTimeoutError

        with patch("services.local_model_manager._HAS_LLAMA_CPP", True):
            mgr = self._prep_mgr(worker_ready=True)
            shutdown_mock = mgr._shutdown_worker
            with (
                patch("services.local_model_manager.ConfigHandler") as mock_ch,
                patch.object(mgr, "_ensure_worker", new=AsyncMock(return_value=True)),
                patch.object(mgr, "_await_worker_ready", return_value=True),
            ):
                mock_ch.get_local_ai_config.return_value = {
                    "local_model_path": "/path/to/model.gguf",
                    "local_model_timeout": 30,
                }
                mgr._dispatch_and_collect = AsyncMock(side_effect=TimeoutError())

                with pytest.raises(LocalInferenceTimeoutError, match="Local inference timed out"):
                    await mgr.run_inference("test prompt")

                shutdown_mock.assert_called_once_with(force=True)
                assert mgr._quarantined_generations == set()
                assert mgr._cleanup_task is None
