"""The `push` command: push a branch and its descendants to the tree's remote."""

from __future__ import annotations

import shlex
import sys
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, assert_never

from git_tree._errors import ErrorKind, TreeError
from git_tree._git import (
    _branch_ref,
    current_branch,
    git,
    git_echo,
    git_lines,
    git_ok,
    local_branch_exists,
)
from git_tree._graph import _root_remote, discover, warn_graph_diagnostics
from git_tree._guards import _require_common_history, _require_worktrees
from git_tree._prompt import _proceed
from git_tree._registry import subcommand
from git_tree._render import _set_completer

if TYPE_CHECKING:
    import argparse
    from collections.abc import Sequence

    from git_tree._graph import Graph


class PushAction(StrEnum):
    PUSH = "push"
    NEW = "new"
    STALE = "stale"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class PushFacts:
    branch: str
    parent: str | None = None
    parent_tip: str | None = None
    merge_base: str | None = None
    has_remote_ref: bool = False
    ahead: int | None = None


@dataclass(frozen=True)
class PushPlanItem:
    branch: str
    action: PushAction
    ahead: int | None = None


def plan_push(facts: Sequence[PushFacts]) -> list[PushPlanItem]:
    """Decide each branch's push action from gathered git facts in topological order."""
    in_scope = {f.branch for f in facts}
    blocked: set[str] = set()
    plan: list[PushPlanItem] = []
    for f in facts:
        parent_in_scope = f.parent is not None and f.parent in in_scope
        if parent_in_scope and (f.merge_base is None or f.merge_base != f.parent_tip):
            blocked.add(f.branch)
            plan.append(PushPlanItem(f.branch, PushAction.STALE))
        elif f.parent in blocked:
            blocked.add(f.branch)
            plan.append(PushPlanItem(f.branch, PushAction.BLOCKED))
        elif not f.has_remote_ref and f.parent is None:
            # Never-pushed root: no remote ref and no parent to count against, so an
            # "ahead" number is meaningless (merge-base(b, b) is b -> a bogus 0). It's new.
            plan.append(PushPlanItem(f.branch, PushAction.NEW))
        else:
            plan.append(PushPlanItem(f.branch, PushAction.PUSH, ahead=f.ahead or 0))
    return plan


def _gather_push_facts(push_set: Sequence[str], graph: Graph, root_remote: str) -> list[PushFacts]:
    """Gather parent tips, merge-bases, remote refs, and ahead counts for `push_set`."""
    in_scope = set(push_set)
    facts: list[PushFacts] = []
    for b in push_set:
        branch_ref = _branch_ref(b)
        parent = graph.parent_of.get(b)
        parent_tip: str | None = None
        merge_base: str | None = None
        if parent and parent in in_scope:
            merge_base = git("merge-base", _branch_ref(parent), branch_ref)
            parent_tip = git("rev-parse", _branch_ref(parent))
            if merge_base != parent_tip:
                facts.append(PushFacts(b, parent, parent_tip, merge_base))
                continue

        remote_ref = f"refs/remotes/{root_remote}/{b}"
        has_remote = git_ok("rev-parse", "--verify", remote_ref)
        if has_remote:
            ahead: int | None = len(git_lines("rev-list", f"{remote_ref}..{branch_ref}"))
        elif parent:
            if merge_base is None:
                merge_base = git("merge-base", _branch_ref(parent), branch_ref)
            ahead = len(git_lines("rev-list", f"{merge_base}..{branch_ref}"))
        else:
            ahead = None
        facts.append(PushFacts(b, parent, parent_tip, merge_base, has_remote, ahead))
    return facts


def arguments(p: argparse.ArgumentParser) -> None:
    _set_completer(
        p.add_argument("branch", nargs="?", help="Branch to push from (default: current)"),
        "git_heads",
    )
    p.add_argument("--dry-run", action="store_true", help="Show what would be done")
    p.add_argument("-y", "--yes", action="store_true", help="Skip the confirmation prompt")


@subcommand(
    "push",
    "Push a branch + descendants",
    description="Force-push (--force-with-lease) a branch and its descendants to the tree's "
    "single remote in topological order. Under --json, returns {branches, skipped: [{branch, "
    "reason}]} (branches pushed parents first; reason in stale or ancestor_not_pushed) in both "
    "real and --dry-run runs.",
    arguments=arguments,
)
def cmd_push(args: argparse.Namespace) -> dict:
    if args.branch is not None:
        branch = args.branch
        # Naming a branch that doesn't exist would otherwise surface as "not a tree-branch",
        # which reads as a tree problem rather than the typo it is.
        if not local_branch_exists(branch):
            raise TreeError(f"No such branch: '{branch}'.", code=4)
    else:
        branch = current_branch()
    graph = discover()
    warn_graph_diagnostics(graph)

    # Hard-error (unlike cmd_log's benign exit) so a stray `git tree push` on a plain
    # branch like `main` can never force-push it to the branch's own `branch.remote`.
    if branch not in graph.parent_of and branch not in graph.children_of:
        raise TreeError(
            f"Branch '{branch}' is not a tree-branch." if args.branch else "Not on a tree-branch.",
            code=5,
        )

    descendants = graph.downstream_from(branch)
    push_set = [branch] + descendants
    _require_worktrees([b for b in push_set if b in graph.branches], graph)

    # One remote per tree, defined on the root; every branch pushes there.
    root, root_remote = _root_remote(graph, branch)
    if not root_remote:
        remotes = git_lines("remote")
        config = ["git", "config", f"branch.{root}.remote"]
        remedy = [*config, remotes[0]] if len(remotes) == 1 else None
        fix = shlex.join(remedy) if remedy else f"{shlex.join(config)} <remote>"
        raise TreeError(
            f"Root tree-branch '{root}' has no remote configured (set it with `{fix}`).",
            code=4,
            remedy=None if args.dry_run else remedy,
        )

    # Note: intentionally do NOT fetch here. `--force-with-lease` (no explicit
    # expected ref) compares the remote against the remote-tracking ref; fetching
    # first would advance that ref to a teammate's commit and let the force-push
    # silently clobber it. The un-fetched ref reflects our last known state and is
    # exactly what makes the lease reject a clobber.

    _require_common_history([(b, p) for b in push_set if (p := graph.parent_of.get(b))])

    plan = plan_push(_gather_push_facts(push_set, graph, root_remote))

    to_push: list[str] = []
    skipped: list[dict[str, str]] = []
    print(f"Pushing to {root_remote} (--force-with-lease):", file=sys.stderr)
    for item in plan:
        match item.action:
            case PushAction.STALE:
                skipped.append({"branch": item.branch, "reason": "stale"})
                print(f"  '{item.branch}'  (stale - run propagate first)", file=sys.stderr)
            case PushAction.BLOCKED:
                skipped.append({"branch": item.branch, "reason": "ancestor_not_pushed"})
                print(f"  '{item.branch}'  (skipped - ancestor not pushed)", file=sys.stderr)
            case PushAction.NEW:
                to_push.append(item.branch)
                print(f"  '{item.branch}'  (new)", file=sys.stderr)
            case PushAction.PUSH:
                to_push.append(item.branch)
                print(f"  '{item.branch}'  [{item.ahead} ahead]", file=sys.stderr)
            case _:
                assert_never(item.action)
    print(file=sys.stderr)

    if args.dry_run:
        return {"branches": to_push, "skipped": skipped}
    if not _proceed("Proceed?", yes=args.yes, no_input=args.no_input):
        return {"branches": [], "skipped": []}

    results: list[tuple[str, str]] = []
    failed: list[str] = []
    failed_blocked: set[str] = set()
    lease_rejected = False
    for item in plan:
        match item.action:
            case PushAction.STALE:
                continue
            case PushAction.BLOCKED:
                results.append((item.branch, "skipped (ancestor not pushed)"))
            case PushAction.PUSH | PushAction.NEW:
                # Skip if an ancestor's push failed. Re-add branch so
                # the block cascades to its own descendants later in the loop.
                if graph.parent_of.get(item.branch) in failed_blocked:
                    results.append((item.branch, "skipped (ancestor not pushed)"))
                    failed_blocked.add(item.branch)
                    continue
                res = git_echo(
                    "push", "--force-with-lease", "-u", root_remote, _branch_ref(item.branch)
                )
                if res.returncode == 0:
                    results.append((item.branch, "ok"))
                else:
                    failed_blocked.add(item.branch)
                    failed.append(item.branch)
                    if "stale info" in (res.stderr or ""):
                        lease_rejected = True  # the lease caught a remote that moved under us
                    results.append((item.branch, "FAILED"))
            case _:
                assert_never(item.action)

    print(file=sys.stderr)
    print("Results:", file=sys.stderr)
    for name, status in results:
        print(f"  '{name}': {status}", file=sys.stderr)

    if failed:
        hint = (
            " The remote moved and git rejected the lease. Fetch and inspect every branch "
            "you plan to push. Reconcile changes by rebasing or merging before retrying. "
            "Fetching advances the lease, so a blind retry can overwrite remote commits."
            if lease_rejected
            else ""
        )
        names = ", ".join(f"'{b}'" for b in failed)
        raise TreeError(
            f"Push failed for {names}.{hint}",
            code=4 if lease_rejected else 1,
            kind=ErrorKind.LEASE_REJECTED if lease_rejected else None,
            branches=failed,
        )

    return {"branches": to_push, "skipped": skipped}
