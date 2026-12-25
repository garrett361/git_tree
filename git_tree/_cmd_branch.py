"""The `branch` command: create a new child branch with a worktree."""

from __future__ import annotations

import shlex
import sys
from typing import TYPE_CHECKING

from git_tree._errors import TreeError
from git_tree._git import (
    _all_branch_config,
    _branch_ref,
    _init_submodules_or_warn,
    _merge_base,
    _set_fork_commit,
    current_branch,
    git,
    git_echo_ok,
    local_branch_exists,
)
from git_tree._graph import discover, warn_graph_diagnostics
from git_tree._guards import _require_worktrees
from git_tree._registry import subcommand
from git_tree._render import _set_completer

if TYPE_CHECKING:
    import argparse

    from git_tree._graph import Graph


def _is_configured_tree_member(name: str, graph: Graph) -> bool:
    if name in graph.parent_of or name in graph.children_of:
        return True
    config = _all_branch_config()
    aliases = {name}
    legacy_alias = f"heads/{name}"
    if not local_branch_exists(legacy_alias):
        aliases.add(legacy_alias)
    if any(config.get(alias, {}).get("tree-parent-branch") for alias in aliases):
        return True
    return any(
        local_branch_exists(b)
        or (b.startswith("heads/") and local_branch_exists(b.removeprefix("heads/")))
        for b, bc in config.items()
        if bc.get("tree-parent-branch") in aliases
    )


def _existing_branch_message(name: str, parent: str, path: str, graph: Graph) -> str:
    existing_wt = graph.worktree_of.get(name)
    add_cmd = shlex.join(["git", "worktree", "add", path, name])
    attach_cmd = shlex.join(["git", "tree", "attach", parent, name])
    if _is_configured_tree_member(name, graph):
        if existing_wt:
            return f"Branch '{name}' is already in the tree and checked out at {existing_wt}."
        return f"Branch '{name}' is already in the tree. Run `{add_cmd}` to give it a worktree."
    if name == parent:
        if existing_wt:
            return f"Branch '{name}' already exists and is checked out at {existing_wt}."
        return f"Branch '{name}' already exists. Run `{add_cmd}` to give it a worktree."
    if not _merge_base(_branch_ref(parent), _branch_ref(name)):
        if existing_wt:
            return (
                f"Branch '{name}' already exists, is checked out at {existing_wt}, "
                f"and shares no common history with '{parent}'."
            )
        return f"Branch '{name}' already exists and shares no common history with '{parent}'."
    if existing_wt:
        return (
            f"Branch '{name}' already exists and is checked out at {existing_wt}. "
            f"To adopt it, run `{attach_cmd}`."
        )
    return f"Branch '{name}' already exists. To adopt it, run `{add_cmd}` then `{attach_cmd}`."


def arguments(p: argparse.ArgumentParser) -> None:
    _set_completer(p.add_argument("path", help="Worktree path for the branch"), "directories")
    p.add_argument("name", help="New branch name")
    _set_completer(
        p.add_argument("--parent", help="Base branch to fork from (default: current branch)"),
        "git_heads",
    )
    p.add_argument(
        "--no-submodule-init",
        action="store_true",
        help="Skip automatic `git submodule update --init --recursive` after creating the worktree",
    )


@subcommand(
    "branch",
    "Create a new child branch with a worktree",
    description="Create a new local branch at the parent's tip with a linked worktree and "
    "register it in the tree. Refuses existing branches.",
    arguments=arguments,
)
def cmd_branch(args: argparse.Namespace) -> None:
    parent = args.parent or current_branch()
    name: str = args.name
    path: str = args.path

    if not local_branch_exists(parent):
        raise TreeError(f"No such branch: '{parent}'.", code=4)
    graph = discover()
    warn_graph_diagnostics(graph)
    if local_branch_exists(name):
        raise TreeError(_existing_branch_message(name, parent, path, graph), code=4)
    _require_worktrees([parent], graph)

    if not git_echo_ok("worktree", "add", path, "-b", name, parent):
        raise TreeError(f"Failed to create worktree at {path}.")
    git("config", f"branch.{name}.tree-parent-branch", parent)
    _set_fork_commit(name, git("rev-parse", _branch_ref(parent)))
    if not args.no_submodule_init:
        _init_submodules_or_warn(path)
    print(f"Created branch '{name}' at {path} (parent: '{parent}')", file=sys.stderr)
