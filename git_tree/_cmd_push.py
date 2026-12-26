"""The `push` command: push a branch and its descendants to the tree's remote."""

from __future__ import annotations

import shlex
import sys
from typing import TYPE_CHECKING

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

    stale: set[str] = set()
    ahead: dict[str, int] = {}
    new_roots: set[str] = set()

    for b in push_set:
        branch_ref = _branch_ref(b)
        parent = graph.parent_of.get(b)
        if parent and b != branch:
            merge_base = git("merge-base", _branch_ref(parent), branch_ref)
            parent_tip = git("rev-parse", _branch_ref(parent))
            if merge_base != parent_tip:
                stale.add(b)
                continue

        remote_ref = f"refs/remotes/{root_remote}/{b}"
        if git_ok("rev-parse", "--verify", remote_ref):
            ahead[b] = len(git_lines("rev-list", f"{remote_ref}..{branch_ref}"))
        elif parent:
            base = git("merge-base", _branch_ref(parent), branch_ref)
            ahead[b] = len(git_lines("rev-list", f"{base}..{branch_ref}"))
        else:
            # Never-pushed root: no remote ref and no parent to count against, so an
            # "ahead" number is meaningless (merge-base(b, b) is b -> a bogus 0). It's new.
            new_roots.add(b)

    pushable = [b for b in push_set if b not in stale]

    # A branch whose ancestor in this run is stale can't be pushed — its base
    # wouldn't be on the remote. Propagate that through descendants (push_set is
    # topological, parents before children) for an accurate preview.
    blocked = set(stale)
    for b in pushable:
        if graph.parent_of.get(b) in blocked:
            blocked.add(b)

    to_push = [b for b in push_set if b not in blocked]
    skipped = [
        {"branch": b, "reason": "stale" if b in stale else "ancestor_not_pushed"}
        for b in push_set
        if b in blocked
    ]

    print(f"Pushing to {root_remote} (--force-with-lease):", file=sys.stderr)
    for b in push_set:
        if b in stale:
            print(f"  '{b}'  (stale - run propagate first)", file=sys.stderr)
        elif b in blocked:
            print(f"  '{b}'  (skipped - ancestor not pushed)", file=sys.stderr)
        elif b in new_roots:
            print(f"  '{b}'  (new)", file=sys.stderr)
        else:
            print(f"  '{b}'  [{ahead.get(b, 0)} ahead]", file=sys.stderr)
    print(file=sys.stderr)

    if args.dry_run:
        return {"branches": to_push, "skipped": skipped}
    if not _proceed(args, "Proceed?"):
        return {"branches": [], "skipped": []}

    results: list[tuple[str, str]] = []
    failed: list[str] = []
    lease_rejected = False
    for b in pushable:
        # Skip if an ancestor in this run is stale or its push failed. Re-add b so
        # the block cascades to its own descendants later in the loop.
        if graph.parent_of.get(b) in blocked:
            results.append((b, "skipped (ancestor not pushed)"))
            blocked.add(b)
            continue

        res = git_echo("push", "--force-with-lease", "-u", root_remote, _branch_ref(b))
        if res.returncode == 0:
            results.append((b, "ok"))
        else:
            blocked.add(b)
            failed.append(b)
            if "stale info" in (res.stderr or ""):
                lease_rejected = True  # the lease caught a remote that moved under us
            results.append((b, "FAILED"))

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
