"""Tests for unique pack versions, overlay builds and manifest summaries."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import pytest

from etl import build_corpus, publish_manifest


# ---------------------------------------------------------------------------
# pack_version
# ---------------------------------------------------------------------------

def test_resolve_pack_version_defaults_and_increments():
    assert build_corpus.resolve_pack_version(today=date(2026, 11, 29)) == "2026-11-29.1"
    assert (
        build_corpus.resolve_pack_version(
            previous_meta={"pack_version": "2026-11-29"}, today=date(2026, 11, 29)
        )
        == "2026-11-29.2"
    )
    assert (
        build_corpus.resolve_pack_version(
            previous_meta={"pack_version": "2026-11-29.1"}, today=date(2026, 11, 29)
        )
        == "2026-11-29.2"
    )
    assert (
        build_corpus.resolve_pack_version(
            previous_meta={"pack_version": "2026-11-29.9"}, today=date(2026, 11, 29)
        )
        == "2026-11-29.10"
    )
    assert (
        build_corpus.resolve_pack_version(
            previous_meta={"pack_version": "2026-11-28.4"}, today=date(2026, 11, 29)
        )
        == "2026-11-29.1"
    )


def test_resolve_pack_version_rejects_empty_and_reused_explicit_value():
    assert build_corpus.resolve_pack_version("2026-11-29.5") == "2026-11-29.5"
    with pytest.raises(ValueError):
        build_corpus.resolve_pack_version("   ")
    with pytest.raises(ValueError):
        build_corpus.resolve_pack_version(
            "2026-11-29.1", {"pack_version": "2026-11-29.1"}
        )


def test_make_meta_latest_date_and_version():
    passages = [
        {"kind": "doc", "quality": 1, "work_id": "a", "source_id": "a1", "date": "2024-01-02"},
        {"kind": "summary", "quality": 3, "work_id": "b", "source_id": "b1", "date": "2026-11-28"},
        {"kind": "doc", "quality": 1, "work_id": "c", "source_id": "c1", "date": None},
    ]
    meta = build_corpus.make_meta(passages, "2026-11-29.7")
    assert meta["pack_version"] == "2026-11-29.7"
    assert meta["latest_date"] == "2026-11-28"


def test_make_meta_omits_latest_date_when_no_dates():
    passages = [
        {"kind": "doc", "quality": 1, "work_id": "a", "source_id": "a1", "date": None}
    ]
    assert "latest_date" not in build_corpus.make_meta(passages, "2026-11-29.1")


# ---------------------------------------------------------------------------
# Overlay build
# ---------------------------------------------------------------------------

def _clectw_summary(episode: str, title: str, date_text: str, body: str) -> str:
    return (
        f"来源: https://clectw.com/ep/{episode}\n"
        "采集时间: 2026-11-06 20:11:20 +0800\n\n"
        "播完自動接下一集\n"
        f"長篇 {episode.split('-')[-1]} {date_text} · 6:27 收藏\n"
        f"【{episode.split('-')[-1]}】{title}\n"
        "📰 本集週報\n本週課程概述\n"
        f"{body}\n"
        "※ 本週報由 AI 依影片逐字稿整理，僅供參考。\n"
    )


def _make_base_collection(root: Path) -> None:
    (root / "web/clectw/text/ep").mkdir(parents=True)
    (root / "web/clectw/transcripts").mkdir(parents=True)
    (root / "web/cfnavi/text").mkdir(parents=True)
    (root / "web/cfnavi/html").mkdir(parents=True)
    (root / "web/clec168/text/blog").mkdir(parents=True)
    (root / "web/clec168/html/blog").mkdir(parents=True)

    (root / "web/clectw/text/ep/ep-00001.txt").write_text(
        _clectw_summary(
            "ep-00001",
            "第一集摘要",
            "2024年6月15日",
            "這是摘要內容，討論長期投資與資產配置。" * 10,
        ),
        encoding="utf-8",
    )
    (root / "web/clectw/transcripts/ep-00001.txt").write_text(
        "舊版逐字稿內容，討論長期持有的紀律。" * 30, encoding="utf-8"
    )

    (root / "web/cfnavi/text/baseid.txt").write_text(
        "来源: https://cfnavi.org/cat-clec/base/\n\n"
        "基礎摘要標題\n\n"
        + "基礎摘要正文，討論資產配置與風險控制。\n" * 15,
        encoding="utf-8",
    )
    (root / "web/cfnavi/html/baseid.html").write_text(
        "<html><head><title>基礎摘要</title></head><body></body></html>",
        encoding="utf-8",
    )
    (root / "web/cfnavi/manifest.jsonl").write_text(
        json.dumps(
            {
                "url": "https://cfnavi.org/cat-clec/base/",
                "text": "collection/web/cfnavi/text/baseid.txt",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    (root / "web/clec168/text/blog/post.txt").write_text(
        "来源: https://clec168.com/blog/post\n\n"
        + "這是部落格正文，討論退休規劃與現金流。" * 15,
        encoding="utf-8",
    )
    (root / "web/clec168/html/blog/post.html").write_text(
        "<html><head><title>基礎部落格標題</title></head><body></body></html>",
        encoding="utf-8",
    )


def _make_overlay(overlay: Path) -> None:
    (overlay / "web/clectw/text/ep").mkdir(parents=True)
    (overlay / "web/clectw/transcripts").mkdir(parents=True)
    (overlay / "web/cfnavi/text").mkdir(parents=True)
    (overlay / "web/clec168/html/blog").mkdir(parents=True)

    (overlay / "web/clectw/transcripts/ep-00001.txt").write_text(
        "新版逐字稿內容，討論再平衡與槓桿配置。" * 30, encoding="utf-8"
    )
    (overlay / "web/clectw/text/ep/ep-00002.txt").write_text(
        _clectw_summary(
            "ep-00002",
            "第二集摘要",
            "2026年11月28日",
            "第二集摘要討論退休提領與現金流規劃。" * 10,
        ),
        encoding="utf-8",
    )
    (overlay / "web/clectw/transcripts/ep-00002.txt").write_text(
        "第二集逐字稿內容，討論退休提領與現金流。" * 30, encoding="utf-8"
    )

    (overlay / "web/cfnavi/text/baseid.txt").write_text(
        "来源: https://cfnavi.org/cat-clec/base-updated/\n\n"
        "覆蓋後的摘要標題\n\n"
        + "覆蓋後的摘要正文，討論再平衡與現金水位。\n" * 15,
        encoding="utf-8",
    )
    (overlay / "web/cfnavi/text/newid.txt").write_text(
        "来源: https://cfnavi.org/cat-clec/new/\n\n"
        "新增的摘要標題\n\n"
        + "新增的摘要正文，討論 QQQ 與長期投資。\n" * 15,
        encoding="utf-8",
    )
    (overlay / "web/cfnavi/manifest.jsonl").write_text(
        "\n".join(
            json.dumps(row, ensure_ascii=False)
            for row in (
                {
                    "url": "https://cfnavi.org/cat-clec/base-updated/",
                    "text": "snapshots/web/cfnavi/text/baseid.txt",
                },
                {
                    "url": "https://cfnavi.org/cat-clec/new/",
                    "text": "snapshots/web/cfnavi/text/newid.txt",
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )

    (overlay / "web/clec168/html/blog/post.html").write_text(
        "<html><head><title>覆蓋後的部落格標題</title></head><body></body></html>",
        encoding="utf-8",
    )


def test_overlay_build_prefers_newer_files_and_keeps_relative_paths(tmp_path):
    root = tmp_path / "collection"
    overlay = tmp_path / "snapshots"
    _make_base_collection(root)
    _make_overlay(overlay)
    out = tmp_path / "dist"

    build_corpus.build(
        root, out, overlay_dirs=[overlay], pack_version="2026-11-29.1"
    )
    rows = [
        json.loads(line)
        for line in (out / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    by_source = {}
    for row in rows:
        by_source.setdefault(row["source_id"], []).append(row)

    old_transcript = "".join(
        row["body"] for row in by_source["clectw_tr_ep-00001"]
    )
    assert "新版逐字稿" in old_transcript
    assert "舊版逐字稿" not in old_transcript

    assert "clectw_tr_ep-00002" in by_source

    builder = build_corpus.Builder(root, [overlay])
    builder.read_clectw_transcripts()
    paths = {doc["source_id"]: doc["source_path"] for doc in builder.docs}
    assert paths["clectw_tr_ep-00001"] == "web/clectw/transcripts/ep-00001.txt"
    assert paths["clectw_tr_ep-00002"] == "web/clectw/transcripts/ep-00002.txt"

    cfnavi_origins = {
        row["origin_url"] for row in rows if row["source_id"].startswith("cfnavi_")
    }
    assert "https://cfnavi.org/cat-clec/base-updated/" in cfnavi_origins
    assert "https://cfnavi.org/cat-clec/new/" in cfnavi_origins
    assert "https://cfnavi.org/cat-clec/base/" not in cfnavi_origins

    clec168_titles = {
        row["title"] for row in rows if row["source_id"].startswith("c168_blog_")
    }
    assert "覆蓋後的部落格標題" in clec168_titles
    assert "基礎部落格標題" not in clec168_titles

    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    assert meta["pack_version"] == "2026-11-29.1"
    assert meta["latest_date"] == "2026-11-28"


def test_later_overlay_wins(tmp_path):
    root = tmp_path / "collection"
    first = tmp_path / "first"
    second = tmp_path / "second"
    _make_base_collection(root)
    _make_overlay(first)
    (second / "web/clectw/transcripts").mkdir(parents=True)
    (second / "web/clectw/transcripts/ep-00001.txt").write_text(
        "第二層覆蓋逐字稿，討論最終版本。" * 30, encoding="utf-8"
    )
    out = tmp_path / "dist"

    build_corpus.build(root, out, overlay_dirs=[first, second], pack_version="v1")
    rows = [
        json.loads(line)
        for line in (out / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    transcript = "".join(
        row["body"] for row in rows if row["source_id"] == "clectw_tr_ep-00001"
    )
    assert "第二層覆蓋逐字稿" in transcript
    assert "新版逐字稿" not in transcript


def test_overlay_local_text_and_asr_readers(tmp_path):
    root = tmp_path / "collection"
    overlay = tmp_path / "snapshots"
    (root / "text/local").mkdir(parents=True)
    (root / "transcripts/local-asr/work").mkdir(parents=True)
    (overlay / "text/local").mkdir(parents=True)
    (overlay / "transcripts/local-asr/work").mkdir(parents=True)

    (root / "text/local/講義.txt").write_text(
        "舊版本地講義內容，討論資產配置。" * 10, encoding="utf-8"
    )
    (overlay / "text/local/講義.txt").write_text(
        "新版本地講義內容，討論退休現金流。" * 10, encoding="utf-8"
    )
    (overlay / "text/local/origin-map.json").write_text(
        '{"text/local/講義.txt": "https://example.com/share/abc"}', encoding="utf-8"
    )

    def srt(text: str) -> str:
        blocks = []
        for index in range(10):
            start = index * 2
            blocks.append(
                f"{index + 1}\n"
                f"00:00:{start:02d},000 --> 00:00:{start + 2:02d},000\n"
                f"{text}"
            )
        return "\n\n".join(blocks)

    (root / "transcripts/local-asr/work/audio.srt").write_text(
        srt("舊版 ASR 逐字稿內容，討論投資紀律。"), encoding="utf-8"
    )
    (overlay / "transcripts/local-asr/work/audio.srt").write_text(
        srt("新版 ASR 逐字稿內容，討論再平衡策略。"), encoding="utf-8"
    )

    builder = build_corpus.Builder(root, [overlay])
    builder.read_local_text()
    builder.read_asr_transcripts()
    local = next(doc for doc in builder.docs if doc["source_type"] == "local_text")
    asr = next(doc for doc in builder.docs if doc["source_type"] == "asr_transcripts")
    assert "新版本地講義" in local["text"]
    assert "舊版本地講義" not in local["text"]
    assert "新版 ASR 逐字稿" in asr["text"]
    assert "舊版 ASR 逐字稿" not in asr["text"]
    assert local["source_path"] == "text/local/講義.txt"
    assert local["origin_url"] == "https://example.com/share/abc"
    assert asr["source_path"] == "transcripts/local-asr/work/audio.srt"


def test_build_auto_increments_version_from_previous_meta(tmp_path):
    root = tmp_path / "collection"
    (root / "web/clectw/text/ep").mkdir(parents=True)
    (root / "web/clectw/transcripts").mkdir(parents=True)
    out = tmp_path / "dist"
    previous = {"pack_version": date.today().isoformat() + ".1"}

    result = build_corpus.build(root, out, previous_meta=previous)
    assert result["pack_version"] == date.today().isoformat() + ".2"
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    assert meta["pack_version"] == result["pack_version"]
    assert "latest_date" not in meta


def test_build_cli_previous_meta_and_overlay_flags(tmp_path, capsys):
    root = tmp_path / "collection"
    (root / "web/clectw/text/ep").mkdir(parents=True)
    (root / "web/clectw/transcripts").mkdir(parents=True)
    overlay = tmp_path / "snapshots"
    overlay.mkdir()
    out = tmp_path / "dist"
    previous = tmp_path / "previous-meta.json"
    previous.write_text(
        json.dumps({"pack_version": date.today().isoformat() + ".1"}),
        encoding="utf-8",
    )

    code = build_corpus.main(
        [
            "--source-dir",
            str(root),
            "--out-dir",
            str(out),
            "--previous-meta",
            str(previous),
            "--overlay-dir",
            str(overlay),
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pack_version"] == date.today().isoformat() + ".2"
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    stats = json.loads((out / "build-stats.json").read_text(encoding="utf-8"))
    assert meta["pack_version"] == date.today().isoformat() + ".2"
    assert stats["overlay_dirs"] == [str(overlay)]


def test_build_reads_existing_out_meta_for_next_version(tmp_path):
    root = tmp_path / "collection"
    (root / "web/clectw/text/ep").mkdir(parents=True)
    (root / "web/clectw/transcripts").mkdir(parents=True)
    out = tmp_path / "dist"

    first = build_corpus.build(root, out)
    second = build_corpus.build(root, out)

    assert first["pack_version"] == date.today().isoformat() + ".1"
    assert second["pack_version"] == date.today().isoformat() + ".2"


# ---------------------------------------------------------------------------
# Manifest update summary
# ---------------------------------------------------------------------------

META = {
    "schema_version": 2,
    "pack_name": "clec",
    "pack_version": "2026-11-29.2",
    "built_at": "2026-11-29T04:47:32Z",
    "latest_date": "2026-11-28",
    "counts": {"works": 2829, "sources": 5371, "passages": 50830},
    "known_gaps": ["gap"],
}


def _write_archive(tmp_path: Path) -> Path:
    archive = tmp_path / "corpus.tar.zst"
    archive.write_bytes(b"clec corpus archive\n" * 100)
    return archive


def test_manifest_default_tag_and_lightweight_summary(tmp_path):
    archive = _write_archive(tmp_path)
    previous = {
        "schema_version": 2,
        "pack_name": "clec",
        "pack_version": "2026-11-29.1",
        "built_at": "2026-11-28T04:47:32Z",
        "counts": {"works": 2817, "sources": 5359, "passages": 50646},
        "known_gaps": [],
    }

    manifest = publish_manifest.build_manifest(
        archive=archive,
        meta=META,
        previous_manifest=previous,
    )

    assert manifest["archive_url"] == (
        "https://github.com/Centurybbx/clec-corpus/releases/download/"
        "corpus-2026-11-29.2/corpus.tar.zst"
    )
    assert manifest["latest_date"] == "2026-11-28"
    assert manifest["summary"] == "作品 +12，段落 +184（截至 2026-11-28）"
    assert manifest["delta"] == {
        "previous_version": "2026-11-29.1",
        "works": 12,
        "sources": 12,
        "passages": 184,
    }
    assert list(manifest)[-3:] == ["latest_date", "summary", "delta"]


def test_manifest_recompile_summary_and_delta_validation(tmp_path):
    archive = _write_archive(tmp_path)
    previous = {
        "pack_version": "2026-11-29.1",
        "counts": dict(META["counts"]),
    }
    manifest = publish_manifest.build_manifest(
        archive=archive, meta=META, previous_manifest=previous
    )
    assert manifest["summary"] == "内容重编（作品/段落总数无变化）"
    assert manifest["delta"]["works"] == 0

    same_version = {"pack_version": META["pack_version"], "counts": META["counts"]}
    with pytest.raises(publish_manifest.ManifestError):
        publish_manifest.build_manifest(
            archive=archive, meta=META, previous_manifest=same_version
        )


def test_manifest_rejects_mismatched_corpus_tag(tmp_path):
    archive = _write_archive(tmp_path)
    with pytest.raises(publish_manifest.ManifestError):
        publish_manifest.build_manifest(
            archive=archive, meta=META, tag="corpus-2026-11-29.1"
        )
    with pytest.raises(publish_manifest.ManifestError):
        publish_manifest.build_manifest(archive=archive, meta=META, tag="   ")
    with pytest.raises(publish_manifest.ManifestError):
        publish_manifest.build_manifest(archive=archive, meta=META, tag="latest")


def test_build_rejects_out_dir_inside_source_dir(tmp_path):
    source = tmp_path / "collection"
    (source / "web/clectw").mkdir(parents=True)
    with pytest.raises(ValueError, match="out_dir"):
        build_corpus.build(source, source / "dist")


def test_clec_md_git_mirror_overlay_honors_deletions(tmp_path):
    source = tmp_path / "collection"
    overlay = tmp_path / "snapshots"
    out = tmp_path / "dist"

    base_kb = source / "sources/clec-md/knowledge/asset-allocation"
    base_kb.mkdir(parents=True)
    (base_kb / "deleted-doc.md").write_text(
        "---\ntitle: Deleted Old Doc\ncategory: asset-allocation\ndate: 2024-01-01\n---\n"
        "这是一段会被上游删除的旧文档内容，需要超过一百个字才能确保通过切段和长度检查，验证完整镜像覆盖时不会把已删除文件重新拉回来。" * 2,
        encoding="utf-8",
    )

    # Simulate a complete git mirror in overlay without deleted-doc.md, only new-doc.md
    mirror_kb = overlay / "sources/clec-md/knowledge/asset-allocation"
    mirror_kb.mkdir(parents=True)
    (overlay / "sources/clec-md/.git").mkdir(parents=True)
    (mirror_kb / "new-doc.md").write_text(
        "---\ntitle: Renamed New Doc\ncategory: asset-allocation\ndate: 2026-11-28\n---\n"
        "这是一段上游重命名后的新文档内容，长度同样超过一百个字，用来确认完整镜像覆盖后旧文档不会在最终语料包里复活。" * 2,
        encoding="utf-8",
    )

    build_corpus.build(source, out, overlay_dirs=[overlay], pack_version="2026-11-29.1")
    rows = [
        json.loads(line)
        for line in (out / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    titles = {row["title"] for row in rows}
    assert "Renamed New Doc" in titles
    assert "Deleted Old Doc" not in titles


def test_manifest_cli_previous_manifest_and_explicit_summary(tmp_path):
    archive = _write_archive(tmp_path)
    meta_path = tmp_path / "meta.json"
    meta_path.write_text(json.dumps(META, ensure_ascii=False), encoding="utf-8")
    previous_path = tmp_path / "previous-meta.json"
    previous_path.write_text(
        json.dumps(
            {
                "pack_version": "2026-11-29.1",
                "counts": {"works": 2817, "sources": 5359, "passages": 50646},
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "manifest.json"

    code = publish_manifest.main(
        [
            "--archive",
            str(archive),
            "--meta",
            str(meta_path),
            "--previous-manifest",
            str(previous_path),
            "--summary",
            "自訂更新摘要",
            "--latest-date",
            "2026-11-28",
            "--out",
            str(out),
        ]
    )

    assert code == 0
    manifest = json.loads(out.read_text(encoding="utf-8"))
    assert manifest["summary"] == "自訂更新摘要"
    assert manifest["latest_date"] == "2026-11-28"
    assert manifest["delta"]["passages"] == 184
    assert manifest["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
