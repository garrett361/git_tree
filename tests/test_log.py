from __future__ import annotations

import argparse
import errno
import os
import subprocess as sp
import sys
from typing import TYPE_CHECKING

import pytest

from git_tree._cmd_log import cmd_log
from git_tree.cli import main

if TYPE_CHECKING:
    from pathlib import Path

from .conftest import RepoHelper


def _run_log_in_pty(cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
    master, slave = os.openpty()
    try:
        proc = sp.Popen(
            [sys.executable, "-m", "git_tree", "log"],
            cwd=cwd,
            env=env,
            stdin=sp.DEVNULL,
            stdout=slave,
            stderr=sp.PIPE,
        )
    except Exception:
        os.close(master)
        os.close(slave)
        raise
    os.close(slave)
    chunks: list[bytes] = []
    try:
        while True:
            try:
                data = os.read(master, 4096)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
            if not data:
                break
            chunks.append(data)
    finally:
        os.close(master)
    _, stderr = proc.communicate()
    return (
        proc.returncode,
        b"".join(chunks).decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


@pytest.fixture
def capture(monkeypatch):
    captured = {}
    orig_run = sp.run

    def capture_run(cmd, **kwargs):
        kwargs["capture_output"] = True
        kwargs["text"] = True
        result = orig_run(cmd, **kwargs)
        captured["stdout"] = result.stdout
        captured["returncode"] = result.returncode
        return result

    monkeypatch.setattr("subprocess.run", capture_run)
    return captured


class TestLog:
    def test_shows_all_tree_branches(self, repo: RepoHelper, capture) -> None:
        repo.commit("a1.txt", "a1", "first on main")
        repo.branch("b", parent="main")
        repo.checkout("b")
        repo.commit("b1.txt", "b1", "on b")
        repo.checkout("main")
        repo.commit("a2.txt", "a2", "second on main")
        repo.git("tag", "b", "HEAD^")
        repo.git("tag", "main", "HEAD^")

        with pytest.raises(SystemExit) as exc:
            cmd_log(argparse.Namespace(extra=["--no-color"]))
        assert exc.value.code == 0
        assert "on b" in capture["stdout"]
        assert "second on main" in capture["stdout"]

    def test_excludes_pre_fork_history(self, repo: RepoHelper, capture) -> None:
        repo.commit("old.txt", "old", "ancient history")
        repo.commit("a1.txt", "a1", "post-fork on main")
        repo.branch("b", parent="main")
        repo.checkout("b")
        repo.commit("b1.txt", "b1", "on b")
        repo.checkout("main")
        repo.commit("a2.txt", "a2", "new on main")

        with pytest.raises(SystemExit):
            cmd_log(argparse.Namespace(extra=["--no-color"]))
        assert "ancient history" not in capture["stdout"]
        assert "on b" in capture["stdout"]
        assert "post-fork on main" in capture["stdout"]

    def test_no_descendants_exits_5_on_stderr(self, repo: RepoHelper, capsys) -> None:
        repo.commit("a1.txt", "a1", "on main")
        with pytest.raises(SystemExit) as exc:
            main(["log"])
        assert exc.value.code == 5
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.strip() == "error: Not on a tree-branch."

        repo.git("checkout", "-b", "scratch")
        with pytest.raises(SystemExit) as exc:
            main(["log"])
        assert exc.value.code == 5
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.strip() == "error: Not on a tree-branch."

    def test_follows_current_branch_root(self, repo: RepoHelper, capture) -> None:
        # Two trees with non-overlapping messages. `release` forks before main's unique
        # commit and is its own root (it has a tree-child but no tree-parent). Standing in
        # the release tree must log the release subtree, not main's.
        repo.git("branch", "release")  # forks from main's initial commit
        repo.commit("m.txt", "m", "unique-main-commit")
        repo.checkout("release")
        repo.commit("r.txt", "r", "unique-release-commit")
        repo.branch("feat", parent="release")
        repo.checkout("feat")
        repo.commit("f.txt", "f", "unique-feat-commit")

        with pytest.raises(SystemExit) as exc:
            cmd_log(argparse.Namespace(extra=["--no-color"]))
        assert exc.value.code == 0
        out = capture["stdout"]
        assert "unique-release-commit" in out
        assert "unique-feat-commit" in out
        assert "unique-main-commit" not in out

    def test_detached_head_is_not_a_tree_branch(self, repo: RepoHelper, capsys) -> None:
        repo.git("checkout", "--detach")
        with pytest.raises(SystemExit) as exc:
            main(["log"])
        assert exc.value.code == 5
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.strip() == "error: Not on a tree-branch."

    def test_flags_without_separator(self, repo: RepoHelper, capture) -> None:
        """git tree log --graph should work without requiring '--'."""
        repo.commit("a1.txt", "a1", "on main")
        repo.branch("b", parent="main")
        repo.checkout("b")
        repo.commit("b1.txt", "b1", "on b")
        repo.checkout("main")

        with pytest.raises(SystemExit) as exc:
            main(["log", "--no-color"])
        assert exc.value.code == 0

    def test_forwards_yes_like_option_values_to_git(self, repo: RepoHelper, capture) -> None:
        """git tree log must not consume -y/--yes when they are values for git log flags."""
        repo.branch("b", parent="main")
        repo.checkout("b")
        repo.commit("pickaxe.txt", "contains -y token\n", "commit with -y in content")
        repo.commit("msg.txt", "plain\n", "commit with --yes in subject")
        repo.checkout("main")
        repo.commit("other.txt", "other\n", "unrelated commit on main")

        with pytest.raises(SystemExit) as exc:
            main(["log", "--no-color", "-S", "-y"])
        assert exc.value.code == 0
        assert "commit with -y in content" in capture["stdout"]
        assert "commit with --yes in subject" not in capture["stdout"]

        with pytest.raises(SystemExit) as exc:
            main(["log", "--no-color", "--grep", "--yes"])
        assert exc.value.code == 0
        assert "commit with --yes in subject" in capture["stdout"]
        assert "commit with -y in content" not in capture["stdout"]

        with pytest.raises(SystemExit) as exc:
            main(["log", "--no-color", "--grep", "--yes", "-1"])
        assert exc.value.code == 0
        assert "commit with --yes in subject" in capture["stdout"]

    def test_root_commit_boundary(self, repo: RepoHelper, capture) -> None:
        repo.branch("b", parent="main")
        repo.checkout("b")
        repo.commit("b1.txt", "b1", "on b")
        repo.checkout("main")

        with pytest.raises(SystemExit) as exc:
            cmd_log(argparse.Namespace(extra=["--no-color"]))
        assert exc.value.code == 0
        assert "on b" in capture["stdout"]

    def test_pty_color_honors_no_color(self, repo: RepoHelper) -> None:
        repo.branch("b", parent="main")
        repo.checkout("b")
        repo.commit("b1.txt", "b1", "on b")
        repo.checkout("main")

        base_env = {**os.environ, "GIT_PAGER": "cat", "TERM": "xterm-256color"}
        base_env.pop("NO_COLOR", None)

        code, out, err = _run_log_in_pty(repo.work, base_env)
        assert code == 0
        assert err == ""
        assert "on b" in out
        assert "\x1b[" in out

        no_color_env = {**base_env, "NO_COLOR": "1"}
        code, out, err = _run_log_in_pty(repo.work, no_color_env)
        assert code == 0
        assert err == ""
        assert "on b" in out
        assert "\x1b[" not in out

    def test_non_tty_stdout_suppresses_color(self, repo: RepoHelper) -> None:
        repo.branch("b", parent="main")
        repo.checkout("b")
        repo.commit("b1.txt", "b1", "on b")
        repo.checkout("main")
        repo.git("config", "color.ui", "always")

        env = {**os.environ, "GIT_PAGER": "cat", "TERM": "xterm-256color"}
        env.pop("NO_COLOR", None)
        proc = sp.run(
            [sys.executable, "-m", "git_tree", "log"],
            cwd=repo.work,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0
        assert proc.stderr == ""
        assert "on b" in proc.stdout
        assert "\x1b[" not in proc.stdout
