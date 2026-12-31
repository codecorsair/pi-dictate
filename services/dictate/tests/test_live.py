from __future__ import annotations

from array import array
from concurrent.futures import Future
import json
from queue import Queue
import time
import unittest

from pi_dictate_service.backends.meta import MetaTurn
from pi_dictate_service.backends.openai import OpenAITurn
from pi_dictate_service.config import ConfigError, parse_config
from pi_dictate_service.protocol import ProtocolError, parse_request
from pi_dictate_service.server import DictateServiceCore
from pi_dictate_service.tinyasr import TinyAsrLiveTurn


def events(*items: dict) -> bytes:
    return json.dumps(list(items)).encode()


def words(*texts: str) -> list[dict]:
    return [{"text": text} for text in texts]


class FakeLibrary:
    def __init__(self) -> None:
        self.samples = 0
        self.freed = 0

    def tinyasr_session_push(self, session: int, address: int, count: int) -> bytes:
        self.samples += count
        return events({"type": "partial", "open": words("hello"), "tail": words("wor")})

    def tinyasr_session_finish(self, session: int) -> bytes:
        return events({"type": "commit", "words": words("Hello", "world.")})

    def tinyasr_session_free(self, session: int) -> None:
        self.freed += 1


def wait(condition) -> None:
    deadline = time.monotonic() + 2
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert condition()


class LiveTurnTests(unittest.TestCase):
    def test_partials_follow_audio_and_finish_returns_committed_words(self) -> None:
        library = FakeLibrary()
        turn = TinyAsrLiveTurn(library, 1)
        turn.enqueue_pcm(array("h", [0] * 800).tobytes())
        wait(lambda: turn.partial_text() == "hello wor")
        turn.close_input()
        self.assertEqual(turn.finish(), "Hello world.")
        self.assertEqual(library.samples, 800)
        self.assertEqual(library.freed, 1)
        self.assertTrue(turn.cleanup_complete)

    def test_cancel_frees_the_session_without_a_result(self) -> None:
        library = FakeLibrary()
        turn = TinyAsrLiveTurn(library, 1)
        turn.cancel()
        wait(lambda: turn.cleanup_complete)
        self.assertEqual(library.freed, 1)


class Transport:
    def __init__(self) -> None:
        self.incoming: Queue = Queue()

    def send(self, _payload: object) -> None: ...

    def recv(self, timeout: float | None = None) -> object:
        return self.incoming.get(timeout=timeout)

    def close(self) -> None: ...


class CloudPartialTests(unittest.TestCase):
    def turn(self, kind: type) -> tuple:
        transport = Transport()
        turn = kind(transport)
        self.addCleanup(turn.cancel)
        return transport, turn

    def test_openai_deltas_accumulate(self) -> None:
        transport, turn = self.turn(OpenAITurn)
        for delta in ("Hello ", "world"):
            transport.incoming.put({"type": "conversation.item.input_audio_transcription.delta", "delta": delta})
        wait(lambda: turn.partial_text() == "Hello world")
        self.assertIsNone(turn.poll_error())

    def test_meta_partials_replace_each_other(self) -> None:
        transport, turn = self.turn(MetaTurn)
        for text in ("Hello", "Hello world"):
            transport.incoming.put({"type": "transcript", "final": False, "text": text})
        wait(lambda: turn.partial_text() == "Hello world")
        self.assertIsNone(turn.poll_error())


class Turn:
    sample_rate_hz = 16_000
    retain_pcm = False
    text = ""

    def enqueue_pcm(self, chunk: bytes) -> None: ...
    def finish(self, capture=None) -> str:
        return "final"
    def partial_text(self) -> str:
        return self.text
    def poll_error(self) -> None:
        return None
    def cancel(self) -> None: ...
    def close(self) -> None: ...


class Backend:
    sample_rate_hz = 16_000
    supports_partials = True

    def __init__(self) -> None:
        self.live = Turn()
        self.started: list[str] = []

    def start_turn(self) -> Turn:
        self.started.append("clip")
        return Turn()

    def start_live_turn(self) -> Turn:
        self.started.append("live")
        return self.live


class Recorder:
    audio_level = 0.0

    def __init__(self, **_options: object) -> None: ...
    def start(self) -> None: ...
    def poll_unexpected(self) -> None:
        return None
    def cancel(self) -> None: ...


class Inline:
    def submit(self, function, *args):
        future: Future = Future()
        future.set_result(function(*args))
        return future


def request(kind: str, **fields: object):
    return parse_request({"version": 2, "type": kind, "requestId": kind, **fields})


class ServiceRealtimeTests(unittest.TestCase):
    def start(self, *, realtime: bool, **fields: object):
        backend = Backend()
        core = DictateServiceCore(backend=backend, recorder_factory=Recorder, executor=Inline(), realtime=realtime)
        core.handle_request("c", request("hello"))
        core.handle_request("c", request("start", generationId="g", **fields))
        core.poll()
        return backend, core

    def frames(self, core: DictateServiceCore) -> list[dict]:
        return [outbound.frame for outbound in core.drain_events()]

    def test_an_opted_in_client_gets_each_new_partial_once(self) -> None:
        backend, core = self.start(realtime=True, partials=True)
        self.assertTrue(self.frames(core)[0]["realtime"])
        backend.live.text = "hello"
        core.poll()
        core.poll()
        partials = [frame for frame in self.frames(core) if frame["type"] == "partial"]
        self.assertEqual([frame["text"] for frame in partials], ["hello"])
        self.assertEqual(backend.started, ["live"])

    def test_clients_that_do_not_ask_and_clip_mode_use_a_clip_turn(self) -> None:
        for realtime, fields in ((True, {}), (False, {"partials": True})):
            backend, core = self.start(realtime=realtime, **fields)
            self.assertEqual(backend.started, ["clip"])
            self.assertEqual("realtime" in self.frames(core)[0], realtime)

    def test_partials_must_be_a_boolean_on_start_only(self) -> None:
        for kind, fields in (("start", {"generationId": "g", "partials": "yes"}), ("stop", {"generationId": "g", "partials": True})):
            with self.assertRaises(ProtocolError):
                request(kind, **fields)


class ModeConfigTests(unittest.TestCase):
    def test_mode_defaults_to_realtime_and_is_validated(self) -> None:
        config = {
            "version": 1,
            "backend": "local",
            "local": {"adapter": "tinyasr", "modelPath": "/m/model.tzf", "modelSha256": "0" * 64, "termsPath": "/m/terms", "boostAlpha": 1},
        }
        self.assertEqual(parse_config(config).mode, "realtime")
        self.assertEqual(parse_config({**config, "mode": "clip"}).mode, "clip")
        with self.assertRaises(ConfigError):
            parse_config({**config, "mode": "live"})


if __name__ == "__main__":
    unittest.main()
