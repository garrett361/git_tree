from __future__ import annotations

from git_tree._display import _git_status_summary, _hydrate, format_tree
from git_tree._graph import BranchInfo, discover
from git_tree._worktree import _worktree_status
from git_tree.cli import cmd_tree, main

from .conftest import RepoHelper, cli_args


class TestFormatTree:
    def test_empty_repo_prints_registration_hint(self, repo: RepoHelper, capsys) -> None:
        cmd_tree(cli_args())
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "No tree-branches registered" in captured.err

    def test_connectors_and_nesting(self, repo: RepoHelper) -> None:
        # main branches into a and b (siblings), and b continues to c. Connector glyphs
        # distinguish an intermediate sibling (├──) from the last child (└──), and nesting
        # depth grows down the chain.
        repo.branch("a", parent="main")
        repo.branch("b", parent="main")
        repo.branch("c", parent="b")
        graph = discover()
        output = format_tree(graph, root="main")
        lines = output.splitlines()

        assert lines[0] == "main"
        assert "├──" in output  # an intermediate sibling
        assert "└──" in output  # the last child at a level
        for name in ("a", "b", "c"):
            assert f"── {name}" in output

        b_line = next(line for line in lines if "── b" in line)
        c_line = next(line for line in lines if "── c" in line)
        b_indent = len(b_line) - len(b_line.lstrip())
        c_indent = len(c_line) - len(c_line.lstrip())
        assert c_indent > b_indent  # c nested under b

    def test_custom_root(self, repo: RepoHelper) -> None:
        repo.branch("b", parent="main")
        repo.branch("c", parent="b")
        graph = discover()
        output = format_tree(graph, root="b")
        lines = output.splitlines()
        assert lines[0] == "b"
        assert "c" in output

    def test_no_worktree_annotation(self, repo: RepoHelper) -> None:
        repo.branch("feature", parent="main")
        graph = discover()
        output = format_tree(graph, root="main")
        assert "(no worktree)" in output


class TestCmdTreeForest:
    def test_all_renders_every_root(self, repo: RepoHelper, capsys) -> None:
        # A stack rooted at main, plus a separate forest whose base branch has no
        # tree-parent (so it isn't reachable from main). `--all` shows both.
        repo.branch("topic", parent="main")
        repo.git("branch", "standalone")  # real branch, not registered in the tree
        repo.branch("leaf", parent="standalone")

        cmd_tree(cli_args(all=True))
        out = capsys.readouterr().out

        assert "topic" in out
        # A root whose base isn't main — only visible with --all.
        assert "standalone" in out
        assert "leaf" in out

    def test_default_shows_only_current_tree(self, repo: RepoHelper, capsys) -> None:
        # Two trees; standing in the `standalone` tree, the default view shows only it.
        repo.branch("topic", parent="main")  # main's tree
        repo.git("branch", "standalone")
        repo.branch("leaf", parent="standalone")  # standalone's tree
        repo.checkout("leaf")

        cmd_tree(cli_args())
        out = capsys.readouterr().out

        assert "standalone" in out
        assert "leaf" in out
        assert "topic" not in out  # main's tree is not the current tree

    def test_default_off_tree_points_to_all(self, repo: RepoHelper, capsys) -> None:
        # On a branch in no tree while other trees exist: don't dump everything.
        repo.git("branch", "standalone")
        repo.branch("leaf", parent="standalone")
        repo.checkout("main")  # main has no tree-parent and no children -> not a tree-branch

        cmd_tree(cli_args())
        captured = capsys.readouterr()

        assert captured.out == ""
        assert "Not on a tree-branch" in captured.err
        assert "--all" in captured.err
        assert "leaf" not in captured.err

    def test_all_flag_parses_via_cli(self, repo: RepoHelper, capsys) -> None:
        repo.branch("topic", parent="main")
        repo.git("branch", "standalone")
        repo.branch("leaf", parent="standalone")

        main(["--all"])  # `git tree --all`
        out = capsys.readouterr().out
        assert "topic" in out
        assert "standalone" in out


class TestStatusSummary:
    def test_counts_staged_type_change(self, repo: RepoHelper, tmp_path) -> None:
        repo.branch("feat", parent="main")
        wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
        (wt / "f").write_text("content")
        repo.git("add", "f", cwd=wt)
        repo.git("commit", "-m", "add f", cwd=wt)

        # Replace the regular file with a symlink and stage it -> "T " (type-change).
        (wt / "f").unlink()
        (wt / "f").symlink_to("target")
        repo.git("add", "f", cwd=wt)

        summary = _git_status_summary("feat", BranchInfo(name="feat", worktree=wt), remote=None)
        assert "+1" in summary  # counted as staged (T was previously ignored)


class TestWorktreeStatus:
    def test_rename_counts_once_with_line_separator_in_destination(self, repo: RepoHelper) -> None:
        repo.git("config", "core.quotePath", "false")
        repo.git("mv", "init.txt", "new\u2028?? name")

        status = _worktree_status(repo.work)

        assert (status.staged, status.modified, status.untracked) == (1, 0, 0)

    def test_tallies_staged_modified_untracked(self, repo: RepoHelper, tmp_path) -> None:
        repo.branch("feat", parent="main")
        wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
        (wt / "t").write_text("tracked")
        repo.git("add", "t", cwd=wt)
        repo.git("commit", "-m", "add t", cwd=wt)

        (wt / "s").write_text("staged new")
        repo.git("add", "s", cwd=wt)  # "A " -> staged
        (wt / "t").write_text("changed")  # " M" -> modified (unstaged)
        (wt / "u").write_text("untracked")  # "??" -> untracked

        status = _worktree_status(wt)
        assert (status.staged, status.modified, status.untracked, status.conflicted) == (1, 1, 1, 0)
        assert status.dirty is True

        # A freshly checked-out worktree with no edits tallies zero and is not dirty.
        repo.branch("clean", parent="main")
        clean_wt = repo.worktree("clean", str(tmp_path / "wt-clean"))
        clean = _worktree_status(clean_wt)
        assert (clean.staged, clean.modified, clean.untracked, clean.conflicted) == (0, 0, 0, 0)
        assert clean.dirty is False


class TestStatusRemote:
    def test_status_uses_root_remote(self, repo: RepoHelper, capsys, tmp_path) -> None:
        # The tree's root points at a second remote; ahead/behind is computed against it.
        upstream = tmp_path / "upstream.git"
        upstream.mkdir()
        repo.git("init", "--bare", cwd=upstream)
        repo.git("remote", "add", "upstream", str(upstream))
        repo.git("config", "branch.main.remote", "upstream")

        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        (wt / "c1.txt").write_text("c1")
        repo.git("add", "c1.txt", cwd=wt)
        repo.git("commit", "-m", "c1", cwd=wt)
        repo.git("push", "-u", "upstream", "child", cwd=wt)  # upstream/child now exists
        (wt / "c2.txt").write_text("c2")
        repo.git("add", "c2.txt", cwd=wt)
        repo.git("commit", "-m", "c2", cwd=wt)  # 1 ahead of upstream/child

        cmd_tree(cli_args())
        out = capsys.readouterr().out
        assert "⇡1" in out  # ahead computed against upstream/child, not origin

    def test_status_no_root_remote_is_graceful(self, repo: RepoHelper, capsys, tmp_path) -> None:
        # Root has no remote: render must not error and must show no ahead/behind markers.
        repo.git("config", "--unset", "branch.main.remote")
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        (wt / "c1.txt").write_text("c1")
        repo.git("add", "c1.txt", cwd=wt)
        repo.git("commit", "-m", "c1", cwd=wt)

        cmd_tree(cli_args())
        out = capsys.readouterr().out
        assert "child" in out
        assert "⇡" not in out
        assert "⇣" not in out


class TestHydrate:
    def test_human_hydrate_skips_json_only_fields(self, repo: RepoHelper, tmp_path) -> None:
        repo.commit("f.txt", "base", "base")

        repo.branch("rebasing", parent="main")
        wt_rebasing = repo.worktree("rebasing", str(tmp_path / "wt-rebasing"))
        (wt_rebasing / "f.txt").write_text("from rebasing")
        repo.git("add", "f.txt", cwd=wt_rebasing)
        repo.git("commit", "-m", "rebasing change", cwd=wt_rebasing)
        repo.commit("f.txt", "from main", "main change")
        repo.git("rebase", "main", cwd=wt_rebasing, check=False)

        repo.branch("P", parent="main")
        wt_p = repo.worktree("P", str(tmp_path / "wt-P"))
        (wt_p / "p.txt").write_text("a")
        repo.git("add", "p.txt", cwd=wt_p)
        repo.git("commit", "-m", "A", cwd=wt_p)
        a_copy = repo.git("rev-parse", "P")

        repo.git("branch", "stale", "P")
        wt_stale = repo.worktree("stale", str(tmp_path / "wt-stale"))
        (wt_stale / "s.txt").write_text("s")
        repo.git("add", "s.txt", cwd=wt_stale)
        repo.git("commit", "-m", "S1", cwd=wt_stale)

        repo.git("reset", "--hard", "main", cwd=wt_p)
        (wt_p / "x.txt").write_text("x")
        repo.git("add", "x.txt", cwd=wt_p)
        repo.git("commit", "-m", "X", cwd=wt_p)
        repo.git("cherry-pick", a_copy, cwd=wt_p)
        repo.set_parent("stale", "P")

        graph = discover()
        human = _hydrate(graph, ["rebasing", "stale"])
        assert human["rebasing"].json is None
        assert human["stale"].json is None

        full = _hydrate(graph, ["rebasing", "stale"], include_json=True)
        assert full["rebasing"].json is not None
        assert full["rebasing"].json.rebase_in_progress is True
        assert full["stale"].json is not None
        assert full["stale"].json.stale_fork == a_copy
