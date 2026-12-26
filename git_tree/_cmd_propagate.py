"""The `propagate` command: start a cascade to descendants."""

from __future__ import annotations

import shlex
import sys
from typing import TYPE_CHECKING

from git_tree._display import _subtree_lines
from git_tree._engine import (
    _cascade_flags,
    _continue_cmd,
    _propagate_descendants,
    _resolve_cascade_branch,
)
from git_tree._errors import ErrorKind, TreeError
from git_tree._graph import discover, warn_graph_diagnostics
from git_tree._guards import (
    _mid_rebase_branches,
    _require_fresh_forks,
    _require_healthy_submodules,
    _require_ready,
)
from git_tree._prompt import _proceed
from git_tree._registry import subcommand
from git_tree._render import _set_completer
from git_tree._worktree import (
    _foreign_rebase_abort_hint,
    _foreign_rebase_phrase,
    _foreign_rebase_reason,
    _has_unmerged,
)

if TYPE_CHECKING:
    import argparse


def arguments(p: argparse.ArgumentParser) -> None:
    _set_completer(
        p.add_argument("branch", nargs="?", help="Branch to propagate from (default: current)"),
        "git_heads",
    )
    p.add_argument("--dry-run", action="store_true", help="Show what would be done")
    p.add_argument("--no-auto-rerere", action="store_true", help="Disable auto-continue via rerere")
    p.add_argument(
        "--allow-stale-fork",
        action="store_true",
        help="Skip the check that refuses to replay a descendant from a stale fork",
    )
    p.add_argument("-y", "--yes", action="store_true", help="Skip the confirmation prompt")


@subcommand(
    "propagate",
    "Propagate changes to all descendants",
    description="Cascade a branch's changes to its descendants in topological order, replaying "
    "only each branch's own commits. If a rebase is in progress in this subtree, finish it "
    "first. Use `git tree continue <branch>` for an interrupted cascade. "
    "Under --json, returns {branches} (affected branches, parents first) in both real and "
    "--dry-run runs.",
    arguments=arguments,
)
def cmd_propagate(args: argparse.Namespace) -> dict:
    flags = _cascade_flags(no_descendants=False, no_auto_rerere=args.no_auto_rerere)
    branch = _resolve_cascade_branch(args.branch, flags)
    graph = discover()
    warn_graph_diagnostics(graph)

    descendants = graph.downstream_from(branch)
    resume_cmd = _continue_cmd(branch, flags)
    stopped = dict(_mid_rebase_branches([branch, *descendants], graph))
    if stopped:
        _require_healthy_submodules(list(stopped), graph)
        foreign: dict[str, tuple[str, str]] = {}
        for b, wt in stopped.items():
            parent = graph.parent_of.get(b)
            if (reason := _foreign_rebase_reason(wt, parent)) is not None:
                foreign[b] = (
                    _foreign_rebase_phrase(reason, parent),
                    _foreign_rebase_abort_hint(wt),
                )
        lines = ["Cannot propagate while a rebase is in progress:"]
        for b, wt in stopped.items():
            if b in foreign:
                phrase, abort_hint = foreign[b]
                detail = f" (not started by git-tree: {phrase}; {abort_hint})"
            else:
                detail = ""
            lines.append(f"  '{b}'  (in: {wt}){detail}")
        remedy = None
        kind = ErrorKind.PRECONDITION
        if not foreign:
            _require_ready([d for d in descendants if d not in stopped], graph, resume_cmd)
            if any(_has_unmerged(wt) for wt in stopped.values()):
                kind = ErrorKind.UNRESOLVED_CONFLICTS
                lines.append("Resolve the conflicts and `git add` the files.")
            lines.append(f"Resume with: {shlex.join(resume_cmd)}")
            if not args.dry_run and len(stopped) == 1:
                remedy = resume_cmd
        raise TreeError("\n".join(lines), code=4, kind=kind, branches=list(stopped), remedy=remedy)

    if not descendants:
        print("No descendants to propagate to.", file=sys.stderr)
        return {"branches": []}

    _require_ready(descendants, graph, ["git", "tree", "propagate", branch, *flags])
    if not args.allow_stale_fork:
        _require_fresh_forks(descendants, graph, dry_run=args.dry_run)

    print(f"Propagating from '{branch}':", file=sys.stderr)
    for line in _subtree_lines(graph, branch, show_counts=True):
        print(line, file=sys.stderr)
    print(file=sys.stderr)

    if args.dry_run:
        return {"branches": descendants}
    if not _proceed("Proceed?", yes=args.yes, no_input=args.no_input):
        return {"branches": []}

    print(file=sys.stderr)
    results = _propagate_descendants(
        branch, graph, auto_rerere=not args.no_auto_rerere, resume_cmd=resume_cmd
    )
    return {"branches": [child for child, _ in results]}
