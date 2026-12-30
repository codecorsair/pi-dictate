from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
import unittest

from pi_dictate_service.backends.local import LocalNemoBackend
from pi_dictate_service.config import ConfigError, parse_config
from pi_dictate_service.tinyasr import TinyAsrModel


def config(directory: str, **local: object) -> dict:
    return {
        "version": 1,
        "backend": "local",
        "local": {
            "adapter": "tinyasr",
            "modelPath": f"{directory}/model.tzf",
            "modelSha256": "0" * 64,
            "termsPath": f"{directory}/terms.txt",
            "boostAlpha": 1.0,
            **local,
        },
    }


class TinyAsrTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = temporary.name
        Path(self.directory, "model.tzf").write_bytes(b"model")
        Path(self.directory, "terms.txt").write_text("Kubernetes\n", encoding="utf-8")

    def test_config_selects_the_tinyasr_backend(self) -> None:
        backend = LocalNemoBackend(parse_config(config(self.directory)).local)
        self.assertIsInstance(backend.model, TinyAsrModel)
        self.assertEqual(backend.descriptor.model, "tinyasr")
        self.assertFalse(backend.ready)

    def test_model_suffix_must_match_adapter(self) -> None:
        with self.assertRaises(ConfigError):
            parse_config(config(self.directory, modelPath="/models/parakeet.nemo"))

    def test_checksum_mismatch_loads_nothing(self) -> None:
        model = TinyAsrModel(f"{self.directory}/model.tzf", expected_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "checksum"):
            model.load()
        self.assertFalse(model.loaded)


@unittest.skipUnless(os.environ.get("PI_DICTATE_TINYASR_DIR"), "needs an installed TinyASR directory")
class InstalledTinyAsrTests(unittest.TestCase):
    def test_loads_and_handles_silence(self) -> None:
        path = Path(os.environ["PI_DICTATE_TINYASR_DIR"], "en-ru-uk.tzf")
        model = TinyAsrModel(path, expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        model.load()
        self.assertEqual(model.transcribe([]), "")
        self.assertEqual(model.transcribe([0.0] * 16_000), "")


if __name__ == "__main__":
    unittest.main()
