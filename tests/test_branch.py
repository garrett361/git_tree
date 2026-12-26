from __future__ import annotations

import json
import re
import shlex
import subprocess

import pytest

from git_tree._cmd_branch import cmd_branch
from git_tree._errors import TreeError
from git_tree._graph import discover
from git_tree.cli import main

from .conftest import RepoHelper, _git, cli_args


def _ns(command: str = "branch", **kwargs: str) -> object:
    return cli_args(command=command, **kwargs)


class TestBranch:
    def test_creates_branch_with_parent_config(self, repo: RepoHelper, tmp_path) -> None:
        repo.git("tag", "main")
        repo.commit("parent")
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
    def test_refuses_existing_untracked_branch_and_guides_adoption(
        self, repo: RepoHelper, tmp_path
    ) -> None:
        repo.git("branch", "feature")
        target = tmp_path / "wt-feature"
        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="feature", path=str(target)))

        assert exc.value.code == 4
        assert exc.value.remedy is None
        commands = [shlex.split(cmd) for cmd in re.findall(r"`([^`]+)`", exc.value.message)]
        assert commands == [
            ["git", "worktree", "add", str(target), "feature"],
            ["git", "tree", "attach", "main", "feature"],
        ]
        assert "feature" not in discover().parent_of
        assert repo.git("config", "--get", "branch.feature.tree-fork-commit", check=False) == ""
        assert not target.exists()

        for cmd in commands:
            subprocess.run(cmd, cwd=repo.work, check=True, capture_output=True, text=True)
        graph = discover()
        assert graph.parent_of["feature"] == "main"
        assert "branch refs/heads/feature" in repo.git("worktree", "list", "--porcelain")
        assert repo.git("config", "branch.feature.tree-fork-commit") == repo.git(
            "merge-base", "main", "feature"
        )

    def test_distinct_heads_branch_does_not_hide_adoption_guidance(
        self, repo: RepoHelper, tmp_path
    ) -> None:
        repo.branch("heads/stable", parent="main")
        repo.branch("stable")
        target = tmp_path / "wt-stable"

        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="stable", path=str(target)))

        assert exc.value.code == 4
        for command in re.findall(r"`([^`]+)`", exc.value.message):
            subprocess.run(shlex.split(command), cwd=repo.work, check=True, capture_output=True)
        assert repo.git("symbolic-ref", "HEAD", cwd=target) == "refs/heads/stable"
        assert repo.git("config", "branch.stable.tree-parent-branch") == "main"
        assert repo.git("config", "branch.stable.tree-fork-commit") == repo.head
        assert repo.git("config", "branch.heads/stable.tree-parent-branch") == "main"

    def test_already_tracked_branch_without_worktree_guides_worktree_add_only(
        self, repo: RepoHelper, tmp_path
    ) -> None:
        repo.branch("base", parent="main")
        repo.git("branch", "other")
        repo.checkout("other")
        target = tmp_path / "Sam's café"
        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="base", path=str(target)))

        assert exc.value.code == 4
        assert exc.value.remedy is None
        assert "already in the tree" in exc.value.message
        commands = [shlex.split(cmd) for cmd in re.findall(r"`([^`]+)`", exc.value.message)]
        assert commands == [["git", "worktree", "add", str(target), "base"]]
        assert discover().parent_of["base"] == "main"
        assert not target.exists()

        subprocess.run(commands[0], cwd=repo.work, check=True, capture_output=True, text=True)
        assert target.exists()
        assert discover().parent_of["base"] == "main"

    def test_already_tracked_branch_with_worktree_prints_no_commands(
        self, repo: RepoHelper, tmp_path
    ) -> None:
        repo.branch("base", parent="main")
        wt_base = repo.worktree("base", str(tmp_path / "wt-base"))
        repo.git("branch", "other")
        repo.checkout("other")
        target = tmp_path / "second-base"

        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="base", path=str(target)))

        assert exc.value.code == 4
        assert exc.value.remedy is None
        assert "already in the tree" in exc.value.message
        assert str(wt_base) in exc.value.message
        assert re.findall(r"`([^`]+)`", exc.value.message) == []
        assert discover().parent_of["base"] == "main"
        assert not target.exists()

    def test_existing_branch_with_parent_flag_quotes_parent_and_omits_remedy(
        self, repo: RepoHelper, tmp_path, capsys
    ) -> None:
        repo.git("branch", "base")
        repo.git("branch", "feature")
        target = tmp_path / "wt feature"

        with pytest.raises(SystemExit) as exc:
            main(["branch", str(target), "feature", "--parent", "base", "--json"])

        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["code"] == 4
        assert "remedy" not in env["error"]
        commands = [shlex.split(cmd) for cmd in re.findall(r"`([^`]+)`", env["error"]["message"])]
        assert commands == [
            ["git", "worktree", "add", str(target), "feature"],
            ["git", "tree", "attach", "base", "feature"],
        ]
        assert "feature" not in discover().parent_of
        assert not target.exists()

    def test_root_with_child_raises(self, repo: RepoHelper, tmp_path) -> None:
        repo.git("branch", "rootb")
        repo.branch("childb", parent="rootb")
        target = tmp_path / "wt-rootb"
        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="rootb", path=str(target)))
        assert exc.value.code == 4
        assert exc.value.remedy is None
        assert "already in the tree" in exc.value.message
        commands = [shlex.split(cmd) for cmd in re.findall(r"`([^`]+)`", exc.value.message)]
        assert commands == [["git", "worktree", "add", str(target), "rootb"]]
        graph = discover()
        assert "rootb" not in graph.parent_of
        assert graph.parent_of["childb"] == "rootb"
        assert not target.exists()

        subprocess.run(commands[0], cwd=repo.work, check=True, capture_output=True, text=True)
        assert target.exists()
        assert "rootb" not in discover().parent_of

    def test_self_branch_raises(self, repo: RepoHelper, tmp_path) -> None:
        target = tmp_path / "wt-main"
        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="main", path=str(target)))
        assert exc.value.code == 4
        assert str(repo.work) in exc.value.message
        assert re.findall(r"`([^`]+)`", exc.value.message) == []
        assert "main" not in discover().parent_of
        assert not target.exists()

    def test_existing_branch_checked_out_elsewhere_guides_attach_only(
        self, repo: RepoHelper, tmp_path
    ) -> None:
        repo.git("branch", "feature")
        wt_feature = repo.worktree("feature")
        target = tmp_path / "second-feature-wt"
        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="feature", path=str(target)))
        assert exc.value.code == 4
        assert exc.value.remedy is None
        assert str(wt_feature) in exc.value.message
        commands = [shlex.split(cmd) for cmd in re.findall(r"`([^`]+)`", exc.value.message)]
        assert commands == [["git", "tree", "attach", "main", "feature"]]
        assert "feature" not in discover().parent_of
        assert not target.exists()

        subprocess.run(commands[0], cwd=repo.work, check=True, capture_output=True, text=True)
        assert discover().parent_of["feature"] == "main"
        assert not target.exists()

    def test_root_named_like_tag_with_child_never_suggests_attach(
        self, repo: RepoHelper, tmp_path
    ) -> None:
        repo.branch("child", parent="main")
        repo.git("branch", "other")
        repo.checkout("other")
        repo.commit("o.txt", "o", "O")
        repo.git("tag", "main", repo.head)

        target = tmp_path / "wt-main"
        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="main", path=str(target)))

        assert exc.value.code == 4
        assert exc.value.remedy is None
        assert "already in the tree" in exc.value.message
        commands = [shlex.split(cmd) for cmd in re.findall(r"`([^`]+)`", exc.value.message)]
        assert commands == [["git", "worktree", "add", str(target), "main"]]
        assert not target.exists()

        subprocess.run(commands[0], cwd=repo.work, check=True, capture_output=True, text=True)
        assert target.exists()
        assert repo.git("config", "--get", "branch.main.tree-parent-branch", check=False) == ""

    @pytest.mark.parametrize("has_worktree", [False, True])
    def test_unrelated_history_prints_no_adoption_commands(
        self, repo: RepoHelper, tmp_path, has_worktree: bool
    ) -> None:
        orphan_wt = tmp_path / "orphan-wt"
        repo.git("worktree", "add", "--detach", str(orphan_wt))
        _git("checkout", "--orphan", "orphan", cwd=orphan_wt)
        (orphan_wt / "o.txt").write_text("orphan")
        _git("add", "o.txt", cwd=orphan_wt)
        _git("commit", "-m", "orphan root", cwd=orphan_wt)
        if not has_worktree:
            repo.git("worktree", "remove", str(orphan_wt))

        target = tmp_path / "wt-orphan"
        with pytest.raises(TreeError) as exc:
            cmd_branch(_ns(name="orphan", path=str(target)))

        assert exc.value.code == 4
        assert exc.value.remedy is None
        assert "no common history" in exc.value.message
        assert re.findall(r"`([^`]+)`", exc.value.message) == []
        if has_worktree:
            assert str(orphan_wt) in exc.value.message
        assert "orphan" not in discover().parent_of
        assert not target.exists()

    def test_tag_name_creates_new_branch(self, repo: RepoHelper, tmp_path) -> None:
        repo.git("tag", "v1")
        cmd_branch(_ns(name="v1", path=str(tmp_path / "wt-v1")))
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
