"""The `remove` command: drop a subtree's worktrees and unregister its branches."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

from git_tree._display import BranchSnapshot, _ahead_behind, format_tree
from git_tree._errors import TreeError
from git_tree._git import (
    _force_remove_worktree,
    _has_active_rebase_safe,
    _unset_tree_config,
    current_branch,
    inspect_removal_target,
)
from git_tree._graph import _root_remote, discover, warn_graph_diagnostics
from git_tree._guards import _refuse_main_worktree, inspect_worktree_hazards
from git_tree._prompt import _proceed, _require_input, _select_one
from git_tree._registry import subcommand
from git_tree._render import _set_completer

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
    """Tear down a subtree's worktrees and unregister its branches from the tree.

    Removes worktree directories and unsets tree config; it never deletes a branch ref, so no
    committed work can be lost. Uncommitted work IS at risk (worktrees are force-removed), so by
    default it refuses if any worktree or submodule is dirty; `--force` overrides that (and
    destroys the uncommitted work, including inside submodules and git-ignored files).
    """
    graph = discover()
    warn_graph_diagnostics(graph)
    try:
        cur: str | None = current_branch()
    except TreeError:
        cur = None

    target = args.branch
    if target is None:
        _require_input(args, "branch to remove", "the branch argument")
        # No branch given: pick from removable tree-branches that have a worktree. The
        # picker doesn't pre-filter dirty ones — the clean gate below still catches them.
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

    # Only non-root tree-branches: this never touches a tree's trunk.
    if target not in graph.parent_of:
        raise TreeError(
            f"Branch '{target}' is not a removable tree-branch; it has no tree-parent "
            f"(git tree remove won't touch a tree root).",
            code=5,
        )

    subtree = [target] + graph.downstream_from(target)  # parents-first
    _refuse_main_worktree(subtree, graph)

    if cur in subtree:
        raise TreeError(
            f"Cannot remove '{cur}': it's the branch you're on. "
            f"Switch to a branch outside the subtree first.",
            code=4,
        )

    force = args.force

    # Refuse if the shell is inside any worktree being removed.
    try:
        cwd = Path.cwd().resolve()
        inside = [
            b
            for b in subtree
            if (info := graph.branches.get(b))
            and info.worktree
            and cwd.is_relative_to(info.worktree.resolve())
        ]
        if inside:
            names = ", ".join(f"'{b}'" for b in inside)
            raise TreeError(
                f"Your shell is inside a worktree being removed ({names}). "
                f"cd to a different directory first.",
                code=4,
                branches=inside,
            )
    except (OSError, ValueError):
        pass  # cwd resolution failed; proceed

    targets = {
        b: inspect_removal_target(wt, b, force=force)
        for b in subtree
        if (wt := graph.worktree_of.get(b))
    }

    # A stopped rebase is usually dirty, so the gate below caught this by accident rather than on
    # purpose. It stops at a clean point often enough to matter (an --exec failure, git-tree's own
    # empty-patch stop), and then the worktree holds the only reference to every conflict already
    # resolved in that rebase: the branch ref hasn't moved, so the work lives on the detached HEAD
    # and in the worktree's own HEAD reflog, both of which go with the directory.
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
            + "\n\nFinish it (`git tree propagate <branch>`) or `git rebase --abort` there, or "
            "re-run with --force to discard it. Nothing was removed.",
            code=4,
            branches=mid_rebase,
        )

    # Safety gate (all-or-nothing): worktrees are force-removed, so uncommitted work (in the
    # worktree OR any submodule at any depth) is at risk. Refuse unless --force. Branch refs are
    # kept, so committed work is never at risk.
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
    # Said on every path, not just --force: `git status` never reports ignored files, so they are
    # deleted without ever having been counted as dirt. `.env` files and venvs live here.
    print("This deletes each worktree directory, git-ignored files included.", file=sys.stderr)
    for b in blocked:
        print(
            f"Warning: --force will destroy uncommitted changes if present in "
            f"'{b}' ({graph.branches[b].worktree}).\n{hazards[b].description}",
            file=sys.stderr,
        )
    if mid_rebase:  # implies force
        print(
            "Warning: --force will discard the rebase in progress in:",
            file=sys.stderr,
        )
        for b in mid_rebase:
            print(f"  '{b}'  ({graph.branches[b].worktree})", file=sys.stderr)
    print(file=sys.stderr)
    if args.dry_run:
        return {"branches": subtree}
    if not _proceed(args, "Remove these worktrees and detach the branches?"):
        return {"branches": []}

    # Recheck dirt and rebases across the whole subtree unless --force waived those checks.
    if not force:
        late = {}
        for b in hazards:
            wt = graph.worktree_of[b]
            facts = inspect_worktree_hazards(wt)
            if facts.findings:
                late[b] = facts.description
            elif _has_active_rebase_safe(wt):
                late[b] = f"Rebase in progress in {wt}"
        if late:
            raise TreeError(
                "Cannot remove after confirmation. Nothing was removed.\n"
                + "\n".join(f"  '{b}': {reason}" for b, reason in late.items()),
                code=4,
                branches=list(late),
            )

    if len(subtree) > 1:
        for worktree in targets.values():
            worktree.revalidate()

    # Children-first. `_force_remove_worktree` handles submodule worktrees git refuses to remove
    # and raises TreeError on genuine failure (so removal stops rather than report false success).
    for b in reversed(subtree):
        if b in targets:
            _force_remove_worktree(targets[b])
        _unset_tree_config(b)

    print(
        f"Detached {len(subtree)} branch(es) from the tree; "
        f"removed {len(targets)} worktree(s). Branch refs kept.",
        file=sys.stderr,
    )
    return {"branches": subtree}
