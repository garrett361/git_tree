from __future__ import annotations

import json
import os
import shlex
from pathlib import Path

import pytest

from git_tree._cmd_split_child import cmd_split_child
from git_tree._cmd_split_parent import cmd_split_parent
from git_tree._errors import TreeError
from git_tree._graph import _root_remote, discover
from git_tree.cli import main

from .conftest import RepoHelper, cli_args


def _parent_ns(**kwargs) -> object:
    return cli_args(command="split-parent", **kwargs)


def _child_ns(**kwargs) -> object:
    return cli_args(command="split-child", **{"yes": True, **kwargs})


def _no_prompt(*_args, **_kwargs):
    raise AssertionError("interactive prompt should not be reached")


class TestSplitParent:
    def test_splits_branch_into_parent_and_child(
        self, repo: RepoHelper, monkeypatch, pick_fzf
    ) -> None:
        repo.git("config", "branch.main.remote", "origin")
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        repo.commit("f1.txt", "f1", "first on feature")
        repo.commit("f2.txt", "f2", "second on feature")
        repo.commit("f3.txt", "f3", "third on feature")

        commits = repo.git("log", "--oneline", "--reverse", "main..HEAD").splitlines()
        split_line = commits[1]

        inputs = iter(["feature-base", "n"])
        pick_fzf(split_line)
        monkeypatch.setattr("builtins.input", lambda _: next(inputs))

        cmd_split_parent(_parent_ns())

        graph = discover()
        assert graph.parent_of["feature-base"] == "main"
        assert graph.parent_of["feature"] == "feature-base"

        split_hash = split_line.split()[0]
        base_tip_full = repo.git("rev-parse", "feature-base")
        assert base_tip_full.startswith(split_hash)

        assert repo.git("config", "branch.feature-base.remote", check=False) == ""
        assert _root_remote(graph, "feature") == ("main", "origin")

    def test_split_records_exact_current_branch_with_same_named_tag(self, repo: RepoHelper) -> None:
        base = repo.head
        repo.branch("topic", parent="main")
        repo.checkout("topic")
        repo.commit("first")
        split = repo.head
        repo.commit("second")
        repo.git("tag", "topic", base)

        cmd_split_parent(_parent_ns(after=split, name="prior", no_worktree=True))

        assert discover().parent_of == {"topic": "prior", "prior": "main"}
        assert repo.git("config", "branch.topic.tree-fork-commit") == split
        assert repo.git("config", "branch.prior.tree-fork-commit") == base

    def test_existing_parent_name_errors_cleanly(
        self, repo: RepoHelper, monkeypatch, pick_fzf
    ) -> None:
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        repo.commit("f1.txt", "f1", "first on feature")
        repo.commit("f2.txt", "f2", "second on feature")

        split_line = repo.git("log", "--oneline", "--reverse", "main..HEAD").splitlines()[0]
        inputs = iter(["main"])
        pick_fzf(split_line)
        monkeypatch.setattr("builtins.input", lambda _: next(inputs))

        with pytest.raises(TreeError):
            cmd_split_parent(_parent_ns())

        assert discover().parent_of["feature"] == "main"

    def test_single_commit_exits(self, repo: RepoHelper) -> None:
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        repo.commit("f1.txt", "f1", "only commit")

        with pytest.raises(TreeError):
            cmd_split_parent(_parent_ns())

    def test_creates_worktree_when_path_given(
        self, repo: RepoHelper, monkeypatch, pick_fzf, tmp_path
    ) -> None:
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        repo.commit("f1.txt", "f1", "first on feature")
        repo.commit("f2.txt", "f2", "second on feature")

        commits = repo.git("log", "--oneline", "--reverse", "main..HEAD").splitlines()
        split_line = commits[0]

        wt_path = str(tmp_path / "wt-parent")
        inputs = iter(["feature-parent", wt_path])
        pick_fzf(split_line)
        monkeypatch.setattr("builtins.input", lambda _: next(inputs))

        cmd_split_parent(_parent_ns())

        worktrees = repo.git("worktree", "list", "--porcelain")
        assert "feature-parent" in worktrees
        assert (tmp_path / "wt-parent").exists()

    def test_worktree_failure_is_non_fatal(
        self, repo: RepoHelper, monkeypatch, pick_fzf, capsys, tmp_path
    ) -> None:
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        repo.commit("f1.txt", "f1", "first on feature")
        repo.commit("f2.txt", "f2", "second on feature")

        commits = repo.git("log", "--oneline", "--reverse", "main..HEAD").splitlines()
        split_line = commits[0]

        bad_path = tmp_path / "exists"
        bad_path.write_text("not a directory")

        inputs = iter(["feature-base", str(bad_path)])
        pick_fzf(split_line)
        monkeypatch.setattr("builtins.input", lambda _: next(inputs))

        cmd_split_parent(_parent_ns())

        graph = discover()
        assert graph.parent_of["feature-base"] == "main"
        assert graph.parent_of["feature"] == "feature-base"
        err = capsys.readouterr().err
        assert "could not create worktree" in err


class TestSplitParentNonInteractive:
    def _feature_with_three_commits(self, repo: RepoHelper) -> list[str]:
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        repo.commit("f1.txt", "f1", "first on feature")
        repo.commit("f2.txt", "f2", "second on feature")
        repo.commit("f3.txt", "f3", "third on feature")
        return repo.git("log", "--oneline", "--reverse", "main..HEAD").splitlines()

    def test_split_parent_no_worktree(self, repo: RepoHelper, monkeypatch, no_fzf) -> None:
        split_hash = self._feature_with_three_commits(repo)[1].split()[0]
        monkeypatch.setattr("builtins.input", _no_prompt)

        cmd_split_parent(_parent_ns(after=split_hash, name="feature-base", no_worktree=True))

        graph = discover()
        assert graph.parent_of["feature-base"] == "main"
        assert graph.parent_of["feature"] == "feature-base"
        assert repo.git("rev-parse", "feature-base").startswith(split_hash)
        assert "branch refs/heads/feature-base" not in repo.git("worktree", "list", "--porcelain")

    def test_after_out_of_range_raises_nothing_created(
        self, repo: RepoHelper, monkeypatch, no_fzf
    ) -> None:
        self._feature_with_three_commits(repo)
        monkeypatch.setattr("builtins.input", _no_prompt)

        with pytest.raises(TreeError):
            cmd_split_parent(_parent_ns(after="main", name="feature-base", no_worktree=True))

        assert repo.git("rev-parse", "--verify", "refs/heads/feature-base", check=False) == ""
        assert discover().parent_of["feature"] == "main"

    def test_after_invalid_commit_raises(self, repo: RepoHelper, monkeypatch, no_fzf) -> None:
        self._feature_with_three_commits(repo)
        monkeypatch.setattr("builtins.input", _no_prompt)
        with pytest.raises(TreeError):
            cmd_split_parent(_parent_ns(after="no-such-ref", name="feature-base", no_worktree=True))
        assert repo.git("rev-parse", "--verify", "refs/heads/feature-base", check=False) == ""

    def test_worktree_flag_literal_n_is_a_path(self, repo, monkeypatch, no_fzf, tmp_path) -> None:
        split_hash = self._feature_with_three_commits(repo)[1].split()[0]
        wt = str(tmp_path / "n")
        monkeypatch.setattr("builtins.input", _no_prompt)

        cmd_split_parent(_parent_ns(after=split_hash, name="feature-base", worktree=wt))

        assert "branch refs/heads/feature-base" in repo.git("worktree", "list", "--porcelain")
        assert (tmp_path / "n").exists()

    def test_after_given_name_prompted(self, repo, monkeypatch, no_fzf) -> None:
        split_hash = self._feature_with_three_commits(repo)[1].split()[0]
        monkeypatch.setattr("builtins.input", lambda _: "feature-base")

        cmd_split_parent(_parent_ns(after=split_hash, no_worktree=True))

        graph = discover()
        assert graph.parent_of["feature-base"] == "main"
        assert graph.parent_of["feature"] == "feature-base"

    def test_root_split_via_after_carries_remote(self, repo, monkeypatch, no_fzf) -> None:
        repo.git("branch", "base")
        repo.git("config", "branch.base.remote", "origin")
        repo.checkout("base")
        repo.commit("a1.txt", "a1", "first on base")
        repo.commit("a2.txt", "a2", "second on base")
        repo.commit("a3.txt", "a3", "third on base")
        split_hash = repo.git("log", "--oneline", "--reverse", "base").splitlines()[1].split()[0]
        monkeypatch.setattr("builtins.input", _no_prompt)

        cmd_split_parent(_parent_ns(after=split_hash, name="base-bottom", no_worktree=True))

        graph = discover()
        assert "base-bottom" not in graph.parent_of
        assert graph.parent_of["base"] == "base-bottom"
        assert _root_remote(graph, "base") == ("base-bottom", "origin")

    def test_missing_worktree_flag_under_no_input_refuses_before_branch_creation(
        self, repo: RepoHelper, monkeypatch, no_fzf
    ) -> None:
        split_hash = self._feature_with_three_commits(repo)[1].split()[0]
        monkeypatch.setattr("builtins.input", _no_prompt)

        with pytest.raises(TreeError) as exc:
            cmd_split_parent(_parent_ns(after=split_hash, name="feature-base", no_input=True))

        assert exc.value.code == 4
        assert exc.value.kind == "input_required"
        assert repo.git("rev-parse", "--verify", "refs/heads/feature-base", check=False) == ""


class TestSplitChild:
    def _feature(self, repo: RepoHelper) -> tuple[str, str, str]:
        """Create `feature` off `main` with three commits and return their full SHAs."""
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        repo.commit("f1.txt", "f1", "f1")
        c1 = repo.head
        repo.commit("f2.txt", "f2", "f2")
        c2 = repo.head
        repo.commit("f3.txt", "f3", "f3")
        c3 = repo.head
        return c1, c2, c3

    def test_child_leaf_split(self, repo: RepoHelper, monkeypatch, no_fzf) -> None:
        c1, _c2, c3 = self._feature(repo)
        monkeypatch.setattr("builtins.input", _no_prompt)

        cmd_split_child(_child_ns(after=c1, name="later", no_worktree=True))

        assert repo.git("rev-parse", "feature") == c1
        assert repo.git("rev-parse", "HEAD") == c1
        assert repo.git("status", "--porcelain") == ""
        graph = discover()
        assert graph.parent_of["feature"] == "main"
        assert repo.git("config", "branch.feature.tree-fork-commit") == repo.git(
            "merge-base", "main", "feature"
        )
        assert repo.git("rev-parse", "later") == c3
        assert graph.parent_of["later"] == "feature"
        assert repo.git("config", "branch.later.tree-fork-commit") == c1
        assert "branch refs/heads/later" not in repo.git("worktree", "list", "--porcelain")

    def test_child_split_preserves_legacy_keys_and_records_plain_parent(
        self, repo: RepoHelper
    ) -> None:
        c1, _, c3 = self._feature(repo)
        repo.branch("leaf")
        repo.git("tag", "feature", c1)
        repo.git("tag", "leaf", c1)
        repo.git("config", "branch.heads/leaf.tree-parent-branch", "heads/feature")
        repo.git("config", "branch.heads/leaf.tree-fork-commit", c3)

        cmd_split_child(_child_ns(after=c1, name="later", no_worktree=True))

        assert repo.git("config", "branch.later.tree-parent-branch") == "feature"
        assert repo.git("config", "branch.heads/leaf.tree-parent-branch") == "later"
        assert discover().downstream_from("main") == ["feature", "later", "leaf"]

    def test_child_declining_confirmation_aborts_before_any_mutation(
        self, repo: RepoHelper, monkeypatch, no_fzf
    ) -> None:
        c1, _c2, _c3 = self._feature(repo)
        tip = repo.git("rev-parse", "feature")
        monkeypatch.setattr("builtins.input", lambda _: "n")

        cmd_split_child(_child_ns(after=c1, name="later", no_worktree=True, yes=False))

        assert repo.git("rev-parse", "feature") == tip
        assert repo.git("rev-parse", "HEAD") == tip
        branches = repo.git("for-each-ref", "--format=%(refname:short)", "refs/heads/").split()
        assert "later" not in branches

    def test_child_no_input_requires_yes(self, repo: RepoHelper, monkeypatch, no_fzf) -> None:
        c1, _c2, _c3 = self._feature(repo)
        tip = repo.git("rev-parse", "feature")
        monkeypatch.setattr("builtins.input", _no_prompt)

        with pytest.raises(TreeError) as exc:
            cmd_split_child(
                _child_ns(after=c1, name="later", no_worktree=True, yes=False, no_input=True)
            )
        assert exc.value.code == 4
        assert exc.value.kind == "confirmation_required"
        assert repo.git("rev-parse", "feature") == tip
        branches = repo.git("for-each-ref", "--format=%(refname:short)", "refs/heads/").split()
        assert "later" not in branches

    def test_child_creates_worktree(self, repo: RepoHelper, monkeypatch, no_fzf, tmp_path) -> None:
        c1, _c2, _c3 = self._feature(repo)
        monkeypatch.setattr("builtins.input", _no_prompt)

        cmd_split_child(_child_ns(after=c1, name="later", worktree=str(tmp_path / "wt-later")))

        assert "branch refs/heads/later" in repo.git("worktree", "list", "--porcelain")
        assert (tmp_path / "wt-later").exists()

    def test_child_checks_dirty_worktree_with_trailing_space(
        self, repo: RepoHelper, monkeypatch
    ) -> None:
        first, _, tip = self._feature(repo)
        repo.checkout("main")
        repo.branch("sibling")
        repo.worktree("sibling", "split")
        wt = repo.worktree("feature", "split ")
        monkeypatch.chdir(wt)
        (wt / "f2.txt").write_text("dirty edit")

        with pytest.raises(TreeError, match="uncommitted changes"):
            cmd_split_child(_child_ns(after=first, name="later", no_worktree=True))

        assert (wt / "f2.txt").read_text() == "dirty edit"
        assert repo.git("rev-parse", "feature") == tip
        assert not repo.git("branch", "--list", "later")

    def test_child_revalidates_after_worktree_prompt(
        self, repo: RepoHelper, monkeypatch, no_fzf
    ) -> None:
        c1, _c2, c3 = self._feature(repo)

        def edit_during_prompt(_: str) -> str:
            (repo.work / "f1.txt").write_text("concurrent edit")
            return "n"

        monkeypatch.setattr("builtins.input", edit_during_prompt)

        with pytest.raises(TreeError, match="uncommitted changes") as exc:
            cmd_split_child(_child_ns(after=c1, name="later", yes=True))

        assert exc.value.code == 4
        assert (repo.work / "f1.txt").read_text() == "concurrent edit"
        assert repo.git("rev-parse", "feature") == c3
        assert repo.git("rev-parse", "--verify", "refs/heads/later", check=False) == ""

    def test_child_revalidates_after_confirmation_prompt(
        self, repo: RepoHelper, monkeypatch, no_fzf
    ) -> None:
        c1, _c2, c3 = self._feature(repo)

        def edit_during_confirm(_: str) -> str:
            (repo.work / "f1.txt").write_text("concurrent edit")
            return "y"

        monkeypatch.setattr("builtins.input", edit_during_confirm)

        with pytest.raises(TreeError, match="uncommitted changes") as exc:
            cmd_split_child(_child_ns(after=c1, name="later", no_worktree=True, yes=False))

        assert exc.value.code == 4
        assert (repo.work / "f1.txt").read_text() == "concurrent edit"
        assert repo.git("rev-parse", "feature") == c3
        assert repo.git("rev-parse", "--verify", "refs/heads/later", check=False) == ""

    def test_child_refuses_branch_switch_during_worktree_prompt(
        self, repo: RepoHelper, monkeypatch, no_fzf
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        repo.git("branch", "root", "main")
        root_tip = repo.git("rev-parse", "root")

        def switch_during_prompt(_: str) -> str:
            repo.checkout("root")
            return "n"

        monkeypatch.setattr("builtins.input", switch_during_prompt)

        with pytest.raises(TreeError, match="switched") as exc:
            cmd_split_child(_child_ns(after=c1, name="later", yes=True))

        assert exc.value.code == 4
        assert repo.git("rev-parse", "root") == root_tip
        assert repo.git("rev-parse", "feature") == c3
        assert repo.git("rev-parse", "--verify", "refs/heads/later", check=False) == ""

    def test_child_refuses_commit_made_during_confirmation_prompt(
        self, repo: RepoHelper, monkeypatch, no_fzf
    ) -> None:
        c1, _c2, _c3 = self._feature(repo)

        def commit_during_confirm(_: str) -> str:
            repo.commit("f4.txt", "f4", "f4")
            return "y"

        monkeypatch.setattr("builtins.input", commit_during_confirm)

        with pytest.raises(TreeError, match="moved") as exc:
            cmd_split_child(_child_ns(after=c1, name="later", no_worktree=True, yes=False))

        assert exc.value.code == 4
        assert "f4" in repo.git("log", "-1", "--format=%s", "feature")
        assert repo.git("rev-parse", "--verify", "refs/heads/later", check=False) == ""

    def test_failed_reset_quotes_both_undo_commands(self, repo: RepoHelper, monkeypatch) -> None:
        first, _, tip = self._feature(repo)
        repo.checkout("main")
        wt = repo.worktree("feature", "work café ")
        monkeypatch.chdir(wt)
        lock = repo.git("rev-parse", "--git-path", "index.lock", cwd=wt)
        (wt / lock).touch()
        name = "Sam's-topic"

        with pytest.raises(TreeError) as exc:
            cmd_split_child(_child_ns(after=first, name=name, no_worktree=True))

        assert repo.git("rev-parse", name) == tip
        reset, delete = exc.value.message.splitlines()[-2:]
        prefix = ["git", "-C", str(wt)]
        assert shlex.split(reset) == [*prefix, "reset", "--hard", "--no-recurse-submodules", tip]
        assert shlex.split(delete) == [*prefix, "branch", "-D", name]

    def test_child_reparents_all_children(
        self, repo: RepoHelper, monkeypatch, no_fzf, capsys
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        repo.git("branch", "topic", c3)
        repo.checkout("topic")
        repo.commit("t.txt", "t", "t1")
        repo.set_parent("topic", "feature")
        repo.checkout("feature")
        repo.git("branch", "side", c1)
        repo.checkout("side")
        repo.commit("s.txt", "s", "s1")
        repo.set_parent("side", "feature")
        repo.checkout("feature")
        topic_fork = repo.git("config", "branch.topic.tree-fork-commit")
        side_fork = repo.git("config", "branch.side.tree-fork-commit")

        monkeypatch.setattr("builtins.input", _no_prompt)
        cmd_split_child(_child_ns(after=c1, name="later", no_worktree=True))

        err = capsys.readouterr().err
        assert "'feature' (1 commits) → keeps the work" in err
        assert "'later' (2 commits) → new child branch" in err
        assert "Reparented onto 'later': 'side', 'topic'" in err
        graph = discover()
        assert graph.parent_of["topic"] == "later"
        assert graph.parent_of["side"] == "later"
        assert repo.git("config", "branch.topic.tree-fork-commit") == topic_fork
        assert repo.git("config", "branch.side.tree-fork-commit") == side_fork

    def test_child_name_taken_leaves_branch_unmoved(
        self, repo: RepoHelper, monkeypatch, no_fzf
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        monkeypatch.setattr("builtins.input", _no_prompt)
        with pytest.raises(TreeError):
            cmd_split_child(_child_ns(after=c1, name="main", no_worktree=True))
        assert repo.git("rev-parse", "feature") == c3

    def test_child_refuses_dirty_tracked(self, repo: RepoHelper, monkeypatch, no_fzf) -> None:
        c1, _c2, c3 = self._feature(repo)
        (repo.work / "f1.txt").write_text("tracked change")
        monkeypatch.setattr("builtins.input", _no_prompt)
        with pytest.raises(TreeError):
            cmd_split_child(_child_ns(after=c1, name="later", no_worktree=True))
        assert repo.git("rev-parse", "--verify", "refs/heads/later", check=False) == ""
        assert repo.git("rev-parse", "feature") == c3

    def test_child_allows_untracked(self, repo: RepoHelper, monkeypatch, no_fzf) -> None:
        c1, _c2, _c3 = self._feature(repo)
        (repo.work / "brand_new.txt").write_text("untracked")
        monkeypatch.setattr("builtins.input", _no_prompt)

        cmd_split_child(_child_ns(after=c1, name="later", no_worktree=True))

        assert repo.git("rev-parse", "feature") == c1
        assert (repo.work / "brand_new.txt").exists()

    def test_child_root_keeps_remote(self, repo: RepoHelper, monkeypatch, no_fzf) -> None:
        repo.git("branch", "base")
        repo.git("config", "branch.base.remote", "origin")
        repo.checkout("base")
        repo.commit("a1.txt", "a1", "a1")
        a1 = repo.head
        repo.commit("a2.txt", "a2", "a2")
        repo.commit("a3.txt", "a3", "a3")
        c_head = repo.head
        monkeypatch.setattr("builtins.input", _no_prompt)

        cmd_split_child(_child_ns(after=a1, name="base-top", no_worktree=True))

        graph = discover()
        assert "base" not in graph.parent_of
        assert graph.parent_of["base-top"] == "base"
        assert repo.git("rev-parse", "base") == a1
        assert repo.git("rev-parse", "base-top") == c_head
        assert repo.git("config", "branch.base-top.remote", check=False) == ""
        assert _root_remote(graph, "base-top") == ("base", "origin")

    def test_child_interactive_fallback(self, repo: RepoHelper, monkeypatch, pick_fzf) -> None:
        c1, _c2, _c3 = self._feature(repo)
        split_line = repo.git("log", "--oneline", "--reverse", "main..HEAD").splitlines()[0]
        inputs = iter(["later", "n"])
        pick_fzf(split_line)
        monkeypatch.setattr("builtins.input", lambda _: next(inputs))

        cmd_split_child(_child_ns())

        graph = discover()
        assert graph.parent_of["later"] == "feature"
        assert repo.git("rev-parse", "feature") == c1

    def test_child_worktree_failure_non_fatal(
        self, repo: RepoHelper, monkeypatch, no_fzf, capsys, tmp_path
    ) -> None:
        c1, _c2, _c3 = self._feature(repo)
        bad = tmp_path / "exists"
        bad.write_text("not a directory")
        monkeypatch.setattr("builtins.input", _no_prompt)

        cmd_split_child(_child_ns(after=c1, name="later", worktree=str(bad)))

        graph = discover()
        assert graph.parent_of["later"] == "feature"
        assert repo.git("rev-parse", "feature") == c1
        assert "could not create worktree" in capsys.readouterr().err

    def test_child_reparents_only_direct_children(
        self, repo: RepoHelper, monkeypatch, no_fzf
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        repo.git("branch", "mid", c3)
        repo.checkout("mid")
        repo.commit("m.txt", "m", "m1")
        repo.set_parent("mid", "feature")
        repo.git("branch", "leaf")
        repo.checkout("leaf")
        repo.commit("l.txt", "l", "l1")
        repo.set_parent("leaf", "mid")
        repo.checkout("feature")

        monkeypatch.setattr("builtins.input", _no_prompt)
        cmd_split_child(_child_ns(after=c1, name="later", no_worktree=True))

        graph = discover()
        assert graph.parent_of["mid"] == "later"
        assert graph.parent_of["leaf"] == "mid"

    def test_child_reparented_child_worktree_survives(
        self, repo: RepoHelper, monkeypatch, no_fzf, tmp_path
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        repo.git("branch", "topic", c3)
        repo.checkout("topic")
        repo.commit("t.txt", "t", "t1")
        topic_tip = repo.head
        repo.set_parent("topic", "feature")
        repo.checkout("feature")
        wt = repo.worktree("topic", str(tmp_path / "wt-topic"))

        monkeypatch.setattr("builtins.input", _no_prompt)
        cmd_split_child(_child_ns(after=c1, name="later", no_worktree=True))

        assert discover().parent_of["topic"] == "later"
        assert wt.exists()
        assert repo.git("rev-parse", "topic") == topic_tip

    def test_child_warns_when_pushed(self, repo: RepoHelper, monkeypatch, no_fzf, capsys) -> None:
        c1, _c2, _c3 = self._feature(repo)
        repo.push("feature")
        monkeypatch.setattr("builtins.input", _no_prompt)

        cmd_split_child(_child_ns(after=c1, name="later", no_worktree=True))

        assert "pushed" in capsys.readouterr().err
        assert repo.git("rev-parse", "feature") == c1

    def test_child_no_warn_when_unpushed(
        self, repo: RepoHelper, monkeypatch, no_fzf, capsys
    ) -> None:
        c1, _c2, _c3 = self._feature(repo)
        monkeypatch.setattr("builtins.input", _no_prompt)

        cmd_split_child(_child_ns(after=c1, name="later", no_worktree=True))

        assert "pushed" not in capsys.readouterr().err

    def test_child_after_out_of_range(self, repo: RepoHelper, monkeypatch, no_fzf) -> None:
        _c1, _c2, c3 = self._feature(repo)
        monkeypatch.setattr("builtins.input", _no_prompt)
        with pytest.raises(TreeError):
            cmd_split_child(_child_ns(after="main", name="later", no_worktree=True))
        assert repo.git("rev-parse", "--verify", "refs/heads/later", check=False) == ""
        assert repo.git("rev-parse", "feature") == c3

    @pytest.mark.parametrize("subcmd", ["split-parent", "split-child"])
    def test_empty_prompted_name_raises_tree_error(
        self, repo: RepoHelper, monkeypatch, no_fzf, subcmd: str
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        monkeypatch.setattr("builtins.input", lambda _: "")
        handler = cmd_split_parent if subcmd == "split-parent" else cmd_split_child
        ns = (
            _parent_ns(after=c1, no_worktree=True)
            if subcmd == "split-parent"
            else _child_ns(after=c1, no_worktree=True)
        )
        with pytest.raises(TreeError) as exc:
            handler(ns)
        assert exc.value.code == 4
        assert exc.value.kind is None
        assert exc.value.message == "No branch name given."
        assert repo.git("rev-parse", "feature") == c3

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_child_dry_run_previews_without_mutating(
        self, repo: RepoHelper, monkeypatch, no_fzf, capsys, tmp_path, json_mode: bool
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        repo.push("feature")
        repo.git("branch", "topic", c3)
        repo.set_parent("topic", "feature")
        monkeypatch.setattr("builtins.input", _no_prompt)

        wt = tmp_path / "wt-later"
        argv = [
            "split-child",
            "--after",
            c1,
            "--name",
            "later",
            "--worktree",
            str(wt),
            "--dry-run",
        ]
        if json_mode:
            argv.append("--json")

        main(argv)

        captured = capsys.readouterr()
        if json_mode:
            assert json.loads(captured.out) == {"command": "split-child", "ok": True}
        else:
            assert captured.out == ""
        assert f"Rewinding 'feature' to {c1[:12]} (git reset --hard):" in captured.err
        assert "'feature' (1 commits) → keeps the work up to the split" in captured.err
        assert "'later' (2 commits) → new child branch" in captured.err
        assert "Reparent onto 'later': 'topic'" in captured.err
        assert f"Worktree for 'later': {wt}" in captured.err
        assert "pushed" in captured.err

        assert repo.git("rev-parse", "feature") == c3
        assert repo.git("rev-parse", "HEAD") == c3
        assert (repo.work / "f3.txt").exists()
        assert repo.git("rev-parse", "--verify", "refs/heads/later", check=False) == ""
        assert discover().parent_of["topic"] == "feature"
        assert not wt.exists()

    def test_child_dry_run_preserves_index_bytes(
        self, repo: RepoHelper, monkeypatch, no_fzf
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        tracked = repo.work / "f1.txt"
        stat = tracked.stat()
        os.utime(tracked, (stat.st_atime + 10, stat.st_mtime + 10))
        index_path = Path(repo.git("rev-parse", "--git-path", "index"))
        before = index_path.read_bytes()
        monkeypatch.setattr("builtins.input", _no_prompt)

        main(["split-child", "--after", c1, "--name", "later", "--no-worktree", "--dry-run"])

        assert index_path.read_bytes() == before
        assert repo.git("rev-parse", "feature") == c3

    def test_child_dry_run_rechecks_cleanliness_after_worktree_prompt(
        self, repo: RepoHelper, monkeypatch, no_fzf, capsys
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        tracked = repo.work / "f1.txt"
        stat = tracked.stat()
        os.utime(tracked, (stat.st_atime + 10, stat.st_mtime + 10))
        index_path = Path(repo.git("rev-parse", "--git-path", "index"))
        before = index_path.read_bytes()

        def edit_during_prompt(_: str) -> str:
            tracked.write_text("concurrent edit")
            return "n"

        monkeypatch.setattr("builtins.input", edit_during_prompt)

        with pytest.raises(TreeError, match="uncommitted changes") as exc:
            cmd_split_child(_child_ns(after=c1, name="later", dry_run=True, yes=False))

        assert exc.value.code == 4
        assert "Rewinding" not in capsys.readouterr().err
        assert tracked.read_text() == "concurrent edit"
        assert index_path.read_bytes() == before
        assert repo.git("rev-parse", "feature") == c3
        assert repo.git("rev-parse", "--verify", "refs/heads/later", check=False) == ""

    @pytest.mark.parametrize(
        "argv_tail",
        [
            ["split-parent", "--no-worktree"],
            ["split-child", "--no-worktree", "-y"],
            ["split-child", "--no-worktree", "--dry-run"],
        ],
    )
    def test_ambiguous_tag_does_not_bypass_name_validation(
        self, repo: RepoHelper, capsys, argv_tail: list[str]
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        repo.branch("topic", parent="main")
        repo.git("tag", "topic")

        for rejected in ("topic", "topic/sub"):
            with pytest.raises(SystemExit) as exc:
                main([*argv_tail, "--after", c1, "--name", rejected])
            assert exc.value.code == 4
            assert "Rewinding" not in capsys.readouterr().err
            assert repo.git("rev-parse", "feature") == c3

        main([*argv_tail, "--after", c1, "--name", "heads/topic/sub"])
        capsys.readouterr()
        if "--dry-run" in argv_tail:
            assert repo.git("rev-parse", "feature") == c3
            assert (
                repo.git("rev-parse", "--verify", "refs/heads/heads/topic/sub", check=False) == ""
            )
        else:
            assert repo.git("rev-parse", "--verify", "refs/heads/heads/topic/sub") != ""

    def test_child_dry_run_and_real_run_match_on_identical_invocations(
        self, repo: RepoHelper, monkeypatch, no_fzf, capsys
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        monkeypatch.setattr("builtins.input", _no_prompt)

        missing_wt = ["split-child", "--after", c1, "--name", "later", "--json"]
        with pytest.raises(SystemExit) as dry_exc:
            main([*missing_wt, "--dry-run"])
        dry_err = json.loads(capsys.readouterr().out)
        with pytest.raises(SystemExit) as real_exc:
            main([*missing_wt, "-y"])
        real_err = json.loads(capsys.readouterr().out)
        assert dry_exc.value.code == real_exc.value.code == 4
        assert dry_err["error"]["kind"] == real_err["error"]["kind"] == "input_required"
        assert repo.git("rev-parse", "feature") == c3
        assert repo.git("rev-parse", "--verify", "refs/heads/later", check=False) == ""

        complete = ["split-child", "--after", c1, "--name", "later", "--no-worktree", "--json"]
        main([*complete, "--dry-run"])
        dry_env = json.loads(capsys.readouterr().out)
        main([*complete, "-y"])
        real_env = json.loads(capsys.readouterr().out)
        assert dry_env == real_env == {"command": "split-child", "ok": True}

    def test_child_dry_run_still_validates_preconditions(
        self, repo: RepoHelper, monkeypatch, no_fzf
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        monkeypatch.setattr("builtins.input", _no_prompt)

        for bad_name in ("main", "bad..name", "-leading", "HEAD"):
            with pytest.raises(TreeError) as exc:
                cmd_split_child(
                    _child_ns(after=c1, name=bad_name, no_worktree=True, dry_run=True, yes=False)
                )
            assert exc.value.code == 4

        (repo.work / "f1.txt").write_text("dirty")
        with pytest.raises(TreeError) as exc:
            cmd_split_child(
                _child_ns(after=c1, name="later", no_worktree=True, dry_run=True, yes=False)
            )
        assert exc.value.code == 4
        assert repo.git("rev-parse", "feature") == c3

    @pytest.mark.parametrize(
        "argv_tail",
        [
            ["split-parent", "--no-worktree"],
            ["split-child", "--no-worktree", "-y"],
            ["split-child", "--no-worktree", "--dry-run"],
        ],
    )
    def test_rejects_nonliteral_branch_name_at_minus_one(
        self, repo: RepoHelper, capsys, argv_tail: list[str]
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        repo.git("branch", "topic", c3)
        repo.set_parent("topic", "feature")
        repo.git("checkout", "-b", "prior")
        repo.checkout("feature")
        repo.git("branch", "-D", "prior")

        with pytest.raises(SystemExit) as exc:
            main([*argv_tail, "--after", c1, "--name", "@{-1}"])

        assert exc.value.code == 4
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Rewinding" not in captured.err
        assert repo.git("rev-parse", "--verify", "refs/heads/prior", check=False) == ""
        assert repo.git("config", "branch.@{-1}.tree-parent-branch", check=False) == ""
        assert repo.git("rev-parse", "feature") == c3
        assert discover().parent_of["topic"] == "feature"

    @pytest.mark.parametrize("bad_name", ["main/sub", "topic"])
    @pytest.mark.parametrize(
        "argv_tail",
        [
            ["split-parent", "--no-worktree"],
            ["split-child", "--no-worktree", "-y"],
            ["split-child", "--no-worktree", "--dry-run"],
        ],
    )
    def test_rejects_ref_namespace_collisions(
        self, repo: RepoHelper, capsys, bad_name: str, argv_tail: list[str]
    ) -> None:
        c1, _c2, c3 = self._feature(repo)
        repo.git("branch", "topic/sub")

        with pytest.raises(SystemExit) as exc:
            main([*argv_tail, "--after", c1, "--name", bad_name])

        assert exc.value.code == 4
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Rewinding" not in captured.err
        assert "conflicts with existing branch" in captured.err
        assert repo.git("rev-parse", "feature") == c3


class TestSplitCliSurface:
    @pytest.mark.parametrize("extra", [[], ["--json"]])
    def test_removed_split_subcommand_exits_2(
        self, repo: RepoHelper, capsys, extra: list[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["split", *extra])
        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert "invalid choice: 'split'" in captured.err
        if extra:
            env = json.loads(captured.out)
            assert env["ok"] is False
            assert env["error"]["kind"] == "usage"
            assert env["error"]["code"] == 2
        else:
            assert captured.out == ""

    @pytest.mark.parametrize("subcmd", ["split-parent", "split-child"])
    @pytest.mark.parametrize("extra", [[], ["--json"]])
    def test_no_worktree_with_no_submodule_init_is_usage_error(
        self, repo: RepoHelper, capsys, subcmd: str, extra: list[str]
    ) -> None:
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        repo.commit("f1.txt", "f1", "f1")
        c1 = repo.head
        repo.commit("f2.txt", "f2", "f2")
        tip = repo.head

        with pytest.raises(SystemExit) as exc:
            main(
                [
                    subcmd,
                    "--after",
                    c1,
                    "--name",
                    "other",
                    "--no-worktree",
                    "--no-submodule-init",
                    *extra,
                ]
            )
        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert "--no-submodule-init" in captured.err
        assert "--no-worktree" in captured.err
        if extra:
            env = json.loads(captured.out)
            assert env["command"] == subcmd
            assert env["ok"] is False
            assert env["error"]["kind"] == "usage"
            assert env["error"]["code"] == 2
        else:
            assert captured.out == ""
        assert repo.git("rev-parse", "feature") == tip
        assert repo.git("rev-parse", "--verify", "refs/heads/other", check=False) == ""

    @pytest.mark.parametrize("flag", ["-y", "--yes", "--dry-run"])
    def test_split_parent_rejects_yes_and_dry_run(self, flag: str, capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["split-parent", flag])
        assert exc.value.code == 2
        assert capsys.readouterr().out == ""
