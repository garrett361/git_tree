"""The branch dependency graph: data model, discovery, and root resolution."""

from __future__ import annotations

import sys
from collections import Counter
from dataclasses import dataclass, field
from itertools import takewhile
from pathlib import Path
from typing import TYPE_CHECKING

from git_tree._errors import TreeError
from git_tree._git import (
    _branch_ref,
    _branch_remote,
    _get_fork_commit,
    _resolve_commit,
    _tree_config,
    git,
    git_lines,
    git_ok,
)
from git_tree._worktree import _active_rebase_branch, _worktree_entries

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from git_tree._git import _TreeConfig


def _resolve_fork_arg(branch: str, commit: str) -> str:
    """Resolve a `--fork` revision to a full commit SHA that is an ancestor of `branch`."""
    sha = _resolve_commit(commit)
    if not sha:
        raise TreeError(f"Option --fork '{commit}' is not a commit.", code=4)
    if not git_ok("merge-base", "--is-ancestor", sha, _branch_ref(branch)):
        raise TreeError(
            f"Option --fork '{commit}' is not an ancestor of '{branch}'; the fork must be on "
            f"'{branch}'s own history, since the commits after it are what gets replayed.",
            code=4,
        )
    return sha


def _stale_fork_boundary(branch: str, parent: str, stored_fork: str | None = None) -> str | None:
    """Return the last copied parent commit at the start of `fork..branch`, or None."""
    parent_ref = _branch_ref(parent)
    branch_ref = _branch_ref(branch)
    parent_exists = git_ok("rev-parse", "--verify", "--quiet", parent_ref)
    if not parent_exists:
        return None
    if git_ok("merge-base", "--is-ancestor", parent_ref, branch_ref):
        return None
    fork = _get_fork_commit(branch, parent, stored_fork)
    if not fork:
        return None
    if git("rev-list", "--merges", "-n1", f"{fork}..{branch_ref}"):
        return None
    parent_subjects = Counter(git_lines("log", "--format=%s", f"{fork}..{parent_ref}"))
    if not parent_subjects:
        return None
    subject_matched_commits: list[str] = []
    for line in git_lines("log", "--reverse", "--format=%H %s", f"{fork}..{branch_ref}"):
        sha, _, subject = line.partition(" ")
        if not parent_subjects[subject]:
            break
        parent_subjects[subject] -= 1
        subject_matched_commits.append(sha)
    if not subject_matched_commits:
        return None
    cherry_lines = git_lines(
        "cherry", parent_ref, subject_matched_commits[-1], f"{subject_matched_commits[0]}^"
    )
    equivalent_prefix = list(takewhile(lambda line: line.startswith("- "), cherry_lines))
    return equivalent_prefix[-1][2:] if equivalent_prefix else None


@dataclass(frozen=True)
class WorktreeRecord:
    """One parsed `git worktree list --porcelain` record."""

    path: Path
    branch: str | None = None
    detached: bool = False
    prunable: bool = False


@dataclass(frozen=True)
class BranchInfo:
    name: str
    worktree: Path | None = None
    fork_commit: str = ""


@dataclass
class Graph:
    parent_of: dict[str, str] = field(default_factory=dict)
    children_of: dict[str, list[str]] = field(default_factory=dict)
    branches: dict[str, BranchInfo] = field(default_factory=dict)
    worktree_of: dict[str, Path] = field(default_factory=dict)
    main_worktree: Path | None = None
    cycles: list[list[str]] = field(default_factory=list)
    orphans: list[tuple[str, str]] = field(default_factory=list)

    def downstream_from(self, branch: str) -> list[str]:
        """Return all descendants in topological order (BFS, parents before children)."""
        result: list[str] = []
        queue = list(self.children_of.get(branch, []))
        visited: set[str] = set()
        while queue:
            current = queue.pop(0)
            if current in visited:
                continue
            visited.add(current)
            result.append(current)
            queue.extend(self.children_of.get(current, []))
        return result


def roots(graph: Graph) -> list[str]:
    """Every tree root: a tree-branch with children but no tracked parent."""
    return sorted(p for p in graph.children_of if p not in graph.parent_of)


def root_of(graph: Graph, branch: str) -> str:
    """Walk `branch`'s parent chain up to its root, returning `branch` if it has no parent."""
    seen: set[str] = set()
    while branch in graph.parent_of and branch not in seen:
        seen.add(branch)
        branch = graph.parent_of[branch]
    return branch


def _root_remote(graph: Graph, branch: str) -> tuple[str, str | None]:
    """Return `(root, remote)` for `branch`'s tree, with `remote` None if unset."""
    root = root_of(graph, branch)
    remote = _branch_remote(root) or None
    return root, remote


def _find_cycles(graph: Graph) -> list[list[str]]:
    """Return every parent-chain cycle in loop order, or an empty list if acyclic."""
    cycles: list[list[str]] = []
    seen: set[str] = set()
    for start in graph.parent_of:
        if start in seen:
            continue
        path: list[str] = []
        node = start
        while node in graph.parent_of and node not in seen:
            if node in path:
                cycles.append(path[path.index(node) :])
                break
            path.append(node)
            node = graph.parent_of[node]
        seen.update(path)
    return cycles


def _prune_cyclic_edges(graph: Graph, cycles: list[list[str]]) -> None:
    """Drop parent-child edges on cyclic nodes while preserving their branch entries."""
    for node in {b for cycle in cycles for b in cycle}:
        parent = graph.parent_of.pop(node, None)
        if parent is not None and node in graph.children_of.get(parent, []):
            graph.children_of[parent].remove(node)
            if not graph.children_of[parent]:
                del graph.children_of[parent]


def _parse_worktree_entries(entries: Sequence[Sequence[str]]) -> list[WorktreeRecord]:
    """Parse `git worktree list --porcelain -z` records into plain values."""
    records: list[WorktreeRecord] = []
    for entry in entries:
        path: Path | None = None
        branch: str | None = None
        detached = False
        prunable = False
        for line in entry:
            if line.startswith("worktree "):
                path = Path(line.split(" ", 1)[1])
            elif line.startswith("branch refs/heads/"):
                branch = line.removeprefix("branch refs/heads/")
            elif line == "detached":
                detached = True
            elif line.startswith("prunable"):
                prunable = True
        if path is not None:
            records.append(WorktreeRecord(path, branch, detached=detached, prunable=prunable))
    return records


def build_graph(
    branch_config: Mapping[str, _TreeConfig],
    worktrees: Sequence[WorktreeRecord] = (),
    rebased_branches: Mapping[Path, str] | None = None,
) -> Graph:
    """Build a Graph from gathered branch config, worktree records, and mid-rebase branches."""
    graph = Graph()
    mid_rebase_branches = rebased_branches or {}

    worktree_map: dict[str, Path] = {}
    detached_paths: list[Path] = []
    for index, record in enumerate(worktrees):
        if record.prunable:
            continue
        if index == 0:
            graph.main_worktree = record.path
        if record.branch is not None:
            worktree_map[record.branch] = record.path
        elif record.detached:
            detached_paths.append(record.path)

    for wt_path in detached_paths:
        if name := mid_rebase_branches.get(wt_path):
            worktree_map[name] = wt_path

    graph.worktree_of = worktree_map

    orphaned: list[tuple[str, str]] = []
    for branch, bc in branch_config.items():
        parent = bc.parent
        if not parent:
            continue

        if parent not in branch_config:
            orphaned.append((branch, parent))
            continue

        info = BranchInfo(
            name=branch,
            worktree=worktree_map.get(branch),
            fork_commit=bc.fork_commit,
        )
        graph.branches[branch] = info
        graph.parent_of[branch] = parent
        graph.children_of.setdefault(parent, []).append(branch)

    graph.orphans = orphaned

    cycles = _find_cycles(graph)
    graph.cycles = cycles
    if cycles:
        _prune_cyclic_edges(graph, cycles)

    return graph


def _effective_parent_of(branch: str) -> str | None:
    """Return `branch`'s live, non-cyclic tree-parent without reading worktrees."""
    return build_graph(_tree_config()).parent_of.get(branch)


def discover() -> Graph:
    worktrees = _parse_worktree_entries(_worktree_entries())
    rebased = {
        wt.path: name
        for wt in worktrees
        if not wt.prunable and wt.branch is None and wt.detached
        if (name := _active_rebase_branch(wt.path))
    }
    return build_graph(_tree_config(), worktrees, rebased)


def warn_graph_diagnostics(graph: Graph) -> None:
    """Print orphan and cycle warnings recorded on `graph` to stderr."""
    if graph.orphans:
        lines = [
            "Warning: these branches have a deleted parent "
            "(use `git tree attach` or `git tree detach`):"
        ]
        for b, p in graph.orphans:
            lines.append(f"  '{b}'  (parent was: '{p}')")
        print("\n".join(lines), file=sys.stderr)
    if graph.cycles:
        lines = [
            "Warning: these branches form a dependency cycle; the cyclic links were dropped "
            "so the rest of the tree still works (fix with `git tree attach`/`git tree detach`):"
        ]
        for cycle in graph.cycles:
            lines.append("  " + " → ".join(f"'{b}'" for b in [*cycle, cycle[0]]))
        print("\n".join(lines), file=sys.stderr)
