from __future__ import annotations

import gzip
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pi_dictate_service import languages
from pi_dictate_service.packs import PACKS


class CatalogTests(unittest.TestCase):
    def test_codes_resolve_to_a_pack_and_prefer_installed_ones(self) -> None:
        self.assertEqual(languages.canonical_code("ZH"), "zh-Hans")
        self.assertIsNone(languages.canonical_code("xx"))
        self.assertEqual(languages.pack_for("en"), "en-ru-uk")
        self.assertEqual(languages.pack_for("fr"), "fr-de")
        self.assertEqual(languages.pack_for("en", ["en-es-it-pt"]), "en-es-it-pt")


class DownloadTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.source, self.models = root / "source", root / "models"
        self.source.mkdir()
        self.models.mkdir()
        with gzip.open(self.source / "fr-de.tzf.gz", "wb") as stream:
            stream.write(b"french model")
        environment = patch.dict(os.environ, {"PI_DICTATE_TINYASR_URL": self.source.as_uri()})
        environment.start()
        self.addCleanup(environment.stop)

    def catalog(self, data: bytes):
        return patch.dict(PACKS, {"fr-de": (hashlib.sha256(data).hexdigest(), ("fr", "de"))})

    def test_add_installs_a_verified_pack_and_remove_deletes_it(self) -> None:
        with self.catalog(b"french model"):
            languages.main([str(self.models), "en", "add", "fr"])
            self.assertEqual((self.models / "fr-de.tzf").read_bytes(), b"french model")
            self.assertEqual(languages.installed_languages(self.models), ["fr", "de"])
            languages.main([str(self.models), "en", "remove", "de"])
            self.assertEqual(languages.installed_packs(self.models), [])

    def test_a_wrong_checksum_installs_nothing(self) -> None:
        with self.catalog(b"something else"), self.assertRaisesRegex(ValueError, "checksum"):
            languages.main([str(self.models), "en", "add", "fr-de"])
        self.assertEqual(list(self.models.iterdir()), [])

    def test_the_default_language_cannot_be_removed(self) -> None:
        (self.models / "fr-de.tzf").write_bytes(b"french model")
        with self.assertRaisesRegex(ValueError, "default"):
            languages.main([str(self.models), "fr", "remove", "fr-de"])


if __name__ == "__main__":
    unittest.main()
