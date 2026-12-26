"""The `attach` command: record a branch's parent edge in git config."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from git_tree._errors import TreeError
from git_tree._git import (
    _branch_ref,
    _get_fork_commit,
    _get_tree_parent,
    _merge_base,
    _register_child,
    _would_cycle,
    all_branch_names,
    current_branch,
    git_ok,
    local_branch_exists,
)
from git_tree._graph import _resolve_fork_arg
from git_tree._prompt import _require_input, _select_one
from git_tree._registry import subcommand
from git_tree._render import _set_completer

if TYPE_CHECKING:
    import argparse


def arguments(p: argparse.ArgumentParser) -> None:
    _set_completer(
        p.add_argument("parent", nargs="?", help="Parent branch (fzf if omitted)"),
        "git_heads",
    )
    _set_completer(
        p.add_argument(
            "branch", nargs="?", help="Local branch to attach (default: current branch)"
        ),
        "git_heads",
    )
    p.add_argument(
        "--fork",
        metavar="COMMIT",
        help="Record COMMIT (an ancestor of the branch) as the fork so rebases replay only "
        "commits after it. Defaults to merge-base, preserving a valid recorded fork on "
        "re-attach to the same parent.",
    )


@subcommand(
    "attach",
    "Attach a branch to the tree",
    description="Record a branch's parent edge and fork commit in git config without rewriting "
    "history.",
    arguments=arguments,
)
def cmd_attach(args: argparse.Namespace) -> None:
    if args.branch is not None:
        branch: str = args.branch
        if not local_branch_exists(branch):
            raise TreeError(f"No such branch: '{branch}'.", code=4)
    else:
        branch = current_branch()
    parent: str | None = args.parent

    if not parent:
        _require_input("parent branch", "the parent argument", no_input=args.no_input)
        candidates = [b for b in all_branch_names() if b != branch]
        if not candidates:
            raise TreeError("No other branches available.", code=4)
        parent = _select_one(candidates, prompt="Select parent> ", header="Choose parent branch")

    # A tree-parent is always a local branch: discover() drops an edge whose parent is not one and
    # reports the child as orphaned. Reject a tag, a remote-tracking ref, or a raw commit here
    # rather than writing an edge that breaks on the next command. A typo lands here too, instead
    # of reaching _register_child and being reported as "No common history".
    if not local_branch_exists(parent):
        raise TreeError(
            f"Target '{parent}' is not a local branch. Create it first, "
            "or pick an existing branch.",
            code=4,
        )

    if parent == branch:
        raise TreeError(f"Cannot attach '{branch}' to itself.", code=4)
    if _would_cycle(branch, parent):
        raise TreeError(
            f"Cannot attach '{branch}' to '{parent}': '{parent}' descends from '{branch}' "
            f"in the tree (would create a cycle).",
            code=4,
        )

    if args.fork is None:
        kept_fork = None
        if _get_tree_parent(branch) == parent:
            recorded = _get_fork_commit(branch, parent)
            merge_base = _merge_base(_branch_ref(parent), _branch_ref(branch))
            if (
                recorded
                and merge_base
                and not git_ok("merge-base", "--is-ancestor", recorded, merge_base)
            ):
                kept_fork = recorded
        _register_child(branch, parent, fork=kept_fork)
        kept_note = f" (kept fork {kept_fork[:9]})" if kept_fork else ""
        print(f"Attached '{branch}' to '{parent}'{kept_note}", file=sys.stderr)
        return
    fork = _resolve_fork_arg(branch, args.fork)
    _register_child(branch, parent, fork=fork, warn_if_not_descendant=False)
    print(f"Attached '{branch}' to '{parent}' (fork {fork[:9]})", file=sys.stderr)
