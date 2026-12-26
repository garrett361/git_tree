"""Tree rendering: the box-drawing forest view and the JSON forest payload."""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from git_tree._git import (
    Color,
    _branch_ref,
    _color,
    _get_fork_commit,
    _merge_base,
    git,
    git_ok,
)
from git_tree._graph import (
    _root_remote,
    _stale_fork_boundary,
    roots,
)
from git_tree._worktree import _has_active_rebase, _worktree_status

if TYPE_CHECKING:
    from typing import TextIO

    from git_tree._graph import BranchInfo, Graph
    from git_tree._worktree import WorktreeStatus

BOX_PIPE = "│"
BOX_TEE = "├──"
BOX_ELBOW = "└──"
BOX_SPACE = "   "
BOX_PIPE_SPACE = "│  "


@dataclass(frozen=True)
class _JsonFields:
    """JSON-only per-worktree state omitted during human tree rendering."""

    rebase_in_progress: bool
    stale_fork: str | None
    fork_commit: str | None


@dataclass(frozen=True)
class BranchSnapshot:
    """Concurrently gathered worktree state for display and JSON rendering."""

    status: WorktreeStatus
    ahead_behind: tuple[int, int] | None
    pending: int
    json: _JsonFields | None = None


def _ahead_behind(branch: str, remote: str | None, worktree: Path) -> tuple[int, int] | None:
    """(ahead, behind) of `branch` vs its remote-tracking ref, or None if no remote ref."""
    remote_ref = f"refs/remotes/{remote}/{branch}" if remote else None
    if not remote_ref or not git_ok("rev-parse", "--verify", remote_ref, cwd=worktree):
        return None
    counts = git(
        "rev-list",
        "--left-right",
        "--count",
        f"{_branch_ref(branch)}...{remote_ref}",
        cwd=worktree,
        check=False,
    )
    parts = counts.split() if counts else []
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        return int(parts[0]), int(parts[1])
    return None


def _git_status_summary(
    branch: str,
    info: BranchInfo,
    remote: str | None,
    snap: BranchSnapshot | None = None,
    *,
    stream: TextIO | None = None,
    optional_locks: bool = True,
) -> str:
    worktree = info.worktree
    if not worktree:
        return ""

    parts: list[str] = []

    status = (
        snap.status
        if snap is not None
        else _worktree_status(worktree, optional_locks=optional_locks)
    )
    if status.conflicted:
        parts.append(_color(f"✘{status.conflicted}", Color.RED, stream=stream))
    if status.staged:
        parts.append(_color(f"+{status.staged}", Color.GREEN, stream=stream))
    if status.modified:
        parts.append(_color(f"!{status.modified}", Color.RED, stream=stream))
    if status.untracked:
        parts.append(_color(f"?{status.untracked}", Color.RED, stream=stream))

    ab = snap.ahead_behind if snap is not None else _ahead_behind(branch, remote, worktree)
    if ab:
        ahead, behind = ab
        if ahead:
            parts.append(_color(f"⇡{ahead}", Color.GREEN, stream=stream))
        if behind:
            parts.append(_color(f"⇣{behind}", Color.RED, stream=stream))

    if not parts:
        return ""
    return "[" + "".join(parts) + "]"


def _effective_fork_commit(branch: str, parent: str | None, stored_fork: str | None) -> str | None:
    """Return the effective replay boundary, or None with no parent or no common history."""
    if not parent or not _merge_base(_branch_ref(parent), _branch_ref(branch)):
        return None
    return _get_fork_commit(branch, parent, stored_fork) or None


def _pending_commit_count(parent: str, child: str, stored_fork: str | None = None) -> int:
    """Count commits on parent that child has not incorporated yet."""
    base = _get_fork_commit(child, parent, stored_fork)
    if not base:
        return 0
    out = git("rev-list", "--count", f"{base}..{_branch_ref(parent)}", check=False)
    return int(out) if out else 0


def format_tree(
    graph: Graph,
    root: str,
    show_counts: bool = False,
    current: str | None = None,
    snapshots: dict[str, BranchSnapshot] | None = None,
    *,
    stream: TextIO | None = None,
    optional_locks: bool = True,
) -> str:
    marker = "* " if current == root else ""
    name = f"'{root}'" if stream is sys.stderr else root
    lines: list[str] = [f"{marker}{name}"]
    children = graph.children_of.get(root, [])
    # The whole tree shares one remote, anchored at its actual root (which may be above
    # `root` when rendering a mid-tree subtree, e.g. a propagate/rebase preview).
    _, tree_remote = _root_remote(graph, root)
    _format_subtree(
        graph,
        children,
        "",
        lines,
        show_counts=show_counts,
        current=current,
        remote=tree_remote,
        stream=stream,
        snapshots=snapshots,
        optional_locks=optional_locks,
    )
    return "\n".join(lines)


def _format_subtree(
    graph: Graph,
    children: list[str],
    prefix: str,
    lines: list[str],
    *,
    show_counts: bool = False,
    current: str | None = None,
    remote: str | None = None,
    stream: TextIO | None = None,
    snapshots: dict[str, BranchSnapshot] | None = None,
    optional_locks: bool = True,
) -> None:
    # The graph is acyclic: discover() prunes any cycle, so this recursion is bounded.
    for i, child in enumerate(children):
        is_last = i == len(children) - 1
        connector = BOX_ELBOW if is_last else BOX_TEE

        info = graph.branches.get(child)
        snap = snapshots.get(child) if snapshots else None
        annotation = ""
        if info and info.worktree:
            wt = str(info.worktree).replace(str(Path.home()), "~")
            status = (
                "[status unavailable]"
                if snapshots is not None and snap is None
                else _git_status_summary(
                    child, info, remote, snap, stream=stream, optional_locks=optional_locks
                )
            )
            status_part = f"  {status}" if status else ""
            annotation = f"  {wt}{status_part}"
        elif info:
            annotation = "  (no worktree)"

        if show_counts:
            parent = graph.parent_of.get(child, "")
            if parent:
                stored_fork = info.fork_commit if info else None
                n = (
                    snap.pending
                    if snap is not None
                    else _pending_commit_count(parent, child, stored_fork)
                )
                if n > 0:
                    annotation += f"  [{n} new]"

        marker = "* " if current == child else ""
        name = f"'{child}'" if stream is sys.stderr else child
        lines.append(f"{prefix}{connector} {marker}{name}{annotation}")

        grandchildren = graph.children_of.get(child, [])
        if grandchildren:
            next_prefix = prefix + (BOX_SPACE if is_last else BOX_PIPE_SPACE)
            _format_subtree(
                graph,
                grandchildren,
                next_prefix,
                lines,
                show_counts=show_counts,
                current=current,
                remote=remote,
                stream=stream,
                snapshots=snapshots,
                optional_locks=optional_locks,
            )


def _subtree_lines(graph: Graph, root: str, *, show_counts: bool = False) -> list[str]:
    """The rendered tree rows below `root`, with its header line dropped."""
    return format_tree(graph, root=root, show_counts=show_counts, stream=sys.stderr).splitlines()[
        1:
    ]


def _tree_json(
    graph: Graph,
    snapshots: dict[str, BranchSnapshot] | None = None,
    *,
    current: str | None = None,
) -> dict:
    """Full-forest machine-readable state with a fixed key set per branch."""
    ordered: list[str] = []
    seen: set[str] = set()
    for r in roots(graph):
        for b in [r, *graph.downstream_from(r)]:
            if b not in seen:
                seen.add(b)
                ordered.append(b)
    # Broken branches — an orphaned (missing) parent, or a cycle — have their edges dropped, so
    # the walks above miss the childless ones. Surface them too (an agent repairing a tree needs
    # their worktree + status), tagged below so they aren't mistaken for healthy roots.
    # These sets are disjoint: an orphan is never added to parent_of, and _find_cycles only walks
    # parent_of — so a branch can't be both. (Two separate `if`s below are safe either way.)
    orphan_parent = dict(graph.orphans)
    cyclic = {b for cycle in graph.cycles for b in cycle}
    for b in sorted(set(orphan_parent) | cyclic):
        if b not in seen:
            seen.add(b)
            ordered.append(b)

    branches: list[dict] = []
    for name in ordered:
        parent = graph.parent_of.get(name)
        worktree = graph.worktree_of.get(name)
        info = graph.branches.get(name)
        snap = snapshots.get(name) if snapshots else None
        json_snap = snap.json if snap is not None else None
        stored_fork = info.fork_commit if info else None
        root, remote = _root_remote(graph, name)
        fork_commit = (
            json_snap.fork_commit
            if json_snap is not None
            else _effective_fork_commit(name, parent, stored_fork)
        )
        entry: dict = {
            "name": name,
            "parent": parent,
            "children": graph.children_of.get(name, []),
            "root": root,
            "remote": remote,
            "fork_commit": fork_commit,
            "worktree": str(worktree) if worktree else None,
            "dirty": None,
            "staged": None,
            "modified": None,
            "untracked": None,
            "conflicted": None,
            "rebase_in_progress": None,
            "ahead": None,
            "behind": None,
            "pending_from_parent": (
                (
                    snap.pending
                    if snap is not None
                    else _pending_commit_count(parent, name, stored_fork)
                )
                if parent
                else None
            ),
            "stale_fork": None,
            "orphaned_parent": orphan_parent.get(name),
            "cyclic": name in cyclic,
        }
        if parent:
            entry["stale_fork"] = (
                json_snap.stale_fork
                if json_snap is not None
                else _stale_fork_boundary(name, parent, stored_fork)
            )
        if worktree:
            st = snap.status if snap is not None else _worktree_status(worktree)
            entry.update(
                dirty=st.dirty,
                staged=st.staged,
                modified=st.modified,
                untracked=st.untracked,
                conflicted=st.conflicted,
                rebase_in_progress=(
                    json_snap.rebase_in_progress
                    if json_snap is not None
                    else _has_active_rebase(worktree)
                ),
            )
            ab = snap.ahead_behind if snap is not None else _ahead_behind(name, remote, worktree)
            if ab:
                entry["ahead"], entry["behind"] = ab
        branches.append(entry)

    return {
        "current": current,
        "roots": roots(graph),
        "cycles": graph.cycles,
        "branches": branches,
    }


def _hydrate(
    graph: Graph, branches: list[str], *, include_json: bool = False
) -> dict[str, BranchSnapshot]:
    """Concurrently gather per-worktree state snapshots for the given branches."""
    targets = [
        info for b in branches if (info := graph.branches.get(b)) and info.worktree is not None
    ]
    if not targets:
        return {}

    def snapshot(info: BranchInfo) -> tuple[str, BranchSnapshot]:
        wt = info.worktree
        assert wt is not None  # filtered above
        parent = graph.parent_of.get(info.name)
        _, remote = _root_remote(graph, info.name)
        json_fields = (
            _JsonFields(
                rebase_in_progress=_has_active_rebase(wt),
                stale_fork=(
                    _stale_fork_boundary(info.name, parent, info.fork_commit) if parent else None
                ),
                fork_commit=_effective_fork_commit(info.name, parent, info.fork_commit),
            )
            if include_json
            else None
        )
        return info.name, BranchSnapshot(
            status=_worktree_status(wt),
            ahead_behind=_ahead_behind(info.name, remote, wt),
            pending=_pending_commit_count(parent, info.name, info.fork_commit) if parent else 0,
            json=json_fields,
        )

    with ThreadPoolExecutor(max_workers=min(len(targets), 32)) as ex:
        return dict(ex.map(snapshot, targets))
