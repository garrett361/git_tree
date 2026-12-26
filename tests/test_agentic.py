from __future__ import annotations

import argparse
import json
import os
import re

import pytest

from git_tree._cmd_propagate import cmd_propagate
from git_tree._errors import ConflictError, ErrorKind
from git_tree._render import _render_completions
from git_tree.cli import _build_parser, main

from .conftest import RepoHelper, cli_args

_FOREST_KEYS = {"command", "ok", "current", "roots", "cycles", "branches"}
_BRANCH_KEYS = {
    "name",
    "parent",
    "children",
    "root",
    "remote",
    "fork_commit",
    "worktree",
    "dirty",
    "staged",
    "modified",
    "untracked",
    "conflicted",
    "rebase_in_progress",
    "ahead",
    "behind",
    "pending_from_parent",
    "stale_fork",
    "orphaned_parent",
    "cyclic",
}


class TestJson:
    def test_full_forest_with_root_status(self, repo: RepoHelper, capsys, tmp_path) -> None:
        repo.branch("feat", parent="main")
        wt_feat = repo.worktree("feat", str(tmp_path / "wt-feat"))
        (wt_feat / "f.txt").write_text("f")
        repo.git("add", "f.txt", cwd=wt_feat)
        repo.git("commit", "-m", "on feat", cwd=wt_feat)
        repo.branch("feat2", parent="feat")  # no worktree

        # Make the root (main, in the primary worktree) both ahead of origin and dirty.
        repo.commit("m2.txt", "m2", "ahead of origin")
        (repo.work / "dirty.txt").write_text("dirty")  # untracked -> dirty

        main(["--json"])
        data = json.loads(capsys.readouterr().out)

        assert set(data) == _FOREST_KEYS
        assert data["current"] == "main"
        assert data["roots"] == ["main"]
        assert data["cycles"] == []
        by = {b["name"]: b for b in data["branches"]}
        assert set(by) == {"main", "feat", "feat2"}
        for entry in by.values():
            assert set(entry) == _BRANCH_KEYS
            assert entry["orphaned_parent"] is None
            assert entry["cyclic"] is False
            assert entry["stale_fork"] is None

        # Root status must be populated, not null (the root-status regression guard).
        root = by["main"]
        assert root["parent"] is None
        assert root["pending_from_parent"] is None
        assert root["worktree"] is not None
        assert root["dirty"] is True
        assert root["untracked"] == 1
        assert root["ahead"] == 1
        assert root["behind"] == 0

        assert by["feat"]["parent"] == "main"
        assert by["feat"]["children"] == ["feat2"]
        assert by["feat"]["root"] == "main"
        assert by["feat"]["fork_commit"]
        assert by["feat"]["worktree"] is not None
        assert by["feat"]["pending_from_parent"] == 1  # m2 landed on main after feat forked

        # A branch with no worktree has null status.
        assert by["feat2"]["parent"] == "feat"
        assert by["feat2"]["worktree"] is None
        assert by["feat2"]["dirty"] is None
        assert by["feat2"]["ahead"] is None

    def test_topological_order_roots_first(self, repo: RepoHelper, capsys, tmp_path) -> None:
        repo.branch("feat", parent="main")
        repo.branch("feat2", parent="feat")
        main(["--json"])
        names = [b["name"] for b in json.loads(capsys.readouterr().out)["branches"]]
        assert names.index("main") < names.index("feat") < names.index("feat2")

    def test_cycle_surfaced_and_stdout_is_valid_json(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        repo.branch("feat", parent="main")
        repo.git("branch", "x")
        repo.git("branch", "y")
        repo.set_parent("x", "y")
        repo.set_parent("y", "x")  # unrelated x <-> y cycle
        repo.worktree("x", str(tmp_path / "wt-x"))  # a cyclic node with a worktree

        main(["--json"])
        captured = capsys.readouterr()
        data = json.loads(captured.out)  # valid JSON despite the stderr warning
        assert "cycle" in captured.err
        assert any(set(c) == {"x", "y"} for c in data["cycles"])
        assert set(data) == _FOREST_KEYS
        # Healthy tree still present; the cyclic branches now also appear, tagged, with status.
        by = {b["name"]: b for b in data["branches"]}
        assert {"main", "feat", "x", "y"} <= set(by)
        for entry in by.values():
            assert set(entry) == _BRANCH_KEYS
        assert by["x"]["cyclic"] is True and by["y"]["cyclic"] is True
        assert by["x"]["orphaned_parent"] is None and by["x"]["stale_fork"] is None
        assert by["x"]["fork_commit"] is None
        assert by["main"]["cyclic"] is False and by["feat"]["cyclic"] is False
        assert by["x"]["worktree"] is not None and by["x"]["dirty"] is False

    def test_orphan_surfaced(self, repo: RepoHelper, capsys, tmp_path) -> None:
        repo.git("branch", "ghost")
        repo.git("config", "branch.ghost.tree-parent-branch", "gone")  # parent doesn't exist
        repo.worktree("ghost", str(tmp_path / "wt-ghost"))  # orphan with a worktree

        main(["--json"])
        data = json.loads(capsys.readouterr().out)
        assert set(data) == _FOREST_KEYS
        assert "orphans" not in data
        # The orphan is in branches[] with its worktree + marker, so an agent repairing the
        # tree can see its state without redundant top-level orphan pairs.
        ghost = next(b for b in data["branches"] if b["name"] == "ghost")
        assert set(ghost) == _BRANCH_KEYS
        assert ghost["orphaned_parent"] == "gone"
        assert ghost["cyclic"] is False
        assert ghost["stale_fork"] is None
        assert ghost["fork_commit"] is None
        assert ghost["worktree"] is not None
        assert ghost["dirty"] is False

    def test_forest_current_and_effective_fork_commit(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        main(["--json"])
        empty = json.loads(capsys.readouterr().out)
        assert set(empty) == _FOREST_KEYS
        assert empty["current"] == "main"
        assert empty["roots"] == []
        assert empty["cycles"] == []
        assert empty["branches"] == []

        base = repo.git("rev-parse", "main")
        repo.git("branch", "legacy", "main")
        repo.git("config", "branch.legacy.tree-parent-branch", "main")
        repo.worktree("legacy", str(tmp_path / "wt-legacy"))
        repo.commit("m2.txt", "m2", "advance main")

        repo.git("checkout", "--detach")
        main(["--json"])
        data = json.loads(capsys.readouterr().out)
        assert set(data) == _FOREST_KEYS
        assert data["current"] is None
        by = {b["name"]: b for b in data["branches"]}
        assert set(by["legacy"]) == _BRANCH_KEYS
        assert by["legacy"]["fork_commit"] == base
        assert by["main"]["fork_commit"] is None

    def test_forest_uses_branch_tips_despite_same_named_tags(
        self, repo: RepoHelper, capsys
    ) -> None:
        base = repo.head
        repo.branch("topic", parent="main")
        repo.checkout("topic")
        repo.commit("first")
        fork = repo.head
        repo.push("topic")
        repo.branch("leaf")
        repo.git("config", "branch.leaf.tree-parent-branch", "topic")
        repo.commit("second")
        repo.git("tag", "topic", base)
        repo.git("tag", "leaf", base)

        main(["--json"])

        forest = json.loads(capsys.readouterr().out)
        by = {b["name"]: b for b in forest["branches"]}
        assert forest["current"] == "topic"
        assert by["topic"]["parent"] == "main"
        assert by["topic"]["children"] == ["leaf"]
        assert (by["topic"]["ahead"], by["topic"]["behind"]) == (1, 0)
        assert by["leaf"]["parent"] == "topic"
        assert by["leaf"]["orphaned_parent"] is None
        assert by["leaf"]["fork_commit"] == fork
        assert by["leaf"]["pending_from_parent"] == 1

    def test_forest_current_ignores_same_named_tag(self, repo: RepoHelper, capsys) -> None:
        repo.git("tag", "main")
        main(["--json"])
        data = json.loads(capsys.readouterr().out)
        assert set(data) == _FOREST_KEYS
        assert data["current"] == "main"

    def test_forest_fork_commit_is_null_for_disjoint_history_with_stored_fork(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        repo.branch("parent", parent="main")
        repo.branch("hydrated", parent="parent")
        wt_hydrated = repo.worktree("hydrated", str(tmp_path / "wt-hydrated"))
        (wt_hydrated / "h.txt").write_text("h")
        repo.git("add", "h.txt", cwd=wt_hydrated)
        repo.git("commit", "-m", "h", cwd=wt_hydrated)
        repo.branch("bare_child", parent="parent")

        repo.git("checkout", "--orphan", "unrelated")
        (repo.work / "u.txt").write_text("u")
        repo.git("add", "u.txt")
        repo.git("commit", "-m", "unrelated root")
        unrelated_sha = repo.git("rev-parse", "unrelated")
        repo.checkout("main")
        repo.git("branch", "-f", "parent", unrelated_sha)
        repo.git("branch", "-D", "unrelated")

        assert repo.git("config", "branch.hydrated.tree-fork-commit")
        assert repo.git("config", "branch.bare_child.tree-fork-commit")

        main(["--json"])
        data = json.loads(capsys.readouterr().out)
        by = {b["name"]: b for b in data["branches"]}
        assert set(by["hydrated"]) == _BRANCH_KEYS
        assert set(by["bare_child"]) == _BRANCH_KEYS
        assert by["hydrated"]["fork_commit"] is None
        assert by["bare_child"]["fork_commit"] is None

    def test_malformed_unrelated_parent_does_not_crash(self, repo: RepoHelper, capsys) -> None:
        # A branch whose configured parent shares no history has no merge-base. --json must
        # degrade gracefully (pending_from_parent 0), not crash with empty stdout.
        repo.git("checkout", "--orphan", "lonely")
        (repo.work / "x.txt").write_text("x")
        repo.git("add", "x.txt")
        repo.git("commit", "-m", "orphan root")
        repo.git("checkout", "main")
        repo.git("config", "branch.lonely.tree-parent-branch", "main")  # no fork-commit

        main(["--json"])
        data = json.loads(capsys.readouterr().out)  # must not raise
        by = {b["name"]: b for b in data["branches"]}
        assert by["lonely"]["pending_from_parent"] == 0


class TestExitCodes:
    def test_rebase_no_tree_parent_exits_5(self, repo: RepoHelper) -> None:
        repo.git("branch", "solo")
        repo.checkout("solo")
        with pytest.raises(SystemExit) as exc:
            main(["rebase", "main"])
        assert exc.value.code == 5

    def test_missing_worktree_precondition_exits_4(self, repo: RepoHelper) -> None:
        repo.branch("b", parent="main")  # no worktree
        repo.commit("m2.txt", "m2", "advance")
        with pytest.raises(SystemExit) as exc:
            main(["propagate", "--yes"])
        assert exc.value.code == 4

    def test_argparse_error_exits_2(self, repo: RepoHelper) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["propagate", "--nope"])  # unknown flag
        assert exc.value.code == 2


class TestNoInput:
    def test_propagate_without_yes_errors(self, repo: RepoHelper, capsys, tmp_path) -> None:
        repo.branch("b", parent="main")
        repo.worktree("b", str(tmp_path / "wt-b"))
        repo.commit("m2.txt", "m2", "advance")
        with pytest.raises(SystemExit) as exc:
            main(["--no-input", "propagate"])
        assert exc.value.code == 4
        assert "--yes" in capsys.readouterr().err

    def test_no_input_with_yes_proceeds(self, repo: RepoHelper, tmp_path) -> None:
        repo.branch("b", parent="main")
        repo.worktree("b", str(tmp_path / "wt-b"))
        repo.commit("m2.txt", "m2", "advance")
        main(["--no-input", "propagate", "--yes"])  # must not raise
        assert "advance" in repo.git("log", "--oneline", "b")

    def test_attach_needs_selection_errors(self, repo: RepoHelper, capsys) -> None:
        repo.git("branch", "solo")
        repo.checkout("solo")
        with pytest.raises(SystemExit) as exc:
            main(["--no-input", "attach"])
        assert exc.value.code == 4
        assert "parent" in capsys.readouterr().err

    def test_no_input_accepted_after_subcommand(self, repo: RepoHelper, tmp_path) -> None:
        # --no-input must work both before AND after the subcommand.
        repo.branch("b", parent="main")
        repo.worktree("b", str(tmp_path / "wt-b"))
        repo.commit("m2.txt", "m2", "advance")
        with pytest.raises(SystemExit) as exc:
            main(["propagate", "--no-input"])  # flag AFTER the subcommand
        assert exc.value.code == 4

    @pytest.mark.parametrize("subcmd", ["split-parent", "split-child"])
    def test_split_needs_after_errors(self, repo: RepoHelper, capsys, subcmd: str) -> None:
        repo.commit("c2.txt", "c2", "second commit")  # main now has >= 2 commits
        with pytest.raises(SystemExit) as exc:
            main(["--no-input", subcmd])
        assert exc.value.code == 4
        assert "--after" in capsys.readouterr().err


class TestStreamingResults:
    def test_completed_branch_shown_before_conflict(
        self, repo: RepoHelper, capsys, tmp_path
    ) -> None:
        # Two children of main: `a` rebases cleanly, `b` conflicts. `a`'s result must be
        # streamed before `b`'s conflict aborts the cascade.
        repo.commit("shared.txt", "orig", "base")
        repo.branch("a", parent="main")
        wt_a = repo.worktree("a", str(tmp_path / "wt-a"))
        (wt_a / "a.txt").write_text("a")
        repo.git("add", "a.txt", cwd=wt_a)
        repo.git("commit", "-m", "on a", cwd=wt_a)
        repo.branch("b", parent="main")
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))
        (wt_b / "shared.txt").write_text("from b")
        repo.git("add", "shared.txt", cwd=wt_b)
        repo.git("commit", "-m", "b shared", cwd=wt_b)

        repo.checkout("main")
        repo.commit("shared.txt", "from main", "conflict with b, clean for a")

        with pytest.raises(ConflictError):
            cmd_propagate(cli_args(yes=True))

        err = capsys.readouterr().err
        assert "Results:" in err
        assert "  'a':" in err  # a's completed result printed before b's conflict raised


class TestManpage:
    def test_stdout_is_roff_with_escaped_help(self, capsys) -> None:
        main(["manpage"])
        out = capsys.readouterr().out
        assert out.startswith(".TH GIT-TREE 1\n")
        assert ".SH NAME\n" in out and ".SH DESCRIPTION\n" in out
        assert ".nf\n" in out and out.rstrip().endswith(".fi")
        # Help content is carried verbatim (single source of truth with `-h`).
        assert "Cascading rebase tool" in out
        assert "JSON contract" in out
        # Roff escaping applied: apostrophes in the help ("tree's", "subtree's") become \(aq
        # so man renders them literally, not as typographic quotes; no bare apostrophe or
        # backtick leaks through to be reinterpreted by roff.
        assert "\\(aq" in out
        assert "'" not in out
        assert "`" not in out

    @pytest.mark.parametrize(
        "argv",
        [
            ["manpage", "--install"],
            ["manpage", "--dir", "/tmp"],
            ["manpage", "--install", "--json"],
            ["manpage", "--dir", "/tmp", "--json"],
        ],
    )
    def test_manpage_rejects_install_and_dir_flags(self, argv: list[str], capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 2
        captured = capsys.readouterr()
        if "--json" in argv:
            env = json.loads(captured.out)
            assert env["command"] == "manpage"
            assert env["ok"] is False
            assert env["error"]["kind"] == "usage"
            assert env["error"]["code"] == 2
        else:
            assert captured.out == ""

    def test_output_deterministic_across_columns(self, capsys, monkeypatch) -> None:
        # argparse wraps usage/options to COLUMNS; the man page must pin width so its content
        # does not vary with the environment that generates it.
        monkeypatch.setenv("COLUMNS", "40")
        main(["manpage"])
        narrow = capsys.readouterr().out
        monkeypatch.setenv("COLUMNS", "200")
        main(["manpage"])
        wide = capsys.readouterr().out
        assert narrow == wide
        # The ambient COLUMNS is restored after generation, not left clobbered at 80.
        assert os.environ["COLUMNS"] == "200"


def _subparsers() -> dict[str, argparse.ArgumentParser]:
    parser = _build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return dict(sub.choices)


class TestCompletionGeneration:
    """Completions are generated from the parser (single source of truth), so they can't drift out
    of sync the way the old hand-written strings could. These assert the generated scripts complete
    the right tokens per subcommand, escape correctly, and parse under the real shells."""

    # Options every subparser inherits (the `common` parent + argparse's -h) plus the top-level
    # --all: the completions intentionally never list them per subcommand.
    _UNIVERSAL = {"-h", "--help", "--json", "--no-input", "--all"}

    @staticmethod
    def _arm(script: str, name: str) -> str | None:
        """The case-arm body for subcommand `name`, or None if it has no arm."""
        m = re.search(rf"^        {re.escape(name)}\)\n(.*?)\n            ;;", script, re.S | re.M)
        return m.group(1) if m else None

    def test_nonuniversal_flags_appear_in_each_arm(self) -> None:
        for shell in ("zsh", "bash"):
            script = _render_completions(_build_parser(), shell)
            for name, subparser in _subparsers().items():
                flags = [
                    opt
                    for action in subparser._actions
                    for opt in action.option_strings
                    if opt.startswith("--") and opt not in self._UNIVERSAL
                ]
                arm = self._arm(script, name)
                for flag in flags:
                    assert arm is not None, f"{shell}: no arm for {name}"
                    assert flag in arm, f"{shell}: {name} arm missing flag {flag}"

    def test_value_completers_land_in_the_expected_arms(self) -> None:
        zsh = _render_completions(_build_parser(), "zsh")
        bash = _render_completions(_build_parser(), "bash")
        foreach = "git for-each-ref --format='%(refname:strip=2)' refs/heads/"
        commands = (
            "propagate",
            "continue",
            "rebase",
            "attach",
            "detach",
            "remove",
            "rebuild",
            "push",
        )
        for name in commands:
            assert "__git_heads" in self._arm(zsh, name)
            assert foreach in self._arm(bash, name)
        assert ":parent:__git_heads" in self._arm(zsh, "attach")
        assert ":branch:__git_heads" in self._arm(zsh, "attach")
        for name in ("split-parent", "split-child"):
            assert "__git_heads" in self._arm(zsh, name)  # --after
            assert "_directories" in self._arm(zsh, name)  # --worktree
        assert ":path:_directories" in self._arm(zsh, "branch")
        assert "':name:'" in self._arm(zsh, "branch")
        assert "compgen -d" in self._arm(bash, "branch")
        assert ":shell:(zsh bash)" in self._arm(zsh, "completions")
        assert 'compgen -W "zsh bash"' in self._arm(bash, "completions")
        assert ":target:(skills manpage)" in self._arm(zsh, "install")
        assert "_directories" in self._arm(zsh, "install")
        assert 'compgen -W "skills manpage"' in self._arm(bash, "install")
        assert "_directories" in self._arm(zsh, "skills")

    def test_bash_completes_exact_branch_names(self, repo: RepoHelper) -> None:
        import subprocess

        repo.branch("topic")
        repo.commit("later")
        repo.git("tag", "topic")
        script = _render_completions(_build_parser(), "bash")
        result = subprocess.run(
            ["bash"],
            input=script
            + """
COMP_WORDS=(git-tree attach '')
COMP_CWORD=2
_git_tree
echo "${COMPREPLY[@]}"
""",
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout.split() == ["main", "topic"]

    def test_yes_flag_uses_the_zsh_exclusion_group(self) -> None:
        zsh = _render_completions(_build_parser(), "zsh")
        for name in ("propagate", "rebase", "detach", "remove", "rebuild", "split-child", "push"):
            assert "'(-y --yes)'{-y,--yes}" in self._arm(zsh, name)

    def test_universal_and_top_level_flags_are_never_listed(self) -> None:
        for shell in ("zsh", "bash"):
            script = _render_completions(_build_parser(), shell)
            for flag in ("--json", "--no-input", "--all"):
                # Whole-flag match, so a longer flag sharing the prefix (`--allow-...`) is fine.
                assert not re.search(rf"{flag}(?![\w-])", script), f"{shell} should not list {flag}"

    def test_zsh_escapes_apostrophes_in_descriptions(self) -> None:
        # `remove`'s and split commands' help contain ASCII apostrophes; inside a single-quoted
        # _describe or option spec they must be escaped ('\''), or a bare ' truncates the spec
        # (and quietly drops later ones; split has two, so the quote count rebalances and `zsh -n`
        # still passes).
        zsh = _render_completions(_build_parser(), "zsh")
        assert "subtree'\\''s worktrees" in zsh  # remove subcommand description
        assert "new branch'\\''s worktree" in zsh  # split-parent/split-child --worktree option
        assert "Don'\\''t create a worktree" in zsh  # split-parent/split-child --no-worktree option

    def test_argless_subcommand_gets_no_arm(self) -> None:
        for shell in ("zsh", "bash"):
            script = _render_completions(_build_parser(), shell)
            assert "\n        log)\n" not in script
            assert "\n        manpage)\n" not in script

    def test_arms_reference_only_real_subcommands(self) -> None:
        names = set(_subparsers())
        for shell in ("zsh", "bash"):
            script = _render_completions(_build_parser(), shell)
            for arm in re.findall(r"^        ([a-z-]+)\)$", script, re.M):
                assert arm in names, f"{shell}: arm for unknown subcommand {arm}"

    def test_generated_scripts_parse(self) -> None:
        import shutil
        import subprocess

        for shell in ("bash", "zsh"):
            exe = shutil.which(shell)
            if not exe:
                continue
            script = _render_completions(_build_parser(), shell)
            proc = subprocess.run([exe, "-n"], input=script, capture_output=True, text=True)
            assert proc.returncode == 0, f"{shell} -n rejected the generated script: {proc.stderr}"


class TestDryRun:
    def test_remove_dry_run_removes_nothing(self, repo: RepoHelper, capsys, tmp_path) -> None:
        repo.branch("b", parent="main")
        wt_b = repo.worktree("b", str(tmp_path / "wt-b"))

        main(["remove", "b", "--dry-run"])

        assert wt_b.exists()  # worktree untouched
        assert repo.git("config", "branch.b.tree-parent-branch") == "main"  # config intact
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "b" in captured.err  # preview shown


def _required_positionals(subparser: argparse.ArgumentParser) -> list[str]:
    values: list[str] = []
    for action in subparser._actions:
        if action.option_strings or action.nargs in ("?", "*"):
            continue
        values.append(next(iter(action.choices)) if action.choices else action.dest)
    return values


class TestHelpCompleteness:
    def test_no_option_or_subparser_has_empty_help(self) -> None:
        parser = _build_parser()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))

        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                continue
            assert action.help and action.help.strip(), f"top-level {action.dest} has empty help"

        for choice in getattr(sub, "_choices_actions", []):
            assert choice.help and choice.help.strip(), f"subcommand {choice.dest} has empty help"

        for name, subparser in sub.choices.items():
            assert subparser.description and subparser.description.strip(), (
                f"subparser {name} has empty description"
            )
            for action in subparser._actions:
                assert action.help and action.help.strip(), (
                    f"{name} {action.option_strings or action.dest} has empty help"
                )

    def test_every_error_kind_appears_in_help(self, capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["-h"])
        assert exc.value.code == 0
        out = capsys.readouterr().out
        for kind in ErrorKind:
            assert re.search(rf"\b{re.escape(kind.value)}\b", out), (
                f"ErrorKind.{kind.name} ({kind.value!r}) missing from git tree -h"
            )

    def test_help_contract_is_self_contained(self, capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["-h"])
        assert exc.value.code == 0
        out = capsys.readouterr().out
        for required in (
            "branch.<name>.tree-parent-branch",
            "branch.<name>.tree-fork-commit",
            "branch.<root>.remote",
            "conflicted_files",
            "remedy",
            "branches",
            "full forest",
            "ignore unknown fields",
            "--no-input",
        ):
            assert required in out
        assert "AGENTS.md" not in out

    def test_epilog_json_section_names_every_json_command(self, capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["-h"])
        assert exc.value.code == 0
        out = capsys.readouterr().out

        match = re.search(r"(?ms)^  Success:.*?\n(.*?)\n  Error:", out)
        assert match is not None
        named = [
            name.strip()
            for group in re.findall(
                r"^    ([a-z][a-z0-9-]*(?:,\s*[a-z][a-z0-9-]*)*):", match.group(1), re.M
            )
            for name in group.split(",")
        ]
        assert named
        assert len(named) == len(set(named))

        json_subcommands = {
            name
            for name, subparser in _subparsers().items()
            if any("--json" in action.option_strings for action in subparser._actions)
        }
        assert set(named) == {"tree"} | json_subcommands

    def test_subcommand_help_accuracy(self) -> None:
        subs = _subparsers()
        rebase_help = subs["rebase"].format_help()
        assert "Local branch to rebase onto" in rebase_help
        assert "git tree continue <branch>" in rebase_help

        log_help = subs["log"].format_help()
        assert "current branch's tree" in log_help
        assert "git log" in log_help

        remove_force = next(a for a in subs["remove"]._actions if "--force" in a.option_strings)
        assert remove_force.help
        for term in ("uncommitted", "submodule", "rebase", "inspect"):
            assert term in remove_force.help.lower()

        rebuild_force = next(a for a in subs["rebuild"]._actions if "--force" in a.option_strings)
        assert rebuild_force.help
        for term in ("uncommitted", "submodule", "rebase", "broken"):
            assert term in rebuild_force.help.lower()

        attach_fork = next(a for a in subs["attach"]._actions if "--fork" in a.option_strings)
        assert attach_fork.help and len(attach_fork.help) < 220
        attach_help = subs["attach"].format_help()
        assert "[parent] [branch]" in attach_help

        branch_help = subs["branch"].format_help()
        assert "adopt" not in branch_help.lower()
        assert "Refuses existing branches" in branch_help

        propagate_help = subs["propagate"].format_help()
        assert "--no-descendants" not in propagate_help
        continue_help = subs["continue"].format_help()
        assert "subtree" in continue_help and "siblings" in continue_help
        assert "--no-descendants" in continue_help and "--allow-stale-fork" not in continue_help

        push_help = subs["push"].format_help()
        assert "skipped" in push_help and "ancestor_not_pushed" in push_help

        skills_help = " ".join(subs["skills"].format_help().split())
        assert "destinations" in skills_help and "not_installed" in skills_help
        assert "occupied" in skills_help and "occupied by another skill" not in skills_help
        assert "--install" not in skills_help

        install_help = subs["install"].format_help()
        assert "skills" in install_help and "manpage" in install_help and "--dir" in install_help

        manpage_help = subs["manpage"].format_help()
        assert "--install" not in manpage_help and "--dir" not in manpage_help


class TestFlagScoping:
    _CONFIRMING = {"propagate", "rebase", "push", "remove", "rebuild", "detach", "split-child"}
    _DRY_RUN = {
        "propagate",
        "continue",
        "rebase",
        "push",
        "remove",
        "detach",
        "rebuild",
        "split-child",
    }
    _NON_JSON = {"log", "manpage", "completions"}

    @pytest.mark.parametrize("subcmd", sorted(_CONFIRMING))
    @pytest.mark.parametrize("flag", ["-y", "--yes"])
    def test_confirming_commands_accept_yes(self, subcmd: str, flag: str) -> None:
        parser = _build_parser()
        pos = _required_positionals(_subparsers()[subcmd])

        args, unknown = parser.parse_known_args([subcmd, *pos, flag])
        assert unknown == []
        assert args.command == subcmd
        assert args.yes is True

        without, unknown_without = parser.parse_known_args([subcmd, *pos])
        assert unknown_without == []
        assert without.yes is False

    @pytest.mark.parametrize("subcmd", sorted(set(_subparsers()) - _CONFIRMING - {"log"}))
    @pytest.mark.parametrize("flag", ["-y", "--yes"])
    def test_non_confirming_commands_reject_yes(self, subcmd: str, flag: str) -> None:
        pos = _required_positionals(_subparsers()[subcmd])
        with pytest.raises(SystemExit) as exc:
            main([subcmd, *pos, flag])
        assert exc.value.code == 2

    def test_help_advertises_yes_only_on_confirming_commands(self) -> None:
        for name, subparser in _subparsers().items():
            help_text = subparser.format_help().lower()
            assert "no-op" not in help_text
            if name in self._CONFIRMING:
                assert "-y, --yes" in help_text
                assert "confirm" in help_text
            else:
                assert "-y, --yes" not in help_text

    def test_help_advertises_dry_run_only_on_expected_commands(self) -> None:
        advertised = {
            name
            for name, subparser in _subparsers().items()
            if "--dry-run" in subparser.format_help().lower()
        }
        assert advertised == self._DRY_RUN

    @pytest.mark.parametrize(
        "subcmd", ["propagate", "install", "skills", "log", "manpage", "completions"]
    )
    def test_all_with_subcommand_exits_2(self, subcmd: str) -> None:
        pos = _required_positionals(_subparsers()[subcmd])
        with pytest.raises(SystemExit) as exc:
            main(["--all", subcmd, *pos])
        assert exc.value.code == 2

    def test_all_with_subcommand_and_json_emits_usage_envelope(self, capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["--all", "--json", "propagate"])
        assert exc.value.code == 2
        env = json.loads(capsys.readouterr().out)
        assert env["ok"] is False
        assert env["error"]["kind"] == "usage"
        assert env["error"]["code"] == 2

    def test_all_after_subcommand_exits_2(self) -> None:
        with pytest.raises(SystemExit) as exc:
            main(["propagate", "--all"])
        assert exc.value.code == 2

    @pytest.mark.parametrize(
        ("argv", "expected_cmd"),
        [
            (["--json", "log"], "log"),
            (["log", "--json"], "log"),
            (["--json", "manpage"], "manpage"),
            (["manpage", "--json"], "manpage"),
            (["--json", "completions", "zsh"], "completions"),
            (["completions", "zsh", "--json"], "completions"),
            (["completions", "--json", "zsh"], "completions"),
        ],
    )
    def test_non_json_commands_reject_json(
        self, argv: list[str], expected_cmd: str, capsys
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 2
        captured = capsys.readouterr()
        env = json.loads(captured.out)
        assert env["command"] == expected_cmd
        assert env["ok"] is False
        assert env["error"]["kind"] == "usage"
        assert env["error"]["code"] == 2
        assert captured.err != ""

    def test_common_flags_attached_only_to_json_capable_commands(self) -> None:
        for name, subparser in _subparsers().items():
            opts = {opt for a in subparser._actions for opt in a.option_strings}
            if name in self._NON_JSON:
                assert "--json" not in opts
                assert "--no-input" not in opts
            else:
                assert "--json" in opts
                assert "--no-input" in opts

    @pytest.mark.parametrize(
        "argv",
        [
            ["--no-input", "log"],
            ["--no-input", "manpage"],
            ["manpage", "--no-input"],
            ["--no-input", "completions", "zsh"],
            ["completions", "zsh", "--no-input"],
        ],
    )
    def test_non_json_commands_reject_no_input(self, argv: list[str], capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 2
        assert capsys.readouterr().out == ""

    def test_log_does_not_steal_no_input(self) -> None:
        args, unknown = _build_parser().parse_known_args(["log", "--no-input"])
        assert args.command == "log"
        assert args.no_input is False
        assert unknown == ["--no-input"]
