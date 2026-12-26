# git-tree

`git-tree` is a standalone, stdlib-only Python CLI (`git tree`) for managing trees of stacked branches, each in its own worktree, and cascading rebases downstream while replaying only each branch's own commits. See [docs/north-star.md](docs/north-star.md) for target design principles and [docs/architecture.md](docs/architecture.md) for concepts, storage, cascade mechanics, and submodule gates.

## The one check

Run from the repository root before every commit (mirrors `.github/workflows/ci.yml`):

```sh
uv run ruff format --check . && uv run ruff check . && uv run ty check git_tree/ && uv run pytest tests/ -q -n auto
```

Daily helpers: `uv sync` installs dev dependencies, `uv run ruff check . --fix` autofixes lint issues, and `uv run ruff format .` formats. Test files map 1:1 to commands (`tests/test_rebase.py`, `tests/test_push.py`, and so on), so iterate on single files serially (`uv run pytest tests/test_rebase.py -q`) and run the full suite with `-n auto` before committing.

## Architecture

`git_tree/` is organized as flat modules in seven strictly one-way layers (L0 foundations through L6 `cli.py`, entry point `git_tree.cli:main`). `RANK` in `tests/test_repo_structure.py` is the authoritative module list and layer order; see [docs/architecture.md](docs/architecture.md) for the design rationale behind dependency storage, fork boundaries, stale-fork detection, and submodule gates.

**Adding a subcommand** touches three sites:

1. Add `cmd_<name>(args)` in `git_tree/_cmd_<name>.py`, decorated with `@subcommand("<name>", "<help>", arguments=arguments)` (passing `description=` when `<cmd> -h` needs more than the one-line `<help>`) and, unless the command takes no flags (as in `git_tree/_cmd_log.py`), an `arguments(p)` function for its `add_argument` calls. Tag branch or path arguments with `_set_completer(p.add_argument(...), "git_heads" | "directories")`, and add `-y/--yes` only on commands that confirm.
2. Add `import git_tree._cmd_<name>` to `git_tree/__init__.py`. Importing the module runs the decorator that populates `_registry.COMMANDS` for `_build_parser()`; omitting it fails `test_every_command_module_is_registered`.
3. Add a `RANK` entry of `5` in `tests/test_repo_structure.py`; omitting it fails `test_every_module_has_a_declared_rank`.

The parser in `cli.py` is the single source of truth: those three edits wire dispatch (`args.func`), `-h`, the roff man page (`_render_manpage`), and bash/zsh completions (`_render_completions`). Commands with no JSON form (`log`, `manpage`, `completions`, listed in `_NON_JSON_COMMANDS`) omit the shared `--json`/`--no-input` parent parser and reject `--json` and leading `--no-input` with exit 2 before dispatch (`manpage` and `completions` set no `func`, and `main()` passes the parser to `cmd_manpage` and `cmd_install`). If a new command creates a worktree, add it to the hand-written `parametrize` list in `tests/test_submodules.py::TestWorktreeCreationInitsSubmodules` so submodule initialization is checked.

**Load-bearing placements** (each looks misplaced out of context, but moving it creates an import cycle):

- `Color`, `_set_color_disabled`, `_use_color`, and `_color` live in `_git` because `git_echo` dims its own output and `_run` sets `TERM=dumb` for git subprocesses when color is disabled under `--json`.
- `_tree_json` lives in `_display`, not `_graph`, because it shares `BranchSnapshot`, `_pending_commit_count`, and `_ahead_behind` with `format_tree` and `_hydrate`.
- `_read_rebase_state` and `_worktree_entries` live together in `_worktree` (L2, above L1 `_git` and below L3 `_graph`) because `RemovalTarget` identity checks read both worktree porcelain entries and `rebase-*/head-name` state files, while `discover()` in `_graph` needs both `_worktree_entries` and `_active_rebase_branch`.
- Helpers shared by multiple commands live below L5 (such as `inspect_worktree_hazards` in `_guards`, or bundled skill discovery and ownership checks in `_skills`) so command modules never import each other.

## Principles and invariants

- **Light wrapper with explicit git transparency**: side-effecting commands echo each git invocation (via `shlex.join`, with `-C <cwd>` when given a worktree) and reprint git's output to stderr via `git_echo`, `git tree log` streams git directly to stdout, and data-query calls plus internal git-config bookkeeping are captured silently while commands narrate structural changes to stderr. When in doubt, show the git command and its output rather than a hand-rolled summary (`tests/test_streams.py` checks `git_echo` formatting and stream placement).
- **Minimal, git-native state**: only `branch.<name>.tree-parent-branch`, `branch.<name>.tree-fork-commit`, and root `branch.<root>.remote` live in git config; nothing is duplicated in sidecar files or commit labels (`tests/test_graph.py` for parent-edge discovery, `tests/test_fork.py` for fork-commit lifecycle, and `tests/test_attach.py::TestDetachRemoteAnchor` plus `tests/test_push.py` for root remote; absence of sidecar files is not enforced by a test).
- **Standalone package**: zero runtime dependencies (Python 3.11+ stdlib only), self-contained install, man page, and skill installation with no external scripts or host-repo assumptions, and location-neutral paths in docs (declared in `pyproject.toml`; not enforced by a test).
- **Acyclic module ranks and wired dispatch**: every layered module is ranked, imports flow strictly downward, command modules stay flat, and every subcommand is registered and dispatched to its own handler (`tests/test_repo_structure.py`).
- **Parser-derived CLI surfaces**: `_build_parser()` drives `-h`, roff man page generation (`tests/test_agentic.py::TestManpage`), zsh/bash completions verified against real shells (`tests/test_agentic.py::TestCompletionGeneration`), and flag scoping plus non-empty help and `ErrorKind` coverage in `-h` (`tests/test_agentic.py::TestHelpCompleteness`, `tests/test_agentic.py::TestFlagScoping`).
- **Fork boundary and stale-fork safety**: `--onto <fork>` replays only each branch's own commits (`tests/test_fork.py`), re-attaching to the same parent preserves a valid fork across parent rewrites (`tests/test_attach.py::TestAttachForkCommit`), and two-stage subject plus `git cherry` detection refuses stale forks before rewriting (`tests/test_fork.py::TestStaleFork`).
- **Submodule pre-flight ordering**: `_require_healthy_submodules` runs before `_require_clean_state` (since `git status` crashes on corrupted submodules), `split-child` checks target commit gitlinks when `submodule.recurse` is set before `git status` or `reset --hard`, and every worktree-creating command initializes submodules (`tests/test_submodules.py`).
- **Stream separation, JSON envelope, and exit-code discipline**: stdout carries data only (human tree view, human skills listing, `log`, `manpage` roff, `completions`, `-h`/`--help`, `--version`, or one flat JSON envelope under `--json`, including argparse usage errors; `-h`/`--help` and `--version` always stay plain text even with `--json`), while stderr carries all diagnostics (`git_echo`, previews, prompts, warnings, errors) in both modes, with color governed by the target stream's TTY and `NO_COLOR` and always off under `--json`. `--json` implies `--no-input` without auto-confirming `-y`, classifies exits as `0` ok, `1` unexpected git/OS failure, `2` usage, `3` conflict, `4` precondition (including `lease_rejected`), and `5` not a tree branch (including off-tree `log`), and reports conflict details on exit 3 (`tests/test_streams.py`, `tests/test_json.py`, `tests/test_agentic.py`, `tests/test_propagate.py`, `tests/test_continue.py`, `tests/test_rebase.py`). `ErrorKind` (`git_tree/_errors.py`) is the closed `StrEnum` for `error.kind`; always raise `TreeError` with an `ErrorKind` member, never a bare string (enforced by `ty`).
- **One JSON schema per command**: state changes values, never key presence, and `--dry-run` returns the same shape as the real run; `tree` emits a fixed key set per branch (with top-level `current`, no redundant `orphans`, kept `cycles`, and effective `fork_commit`), `skills` emits snake_case destination states (`installed`, `not_installed`, `occupied`), cascading mutations (`propagate`, `continue`, `rebase`, `push`, `remove`) return parents-first `branches` (`push` adds `skipped`), and other mutations stay bare (`tests/test_json.py`, `tests/test_agentic.py`, `tests/test_skills.py`).
- **Remedies**: Offer `error.remedy` argv only for an owned rebase (exit 3 conflict or exit 4 from `propagate` blocked by one paused rebase, resume with `continue` after staging), a single stale fork (`rebase --fork` or `attach --fork`), or a missing root remote on push with exactly one remote (`git config`). Preserve scope and rerere settings, include `-y` on a rebase retry only if the caller passed it, and omit remedies on all previews. Execute each remedy against a real refusal and verify the resulting history or remote state (`tests/test_remedies.py`).
- **Bundled skill stays valid and safe**: `git_tree/skills/git-tree/` bundles one `git-tree` skill (a `SKILL.md` router with topic files) as the source of truth for user-facing multi-step workflow procedures; `install skills` symlinks it into user-scope skill directories and retires git-tree's own old skill links while keeping foreign entries. `tests/test_skills.py` and `tests/test_install.py` verify agentskills.io frontmatter, symlink ownership, refusal to overwrite foreign entries, retirement of old git-tree links, router/topic link integrity, absence of em/en dashes and outside or retired skill names, and parser validity for every `git tree ...` invocation across all `git_tree/skills/git-tree/*.md` files. Because `tests/test_skills.py` cannot catch semantic drift, changing resume, rebase, repair, or push behavior requires updating the matching topic file.
- **One home per kind of fact**: target principles live in [docs/north-star.md](docs/north-star.md), design rationale in [docs/architecture.md](docs/architecture.md), command semantics and the JSON contract in `-h`, install and workflow examples in `README.md`, and contributor rules here. Update affected docs and skills in the same commit as behavior changes (not enforced by a test).

## Structure

`tests/test_repo_structure.py` parses every `git_tree/*.py` file with `ast` (including imports inside function bodies and under `if TYPE_CHECKING:`) and tokenizes `git_tree/` and `tests/` to enforce:

- Every layered module on disk has a rank in `RANK`, and `RANK` contains no vanished modules.
- Every intra-package import targets a strictly lower rank (no same-rank edges or back-edges).
- Nothing imports `cli` except `__main__.py`, which sits with `__init__.py` in `NOT_LAYERED`.
- No `_cmd_*` module imports another `_cmd_*` module.
- `__init__.py` imports exactly the `_cmd_*` subcommand modules (excluding `_cmd_tree`, the parser's no-subcommand default), every subcommand module registers in `_registry.COMMANDS`, and every subparser dispatches to its own `cmd_<name>` handler (`completions` and `manpage` set no `func`).
- Every `match` statement in `git_tree/` ends with an unguarded `case _:` whose body calls `assert_never` on the match subject.
- No `#` comments appear in `git_tree/` (use clear names, one-sentence docstrings, or [docs/architecture.md](docs/architecture.md) for rationale).
- No `# noqa`, `# type: ignore`, or `# ty: ignore` suppression comment appears in `git_tree/` or `tests/`.

The rank, exhaustive-match, comment, and suppression checkers are each self-tested in `tests/test_repo_structure.py` against planted in-memory violations. `ty` type-checks `git_tree/`, enforcing `ErrorKind` closure on `TreeError.kind` so invalid tags fail at check time rather than reaching consumers.

## Tests

- **Real git, no mocking**: tests run real git commands against isolated repos via the `repo` fixture (`tests/conftest.py`), which creates a bare origin plus clone in `tmp_path` and chdirs into it. `RepoHelper` provides `commit()`, `branch()`, `checkout()`, `set_parent()`, `worktree()`, and `push()`. At session startup (`pytest_configure` in `tests/conftest.py`), the suite scrubs inherited git environment variables from `git rev-parse --local-env-vars` so git-spawned shells cannot redirect tests onto the real repository.
- **Mandatory `cli_args()` helper**: when calling a `cmd_*` handler directly, always build its namespace with `cli_args(**overrides)` (`tests/conftest.py`), which derives complete parser defaults from `_build_parser()`. Handlers read `args.<flag>` directly with no `getattr` defaults, so a missing attribute raises `AttributeError` and marks a fixture bug rather than something production code should tolerate.
- **Strict-`xfail` as the known-bug TODO list**: commit defects we intend to fix as regression tests marked `@pytest.mark.xfail(strict=True, reason=...)` (`uv run pytest tests/ -q -rx` prints the current list). `strict=True` makes a passing test fail as XPASS so the fix and marker removal land together. Write `reason` as a self-contained work item (what is wrong, where, what fixed looks like, any design decision, and shared xfails); the test body is the reproduction and its assertions define done.

## Conventions

- Python 3.11+, stdlib only (no runtime dependencies).
- `ruff` for linting and formatting (`line-length = 100`, `select = E/F/I/UP/B/SIM/TCH`, `TCH` ignored in `tests/**`); `ty` for type checking.
- Write sentence-case diagnostics with single-quoted branch names and no leading newline or error prefix. Use `shlex.join` or `shlex.quote` for commands users can copy. Only `_render_error` adds `error: ` to git-tree messages on stderr.
- Tests assert behavior (outputs, state, exceptions, side effects), not implementation details.
- Never write em dashes or en dashes into code, docs, or commit messages; write markdown paragraphs and list items as single unbroken lines.
- Commits use conventional format with the `(git_tree)` scope: `feat(git_tree): ...`, `fix(git_tree): ...`, `refactor(git_tree): ...`, `docs(git_tree): ...`, `test(git_tree): ...`.
