"""CLEC corpus ETL entry point.

Usage:
    python3 -m etl.build_corpus \
        --source-dir /Users/century/Vibing/clec/collection \
        --out-dir dist

The collection directory is only ever opened for reading.  Raw text is never
copied into this repository; all output goes to the gitignored ``dist/``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator
from urllib.parse import quote, urlparse

from . import chunk, clean, dedup, hallucination, schema

BLOCKED_WORKS = ("ep-00176", "ep-00260", "ep-00295")
DEFAULT_BLOCKED_WORKS = BLOCKED_WORKS
KIND_QUALITY = {"doc": 1, "transcript": 2, "qa": 2, "summary": 3}
KIND_ORDER = ("doc", "transcript", "qa", "summary")
PACK_VERSION_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\.(\d+))?$")

KNOWN_GAPS = [
    "ep-00176 / ep-00260 / ep-00295 因严重语音转写幻觉已隔离剔除，请回看原片。",
    "自动逐字稿与网页摘要均未经逐字人工校对，关键数字与观点请回溯原始出处。",
    "sources/podcast 仅用于补全节目日期与链接元数据，未作为正文入库。",
]

SOURCE_LABELS = {
    "drive_text": "Drive 正文文档",
    "local_text": "本地讲义/电子表格",
    "clec_md": "clec-md 知识库与文章",
    "drive_transcripts": "Drive SRT 逐字稿",
    "clectw_transcripts": "clectw 逐字稿",
    "clectw_summaries": "clectw 节目摘要",
    "asr_transcripts": "本地 ASR / Podcast 逐字稿",
    "cfnavi": "cfnavi 摘要",
    "clec168_blog": "clec168 博客",
    "clec168_docs": "clec168 书籍/文档",
    "clec168_presentations": "clec168 简报",
}


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def resolve_pack_version(
    pack_version: str | None = None,
    previous_meta: dict | None = None,
    today: date | None = None,
) -> str:
    """Return a release-unique ``pack_version``.

    Explicit versions are validated and may never repeat the previous pack.
    Otherwise a ``YYYY-MM-DD.N`` counter is derived from the previous pack;
    the first pack of a day is ``.1`` and later packs increment the counter.
    """
    previous_version = str((previous_meta or {}).get("pack_version") or "").strip()
    if pack_version is not None:
        candidate = str(pack_version).strip()
        if not candidate:
            raise ValueError("pack_version must not be empty")
        if previous_version and previous_version == candidate:
            raise ValueError(
                f"pack_version {candidate!r} was already used by the previous pack"
            )
        return candidate

    if today is None:
        day = date.today().isoformat()
    elif isinstance(today, datetime):
        day = today.date().isoformat()
    elif isinstance(today, date):
        day = today.isoformat()
    else:
        day = str(today).strip()
    match = PACK_VERSION_RE.match(previous_version)
    if match and match.group(1) == day:
        counter = int(match.group(2)) if match.group(2) else 1
        return f"{day}.{counter + 1}"
    return f"{day}.1"


def safe_slug(value: str, limit: int = 80) -> str:
    value = clean.normalize_title(value)
    value = re.sub(r"[^0-9A-Za-z\u3400-\u9fff]+", "-", value).strip("-").lower()
    return value[:limit] or hashlib.sha1(value.encode("utf-8")).hexdigest()[:10]


def short_hash(value: str, length: int = 8) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:length]


def relpath(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


class SourceView:
    """Read-only union of the base collection and writable overlay snapshots.

    Every file is addressed by the same relative path under each root.  Later
    roots override earlier ones, which lets ``collection/`` stay immutable
    while ``snapshots/`` supplies refreshed and newly collected files.
    """

    def __init__(self, source_dir: Path, overlay_dirs: Iterable[Path] = ()):
        self.source_dir = Path(source_dir).resolve()
        if overlay_dirs is None:
            overlay_dirs = ()
        if isinstance(overlay_dirs, (str, Path)):
            overlay_dirs = [overlay_dirs]
        self.overlay_dirs = [Path(path).resolve() for path in overlay_dirs]
        self.roots = [self.source_dir, *self.overlay_dirs]

    def __iter__(self) -> Iterator[Path]:
        return iter(self.roots)

    def root_for(self, path: Path) -> Path:
        candidates = []
        for root in self.roots:
            try:
                path.relative_to(root)
            except ValueError:
                continue
            candidates.append(root)
        if not candidates:
            return self.source_dir
        # The most specific root wins when snapshots live inside the repo.
        return max(candidates, key=lambda root: len(root.parts))

    def relative(self, path: Path) -> str:
        return relpath(path, self.root_for(path))

    def resolve(self, relative: str | Path) -> Path | None:
        relative_path = str(relative).replace("\\", "/")
        for root in reversed(self.roots):
            candidate = root / relative_path
            if candidate.is_file():
                return candidate
        return None

    def resolve_dir(self, relative: str | Path) -> Path | None:
        relative_path = str(relative).replace("\\", "/")
        for root in reversed(self.roots):
            candidate = root / relative_path
            if candidate.is_dir():
                return candidate
        return None

    def exists(self, relative: str | Path) -> bool:
        relative_path = str(relative).replace("\\", "/")
        return any((root / relative_path).is_file() for root in self.roots)

    def list_files(
        self,
        relative_dir: str | Path,
        pattern: str = "*",
        *,
        recursive: bool = False,
    ) -> list[Path]:
        directory_rel = str(relative_dir).replace("\\", "/")
        merged: dict[str, Path] = {}
        for root in self.roots:
            directory = root / directory_rel
            if not directory.is_dir():
                continue
            iterator = directory.rglob(pattern) if recursive else directory.glob(pattern)
            for child in iterator:
                if not child.is_file():
                    continue
                merged[child.relative_to(root).as_posix()] = child
        return [merged[key] for key in sorted(merged)]

    def list_dirs(self, relative_dir: str | Path, *, recursive: bool = False) -> list[Path]:
        directory_rel = str(relative_dir).replace("\\", "/")
        merged: dict[str, Path] = {}
        for root in self.roots:
            directory = root / directory_rel
            if not directory.is_dir():
                continue
            iterator = directory.rglob("*") if recursive else directory.iterdir()
            for child in iterator:
                if not child.is_dir():
                    continue
                merged[child.relative_to(root).as_posix()] = child
        return [merged[key] for key in sorted(merged)]

    def iter_jsonl(self, relative: str | Path) -> Iterator[dict]:
        """Yield rows from the base file first, then from each overlay."""
        relative_path = str(relative).replace("\\", "/")
        for root in self.roots:
            path = root / relative_path
            if not path.is_file():
                continue
            for line in read_text(path).splitlines():
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    yield row


CLEC_MD_BASE = "https://fraserlai.github.io/clec-md"


def valid_http_url(value: object) -> str:
    """Return *value* only when it is a usable absolute HTTP(S) URL."""
    text = str(value or "").strip().strip("'\"")
    if not text:
        return ""
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return text


def astro_slug(value: object) -> str:
    """Reproduce the slug Astro's glob loader generates (github-slugger).

    Astro lowercases content IDs, removes punctuation, and turns literal
    spaces into hyphens.  Unicode letters (including CJK) and existing
    hyphens/underscores are preserved.  This matches every live clec-md
    knowledge and post route in ``sitemap-0.xml``.
    """
    text = str(value or "").lower()
    text = re.sub(r"[^\w\- ]+", "", text, flags=re.UNICODE)
    return text.replace(" ", "-")


def clec_md_knowledge_url(lang: str, category: str, slug: str) -> str:
    """Canonical live URL for a clec-md knowledge page."""
    prefix = "en/" if lang == "en" else ""
    category_segment = quote(astro_slug(category), safe="")
    slug_segment = quote(astro_slug(slug), safe="")
    return f"{CLEC_MD_BASE}/{prefix}{category_segment}/{slug_segment}/"


def clec_md_post_url(relative_path: str | Path) -> str:
    """Canonical live URL for a clec-md post.

    The ``posts/[...slug]`` route passes the content entry ID straight through,
    so nested archive folders stay in the URL.
    """
    text = str(relative_path).replace("\\", "/").strip("/")
    if text.endswith(".md"):
        text = text[:-3]
    segments = [
        quote(astro_slug(part), safe="")
        for part in text.split("/")
        if part
    ]
    return f"{CLEC_MD_BASE}/posts/{'/'.join(segments)}/"


def resolve_podcast_origin(meta: dict, podcast_meta: dict[str, dict]) -> str:
    """Pick the best provenance URL for an ASR transcript.

    A human-browsable episode page wins over the raw media enclosure.  Feed
    filenames such as ``ximalaya-110339131.xml`` are deliberately rejected.
    """
    guid = str(meta.get("source_guid", "")).strip()
    entry = podcast_meta.get(guid, {})
    candidates = (
        entry.get("link"),
        meta.get("source"),
        meta.get("media_url"),
        entry.get("enclosure"),
    )
    for candidate in candidates:
        url = valid_http_url(candidate)
        if url:
            return url
    return ""


def is_blocked(work_id: str) -> bool:
    return (work_id or "").lower() in BLOCKED_WORKS


def doc_priority(source_type: str) -> int:
    return {
        "drive_transcripts": 100,
        "asr_transcripts": 80,
        "drive_text": 70,
        "local_text": 65,
        "clectw_summaries": 60,
        "clec_md": 60,
        "clec168_blog": 60,
        "clec168_docs": 60,
        "clec168_presentations": 60,
        "clectw_transcripts": 55,
        "cfnavi": 55,
    }.get(source_type, 50)


def make_doc(
    *,
    work_id: str,
    source_id: str,
    title: str,
    kind: str,
    text: str,
    source_type: str,
    source_path: Path,
    source_dir: Path | SourceView,
    date_value: str | None = None,
    heading: str = "",
    origin_url: str = "",
    cues: list | None = None,
    rules: list[str] | None = None,
    raw_before: str = "",
    priority: int | None = None,
) -> dict:
    normalized_date = clean.normalize_date(date_value)
    capture_date = clean.capture_date_from_text(raw_before)
    if normalized_date and capture_date and normalized_date == capture_date:
        normalized_date = None
    return {
        "work_id": work_id,
        "source_id": source_id,
        "title": title or work_id,
        "kind": kind,
        "quality": KIND_QUALITY[kind],
        "date": normalized_date,
        "text": text,
        "heading": heading or "",
        "start_sec": None,
        "end_sec": None,
        "cues": cues,
        "origin_url": origin_url or "",
        "source_type": source_type,
        "source_path": (
            source_dir.relative(source_path)
            if isinstance(source_dir, SourceView)
            else relpath(source_path, source_dir)
        ),
        "priority": priority if priority is not None else doc_priority(source_type),
        "rules": list(dict.fromkeys(rules or [])),
        "raw_before": raw_before,
    }


# ---------------------------------------------------------------------------
# Source policy
# ---------------------------------------------------------------------------

def load_policy() -> dict:
    path = Path(__file__).resolve().parent.parent / "config/source_policy.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


_SOURCE_POLICY = load_policy()
BLOCKED_WORKS = tuple(
    (_SOURCE_POLICY.get("sources") or {})
    .get("quarantine", {})
    .get("blocked_works")
    or DEFAULT_BLOCKED_WORKS
)


# ---------------------------------------------------------------------------
# clectw registry
# ---------------------------------------------------------------------------

class ClectwIndex:
    def __init__(self, root: Path | SourceView):
        self.view = root if isinstance(root, SourceView) else SourceView(root)
        self.root = self.view.source_dir
        # Kept for callers that used the pre-overlay attributes.
        self.text_dir = self.root / "web/clectw/text/ep"
        self.transcript_dir = self.root / "web/clectw/transcripts"
        self.meta: dict[str, dict] = {}
        self.stems: set[str] = set()
        self.transcript_texts: dict[str, str] = {}
        self._shingles: dict[str, set[int]] | None = None
        self._scan()

    def _scan(self) -> None:
        for path in self.view.list_files("web/clectw/text/ep", "*.txt"):
            stem = path.stem.lower()
            self.stems.add(stem)
            raw = read_text(path)
            header = clean.parse_clectw_header(raw)
            header["origin_url"] = f"https://clectw.com/ep/{stem}"
            self.meta[stem] = header
        for path in self.view.list_files("web/clectw/transcripts", "*.txt"):
            stem = path.stem.lower()
            self.stems.add(stem)
            self.transcript_texts[stem] = read_text(path)

    @property
    def shingles(self) -> dict[str, set[int]]:
        if self._shingles is None:
            self._shingles = {
                stem: dedup.shingles(text)
                for stem, text in self.transcript_texts.items()
                if not is_blocked(stem)
            }
        return self._shingles

    def title_for(self, stem: str) -> str:
        meta = self.meta.get(stem, {})
        return meta.get("title") or stem

    def date_for(self, stem: str) -> str | None:
        meta = self.meta.get(stem, {})
        return meta.get("date")

    def duration_for(self, stem: str) -> int | None:
        meta = self.meta.get(stem, {})
        return meta.get("duration_sec")

    def origin_for(self, stem: str) -> str:
        meta = self.meta.get(stem, {})
        return meta.get("origin_url", f"https://clectw.com/ep/{stem}")


NUMBER_TOKEN = re.compile(r"(?<!\d)(\d{4,6})([A-Za-z])?(?!\d)")
EXPLICIT_NUMBER_PATTERNS = (
    re.compile(r"【\s*(\d{4,6})([A-Za-z])?\s*】"),
    re.compile(r"[（(]\s*(\d{4,6})([A-Za-z])?\s*[）)]"),
    re.compile(r"(?i)(?:第|ep|集)\s*(\d{4,6})([A-Za-z])?"),
    re.compile(r"(?:^|[\s，,。；;])(\d{4,6})([A-Za-z])?(?=[\s【（(『「，,。；;]|$)"),
)


def _is_year(number: str) -> bool:
    return len(number) == 4 and 1990 <= int(number) <= 2035


def _identifier(number: str, suffix: str = "") -> str:
    if len(number) == 4:
        number = number.zfill(5)
    return number + (suffix or "").lower()


def _work_hints(text: str) -> list[str]:
    lower = text.lower()
    hints: list[str] = []
    if "短篇" in text or "短片" in text or "short" in lower:
        hints.append("short")
    if "漫談" in text or "漫谈" in text or "talk" in lower:
        hints.append("talk")
    if "緣起" in text or "缘起" in text:
        hints.append("origin")
    if "閒聊" in text or "闲聊" in text or "chat" in lower:
        hints.append("chat")
    if "專題" in text or "专题" in text or "special" in lower:
        hints.append("special")
    hints.append("ep")
    return hints


def _stem_candidates(stem_set: set[str], identifier: str) -> list[str]:
    """Match ``-<id>`` and split-episode suffixes such as ``ep-00480a``."""
    escaped = re.escape(identifier.lower())
    pattern = re.compile(rf"-{escaped}[a-z]?$")
    return sorted(stem for stem in stem_set if pattern.search(stem.lower()))


def infer_work_id(
    title: str,
    *,
    stem_set: set[str],
    fallback: str,
    allow_unique_fallback: bool = True,
) -> str:
    """Map a document title to a clectw work stem when possible.

    Four-digit years (1990-2035) are never treated as episode numbers.  A bare
    number is only turned into ``ep-xxxxx`` when the title has explicit episode
    context (``【00694】``, ``第 123 集``, ``EP123``, a leading ID column, or a
    parenthesised number).  Otherwise the caller's stable fallback ID wins.
    """
    text = clean.normalize_title(title)
    lower = text.lower()

    identifiers: list[str] = []
    for match in NUMBER_TOKEN.finditer(text):
        number, suffix = match.group(1), (match.group(2) or "")
        if _is_year(number):
            continue
        identifier = _identifier(number, suffix)
        if identifier not in identifiers:
            identifiers.append(identifier)

    hints = _work_hints(text)
    for identifier in identifiers:
        for hint in hints:
            candidate = f"{hint}-{identifier}"
            if candidate in stem_set:
                return candidate
        candidates = _stem_candidates(stem_set, identifier)
        if len(candidates) == 1 and allow_unique_fallback:
            return candidates[0]

    if ("貼文" in text or "post" in lower) and identifiers:
        return f"post-{identifiers[0]}"

    for pattern in EXPLICIT_NUMBER_PATTERNS:
        for match in pattern.finditer(text):
            number, suffix = match.group(1), (match.group(2) or "")
            if _is_year(number):
                continue
            identifier = _identifier(number, suffix)
            for hint in hints:
                candidate = f"{hint}-{identifier}"
                if candidate in stem_set:
                    return candidate
            return f"ep-{identifier}"

    return fallback


def best_match(
    query_grams: set[int],
    candidates: dict[str, set[int]],
    *,
    minimum: float = 0.08,
) -> tuple[str | None, float]:
    best_stem = None
    best_score = 0.0
    for stem, grams in candidates.items():
        if not grams:
            continue
        score = len(query_grams & grams) / max(1, len(query_grams | grams))
        if score > best_score:
            best_stem, best_score = stem, score
    if best_score < minimum:
        return None, best_score
    return best_stem, best_score


# ---------------------------------------------------------------------------
# Source readers
# ---------------------------------------------------------------------------

class Builder:
    def __init__(self, source_dir: Path, overlay_dirs: Iterable[Path] = ()):
        self.view = SourceView(source_dir, overlay_dirs)
        self.root = self.view.source_dir
        self.overlay_dirs = list(self.view.overlay_dirs)
        self.docs: list[dict] = []
        self.stats: dict[str, dict] = defaultdict(
            lambda: {
                "files": 0,
                "raw_chars": 0,
                "docs_before_dedup": 0,
                "docs_after_dedup": 0,
                "skipped": 0,
                "passages": 0,
                "passage_chars": 0,
            }
        )
        self.skipped_blocked = 0
        self.superseded_versions = 0
        self.template_examples: list[dict] = []
        self.clectw = ClectwIndex(self.view)
        self.policy = load_policy()
        self.podcast_meta = self._load_podcast_metadata()

    def enabled(self, source_key: str) -> bool:
        source = (self.policy.get("sources") or {}).get(source_key, {})
        return bool(source.get("enabled", True))

    # -- helpers ---------------------------------------------------------

    def add(self, doc: dict, *, raw_chars: int = 0) -> None:
        source_type = doc["source_type"]
        stats = self.stats[source_type]
        stats["files"] += 1
        stats["raw_chars"] += raw_chars
        if is_blocked(doc["work_id"]):
            self.skipped_blocked += 1
            stats["skipped"] += 1
            return
        if not doc["text"] and not doc.get("cues"):
            stats["skipped"] += 1
            return
        if doc["text"] and len(doc["text"]) < 40 and not doc.get("cues"):
            stats["skipped"] += 1
            return
        self.docs.append(doc)
        stats["docs_before_dedup"] += 1

    def skip(self, source_type: str, *, raw_chars: int = 0, blocked: bool = False) -> None:
        stats = self.stats[source_type]
        stats["files"] += 1
        stats["raw_chars"] += raw_chars
        stats["skipped"] += 1
        if blocked:
            self.skipped_blocked += 1

    def collect_example(self, doc: dict) -> None:
        if not doc.get("rules") or not doc.get("raw_before"):
            return
        after = doc.get("text", "")
        before = doc.get("raw_before", "")
        # Only keep examples where the rule actually changed the text.
        if before.strip() == after.strip():
            return
        key = tuple(doc["rules"])
        if any(tuple(item["rules"]) == key for item in self.template_examples):
            return
        self.template_examples.append(
            {
                "source_path": doc["source_path"],
                "source_type": doc["source_type"],
                "rules": doc["rules"],
                "before": before[:700],
                "after": after[:700],
            }
        )

    # -- clectw ----------------------------------------------------------

    def read_clectw_summaries(self) -> None:
        for path in self.view.list_files("web/clectw/text/ep", "*.txt"):
            stem = path.stem.lower()
            raw = read_text(path)
            if is_blocked(stem):
                self.skip("clectw_summaries", raw_chars=len(raw), blocked=True)
                continue
            page = clean.clean_clectw_summary(raw)
            if not page.summary or len(page.summary) < 80:
                self.skip("clectw_summaries", raw_chars=len(raw))
                continue
            title = page.title or self.clectw.title_for(stem)
            doc = make_doc(
                work_id=stem,
                source_id=f"clectw_sum_{stem}",
                title=title,
                kind="summary",
                text=page.summary,
                source_type="clectw_summaries",
                source_path=path,
                source_dir=self.view,
                date_value=page.date,
                origin_url=f"https://clectw.com/ep/{stem}",
                rules=page.rules,
                raw_before=raw,
            )
            self.collect_example(doc)
            self.add(doc, raw_chars=len(raw))

    def read_clectw_transcripts(self) -> None:
        for path in self.view.list_files("web/clectw/transcripts", "*.txt"):
            stem = path.stem.lower()
            raw = read_text(path)
            if is_blocked(stem):
                self.skip("clectw_transcripts", raw_chars=len(raw), blocked=True)
                continue
            cleaned = clean.clean_clectw_transcript(raw)
            if len(cleaned.text) < 80:
                self.skip("clectw_transcripts", raw_chars=len(raw))
                continue
            doc = make_doc(
                work_id=stem,
                source_id=f"clectw_tr_{stem}",
                title=self.clectw.title_for(stem),
                kind="transcript",
                text=cleaned.text,
                source_type="clectw_transcripts",
                source_path=path,
                source_dir=self.view,
                date_value=self.clectw.date_for(stem),
                origin_url=f"https://clectw.com/ep/{stem}",
                rules=cleaned.rules,
                raw_before=raw,
            )
            self.collect_example(doc)
            self.add(doc, raw_chars=len(raw))

    # -- Drive text ------------------------------------------------------

    def read_drive_text(self) -> None:
        for path in self.view.list_files("sources/drive/text", "*.txt"):
            raw = read_text(path)
            cleaned = clean.clean_drive_document(raw)
            title = cleaned.meta.get("title") or path.stem
            origin_match = re.search(r"(?m)^\s*来源\s*:\s*(https?://\S+)", raw)
            origin_url = origin_match.group(1) if origin_match else ""
            cues = chunk.parse_cue_markdown(cleaned.text)
            text = "".join(cue.text for cue in cues) if cues else cleaned.text
            fallback = f"drive-doc-{short_hash(path.stem)}"
            identity = clean.book_identity(title) or clean.book_identity(path.name)
            if identity:
                group, version, _language = identity
                work_id = f"book-{group}"
            else:
                group, version = "", ()
                work_id = infer_work_id(
                    title, stem_set=self.clectw.stems, fallback=fallback
                )
            doc = make_doc(
                work_id=work_id,
                source_id=f"drive_doc_{safe_slug(path.stem)}",
                title=title,
                kind="doc",
                text=text,
                source_type="drive_text",
                source_path=path,
                source_dir=self.view,
                date_value=clean.first_date(title),
                origin_url=origin_url,
                cues=cues or None,
                rules=cleaned.rules,
                raw_before=raw,
            )
            if group:
                doc["book_group"] = group
                doc["book_version"] = version
            self.collect_example(doc)
            self.add(doc, raw_chars=len(raw))

    # -- local text ------------------------------------------------------

    def read_local_text(self) -> None:
        origin_map: dict[str, str] = {}
        origin_file = self.view.resolve("text/local/origin-map.json")
        if origin_file is not None:
            try:
                payload = json.loads(read_text(origin_file))
            except json.JSONDecodeError:
                payload = {}
            if isinstance(payload, dict):
                origin_map = {
                    str(key): str(value)
                    for key, value in payload.items()
                    if isinstance(value, str) and value.strip()
                }
        for path in self.view.list_files("text/local", "*.txt", recursive=True):
            raw = read_text(path)
            is_spreadsheet = path.name.lower().endswith((".xlsx.txt", ".xls.txt"))
            scenario_match = re.search(r"\((\d{1,3})%\)", path.name)
            scenario = f"{scenario_match.group(1)}%" if scenario_match else ""
            if is_spreadsheet:
                cleaned = clean.clean_spreadsheet(raw, scenario=scenario)
            else:
                cleaned = clean.clean_local_document(raw)
            title = clean.normalize_title(path.name)
            title = re.sub(r"\.(?:pdf|docx?|pptx?|xlsx?|epub)\.txt$", "", title, flags=re.I)
            title = clean.normalize_title(title)
            fallback = f"local-{short_hash(path.name)}"
            identity = clean.book_identity(title) or clean.book_identity(path.name)
            if identity:
                group, version, _language = identity
                work_id = f"book-{group}"
            else:
                group, version = "", ()
                work_id = infer_work_id(
                    title, stem_set=self.clectw.stems, fallback=fallback
                )
            origin_url = origin_map.get(self.view.relative(path), "")
            doc = make_doc(
                work_id=work_id,
                source_id=f"local_{safe_slug(path.parent.name)}_{safe_slug(path.stem)}",
                title=title,
                kind="doc",
                text=cleaned.text,
                source_type="local_text",
                source_path=path,
                source_dir=self.view,
                date_value=clean.first_date(title),
                origin_url=origin_url,
                rules=cleaned.rules,
                raw_before=raw,
            )
            if scenario:
                doc["scenario"] = scenario
            if group:
                doc["book_group"] = group
                doc["book_version"] = version
            self.collect_example(doc)
            self.add(doc, raw_chars=len(raw))

    # -- clec-md ---------------------------------------------------------

    def _clec_md_files(self, relative_dir: str) -> list[Path]:
        """Enumerate clec-md markdown files, honoring full-mirror snapshots.

        When an overlay contains a complete ``sources/clec-md`` git checkout,
        it supersedes the base checkout so upstream deletions and renames do
        not resurface stale base documents.  Partial overlays without ``.git``
        still union normally on top of the base.
        """
        for overlay in reversed(self.view.overlay_dirs):
            mirror_root = overlay / "sources/clec-md"
            if (mirror_root / ".git").exists():
                directory = overlay / relative_dir
                if not directory.is_dir():
                    return []
                return sorted(path for path in directory.rglob("*.md") if path.is_file())
        return self.view.list_files(relative_dir, "*.md", recursive=True)

    def read_clec_md(self) -> None:
        knowledge_prefix = "sources/clec-md/knowledge"
        for path in self._clec_md_files(knowledge_prefix):
            raw = read_text(path)
            front, body = parse_frontmatter(raw)
            cleaned = clean.clean_markdown(body)
            category = str(front.get("category", "")).strip().strip("'\"")
            relative_parts = (
                Path(self.view.relative(path)).relative_to(knowledge_prefix).parts
            )
            lang = "en" if relative_parts and relative_parts[0] == "en" else "zh"
            kind = "qa" if category == "qa" else "summary"
            title = clean.normalize_title(str(front.get("title", path.stem)))
            slug = safe_slug(path.stem)
            work_id = f"kb-{lang}-{safe_slug(category or 'general')}-{slug}"
            origin_url = valid_http_url(front.get("sourceUrl"))
            if not origin_url:
                # The Astro route is /<folder>/<id-slug>/ (or /en/<folder>/...);
                # use the containing folder when frontmatter omits the category.
                category_segment = relative_parts[-2] if len(relative_parts) > 1 else category
                origin_url = clec_md_knowledge_url(lang, category_segment, path.stem)
            doc = make_doc(
                work_id=work_id,
                source_id=f"cmd_kb_{lang}_{safe_slug(category or 'general')}_{slug}",
                title=title,
                kind=kind,
                text=cleaned.text,
                source_type="clec_md",
                source_path=path,
                source_dir=self.view,
                date_value=front.get("date"),
                origin_url=origin_url,
                rules=cleaned.rules,
                raw_before=raw,
            )
            self.collect_example(doc)
            self.add(doc, raw_chars=len(raw))

        posts_prefix = "sources/clec-md/posts"
        for path in self._clec_md_files(posts_prefix):
            raw = read_text(path)
            front, body = parse_frontmatter(raw)
            cleaned = clean.clean_markdown(body)
            title = clean.normalize_title(str(front.get("title", path.stem)))
            slug = safe_slug(path.stem)
            identifier = re.search(r"(?<!\d)(\d{1,4})(?![0-9])", path.stem)
            work_id = f"post-{slug}"
            origin_url = valid_http_url(front.get("sourceUrl"))
            if not origin_url:
                origin_url = clec_md_post_url(
                    Path(self.view.relative(path)).relative_to(posts_prefix)
                )
            doc = make_doc(
                work_id=work_id,
                source_id=f"cmd_post_{slug}",
                title=title,
                kind="doc",
                text=cleaned.text,
                source_type="clec_md",
                source_path=path,
                source_dir=self.view,
                date_value=front.get("date"),
                origin_url=origin_url,
                rules=cleaned.rules,
                raw_before=raw,
            )
            self.collect_example(doc)
            self.add(doc, raw_chars=len(raw))

    # -- Drive transcripts ----------------------------------------------

    def read_drive_transcripts(self) -> None:
        groups: dict[str, dict[str, Path]] = defaultdict(dict)
        for path in self.view.list_files("sources/drive/archive-transcripts", "*"):
            match = re.match(r"^(\d{5})-(0[123])\.(srt|str|txt|md)$", path.name, re.I)
            if not match:
                continue
            groups[match.group(1)][match.group(3).lower()] = path
        for group, files in sorted(groups.items()):
            md_path = files.get("md")
            raw_md = read_text(md_path) if md_path else ""
            title, date_value = parse_drive_md(raw_md, group)
            srt_path = files.get("srt") or files.get("str")
            raw_srt = read_text(srt_path) if srt_path else ""
            cues = chunk.parse_srt(raw_srt) if raw_srt.strip() else []
            if not srt_path or not cues:
                self.skip("drive_transcripts", raw_chars=len(raw_srt))
                continue
            text = "".join(cue.text for cue in cues)
            inferred = infer_work_id(
                title, stem_set=self.clectw.stems, fallback=f"drive-{group}",
                allow_unique_fallback=False,
            )
            if is_blocked(inferred):
                self.skip("drive_transcripts", raw_chars=len(raw_srt), blocked=True)
                continue
            work_id = self.map_drive_work(
                group, title, text, inferred, duration=cues[-1].end
            )
            if is_blocked(work_id):
                self.skip("drive_transcripts", raw_chars=len(raw_srt), blocked=True)
                continue
            doc = make_doc(
                work_id=work_id,
                source_id=f"drive_srt_{group}",
                title=title or work_id,
                kind="transcript",
                text=text,
                source_type="drive_transcripts",
                source_path=srt_path,
                source_dir=self.view,
                date_value=date_value,
                origin_url=f"https://clectw.com/ep/{work_id}" if work_id.startswith(("ep-", "short-", "talk-", "origin-", "chat-")) else "",
                cues=cues,
                rules=[],
                raw_before=raw_srt,
            )
            self.add(doc, raw_chars=len(raw_srt))

    def map_drive_work(
        self,
        group: str,
        title: str,
        text: str,
        inferred: str,
        *,
        duration: float = 0.0,
    ) -> str:
        """Align a Drive SRT group with its clectw work only when confident.

        A low-confidence content match must never replace the clectw verbatim
        transcript.  The old code fell back to the title identifier even when
        the two texts had zero overlap (``drive_srt_00070`` -> ``short-00001``)
        or mismatched durations (27-minute clip -> 3h18 Clubhouse episode).
        """
        query = dedup.shingles(text)
        if not query:
            return f"drive-{group}"

        identifiers: list[str] = []
        for match in NUMBER_TOKEN.finditer(clean.normalize_title(title)):
            number, suffix = match.group(1), (match.group(2) or "")
            if _is_year(number):
                continue
            identifier = _identifier(number, suffix)
            if identifier not in identifiers:
                identifiers.append(identifier)

        candidate_stems: set[str] = set()
        for identifier in identifiers:
            candidate_stems.update(_stem_candidates(self.clectw.stems, identifier))
        if inferred and inferred in self.clectw.stems:
            candidate_stems.add(inferred)
        candidates = {
            stem: self.clectw.shingles[stem]
            for stem in candidate_stems
            if stem in self.clectw.shingles and not is_blocked(stem)
        }
        match, score = self._best_content_match(query, candidates, duration)
        if match:
            return match

        # No exact stem, or the same-number candidate was not convincing:
        # allow a global content match with a duration guard.
        match, score = self._best_content_match(
            query, self.clectw.shingles, duration, minimum=0.45
        )
        if match:
            return match
        return f"drive-{group}"

    def _best_content_match(
        self,
        query: set[int],
        candidates: dict[str, set[int]],
        duration: float,
        *,
        minimum: float = 0.45,
    ) -> tuple[str | None, float]:
        best_stem = None
        best_score = 0.0
        for stem, grams in candidates.items():
            if not grams or is_blocked(stem):
                continue
            reference = self.clectw.duration_for(stem)
            if duration > 0 and reference:
                ratio = min(duration, reference) / max(duration, reference)
                if ratio < 0.70:
                    continue
            score = dedup.containment(query, grams)
            if score > best_score:
                best_stem, best_score = stem, score
        if best_score < minimum:
            return None, best_score
        return best_stem, best_score

    # -- ASR transcripts -------------------------------------------------

    def read_asr_transcripts(self) -> None:
        roots = [
            ("transcripts/local-asr", "local_asr"),
            ("transcripts/podcast-asr", "podcast_asr"),
        ]
        for relative_root, label in roots:
            for sub in self.view.list_dirs(relative_root):
                relative_dir = self.view.relative(sub)
                files = self.view.list_files(relative_dir, "*")
                srt_path = next(
                    (path for path in files if path.suffix.lower() == ".srt"), None
                )
                raw = read_text(srt_path) if srt_path else ""
                cues = chunk.parse_srt(raw) if raw else []
                if not cues:
                    candidate = next(
                        (path for path in files if path.suffix.lower() == ".txt"), None
                    )
                    if candidate is not None:
                        raw = read_text(candidate)
                    text = raw
                    cues = None
                else:
                    text = "".join(cue.text for cue in cues)
                if len(text) < 80:
                    self.skip("asr_transcripts", raw_chars=len(raw))
                    continue
                meta_path = self.view.resolve(f"{relative_dir}/metadata.json")
                meta = read_json(meta_path) if meta_path else {}
                work_id = meta.get("id") or sub.name
                title = (
                    meta.get("source_title")
                    or meta.get("title")
                    or (cues[0].text if cues else sub.name)
                )
                date_value = self._podcast_date(meta)
                origin_url = resolve_podcast_origin(meta, self.podcast_meta)
                doc = make_doc(
                    work_id=work_id,
                    source_id=f"{label}_{safe_slug(sub.name)}",
                    title=clean.normalize_title(title),
                    kind="transcript",
                    text=text,
                    source_type="asr_transcripts",
                    source_path=srt_path or sub,
                    source_dir=self.view,
                    date_value=date_value,
                    origin_url=origin_url,
                    cues=cues,
                    rules=["asr_srt_preferred"] if srt_path else [],
                    raw_before=raw,
                )
                self.add(doc, raw_chars=len(raw))

    def _load_podcast_metadata(self) -> dict[str, dict]:
        result: dict[str, dict] = {}
        if not self.enabled("podcast_metadata"):
            return result
        rss_links = self._podcast_rss_links()
        for row in self.view.iter_jsonl("sources/podcast/episode-inventory.jsonl"):
            guid = str(row.get("guid", "")).strip()
            if not guid:
                continue
            matches = row.get("possible_matches") or []
            match_url = ""
            if matches:
                match_url = valid_http_url(matches[0].get("url"))
            result[guid] = {
                "published": row.get("published"),
                "title": row.get("title", ""),
                # A matched clectw page is best; otherwise fall back to the
                # original podcast page from the RSS item rather than the
                # raw audio enclosure.
                "link": match_url or rss_links.get(guid, ""),
                "enclosure": valid_http_url(row.get("enclosure_url")),
            }
        return result

    def _podcast_rss_links(self) -> dict[str, str]:
        """Map RSS GUIDs to their human-browsable episode page links."""
        links: dict[str, str] = {}
        for path in self.view.list_files("sources/podcast", "*.xml"):
            try:
                root = ET.parse(path).getroot()
            except (ET.ParseError, OSError):
                continue
            for item in root.iter():
                if item.tag.rsplit("}", 1)[-1] != "item":
                    continue
                guid = ""
                link = ""
                for child in item:
                    name = child.tag.rsplit("}", 1)[-1]
                    if name == "guid" and not guid:
                        guid = (child.text or "").strip()
                    elif name == "link" and not link:
                        link = valid_http_url(child.text)
                if guid and link:
                    links.setdefault(guid, link)
        return links

    def _podcast_date(self, meta: dict) -> str | None:
        guid = str(meta.get("source_guid", "")).strip()
        if guid and guid in self.podcast_meta:
            return clean.normalize_date(self.podcast_meta[guid].get("published"))
        return clean.normalize_date(meta.get("published") or meta.get("date"))

    # -- cfnavi ----------------------------------------------------------

    def read_cfnavi(self) -> None:
        manifest: dict[str, str] = {}
        # Base rows stream first; overlay rows then override matching paths.
        for row in self.view.iter_jsonl("web/cfnavi/manifest.jsonl"):
            text_path = manifest_relative_path(row.get("text"), "web/cfnavi/")
            if text_path:
                manifest[text_path] = row.get("url", "")
        for path in self.view.list_files("web/cfnavi/text", "*.txt"):
            raw = read_text(path)
            cleaned = clean.clean_cfnavi(raw)
            if len(cleaned.text) < 150 or clean.is_listing_page(cleaned.text):
                self.skip("cfnavi", raw_chars=len(raw))
                continue
            html_path = self.view.resolve(
                f"web/cfnavi/html/{path.with_suffix('.html').name}"
            )
            html_title = html_title_path(html_path) if html_path else ""
            html_title = re.sub(r"^\[[^\]]+\]\s*", "", html_title).strip()
            title = html_title or cleaned.meta.get("title") or path.stem
            body = cleaned.text
            if title:
                lines = body.splitlines()
                while lines:
                    first = lines[0].strip()
                    if first and (first in title or title in first) and not first.endswith(("。", "！", "？")):
                        lines.pop(0)
                    else:
                        break
                body = "\n".join(lines)
            label = cleaned.meta.get("label", "")
            work_id = self._cfnavi_work_id(label, path)
            if is_blocked(work_id):
                self.skip("cfnavi", raw_chars=len(raw), blocked=True)
                continue
            origin_url = manifest.get(self.view.relative(path), "")
            doc = make_doc(
                work_id=work_id,
                source_id=f"cfnavi_{safe_slug(path.stem)}",
                title=title,
                kind="summary",
                text=body,
                source_type="cfnavi",
                source_path=path,
                source_dir=self.view,
                date_value=clean.first_date(body[:400], title),
                origin_url=origin_url,
                rules=cleaned.rules,
                raw_before=raw,
            )
            self.collect_example(doc)
            self.add(doc, raw_chars=len(raw))

    def _cfnavi_work_id(self, label: str, path: Path) -> str:
        match = re.match(r"(cl|cj)-(\d+)", label or "")
        if match:
            number = match.group(2).zfill(5 if match.group(1) == "cl" else 5)
            prefix = "ep" if match.group(1) == "cl" else "talk"
            candidate = f"{prefix}-{number}"
            if candidate in self.clectw.stems:
                return candidate
        return f"cfnavi-{safe_slug(path.stem)}"

    # -- clec168 ---------------------------------------------------------

    def read_clec168(self) -> None:
        for path in self.view.list_files(
            "web/clec168/text/blog", "*.txt", recursive=True
        ):
            if "page" in Path(self.view.relative(path)).parts:
                continue
            raw = read_text(path)
            cleaned = clean.clean_clec168_blog(raw)
            title = html_title_for(path, self.view)
            if not title:
                title = first_content_line(cleaned.text) or path.stem
            if len(cleaned.text) < 120 or clean.is_listing_page(cleaned.text):
                self.skip("clec168_blog", raw_chars=len(raw))
                continue
            doc = make_doc(
                work_id=f"c168-blog-{safe_slug(path.stem)}",
                source_id=f"c168_blog_{safe_slug(path.stem)}",
                title=title,
                kind="doc",
                text=cleaned.text,
                source_type="clec168_blog",
                source_path=path,
                source_dir=self.view,
                date_value=clean.first_date(cleaned.text[:200], title),
                origin_url=capture_url(raw),
                rules=cleaned.rules,
                raw_before=raw,
            )
            self.collect_example(doc)
            self.add(doc, raw_chars=len(raw))

        for path in self.view.list_files(
            "web/clec168/text/docs", "*.txt", recursive=True
        ):
            raw = read_text(path)
            cleaned = clean.clean_clec168_doc(raw)
            if len(cleaned.text) < 120 or clean.is_listing_page(cleaned.text):
                self.skip("clec168_docs", raw_chars=len(raw))
                continue
            title = html_title_for(path, self.view) or first_content_line(cleaned.text) or path.stem
            book = self._book_work_id(path)
            doc = make_doc(
                work_id=book,
                source_id=f"c168_doc_{safe_slug(book.replace('c168-doc-', ''))}_{safe_slug(path.stem)}",
                title=title,
                kind="doc",
                text=cleaned.text,
                source_type="clec168_docs",
                source_path=path,
                source_dir=self.view,
                date_value=clean.first_date(title),
                origin_url=capture_url(raw),
                heading=title,
                rules=cleaned.rules,
                raw_before=raw,
            )
            self.collect_example(doc)
            self.add(doc, raw_chars=len(raw))

        for path in self.view.list_files(
            "web/clec168/text/database/important", "*.txt"
        ):
            raw = read_text(path)
            cleaned = clean.clean_clec168_doc(raw)
            if len(cleaned.text) < 120 or clean.is_listing_page(cleaned.text):
                self.skip("clec168_docs", raw_chars=len(raw))
                continue
            title = html_title_for(path, self.view) or first_content_line(cleaned.text) or path.stem
            doc = make_doc(
                work_id=f"c168-ref-{safe_slug(path.stem)}",
                source_id=f"c168_ref_{safe_slug(path.stem)}",
                title=title,
                kind="doc",
                text=cleaned.text,
                source_type="clec168_docs",
                source_path=path,
                source_dir=self.view,
                date_value=clean.first_date(cleaned.text[:250], title),
                origin_url=capture_url(raw),
                heading=title,
                rules=cleaned.rules,
                raw_before=raw,
            )
            self.collect_example(doc)
            self.add(doc, raw_chars=len(raw))

        presentations_prefix = "web/clec168/text/database/presentations"
        for path in self.view.list_files(presentations_prefix, "*.txt", recursive=True):
            if Path(self.view.relative(path)).parent.as_posix() == presentations_prefix:
                continue  # year/category listing pages
            raw = read_text(path)
            cleaned = clean.clean_clec168_presentation(raw)
            if len(cleaned.text) < 120 or clean.is_listing_page(cleaned.text):
                self.skip("clec168_presentations", raw_chars=len(raw))
                continue
            title = html_title_for(path, self.view) or first_content_line(cleaned.text) or path.stem
            published = re.search(r"(?m)^\s*發布日期\s*:\s*([0-9-]+)", raw)
            doc = make_doc(
                work_id=f"c168-pres-{safe_slug(path.stem)}",
                source_id=f"c168_pres_{safe_slug(path.parent.name)}_{safe_slug(path.stem)}",
                title=title,
                kind="doc",
                text=cleaned.text,
                source_type="clec168_presentations",
                source_path=path,
                source_dir=self.view,
                date_value=published.group(1) if published else clean.first_date(title),
                origin_url=capture_url(raw),
                heading=title,
                rules=cleaned.rules,
                raw_before=raw,
            )
            self.collect_example(doc)
            self.add(doc, raw_chars=len(raw))

    @staticmethod
    def _book_work_id(path: Path) -> str:
        name = str(path).lower()
        if "clec-wisdom" in name or "clec寶典" in name or "clec宝典" in name:
            return "c168-doc-clec-wisdom"
        if "wealth-bible" in name or "理財聖經" in name or "理财圣经" in name:
            return "c168-doc-wealth-bible"
        if "investment-lecture" in name or "投資講座" in name or "投资讲座" in name:
            return "c168-doc-investment-lecture"
        return f"c168-doc-{safe_slug(path.parent.name)}"

    # -- metadata fill ---------------------------------------------------

    def finalize_book_versions(self) -> None:
        """Keep only the newest / most complete edition of each book.

        ``CLEC 寶典`` and ``The Wisdom of CLEC`` exist as V1.5.1 (local text)
        and V1.14.2 (Drive text); keeping both produces thousands of exact
        duplicate passages across different ``work_id`` values.
        """
        groups: dict[str, list[dict]] = defaultdict(list)
        for doc in self.docs:
            if doc.get("book_group"):
                groups[doc["book_group"]].append(doc)
        removed = 0
        for group, docs in groups.items():
            if len(docs) <= 1:
                continue
            winner = max(
                docs,
                key=lambda doc: (
                    tuple(doc.get("book_version") or ()),
                    len(doc.get("text", "")),
                    int(doc.get("priority", 0)),
                    doc.get("source_id", ""),
                ),
            )
            for doc in docs:
                if doc is winner:
                    continue
                doc["superseded_by"] = winner["source_id"]
                self.docs.remove(doc)
                stats = self.stats[doc["source_type"]]
                stats["docs_before_dedup"] = max(0, stats["docs_before_dedup"] - 1)
                stats["skipped"] += 1
                removed += 1
        self.superseded_versions = removed

    def fill_work_metadata(self) -> None:
        dates: dict[str, str] = {}
        origins: dict[str, str] = {}
        titles: dict[str, str] = {}
        for doc in sorted(self.docs, key=lambda item: -item["priority"]):
            if doc.get("date"):
                dates.setdefault(doc["work_id"], doc["date"])
            if doc.get("origin_url"):
                origins.setdefault(doc["work_id"], doc["origin_url"])
            if doc.get("title"):
                titles.setdefault(doc["work_id"], doc["title"])
        for doc in self.docs:
            doc["date"] = doc.get("date") or dates.get(doc["work_id"])
            doc["origin_url"] = doc.get("origin_url") or origins.get(doc["work_id"], "")
            if not doc.get("title"):
                doc["title"] = titles.get(doc["work_id"], doc["work_id"])


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def parse_frontmatter(text: str) -> tuple[dict, str]:
    text = clean.repair_text(text)
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end < 0:
        return {}, text
    front: dict = {}
    for line in text[3:end].splitlines():
        if ":" not in line or line.lstrip().startswith(("-", "#")):
            continue
        key, value = line.split(":", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        front[key.strip()] = value
    return front, text[end + 4:]


def parse_drive_md(raw_md: str, group: str) -> tuple[str, str | None]:
    first = raw_md.splitlines()[0] if raw_md.splitlines() else ""
    first = re.sub(r"^#\s*", "", first.strip())
    title = clean.normalize_title(first)
    title = re.sub(r"^語音筆記\s*[：:]\s*", "", title)
    date_value = clean.first_date(first)
    if not title:
        title = f"Drive 逐字稿 {group}"
    return title, date_value


def html_title_for(text_path: Path, root: Path | SourceView) -> str:
    text_prefix = "web/clec168/text/"
    if isinstance(root, SourceView):
        relative = root.relative(text_path)
        if not relative.startswith(text_prefix):
            return ""
        html_relative = "web/clec168/html/" + relative[len(text_prefix):]
        html_path = root.resolve(Path(html_relative).with_suffix(".html").as_posix())
        return html_title_path(html_path) if html_path else ""
    try:
        relative = text_path.relative_to(root / "web/clec168/text")
    except ValueError:
        return ""
    return html_title_path(root / "web/clec168/html" / relative.with_suffix(".html"))


def html_title_path(html_path: Path) -> str:
    if not html_path.exists():
        return ""
    raw = read_text(html_path)
    match = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
    if not match:
        return ""
    return clean.clean_clec168_html_title(match.group(1))


def manifest_relative_path(value: object, marker: str) -> str:
    """Normalise manifest entries written relative to different roots."""
    text = str(value or "").replace("\\", "/").strip()
    if not text:
        return ""
    index = text.find(marker)
    if index >= 0:
        return text[index:]
    return text.lstrip("./")


def capture_url(raw: str) -> str:
    match = clean.CAPTURE_HEADER.match(raw)
    if not match:
        match = re.search(r"(?m)^\s*(?:来源|來源)\s*:\s*(https?://\S+)", raw)
        return match.group(1) if match else ""
    line = raw.splitlines()[0]
    found = re.search(r"https?://\S+", line)
    return found.group(0) if found else ""


def first_content_line(text: str) -> str:
    for line in clean.normalize_whitespace(text).splitlines():
        line = line.strip()
        if line and len(line) > 2:
            return clean.normalize_title(line)
    return ""


def read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(read_text(path))
    except json.JSONDecodeError:
        return {}


# ---------------------------------------------------------------------------
# Passage assembly
# ---------------------------------------------------------------------------

def build_passages(docs: list[dict]) -> tuple[list[dict], list[dict]]:
    passages: list[dict] = []
    suspect_examples: list[dict] = []
    for doc in sorted(docs, key=lambda item: (item["work_id"], item["source_id"])):
        if doc.get("cues"):
            chunks = chunk.chunk_srt(doc["cues"])
        elif doc["kind"] == "transcript":
            chunks = chunk.chunk_plain_transcript(doc["text"])
        else:
            chunks = chunk.chunk_prose(doc["text"])
        if not chunks and len(clean.normalize_whitespace(doc["text"])) >= chunk.MIN_KEEP:
            chunks = chunk.force_chunk(doc["text"])
        source_hash = short_hash(doc["source_id"])
        ordinal = 0
        for piece in chunks:
            body = clean.strip_web_noise(piece.body).strip()
            if len(body) < chunk.MIN_FRAGMENT:
                continue
            quality = doc["quality"]
            if doc["kind"] == "transcript":
                result = hallucination.check_transcript(body)
                if result.suspect:
                    quality = 4
                    if len(suspect_examples) < 20:
                        suspect_examples.append(
                            {
                                "doc_id": f"p_{safe_slug(doc['work_id'])}_tr_{source_hash}_{ordinal:04d}",
                                "work_id": doc["work_id"],
                                "source_id": doc["source_id"],
                                "title": doc["title"],
                                "body": body,
                                "reasons": result.reasons,
                                "compression_ratio": round(result.compression_ratio, 4),
                                "max_repeat_count": result.max_repeat_count,
                                "repeat_coverage": round(result.repeat_coverage, 4),
                            }
                        )
            doc_id = f"p_{safe_slug(doc['work_id'])}_{doc['kind'][:2]}_{source_hash}_{ordinal:04d}"
            passages.append(
                {
                    "doc_id": doc_id,
                    "work_id": doc["work_id"],
                    "source_id": doc["source_id"],
                    "ordinal": ordinal,
                    "kind": doc["kind"],
                    "quality": quality,
                    "date": doc["date"],
                    "start_sec": piece.start_sec,
                    "end_sec": piece.end_sec,
                    "title": doc["title"],
                    "heading": piece.heading or doc.get("heading", "") or "",
                    "body": body,
                    "origin_url": doc.get("origin_url", ""),
                    "other_kinds": list(doc.get("other_kinds", [])),
                    "license_mode": "full",
                }
            )
            ordinal += 1
    return passages, suspect_examples


def make_doc_manifest(docs: list[dict], passages: list[dict]) -> list[dict]:
    """Record per-document passage production for the independent audit."""
    counts = Counter(row["source_id"] for row in passages)
    manifest: list[dict] = []
    for doc in docs:
        text_chars = len(clean.normalize_whitespace(doc.get("text", "")))
        manifest.append(
            {
                "source_id": doc["source_id"],
                "work_id": doc["work_id"],
                "kind": doc["kind"],
                "text_chars": text_chars,
                "passage_count": counts.get(doc["source_id"], 0),
            }
        )
    return manifest


def deduplicate_cross_work_passages(
    passages: list[dict],
    priority_by_source: dict[str, int],
) -> list[dict]:
    """Drop exact ``body`` duplicates that appear under different works.

    Keeps the higher-priority source and renumbers ordinals/``doc_id`` so the
    contract's contiguous-ordinal invariant still holds.
    """
    by_body: dict[str, list[int]] = defaultdict(list)
    for index, row in enumerate(passages):
        by_body[row["body"]].append(index)
    drop: set[int] = set()
    for indices in by_body.values():
        if len(indices) < 2:
            continue
        if len({passages[index]["work_id"] for index in indices}) < 2:
            continue
        winner = max(
            indices,
            key=lambda index: (
                priority_by_source.get(passages[index]["source_id"], 0),
                -index,
            ),
        )
        winner_source = passages[winner]["source_id"]
        for index in indices:
            if passages[index]["source_id"] != winner_source:
                drop.add(index)

    kept = [row for index, row in enumerate(passages) if index not in drop]
    counters: dict[str, int] = defaultdict(int)
    for row in kept:
        source_id = row["source_id"]
        ordinal = counters[source_id]
        counters[source_id] = ordinal + 1
        row["ordinal"] = ordinal
        row["doc_id"] = (
            f"p_{safe_slug(row['work_id'])}_{row['kind'][:2]}_"
            f"{short_hash(source_id)}_{ordinal:04d}"
        )
    return kept


def assign_passage_other_kinds(passages: list[dict]) -> None:
    """Backfill ``other_kinds`` from the final, de-duplicated passages.

    A map keyed only by ``work_id`` is wrong when a work has several
    documents of different kinds: the last document overwrites the earlier
    ones and every passage receives the same (possibly self-referential)
    list.  Aggregate the kinds that actually survived into ``passages`` and
    compute the complement for each individual row instead.
    """
    kinds_by_work: dict[str, set[str]] = defaultdict(set)
    for row in passages:
        kinds_by_work[row["work_id"]].add(row["kind"])
    for row in passages:
        row["other_kinds"] = sorted(kinds_by_work[row["work_id"]] - {row["kind"]})


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------

def make_meta(passages: list[dict], pack_version: str | None = None) -> dict:
    kind_counts = Counter(row["kind"] for row in passages)
    quality_counts = Counter(row["quality"] for row in passages)
    years = Counter(row["date"][:4] for row in passages if row["date"])
    latest_dates = [row["date"] for row in passages if row.get("date")]
    meta = {
        "schema_version": schema.SCHEMA_VERSION,
        "pack_name": "clec",
        "pack_version": resolve_pack_version(pack_version),
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "counts": {
            "works": len({row["work_id"] for row in passages}),
            "sources": len({row["source_id"] for row in passages}),
            "passages": len(passages),
            "by_kind": {kind: kind_counts.get(kind, 0) for kind in KIND_ORDER},
            "by_quality": {str(q): quality_counts.get(q, 0) for q in (1, 2, 3, 4)},
            "by_year": dict(sorted(years.items())),
        },
        "known_gaps": KNOWN_GAPS,
        "disclaimer": "本知识库为非官方学习检索工具，不构成投资建议。",
    }
    if latest_dates:
        meta["latest_date"] = max(latest_dates)
    return meta


def select_template_examples(examples: list[dict], limit: int = 10) -> list[dict]:
    """Pick diverse before/after examples, prioritising real web templates."""
    priority = (
        "web_capture_header",
        "episode_player_control",
        "clectw_episode_footer",
        "blog_excerpt_before_source",
        "blog_related_footer",
        "publisher_mailing_footer",
        "cfnavi_navigation_footer",
        "cfnavi_social_card",
        "presentation_metadata_block",
        "book_pagination_footer",
        "drive_capture_header",
        "episode_resource_links",
        "weekly_ai_disclaimer",
    )
    web_sources = {
        "clectw_summaries",
        "clectw_transcripts",
        "drive_text",
        "drive_transcripts",
        "cfnavi",
        "clec168_blog",
        "clec168_docs",
        "clec168_presentations",
    }
    selected: list[dict] = []
    web = [example for example in examples if example.get("source_type") in web_sources]
    everything = web + [example for example in examples if example not in web]

    def add(example: dict) -> None:
        if example not in selected and len(selected) < limit:
            selected.append(example)

    for rule in priority:
        for example in web:
            if rule in example.get("rules", []):
                add(example)
                break
    for example in everything:
        if len(selected) >= limit:
            break
        add(example)
    return selected[:limit]


def build(
    source_dir: Path,
    out_dir: Path,
    *,
    pack_version: str | None = None,
    overlay_dirs: Iterable[Path] = (),
    previous_meta: dict | None = None,
) -> dict:
    resolved_source = Path(source_dir).expanduser().resolve()
    resolved_out = Path(out_dir).expanduser().resolve()
    if resolved_out == resolved_source or resolved_out.is_relative_to(resolved_source):
        raise ValueError(
            f"out_dir must not equal or be inside read-only source_dir: {resolved_out}"
        )
    if overlay_dirs is None:
        overlay_dirs = ()
    if isinstance(overlay_dirs, (str, Path)):
        overlay_dirs = [overlay_dirs]
    overlay_dirs = [Path(path) for path in overlay_dirs]
    if isinstance(previous_meta, (str, Path)):
        previous_meta = load_previous_meta(Path(previous_meta))
    if previous_meta is None and pack_version is None:
        implicit_meta = Path(out_dir) / "meta.json"
        if implicit_meta.is_file():
            previous_meta = load_previous_meta(implicit_meta)
    resolved_version = resolve_pack_version(pack_version, previous_meta)
    builder = Builder(source_dir, overlay_dirs)
    readers = (
        ("clectw_summaries", builder.read_clectw_summaries),
        ("clectw_transcripts", builder.read_clectw_transcripts),
        ("drive_text", builder.read_drive_text),
        ("local_text", builder.read_local_text),
        ("clec_md", builder.read_clec_md),
        ("drive_transcripts", builder.read_drive_transcripts),
        ("asr_transcripts", builder.read_asr_transcripts),
        ("cfnavi", builder.read_cfnavi),
        ("clec168", builder.read_clec168),
    )
    for source_key, reader in readers:
        if builder.enabled(source_key):
            reader()
    builder.finalize_book_versions()
    builder.fill_work_metadata()

    result = dedup.deduplicate_documents(builder.docs)
    docs = result.kept
    docs.sort(key=lambda item: (item["source_type"], item["source_id"]))
    passages, suspect_examples = build_passages(docs)

    # Hard invariant: every cleaned document of at least 100 characters must
    # produce at least one passage.  A build that drops a whole document is a
    # failure, not a silent statistics change.
    manifest = make_doc_manifest(docs, passages)
    zero_passage_docs = [
        entry for entry in manifest
        if entry["text_chars"] >= chunk.MIN_KEEP and entry["passage_count"] == 0
    ]
    if zero_passage_docs:
        names = ", ".join(entry["source_id"] for entry in zero_passage_docs[:10])
        raise RuntimeError(
            f"docs_with_zero_passages={len(zero_passage_docs)}: {names}"
        )

    priority_by_source = {doc["source_id"]: doc["priority"] for doc in docs}
    pre_cross_work_count = len(passages)
    passages = deduplicate_cross_work_passages(passages, priority_by_source)
    assign_passage_other_kinds(passages)

    final_counts = Counter(row["source_id"] for row in passages)
    for entry in manifest:
        entry["final_passage_count"] = final_counts.get(entry["source_id"], 0)

    # Per-source post-dedup/passage stats.
    for doc in docs:
        stats = builder.stats[doc["source_type"]]
        stats["docs_after_dedup"] += 1
    source_by_id = {doc["source_id"]: doc["source_type"] for doc in docs}
    for row in passages:
        doc_source = source_by_id.get(row["source_id"])
        if doc_source:
            builder.stats[doc_source]["passages"] += 1
            builder.stats[doc_source]["passage_chars"] += len(row["body"])

    out_dir.mkdir(parents=True, exist_ok=True)
    corpus_path = out_dir / "corpus.jsonl"
    with corpus_path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in passages:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")

    manifest_path = out_dir / "doc-manifest.jsonl"
    with manifest_path.open("w", encoding="utf-8", newline="\n") as handle:
        for entry in manifest:
            handle.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")

    meta = make_meta(passages, resolved_version)
    (out_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    template_examples = select_template_examples(builder.template_examples, 10)
    (out_dir / "audit-samples.json").write_text(
        json.dumps(
            {
                "template_examples": template_examples,
                "suspect_examples": suspect_examples,
                "blocked_works": list(BLOCKED_WORKS),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    stats_payload = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_dir": str(source_dir),
        "overlay_dirs": [str(path) for path in overlay_dirs],
        "pack_version": resolved_version,
        "source_labels": SOURCE_LABELS,
        "sources": {key: dict(value) for key, value in builder.stats.items()},
        "dedup": {
            "before": result.before,
            "after": len(result.kept),
            "same_work_merges": result.same_work_merges,
            "near_duplicate_merges": result.near_duplicate_merges,
            "removed": len(result.removed),
        },
        "skipped_blocked": builder.skipped_blocked,
        "blocked_works": list(BLOCKED_WORKS),
        "book_versions_removed": builder.superseded_versions,
        "cross_work_exact_passages_removed": pre_cross_work_count - len(passages),
        "docs_with_zero_passages": len(zero_passage_docs),
        "complements": dedup.complement_counts(docs),
    }
    (out_dir / "build-stats.json").write_text(
        json.dumps(stats_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return {
        "corpus": str(corpus_path),
        "meta": str(out_dir / "meta.json"),
        "manifest": str(manifest_path),
        "passages": len(passages),
        "works": meta["counts"]["works"],
        "pack_version": meta["pack_version"],
        "latest_date": meta.get("latest_date"),
        "stats": stats_payload,
    }


def load_previous_meta(path: Path) -> dict:
    try:
        payload = json.loads(read_text(path))
    except json.JSONDecodeError as exc:
        raise ValueError(f"previous meta is not valid JSON: {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"previous meta must be a JSON object: {path}")
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=Path("/Users/century/Vibing/clec/collection"),
    )
    parser.add_argument("--out-dir", type=Path, default=Path("dist"))
    parser.add_argument(
        "--pack-version",
        default=None,
        help="explicit unique pack version (default: YYYY-MM-DD.N)",
    )
    parser.add_argument(
        "--previous-meta",
        type=Path,
        default=None,
        help="previous dist/meta.json used to auto-increment the version",
    )
    parser.add_argument(
        "--overlay-dir",
        action="append",
        default=[],
        dest="overlay_dirs",
        metavar="DIR",
        type=Path,
        help="writable snapshot layered over the collection (repeatable)",
    )
    args = parser.parse_args(argv)
    source_dir = args.source_dir.resolve()
    if not (source_dir / "web/clectw").exists():
        parser.error(f"source directory does not look like the CLEC collection: {source_dir}")

    previous_meta: dict | None = None
    previous_path = args.previous_meta
    if previous_path is None:
        implicit = args.out_dir / "meta.json"
        if implicit.is_file():
            previous_path = implicit
    if previous_path is not None:
        if not previous_path.is_file():
            parser.error(f"previous meta file not found: {previous_path}")
        try:
            previous_meta = load_previous_meta(previous_path)
        except ValueError as exc:
            parser.error(str(exc))

    try:
        resolved_version = resolve_pack_version(args.pack_version, previous_meta)
    except ValueError as exc:
        parser.error(str(exc))

    result = build(
        source_dir,
        args.out_dir,
        pack_version=resolved_version,
        overlay_dirs=args.overlay_dirs,
    )
    print(
        json.dumps(
            {
                key: result[key]
                for key in (
                    "corpus",
                    "meta",
                    "passages",
                    "works",
                    "pack_version",
                    "latest_date",
                )
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
