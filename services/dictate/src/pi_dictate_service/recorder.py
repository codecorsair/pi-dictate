"""PipeWire recorder adapter with bounded in-memory output."""

from __future__ import annotations

from array import array
from dataclasses import dataclass
import math
import os
import signal
import subprocess
import sys
import threading
import time
from typing import BinaryIO, Callable, Protocol

from .audio import MAX_PCM_BYTES

PW_RECORD_COMMAND = [
    "pw-record",
    "--raw",
    "--format",
    "s16",
    "--rate",
    "16000",
    "--channels",
    "1",
    "-",
]
MAX_STDERR_BYTES = 64 * 1024
AUDIO_LEVEL_WINDOW_BYTES = 3_200  # 100 ms of mono 16 kHz signed-16 PCM


class Process(Protocol):
    pid: int
    stdout: BinaryIO
    stderr: BinaryIO
    returncode: int | None

    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


ProcessFactory = Callable[..., Process]
ProcessGroupSignal = Callable[[int, int], None]


@dataclass(frozen=True)
class Capture:
    pcm: bytes
    returncode: int
    signal: int | None
    stderr_tail: bytes


class RecorderError(RuntimeError):
    def __init__(
        self,
        code: str,
        detail: str,
        *,
        returncode: int | None = None,
        signal_number: int | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.returncode = returncode
        self.signal_number = signal_number


class PwRecorder:
    """Capture raw PCM while continuously draining both child pipes."""

    def __init__(
        self,
        *,
        process_factory: ProcessFactory = subprocess.Popen,
        max_bytes: int = MAX_PCM_BYTES,
        stderr_limit: int = MAX_STDERR_BYTES,
        stop_timeout: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
        process_group_signal: ProcessGroupSignal = os.killpg,
    ) -> None:
        self._process_factory = process_factory
        self._max_bytes = max_bytes
        self._stderr_limit = stderr_limit
        self._stop_timeout = stop_timeout
        self._clock = clock
        self._process_group_signal = process_group_signal
        self._process: Process | None = None
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._pcm = bytearray()
        self._stderr = bytearray()
        self._lock = threading.Lock()
        self._intentional = False
        self._duration_limited = False
        self._duration_stop_at: float | None = None
        self._reported = False
        self._audio_level = 0.0

    @property
    def buffered_bytes(self) -> int:
        with self._lock:
            return len(self._pcm)

    @property
    def audio_level(self) -> float:
        with self._lock:
            return self._audio_level

    def start(self) -> None:
        if self._process is not None:
            raise RecorderError("invalid_state", "recorder is already started")
        try:
            process = self._process_factory(
                list(PW_RECORD_COMMAND),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as error:
            raise RecorderError("recorder_spawn", f"could not start pw-record: {error}") from error
        if process.stdout is None or process.stderr is None:
            raise RecorderError("recorder_spawn", "pw-record pipes were not created")
        self._process = process
        self._stdout_thread = threading.Thread(target=self._drain_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def stop(self) -> Capture:
        return self._finish(discard=False)

    def cancel(self) -> None:
        try:
            self._finish(discard=True)
        finally:
            with self._lock:
                self._pcm.clear()

    def poll_unexpected(self) -> RecorderError | None:
        process = self._require_process()
        returncode = process.poll()
        if returncode is None:
            with self._lock:
                duration_stop_at = self._duration_stop_at
            if (
                not self._intentional
                and not self._reported
                and duration_stop_at is not None
                and self._clock() - duration_stop_at >= self._stop_timeout
            ):
                self._reported = True
                self._signal_group(process, signal.SIGKILL)
                process.wait(timeout=self._stop_timeout)
                self._join_drainers()
                with self._lock:
                    self._pcm.clear()
                return RecorderError(
                    "duration_limit",
                    "recording exceeded the five-minute duration limit; pw-record was killed after ignoring SIGTERM",
                    returncode=process.returncode,
                    signal_number=signal.SIGKILL,
                )
            return None
        if self._intentional or self._reported:
            return None
        self._reported = True
        self._join_drainers()
        with self._lock:
            self._pcm.clear()
        if self._duration_limited:
            return RecorderError(
                "duration_limit",
                "recording exceeded the five-minute duration limit",
                returncode=returncode,
                signal_number=-returncode if returncode < 0 else None,
            )
        return self._exit_error(returncode, "pw-record exited unexpectedly")

    def _finish(self, *, discard: bool) -> Capture:
        process = self._require_process()
        self._intentional = True
        terminated_running_process = process.poll() is None
        if terminated_running_process:
            self._signal_group(process, signal.SIGTERM)
        try:
            returncode = process.wait(timeout=self._stop_timeout)
        except subprocess.TimeoutExpired as error:
            self._signal_group(process, signal.SIGKILL)
            process.wait(timeout=self._stop_timeout)
            self._join_drainers()
            with self._lock:
                self._pcm.clear()
            raise RecorderError(
                "recorder_timeout",
                "pw-record did not stop after SIGTERM and was killed",
                returncode=process.returncode,
                signal_number=signal.SIGKILL,
            ) from error

        self._join_drainers()
        stderr_tail = self._stderr_bytes()
        if self._duration_limited:
            with self._lock:
                self._pcm.clear()
            raise RecorderError(
                "duration_limit",
                "recording exceeded the five-minute duration limit",
                returncode=returncode,
                signal_number=-returncode if returncode < 0 else None,
            )
        clean_pipewire_sigterm = (
            terminated_running_process and returncode == 1 and not stderr_tail
        )
        if returncode not in (0, -signal.SIGTERM) and not clean_pipewire_sigterm:
            with self._lock:
                self._pcm.clear()
            raise self._exit_error(returncode, "pw-record failed while stopping")
        with self._lock:
            pcm = b"" if discard else bytes(self._pcm)
            self._pcm.clear()
        return Capture(
            pcm=pcm,
            returncode=returncode,
            signal=-returncode if returncode < 0 else None,
            stderr_tail=stderr_tail,
        )

    def _drain_stdout(self) -> None:
        process = self._require_process()
        level_window = bytearray()
        while True:
            chunk = process.stdout.read(AUDIO_LEVEL_WINDOW_BYTES)
            if not chunk:
                return
            level_window.extend(chunk)
            while len(level_window) >= AUDIO_LEVEL_WINDOW_BYTES:
                self._update_audio_level(level_window[:AUDIO_LEVEL_WINDOW_BYTES])
                del level_window[:AUDIO_LEVEL_WINDOW_BYTES]
            with self._lock:
                if self._duration_limited:
                    continue
                if len(self._pcm) + len(chunk) > self._max_bytes:
                    self._duration_limited = True
                    self._duration_stop_at = self._clock()
                    self._pcm.clear()
                else:
                    self._pcm.extend(chunk)
                    continue
            if process.poll() is None:
                self._signal_group(process, signal.SIGTERM)

    def _update_audio_level(self, chunk: bytes) -> None:
        sample_bytes = len(chunk) - (len(chunk) % 2)
        if sample_bytes == 0:
            return
        samples = array("h")
        samples.frombytes(chunk[:sample_bytes])
        if sys.byteorder != "little":
            samples.byteswap()
        rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples)) / 32768.0
        level = 0.0 if rms == 0 else max(0.0, min(1.0, (20 * math.log10(rms) + 60) / 60))
        with self._lock:
            self._audio_level = max(level, self._audio_level * 0.65)

    def _drain_stderr(self) -> None:
        process = self._require_process()
        while True:
            chunk = process.stderr.read(16 * 1024)
            if not chunk:
                return
            with self._lock:
                self._stderr.extend(chunk)
                overflow = len(self._stderr) - self._stderr_limit
                if overflow > 0:
                    del self._stderr[:overflow]

    def _join_drainers(self) -> None:
        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is None:
                continue
            thread.join(timeout=self._stop_timeout)
            if thread.is_alive():
                raise RecorderError(
                    "recorder_timeout",
                    "pw-record pipe did not close after the process group stopped",
                )

    def _signal_group(self, process: Process, signal_number: int) -> None:
        try:
            self._process_group_signal(process.pid, signal_number)
        except ProcessLookupError:
            pass

    def _stderr_bytes(self) -> bytes:
        with self._lock:
            return bytes(self._stderr)

    def _exit_error(self, returncode: int, prefix: str) -> RecorderError:
        if returncode < 0:
            classification = f"signal {-returncode}"
            signal_number = -returncode
        else:
            classification = f"code {returncode}"
            signal_number = None
        stderr = self._stderr_bytes().decode("utf-8", errors="replace").strip()
        detail = f"{prefix} with {classification}"
        if stderr:
            detail = f"{detail}: {stderr}"
        return RecorderError(
            "recorder_exit",
            detail,
            returncode=returncode,
            signal_number=signal_number,
        )

    def _require_process(self) -> Process:
        if self._process is None:
            raise RecorderError("invalid_state", "recorder has not started")
        return self._process
