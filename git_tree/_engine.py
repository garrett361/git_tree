"""The cascade engine: replaying a branch onto its parent and driving conflicts."""

from __future__ import annotations

import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from git_tree._errors import ConflictError, ErrorKind, TreeError
from git_tree._git import (
    _branch_ref,
    _get_fork_commit,
    _set_fork_commit,
    current_branch,
    git,
    git_echo,
    git_echo_ok,
    git_nul,
    git_ok,
)
from git_tree._graph import _effective_parent_of
from git_tree._worktree import (
    _active_rebase_branch,
    _active_rebase_onto,
    _foreign_rebase_abort_hint,
    _foreign_rebase_phrase,
    _foreign_rebase_reason,
    _has_active_rebase,
    _has_unmerged,
    _stash_push_if_created,
    _worktree_status,
)

if TYPE_CHECKING:
    from git_tree._graph import BranchInfo, Graph

# [empty-patch handling]
#
# git rebase --onto can exit non-zero without producing merge conflicts.
# Two distinct cases:
#
# 1. No rebase started (REBASE_HEAD absent): git determined there was nothing
#    to replay and exited. The branch ref may already be updated. Return "ok".
#
# 2. Rebase started but stopped on an empty patch (REBASE_HEAD present, no
#    unmerged files): a commit's changes are already in the target, so git
#    halted waiting for `--skip`. Loop --skip until done or a real conflict
#    appears (a multi-commit branch can hit several empty patches in a row).
#    Note: git's default merge backend (>= 2.34) auto-drops empty commits, so
#    this halt happens only under the legacy apply backend or older git. It is
#    kept defensively because git-tree pins no rebase backend and inherits the
#    user's git config; do not prune it as dead without also dropping that
#    support (verified unreachable on git 2.39's default backend).


def _replay_is_empty(cwd: Path) -> bool:
    """Whether the stopped replay produced nothing: index == HEAD and worktree == index.

    This is the precondition for `--skip`, which hard-resets. "No unmerged entries" is not the
    same thing: a resolution the user staged, or an unrelated tracked edit, also leaves no
    unmerged entries, and skipping there destroys it. Untracked files are deliberately not
    consulted, since `--skip` does not touch them. Any non-zero exit, git failing included,
    means "do not skip".
    """
    return git_ok("diff", "--quiet", "HEAD", cwd=cwd)


def _skip_empty_commits(
    cwd: Path, branch: str, stash: str | None, resume_cmd: list[str]
) -> str | None:
    """Loop --skip until rebase finishes or a real conflict appears. Returns None if
    a real conflict was hit (rebase left in progress for the user to resolve).

    Never aborts: a `--skip` that lands on a conflicting next commit is normal, so
    leave the rebase resumable rather than discarding it. Refuses outright if the stop is not
    an empty replay, since skipping would then throw work away.
    """
    while _has_active_rebase(cwd):
        if _has_unmerged(cwd):
            return None  # real conflict; leave rebase in progress
        if not _replay_is_empty(cwd):
            _refuse_unfinished_replay(branch, cwd, stash, resume_cmd)
        if not git_echo_ok("rebase", "--skip", cwd=cwd):
            return None  # --skip surfaced a conflict / can't proceed; hand to user
    return "ok (skipped empty)"


def _rerere_args(auto_rerere: bool) -> list[str]:
    """`-c rerere.enabled=...` so git-tree drives rerere by its own flag rather than the user's
    global git config. Auto-replaying a resolution across the cascade needs rerere on: the run
    where the user resolves the conflict records it, later branches with the same conflict reuse
    it. `--no-auto-rerere` turns it off."""
    return ["-c", f"rerere.enabled={'true' if auto_rerere else 'false'}"]


def _restore_stash_cmd(cwd: Path, stash: str) -> str:
    return f"cd {shlex.quote(str(cwd))} && git stash apply {shlex.quote(stash)}"


def _rebase_onto(
    child: str,
    parent: str,
    fork_point: str,
    cwd: Path,
    auto_rerere: bool,
    stash: str | None,
    resume_cmd: list[str],
) -> str:
    """Attempt rebase of child onto parent in its worktree. Returns status or exits on conflict."""
    head_before = git("rev-parse", "HEAD", cwd=cwd)
    rr = _rerere_args(auto_rerere)
    # -c rebase.updateRefs=false: with the user's rebase.updateRefs on, a rebase also relocates
    # any *other* local branch sitting on a commit in the replayed range. git-tree moves refs only
    # through its own propagate, so it opts out and touches just the branch it is rebasing.
    # autoSquash/rebaseMerges are opted out for a second reason: they put non-`pick` verbs
    # (`fixup`, `label`, `merge`) in the todo, which is how `_is_interactive_rebase` recognises a
    # rebase as the user's. Inheriting them would make git-tree refuse to resume its own cascade.
    result = git_echo(
        "-c",
        "rebase.updateRefs=false",
        "-c",
        "rebase.autoSquash=false",
        "-c",
        "rebase.rebaseMerges=false",
        *rr,
        "rebase",
        "--no-reapply-cherry-picks",
        "--onto",
        _branch_ref(parent),
        fork_point,
        cwd=cwd,
    )

    if result.returncode == 0:
        return "ok"

    if not _has_active_rebase(cwd):
        # Non-zero exit, no rebase left in progress. Confirm success positively:
        # the ref must have moved. Otherwise it's a real failure (bad ref,
        # pre-rebase hook reject, ...) — don't infer "ok" from stderr text.
        if git("rev-parse", "HEAD", cwd=cwd) != head_before:
            return "ok"
        # git_echo already reprinted git's stderr above. Name the stash if one was taken: the
        # rebase never started, so nothing pops it, and the worktree just looks mysteriously
        # clean until the user goes looking.
        note = (
            f"\nYour uncommitted changes were stashed first; restore them with: "
            f"{_restore_stash_cmd(cwd, stash)}"
            if stash
            else ""
        )
        raise TreeError(f"Rebase of '{child}' onto '{parent}' failed (see output above).{note}")

    return _drive_conflicted_rebase(child, parent, cwd, stash, auto_rerere, resume_cmd, rr)


def _drive_conflicted_rebase(
    child: str,
    parent: str,
    cwd: Path,
    stash: str | None,
    auto_rerere: bool,
    resume_cmd: list[str],
    rr: list[str],
) -> str:
    """A rebase in `cwd` has stopped mid-way. Skip an empty patch; else, with auto_rerere on,
    replay recorded resolutions (`rerere`), stage them, and `--continue` until it finishes;
    otherwise stop for the user via `_conflict_exit`. Returns a status string on completion."""
    if not _has_unmerged(cwd):
        status = _skip_empty_commits(cwd, child, stash, resume_cmd)
        if status is not None:
            return status
        _conflict_exit(child, parent, cwd, stash, resume_cmd)

    if not auto_rerere:
        _conflict_exit(child, parent, cwd, stash, resume_cmd)

    while True:
        git_echo(*rr, "rerere", cwd=cwd)

        remaining = git(*rr, "rerere", "remaining", cwd=cwd, check=False)
        if remaining:
            _conflict_exit(child, parent, cwd, stash, resume_cmd)

        # git_echo swallows failures (check=False); a failed staging would otherwise loop
        # here forever, so treat it as an unresolvable conflict and stop.
        if not git_echo_ok("add", "-u", cwd=cwd):
            _conflict_exit(child, parent, cwd, stash, resume_cmd)

        continued = git_echo_ok(*rr, "rebase", "--continue", cwd=cwd, env={"GIT_EDITOR": "true"})
        if continued:
            return "ok (rerere)"

        # --continue stopped again — new conflict or empty patch?
        if not _has_unmerged(cwd):
            status = _skip_empty_commits(cwd, child, stash, resume_cmd)
            if status is not None:
                return "ok (rerere)"
            _conflict_exit(child, parent, cwd, stash, resume_cmd)


def _refuse_unfinished_replay(
    branch: str, cwd: Path, stash: str | None, resume_cmd: list[str]
) -> NoReturn:
    """The rebase stopped with no conflict but with changes present, so it cannot be skipped."""
    files = git_nul("diff", "--name-only", "-z", cwd=cwd)
    lines = [
        f"Rebase of '{branch}' in {cwd} stopped with unstaged changes that are not a conflict:",
        *(f"  {f}" for f in files),
        "`git rebase --continue` refuses while they are unstaged and `git rebase --skip` would",
        "discard them. Save the unstaged edits separately, preserving the staged resolution.",
        f"Then run: {shlex.join(resume_cmd)}",
    ]
    if stash:
        lines.append(f"Restore the earlier stash with: {_restore_stash_cmd(cwd, stash)}")
    raise TreeError("\n".join(lines), code=4, branches=[branch])


def _conflict_exit(
    child: str, parent: str, cwd: Path, stash: str | None, resume_cmd: list[str]
) -> NoReturn:
    files = git_nul("diff", "--name-only", "-z", "--diff-filter=U", cwd=cwd)
    lines = [f"Conflict while rebasing '{child}' onto '{parent}'."]
    if files:
        lines.append("Conflicted files:")
        lines += [f"  {f}" for f in files]
    remedy = None
    if (
        files
        and _active_rebase_branch(cwd) == child
        and _foreign_rebase_reason(cwd, parent) is None
    ):
        remedy = resume_cmd
        lines.append(f"Resolve the conflicts in {cwd} and `git add` them, then run:")
        lines.append(f"    {shlex.join(resume_cmd)}")
        lines.append(
            "git-tree finishes the rebase for you; no need to run `git rebase --continue` yourself."
        )
    else:
        lines.append(f"Check the rebase state in {cwd} with `git status` before continuing.")
    if stash:
        # By SHA, not `stash@{0}`: `refs/stash` is shared across the repo's worktrees, so that
        # index can point at another worktree's entry by the time this is read.
        lines.append(
            f"Your changes were stashed. After resuming, run: {_restore_stash_cmd(cwd, stash)}"
        )
    raise ConflictError(
        "\n".join(lines),
        branch=child,
        worktree=cwd,
        conflicted_files=files,
        remedy=remedy,
    )


@dataclass(frozen=True)
class RebaseResult:
    note: str  # how the rebase completed, for display: "ok", "ok (rerere)", ...
    unpopped_stash: str | None = None  # stash commit left behind when the pop conflicted


def _rebase_branch(
    branch: str,
    onto: str,
    fork_point: str,
    info: BranchInfo,
    *,
    auto_rerere: bool,
    resume_cmd: list[str],
) -> RebaseResult:
    """Rebase `branch` onto `onto` in its worktree, stashing/popping dirty changes
    and recording the new fork point. Raises (via _rebase_onto) on a real conflict,
    leaving the rebase in progress. A pop conflict is non-fatal (the branch ref is
    already rebased); it's reported via `unpopped_stash` and the worktree is left
    for the user. `resume_cmd` is the command that resumes the cascade, surfaced in
    the resume hint on conflict."""
    cwd = info.worktree
    assert cwd is not None  # callers guarantee a worktree via _require_worktrees
    stash = _stash_push_if_created(cwd) if _worktree_status(cwd).dirty else None
    note = _rebase_onto(branch, onto, fork_point, cwd, auto_rerere, stash, resume_cmd)
    # Rebase succeeded; record the fork before the pop (which only touches the
    # working tree). `rev-parse(onto)` is stable here — rebasing `branch` never
    # moves `onto`.
    _set_fork_commit(branch, git("rev-parse", _branch_ref(onto)))
    # Keep the stash commit, not `stash@{0}`: `refs/stash` is shared by every worktree in the repo,
    # so the index the user reads later may name a different worktree's entry.
    unpopped = stash if stash and not git_echo_ok("stash", "pop", cwd=cwd) else None
    return RebaseResult(note, unpopped)


def _require_resumable_rebase(
    branch: str, parent: str | None, cwd: Path, resume_cmd: list[str]
) -> str:
    """Verify an active rebase in `cwd` is owned by git-tree and resolved, returning its onto."""
    if (reason := _foreign_rebase_reason(cwd, parent)) is not None:
        abort_hint = _foreign_rebase_abort_hint(cwd)
        raise TreeError(
            f"Branch '{branch}' has a rebase in progress in {cwd}: "
            f"{_foreign_rebase_phrase(reason, parent)} (git-tree did not start it). "
            f"{abort_hint[:1].upper()}{abort_hint[1:]} there.",
            code=4,
            branches=[branch],
        )
    actual_onto = _active_rebase_onto(cwd)
    assert actual_onto is not None
    if _has_unmerged(cwd):
        raise TreeError(
            f"Branch '{branch}' still has unresolved conflicts in {cwd}. Resolve them and "
            f"`git add` the files, then re-run: {shlex.join(resume_cmd)}",
            code=4,
            kind=ErrorKind.UNRESOLVED_CONFLICTS,
            branches=[branch],
        )
    return actual_onto


def _resume_branch(
    branch: str,
    parent: str,
    info: BranchInfo,
    actual_onto: str,
    *,
    auto_rerere: bool,
    resume_cmd: list[str],
) -> RebaseResult:
    """Finish the interrupted rebase, then replay from its actual base onto the live parent."""
    cwd = info.worktree
    assert cwd is not None
    rr = _rerere_args(auto_rerere)
    git_echo(*rr, "rebase", "--continue", cwd=cwd, env={"GIT_EDITOR": "true"})
    if _has_active_rebase(cwd):
        # `--continue` stopped again: a later commit conflicts (drive it through rerere the same
        # way a fresh rebase does), or it resolved to an empty patch to skip. Never stashes here.
        _drive_conflicted_rebase(branch, parent, cwd, None, auto_rerere, resume_cmd, rr)
    # Record the fork at the base the rebase actually replayed onto, which is where those commits
    # really landed. Naming `parent` instead would set an exclude boundary above `branch` and the
    # rebase below would replay nothing, dropping the branch's own commits. This is an
    # intermediate value that only has to survive a conflict in that rebase.
    _set_fork_commit(branch, actual_onto)
    # `parent` may have gained commits while the rebase sat interrupted, so finishing it leaves
    # `branch` behind. The ordinary propagate step from the base just recorded lands it on the
    # live parent and moves the fork with it (a no-op when `parent` did not move). It can conflict
    # in its own right, and raises through the same machinery, so `resume_cmd` still resumes it.
    onto_live = _rebase_branch(
        branch, parent, actual_onto, info, auto_rerere=auto_rerere, resume_cmd=resume_cmd
    )
    return RebaseResult("resumed", unpopped_stash=onto_live.unpopped_stash)


def _cascade_flags(*, no_descendants: bool, no_auto_rerere: bool) -> list[str]:
    flags = []
    if no_descendants:
        flags.append("--no-descendants")
    if no_auto_rerere:
        flags.append("--no-auto-rerere")
    return flags


def _continue_cmd(branch: str, flags: list[str]) -> list[str]:
    return ["git", "tree", "continue", branch, *flags]


def _resolve_cascade_branch(name: str | None, flags: list[str]) -> str:
    """Resolve an optional cascade branch argument, or report a detached mid-rebase worktree."""
    if name is not None:
        return name
    try:
        return current_branch()
    except TreeError:
        toplevel = git("rev-parse", "--show-toplevel", cwd=Path.cwd(), check=False)
        if not toplevel:
            raise
        wt = Path(toplevel)
        if not _has_active_rebase(wt):
            raise
        stuck = _active_rebase_branch(wt)
        abort_hint = _foreign_rebase_abort_hint(wt)
        if not stuck:
            raise TreeError(
                "This worktree is mid-rebase on a detached HEAD "
                f"(git-tree did not start it). {abort_hint[:1].upper()}{abort_hint[1:]} there.",
                code=4,
            ) from None
        parent = _effective_parent_of(stuck)
        if (reason := _foreign_rebase_reason(wt, parent)) is not None:
            raise TreeError(
                f"This worktree is mid-rebase for '{stuck}': "
                f"{_foreign_rebase_phrase(reason, parent)} (git-tree did not start it). "
                f"{abort_hint[:1].upper()}{abort_hint[1:]} there.",
                code=4,
                branches=[stuck],
            ) from None
        hint = shlex.join(_continue_cmd(stuck, flags))
        step = (
            f"If git-tree started it, resolve the conflicts and `git add` them, "
            f"then resume with: {hint}"
            if _has_unmerged(wt)
            else f"If git-tree started it, resume with: {hint}"
        )
        raise TreeError(
            f"This worktree is mid-rebase for '{stuck}'. {step}\n"
            "If you started it yourself, finish it with `git rebase --continue` or abort it "
            "with `git rebase --abort`.",
            code=4,
            branches=[stuck],
        ) from None


def _propagate_descendants(
    branch: str,
    graph: Graph,
    *,
    auto_rerere: bool,
    resume_cmd: list[str],
    resuming: frozenset[str] = frozenset(),
) -> list[tuple[str, str]]:
    descendants = graph.downstream_from(branch)
    results: list[tuple[str, str]] = []

    if descendants:
        print("Results:", file=sys.stderr)
    for child in descendants:
        parent = graph.parent_of[child]
        info = graph.branches[child]
        assert info.worktree is not None
        if _has_active_rebase(info.worktree) != (child in resuming):
            raise TreeError(
                f"Rebase state changed in '{child}' during the cascade. Check {info.worktree}.",
                code=4,
                branches=[child],
            )
        if child in resuming:
            onto = _require_resumable_rebase(child, parent, info.worktree, resume_cmd)
            r = _resume_branch(
                child, parent, info, onto, auto_rerere=auto_rerere, resume_cmd=resume_cmd
            )
        else:
            fork = _get_fork_commit(child, parent, info.fork_commit)
            r = _rebase_branch(
                child, parent, fork, info, auto_rerere=auto_rerere, resume_cmd=resume_cmd
            )
        text = (
            f"rebased (stash pop conflict; restore with: "
            f"{_restore_stash_cmd(info.worktree, r.unpopped_stash)})"
            if r.unpopped_stash
            else r.note
        )
        # Stream each result as it lands: a mid-cascade conflict raises before this returns,
        # so streaming is what makes the already-rebased branches visible.
        print(f"  '{child}': {text}", file=sys.stderr)
        results.append((child, text))

    return results
