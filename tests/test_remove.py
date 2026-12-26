from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from git_tree._cmd_remove import cmd_remove
from git_tree._errors import TreeError
from git_tree._graph import discover
from git_tree._worktree import _has_active_rebase
from git_tree.cli import main

from .conftest import FZF_SELECT, RepoHelper, cli_args, stopped_rebase


def _branch_exists(repo: RepoHelper, name: str) -> bool:
    return repo.git("rev-parse", "--verify", "--quiet", name, check=False) != ""


class TestRemove:
    @pytest.mark.parametrize("command", ["remove", "rebuild"])
    @pytest.mark.parametrize("flags", [[], ["-y"], ["--force"], ["--force", "-y"]])
    def test_refuses_main_worktree_before_confirmation(
        self, repo: RepoHelper, monkeypatch, capsys, command, flags
    ) -> None:
        repo.branch("A", parent="main")
        repo.checkout("A")
        repo.commit("work.txt", "keep this")
        monkeypatch.chdir(repo.worktree("main"))
        refs = repo.git("show-ref")
        worktrees = repo.git("worktree", "list", "--porcelain")

        with pytest.raises(SystemExit) as exc:
            main([command, "A", *flags])

        assert exc.value.code == 4
        error = capsys.readouterr().err
        assert "Check out another branch in the main worktree first" in error
        assert str(repo.work) in error
        assert (repo.work / "work.txt").read_text() == "keep this"
        assert repo.git("show-ref") == refs
        assert repo.git("worktree", "list", "--porcelain") == worktrees
        assert discover().parent_of["A"] == "main"

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
    def test_failed_parent_removal_keeps_deleted_child_detached(self, repo: RepoHelper) -> None:
        repo.branch("a", parent="main")
        repo.branch("b", parent="a")
        parent = repo.worktree("a")
        child = repo.worktree("b")
        repo.git("worktree", "lock", str(parent))
        parent.chmod(0o500)
        try:
            with pytest.raises(SystemExit) as exc:
                main(["remove", "a", "-y", "--force"])
        finally:
            parent.chmod(0o700)

        assert exc.value.code == 1
        assert (parent / "init.txt").exists()
        assert not child.exists()
        assert discover().parent_of == {"a": "main"}
        assert repo.git("config", "branch.a.tree-fork-commit") == repo.head
        assert not repo.git("config", "branch.b.tree-fork-commit", check=False)
        assert repo.git("rev-parse", "b") == repo.head

    def test_main_worktree_in_subtree_blocks_all_removals(
        self, repo: RepoHelper, monkeypatch
    ) -> None:
        repo.branch("A", parent="main")
        repo.branch("B", parent="A")
        repo.branch("C", parent="B")
        repo.checkout("B")
        monkeypatch.chdir(repo.worktree("main"))
        repo.worktree("A")
        repo.worktree("C")
        worktrees = repo.git("worktree", "list", "--porcelain")

        with pytest.raises(SystemExit) as exc:
            main(["remove", "A", "--force", "-y"])

        assert exc.value.code == 4
        assert repo.git("worktree", "list", "--porcelain") == worktrees
        assert discover().parent_of == {"A": "main", "B": "A", "C": "B"}

    def test_yes_skips_confirmation(self, repo: RepoHelper, no_confirm, tmp_path) -> None:
        repo.branch("A", parent="main")
        wt = repo.worktree("A", str(tmp_path / "wt-A"))
        (wt / "a.txt").write_text("a")
        repo.git("add", "a.txt", cwd=wt)
        repo.git("commit", "-m", "a work", cwd=wt)

        cmd_remove(cli_args(branch="A", yes=True))

        assert not wt.exists()
        assert "A" not in discover().parent_of

    def test_removes_worktree_keeps_branch_and_detaches(
        self, repo: RepoHelper, monkeypatch, tmp_path
    ) -> None:
        repo.branch("A", parent="main")
        wt = repo.worktree("A", str(tmp_path / "wt-A"))
        (wt / "a.txt").write_text("a")
        repo.git("add", "a.txt", cwd=wt)
        repo.git("commit", "-m", "a work", cwd=wt)
        a_sha = repo.git("rev-parse", "A")

        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_remove(cli_args(branch="A"))

        # Worktree gone...
        assert "wt-A" not in repo.git("worktree", "list", "--porcelain")
        assert not wt.exists()
        # ...but the branch ref and its commit survive (no data lost)...
        assert _branch_exists(repo, "A")
        assert repo.git("rev-parse", "A") == a_sha
        # ...and it's unregistered from the tree.
        assert "A" not in discover().parent_of

    def test_removes_subtree_children_first(
        self, repo: RepoHelper, monkeypatch, capsys, tmp_path
    ) -> None:
        repo.branch("A", parent="main")
        wt_a = repo.worktree("A", str(tmp_path / "wt-A"))
        (wt_a / "a.txt").write_text("a")
        repo.git("add", "a.txt", cwd=wt_a)
        repo.git("commit", "-m", "a work", cwd=wt_a)
        repo.git("branch", "B", cwd=wt_a)  # B at A's tip
        repo.set_parent("B", "A")
        repo.worktree("B", str(tmp_path / "wt-B"))

        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_remove(cli_args(branch="A"))

        # Both worktrees gone, both branches kept, both unregistered.
        worktrees = repo.git("worktree", "list", "--porcelain")
        assert "wt-A" not in worktrees and "wt-B" not in worktrees
        assert _branch_exists(repo, "A") and _branch_exists(repo, "B")
        graph = discover()
        assert "A" not in graph.parent_of and "B" not in graph.parent_of

        # Child's worktree is removed before the parent's.
        captured = capsys.readouterr()
        assert captured.out == ""
        removes = [ln for ln in captured.err.splitlines() if "git worktree remove" in ln]
        assert len(removes) == 2
        assert "wt-B" in removes[0]
        assert "wt-A" in removes[1]

    def test_aborts_when_a_worktree_is_dirty(self, repo: RepoHelper, monkeypatch, tmp_path) -> None:
        # main -> A -> B; B has uncommitted work, so the whole op is refused atomically.
        repo.branch("A", parent="main")
        wt_a = repo.worktree("A", str(tmp_path / "wt-A"))
        repo.git("branch", "B", cwd=wt_a)
        repo.set_parent("B", "A")
        wt_b = repo.worktree("B", str(tmp_path / "wt-B"))
        (wt_b / "dirty.txt").write_text("uncommitted")  # untracked file

        monkeypatch.setattr("builtins.input", lambda _: "y")
        with pytest.raises(TreeError) as exc:
            cmd_remove(cli_args(branch="A"))

        assert "Uncommitted changes" in exc.value.message
        assert "B" in exc.value.message
        # Nothing removed: both worktrees and the tree registration are intact.
        worktrees = repo.git("worktree", "list", "--porcelain")
        assert "wt-A" in worktrees and "wt-B" in worktrees
        assert "A" in discover().parent_of

    def test_aborts_on_staged_change(self, repo: RepoHelper, monkeypatch, tmp_path) -> None:
        repo.branch("A", parent="main")
        wt = repo.worktree("A", str(tmp_path / "wt-A"))
        (wt / "s.txt").write_text("staged")
        repo.git("add", "s.txt", cwd=wt)  # staged, not committed

        monkeypatch.setattr("builtins.input", lambda _: "y")
        with pytest.raises(TreeError) as exc:
            cmd_remove(cli_args(branch="A"))
        assert "Uncommitted changes" in exc.value.message
        assert wt.exists()
        assert "A" in discover().parent_of

    def test_does_not_touch_siblings(self, repo: RepoHelper, monkeypatch, tmp_path) -> None:
        repo.branch("A", parent="main")
        repo.worktree("A", str(tmp_path / "wt-A"))
        repo.branch("B", parent="main")  # sibling of A, outside A's subtree
        wt_b = repo.worktree("B", str(tmp_path / "wt-B"))

        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_remove(cli_args(branch="A"))

        assert wt_b.exists()
        assert "wt-B" in repo.git("worktree", "list", "--porcelain")
        assert "B" in discover().parent_of

    def test_detaches_worktreeless_branch(self, repo: RepoHelper, monkeypatch) -> None:
        repo.branch("A", parent="main")  # registered, but no worktree

        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_remove(cli_args(branch="A"))

        assert _branch_exists(repo, "A")  # branch kept
        assert "A" not in discover().parent_of  # unregistered

    def test_refuses_to_remove_a_root(self, repo: RepoHelper) -> None:
        repo.branch("A", parent="main")  # main is a root
        with pytest.raises(TreeError) as exc:
            cmd_remove(cli_args(branch="main"))
        assert "not a removable tree-branch" in exc.value.message
        assert "A" in discover().parent_of  # nothing changed

    def test_refuses_to_remove_current_branch(
        self, repo: RepoHelper, monkeypatch, tmp_path
    ) -> None:
        repo.branch("A", parent="main")
        wt = repo.worktree("A", str(tmp_path / "wt-A"))
        monkeypatch.chdir(wt)  # standing on A

        with pytest.raises(TreeError) as exc:
            cmd_remove(cli_args(branch="A"))
        assert "the branch you're on" in exc.value.message
        assert wt.exists()

    def test_declined_confirmation_removes_nothing(
        self, repo: RepoHelper, monkeypatch, tmp_path
    ) -> None:
        repo.branch("A", parent="main")
        wt = repo.worktree("A", str(tmp_path / "wt-A"))

        monkeypatch.setattr("builtins.input", lambda _: "n")
        cmd_remove(cli_args(branch="A"))

        assert wt.exists()
        assert "wt-A" in repo.git("worktree", "list", "--porcelain")
        assert "A" in discover().parent_of

    def test_no_arg_picks_from_worktrees_excluding_current(
        self, repo: RepoHelper, monkeypatch, tmp_path
    ) -> None:
        repo.branch("A", parent="main")
        wt_a = repo.worktree("A", str(tmp_path / "wt-A"))
        repo.branch("B", parent="main")
        repo.worktree("B", str(tmp_path / "wt-B"))
        monkeypatch.chdir(wt_a)  # current branch is A -> excluded from the picker

        captured: dict[str, list[str]] = {}

        def fake_fzf(items, **kw):
            captured["items"] = items
            return ["B"]

        monkeypatch.setattr(FZF_SELECT, fake_fzf)
        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_remove(cli_args())  # no branch arg

        assert captured["items"] == ["B"]  # A (current) excluded
        assert "B" not in discover().parent_of
        assert "wt-B" not in repo.git("worktree", "list", "--porcelain")

    def test_no_arg_with_no_worktrees_errors(self, repo: RepoHelper) -> None:
        with pytest.raises(TreeError) as exc:
            cmd_remove(cli_args())  # only main, no tree-branch worktrees
        assert "No tree-branch worktrees available" in exc.value.message

    def test_no_arg_cancel_removes_nothing(self, repo: RepoHelper, pick_fzf, tmp_path) -> None:
        repo.branch("A", parent="main")
        repo.worktree("A", str(tmp_path / "wt-A"))
        pick_fzf()  # cancelled

        with pytest.raises(TreeError):
            cmd_remove(cli_args())
        assert "A" in discover().parent_of  # nothing removed


class TestRemoveMidRebase:
    """A worktree mid-rebase holds the only reference to work already replayed.

    The branch ref does not move until a rebase completes, so committed branch work is safe;
    what dies with the worktree is every conflict already resolved for earlier commits, which
    lives on the detached HEAD and in `.git/worktrees/<id>/logs/HEAD`, plus the tree config the
    documented resume needs. The dirty gate caught this only by accident, because a stopped
    rebase is usually dirty.
    """

    def test_refuses_and_leaves_the_rebase_intact(self, repo: RepoHelper, tmp_path) -> None:
        wt = stopped_rebase(repo, tmp_path)
        with pytest.raises(TreeError) as exc:
            cmd_remove(cli_args(branch="A", yes=True))

        assert exc.value.code == 4
        # The word "rebase" alone also appears in the dirt gate's `git rebase --abort` advice,
        # so name the gate that must have fired.
        assert "a rebase is in progress" in exc.value.message
        assert wt.exists()
        assert _has_active_rebase(wt)  # not just present: still resumable
        assert "A" in discover().parent_of  # tree config intact, so a resume is still possible

    def test_force_still_removes(self, repo: RepoHelper, tmp_path) -> None:
        wt = stopped_rebase(repo, tmp_path)
        cmd_remove(cli_args(branch="A", yes=True, force=True))
        assert not wt.exists()

    def test_force_warns_naming_the_mid_rebase_branch(
        self, repo: RepoHelper, tmp_path, capsys
    ) -> None:
        wt = stopped_rebase(repo, tmp_path)
        cmd_remove(cli_args(branch="A", yes=True, force=True, dry_run=True))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "will discard the rebase in progress" in captured.err
        assert "A" in captured.err and str(wt) in captured.err
        assert _has_active_rebase(wt)  # --dry-run destroyed nothing


class TestRemoveDisclosesIgnoredFiles:
    def test_notice_is_printed_without_force(self, repo: RepoHelper, tmp_path, capsys) -> None:
        """Said on every path, not only under --force.

        `git status` never reports ignored files, so a clean worktree passes the dirt gate with a
        `.env` or a virtualenv still in it, and removal deletes them unannounced.
        """
        repo.branch("A", parent="main")
        repo.worktree("A", str(tmp_path / "wt-A"))

        cmd_remove(cli_args(branch="A", yes=True, dry_run=True))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "git-ignored files included" in captured.err


@pytest.mark.parametrize("command", ["remove", "rebuild"])
class TestWorktreeRemoval:
    def test_locked_worktree_requires_force(self, repo, capsys, command):
        repo.branch("A", parent="main")
        wt = repo.worktree("A")
        repo.branch("child", parent="A")
        child = repo.worktree("child")
        repo.git("worktree", "lock", "--reason", "on a network share", str(wt))
        before = repo.git("worktree", "list", "--porcelain")

        with pytest.raises(SystemExit) as exc:
            main([command, "A", "-y"])

        assert exc.value.code == 4
        error = capsys.readouterr().err
        assert f"Worktree for 'A' at {wt} is locked" in error and "--force" in error
        assert repo.git("worktree", "list", "--porcelain") == before
        assert (child / "init.txt").exists()
        assert discover().parent_of == {"A": "main", "child": "A"}

    @pytest.mark.parametrize("broken", [False, True])
    def test_force_removes_only_locked_target(self, repo, capsys, command, broken):
        repo.branch("A", parent="main")
        wt = repo.worktree("A", "locked\u2028target ")
        repo.git("worktree", "lock", str(wt))
        if broken:
            (wt / ".git").write_text("garbage\n")
        repo.branch("B")
        other = repo.worktree("B")
        repo.dirty(cwd=other)
        away = other.rename(other.with_name("offline"))
        repo.dirty(cwd=wt)

        main([command, "A", "-y", "--force"])

        preview = capsys.readouterr().err.split("+ git worktree remove")[0]
        assert f"Warning: --force will remove the locked worktree for 'A' at {wt}" in preview
        listing = repo.git("worktree", "list", "--porcelain")
        assert "\nlocked" not in listing
        assert f"worktree {other}\n" in listing and "prunable" in listing
        assert (away / "dirty.txt").read_text() == "dirty"
        assert not (wt / "dirty.txt").exists()
        if command == "remove":
            assert not wt.exists() and str(wt) not in listing
            assert "A" not in discover().parent_of
        else:
            assert repo.git("branch", "--show-current", cwd=wt) == "A"
            assert discover().parent_of["A"] == "main"

    @pytest.mark.parametrize("flags", [[], ["--force"]])
    def test_refuses_nested_locked_worktree(self, repo, command, flags, capsys):
        repo.commit(".gitignore", "ignored/\n")
        repo.branch("A", parent="main")
        wt = repo.worktree("A")
        repo.branch("B")
        nested = repo.worktree("B", str(wt / "ignored" / "nested"))
        repo.git("worktree", "lock", str(nested))
        repo.dirty(cwd=nested)
        assert repo.git("status", "--porcelain", cwd=wt) == ""
        before = repo.git("worktree", "list", "--porcelain")

        with pytest.raises(SystemExit) as exc:
            main([command, "A", "-y", *flags])

        assert exc.value.code == 4
        assert str(nested) in capsys.readouterr().err
        assert repo.git("worktree", "list", "--porcelain") == before
        assert (nested / "dirty.txt").read_text() == "dirty"
        assert discover().parent_of["A"] == "main"

    @pytest.mark.parametrize("change", ["swap", "registration", "branch", "lock", "relock"])
    def test_refuses_changed_target_after_confirmation(self, repo, command, monkeypatch, change):
        repo.branch("A", parent="main")
        wt = repo.worktree("A")
        repo.branch("child", parent="A")
        child = repo.worktree("child")
        repo.branch("B")
        other = repo.worktree("B")
        repo.git("worktree", "lock", str(other))
        repo.dirty("notes", "keep", cwd=other)
        if change in ("swap", "relock"):
            repo.git("worktree", "lock", str(wt))
        before = ""

        def change_target(_):
            nonlocal before
            if change == "swap":
                repo.git("worktree", "move", "-ff", str(wt), str(wt.with_name("moved")))
                repo.git("worktree", "move", "-ff", str(other), str(wt))
            elif change == "registration":
                repo.git("worktree", "remove", str(wt))
                repo.worktree("A")
            elif change == "branch":
                repo.git("checkout", "-b", "replacement", cwd=wt)
            else:
                if change == "relock":
                    repo.git("worktree", "unlock", str(wt))
                repo.git("worktree", "lock", "--reason", "keep", str(wt))
            repo.dirty(cwd=wt)
            before = repo.git("worktree", "list", "--porcelain")
            return "y"

        monkeypatch.setattr("builtins.input", change_target)
        with pytest.raises(SystemExit) as exc:
            main([command, "A", "--force"])

        assert exc.value.code == 4
        assert repo.git("worktree", "list", "--porcelain") == before
        assert (wt / "dirty.txt").read_text() == "dirty"
        sibling = wt if change == "swap" else other
        assert (sibling / "notes").read_text() == "keep"
        assert (child / "init.txt").exists()
        assert discover().parent_of == {"A": "main", "child": "A"}

    def test_refuses_checkout_pointing_to_another_registration(self, repo, command):
        repo.branch("A", parent="main")
        wt = repo.worktree("A")
        repo.branch("B")
        sibling = repo.worktree("B")
        repo.git("worktree", "lock", str(sibling))
        repo.dirty(cwd=sibling)
        wt.rename(wt.with_name("moved"))
        sibling.rename(wt)
        before = repo.git("worktree", "list", "--porcelain")

        with pytest.raises(SystemExit) as exc:
            main([command, "A", "--force", "-y"])

        assert exc.value.code == 4
        assert repo.git("worktree", "list", "--porcelain") == before
        assert (wt / "dirty.txt").read_text() == "dirty"
        assert repo.git("branch", "--show-current", cwd=wt) == "B"

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
    @pytest.mark.parametrize("broken", [False, True])
    def test_failed_removal_preserves_lock(self, repo, command, broken, capsys):
        repo.branch("A", parent="main")
        wt = repo.worktree("A")
        repo.git("worktree", "lock", "--reason", "network share", str(wt))
        if broken:
            (wt / ".git").write_text("garbage\n")
        repo.dirty(cwd=wt)
        before = repo.git("worktree", "list", "--porcelain")
        wt.chmod(0o500)
        try:
            with pytest.raises(SystemExit) as exc:
                main([command, "A", "--force", "-y"])
        finally:
            wt.chmod(0o700)

        assert exc.value.code == 1
        assert "Permission denied" in capsys.readouterr().err
        assert repo.git("worktree", "list", "--porcelain") == before
        assert (wt / "dirty.txt").read_text() == "dirty"
        assert discover().parent_of["A"] == "main"


class TestRemoveUndeletableWorktree:
    def test_rmtree_failure_still_reports_an_envelope(
        self, repo: RepoHelper, tmp_path, capsys, monkeypatch
    ) -> None:
        """Every other failure in agent mode arrives as one JSON envelope on stdout.

        `_force_remove_worktree` is the most destructive path in the tool and the only one that
        can fail after it has already started deleting, so a bare traceback here leaves an agent
        with no machine-readable account of a half-removed tree.
        """
        if os.geteuid() == 0:
            pytest.skip("root ignores directory permissions")
        monkeypatch.setenv("LC_ALL", "C")
        repo.branch("A", parent="main")
        wt = repo.worktree("A", str(tmp_path / "wt-A"))
        sealed = wt / "sealed"
        sealed.mkdir()
        (sealed / "keep.txt").write_text("cannot be unlinked")
        sealed.chmod(0o500)  # readable and traversable, but its entries cannot be removed
        try:
            with pytest.raises(SystemExit) as exc:
                main(["remove", "A", "--json", "-y", "--force"])
            assert exc.value.code == 1
            envelope = json.loads(capsys.readouterr().out)
            assert envelope["ok"] is False
            assert envelope["error"]["code"] == 1
            assert str(wt) in envelope["error"]["message"]
            assert "Permission denied" in envelope["error"]["message"]
        finally:
            sealed.chmod(0o700)


class TestRemoveUntrackedConfig:
    def test_untracked_work_blocks_removal_despite_status_config(
        self, repo: RepoHelper, tmp_path
    ) -> None:
        """`status.showUntrackedFiles=no` must not disarm the gate.

        It is a common large-repo perf setting, often global. The dirt gate already overrides the
        parallel `submodule.<n>.ignore` axis with `--ignore-submodules=none`; untracked files are
        the same idea, and `remove` force-deletes the directory, so a hidden untracked file is
        unrecoverable.
        """
        repo.branch("A", parent="main")
        wt = repo.worktree("A", str(tmp_path / "wt-A"))
        repo.git("config", "status.showUntrackedFiles", "no")
        (wt / "notes.txt").write_text("UNTRACKED WORK")
        assert repo.git("status", "--porcelain", cwd=wt) == ""  # hidden from a bare status

        with pytest.raises(TreeError) as exc:
            cmd_remove(cli_args(branch="A", yes=True))
        assert exc.value.code == 4
        assert (wt / "notes.txt").read_text() == "UNTRACKED WORK"


@pytest.mark.parametrize("pointer", [b"garbage\n", b"gitdir: /bad-\xff\n"])
def test_broken_descendant_preview(repo, pointer):
    repo.branch("A", parent="main")
    repo.branch("B", parent="A")
    parent = repo.worktree("A")
    child = repo.worktree("B")
    (child / ".git").write_bytes(pointer)
    (child / "notes").write_text("unsaved")
    refs = repo.git("show-ref")

    cmd = [sys.executable, "-m", "git_tree", "remove", "A", "-y"]
    refusal = subprocess.run(cmd, capture_output=True)
    assert refusal.returncode == 4
    assert b"Cannot verify git status" in refusal.stderr
    assert os.fsencode(child) in refusal.stderr
    if b"\xff" in pointer:
        assert b"\\udcff" not in refusal.stderr
        assert b"\\xff" not in refusal.stderr
    assert (child / "notes").read_text() == "unsaved"
    assert parent.exists()
    assert discover().parent_of == {"A": "main", "B": "A"}

    forced = subprocess.run([*cmd, "--force"], capture_output=True, check=True)
    preview = forced.stderr.split(b"+ git worktree remove")[0]
    assert b"Warning: --force" in preview and os.fsencode(child) in preview
    assert b"Cannot verify git status" in preview
    assert not parent.exists() and not child.exists()
    assert not discover().parent_of
    assert repo.git("show-ref") == refs
