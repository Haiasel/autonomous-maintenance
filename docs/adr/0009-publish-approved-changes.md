# Publish approved changes from the dashboard

The operator selects **Commit and push** after final approval. The workflow
requires a completed run and an approval for the saved diff digest. The Git
integration captures the current patch and verifies that digest again.

A temporary index reconstructs the approved tree from the pinned base commit
and captured patch. The run worktree remains available for inspection. A local branch named
`autonomous-maintenance/<run-id>` records the commit before the push, so a
retry can reuse it. Git pushes the commit to that branch on `origin` using
its ordinary non-forced update rules. An opt-in allows the operator to fast-forward the original
checkout after the push. The app checks for an attached branch, a clean
working tree, and the pinned base before merging with Git’s fast-forward-only
mode. A blocked local update reports the successful push so the operator can
retry. The remote base branch continues through the repository’s review
process.
