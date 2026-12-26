"""Git subprocess wrappers, config accessors, and worktree/rebase state readers."""

from __future__ import annotations

import configparser
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from git_tree._errors import TreeError

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO


class Color(StrEnum):
    RED = "31"
    GREEN = "32"
    DIM = "2"


_COLOR_DISABLED = False


def _set_color_disabled(disabled: bool) -> None:
    global _COLOR_DISABLED
    _COLOR_DISABLED = disabled


def _use_color(stream: TextIO | None = None) -> bool:
    if _COLOR_DISABLED or os.environ.get("NO_COLOR"):
        return False
    return (sys.stdout if stream is None else stream).isatty()


def _color(text: str, code: Color, *, stream: TextIO | None = None) -> str:
    if not _use_color(stream):
        return text
    return f"\033[{code}m{text}\033[0m"


def _run(
    *args: str,
    check: bool = True,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    extra = {**(env or {}), "TERM": "dumb"} if _COLOR_DISABLED else env
    raw = subprocess.run(
        args,
        capture_output=True,
        cwd=cwd,
        env={**os.environ, **extra} if extra else None,
    )
    result = subprocess.CompletedProcess(
        raw.args, raw.returncode, os.fsdecode(raw.stdout), os.fsdecode(raw.stderr)
    )
    if check:
        result.check_returncode()
    return result


def git(*args: str, cwd: Path | str | None = None, check: bool = True) -> str:
    result = _run("git", *args, cwd=cwd, check=check)
    return result.stdout.removesuffix("\n")


def git_lines(*args: str, cwd: Path | str | None = None) -> list[str]:
    out = git(*args, cwd=cwd)
    return out.split("\n") if out else []


def git_path(*args: str, cwd: Path | None = None) -> Path:
    """Resolve a path from git rev-parse relative to the queried worktree."""
    path = Path(git("rev-parse", *args, cwd=cwd))
    return cwd / path if cwd else path


def _nul_records(out: str) -> list[str]:
    return out.removesuffix("\0").split("\0") if out else []


def git_nul(*args: str, cwd: Path | str | None = None, check: bool = True) -> list[str]:
    """Read NUL-delimited records from a git command with -z."""
    return _nul_records(_run("git", *args, cwd=cwd, check=check).stdout)


def git_ok(*args: str, cwd: Path | str | None = None) -> bool:
    result = _run("git", *args, check=False, cwd=cwd)
    return result.returncode == 0


def local_branch_exists(name: str) -> bool:
    """Return True if local branch `name` exists, raising on unexpected git failures."""
    proc = _run("git", "show-ref", "--verify", "--quiet", f"refs/heads/{name}", check=False)
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    proc.check_returncode()
    return False


def _merge_base(a: str, b: str) -> str:
    """Return the merge-base of `a` and `b`, or empty string if disjoint; raise on git failure."""
    proc = _run("git", "merge-base", a, b, check=False)
    if proc.returncode == 0:
        return proc.stdout.strip()
    if proc.returncode == 1:
        return ""
    proc.check_returncode()
    return ""


def _resolve_commit(rev: str) -> str:
    """Return the commit SHA for `rev`, or empty string if invalid; raise on git failure."""
    if local_branch_exists(rev):
        rev = _branch_ref(rev)
    proc = _run("git", "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False)
    if proc.returncode == 0:
        return proc.stdout.strip()
    if proc.returncode == 1:
        return ""
    git("rev-parse", "--git-dir")
    return ""


def git_echo(
    *args: str, cwd: Path | str | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a side-effecting git command, echoing the invocation and its output to stderr."""
    cmd = ["git", *(["-C", str(cwd)] if cwd is not None else []), *args]
    print(_color(f"+ {shlex.join(cmd)}", Color.DIM, stream=sys.stderr), file=sys.stderr)
    result = _run("git", *args, check=False, cwd=cwd, env=env)
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n", file=sys.stderr)
    if result.stderr:
        print(result.stderr, end="" if result.stderr.endswith("\n") else "\n", file=sys.stderr)
    return result


def git_echo_ok(
    *args: str, cwd: Path | str | None = None, env: dict[str, str] | None = None
) -> bool:
    """`git_echo` for callers that only need success/failure (mirrors `git_ok`)."""
    return git_echo(*args, cwd=cwd, env=env).returncode == 0


def _git_dir(cwd: Path) -> Path:
    """Absolute path to the git dir of the working tree containing `cwd`."""
    return git_path("--git-dir", cwd=cwd)


def _is_conflict(xy: str) -> bool:
    """True if a porcelain status XY pair marks an unmerged (conflicted) path."""
    return "U" in xy or xy in ("DD", "AA")


@dataclass(frozen=True)
class WorktreeStatus:
    """Tallied `git status --porcelain` XY codes for a worktree."""

    staged: int
    modified: int
    untracked: int
    conflicted: int
    dirty: bool  # any porcelain output at all


def _worktree_status(
    wt: Path,
    *,
    ignore_submodules: str | None = None,
    untracked_files: str | None = None,
    fail_on_warning: bool = False,
    optional_locks: bool = True,
) -> WorktreeStatus:
    """Run `git status --porcelain` once and tally its XY codes.

    `ignore_submodules` (e.g. "none") is passed to git as `--ignore-submodules=<val>`,
    overriding the repo's `diff.ignoreSubmodules` / `submodule.<name>.ignore` config for this
    one check so a caller that must not miss dirty submodules can force them to be reported.
    `untracked_files` does the same for `status.showUntrackedFiles`. Both default to off: display
    and `--json` should report what the user's own config says, while a caller deciding whether
    deleting a worktree would destroy work must not inherit a setting that hides files.
    """
    extra = [f"--ignore-submodules={ignore_submodules}"] if ignore_submodules is not None else []
    if untracked_files is not None:
        extra.append(f"--untracked-files={untracked_files}")
    env = None if optional_locks else {"GIT_OPTIONAL_LOCKS": "0"}
    proc = _run("git", "status", "--porcelain", "-z", *extra, cwd=wt, env=env)
    if fail_on_warning and proc.stderr:
        raise TreeError(proc.stderr.strip(), code=4)
    entries = _nul_records(proc.stdout)
    staged = modified = untracked = conflicted = 0
    records = iter(entries)
    for entry in records:
        xy = entry[:2]
        x, y = xy
        if x in "RC" or y in "RC":
            next(records)
        if _is_conflict(xy):
            conflicted += 1
        elif x in "MADRCT":  # include T (type-change), e.g. file <-> symlink
            staged += 1
        if y == "?":
            untracked += 1
        elif y not in (" ", "!", "U"):
            modified += 1
    return WorktreeStatus(staged, modified, untracked, conflicted, dirty=bool(entries))


def _config_bool(key: str, *, cwd: Path | str | None = None) -> bool:
    """Value of a boolean git config key; False when unset. `--type=bool` normalizes git's
    several spellings of true (`yes`, `on`, `1`, a bare key) to the literal "true"."""
    return git("config", "--type=bool", "--get", key, cwd=cwd, check=False) == "true"


def _gitlink_paths(commit: str, *, cwd: Path | str | None = None) -> list[str]:
    """Submodule paths recorded as gitlinks in `commit`'s tree.

    Read from the commit rather than from the worktree's `.gitmodules`, because what a
    `reset --hard` to it recurses into is what the *target* records: a submodule the target
    adds is absent from the current worktree entirely, and one the target drops needs no
    recursion at all (git removes the directory and exits 0). An unchanged gitlink still
    counts, so this is the whole set, not just the ones the reset would change.
    """
    paths = []
    for entry in git_nul("ls-tree", "-r", "-z", "--full-tree", commit, cwd=cwd):
        # `<mode> SP <type> SP <object> TAB <path>`; -z leaves the path unquoted, and splitting
        # on the tab keeps paths containing spaces intact.
        meta, _, path = entry.partition("\t")
        if path and meta.split()[1] == "commit":
            paths.append(path)
    return paths


def _branch_ref(name: str) -> str:
    return f"refs/heads/{name}"


@dataclass(frozen=True)
class _TreeConfig:
    name: str
    parent: str
    fork_commit: str


def _tree_config_for(
    branch: str,
    config: dict[str, dict[str, str]] | None = None,
    exists: Callable[[str], bool] = local_branch_exists,
) -> _TreeConfig:
    """Resolve legacy heads/<name> keys and parent values only when no literal branch owns them."""
    if config is None:
        config = _all_branch_config()
    name = branch
    alias = f"heads/{branch}"
    if (
        not config.get(branch, {}).get("tree-parent-branch")
        and config.get(alias, {}).get("tree-parent-branch")
        and not exists(alias)
    ):
        name = alias
    values = config.get(name, {})
    parent = values.get("tree-parent-branch", "")
    short = parent.removeprefix("heads/")
    if short != parent and not exists(parent) and exists(short):
        parent = short
    return _TreeConfig(name, parent, values.get("tree-fork-commit", ""))


def _tree_config() -> dict[str, _TreeConfig]:
    branches = all_branch_names()
    names = set(branches)
    config = _all_branch_config()
    return {b: _tree_config_for(b, config, names.__contains__) for b in branches}


def _get_fork_commit(branch: str, parent: str, stored: str | None = None) -> str:
    """Return the stored fork commit when it is an ancestor of branch, else merge-base."""
    branch_ref = _branch_ref(branch)
    parent_ref = _branch_ref(parent)
    if stored is None:
        stored = _tree_config_for(branch).fork_commit
    if (
        stored
        and git_ok("rev-parse", "--verify", stored)
        and git_ok("merge-base", "--is-ancestor", stored, branch_ref)
    ):
        return stored
    # A branch whose configured parent shares no history has no merge-base; return ""
    # rather than crashing so read-only paths like `--json` degrade gracefully.
    return _merge_base(parent_ref, branch_ref)


def _set_fork_commit(branch: str, commit: str) -> None:
    git("config", f"branch.{_tree_config_for(branch).name}.tree-fork-commit", commit)


def _get_tree_parent(branch: str) -> str:
    """Tree parent branch, or "" if unset."""
    return _tree_config_for(branch).parent


def _set_tree_parent(branch: str, parent: str) -> None:
    git("config", f"branch.{_tree_config_for(branch).name}.tree-parent-branch", parent)


def _unset_tree_config(branch: str) -> None:
    """Remove all tree config for a branch: parent edge and fork commit."""
    branch = _tree_config_for(branch).name
    for key in ("tree-parent-branch", "tree-fork-commit"):
        git("config", "--unset", f"branch.{branch}.{key}", check=False)


def _would_cycle(branch: str, new_parent: str) -> bool:
    """True if making `new_parent` the tree-parent of `branch` would close a cycle.

    Setting that edge points `branch` up at `new_parent`, so it loops iff `branch` is
    already at or above `new_parent`: walk `new_parent`'s parent chain and stop if it
    reaches `branch` (`new_parent == branch` is the self-parent case). Reads config
    directly so it works before the edge exists and even from an already-cyclic state;
    `seen` bounds the walk against a pre-existing cycle.
    """
    config = _tree_config()
    node = new_parent
    seen: set[str] = set()
    while node in config and node not in seen:
        if node == branch:
            return True
        seen.add(node)
        node = config[node].parent
    return False


def _register_child(
    child: str, parent: str, *, fork: str | None = None, warn_if_not_descendant: bool = True
) -> None:
    """Register `child` under `parent`: write the tree-parent edge and the fork point
    (the merge-base, where propagate/rebase replay from), warning if `child` doesn't
    descend from `parent` and raising if they share no history. Pass `fork` to reuse an
    already-computed merge-base or to record a user-chosen boundary, and
    `warn_if_not_descendant=False` when that boundary makes the warning moot. Callers
    handle the self/cycle checks."""
    child_ref = _branch_ref(child)
    parent_ref = _branch_ref(parent)
    base = fork or _merge_base(parent_ref, child_ref)
    if not base:
        raise TreeError(f"No common history between '{parent}' and '{child}'.", code=4)
    is_ancestor = git_ok("merge-base", "--is-ancestor", parent_ref, child_ref)
    if warn_if_not_descendant and not is_ancestor and base != git("rev-parse", parent_ref):
        print(f"Warning: '{child}' does not appear to descend from '{parent}'.", file=sys.stderr)
    _set_tree_parent(child, parent)
    _set_fork_commit(child, base)


def current_branch() -> str:
    proc = _run("git", "branch", "--show-current", check=False)
    if proc.returncode != 0:
        stderr = proc.stderr.removesuffix("\n")
        raise TreeError(f"Could not determine the current branch.\n{stderr}")
    name = proc.stdout.removesuffix("\n")
    if not name:
        raise TreeError("Not on a branch (detached HEAD).", code=4)
    return name


def all_branch_names() -> list[str]:
    """All local branch names (refs/heads), in git's default ordering."""
    return git_lines("for-each-ref", "--format=%(refname:strip=2)", "refs/heads/")


def _branch_remote(branch: str) -> str:
    """The branch's configured remote (branch.<name>.remote), or "" if unset."""
    remote = git("config", f"branch.{branch}.remote", check=False)
    if remote:
        return remote
    alias = f"heads/{branch}"
    legacy = git("config", f"branch.{alias}.remote", check=False)
    if not legacy or local_branch_exists(alias):
        return ""
    if any(bc.get("tree-parent-branch") == alias for bc in _all_branch_config().values()):
        return legacy
    return ""


def _set_branch_remote(branch: str, remote: str) -> None:
    git("config", f"branch.{branch}.remote", remote)


def _carry_remote_to_root(old_root: str, new_root: str) -> None:
    """Carry a tree's remote anchor (branch.<root>.remote) onto a new root.

    A tree has one remote, on its root; an operation that inserts a new root above the
    old one (root split, or rebase onto a branch outside the tree) must carry the anchor
    or push can no longer resolve it. No-op when the roots match, the old root had no
    remote, or the new root already has its own (it brought its own tree's remote). The
    old root keeps its key: it may still root sibling branches, and push reads only the
    root's.
    """
    if old_root == new_root:
        return
    old_remote = _branch_remote(old_root)
    if not old_remote or _branch_remote(new_root):
        return
    _set_branch_remote(new_root, old_remote)
    print(f"Carried tree remote '{old_remote}' to new root '{new_root}'.", file=sys.stderr)


def _all_branch_config() -> dict[str, dict[str, str]]:
    """Every `branch.<name>.<var>` from one `git config --list` read, as {branch: {var: value}}.

    Replaces discover()'s per-branch `git config` lookups (one per local branch, plus one per
    tree-branch) with a single subprocess. Keys are `branch.<subsection>.<var>`; the subsection
    is a branch name that may itself contain dots (e.g. `granite-4.2`), so split on the LAST dot
    for the variable and keep everything before it as the name. `-z` NUL-delimits records and
    newline-separates each key from its value, so a value containing `=` stays unambiguous.
    """
    result: dict[str, dict[str, str]] = {}
    for record in git_nul("config", "--list", "-z", check=False):
        if not record.startswith("branch."):
            continue
        key, _, value = record.partition("\n")
        # Branch names may contain dots (e.g. `granite-4.2`), so split on the LAST dot:
        # the variable is the final segment, the branch name is everything before it.
        # Unambiguous only because our tree variable names contain no dot.
        name, sep, var = key[len("branch.") :].rpartition(".")
        if not sep:  # a top-level `branch.<var>` setting with no branch subsection
            continue
        result.setdefault(name, {})[var] = value
    return result


def _has_active_rebase(cwd: Path) -> bool:
    git_dir_path = _git_dir(cwd)
    return (git_dir_path / "rebase-merge").is_dir() or (git_dir_path / "rebase-apply").is_dir()


def _rebase_state_file(cwd: Path, name: str) -> str | None:
    """Read a rebase state file without its final newline, returning None if missing or empty."""
    return _read_rebase_state(_git_dir(cwd), name)


def _read_rebase_state(git_dir_path: Path, name: str) -> str | None:
    for backend in ("rebase-merge", "rebase-apply"):
        state_file = git_dir_path / backend / name
        if state_file.exists():
            return os.fsdecode(state_file.read_bytes()).removesuffix("\n") or None
    return None


def _active_rebase_onto(cwd: Path) -> str | None:
    """The commit the in-progress rebase in `cwd` is replaying onto (git's `onto` state file); None
    if no active rebase. Used to tell git-tree's own cascade rebase (onto == a branch's tree-parent)
    from an unrelated hand-started one, and to record the fork at the base actually replayed."""
    return _rebase_state_file(cwd, "onto")


def _active_rebase_branch(cwd: Path) -> str | None:
    """The branch being rebased by the in-progress rebase in `cwd` (git's `head-name` state file);
    None if absent or not a `refs/heads/` ref."""
    ref = _rebase_state_file(cwd, "head-name")
    if ref and ref.startswith("refs/heads/"):
        return ref.removeprefix("refs/heads/")
    return None


def _has_active_rebase_safe(cwd: Path) -> bool:
    """`_has_active_rebase`, but "cannot tell" answers no.

    It resolves the gitdir via `git rev-parse`, which exits non-zero when the worktree's `.git`
    pointer is broken or the directory is gone. Those are exactly the worktrees `rebuild` exists
    to repair, so a gate built on this must not turn them into a hard error.
    """
    try:
        return _has_active_rebase(cwd)
    except (subprocess.CalledProcessError, OSError, UnicodeError):
        return False


class SequencerOp(StrEnum):
    """A merge, cherry-pick, or revert left in progress."""

    MERGE = "merge"
    CHERRY_PICK = "cherry-pick"
    REVERT = "revert"
    CHERRY_PICK_OR_REVERT = "cherry-pick or revert"  # `sequencer/` does not say which


# Keys are git's own state file names, so they stay plain strings: data, not tags.
_SEQUENCER_STATES = {
    "MERGE_HEAD": SequencerOp.MERGE,
    "CHERRY_PICK_HEAD": SequencerOp.CHERRY_PICK,
    "REVERT_HEAD": SequencerOp.REVERT,
    "sequencer": SequencerOp.CHERRY_PICK_OR_REVERT,
}


def _pending_sequencer_op(cwd: Path) -> SequencerOp | None:
    """The merge, cherry-pick, or revert left in progress in `cwd`, by name, else None.

    Nothing else notices these. Once the user stages their resolutions `git status` reports
    ordinary staged changes rather than `UU`, and `_rebase_branch`'s unconditional `git stash
    push` then clears the state outright, leaving an operation that cannot be continued.
    `sequencer/` catches a multi-commit cherry-pick, which has no `CHERRY_PICK_HEAD` between
    picks. Paths come from `--git-path` because they live in the per-worktree gitdir.
    """
    for name, label in _SEQUENCER_STATES.items():
        rel = git("rev-parse", "--git-path", name, cwd=cwd, check=False)
        if rel and (cwd / rel).exists():
            return label
    return None


def _is_interactive_rebase(cwd: Path) -> bool:
    """Whether the in-progress rebase is one the user started with `git rebase -i`.

    Not to be confused with git's `rebase-merge/interactive` marker file, which is useless here:
    the merge backend writes it for every rebase, git-tree's own included, so keying on it would
    refuse every cascade. Two things do tell them apart. `amend` exists only while stopped at an
    `edit` or `reword`. And git-tree's todo is machine-generated, so every verb in it is `pick`;
    any other verb was typed by a person.

    Known blind spot: a `git rebase -i` whose todo the user left as all `pick`s (reordered or
    trimmed only) is indistinguishable from git-tree's own. Driving that one forward carries out
    the user's own instructions, so it fails in the harmless direction.
    """
    if _rebase_state_file(cwd, "amend") is not None:
        return True
    for name in ("done", "git-rebase-todo"):
        for line in (_rebase_state_file(cwd, name) or "").split("\n"):
            verb = line.strip().split(" ")[0]
            if verb and not verb.startswith("#") and verb not in ("pick", "p"):
                return True
    return False


class ForeignRebase(StrEnum):
    """Why a rebase in progress is not git-tree's own to drive forward."""

    NO_TREE_PARENT = "no-tree-parent"
    INTERACTIVE = "interactive"
    UNREADABLE_BASE = "unreadable-base"
    UNRELATED_BASE = "unrelated-base"


def _foreign_rebase_reason(cwd: Path, parent: str | None) -> ForeignRebase | None:
    """Why the rebase in progress at `cwd` is not git-tree's to drive, or None when it is.

    A cascade rebase aims at the branch's tree-parent, or at an earlier commit if the parent has
    moved since. Anything else belongs to the user.
    """
    if parent is None:
        return ForeignRebase.NO_TREE_PARENT
    if _is_interactive_rebase(cwd):
        return ForeignRebase.INTERACTIVE
    actual_onto = _active_rebase_onto(cwd)
    if not actual_onto:
        # `git am` records no base, so ownership is unknowable and git-tree keeps its hands off.
        return ForeignRebase.UNREADABLE_BASE
    if not git_ok("merge-base", "--is-ancestor", actual_onto, _branch_ref(parent)):
        return ForeignRebase.UNRELATED_BASE
    return None


def _foreign_rebase_phrase(reason: ForeignRebase, parent: str | None) -> str:
    """Turn a reason into wording for the error message."""
    match reason:
        case ForeignRebase.NO_TREE_PARENT:
            return "the branch has no tree-parent to rebase onto"
        case ForeignRebase.INTERACTIVE:
            return "it is an interactive rebase, not a cascade"
        case ForeignRebase.UNREADABLE_BASE:
            return "its base cannot be read (a `git am` records none)"
        case ForeignRebase.UNRELATED_BASE:
            return f"its base is neither '{parent}' nor an ancestor of it"


def _foreign_rebase_abort_hint(cwd: Path) -> str:
    """Return finish-or-abort guidance matching the active rebase or `git am` in `cwd`."""
    git_dir = _git_dir(cwd)
    if (git_dir / "rebase-merge").is_dir() or (git_dir / "rebase-apply" / "rebasing").exists():
        return "finish or `git rebase --abort` it"
    if (git_dir / "rebase-apply" / "applying").exists():
        return "finish or `git am --abort` it"
    return "finish or abort it with the git command that started it"


def _has_unmerged(cwd: Path) -> bool:
    """True if the worktree has unmerged (conflicted) index entries."""
    return bool(git_nul("ls-files", "--unmerged", "-z", cwd=cwd, check=False))


def _stash_push_if_created(cwd: Path) -> str | None:
    """Stash tracked changes; return the new stash commit, or None if nothing was stashed.

    Detect via `refs/stash` advancing rather than parsing git's stdout, which is
    locale-dependent ("Saved working directory ..." is only English). The SHA is what callers
    quote back to the user: `refs/stash` is shared by every worktree in the repo, so by the time
    anyone reads the advice, `stash@{0}` may be a different worktree's entry.
    """
    before = git("rev-parse", "--verify", "--quiet", "refs/stash", cwd=cwd, check=False)
    git_echo("stash", "push", cwd=cwd)
    after = git("rev-parse", "--verify", "--quiet", "refs/stash", cwd=cwd, check=False)
    return after if after and after != before else None


def _submodule_paths(worktree: Path) -> list[str]:
    """Parse .gitmodules in a worktree, returning submodule paths that exist on disk."""
    gitmodules = worktree / ".gitmodules"
    cfg = configparser.ConfigParser(interpolation=None)
    try:
        if gitmodules.is_symlink() or (gitmodules.exists() and not gitmodules.is_file()):
            raise TreeError(f"Expected a regular file at {gitmodules}", code=4)
        cfg.read_string(os.fsdecode(gitmodules.read_bytes()), source=str(gitmodules))
    except FileNotFoundError:
        return []
    except (configparser.Error, OSError) as err:
        # git accepts things configparser rejects, a repeated `[submodule "x"]` section among
        # them, and this escaping uncaught would mean a traceback and no JSON envelope. Callers
        # that use this to decide whether deleting is safe must treat it as "cannot prove clean".
        raise TreeError(f"Could not parse {gitmodules}: {err}", code=4) from err
    paths = []
    for sec in cfg.sections():
        if cfg.has_option(sec, "path"):
            p = cfg.get(sec, "path")
            if (worktree / p).exists():
                paths.append(p)
    return paths


def _check_submodule_health(worktree: Path, submodule_path: str) -> bool:
    """True if a submodule's .git resolves to a valid git dir (has HEAD).

    Parses the .git file directly rather than shelling out, since the submodule
    may be in a corrupted state where git commands fail.
    """
    dot_git = worktree / submodule_path / ".git"
    if not dot_git.exists():
        return True  # Uninitialized — benign, not corrupted
    if dot_git.is_dir():
        return (dot_git / "HEAD").exists()
    if not dot_git.is_file():
        return False
    # It's a file containing a gitdir: pointer
    try:
        content = os.fsdecode(dot_git.read_bytes().rstrip(b"\r\n"))
    except OSError:
        return False
    if not content.startswith("gitdir: "):
        return False
    target = Path(content.removeprefix("gitdir: "))
    if not target.is_absolute():
        target = (dot_git.parent / target).resolve()
    return target.is_dir() and (target / "HEAD").exists()


def _init_submodules(worktree: Path) -> bool:
    """Run `git submodule update --init --recursive` if .gitmodules exists. Returns True on
    success (or when there are no submodules), False if the init failed."""
    if not (worktree / ".gitmodules").exists():
        return True
    return git_echo_ok("submodule", "update", "--init", "--recursive", cwd=worktree)


def _init_submodules_or_warn(path: str) -> None:
    """Init submodules after creating a worktree; warn (don't fail) if it didn't complete — the
    branch/worktree itself was created, so this is a follow-up the user can finish by hand."""
    if not _init_submodules(Path(path)):
        cmd = shlex.join(["git", "-C", path, "submodule", "update", "--init", "--recursive"])
        print(
            f"Warning: submodule init did not complete (see output above); run `{cmd}`.",
            file=sys.stderr,
        )


def _worktree_entries() -> list[list[str]]:
    """Return porcelain records in Git's order, with the main worktree first."""
    porcelain = git("worktree", "list", "--porcelain", "-z")
    return [entry.split("\0") for entry in porcelain.rstrip("\0").split("\0\0")]


def _file_identity(path: Path) -> tuple[int, int, int]:
    stat = path.lstat()
    return stat.st_dev, stat.st_ino, stat.st_ctime_ns


@dataclass(frozen=True)
class RemovalTarget:
    path: Path
    branch: str
    gitdir: Path
    backlink: tuple[int, int, int]
    lock: tuple[int, int, int] | None
    detached: bool
    checkout: tuple[int, int, int] | None

    def revalidate(self, *, removed: bool = False) -> None:
        expected = replace(self, checkout=None) if removed else self
        if _read_removal_target(self.path, self.branch, removed=removed) != expected:
            raise TreeError(
                f"Worktree or lock changed for '{self.branch}' at {self.path}.",
                code=4,
                branches=[self.branch],
            )


def _linked_gitdir(path: Path) -> Path:
    """Find the registration from Git's backlink even when the checkout's .git is corrupt."""
    worktrees = git_path("--git-path", "worktrees")
    for gitdir in worktrees.iterdir():
        try:
            pointer = (gitdir / "gitdir").read_bytes().removesuffix(b"\n")
        except (FileNotFoundError, NotADirectoryError):
            continue
        if Path(os.path.abspath(gitdir / os.fsdecode(pointer))) == path / ".git":
            return gitdir
    raise TreeError(f"No linked worktree registration for {path}.", code=4)


def _read_removal_target(path: Path, branch: str, *, removed: bool = False) -> RemovalTarget:
    entries = _worktree_entries()
    invalid = TreeError(
        f"Cannot verify the linked worktree for '{branch}' at {path}.", code=4, branches=[branch]
    )
    target = f"worktree {path}"
    matches = [entry for entry in entries[1:] if entry[0] == target]
    if entries[0][0] == target or len(matches) != 1 or path.resolve() != path:
        raise invalid
    for entry in entries:
        other = Path(entry[0].removeprefix("worktree "))
        if other != path and (other.is_relative_to(path) or other.resolve().is_relative_to(path)):
            raise TreeError(
                f"Cannot delete {path} for '{branch}': it contains registered worktree {other}.",
                code=4,
                branches=[branch],
            )

    entry = matches[0]
    gitdir = _linked_gitdir(path)
    detached = "detached" in entry
    ref = f"refs/heads/{branch}"
    if detached:
        if _read_rebase_state(gitdir, "head-name") != ref:
            raise invalid
    elif f"branch {ref}" not in entry:
        raise invalid

    try:
        lock = _file_identity(gitdir / "locked")
    except FileNotFoundError:
        lock = None
    if (lock is not None) != any(field.startswith("locked") for field in entry):
        raise invalid

    checkout = None
    if removed:
        if os.path.lexists(path):
            raise invalid
    else:
        dot_git = path / ".git"
        if (
            any(field.startswith("prunable") for field in entry)
            or dot_git.is_symlink()
            or not dot_git.is_file()
        ):
            raise invalid
        checkout = _file_identity(dot_git)
        try:
            pointer = dot_git.read_bytes().rstrip(b"\r\n")
        except PermissionError:
            pointer = b""
        if pointer.startswith(b"gitdir: "):
            destination = path / os.fsdecode(pointer.removeprefix(b"gitdir: "))
            if destination.is_dir() and not destination.samefile(gitdir):
                raise invalid

    return RemovalTarget(
        path, branch, gitdir, _file_identity(gitdir / "gitdir"), lock, detached, checkout
    )


def inspect_removal_target(path: Path, branch: str, *, force: bool = False) -> RemovalTarget:
    target = _read_removal_target(path, branch)
    if target.lock:
        if not force:
            raise TreeError(
                f"Worktree for '{branch}' at {path} is locked. Pass --force to remove it.",
                code=4,
                branches=[branch],
            )
        print(
            f"Warning: --force will remove the locked worktree for '{branch}' at {path}.",
            file=sys.stderr,
        )
    return target


def _force_remove_worktree(target: RemovalTarget) -> None:
    path = target.path
    target.revalidate()
    if not target.lock:
        result = git_echo("worktree", "remove", "--force", str(path))
        if result.returncode == 0:
            return
        if not target.gitdir.exists():
            raise TreeError(f"Could not remove worktree {path}: {result.stderr.strip()}")
        target.revalidate()
    try:
        shutil.rmtree(path)
    except OSError as err:
        raise TreeError(f"Could not remove worktree {path}: {err}") from err
    target.revalidate(removed=True)
    flags = ("--force", "--force") if target.lock else ()
    if not git_echo_ok("worktree", "remove", *flags, str(path)):
        raise TreeError(f"Could not fully deregister worktree {path} for '{target.branch}'.")
