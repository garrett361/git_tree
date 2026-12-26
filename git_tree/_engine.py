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
    _update_fork_on_success,
    current_branch,
    git,
    git_echo,
    git_echo_ok,
    git_nul,
    git_ok,
    local_branch_exists,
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

_CASCADE_REBASE_CONFIG = (
    "-c",
    "rebase.updateRefs=false",
    "-c",
    "rebase.autoSquash=false",
    "-c",
    "rebase.rebaseMerges=false",
)


def _replay_is_empty(cwd: Path) -> bool:
    """Return True if index and tracked worktree files match HEAD with no git errors."""
    return git_ok("diff", "--quiet", "HEAD", cwd=cwd)


def _skip_empty_commits(
    cwd: Path, branch: str, stash: str | None, resume_cmd: list[str]
) -> str | None:
    """Loop `git rebase --skip` over empty patches, returning None if a real conflict stops it."""
    while _has_active_rebase(cwd):
        if _has_unmerged(cwd):
            return None
        if not _replay_is_empty(cwd):
            _refuse_unfinished_replay(branch, cwd, stash, resume_cmd)
        if not git_echo_ok("rebase", "--skip", cwd=cwd):
            return None
    return "ok (skipped empty)"


def _rerere_args(auto_rerere: bool) -> list[str]:
    """Return git `-c rerere.enabled=...` args matching `auto_rerere`."""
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
    """Rebase `child` onto `parent` in `cwd`, returning a status note or raising on failure."""
    head_before = git("rev-parse", "HEAD", cwd=cwd)
    rr = _rerere_args(auto_rerere)
    result = git_echo(
        *_CASCADE_REBASE_CONFIG,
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
        head_moved = git("rev-parse", "HEAD", cwd=cwd) != head_before
        if head_moved:
            return "ok"
        stash_note = (
            f"\nYour uncommitted changes were stashed first; restore them with: "
            f"{_restore_stash_cmd(cwd, stash)}"
            if stash
            else ""
        )
        raise TreeError(
            f"Rebase of '{child}' onto '{parent}' failed (see output above).{stash_note}"
        )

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
    """Drive an interrupted rebase past empty patches and rerere matches, or raise ConflictError."""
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

        if not git_echo_ok("add", "-u", cwd=cwd):
            _conflict_exit(child, parent, cwd, stash, resume_cmd)

        continued = git_echo_ok(*rr, "rebase", "--continue", cwd=cwd, env={"GIT_EDITOR": "true"})
        if continued:
            return "ok (rerere)"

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
    """Outcome note and any stash commit left unpopped after a rebase."""

    note: str
    unpopped_stash: str | None = None


def _rebase_branch(
    branch: str,
    onto: str,
    fork_point: str,
    info: BranchInfo,
    *,
    auto_rerere: bool,
    resume_cmd: list[str],
) -> RebaseResult:
    """Stash dirty changes, rebase the branch, record its new fork, and pop the stash."""
    cwd = info.worktree
    assert cwd is not None
    with _update_fork_on_success(branch, git("rev-parse", _branch_ref(onto))):
        stash = _stash_push_if_created(cwd) if _worktree_status(cwd).dirty else None
        note = _rebase_onto(branch, onto, fork_point, cwd, auto_rerere, stash, resume_cmd)
    unpopped_stash = stash if stash and not git_echo_ok("stash", "pop", cwd=cwd) else None
    return RebaseResult(note, unpopped_stash)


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
    with _update_fork_on_success(branch, actual_onto):
        git_echo(*rr, "rebase", "--continue", cwd=cwd, env={"GIT_EDITOR": "true"})
        if _has_active_rebase(cwd):
            _drive_conflicted_rebase(branch, parent, cwd, None, auto_rerere, resume_cmd, rr)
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
        if not local_branch_exists(name):
            raise TreeError(f"No such branch: '{name}'.", code=4)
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
        print(f"  '{child}': {text}", file=sys.stderr)
        results.append((child, text))

    return results
