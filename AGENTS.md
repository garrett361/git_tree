# git-tree

Cascading rebase tool for branch dependency chains. Manages branches that form trees (A → B → C) and automates propagating changes downstream.

## Design philosophy

**Goal**: edit any branch in a dependency tree (each in its own worktree) with plain git and propagate the change to all descendants, replaying only each branch's own commits so already-upstream work never re-conflicts. See README "Goals".

git-tree is a deliberately **light wrapper around plain git**. It automates the bookkeeping of cascading rebases but should never obscure what git is doing. Two principles guide changes:

- **Minimal state**: dependency edges live in git config (see Architecture), not external files or commit labels. Anything git already knows is read from git, never duplicated.
- **Explicit and transparent**: prefer surfacing the underlying git operations over hiding them. Side-effecting commands echo the git invocation and reprint git's own output (`git_echo`); `git tree log` streams git directly. Data-query calls and the internal tree-config bookkeeping (the `branch.<name>.tree-*` / root `remote` writes) are captured silently — each command narrates the structural change in prose instead. When in doubt, show the git command and its output rather than a hand-rolled summary.
- **Standalone**: git-tree lives inside a larger repo today but is written as an independent piece of work that could be `git init`'d into its own repo tomorrow with zero edits. Nothing under `git_tree/` may presume that host or read/write files outside it: use location-neutral paths like `/path/to/git_tree`, keep install/man-page/skill-install logic self-contained (no external scripts), and let `pyproject.toml` declare everything needed to build alone. A host repo may wrap the install as an *external consumer*, but that wrapper lives on the host's side, never here — such integration is the host's concern, not git-tree's.

## Install

```sh
uv tool install -e /path/to/git_tree   # editable, on PATH as git-tree
```

No git alias needed — git auto-discovers `git-tree` on PATH as `git tree`.

**Skills**: `git tree skills --install` symlinks the bundled [Agent Skills](https://agentskills.io) under `git_tree/skills/` into `~/.claude/skills/` (Claude Code) and `~/.agents/skills/` (Codex), at user scope so they apply in every repo. Both harnesses read the same `<name>/SKILL.md` layout, ignore frontmatter keys they don't know, and follow directory symlinks, so one bundled copy serves both and an editable install stays live. `--dir DIR` installs elsewhere. Install only ever writes symlinks, and ownership is decided by the link's *stored target* shape (`.../git_tree/skills/<name>`), not by resolving it: a moved clone, a non-editable reinstall, or a rebuilt uv venv would otherwise make git-tree disown its own links and refuse to reinstall over them, and reading rather than resolving keeps a dangling link repairable. Anything that is not such a symlink belongs to someone else and is refused rather than overwritten.

`git_tree/skills/` is the **source of truth for user-facing workflow procedures** (squash-merge cleanup, conflict resolution, repairing a broken tree, plan handoff and pickup, opening a stack of GitHub PRs for a branch chain). It is deliberately not duplicated here: those procedures run on machines that have no clone of this repo, so they have to ship with the package. Change resume, rebase, repair, or push semantics and the matching `SKILL.md` is a second edit site. `tests/test_skills.py` asserts every `git tree …` in them still parses under the real parser, but it cannot catch semantic drift.

**Man page**: `git tree manpage --install` writes `~/.local/share/man/man1/git-tree.1` (roff generated from the argparse parser, so it never drifts from `-h`). This is what makes `git tree --help` work: git routes `--help` to `man git-tree`. `uv tool install` can't place a discoverable page (it symlinks only the script onto PATH; the packaged page stays in the venv), so git-tree writes its own. Keep it self-contained here (no external script) so it survives if `git_tree` becomes a standalone repo.

## Dev commands

```sh
uv sync                          # install deps
uv run pytest tests/ -q          # run tests
uv run ruff check . --fix        # lint + autofix
uv run ruff format .             # format
uv run ty check git_tree/        # type check
```

Verify everything before committing (checking forms, no mutation — mirrors CI):

```sh
uv run ruff format --check . && uv run ruff check . && uv run ty check git_tree/ && uv run pytest tests/ -q
```

Fast inner loop: test files map 1:1 to commands (`test_rebase.py`, `test_push.py`, ...), so iterate on the matching file (seconds) and run the full suite (~2.5 min) before committing.

## Adding a subcommand

A command touches three sites:

1. The `cmd_<name>(args)` handler, in its own `git_tree/_cmd_<name>.py` module, carrying a
   `@subcommand("<name>", "<help>", arguments=arguments)` decorator and, unless it takes no flags,
   an `arguments(p)` function holding its `add_argument` calls.
2. An `import git_tree._cmd_<name>` line in `git_tree/__init__.py`. Importing the module is what
   runs the decorator, and the decorator is what puts it in `_registry.COMMANDS`, which
   `_build_parser` loops over. Without that line the command silently does not exist.
3. A `RANK` entry (4, unless it needs importing by another layer) in
   `tests/test_repo_structure.py`, plus the layer list below.

Only the first is easy to get wrong quietly. Sites 2 and 3 fail loudly: an unranked module fails
`test_every_module_has_a_declared_rank`, and a module missing from `__init__.py` fails
`test_every_command_module_is_registered`, which deliberately imports only `git_tree` so the
decorator cannot run during the test and mask the omission.

The parser remains the single source of truth: those edits wire dispatch (`main()` calls `args.func`), `-h`, the man page (`_render_manpage`), and both shell completions (`_render_completions`). If a value arg should complete branches or paths, tag it inside `arguments(p)` with `_set_completer(p.add_argument(...), "git_heads"/"directories")`.

Commands that emit non-envelope output (`manpage`, `completions`) or have no JSON form (`log`) are special-cased in `main()` before the `args.func` dispatch; `manpage`/`completions` therefore set no `func` (and `cmd_manpage` takes the parser, so it could not be dispatched generically anyway). Completions are generated from the parser, so they cannot drift; `tests/test_agentic.py::TestCompletionGeneration` asserts the generated scripts complete the right tokens per subcommand and parse under the real shells.

## Architecture

**Layout**: 22 flat modules under `git_tree/`, one per layer plus one per command, in an acyclic import graph. Entry point: `git_tree.cli:main` (registered as `git-tree` console script). `cli.py` holds only the CLI surface: the parser, `main`, the JSON envelope, and the two commands that cannot dispatch generically. A module may import only from a strictly lower rank:

- **L0** `_errors` (error types, the `ErrorKind` tag vocabulary), `_registry` (the `@subcommand` decorator and the `COMMANDS` list `_build_parser` reads), `_render` (completion scripts + man page)
- **L1** `_git` (subprocess wrappers, config accessors, worktree/submodule/rebase state readers), `_prompt` (y/N confirm, fzf picker)
- **L2** `_graph` (`BranchSnapshot`, `BranchInfo`, `Graph`, `discover`, root resolution)
- **L3** `_display` (tree rendering, `_tree_json`), `_guards` (pre-flight gates), `_engine` (the cascade), `_cmd_skills`
- **L4** the eleven `_cmd_<name>` modules, one per command, which never import each other (`_cmd_skills` is the exception at L3)
- **L5** `cli`

`tests/test_repo_structure.py` enforces all of this by parsing each module with `ast`, failing with the offending `src -> dst` edge named, so the layering is a checked invariant rather than a convention. It walks `git_tree/*.py` rather than a fixed list, so a new module with no declared rank fails until you add one there and to the list above. Note it counts imports inside `if TYPE_CHECKING:` and inside function bodies: a deferred back-edge is still a back-edge.

The only same-rank edge is `_engine -> _guards`, because `_skip_empty_commits` calls `_refuse_unfinished_replay`. `_cmd_skills` sits at L3 rather than L4, so the rank rule alone would permit a command module importing it; the "no command imports another command" assertion is what actually forbids that, and is strictly stronger than the ranks. Four placements are load-bearing and look wrong out of context, so do not "tidy" them: `Color`/`_use_color`/`_color` live in `_git` because `git_echo` dims its own output; `WorktreeStatus`/`_worktree_status` live there too, apart from the other dataclasses, because `BranchInfo.is_dirty` calls the reader at runtime; `_get_fork_commit` sits in `_graph` while `_set_fork_commit` stays in `_git`, since the getter takes a `BranchInfo` and the setter is called by `_register_child`; and `_tree_json` is in `_display`, not `_graph`, because it calls `_pending_commit_count`/`_ahead_behind`. Each of the alternatives is a cycle. Helpers that two commands share (`_remove_blocking_dirt`, `_auto_rerere`) live in `_guards`/`_engine` for the same reason: otherwise one command module would import another.

**Dependency storage** (git config, no external files/commit labels):
- `branch.<name>.tree-parent-branch <parent>` — the parent branch (structural edge)
- `branch.<name>.tree-fork-commit <commit>` — the parent tip this branch last rebased onto;
  the `--onto <old-base>` exclude boundary, set on branch/attach/split and updated after each
  successful rebase. Required for correct propagate once a parent moves ahead of its child
  (`merge-base` drifts). `_get_fork_commit`/`_set_fork_commit` manage it; a missing key falls
  back to `merge-base`. This boundary is what makes `git tree rebase <target>` equivalent to
  `git rebase --onto <target> <fork-commit>` + `git tree attach <target>` + `git tree propagate`.
  `--fork <commit>` on `attach` and `rebase` sets the boundary explicitly (`_resolve_fork_arg`,
  which refuses a non-ancestor of the branch, since `_get_fork_commit` would ignore it).
  Without `--fork`, `attach` records the merge-base, except that re-attaching to the branch's
  current parent keeps the recorded fork when it is still an ancestor of the branch and not an
  ancestor of the merge-base (the parent was rewritten, so merge-base drifted below it). A
  recorded fork below the merge-base is replaced, since `fork..merge-base` is already on the
  parent and replaying it would conflict. A new parent always gets the merge-base, since the old
  boundary was against a different branch. To reset a kept fork to the merge-base, pass it
  explicitly: `attach <parent> --fork $(git merge-base <parent> <branch>)`.
- **Stale fork** (`_stale_fork_boundary` in `_graph`, gate `_require_fresh_forks` in `_guards`):
  a branch that does not descend from its parent and whose replay range opens with its own copies
  of commits the parent gained since the fork, typically after the parent was rewritten and the
  branch was attached at their merge-base. `--no-reapply-cherry-picks` cannot drop the copies,
  because the fork is passed as `<upstream>` and nothing on that side is compared, so they replay
  and conflict. Candidates are the leading commits whose subjects match the parent's new commits,
  each parent commit at most once; the copies are the leading candidates that are also
  patch-equivalent to a parent commit (`git cherry`), so a commit matching only by subject is
  never dropped. A range with merges is never flagged. `rebase` (the named branch, unless
  `--fork` is given, plus the descendants it cascades) and a fresh `propagate` (not a resume) refuse before rewriting, with
  `kind=stale_fork` and the `--fork` remedy per branch; `--allow-stale-fork` skips the gate. The
  forest reports the suggested boundary as `stale_fork`.

**Key abstractions**:
- `Graph` dataclass: `parent_of`, `children_of`, `branches` dicts + `downstream_from()` BFS. Also carries `worktree_of` (path per branch, roots included — roots have no `BranchInfo`), and `cycles`/`orphans` diagnostics surfaced by discovery.
- `BranchInfo` dataclass: `name`, `worktree` (optional Path), `fork_commit`, `is_dirty`. A tree has one remote, defined on its **root** (`branch.<root>.remote`); push and status resolve it via `_root_remote`/`root_of` rather than per-branch.
- `discover()`: reads worktree list + git config to build the graph

**Submodule awareness** (readers in `_git.py`, the pre-flight gates in `_guards.py`):
- `_submodule_paths(worktree)`: parses `.gitmodules` via `configparser`, returns paths that exist on disk. Raises `TreeError` when the file cannot be parsed (git accepts things `configparser` rejects, e.g. a repeated `[submodule "x"]`); callers deciding whether deleting is safe must treat that as "cannot prove clean" rather than "no submodules".
- `_check_submodule_health(worktree, submodule_path)`: resolves `.git` file → gitdir target → checks HEAD exists. Never shells out (the submodule may be corrupted). A *missing* `.git` counts as healthy: uninitialized is benign to a cascade, which needs no submodule content. That is why `split` cannot lean on this and has its own check below.
- `_require_healthy_submodules(branches, graph)`: pre-flight gate in `propagate`/`rebase`. Must run BEFORE `_require_clean_state` (`git status` crashes on corrupted submodules).
- `_require_initialized_submodules(worktree, commit, branch)`: pre-flight gate at the top of `split --child`, the one path that runs `git reset --hard` in an existing worktree. Refuses only when `submodule.recurse` is set, because that is what makes `reset` recurse and abort with `could not reset submodule index` after the index and working tree are partly rewritten; with recursion off the reset succeeds and merely leaves submodules stale, which is the user's call. Same ordering constraint as above: it runs before the `git status` read. What it inspects is the gitlinks `commit` records (`_gitlink_paths`), NOT the worktree's `.gitmodules`: the target is what decides which submodules get recursed into, so one the target adds is invisible on disk while one the target drops needs no recursion at all (verified: resetting to a commit predating a submodule exits 0 even when uninitialized, while an *unchanged* gitlink still aborts). A missing `.git` and an unresolvable `.git` both block, with different remedies (init vs `rebuild`), since an init can fail outright on a half-created gitdir.
- `_init_submodules(worktree)`: runs `git submodule update --init --recursive` via `git_echo_ok`. `_init_submodules_or_warn(path)` wraps it for callers that created a worktree successfully and so must not fail over the follow-up. Every command that creates a worktree owes this call, since `git worktree add` populates no submodules on any git version: `branch` and `split` warn (gated on `--no-submodule-init`), `rebuild` raises, because submodule health is the only reason it ran. `tests/test_submodules.py::TestWorktreeCreationInitsSubmodules` is the shared contract test; its command list is hand-written, so add each new worktree-creating command to its `parametrize` when you add one.
- `_force_remove_worktree(path, branch)`: multi-stage removal (worktree remove → shutil.rmtree + prune → verify).

**Agentic surface** (keep these working when editing — they exist for non-interactive/agent use):
- `git tree --json` = **agent mode** (global, any position): emits exactly one JSON envelope on stdout, routes all diagnostics (git echoes, warnings) to stderr, and disables color. Implies `--no-input` (a prompt would deadlock an agent).
- **Envelope** (`_envelope`/`_error_envelope`, flat — no nesting): success is `{command, ok:true}`; mutations stay bare (re-query the forest for state). The no-subcommand forest query is `command:"tree"` and keeps its `roots`/`cycles`/`orphans`/`branches` siblings (backward-compatible), with each branch gaining a `rebase_in_progress` bool. Error adds `ok:false` + `error:{kind, code, message}` (optional `branches`, `remedy` argv); a `ConflictError` adds `branch`/`worktree`/`conflicted_files` and `remedy:["git","tree","propagate", <branch>]` — re-running that command finishes the interrupted rebase and continues the cascade (a single runnable argv; no raw `git rebase --continue`).
- **`error.kind`** derives from the exit code via `_KIND_BY_CODE` (usage/conflict/precondition/not_a_tree_branch, else `error`), overridden by `TreeError.kind`: `input_required`, `confirmation_required` (re-run with `-y`), `lease_rejected` (push `--force-with-lease` rejection), `stale_fork` (a cascade refused before rewriting because a branch would replay from a stale fork; see Dependency storage), `unresolved_conflicts` (a resume — re-run `propagate` — with conflicts still unresolved / not yet `git add`ed). Every one of these is a member of the `ErrorKind` `StrEnum`, which is the closed set: raise with a member, never a bare string, so a tag that does not exist fails at the raise site instead of reaching a consumer. It is a `StrEnum`, so it serializes and interpolates as the bare tag. Forward-compat: consumers ignore unknown fields and default-arm unknown enums (no envelope version field; pin the tool for stability).
- **Forest extras**: `git tree --json` `branches[]` also lists broken branches — `orphaned_parent: <missing parent>` (configured parent gone) or `cyclic: true` (in a dependency cycle) — with their worktree/status, so an agent can repair them. Every branch with a parent also carries `stale_fork`: the suggested `--fork` boundary, or null. `cmd_push` returns `{skipped: [{branch, reason}]}` (reason `stale`/`ancestor_not_pushed`) on success — the one non-bare **mutation** payload, since the skip set isn't re-derivable. Queries do return payloads (`cmd_tree`'s forest, `cmd_skills`' listing); the bare-`{ok:true}` rule is about mutations.
- Every subcommand except `log` (which forwards its arguments to `git log`) accepts `-y`/`--yes`. It skips confirmation on propagate, rebase, push, remove, rebuild, detach, and `split --child`, and has no effect on other subcommands. `--json` does **not** auto-imply it (`_proceed` raises `confirmation_required` instead of silently confirming).
- **Resuming a conflict** (there is no `continue` subcommand): the resume verb is `git tree propagate <branch>`, naming the branch that was being operated on; the procedure for driving one is the `git-tree-propagate` skill. `cmd_propagate` detects an in-progress rebase in scope (the named branch itself, left by a `git tree rebase`, or a descendant) and finishes it (`_advance_branch`: `git rebase --continue` with the editor disabled, rerere on, empty commits skipped, fork recorded at the actual replay base), then rebases it onto the *live* parent from that recorded base and cascades. Both legs are needed: the parent can gain commits while the rebase sits interrupted, so finishing alone would leave the branch behind it, while naming the parent's newer tip as the boundary at `--continue` time would exclude the branch's own commits. The second leg can conflict in its own right and raises through the same machinery, so `git tree propagate <branch>` resumes it too. Resume is scoped to `<branch>`'s subtree, so it never sweeps siblings. A resume skips the confirm prompt (so the `remedy` argv runs without `-y`). Guards: a mid-rebase git-tree does not own is refused, with `_foreign_rebase_reason` naming which of the four reasons applies (no tree-parent, interactive, unreadable base, base neither the tree-parent nor an ancestor of it) rather than blaming a base that may be correct; `_require_clean_state` reports the same finding for a descendant as "not started by git-tree", `_advance_branch` for the named branch as "git-tree did not start it". Still-unresolved conflicts refuse with `kind=unresolved_conflicts`. `git tree rebase <target> [branch]` reparents the branch (named, or current) onto `target` and rebases it there, then propagates (it is *not* just `attach` + `propagate`: `attach` records the edge without rewriting, so it omits the rebase of the branch itself). Because the reparent is committed before the rebase runs, a `rebase` conflict (on the rebased branch *or* a descendant) is resumed like any propagate conflict: `git tree propagate <branch>`. `rebase` additionally refuses, before the reparent write, when any branch in the subtree it would cascade is mid-rebase (`_mid_rebase_branches`): rewriting the branch moves the base a paused descendant is replaying onto, so the cascade would reach it and disown it, with no way back to that state. That is the one place a git-tree-owned mid-rebase is *not* a resume point, so `_require_clean_state` cannot express it. Conflict resolutions auto-replay across the cascade via rerere; `--no-auto-rerere` (on propagate/rebase) disables it. `--no-descendants` (on both) narrows the scope to the named branch itself: `rebase` skips the post-rebase cascade, and `propagate` finishes only the named branch's own interrupted rebase (still recording the correct fork commit) without cascading to its descendants, which are left exactly as stale as before, resumable later with a plain `propagate`. No new state persists this across a conflict: the flag survives the resume boundary purely because `rebase` builds the printed `remedy` as `git tree propagate <branch> --no-descendants` when it was passed, so re-running the remedy verbatim preserves the original scope.
- `--version` prints `git-tree <version>` (`_version`, the package version).
- `--no-input` (`_no_input`/`_require_input`, threaded via `args`): errors instead of prompting.
- Exit codes via `TreeError(msg, code=…)`: 3 resumable conflict, 4 precondition/state, 5 not-a-tree-branch (1 generic, 2 argparse usage).
- `--dry-run` on propagate/rebase/push/remove.
- `git tree skills [--install] [--dir DIR]` (`cmd_skills`): lists the bundled skills and their per-harness destinations, or installs them (see Install). Dispatches normally (no `main()` special case). The listing is a query and returns `{skills, destinations: [{skill, path, state}]}` with `state` one of `installed`/`occupied by another skill`/`not installed`; `--install` is a mutation and stays bare, so re-query the listing for post-install state.
- `git tree manpage [--install]` (`_render_manpage`/`cmd_manpage`): roff man page generated from the argparse parser (single source of truth with `-h`/`--help`); `--install` writes it to the man path so `git tree --help` works. Handled inline in `main()` since it needs the parser.

## Testing

Real git operations against isolated repos (no mocking). The `repo` fixture (`tests/conftest.py`) creates a bare origin + clone in `tmp_path` and `chdir`s into it. `RepoHelper` provides `commit()`, `branch()`, `checkout()`, `set_parent()`, `worktree()`, `push()`.

To call a `cmd_*` handler directly, build its args with `cli_args(**overrides)` (`tests/conftest.py`), which returns a **complete** namespace (every flag at its parser default, derived by walking `_build_parser()`). Handlers read `args.<flag>` directly (no `getattr` defaults), so a missing field raises `AttributeError`: a partial hand-built `argparse.Namespace(...)` is a fixture bug, not something production code should tolerate. Always go through `cli_args`.

**Known bugs live as `xfail` tests, and that is the TODO list.** A defect we have decided to fix but have not fixed yet is committed as a regression test marked `@pytest.mark.xfail(strict=True, reason=...)`. `strict` is what makes this work: the moment the behavior is fixed, the test XPASSes and the suite fails, so the fix and the marker removal have to land together. Nothing drifts out of date, and no bug is tracked anywhere the code cannot see.

```sh
uv run pytest tests/ -q -rx    # the TODO list, one line per known bug
```

Write the `reason` as a work item someone with no context can pick up: what is wrong, where, and what fixed looks like, including the design decision if one was made. If the fix is shared with another `xfail`, say which. It is the only place that reasoning is written down, so a bare "X is broken" is not enough. The test body is the reproduction, and the assertions define done.

## Conventions

- Python 3.11+, stdlib only (no runtime deps)
- ruff for lint+format (line-length 100, select E/F/I/UP/B/SIM/TCH, TCH ignored in tests)
- ty for type checking
- Tests assert behavior, not implementation details
- Commits use conventional format with `(git_tree)` scope: `feat(git_tree): ...`, `fix(git_tree): ...`, `test(git_tree): ...`
