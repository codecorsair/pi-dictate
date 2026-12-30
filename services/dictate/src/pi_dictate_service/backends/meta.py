"""Meta Muse Voice Transcribe realtime adapter.

The websocket client is imported only when cloud mode is selected.  Tests inject
an object implementing ``send``, ``recv`` and ``close``; no network dependency is
needed to import or test the service in local mode.
"""

from __future__ import annotations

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
from ..config import CredentialError, MetaConfig, provider_keywords, read_credential

META_ENDPOINT = "wss://api.meta.ai/v1/asr/realtime"
META_MODEL = "muse-voice-transcribe-1.0"
META_SAMPLE_RATE_HZ = 24_000
META_MAX_BACKLOG_BYTES = 240_000  # provider's documented five-second limit
META_HANDSHAKE_TIMEOUT = 10.0
META_EVENT_TIMEOUT = 45.0
META_SOCKET_IO_TIMEOUT = 10.0
META_URL = META_ENDPOINT

TransportFactory = Callable[..., Any]


def _default_transport(endpoint: str, **_kwargs: Any) -> Any:
    try:
        from websockets.sync.client import connect
    except ImportError as error:
        raise ProviderError("meta_dependency", "Meta backend websocket dependency is unavailable") from error
    try:
        logger = logging.getLogger("pi_dictate_service.provider.meta")
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False
        transport = connect(
            endpoint,
            open_timeout=META_HANDSHAKE_TIMEOUT,
            close_timeout=5,
            max_size=MAX_PROVIDER_EVENT_BYTES,
            proxy=None,
            logger=logger,
        )
        transport.socket.settimeout(META_SOCKET_IO_TIMEOUT)
        return transport
    except Exception as error:
        response = getattr(error, "response", None)
        status = getattr(response, "status_code", getattr(error, "status_code", getattr(error, "status", None)))
        if status in {401, 403}:
            raise ProviderError("meta_auth", "Meta authentication failed") from error
        if status == 429:
            raise ProviderError("meta_rate_limit", "Meta transcription rate limit reached") from error
        raise ProviderError("meta_connect", "could not connect to Meta transcription service") from error


def _send_json(transport: Any, event: Mapping[str, Any]) -> None:
    try:
        payload = json.dumps(dict(event), separators=(",", ":"), ensure_ascii=False)
        if len(payload.encode("utf-8")) > MAX_PROVIDER_EVENT_BYTES:
            raise ProviderError("meta_event_too_large", "Meta transcription event is too large")
        transport.send(payload)
    except ProviderError:
        raise
    except Exception as error:
        raise ProviderError("meta_send", "could not send Meta transcription event") from error


def _receive_event(
    transport: Any, *, timeout: float, tolerate_timeout: bool = False
) -> dict[str, Any] | None | object:
    try:
        try:
            raw = transport.recv(timeout=timeout)
        except TypeError:
            raw = transport.recv()
    except (TimeoutError, Empty):
        if tolerate_timeout:
            return RECEIVE_TIMEOUT
        raise ProviderError("meta_timeout", "timed out waiting for Meta transcription service")
    except Exception as error:
        code = _close_code(error)
        if code == 1000:
            return None
        if code in {1008, 1011, 1013}:
            raise ProviderError(f"meta_close_{code}", "Meta transcription service closed the session") from error
        raise ProviderError("meta_premature_close", "Meta transcription service closed unexpectedly") from error
    if raw is None:
        return None
    if isinstance(raw, dict):
        try:
            return provider_event(raw)
        except ProviderError as error:
            raise ProviderError("meta_malformed_event", "Meta sent an invalid event") from error
    if isinstance(raw, bytes):
        if len(raw) > MAX_PROVIDER_EVENT_BYTES:
            raise ProviderError("meta_malformed_event", "Meta sent an oversized event")
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ProviderError("meta_malformed_event", "Meta sent an invalid event") from error
    if not isinstance(raw, str):
        raise ProviderError("meta_malformed_event", "Meta sent an invalid event")
    try:
        if len(raw.encode("utf-8")) > MAX_PROVIDER_EVENT_BYTES:
            raise ProviderError("meta_malformed_event", "Meta sent an oversized event")
    except UnicodeEncodeError as error:
        raise ProviderError("meta_malformed_event", "Meta sent an invalid event") from error
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ProviderError("meta_malformed_event", "Meta sent malformed event JSON") from error
    try:
        return provider_event(value)
    except ProviderError as error:
        raise ProviderError("meta_malformed_event", "Meta sent an invalid event") from error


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


class MetaTurn(QueuedCloudTurn):
    sample_rate_hz = META_SAMPLE_RATE_HZ
    retain_pcm = False

    def _receive_provider_event(self, *, timeout: float) -> dict[str, Any] | None | object:
        event = _receive_event(self._transport, timeout=timeout, tolerate_timeout=True)
        if event is RECEIVE_TIMEOUT or event is None:
            return event
        _validate_meta_event(event)
        if event.get("type") == "error" or "error" in event:
            raise _meta_event_error(event)
        if event.get("type") == "transcript" and event.get("final") is True:
            return event
        if event.get("type") == "transcript":
            text_value = event.get("text", event.get("transcript"))
            if isinstance(text_value, Mapping):
                text_value = text_value.get("text")
            if isinstance(text_value, str):
                self._partial = text_value[-MAX_PARTIAL_CHARS:]
        # Partials, progress, endpointing, and diarization may be frequent.
        # Validate and discard them during capture instead of retaining an
        # unbounded session history for finish().
        return RECEIVE_TIMEOUT

    @property
    def _provider_prefix(self) -> str:
        return "meta"

    def _send_audio(self, chunk: bytes) -> None:
        try:
            self._transport.send(chunk)
        except Exception as error:
            raise ProviderError("meta_send", "could not send Meta audio") from error

    def _send_end(self) -> None:
        _send_json(self._transport, {"type": "endStream"})

    def _finish_provider(self) -> str:
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            event = self._next_provider_event(max(0.01, deadline - time.monotonic()))
            if event is None:
                raise ProviderError("meta_premature_close", "Meta closed without a final transcript")
            _validate_meta_event(event)
            event_type = event["type"]
            if event_type == "error":
                raise _meta_event_error(event)
            if event_type != "transcript":
                # Partial, endpoint, and diarization events are intentionally
                # consumed but never exposed to the Pi protocol.
                continue
            if event.get("final") is not True:
                continue
            value = event.get("text", event.get("transcript"))
            if isinstance(value, Mapping):
                value = value.get("text")
            try:
                return bounded_provider_text(value)
            except ProviderError as error:
                raise ProviderError("meta_malformed_event", "Meta sent an invalid transcript") from error
        raise ProviderError("meta_timeout", "timed out waiting for Meta final transcript")


def _validate_meta_event(event: Mapping[str, Any]) -> None:
    event_type = event.get("type")
    if not isinstance(event_type, str) or not event_type or len(event_type.encode("utf-8")) > 128:
        raise ProviderError("meta_malformed_event", "Meta event type is invalid")
    if event_type == "transcript":
        if not isinstance(event.get("final"), bool):
            raise ProviderError("meta_malformed_event", "Meta transcript final flag is invalid")
        if "text" not in event and "transcript" not in event:
            raise ProviderError("meta_malformed_event", "Meta transcript text is missing")
    if event_type == "error" or "error" in event:
        nested = event.get("error")
        if nested is not None and not isinstance(nested, Mapping):
            raise ProviderError("meta_malformed_event", "Meta error event is invalid")
        value: Any = event.get("code", event.get("errorCode"))
        if isinstance(nested, Mapping):
            value = nested.get("code", nested.get("type", value))
        if not isinstance(value, (str, int)):
            raise ProviderError("meta_malformed_event", "Meta error code is invalid")


def _meta_event_error(event: Mapping[str, Any]) -> ProviderError:
    value: Any = event.get("code", event.get("errorCode"))
    nested = event.get("error")
    if isinstance(nested, Mapping):
        value = nested.get("code", nested.get("type", value))
    normalized = str(value).lower() if isinstance(value, (str, int)) else ""
    if "auth" in normalized or "token" in normalized or normalized in {"401", "403"}:
        code = "meta_auth"
    elif "rate" in normalized or normalized in {"429", "1013"}:
        code = "meta_rate_limit"
    else:
        code = "meta_error"
    return ProviderError(code, "Meta transcription service reported an error")


class MetaBackend:
    sample_rate_hz = META_SAMPLE_RATE_HZ
    descriptor = BackendDescriptor("meta", META_MODEL)

    def __init__(
        self,
        config: MetaConfig,
        *,
        transport_factory: TransportFactory = _default_transport,
        timeout: float = META_EVENT_TIMEOUT,
        max_queue_bytes: int = META_MAX_BACKLOG_BYTES,
        max_queue_chunks: int = 64,
    ) -> None:
        self.config = config
        self._transport_factory = transport_factory
        self._timeout = timeout
        if max_queue_bytes > META_MAX_BACKLOG_BYTES:
            raise ValueError("Meta backlog must not exceed five seconds (240000 bytes)")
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
                name="dictate-meta-prepare-close",
            ).start()

    def start_turn(self) -> MetaTurn:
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
            raise ProviderError("cancelled", "Meta preparation was cancelled")
        try:
            key = read_credential(self.config.api_key_file)
            keywords = provider_keywords(self.config.terms_path)
            transport = self._connect()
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
                    name="dictate-meta-cancelled-connect-close",
                ).start()
                raise ProviderError("cancelled", "Meta preparation was cancelled")
            handshake: dict[str, Any] = {
                "authorization": {"accessToken": f"Bearer {key}"},
                "audioEncoding": "PCM_24KHZ",
                "model": self.config.model,
                "mode": "PUSH_TO_TALK",
                "partialMode": "CUMULATIVE",
                "emitAudioProgress": False,
            }
            if keywords:
                handshake["keywords"] = keywords
            language_bias = getattr(self.config, "language_bias", ())
            if language_bias:
                handshake["languageBias"] = list(language_bias)
            _send_json(transport, handshake)
            deadline = time.monotonic() + self._timeout
            while time.monotonic() < deadline:
                event = _receive_event(transport, timeout=max(0.01, deadline - time.monotonic()))
                if event is None:
                    raise ProviderError("meta_premature_close", "Meta closed before session acknowledgement")
                if not isinstance(event, dict):
                    raise ProviderError("meta_malformed_event", "Meta session acknowledgement is invalid")
                if event.get("type") == "error" or "error" in event:
                    raise _meta_event_error(event)
                if set(event) != {"sessionId"} or not isinstance(event.get("sessionId"), str) or not event["sessionId"]:
                    raise ProviderError("meta_malformed_event", "Meta session acknowledgement is invalid")
                if len(event["sessionId"].encode("utf-8")) > 128:
                    raise ProviderError("meta_malformed_event", "Meta session acknowledgement is too large")
                if isinstance(event.get("sessionId"), str) and event["sessionId"]:
                    with self._prepare_lock:
                        if prepare_token != self._prepare_token:
                            cancelled = True
                        else:
                            cancelled = False
                            self._preparing_transport = None
                    if cancelled:
                        raise ProviderError("cancelled", "Meta preparation was cancelled")
                    return MetaTurn(
                        transport,
                        timeout=self._timeout,
                        max_queue_bytes=self._max_queue_bytes,
                        max_queue_chunks=self._max_queue_chunks,
                    )
            raise ProviderError("meta_timeout", "timed out waiting for Meta session acknowledgement")
        except CredentialError as error:
            raise ProviderError("meta_credentials", "Meta credential is unavailable") from error
        except ProviderError:
            with self._prepare_lock:
                if prepare_token == self._prepare_token and self._preparing_transport is transport:
                    self._preparing_transport = None
            if transport is not None:
                threading.Thread(
                    target=_close_transport,
                    args=(transport,),
                    daemon=True,
                    name="dictate-meta-prepare-error-close",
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
                    name="dictate-meta-prepare-failure-close",
                ).start()
            raise ProviderError("meta_connect", "could not prepare Meta transcription session") from error

    def _connect(self) -> Any:
        try:
            return self._transport_factory(META_ENDPOINT)
        except TypeError:
            # Small test transports often accept no keyword arguments.
            return self._transport_factory(META_ENDPOINT, headers={})
        except ProviderError:
            raise
        except Exception as error:
            response = getattr(error, "response", None)
            status = getattr(response, "status_code", getattr(error, "status_code", getattr(error, "status", None)))
            if status in {401, 403}:
                raise ProviderError("meta_auth", "Meta authentication failed") from error
            if status == 429:
                raise ProviderError("meta_rate_limit", "Meta transcription rate limit reached") from error
            raise ProviderError("meta_connect", "could not connect to Meta transcription service") from error


__all__ = ["META_ENDPOINT", "META_URL", "META_MODEL", "META_MAX_BACKLOG_BYTES", "META_HANDSHAKE_TIMEOUT", "META_EVENT_TIMEOUT", "META_SOCKET_IO_TIMEOUT", "MetaBackend", "MetaTurn"]
