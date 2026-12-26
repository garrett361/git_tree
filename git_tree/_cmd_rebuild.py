"""The `rebuild` command: recreate a corrupted worktree from the branch tip."""

from __future__ import annotations

import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from git_tree._errors import TreeError
from git_tree._git import _branch_ref, git_echo_ok, git_ok
from git_tree._graph import discover, warn_graph_diagnostics
from git_tree._guards import (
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
    _init_submodules,
    _worktree_entries,
    inspect_removal_target,
)

if TYPE_CHECKING:
    import argparse


def _prunable_worktree_path(branch: str) -> Path | None:
    """Path of a stale (prunable) worktree registration for `branch`, if any.

    Its directory was deleted (rm -rf'd) without `git worktree prune`, so `discover()`
    drops it and the branch looks worktree-less. `cmd_rebuild` uses this to point the user
    at recovery rather than a bare "nothing to rebuild"."""
    for lines in _worktree_entries():
        if f"branch refs/heads/{branch}" not in lines:
            continue
        if not any(line.startswith("prunable") for line in lines):
            continue
        path = next((line.split(" ", 1)[1] for line in lines if line.startswith("worktree ")), None)
        if path:
            return Path(path)
    return None


def arguments(p: argparse.ArgumentParser) -> None:
    _set_completer(
        p.add_argument("branch", nargs="?", help="Branch to rebuild (default: pick via fzf)"),
        "git_heads",
    )
    p.add_argument("--dry-run", action="store_true", help="Show what would be done")
    p.add_argument(
        "--force",
        action="store_true",
        help="Rebuild even if the worktree or its submodules have uncommitted changes, a rebase "
        "is in progress, or the worktree is locked or too broken to inspect. Never rebuild the "
        "main worktree or a directory containing another registered worktree",
    )
    p.add_argument("-y", "--yes", action="store_true", help="Skip the confirmation prompt")


@subcommand(
    "rebuild",
    "Rebuild a corrupted worktree from the branch tip (keeps branch ref and tree config)",
    arguments=arguments,
)
def cmd_rebuild(args: argparse.Namespace) -> None:
    """Rebuild a corrupted worktree from the branch tip, preserving branch ref and tree config."""
    graph = discover()
    warn_graph_diagnostics(graph)

    target = args.branch
    if target is None:
        _require_input("branch to rebuild", "the branch argument", no_input=args.no_input)
        candidates = sorted(
            b for b in graph.parent_of if (info := graph.branches.get(b)) and info.worktree
        )
        if not candidates:
            raise TreeError("No tree-branch worktrees available to rebuild.", code=4)
        target = _select_one(
            candidates,
            prompt="Rebuild worktree> ",
            header="Select a tree-branch whose worktree to rebuild",
        )

    if target not in graph.parent_of:
        raise TreeError(
            f"Command `git tree rebuild` only acts on tree-branches; '{target}' has no "
            f"tree-parent (rebuild won't touch a tree root).",
            code=5,
        )

    _refuse_main_worktree([target], graph)
    info = graph.branches.get(target)
    if not info or not info.worktree:
        stale = _prunable_worktree_path(target)
        if stale is not None:
            add_cmd = shlex.join(["git", "worktree", "add", str(stale), target])
            raise TreeError(
                f"The worktree for '{target}' at {stale} is gone, but git still has a stale "
                f"registration for it. `git tree rebuild` recreates a corrupted worktree in "
                f"place; it can't resurrect a deleted directory.\n"
                f"Recover with:\n"
                f"  git worktree prune\n"
                f"  {add_cmd}",
                code=4,
            )
        raise TreeError(f"Branch '{target}' has no worktree registered.", code=4)

    wt_path = info.worktree

    # Refuse if cwd is inside the target worktree
    try:
        cwd = Path.cwd().resolve()
        wt = wt_path.resolve()
        if cwd.is_relative_to(wt):
            raise TreeError(
                f"Cannot rebuild '{target}': your shell is inside its worktree ({wt_path}).\n"
                f"cd to a different directory first.",
                code=4,
            )
    except (OSError, ValueError):
        pass  # cwd resolution failed; proceed anyway

    force = args.force
    worktree = inspect_removal_target(wt_path, target, force=force)
    mid_rebase = _has_active_rebase_safe(wt_path)
    if mid_rebase and not force:
        raise TreeError(
            f"Branch '{target}' is mid-rebase in {wt_path}. Rebuilding discards it, along with "
            f"every conflict already resolved in it (the branch ref has not moved, so that work "
            f"exists only here).\nFinish it (`git tree continue {shlex.quote(target)}`) or "
            f"`git rebase --abort` there, or re-run with --force.",
            code=4,
        )

    hazards = inspect_worktree_hazards(wt_path, optional_locks=not args.dry_run)
    if hazards.findings and not force:
        raise TreeError(
            f"Cannot rebuild '{target}' at {wt_path}:\n{hazards.description}\n"
            "Save any work first. Pass --force to rebuild anyway.",
            code=4,
        )

    # The branch's committed .gitmodules is the reliable signal: the (possibly corrupted)
    # worktree may be missing files, but the recreated one checks out the branch tip.
    has_submodules = git_ok("cat-file", "-e", f"{_branch_ref(target)}:.gitmodules")
    steps = ["Remove corrupted worktree", "Recreate worktree"]
    if has_submodules:
        steps.append("Initialize submodules")
    print(f"Rebuilding '{target}' at {wt_path}:", file=sys.stderr)
    for i, step in enumerate(steps, 1):
        print(f"  {i}. {step}", file=sys.stderr)
    for notice in format_destruction_notices(
        [(target, wt_path, hazards)],
        [(target, wt_path)] if mid_rebase else [],
    ):
        print(notice, file=sys.stderr)
    print(file=sys.stderr)
    if args.dry_run:
        return
    if not _proceed("Proceed?", yes=args.yes, no_input=args.no_input):
        return

    if not force:
        late = inspect_worktree_hazards(wt_path)
        if late.findings:
            raise TreeError(
                f"Cannot rebuild '{target}' after confirmation:\n{late.description}", code=4
            )
        if _has_active_rebase_safe(wt_path):
            raise TreeError(f"Branch '{target}' has a rebase in progress in {wt_path}.", code=4)
    _force_remove_worktree(worktree)
    if not git_echo_ok("worktree", "add", str(wt_path), target):
        raise TreeError(f"Failed to recreate worktree at {wt_path}.")
    # Rebuild exists to make submodule state healthy, so a failed init is a failed rebuild; don't
    # claim "is healthy" over it.
    if not _init_submodules(wt_path):
        rebuild_cmd = shlex.join(["git", "tree", "rebuild", target])
        raise TreeError(
            f"Recreated the worktree for '{target}' at {wt_path}, but submodule init failed. "
            f"Fix the submodule issue, then re-run `{rebuild_cmd}`.",
        )
    print(f"Rebuilt '{target}': worktree at {wt_path} is healthy.", file=sys.stderr)
