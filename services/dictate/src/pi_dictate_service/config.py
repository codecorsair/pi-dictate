"""Strict host-side configuration and credential handling for Dictate.

This module intentionally has no dependency on the provider SDKs. It is loaded by
the socket service, outside Pi's sandbox, and never serializes credentials onto
the protocol.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import stat
from typing import Any, Mapping
import unicodedata

from .languages import DEFAULT_LANGUAGE, canonical_code
from .model import (
    MAX_CODING_TERMS,
    MAX_TERMS_FILE_BYTES,
    parse_coding_terms,
)

CONFIG_VERSION = 1
DEFAULT_IDLE_SECONDS = 60 * 60
MIN_IDLE_SECONDS = 60
MAX_IDLE_SECONDS = 24 * 60 * 60
MAX_CONFIG_BYTES = 64 * 1024
MAX_CREDENTIAL_BYTES = 4096
MAX_PROMPT_BYTES = 4096
MAX_LANGUAGE_BYTES = 32
MAX_LANGUAGES = 16
MAX_KEYWORDS = MAX_CODING_TERMS
MAX_PROVIDER_KEYWORDS_BYTES = 16 * 1024
MAX_MODEL_BYTES = 128

_CONFIG_FIELDS = frozenset({"version", "backend", "idleSeconds", "mode", "local", "meta", "openai"})
_LOCAL_FIELDS = frozenset({"adapter", "modelPath", "modelSha256", "termsPath", "boostAlpha", "language"})
_META_FIELDS = frozenset({"model", "apiKeyFile", "termsPath", "languageBias"})
# ``delay`` is intentionally not accepted until the conflicting OpenAI
# documentation is resolved by a credentialed live spike. It must not be
# silently accepted and then omitted from the wire request.
_OPENAI_FIELDS = frozenset({"model", "apiKeyFile", "prompt", "termsPath", "languages", "delay"})
OPENAI_DELAYS = frozenset({"minimal", "low", "medium", "high", "xhigh"})
_HEX_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")


class ConfigError(ValueError):
    """A safe, user-facing configuration failure (never includes a key)."""


class CredentialError(ConfigError):
    pass


@dataclass(frozen=True)
class LocalConfig:
    adapter: str
    model_path: Path
    model_sha256: str
    terms_path: Path
    boost_alpha: float
    language: str = DEFAULT_LANGUAGE


@dataclass(frozen=True)
class MetaConfig:
    model: str
    api_key_file: Path
    terms_path: Path
    language_bias: tuple[str, ...] = ()


@dataclass(frozen=True)
class OpenAIConfig:
    model: str
    api_key_file: Path
    terms_path: Path
    delay: str | None = None
    prompt: str | None = None
    languages: tuple[str, ...] = ()


@dataclass(frozen=True)
class DictateConfig:
    backend: str
    idle_seconds: float
    local: LocalConfig | None = None
    meta: MetaConfig | None = None
    openai: OpenAIConfig | None = None
    version: int = CONFIG_VERSION
    mode: str = "realtime"

    @property
    def selected(self) -> LocalConfig | MetaConfig | OpenAIConfig:
        selected = getattr(self, self.backend)
        if selected is None:
            raise ConfigError("selected backend configuration is missing")
        return selected


def _string(value: Any, field: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        raise ConfigError(f"{field} must be a non-empty string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ConfigError(f"{field} must contain valid UTF-8") from error
    if "\x00" in value or "\r" in value or "\n" in value:
        raise ConfigError(f"{field} contains unsupported control characters")
    return value


def _path(value: Any, field: str) -> Path:
    path = Path(_string(value, field)).expanduser()
    if not path.is_absolute():
        raise ConfigError(f"{field} must be an absolute path")
    return path


def _section(value: Any, field: str, fields: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{field} configuration is required")
    unknown = set(value) - fields
    if unknown:
        raise ConfigError(f"unknown {field} configuration key")
    return value


def _optional_string(section: Mapping[str, Any], field: str, default: str | None = None) -> str | None:
    value = section.get(field, default)
    if value is None:
        return None
    return _string(value, field)


def parse_config(value: Any, *, config_path: str | os.PathLike[str] | None = None) -> DictateConfig:
    """Parse a strict versioned configuration mapping without reading credentials."""

    if not isinstance(value, Mapping):
        raise ConfigError("configuration root must be an object")
    unknown = set(value) - _CONFIG_FIELDS
    if unknown:
        raise ConfigError("unknown configuration key")
    version = value.get("version")
    if version != CONFIG_VERSION or isinstance(version, bool):
        raise ConfigError(f"unsupported configuration version (expected {CONFIG_VERSION})")
    backend = value.get("backend")
    if not isinstance(backend, str) or backend not in {"local", "meta", "openai"}:
        raise ConfigError("backend must be local, meta, or openai")
    idle = value.get("idleSeconds", DEFAULT_IDLE_SECONDS)
    if isinstance(idle, bool) or not isinstance(idle, int):
        raise ConfigError("idleSeconds must be an integer")
    if not MIN_IDLE_SECONDS <= float(idle) <= MAX_IDLE_SECONDS:
        raise ConfigError("idleSeconds is out of bounds")

    mode = value.get("mode", "realtime")
    if mode not in ("realtime", "clip"):
        raise ConfigError("mode must be realtime or clip")

    local: LocalConfig | None = None
    meta: MetaConfig | None = None
    openai: OpenAIConfig | None = None
    if backend == "local":
        section = _section(value.get("local"), "local", _LOCAL_FIELDS)
        adapter = _string(section.get("adapter"), "local.adapter")
        suffix = {"nemo-parakeet": ".nemo", "tinyasr": ".tzf"}.get(adapter)
        if suffix is None:
            raise ConfigError("unsupported local adapter")
        model_path = _path(section.get("modelPath"), "local.modelPath")
        if model_path.suffix != suffix:
            raise ConfigError(f"local.modelPath must name a {suffix} model")
        model_sha = _string(section.get("modelSha256"), "local.modelSha256")
        if not _HEX_SHA256.fullmatch(model_sha):
            raise ConfigError("local.modelSha256 must be a SHA-256 digest")
        terms_path = _path(section.get("termsPath"), "local.termsPath")
        boost = section.get("boostAlpha")
        if isinstance(boost, bool) or not isinstance(boost, (int, float)) or not math.isfinite(float(boost)):
            raise ConfigError("local.boostAlpha must be a finite number")
        if not 0 < float(boost) <= 10:
            raise ConfigError("local.boostAlpha is out of bounds")
        language = DEFAULT_LANGUAGE
        if "language" in section:
            language = canonical_code(_string(section.get("language"), "local.language"))
            if adapter != "tinyasr" or language is None:
                raise ConfigError("local.language must be a TinyASR language code")
        local = LocalConfig(adapter, model_path, model_sha.lower(), terms_path, float(boost), language)
    elif backend == "meta":
        section = _section(value.get("meta"), "meta", _META_FIELDS)
        model = _string(section.get("model"), "meta.model")
        if model != "muse-voice-transcribe-1.0":
            raise ConfigError("unsupported Meta model")
        api_key_file = _path(section.get("apiKeyFile"), "meta.apiKeyFile")
        terms_path = _path(section.get("termsPath"), "meta.termsPath")
        language_bias_value = section.get("languageBias", ())
        if not isinstance(language_bias_value, (list, tuple)) or len(language_bias_value) > MAX_LANGUAGES:
            raise ConfigError("meta.languageBias must be a bounded array")
        language_bias: list[str] = []
        for language in language_bias_value:
            language_value = _string(language, "meta.languageBias entry")
            if len(language_value.encode("utf-8")) > MAX_LANGUAGE_BYTES:
                raise ConfigError("Meta language bias is too long")
            language_bias.append(language_value)
        meta = MetaConfig(model, api_key_file, terms_path, tuple(language_bias))
    else:
        section = _section(value.get("openai"), "openai", _OPENAI_FIELDS)
        model = _string(section.get("model"), "openai.model")
        if len(model.encode("utf-8")) > MAX_MODEL_BYTES:
            raise ConfigError("openai.model is too long")
        if model == "whisper-1":
            raise ConfigError("whisper-1 is not supported by the Realtime transcription backend")
        delay = _optional_string(section, "delay")
        if delay is not None and delay not in OPENAI_DELAYS:
            raise ConfigError("openai.delay is unsupported")
        prompt = _optional_string(section, "prompt")
        if prompt is not None and len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
            raise ConfigError("openai.prompt is too large")
        languages_value = section.get("languages", ())
        if not isinstance(languages_value, (list, tuple)) or ("languages" in section and not languages_value):
            raise ConfigError("openai.languages must be a non-empty array when provided")
        if len(languages_value) > MAX_LANGUAGES:
            raise ConfigError("openai.languages has too many entries")
        languages: list[str] = []
        for language in languages_value:
            language_value = _string(language, "openai.languages entry")
            if len(language_value.encode("utf-8")) > MAX_LANGUAGE_BYTES:
                raise ConfigError("openai language is too long")
            languages.append(language_value)
        openai = OpenAIConfig(
            model=model,
            api_key_file=_path(section.get("apiKeyFile"), "openai.apiKeyFile"),
            terms_path=_path(section.get("termsPath"), "openai.termsPath"),
            delay=delay,
            prompt=prompt,
            languages=tuple(languages),
        )

    config = DictateConfig(backend, float(idle), local, meta, openai, mode=mode)
    _validate_managed_credential_path(config)
    return config


def _validate_managed_credential_path(config: DictateConfig) -> None:
    selected = config.selected
    if isinstance(selected, LocalConfig):
        return
    expected = Path("~/.config/pi-dictate/credentials").expanduser()
    # A test or service may use a different HOME.  The fixed directory is
    # therefore checked after expansion, not by string matching the JSON.
    path = selected.api_key_file
    if path.parent != expected or path.name != f"{config.backend}-api-key":
        raise ConfigError("credential path must use the managed credential directory")


def load_config(path: str | os.PathLike[str] | None = None) -> DictateConfig:
    """Read and parse the service configuration, failing closed on file issues."""

    config_path = Path(path or os.environ.get("PI_DICTATE_CONFIG_PATH", "~/.config/pi-dictate/config.json")).expanduser().absolute()
    try:
        info = config_path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ConfigError("configuration is not a regular file")
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ConfigError("configuration ownership or permissions are insecure")
        if info.st_size > 64 * 1024:
            raise ConfigError("configuration is too large")
        raw = _read_bounded_descriptor(config_path, MAX_CONFIG_BYTES, require_private=True)
        value = json.loads(raw.decode("utf-8"))
    except ConfigError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        raise ConfigError("could not read valid configuration") from error
    return parse_config(value, config_path=config_path)


def _read_bounded_descriptor(
    path: Path,
    limit: int,
    *,
    require_private: bool = False,
    require_mode: int | None = None,
) -> bytes:
    """Read one regular file through an O_NOFOLLOW descriptor.

    The descriptor is checked before reading, so a path replacement after the
    check cannot redirect the data consumed by the service.
    """

    descriptor: int | None = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError("file is not a regular file")
        if info.st_uid != os.getuid():
            raise ConfigError("file ownership is insecure")
        if require_private and info.st_mode & 0o077:
            raise ConfigError("file permissions are insecure")
        if require_mode is not None and stat.S_IMODE(info.st_mode) != require_mode:
            raise ConfigError("file permissions are insecure")
        if info.st_size > limit:
            raise ConfigError("file is too large")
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
            raise ConfigError("file is too large")
        return raw
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass


def _reject_symlink_ancestry(path: Path) -> None:
    current = path.absolute()
    while current != current.parent:
        try:
            if current.is_symlink():
                raise CredentialError("credential path ancestry contains a symlink")
        except OSError as error:
            raise CredentialError("credential path ancestry could not be checked") from error
        current = current.parent


def read_credential(path: str | os.PathLike[str]) -> str:
    """Read one selected, mode-0600 regular credential without logging its value."""

    credential_path = Path(path).expanduser()
    _reject_symlink_ancestry(credential_path.parent)
    try:
        raw = _read_bounded_descriptor(
            credential_path, MAX_CREDENTIAL_BYTES, require_mode=0o600
        )
        value = raw.decode("utf-8")
    except CredentialError:
        raise
    except (OSError, UnicodeError, ConfigError) as error:
        if isinstance(error, ConfigError):
            raise CredentialError(str(error)) from error
        raise CredentialError("could not read credential") from error
    if value.endswith("\n"):
        value = value[:-1]
    if not value or "\r" in value or "\n" in value or "\x00" in value:
        raise CredentialError("credential must be one non-empty line")
    return value


def provider_keywords(path: str | os.PathLike[str]) -> list[str]:
    """Load terms once through a bounded no-follow descriptor."""

    try:
        raw = _read_bounded_descriptor(Path(path).expanduser(), MAX_TERMS_FILE_BYTES)
    except (OSError, ConfigError) as error:
        raise ConfigError("coding dictionary could not be read") from error
    # LF separates dictionary entries; CR is never accepted because it is
    # normalized by splitlines() and would otherwise silently alter a keyword.
    if b"\r" in raw:
        raise ConfigError("coding terms contain unsupported provider keyword characters")
    try:
        terms = parse_coding_terms(raw)
    except (OSError, UnicodeError, ValueError) as error:
        raise ConfigError("coding dictionary is invalid") from error
    if len(terms) > MAX_KEYWORDS:
        raise ConfigError("coding dictionary has too many provider keywords")
    if sum(len(term.encode("utf-8")) for term in terms) > MAX_PROVIDER_KEYWORDS_BYTES:
        raise ConfigError("coding dictionary provider keywords are too large")
    for term in terms:
        if (
            "<" in term
            or ">" in term
            or any(unicodedata.category(character) in {"Cc", "Cf"} for character in term)
        ):
            raise ConfigError("coding terms contain unsupported provider keyword characters")
    return terms


# Short aliases make the host-facing API convenient without exposing any raw
# configuration dictionary to the service core.
Config = DictateConfig
read_api_key = read_credential

__all__ = [
    "CONFIG_VERSION", "Config", "ConfigError", "CredentialError", "DictateConfig",
    "MAX_CONFIG_BYTES",
    "LocalConfig", "MetaConfig", "OpenAIConfig", "parse_config", "load_config",
    "read_credential", "read_api_key", "provider_keywords", "MAX_PROVIDER_KEYWORDS_BYTES",
    "DEFAULT_IDLE_SECONDS",
]
