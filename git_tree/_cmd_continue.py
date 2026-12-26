"""The `continue` command finishes an interrupted cascade."""

from __future__ import annotations

import shlex
import sys
from typing import TYPE_CHECKING

from git_tree._display import _subtree_lines
from git_tree._engine import (
    _cascade_flags,
    _continue_cmd,
    _propagate_descendants,
    _require_resumable_rebase,
    _resolve_cascade_branch,
    _resume_branch,
)
from git_tree._errors import TreeError
from git_tree._graph import discover, warn_graph_diagnostics
from git_tree._guards import _mid_rebase_branches, _require_healthy_submodules, _require_ready
from git_tree._registry import subcommand
from git_tree._render import _set_completer

if TYPE_CHECKING:
    import argparse


def arguments(p: argparse.ArgumentParser) -> None:
    _set_completer(
        p.add_argument("branch", nargs="?", help="Branch to continue from (default: current)"),
        "git_heads",
    )
    p.add_argument("--dry-run", action="store_true", help="Show what would be done")
    p.add_argument("--no-auto-rerere", action="store_true", help="Disable auto-continue via rerere")
    p.add_argument(
        "--no-descendants",
        action="store_true",
        help="Finish branch's own interrupted rebase without cascading to its descendants",
    )


@subcommand(
    "continue",
    "Finish an interrupted rebase and continue the cascade",
    description="After resolving and staging conflicts, finish a git-tree rebase on the named "
    "branch or a descendant and cascade through the named branch's subtree, leaving its "
    "siblings untouched. Skips confirmation and stale-fork checks. Refuses if no rebase is in "
    "progress. Under --json, returns {branches} (processed branches, parents first) in both "
    "real and --dry-run runs.",
    arguments=arguments,
)
def cmd_continue(args: argparse.Namespace) -> dict:
    flags = _cascade_flags(no_descendants=args.no_descendants, no_auto_rerere=args.no_auto_rerere)
    branch = _resolve_cascade_branch(args.branch, flags)
    graph = discover()
    warn_graph_diagnostics(graph)

    descendants = [] if args.no_descendants else graph.downstream_from(branch)
    stopped = dict(_mid_rebase_branches([branch, *descendants], graph))
    if not stopped:
        scope = f"on '{branch}'" if args.no_descendants else f"in the subtree of '{branch}'"
        hint = ""
        if descendants:
            fresh = ["git", "tree", "propagate", branch, *flags]
            hint = f" To start a new cascade, run: {shlex.join(fresh)}"
        raise TreeError(f"No rebase in progress {scope}.{hint}", code=4)

    resume_cmd = _continue_cmd(branch, flags)
    if branch in stopped:
        _require_healthy_submodules([branch], graph)
    _require_ready(descendants, graph, resume_cmd)

    print(f"Continuing from '{branch}':", file=sys.stderr)
    if args.no_descendants:
        print("  (descendants skipped: --no-descendants)", file=sys.stderr)
    else:
        for line in _subtree_lines(graph, branch, show_counts=True):
            print(line, file=sys.stderr)
    print(file=sys.stderr)

    auto_rerere = not args.no_auto_rerere
    processed: list[str] = []
    if branch in stopped:
        parent = graph.parent_of.get(branch)
        onto = _require_resumable_rebase(branch, parent, stopped[branch], resume_cmd)
        if args.dry_run:
            return {"branches": [branch, *descendants]}
        assert parent is not None
        _resume_branch(
            branch,
            parent,
            graph.branches[branch],
            onto,
            auto_rerere=auto_rerere,
            resume_cmd=resume_cmd,
        )
        processed.append(branch)
    elif args.dry_run:
        return {"branches": descendants}
    if not args.no_descendants:
        if branch in stopped:
            graph = discover()  # branch's tip/fork moved; re-read before cascading
        results = _propagate_descendants(
            branch,
            graph,
            auto_rerere=auto_rerere,
            resume_cmd=resume_cmd,
            resuming=frozenset(stopped),
        )
        processed.extend(child for child, _ in results)
    return {"branches": processed}
