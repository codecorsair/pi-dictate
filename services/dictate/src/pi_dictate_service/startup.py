"""Fail-closed checks for the installed systemd hardening contract."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat

from .config import ConfigError, DictateConfig, load_config

MAX_STARTUP_FILE_BYTES = 64 * 1024
EXPECTED_BASE_UNIT_SHA256 = "0b76be849fff547d18fd9f21ae644aa2c45d0fbbb1fbd7c16b8cbee43de058d8"
EXPECTED_SOCKET_UNIT_SHA256 = "4868f54e2ec25fad132df858d5dfb9bf8337e9d5930998e7af83e58e57f737d0"


def _read_regular(path: Path, limit: int, *, mode: int | None = None) -> bytes:
    descriptor: int | None = None
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ConfigError("managed systemd file is not a service-owned regular file")
        if mode is not None and stat.S_IMODE(info.st_mode) != mode:
            raise ConfigError("managed systemd file permissions are insecure")
        if info.st_size > limit:
            raise ConfigError("managed systemd file is too large")
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(descriptor, min(4096, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > limit:
            raise ConfigError("managed systemd file is too large")
        return raw
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass


def _reject_symlink_ancestry(path: Path) -> None:
    current = path.absolute()
    while True:
        try:
            info = current.lstat()
        except FileNotFoundError:
            current = current.parent
            if current == current.parent:
                return
            continue
        except OSError as error:
            raise ConfigError("systemd drop-in ancestry could not be checked") from error
        if stat.S_ISLNK(info.st_mode):
            raise ConfigError("systemd drop-in ancestry contains a symlink")
        if current == current.parent:
            return
        current = current.parent


def _bind_line(path: Path) -> str:
    expanded = str(path.expanduser()).replace("%", "%%")
    return "BindReadOnlyPaths=" + json.dumps(expanded, ensure_ascii=False)


def _expected_dropin(network_mode: str, config: DictateConfig) -> str:
    if network_mode == "offline":
        return "\n".join(
            [
                "# Managed by pi-dictate install.sh",
                "[Service]",
                "Environment=PI_DICTATE_NETWORK_MODE=offline",
                "Environment=HF_HUB_OFFLINE=1",
                "Environment=TRANSFORMERS_OFFLINE=1",
                "Environment=NEMO_HOME=/tmp/pi-dictate-nemo",
                "Environment=HF_HOME=/tmp/pi-dictate-huggingface",
                "Environment=TRITON_CACHE_DIR=/tmp/pi-dictate-triton",
                "Environment=NUMBA_CACHE_DIR=/tmp/pi-dictate-numba",
                "SystemCallFilter=",
                "PrivateNetwork=yes",
                "RestrictAddressFamilies=AF_UNIX",
                "IPAddressDeny=any",
                _bind_line(config.selected.model_path),
                _bind_line(config.selected.terms_path),
            ]
        ) + "\n"
    if network_mode == "cloud":
        return "\n".join(
            [
                "# Managed by pi-dictate install.sh",
                "[Service]",
                "Environment=PI_DICTATE_NETWORK_MODE=cloud",
                "# Cloud backends need outbound DNS and TLS, but never a listening IP socket.",
                "Environment=HF_HUB_OFFLINE=",
                "Environment=TRANSFORMERS_OFFLINE=",
                "Environment=NEMO_HOME=",
                "Environment=HF_HOME=",
                "Environment=TRITON_CACHE_DIR=",
                "Environment=NUMBA_CACHE_DIR=",
                "Environment=PI_DICTATE_MODEL_PATH=",
                "Environment=PI_DICTATE_BOOST_ALPHA=",
                "RestrictAddressFamilies=",
                "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
                "IPAddressDeny=",
                _bind_line(config.selected.api_key_file),
                _bind_line(config.selected.terms_path),
            ]
        ) + "\n"
    raise ConfigError("invalid systemd network mode")


def validate_startup() -> None:
    """Validate config, marker, base unit, and effective generated drop-in."""

    config_path = Path(os.environ.get("PI_DICTATE_CONFIG_PATH", "~/.config/pi-dictate/config.json")).expanduser()
    config = load_config(config_path)
    network_mode = os.environ.get("PI_DICTATE_NETWORK_MODE", "")
    expected_mode = "offline" if config.backend == "local" else "cloud"
    if network_mode != expected_mode:
        raise ConfigError("configured backend does not match systemd network mode")

    marker = Path(os.environ.get("PI_DICTATE_DEPENDENCY_PROFILE_PATH", "~/.local/share/pi-dictate/.dependency-profile")).expanduser()
    marker_raw = _read_regular(marker, 32, mode=0o600)
    if marker_raw not in {b"local\n", b"cloud\n"} or marker_raw.rstrip(b"\n").decode("ascii") != expected_mode.replace("offline", "local"):
        raise ConfigError("installed dependency profile does not match configured backend")

    unit_root = Path("~/.config/systemd/user").expanduser()
    _reject_symlink_ancestry(unit_root)
    dropin_dir = unit_root / "pi-dictate.service.d"
    dropin_path = dropin_dir / "10-pi-dictate-network.conf"
    _reject_symlink_ancestry(dropin_dir)
    if not dropin_dir.is_dir():
        raise ConfigError("managed systemd drop-in directory is missing")
    try:
        entries = list(dropin_dir.iterdir())
    except OSError as error:
        raise ConfigError("managed systemd drop-in directory cannot be read") from error
    if any(entry.name != dropin_path.name for entry in entries):
        raise ConfigError("unexpected systemd drop-in is present")
    if _read_regular(dropin_path, MAX_STARTUP_FILE_BYTES).decode("utf-8") != _expected_dropin(network_mode, config):
        raise ConfigError("effective systemd network hardening is not the expected managed policy")

    unit_path = unit_root / "pi-dictate.service"
    unit_raw = _read_regular(unit_path, MAX_STARTUP_FILE_BYTES)
    if hashlib.sha256(unit_raw).hexdigest() != EXPECTED_BASE_UNIT_SHA256:
        raise ConfigError("base systemd hardening is incomplete or tampered")

    socket_unit_path = unit_root / "pi-dictate.socket"
    socket_unit_raw = _read_regular(socket_unit_path, MAX_STARTUP_FILE_BYTES)
    if hashlib.sha256(socket_unit_raw).hexdigest() != EXPECTED_SOCKET_UNIT_SHA256:
        raise ConfigError("socket systemd policy is incomplete or tampered")


def main() -> None:
    try:
        validate_startup()
    except (ConfigError, OSError, UnicodeError, ValueError) as error:
        raise SystemExit(f"Invalid pi-dictate startup policy: {error}") from error


if __name__ == "__main__":
    main()
