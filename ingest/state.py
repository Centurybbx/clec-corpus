"""Minimal, crash-safe scheduler state for incremental ingestion.

The state file deliberately stores only scheduling metadata: timestamps,
retry hints, a git baseline and the clectw backfill cursor.  It is never a
catalogue of collected items -- discovery always reads the actual files from
``source_dir`` + ``snapshot_dir``.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

SOURCE_NAMES = ("clectw", "clec-md", "clec168", "cfnavi", "podcast", "manual")


class StateError(Exception):
    """Raised when the scheduler state cannot be read or written."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


DEFAULT_STATE_RELATIVE = "state/ingest-state.json"


def default_state_path(corpus_root: Path) -> Path:
    return Path(corpus_root) / DEFAULT_STATE_RELATIVE


def empty_state() -> dict:
    return {
        "last_checked_at": None,
        "sources": {
            name: {
                "last_success_at": None,
                "last_error": None,
                "rate_limited_at": None,
            }
            for name in SOURCE_NAMES
        },
        "retry_queue": [],
        "clec_md_base_commit": None,
        "clectw_backfill_cursor": 0,
    }


def _normalise(data: object) -> dict:
    state = empty_state()
    if not isinstance(data, dict):
        return state
    last_checked = data.get("last_checked_at")
    if isinstance(last_checked, str) and last_checked.strip():
        state["last_checked_at"] = last_checked.strip()
    sources = data.get("sources")
    if isinstance(sources, dict):
        for name, values in sources.items():
            if not isinstance(values, dict):
                continue
            entry = state["sources"].setdefault(
                str(name),
                {"last_success_at": None, "last_error": None, "rate_limited_at": None},
            )
            for field in ("last_success_at", "last_error", "rate_limited_at"):
                value = values.get(field)
                if isinstance(value, str) and value.strip():
                    entry[field] = value.strip()
    queue = data.get("retry_queue")
    if isinstance(queue, list):
        for row in queue:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            if not url:
                continue
            state["retry_queue"].append(
                {
                    "url": url,
                    "reason": str(row.get("reason") or "unknown"),
                    "deferred_at": str(row.get("deferred_at") or ""),
                }
            )
    commit = data.get("clec_md_base_commit")
    if isinstance(commit, str) and commit.strip():
        state["clec_md_base_commit"] = commit.strip()
    cursor = data.get("clectw_backfill_cursor")
    if isinstance(cursor, int) and not isinstance(cursor, bool) and cursor >= 0:
        state["clectw_backfill_cursor"] = cursor
    return state


class IngestState:
    """Load, mutate and atomically save ``state/ingest-state.json``."""

    def __init__(self, path: Path, data: dict | None = None):
        self.path = Path(path)
        self.data = _normalise(data) if data is not None else empty_state()

    @classmethod
    def load(cls, path: Path) -> "IngestState":
        path = Path(path)
        if not path.is_file():
            return cls(path)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StateError(f"cannot read ingest state {path}: {exc}") from exc
        return cls(path, payload)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, self.path)

    # -- timestamps ------------------------------------------------------

    def record_check(self, now: Callable[[], str] | str | None = None) -> None:
        self.data["last_checked_at"] = _timestamp(now)

    def source(self, name: str) -> dict:
        return self.data["sources"].setdefault(
            name,
            {"last_success_at": None, "last_error": None, "rate_limited_at": None},
        )

    def record_success(self, name: str, when: str | None = None) -> None:
        entry = self.source(name)
        entry["last_success_at"] = when or utc_now_iso()
        entry["last_error"] = None

    def record_error(self, name: str, message: str) -> None:
        self.source(name)["last_error"] = str(message)[:500]

    def record_rate_limit(self, name: str, when: str | None = None) -> None:
        stamp = when or utc_now_iso()
        entry = self.source(name)
        entry["rate_limited_at"] = stamp
        entry["last_error"] = "HTTP 429 rate limited"

    # -- retry queue -----------------------------------------------------

    def add_retry(self, url: str, reason: str = "rate_limited", when: str | None = None) -> None:
        url = str(url).strip()
        if not url:
            return
        deferred_at = when or utc_now_iso()
        for row in self.data["retry_queue"]:
            if row.get("url") == url:
                row["reason"] = str(reason)
                row["deferred_at"] = deferred_at
                return
        self.data["retry_queue"].append(
            {"url": url, "reason": str(reason), "deferred_at": deferred_at}
        )

    def remove_retry(self, url: str) -> None:
        self.data["retry_queue"] = [
            row for row in self.data["retry_queue"] if row.get("url") != url
        ]

    def retry_urls(self, *, prefix: str = "") -> list[str]:
        return [
            row["url"]
            for row in self.data["retry_queue"]
            if isinstance(row, dict)
            and isinstance(row.get("url"), str)
            and row["url"].startswith(prefix)
        ]

    # -- scalar cursors --------------------------------------------------

    @property
    def clec_md_base_commit(self) -> str:
        return str(self.data.get("clec_md_base_commit") or "")

    @clec_md_base_commit.setter
    def clec_md_base_commit(self, value: str) -> None:
        self.data["clec_md_base_commit"] = str(value or "").strip() or None

    @property
    def clectw_backfill_cursor(self) -> int:
        value = self.data.get("clectw_backfill_cursor")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        return 0

    @clectw_backfill_cursor.setter
    def clectw_backfill_cursor(self, value: int) -> None:
        self.data["clectw_backfill_cursor"] = max(0, int(value))


def _timestamp(now: Callable[[], str] | str | None) -> str:
    if now is None:
        return utc_now_iso()
    if isinstance(now, str):
        return now
    return now()


def load_state(path: Path) -> IngestState:
    """Convenience wrapper around :meth:`IngestState.load`."""
    return IngestState.load(path)


def save_state(path: Path, data: dict) -> None:
    """Convenience wrapper used by scheduler integrations."""
    IngestState(path, data).save()
