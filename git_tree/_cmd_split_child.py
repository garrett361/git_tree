"""The `split-child` command: rewind current branch and move later commits to a new child."""

from __future__ import annotations

import shlex
import sys
from typing import TYPE_CHECKING

from git_tree._errors import TreeError
from git_tree._git import (
    _config_changes,
    _tree_config,
    current_branch,
    git,
    git_echo_ok,
    git_lines,
    git_ok,
    git_path,
)
from git_tree._guards import _require_initialized_submodules
from git_tree._prompt import _proceed
from git_tree._registry import subcommand
from git_tree._split import (
    SplitTarget,
    add_split_arguments,
    add_split_worktree,
    prepare_split,
    prompt_branch_name,
    worktree_choice,
)
from git_tree._worktree import _pending_sequencer_op, _worktree_status

if TYPE_CHECKING:
    import argparse
    from pathlib import Path


def _require_clean_worktree(top: Path, branch: str, *, optional_locks: bool = True) -> None:
    """Refuse tracked uncommitted changes or an in-progress sequencer operation in `top`."""
    st = _worktree_status(top, optional_locks=optional_locks)
    if st.staged or st.modified or st.conflicted:
        raise TreeError(
            f"Branch '{branch}' has uncommitted changes. split-child rewinds to the split "
            f"commit. Commit or stash them first.",
            code=4,
        )
    if (op := _pending_sequencer_op(top)) is not None:
        raise TreeError(
            f"Branch '{branch}' has a {op} in progress in {top}. The rewind would "
            f"discard it. Finish or abort it first.",
            code=4,
        )


def _require_unchanged_target(target: SplitTarget) -> None:
    """Refuse to rewind if the worktree switched branches or HEAD moved during prompts."""
    branch = current_branch()
    if branch != target.branch:
        raise TreeError(
            f"Worktree switched from '{target.branch}' to '{branch}' during prompts. "
            f"Aborting rewind.",
            code=4,
        )
    if git("rev-parse", "HEAD") != target.head:
        raise TreeError(
            f"Branch '{target.branch}' moved during prompts. Re-run split-child.",
            code=4,
        )


def _require_rewind_ready(top: Path, target: SplitTarget, *, optional_locks: bool = True) -> None:
    """Verify branch identity, HEAD, submodule health, and cleanliness before rewinding."""
    _require_unchanged_target(target)
    _require_initialized_submodules(top, target.commit_hash, target.branch)
    _require_clean_worktree(top, target.branch, optional_locks=optional_locks)


def arguments(p: argparse.ArgumentParser) -> None:
    """Register CLI flags for `split-child`."""
    add_split_arguments(p)
    p.add_argument("--dry-run", action="store_true", help="Show what would be done")
    p.add_argument("-y", "--yes", action="store_true", help="Skip the confirmation prompt")


@subcommand(
    "split-child",
    "Rewind current branch and move later commits to a new child",
    description="Rewind the current branch to the split commit with git reset --hard, move its "
    "later commits onto a new child branch, and reparent any existing children onto the new "
    "branch.",
    arguments=arguments,
)
def cmd_split_child(args: argparse.Namespace) -> None:
    """Keep early commits on the current branch and peel later commits onto a new child."""
    target = prepare_split(
        args, select_header=lambda branch: f"Select the last commit to keep on '{branch}'"
    )
    top = git_path("--show-toplevel")
    _require_initialized_submodules(top, target.commit_hash, target.branch)

    new_name = prompt_branch_name(args, "New child branch name: ")
    _require_clean_worktree(top, target.branch, optional_locks=not args.dry_run)
    worktree_path = worktree_choice(args, new_name)
    _require_rewind_ready(top, target, optional_locks=not args.dry_run)

    old_head = target.head
    children = {b: edge.name for b, edge in _tree_config().items() if edge.parent == target.branch}

    upstream = git("rev-parse", "--verify", "--quiet", "@{upstream}", check=False)
    if upstream and not git_ok("merge-base", "--is-ancestor", upstream, target.commit_hash):
        print(
            f"Warning: '{target.branch}' is pushed; rewinding past its upstream. The remote will "
            f"diverge until your next `git tree push`.",
            file=sys.stderr,
        )

    kept_range = (
        f"{target.old_fork}..{target.commit_hash}"
        if target.old_fork is not None
        else target.commit_hash
    )
    kept_count = len(git_lines("log", "--oneline", kept_range))
    moved_count = len(git_lines("log", "--oneline", f"{target.commit_hash}..{old_head}"))

    print(
        f"Rewinding '{target.branch}' to {target.commit_hash[:12]} (git reset --hard):",
        file=sys.stderr,
    )
    print(
        f"  '{target.branch}' ({kept_count} commits) → keeps the work up to the split",
        file=sys.stderr,
    )
    print(f"  '{new_name}' ({moved_count} commits) → new child branch", file=sys.stderr)
    if children:
        names = ", ".join(f"'{c}'" for c in children)
        print(f"  Reparent onto '{new_name}': {names}", file=sys.stderr)
    if worktree_path:
        print(f"  Worktree for '{new_name}': {worktree_path}", file=sys.stderr)

    if args.dry_run:
        return

    if not _proceed(
        f"Rewind '{target.branch}' to the split commit (git reset --hard) and move its "
        f"{moved_count} later commit(s) onto '{new_name}'?",
        yes=args.yes,
        no_input=args.no_input,
    ):
        return

    _require_rewind_ready(top, target)

    with _config_changes() as config:
        config.set_edge(new_name, target.branch, target.commit_hash)
        for name in children.values():
            config.set_parent(name, new_name)
        if not git_echo_ok("branch", new_name, old_head):
            raise TreeError(f"Could not create branch '{new_name}' (see output above).")
        if not git_echo_ok("reset", "--hard", target.commit_hash):
            prefix = shlex.join(["git", "-C", str(top)])
            raise TreeError(
                f"Failed to rewind '{target.branch}' to {target.commit_hash} (see output above). "
                f"'{new_name}' was created at the old tip. The reset may have partially applied. "
                f"To undo both:\n"
                f"  {prefix} reset --hard --no-recurse-submodules {shlex.quote(old_head)}\n"
                f"  {prefix} branch -D {shlex.quote(new_name)}"
            )

    add_split_worktree(worktree_path, new_name, init_submodules=not args.no_submodule_init)

    print("Split complete:", file=sys.stderr)
    print(
        f"  '{target.branch}' ({kept_count} commits) → keeps the work up to the split",
        file=sys.stderr,
    )
    print(f"  '{new_name}' ({moved_count} commits) → new child branch", file=sys.stderr)
    if children:
        names = ", ".join(f"'{c}'" for c in children)
        print(f"  Reparented onto '{new_name}': {names}", file=sys.stderr)
