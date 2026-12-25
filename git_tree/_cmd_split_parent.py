"""The `split-parent` command: extract earlier commits into a new parent branch."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from git_tree._errors import TreeError
from git_tree._git import (
    _carry_remote_to_root,
    _set_fork_commit,
    git,
    git_echo_ok,
    git_lines,
)
from git_tree._registry import subcommand
from git_tree._split import (
    add_split_arguments,
    add_split_worktree,
    prepare_split,
    prompt_branch_name,
    worktree_choice,
)

if TYPE_CHECKING:
    import argparse


def arguments(p: argparse.ArgumentParser) -> None:
    """Register CLI flags for `split-parent`."""
    add_split_arguments(p)


@subcommand(
    "split-parent",
    "Extract earlier commits into a new parent branch",
    description="Extract commits up to the split commit into a new parent branch above the "
    "current branch without modifying the current branch's commits or worktree.",
    arguments=arguments,
)
def cmd_split_parent(args: argparse.Namespace) -> None:
    """Insert a new parent branch at the chosen commit above the current branch."""
    target = prepare_split(
        args, select_header=lambda _: "Select the last commit for the new parent branch"
    )
    parent_name = prompt_branch_name(args, "New parent branch name: ")

    if not git_echo_ok("branch", parent_name, target.commit_hash):
        raise TreeError(f"Could not create branch '{parent_name}' (see output above).")

    worktree_path = worktree_choice(args, parent_name)

    git("config", f"branch.{target.branch}.tree-parent-branch", parent_name)
    _set_fork_commit(target.branch, target.commit_hash)
    if target.old_fork is not None:
        assert target.parent is not None
        git("config", f"branch.{parent_name}.tree-parent-branch", target.parent)
        _set_fork_commit(parent_name, target.old_fork)
    else:
        _carry_remote_to_root(target.branch, parent_name)

    add_split_worktree(worktree_path, parent_name, init_submodules=not args.no_submodule_init)

    split_range = (
        f"{target.old_fork}..{target.commit_hash}"
        if target.old_fork is not None
        else target.commit_hash
    )
    split_commits = git_lines("log", "--oneline", split_range)
    remaining = git_lines("log", "--oneline", f"{target.commit_hash}..HEAD")
    print("Split complete:", file=sys.stderr)
    print(f"  '{parent_name}' ({len(split_commits)} commits) → new parent branch", file=sys.stderr)
    print(
        f"  '{target.branch}' ({len(remaining)} commits) → child of '{parent_name}'",
        file=sys.stderr,
    )
