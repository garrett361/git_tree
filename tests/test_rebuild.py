from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from git_tree._cmd_rebuild import cmd_rebuild
from git_tree._errors import TreeError
from git_tree._graph import discover
from git_tree._worktree import _has_active_rebase
from git_tree.cli import main

from .conftest import RepoHelper, add_submodule, allow_file_protocol, cli_args, stopped_rebase


def _ns(branch: str, force: bool = False) -> object:
    return cli_args(branch=branch, yes=True, force=force)


@pytest.mark.parametrize("separator", ["\u2028", "\r"])
def test_rebuild_and_remove_preserve_worktree_path(
    repo: RepoHelper, tmp_path, separator: str
) -> None:
    sibling = tmp_path / "twin"
    sibling.mkdir()
    sentinel = sibling / "keep.txt"
    sentinel.write_text("unrelated")
    repo.branch("feat", parent="main")
    wt = repo.worktree("feat", f"twin{separator}tail")
    assert discover().worktree_of["feat"] == wt

    cmd_rebuild(_ns("feat"))
    assert (wt / "init.txt").read_text() == "init"
    assert sentinel.read_text() == "unrelated"

    shutil.rmtree(wt)
    with pytest.raises(TreeError) as exc:
        cmd_rebuild(_ns("feat"))
    add = exc.value.message.split("\n")[-1]
    assert shlex.split(add) == ["git", "worktree", "add", str(wt), "feat"]

    repo.git("worktree", "prune")
    repo.worktree("feat", str(wt))
    main(["remove", "feat", "-y"])
    assert not wt.exists()
    assert sentinel.read_text() == "unrelated"


class TestRebuildMidRebase:
    """Rebuild deletes and recreates the worktree, which discards an in-progress rebase.

    The branch ref does not move until a rebase finishes, so every conflict already resolved in
    it lives only on this worktree's detached HEAD and in its own HEAD reflog. Both go with the
    directory, and no reflog path leads back.
    """

    def test_refuses_and_leaves_the_rebase_intact(self, repo: RepoHelper, tmp_path) -> None:
        wt = stopped_rebase(repo, tmp_path)
        with pytest.raises(TreeError) as exc:
            cmd_rebuild(_ns("A"))

        assert exc.value.code == 4
        # Pin the gate that fired: cmd_rebuild has eight code-4 raises, so the code alone would
        # also be satisfied by the dirt gate or the unreadable-status gate refusing instead.
        assert "Rebuilding discards it" in exc.value.message
        assert _has_active_rebase(wt)
        assert "A" in discover().parent_of

    def test_refuses_rebase_started_during_confirmation(self, repo, monkeypatch, capsys):
        repo.branch("A", parent="main")
        wt = repo.worktree("A")
        (wt / "init.txt").write_text("work on A")
        repo.git("commit", "-am", "edit on A", cwd=wt)

        def start_rebase(_):
            repo.rebase_interactive(wt, "main", "edit")
            assert repo.git("status", "--porcelain", cwd=wt) == ""
            return "y"

        monkeypatch.setattr("builtins.input", start_rebase)
        with pytest.raises(SystemExit) as exc:
            main(["rebuild", "A"])

        assert exc.value.code == 4
        assert "rebase in progress" in capsys.readouterr().err
        assert _has_active_rebase(wt)
        assert (wt / "init.txt").read_text() == "work on A"

    def test_force_discards_it(self, repo: RepoHelper, tmp_path) -> None:
        wt = stopped_rebase(repo, tmp_path)
        cmd_rebuild(_ns("A", force=True))

        assert not _has_active_rebase(wt)
        # A rebuild that deleted the directory and never repopulated it would also satisfy the
        # assertion above, so check the worktree came back with the branch checked out.
        assert wt.exists()
        assert (wt / "shared.txt").exists()
        assert repo.git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt) == "A"

    def test_force_warns_before_discarding_the_rebase(
        self, repo: RepoHelper, tmp_path, monkeypatch, capsys
    ) -> None:
        """`--force` warns about a paused rebase before the confirmation prompt."""
        wt = stopped_rebase(repo, tmp_path)
        monkeypatch.setattr("builtins.input", lambda _: "y")

        main(["rebuild", "A", "--force"])

        captured = capsys.readouterr()
        assert captured.out == ""
        preview, _ = captured.err.split("[y/N]", 1)
        assert "will discard the rebase in progress" in preview
        assert "'A'" in preview and str(wt) in preview
        assert "git-ignored files included" in preview


class TestRebuildDirtGate:
    """Rebuild uses the same gate as remove. A bare `git status` is not enough: it honours
    `.gitmodules` `ignore` settings and never reports a populated-but-uninitialized submodule."""

    def _child_with_submodule(self, repo: RepoHelper, tmp_path: Path) -> Path:
        add_submodule(repo, "sub", tmp_path)
        repo.branch("child", parent="main")
        return repo.worktree("child", str(tmp_path / "wt-child"))

    def test_refuses_submodule_dirt_hidden_by_ignore_all(
        self, repo: RepoHelper, tmp_path, monkeypatch
    ) -> None:
        allow_file_protocol(monkeypatch)
        wt = self._child_with_submodule(repo, tmp_path)
        repo.git("-c", "protocol.file.allow=always", "submodule", "update", "--init", cwd=wt)
        # Commit `ignore = all` on the child itself, the way an upstream .gitmodules would carry it.
        repo.git("config", "-f", str(wt / ".gitmodules"), "submodule.sub.ignore", "all")
        repo.git("commit", "-am", "ignore submodule changes", cwd=wt)

        (wt / "sub" / "readme.txt").write_text("PRECIOUS UNCOMMITTED WORK")
        assert repo.git("status", "--porcelain", cwd=wt) == ""  # invisible to a bare status

        with pytest.raises(TreeError) as exc:
            cmd_rebuild(_ns("child"))
        assert exc.value.code == 4
        assert "Pass --force to rebuild anyway" in exc.value.message  # the dirt gate, not another
        assert (wt / "sub" / "readme.txt").read_text() == "PRECIOUS UNCOMMITTED WORK"

    def test_refuses_populated_uninitialized_submodule(
        self, repo: RepoHelper, tmp_path, monkeypatch
    ) -> None:
        allow_file_protocol(monkeypatch)
        wt = self._child_with_submodule(repo, tmp_path)
        (wt / "sub").mkdir(exist_ok=True)
        (wt / "sub" / "notes.txt").write_text("NOTES")
        assert repo.git("status", "--porcelain", cwd=wt) == ""

        with pytest.raises(TreeError) as exc:
            cmd_rebuild(_ns("child"))
        assert exc.value.code == 4
        assert "Pass --force to rebuild anyway" in exc.value.message  # the dirt gate, not another
        assert (wt / "sub" / "notes.txt").read_text() == "NOTES"


class TestRebuildIgnoredFiles:
    def test_plan_discloses_that_ignored_files_are_deleted(
        self, repo: RepoHelper, tmp_path, monkeypatch, capsys
    ) -> None:
        """`rebuild` discloses that git-ignored files go with the worktree before confirming."""
        repo.commit(".gitignore", ".env\n", "ignore .env")
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        (wt / ".env").write_text("SECRET=hunter2")
        assert repo.git("status", "--porcelain", cwd=wt) == ""
        monkeypatch.setattr("builtins.input", lambda _: "y")

        main(["rebuild", "child"])

        captured = capsys.readouterr()
        assert captured.out == ""
        preview, _ = captured.err.split("[y/N]", 1)
        assert not (wt / ".env").exists()
        assert "git-ignored files included" in preview


class TestRebuildDryRun:
    def _snapshot(self, repo: RepoHelper, index_dirs: list[Path]) -> dict[str, object]:
        indexes = {}
        for directory in index_dirs:
            idx = directory / repo.git("rev-parse", "--git-path", "index", cwd=directory)
            indexes[str(directory)] = idx.read_bytes()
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
        repo.commit(".gitignore", ".env\n", "ignore .env")
        repo.branch("feat", parent="main")
        wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
        (wt / ".env").write_text("SECRET=keep")
        self._bump_mtime(repo.work / "init.txt")
        self._bump_mtime(wt / "init.txt")

        before = self._snapshot(repo, [repo.work, wt])
        ino_before = wt.stat().st_ino
        monkeypatch.setattr("builtins.input", lambda _: pytest.fail("prompted"))

        extra = ["--json"] if json_mode else []
        main(["rebuild", "feat", "--dry-run", *extra])
        dry = capsys.readouterr()

        assert self._snapshot(repo, [repo.work, wt]) == before
        assert wt.stat().st_ino == ino_before
        assert (wt / ".env").read_text() == "SECRET=keep"
        assert f"Rebuilding 'feat' at {wt}:" in dry.err
        assert "1. Remove corrupted worktree" in dry.err
        assert "2. Recreate worktree" in dry.err
        assert "Initialize submodules" not in dry.err
        assert "git-ignored files included" in dry.err
        if json_mode:
            assert json.loads(dry.out) == {"command": "rebuild", "ok": True}
        else:
            assert dry.out == ""

        main(["rebuild", "feat", "-y", *extra])
        real = capsys.readouterr()

        assert real.out == dry.out
        assert real.err.startswith(dry.err)
        assert wt.exists()
        assert not (wt / ".env").exists()
        assert repo.git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt) == "feat"

    def test_dry_run_preserves_submodule_index_and_previews_init_step(
        self, repo: RepoHelper, tmp_path, monkeypatch, capsys
    ) -> None:
        allow_file_protocol(monkeypatch)
        add_submodule(repo, "sub", tmp_path)
        repo.branch("child", parent="main")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        repo.git("submodule", "update", "--init", "--recursive", cwd=wt)
        self._bump_mtime(wt / "init.txt")
        self._bump_mtime(wt / "sub" / "readme.txt")

        before = self._snapshot(repo, [repo.work, wt, wt / "sub"])
        monkeypatch.setattr("builtins.input", lambda _: pytest.fail("prompted"))

        main(["rebuild", "child", "--dry-run", "-y"])
        dry = capsys.readouterr()

        assert dry.out == ""
        assert "3. Initialize submodules" in dry.err
        assert self._snapshot(repo, [repo.work, wt, wt / "sub"]) == before

        main(["rebuild", "child", "-y"])
        real = capsys.readouterr()
        assert real.err.startswith(dry.err)
        assert (wt / "sub" / ".git").exists()

    def test_force_dry_run_warns_without_deleting_locked_dirty_worktree(
        self, repo: RepoHelper, tmp_path, monkeypatch, capsys
    ) -> None:
        repo.branch("feat", parent="main")
        wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
        repo.git("worktree", "lock", str(wt))
        (wt / "init.txt").write_text("unsaved work")
        self._bump_mtime(wt / "init.txt")

        before = self._snapshot(repo, [repo.work, wt])
        monkeypatch.setattr("builtins.input", lambda _: pytest.fail("prompted"))

        main(["rebuild", "feat", "--force", "--dry-run"])
        dry = capsys.readouterr()

        assert dry.out == ""
        assert "locked worktree" in dry.err
        assert "git-ignored files included" in dry.err
        assert "will destroy uncommitted changes" in dry.err
        assert f"Uncommitted changes: {wt}" in dry.err
        assert f"Rebuilding 'feat' at {wt}:" in dry.err
        assert self._snapshot(repo, [repo.work, wt]) == before
        assert (wt / "init.txt").read_text() == "unsaved work"

        main(["rebuild", "feat", "--force", "-y"])
        real = capsys.readouterr()
        assert real.err.startswith(dry.err)
        assert (wt / "init.txt").read_text() == "init"

    def test_force_dry_run_warns_for_mid_rebase_and_typed_hazards(
        self, repo: RepoHelper, tmp_path, monkeypatch, capsys
    ) -> None:
        wt = stopped_rebase(repo, tmp_path)
        (wt / "scratch.txt").write_text("unsaved")
        (wt / ".gitmodules").write_text('[submodule "x"]\npath = a\n[submodule "x"]\npath = b\n')

        before = self._snapshot(repo, [repo.work, wt])
        monkeypatch.setattr("builtins.input", lambda _: pytest.fail("prompted"))

        main(["rebuild", "A", "--force", "--dry-run"])
        dry = capsys.readouterr()

        assert dry.out == ""
        assert "git-ignored files included" in dry.err
        assert "will destroy uncommitted changes" in dry.err
        assert f"Unreadable .gitmodules: Could not parse {wt / '.gitmodules'}" in dry.err
        assert f"Uncommitted changes: {wt}" in dry.err
        assert "will discard the rebase in progress" in dry.err
        assert f"'A'  ({wt})" in dry.err
        assert _has_active_rebase(wt)
        assert self._snapshot(repo, [repo.work, wt]) == before

        main(["rebuild", "A", "--force", "-y"])
        real = capsys.readouterr()
        assert real.out == ""
        assert real.err.startswith(dry.err)
        assert not _has_active_rebase(wt)
        assert not (wt / "scratch.txt").exists()

    @pytest.mark.parametrize(
        ("case", "expected_code", "expected_kind"),
        [
            ("input_required", 4, "input_required"),
            ("tree_root", 5, "not_a_tree_branch"),
            ("untracked", 5, "not_a_tree_branch"),
            ("main_worktree", 4, "precondition"),
            ("no_worktree", 4, "precondition"),
            ("prunable_worktree", 4, "precondition"),
            ("cwd_inside", 4, "precondition"),
            ("nested_worktree_force", 4, "precondition"),
            ("corrupt_identity_force", 4, "precondition"),
            ("locked", 4, "precondition"),
            ("mid_rebase", 4, "precondition"),
            ("dirty", 4, "precondition"),
            ("bad_gitmodules", 4, "precondition"),
            ("broken_submodule", 4, "precondition"),
            ("assume_unchanged", 4, "precondition"),
            ("broken_dot_git", 4, "precondition"),
        ],
    )
    def test_refusal_classes_match_real_run(
        self,
        repo: RepoHelper,
        tmp_path,
        monkeypatch,
        capsys,
        case: str,
        expected_code: int,
        expected_kind: str,
    ) -> None:
        index_dirs: list[Path] = [repo.work]
        argv = ["rebuild", "feat"]

        if case == "input_required":
            argv = ["rebuild"]
        elif case == "tree_root":
            argv = ["rebuild", "main"]
        elif case == "untracked":
            repo.git("branch", "plain")
            argv = ["rebuild", "plain"]
        elif case == "main_worktree":
            repo.branch("feat", parent="main")
            repo.checkout("feat")
        elif case == "no_worktree":
            repo.branch("feat", parent="main")
        elif case == "prunable_worktree":
            repo.branch("feat", parent="main")
            wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
            shutil.rmtree(wt)
        elif case == "cwd_inside":
            repo.branch("feat", parent="main")
            wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
            index_dirs.append(wt)
            monkeypatch.chdir(wt)
        elif case == "nested_worktree_force":
            repo.branch("feat", parent="main")
            wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
            repo.branch("nested", parent="feat")
            nested_wt = repo.worktree("nested", str(wt / "inner"))
            index_dirs.extend([wt, nested_wt])
            argv = ["rebuild", "feat", "--force"]
        elif case == "corrupt_identity_force":
            repo.branch("feat", parent="main")
            wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
            repo.branch("other", parent="main")
            other_wt = repo.worktree("other", str(tmp_path / "wt-other"))
            other_gitdir = Path(repo.git("rev-parse", "--git-dir", cwd=other_wt))
            (wt / ".git").write_text(f"gitdir: {other_gitdir}\n")
            argv = ["rebuild", "feat", "--force"]
        elif case == "locked":
            repo.branch("feat", parent="main")
            wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
            repo.git("worktree", "lock", str(wt))
            index_dirs.append(wt)
        elif case == "mid_rebase":
            wt = stopped_rebase(repo, tmp_path)
            index_dirs.append(wt)
            argv = ["rebuild", "A"]
        elif case == "dirty":
            repo.branch("feat", parent="main")
            wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
            (wt / "init.txt").write_text("dirty")
            index_dirs.append(wt)
        elif case == "bad_gitmodules":
            repo.branch("feat", parent="main")
            wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
            (wt / ".gitmodules").write_text(
                '[submodule "x"]\npath = a\n[submodule "x"]\npath = b\n'
            )
            index_dirs.append(wt)
        elif case == "broken_submodule":
            allow_file_protocol(monkeypatch)
            add_submodule(repo, "sub", tmp_path)
            repo.branch("feat", parent="main")
            wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
            repo.git("submodule", "update", "--init", "--recursive", cwd=wt)
            (wt / "sub" / ".git").write_text("gitdir: /nonexistent/sub\n")
            index_dirs.append(wt)
        elif case == "assume_unchanged":
            repo.branch("feat", parent="main")
            wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
            repo.git("update-index", "--assume-unchanged", "init.txt", cwd=wt)
            index_dirs.append(wt)
        elif case == "broken_dot_git":
            repo.branch("feat", parent="main")
            wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
            (wt / ".git").write_text("gitdir: /nonexistent/wt\n")

        before = self._snapshot(repo, index_dirs)

        with pytest.raises(SystemExit) as dry_exc:
            main([*argv, "--dry-run", "--json"])
        dry_cap = capsys.readouterr()
        assert self._snapshot(repo, index_dirs) == before

        with pytest.raises(SystemExit) as real_exc:
            main([*argv, "-y", "--json"])
        real_cap = capsys.readouterr()

        assert dry_exc.value.code == real_exc.value.code == expected_code
        dry_env = json.loads(dry_cap.out)
        real_env = json.loads(real_cap.out)
        assert dry_env == real_env
        assert dry_env["error"]["kind"] == expected_kind
        assert dry_cap.err == real_cap.err
