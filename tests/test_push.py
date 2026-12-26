from __future__ import annotations

import json
import os

import pytest

from git_tree._cmd_push import PushAction, PushFacts, PushPlanItem, cmd_push, plan_push
from git_tree._errors import TreeError
from git_tree.cli import main

from .conftest import RepoHelper, cli_args


def _ns(dry_run: bool = False, yes: bool = False, branch: str | None = None) -> object:
    return cli_args(dry_run=dry_run, yes=yes, branch=branch)


def _no_confirm(_message: str) -> bool:
    raise AssertionError("confirm should not be consulted with --yes")


def _add_remote(repo: RepoHelper, name: str, tmp_path) -> object:
    """Create a second bare remote and register it; returns its path."""
    path = tmp_path / f"{name}.git"
    path.mkdir()
    repo.git("init", "--bare", cwd=path)
    repo.git("remote", "add", name, str(path))
    return path


class TestPush:
    def test_push_on_non_tree_branch_refuses(self, repo: RepoHelper) -> None:
        # `git tree push` on a plain branch (e.g. main, which has branch.main.remote from
        # the clone) must refuse — never force-push it to the remote.
        before = repo.git("ls-remote", str(repo.origin), "refs/heads/main").split()[0]
        repo.commit("local.txt", "local", "local-only commit on main")  # diverge locally

        with pytest.raises(TreeError) as exc:
            cmd_push(_ns())

        assert "tree-branch" in exc.value.message
        after = repo.git("ls-remote", str(repo.origin), "refs/heads/main").split()[0]
        assert after == before  # origin/main untouched

    def test_push_preserves_undecodable_remote_path(self, repo: RepoHelper, tmp_path) -> None:
        remote = tmp_path / os.fsdecode(b"remote\xff")
        sibling = tmp_path / "remote\ufffd"
        for path in (remote, sibling):
            repo.git("init", "--bare", "-q", str(path))
        repo.git("config", "branch.main.remote", str(remote))
        repo.branch("b", parent="main")
        repo.worktree("b")

        cmd_push(_ns(branch="b", yes=True))

        assert repo.git("rev-parse", "refs/heads/b", cwd=remote) == repo.head
        assert not repo.git("for-each-ref", cwd=sibling)

    def test_same_named_tags_do_not_change_preview_or_push(self, repo: RepoHelper, capsys) -> None:
        base = repo.head
        repo.commit("parent")
        repo.branch("topic", parent="main")
        repo.worktree("topic")
        repo.git("tag", "topic", base)
        repo.git("tag", "origin/main")

        assert cmd_push(_ns(dry_run=True)) == {"branches": ["main", "topic"], "skipped": []}
        preview = capsys.readouterr().err
        assert "'main'  [1 ahead]" in preview
        assert "'topic'  [0 ahead]" in preview

        cmd_push(_ns(yes=True))
        assert repo.git("rev-parse", "refs/heads/topic", cwd=repo.origin) == repo.head
        assert not repo.git("tag", cwd=repo.origin)

    def test_legacy_root_resolves_remote_and_pushes_only_the_branch(self, repo: RepoHelper) -> None:
        repo.git("tag", "stable")
        repo.git("checkout", "-b", "stable")
        repo.commit("parent")
        repo.git("branch", "leaf", "HEAD")
        repo.worktree("leaf")
        repo.git("config", "branch.heads/stable.remote", "origin")
        repo.git("config", "branch.leaf.tree-parent-branch", "stable")

        with pytest.raises(TreeError, match="no remote configured"):
            cmd_push(_ns(dry_run=True))

        repo.git("config", "branch.leaf.tree-parent-branch", "heads/stable")

        assert cmd_push(_ns(yes=True)) == {"branches": ["stable", "leaf"], "skipped": []}
        assert repo.git("rev-parse", "refs/heads/stable", cwd=repo.origin) == repo.head
        assert not repo.git("tag", cwd=repo.origin)

    def test_yes_skips_confirmation(self, repo: RepoHelper, monkeypatch, tmp_path) -> None:
        repo.branch("b", parent="main")
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "b1.txt").write_text("b1")
        repo.git("add", "b1.txt", cwd=wt_b)
        repo.git("commit", "-m", "b commit", cwd=wt_b)
        monkeypatch.chdir(wt_b)

        monkeypatch.setattr("builtins.input", _no_confirm)
        cmd_push(_ns(yes=True))

        assert "refs/heads/b" in repo.git("ls-remote", "--heads", str(repo.origin))

    def test_pushes_current_and_descendants(self, repo: RepoHelper, monkeypatch, tmp_path) -> None:
        repo.branch("b", parent="main")
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "b1.txt").write_text("b1")
        repo.git("add", "b1.txt", cwd=wt_b)
        repo.git("commit", "-m", "b commit", cwd=wt_b)
        # Create c AFTER b's commit so c's fork point includes b's tip
        repo.git("branch", "c", cwd=wt_b)
        repo.set_parent("c", "b")
        wt_c = repo.worktree("c", str(tmp_path / "wt-c"))
        (wt_c / "c1.txt").write_text("c1")
        repo.git("add", "c1.txt", cwd=wt_c)
        repo.git("commit", "-m", "c commit", cwd=wt_c)

        monkeypatch.chdir(wt_b)
        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_push(_ns())

        remote_branches = repo.git("ls-remote", "--heads", str(repo.origin))
        assert "refs/heads/b" in remote_branches
        assert "refs/heads/c" in remote_branches

    def test_echoes_command_and_reprints_git_output(
        self, repo: RepoHelper, monkeypatch, capsys, tmp_path
    ) -> None:
        # The invoked push command is echoed and git's own output is shown, not swallowed.
        repo.branch("feature", parent="main")
        wt = repo.worktree("feature", str(tmp_path / "wt-feature"))
        (wt / "f1.txt").write_text("f1")
        repo.git("add", "f1.txt", cwd=wt)
        repo.git("commit", "-m", "feature commit", cwd=wt)

        monkeypatch.chdir(wt)
        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_push(_ns())

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "+ git push --force-with-lease -u origin refs/heads/feature" in captured.err
        # git prints the ref update on stderr; it must reach the user, not be swallowed.
        assert "feature -> feature" in captured.err

    def test_unpushed_root_reports_new(
        self, repo: RepoHelper, monkeypatch, capsys, tmp_path
    ) -> None:
        # A never-pushed root (no tree-parent) has no baseline for an ahead count, so it
        # shows as "(new)" rather than a misleading "0 ahead". A never-pushed non-root
        # still reports its commits since its fork. The push succeeds either way.
        repo.git("branch", "base")  # root: has a tree-child below but no tree-parent
        repo.git("config", "branch.base.remote", "origin")  # tree remote lives on the root
        repo.branch("child", parent="base")
        wt = repo.worktree("child", str(tmp_path / "wt-child"))
        (wt / "c1.txt").write_text("c1")
        repo.git("add", "c1.txt", cwd=wt)
        repo.git("commit", "-m", "child commit", cwd=wt)

        repo.checkout("base")
        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_push(_ns())

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "'base'  (new)" in captured.err
        assert "'child'  [1 ahead]" in captured.err
        remote = repo.git("ls-remote", "--heads", str(repo.origin))
        assert "refs/heads/base" in remote

    def test_uses_root_remote_for_all_branches(
        self, repo: RepoHelper, monkeypatch, tmp_path
    ) -> None:
        # The tree root's remote wins over a child's own remote config, and pushing from a
        # mid-tree branch still anchors on the absolute tree root's remote even though the
        # root itself isn't in the push set. Tree: main(upstream) <- a <- b, pushed from b.
        upstream = _add_remote(repo, "upstream", tmp_path)
        repo.git("config", "branch.main.remote", "upstream")  # root -> upstream

        repo.branch("a", parent="main")
        repo.branch("b", parent="a")
        repo.git("config", "branch.b.remote", "origin")  # child disagrees; ignored
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "b1.txt").write_text("b1")
        repo.git("add", "b1.txt", cwd=wt_b)
        repo.git("commit", "-m", "b commit", cwd=wt_b)

        monkeypatch.chdir(wt_b)
        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_push(_ns())

        assert "refs/heads/b" in repo.git("ls-remote", "--heads", str(upstream))
        assert "refs/heads/b" not in repo.git("ls-remote", "--heads", str(repo.origin))

    def test_errors_when_root_remote_unset(self, repo: RepoHelper) -> None:
        repo.git("config", "--unset", "branch.main.remote")
        repo.branch("child", parent="main")
        repo.checkout("child")

        with pytest.raises(TreeError) as exc:
            cmd_push(_ns())

        assert "Root tree-branch 'main' has no remote configured" in exc.value.message

    def test_confirmation_prints_remote(
        self, repo: RepoHelper, capsys, tmp_path, monkeypatch
    ) -> None:
        repo.branch("feature", parent="main")
        wt = repo.worktree("feature", str(tmp_path / "wt-feature"))
        (wt / "f1.txt").write_text("f1")
        repo.git("add", "f1.txt", cwd=wt)
        repo.git("commit", "-m", "feature commit", cwd=wt)

        monkeypatch.chdir(wt)
        cmd_push(_ns(dry_run=True))  # dry-run: prints the preview, no actual push

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Pushing to origin (--force-with-lease):" in captured.err
        remote_branches = repo.git("ls-remote", "--heads", str(repo.origin))
        assert "refs/heads/feature" not in remote_branches  # dry-run pushed nothing

    def test_uses_force_with_lease(self, repo: RepoHelper, monkeypatch, tmp_path) -> None:
        repo.branch("feature", parent="main")
        wt = repo.worktree("feature", str(tmp_path / "wt-feature"))
        (wt / "f1.txt").write_text("f1")
        repo.git("add", "f1.txt", cwd=wt)
        repo.git("commit", "-m", "first", cwd=wt)
        repo.push("feature")

        (wt / "f2.txt").write_text("f2")
        repo.git("add", "f2.txt", cwd=wt)
        repo.git("commit", "-m", "second (will force)", cwd=wt)

        monkeypatch.chdir(wt)
        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_push(_ns())

        remote_log = repo.git("log", "--oneline", "origin/feature")
        assert "second (will force)" in remote_log

    def test_failed_push_skips_descendants(
        self, repo: RepoHelper, monkeypatch, capsys, tmp_path
    ) -> None:
        repo.git("branch", "a", "main")
        repo.set_parent("a", "main")
        wt_a = repo.worktree("a", str(tmp_path / "wt-a"))
        (wt_a / "a1.txt").write_text("a1")
        repo.git("add", "a1.txt", cwd=wt_a)
        repo.git("commit", "-m", "a commit", cwd=wt_a)
        repo.git("branch", "b", "a")
        repo.set_parent("b", "a")
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "b1.txt").write_text("b1")
        repo.git("add", "b1.txt", cwd=wt_b)
        repo.git("commit", "-m", "b commit", cwd=wt_b)

        # Server-side hook rejects pushes to `a` only.
        hook = repo.origin / "hooks" / "pre-receive"
        hook.write_text(
            "#!/bin/sh\nwhile read old new ref; do\n"
            '  [ "$ref" = "refs/heads/a" ] && exit 1\ndone\nexit 0\n'
        )
        hook.chmod(0o755)

        monkeypatch.chdir(wt_a)
        monkeypatch.setattr("builtins.input", lambda _: "y")
        with pytest.raises(TreeError) as exc:
            cmd_push(_ns())
        assert exc.value.code != 0  # a failed push must not exit 0
        assert exc.value.branches == ["a"]  # only the branch that actually failed

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "'a': FAILED" in captured.err
        assert "skipped" in captured.err  # b not pushed because its base (a) failed
        # The failing push is echoed and git's rejection reason is shown, not swallowed.
        assert "+ git push --force-with-lease -u origin refs/heads/a" in captured.err
        assert "remote rejected" in captured.err

        remote = repo.git("ls-remote", "--heads", str(repo.origin))
        assert "refs/heads/a" not in remote
        assert "refs/heads/b" not in remote

    def test_stale_branch_descendant_not_pushed(
        self, repo: RepoHelper, monkeypatch, capsys, tmp_path
    ) -> None:
        # main -> a -> b -> c; make `b` stale, so its descendant `c` is skipped.
        repo.git("branch", "a", "main")
        repo.set_parent("a", "main")
        wt_a = repo.worktree("a", str(tmp_path / "wt-a"))
        (wt_a / "a1.txt").write_text("a1")
        repo.git("add", "a1.txt", cwd=wt_a)
        repo.git("commit", "-m", "a commit", cwd=wt_a)
        repo.git("branch", "b", "a")
        repo.set_parent("b", "a")
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "b1.txt").write_text("b1")
        repo.git("add", "b1.txt", cwd=wt_b)
        repo.git("commit", "-m", "b commit", cwd=wt_b)
        repo.git("branch", "c", "b")
        repo.set_parent("c", "b")
        wt_c = repo.worktree("c", str(tmp_path / "wt-c"))
        (wt_c / "c1.txt").write_text("c1")
        repo.git("add", "c1.txt", cwd=wt_c)
        repo.git("commit", "-m", "c commit", cwd=wt_c)

        # Advance `a` past `b`'s fork so `b` is stale relative to `a`.
        (wt_a / "a2.txt").write_text("a2")
        repo.git("add", "a2.txt", cwd=wt_a)
        repo.git("commit", "-m", "advance a past b fork", cwd=wt_a)

        monkeypatch.chdir(wt_a)
        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_push(_ns())

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "stale" in captured.err.lower()  # b
        assert "skipped" in captured.err  # c: base (b) is stale, not on remote

        remote = repo.git("ls-remote", "--heads", str(repo.origin))
        assert "refs/heads/a" in remote  # a (top) still pushes
        assert "refs/heads/b" not in remote
        assert "refs/heads/c" not in remote

    def test_stale_branch_with_missing_remote_object_still_pushes_sibling(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        repo.branch("stale-b", parent="main")
        wt_b = repo.worktree("stale-b", str(tmp_path / "wt-stale-b"))
        (wt_b / "b1.txt").write_text("b1")
        repo.git("add", "b1.txt", cwd=wt_b)
        repo.git("commit", "-m", "stale-b commit", cwd=wt_b)
        repo.push("stale-b")

        repo.commit("m2.txt", "m2", "advance main past stale-b")

        repo.branch("healthy", parent="main")
        wt_h = repo.worktree("healthy", str(tmp_path / "wt-healthy"))
        (wt_h / "h1.txt").write_text("h1")
        repo.git("add", "h1.txt", cwd=wt_h)
        repo.git("commit", "-m", "healthy commit", cwd=wt_h)

        missing_oid = "1" * 40
        ref_file = repo.work / ".git" / "refs" / "remotes" / "origin" / "stale-b"
        ref_file.write_text(f"{missing_oid}\n")
        assert repo.git("rev-parse", "--verify", "refs/remotes/origin/stale-b") == missing_oid

        expected = {
            "command": "push",
            "ok": True,
            "branches": ["main", "healthy"],
            "skipped": [{"branch": "stale-b", "reason": "stale"}],
        }
        main(["push", "--dry-run", "--json"])
        assert json.loads(capsys.readouterr().out) == expected

        main(["push", "-y", "--json"])
        assert json.loads(capsys.readouterr().out) == expected
        remote = repo.git("ls-remote", "--heads", str(repo.origin))
        assert "refs/heads/healthy" in remote

    def test_force_with_lease_blocks_clobber(self, repo: RepoHelper, monkeypatch, tmp_path) -> None:
        """A teammate commit on origin must not be clobbered: we intentionally do
        not fetch, so the lease rejects the force-push."""
        repo.branch("feature", parent="main")
        wt = repo.worktree("feature", str(tmp_path / "wt-feature"))
        (wt / "f1.txt").write_text("f1")
        repo.git("add", "f1.txt", cwd=wt)
        repo.git("commit", "-m", "first", cwd=wt)
        repo.push("feature")

        # Teammate advances origin/feature out-of-band.
        clone2 = tmp_path / "clone2"
        repo.git("clone", str(repo.origin), str(clone2), cwd=tmp_path)
        repo.git("config", "user.email", "t@t.com", cwd=clone2)
        repo.git("config", "user.name", "t", cwd=clone2)
        repo.git("checkout", "feature", cwd=clone2)
        (clone2 / "team.txt").write_text("team")
        repo.git("add", "team.txt", cwd=clone2)
        repo.git("commit", "-m", "teammate commit", cwd=clone2)
        repo.git("push", "origin", "feature", cwd=clone2)
        teammate_sha = repo.git("rev-parse", "feature", cwd=clone2)

        # Local diverges (does not contain the teammate commit).
        (wt / "f2.txt").write_text("f2")
        repo.git("add", "f2.txt", cwd=wt)
        repo.git("commit", "-m", "local second", cwd=wt)

        monkeypatch.chdir(wt)
        monkeypatch.setattr("builtins.input", lambda _: "y")
        with pytest.raises(TreeError) as exc:
            cmd_push(_ns())
        assert exc.value.kind == "lease_rejected"  # the lease caught the clobber

        # The teammate commit must still be on origin (no clobber).
        remote_sha = repo.git("ls-remote", str(repo.origin), "refs/heads/feature").split()[0]
        assert remote_sha == teammate_sha

    def test_lease_rejected_surfaces_in_json_envelope(
        self, repo: RepoHelper, monkeypatch, capsys, tmp_path
    ) -> None:
        """The lease rejection reaches the --json error envelope as error.kind ==
        'lease_rejected' (not just the raw TreeError), so an agent can branch on it."""
        repo.branch("feature", parent="main")
        wt = repo.worktree("feature", str(tmp_path / "wt-feature"))
        (wt / "f1.txt").write_text("f1")
        repo.git("add", "f1.txt", cwd=wt)
        repo.git("commit", "-m", "first", cwd=wt)
        repo.push("feature")

        clone2 = tmp_path / "clone2"
        repo.git("clone", str(repo.origin), str(clone2), cwd=tmp_path)
        repo.git("config", "user.email", "t@t.com", cwd=clone2)
        repo.git("config", "user.name", "t", cwd=clone2)
        repo.git("checkout", "feature", cwd=clone2)
        (clone2 / "team.txt").write_text("team")
        repo.git("add", "team.txt", cwd=clone2)
        repo.git("commit", "-m", "teammate commit", cwd=clone2)
        repo.git("push", "origin", "feature", cwd=clone2)

        (wt / "f2.txt").write_text("f2")
        repo.git("add", "f2.txt", cwd=wt)
        repo.git("commit", "-m", "local second", cwd=wt)

        monkeypatch.chdir(wt)
        with pytest.raises(SystemExit) as exc:
            main(["push", "--json", "-y"])
        assert exc.value.code == 4

        captured = capsys.readouterr()
        env = json.loads(captured.out)
        assert env["ok"] is False
        err = env["error"]
        assert err["kind"] == "lease_rejected"
        assert err["code"] == 4
        assert "feature" in err["branches"]
        assert "remedy" not in err
        msg = err["message"]
        assert msg.startswith("Push failed for 'feature'")
        assert "git tree propagate" not in msg
        assert "Fetch and inspect" in msg and "Reconcile" in msg
        assert "advances the lease" in msg
        assert captured.err.endswith(f"error: {msg}\n")

        peer = repo.git("rev-parse", "HEAD", cwd=clone2)
        repo.git("fetch", "origin")
        assert repo.git("rev-parse", "origin/feature") == peer
        repo.git("rebase", "origin/feature", cwd=wt)
        main(["push", "--json", "-y"])
        assert json.loads(capsys.readouterr().out)["ok"] is True
        assert repo.git("rev-parse", "feature^", cwd=repo.origin) == peer


class TestPushBranchArgument:
    def _stack(self, repo: RepoHelper, tmp_path) -> None:
        """main <- b <- c, plus a sibling d that must stay out of any push of b."""
        repo.branch("b", parent="main")
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "b1.txt").write_text("b1")
        repo.git("add", "b1.txt", cwd=wt_b)
        repo.git("commit", "-m", "b commit", cwd=wt_b)
        repo.git("branch", "c", cwd=wt_b)  # after b's commit, so c forks from b's tip
        repo.set_parent("c", "b")
        wt_c = repo.worktree("c", str(tmp_path / "wt-c"))
        (wt_c / "c1.txt").write_text("c1")
        repo.git("add", "c1.txt", cwd=wt_c)
        repo.git("commit", "-m", "c commit", cwd=wt_c)
        repo.branch("d", parent="main")

    def test_named_branch_pushes_its_own_subtree(
        self, repo: RepoHelper, monkeypatch, tmp_path
    ) -> None:
        self._stack(repo, tmp_path)
        monkeypatch.setattr("builtins.input", lambda _: "y")

        cmd_push(_ns(branch="b"))  # from the root worktree, still on main

        remote_branches = repo.git("ls-remote", "--heads", str(repo.origin))
        assert "refs/heads/b" in remote_branches
        assert "refs/heads/c" in remote_branches
        assert "refs/heads/d" not in remote_branches  # sibling, not downstream of b

    def test_named_branch_ignores_a_non_tree_current_branch(
        self, repo: RepoHelper, monkeypatch, tmp_path
    ) -> None:
        # The tree-membership check must follow the branch that was named, not the one we
        # happen to be standing on — otherwise naming a branch would be refusable from here.
        self._stack(repo, tmp_path)
        repo.git("checkout", "-b", "solo")  # plain branch, no tree config

        monkeypatch.setattr("builtins.input", lambda _: "y")
        cmd_push(_ns(branch="b"))

        assert "refs/heads/b" in repo.git("ls-remote", "--heads", str(repo.origin))

    def test_nonexistent_named_branch_reports_the_typo(self, repo: RepoHelper, tmp_path) -> None:
        self._stack(repo, tmp_path)
        before = repo.git("ls-remote", "--heads", str(repo.origin))

        with pytest.raises(TreeError) as exc:
            cmd_push(_ns(branch="nope", yes=True))

        assert exc.value.message == "No such branch: 'nope'."
        assert exc.value.code == 4
        assert repo.git("ls-remote", "--heads", str(repo.origin)) == before

    def test_named_non_tree_branch_refuses(self, repo: RepoHelper, tmp_path) -> None:
        self._stack(repo, tmp_path)
        repo.git("branch", "solo")  # exists, but never registered in the tree

        with pytest.raises(TreeError) as exc:
            cmd_push(_ns(branch="solo", yes=True))

        assert exc.value.message == "Branch 'solo' is not a tree-branch."
        assert exc.value.code == 5
        assert "refs/heads/solo" not in repo.git("ls-remote", "--heads", str(repo.origin))


class TestPlanPush:
    def test_unpushed_root_is_new_and_children_push_with_counts(self) -> None:
        plan = plan_push(
            [
                PushFacts(branch="base", has_remote_ref=False, ahead=None),
                PushFacts(
                    branch="child",
                    parent="base",
                    parent_tip="aaa",
                    merge_base="aaa",
                    has_remote_ref=False,
                    ahead=2,
                ),
            ]
        )

        assert plan == [
            PushPlanItem("base", PushAction.NEW, ahead=None),
            PushPlanItem("child", PushAction.PUSH, ahead=2),
        ]

    def test_pushed_root_reports_push_with_ahead_count(self) -> None:
        plan = plan_push([PushFacts(branch="main", has_remote_ref=True, ahead=0)])
        assert plan == [PushPlanItem("main", PushAction.PUSH, ahead=0)]

    def test_starting_branch_ignores_out_of_scope_parent_staleness(self) -> None:
        plan = plan_push(
            [
                PushFacts(
                    branch="a",
                    parent="main",
                    parent_tip="new_main",
                    merge_base="old_main",
                    has_remote_ref=False,
                    ahead=3,
                ),
                PushFacts(
                    branch="b",
                    parent="a",
                    parent_tip="a_tip",
                    merge_base="a_tip",
                    has_remote_ref=True,
                    ahead=1,
                ),
            ]
        )

        assert plan == [
            PushPlanItem("a", PushAction.PUSH, ahead=3),
            PushPlanItem("b", PushAction.PUSH, ahead=1),
        ]

    def test_stale_middle_branch_blocks_descendants_not_siblings(self) -> None:
        plan = plan_push(
            [
                PushFacts(branch="main", has_remote_ref=True, ahead=1),
                PushFacts(
                    branch="a",
                    parent="main",
                    parent_tip="m1",
                    merge_base="m1",
                    has_remote_ref=True,
                    ahead=2,
                ),
                PushFacts(
                    branch="b",
                    parent="a",
                    parent_tip="a2",
                    merge_base="a1",
                    has_remote_ref=False,
                    ahead=1,
                ),
                PushFacts(
                    branch="sibling",
                    parent="a",
                    parent_tip="a2",
                    merge_base="a2",
                    has_remote_ref=False,
                    ahead=4,
                ),
                PushFacts(
                    branch="c",
                    parent="b",
                    parent_tip="b1",
                    merge_base="b1",
                    has_remote_ref=False,
                    ahead=1,
                ),
                PushFacts(
                    branch="d",
                    parent="c",
                    parent_tip="c1",
                    merge_base="c1",
                    has_remote_ref=False,
                    ahead=1,
                ),
            ]
        )

        assert plan == [
            PushPlanItem("main", PushAction.PUSH, ahead=1),
            PushPlanItem("a", PushAction.PUSH, ahead=2),
            PushPlanItem("b", PushAction.STALE, ahead=None),
            PushPlanItem("sibling", PushAction.PUSH, ahead=4),
            PushPlanItem("c", PushAction.BLOCKED, ahead=None),
            PushPlanItem("d", PushAction.BLOCKED, ahead=None),
        ]

    def test_stale_descendant_under_stale_parent_reports_stale(self) -> None:
        plan = plan_push(
            [
                PushFacts(branch="main", has_remote_ref=True, ahead=1),
                PushFacts(
                    branch="a",
                    parent="main",
                    parent_tip="m2",
                    merge_base="m1",
                    has_remote_ref=False,
                    ahead=1,
                ),
                PushFacts(
                    branch="b",
                    parent="a",
                    parent_tip="a2",
                    merge_base="a1",
                    has_remote_ref=False,
                    ahead=1,
                ),
            ]
        )

        assert plan == [
            PushPlanItem("main", PushAction.PUSH, ahead=1),
            PushPlanItem("a", PushAction.STALE, ahead=None),
            PushPlanItem("b", PushAction.STALE, ahead=None),
        ]
