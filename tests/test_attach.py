from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from git_tree._cmd_attach import cmd_attach
from git_tree._cmd_detach import cmd_detach
from git_tree._errors import TreeError
from git_tree._graph import discover, roots
from git_tree.cli import main

from .conftest import FZF_SELECT, RepoHelper, _git, cli_args


def _ns(**kwargs) -> object:
    return cli_args(**kwargs)


class TestAttach:
    def test_sets_tree_parent(self, repo: RepoHelper) -> None:
        repo.git("branch", "feature")
        repo.checkout("feature")
        cmd_attach(_ns(parent="main"))
        graph = discover()
        assert graph.parent_of["feature"] == "main"

    def test_attach_preserves_undecodable_branch_and_config_key(self, repo: RepoHelper) -> None:
        branch = os.fsdecode(b"topic\xff")
        sibling = "topic\ufffd"
        repo.branch(branch)
        repo.branch(sibling)
        repo.git("checkout", "-q", branch)

        cmd_attach(_ns(parent="main"))

        assert repo.git("config", f"branch.{branch}.tree-parent-branch") == "main"
        assert repo.git("config", f"branch.{branch}.tree-fork-commit") == repo.head
        assert not repo.git("config", f"branch.{sibling}.tree-parent-branch", check=False)
        assert discover().parent_of == {branch: "main"}

    def test_overwrites_existing_parent(self, repo: RepoHelper) -> None:
        repo.git("branch", "feature")
        repo.git("branch", "other")
        repo.set_parent("feature", "main")
        repo.checkout("feature")
        cmd_attach(_ns(parent="other"))
        graph = discover()
        assert graph.parent_of["feature"] == "other"

    def test_attach_to_branch_with_parent_chain_succeeds(self, repo: RepoHelper) -> None:
        # main <- base <- mid; attaching a fresh `feature` under mid makes the cycle
        # walk climb mid -> base -> main without finding feature. Must NOT be blocked.
        repo.branch("base", parent="main")
        repo.branch("mid", parent="base")
        repo.git("branch", "feature")
        repo.checkout("feature")
        cmd_attach(_ns(parent="mid"))
        assert discover().parent_of["feature"] == "mid"

    def test_self_attach_raises_and_writes_no_config(self, repo: RepoHelper) -> None:
        repo.git("branch", "feature")
        repo.checkout("feature")
        with pytest.raises(TreeError):
            cmd_attach(_ns(parent="feature"))
        result = subprocess.run(
            ["git", "config", "branch.feature.tree-parent-branch"],
            cwd=repo.work,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0

    def test_attach_to_descendant_raises_keeps_parent(self, repo: RepoHelper) -> None:
        # main <- a <- b; attaching a under its own descendant b would loop. Must raise
        # and leave a's parent unchanged.
        repo.branch("a", parent="main")
        repo.branch("b", parent="a")
        repo.checkout("a")
        with pytest.raises(TreeError):
            cmd_attach(_ns(parent="b"))
        assert discover().parent_of["a"] == "main"

    def test_invalid_parents_raise_before_side_effects(self, repo: RepoHelper, monkeypatch) -> None:
        # A tree-parent must be a local branch: discover() drops any other edge and reports the
        # child as orphaned, so each of these must be refused with nothing written.
        repo.git("tag", "v1")
        repo.git("branch", "feature")
        repo.checkout("feature")

        # input must never be consulted — the parent is given, so nothing may prompt.
        monkeypatch.setattr("builtins.input", lambda _: pytest.fail("prompted"))

        for bad in ("v1", "origin/main", "no-such-branch"):
            with pytest.raises(TreeError) as exc:
                cmd_attach(_ns(parent=bad))
            assert exc.value.code == 4
            assert "is not a local branch" in exc.value.message
            assert "feature" not in discover().parent_of

    def test_attach_disjoint_history_clean_error(self, repo: RepoHelper, tmp_path) -> None:
        """Attaching to a branch with no common history raises TreeError."""
        orphan_wt = tmp_path / "orphan-wt"
        repo.git("worktree", "add", "--detach", str(orphan_wt))
        _git("checkout", "--orphan", "orphan", cwd=orphan_wt)
        (orphan_wt / "o.txt").write_text("orphan")
        _git("add", "o.txt", cwd=orphan_wt)
        _git("commit", "-m", "orphan root", cwd=orphan_wt)
        repo.git("worktree", "remove", str(orphan_wt))

        repo.checkout("orphan")
        with pytest.raises(TreeError) as exc:
            cmd_attach(_ns(parent="main"))

        assert "No common history" in exc.value.message

    def test_reattach_to_a_parent_with_disjoint_history_clean_error(
        self, repo: RepoHelper, tmp_path
    ) -> None:
        """A recorded fork is only kept against a parent that still shares history."""
        orphan_wt = tmp_path / "orphan-wt"
        repo.git("worktree", "add", "--detach", str(orphan_wt))
        _git("checkout", "--orphan", "orphan", cwd=orphan_wt)
        (orphan_wt / "o.txt").write_text("orphan")
        _git("add", "o.txt", cwd=orphan_wt)
        _git("commit", "-m", "orphan root", cwd=orphan_wt)
        repo.git("worktree", "remove", str(orphan_wt))
        repo.git("config", "branch.orphan.tree-parent-branch", "main")
        repo.git("config", "branch.orphan.tree-fork-commit", repo.git("rev-parse", "orphan"))

        repo.checkout("orphan")
        with pytest.raises(TreeError) as exc:
            cmd_attach(_ns(parent="main"))

        assert "No common history" in exc.value.message


class TestAttachForkCommit:
    def test_reattaching_to_the_same_parent_keeps_a_valid_fork(
        self, repo: RepoHelper, monkeypatch, tmp_path, capsys
    ) -> None:
        """Attach is advertised as recording an edge, so it must not quietly widen the replay set.

        main gains M1, b forks there and adds B1, then main is rewritten so M1 leaves its history.
        The recorded fork still bounds b's own commits; merge-base no longer does.
        """
        repo.commit("m.txt", "m1", "M1")
        m1 = repo.git("rev-parse", "HEAD")
        repo.branch("b", parent="main")
        repo.git("config", "branch.b.tree-fork-commit", m1)
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "b1.txt").write_text("b1")
        repo.git("add", "b1.txt", cwd=wt_b)
        repo.git("commit", "-m", "B1", cwd=wt_b)

        repo.git("commit", "--amend", "-m", "M1 rewritten")  # main rewritten; M1 orphaned
        assert repo.git("merge-base", "main", "b") != m1  # merge-base has drifted below it

        monkeypatch.chdir(wt_b)  # attach acts on the current branch
        cmd_attach(_ns(parent="main"))

        assert repo.git("config", "--get", "branch.b.tree-fork-commit") == m1
        assert f"(kept fork {m1[:9]})" in capsys.readouterr().err
        fork = repo.git("config", "--get", "branch.b.tree-fork-commit")
        assert repo.git("log", "--oneline", f"{fork}..b").count("\n") == 0  # B1 alone

    def test_reattaching_replaces_a_fork_below_the_merge_base(
        self, repo: RepoHelper, monkeypatch, tmp_path
    ) -> None:
        """A child already rebased onto its parent with plain git re-attaches at the parent tip,
        rather than keeping an older fork that would replay the parent's commits."""
        repo.branch("b", parent="main")
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "b1.txt").write_text("b1")
        repo.git("add", "b1.txt", cwd=wt_b)
        repo.git("commit", "-m", "B1", cwd=wt_b)
        repo.commit("f.txt", "p1", "P1")
        repo.commit("f.txt", "p2", "P2")
        repo.git("rebase", "main", cwd=wt_b)

        monkeypatch.chdir(wt_b)
        cmd_attach(_ns(parent="main"))

        assert repo.git("config", "--get", "branch.b.tree-fork-commit") == repo.head

    def test_reattaching_keeps_a_fork_beside_the_merge_base(
        self, repo: RepoHelper, monkeypatch, tmp_path
    ) -> None:
        """The parent was rewritten and then merged into the branch, so the recorded fork is
        incomparable with the merge-base; it still bounds the branch's own commits."""
        repo.commit("p.txt", "p", "P1")
        p1 = repo.head
        repo.branch("b", parent="main")
        repo.git("config", "branch.b.tree-fork-commit", p1)
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "b1.txt").write_text("b1")
        repo.git("add", "b1.txt", cwd=wt_b)
        repo.git("commit", "-m", "B1", cwd=wt_b)
        repo.git("commit", "--amend", "-m", "P1 rewritten")
        repo.git("merge", "--no-edit", "main", cwd=wt_b)

        monkeypatch.chdir(wt_b)
        cmd_attach(_ns(parent="main"))

        assert repo.git("config", "--get", "branch.b.tree-fork-commit") == p1

    def test_attaching_to_a_new_parent_recomputes_the_fork(self, repo: RepoHelper) -> None:
        """The old fork bounds the replay against the old parent, so a new parent discards it."""
        main_tip = repo.head
        repo.git("checkout", "-b", "a")
        repo.commit("a1.txt", "a1", "A1")
        a_tip = repo.head
        repo.git("checkout", "-b", "b")
        repo.commit("b1.txt", "b1", "B1")
        repo.set_parent("b", "main")
        repo.git("config", "branch.b.tree-fork-commit", main_tip)

        cmd_attach(_ns(parent="a"))

        assert repo.git("config", "--get", "branch.b.tree-fork-commit") == a_tip

    def test_fork_flag_records_the_given_commit(
        self, repo: RepoHelper, monkeypatch, tmp_path, capsys
    ) -> None:
        """An explicit --fork is recorded as given, and silences the descent warning it answers."""
        repo.git("checkout", "-b", "b")
        repo.commit("b1.txt", "b1", "B1")
        b1 = repo.head
        repo.commit("b2.txt", "b2", "B2")
        repo.checkout("main")
        repo.commit("m.txt", "m", "M")  # main moves on, so b no longer descends from it

        monkeypatch.chdir(repo.worktree("b", str(tmp_path / "wt-b")))
        cmd_attach(_ns(parent="main", fork=b1[:9]))

        assert repo.git("config", "--get", "branch.b.tree-fork-commit") == b1
        assert "does not appear to descend" not in capsys.readouterr().err

    def test_fork_flag_refuses_a_non_ancestor_and_writes_no_config(
        self, repo: RepoHelper, monkeypatch, tmp_path
    ) -> None:
        repo.git("checkout", "-b", "b")
        repo.commit("b1.txt", "b1", "B1")
        repo.checkout("main")
        repo.commit("m.txt", "m", "M")
        off_line = repo.head

        monkeypatch.chdir(repo.worktree("b", str(tmp_path / "wt-b")))
        with pytest.raises(TreeError) as exc:
            cmd_attach(_ns(parent="main", fork=off_line))

        assert exc.value.code == 4
        assert repo.git("config", "--get", "branch.b.tree-parent-branch", check=False) == ""
        assert repo.git("config", "--get", "branch.b.tree-fork-commit", check=False) == ""


class TestAttachNamedBranch:
    def test_attaches_named_branch_from_other_worktree_identically(
        self, repo: RepoHelper, monkeypatch, tmp_path
    ) -> None:
        repo.commit("m1.txt", "m1", "M1")
        repo.git("branch", "a")
        wt_a = repo.worktree("a", str(tmp_path / "wt-a"))
        (wt_a / "a.txt").write_text("a")
        repo.git("add", "a.txt", cwd=wt_a)
        repo.git("commit", "-m", "A1", cwd=wt_a)

        repo.git("branch", "b")
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "b.txt").write_text("b")
        repo.git("add", "b.txt", cwd=wt_b)
        repo.git("commit", "-m", "B1", cwd=wt_b)

        repo.commit("m2.txt", "m2", "M2")

        cmd_attach(_ns(parent="main", branch="a"))
        parent_remote = repo.git("config", "branch.a.tree-parent-branch")
        fork_remote = repo.git("config", "branch.a.tree-fork-commit")

        monkeypatch.chdir(wt_b)
        cmd_attach(_ns(parent="main"))
        parent_local = repo.git("config", "branch.b.tree-parent-branch")
        fork_local = repo.git("config", "branch.b.tree-fork-commit")

        assert parent_remote == parent_local == "main"
        assert fork_remote == fork_local == repo.git("merge-base", "main", "a")

    def test_attaches_branch_without_worktree_and_from_detached_head(
        self, repo: RepoHelper
    ) -> None:
        repo.git("branch", "no-wt")
        repo.git("checkout", "--detach")

        cmd_attach(_ns(parent="main", branch="no-wt"))

        assert discover().parent_of["no-wt"] == "main"
        assert repo.git("config", "branch.no-wt.tree-fork-commit") == repo.git("rev-parse", "main")

    def test_two_step_adoption_of_non_descendant_warns_and_records_merge_base(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        repo.git("branch", "feature")
        repo.checkout("feature")
        repo.commit("x.txt", "x", "diverge on feature")
        repo.checkout("main")
        repo.commit("m2.txt", "m2", "advance main")

        wt = tmp_path / "wt-feature"
        repo.git("worktree", "add", str(wt), "feature")
        cmd_attach(_ns(parent="main", branch="feature"))

        assert discover().parent_of["feature"] == "main"
        assert "does not appear to descend" in capsys.readouterr().err
        fork = repo.git("config", "branch.feature.tree-fork-commit")
        assert fork == repo.git("merge-base", "main", "feature")
        assert fork != repo.git("rev-parse", "main")

    def test_named_branch_reattach_keeps_valid_fork_and_honors_explicit_fork(
        self, repo: RepoHelper, tmp_path, capsys
    ) -> None:
        repo.commit("m.txt", "m1", "M1")
        m1 = repo.head
        repo.branch("b", parent="main")
        repo.git("config", "branch.b.tree-fork-commit", m1)
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "b1.txt").write_text("b1")
        repo.git("add", "b1.txt", cwd=wt_b)
        repo.git("commit", "-m", "B1", cwd=wt_b)
        b1 = repo.git("rev-parse", "b")
        (wt_b / "b2.txt").write_text("b2")
        repo.git("add", "b2.txt", cwd=wt_b)
        repo.git("commit", "-m", "B2", cwd=wt_b)

        repo.git("commit", "--amend", "-m", "M1 rewritten")
        cmd_attach(_ns(parent="main", branch="b"))
        assert repo.git("config", "branch.b.tree-fork-commit") == m1
        assert f"(kept fork {m1[:9]})" in capsys.readouterr().err

        cmd_attach(_ns(parent="main", branch="b", fork=b1[:9]))
        assert repo.git("config", "branch.b.tree-fork-commit") == b1
        assert "does not appear to descend" not in capsys.readouterr().err

    def test_named_branch_rejects_nonexistent_self_and_cycle(self, repo: RepoHelper) -> None:
        repo.git("tag", "v1")
        for bad in ("v1", "origin/main", "no-such-branch"):
            with pytest.raises(TreeError) as exc:
                cmd_attach(_ns(parent="main", branch=bad))
            assert exc.value.code == 4
            assert "No such branch" in exc.value.message
            assert (
                repo.git("config", "--get", f"branch.{bad}.tree-parent-branch", check=False) == ""
            )

        repo.branch("a", parent="main")
        repo.branch("b", parent="a")
        with pytest.raises(TreeError) as exc:
            cmd_attach(_ns(parent="a", branch="a"))
        assert exc.value.code == 4
        with pytest.raises(TreeError) as exc:
            cmd_attach(_ns(parent="b", branch="a"))
        assert exc.value.code == 4
        assert discover().parent_of["a"] == "main"

    def test_named_branch_rejects_disjoint_history_from_other_worktree(
        self, repo: RepoHelper, tmp_path
    ) -> None:
        orphan_wt = tmp_path / "orphan-wt"
        repo.git("worktree", "add", "--detach", str(orphan_wt))
        _git("checkout", "--orphan", "orphan", cwd=orphan_wt)
        (orphan_wt / "o.txt").write_text("orphan")
        _git("add", "o.txt", cwd=orphan_wt)
        _git("commit", "-m", "orphan root", cwd=orphan_wt)
        repo.git("worktree", "remove", str(orphan_wt))

        with pytest.raises(TreeError) as exc:
            cmd_attach(_ns(parent="main", branch="orphan"))
        assert exc.value.code == 4
        assert "No common history" in exc.value.message
        assert "orphan" not in discover().parent_of

    def test_same_named_tag_does_not_corrupt_fork_or_bypass_ancestry(
        self, repo: RepoHelper
    ) -> None:
        repo.git("branch", "side")
        repo.checkout("side")
        repo.commit("s1.txt", "s1", "S1")
        side_tip = repo.head

        repo.checkout("main")
        repo.commit("m1.txt", "m1", "M1")
        m1 = repo.head
        repo.git("checkout", "-b", "feature")
        repo.commit("f1.txt", "f1", "F1")
        f1 = repo.head
        repo.checkout("main")

        repo.git("tag", "feature", side_tip)

        with pytest.raises(TreeError) as exc:
            cmd_attach(_ns(parent="main", branch="feature", fork=side_tip))
        assert exc.value.code == 4
        assert repo.git("config", "--get", "branch.feature.tree-parent-branch", check=False) == ""
        assert repo.git("config", "--get", "branch.feature.tree-fork-commit", check=False) == ""

        cmd_attach(_ns(parent="main", branch="feature"))
        assert repo.git("config", "branch.feature.tree-parent-branch") == "main"
        assert repo.git("config", "branch.feature.tree-fork-commit") == m1

        repo.git("commit", "--amend", "-m", "M1 rewritten")
        cmd_attach(_ns(parent="main", branch="feature"))
        assert repo.git("config", "branch.feature.tree-fork-commit") == m1

        cmd_attach(_ns(parent="main", branch="feature", fork=f1))
        assert repo.git("config", "branch.feature.tree-fork-commit") == f1

    def test_picker_uses_exact_names_and_branch_fork(self, repo: RepoHelper, monkeypatch) -> None:
        base = repo.head
        repo.commit("parent")
        tip = repo.head
        repo.git("checkout", "-b", "topic")
        repo.git("tag", "main", base)
        repo.git("tag", "topic", base)
        monkeypatch.setattr(FZF_SELECT, lambda items, **kwargs: items)

        cmd_attach(_ns())

        assert repo.git("config", "branch.topic.tree-parent-branch") == "main"
        assert repo.git("config", "branch.topic.tree-fork-commit") == tip

    def test_same_named_tag_on_parent_resolves_parent_branch(self, repo: RepoHelper) -> None:
        base_old = repo.head
        repo.git("checkout", "-b", "base")
        repo.commit("b1.txt", "b1", "B1")
        b1 = repo.head
        repo.git("branch", "feature")
        repo.checkout("main")
        repo.git("tag", "base", base_old)

        cmd_attach(_ns(parent="base", branch="feature"))
        assert repo.git("config", "branch.feature.tree-parent-branch") == "base"
        assert repo.git("config", "branch.feature.tree-fork-commit") == b1

        cmd_attach(_ns(parent="base", branch="feature", fork="base"))
        assert repo.git("config", "branch.feature.tree-fork-commit") == b1

    def test_legacy_heads_prefixed_config_works_for_forest_and_implicit_attach(
        self, repo: RepoHelper, capsys
    ) -> None:
        repo.git("branch", "side")
        repo.checkout("side")
        repo.commit("side.txt", "side", "Side")
        side_tip = repo.head

        repo.checkout("main")
        repo.commit("m1.txt", "m1", "M1")
        m1 = repo.head
        repo.git("checkout", "-b", "stable")
        repo.commit("s1.txt", "s1", "S1")
        s1 = repo.head
        repo.git("branch", "leaf")
        repo.git("tag", "stable", side_tip)

        repo.git("config", "branch.heads/stable.tree-parent-branch", "main")
        repo.git("config", "branch.heads/stable.tree-fork-commit", m1)
        repo.git("config", "branch.leaf.tree-parent-branch", "heads/stable")
        repo.git("config", "branch.leaf.tree-fork-commit", s1)

        capsys.readouterr()
        main(["--json"])
        forest = json.loads(capsys.readouterr().out)
        by = {b["name"]: b for b in forest["branches"]}
        assert forest["current"] == "stable"
        assert by["stable"]["parent"] == "main"
        assert by["stable"]["fork_commit"] == m1
        assert by["leaf"]["parent"] == "stable"
        assert by["leaf"]["fork_commit"] == s1

        cmd_attach(_ns(parent="main"))
        assert repo.git("config", "branch.heads/stable.tree-parent-branch") == "main"
        assert repo.git("config", "branch.heads/stable.tree-fork-commit") == m1

        cmd_attach(_ns(parent="main", fork=s1))
        assert repo.git("config", "branch.heads/stable.tree-fork-commit") == s1

        with pytest.raises(TreeError) as exc:
            cmd_attach(_ns(parent="main", fork=side_tip))
        assert exc.value.code == 4


class TestDetach:
    def _branch_config(self, repo: RepoHelper, branch: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "config", f"branch.{branch}.tree-parent-branch"],
            cwd=repo.work,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_removes_tree_parent(self, repo: RepoHelper, monkeypatch) -> None:
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_detach(_ns())
        assert self._branch_config(repo, "feature").returncode != 0

    def test_yes_skips_confirmation(self, repo: RepoHelper, monkeypatch) -> None:
        repo.branch("feature", parent="main")
        repo.checkout("main")

        def _no_confirm(_message: str) -> bool:
            raise AssertionError("confirm should not be consulted with --yes")

        monkeypatch.setattr("builtins.input", _no_confirm)
        cmd_detach(_ns(branch="feature", yes=True))

        assert self._branch_config(repo, "feature").returncode != 0

    def test_declined_confirmation_keeps_parent(self, repo: RepoHelper, monkeypatch) -> None:
        repo.branch("feature", parent="main")
        repo.checkout("feature")
        monkeypatch.setattr("builtins.input", lambda _: "n")
        cmd_detach(_ns())
        # Config untouched: still attached to main.
        result = self._branch_config(repo, "feature")
        assert result.returncode == 0
        assert result.stdout.strip() == "main"

    def test_detach_with_children_lists_remaining_trees(
        self, repo: RepoHelper, capsys, monkeypatch
    ) -> None:
        # mid is a tree-child of main and parent of leaf. Detaching mid splits the forest:
        # mid+leaf become their own tree, and main's tree (now without mid) is "remaining".
        repo.branch("topic", parent="main")
        repo.branch("mid", parent="main")
        repo.branch("leaf", parent="mid")
        repo.checkout("mid")

        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_detach(_ns())

        # Forest actually split: mid is now a root carrying leaf; main keeps topic.
        graph = discover()
        assert "mid" not in graph.parent_of
        assert graph.parent_of["leaf"] == "mid"
        assert graph.parent_of["topic"] == "main"
        assert roots(graph) == ["main", "mid"]

        err = capsys.readouterr().err
        assert "Detaching 'mid' from 'main'." in err
        assert "Branch 'mid' and its children will form a separate tree" in err
        assert "└── 'leaf'" in err
        assert "Remaining tree(s):" in err
        assert "topic" in err  # still under main

    def test_detach_breaks_manual_cycle(self, repo: RepoHelper, monkeypatch, capsys) -> None:
        # A hand-edited config can hold a cycle. discover() now warns and prunes the cyclic
        # edges rather than raising, so detach runs its normal graph path and still unsets
        # the config, breaking the cycle.
        repo.git("branch", "a")
        repo.git("branch", "b")
        repo.set_parent("a", "b")
        repo.set_parent("b", "a")  # a <-> b cycle
        monkeypatch.setattr("builtins.input", lambda _: "y")

        cmd_detach(_ns(branch="a"))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "'a' → 'b' → 'a'" in captured.err
        assert "Detached 'a' (was child of 'b')" in captured.err

        assert self._branch_config(repo, "a").returncode != 0  # a's tree config is unset
        graph = discover()  # no longer raises; the cycle is broken
        assert "a" not in graph.parent_of
        assert graph.parent_of["b"] == "a"

    def test_detach_not_in_tree_exits(self, repo: RepoHelper) -> None:
        repo.git("branch", "orphan")
        repo.checkout("orphan")

        with pytest.raises(TreeError) as exc:
            cmd_detach(_ns())
        assert exc.value.code == 5


class TestDetachRemoteAnchor:
    def test_detached_subtree_keeps_a_pushable_remote(self, repo: RepoHelper, tmp_path) -> None:
        """A tree's remote lives on its root, so a new root needs one carried over.

        `rebase` and `split` already do this when they re-root a subtree; `detach` did not, so
        the detached subtree had no remote and the next `push` refused with a config hint.
        """
        repo.branch("A", parent="main")
        repo.worktree("A", str(tmp_path / "wt-A"))
        repo.branch("B", parent="A")
        repo.worktree("B", str(tmp_path / "wt-B"))
        repo.git("config", "branch.main.remote", "origin")

        cmd_detach(cli_args(branch="A", yes=True))

        assert repo.git("config", "--get", "branch.A.remote", check=False) == "origin"
        assert repo.git("config", "--get", "branch.main.remote", check=False) == "origin"


class TestDetachDryRun:
    def _snapshot(self, repo: RepoHelper, worktrees: list[Path]) -> dict[str, object]:
        indexes = {}
        for wt in worktrees:
            idx = wt / repo.git("rev-parse", "--git-path", "index", cwd=wt)
            indexes[str(wt)] = idx.read_bytes()
        return {
            "refs": repo.git("show-ref"),
            "config": subprocess.run(
                ["git", "config", "--local", "--list", "-z"],
                cwd=repo.work,
                capture_output=True,
                check=True,
            ).stdout,
            "worktrees": subprocess.run(
                ["git", "worktree", "list", "--porcelain", "-z"],
                cwd=repo.work,
                capture_output=True,
                check=True,
            ).stdout,
            "indexes": indexes,
        }

    def _bump_mtime(self, path: Path) -> None:
        st = path.stat()
        os.utime(path, (st.st_atime + 10, st.st_mtime + 10))

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_dry_run_changes_nothing_and_matches_real_preview(
        self, repo: RepoHelper, tmp_path, monkeypatch, capsys, json_mode: bool
    ) -> None:
        repo.git("config", "branch.main.remote", "origin")
        repo.branch("topic", parent="main")
        repo.branch("mid", parent="main")
        wt_mid = repo.worktree("mid", str(tmp_path / "wt-mid"))
        repo.branch("leaf", parent="mid")
        wt_leaf = repo.worktree("leaf", str(tmp_path / "wt-leaf"))
        self._bump_mtime(repo.work / "init.txt")
        self._bump_mtime(wt_mid / "init.txt")
        self._bump_mtime(wt_leaf / "init.txt")

        before = self._snapshot(repo, [repo.work, wt_mid, wt_leaf])
        monkeypatch.setattr("builtins.input", lambda _: pytest.fail("prompted"))

        extra = ["--json"] if json_mode else []
        main(["detach", "mid", "--dry-run", *extra])
        dry = capsys.readouterr()

        assert self._snapshot(repo, [repo.work, wt_mid, wt_leaf]) == before
        assert repo.git("config", "--get", "branch.mid.remote", check=False) == ""
        assert "Detaching 'mid' from 'main'." in dry.err
        assert "Branch 'mid' and its children will form a separate tree:" in dry.err
        assert "└── 'leaf'" in dry.err
        if json_mode:
            assert json.loads(dry.out) == {"command": "detach", "ok": True}
        else:
            assert dry.out == ""

        main(["detach", "mid", "-y", *extra])
        real = capsys.readouterr()

        assert real.out == dry.out
        assert real.err.startswith(dry.err)
        assert "mid" not in discover().parent_of
        assert discover().parent_of["leaf"] == "mid"
        assert repo.git("config", "--get", "branch.mid.remote") == "origin"

    def test_dry_run_overrides_yes_on_leaf_branch(
        self, repo: RepoHelper, monkeypatch, capsys
    ) -> None:
        repo.branch("leaf", parent="main")
        self._bump_mtime(repo.work / "init.txt")
        before = self._snapshot(repo, [repo.work])
        monkeypatch.setattr("builtins.input", lambda _: pytest.fail("prompted"))

        main(["detach", "leaf", "--dry-run", "-y"])
        dry = capsys.readouterr()

        assert dry.out == ""
        assert dry.err == "Detaching 'leaf' from 'main'.\n"
        assert self._snapshot(repo, [repo.work]) == before

        main(["detach", "leaf", "-y"])
        real = capsys.readouterr()
        assert real.err.startswith(dry.err)
        assert "leaf" not in discover().parent_of

    def test_dry_run_matches_real_on_cyclic_config(
        self, repo: RepoHelper, monkeypatch, capsys
    ) -> None:
        repo.git("branch", "a")
        repo.git("branch", "b")
        repo.set_parent("a", "b")
        repo.set_parent("b", "a")
        before = self._snapshot(repo, [repo.work])
        monkeypatch.setattr("builtins.input", lambda _: pytest.fail("prompted"))

        main(["detach", "a", "--dry-run"])
        dry = capsys.readouterr()

        assert self._snapshot(repo, [repo.work]) == before
        assert "'a' → 'b' → 'a'" in dry.err
        assert "Detaching 'a' from 'b'." in dry.err

        main(["detach", "a", "-y"])
        real = capsys.readouterr()
        assert real.err.startswith(dry.err)
        assert "a" not in discover().parent_of

    @pytest.mark.parametrize(
        ("setup", "argv", "expected_code", "expected_kind"),
        [
            ("root", ["detach", "main"], 5, "not_a_tree_branch"),
            ("untracked", ["detach", "orphan"], 5, "not_a_tree_branch"),
            ("missing", ["detach", "no-such-branch"], 5, "not_a_tree_branch"),
            ("detached", ["detach"], 4, "precondition"),
        ],
    )
    def test_refusal_classes_match_real_run(
        self,
        repo: RepoHelper,
        capsys,
        setup: str,
        argv: list[str],
        expected_code: int,
        expected_kind: str,
    ) -> None:
        if setup == "untracked":
            repo.git("branch", "orphan")
        elif setup == "detached":
            repo.git("checkout", "--detach", "HEAD")

        before = self._snapshot(repo, [repo.work])

        with pytest.raises(SystemExit) as dry_exc:
            main([*argv, "--dry-run", "--json"])
        dry_cap = capsys.readouterr()
        assert self._snapshot(repo, [repo.work]) == before

        with pytest.raises(SystemExit) as real_exc:
            main([*argv, "-y", "--json"])
        real_cap = capsys.readouterr()

        assert dry_exc.value.code == real_exc.value.code == expected_code
        dry_env = json.loads(dry_cap.out)
        real_env = json.loads(real_cap.out)
        assert dry_env == real_env
        assert dry_env["error"]["kind"] == expected_kind
        assert dry_cap.err == real_cap.err
