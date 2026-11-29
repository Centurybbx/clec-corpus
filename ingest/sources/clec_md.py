"""Incremental clec-md git source.

The read-only checkout inside ``collection/`` is only ever queried for its
current commit.  Pulling updates a separate shallow mirror under
``snapshots/sources/clec-md``.
"""

from __future__ import annotations

from ..git import GitError, git_stdout
from .base import SourceContext, SourceResult

DEFAULT_REMOTE = "https://github.com/fraserlai/clec-md.git"
MIRROR_RELATIVE = "sources/clec-md"


class ClecMdSource:
    name = "clec-md"

    def __init__(self, context: SourceContext):
        self.context = context
        self.source_repo = context.source_dir / MIRROR_RELATIVE
        self.mirror = context.snapshot_dir / MIRROR_RELATIVE

    # -- public API ------------------------------------------------------

    def check(self) -> SourceResult:
        result = SourceResult(self.name, "check")
        try:
            baseline = self._baseline_commit()
            remote = self._remote_commit()
        except GitError as exc:
            result.status = "error"
            result.errors = 1
            result.message = str(exc)
            self.context.state.record_error(self.name, str(exc))
            return result
        result.discovered = 1 if remote and remote != baseline else 0
        result.details.update(
            {
                "baseline_commit": baseline,
                "remote_commit": remote,
                "new_commits": bool(remote and remote != baseline),
            }
        )
        self.context.state.record_success(self.name, self.context.iso_now())
        return result

    def pull(self) -> SourceResult:
        result = SourceResult(self.name, "pull")
        try:
            baseline = self._baseline_commit()
            remote_head = self._remote_commit()
            if not remote_head:
                raise GitError("could not resolve remote HEAD")
            checked_out = self._update_mirror(self._remote_url())
            effective_commit = checked_out or remote_head
            self.context.state.clec_md_base_commit = effective_commit
        except GitError as exc:
            result.status = "error"
            result.errors = 1
            result.message = str(exc)
            self.context.state.record_error(self.name, str(exc))
            return result
        result.discovered = 1 if effective_commit != baseline else 0
        result.fetched = result.discovered
        result.details.update(
            {
                "baseline_commit": baseline,
                "remote_commit": effective_commit,
                "mirror": str(self.mirror),
                "new_commits": bool(effective_commit != baseline),
            }
        )
        self.context.state.record_success(self.name, self.context.iso_now())
        return result

    # -- helpers ---------------------------------------------------------

    def _baseline_commit(self) -> str:
        value = self.context.state.clec_md_base_commit
        if value:
            return value
        if not (self.source_repo / ".git").exists():
            return ""
        return git_stdout(
            self.context.git_runner, ["rev-parse", "HEAD"], cwd=self.source_repo
        )

    def _remote_url(self) -> str:
        if (self.source_repo / ".git").exists():
            try:
                url = git_stdout(
                    self.context.git_runner,
                    ["remote", "get-url", "origin"],
                    cwd=self.source_repo,
                )
                if url:
                    return url
            except GitError:
                pass
        return DEFAULT_REMOTE

    def _remote_commit(self) -> str:
        output = git_stdout(
            self.context.git_runner, ["ls-remote", self._remote_url(), "HEAD"]
        )
        for line in output.splitlines():
            parts = line.split()
            if parts:
                return parts[0]
        return ""

    def _update_mirror(self, remote_url: str) -> str:
        # Enforce snapshot isolation before any git write/reset.
        mirror = self.context.disk.snapshot_path(MIRROR_RELATIVE)
        mirror.parent.mkdir(parents=True, exist_ok=True)
        if (mirror / ".git").exists():
            git_stdout(
                self.context.git_runner,
                ["fetch", "--depth", "1", "origin", "HEAD"],
                cwd=mirror,
            )
            git_stdout(
                self.context.git_runner, ["reset", "--hard", "FETCH_HEAD"], cwd=mirror
            )
        else:
            if mirror.exists() and any(mirror.iterdir()):
                raise GitError(
                    f"snapshot mirror exists but is not a git repository: {mirror}"
                )
            git_stdout(
                self.context.git_runner,
                ["clone", "--depth", "1", remote_url, str(mirror)],
            )
        if (mirror / ".git").exists():
            return git_stdout(self.context.git_runner, ["rev-parse", "HEAD"], cwd=mirror)
        return ""
