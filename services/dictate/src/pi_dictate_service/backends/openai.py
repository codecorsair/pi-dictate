"""OpenAI GA Realtime transcription adapter."""

from __future__ import annotations

import base64
import json
import logging
from queue import Empty
import threading
import time
from typing import Any, Callable, Mapping

from ..backend import (
    BackendDescriptor,
    MAX_PARTIAL_CHARS,
    MAX_PROVIDER_EVENT_BYTES,
    ProviderError,
    QueuedCloudTurn,
    RECEIVE_TIMEOUT,
    bounded_provider_text,
    provider_event,
)
from ..config import OPENAI_DELAYS, CredentialError, OpenAIConfig, provider_keywords, read_credential

OPENAI_ENDPOINT = "wss://api.openai.com/v1/realtime?intent=transcription"
OPENAI_SAMPLE_RATE_HZ = 24_000
OPENAI_DEFAULT_MODEL = "gpt-live-transcribe"
OPENAI_URL = OPENAI_ENDPOINT
# Keep serialized append events comfortably below the provider limit and our
# own provider-event bound. Recorder chunks are 4.8 KiB at 24 kHz.
MAX_APPEND_BYTES = 32 * 1024
OPENAI_SOCKET_IO_TIMEOUT = 10.0

TransportFactory = Callable[..., Any]


def _default_transport(endpoint: str, *, headers: Mapping[str, str] | None = None, **_kwargs: Any) -> Any:
    try:
        from websockets.sync.client import connect
    except ImportError as error:
        raise ProviderError("openai_dependency", "OpenAI backend websocket dependency is unavailable") from error
    try:
        logger = logging.getLogger("pi_dictate_service.provider.openai")
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False
        transport = connect(
            endpoint,
            additional_headers=dict(headers or {}),
            open_timeout=15,
            close_timeout=5,
            max_size=MAX_PROVIDER_EVENT_BYTES,
            proxy=None,
            logger=logger,
        )
        transport.socket.settimeout(OPENAI_SOCKET_IO_TIMEOUT)
        return transport
    except Exception as error:
        response = getattr(error, "response", None)
        status = getattr(response, "status_code", getattr(error, "status_code", getattr(error, "status", None)))
        if status in {401, 403}:
            raise ProviderError("openai_auth", "OpenAI authentication failed") from error
        if status == 429:
            raise ProviderError("openai_rate_limit", "OpenAI transcription rate limit reached") from error
        raise ProviderError("openai_connect", "could not connect to OpenAI transcription service") from error


def _send_json(transport: Any, event: Mapping[str, Any]) -> None:
    try:
        payload = json.dumps(dict(event), separators=(",", ":"), ensure_ascii=False)
        if len(payload.encode("utf-8")) > MAX_PROVIDER_EVENT_BYTES:
            raise ProviderError("openai_event_too_large", "OpenAI transcription event is too large")
        transport.send(payload)
    except ProviderError:
        raise
    except Exception as error:
        raise ProviderError("openai_send", "could not send OpenAI transcription event") from error


def _receive_event(
    transport: Any, *, timeout: float, tolerate_timeout: bool = False
) -> dict[str, Any] | None | object:
    try:
        try:
            raw = transport.recv(timeout=timeout)
        except TypeError:
            raw = transport.recv()
    except (TimeoutError, Empty) as error:
        if tolerate_timeout:
            return RECEIVE_TIMEOUT
        raise ProviderError("openai_timeout", "timed out waiting for OpenAI transcription service") from error
    except Exception as error:
        code = _close_code(error)
        if code == 1000:
            return None
        if code in {1008, 1011, 1013}:
            raise ProviderError(f"openai_close_{code}", "OpenAI transcription service closed the session") from error
        raise ProviderError("openai_premature_close", "OpenAI transcription service closed unexpectedly") from error
    if raw is None:
        return None
    if isinstance(raw, dict):
        try:
            return provider_event(raw)
        except ProviderError as error:
            raise ProviderError("openai_malformed_event", "OpenAI sent an invalid event") from error
    if isinstance(raw, bytes):
        if len(raw) > MAX_PROVIDER_EVENT_BYTES:
            raise ProviderError("openai_malformed_event", "OpenAI sent an oversized event")
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ProviderError("openai_malformed_event", "OpenAI sent an invalid event") from error
    if not isinstance(raw, str):
        raise ProviderError("openai_malformed_event", "OpenAI sent an invalid event")
    try:
        if len(raw.encode("utf-8")) > MAX_PROVIDER_EVENT_BYTES:
            raise ProviderError("openai_malformed_event", "OpenAI sent an oversized event")
    except UnicodeEncodeError as error:
        raise ProviderError("openai_malformed_event", "OpenAI sent an invalid event") from error
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ProviderError("openai_malformed_event", "OpenAI sent malformed event JSON") from error
    try:
        return provider_event(value)
    except ProviderError as error:
        raise ProviderError("openai_malformed_event", "OpenAI sent an invalid event") from error


def _close_transport(transport: Any) -> None:
    try:
        transport.close()
    except Exception:
        pass


def _close_code(error: BaseException) -> int | None:
    code = getattr(error, "code", None)
    if isinstance(code, int):
        return code
    received = getattr(error, "rcvd", None)
    code = getattr(received, "code", None)
    return code if isinstance(code, int) else None


class OpenAITurn(QueuedCloudTurn):
    sample_rate_hz = OPENAI_SAMPLE_RATE_HZ
    retain_pcm = False

    def __init__(self, transport: Any, *, timeout: float = 15.0, **kwargs: Any) -> None:
        self._committed_item_id: str | None = None
        super().__init__(transport, timeout=timeout, **kwargs)

    def _receive_provider_event(self, *, timeout: float) -> dict[str, Any] | None | object:
        event = _receive_event(self._transport, timeout=timeout, tolerate_timeout=True)
        if event is RECEIVE_TIMEOUT or event is None:
            return event
        _validate_openai_event(event)
        if event.get("type") == "error" or event.get("type") == "conversation.item.input_audio_transcription.failed":
            raise _openai_event_error(event)
        if event.get("type") in {
            "input_audio_buffer.committed",
            "conversation.item.input_audio_transcription.completed",
        }:
            return event
        if event.get("type") == "conversation.item.input_audio_transcription.delta":
            delta = event.get("delta")
            if isinstance(delta, str):
                self._partial = (self._partial + delta)[-MAX_PARTIAL_CHARS:]
        # Deltas and unrelated conversation events can be frequent. Validate
        # and discard them during capture rather than queueing session history.
        return RECEIVE_TIMEOUT

    @property
    def _provider_prefix(self) -> str:
        return "openai"

    def _send_audio(self, chunk: bytes) -> None:
        if len(chunk) > MAX_APPEND_BYTES:
            raise ProviderError("openai_audio_chunk", "OpenAI audio chunk is too large")
        event = {
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(chunk).decode("ascii"),
        }
        _send_json(self._transport, event)

    def _send_end(self) -> None:
        # Commit starts transcription and deliberately does not create an
        # assistant response.  Never send response.create here.
        _send_json(self._transport, {"type": "input_audio_buffer.commit"})

    def _finish_provider(self) -> str:
        deadline = time.monotonic() + self._timeout
        transcript: str | None = None
        while time.monotonic() < deadline:
            event = self._next_provider_event(max(0.01, deadline - time.monotonic()))
            if event is None:
                if transcript is None:
                    raise ProviderError("openai_premature_close", "OpenAI closed without a final transcript")
                return transcript
            _validate_openai_event(event)
            event_type = event["type"]
            if event_type == "error" or event_type == "conversation.item.input_audio_transcription.failed":
                raise _openai_event_error(event)
            if event_type == "input_audio_buffer.committed":
                item_id = event.get("item_id")
                if not isinstance(item_id, str) or not item_id:
                    raise ProviderError("openai_malformed_event", "OpenAI commit acknowledgement is invalid")
                if len(item_id.encode("utf-8")) > 128:
                    raise ProviderError("openai_malformed_event", "OpenAI commit acknowledgement is too large")
                if self._committed_item_id is not None and self._committed_item_id != item_id:
                    raise ProviderError("openai_malformed_event", "OpenAI returned conflicting commit acknowledgements")
                self._committed_item_id = item_id
                continue
            if event_type == "conversation.item.input_audio_transcription.completed":
                item_id = event.get("item_id")
                if not isinstance(item_id, str) or not item_id:
                    raise ProviderError("openai_malformed_event", "OpenAI completion correlation is invalid")
                if "transcript" not in event:
                    raise ProviderError("openai_malformed_event", "OpenAI completion transcript is missing")
                try:
                    text_value = bounded_provider_text(event["transcript"])
                except ProviderError as error:
                    raise ProviderError("openai_malformed_event", "OpenAI sent an invalid transcript") from error
                if self._committed_item_id == item_id:
                    # OpenAI keeps the realtime connection reusable after a
                    # completed transcription. The turn is done as soon as
                    # its correlated final arrives; finish() closes it.
                    return text_value
                # Unmatched completions are stale events. They are validated
                # but never allowed to authorize an active generation.
                continue
            # Deltas and unrelated conversation events are intentionally ignored.
        raise ProviderError("openai_timeout", "timed out waiting for OpenAI final transcript")


def _validate_openai_event(event: Mapping[str, Any]) -> None:
    event_type = event.get("type")
    if not isinstance(event_type, str) or not event_type or len(event_type.encode("utf-8")) > 128:
        raise ProviderError("openai_malformed_event", "OpenAI event type is invalid")
    if event_type == "error" or event_type == "conversation.item.input_audio_transcription.failed":
        error = event.get("error")
        if not isinstance(error, Mapping):
            raise ProviderError("openai_malformed_event", "OpenAI error event is invalid")
        code = error.get("code", error.get("type"))
        if not isinstance(code, (str, int)):
            raise ProviderError("openai_malformed_event", "OpenAI error event has an invalid code")
        if isinstance(code, str) and len(code.encode("utf-8")) > 128:
            raise ProviderError("openai_malformed_event", "OpenAI error event code is too large")


def _openai_event_error(event: Mapping[str, Any]) -> ProviderError:
    error = event.get("error")
    if not isinstance(error, Mapping):
        raise ProviderError("openai_malformed_event", "OpenAI error event is invalid")
    code_value: Any = error.get("code", error.get("type", event.get("code")))
    normalized = str(code_value).lower() if isinstance(code_value, (str, int)) else ""
    if "auth" in normalized or "unauthor" in normalized or normalized in {"401", "403"}:
        code = "openai_auth"
    elif "rate" in normalized or normalized in {"429"}:
        code = "openai_rate_limit"
    else:
        code = "openai_error"
    return ProviderError(code, "OpenAI transcription service reported an error")


class OpenAIBackend:
    sample_rate_hz = OPENAI_SAMPLE_RATE_HZ

    def __init__(
        self,
        config: OpenAIConfig,
        *,
        transport_factory: TransportFactory = _default_transport,
        timeout: float = 15.0,
        max_queue_bytes: int = 240_000,
        max_queue_chunks: int = 64,
    ) -> None:
        if config.delay is not None and config.delay not in OPENAI_DELAYS:
            raise ValueError("unsupported OpenAI delay")
        self.config = config
        self.descriptor = BackendDescriptor("openai", config.model)
        self._transport_factory = transport_factory
        self._timeout = timeout
        if max_queue_bytes > 240_000:
            raise ValueError("OpenAI PCM backlog must not exceed five seconds (240000 bytes)")
        self._max_queue_bytes = max_queue_bytes
        self._max_queue_chunks = max_queue_chunks
        self._prepare_lock = threading.Lock()
        self._preparing_transport: Any | None = None
        self._prepare_token = 0
        self._reserved_prepare_token: int | None = None

    def begin_prepare(self) -> None:
        with self._prepare_lock:
            self._prepare_token += 1
            self._reserved_prepare_token = self._prepare_token

    def cancel_prepare(self) -> None:
        with self._prepare_lock:
            self._prepare_token += 1
            transport = self._preparing_transport
            self._preparing_transport = None
        if transport is not None:
            threading.Thread(
                target=_close_transport,
                args=(transport,),
                daemon=True,
                name="dictate-openai-prepare-close",
            ).start()

    def start_turn(self) -> OpenAITurn:
        transport: Any | None = None
        with self._prepare_lock:
            if self._reserved_prepare_token is None:
                self._prepare_token += 1
                prepare_token = self._prepare_token
            else:
                prepare_token = self._reserved_prepare_token
                self._reserved_prepare_token = None
            cancelled_before_start = prepare_token != self._prepare_token
        if cancelled_before_start:
            raise ProviderError("cancelled", "OpenAI preparation was cancelled")
        try:
            key = read_credential(self.config.api_key_file)
            keywords = provider_keywords(self.config.terms_path)
            transport = self._connect(key)
            with self._prepare_lock:
                if prepare_token != self._prepare_token:
                    cancelled = True
                else:
                    cancelled = False
                    self._preparing_transport = transport
            if cancelled:
                threading.Thread(
                    target=_close_transport,
                    args=(transport,),
                    daemon=True,
                    name="dictate-openai-cancelled-connect-close",
                ).start()
                raise ProviderError("cancelled", "OpenAI preparation was cancelled")
            self._wait_for_session_created(transport)
            _send_json(transport, self._session_update(keywords))
            self._wait_for_session_updated(transport)
            with self._prepare_lock:
                if prepare_token != self._prepare_token:
                    cancelled = True
                else:
                    cancelled = False
                    self._preparing_transport = None
            if cancelled:
                raise ProviderError("cancelled", "OpenAI preparation was cancelled")
            return OpenAITurn(
                transport,
                timeout=self._timeout,
                max_queue_bytes=self._max_queue_bytes,
                max_queue_chunks=self._max_queue_chunks,
            )
        except CredentialError as error:
            raise ProviderError("openai_credentials", "OpenAI credential is unavailable") from error
        except ProviderError:
            with self._prepare_lock:
                if prepare_token == self._prepare_token and self._preparing_transport is transport:
                    self._preparing_transport = None
            if transport is not None:
                threading.Thread(
                    target=_close_transport,
                    args=(transport,),
                    daemon=True,
                    name="dictate-openai-prepare-error-close",
                ).start()
            raise
        except Exception as error:
            with self._prepare_lock:
                if prepare_token == self._prepare_token and self._preparing_transport is transport:
                    self._preparing_transport = None
            if transport is not None:
                threading.Thread(
                    target=_close_transport,
                    args=(transport,),
                    daemon=True,
                    name="dictate-openai-prepare-failure-close",
                ).start()
            raise ProviderError("openai_connect", "could not prepare OpenAI transcription session") from error

    def _connect(self, key: str) -> Any:
        try:
            return self._transport_factory(
                OPENAI_ENDPOINT,
                headers={"Authorization": f"Bearer {key}"},
            )
        except TypeError as error:
            # Test transports may accept positional headers, but never fall
            # back to an unauthenticated connection.
            try:
                return self._transport_factory(OPENAI_ENDPOINT, {"Authorization": f"Bearer {key}"})
            except TypeError as positional_error:
                raise ProviderError("openai_connect", "OpenAI transport does not accept authenticated headers") from positional_error
        except ProviderError:
            raise
        except Exception as error:
            response = getattr(error, "response", None)
            status = getattr(response, "status_code", getattr(error, "status_code", getattr(error, "status", None)))
            if status in {401, 403}:
                raise ProviderError("openai_auth", "OpenAI authentication failed") from error
            if status == 429:
                raise ProviderError("openai_rate_limit", "OpenAI transcription rate limit reached") from error
            raise ProviderError("openai_connect", "could not connect to OpenAI transcription service") from error

    def _wait_for_session_created(self, transport: Any) -> None:
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            event = _receive_event(transport, timeout=max(0.01, deadline - time.monotonic()))
            if event is None:
                raise ProviderError("openai_premature_close", "OpenAI closed before session creation")
            _validate_openai_event(event)
            event_type = event["type"]
            if event_type == "error" or "error" in event:
                raise _openai_event_error(event)
            if event_type == "session.created":
                return
        raise ProviderError("openai_timeout", "timed out waiting for OpenAI session creation")

    def _wait_for_session_updated(self, transport: Any) -> None:
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            event = _receive_event(transport, timeout=max(0.01, deadline - time.monotonic()))
            if event is None:
                raise ProviderError("openai_premature_close", "OpenAI closed before session update")
            _validate_openai_event(event)
            event_type = event["type"]
            if event_type == "error" or "error" in event:
                raise _openai_event_error(event)
            if event_type == "session.updated":
                return
        raise ProviderError("openai_timeout", "timed out waiting for OpenAI session update")

    def _session_update(self, keywords: list[str]) -> dict[str, Any]:
        transcription: dict[str, Any] = {"model": self.config.model}
        prompt = getattr(self.config, "prompt", None)
        languages = getattr(self.config, "languages", ())
        if prompt:
            transcription["prompt"] = prompt
        if keywords:
            transcription["keywords"] = keywords
        if languages:
            transcription["languages"] = list(languages)
        if self.config.delay:
            transcription["delay"] = self.config.delay
        return {
            "type": "session.update",
            "session": {
                "type": "transcription",
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": OPENAI_SAMPLE_RATE_HZ},
                        "transcription": transcription,
                        "turn_detection": None,
                    }
                },
            },
        }


__all__ = [
    "OPENAI_DEFAULT_MODEL", "OPENAI_ENDPOINT", "OPENAI_URL", "OPENAI_SAMPLE_RATE_HZ", "OPENAI_SOCKET_IO_TIMEOUT", "OpenAIBackend", "OpenAITurn",
]
