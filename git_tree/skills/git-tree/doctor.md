# Diagnose and repair a broken git-tree stack

```sh
git tree --json
```

This reports the whole forest even when the current branch is not in a tree, including broken branches the normal display omits. Read `current`, `cycles`, and per branch `orphaned_parent`, `cyclic`, `worktree`, `dirty`, `conflicted`, `rebase_in_progress`, `stale_fork`, and `fork_commit`.

**Report the diagnosis before changing anything.** These fixes delete worktrees and rewrite tree structure. Apply one repair at a time and re-run `git tree --json` after each, since one broken edge often masks another. Never hand-edit `branch.<name>.tree-parent-branch` or `branch.<name>.tree-fork-commit`; to set the fork, use `git tree attach <parent> <branch> --fork <commit>`.

## Stale fork (`stale_fork` non-null, or `error.kind` equal to `stale_fork`)

The branch does not descend from its parent, and its replay range opens with its own copies of commits the parent already has (usually because the parent was rewritten after the branch stacked on it). A cascade would replay those copies and conflict. `<sha>` is the last copy; for a single stale fork, `error.remedy` carries the fix command.

Confirm with the user first that the commits up to `<sha>` really are copies. Matching subjects are not enough; check the patches with `git cherry -v refs/heads/<parent> <sha> <fork>`, where `<fork>` is `fork_commit` from `git tree --json`. Every line it prints must start with `-`. Then record the fork:

```sh
git tree attach <parent> <branch> --fork <sha>
```

For the branch that `git tree rebase` is moving, `git tree rebase <target> <branch> --fork <sha>` does the same in one step. If the detection is wrong, re-run the refused command with `--allow-stale-fork`.

## Orphaned parent (`orphaned_parent` non-null)

The configured parent no longer exists, so the edge was dropped. **Repair the edge first**, because `git tree rebase` refuses while the old parent is missing. Ask the user which branch it should hang from, then run one of:

- `git tree attach <new-parent> <branch>`: records the edge without rewriting history, works whether or not the branch already sits on `<new-parent>`, needs no worktree, and runs from anywhere.
- `git tree detach <branch> -y`: leaves it as its own root, and runs from anywhere.

If the commits also need to move onto `<new-parent>`, run `git tree rebase <new-parent> <branch> -y` as a second step, *after* `attach` has repaired the edge.

## Dependency cycle (`cyclic` true, non-empty `cycles`)

Branches point at each other in a loop, which only comes from hand-edited config. git-tree prunes cycle edges so the rest of the forest keeps working. Break the loop by detaching one member chosen with the user, then attach or rebase it onto the right parent:

```sh
git tree detach <branch> -y
```

## Missing worktree (`worktree` null on a registered branch)

Cascading commands require worktrees:

```sh
git worktree add <path> <branch>
```

If the directory was deleted without pruning, git still holds a stale registration and `git tree rebuild` refuses (`precondition`). Run `git worktree prune`, then `git worktree add <path> <branch>`. `rebuild` recreates a corrupted worktree in place; it cannot resurrect a deleted directory.

## Corrupted submodule state (`precondition` refusal naming corrupted submodules)

A submodule's `.git` pointer no longer resolves. `propagate` and `rebase` refuse because `git status` can fail in this state, and `rebuild` refuses without `--force` whenever it cannot verify the worktree or any submodule is clean (including unreadable `.gitmodules`).

Inspect the worktree and its submodules with the user. Save any needed files elsewhere, including ignored files and files in uninitialized submodule directories. Confirm the user wants to discard all remaining work and any rebase in progress; if the worktree is locked, check why and confirm discarding the lock too. Run from outside the target worktree:

```sh
git tree rebuild <branch> --force -y
```

This deletes the entire worktree, recreates it from the branch tip, and initializes submodules; the branch ref and tree config survive.

`rebuild` and `remove` always refuse the main worktree, even with `--force` (check out another branch there first; `rebuild` requires a linked worktree). Both commands also refuse to delete a directory containing another registered worktree (move the nested worktree outside the target first).

## Stuck or uncertain rebase (`rebase_in_progress` true)

Check whether git-tree can resume the rebase before continuing. Run `git tree --json continue <branch> --no-descendants --dry-run` without mutating state: a successful preview or `unresolved_conflicts` means git-tree can recognize this rebase as resumable. If its origin remains uncertain, confirm with the user before continuing. Inspect other refusals individually (for example, a `precondition` refusal can indicate a foreign rebase or another gate such as corrupted submodules; check stderr).

- **Owned by git-tree** (paused cascade): resolve conflicts with the user and resume with `git tree continue <branch>` using the original scope (see `continue.md`).
- **Foreign rebase** (hand-started, interactive, `git am`, base neither the tree-parent nor an ancestor of it, or no tree-parent): git-tree will not drive it. Ask the user to finish it (`git rebase --continue`) or `git rebase --abort` in that worktree, then re-run.
- **Descendant mid-rebase blocking `git tree rebase`**: rewriting the branch above would strand the paused descendant named on stderr. Finish that branch first (see `continue.md` if owned, or plain git if foreign), then re-run `rebase`.

## Unmerged files without a rebase (`conflicted` > 0 and `rebase_in_progress` false)

Usually a stalled merge, cherry-pick, or revert. Resolve it with plain git in that worktree, with the user's approval on each resolution, before running any git-tree command over that branch.

## Not breakage

- `error.kind` equal to `not_a_tree_branch` (exit 5): the branch was never registered. Use `git tree --json` for the forest, or register it with `git tree attach <parent> <branch>` (omit `<branch>` for the current branch; `git tree branch` creates a *new* child branch at a new worktree path).
- `error.kind` equal to `confirmation_required` (exit 4): `--json` never prompts; confirm with the user and re-run with `-y` (`continue` needs no `-y`).
- `error.kind` equal to `lease_rejected` (exit 4): the remote moved under `--force-with-lease`. Fetch and inspect every branch in the push, and rebase or merge to preserve remote commits before pushing again (fetching advances the lease, so retrying blindly can overwrite those commits).
- `push` `skipped` entry with `reason` equal to `stale` (or `ancestor_not_pushed`): the branch or an ancestor is behind its parent. Propagate (see `continue.md`), then push.
