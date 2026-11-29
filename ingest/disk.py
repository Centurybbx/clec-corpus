"""Read-only base + writable snapshot overlay used for discovery.

No catalogue is maintained here: every ``exists``/``list`` call inspects the
files currently on disk under ``source_dir`` and ``snapshot_dir``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator


class DiskError(Exception):
    """Raised for unsafe paths or local write failures."""


def _relative_parts(relative: str | Path) -> tuple[str, ...]:
    text = str(relative).replace("\\", "/")
    path = PurePosixPath(text)
    parts = tuple(part for part in path.parts if part not in ("", "."))
    if path.is_absolute() or ".." in parts:
        raise DiskError(f"unsafe relative path: {relative!r}")
    return parts


def ensure_outside(target: Path, readonly_root: Path, *, label: str = "path") -> Path:
    """Resolve *target* and reject equality or containment with *readonly_root*."""
    resolved_target = Path(target).expanduser().resolve()
    resolved_root = Path(readonly_root).expanduser().resolve()
    if resolved_target == resolved_root:
        raise DiskError(f"{label} must not equal read-only source_dir: {resolved_target}")
    if resolved_target.is_relative_to(resolved_root):
        raise DiskError(
            f"{label} must not be inside read-only source_dir: "
            f"{resolved_target} is inside {resolved_root}"
        )
    if resolved_root.is_relative_to(resolved_target):
        raise DiskError(
            f"{label} must not contain read-only source_dir: "
            f"{resolved_root} is inside {resolved_target}"
        )
    return resolved_target


class DiskView:
    def __init__(self, source_dir: Path, snapshot_dir: Path):
        self.source_dir = Path(source_dir).expanduser().resolve()
        self.snapshot_dir = ensure_outside(
            snapshot_dir, self.source_dir, label="snapshot_dir"
        )
        self.roots = [self.source_dir, self.snapshot_dir]

    # -- reads -----------------------------------------------------------

    def resolve(self, relative: str | Path) -> Path | None:
        parts = _relative_parts(relative)
        for root in reversed(self.roots):
            candidate = root.joinpath(*parts)
            if candidate.is_file():
                return candidate
        return None

    def resolve_dir(self, relative: str | Path) -> Path | None:
        parts = _relative_parts(relative)
        for root in reversed(self.roots):
            candidate = root.joinpath(*parts)
            if candidate.is_dir():
                return candidate
        return None

    def exists(self, relative: str | Path) -> bool:
        return self.resolve(relative) is not None

    def exists_any(self, relatives: Iterable[str | Path]) -> bool:
        return any(self.exists(relative) for relative in relatives)

    def read_text(self, relative: str | Path, default: str = "") -> str:
        path = self.resolve(relative)
        if path is None:
            return default
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return default

    def read_bytes(self, relative: str | Path, default: bytes = b"") -> bytes:
        path = self.resolve(relative)
        if path is None:
            return default
        try:
            return path.read_bytes()
        except OSError:
            return default

    def list_files(
        self,
        relative_dir: str | Path,
        pattern: str = "*",
        *,
        recursive: bool = False,
    ) -> list[Path]:
        parts = _relative_parts(relative_dir)
        merged: dict[str, Path] = {}
        for root in self.roots:
            directory = root.joinpath(*parts)
            if not directory.is_dir():
                continue
            iterator = directory.rglob(pattern) if recursive else directory.glob(pattern)
            for child in iterator:
                if not child.is_file():
                    continue
                merged[child.relative_to(root).as_posix()] = child
        return [merged[key] for key in sorted(merged)]

    def list_relative_files(
        self,
        relative_dir: str | Path,
        pattern: str = "*",
        *,
        recursive: bool = False,
    ) -> list[str]:
        return [
            path.relative_to(self._root_for(path)).as_posix()
            for path in self.list_files(relative_dir, pattern, recursive=recursive)
        ]

    def list_dirs(self, relative_dir: str | Path, *, recursive: bool = False) -> list[Path]:
        parts = _relative_parts(relative_dir)
        merged: dict[str, Path] = {}
        for root in self.roots:
            directory = root.joinpath(*parts)
            if not directory.is_dir():
                continue
            iterator = directory.rglob("*") if recursive else directory.iterdir()
            for child in iterator:
                if not child.is_dir():
                    continue
                merged[child.relative_to(root).as_posix()] = child
        return [merged[key] for key in sorted(merged)]

    def iter_jsonl(self, relative: str | Path) -> Iterator[dict]:
        parts = _relative_parts(relative)
        for root in self.roots:
            path = root.joinpath(*parts)
            if not path.is_file():
                continue
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    yield row

    def relative(self, path: Path) -> str:
        return path.relative_to(self._root_for(path)).as_posix()

    def _root_for(self, path: Path) -> Path:
        candidates = []
        for root in self.roots:
            try:
                path.relative_to(root)
            except ValueError:
                continue
            candidates.append(root)
        if not candidates:
            return self.source_dir
        return max(candidates, key=lambda root: len(root.parts))

    # -- writes (snapshot only) -----------------------------------------

    def snapshot_path(self, relative: str | Path) -> Path:
        destination = self.snapshot_dir.joinpath(*_relative_parts(relative))
        resolved = destination.resolve()
        if not resolved.is_relative_to(self.snapshot_dir):
            raise DiskError(
                f"snapshot write escapes snapshot_dir (symlink?): {destination} -> {resolved}"
            )
        if resolved == self.source_dir or resolved.is_relative_to(self.source_dir):
            raise DiskError(
                f"snapshot write targets read-only source_dir: {destination} -> {resolved}"
            )
        return destination

    def write_bytes(self, relative: str | Path, payload: bytes) -> Path:
        destination = self.snapshot_path(relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + ".tmp")
        temporary.write_bytes(payload)
        os.replace(temporary, destination)
        return destination

    def write_text(self, relative: str | Path, text: str) -> Path:
        return self.write_bytes(relative, text.encode("utf-8"))

    def append_jsonl(self, relative: str | Path, rows: Iterable[dict]) -> Path:
        destination = self.snapshot_path(relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("a", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        return destination
