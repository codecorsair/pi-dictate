"""Optional cloud and local Dictate backend adapters."""

from ..backend import backend_from_config
from .local import LocalNemoBackend
from .meta import MetaBackend, MetaTurn
from .openai import OpenAIBackend, OpenAITurn

__all__ = ["LocalNemoBackend", "MetaBackend", "MetaTurn", "OpenAIBackend", "OpenAITurn", "backend_from_config"]
