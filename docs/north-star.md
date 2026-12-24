# North Star

## Principles

1. Light wrapper over plain git: automate cascading-rebase bookkeeping and nothing more; echo every mutating git command and its output so the user can drop back to plain git at any moment.
2. Minimal, git-native state: store only `branch.<name>.tree-parent-branch`, `branch.<name>.tree-fork-commit`, and root `branch.<root>.remote` in git config; read everything else from git.
3. Standalone package: zero runtime dependencies (Python 3.11+ stdlib only), self-contained install, man page, and skills, with zero references outside the package.
4. One effect per operation: validate worktrees, submodules, cleanliness, and fork freshness upfront; either apply cleanly or refuse before mutating.
5. One command, one behavior: no state-dependent mode switches, no flag whose meaning depends on another flag, and no silent no-op flags on commands that do not support them; split multi-mode commands instead.
6. Clean stream separation: stdout carries data only (query output, nothing on a successful mutation, or exactly one JSON object on every exit under `--json`, including usage errors); stderr carries all diagnostics (echoed git commands and output, previews, prompts, warnings, errors), with color governed by `NO_COLOR` and stream TTY and always off under `--json`.
7. One schema per command: state changes values, never key presence, and `--dry-run` returns the same shape as the real run; cascading mutations return affected `branches` in order (`push` adds `skipped`), and other mutations stay bare.
8. Predictable errors and exit codes: exit `0` ok, `1` unexpected git/OS failure, `2` usage, `3` resumable conflict, `4` precondition, `5` not a tree branch; every refusal with a single runnable next step carries a runnable `remedy` argv, with sentence-case messages and `error: ` added once at render.
9. Help is the single, concise source of truth for command semantics and the JSON contract; the man page and shell completions derive from the parser, and the README covers install and workflow only.
10. Mechanisms over workflows: the CLI provides branch-tree primitives; multi-step user workflows live in opt-in skills that reference `-h` rather than duplicating flag prose.
11. Pure functions decide from collected git facts (graph, fork boundaries, stale-fork checks, preconditions) and return closed values; I/O gathers facts and executes git commands.
12. Checked invariants over conventions: architectural layering, command registration, skill command parsing, and help/contract completeness are enforced in tests.

## Keep

- Git-config-only state (two branch keys plus root remote).
- Fork-boundary (`--onto`) replay so upstream rewrites never re-conflict.
- Stale-fork patch-equivalence detection before rewriting.
- Submodule health and `submodule.recurse` pre-flight gates before `git status` or `reset --hard`.
- Explicit conflict resume with runnable `remedy` argv and rerere auto-replay.
- Single-source-of-truth parser driving dispatch, `-h`, roff man page, and bash/zsh completions.
- Strict-`xfail` tests as the live bug list.
- Real-git isolated integration tests with zero git mocking.
