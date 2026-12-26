"""Exact, single-title subscriptions for private video libraries."""

from .identity import extract, matches, normalize
from .sources import label, releases, uses_index

__all__ = ["extract", "label", "matches", "normalize", "releases", "uses_index"]
