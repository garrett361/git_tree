from __future__ import annotations

import json

import pytest

from git_tree._git import _has_active_rebase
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
    assert _has_active_rebase(wt)
