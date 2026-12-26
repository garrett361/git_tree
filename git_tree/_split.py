"""Shared argument parsing, split-point resolution, and worktree helpers for split commands."""

from __future__ import annotations

import shlex
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

from git_tree._errors import TreeError
from git_tree._git import (
    _branch_ref,
    _get_fork_commit,
    _get_tree_parent,
    _merge_base,
    _resolve_commit,
    _run,
    all_branch_names,
    current_branch,
    git,
    git_echo_ok,
    git_lines,
    git_ok,
    local_branch_exists,
)
from git_tree._prompt import _prompt, _require_input, _select_one
from git_tree._render import _set_completer
from git_tree._worktree import _init_submodules_or_warn

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable


@dataclass(frozen=True)
class SplitTarget:
    """Validated branch state and full split commit hash for a split operation."""

    branch: str
    head: str
    parent: str | None
    old_fork: str | None
    commit_hash: str


def add_split_arguments(p: argparse.ArgumentParser) -> None:
    """Register the flags shared by `split-parent` and `split-child`."""
    _set_completer(
        p.add_argument("--after", metavar="COMMIT", help="Commit to split after (fzf if omitted)"),
        "git_heads",
    )
    p.add_argument("--name", metavar="BRANCH", help="New branch name (prompt if omitted)")
    wt = p.add_mutually_exclusive_group()
    _set_completer(
        wt.add_argument(
            "--worktree", metavar="PATH", help="Create the new branch's worktree at PATH"
        ),
        "directories",
    )
    wt.add_argument(
        "--no-worktree", action="store_true", help="Don't create a worktree for the new branch"
    )
    p.add_argument(
        "--no-submodule-init",
        action="store_true",
        help="Skip automatic `git submodule update --init --recursive` after creating the worktree",
    )


def _resolve_split_point(after: str, old_fork: str | None) -> str:
    """Resolve `--after` to a full hash inside the current branch's splittable range."""
    resolved = _resolve_commit(after)
    if not resolved:
        raise TreeError(f"Option --after '{after}' is not a valid commit.", code=4)
    if not git_ok("merge-base", "--is-ancestor", resolved, "HEAD"):
        raise TreeError(f"Option --after '{after}' is not an ancestor of HEAD.", code=4)
    if old_fork is not None and git_ok("merge-base", "--is-ancestor", resolved, old_fork):
        raise TreeError(
            f"Option --after '{after}' is at or below this branch's fork point; "
            f"pick a commit unique to this branch.",
            code=4,
        )
    return resolved


def prepare_split(args: argparse.Namespace, *, select_header: Callable[[str], str]) -> SplitTarget:
    """Validate split arguments, current branch history, and the chosen split commit."""
    if args.no_worktree and args.no_submodule_init:
        raise TreeError("Option --no-submodule-init cannot be used with --no-worktree.", code=2)

    branch = current_branch()
    head = git("rev-parse", "HEAD")
    parent = _get_tree_parent(branch)

    old_fork: str | None
    if parent:
        if not local_branch_exists(parent):
            raise TreeError(f"Parent '{parent}' does not exist.", code=4)
        if not _merge_base(_branch_ref(parent), _branch_ref(branch)):
            raise TreeError(
                f"No common history between '{parent}' and '{branch}'.",
                code=4,
                branches=[branch],
            )
        old_fork = _get_fork_commit(branch, parent)
        commits = git_lines("log", "--oneline", "--reverse", f"{old_fork}..HEAD")
    else:
        old_fork = None
        commits = git_lines("log", "--oneline", "--reverse", "HEAD")

    if len(commits) < 2:
        raise TreeError("Need at least 2 commits to split.", code=4)

    if args.after:
        commit_hash = _resolve_split_point(args.after, old_fork)
    else:
        _require_input("split commit", "--after COMMIT", no_input=args.no_input)
        picked = _select_one(commits, prompt="Split after> ", header=select_header(branch))
        commit_hash = git("rev-parse", picked.split()[0])

    return SplitTarget(
        branch=branch, head=head, parent=parent, old_fork=old_fork, commit_hash=commit_hash
    )


def _validate_branch_name(name: str) -> None:
    """Require a literal, unused branch name with no ref-namespace collision."""
    if not name:
        raise TreeError("No branch name given.", code=4)
    if name.startswith("-"):
        raise TreeError(f"Invalid branch name: '{name}'.", code=4)
    proc = _run("git", "check-ref-format", "--branch", name, check=False)
    if proc.returncode != 0 or proc.stdout.removesuffix("\n") != name:
        raise TreeError(f"Invalid branch name: '{name}'.", code=4)
    for existing in all_branch_names():
        if existing == name:
            raise TreeError(f"Branch '{name}' already exists.", code=4)
        if name.startswith(f"{existing}/") or existing.startswith(f"{name}/"):
            raise TreeError(
                f"Branch name '{name}' conflicts with existing branch '{existing}'.",
                code=4,
            )


def prompt_branch_name(args: argparse.Namespace, prompt_label: str) -> str:
    """Return `--name` or prompt interactively, validating the branch name up front."""
    name = args.name
    if not name:
        _require_input("new branch name", "--name", no_input=args.no_input)
        name = _prompt(prompt_label)
    _validate_branch_name(name or "")
    assert name is not None
    return name


def worktree_choice(args: argparse.Namespace, name: str) -> str:
    """Return the worktree path for `name`, or an empty string when no worktree is wanted."""
    if args.worktree:
        return args.worktree
    if args.no_worktree:
        return ""
    _require_input(
        "worktree choice",
        "--worktree PATH or --no-worktree",
        no_input=args.no_input,
    )
    reply = _prompt(f"Create worktree for '{name}'? [path / N]: ") or ""
    return "" if reply.lower() == "n" else reply


def add_split_worktree(worktree_path: str, name: str, *, init_submodules: bool = True) -> None:
    """Create `name`'s worktree at `worktree_path`, warning without failing on error."""
    if not worktree_path:
        return
    if git_echo_ok("worktree", "add", worktree_path, name):
        print(f"Created worktree at {worktree_path}", file=sys.stderr)
        if init_submodules:
            _init_submodules_or_warn(worktree_path)
    else:
        print(
            f"Warning: could not create worktree at {worktree_path} "
            f"(the split itself succeeded; add one later with "
            f"`git worktree add <path> {shlex.quote(name)}`).",
            file=sys.stderr,
        )
