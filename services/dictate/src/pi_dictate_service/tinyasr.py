"""CPU-only adapter for the TinyASR Rust runtime, loaded through its C API.

The installer builds ``libtinyasr.so`` from a pinned commit and places it, the
model and the Silero VAD model side by side. No Python dependencies are needed.
"""

from __future__ import annotations

from array import array
from collections import deque
import ctypes
import hashlib
import json
import os
from pathlib import Path
import stat
import threading
from typing import Any, Sequence

from .backend import ProviderError
from .model import load_coding_terms
from .recorder import Capture

LIBRARY_FILENAME = "libtinyasr.so"
VAD_FILENAME = "silero_vad.onnx"
# TinyASR recognizes one named language per pass; it never guesses.
LANGUAGE = b"en"
MAX_THREADS = 4
FINISH_TIMEOUT_SECONDS = 120.0


def _bind(library: ctypes.CDLL) -> ctypes.CDLL:
    pointer, text, size, u32 = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint32
    signatures = {
        "tinyasr_load_file": (pointer, [text, text, text, size]),
        "tinyasr_set_threads": (None, [pointer, u32]),
        "tinyasr_file_new": (pointer, [pointer, text, u32, text, size]),
        "tinyasr_file_set_context": (None, [pointer, text, text, text, ctypes.c_float]),
        "tinyasr_file_push": (None, [pointer, pointer, size]),
        "tinyasr_file_finish": (None, [pointer]),
        "tinyasr_file_next": (text, [pointer]),
        "tinyasr_file_free": (None, [pointer]),
        "tinyasr_session_new": (pointer, [pointer, text, pointer, u32, ctypes.c_int, text, size]),
        "tinyasr_session_set_context": (None, [pointer, text, text, text, ctypes.c_float]),
        "tinyasr_session_push": (text, [pointer, pointer, size]),
        "tinyasr_session_finish": (text, [pointer]),
        "tinyasr_session_free": (None, [pointer]),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(library, name)
        function.restype = result
        function.argtypes = arguments
    return library


class TinyAsrModel:
    """Lazily load one pinned TinyASR model and transcribe whole recordings."""

    name = "tinyasr"
    sample_rate_hz = 16_000
    max_pcm_bytes = 5 * 60 * sample_rate_hz * 2

    def __init__(
        self,
        model_path: str | os.PathLike[str],
        *,
        expected_sha256: str,
        terms_path: str | os.PathLike[str] | None = None,
        boost_alpha: float = 1.0,
    ) -> None:
        path = Path(model_path).expanduser()
        try:
            info = path.lstat()
        except OSError as error:
            raise ValueError("local.modelPath must name an existing local .tzf file") from error
        if path.suffix != ".tzf" or not stat.S_ISREG(info.st_mode):
            raise ValueError("local.modelPath must name an existing local .tzf file")
        self._model_path = path.resolve()
        self._expected_sha256 = expected_sha256
        terms = load_coding_terms(terms_path) if terms_path is not None else []
        self._context = "\n".join(terms).encode("utf-8")
        self._boost_alpha = boost_alpha
        self._library: ctypes.CDLL | None = None
        self._model: int | None = None

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def load(self) -> None:
        if self._model is not None:
            return
        try:
            with self._model_path.open("rb") as model_file:
                actual = hashlib.file_digest(model_file, "sha256").hexdigest()
            if actual != self._expected_sha256:
                raise ValueError("model checksum mismatch: expected the pinned TinyASR model")
            library = _bind(ctypes.CDLL(str(self._model_path.with_name(LIBRARY_FILENAME))))
        except (OSError, AttributeError) as error:
            raise ValueError("TinyASR model or library could not be read") from error
        error_buffer = ctypes.create_string_buffer(512)
        model = library.tinyasr_load_file(
            os.fsencode(self._model_path),
            os.fsencode(self._model_path.with_name(VAD_FILENAME)),
            error_buffer,
            len(error_buffer),
        )
        if not model:
            raise ValueError("TinyASR could not load: " + error_buffer.value.decode("utf-8", "replace"))
        library.tinyasr_set_threads(model, min(MAX_THREADS, os.cpu_count() or 1))
        self._library = library
        self._model = model

    def transcribe(self, samples: Sequence[float]) -> str:
        library = self._library
        if library is None or self._model is None:
            raise RuntimeError("model is not loaded")
        if not samples:
            return ""
        audio = array("f", samples)
        address, count = audio.buffer_info()
        error_buffer = ctypes.create_string_buffer(512)
        # Beam 0 is the library default (4).
        recording = library.tinyasr_file_new(self._model, LANGUAGE, 0, error_buffer, len(error_buffer))
        if not recording:
            raise RuntimeError("TinyASR could not start: " + error_buffer.value.decode("utf-8", "replace"))
        words: list[str] = []
        try:
            if self._context:
                library.tinyasr_file_set_context(recording, self._context, None, None, self._boost_alpha)
            library.tinyasr_file_push(recording, address, count)
            library.tinyasr_file_finish(recording)
            while (piece := library.tinyasr_file_next(recording)) is not None:
                words.extend(word["text"] for word in json.loads(piece))
        finally:
            library.tinyasr_file_free(recording)
        return " ".join(words)

    def live_turn(self) -> "TinyAsrLiveTurn":
        """Start recognizing audio as it is recorded."""
        library = self._library
        if library is None or self._model is None:
            raise RuntimeError("model is not loaded")
        error_buffer = ctypes.create_string_buffer(512)
        # Beam 0 is the library default. Low-CPU mode refreshes live text
        # greedily and keeps the full beam for finished sentences.
        session = library.tinyasr_session_new(
            self._model, LANGUAGE, None, 0, 1, error_buffer, len(error_buffer)
        )
        if not session:
            raise RuntimeError("TinyASR could not start: " + error_buffer.value.decode("utf-8", "replace"))
        if self._context:
            library.tinyasr_session_set_context(session, self._context, None, None, self._boost_alpha)
        return TinyAsrLiveTurn(library, session)


class TinyAsrLiveTurn:
    """One streaming session, fed by the recorder and decoded on its own thread.

    The recorder's drain thread only queues audio. The queue needs no bound of
    its own: the recorder already stops at five minutes.
    """

    sample_rate_hz = TinyAsrModel.sample_rate_hz
    retain_pcm = False

    def __init__(self, library: Any, session: int) -> None:
        self._library = library
        self._session = session
        self._chunks: deque[bytes] = deque()
        self._wake = threading.Condition()
        self._input_closed = False
        self._cancelled = False
        self._finished = False
        self._committed: list[str] = []
        self._pending: list[str] = []
        self._partial = ""
        self._error: ProviderError | None = None
        self._worker = threading.Thread(target=self._run, daemon=True, name="dictate-tinyasr-live")
        self._worker.start()

    @property
    def cleanup_complete(self) -> bool:
        return not self._worker.is_alive()

    def enqueue_pcm(self, chunk: bytes) -> None:
        with self._wake:
            if self._cancelled or self._input_closed:
                raise ProviderError("local_invalid", "local turn is no longer accepting audio")
            self._chunks.append(chunk)
            self._wake.notify()

    def close_input(self) -> None:
        with self._wake:
            self._input_closed = True
            self._wake.notify()

    def partial_text(self) -> str:
        return self._partial

    def poll_error(self) -> ProviderError | None:
        return self._error

    def finish(self, capture: Capture | None = None) -> str:
        if self._cancelled or self._finished:
            raise ProviderError("local_invalid", "local turn cannot be finalized")
        self._finished = True
        self.close_input()
        self._worker.join(FINISH_TIMEOUT_SECONDS)
        if self._worker.is_alive():
            self.cancel()
            raise ProviderError("local_timeout", "local transcription timed out")
        if self._error is not None:
            raise self._error
        return " ".join(self._committed)

    def finish_uploaded_pcm(self, pcm: bytearray) -> str:
        self.enqueue_pcm(bytes(pcm))
        return self.finish()

    def cancel(self) -> None:
        with self._wake:
            self._cancelled = True
            self._chunks.clear()
            self._wake.notify()

    def close(self) -> None:
        if not self._finished:
            self.cancel()

    def _apply(self, events: bytes | None) -> None:
        for event in json.loads(events or b"[]"):
            kind = event.get("type")
            if kind == "commit":
                self._committed.extend(word["text"] for word in event["words"])
            elif kind == "replace":
                self._committed = [word["text"] for word in event["words"]]
            elif kind == "partial":
                self._pending = [word["text"] for word in event["open"] + event["tail"]]
        self._partial = " ".join(self._committed + self._pending)

    def _run(self) -> None:
        try:
            while True:
                with self._wake:
                    while not (self._chunks or self._input_closed or self._cancelled):
                        self._wake.wait()
                    if self._cancelled:
                        return
                    audio_bytes = b"".join(self._chunks)
                    self._chunks.clear()
                    ended = self._input_closed
                if audio_bytes:
                    audio = array("f", (sample / 32768 for sample in array("h", audio_bytes)))
                    address, count = audio.buffer_info()
                    self._apply(self._library.tinyasr_session_push(self._session, address, count))
                if ended:
                    self._pending = []
                    self._apply(self._library.tinyasr_session_finish(self._session))
                    return
        except Exception:
            self._error = ProviderError("local_failure", "local transcription failed")
        finally:
            self._library.tinyasr_session_free(self._session)
