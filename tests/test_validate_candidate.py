"""Tests for the handoff candidate validator (no network, no real pack)."""

from __future__ import annotations

import hashlib
import json
import tarfile
from pathlib import Path

import pytest

from scripts.validate_candidate import (
    CLI_CHECKS,
    ValidationError,
    check_manifest,
    check_member,
    is_newer,
    load_manifest,
    select_staging_candidate,
    validate_pack,
    verify_archive,
    version_key,
)


def _manifest(**overrides):
    manifest = {
        "schema_version": 2,
        "pack_version": "2026-12-09.1",
        "sha256": "a" * 64,
        "size_bytes": 3,
        "counts": {"works": 1, "sources": 2, "passages": 3},
    }
    manifest.update(overrides)
    return manifest


def test_version_key_orders_numerically():
    assert version_key("2026-12-09.1") < version_key("2026-12-09.10")
    assert is_newer("2026-12-09.1", "2026-12-06.1")
    assert not is_newer("2026-12-06.1", "2026-12-09.1")
    assert not is_newer("2026-12-09.1", "2026-12-09.1")


@pytest.mark.parametrize("version", ["2026-12-09", "2026-12-9.1", "v1", "", None])
def test_version_key_rejects_bad_versions(version):
    with pytest.raises(ValidationError):
        version_key(version)


def test_check_manifest_accepts_valid():
    assert check_manifest(_manifest()) == "2026-12-09.1"


@pytest.mark.parametrize(
    "override",
    [
        {"schema_version": 1},
        {"pack_version": "2026-12-09"},
        {"sha256": "XYZ"},
        {"size_bytes": 0},
        {"size_bytes": True},
        {"counts": {"works": 1}},
    ],
)
def test_check_manifest_rejects_invalid(override):
    with pytest.raises(ValidationError):
        check_manifest(_manifest(**override))


def test_verify_archive_size_and_hash(tmp_path: Path):
    archive = tmp_path / "corpus.tar.zst"
    archive.write_bytes(b"abc")
    good = _manifest(sha256=hashlib.sha256(b"abc").hexdigest(), size_bytes=3)
    verify_archive(archive, good)
    with pytest.raises(ValidationError, match="size mismatch"):
        verify_archive(archive, {**good, "size_bytes": 4})
    with pytest.raises(ValidationError, match="sha256 mismatch"):
        verify_archive(archive, {**good, "sha256": "b" * 64})


def _member(name: str, **kwargs) -> tarfile.TarInfo:
    member = tarfile.TarInfo(name)
    member.type = kwargs.get("type", tarfile.REGTYPE)
    return member


def test_check_member_accepts_index_files():
    check_member(_member("index/meta.json"))
    check_member(_member("index/", type=tarfile.DIRTYPE))


@pytest.mark.parametrize(
    "name", ["../evil", "index/../evil", "/abs/path", "other/meta.json"]
)
def test_check_member_rejects_unsafe_paths(name):
    with pytest.raises(ValidationError):
        check_member(_member(name))


def test_check_member_rejects_links():
    with pytest.raises(ValidationError):
        check_member(_member("index/link", type=tarfile.SYMTYPE))


def test_select_staging_candidate_picks_newest_newer_tag():
    tags = [
        "corpus-2026-12-06.1",
        "handoff-2026-12-09.1",
        "handoff-2026-12-09.10",
        "handoff-2026-12-03.3",
        "handoff-notaversion",
        "unrelated",
    ]
    assert select_staging_candidate(tags, "2026-12-06.1") == (
        "2026-12-09.10",
        "handoff-2026-12-09.10",
    )


def test_select_staging_candidate_none_when_no_update():
    assert select_staging_candidate([], "2026-12-06.1") is None
    assert select_staging_candidate(["handoff-2026-12-06.1"], "2026-12-06.1") is None
    assert select_staging_candidate(["handoff-2026-12-03.3"], "2026-12-06.1") is None


def test_cli_checks_cover_ep54_and_historical_work():
    works = [work for work, _, _ in CLI_CHECKS]
    assert "talk-00054" in works
    assert "ep-00587" in works


def test_validate_pack_manifest_only(tmp_path: Path):
    archive_bytes = b"not-a-real-archive"
    (tmp_path / "corpus.tar.zst").write_bytes(archive_bytes)
    manifest = _manifest(
        sha256=hashlib.sha256(archive_bytes).hexdigest(),
        size_bytes=len(archive_bytes),
    )
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    summary = validate_pack(tmp_path, cli=False)
    assert summary["pack_version"] == "2026-12-09.1"
    assert summary["cli_checked"] is False
    # A tampered archive must fail even in manifest-only mode.
    (tmp_path / "corpus.tar.zst").write_bytes(b"tampered!")
    with pytest.raises(ValidationError):
        validate_pack(tmp_path, cli=False)


def test_validate_pack_resolves_relative_clec_path(tmp_path: Path, monkeypatch):
    # Regression: --clec ./clec must run even though Path("./clec") -> "clec".
    import scripts.validate_candidate as vc

    archive_bytes = b"x"
    (tmp_path / "corpus.tar.zst").write_bytes(archive_bytes)
    manifest = _manifest(
        sha256=hashlib.sha256(archive_bytes).hexdigest(),
        size_bytes=len(archive_bytes),
    )
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    seen = {}

    def fake_unpack(archive, dest):
        seen["dest"] = dest
        return dest / "index"

    def fake_check(clec_arg, index_dir, manifest_arg):
        seen["clec"] = clec_arg

    monkeypatch.setattr(vc, "unpack_archive", fake_unpack)
    monkeypatch.setattr(vc, "check_cli", fake_check)
    fake_clec = tmp_path / "clec"
    fake_clec.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    summary = vc.validate_pack(tmp_path, clec=Path("./clec"), cli=True)
    assert summary["cli_checked"] is True
    assert seen["clec"] == fake_clec.resolve()
    assert seen["clec"].is_absolute()


def test_load_manifest_missing(tmp_path: Path):
    with pytest.raises(ValidationError):
        load_manifest(tmp_path / "manifest.json")
