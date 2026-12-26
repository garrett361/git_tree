from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from git_tree import _engine
from git_tree._git import _config_changes
from git_tree._worktree import _has_active_rebase
from git_tree.cli import main

from .conftest import RepoHelper, stopped_rebase


class TestSuccessEnvelope:
    def test_minimal_success(self, repo: RepoHelper, capsys) -> None:
        # No-op propagate on a rootless main still follows propagate's schema.
        main(["propagate", "--json", "-y"])
        obj = json.loads(capsys.readouterr().out)
        assert obj == {"command": "propagate", "ok": True, "branches": []}

    def test_forest_envelope_is_backward_compatible(self, repo: RepoHelper, capsys) -> None:
        repo.branch("feat", parent="main")
        main(["--json"])
        obj = json.loads(capsys.readouterr().out)
        assert obj["command"] == "tree" and obj["ok"] is True
        # The existing forest keys remain present as envelope siblings.
        assert obj["roots"] == ["main"]
        assert {b["name"] for b in obj["branches"]} >= {"main", "feat"}

    def test_stdout_is_exactly_one_json_object(self, repo: RepoHelper, capsys, tmp_path) -> None:
        repo.branch("feat", parent="main")
        repo.worktree("feat", str(tmp_path / "wt-feat"))
        repo.commit("m2.txt", "m2", "advance")
        main(["propagate", "--json", "-y"])
        out = capsys.readouterr().out
        json.loads(out)  # parses as a single object
        assert "+ git" not in out  # git_echo diagnostics went to stderr, not stdout


class TestErrorEnvelope:
    def test_not_a_tree_branch(self, repo: RepoHelper, capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["push", "--json"])
        assert exc.value.code == 5
        err = json.loads(capsys.readouterr().out)["error"]
        assert err["kind"] == "not_a_tree_branch"
        assert err["code"] == 5
        assert err["message"]

    def test_detached_head_message(self, repo: RepoHelper, capsys) -> None:
        repo.git("checkout", "--detach")
        with pytest.raises(SystemExit) as exc:
            main(["detach", "--json"])
        assert exc.value.code == 4
        captured = capsys.readouterr()
        message = json.loads(captured.out)["error"]["message"]
        assert message == "Not on a branch (detached HEAD)."
        assert captured.err == f"error: {message}\n"

    def test_log_json_is_usage_error(self, repo: RepoHelper, capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["log", "--json"])
        assert exc.value.code == 2
        assert json.loads(capsys.readouterr().out)["error"]["kind"] == "usage"

    def test_json_implies_non_interactive(self, repo: RepoHelper, capsys) -> None:
        # `attach` with no parent would prompt; --json alone must error, no --no-input needed.
        repo.git("branch", "solo")
        repo.checkout("solo")
        with pytest.raises(SystemExit) as exc:
            main(["attach", "--json"])
        assert exc.value.code == 4
        obj = json.loads(capsys.readouterr().out)
        assert obj["ok"] is False and obj["error"]["kind"] == "input_required"

    def test_confirmation_required(self, repo: RepoHelper, no_confirm, capsys, tmp_path) -> None:
        repo.branch("feat", parent="main")
        wt = repo.worktree("feat", str(tmp_path / "wt-feat"))
        with pytest.raises(SystemExit) as exc:
            main(["remove", "feat", "--json"])
        assert exc.value.code == 4
        err = json.loads(capsys.readouterr().out)["error"]
        assert err["kind"] == "confirmation_required"
        assert "remedy" not in err  # the agent already knows its own command
        assert err["message"] == "Confirmation required. Pass -y/--yes."
        assert wt.exists()

    def test_json_without_yes_refuses_detach_instead_of_prompting(
        self, repo: RepoHelper, no_confirm, capsys
    ) -> None:
        repo.branch("feat", parent="main")
        with pytest.raises(SystemExit) as exc:
            main(["detach", "feat", "--json"])
        assert exc.value.code == 4
        obj = json.loads(capsys.readouterr().out)
        assert obj["ok"] is False
        assert obj["error"]["kind"] == "confirmation_required"
        assert repo.git("config", "branch.feat.tree-parent-branch") == "main"

    @pytest.mark.parametrize("suffix", [b"\rname", b"\xff"])
    def test_conflict_and_unfinished_replay_preserve_paths(
        self, repo: RepoHelper, suffix: bytes
    ) -> None:
        conflict = os.fsdecode(b"conflict" + suffix)
        extra = os.fsdecode(b"extra" + suffix)
        repo.commit(conflict, "base", "base")
        repo.commit(extra, "extra", "extra")
        repo.branch("b", parent="main")
        wt = repo.worktree("b")
        (wt / conflict).write_text("child")
        repo.git("add", conflict, cwd=wt)
        repo.git("commit", "-qm", "child edit", cwd=wt)
        repo.commit(conflict, "main", "main edit")

        cmd = [sys.executable, "-m", "git_tree"]
        stop = subprocess.run([*cmd, "propagate", "main", "--json", "-y"], capture_output=True)
        assert stop.returncode == 3
        assert json.loads(stop.stdout)["error"]["conflicted_files"] == [conflict]

        (wt / conflict).write_text("main")
        repo.git("add", conflict, cwd=wt)
        (wt / extra).write_text("unstaged")
        resume = subprocess.run([*cmd, "continue", "main", "--json"], capture_output=True)
        assert resume.returncode == 4
        assert f"  {extra}\n" in json.loads(resume.stdout)["error"]["message"]

    def test_conflict_envelope(self, repo: RepoHelper, capsys, tmp_path) -> None:
        repo.commit("shared.txt", "base", "base")
        repo.branch("b", parent="main")
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "shared.txt").write_text("from b")
        repo.git("add", "shared.txt", cwd=wt_b)
        repo.git("commit", "-m", "b change", cwd=wt_b)
        repo.checkout("main")
        repo.commit("shared.txt", "from main", "conflicting change")
        with pytest.raises(SystemExit) as exc:
            main(["propagate", "main", "--json", "-y"])
        assert exc.value.code == 3
        captured = capsys.readouterr()
        err = json.loads(captured.out)["error"]
        assert err["message"].startswith("Conflict while rebasing 'b' onto 'main'.")
        assert captured.err.endswith(f"error: {err['message']}\n")
        assert err["kind"] == "conflict"
        assert err["branch"] == "b"
        assert err["branches"] == ["b"]
        assert err["conflicted_files"] == ["shared.txt"]
        assert err["worktree"]
        assert err["remedy"] == ["git", "tree", "continue", "main"]


class TestResume:
    def _stop_on_conflict(self, repo: RepoHelper, capsys, tmp_path):
        repo.commit("shared.txt", "base", "base")
        repo.branch("b", parent="main")
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "shared.txt").write_text("from b")
        repo.git("add", "shared.txt", cwd=wt_b)
        repo.git("commit", "-m", "b change", cwd=wt_b)
        repo.checkout("main")
        repo.commit("shared.txt", "from main", "conflicting change")
        with pytest.raises(SystemExit) as exc:
            main(["propagate", "main", "--no-input", "-y"])
        assert exc.value.code == 3
        capsys.readouterr()  # drain setup output so the next envelope stands alone
        return wt_b

    def test_resumes_after_resolution(self, repo: RepoHelper, capsys, tmp_path) -> None:
        wt_b = self._stop_on_conflict(repo, capsys, tmp_path)
        (wt_b / "shared.txt").write_text("resolved")
        repo.git("add", "shared.txt", cwd=wt_b)
        main(["continue", "main", "--json"])
        obj = json.loads(capsys.readouterr().out)
        assert obj == {"command": "continue", "ok": True, "branches": ["b"]}
        assert "b change" in repo.git("log", "--oneline", "b")  # b is rebased onto main
        assert not _has_active_rebase(wt_b)  # rebase finished

    def test_resumes_whole_cascade_not_just_stuck_subtree(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        # main -> {aconf, zclean}. `aconf` (alphabetically first, so processed first) conflicts;
        # `zclean` is a clean sibling queued *after* it and thus skipped by the aborted cascade.
        # Running `continue main` must resume the whole tree, not just aconf's (empty)
        # subtree, or zclean stays stale.
        repo.commit("shared.txt", "base", "base")
        repo.branch("aconf", parent="main")
        wt_a = repo.worktree("aconf", str(tmp_path / "wt-a"))
        (wt_a / "shared.txt").write_text("from aconf")
        repo.git("add", "shared.txt", cwd=wt_a)
        repo.git("commit", "-m", "aconf change", cwd=wt_a)
        repo.branch("zclean", parent="main")
        wt_z = repo.worktree("zclean", str(tmp_path / "wt-z"))
        (wt_z / "z.txt").write_text("z")
        repo.git("add", "z.txt", cwd=wt_z)
        repo.git("commit", "-m", "zclean change", cwd=wt_z)
        repo.checkout("main")
        repo.commit("shared.txt", "from main", "advance main (conflicts with aconf)")

        with pytest.raises(SystemExit) as exc:
            main(["propagate", "main", "--no-input", "-y"])
        assert exc.value.code == 3  # aconf conflicts, zclean skipped
        capsys.readouterr()

        (wt_a / "shared.txt").write_text("resolved")
        repo.git("add", "shared.txt", cwd=wt_a)
        main(["continue", "main", "--json"])  # resume spans main's whole subtree
        assert json.loads(capsys.readouterr().out)["ok"] is True

        main(["--json"])
        by = {b["name"]: b for b in json.loads(capsys.readouterr().out)["branches"]}
        assert by["aconf"]["pending_from_parent"] == 0  # resolved branch caught up
        assert by["zclean"]["pending_from_parent"] == 0  # skipped sibling also rebased

    def test_resume_errors_cleanly_on_worktreeless_branch(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        # A resume whose subtree contains a worktree-less branch must produce a clean
        # precondition error, not a raw AssertionError deep in _rebase_branch. `propagate sub`
        # conflicts in achild; resuming with `continue main` legitimately spans the tree,
        # reaching the worktree-less `nowt` (a descendant of main) and erroring cleanly.
        repo.commit("shared.txt", "base", "base")
        repo.branch("sub", parent="main")
        wt_sub = repo.worktree("sub", str(tmp_path / "wt-sub"))
        repo.branch("achild", parent="sub")
        wt_c = repo.worktree("achild", str(tmp_path / "wt-c"))
        (wt_c / "shared.txt").write_text("from child")
        repo.git("add", "shared.txt", cwd=wt_c)
        repo.git("commit", "-m", "child change", cwd=wt_c)
        (wt_sub / "shared.txt").write_text("from sub")
        repo.git("add", "shared.txt", cwd=wt_sub)
        repo.git("commit", "-m", "sub change", cwd=wt_sub)
        repo.branch("nowt", parent="main")  # worktree-less, in scope of a resume from main

        with pytest.raises(SystemExit) as exc:
            main(["propagate", "sub", "--no-input", "-y"])
        assert exc.value.code == 3  # achild conflicts
        capsys.readouterr()

        (wt_c / "shared.txt").write_text("resolved")
        repo.git("add", "shared.txt", cwd=wt_c)
        with pytest.raises(SystemExit) as exc:
            main(["continue", "main", "--json"])
        assert exc.value.code == 4  # nowt has no worktree -> clean precondition, not assert
        err = json.loads(capsys.readouterr().out)["error"]
        assert "nowt" in err["branches"]

    def test_unresolved_conflicts_errors(self, repo: RepoHelper, capsys, tmp_path) -> None:
        self._stop_on_conflict(repo, capsys, tmp_path)  # leave it unresolved
        with pytest.raises(SystemExit) as exc:
            main(["continue", "main", "--json"])
        assert exc.value.code == 4
        assert json.loads(capsys.readouterr().out)["error"]["kind"] == "unresolved_conflicts"


class TestPushJson:
    def _child_with_commit(self, repo: RepoHelper, tmp_path):
        repo.branch("child", parent="main")
        wt_c = repo.worktree("child", str(tmp_path / "wt-c"))
        (wt_c / "c.txt").write_text("c")
        repo.git("add", "c.txt", cwd=wt_c)
        repo.git("commit", "-m", "child commit", cwd=wt_c)

    def test_skipped_stale_branch_surfaced(self, repo: RepoHelper, capsys, tmp_path) -> None:
        # Advance main past child's fork so child is stale; pushing from main pushes main but
        # skips child.
        self._child_with_commit(repo, tmp_path)
        repo.commit("m2.txt", "m2", "advance main past child's fork")
        main(["push", "--json", "-y"])
        obj = json.loads(capsys.readouterr().out)
        assert set(obj) == {"command", "ok", "branches", "skipped"}
        assert obj["ok"] is True
        assert obj["branches"] == ["main"]
        assert obj["skipped"] == [{"branch": "child", "reason": "stale"}]

    def test_clean_push_reports_empty_skipped(self, repo: RepoHelper, capsys, tmp_path) -> None:
        self._child_with_commit(repo, tmp_path)
        main(["push", "--json", "-y"])
        obj = json.loads(capsys.readouterr().out)
        assert set(obj) == {"command", "ok", "branches", "skipped"}
        assert obj["ok"] is True
        assert obj["branches"] == ["main", "child"]
        assert obj["skipped"] == []

    def test_blocked_descendant_reports_ancestor_not_pushed(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        # main -> aaa -> bbb; advance main so aaa is stale. aaa is skipped (stale); bbb, though
        # not itself stale, is blocked because its ancestor aaa wasn't pushed.
        repo.branch("aaa", parent="main")
        wt_a = repo.worktree("aaa", str(tmp_path / "wt-a"))
        (wt_a / "a.txt").write_text("a")
        repo.git("add", "a.txt", cwd=wt_a)
        repo.git("commit", "-m", "a commit", cwd=wt_a)
        repo.git("branch", "bbb", "aaa")  # start bbb at aaa's tip -> a true descendant
        repo.set_parent("bbb", "aaa")
        wt_b = repo.worktree("bbb", str(tmp_path / "wt-b"))
        (wt_b / "b.txt").write_text("b")
        repo.git("add", "b.txt", cwd=wt_b)
        repo.git("commit", "-m", "b commit", cwd=wt_b)
        repo.commit("m2.txt", "m2", "advance main past aaa's fork")  # aaa now stale
        main(["push", "--json", "-y"])
        obj = json.loads(capsys.readouterr().out)
        assert set(obj) == {"command", "ok", "branches", "skipped"}
        assert obj["branches"] == ["main"]
        assert obj["skipped"] == [
            {"branch": "aaa", "reason": "stale"},
            {"branch": "bbb", "reason": "ancestor_not_pushed"},
        ]


class TestCommandSchemas:
    def _make_chain(self, repo: RepoHelper, tmp_path):
        repo.branch("feat", parent="main")
        wt_feat = repo.worktree("feat", str(tmp_path / "wt-feat"))
        (wt_feat / "f.txt").write_text("f")
        repo.git("add", "f.txt", cwd=wt_feat)
        repo.git("commit", "-m", "feat commit", cwd=wt_feat)

        repo.git("branch", "leaf", "feat")
        repo.set_parent("leaf", "feat")
        wt_leaf = repo.worktree("leaf", str(tmp_path / "wt-leaf"))
        (wt_leaf / "l.txt").write_text("l")
        repo.git("add", "l.txt", cwd=wt_leaf)
        repo.git("commit", "-m", "leaf commit", cwd=wt_leaf)
        return wt_feat, wt_leaf

    def test_propagate_schema_matches_in_dry_run_and_real(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        self._make_chain(repo, tmp_path)
        repo.commit("m2.txt", "m2", "advance main")

        main(["propagate", "main", "--dry-run", "--json"])
        dry = json.loads(capsys.readouterr().out)
        main(["propagate", "main", "-y", "--json"])
        real = json.loads(capsys.readouterr().out)

        assert dry == real == {"command": "propagate", "ok": True, "branches": ["feat", "leaf"]}

        main(["propagate", "leaf", "--dry-run", "--json"])
        noop_dry = json.loads(capsys.readouterr().out)
        main(["propagate", "leaf", "-y", "--json"])
        noop_real = json.loads(capsys.readouterr().out)
        assert noop_dry == noop_real == {"command": "propagate", "ok": True, "branches": []}

    def test_continue_schema_includes_stuck_branch_first(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        repo.commit("shared.txt", "base", "base")
        wt_feat, _ = self._make_chain(repo, tmp_path)
        (wt_feat / "shared.txt").write_text("from feat")
        repo.git("add", "shared.txt", cwd=wt_feat)
        repo.git("commit", "-m", "feat shared", cwd=wt_feat)
        repo.commit("shared.txt", "from main", "main shared")

        with pytest.raises(SystemExit) as exc:
            main(["rebase", "main", "feat", "-y", "--json"])
        assert exc.value.code == 3
        capsys.readouterr()

        with pytest.raises(SystemExit) as exc:
            main(["continue", "feat", "--dry-run", "--json"])
        assert exc.value.code == 4
        dry_err = json.loads(capsys.readouterr().out)
        with pytest.raises(SystemExit) as exc:
            main(["continue", "feat", "--json"])
        assert exc.value.code == 4
        real_cap = capsys.readouterr()
        assert "Continuing from 'feat':" in real_cap.err
        assert "'leaf'" in real_cap.err
        real_err = json.loads(real_cap.out)
        assert dry_err == real_err
        assert dry_err["error"]["kind"] == "unresolved_conflicts"
        assert dry_err["error"]["branches"] == ["feat"]

        (wt_feat / "shared.txt").write_text("resolved")
        repo.git("add", "shared.txt", cwd=wt_feat)

        main(["continue", "feat", "--no-descendants", "--dry-run", "--json"])
        nd_dry = json.loads(capsys.readouterr().out)
        assert nd_dry == {"command": "continue", "ok": True, "branches": ["feat"]}

        main(["continue", "feat", "--dry-run", "--json"])
        dry = json.loads(capsys.readouterr().out)
        main(["continue", "feat", "--json"])
        real = json.loads(capsys.readouterr().out)
        assert dry == real == {"command": "continue", "ok": True, "branches": ["feat", "leaf"]}

    def test_continue_reports_only_processed_branches_after_hook_reparent(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        repo.commit("shared.txt", "base", "base")
        wt_feat, _ = self._make_chain(repo, tmp_path)
        (wt_feat / "shared.txt").write_text("from feat")
        repo.git("add", "shared.txt", cwd=wt_feat)
        repo.git("commit", "-m", "feat shared", cwd=wt_feat)
        repo.commit("shared.txt", "from main", "main shared")

        with pytest.raises(SystemExit) as exc:
            main(["rebase", "main", "feat", "-y", "--json"])
        assert exc.value.code == 3
        capsys.readouterr()

        hook = repo.work / ".git" / "hooks" / "post-rewrite"
        hook.write_text("#!/bin/sh\ngit config branch.leaf.tree-parent-branch main\n")
        hook.chmod(0o755)
        leaf_before = repo.git("rev-parse", "leaf")

        (wt_feat / "shared.txt").write_text("resolved")
        repo.git("add", "shared.txt", cwd=wt_feat)
        main(["continue", "feat", "--json"])
        obj = json.loads(capsys.readouterr().out)
        assert obj == {"command": "continue", "ok": True, "branches": ["feat"]}
        assert repo.git("rev-parse", "leaf") == leaf_before

    def test_rebase_schema_matches_in_dry_run_and_real(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        self._make_chain(repo, tmp_path)
        repo.git("branch", "other")

        main(["rebase", "other", "feat", "--dry-run", "--json"])
        dry = json.loads(capsys.readouterr().out)
        main(["rebase", "other", "feat", "-y", "--json"])
        real = json.loads(capsys.readouterr().out)
        assert dry == real == {"command": "rebase", "ok": True, "branches": ["feat", "leaf"]}

        main(["rebase", "main", "feat", "--no-descendants", "--dry-run", "--json"])
        nd_dry = json.loads(capsys.readouterr().out)
        main(["rebase", "main", "feat", "--no-descendants", "-y", "--json"])
        nd_real = json.loads(capsys.readouterr().out)
        assert nd_dry == nd_real == {"command": "rebase", "ok": True, "branches": ["feat"]}

    def test_push_schema_matches_in_dry_run_and_real(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        self._make_chain(repo, tmp_path)
        repo.commit("m2.txt", "m2", "advance main so feat is stale")

        main(["push", "main", "--dry-run", "--json"])
        dry = json.loads(capsys.readouterr().out)
        main(["push", "main", "-y", "--json"])
        real = json.loads(capsys.readouterr().out)

        assert (
            dry
            == real
            == {
                "command": "push",
                "ok": True,
                "branches": ["main"],
                "skipped": [
                    {"branch": "feat", "reason": "stale"},
                    {"branch": "leaf", "reason": "ancestor_not_pushed"},
                ],
            }
        )

    def test_remove_schema_matches_in_dry_run_and_real(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        self._make_chain(repo, tmp_path)

        main(["remove", "feat", "--dry-run", "--json"])
        dry = json.loads(capsys.readouterr().out)
        main(["remove", "feat", "-y", "--json"])
        real = json.loads(capsys.readouterr().out)

        assert dry == real == {"command": "remove", "ok": True, "branches": ["feat", "leaf"]}

    def test_non_cascading_mutations_stay_bare(
        self, repo: RepoHelper, capsys, monkeypatch, tmp_path
    ) -> None:
        wt_child = tmp_path / "wt-child"
        main(["branch", str(wt_child), "child", "--json"])
        assert json.loads(capsys.readouterr().out) == {"command": "branch", "ok": True}

        main(["rebuild", "child", "--dry-run", "--json"])
        assert json.loads(capsys.readouterr().out) == {"command": "rebuild", "ok": True}
        main(["rebuild", "child", "-y", "--json"])
        assert json.loads(capsys.readouterr().out) == {"command": "rebuild", "ok": True}

        (wt_child / "c1.txt").write_text("1")
        repo.git("add", "c1.txt", cwd=wt_child)
        repo.git("commit", "-m", "c1", cwd=wt_child)
        c1 = repo.git("rev-parse", "HEAD", cwd=wt_child)
        (wt_child / "c2.txt").write_text("2")
        repo.git("add", "c2.txt", cwd=wt_child)
        repo.git("commit", "-m", "c2", cwd=wt_child)
        c2 = repo.git("rev-parse", "HEAD", cwd=wt_child)
        (wt_child / "c3.txt").write_text("3")
        repo.git("add", "c3.txt", cwd=wt_child)
        repo.git("commit", "-m", "c3", cwd=wt_child)

        monkeypatch.chdir(wt_child)
        main(["split-parent", "--after", c1, "--name", "child-base", "--no-worktree", "--json"])
        assert json.loads(capsys.readouterr().out) == {"command": "split-parent", "ok": True}

        main(["split-child", "--after", c2, "--name", "child-top", "--no-worktree", "-y", "--json"])
        assert json.loads(capsys.readouterr().out) == {"command": "split-child", "ok": True}

        main(["detach", "--dry-run", "--json"])
        assert json.loads(capsys.readouterr().out) == {"command": "detach", "ok": True}
        main(["detach", "-y", "--json"])
        assert json.loads(capsys.readouterr().out) == {"command": "detach", "ok": True}

        main(["attach", "child-base", "--json"])
        assert json.loads(capsys.readouterr().out) == {"command": "attach", "ok": True}

        main(["install", "skills", "--dir", str(tmp_path / "skills"), "--json"])
        assert json.loads(capsys.readouterr().out) == {"command": "install", "ok": True}


class TestUsageJsonEnvelope:
    @pytest.mark.parametrize(
        ("argv", "expected_cmd"),
        [
            (["propagate", "--nope", "--json"], "propagate"),
            (["propagate", "--no-descendants", "--json"], "propagate"),
            (["continue", "--allow-stale-fork", "--json"], "continue"),
            (["rebase", "--json"], "rebase"),
            (["completions", "fish", "--json"], "completions"),
            (["split-parent", "--worktree", "x", "--no-worktree", "--json"], "split-parent"),
            (["split-child", "--worktree", "x", "--no-worktree", "--json"], "split-child"),
            (["--json", "--nope"], "tree"),
        ],
    )
    def test_argparse_errors_emit_json_envelope_under_json(
        self, argv: list[str], expected_cmd: str, capsys
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert "usage:" in captured.err
        env = json.loads(captured.out)
        assert env["command"] == expected_cmd
        assert env["ok"] is False
        assert env["error"]["kind"] == "usage"
        assert env["error"]["code"] == 2
        assert captured.err.endswith(f": error: {env['error']['message']}\n")
        if "--nope" in argv:
            assert env["error"]["message"] == "unrecognized arguments: --nope"

    def test_human_argparse_error_leaves_stdout_empty(self, capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["propagate", "--nope"])
        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "usage:" in captured.err
        assert "unrecognized arguments: --nope" in captured.err

    @pytest.mark.parametrize(
        ("argv", "marker"),
        [
            (["--json", "-h"], "usage: git-tree"),
            (["rebase", "--json", "--help"], "usage: git-tree rebase"),
            (["--json", "--version"], "git-tree "),
        ],
    )
    def test_help_and_version_stay_plain_text_under_json(
        self, argv: list[str], marker: str, capsys
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 0
        captured = capsys.readouterr()
        assert marker in captured.out
        assert captured.err == ""


class TestExitCodeClassification:
    def test_attach_self_parent_exits_4(self, repo: RepoHelper, capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["attach", "main", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["code"] == 4

    def test_rebase_cycle_exits_4(self, repo: RepoHelper, capsys) -> None:
        repo.branch("child", parent="main")
        repo.branch("grandchild", parent="child")
        with pytest.raises(SystemExit) as exc:
            main(["rebase", "grandchild", "child", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["code"] == 4

    def test_attach_disjoint_history_exits_4(self, repo: RepoHelper, capsys) -> None:
        repo.git("checkout", "--orphan", "lonely")
        (repo.work / "lonely.txt").write_text("lonely")
        repo.git("add", "lonely.txt")
        repo.git("commit", "-m", "lonely")
        repo.checkout("main")
        with pytest.raises(SystemExit) as exc:
            main(["attach", "main", "lonely", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["code"] == 4

    def test_push_missing_root_remote_exits_4(self, repo: RepoHelper, capsys, tmp_path) -> None:
        repo.branch("child", parent="main")
        repo.worktree("child", str(tmp_path / "wt-child"))
        repo.git("config", "--unset", "branch.main.remote")
        with pytest.raises(SystemExit) as exc:
            main(["push", "child", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["code"] == 4

    def test_split_too_few_commits_exits_4(self, repo: RepoHelper, capsys) -> None:
        repo.branch("child", parent="main")
        repo.checkout("child")
        with pytest.raises(SystemExit) as exc:
            main(["split-parent", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["code"] == 4

    def test_split_invalid_after_exits_4(self, repo: RepoHelper, capsys) -> None:
        repo.branch("child", parent="main")
        repo.checkout("child")
        repo.commit("c1.txt", "1", "c1")
        repo.commit("c2.txt", "2", "c2")
        with pytest.raises(SystemExit) as exc:
            main(["split-parent", "--after", "no-such-commit", "--name", "c-base", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["code"] == 4

    def test_remove_current_branch_exits_4(self, repo: RepoHelper, capsys) -> None:
        repo.branch("child", parent="main")
        repo.checkout("child")
        with pytest.raises(SystemExit) as exc:
            main(["remove", "child", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["code"] == 4

    def test_detached_head_exits_4(self, repo: RepoHelper, capsys) -> None:
        repo.git("checkout", "--detach")
        with pytest.raises(SystemExit) as exc:
            main(["attach", "main", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["code"] == 4

    def test_disjoint_history_refused_before_propagate_mutation(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        repo.branch("clean", parent="main")
        wt_clean = repo.worktree("clean", str(tmp_path / "wt-clean"))
        (wt_clean / "c.txt").write_text("c")
        repo.git("add", "c.txt", cwd=wt_clean)
        repo.git("commit", "-m", "clean commit", cwd=wt_clean)
        clean_before = repo.git("rev-parse", "clean")

        repo.git("checkout", "--orphan", "lonely")
        (repo.work / "lonely.txt").write_text("lonely")
        repo.git("add", "lonely.txt")
        repo.git("commit", "-m", "lonely")
        repo.checkout("main")
        repo.git("config", "branch.lonely.tree-parent-branch", "main")
        repo.worktree("lonely", str(tmp_path / "wt-lonely"))
        repo.commit("m2.txt", "m2", "advance main")

        with pytest.raises(SystemExit) as exc:
            main(["propagate", "main", "-y", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["branches"] == ["lonely"]
        assert repo.git("rev-parse", "clean") == clean_before

    def test_disjoint_history_refused_before_rebase_mutation(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        repo.git("checkout", "--orphan", "lonely")
        (repo.work / "lonely.txt").write_text("lonely")
        repo.git("add", "lonely.txt")
        repo.git("commit", "-m", "lonely")
        repo.checkout("main")
        repo.git("branch", "target")
        repo.git("config", "branch.lonely.tree-parent-branch", "main")
        repo.worktree("lonely", str(tmp_path / "wt-lonely"))

        with pytest.raises(SystemExit) as exc:
            main(["rebase", "target", "lonely", "-y", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert repo.git("config", "branch.lonely.tree-parent-branch") == "main"

    def test_disjoint_history_refused_before_push(self, repo: RepoHelper, capsys, tmp_path) -> None:
        repo.git("checkout", "--orphan", "lonely")
        (repo.work / "lonely.txt").write_text("lonely")
        repo.git("add", "lonely.txt")
        repo.git("commit", "-m", "lonely")
        repo.checkout("main")
        repo.git("config", "branch.lonely.tree-parent-branch", "main")
        repo.worktree("lonely", str(tmp_path / "wt-lonely"))

        with pytest.raises(SystemExit) as exc:
            main(["push", "main", "-y", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["branches"] == ["lonely"]

    @pytest.mark.parametrize(
        "argv",
        [
            ["push", "main", "--json"],
            ["propagate", "main", "--json"],
            ["continue", "main", "--json"],
            ["rebase", "main", "main", "--json"],
            ["branch", "/tmp/unused", "new-b", "--parent", "main", "--json"],
            ["attach", "main", "--json"],
        ],
    )
    def test_malformed_git_config_exits_1_without_missing_branch_lie(
        self, repo: RepoHelper, argv: list[str], capsys
    ) -> None:
        cfg = repo.work / ".git" / "config"
        cfg.write_text(cfg.read_text() + "\n[broken\n")

        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 1
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "error"
        assert env["error"]["code"] == 1
        assert "No such branch" not in env["error"]["message"]

    def test_unexpected_git_failure_exits_1(self, repo: RepoHelper, capsys, tmp_path) -> None:
        bad_path = tmp_path / "file-not-dir"
        bad_path.write_text("occupied")
        with pytest.raises(SystemExit) as exc:
            main(["branch", str(bad_path), "new-child", "--json"])
        assert exc.value.code == 1
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "error"
        assert env["error"]["code"] == 1

    def _child_with_replaced_unrelated_parent(self, repo: RepoHelper, tmp_path):
        repo.branch("parent", parent="main")
        repo.branch("child", parent="parent")
        wt_child = repo.worktree("child", str(tmp_path / "wt-child"))
        (wt_child / "c1.txt").write_text("c1")
        repo.git("add", "c1.txt", cwd=wt_child)
        repo.git("commit", "-m", "c1", cwd=wt_child)
        c1 = repo.git("rev-parse", "child")
        (wt_child / "c2.txt").write_text("c2")
        repo.git("add", "c2.txt", cwd=wt_child)
        repo.git("commit", "-m", "c2", cwd=wt_child)

        repo.git("checkout", "--orphan", "unrelated")
        (repo.work / "u.txt").write_text("u")
        repo.git("add", "u.txt")
        repo.git("commit", "-m", "unrelated root")
        unrelated_sha = repo.git("rev-parse", "unrelated")
        repo.checkout("main")
        repo.git("branch", "-f", "parent", unrelated_sha)
        repo.git("branch", "-D", "unrelated")
        assert repo.git("config", "branch.child.tree-fork-commit")
        return wt_child, c1

    def test_disjoint_history_with_recorded_fork_refused_in_propagate(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        self._child_with_replaced_unrelated_parent(repo, tmp_path)
        child_before = repo.git("rev-parse", "child")

        with pytest.raises(SystemExit) as exc:
            main(["propagate", "parent", "-y", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["branches"] == ["child"]
        assert repo.git("rev-parse", "child") == child_before

    def test_disjoint_history_with_recorded_fork_refused_in_rebase(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        self._child_with_replaced_unrelated_parent(repo, tmp_path)
        child_before = repo.git("rev-parse", "child")

        with pytest.raises(SystemExit) as exc:
            main(["rebase", "main", "child", "-y", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert repo.git("rev-parse", "child") == child_before
        assert repo.git("config", "branch.child.tree-parent-branch") == "parent"

    def test_disjoint_history_with_recorded_fork_refused_in_split(
        self, repo: RepoHelper, monkeypatch, capsys, tmp_path
    ) -> None:
        wt_child, c1 = self._child_with_replaced_unrelated_parent(repo, tmp_path)
        child_before = repo.git("rev-parse", "child")
        monkeypatch.chdir(wt_child)

        with pytest.raises(SystemExit) as exc:
            main(["split-parent", "--after", c1, "--name", "mid", "--no-worktree", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"
        assert repo.git("rev-parse", "child") == child_before
        assert repo.git("rev-parse", "--verify", "refs/heads/mid", check=False) == ""

    @pytest.mark.parametrize("rev", ["HEAD^{tree}", "HEAD@{999}"])
    def test_split_after_invalid_commit_specs_exit_4(
        self, repo: RepoHelper, rev: str, capsys
    ) -> None:
        repo.branch("child", parent="main")
        repo.checkout("child")
        repo.commit("c1.txt", "1", "c1")
        repo.commit("c2.txt", "2", "c2")

        with pytest.raises(SystemExit) as exc:
            main(["split-parent", "--after", rev, "--name", "mid", "--no-worktree", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"

    @pytest.mark.parametrize("rev", ["HEAD^{tree}", "HEAD@{999}"])
    def test_attach_fork_invalid_commit_specs_exit_4(
        self, repo: RepoHelper, rev: str, capsys
    ) -> None:
        repo.git("checkout", "-b", "child")
        repo.commit("c1.txt", "1", "c1")

        with pytest.raises(SystemExit) as exc:
            main(["attach", "main", "--fork", rev, "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"

    def test_branch_creation_succeeds_under_git_trace(
        self, repo: RepoHelper, monkeypatch, capsys, tmp_path
    ) -> None:
        monkeypatch.setenv("GIT_TRACE", "1")
        wt = tmp_path / "wt-traced"

        main(["branch", str(wt), "traced", "--json"])
        env = json.loads(capsys.readouterr().out)
        assert env["ok"] is True
        assert wt.is_dir()
        assert repo.git("config", "branch.traced.tree-parent-branch") == "main"

    def test_split_deleted_parent_without_recorded_fork_exits_4(
        self, repo: RepoHelper, capsys
    ) -> None:
        repo.git("checkout", "-b", "child")
        repo.commit("c1.txt", "1", "c1")
        repo.commit("c2.txt", "2", "c2")
        repo.git("config", "branch.child.tree-parent-branch", "deleted-parent")

        with pytest.raises(SystemExit) as exc:
            main(["split-parent", "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["error"]["kind"] == "precondition"


class TestConfigFailures:
    @pytest.mark.parametrize(
        "args",
        [
            ["detach", "a", "-y"],
            ["remove", "a", "-y"],
            ["split-child", "--after", "HEAD~1", "--no-worktree", "--name", "tip", "-y"],
            ["split-parent", "--after", "HEAD~1", "--no-worktree", "--name", "base"],
            ["branch", "../wt-tip", "tip"],
            ["attach", "alt", "a"],
            ["rebase", "alt", "a", "-y"],
            ["propagate", "main", "-y"],
        ],
        ids=lambda args: args[0],
    )
    def test_locked_config(self, repo: RepoHelper, capsys, monkeypatch, args) -> None:
        monkeypatch.setenv("LC_ALL", "C")
        repo.branch("a", parent="main")
        worktree = repo.worktree("a")
        repo.commit("advance")
        repo.branch("alt")
        lock = repo.work / ".git" / "config.lock"
        lock.write_text("occupied")

        self.assert_unchanged(repo, capsys, args, "could not lock config file")

        assert lock.read_text() == "occupied"
        assert (repo.work / "advance").read_text() == "advance"
        assert (worktree / "init.txt").read_text() == "init"
        for cwd in (repo.work, worktree):
            assert repo.git("status", "--porcelain", cwd=cwd) == ""

    @pytest.mark.parametrize("local_edge", [True, False])
    def test_remove_refuses_parent_from_included_config(
        self, repo: RepoHelper, capsys, local_edge
    ) -> None:
        repo.branch("a", parent="main" if local_edge else None)
        worktree = repo.worktree("a")
        repo.git("config", "--file", ".git/edges", "branch.a.tree-parent-branch", "main")
        repo.git("config", "include.path", "edges")

        self.assert_unchanged(repo, capsys, ["remove", "a", "-y"], "branch.a.tree-parent-branch")

        assert repo.git("config", "branch.a.tree-parent-branch") == "main"
        assert (worktree / "init.txt").read_text() == "init"

    def test_duplicate_fork_undoes_earlier_unsets_before_removal(
        self, repo: RepoHelper, capsys
    ) -> None:
        repo.branch("a", parent="main")
        repo.git("config", "--add", "branch.a.tree-fork-commit", repo.head)
        repo.branch("child", parent="a")
        child = repo.worktree("child")

        self.assert_unchanged(repo, capsys, ["remove", "a", "-y"], "branch.a.tree-fork-commit")

        assert (child / "init.txt").read_text() == "init"

    def test_split_reports_every_blocked_restore_and_keeps_reset_advice(
        self, repo: RepoHelper, capsys
    ) -> None:
        repo.commit("later")
        tip = repo.head
        repo.branch("child", parent="main")
        hook = repo.work / ".git" / "hooks" / "reference-transaction"
        hook.write_text(
            '#!/bin/sh\nif test "$1" = committed; then touch .git/config.lock .git/index.lock; fi\n'
        )
        hook.chmod(0o755)

        args = ["split-child", "--after", "HEAD~1", "--no-worktree", "--name", "tip"]
        with pytest.raises(SystemExit) as exc:
            main([*args, "-y", "--json"])

        assert exc.value.code == 1
        captured = capsys.readouterr()
        error = json.loads(captured.out)["error"]
        assert error["kind"] == "error"
        assert "To undo both" in error["message"]
        assert f"reset --hard --no-recurse-submodules {tip}" in error["message"]
        assert "branch -D tip" in error["message"]
        assert "git config branch.child.tree-parent-branch main" in captured.err
        assert "git config --unset branch.tip.tree-parent-branch" in captured.err
        assert "git config --unset branch.tip.tree-fork-commit" in captured.err

    @pytest.mark.parametrize("interrupt", [False, True])
    def test_conflict_keeps_new_parent_and_original_fork(
        self, repo: RepoHelper, capsys, monkeypatch, interrupt
    ) -> None:
        fork = repo.head
        repo.branch("a", parent="main")
        repo.checkout("a")
        repo.commit("init.txt", "child")
        repo.git("checkout", "-b", "alt", "main")
        repo.commit("init.txt", "target")
        worktree = repo.worktree("a")
        args = ["rebase", "alt", "a", "-y", "--json"]
        conflict_exit = _engine._conflict_exit
        lock = repo.work / ".git" / "config.lock"

        def stop_at_conflict(*args):
            if interrupt:
                raise KeyboardInterrupt
            with _config_changes() as config:
                config.set_parent("pending", "main")
                lock.touch()
                conflict_exit(*args)

        monkeypatch.setattr(_engine, "_conflict_exit", stop_at_conflict)
        if interrupt:
            with pytest.raises(KeyboardInterrupt):
                main(args)
        else:
            with pytest.raises(SystemExit) as exc:
                main(args)
            assert exc.value.code == 3
            captured = capsys.readouterr()
            error = json.loads(captured.out)["error"]
            assert error["kind"] == "conflict"
            assert error["conflicted_files"] == ["init.txt"]
            assert error["remedy"] == ["git", "tree", "continue", "a"]
            assert "Conflict while rebasing" in captured.err
            assert "git config --unset branch.pending.tree-parent-branch" in captured.err
            lock.unlink()
            repo.git("config", "--unset", "branch.pending.tree-parent-branch")

        assert _has_active_rebase(worktree)
        assert repo.git("config", "branch.a.tree-parent-branch") == "alt"
        assert repo.git("config", "branch.a.tree-fork-commit") == fork
        (worktree / "init.txt").write_text("resolved")
        repo.git("add", "init.txt", cwd=worktree)
        main(["continue", "a", "--json"])
        assert repo.git("rev-parse", "a^") == repo.head
        assert repo.git("config", "branch.a.tree-fork-commit") == repo.head

    def test_duplicate_fork_refuses_before_propagating(self, repo: RepoHelper, capsys) -> None:
        repo.branch("a", parent="main")
        repo.git("config", "--add", "branch.a.tree-fork-commit", repo.head)
        repo.worktree("a")
        repo.commit("advance")

        self.assert_unchanged(
            repo, capsys, ["propagate", "main", "-y"], "branch.a.tree-fork-commit"
        )

    def test_lock_after_replay_keeps_new_parent(self, repo: RepoHelper, capsys) -> None:
        repo.branch("a", parent="main")
        repo.checkout("a")
        repo.commit("own")
        repo.git("checkout", "-b", "alt", "main")
        repo.commit("target")
        repo.worktree("a")
        hook = repo.work / ".git" / "hooks" / "post-rewrite"
        hook.write_text('#!/bin/sh\ntouch "$(git rev-parse --git-common-dir)/config.lock"\n')
        hook.chmod(0o755)

        with pytest.raises(SystemExit) as exc:
            main(["rebase", "alt", "a", "-y", "--json"])

        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert f"git config branch.a.tree-fork-commit {repo.head}" in captured.err
        assert repo.git("rev-parse", "a^") == repo.head
        assert repo.git("config", "branch.a.tree-parent-branch") == "alt"

    def test_rebase_cannot_start(self, repo: RepoHelper, capsys) -> None:
        repo.branch("a", parent="main")
        repo.checkout("a")
        repo.commit("own")
        repo.checkout("main")
        worktree = repo.worktree("a")
        repo.git("checkout", "-b", "alt")
        repo.commit("other")
        lock = worktree / repo.git("rev-parse", "--git-path", "index.lock", cwd=worktree)
        lock.touch()

        self.assert_unchanged(repo, capsys, ["rebase", "alt", "a", "-y"], "index.lock")

        assert not _has_active_rebase(worktree)
        assert repo.git("status", "--porcelain", cwd=worktree) == ""
        assert (worktree / "own").read_text() == "own"

    def test_locked_config_preserves_paused_rebase(
        self, repo: RepoHelper, capsys, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setenv("LC_ALL", "C")
        worktree = stopped_rebase(repo, tmp_path)
        (repo.work / ".git" / "config.lock").touch()

        self.assert_unchanged(repo, capsys, ["continue", "A"], "could not lock config file")

        assert _has_active_rebase(worktree)

    @staticmethod
    def assert_unchanged(repo: RepoHelper, capsys, args: list[str], diagnostic: str) -> None:
        before = sorted(repo.git("config", "--local", "--list", "-z").split("\0"))
        refs = repo.git("show-ref")
        checkouts = repo.git("worktree", "list", "--porcelain")
        with pytest.raises(SystemExit) as exc:
            main([*args, "--json"])
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert diagnostic in captured.err
        obj = json.loads(captured.out)
        assert obj["command"] == args[0] and obj["ok"] is False
        assert obj["error"]["code"] == 1
        assert obj["error"]["kind"] == "error"
        assert obj["error"]["message"] in captured.err
        assert sorted(repo.git("config", "--local", "--list", "-z").split("\0")) == before
        assert repo.git("show-ref") == refs
        assert repo.git("worktree", "list", "--porcelain") == checkouts
