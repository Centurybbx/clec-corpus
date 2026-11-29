"""Podcast RSS gap source: fetch feeds and report new ``(feed, guid)`` items."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET

from ..http import FetchError, RateLimitError
from .base import SourceContext, SourceResult, queue_rate_limited

DEFAULT_FEEDS = {
    "clec-main.xml": "https://anchor.fm/s/52db8e34/podcast/rss",
    "clec-rss.xml": "https://media.rss.com/clec/feed.xml",
    "james-talks.xml": "https://anchor.fm/s/115b2b324/podcast/rss",
    "ximalaya-110339131.xml": "https://www.ximalaya.com/album/110339131.xml",
}
CANDIDATE_FILE = "sources/podcast/episode-candidates.jsonl"


def extract_self_link(xml_text: str) -> str:
    for tag in re.findall(r"<atom:link\b[^>]*>", xml_text, flags=re.I):
        if not re.search(r"rel\s*=\s*[\"']self[\"']", tag, flags=re.I):
            continue
        match = re.search(r"href\s*=\s*[\"']([^\"']+)[\"']", tag, flags=re.I)
        if match:
            return match.group(1).strip()
    return ""


def _child_text(item: ET.Element, name: str) -> str:
    for child in item:
        if child.tag.rsplit("}", 1)[-1].lower() != name:
            continue
        value = (child.text or "").strip()
        if value:
            return value
    return ""


def _enclosure_url(item: ET.Element) -> str:
    for child in item:
        if child.tag.rsplit("}", 1)[-1].lower() != "enclosure":
            continue
        value = child.attrib.get("url", "").strip()
        if value:
            return value
    return ""


def parse_rss_items(xml_text: str) -> list[dict]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    items: list[dict] = []
    for item in root.iter():
        if item.tag.rsplit("}", 1)[-1].lower() != "item":
            continue
        guid = _child_text(item, "guid")
        enclosure = _enclosure_url(item)
        if not guid:
            guid = enclosure
        items.append(
            {
                "guid": guid,
                "title": _child_text(item, "title"),
                "published": _child_text(item, "pubdate"),
                "link": _child_text(item, "link"),
                "enclosure_url": enclosure,
            }
        )
    return items


class PodcastSource:
    name = "podcast"

    def __init__(self, context: SourceContext):
        self.context = context
        self.disk = context.disk

    def check(self) -> SourceResult:
        return self._run(pull=False)

    def pull(self) -> SourceResult:
        return self._run(pull=True)

    def _feed_urls(self) -> dict[str, str]:
        feeds: dict[str, str] = {}
        for root in self.disk.roots:
            directory = root / "sources/podcast"
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.xml")):
                if not path.is_file():
                    continue
                name = path.name
                try:
                    xml_text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                href = extract_self_link(xml_text) or DEFAULT_FEEDS.get(name, "")
                if href:
                    feeds[name] = href
        if not feeds and not self.context.feed_config:
            feeds.update(DEFAULT_FEEDS)
        feeds.update(self.context.feed_config)
        return {name: feeds[name] for name in sorted(feeds) if feeds[name]}

    def _known_items(self) -> set[tuple[str, str]]:
        # Read base and snapshot independently: a refreshed feed may have
        # dropped old items, but those items are still already collected.
        known: set[tuple[str, str]] = set()
        for root in self.disk.roots:
            directory = root / "sources/podcast"
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.xml")):
                if not path.is_file():
                    continue
                feed = path.name
                try:
                    xml_text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for item in parse_rss_items(xml_text):
                    guid = str(item.get("guid") or "").strip()
                    if guid:
                        known.add((feed, guid))
        return known

    def _run(self, *, pull: bool) -> SourceResult:
        result = SourceResult(self.name, "pull" if pull else "check")
        known = self._known_items()
        feeds = self._feed_urls()
        candidates: list[dict] = []
        feed_details: dict[str, dict] = {}
        names = list(feeds)
        for position, feed in enumerate(names):
            url = feeds[feed]
            try:
                response = self.context.fetcher.get(url)
            except RateLimitError as exc:
                queue_rate_limited(
                    self.context.state,
                    [feeds[name] for name in names[position:]],
                )
                result.rate_limited = True
                result.status = "rate_limited"
                result.message = str(exc)
                break
            except FetchError as exc:
                result.errors += 1
                result.details.setdefault("errors", []).append(str(exc))
                continue
            items = parse_rss_items(response.text)
            new_items = []
            for item in items:
                guid = str(item.get("guid") or "").strip()
                if not guid or (feed, guid) in known:
                    continue
                new_items.append(item)
            result.discovered += len(new_items)
            result.skipped += max(0, len(items) - len(new_items))
            feed_candidates = [
                {
                    "feed": feed,
                    "guid": item["guid"],
                    "title": item["title"],
                    "published": item["published"],
                    "link": item["link"],
                    "enclosure_url": item["enclosure_url"],
                    "discovered_at": self.context.iso_now(),
                }
                for item in new_items
            ]
            candidates.extend(feed_candidates)
            feed_details[feed] = {
                "url": url,
                "items": len(items),
                "new": len(new_items),
                "feed_file": f"sources/podcast/{feed}",
            }
            if pull:
                # Persist newly discovered candidates BEFORE advancing the feed XML
                # so an interruption never hides unsaved candidates as already known.
                if feed_candidates:
                    self._write_candidates(feed_candidates)
                self.disk.write_bytes(f"sources/podcast/{feed}", response.body)
                result.fetched += 1
            self.context.state.remove_retry(url)

        result.details["feeds"] = feed_details
        if candidates:
            result.details["candidates"] = candidates[:50]
        if pull and not candidates:
            self._write_candidates([])

        if result.rate_limited:
            self.context.state.record_rate_limit(self.name, self.context.iso_now())
        elif result.errors > 0:
            result.status = "partial_error" if result.fetched > 0 else "error"
            result.message = "; ".join(result.details.get("errors", []))
            self.context.state.record_error(self.name, result.message)
        else:
            self.context.state.record_success(self.name, self.context.iso_now())
        return result

    def _write_candidates(self, candidates: list[dict]) -> None:
        merged: dict[tuple[str, str], dict] = {}
        for row in self.disk.iter_jsonl(CANDIDATE_FILE):
            key = (str(row.get("feed") or ""), str(row.get("guid") or ""))
            if all(key):
                merged[key] = row
        for row in candidates:
            merged[(row["feed"], row["guid"])] = row
        payload = "".join(
            json.dumps(merged[key], ensure_ascii=False) + "\n"
            for key in sorted(merged)
        )
        self.disk.write_text(CANDIDATE_FILE, payload)
