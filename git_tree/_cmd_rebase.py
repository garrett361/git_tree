"""The `rebase` command: reparent a branch onto a new base, then cascade."""

from __future__ import annotations

import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from git_tree._display import _subtree_lines
from git_tree._engine import (
    _cascade_flags,
    _propagate_descendants,
    _rebase_branch,
    _restore_stash_cmd,
)
from git_tree._errors import TreeError
from git_tree._git import (
    _active_rebase_branch,
    _carry_remote_to_root,
    _get_fork_commit,
    _get_tree_parent,
    _has_active_rebase,
    _is_git_tree_rebase,
    _would_cycle,
    current_branch,
    git,
    git_lines,
    git_ok,
    local_branch_exists,
)
from git_tree._graph import _resolve_fork_arg, discover, root_of, warn_graph_diagnostics
from git_tree._guards import (
    _mid_rebase_branches,
    _require_clean_state,
    _require_common_history,
    _require_fresh_forks,
    _require_healthy_submodules,
    _require_ready,
)
from git_tree._prompt import _proceed
from git_tree._registry import subcommand
from git_tree._render import _set_completer

if TYPE_CHECKING:
    import argparse


def arguments(p: argparse.ArgumentParser) -> None:
    _set_completer(p.add_argument("target", help="Local branch to rebase onto"), "git_heads")
    _set_completer(
        p.add_argument("branch", nargs="?", help="Branch to rebase (default: current)"),
        "git_heads",
    )
    p.add_argument("--dry-run", action="store_true", help="Show what would be done")
    p.add_argument("--no-auto-rerere", action="store_true", help="Disable auto-continue via rerere")
    p.add_argument(
        "--no-descendants",
        action="store_true",
        help="Rebase only branch, without cascading to its descendants",
    )
    p.add_argument(
        "--fork",
        metavar="COMMIT",
        help="Replay only branch's commits after COMMIT (an ancestor of branch), skipping "
        "stale-fork checks for branch (descendants are still checked)",
    )
    p.add_argument(
        "--allow-stale-fork",
        action="store_true",
        help="Skip the check that refuses to replay a branch from a stale fork",
    )
    p.add_argument("-y", "--yes", action="store_true", help="Skip the confirmation prompt")


@subcommand(
    "rebase",
    "Rebase a branch + descendants onto new base",
    description="Reparent a branch onto a local target branch, replay its own commits there, "
    "and cascade to descendants. Reparenting is recorded before rebasing so a conflict resumes "
    "via `git tree propagate <branch>`. Under --json, returns {branches} (affected branches, "
    "parents first) in both real and --dry-run runs.",
    arguments=arguments,
)
def cmd_rebase(args: argparse.Namespace) -> dict:
    scope = _cascade_flags(no_descendants=args.no_descendants, no_auto_rerere=args.no_auto_rerere)
    if args.branch is not None:
        branch = args.branch
        # Naming a branch that doesn't exist would otherwise surface as "no tree-parent-branch
        # configured", which reads as a tree problem rather than the typo it is.
        if not local_branch_exists(branch):
            raise TreeError(f"No such branch: '{branch}'.", code=4)
    else:
        try:
            branch = current_branch()
        except TreeError:
            # A detached HEAD here usually means a prior `git tree rebase` conflicted and left this
            # worktree mid-rebase. Rebase is never the resume verb, so point at the propagate that
            # is (naming the stuck branch). `git_ok` guards the non-repo case so we don't mask it.
            cwd = Path.cwd()
            if git_ok("rev-parse", "--git-dir", cwd=cwd) and _has_active_rebase(cwd):
                stuck = _active_rebase_branch(cwd)
                hint = "git tree propagate <branch>"
                if stuck:
                    hint = shlex.join(["git", "tree", "propagate", stuck, *scope])
                raise TreeError(
                    "This worktree is mid-rebase from an earlier `git tree rebase`. Resolve the "
                    f"conflicts and `git add`, then resume with: {hint}",
                    code=4,
                ) from None
            raise
    target: str = args.target
    graph = discover()
    warn_graph_diagnostics(graph)

    old_parent = graph.parent_of.get(branch) or _get_tree_parent(branch)
    if not old_parent:
        raise TreeError(f"Branch '{branch}' has no tree-parent-branch configured.", code=5)

    if not local_branch_exists(old_parent):
        raise TreeError(f"Old parent '{old_parent}' does not exist.", code=4)

    # The target becomes branch's tree-parent, and tree-parents are always local branches
    # (discover() flags any non-branch parent as orphaned). Reject a tag/commit/remote-tracking
    # ref up front rather than writing an edge the next discover() would break.
    if not local_branch_exists(target):
        raise TreeError(
            f"Rebase target '{target}' is not a local branch; git-tree can only reparent onto "
            f"a local branch. Create it first, or pick an existing branch.",
            code=4,
        )

    if target == branch:
        raise TreeError(f"Cannot rebase '{branch}' onto itself.", code=4)
    if _would_cycle(branch, target):
        raise TreeError(
            f"Cannot rebase '{branch}' onto '{target}': '{target}' descends from '{branch}' "
            f"in the tree (would create a cycle).",
            code=4,
        )

    _require_common_history([(branch, old_parent)])
    info = graph.branches.get(branch)
    fork_point = (
        _resolve_fork_arg(branch, args.fork)
        if args.fork is not None
        else _get_fork_commit(branch, old_parent, info.fork_commit if info else None)
    )
    resume_cmd = ["git", "tree", "propagate", branch, *scope]
    flags = scope.copy()
    if args.fork is not None:
        flags.extend(["--fork", fork_point])
    if args.allow_stale_fork:
        flags.append("--allow-stale-fork")
    if args.dry_run:
        flags.append("--dry-run")
    if args.yes:
        flags.append("-y")
    retry = ["git", "tree", "rebase", target, branch, *flags]
    commit_count = len(git_lines("rev-list", f"{fork_point}..{branch}"))

    descendants = graph.downstream_from(branch)

    siblings = [b for b, p in graph.parent_of.items() if p == old_parent and b != branch]

    if not info or not info.worktree:
        raise TreeError(
            f"Branch '{branch}' needs a worktree: git worktree add <path> {shlex.quote(branch)}",
            code=4,
        )
    # Naming a branch reaches a state the current-branch form cannot: a mid-rebase worktree has a
    # detached HEAD, so `current_branch()` fails there and the hint above fires instead. Reached by
    # name, the reparent below would commit and the rebase would then drive the in-progress rebase
    # to completion, `--skip`ping past the very commits being replayed. `_require_clean_state` does
    # not cover this: it admits a resolved git-tree mid-rebase as a resume point, by design.
    if _has_active_rebase(info.worktree):
        # Same predicate the cascade uses, so the advice below cannot send the user to a
        # `propagate` that then refuses this very worktree as foreign.
        ours = _is_git_tree_rebase(info.worktree, old_parent)
        fix = (
            f"Resolve the conflicts and `git add` them, then run: {shlex.join(resume_cmd)}"
            if ours
            else "Finish it or `git rebase --abort` first."
        )
        raise TreeError(
            f"Branch '{branch}' is mid-rebase in {info.worktree}. {fix}",
            code=4,
        )

    # Rewriting `branch` invalidates any rebase in progress below it: its base is about to stop
    # being an ancestor of its parent, so the cascade would reach it and refuse it as a rebase
    # git-tree did not start, with no way back to this state. `_require_ready` below admits such a
    # rebase as a resume point, which is right for `propagate` and wrong here, so refuse while it
    # can still be finished, and before the reparent write.
    if stopped := _mid_rebase_branches(descendants, graph):
        lines = [f"Rebasing '{branch}' would invalidate a rebase already in progress below it:"]
        for d, wt in stopped:
            fix = (
                f"finish it with: {shlex.join(['git', 'tree', 'propagate', d, *scope])}"
                if _is_git_tree_rebase(wt, graph.parent_of.get(d))
                else "not started by git-tree: finish it or `git rebase --abort` there"
            )
            lines.append(f"  '{d}'  (in: {wt}) {fix}")
        lines.append(f"\nThen re-run: {shlex.join(retry)}")
        raise TreeError("\n".join(lines), code=4, branches=[d for d, _ in stopped])

    _require_healthy_submodules([branch], graph)
    _require_clean_state([branch], graph, retry)
    if descendants and not args.no_descendants:
        _require_ready(descendants, graph, retry)
    if not args.allow_stale_fork:
        # An explicit --fork is the user's answer for branch itself, so only descendants remain.
        checked = [] if args.fork is not None else [branch]
        if not args.no_descendants:
            checked += descendants
        _require_fresh_forks(
            checked, graph, dry_run=args.dry_run, rebase_onto=(branch, target), rebase_flags=flags
        )

    print(f"Rebasing onto '{target}':", file=sys.stderr)
    print(f"  '{branch}'  [{commit_count} commits]  (old parent: '{old_parent}')", file=sys.stderr)

    if descendants:
        print(file=sys.stderr)
        if args.no_descendants:
            print("Will NOT propagate to (--no-descendants):", file=sys.stderr)
        else:
            print("Will propagate to:", file=sys.stderr)
        for line in _subtree_lines(graph, branch):
            print(f"  {line}", file=sys.stderr)

    if siblings:
        print(file=sys.stderr)
        print(
            f"Warning: these branches also have '{old_parent}' as parent (will NOT be updated):",
            file=sys.stderr,
        )
        for s in siblings:
            print(f"  '{s}'", file=sys.stderr)

    affected = [branch] if args.no_descendants else [branch, *descendants]

    print(file=sys.stderr)
    if args.dry_run:
        return {"branches": affected}
    if not _proceed(args, "Proceed?"):
        return {"branches": []}

    auto_rerere = not args.no_auto_rerere

    # Reparent + carry the remote BEFORE the rebase so a conflict leaves config pointing at
    # the intended new parent. That makes a conflict resumable the same way any propagate conflict
    # is: `git tree propagate <branch>` (the reparent is already committed, so propagate finishes
    # branch's own rebase onto target, then cascades to descendants).
    # Reparenting onto an out-of-tree target re-roots branch's tree; both roots come from the
    # pre-rebase in-memory graph, which the config write doesn't perturb.
    git("config", f"branch.{branch}.tree-parent-branch", target)
    _carry_remote_to_root(root_of(graph, branch), root_of(graph, target))
    r = _rebase_branch(
        branch, target, fork_point, info, auto_rerere=auto_rerere, resume_cmd=resume_cmd
    )
    if r.unpopped_stash:
        print(
            f"Warning: could not pop worktree stash; your changes are still in it. Restore them "
            f"with: {_restore_stash_cmd(info.worktree, r.unpopped_stash)}",
            file=sys.stderr,
        )
    print(f"Rebased '{branch}' onto '{target}'", file=sys.stderr)

    if descendants and not args.no_descendants:
        print(file=sys.stderr)
        print("Cascading to descendants...", file=sys.stderr)
        _propagate_descendants(branch, graph, auto_rerere=auto_rerere, resume_cmd=resume_cmd)
    return {"branches": affected}
