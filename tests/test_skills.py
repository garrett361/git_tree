from __future__ import annotations

import argparse
import json
import re
import shlex
from typing import TYPE_CHECKING

import pytest

from git_tree._skills import _bundled_skills
from git_tree.cli import _build_parser, main

if TYPE_CHECKING:
    from pathlib import Path

SKILL_NAMES = {
    "git-tree-land",
    "git-tree-doctor",
    "git-tree-propagate",
    "git-tree-plan",
    "git-tree-plan-impl",
    "git-tree-stack-prs",
}


class TestSkillsListing:
    def test_listing_reports_state_per_destination(self, capsys, tmp_path) -> None:
        main(["--json", "skills", "--dir", str(tmp_path)])
        before = json.loads(capsys.readouterr().out)
        assert set(before) == {"command", "ok", "skills", "destinations"}
        assert before["command"] == "skills"
        assert before["ok"] is True
        assert set(before["skills"]) == SKILL_NAMES
        assert {d["state"] for d in before["destinations"]} == {"not_installed"}
        assert all(set(d) == {"skill", "path", "state"} for d in before["destinations"])

        main(["install", "skills", "--dir", str(tmp_path)])
        capsys.readouterr()
        main(["--json", "skills", "--dir", str(tmp_path)])
        after = json.loads(capsys.readouterr().out)
        assert set(after) == {"command", "ok", "skills", "destinations"}
        assert set(after["skills"]) == SKILL_NAMES
        assert {d["state"] for d in after["destinations"]} == {"installed"}
        assert {d["skill"] for d in after["destinations"]} == SKILL_NAMES

    def test_listing_reports_foreign_entry(self, capsys, tmp_path) -> None:
        foreign = tmp_path / "git-tree-land"
        foreign.mkdir()
        main(["--json", "skills", "--dir", str(tmp_path)])
        data = json.loads(capsys.readouterr().out)
        assert set(data) == {"command", "ok", "skills", "destinations"}
        states = {d["skill"]: d["state"] for d in data["destinations"]}
        assert states["git-tree-land"] == "occupied"
        assert states["git-tree-doctor"] == "not_installed"

    def test_human_listing_points_to_install_skills(self, capsys, tmp_path) -> None:
        main(["skills", "--dir", str(tmp_path)])
        captured = capsys.readouterr()
        assert "Install with: git tree install skills" in captured.out
        assert captured.err == ""

    @pytest.mark.parametrize("argv", [["skills", "--install"], ["skills", "--install", "--json"]])
    def test_skills_rejects_install_flag(self, argv: list[str], capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 2
        captured = capsys.readouterr()
        if "--json" in argv:
            env = json.loads(captured.out)
            assert env["command"] == "skills"
            assert env["ok"] is False
            assert env["error"]["kind"] == "usage"
            assert env["error"]["code"] == 2
        else:
            assert captured.out == ""


class TestBundledContent:
    def test_frontmatter_is_spec_conformant(self) -> None:
        """agentskills.io requires `name` equal to the directory name and a non-empty
        `description` of at most 1024 chars. Both harnesses read exactly these two fields."""
        for source in _bundled_skills():
            front = _frontmatter(source / "SKILL.md")
            assert front["name"] == source.name
            assert front["description"]
            assert len(front["description"]) <= 1024

    def test_documented_commands_parse(self) -> None:
        """Every `git tree ...` in the shipped skills must still be a real invocation.

        Same motivation as the generated-completions tests: instructions that ship to another
        machine must not outlive a renamed flag or subcommand.
        """
        parser = _build_parser()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        valid = set(sub.choices)
        found = 0
        for source in _bundled_skills():
            for argv in _invocations(source / "SKILL.md"):
                found += 1
                if not argv[0].startswith("-"):
                    assert argv[0] in valid, f"{source.name}: unknown subcommand {argv[0]}"
                if len(argv) == 1:
                    continue  # a bare mention of the command, not a full invocation
                _, unknown = parser.parse_known_args(argv)
                assert unknown == [], f"{source.name}: unrecognized {unknown} in {argv}"
        assert found > 10


def _frontmatter(skill_md: Path) -> dict[str, str]:
    lines = skill_md.read_text().splitlines()
    assert lines[0].strip() == "---", f"{skill_md} has no frontmatter"
    fields = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip()] = value.strip()
    raise AssertionError(f"{skill_md} frontmatter is unterminated")


def _invocations(skill_md: Path) -> list[list[str]]:
    """Every `git tree ...` command in a skill, as argv without the `git tree` prefix.

    Only code is collected, inline spans and fenced blocks, so prose that happens to name the
    tool ("when git tree reports orphans") is not mistaken for an invocation.
    """
    text = skill_md.read_text()
    raw = [m.group(1) for m in re.finditer(r"`git tree ([^`\n]+)`", text)]
    in_fence = False
    for line in text.splitlines():
        if line.startswith("```"):
            in_fence = not in_fence
        elif in_fence:
            _, sep, rest = line.partition("git tree ")
            if sep:
                raw.append(rest)

    argvs = []
    for command in raw:
        command = command.partition("#")[0].strip().rstrip(".,;:")
        if command:
            argvs.append(shlex.split(command))
    return argvs
