"""Git subprocess wrappers, color helpers, branch-ref helpers, and config accessors."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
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


def _config_bool(key: str, *, cwd: Path | str | None = None) -> bool:
    """Return the normalized boolean value of a git config key, or False when unset."""
    return git("config", "--type=bool", "--get", key, cwd=cwd, check=False) == "true"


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
    """Return True if setting `new_parent` as `branch`'s parent would close a cycle."""
    config = _tree_config()
    ancestor = new_parent
    visited: set[str] = set()
    while ancestor in config and ancestor not in visited:
        if ancestor == branch:
            return True
        visited.add(ancestor)
        ancestor = config[ancestor].parent
    return False


def _register_child(
    child: str, parent: str, *, fork: str | None = None, warn_if_not_descendant: bool = True
) -> None:
    """Write `child`'s parent and fork without checking for cycles, raising on disjoint history."""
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
    """Copy `old_root`'s remote anchor onto `new_root` when `new_root` has none."""
    if old_root == new_root:
        return
    old_remote = _branch_remote(old_root)
    if not old_remote or _branch_remote(new_root):
        return
    _set_branch_remote(new_root, old_remote)
    print(f"Carried tree remote '{old_remote}' to new root '{new_root}'.", file=sys.stderr)


def _all_branch_config() -> dict[str, dict[str, str]]:
    """Return every `branch.<name>.<var>` git config entry keyed by branch name."""
    result: dict[str, dict[str, str]] = {}
    for record in git_nul("config", "--list", "-z", check=False):
        if not record.startswith("branch."):
            continue
        key, _, value = record.partition("\n")
        branch_name, has_subsection, var = key.removeprefix("branch.").rpartition(".")
        if not has_subsection:
            continue
        result.setdefault(branch_name, {})[var] = value
    return result
