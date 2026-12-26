"""Exact, single-title subscriptions for private video libraries."""

from .identity import extract, matches, normalize
from .sources import releases

__all__ = ["extract", "matches", "normalize", "releases"]
