"""Sitemap-driven sources: clec168 and cfnavi."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlparse

from ..http import FetchError, RateLimitError
from .base import SourceContext, SourceResult, queue_rate_limited
from .htmltext import extract_main_text

CLEC168_SITEMAP = "https://clec168.com/sitemap.xml"
CLEC168_SEGMENTS = {"blog", "docs", "database", "video"}
CFNAVI_BASES = ("https://cfnavi.org", "https://cfnavi.com")
CFNAVI_INDEX_NAMES = ("sitemap_index.xml", "sitemap.xml")
CFNAVI_POST_SITEMAP_LIMIT = 3


def parse_loc_urls(xml_text: str) -> list[str]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    urls: list[str] = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "loc":
            continue
        value = (element.text or "").strip()
        if value:
            urls.append(value)
    return urls


def clec168_in_scope(url: str) -> bool:
    parsed = urlparse(url)
    path = parsed.path.strip("/")
    segments = path.split("/")
    if len(segments) < 2:
        return False
    if segments[0] not in CLEC168_SEGMENTS:
        return False
    if "/page/" in url or "/category/" in url:
        return False
    return True


def clec168_paths(url: str) -> tuple[str, str]:
    path = urlparse(url).path.strip("/")
    return f"web/clec168/html/{path}.html", f"web/clec168/text/{path}.txt"


def cfnavi_identifier(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def cfnavi_in_scope(url: str) -> bool:
    return "/cat-clec/" in url


def cfnavi_paths(url: str) -> tuple[str, str]:
    identifier = cfnavi_identifier(url)
    return f"web/cfnavi/html/{identifier}.html", f"web/cfnavi/text/{identifier}.txt"


class Clec168Source:
    name = "clec168"

    def __init__(self, context: SourceContext):
        self.context = context
        self.disk = context.disk

    def check(self) -> SourceResult:
        return self._run(pull=False)

    def pull(self) -> SourceResult:
        return self._run(pull=True)

    def _run(self, *, pull: bool) -> SourceResult:
        result = SourceResult(self.name, "pull" if pull else "check")
        try:
            response = self.context.fetcher.get(CLEC168_SITEMAP)
        except RateLimitError as exc:
            queue_rate_limited(self.context.state, [CLEC168_SITEMAP])
            result.rate_limited = True
            result.status = "rate_limited"
            result.message = str(exc)
            self.context.state.record_rate_limit(self.name, self.context.iso_now())
            return result
        except FetchError as exc:
            result.status = "error"
            result.errors = 1
            result.message = str(exc)
            self.context.state.record_error(self.name, str(exc))
            return result

        if pull:
            self.disk.write_bytes("web/clec168/sitemap.xml", response.body)
        urls = sorted({url for url in parse_loc_urls(response.text) if clec168_in_scope(url)})
        # Require the indexed text artifact (written after HTML) so partial writes repair.
        new_urls = [url for url in urls if not self.disk.exists(clec168_paths(url)[1])]
        result.discovered = len(new_urls)
        result.skipped = max(0, len(urls) - len(new_urls))
        result.details.update({"sitemap_urls": len(urls), "new_urls": new_urls[:50]})

        if not pull:
            self.context.state.record_success(self.name, self.context.iso_now())
            return result

        position = 0
        while position < len(new_urls):
            url = new_urls[position]
            try:
                page = self.context.fetcher.get(url)
            except RateLimitError as exc:
                queue_rate_limited(self.context.state, new_urls[position:])
                result.rate_limited = True
                result.status = "rate_limited"
                result.message = str(exc)
                break
            except FetchError as exc:
                result.errors += 1
                result.details.setdefault("errors", []).append(str(exc))
                position += 1
                continue
            html_rel, text_rel = clec168_paths(url)
            text = extract_main_text(page.text)
            if not text:
                result.errors += 1
                result.details.setdefault("errors", []).append(
                    f"main text missing: {url}"
                )
                position += 1
                continue
            self.disk.write_bytes(html_rel, page.body)
            self.disk.write_text(
                text_rel,
                f"来源: {url}\n采集时间: {self.context.stamp()}\n\n{text}\n",
            )
            result.fetched += 1
            self.context.state.remove_retry(url)
            position += 1

        if result.rate_limited:
            self.context.state.record_rate_limit(self.name, self.context.iso_now())
        elif result.errors > 0:
            result.status = "partial_error" if result.fetched > 0 else "error"
            result.message = "; ".join(result.details.get("errors", []))
            self.context.state.record_error(self.name, result.message)
        else:
            self.context.state.record_success(self.name, self.context.iso_now())
        return result


class CfnaviSource:
    name = "cfnavi"

    def __init__(self, context: SourceContext):
        self.context = context
        self.disk = context.disk

    def check(self) -> SourceResult:
        return self._run(pull=False)

    def pull(self) -> SourceResult:
        return self._run(pull=True)

    def _fetch_sitemap_documents(self) -> list[tuple[str, str]]:
        """Return ``(url, xml)`` pairs, using an index when one exists."""
        for base in CFNAVI_BASES:
            for name in CFNAVI_INDEX_NAMES:
                index_url = f"{base}/{name}"
                try:
                    response = self.context.fetcher.get(index_url)
                except RateLimitError:
                    raise
                except FetchError:
                    continue
                locations = parse_loc_urls(response.text)
                post_sitemaps = [
                    url
                    for url in locations
                    if "post-sitemap" in url and url.endswith(".xml")
                ]
                if post_sitemaps:
                    documents: list[tuple[str, str]] = []
                    for sitemap_url in post_sitemaps:
                        try:
                            sitemap_response = self.context.fetcher.get(sitemap_url)
                        except RateLimitError:
                            raise
                        except FetchError:
                            continue
                        documents.append((sitemap_url, sitemap_response.text))
                    if documents:
                        return documents
                if any(cfnavi_in_scope(url) for url in locations):
                    return [(index_url, response.text)]

        documents = []
        for base in CFNAVI_BASES:
            for number in range(1, CFNAVI_POST_SITEMAP_LIMIT + 1):
                sitemap_url = f"{base}/post-sitemap{number}.xml"
                try:
                    response = self.context.fetcher.get(sitemap_url)
                except RateLimitError:
                    raise
                except FetchError:
                    continue
                documents.append((sitemap_url, response.text))
        if not documents:
            raise FetchError("could not fetch any cfnavi sitemap")
        return documents

    def _run(self, *, pull: bool) -> SourceResult:
        result = SourceResult(self.name, "pull" if pull else "check")
        try:
            documents = self._fetch_sitemap_documents()
        except RateLimitError as exc:
            if exc.url:
                queue_rate_limited(self.context.state, [exc.url])
            result.rate_limited = True
            result.status = "rate_limited"
            result.message = str(exc)
            self.context.state.record_rate_limit(self.name, self.context.iso_now())
            return result
        except FetchError as exc:
            result.status = "error"
            result.errors = 1
            result.message = str(exc)
            self.context.state.record_error(self.name, str(exc))
            return result

        urls: set[str] = set()
        for sitemap_url, xml in documents:
            urls.update(url for url in parse_loc_urls(xml) if cfnavi_in_scope(url))
            if pull:
                filename = Path(urlparse(sitemap_url).path).name
                self.disk.write_text(f"web/cfnavi/{filename}", xml)
        ordered = sorted(urls)
        # Require the indexed text artifact (written last) so partial writes repair.
        new_urls = [url for url in ordered if not self.disk.exists(cfnavi_paths(url)[1])]
        result.discovered = len(new_urls)
        result.skipped = max(0, len(ordered) - len(new_urls))
        result.details.update(
            {
                "sitemaps": [url for url, _xml in documents],
                "sitemap_urls": len(ordered),
                "new_urls": new_urls[:50],
            }
        )

        if not pull:
            self.context.state.record_success(self.name, self.context.iso_now())
            return result

        position = 0
        while position < len(new_urls):
            url = new_urls[position]
            try:
                page = self.context.fetcher.get(url)
            except RateLimitError as exc:
                queue_rate_limited(self.context.state, new_urls[position:])
                result.rate_limited = True
                result.status = "rate_limited"
                result.message = str(exc)
                break
            except FetchError as exc:
                result.errors += 1
                result.details.setdefault("errors", []).append(str(exc))
                position += 1
                continue
            html_rel, text_rel = cfnavi_paths(url)
            text = extract_main_text(page.text)
            if not text:
                result.errors += 1
                result.details.setdefault("errors", []).append(
                    f"main text missing: {url}"
                )
                position += 1
                continue
            self.disk.write_bytes(html_rel, page.body)
            self.disk.append_jsonl(
                "web/cfnavi/manifest.jsonl",
                [
                    {
                        "url": url,
                        "status": "ok",
                        "html": html_rel,
                        "text": text_rel,
                        "characters": len(text),
                    }
                ],
            )
            # Write text last so its existence certifies HTML + manifest succeeded.
            self.disk.write_text(text_rel, f"来源: {url}\n\n{text}\n")
            result.fetched += 1
            self.context.state.remove_retry(url)
            position += 1

        if result.rate_limited:
            self.context.state.record_rate_limit(self.name, self.context.iso_now())
        elif result.errors > 0:
            result.status = "partial_error" if result.fetched > 0 else "error"
            result.message = "; ".join(result.details.get("errors", []))
            self.context.state.record_error(self.name, result.message)
        else:
            self.context.state.record_success(self.name, self.context.iso_now())
        return result
