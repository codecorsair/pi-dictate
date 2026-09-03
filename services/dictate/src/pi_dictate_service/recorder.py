"""PipeWire recorder adapter with bounded buffering and optional streaming."""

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

PW_RECORD_COMMAND = [
    "pw-record", "--raw", "--format", "s16", "--rate", "16000",
    "--channels", "1", "-",
]
MAX_STDERR_BYTES = 64 * 1024
AUDIO_LEVEL_WINDOW_BYTES = 3_200  # 100 ms of mono 16 kHz signed-16 PCM


def audio_level_window_bytes(sample_rate_hz: int) -> int:
    """Return one 100 ms mono PCM16 meter window for a supported rate."""
    if sample_rate_hz not in {16_000, 24_000}:
        raise ValueError("unsupported recorder sample rate")
    return sample_rate_hz * 2 // 10


def pw_record_command(sample_rate_hz: int) -> list[str]:
    """Build the explicit mono PCM16 PipeWire command for a backend rate."""
    if sample_rate_hz not in {16_000, 24_000}:
        raise ValueError("unsupported recorder sample rate")
    command = list(PW_RECORD_COMMAND)
    command[command.index("16000")] = str(sample_rate_hz)
    return command


class PcmSink(Protocol):
    """Nonblocking sink used by realtime turns from the recorder drain thread."""
    def enqueue_pcm(self, chunk: bytes) -> None: ...
    def close_input(self) -> None: ...
    def cancel(self) -> None: ...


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
    sample_rate_hz: int = 16_000


class RecorderError(RuntimeError):
    def __init__(self, code: str, detail: str, *, returncode: int | None = None, signal_number: int | None = None) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.returncode = returncode
        self.signal_number = signal_number


class PwRecorder:
    """Capture raw PCM while continuously draining both child pipes.

    ``pcm_sink`` receives each stdout chunk using a nonblocking call.  The sink
    is closed only after stdout reaches EOF and the child has exited, providing
    the no-truncated-tail ordering required by realtime providers.
    """

    def __init__(
        self,
        *,
        sample_rate_hz: int = 16_000,
        pcm_sink: PcmSink | None = None,
        sample_rate: int | None = None,
        retain_pcm: bool = True,
        process_factory: ProcessFactory = subprocess.Popen,
        max_bytes: int | None = None,
        stderr_limit: int = MAX_STDERR_BYTES,
        stop_timeout: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
        process_group_signal: ProcessGroupSignal = os.killpg,
    ) -> None:
        if sample_rate is not None:
            if sample_rate_hz != 16_000 and sample_rate_hz != sample_rate:
                raise ValueError("conflicting recorder sample rates")
            sample_rate_hz = sample_rate
        if sample_rate_hz not in {16_000, 24_000}:
            raise ValueError("unsupported recorder sample rate")
        self.sample_rate_hz = sample_rate_hz
        self._pcm_sink = pcm_sink
        self._retain_pcm = retain_pcm
        self._process_factory = process_factory
        self._max_bytes = max_bytes if max_bytes is not None else 5 * 60 * sample_rate_hz * 2
        if self._max_bytes <= 0:
            raise ValueError("recorder byte limit must be positive")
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
        self._sink_error: RecorderError | None = None
        self._drainer_error: RecorderError | None = None
        self._sink_closed = False
        self._audio_level_window_bytes = audio_level_window_bytes(sample_rate_hz)
        self._captured_bytes = 0
        self._cleanup_pending = False
        self._cleanup_complete = False
        self._cleanup_error: RecorderError | None = None

    @property
    def cleanup_complete(self) -> bool:
        """Whether the child process and both pipe drainers have been reaped."""
        with self._lock:
            return self._cleanup_complete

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
                pw_record_command(self.sample_rate_hz), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
            )
        except OSError as error:
            self._abort_sink()
            self._mark_cleanup_complete()
            raise RecorderError("recorder_spawn", f"could not start pw-record: {error}") from error
        self._process = process
        if process.stdout is None or process.stderr is None:
            try:
                self.cancel()
            except RecorderError:
                # A timed-out child remains cleanup-pending and is retried by
                # the service before another generation can begin.
                pass
            raise RecorderError("recorder_spawn", "pw-record pipes were not created")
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
            self._abort_sink()

    def poll_unexpected(self) -> RecorderError | None:
        process = self._require_process()
        if self._cleanup_pending:
            try:
                self._retry_pending_cleanup(process)
            except RecorderError:
                # The pending terminal error was already reported. Keep the
                # recorder tracked so a later poll can retry the reap.
                return None
            return None
        with self._lock:
            sink_error = self._sink_error
            drainer_error = self._drainer_error
        if sink_error is not None and not self._reported:
            self._reported = True
            if process.poll() is None:
                self._signal_group(process, signal.SIGTERM)
            return sink_error
        if drainer_error is not None and not self._reported:
            self._reported = True
            if process.poll() is None:
                self._signal_group(process, signal.SIGTERM)
            return drainer_error
        returncode = process.poll()
        if returncode is None:
            with self._lock:
                duration_stop_at = self._duration_stop_at
            if (
                not self._intentional and not self._reported and duration_stop_at is not None
                and self._clock() - duration_stop_at >= self._stop_timeout
            ):
                self._reported = True
                self._signal_group(process, signal.SIGKILL)
                try:
                    process.wait(timeout=self._stop_timeout)
                except subprocess.TimeoutExpired as kill_error:
                    error = RecorderError(
                        "recorder_timeout",
                        "pw-record did not exit after the duration-limit kill",
                        returncode=process.returncode,
                        signal_number=signal.SIGKILL,
                    )
                    self._mark_cleanup_pending(error)
                    return error
                try:
                    self._join_and_close_sink()
                except RecorderError as error:
                    self._mark_cleanup_pending(error)
                    raise
                self._abort_sink()
                self._mark_cleanup_complete()
                with self._lock:
                    self._pcm.clear()
                return RecorderError(
                    "duration_limit",
                    "recording exceeded the five-minute duration limit; pw-record was killed after ignoring SIGTERM",
                    returncode=process.returncode, signal_number=signal.SIGKILL,
                )
            return None
        if self._intentional or self._reported:
            return None
        self._reported = True
        try:
            self._join_and_close_sink()
        except RecorderError as error:
            self._mark_cleanup_pending(error)
            raise
        self._abort_sink()
        self._mark_cleanup_complete()
        with self._lock:
            self._pcm.clear()
        if self._duration_limited:
            return RecorderError(
                "duration_limit", "recording exceeded the five-minute duration limit",
                returncode=returncode, signal_number=-returncode if returncode < 0 else None,
            )
        return self._exit_error(returncode, "pw-record exited unexpectedly")

    def _finish(self, *, discard: bool) -> Capture:
        process = self._require_process()
        if self._cleanup_pending:
            self._retry_pending_cleanup(process)
            if discard:
                return self._discarded_capture(process)
            with self._lock:
                cleanup_error = self._cleanup_error
            if cleanup_error is not None:
                raise cleanup_error
            raise RecorderError("recorder_timeout", "pw-record cleanup did not complete")

        # Check the child before claiming the exit was caused by this stop.
        # A clean exit observed here is still an unexpected recorder exit: it
        # may have left only a partial clip in the bounded buffer.
        terminated_running_process = process.poll() is None
        if not terminated_running_process:
            self._reported = True
        self._intentional = terminated_running_process
        if terminated_running_process and not self._signal_group(process, signal.SIGTERM):
            if process.poll() is not None:
                terminated_running_process = False
                self._intentional = False
                self._reported = True
        try:
            returncode = process.wait(timeout=self._stop_timeout)
        except subprocess.TimeoutExpired as error:
            self._signal_group(process, signal.SIGKILL)
            try:
                process.wait(timeout=self._stop_timeout)
            except subprocess.TimeoutExpired as kill_error:
                timeout_error = RecorderError(
                    "recorder_timeout",
                    "pw-record did not exit after SIGKILL",
                    returncode=process.returncode,
                    signal_number=signal.SIGKILL,
                )
                self._mark_cleanup_pending(timeout_error)
                raise timeout_error from kill_error
            try:
                self._join_and_close_sink()
            except RecorderError as join_error:
                self._mark_cleanup_pending(join_error)
                raise
            self._abort_sink()
            self._mark_cleanup_complete()
            with self._lock:
                self._pcm.clear()
            raise RecorderError(
                "recorder_timeout", "pw-record did not stop after SIGTERM and was killed",
                returncode=process.returncode, signal_number=signal.SIGKILL,
            ) from error

        # Joining both drainers before closing the sink is the critical
        # tail-ordering guarantee. Providers cannot be finalized before the
        # last PCM chunk has been enqueued.
        try:
            self._join_and_close_sink()
        except RecorderError as error:
            self._mark_cleanup_pending(error)
            raise
        self._mark_cleanup_complete()
        stderr_tail = self._stderr_bytes()
        with self._lock:
            sink_error = self._sink_error
        if sink_error is not None:
            with self._lock:
                self._pcm.clear()
            self._abort_sink()
            raise sink_error
        if self._duration_limited:
            with self._lock:
                self._pcm.clear()
            self._abort_sink()
            raise RecorderError(
                "duration_limit", "recording exceeded the five-minute duration limit",
                returncode=returncode, signal_number=-returncode if returncode < 0 else None,
            )
        if self._captured_bytes % 2:
            with self._lock:
                self._pcm.clear()
            self._abort_sink()
            raise RecorderError("invalid_audio", "PCM byte length must be even", returncode=returncode)
        if not terminated_running_process:
            with self._lock:
                self._pcm.clear()
            self._abort_sink()
            if discard:
                return self._discarded_capture(process)
            raise self._exit_error(returncode, "pw-record exited unexpectedly")
        clean_pipewire_sigterm = returncode == 1 and not stderr_tail
        if returncode not in (0, -signal.SIGTERM) and not clean_pipewire_sigterm:
            with self._lock:
                self._pcm.clear()
            self._abort_sink()
            raise self._exit_error(returncode, "pw-record failed while stopping")
        if discard:
            self._abort_sink()
        else:
            self._close_sink()
        with self._lock:
            pcm = b"" if discard or not self._retain_pcm else bytes(self._pcm)
            self._pcm.clear()
        return Capture(
            pcm=pcm, returncode=returncode,
            signal=-returncode if returncode < 0 else None,
            stderr_tail=stderr_tail, sample_rate_hz=self.sample_rate_hz,
        )

    def _drain_stdout(self) -> None:
        try:
            self._drain_stdout_inner()
        except Exception as error:
            self._record_drainer_error("stdout", error)

    def _drain_stdout_inner(self) -> None:
        process = self._require_process()
        level_window = bytearray()
        remainder = b""
        while True:
            raw_chunk = process.stdout.read(self._audio_level_window_bytes)
            if not raw_chunk:
                if remainder:
                    self._record_drainer_error("stdout", ValueError("PCM byte length must be even"))
                return
            chunk = remainder + raw_chunk
            remainder = b""
            if len(chunk) % 2:
                remainder, chunk = chunk[-1:], chunk[:-1]
            if not chunk:
                continue
            level_window.extend(chunk)
            while len(level_window) >= self._audio_level_window_bytes:
                self._update_audio_level(level_window[: self._audio_level_window_bytes])
                del level_window[: self._audio_level_window_bytes]
            with self._lock:
                if self._duration_limited or self._sink_error is not None:
                    continue
                if self._captured_bytes + len(chunk) > self._max_bytes:
                    self._duration_limited = True
                    self._duration_stop_at = self._clock()
                    self._pcm.clear()
                    over_duration = True
                else:
                    self._captured_bytes += len(chunk)
                    over_duration = False
            if over_duration:
                if process.poll() is None:
                    self._signal_group(process, signal.SIGTERM)
                continue
            try:
                if self._pcm_sink is not None:
                    self._pcm_sink.enqueue_pcm(chunk)
            except Exception as error:
                with self._lock:
                    if self._sink_error is None:
                        code = getattr(error, "code", "stream_failure")
                        detail = getattr(error, "detail", "provider audio queue is full")
                        if not isinstance(code, str) or not code.startswith(("meta_", "openai_")):
                            code = f"provider_{code}"
                        self._sink_error = RecorderError(code, str(detail)[:2048])
                        self._pcm.clear()
                if process.poll() is None:
                    self._signal_group(process, signal.SIGTERM)
                # Continue draining so a failed provider cannot deadlock pw-record.
                continue
            with self._lock:
                if self._duration_limited or self._sink_error is not None:
                    continue
                if self._retain_pcm:
                    self._pcm.extend(chunk)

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
        try:
            self._drain_stderr_inner()
        except Exception as error:
            self._record_drainer_error("stderr", error)

    def _drain_stderr_inner(self) -> None:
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

    def _retry_pending_cleanup(self, process: Process) -> None:
        """Make another bounded attempt to reap a timed-out child and pipes."""
        if process.poll() is None:
            self._signal_group(process, signal.SIGKILL)
        try:
            process.wait(timeout=self._stop_timeout)
        except subprocess.TimeoutExpired as error:
            self._abort_sink()
            with self._lock:
                cleanup_error = self._cleanup_error
                self._pcm.clear()
            if cleanup_error is None:
                cleanup_error = RecorderError(
                    "recorder_timeout", "pw-record cleanup did not complete",
                    returncode=process.returncode, signal_number=signal.SIGKILL,
                )
            raise cleanup_error from error
        try:
            # A drainer error is terminal for the recording, but a completed
            # thread is no longer a resource leak and can be marked reaped.
            self._join_drainers(check_errors=False)
        except RecorderError:
            self._abort_sink()
            with self._lock:
                self._pcm.clear()
            raise
        self._abort_sink()
        self._mark_cleanup_complete()

    def _mark_cleanup_pending(self, error: RecorderError) -> None:
        with self._lock:
            self._cleanup_pending = True
            self._cleanup_complete = False
            self._cleanup_error = error
        # Abort provider input before a later retry. A failed recording must
        # never send the normal end/commit marker.
        self._abort_sink()
        with self._lock:
            self._pcm.clear()

    def _mark_cleanup_complete(self) -> None:
        with self._lock:
            self._cleanup_pending = False
            self._cleanup_complete = True

    def _discarded_capture(self, process: Process) -> Capture:
        returncode = process.returncode
        if returncode is None:
            returncode = -signal.SIGKILL
        return Capture(
            pcm=b"", returncode=returncode,
            signal=-returncode if returncode < 0 else None,
            stderr_tail=self._stderr_bytes(), sample_rate_hz=self.sample_rate_hz,
        )

    def _join_and_close_sink(self) -> None:
        try:
            self._join_drainers()
        except RecorderError:
            # A dead or stuck drainer must abort the streaming sink so its
            # worker cannot wait indefinitely or finalize partial audio.
            self._abort_sink()
            with self._lock:
                self._pcm.clear()
            raise

    def _record_drainer_error(self, stream: str, _error: BaseException) -> None:
        with self._lock:
            if self._drainer_error is None:
                self._drainer_error = RecorderError(
                    "recorder_pipe", f"pw-record {stream} pipe could not be drained"
                )
            process = self._process
        if process is not None and process.poll() is None:
            self._signal_group(process, signal.SIGTERM)

    def _join_drainers(self, *, check_errors: bool = True) -> None:
        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is None:
                continue
            thread.join(timeout=self._stop_timeout)
            if thread.is_alive():
                raise RecorderError("recorder_timeout", "pw-record pipe did not close after the process group stopped")
        if check_errors:
            with self._lock:
                drainer_error = self._drainer_error
            if drainer_error is not None:
                raise drainer_error

    def _abort_sink(self) -> None:
        if self._pcm_sink is None or self._sink_closed:
            return
        self._sink_closed = True
        cancel = getattr(self._pcm_sink, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:
                pass

    def _close_sink(self) -> None:
        if self._pcm_sink is None or self._sink_closed:
            return
        self._sink_closed = True
        close_input = getattr(self._pcm_sink, "close_input", None)
        if not callable(close_input):
            return
        try:
            close_input()
        except Exception as error:
            with self._lock:
                if self._sink_error is None:
                    code = getattr(error, "code", "stream_failure")
                    detail = getattr(error, "detail", "provider audio queue could not be finalized")
                    if not isinstance(code, str) or not code.startswith(("meta_", "openai_")):
                        code = f"provider_{code}"
                    self._sink_error = RecorderError(code, str(detail)[:2048])

    def _signal_group(self, process: Process, signal_number: int) -> bool:
        try:
            self._process_group_signal(process.pid, signal_number)
        except ProcessLookupError:
            return False
        return True

    def _stderr_bytes(self) -> bytes:
        with self._lock:
            return bytes(self._stderr)

    def _exit_error(self, returncode: int, prefix: str) -> RecorderError:
        if returncode < 0:
            classification, signal_number = f"signal {-returncode}", -returncode
        else:
            classification, signal_number = f"code {returncode}", None
        stderr = self._stderr_bytes().decode("utf-8", errors="replace").strip()
        detail = f"{prefix} with {classification}"
        if stderr:
            detail = f"{detail}: {stderr}"
        return RecorderError("recorder_exit", detail, returncode=returncode, signal_number=signal_number)

    def _require_process(self) -> Process:
        if self._process is None:
            raise RecorderError("invalid_state", "recorder has not started")
        return self._process
