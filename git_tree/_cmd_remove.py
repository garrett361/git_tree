"""The `remove` command: drop a subtree's worktrees and unregister its branches."""

from __future__ import annotations

import sys
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

from git_tree._display import BranchSnapshot, _ahead_behind, format_tree
from git_tree._errors import TreeError
from git_tree._git import _config_changes, _tree_config_for, current_branch
from git_tree._graph import _root_remote, discover, warn_graph_diagnostics
from git_tree._guards import (
    _is_cwd_inside,
    _refuse_main_worktree,
    format_destruction_notices,
    inspect_worktree_hazards,
)
from git_tree._prompt import _proceed, _require_input, _select_one
from git_tree._registry import subcommand
from git_tree._render import _set_completer
from git_tree._worktree import (
    _force_remove_worktree,
    _has_active_rebase_safe,
    inspect_removal_target,
)

if TYPE_CHECKING:
    import argparse


def arguments(p: argparse.ArgumentParser) -> None:
    _set_completer(
        p.add_argument("branch", nargs="?", help="Branch to remove (default: pick via fzf)"),
        "git_heads",
    )
    p.add_argument("--dry-run", action="store_true", help="Show what would be done")
    p.add_argument("-y", "--yes", action="store_true", help="Skip the confirmation prompt")
    p.add_argument(
        "--force",
        action="store_true",
        help="Remove even if a worktree or its submodules have uncommitted changes, a rebase "
        "is in progress, inspection fails, or a worktree is locked. Never delete the main "
        "worktree or a directory containing another registered worktree",
    )


@subcommand(
    "remove",
    "Remove a subtree's worktrees and unregister its branches (keeps refs)",
    description="Remove a subtree's worktrees and unregister its branches (keeps refs). Under "
    "--json, returns {branches} (affected branches, parents first) in both real and --dry-run "
    "runs.",
    arguments=arguments,
)
def cmd_remove(args: argparse.Namespace) -> dict:
    """Remove a subtree's worktrees and unregister its branches, keeping branch refs."""
    graph = discover()
    warn_graph_diagnostics(graph)
    try:
        cur: str | None = current_branch()
    except TreeError:
        cur = None

    target = args.branch
    if target is None:
        _require_input("branch to remove", "the branch argument", no_input=args.no_input)
        candidates = sorted(
            b
            for b in graph.parent_of
            if b != cur and (info := graph.branches.get(b)) and info.worktree
        )
        if not candidates:
            raise TreeError("No tree-branch worktrees available to remove.", code=4)
        target = _select_one(
            candidates,
            prompt="Remove worktree> ",
            header="Select a tree-branch to remove (its worktree + subtree)",
        )

    if target not in graph.parent_of:
        raise TreeError(
            f"Branch '{target}' is not a removable tree-branch; it has no tree-parent "
            f"(git tree remove won't touch a tree root).",
            code=5,
        )

    subtree = [target] + graph.downstream_from(target)
    _refuse_main_worktree(subtree, graph)

    if cur in subtree:
        raise TreeError(
            f"Cannot remove '{cur}': it's the branch you're on. "
            f"Switch to a branch outside the subtree first.",
            code=4,
        )

    force = args.force

    inside = [
        b
        for b in subtree
        if (info := graph.branches.get(b)) and info.worktree and _is_cwd_inside(info.worktree)
    ]
    if inside:
        names = ", ".join(f"'{b}'" for b in inside)
        raise TreeError(
            f"Your shell is inside a worktree being removed ({names}). "
            f"cd to a different directory first.",
            code=4,
            branches=inside,
        )

    targets = {
        b: inspect_removal_target(wt, b, force=force)
        for b in subtree
        if (wt := graph.worktree_of.get(b))
    }

    mid_rebase = [
        b
        for b in subtree
        if (info := graph.branches.get(b))
        and info.worktree
        and _has_active_rebase_safe(info.worktree)
    ]
    if mid_rebase and not force:
        raise TreeError(
            "Cannot remove while a rebase is in progress in:\n"
            + "\n".join(f"  '{b}'  ({graph.branches[b].worktree})" for b in mid_rebase)
            + "\n\nFinish it (`git tree continue <branch>`) or `git rebase --abort` there, or "
            "re-run with --force to discard it. Nothing was removed.",
            code=4,
            branches=mid_rebase,
        )

    hazards = {b: inspect_worktree_hazards(t.path) for b, t in targets.items()}
    blocked = [b for b, facts in hazards.items() if facts.findings]
    if blocked and not force:
        lines = ["Cannot safely remove these worktrees:"]
        lines += [f"  '{b}'  ({graph.worktree_of[b]})\n{hazards[b].description}" for b in blocked]
        lines.append("Save any work first, then re-run with --force. Nothing was removed.")
        raise TreeError("\n".join(lines), code=4, branches=blocked)

    print(
        f"Removing worktrees and unregistering '{target}' + its subtree (branch refs kept):",
        file=sys.stderr,
    )
    _, remote = _root_remote(graph, target)
    snapshots = {
        b: BranchSnapshot(facts.status, _ahead_behind(b, remote, Path.cwd()), 0)
        for b, facts in hazards.items()
        if b != target and facts.status is not None
    }
    print(format_tree(graph, root=target, stream=sys.stderr, snapshots=snapshots), file=sys.stderr)
    for notice in format_destruction_notices(
        [(b, graph.worktree_of[b], hazards[b]) for b in blocked],
        [(b, graph.worktree_of[b]) for b in mid_rebase],
        plural=True,
    ):
        print(notice, file=sys.stderr)
    print(file=sys.stderr)
    if args.dry_run:
        return {"branches": subtree}
    if not _proceed(
        "Remove these worktrees and detach the branches?",
        yes=args.yes,
        no_input=args.no_input,
    ):
        return {"branches": []}

    if not force:
        post_confirm_refusals = {}
        for b in hazards:
            wt = graph.worktree_of[b]
            facts = inspect_worktree_hazards(wt)
            if facts.findings:
                post_confirm_refusals[b] = facts.description
            elif _has_active_rebase_safe(wt):
                post_confirm_refusals[b] = f"Rebase in progress in {wt}"
        if post_confirm_refusals:
            raise TreeError(
                "Cannot remove after confirmation. Nothing was removed.\n"
                + "\n".join(f"  '{b}': {reason}" for b, reason in post_confirm_refusals.items()),
                code=4,
                branches=list(post_confirm_refusals),
            )

    if len(subtree) > 1:
        for worktree in targets.values():
            worktree.revalidate()

    with ExitStack() as stack:
        changes = {}
        for b in reversed(subtree):
            changes[b] = stack.enter_context(_config_changes())
            changes[b].set_edge(_tree_config_for(b).name, None, None)
        for b in reversed(subtree):
            if b in targets:
                _force_remove_worktree(targets[b])
            changes[b].keep()

    print(
        f"Detached {len(subtree)} branch(es) from the tree; "
        f"removed {len(targets)} worktree(s). Branch refs kept.",
        file=sys.stderr,
    )
    return {"branches": subtree}
