# Start a new branch in a git-tree stack

1. Check the tree first:

   ```sh
   git tree --json
   ```

   If the intended parent is behind a squash-merged dependency, clean that up before branching (see `land.md`). If `--json` reports breakage (orphans, cycles, corrupted submodules, or a stuck rebase), repair it first (see `doctor.md`) rather than working around it.

2. Inspect the parent worktree before assuming it is clean. Investigate and flag unfamiliar state (such as a submodule mid-rebase or an unrelated dirty index) to the user rather than silently working around it.

3. Confirm the new branch name and the parent branch to fork from (usually `main`) with the user if either is not already clear.

4. If the parent tracks a remote branch, fetch and compare it with its upstream (`git rev-list --count HEAD..@{u}` in the parent's worktree). If it is behind, ask the user before fast-forwarding it (`git merge --ff-only @{u}`).

5. Choose `<path>` for the new worktree: follow the repository's own convention if it has one. Otherwise put the worktree beside the repository's main worktree, named `<main-worktree-dir>-<branch with each / replaced by ->`.

6. Create the branch and worktree using the explicit-parent form so it runs from any directory:

   ```sh
   git tree branch <path> <name> --parent <parent>
   ```

   If the parent has no worktree (for example a branch that exists only on the remote), `git tree branch` refuses with `precondition` (exit 4). Fetch it and create its worktree first with `git worktree add <parent-path> <parent>`. Only run `git tree attach <parent-base> <parent>` if `<parent>` itself should stack on `<parent-base>`; skip `attach` when `<parent>` is already in the tree or should remain a root.
