"""The `propagate` command: cascade to descendants, and resume an interrupted rebase."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from git_tree._display import _subtree_lines
from git_tree._engine import (
    _advance_branch,
    _cascade_flags,
    _propagate_descendants,
    _require_resumable_rebase,
)
from git_tree._errors import TreeError
from git_tree._git import _get_fork_commit, _has_active_rebase, current_branch
from git_tree._graph import discover, warn_graph_diagnostics
from git_tree._guards import _require_fresh_forks, _require_ready
from git_tree._prompt import _proceed
from git_tree._registry import subcommand
from git_tree._render import _set_completer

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
        "--no-descendants",
        action="store_true",
        help="Finish branch's own interrupted rebase without cascading to its descendants",
    )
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
    "only each branch's own commits. Also resumes an interrupted cascade: scoped to the named "
    "branch's subtree (never sweeps siblings), skipping stale-fork checks and confirmation. "
    "Under --json, returns {branches} (affected branches, parents first) in both real and "
    "--dry-run runs.",
    arguments=arguments,
)
def cmd_propagate(args: argparse.Namespace) -> dict:
    branch = args.branch or current_branch()
    graph = discover()
    warn_graph_diagnostics(graph)

    descendants = graph.downstream_from(branch)
    flags = _cascade_flags(no_descendants=args.no_descendants, no_auto_rerere=args.no_auto_rerere)
    resume_cmd = ["git", "tree", "propagate", branch, *flags]

    # `propagate` is also the universal resume: if a conflict stopped an earlier cascade, the
    # user resolves + `git add` and re-runs this command, which finishes the interrupted rebase
    # before continuing. The stuck branch is either `branch` itself (a `git tree rebase` left it
    # mid-rebase) or one of its descendants.
    info = graph.branches.get(branch)
    named_mid = bool(info and info.worktree and _has_active_rebase(info.worktree))
    descendant_mid = any(
        (di := graph.branches.get(d)) and di.worktree and _has_active_rebase(di.worktree)
        for d in descendants
    )
    # --no-descendants never touches descendants, so an unrelated descendant's own mid-rebase
    # state should not affect this call's resume/confirmation behavior.
    is_resume = named_mid if args.no_descendants else (named_mid or descendant_mid)

    if args.no_descendants:
        # A leaf left mid-rebase by `git tree rebase` still needs finishing; anything else about
        # descendants is out of scope for this call.
        if not named_mid:
            print(f"Branch '{branch}' is not mid-rebase. Nothing to finish.", file=sys.stderr)
            return {"branches": []}
    # A leaf left mid-rebase by `git tree rebase` still needs finishing, so don't take the
    # empty-subtree shortcut when `branch` itself is the stuck one.
    elif not descendants and not named_mid:
        print("No descendants to propagate to.", file=sys.stderr)
        return {"branches": []}
    else:
        _require_ready(descendants, graph, resume_cmd)
        # A resume continues a cascade whose descendants were all checked before it started;
        # a half-replayed range would only misread.
        if not is_resume and not args.allow_stale_fork:
            _require_fresh_forks(descendants, graph, dry_run=args.dry_run)

    planned = ([branch] if named_mid else []) + ([] if args.no_descendants else descendants)

    print(f"Propagating from '{branch}':", file=sys.stderr)
    if args.no_descendants:
        print("  (descendants skipped: --no-descendants)", file=sys.stderr)
    else:
        for line in _subtree_lines(graph, branch, show_counts=True):
            print(line, file=sys.stderr)
    print(file=sys.stderr)

    if args.dry_run:
        if named_mid:
            assert info is not None and info.worktree is not None
            _require_resumable_rebase(
                branch, graph.parent_of.get(branch), info.worktree, resume_cmd
            )
        return {"branches": planned}
    # A resume continues an already-confirmed cascade — don't re-prompt (this also keeps the
    # agent `remedy` runnable without -y). Only a fresh propagate asks.
    if not is_resume and not _proceed(args, "Proceed?"):
        return {"branches": []}
    auto_rerere = not args.no_auto_rerere

    print(file=sys.stderr)
    processed: list[str] = []
    if named_mid:
        assert info is not None
        parent = graph.parent_of.get(branch)
        if parent is None:
            raise TreeError(
                f"Branch '{branch}' is mid-rebase but has no tree-parent; finish it with "
                f"`git rebase --continue` in its worktree.",
                code=4,
            )
        _advance_branch(
            branch,
            parent,
            info,
            _get_fork_commit(branch, parent, info.fork_commit),
            auto_rerere=auto_rerere,
            resume_cmd=resume_cmd,
        )
        processed.append(branch)
        graph = discover()  # branch's tip/fork moved; re-read before cascading
    if not args.no_descendants:
        results = _propagate_descendants(
            branch, graph, auto_rerere=auto_rerere, resume_cmd=resume_cmd
        )
        processed.extend(child for child, _ in results)
    return {"branches": processed}
