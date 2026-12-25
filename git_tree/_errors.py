"""Error types and the machine-readable `error.kind` tag vocabulary."""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


class ErrorKind(StrEnum):
    """The `error.kind` value in the JSON error envelope."""

    ERROR = "error"
    USAGE = "usage"
    CONFLICT = "conflict"
    PRECONDITION = "precondition"
    NOT_A_TREE_BRANCH = "not_a_tree_branch"
    INPUT_REQUIRED = "input_required"
    CONFIRMATION_REQUIRED = "confirmation_required"
    LEASE_REJECTED = "lease_rejected"
    UNRESOLVED_CONFLICTS = "unresolved_conflicts"
    STALE_FORK = "stale_fork"


class TreeError(Exception):
    """User-facing error data rendered once at the CLI boundary."""

    def __init__(
        self,
        msg: str,
        code: int = 1,
        *,
        kind: ErrorKind | None = None,
        branches: list[str] | None = None,
        remedy: list[str] | None = None,
    ):
        super().__init__(msg)
        self.message = msg
        self.code = code
        self.kind = kind
        self.branches = branches
        self.remedy = remedy


class ConflictError(TreeError):
    """A resumable rebase conflict (exit 3). Carries the stuck branch, its worktree, and the
    unmerged files so an agent can resolve and resume without parsing prose."""

    def __init__(
        self,
        msg: str,
        *,
        branch: str,
        worktree: Path,
        conflicted_files: list[str],
        remedy: list[str] | None = None,
    ):
        super().__init__(msg, code=3, kind=ErrorKind.CONFLICT, branches=[branch], remedy=remedy)
        self.branch = branch
        self.worktree = worktree
        self.conflicted_files = conflicted_files
