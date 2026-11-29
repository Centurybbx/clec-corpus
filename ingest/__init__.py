"""Incremental ingestion orchestrator for the CLEC corpus.

The package keeps only minimal scheduler state.  Raw files live in a writable
``snapshots/`` overlay that ``etl.build_corpus`` reads directly, so there is no
second archive database to keep in sync.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "1.0.0"
