---
name: git-tree
description: Manage stacked git branches and worktrees with git-tree (`git tree`). Use when invoked with `/git-tree`, or when starting a stacked branch or worktree, propagating changes to descendants or resuming an interrupted cascade (`git tree continue`), cleaning up after a squash-merge, diagnosing and repairing orphans, cycles, stale forks, broken worktrees or submodules, and stuck rebases, opening a stack of GitHub PRs for a branch chain, or running ordinary git-tree operations (split-parent, split-child, attach, detach, rebase onto a new parent, push, or inspecting the tree).
---

# git-tree

Read only the topic file that matches the user's ask.

| Ask | Read |
| --- | --- |
| Start a new stacked branch and worktree | `new-branch.md` |
| Propagate changes, resolve cascade conflicts, or resume a known git-tree cascade | `continue.md` |
| Clean up a stack after a branch was squash-merged | `land.md` |
| Repair orphans, cycles, stale forks, broken worktrees/submodules, or an uncertain rebase | `doctor.md` |
| Open a GitHub native stack of draft PRs for a git-tree branch chain | `stack-prs.md` |

- **Interrupted versus uncertain rebases**: route a known interrupted git-tree cascade to `continue.md`; route any rebase whose ownership is uncertain to `doctor.md`.
- **Single operations (no topic needed)**: for a straightforward single operation (`split-parent`, `split-child`, `attach`, `detach`, `rebase`, `push`, or inspecting the tree), read `git tree <cmd> -h` (or `git tree -h`) and run the command directly. Do not duplicate CLI documentation; `-h` is the source of truth for flags and JSON schemas.

## Shared rules

- Query tree state with `git tree --json`, and pass `--json` on mutations whose outcome you branch on. Pass exact branch names from JSON, even when a tag shares that name.
- Check structured fields first: `error.kind`, the exit code (`0` ok, `1` error, `2` usage, `3` conflict, `4` precondition, `5` not a tree branch), `error.remedy`, `error.conflicted_files`, `branches`, and `skipped`.
- Many refusals share the generic `precondition` kind, and some details exist only in human diagnostics on stderr (which rebase is foreign, which git operation is unfinished, which files are unstaged, or a stash commit SHA). Read stderr and inspect the worktree for those.
- Run a returned `error.remedy` only when it matches the user's intent.
- Never push without the user's explicit approval each time.
- Treat a refusal as a question for the user, never as an obstacle to bypass with `--force`.
