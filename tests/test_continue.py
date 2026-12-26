from __future__ import annotations

import json

import pytest

from git_tree._worktree import _has_active_rebase
from git_tree.cli import main

from .conftest import RepoHelper, stopped_rebase


@pytest.mark.parametrize("preview", [[], ["--dry-run"]])
def test_nothing_to_continue_refuses_without_starting_a_cascade(
    repo: RepoHelper, capsys, preview
) -> None:
    repo.branch("child", parent="main")
    repo.worktree("child")
    before = repo.head
    repo.commit("advance")

    with pytest.raises(SystemExit) as exc:
        main(["continue", "--json", "--no-auto-rerere", *preview])
    assert exc.value.code == 4
    err = json.loads(capsys.readouterr().out)["error"]
    assert "git tree propagate main --no-auto-rerere" in err["message"]
    assert "remedy" not in err
    assert repo.git("rev-parse", "child") == before


def test_no_descendants_ignores_paused_child(repo: RepoHelper, capsys, tmp_path) -> None:
    wt = stopped_rebase(repo, tmp_path)
    with pytest.raises(SystemExit) as exc:
        main(["continue", "--no-descendants", "--json"])
    assert exc.value.code == 4
    err = json.loads(capsys.readouterr().out)["error"]
    assert "remedy" not in err
    assert "propagate" not in err["message"]
    assert _has_active_rebase(wt)

    main(["continue", "--dry-run", "--json"])
    dry = json.loads(capsys.readouterr().out)
    assert _has_active_rebase(wt)
    main(["continue", "--json"])
    real = json.loads(capsys.readouterr().out)
    assert dry == real == {"command": "continue", "ok": True, "branches": ["A"]}
    assert not _has_active_rebase(wt)


@pytest.mark.parametrize("command", ["continue", "propagate"])
def test_foreign_rebase_never_offers_resume(repo: RepoHelper, capsys, tmp_path, command) -> None:
    wt = stopped_rebase(repo, tmp_path)
    repo.git("branch", "other", "main~1")
    repo.set_parent("A", "other")

    with pytest.raises(SystemExit) as exc:
        main([command, "A", "--json"])
    assert exc.value.code == 4
    err = json.loads(capsys.readouterr().out)["error"]
    assert "remedy" not in err
    assert "git tree continue" not in err["message"]
    assert "its base is neither 'other' nor an ancestor of it" in err["message"]
    assert _has_active_rebase(wt)


def _run_error(argv: list[str], capsys, expected_code: int = 4) -> dict:
    with pytest.raises(SystemExit) as exc:
        main([*argv, "--json"])
    assert exc.value.code == expected_code
    captured = capsys.readouterr()
    err = json.loads(captured.out)["error"]
    assert err["message"] in captured.err
    return err


def _start_foreign_rebase(repo: RepoHelper, wt, parent: str, kind: str, tmp_path) -> str:
    if kind == "interactive":
        repo.rebase_interactive(wt, parent, "edit")
        return "it is an interactive rebase, not a cascade"
    if kind == "unreadable":
        repo.checkout("main")
        repo.commit("shared.txt", "patch version", "patch edits shared")
        patches = tmp_path / "patches"
        repo.git("format-patch", "-1", "main", "-o", str(patches))
        repo.git("reset", "--hard", "HEAD~1")
        patch = next(patches.glob("*.patch"))
        repo.git("am", str(patch), cwd=wt, check=False)
        return "its base cannot be read (a `git am` records none)"
    repo.checkout("main")
    repo.git("branch", "foreign-base", "main")
    repo.checkout("foreign-base")
    repo.commit("shared.txt", "foreign version", "foreign edits shared")
    repo.checkout("main")
    repo.git("rebase", "foreign-base", cwd=wt, check=False)
    return f"its base is neither '{parent}' nor an ancestor of it"


def _cascade_conflict(repo: RepoHelper, capsys, tmp_path, *, resolve: bool = False):
    repo.commit("shared.txt", "base", "base")
    repo.branch("A", parent="main")
    wt = repo.worktree("A", str(tmp_path / "wt-A"))
    (wt / "shared.txt").write_text("A version")
    repo.git("add", "shared.txt", cwd=wt)
    repo.git("commit", "-m", "A edits shared", cwd=wt)
    repo.checkout("main")
    repo.commit("shared.txt", "main version", "main edits shared")
    _run_error(["propagate", "main", "-y"], capsys, expected_code=3)
    assert _has_active_rebase(wt)
    if resolve:
        (wt / "shared.txt").write_text("resolved")
        repo.git("add", "shared.txt", cwd=wt)
    return wt


@pytest.mark.parametrize(
    ("argv", "expected_hint"),
    [
        (["propagate"], "git tree continue A"),
        (["propagate", "--no-auto-rerere"], "git tree continue A --no-auto-rerere"),
        (["continue"], "git tree continue A"),
        (
            ["continue", "--no-descendants", "--no-auto-rerere"],
            "git tree continue A --no-descendants --no-auto-rerere",
        ),
        (["rebase", "main"], "git tree continue A"),
        (
            ["rebase", "main", "--no-descendants"],
            "git tree continue A --no-descendants",
        ),
    ],
)
def test_bare_cascade_in_stuck_worktree_names_continue(
    repo: RepoHelper, monkeypatch, capsys, tmp_path, argv, expected_hint
) -> None:
    wt = _cascade_conflict(repo, capsys, tmp_path, resolve=True)
    sub = wt / "nested"
    sub.mkdir()
    monkeypatch.chdir(sub)

    err = _run_error(argv, capsys)
    assert expected_hint in err["message"]
    assert err["branches"] == ["A"]
    assert _has_active_rebase(wt)


@pytest.mark.parametrize("argv", [["propagate"], ["continue"], ["rebase", "main"]])
def test_bare_cascade_in_conflicted_worktree_mentions_resolving(
    repo: RepoHelper, monkeypatch, capsys, tmp_path, argv
) -> None:
    wt = _cascade_conflict(repo, capsys, tmp_path)
    sub = wt / "nested"
    sub.mkdir()
    monkeypatch.chdir(sub)

    err = _run_error(argv, capsys)
    assert "resolve the conflicts" in err["message"]
    assert "git tree continue A" in err["message"]
    assert err["branches"] == ["A"]


@pytest.mark.parametrize("argv", [["propagate"], ["continue"], ["rebase", "main"]])
@pytest.mark.parametrize("origin", ["cascade", "manual", "all_pick_interactive"])
def test_bare_cascade_guidance_is_conditional_on_ownership(
    repo: RepoHelper, monkeypatch, capsys, tmp_path, argv, origin
) -> None:
    if origin == "cascade":
        wt = _cascade_conflict(repo, capsys, tmp_path)
    else:
        repo.commit("shared.txt", "base", "base")
        repo.branch("A", parent="main")
        wt = repo.worktree("A", str(tmp_path / "wt-A"))
        (wt / "shared.txt").write_text("A version")
        repo.git("add", "shared.txt", cwd=wt)
        repo.git("commit", "-m", "A edits shared", cwd=wt)
        repo.checkout("main")
        repo.commit("shared.txt", "main version", "main edits shared")
        if origin == "manual":
            repo.git("rebase", "main", cwd=wt, check=False)
        else:
            repo.rebase_interactive(wt, "main", "pick")
    monkeypatch.chdir(wt)

    err = _run_error(argv, capsys)
    assert "If git-tree started it" in err["message"]
    assert "git tree continue A" in err["message"]
    assert "If you started it yourself" in err["message"]
    assert "git rebase --continue" in err["message"]
    assert "git rebase --abort" in err["message"]
    assert _has_active_rebase(wt)


@pytest.mark.parametrize("argv", [["propagate"], ["continue"], ["rebase", "main"]])
def test_bare_cascade_in_cyclic_tree_omits_continue_hint(
    repo: RepoHelper, monkeypatch, capsys, tmp_path, argv
) -> None:
    wt = _cascade_conflict(repo, capsys, tmp_path, resolve=True)
    repo.git("config", "branch.main.tree-parent-branch", "A")
    monkeypatch.chdir(wt)

    err = _run_error(argv, capsys)
    assert "the branch has no tree-parent to rebase onto" in err["message"]
    assert "git tree continue" not in err["message"]
    assert "git rebase --abort" in err["message"]
    assert _has_active_rebase(wt)


@pytest.mark.parametrize("argv", [["propagate"], ["continue"], ["rebase", "main"]])
def test_bare_cascade_ignores_offline_locked_detached_worktree(
    repo: RepoHelper, monkeypatch, capsys, tmp_path, argv
) -> None:
    wt = _cascade_conflict(repo, capsys, tmp_path)
    offline = tmp_path / "wt-offline"
    moved = tmp_path / "wt-offline-moved"
    repo.git("worktree", "add", "--detach", str(offline), "main")
    repo.git("worktree", "lock", str(offline))
    offline.rename(moved)
    monkeypatch.chdir(wt)

    err = _run_error(argv, capsys)
    assert "If git-tree started it" in err["message"]
    assert "git tree continue A" in err["message"]
    assert "If you started it yourself" in err["message"]
    assert err["branches"] == ["A"]
    assert _has_active_rebase(wt)


@pytest.mark.parametrize("argv", [["propagate"], ["continue"], ["rebase", "main"]])
def test_bare_cascade_outside_git_repo_reports_non_repo(
    monkeypatch, capsys, tmp_path, argv
) -> None:
    monkeypatch.chdir(tmp_path)

    err = _run_error(argv, capsys, expected_code=1)
    assert "not a git repository" in err["message"].lower()


@pytest.mark.parametrize("argv", [["propagate"], ["continue"], ["rebase", "main"]])
def test_bare_cascade_on_plain_detached_head_keeps_detached_error(
    repo: RepoHelper, capsys, argv
) -> None:
    repo.git("checkout", "--detach")

    err = _run_error(argv, capsys)
    assert "detached HEAD" in err["message"]
    assert "git tree continue" not in err["message"]


@pytest.mark.parametrize("argv", [["propagate"], ["continue"], ["rebase", "main"]])
@pytest.mark.parametrize("reason_kind", ["interactive", "unrelated", "no_parent", "detached"])
def test_bare_cascade_in_foreign_mid_rebase_names_reason(
    repo: RepoHelper, monkeypatch, capsys, tmp_path, argv, reason_kind
) -> None:
    repo.commit("shared.txt", "base", "base")
    repo.branch("A", parent="main")
    wt = repo.worktree("A", str(tmp_path / "wt-A"))
    (wt / "shared.txt").write_text("A version")
    repo.git("add", "shared.txt", cwd=wt)
    repo.git("commit", "-m", "A edits shared", cwd=wt)
    if reason_kind == "no_parent":
        repo.git("config", "--unset", "branch.A.tree-parent-branch")
        repo.checkout("main")
        repo.commit("shared.txt", "main version", "main edits shared")
        repo.git("rebase", "main", cwd=wt, check=False)
        expected = "the branch has no tree-parent to rebase onto"
    elif reason_kind == "detached":
        repo.checkout("main")
        repo.commit("shared.txt", "main version", "main edits shared")
        repo.git("checkout", "--detach", cwd=wt)
        repo.git("rebase", "main", cwd=wt, check=False)
        expected = "detached HEAD"
    else:
        expected = _start_foreign_rebase(repo, wt, "main", reason_kind, tmp_path)
    monkeypatch.chdir(wt)

    err = _run_error(argv, capsys)
    assert expected in err["message"]
    assert "git tree continue" not in err["message"]
    assert "git rebase --abort" in err["message"]
    assert _has_active_rebase(wt)


@pytest.mark.parametrize("name", ["nope", "tag-only"])
@pytest.mark.parametrize(
    "argv",
    [
        ["propagate"],
        ["propagate", "--dry-run"],
        ["continue"],
        ["continue", "--dry-run"],
        ["rebase", "main"],
    ],
)
def test_nonexistent_branch_refused_by_cascade_commands(
    repo: RepoHelper, capsys, argv: list[str], name: str
) -> None:
    if name == "tag-only":
        repo.git("tag", name)
    err = _run_error([*argv, name], capsys)
    assert err["kind"] == "precondition"
    assert err["code"] == 4
    assert err["message"] == f"No such branch: '{name}'."
    assert "remedy" not in err


def test_local_branch_outside_tree_keeps_existing_behavior(repo: RepoHelper, capsys) -> None:
    repo.git("branch", "loose", "main")

    main(["propagate", "loose", "--json"])
    assert json.loads(capsys.readouterr().out) == {
        "command": "propagate",
        "ok": True,
        "branches": [],
    }

    cont_err = _run_error(["continue", "loose"], capsys)
    assert cont_err["kind"] == "precondition"
    assert cont_err["message"] == "No rebase in progress in the subtree of 'loose'."

    rebase_err = _run_error(["rebase", "main", "loose"], capsys, expected_code=5)
    assert rebase_err["kind"] == "not_a_tree_branch"
    assert rebase_err["message"] == "Branch 'loose' has no tree-parent-branch configured."


@pytest.mark.parametrize("reason_kind", ["interactive", "unreadable", "unrelated"])
@pytest.mark.parametrize(
    "mode", ["continue", "continue_self", "propagate", "rebase_self", "rebase_descendant"]
)
def test_foreign_rebase_sites_name_specific_reason(
    repo: RepoHelper, capsys, tmp_path, reason_kind, mode
) -> None:
    repo.commit("shared.txt", "base", "base")
    repo.branch("target")
    repo.branch("B", parent="main")
    wt_b = repo.worktree("B", str(tmp_path / "wt-B"))
    (wt_b / "shared.txt").write_text("B version")
    repo.git("add", "shared.txt", cwd=wt_b)
    repo.git("commit", "-m", "B edits shared", cwd=wt_b)
    repo.branch("C", parent="B")
    wt_c = repo.worktree("C", str(tmp_path / "wt-C"))
    (wt_c / "shared.txt").write_text("C version")
    repo.git("add", "shared.txt", cwd=wt_c)
    repo.git("commit", "-m", "C edits shared", cwd=wt_c)

    if mode == "rebase_self":
        wt = wt_b
        expected = _start_foreign_rebase(repo, wt_b, "main", reason_kind, tmp_path)
        argv = ["rebase", "target", "B", "-y"]
    else:
        wt = wt_c
        expected = _start_foreign_rebase(repo, wt_c, "B", reason_kind, tmp_path)
        if mode == "continue":
            argv = ["continue", "B"]
        elif mode == "continue_self":
            argv = ["continue", "C"]
        elif mode == "propagate":
            argv = ["propagate", "B", "-y"]
        else:
            argv = ["rebase", "target", "B", "-y"]

    err = _run_error(argv, capsys)
    assert expected in err["message"]
    assert "remedy" not in err
    assert "git tree continue" not in err["message"]
    if reason_kind == "unreadable":
        assert "git am --abort" in err["message"]
        assert "git rebase --abort" not in err["message"]
        repo.git("am", "--abort", cwd=wt)
        assert not _has_active_rebase(wt)
    else:
        assert "git rebase --abort" in err["message"]
        assert _has_active_rebase(wt)


@pytest.mark.parametrize("command", ["continue", "propagate"])
def test_root_mid_rebase_names_no_tree_parent(repo: RepoHelper, capsys, tmp_path, command) -> None:
    repo.commit("shared.txt", "base", "base")
    repo.branch("other")
    repo.checkout("other")
    repo.commit("shared.txt", "other version", "other edits shared")
    repo.checkout("main")
    repo.commit("shared.txt", "main version", "main edits shared")
    repo.branch("child", parent="main")
    repo.worktree("child", str(tmp_path / "wt-child"))
    repo.git("rebase", "other", check=False)

    err = _run_error([command, "main"], capsys)
    assert "the branch has no tree-parent to rebase onto" in err["message"]
    assert err["branches"] == ["main"]
    assert "remedy" not in err
    assert "git tree continue" not in err["message"]
    assert _has_active_rebase(repo.work)
