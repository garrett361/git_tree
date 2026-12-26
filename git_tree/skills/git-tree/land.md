# Land a squash-merged branch and re-home its children

A squash-merged branch's work reaches its parent as one new commit, not as the original commits. Run these steps in order; each ordering constraint below is load-bearing because getting one wrong drops work or tears down worktrees.

## 1. Identify the branches

```sh
git tree --json
```

Name three things to the user before touching anything:

- the **merged branch**, whose PR was squash-merged
- its **parent**, from that branch's `parent` field (usually `main`)
- its **children**, from its `children` field, each with its own `worktree` path

Every child and descendant needs an existing worktree, healthy submodules, and no unresolved conflicts or foreign rebase. Uncommitted changes do not block the cascade (git-tree stashes a dirty worktree and pops it afterward), though the pop can conflict and a mid-cascade conflict leaves the stash unpopped, so committing first is tidier.

Every child and descendant also needs `stale_fork: null`. A non-null SHA means the branch's recorded fork would replay its own old copies of its parent's commits, and step 3 will refuse with `error.kind` equal to `stale_fork`. Repair each one first (see `doctor.md`): confirm the copies by patch, then run `git tree attach <its-parent> <branch> --fork <sha>`.

## 2. Update the parent first

```sh
git -C <parent-worktree> pull --ff-only
```

Confirm the parent now contains the squashed commit before going further. Each child records a `tree-fork-commit` marking where its own work begins, and step 3 replays only commits after it on the assumption that everything before it is already in the parent. Rebasing a child while the parent still lacks the squashed commit drops the merged branch's work.

## 3. Rebase each child onto the parent

Name the child as the second argument so this runs from anywhere, once per direct child:

```sh
git tree --json rebase <parent> <child> -y
```

The target must be a local branch name (a tag, remote-tracking ref, or raw commit alone cannot serve as a target). Order among direct children does not matter, and each child's subtree is independent. Rebase every direct child.

If Git could not start the rebase, check stderr for any failed config restores before retrying. If a rebase was interrupted, check `rebase_in_progress` in `git tree --json` before retrying or resuming. On exit 3 (`error.kind` equal to `conflict`), resolve conflicts with the user and resume with `git tree continue <child>` (see `continue.md`).

## 4. Drop the merged branch

Only after every child has moved: confirm the merged branch's `children` list is empty in `git tree --json`, then choose one of the two alternatives with the user (do not run both, because `remove` already unregisters the branch):

- **Remove worktree and unregister** (keeps the branch ref): plain removal deletes the entire worktree directory, including ignored files such as `.env`, so confirm with the user and save any needed ignored files first. Run `git tree remove <merged-branch> -y` from outside the worktree being deleted and while not checked out on that branch. Passing `--force` (`git tree remove <merged-branch> --force -y`) additionally discards uncommitted changes, populated uninitialized submodules, worktree locks, active rebases, and unverified submodule or status state; confirm before using it.
- **Unregister only** (keeps both the worktree and the branch ref): run `git tree detach <merged-branch> -y`.

Either way the branch ref remains, and a squash-merged branch is never an ancestor of the parent, so `git branch -d` refuses it. Once you have confirmed its changes are on the parent (for example, `git diff --quiet <merged-branch> <squash-commit>` right after the squash, before anything else lands), confirm with the user and delete it with `git branch -D <merged-branch>`.

## Ordering constraints

- Dropping the merged branch before its children move: `detach` orphans them into a separate tree still based on the merged branch, and `remove` tears down the worktrees of the whole subtree, children included.
- Rebasing a child before the parent pulls the squashed commit: drops the merged work, per step 2.

Never hand-edit `branch.<name>.tree-fork-commit` or `branch.<name>.tree-parent-branch`; `git tree rebase` maintains both.
