"""Local NeMo backend factory."""

from __future__ import annotations

from typing import Any

from ..backend import LocalNemoBackend as _LocalNemoBackend
from ..config import LocalConfig
from ..model import NemoParakeetModel
from ..tinyasr import TinyAsrModel


class LocalNemoBackend(_LocalNemoBackend):
    """Build the existing lazy NeMo adapter from typed host configuration."""

    def __init__(self, config: LocalConfig | Any) -> None:
        if isinstance(config, LocalConfig) and config.adapter == "tinyasr":
            model = TinyAsrModel(
                config.model_path,
                terms_path=config.terms_path,
                boost_alpha=config.boost_alpha,
                expected_sha256=config.model_sha256,
            )
        elif isinstance(config, LocalConfig):
            model = NemoParakeetModel(
                config.model_path,
                terms_path=config.terms_path,
                boost_alpha=config.boost_alpha,
                expected_sha256=config.model_sha256,
            )
        else:
            model = config
        super().__init__(model)

    @property
    def model(self) -> Any:
        return self._model

    @property
    def supports_partials(self) -> bool:
        return callable(getattr(self._model, "live_turn", None))

    def start_live_turn(self) -> Any:
        self._model.load()
        return self._model.live_turn()


__all__ = ["LocalNemoBackend"]
