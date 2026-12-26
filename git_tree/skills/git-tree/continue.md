# Propagate changes and resolve cascade conflicts

`git tree propagate <branch>` starts a cascade, replaying each descendant's own commits onto its parent. `git tree continue <branch>` finishes an interrupted git-tree rebase and continues the cascade.

## 1. Check the stack

```sh
git tree --json
```

Check `rebase_in_progress` first. If a known git-tree cascade is paused, go to step 3 (if rebase ownership is uncertain, see `doctor.md`). Otherwise use `pending_from_parent` to find branches that fell behind. Name the **parent** of a branch that needs updating, because `propagate` updates only descendants.

## 2. Run the cascade

```sh
git tree --json propagate <branch> -y
```

Pass `--dry-run` first if the user wants a preview. Do not pass `--no-auto-rerere` unless asked. Exit 0 finished the cascade; exit 3 (`error.kind` equal to `conflict`) stopped on a conflict.

## 3. Resolve a conflict and resume

On exit 3 (`error.kind` equal to `conflict`), read `error.branch`, `error.branches`, `error.worktree`, `error.conflicted_files`, and `error.remedy` from the JSON output.

**Never `git add` a resolution the user has not approved.** Per file in `error.conflicted_files`:

1. Show the conflicted hunks from `error.worktree`.
2. Say which side is which, by branch name. Rebase inverts the usual reading: `ours` is the parent being replayed onto, and `theirs` is the commit from the branch being replayed. Never use bare `ours` or `theirs` without naming which branch each refers to.
3. Propose a resolution and state what it discards.
4. When asking for approval, say that when automatic rerere is enabled (the default unless `--no-auto-rerere` was passed), the decision is binding downstream: rerere records it and replays it automatically wherever the same conflict recurs later in the cascade, without asking again.
5. Only after explicit approval, write the file and `git add` it in `error.worktree`.

Once every conflicted file is resolved and staged, run the `error.remedy` argv from the original conflict, preserving `--no-descendants` and `--no-auto-rerere` if the interrupted command had them. If `error.remedy` is not in hand, check which rebase is in progress and confirm the original branch, scope (`--no-descendants`), and rerere (`--no-auto-rerere`) flags with the user before resuming:

```sh
git tree --json continue <branch>
```

Use the original branch so the whole requested subtree finishes. Omit `-y` because `continue` skips confirmation and does not accept `-y`. Avoid two mistakes:

- Running `git rebase --continue` by hand: git-tree finishes the rebase itself, records the fork commit, and lands the branch on its parent's current tip; doing it by hand skips all of that.
- Running a bare `git tree continue` from inside the conflicted worktree: HEAD is detached mid-rebase, so it fails with exit 4 (`precondition`). Always name the branch.

Repeat this section for each further conflict. Resuming finishes the interrupted rebase and then rebases the branch onto its parent's current tip, picking up any commits the parent gained while paused; that second step can conflict too and is resolved the same way.

## 4. Finish

**Stashed work**: if the worktree was dirty when the cascade started, git-tree stashed it and resuming does not restore it. Read the exact stash commit SHA from the conflict diagnostic on stderr and run `git stash apply <sha>` in that worktree. Never use `stash@{0}`, which is shared across every worktree in the repository and may point at a different stash by now.

Re-run `git tree --json` and confirm `pending_from_parent` is 0 for the branches touched.

## Refusals

- `error.kind` equal to `unresolved_conflicts` (exit 4): files are still conflicted, or resolved but not staged with `git add`.
- `error.kind` equal to `stale_fork` (exit 4): see `doctor.md`.
- `error.kind` equal to `precondition` (exit 4) covers several distinct gates; read stderr to identify which one fired:
  - **Unstaged non-conflict edits in the paused worktree**: save the unstaged edits separately before resuming. A stash can take the staged resolution too, even with a pathspec; check the staged diff before resuming so the replay keeps the approved resolution and excludes unrelated edits.
  - **Unfinished merge, cherry-pick, or revert**: finish or abort it in the named worktree, then re-run. This gate fires even after conflict resolutions are staged.
  - **Foreign rebase**: refuse to touch any rebase git-tree did not start, including an interactive `git rebase -i` stopped at `edit`, a `git am` whose base cannot be read, a base that is neither the tree-parent nor an ancestor of it, or a branch with no tree-parent. Read stderr for the reason (do not assume the base is wrong unless stderr says so: a base that is an ancestor of the tree-parent is normal while a cascade is paused), and ask the user to finish or `git rebase --abort` it in that worktree before re-running.
  - **Paused descendant blocking `propagate` or `rebase`**: when one owned rebase blocks `propagate`, `error.remedy` gives the `git tree continue <branch>` command. Finish the paused branch first, then retry any blocked `rebase` with its original flags (including `--fork` or `--allow-stale-fork` if used).
  - **Corrupted submodule state**: see `doctor.md`.
  - **Missing worktrees**: run `git worktree add <path> <branch>` for each named branch, then re-run.
