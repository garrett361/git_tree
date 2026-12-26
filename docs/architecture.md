# Architecture

## 1. Concepts

- **Tree**: a rooted hierarchy of local git branches connected by parent edges. A repository can hold multiple independent trees (a forest). A tree has one remote, read from its root branch.
- **Branch**: a local ref participating in a tree. Non-root branches have a recorded parent and fork commit; root branches have no parent edge and no `BranchInfo` entry.
- **Parent edge**: the directed dependency `parent -> child` saying that `child` stacks its own commits on top of `parent`.
- **Fork commit**: the commit on `child`'s history separating upstream history from `child`'s own commits (normally the `parent` tip `child` was last rebased onto). It is the exclude boundary passed to `git rebase --onto refs/heads/<parent> <fork>`.
- **Worktree**: a git checkout of a branch. In practice most non-root branches live in linked worktrees so the whole tree stays checked out at once, though a non-root branch can live in the primary worktree or have no worktree at all (for example after `split-parent --no-worktree` or `attach <parent> <branch>`); cascades require every in-scope branch to have a worktree.
- **Cascade**: a breadth-first traversal (`Graph.downstream_from()`) that rebases every descendant of a changed branch in topological order (parents before children).
- **Resume**: continuing a cascade that halted on a merge conflict by finishing the interrupted rebase, recording its actual replay base, rebasing onto the live parent if it moved while paused, and continuing through the remaining descendants.

## 2. Dependency storage

Tree commands and JSON use exact local branch names. Git revision arguments use `refs/heads/<name>` so a tag with the same name cannot redirect history operations. Parent edges always target local branches: `attach` and `rebase` reject tags, remote-tracking refs, and raw commits up front because `discover()` drops any edge whose parent is not a local branch and reports the child as orphaned. Legacy `heads/<name>` tree keys and parent values still refer to `<name>` unless a literal branch named `heads/<name>` exists. An existing parent edge under the exact name takes precedence. A legacy root remote is used only when a parent edge names the alias and the exact root has no remote.

All tree metadata lives in git config with no external state files or commit labels:

- `branch.<name>.tree-parent-branch <parent>`: the structural edge naming the branch `<name>` stacks on.
- `branch.<name>.tree-fork-commit <commit>`: the parent tip `<name>` last rebased onto, set on `branch`, `attach`, `split-parent`, and `split-child`, and updated after each successful rebase.
- `branch.<root>.remote <remote>`: the tree's single remote, resolved via `_root_remote` and `root_of` for push and status rather than per branch. When an operation inserts a new root above an old one (such as a root split or rebasing onto a branch outside the tree), `_carry_remote_to_root` copies the old root's remote onto the new root if it lacks one while keeping the old root's key in case it still roots sibling branches.

`_all_branch_config` reads `git config --list -z` in one subprocess and splits `branch.<subsection>.<var>` on the last dot because branch names may contain dots while tree variable names do not; `-z` separates keys from values with a newline so values containing `=` stay unambiguous.

`detach` relies on `discover()` pruning hand-edited dependency cycles so it remains the recovery path for cyclic config. It carries the tree's remote onto the detached branch only when the branch has children and becomes a new root (reading the old root before unsetting tree config), because `branch.<name>.remote` is git's own key and setting it on a leaf leaving the tree would retarget plain `git push`.

`_get_fork_commit` honors the stored fork commit only when it resolves to an ancestor of the branch; otherwise (a missing key, legacy branch, or manual history rewrite that moved the stored SHA off the branch's line) it falls back to `git merge-base refs/heads/<parent> refs/heads/<branch>`. That stored boundary is required once a parent moves ahead of its child, because `merge-base(parent, child)` drifts backward when the parent is amended or rebased.

`--fork <commit>` on `attach` and `rebase` sets the boundary explicitly; `_resolve_fork_arg` refuses a commit that is not an ancestor of the branch, since `_get_fork_commit` would silently ignore it. Without `--fork`, `attach` records `merge-base`, with one deliberate exception: re-attaching a branch to its current parent keeps the existing recorded fork when it is still an ancestor of the branch and not an ancestor of the merge-base (the parent was rewritten, so the merge-base drifted below it). A recorded fork at or below the merge-base is replaced, because `fork..merge-base` is already on the parent and replaying it would conflict. Attaching to a new parent always records the merge-base. To reset a kept fork to the merge-base, pass `--fork $(git merge-base refs/heads/<parent> refs/heads/<branch>)` explicitly.

## 3. Cascade, fork boundary, and resume

A cascade runs in topological order (BFS via `Graph.downstream_from()`). Before rewriting anything, `_require_ready` verifies that every in-scope branch has a worktree (`_require_worktrees`), healthy submodules (`_require_healthy_submodules`), and a clean or resumable worktree state (`_require_clean_state`). `_require_clean_state` allows a clean git-tree-owned mid-rebase as a resume point and plain dirty worktrees (which `_rebase_branch` stashes), while refusing foreign rebases, unresolved conflicts, and pending merges, cherry-picks, or reverts. `_pending_sequencer_op` inspects per-worktree `--git-path` state files (`MERGE_HEAD`, `CHERRY_PICK_HEAD`, `REVERT_HEAD`, and `sequencer/` for multi-commit cherry-picks or reverts that lack a `*_HEAD` file between commits) because once conflicts are staged `git status` reports ordinary staged changes and `git stash push` would silently wipe the pending operation.

For each child, `_rebase_branch` stashes a dirty worktree, runs `git rebase --no-reapply-cherry-picks --onto refs/heads/<parent> <fork>`, records `rev-parse refs/heads/<parent>` as the new fork commit on success, and pops the stash. `_stash_push_if_created` detects stash creation by comparing `refs/stash` before and after `git stash push` rather than parsing locale-dependent stdout. `_propagate_descendants` prints each child's result to stderr as it finishes so already-rebased branches remain visible if a later descendant hits a conflict. Three git configs are explicitly disabled on every rebase invocation:

- `rebase.updateRefs=false`: prevents git from relocating sibling local branches sitting on replayed commits; git-tree moves refs only through its own cascade.
- `rebase.autoSquash=false` and `rebase.rebaseMerges=false`: prevent non-`pick` verbs (`fixup`, `label`, `merge`) from entering the rebase todo list, which `_is_interactive_rebase` uses to distinguish user-started interactive rebases from git-tree's own cascade. Git's merge backend writes `rebase-merge/interactive` for every rebase (including non-interactive cascades), so `_is_interactive_rebase` ignores that file and checks for `amend` (present during `edit`/`reword`) or any non-`pick` verb in `done` or `git-rebase-todo`, accepting that an all-`pick` interactive rebase is indistinguishable and safe to continue.

If `git rebase --onto` exits non-zero with no active rebase, `_rebase_onto` treats it as success only when `HEAD` actually moved and raises otherwise so hook rejections or bad refs never masquerade as success. When a rebase stops on an empty patch (kept defensively for older git or the legacy apply backend because git-tree pins no rebase backend, whereas git >= 2.34's default merge backend auto-drops empty commits), `_skip_empty_commits` skips only when `_replay_is_empty` (`git diff --quiet HEAD`) confirms both index and tracked worktree files match `HEAD`. Checking absence of unmerged entries is not enough, because a staged resolution or tracked edit also has no unmerged entries and `git rebase --skip` hard-resets them, while untracked files are untouched and any non-zero exit refuses to skip. If unstaged changes remain, `_refuse_unfinished_replay` asks the user to save them separately. Even a path-specific stash can remove a staged conflict resolution. Stash recovery hints always cite the stash commit SHA rather than `stash@{0}`, because `refs/stash` is shared across all worktrees in a repository. Conflict resolutions auto-replay across the cascade via `-c rerere.enabled=true` unless `--no-auto-rerere` is passed.

On a real conflict, `_conflict_exit` leaves the worktree mid-rebase and raises `ConflictError` (exit 3) carrying the stuck branch (in both `branch` and `branches`), worktree, and conflicted files. `propagate` refuses to start while the named branch or any descendant is mid-rebase. `continue` requires a paused rebase in that subtree, or on the named branch itself with `--no-descendants`. It skips confirmation because the cascade was already confirmed.

Before resuming, `continue` checks ownership and verifies no unmerged files remain. `_foreign_rebase_reason` rejects a missing tree-parent, an interactive rebase, an unreadable `onto` base, or an `onto` that is neither the tree-parent nor its ancestor. Then `_resume_branch` finishes the rebase with `GIT_EDITOR=true` and records the fork at `actual_onto`, the base Git replayed onto. Using the live parent here could exclude the branch's own commits. A second leg runs `_rebase_branch` from `actual_onto` onto the live parent, picking up any commits the parent gained while interrupted.

`rebase` records the new parent and carries the remote onto the target tree's root (reading both roots from the pre-rebase graph) before rebasing, so conflicts resume through the same path. Git already holds the replay range selected by `--fork`. Before reparenting, `rebase` explicitly refuses an active rebase on the named branch (passing a branch by name bypasses `_resolve_cascade_branch` on a detached mid-rebase HEAD and would reparent over the paused rebase) or on any descendant (moving the branch would invalidate the descendant's `onto` base so the cascade would later reject it as foreign); both checks run ahead of `_require_clean_state` and `_require_ready`, which admit clean git-tree mid-rebases as resume points for `continue`. Retrying that blocked command still requires its original `--fork` and `--allow-stale-fork` settings.

## 4. Stale-fork detection

`_stale_fork_boundary` (in `_graph.py`) and its pre-flight gate `_require_fresh_forks` (in `_guards.py`) catch a common post-rewrite hazard before any rebase runs: a branch that does not descend from its parent and whose replay range `fork..branch` opens with its own copies of commits the parent already gained since `fork` (typically after the parent was rewritten and the branch was attached at their merge-base). `--no-reapply-cherry-picks` cannot drop these copies because `fork` is passed as `<upstream>`, so nothing on the parent side is compared and replaying them causes spurious conflicts.

Detection works in two stages and skips any range containing merge commits:

1. Collect the leading commits of `fork..branch` whose subjects match `fork..parent`, matching each parent commit at most once.
2. Run `git cherry refs/heads/<parent> <last> <first>^` over that run and take only the leading commits marked `-` (patch-equivalent to a commit on `parent`), so a commit matching only by subject (such as a generic "wip" commit) is never falsely dropped.

If any copies are found, the last copy's SHA is the suggested `--fork` boundary. Fresh `propagate` and `rebase` runs refuse before rewriting with `ErrorKind.STALE_FORK` and per-branch `--fork` fixes (overridable with `--allow-stale-fork`), and the JSON forest query surfaces the boundary as `stale_fork`. `continue` skips stale-fork detection because the cascade's descendants were already checked before it started and a half-replayed range would misread; `rebase --fork` skips it for the named branch because the caller supplied its boundary explicitly, while still checking its descendants.

## 5. Submodule gates

Submodule readers live in `_worktree.py` and pre-flight gates in `_guards.py`:

- `_submodule_paths(worktree)` parses `.gitmodules` with `configparser` and returns existing paths. Because git accepts `.gitmodules` syntax that `configparser` rejects (such as repeated `[submodule "x"]` sections), parse failures raise `TreeError`: cascade health checks warn and let git surface any submodule failure.
- `_check_submodule_health(worktree, submodule_path)` resolves the submodule's `.git` file to its gitdir and checks that `HEAD` exists without invoking git, since git crashes on corrupted submodules. A missing `.git` (uninitialized) counts as healthy for cascades because rebasing needs no submodule content.
- `_require_healthy_submodules` runs before `_require_clean_state` in `propagate`, `continue` and `rebase` because `git status` crashes on a corrupted submodule.
- `_require_initialized_submodules` guards `split-child` (the one path that runs `git reset --hard` in an existing worktree) and also runs before `git status`. It refuses only when `submodule.recurse` is true, inspecting the gitlinks recorded by the target commit (`_gitlink_paths`) rather than `.gitmodules` on disk: a submodule added by the target is invisible on disk, one dropped by the target needs no recursion, and an unchanged uninitialized gitlink still aborts `reset --hard` after partly rewriting the index and worktree. A missing `.git` suggests `git submodule update --init --recursive`; an unresolvable `.git` suggests `git tree rebuild`, because `init` can fail on a half-created gitdir.
- `_init_submodules` and `_init_submodules_or_warn` populate submodules after worktree creation, since `git worktree add` never populates submodules on any git version. `branch`, `split-parent`, and `split-child` warn on failure (skippable with `--no-submodule-init`); `rebuild` previews submodule initialization from the branch tip's committed `.gitmodules` (since the corrupted worktree may be missing files) and raises on failure because repairing submodule health is why it ran.
- `inspect_worktree_hazards` walks gitlinks in each checkout's index because Git skips uninitialized submodules even when their directories contain files. Display and `--json` leave `ignore_submodules` and `untracked_files` unset in `_worktree_status` so status honors the user's git config, whereas `inspect_worktree_hazards` passes explicit `--ignore-submodules=none` (or `all` after flagging an unreadable submodule) and `--untracked-files=normal` overrides so repo config (`diff.ignoreSubmodules`, `status.showUntrackedFiles`) cannot hide dirty work before deletion. Both `remove` and `rebuild` require `--force` for uncommitted changes, populated uninitialized submodules, unreadable or malformed `.gitmodules`, broken submodule pointers, or any failure to verify status. This includes files marked assume-unchanged or present on disk with the skip-worktree bit set. Ignored files are outside the status check and are deleted with the directory. Both commands also require `--force` for a worktree with an active rebase, because a stopped rebase can have a clean working tree (such as after an `--exec` failure or an empty-patch stop) while the worktree's detached `HEAD` and `HEAD` reflog hold the only reference to already-resolved conflicts.
- `remove` and `rebuild` refuse the main worktree and directories containing another registered worktree. Both recheck the path, branch, linked gitdir and lock before deletion, even with `--force`. The gitdir's `gitdir` file points back to the checkout, so the registration can be identified even when the checkout's `.git` file is corrupt, and `_has_active_rebase_safe` (used by `_mid_rebase_branches`, `remove`, and `rebuild`) treats `git rev-parse` failures on a broken or missing worktree as False so corrupt checkouts can be inspected and repaired without aborting early.
- Git can drop a registration even when it fails to delete the directory. For a locked worktree, `--force` therefore deletes the directory while the lock is still in place. This uses the same fallback as a broken checkout. After verifying the directory is gone and the registration is unchanged, `git worktree remove <path>` clears only that registration, with two `--force` flags for an inspected lock.

## 6. Commands

Command semantics, flags, and the JSON envelope contract live in `git tree -h` and `git tree <cmd> -h`. Architecturally, commands fall into four roles:

| Role | Mechanism | Commands |
| --- | --- | --- |
| Inspect | discover graph and hydrate status, or stream `git log` | `tree` (default), `log` |
| Reshape | manage edges and worktrees | `branch`, `attach`, `detach`, `split-parent`, `split-child`, `remove`, `rebuild` |
| Cascade and sync | cascade, resume or push | `propagate`, `continue`, `rebase`, `push` |
| Tooling | list or install skills/man page, emit completions | `install`, `skills`, `manpage`, `completions` |

git-tree bundles one `git-tree` Agent Skill (a `SKILL.md` router with topic files) under `git_tree/skills/git-tree/`, installed via `git tree install skills` as a directory symlink into `~/.claude/skills/` and `~/.agents/skills/`. Both Claude Code and Codex read the agentskills.io `<dir>/<name>/SKILL.md` layout and follow user-scope directory symlinks, so one bundled copy serves both harnesses while skipping Codex's deprecated `~/.codex/skills/`. Ownership checks the symlink's stored target shape (`.../git_tree/skills/<name>`) rather than resolving it, so moved clones, venv rebuilds, and dangling links stay recognized and repairable while foreign paths are refused. After installing cleanly into every destination, `git tree install skills` removes git-tree's own retired skill links and leaves foreign entries untouched.

stdout carries data only (the human tree view, the human `skills` listing, `log`, `manpage` roff, `completions`, `-h`/`--help`, `--version`, or the single JSON envelope under `--json`, including argparse usage errors; `-h`/`--help` and `--version` stay plain text even with `--json`); stderr carries all diagnostics (`git_echo` commands formatted with `shlex.join` and `-C <cwd>` plus git's output, previews, prompts, warnings, and errors) in both modes. Color follows `NO_COLOR` and the target stream's TTY and is always disabled under `--json`, where `_run` also sets `TERM=dumb` for git subprocesses so git emits no terminal escape sequences. The JSON envelope has no version field: forward compatibility relies on consumers ignoring unknown fields and default-arming unknown `error.kind` values, pinning the tool version for stability. Each JSON-capable command has one fixed schema whose key set never varies with state or `--dry-run`: queries (`tree`, `skills`) return their payloads (`tree --json` always returns the full forest regardless of current branch or `--all` since callers often query from off-tree and JSON has no clutter cost; it drops top-level `orphans` in favor of always-present `branches[].orphaned_parent`, appends orphaned and cyclic branches whose edges were dropped so childless broken branches still surface with their worktree and status, keeps `cycles` because pruning cyclic parent edges erases cycle grouping and loop order from `branches[]`, adds top-level `current`, and reports the effective `fork_commit` boundary), cascading mutations (`propagate`, `continue`, `rebase`, `push`, `remove`) return affected `branches` in parents-first order (`push` adds `skipped`), and other mutations stay bare (`{command, ok: true}`).

`push` intentionally never fetches before `git push --force-with-lease`: without an explicit expected ref, `--force-with-lease` compares the remote against the local remote-tracking ref, so fetching first would advance that ref to a teammate's commit and let the force-push silently clobber it.

`_render_error` adds `error: ` once to git-tree's own message on stderr. JSON `error.message` contains the same text without the prefix. Git-tree forwards git's stderr as is, including any prefixes git supplies. Argument parsing keeps argparse's wording.

Only three cases can supply `error.remedy` argv. Previews and all other refusals give guidance only.

- On a conflict in a rebase git-tree owns (exit 3), or when one such rebase blocks `propagate` (exit 4), resolve and stage any conflicts before running `continue`. The resume preserves `--no-descendants` and `--no-auto-rerere` from the invocation. If nothing is paused, `continue` cannot infer that the user wants a fresh cascade and offers guidance only.
- For one stale fork, retry the named rebase with `--fork`, preserving scope, rerere settings and any explicit `-y`. For a stale descendant, run `attach <parent> <branch> --fork` and retry the original command.
- If push lacks a root remote and the repository has exactly one remote, set it with `git config` and retry the push.

## 7. Code structure

```mermaid
flowchart TB
  L6["L6: CLI surface (parser, main, JSON envelope)"]
  L5["L5: Command handlers (flat, no cross-imports)"]
  L4["L4: Display, pre-flight gates, cascade engine, split helpers"]
  L3["L3: Dependency graph, discovery, fork & stale-fork"]
  L2["L2: Worktree status, porcelain, rebase/sequencer/stash, submodules, removal"]
  L1["L1: Git subprocess, color, config, branch refs, prompt, skills"]
  L0["L0: Errors, subcommand registry, roff & completion renderers"]
  L6 --> L5
  L5 --> L4
  L4 --> L3
  L3 --> L2
  L2 --> L1
  L1 --> L0
```

`git_tree/` is organized into flat modules in a strictly acyclic, one-way import graph. `RANK` in `tests/test_repo_structure.py` is the authoritative module list and layer order; do not duplicate the per-module list in docs.

- **L0** holds dependency-free foundations: error types and the closed `ErrorKind` `StrEnum`, the `@subcommand` registry (which rejects duplicate names because `argparse` accepts duplicate subparser names silently and lists them twice in `--help`), and the parser-driven man page and shell-completion renderers (where `_escape_roff_line` must escape backslashes before literal quote escapes so later `\(` sequences are not double-escaped).
- **L1** wraps git subprocesses, ANSI color, branch-ref helpers, config access (including fork-commit and tree-config reads and writes), interactive prompts, and bundled skill discovery and ownership checks.
- **L2** reads and manipulates worktree-scoped state: porcelain status and worktree-list parsing (`_worktree_entries`), rebase/sequencer/stash state readers, submodule inspection and initialization, and identity-checked worktree removal (`RemovalTarget`).
- **L3** models the branch dependency graph (`Graph`, frozen `BranchInfo`), gathers git config, worktree list, and rebase state in `discover()` for pure `build_graph()`, exposes `warn_graph_diagnostics()` so each command emits orphan/cycle warnings to stderr once per invocation, resolves roots and `--fork` arguments, and detects stale forks. `Graph` carries `parent_of`, `children_of`, `branches`, `worktree_of` (including roots, which have no `BranchInfo`), plus `cycles` and `orphans` diagnostics. `build_graph()` drops `prunable` worktrees (directories removed without `git worktree prune`) so they degrade cleanly to missing worktrees, recovers branch names for detached mid-rebase checkouts (including the main worktree), and prunes cyclic parent edges while keeping each cyclic node's `branches` entry and non-cyclic children so an unrelated cycle does not block healthy trees.
- **L4** holds tree display (including concurrent worktree hydration via `BranchSnapshot` and JSON serialization), pre-flight safety gates, the cascade engine, and shared split-command helpers.
- **L5** holds every per-command handler. Command modules never import each other; helpers shared by multiple commands live below L5 (such as `_guards`, `_engine`, `_split`, or `_skills`).
- **L6** (`cli.py`) owns the CLI boundary: `_build_parser()` (the single source of truth feeding dispatch, `-h`, roff man page, and bash/zsh completions), `main()`, JSON envelope rendering, flag scoping (`--all` rejected with subcommands, `-y/--yes` only on confirming commands, `--json`/`--no-input` registered both at top level and via a shared subparser parent with `default=argparse.SUPPRESS` so an omitted trailing flag does not clobber a leading one, and `_NON_JSON_COMMANDS` `log`/`manpage`/`completions` rejecting `--json` and leading `--no-input` with exit 2), and the two non-envelope commands (`completions` and `manpage`).

`__init__.py` (which imports every `_cmd_*` subcommand module to run its `@subcommand` decorator) and `__main__.py` (which invokes `cli:main`) sit outside the rank table in `NOT_LAYERED`.
