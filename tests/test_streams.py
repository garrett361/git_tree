from __future__ import annotations

import json
import locale
import os
import shlex
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from git_tree._git import git_echo
from git_tree._prompt import _fallback_select, confirm, fzf_select
from git_tree.cli import main

if TYPE_CHECKING:
    from pathlib import Path

    from .conftest import RepoHelper


def _make_stack(repo: RepoHelper, tmp_path: Path) -> tuple[Path, Path]:
    repo.commit("base.txt", "base", "base commit")
    repo.branch("feat", parent="main")
    wt_feat = repo.worktree("feat", str(tmp_path / "wt-feat"))
    (wt_feat / "f1.txt").write_text("f1")
    repo.git("add", "f1.txt", cwd=wt_feat)
    repo.git("commit", "-m", "feat 1", cwd=wt_feat)
    (wt_feat / "f2.txt").write_text("f2")
    repo.git("add", "f2.txt", cwd=wt_feat)
    repo.git("commit", "-m", "feat 2", cwd=wt_feat)

    repo.git("branch", "leaf", "feat")
    repo.set_parent("leaf", "feat")
    wt_leaf = repo.worktree("leaf", str(tmp_path / "wt-leaf"))
    (wt_leaf / "l1.txt").write_text("l1")
    repo.git("add", "l1.txt", cwd=wt_leaf)
    repo.git("commit", "-m", "leaf 1", cwd=wt_leaf)
    return wt_feat, wt_leaf


class TestMutationStreamSeparation:
    @pytest.mark.parametrize("json_mode", [False, True])
    def test_branch_attach_detach_streams(
        self, repo: RepoHelper, tmp_path: Path, monkeypatch, capsys, json_mode: bool
    ) -> None:
        extra = ["--json"] if json_mode else []
        wt_new = tmp_path / "wt new"

        main(["branch", str(wt_new), "child", *extra])
        captured = capsys.readouterr()
        if json_mode:
            assert json.loads(captured.out)["ok"] is True
        else:
            assert captured.out == ""
        assert "+ git worktree add" in captured.err

        monkeypatch.chdir(wt_new)
        main(["detach", "-y", *extra])
        captured = capsys.readouterr()
        if json_mode:
            assert json.loads(captured.out)["ok"] is True
        else:
            assert captured.out == ""
        assert "Detached 'child'" in captured.err

        main(["attach", "main", *extra])
        captured = capsys.readouterr()
        if json_mode:
            assert json.loads(captured.out)["ok"] is True
        else:
            assert captured.out == ""
        assert "Attached 'child' to 'main'" in captured.err

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_propagate_rebase_push_remove_split_rebuild_streams(
        self, repo: RepoHelper, tmp_path: Path, monkeypatch, capsys, json_mode: bool
    ) -> None:
        extra = ["--json"] if json_mode else []
        wt_feat, wt_leaf = _make_stack(repo, tmp_path)

        repo.checkout("main")
        repo.commit("m2.txt", "m2", "advance main")

        main(["propagate", "main", "-y", *extra])
        captured = capsys.readouterr()
        if json_mode:
            assert json.loads(captured.out)["ok"] is True
        else:
            assert captured.out == ""
        assert f"+ git -C {shlex.quote(str(wt_feat))} " in captured.err
        assert f"+ git -C {shlex.quote(str(wt_leaf))} " in captured.err

        repo.git("branch", "other")
        main(["rebase", "other", "feat", "-y", *extra])
        captured = capsys.readouterr()
        if json_mode:
            assert json.loads(captured.out)["ok"] is True
        else:
            assert captured.out == ""
        assert f"+ git -C {shlex.quote(str(wt_feat))} " in captured.err

        main(["push", "feat", "--dry-run", *extra])
        captured = capsys.readouterr()
        if json_mode:
            assert json.loads(captured.out)["ok"] is True
        else:
            assert captured.out == ""
        assert "Pushing to" in captured.err

        main(["remove", "feat", "--dry-run", *extra])
        captured = capsys.readouterr()
        if json_mode:
            assert json.loads(captured.out)["ok"] is True
        else:
            assert captured.out == ""
        assert "Removing worktrees" in captured.err

        main(["rebuild", "leaf", "-y", *extra])
        captured = capsys.readouterr()
        if json_mode:
            assert json.loads(captured.out)["ok"] is True
        else:
            assert captured.out == ""
        assert "Rebuilt 'leaf'" in captured.err

        monkeypatch.chdir(wt_feat)
        first_feat = repo.git("rev-parse", "feat~1")
        main(
            ["split-parent", "--after", first_feat, "--name", "feat-base", "--no-worktree", *extra]
        )
        captured = capsys.readouterr()
        if json_mode:
            assert json.loads(captured.out)["ok"] is True
        else:
            assert captured.out == ""
        assert "'feat-base' (1 commits) → new parent branch" in captured.err
        assert "'feat' (1 commits) → child of 'feat-base'" in captured.err

    def test_skills_listing_human_on_stdout_and_json_clean(self, tmp_path: Path, capsys) -> None:
        main(["skills", "--dir", str(tmp_path)])
        human = capsys.readouterr()
        assert "Bundled skills:" in human.out
        assert human.err == ""

        main(["skills", "--dir", str(tmp_path), "--json"])
        agent = capsys.readouterr()
        payload = json.loads(agent.out)
        assert payload["ok"] is True
        assert payload["skills"]
        assert agent.err == ""


class TestGitEchoAndColor:
    def test_git_echo_uses_shlex_join_with_dash_c_on_stderr(
        self, repo: RepoHelper, tmp_path: Path, capsys
    ) -> None:
        repo.branch("spaced", parent="main")
        wt = repo.worktree("spaced", str(tmp_path / "wt with space"))

        git_echo("status", "--short", "--branch", cwd=wt)

        captured = capsys.readouterr()
        assert captured.out == ""
        expected = f"+ {shlex.join(['git', '-C', str(wt), 'status', '--short', '--branch'])}"
        assert expected in captured.err
        assert "## spaced" in captured.err

    def test_color_follows_stderr_tty_no_color_and_json_mode(
        self, repo: RepoHelper, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        monkeypatch.setenv("TERM", "xterm-256color")
        repo.branch("feat", parent="main")
        wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
        monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

        git_echo("status", "--short", cwd=wt)
        assert "\033[2m+ git -C" in capsys.readouterr().err

        monkeypatch.setenv("NO_COLOR", "1")
        git_echo("status", "--short", cwd=wt)
        assert "\033[" not in capsys.readouterr().err

        monkeypatch.delenv("NO_COLOR", raising=False)
        repo.commit("m2.txt", "m2", "advance main")
        main(["propagate", "main", "-y", "--json"])
        captured = capsys.readouterr()
        assert json.loads(captured.out)["ok"] is True
        assert "\033" not in captured.err


@pytest.mark.parametrize("extra", [[], ["--all"]])
def test_tree_preserves_stdout_bytes_in_utf8_locale(
    repo: RepoHelper, tmp_path: Path, monkeypatch, extra: list[str]
) -> None:
    previous = locale.setlocale(locale.LC_CTYPE)
    try:
        locale.setlocale(locale.LC_CTYPE, "en_US.UTF-8")
    except locale.Error:
        pytest.skip("en_US.UTF-8 locale is not installed")
    finally:
        locale.setlocale(locale.LC_CTYPE, previous)

    branch = os.fsdecode(b"topic\xff")
    wt = tmp_path / os.fsdecode(b"worktree\xff")
    repo.branch(branch, parent="main")
    repo.git("worktree", "add", "-q", str(wt), branch)
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.setenv("PYTHONUTF8", "0")
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)

    proc = subprocess.run(["git", "tree", *extra], capture_output=True)

    assert proc.returncode == 0, proc.stderr
    assert b"topic\xff" in proc.stdout
    assert b"worktree\xff" in proc.stdout


def test_deleted_worktree_recovery_preserves_stderr_bytes(repo: RepoHelper, tmp_path: Path) -> None:
    repo.branch("feat", parent="main")
    wt = tmp_path / os.fsdecode(b"deleted\xff")
    repo.git("worktree", "add", "-q", str(wt), "feat")
    shutil.rmtree(wt)

    proc = subprocess.run(
        [sys.executable, "-m", "git_tree", "rebuild", "feat", "--json"], capture_output=True
    )

    assert proc.returncode == 4
    command = shlex.join(["git", "worktree", "add", str(wt), "feat"])
    assert os.fsencode(command) in proc.stderr
    assert command in json.loads(proc.stdout)["error"]["message"]


class TestPromptsOnStderr:
    def test_picker_preserves_undecodable_branch(self, monkeypatch) -> None:
        branch = os.fsdecode(b"topic\xff")
        monkeypatch.setenv("FZF_DEFAULT_OPTS", "--filter=topic")
        monkeypatch.setattr("builtins.input", lambda _: "1")

        assert fzf_select([branch]) == [branch]

    def test_confirm_and_fallback_select_write_prompts_to_stderr(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr("builtins.input", lambda prompt: "y" if prompt == "" else "bad")
        assert confirm("Proceed?") is True
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == "Proceed? [y/N] "

        monkeypatch.setattr("builtins.input", lambda prompt: "2" if prompt == "" else "bad")
        assert _fallback_select(["alpha", "beta"]) == ["beta"]
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Select:" in captured.err
        assert "  2. beta" in captured.err
        assert captured.err.endswith("> ")


class TestGraphWarningsOncePerInvocation:
    def test_detach_with_children_warns_about_orphan_once(
        self, repo: RepoHelper, tmp_path: Path, capsys
    ) -> None:
        _make_stack(repo, tmp_path)
        repo.git("branch", "orphan")
        repo.git("config", "branch.orphan.tree-parent-branch", "deleted-parent")

        main(["detach", "feat", "-y"])

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.count("Warning: these branches have a deleted parent") == 1

    def test_propagate_resume_warns_about_orphan_once(
        self, repo: RepoHelper, tmp_path: Path, capsys
    ) -> None:
        repo.commit("shared.txt", "base", "base")
        repo.branch("feat", parent="main")
        wt_feat = repo.worktree("feat", str(tmp_path / "wt-feat"))
        (wt_feat / "shared.txt").write_text("from feat")
        repo.git("add", "shared.txt", cwd=wt_feat)
        repo.git("commit", "-m", "feat change", cwd=wt_feat)
        repo.git("branch", "leaf", "feat")
        repo.set_parent("leaf", "feat")
        repo.worktree("leaf", str(tmp_path / "wt-leaf"))
        repo.checkout("main")
        repo.commit("shared.txt", "from main", "main conflict")

        with pytest.raises(SystemExit) as exc:
            main(["rebase", "main", "feat", "-y"])
        assert exc.value.code == 3
        capsys.readouterr()

        repo.git("branch", "orphan")
        repo.git("config", "branch.orphan.tree-parent-branch", "deleted-parent")
        (wt_feat / "shared.txt").write_text("resolved")
        repo.git("add", "shared.txt", cwd=wt_feat)

        main(["propagate", "feat"])

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.count("Warning: these branches have a deleted parent") == 1
