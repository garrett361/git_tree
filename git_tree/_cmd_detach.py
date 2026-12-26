"""The `detach` command: drop a branch's tree edges, keeping the ref."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from git_tree._display import format_tree
from git_tree._errors import TreeError
from git_tree._git import (
    _config_changes,
    _tree_config_for,
    current_branch,
)
from git_tree._graph import discover, root_of, roots, warn_graph_diagnostics
from git_tree._prompt import _proceed
from git_tree._registry import subcommand
from git_tree._render import _set_completer

if TYPE_CHECKING:
    import argparse


def arguments(p: argparse.ArgumentParser) -> None:
    _set_completer(
        p.add_argument("branch", nargs="?", help="Branch to detach (default: current)"),
        "git_heads",
    )
    p.add_argument("--dry-run", action="store_true", help="Show what would be done")
    p.add_argument("-y", "--yes", action="store_true", help="Skip the confirmation prompt")


@subcommand(
    "detach",
    "Remove a branch from tree",
    description="Unregister a branch from the tree in git config, keeping its branch ref and "
    "worktree. Any children form a separate tree.",
    arguments=arguments,
)
def cmd_detach(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    edge = _tree_config_for(branch)
    parent = edge.parent
    if not parent:
        raise TreeError(f"Branch '{branch}' is not in the tree.", code=5)

    graph = discover()
    warn_graph_diagnostics(graph)
    children = graph.children_of.get(branch, [])

    print(f"Detaching '{branch}' from '{parent}'.", file=sys.stderr)
    if children:
        print(f"Branch '{branch}' and its children will form a separate tree:", file=sys.stderr)
        print(
            format_tree(graph, root=branch, stream=sys.stderr, optional_locks=not args.dry_run),
            file=sys.stderr,
        )

    if args.dry_run:
        return
    if not _proceed("Proceed?", yes=args.yes, no_input=args.no_input):
        return

    with _config_changes() as config:
        if children:
            config.carry_remote_to_root(root_of(graph, branch), branch)
        config.set_edge(edge.name, None, None)
    print(f"Detached '{branch}' (was child of '{parent}')", file=sys.stderr)

    if children:
        graph = discover()
        other_roots = [r for r in roots(graph) if r != branch]
        if other_roots:
            print("Remaining tree(s):", file=sys.stderr)
            print(
                "\n\n".join(format_tree(graph, root=r, stream=sys.stderr) for r in other_roots),
                file=sys.stderr,
            )
