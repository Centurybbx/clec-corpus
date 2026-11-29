"""HTML extraction matching ``collection/tools/collect_*.py`` formats."""

from __future__ import annotations

import html as html_module
import re
from html.parser import HTMLParser

TRANSCRIPT_PATTERNS = (
    re.compile(
        r"完整逐字稿.*?<p[^>]*class=\"[^\"]*whitespace-pre-line[^\"]*\"[^>]*>(.*?)</p>",
        re.S | re.I,
    ),
    re.compile(
        r"完整逐字稿.*?<p[^>]*whitespace-pre-line[^>]*>(.*?)</p>",
        re.S | re.I,
    ),
)


class MainTextExtractor(HTMLParser):
    """Extract visible text from the page ``<main>`` element."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.main = False
        self.skip = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "main":
            self.main = True
        if self.main and tag in ("script", "style", "nav", "button", "svg"):
            self.skip += 1
        if (
            self.main
            and not self.skip
            and tag in ("p", "div", "section", "article", "h1", "h2", "h3", "h4", "li", "br", "tr")
        ):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self.main and self.skip and tag in ("script", "style", "nav", "button", "svg"):
            self.skip -= 1
        if tag == "main":
            self.main = False

    def handle_data(self, data: str) -> None:
        if self.main and not self.skip and data.strip():
            self.parts.append(data.strip() + " ")


def extract_main_text(raw_html: str) -> str:
    parser = MainTextExtractor()
    parser.feed(raw_html)
    return "\n".join(
        line.strip() for line in "".join(parser.parts).splitlines() if line.strip()
    )


def extract_title(raw_html: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.S | re.I)
    if not match:
        return ""
    return re.sub(r"\s+", " ", html_module.unescape(match.group(1))).strip()


def _clean_fragment(fragment: str) -> str:
    fragment = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.I)
    fragment = re.sub(r"</p\s*>", "\n", fragment, flags=re.I)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    text = html_module.unescape(fragment)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def extract_clectw_transcript(raw_html: str, *, minimum: int = 80) -> str:
    """Return the transcript body embedded in a clectw episode page."""
    for pattern in TRANSCRIPT_PATTERNS:
        for match in pattern.finditer(raw_html):
            text = _clean_fragment(match.group(1))
            if len(text) >= minimum:
                return text
    return ""
