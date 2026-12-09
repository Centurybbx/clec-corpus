"""Validate a prebuilt CLEC corpus pack received through the handoff bucket.

The pack (``corpus.tar.zst`` + ``manifest.json``) is produced by an authorized
builder outside GitHub Actions and handed off through an S3-compatible
bucket.  This script is the read-only gate every candidate must pass before
the publish job may create a GitHub Release:

* manifest schema, pack version, byte size and SHA-256 must all agree;
* the archive must contain only regular files/directories under ``index/``;
* ``clec stats`` must reproduce the manifest version and counts;
* ``clec search``/``read`` must round-trip EP54 (``talk-00054``) and one
  historical passage (``ep-00587``) with consistent ``origin_url`` values.

It never publishes anything and never fetches corpus sources.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

SCHEMA_VERSION = 2
PACK_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.\d+$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
CHUNK_SIZE = 1024 * 1024

# (work_id, search query, expected origin_url)
CLI_CHECKS = [
    ("talk-00054", "資產配置", "https://clectw.com/ep/talk-00054"),
    ("ep-00587", "質押", "https://clectw.com/ep/ep-00587"),
]


class ValidationError(Exception):
    """Raised when a candidate pack fails validation."""


def version_key(version: str) -> tuple[int, ...]:
    """Return a comparable key for a ``YYYY-MM-DD.N`` pack version."""
    if not PACK_VERSION_RE.match(version or ""):
        raise ValidationError(f"invalid pack version: {version!r}")
    date, _, suffix = version.partition(".")
    year, month, day = (int(part) for part in date.split("-"))
    return (year, month, day, int(suffix))


def is_newer(candidate: str, current: str) -> bool:
    """True when *candidate* is a strictly newer pack than *current*."""
    return version_key(candidate) > version_key(current)


def select_staging_candidate(tags, latest_version: str):
    """Pick the newest ``handoff-<version>`` staging tag newer than *latest_version*.

    Returns ``(pack_version, tag)`` or ``None`` when no staging release is
    newer than the currently published pack (the no-update case).
    """
    latest_key = version_key(latest_version)
    best = None
    for tag in tags or []:
        if not isinstance(tag, str) or not tag.startswith("handoff-"):
            continue
        version = tag[len("handoff-"):]
        try:
            key = version_key(version)
        except ValidationError:
            continue
        if key <= latest_key:
            continue
        if best is None or key > best[0]:
            best = (key, version, tag)
    if best is None:
        return None
    return best[1], best[2]


def load_manifest(path: Path) -> dict:
    if not path.is_file():
        raise ValidationError(f"manifest not found: {path}")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
        raise ValidationError(f"manifest is not valid JSON: {path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValidationError(f"manifest must be a JSON object: {path}")
    return manifest


def check_manifest(manifest: dict) -> str:
    """Validate manifest fields and return the pack version."""
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise ValidationError(
            f"unsupported schema_version {manifest.get('schema_version')!r}; "
            f"expected {SCHEMA_VERSION}"
        )
    version = manifest.get("pack_version")
    if not isinstance(version, str) or not PACK_VERSION_RE.match(version):
        raise ValidationError(f"invalid pack_version: {version!r}")
    digest = manifest.get("sha256")
    if not isinstance(digest, str) or not SHA256_RE.match(digest):
        raise ValidationError(f"invalid sha256: {digest!r}")
    size = manifest.get("size_bytes")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise ValidationError(f"invalid size_bytes: {size!r}")
    counts = manifest.get("counts")
    if not isinstance(counts, dict) or not all(
        isinstance(counts.get(field), int) for field in ("works", "sources", "passages")
    ):
        raise ValidationError("manifest counts must include integer works/sources/passages")
    return version


def verify_archive(archive: Path, manifest: dict) -> None:
    """Stream-check the archive byte size and SHA-256 against the manifest."""
    if not archive.is_file():
        raise ValidationError(f"archive not found: {archive}")
    digest = hashlib.sha256()
    size = 0
    with archive.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK_SIZE), b""):
            digest.update(block)
            size += len(block)
    if size != manifest["size_bytes"]:
        raise ValidationError(
            f"size mismatch: archive has {size} bytes, manifest says {manifest['size_bytes']}"
        )
    actual = digest.hexdigest()
    if actual != manifest["sha256"]:
        raise ValidationError(
            f"sha256 mismatch: archive is {actual}, manifest says {manifest['sha256']}"
        )


def check_member(member: tarfile.TarInfo) -> None:
    """Reject archive members outside ``index/`` or non-regular entries."""
    name = member.name
    parts = Path(name).parts
    if name.startswith("/") or ".." in parts or not name.startswith("index/"):
        raise ValidationError(f"unsafe archive member path: {name!r}")
    if not (member.isfile() or member.isdir()):
        raise ValidationError(f"non-regular archive member: {name!r}")


def unpack_archive(archive: Path, dest: Path) -> Path:
    """Decompress, member-check, then safely unpack; return the index dir."""
    tar_path = dest / "corpus.tar"
    dest.mkdir(parents=True, exist_ok=True)
    with tar_path.open("wb") as out:
        result = subprocess.run(
            ["zstd", "-dc", str(archive)], stdout=out, stderr=subprocess.PIPE
        )
    if result.returncode != 0:
        raise ValidationError(f"zstd decompression failed: {result.stderr.decode(errors='replace')}")
    with tarfile.open(tar_path) as tar:
        for member in tar.getmembers():
            check_member(member)
        index_dir = dest / "index"
        tar.extractall(dest, filter="data")
    tar_path.unlink(missing_ok=True)
    if not (index_dir / "meta.json").is_file():
        raise ValidationError(f"unpacked index is missing meta.json: {index_dir}")
    return index_dir


def run_cli(clec: Path, index_dir: Path, *args: str) -> dict:
    env_prefix = [f"CLEC_INDEX_DIR={index_dir}"]
    result = subprocess.run(
        ["env", *env_prefix, str(clec), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ValidationError(
            f"clec {' '.join(args)} failed (exit {result.returncode}): {result.stderr.strip()}"
        )
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"clec {' '.join(args)} did not return JSON: {exc}") from exc


def check_cli(clec: Path, index_dir: Path, manifest: dict) -> None:
    stats = run_cli(clec, index_dir, "stats", "--json")
    if stats.get("pack_version") != manifest["pack_version"]:
        raise ValidationError(
            f"stats pack_version {stats.get('pack_version')!r} != manifest {manifest['pack_version']!r}"
        )
    if stats.get("counts") != manifest["counts"]:
        raise ValidationError("stats counts do not match manifest counts")
    for work_id, query, origin_url in CLI_CHECKS:
        hit_data = run_cli(
            clec, index_dir, "search", query, "--work", work_id, "--limit", "1", "--json"
        )
        hits = hit_data.get("hits") or []
        if not hits:
            raise ValidationError(f"no CLI hit for {work_id} query {query!r}")
        hit = hits[0]
        passage_data = run_cli(clec, index_dir, "read", hit["doc_id"], "--context", "0", "--json")
        passages = passage_data.get("passages") or []
        if not passages:
            raise ValidationError(f"no passage read back for {work_id}")
        passage = passages[0]["passage"]
        if not passage.get("body"):
            raise ValidationError(f"empty passage body for {work_id}")
        if passage.get("work_id") != work_id:
            raise ValidationError(f"passage work_id {passage.get('work_id')!r} != {work_id!r}")
        if passage.get("origin_url") != origin_url:
            raise ValidationError(
                f"passage origin_url {passage.get('origin_url')!r} != {origin_url!r}"
            )
        for field in ("doc_id", "work_id", "origin_url"):
            if passage.get(field) != hit.get(field):
                raise ValidationError(f"hit/passage mismatch on {field} for {work_id}")


def validate_pack(
    pack_dir: Path,
    *,
    clec: Path | None = None,
    work_dir: Path | None = None,
    cli: bool = True,
) -> dict:
    """Run all checks for a pack directory and return a summary dict."""
    manifest = load_manifest(pack_dir / "manifest.json")
    version = check_manifest(manifest)
    archive = pack_dir / "corpus.tar.zst"
    verify_archive(archive, manifest)
    summary = {
        "pack_version": version,
        "size_bytes": manifest["size_bytes"],
        "sha256": manifest["sha256"],
        "counts": manifest["counts"],
        "cli_checked": False,
    }
    if cli:
        if clec is None:
            raise ValidationError("a clec binary is required for CLI checks")
        # Resolve to an absolute path: Path("./clec") stringifies to "clec",
        # which env(1) would look up in PATH instead of the working directory.
        clec = clec.expanduser().resolve()
        if not clec.is_file():
            raise ValidationError(f"clec binary not found: {clec}")
        dest = (work_dir or (pack_dir / "unpacked")).resolve()
        index_dir = unpack_archive(archive, dest)
        check_cli(clec, index_dir, manifest)
        summary["cli_checked"] = True
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pack-dir", type=Path, required=True, help="directory with corpus.tar.zst and manifest.json")
    parser.add_argument("--clec", type=Path, default=None, help="pinned clec CLI binary for search/read checks")
    parser.add_argument("--work-dir", type=Path, default=None, help="unpack destination (default: <pack-dir>/unpacked)")
    parser.add_argument("--manifest-only", action="store_true", help="skip unpack and CLI checks (hash/size/schema only)")
    args = parser.parse_args(argv)
    try:
        summary = validate_pack(
            args.pack_dir,
            clec=args.clec,
            work_dir=args.work_dir,
            cli=not args.manifest_only,
        )
    except ValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
