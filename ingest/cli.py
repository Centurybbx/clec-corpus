"""Command line interface for incremental ingestion."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .disk import DiskError, ensure_outside
from .git import GitRunner, default_git_runner
from .http import Fetcher, UrllibFetcher
from .sources import SOURCE_ORDER, SOURCES
from .sources.base import SourceContext, SourceResult
from .state import IngestState, StateError

CORPUS_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE_DIR = Path(
    os.environ.get("CLEC_COLLECTION_DIR", CORPUS_ROOT.parent / "collection")
)
DEFAULT_SNAPSHOT_DIR = Path(
    os.environ.get("CLEC_SNAPSHOT_DIR", CORPUS_ROOT / "snapshots")
)
DEFAULT_STATE_FILE = Path(
    os.environ.get("CLEC_INGEST_STATE", CORPUS_ROOT / "state/ingest-state.json")
)


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--source-dir", type=Path, default=DEFAULT_SOURCE_DIR)
    parser.add_argument("--snapshot-dir", type=Path, default=DEFAULT_SNAPSHOT_DIR)
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    parser.add_argument(
        "--source",
        action="append",
        choices=SOURCE_ORDER,
        dest="sources",
        default=None,
        help="source handler to run (repeatable; default: all)",
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument(
        "--feed-config",
        type=Path,
        default=None,
        help="optional JSON object mapping podcast feed filenames to URLs",
    )
    parser.add_argument(
        "--http-interval",
        type=float,
        default=1.0,
        help="minimum seconds between default HTTP requests (default: 1.0)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m ingest",
        description="CLEC incremental ingestion (check or pull).",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)
    check = subparsers.add_parser("check", help="discover new material without writing")
    _add_common_arguments(check)
    pull = subparsers.add_parser("pull", help="fetch new material into snapshots/")
    _add_common_arguments(pull)
    pull.add_argument(
        "--clectw-pages",
        type=int,
        default=5,
        help="clectw listing pages refreshed from page 1 (default: 5)",
    )
    pull.add_argument(
        "--backfill-limit",
        type=int,
        default=10,
        help="historical clectw episodes re-checked per run (default: 10)",
    )
    return parser


def _load_feed_config(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read feed config {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"feed config must be a JSON object: {path}")
    return {str(key): str(value) for key, value in payload.items() if str(value).strip()}


def _record(result: SourceResult, state: IngestState, now_iso: str) -> None:
    if result.rate_limited:
        state.record_rate_limit(result.source, now_iso)
    elif result.failed:
        state.record_error(result.source, result.message or "source failed")
    else:
        state.record_success(result.source, now_iso)


def _selected_sources(requested: list[str] | None) -> list[str]:
    if not requested:
        return list(SOURCE_ORDER)
    ordered = [name for name in SOURCE_ORDER if name in set(requested)]
    for name in requested:
        if name not in ordered:
            ordered.append(name)
    return ordered


def main(
    argv: list[str] | None = None,
    *,
    fetcher: Fetcher | None = None,
    git_runner: GitRunner | None = None,
    now: Callable[[], datetime] | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    clock = now or (lambda: datetime.now(timezone.utc))
    now_iso = clock().strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        ensure_outside(args.snapshot_dir, args.source_dir, label="snapshot_dir")
        ensure_outside(args.state_file, args.source_dir, label="state_file")
    except DiskError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        feed_config = _load_feed_config(args.feed_config)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        state = IngestState.load(args.state_file)
    except StateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    resolved_fetcher = fetcher or UrllibFetcher(min_interval=args.http_interval)
    context = SourceContext(
        source_dir=args.source_dir,
        snapshot_dir=args.snapshot_dir,
        state=state,
        fetcher=resolved_fetcher,
        corpus_root=CORPUS_ROOT,
        git_runner=git_runner or default_git_runner,
        now=clock,
        clectw_pages=getattr(args, "clectw_pages", 5),
        backfill_limit=getattr(args, "backfill_limit", 10),
        feed_config=feed_config,
    )

    results: list[SourceResult] = []
    for name in _selected_sources(args.sources):
        handler = SOURCES[name](context)
        try:
            result = handler.pull() if args.action == "pull" else handler.check()
        except Exception as exc:  # keep the scheduler alive on unexpected errors
            result = SourceResult(
                source=name,
                action=args.action,
                status="error",
                errors=1,
                message=f"{type(exc).__name__}: {exc}",
            )
        _record(result, state, context.iso_now())
        results.append(result)

    state.record_check(context.iso_now())
    try:
        state.save()
    except OSError as exc:
        print(f"error: cannot save ingest state {state.path}: {exc}", file=sys.stderr)
        return 1

    payload = {
        "action": args.action,
        "checked_at": state.data.get("last_checked_at"),
        "source_dir": str(args.source_dir),
        "snapshot_dir": str(args.snapshot_dir),
        "state_file": str(args.state_file),
        "rate_limited": any(result.rate_limited for result in results),
        "results": {result.source: result.to_dict() for result in results},
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for result in results:
            print(
                f"{result.source}: {result.status} "
                f"(new={result.discovered}, fetched={result.fetched}, "
                f"errors={result.errors})"
            )
            if result.message:
                print(f"  {result.message}")
    return 1 if any(result.failed for result in results) else 0
