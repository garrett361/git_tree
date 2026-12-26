from __future__ import annotations

import json
import shlex
import subprocess

import pytest

from git_tree._worktree import _has_active_rebase
from git_tree.cli import main

from .conftest import RepoHelper, stopped_rebase


def _run_json_error(argv: list[str], capsys, expected_code: int = 4) -> dict:
    with pytest.raises(SystemExit) as exc:
        main([*argv, "--json"])
    assert exc.value.code == expected_code
    return json.loads(capsys.readouterr().out)["error"]


def _run_remedy(remedy: list[str], *, answer: str | None = None) -> None:
    subprocess.run(remedy, input=answer, check=True, capture_output=True, text=True)


def _retry(argv: list[str], capsys) -> None:
    main([*argv, "--json"])
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_rebase_resume_preserves_fork_and_scope(repo: RepoHelper, capsys) -> None:
    path = " résumé partagé.txt"
    repo.commit(path, "base")
    repo.branch("série", parent="main")
    repo.checkout("série")
    repo.commit("excluded", "skip", "excluded")
    fork = repo.head
    repo.commit(path, "child", "edit")
    repo.commit("tail", "keep", "tail")
    repo.branch("tip", parent="série")
    before = repo.head
    repo.checkout("main")
    wt = repo.worktree("série", "série with spaces")
    repo.worktree("tip")
    repo.commit(path, "main")

    flags = ["--no-descendants", "--no-auto-rerere"]
    cmd = ["rebase", "main", "série", "--fork", fork, "--allow-stale-fork", *flags, "-y"]
    err = _run_json_error(cmd, capsys, 3)
    assert err["remedy"] == ["git", "tree", "continue", "série", *flags]
    blocked = _run_json_error(["rebase", "main", "série", *flags], capsys)
    assert shlex.split(blocked["message"].split("then run: ")[1]) == err["remedy"]
    (wt / path).write_text("resolved")
    repo.git("add", path, cwd=wt)
    _run_remedy(err["remedy"])

    assert not _has_active_rebase(wt)
    assert repo.git("log", "--format=%s", "main..série").splitlines() == ["tail", "edit"]
    assert repo.git("show", f"série:{path}") == "resolved"
    assert repo.git("config", "branch.série.tree-fork-commit") == repo.head
    assert repo.git("rev-parse", "tip") == before
    assert not (repo.work / ".git" / "rr-cache").exists()


def test_propagate_resume_then_retry_blocked_rebase(repo: RepoHelper, capsys) -> None:
    repo.commit("shared", "base")
    repo.branch("target")
    repo.branch("b", parent="main")
    repo.branch("c", parent="b")
    repo.checkout("c")
    repo.commit("shared", "c", "child edit")
    repo.checkout("b")
    repo.commit("shared", "b", "exclude this commit")
    fork = repo.head
    repo.checkout("main")
    repo.worktree("b")
    wt = repo.worktree("c")

    cmd = ["propagate", "b", "--no-auto-rerere", "-y"]
    conflict = _run_json_error(cmd, capsys, 3)
    assert conflict["remedy"] == ["git", "tree", "continue", "b", "--no-auto-rerere"]
    refused = _run_json_error(cmd, capsys)
    assert refused["remedy"] == conflict["remedy"]
    assert refused["kind"] == "unresolved_conflicts"
    assert "remedy" not in _run_json_error([*cmd, "--dry-run"], capsys)
    blocked = [
        "rebase",
        "target",
        "b",
        "--no-descendants",
        "--fork",
        fork,
        "--allow-stale-fork",
        "-y",
    ]
    err = _run_json_error(blocked, capsys)
    assert "remedy" not in err
    retry = shlex.split(err["message"].split("Then re-run: ")[1])
    assert retry == ["git", "tree", *blocked]

    (wt / "shared").write_text("resolved")
    repo.git("add", "shared", cwd=wt)
    _run_remedy(refused["remedy"])
    assert not _has_active_rebase(wt)
    assert repo.git("log", "--format=%s", "b..c") == "child edit"
    assert repo.git("show", "c:shared") == "resolved"
    _retry(cmd, capsys)
    _run_remedy(retry)
    assert repo.git("rev-parse", "b") == repo.git("rev-parse", "target")
    assert repo.git("config", "branch.b.tree-parent-branch") == "target"


def test_rebase_resume_after_descendant_conflict(repo: RepoHelper, capsys) -> None:
    repo.commit("shared", "base")
    repo.branch("b", parent="main")
    repo.checkout("b")
    repo.commit("exclude")
    fork = repo.head
    repo.commit("keep")
    repo.branch("c", parent="b")
    repo.checkout("c")
    repo.commit("shared", "child", "child edit")
    repo.checkout("main")
    repo.commit("shared", "target")
    repo.worktree("b")
    wt = repo.worktree("c")

    cmd = ["rebase", "main", "b", "--fork", fork, "--no-auto-rerere", "-y"]
    err = _run_json_error(cmd, capsys, 3)
    assert err["branch"] == "c"
    assert err["remedy"] == ["git", "tree", "continue", "b", "--no-auto-rerere"]
    (wt / "shared").write_text("resolved")
    repo.git("add", "shared", cwd=wt)
    _run_remedy(err["remedy"])

    assert not _has_active_rebase(wt)
    assert repo.git("log", "--format=%s", "main..c").splitlines() == ["child edit", "add keep"]
    assert repo.git("show", "c:shared") == "resolved"
    assert repo.git("config", "branch.c.tree-fork-commit") == repo.git("rev-parse", "b")


@pytest.mark.parametrize("branch", ["main", "A"])
def test_propagate_refuses_staged_rebase_and_offers_continue(
    repo: RepoHelper, capsys, tmp_path, branch: str
) -> None:
    wt = stopped_rebase(repo, tmp_path)
    before = repo.git("rev-parse", "A")
    cmd = ["propagate", branch, "--no-auto-rerere", "--allow-stale-fork", "-y"]
    err = _run_json_error(cmd, capsys)
    assert err["branches"] == ["A"]
    assert err["remedy"] == ["git", "tree", "continue", branch, "--no-auto-rerere"]
    assert _has_active_rebase(wt)
    assert repo.git("rev-parse", "A") == before
    _run_remedy(err["remedy"])
    assert not _has_active_rebase(wt)
    assert repo.git("config", "branch.A.tree-fork-commit") == repo.head


def test_second_conflict_keeps_original_continue_scope(repo: RepoHelper, capsys) -> None:
    repo.commit("first", "base")
    repo.commit("second", "base")
    repo.branch("child", parent="main")
    repo.checkout("child")
    repo.commit("first", "child")
    repo.commit("second", "child")
    repo.checkout("main")
    wt = repo.worktree("child")
    repo.commit("first", "main")
    repo.commit("second", "main")

    flags = ["--no-descendants", "--no-auto-rerere"]
    err = _run_json_error(["rebase", "main", "child", *flags, "-y"], capsys, 3)
    assert err["conflicted_files"] == ["first"]
    (wt / "first").write_text("resolved")
    repo.git("add", "first", cwd=wt)
    again = _run_json_error(err["remedy"][2:], capsys, 3)
    assert again["conflicted_files"] == ["second"]
    assert again["remedy"] == ["git", "tree", "continue", "child", *flags]
    (wt / "second").write_text("resolved")
    repo.git("add", "second", cwd=wt)
    _run_remedy(again["remedy"])
    assert repo.git("show", "child:first") == repo.git("show", "child:second") == "resolved"
    assert repo.git("config", "branch.child.tree-fork-commit") == repo.head


def test_stash_conflict_offers_no_resume(repo: RepoHelper, capsys) -> None:
    repo.branch("target")
    repo.branch("b", parent="main")
    repo.checkout("b")
    repo.dirty("init.txt")
    repo.git("stash", "push")
    repo.commit("init.txt", "committed")
    repo.git("stash", "apply", check=False)
    err = _run_json_error(["rebase", "target", "b", "-y"], capsys)
    assert err["kind"] == "unresolved_conflicts"
    assert "remedy" not in err
    assert "git tree rebase target b -y" in err["message"]


def _stale_stack(repo: RepoHelper) -> str:
    repo.branch("P", parent="main")
    repo.checkout("P")
    repo.commit("a", "old", "A")
    boundary = repo.head
    repo.branch("C")
    repo.checkout("C")
    repo.commit("c", "keep", "C")
    repo.branch("D", parent="C")
    repo.checkout("P")
    repo.git("reset", "--hard", "main")
    repo.commit("x")
    repo.git("cherry-pick", boundary)
    repo.commit("a", "new", "replace A")
    repo.set_parent("C", "P")
    repo.checkout("main")
    repo.worktree("P")
    repo.worktree("C", "série with spaces")
    repo.worktree("D")
    return boundary


@pytest.mark.parametrize("yes", [[], ["-y"]])
def test_stale_rebase_preserves_scope_and_confirmation(repo: RepoHelper, capsys, yes) -> None:
    boundary = _stale_stack(repo)
    before = repo.git("rev-parse", "D")
    flags = ["--no-descendants", "--no-auto-rerere", *yes]
    cmd = ["rebase", "P", "C", *flags]
    err = _run_json_error(cmd, capsys)
    assert err["kind"] == "stale_fork"
    assert err["remedy"] == ["git", "tree", "rebase", "P", "C", "--fork", boundary, *flags]
    _run_remedy(err["remedy"], answer=None if yes else "y\n")
    assert repo.git("log", "--format=%s", "P..C") == "C"
    assert repo.git("show", "C:a") == "new"
    assert repo.git("rev-parse", "D") == before
    _run_remedy(["git", "tree", *cmd], answer=None if yes else "y\n")
    assert repo.git("rev-parse", "D") == before


@pytest.mark.parametrize("cmd", [["propagate", "P", "-y"], ["rebase", "main", "P", "-y"]])
def test_attach_repairs_stale_descendant(repo: RepoHelper, capsys, cmd) -> None:
    boundary = _stale_stack(repo)
    err = _run_json_error(cmd, capsys)
    assert err["remedy"] == ["git", "tree", "attach", "P", "C", "--fork", boundary]
    _run_remedy(err["remedy"])
    assert repo.git("config", "branch.C.tree-fork-commit") == boundary
    _retry(cmd, capsys)
    assert repo.git("log", "--format=%s", "P..C") == "C"
    assert repo.git("show", "C:a") == "new"
    assert repo.git("rev-parse", "D") == repo.git("rev-parse", "C")


def test_previews_and_multiple_stale_forks_omit_remedy(repo: RepoHelper, capsys) -> None:
    boundary = _stale_stack(repo)
    flags = ["--no-descendants", "--no-auto-rerere", "--dry-run", "-y"]
    err = _run_json_error(["rebase", "P", "C", *flags], capsys)
    assert "remedy" not in err
    assert f"git tree rebase P C --fork {boundary} {' '.join(flags)}" in err["message"]
    err = _run_json_error(["propagate", "P", "--dry-run"], capsys)
    assert "remedy" not in err
    repo.set_parent("D", "P")
    err = _run_json_error(["propagate", "P", "-y"], capsys)
    assert sorted(err["branches"]) == ["C", "D"]
    assert "remedy" not in err


def test_single_remote_config_unblocks_push(repo: RepoHelper, capsys) -> None:
    repo.git("config", "--unset", "branch.main.remote")
    repo.branch("révision", parent="main")
    repo.worktree("révision")
    cmd = ["push", "révision", "-y"]
    err = _run_json_error([*cmd, "--dry-run"], capsys)
    assert "remedy" not in err
    err = _run_json_error(cmd, capsys)
    assert err["remedy"] == ["git", "config", "branch.main.remote", "origin"]
    _run_remedy(err["remedy"])
    _retry(cmd, capsys)
    assert repo.git("rev-parse", "refs/heads/révision", cwd=repo.origin) == repo.head


@pytest.mark.parametrize("multiple", [True, False])
def test_ambiguous_or_absent_remote_omits_remedy(repo: RepoHelper, capsys, multiple) -> None:
    repo.git("config", "--unset", "branch.main.remote")
    repo.branch("feat", parent="main")
    repo.worktree("feat")
    if multiple:
        repo.git("remote", "add", "second", str(repo.origin))
    else:
        repo.git("remote", "remove", "origin")
    err = _run_json_error(["push", "feat", "-y"], capsys)
    assert "remedy" not in err


def test_invalid_branch_with_spaces_omits_remedy(repo: RepoHelper, capsys) -> None:
    err = _run_json_error(["rebase", "main", "two words"], capsys)
    assert "two words" in err["message"]
    assert "remedy" not in err


@pytest.mark.parametrize("extra", [[], ["--no-auto-rerere"]])
def test_whitespace_only_conflict_yields_and_executes_resume_remedy(
    repo: RepoHelper, capsys, extra: list[str]
) -> None:
    name = "   "
    repo.commit(name, "base", "base")
    repo.branch("b", parent="main")
    wt = repo.worktree("b")
    (wt / name).write_text("from child")
    repo.git("add", name, cwd=wt)
    repo.git("commit", "-m", "child edit", cwd=wt)
    repo.commit(name, "from main", "main edit")

    err = _run_json_error(["propagate", "main", *extra, "-y"], capsys, 3)
    assert err["conflicted_files"] == [name]
    assert err["remedy"] == ["git", "tree", "continue", "main", *extra]
    assert _has_active_rebase(wt)

    (wt / name).write_text("resolved")
    repo.git("add", name, cwd=wt)
    _run_remedy(err["remedy"])

    assert not _has_active_rebase(wt)
    assert repo.git("show", f"b:{name}") == "resolved"
    assert repo.git("config", "branch.b.tree-fork-commit") == repo.head
