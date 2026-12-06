"""Create and verify a run-specific detached Git worktree."""

import os
import subprocess
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from autonomous_maintenance.agents.schemas import AgentData, CheckResult, CheckStatus


class WorktreeError(RuntimeError):
    """Report an unrecognized worktree or a failed Git operation."""


@dataclass(frozen=True)
class ReviewSnapshot:
    """Hold the exact change text and fingerprint used for final approval."""

    diff: str
    digest: str
    checks: tuple[CheckResult, ...]


class WorktreeSpec(AgentData):
    """Persist the original checkout, exact base commit, and reserved path."""

    repository: Path
    base_commit: str
    path: Path

    @classmethod
    def reserve(cls, repository: Path, parent: Path, run_id: UUID) -> "WorktreeSpec":
        """Choose an isolated path and resolve the base before requesting approval."""
        root = Path(
            _git(repository, "rev-parse", "--show-toplevel").stdout.strip()
        ).resolve()
        target = parent.resolve() / str(run_id)
        if target.is_relative_to(root) or root.is_relative_to(target):
            raise WorktreeError(
                "Worktree location must be outside the original checkout"
            )
        return cls(
            repository=root,
            path=target,
            base_commit=_git(
                root, "rev-parse", "--verify", "HEAD^{commit}"
            ).stdout.strip(),
        )

    def prepare(self) -> Path:
        """Create a detached checkout or reconcile a prior creation for this run."""
        if self.path.is_symlink() or self.path.resolve() != self.path:
            raise WorktreeError("Worktree location contains a symbolic link")
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _git(
                self.repository,
                "worktree",
                "add",
                "--detach",
                str(self.path),
                self.base_commit,
            )
        self.verify()
        return self.path

    def verify(self) -> None:
        """Verify membership, detached HEAD, and the original base commit."""
        source = self.repository.resolve()
        if self.path.is_relative_to(source) or source.is_relative_to(self.path):
            raise WorktreeError(
                "Worktree location must be outside the original checkout"
            )
        if self.path.is_symlink() or self.path.resolve() != self.path:
            raise WorktreeError("Worktree location contains a symbolic link")
        listing = _git(self.repository, "worktree", "list", "--porcelain", "-z").stdout
        for record in listing.split("\0\0"):
            fields = record.split("\0")
            if (
                fields[0] == f"worktree {self.path}"
                and "detached" in fields
                and f"HEAD {self.base_commit}" in fields
                and Path(
                    _git(self.path, "rev-parse", "--show-toplevel").stdout.strip()
                ).resolve()
                == self.path
            ):
                return
        raise WorktreeError(
            "Worktree is missing, unregistered, or no longer at the approved base"
        )

    def snapshot(self) -> ReviewSnapshot:
        """Capture tracked and untracked changes and run Git's whitespace check."""
        self.verify()
        diff = _git(
            self.path,
            "diff",
            "--binary",
            "--no-ext-diff",
            "--no-textconv",
            self.base_commit,
            "--",
        ).stdout
        untracked = _git(
            self.path, "ls-files", "--others", "--exclude-standard", "-z"
        ).stdout
        for name in sorted(name for name in untracked.split("\0") if name):
            # git diff --no-index returns 1 for an ordinary difference.
            diff += _git(
                self.path,
                "diff",
                "--no-index",
                "--binary",
                "--no-ext-diff",
                "--no-textconv",
                "--",
                "/dev/null",
                name,
                accepts=(0, 1),
            ).stdout
        check = _git(
            self.path,
            "diff",
            "--check",
            "--no-ext-diff",
            self.base_commit,
            "--",
            accepts=(0, 2, 3),
        )
        raw_diff = diff.encode("utf-8", errors="surrogateescape")
        return ReviewSnapshot(
            diff=raw_diff.decode("utf-8", errors="replace"),
            digest=sha256(raw_diff).hexdigest(),
            checks=(
                CheckResult(
                    name="git diff --check (tracked changes)",
                    status=CheckStatus.PASSED
                    if check.returncode == 0
                    else CheckStatus.FAILED,
                    output=check.stdout,
                ),
            ),
        )


def _git(
    cwd: Path, *args: str, accepts: tuple[int, ...] = (0,)
) -> subprocess.CompletedProcess[str]:
    """Run fixed application-selected Git operations without a shell or Git hooks."""
    try:
        result = subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                *args,
            ],
            cwd=cwd,
            env={
                key: value
                for key, value in os.environ.items()
                if not key.startswith("GIT_")
            },
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise WorktreeError(f"Git could not finish {args[0]}") from None
    if result.returncode not in accepts:
        raise WorktreeError(f"Git {args[0]} failed with status {result.returncode}")
    return result
