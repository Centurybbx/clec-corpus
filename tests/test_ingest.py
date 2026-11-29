"""Fully mocked tests for the incremental ingestion orchestrator."""

from __future__ import annotations

import hashlib
import json
import subprocess
import urllib.error
from email.message import Message
from pathlib import Path

import pytest

from etl import build_corpus
from ingest import cli
from ingest.http import (
    FetchError,
    FetchResponse,
    RateLimitError,
    UrllibFetcher,
)
from ingest.sources.base import SourceContext
from ingest.sources.clec_md import ClecMdSource
from ingest.sources.clectw import ClectwSource
from ingest.sources.manual import ManualSource
from ingest.sources.podcast import PodcastSource
from ingest.sources.sitemap import CfnaviSource, Clec168Source
from ingest.state import IngestState, empty_state


class FakeFetcher:
    def __init__(self, responses: dict[str, object]):
        self.responses = dict(responses)
        self.calls: list[str] = []

    def get(self, url: str, *, timeout: float | None = None) -> FetchResponse:
        self.calls.append(url)
        value = self.responses.get(url)
        if value is None:
            raise FetchError(f"unexpected URL: {url}", url=url, status=404)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, bytes):
            return FetchResponse(url=url, status=200, body=value)
        return FetchResponse(url=url, status=200, body=str(value).encode("utf-8"))


class FakeGit:
    def __init__(self, responses: dict[str, str]):
        self.responses = dict(responses)
        self.calls: list[tuple[list[str], Path | None]] = []

    def __call__(self, args, *, cwd=None, timeout=120.0):
        args = list(args)
        self.calls.append((args, cwd))
        for key, value in self.responses.items():
            if " ".join(args).startswith(key):
                return subprocess.CompletedProcess(args, 0, stdout=value, stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


def _context(
    tmp_path: Path,
    responses: dict[str, object],
    *,
    pages: int = 1,
    backfill: int = 0,
    git_runner=None,
) -> tuple[SourceContext, FakeFetcher]:
    source = tmp_path / "collection"
    snapshot = tmp_path / "snapshots"
    source.mkdir(parents=True, exist_ok=True)
    state = IngestState.load(tmp_path / "state/ingest-state.json")
    fetcher = FakeFetcher(responses)
    context = SourceContext(
        source_dir=source,
        snapshot_dir=snapshot,
        state=state,
        fetcher=fetcher,
        corpus_root=Path(__file__).resolve().parent.parent,
        git_runner=git_runner or FakeGit({}),
        clectw_pages=pages,
        backfill_limit=backfill,
    )
    return context, fetcher


def _episode_html(title: str, *, transcript: str = "", body: str = "") -> str:
    section = ""
    if transcript:
        section = (
            '<section><button><span>📄 完整逐字稿</span></button>'
            '<div><p class="text-ink leading-loose whitespace-pre-line">'
            f"{transcript}</p>"
            "<p>※ 逐字稿由影片語音自動轉錄，可能有錯字，僅供參考。</p></div></section>"
        )
    return (
        "<html><head><title>"
        f"{title}</title></head><body><main><h1>{title}</h1>"
        f"<p>{body or '節目介紹與本週課程概述。'}</p>{section}</main></body></html>"
    )


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------

def test_scheduler_state_is_minimal_and_round_trips(tmp_path):
    path = tmp_path / "state/ingest-state.json"
    state = IngestState.load(path)
    assert set(state.data) == {
        "last_checked_at",
        "sources",
        "retry_queue",
        "clec_md_base_commit",
        "clectw_backfill_cursor",
    }
    assert set(state.data["sources"]) == set(empty_state()["sources"])

    state.record_check("2026-11-29T00:00:00Z")
    state.record_success("clectw", "2026-11-29T00:01:00Z")
    state.record_error("podcast", "boom")
    state.record_rate_limit("cfnavi", "2026-11-29T00:02:00Z")
    state.add_retry("https://clectw.com/ep/ep-9", "http_429", "2026-11-29T00:03:00Z")
    state.add_retry("https://clectw.com/ep/ep-9", "http_429", "2026-11-29T00:04:00Z")
    state.clec_md_base_commit = "abc123"
    state.clectw_backfill_cursor = 7
    state.save()

    loaded = IngestState.load(path)
    assert loaded.data["last_checked_at"] == "2026-11-29T00:00:00Z"
    assert loaded.source("clectw")["last_success_at"] == "2026-11-29T00:01:00Z"
    assert loaded.source("podcast")["last_error"] == "boom"
    assert loaded.source("cfnavi")["rate_limited_at"] == "2026-11-29T00:02:00Z"
    assert loaded.retry_urls(prefix="https://clectw.com/") == [
        "https://clectw.com/ep/ep-9"
    ]
    assert loaded.clec_md_base_commit == "abc123"
    assert loaded.clectw_backfill_cursor == 7


class _Response:
    status = 200
    headers = {}

    def __init__(self, body: bytes):
        self.body = body

    def read(self) -> bytes:
        return self.body

    def close(self) -> None:
        return None


class _Opener:
    def __init__(self, *, response=None, error: Exception | None = None):
        self.response = response
        self.error = error
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.response


def test_urllib_fetcher_sets_user_agent_and_classifies_429():
    opener = _Opener(response=_Response(b"ok"))
    fetcher = UrllibFetcher(opener=opener, min_interval=0.0)
    response = fetcher.get("https://example.com/feed.xml")
    assert response.text == "ok"
    user_agent = opener.requests[0].get_header("User-agent")
    assert user_agent and "CLEC-personal-archive" in user_agent

    headers = Message()
    headers["Retry-After"] = "60"
    rate_limited = _Opener(
        error=urllib.error.HTTPError(
            "https://example.com/feed.xml", 429, "Too Many Requests", headers, None
        )
    )
    with pytest.raises(RateLimitError) as excinfo:
        UrllibFetcher(opener=rate_limited, min_interval=0.0).get(
            "https://example.com/feed.xml"
        )
    assert excinfo.value.status == 429
    assert excinfo.value.retry_after == "60"


def test_urllib_fetcher_wraps_other_errors():
    opener = _Opener(
        error=urllib.error.HTTPError(
            "https://example.com/missing", 404, "Not Found", Message(), None
        )
    )
    with pytest.raises(FetchError) as excinfo:
        UrllibFetcher(opener=opener, min_interval=0.0).get(
            "https://example.com/missing"
        )
    assert not isinstance(excinfo.value, RateLimitError)
    assert excinfo.value.status == 404


# ---------------------------------------------------------------------------
# clectw
# ---------------------------------------------------------------------------

def test_clectw_pull_discovers_new_episode_and_writes_snapshot_only(tmp_path):
    context, fetcher = _context(
        tmp_path,
        {
            "https://clectw.com/videos?page=1": (
                '<a href="https://clectw.com/ep/ep-00001">old</a>'
                '<a href="https://clectw.com/ep/ep-00002">new</a>'
            ),
            "https://clectw.com/ep/ep-00002": _episode_html(
                "第二集",
                transcript="這是第二集逐字稿內容，討論退休提金與現金流。" * 8,
            ),
        },
        pages=1,
        backfill=0,
    )
    base = context.source_dir / "web/clectw"
    (base / "text/ep").mkdir(parents=True)
    (base / "transcripts").mkdir(parents=True)
    (base / "text/ep/ep-00001.txt").write_text("舊摘要", encoding="utf-8")
    (base / "transcripts/ep-00001.txt").write_text("舊逐字稿", encoding="utf-8")

    result = ClectwSource(context).pull()

    assert result.status == "ok"
    assert result.discovered == 1
    assert result.fetched == 1
    assert fetcher.calls[0] == "https://clectw.com/videos?page=1"
    assert "https://clectw.com/ep/ep-00002" in fetcher.calls
    assert "https://clectw.com/ep/ep-00001" not in fetcher.calls

    snapshot = context.snapshot_dir / "web/clectw"
    text = (snapshot / "text/ep/ep-00002.txt").read_text(encoding="utf-8")
    assert "来源: https://clectw.com/ep/ep-00002" in text
    assert "節目介紹" in text
    transcript = (snapshot / "transcripts/ep-00002.txt").read_text(encoding="utf-8")
    assert "第二集逐字稿" in transcript
    assert not (snapshot / "text/ep/ep-00001.txt").exists()
    assert (base / "text/ep/ep-00001.txt").read_text(encoding="utf-8") == "舊摘要"

    out = tmp_path / "dist"
    build_corpus.build(
        context.source_dir,
        out,
        overlay_dirs=[context.snapshot_dir],
        pack_version="2026-11-29.1",
    )
    rows = [
        json.loads(line)
        for line in (out / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert "ep-00002" in {row["work_id"] for row in rows}


def test_clectw_check_is_read_only_except_state(tmp_path):
    context, fetcher = _context(
        tmp_path,
        {
            "https://clectw.com/videos?page=1": (
                '<a href="https://clectw.com/ep/ep-00003">new</a>'
            )
        },
        pages=1,
    )
    base = context.source_dir / "web/clectw/text/listing"
    base.mkdir(parents=True)
    (base / "1.html").write_text("cached listing", encoding="utf-8")
    (base / "1.txt").write_text("cached", encoding="utf-8")

    result = ClectwSource(context).check()

    assert result.status == "ok"
    assert result.discovered == 1
    # Cached listing pages are always refreshed, never skipped.
    assert "https://clectw.com/videos?page=1" in fetcher.calls
    assert "https://clectw.com/ep/ep-00003" not in fetcher.calls
    assert not context.snapshot_dir.exists()


def test_clectw_rate_limit_stops_and_queues_remaining_urls(tmp_path):
    context, fetcher = _context(
        tmp_path,
        {
            "https://clectw.com/videos?page=1": (
                '<a href="https://clectw.com/ep/ep-00001">a</a>'
                '<a href="https://clectw.com/ep/ep-00002">b</a>'
                '<a href="https://clectw.com/ep/ep-00003">c</a>'
            ),
            "https://clectw.com/ep/ep-00001": _episode_html("第一集"),
            "https://clectw.com/ep/ep-00002": RateLimitError(
                "https://clectw.com/ep/ep-00002", retry_after="120"
            ),
            "https://clectw.com/ep/ep-00003": _episode_html("第三集"),
        },
        pages=1,
        backfill=0,
    )

    result = ClectwSource(context).pull()

    assert result.rate_limited is True
    assert result.status == "rate_limited"
    assert result.fetched == 1
    assert "https://clectw.com/ep/ep-00003" not in fetcher.calls
    assert context.state.retry_urls(prefix="https://clectw.com/ep/") == [
        "https://clectw.com/ep/ep-00002",
        "https://clectw.com/ep/ep-00003",
    ]
    assert context.state.source("clectw")["rate_limited_at"]


def test_clectw_backfill_cursor_rotates_and_skips_blocked(tmp_path):
    context, fetcher = _context(
        tmp_path,
        {
            "https://clectw.com/ep/ep-00001": _episode_html(
                "第一集", transcript="第一集現在有逐字稿了。" * 10
            ),
            "https://clectw.com/ep/ep-00002": _episode_html(
                "第二集", transcript="第二集現在有逐字稿了。" * 10
            ),
            "https://clectw.com/ep/ep-00176": _episode_html("blocked"),
        },
        pages=0,
        backfill=1,
    )
    text_dir = context.source_dir / "web/clectw/text/ep"
    text_dir.mkdir(parents=True)
    for stem in ("ep-00001", "ep-00002", "ep-00176"):
        (text_dir / f"{stem}.txt").write_text(f"{stem} summary", encoding="utf-8")

    first = ClectwSource(context).pull()
    assert first.fetched == 1
    assert context.state.clectw_backfill_cursor == 1
    assert (context.snapshot_dir / "web/clectw/transcripts/ep-00001.txt").is_file()
    assert not (
        context.snapshot_dir / "web/clectw/transcripts/ep-00002.txt"
    ).exists()
    assert "https://clectw.com/ep/ep-00176" not in fetcher.calls

    second = ClectwSource(context).pull()
    assert second.fetched == 1
    assert context.state.clectw_backfill_cursor == 0
    assert (context.snapshot_dir / "web/clectw/transcripts/ep-00002.txt").is_file()
    assert "https://clectw.com/ep/ep-00176" not in fetcher.calls


# ---------------------------------------------------------------------------
# clec-md
# ---------------------------------------------------------------------------

def test_clec_md_check_and_pull_update_only_snapshot(tmp_path):
    source = tmp_path / "collection/sources/clec-md"
    (source / ".git").mkdir(parents=True)
    (source / "knowledge").mkdir()
    (source / "knowledge/original.md").write_text("original", encoding="utf-8")
    remote = "https://github.com/fraserlai/clec-md.git"
    runner = FakeGit(
        {
            f"remote get-url origin": remote,
            "rev-parse HEAD": "a" * 40,
            f"ls-remote {remote} HEAD": f"{'b' * 40}\tHEAD\n",
        }
    )
    context, _fetcher = _context(tmp_path, {}, git_runner=runner)

    check = ClecMdSource(context).check()
    assert check.status == "ok"
    assert check.discovered == 1
    assert check.details["new_commits"] is True
    assert not context.snapshot_dir.exists()

    pull = ClecMdSource(context).pull()
    assert pull.status == "ok"
    assert pull.fetched == 1
    assert context.state.clec_md_base_commit == "b" * 40
    assert (source / "knowledge/original.md").read_text(encoding="utf-8") == "original"
    clone_calls = [
        args for args, _cwd in runner.calls if args[:1] == ["clone"]
    ]
    assert clone_calls
    assert str(context.snapshot_dir / "sources/clec-md") in clone_calls[0]


def test_clec_md_without_new_commits_reports_zero(tmp_path):
    source = tmp_path / "collection/sources/clec-md"
    (source / ".git").mkdir(parents=True)
    remote = "https://github.com/fraserlai/clec-md.git"
    runner = FakeGit(
        {
            "remote get-url origin": remote,
            "rev-parse HEAD": "c" * 40,
            f"ls-remote {remote} HEAD": f"{'c' * 40}\tHEAD\n",
        }
    )
    context, _fetcher = _context(tmp_path, {}, git_runner=runner)

    result = ClecMdSource(context).check()
    assert result.discovered == 0
    assert result.details["new_commits"] is False


# ---------------------------------------------------------------------------
# clec168 / cfnavi
# ---------------------------------------------------------------------------

def _sitemap(*urls: str) -> str:
    entries = "".join(f"<url><loc>{url}</loc></url>" for url in urls)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{entries}</urlset>"
    )


def test_clec168_check_diff_and_pull_never_deletes_existing(tmp_path):
    sitemap = _sitemap(
        "https://clec168.com/blog/new-post",
        "https://clec168.com/docs/existing",
        "https://clec168.com/en/docs/ignored",
        "https://clec168.com/blog/page/2",
    )
    context, fetcher = _context(
        tmp_path,
        {
            "https://clec168.com/sitemap.xml": sitemap,
            "https://clec168.com/blog/new-post": _episode_html(
                "新文章", body="新文章正文，討論長期投資與資產配置。" * 8
            ),
        },
    )
    existing = context.source_dir / "web/clec168/text/docs/existing.txt"
    existing.parent.mkdir(parents=True)
    existing.write_text("既有內容", encoding="utf-8")

    check = Clec168Source(context).check()
    assert check.discovered == 1
    assert check.details["sitemap_urls"] == 2
    assert not context.snapshot_dir.exists()

    pull = Clec168Source(context).pull()
    assert pull.fetched == 1
    new_text = (
        context.snapshot_dir / "web/clec168/text/blog/new-post.txt"
    ).read_text(encoding="utf-8")
    assert "来源: https://clec168.com/blog/new-post" in new_text
    assert existing.read_text(encoding="utf-8") == "既有內容"
    assert existing.is_file()
    assert "https://clec168.com/blog/page/2" not in fetcher.calls


def test_clec168_rate_limit_queues_remaining(tmp_path):
    sitemap = _sitemap(
        "https://clec168.com/blog/one", "https://clec168.com/blog/two"
    )
    context, fetcher = _context(
        tmp_path,
        {
            "https://clec168.com/sitemap.xml": sitemap,
            "https://clec168.com/blog/one": RateLimitError(
                "https://clec168.com/blog/one"
            ),
            "https://clec168.com/blog/two": _episode_html("two"),
        },
    )

    result = Clec168Source(context).pull()
    assert result.rate_limited is True
    assert context.state.retry_urls(prefix="https://clec168.com/blog/") == [
        "https://clec168.com/blog/one",
        "https://clec168.com/blog/two",
    ]
    assert "https://clec168.com/blog/two" not in fetcher.calls


def test_cfnavi_index_diff_pull_and_manifest(tmp_path):
    index = (
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<sitemap><loc>https://cfnavi.org/post-sitemap1.xml</loc></sitemap>"
        "</sitemapindex>"
    )
    sitemap = _sitemap(
        "https://cfnavi.org/cat-clec/clec-guide/inv-1/",
        "https://cfnavi.org/cat-invest/ignored/",
    )
    page = (
        "<html><head><title>CFNavi 測試</title></head><body><main>"
        "<h1>CFNavi 測試</h1>"
        "<p>這是乘豐領航摘要正文，討論 QQQ 與資產配置。</p>"
        "<p>" + "更多內容。" * 60 + "</p>"
        "</main></body></html>"
    )
    context, _fetcher = _context(
        tmp_path,
        {
            "https://cfnavi.org/sitemap_index.xml": index,
            "https://cfnavi.org/post-sitemap1.xml": sitemap,
            "https://cfnavi.org/cat-clec/clec-guide/inv-1/": page,
        },
    )

    check = CfnaviSource(context).check()
    assert check.discovered == 1
    assert check.details["sitemap_urls"] == 1

    pull = CfnaviSource(context).pull()
    assert pull.fetched == 1
    identifier = hashlib.sha256(
        b"https://cfnavi.org/cat-clec/clec-guide/inv-1/"
    ).hexdigest()[:16]
    text_rel = f"web/cfnavi/text/{identifier}.txt"
    assert (context.snapshot_dir / text_rel).is_file()
    manifest = [
        json.loads(line)
        for line in (
            context.snapshot_dir / "web/cfnavi/manifest.jsonl"
        ).read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert manifest[-1]["text"] == text_rel
    assert manifest[-1]["url"] == "https://cfnavi.org/cat-clec/clec-guide/inv-1/"

    out = tmp_path / "dist"
    build_corpus.build(
        context.source_dir,
        out,
        overlay_dirs=[context.snapshot_dir],
        pack_version="2026-11-29.1",
    )
    rows = [
        json.loads(line)
        for line in (out / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert any(
        row["origin_url"] == "https://cfnavi.org/cat-clec/clec-guide/inv-1/"
        for row in rows
    )


# ---------------------------------------------------------------------------
# podcast / manual
# ---------------------------------------------------------------------------

def _podcast_feed(items: list[tuple[str, str]]) -> str:
    entries = "".join(
        f"<item><guid>{guid}</guid><title>{title}</title>"
        f"<pubDate>Sat, 28 Nov 2026 00:00:00 GMT</pubDate>"
        f"<link>https://example.com/{guid}</link>"
        f'<enclosure url="https://example.com/{guid}.m4a" type="audio/mp4"/>'
        "</item>"
        for guid, title in items
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss xmlns:atom="http://www.w3.org/2005/Atom"><channel>'
        "<title>CLEC</title>"
        '<atom:link href="https://anchor.fm/s/52db8e34/podcast/rss" rel="self"/>'
        f"{entries}</channel></rss>"
    )


def test_podcast_check_and_pull_new_guids(tmp_path):
    feed_rel = "sources/podcast/clec-main.xml"
    base_feed = _podcast_feed([("guid-1", "第一集"), ("guid-2", "第二集")])
    context, _fetcher = _context(tmp_path, {})
    (context.source_dir / "sources/podcast").mkdir(parents=True)
    (context.source_dir / feed_rel).write_text(
        _podcast_feed([("guid-1", "第一集")]), encoding="utf-8"
    )
    context.fetcher = FakeFetcher(
        {"https://anchor.fm/s/52db8e34/podcast/rss": base_feed}
    )

    check = PodcastSource(context).check()
    assert check.discovered == 1
    assert not context.snapshot_dir.exists()

    pull = PodcastSource(context).pull()
    assert pull.fetched >= 1
    assert pull.discovered == 1
    assert (context.snapshot_dir / feed_rel).read_text(encoding="utf-8") == base_feed
    candidates = [
        json.loads(line)
        for line in (
            context.snapshot_dir / "sources/podcast/episode-candidates.jsonl"
        ).read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert [row["guid"] for row in candidates] == ["guid-2"]
    assert (context.source_dir / feed_rel).read_text(encoding="utf-8") == (
        _podcast_feed([("guid-1", "第一集")])
    )


def test_podcast_known_set_unions_base_and_snapshot_feeds(tmp_path):
    context, _fetcher = _context(tmp_path, {})
    feed_rel = "sources/podcast/clec-main.xml"
    (context.source_dir / "sources/podcast").mkdir(parents=True)
    (context.source_dir / feed_rel).write_text(
        _podcast_feed([("guid-1", "第一集")]), encoding="utf-8"
    )
    (context.snapshot_dir / "sources/podcast").mkdir(parents=True)
    (context.snapshot_dir / feed_rel).write_text(
        _podcast_feed([("guid-2", "第二集")]), encoding="utf-8"
    )
    context.fetcher = FakeFetcher(
        {
            "https://anchor.fm/s/52db8e34/podcast/rss": _podcast_feed(
                [("guid-2", "第二集"), ("guid-3", "第三集")]
            )
        }
    )

    result = PodcastSource(context).check()
    assert result.discovered == 1
    assert result.details["candidates"][0]["guid"] == "guid-3"


def test_podcast_rate_limit_queues_feed_urls(tmp_path):
    context, _fetcher = _context(tmp_path, {})
    (context.source_dir / "sources/podcast").mkdir(parents=True)
    (context.source_dir / "sources/podcast/clec-main.xml").write_text(
        _podcast_feed([("guid-1", "第一集")]), encoding="utf-8"
    )
    context.fetcher = FakeFetcher(
        {
            "https://anchor.fm/s/52db8e34/podcast/rss": RateLimitError(
                "https://anchor.fm/s/52db8e34/podcast/rss"
            )
        }
    )

    result = PodcastSource(context).pull()
    assert result.rate_limited is True
    assert context.state.retry_urls(prefix="https://anchor.fm/") == [
        "https://anchor.fm/s/52db8e34/podcast/rss"
    ]


def test_manual_source_reports_counts_and_requires_manual_pull(tmp_path):
    context, _fetcher = _context(tmp_path, {})
    (context.source_dir / "sources/drive/text").mkdir(parents=True)
    (context.source_dir / "sources/drive/text/doc.txt").write_text("x", encoding="utf-8")
    (context.source_dir / "sources/drive/archive-transcripts").mkdir(parents=True)
    (
        context.source_dir / "sources/drive/archive-transcripts/00001-01.srt"
    ).write_text("x", encoding="utf-8")
    (context.source_dir / "text/local").mkdir(parents=True)
    (context.source_dir / "text/local/local.txt").write_text("x", encoding="utf-8")
    (context.source_dir / "transcripts/local-asr/work").mkdir(parents=True)
    (context.source_dir / "transcripts/podcast-asr/work2").mkdir(parents=True)
    (context.source_dir / "transcripts/quarantine").mkdir(parents=True)
    (context.source_dir / "transcripts/quarantine/bad.srt").write_text(
        "x", encoding="utf-8"
    )
    (context.source_dir / "STATUS.md").write_text(
        "# 状态\n\n核对日期：2026-11-07。\n", encoding="utf-8"
    )

    check = ManualSource(context).check()
    assert check.status == "ok"
    assert check.details["drive_text_files"] == 1
    assert check.details["drive_transcript_groups"] == 1
    assert check.details["local_text_files"] == 1
    assert check.details["local_asr_dirs"] == 1
    assert check.details["podcast_asr_dirs"] == 1
    assert check.details["quarantine_files"] == 1
    assert check.details["status_checked_date"] == "2026-11-07"
    assert check.details["guidance"]

    pull = ManualSource(context).pull()
    assert pull.status == "manual_required"
    assert pull.message.startswith("manual_required:")
    assert not context.snapshot_dir.exists()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_check_manual_json_and_state_file(tmp_path, capsys):
    source = tmp_path / "collection"
    source.mkdir()
    (source / "STATUS.md").write_text("核对日期：2026-11-07\n", encoding="utf-8")
    state_file = tmp_path / "state/ingest-state.json"
    snapshot = tmp_path / "snapshots"

    code = cli.main(
        [
            "check",
            "--source",
            "manual",
            "--source-dir",
            str(source),
            "--snapshot-dir",
            str(snapshot),
            "--state-file",
            str(state_file),
            "--json",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "check"
    assert payload["results"]["manual"]["status"] == "ok"
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["last_checked_at"]
    assert saved["sources"]["manual"]["last_success_at"]
    assert not snapshot.exists()


def test_cli_pull_rate_limit_exits_zero_and_persists_queue(tmp_path, capsys):
    source = tmp_path / "collection"
    source.mkdir()
    state_file = tmp_path / "state/ingest-state.json"
    snapshot = tmp_path / "snapshots"
    fetcher = FakeFetcher(
        {
            "https://clectw.com/videos?page=1": (
                '<a href="https://clectw.com/ep/ep-00001">a</a>'
                '<a href="https://clectw.com/ep/ep-00002">b</a>'
            ),
            "https://clectw.com/ep/ep-00001": RateLimitError(
                "https://clectw.com/ep/ep-00001"
            ),
            "https://clectw.com/ep/ep-00002": _episode_html("第二集"),
        }
    )

    code = cli.main(
        [
            "pull",
            "--source",
            "clectw",
            "--source-dir",
            str(source),
            "--snapshot-dir",
            str(snapshot),
            "--state-file",
            str(state_file),
            "--clectw-pages",
            "1",
            "--backfill-limit",
            "0",
            "--json",
        ],
        fetcher=fetcher,
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rate_limited"] is True
    assert payload["results"]["clectw"]["status"] == "rate_limited"
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert [row["url"] for row in saved["retry_queue"]] == [
        "https://clectw.com/ep/ep-00001",
        "https://clectw.com/ep/ep-00002",
    ]
    assert saved["sources"]["clectw"]["rate_limited_at"]


def test_cli_rejects_snapshot_or_state_inside_source_dir(tmp_path, capsys):
    source = tmp_path / "collection"
    source.mkdir()
    code = cli.main(
        [
            "check",
            "--source",
            "manual",
            "--source-dir",
            str(source),
            "--snapshot-dir",
            str(source / "snapshots"),
            "--state-file",
            str(tmp_path / "state.json"),
        ]
    )
    assert code == 2
    assert "source_dir" in capsys.readouterr().err

    code2 = cli.main(
        [
            "check",
            "--source",
            "manual",
            "--source-dir",
            str(source),
            "--snapshot-dir",
            str(tmp_path / "snapshots"),
            "--state-file",
            str(source / "ingest-state.json"),
        ]
    )
    assert code2 == 2
    assert "source_dir" in capsys.readouterr().err


def test_clec_md_real_local_git_first_and_second_pull(tmp_path):
    import subprocess

    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    source = tmp_path / "collection"
    snapshot = tmp_path / "snapshots"
    state_file = tmp_path / "state.json"

    def git(args, cwd=None):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)

    git(["init", "--bare", str(remote)])
    git(["clone", str(remote), str(work)])
    git(["config", "user.email", "test@example.com"], cwd=work)
    git(["config", "user.name", "Test"], cwd=work)
    (work / "knowledge").mkdir()
    (work / "knowledge/a.md").write_text("# A\n", encoding="utf-8")
    git(["add", "."], cwd=work)
    git(["commit", "-m", "init"], cwd=work)
    git(["push", "origin", "HEAD"], cwd=work)

    # Seed read-only collection checkout at commit 1
    git(["clone", str(remote), str(source / "sources/clec-md")])

    # Advance remote with commit 2
    (work / "knowledge/b.md").write_text("# B\n", encoding="utf-8")
    git(["add", "."], cwd=work)
    git(["commit", "-m", "second"], cwd=work)
    git(["push", "origin", "HEAD"], cwd=work)
    commit2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=work, text=True).strip()

    state = IngestState.load(state_file)
    ctx = SourceContext(
        source_dir=source,
        snapshot_dir=snapshot,
        state=state,
        fetcher=FakeFetcher({}),
    )
    first = ClecMdSource(ctx).pull()
    assert first.status == "ok"
    assert first.fetched == 1
    assert state.clec_md_base_commit == commit2
    assert (snapshot / "sources/clec-md/knowledge/b.md").is_file()
    # Read-only collection was NOT updated
    assert not (source / "sources/clec-md/knowledge/b.md").exists()

    # Advance remote with commit 3 and pull again into existing mirror
    (work / "knowledge/c.md").write_text("# C\n", encoding="utf-8")
    git(["add", "."], cwd=work)
    git(["commit", "-m", "third"], cwd=work)
    git(["push", "origin", "HEAD"], cwd=work)
    commit3 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=work, text=True).strip()

    second = ClecMdSource(ctx).pull()
    assert second.status == "ok"
    assert second.fetched == 1
    assert state.clec_md_base_commit == commit3
    assert (snapshot / "sources/clec-md/knowledge/c.md").is_file()


def test_partial_html_without_text_is_repaired_and_errors_fail_cli(tmp_path, capsys):
    source = tmp_path / "collection"
    snapshot = tmp_path / "snapshots"
    state_file = tmp_path / "state.json"
    # Simulate an interrupted write where only HTML landed without text
    (snapshot / "web/clectw/html/ep").mkdir(parents=True)
    (snapshot / "web/clectw/html/ep/ep-00099.html").write_text("<main>old</main>", encoding="utf-8")
    source.mkdir(parents=True)

    listing = '<main><a href="https://clectw.com/ep/ep-00099">ep 99</a></main>'
    fetcher = FakeFetcher(
        {
            "https://clectw.com/videos?page=1": listing,
            "https://clectw.com/ep/ep-00099": FetchError("boom", url="https://clectw.com/ep/ep-00099"),
        }
    )
    code = cli.main(
        [
            "pull",
            "--source",
            "clectw",
            "--source-dir",
            str(source),
            "--snapshot-dir",
            str(snapshot),
            "--state-file",
            str(state_file),
            "--clectw-pages",
            "1",
            "--backfill-limit",
            "0",
            "--json",
        ],
        fetcher=fetcher,
    )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["results"]["clectw"]["discovered"] == 1
    assert payload["results"]["clectw"]["status"] == "error"
