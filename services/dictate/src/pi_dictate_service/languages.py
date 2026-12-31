"""TinyASR language packs: which one serves a code, and downloading them.

The service only reads installed packs. Downloading happens on the host, run by
``install.sh language``; this module needs nothing beyond the standard library.
"""

from __future__ import annotations

import gzip
import hashlib
import os
from pathlib import Path
import sys
import tempfile
from urllib.request import urlopen

from .packs import PACKS

REVISION = "c2e03f26442ab2e4b9e14c3919a85eede2f86d84"
DEFAULT_LANGUAGE = "en"
BASE_URL = f"https://raw.githubusercontent.com/dkaraush/tinyasr/{REVISION}/models"
VAD_FILENAME = "silero_vad.onnx"
VAD_SHA256 = "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31"
MAX_MODEL_BYTES = 128 * 1024 * 1024
# Several packs include English; this one is the default install.
PREFERRED_PACKS = {"en": "en-ru-uk"}


def canonical_code(language: str) -> str | None:
    """The catalog spelling of a code; a plain language matches its first variant."""
    wanted = language.casefold()
    codes = [code for _sha, pack_codes in PACKS.values() for code in pack_codes]
    for code in codes:
        if code.casefold() == wanted:
            return code
    for code in codes:
        if code.casefold().startswith((wanted + "-", wanted + "_")):
            return code
    return None


def installed_packs(directory: Path) -> list[str]:
    return [pack for pack in PACKS if (directory / f"{pack}.tzf").is_file()]


def pack_for(language: str, installed: list[str] | None = None) -> str | None:
    """The pack that recognizes a code, preferring one that is already installed."""
    code = canonical_code(language)
    if code is None:
        return None
    candidates = [pack for pack, (_sha, codes) in PACKS.items() if code in codes]
    preferred = PREFERRED_PACKS.get(code)
    candidates.sort(key=lambda pack: pack != preferred)
    for pack in candidates:
        if pack in (installed or []):
            return pack
    return candidates[0]


def installed_languages(directory: Path) -> list[str]:
    return list(dict.fromkeys(code for pack in installed_packs(directory) for code in PACKS[pack][1]))


def _verified(path: Path, sha256: str) -> bool:
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == sha256
    except OSError:
        return False


def fetch(directory: Path, filename: str, sha256: str) -> bool:
    """Install one verified model file; False when it was already there."""
    destination = directory / filename
    if _verified(destination, sha256):
        return False
    base = os.environ.get("PI_DICTATE_TINYASR_URL", BASE_URL)
    with urlopen(f"{base}/{filename}.gz", timeout=60) as response:
        with gzip.GzipFile(fileobj=response) as stream:
            data = stream.read(MAX_MODEL_BYTES + 1)
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError(f"{filename}: downloaded file does not match its pinned checksum")
    descriptor, temporary = tempfile.mkstemp(prefix=".install.", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        os.chmod(temporary, 0o400)
        os.replace(temporary, destination)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return True


def _resolve(name: str, installed: list[str]) -> str:
    if name in PACKS:
        return name
    pack = pack_for(name, installed)
    if pack is None:
        raise ValueError(f"unknown language: {name} (see 'install.sh language list')")
    return pack


def main(arguments: list[str]) -> None:
    """``DIRECTORY DEFAULT list|add|remove|pack|vad [NAME...]``"""
    directory, default, action, names = Path(arguments[0]), arguments[1], arguments[2], arguments[3:]
    installed = installed_packs(directory)
    if action == "list":
        default_pack = pack_for(default, installed) if default else None
        for pack, (_sha, codes) in PACKS.items():
            state = "default" if pack == default_pack else "installed" if pack in installed else ""
            print(f"{pack:20} {state:10} {' '.join(codes)}")
    elif action == "pack":
        # For the installer: the canonical code, its pack and checksum.
        pack = _resolve(names[0], installed)
        code = canonical_code(names[0])
        if code is None:
            raise ValueError(f"not a language code: {names[0]}")
        print(code, pack, PACKS[pack][0])
    elif action == "vad":
        fetch(directory, VAD_FILENAME, VAD_SHA256)
    elif action in ("add", "remove") and names:
        for name in names:
            pack = _resolve(name, installed)
            if action == "add":
                added = fetch(directory, f"{pack}.tzf", PACKS[pack][0])
                print(f"{'Installed' if added else 'Already installed'}: {pack} ({', '.join(PACKS[pack][1])})")
            else:
                if default and pack == pack_for(default, installed):
                    raise ValueError(f"{pack} holds the default language; choose another default first")
                (directory / f"{pack}.tzf").unlink(missing_ok=True)
                print(f"Removed: {pack}")
    else:
        raise ValueError("expected list, add NAME... or remove NAME...")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from error
