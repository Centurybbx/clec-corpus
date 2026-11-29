"""Injectable git command runner used by the clec-md source."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Protocol, Sequence


class GitError(Exception):
    """Raised when a git command needed by ingestion fails."""


class GitRunner(Protocol):
    def __call__(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout: float = 120.0,
    ) -> subprocess.CompletedProcess:
        ...


def default_git_runner(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def git_stdout(runner: GitRunner, args: Sequence[str], *, cwd: Path | None = None) -> str:
    try:
        result = runner(args, cwd=cwd)
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitError(f"git {' '.join(args)} failed: {exc}") from exc
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        raise GitError(f"git {' '.join(args)} failed: {stderr or result.returncode}")
    return (result.stdout or "").strip()
