"""The default forest view: print the branch tree, or its JSON payload."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from git_tree._display import _hydrate, _tree_json, format_tree
from git_tree._git import git
from git_tree._graph import discover, root_of, roots, warn_graph_diagnostics

if TYPE_CHECKING:
    import argparse


def cmd_tree(args: argparse.Namespace) -> dict | None:
    graph = discover()
    warn_graph_diagnostics(graph)
    current = git("branch", "--show-current", check=False) or None
    if args.json:
        snapshots = _hydrate(graph, list(graph.branches), include_json=True)
        return _tree_json(graph, snapshots=snapshots, current=current)

    all_roots = roots(graph)
    if args.all:
        roots_to_show = all_roots
    elif current and (current in graph.parent_of or current in graph.children_of):
        roots_to_show = [root_of(graph, current)]
    else:
        roots_to_show = []

    if roots_to_show:
        rendered = [b for r in roots_to_show for b in (r, *graph.downstream_from(r))]
        snapshots = _hydrate(graph, rendered)
        blocks = [
            format_tree(graph, root=r, current=current, show_counts=True, snapshots=snapshots)
            for r in roots_to_show
        ]
        print("\n\n".join(blocks))
    elif not all_roots:
        print(
            "No tree-branches registered. Use `git tree attach` or `git tree branch`.",
            file=sys.stderr,
        )
    else:
        print("Not on a tree-branch. Use `git tree --all` to see all trees.", file=sys.stderr)
