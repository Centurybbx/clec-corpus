"""Generate the release manifest for a packed CLEC corpus.

Usage:
    python3 -m etl.publish_manifest \
        --archive dist/corpus.tar.zst \
        --meta dist/meta.json \
        --tag corpus-2026-11-24 \
        --repo Centurybbx/clec-corpus \
        --out dist/manifest.json

The archive is streamed through SHA-256, so multi-gigabyte packs never have to
be loaded into memory.  ``dist/meta.json`` must use ``schema_version`` 2; the
release manifest copies its pack identity and statistics verbatim.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

SCHEMA_VERSION = 2
DEFAULT_REPO = "Centurybbx/clec-corpus"
CHUNK_SIZE = 1024 * 1024
REQUIRED_META_FIELDS = ("pack_name", "pack_version", "built_at")
COUNT_FIELDS = ("works", "sources", "passages")
LATEST_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ManifestError(Exception):
    """Raised when a release manifest cannot be generated."""


def sha256_and_size(path: Path) -> tuple[str, int]:
    """Stream *path* and return its lowercase SHA-256 hex digest and size."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK_SIZE), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def load_meta(path: Path) -> dict:
    """Read and validate a corpus ``meta.json`` document."""
    if not path.is_file():
        raise ManifestError(f"meta file not found: {path}")
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        raise ManifestError(f"meta file is not valid UTF-8: {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ManifestError(f"meta file is not valid JSON: {path}: {exc}") from exc
    except OSError as exc:
        raise ManifestError(f"cannot read meta file: {path}: {exc}") from exc

    if not isinstance(meta, dict):
        raise ManifestError(f"meta file must contain a JSON object: {path}")

    version = meta.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ManifestError(
            f"unsupported meta schema_version {version!r} in {path}; "
            f"expected {SCHEMA_VERSION}"
        )

    for field in REQUIRED_META_FIELDS:
        value = meta.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ManifestError(f"meta file is missing a valid {field!r}: {path}")
    if not isinstance(meta.get("counts"), dict):
        raise ManifestError(f"meta file is missing a valid 'counts' object: {path}")
    if not isinstance(meta.get("known_gaps"), list):
        raise ManifestError(f"meta file is missing a valid 'known_gaps' list: {path}")
    return meta


def load_previous_manifest(path: Path) -> dict:
    """Read a previous ``manifest.json`` or ``meta.json`` for delta counts."""
    if not path.is_file():
        raise ManifestError(f"previous manifest not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
        raise ManifestError(f"cannot read previous manifest: {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ManifestError(f"previous manifest must contain a JSON object: {path}")
    version = payload.get("pack_version")
    if not isinstance(version, str) or not version.strip():
        raise ManifestError(f"previous manifest is missing a valid 'pack_version': {path}")
    counts = payload.get("counts")
    if not isinstance(counts, dict):
        raise ManifestError(f"previous manifest is missing a valid 'counts' object: {path}")
    for field in COUNT_FIELDS:
        value = counts.get(field)
        if not isinstance(value, int) or isinstance(value, bool):
            raise ManifestError(
                f"previous manifest is missing an integer counts.{field}: {path}"
            )
    return payload


def _count(counts: dict, field: str) -> int:
    value = counts.get(field)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ManifestError(f"counts.{field} must be an integer")
    return value


def summarize_delta(delta: dict, latest_date: str = "") -> str:
    """Build a concise Chinese update summary from a count delta."""
    parts = []
    if delta.get("works"):
        parts.append(f"作品 {delta['works']:+d}")
    if delta.get("passages"):
        parts.append(f"段落 {delta['passages']:+d}")
    if not parts:
        return "内容重编（作品/段落总数无变化）"
    summary = "，".join(parts)
    if latest_date:
        summary += f"（截至 {latest_date}）"
    return summary


def build_delta(meta: dict, previous_manifest: dict) -> dict:
    previous_version = str(previous_manifest.get("pack_version") or "").strip()
    if not previous_version:
        raise ManifestError("previous manifest is missing a valid 'pack_version'")
    if previous_version == meta["pack_version"]:
        raise ManifestError(
            f"previous manifest already uses pack_version {previous_version!r}"
        )
    previous_counts = previous_manifest["counts"]
    current_counts = meta["counts"]
    return {
        "previous_version": previous_version,
        "works": _count(current_counts, "works") - _count(previous_counts, "works"),
        "sources": _count(current_counts, "sources") - _count(previous_counts, "sources"),
        "passages": _count(current_counts, "passages") - _count(previous_counts, "passages"),
    }


def default_archive_url(repo: str, tag: str, archive_name: str) -> str:
    return f"https://github.com/{repo}/releases/download/{tag}/{archive_name}"


def build_manifest(
    *,
    archive: Path,
    meta: dict,
    tag: str | None = None,
    repo: str = DEFAULT_REPO,
    mirrors: list[str] | None = None,
    archive_url: str | None = None,
    previous_manifest: dict | None = None,
    summary: str | None = None,
    latest_date: str | None = None,
) -> dict:
    """Build the release manifest payload for *archive* and *meta*.

    ``tag`` defaults to ``corpus-<pack_version>``.  When it is a
    ``corpus-...`` tag it must match ``meta['pack_version']`` so the archive,
    ``meta.json`` and GitHub Release can never drift apart.
    """
    if not archive.is_file():
        raise ManifestError(f"archive not found: {archive}")
    expected_tag = f"corpus-{meta['pack_version']}"
    resolved_tag = expected_tag if tag is None else str(tag).strip()
    if not resolved_tag:
        raise ManifestError("release tag must not be empty")
    if resolved_tag != expected_tag:
        raise ManifestError(
            f"release tag {resolved_tag!r} does not match "
            f"meta pack_version {meta['pack_version']!r} (expected {expected_tag!r})"
        )
    if not repo.strip():
        raise ManifestError("repository must not be empty")

    latest_value = latest_date if latest_date is not None else meta.get("latest_date")
    resolved_latest = "" if latest_value is None else str(latest_value).strip()
    if resolved_latest and not LATEST_DATE_RE.match(resolved_latest):
        raise ManifestError(f"latest_date must use YYYY-MM-DD: {resolved_latest!r}")

    delta = None
    if previous_manifest is not None:
        if isinstance(previous_manifest, (str, Path)):
            previous_manifest = load_previous_manifest(Path(previous_manifest))
        delta = build_delta(meta, previous_manifest)
    resolved_summary = "" if summary is None else str(summary).strip()
    if not resolved_summary and delta is not None:
        resolved_summary = summarize_delta(delta, resolved_latest)

    sha256, size_bytes = sha256_and_size(archive)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "pack_name": meta["pack_name"],
        "pack_version": meta["pack_version"],
        "built_at": meta["built_at"],
        "archive_url": archive_url or default_archive_url(repo, resolved_tag, archive.name),
        "mirrors": list(mirrors or []),
        "sha256": sha256,
        "size_bytes": size_bytes,
        "counts": meta["counts"],
        "known_gaps": meta["known_gaps"],
    }
    # Optional keys are appended only when present, preserving the historical
    # manifest key order for existing callers.
    if resolved_latest:
        manifest["latest_date"] = resolved_latest
    if resolved_summary:
        manifest["summary"] = resolved_summary
    if delta is not None:
        manifest["delta"] = delta
    return manifest


def write_manifest(path: Path, manifest: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--archive", type=Path, required=True, help="packed corpus archive")
    parser.add_argument("--meta", type=Path, required=True, help="dist/meta.json")
    parser.add_argument(
        "--tag",
        default=None,
        help="GitHub Release tag (default: corpus-<pack_version>)",
    )
    parser.add_argument(
        "--previous-manifest",
        type=Path,
        default=None,
        help="previous manifest.json or meta.json used for delta/summary",
    )
    parser.add_argument("--summary", default=None, help="explicit update summary")
    parser.add_argument(
        "--latest-date",
        default=None,
        help="latest content date (default: meta.json latest_date)",
    )
    parser.add_argument("--repo", default=DEFAULT_REPO, help="GitHub repository (owner/name)")
    parser.add_argument(
        "--mirror",
        action="append",
        default=[],
        dest="mirrors",
        metavar="URL",
        help="extra download mirror (repeatable)",
    )
    parser.add_argument("--archive-url", default=None, help="override the archive download URL")
    parser.add_argument("--out", type=Path, required=True, help="output manifest path")
    args = parser.parse_args(argv)

    try:
        meta = load_meta(args.meta)
        previous_manifest = (
            load_previous_manifest(args.previous_manifest)
            if args.previous_manifest is not None
            else None
        )
        manifest = build_manifest(
            archive=args.archive,
            meta=meta,
            tag=args.tag,
            repo=args.repo,
            mirrors=args.mirrors,
            archive_url=args.archive_url,
            previous_manifest=previous_manifest,
            summary=args.summary,
            latest_date=args.latest_date,
        )
        write_manifest(args.out, manifest)
    except ManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "manifest": str(args.out),
                "archive": str(args.archive),
                "sha256": manifest["sha256"],
                "size_bytes": manifest["size_bytes"],
                "archive_url": manifest["archive_url"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
