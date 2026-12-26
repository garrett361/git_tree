from __future__ import annotations

import json
import os
import shlex
import shutil
from pathlib import Path

import pytest

from git_tree._cmd_branch import cmd_branch
from git_tree._cmd_continue import cmd_continue
from git_tree._cmd_propagate import cmd_propagate
from git_tree._cmd_rebase import cmd_rebase
from git_tree._cmd_rebuild import cmd_rebuild
from git_tree._cmd_remove import cmd_remove
from git_tree._cmd_split_child import cmd_split_child
from git_tree._cmd_split_parent import cmd_split_parent
from git_tree._errors import TreeError
from git_tree._graph import discover
from git_tree._worktree import (
    _check_submodule_health,
    _force_remove_worktree,
    _has_active_rebase,
    _submodule_paths,
    inspect_removal_target,
)
from git_tree.cli import main

from .conftest import (
    RepoHelper,
    _git,
    add_submodule,
    allow_file_protocol,
    cli_args,
    corrupt_submodule,
)


class TestRebuild:
    def test_rebuild_recreates_worktree(
        self, repo_with_submodule: RepoHelper, tmp_path, capsys
    ) -> None:
        repo_with_submodule.branch("child", parent="main")
        wt = repo_with_submodule.worktree("child", str(tmp_path / "wt-child"))
        _git("submodule", "update", "--init", "--recursive", cwd=wt)

        corrupt_submodule(wt, "mysub")

        cmd_rebuild(cli_args(branch="child", yes=True, force=True))
        assert wt.exists()
        assert (wt / "mysub" / ".git").exists()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Initialize submodules" in captured.err

    def test_rebuild_rejects_non_tree_branch(self, repo: RepoHelper) -> None:
        with pytest.raises(TreeError) as exc:
            cmd_rebuild(cli_args(branch="main", yes=True))
        assert "only acts on tree-branches" in exc.value.message

    def test_rebuild_rejects_no_worktree(self, repo: RepoHelper) -> None:
        repo.branch("orphan", parent="main")
        with pytest.raises(TreeError) as exc:
            cmd_rebuild(cli_args(branch="orphan", yes=True))
        assert "has no worktree" in exc.value.message

    def test_rebuild_refuses_dirty_without_force(self, repo: RepoHelper, tmp_path) -> None:
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        repo.dirty(cwd=wt)

        with pytest.raises(TreeError) as exc:
            cmd_rebuild(cli_args(branch="child", yes=True, force=False))
        assert "Uncommitted changes" in exc.value.message

        cmd_rebuild(cli_args(branch="child", yes=True, force=True))
        assert wt.exists()
        assert not (wt / "dirty.txt").exists()

    def test_rebuild_preserves_tree_config(self, repo: RepoHelper, tmp_path, capsys) -> None:
        repo.branch("child", parent="main")
        repo.worktree("child", str(tmp_path / "wt-child"))

        cmd_rebuild(cli_args(branch="child", yes=True))
        graph = discover()
        assert graph.parent_of["child"] == "main"
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Recreate worktree" in captured.err
        assert "Initialize submodules" not in captured.err

    def test_rebuild_points_to_recovery_for_deleted_worktree_dir(
        self, repo: RepoHelper, tmp_path
    ) -> None:
        # A deleted worktree dir leaves a prunable registration that discover() drops, so the
        # branch looks worktree-less. rebuild can't recreate it in place; it must point the user
        # at recovery instead of the misleading "nothing to rebuild".
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "work café"))
        shutil.rmtree(wt)

        with pytest.raises(TreeError) as exc:
            cmd_rebuild(cli_args(branch="child", yes=True))
        assert exc.value.code == 4
        assert "git worktree prune" in exc.value.message
        command = exc.value.message.splitlines()[-1]
        assert shlex.split(command) == ["git", "worktree", "add", str(wt), "child"]


class TestRemoveSubmodule:
    """`git tree remove` force-removes worktrees git itself refuses to remove when they contain
    submodules, gated on a recursive dirty check with a `--force` override."""

    def _child_with_submodule(self, repo: RepoHelper, tmp_path) -> Path:
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        _git("submodule", "update", "--init", "--recursive", cwd=wt)
        assert (wt / "mysub" / ".git").exists()  # submodule initialized in the child worktree
        return wt

    def test_removes_clean_submodule_worktree(
        self, repo_with_submodule: RepoHelper, tmp_path
    ) -> None:
        wt = self._child_with_submodule(repo_with_submodule, tmp_path)

        cmd_remove(cli_args(branch="child", yes=True))

        assert not wt.exists()  # the bug: pre-fix git refused and this raised
        assert repo_with_submodule.git(
            "rev-parse", "--verify", "refs/heads/child"
        )  # branch ref kept
        assert "child" not in discover().parent_of  # detached from the tree

    def test_dirty_submodule_refuses_without_force(
        self, repo_with_submodule: RepoHelper, tmp_path
    ) -> None:
        wt = self._child_with_submodule(repo_with_submodule, tmp_path)
        (wt / "mysub" / "dirty.txt").write_text("uncommitted submodule work")

        with pytest.raises(TreeError) as exc:
            cmd_remove(cli_args(branch="child", yes=True, force=False))
        assert exc.value.code == 4
        assert "Uncommitted changes" in exc.value.message
        assert wt.exists()

    def test_dirty_submodule_refuses_even_with_ignore_config(
        self, repo_with_submodule: RepoHelper, tmp_path
    ) -> None:
        wt = self._child_with_submodule(repo_with_submodule, tmp_path)
        repo_with_submodule.git(
            "config", "submodule.mysub.ignore", "all"
        )  # would hide the dirt from plain status
        (wt / "mysub" / "dirty.txt").write_text("uncommitted")

        with pytest.raises(TreeError) as exc:
            cmd_remove(
                cli_args(branch="child", yes=True, force=False)
            )  # --ignore-submodules=none overrides the config
        assert exc.value.code == 4
        assert wt.exists()

    @pytest.mark.parametrize("deinitialized", [False, True])
    def test_dirty_nested_submodule_refuses(
        self, repo, tmp_path, monkeypatch, deinitialized
    ) -> None:
        allow_file_protocol(monkeypatch)
        # A submodule (mysub) that itself contains a submodule (deep).
        deep = tmp_path / "sub-deep"
        deep.mkdir()
        _git("init", cwd=deep)
        (deep / "d.txt").write_text("deep")
        _git("add", "d.txt", cwd=deep)
        _git("commit", "-m", "deep init", cwd=deep)
        mid = tmp_path / "sub-mid"
        mid.mkdir()
        _git("init", cwd=mid)
        _git("-c", "protocol.file.allow=always", "submodule", "add", str(deep), "deep", cwd=mid)
        _git("commit", "-m", "add deep", cwd=mid)
        repo.git("-c", "protocol.file.allow=always", "submodule", "add", str(mid), "mysub")
        repo.git("commit", "-m", "add mysub")
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        _git("submodule", "update", "--init", "--recursive", cwd=wt)
        assert (wt / "mysub" / "deep" / ".git").exists()

        if deinitialized:
            _git("submodule", "deinit", "deep", cwd=wt / "mysub")
        (wt / "mysub" / "deep" / "dirty.txt").write_text("uncommitted deep work")

        with pytest.raises(TreeError) as exc:
            cmd_remove(cli_args(branch="child", yes=True, force=False))
        assert exc.value.code == 4
        assert wt.exists()

    def test_dirty_submodule_removed_with_force(
        self, repo_with_submodule: RepoHelper, tmp_path, capsys
    ) -> None:
        wt = self._child_with_submodule(repo_with_submodule, tmp_path)
        (wt / "mysub" / "dirty.txt").write_text("uncommitted")

        cmd_remove(cli_args(branch="child", yes=True, force=True))

        assert not wt.exists()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "will destroy uncommitted changes" in captured.err

    def test_refuses_when_cwd_inside_worktree(self, repo, tmp_path, monkeypatch) -> None:
        # A mid-rebase worktree is detached (so the name-based "branch you're on" guard won't
        # fire) yet still tree-mapped, so it WOULD be force-removed out from under a cwd inside
        # it. The path-based cwd guard (which runs before the dirty gate) must stop that.
        repo.commit("shared.txt", "base", "base")
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        (wt / "shared.txt").write_text("child")
        repo.git("add", "shared.txt", cwd=wt)
        repo.git("commit", "-m", "child edits shared", cwd=wt)
        repo.git("branch", "other", "main")
        repo.checkout("other")
        repo.commit("shared.txt", "other", "other edits shared")
        repo.git("rebase", "other", cwd=wt, check=False)  # conflicts -> mid-rebase, detached
        assert _has_active_rebase(wt)
        monkeypatch.chdir(wt)

        with pytest.raises(TreeError) as exc:
            cmd_remove(cli_args(branch="child", yes=True))
        assert exc.value.code == 4
        assert "inside a worktree being removed" in exc.value.message
        assert wt.exists()


class TestBranchSubmoduleInit:
    def test_branch_inits_submodules(self, repo_with_submodule: RepoHelper, tmp_path) -> None:
        wt_path = str(tmp_path / "wt-child")
        cmd_branch(cli_args(command="branch", name="child", path=wt_path))

        assert (Path(wt_path) / "mysub" / ".git").exists()
        assert (Path(wt_path) / "mysub" / "readme.txt").exists()

    def test_branch_no_submodule_init_flag(self, repo_with_submodule: RepoHelper, tmp_path) -> None:
        wt_path = str(tmp_path / "wt-child")
        cmd_branch(cli_args(command="branch", name="child", path=wt_path, no_submodule_init=True))

        assert (Path(wt_path) / "mysub").exists()
        assert not (Path(wt_path) / "mysub" / "readme.txt").exists()


class TestSplitSubmoduleInit:
    """`split` creates a worktree just as `branch` does, so it owes the same init. Skipping it
    was a real bug: `git worktree add` never populates submodules, and a chained split rewinds
    inside the worktree the previous split just made."""

    def _feature(self, repo: RepoHelper) -> tuple[str, str]:
        """feature off main with commits f1,f2,f3, left checked out. Returns f1 and f2."""
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        repo.commit("f1.txt", "f1", "f1")
        c1 = repo.head
        repo.commit("f2.txt", "f2", "f2")
        c2 = repo.head
        repo.commit("f3.txt", "f3", "f3")
        return c1, c2

    def test_split_parent_inits_submodules(
        self, repo_with_submodule: RepoHelper, tmp_path, no_fzf
    ) -> None:
        c1, _c2 = self._feature(repo_with_submodule)

        wt = tmp_path / "wt-earlier"
        cmd_split_parent(
            cli_args(command="split-parent", after=c1, name="earlier", worktree=str(wt))
        )

        assert (wt / "mysub" / ".git").exists()
        assert (wt / "mysub" / "readme.txt").exists()

    def test_split_child_inits_submodules(
        self, repo_with_submodule: RepoHelper, tmp_path, no_fzf
    ) -> None:
        c1, _c2 = self._feature(repo_with_submodule)

        wt = tmp_path / "wt-later"
        cmd_split_child(
            cli_args(command="split-child", yes=True, after=c1, name="later", worktree=str(wt))
        )

        assert (wt / "mysub" / ".git").exists()
        assert (wt / "mysub" / "readme.txt").exists()

    def test_split_parent_no_submodule_init_flag(
        self, repo_with_submodule: RepoHelper, tmp_path, no_fzf
    ) -> None:
        c1, _c2 = self._feature(repo_with_submodule)

        wt = tmp_path / "wt-earlier"
        cmd_split_parent(
            cli_args(
                command="split-parent",
                after=c1,
                name="earlier",
                worktree=str(wt),
                no_submodule_init=True,
            )
        )

        # The split itself still happened, and the submodule directory still exists: what the
        # flag suppresses is only its population, not the worktree or the split.
        assert discover().parent_of["feature"] == "earlier"
        assert (wt / "mysub").exists()
        assert not (wt / "mysub" / ".git").exists()
        assert not (wt / "mysub" / "readme.txt").exists()

    def test_chained_split_survives_submodule_recurse(
        self, repo_with_submodule: RepoHelper, tmp_path, monkeypatch, no_fzf
    ) -> None:
        """The original failure, end to end.

        Split once to make a worktree, then split again from inside it. `submodule.recurse` makes
        the second split's `reset --hard` recurse, which aborts on an unpopulated submodule after
        the index and working tree are already partly rewritten. Repo-local config rather than the
        environment, so it does not collide with `allow_file_protocol`'s GIT_CONFIG_COUNT.
        """
        repo_with_submodule.git("config", "submodule.recurse", "true")
        c1, c2 = self._feature(repo_with_submodule)

        wt = tmp_path / "wt-mid"
        cmd_split_child(
            cli_args(command="split-child", yes=True, after=c1, name="mid", worktree=str(wt))
        )
        assert (wt / "mysub" / ".git").exists()

        monkeypatch.chdir(wt)
        cmd_split_child(
            cli_args(command="split-child", yes=True, after=c2, name="top", no_worktree=True)
        )

        assert repo_with_submodule.git("rev-parse", "mid") == c2
        assert discover().parent_of["top"] == "mid"
        assert repo_with_submodule.git("status", "--porcelain", cwd=wt) == ""

    def test_child_split_refuses_uninitialized_submodules(
        self, repo_with_submodule: RepoHelper, tmp_path, monkeypatch, no_fzf
    ) -> None:
        """A worktree made by plain `git worktree add` is the case the init cannot reach."""
        repo_with_submodule.git("config", "submodule.recurse", "true")
        c1, _c2 = self._feature(repo_with_submodule)
        tip = repo_with_submodule.git("rev-parse", "feature")
        repo_with_submodule.checkout("main")  # free `feature` for a worktree of its own
        wt = repo_with_submodule.worktree("feature", str(tmp_path / "wt-raw"))
        monkeypatch.chdir(wt)

        with pytest.raises(TreeError) as exc:
            cmd_split_child(
                cli_args(command="split-child", yes=True, after=c1, name="later", no_worktree=True)
            )

        assert exc.value.code == 4
        assert "mysub  (uninitialized)" in exc.value.message
        assert "submodule update --init --recursive" in exc.value.message
        # Refused before any mutation, which is the point of a pre-flight.
        assert repo_with_submodule.git("rev-parse", "feature") == tip
        branches = repo_with_submodule.git(
            "for-each-ref", "--format=%(refname:short)", "refs/heads/"
        ).split()
        assert "later" not in branches

    def test_child_split_allows_uninitialized_submodules_without_recurse(
        self, repo_with_submodule: RepoHelper, tmp_path, monkeypatch, no_fzf
    ) -> None:
        """Without `submodule.recurse` the reset succeeds and merely leaves the submodule stale,
        which is a supported choice, so the guard must not block it."""
        c1, _c2 = self._feature(repo_with_submodule)
        repo_with_submodule.checkout("main")
        wt = repo_with_submodule.worktree("feature", str(tmp_path / "wt-raw"))
        monkeypatch.chdir(wt)

        cmd_split_child(
            cli_args(command="split-child", yes=True, after=c1, name="later", no_worktree=True)
        )

        assert repo_with_submodule.git("rev-parse", "feature") == c1
        assert discover().parent_of["later"] == "feature"

    def test_child_split_allows_target_that_predates_the_submodule(
        self, repo: RepoHelper, tmp_path, monkeypatch, no_fzf
    ) -> None:
        """What decides the reset is what the *target* records, not what the worktree holds.

        The split commit here is below the one that added the submodule, so `reset --hard` just
        removes the directory and exits 0. Reading `.gitmodules` off disk instead would see an
        uninitialized submodule at HEAD and refuse a split that works fine.
        """
        allow_file_protocol(monkeypatch)
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        repo.commit("f1.txt", "f1", "f1")  # below the submodule
        c1 = repo.head
        add_submodule(repo, "mysub", tmp_path)  # committed on feature, above c1
        repo.commit("f2.txt", "f2", "f2")
        repo.git("config", "submodule.recurse", "true")
        repo.checkout("main")
        wt = repo.worktree("feature", str(tmp_path / "wt-raw"))
        monkeypatch.chdir(wt)

        cmd_split_child(
            cli_args(command="split-child", yes=True, after=c1, name="later", no_worktree=True)
        )

        assert repo.git("rev-parse", "feature") == c1
        assert discover().parent_of["later"] == "feature"

    def test_child_split_refuses_submodule_the_target_reintroduces(
        self, repo: RepoHelper, tmp_path, monkeypatch, no_fzf
    ) -> None:
        """The mirror image: the submodule is absent from the worktree but recorded by the split
        commit, so the reset would recurse into it and abort. An on-disk scan cannot see this one
        at all, since there is no directory to find."""
        allow_file_protocol(monkeypatch)
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        add_submodule(repo, "mysub", tmp_path)
        c1 = repo.git("rev-parse", "HEAD")  # the split commit: it records the submodule
        repo.git("rm", "-q", "mysub")
        repo.git("commit", "-m", "remove submodule")
        repo.commit("f2.txt", "f2", "f2")
        repo.git("config", "submodule.recurse", "true")
        tip = repo.git("rev-parse", "feature")
        repo.checkout("main")
        wt = repo.worktree("feature", str(tmp_path / "wt-raw"))
        monkeypatch.chdir(wt)
        assert not (wt / "mysub").exists()  # nothing on disk to scan

        with pytest.raises(TreeError) as exc:
            cmd_split_child(
                cli_args(command="split-child", yes=True, after=c1, name="later", no_worktree=True)
            )

        assert exc.value.code == 4
        assert "mysub" in exc.value.message
        assert repo.git("rev-parse", "feature") == tip  # refused before mutating

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_child_split_refuses_corrupted_submodule_pointer(
        self, repo_with_submodule: RepoHelper, tmp_path, monkeypatch, no_fzf, dry_run: bool
    ) -> None:
        """A dangling `.git` pointer aborts the reset too, so existence alone is not the test.

        This is the state the original bug left behind, which made the retry crash in
        `git status` rather than refuse, so the refusal has to cover it and point at `rebuild`
        (an init can fail outright on a half-created gitdir).
        """
        c1, _c2 = self._feature(repo_with_submodule)
        repo_with_submodule.git("config", "submodule.recurse", "true")
        tip = repo_with_submodule.git("rev-parse", "feature")
        repo_with_submodule.checkout("main")
        wt = repo_with_submodule.worktree("feature", str(tmp_path / "wt-raw"))
        _git("submodule", "update", "--init", "--recursive", cwd=wt)
        corrupt_submodule(wt, "mysub")
        monkeypatch.chdir(wt)

        with pytest.raises(TreeError) as exc:
            cmd_split_child(
                cli_args(
                    command="split-child",
                    yes=True,
                    dry_run=dry_run,
                    after=c1,
                    name="later",
                    no_worktree=True,
                )
            )

        assert exc.value.code == 4
        assert "corrupted" in exc.value.message
        assert "git tree rebuild feature" in exc.value.message
        assert repo_with_submodule.git("rev-parse", "feature") == tip


class TestWorktreeCreationInitsSubmodules:
    """One shared contract for every command that creates a worktree, so the next one that
    forgets fails here rather than in a user's chained split. `git worktree add` populates no
    submodules on any git version, so each caller has to."""

    @pytest.mark.parametrize("command", ["branch", "split-parent", "split-child", "rebuild"])
    def test_new_worktree_has_initialized_submodules(
        self, command: str, repo_with_submodule: RepoHelper, tmp_path, no_fzf
    ) -> None:
        wt = tmp_path / f"wt-{command}"

        if command == "branch":
            cmd_branch(cli_args(command="branch", name="child", path=str(wt)))
        elif command in ("split-parent", "split-child"):
            repo_with_submodule.branch("feature", parent="main")
            repo_with_submodule.checkout("feature")
            repo_with_submodule.commit("f1.txt", "f1", "f1")
            c1 = repo_with_submodule.head
            repo_with_submodule.commit("f2.txt", "f2", "f2")
            if command == "split-parent":
                cmd_split_parent(
                    cli_args(command="split-parent", after=c1, name="earlier", worktree=str(wt))
                )
            else:
                cmd_split_child(
                    cli_args(
                        command="split-child", yes=True, after=c1, name="later", worktree=str(wt)
                    )
                )
        else:
            repo_with_submodule.branch("child", parent="main")
            wt = repo_with_submodule.worktree("child", str(wt))
            _git("submodule", "update", "--init", "--recursive", cwd=wt)
            corrupt_submodule(wt, "mysub")
            cmd_rebuild(cli_args(branch="child", yes=True, force=True))

        assert (wt / "mysub" / ".git").exists()
        assert (wt / "mysub" / "readme.txt").exists()


class TestPropagateSubmoduleHealth:
    def test_propagate_detects_unhealthy_submodule(
        self, repo_with_submodule: RepoHelper, tmp_path
    ) -> None:
        repo_with_submodule.branch("child", parent="main")
        wt = repo_with_submodule.worktree("child", str(tmp_path / "wt-child"))
        _git("submodule", "update", "--init", "--recursive", cwd=wt)

        repo_with_submodule.checkout("main")
        repo_with_submodule.commit("extra.txt", "extra", "advance main")

        corrupt_submodule(wt, "mysub")

        with pytest.raises(TreeError) as exc:
            cmd_propagate(cli_args(dry_run=False, no_auto_rerere=False, branch=None, yes=True))
        assert "corrupted submodule state" in exc.value.message
        assert "git tree rebuild" in exc.value.message

    @pytest.mark.parametrize(
        ("command", "branch"),
        [(cmd_propagate, "main"), (cmd_continue, "main"), (cmd_continue, "child")],
    )
    def test_submodule_health_checked_before_clean_state(
        self, repo_with_submodule: RepoHelper, tmp_path, command, branch
    ) -> None:
        """Ordering invariant: the submodule-health gate runs before the clean-state gate
        (git status crashes on a corrupted submodule). A worktree that is BOTH mid-rebase
        AND has a corrupted submodule must report the submodule problem, not the rebase."""
        repo_with_submodule.branch("child", parent="main")
        wt = repo_with_submodule.worktree("child", str(tmp_path / "wt-child"))
        _git("submodule", "update", "--init", "--recursive", cwd=wt)

        # Leave child's worktree mid-rebase (an unclean state the clean gate would flag).
        (wt / "z.txt").write_text("child")
        repo_with_submodule.git("add", "z.txt", cwd=wt)
        repo_with_submodule.git("commit", "-m", "child z", cwd=wt)
        repo_with_submodule.git("branch", "other", "main")
        repo_with_submodule.checkout("other")
        repo_with_submodule.commit("z.txt", "other", "other z")
        repo_with_submodule.git(
            "rebase", "other", cwd=wt, check=False
        )  # conflicts, leaves rebase in progress
        assert _has_active_rebase(wt)

        corrupt_submodule(wt, "mysub")

        with pytest.raises(TreeError) as exc:
            command(cli_args(branch=branch))
        assert "corrupted submodule state" in exc.value.message  # health gate won
        assert "rebase in progress" not in exc.value.message  # clean gate never got to report

    def test_propagate_passes_with_uninitialized_submodules(
        self, repo_with_submodule: RepoHelper, tmp_path
    ) -> None:
        """Uninitialized submodules (no .git) should NOT block propagate."""
        repo_with_submodule.branch("child", parent="main")
        repo_with_submodule.worktree("child", str(tmp_path / "wt-child"))

        repo_with_submodule.checkout("main")
        repo_with_submodule.commit("extra.txt", "extra", "advance main")

        cmd_propagate(cli_args(dry_run=False, no_auto_rerere=False, branch=None, yes=True))
        log = _git("log", "--oneline", "child", cwd=repo_with_submodule.work)
        assert "advance main" in log


class TestRebaseSubmoduleHealth:
    """Coverage gap #1: cmd_rebase health check (both branch and descendants)."""

    def test_rebase_detects_unhealthy_submodule_on_descendant(
        self, repo_with_submodule: RepoHelper, tmp_path, monkeypatch
    ) -> None:
        repo_with_submodule.branch("child", parent="main")
        wt_child = repo_with_submodule.worktree("child", str(tmp_path / "wt-child"))
        (wt_child / "c.txt").write_text("c")
        _git("add", "c.txt", cwd=wt_child)
        _git("commit", "-m", "child work", cwd=wt_child)

        # Create grandchild
        _git("branch", "grandchild", cwd=wt_child)
        repo_with_submodule.set_parent("grandchild", "child")
        wt_grand = repo_with_submodule.worktree("grandchild", str(tmp_path / "wt-grand"))
        _git("submodule", "update", "--init", "--recursive", cwd=wt_grand)
        (wt_grand / "g.txt").write_text("g")
        _git("add", "g.txt", cwd=wt_grand)
        _git("commit", "-m", "grand work", cwd=wt_grand)

        corrupt_submodule(wt_grand, "mysub")
        monkeypatch.chdir(wt_child)

        with pytest.raises(TreeError) as exc:
            cmd_rebase(
                cli_args(
                    command="rebase",
                    target="main",
                    dry_run=False,
                    no_auto_rerere=False,
                    yes=True,
                )
            )
        assert "corrupted submodule state" in exc.value.message
        assert "grandchild" in exc.value.message

    def test_rebase_detects_unhealthy_submodule_on_branch(
        self, repo_with_submodule: RepoHelper, tmp_path, monkeypatch
    ) -> None:
        # cmd_rebase health-checks the branch itself, a distinct call site from the
        # descendant check above (and one propagate never exercises).
        repo_with_submodule.branch("child", parent="main")
        wt = repo_with_submodule.worktree("child", str(tmp_path / "wt-child"))
        _git("submodule", "update", "--init", "--recursive", cwd=wt)
        (wt / "c.txt").write_text("c")
        _git("add", "c.txt", cwd=wt)
        _git("commit", "-m", "child work", cwd=wt)

        corrupt_submodule(wt, "mysub")
        monkeypatch.chdir(wt)

        with pytest.raises(TreeError) as exc:
            cmd_rebase(
                cli_args(
                    command="rebase",
                    target="main",
                    dry_run=False,
                    no_auto_rerere=False,
                    yes=True,
                )
            )
        assert "corrupted submodule state" in exc.value.message


class TestCheckSubmoduleHealth:
    """Coverage gaps #2, #3, #9: unit tests for _check_submodule_health paths."""

    def test_healthy_git_directory(self, tmp_path) -> None:
        """Gap #2: .git is a directory containing HEAD (old-style layout)."""
        sub = tmp_path / "mysub"
        sub.mkdir()
        dot_git = sub / ".git"
        dot_git.mkdir()
        (dot_git / "HEAD").write_text("ref: refs/heads/main\n")

        assert _check_submodule_health(tmp_path, "mysub") is True

    def test_unhealthy_git_directory_missing_head(self, tmp_path) -> None:
        """Gap #2 inverse: .git directory exists but HEAD is missing."""
        sub = tmp_path / "mysub"
        sub.mkdir()
        (sub / ".git").mkdir()

        assert _check_submodule_health(tmp_path, "mysub") is False

    def test_healthy_relative_gitdir_pointer(self, tmp_path) -> None:
        """Gap #3: .git file with relative gitdir: path that resolves correctly."""
        sub = tmp_path / "mysub"
        sub.mkdir()
        # Simulate the real layout: gitdir points to ../../.git/modules/mysub
        modules_dir = tmp_path / ".git" / "modules" / "mysub"
        modules_dir.mkdir(parents=True)
        (modules_dir / "HEAD").write_text("ref: refs/heads/main\n")

        (sub / ".git").write_text("gitdir: ../.git/modules/mysub\n")

        assert _check_submodule_health(tmp_path, "mysub") is True

    def test_unhealthy_relative_gitdir_pointer(self, tmp_path) -> None:
        """Relative gitdir: resolves to a dir but HEAD is missing."""
        sub = tmp_path / "mysub"
        sub.mkdir()
        modules_dir = tmp_path / ".git" / "modules" / "mysub"
        modules_dir.mkdir(parents=True)
        # No HEAD file

        (sub / ".git").write_text("gitdir: ../.git/modules/mysub\n")

        assert _check_submodule_health(tmp_path, "mysub") is False

    def test_uninitialized_submodule_is_healthy(self, tmp_path) -> None:
        """No .git at all — treated as uninitialized, not corrupted."""
        sub = tmp_path / "mysub"
        sub.mkdir()

        assert _check_submodule_health(tmp_path, "mysub") is True

    def test_unreadable_git_file(self, tmp_path) -> None:
        """Gap #9: .git file exists but is unreadable (OSError)."""
        sub = tmp_path / "mysub"
        sub.mkdir()
        dot_git = sub / ".git"
        dot_git.write_text("gitdir: somewhere\n")
        os.chmod(str(dot_git), 0o000)

        try:
            assert _check_submodule_health(tmp_path, "mysub") is False
        finally:
            os.chmod(str(dot_git), 0o644)

    def test_git_file_no_gitdir_prefix(self, tmp_path) -> None:
        """.git file exists but content doesn't start with 'gitdir: '."""
        sub = tmp_path / "mysub"
        sub.mkdir()
        (sub / ".git").write_text("garbage content\n")

        assert _check_submodule_health(tmp_path, "mysub") is False


class TestSubmodulePaths:
    """Coverage gaps #7, #8: _submodule_paths edge cases."""

    def test_no_gitmodules_file(self, tmp_path) -> None:
        """Gap #8: worktree has no .gitmodules — returns empty list."""
        assert _submodule_paths(tmp_path) == []

    def test_filters_nonexistent_paths(self, tmp_path) -> None:
        """Gap #7: .gitmodules lists paths that don't exist on disk."""
        (tmp_path / ".gitmodules").write_text(
            '[submodule "exists"]\n'
            "    path = exists\n"
            "    url = https://example.com/exists.git\n"
            '[submodule "ghost"]\n'
            "    path = ghost\n"
            "    url = https://example.com/ghost.git\n"
        )
        (tmp_path / "exists").mkdir()
        # "ghost" dir intentionally not created

        result = _submodule_paths(tmp_path)
        assert result == ["exists"]

    def test_undecodable_path_and_gitdir(self, tmp_path) -> None:
        name = os.fsdecode(b"sub\xff")
        (tmp_path / ".gitmodules").write_bytes(b'[submodule "sub"]\n    path = sub\xff\n')
        sub = tmp_path / name
        sub.mkdir()
        (sub / ".git").write_bytes(b"gitdir: ../modules/sub\xff\n")
        target = tmp_path / "modules" / name
        target.mkdir(parents=True)
        (target / "HEAD").write_text("ref: refs/heads/main\n")

        assert _submodule_paths(tmp_path) == [name]
        assert _check_submodule_health(tmp_path, name)

    def test_handles_percent_in_paths(self, tmp_path) -> None:
        """Regression: configparser with interpolation would crash on % chars."""
        (tmp_path / ".gitmodules").write_text(
            '[submodule "weird"]\n    path = 100%done\n    url = https://example.com/weird.git\n'
        )
        (tmp_path / "100%done").mkdir()

        result = _submodule_paths(tmp_path)
        assert result == ["100%done"]


class TestForceRemoveWorktree:
    """Coverage gaps #4, #5: _force_remove_worktree fallback and failure paths."""

    def test_refuses_main_worktree(self, repo: RepoHelper, monkeypatch) -> None:
        repo.branch("child", parent="main")
        repo.checkout("child")
        monkeypatch.chdir(repo.worktree("main"))
        refs = repo.git("show-ref")

        with pytest.raises(TreeError) as exc:
            inspect_removal_target(repo.work, "child")

        assert exc.value.code == 4
        assert str(repo.work) in exc.value.message
        assert repo.git("show-ref") == refs

    @pytest.mark.parametrize(
        "case", ["wrong-branch", "unregistered", "git-directory", "git-symlink", "locked"]
    )
    def test_refuses_unsafe_fallback(self, repo: RepoHelper, case: str) -> None:
        repo.branch("child", parent="main")
        wt = repo.worktree("child")
        if case == "unregistered":
            wt = wt.rename(wt.with_name("unregistered"))
        if case == "locked":
            repo.git("worktree", "lock", str(wt))
        if case == "git-directory":
            (wt / ".git").unlink()
            (wt / ".git").mkdir()
        elif case == "git-symlink":
            target = wt.parent / "git-file"
            target.write_text("garbage\n")
            (wt / ".git").unlink()
            (wt / ".git").symlink_to(target)
        else:
            (wt / ".git").write_text("garbage\n")
        repo.dirty(cwd=wt)

        with pytest.raises(TreeError) as exc:
            inspect_removal_target(wt, "main" if case == "wrong-branch" else "child")

        assert exc.value.code == 4
        assert str(wt) in exc.value.message
        assert (wt / "dirty.txt").read_text() == "dirty"

    def test_fallback_rmtree_when_git_remove_fails(self, repo: RepoHelper, tmp_path) -> None:
        """Fallback deregisters only the target, even with another worktree missing."""
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        repo.branch("other")
        other = repo.worktree("other")
        shutil.rmtree(other)

        # Corrupt the worktree's .git file so `git worktree remove --force` fails
        (wt / ".git").unlink()
        (wt / ".git").write_text("garbage\n")

        _force_remove_worktree(inspect_removal_target(wt, "child"))
        assert not wt.exists()
        worktrees = repo.git("worktree", "list", "--porcelain")
        assert str(wt) not in worktrees
        assert str(other) in worktrees

    def test_raises_when_worktree_still_registered(self, repo: RepoHelper) -> None:
        if os.geteuid() == 0:
            pytest.skip("root ignores directory permissions")
        repo.branch("child", parent="main")
        wt = repo.worktree("child")
        gitdir = Path(repo.git("rev-parse", "--absolute-git-dir", cwd=wt))
        (wt / ".git").write_text("garbage\n")
        gitdir.chmod(0o500)
        try:
            with pytest.raises(TreeError) as exc:
                _force_remove_worktree(inspect_removal_target(wt, "child"))
        finally:
            gitdir.chmod(0o700)

        assert exc.value.code == 1
        assert "Could not fully deregister" in exc.value.message
        assert not wt.exists()
        assert str(wt) in repo.git("worktree", "list", "--porcelain")


class TestRebuildCwdGuard:
    """Coverage gap #6: cmd_rebuild refuses when cwd is inside target worktree."""

    def test_rebuild_refuses_from_subdirectory_of_worktree(
        self, repo: RepoHelper, tmp_path, monkeypatch
    ) -> None:
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        subdir = wt / "deep" / "nested"
        subdir.mkdir(parents=True)

        monkeypatch.chdir(subdir)

        with pytest.raises(TreeError) as exc:
            cmd_rebuild(cli_args(branch="child", yes=True, force=False))
        assert "inside its worktree" in exc.value.message


class TestRebuildCorruptedGitStatus:
    """A worktree rebuild cannot inspect is one it refuses to delete without --force."""

    def test_rebuild_refuses_when_git_status_crashes(self, repo: RepoHelper, tmp_path) -> None:
        """A worktree too broken to inspect is not a worktree that is safe to delete.

        Rebuild removes the directory outright, so "cannot prove it is clean" must not read as
        "is clean", which is the posture `remove` takes. `--force` is the way through, once the user
        has rescued anything they need.
        """
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        (wt / "keepme.txt").write_text("uncommitted work git status cannot report")

        # Corrupt so git status fails (CalledProcessError)
        (wt / ".git").unlink()
        (wt / ".git").write_text("garbage\n")

        with pytest.raises(TreeError) as exc:
            cmd_rebuild(cli_args(branch="child", yes=True, force=False))
        assert exc.value.code == 4
        assert (wt / "keepme.txt").exists()

    def test_rebuild_force_proceeds_when_git_status_crashes(
        self, repo: RepoHelper, tmp_path
    ) -> None:
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        (wt / ".git").unlink()
        (wt / ".git").write_text("garbage\n")

        cmd_rebuild(cli_args(branch="child", yes=True, force=True))
        assert wt.exists()
        assert (wt / "init.txt").exists()


class TestSubmoduleInitFailure:
    """Init failures must be honest: rebuild (whose job is submodule health) errors; branch
    (which created the worktree successfully) warns but succeeds."""

    def test_rebuild_errors_when_submodule_init_fails(
        self, repo_with_submodule: RepoHelper, tmp_path, monkeypatch, capsys
    ) -> None:
        repo_with_submodule.branch("child", parent="main")
        wt = repo_with_submodule.worktree("child", str(tmp_path / "wt-child"))
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "never")  # block the re-init's file:// clone

        with pytest.raises(TreeError) as exc:
            cmd_rebuild(cli_args(branch="child", yes=True, force=True))
        assert exc.value.code == 1
        assert "submodule init failed" in exc.value.message
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "is healthy" not in captured.err  # never claims health it didn't verify
        assert wt.exists()  # the worktree was still recreated

    def test_branch_warns_but_succeeds_when_submodule_init_fails(
        self, repo_with_submodule: RepoHelper, tmp_path, monkeypatch, capsys
    ) -> None:
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "never")  # block the init's file:// clone

        wt_path = str(tmp_path / "wt-child")
        cmd_branch(cli_args(command="branch", name="child", path=wt_path))
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Warning: submodule init did not complete" in captured.err
        assert "Created branch 'child'" in captured.err  # branch creation still succeeded
        assert Path(wt_path).exists()


class TestUnparseableGitmodules:
    """git accepts a repeated `[submodule "x"]` section; configparser does not.

    Left uncaught it escaped `main()`'s handlers, giving a traceback and no JSON envelope. It
    must also fail closed in the removal gate: a `.gitmodules` we cannot read is not proof that
    there is no submodule work to lose.
    """

    def _repo_with_bad_gitmodules(self, repo: RepoHelper, tmp_path) -> Path:
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        (wt / ".gitmodules").write_text(
            '[submodule "x"]\n\tpath = x\n[submodule "x"]\n\tpath = x\n'
        )
        repo.git("add", ".gitmodules", cwd=wt)
        repo.git("commit", "-m", "duplicate submodule sections", cwd=wt)
        return wt

    def test_remove_refuses_rather_than_crashing(self, repo: RepoHelper, tmp_path) -> None:
        wt = self._repo_with_bad_gitmodules(repo, tmp_path)
        with pytest.raises(TreeError) as exc:
            cmd_remove(cli_args(branch="child", yes=True))
        assert exc.value.code == 4
        # It has to be the removal gate refusing, not `_submodule_paths`' own error escaping
        # through it: only the gate names the branch, and only the gate fails closed by design.
        assert exc.value.branches == ["child"]
        assert wt.exists()

    def test_json_mode_reports_an_envelope(self, repo: RepoHelper, tmp_path, capsys) -> None:
        """The parse error used to escape `main()` entirely, giving a traceback and no envelope."""
        self._repo_with_bad_gitmodules(repo, tmp_path)
        with pytest.raises(SystemExit):
            main(["remove", "child", "--json", "-y"])

        envelope = json.loads(capsys.readouterr().out)
        assert envelope["ok"] is False
        assert envelope["error"]["code"] == 4

    def test_propagate_dry_run_warns_and_exits_cleanly(
        self, repo: RepoHelper, tmp_path, capsys
    ) -> None:
        wt = self._repo_with_bad_gitmodules(repo, tmp_path)
        main(["propagate", "main", "--dry-run"])
        err = capsys.readouterr().err
        assert err.count("Warning: skipping submodule health check for 'child':") == 1
        assert str(wt / ".gitmodules") in err

    def test_refusal_names_the_real_cause(self, repo: RepoHelper, tmp_path) -> None:
        self._repo_with_bad_gitmodules(repo, tmp_path)
        with pytest.raises(TreeError) as exc:
            cmd_remove(cli_args(branch="child", yes=True))

        assert ".gitmodules" in exc.value.message
        assert "Uncommitted changes" not in exc.value.message


class TestRemoveForceOnCorruptedSubmodule:
    def test_force_removes_a_worktree_with_a_corrupted_submodule(
        self, repo_with_submodule: RepoHelper, tmp_path
    ) -> None:
        repo_with_submodule.branch("child", parent="main")
        wt = repo_with_submodule.worktree("child", str(tmp_path / "wt-child"))
        _git("submodule", "update", "--init", "--recursive", cwd=wt)
        corrupt_submodule(wt, "mysub")

        cmd_remove(cli_args(branch="child", yes=True, force=True))

        assert not wt.exists()
        assert "child" not in discover().parent_of


@pytest.mark.parametrize("command", ["remove", "rebuild"])
@pytest.mark.parametrize(
    ("case", "cause"),
    [
        ("dirty", "Uncommitted changes"),
        ("deinitialized", "uninitialized submodule"),
        ("dangling", "Cannot inspect submodule"),
        ("invalid-utf8", "Cannot inspect submodule"),
        ("unreadable", "Unreadable .gitmodules"),
        ("status", "Cannot verify git status"),
        ("assume-unchanged", "assume-unchanged"),
        ("skip-worktree", "skip-worktree"),
    ],
)
def test_worktree_hazards(repo_with_submodule, command, case, cause, capsys, monkeypatch):
    repo = repo_with_submodule
    repo.branch("child", parent="main")
    wt = repo.worktree("child")
    sub = wt / "mysub"
    precious = sub / "notes.txt"
    if case in ("dangling", "invalid-utf8"):
        _git("submodule", "update", "--init", cwd=wt)
        precious = sub / "readme.txt"
        if case == "dangling":
            corrupt_submodule(wt, "mysub")
        else:
            (sub / ".git").write_bytes(b"gitdir: /bad-\xff\n")
        assert not _check_submodule_health(wt, "mysub")
    elif case == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root ignores file permissions")
        repo.git("update-index", "--assume-unchanged", ".gitmodules", cwd=wt)
        (wt / ".gitmodules").chmod(0)
    elif case in ("assume-unchanged", "skip-worktree"):
        precious = wt / "init.txt"
        repo.git("update-index", f"--{case}", precious.name, cwd=wt)
    elif case in ("dirty", "status"):
        precious = wt / "notes.txt"
        if case == "status":
            repo.git("config", "status.relativePaths", "invalid")
    precious.write_text("unsaved")
    refs = repo.git("show-ref")
    worktrees = repo.git("worktree", "list", "--porcelain")

    with pytest.raises(SystemExit) as exc:
        main([command, "child", "--json", "-y"])

    assert exc.value.code == 4
    refusal = json.loads(capsys.readouterr().out)["error"]["message"]
    assert cause in refusal and "--force" in refusal
    assert "'child'" in refusal and str(wt) in refusal
    assert precious.read_text() == "unsaved"
    assert repo.git("worktree", "list", "--porcelain") == worktrees
    assert discover().parent_of == {"child": "main"}
    assert repo.git("show-ref") == refs

    monkeypatch.setattr("builtins.input", lambda _: "y")
    main([command, "child", "--force"])

    warning, execution = capsys.readouterr().err.split("[y/N]")
    assert "git worktree remove" in execution
    assert "Warning: --force will" in warning
    assert cause in warning and str(wt) in warning
    assert repo.git("show-ref") == refs
    if command == "remove":
        assert not wt.exists()
        assert "child" not in discover().parent_of
    else:
        assert discover().parent_of == {"child": "main"}
        assert repo.git("rev-parse", "HEAD", cwd=wt) == repo.git("rev-parse", "child")
        assert (sub / "readme.txt").read_text() == "sub content"
        assert (wt / "init.txt").read_text() == (repo.work / "init.txt").read_text()
        assert not (wt / "notes.txt").exists()
        assert not (sub / "notes.txt").exists()


@pytest.mark.parametrize("command", ["remove", "rebuild"])
def test_submodule_work_created_during_confirmation(
    repo_with_submodule, command, monkeypatch, capsys
):
    repo = repo_with_submodule
    repo.branch("child", parent="main")
    wt = repo.worktree("child")
    notes = wt / "mysub" / "notes.txt"

    def save_notes(_):
        notes.write_text("unsaved")
        return "y"

    monkeypatch.setattr("builtins.input", save_notes)
    with pytest.raises(SystemExit) as exc:
        main([command, "child"])

    assert exc.value.code == 4
    assert "uninitialized submodule" in capsys.readouterr().err
    assert notes.read_text() == "unsaved"
    assert discover().parent_of == {"child": "main"}


@pytest.mark.parametrize("command", ["remove", "rebuild"])
def test_force_warns_about_changed_gitlink_despite_assume_unchanged(
    repo_with_submodule, tmp_path, command, capsys
):
    repo = repo_with_submodule
    add_submodule(repo, "second", tmp_path)
    repo.branch("child", parent="main")
    wt = repo.worktree("child")
    repo.git("submodule", "update", "--init", cwd=wt)
    repo.git("update-index", "--assume-unchanged", "init.txt", cwd=wt)
    second = wt / "second"
    (second / "readme.txt").write_text("new version")
    repo.git("commit", "-am", "advance second", cwd=second)
    assert repo.git("status", "--porcelain", cwd=second) == ""
    assert repo.git("status", "--porcelain", cwd=wt) == "M second"

    main([command, "child", "--force", "-y"])

    warning, _ = capsys.readouterr().err.split("+ git worktree remove", 1)
    assert "init.txt (assume-unchanged)" in warning
    assert f"Uncommitted changes: {wt}" in warning


@pytest.mark.parametrize("command", ["remove", "rebuild"])
def test_dangling_skip_worktree_symlink_requires_force(repo, command, capsys):
    repo.branch("child", parent="main")
    wt = repo.worktree("child")
    link = wt / "init.txt"
    repo.git("update-index", "--skip-worktree", link.name, cwd=wt)
    link.unlink()
    link.symlink_to("missing")

    with pytest.raises(SystemExit) as exc:
        main([command, "child", "-y"])

    assert exc.value.code == 4
    assert "init.txt (skip-worktree)" in capsys.readouterr().err
    assert link.readlink() == Path("missing")

    main([command, "child", "--force", "-y"])
    assert "init.txt (skip-worktree)" in capsys.readouterr().err
    assert not link.is_symlink()
