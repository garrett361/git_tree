from __future__ import annotations

import json
from pathlib import Path

from git_tree._git import _TreeConfig
from git_tree._graph import (
    BranchInfo,
    WorktreeRecord,
    build_graph,
    discover,
    roots,
    warn_graph_diagnostics,
)
from git_tree.cli import main

from .conftest import RepoHelper


class TestDiscover:
    def test_reads_tree_parent_config(self, repo: RepoHelper) -> None:
        repo.branch("feature-a", parent="main")
        graph = discover()
        assert graph.parent_of["feature-a"] == "main"

    def test_literal_heads_branch_takes_precedence_over_legacy_alias(
        self, repo: RepoHelper
    ) -> None:
        repo.branch("topic")
        repo.branch("heads/topic", parent="main")
        repo.branch("leaf", parent="heads/topic")
        repo.commit("later")
        repo.git("tag", "topic")

        graph = discover()

        assert graph.parent_of == {"heads/topic": "main", "leaf": "heads/topic"}
        assert graph.downstream_from("main") == ["heads/topic", "leaf"]
        assert graph.orphans == []

    def test_branches_without_config_excluded(self, repo: RepoHelper) -> None:
        repo.git("branch", "no-config")
        graph = discover()
        assert "no-config" not in graph.parent_of

    def test_children_of_populated(self, repo: RepoHelper) -> None:
        repo.branch("child1", parent="main")
        repo.branch("child2", parent="main")
        graph = discover()
        assert set(graph.children_of["main"]) == {"child1", "child2"}

    def test_deleted_parent_skipped_with_warning(self, repo: RepoHelper, capsys) -> None:
        """Branch whose tree-parent was deleted should be excluded, not crash."""
        repo.branch("child", parent="main")
        repo.branch("grandchild", parent="child")
        repo.git("branch", "-D", "child")

        graph = discover()
        assert "child" not in graph.parent_of
        assert "grandchild" not in graph.parent_of
        assert "grandchild" not in graph.branches
        assert graph.orphans == [("grandchild", "child")]
        assert capsys.readouterr().err == ""
        warn_graph_diagnostics(graph)
        err = capsys.readouterr().err
        assert "grandchild" in err
        assert "child" in err

    def test_recovered_rebase_precedes_later_force_checkout(
        self, repo: RepoHelper, tmp_path: Path, capsys
    ) -> None:
        repo.commit("shared.txt", "base\n", "base")
        repo.branch("feat", parent="main")
        wt_feat = repo.worktree("feat", str(tmp_path / "wt-feat"))
        (wt_feat / "shared.txt").write_text("feat\n")
        repo.git("add", "shared.txt", cwd=wt_feat)
        repo.git("commit", "-m", "feat change", cwd=wt_feat)

        repo.commit("shared.txt", "main\n", "main change")
        repo.git("rebase", "main", cwd=wt_feat, check=False)

        extra_wt = tmp_path / "wt-z-extra"
        repo.git("worktree", "add", "--force", str(extra_wt), "feat")

        graph = discover()
        assert graph.worktree_of["feat"] == wt_feat.resolve()

        main(["--json"])
        payload = json.loads(capsys.readouterr().out)
        by_name = {b["name"]: b for b in payload["branches"]}
        assert by_name["feat"]["worktree"] == str(wt_feat.resolve())
        assert by_name["feat"]["rebase_in_progress"] is True
        assert by_name["feat"]["conflicted"] == 1


class TestDownstream:
    def test_linear_descendants(self, repo: RepoHelper) -> None:
        repo.branch("b", parent="main")
        repo.branch("c", parent="b")
        repo.branch("d", parent="c")
        graph = discover()
        assert graph.downstream_from("main") == ["b", "c", "d"]

    def test_fork_descendants(self, repo: RepoHelper) -> None:
        repo.branch("b1", parent="main")
        repo.branch("b2", parent="main")
        repo.branch("c", parent="b1")
        graph = discover()
        desc = graph.downstream_from("main")
        assert "b1" in desc
        assert "b2" in desc
        assert "c" in desc
        assert desc.index("b1") < desc.index("c")

    def test_no_descendants(self, repo: RepoHelper) -> None:
        repo.branch("leaf", parent="main")
        graph = discover()
        assert graph.downstream_from("leaf") == []


class TestBuildGraph:
    def test_root_edges_and_worktrees(self) -> None:
        main_wt = Path("/repo")
        feat_wt = Path("/wt/feat")
        graph = build_graph(
            {
                "main": _TreeConfig("main", "", ""),
                "solo": _TreeConfig("solo", "", ""),
                "feat": _TreeConfig("feat", "main", "aaa111"),
                "leaf": _TreeConfig("leaf", "feat", "bbb222"),
            },
            worktrees=[
                WorktreeRecord(main_wt, branch="main"),
                WorktreeRecord(feat_wt, branch="feat"),
            ],
        )

        assert roots(graph) == ["main"]
        assert graph.main_worktree == main_wt
        assert graph.parent_of == {"feat": "main", "leaf": "feat"}
        assert graph.children_of == {"main": ["feat"], "feat": ["leaf"]}
        assert graph.worktree_of == {"main": main_wt, "feat": feat_wt}
        assert graph.branches == {
            "feat": BranchInfo("feat", worktree=feat_wt, fork_commit="aaa111"),
            "leaf": BranchInfo("leaf", worktree=None, fork_commit="bbb222"),
        }
        assert graph.orphans == []
        assert graph.cycles == []

    def test_orphan_recorded_and_excluded_from_edges(self) -> None:
        graph = build_graph(
            {
                "main": _TreeConfig("main", "", ""),
                "good": _TreeConfig("good", "main", "111"),
                "lost": _TreeConfig("lost", "deleted", "222"),
            }
        )

        assert graph.orphans == [("lost", "deleted")]
        assert graph.parent_of == {"good": "main"}
        assert graph.children_of == {"main": ["good"]}
        assert "lost" not in graph.branches

    def test_cycle_pruned_while_preserving_healthy_edges(self) -> None:
        graph = build_graph(
            {
                "main": _TreeConfig("main", "", ""),
                "ok": _TreeConfig("ok", "main", "111"),
                "a": _TreeConfig("a", "b", "222"),
                "b": _TreeConfig("b", "a", "333"),
                "tail": _TreeConfig("tail", "a", "444"),
                "self": _TreeConfig("self", "self", "555"),
            }
        )

        assert graph.cycles == [["a", "b"], ["self"]]
        assert graph.parent_of == {"ok": "main", "tail": "a"}
        assert graph.children_of == {"main": ["ok"], "a": ["tail"]}
        assert {"a", "b", "self"} <= set(graph.branches)

    def test_detached_and_prunable_worktrees(self) -> None:
        main_wt = Path("/repo")
        rebasing_wt = Path("/wt/rebasing")
        plain_detached = Path("/wt/detached")
        prunable_wt = Path("/wt/gone")

        graph = build_graph(
            {
                "main": _TreeConfig("main", "", ""),
                "a": _TreeConfig("a", "main", ""),
                "b": _TreeConfig("b", "a", ""),
                "c": _TreeConfig("c", "b", ""),
            },
            worktrees=[
                WorktreeRecord(main_wt, detached=True),
                WorktreeRecord(rebasing_wt, detached=True),
                WorktreeRecord(plain_detached, detached=True),
                WorktreeRecord(prunable_wt, detached=True, prunable=True),
            ],
            rebased_branches={
                main_wt: "a",
                rebasing_wt: "b",
                prunable_wt: "c",
            },
        )

        assert graph.main_worktree == main_wt
        assert graph.worktree_of == {"a": main_wt, "b": rebasing_wt}
        assert graph.branches["a"].worktree == main_wt
        assert graph.branches["b"].worktree == rebasing_wt
        assert graph.branches["c"].worktree is None

    def test_recovered_rebase_takes_precedence_over_later_checkout(self) -> None:
        main_wt = Path("/repo")
        rebasing_wt = Path("/wt/rebasing")
        extra_wt = Path("/wt/extra")

        graph = build_graph(
            {
                "main": _TreeConfig("main", "", ""),
                "feat": _TreeConfig("feat", "main", ""),
            },
            worktrees=[
                WorktreeRecord(main_wt, branch="main"),
                WorktreeRecord(rebasing_wt, detached=True),
                WorktreeRecord(extra_wt, branch="feat"),
            ],
            rebased_branches={rebasing_wt: "feat"},
        )

        assert graph.worktree_of["feat"] == rebasing_wt
        assert graph.branches["feat"].worktree == rebasing_wt
