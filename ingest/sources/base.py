"""Shared context and result types for source handlers."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..disk import DiskView
from ..git import GitRunner, default_git_runner
from ..http import Fetcher
from ..state import IngestState, utc_now_iso

DEFAULT_BLOCKED_WORKS = ("ep-00176", "ep-00260", "ep-00295")


def load_blocked_works(corpus_root: Path) -> tuple[str, ...]:
    path = Path(corpus_root) / "config/source_policy.json"
    if path.is_file():
        try:
            policy = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            policy = {}
        blocked = (
            (policy.get("sources") or {}).get("quarantine", {}).get("blocked_works")
        )
        if isinstance(blocked, list) and blocked:
            return tuple(str(value).lower() for value in blocked)
    return DEFAULT_BLOCKED_WORKS


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class SourceContext:
    source_dir: Path
    snapshot_dir: Path
    state: IngestState
    fetcher: Fetcher
    corpus_root: Path = field(default_factory=lambda: Path(__file__).resolve().parents[2])
    git_runner: GitRunner = default_git_runner
    now: Callable[[], datetime] = utc_now
    clectw_pages: int = 5
    backfill_limit: int = 10
    feed_config: dict[str, str] = field(default_factory=dict)

    @property
    def disk(self) -> DiskView:
        return DiskView(self.source_dir, self.snapshot_dir)

    def _clock(self) -> datetime:
        value = self.now() if callable(self.now) else self.now
        return value

    def stamp(self) -> str:
        return self._clock().strftime("%Y-%m-%d %H:%M:%S %z")

    def iso_now(self) -> str:
        return self._clock().strftime("%Y-%m-%dT%H:%M:%SZ")

    @property
    def blocked_works(self) -> tuple[str, ...]:
        return load_blocked_works(self.corpus_root)


@dataclass
class SourceResult:
    source: str
    action: str
    status: str = "ok"
    discovered: int = 0
    fetched: int = 0
    skipped: int = 0
    errors: int = 0
    rate_limited: bool = False
    message: str = ""
    details: dict = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return self.status in ("error", "partial_error") or (
            self.errors > 0 and not self.rate_limited
        )

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "action": self.action,
            "status": self.status,
            "discovered": self.discovered,
            "new": self.discovered,
            "fetched": self.fetched,
            "skipped": self.skipped,
            "errors": self.errors,
            "rate_limited": self.rate_limited,
            "message": self.message,
            "details": self.details,
        }


def queue_rate_limited(
    state: IngestState,
    urls: list[str],
    *,
    reason: str = "http_429",
    when: str | None = None,
) -> None:
    for url in urls:
        state.add_retry(url, reason=reason, when=when or utc_now_iso())
