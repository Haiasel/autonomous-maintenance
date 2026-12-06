"""Create and verify a run-specific detached Git worktree."""

import os
import subprocess
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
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

    def _patch(self) -> str:
        """Capture the exact tracked and untracked patch used for review."""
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
        return diff

    def snapshot(self) -> ReviewSnapshot:
        """Capture tracked and untracked changes and run Git's whitespace check."""
        diff = self._patch()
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

    def commit_and_push(self, run_id: UUID, digest: str) -> str:
        """Publish the approved patch on a run-specific branch on origin."""
        patch = self._patch()
        if (
            sha256(patch.encode("utf-8", errors="surrogateescape")).hexdigest()
            != digest
        ):
            raise WorktreeError("Worktree changed after approval")
        if not patch:
            raise WorktreeError("The reviewed run has no changes to publish")
        _git(self.repository, "remote", "get-url", "--push", "origin")

        # Build the commit from the reviewed patch. The checkout and its real
        # index can change independently once the patch has been captured.
        with TemporaryDirectory(prefix="automaintenance-index-") as directory:
            index = Path(directory) / "index"
            _git(self.path, "read-tree", self.base_commit, index=index)
            _git(
                self.path,
                "apply",
                "--cached",
                "--binary",
                "-",
                index=index,
                input_text=patch,
            )
            tree = _git(self.path, "write-tree", index=index).stdout.strip()

        ref = f"refs/heads/autonomous-maintenance/{run_id}"
        existing = _git(
            self.repository, "rev-parse", "--verify", "--quiet", ref, accepts=(0, 1)
        )
        if existing.returncode == 0:
            commit = existing.stdout.strip()
            identity = _git(self.repository, "show", "-s", "--format=%T %P", commit)
            if identity.stdout.strip() != f"{tree} {self.base_commit}":
                raise WorktreeError("The local run branch contains a different commit")
        else:
            commit = _git(
                self.path,
                "commit-tree",
                tree,
                "-p",
                self.base_commit,
                "-m",
                f"Apply approved maintenance run {run_id}",
            ).stdout.strip()
            # Create the ref only if it is still absent. A retry reuses it
            # after an interrupted push, and concurrent requests cannot replace it.
            _git(self.repository, "update-ref", ref, commit, "")
        try:
            _git(
                self.repository,
                "push",
                "--no-follow-tags",
                "--recurse-submodules=no",
                "origin",
                f"{commit}:{ref}",
            )
        except WorktreeError as error:
            raise WorktreeError(
                "Commit saved on the local run branch. Push to origin failed. "
                "Check Git credentials and branch permissions, then retry."
            ) from error
        return commit

    def update_checkout(self, commit: str) -> None:
        """Fast-forward the original checkout from the run's approved base."""
        repo = self.repository
        if (
            repo.resolve() != repo
            or Path(_git(repo, "rev-parse", "--show-toplevel").stdout.strip()).resolve()
            != repo
        ):
            raise WorktreeError("The original checkout could not be verified")
        if _git(repo, "symbolic-ref", "--quiet", "HEAD", accepts=(0, 1)).returncode:
            raise WorktreeError("Check out a branch in the original repository")
        if _git(
            repo,
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--ignore-submodules=none",
        ).stdout:
            raise WorktreeError("The original checkout has uncommitted changes")

        # An interrupted operation can leave a clean-looking working tree.
        for marker in (
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "rebase-merge",
            "rebase-apply",
            "sequencer",
        ):
            marker_path = _git(repo, "rev-parse", "--git-path", marker).stdout.strip()
            if (repo / marker_path).exists():
                raise WorktreeError("Finish the Git operation in the original checkout")

        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        if head == commit:
            return
        if head != self.base_commit:
            raise WorktreeError(
                "The checked-out branch has moved since this run started"
            )

        # Git also checks for conflicts at write time. Protect ignored files,
        # which a normal Git merge is allowed to replace.
        _git(repo, "merge", "--ff-only", "--no-overwrite-ignore", commit)


def _git(
    cwd: Path,
    *args: str,
    accepts: tuple[int, ...] = (0,),
    index: Path | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run fixed application-selected Git operations without a shell or Git hooks."""
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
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
            env=env,
            input=input_text,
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
