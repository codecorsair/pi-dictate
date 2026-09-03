"""Local NeMo backend factory."""

from __future__ import annotations

from typing import Any

from ..backend import LocalNemoBackend as _LocalNemoBackend
from ..config import LocalConfig
from ..model import NemoParakeetModel


class LocalNemoBackend(_LocalNemoBackend):
    """Build the existing lazy NeMo adapter from typed host configuration."""

    def __init__(self, config: LocalConfig | Any) -> None:
        if isinstance(config, LocalConfig):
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


__all__ = ["LocalNemoBackend"]
