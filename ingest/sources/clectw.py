"""Incremental clectw listing and transcript-backfill source."""

from __future__ import annotations

import re
from pathlib import Path

from ..http import FetchError, RateLimitError
from .base import (
    SourceContext,
    SourceResult,
    load_blocked_works,
    queue_rate_limited,
)
from .htmltext import extract_clectw_transcript, extract_main_text

BASE_URL = "https://clectw.com"
BLOCKED_WORKS = load_blocked_works(Path(__file__).resolve().parents[2])
LISTING_TEMPLATE = BASE_URL + "/videos?page={page}"
EPISODE_PREFIX = BASE_URL + "/ep/"
EPISODE_LINK_RE = re.compile(r"https://clectw\.com/ep/[A-Za-z0-9_-]+")
DEFAULT_LISTING_PAGES = 5
DEFAULT_BACKFILL_LIMIT = 10


def episode_id(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1].lower()


class ClectwSource:
    name = "clectw"

    def __init__(self, context: SourceContext):
        self.context = context
        self.disk = context.disk

    # -- public API ------------------------------------------------------

    def check(self) -> SourceResult:
        return self._run(pull=False)

    def pull(self) -> SourceResult:
        return self._run(pull=True)

    # -- implementation --------------------------------------------------

    def _episode_known(self, identifier: str) -> bool:
        # Require the indexed text artifact (written after HTML) so a partial
        # crash between HTML and text writes is repaired on the next run.
        return self.disk.exists(f"web/clectw/text/ep/{identifier}.txt")

    def _refresh_listings(self, result: SourceResult, *, pull: bool) -> tuple[set[str], bool]:
        links: set[str] = set()
        pages = max(0, int(self.context.clectw_pages))
        for page in range(1, pages + 1):
            url = LISTING_TEMPLATE.format(page=page)
            try:
                response = self.context.fetcher.get(url)
            except RateLimitError as exc:
                remaining = [LISTING_TEMPLATE.format(page=n) for n in range(page, pages + 1)]
                queue_rate_limited(self.context.state, remaining)
                result.rate_limited = True
                result.status = "rate_limited"
                result.message = str(exc)
                result.details["listings_refreshed"] = page - 1
                return links, True
            except FetchError as exc:
                result.errors += 1
                result.details.setdefault("errors", []).append(str(exc))
                continue
            raw = response.text
            links.update(EPISODE_LINK_RE.findall(raw))
            if pull:
                self.disk.write_bytes(
                    f"web/clectw/html/listing/{page}.html", response.body
                )
                text = extract_main_text(raw)
                if text:
                    self.disk.write_text(
                        f"web/clectw/text/listing/{page}.txt",
                        f"来源: {url}\n采集时间: {self.context.stamp()}\n\n{text}\n",
                    )
            self.context.state.remove_retry(url)
        result.details["listings_refreshed"] = pages
        return links, False

    def _backfill_candidates(self) -> list[str]:
        summary_files = self.disk.list_relative_files(
            "web/clectw/text/ep", "*.txt"
        )
        transcript_files = self.disk.list_relative_files(
            "web/clectw/transcripts", "*.txt"
        )
        summaries = {Path(relative).stem.lower() for relative in summary_files}
        transcripts = {Path(relative).stem.lower() for relative in transcript_files}
        blocked = set(self.context.blocked_works) | set(BLOCKED_WORKS)
        return sorted(summaries - transcripts - blocked)

    def _run(self, *, pull: bool) -> SourceResult:
        result = SourceResult("clectw", "pull" if pull else "check")
        links, rate_limited = self._refresh_listings(result, pull=pull)
        if rate_limited:
            pending_episodes = {
                url for url in links if not self._episode_known(episode_id(url))
            }
            pending_episodes.update(
                self.context.state.retry_urls(prefix=EPISODE_PREFIX)
            )
            queue_rate_limited(self.context.state, sorted(pending_episodes))
            self.context.state.record_rate_limit(self.name, self.context.iso_now())
            return result

        retry_episodes: list[str] = []
        retry_backfills: list[str] = []
        for url in self.context.state.retry_urls(prefix=EPISODE_PREFIX):
            identifier = episode_id(url)
            has_summary = self.disk.exists(f"web/clectw/text/ep/{identifier}.txt")
            has_transcript = self.disk.exists(
                f"web/clectw/transcripts/{identifier}.txt"
            )
            if has_summary and not has_transcript:
                retry_backfills.append(url)
            elif not self._episode_known(identifier):
                retry_episodes.append(url)
        discovered = {url for url in links if not self._episode_known(episode_id(url))}
        discovered.update(retry_episodes)
        new_urls = sorted(discovered)
        missing = self._backfill_candidates()
        retry_backfill_ids = {episode_id(url) for url in retry_backfills}
        selected = [
            stem
            for stem in self._select_backfill(missing)
            if stem not in retry_backfill_ids
        ]
        result.discovered = len(new_urls)
        result.skipped = max(0, len(links) - len(new_urls))
        result.details.update(
            {
                "new_urls": new_urls[:50],
                "backfill_pending": len(missing),
                "backfill_candidates": selected,
            }
        )

        if not pull:
            if result.errors > 0:
                result.status = "error"
                result.message = "; ".join(result.details.get("errors", []))
                self.context.state.record_error(self.name, result.message)
            else:
                self.context.state.record_success(self.name, self.context.iso_now())
            return result

        pending: list[tuple[str, str]] = [
            ("episode", url) for url in new_urls
        ] + [
            ("backfill", f"{EPISODE_PREFIX}{stem}") for stem in selected
        ] + [("retry_backfill", url) for url in retry_backfills]

        cursor_start = self.context.state.clectw_backfill_cursor
        backfill_processed = 0
        position = 0
        while position < len(pending):
            kind, url = pending[position]
            identifier = episode_id(url)
            try:
                response = self.context.fetcher.get(url)
            except RateLimitError as exc:
                queue_rate_limited(
                    self.context.state, [item[1] for item in pending[position:]]
                )
                result.rate_limited = True
                result.status = "rate_limited"
                result.message = str(exc)
                break
            except FetchError as exc:
                result.errors += 1
                result.details.setdefault("errors", []).append(str(exc))
                position += 1
                if kind == "backfill":
                    backfill_processed += 1
                continue

            try:
                if kind == "episode":
                    text_written, transcript_written = self._write_episode(
                        url, identifier, response.body, response.text
                    )
                    if text_written:
                        result.fetched += 1
                    if transcript_written:
                        result.details["transcripts_fetched"] = (
                            result.details.get("transcripts_fetched", 0) + 1
                        )
                    self.context.state.remove_retry(url)
                else:
                    transcript = extract_clectw_transcript(response.text)
                    if transcript:
                        self.disk.write_text(
                            f"web/clectw/transcripts/{identifier}.txt",
                            transcript + "\n",
                        )
                        result.fetched += 1
                        result.details["transcripts_backfilled"] = (
                            result.details.get("transcripts_backfilled", 0) + 1
                        )
                    else:
                        result.skipped += 1
                    if kind == "backfill":
                        backfill_processed += 1
                    self.context.state.remove_retry(url)
            except (OSError, ValueError) as exc:
                result.errors += 1
                result.details.setdefault("errors", []).append(str(exc))
                if kind == "backfill":
                    backfill_processed += 1
            position += 1

        if missing:
            self.context.state.clectw_backfill_cursor = (
                cursor_start + backfill_processed
            ) % len(missing)
        else:
            self.context.state.clectw_backfill_cursor = 0

        result.details["backfill_processed"] = backfill_processed
        if result.rate_limited:
            self.context.state.record_rate_limit(self.name, self.context.iso_now())
        elif result.errors > 0:
            result.status = "partial_error" if result.fetched > 0 else "error"
            result.message = "; ".join(result.details.get("errors", []))
            self.context.state.record_error(self.name, result.message)
        else:
            self.context.state.record_success(self.name, self.context.iso_now())
        return result

    def _select_backfill(self, missing: list[str]) -> list[str]:
        limit = max(0, int(self.context.backfill_limit))
        if not missing or limit == 0:
            return []
        start = self.context.state.clectw_backfill_cursor % len(missing)
        rotated = missing[start:] + missing[:start]
        return rotated[:limit]

    def _write_episode(
        self,
        url: str,
        identifier: str,
        body: bytes,
        raw: str,
    ) -> tuple[bool, bool]:
        text = extract_main_text(raw)
        if not text:
            raise ValueError(f"main text missing: {url}")
        self.disk.write_bytes(f"web/clectw/html/ep/{identifier}.html", body)
        self.disk.write_text(
            f"web/clectw/text/ep/{identifier}.txt",
            f"来源: {url}\n采集时间: {self.context.stamp()}\n\n{text}\n",
        )
        transcript = extract_clectw_transcript(raw)
        transcript_written = False
        if transcript:
            self.disk.write_text(
                f"web/clectw/transcripts/{identifier}.txt", transcript + "\n"
            )
            transcript_written = True
        return True, transcript_written
