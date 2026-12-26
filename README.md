# git-tree

[![CI](https://github.com/garrett361/git_tree/actions/workflows/ci.yml/badge.svg)](https://github.com/garrett361/git_tree/actions/workflows/ci.yml)

Manage a tree of stacked branches, one worktree per branch. Propagate a change to every descendant, rebasing only what's needed, and reshape the tree as you go.

git-tree models your branches as a tree: each branch stacks on a parent, and a parent can have any number of children. Each lives in its own git worktree, so the whole tree stays checked out at once. You can edit, build, and run code on several branches in parallel, with no stashing to switch between them. For example:

```
main
├── fused-rmsnorm-kernel      ~/worktrees/fused-rmsnorm-kernel      [⇡3]
│   ├── rmsnorm-triton-bench  ~/worktrees/rmsnorm-triton-bench
│   └── rmsnorm-unit-tests    ~/worktrees/rmsnorm-unit-tests        [!1]
└── fsdp2-sharding            ~/worktrees/fsdp2-sharding
    └── bf16-mixed-precision  ~/worktrees/bf16-mixed-precision      [2 new]
```

Amend the kernel on `fused-rmsnorm-kernel` and `git tree propagate` rebases `rmsnorm-triton-bench` and `rmsnorm-unit-tests` onto the new tip, replaying only each branch's own commits so upstream work never re-conflicts. Land a fix on `main` (say a dataloader change every branch depends on) and it cascades through the entire tree in one command.

git-tree also grows and reshapes the tree: create a child branch, split one branch into two, attach or detach a subtree, or rehome a stack whose base merged upstream. See [Examples](#examples) for what each command does to the structure.

By design git-tree is a **light wrapper around plain git**: it automates the bookkeeping of a cascading rebase and nothing more. Every non-trivial git command it runs is echoed to stderr with its output, so you always see what it did and can drop back to plain git at any point. Because it rewrites history, it's meant for stacks you own and force-push, not shared branches.

## Install

```sh
uv tool install git+https://github.com/garrett361/git_tree   # or editable: uv tool install -e /path/to/git_tree
```

This puts `git-tree` on PATH in an isolated venv; git auto-discovers it as `git tree`. Upgrade later with `uv tool upgrade git-tree`.

Optional one-time setup for the man page (so `git tree --help` works; otherwise use `git tree -h`) and the bundled `git-tree` [Agent Skill](https://agentskills.io):

```sh
git tree install manpage     # writes ~/.local/share/man/man1/git-tree.1
git tree install skills      # symlinks the bundled git-tree skill into ~/.claude/skills and ~/.agents/skills
```

git-tree bundles one `git-tree` skill organized into topic files. Run `git tree skills` to check its install state across destinations. `git tree install skills` installs at user scope (every repo) as symlinks, refuses to overwrite paths git-tree did not create, and removes git-tree's own retired skill links after a successful install.

## Commands

Run `git tree -h` for the full command list and JSON contract, and `git tree <cmd> -h` for each command's arguments and flags.

- **Inspect**: `git tree` shows branch status across the tree; `log` shows a `git log` graph for the tree.
- **Shape**: `branch` creates a new child branch with a worktree; `split-parent` and `split-child` split the current branch into parent and child; `attach` and `detach` link or unlink a branch; `remove` deletes a subtree's worktrees and unregisters its branches (keeping refs); `rebuild` recreates a corrupted worktree from its branch tip.
- **Cascade and push**: `propagate` cascades a branch's changes to its descendants. `continue` resumes an interrupted cascade after a conflict. `rebase` reparents a branch onto a new base, rebases it there, and cascades; `push` force-pushes a branch and its descendants with lease checks.
- **Tooling**: `install`, `skills`, `manpage`, and `completions` install or list bundled agent skills and the man page, and emit shell completions. Diagnostics (echoed git commands, previews, prompts, warnings, errors) always go to stderr; scripts and AI agents can pass `--json` on any command except `log`, `manpage`, and `completions` for one JSON object on stdout.

> [!WARNING]
> These commands touch more than the current branch:
>
> - **`propagate`, `continue`, `rebase`, `push`**: act on the named branch (default: current) and all its descendants, rebasing or force-pushing the whole subtree.
> - **`remove`**: deletes worktrees and unregisters the entire subtree (branch refs are kept).
> - **`split-child`**: rewinds the current branch with `git reset --hard` and re-points its existing child branches onto the new branch.

## Examples

Each example shows the tree before → after; `*` marks the branch you run the command from.

```
# On fused-rmsnorm-kernel, add a child branch to try an fp8 variant.

git tree branch ~/worktrees/rmsnorm-fp8 rmsnorm-fp8

  * fused-rmsnorm-kernel        * fused-rmsnorm-kernel
  ├── rmsnorm-triton-bench      ├── rmsnorm-triton-bench
  └── rmsnorm-unit-tests    →   ├── rmsnorm-unit-tests
                                └── rmsnorm-fp8  ← new
```

```
# On bf16-mixed-precision (which has a child bf16-eval), peel its earlier autocast
# commits up into a new base branch; the child stays beneath bf16-mixed-precision.

git tree split-parent

  fsdp2-sharding                  fsdp2-sharding
  └── * bf16-mixed-precision      └── bf16-autocast               ← new base (earlier commits)
      └── bf16-eval           →       └── * bf16-mixed-precision  (later commits)
                                          └── bf16-eval           (unchanged)
```

```
# On bf16-mixed-precision, peel its later grad-clip commits down into a new child;
# its existing child bf16-eval follows onto the new branch.

git tree split-child

  fsdp2-sharding                  fsdp2-sharding
  └── * bf16-mixed-precision      └── * bf16-mixed-precision  (earlier commits, kept)
      └── bf16-eval           →       └── bf16-grad-clip      ← new child (later commits)
                                          └── bf16-eval       (followed the new branch)
```

```
# Move bf16-mixed-precision from fsdp2-sharding over to fused-rmsnorm-kernel.

git tree detach && git tree attach fused-rmsnorm-kernel

  main                                main
  ├── fused-rmsnorm-kernel            ├── fused-rmsnorm-kernel
  └── fsdp2-sharding              →   │   └── * bf16-mixed-precision
      └── * bf16-mixed-precision      └── fsdp2-sharding
```

```
# fsdp2-sharding is a feature branch of several commits with a stack on top. You PR it and
# it gets squash-merged into main. To re-home the stack onto the merged base:
#   1. git pull                         (in main's worktree: pick up the squash commit)
#   2. git tree rebase main bf16-mixed-precision
#                                       (re-parent onto main, drop fsdp2-sharding's merged
#                                        commits, propagate to bf16-eval)
#   3. git tree remove fsdp2-sharding   (tear down the merged, now-childless parent)

  main                                main
  └── fsdp2-sharding  (merged)    →   └── * bf16-mixed-precision  (re-homed onto main)
      └── * bf16-mixed-precision           └── bf16-eval           (propagated)
          └── bf16-eval
```

(After step 3, `fsdp2-sharding` is gone from the tree; its branch ref is kept.)

`git tree rebase` reparents a branch (the second argument, or the current branch) onto `<target>` and rebases the branch's own commits there, excluding the old parent's now-redundant commits (via the recorded fork boundary, so a squash-merged parent's commits drop out), then cascades the result to every descendant. Think of it as three steps:

1. `git tree attach <target> [branch]`: record the new parent (no history change).
2. rebase the branch itself onto `<target>`.
3. `git tree propagate`: cascade the descendants.

The middle step is the part `attach` and `propagate` don't do.

### Resuming after a conflict

When `propagate` or `rebase` hits a conflict, resolve it in the worktree git-tree names and stage the files with `git add`. Run the printed **`git tree continue <branch>`** command with any flags it includes. Use the branch you started from so the cascade reaches the rest of its subtree. If `rebase` stopped while moving that branch, git-tree has already recorded the new parent and finishes the interrupted rebase first.

```
# You add commits to the `dataloader` worktree and propagate the change down.
# Rebasing `augment` conflicts, so the cascade stops mid-rebase.

git tree propagate dataloader

  * dataloader (new commits)     * dataloader
  └── augment              →      └── augment      ← CONFLICT: cascade stops
      └── sampler                     └── sampler  (not reached yet)

# Resolve the conflict in augment's worktree, `git add` the files,
# and finish with `git tree continue dataloader` (no need for `git rebase --continue`).
# augment's rebase finishes and propagation continues to sampler.

git tree continue dataloader

  * dataloader                   * dataloader
  └── augment              →      └── augment      (resolved + rebased)
      └── sampler                     └── sampler  (propagated)
```

## How it works

The tree lives entirely in git config: no external files, no commit labels, no hooks. Each branch records its edge and fork point, and the tree's single remote lives on the root:

```
git config branch.<name>.tree-parent-branch <parent-branch>   # which branch it stacks on
git config branch.<name>.tree-fork-commit   <commit>          # where it forks from that parent
git config branch.<root>.remote             <remote>          # the tree's single remote (on the root)
```

`tree-parent-branch` records which branch this one stacks on, and `tree-fork-commit` records the parent tip it was last rebased onto (set on `branch`/`attach`/`split-parent`/`split-child` and updated after every successful rebase). The fork commit lets a rebase replay *only* the branch's own commits: once the parent moves ahead, `merge-base(parent, child)` drifts off the real fork point, so the stored commit is the only reliable boundary. That keeps a parent's reorder, split, or `git pull --rebase` from corrupting its descendants and makes an interrupted propagate resumable.

Every branch in a tree has its own worktree. Multi-branch operations verify worktrees upfront, cascading rebases check submodule health and automatically stash and pop dirty worktrees, and worktree-creating commands initialize submodules automatically.

## Links

Design principles: [docs/north-star.md](docs/north-star.md). Architecture: [docs/architecture.md](docs/architecture.md). Contributor guide: [AGENTS.md](AGENTS.md).
