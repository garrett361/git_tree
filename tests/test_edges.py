from __future__ import annotations

import json

import pytest

from git_tree._graph import discover, roots, warn_graph_diagnostics
from git_tree.cli import main

from .conftest import RepoHelper


class TestGitFailureSurfacesCleanly:
    def test_outside_repo_reports_git_error_not_traceback(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        # Outside any git repo the first git() in discover() exits 128. main() must surface
        # git's own message as a clean error, not a raw CalledProcessError traceback.
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))  # don't find a parent repo

        with pytest.raises(SystemExit):
            main(["remove", "whatever"])

        err = capsys.readouterr().err
        assert err.startswith("error: Git command failed")
        assert "git worktree list --porcelain" in err
        assert "fatal" in err  # git's own stderr is included

    def test_main_renders_tree_error_once_in_human_and_json_modes(
        self, repo: RepoHelper, capsys
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["detach", "main"])
        assert exc.value.code == 5
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == "error: Branch 'main' is not in the tree.\n"

        with pytest.raises(SystemExit) as exc:
            main(["detach", "main", "--json"])
        assert exc.value.code == 5
        captured = capsys.readouterr()
        assert captured.err == "error: Branch 'main' is not in the tree.\n"
        envelope = json.loads(captured.out)
        assert envelope["ok"] is False
        assert envelope["error"]["code"] == 5
        assert envelope["error"]["message"] == "Branch 'main' is not in the tree."

    def test_main_renders_oserror_as_clean_exit_1(self, tmp_path, capsys) -> None:
        not_a_dir = tmp_path / "file"
        not_a_dir.write_text("occupied")
        with pytest.raises(SystemExit) as exc:
            main(["install", "manpage", "--dir", str(not_a_dir)])
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert str(not_a_dir) in captured.err

    def test_remove_from_detached_head_does_not_leak_fatal(
        self, repo: RepoHelper, tmp_path, capsys
    ) -> None:
        repo.branch("A", parent="main")
        repo.worktree("A", str(tmp_path / "wt-A"))
        repo.git("checkout", "--detach")

        main(["remove", "A", "--dry-run"])

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "fatal:" not in captured.err


class TestCycles:
    def test_self_parent_warns_and_prunes(self, repo: RepoHelper, capsys) -> None:
        repo.git("branch", "a")
        repo.set_parent("a", "a")

        graph = discover()
        assert capsys.readouterr().err == ""
        assert graph.cycles == [["a"]]
        warn_graph_diagnostics(graph)
        assert "cycle" in capsys.readouterr().err
        assert "a" not in graph.parent_of
        assert "a" not in graph.children_of

    def test_cycle_node_with_external_child_stays_its_root(self, repo: RepoHelper, capsys) -> None:
        # A cyclic node that also has a non-cyclic child keeps that child: only the cyclic
        # links are dropped, so the node remains a root carrying its healthy descendant.
        repo.git("branch", "a")
        repo.git("branch", "b")
        repo.git("branch", "c")
        repo.set_parent("a", "b")
        repo.set_parent("b", "a")  # a <-> b cycle
        repo.set_parent("c", "b")  # healthy external child of b

        graph = discover()
        assert capsys.readouterr().err == ""
        warn_graph_diagnostics(graph)
        assert "cycle" in capsys.readouterr().err
        assert graph.parent_of["c"] == "b"  # external child kept attached
        assert "a" not in graph.parent_of  # cyclic links dropped
        assert "b" not in graph.parent_of
        assert "b" in roots(graph)  # b remains a root carrying c

    def test_unrelated_cycle_does_not_block_healthy_tree(self, repo: RepoHelper, capsys) -> None:
        repo.branch("feat", parent="main")  # healthy: main -> feat
        repo.git("branch", "x")
        repo.git("branch", "y")
        repo.set_parent("x", "y")  # unrelated x <-> y cycle
        repo.set_parent("y", "x")

        graph = discover()
        assert capsys.readouterr().err == ""
        warn_graph_diagnostics(graph)
        assert "cycle" in capsys.readouterr().err
        # Healthy tree is intact and traversable.
        assert graph.parent_of["feat"] == "main"
        assert graph.children_of["main"] == ["feat"]
        assert graph.downstream_from("main") == ["feat"]
        # Cyclic branches pruned.
        assert "x" not in graph.parent_of
        assert "y" not in graph.parent_of
