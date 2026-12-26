"""Pre-flight safety gates run before any cascade rewrites a branch."""

from __future__ import annotations

import shlex
import subprocess
import sys
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from git_tree._errors import ErrorKind, TreeError
from git_tree._git import (
    _branch_ref,
    _config_bool,
    _get_fork_commit,
    _merge_base,
    git,
    git_nul,
)
from git_tree._graph import _stale_fork_boundary
from git_tree._worktree import (
    _check_submodule_health,
    _foreign_rebase_abort_hint,
    _foreign_rebase_phrase,
    _foreign_rebase_reason,
    _gitlink_paths,
    _has_active_rebase,
    _has_active_rebase_safe,
    _has_unmerged,
    _pending_sequencer_op,
    _submodule_paths,
    _worktree_status,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from git_tree._graph import Graph
    from git_tree._worktree import WorktreeStatus


def _refuse_main_worktree(branches: list[str], graph: Graph) -> None:
    for branch in branches:
        if graph.main_worktree and graph.worktree_of.get(branch) == graph.main_worktree:
            raise TreeError(
                f"Branch '{branch}' is checked out in the main worktree ({graph.main_worktree}). "
                "Check out another branch in the main worktree first.",
                code=4,
                branches=[branch],
            )


class DirtKind(StrEnum):
    DIRTY = "Uncommitted changes"
    BAD_GITMODULES = "Unreadable .gitmodules"
    UNREADABLE_SUBMODULE = "Cannot inspect submodule"
    STATUS_FAILED = "Cannot verify git status"


@dataclass(frozen=True)
class DirtFinding:
    kind: DirtKind
    detail: str


@dataclass(frozen=True)
class WorktreeHazards:
    status: WorktreeStatus | None
    findings: tuple[DirtFinding, ...]

    @property
    def description(self) -> str:
        return "\n".join(f"{item.kind}: {item.detail}" for item in self.findings)


def format_destruction_notices(
    hazards: Sequence[tuple[str, Path, WorktreeHazards]],
    mid_rebase: Sequence[tuple[str, Path]],
    *,
    plural: bool = False,
) -> list[str]:
    """Format ignored-files and --force destruction warnings shared by remove and rebuild."""
    target = "each worktree directory" if plural else "the worktree directory"
    lines = [f"This deletes {target}, git-ignored files included."]
    for branch, path, facts in hazards:
        if facts.findings:
            lines.append(
                f"Warning: --force will destroy uncommitted changes if present in "
                f"'{branch}' ({path}).\n{facts.description}"
            )
    if mid_rebase:
        lines.append(
            "Warning: --force will discard the rebase in progress in:\n"
            + "\n".join(f"  '{branch}'  ({path})" for branch, path in mid_rebase)
        )
    return lines


def inspect_worktree_hazards(wt: Path, *, optional_locks: bool = True) -> WorktreeHazards:
    """Inspect each checkout, including gitlinks skipped by git submodule foreach."""
    findings: list[DirtFinding] = []
    try:
        _submodule_paths(wt)
    except (TreeError, OSError, ValueError) as err:
        findings.append(DirtFinding(DirtKind.BAD_GITMODULES, str(err)))

    status = None
    try:
        for entry in git_nul("ls-files", "--stage", "-v", "-z", cwd=wt):
            meta, _, path = entry.partition("\t")
            tag, mode, *_ = meta.split()
            skipped_on_disk = tag == "S" and ((wt / path).exists() or (wt / path).is_symlink())
            if tag.islower() or skipped_on_disk:
                flag = "assume-unchanged" if tag.islower() else "skip-worktree"
                findings.append(DirtFinding(DirtKind.STATUS_FAILED, f"{wt / path} ({flag})"))
            if mode != "160000":
                continue
            sub = wt / path
            try:
                if sub.is_symlink() or not _check_submodule_health(wt, path):
                    findings.append(DirtFinding(DirtKind.UNREADABLE_SUBMODULE, str(sub)))
                elif (sub / ".git").exists():
                    findings.extend(
                        inspect_worktree_hazards(sub, optional_locks=optional_locks).findings
                    )
                elif sub.is_dir() and any(sub.iterdir()):
                    findings.append(DirtFinding(DirtKind.DIRTY, f"uninitialized submodule {sub}"))
            except (OSError, ValueError, RuntimeError) as err:
                findings.append(DirtFinding(DirtKind.UNREADABLE_SUBMODULE, f"{sub}: {err}"))

        unreadable_submodule = any(f.kind is DirtKind.UNREADABLE_SUBMODULE for f in findings)
        status = _worktree_status(
            wt,
            ignore_submodules="all" if unreadable_submodule else "none",
            untracked_files="normal",
            fail_on_warning=True,
            optional_locks=optional_locks,
        )
        if status.dirty:
            findings.append(DirtFinding(DirtKind.DIRTY, str(wt)))
    except (subprocess.CalledProcessError, OSError, ValueError, TreeError) as err:
        detail = err.stderr if isinstance(err, subprocess.CalledProcessError) else None
        detail = detail.strip() if detail else str(err)
        findings.append(DirtFinding(DirtKind.STATUS_FAILED, f"{wt}: {detail}"))
    return WorktreeHazards(status, tuple(findings))


def _require_worktrees(branches: list[str], graph: Graph) -> None:
    missing = [b for b in branches if not graph.worktree_of.get(b)]
    if not missing:
        return
    lines = ["These branches need worktrees before this operation can proceed:"]
    for b in missing:
        lines.append(f"  '{b}'")
    lines.append("\nAdd worktrees with: git worktree add <path> <branch>")
    raise TreeError("\n".join(lines), code=4, branches=missing)


def _mid_rebase_branches(branches: list[str], graph: Graph) -> list[tuple[str, Path]]:
    """The branches whose worktree has a rebase in progress, with that worktree."""
    # A worktree that cannot be inspected answers no: the worktree and cleanliness gates report
    # that far better than a guard built on top of them.
    found: list[tuple[str, Path]] = []
    for b in branches:
        wt = graph.worktree_of.get(b)
        if wt and _has_active_rebase_safe(wt):
            found.append((b, wt))
    return found


def _require_clean_state(branches: list[str], graph: Graph, resume_cmd: list[str]) -> None:
    # An in-scope branch that is mid-rebase is a *resume point*, not a failure — PROVIDED the
    # rebase is git-tree's own cascade (its `onto` is an ancestor-or-equal of the branch's
    # tree-parent) and its conflicts are resolved; `_resume_branch` will finish it. So:
    #   - clean git-tree mid-rebase        -> allow
    #   - git-tree mid-rebase, unmerged    -> refuse: resolve, then re-run resume_cmd
    #   - foreign mid-rebase (bad onto)    -> refuse: not ours to drive
    #   - conflicted, not mid-rebase       -> refuse (as before)
    # Plain dirty (no conflict, no rebase) still passes: `_rebase_branch` stashes it.
    unresolved: list[tuple[str, Path]] = []
    foreign: list[tuple[str, Path, str, str]] = []
    pending: list[tuple[str, Path, str]] = []
    for b in branches:
        info = graph.branches.get(b)
        if not info or not info.worktree:
            continue
        wt = info.worktree
        if _has_active_rebase(wt):
            parent = graph.parent_of.get(b)
            if (reason := _foreign_rebase_reason(wt, parent)) is not None:
                foreign.append(
                    (b, wt, _foreign_rebase_phrase(reason, parent), _foreign_rebase_abort_hint(wt))
                )
            elif _has_unmerged(wt):
                unresolved.append((b, wt))
        elif (op := _pending_sequencer_op(wt)) is not None:
            pending.append((b, wt, op))
        elif _worktree_status(wt).conflicted:
            unresolved.append((b, wt))
    if pending:
        raise TreeError(
            "These branches have an operation in progress that rebasing would discard:\n"
            + "\n".join(f"  '{b}'  (a {op} is in progress in: {wt})" for b, wt, op in pending)
            + "\n\nFinish or abort it there, then re-run.",
            code=4,
            branches=[b for b, _, _ in pending],
        )
    if unresolved and not foreign:
        lines = [
            "Resolve the conflicts and `git add` them, then re-run:",
            f"    {shlex.join(resume_cmd)}",
        ]
        lines += [f"  '{b}'  (in: {wt})" for b, wt in unresolved]
        raise TreeError(
            "\n".join(lines),
            code=4,
            kind=ErrorKind.UNRESOLVED_CONFLICTS,
            branches=[b for b, _ in unresolved],
        )
    if foreign or unresolved:
        lines = ["These branches are not in a clean state:"]
        lines += [
            f"  '{b}'  (a rebase not started by git-tree is in progress: {phrase}; "
            f"{abort_hint} in: {wt})"
            for b, wt, phrase, abort_hint in foreign
        ]
        lines += [f"  '{b}'  (unresolved conflicts; resolve in: {wt})" for b, wt in unresolved]
        raise TreeError(
            "\n".join(lines),
            code=4,
            branches=[*[b for b, _, _, _ in foreign], *[b for b, _ in unresolved]],
        )


def _require_common_history(pairs: list[tuple[str, str]]) -> None:
    """Refuse any (branch, parent) pair with disjoint history before mutating."""
    disjoint = [(b, p) for b, p in pairs if not _merge_base(_branch_ref(p), _branch_ref(b))]
    if not disjoint:
        return
    if len(disjoint) == 1:
        b, p = disjoint[0]
        raise TreeError(f"No common history between '{p}' and '{b}'.", code=4, branches=[b])
    lines = ["No common history between these branches and their parents:"]
    for b, p in disjoint:
        lines.append(f"  '{b}'  (parent: '{p}')")
    raise TreeError("\n".join(lines), code=4, branches=[b for b, _ in disjoint])


def _require_ready(branches: list[str], graph: Graph, resume_cmd: list[str]) -> None:
    """Preflight gate for a cascade: worktrees present, submodules healthy, worktrees clean
    (an in-scope git-tree mid-rebase is allowed — it's a resume point, see `_require_clean_state`).

    Order matters: worktree and submodule-health checks run before `_require_clean_state`,
    because `git status` crashes on a corrupted submodule. Each underlying check is a no-op
    on an empty list.
    """
    _require_worktrees(branches, graph)
    _require_healthy_submodules(branches, graph)
    _require_clean_state(branches, graph, resume_cmd)
    pairs = [
        (b, parent)
        for b in branches
        if (parent := graph.parent_of.get(b))
        and not (
            (info := graph.branches.get(b)) and info.worktree and _has_active_rebase(info.worktree)
        )
    ]
    _require_common_history(pairs)


def _require_fresh_forks(
    branches: list[str],
    graph: Graph,
    *,
    dry_run: bool,
    rebase_onto: tuple[str, str] | None = None,
    rebase_flags: list[str] | None = None,
) -> None:
    """Refuse a cascade that would replay any of `branches` from a stale fork (see
    `_stale_fork_boundary`), before anything is rewritten. `rebase_onto=(branch, target)` names
    the branch `git tree rebase` is moving, so its remedy is `rebase --fork` rather than the
    `attach --fork` every other branch gets. `--allow-stale-fork` skips this gate."""
    stale: list[str] = []
    remedy = None
    lines = ["These branches would replay from a stale fork:"]
    for b in branches:
        parent = graph.parent_of.get(b)
        if not parent:
            continue
        info = graph.branches.get(b)
        stored_fork = info.fork_commit if info else None
        boundary = _stale_fork_boundary(b, parent, stored_fork)
        if boundary is None:
            continue
        stale.append(b)
        fork = _get_fork_commit(b, parent, stored_fork)
        replay_now = int(git("rev-list", "--count", f"{fork}..{_branch_ref(b)}"))
        replay_fixed = int(git("rev-list", "--count", f"{boundary}..{_branch_ref(b)}"))
        copies = replay_now - replay_fixed
        if rebase_onto and rebase_onto[0] == b:
            remedy = ["git", "tree", "rebase", rebase_onto[1], b, "--fork", boundary]
            remedy.extend(rebase_flags or [])
            fix = shlex.join(remedy)
        else:
            remedy = ["git", "tree", "attach", parent, b, "--fork", boundary]
            fix = f"{shlex.join(remedy)}, then re-run"
        lines += [
            f"  '{b}': its first {copies} commits copy commits '{parent}' already has, so the "
            f"replay would be {replay_now} commits instead of {replay_fixed}.",
            f"    fix: {fix}",
        ]
    if not stale:
        return
    lines.append("\nIf this is a false alarm, re-run with --allow-stale-fork.")
    raise TreeError(
        "\n".join(lines),
        code=4,
        kind=ErrorKind.STALE_FORK,
        branches=stale,
        remedy=remedy if len(stale) == 1 and not dry_run else None,
    )


def _require_healthy_submodules(branches: list[str], graph: Graph) -> None:
    """Pre-flight: verify each worktree's submodules have valid .git state."""
    unhealthy: list[tuple[str, str]] = []
    for b in branches:
        info = graph.branches.get(b)
        if not info or not info.worktree:
            continue
        try:
            sub_paths = _submodule_paths(info.worktree)
        except TreeError as err:
            # Unlike the removal gate, nothing here is about to delete anything, so warn and skip
            # an unreadable .gitmodules rather than blocking a cascade. The rebase itself will
            # surface any real submodule problem.
            print(
                f"Warning: skipping submodule health check for '{b}': {err.message}",
                file=sys.stderr,
            )
            continue
        for sub_path in sub_paths:
            if not _check_submodule_health(info.worktree, sub_path):
                unhealthy.append((b, sub_path))
    if not unhealthy:
        return
    lines = ["These branches have corrupted submodule state:"]
    for b, sub_path in unhealthy:
        lines.append(f"  '{b}'  (submodule: {sub_path})")
    lines.append("\nFix with: git tree rebuild <branch>")
    raise TreeError("\n".join(lines), code=4)


def _require_initialized_submodules(worktree: Path, commit: str, branch: str) -> None:
    """Pre-flight for a `git reset --hard <commit>` in `worktree`: refuse when a submodule the
    target records is not usable and `submodule.recurse` is set.

    `submodule.recurse` makes `reset` recurse, and recursing into a submodule whose gitdir it
    cannot open aborts with `could not reset submodule index` *after* the superproject index and
    worktree are partly rewritten. `git worktree add` populates no submodules, so any worktree not
    created by `git tree` is a candidate. `_require_healthy_submodules` cannot stand in for this:
    it reads the worktree and calls a missing `.git` benign, which is right for a cascade but is
    exactly the case that breaks a reset.

    Both unusable states block, and they need different repairs: no `.git` at all is uninitialized
    and an init fixes it, while a `.git` whose gitdir does not resolve is corrupted and an init can
    fail on it outright, so that one goes to `rebuild`.

    Gated on the config because with recursion off the reset succeeds, merely leaving submodules
    stale, which is a supported choice and not ours to block.
    """
    if not _config_bool("submodule.recurse", cwd=worktree):
        return
    uninitialized: list[str] = []
    corrupted: list[str] = []
    for p in _gitlink_paths(commit, cwd=worktree):
        if not (worktree / p / ".git").exists():
            uninitialized.append(p)
        elif not _check_submodule_health(worktree, p):
            corrupted.append(p)
    if not uninitialized and not corrupted:
        return
    lines = [
        f"Cannot rewind {worktree}: submodule.recurse is set, so `git reset --hard` will "
        f"recurse into submodules that {commit[:12]} records, and these are not usable:"
    ]
    lines += [f"  {p}  (uninitialized)" for p in uninitialized]
    lines += [f"  {p}  (corrupted .git pointer)" for p in corrupted]
    lines.append("\nIt would fail partway and leave the worktree half-rewound. Fix with:")
    if uninitialized:
        path = shlex.quote(str(worktree))
        lines.append(f"  git -C {path} submodule update --init --recursive")
    if corrupted:
        lines.append(f"  {shlex.join(['git', 'tree', 'rebuild', branch])}")
    raise TreeError("\n".join(lines), code=4)
