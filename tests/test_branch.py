from __future__ import annotations

import shlex

import pytest

from git_tree._cmd_branch import cmd_branch
from git_tree._errors import TreeError
from git_tree._graph import discover

from .conftest import RepoHelper, _git, cli_args


def _ns(command: str = "branch", **kwargs: str) -> object:
    return cli_args(command=command, **kwargs)


class TestBranch:
    def test_creates_branch_with_parent_config(self, repo: RepoHelper, tmp_path) -> None:
        head_before = repo.head
        cmd_branch(_ns(name="child", path=str(tmp_path / "wt-child")))
        graph = discover()
        assert graph.parent_of["child"] == "main"
        assert repo.git("rev-parse", "child") == head_before
        assert "child" in repo.git("worktree", "list", "--porcelain")

    def test_worktree_add_failure_raises(self, repo: RepoHelper, tmp_path) -> None:
        # A path that already exists as a file makes `git worktree add` fail; cmd_branch
        # must surface that as a clear error and not register a half-created branch.
        bad_path = tmp_path / "exists"
        bad_path.write_text("not a directory")

        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="child", path=str(bad_path)))

        assert "Failed to create worktree" in exc.value.message
        assert "child" not in discover().parent_of


class TestBranchExisting:
    def test_adopts_existing_untracked_branch(self, repo: RepoHelper, tmp_path) -> None:
        repo.git("branch", "feature")  # exists on main, not in the tree
        cmd_branch(_ns(name="feature", path=str(tmp_path / "wt-feature")))
        graph = discover()
        assert graph.parent_of["feature"] == "main"
        assert "branch refs/heads/feature" in repo.git("worktree", "list", "--porcelain")
        assert repo.git("config", "branch.feature.tree-fork-commit") == repo.git(
            "merge-base", "main", "feature"
        )

    def test_already_tracked_branch_raises_keeps_parent(self, repo: RepoHelper, tmp_path) -> None:
        repo.branch("base", parent="main")  # tracked under main
        repo.git("branch", "other")
        repo.checkout("other")  # a wrongful re-parent would point base at `other`
        target = tmp_path / "Sam's café"
        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="base", path=str(target)))
        command = exc.value.message.split("`")[1]
        assert shlex.split(command) == ["git", "worktree", "add", str(target), "base"]
        assert discover().parent_of["base"] == "main"  # parent unchanged
        assert not target.exists()  # no worktree created

    def test_root_with_child_raises(self, repo: RepoHelper, tmp_path) -> None:
        repo.git("branch", "rootb")  # rootb has no tree-parent ...
        repo.branch("childb", parent="rootb")  # ... but is childb's parent, so it's in the tree
        target = tmp_path / "wt-rootb"
        with pytest.raises(TreeError):
            cmd_branch(_ns(name="rootb", path=str(target)))
        graph = discover()
        assert "rootb" not in graph.parent_of
        assert graph.parent_of["childb"] == "rootb"
        assert not target.exists()

    def test_adopts_non_descendant_with_warning(self, repo: RepoHelper, capsys, tmp_path) -> None:
        repo.git("branch", "feature")
        repo.checkout("feature")
        repo.commit("x.txt", "x", "diverge on feature")
        repo.checkout("main")
        repo.commit("m2.txt", "m2", "advance main")
        # On main; feature shares only the initial commit with main's tip.
        cmd_branch(_ns(name="feature", path=str(tmp_path / "wt-feature")))
        assert discover().parent_of["feature"] == "main"
        assert "does not appear to descend" in capsys.readouterr().err
        fork = repo.git("config", "branch.feature.tree-fork-commit")
        assert fork == repo.git("merge-base", "main", "feature")
        assert fork != repo.git("rev-parse", "main")  # the merge-base, not the parent tip

    def test_no_common_history_raises_no_worktree(self, repo: RepoHelper, tmp_path) -> None:
        orphan_wt = tmp_path / "orphan-wt"
        repo.git("worktree", "add", "--detach", str(orphan_wt))
        _git("checkout", "--orphan", "orphan", cwd=orphan_wt)
        (orphan_wt / "o.txt").write_text("orphan")
        _git("add", "o.txt", cwd=orphan_wt)
        _git("commit", "-m", "orphan root", cwd=orphan_wt)
        repo.git("worktree", "remove", str(orphan_wt))

        target = tmp_path / "wt-orphan"
        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="orphan", path=str(target)))
        assert "No common history" in exc.value.message
        assert not target.exists()  # validated before the worktree is created

    def test_self_branch_raises(self, repo: RepoHelper, tmp_path) -> None:
        target = tmp_path / "wt-main"
        with pytest.raises(TreeError):
            cmd_branch(_ns(name="main", path=str(target)))
        assert "main" not in discover().parent_of
        assert not target.exists()

    def test_adopt_branch_checked_out_elsewhere_raises_unregistered(
        self, repo: RepoHelper, tmp_path
    ) -> None:
        # A branch already checked out in another worktree can't get a second worktree;
        # the failed `worktree add` must leave no tree-config edge behind (it runs before
        # _register_child).
        repo.git("branch", "feature")
        repo.worktree("feature")  # feature now checked out in its own worktree
        target = tmp_path / "second-feature-wt"
        with pytest.raises(TreeError):
            cmd_branch(_ns(name="feature", path=str(target)))
        assert "feature" not in discover().parent_of
        assert not target.exists()

    def test_tag_name_creates_new_branch(self, repo: RepoHelper, tmp_path) -> None:
        repo.git("tag", "v1")  # a tag, not a branch — must not hijack the adopt path
        cmd_branch(_ns(name="v1", path=str(tmp_path / "wt-v1")))
        # Took the new-branch path: a real branch refs/heads/v1 was created at main's tip
        # and registered under main. (discover() can't be used here — a same-named tag and
        # branch make %(refname:short) ambiguous, a separate git quirk.)
        assert repo.git("rev-parse", "refs/heads/v1") == repo.git("rev-parse", "main")
        assert repo.git("config", "branch.v1.tree-parent-branch") == "main"


class TestBranchParentFlag:
    def test_parent_flag_overrides_current_branch(self, repo: RepoHelper, tmp_path) -> None:
        # On main; `other` has its own worktree and a commit main doesn't have, so forking
        # from the wrong base (cwd's HEAD) is distinguishable from forking from `--parent`.
        repo.branch("other", parent="main")
        wt_other = repo.worktree("other")
        (wt_other / "o.txt").write_text("o")
        repo.git("add", "o.txt", cwd=wt_other)
        repo.git("commit", "-m", "diverge on other", cwd=wt_other)

        cmd_branch(_ns(name="child", path=str(tmp_path / "wt-child"), parent="other"))
        graph = discover()
        assert graph.parent_of["child"] == "other"
        assert repo.git("rev-parse", "child") == repo.git("rev-parse", "other")

    def test_parent_flag_nonexistent_branch_raises(self, repo: RepoHelper, tmp_path) -> None:
        target = tmp_path / "wt-child"
        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="child", path=str(target), parent="nope"))
        assert "No such branch" in exc.value.message
        assert "child" not in discover().parent_of
        assert not target.exists()

    def test_parent_flag_branch_without_worktree_raises(self, repo: RepoHelper, tmp_path) -> None:
        repo.git("branch", "no-wt")  # exists, but never given a worktree
        target = tmp_path / "wt-child"
        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="child", path=str(target), parent="no-wt"))
        assert "worktree" in exc.value.message
        assert "child" not in discover().parent_of
        assert not target.exists()

    def test_parent_flag_root_branch_with_worktree_succeeds(
        self, repo: RepoHelper, tmp_path, monkeypatch
    ) -> None:
        # Run from a non-main worktree, forking from main: proves the worktree lookup for a
        # root branch (no BranchInfo, only graph.worktree_of) works through --parent too.
        repo.branch("other", parent="main")
        wt_other = repo.worktree("other")
        monkeypatch.chdir(wt_other)

        cmd_branch(_ns(name="child", path=str(tmp_path / "wt-child"), parent="main"))
        assert discover().parent_of["child"] == "main"
        assert repo.git("rev-parse", "child") == repo.git("rev-parse", "main")
