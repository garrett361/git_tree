---
name: git-tree-doctor
description: Diagnose and repair a broken git-tree stack, including orphaned parents, dependency cycles, missing or stale worktrees, corrupted submodules, and stuck rebases. Use when git tree reports orphans or cycles, when a git tree command refuses with a precondition error, or when worktrees or the branch tree appear broken.
---

# Diagnose and repair a git-tree stack

```sh
git tree --json
```

This reports the whole forest even when the current branch is not in a tree, and it includes broken branches the normal display omits. Read `current`, `cycles`, and per branch `orphaned_parent`, `cyclic`, `worktree`, `dirty`, `conflicted`, `rebase_in_progress`, `stale_fork`.

**Report the diagnosis before changing anything.** These fixes delete worktrees and rewrite tree structure. Apply one at a time and re-run `git tree --json` after each, since one broken edge often masks another. Never hand-edit `branch.<name>.tree-parent-branch` or `branch.<name>.tree-fork-commit`; to set the fork, use `git tree attach <parent> <branch> --fork <commit>`.

## `stale_fork: <sha>`, or a refusal with `kind: stale_fork`

The branch does not descend from its parent, and its replay range opens with its own copies of commits the parent already has, usually because the parent was rewritten after the branch stacked on it. A cascade would replay those copies and conflict. `<sha>` is the last copy, so the fix is to record it as the fork:

```sh
git tree attach <parent> <branch> --fork <sha>
```

Confirm with the user first that the commits up to `<sha>` really are copies. Matching subjects are not enough; check the patches with `git cherry -v refs/heads/<parent> <sha> <fork>`, where `<fork>` is the branch's `fork_commit` from `git tree --json` (its recorded `tree-fork-commit` when valid, else `git merge-base refs/heads/<parent> refs/heads/<branch>`). Every line it prints must start with `-`. For the branch that `git tree rebase` is moving, `git tree rebase <target> <branch> --fork <sha>` does the same in one step. If the detection is wrong, re-run the refused command with `--allow-stale-fork`.

## `orphaned_parent: <name>`

The configured parent no longer exists, so the edge was dropped. **Repair the edge first.** `git tree rebase` reads the old parent from git config and fails with `Old parent '<name>' does not exist.` before touching anything.

Ask which branch it should hang from, then repair the edge:

- `git tree attach <new-parent> <branch>` records the edge, rewriting no history, so it is correct whether or not the branch already sits on that parent. It names its branch and needs no worktree, so it runs from anywhere.
- `git tree detach <branch> -y` instead, to leave it as its own root. It names its branch, so it runs from anywhere.

If the commits also need to move onto the new parent, run `git tree rebase <new-parent> <branch> -y` as a second step, *after* `attach` has repaired the edge.

## `cyclic: true`, non-empty `cycles`

Branches point at each other in a loop, which only comes from hand-edited config. Break it by
detaching one member, chosen with the user, then attach or rebase it onto the right parent:

```sh
git tree detach <branch> -y
```

git-tree prunes cycle edges rather than failing, so the rest of the forest keeps working.

## `worktree: null` on a registered branch

Cascading commands require worktrees:

```sh
git worktree add <path> <branch>
```

If the directory was deleted without pruning, git still holds a stale registration and
`git tree rebuild` refuses, printing the recovery:

```sh
git worktree prune
git worktree add <path> <branch>
```

`rebuild` recreates a corrupted worktree in place. It cannot resurrect a deleted directory.

## `These branches have corrupted submodule state`

A submodule's `.git` pointer no longer resolves. `propagate` and `rebase` refuse because `git status` can fail in this state. `rebuild` also refuses without `--force` whenever it cannot verify the worktree or any submodule is clean, including when it cannot read `.gitmodules`.

Inspect the worktree and its submodules with the user. Save any needed files elsewhere, including ignored files and files in uninitialized submodule directories. Confirm the user wants to discard all remaining work and any rebase in progress. If the worktree is locked, check why and confirm the user wants to discard that lock too. Run from outside the target worktree.

```sh
git tree rebuild <branch> --force
```

This deletes the entire worktree, recreates it from the branch tip, and initializes submodules. The branch ref and tree config survive.

`rebuild` and `remove` always refuse the main worktree, even with `--force`. Check out another branch there first. To use `rebuild`, the target branch needs a linked worktree. Both commands also refuse to delete a directory containing another registered worktree. Move the nested worktree outside the target first.

## `rebase_in_progress: true`

Check whether git-tree owns the rebase before resuming.

- For a paused git-tree cascade, follow the `git-tree-propagate` skill to resolve conflicts and run `git tree continue <branch>` with the original scope.
- `a rebase not started by git-tree is in progress`: git-tree will not drive a hand-started
  rebase. Finish it or `git rebase --abort` in the named worktree, then re-run.

A branch mid-rebase with no tree-parent cannot be resumed by git-tree either. Finish it with
`git rebase --continue` in its worktree.

`git tree rebase` refuses while any branch below the one named is mid-rebase, naming it: rewriting
the branch above would strand it. Finish that branch first, then re-run the rebase.

## `conflicted` above 0 with no rebase in progress

Usually a stalled merge. Resolve it with plain git in that worktree, with the user's approval on
each resolution, before running any git-tree command over that branch.

## Not breakage

- `Not on a tree-branch.`: the branch was never registered. Use `git tree --json` for the forest, or register it with `git tree attach <parent> <branch>` (omit `<branch>` for the current branch). (`git tree branch` does not do this: it creates a *new* child branch at a new worktree path.)
- Expect `Confirmation required. Pass -y/--yes.` under `--json`, which never prompts. Re-run with `-y`. Resume commands need no `-y`.
- On `lease_rejected`, fetch and inspect every branch in the push. Rebase or merge to preserve remote commits before pushing again. Fetching advances the lease, so retrying blindly can overwrite those commits.
- `(stale - run propagate first)` from `push`: the branch is behind its parent. Propagate, then
  push.
