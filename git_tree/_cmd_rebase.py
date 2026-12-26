"""The `rebase` command: reparent a branch onto a new base, then cascade."""

from __future__ import annotations

import shlex
import sys
from typing import TYPE_CHECKING

from git_tree._display import _subtree_lines
from git_tree._engine import (
    _cascade_flags,
    _continue_cmd,
    _propagate_descendants,
    _rebase_branch,
    _resolve_cascade_branch,
    _restore_stash_cmd,
)
from git_tree._errors import TreeError
from git_tree._git import (
    _branch_ref,
    _config_changes,
    _get_fork_commit,
    _get_tree_parent,
    _tree_config_for,
    _would_cycle,
    git,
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
from git_tree._worktree import (
    _foreign_rebase_abort_hint,
    _foreign_rebase_phrase,
    _foreign_rebase_reason,
    _has_active_rebase,
)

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
    "and cascade to descendants. If Git cannot start, the original parent is restored. "
    "A conflict keeps the new parent for `git tree continue <branch>`. "
    "Under --json, returns {branches} (affected branches, "
    "parents first) in both real and --dry-run runs.",
    arguments=arguments,
)
def cmd_rebase(args: argparse.Namespace) -> dict:
    scope = _cascade_flags(no_descendants=args.no_descendants, no_auto_rerere=args.no_auto_rerere)
    branch = _resolve_cascade_branch(args.branch, scope)
    target: str = args.target
    graph = discover()
    warn_graph_diagnostics(graph)

    old_parent = graph.parent_of.get(branch) or _get_tree_parent(branch)
    if not old_parent:
        raise TreeError(f"Branch '{branch}' has no tree-parent-branch configured.", code=5)

    if not local_branch_exists(old_parent):
        raise TreeError(f"Old parent '{old_parent}' does not exist.", code=4)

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
    resume_cmd = _continue_cmd(branch, scope)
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
    commit_count = int(git("rev-list", "--count", f"{fork_point}..{_branch_ref(branch)}"))

    descendants = graph.downstream_from(branch)

    siblings = [b for b, p in graph.parent_of.items() if p == old_parent and b != branch]

    if not info or not info.worktree:
        raise TreeError(
            f"Branch '{branch}' needs a worktree: git worktree add <path> {shlex.quote(branch)}",
            code=4,
        )
    if _has_active_rebase(info.worktree):
        if (reason := _foreign_rebase_reason(info.worktree, old_parent)) is not None:
            phrase = _foreign_rebase_phrase(reason, old_parent)
            abort_hint = _foreign_rebase_abort_hint(info.worktree)
            raise TreeError(
                f"Branch '{branch}' is mid-rebase in {info.worktree}: "
                f"{phrase} (git-tree did not start it). "
                f"{abort_hint[:1].upper()}{abort_hint[1:]} first.",
                code=4,
                branches=[branch],
            )
        raise TreeError(
            f"Branch '{branch}' is mid-rebase in {info.worktree}. "
            f"Resolve the conflicts and `git add` them, then run: {shlex.join(resume_cmd)}",
            code=4,
            branches=[branch],
        )

    if stopped := _mid_rebase_branches(descendants, graph):
        lines = [f"Rebasing '{branch}' would invalidate a rebase already in progress below it:"]
        for d, wt in stopped:
            parent = graph.parent_of.get(d)
            if (reason := _foreign_rebase_reason(wt, parent)) is not None:
                phrase = _foreign_rebase_phrase(reason, parent)
                abort_hint = _foreign_rebase_abort_hint(wt)
                fix = f"not started by git-tree ({phrase}): {abort_hint} there"
            else:
                fix = f"finish it with: {shlex.join(_continue_cmd(d, scope))}"
            lines.append(f"  '{d}'  (in: {wt}) {fix}")
        lines.append(f"\nThen re-run: {shlex.join(retry)}")
        raise TreeError("\n".join(lines), code=4, branches=[d for d, _ in stopped])

    _require_healthy_submodules([branch], graph)
    _require_clean_state([branch], graph, retry)
    if descendants and not args.no_descendants:
        _require_ready(descendants, graph, retry)
    if not args.allow_stale_fork:
        branches_to_check = [] if args.fork is not None else [branch]
        if not args.no_descendants:
            branches_to_check += descendants
        _require_fresh_forks(
            branches_to_check,
            graph,
            dry_run=args.dry_run,
            rebase_onto=(branch, target),
            rebase_flags=flags,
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
    if not _proceed("Proceed?", yes=args.yes, no_input=args.no_input):
        return {"branches": []}

    auto_rerere = not args.no_auto_rerere

    old_root = root_of(graph, branch)
    new_root = root_of(graph, target)
    before = git("rev-parse", "HEAD", cwd=info.worktree)
    with _config_changes() as config:
        config.set_parent(_tree_config_for(branch).name, target)
        config.carry_remote_to_root(old_root, new_root)
        try:
            r = _rebase_branch(
                branch, target, fork_point, info, auto_rerere=auto_rerere, resume_cmd=resume_cmd
            )
        except BaseException:
            if (
                _has_active_rebase(info.worktree)
                or git("rev-parse", "HEAD", cwd=info.worktree) != before
            ):
                config.keep()
            raise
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
