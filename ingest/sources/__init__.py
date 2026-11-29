"""Source handler registry."""

from __future__ import annotations

from .clec_md import ClecMdSource
from .clectw import ClectwSource
from .manual import ManualSource
from .podcast import PodcastSource
from .sitemap import CfnaviSource, Clec168Source

SOURCES = {
    "clectw": ClectwSource,
    "clec-md": ClecMdSource,
    "clec168": Clec168Source,
    "cfnavi": CfnaviSource,
    "podcast": PodcastSource,
    "manual": ManualSource,
}

SOURCE_ORDER = list(SOURCES)

__all__ = [
    "SOURCES",
    "SOURCE_ORDER",
    "ClectwSource",
    "ClecMdSource",
    "Clec168Source",
    "CfnaviSource",
    "PodcastSource",
    "ManualSource",
]
